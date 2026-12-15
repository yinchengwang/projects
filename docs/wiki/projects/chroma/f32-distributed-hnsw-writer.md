---
project: chroma
feature: distributed-hnsw-writer
title: DistributedHNSWSegmentWriter 分布式向量段写入
page_type: feature
schema_version: 2
refs:
  - path: rust/segment/src/distributed_hnsw.rs
    symbols: [DistributedHNSWSegmentWriter, HNSW_INDEX, HnswIndexParamsFromSegment, DistributedHNSWSegmentFromSegmentError, from_segment, apply_materialized_log_chunk, commit, flush, index_uuid, DistributedHNSWSegmentReader, query, get_all_offset_ids]
  - path: rust/index/src/hnsw_provider.rs
    symbols: [HnswIndexProvider, HnswIndexRef, DistributedHnswInner, FILES, CacheKey, write_mutex, get, fork, open, create, commit, flush, format_key, weight]
  - path: rust/segment/src/types.rs
    symbols: [VectorSegmentWriterShard, VectorSegmentWriter, get_name, apply_materialized_log_chunk, try_join_all]
  - path: rust/types/src/segment.rs
    symbols: [Segment, SegmentUuid, SegmentShard, SegmentShardError, get_shards, num_shards, extract_prefix_and_id, construct_prefix_path, empty_segment]
  - path: rust/types/src/collection_schema.rs
    symbols: [get_internal_hnsw_config_with_legacy_fallback, HnswParametersFromSegmentError]
  - path: rust/index/src/hnsw.rs
    symbols: [HnswIndex, HnswIndexConfig, DEFAULT_MAX_ELEMENTS, len_with_deleted, capacity, resize, add, delete]
---

# DistributedHNSWSegmentWriter 分布式向量段写入

## 先讲个场景

你在分布式模式下往一个 chroma 集合写了一批向量，然后有两个 worker 同时对这批数据发 knn 查询。你想当然地以为：写入器把向量按 worker 数切成几片，每个 worker 拿着自己那片建图、存成自己的文件，查询时各扫各的，最后合并。于是你去源码里找「哪段代码把向量分给 worker」「哪个字段记着 worker 到分片的映射」。

结果是两个都没有。你翻遍 `rust/segment/src/distributed_hnsw.rs`，找不到任何按机器切向量的逻辑；`VectorSegmentWriter::apply_materialized_log_chunk` 里那个 `try_join_all` 并发的是 shard，但 HNSW 段的 shard 数在正常情况下就是一；你更找不到「worker 名单」这种字段——它压根不在 segment 层。

让你卡住的是三件事。

**第一，写入路径根本不建「分布式索引」。** `DistributedHNSWSegmentWriter` 名字里带 Distributed，但它做的只是把物化后的日志逐条 `add` 进一个进程内的 `HnswIndex`，然后靠 `HnswIndexProvider::flush` 把这个索引序列化成四个文件写进对象存储。「分布式」不体现在写的时候切成几份，而体现在写完之后这份文件族能被任意多个 worker 各自打开。

**第二，多个 worker 不是「分片读」，而是「各读一份完整的图」。** `HnswIndexProvider` 的缓存键是 `CollectionUuid`，值是 `HnswIndexRef`（内部是 `Arc<RwLock<DistributedHnswInner>>`）。每个 worker 进程里都有自己的一份缓存，它们通过 `open` 从对象存储拉取同一组 `header.bin` / `data_level0.bin` / `length.bin` / `link_lists.bin`，在本地还原成一张完整的 HNSW 图。查询时拿的是读锁，多个查询并行互不干扰。所谓「并行扫描」来自这里——同一份不可变文件被多方各自加载、各自只读，而不是把一个图切成几块分给几台机器。

**第三，写入器用「fork 一个新 IndexUuid」来避免踩到正在被读的旧图。** `from_segment` 发现段已有文件时走 `fork`，`fork` 在源码里第一件事就是 `let new_id = IndexUuid(Uuid::new_v4())`，然后加载旧文件、挂到新的 id 下面。查询侧继续读它缓存里的旧 `HnswIndexRef`，写入侧在一个全新的 id 上改图。这才是「同一段能被多台机器并行读写」的真正协议——不是分片协议，是**不可变快照加写时复制**。

这一页要把这套机制讲清：写入器持有什么、它怎么从段配置里解析出参数、它怎么决定 fork 还是 create、日志怎么变成图上的点、flush 到底落下什么、以及为什么这套设计的边界恰好落在「小段直存、大段建图」和「缓存键是集合而不是段」这两个地方。

## 一句话职责

`DistributedHNSWSegmentWriter` 是 chroma 分布式模式下向量段的写入端：它包住一个 `HnswIndexRef` 和一个 `HnswIndexProvider`，从 `Segment` 的 `file_path` 与集合的 HNSW 配置决定是 `fork` 已有索引还是 `create` 新索引，把物化日志里的 embedding 逐个 `add`（删除则 `delete`）进图，最后 `flush` 出四个 hnswlib 文件并返回一个以 `HNSW_INDEX` 为键的路径映射；与之配对的 `DistributedHNSWSegmentReader` 则用 `open` 从同一组文件还原图并执行 `query`。

## 机制是什么

### 它解决什么

**一、把「写图」和「读图」解耦成两份不可变文件族。** 写入器持有 `index: HnswIndexRef`，读器也持有 `index: HnswIndexRef`，两者唯一的差别是写入器多一个 `hnsw_index_provider` 和 `cmek`。两者都不直接持有裸的 `HnswIndex`，而是通过 `Arc<RwLock<DistributedHnswInner>>` 间接访问；`DistributedHnswInner` 里放着真正的 `hnsw_index` 和 `prefix_path`。这个包装让「同一份索引被多处引用」成为常态——写入器可以改它（拿写锁或 upgradable read），查询器只读它（拿读锁），flush 则把当下这一刻的图序列化出去。写出去的文件不再被任何人原地修改，所以它天然可以被无限多个 worker 同时读。

**二、把段的「状态」问题化约成「文件在不在」。** `from_segment` 里有一条很坦白的注释：用文件是否存在来判断该加载还是新建是 hacky 的，理想状态应该在段元数据里放一个显式状态。当前实现就是这样：`if !segment.file_path.is_empty()` 走 fork 分支，否则走 create 分支。这条判定没有状态机、没有版本号，只看一张 `HashMap<String, Vec<String>>` 是不是空。好处是判定极简，代价是一个段只要曾经 flush 过，就再也不会回到 create 分支——哪怕文件后来被清理，元数据里还留着路径就会被当成「已有索引」去 fork。

**三、把索引参数从集合配置一路翻译到 hnswlib 能吃的形状。** 写入器不直接读用户的 `HnswIndexConfig`（那是对外 DTO，字段全是 `Option`），而是从 `Schema::get_internal_hnsw_config_with_legacy_fallback` 拿到 `InternalHnswConfiguration`，再取出 `max_neighbors`、`ef_construction`、`ef_search`、`space`。`create` 分支把这三个数分别接成 `m`、`ef_construction`、`ef_search` 交给 `HnswIndexProvider::create`；`fork`/`open` 分支只需要 `ef_search` 和 `space`，因为图的密度在建图时就定了，加载时只能改搜索宽度。这条不对称是理解「为什么换参数要重建索引」的关键。

**四、把「扩容时只迁部分数据」变成一句路径生成。** 段的物理位置由 `Segment::construct_prefix_path` 生成：`tenant/{tenant}/database/{database_id}/collection/{collection}/segment/{segment_id}`。段自带 `SegmentUuid`，集合自带 `CollectionUuid`；路由层用 `format!("{}:{}", collection.collection_id, scan.shard_index)` 作为 `assignment_key` 去 memberlist 的 `ClientAssigner` 换一组 worker 客户端。于是「哪台机器负责哪段数据」这件事完全不在 segment 层，而是由集合 ID + shard 下标做一个 rendezvous hashing 得出的。扩容改变的是 memberlist 的成员集合，进而只影响哈希落点变化的那些 key——不需要搬整库。

### 它不解决什么

**不切分向量。** 前面说过，`DistributedHNSWSegmentWriter` 没有把 embedding 分给多台机器的代码。`VectorSegmentWriter::apply_materialized_log_chunk` 里那个 `try_join_all` 对 `self.shards` 与 `partitions` 做 zip 并发，但 `num_shards()` 从 `file_path` 里各个 Vec 的长度推出来，HNSW 段 flush 时只往 `HNSW_INDEX` 这个键下塞一个路径，所以常规情况下 shard 数是一。真正被并发应用的是 record / metadata 这些有多个 blockfile 路径的段。

**不做一致性协调。** `commit()` 在 provider 层的实现只有一句 `Ok(())`，注释写着「我们用的是直接 HNSW，不需要 commit，前面每次写都已经改了内存里的索引」。也就是说写入器的 `commit` 是一个空操作——它不产生 WAL 位点、不做 fsync 确认、不通知任何其它节点。 durability 完全由随后的 `flush` 与对象存储的 PUT 语义承担。

**不决定路由。** `resolve_clients` 在 `frontend/src/executor/distributed.rs` 里，不在 segment 包。写入器只知道 `prefix_path` 和 `cmek`，不知道自己会被哪台 worker 打开。

**不提供跨集合的索引复用。** provider 的缓存键 `CacheKey = CollectionUuid`，而且 `get` 还会二次校验 `index_with_lock.hnsw_index.id == *index_id`。同一个集合里换了 IndexUuid（fork 出来的新图）会覆盖缓存里旧的那个；不同集合永远不会共享同一份缓存条目。

### 上下游是谁

- **上游**：`VectorSegmentWriter::from_segment` 在 `rust/segment/src/types.rs` 里按 `SegmentType::HnswDistributed` 分派，调 `DistributedHNSWSegmentWriter::from_segment`；再往上是 worker 的 compact / apply_logs 编排器。
- **下游**：`HnswIndexProvider` 的 `fork` / `create` / `open` / `flush`，以及底下的 `Storage`（对象存储 PUT / GET）与 `chroma_cache::Cache`。
- **对端**：`DistributedHNSWSegmentReader` 用同样的 `from_segment` 形状但只走 `open`，`query` 直接转发给 `index.hnsw_index.query(vector, k, allowed_ids, disallowd_ids)`——注意源码里参数名就拼成 `disallowd_ids`，这是个笔误但一直保留着。

## 数据结构长什么样

### DistributedHNSWSegmentWriter：四个字段，其中三个是句柄

```
pub struct DistributedHNSWSegmentWriter {
    index: HnswIndexRef,
    hnsw_index_provider: HnswIndexProvider,
    pub id: SegmentUuid,
    cmek: Option<Cmek>,
}
```

四个字段里只有 `id` 是数据身份，`index` 和 `hnsw_index_provider` 都是句柄（`HnswIndexRef` 与 `HnswIndexProvider` 都实现了 `Clone`，克隆成本主要是 `Arc` 的引用计数加一和几个 `Storage` 内部字段），`cmek` 是可选的加密密钥上下文，flush 时用来给 `PutOptions` 加 `with_cmek`。`Debug` 实现只打印 `id` 一个字段——这是有意的：把 `HnswIndexRef` 打进日志会牵扯整个图的锁。

配对的 `DistributedHNSWSegmentReader` 更薄，只有 `index` 和 `id` 两个字段，因为它不需要 flush，也就用不到 provider 和 cmek。

### HnswIndexRef 与 DistributedHnswInner：锁包住的是整个图

`HnswIndexRef` 的定义是 `pub inner: Arc<RwLock<DistributedHnswInner>>`；`DistributedHnswInner` 里是 `pub hnsw_index: HnswIndex` 和 `pub prefix_path: String`。这个形状决定了并发粒度：锁是**整图一把**，不是按节点或按层。写入器在 `apply_materialized_log_chunk` 里先 `upgradable_read()`，只有需要扩容时才 `with_upgraded` 拿写锁做 `resize`；普通 `add` 在 upgradable read 守卫下调用，靠 `HnswIndex` 内部自己的并发控制。查询器在 `query` 里只 `read()`。

`HnswIndexRef` 还实现了 `chroma_cache::Weighted`：空索引权重是 1，非空索引用 `len() * size_of::<f32>() * dimensionality()` 算字节数，再除以 1024×1024 换算成 MB，最小取 1。这解释了为什么 provider 的缓存按「MB 数」而不是「条目数」淘汰——一张高维图在缓存里占的空间远超它的路径字符串。

### 四个落盘文件：与 hnswlib 的强耦合

`hnsw_provider.rs` 顶部有一行常量和一段注释：

```
pub const FILES: [&str; 4] = [
    "header.bin",
    "data_level0.bin",
    "length.bin",
    "link_lists.bin",
];
```

注释直说这是「strong coupling」——chroma 必须知道 hnswlib 往磁盘写了哪些文件，理想情况是让 C++ 代码返回文件清单，但当前只能硬编码这四个。`flush_from_memory` 里 `serialize_to_hnsw_data()` 之后依次取 `header_buffer()`、`data_level0_buffer()`、`length_buffer()`、`link_list_buffer()`，顺序与 `FILES` 一一对应。`format_key` 负责拼键：prefix 为空时是 `hnsw/{id}/{file}`，非空时是 `{prefix}/hnsw/{id}/{file}`。

<figure class="wiki-viz" data-viz="chroma-dhw-space" data-kind="space-scale" data-title="HNSW 段从 100 元素的初始容量到 resize 翻倍的空间增长，以及四个 hnswlib 文件各自承载的内容"></figure>

### HnswIndexParamsFromSegment：一个只有三个字段的传输结构

```
pub struct HnswIndexParamsFromSegment {
    pub m: usize,
    pub ef_construction: usize,
    pub ef_search: usize,
}
```

这个结构没有出现在 `from_segment` 的签名里，它是参数翻译这条思路的残留——三个数恰好对应 hnswlib 建图最核心的三个旋钮。真正流到 provider 的是 `InternalHnswConfiguration` 里的 `max_neighbors` / `ef_construction` / `ef_search`。

对照 `rust/index/src/hnsw.rs` 里的 `HnswIndexConfig`，它有六个字段：`max_elements`、`m`、`ef_construction`、`ef_search`、`random_seed`、`persist_path`。`new_ephemeral(m, ef_construction, ef_search)` 把 `max_elements` 钉成 `DEFAULT_MAX_ELEMENTS`（值是 100）、`random_seed` 钉成 0、`persist_path` 设为 `None`；`new_persistent` 多接一个 `&Path`，把路径转成字符串塞进 `persist_path`，路径不是合法 UTF-8 时返回 `HnswIndexConfigError::MissingConfig("persist_path")`。注意 provider 的 `create` 走的是 ephemeral 版本——即使这个索引稍后会被 flush 到对象存储，它在内存里建图时并不知道自己的持久路径。

### 段与 shard：两个 file_path 类型

`Segment.file_path` 是 `HashMap<String, Vec<String>>`，`SegmentShard.file_path` 是 `HashMap<String, String>`。`Segment::num_shards()` 取第一个 Vec 的长度（并强制所有 Vec 长度一致，否则返回 `MismatchedShardCounts`），`get_shards()` 再按 `0..num_shards` 造出每个 `SegmentShard::try_from((self, shard_index as u32))`。`SegmentShard::construct_prefix_path` 复用 `Segment::construct_prefix_path_impl`，所以同一个段的每个 shard 的前缀路径都是同一个 `segment/{segment_id}`，区别只在文件名后缀里带的 shard 下标。

`Segment::extract_prefix_and_id` 用 `path.rfind('/')` 找最后一个斜杠，把后面那段用 `Uuid::try_parse` 解析成索引 UUID——这就是 `from_segment` 从 `file_path[HNSW_INDEX][0]` 反推出 `IndexUuid` 的办法。路径没有斜杠时 prefix 是空串，对应老集合的 `hnsw/{id}/{file}` 布局。

## 怎么实现的

### 第一步：VectorSegmentWriter 的分派把 HNSW 送到这里

`rust/segment/src/types.rs` 的 `VectorSegmentWriter::from_segment` 先取 `vector_segment.get_shards()` 和 `record_segment.get_shards()`，比较两者长度，不一致就返回 `VectorSegmentWriterError::MismatchedShardCount`。随后对每一对 shard 做 match：`SegmentType::HnswDistributed` 分支调 `DistributedHNSWSegmentWriter::from_segment(collection, vector_segment, dimension, hnsw_provider.clone(), cmek.clone())`。

这里有一个容易被读错的点：循环变量是 `segment_shard` 和 `record_segment_shard`，但 HNSW 分支传给 `from_segment` 的是整个 `vector_segment`，不是 `segment_shard`。`segment_shard` 只在 `QuantizedSpann` 和 `Spann` 两个分支里被用到（`write_quantized_usearch(collection, segment_shard, record_segment_shard)` 与 `write(collection, segment_shard, dimension, cmek.clone())`）。换句话说，HNSW 分布式段在 shard 这一层只是一个外壳：几个 shard 循环会各自构造一个 writer，但它们拿到的输入是同一份整段数据，因此最终指向同一个 `IndexUuid`（有文件时）或先后 create 出同一个 cache key 下的不同 `IndexUuid`（无文件时，后者覆盖前者）。

`VectorSegmentWriterShard::get_name()` 为这个变体返回字符串 `"DistributedHNSWSegmentWriter"`；`finish()` 对 HNSW 变体直接 `Ok(())`，不像 Spann 那样要做 `garbage_collect()`。这些细节说明 HNSW 段在 writer 家族里是「最省事」的一个：没有后台回收、没有额外收尾。

### 第二步：from_segment 先解析 schema，再决定加载还是新建

`from_segment` 的头几行做两件事。第一，取 `collection.schema`；如果没有（`None`），就用 `Schema::try_from(&collection.config)` 从旧配置现场转一份，转失败返回 `InvalidSchema`。第二，调 `schema.get_internal_hnsw_config_with_legacy_fallback(segment)`；返回 `Ok(None)` 时映射成 `MissingHnswConfiguration`，返回 `Err` 时映射成 `InvalidHnswConfiguration`。

这个函数本身值得单独看，因为它是新旧配置兼容的唯一收口。它先 `get_internal_hnsw_config()`，若拿到就 `validate()`，再从 `segment.metadata` 里用 `InternalHnswConfiguration::from_legacy_segment_metadata` 解出老配置；只有当新配置等于默认值且老配置不等于默认值时，才返回老配置，否则一律返回新配置。这条「默认即未设置」的规则让老集合在不改 schema 的情况下仍能沿用写在 segment metadata 里的 `ef_construction` / `max_neighbors`。

### 第三步：有文件走 fork，无文件走 create

`if !segment.file_path.is_empty()` 之后，先取 `segment.file_path.get(HNSW_INDEX)`。这里 `HNSW_INDEX` 是字符串常量 `"hnsw_index"`。取不到（键不存在）返回 `NoHnswFileFound`；取到了但是空 Vec 也返回 `NoHnswFileFound`；否则拿 `files[0]`——**只拿第一个**，即便 Vec 里有多个路径也只用第一个。

拿到路径后 `Segment::extract_prefix_and_id(index_path)` 把最后一段 UUID 解析出来，包成 `IndexUuid(index_uuid)`。然后调 `hnsw_index_provider.fork(&index_uuid, &segment.collection, dimensionality as i32, hnsw_configuration.space.clone().into(), hnsw_configuration.ef_search, prefix_path)`。注意传进去的 `cache_key` 是 `segment.collection`（集合 UUID），不是 `segment.id`（段 UUID）——这是整个缓存策略最关键的一行。

`fork` 内部第一件事是 `let new_id = IndexUuid(Uuid::new_v4())`：它不复用源 id。接着用 `self.get(&new_id, cache_key)` 查缓存——因为 `new_id` 是全新的，这次几乎必然 miss，但代码仍然查，理由是「万一另一个线程已经加载完并插入了」——然后 `fetch_hnsw_segment(source_id, prefix_path)` 从对象存储拉四个文件，再次 double-check 缓存，最后在 `spawn_blocking` 里 `HnswIndex::load_from_hnsw_data(&hnsw_data, &index_config, ef_search, new_id)` 还原图，把结果插进缓存并返回。

`create` 分支则在 ` Segment::construct_prefix_path(&collection.tenant, &collection.database_id)` 得到的路径上建新图。它先 `let id = IndexUuid(Uuid::new_v4())`，然后 `self.write_mutex.lock(&id).await` 拿一把按 IndexUuid 分区的异步锁——注释解释这是为了同步「同一个索引的并发 create」，否则文件系统操作不保证原子、可能建出损坏的图。锁拿到后 `HnswIndexConfig::new_ephemeral(m, ef_construction, ef_search)` 造配置，`HnswIndex::init(&index_config, Some(&hnsw_config), id)` 初始化，再 double-check 缓存、插入、返回。

### 第四步：物化日志怎么变成图上的点

`apply_materialized_log_chunk` 遍历 `materialized`，按 `record.get_operation()` 分四种情况。

`AddNew` / `UpdateExisting` / `OverwriteExisting` 三种走同一条路：先 `record.hydrate(record_segment_reader.as_ref()).await` 把记录补全（从 record 段拿缺失的字段），再 `let embedding = record.merged_embeddings_ref()` 取出向量。然后 `let mut index = self.index.inner.upgradable_read()`，读 `index.hnsw_index.len_with_deleted()` 和 `capacity()`；若 `index_len + 1 > index_capacity`，就 `index.with_upgraded(|index| index.hnsw_index.resize(index_capacity * 2))` 把容量翻倍——注释写得很直白：「Bump allocation by 2x」。最后 `index.hnsw_index.add(record.get_offset_id() as usize, embedding)`，失败返回 `ApplyMaterializedLogError::HnswIndex(e)`。

`DeleteExisting` 分支只拿读锁（`self.index.inner.read()`）然后调 `delete(record.get_offset_id() as usize)`。注释说明 HNSW 段不做任何校验，它假设物化日志里的 offset id 就是要删的记录——这是跟 record 段的职责分工，record 段才是「id 是否真的存在」的裁判。

`Initial` 分支直接 `panic!("Invariant violation. Mat records should not contain logs in initial state")`——物化日志里不该出现初始态记录，出现了就是上游 bug。

扩容用 `len_with_deleted()` 而不是 `len()`，这一点很关键：HNSW 的删除是逻辑删除，已删节点仍占槽位。如果按 `len()` 算容量，删除又新增就会反复触发扩容甚至写越界。

<figure class="wiki-viz" data-viz="chroma-dhw-timeline" data-kind="timeline-gantt" data-title="写入器扩容、flush 上传、另一个 worker 的 open 加载与只读查询在时间轴上的重叠"></figure>

### 第五步：commit 是空操作，flush 才是真正的落盘点

`commit(self)` 只是把调用转发给 `self.hnsw_index_provider.commit()`，而 provider 的 `commit()` 直接 `Ok(())`，注释说「每次前面的写都已经改了内存里的索引」。所以如果你在想「commit 之后数据安全了吗」，答案是：没有，这时数据只在内存里。

`flush(self)` 做三件事。第一，拿读锁取出 `hnsw_index.id` 和 `prefix_path.clone()`。第二，调 `hnsw_index_provider.flush(&prefix_path, &hnsw_index_id, &self.index, self.cmek)`；provider 的 `flush` 把图 `serialize_to_hnsw_data()` 成四个 buffer，逐个 PUT 到对象存储，主键路径来自 `format_key(prefix_path, index_id, file)`。第三，构造返回值 `HashMap<String, Vec<String>>`，只插一个键 `HNSW_INDEX`，值是 `vec![ChromaSegmentFlusher::flush_key(&prefix_path, &hnsw_index_id.0)]`。

这个返回形状直接决定了后面的 shard 数：`Segment.file_path` 里 `hnsw_index` 这个键下只有一个路径，所以 `num_shards()` 返回 1，`get_shards()` 只造一个 shard。这也反过来印证了第一步里的判断——HNSW 段没有真正的多 shard 并行写。

`index_uuid()` 是写入器暴露给外界的最后一个方法，拿读锁返回 `hnsw_index.id`。compaction 编排器用它把新图的 id 写进版本文件。

### 第六步：读器怎么打开同一份图

`DistributedHNSWSegmentReader::from_segment` 的形状几乎和写入器一样：解析 schema、取 `InternalHnswConfiguration`、`if !segment.file_path.is_empty()` 走 `open` 分支——取 `file_path[HNSW_INDEX][0]`、`extract_prefix_and_id`、调 `hnsw_index_provider.open(&index_uuid, &segment.collection, dimensionality as i32, space.into(), ef_search, prefix_path)`。

`open` 是典型的 double-checked locking：先 `self.get(id, cache_key)`，命中直接返回；否则再查一次（注释说「common case 已经是缓存命中时避免拿异步锁」），未命中才 `fetch_hnsw_segment` 拉文件、再 double-check、再 `spawn_blocking` 里 `load_from_hnsw_data`，最后插入缓存。

注意 `open` 用的是**源 id** 作为 `index_id`，而 `fork` 用的是新建的 `new_id`。这正好对应两种语义：读器要的是「这份文件对应的图」，写入器要的是「从这份文件派生出的新图」。

`query` 只有三行：拿读锁，`index.hnsw_index.query(vector, k, allowed_ids, disallowd_ids)`。过滤用的 `allowed_ids` / `disallowd_ids` 由上游编排器算出，HNSW 段只负责在图上做带约束的近邻搜索。`get_all_offset_ids()` 则把 `hnsw_index.get_all_ids()` 的 id 列表返回，用于需要全量扫描的算子。

### 第七步：并行到底发生在哪里

把整条链拼起来，并行的来源有三处，没有一处是「把向量切给多台机器」。

第一处是**进程间**：对象存储上的四个文件是不可变的，worker A 和 worker B 各自 `open` 出自己进程内的 `HnswIndexRef`，各自 `query`，互不通信、互不加锁。这就是「同一段能被多台机器并行扫描」的全部真相。

第二处是**进程内的读锁**：`HnswIndexRef.inner` 是 `RwLock`，`query` 拿读锁，同一进程里多个查询线程可以同时走图。写入器的 `upgradable_read` 也允许在不扩容时与读锁共存，只有 resize 那一刻才升级成写锁。

第三处是**shard 级的 `try_join_all`**：`VectorSegmentWriter::apply_materialized_log_chunk` 把多个 shard 的 apply 并发起来，但对 HNSW 段而言 shard 数通常是 1，所以这一层对它几乎没有收益。真正吃到这一层并发的是 record 和 metadata 段。

### 第八步：错误码怎么映射到 HTTP/gRPC

`DistributedHNSWSegmentFromSegmentError` 有九个变体，各自的 `ChromaError::code()` 映射值得记：`NoHnswFileFound` 和 `Uninitialized` 是 `NotFound` / `InvalidArgument`（前者是「段说有文件但找不到 HNSW 项」，后者是「读器面对空段」）；`InvalidUUID`、`MissingHnswConfiguration`、`InvalidHnswConfiguration` 都是 `InvalidArgument` / `Internal`；三个 provider 错误（`HnswIndexProviderOpenError` / `ForkError` / `CreateError`）直接转发内部错误码；`InvalidSchema` 转发 `SchemaError` 的码。这套映射让「配置缺失」和「文件损坏」在调用方眼里是可区分的——前者是内部错误，后者通常是NotFound。

<figure class="wiki-viz" data-viz="chroma-dhw-cache" data-kind="cache-hierarchy" data-title="从 HnswIndexProvider 的进程内缓存经 spawn_blocking 加载，到对象存储上四个 hnswlib 文件的逐级下沉路径"></figure>

## 一次操作里数据怎么变

拿一次「向已有 HNSW 段追加一条向量并随后被另一个 worker 查到」走完整条链，只看状态变化。起点：段 `file_path` 里 `hnsw_index` 键下已有一个路径 `.../segment/{seg}/hnsw/{old_id}/header.bin`（同组还有另外三个文件）；worker A 的内存里还没有这份索引的缓存；worker B 已经打开过它。

| 步 | 经过什么 | 产生的状态变化 | 谁持有数据 |
|---|---|---|---|
| 1 | `VectorSegmentWriter::from_segment` 分派到 HNSW 分支 | 构造出一个 writer，尚未碰图 | writer 持有 provider 句柄 |
| 2 | `DistributedHNSWSegmentWriter::from_segment` 解析 schema 与内部 HNSW 配置 | 得到 `max_neighbors` / `ef_construction` / `ef_search` / `space` | 局部变量 |
| 3 | 看到 `file_path` 非空，取 `files[0]`，`extract_prefix_and_id` | 得到 `prefix_path` 与源 `IndexUuid(old_id)` | 局部变量 |
| 4 | `provider.fork(old_id, collection_uuid, ...)` | 生成新的 `IndexUuid(new_id)`；缓存 miss；从对象存储拉四个文件 | `hnsw_data` 临时缓冲 |
| 5 | `spawn_blocking` 里 `load_from_hnsw_data(..., new_id)` | 内存里出现一张以 `new_id` 标识的完整图 | worker A 独占的 `HnswIndexRef` |
| 6 | `cache.insert(collection_uuid, index)` | provider 缓存里旧条目被覆盖成 `new_id` 这份；worker B 的缓存不受影响 | worker A 进程内缓存 |
| 7 | `apply_materialized_log_chunk` 处理 `AddNew` | `hydrate` 补字段；`len_with_deleted` 接近 capacity 时 `resize(capacity*2)`；`add(offset_id, embedding)` | 图上的一个新节点 |
| 8 | `commit()` | 无变化（空操作） | — |
| 9 | `flush()` | 图被 `serialize_to_hnsw_data()` 成四个 buffer，PUT 到 `{prefix}/hnsw/{new_id}/{file}`；返回 `hnsw_index -> [flush_key]` | 对象存储上的新文件族 |
| 10 | 新段写进版本文件后，worker B 下次查询 | worker B 的缓存 id 与文件里的 id 不一致，`get` 返回 None，于是 `open(new_id, ...)` 拉新文件、替换自己的缓存 | worker B 进程内缓存 |
| 11 | worker B 的 `query` | 拿读锁，在还原出的新图上近邻搜索 | 只读，无写入 |

三点值得单独记。

**第一，第 6 步的覆盖是「按集合」发生的。** worker A 的 provider 缓存里，同一时刻只能有一个该集合的索引。fork 出来的新图一旦插入，旧的 `HnswIndexRef` 就从缓存里被挤掉；如果有 inflight 查询还握着旧引用，它仍然能读完（Arc 保证对象不被回收），但新来的查询会拿到新图。源码里有一段注释专门讲这个风险：因为缓存键是集合而不是版本，一个 inflight 的旧版本查询可能把刚加载的新版本条目挤掉。

**第二，第 9 步的 PUT 没有事务。** 四个文件是一次一次写出去的，`flush` 逐个 await。如果第三个文件写失败，对象存储上会留下「header + data_level0 + length 有、link_lists 缺」的不完整文件族。此时段元数据还没更新，查询侧仍按旧路径读，所以不会立刻出错；但这条孤儿文件族要靠 GC 清理。

**第三，第 10 步的 `get` 校验 id 而不是只校验 key。** `get(index_id, cache_key)` 先按 `cache_key` 取，再比较 `hnsw_index.id == *index_id`。这正是「缓存键是集合、值是某个版本」这套设计能工作的前提：键命中但 id 不同就当 miss，重新加载。没有这一步校验，fork 之后旧引用会被新查询误用。

### 同一时刻如果走的是 create 分支

起点换成 `file_path` 为空的新段：第 3 步不存在，第 4 步变成 `provider.create(...)`——生成新 id、拿 `write_mutex` 分区锁、`HnswIndex::init` 建空图、插入缓存。第 5 步的「加载四个文件」不会发生。之后第 7 步的 `add` 会把容量从 `DEFAULT_MAX_ELEMENTS`（100）开始按需翻倍。第 9 步 flush 之后，段才第一次拥有 `hnsw_index` 这个键。

## 关键取舍

### 取舍一：写时复制 vs 原地更新

**拿到的是**：读路径完全无锁协调——worker 各自 open 各自读，不需要分布式锁、不需要 lease、不需要与其他 worker 通信。fork 出的新图有独立的 `IndexUuid`，旧图在 inflight 查询里继续可用，因此写入不会阻塞正在进行的查询。

**付出的是**：每次 flush 都把整张图重新序列化并上传四个文件，即使只加了一条向量。大图上这是一笔可观的写放大；存储层还要承担孤儿文件族的清理。**用「读路径零协调」换掉了「写路径的整图重写」**。这也是为什么 chroma 把 compaction 放在后台：把多次小写入攒成一次大图重建。

### 取舍二：小段直存、大段建图

`DEFAULT_MAX_ELEMENTS = 100` 的注释写得很清楚：设置小值是为了防止索引膨胀，膨胀会直接增加从 S3 拉取的字节数、抬高查询延迟；代价是 compaction 时会有更多数据搬移和分配，但 compaction 是后台操作，可以接受。

**拿到的是**：查询热路径的字节数可控——一个只有几十条向量的段不必付出完整 HNSW 图的邻接表开销。

**付出的是**：小段查询走线性扫描，向量数一多就不划算；而且容量只是初始 100，每次超过就翻倍，翻倍意味着重新分配整块内存。**用「S3 拉取字节数」换掉了「小段上的图查询收益」**。

### 取舍三：缓存键用集合 ID 而不是段 ID 或索引 ID

**拿到的是**：写入器和读取器只要知道 `segment.collection` 就能找到同一份缓存条目；不需要把 `IndexUuid` 一路透传到缓存查询。`get` 再用 id 二次校验，兼顾了「按集合定位」和「按版本区分」。

**付出的是**：同一集合只能缓存一个版本，新旧版本切换时会替换缓存条目；源码注释承认 inflight 旧版本查询可能挤掉新版本条目，要等版本传播机制完善后才能做 deferred eviction。**用「缓存查询的简单」换掉了「多版本共存的能力」**。

### 取舍四：用文件存在与否推断段状态

**拿到的是**：`from_segment` 不需要读任何状态字段，判定只有一行 `if !segment.file_path.is_empty()`。

**付出的是**：源码自己标注这是 hacky，理想状态应在段元数据里放显式状态；空段与「文件被清理但路径还在」无法区分，后者会误走 fork 并在 fetch 时失败。**用「判定简单」换掉了「状态可表达」**。

## 边界与常见误解

**误解一：以为「Distributed」意味着向量被切成几片分给不同 worker。** 实际上 HNSW 段没有按机器切向量；并行来自不可变文件被多个 worker 各自 open 成完整图，以及 `RwLock` 读锁下的并发查询。`try_join_all` 并发的是 shard，而 HNSW 段 shard 数通常是 1。

**误解二：以为 `commit()` 会把图落盘。** provider 的 `commit()` 直接返回 `Ok(())`，注释明确说不需要 commit。真正落盘的是 `flush()`，它把四个 buffer 逐个 PUT 到对象存储。

**误解三：以为 `fork` 会复用源 `IndexUuid`。** 恰恰相反，`fork` 第一件事就是生成 `IndexUuid(Uuid::new_v4())`，加载旧文件后挂到新 id 下。读器用 `open` 才传源 id。

**误解四：以为 provider 缓存按 `SegmentUuid` 索引。** 缓存键类型是 `CollectionUuid`，传进去的是 `segment.collection`。`get` 还会再校验 `hnsw_index.id` 是否等于目标 `IndexUuid`，所以键命中不等于值可用。

**误解五：以为扩容时要把整个集合的数据搬到新机器。** 路由层用 `format!("{}:{}", collection.collection_id, scan.shard_index)` 做 `assignment_key`，经 rendezvous hashing 选出 worker。成员变化只影响哈希落点变化的 key，与 segment 层无关。

**误解六：以为 `create` 分支知道持久路径。** 它调用 `HnswIndexConfig::new_ephemeral`，`persist_path` 是 `None`；只有 `new_persistent` 才带路径，而这里不用它。持久路径只体现在 `DistributedHnswInner.prefix_path` 里。

**误解七：以为 `flush` 一次原子写完四个文件。** 它是逐个 PUT，中途失败会留下不完整文件族。段元数据尚未指向新文件，所以读路径暂时安全，但孤儿文件要靠 GC 清理。

**误解八：以为 `len()` 足够判断容量。** 代码用的是 `len_with_deleted()`，因为删除是逻辑删除，已删节点仍占槽位。按 `len()` 算会在删后新增时误判。

**误解九：以为 `DistributedHNSWSegmentReader` 能读空段。** `from_segment` 在 `file_path` 为空时返回 `Uninitialized`，读器不负责建空图。

**误解十：以为 `HnswIndexParamsFromSegment` 是 `from_segment` 的返回类型。** 它只是三个字段的参数传输结构，实际链路走的是 `InternalHnswConfiguration`；`from_segment` 返回的是 `Box<DistributedHNSWSegmentWriter>`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/segment/src/distributed_hnsw.rs` | `DistributedHNSWSegmentWriter` | 写入器本体，四个字段 |
| `rust/segment/src/distributed_hnsw.rs` | `HNSW_INDEX` | 段 `file_path` 里的键 `"hnsw_index"` |
| `rust/segment/src/distributed_hnsw.rs` | `from_segment` | fork/create 判定与参数翻译 |
| `rust/segment/src/distributed_hnsw.rs` | `apply_materialized_log_chunk` | 四种操作分派、扩容翻倍、add/delete |
| `rust/segment/src/distributed_hnsw.rs` | `commit` / `flush` | 空提交与四文件落盘 |
| `rust/segment/src/distributed_hnsw.rs` | `DistributedHNSWSegmentReader` | 读器，只走 open 与 query |
| `rust/index/src/hnsw_provider.rs` | `HnswIndexProvider` | 缓存 + Storage + 分区写锁 |
| `rust/index/src/hnsw_provider.rs` | `fork` / `open` / `create` | 三条索引获取路径 |
| `rust/index/src/hnsw_provider.rs` | `FILES` | 四个 hnswlib 文件名的强耦合常量 |
| `rust/index/src/hnsw_provider.rs` | `get` | 按集合命中后校验 IndexUuid |
| `rust/segment/src/types.rs` | `VectorSegmentWriter` | HNSW 分支分派与 shard 级 try_join_all |
| `rust/types/src/segment.rs` | `Segment` / `SegmentShard` | 两种 file_path 类型与 shard 推导 |
| `rust/types/src/segment.rs` | `extract_prefix_and_id` | 从路径反解索引 UUID |
| `rust/types/src/collection_schema.rs` | `get_internal_hnsw_config_with_legacy_fallback` | 新旧配置兼容的唯一收口 |
| `rust/index/src/hnsw.rs` | `HnswIndexConfig` / `DEFAULT_MAX_ELEMENTS` | 六个字段与初始容量 100 |
| `rust/frontend/src/executor/distributed.rs` | `resolve_clients` | 用集合 ID + shard 下标做路由，不在 segment 层 |

## 参考

- [chroma 官方仓库](https://github.com/chroma-core/chroma)：`rust/segment/src/distributed_hnsw.rs`、`rust/index/src/hnsw_provider.rs`、`rust/segment/src/types.rs` 是本页所有符号的出处。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：`m`、`ef_construction`、`ef_search` 三个参数在分层近邻图里的原始定义。
- [hnswlib 仓库](https://github.com/nmslib/hnswlib)：四个持久化文件 `header.bin` / `data_level0.bin` / `length.bin` / `link_lists.bin` 的来源，对应 chroma 的 `FILES` 常量。
- [Rendezvous hashing 介绍](https://en.wikipedia.org/wiki/Rendezvous_hashing)：`ClientAssigner` 用一致性哈希把 `集合ID:shard下标` 映射到 worker 的算法背景。

## 与主核 / AI 的关系

主核的向量索引走 buffer pool 与页级锁，chroma 的分布式 HNSW 走「对象存储不可变文件 + 进程内缓存 + 写时复制」。对 agent 工程的五条启示：

1. **「分布式」要先说清是切数据还是复制数据。** chroma 的 HNSW 段是复制完整图到各 worker，不是分片；把这个区别写进设计文档，能省掉一整轮「为什么没有分片映射表」的排查。
2. **不可变文件是跨进程并行读的最简单协议。** 只要写侧用写时复制产生新文件族，读侧就不需要任何分布式锁；代价是整图重写，要把 compaction 放在后台消化。
3. **空操作也要显式命名。** `commit()` 返回 `Ok(())` 并在注释里说明「不需要提交」，比默默留一个空函数更能让调用方理解 durability 的真实边界。
4. **缓存键与版本校验要分开。** 键按集合定位、值按 `IndexUuid` 校验，这套组合让「同一集合只缓存一个版本」既简单又不至于读错图；缺了后者就会在 fork 之后误用旧引用。
5. **状态判定不要长期依赖「文件在不在」。** 源码自己标注这是 hacky，agent 生成存储层时应优先给出显式状态字段，否则空段与被清理段的歧义会在故障排查时放大。
