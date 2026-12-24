---
project: diskann
feature: bftree-quantized-vector-store
title: "Bf-Tree 量化向量存储：量化码一棵树、全精度一棵树，重排只是可选后处理"
page_type: feature
schema_version: 2
refs:
  - path: diskann-bftree/src/quant.rs
    symbols: [QuantVectorProvider, QuantQueryComputer, new_with_config, query_computer, distance_computer, get_vector_into, set_vector_sync, delete_vector, full_dim]
  - path: diskann-bftree/src/vectors.rs
    symbols: [VectorProvider, new_with_config, set_vector_sync, get_vector_into, get_vector_sync, delete_vector]
  - path: diskann-bftree/src/provider.rs
    symbols: [BfTreeProvider, BfTreeProviderParameters, counts_for_get_vector, QuantAccessor, Rerank, Quantized, FullPrecision, post_process, SetElement, StartPoint, Delete]
  - path: diskann-bftree/src/lib.rs
    symbols: [bftree_insert, validate_record_size, NoStore]
  - path: diskann/src/provider.rs
    symbols: [DataProvider, SetElement, NeighborAccessor]
---

## 先讲个场景

假设你把一百万个 128 维的 `f32` 向量交给 `BfTreeProvider`，并且没有选用 `NoStore`。每条全精度向量是 512 字节，而球形量化器压出来的一条码可能只有几十字节；`BfTreeProviderParameters` 里恰好给了两份独立的 `bf_tree::Config`：`vector_provider_config` 和 `quant_vector_provider_config`，再加一份 `neighbor_list_provider_config`。问题来了：插一个点，数据到底写进哪棵树？查询时，距离是在码上算还是在原向量上算？如果两种都写、两种都能查，为什么不干脆只留一棵树？带着这三个问题读 `diskann-bftree/src/quant.rs` 和 `provider.rs` 里的 `Quantized` 策略，你会发现一个反直觉的事实：**这个 provider 并没有把「先取码、再重排」写死在一次搜索里**——`Quantized` 的策略只负责用 `QuantAccessor` 在码树上算距离，真正的「取全精度重排」来自独立挂接的 `Rerank` 后处理（`Quantized` 的默认 pipeline 只是恰好把它挂上了）。如果只看默认路径，读者会把这件事理解成负担；分开配置树和策略之后，就能分别检查哪些操作需要全精度、哪些候选仍值得为它作一次读取。

<figure class="wiki-viz" data-viz="diskann-f65-two-store-hierarchy" data-kind="cache-hierarchy" data-title="两棵树各管一种表示：码树供粗筛，全精度树只给候选重排"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f65-two-store-hierarchy.html" title="两棵树各管一种表示：码树供粗筛，全精度树只给候选重排" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`QuantVectorProvider` 把"球形量化器压缩后的字节串"按内部 ID 存进第三条 Bf-Tree，与 `VectorProvider` 的全精度树并列；`BfTreeProvider` 的 `Quantized` 策略用 `QuantAccessor` 只在这棵码树上做距离运算，而 `Rerank` 是另一个可选择挂接的重排步骤。

## 机制是什么

**两棵树，各管一种表示。** `BfTreeProvider<T, Q, I>` 有三个与数据有关的字段：`full_vectors: VectorProvider<T>`、`quant_vectors: Q`（默认 `QuantVectorProvider`，或 `NoStore`）、`neighbor_provider: NeighborProvider<I>`。`Q == NoStore` 时量化路径在编译期关掉（见 `DefaultPostProcessor` 与 `Quantized` 的 `impl` 都只对 `QuantVectorProvider` 存在）。`NoStore` 的 `set_element`、`StartPoint::set_start_points` 都只写全精度树。

**写入：先全精度，后码。** `SetElement<&[T]> for BfTreeProvider<T, QuantVectorProvider, I>` 先 `full_vectors.set_vector_sync`，再 `quant_vectors.set_vector_sync`。注释把顺序写成协议："Full-precision is written first as the authoritative store"——万一码写失败，最坏是"可达但暂不在量化检索里"的良性状态，而不是"有码没向量"的幽灵条目。`set_start_points` 同理，起点也两棵都写。

**读码。** `QuantAccessor` 在 `new` 时用 `quant_vectors.query_computer(query)` 建一个 `QuantQueryComputer`，并准备 `quantizer.bytes()` 长的缓冲区。`get_distance(id)` 调 `quant_vectors.get_vector_into(id, &mut element)`，再 `computer.evaluate(&element)`，即 `evaluate_similarity(Opaque::new(x))`。

**读原向量。** `Rerank::post_process` 对每个候选 `provider.full_vectors.get_vector_sync(n.id().as_index())`，用 `T::distance(provider.metric, ...)` 算全精度距离，`sort_unstable_by(fast_distance)` 后 `output.extend`。注意这条路径用 `get_vector_sync`（分配 `Vec<T>`），而不是 `get_vector_into` 复用缓冲。

**一个诚实的纠偏。** `provider.rs` 顶部文档（约第 81–84 行）说 `Quantized` "Post-processing copies candidate IDs forward without reranking. Fastest option — full-precision vectors are not touched at query time."。对照 `DefaultPostProcessor for Quantized`（约第 1454 行）：它是 `glue::Pipeline<glue::FilterStartPoints, Rerank>`；全精度侧 `FullPrecision` 的后处理才是 `Pipeline<FilterStartPoints, CopyIds>`。两者都过滤起点，但后者只抄 ID，前者会取原向量重排。所以清单说法"查询时先取码算距离再按需取全精度重排"在**默认 `Quantized` 策略**下成立；顶部文档那句"not touched at query time"与 `Rerank` 的文档（"reranks quantized search results using full-precision distances"）冲突，**以代码为准：默认路径会读全精度向量做重排**。另有 `InplaceDeleteStrategy for Quantized` 的 `SearchPostProcessor = Rerank`，删除重剪同样走重排。

**读计数。** `counts_for_get_vector()` 返回 `(full_vectors.num_get_calls, quant_vectors.num_get_calls)`——两条取数路径各有独立计数器（测试用 `TestCallCount`），"取了多少次码、取了多少次原向量"可以直接观测。

**为什么码能比原向量小一个数量级。** 球形量化器把向量先做归一化并投影到球面，再用一组潜码近似方向；`SphericalQuantizer::train` 接收训练矩阵与随机源，产出可 `compress` 的量化器，`bytes()` 给出每条码的字节数。`QuantVectorProvider` 不关心内部怎么编码——它只把它当成定长字节串。这意味着同一棵树可以装任意位宽的球形量化器，记录大小只在 `new_with_config` 时由 `quantizer.bytes()` 一次性确定。

**参数与持久化。** `BfTreeProviderParameters` 的 `dim` 是**全精度**维度；量化的字节数由 `quantizer.bytes()` 给出。`save_with` 把 `params_vector`、`params_neighbor`、`quant_params` 三段写入 `SavedParams` JSON，另存 `quant_data.bin`（量化器序列化）。`Validate_record_size` 在 `new_with_config` 里按 `size_of::<usize>()` 与 `quantizer.bytes()` 校验，防止码比树允许的记录还大。

## 数据结构长什么样

**三条记录，同构于两棵树。** 以 `T = f32`、`dim = 128`、量化码 `quantizer.bytes() = 32` 为例（32 是示意，实际由球形量化器的位宽和维度决定，不要当常量）：

| 树 | key 字节 | value 字节 | 大小关系 |
|---|---|---|---|
| `full_vectors` | `bytemuck::bytes_of(&i)`（`usize`，8 字节） | `128 × 4 = 512` 字节，`T` 的原始小端表示 | `dim * size_of::<T>()` |
| `quant_vectors` | 同一个 `i`，同样的 8 字节 | `quantizer.bytes()` 字节，球形量化器产出的码 | 由量化器决定，与 `dim` 脱钩 |
| `neighbor_provider` | 同一个 `i` | `(max_degree + 1) * size_of::<u32>()` 字节 | 邻接表，见 f64 |

**字段布局。** `QuantVectorProvider` 只有 `quant_vector_index: BfTree`、`quantizer: Poly<dyn Quantizer>`、`num_get_calls: TestCallCount`——**不存向量、不存维度、不存训练参数之外的东西**；维度信息在量化器里，`full_dim()` 就是 `quantizer.full_dim()` 的转发。`VectorProvider<T>` 存 `dim`、`max_vectors`、`num_start_points`、`vector_index: BfTree`、`num_get_calls`、`_phantom`；`total() = max_vectors + num_start_points`，起点 ID 落在 `max_vectors..total()`。

**`QuantAccessor` 的字段。** `provider: &BfTreeProvider<T, QuantVectorProvider, I>`、`computer: QuantQueryComputer`、`element: Box<[u8]>`（长度 `quantizer.bytes()`）。`FullAccessor` 对应地用 `Box<[T]>`（长度 `dim`）和 `T::QueryDistance`。**两条路径的缓冲区一个是字节一个是元素，长度口径不同**。

**`Rerank` 是零大小结构。** `pub struct Rerank;` 没有任何字段——它只携带类型信息，状态全在 `accessor.provider.full_vectors` 与 `accessor.provider.metric` 上。

**`BfTreeProviderParameters` 里与量化有关的两项。** `quant_vector_provider_config: Config` 决定码树的页大小、记录上限与内存/磁盘模式；`vector_provider_config` 是全精度树的 Config。三份 Config 各自独立，默认都是 `Config::default()`（见 `provider.rs` 的示例代码），但注释提醒 `bf-tree` 对循环缓冲大小有下限：缓存模式要 `>= 4 * leaf_page_size`，非缓存要 `>= 2 * leaf_page_size`。这个约束对三棵树都适用；`validate_record_size` 只校验单条记录是否放得下，不校验循环缓冲。

**球形量化器从哪来。** `CreateQuantProvider for Poly<dyn Quantizer>` 的 `create(self, bf_tree_config)` 把量化器交给 `QuantVectorProvider::new_with_config`。构造函数里先 `validate_record_size("quant_vector_provider", &config, size_of::<usize>(), quantizer.bytes())` 再 `BfTree::with_config(config, None)`。`quant.rs` 的测试辅助 `create_test_quantizer(dim)` 用 `SphericalQuantizer::train(..., TransformKind::Null, SupportedMetric::SquaredL2, PreScale::None, &mut rng, GlobalAllocator)?.as_quantizer::<1>()`——注意这是 `#[cfg(test)]` 的辅助函数，生产代码里量化器由调用方传入。

**`bftree_insert` 的语义。** `lib.rs` 的 `bftree_insert(tree, key, value)` 只把 `LeafInsertResult::Success` 映射成 `Ok`，其余 `InvalidKV(s)` 变成 `InsertError`；`VectorProvider::set_vector_sync` 与 `QuantVectorProvider::set_vector_sync` 都经过它。所以对同一个 ID 重复写入是覆盖语义，不分配新 key。

**量化树里存的是什么、不存什么。** 每条记录只有两样东西：`key = bytemuck::bytes_of(&i)` 与 `value = compress(v)`。没有维度、没有量化器标识、没有校验和；`get_vector_into` 只验 `read_size == quantizer.bytes()`。如果有人拿一棵用 2 位量化器写的树、配一个 4 位量化器的 `QuantVectorProvider` 去读，读到的长度对不上就会报错；**量化器与树内容必须匹配**，这一点由 `BfTreeProvider` 的保存/加载流程（`SavedParams` + `quant_data.bin`）来保证，而不是由树自己记录。

**`NoStore` 与 `QuantVectorProvider` 之外没有第三种"只码不全精度"的 provider。** `BfTreeProvider<T, Q, I>` 的 `full_vectors` 类型固定是 `VectorProvider<T>`，`quant_vectors` 才是 `Q`。也就是说，`Q` 可以是 `NoStore` 或 `QuantVectorProvider`，**但全精度树始终存在**——这个 provider 的设计前提是"全精度是权威，码是可选的加速层"。如果想不要全精度树，只能用别的 provider（例如 Garnet 的 `XNOQUANT_*` 变体，那是另一条路径，见 f66）。

**两个 provider 的"维度"不是同一个东西。** `VectorProvider::dim()` 是全精度元素个数；`QuantVectorProvider::full_dim()` 是量化器记住的原始维度，而它自己并没有 `dim()` 方法（量化的"长度"用 `quantizer.bytes()` 表达）。读代码时容易把 `vector.dim` 与 `quant.full_dim` 当成同一个字段，实际上一个是树里 value 的元素数，一个是量化器的构造参数。`BfTreeProvider::dim()` 转发的是 `full_vectors.dim()`。

**`Owned` 与 `Opaque`。** `provider.rs` 里的 `Owned(Box<[u8]>)` 是量化剪枝访问器持有的码副本，实现 `Reborrow` 以给出 `Opaque` 视图（`Reborrow::Target`）；球形量化器的距离接口收 `Opaque`，所以剪枝时要先把码从树上读进 `Owned` 再交给量化器。这与 `QuantAccessor` 的 `Box<[u8]>`（从树读到缓冲）同构，只是所有权不同：一个是剪枝访问器长期持有的候选集合，一个是搜索访问器复用的单条缓冲。**两条路径复用同一套 `get_vector_into`，读到的都是码而不是原向量**。

## 怎么实现的

### 一、两条写路径：`set_vector_sync` 的分工

`VectorProvider::set_vector_sync(i, v)` 先检查 `v.len() != self.dim`，再检查 `i >= self.total()`（起点也占 `total()` 里的位），然后 `bftree_insert(&vector_index, bytes_of(&i), cast_slice::<T, u8>(v))`。`QuantVectorProvider::set_vector_sync<T>(i, v)` 走另一套：把 `v` 转成 `&[f32]`（`T::as_f32`），校验 `len == full_dim()`，再 `quantizer.compress(vf32, OpaqueMut::new(quant_vector), ScopedAllocator::global())` 压到 `quantizer.bytes()` 长的缓冲里，最后 `bftree_insert`。注意 `QuantVectorProvider` 的写入**不检查 `i` 是否越界**——它没有 `max_points` 字段，ID 合法性由上层 `BfTreeProvider` 的容量校验与 `SetElement` 的 `locks.lock(id)` 负责；这一点是"码树只管字节，不管容量"的设计。

### 二、`SetElement` 里的写顺序与错误语义

`BfTreeProvider` 的 `set_element` 先 `self.locks.lock(id.as_index())`（条带锁，见 f64），再写全精度、再写量化。量化写失败时源码留着 `debug_assert!(false, "quant write failed after full-precision success: {err}")` 并返回 `Err(err)`——debug 构建会断言失败，release 构建把错误交回调用方，而全精度树此时已经是新值。**没有回滚**；注释把这种"全精度新、量化旧或缺失"称为良性。`delete` 则反过来：先删全精度、再 `quant_vectors.delete_vector(id.as_index())`，并且 `DeleteQuant` trait 的注释直接写 "Hard deletes: vector data is immediately and irrecoverably erased"。`NoStore` 的 `DeleteQuant::delete_vector` 是空操作。

### 三、`Quantized` 策略与 `QuantAccessor`

`impl SearchStrategy for Quantized` 的 `search_accessor` 直接 `QuantAccessor::new(provider, query)`。`QuantAccessor::new` 调 `provider.quant_vectors.query_computer(query)`：`quant.rs` 里 `query_computer` 先把 `query` 经 `T::as_f32` 转成 `&[f32]`，再 `quantizer.fused_query_computer(&query_f32, QueryLayout::FullPrecision, true, GlobalAllocator, ScopedAllocator::global())`——`QueryLayout::FullPrecision` 指查询侧用全精度，码侧是压缩表示，这是球形量化的标准用法。

`QuantAccessor::get_distance(id)` 先 `quant_vectors.get_vector_into(id, &mut element)`。`get_vector_into` 校验 `buffer.len() == quantizer.bytes()`，然后 `quant_vector_index.read(bytes_of(&i), buffer)`，把 `LeafReadResult` 映射成四种：`Found(read_size)` 校验 `read_size == expected`，否则报 "marked as found but has size …"；`Deleted` → `Transient(VectorUnavailable { err: VectorError::Deleted })`；`NotFound` → `Transient(VectorUnavailable { err: VectorError::NotFound })`；`InvalidKey` → 普通 `Error`。这样"被删的码"在搜索里可以被 `allow_transient` 吞掉，不会中断整次查询。

### 四、`QuantPruneAccessor` 与插入的量化空间

`Quantized` 的 `PruneStrategy::prune_accessor` 返回 `QuantPruneAccessor::new(provider, capacity)`；`QuantPruneAccessor` 的 `neighbors()` 读邻接表，`fill()` 用 `quant_vectors.get_vector_into` 把候选的码读进 `Owned` 再交给剪枝。`InsertStrategy::insert_search_accessor` 也返回 `QuantAccessor`——**插入时的邻居搜索与剪枝都在量化空间完成**，不碰全精度树。`MultiInsertStrategy` 的 `seeded_prune_accessor` 返回 `QuantPruneAccessor`，`finish` 是 `Ok(())`（没有种子叠加）。

### 五、`Rerank` 的逐步展开

`Rerank::post_process` 的签名对 `QuantAccessor<'a, T, I>` 与 `&[T]` 泛型。函数体：`let f = T::distance(provider.metric, Some(provider.full_vectors.dim()));`，建 `let mut reranked = Vec::new();`，对 `candidates` 的每个 `n` 调 `provider.full_vectors.get_vector_sync(n.id().as_index())`，用 `.allow_transient("stale candidate during rerank")` 过滤被删/缺失的候选（`Ok(None)` 直接跳过），成功的 `push(Neighbor::new(*n.id(), f.evaluate_similarity(query, &vec)))`；最后 `reranked.sort_unstable_by(neighbor::ord::fast_distance)` 与 `output.extend(reranked)`。这里用的是 `get_vector_sync`——每条候选分配一次 `Vec<T>`，不是复用 `FullAccessor::element` 那种 `get_vector_into`。

### 六、`counts_for_get_vector`：把 IO 变成可断言的事实

`BfTreeProvider<T, QuantVectorProvider, I>` 的实现返回 `(self.full_vectors.num_get_calls.get(), self.quant_vectors.num_get_calls.get())`；`BfTreeProvider<T, NoStore, I>` 返回 `(…, 0)`。`num_get_calls` 是 `TestCallCount`，在 `get_vector_into` 里 `.increment()`。`diskann-bftree/src/provider.rs` 的测试（如 `test_quantized_index_search`、`test_quantized_index_multi_insert_search`）用它来断言"量化搜索真的只读码"或"重排真的读了原向量"。**这是源码里唯一把两级取数差异暴露给测试的手段**；生产路径没有统计报表。

### 七、unavailable 的条目与删除

`test_quantized_delete_and_search` 与 `provider.rs` 的 `Delete` 注释说明：`Delete::delete` 调用 `full_vectors.delete_vector` 与 `quant_vectors.delete_vector`，两棵树同时删；之后搜索若从某邻居的邻接表走到已被删的 ID，`get_distance` 拿到 `AccessError::Transient`，`allow_transient("skipping deleted vectors")` 跳过它。这就是 f56 软删/硬删在本 provider 里的落点：Bf-Tree 是硬删。

### 八、持久化里两棵树的对称性

`save_with`（`SaveWith<String> for BfTreeProvider<T, QuantVectorProvider, I>`）依次 `save_bftree(self.full_vectors.bftree(), …)`、`save_bftree(self.neighbor_provider.bftree(), …)`、`save_bftree(self.quant_vectors.bftree(), …)`，还校验 `full_vectors.config().is_memory_backend()`、`neighbor_provider.config().is_memory_backend()` 与 `quant_vectors.config().is_memory_backend()` 三者一致（`debug_assert_eq!`）。`load_with` 按 `SavedParams` 重建两棵树，并用 `try_deserialize` 从 `quant_data.bin` 还原量化器。**量化器的状态不在这三棵树里，是一个独立的二进制文件**。

### 九、量化器的线程安全与计数

`TestCallCount` 在 `VectorProvider` 里是 `pub(super)`，在 `QuantVectorProvider` 里也是 `pub(super)`——两者由 `BfTreeProvider` 汇总。`QuantAccessor` 持 `&BfTreeProvider`，多个查询各自建 `QuantAccessor`，共享同一棵 `BfTree` 的并发读由 bf-tree 内部保证。`Rerank` 在 `post_process` 里新建局部 `Vec`，不与其他查询共享。

**搜索的每一步读什么。** `QuantAccessor::starting_points` 返回 `provider.starting_points()`，`start_point_distances` 对每个起点调 `get_distance`——这一步读的是**起点在量化树里的码**（起点也写进了两棵树）。`expand_beam` 先 `neighbor_provider.get_neighbors` 拿到某个节点的邻接表（邻接树的一次读），再对每个邻接 ID 调 `get_distance`，即量化树的一次读。也就是说**每一步「展开」都是"一条邻接表 + 若干条码"的组合，全精度树一次也不读**。搜索收敛之后，`post_process` 才进入 `Rerank`，对候选逐个 `get_vector_sync` 读全精度向量。如果你把 `counts_for_get_vector` 的两项画成随时间增长的曲线，量化侧在读阶段线性上升，全精度侧直到后处理才开始跳——**这条时间差就是"两级取数"的全部含义**。

**剪枝也读码。** 插入时若一个节点的邻接表超出容量，`robust_prune_list` 会经由 `QuantPruneAccessor` 读候选的码（`get_vector_into` 进 `Owned`），用球形量化距离做遮挡判断；`FullPruneAccessor` 则读 `full_vectors` 的原向量。所以选择 `Quantized` 策略不仅影响搜索，也影响插入时剪枝的读取来源；同一个 `BfTreeProvider` 可以同时被 `Quantized` 与 `FullPrecision` 两种策略使用，只是两者对同一批数据给出不同的图结构——这是近似算法的自由。

**为什么 `Rerank` 每候选一次读而不是批量。** 全精度树是同一棵 `BfTree`，`Rerank` 的循环里对每个候选调 `get_vector_sync`，每次一次 `read`。源码没有在这里做批量读接口——`bf-tree` 的那棵树没暴露 multi-get，树内记录在叶子页里本来就随机分布，批量也未必减少页访问；而调用方拿到候选后先按量化距离排过序，逐条读能从最近的开始。这是"简单循环 + 逐条取数"的写法，与 Garnet 那边 `read_multi_lpiid` 的批量读（见 f66）形成对照：**同一个 provider 抽象，两种存储后端对"批量"的态度截然不同**。

### 十、为什么重排是"单独一次读"

把上面几节拼起来：量化搜索阶段读的是 `quant_vectors` 这棵树，候选是 `Neighbor<I>` 列表；搜索结束后进入 `post_process`，此时 `accessor.provider` 仍可用——`Rerank` 借着它去读 `full_vectors`。**两棵树的读取是同一个函数里的两段，中间隔着候选列表的收集与排序**；候选数由搜索结果（`search` 的 top-k 或 `range` 的阈值）决定，不是一个独立的"重排候选数"配置项——想少读原向量，就要把搜索的候选集合设小。这里没有独立的 `rerank_k` 参数。

### 十一、删除与两类读取的交互

`Delete::delete` 的两个 `delete_vector` 在一把条带锁里先后执行。这里没有跨键的回滚：先删全精度再删码，期间若另一个线程经 `FullAccessor` 读到被删的 key 会拿到 transient。`QuantAccessor::get_distance` 对 `Transient` 的处理与全精度侧一致——`expand_beam` 里的 `allow_transient("skipping deleted vectors")` 把它当作「跳过」而不是错误。这正是「硬删 + 近似搜索」的组合：被删的 ID 还可能出现在邻接表里，直到有人重写那个邻接表；搜索允许 transient 失败是因为图的陈旧边是常态。

### 十二、量化树可以单独存在吗

可以。`QuantVectorProvider::new_with_config(quantizer, config)` 是 `pub fn`，任何人拿 `bf_tree::Config` 加一个 `Poly<dyn Quantizer>` 就能建出来并调用 `set_vector_sync`/`get_vector_into`/`query_computer`/`distance_computer`/`delete_vector`。但那只是一种「定长字节的 KV 存储」用法：没有 ID 边界、没有邻接表、没有搜索策略。`BfTreeProvider` 才是把两棵树与图算法缝起来的地方。`quant.rs` 的单元测试（如 `test_similarity_function`、`test_parallel_tree_traversal`）就是直接对 `QuantVectorProvider` 单独建的实例做断言，证明它的接口自洽。

**`QuantAccessor::get_distance` 与 `FullAccessor::get_distance` 的对比。** 前者对 `quant_vectors.get_vector_into` 的返回值做 `match`：`Ok(())` 时 `computer.evaluate(&self.element)` 映射成 `RankedError::Error`；`Err(e)` 时把 `e` 交给 `allow_transient`。后者只有 `Ok(()) => computer.evaluate_similarity(&self.element)`，`Err(e)` 同样交给 `allow_transient`。两者都不在 `get_distance` 里重试，是否重试、是否忽略由外围的搜索循环决定。

**一个细节：`Rerank` 的排序与 `CopyIds` 的差别。** `Quantized` 的重排后是 `sort_unstable_by(fast_distance)` 再 `output.extend(reranked)`，即把未截断的 `reranked` 全量交给 `output`，由 `output`（`SearchOutputBuffer`）决定保留多少——`output.extend` 对缓冲满后的处理取决于具体实现（如 top-k 缓冲会丢弃比堆顶远的）。`CopyIds` 什么都不排，按候选顺序抄 ID。这一区别意味着：**"重排"没有独立的 top-k 参数，它只是给候选重新算距离、重排序，最终数量仍由输出缓冲控制。**

**`distance_computer` 是给谁用的。** `QuantVectorProvider::distance_computer()` 返回球形量化器的 `DistanceComputer`，用于码与码之间的相似度（例如剪枝时在量化空间里比较两个候选，或测试里验证同一码自相似距离很小）。而 `query_computer` 返回的 `QuantQueryComputer` 专门处理「查询 vs 码」——查询是未压缩的全精度向量。**两种距离计算路径分开是有意的**：查询侧需要先把查询变换到量化器的空间，码间比较则两边都已是码。`FullAccessor` 侧没有对应的 `distance_computer`，因为全精度向量直接用 `T::distance`；这个差异正说明量化距离需要额外准备状态，全精度距离是一个纯函数。 `QuantQueryComputer::evaluate(&self, x: &[u8])` 是 `quant.rs` 里的一层薄包装，内部调 `self.0.evaluate_similarity(Opaque::new(x))`，把球形量化器的错误变成 `ANNError`。查询侧的相似度计算对象由 `query_computer` 预先建好，所以每次只传候选的码字节；这是一种「查询预处理一次、候选逐个评」的格局，与全精度侧 `T::query_distance` 的用法同构。

**为什么 `QuantVectorProvider` 的 `config()` 与 `bftree()` 是 `pub(crate)`。** 它们只对 `BfTreeProvider` 的持久化代码开放（`save_bftree(self.quant_vectors.bftree(), …)` 与 `config().get_cb_size_byte()` 等），外部用户拿不到树本身，只能通过 `set_vector_sync`/`get_vector_into`。**封装边界是刻意收窄的**：量化树不能被外部直接操作，只能经由 provider 的高层 API，这保证了"两条写入顺序"的约定不会被绕过。

**`counts_for_get_vector` 的边界。** 两个 `impl`：`BfTreeProvider<T, QuantVectorProvider, I>` 与 `BfTreeProvider<T, NoStore, I>`，返回类型都是 `(usize, usize)` 但后者第二个分量恒为 0。这使测试里 `assert_eq!(counts.1, 0)` 也能对 `NoStore` 写法成立。注意 `counts_for_get_vector` 只在 `I: BfTreeId` 的 impl 块里，不是 trait 方法——它不在 `DataProvider` 上，只是这个具体类型的观察接口。

`Delete::delete` 的两个 `delete_vector` 在一把条带锁里先后执行。这里没有跨键的回滚：先删全精度再删码，期间若另一个线程经 `FullAccessor` 读到被删的 key 会拿到 transient。`QuantAccessor::get_distance` 对 `Transient` 的处理与全精度侧一致——`expand_beam` 里的 `allow_transient("skipping deleted vectors")` 把它当作「跳过」而不是错误。这正是「硬删 + 近似搜索」的组合：被删的 ID 还可能出现在邻接表里，直到有人重写那个邻接表；搜索允许 transient 失败是因为图的陈旧边是常态。

**还有一条容易被忽略的约束：写全精度之后才写码，意味着 `BfTreeProvider` 对同一 ID 的并发更新是有竞争的。** 两个线程同时 `set_element` 同一个 ID，条带锁（见 f64）保证两次写的四个动作不会交错——每个线程拿锁后做完"全精度 + 量化"两步才放锁，所以最终两棵树都对应同一个线程的 value（锁内顺序一致）。但如果一个线程在做 `set_element`、另一个线程在同一 ID 上做 `Delete::delete`，两者也走同一把条带锁，所以删除不会插进另一线程的两次写之间。**这把锁是两棵树在写入侧能保持一致的原因**；读侧不取锁，所以并发读可能看到某一刻的中间态——但读侧只会看到"全精度与码中至少一个已经更新"的状态，不会看到半条码（Bf-Tree 的 `read` 是原子的单条记录读）。

**`dim` 校验发生在两处，错误消息不同。** `VectorProvider::set_vector_sync` 对长度不符报 "Vector dimension is not equal to the expected dimension."；`QuantVectorProvider::set_vector_sync` 对 `vf32.len() != full_dim()` 报 "Vector f32 dimension is not equal to the expected dimension."——一句多了 `f32`。排查尺寸错误时这两句能区分是哪一层拒绝的。`get_vector_into` 两侧的缓冲区长度不符分别报 "expected a buffer with dim {0}, instead got {1}"，其中 `expected` 一个是 `dim`、一个是 `quantizer.bytes()`。

**为什么没有单独的"量化器训练"入口在这个 provider 里。** `BfTreeProvider::new` 拿到的 `quant_precursor` 已经是训练好的 `Poly<dyn Quantizer>`；`QuantVectorProvider::new_with_config` 把它存进 `quantizer` 字段。训练（`SphericalQuantizer::train`）在 `diskann-quantization` 里、由调用方完成，provider 只做压缩与距离计算。这与 Garnet provider 不同：后者在 provider 内部保存量化器状态、有 `train_quantizer` 与 `backfill_quant_vectors` 的在线迁移（见 f66/f67）。**同一份量化算法，两个 provider 对"谁管训练"的回答相反**——Bf-Tree 假定你给现成的，Garnet 在索引里自己训练与回填。

可以。`QuantVectorProvider::new_with_config(quantizer, config)` 是 `pub fn`，任何人拿 `bf_tree::Config` 加一个 `Poly<dyn Quantizer>` 就能建出只存码的 `BfTree` 并调用 `set_vector_sync`/`get_vector_into`/`query_computer`/`distance_computer`/`delete_vector`。但那只是一种「定长字节的 KV 存储」用法：没有 ID 边界、没有邻接表、没有搜索策略。`BfTreeProvider` 才是把两棵树与图算法缝起来的地方。`quant.rs` 的单元测试（如 `test_similarity_function`、`test_parallel_tree_traversal`）就是直接对 `QuantVectorProvider` 单独建的实例做断言，证明它的接口自洽。

<figure class="wiki-viz" data-viz="diskann-f65-fetch-rerank-state" data-kind="step-machine" data-title="从取码到重排：每一步取的东西不同，重排是单独的一次读"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f65-fetch-rerank-state.html" title="从取码到重排：每一步取的东西不同，重排是单独的一次读" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一次操作里数据怎么变

以"插入 3 个点、删 1 个、搜索 top-3"为例，把两棵树、一个量化器、一个邻接表的变化按时间排开：

1. **插入 id=7（v7）**：`set_element` 取锁 → `full_vectors.set_vector_sync(7, v7)`，`full_vectors` 的 key 7 ← 512 字节；→ `quant_vectors.set_vector_sync(7, v7)`，`quant_vectors` 的 key 7 ← 32 字节码。`neighbor_provider` 此时还没有 key 7 的条目（懒创建见 f64）。`num_get_calls` 不变（写不算读）。
2. **插入 id=8、id=9**：同序。若两棵树的写之间失败（如 key 已存在但 `InvalidKV`），状态停在"全精度有、码没有"，`counts_for_get_vector` 的量化计数不变。
3. **搜索 `search(query, k=3)`（`Quantized` 策略）**：`QuantAccessor::new` 建 `QuantQueryComputer`；`expand_beam` 读邻接表与码，`get_distance` 对每条读到码的候选做 `evaluate`；`Quantized` 后处理 `Rerank` 对最终候选逐个 `full_vectors.get_vector_sync`，按全精度距离重排。**此步 `num_get_calls` 的量化侧 + 若干、全精度侧 + 候选数**。
4. **删 id=8**：`Delete::delete` 取 `locks.lock(8)`，`full_vectors.delete_vector(8)`、`quant_vectors.delete_vector(8)`；两棵树里 key 8 都消失。
5. **再搜索**：若邻接表仍指向 8，`quant_vectors.get_vector_into(8)` 返回 `Transient(VectorUnavailable { err: VectorError::NotFound/Deleted })`，`allow_transient` 跳过；若 8 出现在重排候选中，`get_vector_sync` 返回 transient，`Ok(None)` 分支跳过它。
6. **`counts_for_get_vector()`**：返回累计的 `(full_reads, quant_reads)`。全精度读数为 0 只能说明没有走 `FullAccessor`/`Rerank` 路径——例如纯 `FullPrecision` 策略时量化侧为 0。

换成一张对照表看三个动作各自落在哪棵树上：

| 动作 | `full_vectors` | `quant_vectors` | 读计数变化 |
|---|---|---|---|
| `set_element(id, v)` | 写 `v` | 写 `compress(v)` | 不变 |
| `Delete::delete(id)` | 删 key | 删 key | 不变 |
| `Quantized` 搜索 | 仅 `Rerank` 阶段按候选读 | `get_distance` 读 | `quant+候选码数`、`full+重排候选数` |
| `FullPrecision` 搜索 | `get_distance` 读 | 不读 | 仅 `full` 增长 |
| `get_start_points` | 读起点 | 读起点码 | 两者都增长 |

这张表里最容易忽略的是最后一行：起点在 `full_vectors` 与 `quant_vectors` 里都有条目（`set_start_points` 同时写两棵树），所以任何一次搜索开始前读起点距离，也会给两个计数器各加一。要断言"只读了码"，必须先把起点距离的读数扣除，或者只统计 `expand_beam` 里新增的部分——测试正是通过对 `counts_for_get_vector` 取差值来绕过起点的。`QuantVectorProvider` 的 `data-kind` 设计没有独立统计"起点读"的钩子，这是读计数的一个粗糙之处。另一个细节是 `expand_beam` 对 `ids` 的遍历顺序就是调用方给的顺序；中间件拿到的 `AdjacencyList` 由 `neighbor_provider.get_neighbors` 填满，量化树与邻接表树是分开的两次读——邻接表是定长的，但它的字节数由 `max_degree` 而非 `dim` 决定。这意味着**量化搜索每展开一个节点，成本是"一次邻接表读 + 若干条码读"**；全精度读只发生在最后的重排阶段。把这条成本结构和前面那张表合并来看，就能解释为什么"码供粗筛、原向量只给少量候选"是这种分层设计的实际效果：粗筛阶段完全不必碰 512 字节的原向量，只有进了最终候选集合的少数 ID 才需要全精度重读。当然，这个"少量"由搜索的候选集合规模决定，不是量化器保证的。

<figure class="wiki-viz" data-viz="diskann-f65-rerank-candidate-curve" data-kind="curve-plot" data-title="教学示意：重排候选数增大时，全精度读次数线性上升、召回增益边际递减"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f65-rerank-candidate-curve.html" title="教学示意：重排候选数增大时，全精度读次数线性上升、召回增益边际递减" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 关键取舍

**多一份存储，换搜索便宜。** 码树每条记录只有几十字节，搜索时只取码；全精度树只在写入与重排时被读。代价是每条向量存两份，且两条写入要先后成功——没有原子事务，只有"先权威后压缩"的定性排序。**重排是精度的来源，也是额外 IO 的来源**：`Rerank` 每候选一次 `get_vector_sync`，存在就不加锁（读路径不取条带锁，见 f64），取到后局部排序；候选越多，读越多，但排序在内存里完成，没有"边重排边取数"流式化。

**`Quantized` 与 `FullPrecision` 的对称与不对称。** 对称的是都过滤起点（`FilterStartPoints`），不对称的是后处理：`FullPrecision` 是 `CopyIds`，`Quantized` 是 `Rerank`。尽管顶部文档写"full-precision vectors are not touched at query time"，代码事实是默认 `Quantized` 的 `DefaultPostProcessor` 会 `Rerank`；**清单与文档以这段 `impl` 为准**。

**量化器的选择权在调用方。** `BfTreeProvider::new` 的 `quant_precursor: TQ` 只要 `TQ: CreateQuantProvider<Target = Q>`，`NoStore` 或 `Poly<dyn Quantizer>` 都可以。provider 不决定球形量化的位宽、旋转或距离函数——它只问 `quantizer.bytes()` 与 `full_dim()`。

**读计数只在测试路径可见。** `counts_for_get_vector` 是 `pub fn`，但底层 `TestCallCount` 只在 `get_vector_into` 里递增；没有按查询重置、也没有按时间窗口的报表。

**两棵树之间没有版本号或事务号。** `set_element` 的顺序约定（先权威后压缩）是唯一的一致性机制，`delete` 的两个删除也没有原子性保证；如果在两次删除之间读，可能看到一个 ID 的全精度还在、码已经没了（或反之）。源码接受这种中间状态，因为读路径把 `Transient` 当作可跳过，而全精度树是"权威"，最终由 `Rerank` 的正确结果收敛。这不是 ACID 意义上的原子写，而是"最终一致 + 近似容忍"的工程折中。与此相对，`vector_provider_config`、`quant_vector_provider_config`、`neighbor_list_provider_config` 三份配置被要求在是否内存后端上一致（`debug_assert_eq!`），这是**配置层面**的一致性约束，与运行时数据一致性无关。

## 边界与常见误解

- **误解一：`Quantized` 策略一定不读全精度向量。** 顶部模块文档确实这样写（约第 81–84 行），但 `impl DefaultPostProcessor for Quantized` 的宏是 `Pipeline<FilterStartPoints, Rerank>`，`Rerank::post_process` 会 `full_vectors.get_vector_sync`。**按代码：默认会重排**；"不读全精度"只在明确不挂 `Rerank` 的场景成立。
- **误解二：量化树有独立的容量与越界检查。** `QuantVectorProvider` 没有 `max_points`，`set_vector_sync` 只校验 `v` 的维度与 `quantizer.bytes()`；ID 合法性由 `BfTreeProvider` 的 `max_points + num_start_points` 与 `VectorProvider::set_vector_sync` 的 `i >= total()` 负责。单独使用 `QuantVectorProvider` 时没有这层保护。
- **误解三：重排候选数是一个可配参数。** 源码里没有 `rerank_k` 之类配置；`Rerank` 对 `post_process` 收到的 `candidates` 逐个处理，候选集合由搜索策略决定。
- **误解四：量化写失败会回滚全精度写。** 不会。`set_element` 注释明说最坏是"可达但不在量化检索里"，返回 `Err` 但全精度树已改。
- **误解五：`NoStore` 是运行时开关。** 它是类型参数；`Quantized` 等 `impl` 只对 `QuantVectorProvider` 存在，`NoStore` 的量化路径在类型检查时就不存在。
**如果只想"先码后全精度"，最少要挂的不是一个开关。** 要让一次搜索真的走两级取数，需要：一个带 `QuantVectorProvider` 的 provider（`Q = QuantVectorProvider`）、一个把 `Quantized` 作为搜索策略的调用（`QuantAccessor` 读码）、以及一个挂上 `Rerank` 的后处理。`Quantized` 的默认 `DefaultPostProcessor` 已经包含 `Rerank`，所以使用 `DiskANNIndex` 默认流程时第三项自动满足；但若你自建后处理，就得自己把 `Rerank` 放进 pipeline。相应地，若只想要纯码搜索（不重排），需要绕开默认后处理或用一开始就不含 `Rerank` 的 pipeline——源码里没有直接叫 "no rerank" 的开关，只是默认 pipeline 的选择。

**误配置的典型症状。** 把 `dim` 设成量化码的字节数而不是全精度维度，`BfTreeProvider::new` 会在 `VectorProvider::new_with_config` 的 `validate_record_size("vector_provider", …)` 里因 `dim * size_of::<T>()` 与 `max_record_size` 不匹配而失败（若配置封顶），或以一个过小的全精度记录运行、在 `set_element` 处因长度不符报错。把 `quant_vector_provider_config` 配得比 `quantizer.bytes()` 小，则在 `QuantVectorProvider::new_with_config` 的 `validate_record_size("quant_vector_provider", …)` 处失败，错误前缀是量化树的那个名字——**两个校验的 `label` 不同，是定位配置问题的第一手线索**。

**`get_vector_sync` 与 `get_vector_into` 的选择对读计数没有影响，但影响分配行为。** 全精度侧 `FullAccessor` 用 `get_vector_into`（复用 `Box<[T]>`），`Rerank` 用 `get_vector_sync`（每次 `vec![T::default(); dim]`）；两者都会让 `full_vectors.num_get_calls` 加一。量化侧 `QuantAccessor` 用 `get_vector_into`（复用 `Box<[u8]>`）。所以看 `counts_for_get_vector` 时，读计数代表"读了多少条"，不代表"分配了几次"；后者只能从调用点判断。这是源码暴露给测试的粒度上限。

## 源码落点

| 文件 | 符号 | 说明 |
|---|---|---|
| `diskann-bftree/src/quant.rs` | `QuantVectorProvider`、`new_with_config`、`set_vector_sync`、`get_vector_into`、`query_computer`、`distance_computer` | 码树的全部行为 |
| `diskann-bftree/src/quant.rs` | `QuantQueryComputer`、`evaluate` | 一次查询距离计算的包装 |
| `diskann-bftree/src/vectors.rs` | `VectorProvider`、`new_with_config`、`set_vector_sync`、`get_vector_into`、`get_vector_sync`、`delete_vector` | 全精度树 |
| `diskann-bftree/src/provider.rs` | `BfTreeProvider`、`BfTreeProviderParameters`、`counts_for_get_vector` | 装配与读计数 |
| `diskann-bftree/src/provider.rs` | `QuantAccessor`、`QuantPruneAccessor`、`Quantized`、`FullPrecision`、`Rerank`、`post_process` | 搜索、剪枝与重排 |
| `diskann-bftree/src/lib.rs` | `bftree_insert`、`validate_record_size`、`NoStore` | 插入包装、记录校验、关闭量化的类型 |

## 参考

- [DiskANN 源码：量化向量树 `quant.rs`](https://github.com/microsoft/DiskANN/blob/main/diskann-bftree/src/quant.rs)：写入、查询计算器与缓冲区读取。
- [DiskANN 源码：provider 与后处理 `provider.rs`](https://github.com/microsoft/DiskANN/blob/main/diskann-bftree/src/provider.rs)：两种表示、量化访问器与重排的接线。

## 与主核 / AI 的关系

`QuantVectorProvider` 的两级表示与数据库里"索引条目只存键、值回表读"是一对孪生：码树是索引，全精度树是回表数据。差别在**回表是搜索后处理的一部分而不是查询执行器的独立阶段**——`Rerank` 是 `SearchPostProcess`，不是一个 join 算子。这让向量检索里的"近似召回 + 精排"变成一个可组合的 trait 实现，而不是必须写死在一个函数里的流程；对 AI 检索的意义是：召回阶段读码、成本低；决定 top-k 的阶段读原向量、决定最终排序，两步可以分别观察（`counts_for_get_vector`）。代价是两层之间的写入没有事务，只有先后顺序与"权威在前"的约定，异常情况下会出现短暂的一层领先；这与主核里"索引与堆表靠 WAL/可见性规则对齐"不同，本 provider 把一致性交给调用方与算法容忍的近似语义。另一点值得注意：量化是**存储层的可选组件**（`Q = NoStore` 或 `QuantVectorProvider`），不是算法层的分支；同一套 Vamana 搜索代码通过 `SearchAccessor` 拿到的是码还是原向量，取决于策略类型 `Quantized`/`FullPrecision`。