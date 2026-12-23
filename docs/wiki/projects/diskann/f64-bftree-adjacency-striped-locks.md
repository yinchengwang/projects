---
project: diskann
feature: bftree-adjacency-striped-locks
title: "Bf-Tree 邻接表与条带锁：n+1 个单元的条目、一把乘法哈希、读无锁写加锁"
page_type: feature
schema_version: 2
refs:
  - path: diskann-bftree/src/neighbors.rs
    symbols: [NeighborProvider, get_neighbors, get_neighbors_unlocked, set_neighbors, set_neighbors_internal, append_vector, delete_vector, scratch, NeighborAccessor, len_to_cell, cell_to_len, test_concurrent_append_no_lost_edges]
  - path: diskann-bftree/src/locks.rs
    symbols: [StripedLocks, HASH_MULTIPLIER, stripe_index, lock]
  - path: diskann-bftree/src/provider.rs
    symbols: [BfTreeProvider, SetElement, Delete, locks]
  - path: diskann-bftree/src/vectors.rs
    symbols: [VectorProvider, get_vector_into]
  - path: diskann-bftree/src/quant.rs
    symbols: [QuantVectorProvider, get_vector_into]
---

## 先讲个场景

图的邻接表要能被很多线程同时改：插入一个新顶点，会给它若干邻居各加一条指向新点的反向边，而这些邻居顶点在子侄间分布广泛。最直接的做法是每个顶点配一把锁，但那要么是堆上 `max_points` 个分配，要么是数组里 `max_points` 个互斥量——十亿级数据集的顶点数让"顶点数规模"的锁表本身变重。另一个极端是一把全局锁，写入全部串行。

Bf-Tree provider 的做法夹在中间：一个固定大小、按 CPU 核数定规模的条带锁表，顶点 ID 经一次乘法移位散列到条带上。落到不同条带的两个顶点可以并发写；落到同一条带的两个顶点互斥。同时读路径完全不碰这把锁，只靠 bf-tree 自身的线程安全读。这一页讲邻接表在这棵树里怎么存、条带怎么算、加锁协议是什么、以及这套设计在哪些地方仍会出问题。

<figure class="wiki-viz" data-viz="f64-read-write-fork" data-kind="flow-chart" data-title="读路径不碰条带锁，写路径先取一把条带锁：同一个邻接表树上的两条路"></figure>
<iframe class="wiki-viz-frame" src="_viz/f64-read-write-fork.html" title="读路径不碰条带锁，写路径先取一把条带锁：同一个邻接表树上的两条路" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`NeighborProvider<I>` 把每个顶点的邻接表存成一条固定长度 `1 + max_degree` 的 Bf-Tree 记录（前若干是邻居 ID，最后一个是计数）；`StripedLocks` 用 `(id × 0x9E3779B97F4A7C15) >> hash_shift` 把顶点映射到 `(cores × 4).next_power_of_two().max(64)` 个互斥量中的一个，读不加锁、写（`set_element`、`delete`、`write_neighbors`、`write_append`）先取目标 ID 的条带锁。

## 机制是什么

**邻接表就是一条 KV 记录。** `NeighborProvider<I>` 的字段只有 `adjacency_list_index: BfTree`、`dim: usize`（注释：`Max number of neighbors in a neighbor list + 1 for the neighbor count`）、测试用的 `num_get_calls` 与 `PhantomData<I>`。`new_with_config(max_degree, config)` 先按 `key_size = size_of::<I>()`、`value_size = (max_degree + 1) * size_of::<I>()` 做 `validate_record_size`，再 `BfTree::with_config(config, None)`，最后 `new` 里 `dim = 1 + max_degree as usize`。所以内存里没有 `Vec` 形式的邻接表——只有一个 BfTree 和一个形状参数。

**条目布局。** value 固定 `dim` 个 `I` 单元：`[n0, n1, …, n_{k-1}, padding …, count]`，长度 `k` 不单独存，而是写在最后一个单元里——`len_to_cell(len)` 取 `u32` 小端字节拷进 `I` 的低 4 个字节，其余补零；反过来 `cell_to_len(cell)` 读低 4 字节。两个函数都有 `const { assert!(size_of::<I>() >= FOUR) }`。未使用的中间单元不清零也不校验，读时由 `finish(count)` 截断。没写过的顶点在树里没有条目，读时按 `NotFound` 处理为空表。

**条带锁表。** `StripedLocks` 只有两个字段：`stripes: Box<[Mutex<()>]>` 与 `hash_shift: u32`。`new()` 取 `std::thread::available_parallelism().map(|n| n.get()).unwrap_or(8)`，算 `count = (cpus * 4).next_power_of_two().max(64)`，`hash_shift = 64 - count.trailing_zeros()`，然后分配 `count` 个 `Mutex::new(())`。`HASH_MULTIPLIER: u64 = 0x9E3779B97F4A7C15`（注释：Fibonacci hashing constant for 64-bit: floor(2^64 / phi)）。`stripe_index(id) = ((id as u64).wrapping_mul(HASH_MULTIPLIER) >> hash_shift) as usize`——高位移位的结果正好落在 `0..count`。`lock(id)` 返回该条带的 `MutexGuard`，对毒化锁用 `unwrap_or_else(|e| e.into_inner())` 继续。

**谁持有锁表。** `StripedLocks` 是 `BfTreeProvider` 的字段（`pub(crate) locks`），三个 store 自己不带锁；写操作在 `BfTreeProvider::set_element`/`delete` 与 `NeighborAccessor` 的写方法里取锁。

**为什么是 `Mutex<()>` 而不是带数据的锁。** 数据在 BfTree 里，锁只表达"这个条带上的写者互斥"。所以毒化恢复是安全的：panic 的写者可能留下一条写到一半的记录，但不会留下一个内部状态损坏的锁对象；按源码注释，读者能看到"mid-append"的邻接表但仍不会读到损坏内存。

**空表、满表、半满表。** `max_degree = 2`、`dim = 3` 时三种典型状态在树里分别是：未写过 → 无条目（读作空表）；写 `[5]` → 三个单元 `[5, 未定义, 1]`；写 `[5, 9]` → `[5, 9, 2]`。追加第 3 个邻居会在 `neighbor_list.len() == dim - 1` 时提前 `break`，不会越界写；`set_neighbors` 传长于 `max_degree` 的切片则直接报错。因此"邻接表为空"在存储层有两个表示——没有条目，与条目里计数为 0——`get_neighbors` 对两者都返回空表，调用方无法区分。

**从读侧看这份布局。** `get_neighbors` 的第一步就是 `neighbors.clear()`，把调用方传入的输出表清空，从而保证如果这次读最终失败，调用方看到的也是确定的空表而不是上一次的残留——这一点在源码里的注释说得很直接：在任何提前返回之前清空，调用方在错误时总是看到确定的空态。接着 `resize(self.dim)` 把输出表扩到 `dim` 个单元，多出来的是一个给计数预留的位置；读操作把 Bf-Tree 的 value 直接拷进这段缓冲，所以一次 `get_neighbors` 之后缓冲里是"邻居加计数"，但返回给调用方时 `finish(count)` 又把计数切掉，只留前 `count` 个邻居 ID。读侧从不修改树里的任何字节，只修改调用方的输出缓冲。

**再补一条：`delete_vector` 只删一条 key，不会把邻居数改成 0。** `NeighborProvider::delete_vector(vector_id)` 调的是 `adjacency_list_index.delete(bytes_of(&vector_id))`，把整条记录从树里去掉；之后对这个顶点的 `get_neighbors` 会落到 `NotFound` 分支、返回空表。它不遍历其它顶点的邻接表去删掉指向该顶点的边，也不检查该顶点是否存在——这两件事都不在这一层做。

**两张表的分工。** `StripedLocks` 里不存顶点、不存邻接表、不存任何与图相关的值；它只是一排空互斥量，按下标被取用。顶点到条带的对应关系不是预先算好存起来的，而是每次取锁时临时用乘法移位算出来——所以这张表与数据规模无关，增删顶点不需要扩容或重建，代价是多个顶点共享同一条带时的互相等待。反过来，`NeighborProvider` 里也没有锁——它只管把条目读出来、写回去，同步完全由调用它的访问器负责。

再看一眼 `dim` 这个名字：它容易和向量的维度混。向量树里的 `dim` 是向量分量数，决定 value 的字节数 `dim × size_of::<T>()`；邻接表里的 `dim` 是"单元数"，等于 `max_degree + 1`，最后一个单元放计数。`NeighborProvider::max_degree()` 做的就是 `(self.dim - 1) as u32`。同样，`get_neighbors` 扩容到的 `dim` 个单元比实际邻居上限多一个，所以读缓冲总是能同时容纳"若干邻居加一个计数"——这与写入时 `buf` 必须有 `dim` 个单元是互补的约束。

**谁不加锁。** `NeighborProvider::get_neighbors` 与 `VectorProvider::get_vector_into`、`QuantVectorProvider::get_vector_into` 都不调 `locks.lock`。`BfTreeProvider::locks` 上方的注释写明：读依赖 bf-tree 的内部线程安全；读者可能观察到部分更新的邻接表，但 Dijkstra 一类的 DiskANN 搜索容忍陈旧邻居——它本来就是近似算法。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="f64-stripe-timeline" data-kind="timeline-gantt" data-title="条带锁下的时间轴（教学示意）：不与别人的条带撞车就并行，撞车就排在同一条带后面"></figure>

**一条邻接表记录的字节图。** 设 `I = u32`、`max_degree = 2`、`dim = 3`、条目 ID 37、邻居 `[5, 9]`：

| 单元 | 偏移（字节） | 内容 |
|---|---|---|
| key | 0..4 | `37u32` 的小端 4 字节 |
| value[0] | 0..4 | `5u32` |
| value[1] | 4..8 | `9u32` |
| value[2] | 8..12 | `count = 2u32`（`len_to_cell(2)`） |

`get_neighbors(37, &mut out)` 的步骤：`out.clear()` → `resize(3)` → `read(bytes_of(&37), cast_slice_mut::<u32, u8>(&mut guard))`，`Found(12)` 时验 `read_size == dim * size_of::<u32>() = 12`、`count = cell_to_len(&guard[2]) = 2` 且 `2 <= max_degree(2)`，`guard.finish(2)` → 输出为 `[5, 9]`。`Found` 但长度不符时返回 `ANNError`（"Retrieved neighbor list is not expected length = max degree + 1"）。`NotFound` 时 `guard` 直接 drop（其析构触发 `clear`）→ 空表。`Deleted` 与 `InvalidKey` 是错误字符串。

**`append_vector` 的读-改-写。** 它先 `AdjacencyList::with_capacity(self.dim)` 并 `get_neighbors_unlocked(vector_id, ...)` 读旧表，再对每个 `new_neighbor_id` 做 `neighbor_list.push(*new_neighbor_id)`（去重，满了就 `break`），只要 `new_neighbor_added` 为真就 `set_neighbors_internal` 整条写回。注释明确说它"does not acquire any lock. Callers must ensure appropriate synchronization for the entire read-modify-write cycle"——锁的取得在调用它的 `NeighborAccessor::write_append`。

**`adjacency_list_index`、`dim` 与访问器的关系。** `NeighborProvider` 状态由两部分组成：一棵不透明的 `bf_tree::BfTree`（条目是 `(key bytes, value bytes)` 的键值对，它不知道任何图的语义）和几个形状参数——`dim = 1 + max_degree`、`I` 的类型（记录的单元大小）以及 `PhantomData<I>`。读到的每条 value 都被当作 `[I; dim]` 的字节来解：前 `dim - 1` 个单元里、按最后一个单元给出的计数截取有效邻居；中间没写到的单元没有任何含义，读到也不校验。`num_get_calls` 在测试构建下统计读写次数（`get_neighbors` 与 `set_neighbors_internal` 都 `increment`），非测试构建是空结构体，方法体被编译器消掉。

**条带锁表的结构。** 条带锁的状态只有"`count` 个 `Mutex<()>` 加一个右移位数 `hash_shift`"。`count` 是 2 的幂且至少 64，所以 `hash_shift` 在 `64 - log2(count)` 到 `0` 之间；`id as u64` 先 `wrapping_mul(HASH_MULTIPLIER)` 在 2^64 下取模，再右移 `hash_shift` 位，结果恰好落在 `0..count`。取锁 `lock(id)` 返回 `MutexGuard<'_, ()>`，调用方拿到的 guard 被绑到一个下划线变量（`let _guard = ...`）活到作用域结束——`if let Some(g) = ...` 这种在块尾就释放的写法在源码里没有出现，释放时机是整次写操作完成之后。`unwrap_or_else(|e| e.into_inner())` 让被 panic 毒化的条带仍可被取用：`into_inner` 取出内部值 `()` 并继续。

**条带表在结构上的形状。** `StripedLocks { stripes: Box<[Mutex<()>]>, hash_shift: u32 }`；`stripes` 长度是 2 的幂且 ≥ 64；`hash_shift = 64 - log2(count)`。`lock(id)` 是 `self.stripes[self.stripe_index(id)].lock().unwrap_or_else(|e| e.into_inner())`，返回 `std::sync::MutexGuard<'_, ()>`。没有记录"哪个线程正在持有"的可查询字段——锁的状态完全在 `Mutex` 内部。

<figure class="wiki-viz" data-viz="f64-stripe-grid" data-kind="matrix-grid" data-title="顶点 ID 散列到锁条带：stripe_index(id) = (id × 0x9E3779B97F4A7C15 模 2^64) >> hash_shift"></figure>

**先看条带数怎么随核数变化。** `available_parallelism()` 返回的是可用并行度而不是物理核数；拿不到时源码用 `unwrap_or(8)` 兜底。`(cpus * 4).next_power_of_two().max(64)` 的取值因此是：1 核 → 64、8 核 → 64（32 被 `max(64)` 抬高）、16 核 → 64（64 恰好够）、20 核 → 128（80 取整到 128）、40 核 → 256（160 取整到 256）。对应的 `hash_shift` 依次是 58、58、58、57、56——右移后高位被保留的位数越多，越多的 ID 被压缩进越少的条带。这个表说明两件事：条带数只跟核数有关，与数据规模无关；中小机器上条带数很快就会停在 64 这个下限，更多的 ID 要共享这 64 个条带。

**六个真实映射值。** 用源码的乘法与移位算（`count = 64` 时 `hash_shift = 58`）：ID `0→0`、`1→39`、`2→15`、`3→54`、`4→30`、`5→5`、`6→45`、`7→20`、`8→60`、`9→35`、`10→11`。相邻的 ID 落在不相邻的条带上——这正是乘法移位散列的作用；但它不是完美散列：`count = 64` 下 ID 8 落在 60，并不与谁冲突，而更大 ID 冲突是必然的（条带数固定）。条带表内存是 `count × size_of::<Mutex<()>>`，与 `max_points` 无关，八核机器上是 64 个互斥量、二十核机器上是 128 个。

## 怎么实现的

### 邻接表构造与配置校验

`NeighborProvider::new_with_config` 的两步与另外两个 store 一致：`validate_record_size("neighbor_provider", &config, key_size, value_size)?` 与 `BfTree::with_config(config, None).map_err(ConfigError)?`。算出 `dim = 1 + max_degree` 后返回 `Self { adjacency_list_index, dim, num_get_calls, _phantom }`。`config()` 与 `bftree()` 是 `pub(crate)` 的访问器，分别给保存参数与测试用。`new_from_bftree(max_degree, adjacency_list_index)` 供快照加载路径直接包入已打开的树。`max_degree()` 返回 `(self.dim - 1) as u32`。

### `get_neighbors`：不加锁的读

`get_neighbors(vector_id, neighbors)` 先（测试构建下）`num_get_calls.increment()`，然后 `neighbors.clear()`——**在任何提前返回之前**，注释说"callers always see a deterministic empty state on error"——再 `self.get_neighbors_unlocked(vector_id, neighbors)`。`neighbors` 是 `&mut AdjacencyList<I>`，`resize(self.dim)` 返回一个 guard 把底层缓冲扩到 `dim` 并把它当作 `&mut [I]` 借用。

`get_neighbors_unlocked` 的 `read` 有四个出口：`Found(read_size)` 里若 `read_size > 0`，先验 `read_size as usize == self.dim * size_of::<I>()`（不等报 "Retrieved neighbor list is not expected length = max degree + 1"），再 `cell_to_len(&guard[self.dim - 1])` 得计数，若 `count > self.max_degree()` 报 "Size of retrieved neighbor list is shorter than the stored neighbor count"，否则 `guard.finish(count as usize)` 把列表截到有效长度；`Deleted` 报 "The bf-tree entry for the vector is marked as deleted"；`InvalidKey` 报 "…marked as invalid"；`NotFound` 什么都不做、guard drop 后输出是空表。`Found(0)` 在源码上也是空表（同 `NotFound` 的空表结果）。文档还写了"involves one data copy, from the bf-tree into neighbors"。

### `set_neighbors`：先查长度再整条写回

`set_neighbors(vector_id, neighbors, buf)` 只做一件事：`if neighbors.len() > self.dim - 1` 返回 "The provided neighbor list is longer than the max degree"，否则调 `set_neighbors_internal`。内部函数记测试计数、再查 `buf.len() < self.dim` 报 "The provided buffer is not long enough"，然后 `buf[..neighbors.len()].copy_from_slice(neighbors)`、`buf[self.dim - 1] = len_to_cell(neighbors.len() as u32)`，把 `buf[..self.dim]` 的字节当 value、`bytes_of(&vector_id)` 当 key，走 `bftree_insert(&self.adjacency_list_index, key, value)?`。注意它总是写满 `dim` 个单元，哪怕实际只有 `k` 个邻居——注释解释这是为了让吸收新边时不频繁搬移内存。`neighbors.len()` 断言 `<= u32::MAX` 由 `len_to_cell` 的参数类型保证。

### `append_vector`：去重、截断、写回

`append_vector(vector_id, new_neighbor_ids, buf)` 的流程：建一个容量 `self.dim` 的临时 `AdjacencyList`，`get_neighbors_unlocked` 读旧表；遍历 `new_neighbor_ids`，若 `neighbor_list.len() == self.dim - 1` 就 `break`，否则 `new_neighbor_added |= neighbor_list.push(*new_neighbor_id)`；`if new_neighbor_added { self.set_neighbors_internal(vector_id, &neighbor_list, buf)?; }`。一条新边都不加时不写树。临时 `AdjacencyList` 每次创建而不是复用调用方的 `buf`，所以 `append_vector` 在内部先读后写；它的同步由外层 `NeighborAccessor::write_append` 的 `locks.lock(id.as_index())` 守卫整段。

### `delete_vector` 与 `scratch`

`delete_vector(vector_id)` 直接 `adjacency_list_index.delete(bytes_of(&vector_id))`，什么都不检查、也不返回错误（返回 `Ok(())`）。`scratch(&self, locks)` 构造一个 `NeighborAccessor { provider, locks, buf: vec![I::zeroed(); self.dim] }`——每次借用都给访问器一块 `dim` 个 `I` 的私有 buffer，`write_neighbors`/`write_append` 把它传给 `set_neighbors`/`append_vector`，避免共享可变缓冲。

### `NeighborAccessor`：读写两种对齐

`NeighborAccessor::write_neighbors(id, neighbors)` 与 `write_append(id, neighbors)` 都先 `let _guard = self.locks.lock(id.as_index());` 再调 `NeighborProvider` 的对应方法。`NeighborAccessor` 实现 `diskann::provider::NeighborAccessor` 的 `get_neighbors`——无锁、直接委托；实现 `NeighborAccessorMut` 的 `set_neighbors` 与 `append_vector`——各自取一次 `locks.lock(id.as_index())`。两条路径的返回都是 `std::future::ready(...)`，即惰性值为就绪的 future、同步执行。

### 加锁协议：每次只持有一把

`BfTreeProvider::locks` 字段上的长注释是这条设计的规格说明，逐句照录如下（原注释英文，意为）：每个修改操作（`set_element`、`delete`、`write_neighbors`、`set_neighbors`、`append_vector`）对目标顶点 ID 恰好取得**一把**条带锁，完成工作后在作用域结束时释放 guard；没有操作会"持着第一把锁再去取第二把"，因此**死锁在结构上不可能**——不存在锁顺序问题。读（`get_neighbors`、`get_vector`）不取条带锁，依赖 bf-tree 的内置线程安全；读者可能看到部分更新的邻接表（例如 mid-append），但 bf-tree 保证读取不会崩溃或返回损坏内存。DiskANN 搜索容忍陈旧邻居——它本就是近似算法，瞬时不一致只短暂影响质量而不影响正确性（"affects quality briefly rather than correctness"）。

`set_element` 只锁 `id`（目标的条带），写全精度、写量化都在同一把锁里；`delete` 同理只锁 `gid`。没有任何操作会对"目标 ID"与"值里的邻居 ID"同时取锁——加一条 `u → v` 的边只锁 `u`，而 `v` 的邻接表可能是另一个线程同时在写的。所以邻接表的一致性粒度是"单个顶点"，图级别的双向链接不保证原子。

### 测试怎样验证这些性质

`neighbors.rs` 的测试是这套机制的规格断言。`test_concurrent_append_no_lost_edges`（`#[tokio::test(flavor = "multi_thread")]`）让 `stress_thread_count()` 个任务各向下标 0 的同一个顶点追加 `edges_per_thread = 20` 条不同的邻居边，`max_degree = num_threads * edges_per_thread`，外层重复 `outer_iterations = 100` 遍，最后断言长度等于 `num_threads * 20` 且每个期望 ID 都在——注释说没有每顶点写锁时 `append_vector` 的读-改-写会因 TOCTOU 非确定地丢边，这把锁把它堵住。`test_concurrent_append_independent_vertices` 让每个任务写自己不重叠的一段顶点，验证不同顶点的并发写不被全局化。`test_concurrent_reads_of_unwritten_ids`、`test_concurrent_read_write_consistency`、`test_new_from_bftree` 等覆盖未写、读写混合、快照加载路径。

## 一次操作里数据怎么变

写一条 `append_vector(0, &[t], &mut buf)` 的全过程（`t` 为某个线程的邻居 ID），跟着调用栈走：

1. `NeighborAccessor::write_append(0, &[t])`：`let _guard = self.locks.lock(0)`；条带 `stripe_index(0)` 取锁——`0 × MULT >> shift = 0`，永远落在第 0 条带。
2. `provider.append_vector(0, &[t], &mut self.buf)`：`AdjacencyList::with_capacity(dim)`；`get_neighbors_unlocked(0, …)` 读当前表（无锁，因为调用方已持锁）。
3. 逐项 `neighbor_list.push(t)`（`AdjacencyList::push` 去重）：已存在则 `new_neighbor_added` 为假，满 `max_degree` 则 `break`。
4. 有新边时 `set_neighbors_internal(0, &neighbor_list, &mut self.buf)`：`buf[..k] = neighbor_list`；`buf[dim-1] = len_to_cell(k)`；`bftree_insert(&adjacency_list_index, bytes_of(&0u32), buf 前 dim 个 I 的字节)`。
5. 返回；`_guard` 在 `write_append` 作用域结束 drop，`set_neighbors_internal` 的写入对之后取锁的同条带写者可见。

在第五步之前，任何不取锁的读者都可能读到旧版本的记录（上一次完整写入的 value，不含当前这次追加的边）。源码注释把读者可能看到的情形叫作"mid-append"（追加进行到一半）的邻接表：语义上是中间态——写者已经在追加，读者拿到的却是上一版邻接表。这一段要表达的是可见性的含义，并不是说 bf-tree 会把一条记录撕成两半读出来。多线程下，落在不同条带的顶点（例如 ID 0 与 1：条带 0 与 39）的上述步骤交错执行互不影响。`delete_vector(0)` 只做 `adjacency_list_index.delete(bytes_of(&0))`，它的锁由调用者保证——在 `NeighborProvider` 的公开面上 `delete_vector` 是 `pub fn`，文档没说"调用方必须持锁"，但 `NeighborAccessor`（`pub(crate)`）没有暴露删除，删除入口在 `Delete::delete` 里锁后调两个向量树，不删邻接表。

再按顺序对比另外两条写路径的数据变化，可以看出"取锁粒度 = 被改的那条邻接表的主人"：

- `write_neighbors(u, &[a, b])`：取 `u` 的条带锁；`set_neighbors` 查长度；`set_neighbors_internal` 把 `[a, b]` 放进 `buf[..2]`、`buf[dim-1] = len_to_cell(2)`，整条 `dim` 个单元写回。原表被整体替换为新表——长度从 2 变回 1 也是同一条路径（整条覆盖）。
- `set_element(ctx, &v, x)`：取 `v` 的条带锁，全精度树 `key = bytes_of(&usize v)` 的 value 换成 `x` 的字节；量化 store 存在时同一把锁里再换量化树里 key `v` 的压缩码。这三棵树互不相关，进入条带锁的只有 `v` 这一个下标。
- `delete(ctx, &v)`：取 `v` 的条带锁，删掉两棵向量树里 key `v` 的条目；邻接表树不变，也不取消别人邻接表里指向 `v` 的边——那由 `DiskANNIndex::inplace_delete` 的邻接表修补另走一趟。

几条路径之间只通过"同一个 ID 是否落同一条带"发生阻塞关系：`v` 与 `u` 同条带时，哪怕一个在改向量、一个在改邻接表，也要相互等待；落到不同条带就互不阻塞。读路径不参与这个排队——它在没有锁的情况下读取树中的最新已提交值。

## 关键取舍

**固定条带数 vs 每顶点一把锁。** 条带数只与核数相关（`(cores × 4)` 向上取整到 2 的幂、至少 64），内存与 `max_points` 无关；代价是"occasional false contention"——两个本无冲突的顶点可能落进同一条带而排队。冲突概率随条带数 1/count 下降，但不为零，源码文档承认这一点。锁表是 `Box<[Mutex<()>]>` 一块连续分配，不是每个顶点一次分配。

**读无锁 vs 强一致。** 读不加条带锁，省掉读侧的锁开销与缓存行争用；代价是读者可能看到更新中间态。源码的理由是 DiskANN 搜索近似容忍陈旧——这在前台检索路径（大量读、少量写）是净收益，在"读到你刚写的那条边"这种强一致语义下则不成立。

**空锁的 `Mutex<()>` 与毒化恢复。** 锁不包数据，所以 poison 后的 `into_inner()` 不涉及数据一致性判断，数据本身在 bf-tree 的写操作里保证完整（一次 `insert` 原子地替换 value，不会出现半条记录——"mid-append"指的是读者看到的仍是上一次完整写入，而不是一个撕裂的 value）。

**每次写都分配 `buf`？** `NeighborAccessor::scratch` 的 `buf: vec![I::zeroed(); self.dim]` 在访问器创建时分配一次，`append_vector` 内部的临时 `AdjacencyList` 在每次调用时分配一次——前者复用，后者不复用。这是一个可以改进的点，但源码现状就是这样。

**没有锁的可观测性。** `StripedLocks` 没有统计哪个条带被多少次争用、也没有持有者标签；压力测试靠最终长度与内容断言来暴露丢更新，不靠测量阻塞时间。

## 边界与常见误解

- **"条带锁保证同一个顶点的读者也互斥。"** 不是。读不加条带锁；同一个顶点的并发读完全并行，读到哪个版本由 bf-tree 的读语义决定。
- **"条带锁是每顶点一把锁的数组，下标就是顶点 ID。"** 下标是 `(id × 0x9E3779B97F4A7C15) >> (64 - log2(count))` 的乘法移位结果，ID 与条带不是一一对应。
- **"写边时会同时锁住边的两端。"** 只锁被写的那条邻接表的主人（`write_append(id)` 锁 `id`）；值里的邻居 ID 不取锁，所以跨顶点的一致性不在这一层。
- **"`NeighborProvider::append_vector` / `set_neighbors` 自己会加锁。"** 它们自己的文档写明不加锁；加锁的是 `NeighborAccessor::write_append` / `write_neighbors`（以及 `NeighborAccessorMut::set_neighbors`/`append_vector`），以及 provider 的 `set_element`/`delete`。
- **"记录里存了变长的邻居数，外加填充。"** value 恒为 `(1 + max_degree) × size_of::<I>()` 字节、计数固定放最后一个单元（`len_to_cell`/`cell_to_len`），不是变长记录；未用的中间单元不清零、读时由 count 截断。
- **"越高的 `max_degree` 只是内存多。"** 它还改变 `validate_record_size` 的 value 字节数：`max_degree = 500`、`I = u32` 时 `(501) * 4 + 4 = 2008 > 1952`，默认 config 下 `neighbor_provider` 直接报错（测试 `test_validate_rejects_undersized_neighbor_config`）。
- **"四种 `LeafReadResult` 对邻接表都像向量树那样返回瞬态错。"** 邻接表的 `NotFound` 特别地给空表（懒创建）；`Deleted` 与 `InvalidKey` 是 `ANNError`。
- **"`StripedLocks` 的毒化恢复意味着锁坏了还能用。"** `into_inner()` 只是忽略 poison 标志继续用；真正保证数据没坏的是 bf-tree 写操作的完整性。
- **"本页图里的时间是实测的耗时。"** 时间轴那张是教学示意——柱子的长短是假想的单位时间，不是 benchmark。真实耗时受 bf-tree 的页缓存、盘速、锁竞争影响，源码这里没有给出任何测量数据；能落到实处的只有 `stripe_index` 的乘法移位公式与 `count`/`hash_shift` 的计算。

## 源码落点

- `diskann-bftree/src/neighbors.rs`：`NeighborProvider`（23–29）、`new_with_config`（37–48）、`new`/`max_degree`/`new_from_bftree`（50–84）、`get_neighbors`/`get_neighbors_unlocked`（94–173）、`set_neighbors_internal`（192–215）、`set_neighbors`（229–237）、`append_vector`（248–273）、`delete_vector`（275–279）、`scratch`（281–287）、`NeighborAccessor` 与两个 trait impl（290–353）、`len_to_cell`/`cell_to_len`（363–378）、压力测试（715 起）。
- `diskann-bftree/src/locks.rs`：`StripedLocks`（19–22）、`HASH_MULTIPLIER`（26）、`new`（28–42）、`stripe_index`（45–47）、`lock`（50–55）。
- `diskann-bftree/src/provider.rs`：`BfTreeProvider::locks` 上方的加锁协议注释（208–226）、`locks: StripedLocks::new()`（328、1935、2100）、`SetElement` 里 `locks.lock`（660、697）、`Delete::delete`（491–505）、`neighbors()`（583–585）。
- `diskann-bftree/src/vectors.rs` / `quant.rs`：`get_vector_into` 亦无锁；两者的写经 `set_element` 锁目标 ID。

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)
- [Bf-Tree 论文（Microsoft Research）](https://www.microsoft.com/en-us/research/publication/bf-tree-a-modern-read-write-optimized-replacement-for-the-b-tree/)
- 同系列：[f62-bftree-provider-assembly.md](f62-bftree-provider-assembly.md)、[f63-bftree-provider-id-mapping.md](f63-bftree-provider-id-mapping.md)。

## 与主核 / AI 的关系

**对并发写索引的人：** 记住三件事——写邻接表前必须经由 `NeighborAccessor` 的写方法（它负责取条带锁），而 `NeighborProvider` 的 `set_neighbors`/`append_vector` 是"假定调用方已持锁"的；锁的是"这条邻接表属于谁"，不锁值里的邻居；读会看到更新中间态，需要强一致时应在外层做快照/版本检查。

**对数据库视角：** 条带锁类似 PostgreSQL 锁分片（lock partition）的思路——用有限数量的锁对象覆盖无限多的对象，付出键冲突与误阻塞的代价换取固定内存；而读不加锁、靠底层结构的线程安全，与 MVCC 的"读不阻塞写"在目标上相似、机制不同（没有版本链，靠"一次性替换整个 value"保证读者不撕裂）。Bf-Tree 自己的回写/快照机制（`use_snapshot`）与这把锁是两回事：前者管持久化一致性，后者管进程内写者互斥。

**对 agent 平台：** `StripedLocks` 的 tunable 只有"核数"，没有"每个条带的等待时间/冲突次数"可观测；若要把这类并发写做成可运维能力，至少要暴露每条的争用计数与等待时长——与 PostgreSQL 的 `pg_locks` 相比这是明显缺口。
