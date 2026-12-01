---
project: clickhouse
page_type: overview
display_name: ClickHouse
repo: https://github.com/ClickHouse/ClickHouse
license: Apache-2.0
language: C++
stars: 51066
stars_as_of: 2026-11-23
refs:
  - path: src/Storages/MergeTree/MergeTreeData.h
    symbols: [MergeTreeData]
  - path: src/Processors/IProcessor.h
    symbols: [IProcessor]
  - path: src/Planner/Planner.h
    symbols: [Planner]
---


## 一句话职责

列式分析数据库：把「列式不可变 part + 向量化 processor 流水线 + 后台持续合并」做进存储与执行两层，让海量数据的聚合扫描跑在多线程上。

## 机制是什么

**ClickHouse 的价值在于把分析型查询的三个物理前提绑成一个整体**：按列组织、按 granule 索引、后台合并。三件事互为前提——不可变 part 让列文件可以不加锁读取，granule 让列文件可以跳块读取，后台合并让不可变 part 的数量不会爆炸。

**第一个独有面是「part 森林」。** 一张 MergeTree 表是一组不可变 part（`MergeTreeData` 持有有序集合），每个 part 用 `MergeTreePartInfo` 的 `(partition_id, min_block, max_block, level, mutation)` 声明自己覆盖哪段数据。写操作只造新 part，读操作拿 part 快照；修改与合并都走「造新 part → 原子换名」。

**第二个独有面是「processor 图而非火山模型」。** `IProcessor` 用带类型的端口连接，`ExecutingGraph` 按 `prepare`/`work`/`schedule` 三态在多线程上推进；数据以 65536 行的 Block 为单位在端口间流动。执行期还能通过 `UpdatePipeline` 长出新子图——「结果决定后续执行」不是 hack，而是状态机的一等状态。

**第三个独有面是「压缩是一等公民」。** 每列文件是压缩块链：16 字节 CityHash128 + 9 字节头（method + 压缩长 + 原始长）+ 压缩载荷；`ICompressionCodec` 可组合成链（`CODEC(LZ4, ZSTD(3))`），`CompressionState` 属于流而不属于 codec。

**第四个面是「索引分两套」。** 主键稀疏索引找 granule 区间；跳数索引（`IMergeTreeIndex` 三件套：aggregator / granule / condition）对每 granule 做粗粒度排除——`mayBeTrueOnGranule` 只回答「可能命中」，不回答「确实命中」。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：

**A 列式存储与后台合并（2 篇）**、**B 流水线执行与聚合（2 篇）**、**C 类型系统与压缩（2 篇）**、**D 解析与规划（2 篇）**、**E 分布式与索引（2 篇）**。

**A 组讲「数据怎么落地」。** part 森林那篇讲 `MergeTreePartInfo` 的块区间元组如何被编译进 `DataParts` 的排序键，`isZeroLevel()` 如何识别未合并碎片，`hasTrustworthyChecksums()` 如何区分「校验和存在」与「校验和可信」。后台合并那篇讲 `selectPartsToMerge` 为什么返回 `std::expected`、`MergeTreeBackgroundExecutor` 为什么是「手写协程 + 双队列」、`TaskRuntimeData` 如何用 RAII 维护任务计数。

**B 组讲「查询怎么跑」。** processor 图那篇讲 `Status` 六态、`ExecStatus` 的 Owning 语义、`prepare` 在连通分量上必须串行而 `work` 可并行的公理，以及 `QueryPipeline` 的 pulling/pushing/completed 三形态。聚合那篇讲 `AggregateDataPtr` 的字节状态、`executeOnBlock` 与 `mergeOnBlockSmall` 的双路径、`worthConvertToTwoLevel` 与 `writeToTemporaryFile` 的降级链。

**C 组讲「数据与字节」。** 类型系统那篇讲 `IDataType` 的不可变共享、`is_parametric` 的编译期承诺、`DataTypeFactory` 的注册与 `tryGet`。压缩那篇讲 9 字节块头与两个大小上限、LZ4 与 LZ4HC 共享解压格式、`validateChecksum` 的单 bit 诊断。

**D 组讲「SQL 怎么变成计划」。** 解析器那篇讲 `ParserQuery::parseImpl` 的有序尝试列表、`SET ROLE` 必须先于 `SET` 的歧义、`CLICKHOUSE_PARSER_NO_DCL` 的链接期裁剪、隐式 SELECT 的往返一致性。规划器那篇讲 `buildQueryPlanIfNeeded` 的懒构建、`extendQueryContextAndStoragesLifetime` 的生命周期延长、`query_plan_build_depth` 的 thread_local 计时守卫。

**E 组讲「跨节点与快速跳过」。** 分布式写入那篇讲 `DistributedSink` 的同步/异步分叉、`IColumn::Selector` 的列式切分、本地目录即队列的持久投递、取消走「标志 + 拥有者轮询」。跳数索引那篇讲 aggregator/granule/condition 三件套、RPN 静态短路、minmax 的超矩形判定、`getDeserializedFormat` 故意非虚的安全纪律。

**盘点范围**：`src/` 下 10061 个 C/C++ 文件、约 286.4 万行（*`Storages/` 1749、`Processors/` 1210、`Functions/` 1206、`Common/` 1177、`Interpreters/` 905、`Parsers/` 637*）。`tests/`、`contrib/`、`utils/` 不建页。

## 关键取舍

**源码事实：** `src/Storages/MergeTree/MergeTreePartInfo.h`（251 行）的 `MergeTreePartInfo::toTuple()` 把 `(kind, partition_id, min_block, max_block, level, mutation)` 组成排序元组，注释写明「Allows determining if parts are disjoint or one part fully contains the other」；`src/Processors/IProcessor.h`（452 行）第 186 行起写「Thread safety and parallel execution:」并规定「method 'prepare' cannot be executed in parallel even for different objects, if they are connected」；`src/Compression/CompressionInfo.h`（80 行）第 29 行 `COMPRESSED_BLOCK_HEADER_SIZE = 9`、第 36 行「The first 16 bytes are the checksum from all other bytes of the block」；`src/Storages/MergeTree/MergeTreeIndices.h`（484 行）第 300 行左右写「Deliberately NON-virtual: the usability checks below must not be bypassable by a format override」。

**架构推论：** **「不可变 + 区间声明 + 后台合并」是一条完整的链，不能拆着用。** 不可变让读无锁，区间让替换可判定，合并让不可变不导致文件爆炸——少任何一环，另外两环都会退化。

**架构推论：** **列式引擎里「粒度」是比「精确」更重要的指标。** 8192 行一个 granule 的跳数索引、每 65536 行一个 Block 的流水线、每块独立压缩——三者都在「一次多干点、少做几次」的方向上。

**架构推论：** **把安全判定做成不可覆盖（非虚），是 C++ 里少数值得用「语言限制」而非「约定」的地方。** `getDeserializedFormat` 的 NON-virtual 与 `CompressionInfo.h` 的两个大小上限，都是「宁可限制扩展性也不冒静默读错」的取向。

**架构推论：** **观测必须内建且防嵌套重复计数。** `query_plan_build_depth`、`TaskRuntimeData` 的 RAII 计数、processor 自带的 `elapsed_ns` / `input_wait_elapsed_ns`，说明「能回答现在在干什么」是被设计进结构的，不是靠事后打点。

**而有一处主核明显更强：主核有「计划与执行同源」的确定性。** ClickHouse 的 `EXPLAIN` 遍历独立步骤对象、processor 带 `query_plan_step` 做对应，能枚举但步骤与执行之间靠映射维系；主核 `query/exec_explain.c` 明确规定「`plan_push()` 与执行是同一个函数」，所以「EXPLAIN 说的」与「实际做的」不可能不一致，并且还会打印 `Decision: seq scan (cost_idx >= cost_seq)` 这种**被否决的方案与原因**。**「计划与执行同源」是比「计划可枚举」更强的一致性保证**，这是 ClickHouse 这套架构没有的。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/Storages/MergeTree/MergeTreeData.h` | `MergeTreeData` | part 森林与表元数据 |
| `src/Storages/MergeTree/MergeTreePartInfo.h` | `MergeTreePartInfo` | 分区 + 块区间 + 层级 + 变更版本 |
| `src/Storages/MergeTree/MergeTreeDataMergerMutator.h` | `MergeTreeDataMergerMutator` | 合并选批、合成与换名 |
| `src/Processors/IProcessor.h` | `IProcessor` | 带端口的流水线基本单元 |
| `src/QueryPipeline/QueryPipeline.h` | `QueryPipeline` | 执行图的三形态外壳 |
| `src/Interpreters/Aggregator.h` | `Aggregator` | 分组聚合状态、两级与落盘 |
| `src/DataTypes/IDataType.h` | `IDataType` | 不可变类型对象 |
| `src/Compression/ICompressionCodec.h` | `ICompressionCodec` | 可组合的块级编解码接口 |
| `src/Parsers/ParserQuery.cpp` | `ParserQuery` | 顶层 SQL 分流 |
| `src/Planner/Planner.h` | `Planner` | 查询树到 QueryPlan |
| `src/Storages/Distributed/DistributedSink.h` | `DistributedSink` | 分布式写入的切分与投递 |
| `src/Storages/MergeTree/MergeTreeIndices.h` | `IMergeTreeIndex` | 跳数索引三件套 |

## 参考

- [ClickHouse 源码仓库](https://github.com/ClickHouse/ClickHouse)
- [ClickHouse 官方文档：架构](https://clickhouse.com/docs/development/architecture)
- [ClickHouse 官方文档：MergeTree](https://clickhouse.com/docs/engines/table-engines/mergetree-family/mergetree)
- [LSM-tree 原始论文（O'Neil et al., 1996）](https://dl.acm.org/doi/10.1145/223784.223858)

## 与主核 / AI 的关系

ClickHouse 与仓库自己手写的多模态数据库内核 `engine/db/`（PostgreSQL 风格：buffer pool、WAL、MVCC、catalog、SPI）是**同一个问题的两种极端答案**。本组十篇页面，几乎每一篇都能落到一组具体对照上。

**其一，列式块 vs 行式页。** ClickHouse 的 `MergeTreePartInfo` 声明逻辑区间，列文件按 granule 跳读；主核 `storage/pager.h` 的 `PageFrame` 是固定 4KB 物理页（`u8 data[PAGE_SIZE]` + `atomic_int pin_count` + `u32 rec_lsn`），`page.c` 才解释页内 slot。前者是「段 + 区间」，后者是「页 + slot」——**主核没有「这一页属于哪段逻辑区间」的概念**。

**其二，向量化处理器 vs tuple-at-a-time 的批式折中。** ClickHouse 用端口连接的 processor 图 + 65536 行 Block；主核 `query/exec_batch.h` 已经**不是纯 tuple-at-a-time**——它按 1024 行一批做列式转置，注释用数字说明动机：`DbValue` 272 字节、一行四列 1088 字节、一批 1.1MB 全在 L2/L3；列式 INT 列一批 8KB 全在 L1。**主核是「批式列式 + 单线程拉取循环」，ClickHouse 是「列式 Block + 多线程图」**。

**其三，MVCC 可见性 vs part 快照。** 主核 `txn/mvcc.h` 用 `Snapshot`（`xmin`/`xmax`/`my_xid`/`xip[128]`）对每行做 `(xmin_version, xmax_version)` 可见性判定，删除是「加标记不是抹掉」；ClickHouse 的读路径拿一份不可变 part 集合的快照，**根本不需要逐行可见性判断**。前者支持高并发更新，后者适合批量追加分析。

**其四，配置来源与执行路径的可查询性。** 主核有 `pg_settings.source` 的对应设计（`catalog` 里区分配置来源）、`pg_stat_activity.wait_event_type` 的对应观测（`pager.h` 的三个 IO 计数口径：逻辑读 / 物理读 / 唯一页数，注释明确「不能互相换算」）、以及 `EXPLAIN ANALYZE` 的 `Decision:` 行；ClickHouse 有 `system.parts` / `system.merges` / `ProfileEvents`，**但把「被否决的候选方案」报出来的能力不如主核**。

**其五，TOAST / VACUUM FULL / COPY 的对应物。** 主核 `storage/value.h` 的 `DetoastFn` + `VAL_EXT_MEM` / `VAL_EXT_PAGE_CHAIN` 是 TOAST 式大值外置，`pager_free` / `pager_free_rebuild` 对应 `VACUUM FULL` 的空闲页回收，`COPY` 的批式装载对应主核 `exec_batch` 的攒批入口；ClickHouse 侧分别是「列文件独立压缩 + 块跳过」、后台合并与 `OPTIMIZE`、`DistributedSink` 的 `writeSplitAsync`。**同一个需求，主核走「行内标记 + 页回收」，ClickHouse 走「生成新文件 + 原子换名」。**

**其六，并行 Hash Join vs 并行 Hash 聚合。** ClickHouse 的 `Aggregator` 每线程一份本地哈希表（`ManyAggregatedDataVariants`）再 `addMergingAggregatedStep` 合并；主核 `query/exec_group.h` 用「组键字节序 == 值的序」的不变式组织 hash 组表，并用**生产实现按字节排序 + 参照实现按 `val_cmp` 排序**两路对拍保证编码正确。**主核没有跨线程并行聚合，但「不变量 + 对拍」的验证纪律更强。**

**对 agent 工程，本组十篇给出五条通用启示：**

**其一，把不确定性做成显式状态，而不是 if-else。** `UpdatePipeline` / `std::expected` / `CancelReason` 都是「把可能发生的分支提升到类型层」的例子；agent 的失败、取消、改计划都该如此。

**其二，「可能命中」与「确实命中」分开。** 跳数索引的 `mayBeTrueOnGranule` 与谓词下推都遵循「下推错了最多变慢，漏了就是错」——agent 的召回与预过滤必须保守。

**其三，观测与身份要内建。** processor 自带计时与计划步骤映射、part 名字带块区间、压缩块带 method byte——**让每个对象自带可追溯身份**，才能在事后回答「什么时候、为什么、走了哪条路」。

**其四，安全判定不许被扩展点覆盖。** `getDeserializedFormat` 非虚、压缩块两个硬上限、WAL 文件头拒绝猜测——agent 的插件系统里，「能不能信任」这类判定必须留在核心层。

**其五，计划与执行同源是更强的正确性保证。** 主核用「同一函数生成计划与执行」换取绝对一致；agent 若在行动前生成步骤、行动中用另一套代码执行，就要额外维护两者映射——**要么同源，要么显式映射，不能靠默契**。
