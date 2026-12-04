---
project: quickwit
feature: leaf-tantivy-integration
title: Leaf 侧 tantivy 打开、预热与收集
page_type: feature
schema_version: 1
refs:
  - path: quickwit/quickwit-search/src/leaf.rs
    symbols: [leaf_search_single_split, open_split_bundle, warmup, open_index_with_caches, multi_index_leaf_search]
  - path: quickwit/quickwit-search/src/collector.rs
    symbols: [QuickwitCollector, QuickwitSegmentCollector, merge_fruits]
  - path: quickwit/quickwit-search/src/leaf_cache.rs
    symbols: [LeafSearchCache, CacheKey]
  - path: quickwit/quickwit-search/src/service.rs
    symbols: [SearcherContext, SearchService]
  - path: quickwit/quickwit-directories/src/hot_directory.rs
    symbols: [HotDirectory, write_hotcache]
---
## 一句话职责

在叶子节点上把远端对象存储里的一个 `.split` 文件打开成可检索的 tantivy `Index`，按查询先「预热」它将要读的字节，再在 split 内执行检索并产出 partial hits。

## 机制是什么

tantivy 的检索是同步的、不能在中途 await 下载，而 Quickwit 的索引在对象存储里。`warmup` 的文档注释把这条约束说得很清楚：「Tantivy search does not make it possible to fetch data asynchronously during search. It is required to download all required information in advance. This is the role of the `warmup` function.」整篇 leaf 机制都围绕「先把要读的字节拉齐，再同步搜」。

**打开一个 split 只需一次范围请求。** `open_split_bundle` 构造出 `{split_id}.split` 文件名，再 `cached_storage.get_slice(&split_file, footer_start..footer_end)` 一次取回 footer 区间，交给 `BundleStorage::open_from_split_bytes(cached_storage, split_file, footer_data)` 解析出「文件到字节区间的映射表 + hotcache」。split 的 footer 里同时装着 bundle 元数据（各文件的 `[start, end)`）与 hotcache，所以「打开索引」与「拿到预置缓存」是同一个读取动作。

**hotcache 是打包期算出来的「启动必读集」。** `write_hotcache` 的文档注释：「Given a tantivy directory, automatically identify the parts that should be loaded on startup and writes a static cache file called hotcache in the `output`.」它的做法很巧：把目录包一层 `CachingDirectory::new_unbounded` 再包 `DebugProxyDirectory`，打开 `Index` 并逐个字段访问 `inverted_index(field)`，把这次「首次访问」产生的所有读操作记为需要预置的区间；注释解释了为什么要多包一层缓存——「in order to defensively ensure that the content of the directory that will be written in the hotcache is precisely the same that was read on the first pass.」体积过大的切片会被跳过（判据是 len < 10_000_000），但有两个例外直接写在条件里：路径以 store 或 	erm 结尾的一律保留，注释点明了原因「the term dictionray index and the docstore index are required for quickwit to work.」，并提醒「we need to work on string here because Path::ends_with has very different semantics.」

**目录栈是四层组合。** `open_index_with_caches` 依次套：`BundleStorage`（把单文件当多文件）→ `StorageDirectory`（把 Storage 当 tantivy 目录）→ 可选 `CachingDirectory`（带内存字节区间缓存与可选的 `MemoryReserver`）→ `HotDirectory::open(caching_directory, hotcache_bytes)`。然后在 `Index::open(hot_directory)` 之后注入三个运行期依赖：用户 tokenizer、fast field normalizer、以及一个进程级的表达式编译缓存（`QW_EXPR_COMPILATION_CACHE_CAPACITY`，默认 256 项）。

**预热是按「查询需要什么」分类并行拉的。** `warmup` 用 `tokio::try_join!` 同时跑七路：`warm_up_terms`、`warm_up_term_ranges`、`warm_up_full_term_dictionaries`、`warm_up_fastfields`、`warm_up_fieldnorms`、`warm_up_all_postings`、`warm_up_automatons`。哪一路需要哪些字段，由 `WarmupInfo` 决定——它由 `doc_mapper.query_and_ast(...)` 返回的 `warmup_info` 与 `collector.warmup_info()` 合并后 `simplify()` 得到。

**「必需词不在」可以提前判空整个 split，并把结论缓存下来。** `warmup` 只在单段 split 上装 `abort_token`（`searcher.segment_readers().len() == 1 && !warmup_info.required_terms.is_empty()`），`warm_up_terms` 一旦发现某个必需词的倒排表为空就触发取消，其余六路通过 `run_cancellable` 立刻退出，函数返回 `WarmupOutcome::NoMatches`。同时 `on_absent` 回调把「该 split 缺该词」写进 `predicate_cache`，键是 `term_absence_cache_key(term)`，注释解释了为什么这个结论永久有效：「Absence is an immutable, query- and time-window-independent property of the split」。

**结果缓存以「split + 请求 + 有效时间窗」为键。** `CacheKey` 有三个字段：`split_id`、**去掉了时间范围的** `request`、以及 `merged_time_range`（请求时间窗与 split 时间窗的交集）。`LeafSearchCache::put` 还会覆盖 `resource_stats` 写入 `partial_result_cache_num_splits = 1`，注释是「We overwrite the original stats so that we get the right counter on cache hits.」

**收集器分两级：段级与 split 级。** `QuickwitSegmentCollector` 每个 segment 一个，`collect_block` 一次收一整块 `filtered_docs`（不是逐文档），`harvest` 产出 `LeafSearchResponse`；它的 `Fruit` 类型直接就是 `tantivy::Result<LeafSearchResponse>`，于是「段 → split」与「split → root」两级归并可以用同一套 `merge_fruits` 语义。

## 怎么实现的

**段级收集器把「排序值」压成 u64 再还原。** `SegmentPartialHit` 只有 `sort_value`/`sort_value2`/`doc_id` 三个字段，注释写着「Normalized to u64, the typed value can be reconstructed with SortingFieldExtractorComponent.」；`into_partial_hit` 再用 `first.convert_u64_ff_val_to_sort_value(...)` 把 u64 还原成带类型的 `SortValue`。这是「跨节点只传整数」的关键一步。

**聚合中间结果用 postcard 序列化。** `harvest` 里对 `FindTraceIdsSegmentCollector` 与 `TantivyAggregationSegmentCollector` 分支分别 `postcard::to_allocvec(...)`，注释是「Collector fruit should be serializable.」——聚合的中间态因此可以跨 leaf 边界传递。

**并发与内存有两道闸门。** `SearcherContext` 持有 `search_permit_provider: SearchPermitProvider` 与三个缓存（`leaf_search_cache`、`predicate_cache`、`split_cache_opt`）以及 `storage_cache_opt`；`SearchPermitProvider` 的文档说「Each permit initially reserves a slot for the warmup (limit concurrent downloads) and a pessimistic amount of memory. During the warmup, the permit grows its memory reservation as data is downloaded.」`compute_initial_memory_allocation` 取三者最小：split 文件大小、按文档数比例的配额、单 split 上限，下限 10MB。

**预热完就把没用掉的预留还回去。** `leaf_search_single_split` 里 `let index_size = ByteSize(hot_directory.num_bytes_without_doc_store()); search_permit.shrink_memory_allocation(index_size);`——注释「The warmup cannot download more than the index, so we do not need to reserve more.」，且刻意用 `num_bytes_without_doc_store` 排除 docstore 的体积。

**查询编译与提交流程被切到 CPU 池。** `doc_mapper.query_and_ast(schema, query_ast_for_build, false)` 被包进 `search_thread_pool().run_cpu_intensive_with_priority(priority, ...)`，优先级用 `Priority::Normal { priority: search_request.priority, job_cost }`；预热完若有 `WarmedHits`，再在同一个池里用 `WarmedHitsInjector` 把预热得到的 hitset 注回 AST 后重编译查询。

**打分查询走「只预热门倒排」的分支。** `WarmupInfo::postings_only()` 是给这类查询准备的；`warm_up_fieldnorms` 的第二个参数直接是 `warmup_info.field_norms`，即「要不要 fieldnorm」本身由收集器是否需要打分决定。

**存储层可以被三种缓存包裹。** `leaf_search_single_split` 先用 `CountingStorage::instrument_storage(storage)` 包一层用于统计「真正从对象存储下载了多少字节」，注释特意交代了顺序：「Cache layers (`storage_cache`, `split_cache`, hotcache, short-lived cache) live ABOVE this wrapper, so reads served from cache do not contribute to the counters」。`open_split_bundle` 里再依次套 `SearchSplitCache` 与 `storage_cache`；`configure_storage_retries` 还可以在外面套 `TimeoutAndRetryStorage`。

**请求改写发生在预热之前。** `rewrite_request` 与 `add_top_cache_node` 会往 AST 里塞缓存节点、`rewrite_aggregation` 会改写聚合；`is_metadata_count_request_with_ast` 一旦成立就直接 `PrunedBeforeWarmup` 返回 `get_leaf_resp_from_count(split.num_docs)`，连索引都不打开。

## 关键取舍

**源码事实：** `leaf.rs` 的 `open_split_bundle` 里一次 `get_slice` 取 footer、`warmup` 文档「Tantivy search does not make it possible to fetch data asynchronously」、`abort_token` 只在单段 split 上装、`term_absence_cache_key` 的「immutable, query- and time-window-independent」、`CountingStorage` 的「Cache layers … live ABOVE this wrapper」；`hot_directory.rs` 的 `write_hotcache` 文档与「the term dictionray index and the docstore index are required for quickwit to work.」；`leaf_cache.rs` 的 `CacheKey.merged_time_range` 与「We overwrite the original stats so that we get the right counter on cache hits.」；`SearcherContext` 的 `lambda_invoker` 字段与 `SearchPermitProvider` 的「pessimistic amount of memory」。

**架构推论：** 把「打开索引」压缩成一次范围请求，意味着检索的固定开销与 split 大小无关，只与 footer 与 hotcache 的大小有关——这是 quickwit 能在对象存储上做交互式查询的前提。

**架构推论：** 预热是「查询形状驱动」的，而不是「索引结构全量加载」；代价是每次查询都要重新推导一遍要读什么，收益是冷启动的 IO 量与命中数相关，而不是与索引体积相关。

**架构推论：** 「必需词缺失」这个负缓存之所以成立，靠的是 split 不可变加单段这两个前提；一个设计里任何一处被破坏（多段、可更新），这条优化就必须撤回。

**而有一处主核明显更强：预热的确定性与可解释性。** 主核 `engine/db/` 的 buffer pool 有明确的页级命中率统计与 `EXPLAIN` 可见的访问路径；Quickwit 的预热决策散在 `WarmupInfo::simplify()` 与七条 `warm_up_*` 里，运维侧只能看到聚合后的 `leaf_search_single_split_warmup_num_bytes` 直方图，看不到「这次为什么读了这些字节」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `quickwit/quickwit-search/src/leaf.rs` | `leaf_search_single_split` | 单 split 检索主流程（打开、预热、编译、收集） |
| `quickwit/quickwit-search/src/leaf.rs` | `open_split_bundle` | 一次 get_slice 取 footer 并构造 BundleStorage |
| `quickwit/quickwit-search/src/leaf.rs` | `open_index_with_caches` | 四层目录栈 + tokenizer + 表达式缓存注入 |
| `quickwit/quickwit-search/src/leaf.rs` | `warmup` | 七路并行预热与「必需词缺失」提前判空 |
| `quickwit/quickwit-search/src/leaf.rs` | `multi_index_leaf_search` | 一个 leaf 请求里多索引多 split 的调度入口 |
| `quickwit/quickwit-search/src/collector.rs` | `QuickwitCollector` | split 级收集器（top-k + 聚合 + warmup_info） |
| `quickwit/quickwit-search/src/collector.rs` | `QuickwitSegmentCollector` | 段级收集器，Fruit 即 LeafSearchResponse |
| `quickwit/quickwit-search/src/collector.rs` | `merge_fruits` | 把多份 LeafSearchResponse 归并成一份 |
| `quickwit/quickwit-search/src/leaf_cache.rs` | `LeafSearchCache` | split+请求+时间窗为键的结果缓存 |
| `quickwit/quickwit-search/src/leaf_cache.rs` | `CacheKey` | 三字段键：split_id、去时间范围的请求、时间窗交集 |
| `quickwit/quickwit-search/src/service.rs` | `SearcherContext` | 许可提供者、三种缓存、聚合限额、lambda invoker |
| `quickwit/quickwit-directories/src/hot_directory.rs` | `HotDirectory` | 用预置 hotcache 服务读请求的目录包装 |
| `quickwit/quickwit-directories/src/hot_directory.rs` | `write_hotcache` | 打包期记录首次访问区间生成 hotcache |

## 参考

- [Quickwit 源码：search/leaf.rs](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-search/src/leaf.rs)
- [Quickwit 源码：collector.rs](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-search/src/collector.rs)
- [Quickwit 的 searcher split cache 文档](https://github.com/quickwit-oss/quickwit/blob/main/docs/internals/searcher-split-cache.md)
- [tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)

## 与主核 / AI 的关系

Quickwit 的 leaf 侧与主核 `engine/db/` 的「取到数据再算」是同一个约束的两种解法：一个把 IO 前置成预热，一个把 IO 交给 buffer pool 按页按需加载。

**其一，预热 vs 按页换入。** `warmup` 一次性把本次查询要用的字节拉进内存，之后同步检索不再等待；主核的 `pager` 在读页时按需换入并 pin 住，代价是随机访问可能触发 IO 等待。

**其二，hotcache vs 预读队列。** 前者是打包期固化下来的「启动必读集」，静态且可跨机器复用；主核的预读是运行期基于访问模式的启发式，动态但只对当前实例有效。

**其三，负缓存 vs 统计信息。** Quickwit 缓存「该 split 缺该词」这一事实，键是 `(split, term)`；主核没有这种「缺失即事实」的缓存，靠 `catalog_stats` 的直方图做计划裁剪。

**其四，`SearchPermitProvider` vs buffer pool 预算。** 前者按 split 预留悲观内存并在预热后收缩；后者按页帧数固定预算，一页一帧，回收靠 LRU/clock。

**其五，`merged_time_range` vs 快照可见性。** 前者通过把「请求时间窗 ∩ split 时间窗」写进缓存键来复用结果，语义上等价于「只要交集相同，结果就相同」；主核的结果复用要靠快照相等，条件强得多。

对 agent 工程的 5 条启示：其一，**把同步库塞进异步系统时，先把 IO 前置成一次显式的预热**，比在回调里偷偷等更可控；其二，**负结论往往比正结论更值钱**，「该 split 缺该词」能直接省掉整次检索；其三，**缓存键要包含「有效语义」而不是「原始输入」**，`merged_time_range` 就是这条原则的样板；其四，**统计包裹层要放在缓存之上**，否则命中会被算成下载；其五，**给内存预留留一条收缩路径**，预热结束后立刻 `shrink`，否则并发请求会被虚高的预留卡住。
