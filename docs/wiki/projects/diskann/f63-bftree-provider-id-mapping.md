---
project: diskann
feature: bftree-provider-id-mapping
title: "外部 ID 与内部 ID：BfTreeProvider 选的是身份映射，不建映射表"
page_type: feature
schema_version: 2
refs:
  - path: diskann-bftree/src/provider.rs
    symbols: [BfTreeProvider, DataProvider, to_internal_id, NoopGuard, SetElement, Delete]
  - path: diskann-bftree/src/id.rs
    symbols: [BfTreeId, from_index, try_from_index, as_index, id_range, validate_id_capacity, IdRange]
  - path: diskann-bftree/src/vectors.rs
    symbols: [VectorProvider, total, set_vector_sync, get_vector_into, starting_points, delete_vector]
  - path: diskann-bftree/src/lib.rs
    symbols: [VectorError, VectorUnavailable, AccessError]
  - path: diskann-bftree/src/neighbors.rs
    symbols: [NeighborProvider, get_neighbors, set_neighbors, delete_vector]
---

## 先讲个场景

API 调用方手里是业务 ID——数据库主键、文档编号，通常稀疏、带前缀、不连续。图算法手里的顶点标识却要能当数组下标用：做贪心搜索时要比较相等、做剪枝时要放进排序结构、要按它去存储里取向量。于是大多数图库在两层之间放一张表：外部 ID 与内部稠密整数互相翻译。

第一次翻开 BfTreeProvider 的 `DataProvider` 实现，会理所当然地去找这张表——然后找不到。`InternalId` 与 `ExternalId` 是同一个类型 `I`，`to_internal_id` 实现为 `Ok(*gid)`，旁边没有 `HashMap`、没有单调计数器。BfTreeProvider 根本没有"映射"这一层。它在源码里的原话只有一句注释："The BfTreeProvider uses the identity map for IDs."——这句话同时写在 `InternalId` 与 `ExternalId` 两个关联类型上方。这一页讲清楚：真正的设计是什么、边界在哪里、为什么这个选择与同仓内存 provider 的双向映射表形成了对照。

<figure class="wiki-viz" data-viz="f63-id-relate" data-kind="graph-relate" data-title="澄清：BfTreeProvider 是身份映射——外部 ID、内部 ID 是同一个 I，没有映射表"></figure>
<iframe class="wiki-viz-frame" src="_viz/f63-id-relate.html" title="澄清：BfTreeProvider 是身份映射——外部 ID、内部 ID 是同一个 I，没有映射表" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`BfTreeProvider<T, Q, I>` 选择**身份映射**：外部 ID 与内部 ID 都是 `I`（`u32` 默认、`u64` 可选），`DataProvider::to_internal_id` 恒等返回；`I` 先经 `BfTreeId::as_index()` 变成 `usize`，再被各树在原地当作索引与键字节使用。它约束的只是"ID 要落在 `0..total` 内且能放进 `I`"。

## 机制是什么

**从类型说起。** `BfTreeId`（`id.rs`）是"可当 `BfTreeProvider` 顶点 ID 的类型"的 trait：它要求 `VectorId`，并加四个能力——`from_index(usize) -> Self`、`try_from_index(usize) -> Option<Self>`、`as_index(&self) -> usize`、`id_range(total) -> IdRange<Self>`，以及关联常量 `INDEX_CONVERSION_LOSSLESS`。实现只有 `u32` 与 `u64`。文档写明了意图："an id is its own index"。所以"恒等"发生在两层：类型层 `ExternalId = InternalId = I`，值层 `to_internal_id` 返回 `*gid`。

**为什么连 Result 都不需要真用。** `DataProvider::to_internal_id` 的签名返回 `Result<InternalId, ANNError>`，这是 trait 对所有 provider 的统一要求；对 BfTreeProvider 它只是 `Ok(*gid)`，`_context` 未用。它不会失败、不会新建、不会改写。

**没有映射表，也就没有分配器。** `BfTreeProvider` 没有"已用 ID 集合"字段；`SetElement` 的 Guard 是 `NoopGuard<I>`，`set_element` 返回 `Ok(NoopGuard::new(*id))`，没有需要在失败时回滚的分配。重复写同一个 ID 就是覆盖同一个键。

**范围由别人负责。** "ID 必须是稠密整数"这件事在 BfTreeProvider 里只被部分检查：`VectorProvider::set_vector_sync` 查 `i >= self.total()` 就报 "Vector id is out of boundary in the dataset."；`NeighborProvider::set_neighbors` 不查 ID 范围，只查邻接表长度不超过 `max_degree`；`get_vector_into` 不限 `i`，查树时得到 `NotFound` 即瞬态 `VectorUnavailable`。也就是说，`0..total` 之外的点写不进去，但往里"稀疏地"写（只写 0 与 1000）在结构上是被允许的——词法上的"稠密"是调用方的约定，不是 provider 强制的不变量。

**真正的双向映射在同仓的另一个 crate。** `diskann-inmem` 的 `Provider<T, M>`（`diskann-inmem/src/provider/mod.rs`）才是"外部 ID 不等于内部 ID"的那种实现：字段 `mapping: IdMap<M>`，`to_internal_id` 为 `self.mapping.to_internal(gid)`，查不到返回 `ANNError::message("no mapping")`；`IdMap<I>`（`diskann-inmem/src/ids.rs`）的文档自述是 "Bidirectional mapping between an external id `I` and a dense internal `u32` id"，前向是 `DashMap<I, u32>`，反向是按 `SHARD_SIZE = 1024` 分片、每片 `RwLock<Box<[Option<I>]>>` 的 `Vec`，两侧配对写入。磁盘侧 `DiskProvider::to_internal_id` 与 `DefaultProvider`（`diskann-providers` 的 async inmem）则同样是 `Ok(*gid)`。BfTreeProvider 属于后一类，它有意不走那条翻译路：`to_internal_id` 直接说 "identity map"，`IdRange` 也从 `0..total` 直接迭代而不查表。两者是同一契约下的两种设计，本页只讲 BfTree 这一侧。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="f63-identity-steps" data-kind="step-machine" data-title="澄清：一次 set_element 的推进——没有“第一次见到某 ID 就分配”的状态机"></figure>

**ID 本身就是存储的地址。** 同一个 `I` 在三个地方被不同地投影：

| 投影 | 方法 | 值（`I = u32`，身份映射） | 进入存储的形态 |
|---|---|---|---|
| 内部 ID / 外部 ID | `to_internal_id(gid)` | `37` | — |
| 索引 | `id.as_index()` | `37usize` | 用于 `VectorProvider` 与 `QuantVectorProvider` 的键 |
| 向量树 key | `bytemuck::bytes_of(&i)`（`i: usize`） | 8 字节小端 | `vector_index` / `quant_vector_index` |
| 邻接表树 key | `bytemuck::bytes_of(&vector_id)`（`vector_id: I`） | 4 字节小端 | `adjacency_list_index` |

注意同一个数在两类树里的键字节长度不同：向量树用 `usize` 键（`vectors.rs`、`quant.rs` 传入的是 `i`），邻接表用 `I` 键。在 64 位目标、`I = u32` 时是 8 字节对 4 字节——所以两棵树在结构上不可能互相读到对方的条目。

**两个范围值。** `VectorProvider` 记录 `max_vectors` 与 `num_start_points`：`total() = max_vectors + num_start_points`。起点的 ID 规范落在尾部——`starting_points()` 取 `max_vectors..total()`，逐项 `I::try_from_index(i)`，失败返回 "start point id {i} exceeds the id type's maximum"。`BfTreeProvider::iter()` 用 `I::id_range(full_vectors.total())` 产生 `IdRange<I>`，覆盖 `0..total` 的所有 ID，含起点、含已删除的。`max_points()` 返回的是 `full_vectors.max_vectors`，不含起点；`num_start_points()` 返回 `full_vectors.num_start_points`。于是 `total()` 与两个公开访问器之间差一个起点数——读代码时要把"容量"（不含起点的 `max_points`）与"地址空间上界"（含起点的 `total()`）分开看，`set_vector_sync` 的上界检查用的是后者。

**在向量树内部，键是 `usize` 而非 `I`。** `VectorProvider::set_vector_sync(i: usize, v)` 与 `QuantVectorProvider::set_vector_sync<T>(i: usize, v)` 都以 `usize` 索引为参数，入口处由调用方做 `id.as_index()`。所以 `u32` provider 在 64 位平台上写入的向量键是 8 字节；只有邻接表树把 `I` 本身（`u32` 时 4 字节）当键。这一差异带来的直接后果是：同一个数字在相邻两棵树里不仅存在不同条目中，连字节长度都不一样，绝不可能被同一棵树的读操作混读。

**`IdRange<I>` 为什么手写。** 它包 `Range<usize>` 与 `PhantomData<fn() -> I>`，`next` 里 `self.inner.next().map(I::from_index)`。文档解释了不用 `Range::map` 的理由：`map` 需要函数指针，每个元素一次间接调用；手写 `Iterator` 让 `I::from_index` 单态化内联，是零大小的调用点。它同时实现 `DoubleEndedIterator` 与 `ExactSizeIterator` 并把长度委托给内层范围。`from_index` 是截断转换（`index as u32`），安全性由 `validate_id_capacity` 预先保证总量能放进 `I`。`Range` 迭代器是 `ExactSizeIterator` 与 `DoubleEndedIterator`，`IdRange` 把这两条性质原样保留；`BfTreeProvider::iter()` 与 `IntoIterator for &BfTreeProvider` 都给调用方用这条路径枚举全体顶点，不需要查任何表。

**`u64` 的编译期护栏。** `impl BfTreeId for u64` 的 `INDEX_CONVERSION_LOSSLESS` 是 `assert!(usize::BITS >= u64::BITS, "...u64 bf-tree vertex ids require a 64-bit target...")`。`validate_id_capacity::<I>` 在函数体开头 `let () = I::INDEX_CONVERSION_LOSSLESS;`，因为泛型实例化只在被使用时求值，这个断言只对 `u64` provider 触发，32 位目标上编译失败；`u32` 默认路径不受影响。同一机制也用于运行期容量：`I::try_from_index(total - 1)` 为 `None` 时报 "provider capacity of {total} ids exceeds the maximum representable by the N-byte vertex id type"。`try_from_index` 对 `u32` 用 `u32::try_from(index).ok()`，对 `u64` 用 `u64::try_from(index).ok()`。

### 读路径：`NotFound` 不是错误，是瞬态信号

`get_vector_into` 的查树结果四分支：`Found(read_size)` 且字节数正确 → 成功；`Deleted` → `RankedError::Transient(VectorUnavailable { id, err: VectorError::Deleted })`；`NotFound` → `Transient(… NotFound)`；`InvalidKey` → 致命 `ANNError`。`VectorUnavailable` 的 `Display` 分别写 "vector {id} was deleted" 与 "vector {id} not found"；`TransientError::acknowledge` 是 no-op（遍历中预期会遇到），`escalate` 拼 reason 成 `ANNError`。邻接表树对 `NotFound` 的处理不同：当空表返回。`VectorProvider::get_vector_sync(i)` 是 `get_vector_into` 的便捷包装：先分配 `vec![T::default(); self.dim]`，失败原样上抛 `AccessError`。

### 从 `DataProvider` 的关联类型看契约

`impl DataProvider for BfTreeProvider` 里一共五个关联项，都是身份映射的直接推论：`Context = DefaultContext`；`InternalId = I` 与 `ExternalId = I`（两行上方各有注释 "The BfTreeProvider uses the identity map for IDs."）；`Error = ANNError`；`Guard = NoopGuard<I>`。同一个 file 里的 `HasId` impl 给 `type Id = I`，所以 `NeighborAccessor` 与 `FullAccessor` 都以 `I` 为邻居 ID 类型，邻接表的条目也是 `I` 的字节。整个类型层面只有一种 ID 类型在流转，没有"外部类型"与"内部类型"两个参数可以分别实例化。

## 怎么实现的

### 写路径：每个 store 各自检查什么

`set_element` 把"ID 是否可用"的检查完全交给被写的 store。下面的框图走的是查方向：同一个 `get_vector_into` 对已写、已删、未写三种 key 的不同出口。

**写全精度向量。** `VectorProvider::set_vector_sync(i, v)` 先查 `v.len() == self.dim`（不等报 "Vector dimension is not equal to the expected dimension."），再查 `i >= self.total()`（报 "Vector id is out of boundary in the dataset."），然后 `key = bytemuck::bytes_of(&i)`（注意传的是 `&usize`，不是 `&I`）、`value = cast_slice::<T, u8>(v)`，进 `bftree_insert(&self.vector_index, key, value)`。整个调用链来自 `BfTreeProvider::set_element`，它先 `locks.lock(id.as_index())`，再写全精度、再写量化。`SetElement<&[T]>` 返回的 `Ok(NoopGuard::new(*id))` 说明 ID 用调用者给的那个：guard 只携带这个 ID，析构时什么也不做，插入失败时也没有"归还号段"的动作——因为没有号段可归还。

同一把锁内接着写量化：`set_element` 在带 `QuantVectorProvider` 的 impl 里还会调 `quant_vectors.set_vector_sync(id.as_index(), element)`；量化 store 的 `set_vector_sync` 检查 `vf32.len() == quantizer.full_dim()` 与压缩失败（如 NaN），但不检查 `i < total()`——它只知道 `full_dim` 与压缩字节数，不知道总量。所以同一个越界 ID 的拒绝发生在第一步（全精度），第二步根本不会被执行。

**写邻接表。** `NeighborProvider::set_neighbors(vector_id: I, neighbors: &[I], buf: &mut [I])` 先查 `neighbors.len() > self.dim - 1` 报 "The provided neighbor list is longer than the max degree"，再 `set_neighbors_internal`：把邻居拷进 `buf[..len]`、`buf[dim-1] = len_to_cell(len)`、`key = bytes_of(&vector_id)`，整段写进树。**这里没有 `i < total()` 检查**：邻接表可以为任何 `I` 值写一条边表，即使那个顶点从未写过向量。

**读邻接表。** `get_neighbors(vector_id, neighbors)` 先 `neighbors.clear()` 和 `resize(dim)`，`adjacency_list_index.read(key, value)` 得到 `LeafReadResult`：`Found(read_size)` 要求 `read_size == dim * size_of::<I>()`，取 `count = cell_to_len(&guard[dim-1])`，`count > max_degree()` 报错，否则 `finish(count)`；`NotFound` 让 guard drop、输出保持空表；`Deleted`/`InvalidKey` 是错误。

**`to_internal_id` 的完整实现。** 在 `provider.rs` 的 `impl DataProvider for BfTreeProvider` 里：`type InternalId = I; type ExternalId = I;`、`fn to_internal_id(&self, _context, gid: &Self::ExternalId) -> Result<Self::InternalId, Self::Error> { Ok(*gid) }`。同一 impl 里 `type Guard = NoopGuard<I>`，注释 "No insert-ID recovery."。

### 正向、反向与删除：三处都只看 `I`

**反向不行。** 没有 `from_internal_id` 之类的表——因为 `InternalId = I`，需要"反向"时直接把 `I` 当外部 ID 交还。删除同理：`Delete::delete(ctx, gid)` 先 `let id = *gid` 取锁，再 `full_vectors.delete_vector(id.as_index())` 与 `quant_vectors.delete_vector(id.as_index())`；`status_by_external_id` 直接转调 `status_by_internal_id(context, *gid)`。

### 持久化：宽度写进元数据

`SavedParams` 有 `id_width: usize`（默认 4，老索引全是 `u32`）；`validate_loaded_id_params::<I>` 比 `saved_params.id_width == size_of::<I>()`，不等就报 "index was built with N-byte vertex ids but is being loaded with a M-byte id type; load it with the matching id type"；再验 `max_points + frozen_points` 的容量。所以身份映射的后果贯穿到文件格式：一份快照只能用同宽度 `I` 加载。`SavedParams` 里还有 `max_points` 与 `frozen_points: NonZeroUsize`（起点数）；`save_with` 构造它时用 `NonZeroUsize::new(self.num_start_points()).ok_or_else(...)` 把零起点的配置挡在保存之外，因为重建时的 `num_start_points` 类型就是 `NonZeroUsize`。测试 `test_bf_tree_provider_save_load_u64_ids` 把宽度保存加载往返与不匹配加载失败都覆盖了。

### 当 `I = u64` 时，多出来的路径

`u64` 实现补齐了 `from_index`/`try_from_index`/`as_index`，并用 `INDEX_CONVERSION_LOSSLESS` 断言目标 `usize` 至少 64 位。64 位目标上 `as_index()` 是 `*self as usize`，无损。邻接表的记录尺寸变成 `key = 8`、`value = (max_degree + 1) * 8`，`validate_record_size` 用同一对公式自动跟着变；`u32` 时则是 4 与 `(max_degree + 1) * 4`。`get_neighbors` 随后按 `dim * size_of::<I>()` 校验读到的字节数，`len_to_cell` 的 `const { assert!(size_of::<I>() >= FOUR) }` 对两种宽度都成立。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="f63-notfound-branch" data-kind="flow-chart" data-title="澄清：未写过的 ID 查全精度树——直接返回瞬态错误，不会新建条目"></figure>

1. `set_element(ctx, &37, v)`：`locks.lock(37)`；`full_vectors.set_vector_sync(37, v)` 查 dim、查 `37 < total()`；树里 key 37 ← `v`。若有一层量化，`quant_vectors.set_vector_sync(37, v)` 把压缩码写进第二棵树的 key 37。返回 `NoopGuard(37)`。没有分配器被调用，没有"见没见过 37"的记录被写。
2. `set_element(ctx, &37, v2)`：再次同样的路径，key 37 覆盖为 `v2`。两次调用之间没有任何状态把 37 视为"已分配"——即使失败回滚也没有东西可回滚。
3. `set_element(ctx, &38, w)`：38 与 37 走完全相同的代码，"新 ID"只体现在键不同。
4. `set_element(ctx, &65, x)` 在 `total() = 65` 时：`set_vector_sync` 在加锁之后、`bftree_insert` 之前把 `ANNError` 作为 `Err` 从 `BfTreeProvider::set_element` 返回，key 65 不进任何树。
5. `get_vector_into(5, buf)` 对从未写过的 5：`NotFound` → `Transient(VectorUnavailable { id: 5, err: NotFound })`，不新建条目。`get_neighbors(5, out)` 对未写过的邻接表：`out` 先被 `clear` 再按 `dim` 扩容，`NotFound` 时保持为空表。
6. 删除再写：`Delete::delete(ctx, &37)` 取同一个条带锁，把两棵向量树里的 key 37 删掉；之后再 `set_element(ctx, &37, v4)` 就是普通写入，key 37 重新出现——没有 tombstone 复位、没有分配器状态要更新。邻接表里指向 37 的边不会因此自动消失，那是图维护算法（删除后修复邻接表）的职责，不属于 ID 映射层。

把这几步合起来看，整个操作序列里被改动的只有 Bf-Tree 里的条目与条带锁；`DataProvider` 这一层没有任何随 ID 变化的状态。若换成 `diskann-inmem` 的 `IdMap` 形态，同一个序列会多出"查前向表是否已有该外部 ID、没有才写入映射"的步骤，失败时还要回滚——BfTreeProvider 里这些步骤一个都没有，所以它的 `set_element` 只有全精度与量化两次树写入加一次加锁，`Guard` 是空壳。读方向也一样：`get_distance(u)` 直接 `u.as_index()` 当键，没有翻译。

读侧的数据变化同样只有"读进调用方的缓冲"这一种：`get_vector_into(i, buffer)` 对已写过的 `i` 把树里的向量字节拷进缓冲、对已删或未写过的 `i` 只产出 `VectorUnavailable` 而不改缓冲内容（调用方看到的是错误）；`get_neighbors(i, neighbors)` 则总是先清空输出、再决定填不填。没有一种读会顺带写字段、改计数器或新增条目——所有会改变存储的动作都在写路径上，且都要先取目标 ID 的条带锁。

## 关键取舍

**身份映射省掉的：** 映射表的内存与每跳查找；插入失败的映射回滚（`NoopGuard`）；外部/内部 ID 不一致导致的日志与调试困难。换取的是"ID 就是下标"：`as_index` 一次类型转换就能进树。**代价：** 调用方负责给稠密、从 0 起步的整数 ID（否则 `total()` 要按最大 ID 开，或查询落在合法范围外的键只得到 `NotFound`），且顶点数上限受 `I` 宽度限制（`u32` 约 42.9 亿、含起点）。

**范围检查的不对称。** 向量写查上界，邻接表写不查。这不是漏洞，而是职责划分：`total()` 描述的是向量容量；邻接表按 key 惰性建立。但想靠写邻接表来"注册"一个 ID 是不行的——搜索时读它的向量仍是 `NotFound`。

**`u64` 只在 64 位目标可用。** `INDEX_CONVERSION_LOSSLESS` 把"u64 在 32 位目标可能截断"变成编译错，但只在真的以 `I = u64` 实例化 `validate_id_capacity` 时触发，`u32` 路径不受连累。

**与内存 provider 的对照（供读者判断该选哪边）：** 若业务 ID 天然稀疏或带前缀，需要映射表或翻译层，那就是 `diskann-inmem` 的 `Provider<T, M>` + `IdMap<M>` 的形态（`to_internal` 查不到时返回 "no mapping"），而不是 BfTreeProvider；BfTreeProvider 适合调用方自己能生成稠密 ID（例如导入时自行编排）的场景。

## 边界与常见误解

- **"BfTreeProvider 维护外部 ID 到内部 ID 的映射表，第一次见到某 ID 时分配内部 ID。"** 不是。源码（`provider.rs`）对 `InternalId`/`ExternalId` 的注释都写 "uses the identity map for IDs"，`to_internal_id` 的实现是 `Ok(*gid)`，`Guard = NoopGuard<I>`，没有任何映射表或计数器；`set_element` 不分配新号。
- **"重复写同一外部 ID 也不会变，因此是幂等的。"** 只是不换号；写入是覆盖，值会被新向量替换。同一把向量在量化 store 启用时还要同步重写压缩码。
- **"未写过的 ID 在查询时会触发注册。"** 不会。全精度读 `NotFound` 给瞬态 `VectorUnavailable { NotFound }`；邻接表读 `NotFound` 给空表。两者都不会写入。
- **"外部 ID 可以是任意 u32。"** 向量写入要求 `i < total()`；`total() = max_points + num_start_points`，起点占据 `max_points..total()` 的尾部 ID。大于等于 `total()` 的 ID 写向量会报 "Vector id is out of boundary in the dataset."。
- **"邻接表写入也检查 `i < total()`。"** `set_neighbors` 只检查长度，不检查 ID 范围；"合法性"靠键空间自然成立。
- **"`u32` 与 `u64` provider 可以读同一个快照。"** `SavedParams::id_width` 与 `validate_loaded_id_params` 拒绝宽度不匹配的加载。
- **"`id_range` 只覆盖向量。"** `BfTreeProvider::iter()`（以及 `IntoIterator for &BfTreeProvider`）枚举 `0..total`，含起点与已删除的顶点，它不查树里是否真有条目。

- **"未写过的 ID 会在下一次 `new` 或 `iter` 时被补上。"** 不会。`new` 只写入起点，`iter` 只是纯迭代，没有副作用。真正的分配（如果要有）是调用方的事，provider 不会主动补条目。
- **"所有 ID 相关的检查都在 `set_element` 入口一处完成。"** 实际分散在 store 内部：向量检查维度与上界，量化检查 `full_dim` 与压缩，邻接表检查长度；`set_element` 自己只负责加锁与调用顺序，这也解释了为什么邻接表写入不查 `total()` 不会被入口挡住。
- **"`diskann-providers` 下的 inmem provider 也是一样的。"** 仓里另外两个 `to_internal_id` 实现——`DefaultProvider`（`diskann-providers` 的 async inmem，`provider.rs` 里 `InternalId = u32`、`ExternalId = u32`）与 `DiskProvider`（`diskann-disk`）——同样返回 `Ok(*gid)`；带真正映射表的是 `diskann-inmem` 的 `Provider<T, M>`（字段 `mapping: IdMap<M>`，`IdMap` 的文档说它是 "Bidirectional mapping between an external id `I` and a dense internal `u32` id"）。

## 源码落点

- `diskann-bftree/src/provider.rs`：`BfTreeProvider`（181 起）、`DataProvider` impl（592–624：`InternalId = ExternalId = I`、`Guard = NoopGuard<I>`、`to_internal_id` 的 `Ok(*gid)`）、`SetElement` 两个 impl（641–705，返回 `NoopGuard::new(*id)`）、`Delete` impl（477–529，硬删两棵向量树）、`SavedParams::id_width`（1665–1666）、`default_id_width`（1670）、`validate_loaded_id_params`（1677–1693）、`test_new_rejects_capacity_exceeding_id_type`（3664 起）。
- `diskann-bftree/src/id.rs`：`BfTreeId`（27–66）、`u32`/`u64` 两个 impl（68–106，含 `INDEX_CONVERSION_LOSSLESS`）、`IdRange`（115–156）、`validate_id_capacity`（164–181）。
- `diskann-bftree/src/vectors.rs`：`total`（78–80）、`starting_points`（99–110）、`set_vector_sync`（129–148，`i >= total()`）、`get_vector_into`（150–199，四分支）、`delete_vector`（210–213）。
- `diskann-bftree/src/lib.rs`：`VectorError`（62–67）、`VectorUnavailable`（70–82）、`TransientError` impl（84–98）。
- `diskann-bftree/src/neighbors.rs`：`get_neighbors`（94–103）、`get_neighbors_unlocked`（108–173，NotFound → 空表）、`set_neighbors`（229–237）、`len_to_cell`/`cell_to_len`（363–378）。
- `diskann-bftree/src/vectors.rs`：`new_from_bftree`（59–73）、`dim`（92–94）。

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)
- [DiskANN 项目 Wiki（论文与机制总览）](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)
- DiskANN provider 契约：`diskann/src/provider.rs`（`DataProvider`、`SetElement`、`HasId`）。同仓其他 provider（如 `diskann-providers` 下的 in-memory 实现）提供"外部 ID → 内部 ID"翻译的对照形态。
- 对照（本页 refs 之外）：`diskann-inmem/src/ids.rs` 的 `IdMap<I>`（`forward: DashMap<I, u32>`、`backward: Vec<BackShard<I>>`、`insert`/`to_internal`）、`diskann-inmem/src/provider/mod.rs` 的 `Provider::to_internal_id`（`"no mapping"`）、`diskann-providers/.../async_/inmem/provider.rs` 与 `diskann-disk/.../disk_provider.rs` 的身份映射 `to_internal_id`。
- 同系列：[f62-bftree-provider-assembly.md](f62-bftree-provider-assembly.md)（三棵树与构造）、[f64-bftree-adjacency-striped-locks.md](f64-bftree-adjacency-striped-locks.md)。

## 与主核 / AI 的关系

**对使用方：** 选 `I` 时同时想清楚顶点上限、快照宽度与键字节（邻接表记录每顶点 `(1 + max_degree) × size_of::<I>()` 字节）；分配 ID 的事在调用方，删掉的 ID 若想复用得自己保证没有陈旧邻接边指向它。

**对数据库视角：** 多数引擎用代理键与真实键两张表；BfTreeProvider 用"键即地址"的简化换掉翻译开销，这与 LSM/数组结构中"ID 就是偏移"的做法同类。它不提供"这个外部 ID 对应哪个内部槽位"的查询接口，因为没有可查询的映射。

**对 agent 知识库：** 本页纠正了选题清单里"外部 ID 与内部 ID 靠映射表互转"的说法——在 BfTreeProvider 里两边是同一个 `I`，所有键与索引都由它直接派生。记住这一点才能理解为什么邻接表树与向量树对同一个数字会用不同宽度的 key，以及为什么没有"预分配一次、以后查表"的初始化步骤。

**对检索系统的设计启发：** 映射表本身并不神秘（一个哈希表加一个反向数组），它换来的是外部 ID 可以任意稀疏、可删除后复用、内部 ID 保持稠密；身份映射则把这份责任推给调用方，换来写入路径上少一次哈希查找与少一份需要维护一致性的状态。两种取舍在 DiskANN 同一个 workspace 里都有现成的对照实现：`diskann-inmem/src/ids.rs` 的 `IdMap<I>` 是映射表那一侧，`diskann-bftree/src/provider.rs` 的 `BfTreeProvider` 是身份映射那一侧。读源码时先确认手里是哪一个 provider，再讨论"I'd 到内部编号"的问题，就不会把两套设计混成一套。
