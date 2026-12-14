---
project: diskann
feature: workingset-cache-reuse
title: 工作集缓存复用向量：一次 fill 把候选向量钉在本地，剪枝不再回存储层取
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/workingset/mod.rs
    symbols: [View, ElementRef, Element, get]
  - path: diskann/src/graph/workingset/map.rs
    symbols: [Map, Generation, Capacity, Overlay, Projection, fill, prepare, entry, Builder]
  - path: diskann/src/graph/glue.rs
    symbols: [PruneAccessor]
  - path: diskann/src/graph/index.rs
    symbols: [robust_prune, occlude_list]
  - path: diskann/src/graph/config/mod.rs
    symbols: [max_occlusion_size]
---

# 工作集缓存复用向量：一次 fill 把候选向量钉在本地，剪枝不再回存储层取

## 先讲个场景

想象你在给一个内存放不下的大索引做插入。每插一个点，剪枝主循环要把候选池里的每个向量取出来，和已经选中的邻居比距离——`occlude_list` 里的 `map.get(*id)` 会在这条热路径上被调用很多次。如果 `map` 背后直接连着 Provider，那么每次 `get` 都是一次跨层读取：内存后端是随机访存，磁盘后端可能是扇区读，BfTree 后端要穿条带锁。

更糟的是，DiskANN3 的核心算法会在**同一批候选上连续跑多轮剪枝**：一次插入的反向边回填会触发多个目标点的 `add_edge_and_prune`，`multi_insert` 里又是整批向量反复参与候选判定。同一批 id 的向量被反复取很多遍。逐次回底层取，就是把时间全花在"把同一份数据搬进来"上，而真正该花时间的距离计算反而没多少。

DiskANN3 的答案是一个叫**工作集（working set）**的本地容器：在剪枝开始前，把这一批 id 的向量一次性 `fill` 到工作集里，之后 `View::get` 全在本地命中。这一页讲清三件事：工作集凭什么能省掉重复 IO（`View` 抽象 + `Map` 缓存）、四种 `Capacity` 怎么决定复用程度、以及 `Overlay` + `Projection` 如何让 `multi_insert` 的整批向量零拷贝直接进缓存。要强调的是，它省的是**搬运**，不是距离计算本身——后者一次也没少算。

## 一句话职责

工作集是剪枝阶段的向量本地视图：`PruneAccessor::fill` 把候选 id 的向量一次性灌进 `Map`，返回一个实现 `View` 的统一入口；`robust_prune` 经 `occlude_list` 用 `map.get(id)` 反复取向量，命中的是本地缓存而非 Provider。`Capacity` 四档控制跨轮复用强度，`Overlay` 允许把 `multi_insert` 的整批输入零拷贝当作 seed，省掉重复读取。

## 机制是什么

### 工作集是剪枝专用的向量缓存层

模块文档把定位写得很直白：`View<I>` 是一个只读视图，供 `occlude_list` 与距离计算使用。它的核心只有一个方法 `get(&self, id: I) -> Option<Self::Element<'_>>`——按 id 取元素，取不到返回 `None`。这个签名故意做得很薄：它不承诺可变、不承诺写入，只承诺"给 id 就能拿到可用于算距离的借用"。

关键在于 `Element` 与 `ElementRef` 这对关联类型。`Element<'a>` 受一个 `Reborrow<'b, Target = ElementRef<'b>>` 约束，意思是取出来的元素可以重新借用一个任意短的生命周期，把它和距离计算机期望的类型解耦。这正是"零拷贝"的类型层面保证：视图返回的是借用，不是新分配的拥有值。调用方拿到的引用活得刚好够这一轮距离计算，不需要为每次 `get` 付一次拷贝。

### 跨多轮剪枝复用：省的是重复 IO

`workingset/mod.rs` 文档明确写了动机：核心索引算法会在多轮 prune 之间复用同一个工作集对象。用户可以借此把工作集当缓存用——复用上一轮取回的向量，减少总取回数；代价是额外的内存占用。

这里的经济账要算清。剪枝主循环本身是 `O(candidates²)` 的距离比较，这部分 CPU 无法省；但每个候选向量"从 Provider 到本地"的搬运，原本要在每一轮、每个目标点重复发生。工作集把搬运次数从"轮数 × 目标点数 × 候选数"压到大致"首次 fill 的候选数"。对磁盘后端，这直接意味着少读很多扇区；对内存后端，是把分散的随机访存收拢成一批顺序填充。**提升来自 IO 合并，不是算法复杂度变化**——这一点是理解这页所有取舍的钥匙。

### 四种 Capacity：复用强度的四档旋钮

`Capacity` 是 `Builder` 的构造参数，决定 `Map` 内部 HashMap 的淘汰策略，四档语义在 `map.rs` 里写得很清楚：

- `Capacity::None`：完全不复用。每次 `fill` 前清空整个 map，等价 `Some(0)`。适合"每批数据完全无关、缓存命中率为零"的场景，省掉维护缓存的开销。
- `Capacity::Default`：把容量设为调用方给的默认值，典型是 `Config::max_occlusion_size`。这允许一定复用，又把内存上界钉在"剪枝本来就会用到的规模"——源码注释称这是开箱即用的推荐档。
- `Capacity::Some(n)`：显式覆盖容量，允许比 `Default` 更激进的缓存，仍有上界。
- `Capacity::Unbounded`：永不淘汰条目，可能无界增长，源码直接警告"use with care"。

`resolve(default)` 把四档翻译成具体容量：`None→Some(0)`、`Default→Some(default)`、`Some(x)→Some(x)`、`Unbounded→None`（用 `Option::None` 表示无上界）。注意这里有两层 `None`：`Capacity::None` 是"零容量"，而解析结果的 `Option::None` 是"无上界"，语义完全相反，是最容易读错的一处。

### Eviction Policy：generation 标记与钉住

`Map` 的淘汰用**代际（generation）**标记实现。`Map` 持有一个 `generation: u32`，每个条目包在 `Generation<T>` 里，记着自己属于哪一代。`fill` 先调 `prepare`：`new_generation` 把当前代加一（用 `wrapping_add` 防溢出），然后把本次 `itr` 中**已经存在**的条目的 generation 更新为当前代——这一步叫 `promote`，被 promote 的条目就是"钉住"的，不会被淘汰。接着 `evict` 用 `retain` 把 generation 不等于当前代的条目删掉，直到腾出足够空间（`final_size - capacity`）。最后才逐个取缺失的向量填进去。

这套"钉住 + 淘汰旧代"的策略保证了一个关键性质：**本次要用的向量绝不会被上一轮的淘汰误删**。源码把它写成契约——"items of the `Map::fill` iterator that are already present will not be evicted"。代价是淘汰顺序"unspecified"（不保证最久未用优先），因为 `retain` 只是扫一遍删够数就停。

### Overlay 与零拷贝 seed

`multi_insert` 场景下，整批输入向量本来就在调用方手里。如果工作集还逐条从 Provider 取，等于把已经在内存里的数据又读一遍。`Overlay<K, P>` 解决这个浪费：它是一个不可变、零拷贝的 seed 层，`overlay: Arc<dyn MapLike<K, P>>`，克隆很便宜。`Overlay::from_batch(batch, ids)` 接收 `glue::Batch` 与 id 列表，只建一张 `HashMap<K, usize>` 把 id 映射到批次位置，数据本身不复制。查找时 `self.batch.get(idx).into()` 直接从原批次投影出元素。

`Map` 的 `View::get` 先查 overlay、再查 fill 层（`or_else`），overlay 优先。于是 `multi_insert` 的整批向量天然成为工作集的 seed：批内候选在剪枝时直接命中 seed，一次读取都不用。`Builder::with_overlay` 把 overlay 装进 `Map`，而 `Builder` 本身同时是 `MultiInsertStrategy::Seed` 类型——策略返回 Builder，后续用它造带 seed 的工作集。

<figure class="wiki-viz" data-viz="diskann-workingset-cache-hierarchy" data-kind="cache-hierarchy" data-title="向量从 Provider 到工作集再到剪枝内核的搬运层级"></figure>

## 数据结构长什么样

### Map 的四个字段

`Map<K, V, P: Projection = Reborrowed<V>>` 内部就四个字段，排布直接决定了缓存行为：

| 字段 | 类型 | 作用 |
|---|---|---|
| `map` | `hashbrown::HashMap<K, Generation<V>>` | 本地缓存本体，key 是向量 id，value 带代际标记 |
| `overlay` | `Option<Overlay<K, P>>` | 不可变零拷贝 seed，优先于 map 命中 |
| `capacity` | `Option<usize>` | 目标容量，`None` 表示无上界；每次 fill 收拢到这个规模 |
| `generation` | `u32` | 当前代号，`new_generation` 用 `wrapping_add` 递增 |

注意 `map` 的 value 不是裸 `V` 而是 `Generation<V>`。这个包装就是"借用标记"的落点：它把"值是什么"和"这一轮还该不该留着"两件事放在同一个槽里，淘汰时只看 generation，不用额外的 LRU 链表或访问时间戳。

### Generation 与借用状态

`Generation<T>` 只有两个字段：`generation: u32` 和 `value: T`，提供 `new`、`value`、`value_mut`、`into_inner` 四个 accessor。它不实现 `Clone`，也不暴露 generation 的公开读接口（只有测试辅助函数 `generation_of` 能读）。这个封装意味着外部无法伪造一个条目属于哪一代——代际只在 `prepare`/`promote`/`get_mut`/`entry` 这些受控入口里被改写。`get_mut` 有个副作用值得记：它会把命中的条目标成当前代，相当于"我碰过它，别淘汰"。

### Entry 三态

`Map::entry(key)` 返回一个三态枚举，这是工作集"seed 与 fill 层如何合并"的核心：

- `Entry::Seeded(P::Element<'a>)`：key 在 overlay 里，直接携带投影后的元素——这是零拷贝命中，既不在 map 里插入，也不分配。
- `Entry::Occupied(OccupiedEntry)`：key 在可变 map 层，可读可写；构造时顺手把它的 generation 更新为当前代。
- `Entry::Vacant(VacantEntry)`：两层都没有，可以插入新值，插入时打上当前 generation。

`fill` 内部只用 `Vacant` 分支：遍历 id，只有 `Vacant` 才调闭包 `f(i)` 取值并插入；`Seeded` 与 `Occupied` 都被跳过。这就是"已缓存的不重复取"的实现。

### Projection：存储类型与借用视图解耦

`Projection` trait 有 `Element<'a>` 与 `ElementRef<'a>` 两个关联类型，作用是让 `Map` 里存的类型 `V` 和 `View::get` 返回的类型不是同一个。两个内置实现：

- `Ref<T>`：把 `Box<T>` 投成 `&T`（`Project<Ref<T>> for Box<T>`），把 `Vec<T>` 投成 `&[T]`。适合 `V = Box<[f32]>`、视图要 `&[f32]` 的常规情形。
- `Reborrowed<T>`：默认投影，调 `T::reborrow()`，用 `AsReborrowed<'a, T>` 包一层，让视图元素类型匹配 accessor 的 `ElementRef`。

这个 trait 存在的理由是 overlay 与 map 的存储形态可能不同：`from_batch` 的 batch 元素经 `Into<P::Element>` 转成视图元素，map 里的拥有值经 `Project::project` 转成同一种视图元素。两条路汇到同一个 `Element` 类型，`View::get` 才能用 `or_else` 无缝合并。

### Overlay、MapLike 与 BatchOverlay

`Overlay<K, P>` 是对对象安全 trait `MapLike<K, P>` 的一层薄封装，`MapLike` 要求 `get(&K) -> Option<P::Element<'_>>` 与 `contains_key`。两个实现者：一是 `hashbrown::HashMap<K, V>`（经 `Project<P>` 投影），二是私有的 `BatchOverlay<K, B>`。`BatchOverlay` 存 `Arc<B>` 加 `indices: HashMap<K, usize>`，`get` 就是"查位置 → 从 batch 取第 idx 个元素 → 转成视图元素"。`Overlay` 的文档说它"cheap to clone"——因为底层是 `Arc`，克隆只加引用计数，整批输入向量在多个任务间共享也不复制。

### Builder：既是构造器也是 Seed

`Builder<K, P>` 只有 `overlay: Option<Overlay<K, P>>` 与 `capacity: Capacity` 两个字段，提供 `new`、`with_overlay`、`build(default_capacity)`。`build` 调 `capacity.resolve(default_capacity)` 算出目标容量，用 `HashMap::with_capacity` 预分配，generation 从 0 起。它实现了 `Clone`，所以能被多个 `seeded_prune_accessor` 各造一份工作集——每份都有自己的 HashMap，但共享同一个 `Arc` 背后的 batch。

<figure class="wiki-viz" data-viz="diskann-workingset-struct" data-kind="struct-layout" data-title="工作集里键值槽位与借用标记的排布"></figure>

## 怎么实现的

### 第一步：PruneAccessor::fill 造出工作集

整条链的入口是 `glue.rs` 里 `PruneAccessor` 的 `fill` 关联方法。它接收候选 id 的迭代器，返回 `(View, computer)` 一对：视图用来按 id 取向量，computer 是配套的距离计算器。trait 约束 `type View<'a>: workingset::View<Self::Id, ElementRef<'x> = Self::ElementRef<'x>>` 把工作集视图的借用类型与 accessor 自己的元素引用类型焊死——这正是 `Projection` 要保证的对应关系。`Map` 是这个 trait 的默认实现，provider 也可以换成自己的工作集类型。

### 第二步：robust_prune 在热路径前一次性 fill

`index.rs` 的 `robust_prune` 在调 `occlude_list` 之前做一件事：`let (view, computer) = accessor.fill(context.pool.iter().map(|n| *n.id())).send().await?`。候选池 `context.pool` 里的所有 id 被一次性交给 `fill`，返回的 `view` 传进 `occlude_list`。这一步之后，主循环里每一个 `map.get(*id)` 都在本地 HashMap（或 seed overlay）里命中，不再触碰 Provider。**把一次批量读取放在循环外，是这个机制的全部魔法**。

### 第三步：fill 的主流程

`Map::fill(itr, f)` 只有几行：先把 `itr` 变成 `ExactSizeIterator`（还要求 `Clone`，因为 prepare 要用一遍、主循环要用一遍），调 `self.prepare(itr.clone())`，然后遍历 `itr`，对每个 id 走 `entry(i)`，只有 `Vacant` 分支才调 `f(i)?`——闭包返回 `Ok(Some(value))` 就插入，`Ok(None)` 表示这个 id 暂时跳过（可容忍的瞬时错误），`Err(e)` 直接中断并把错误传出去。最后返回 `self.view()`。返回值是借用的 `View`，生命周期绑在 `&mut self` 上，调用方拿到的视图只在 map 存活期间有效。

### 第四步：prepare 钉住与淘汰的具体算术

`prepare` 先无条件 `new_generation`。若 map 为空直接返回；若有 `capacity`：容量为 0 就 `clear()` 全部清掉；否则 `len = itr.len()`，`promoted = self.promote(itr)` 数出本次要用的、已在 map 里的条目并把它们标成当前代，`extra_needed = len - promoted` 是还需要新取的数量，`final_size = map.len().saturating_add(extra_needed)` 是填满后的预估规模，最后 `final_size.checked_sub(capacity)` 算出要淘汰多少，交给 `evict`。这段算术的意图是：**先按最坏情况（所有缺失都要补）预估最终大小，再提前淘汰到容量以内**，避免 fill 完后超限。

### 第五步：promote 与 evict 的配合

`promote` 用 `itr.filter(...)` 对每个 key 查 map，命中的把 `tagged.generation` 写成当前代并计入 `promoted`。注意它不消费整个迭代器语义——文档特意警告"itr may not be consumed"，调用方不能依赖它被走到末尾，这也是 `fill` 要传 `itr.clone()` 的原因。`evict` 用 `retain` 扫描：命中当前代的条目保留，其它条目在 `remaining` 归零前被删掉，归零后剩下的全保留（只是走完 retain 流程）。淘汰数量是"实际删掉的"，可能小于请求数——当旧代条目不够时。

### 第六步：View 的统一查找顺序

`View::get(id)` 的实现只有一行链式表达式：先 `self.map.overlay.as_ref().and_then(|s| s.get(&id))`，再用 `or_else` 回落到 `self.map.map.get(&id).map(|v| v.value().project())`。overlay 优先这一条是硬语义——它保证 seed 里的向量（来自本批输入，最新）盖过 fill 层里可能残留的同 id 旧值。`View` 文档也点明：启用复用时，map 里所有条目都可见，不只是最近一次 fill 的——这正是"缓存"的表现，也解释了为什么 stale 条目有可能存在。

### 第七步：insert 不覆盖 seed

`Map::insert(key, value)` 开头先检查 overlay：若 key 在 seed 里就直接返回 `None`，什么也不插。源码注释写得很清楚——"seed keys and map keys are disjoint"。这是一条不变式：同一个 id 绝不会同时存在于两层，否则 `View::get` 的优先级就会掩盖 map 层的新写入。`contains_key` 则是两层都查，反映"逻辑上这个 id 有没有向量"。

### 第八步：zero-copy seed 的三段拼装

`multi_insert` 的零拷贝路径由三段拼成。其一，策略的 `finish` 把整批输入做成 `Overlay::from_batch(batch, ids)`——batch 是调用方的 `Arc<B>`，只建 id→位置的索引表。其二，把这个 overlay 经 `Builder::with_overlay` 装进 Builder，作为 `MultiInsertStrategy::Seed` 返回。其三，每个剪枝任务用这个 Builder `.build(capacity)` 造出带 seed 的 `Map`。批内候选在剪枝里按 id 命中时，`View::get` 第一步就在 overlay 里找到，直接从原 batch 投影出切片，**连 HashMap 都不用查，更不用说回 Provider 读**。

### 第九步：为什么 stale 条目不会毁掉图质量

复用缓存的最大风险是陈旧：某 id 的向量在 provider 里已经更新，缓存里还是旧值。源码给的答案是"生命周期隔离"——核心算法只在一次逻辑操作期间（比如回填反向边的那一段）保留工作集，不跨操作持久化。操作结束，工作集连同它的 HashMap 一起丢弃，下次操作重新 fill。这样 stale 窗口被限制在一次操作内，而一次插入过程中同一批点的向量通常不变。测试 `grid_insert.rs` 用 `working_set_reuse` 开关对比开关前后建出的图，验证启用复用后图保持不变——这是"缓存只影响读取路径、不影响算法结果"的直接证据。

<figure class="wiki-viz" data-viz="diskann-workingset-hit-flow" data-kind="flow-chart" data-title="命中缓存与未命中的两条取数分叉"></figure>

## 一次操作里数据怎么变

拿一批 4 个候选 id `[2, 5, 9, 14]`、容量 3（模拟 `Capacity::Some(3)`）走一次 `fill`，看工作集内部状态。假设第 1 轮 fill 的是 `[2, 5, 9]`，第 2 轮 fill `[5, 9, 14]`，overlay 里有 seed id 14。

| 步 | 动作 | 当前代 | map 内容（id→代） | overlay | `View::get(14)` 来源 |
|---|---|---|---|---|---|
| 0 | build，generation=0 | 0 | 空 | {14} | seed 命中 |
| 1 | fill `[2,5,9]` → prepare | 1 | 空（map 原本为空） | {14} | seed 命中 |
| 2 | fill 逐个 Vacant 插入 | 1 | 2→1, 5→1, 9→1 | {14} | seed 命中 |
| 3 | 第 2 轮 fill `[5,9,14]` → prepare，new_generation | 2 | promote 5、9 到代 2，14 不在 map | {14} | seed 命中 |
| 4 | evict：`final_size=2+1=3`，无需淘汰 | 2 | 5→2, 9→2 | {14} | seed 命中 |
| 5 | fill：5、9 已 Occupied 跳过，14 在 overlay 跳过 | 2 | 不变 | {14} | seed 命中，零读取 |
| 6 | 若第 3 轮 fill `[9,20,21,22]`（4 个 > 容量 3） | 3 | promote 9，evict 掉代 2 的 5 | {14} | seed 命中 |

几个容易看漏的点。第 5 步里 14 既不在 map 也不需要 insert——它从 seed 直接命中，这就是 zero-copy 的实际效果：即使工作集容量只有 3、14 从没进过 HashMap，`get(14)` 照样有值。第 6 步的淘汰发生在 `fill` 之前：`final_size` 按 4 个缺失预估会超过容量 3，于是先把代 2 的 5 删掉；9 因为是本轮要用的被 promote 到代 3，不会被误删。第 4 步的"无需淘汰"是因为预估规模刚好等于容量——这是 `checked_sub` 返回 0 的情形。

### prepare 与 fill 为什么分两步

`fill` 先调 `prepare` 再逐个处理，不是多此一举。`prepare` 只做两件事：给本轮分配一个新代号、按新代号把目标 id 在 map 里的状态标成「将晋升」。真正的插入、晋升与淘汰留到第二步。分开的好处是：两步之间可以按 `missing_count` 精确预估 `final_size`——如果它超过容量，就在任何新数据写入前先淘汰旧代。若合并成一步，就会出现「先插满再发现超容、不得不删刚插的」的浪费，甚至可能在淘汰判断里误删本轮要用的 id。代号机制让"本轮要用的"有明确标记（新代），淘汰只挑旧代，这就是第 6 步里 9 被保住而 5 被删掉的根据。

### 代号的单调递增与回绕

`generation` 是 `u64`，每次 `fill` 加一，实际运行中不会回绕。代号的唯一用途是比较新旧：本轮代号最新的就是"正在用"，旧代就是可淘汰候选。它不表达访问顺序（不像 LRU 记录具体时间戳），只表达"属于哪一轮 fill"——一个批次内的所有 id 共享同一代，因此淘汰是以整批为单位而非单个 id。这是它比 LRU 省内存的原因：每个 entry 只存一个 8 字节代号，不需要链表指针或时间戳。代价是批内没有优先级，一批 4 个 id 要么全留要么按旧代整体淘汰。

再看一次纯缓存未 seed 的对照：若没有 overlay，第 5 步的 14 就是 `Vacant`，会触发闭包 `f(14)` 回 Provider 取一次，并插进 map 打上代 2。**这一取一插的差别，就是缓存命中和未命中的全部代价差**。

## 关键取舍

### 取舍一：generation 标记 vs 真正的 LRU

`Generation<T>` 只记一个代号，淘汰时 `retain` 扫一遍删够数就停，源码明说顺序 unspecified。真 LRU 要维护访问链表或时间戳，每次 `get` 都要更新。工作集选了廉价方案：一次 `new_generation` 加一次 `retain` 完成整批淘汰，代价是淘汰顺序不精确。对剪枝这种"本轮要用的钉住、其余随便丢"的访问模式，精确 LRU 带来的收益微乎其微。

### 取舍二：Overlay 零拷贝 vs 统一复制进 map

如果把 batch 向量全复制进 HashMap，实现会简单很多——查找只有一条路径，不用 `Projection` 这层抽象。但 `multi_insert` 的输入本来就在内存里，再复制一遍就是纯浪费，而且批越大浪费越线性。源码选择用 `Projection` 把两种存储形态统一到同一个视图类型，换来零拷贝，代价是类型系统复杂度上升（三个关联类型、两个 trait、`or_else` 合并）。

### 取舍三：缓存上限默认取 max_occlusion_size

`Capacity::Default` 把缓存容量钉在 `max_occlusion_size`——剪枝本来就要用到的 occlusion 列表大小。这个选择的含义是：缓存带来的额外内存不超过算法自身的临时空间，属于"免费搭车"。想要更高命中率可以 `Some(n)` 放大，想要零开销用 `None`。源码把默认放在"既不额外吃内存、又能吃到大部分复用收益"的那个点上。

### 取舍四：生命周期隔离 vs 跨操作持久缓存

让工作集跨操作存活能进一步提高命中率，但 stale 风险会累积——向量更新后旧值会一直留在缓存里。源码选择"一次逻辑操作一份工作集"，操作结束就丢。这是用一点命中率换正确性：缓存只优化读取路径，不改变图的结果，这一点被 `grid_insert` 测试锁住。

## 边界与常见误解

**误解一：以为工作集省的是距离计算。** 它一个距离都没少算。`occlude_list` 里的 `robust_prune` 照旧跑完整个候选扫描。省的是"把向量从 Provider 搬到内存"这一步，尤其在磁盘或 BfTree 后端上，这才是大头。

**误解二：以为 `Capacity::None` 和 `resolve` 结果的 `None` 是一回事。** 完全相反。`Capacity::None` 解析成 `Some(0)`——零容量，每次 fill 清空；`capacity: Option<usize>` 字段为 `None`（来自 `Capacity::Unbounded`）才是无上界、永不淘汰。读 `Map` 字段时尤其容易混。

**误解三：以为 `get` 会查 map 再查 overlay。** 顺序是 overlay 先、map 后，`or_else` 保证 seed 命中优先。这是为了让本批输入的最新向量盖过 fill 层可能残留的旧值。

**误解四：以为 `insert` 会覆盖 seed 里的同 id 值。** 不会。`insert` 发现 key 在 overlay 里就返回 `None` 并跳过。`Seeded` 与 map 条目不相交是一条硬不变式。

**误解五：以为 `View::get` 返回的借用能活过工作集。** 不能。返回类型是 `Self::Element<'_>`，生命周期绑在 `&self` 上；工作集 `drop` 后所有借来的元素失效。`Reborrow` 约束让借用能缩短到刚好够一次距离计算，但不能延长。

**误解六：以为启用复用会改变建出的图。** `grid_insert.rs` 专门用 `working_set_reuse` 开关对比过，开与关建出的图相同。缓存只优化读取路径，不改变剪枝逻辑——这是它能安全默认启用的前提。

**误解七：以为 `fill` 的闭包会被每个 id 调用。** 只有 `Vacant` 分支才调。已经在 map 或 overlay 里的 id 根本不进闭包。闭包的 `Ok(None)` 返回表示"这个 id 暂时取不到，跳过"，不是错误。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann/src/graph/workingset/mod.rs` | `View` / `get` / `ElementRef` / `Element` | 只读视图契约，借用元素与距离计算机解耦 |
| `diskann/src/graph/workingset/map.rs` | `Map` / `Generation` / `Capacity` | 缓存本体、代际标记、四档淘汰策略 |
| `diskann/src/graph/workingset/map.rs` | `fill` / `prepare` / `entry` | 批量填充、钉住与淘汰、三态判定 |
| `diskann/src/graph/workingset/map.rs` | `Overlay` / `Projection` / `Builder` | 零拷贝 seed、存储与视图解耦、构造器兼 Seed |
| `diskann/src/graph/glue.rs` | `PruneAccessor` | `fill` 返回 `(View, computer)`，工作集接入剪枝的入口 |
| `diskann/src/graph/index.rs` | `robust_prune` / `occlude_list` | 循环外一次 fill，循环内 `map.get` 命中缓存 |
| `diskann/src/graph/config/mod.rs` | `max_occlusion_size` | `Capacity::Default` 的容量来源 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：`graph/workingset` 模块的源码与本页全部符号的出处。
- [DiskANN RFC 00859：FillSet](https://github.com/microsoft/DiskANN/blob/main/rfcs/00859-fillset.md)：工作集与剪枝、multi-insert 解耦的设计动机，解释 `WorkingSet` 关联类型为何独立出来。
- [hashbrown HashMap 文档](https://docs.rs/hashbrown/latest/hashbrown/struct.HashMap.html)：`Map` 底层 `with_capacity` / `retain` / `entry` API 的语义来源。

## 与主核 / AI 的关系

工作集这一层对应主核（多模态数据库内核）里的缓冲池与算子本地缓存：都是"把反复访问的数据钉在离计算更近的地方"。三点工程启示值得记下。

其一，**缓存优化的是搬运而非算法**。给 agent 的检索链路做加速时，先分清瓶颈是距离计算还是数据搬迁——工作集这类机制只对后者有效，误用只会加内存不见收益。

其二，**零拷贝靠类型系统兑现**。`Projection` 把"存储形态"和"借用视图"分开，`Reborrow` 把借用生命周期缩短到刚好够用。让 agent 生成这类代码时，与其口头要求"别拷贝"，不如把接口设计成只能返回借用。

其三，**缓存的生命周期边界就是正确性的边界**。工作集只活一次逻辑操作，stale 窗口被封死。长期运行的 agent 知识库若做向量缓存，必须明确"缓存何时失效"，否则更新会静默地读到旧值——主核的 MVCC 与 `VACUUM` 之所以要可查询，正是同一个道理。
