---
project: chroma
feature: hnsw-provider-build-load
title: HnswIndexProvider 构建与加载：缓存、四文件与建图/加载分叉
page_type: feature
schema_version: 2
refs:
  - path: rust/index/src/hnsw_provider.rs
    symbols: [HnswIndexProvider, HnswIndexRef, DistributedHnswInner, HnswIndexFlusher, FILES, format_key, fetch_hnsw_segment, build_hnsw_data_from_buffers, create, open, fork, commit, flush_from_memory]
  - path: rust/segment/src/distributed_hnsw.rs
    symbols: [DistributedHNSWSegmentWriter, DistributedHNSWSegmentReader, from_segment, apply_materialized_log_chunk, query, index_uuid]
  - path: rust/index/src/hnsw.rs
    symbols: [HnswIndex, load_from_hnsw_data, init, query, resize, len_with_deleted, serialize_to_hnsw_data]
---

# HnswIndexProvider 构建与加载：缓存、四文件与建图/加载分叉

## 先讲个场景

你在 chroma 里写入一批向量，worker  compaction 把它们烘成一张 HNSW 图，四个 `.bin` 文件落到对象存储。下一次查询来了，段里带着这批文件，系统要从文件里把图恢复出来；再下一次又有新数据，compaction 要在已有的图上继续加。三种情形看着都是"拿一张图"，但源码里走的是三条不同的路：`create` 建一张空图，`open` 从文件加载旧图，`fork` 从文件加载后换一个新 id。

更让人困惑的是缓存。`HnswIndexProvider` 里有一层 `Cache<CollectionUuid, HnswIndexRef>`，键是集合 ID，不是索引 ID。同一个集合里，compaction 前后的图有不同 `IndexUuid`，缓存里却只能放一个条目。源码注释坦白写着这是"hacky"的：一个在途查询拿到的旧版本 v1，可能把刚建好的 v2 从缓存里挤出去。读这段代码之前，你得先把"一个集合一张图"和"图有版本号"这两件事分开。

第三个卡点是"建图和加载共用同一个提供者"。`HnswIndexProvider` 同时提供 `create`、`fork`、`open`、`flush`、`commit`，写路径和查询路径都握着它的克隆。它凭什么既能建图又能加载？答案是它其实不碰算法——`HnswIndex::init` 与 `HnswIndex::load_from_hnsw_data` 才做真正的建图/反序列化，provider 只负责"要不要建/加载、从哪拿字节、放哪个缓存槽、谁来同步并发"。

这一页要把这三个入口的分支条件、四文件的装配方式、双重检查锁的并发去重、以及缓存键选择带来的版本窗口讲清。你会看到 provider 本身代码不多，但每一个字段都为"对象存储优先 + 多 worker 并发"这个大前提服务。

## 一句话职责

`HnswIndexProvider` 持有集合级索引缓存、对象存储句柄和按索引 id 分区的写锁，对外提供 `create`（建空图）、`fork`（加载已有文件并换 id）、`open`（加载已有文件并保留 id）三条入口，把"从哪里得到一张图"的决策与"图内部怎么建"隔离开，并统一负责把内存图序列化成四个 hnswlib 文件上传。

## 机制是什么

### 它解决什么

**一、把"建"与"加载"收在同一个门面后面。** 调用方 `DistributedHNSWSegmentWriter::from_segment` 与 `DistributedHNSWSegmentReader::from_segment` 都拿到一个 `HnswIndexProvider`，前者按 `segment.file_path` 是否为空决定 `fork` 还是 `create`，后者按同一条件决定 `open` 还是报 `Uninitialized`。provider 让调用方不必知道 hnswlib 的文件格式，也不必知道缓存键是什么。

**二、把 S3 字节流变成可查询的图。** `fetch_hnsw_segment` 用 `FILES` 数组拼出四个 key，经 `storage.fetch_batch` 并行拉取，回调里 `build_hnsw_data_from_buffers` 把四个 buffer 装配成 `hnswlib::HnswData`，再交给 `HnswIndex::load_from_hnsw_data` 反序列化。provider 知道文件名的硬编码顺序——源码注释直说这是"strong coupling"，但为了知道该读哪些文件只能这么写。

**三、用缓存省掉重复加载。** `get` 先看 `cache.get(cache_key)`，命中还要比对 `hnsw_index.id` 与请求的 `index_id`，一致才返回。查询热点集合时图已在内存，不必每次都走一遍 S3 拉取与反序列化。

**四、用写锁保护建图。** `create` 里有 `write_mutex.lock(&id).await`，注释说明 HNSW 初始化不是线程安全的，并发 create 同一张图会得到损坏的索引；锁是按 `IndexUuid` 分区的 `AysncPartitionedMutex`，允许不同集合并发建图。

### 它不解决什么

**不做图算法。** `HnswIndex` 才是 hnswlib 的薄封装，`init`、`add`、`delete`、`query`、`serialize_to_hnsw_data` 都在那里。provider 从不直接调 hnswlib 的建图函数。

**不保证缓存里是最新版本。** `CacheKey = CollectionUuid`，一个集合只有一个槽。源码注释列了 v1→v2→v1 的回放场景：在途查询可能让旧图挤掉新图。要彻底解决得等版本号贯穿全系统，或做引用计数归零后的延迟淘汰。

**不决定参数。** `m`、`ef_construction`、`ef_search` 由调用方从 `InternalHnswConfiguration` 取出后传入 `create`；provider 不读配置、不校验范围。

**不做持久化提交。** `commit` 直接返回 `Ok(())`，注释说"直接 HNSW，每次写已经改了内存索引，不需要 commit"。真正落盘在 `flush`。

### 上下游是谁

- **上游**：`DistributedHNSWSegmentWriter::from_segment` 与 `DistributedHNSWSegmentReader::from_segment` 从集合 schema 取出 HNSW 配置，按 `segment.file_path` 分派到 provider 的三个入口；`Configurable` 实现从 `HnswProviderConfig` 与 `Storage` 构造 provider。
- **中间**：provider 的三个字段——缓存、存储、分区写锁；四个 `FILES` 常量；`HnswIndexRef` 里的 `DistributedHnswInner`。
- **下游**：`HnswIndex::init` 建空图、`HnswIndex::load_from_hnsw_data` 从 buffer 恢复、`HnswIndex::serialize_to_hnsw_data` 吐出四个 buffer，`Storage::fetch_batch` 与 `Storage::put_bytes` 负责对象存储往返。

## 数据结构长什么样

### HnswIndexProvider 的三个字段

```
#[derive(Clone)]
pub struct HnswIndexProvider {
    cache: Arc<dyn Cache<CollectionUuid, HnswIndexRef>>,
    storage: Storage,
    pub write_mutex: AysncPartitionedMutex<IndexUuid>,
}
```

三个字段各管一件事。`cache` 是 `Arc<dyn Cache<...>>`，`Clone` 出来的 provider 共享同一份缓存——这是"多 worker 看到同一张图"的基础。`storage` 是对象存储抽象，可以是 S3，也可以是本地 `LocalStorage`（测试里用后者）。`write_mutex` 是公开的分区异步锁，按 `IndexUuid` 取锁槽，粒度是"一张图一把锁"，不会把不同集合的建图串成一条。

`new(storage, cache, permitted_parallelism)` 把 `Box<dyn Cache>` 转成 `Arc`，再用 `AysncPartitionedMutex::with_parallelism(permitted_parallelism, ())` 建锁池。并行度来自配置，不在 provider 里硬编码。

### HnswIndexRef 与 DistributedHnswInner

```
#[derive(Clone)]
pub struct HnswIndexRef {
    pub inner: Arc<RwLock<DistributedHnswInner>>,
}

pub struct DistributedHnswInner {
    pub hnsw_index: HnswIndex,
    pub prefix_path: String,
}
```

`HnswIndexRef` 只是一层 `Arc<RwLock<...>>`，克隆很便宜。`inner` 里除了图本身还带 `prefix_path`——对象存储键的前缀，flush 时靠它拼出文件路径。`commit` 之后的 writer 持有一个 `HnswIndexRef`，`flush` 时先读锁取出 `(hnsw_index.id, prefix_path.clone())` 再调 provider，避免在持锁期间做异步 IO。

`Weighted` 实现给缓存算权重：空图算 1，非空图按 `len() * size_of::<f32>() * dimensionality()` 算字节数，再除以 MB；不足 1 MB 也算 1。这是缓存淘汰策略的输入，不是图本身的内存占用——只算向量部分，不含邻接表。

### FILES 四文件与 format_key

```
pub const FILES: [&str; 4] = [
    "header.bin",
    "data_level0.bin",
    "length.bin",
    "link_lists.bin",
];
```

`format_key(prefix_path, id, file)` 在 legacy 集合里 `prefix_path` 为空时返回 `hnsw/{id}/{file}`，否则返回 `{prefix_path}/hnsw/{id}/{file}`。四个文件按固定顺序对应 hnswlib 的 header、第零层数据、每层长度、邻接表。顺序不能乱：`build_hnsw_data_from_buffers` 按下标把 buffer 喂给 builder，`header_buffer` 取 `[0]`、`data_level0_buffer` 取 `[1]`、`length_buffer` 取 `[2]`、`link_list_buffer` 取 `[3]`。

<figure class="wiki-viz" data-viz="chroma-hnp-struct-layout" data-kind="struct-layout" data-title="HnswIndexProvider 的字段排布：缓存、存储、分区写锁与四文件键的拼装"></figure>

### HnswIndexFlusher

```
pub struct HnswIndexFlusher {
    pub provider: HnswIndexProvider,
    pub prefix_path: String,
    pub index_id: IndexUuid,
    pub hnsw_index: HnswIndexRef,
    pub cmek: Option<Cmek>,
}
```

这是 flush 任务携带的上下文：provider、路径前缀、索引 id、图引用，以及可选的 CMEK（客户托管加密密钥）。把这几个值打成一个结构，是为了让后台 flush 任务能独立持有全部信息，不必再回查 segment。`cmek` 在 `flush_from_memory` 里通过 `PutOptions::with_cmek` 传给存储层，说明 chroma 把加密责任推给了对象存储适配层。

### 三个错误类型

`HnswIndexProviderOpenError` 有 `FileError`、`IndexLoadError`、`CleanupError`、`IndexLoadTaskError` 四个变体，其中 `IndexLoadTaskError(String)` 是 `spawn_blocking` 的任务本身失败（不是图加载失败）。`HnswIndexProviderForkError` 少一个 `CleanupError`，但多了从 `OpenError` 的转换——`CleanupError` 被折进 `IndexLoadError`。`HnswIndexProviderCreateError` 只有 `FileError`、`HnswConfigError`、`IndexInitError` 三个，因为建图不读文件。`code()` 映射里，`FileError` 与 `IndexLoadTaskError` 都是 `Internal`，`IndexLoadError` 透传内部错误码，`CleanupError` 也是 `Internal`。`From<HnswIndexProviderOpenError> for HnswIndexProviderForkError` 逐个变体转换，其中 `CleanupError` 没有直接对应项，被包进 `IndexLoadError`；这也是 fork 错误类型里看不到清理错误的原因。

### Weighted 权重的真实含义

缓存条目 `HnswIndexRef` 实现了 `chroma_cache::Weighted`。`weight()` 先拿读锁，空图直接返回 1；非空时按 `len() * size_of::<f32>() * dimensionality()` 估字节数，再整除 1024×1024 换成 MB，MB 为 0 时仍返回 1。这个数只覆盖第零层与上层共有的向量数据，不含邻接表 `link_lists`、长度数组与 header，也不含 Rust 对象的指针开销。所以它既不是进程的真实驻留内存，也不是对象存储上的文件大小，而只是缓存做 LRU/权重淘汰时用的一个相对量级——读代码时别把它当容量规划的精确依据。

三个错误类型与权重实现合起来说明一件事：provider 自己不产生数据，它只是把存储错误、任务调度错误、图加载错误分类后向上抛，并告诉缓存"这张图大概占多少"。真正的内容在 `HnswIndex` 里。

## 怎么实现的

### 第一步：Configurable 把配置变成 provider

`try_from_config` 接收 `(HnswProviderConfig, Storage)` 元组。它先从 `hnsw_config.hnsw_cache_config` 调 `chroma_cache::from_config` 造出缓存，再调 `Self::new(storage.clone(), cache, hnsw_config.permitted_parallelism)`。注意 `Storage` 被克隆了一份——`From` 实现消费的是元组里的 `storage`，但对象存储句柄本身是廉价克隆。

这一步是 provider 唯一的配置入口：缓存容量策略与建图并行度都由外部配置决定，provider 自己不提供默认值。`Registry` 参数被忽略，说明它不依赖全局注册表。

### 第二步：get 先查缓存再核对 id

`get(&index_id, &cache_key)` 做两件事：`self.cache.get(cache_key).await.ok().flatten()` 拿缓存条目，再读锁取出 `hnsw_index.id` 与请求的 `index_id` 比对。命中且 id 相同返回克隆，id 不同或缓存未命中都返回 `None`。

这个"键是集合、值里带索引 id"的设计是理解后续所有分支的钥匙。缓存键只保证"这个集合有张图"，id 比对才保证"是我要的那张图"。所以 `get` 返回 `None` 有两种语义：缓存里没有该集合，或有该集合但是旧图。调用方不区分这两种情况，都走加载路径。

### 第三步：create 建空图并拿分区写锁

`create(cache_key, m, ef_construction, ef_search, dimensionality, distance_function, prefix_path)` 先生成 `IndexUuid(Uuid::new_v4())`，再造 `IndexConfig::new(dimensionality, distance_function)`。接着 `self.write_mutex.lock(&id).await` 拿新 id 对应的锁槽——因为 id 是新建的，这把锁实际上只防止"极小的 UUID 碰撞"和同 id 的重复 create；注释更强调 HNSW 初始化不是线程安全的，不能并发调用。

`HnswIndexConfig::new_ephemeral(m, ef_construction, ef_search)` 造内部配置，然后 `HnswIndex::init(&index_config, Some(&hnsw_config), id)` 真正建图。建完包装成 `HnswIndexRef`，`self.cache.insert(*cache_key, index.clone()).await` 塞进缓存。create 里还调了一次 `self.get(&id, cache_key).await`——新 id 理论上不可能命中，这更像是和 fork/open 复制粘贴留下的防御性检查。

### 第四步：fork 从已有文件加载并换新 id

`fork(source_id, cache_key, dimensionality, distance_function, ef_search, prefix_path)` 第一件事是 `let new_id = IndexUuid(Uuid::new_v4())`——它加载源图的内容，但给结果一个新 id。这让派生出的索引与源索引在缓存和文件命名上互不冲突。

它先 `self.get(&new_id, cache_key).await`，命中就直接返回。未命中则 `fetch_hnsw_segment(source_id, prefix_path).await` 从源 id 的文件拉字节。拉完之后再做一次 `self.get(&new_id, cache_key).await` 双重检查——因为 S3 拉取期间别的线程可能已经完成 fork 并插入缓存。

加载在 `tokio::task::spawn_blocking` 里执行，闭包捕获 `hnsw_data_clone`、`index_config_clone`、`new_id`，调 `HnswIndex::load_from_hnsw_data(hnsw_data_clone.as_ref(), &index_config_clone, ef_search, new_id)`。任务失败映射成 `IndexLoadTaskError`，图加载失败映射成 `IndexLoadError`。最后包装 `HnswIndexRef`、插入缓存、返回。

### 第五步：open 加载已有文件并保留 id

`open(id, cache_key, dimensionality, distance_function, ef_search, prefix_path)` 与 fork 几乎一样，差别只在 id：它用传入的 `id` 而不是新建 id，所以加载出来的图仍叫原来的名字。源码注释把这段叫"double checked locking pattern"——常见情形下缓存命中就不拿异步锁，避免每次查询都串行。

流程是：`IndexConfig::new` → `self.get(id, cache_key).await` → 命中返回 → 未命中拉 `fetch_hnsw_segment(id, prefix_path)` → 再 `get` 一次 → 仍未命中就 `spawn_blocking` 加载 → 插入缓存 → 返回。与 fork 相同的双重检查、相同的 blocking 线程、相同的错误映射。

open 只接 `ef_search`，不接 `m` 与 `ef_construction`：图结构已经在文件里，加载期唯一可调的是搜索宽度。`load_from_hnsw_data` 先把 header 的维度与期望维度比对（`validate_header_dimension`），再调 hnswlib 的内存加载配置。

### 第六步：fetch_hnsw_segment 批量拉四个文件

`fetch_hnsw_segment(source_id, prefix_path)` 用 `FILES.iter().map(|s| Self::format_key(prefix_path, source_id, s))` 拼出四个 key，转成 `Vec<&str>`。它开一个 `tracing::trace_span!` 记录 index_id 与 prefix_path，然后调：

```
self.storage.fetch_batch(
    key_refs,
    GetOptions::new(StorageRequestPriority::P0).with_parallelism(),
    |bufs| async move {
        let hnsw_data = Self::build_hnsw_data_from_buffers(bufs)?;
        Ok(Arc::new(hnsw_data))
    },
)
.instrument(s3_fetch_span)
.await?
```

`StorageRequestPriority::P0` 是最高优先级——查询路径等不起，必须优先拉图文件。`with_parallelism()` 让四个文件并行 GET。回调拿到的是 `Vec<Result<Arc<Vec<u8>>, StorageError>>`，交给 `build_hnsw_data_from_buffers`。

### 第七步：build_hnsw_data_from_buffers 装配四缓冲

这个静态方法先检查 `bufs.len() != 4`，不等就返回 `CallbackError`，错误信息里带上实际数量。然后逐个 `wrapped.as_ref().map_err(...)` 把 `Result<Arc<Vec<u8>>, StorageError>` 展开成 `Vec<&Arc<Vec<u8>>>`——注意这里没复制字节，只是解引用取引用。

接着用 builder 模式装配：

```
hnswlib::HnswData::builder()
    .header_buffer(unwrapped_buffers[0].clone())
    .data_level0_buffer(unwrapped_buffers[1].clone())
    .length_buffer(unwrapped_buffers[2].clone())
    .link_list_buffer(unwrapped_buffers[3].clone())
    .build()
```

`build()` 返回 `Result<HnswData, HnswError>`，再映射成 `StorageError::CallbackError`。这一步把"文件字节"变成"hnswlib 认识的内存结构"，是 provider 最贴近平滑层的一处。

### 第八步：spawn_blocking 让加载不阻塞 tokio

`fork` 与 `open` 都把 `HnswIndex::load_from_hnsw_data` 放进 `tokio::task::spawn_blocking`。注释写得很直白：加载是 CPU 密集操作，直接在 async 线程里跑会阻塞 tokio runtime；这是个临时措施，理想情况是走 Component Runtime，但那是更大的重构。

闭包里先 `let _guard = span.enter()` 把当前 tracing span 带进 blocking 线程，保证日志上下文不断。`.await` 之后第一个 `map_err` 处理"任务 panic 或被取消"，第二个 `map_err` 处理"图加载返回错误"——两层错误不能混，前者说明调度出问题，后者说明数据有问题。

create 却不走 spawn_blocking，因为 `HnswIndex::init` 只是分配空图，不是 CPU 密集；而且它已经拿了写锁，注释明确"init 不是线程安全的"。

### 第九步：双重检查锁避免重复加载

fork 与 open 都有两次 `self.get`：拉文件之前一次、拉完之后一次。这叫双重检查——S3 拉取可能耗时几百毫秒，期间另一个查询可能已经加载完同一张图并插入缓存。如果不检查第二次，两个线程会各自反序列化一份图，后完成的还会覆盖先完成的缓存条目，浪费 CPU 与内存。

注意这里没有拿互斥锁，只靠缓存的 `get`/`insert` 原子性做去重。两个线程可能都通过双重检查、都去加载——这是"best effort"去重，不是严格单例。源码接受这个代价，因为重复加载比串行等待更划算。

### 第十步：flush 序列化并上传四文件

`flush(prefix_path, id, hnsw_index, cmek)` 直接转发到 `flush_from_memory`。后者先读锁 `hnsw_index.inner.read().hnsw_index.serialize_to_hnsw_data()` 拿到 `HnswData`，再取出四个 buffer 组成 `Vec`。`PutOptions::default().with_priority(P0)` 设置最高优先级，有 cmek 时再 `with_cmek`。

上传用 `FILES.iter().zip(buffers)` 把文件名与 buffer 配对，`map` 出四个 async 块，每个调 `storage.put_bytes(&key, buffer.to_vec(), options)`。这里 `buffer.to_vec()` 是一次真实拷贝——`HnswData` 里的 buffer 是共享引用，上传需要拥有字节。四个 future 用 `futures::future::try_join_all` 并发等待，任一失败整个 flush 返回 `StoragePutError`。

### 第十一步：commit 是空操作

`commit()` 直接 `Ok(())`，注释解释：用的是直接 HNSW，每次写都已改了内存索引，不需要额外 commit。`DistributedHNSWSegmentWriter::commit` 转发到 provider 的同名方法，因此写入路径里 commit 实际上什么都不做。真正的持久化发生在 `flush`，而 flush 之后 segment 的 `file_path` 才会被更新，后续查询才能通过 `open` 拿到这张图。

### 第十二步：open 比 fork 多一次缓存检查

把两个函数逐行对比会发现一处不对称：fork 只调两次 `get`——开头一次、fetch 之后一次；open 调三次——开头一次、进入 None 分支后立刻再查一次、fetch 之后再查一次。

open 的第二次 `get` 位于"第一次未命中"与"S3 拉取"之间，没有任何中间操作：

```
let index = self.get(id, cache_key).await;
match index {
    Some(index) => Ok(index),
    None => {
        if let Some(index) = self.get(id, cache_key).await {
            return Ok(index.clone());
        }
        let hnsw_data = self.fetch_hnsw_segment(id, prefix_path)...
```

这段代码看起来冗余，但结合"缓存键是集合、一个槽位可能被并发替换"的背景就能理解：第一次 `get` 与第二次 `get` 之间隔着一次异步边界，另一个任务可能刚好插入了目标 id 的图。重复检查让这种极短窗口内的并发加载被省掉。fork 没有这第二次检查，是因为它用的 `new_id` 是刚生成的 UUID，除了自己没人会用——其他任务不可能在那个窗口里插入同一个新 id。

这个差异说明一份看似复制粘贴的代码里，哪些检查是必要的、哪些只是防守，要按 id 的共享程度分别判断。

### 第十三步：create 的写锁粒度与 init 的线程安全

`create` 里 `self.write_mutex.lock(&id).await` 拿的是 `IndexUuid` 分区锁。因为 id 是 `Uuid::new_v4()`  freshly 生成的，同一进程内几乎不可能有两个 create 竞争同一个锁槽——那这把锁防的是什么？

注释给了答案：HNSW 初始化不是线程安全的，不能从多个线程同时调用。锁的意义不在"同一个 id 被并发 create"，而在"任何时刻只有有限个 init 在跑"——`AysncPartitionedMutex::with_parallelism(permitted_parallelism, ())` 把锁槽数量限制成配置里的并行度，超出并行度的 create 会在不同 id 上等待，从而给 `hnswlib::HnswIndex::init` 提供一个事实上的并发上限。这与 `fork`/`open` 把加载丢进 `spawn_blocking` 是同一类保护：建图与加载都是 CPU/内存密集且不完全线程安全的操作，provider 必须自己设闸。

真正写入图的 `add`/`delete` 不受这把锁保护，它们靠 `HnswIndexRef.inner` 的 `RwLock`：写入路径用 `upgradable_read()` 判断容量，必要时 `with_upgraded` 扩容，再拿读锁 `add`；查询路径只用读锁。所以锁体系是分层的——create 的分区锁管建图，inner 的 RwLock 管单图读写，两者作用域完全不同。

### 第十四步：错误码映射传递了什么信息

三个错误类型都实现 `ChromaError::code()`，映射规则值得单独读一遍。`HnswIndexProviderOpenError::FileError` 与 `IndexLoadTaskError` 都是 `Internal`——前者是对象存储读取失败，后者是 blocking 任务本身失败（panic 或取消），二者都不是用户能修正的输入，所以统一给 Internal。`CleanupError` 也是 Internal。`IndexLoadError(e)` 则透传 `e.code()`——因为图反序列化错误里可能包含 `DataLoss`（header 维度不符）这类需要区别对待的码。

`HnswIndexProviderCreateError::HnswConfigError(e)` 透传配置的 `InvalidArgument`，`IndexInitError(e)` 透传 init 内部错误。`From<OpenError> for ForkError` 把 `CleanupError` 折进 `IndexLoadError`，是因为 fork 语义里没有独立的清理阶段——它不写临时文件，也就不需要清理。错误类型的形状因此反过来印证了两条路径的差异：open 曾经有清理步骤，fork 没有。

调用方 `DistributedHNSWSegmentFromSegmentError` 把这三个 provider 错误原样包成变体，`code()` 再透传一层。所以一次图加载失败从 hnswlib 到前端，错误码链条是完整的，不会因为多层包装而丢失分类信息。

### 第十五步：存储优先级与并行读取选项

`fetch_hnsw_segment` 用 `GetOptions::new(StorageRequestPriority::P0).with_parallelism()` 构造读取选项，`flush_from_memory` 用 `PutOptions::default().with_priority(StorageRequestPriority::P0)` 构造写入选项。两边都把 HNSW 文件流量钉在 P0 最高优先级——查询路径等不起图文件，图文件读取延迟直接叠到用户查询延迟上。`with_parallelism()` 让 `fetch_batch` 对四个 key 并行发起 GET，而不是串行拉完 header 再拉 level0；四个 buffer 到齐后才进回调统一装配。

这个设计把"四文件强耦合"的代价压到最低：格式上必须四个文件成套，传输上却不必排队。`build_hnsw_data_from_buffers` 之所以要求 `bufs.len() == 4`，正是因为回调只在四路都成功时被调用——少一个文件就返回 `CallbackError`，不会拼出半张图交给 hnswlib。

### 第十六步：Debug 实现暴露了什么、隐藏了什么

`HnswIndexRef` 与 `HnswIndexProvider` 都手写了 `Debug`。前者输出 `id` 与 `dimensionality` 两个字段后调 `finish_non_exhaustive()`，后者更极端，只输出结构体名就 `finish_non_exhaustive()`。这样做有两个原因：一是 `hnswlib::HnswIndex` 内部没有实现 `Debug`，直接 derive 编译不过；二是缓存里的图对象体积巨大、又藏在 `Arc<RwLock<...>>` 里，完整打印既昂贵又会在日志里泄露大量无意义数据。

`finish_non_exhaustive()` 告诉读日志的人"还有字段没显示"，避免把两字段输出误认为完整状态。排查缓存命中问题时，日志里能看到的只有 id 与维度——这恰好是 `get` 做命中判定用的两个量，说明作者把调试信息收敛到了"足以判断缓存是否命中"的最小集合。要看到 `prefix_path` 或图内容，只能回到代码里读 `DistributedHnswInner`，不能指望日志。

<figure class="wiki-viz" data-viz="chroma-hnp-tree-ops" data-kind="tree-ops" data-title="HnswIndexProvider 上 create/fork/open 沿缓存与文件逐层推进的遍历过程"></figure>

<figure class="wiki-viz" data-viz="chroma-hnp-flow-chart" data-kind="flow-chart" data-title="从段文件是否为空出发的建图与加载分叉，以及并发命中缓存时的返回分支"></figure>

## 一次操作里数据怎么变

拿一次"compaction 后第一次查询"的操作看状态流转。起点：集合已有一张旧图，四个文件在对象存储；一个新段刚写完，缓存为空。

| 步 | 经过什么 | 产生的状态变化 | 谁持有值 |
|---|---|---|---|
| 1 | writer `from_segment` 见 `segment.file_path` 非空 | 走 fork 分支，解析出源 `index_uuid` 与 `prefix_path` | `DistributedHNSWSegmentWriter` |
| 2 | provider `fork` 生成 `new_id` | 一个未使用的 `IndexUuid` 被占用 | 局部变量 |
| 3 | `get(new_id, cache_key)` | 未命中（新 id） | 缓存无变化 |
| 4 | `fetch_hnsw_segment(source_id, ...)` | 四个文件字节进入内存，装配成 `HnswData` | `Arc<HnswData>` |
| 5 | 第二次 `get(new_id, cache_key)` | 仍未命中（假设无并发） | 缓存无变化 |
| 6 | `spawn_blocking` 里 `load_from_hnsw_data` | 图反序列化，id 设为 `new_id` | `HnswIndex` |
| 7 | 包装 `HnswIndexRef` 并 `cache.insert` | 缓存槽位装上派生图 | `Cache<CollectionUuid, ...>` |
| 8 | 查询侧 reader `from_segment` 调 `open(id, ...)` | `get(id, cache_key)` 命中但 id 不匹配（缓存里是 `new_id`） | 返回 `None` |
| 9 | `fetch_hnsw_segment(id, ...)` + `load_from_hnsw_data` | 又加载一份，id 保持原值 | 新 `HnswIndexRef` |
| 10 | `cache.insert` 覆盖 | 缓存槽位换成原 id 的图 | 缓存最终状态 |

这个轨迹暴露了一个真实存在的浪费：writer 的 fork 和随后 reader 的 open 会对同一批文件各加载一次，因为两次用的 id 不同，缓存命中判定失败。这不是 bug，而是"fork 换 id + 缓存键是集合"两个设计叠加的结果。要消掉这次重复，得让 writer 与 reader 共享同一个 id，或让缓存支持多版本。

**如果缓存里已有同 id 的图**，第 8 步会直接返回，跳过所有 S3 与反序列化——这是查询热路径的常见情形。此时 `HnswIndexProviderOpenError` 的四个变体一个都不会被构造，调用方拿到的是缓存里的 `Arc` 克隆，连读锁都没竞争几次。

**如果走 create 分支**（`segment.file_path` 为空），第 1 步就不同：provider 生成新 id、拿写锁、`new_ephemeral` + `init` 造空图、插缓存。随后 `apply_materialized_log_chunk` 遍历物化日志，对 AddNew/UpdateExisting/OverwriteExisting 三类记录先 hydrate 出 embedding，再检查 `len_with_deleted() + 1 > capacity()`，不足就 `resize(capacity * 2)` 翻倍，最后按 offset_id 调 `add`；DeleteExisting 走 `delete`。`commit` 什么都不做，`flush` 才把四个 buffer 用 `put_bytes` 上传，并返回 `HNSW_INDEX` → flush key 的映射写回 segment。这条写入链上，provider 只出现在建图、加锁与上传三处，单条向量增删都发生在 `HnswIndex` 内部。

回头看整条轨迹，状态在三类容器之间来回搬：对象存储上的四个文件、缓存槽里的 `HnswIndexRef`、调用方手里的 `Arc<RwLock<DistributedHnswInner>>`。每一步都只改变其中一个容器：拉取把文件字节变成 `HnswData`，加载把 `HnswData` 变成 `HnswIndex`，插入把 `HnswIndexRef` 交给缓存，flush 把内存图重新写回文件。理解"一次查询怎么拿到图"，其实就是理解这四类状态之间哪条边被走过、哪条边被缓存短路。

## 关键取舍

### 取舍一：缓存键用集合 ID，不用索引 ID

**拿到的是**：查询侧只需知道集合就能找到图，不必先解析 `segment.file_path` 里的 `IndexUuid`；provider 的调用面因此更简洁。

**付出的是**：一个集合只能缓存一张图，compaction 前后版本会互相挤占。源码注释列的 v1→v2→v1 回放场景说明这会导致"较新的图被较旧的图挤掉"。**用"调用简单"换掉了"版本正确性"**，并明确标注为待改进。

### 取舍二：双重检查锁而不是严格单例

**拿到的是**：S3 拉取期间不持锁，并发查询不串行；重复检查又能省掉大部分重复加载。

**付出的是**：两个线程可能都通过检查、都加载，后完成的覆盖先完成的。重复加载浪费 CPU 但不会破坏正确性——两张图内容一致，只是 id 可能不同。**用"best effort 去重"换掉了"严格只加载一次"**。

### 取舍三：四文件强耦合与固定顺序

**拿到的是**：读取路径简单，`FILES` 数组一拼就能批量 GET，builder 按固定下标装配，没有元数据索引文件要解析。

**付出的是**：hnswlib 改文件格式就得改 chroma 的常量和装配顺序；`build_hnsw_data_from_buffers` 硬编码了"必须有 4 个 buffer"。源码注释承认这是 strong coupling，只是没有更好的办法（要么让 C++ 返回文件清单，要么自己用 Rust 重实现 hnswlib）。**用"读取效率"换掉了"格式解耦"**。

### 取舍四：blocking 线程池隔离 CPU 密集加载

**拿到的是**：图反序列化不阻塞 tokio runtime，查询并发度不受加载影响。

**付出的是**：闭包要手动捕获 span、手动处理两层错误，异步与同步的边界变复杂；注释也承认这不是最终方案。**用"不阻塞"换掉了"调用链的整齐"**。

### 取舍五：commit 空操作，flush 才落盘

**拿到的是**：写入路径轻量，每条 `add` 直接改内存图，不需要事务式提交。

**付出的是**：flush 失败时写入已经改了内存图，没有回滚——只能靠重试 flush 或重建。cmek 选项也说明加密责任外包给存储层。**用"写路径简单"换掉了"原子提交语义"**。

## 边界与常见误解

**误解一：以为 `get` 命中就直接返回。** 它还要比对 `hnsw_index.id == *index_id`，缓存里是同集合的旧图时返回 `None`。

**误解二：以为 fork 与 open 只是名字不同。** fork 生成新 `IndexUuid`，open 保留传入 id；前者用于 writer 续写，后者用于 reader 查询。

**误解三：以为 `create` 会从已有文件恢复图。** 它只建空图，真正的字节恢复在 `load_from_hnsw_data`；`create` 用的是 `new_ephemeral`，没有 `persist_path`。

**误解四：以为 provider 自己会重试 S3 失败。** 它没有重试逻辑，`fetch_batch` 的错误直接映射成 `FileError(StorageError)` 向上抛。

**误解五：以为 `FILES` 顺序可以调整。** 不行，`build_hnsw_data_from_buffers` 按下标装配，`header.bin` 必须在 `[0]`。

**误解六：以为 `commit` 会写文件。** 它直接返回 `Ok(())`，写文件只发生在 `flush` / `flush_from_memory`。

**误解七：以为 `spawn_blocking` 只包了加载函数。** 它还负责把 tracing span 带进阻塞线程，并处理任务失败与图加载失败两层错误。

**误解八：以为缓存权重是图的完整内存占用。** `Weighted::weight` 只按向量字节数算，不含邻接表，空图与小于 1 MB 的图都算 1。

**误解九：以为 `format_key` 总是带前缀。** legacy 集合的 `prefix_path` 为空时返回 `hnsw/{id}/{file}`，没有前缀目录。

**误解十：以为双重检查锁保证只加载一次。** 没有互斥，两个线程可能都通过检查并各自加载；这是 best effort 去重。

**误解十一：以为 `open` 与 `fork` 的缓存检查次数相同。** open 在 fetch 前会多查一次缓存，fork 因为用的是新 UUID 只需查两次。

**误解十二：以为 create 的写锁只防同一 id 的并发创建。** 新 UUID 不会碰撞；锁配合分区并行度真正限制的是同时跑的 `init` 数量。

**误解十三：以为 provider 的错误在多层包装后会丢码。** 三个错误类型的 `code()` 都透传下层分类，一路到前端仍可区分 InvalidArgument 与 DataLoss。

**误解十四：以为 `Debug` 输出能看到缓存条目的完整内容。** `HnswIndexRef` 只打印 id 与维度，`HnswIndexProvider` 干脆只打印名字。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/index/src/hnsw_provider.rs` | `HnswIndexProvider` | 三字段门面，缓存/存储/分区写锁 |
| `rust/index/src/hnsw_provider.rs` | `FILES` / `format_key` | 四文件常量与对象存储键拼装 |
| `rust/index/src/hnsw_provider.rs` | `get` / `create` / `fork` / `open` | 三条入口与缓存命中判定 |
| `rust/index/src/hnsw_provider.rs` | `fetch_hnsw_segment` / `build_hnsw_data_from_buffers` | 批量拉取与四缓冲装配 |
| `rust/index/src/hnsw_provider.rs` | `flush_from_memory` / `commit` | 序列化上传与空提交 |
| `rust/segment/src/distributed_hnsw.rs` | `from_segment` | 按 `segment.file_path` 分派 fork/create/open |
| `rust/index/src/hnsw.rs` | `init` / `load_from_hnsw_data` / `serialize_to_hnsw_data` | 真正建图、反序列化与序列化 |

## 参考

- [chroma 官方仓库](https://github.com/chroma-core/chroma)：`rust/index/src/hnsw_provider.rs`、`rust/segment/src/distributed_hnsw.rs`、`rust/index/src/hnsw.rs` 是本页所有符号的出处。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：`HnswIndex` 底层图结构的算法定义，帮助理解为何加载是 CPU 密集操作。
- [tokio spawn_blocking 文档](https://docs.rs/tokio/latest/tokio/task/fn.spawn_blocking.html)：解释为何把 CPU 密集的图加载移出 async 线程，以及闭包捕获与错误传播方式。

## 与主核 / AI 的关系

主核把索引当页内结构，chroma 把索引当对象存储上的四文件集合，并用一个提供者同时管建图与加载。对 agent 工程的五条启示：

1. **门面可以统一"建"与"加载"两条路径**，只要把决策（走哪条）交给调用方、把机制（怎么建/怎么加载）藏在门面后；provider 自己不做算法，却让三条入口共用缓存与锁。
2. **缓存键的选择会定义版本语义。** 用集合 ID 当键意味着"一集合一图"，compaction 版本必然互相挤占；如果要支持多版本，键必须携带版本或 id。
3. **一次"取图"可能加载两次。** writer 的 fork 换 id、reader 的 open 保留 id，两者 id 不同导致缓存判定失败——排查重复 IO 时要先看 id 而不是只看集合。
4. **异步边界要明确标出。** CPU 密集加载放进 blocking 线程池，并把 tracing span 一起带过去；错误分"调度失败"与"业务失败"两层，不要混在一个 variant 里。
5. **空提交要在注释里写清。** `commit` 返回 `Ok(())` 容易被误读为"已落盘"；把"直接改内存图、flush 才写文件"写在方法旁边，能省掉大量排障时间。
