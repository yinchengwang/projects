---
project: typedb
feature: query-pipeline
page_type: feature
schema_version: 1
refs:
  - path: query/query_manager.rs
    symbols: [QueryManager, parse, translate, execute_schema, ParsedQuery]
  - path: ir/translation/pipeline.rs
    symbols: [TranslatedPipeline, translate_pipeline, TranslatedStage, translate_pipeline_stages, translate_stage]
---
## 一句话职责

`QueryManager` 把 TypeQL 文本依次变成解析树、阶段化 IR 与可执行流水线，并在三层缓存之间用统计序号把住失效闸门；它不负责类型推断、计划搜索与真正的图遍历。

## 机制是什么

查询入口按「文本 → 解析 → 翻译 → 注解编译 → 执行」五段切开。`QueryManager` 只持有 `Option<Arc<QueryCache>>`，`parse` 先查解析缓存，未命中才调用 `typeql::parse_query`，再以 `into_structure` 把结果分成 `SchemaQuery` 与 `Pipeline` 两个分支；只有 Pipeline 分支会以 `Arc<Pipeline>` 写入缓存，Schema 分支每次重新构造。`ParsedQuery` 枚举正是这两条支路的载体，命中/未命中分别递增 `QUERY_PARSE_CACHE_HITS`、`QUERY_PARSE_CACHE_MISSES`。

翻译层同样有缓存：`translate` 先查 `get_translated`，未命中才调用 `translate_pipeline`，并借 `thing_manager.statistics().sequence_number` 通过 `may_insert_translated` 判断这份 IR 是否还能安全复用。`TranslatedPipeline` 把前导函数、given 行、阶段序列、fetch 对象、变量注册表与值参数注册表一起打包；`translate_pipeline` 先翻译全部 preamble，再交给 `translate_pipeline_stages` 逐阶段下降。`TranslatedStage` 是一个穷举枚举，覆盖 Match/Insert/Update/Put/Delete 五种写读模式阶段，以及 Select/Sort/Offset/Limit/Require/Reduce/Distinct 七种算子阶段。

翻译期还承担位置与语义的前置校验：`given` 只能出现在第 0 阶段，`fetch` 只能出现在最后阶段，写阶段里若递归发现 `ExpressionBinding` 直接报 `UnimplementedExpressionsInWrite`。这一步把「语法能写但引擎不支持」的组合挡在编译之前。

## 怎么实现的

`translate_pipeline_stages` 对 `typeql::query::Stage` 逐个分派：`translate_match` 产出 `Block` 包装成 Match 阶段，`translate_insert`/`translate_update`/`translate_put`/`translate_delete` 产出写阶段，`translate_reduce` 与各类 modifier 产出算子阶段。`translate_stage` 用 `TranslatedPipelinePart` 三态（Given/Stage/Fetch）把非阶段产物单独分流，因此阶段序列里不会混入 fetch 对象。变量注册表 `VariableRegistry` 与参数注册表 `ParameterRegistry` 在这一步被就地填充，后续注解编译与执行器直接复用。

`execute_schema` 是另一条短路径：对 Define/Redefine/Undefine 三个分支分别调用 `define::execute`、`redefine::execute`、`undefine::execute`，各自用 `QueryProfile` 建立 stage/step 层级并传入 `StorageCounters`，最后统一返回 `QueryError`。它不生成 IR 阶段，也不触碰执行器。

读、写流水线分别由 `prepare_read_pipeline`、`prepare_write_pipeline` 装配。二者都先查 `get_executable`，键是由 preamble/given/stages/fetch 构成的 IR 结构；未命中时走 `annotate_and_compile_query` 并写回缓存。缓存有效性由 `ValidityRequirements` 中的 `latest_statistics` 与 `latest_schema_commit` 共同约束，`is_pipeline_type_populations_outdated` 会让过期计划直接失效。写流水线出错时返回 `(Snapshot, Box<QueryError>)`，把快照原样交还调用方，避免把可回滚的资源吞进错误路径。真正的执行器装配发生在 `Pipeline::build_read_pipeline`：它把 `given_batch` 作为 `InitialStage`，逐阶段构造 `MatchStageExecutor` 等，遇到写阶段则报 `InvalidReadPipelineStage`。

## 关键取舍

**源码事实：** 缓存分「解析/翻译/可执行」三层，分别以原始查询字符串和 IR 结构为键；`may_insert_translated` 与 `may_insert_executable` 都用统计序号做有效性判断；写阶段表达式在翻译期被直接拒绝；分支数少于 64 时才把 `pipeline_structure` 交给执行器。

**架构推论：**

- 三级缓存让「同一条查询反复执行」跳过重复解析与重复计划，代价是必须维护一份跨层失效协议，序号比较就是这份协议的载体。
- 用 IR 结构而非文本作为可执行缓存键，可以让不同写法但同构的查询共享计划，同时避免字面量参数导致的计划爆炸。
- 把不支持的写表达式、非法的 fetch/given 位置提前到翻译期，是把运行时失败前移为编译期失败的典型取舍。

**而有一处主核明显更强：** `engine/db/` 的元数据走 `catalog_open` 读取系统表、`sys_column` 保存用户 schema，并用 `catalog_read_lock`/`catalog_write_lock` 与 `*_locked` 内部函数做显式锁分层；TypeDB 的 `QueryCache` 只是进程内 moka 缓存，失效靠序号与统计阈值推断，没有跨会话的系统表持久化和明确锁契约。主核在「元数据生命周期可审计」这一点上更强。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `query/query_manager.rs` | `QueryManager` | 三层缓存与流水线装配入口 |
| `query/query_manager.rs` | `parse` | 解析并分流 schema/pipeline |
| `query/query_manager.rs` | `translate` | 翻译缓存与 IR 生成 |
| `query/query_manager.rs` | `execute_schema` | Define/Redefine/Undefine 分派 |
| `query/query_manager.rs` | `ParsedQuery` | 解析结果的两种形态 |
| `ir/translation/pipeline.rs` | `TranslatedPipeline` | 阶段化 IR 容器 |
| `ir/translation/pipeline.rs` | `translate_pipeline` | preamble 与阶段翻译总入口 |
| `ir/translation/pipeline.rs` | `TranslatedStage` | 只读/写入/算子阶段枚举 |
| `ir/translation/pipeline.rs` | `translate_pipeline_stages` | 逐阶段分派与位置校验 |
| `ir/translation/pipeline.rs` | `translate_stage` | 单阶段三态分派 |

## 参考

- [TypeDB 官方文档：TypeQL 查询](https://typedb.com/docs/typeql/overview)
- [TypeDB 官方仓库：查询管理器源码](https://github.com/typedb/typedb/blob/master/query/query_manager.rs)

## 与主核 / AI 的关系

对 agent 工程有四点可迁移经验：把「文本 → 结构 → IR → 执行」分层，能让每一层的缓存键与失效条件各自独立；给缓存加统计序号闸门，比用固定 TTL 更容易证明结果新鲜度；把不支持的语法组合在翻译期拒绝，能把线上故障变成编译期错误；读/写流水线用不同类型参数区分，可以让只读阶段天然无法触发写操作。对照 `engine/db/` 的 `catalog_read_lock`/`catalog_write_lock`，TypeDB 的缓存有效性没有显式锁契约，agent 若复用这类缓存，应额外补上并发与失效的可审计记录，而不是只信序号比较。
