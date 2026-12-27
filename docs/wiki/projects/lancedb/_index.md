---
project: lancedb
page_type: overview
display_name: LanceDB
repo: https://github.com/lancedb/lancedb
license: Apache-2.0
language: Rust
stars: 11969
stars_as_of: 2026-11-23
refs:
  - path: rust/lancedb/src/table/dataset.rs
    symbols: [DatasetConsistencyWrapper, ConsistencyMode]
  - path: rust/lancedb/src/index/vector.rs
    symbols: [IvfPqIndexBuilder, IvfHnswPqIndexBuilder]
  - path: rust/lancedb/src/query/hybrid.rs
    symbols: [rank, normalize_scores]
  - path: rust/lancedb/src/embeddings.rs
    symbols: [EmbeddingFunction, EmbeddingRegistry]
  - path: rust/lancedb/src/catalog.rs
    symbols: [Catalog, CatalogConnection]
---
## 一句话职责

为检索而生的版本化列存数据库：把向量、全文、混合检索与过滤统一在同一份 Lance 数据集之上，并提供嵌入式（Embedded）与 Enterprise 两种形态。

## 机制是什么

**LanceDB 的定位是「retrieval-first database」**：它不是给通用 OLTP 加一个向量插件，而是以 Lance 列存格式为底座，把检索能力做成一等公民。Rust 核心在 `rust/lancedb/`，Python/TypeScript/Java 绑定分别在 `python/`、`nodejs/`、`java/`；用户侧应说 **Embedded**（进程内，类 SQLite）与 **Enterprise**（服务端集群），代码里的 `remote` 模块/`Remote*` 类型是内部实现，不面向用户。

**第一个独有面是「版本化数据集 + 可切换一致性」**：`DatasetConsistencyWrapper` 用 `ConsistencyMode`（Lazy/Strong/Eventual）与 `pinned_version` 把「跟随最新」和「钉住历史版本」做成句柄状态；`checkout` / `restore` / `list_versions` / `checkout_as_of` 让时间旅行成为普通 API；`TableDelta` 用 Lance `Transaction` 序列表达任意两版本间的差异。

**第二个独有面是「组合式索引家族」**：`IvfFlatIndexBuilder` / `IvfPqIndexBuilder` / `IvfHnswPqIndexBuilder` 等把 IVF 分区、PQ/SQ/RQ 量化与 HNSW 图组合，`IndexType` 统一向量/标量/FTS/插件索引；建索引由 `prepare_index` 校验、`build_index` 发布为新版本。

**第三个独有面是「双路召回 + RRF 融合」**：`full_text_search` 声明 BM25 排序的倒排检索，向量查询叠加它就进入 `execute_hybrid`；两路结果经 `rank` / `normalize_scores` 统一量纲后由 `RRFReranker`（`1/(k+rank)`，k 默认 60）按 `_rowid` 累加融合。过滤侧 `prefilter` / `refine_factor` 给出「先过滤还是先搜、放大多少候选」的显式旋钮。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：

**A 存储与版本（2 篇）**、**B 索引家族（2 篇）**、**C 检索能力（2 篇）**、**D 查询执行（2 篇）**、**E 事务与编目（2 篇）**。

**A 组讲「数据怎么存、怎么回到过去」。** 一致性包装那一篇讲 `DatasetConsistencyWrapper` 的 `Arc<Mutex<DatasetState>>`、三档 `ConsistencyMode` 与 `refresh_window = min(3s, TTL/4)`、`get()` 对 `pinned_version` 的短路、`update()` 在并发 checkout 下静默忽略更新，`new_query_snapshot` 必须在同一锁采样里取 dataset 与 pin 来源。版本/time travel 那一篇讲 `checkout`（只读切换）/ `restore`（改写最新）的分级、`version_as_of` 取「不晚于时间戳的最大版本」、`TableDelta` 的 `(begin_version, end_version]` 开闭区间与「含 Restore 就拒绝行级 reader」。

**B 组讲「索引怎么建」。** 向量索引那一篇讲 IVF 分区数默认约为行数平方根、`sample_rate=256`、`PQ` 偏好 8/16 值子向量以用 SIMD、HNSW 的 `num_edges=20` 与 `ef_construction=300`，以及「训练度量必须匹配查询度量」的硬约束。索引构建那一篇讲 `prepare_index` / `build_index` 两段式、`Index::Auto` 默认向量走 IvfPq、标量走 BTree、`guarded_index_name` 的 `_idx` / `_list_element_idx` 后缀与并发幂等复查，以及 `refresh_maintained_indexes` 对已打开 writer 的显式刷新。

**C 组讲「两种召回」。** 全文那一篇讲 `FtsIndexBuilder`（Lance 倒排索引重导出）、BM25 排序、`FtsTableFunction` 作为 DataFusion UDTF、`parse_fts_query` 的 JSON 格式、位置信息开启 phrase query 与 n-gram 默认长度 3。Embedding 注册那一篇讲 Rust 的 `EmbeddingFunction` / `MemoryRegistry` / `MaybeEmbedded` 注入层，以及 Python 单例 `EmbeddingFunctionRegistry` 的装饰器注册、`parse_functions` 从表元数据恢复、`_restore` 用 `model_construct` 先探查且不信任外部元数据的安全边界。

**D 组讲「查询怎么执行」。** 过滤/扫描那一篇讲 `only_if` 多次调用累积 AND、`prefilter` vs `postfilter` 的延迟/召回取舍、`refine_factor` 的候选放大、`create_plan` 的 RTE 三态路由、`configure_scanner` 三路过滤下推与 `canonicalize_sql_predicate` 的双引号到反引号改写。混合那一篇讲 `execute_hybrid` 两路共享 eligibility plan、`rank` / `normalize_scores` 的量纲统一与除零保护、`RRFReranker` 以 `_rowid` 累加两路贡献、零结果 schema 对称处理。

**E 组讲「写与编目」。** 事务/并发那一篇讲 `ensure_mutable`、`update()` 的静默忽略与版本单调、`MergeInsertBuilder` 的 upsert 语义、`retries` 的「模糊写不重放」与 30 秒 timeout 细节、`use_index` 索引覆盖失效警告。Catalog 那一篇讲 `Catalog` / `CatalogConnection` 的两层编目与 embedding registry 传播、`DropDatabaseRequest::cascade`、分页 token 循环检测、`NamespaceClientPushdownOperation` 的能力协商与「分支查询留本地」。

**盘点范围**：`rust/` 192 个 rs 文件约 18.76 万行、`python/` 261 个 py 文件约 16.27 万行（源码为 codeload tarball，1571 文件）。`nodejs/` / `java/` 绑定、`docs/` 与 `tests/` 不建页。每个写入 spec 的符号都先用词边界正则脚本验证真实存在。

- **v2 新增**：[`f01-connect-uri.md`](f01-connect-uri.md) —— connect 与 URI 方言分发：本地路径、对象存储桶与 db:// 企业版三条分支如何落到不同实现
- **v2 新增**：[`f02-connect-options-merge.md`](f02-connect-options-merge.md) —— ConnectBuilder 的三层选项合并：显式值、环境变量与默认值如何按 contains_key 定优先级
- **v2 新增**：[`f03-read-consistency-three-modes.md`](f03-read-consistency-three-modes.md) —— 读一致性三档：懒、强、最终如何决定一次读是否触达版本更新
- **v2 新增**：[`f04-listing-database-directory-tables.md`](f04-listing-database-directory-tables.md) —— 目录即表：common_prefixes 剥后缀成表名，validate_table_name 先于路径拼接
- **v2 新增**：[`f05-namespace-pushdown.md`](f05-namespace-pushdown.md) —— Namespace 下推：操作集合决定执行地点，order_by 等专有语义回退本地要求存储访问权
- **v2 新增**：[`f06-catalog-multiple-databases.md`](f06-catalog-multiple-databases.md) —— Catalog 多库：连接只持 catalog 引用按需派生库句柄，exist_ok/ignore_missing/cascade 分三种失败模式
- **v2 新增**：[`f07-remote-table-identifier.md`](f07-remote-table-identifier.md) —— 远端标识拼接：$ 连接命名空间路径与表名，缓存键用长度前缀避免分隔符碰撞

- **v2 新增**：[`f08-oauth-refresh-token-cache.md`](f08-oauth-refresh-token-cache.md) —— OAuth 与刷新令牌缓存：只落刷新令牌到私有目录，跨进程锁串行化续期，交互登录不持锁

- **v2 新增**：[`f09-named-secrets.md`](f09-named-secrets.md) —— 具名密钥按名分发：函数只记密钥名与交付变量，轮换不改版本，任何读取接口都不返回值

- **v2 新增**：[`f10-acl-role-bindings.md`](f10-acl-role-bindings.md) —— ACL 与角色绑定：主体—对象—权限三元组、对象白名单与服务端名字解析判定，组关系只读不写

- **v2 新增**：[`f11-create-table-modes.md`](f11-create-table-modes.md) —— create_table 三种模式：先试建、已存在才分派 Create/ExistOk/Overwrite，覆盖在写参数层换成 Overwrite

- **v2 新增**：[`f12-open-table-handle.md`](f12-open-table-handle.md) —— open_table 句柄解析：请求内选项与请求外分支版本分层，execute 先打开再按分支版本分派

- **v2 新增**：[`f13-consistency-wrapper-state.md`](f13-consistency-wrapper-state.md) —— 一致性包装状态单元：数据集、分支身份、钉住版本与内部快照如何共存并决定读路径

- **v2 新增**：[`f14-checkout-restore-time-travel.md`](f14-checkout-restore-time-travel.md) —— checkout 与 restore：签出只改本句柄只读视图，恢复才发布新版本改分支指针

- **v2 新增**：[`f15-branch-cherry-pick.md`](f15-branch-cherry-pick.md) —— 分支与 cherry-pick：开分支只派生独立指针共享历史，diff/dry-run 预演后才把差异挑回主线

- **v2 新增**：[`f16-tabledelta-row-diff-stream.md`](f16-tabledelta-row-diff-stream.md) —— TableDelta 差异流：两端版本钉住后按新增/更新/删除分流，Restore 与无稳定行标识时拒绝行级读者

- **v2 新增**：[`f17-add-write-modes.md`](f17-add-write-modes.md) —— add 写入与模式：追加/覆盖/NaN 策略/并行度四组正交旋钮，覆盖会重置表，Keep 写入但不进索引

- **v2 新增**：[`f19-update-delete-predicate.md`](f19-update-delete-predicate.md) —— update/delete 谓词驱动行变更：命中行进新版本、未命中沿用，返回行数与版本而非整表

- **v2 新增**：[`f20-unenforced-primary-key-metadata.md`](f20-unenforced-primary-key-metadata.md) —— 未强制主键：单列登记只写字段元数据，不校验唯一性，供 merge/RTE 去重/融合代理 id 消费

- **v2 新增**：[`f21-rte-write-lsm-single-shard.md`](f21-rte-write-lsm-single-shard.md) —— RTE 写路径：upsert 经 LSM 单分片追加层、读合并基准表并按主键去重，不支持形态报错回退

- **v2 新增**：[`f22-schema-evolution.md`](f22-schema-evolution.md) —— 加列/改列/删列：提交前拦下悬空绑定，各变更独立成版本，删列解绑先于投影两步提交

- **v2 新增**：[`f23-table-overrides.md`](f23-table-overrides.md) —— 表级覆盖：企业版单表后台参数按名字定位、读快照递归合并、空 patch 只读、reset 整体清空幂等

- **v2 新增**：[`f24-clone-rename-drop.md`](f24-clone-rename-drop.md) —— 表级管理：浅克隆共享文件独立 manifest、改名按后端能力分发、删除先摘名再区分同步与异步清理

- **v2 新增**：[`f25-checkpoint-rte-converge.md`](f25-checkpoint-rte-converge.md) —— checkpoint_rte：冻结实时写层钉住代次水位，客户端派发压缩并轮询到目标文件排空

- **v2 新增**：[`f26-computed-column-declaration.md`](f26-computed-column-declaration.md) —— 计算列声明：规则与输入写进字段元数据、全空列瞬时提交，值由后续 refresh 按分片填

- **v2 新增**：[`f27-refresh-freshness-signatures.md`](f27-refresh-freshness-signatures.md) —— refresh 填充：签名粗筛分片、探测精算空值，脏行位图与证书记在旁路 sidecar，一次 DataReplacement 提交

- **v2 新增**：[`f28-scan-pagination-projection.md`](f28-scan-pagination-projection.md) —— 普通扫描分页：limit/offset/select 三字段下推扫描器，结果按 Arrow 批次流返回

- **v2 新增**：[`f29-queryfilter-and-compose.md`](f29-queryfilter-and-compose.md) —— QueryFilter 三态：SQL/表达式/Substrait 的 AND 合成九宫格与延迟报错

## 关键取舍

**LanceDB 最重要的取舍是「不可变分片 + 版本指针」**。每次写入产生新版本，时间旅行只需换 manifest 指针；代价是查询句柄必须处理「看到哪个版本」的一致性策略。

**第二个取舍是「检索能力融入查询引擎」**。FTS 走 DataFusion UDTF、过滤走扫描器下推、`EXPLAIN ANALYZE` 能展示执行路径——检索不是旁路接口，而是计划的一部分。

**第三个取舍是「显式旋钮而非隐式决策」**。一致性策略、`prefilter` / `refine_factor`、索引类型、下推能力都由调用方显式选择，正确性边界在计划期报错。

**第四个取舍是「外部元数据不可信」**。Python registry 的 `_restore` 用 `model_construct` 先探查配置，远程代码与端点必须显式授权。

**与主核（多模态数据库内核 `engine/db/`）的关系**：两者在「版本可见性、索引访问方法、谓词下推、能力注册、编目分层」五个问题上同构；PG 的 `pg_index.indisvalid`、`pg_settings.source`、`pg_locks`、`pg_stat_activity.wait_event_type`、`EXPLAIN ANALYZE` 这些可查询视图，是 LanceDB 明显缺失的一层——**「系统当前是什么状态、为什么这样、实际做了什么」必须能回答**。

**与 AI 工程的关系**：五个域直接可用——句柄级一致性、版本快照、组合检索、两路融合、写后维护；agent 必须能钉住快照、校验外部元数据、显式授权远程能力，并让所有状态与执行路径可观测。

- **v2 新增**：[`f30-prefilter-fast-search.md`](f30-prefilter-fast-search.md) —— prefilter 与 fast_search：过滤与检索的先后、索引与实时的取舍
- **v2 新增**：[`f34-refine-factor-pq-rerank.md`](f34-refine-factor-pq-rerank.md) —— refine_factor 与 ef：PQ 候选放大和 HNSW 重排宽度的交界
- **v2 新增**：[`f35-distance-range-metric-scale.md`](f35-distance-range-metric-scale.md) —— distance_range 与距离类型：标量窗口、度量语义和余弦计划重写
- **v2 新增**：[`f36-approx-mode-bypass-index.md`](f36-approx-mode-bypass-index.md) —— approx_mode 与 bypass_vector_index：近似路径偏好和暴力判定的接线
- **v2 新增**：[`f37-create-plan-scanner-ann-normalize.md`](f37-create-plan-scanner-ann-normalize.md) —— create_plan：把查询装进扫描器，并在交接处统一距离尺度
- **v2 新增**：[`f38-explain-and-analyze-diagnostics.md`](f38-explain-and-analyze-diagnostics.md) —— explain_plan 与 analyze_plan：从物理计划文本到按节点量出的指标
- **v2 新增**：[`f39-take-offsets-row-ids.md`](f39-take-offsets-row-ids.md) —— take_offsets 与 take_row_ids：从唯一行查表到出现次数恢复
- **v2 新增**：[`f40-order-by-scan-in-order.md`](f40-order-by-scan-in-order.md) —— order_by 与 scan_in_order：存储顺序和结果排序是两套契约
- **v2 新增**：[`f41-index-enum-family.md`](f41-index-enum-family.md) —— Index 请求枚举与 IndexType 描述枚举：共用入口下的索引家族
- **v2 新增**：[`f42-ivf-builder-parameters.md`](f42-ivf-builder-parameters.md) —— IVF 构建器参数面：距离、分区、采样、迭代与目标大小的交接
- **v2 新增**：[`f43-pq-subvector-defaults.md`](f43-pq-subvector-defaults.md) —— PQ 参数与子向量数建议：缺省段数、位宽与构建请求的交接
- **v2 新增**：[`f44-ivf-hnsw-combinations.md`](f44-ivf-hnsw-combinations.md) —— HNSW 组合索引：分区内图导航与三种向量表示的叠加
- **v2 新增**：[`f45-scalar-index-family.md`](f45-scalar-index-family.md) —— 标量索引家族：八种索引变体、谓词加速面与参数交接
- **v2 新增**：[`f46-bloom-zonemap-skip-summary.md`](f46-bloom-zonemap-skip-summary.md) —— BloomFilter 与 ZoneMap：从构建参数到跳过不匹配组的证据
- **v2 新增**：[`f47-create-index-pipeline-replacement.md`](f47-create-index-pipeline-replacement.md) —— 建索引流水：字段解析、命名守卫与一次重建的边界
- **v2 新增**：[`f48-index-progress-and-waiter.md`](f48-index-progress-and-waiter.md) —— 索引构建进度与等待：作业句柄、名集轮询与超时边界
- **v2 新增**：[`f49-index-optimize-remap.md`](f49-index-optimize-remap.md) —— 索引优化与段重映射：增量索引、延迟重映射与 SQ 分区预检
- **v2 新增**：[`f50-fts-index-tokenizer-params.md`](f50-fts-index-tokenizer-params.md) —— 全文索引与分词参数：字段类型、块大小与构建期交接
- **v2 新增**：[`f51-fts-query-dsl-boolean-boost.md`](f51-fts-query-dsl-boolean-boost.md) —— 全文查询 DSL：Match、Phrase、Boost 与布尔组合的表示与下发
- **v2 新增**：[`f52-fts-table-function-query-json.md`](f52-fts-table-function-query-json.md) —— 全文检索表函数与查询 JSON：SQL 如何成为一个 FTS 扫描请求
- **v2 新增**：[`f53-fts-result-score-column.md`](f53-fts-result-score-column.md) —— 全文检索结果与分数列：内置相关度字段、输出投影与排序
- **v2 新增**：[`f54-execute-hybrid-two-leg-merge.md`](f54-execute-hybrid-two-leg-merge.md) —— execute_hybrid：双路召回、行标识对齐与融合前的批次交接
- **v2 新增**：[`f55-normalize-scores-rank.md`](f55-normalize-scores-rank.md) —— rank 与 normalize_scores：融合前的两路分数尺度统一
- **v2 新增**：[`f56-rrf-reranker.md`](f56-rrf-reranker.md) —— RRFReranker：按各路的实际次序倒数求和
- **v2 新增**：[`f57-rerankers-linear-mrr-colbert.md`](f57-rerankers-linear-mrr-colbert.md) —— 其他重排器：线性加权、加权倒数与 ColBERT 词级重排

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/table/dataset.rs` | `DatasetConsistencyWrapper` | 一致性句柄与时间旅行状态 |
| `rust/lancedb/src/table.rs` | `checkout` / `restore` / `list_versions` | 版本 API |
| `rust/lancedb/src/index/vector.rs` | `IvfPqIndexBuilder` / `IvfHnswPqIndexBuilder` | 向量索引族 |
| `rust/lancedb/src/table/create_index.rs` | `prepare_index` / `build_index` | 索引构建与发布 |
| `rust/lancedb/src/query.rs` | `full_text_search` / `prefilter` / `refine_factor` | 检索与过滤入口 |
| `rust/lancedb/src/query/hybrid.rs` | `rank` / `normalize_scores` | 混合结果归一化 |
| `rust/lancedb/src/rerankers/rrf.rs` | `RRFReranker` | RRF 融合 |
| `rust/lancedb/src/embeddings.rs` | `EmbeddingFunction` / `EmbeddingRegistry` | 嵌入函数注册 |
| `rust/lancedb/src/table/merge.rs` | `MergeInsertBuilder` | 事务性 Upsert |
| `rust/lancedb/src/catalog.rs` | `Catalog` / `CatalogConnection` | 两层编目 |

## 参考

- [LanceDB 官方文档](https://docs.lancedb.com/)
- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)
- [Lance 列存格式项目](https://github.com/lancedb/lance)
- [LanceDB 混合检索文档](https://docs.lancedb.com/guides/hybrid-search)

## 与主核 / AI 的关系

LanceDB 与主核（多模态数据库内核 `engine/db/`）在五个核心问题上给出同构答案，但可观测性差距明显——**这五个同构点恰好是本组 10 篇机制页的骨架**。

**其一，版本可见性。** `pinned_version` / `checkout_as_of` 对应主核 `engine/db/src/txn/mvcc.c` 的 MVCC 快照与 PG 的 REPEATABLE READ——**「一次读看到一致版本」是共同纪律**。

**其二，索引访问方法。** LanceDB 的 `IndexType` + builder 族对应 `engine/db/src/spi/index_am.h` 的访问方法与 PG 的 `pg_index.indisvalid`——**索引是类型化、可替换的内核对象**。

**其三，谓词下推。** `configure_scanner` / `canonicalize_sql_predicate` 对应主核 `engine/db/src/storage/heap_scan.c` 与 PG 的 `EXPLAIN ANALYZE`——**谓词应在正确层应用且执行路径可解释**。

**其四，能力注册。** `EmbeddingRegistry` / `NamespaceClientPushdownOperation` 对应 `engine/db/src/spi/registry.c` 与 PG 的 `pg_extension` / `pg_settings.source`——**能力要先注册、作用域要清楚、来源要可查**。

**其五，编目分层。** `Catalog → Database → Table` 对应主核 `engine/db/src/catalog/catalog.c` 与 PG 的 `pg_namespace` / `pg_class`——**跨库管理与库内对象分离**。

**但有一处成熟度差距值得主核与 agent 特别警惕：「状态、配置来源、执行路径要能查询」。** PG 的 `pg_locks`、`pg_stat_activity.wait_event_type`、`EXPLAIN ANALYZE`、`pg_settings.source`，主核的 `lockstat` / `catalog_stats`，都能回答「现在什么状态、为什么这样、实际做了什么」；LanceDB 的一致性策略、融合贡献与索引覆盖状态只在 Rust 代码里，缺少系统视图。

**对 AI 工程，十个机制直接可用。** 其一，**句柄级一致性**：不同任务各持策略。其二，**版本快照**：长任务钉住版本。其三，**组合索引**：按内存/精度/延迟点选 builder。其四，**两路融合**：RRF 抗量纲。其五，**显式旋钮**：把取舍交给调用方。其六，**外部元数据不可信**：先探查再授权。其七，**模糊写不重放**：用幂等键。其八，**写后索引维护**：optimize 显式安排。其九，**下推协商**：不假设服务方能力。其十，**状态可观测**：没有可观测性就没有自诊断。**

- **v2 新增**：[`f58-wal-pk-fusion-rte-primary-key-fallback.md`](f58-wal-pk-fusion-rte-primary-key-fallback.md) —— WAL-PK-FUSION：RTE 表混合检索的主键兜底

- **v2 新增**：[`f59-hybrid-query-shape-validation.md`](f59-hybrid-query-shape-validation.md) —— 混合检索的限制与查询形态校验

- **v2 新增**：[`f60-connect-and-python-sync-async.md`](f60-connect-and-python-sync-async.md) —— connect 入口与 Python 连接双面
- **v2 新增**：[`f61-async-connection-sync-wrapper.md`](f61-async-connection-sync-wrapper.md) —— AsyncConnection 与同步包装
- **v2 新增**：[`f62-python-query-builders.md`](f62-python-query-builders.md) —— Python 查询构建器家族与查询对象
- **v2 新增**：[`f63-query-result-metadata.md`](f63-query-result-metadata.md) —— QueryResult 与延迟元数据
- **v2 新增**：[`f64-lance-model-pydantic-schema.md`](f64-lance-model-pydantic-schema.md) —— LanceModel 与 Pydantic schema 映射
- **v2 新增**：[`f65-embedding-registry-function-resolution.md`](f65-embedding-registry-function-resolution.md) —— Embedding 注册表与函数解析
- **v2 新增**：[`f66-embedding-trust-boundary.md`](f66-embedding-trust-boundary.md) —— Embedding 基类与远程代码信任边界
- **v2 新增**：[`f67-table-write-sanitization.md`](f67-table-write-sanitization.md) —— 表写入口径与数据清洗
- **v2 新增**：[`f68-streaming-elastic-dataset.md`](f68-streaming-elastic-dataset.md) —— StreamingDataset：弹性可恢复训练加载
- **v2 新增**：[`f69-permutation-split-reader.md`](f69-permutation-split-reader.md) —— 置换与切分读取
- **v2 新增**：[`f70-python-index-config-types.md`](f70-python-index-config-types.md) —— Python 索引配置类型与原生校验
- **v2 新增**：[`f71-rest-client-retry-budget.md`](f71-rest-client-retry-budget.md) —— REST 客户端与重试预算
- **v2 新增**：[`f72-remote-write-arrow-upload.md`](f72-remote-write-arrow-upload.md) —— 远端写入执行计划与 Arrow IPC 上传
- **v2 新增**：[`f73-ipc-stream-incremental-decode.md`](f73-ipc-stream-incremental-decode.md) —— IPC 流增量解码与帧切分
- **v2 新增**：[`f74-remote-table-handle-dispatch.md`](f74-remote-table-handle-dispatch.md) —— 远端表句柄与方法分派
- **v2 新增**：[`f75-read-freshness-min-timestamp.md`](f75-read-freshness-min-timestamp.md) —— 读新鲜度头与最小时间戳
- **v2 新增**：[`f76-sql-query-arrow-flight.md`](f76-sql-query-arrow-flight.md) —— SQL 查询与 Arrow Flight 通道
- **v2 新增**：[`f77-job-handle-terminal-polling.md`](f77-job-handle-terminal-polling.md) —— 作业句柄与终态轮询
- **v2 新增**：[`f78-remote-error-mapping-diagnostics.md`](f78-remote-error-mapping-diagnostics.md) —— 远端错误映射与诊断信息
- **v2 新增**：[`f79-remote-flight-write-and-object-store-direct.md`](f79-remote-flight-write-and-object-store-direct.md) —— 远端数据通道：上传预算、http 交接与对象存储直读
- **v2 新增**：[`f80-mirrored-object-store-write-mirror.md`](f80-mirrored-object-store-write-mirror.md) —— 镜像对象存储与写镜像
- **v2 新增**：[`f81-blob-column-descriptors.md`](f81-blob-column-descriptors.md) —— Blob 列与描述符：大对象按描述符返回
- **v2 新增**：[`f82-blob-fetch-ranges-and-files.md`](f82-blob-fetch-ranges-and-files.md) —— Blob 取数：整列、区间与文件句柄
- **v2 新增**：[`f83-compact-small-files.md`](f83-compact-small-files.md) —— compact 合并小文件
- **v2 新增**：[`f84-prune-old-versions.md`](f84-prune-old-versions.md) —— prune 旧版本清理：版本引用、标签与伴随文件保护
- **v2 新增**：[`f85-materialized-view-definition-refresh.md`](f85-materialized-view-definition-refresh.md) —— 物化视图定义与整表替换式刷新
- **v2 新增**：[`f86-grouped-materialized-view.md`](f86-grouped-materialized-view.md) —— 带 GROUP BY 的物化视图：全量求值与分区模型绑定
- **v2 新增**：[`f87-logical-view-definition-only.md`](f87-logical-view-definition-only.md) —— 只保存定义的视图：读时规划、默认路径与目录维护
- **v2 新增**：[`f88-property-graph-definition-query.md`](f88-property-graph-definition-query.md) —— 属性图定义、节点边端点与 SQL 图查询
- **v2 新增**：[`f89-function-catalog-and-gpu-classes.md`](f89-function-catalog-and-gpu-classes.md) —— Function 目录：不可变版本、绑定与 GPU 类别
- **v2 新增**：[`f90-data-prewarm-and-preview.md`](f90-data-prewarm-and-preview.md) —— 数据预热与预览：保守剪枝、作业和报告口径
- **v2 新增**：[`f91-optimize-maintenance-entry.md`](f91-optimize-maintenance-entry.md) —— optimize 统一维护：本地组合、远端压缩与结果口径
- **v2 新增**：[`f92-refresh-fill-and-freshness-signatures.md`](f92-refresh-fill-and-freshness-signatures.md) —— 计算列刷新：输入签名、行级例外与终态证据
- **v2 新增**：[`f93-property-graph-definition-and-query.md`](f93-property-graph-definition-and-query.md) —— 属性图目录与 SQL 边界：节点、边与源表引用
- **v2 新增**：[`f94-data-prewarm-conservative-range.md`](f94-data-prewarm-conservative-range.md) —— 数据预热：源快照预览、提交回执与作业终态
- **v2 新增**：[`f95-remote-version-history-pages.md`](f95-remote-version-history-pages.md) —— 远端版本历史：目录分页、时间选择和具体版本签出
- **v2 新增**：[`f96-rte-spec-retirement-check.md`](f96-rte-spec-retirement-check.md) —— 退出实时写层：规格读取、关闭写入器与未收敛数据守卫
- **v2 新增**：[`f97-rte-open-writer-index-handoff.md`](f97-rte-open-writer-index-handoff.md) —— 已打开写入器的索引换岗：局部刷新、失败可见性与冻结内存表
- **v2 新增**：[`f98-function-column-status-shape-checks.md`](f98-function-column-status-shape-checks.md) —— 列状态先验形状：四类行计数、调度原因和同版快照
- **v2 新增**：[`f99-view-refresh-atomic-replace.md`](f99-view-refresh-atomic-replace.md) —— 物化视图全量刷新：URI 锁、可选钉版本、未提交新片段与 Update 事务，提交后靠版本 +1 认并发
- **v2 新增**：[`f100-ipc-dictionary-compaction-cut-rules.md`](f100-ipc-dictionary-compaction-cut-rules.md) —— IPC 上传前的字典压实与三步切分顺序：代理数组选子行、ListView 区间合并、单行不切、先落盘再发的原子性
- **v2 新增**：[`f101-job-receipt-accept-and-index-wait.md`](f101-job-receipt-accept-and-index-wait.md) —— 远程回执的四道关卡、先查再重试的提示、索引等待的当刻判据与超时诊断
- **v2 新增**：[`f100-job-profile-capture-validation-retention.md`](f100-job-profile-capture-validation-retention.md) —— 诊断采集快照：七个字段的同一性、两套时长数的上限、完成态强制带产物标号
- **v2 新增**：[`f100-name-validation-single-pass.md`](f100-name-validation-single-pass.md) —— 名字校验：七类共用字符白名单、表名独立错误类型、命名空间两条结构规则、报错前净化
- **v2 新增**：[`f115-server-info-provenance-structs.md`](f115-server-info-provenance-structs.md) —— 服务端构建身份三件套与 Display 兜底、ServerInfo 的八字段（三段版本 + 节点身份 + 四个配置镜像）、配置不等于实情
- **v2 新增**：[`f116-sql-job-receipt-row.md`](f116-sql-job-receipt-row.md) —— ReceiptRow 的「恰好一行」读法（saturating_add、候选、filter）；job_id 的缺列/空串/空值/空白/类型五种情形
- **v2 新增**：[`f117-remote-module-surface-and-job-id.md`](f117-remote-module-surface-and-job-id.md) —— remote 模块门面（十二个子模块、pub use 重导出、三个内容类型常量）与 extract_job_id（解析 JSON、取非空 job_id，四种失败都 None）
- **v2 新增**：[`f118-polars-arrow-c-ffi-convertors.md`](f118-polars-arrow-c-ffi-convertors.md) —— Polars↔Arrow 的 C FFI 零拷贝转换：schema 往返 + RecordBatch→DataFrame + 数组单向
- **v2 新增**：[`f119-data-sanitize-coerce-schema.md`](f119-data-sanitize-coerce-schema.md) —— LanceDB 的 data/sanitize.rs：coerce_schema 把批次按目标 Schema 强转
