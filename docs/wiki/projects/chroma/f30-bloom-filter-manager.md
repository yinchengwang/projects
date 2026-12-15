---
project: chroma
feature: bloom-filter-manager
title: BloomFilterManager 布隆预检：不存在的 key 不必读整段
page_type: feature
schema_version: 2
refs:
  - path: rust/segment/src/bloom_filter.rs
    symbols: [BloomFilterManager, BloomFilterManagerConfig, BloomFilterManagerInner, BloomFilterScope, BloomFilter, BloomFilterRepr, BloomFilterFlusher, commit, get, create, fork, is_enabled_for_collection, storage_fetch_threshold, needs_rebuild, contains, insert, mark_deleted, from_bytes]
  - path: rust/segment/src/blockfile_record.rs
    symbols: [RecordSegmentReaderShard, RecordSegmentReaderOptions, use_bloom_filter, load_bloom_filter, get_offset_id_for_user_id, data_exists_for_user_id, load_user_id_to_id, partition_logs_to_shard, DEFAULT_BLOOM_FILTER_CAPACITY, USER_ID_BLOOM_FILTER]
  - path: rust/worker/src/execution/operators/filter_logs_for_shard.rs
    symbols: [FilterLogsForShardOperator, FilterLogsForShardOutput]
  - path: rust/worker/src/server.rs
    symbols: [bloom_filter_manager, WorkerServer]
  - path: rust/worker/src/config.rs
    symbols: [BloomFilterManagerConfig]
---

# BloomFilterManager 布隆预检：不存在的 key 不必读整段

## 先讲个场景

一次 `get` 请求带了 500 个 user_id，其中 480 个在这个集合里根本不存在。记录段的 `user_id_to_id` 是一棵稀疏索引，背后是分散在对象存储上的 blockfile；如果逐个 key 都去做一次点查，480 次请求会变成 480 次 S3 往返，而且其中绝大多数查询结果是「不存在」——稀疏索引照样要先拿到块、解压、二分查找才能这么回答。

Chroma 在记录段_reader 前面加了一道布隆预检。每个段在 compaction 时把全部 user_id 灌进一个 `BloomFilter`，序列化成 bincode 写成一个扁平文件，路径形如 `{prefix}/bloom_filter/{uuid}`。查询时 `RecordSegmentReaderShard` 先把这个过滤器拿到内存（`load_bloom_filter`），对每个 key 先调 `bf.contains(user_id)`：返回 `false` 就是「一定不在集合里」，直接 `None` / `false` 返回，连 `user_id_to_id.get` 都不调；返回 `true` 才继续去 blockfile 真查。布隆的假阳性意味着少量不存在的 key 仍会走完整查询，但真阴性绝不漏——这正是预检能省下大量 IO 的原因。

`BloomFilterManager` 是这道预检的管理者：它按配置决定哪些集合启用（`is_enabled_for_collection`），把过滤器缓存在进程内避免重复读存储（`get` 先查 cache、未命中才 `storage.fetch`），在 compaction 时把新过滤器 `commit` 进缓存并返回 `BloomFilterFlusher`，在 fork 时用 `fork` 复制过滤器并换一个新的 UUID。这一页讲它的配置、缓存、序列化格式，以及「key 不存在时到底跳过了什么」。

## 一句话职责

`BloomFilterManager` 用 `Arc<BloomFilterManagerInner>` 持有一份共享状态：`cache: Box<dyn Cache<String, BloomFilter<str>>>`、`storage: Arc<Storage>`、`scope: BloomFilterScope` 与 `storage_fetch_threshold: usize`。它的职责有三件：配置期决定启用范围（`None` / `All` / 指定 UUID 集合），查询期用 `get(path, allow_storage_fetch)` 提供「缓存优先、可降级到存储」的过滤器获取，写入期用 `commit(bf, prefix_path)` 缓存深拷贝并返回可落盘的 `BloomFilterFlusher`。真正的「不在就跳过」判定发生在 `BloomFilter::contains`，由 `RecordSegmentReaderShard` 在 `get_offset_id_for_user_id`、`data_exists_for_user_id`、`load_user_id_to_id` 三处调用。

## 机制是什么

### 布隆过滤器本体：一个无锁位向量加三个计数器

`BloomFilter<T>` 内部是 `Arc<BloomFilterInner>`：

| 字段 | 类型 | 作用 |
|---|---|---|
| `filter` | `fastbloom::AtomicBloomFilter` | 位向量，支持并发插入与查询 |
| `live_count` | `AtomicU64` | 当前有效条目数，插入 +1、删除标记 -1 |
| `stale_count` | `AtomicU64` | 逻辑删除留下的幽灵条目数 |
| `capacity` | `u64` | 建过滤器时按期望条目数定的容量 |

`id` 是 uuid，`PhantomData<fn(&T)>` 只在编译期约束类型，不占实际位向量。底层 `AtomicBloomFilter` 以 `DEFAULT_FALSE_POSITIVE_RATE = 0.001`（0.1%）构建，并用固定的 `BLOOM_FILTER_SEED = 0xDEAD_BEEF_CAFE_BABE_0123_4567_89AB_CDEF`——固定种子是必要的，否则反序列化之后哈希值对不上，过滤器就失效了。

`insert(item)` 先调 `filter.insert`，再 `live_count.fetch_add(1, Relaxed)`；源码注释特意说明这两个原子操作不需要联合原子，因为 `live_count` 只喂 `needs_rebuild` 启发式，而 `contains` 的正确性只依赖位向量。`contains(item)` 直接转给底层过滤器：`false` 表示一定不在，`true` 表示可能在。

### 删除不是清除，而是计数

布隆过滤器不能删除元素，所以 `mark_deleted` 只增加 `stale_count` 并尝试把 `live_count` 减一（用 `fetch_update` 的 `checked_sub(1)`，减到 0 以下就放弃）。幽灵条目仍占据位向量，会抬高假阳性率。`needs_rebuild` 在两种情况下返回 `true`：

1. `stale / (live + stale) > REBUILD_STALE_RATIO`，其中 `REBUILD_STALE_RATIO = 0.3`；
2. `live + stale > capacity`，即条目数超过最初定容。

`RecordSegmentWriterShard::maybe_rebuild_bloom_filter` 会在写路径上检查 `needs_rebuild`：不需要就复用；需要就打开 `RecordSegmentReaderShard`，用 `get_user_id_stream` 流式扫一遍全部 user_id 重建，新容量取 `max(count * 2, DEFAULT_BLOOM_FILTER_CAPACITY)`，后者是 100_000。未初始化的段返回空过滤器。所以这个过滤器不是「写完就冻结」，它会随删除累积而周期性重建。

### 序列化：一份扁平文件，六个字段

`into_bytes` 把位向量取成 `Vec<u64>`（`filter.num_bits() / 64` 个 u64），加上 id、num_hashes、live_count、stale_count、capacity，组成 `BloomFilterRepr`，再用 bincode 序列化。`BloomFilterFlusher::save()` 把字节写到 `path`——这个 path 在 `commit` 时由 `format_key(prefix_path, bf.id())` 生成：前缀为空时是 `bloom_filter/{id}`，否则是 `{prefix}/bloom_filter/{id}`。`from_bytes` 反向恢复，`AtomicBloomFilter::from_vec(bits).seed(...).hashes(num_hashes)`，计数器一并回填。

`memory_size()` 把位向量字节数加上三个计数器的大小作为近似内存占用，供缓存权重使用（`impl Weighted for BloomFilter<T>` 直接返回 `memory_size()`）。这意味着缓存可以基于实际位数而不是条目数做淘汰决策。

### 三层副本：内存缓存、对象存储、段内 OnceCell

同一个逻辑过滤器在三处各有一份 representation：

1. **Manager 内的 cache**（`BloomFilterManagerInner.cache`）：按 `cache_key_from_path` 取路径最后一段（UUID 部分）作键，存 `BloomFilter<str>` 的深拷贝；由配置的 `CacheConfig` 决定容量与淘汰策略。
2. **对象存储**：`BloomFilterFlusher::save()` 写出的 bincode 字节，路径是完整 storage key。
3. **ReaderShard 内的 `bloom_filter: Arc<OnceCell<Option<BloomFilter<str>>>>`**：`load_bloom_filter(allow_storage_fetch)` 用 `get_or_try_init` 一次性加载，之后同一个 reader 上的多次点查共享这份过滤器，不再查 manager。

第三层是 `OnceCell` 而不是每次查 manager，是因为一次查询里 500 个 user_id 会重复调用 `contains`；如果每次都过 manager 的 cache.get，500 次哈希查表虽然便宜但没必要。`get_or_try_init` 的闭包捕获 `allow_storage_fetch`：为 `false` 时未缓存直接返回 `Err(CacheMiss)` 转成 `Err(())`，调用方就当作「没有过滤器可用」继续走 blockfile。

<figure class="wiki-viz" data-viz="chroma-bfm-layer-copies" data-kind="layer-graph" data-title="同一份布隆过滤器的三层副本：manager 缓存、对象存储、reader 内 OnceCell"></figure>

### 预检发生在哪里

`RecordSegmentReaderShard::get_offset_id_for_user_id` 的第一步是 `self.load_bloom_filter(plan.use_bloom_filter).await`，接着：

```
if let Some(Some(bf)) = self.bloom_filter.get() {
    if !bf.contains(user_id) {
        return Ok(None);
    }
}
self.user_id_to_id.get("", user_id).await
```

这就是整条「不存在的 key 不读整段」的核心：布隆命中失败时连 `user_id_to_id.get` 都不调。`data_exists_for_user_id` 同样先查布隆，再 `user_id_to_id.contains`，再取 offset_id 查 `id_to_data.contains`；`load_user_id_to_id(keys)` 更直接，用 `keys.filter(|k| bf.contains(k))` 把整批 key 先筛一遍，只把通过的交给 `load_data_for_keys`。

`use_bloom_filter` 来自 `RecordSegmentReaderOptions`，是一个 bool。它不是一个全局开关——在写路径的 `partition_logs_to_shard` 里，规则是 `bloom_filter_manager.is_some_and(|mgr| logs.len() >= mgr.storage_fetch_threshold())`：只有可见日志条数达到阈值（默认 100）才启用。源码注释写明这条规则「same rule as the query path filter and count operators」，即用批大小摊薄取过滤器的固定成本。

### Manager 的启用范围

`BloomFilterManagerConfig` 有两个关键字段：

| 字段 | 默认值 | 语义 |
|---|---|---|
| `enabled_collection_ids` | `Vec::new()` | 空 = 全部禁用；`["all"]` = 全部启用；否则是 UUID 列表 |
| `storage_fetch_threshold` | `100` | 日志条数达到此值才值得去存储取过滤器 |

`try_from_config` 把列表解析成 `BloomFilterScope` 三态枚举：`None`（空列表）、`All`（唯一元素且忽略大小写等于 "all"）、`Some(HashSet<CollectionUuid>)`（逐个 parse UUID，失败返回 `BloomFilterError::InvalidConfig`）。`is_enabled_for_collection` 只是对这三态做 match。注意：**这个开关只影响 manager 是否被构造与传入**——`BloomFilterManager` 本身没有在 `get` 里再查 scope；真正的按集合启用判断在调用方（worker 装配阶段用 `is_enabled_for_collection` 决定是否传 Some）。因此 `None` 作用域意味着 worker 不会把 manager 传给算子，而不是 `get` 会对禁用集合报错。

### `get` 的缓存优先与降级

`get(path, allow_storage_fetch)` 先用 `cache_key_from_path(path)` 取 UUID 部分查 cache；命中就 `clone` 返回。未命中时若 `allow_storage_fetch == false`，直接 `Err(CacheMiss)`。为 `true` 时调 `storage.fetch(path, GetOptions::new(StorageRequestPriority::P0).with_parallelism(), callback)`，在回调里 `BloomFilter::<str>::from_bytes(&bytes)` 并把深拷贝插进 cache。这里用 P0 优先级与并行拉取，说明预检被视为查询关键路径上的高优先读取。

### `commit` 与 `fork`

`commit(bf, prefix_path)` 三步：按 `format_key` 算路径、按 `cache_key_from_path` 算 key、把 `bf.deep_clone()` 插入 cache，再 `bf.into_bytes(storage, path)` 返回 flusher。`deep_clone` 是必要的——`bf` 之后要被消费成 flusher 写入存储，而 cache 里要留一份独立副本供后续查询复用；若只 `clone`（共享同一个 Arc），缓存里的副本会随原对象继续变动。

`fork(old_path)` 用 `get(old_path, true)` 拿深拷贝，把 `bf.id` 换成新的 `Uuid::new_v4()`，返回新过滤器。新 id 意味着 fork 出来的段在 `commit` 时会写到一个新路径，不会覆盖源段的过滤器。但位向量内容原样保留——刚 fork 时两个集合的 user_id 集合相同，这是正确的起点。

<figure class="wiki-viz" data-viz="chroma-bfm-query-trace" data-kind="trace-path" data-title="一次真实查询的轨迹：哪些 key 被布隆提前否掉、哪些仍要读 blockfile"></figure>

## 数据结构长什么样

### `BloomFilterRepr` 的六个字段

| 字段 | 类型 | 来源 |
|---|---|---|
| `id` | `uuid::Uuid` | 过滤器实例标识，决定存储路径末段 |
| `bits` | `Vec<u64>` | 位向量，`num_bits()/64` 个 u64 |
| `num_hashes` | `u32` | 哈希函数个数，反序列化时必须回填 |
| `live_count` | `u64` | 序列化时的有效条目数快照 |
| `stale_count` | `u64` | 序列化时的幽灵条目数快照 |
| `capacity` | `u64` | 原始定容，决定后续是否需要重建 |

这六个字段全部由 `bincode` 编码。固定 seed 不在 repr 里，而是硬编码常量 `BLOOM_FILTER_SEED`——好处是序列化格式少一个字段，代价是换 seed 会让所有旧文件失效。

### `BloomFilterManagerInner` 的四个字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `cache` | `Box<dyn Cache<String, BloomFilter<str>>>` | 进程内过滤器缓存，键是路径末段 UUID |
| `storage` | `Arc<Storage>` | 存储后端，用于 fetch 与 put_bytes |
| `scope` | `BloomFilterScope` | 启用范围三态 |
| `storage_fetch_threshold` | `usize` | 决定批足够大才去取过滤器 |

`BloomFilterManager` 自身只有一个字段 `inner: Arc<BloomFilterManagerInner>`，所以 `clone` 是廉价的——worker 的十几个算子和 orchestrator 都持有 `Option<BloomFilterManager>`，它们共享同一个缓存与同一份 scope 配置。

### 存储路径的两种形态

`format_key(prefix_path, id)` 只有两种情况：

```
prefix_path == ""  →  bloom_filter/{uuid}
prefix_path != ""  →  {prefix}/bloom_filter/{uuid}
```

`cache_key_from_path` 用 `path.rsplit('/').next().unwrap_or(path)` 取最后一段。这意味着缓存键不含前缀——如果不同前缀下恰好有相同 UUID 的过滤器（正常流程不会，因为 UUID 全局唯一），它们会共享缓存条目。这是对 UUID 唯一性的一个隐式依赖。

### 过滤器在缓存里如何计权重

`impl<T: Hash + ?Sized> Weighted for BloomFilter<T>` 让 `weight()` 直接返回 `memory_size()`。缓存配置 `CacheConfig` 决定淘汰策略；若配成带容量的内存缓存，淘汰时按位数而不是按条目数计算占用。一个 100_000 条目、0.1% 假阳率的过滤器大约需要十几万字节的位向量，和两个 32/64 位计数器相比占绝对大头——所以用位数做权重比用条目数更接近真实内存占用。源码没有硬编码容量，管理员在 `BloomFilterManagerConfig.cache_config` 里配置，默认值是 `CacheConfig::Nop`（不缓存），这也解释了为什么默认 `enabled_collection_ids` 为空——整套预检默认关闭，要显式开启并配好缓存才有意义。

### 错误类型

`BloomFilterError` 有五个变体：`Storage`、`Serialization`、`Deserialization`、`InvalidConfig`、`CacheMiss`。`ChromaError::code()` 把前三个映射到 `ErrorCodes::Internal`，`InvalidConfig` 映射到 `InvalidArgument`，`CacheMiss` 映射到 `NotFound`。`CacheMiss` 在 reader 里被转成 `Err(())` 吞掉，然后当作「没有过滤器」继续——所以一个缓存未命中且不允许取存储的请求，功能上是降级而非报错。

### 三种哈希相关常量的分工

`bloom_filter.rs` 顶部有三个常量，各自管一件事：`DEFAULT_FALSE_POSITIVE_RATE = 0.001` 决定位向量密度，`REBUILD_STALE_RATIO = 0.3` 决定何时因幽灵条目过多而重建，`BLOOM_FILTER_SEED` 决定哈希函数的固定种子。位向量密度在创建时按 `expected_items` 算出来，之后不随条目增长而变——这也是 `needs_rebuild` 用 `total > capacity` 作为重建条件的原因：一旦实际条目超过定容，假阳性率就会突破最初承诺的 0.1%。固定 seed 保证序列化前后哈希一致；若换成随机 seed，反序列化后的位向量将完全对不上查询 key。把这三个常量放在一起看，就能理解这个过滤器的质量控制是「建时定精度、运行时看计数、超阈值重建」三段式。

<figure class="wiki-viz" data-viz="chroma-bfm-struct-layout" data-kind="struct-layout" data-title="BloomFilterRepr 与 BloomFilterManagerInner 的字段排布"></figure>

## 怎么实现的

### 第一步：配置期建立 scope

`try_from_config` 接收 `(BloomFilterManagerConfig, Storage)` 元组。它先 `chroma_cache::from_config(&manager_config.cache_config)` 建缓存，然后解析 `enabled_collection_ids`：空列表 → `BloomFilterScope::None`；单元素且 `eq_ignore_ascii_case("all")` → `All`；否则逐个 `Uuid::parse_str`，把解析出的 `CollectionUuid` 收进 `HashSet`，装进 `Some`。UUID 解析失败返回 `BloomFilterError::InvalidConfig("invalid collection UUID: ...")`，配置期就失败，不会等到运行期才发现。

worker 的 `WorkerServer::try_from_config` 调 `BloomFilterManager::try_from_config`，把结果存进 `bloom_filter_manager: Option<BloomFilterManager>`。compaction manager 也各自构造一个。因为 manager 可廉价 clone，多个组件共享缓存——同一份过滤器在 worker 进程里最多缓存一份。

### 第二步：compaction 期生成过滤器

`RecordSegmentWriterShard` 在写记录段时维护一个 `bloom_filter: BloomFilter<str>`。新段第一次写时如果 manager 有现成过滤器，走 `maybe_rebuild_bloom_filter`：先 `needs_rebuild` 判断，不需要就复用；需要就用 reader 的 `get_user_id_stream` 重建。注意 `get_user_id_stream` 读的是轻量的 `id_to_user_id` blockfile，而不是完整 `id_to_data`，避免加载 embedding、metadata 和 document——这是重建路径上的一个重要优化。

materialized log 应用时，新增 user id 调 `insert`，删除调 `mark_deleted`，两个计数器随写操作推进。段刷盘时 `into_bytes` 序列化、`commit` 写存储、路径以 `USER_ID_BLOOM_FILTER` 类型登记进 flush 请求的 `flushed_files`。这正是 GC 侧 `list_files_at_version` 把该类型当单个扁平文件直接收下的原因——它不需要像稀疏索引那样展开成块。

### 第三步：查询期加载

`RecordSegmentReaderShard::from_segment` 从 `segment.file_path.get(USER_ID_BLOOM_FILTER)` 拿到路径，存进 `bloom_filter_path`。查询时 `load_bloom_filter(plan.use_bloom_filter)` 通过 `OnceCell::get_or_try_init`：若 manager 与 path 都在，调 `manager.get(path, allow_storage_fetch)`，把 `Ok(bf)` 变成 `Ok(Some(bf))`，任何错误变成 `Err(())`。`OnceCell` 的语义是「只尝试一次」——若第一次因 `CacheMiss` 失败，后续也不会重试。这是一个容易踩的点：同一个 reader 上先做一次不允许取存储的点查失败后，再做允许取存储的点查不会重新加载。

### 第四步：contains 提前返回

三个调用点的形态高度一致：`get_offset_id_for_user_id` 在布隆否定时返回 `Ok(None)`；`data_exists_for_user_id` 返回 `Ok(false)`；`load_user_id_to_id` 把 key 列表过滤后只加载通过的。共同点是它们都不把「布隆否定」当成错误——这是布隆过滤器的语义决定的：`false` 是确定的「不存在」，`true` 才需要进一步验证。因此预检只可能把「确实不存在」的请求提前结束，不会把「存在」的请求误判掉。

### 第五步：日志分批的阈值闸门

`partition_logs_to_shard` 在 `num_shards <= 1` 时直接返回原日志，完全不用布隆。多分片时才构造 `RecordSegmentReaderOptions { use_bloom_filter: mgr.is_some_and(|m| logs.len() >= m.storage_fetch_threshold()) }`。阈值默认 100，所以小批量日志分片不会为了几瓦个 key 去取过滤器——取过滤器是一次存储 IO，而直接查 blockfile 在小批量时反而更便宜。源码注释把这条规则称为与 query path filter / count operators 一致，说明这是团队层面的统一策略，不是某个算子的临时优化。

### 第六步：重建时机

`needs_rebuild` 的两个条件都基于 `live_count` 与 `stale_count` 快照，而不是精确位向量状态。这意味着：

- 删除 1000 个 key 后，若 `stale/(live+stale)` 仍未超过 0.3，过滤器继续使用，假阳性率略有上升但结果仍正确；
- 插入量超过 `capacity` 时触发重建，因为位向量已饱和，假阳性率会明显恶化；
- 两个计数器用 `Relaxed` 排序，并发下可能短暂读到不一致的组合，但只影响「要不要重建」的时机，不影响 `contains` 的正确性。

`maybe_rebuild_bloom_filter` 在需要重建时把新容量设为 `max(count * 2, 100_000)`，留一倍余量，避免刚重建完又立刻越界。

### 第七步：为什么清单里的「层副本」说法要改

清单把三张图的 why 都写成「让读者看到 BloomFilterManager 生成过滤器与查询时命中的判定点……」，并让 layer-graph 表达「同一份 BloomFilterManager 在各层上的副本」。源码里的实际分层不是「Manager 在各层各存一份」，而是**同一个过滤器在三个载体上各有一份 representation**：manager 的 cache 里是深拷贝、对象存储里是 bincode 字节、reader 的 OnceCell 里是 manager 返回的 clone。`BloomFilterManager` 自身只有一个 `Arc<Inner>`，所有组件共享它。因此 layer-graph 画的是「同一 id 的过滤器在三层各一份」，而不是「多个 Manager 实例」——后者不符合源码。

## 一次操作里数据怎么变

设一个集合的 `enabled_collection_ids = ["all"]`，`storage_fetch_threshold = 100`，段里已有 3 个 user_id：`u1`、`u2`、`u3`，现在一批日志要查 `u2`、`u9`、`u3`、`u7`（其中 `u9`、`u7` 不存在）。

| 步 | 动作 | `live_count` | `stale_count` | cache | 结果 |
|---|---|---|---|---|---|
| 0 | 段刷盘，`commit` 过滤器 | 3 | 0 | 有 bf（深拷贝） | 路径 `bloom_filter/{uuid}` 写入存储 |
| 1 | reader 首次 `load_bloom_filter(true)` | 3 | 0 | cache 命中 | OnceCell 装入 clone |
| 2 | `contains("u2")` = true | 3 | 0 | 不变 | 继续 `user_id_to_id.get` → 命中 |
| 3 | `contains("u9")` = false | 3 | 0 | 不变 | 直接 `None`，不读 blockfile |
| 4 | `contains("u3")` = true | 3 | 0 | 不变 | 继续查 → 命中 |
| 5 | `contains("u7")` = true（假阳性） | 3 | 0 | 不变 | 继续查 → `None`，这一次白查 |
| 6 | 删除 `u2`：`mark_deleted` | 2 | 1 | 深拷贝不变 | 幽灵位仍在，假阳性率略升 |
| 7 | `needs_rebuild`：1/3 = 0.33 > 0.3 | 2 | 1 | 待重建 | 下次写入重建过滤器 |

第 5 步是布隆过滤器的固有代价：`contains` 返回 `true` 只表示「可能存在」，所以 `u7` 仍要走一次完整的 blockfile 点查才知道不存在。预检省掉的是第 3 步那种真阴性的查询——在真实负载里不存在 key 往往占多数，所以收益仍然很大。有意思的是第 5 步和第 3 步都存在 480 个「不存在」的 key，但它们被分成了两类：真阴性由位向量直接否掉，零成本；假阳性则穿透到稀疏索引，付出完整 IO。0.1% 的假阳性率意味着每 1000 个不存在的 key 里大约有 1 个会漏到下游——批越大，这个穿透的绝对数量越可观，但相比全量点查仍是三个数量级的节省。

### 缓存未命中的两条路径

若第 1 步 cache 未命中：`allow_storage_fetch = true` 时走 `storage.fetch`，P0 优先级并行拉取，反序列化后深拷贝插入 cache，再返回给 reader；`allow_storage_fetch = false` 时返回 `CacheMiss`，reader 把它吞成 `Err(())`，OnceCell 记住「无过滤器」，此后所有 key 都直接走 blockfile。**OnceCell 只尝试一次**意味着这个降级是永久的（对该 reader 实例而言），直到 reader 被重建。

### 批大小阈值的实际效果

`partition_logs_to_shard` 里 `logs.len() >= 100` 才把 `use_bloom_filter` 置 true。若一批只有 99 条日志，`RecordSegmentReaderOptions.use_bloom_filter = false`，`load_bloom_filter(false)` 在 cache 未命中时直接降级——哪怕 manager 存在、scope 允许，也不会为了 99 个 key 去取过滤器。这是一条用成本模型定出来的硬阈值，不是精确计算「取过滤器 IO 成本 vs 99 次点查成本」的结果。

值得注意的是 `logs` 是 `Chunk<LogRecord>`，代码用的是 `logs.len()`（可见条数）而不是 `logs.total_len()`；而后续 `visibility` 向量按 `total_len()` 分配。也就是说阈值比较针对的是本次实际可见的日志条数，而不是包含隐藏条数的总量。构造函数把 log 过滤算子接在 fetch_log 之后，fetch_log 产出的日志已经过上游筛选——所以 100 这个阈值对应的是「进入本分片的可见日志」，排障时要看这一层的数据量而不是原始 WAL 体积。

## 关键取舍

### 取舍一：用固定 0.1% 假阳性率，而不是按集合可调

`BloomFilter::new` 用固定 `DEFAULT_FALSE_POSITIVE_RATE = 0.001` 与固定 seed 构建，调用方只能指定 `expected_items`。好处是配置面简单、序列化格式稳定；坏处是无法为超大集合换更低假阳性率（那需要更大位向量）。选择「固定精度、可变容量」换掉了「按集合调精度」的灵活性。

### 取舍二：删除走计数而不是位清除

布隆过滤器不支持删除，代码用 `stale_count` 追踪幽灵条目并在比例超过 0.3 时重建。好处是删除操作是 O(1) 的原子加，不阻塞查询；坏处是一段时间内假阳性率会悄悄升高，且计数是 Relaxed 的近似值。用「渐进式退化 + 阈值重建」换掉了「立即精确删除」。

### 取舍三：缓存键只取 UUID，不带前缀

`cache_key_from_path` 用 `rsplit('/').next()`，缓存键不含路径前缀。好处是键短、与 storage key 解耦；坏处是依赖 UUID 全局唯一这一约定。若未来出现不同前缀下相同 UUID 的过滤器，会错误共享缓存条目。这是典型的「用约定换简洁」。

### 取舍四：预检开关在配置层，阈值在算子层

`enabled_collection_ids` 决定 manager 是否存在（scope 三态），`storage_fetch_threshold` 决定单次调用是否愿意去存储取过滤器。两层分开的好处是：管理员可以全局开启能力，算子按批大小决定是否付出取过滤器的固定成本。代价是「为什么这个集合没用上布隆」要查两处配置——manager 是否传入，以及本批日志是否够大。

### 取舍五：OnceCell 只加载一次，失败也记住

`load_bloom_filter` 用 `OnceCell::get_or_try_init`，第一次失败后不再重试。好处是同一 reader 上 500 次点查只尝试一次加载；坏处是「先不允许取存储、后允许」的顺序会永久降级。选择把加载成本摊到整个 reader 生命周期，代价是失败状态也被缓存——这是个需要调用方注意的隐性契约。

## 边界与常见误解

**误解一：以为 `contains=true` 代表 key 一定存在。** 不代表。布隆过滤器只有真阴性保证：`false` 一定不存在，`true` 只是可能存在。假阳性时仍会走完整 blockfile 查询，结果由 `user_id_to_id.get` 决定。

**误解二：以为 `mark_deleted` 会从位向量里清掉 key。** 不会。它只增加 `stale_count` 并尝试把 `live_count` 减一，幽灵位仍留在过滤器里。重建由 `needs_rebuild` 的 0.3 阈值或容量越界触发，不是删除时立即发生。

**误解三：以为 `BloomFilterManager::get` 会检查集合是否在 scope 里。** 不会。`is_enabled_for_collection` 是独立方法，由调用方在装配时决定是否传入 manager。scope 为 `None` 的语义是「算子拿不到 manager」，而不是「get 会拒绝该集合」。

**误解四：以为缓存未命中会自动去存储取。** 取决于 `allow_storage_fetch`。为 `false` 时直接返回 `CacheMiss`；即便为 `true`，reader 里的 `OnceCell` 也可能已经记住了上一次失败，不会再触发加载。

**误解五：以为所有查询都会启用布隆。** 不会。`RecordSegmentReaderOptions.use_bloom_filter` 由调用方设置；`partition_logs_to_shard` 里批大小不足 `storage_fetch_threshold`（默认 100）时置 false，单分片时根本不构造该选项。

**误解六：以为布隆过滤器存在 version file 里。** 不存在。它作为 `USER_ID_BLOOM_FILTER` 类型的扁平文件路径登记在段的文件清单里；GC 的 `list_files_at_version` 对它直接收路径，不展开成块。它的内容在独立的 `bloom_filter/{uuid}` 文件里。

**误解七：以为 `fork` 会重建过滤器。** 不会。`fork(old_path)` 用 `get(old_path, true)` 拿深拷贝，只换 `id` 为新 UUID，位向量与计数器原样保留。新 id 保证写入新路径，内容则沿用源集合——这是分叉的正确起点。

**误解八：以为 `memory_size()` 是精确内存占用。** 它只算位向量字节加三个计数器大小，不含 `Arc` 开销、uuid 与其他元数据。`impl Weighted` 用它做缓存权重，是近似值。

**误解九：以为刷盘时写的是 `deep_clone()` 那份。** 不是。`commit` 把 `bf.deep_clone()` 插进 cache 留作后续查询用，真正被消费成 `BloomFilterFlusher` 写进存储的，是参数里那个原始 `bf`（`bf.into_bytes(...)` 按值消费）。两份内容相同但对象独立，所以后续对缓存副本的任何改动都不会影响已落盘的字节。`fork` 则相反——它把从 cache 取回的深拷贝换 id 后返回，交给调用方在下一轮 `commit` 里写新路径。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/segment/src/bloom_filter.rs` | `BloomFilterManager` | 缓存、存储、scope 与阈值的共享门面 |
| `rust/segment/src/bloom_filter.rs` | `BloomFilterManagerInner` | 四个字段的共享状态 |
| `rust/segment/src/bloom_filter.rs` | `BloomFilterScope` | 启用范围三态：`None` / `All` / `Some(HashSet)` |
| `rust/segment/src/bloom_filter.rs` | `BloomFilter` | 位向量、live/stale 计数与 `contains` 判定 |
| `rust/segment/src/bloom_filter.rs` | `BloomFilterRepr` | bincode 序列化的六字段结构 |
| `rust/segment/src/bloom_filter.rs` | `BloomFilterFlusher` | `save()` 把字节写到存储路径 |
| `rust/segment/src/blockfile_record.rs` | `RecordSegmentReaderShard` | `load_bloom_filter` 与三处 `contains` 前置判定 |
| `rust/segment/src/blockfile_record.rs` | `RecordSegmentReaderOptions` | `use_bloom_filter` 开关的载体 |
| `rust/segment/src/blockfile_record.rs` | `partition_logs_to_shard` | 批大小阈值闸门 |
| `rust/worker/src/execution/operators/filter_logs_for_shard.rs` | `FilterLogsForShardOperator` | 把 manager 传入分片日志过滤算子 |
| `rust/worker/src/server.rs` | `bloom_filter_manager` | WorkerServer 持有的 manager 实例 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)：`rust/segment/src/bloom_filter.rs` 与 `rust/segment/src/blockfile_record.rs` 是本文全部符号的出处。
- [Bloom filter 原理与假阳性](https://en.wikipedia.org/wiki/Bloom_filter)：真阴性保证、假阳性率与容量/哈希函数个数的关系。
- [fastbloom crate 文档](https://docs.rs/fastbloom/latest/fastbloom/)：`AtomicBloomFilter` 的 `with_false_pos`、`seed`、`expected_items` 与并发插入语义。
- [bincode 序列化格式](https://docs.rs/bincode/latest/bincode/)：`BloomFilterRepr` 使用的紧凑二进制编码。

## 与主核 / AI 的关系

主核的索引层用 B-tree 精确判定 key 是否存在，Chroma 用布隆过滤器先做概率预检、把明显的否定挡在 blockfile IO 之前。五条工程启示：

1. **预检要放在最贵的 IO 之前。** `contains=false` 直接返回，省下的是整段 blockfile 读取。给 agent 设计查询路径时，先问「哪一步最贵」，再把最便宜的否定检查放在它前面。
2. **概率结构要写清保证的边界。** `false` 一定不存在、`true` 可能存在——把这条语义写进调用点的注释，才能避免把 `true` 当成「查到了」。
3. **删除代价要显性化。** 用 `stale_count` 追踪幽灵条目、用 0.3 阈值触发重建，把「不能删除」这一限制变成可观测的计数器。给 agent 设计近似结构时，退化指标必须能读到。
4. **加载失败也是状态。** `OnceCell` 记住失败，避免反复重试，但也固化了降级。设计缓存门面时要明确「失败是否被缓存」，否则调用顺序会悄悄改变行为。
5. **固定成本要用阈值摊薄。** `storage_fetch_threshold = 100` 把取过滤器的固定 IO 成本摊到一批日志上。给 agent 写批量算子时，阈值应来自成本模型，而不是拍脑袋的整数。
