---
project: manticoresearch
feature: rt-segment-accumulator
title: RT 段的五块紧凑数组与事务累加器
page_type: feature
schema_version: 1
refs:
  - path: src/sphinxrt.h
    symbols: [RtSegment_t, RtWord_t, RtDoc_t, RtWordReader_c, RtDocReader_c, RtHitReader_c, RtIndex_i, BuildBloom]
  - path: src/sphinxrt.cpp
    symbols: [MAX_SEGMENTS, MAX_PROGRESSION_SEGMENT, CreateSegmentHits, CopyWord, MergeSegmentsStep]
  - path: src/accumulator.h
    symbols: [RtAccum_t, ReplicationCommand_t, ReplCmd_e, AddDocument]
  - path: src/binlog.h
    symbols: [Commit, Replay, NotifyIndexFlush, REPLAY_IGNORE_TRX_ERROR]
  - path: src/binlog.cpp
    symbols: [BinlogWriter_c, StartTransaction, EndTransaction, BinlogCommit, BinlogReader_c]
---
## 一句话职责

实时索引不写 B 树也不写 LSM，而是把「词、文档、命中、行、大字段」拆成五块只增不改的紧凑字节向量，用「内存段 + 磁盘 chunk」两级结构承接写入；本页讲这五块怎么排、新段怎么生成、以及提交如何被 binlog 兜住。

## 机制是什么

**`RtSegment_t` 是一个不可变的字节容器**，它继承 `IndexSegment_c` 与 `ISphRefcountedMT`（引用计数多线程安全），字段是五个紧向量加两份元数据：`m_dWords`（词典区）、`m_dDocs`（每词项的文档串）、`m_dHits`（命中位置串）、`m_dRows`（行式属性）、`m_dBlobs`（变长属性池），加上 `m_dWordCheckpoints`（词项采样点）与 `m_dKeywordCheckpoints`（关键词文本区）。**注意注释的措辞：`m_uRows` 是「实际分配的行数」，而 `m_tAliveRows` 是 `std::atomic<int64_t>` 的「活行数」**——删除不减 `m_uRows`，只减 `m_tAliveRows` 并在 `m_tDeadRowMap` 里立位。这就是为什么一次大量删除之后段不会变小，只有合并（E01 页）才会真正回收。

**五个区各有专用的读取器，构成一个三层解码栈。** `RtWordReader_c` 从 `m_dWords` 里解出 `RtWord_t`（词 ID 或词指针的联合体、词长、文档数、命中数、段内文档偏移、是否有 hitlist）；`RtDocReader_c` 拿 `RtWord_t` 继续解出 `RtDoc_t`（行号、字段掩码、命中数、要么是命中串内偏移要么是那唯一一个命中）；`RtHitReader_c` 再从 `m_dHits` 里逐个吐出位置。**这三层的接口都是「`operator->` 取出当前条目 + `UnzipX()` 推进」，没有分配、没有拷贝。**

**词项采样点是 `RtWordCheckpoint_t`**：联合体（词 ID 或词指针）加一个 `int m_iOffset` 的段内偏移。查找走 `RtSearchCheckpointWrd` 的二分——先比首尾做快速排除，再在 `(pStart, pEnd]` 里折半，比较函数是 `sphDictCmp`（星号模式，允许前缀）与 `sphDictCmpStrictly`（严格），两套比较对应「精确词」与「通配词」两条路径。

**「段合并因子」就是行数。** `RtSegment_t::GetMergeFactor()` 只有一行 `return m_uRows;`。这条极简定义决定了合并策略：`Find2Minimums` 在段数组里找 `GetMergeFactor()` 最小的两个，而「必须按行号选择」意味着**段合并近似于按体量做二路归并**。

**`MAX_SEGMENTS = 32` 与 `MAX_PROGRESSION_SEGMENT = 8` 是写入路径的两个阈值。** `CheckWeCanMerge` 的逻辑层层递减：不是新段且段数不足 32 就直接 NOMERGE；软内存水位 `<=0` 就 FLUSH；段数不到 `32-8=24` 就不合并；取最小的两段后，如果第二小的行数已经是第一小的两倍以上且段数还没到 32，也放弃合并（说明体量已经形成梯度，再合并小段没有收益）；最后 `CheckSegmentsPair` 用「按活行比例 Relimit」估算合并后的内存占用，超过水位就不合。**这条决策链有四个退出点，每一个都对应一种真实的反常状态。**

**累加器 `RtAccum_t` 是「一次事务」的全部内存态**：`m_dAccum`（`CSphWordHit` 向量）、`m_dAccumRows`（行数据）、`m_dAccumKlist`（待删 docid）、`m_dBlobs`、`m_dPerDocHitsCount`，外加 `m_dCmd`（`ReplicationCommand_t` 列表）与 `m_tCmdReplicated`。它的提交形态是：`Sort()` 把命中按「词、行」排序，然后由 `CreateSegmentHits` 一遍扫描就生成一个完整的新段。

**`CreateSegmentHits_T` 的收尾技巧值得单看。** 它在扫描前先往 `m_dAccum` 末尾塞一个哨兵命中：`m_uWordID = WORDID_MAX`、`m_tRowID = INVALID_ROWID`、`m_uWordPos = EMPTY_HIT`。**这样主循环不需要在末尾写「最后一组收尾」的特例代码**——哨兵必然触发「词或行变了」的分支，把最后一次 flush 走完。这是典型的「用哨兵消掉边界分支」。

**可靠性挂在 binlog 上而不是 WAL 页上。** `src/binlog.h` 的接口只有六个动词：`Init`/`Configure`、`Commit`、`Replay`、`NotifyIndexFlush`、`Flush`、`GetPath`。`Commit` 的签名是 `( int64_t * pTID, const char* szIndexName, CSphString & sError, FnWriteCommit && fnSaver )`——**它不接收数据，只接收一个「怎么把数据写进我的 writer」的回调**。这个反转让 binlog 完全不知道段的结构，段的结构变化（比如 v17 加 KNN chunk span 条目）不需要动 binlog 的记录框架，只需改那个回调。

## 怎么实现的

**第一步，锁。** `RtSegment_t` 有两个锁成员：`mutable int m_iLocked`（注释「if segment currently used in an op」）与 `mutable Threads::Coro::RWLock_c m_tLock`（注释「fine-grain lock」）。`m_dRows` 与 `m_dBlobs` 带 `GUARDED_BY ( m_tLock )` 注解，其余各区不带——**因为词/文档/命中三区在段生成后完全只读，属性区还要支持就地更新（UPDATE）**。这是同一结构里「不可变区 + 可变区」并存的设计。

**第二步，段生成。** `CreateSegmentHits` 是一个模板函数，以 `DictFormat_e` 为模板参数实例化（CRC 词典与 keywords 词典两条）。它先往累加器追加哨兵命中，再构造三个写入器：`RtDocWriter_c tOutDoc ( pSeg->m_dDocs )`、`RtWordWriter_c tOutWord ( ... )`、`RtHitWriter_c tOutHit ( pSeg->m_dHits )`。主循环遍历排序后的命中，判据是 `if ( tHit.m_uWordID!=tWord.m_uWordID || tHit.m_tRowID!=tDoc.m_tRowID )`——**词变或行变就 flush 当前文档**：累加 `m_uDocs`、`m_uHits`，如果发现这个文档只有一个命中且该命中已被内联（`uEmbeddedHit` 非零），就断言 `tDoc.m_uHits==1` 并把内联值写进 `m_uHit`。**单命中内联这条优化在 RT 段里也存在**，与磁盘 doclist 的内联形态（A02 页）是同一条思路的两个实现。

**第三步，词的元数据怎么来。** `RtWord_t` 的 `m_uDocs` / `m_uHits` 不是外部统计出来的，而是**扫描过程中累加出来的副产物**：每 flush 一个文档就 `++tWord.m_uDocs` 与 `tWord.m_uHits += tDoc.m_uHits`。这意味着段一生成，BM25 需要的文档频率就已经在词项头里，查询期不需要二次扫描。

**第四步，docid 到 rowid 的映射是两份哈希。** `RtSegment_t` 持 `OpenHashTable_T<DocID_t, RowID_t> m_tDocIDtoRowID`（数值 docid 到行号）与 `OpenHashTable_T<UuidDocidKey_t, DocID_t, UuidDocidKeyHash_fn> m_tUuidDocID`（UUID 字符串到 docid）。**两套哈希并存是为了支持「主键可以是 UUID 字符串」这个特性**：插入时先按 UUID 解析出 docid，再统一走数值路径。`BuildDocID2RowIDMap` 在段生成后一次性建表，`GetRowidByDocid` 之后就是一次哈希查找。

**第五步，删除。** `RtSegment_t::Kill( DocID_t )` 与 `KillMulti( dKlist )` 先查 docid→rowid，再在 `DeadRowMap_Ram_c m_tDeadRowMap` 里立位，并原子地减 `m_tAliveRows`。**删除不改任何倒排字节，只改位图与计数**——所以删除是 O(1) 的，而「已删条目仍占位置」这件事由合并来回收。

**第六步，提交时的三段顺序。** `RtIndex_c` 的提交先 `Sort()` 累加器（把命中整理成「词、行、位置」有序），再生成新段，最后写 binlog。binlog 侧 `SingleBinlog_c::BinlogCommit` 的骨架是：`ScopedBinlogMutex_t` 加写锁 → `++( *pTID )` 拿事务号 → `GetWriteIndexID` 拿索引槽位 → 在 `BinlogTransactionGuard_c` 作用域内写 `ADD_TXN` 操作码、索引槽位、事务号，再调 `fnSaver` → 退出作用域时 `EndTransaction` 补 CRC32 → `CheckDoFlush` 与 `CheckDoRestart`。**事务边界由 RAII guard 划定，CRC 覆盖从 `iStartTransaction` 到当前位置的全部字节。**

**第七步，「写一半崩了」怎么处理。** `BinlogWriter_c::Write` 在 `WriteNonThrottled` 失败时做三件事：`sphSeek` 回到 `m_iLastFilePos`、`sphTruncate` 截断、并按需把内存缓冲回退到 `m_iLastTransactionStartPos`。注释坦白了一个限制：**「其他未写事务可能还在缓冲里，但我们无法在此时告诉 daemon 它们失败了，所以只移除最后一个」**。这是一个明确的、被写进注释的降级行为。

**第八步，flush 与 binlog 的耦合点。** `NotifyIndexFlush( iFlushedTID, szFlushedIndexName, eShutdown, eAction )` 是内存段落盘成 disk chunk 后的回调：它告诉 binlog「这个表到这个事务号为止已经安全落盘」，binlog 于是可以回收对应的日志文件。**`ForceSave_e` 的三个取值 `NoSave`/`ForceSave`/`DropTable` 区分「正常 flush」「关机强制保存」「表被删」三种语义**，而 `Shutdown_e` 的 `NoShutdown`/`Shutdown` 决定是否走完整流程。

**第九步，重放的严格度可调。** `ReplayFlags_e` 三个位：`REPLAY_ACCEPT_DESC_TIMESTAMP`（容忍时间戳倒退）、`REPLAY_IGNORE_OPEN_ERROR`（打不开的表跳过）、`REPLAY_IGNORE_TRX_ERROR`（单个事务出错继续）、以及它们的合成 `REPLAY_IGNORE_ALL_ERRORS = 0xFF`。`src/binlog.h` 里 `Replay` 的签名带一个可选的进度回调，**说明重放是一个可能很长的过程，调用方需要能看到进度**。

## 关键取舍

**源码事实：** `src/sphinxrt.h` 里 `RtSegment_t final : IndexSegment_c, ISphRefcountedMT` 的成员是 `CSphTightVector<BYTE> m_dWords`、`CSphVector<RtWordCheckpoint_t> m_dWordCheckpoints`、`CSphTightVector<uint64_t> m_dInfixFilterCP`、`CSphTightVector<BYTE> m_dDocs`、`CSphTightVector<BYTE> m_dHits`、`DWORD m_uRows`、`std::atomic<int64_t> m_tAliveRows`、`CSphTightVector<CSphRowitem> m_dRows GUARDED_BY ( m_tLock )`、`CSphTightVector<BYTE> m_dBlobs GUARDED_BY ( m_tLock )`、`m_dKeywordCheckpoints`、两套 `OpenHashTable_T`、`DeadRowMap_Ram_c`、`m_pDocstore`、`m_pColumnar`。`RtSegment_t::GetMergeFactor()` 体只有 `return m_uRows;`。`src/sphinxrt.cpp` 的常量是 `MAX_SEGMENTS=32`、`MAX_PROGRESSION_SEGMENT=8`、`MAX_SEGMENT_VECTOR_LEN=INT_MAX`、`INITIAL_SAVE_RATE_LIMIT=0.5`、`SAVE_RATE_LIMIT_EMERGENCY_STEP=0.05`、`MAX_SAVE_RATE_LIMIT=0.95`；`SIMULTANEOUS_SAVE_LIMIT=2`。`CheckWeCanMerge` 有四个提前 return。`src/binlog.cpp` 里 `BINLOG_VERSION = 17`、`BINLOG_WRITE_BUFFER=256*1024`、`BINLOG_AUTO_FLUSH=1000000`，`StartTransaction` 先记 `m_iLastTransactionStartPos` 再写 `BLOP_MAGIC_TXN_`。

**架构推论：** 「五块分开的只增向量」让每种数据的访问模式各自最优：词区按词序二分、文档区顺序扫、命中区顺序扫、属性区随机访问、blob 区按偏移跳。**代价是跨区关联全靠偏移**，任何一个区的写入逻辑出错都会在没有越界的情况下读出错位数据。

**架构推论：** 「`m_uRows` 不减、`m_tAliveRows` 减」把「物理行数」与「逻辑行数」永久分离。好处是删除零成本、rowid 终生稳定；坏处是**每一处需要「活行数」的代码都必须记得用 `m_tAliveRows` 而不是 `m_uRows`**，混用会算错统计（`CheckSegmentsPair` 里那段 `ESTIMATE` 宏就是按 `iAlive/uRows` 比例估算，一旦两个量搞反，内存估算就会失真）。

**架构推论：** 「合并因子 = 行数」意味着合并策略是纯体量驱动的，**不考虑段的新旧与删除密度**。两条段如果行数接近就会被选来合并，哪怕其中一条满是墓碑；这在写多删少的负载下没问题，在删多写少的负载下会做无用功。

**架构推论：** 「四个退出点」的合并决策把「段太多了」「内存没了」「体量已经形成梯度」三种不同的压力都编码进一个枚举（`CheckMerge_e::MERGE/NOMERGE/FLUSH/FLUSH_EM`），**外部只能看到最终动作，看不到「为什么不做」**。这是一处可观测性债。

**架构推论：** 「binlog 只收回调、不认识段结构」把持久化格式与内存结构解耦。代价是 `fnSaver` 里可以写任意字节，**格式演进的正确性完全依赖那个 lambda，而不是 binlog 框架**——所以 `BINLOG_VERSION` 的注释列表（v13 改 txn 格式、v15 大重构、v16 keywords_v2、v17 KNN chunk span）读起来像一份变更史而不是规范。

**而有一处主核明显更强：「内存段的活行率、删除密度、合并收益都可查询」。** 主核 `engine/db/src/txn/vacuum.c` + `storage/heap_compact.c` 能把死元组比例算到页级，`catalog_stats.c` 让「这张表有多少死元组、上次 vacuum 回了多少」成为可查询状态；Manticore 的 `m_tAliveRows` 只是个原子计数，**「这个段里有多少行是墓碑、合并它值不值」没有任何对外视图**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/sphinxrt.h` | `RtSegment_t` | 五块紧凑向量的段容器 |
| `src/sphinxrt.h` | `RtWord_t` | 词项元数据（文档数、命中数、偏移） |
| `src/sphinxrt.h` | `RtDoc_t` | 文档条目（行号、字段掩码、命中） |
| `src/sphinxrt.h` | `RtWordReader_c` | 词区解码器 |
| `src/sphinxrt.h` | `RtDocReader_c` | 文档区解码器 |
| `src/sphinxrt.h` | `RtHitReader_c` | 命中区解码器 |
| `src/sphinxrt.h` | `RtIndex_i` | RT 索引抽象（Add/Delete/Commit/Optimize） |
| `src/sphinxrt.h` | `BuildBloom` | 供 percolate 剪枝的 n-gram 布隆 |
| `src/sphinxrt.cpp` | `MAX_SEGMENTS` | 32，段数上限 |
| `src/sphinxrt.cpp` | `MAX_PROGRESSION_SEGMENT` | 8，段数梯度的容忍带 |
| `src/sphinxrt.cpp` | `CreateSegmentHits` | 一遍扫描把累加器变成新段 |
| `src/sphinxrt.cpp` | `CopyWord` | 合并时逐词搬运文档串 |
| `src/sphinxrt.cpp` | `MergeSegmentsStep` | 一次段合并步骤的调度 |
| `src/accumulator.h` | `RtAccum_t` | 事务内存态 |
| `src/accumulator.h` | `ReplicationCommand_t` | 待复制的命令 |
| `src/accumulator.h` | `ReplCmd_e` | 命令种类枚举 |
| `src/binlog.h` | `Commit` | 以回调写入的一次事务提交 |
| `src/binlog.h` | `Replay` | 启动期重放 |
| `src/binlog.h` | `NotifyIndexFlush` | 段落盘后的回收通知 |
| `src/binlog.cpp` | `BinlogWriter_c` | 缓冲写 + fsync + 截断回滚 |
| `src/binlog.cpp` | `StartTransaction` | 记录事务起点并写 magic |
| `src/binlog.cpp` | `EndTransaction` | 补 CRC32 并按需溢出写盘 |

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方文档：实时表](https://manual.manticoresearch.com/Creating_a_table/Local_tables/Real-time_table)
- [Manticore 官方文档：binlog 与崩溃恢复](https://manual.manticoresearch.com/Server_settings/Searchd#binlog_path)
- [Sphinx RT 索引设计说明](https://www.sphinxsearch.com/docs/current.html#rt-indexes)

## 与主核 / AI 的关系

Manticore 的「不可变段 + 累加器 + binlog」与主核（`engine/db/`，PostgreSQL 风格）的「堆页 + MVCC + WAL」是两种截然不同的**写入路径组织**。

**其一，不可变性的位置。** Manticore 的段一旦生成就只读，删除只改位图，更新只改属性区（`m_dRows`/`m_dBlobs` 带锁）；主核的 `storage/heap.c` 里元组可原地更新，`txn/mvcc.c` 用 `xmin/xmax` 在元组头里表达版本。**前者把「变」压到极小的一个区，后者把「变」均匀分布到所有页**。

**其二，日志的单位。** Manticore 的 binlog 记录的是「一个已生成段的全量字节」（`BinlogCommit` 里连 `m_dWords` 都整块写），本质是物理级；主核的 `wal/wal.c` 记录的是「哪一页的哪几个字节改了」，是页级 redo。**前者的日志比数据小不了多少，后者的日志小得多但要求页可以随机重放**。

**其三，事务边界的表达。** Manticore 用 `BinlogTransactionGuard_c` 的 RAII 作用域 + 尾部 CRC32 划定事务，事务号是单调 `++( *pTID )`；主核用 `txn/txn.c` 显式 xid，`wal/wal_group.c` 做组提交。**前者的原子性靠「写入字节连续且 CRC 正确」，后者的原子性靠「commit 记录出现」**。

**其四，删除的表达。** Manticore 用 `DeadRowMap_Ram_c` 位图 + `m_tAliveRows` 原子计数，回收靠段合并；主核用 `xmax` 标记 + `txn/vacuum.c` 回收 + `storage/freelist.c` 复用页。**前者是「标记 + 重写整段」，后者是「标记 + 页内整理」**。

**其五，恢复的严格度。** Manticore 的 `ReplayFlags_e` 让调用方选择容忍什么错误（打不开的表、坏事务），`REPLAY_IGNORE_ALL_ERRORS=0xFF` 是明确的「尽力恢复」档位；主核的 `wal/recovery.c` 按 checkpoint + LSN 严格重放，`db_recover.c` 在上层做一致性校验。**前者把恢复策略参数化，后者把恢复语义写死**。

**而有一处主核明显更强：「段的物理与逻辑负载可解释」。** 主核能回答「这张表有多少死元组、上次 vacuum 收了多少、当前有多少页被 pin」，因为 `catalog_stats.c` 与 `common/lockstat.c` 把这些当作一等状态；Manticore 的 `RtIndex_c::GetStatus` 只给总数与死数，**「为什么这个段不该合并」「这次合并预计回收多少」这类问题只能靠读日志里的耗时间接推断**。

**对 agent 工程的 5 条启示：**

1. **不可变快照 + 小可变区。** 把「一次任务产出」做成不可变快照（段），只让少数需要更新的字段保留可变通道，能大幅降低并发与回滚的复杂度。
2. **删除要 O(1)，回收交给合并。** 位图 + 计数是删除的正确形状；不要在删除路径上做整理，那是合并/清理任务的职责。
3. **阈值决策要写清每个退出点。** `CheckWeCanMerge` 的四个 return 各有名字与理由；agent 的调度器也该让「没有动作」成为一个带原因的显式返回值，而不是静默返回。
4. **持久化层只收回调。** 让日志框架接收 `fnSaver` 而不是具体结构，格式演进就只需改一处 lambda——但必须同时维护一份版本变更史。
5. **重复提供容错档位。** `ReplayFlags_e` 的三个位让「严格恢复」与「尽力恢复」成为同一份代码的两种调用方式，比写两套恢复逻辑可靠。
