---
project: diskann
feature: bftree-provider-assembly
title: "Bf-Tree Provider 装配：一套算法、三种存储、各自的键空间"
page_type: feature
schema_version: 2
refs:
  - path: diskann-bftree/src/provider.rs
    symbols: [BfTreeProvider, BfTreeProviderParameters, CreateQuantProvider, DataProvider, SetElement, StartPoint, BfTreePaths, SavedParams]
  - path: diskann-bftree/src/vectors.rs
    symbols: [VectorProvider, new_with_config, set_vector_sync, get_vector_into, total]
  - path: diskann-bftree/src/quant.rs
    symbols: [QuantVectorProvider, new_with_config, set_vector_sync, get_vector_into]
  - path: diskann-bftree/src/neighbors.rs
    symbols: [NeighborProvider, new_with_config, set_neighbors_internal, get_neighbors_unlocked, len_to_cell, cell_to_len]
  - path: diskann-bftree/src/lib.rs
    symbols: [NoStore, ConfigError, validate_record_size, bftree_insert, AccessError, TestCallCount]
  - path: diskann-bftree/src/id.rs
    symbols: [BfTreeId, validate_id_capacity, IdRange]
---

## 先讲个场景

团队要做一个能落盘、也写得进新向量的图索引。算法侧只调用 `DataProvider` 上的几个 trait：搜、剪、写邻接表、按 ID 取向量。今天向量放在内存数组里，明天要换成能透明溢写到磁盘的后端——如果每个存储后端都得改一遍 Vamana 的搜索与剪枝代码，这件事就不值得做。

DiskANN 的答案是 glue 层的策略 trait 与 provider 层的访问器。`BfTreeProvider` 是这条答案里"磁盘那一边"的一种装配：它把三棵相互独立的 Bf-Tree（全精度向量、可选的量化码、邻接表）塞进三个字段，再用 `CreateQuantProvider`、`SetElement`、`Delete`、`StartPoint`、`SearchStrategy` 等等一组 impl 把它们拼回一个 provider。换后端时，算法侧一行不改：`DiskANNIndex<BfTreeProvider<f32, NoStore>>` 与 `DiskANNIndex<BfTreeProvider<f32, QuantVectorProvider>>` 用的是同一套搜索代码，只是实例化的 provider 类型不同。

这一页讲清三件事：三层各自负责什么、三棵树的键与值怎么排、构造时哪些配置会被当场拒绝。

<figure class="wiki-viz" data-viz="f62-assembly-layers" data-kind="arch-layers" data-title="三层装配：算法侧只认 glue 策略，BfTreeProvider 把三棵树捏成一个 provider"></figure>
<iframe class="wiki-viz-frame" src="_viz/f62-assembly-layers.html" title="三层装配：算法侧只认 glue 策略，BfTreeProvider 把三棵树捏成一个 provider" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`BfTreeProvider<T, Q = QuantVectorProvider, I = u32>`（`diskann-bftree/src/provider.rs`）把 DiskANN 的 `DataProvider` 契约装配到 Bf-Tree 上：一份全精度向量存进一棵树，可选的量化码存进第二棵树，每个顶点的邻接表存进第三棵树；它的文档自述"uses the identity mapping between external and internal vector IDs"，并实现两种查询策略 `FullPrecision` 与 `Quantized`。

## 机制是什么

**三个字段，三棵树。** `BfTreeProvider` 的字段都在 `provider.rs` 里：`full_vectors: VectorProvider<T>`、`quant_vectors: Q`、`neighbor_provider: NeighborProvider<I>`，另有 `metric`、`graph_params`、`use_snapshot` 与 `locks: StripedLocks`。`T` 是向量元素类型（`f32`、`f16`、`u8`、`i8` 里选），`I` 是顶点 ID 类型（`u32` 默认，或 `u64`），`Q` 是量化 store 的具体类型：`QuantVectorProvider` 或 `NoStore`。

**每个 store 自己持有一棵 `bf_tree::BfTree`。** `VectorProvider` 的字段是 `vector_index: BfTree`；`QuantVectorProvider` 的是 `quant_vector_index: BfTree`；`NeighborProvider` 的是 `adjacency_list_index: BfTree`。没有共享树，没有公共键前缀：所以即使三棵树里都出现同一个数字 7，那是三个互不相干、互相也不可读的条目。

**三棵树的配置分别进来。** `BfTreeProviderParameters` 共有十个字段：`max_points`、`num_start_points`、`dim`、`metric`、`max_degree`、`vector_provider_config`、`quant_vector_provider_config`、`neighbor_list_provider_config`、`graph_params: Option<GraphParams>`、`use_snapshot: bool`。三个 `Config` 是 `bf_tree::Config`，调用者可分别给它们页大小、环形缓冲大小等——但 `use_snapshot` 会被统一覆盖（见下文）。

**契约 trait 在 provider 上逐个实现。** `DataProvider` 给 `InternalId = ExternalId = I`、`Context = DefaultContext`、`Error = ANNError`、`Guard = NoopGuard<I>`，`to_internal_id` 返回 `Ok(*gid)`；`HasId` 给 `Id = I`；`Delete` 实现硬删除；`SetElement<&[T]>` 分别针对 `QuantVectorProvider` 与 `NoStore` 两个 impl；`StartPoint<T>` 同样两份。访问器 `FullAccessor`、`QuantAccessor`、`FullPruneAccessor`、`QuantPruneAccessor` 是借用的临时对象：每个都持有 `&'a BfTreeProvider`、一个融合查询距离计算机与一个可复用的元素缓冲，生命周期不越过一次搜索。

**策略层在 `glue`。** `FullPrecision` 与 `Quantized` 是 diskann 核心的 glue 策略类型，BfTreeProvider 为它们实现 `SearchStrategy`、`PruneStrategy`、`InsertStrategy`、`MultiInsertStrategy`、`InplaceDeleteStrategy`；这些实现把 provider 字段按需包装成搜索、剪枝访问器。换后端时，算法侧只依赖这些 trait，不依赖具体类型。

**依赖关系。** `diskann-bftree` 依赖 `diskann` 核心（`DataProvider` 等 trait 与 `Graph` 算法需要的外部类型）、`bf_tree` crate、`bytemuck`、`diskann-quantization`（`Quantizer` trait）、`diskann-utils`。反方向不成立：core 不知道 BfTree 的存在。

**访问器怎样把三棵树落到同一个算法步骤上。** `FullAccessor<'a, T, Q, I>` 的字段是 `provider: &'a BfTreeProvider`、`computer: T::QueryDistance`、`element: Box<[T]>`；它在 `new` 里用 `T::query_distance(query, metric)` 把查询预处理成融合距离计算器，并预分配一个 `dim` 长的元素缓冲。`get_distance(id)` 实际做的是 `full_vectors.get_vector_into(id.as_index(), &mut self.element)`，成功后 `self.computer.evaluate_similarity(&self.element)`——**每次求距都是"读树到复用缓冲 + 评估"，没有单独的向量缓存**。`QuantAccessor<'a, T, I>` 的结构与之对称：`computer: QuantQueryComputer`（由 `quant_vectors.query_computer(query)` 得到）与 `element: Box<[u8]>`（长 `quantizer.bytes()`）；`get_distance(id)` 读压缩码进 `element`，再 `self.computer.evaluate(&self.element)`。两者的共同点是内部 ID 就是 `I`，调 `id.as_index()` 得到 `usize` 再进对应的树；`SearchAccessor::search_accessor` 在 `FullPrecision` 与 `Quantized` 两个策略下分别构造它们，返回的错误分别是 `Infallible` 与 `ANNError`。`expand_beam` 是访问器上的默认扩展循环：对候选邻居逐个求距，`allow_transient("skipping deleted vectors")` 让已删除或缺失的顶点被静默跳过。

**剪枝访问器。** `FullPruneAccessor` 与 `QuantPruneAccessor` 实现了 `glue::PruneAccessor`，字段包括借用来的 provider、一个 `element_ref` 与 `neighbors` 输出。剪枝时需要"给一批候选 ID 打分并给出对应向量"，所以 `fill`/`neighbors` 把候选的 ID 与距离写到调用方给的缓冲；`QuantPruneAccessor` 返回的向量视图是 `Opaque`（`Owned(Box<[u8]>)`），因为压缩码的格式只对量化器有意义。`PruneStrategy<BfTreeProvider<...>> for FullPrecision` 的 `prune_accessor` 直接构造 `FullPruneAccessor::new(provider, capacity)`，不接触底层树。

**访问器是一次性的。** 每次搜索新建一个 `FullAccessor`/`QuantAccessor`，它的 `get_distance` 因此可以对 `&mut self` 写自己的 `element` 缓冲。并发读不同顶点时，每个读者有自己的访问器与缓冲，不存在共享的可变状态——这是"读路径不取条带锁"的前提之一（另一个前提是 bf-tree 的 `read` 本身线程安全）。

## 数据结构长什么样

三棵树各有一套字节布局；**同一个"向量 ID"放进不同树、key 的宽度都可能不同**。记住一个总原则：树本身不存任何模式信息，每个条目的含义完全由持有它的那个 store 的构造函数参数（`dim`、`T`、`I`、`max_degree`、`quantizer.bytes()`）决定；换一组参数重开同一份字节，得到的解释就不同。这也是 `SavedParams` 要把这些参数与 `id_width` 一并落盘的原因。

<figure class="wiki-viz" data-viz="f62-key-layout" data-kind="struct-layout" data-title="三棵树各自的键与值布局：同一种向量 ID 放进不同树时，key 宽度与值长度各不相同"></figure>

下面逐棵列出字段级的细节。

**全精度向量树（`VectorProvider<T>`）。** 字段 `dim`、`max_vectors`、`num_start_points`、`vector_index: BfTree`。`total()` 返回 `max_vectors + num_start_points`。`set_vector_sync(i, v)` 三重校验：`v.len() == dim`、`i < total()`；随后 `key = bytemuck::bytes_of(&i)`——注意 `i` 是 `usize`，在 64 位平台是 8 字节小端——`value = cast_slice::<T, u8>(v)` 是 `dim × size_of::<T>()` 字节的原始切片。`get_vector_into(i, buffer)` 要求 `buffer.len() == dim`，查树后按 `LeafReadResult` 四分支返回。

字段上的几处细节值得单独点出：`num_get_calls: TestCallCount` 在测试构建里是真实原子计数器，在非测试构建里是空结构体、方法被编译器消掉；`starting_points::<I>()` 把 `max_vectors..total()` 的每个下标经 `try_from_index` 转成 `I`，某下标超出 `I` 可表示范围时返回"start point id {i} exceeds the id type's maximum"；`new_from_bftree` 允许从已有树重建 `VectorProvider`，用于快照加载路径，它不做配置校验因为树已在加载时验过。这些字段与构造器的关系是"数据在树里、维度与起点信息在包装器里"：树只存字节，不懂 `dim`，所以每次读写都要靠 `VectorProvider` 自己检查长度。

**量化码树（`QuantVectorProvider`）。** 字段 `quant_vector_index: BfTree`、`quantizer: Poly<dyn Quantizer>`。`set_vector_sync<T>(i, v)` 先把 `T::as_f32(v)` 转 `f32`，检查长度等于 `quantizer.full_dim()`，再 `quantizer.compress(vf32, OpaqueMut::new(quant_vector), ScopedAllocator::global())`；输出缓冲大小是 `quantizer.bytes()`。key 也是 `bytes_of(&i)`（`usize`）。`get_vector_into` 校验 `buffer.len() == quantizer.bytes()`，读出的字节只被当作 `Opaque` 交给 `QueryComputer`/`DistanceComputer` 解释，provider 本身不解析压缩格式。`quant.rs` 另有 `query_computer(query)`（用 `fused_query_computer`、`QueryLayout::FullPrecision`）与 `distance_computer()`，前者把查询向量预处理成能对压缩码求相似的评估器；评估器借用量化器的布局，所以量化器是 `Poly<dyn Quantizer>` 而不是泛型参数。`QuantQueryComputer::evaluate(&self, x: &[u8])` 把 `Opaque::new(x)` 交给 `evaluate_similarity`，错误转 `ANNError`。

**邻接表树（`NeighborProvider<I>`）。** 字段 `adjacency_list_index: BfTree`、`dim = 1 + max_degree`。key 是 `bytemuck::bytes_of(&vector_id)`，`I = u32` 时 4 字节，`I = u64` 时 8 字节。value 固定是 `dim` 个 `I` 单元：`[n0, n1, …, n_{k-1}, padding …, count]`——前 k 个是邻居 ID，最后一个单元由 `len_to_cell` 写入 `u32` 小端计数，中间未用到的单元不保证清零。读取时 `cell_to_len` 只取低 4 字节。没写过邻接表的顶点在树里**没有条目**（`NotFound`），读取时当空表。`len_to_cell` 与 `cell_to_len` 都用 `const { assert!(size_of::<I>() >= FOUR) }` 在编译期确认 `I` 容得下一个 `u32` 计数；`max_degree()` 返回 `(self.dim - 1) as u32`。`num_get_calls` 同样只在测试构建里计数（`#[cfg(test)]`），读与写都会 `increment()`。

三棵树还有一个共同的底层工具：`lib.rs` 的 `bftree_insert(tree, key, value)`。它把 `bf_tree::BfTree::insert` 的返回值收窄成 `Result<(), InsertError>`：`LeafInsertResult::Success` 变 `Ok(())`，`InvalidKV(s)` 变 `Err(InsertError(s))`。注释说明这样做的原因是 `insert` 返回的 `LeafInsertResult` 没有 `#[must_use]`，直接调用容易丢掉失败；crate 用 clippy 的 `disallowed_methods` 禁止直接调用 `bf_tree::BfTree::insert`，所有写入都必须过这个漏斗。

## 怎么实现的

### `new_empty` 里的快照开关：第二遍确认

再补一个容易漏看的细节：`new_empty` 改的是 `params` 的三个配置的**副本**（`mut params: BfTreeProviderParameters`），所以调用者手里的原始 `params` 不会被改写；随后每个 store 收到的是覆盖过的配置。三个 `use_snapshot(...)` 调用发生在任何 store 构造之前，顺序固定为全精度、邻接表、量化，但这只是调用顺序，不影响语义。加载路径（`load_with`）在重建 provider 时同样先读 `SavedParams`，把保存的 `use_snapshot` 与 `id_width` 与原参数核对，再把三棵树从快照文件重新打开——`load_bftree` 调 `BfTree::new_from_cpr_snapshot(snapshot_path, use_snapshot, None, None, None)`，配置从快照文件头重建，不再需要外部 `BfTreeParams`。这解释了为什么 `use_snapshot` 必须在构造时统一：保存时要按它决定每棵树是否走 CPR 快照；若三棵树各自开关不同，加载时按哪个开关重开就说不清了。

### 构造入口：`BfTreeProvider::new`

`new(params, start_points, quant_precursor)` 是带起点的主构造函数。第一件事是检查 `start_points.nrows() == params.num_start_points.get()`，不在则立即返回 `ANNError::message(format!(...))`；不匹配时连 store 都还没分配。随后调用 `Self::new_empty(params.clone(), quant_precursor)?`，再 `provider.set_start_points(Hidden(()), start_points)?`——`Hidden(())` 是 sealed 的构造令牌，`set_start_points` 只在 `StartPoint<T>` trait 里可见，避免外部调用者在构造后重设起点。

`new_empty` 的起点还允许为将来持久化加载路径复用：不传起点矩阵时，构造后的 provider 必须由调用方补设起点再搜索。

<figure class="wiki-viz" data-viz="f62-init-branch" data-kind="flow-chart" data-title="BfTreeProvider 初始化的分叉：行数、快照、容量、ID 宽度、记录尺寸逐层失败即返回"></figure>

### `new_empty` 第一步：用统一的 `use_snapshot` 覆盖三棵树

`BfTreeProvider::new_empty` 先把 `params.use_snapshot` 写进 `vector_provider_config`、`neighbor_list_provider_config`、`quant_vector_provider_config` 三个 `Config`（调用 `use_snapshot(bool)`），再分发它们。这样调用者即使给三个 Config 配了不同开关也会被统一——`use_snapshot` 是 provider 级决定。之后的 `save_bftree`/`load_bftree`（`save_with`/`load_with`）依赖这一不变量：`save_bftree` 在 `!use_snapshot` 时报"cannot snapshot a BfTree that was not configured with use_snapshot(true)"。

### 容量与 ID 宽度：`checked_add` 加 `validate_id_capacity::<I>`

第二件事是 `params.max_points.checked_add(params.num_start_points.get())`——失败返回 "max_points + num_start_points overflows usize"。把和记作 `id_capacity`，调 `crate::id::validate_id_capacity::<I>(id_capacity)?`。`validate_id_capacity`（`id.rs`）内部先 `let () = I::INDEX_CONVERSION_LOSSLESS;`——对 `u64` 这是 `assert!(usize::BITS >= u64::BITS)`，32 位目标上直接编译失败；对 `u32` 是默认的单位值，无作用。然后 `if let Some(last) = total.checked_sub(1)` 查 `I::try_from_index(last)` 是否为 `Some`，否则报 "provider capacity of {total} ids exceeds the maximum representable by the {N}-byte vertex id type"。`total == 0` 不报错。于是 `u32` provider 最多 `2^32` 个 ID，16 字节级别的 `u64` 在 64 位目标不受实际限制。

### 三个 store 各自的分配顺序与失败语义

`new_empty` 按字面顺序执行：

1. `quant_precursor.create(params.quant_vector_provider_config)?` 得到 `Q`。`CreateQuantProvider` 只为两类实现：`NoStore`（`create` 返回 `Ok(self)`，忽略配置）与 `Poly<dyn Quantizer>`（`QuantVectorProvider::new_with_config(self, bf_tree_config)`）。
2. `VectorProvider::new_with_config(max_points, dim, num_start_points, vector_provider_config)?`。
3. `NeighborProvider::new_with_config(max_degree, neighbor_list_provider_config)?`。
4. 组装字段：`metric`、`graph_params`、`use_snapshot`、`locks: StripedLocks::new()`。

每一步的 `?` 都让前面已经构造出的 store 随作用域析构。三个 store 的 `new_with_config` 都在调用 `BfTree::with_config(config, None).map_err(ConfigError)` 之前调用 `crate::validate_record_size`（`lib.rs`），所以记录放不下时会得到一条可读的错误而非底层模糊失败。

### 记录尺寸先验：`validate_record_size`

`lib.rs` 里的 `validate_record_size(provider_name, config, key_size, value_size)` 读取 `config.get_cb_max_record_size()`，要求 `key_size + value_size <= configured_max`；不满足就拼出 `"{provider_name}: cb_max_record_size ({configured_max}) is too small; a record requires {required} bytes ({key_size}-byte key + {value_size}-byte value); increase cb_max_record_size to at least {required}"`。三个调用点：

| store | provider_name | key 字节 | value 字节 |
|---|---|---|---|
| 全精度 | `"vector_provider"` | `size_of::<usize>()`（8） | `dim × size_of::<T>()` |
| 量化码 | `"quant_vector_provider"` | `size_of::<usize>()`（8） | `quantizer.bytes()` |
| 邻接表 | `"neighbor_provider"` | `size_of::<I>()`（4 或 8） | `(max_degree + 1) × size_of::<I>()` |

默认 `Config` 的 `cb_max_record_size` 是 1952；一个 `dim = 1536` 的 `f32` 向量（6144 + 8 = 6152 字节）用默认配置会被 `vector_provider` 断言拒绝。测试 `test_validate_rejects_undersized_vector_config`、`test_validate_rejects_undersized_neighbor_config` 把这两条钉住，`test_validate_accepts_valid_config` 验证正常值通过。

### 懒创建：邻接表不预填

`new` 把注释写在 `Ok(provider)` 上方：邻接表"are created lazily on first write"，`get_neighbors` 把 `bf-tree NotFound` 当空表，所以"no need to eagerly initialize an empty list for every id up front"，构造是 `O(num_start_points)` 而不是 `O(max_points)`。对十亿级、内存放不下的数据集这是必要的。`NeighborProvider::new_with_config` 不写任何条目；第一张空表由调用方通过 `set_neighbors(id, &[])` 触发。

### `set_element`：先全精度，后量化

`SetElement<&[T]> for BfTreeProvider<T, QuantVectorProvider, I>` 先 `let _guard = self.locks.lock(id.as_index());`，然后 `full_vectors.set_vector_sync` 为权威存储；成功后写 `quant_vectors.set_vector_sync`。源码注释把顺序的理由写明：若量化写失败，最坏情形只是全精度可见、量化检索暂不可达（良性），而不是"一个没有全精度背书的量化幽灵"。失败返回 `Err`；都成功返回 `NoopGuard::new(*id)`。`BfTreeProvider<T, NoStore, I>` 的 `set_element` 只写全精度。

### `delete` 是硬删

`Delete::delete` 同样先锁该 ID 的条带，再 `full_vectors.delete_vector(id.as_index())` 与 `quant_vectors.delete_vector(id.as_index())`。源码注释明确：向量数据在调用当时就从底层 bf-tree 不可逆地擦掉，因此 `InplaceDeleteMethod::VisitedAndTopK` 这种需要在删除提交后再读被删向量的策略与它不兼容；要用 `OneHop` 或 `TwoHopAndOneHop`——它们只需要邻接拓扑。

### 读完的字节与权限

`VectorProvider::get_vector_into` 读出的 `Found(read_size)` 会校验 `read_size as usize == size_of::<T>() * dim`；量化码同理校验 `quantizer.bytes()`；邻接表校验 `read_size as usize == self.dim * size_of::<I>()`，再验 `count` 不超过 `max_degree`。任何长度不符都是 `ANNError::message`，不是静默截断。

### 持久化接口与参数

`SaveWith<String>` / `LoadWith<String>`（针对 `NoStore` 与 `QuantVectorProvider` 两个 impl）把每棵树的 `bytes`、`max_record_size`、`leaf_page_size` 收进 `BfTreeParams`，汇总为 `SavedParams`（`max_points`、`frozen_points`、`dim`、`metric`、`max_degree`、`prefix`、`params_vector`、`params_neighbor`、`quant_params: Option<QuantParams>`、`graph_params: Option<GraphParams>`、`is_memory`、`use_snapshot`、`id_width`）。`id_width` 默认 4，老索引可被 `u32` provider 读回；`validate_loaded_id_params` 在加载时校验 `saved_params.id_width == size_of::<I>()` 与 `max_points + frozen_points` 的容量。

## 一次操作里数据怎么变

以 `BfTreeProvider::<f32, QuantVectorProvider>` 上的 `set_element(ctx, &37, v)` 为例，按源码顺序：

1. `BfTreeProvider::set_element` 取 `self.locks.lock(37.as_index())`，得到条带锁守卫 `_guard`。
2. `full_vectors.set_vector_sync(37, v)`：检查 `v.len() == dim`、`37 < total()`；`key = bytes_of(&37 as usize)`（8 字节小端），`value = v` 的 `dim × 4` 字节；`bftree_insert(&self.vector_index, key, value)` 把 key 37 的条目写成 `v`（或新建）。
3. `quant_vectors.set_vector_sync(37, v)`：`T::as_f32(v)` 得 `&[f32]`，长度等于 `quantizer.full_dim()`；`quantizer.compress` 写入 `quantizer.bytes()` 字节的缓冲；`bftree_insert(&self.quant_vector_index, key, &quant_vector)`——**key 是同一个 37，但在另一棵树里**。
4. 返回 `Ok(NoopGuard(37))`，`_guard` 在函数末尾 drop。

同一组数字在三棵树里各走各的路。拿 `I = u32`、`dim = 3`、`max_degree = 2` 走一遍簿记：`set_neighbors(37, &[5, 9])` 之后，邻接表树里 key 是 4 字节的 37，value 是 3 个 `u32` 单元——`5`、`9`、计数 `2`（`len_to_cell(2)` 把 `u32` 的 2 小端写进低 4 字节，其余 0），共 12 字节；读取时 `get_neighbors` 先按 `dim * size_of::<I>() = 12` 核对 `read_size`，再取 `count = cell_to_len(guard[2]) = 2`，`finish(2)` 把输出截到 2 个。随后 `set_element(ctx, &37, v)` 把同一数字 37 写进全精度树：key 是 `usize` 的 37（8 字节），value 是 `v` 的 12 字节原始切片；若带量化 store，量化树再收到 `usize` 的 37 与 `quantizer.bytes()` 字节的压缩码。三处写入互不覆盖：它们分别在 `adjacency_list_index`、`vector_index`、`quant_vector_index` 三棵树里，任何一棵的 key 都不会被另一棵读到。删除时 `full_vectors.delete_vector(37)` 与 `quant_vectors.delete_vector(37)` 只擦两棵向量树里的 key 37，邻接表条目的清理由算法层的 `inplace_delete` 另行处理。

对比 `BfTreeProvider::<f32, NoStore>`：第 3 步跳过，`quant_vectors` 字段是 ZST，没有树。对比直接 `set_neighbors(37, &[5, 9])`：完全不同的一棵树、key 宽 `size_of::<I>()`（`u32` 时 4 字节），value 是 `dim` 个 `I` 单元、最后一个是计数 2。删除同 ID 时两个向量树都删 key 37，而邻接表不在这里删——那由 `DiskANNIndex::inplace_delete` 的 `drop_adj_list` 负责。

再沿读方向走一遍。`FullPrecision` 策略下 `DiskANNIndex::search` 拿一个查询向量 `q`，调用 provider 上的 `search_accessor(q)`：`FullAccessor::new` 用 `T::query_distance(q, metric)` 预处理查询并分配一个 `element: Box<[T]>`。搜索循环每次对一个候选邻居 `u` 调 `get_distance(u)`：`u.as_index()` 作为 `usize` 下标，`full_vectors.get_vector_into` 用 `bytes_of` 拼出 key、在 `vector_index` 里 `read` 进 `element`，若返回 `Found` 且字节数等于 `dim × size_of::<T>()`，就 `computer.evaluate_similarity(&element)` 得出距离。整个读路径上没有 `locks.lock` 调用，也没有对树的写——这是与写路径的根本区别。最后返回的候选若含起点，`FullPrecision` 的后处理会把它们从输出里滤掉（`FullAccessor` 文档：`"start points are filtered from the final results"`）。

`Quantized` 策略下同一搜索换成 `QuantAccessor`：`new` 里 `quant_vectors.query_computer(q)` 构造 `QuantQueryComputer`，`element` 变成 `quantizer.bytes()` 长的 `Box<[u8]>`；`get_distance(u)` 读 `quant_vector_index` 的压缩码、交给 `computer.evaluate`。搜索结束后 `SearchPostProcessor = Rerank` 的 `post_process` 对每个候选再走一次 `full_vectors.get_vector_sync(n.id().as_index())` 做全精度重排，被删除或缺失的候选经 `allow_transient("stale candidate during rerank")` 跳过，其余按 `f32` 距离排序写进输出缓冲。所以 `Quantized` 策略并不是"从不读全精度树"——**搜索阶段不读，重排阶段读**；`FullPrecision` 策略的注释说搜索只用全精度，`Quantized` 的注释则说搜索、剪枝、插入都在量化空间、全精度只在后处理用。

## 关键取舍

**三棵树 vs 一张表。** 分开的好处是配置、校验、并发互不干扰：邻接表需要 `(max_degree + 1) × 4` 字节的记录，向量需要 `dim × 4`，一张表就得取两者的大者；分开也允许 `NoStore` 在编译期砍掉整条量化路径。代价是同一个顶点在三个地方各有一条记录，重复删除与失败后的一致性要靠调用顺序保证。

**强制统一的 `use_snapshot`。** 调用者没法只对邻接表开快照。源码注释的理由是让底层 bf-tree 与 provider 级开关总是一致：provider 自己的快照/恢复路径假设三个树同序。

**先验记录尺寸。** 不好的配置在构造时给出一条指明 store 名与所需字节数的错误，而不是在插入时才由底层报错。代价是 `cb_max_record_size` 必须跟 `dim`、`quantizer.bytes()`、`max_degree`、`I` 宽度一起调；改任何一个都得重算。

**身份映射省表。** 见 f63：ID 由调用方给、provider 查边界但不铸号。

**硬删而不是软删。** 见上文：要兼容 `inplace_delete` 时只能选不需要删后再读向量数据的策略。

**读时重读、写时双写。** 访问器每次求距都从树里读原始字节（只用复用缓冲省一次堆分配），没有独立的向量缓存；省掉的是"缓存失效"的复杂度，代价是重复访问同一顶点时仍然每次查树——查询热点要靠 bf-tree 自己的缓冲层。写侧 `set_element` 把向量同时写进全精度与量化两棵树，两次写入在同一把条带锁内先后完成，读取者却可能在两棵树之间看到不同的新旧版本，源码把它归为"瞬时、近似可接受"。

## 边界与常见误解

- **"三棵树共享同一个键空间、靠前缀区分。"** 不是。三棵树是三棵独立的 `BfTree`，每个各有一份 `Config`；同一 ID 在树 A 是 8 字节 `usize` key、在树 B 可能是 4 字节 `u32` key——它们之间没有任何关系，读取时也不会检查"另一棵树里有没有"。
- **"`new_with_config` 的第一件事是建树。"** 不是：`VectorProvider::new_with_config`、`QuantVectorProvider::new_with_config`、`NeighborProvider::new_with_config` 都是先 `validate_record_size` 再 `BfTree::with_config`。
- **"记录更少，校验用的 key 就是 `size_of::<I>()`。"** 全精度与量化码的 key 是 `usize` 索引（`bytes_of(&i)`），不是 `I`；校验也用 `size_of::<usize>()`。只有邻接表用 `size_of::<I>()`。
- **"`new` 会把所有顶点的空邻接表建好。"** 不会。`new` 的注释与 `NeighborProvider` 的 `new_from_bftree` 都说明懒创建；构造是 `O(num_start_points)`。搜索访问器对 `NotFound` 的处理由各 store 自定：邻接表当空表，全精度是瞬态错。
- **"给三个 `Config` 配不同的 `use_snapshot` 会生效。"** `new_empty` 会用 provider 级的 `use_snapshot` 盖写它们。
- **"`u32` 与 `u64` 只是宽度不同，行为一样。"** 邻接表的 value 长度、key 宽度、`BfTreeParams` 的记录尺寸、持久化里的 `id_width` 都随 `I` 变；`u64` 在 32 位目标上编译期被 `validate_id_capacity` 拒绝。
- **"`quant_vector_provider_config` 可以随便给。"** 量化码树记录长 `usize + quantizer.bytes()`；量化后字节数超过 `cb_max_record_size` 时在 `create` 阶段报 `quant_vector_provider` 错。`NoStore` 时这份配置被忽略。
- **"`Quantized` 策略从不读全精度向量。"** 搜索阶段的 `QuantAccessor` 只读量化码，但 `SearchPostProcessor = Rerank` 在返回前对候选逐个读全精度向量、重算距离并排序；被删或缺失的候选在这一步被 `allow_transient` 跳过。全精度树仍是权威存储。
- **"`SearchAccessor` 返回了错误就说明可以继续搜索。"** `FullPrecision` 的 `search_accessor` 返回 `Infallible`，`Quantized` 返回的 `QuantAccessor::new` 错误类型是 `ANNError`（来自 `query_computer(query)?`：查询转 `f32` 或预处理失败）；两者含义不同——前者不会失败，后者失败时本次搜索无法开始。真正的"瞬时错"来自 `get_distance` 的 `AccessError`（读取时已删除/缺失），由 `allow_transient` 决定处理。这三类错误不要混为一谈。
- **"`release` 也删东西。"** `BfTreeProvider` 的 `Delete::release` 返回 `std::future::ready(Ok(()))`，是空操作；删除只在 `delete` 里发生，且是硬删。`status_by_internal_id` 则是按"全精度树里能否读到向量"来回答：读得到 `Valid`，`RankedError::Transient` 回答 `Deleted`，其它错误原样返回。

## 源码落点

- `diskann-bftree/src/lib.rs`：`NoStore`、`ConfigError`、`validate_record_size`（104–120）、`TestCallCount`、`bftree_insert`（198–203，包掉 `LeafInsertResult::InvalidKV`）、`AccessError`、`VectorError`/`VectorUnavailable`。
- `diskann-bftree/src/id.rs`：`BfTreeId`（27–66，含 `INDEX_CONVERSION_LOSSLESS`、`from_index`、`try_from_index`、`as_index`、`id_range`）、`IdRange<I>`、`validate_id_capacity`（164–181）。
- `diskann-bftree/src/provider.rs`：`BfTreeProvider`（181–227，含 `locks` 上方的加锁协议注释）、`BfTreeProviderParameters`（229–268）、`new_empty`（288–330）、`new`（346–372）、`CreateQuantProvider`（550–575）、`DataProvider` impl（592–624）、`SetElement` 两个 impl（641–705）、`StartPoint`（740 起）、`FullAccessor`/`QuantAccessor`/`FullPruneAccessor`/`QuantPruneAccessor`、`BfTreeParams`/`QuantParams`/`SavedParams`（1633–1667）、`BfTreePaths`（1750）、`save_bftree`/`load_bftree`（1790–1811）、验证测试（3520–3564）。
- `diskann-bftree/src/vectors.rs`：`VectorProvider`（20–27）、`new_with_config`（31–54）、`total`（78–80）、`starting_points`（99–110）、`set_vector_sync`（129–148）、`get_vector_into`（150–199）、`delete_vector`（210–213）。
- `diskann-bftree/src/quant.rs`：`QuantVectorProvider`（34–38）、`new_with_config`（41–56）、`query_computer`/`distance_computer`（92–115）、`get_vector_into`（117–165）、`set_vector_sync`（181–209）。
- `diskann-bftree/src/neighbors.rs`：`NeighborProvider`（23–29）、`new_with_config`（37–48）、`get_neighbors`/`get_neighbors_unlocked`（94–173）、`set_neighbors_internal`（192–215）、`set_neighbors`、`append_vector`、`delete_vector`、`scratch`、`NeighborAccessor`、`len_to_cell`/`cell_to_len`（363–378）。

- **两个访问器的计算机不同。** `FullAccessor` 的 `computer` 是 `T::QueryDistance`（由 `T::query_distance(query, metric)` 造），`QuantAccessor` 的 `computer` 是 `QuantQueryComputer`（由 `quant_vectors.query_computer(query)` 造、内部持 `QueryComputer<GlobalAllocator>`）。前者的 `evaluate_similarity(&self.element)` 直接拿 `&[T]`；后者的 `evaluate(&self.element)` 拿 `&[u8]` 并包成 `Opaque::new(x)`。这两个 `get_distance` 的错误处理也不同：前者 `get_vector_into(...).map(|_|...)` 保留 `AccessError`，后者把 `evaluate` 的 `ANNError` 经 `map_err(RankedError::Error)` 升级为致命错、而 `get_vector_into` 的 `AccessError` 原样返回。
- **校验先于建树。** `VectorProvider::new_with_config`、`QuantVectorProvider::new_with_config`、`NeighborProvider::new_with_config` 都是先校验再建树；`NoStore` 的 `create` 不校验任何配置。
- **`max_points` 不含起点。** `BfTreeProvider::max_points()` 返回 `full_vectors.max_vectors`（不含起点）；`total()` 才是含起点的上界。`BfTreeId::id_range(total)` 生成的迭代器覆盖 `0..total`，`BfTreeProvider::iter()` 与 `IntoIterator for &BfTreeProvider` 都用它，文档写的是"including start points (even if they are deleted)"。

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)
- [Bf-Tree 论文（Microsoft Research）](https://www.microsoft.com/en-us/research/publication/bf-tree-a-modern-read-write-optimized-replacement-for-the-b-tree/)
- 本系列：[e01-bftree-provider.md](e01-bftree-provider.md)（BfTreeProvider 早期概览）、[f63-bftree-provider-id-mapping.md](f63-bftree-provider-id-mapping.md)、[f64-bftree-adjacency-striped-locks.md](f64-bftree-adjacency-striped-locks.md)。

## 与主核 / AI 的关系

**对写索引的开发者**：装配就是选三个参数——`I` 用 `u32` 还是 `u64`（决定上限与记录字节）、`Q` 用 `NoStore` 还是 `Poly<dyn Quantizer>`（决定是否有第二棵树）、三个 `Config` 的 `cb_max_record_size` 是否够（`dim`、`max_degree`、`quantizer.bytes()` 一改就要重算）。构造错误会把 store 名和所需字节数写进消息，按它调即可。

**对文章里的"一次遍历不会串类"**：那是三棵独立树的必然结果，不是键前缀的功劳；三棵树间也没有跨树事务——`set_element` 的"先全精度后量化"是最小二限制的补偿。

**对 AI 知识库**：每页的图和 refs 都对着 `diskann-bftree/src/*.rs` 核实；`BfTreeProviderParameters` 的十个字段名、三处 `validate_record_size` 的 provider_name 字符串、`new_empty` 的覆盖顺序都以源码为准。

**而有一处主核明显更强**：PostgreSQL 的 `pg_class.relpages`、`pg_locks`、`pg_stat_statements` 让 DBA 能从外部查询"这棵树多大、谁在等锁、刚才那条查询读了几页"；BfTreeProvider 的三棵树与 `StripedLocks` 都是进程内结构，构造参数之外没有可查询的视图。写 Wiki 时只能靠源码与测试（`TestCallCount` 只在 `cfg(test)` 里计数）来回答运行期问题，这也是本页把"以源码为准"放在每个结论后面的原因——尤其是访问器的 `get_distance` 会重读全精度做重排这一点，单看策略注释很容易误以为 `Quantized` 完全不碰全精度。
