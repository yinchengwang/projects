---
project: kuzu
page_type: overview
display_name: Kùzu
repo: https://github.com/kuzudb/kuzu
license: MIT
language: C++
stars: 4019
stars_as_of: 2026-11-23
refs:
  - path: src/parser/parser.cpp
    symbols: [parseQuery, KuzuCypherParser, Transformer]
  - path: src/include/binder/query/query_graph.h
    symbols: [QueryGraph, SubqueryGraph, MAX_NUM_QUERY_VARIABLES]
  - path: src/include/storage/disk_array.h
    symbols: [DiskArray, DiskArrayHeader, PIP]
---
## 一句话职责

Kùzu 是进程内嵌入式属性图数据库，用 Cypher 查询、列式存储与 CSR 邻接表，把图查询压进单个 C++ 库。

## 机制是什么

**盘点范围：`src/` 下 1639 个文件、约 14.3 万行。** 按顶层目录：`include/` 49,272 行（801 文件）、`processor/` 19,221（183）、`storage/` 18,898（82）、`function/` 16,387（175）、`common/` 13,018（90）、`binder/` 7,229（83）、`planner/` 5,492（93）、`parser/` 2,798（36）、`main/` 2,226（18）、`optimizer/` 1,962（16）、`catalog/` 1,752（16）、`transaction/` 450（4）、`graph/` 433（6）。另有 `extension/` 654 文件、`test/` 581 文件、两种语言绑定共 75 文件。`src` 单前缀即可覆盖全部核心机制；Python/Node 绑定位于 `tools/`，单独作为 E 组一篇。

Kùzu 的价值在于**把属性图数据库的五个关键环节做在同一份可嵌入式 C++ 代码里，并且每一环都带着明确的数据结构**：

- **解析绑定**：ANTLR4 生成的 Cypher 语法树经 `Transformer` 转成语句对象，`Binder` 把名称/类型绑定并把 MATCH 模式规范成 `QueryGraph`（节点/关系位集，上限 64 变量）。
- **计划与优化**：`SubPlansTable` 做因子分解感知的 DP 连接顺序，`Optimizer::optimize` 按固定顺序跑去因子化、下推、SIP 等规则，`PlanMapper` 把逻辑计划映射成物理算子。
- **列式与图存储**：`DiskArray` 用头页/PIP/数组页三级索引管理磁盘数组，`BufferManager` 用 Marked/Unlocked 状态做二次机会淘汰；关系以 CSR 邻接表存 offset/length。
- **事务与恢复**：`Transaction` 带 ID/startTS/commitTS，`UndoBuffer` 记撤销记录，本地 WAL 提交时刷入共享 WAL，`ShadowFile` 页 + checkpoint 完成原子落盘。
- **函数与扩展**：`FunctionCollection` 集中注册函数集合，`FunctionCatalogEntry` 承载重载集，`ExtensionManager` 负责装载与自动发现；`pybind11`/N-API 暴露稳定的语言边界。

## 怎么实现的

本组按五个方向展开 10 篇机制页。

**A 解析与绑定。** `a01` 讲 `Parser::parseQuery` 如何先把空查询挡在 ANTLR 之前、用 `ParserErrorListener` 与 `ParserErrorStrategy` 接管错误、再由 `Transformer::transform` 产出语句对象，以及 `registerTransformExtension` 让扩展注入语法。 `a02` 讲 `Binder::bind` 与 `BinderScope` 的作用域栈、`QueryGraph` 用两个 `bitset<64>` 表示节点/关系子图、`QueryGraphLabelAnalyzer::pruneLabel` 提前裁掉不可能的标签。

**B 计划与优化。** `b01` 讲 `SubgraphPlans` 为何为每个子图保留多套不同因子分解结构的计划、`MAX_LEVEL_TO_PLAN_EXACTLY` 的精确枚举阈值、`CardinalityEstimator`/`CostModel` 的估价，`JoinPlanSolver` 如何把连接树解成逻辑算子。 `b02` 讲 `Optimizer::optimize` 的固定规则序列、`FilterPushDownOptimizer` 把主键比较变成索引扫描、`HashJoinSIPOptimizer` 的半连接裁剪，以及 `FactorizationRewriter` 与 `RemoveFactorizationRewriter` 的一对逆操作。

**C 列式与图存储。** `c01` 讲 `DiskArray` 的 `DiskArrayHeader`/`PIP`/`PIPUpdates` 三级结构、`PageStorageInfo` 的元素对齐、`EvictionQueue` 的 Marked/Unlocked 二次机会。 `c02` 讲 `NodeTable`/`ColumnChunk` 的列块组织、`CompressionType` 的四种编码与浮点 ALP 例外、`CSRNodeGroup` 的 `NodeCSRIndex` 顺序/非顺序双表示。

**D 事务与恢复。** `d01` 讲 `Transaction` 的五类事务、`UndoBuffer` 的记录类型、LocalWAL→WAL 的提交路径与 shadow 页检查点。 `d02` 讲 `CatalogSet` 的版本链遍历、`FunctionCatalogEntry` 与 `HashIndex` 的本地索引覆盖与 split 逻辑。

**E 函数扩展与绑定。** `e01` 讲 `FunctionCollection` 的静态注册表、`ExtensionManager` 的自动装载，`e02` 讲 pybind11 与 N-API 的类绑定和同步/异步双路径。

## 关键取舍

**源码事实：** `src/` 的顶层目录里 `include/` 独占 801 文件、49,272 行，接近处理器与存储之和——大量逻辑以头文件内联形式存在；`transaction/` 只有 4 文件 450 行，把事务状态压缩到极小的面；`parser/` 只有 2,798 行，因为语法主体交给 ANTLR4 生成，仓内只留 `KuzuCypherParser` 的语义校验覆写与 `Transformer`。

**架构推论：** 五组机制有一条共同主线——**用小而明确的数据结构承载机制**：位集表示子图、PIP 页索引数组、offset/length 表示邻接、版本链表示目录可见性、函数集合表示重载。这让每个机制都能单独验证与优化。

**架构推论：** 嵌入式定位决定了它把「跨进程RPC」换成「进程内指针共享」：`WAL::Get(context)`、`Catalog::Get(context)`、`TaskScheduler::Get(context)` 都从客户端上下文取单例，减少参数传递但把这三者绑定到同一上下文生命周期。

**架构推论：** 解析、绑定、计划、优化、执行五段严格分离，且每段都允许扩展注入（TransformerExtension / BinderExtension / PlannerExtension / MapperExtension），这是「图数据库内核可裁剪」的工程基础。

**而有一处主核明显更强：`engine/db/` 的 PostgreSQL 风格目录把 `pg_settings.source`、`pg_locks`、LSN/快照等状态做成可查询面；Kùzu 的同类状态大多只存在于 C++ 对象里，agent 若不读源码或加调试器就看不到优化器为何选了某条连接顺序。** Kùzu 胜在机制紧凑、嵌入式零依赖，主核胜在可观测性与分层门禁纪律。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/parser/parser.cpp` | `parseQuery` | Cypher 解析入口 |
| `src/include/parser/transformer.h` | `Transformer` | 语法树转语句对象 |
| `src/include/binder/binder.h` | `Binder` | 名称/类型绑定 |
| `src/include/binder/query/query_graph.h` | `QueryGraph` / `SubqueryGraph` | 位集查询图 |
| `src/include/planner/subplans_table.h` | `SubgraphPlans` | DP 子计划保留 |
| `src/optimizer/optimizer.cpp` | `Optimizer::optimize` | 规则序列 |
| `src/include/storage/disk_array.h` | `DiskArray` | 分页数组 |
| `src/include/storage/buffer_manager/buffer_manager.h` | `BufferManager` | 缓冲池淘汰 |
| `src/include/storage/table/csr_node_group.h` | `CSRNodeGroup` | CSR 邻接存储 |
| `src/include/transaction/transaction.h` | `Transaction` | 事务状态 |
| `src/include/storage/wal/wal.h` | `WAL` | 预写日志 |
| `src/include/catalog/catalog_set.h` | `CatalogSet` | 目录版本链 |
| `src/include/function/function_collection.h` | `FunctionCollection` | 函数注册 |
| `tools/python_api/src_cpp/kuzu_binding.cpp` | `PYBIND11_MODULE` | Python 绑定入口 |

## 参考

- [Kùzu 源码仓库](https://github.com/kuzudb/kuzu)
- [Kùzu 官方文档](https://docs.kuzudb.com/)
- [Kùzu：嵌入式属性图数据库论文](https://arxiv.org/abs/2202.01296)

## 与主核 / AI 的关系

Kùzu 与 `engine/db/` 在五个问题上同构：**目录与版本**（`CatalogSet` 版本链 vs `catalog/catalog.c` 的 OID 映射）、**事务与日志**（`Transaction`+`UndoBuffer`+WAL vs `wal_append_xid`+`mvcc_visible`）、**页式存储**（`DiskArray`/PIP vs 4096 字节 slotted page + 缓冲池）、**图模态**（CSR 邻接表 vs `modalities/graph/` 的 node/edge 页）、**注册扩展**（`FunctionCollection`/`ExtensionManager` vs SPI `registry.c`）。

差距也很具体：Kùzu 的因子分解感知 DP、CSR 区域增量 checkpoint、ALP 浮点压缩是主核没有的；主核的 `page_fragmentation()`、`wal_flushed_lsn`、`pg_locks` 风格状态视图与分层依赖门禁，是 Kùzu 没有显式暴露的工程纪律。**机制成熟度与状态可查性是两件事**——这是本组页面反复对照的焦点。

对 agent 工程的启示有五条。其一，**把机制沉到明确的数据结构**：位集、PIP、offset/length 都比隐式字段好推理。其二，**扩展点前置**：解析/绑定/计划/映射四段都留 Extension，能力可插拔。其三，**代价决策要可解释**：DP 保留多套因子分解计划，agent 规划也应保留候选而非早停。其四，**本地改动与持久状态分离**：本地索引/撤销缓冲让回滚有清晰边界。其五，**状态暴露成可查询面**：主核的可观测性优势提醒我们，agent 的规划与执行 trace 必须结构化、可追问。
