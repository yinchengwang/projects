---
project: openobserve
feature: datafusion-engine
title: DataFusion 查询引擎与去重执行计划
page_type: feature
schema_version: 1
refs:
  - path: src/search/src/datafusion/exec.rs
    symbols: [create_runtime_env, DataFusionContextBuilder, TableBuilder, register_udf]
  - path: src/search/src/datafusion/planner.rs
    symbols: [OpenobserveQueryPlanner, DeduplicationExecPlanner]
  - path: src/search/src/datafusion/memory_pool.rs
    symbols: [PeakMemoryPool]
  - path: src/search/src/datafusion/context.rs
    symbols: [SearchContextBuilder]
---
## 一句话职责

这条机制负责把「一堆 Parquet 文件 + 一份 SQL」变成**可执行的物理计划**：建运行时环境、注册自定义函数、把文件列表包成 DataFusion 能扫的表、再交给 `OpenobserveQueryPlanner` 把自定义逻辑节点翻译成物理算子。它到「物理计划交给执行器」为止，不负责切分区（那是 `d01-search-partition`），也不负责建索引（那是 `c02-tantivy-index`）。它要回答的问题是：**一次 SQL 查询要用哪个内存池、哪套优化器规则、哪张表对象，以及那些 OpenObserve 特有的语法怎么落地。**

## 机制是什么

`search` crate 的 `datafusion` 模块是一层**围绕 DataFusion 的外壳**，分四块拼起来：

**一、运行时环境 `create_runtime_env(trace_id, memory_limit)`。** 它建一个 `DefaultObjectStoreRegistry`，往里面注册两个自定义 `ObjectStore`：`memory:///`（`super::storage::memory::FS`）与 `wal:///`（`super::storage::wal::FS`）——**这两个 URL scheme 让内存表与 WAL 里的未落盘数据能以「文件」身份参与查询**，这是「刚写进去的数据立刻可查」的实现落点。内存池由 `cfg.memory.datafusion.pool_type` 选：`Greedy` → `GreedyMemoryPool`、`Fair` → `FairSpillPool`、`None` → `UnboundedMemoryPool`；三者都再包一层 `TrackConsumersPool::new(pool, NonZero::new(20))`（记前 20 个消费者）再包一层 `PeakMemoryPool`。容量是 `max(DATAFUSION_MIN_MEM, memory_limit)`，`DATAFUSION_MIN_MEM = 256MB`。文件统计缓存只在 `memory_budget().quota(MemoryConsumer::DataFusionFileStat) > 0` 时才挂 `GLOBAL_CACHE` 并设上限。

**二、会话上下文构建器 `DataFusionContextBuilder`。** 它持 `trace_id`、`work_group`、三组规则列表（`analyzer_rules` / `optimizer_rules` / `physical_optimizer_rules`），`build` 时用 `SessionStateBuilder` 逐条 `with_analyzer_rule` / `with_optimizer_rules` / `with_physical_optimizer_rules` 装入。有一处条件分支值得注意：**只有 `feature_join_match_one_enabled` 或 `feature_shared_cte_enabled` 打开时才替换 `query_planner`** 为 `OpenobserveQueryPlanner`——即自定义计划器是可选特性，不是默认路径。

**三、配置补丁（`create_datafusion_config` 之类）。** 源码注释留下两处明确的「为兼容分布式拆分而关掉优化器」的痕迹：`enable_physical_uncorrelated_scalar_subquery = false`（理由：`ScalarSubqueryExpr` 只能在其外层 `ScalarSubqueryExec` 里序列化，跨 Flight 边界会坏掉，所以要走 `ScalarSubqueryToJoin` 去关联化）；`enable_join_dynamic_filter_pushdown = false`（理由：DataFusion 54 会从 `HashJoinExec` 的 build 侧键造出运行期 `DynamicFilterPhysicalExpr` 推到 probe 侧扫描，而这个运行期状态过不了 `RemoteScan`/Flight 边界，且经过 `swap_inputs` + broadcast 改写后会按索引引用错的列）。

**四、表构造 `TableBuilder`。** 四个可选项：`sort_order: FileSortOrder`（声明文件的物理有序性，省一次排序）、`file_stat_cache`、`index_condition: Option<IndexCondition>`（对索引未能精确判定的文件补过滤）、`timestamp_filter: Option<(i64, i64)>`（对时间范围跨越边界的文件补过滤）。`build` 先用 `resolve_resources(...)` 拿到 `target_partitions`，再 `split_files(files)` 切成若干 `ScanPart`，每个 part 建一张表，最后返回 `Vec<Arc<dyn TableProvider>>`。

**五、自定义函数注册 `register_udf`。** 它先 `register_builtin_udfs` 注册全部与 org 无关的函数，再用 `get_all_transform(org_id)` 取该 org 的 VRL transform 函数逐个 `ctx.register_udf`。内置清单里能读到 OpenObserve 的语法面：`STR_MATCH_UDF` / `STR_MATCH_IGNORE_CASE_UDF` / `FUZZY_MATCH_UDF` / `REGEX_MATCH_UDF` / `REGEX_NOT_MATCH_UDF` / `REGEXP_MATCH_TO_FIELDS_UDF` / `REGEX_MATCHES_UDF` / `TIME_RANGE_UDF` / `DATE_FORMAT_UDF` / `STRING_TO_ARRAY_V2_UDF` / `ARR_ZIP_UDF` / `ARR_INDEX_UDF` / `ARR_DESCENDING_UDF` / `ARR_JOIN_UDF` / `ARR_COUNT_UDF` / `ARR_SORT_UDF` / `CAST_TO_ARR_UDF` / `SPATH_UDF` / `TO_ARR_STRING` / `HISTOGRAM_UDF` / `FOLD_NATIVE_FRAMES_UDF` / `MATCH_ALL_HASH_UDF` / `MATCH_ALL_UDF` / `FUZZY_MATCH_ALL_UDF`。

**六、计划器 `OpenobserveQueryPlanner`。** 它实现 `QueryPlanner`，`create_physical_plan` 里组装两个 `ExtensionPlanner`：`DeduplicationExecPlanner` 与 `SharedSubplanPlanner`，然后交给 `DefaultPhysicalPlanner::with_extension_planners(planners)`。前者把 `DeduplicationLogicalNode` 翻成 `DeduplicationExec`（`ensure` 恰好一个输入，用 `Column::new_with_schema` 逐个解析去重列）；后者把 `SharedSubplanNode` 翻成 `SharedSubplanMarkerExec`（`let [input] = physical_inputs` 强制单输入）。

## 怎么实现的

**内存池是三层的洋葱，最外层只做观测。** `PeakMemoryPool` 实现 DataFusion 的 `MemoryPool` trait，每个方法都转发给 `inner`，但 `grow` / `try_grow` 成功时多做两件事：`POOLS_RESERVED.add(additional as i64)`（一个 `LazyLock<prometheus::IntGauge>`，标签是 `MemoryConsumer::DataFusionPool.name()`）与 `update_peak(self.inner.reserved())`（`fetch_max` 到 `Arc<AtomicUsize>`）。`shrink` 只 `sub` 指标、**不更新峰值**——峰值是单调量，只增不减。`try_grow` 只在 `result.is_ok()` 时记账，所以「被拒绝的申请」不会污染指标。`Drop` 时打日志输出峰值，配 `get_peak_memory_from_ctx(ctx)` 让调用方能在查询结束后读回。这个设计的巧妙之处：**它完全不改变限流行为**，只是在旁边数数，所以可以套在任意内存池外面。

**`memory:///` 与 `wal:///` 是两个真正的 `ObjectStore` 实现。** `storage/memory.rs` 的 `FS` 与 `storage/wal.rs` 的 `FS` 都实现 `object_store::ObjectStore`。前者让「已经在内存里的 DataFusion 表」能按文件路径被 `ListingTable` 扫描；后者让 `data_wal_dir` 下的 `.parquet` 与 `.pack` 能被当文件读。**把「内存数据」伪装成对象存储，而不是写一个新的 `TableProvider`**，好处是复用 DataFusion 现成的文件统计、分区裁剪、并发扫描；代价是每一次内存读取都要走一遍 `Path` 解析与 `ObjectStore` 接口。

**`TableBuilder` 的分片逻辑来自 `split_files`。** 它按 `ScanPart`（内部有 `ScanKey`）聚合文件，`ScanKey` 由「文件格式 + 还需要哪些过滤」构成——源码注释：`How file is read: its format, and the filters its rows still need`。这意味着**同一批文件里，格式相同且过滤需求相同的才会被塞进同一个 `ScanPart`**。`Display for ScanKey` 单独实现了，用来打日志。`build` 里每个 part 都打一行 `[trace_id: {}] scan part {}, files: {}`——这是排查「为什么这次查询扫了 7 个 part」的第一手线索。

**`TableBuilder` 的三个过滤器是「补漏」而不是「主路径」。** `index_condition` 的注释写明：`Filters rows by the index condition in the files the index did not decide exactly`；`timestamp_filter` 的注释：`Filters rows to [start, end) in the files whose time range reaches outside it`。也就是说索引与时间范围裁剪在更早的阶段已经做过，这两个过滤器只对「索引没判定准」「文件时间范围越界」的那部分文件挂上——**优化失效时必须退化成正确但慢的路径，而不能漏数据**。

**`sort_order` 是把物理有序性告诉 DataFusion 的显式声明。** 注释：`Physical sort order of files; declared to DataFusion so ordered scans do not need an extra sort`。文件是按时间写的，同一小时窗口内天然有序；把这件事声明出去，`ORDER BY _timestamp DESC LIMIT 10` 这类查询就能省掉一次全量排序。代价是**一旦声明了却没做到，结果会静默错序**——所以 `FileSortOrder` 是个需要谨慎赋值的类型，而不是一个恒为 `None` 的默认值。

**去重是「逻辑节点 + 扩展计划器 + 物理算子」的标准三段式。** `DeduplicationLogicalNode` 实现 `UserDefinedLogicalNodeCore`：`name()` 返回 `"Deduplication"`、`inputs()` 返回单输入、`schema()` 直接透传输入 schema、`expressions()` 返回空 vec、`fmt_for_explain` 写 `Deduplication`、`with_exprs_and_inputs` 保留 `deduplication_columns` 与 `max_rows`。**`max_rows` 默认 1**——这正是「按某些列去重」的语义。物理侧 `DeduplicationExec::new(input, deduplication_columns, max_rows)`。

**为什么需要自定义计划器？** 因为 `_all` 全文检索与去重这类语义**DataFusion 不认识**，它们必须先在逻辑层被表达成一个不透明节点，再在物理层被翻译成能跑的算子。`SharedSubplanPlanner` 同理：`SharedSubplanNode` 让同一个子计划在计划树里出现多次但只执行一次，而通用优化器会把它复制成多份——所以要用一个 marker 算子占位。

**关掉的优化器是有代价的，注释把代价写清楚了。** 关 `enable_physical_uncorrelated_scalar_subquery` 意味着标量子查询走 `ScalarSubqueryToJoin` 而非直接物理实现，**可能产生不如原生实现的计划**；关 `enable_join_dynamic_filter_pushdown` 意味着 join 的 build 侧不再给 probe 侧推运行期过滤器，**大表 join 会多扫一些行**。两处注释都明确指向同一个理由：**运行期状态过不了 Flight 边界**。这是「分布式拆分」这个前提倒逼出来的取舍，不是优化器本身的缺陷。

## 关键取舍

**源码事实：** `create_runtime_env` 注册 `memory:///` 与 `wal:///` 两个自定义 `ObjectStore`；内存池按 `pool_type` 选 `Greedy`/`Fair`/`None`，三者都包 `TrackConsumersPool(pool, 20)` 再包 `PeakMemoryPool`，容量下限 `DATAFUSION_MIN_MEM = 256MB`；`PeakMemoryPool` 的 `shrink` 只减指标不更新峰值，`try_grow` 只在成功时记账；`TableBuilder` 的三个可选过滤器都是「补漏」语义；`OpenobserveQueryPlanner` 只在 `feature_join_match_one_enabled || feature_shared_cte_enabled` 时才被装上；`enable_physical_uncorrelated_scalar_subquery` 与 `enable_join_dynamic_filter_pushdown` 都被显式关掉，理由都是「运行期状态无法跨 Flight 边界序列化」。

**架构推论：**
- **把 DataFusion 当「引擎」而不是「框架」用。** OpenObserve 没有自己写执行器，而是把「文件怎么读」「函数有哪些」「计划怎么改」全部通过 DataFusion 的扩展点注入。这让它能拿到上游的优化器，代价是**上游的每个版本行为变化都会影响它**——那两处「关掉优化器」的注释正是这种耦合的证据（它们精确指出了 DataFusion 54 的某个实现细节）。
- **内存限制是「拒绝」而不是「降级」。** `GreedyMemoryPool` 满了会让申请失败，`FairSpillPool` 会先 spill；两种策略都不存在「无限增长」。`PeakMemoryPool` 只是观测层。这套组合的意思是：**查询要么在预算内跑完，要么明确失败**，绝不允许把进程撑爆。
- **两个自定义 `ObjectStore` 是「统一数据入口」的实现技巧。** 把内存表与 WAL 都包成文件路径，就让「冷数据（Parquet）」与「热数据（memtable）」走同一条扫描路径。这比「写两个 TableProvider 再 UNION」简洁得多，代价是热数据的读取要绕过一次字符串路径解析。
- **自定义逻辑节点是正确的扩展方式，`str_match` 这类函数则不是。** 去重必须改变计划的**形状**（要少行），所以必须是逻辑节点；`STR_MATCH` 只改变**求值**，所以做成 UDF 就够。把两者分清楚能避免「用 UDF 实现去重」这种灾难。
- **关掉优化器要写清代价，否则下一个人会重新打开它。** 两处注释都写了「打开会怎样」（计划拆分失效、列引用错位），而不是只写「这里关掉」。**这是可维护性上最值钱的一类注释。**

**而有一处主核明显更强：** 主核 `engine/db/` 的查询是**自持的算子流水线**：`query/` 层的执行器直接消费 `storage/heap_scan.c` 的游标，可见性由 `txn/mvcc.c` 在扫描时逐元组判定，内存由 pager 的 buffer pool 统一管；**没有「关掉某个优化器」这种配置面**，因为优化与执行是同一套代码里的确定行为，不存在「上游改了实现导致我的拆分失效」的风险。OpenObserve 把查询交给 DataFusion，换来成熟优化器与一年到头的上游改进，代价是**它的正确性依赖一组 `enable_* = false` 的补丁**——每升一次 DataFusion 都要重新验证这些补丁是否还成立。主核的查询路径不会因为换一个第三方库而变，但也不会白拿到那些优化。

## 源码落点

- `src/search/src/datafusion/exec.rs` —— `DATAFUSION_MIN_MEM = 256MB`、`create_runtime_env` 的两个 `ObjectStore` 与三层内存池、`create_datafusion_config` 的两处 `enable_* = false` 与它们的长注释、`DataFusionContextBuilder` 的三组规则与 `feature_*` 条件替换 `query_planner`、`register_udf`/`register_builtin_udfs` 的完整函数清单、`TableBuilder` 的四个可选项与 `split_files`/`scan_key`、`ScanPart`/`ScanKey` 及其 `Display`。
- `src/search/src/datafusion/planner.rs` —— `OpenobserveQueryPlanner::create_physical_plan` 组装两个 `ExtensionPlanner`、`DeduplicationExecPlanner::plan_extension` 的单输入断言与 `Column::new_with_schema`、`SharedSubplanPlanner` 的 `let [input] = physical_inputs`。
- `src/search/src/datafusion/memory_pool.rs` —— `POOLS_RESERVED` 指标、`PeakMemoryPool` 的四字段、`grow`/`try_grow` 的记账条件、`shrink` 不更新峰值、`Drop` 的峰值日志、`get_peak_memory_from_ctx`。
- `src/search/src/datafusion/context.rs` —— `SearchContextBuilder` 的 `target_partitions`/`add_context`、`register_table(ctx, sql)` 的注册入口。
- `src/search/src/datafusion/logical_plan/deduplication.rs` —— `DeduplicationLogicalNode` 的四字段与 `UserDefinedLogicalNodeCore` 的六个方法、`max_rows: 1`。

未建页但相关：`src/search/src/datafusion/physical_plan/deduplication_exec.rs`、`src/search/src/datafusion/storage/memory.rs` 与 `storage/wal.rs`（两个自定义 `ObjectStore`）、`src/search/src/datafusion/optimizer/` 与 `physical_optimizer/` 下的各条规则。

## 参考

- [Apache DataFusion 官网](https://datafusion.apache.org/)
- [DataFusion 用户指南：自定义逻辑计划与扩展](https://datafusion.apache.org/library-user-guide/extending-operators.html)
- [OpenObserve GitHub 仓库](https://github.com/openobserve/openobserve)
- [Apache Arrow Flight 协议](https://arrow.apache.org/docs/format/Flight.html)

## 与主核 / AI 的关系

主核 `engine/db/` 的查询是自持算子 + 自持可见性 + 自持内存；OpenObserve 是「DataFusion 外壳 + 几个显式补丁」。对照两者给 agent 五条工程启示：

1. **扩展点要用对层级：改求值用 UDF，改形状用逻辑节点。** `STR_MATCH` 是 UDF，去重是 `UserDefinedLogicalNode`，选错了要么性能崩（用 UDF 去重）要么根本不生效（用逻辑节点做字符串匹配）。agent 接第三方查询引擎时，第一件事是把「我要改的是什么」归到这两类之一。
2. **每关掉一个优化器都要写清「打开会怎样」。** 那两处注释精确到「DataFusion 54 会从 build 侧键造 DynamicFilterPhysicalExpr 推到 probe 侧」「跨 Flight 边界序列化会坏」。主核若要为某个场景禁用某个优化，注释里必须写出具体的失败形态，否则半年后没人敢重开。
3. **「运行期状态无法序列化」是分布式查询的第一类硬约束。** 任何在计划里携带运行期状态的算子都不能跨节点传输。主核若要支持远程执行，同样要把计划里的状态限制成「可序列化的常量与列引用」，把状态留在执行侧本地。
4. **观测层要能无侵入套在任何实现外面。** `PeakMemoryPool` 不改限流语义、只记账，所以能套 `Greedy`/`Fair`/`Unbounded` 三种池。主核若要给 buffer pool 加指标，正确做法是包一层 `pager` 装饰器而不是在每个 `pager_get` 里埋点。
5. **把热数据伪装成冷数据的路径，是降低查询路径复杂度的有效手法。** `memory:///` 与 `wal:///` 让 memtable 与 WAL 数据走同一套文件扫描。主核若要在 `heap` 之上加「刚插入未提交的行也能被本事务查到」，同样可以让未落盘行通过一个虚拟游标暴露，而不是给上层加一条「先查内存再查页」的分支。
