---
project: rocksdb
feature: write-batch
title: 写批处理与原子序号分配
page_type: feature
schema_version: 2
refs:
  - path: db/write_batch.cc
    symbols: [WriteBatch, Iterate, InsertInto, Put, Delete, SetSequence]
---

<figure class="wiki-viz" data-viz="rocksdb-a01-write-batch" data-kind="flow-chart" data-title="写批处理与原子序号分配：WriteBatch 的 12 字节头与变长记录"></figure>

## 一句话职责


把一组 Put/Delete/Merge 操作打包成一段连续的字节缓冲区，用单一序列号区间保证「整批要么全可见、要么全不可见」。

把一组 Put/Delete/Merge 打包成一段带头的连续字节串（12 字节头 + 变长记录），用批级序号区间保证整批原子可见，并作为 WAL、MemTable、事务与恢复共用的唯一中间表示。

## 先讲个场景

你在自己的服务里要把三条修改原子地落进 RocksDB：先 `Put("acct:1", "100")`，再 `Put("acct:2", "100")`，最后 `Delete("acct:old")`。所谓「原子」，是说对任何读线程、以及任何时刻的崩溃恢复而言，这三条要么全部可见、要么全部不可见。

RocksDB 的做法是不逐条写入，而是先在内存里攒出一个 `WriteBatch`：前 8 字节放整批的起始序号，接着 4 字节放条数，后面是三条首尾相接的变长记录。然后一次 `DB::Write` 把这段字节原样交给写线程组——先作为一条日志 payload 写进 WAL，再由 `WriteBatchInternal::InsertInto` 逐条灌进 MemTable。

这段字节串有多重要？它是「用户语义」与「存储引擎三元组（序列号、类型、键值）」之间唯一的中间表示。事务的预写集合、恢复时的重放、WAL 的内容、MemTable 的输入、甚至事务冲突检查的输入，全都是同一种格式——`WriteBatch::rep_`。看懂这十几个字节的头和一条 record 的布局，就看懂了 RocksDB 的整条写路径。

## 数据结构长什么样



### `rep_`：一个 `std::string` 装下整批

`WriteBatch` 的成员核心只有一个 `std::string rep_`，外加可选的 `protection_info_`（pessimistic 事务的写冲突跟踪）。`rep_` 的前 12 字节是定长头，之后是 `count` 条变长记录：

| 偏移 | 宽度 | 字段 | 访问器 |
|---|---|---|---|
| 0..7 | 8 | `sequence`（fixed64，小端） | `WriteBatchInternal::Sequence` / `SetSequence` |
| 8..11 | 4 | `count`（fixed32，小端） | `WriteBatchInternal::Count` / `SetCount` |
| 12.. | 变长 | `record[count]` | `WriteBatchInternal::Iterate` 顺序解析 |

`kHeader` 常量为 12，`GetFirstOffset()` 返回的就是它。`Size()` 即 `rep_.size()`。构造函数可以带一个 `reserved_bytes` 预分配容量，避免追加时反复扩容。

### 一条 record：1 字节标签 + 若干 varstring

每条记录的布局取决于第一个字节——值类型标签 `kType*`。后面跟着的字段统一用 `varstring` 编码：先一个 `varint32` 长度，再原始字节。这样 key/value 都可以是任意二进制，长度只在小值上花 1 字节。

- `kTypeValue`：`tag + varstring(key) + varstring(value)`
- `kTypeDeletion` / `kTypeSingleDeletion`：`tag + varstring(key)`
- `kTypeMerge`：`tag + varstring(key) + varstring(value)`
- `kTypeRangeDeletion`：`tag + varstring(begin_key) + varstring(end_key)`
- 带列簇的变体（`kTypeColumnFamilyValue` 等）：`tag + varint32(cf_id) + 其余同上`
- 事务标记：`kTypeBeginPrepareXID` / `kTypeEndPrepareXID` / `kTypeCommitXID` / `kTypeRollbackXID`，后跟 `varstring(name)`，部分带 `varstring(write_batch payload)`（如 WritePrepared 的提交里带着被提交批的序号）

### `SavePoint`：指向 `rep_` 内部的「书签」

`struct SavePoint` 有三个字段：`size_t size`（当时的 `rep_` 长度）、`uint32_t count`（当时的条数）、`uint32_t content_flags`（当时的位掩码）。`WriteBatch::SetSavePoint()` 记下当前位置，`RollbackToSavePoint(sp)` 把 `rep_` 截回 `size`、把 count 恢复成 `count`、把 content_flags 恢复成旧值。因为整批就是一段线性字节，回滚只需一次 `resize`——不需要对象级的撤销日志。

### `ContentFlags`：用位掩码概括整批内容

`BatchContentClassifier` 是一个 `WriteBatch::Handler`，它遍历一遍批，把「这批有没有 Put / Delete / SingleDelete / Merge / BeginPrepare / Commit / Rollback / Noop」记成 `uint32_t content_flags` 的各一位（`HAS_PUT`、`HAS_DELETE`、`HAS_SINGLE_DELETE`、`HAS_MERGE`、`HAS_BEGIN_PREPARE`、`HAS_END_PREPARE`、`HAS_COMMIT`、`HAS_ROLLBACK`、`DEFERRED` 等）。上层据此判断这批只含删除（可不查读）、是空批（`kTypeNoop` 占位，用于读己之写空批的序号推进）还是需要特殊处理的预提交。

### `MemTableInserter`：Handler 的具体实现

`WriteBatchInternal::InsertInto` 构造的 `MemTableInserter` 继承自 `WriteBatch::Handler`，持有 `sequence_`（下一条要用的序号）、`cf_mems_`（列簇到 MemTable 的映射）、`recovering_log_number_`、`db_`、`has_valid_writes_` 等字段。它每收到一条 `PutCF` 就调用一次 `MemTable::Add(sequence_++, value_type, key, value)`；序号在这里自增，而不是存在于每条记录里。

### 两条容易忽略的约束

第一，整个 `rep_` 的容量在追加时按 `std::string` 的倍增规则增长；`WriteBatch` 构造时可传 `reserved_bytes` 一次性预留，`Clear()` 只把长度归零而不释放容量，便于复用同一个批对象。第二，`WriteBatch` 的拷贝是深拷贝（拷贝 `rep_`），但 `Slice` 视图（`GetData()` 返回的东西）指向 `rep_` 内部，批对象一旦追加导致重分配，旧的 `Slice` 立即失效——所以写路径上拿到 `Slice` 后必须在同一次写内用完。

### 批与 WAL 记录不是一回事

`WriteBatch` 是一个逻辑对象，它的 `rep_` 被嵌进 WAL 记录时会再套一层日志记头：校验和、长度、类型，以及可能的压缩。WAL 记录可以跨物理块而分段成若干 fragment，读回来再拼成一条完整记录；`WriteBatch` 本身不知道自己被怎样分片。恢复时，日志层先拼出完整的 `rep_`，交回 `WriteBatch` 解析，两层格式各管一段。

## 机制是什么


**RocksDB 的所有写入都先构造一个 `WriteBatch`，再走统一的写路径**。无论是用户直接调用 `DB::Put`，还是事务层、恢复回放、批量导入，最终都落到 `WriteBatch` 上。**它是「写操作的中间表示」**。

**核心数据结构极其紧凑**：`WriteBatch::rep_` 的布局在 `db/write_batch.cc` 文件头以注释形式写得很清楚——`sequence: fixed64`、`count: fixed32`、`data: record[count]`。每条 record 以一个类型字节开头，后面跟 varstring（varint32 长度 + 字节）。类型包括 `kTypeValue`、`kTypeDeletion`、`kTypeSingleDeletion`、`kTypeRangeDeletion`、`kTypeMerge`、带 ColumnFamily 前缀的变体，以及事务用的 `kTypeBeginPrepareXID` / `kTypeEndPrepareXID` / `kTypeCommitXID` / `kTypeRollbackXID` 等。**「一个字节的类型标签 + 变长字符串」让批处理既紧凑又可扩展**。

**原子性来自序列号的分配方式**：`WriteBatchInternal::SetSequence(b, seq)` 把起始序号写进 `rep_` 的前 8 字节，批次内第 i 条记录的内键序号是 `seq + i`。`MemTable::Add` 用 `PackSequenceAndType(s, type)` 把序号和值类型打进内键尾部 8 字节，Comparator 按「user key 升序、sequence 降序」排序。**同一批次的所有记录在逻辑上拥有连续且单调递增的序号**，因此快照在任一序号边界上看到的一定是「整批之前」或「整批之后」，不会看到半批。

**批次的头部两个字段各有用处**：`count` 让 `Iterate` 不必先扫描就能预知记录条数；`sequence` 让重放无需额外分配——恢复时把 WAL 里记录的起始序号写回 `rep_` 头部，批次内每条记录就能还原成崩溃前的原始版本。**「序号可持久化」是恢复能保持 MVCC 语义的前提**：如果序号在重放时重新分配，快照读到的版本关系会全部错位。

**`ContentFlags` 位掩码是第三个设计点**：文件内部用 `ContentFlags` 枚举把批次内容压成单个 `uint32_t`——`DEFERRED`、`HAS_PUT`、`HAS_DELETE`、`HAS_SINGLE_DELETE`、`HAS_MERGE`、`HAS_BEGIN_PREPARE`、`HAS_END_PREPARE`、`HAS_COMMIT`、`HAS_ROLLBACK`、`HAS_DELETE_RANGE`、`HAS_BLOB_INDEX`、`HAS_BEGIN_UNPREPARE`、`HAS_PUT_ENTITY`、`HAS_TIMED_PUT`。`BatchContentClassifier` 实现 `WriteBatch::Handler` 的全部回调，每个回调只做 `content_flags |= …` 并返回 `OK`。**「这批写里有什么」可以在不构造中间对象的前提下被问出来**，上层据此选择写路径与前置校验策略。

**全局序号与批内序号的关系是第四个设计点**：批次只携带起始序号，批内偏移即记录索引，因此一个批次在序号空间里是一段连续区间——**快照只要记住一个数字就能表达一个一致点**。代价是批次不能嵌套、也不能跨批次复用序号；事务的 prepare/commit 之所以需要专门的记录类型，正是因为它们要突破「一个批次一个区间」这个模型。

### 一段字节，三种消费者

同一份 `rep_` 在写路径上被读三遍：写 WAL 时作为不透明的 `Slice` 整段拷贝；写 MemTable 时由 `MemTableInserter` 逐条解析；`BatchContentClassifier` 再遍历一遍算出内容位掩码。三处都不复制或改写批的字节本身，这就是「中间表示统一」带来的零重复编码。

## 怎么实现的


**`WriteBatch::Put` / `Delete` 只是往 `rep_` 追加记录**。以 `Put` 为例（`db/write_batch.cc`）：它先检查 column family 与 key/value 大小（受 `kMaxWriteBatchKeySize` 约束，保证加上 8 字节内键后仍不超过 `uint32_t`，这是 BlockBuilder 的假设），然后 `rep_.append` 类型字节与两个 varstring。没有内存中的对象树——**整个批次就是一坨字节**，这正是它能高效跨线程传递、直接写进 WAL 的原因。

**`WriteBatch::Iterate(Handler*)` 是消费者接口**（`db/write_batch.cc`）。它解析 `rep_`，对每条记录按类型调用 handler 的对应方法：`PutCF` / `DeleteCF` / `SingleDeleteCF` / `DeleteRangeCF` / `MergeCF` / `MarkBeginPrepare` / `MarkCommit` 等。文件内部定义了 `BatchContentClassifier : public WriteBatch::Handler`，用 `content_flags |= ContentFlags::HAS_PUT` 这样的位标记统计批次含哪些操作类型——**这是 visitor 模式的一个真实用例**：同一个批次，WAL writer 遍历它写日志，memtable inserter 遍历它插数据，classifier 遍历它做预检查。

**`WriteBatchInternal::InsertInto`（`db/write_batch.cc` 起）是把批次灌进 memtable 的入口**。它构造 `MemTableInserter` handler，在 `Iterate` 的回调里对每个 key 调用 `MemTable::Add(s, type, key, value, ...)`，其中 `s` 就是批次起始序号加条目索引。写线程并发插入时走 `InsertKeyConcurrently`，并把计数累积到 `MemTablePostProcessInfo` 里批量合并，避免每条记录都做原子加法——**这是在热路径上「把原子操作从每条降到每批」的经典优化**。

**`SetSequence` 与 `Sequence` 是一对内部 accessor**，直接读写 `rep_` 头部的 fixed64。写路径在拿到 WriteThread 分配的序号后调用 `SetSequence`；恢复路径在重放 WAL 时也要恢复每个记录的原始序号。**「序号是批级的，不是记录级的」让原子性几乎免费**。

**类型与数据的编码顺序**：每条 record 先写类型字节，再按类型写入 varstring。`kTypeValue` 是「类型 + key + value」，`kTypeDeletion` 是「类型 + key」，带 CF 的变体在类型字节后先跟 `varint32` 的 column family id；`varstring` 是 `varint32 length + data`。**「变长长度 + 紧随数据」让解析不需要额外索引，顺序扫过即可**，也让 `Iterate` 能对任意前缀做部分回放。

**`Iterate` 与 `InsertInto` 的分工**：前者只负责解析与分发，不碰存储；后者提供 `MemTableInserter` 作为回调实现，把每条记录翻译成 `MemTable::Add`。**「解析」与「落库」分离，让同一批次可以被不同 handler 消费**：WAL writer 用它写日志、memtable inserter 用它写内存、classifier 用它做分类、事务层用它做冲突检查。这是 visitor 模式在存储引擎里最有价值的地方——**一个中间表示，多个后端，零重复解析**。

### 关键函数之间的调用关系

`DB::Write` → `WriteImpl` → `WriteToWAL`（写日志）→ `WriteBatchInternal::InsertInto` → `WriteBatchInternal::Iterate` → `MemTableInserter::PutCF/DeleteCF/...` → `MemTable::Add`。`SetSequence` 在 `WriteThread` 分配序号之后、写 WAL 之前调用；`SetCount` 则在每次 `WriteBatchInternal::Put/Delete/...` 追加完后立即调用。`WriteBatchInternal::InsertInto` 另有带 `ConcurrentMemtableWrite` 参数的重载，供 `allow_concurrent_memtable_write` 打开时的并发插入使用。

## 一次操作里数据怎么变


### 三步 Put 之后的字节视图

假设起始序号被写作 `S = 1000`，下面三次调用依次落在同一个 `WriteBatch` 上（`Put` 都针对默认列簇）：

1. `Put("k1", "v1")`：`rep_` 从 12 字节长到 `12 + 1 + (1+2) + (1+2) = 19` 字节。头里 `sequence=1000`、`count=1`；数据区是 `01 02 6b 31 02 76 31`（`kTypeValue`、长度 2 的 `k1`、长度 2 的 `v1`）。
2. `Delete("k2")`：`count=2`，追加 `0b 02 6b 32`（`kTypeDeletion` + 长度 2 的 `k2`）。此时共 22 字节。
3. `Put("k3", "v3")`：`count=3`，追加一条 Put 记录。

此时若再调用 `SetSavePoint()` 记下 `size=28`、`count=3`，接着 `Put("k4","v4")`，随后 `RollbackToSavePoint()`：`rep_` 被 `resize(28)` 截回，`count` 改回 3，`rep_` 在字节层面与保存点之前完全一致。

### `DB::Write` 之后：批头序号被改写，批内容原样复制

`WriteBatch` 在构造时 `sequence=0`，真正被分配序号是在写线程组里：`WriteThread::EnterAsBatchGroupLeader` 给每个 Writer 分配批头序号并用 `SetSequence` 写回 `rep_`。于是第 1 条记录拿 `seq+0`，第 2 条拿 `seq+1`，第 3 条拿 `seq+2`——序号不写进数据区，只靠「批头 + 下标」算出来。

写 WAL 时，`WriteToWAL` 把整段 `rep_` 作为 `Slice` 交给 `log::Writer::AddRecord`，日志记录自带 CRC 与长度前缀；同一份 `Slice` 直接 `memcpy` 进 WAL 的日志缓冲区，不做重新编码。

写 MemTable 时，`InsertInto` 用 `MemTableInserter` 从偏移 12 开始逐条解析：第 0 条以 `sequence_ = seq` 调 `MemTable::Add`，然后 `sequence_++`；第 1 条用 `seq+1`，依此类推。每条记录最终变成 MemTable 里一个内键：`user_key` + 8 字节 `PackSequenceAndType(seq, type)` 尾部，值就是原始的 value 字节。

### 崩溃恢复时的变化

恢复线程读 WAL：一条完整的日志记录其 payload 就是一个 `WriteBatch` 字节串，起始序号已经在批头里。它直接 `SetSequence(wb, batch_seq)`（保持原值），再 `InsertInto` 灌进新的 MemTable。同一条记录的所有版本于是拥有与崩溃前完全相同的序号，已有快照与版本可见性不会错位。

### 一批写失败会怎样

- 若 `count` 与解析出来的记录条数不符、或遇到未知 tag：`Iterate` 返回 `Status::Corruption`，`InsertInto` 把这个错误往上抛给 `DB::Write`，该批的 MemTable 插入被标记失败。
- 若 `rep_` 小于 12 字节（头都不完整）：`Sequence`/`Count` 无从读起，`Iterate` 直接判定损坏。
- 若某条 key 超过 `kMaxWriteBatchKeySize`：`Put` 返回 `Status::InvalidArgument`，批不会被改动——检查发生在追加之前。

### 批内回退与清空

`Clear()` 把 `rep_` 截回 `kHeader` 并把 count 置零、sequence 置零；`SetSavePoint`/`RollbackToSavePoint` 则是批内局部回退——只有 `resize` 与两个整数赋值，没有逐条撤销。恢复过程中如果读到一条损坏日志，恢复线程会停在损坏处，已经 `InsertInto` 进去的记录保留原有起始序号。

## 边界与常见误解

1. **「`WriteBatch` 是一个事务」——不是。** 它只是「一批按同一序号区间写入的记录」。跨批的隔离、冲突检测、回滚与锁，由事务层（`WritePrepared`/`WriteUnprepared`/`PessimisticTransaction`）在 WriteBatch 之外完成；`WriteBatch` 只提供字节格式与 `SavePoint` 的局部回退。
2. **「批的原子性靠锁」——不靠。** 批内记录共享连续的序号区间，读者按快照序号过滤版本，天然看不到半批；WAL 记录的完整性由日志层的 CRC 与长度前缀保证。锁是并发写线程之间的互斥，不是原子性的来源。
3. **「每条记录里都存着序号」——不存。** 序号只在批头 12 字节里出现一次，批内第 i 条由 `sequence + i` 推出。这也是为什么把一个已经写过的批再 `InsertInto` 一次，会产生与原来同序号的另一份记录。
4. **「`WriteBatch` 的 `count` 只是提示」——不是。** `Iterate` 以 `count` 为循环次数，解析完若字节有剩余或提前耗尽，都算损坏；`count` 是格式的一部分，由 `SetCount` 在每次追加后更新。
5. **「可以直接改 `rep_` 做批内编辑」——不推荐。** `rep_` 是私有成员，公共 API 只有 `Put`/`Delete`/`Merge`/`Clear`/`SetSavePoint`/`RollbackToSavePoint`/`Iterate`/`GetData`；`GetData()` 只给出只读 `Slice` 视图。
6. **「`disableWAL` 之后批仍然原子」——在进程不崩溃的前提下成立。** 跳过 WAL 的批在 MemTable 里依旧共享序号区间，但进程崩溃后整批丢失（不是部分丢失），这依赖写内存表过程本身不会半途抛出可恢复错误。

## 关键取舍


**源码事实：** `db/write_batch.cc`文件头注释了 `WriteBatch::rep_` 布局：`sequence: fixed64 / count: fixed32 / data: record[count]`，record 类型覆盖 `kTypeValue` / `kTypeDeletion` / `kTypeSingleDeletion` / `kTypeRangeDeletion` / `kTypeMerge` 及 ColumnFamily、事务 Prepare/Commit/Rollback 变体。`kMaxWriteBatchKeySize = uint32_max - kNumInternalBytes`带注释「so ensure the result still fits in uint32_t (a BlockBuilder assumption)」。`WriteBatch::Iterate` 在，`WriteBatchInternal::SetSequence` 在，`WriteBatch::Put` 在，`WriteBatchInternal::InsertInto` 在。`BatchContentClassifier` 用 `content_flags |= ContentFlags::HAS_PUT` 等位标记分类。

**架构推论：** 「字节缓冲区而非对象树」让批次可以零拷贝地跨越 WAL、memtable、事务三层——**表示统一是低开销的前提**。

**架构推论：** 「批级序号 + 内键编码」让快照原子性成为数据结构的内生性质，不需要额外提交标记——**用排序规则表达时间语义**。

**架构推论：** 「varstring + 类型字节」是可演进的格式：新增操作类型只需新标签，旧 reader 可按规则跳过——**格式扩展性来自标签化**。

**架构推论：** 「key 大小受 BlockBuilder 约束」说明上层写入格式被下层存储格式反向约束——**分层不是单向的，底层格式会向上冒泡成 API 限制**。

**而有一处主核明显更强：「批次内的类型安全与约束校验」。** RocksDB 的 `WriteBatch` 是一个类型字节 + 裸字节的缓冲区，合法性主要在运行时由 `Iterate` 的 handler 判断；主核的 `storage/batch.c` 在批处理结构里保留明确的操作类型与字段，配合 catalog 的类型定义在写入前就能校验。对 agent 工程而言，**「批处理的表示要与校验点对齐」比「表示越紧凑越好」更值得警惕**。

对 agent 工程最直接的价值有五条。其一，**「批级原子序号」**：agent 的多步工具调用要绑一个逻辑版本，而不是每步各自编号。其二，**「中间表示统一」**：LLM 工具调用、缓存、回放共用一种紧凑格式。其三，**「visitor 模式消费同一批次」**：不同后端（日志/索引/校验）遍历同一结构。其四，**「格式标签化」**：新增动作类型不改主体布局。其五，**「底层格式会反向约束 API」**：设计 agent 消息格式时要考虑下游存储上限。

### 为什么不做成结构化的 op 列表

结构化的 op 列表（每条一个对象）便于前置校验，但需要逐条分配内存、并且写 WAL 时还要重新序列化。RocksDB 选择「一次序列化、多处只读」，把校验推迟到解析期；代价是类型错误的批次只能在 `Iterate` 时被发现，收益是写路径上没有额外的编码与分配。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `db/write_batch.cc` | `WriteBatch` | 字节缓冲区形式的批量写表示 |
| `db/write_batch.cc` | `Iterate` | visitor 遍历，分发到各操作 handler |
| `db/write_batch.cc` | `InsertInto` | 把批次灌入 memtable |
| `db/write_batch.cc` | `SetSequence` | 写批级起始序号 |
| `db/write_batch.cc` | `Put` / `Delete` | 追加记录 |

### 相关文件与符号速查

- `db/write_batch.cc`：`WriteBatch` 全部成员函数、`WriteBatchInternal` 的静态访问器与 `Iterate`/`InsertInto`、`MemTableInserter`、`BatchContentClassifier`、`SavePoint` 的实现；文件头注释给出 `rep_` 布局规范。
- `db/write_batch_internal.h`：`kHeader`、`Count`/`SetCount`/`Sequence`/`SetSequence`、`InsertInto` 的声明与内联实现。
- `db/write_thread.cc`：`WriteThread::EnterAsBatchGroupLeader` 分配批头序号并调用 `SetSequence`。
- `db/db_impl/db_impl_write.cc`：`WriteImpl` 把批交给 WAL 与 `InsertInto`。
- `include/rocksdb/write_batch.h`：公共接口 `Put`/`Delete`/`Merge`/`SingleDelete`/`DeleteRange`/`SetSavePoint`/`RollbackToSavePoint`/`Iterate`/`GetData`。

## 参考



- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [WriteBatch 源码：db/write_batch.cc](https://github.com/facebook/rocksdb/blob/main/db/write_batch.cc)
- [RocksDB Wiki: Write Batch](https://github.com/facebook/rocksdb/wiki/Write-Batch)
- [LevelDB 实现解析：WriteBatch](https://github.com/google/leveldb/blob/main/db/write_batch.cc)

- [RocksDB 头文件 write_batch.h](https://github.com/facebook/rocksdb/blob/main/include/rocksdb/write_batch.h)
- [LevelDB WriteBatch 文档与实现对照](https://github.com/google/leveldb/blob/main/include/leveldb/write_batch.h)

- [RocksDB Wiki：WriteBatch 与写路径](https://github.com/facebook/rocksdb/wiki/Write-Batch)
- [RocksDB 源码仓库（db/write_batch.cc 所在目录）](https://github.com/facebook/rocksdb/tree/main/db)

## 与主核 / AI 的关系


RocksDB 的 `WriteBatch` 与主核（多模态数据库内核 `engine/db/`）的 `storage/batch.c` 在「**如何把一组操作打包成一次原子提交**」这个问题上同构，但两者对「批次是什么」的理解完全不同。

**「批级序号保证原子性」在主核里有精确对应：WAL 组和事务提交。** 主核 `wal/wal.c` 用组提交把一批记录的 LSN 绑在一起，`txn/txn.c` 用 xid 显式标识事务边界——**「原子性的载体是事务 ID 与 WAL 组」**。RocksDB 则把它压缩成一个 fixed64 起始序号——**更紧凑，但也更依赖序号空间的全局单调性**。

**「字节缓冲区而非对象树」在主核里有对照：主核的 `storage/batch.c` 保留操作的结构化表示。** 这让 `query/exec_write.c` 能在执行前检查类型与约束，而不必先遍历字节流——**「表示越结构化，前置校验越容易」**。

**「visitor 模式消费同一批次」在主核里有对应：SPI 层的 `storage_am.h` 与 `index_am.h`。** 同一个元组既走 heap AM 又走 index AM，靠的是统一回调接口——**「一个结构、多种消费者」是存储引擎的通用纪律**。

**「格式标签化」在主核里有对应：`wal_hdr.h` 的记录类型字段与 `catalog` 的 OID 类型标记。** **新操作类型通过新标签加入，旧 reader 按规则处理**。

**「底层格式反向约束 API」在主核里有教科书级对应：`pager.c` 的页大小决定 `heap.c` 的元组上限，进而决定 `record.c` 的变长字段策略。** **RocksDB 的 `kMaxWriteBatchKeySize` 被 BlockBuilder 的 uint32 假设反向约束，是同一现象**。

**对 agent 的启示**：agent 的「批量工具调用」应绑定一个逻辑版本（对应 RocksDB 序号 / 主核 xid），而不是每个工具各自编号；**否则快照与回滚无法定义**。

### 与主核的写路径对照小结

主核（`engine/db/`）把一批写表示成显式的操作数组并保留类型字段，执行前就能对照 catalog 校验；RocksDB 则把一批压成字节串并在消费端解析。两者共享的原则是：原子性由「一个连续的版本区间」承载，而不是由逐条提交承载。对 AI 应用而言，这对应「工具调用批次要么整体生效、要么整体回滚」的语义设计——版本号在批次边界上分配一次，而不是每步各分一次。

