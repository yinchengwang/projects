---
project: qdrant
feature: sparse-storage-formats
title: 稀疏专用存储：MmapSparse 与内存形态
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/vector_storage/vector_storage_base.rs
    symbols: [VectorStorageEnum, SparseVolatile, SparseMmap, EmptySparse, is_cold]
  - path: lib/segment/src/vector_storage/sparse/mmap_sparse_vector_storage.rs
    symbols: [MmapSparseVectorStorage, open_or_create, DELETED_DIRNAME, STORAGE_DIRNAME, update_from, get_sparse_opt]
  - path: lib/segment/src/vector_storage/sparse/volatile_sparse_vector_storage.rs
    symbols: [VolatileSparseVectorStorage, new_volatile_sparse_vector_storage, SPARSE_VECTOR_DISTANCE, total_sparse_size, update_stored]
  - path: lib/segment/src/vector_storage/sparse/empty_sparse_vector_storage.rs
    symbols: [EmptySparseVectorStorage, new_empty_sparse_vector_storage, set_num_points, deleted_bitvec]
  - path: lib/segment/src/vector_storage/sparse/stored_sparse_vectors.rs
    symbols: [StoredSparseVector, serialize_indices, deserialize_indices, delta_pack, double_sort]
  - path: lib/segment/src/segment_constructor/segment_constructor_base/vector_storage.rs
    symbols: [create_sparse_vector_storage, SparseVectorStorageType]
---

# 稀疏专用存储：MmapSparse 与内存形态

## 先讲个场景

你给一个已经存了一百万个点的集合，临时加一列名叫 `tags` 的稀疏向量。你没给这批点重新上传 `tags`——它们本来就没有这个字段。随后你新建了一批点，带着 `tags` 写进去；优化器又在后台把一些老段合并、固化成只读段。此时你打开磁盘目录会看到一件怪事：有的段里 `tags` 有一份真实的落盘文件，有的段里 `tags` 什么文件都没有，但你查任何一个点时，`tags` 这一列的读取接口都能正常调用，不会报「字段不存在」。

再看另一个现象。查询稀疏向量时，代码并没有因为某个段用的是内存形态、另一个段用的是文件映射形态，就走两套完全不同的打分实现——它只在构造 scorer 时按枚举分派了一下，之后调用的是同一套稀疏打分逻辑。也就是说，存储形态在段内部换来换去，对上层「拿一个点的稀疏向量、算一次点积」这件事是完全透明的。

这两个现象的答案是同一个设计：qdrant 把稀疏向量的存储抽象成 `VectorStorageEnum` 里的三个变体——`SparseVolatile`（内存易失）、`SparseMmap`（文件映射可追加）、`EmptySparse`（空占位），三者共用同一个读取契约，由构造路径按段的当前状态选一个装进去。枚举本身不携带数据，只负责把具体后端包起来、按变体转发调用；所有 `insert_vector`、`delete_vector`、`flusher`、`is_cold` 都在枚举上做一次 `match`。所以"切换形态"在代码层面就是换一个枚举变体，调用方手里始终握着同一个 `VectorStorageEnum`，不需要知道背后是堆上的数组还是文件映射里的字节。这一页讲清楚这三种形态各自存什么、什么时候被选中、彼此怎么替换，以及为什么切换过程不需要改索引接口。

## 一句话职责

为稀疏向量提供三种可互换的存储后端——内存易失、mmap 可追加、空占位——统一挂在 `VectorStorageEnum` 上分派，让上层用同一套 `SparseVectorStorageRead` 契约读取，段在可写与只读之间推进时只换后端实例，不动索引与打分接口。

## 机制是什么

### 三种形态各自的角色

**`SparseVolatile`** 是纯内存形态。`VolatileSparseVectorStorage` 内部就是一个 `Vec<Option<SparseVector>>`：每个点偏移对应一个槽，没有向量就是 `None`，另外用一条 `BitVec` 记删除标记。它还有一个 `total_sparse_size` 字段，累计所有向量非零元素的个数，用来估算平均向量大小。它是"轻量、临时"的代名词——构造一个默认实例只要 `new_volatile_sparse_vector_storage()`，把 `VectorStorageEnum::SparseVolatile` 包出来即可。不过要注意：在实际的段构造路径里，新列的稀疏存储默认走的是 mmap 形态，这个内存形态更多出现在测试夹具、内部中间结构（如 batched reader、pipnn 草图）里。

**`SparseMmap`** 是主力落盘形态。`MmapSparseVectorStorage` 把向量交给 blobstore 管理，底层是 `MmapFs`，目录里分成 `store`（向量本体）和 `deleted`（删除标记位图）两块。它支持追加：`update_from` 从 `next_point_offset` 开始逐个接收新向量，同时更新删除标记与存储。关键在于它打开存储时用的是 `Populate::No`——源码注释写明"稀疏向量存储不需要被 populate，因为索引搜索阶段用不到它"。这跟稠密向量不同：稠密向量做 HNSW 搜索时要反复读原始向量算精确距离，值得预加载进内存；稀疏向量的打分主要走倒排索引，原始向量只在少数路径（如内部 scorer 重建）才读，所以不值得常驻预热。

**`EmptySparse`** 是空占位形态。`EmptySparseVectorStorage` 里没有向量数据，只有 `num_points` 和一个全 1 的 `deleted_bitvec`——所有点都被标记为已删除。它专门用于"不可变段上新增的稀疏命名向量"：段已经固化成只读，不可能再给每个老点补向量，于是放一个占位，保证 `total_vector_count` 与 id_tracker 的点数对齐。它不写磁盘文件，段加载时直接从配置重建。

### 为什么三者能共用一套读取契约

三种形态都实现 `SparseVectorStorageRead`，它提供 `get_sparse`、`get_sparse_opt`、`for_each_in_sparse_batch` 三个方法。上层拿到的都是 `SparseVector`（两列等长数组），不关心它来自堆上的 `Vec`、来自 blobstore 的一次 `get_value`，还是来自占位体的一个默认值。差异被封装在各自实现里：内存形态直接 `self.vectors.get(...).cloned()`；mmap 形态调 `storage.get_value::<P>(key, HwMetric::VectorIoRead)` 再把字节转成 `SparseVector`；空形态直接返回 `Ok(None)`。

### 切换不改接口的分派点

真正把"切换透明"落到实处的是 `raw_scorer.rs` 的 `new_raw_scorer` 分派：`VectorStorageEnum::SparseVolatile(vs)` 走 `raw_sparse_scorer_volatile(query, vs)`，而 `SparseMmap(vs)` 和 `EmptySparse(vs)` 都走 `raw_sparse_scorer_impl(query, vs)`。这里有一个容易误读的细节：三种形态并没有被合成一条完全相同的路径，volatile 用的是专门的 volatile scorer，另外两种共用通用 scorer。但在 scorer 之上，调用方看到的都是同一个 `Box<dyn RawScorer>`，接口完全一致。所以"切换不改索引接口"指的是抽象边界不变，而不是内部实现逐字相同。

<figure class="wiki-viz" data-viz="qdrant-sparse-storage-formats-layers" data-kind="layer-graph" data-title="稀疏三形态按段生命周期切换分层图"></figure>

## 数据结构长什么样

### VectorStorageEnum 里的三个稀疏变体

`VectorStorageEnum` 是一个大枚举，稠密、多向量、量化等形态都在里面，稀疏相关的三个变体是：

```rust
pub enum VectorStorageEnum {
    // ... 稠密与多向量变体省略 ...
    SparseVolatile(VolatileSparseVectorStorage),
    SparseMmap(MmapSparseVectorStorage),
    // ...
    EmptySparse(EmptySparseVectorStorage),
}
```

枚举本身不存数据，只负责把具体后端包起来并按变体分派。所有 `VectorStorageEnum` 上的方法——`insert_vector`、`delete_vector`、`flusher`、`files`、`is_cold`、`total_vector_count`——内部都是一场 `match`，把调用转发给对应后端。比如 `is_cold`：三个稀疏变体里，`SparseVolatile` 返回 false（在内存），`SparseMmap` 返回 true（在磁盘且冷），`EmptySparse` 返回 true。这正是"同一接口、不同物理属性"的体现。

### VolatileSparseVectorStorage 的字段

```rust
pub struct VolatileSparseVectorStorage {
    vectors: Vec<Option<SparseVector>>,
    deleted: BitVec,
    deleted_count: usize,
    total_vector_count: usize,
    total_sparse_size: usize,
}
```

`vectors` 按点偏移索引，写新向量时若 key 超出长度就 `resize` 补 `None`；`update_stored` 会同时维护 `total_sparse_size`：先减去被替换向量的非零数，再加上新向量的非零数，用 `saturating_sub`/`saturating_add` 防溢出。删除时把槽位 `take()` 成 `None`，并同步 `deleted` 位图与 `deleted_count`。整个结构随写入动态增长，没有文件句柄。

### MmapSparseVectorStorage 的字段

```rust
pub struct MmapSparseVectorStorage {
    storage: Blobstore<StoredSparseVector>,
    deleted: BitvecFlags<MmapFile>,
    deleted_count: usize,
    next_point_offset: usize,
}
```

`storage` 是 blobstore 实例，值类型是 `StoredSparseVector`；`deleted` 是文件映射的位标志，源码特别注明"结构会动态增长，可能小于实际向量数，不能依赖它的长度"；`next_point_offset` 是下一个追加位置（当前最大偏移加一）。目录约定是 `DELETED_DIRNAME = "deleted"` 与 `STORAGE_DIRNAME = "store"`。`open_or_create` 用 `deleted` 目录是否存在来判断是打开已有存储还是新建。

### StoredSparseVector 的落盘布局

mmap 形态里真正写进 blobstore 的不是 `SparseVector` 本身，而是 `StoredSparseVector`：

```rust
pub struct StoredSparseVector {
    pub indices: Vec<u8>,          // 压缩后的 u64 下标
    pub values: Vec<DimWeight>,    // 与下标等长的权重
}
```

`From<&SparseVector>` 的实现先把 u32 下标提升成 u64 存入临时数组，再用 `double_sort` 把下标与权重一起按下标排序（保持两列对齐），最后 `serialize_indices` 调 `delta_pack` 做差分打包。读取时 `TryFrom<StoredSparseVector>` 反向 `deserialize_indices`（`delta_unpack`）再逐个转回 u32。`decode_untrusted_bytes` 专门处理来自外部的字节（如点数据迁移），把畸形 blob 报成用户错误而不是服务错误，避免 WAL 重放时崩溃循环。

### EmptySparseVectorStorage 的字段

```rust
pub struct EmptySparseVectorStorage {
    num_points: usize,
    deleted_bitvec: BitVec,  // 全 1：每个向量都报删除
}
```

它只保留点数和一个全 1 位图。`set_num_points` 直接调整点数并把位图 resize 成全 1。`get_sparse` 返回默认空向量，`get_sparse_opt` 返回 `None`，`update_from` 直接返回错误——空存储不接受写入。

### 三形态的物理属性一览

把四个字段摆在一起看，三者的差异就很清楚：

| 形态 | 后端容器 | 删除标记 | 冷属性 `is_cold` | 磁盘文件 |
|---|---|---|---|---|
| `SparseVolatile` | `Vec<Option<SparseVector>>` | `BitVec`（内存） | false | 无 |
| `SparseMmap` | `Blobstore<StoredSparseVector>` | `BitvecFlags<MmapFile>` | true | `store/` + `deleted/` |
| `EmptySparse` | 无 | `deleted_bitvec`（全 1） | true | 无 |

`next_point_offset` 的初始化有个细节值得记下：`MmapSparseVectorStorage::open` 取 `deleted.get_bitslice().last_one()` 加一，与 `storage.max_point_offset()` 取 max，再兜底为 0。也就是说追加位置由"删除位图里最后一个置位"和"blobstore 里最大偏移"两者共同决定，不会因为删除标记比数据短而截断。创建时的 `storage_options` 来自 `storage_config(CreateOptions { page_size_bytes, block_size_bytes, compression: Compression::None })`，页大小与块大小都用默认值。

<figure class="wiki-viz" data-viz="qdrant-sparse-storage-formats-matrix" data-kind="matrix-grid" data-title="三形态是否可写可排序对照矩阵格图谱"></figure>

## 怎么实现的

### 选中哪种形态：段构造期的分叉

形态的选择发生在 `segment/vector_name_ops.rs` 的 `create_sparse_vector` 里。它先读 `id_tracker` 的 `total_point_count()` 作为现有点数，然后看段的 `appendable_flag`：

- 段可写时，索引类型选 `SparseIndexType::MutableRam`，存储走 `create_sparse_vector_storage`，后者按 `SparseVectorStorageType` 匹配——而 `SparseVectorStorageType` 目前只有 `Mmap` 一个变体，于是调用 `MmapSparseVectorStorage::open_or_create(path)`，包成 `VectorStorageEnum::SparseMmap`。
- 段不可写（只读）时，索引类型若配置成可追加就升级为 `Mmap`，否则用配置值；存储直接调 `new_empty_sparse_vector_storage(num_points)`，装一个 `EmptySparse` 占位。

这里有个关键护栏：不可写段不能用 `MutableRam` 索引，源码注释写得很直白——"Immutable segment can't use MutableRam, upgrade to Mmap"。原因是一个固化段没有后台写入路径去维护内存索引，只能用能落盘、能被搜索直接打开的 mmap 索引。

不管走哪条分支，构造完都会调 `vector_storage.prefill_deleted_entries(num_points)`，把存储条目数补齐到段的点数，新增条目全部标记为删除。这一步保证了"新加一列"之后，老点在稀疏列里是"存在但已删除"，而不是"根本没有这个偏移"，`total_vector_count` 与 id_tracker 才能对齐。

### mmap 形态的追加与刷盘

`MmapSparseVectorStorage::update_from` 是追加入口。它从 `next_point_offset` 开始，对每个输入向量：算出 `new_id`，把 `next_point_offset` 加一，用 `set_deleted(new_id, other_deleted)` 同步删除标记，再用 `update_stored(new_id, vector)` 写入。删除向量（`other_deleted = true`）只写标记不写数据。写完检查 `stopped` 标志，返回本次写入的偏移区间 `start_index..next_point_offset`。

`insert_vector` 用在随机写入场景：把 `VectorRef` 转成 `&SparseVector`，用 `debug_assert!(vector.is_sorted())` 断言下标已排序（排序责任在写入前的预处理），然后清删除标记、写数据。`delete_vector` 反过来：置删除标记、把存储里的值抹成 `None`。

`flusher` 返回一个闭包，先刷删除标志再刷 blobstore。顺序不能反——若先刷数据后刷删除标记，崩溃恢复时可能读到"数据已落盘但删除标记丢失"的中间态。

### 写入前的预处理链

稀疏向量从 API 到落盘要经过规范化。`StoredSparseVector::from` 已经在落盘时做了 `double_sort`；`insert_vector` 又用 `debug_assert` 要求进来的向量已排序。也就是说"下标有序"被当成上游契约：写入路径的 `preprocess`（在 `data_types/vectors.rs` 里）负责排序去重，存储层只做断言与差分编码，不重复排序。这避免了每个后端都排一遍的浪费。

### 读取路径上的透明性

上层通过 `SparseVectorStorageRead::get_sparse_opt` 读取。三个实现分别是：volatile 从 `Vec` 里 clone；mmap 从 blobstore `get_value` 拿字节再 `TryFrom`；empty 直接 `None`。`for_each_in_sparse_batch` 也各有实现——volatile 逐 key 调 `get_sparse::<Random>`；mmap 把 key 枚举后交给 `storage.read_values` 批量读。批量接口的存在让上层能一次处理一批点，而不必逐点跨边界调用。

### 形态切换时不改的东西

段从可写变只读时，索引与存储一起被重新构建：新的只读段用 mmap 索引 + mmap 存储（或对新列用 EmptySparse 占位）。无论哪种，上层持有的都是 `VectorStorageEnum`，打分入口都是 `new_raw_scorer`，查询接口都是 `SparseVectorStorageRead`。调用方看不到"这一列的存储从哪张表换到了哪张表"——这正是枚举分派加统一 trait 的价值。

<figure class="wiki-viz" data-viz="qdrant-sparse-storage-formats-mmap-diff" data-kind="state-diff" data-title="内存形态变mmap形态时数据落盘差异图"></figure>

## 一次操作里数据怎么变

### 新建稀疏列

给已有段加一列 `tags`：构造路径算出 `num_points`，可写段走 `MmapSparseVectorStorage::open_or_create`——`deleted` 目录不存在，进入 `create`，建 `store` 与 `deleted` 两块目录，blobstore 用 `Compression::None`（因为下标已用位打包自行压缩，不用内置压缩）。随后 `prefill_deleted_entries` 把条目补齐到 `num_points`，全部标删除。此时磁盘上有目录但几乎没有向量数据，查询 `tags` 得到空结果。

### 写入几个带 tags 的点

`insert_vector` 被逐个调用：向量先经预处理排序，断言 `is_sorted` 通过后，`set_deleted(key, false)` 清标记，`update_stored` 把 `SparseVector` 转成 `StoredSparseVector`（下标提升 u64、排序、`delta_pack` 差分），交给 blobstore 写入。此时数据在内存映射的文件里，还没落盘——要等 `flusher` 闭包执行，先刷删除位图，再刷 blobstore。

### 优化器固化段

后台优化把段合并成只读段。新段的 `appendable_flag = false`，`create_sparse_vector` 走另一个分支：索引升级为 `Mmap`，存储若配置仍是 `Mmap` 则同样 `open_or_create`，若这是新加的列则用 `EmptySparse` 占位。写入路径从"逐点 update"切换成"`update_from` 批量搬迁"——从旧段的迭代器取出所有向量，按 `next_point_offset` 顺序追加。搬迁结束后，新段自持一份完整的落盘存储。

### 查询稀疏向量

查询侧不关心形态。`new_raw_scorer` 看枚举：`SparseVolatile` 用一个 scorer 构造分支，`SparseMmap` 与 `EmptySparse` 共用另一个。随后倒排索引的 `SearchContext` 按批次累分，原始向量只在内部 scorer 需要重建时读取。形态对结果没有影响——同一个查询在不同形态的段上应得到相同分数（这是集成测试验证的不变量）。

### 删除一个点

删除时三个形态都不做物理擦除，只翻转标记。mmap 形态的 `delete_vector` 先 `set_deleted(key, true)`，再把 blobstore 里的值抹成 `None`；volatile 形态的 `set_deleted` 更新 `BitVec` 与 `deleted_count`，`update_stored` 把槽位 `take()` 成 `None` 并从 `total_sparse_size` 扣掉该向量的非零数；EmptySparse 本来就全是删除标记，无需额外动作。删除标记随 flusher 一起落盘，读取侧的 `is_deleted_vector` 据此过滤。这一步同样不触碰索引接口——删除只改存储状态，不改分派逻辑。对上层而言，删除前后拿到的 scorer 类型、查询入口、结果结构都完全一样，变化的只是向量是否参与打分。

## 关键取舍

**内存形态 vs mmap 形态。** `VolatileSparseVectorStorage` 读写都在堆上，速度快，但进程重启即丢，且没有按需分页；适合临时结构、测试、构建期中间态。`MmapSparseVectorStorage` 把数据放在文件映射里，可追加、可刷盘、重启可恢复，代价是读取要走一次 `get_value` 与反序列化；且刻意不 populate，冷启动首次访问会有页加载成本。

**为什么要 EmptySparse 占位而不是跳过这一列。** 如果把不可写段上的新列整个省掉，段的向量列表就不完整，`total_vector_count` 与 id_tracker 对不上，很多按偏移索引的逻辑会越界。用一个"全删除"的占位，让结构完整、接口可用，是最省的折中：它不占磁盘、不占内存，只保留一个位图来回答"这个偏移有向量吗"——答案永远是没有。

**差分编码 + 自行压缩，不用 blobstore 内置压缩。** `create` 时明确设 `compression: Compression::None`，因为 `StoredSparseVector` 已经用 `delta_pack` 对下标做了位打包。再做一次通用压缩是重复劳动，收益极小。

**volatile 走专用 scorer，其余共用通用 scorer。** 这不是"抽象泄漏"，而是性能取舍：volatile 的向量就在 `Vec` 里，专用 scorer 可以直接借用；mmap 的向量需要解码，通用 scorer 面向字节读取路径。两者对上暴露同一个 `RawScorer` trait，差异被吸收在构造阶段。

## 边界与常见误解

- **误解：三个形态的打分路径完全相同。** 实际上 `new_raw_scorer` 里 `SparseVolatile` 走 `raw_sparse_scorer_volatile`，`SparseMmap` 与 `EmptySparse` 走 `raw_sparse_scorer_impl`。接口相同不等于实现逐字相同——"切换不改接口"说的是抽象边界，不是内部调用树。

- **误解：EmptySparse 完全不占资源、可以当作列不存在。** 它确实不写文件，但 `deleted_bitvec` 仍随点数增长；而且它不实现写入——`update_from` 直接返回错误。把它当成可写存储会立刻报错。

- **误解：mmap 存储会被预热进内存。** 恰恰相反，`open` 里明确用 `Populate::No`，注释说"索引搜索阶段用不到"。这与稠密存储的 `populate` 行为不同，不要照搬稠密的经验。

- **误解：`deleted` 位图的长度就是向量总数。** 源码注释明确警告"结构会动态增长，可能小于实际向量数，不能依赖它的长度"。真正的总数是 `total_vector_count()` 或 `next_point_offset`，不是位图长度。

- **边界：`SparseVectorStorageType` 目前只有 `Mmap` 一个变体。** 配置里虽然留了枚举，但 `create_sparse_vector_storage` 的 match 只有一个分支。写文档或测试时不要假设存在"内存稀疏存储类型"的可配置项——内存形态是代码内部选择，不是对外配置项。

- **边界：排序责任在上游。** `insert_vector` 只用 `debug_assert` 检查 `is_sorted`，release 构建里这个断言会被编译掉。若上游没排序就写入，落盘的差分编码会基于乱序下标，读取后的倒排构建会出错。

## 源码落点

| 职责 | 路径 | 关键符号 |
|---|---|---|
| 统一枚举与分派 | `lib/segment/src/vector_storage/vector_storage_base.rs` | `VectorStorageEnum`、`SparseVolatile`、`SparseMmap`、`EmptySparse`、`is_cold` |
| mmap 存储实现 | `lib/segment/src/vector_storage/sparse/mmap_sparse_vector_storage.rs` | `MmapSparseVectorStorage`、`open_or_create`、`update_from`、`get_sparse_opt` |
| 内存存储实现 | `lib/segment/src/vector_storage/sparse/volatile_sparse_vector_storage.rs` | `VolatileSparseVectorStorage`、`total_sparse_size`、`update_stored` |
| 空占位实现 | `lib/segment/src/vector_storage/sparse/empty_sparse_vector_storage.rs` | `EmptySparseVectorStorage`、`set_num_points` |
| 落盘布局 | `lib/segment/src/vector_storage/sparse/stored_sparse_vectors.rs` | `StoredSparseVector`、`delta_pack`、`double_sort` |
| 段构造选择 | `lib/segment/src/segment_constructor/segment_constructor_base/vector_storage.rs` | `create_sparse_vector_storage`、`SparseVectorStorageType` |

## 参考

- [Qdrant 官方文档：稀疏向量](https://qdrant.tech/documentation/concepts/sparse/)
- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)
- [Qdrant 官方文档：混合查询](https://qdrant.tech/documentation/concepts/hybrid-queries/)
- [Rust mmap 与 blobstore 设计讨论](https://github.com/qdrant/qdrant/discussions)

## 与主核 / AI 的关系

这一页对应主核（多模态数据库内核 `engine/db/`）里的"存储后端可插拔"思想：稀疏向量的三种形态就好比主核里同一张逻辑表可以落在堆页、临时表或只读文件上，接口一致而物理属性不同。差别在于 qdrant 把选择权放在段构造期，用枚举静态分派，而主核更多依赖运行时目录选择。对 AI 工程而言，这套"抽象不变、后端可换"的结构很值得借鉴：检索系统的稀疏列常需要在构建期用内存、服务期用 mmap、冷启动用占位，若每次切换都要改调用方，索引层就会被存储细节绑死。qdrant 用 `VectorStorageEnum` + `SparseVectorStorageRead` 把这层耦合切开，让"形态随段生命周期推进而变"成为内部实现细节。
