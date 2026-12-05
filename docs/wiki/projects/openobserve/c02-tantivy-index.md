---
project: openobserve
feature: tantivy-index
title: 全文与倒排索引、Bloom 裁剪
page_type: feature
schema_version: 1
refs:
  - path: src/tantivy_utils/src/index_builder/mod.rs
    symbols: [create_tantivy_index, TantivyIndexOptions, build_tantivy_schema]
  - path: src/search/src/tantivy/mod.rs
    symbols: [tantivy_search, get_tantivy_directory]
  - path: src/search/src/index/condition.rs
    symbols: [Condition, MatchAll, INDEX_FIELD_NAME_FOR_ALL]
  - path: src/search/src/index/mod.rs
    symbols: [IndexCondition, to_tantivy_query, single_equal_term]
  - path: src/infra/src/bloom/mod.rs
    symbols: [MAGIC, BloomReader]
  - path: src/search/src/bloom_pruner.rs
    symbols: [prune, BLOOM_SUFFIX_PROBE_BYTES, try_predicate]
---
## 一句话职责

这条机制负责两件事：**为文件建辅助结构**（Tantivy 全文/倒排索引、按小时聚合的 bloom filter），以及**在扫描数据文件之前用这些结构把不可能命中的文件整批排除掉**。它不负责主数据扫描（那是 `c01` 的 `TableBuilder` 与 DataFusion），也不负责合并策略（那是 `b01`）。它要回答的问题是：**一个 SQL 谓词能不能不看数据就知道「这个文件里没有我要的行」，以及不能的时候退化成什么。**

## 机制是什么

索引侧有三套结构，各自解决不同粒度的裁剪：

**一、Tantivy 索引（文件级 → 行级）。** `create_tantivy_index(options, fts_fields, index_fields, schema, buf)` 读入一个数据文件的字节，产出一个与其同名的 `.ttv` 索引文件。`TantivyIndexOptions` 只有四个字段：`caller`（日志用）、`org_id`、`data_file_name`、`storage_tier`——**索引文件与数据文件同 account、同 tier**，源码注释：`the index file is stored in the same account and tier as the data file`。

Tantivy schema 由 `build_tantivy_schema(fts_fields, index_fields, arrow_schema)` 决定，返回 `Option<TantivyIndexSchema>`（`None` 表示没有可索引字段，调用方直接 `return Ok(0)`）。它做三件事：

1. 全文检索字段先过滤成「确实存在且是 `Utf8`/`LargeUtf8`」的集合，非空时**建一个名为 `INDEX_FIELD_NAME_FOR_ALL`（即 `_all`）的文本字段**承载所有 FTS 字段的拼接内容，用 `O2_TOKENIZER`、`IndexRecordOption::Basic`、`set_fieldnorms(false)`（关字段长度归一化，省空间）；
2. 二级索引字段（`index_fields ∩ schema 字段`）每个建一个文本字段，用 `"raw"` tokenizer（整值不分词）+ `set_fast(RAW_TOKENIZER_NAME)`（开 fast field 供聚合/排序）；
3. `_timestamp` 单独用 `add_i64_field(TIMESTAMP_COL_NAME, FAST)`——时间戳保留数值类型与 fast 属性，才能做范围查询与直方图。

**二、Bloom filter（小时级 → 文件级）。** 它不是每文件一个 `.bf`，而是**按 (date, bloom_ver) 聚合**：`bloom_pruner::prune` 先把输入文件按 `meta.bloom_ver == 0` 分成两堆（无 bloom 的直接放行），再把有 bloom 的按 `parse_file_key_columns(&f.key)` 得到的日期分组，每组一个 `.bf` 对象。文件头是 `MAGIC = b"O2BF"` 与 `VERSION = 0x01`，算法标识 `ALGO_SBBF_GXHASH = 0x01`；`BloomReader` 有 `parse(blob)` 与 `parse_suffix(suffix, total_size)` 两个入口——后者让「只读文件尾」成为可能。

**三、`IndexCondition`（谓词的规范化表达）。** 它是 `Vec<Condition>`，注释写明：`note the condition in IndexCondition is connection by AND operator`，外加一个 `fts_fields` 字段。`Condition` 枚举把 SQL 谓词归成十一种形态：`Equal` / `NotEqual` / `StrMatch(field, value, case_sensitive)` / `In(field, values, negated)` / `MatchAll(term)` / `FuzzyMatchAll(term, distance)` / `Like { field, value }` / `All()` / `Or(Vec)` / `And(Vec)` / `Not(Box)`。两处注释解释了设计：`Or`/`And` 做成**n 元**是因为 `a long OR/AND chain does not recurse one level per term`；`Like` 的注释是 ``field LIKE '%value%'` on an FTS field, answered by `_all` as a superset`——**LIKE 在索引侧被当成超集近似，真正的精确过滤留给 DataFusion**。

`IndexCondition::to_tantivy_query(trace_id, schema, default_field)` 返回 `(Box<dyn Query>, bool)`，第二个值 `has_skipped` 的含义在注释里写死了：`true means some conditions were skipped because the field does not exist in this tantivy index ... The caller must keep the DataFusion filter so that the skipped predicates are still evaluated`。**这是整套索引机制里最关键的一条契约：索引只能证明「没有」，不能证明「全有」，跳过的部分必须由 DataFusion 补上。**

**`Condition::to_tantivy_query` 把每种形态翻成 Tantivy 查询。** `Equal` → `TermQuery`；`NotEqual` → `BooleanQuery[(MustNot, term), (Must, AllQuery)]`（必须有文档、且不是这个词）；`In` 同理用 `BooleanQuery::union` 再取反；`StrMatch` → `ContainsQuery::new(value, field, case_sensitive)`；`MatchAll` 先取 `default_field`（取不到就报 `There's no FullTextSearch field for match_all() function`），空串或 `*` 直接 `AllQuery`，否则用 `o2_collect_search_tokens` 切词并对首尾 `*` 做前缀处理。

## 怎么实现的

**索引文件是 Puffin 容器，不是 Tantivy 的目录。** `create_tantivy_index` 先 `let dir = PuffinDirWriter::new()`，再 `parallel::build_index(dir.clone(), file_format, buf, index_schema, thread_num)` 并行构建，然后 `dir.set_property(PROP_ROW_GROUP_SIZE, PARQUET_MAX_ROW_GROUP_SIZE.to_string())`。这行注释很关键：`Record the parquet row group size in effect at index build time so the reader can map doc_ids back to row groups even if the constant changes`——**doc_id 到 row group 的映射依赖构建时的常量，所以常量必须被记进索引文件**，否则日后调大 `PARQUET_MAX_ROW_GROUP_SIZE` 会让老索引错位。

**索引构建是多线程分块并行，最后拼成一个文件。** `thread_num` 来自 `cfg.compact.tantivy_builder_thread_num`；`parallel::build_index` 把输入按块切成多个 chunk 各建局部索引，再合并。`convert_batch_to_docs_sync` 的注释说明了它的调用约束：`Callers run this inside spawn_blocking so the per-row CPU work stays off the async runtime`——**逐行建文档是 CPU 密集的，必须离开 async 线程**。数字列的处理是 `array.value(i).to_string()` 后 `add_text`，即数值在索引里也是文本（这样 `Equal` 能用 `Term::from_field_text` 统一处理）；`null` 统一写成空串。

**索引体积为 0 时不写文件。** `build_tantivy_schema` 返回 `None` → `return Ok(0)`；`parallel::build_index` 返回 `None`（没有文档）→ 也 `return Ok(0)`。调用方（合并流程）据此把 `index_size` 留在 `FileMeta` 里为 0，查询侧看到 0 就知道这个文件没有索引、直接回退到全扫描。

**索引文件路径由数据文件名派生。** `to_tantivy_name(&data_file_name)` 把它换成 `.ttv` 扩展名，换不出来就 `return Ok(0)`。所以「哪些文件有索引」完全由文件名决定，不需要额外的索引清单——**文件清单里 `index_size > 0` 就是索引存在的唯一凭据**。

**查询侧先加载索引、再决定并行度。** `tantivy_search(query, file_list, index_condition, idx_optimize_mode)` 的流程是：先把 `file_list` 排干成 `HashMap<String, FileKey>`，从中筛出 `meta.index_size > 0` 并能算出 `.ttv` 名字的，`scan_stats.querier_files` 记数量；`cache_files(...)` 把索引文件拉到内存/磁盘缓存并返回 `(cache_type, cache_hits, cache_misses)`；用命中率算 `cached_ratio`，再 `calc_target_partitions(cpu_num, query_thread_num, cached_ratio)` 决定 `target_partitions`。**缓存命中率会影响并行度**——这是一个不常见但很合理的设计：本地缓存全命中时 I/O 不是瓶颈，可以开更多分区；都要下载时开太多分区只会把网络打满。

**没有索引的文件不会丢，会「把过滤条件加回 DataFusion」。** 源码里有一行日志把这件事说透了：`{} of {} files have no tantivy index, the filter will be added back to datafusion for them`。这正是 `has_skipped` 契约的另一半：**索引只覆盖一部分文件时，剩下的文件走全扫描，但谓词必须原样保留**。

**`IndexCondition::to_tantivy_query` 的「跳过」是有日志的。** 每条 `Condition` 转换失败就 `log::info!` 一句 `skipping condition due to error` 并置 `has_skipped = true`；若**全部**条件都失败，返回 `Err("All AND conditions are failed to generate tantivy query")`——这时调用方就不会用索引，因为用一个空查询去过滤任何一个文件都会误删。只剩一条时直接返回那条（不包 `BooleanQuery`），多条才包 `BooleanQuery::from(vec[(Must, q), ...])`。

**`can_remove_filter` 决定「索引答案足够精确」时才敢删掉 DataFusion 的过滤。** `IndexCondition::can_remove_filter` 对全部条件取 `all`；`Condition::can_remove_filter` 逐形态判断（`Equal`/`In` 这类精确形态可以，`Like`/`MatchAll` 这类近似形态不行）。这是个**安全阀**：能删过滤说明索引给出的是精确答案集（可以省一次逐行求值），不能删就保留。

**单条件快路径是给聚合优化用的。** `single_equal_term` 与 `get_str_match_condition` 是两个「如果条件是单个形态就返回它」的查询方法，供顶层的 count/distinct/topn 走「直接从索引拿答案、不扫数据」的优化路径。`is_condition_all` 判断是否退化成 `All()`（无有效谓词）。这些方法密集出现在 `physical_optimizer/index_optimizer/` 下，说明**「用索引直接回答聚合」是一条独立的执行路径**，而不是扫描的副产品。

**bloom 裁剪的谓词折叠极保守。** `try_predicate` 的文档把「能折」与「不能折」列成了清单：能折的是 `Equal(f, v)`、`In(f, vs, false)` 且 `vs` 非空、以及**所有叶子都折到同一字段**的 `Or`（递归展开后并集去重）；不能折的是 `NotEqual` / `Not` / `Regex` / `StrMatch` / `MatchAll` / `FuzzyMatchAll` / 嵌套 `And` / 取反或空的 `In` / 叶子字段不一致的 `Or` / 非 bloom 索引字段。理由写在文档第一句：`A bloom can prove a value is definitely absent from a file, never that it's present`——**所以只能对「正向相等/属于」这类形状做裁剪**。

**bloom 只读文件尾。** `BLOOM_SUFFIX_PROBE_BYTES = 16 * 1024` 是一次探测读的字节数，注释给了容量估算：`footer ≈ 24 B per file × few fields + per-field header ≈ 7.5 KB at the high end`，覆盖「约 150 个被索引的 (file, field) 对」。`footer_shortfall(suffix, total)` 从尾部 8 字节里读出 `footer_len`，若 `footer_len + 8` 超过已读字节且不超过文件总长，就返回需要补读的字节数——**绝大多数情况下一次 16KB 的 suffix 读就够了，只有 footer 特别大时才补读**。补读不出来就「保留全部」（`keep all`），不报错。

**bloom 的组级失败一律降级为「保留」。** `GroupResult` 有 `Ok(Vec<(file_idx, pred_idx, value_idx, bool)>)` 与 `Err(String, FetchError)` 两态，`FetchError` 分 `Store`（对象存储）、`Parse`（bloom 解析）、`RowMismatch`。文档明确：`Folded into a log::warn + "keep all" in the prune loop — never surfaced to the query caller`。并发上限 `bloom_prefetch_concurrency()` 直接复用 `query_thread_num`，注释：`No hardcoded constant — large multi-day trace_id lookups need to fan out far beyond 32 buckets`。

## 关键取舍

**源码事实：** `build_tantivy_schema` 把全部 FTS 字段汇成一个 `_all` 字段（`INDEX_FIELD_NAME_FOR_ALL`），二级索引字段用 `"raw"` tokenizer + fast field，`_timestamp` 单独 `add_i64_field(..., FAST)`；`set_fieldnorms(false)` 在两处都关掉了字段长度归一化；`create_tantivy_index` 把 `PROP_ROW_GROUP_SIZE` 写进 Puffin 容器并注明理由「即使常量日后变了，读侧也能把 doc_id 映射回 row group」；`to_tantivy_name` 决定索引文件名，`index_size == 0` 表示无索引；`to_tantivy_query` 返回 `has_skipped` 且注释要求调用方保留 DataFusion 过滤；`can_remove_filter` 是对全部条件取 `all`；`try_predicate` 只折 `Equal`/正向 `In`/同字段 `Or`；`BLOOM_SUFFIX_PROBE_BYTES = 16 * 1024` 覆盖约 150 个 (file, field) 对；`prune` 的所有组级错误都降级为「保留全部」。

**架构推论：**
- **索引只能做「排除」，不能做「确认」。** 这是全文索引与 bloom 共同的第一原理：Tantivy 命中说明「可能有」、bloom 未命中说明「一定没有」。整套 `has_skipped` / `can_remove_filter` / `keep all` 的机制都是为了在这条不对称上安全运行。**任何「索引说没有就一定没有」的假设都必须配上 bloom 这类零假阴性的结构，而 Tantivy 有假阳性。**
- **`_all` 单字段是「全文检索」与「按列倒排」之间的折中。** 把所有 FTS 字段拼进一个字段，让 `match_all('error')` 能一次命中任意列，代价是**无法回答「哪个字段命中的」**，也无法对单列做字段级打分。OpenObserve 显然认为日志场景下「哪个字段」不重要（`StrMatch` 才需要精确字段），所以把折中放在了这一侧。
- **索引与数据同 tier、同 account、同文件名前缀，是「索引的生命周期跟随数据」的实现。** 删数据时索引不需要单独登记（`metrics_index_key` 那类派生 key 是例外，要在删除路径里额外处理）。代价是索引不能跨 tier 迁移，也不能「只保留索引丢掉数据」。
- **bloom 按 (date, bloom_ver) 聚合而不是每文件一个，是为减少对象存储请求数。** 一天一个 `.bf` 意味着一次查询最多读「天数」个对象，而不是「文件数」个。代价是**单个 `.bf` 里任何一个文件、字段、值出问题都要整组降级**，而且聚合文件会随时间膨胀（所以才有 `bloom_ver` 版本号来滚动重建）。
- **索引构建放进合并流程，索引裁剪放进查询前置阶段，两者不共享代码。** 构建侧只关心「怎么把字节变成索引」，查询侧只关心「怎么把谓词变成查询」，中间靠 `FileMeta.index_size` 与文件名约定耦合。这种松散耦合让两边能独立演进，代价是**「索引到底覆盖了哪些字段」这件事必须从 `build_tantivy_schema` 的过滤逻辑里读出来**，没有一份显式清单。

**而有一处主核明显更强：** 主核 `engine/db/` 的全文检索走 `db_ft.c` / `db_ft_txn.c`，索引的更新**在事务内、与数据变更同一份 WAL**：`WAL_FT_TOMB_APPEND` 记录「这条删除标记追加到了哪一页的哪个位置」，重放是幂等的、回滚能精确撤销那一条。OpenObserve 的索引是**旁路产物**：合并时顺手建、建失败只打日志、`index_size = 0` 就回退全扫描。这带来一个本质差别：**主核的索引与数据永远一致（同一个事务、同一份日志），OpenObserve 的索引允许滞后、允许缺失、允许与数据短暂不一致**——它靠「查询时保留过滤条件」来保证结果正确，靠「缺失就全扫」来保证可用。对可观测性数据这是对的取舍（日志查询能容忍慢，不能容忍错），但主核那套「索引也在事务里」的强度是 OpenObserve 主动放弃的。

## 源码落点

- `src/tantivy_utils/src/index_builder/mod.rs` —— `TantivyIndexOptions` 的四字段、`create_tantivy_index` 的 Puffin 容器与 `PROP_ROW_GROUP_SIZE` 记录、`TantivyIndexSchema` 的三字段、`build_tantivy_schema` 的 `_all` 字段与 `raw` tokenizer 与 `add_i64_field(..., FAST)`、`convert_batch_to_docs_sync` 的 `spawn_blocking` 约束、`process_string_array_sync` 等宏。
- `src/search/src/tantivy/mod.rs` —— `tantivy_search` 的索引文件筛选与 `cache_files`、`cached_ratio` 与 `calc_target_partitions`、`no tantivy index` 的回退日志、`partition_tantivy_files`、`TantivyMultiResultBuilder`、`get_tantivy_directory`。
- `src/search/src/tantivy/search.rs` —— `TantivyResult` 的形态（`handle_matched_docs` / `handle_simple_select` / `handle_simple_count` / `handle_simple_histogram` / `handle_simple_top_n` / `handle_simple_distinct`）。
- `src/search/src/tantivy/cache.rs` —— `GLOBAL_CACHE`、`CacheEntry` 的三种形态与 `entry_size` 的逐字段估算、`TantivyResultCache` 的 `readers`/`evicting`/`evicted`/`mem_size`/`max_size`、`insert` 的「超过整cache 不存」、`lookup` 的 `EvictedKeys` 重复未命中计数。
- `src/search/src/tantivy/pruner.rs` —— `SimpleSelectPruner` 的 `limit`/`ascend`/`file_groups`、`record_candidates`、`should_prune_remaining_groups`、`finalize`、`group_suffix_bounds`。
- `src/search/src/index/condition.rs` —— `Condition` 的十一个变体与各自注释、`from_physical_expr`、`to_tantivy_query` 的逐形态翻译与 `ContainsQuery`、`MatchAll` 的 `o2_collect_search_tokens` 与前缀处理、`need_all_term_fields`/`get_schema_fields`/`can_remove_filter`。
- `src/search/src/index/mod.rs` —— `IndexCondition` 的 `conditions`+`fts_fields` 与「AND 连接」注释、`to_tantivy_query` 的 `has_skipped` 契约（长注释）、`get_schema_projection`、`to_physical_expr`（跳过 `Like`）、`can_remove_filter`、`get_str_match_condition`、`is_condition_all`、`single_equal_term`。
- `src/infra/src/bloom/mod.rs` —— `MAGIC = b"O2BF"`、`VERSION = 0x01`、`ALGO_SBBF_GXHASH = 0x01`、`BloomReader`/`BloomBuilder` 的导出。
- `src/search/src/bloom_pruner.rs` —— `Predicate` 的 OR 语义注释、`BLOOM_SUFFIX_PROBE_BYTES` 与容量估算、`GroupResult`/`FetchError`、`bloom_prefetch_concurrency`、`prune` 的三步（分堆/按 (date, bloom_ver) 分组/并行探测）、`footer_shortfall`、`collect_decidable`、`try_predicate` 的能折/不能折清单。

未建页但相关：`src/infra/src/bloom/sbbf.rs`（`BLOCK_BYTES = 32`、`num_blocks_for`）、`src/compaction/src/bloom/builder.rs`、`src/search/src/datafusion/physical_optimizer/index_optimizer/`。

## 参考

- [Tantivy 搜索引擎库文档](https://docs.rs/tantivy/)
- [Apache Parquet Bloom Filter 规范](https://github.com/apache/parquet-format/blob/master/BloomFilter.md)
- [Parquet bloom filter 与 NDV 选取实践](https://www.influxdata.com/blog/using-parquets-bloom-filters/)
- [Apache Puffin 文件格式规范](https://iceberg.apache.org/puffin-spec/)

## 与主核 / AI 的关系

主核 `engine/db/` 的全文索引在事务与 WAL 之内；OpenObserve 的索引是旁路产物、允许缺失。对照两者给 agent 五条工程启示：

1. **「只能排除、不能确认」的结构必须把这条不对称写进 API。** `to_tantivy_query` 返回 `has_skipped`、`can_remove_filter` 是独立查询方法，这两处是同一个思想的两种表达：**让调用方无法「忘记」索引可能是近似的**。agent 写任何缓存/索引/摘要结构时，先问「它给出的是精确答案还是候选集」，并把这个区分做成返回类型的一部分。
2. **降级必须是默认行为，不是异常分支。** bloom 组级失败 `keep all`、无索引文件走全扫、`index_size == 0` 回退——三处都是「退化但正确」。主核的 `db_ft` 若将来支持部分索引，同样需要「没有索引的页走全扫」这条路径，而不是「没索引就报错」。
3. **把构建期的常量写进产物。** `PROP_ROW_GROUP_SIZE` 让「日后调大 row group」不会让老索引错位。主核若在 `catalog` 里存任何依赖编译期常量的偏移或长度，必须在记录里带上构建时的常量值。
4. **索引与数据的命名约定就是索引的清单。** `to_tantivy_name(数据文件) → 索引文件`，`index_size > 0` 就是存在凭据。这比维护一张「索引表」简单得多，但要求改名逻辑只有一处。agent 做派生文件（缩略图、索引、向量）时，优先用「由主文件名派生」而不是「另建登记表」。
5. **CPU 密集的逐行处理必须离开 async 线程。** `convert_batch_to_docs_sync` 的 `spawn_blocking` 注释是这条的落点。主核是同步 C，天然没有这个问题，但主核若接入任何回调式扩展点（如自定义函数），同样不能假定它在「快速返回」的上下文里被调用。
