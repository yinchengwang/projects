---
project: terminusdb
page_type: overview
display_name: TerminusDB
repo: https://github.com/terminusdb/terminusdb
license: Apache-2.0
language: Prolog
stars: 3497
stars_as_of: 2026-11-29
refs:
  - path: src/core/query/woql_compile.pl
    symbols: [compile_query, empty_context, trampoline]
  - path: src/core/document/schema.pl
    symbols: [class_predicate_type, type_descriptor]
  - path: src/core/document/inference.pl
    symbols: [infer_type, check_type]
  - path: src/core/document/json_rdf.pl
    symbols: [json_document_triple, json_pieces_hash]
  - path: src/core/transaction/ref_entity.pl
    symbols: [branch_head_commit, most_recent_common_ancestor]
  - path: src/core/transaction/database.pl
    symbols: [with_transaction, assert_data_version_at_commit]
  - path: src/core/document/migration.pl
    symbols: [plan_schema_migration, type_weaken]
  - path: src/core/api/api_indexer.pl
    symbols: [api_indexable, indexer_process_commit]
---
## 一句话职责

TerminusDB 是一个带 git 式版本语义的文档图数据库：Prolog 实现的 WOQL 查询编译、schema 与类型推断、JSON-LD 到三元组的映射、提交图与事务一致性、模式迁移与增量索引构成一条完整链路。

## 机制是什么

**TerminusDB 的价值在于「把文档、图、版本三者用同一套图语义串起来」。** 它不是「文档数据库加一层版本」或「图数据库加一层 schema」，而是从查询语言到磁盘层都用 RDF 图表达：

- **`src/core/query/`（查询与编译）**：`compile_query/4` 把 WOQL AST 编译成 Prolog 目标，`query_context` 携带变量、前缀、事务对象与写保护；`optimize_read_order/2` 按静态 mode 与代价重排合取项，`algebra.pl` 做逻辑代数规范化。
- **`src/core/document/`（schema、推断与文档）**：`schema.pl` 把类、属性、键、基数当作图节点，`class_predicate_type/4` 沿继承链解析；`inference.pl` 的 `infer_type/5` 在多个候选中选唯一主类型；`json_rdf.pl` 用内容寻址哈希把嵌套 JSON 折叠成三元组。
- **`src/core/transaction/`（版本与事务）**：`ref_entity.pl` 把每次写变成带 parent 的 commit 并移动分支 head，`most_recent_common_ancestor/7` 为 push/pull 算公共祖先；`database.pl` 的 `with_transaction/4` 用退避重试与提交期 CAS 保证一致性。
- **`src/core/document/migration.pl`（模式演化）**：从新旧 schema 推断弱化或强化操作，预演后精确重建目标，并把迁移理由写进 commit_info。
- **`src/server/`（HTTP 与索引）**：worker 池 + 看门狗承载请求，`api_indexer.pl` 用 Rust 差量枚举变更文档，把提交变化推送给向量索引。

**第三条主线是「静态声明 + 可验证推断」。** 查询算子的 `definition` 声明 mode 与 cost，schema 类型用 `type_descriptor` 显式映射，迁移计划必须 `==` 重建目标 schema，写事务靠 `data_version_guard` 提交期 CAS——每一处都把「对不对」变成可判定条件，而不是依赖运行时运气。

## 怎么实现的

本组按下列顺序组织 **5 个机制域、共 10 篇机制页**：**A WOQL 与编译（2 篇）**、**B Schema 与推理（2 篇）**、**C 文档与图存储（2 篇）**、**D 版本与事务（2 篇）**、**E 迁移与服务（2 篇）**。

**A 组讲「查询编译」。** 编译器页讲 `compile_query/5` 的 DCG 状态管理、`update_guard` 延后写、`trampoline` 命名查询延迟编译与数值分族比较；重排页讲 `commutative_partitions` 切段、`po_comp` 代价全序、dummy binding 模拟绑定与 `precedence` 代数优先级。

**B 组讲「schema 与类型」。** 建模页讲 schema 作为 RDF 图、`schema_class_predicate_type_tabled` 的继承解析、`type_descriptor` 的八种形态与五种键类型；推断页讲 `candidate_subsumed_` 三段式候选、`split_cardinality_successes` 降级策略、`no_unique_type_for_document` 歧义失败与四级 refute 分派。

**C 组讲「文档与存储」。** JSON-LD 页讲 `json_document_triple` 的严格顶层校验、`json_pieces_hash` 内容寻址与写读往返规范化；存储页讲 `default_triple_store` 的本地/gRPC 双路径、`xrdf_added` 增量接口与 layer:Layer 层实体。

**D 组讲「版本与事务」。** 提交图页讲 `insert_commit_object_on_branch` 的删旧链新、`most_recent_common_ancestor` 时间戳拉链与 squash 边界；事务页讲 `retry_transaction` choice point、`compute_backoff` 抖动退避、提交期版本 CAS 与 CAS 失败的 400/500 分类。

**E 组讲「迁移与服务」。** 迁移页讲 `plan_schema_migration` 的精确重建闸门、`type_weaken` 弱化判定与 commit_info.migration 记录；服务页讲 worker 池看门狗的死亡即崩溃、`api_indexable` 的 Rust 差量枚举与三阶段变更分类。

**盘点范围**：仓内 629 文件，`src/` 261 文件约 23.34 万行（*`src/core` 161872/149、`src/rust` 44088/64、`src/server` 9908/9*），`builtin_plugins` 33998/13。所有 refs 符号均先经词边界正则脚本逐条验证，manifest refs 校验失败 0 条。

## 关键取舍

**TerminusDB 最重要的取舍是「schema 即图、版本即图、查询即编译」。** schema 是存进三层图的文档，提交是带 parent 的 RDF 节点，WOQL 先编译成 Prolog 目标再执行——三者共享同一套图语义，换来表达力与统一性，代价是链路比「SQL 直接执行」更长，观测面更窄。

**第二个取舍是「推断必须唯一、迁移必须重建」。** `infer_type` 遇到多个候选就报 `no_unique_type_for_document`，`plan_schema_migration` 要求推断出的操作精确重建目标 schema——**宁可拒绝也不猜测**，正确性优先于覆盖率。

**第三个取舍是「正确性闸门在写之前」。** `stage_schema_migration` 用 dry-run 预演、`assert_data_version_at_commit` 在提交锁内做 CAS、`pre_commit_hook` 在提交前收集 witnesses，把不可应用或过期的写挡在落盘之前。

**第四个取舍是「差异计算下沉原生」。** `api_indexable` 用 Rust `collect_changed_documents_filtered` 替代 Prolog `commits_changed_id`，并显式跳过冗余的非文档变更以避免 HashMap 迭代顺序带来的不确定性。

与主核 `engine/db/`（PostgreSQL 风格：catalog/WAL/MVCC/buffer pool/B-tree/graph modality）相比，**主核明显更强的地方在可观测性与声明式约束**：`pg_index.indisvalid`、`pg_stat_activity.wait_event_type`、`EXPLAIN ANALYZE`、`information_schema.columns` 都能直接查；TerminusDB 的慢查询、类型歧义、缓存命中与迁移历史要靠读 witness、trace 与 commit_info 推断，没有等价的系统目录。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/core/query/woql_compile.pl` | `compile_query` | WOQL 到 Prolog 的编译器 |
| `src/core/query/reorder.pl` | `optimize_read_order` | 合取重排 |
| `src/core/document/schema.pl` | `class_predicate_type` | 属性类型解析 |
| `src/core/document/inference.pl` | `infer_type` | 唯一类型推断 |
| `src/core/document/json_rdf.pl` | `json_document_triple` | 文档到三元组映射 |
| `src/core/transaction/ref_entity.pl` | `most_recent_common_ancestor` | 提交图祖先计算 |
| `src/core/transaction/database.pl` | `with_transaction` | 事务重试与 CAS |
| `src/core/document/migration.pl` | `plan_schema_migration` | 模式迁移计划 |
| `src/core/api/api_indexer.pl` | `api_indexable` | 提交差量枚举 |
| `src/server/routes/request_worker_pool.pl` | `dispatch_request` | HTTP 请求调度 |

## 参考

- [TerminusDB 源码仓库](https://github.com/terminusdb/terminusdb)
- [TerminusDB 官方文档](https://terminusdb.com/docs/)
- [TerminusDB WOQL 文档](https://terminusdb.com/docs/woql-introduction)
- [RDF 1.1 规范](https://www.w3.org/TR/rdf11-concepts/)
- [PostgreSQL 系统目录文档](https://www.postgresql.org/docs/current/catalogs.html)

## 与主核 / AI 的关系

TerminusDB 与主核 `engine/db/` 在五个核心问题上给出**方向不同**的答案，这五组对照恰好是本组 10 篇机制页的骨架。

**其一，查询路径。** 主核是 SQL 文本经解析、重写、计划后执行，`EXPLAIN ANALYZE` 可看 Plan；TerminusDB 是 JSON-LD → WOQL AST → Prolog 目标，中间状态在 `query_context` 字典里，没有可查询的执行计划视图。

**其二，schema 与约束。** 主核用 catalog 表 + DDL 约束（`NOT NULL`、外键），`information_schema` 可直接查；TerminusDB 的 schema 是图，属性类型沿继承链解析，类型歧义靠 witness 字典表达。

**其三，版本与时间。** 主核的 WAL 是字节级顺序日志、LSN 全局单调；TerminusDB 的提交图是 RDF 文档图，祖先沿 `parent` 三元组遍历、时间用 rational 时间戳——表达力更强但缺少可直接比较的全局进度标量。

**其四，一致性与可观测性。** 主核的 MVCC 由 xmin/xmax 支撑，`pg_locks`、`pg_stat_activity` 实时可查；TerminusDB 的冲突处理靠 choice point 与退避重试，等待原因只进 `transaction_retry_count`。

**其五，演化与索引。** 主核的 DDL 与复制槽事务一致、可从 SQL 查进度；TerminusDB 的迁移靠推断 + 预演 + commit_info 记录，索引刷新靠提交差量推送给外部注册服务。

**对 agent 工程，十条启示可收敛为五条。** 其一，**中间状态显式建模**：`query_context` 那样把变量、前缀、权限收在一处。其二，**歧义与不可回滚要显式失败**：多候选报歧义、部分提交抛错，不静默降级。其三，**变更计划要先证明等价**：迁移精确重建、写前 dry-run。其四，**增量与差量优先**：`xrdf_added`、`api_indexable` 只消费变化。其五，**理由随结果持久化**：commit_info.migration 把「为什么改」与「改了什么」一起存下来。
