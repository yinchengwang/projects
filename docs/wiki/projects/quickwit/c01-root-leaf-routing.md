---
project: quickwit
feature: root-leaf-routing
title: Root 规划与 Leaf 执行的两阶段检索
page_type: feature
schema_version: 1
refs:
  - path: quickwit/quickwit-search/src/root.rs
    symbols: [root_search, search_partial_hits_phase, fetch_docs_phase, plan_splits_for_root_search]
  - path: quickwit/quickwit-search/src/search_job_placer.rs
    symbols: [SearchJobPlacer, assign_jobs, Job]
  - path: quickwit/quickwit-search/src/lib.rs
    symbols: [list_relevant_splits, SearcherNode, GlobalDocAddress]
  - path: quickwit/quickwit-metastore/src/metastore/mod.rs
    symbols: [ListSplitsQuery, SortBy, MetastoreServiceExt]
---
## 一句话职责

把一次跨索引查询拆成「root 解析与剪枝 → 按 split 切成作业 → 派给叶子节点做 partial hits → 只把命中的文档号拿回来 → 按文档号再取一次原文」两阶段分布式流程。

## 机制是什么

`root_search` 的文档注释就是整条流程的提纲，四条编号：「1. Sends leaf requests over gRPC to multiple leaf nodes. 2. Merges the search results. 3. Sends fetch docs requests to multiple leaf nodes. 4. Builds the response with docs and returns.」两阶段的意义在于：第一阶段只搬「谁的哪一段的第几个文档」，第二阶段才搬文档原文，于是网络传输量与命中数成正比，而不是与 split 大小成正比。

**root 的规划阶段先解析索引再剪 split。** `plan_splits_for_root_search` 先发 `ListIndexesMetadataRequest` 拿到 `IndexMetadata`，再 `ensure_all_indexes_found` 校验显式索引名（通配符与负模式不算缺失），然后 `validate_request_and_build_metadata` 解析查询 AST、校验排序字段与 `search_after`，最后 `refine_and_list_matches` 把时间范围、tag 过滤与索引 UID 一起塞进 `ListSplitsQuery`。

**split 的筛选条件是三个与查询形状无关的字段。** `list_relevant_splits` 只设四类条件：`with_split_state(SplitState::Published)`（只查已发布）、`with_time_range_start_gte`、`with_time_range_end_lt`、`with_tags_filter`。全部落在 `ListSplitsQuery` 的字段上，而 `ListSplitsQuery` 还带 `SortBy`（`None`/`Staleness`/`IndexUid`/`MaturityTimestamp`）与分页字段，说明它同时服务于搜索、删除与压缩三条路径。

**作业单位是 `SearchJob`，成本由「文档数 × 查询复杂度」估。** `SearchJob::new` 里 `cost = compute_split_query_cost(num_docs, query_complexity_factor)`；`compute_split_query_cost` 的实现是 `(FIXED_SPLIT_COST + num_docs / DOCS_PER_COST_UNIT) * query_complexity_factor`，其中 `FIXED_SPLIT_COST = 5`、`DOCS_PER_COST_UNIT = 100_000`。复杂度因子来自 `cost.rs` 里的一组手调权重：`Q_TERM = 1.0`、`Q_RANGE = 1.5`、`Q_WC_TRAILING = 2.0`、`Q_WC_LEADING = 125.0`、`Q_PHRASE_PREFIX = 1.5`，聚合则是 `AGG_TERMS = 3.0`、`AGG_COMPOSITE = 6.0`、`AGG_DATE_HISTOGRAM = 8.0`，注释说明这些权重是「found by testing different query shapes in a benchmark environment」。

**派发用 rendezvous 哈希做主序、用负载做准入。** `assign_jobs_inner` 先给每个候选节点取一次 `get_load`（超时 200 毫秒，注释「a slow response is treated the same as no response so that one unresponsive node cannot delay the entire query」），然后算 `target_load = (existing_load + total_load) * 105 / (100 * schedulable)`，并迭代剔除自身负载已超目标的节点；逐个作业 `sort_by_rendez_vous_hash(&mut candidate_nodes, job.split_id())` 后取第一个负载低于目标的节点。哈希键是 split id，所以「同一个 split 尽量去同一台机器」是内建的亲和性。

**合并阶段把 leaf 响应当 `Fruit` 再合一遍。** `search_partial_hits_phase` 里 `make_merge_collector(search_request, ...)` 造一个空收集器，再 `merge_collector.merge_fruits(leaf_search_results)`——把每个 leaf 的 `LeafSearchResponse` 当成一个待合并的 `Fruit`，这样「top-k 归并」与「聚合中间结果归并」复用同一套 tantivy `Collector` 语义。合并跑在 `search_thread_pool().run_cpu_intensive_with_priority(Priority::High, ...)`，注释解释了升优先级的原因：「Merging is a cpu-bound task. Prioritize it over queued split searches to avoid delaying the final response once all leaf responses are available.」

**第二阶段按「命中顺序」还原结果。** `fetch_docs_phase` 先建 `hit_order: HashMap<(split_id, segment_ord, doc_id), usize>` 记录每个 partial hit 在第一阶段结果里的名次，取回 `LeafHit` 后再 `sort_by_key(|(position, _)| *position)` 还原——因为多个 leaf 的 fetch 是并发返回的，顺序不可依赖。

**滚动（scroll）与 fetch docs 共用一条路径。** `search_partial_hits_phase_with_scroll` 在外层包了 scroll 逻辑，`max_scroll_ttl` 还会断言 `split_deletion_grace_period` 不小于 `MINIMUM_DELETION_GRACE_PERIOD`，并从 grace period 里再扣 2 分钟——注释写「We remove an extra margin of 2minutes from the split deletion grace period.」

## 怎么实现的

**请求校验集中在 `validate_request_and_build_metadata`。** 它拆出 `validate_sort_field_types`、`validate_requested_snippet_fields`、`validate_sort_by_fields_and_search_after` 三条，`check_is_fast_field` 单独一条——排序字段必须是 fast field，否则直接报错而不是退化成慢路径。

**`SORT_DOC_FIELD_NAMES` 是两个魔法排序字段名。** 常量 `&["_shard_doc", "_doc"]` 让「按文档顺序」成为可排序的伪字段，配合 `SortBy::IndexUid` 之类的 metastore 排序可以做出稳定的翻页。

**split 上限是一道硬闸门。** `root_search` 在规划完成后检查 `searcher_config.max_splits_per_search`，超过就 `error!` 并返回 `SearchError::InvalidArgument("Number of targeted splits {num_splits} exceeds the limit {max_total_split_searches}")`——不是截断，是拒绝。

**全局文档地址是可序列化的字符串。** `GlobalDocAddress` 的 `Display` 写成 `{split}:{segment_ord:08x}:{doc_id:08x}`，`FromStr` 用 `splitn(3, ':')` 加十六进制解析；这让「一个命中」能跨进程、跨语言传递，也是 ES 兼容层里 `_id` 的原料。

**聚合结果用 postcard 序列化跨节点传。** `finalize_aggregation` 从 `intermediate_aggregation_result` 的字节串 `postcard::from_bytes` 出 `IntermediateAggregationResults`，再 `into_final_result(aggregations, limits)` 收成 `AggregationResults`，最后 `postcard::to_stdvec` 回字节。`finalize_aggregation_if_any` 还留了 `skip_aggregation_finalization` 开关，让调用方可以拿中间态。

**第二阶段刻意不再取一次负载。** `assign_client_fetch_docs_jobs` 先把 `partial_hits` 按 `split_id` 分组（每个 split 一个 `FetchDocsJob`，cost 是它要取回的命中数），再调 `assign_jobs_ignoring_load(fetch_docs_req_jobs, &HashSet::new())`，注释直接给了理由：「don't do a second call to GetLoad to place fetch_docs jobs」——第二阶段紧接第一阶段，节点负载几乎没变，省掉一轮 RTT 比省一次派发偏差更值。

**规划与执行各自被包成带指标的未来。** `root_search` 里 `RootSearchMetricsFuture` 把「规划」与「执行」包成两个带指标的未来，`step` 分别是 `RootSearchMetricsStep::Plan` 与 `RootSearchMetricsStep::Exec { num_targeted_splits }`；执行结束后 `search_response.elapsed_time_micros = start_instant.elapsed().as_micros() as u64` 再返回，指标与副作用都收敛在这两个包装里。

**root 只看契约，gRPC 细节被 `ClusterClient` 收走。** `SearchJobPlacer` 持有 `SearcherPool`（地址到 `SearcherNode` 的映射），`ClusterClient` 对外只提供 `leaf_search`、`fetch_docs`、`leaf_list_fields`、`leaf_list_terms` 等方法，最外层再套 `retry` 模块处理重试；于是 root 的编排逻辑里看不到任何 tonic 类型。



## 关键取舍

**源码事实：** `root.rs` 的 `root_search` 四步注释、`max_splits_per_search` 的 `InvalidArgument` 拒绝、`SORT_DOC_FIELD_NAMES` 常量、`is_top_5pct_memory_intensive` 与 `rate_limited_info!(limit_per_min = 5, ...)`；`cost.rs` 的 `FIXED_SPLIT_COST = 5`、`DOCS_PER_COST_UNIT = 100_000`、`Q_WC_LEADING = 125.0` 与「found by testing different query shapes in a benchmark environment」；`search_job_placer.rs` 的 `GET_LOAD_TIMEOUT = 200ms`、`ALLOWED_DIFFERENCE = 105` 与「found no lightly loaded searcher … should never happen」；`root.rs` 的 `max_scroll_ttl` 里「We remove an extra margin of 2minutes」。

**架构推论：** 两阶段设计把「算分」与「取原文」解耦，于是第一阶段可以被 leaf 缓存、可以被 warmup 优化，而第二阶段的成本只与 `max_hits` 有关。

**架构推论：** 用 split id 做 rendezvous 哈希键，使得「同一 split 反复被同一节点搜」成为默认行为，热缓存不需要任何显式亲和配置。

**架构推论：** 成本模型是纯静态估算（文档数 × 查询形状权重），不读取运行期 IO 统计；好处是可复现、可单测，代价是遇到冷热数据差异大的场景会派偏。

**而有一处主核明显更强：代价模型的证据链。** 主核 `engine/db/` 的 `exec_cost` 与 `EXPLAIN ANALYZE` 能给出「估算 vs 实际」的对照，让计划偏差可被观测与修正；Quickwit 的复杂度权重是写死的常量表，线上派发偏了只能靠 `job_assigned_total` 的 `affinity` 标签与耗时指标反推，没有「预估-实际」的闭环。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `quickwit/quickwit-search/src/root.rs` | `root_search` | 两阶段检索的总入口与 split 上限闸门 |
| `quickwit/quickwit-search/src/root.rs` | `plan_splits_for_root_search` | 解析索引、校验请求、剪出目标 split |
| `quickwit/quickwit-search/src/root.rs` | `search_partial_hits_phase` | 切作业、派发、合并 leaf 的 partial hits |
| `quickwit/quickwit-search/src/root.rs` | `fetch_docs_phase` | 第二阶段按文档号取原文并按名次还原 |
| `quickwit/quickwit-search/src/search_job_placer.rs` | `SearchJobPlacer` | rendezvous 哈希 + 负载准入的作业派发 |
| `quickwit/quickwit-search/src/search_job_placer.rs` | `assign_jobs` | 带负载查询的批量作业分配 |
| `quickwit/quickwit-search/src/search_job_placer.rs` | `Job` | 以 split_id 与 cost 为契约的作业抽象 |
| `quickwit/quickwit-search/src/lib.rs` | `list_relevant_splits` | 用 ListSplitsQuery 剪出 Published split |
| `quickwit/quickwit-search/src/lib.rs` | `SearcherNode` | 一个叶子节点的标识与 gRPC 客户端 |
| `quickwit/quickwit-search/src/lib.rs` | `GlobalDocAddress` | `split:segment:doc` 的可序列化命中地址 |
| `quickwit/quickwit-metastore/src/metastore/mod.rs` | `ListSplitsQuery` | 状态、时间、tag、opstamp、成熟度的组合过滤 |
| `quickwit/quickwit-metastore/src/metastore/mod.rs` | `SortBy` | Staleness / IndexUid / MaturityTimestamp 三种排序 |
| `quickwit/quickwit-metastore/src/metastore/mod.rs` | `MetastoreServiceExt` | 流式列举 split 的扩展方法 |

## 参考

- [Quickwit 源码：search/root.rs](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-search/src/root.rs)
- [Quickwit 源码：search_job_placer.rs](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-search/src/search_job_placer.rs)
- [Quickwit 查询语言文档](https://quickwit.io/docs/reference/query-language)
- [Rendezvous 哈希的介绍](https://en.wikipedia.org/wiki/Rendezvous_hashing)
- [Quickwit 的 scroll 机制文档](https://github.com/quickwit-oss/quickwit/blob/main/docs/internals/scroll.md)

## 与主核 / AI 的关系

Quickwit 的两阶段检索与主核 `engine/db/` 的查询执行在同一个问题上分道：前者是「多个无状态叶子节点各扫若干不可变文件」，后者是「单实例内的火山模型按页拉取」。

**其一，两阶段 vs 单阶段流水线。** Quickwit 必须先把命中的坐标搬回来再取原文，因为原文在远端对象存储里；主核的行与列都在本地页里，取一条记录只需再多读一页。

**其二，split 剪枝 vs 谓词下推。** 前者靠元数据里的 `time_range` 与 `tags` 在规划期排除整块；主核靠 `exec_scan` 的谓词与索引统计，在页级决定是否继续。

**其三，静态代价模型 vs `exec_cost`。** 前者的权重是一张手调常量表；主核的代价估算参与计划选择，并且能被 `EXPLAIN` 展示、被 `EXPLAIN ANALYZE` 校验。

**其四，`GlobalDocAddress` vs `(表,页,槽)` 元组。** 前者的十六进制字符串形式可跨进程跨语言；主核的行标识是 `(relfilenode, blocknum, offset)`，只在实例内有效。

**其五，`max_splits_per_search` vs 计划节点预算。** 前者是硬性拒绝，防的是打爆叶子集群；主核靠内存与超时约束，缺省的拒绝阈值要由 DBA 配置。

对 agent 工程的 5 条启示：其一，**把「搬坐标」与「搬内容」分成两阶段**，是大规模检索里最有效的一次网络优化；其二，**亲和性用哈希键表达**，`sort_by_rendez_vous_hash(..., job.split_id())` 比显式的「同租户同机」规则更稳；其三，**代价权重表要标注来源**，「在基准环境里测出来的相对值」比一句「经验值」可信得多；其四，**超时要短且失败要降级**，200 毫秒取不到负载就当不可达，比拖慢整条查询好；其五，**顺序依赖要用显式索引还原**，`hit_order` 这种「先记名次再排序」的做法，是并发归并里最容易漏掉的一道。
