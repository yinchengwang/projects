---
project: chroma
feature: shard-collection-segments
title: Shard 分片与 CollectionAndSegments：一次查询要先问目录再选段
page_type: feature
schema_version: 2
refs:
  - path: rust/types/src/collection.rs
    symbols: [CollectionAndSegments, is_uninitialized]
  - path: rust/types/src/segment.rs
    symbols: [Segment, SegmentShard, num_shards, filepaths_to_prefetch, clear_shard_file_paths]
  - path: rust/frontend/src/get_collection_with_segments_provider.rs
    symbols: [CollectionAndSegmentsWithTtl, CollectionsWithSegmentsProvider, get_collection_with_segments]
  - path: rust/worker/src/execution/operators/get_collection_and_segments.rs
    symbols: [GetCollectionAndSegmentsOperator, GetCollectionAndSegmentsOutput]
  - path: rust/worker/src/execution/orchestration/knn.rs
    symbols: [KnnOrchestrator, shard_index, batch_distances]
  - path: rust/worker/src/server.rs
    symbols: [fetch_log, validate_scan_log_upper_bound]
  - path: rust/sysdb/src/sqlite.rs
    symbols: [get_collection_with_segments]
---

# Shard 分片与 CollectionAndSegments：一次查询要先问目录再选段

## 先讲个场景

用户对一个有一百万条向量的集合发查询，拿回 Top-10。直觉上"查一个集合"好像就是"查一个索引"，但在 chroma 里这件事分两跳：先问目录"这个集合现在由哪些段组成、每个段有哪些分片文件"，再拿着这份清单去读具体的段与日志。第一跳的产物就是 `CollectionAndSegments`——一个装着集合本身加 metadata、record、vector 三个段的结构体。第二跳才进入具体的段读取与近邻搜索。

更有意思的是 Shard 这一层。一个 Segment 的 `file_path` 不是"逻辑键 → 单个路径"，而是"逻辑键 → 路径数组"，数组长度就是分片数。同一个集合的向量分散在多个 Shard 上，每个 Shard 有自己的文件路径集；查询时 `filepaths_to_prefetch` 要么取全部分片（不指定 shard_index），要么只取某一个；合拢重建时 `clear_shard_file_paths` 只清一个分片的文件路径而保留其他。于是"扩容时只迁移部分 Shard"与"查集合要汇总多个段"这两件事在同一套数据结构里统一了。

这一页讲清楚这条装配链：目录里的三段结构、Segment 里的分片数组、带 TTL 的目录缓存如何避免每次查库、worker 如何把这份快照变成一组段读取任务，以及为什么查看一个集合必须先问目录却不能只问一个段。

## 一句话职责

`CollectionAndSegments` 是目录给出的集合快照：把集合与 metadata/record/vector 三段绑在一起；每个 Segment 的 `file_path` 用路径数组表达多个 Shard，查询方按 shard_index 选片或全片预取，worker 据此把段读取、日志拉取与近邻搜索编排成一次查询。

## 机制是什么

### 目录先给一份快照

`rust/types/src/collection.rs` 里 `CollectionAndSegments` 只有四个字段：`collection`、`metadata_segment`、`record_segment`、`vector_segment`。它不带方法去读数据，只描述"这个集合当前由哪三段构成"。`is_uninitialized()` 的判据是 `dimension.is_none() && vector_segment.file_path.is_empty()`——两个条件同时成立才算未初始化，因为向量段还没有文件是"没写过数据"的信号，而维度缺省是"还没声明形状"的信号。

这份快照的来源有两个。分布式形态下由 sysdb 的 gRPC 查询返回；本地形态下由 `SqliteSysDb::get_collection_with_segments` 从 SQLite 查出来后组装，其中 record 段直接 clone metadata 段。两条路径产出同一个类型，上层编排者不需要分支。这就是"查集合要先问目录"的字面含义：目录是段的注册处，段的文件路径不在集合对象里，而在段对象里。

<figure class="wiki-viz" data-viz="chroma-shard-trace" data-kind="trace-path" data-title="查询沿集合到多个 Shard 的实际轨迹"></figure>

### 一个段，多个分片

`rust/types/src/segment.rs` 的 `Segment` 字段是 `id`、`r#type`、`scope`、`collection`、`metadata`、`file_path: HashMap<String, Vec<String>>`。关键在于值的类型：`Vec<String>` 而不是 `String`。同一个逻辑键（例如 `POSTING_LIST_PATH` 或 `USER_ID_BLOOM_FILTER`）可以对应一组文件，每个元素是一个 Shard 的文件。`num_shards()` 从任意一个键的路径数组长度推出分片数，然后遍历所有键确认长度一致，不一致就返回 `SegmentShardError::MismatchedShardCounts { key, actual, expected }`；没有任何键时返回 1。

`SegmentShard` 是同一段在某个分片上的视图：`file_path: HashMap<String, String>`——这里值是单个字符串，因为已经定位到分片。相关的错误枚举 `SegmentShardError` 还有 `EmptyPathVector`、`EmptyPathString`、`ShardIndexOutOfBounds`、`EmptyShards`。这组类型把"段"与"段的一个分片"分得很清楚：前者是目录 registration，后者是一次实际 IO 的入参。

### 选片的三条规则

`filepaths_to_prefetch(shard_index: Option<u32>)` 按段类型选键：QuantizedSpann 取 `QUANTIZED_SPANN_CLUSTER`、`QUANTIZED_SPANN_EMBEDDING_METADATA`、`QUANTIZED_SPANN_SCALAR_METADATA`；Spann 取 `POSTING_LIST_PATH`；BlockfileMetadata/BlockfileRecord 遍历所有键但跳过 `USER_ID_BLOOM_FILTER`。选到键之后，`shard_index = Some(i)` 取 `paths.get(i)`，None 取 `paths.last()`。注意"不指定分片就取最后一个"——这是因为最后一个分片是当前活跃分片，历史分片按序排在前面。

`clear_shard_file_paths(shard_index)` 把所有键的第 i 个路径清成空串，若清完之后所有路径都空就整个 `file_path.clear()`。这个函数服务于分片级重建：只重造一个分片的文件，其他分片原样保留。`matches_schema(schema)` 先检查所有键分片数一致，再按 scope 做一致性检查；`file_path` 为空时直接返回 Ok，把未初始化段排除在校验之外。

`Segment` 还提供两个与生命周期相关的方法，说明"同一个段"其实有三种形态。`empty_segment()` 保留 id、type、scope、collection 与 metadata，只把 `file_path.clear()`——它表达"段还在但文件尚未生成"，例如新建集合时的空向量段，这也是 `matches_schema` 遇到空 file_path 直接放行要照顾的场景。`historical_segment_for_version(&self, version, segment_id)` 则从 `CollectionVersionInfo.segment_info` 里按 segment_id 找到对应的 `segment_compaction_info`，把那份信息携带的历史文件路径覆盖到 clone 出来的段上——同一个段 id 在不同 version 下指向不同文件，这是"按版本读历史快照"的落点。读代码时要分清：当前段的 file_path 指向活跃文件、空段的 file_path 为空、历史段的 file_path 指向某个旧版本的文件；把三者混同，就会误判一个空段是"数据丢了"。

### 目录缓存带 TTL 与分区锁

`rust/frontend/src/get_collection_with_segments_provider.rs` 里的 `CollectionsWithSegmentsProvider` 持有四个字段：`sysdb_client: SysDb`、`collections_with_segments_cache: Arc<dyn Cache<CollectionUuid, CollectionAndSegmentsWithTtl>>`、`cache_ttl_secs: u32`、`sysdb_rpc_lock: AysncPartitionedMutex<CollectionUuid>`，外加 `retry_backoff: ConstantBuilder`。`CollectionAndSegmentsWithTtl` 只是 `{ collection_and_segments, expires_at: Duration }`，`Weighted::weight()` 恒返回 1。

`get_collection_with_segments` 先查缓存，若命中且 `expires_at >= now` 直接返回；未命中则按 collection_id 拿分区锁，在锁内再查一次缓存做双重检查，仍未命中才调 sysdb。锁的作用写在注释里：防止大量线程同时取同一个集合时对 sysdb 造成惊群。拿到结果后，若 `collection.schema` 为空就从 `config` 反推一个 `Schema` 补上，再调 `set_collection_with_segments` 写入缓存——且只在 `dimension.is_some()` 时才写。这个条件与 `is_uninitialized()` 遥相呼应：未初始化的集合不进缓存，因为它随时会被第一次写入改变形状。

## 数据结构长什么样

### 四字段快照与三段约束

把 `CollectionAndSegments` 展开看：collection 携带 id、name、tenant、database、dimension、log_position、version_file_path、lineage_file_path 等字段；三个段各自带 id、type、scope、collection、metadata 与 file_path。目录查询只保证 METADATA 与 VECTOR 两个段一定存在，RECORD 在本地实现里被替换成 metadata 的副本。这意味着编排者拿到快照后，可以放心按 scope 找段，但不能假定三段的文件路径互不相同——本地形态下 record 与 metadata 指向同一份段元信息。

`is_uninitialized()` 的两条件设计也值得记住：只看 dimension 会把"声明了维度但还没写入"的集合误判为已初始化，只看 file_path 又会把"写过但配置未落"的集合误判。两个一起来，才对应"还没真正建起来"的状态。

### 分片数组与路径键

`file_path` 的键是逻辑名，值才是文件路径。Blockfile 段用逻辑键区分 id 映射、数据记录、bloom filter 等不同 blockfile；Spann 段用 `POSTING_LIST_PATH` 指 posting list 文件；QuantizedSpann 用三个键分别指 cluster、embedding metadata、scalar metadata。把这些键的每一种都映射成一个路径数组，才让"一个逻辑段拆成多个 Shard"成为可能——同一个键的第 i 个元素就是第 i 个分片的那份文件。

`filepaths_to_prefetch` 对 `USER_ID_BLOOM_FILTER` 的跳过是有意的：bloom filter 用于快速判空，不是预取热点，尤其在全分片预取时会白白拉一堆小文件。这条规则把"预取"与"查询必需"分开：预取只挑真正会被读取的大文件。

`SegmentShard` 与 `Segment` 的字段几乎一一对应，唯一的区别正是 file_path 的值类型：前者是单个字符串、后者是字符串数组。这个"差一个维度"的镜像关系是理解分片的关键——把一个 `Segment` 按 shard_index 投影，就得到一个 `SegmentShard`；反过来把 N 个 `SegmentShard` 按序拼起来，就还原出 `Segment.file_path` 里的数组。目录登记的是前者，实际读取用的是后者，两者间的桥就是那个整数下标。

### 带 TTL 的缓存条目

<figure class="wiki-viz" data-viz="chroma-shard-layers" data-kind="layer-graph" data-title="三段快照在各层上的副本"></figure>

`CollectionAndSegmentsWithTtl` 的 `expires_at` 是"从 Unix epoch 起的有效期终点"，由 `SystemTime::now().duration_since(UNIX_EPOCH) + Duration::from_secs(cache_ttl_secs)` 算出。缓存的 key 是 `CollectionUuid`，`Weighted` 实现返回 1，说明缓存容量按"条目数"而非字节计费。`sysdb_rpc_lock` 按 collection_id 分片，`permitted_parallelism` 默认是 100——不同集合之间不互相阻塞，同一集合的并发 miss 被串行化。

<figure class="wiki-viz" data-viz="chroma-shard-struct" data-kind="struct-layout" data-title="Segment 的字段顺序与分片路径布局"></figure>

### worker 侧的分片入参

`KnnOrchestrator` 持有 `collection_and_segments`、`shard_index: u32`、`batch_distances: Vec<Vec<RecordMeasure>>`、`merge: Merge` 等字段。构造函数里有个细节：若 `knn_filter_output.hnsw_reader.is_none()`，`batch_distances` 初始化成 `vec![Vec::new()]`（只有日志一路结果），否则初始化成空 vec（等待索引路与日志路两批结果）——后面 `try_start_knn_merge_operator` 在 `len() == 2` 时才发起 Merge。分片号被一路带到编排器，说明"查哪个 Shard"是查询计划的一部分，不是段读取器自己决定的。

`CompactionContext` 一侧则有 `rebuild_shard_idx()`，从 `rebuild_info.shard_index` 取值、缺省 0。重建任务带着分片号，配合 `clear_shard_file_paths` 就能只重建一个分片。这是分片粒度的运维单元：扩容、重建、迁移都围绕同一个整数展开。

## 怎么实现的

### 第一跳：把目录快照取回来

`GetCollectionAndSegmentsOperator` 是一个 `Operator<(), CollectionAndSegments>`，字段是 `sysdb`、`collection_id`、`database_name`，`get_type()` 返回 `OperatorType::IO`。它被放进任务图里作为一个普通算子：输入为空、输出是快照，错误类型 `GetCollectionAndSegmentsError::SysDB` 直接透传 sysdb 的错误码，`should_trace_error()` 也委托给底层错误。把"问目录"做成算子而不是前置硬编码，是这套编排的关键——所有编排者（knn、get、count、compact、attached_function）都用同一个算子拿快照，于是集合与段的一致性在同一处收敛。

前端侧还有另一条缓存优先的路径：先看 `CollectionAndSegmentsWithTtl` 是否命中，命中且在 TTL 内就直接复用，不进算子图。这两条路径并不矛盾——前端缓存服务于用户请求入口的低延迟，worker 算子服务于执行图内部的明确 IO，后者每次执行都能拿到当时的目录状态。

### 第二跳：从快照到段读取任务

worker 的 `server.rs` 里 `fetch_log(&collection_and_segments, batch_size, log_upper_bound_offset)` 先调 `validate_scan_log_upper_bound` 校验集合的 `log_position`，再构造 `FetchLogOperator`：起点是 `log_position + 1`（集合位点含端点，所以从下一条开始），`collection_uuid`、`tenant`、`database_name` 都从快照里的 collection 取，`fragment_fetcher` 按 collection_id 现场构造。这段代码的注释特别强调"用传入的 log position 查询对正确性至关重要"——因为日志补齐必须与快照同一时刻的目录状态对齐，换一个位点就会读到不属于这份快照的日志。

近邻搜索一侧，`KnnOrchestrator::initial_tasks` 依据快照与 `knn_filter_output` 生成初始任务。若存在 hnsw_reader 就走已成索引的段，否则只走日志路；两路结果分别压进 `batch_distances`，凑够两批才发 Merge。分片号 `shard_index` 随编排器一起传递，段读取器据此定位到路径数组的第 i 个元素。于是"查一个集合"在实现上被展开成"对当前快照里的每个相关段、每个相关分片各发一组读取任务"。

### 分片文件从哪里来

`filepaths_to_prefetch` 给出具体路径后，`PrefetchSegment` 一类算子把文件从存储拉到本地 provider。指定分片时只拉那一片，不指定时取 `paths.last()`——也就是当前活跃分片。这个差异决定了两类查询的成本：普通用户查询默认只看活跃分片的历史视角（配合日志补齐到当前位点），而重建任务明确指定分片号去拉历史分片文件。把历史分片留在目录里，正是为了让重建与回退不依赖外部快照。

### 选段的判据是 scope，不是 type

<figure class="wiki-viz" data-viz="chroma-shard-timeline" data-kind="timeline-gantt" data-title="缓存目录日志与合流的时间重叠"></figure>

编排者按 `SegmentScope` 找段：METADATA 给过滤算子，RECORD 给 id 与 DataRecord 读取，VECTOR 给近邻索引。段类型（`SegmentType::BlockfileMetadata`、`Spann`、`QuantizedSpann` 等）决定用哪个读取器实现，但不决定"这个段属于查询的哪一路"。把 scope 与 type 分开，让同一份快照既能回答"有哪些段参与"，也能回答"每个段怎么读"。`matches_schema` 正是按 scope 分派一致性检查：VECTOR 检查向量一致性、METADATA 检查元数据一致性、RECORD 检查记录一致性、SQLITE 直接放行。

### 缓存未命中时的双重检查

分区锁内的第二次缓存查询不是冗余。假设线程 A 与 B 同时 miss，A 拿到锁、查库、写缓存、释放锁；B 拿到锁后如果不再查一次缓存，就会重复查库。双重检查让 B 直接命中 A 刚写的结果。`retry_backoff` 用 `ConstantBuilder` 配固定延迟与最大重试次数，配置来自 `cache_invalidation_retry_policy`——这是缓存失效竞争时的退让策略，不是查询失败的重试。

### 缓存写入的 dimension 闸门

`set_collection_with_segments` 只在 `dimension.is_some()` 时写缓存。为什么不用 `is_uninitialized()`？因为后者还检查 vector 段文件是否为空，而这里拿到的快照可能已经声明了维度但还没有文件——这种集合仍然值得缓存，只是不能缓存"完全没形状"的状态。这个细节说明两个判据服务不同目的：`is_uninitialized()` 用于业务上判断集合可用性，dimension 检查用于缓存条目的有效性。

### 日志位点与快照的绑定

`fetch_log` 的上界校验也会拦住错配：若 `log_upper_bound_offset > 0` 且集合位点已经大于等于该上界，直接返回 `failed_precondition`——"快照已新于读取上界"。这防止调用方拿一份过新的目录快照去配一个过旧的读取窗口。位点不是孤立的数字，它必须与快照同生共死，这也是为什么 `CollectionAndSegments` 里的 collection 字段要带 `log_position`。

### 分片级重建的闭环

重建路径把前面几块串成闭环：`CompactionContext::rebuild_shard_idx()` 给出分片号；`clear_shard_file_paths(i)` 清掉该分片的所有路径；`filepaths_to_prefetch(Some(i))` 重新定位该分片需要的文件；重建完成后写回路径数组第 i 项。`matches_schema` 在写回前确认所有键的分片数仍一致——否则 `MismatchedShardCounts` 会把不一致拦在目录层，避免读取器按错误长度去索引路径数组。

### 为什么不能只问一个段

把三跳连起来看：目录给的是三段快照，向量段只负责近邻排序，元数据段负责过滤，记录段负责把 offset_id 还原成用户 id 与文档。只问向量段会拿到一堆 offset_id，却不知道哪些被过滤条件排除、哪些已被删除但还没合拢——删除只改记录段与元数据段的键，向量段的旧文件可能还在。`CollectionAndSegments` 把三段绑在同一份快照里，就是为了让"过滤先行、近邻、合并、投影"这条链始终看到同一个版本的目录。

### 一次快照的成本

缓存命中时这次查询几乎零目录开销：一次哈希查表加一次时间比较。缓存未命中且分区锁竞争不激烈时是一次 sysdb 查询；激烈时多一次锁等待，但省掉 N-1 次重复查询。真正贵的是快照过期频繁的集合——每次 TTL 到期后第一个请求都要重新查库，这也是 `cache_ttl_secs` 需要按部署形态调参的原因。

从 `CollectionsWithSegmentsProviderConfig::default()` 能看出设计取向：`cache_ttl_secs` 默认 60 秒、`permitted_parallelism` 默认 100、`cache` 默认是 `CacheConfig::Nop`（空缓存实现），`cache_invalidation_retry_policy` 用默认退让配置。高并发 (100) 意味着同一个集合的 miss 被集中到一把分区锁上、不同集合互不干扰；60 秒 TTL 意味着目录变更的传播延迟上界就是一分钟。默认空缓存还提醒一件事：TTL 策略只有在真正配置了缓存实现时才生效——默认形态下每次查询都会问 sysdb，缓存那一套是按需开启的优化，不是默认行为。理解这几个默认值，就能估算"某个集合改了段之后，最多多久所有查询才会看到"——这对依赖实时写入的查询是可观测性上的硬事实，不是可以靠调参绕过的细节。

## 一次操作里数据怎么变

以"一个三分片的集合收到一次 Top-10 查询"为例：

1. **问目录**：前端的 `CollectionsWithSegmentsProvider` 用 collection_id 查 TTL 缓存。若命中且未过期，直接拿到 `CollectionAndSegments`；否则拿分区锁、双重检查、调 sysdb 取快照、补 Schema、按 dimension 闸门写缓存。
2. **算子图接管**：worker 的 `GetCollectionAndSegmentsOperator` 在执行图里再次取快照，输出给 knn/get/count 等编排者。这一步保证执行期看到的是当时的目录，而不是可能已过期的缓存副本。
3. **定分片**：编排器带着 `shard_index`；段读取器调 `filepaths_to_prefetch(Some(i))` 从每个逻辑键的路径数组第 i 项取文件路径；若是不指定分片的普通预取，则取 `paths.last()`。
4. **定段**：按 scope 分拣——METADATA 段给过滤算子，RECORD 段给 id 映射，VECTOR 段给近邻算子。`matches_schema` 校验路径数组的分片数一致，不一致直接报 `MismatchedShardCounts`。
5. **补日志**：`fetch_log` 从 `collection.log_position + 1` 起拉增量日志，把尚未合拢进段文件的写操作补齐。上界校验先跑，避免快照与读取窗口错配。
6. **合流**：索引路与日志路各产一批 `RecordMeasure` 压进 `batch_distances`，`len() == 2` 时触发 `Merge`，按 k 取全局 Top-10。

再看一次"重建第二分片"的变化：CompactionContext 从 rebuild_info 取 `shard_index = 1`；`clear_shard_file_paths(1)` 把每个键的第 1 个路径清成空串，其余两个分片原样不动；重建写出新文件后填回数组第 1 项；`matches_schema` 确认三个键的长度又都回到 3。整个过程里其他分片仍可被查询读取——这就是分片粒度的意义。

还有一条容易忽略的路径：集合未初始化时，`is_uninitialized()` 为真（dimension 为空且向量段无文件），前端缓存不写入。`set_collection_with_segments` 的 dimension 闸门把这类快照挡在缓存外，下一次请求重新问目录。于是"第一次写入"总能看到最新的集合形状，不会因为缓存了一个空形状而把写入路由到错误的段。

把这三跳的失败模式也走一遍会更有体感。若目录查不到集合，`GetCollectionAndSegmentsOperator` 的 `GetCollectionWithSegmentsError` 直接透传，`should_trace_error()` 委托给底层决定是否记录 trace；编排者不会拿一份空快照继续跑。若 `matches_schema` 发现分片数不一致，`MismatchedShardCounts` 会在段读取器定位路径之前拦下，避免用越界的下标去索引一个更短的路径数组。若位点已经新于读取上界，`validate_scan_log_upper_bound` 用 `failed_precondition` 拒绝这次查询——这三种失败分别发生在目录、段、日志三处，正好对应"先问目录、再选段、最后补日志"的顺序，每一跳都在进入下一跳前守住自己的不变量。

## 关键取舍

**三段绑定 vs 单段直查。** 把 metadata/record/vector 绑进一份快照，代价是缓存条目更胖、每次目录查询要查三段，收益是过滤、近邻、投影始终看同一版本。只查一个段会省一点 IO，但会读到已被其他段删除的记录。

**路径数组 vs 一文件一段。** `HashMap<String, Vec<String>>` 让分片成为目录的一等公民，代价是每次读取都要处理 `shard_index`，且所有键的分片数必须一致（`num_shards` 强制）。收益是扩容、重建、迁移都能只动一个分片。

**缓存 TTL + 分区锁 vs 每次查库。** 牺牲一点目录时效换取低延迟与抗惊群，代价是实现双重检查、分区锁、退让策略三件套，代码复杂度明显上升。

**不缓存未初始化集合。** 用 dimension 闸门挡住空形状，代价是这类集合每次都问目录，收益是第一次写入不会被旧缓存误导。

**位点与快照绑定。** collection 字段带 log_position，`fetch_log` 从 +1 开始并校验上界，代价是调用方必须传对的位点上界，收益是目录版本与日志补齐窗口不会错配。

## 边界与常见误解

- **误解：查一个集合就是查一个向量段。** 不。快照里有 metadata/record/vector 三段，过滤走元数据段、id 还原走记录段、近邻走向量段；向量段的旧文件可能还留着已删记录，只有三段合看才知道最终可见集。
- **误解：`file_path` 的值是单个路径。** 不。`Segment.file_path` 是 `HashMap<String, Vec<String>>`，一个逻辑键对应一组分片路径；只有 `SegmentShard.file_path` 才是 `HashMap<String, String>`。
- **误解：不指定 shard_index 就是"查所有分片"。** 不。`filepaths_to_prefetch(None)` 取的是 `paths.last()`，也就是当前活跃分片；全分片汇总发生在编排层，不是预取层。
- **误解：分片数可以从任意一个键推出，所以键之间长度不同也没关系。** 不。`num_shards()` 会遍历所有键确认长度一致，不一致返回 `MismatchedShardCounts`；一致性是目录层强制的不变量。
- **误解：缓存未命中时直接查库就够了。** 不。`CollectionsWithSegmentsProvider` 拿分区锁后还要再查一次缓存做双重检查，否则并发 miss 会惊群 sysdb。
- **误解：所有目录快照都会进缓存。** 不。`set_collection_with_segments` 只在 `dimension.is_some()` 时写入；未初始化集合每次都重新问目录。
- **误解：`is_uninitialized()` 只看有没有文件。** 不。它要求 `dimension.is_none()` 且 `vector_segment.file_path.is_empty()` 同时成立，缺一个都不算未初始化。
- **误解：`USER_ID_BLOOM_FILTER` 也会被预取。** 不。`filepaths_to_prefetch` 对 Blockfile 段显式跳过这个键，它只用于判空，不是预取热点。
- **误解：重建一个分片会清空整个段的文件路径。** 不。`clear_shard_file_paths(i)` 只清第 i 项，其他分片路径保留；只有全部清空时才清空整个 `file_path`。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/types/src/collection.rs` | `CollectionAndSegments`、`is_uninitialized` | 集合与三段绑定的目录快照 |
| `rust/types/src/segment.rs` | `Segment`、`SegmentShard`、`num_shards`、`filepaths_to_prefetch` | 分片路径数组与选片规则 |
| `rust/frontend/src/get_collection_with_segments_provider.rs` | `CollectionAndSegmentsWithTtl`、`CollectionsWithSegmentsProvider` | TTL 缓存、分区锁与双重检查 |
| `rust/worker/src/execution/operators/get_collection_and_segments.rs` | `GetCollectionAndSegmentsOperator`、`GetCollectionAndSegmentsOutput` | 执行图里的目录查询算子 |
| `rust/worker/src/execution/orchestration/knn.rs` | `KnnOrchestrator`、`shard_index`、`batch_distances` | 分片号传递与索引/日志两路合流 |
| `rust/worker/src/server.rs` | `fetch_log`、`validate_scan_log_upper_bound` | 位点 +1 拉取与上界校验 |
| `rust/sysdb/src/sqlite.rs` | `get_collection_with_segments` | 本地形态的快照组装 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)
- [Chroma 架构文档](https://docs.trychroma.com/docs/overview/introduction)

## 与主核 / AI 的关系

Chroma 把"集合"做成目录快照加分片路径数组，等价于把数据库的目录层与数据层彻底解耦：目录只回答"有哪些段、每段有哪些分片文件"，数据层才回答"这些文件里有什么"。主核的 catalog 与 buffer pool 共享事务与页 ID，查表与查页在同一套锁序里；这里则是两段式——先快照、再按快照拉数据，快照与数据之间靠 log_position 缝合。对 agent 工程的启示是：当一个查询需要跨多个异构数据源（过滤段、记录段、向量段、日志）时，先把"这次查询看到的世界"冻结成一份快照，再让所有子任务共享它，比让每个子任务各自问目录更容易保证一致性；代价是必须显式管理快照的时效（TTL）与失效（分区锁、上界校验）。
