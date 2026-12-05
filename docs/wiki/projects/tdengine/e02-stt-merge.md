---
project: tdengine
feature: stt-merge
title: STT 文件分级合并
page_type: feature
schema_version: 1
refs:
  - path: source/dnode/vnode/src/tsdb/tsdbMerge.c
    symbols: [tsdbMerge, tsdbDoMerge, tsdbMergeFileSet, tsdbMergerOpen]
  - path: source/dnode/vnode/src/tsdb/tsdbMergeTree.c
    symbols: [tMergeTreeOpen2, tMergeTreeNext, tMergeTreeAddIter, tLDataIterNextBlock]
  - path: source/dnode/vnode/src/tsdb/tsdbCommit2.c
    symbols: [tsdbCommitFileSet, tsdbCommitOpenReader, tsdbCommitFileSetEnd]
  - path: source/dnode/vnode/src/tsdb/tsdbFSet2.c
    symbols: [tsdbTFileSetEdit, tsdbTFileSetApplyEdit, tsdbSttLvlRemoveFObj]
  - path: source/dnode/vnode/src/tsdb/tsdbSttFileRW.c
    symbols: [tsdbSttFileReaderOpen, tsdbSttFileWriteBlockData]
---
## 一句话职责

合并把 L0 层的小 STT 文件按阈值归并成更高层的 STT 或数据文件，并维护多路归并的游标。它的目的是控制文件数量与「同一时间范围的数据分散在多少个文件里」。它不接收写入，也不推进提交版本。

## 机制是什么

**合并的两侧是「读侧多路归并」与「写侧单个新文件」。** `tMergeTreeOpen2` 打开一棵归并树（多个输入游标 + 比较器），`tMergeTreeAddIter` 逐个加输入迭代器，`tMergeTreeNext` 推进到下一行（内部选最小时间戳的那个输入）。写侧是 `tsdbSttFileWriteBlockData` 写新文件。**这就是标准的外部归并排序，只是输入来自多个已排序文件**。

**归并按「表」而不是按「文件」组织。** `tMergeTreeConf` 里有一项是「表的 stt 数据信息」，说明归并的最小单位是「同一张表在多个文件里的数据」。**这很关键**：不同表的数据时间戳可能交错，但归并时不能混在一起排序 —— 每张表独立归并才能保证输出文件里「同表数据时间有序」。

**合并的触发依据是层级与文件数。** `tsdbTFileSetGetSttLvl` 按层取文件列表，某层文件数超过阈值就触发合并。**层级结构让合并呈阶梯状**：L0 满了合成 L1，L1 满了合成 L2，最终合成数据文件。**好处是每份数据被重写的次数是 O(log N)**，而不是每来一个新文件就全量重写。

**合并的文件集变更是原子提交。** `tsdbMergeFileSet` 走的是 `tsdbTFileSetEdit`（编辑）→ `tsdbTFileSetApplyEdit`（应用）。**这与 b01 篇讲的「编辑 + 提交」两段式是同一套机制** —— 合并产出新文件后，用一次编辑把「删旧文件 + 加新文件」打包提交，保证读者要么看到全旧要么全新。

**删除旧文件靠引用计数延迟。** `tsdbSttLvlRemoveFObj` 从层级里移除文件对象引用，但物理删除要等引用计数归零 —— 因为此时可能有读者持有旧文件集的快照。

**合并要处理「同时间戳去重」。** 多路归并时若两个文件有同一时间戳的行，输出只能保留一条（按写入版本或后续覆盖规则）。**这是合并里最容易出错的逻辑** —— 保留哪一条直接影响查询结果。

**合并可以中断且可恢复。** `tsdbMergerOpen` 里记录了 `merger->cid = tsdbFSAllocEid(merger->tsdb->pFS)`（分配一个编辑 id），若合并中途崩溃，未提交的编辑会被丢弃，已达到的中间文件成为孤儿等待清理。**「未提交即无效」让合并不需要回滚逻辑**。

**合并的规模有上下界。** `merger->maxRow` 与 `merger->minRow` 来自配置（`tsdbCfg.maxRows` / `minRows`），决定单个输出文件的行数范围。**太小则文件过多，太大则合并一次耗时过久且内存压力大**。

## 怎么实现的

**合并的完整流程**：触发（某层文件数超阈值）→ `tsdbMergerOpen` 初始化（分配编辑 id、读配置）→ `tsdbMergeFileSetBegin`（三步：打开读游标 `tsdbMergeFileSetBeginOpenReader`、打开归并迭代器 `tsdbMergeFileSetBeginOpenIter`、打开写游标 `tsdbMergeFileSetBeginOpenWriter`）→ `tsdbDoMerge` 循环归并 → `tsdbMergeFileSetEnd`（关闭写、提交编辑）→ 引用计数归零后删旧文件。

**三步打开的顺讯有讲究。** 先开读（拿到输入文件列表并 pin 住）、再开归并（按读游标建树）、最后开写（分配新文件）。**先读后写**是因为写文件的命名与元数据需要知道输入集合；**若先开写再开读，输入集合可能在中间被别的合并改掉**。

**`tsdbDoMerge` 是主循环。** 它反复调 `tMergeTreeNext` 拿下一行，写进输出游标，直到归并树耗尽。**中间要定期检查是否应该切新输出文件**（达到 `maxRow` 上限）。

**归并的比较器是「表 id + 时间戳」。** 先按表分组（不同表的数据不能交错），组内按时间戳升序。**这决定了输出文件里数据的物理布局**：同表数据连续且时间有序，这是后续查询能按时间范围裁剪的前提。

**`tLDataIterNextBlock` 是底层块读取。** 归并单元是「块」而不是「行」—— 每次从某个输入文件读一块，在块内逐行推进。**按块而非按行读，是为了让顺序 IO 的收益最大化**。

**合并的结果写入后要更新文件集。** `tsdbCommitFileSet` 把新的文件集落盘（写 `current.json`），`tsdbCommitOpenReader` 让后续读能用新视图，`tsdbCommitFileSetEnd` 完成切换。**这三步的顺序保证「先落盘再切视图」**，崩溃时以磁盘为准。

**合并优先级由层级决定。** 一般策略是「先合低层」（L0 文件最多最碎），因为低层文件的查询开销最大。**但也要考虑「合并收益」**：两个已经很满的文件合并收益低于两个小文件。

## 关键取舍

**源码事实：** `tMergeTreeOpen2` / `tMergeTreeAddIter` / `tMergeTreeNext` 是多路归并树的三件套；归并按「表」分组而非全局排序（`SMergeTreeConf` 含 `SSttDataInfoForTable`）；`tsdbTFileSetEdit` / `tsdbTFileSetApplyEdit` 是文件集变更的两段式；`tsdbMergerOpen` 分配 `cid = tsdbFSAllocEid`，未提交的编辑在崩溃后会被丢弃；`merger->maxRow` / `minRow` 来自 `tsdbCfg.maxRows` / `minRows`；`tLDataIterNextBlock` 按块读；`tsdbCommitFileSet` → `tsdbCommitOpenReader` → `tsdbCommitFileSetEnd` 是提交三步。

**架构推论：**

- **阶梯式合并让写放大是 O(log N)，这是 LSM 系结构的核心优势。** 每份数据从 L0 走到最终数据文件要经过 log(N) 次重写。**代价是读时要查多层**（b01 篇说的三级裁剪）。**这是时序存储最根本的读写权衡**，没有免费方案。
- **「按表归并」而非「全局归并」是时序数据的特殊需求。** 不同表的时间戳范围可能完全重叠（各设备独立采集），若全局归并会让输出文件里交替出现不同表的数据，破坏「同表时间连续」的局部性。**代价是归并树要按表建**，一个 vnode 有十万表就意味着十万棵归并树 —— 实际实现必然是「按需为有数据的表建树」。
- **「未提交即无效」让合并无需回滚，这是重大简化。** 合并产出新文件、提交编辑、删旧文件 —— 中途任何一步失败，只要编辑没提交，新文件就是孤儿（可清理），旧文件仍是权威。**这比「先删后建」或「就地改写」安全得多**。
- **引用计数延迟删除是并发安全的必要条件。** 合并删旧文件时读者可能还在读。**没有引用计数就必须「停止服务 → 合并 → 恢复服务」，代价不可接受**。
- **`maxRow` / `minRow` 的配置直接决定「合并频率」与「查询性能」的平衡。** 文件太小 → 查询要打开很多文件；文件太大 → 单次合并耗时长、内存压力大。**这个参数没有普适值**，必须按写入速率与查询模式调。
- **同时间戳去重是合并里最隐蔽的正确性风险。** 多文件有同时间戳的行时，保留哪一条决定了查询结果。**实现必须明确「按版本号去重」还是「按写入顺序去重」**，且这个规则要与乱序写入的覆盖语义一致。

**而有一处主核明显更强：** 主核 `engine/db/` 的存储是**B+ 树 + 页**的结构：数据插入即定位到页，页满了分裂，**不存在「多份副本需要在后台合并」这个概念** —— 「同一行数据在哪个页」由索引唯一确定，读到的一定是最新版本（靠 MVCC 判定）。TDengine 的 TSDB 因为「写入只追加、不改旧文件」，必须靠后台合并把多份副本收敛 —— **同一份数据在合并完成前，可能存在于内存表、L0 STT、L1 STT、数据文件四处**，读时要归并全部来源。**同一个「读到最后写入的值」的问题，在主核里靠一次 B+ 树查找 + MVCC 判定，在 TDengine 里要靠多路归并 + 时间戳去重。** 主核的代价是写时的随机 IO（页分裂），TDengine 的代价是读时的多源归并。**这是「写优化」与「读优化」的经典分野**，没有通用最优解 —— 时序场景写入量远大于读取量，所以选写优化是对的。

## 源码落点

- `source/dnode/vnode/src/tsdb/tsdbMerge.c` —— 合并主体。`tsdbMerge`（入口）、`tsdbDoMerge`（主循环）、`tsdbMergeFileSet`（文件集变更）、`tsdbMergerOpen`（初始化，含 `tsdbFSAllocEid` 分配编辑 id）、`tsdbMergeFileSetBegin`（三步打开：reader / iter / writer）、`tsdbMergeFileSetEnd`（收尾提交）。
- `source/dnode/vnode/src/tsdb/tsdbMergeTree.c` —— 归并树。`tMergeTreeOpen2`（按配置建树）、`tMergeTreeAddIter`（加输入）、`tMergeTreeNext`（推进一行）、`tLDataIterNextBlock`（按块读底层数据）。
- `source/dnode/vnode/src/tsdb/tsdbCommit2.c` —— 提交与文件集切换。`tsdbCommitFileSet`（落盘新文件集）、`tsdbCommitOpenReader`（切读视图）、`tsdbCommitFileSetEnd`（完成）。
- `source/dnode/vnode/src/tsdb/tsdbFSet2.c` —— 文件集操作。`tsdbTFileSetEdit`（编辑）、`tsdbTFileSetApplyEdit`（应用）、`tsdbSttLvlRemoveFObj`（从层级移除文件引用）。
- `source/dnode/vnode/src/tsdb/tsdbSttFileRW.c` —— STT 文件读写。`tsdbSttFileReaderOpen`、`tsdbSttFileWriteBlockData`。
- 上游触发方与配置来源：`source/dnode/vnode/src/tsdb/tsdbFS2.c` 的 `tsdbOpenFS`（文件集打开）、`source/dnode/vnode/src/vnd/vnodeCfg.c` 的 `tsdbCfg` 默认值（`maxRows` / `minRows` / `compression`）。

## 参考

- [TDengine 官方文档](https://docs.tdengine.com/)
- [TDengine 存储引擎与文件组织](https://docs.tdengine.com/tdinternal/arch/)
- [TDengine GitHub 仓库](https://github.com/taosdata/TDengine)
- [LSM-tree 分层合并原理](https://en.wikipedia.org/wiki/Log-structured_merge-tree)

## 与主核 / AI 的关系

主核 `engine/db/` 与 TDengine 的合并机制代表两种「写优化 vs 读优化」的极端。对照两者，给 agent 五条工程启示：

1. **先问「这个系统是写密集还是读密集」，再选存储结构。** TDengine 选 LSM 式追加 + 后台合并，因为时序写入远多于查询；主核选 B+ 树就地更新，因为通用数据库读写均衡。**选错了会事倍功半**。
2. **阶梯合并让写放大是 O(log N)，但读要多查层。** 这是不可分割的一对。**主核若引入任何 LSM 式结构（如 HNSW 的删除标记、倒排索引的段合并），必须同时考虑「读时要查几层」**。
3. **「未提交即无效」让后台任务无需回滚。** 合并、索引构建、物化视图刷新都可以用这个模式：产出新文件 → 原子提交 → 延迟删旧。**主核的 `VACUUM`、索引重建同样适用**。
4. **按维度分组归并（这里按表）是保局部性的关键。** 全局归并会破坏「同表时间连续」，让后续查询无法裁剪。**主核若做多列排序归并，同样要先按分区键分组**。
5. **同时间戳去重规则必须与写入覆盖语义一致。** 合并时保留哪一条，必须与「后写入覆盖先写入」或「版本号大的胜出」保持一致。**不一致会导致「同一份数据在合并前后查询结果不同」的诡异 bug**。
