---
project: lancedb
feature: index-optimize-remap
title: 索引优化与段重映射：增量索引、延迟重映射与 SQ 分区预检
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/optimize.rs
    symbols: [OptimizeAction, OptimizeStats, OptimizeOptions, execute_optimize, optimize_indices, compact_files_impl, validate_sq_index_remapping, oversized_sq_partition, sq_vector_dimension, segment_touches_fragments, PrecomputedCompactionPlanner, MAX_ARROW_FIXED_SIZE_LIST_CHILD_INDEX, CompactionOverrides, test_optimize_index, test_optimize_index_with_num_threads, test_optimize_vector_index_after_delete_with_stable_row_ids, test_refined_rq_query_after_deferred_compaction, test_detect_oversized_sq_partition, test_segment_touches_fragments_includes_unknown_coverage, test_sq_vector_dimension_includes_multivectors, test_compact_legacy_vector_index_with_unknown_fragment_coverage]
  - path: rust/lancedb/src/table.rs
    symbols: [optimize, compact, optimize_full, optimize_full_with_overrides, NativeTable]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [optimize, compact, test_optimize_rejects_custom_remap_options]
  - path: python/src/table.rs
    symbols: [parse_compaction_options, optimize]
  - path: python/python/lancedb/table.py
    symbols: [optimize, compaction_options]
---

# 索引优化与段重映射：增量索引、延迟重映射与 SQ 分区预检

## 先讲个场景

表里已经有一份向量索引和一份标量索引，之后业务持续追加、删除、更新。写操作每次都会提交新版本、新增文件，但索引不会跟着每次写入同步变化：任务清单里常看到 `num_indexed_rows` 是旧值、`num_unindexed_rows` 一路涨，搜索仍然能返回结果，只是越来越慢。运维想批处理一下：把没进索引的行补进去，把删掉的行从索引里清掉；同时表又做过文件压缩，分片编号和行地址都变了，索引不能继续指向旧地址。于是问题变成三件互不相同的事——补/重建索引内容、在文件重写后重映射索引引用、删除不再被引用的旧段——它们分别在哪个入口发生、各自由谁负责、谁容易被误以为是同一回事。本页按源码把这三件事拆开：先看 `OptimizeAction` 的四个变体，再看 `optimize_indices` 把工作交给 Lance 的交接处、压缩路径上的 SQ 预检分叉、以及延迟重映射留下的 `frag_reuse` 线索。Lance 内核（`dataset.optimize_indices`、`plan_compaction`、`compact_files_with_planner`）是 git 依赖，不在本仓内，本文只写到调用与返回值这一层。

<figure class="wiki-viz" data-viz="lancedb-index-opt-step-machine" data-kind="step-machine" data-title="从一次 optimize 调用到四种动作的分派"></figure>

## 一句话职责

`OptimizeAction` 把一个表的维护动作分成四类：`Compact` 合并小文件并让索引跟上新分片、`Prune` 清理旧版本、`Index` 只做索引优化（把未索引数据补进现有索引，不重新训练）、`All` 依次串起前面几步。Lancedb 这层负责选动作、做可写性检查、在压缩前预检 SQ 索引能否重映射、把工作交给 Lance 内核、成功后再把新数据集句柄写回本地包装；索引内部如何选段、如何编解码、如何提交描述表，由 Lance 决定。

## 机制是什么

### 三个动作不是同义词：`Compact`、`Index`、`Prune`

源码注释把优化与 PostgreSQL 的 `VACUUM` 类比，但三个动作的落点完全不同。`Compact` 合并小文件：文档明确说 Lancedb 使用只读文件系统，每次 `add`、`delete`、`update`、`merge insert` 等写操作都会产生新文件，小文件多了既伤读也伤写。`Prune` 清理旧版本：每次变更只增不改，被删数据仍在旧版本里，这正是时间旅行的前提，但也会占满磁盘；清理后旧版本不能再用 `checkout` 打开。`Index` 的方向相反——它不碰数据文件，只把未索引数据补进既有索引，避免每次追加后都从头训练。

<figure class="wiki-viz" data-viz="lancedb-index-opt-state-diff" data-kind="state-diff" data-title="优化前后：数据版本、段与策略开关各自怎么变"></figure>

### `OptimizeAction::Index` 是增量补齐，不是重训

`OptimizeAction::Index` 的注释把边界写得很清楚：新增数据不会被自动加进索引，但搜索会并行扫描已索引与未索引的数据，未索引部分大了就慢；`Index` 把未索引数据加入现有索引而不重跑完整建索引，速度快于重新训练，但通常不会调整索引依赖的底层模型。以 IVF 为例，它会聚类、把未索引数据分到已有簇，但不会移动簇中心或新建簇。大量新数据之后仍可能需要偶尔重建，否则制图精度会下降。`with_num_threads` 只约束索引优化计算阶段的并行度，取值为零会报错，且不限制独立阶段或 I/O 的并发；文档还注明该动作只在嵌入式表上运行。

### `All` 的顺序与短路径

`execute_optimize` 对 `OptimizeAction::All` 的处理是：先 `compact_files_impl` 用默认压缩选项（`remap_options: None`），再 `cleanup_old_versions` 以 `Duration::try_days(7)` 为保留期、`delete_unverified` 与 `error_if_tagged_old_versions` 都传 `None`，最后 `optimize_indices` 用默认 `OptimizeOptions`。也就是说一个 `.optimize(OptimizeAction::All)` 同时完成了压缩、清理与索引补齐，但 `OptimizeStats` 只记录 `compaction` 与 `prune` 两个字段，索引优化没有统计回填。如果业务只要索引补齐，用 `OptimizeAction::Index(OptimizeOptions::default())`，返回的两个统计字段都是 `None`，测试 `test_optimize_index` 对此有断言。

### 本地入口的两步：可写检查与句柄回写

`optimize_indices` 先 `table.dataset.ensure_mutable()?`，再取 `(*table.dataset.get().await?).clone()`，调用 `dataset.optimize_indices(options).await?`，成功后 `table.dataset.update(dataset)`，返回 `Ok(())`。压缩路径 `compact_files_impl` 也是同一骨架：可写检查、克隆、预检、调用 `compact_files_with_planner`、回写句柄、返回 `CompactionMetrics`。这里的 `update` 是否让当前句柄可见，取决于句柄是否被钉住版本、是否在别的分支，这与建索引成功后的处理一致：存储里可能已经写入，而时间旅行句柄仍停在旧视图。

### 压缩路径上的预检：只有 SQ 家族会被拦

`compact_files_impl` 在调用 Lance 之前先跑 `validate_sq_index_remapping`。这个函数先 `plan_compaction(dataset, options).await?` 拿到计划，然后有三个条件直接放行：`options.defer_index_remap` 为真、调用方传了自定义 `remap_options`、或数据集 manifest 启用了 stable row ids（`dataset.manifest().uses_stable_row_ids()`）。`plan.tasks` 为空也放行。否则收集计划涉及的受影响分片 ID（`affected_fragments`），遍历 `dataset.load_indices()` 中的每个段：段必须覆盖这些分片才继续，`segment_touches_fragments` 在 `fragment_bitmap` 为 `None`（旧式索引不记录覆盖）时视为命中，测试 `test_segment_touches_fragments_includes_unknown_coverage` 固定了这一行为。段取第一个字段 ID，查 schema 得数据类型，用 `sq_vector_dimension` 提取维度——同时识别 `FixedSizeList` 和多向量 `List<FixedSizeList>`，测试 `test_sq_vector_dimension_includes_multivectors` 对此有断言。维度为负视为非法输入报错；随后 `open_vector_index` 打开向量索引，打不开就记一条 debug 日志跳过（注释说明默认重映射器也会丢弃打不开的索引）；打开后若不是 `IndexType::IvfSq` 或 `IndexType::IvfHnswSq` 就跳过。真正检查发生在 `oversized_sq_partition`：遍历该索引所有分区的大小，只要某个 `partition_size * dimension` 溢出或超过 `MAX_ARROW_FIXED_SIZE_LIST_CHILD_INDEX = u32::MAX as u64`，就返回 `Error::InvalidInput`，消息提示用默认 IVF 分区或增加分区数让每簇不超过 `u32::MAX / dimension` 条向量后再压缩。

### 预检与普通重映射不是一回事

需要强调：预检只针对 SQ 两类索引，普通 IVF、R 树等不会被这段逻辑拒绝；且只有压缩路径会跑它。`OptimizeAction::Index` 走的是另一个方法 `dataset.optimize_indices`，不经过 `validate_sq_index_remapping`。所以不存在“某一类索引一律不能重映射”的硬禁令，本仓源码里明确写出的拒绝只有 SQ 分区过大这一条。`MAX_ARROW_FIXED_SIZE_LIST_CHILD_INDEX` 的注释与测试 `test_detect_oversized_sq_partition` 指向 Arrow 定长列表 take 内核的子数组长度上限：重映射某个簇要用到它，子数组超长就无法执行，因此与其在 Lance 深处失败，不如在开始压缩前用 `InvalidInput` 拦住。

### 延迟重映射：不删旧段，而是新增一层索引

`CompactionOptions` 来自 Lance，本仓 `optimize.rs` 重新导出 `CompactionMode`、`CompactionOptions`、`IndexRemapMode`，Python 侧的 `parse_compaction_options` 把 `defer_index_remap` 与 `index_remap_mode`（用 `IndexRemapMode::try_from` 解析字符串）写进选项。当 `defer_index_remap` 为真时，本仓预检直接放行，压缩不再当场改写旧索引的引用，测试 `test_refined_rq_query_after_deferred_compaction` 展示了结果：压缩前两个分片、一个名为 `rq` 的 IVF-RQ 索引，删除一部分行后执行 `defer_index_remap: true` 的压缩，`fragments_removed` 为 2、分片数变成 1，而 `load_indices_by_name("rq")` 返回的 UUID 与压缩前完全相同，同时 `load_indices()` 里多出一条 `FRAG_REUSE_INDEX_NAME` 索引。也就是说旧向量索引文件还在、ID 没变，由新出现的分片复用索引承担“旧地址到新地址”的翻译。查询方面，测试断言 `fast_search().refine_factor(4)` 的解释计划里仍出现 `ANNIvf`，优化前后返回的 `id` 与 `_distance` 完全一致，且召回率不低于对精确扫描的一半。重映射具体怎样改写段内偏移、复用索引怎样查找，由 Lance 实现，本仓只验证了这些可观测结果。

### `frag_reuse` 出现的时机与归属

注意测试里的 `FRAG_REUSE_INDEX_NAME` 是 Lance 的常量，由 `plan_compaction` 与 `compact_files_with_planner` 决定是否写入描述表，Lancedb 不自己构造它。默认 `defer_index_remap: false` 时，重映射在压缩过程中完成，是否会保留旧段、是否物化删除由 Lance 根据 `materialize_deletions` 等选项处理；本仓对此没有额外判断，只是把选项原样传下去。`test_compact_with_deferred_index_remap` 注释也承认它只验证不报错，并不断言重映射真的被延迟——真正断言延迟效果的是前面那个 RQ 测试。

### 远端：只支持压缩，定制重映射被拒

`RemoteTable::optimize` 先 `check_mutable`，然后只接受 `OptimizeAction::Compact`；`All`、`Prune`、`Index` 直接返回 `Error::NotSupported`，消息说明远端还不支持版本清理与索引优化。即便传了 `Compact`，只要 `remap_options.is_some()` 也返回 `NotSupported`，要求省略以使用服务端托管的安全路径；测试 `test_optimize_rejects_custom_remap_options` 覆盖了这条拒绝。之后通过 `CompactionOverrides::try_from` 只接受 `target_rows_per_fragment`、`max_source_rows`、`io_buffer_size`、`batch_size` 四个可调字段，其它非默认选项报错；然后把 `target_rows_per_fragment` 等于 Lance 默认值的视为未指定（旧类型没有 presence 位），交给 `self.compact(overrides)` 以 SQL `OPTIMIZE ... REWRITE DATA` 形式提交。同步 `compact` 等待的是 SQL 语句执行完成，即作业被服务端受理，返回的 `CompactionMetrics` 是全零占位；若要等压缩真正完成并拿真实计数，用 `compact_async` 返回的 `Job<CompactionResult>`。

### Python/绑定的入口只走一条路

Python 的 `Table.optimize` 参数是 `cleanup_older_than`、`delete_unverified`、`retrain`（已弃用、不再使用）与 `compaction_options`，没有单独的索引优化开关。绑定的 `optimize` 对原生表调用 `inner.optimize_full`，对远端表在换算 `CompactionOverrides` 后调用 `optimize_full_with_overrides`。`optimize_full_with_overrides` 在本地表直接转 `optimize_full`，在远端表和 `optimize_full` 一样只做压缩并返回 `prune: Some(RemovalStats::default())`。想单独触发索引补齐或自定义 `OptimizeOptions`，需要走 Rust 的 `OptimizeAction::Index`；压缩的 `defer_index_remap` 等更细选项则通过 `compaction_options` 字典进入 `parse_compaction_options`，其中 `num_threads`、`target_rows_per_fragment` 等会被检查必须为正整数且不能是布尔值。

## 数据结构长什么样

### `OptimizeAction`：四个变体的字段

`OptimizeAction` 是枚举，带 `#[default] All`。`Compact { options: CompactionOptions, remap_options: Option<Arc<dyn IndexRemapperOptions>> }` 携带 Lance 的压缩选项与可选的自定义重映射器。`Prune { older_than: Option<Duration>, delete_unverified: Option<bool>, error_if_tagged_old_versions: Option<bool> }` 三个选项都可省略，省略时沿用七天。`Index(OptimizeOptions)` 直接持有 Lance 的 `OptimizeOptions`，本仓重新导出但不定义其字段，文档提到的只有 `.with_num_threads`。`All` 不携带任何参数。

### `OptimizeStats` 与 `CompactionOverrides`

`OptimizeStats` 只有两个 `Option` 字段：`compaction: Option<CompactionMetrics>` 与 `prune: Option<RemovalStats>`，类型都来自 Lance；`Compact` 与 `Index` 各自只填一个，`All` 填前两个，`Index` 两项都是 `None`。`CompactionOverrides` 是 Lancedb 自己定义的可调子集，四个 `Option` 字段：`target_rows_per_fragment`、`max_source_rows`、`io_buffer_size`、`batch_size`，其中 `io_buffer_size` 为零表示关闭按字节的 I/O 背压。`into_options` 用 `CompactionOptions::default()` 打底再覆盖四个字段；`TryFrom<CompactionOptions>` 先清掉四个字段与默认值比较，只要还有其它非默认字段就返回 `NotSupported`，用于远端提交前的过滤。

### `PrecomputedCompactionPlanner`：把计划先算一次再交给内核

预检需要先 `plan_compaction` 拿到计划才能知道哪些分片会被重写，但正式压缩又要再规划一遍会浪费且可能与预检不一致。`PrecomputedCompactionPlanner` 用 `Mutex<Option<CompactionPlan>>` 保存已经算好的计划，`plan` 方法用 `.take()` 取走一次，取不到返回内部错误“预计算压缩计划已被消费”，并有 `debug_assert_eq!(dataset.manifest().version, plan.read_version())` 保护版本一致。之后 `compact_files_with_planner(&mut dataset, remap_options, &planner)` 通过这个 planner 取计划，从而保证预检看到的分片集合就是实际压缩的分片集合。

### 索引段与分片覆盖：预检读到的形状

预检从 `dataset.load_indices()` 拿到的段对象有 `uuid`、`name`、`fields`（字段 ID 列表，预检只取第一个）、`fragment_bitmap: Option<Bitmap>`。`Some` 表示段记录了覆盖哪些分片，`None` 是旧式索引。受影响分片是 `plan.tasks` 中每个任务 `fragments` 的 `id` 组成 `HashSet<u64>`，与 `fragment_bitmap` 迭代出的 `u32` 转成 `u64` 后求交。另外 `sq_vector_dimension` 对 `DataType::FixedSizeList(_, dim)` 返回 `Some(dim)`，对 `DataType::List(field)` 在内部字段也是 `FixedSizeList` 时返回 `Some(dim)`，其它类型返回 `None`。

### 这些结构里没有的东西

上面几个类型都是请求与选项，不承载数据。调用方得到的 `OptimizeStats` 只有两个可选统计，没有逐索引的段列表；`CompactionMetrics` 与 `RemovalStats` 的具体字段由 Lance 定义，本仓代码只读取 `fragments_removed`、`files_removed` 等少数几个用于测试断言。`PrecomputedCompactionPlanner` 只保存一份 `CompactionPlan`，用 `Mutex` 保护一次性取用，不是缓存，也不能复用第二次，第二次调用 `plan` 会因 `Option` 已被 `.take()` 取空而返回内部错误。索引段对象是 `dataset.load_indices()` 返回的只读视图，预检只读取 `uuid`、`name`、`fields` 和 `fragment_bitmap`，不会修改或写回。远端返回的 `CompactionResult` 是另一套结构，字段是行数、百分比与可选的增减计数，和本地的 `CompactionMetrics` 不通用，也不能互相赋值。`OptimizeOptions` 在本仓只是从 Lance 转手，除文档提到的 `.with_num_threads` 外不定义字段；`IndexRemapMode` 同样来自 Lance，只在 Python 解析时把字符串转成它能接受的值。
<figure class="wiki-viz" data-viz="lancedb-index-opt-sq-reject" data-kind="flow-chart" data-title="validate_sq_index_remapping 的放行与拒绝分叉"></figure>

## 怎么实现的

### 入口分派：从 `Table::optimize` 到 `execute_optimize`

公开入口 `Table::optimize` 一行 `self.inner.optimize(action).await`。`NativeTable::optimize` 转调 `optimize::execute_optimize(self, action)`；`RemoteTable::optimize` 则自己处理远端分支。`execute_optimize` 先构造两个字段都为 `None` 的 `OptimizeStats`，再 `match action`：`All` 依次调用压缩、清理、索引优化三步并把前两步结果填进统计；`Compact` 只调 `compact_files_impl`；`Prune` 只调 `cleanup_old_versions`，`older_than` 缺省用七天；`Index` 只调 `optimize_indices`。`All` 的注释特意说明直接调辅助函数是为了避开异步递归问题。

### `optimize_indices`：本仓只做三件事

`optimize_indices` 的职责可逐行数清：记录 info 日志、`ensure_mutable`、克隆当前 dataset、`dataset.optimize_indices(options).await?`、回写句柄。它不遍历索引列表，不挑选“过大段”，不决定 `num_threads` 如何落到线程池，也不生成任何新索引文件——这些全在 Lance 的 `Dataset::optimize_indices` 里。`test_optimize_index` 展示了可观测结果：一张只有整数列的表建 BTree 索引时已有 100 行，追加到 200 行后统计是 100 已索引、100 未索引；调用 `OptimizeAction::Index(Default::default())` 后，统计变成 200 已索引、0 未索引，行数仍是 200，并且 `optimize` 返回的 `compaction` 与 `prune` 都为 `None`。`test_optimize_index_with_num_threads` 追加验证了 `with_num_threads(0)` 会报错且统计不变（仍是 100/100），改成 1 之后才补齐到 200/0。

### 删除后的索引与 stable row ids

`test_optimize_vector_index_after_delete_with_stable_row_ids` 是回归测试：表启用 `OPT_NEW_TABLE_ENABLE_STABLE_ROW_IDS` 存储选项，建 400 行 32 维数据、一个 4 分区的 IVF-RQ 索引，然后 `delete("id % 3 = 0")`，再跑 `OptimizeAction::Index`，断言行数 266。注释说明修复的是 #3330：以前删除后稳定行 ID 与行地址错位，在合并小 IVF 分区时发生。这条测试落在本仓优化模块里，说明“删掉的行仍可能留在索引里，索引优化需要处理删除”并不是空话；但具体如何对齐 ID，仍由 Lance 实现。

### 压缩预检的逐层过滤

逐段看循环顺序：先 `segment_touches_fragments`，不相交跳过；再取 `segment.fields.first()`，没有字段跳过；`dataset.schema().field_by_id(*field_id)` 找不到跳过；`sq_vector_dimension` 返回 `None` 跳过（非向量列）；维度转 `u64` 失败报错；`open_vector_index` 失败跳过并记 debug；`vector_index.index_type()` 不是 `IvfSq` 或 `IvfHnswSq` 跳过；最后 `(0..vector_index.total_partitions())` 逐个取 `partition_size` 做乘法检查。这意味着被拦下的条件很窄：稳定行 ID 未启用、未延迟、未传自定义重映射器、压缩计划非空、某段确实覆盖受影响分片、索引是 SQ 两种之一、且打开了索引写成功、且某个簇的 `size * dimension` 超过 `u32::MAX`。测试 `test_compact_legacy_vector_index_with_unknown_fragment_coverage` 展示旧式、无 `fragment_bitmap` 的 IVFPQ 索引同样被覆盖，可见预检不止于新式索引。

### 先把计划算好：`PrecomputedCompactionPlanner` 的意义

`validate_sq_index_remapping` 内部调用 `plan_compaction(dataset, options).await?` 并把 `plan` 返回；`compact_files_impl` 拿到这个计划后构造 `PrecomputedCompactionPlanner::new(plan)`，再传给 `compact_files_with_planner`。planner 的 `plan` 方法取走 `Mutex<Option<CompactionPlan>>` 中的计划并 `debug_assert_eq!(dataset.manifest().version, plan.read_version())`，等于把预检的输入和真正执行的计划钉在同一份上。如果取不到，说明被调用了两次，返回内部错误。这是一处值得注意的接口约束：该 planner 是一次性的。

### 压缩返回与统计

`compact_files_impl` 返回 `CompactionMetrics`，`execute_optimize` 把它放进 `OptimizeStats.compaction: Some(...)`。测试 `test_optimize_all_with_hnsw_index` 用 IVF-HNSW-SQ 索引加三次追加后跑 `All`，断言 `stats.compaction.unwrap().fragments_removed > 0`，索引列表里仍有那一个 `IvfHnswSq` 索引，统计为 512 行全部已索引，行数也是 512。`test_optimize_all` 则用普通整数表验证 `All` 后数据完整、两个统计都有值。注意同步本地 `optimize` 只返回 `CompactionMetrics` 与 `RemovalStats`，没有逐段 UUID 列表；想确认重映射结果要看索引列表、统计或解释计划。

### 远端提交那一层

`RemoteTable::optimize` 先 `self.check_mutable().await?`，`let OptimizeAction::Compact { options, remap_options } = &action else { return Err(NotSupported) }`；`remap_options.is_some()` 再拒一次。然后 `CompactionOverrides::try_from(options.clone())?`；如果 `target_rows_per_fragment` 等于 `CompactionOptions::default()` 中的值，就把它设成 `None`，理由是旧 Lance 选项类型分不清“省略”与“填了默认值”，远端把默认值当未指定；要显式覆盖表级策略为默认值，用 `Table::compact` 配 `CompactionOverrides`。最后 `self.compact(overrides).await`。`compact` 检查可写、用 `optimize::statement` 生成 SQL、要求 `sql_client` 存在，用 `submit_as_job` 提交并 `.wait()`，成功返回 `compaction: Some(CompactionMetrics::default())` 与 `prune: None`。`compact_async` 换用 `JobReceipt::Compact.accept` 返回带真实结果的作业句柄，两者都不支持自定义重映射器。

### 统计为什么是占位的：可推断的边界

远端 `compact` 的注释解释 `OptimizeStats` 携带的 Lance 指标类型不满足 `Job<T>` 所需的序列化约束，因此作业只发出完成信号，真实统计是事后构造的占位零值。`compact_async` 的 `CompactionResult` 则定义了 `rows_succeeded`、`rows_failed`、`completion_percentage`、可选的 `files_added/removed`、`fragments_added/removed`、`more_work`、`partial_commit`，并说明旧 worker 可能省略文件/分片计数，用 `None` 表示未知。也就是说远端同步入口的成功不等于压缩完成，只能说明作业被受理。

### 延迟重映射与查询路径的交界

`test_optimize_all_with_hnsw_index` 里压缩后 `indices.len()` 仍为 1，前提是没有延迟默认压缩；而 `test_refined_rq_query_after_deferred_compaction` 在延迟模式下 `indices` 至少多出 `FRAG_REUSE_INDEX_NAME` 那一条。两条路径对比可看出：默认压缩把索引重写并替换，延迟压缩保留原索引 UUID 并追加复用索引。查询时是否走新的复用索引、`ANNIvf` 之前怎样翻译分片 ID，由 Lance 的扫描器结合描述表决定，本仓查询模块不直接参与。测试还专门加了谓词 `only_if("id % 3 != 0")` 并断言结果里所有 ID 既不满足 `%7==0` 也不满足 `%3==0`，说明压缩后过滤仍然生效。

### 与建索引、版本包装的交接

`create_index` 成功后会 `refresh_maintained_indexes` 再更新句柄；`optimize_indices` 没有这一步，只做 `dataset.update(dataset)`。这意味着索引优化产生的新索引段是否被已打开的 writer 感知，取决于 Lance 内核写入描述表后句柄如何刷新，本仓没有额外保证。另外 `optimize_indices` 与 `compact_files_impl` 的回写发生在各自 Lance 调用成功之后；若 Lance 调用失败，句柄不会被替换，但存储是否已有部分写入由 Lance 的提交语义决定。

## 一次操作里数据怎么变

先看纯 `OptimizeAction::Index`：优化前统计是 100 行已索引、100 行未索引；调用后，已索引与未索引合并为 200 已索引、0 未索引，行数仍是 200，`OptimizeStats.compaction` 与 `prune` 都是 `None`。这对应 `test_optimize_index` 的断言。如果传 `.with_num_threads(0)`，调用报错，统计保持 100/100，对应 `test_optimize_index_with_num_threads` 的前半段；改成 1 后才变成 200/0。删除场景下，删掉的行已不在可见数据里，但索引段里可能还有它们的条目，索引优化把已删行从索引中清理并处理稳定行 ID 的地址对齐，对应测试里行数从 400 变 266 后再优化仍为 266。

再看默认的 `OptimizeAction::Compact`：两个小分片被合并成一个，参与合并的段会被重写为指向新分片的新段或随删除被替换，Lance 决定新增了什么段、删除了哪些旧段，`CompactionMetrics` 里有 `files_added`、`files_removed`、`fragments_added`、`fragments_removed`。有了 `defer_index_remap: true` 之后，压缩不再当场替换原索引，`rq` 索引的 UUID 前后相同，描述表里新增 `FRAG_REUSE_INDEX_NAME` 索引；查询计划里仍出现 `ANNIvf`，优化前后前 8 个结果的 ID 与距离一致。`OptimizeAction::All` 则把三步串起来：先压缩（可能带入上面的 SQ 预检与重映射），再清理七天前未引用的版本，最后索引优化补齐剩余未索引行。要注意清理那一步只删除不再被任何存活版本引用的旧版本与文件，被压缩替换下来的旧分片若仍被某个旧版本引用，就不会在这一步被删掉，除非保留期已经过去。整个过程里数据行本身不被移动；写入新行、更新索引与删除文件是三个阶段，各自提交各自的版本，失败时前面的阶段不会自动回滚。

本地 `optimize_indices` 不主动调用 `refresh_maintained_indexes`，且句柄回写沿用与建索引相同的包装逻辑：`dataset.update(dataset)` 只在当前句柄不是钉住版本、不指向别的分支、且更新版本不旧于当前时才会采用新句柄。因此一个时间旅行句柄在优化成功后仍可能看到旧视图，这是设计使然，调用方若想观察最新统计应重新取得最新句柄或打开新表。对已经打开的 writer 而言，它是否立刻承认新索引段同样取决于 Lance 描述表刷新，本仓没有额外保证。

<figure class="wiki-viz" data-viz="lancedb-index-opt-flow" data-kind="flow-chart" data-title="一次 Compact 调用的数据流与四段动作示意"></figure>


## 关键取舍

**增量优化与重建索引的精度。** `Index` 快于重新训练，但不调整 IVF 簇中心等底层模型，长期累积后召回率会下降。源码文档建议增删改多的时候勤做优化，也可以在大量新增数据之后重建；这是一个用速度换精度、由用户手工权衡的选择。

**默认重映射与延迟重映射。** 默认路径在压缩时直接重写索引，描述表较干净；延迟路径保留旧索引 UUID 与文件并新增 `frag_reuse` 索引，压缩更快或避免某些索引重映射代价，代价是描述表多一条辅助索引。预检只为默认路径服务，延迟路径直接跳过 SQ 检查；既然重映射不在当时发生，就是交给后续查询或优化时的 `frag_reuse` 路径处理。

**presence 位与默认值。** 远端压缩用 `CompactionOverrides` 的四个 `Option` 字段区分“未指定”与“指定”，但本地 `CompactionOptions` 里 `target_rows_per_fragment` 有默认值，转换时只能把等于默认值的当成未指定；想在远端把表级策略调回 Lance 默认值，要改用 `Table::compact`，这是一个从绑定到服务端的细节取舍。

**同步返回与真实完成。** 远端 `optimize(Compact)` 的成功只代表 SQL 被受理，统计是零值；需要真实计数用 `compact_async`。本地路径则等待 Lance 返回后才更新句柄。

## 边界与常见误解

- **“优化索引会重建过大的段、回收无用段。”** 本仓源码只把 `OptimizeAction::Index` 的选项交给 Lance，未索引数据补进现有索引；重建语法面上是 `create_index` 加替换；旧版本清理属于 `Prune` 与 `cleanup_old_versions`，与 `Index` 是两个变体，`All` 才会一次串起来。源声明里“按阈值挑段”的细节在 Lance 内核中，本仓无法核实。
- **“某类索引不能重映射，优化会拒绝。”** 本仓唯一的拒绝点是 `validate_sq_index_remapping` 对 SQ 家族超大分区的 `InvalidInput`，且只在压缩路径、且未延迟、未定制重映射器、未启用稳定行 ID 时触发。没有“索引类型不支持重映射就一律拒绝”的判断。
- **“`optimize` 默认只补索引。”** `OptimizeAction` 的默认变体是 `All`，包含压缩与清理；只要索引优化应显式传 `OptimizeAction::Index(...)`。Python 的 `Table.optimize` 走 `optimize_full`，本地依次压缩、清理并做默认索引优化，没有单独的索引参数。
- **“`delete` 之后立刻查不到，索引里就没事了。”** 搜索会结合删除掩码过滤，但索引段里可能有已删条目，`test_optimize_vector_index_after_delete_with_stable_row_ids` 正是为删除后再优化索引的地址错位而加。
- **“远端也可以做索引优化。”** `RemoteTable::optimize` 对 `All`、`Prune`、`Index` 返回 `NotSupported`，只接受 `Compact`，且不接受自定义 `remap_options`；这类能力要看服务端版本与是否另行提供接口。

## 源码落点

- [优化动作、分派与 SQ 预检](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/optimize.rs)：`OptimizeAction`、`OptimizeStats`、`OptimizeOptions`、`execute_optimize`、`optimize_indices`、`compact_files_impl`、`validate_sq_index_remapping`、`oversized_sq_partition`、`sq_vector_dimension`、`segment_touches_fragments`、`PrecomputedCompactionPlanner`、`MAX_ARROW_FIXED_SIZE_LIST_CHILD_INDEX`、`CompactionOverrides`。
- [本地表入口与全部动作](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table.rs)：`optimize`、`compact`、`optimize_full`、`optimize_full_with_overrides`、`NativeTable::optimize`。
- [远端压缩请求与拒绝](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/remote/table.rs)：`optimize`、`compact`、`test_optimize_rejects_custom_remap_options`。
- [Python 选项解析](https://github.com/lancedb/lancedb/blob/main/python/src/table.rs)：`parse_compaction_options`（含 `defer_index_remap`、`index_remap_mode`、`num_threads`）、`optimize`。
- 测试：`test_optimize_index`、`test_optimize_index_with_num_threads`、`test_optimize_vector_index_after_delete_with_stable_row_ids`、`test_optimize_all`、`test_optimize_all_with_hnsw_index`、`test_refined_rq_query_after_deferred_compaction`、`test_compact_with_deferred_index_remap`、`test_detect_oversized_sq_partition`、`test_segment_touches_fragments_includes_unknown_coverage`、`test_sq_vector_dimension_includes_multivectors`、`test_compact_legacy_vector_index_with_unknown_fragment_coverage`。

## 参考

- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)：读取的 Rust 优化实现、预检测试与绑定入口。
- [建索引流水：字段解析、命名守卫与一次重建的边界](f47-create-index-pipeline-replacement.md)：`create_index` 与 `replace` 的语义，与索引重建的区别。
- [LanceDB 文档](https://lancedb.github.io/lancedb/)：`optimize`、`compact` 与 `OptimizeAction::Index` 的公开用法与取舍说明。
- [索引构建进度与等待](f48-index-progress-and-waiter.md)：构建任务的等待与轮询。
- [标量索引家族](f45-scalar-index-family.md)：`BTree`、`IvfRq` 等索引类型的参数从哪来。

## 与主核 / AI 的关系

AI 应用的向量表往往持续写入新文档、删除过期内容。理解写入不改索引、搜索并行扫未索引部分、以及 `OptimizeAction::Index` 只是把新数据归到已有簇，能帮助安排维护任务：写入频繁时定期调用 `Index` 或 `All`，大量数据变更后评估是否需要重建以恢复召回；同时注意默认压缩会重写索引而延迟重映射会保留旧 UUID 与 `frag_reuse` 索引，远程部署需要确认服务端支持的范围。本页能覆盖的仅是 Lancedb 层的分派、预检与断言；簇是否移动、段如何重写、地址如何翻译等机制在 Lance 内核中，需要查阅依赖版本确认。
