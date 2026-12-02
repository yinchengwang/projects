---
project: diskann
feature: filtered-search
title: 标签过滤与自适应 L 搜索
page_type: feature
schema_version: 1
refs:
  - path: diskann-label-filter/src/parser/query_parser.rs
    symbols: [ALLOWED_DEPTH_LIMIT, QueryFilterError, get_value_by_path, parse_query_filter]
  - path: diskann-label-filter/src/kv_index/inverted_index_provider_impl.rs
    symbols: [GenericIndex, reverse_key, PostingList]
  - path: diskann-label-filter/src/inline_beta_search/inline_beta_filter.rs
    symbols: [InlineBetaStrategy, InlineBetaComputer, beta, FilterResults]
  - path: diskann/src/graph/search/inline_filter_search.rs
    symbols: [AdaptiveL, InlineFilterSearch, sample_count, scale_factor]
---
## 一句话职责

把过滤谓词编码成 AST 并映射到整数 ID，用 Roaring 位图倒排索引和 inline beta 策略在图搜索中直接偏向匹配过滤条件的候选。

## 机制是什么

`diskann-label-filter` 把标签过滤拆成三段：**谓词解析**（`parser/query_parser.rs`）、**倒排索引**（`kv_index/` + `stores/bftree_store.rs`）、**搜索时过滤**（`inline_beta_search/`）。

`parse_query_filter(filter: &Value)` 把 JSON 对象转成 `ASTExpr`，支持 `$and` / `$or` / `$not` 与比较操作（`CompareOp`），多字段隐式 AND。`ALLOWED_DEPTH_LIMIT = 2` 硬限制嵌套深度，超深直接返回 `QueryFilterError::NestingTooDeep { max_depth }`——**把不可控的谓词复杂度挡在解析阶段**。`get_value_by_path` 用点号路径（如 `specs.cpu`）从嵌套 JSON 取值，遇到非对象就返回 `None`。`QueryFilterError` 区分 `UnsupportedLogicalOperator` / `UnsupportedComparisonOperator` / `InvalidValueType` / `ParseFailure`，错误消息可定位到具体算子。

倒排索引把「属性=值」编码成 key：`GenericIndex::insert` 对每个 `(field, value)` 调 `KeyCodec::encode_field_value_key`，取回该 key 的 `PostingList`，插入 `doc_id` 后序列化写回 `KvStore`；同时写一条 `reverse_key(doc_id)` → 所有 key 列表的反向映射，`delete` 时据此逐条从 posting list 移除。空 posting list 直接 `del(key)`。**这是标准倒排索引的 KV 化实现**——上层只依赖 `KvStore` / `PostingList` / `KeyCodec` 三个 trait，后端可替换。

搜索时有两种用法：**inline beta**（`InlineBetaStrategy` 包装任意 `SearchStrategy`，把 inner accessor 包成 `EncodedDocumentAccessor`）；**后处理过滤**（`FilterResults` 对候选逐个求谓词、只转发匹配者）。`InlineBetaComputer::apply` 的逻辑极简：谓词匹配就把距离乘 `beta_value`（默认 `FILTER_BETA = 0.5`），不匹配保持原距离；谓词求值失败时 `tracing::warn!` 后按「未指定谓词」处理。

## 怎么实现的

`ASTLabelIdMapper` 实现 `ASTVisitor`，把 `ASTExpr` 转成 `ASTIdExpr<u64>`。注释说得很清楚：对不使用关系运算符（`<` `<=` `>` `>=`）的谓词子集，可以把属性映射到唯一 ID，**搜索时比较数字而不是「字段名+值」组合**。属性→ID 的映射由 `RoaringAttributeStore` 在插入时维护、`AttributeEncoder` 在搜索时读取（`Arc<RwLock<AttributeEncoder>>`）。`_lookup` 遇到查询里有、数据集里没有的属性，返回 `ANNError::message("{field}+{op} present in the query does not exist in the dataset.")`——**不匹配不是静默空结果，而是显式错误**。

`InlineBetaStrategy::search_accessor` 做三层拼装：先从 inner strategy 拿到基础 `SearchAccessor`，再从 `DocumentProvider` 拿 `attribute_accessor()` 与 `attribute_map()`，最后 `EncodedDocumentAccessor::new(inner_accessor, attribute_accessor, attribute_map, query.filter_expr(), beta)`。`FilterResults::post_process` 则是另一个极端——它遍历候选、对每个 candidate 调 `accessor.attributes_for(...)` 求谓词、只把匹配者交给 inner post processor，代码注释自己承认「This is a poor implementation - we should ideally be caching attributes of a point along with neighbor」，但为不改核心算法而暂时保留。

`AdaptiveL` 来自核心 crate（`diskann/src/graph/search/inline_filter_search.rs`）。注释给出约束依据：「Because no scaling of results can occur with match rate greater than 10%, at least 10 samples must be seen before adaptive L can be applied」。`AdaptiveL::new` 校验 `scale_factor >= 1.0` 且 `sample_count >= 10`，否则 `ScaleFactorLessThanOne` / `SampleCountLessThanTen`。**过滤选择性低时自动放大 L**，避免「过滤后候选不足」的召回塌方。

## 关键取舍

**源码事实：** `diskann-label-filter/src/parser/query_parser.rs`（811 行）中 `ALLOWED_DEPTH_LIMIT = 2`，`parse_query_filter_with_depth` 在 `depth > ALLOWED_DEPTH_LIMIT` 时返回 `NestingTooDeep`。`inline_beta_filter.rs`（186 行）的 `InlineBetaComputer::apply` 把匹配候选距离乘 `beta_value`，失败时 `tracing::warn!` 并按未过滤处理；`FilterResults::post_process` 的注释明确写着「This is a poor implementation ... TODO: Fix for performance」。`inline_filter_search.rs` 要求 `sample_count >= 10`、`scale_factor >= 1.0`。

**架构推论：** 「深度上限」是把重写攻击/性能不确定性挡在解析层——与 PG 的 `statement_timeout` 不同，这里直接拒绝结构。

**架构推论：** 「beta 软过滤」用距离缩放而非硬裁剪，保留图搜索的连通性——但 `beta` 是经验参数，不是召回保证。

**架构推论：** 「属性→ID 编码」把字符串比较变成整数比较，是典型的空间换时间；代价是查询出现未知属性时直接报错。

**架构推论：** 「后处理过滤与 inline 过滤并存」说明这是一种渐进式优化：正确性先由后处理保证，性能再由 inline beta 提升。

**而有一处主核明显更强：** PG 的 `EXPLAIN ANALYZE` 会给出过滤条件的实际选择率与行数估计，`pg_stat_activity.wait_event_type` 能观察等待点；DiskANN 的 beta 与采样数只是静态旋钮，过滤 selectivity 不可观测、不可反馈。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `diskann-label-filter/src/parser/query_parser.rs` | `ALLOWED_DEPTH_LIMIT` | 详见正文分析 |
| `diskann-label-filter/src/parser/query_parser.rs` | `QueryFilterError` | 详见正文分析 |
| `diskann-label-filter/src/parser/query_parser.rs` | `get_value_by_path` | 详见正文分析 |
| `diskann-label-filter/src/parser/query_parser.rs` | `parse_query_filter` | 详见正文分析 |
| `diskann-label-filter/src/kv_index/inverted_index_provider_impl.rs` | `GenericIndex` | 详见正文分析 |
| `diskann-label-filter/src/kv_index/inverted_index_provider_impl.rs` | `reverse_key` | 详见正文分析 |
| `diskann-label-filter/src/kv_index/inverted_index_provider_impl.rs` | `PostingList` | 详见正文分析 |
| `diskann-label-filter/src/inline_beta_search/inline_beta_filter.rs` | `InlineBetaStrategy` | 详见正文分析 |
| `diskann-label-filter/src/inline_beta_search/inline_beta_filter.rs` | `InlineBetaComputer` | 详见正文分析 |
| `diskann-label-filter/src/inline_beta_search/inline_beta_filter.rs` | `beta` | 详见正文分析 |
| `diskann-label-filter/src/inline_beta_search/inline_beta_filter.rs` | `FilterResults` | 详见正文分析 |
| `diskann/src/graph/search/inline_filter_search.rs` | `AdaptiveL` | 详见正文分析 |
| `diskann/src/graph/search/inline_filter_search.rs` | `InlineFilterSearch` | 详见正文分析 |
| `diskann/src/graph/search/inline_filter_search.rs` | `sample_count` | 详见正文分析 |
| `diskann/src/graph/search/inline_filter_search.rs` | `scale_factor` | 详见正文分析 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)
- [DiskANN 项目 Wiki（论文与机制总览）](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)
- [DiskANN 论文（NeurIPS 2019）](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)

## 与主核 / AI 的关系

标签过滤与自适应 L 在主核（多模态数据库内核 `engine/db/`）中对应谓词下推与索引选择率估计，是「向量检索与结构化过滤如何共存」的经典问题。

**其一，倒排索引 vs PG 索引。** `GenericIndex` 把 `(field, value)` 编码成 key、posting list 存 doc id、反向 key 支持删除，对应 PG 的 B-tree / GIN 索引与 `CREATE INDEX`——**「属性过滤要有独立索引结构」**。PG 的 `pg_index` / `pg_class` 可查索引定义与大小，DiskANN 的 KV 倒排无目录。

**其二，深度上限 vs statement_timeout。** `ALLOWED_DEPTH_LIMIT = 2` 直接拒绝过深谓词，对应 PG 的 `statement_timeout` / `lock_timeout` 限制失控查询——**「复杂度上限要在入口强制」**。但 PG 是超时中止、可观测，DiskANN 是解析期报错、不记录被拒查询。

**其三，beta 软过滤 vs WHERE 谓词。** `InlineBetaComputer::apply` 把匹配候选距离乘 0.5 而非硬排除，对应 PG 的 `WHERE` 子句严格过滤——**「软偏向保留图连通性，但牺牲严格语义」**。这是 DiskANN 的有意取舍：PG 的过滤是语义保证，beta 只是启发式。

**其四，属性→ID 编码 vs pg_attribute。** `ASTLabelIdMapper` 把字符串属性映射成 u64 比较，对应 PG 的 `pg_attribute.attnum` 把列名映射成列号——**「名字在入口解析，内部用整数」**。PG 的映射能查系统表，DiskANN 的 `AttributeEncoder` 只活在进程内。

**其五，AdaptiveL vs 选择率估计。** `sample_count >= 10` 后才放大 L，对应 PG 的 `ANALYZE` 统计与 planner 选择率估计——**「过滤 selectivity 低时要放大搜索预算」**。PG 用 `pg_stats` 存统计，DiskANN 只采样当前查询。

**而有一处主核明显更强：**「过滤语义与选择率是系统级可查询的」。PG 的 `EXPLAIN ANALYZE` 给出过滤后实际行数、`pg_stats` 给出列分布、`pg_settings.source` 给出 enable_* 参数来源；DiskANN 的 beta 与采样数是静态旋钮，selectivity 不可观测也不可反馈。

对 agent 的启示有五条。其一，**「结构化过滤要有倒排索引」**：agent 记忆的属性检索不能只靠向量。其二，**「谓词复杂度设硬上限」**：防止恶意或失控查询。其三，**「软过滤要标明是启发式」**：不能当作语义保证。其四，**「内部用整数 ID」**：名字解析一次、后面比较数字。其五，**「选择率要可观测可反馈」**：agent 的过滤预算要按实际命中率调整。
