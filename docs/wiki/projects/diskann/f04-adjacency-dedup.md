---
project: diskann
feature: adjacency-dedup
title: 邻接表结构与去重约束：一层 Vec 包装如何让反向边反复回填也不会撑爆表
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/adjacencylist.rs
    symbols: [AdjacencyList, edges, with_capacity, capacity, push, extend_from_slice, contains, all_unique, from_iter_untrusted, overwrite_trusted, resize, ResizeGuard, UniqueIter, debug_check_uniqueness]
  - path: diskann-vector/src/contains/mod.rs
    symbols: [ContainsSimd, contains_simd]
  - path: diskann/src/graph/index.rs
    symbols: [add_edge_and_prune, get_neighbors, append_vector, set_neighbors, robust_prune_list]
  - path: diskann/src/graph/internal/backedge.rs
    symbols: [BackedgeBuffer, Inner, push]
---

# 邻接表结构与去重约束：一层 Vec 包装如何让反向边反复回填也不会撑爆表

## 先讲个场景

Vamana 建图时，一条边会从左端点写到右端点的出边表，再从右端点作为反向边回填到左端点的入边表。批量插入、就地删除、反向边聚合都会反复往同一张邻接表里追加 ID。问题来了：这些写路径彼此并不知道对方已经写过什么——同一条边可能被插入主路径写一次、被反向边聚合再写一次、被删除修复又写一次。如果邻接表只是一个裸 `Vec<ID>`，重复边会一条条堆进去，度数上限很快被相同的边占满，图遍历在一条死路上反复打转。

DiskANN3 的答案是把边数组包进一个 `AdjacencyList<I>` 类型，让"追加"这个动作本身带判重：`push` 先查再插，`extend_from_slice` 逐项调用 `push` 并返回真正新增的数量。调用方拿到这个返回值，就能判断"这次写入有没有改变表"——没变就可以整段跳过，避免无谓的邻接表重剪。这一页就讲这层薄薄的包装：它内部只是 `Vec<I>` 加一个 `#[repr(transparent)]`，凭什么能承担"边不重复"的约束，以及它在反向边回填、批量聚合、就地删除三条路径上分别怎么工作。

更值得玩味的是这层约束的"软"性质。源码注释写得很直白：这些方法"帮助确保"列表元素唯一，但"unsafe 代码不得依赖这个保证"。也就是说去重是 API 纪律，不是类型系统的证明。总有受信路径（`from_iter_unique`、`overwrite_trusted`）绕过检查直接构造，只在调试构建里用 `debug_assert!` 兜底。理解这种"运行时判重 + 受信构造 + debug 检查"的三层结构，才算真正看懂这个类型。

## 一句话职责

`AdjacencyList<I>` 在裸 `Vec<I>` 外包一层去重追加 API：`push` 经 `ContainsSimd` 判重后插入、`extend_from_slice` 返回真实新增数、受信构造路径只在 debug 下校验唯一性，`add_edge_and_prune` 据此判断反向边写入是否值得触发重剪。

## 机制是什么

### 它解决什么

**第一，让重复写入变成无操作。** 反向边回填时，同一个 source 可能已经被之前的插入加过新点 ID。`extend_from_slice` 返回 0 就让 `add_edge_and_prune` 直接 `return Ok(())`，连邻接表都不写回。省掉的不只是一次 provider 写入，还有一次可能触发的二次剪枝。

**第二，把"新增了多少"变成可观测信息。** `extend_from_slice` 的返回值是本章最关键的接口设计：调用方不关心表里现在有什么，只关心"这次改了多少"。`add_edge_and_prune` 用 `num_new_edges` 判断是否需要 `append_vector` 只追加新增的那段，而不用整体 `set_neighbors` 写回。

**第三，给受信来源一条快车道。** 批量插入里有些来源（哈希集合的迭代、单元素、有序区间）在类型层就能保证唯一，源码用 `UniqueIter` 标记 trait 把它们标出来，`from_iter_unique` 直接收集、不判重。这是"知道唯一就不重复检查"的性能取舍——但 trait 没标 `unsafe`，所以通用 unsafe 代码仍不能依赖它。

### 三层唯一性结构

`AdjacencyList` 的唯一性不是单一机制，而是三层叠加：

1. **运行时判重**：`push` / `extend_from_slice` / `contains` 经 `ContainsSimd::contains_simd` 线性扫描现有边，重复就不插。这是唯一在生产构建里真正生效的保护。
2. **受信构造**：`from_iter_unique` 接受实现 `UniqueIter` 的迭代器（`HashSet` 迭代、`Range<u32>`、`Once`、`Copied<I>` 等），`overwrite_trusted` / `remap_trusted` 由调用方断言唯一，都不做运行时判重。
3. **调试断言**：`overwrite_trusted` / `remap_trusted` / `ResizeGuard::finish` 收尾时调用 `debug_check_uniqueness`，内部是 O(len²) 的 `all_unique`，只在 debug 构建生效，release 下被优化掉。

这三层的分工很清晰：热路径用 1，可信来源用 2 跳过检查，3 在开发期兜住 2 的错误假设。源码明确说 3 的实现"不快，但只在 debug 跑，还免去了 `Eq + Hash` 或 `Ord` 的约束"。

### 它不解决什么

- **不提供类型系统证明**：`#[repr(transparent)]` 让类型与 `Vec<I>` 布局相同，但 `UniqueIter` 不是 `unsafe trait`，注释明说 unsafe 代码不能依赖唯一性。
- **不排序**：`push` 保持插入顺序；需要排序时调用方显式调 `sort`（内部 `sort_unstable`）。
- **不按距离维护边序**：邻接表只是 ID 集合，距离在剪枝时现算；紧邻的最近边未必排在数组前面。
- **不负责持久化格式**：磁盘索引的"头扇区 + 定长节点扇区"布局是 provider 层的事，与这个内存结构解耦。

### 上下游是谁

- **上游**：`DiskANNIndex::add_edge_and_prune` 读出邻接表后调 `extend_from_slice`；`occlude_list` 用 `resize` 拿 `ResizeGuard` 写入剪枝结果；`BackedgeBuffer::Many` 内部持有一张 `AdjacencyList` 做批量聚合。
- **下游**：`ContainsSimd` trait 由 `diskann-vector` crate 提供，`u32`/`u64` 各有 x86_64 SIMD 与 fallback 两套实现。
- **邻居**：`SortedNeighbors` 用类似的"包装 + 约定"思路表达"按距离有序"，两者共同构成图算法的数据结构底座。

<figure class="wiki-viz" data-viz="diskann-adj-struct" data-kind="struct-layout" data-title="邻接表内部边数组与容量字段的排布"></figure>

## 数据结构长什么样

### AdjacencyList：一个字段的类型

`AdjacencyList<I>` 的定义只有一个字段：`edges: Vec<I>`，标了 `#[repr(transparent)]`。没有独立的 `len` 或 `capacity` 字段——长度与容量都是底层 `Vec` 的元数据，`len()` / `capacity()` 通过 `Deref` 与直接方法暴露出来。`with_capacity(capacity)` 预分配底层数组，`new()` 不分配。这个"薄包装"决定了它的性能特征：判重是线性扫描，没有哈希索引，所以对短表很快、对长表是 O(n) 每次插入。

`Deref<Target = [I]>` 让邻接表能当只读切片用，`Index` 让 `list[i]` 直接索引底层数组；`From<AdjacencyList<I>> for Vec<I>` 把包装拆掉且不分配——这些实现让它在算法代码里几乎和 `Vec` 一样好用，只有写入口被收窄到带判重的 API。

### push 与 extend_from_slice

`push(i)` 先 `if !self.contains(i)`，为真才 `self.edges.push(i)` 并返回 `true`，否则返回 `false`。`contains(i)` 调用 `I::contains_simd(self, i)`——把判重下放到元素类型，由 `diskann-vector` 决定用 SIMD 还是标量循环。`extend_from_slice(is)` 写成一行 `is.iter().filter(|&i| self.push(*i)).count()`，既逐项判重，又顺带去掉 `is` 内部的重复项，返回真正插入的个数。

`last(count)` 返回末尾 `count` 个元素的切片，配合 `push` 的返回值就能精确拿到"这次新增的那段"——`add_edge_and_prune` 正是用 `adj_list.last(num_new_edges)` 得到要 `append_vector` 的内容。

### ResizeGuard：先扩容再收口

`resize(capacity)` 把底层数组扩容到指定长度（不足处填默认值），返回一个 `ResizeGuard`。调用方通过 `DerefMut` 写入，最后必须调 `finish(at_most)` 把表截断到实际长度。关键在 `Drop` 实现：如果守卫被丢弃而没调 `finish`，整张表会被 `clear()` 清空——这是一个"忘记收口就丢数据"的护栏，逼调用方显式确认写入完成。`finish` 内部同时调 `debug_check_uniqueness`。剪枝路径里 `occlude_list` 就是 `resize(found)` → 逐个写 ID → `finish(found)` 的标准用法。

### BackedgeBuffer 的分档免分配

反向边聚合用 `BackedgeBuffer<I>`，内部枚举 `Inner` 有 `None / One / Two / Three / Four / Many(AdjacencyList<I>)` 六档。源码注释说反向边长度分布"严重偏向 1 或 2"，所以前四档完全不分配堆内存，超过四条才落到 `Many`。`push` 用 `mem::replace` 把 `inner` 换成 `None` 再按档位重建——注释说这比通过可变引用操作"生成的代码好得多"。它复用了 `AdjacencyList` 作为 `Many` 档的存储，因此批量反向边一样享受去重。

### 几组辅助方法的实际用途

`retain(f)` 把谓词为假的边删掉，就地删除路径用它过滤 `to_remove`；`clear` 清空但保留容量，`truncate(len)` 缩到指定长度且不重新分配——这两个方法在 `ResizeGuard` 与剪枝 scratch 复用里反复出现。`sort` 内部走 `sort_unstable`，只在需要确定顺序时调用（例如写出磁盘前的规整）。`From<I>` 让单个 ID 直接变成一张单元素邻接表，`From<AdjacencyList<I>> for Vec<I>` 则把包装拆掉交还裸数组且不分配——相邻代码因此能在"包装"与"裸数组"之间零成本切换。

`all_unique` 是唯一性检查的入口：它新建一张空表，把自身所有元素 `extend_from_slice` 进去，比较返回的新增数是否等于自身长度——利用的正是 `push` 的判重语义。`debug_check_uniqueness` 包一层 `debug_assert!` 调它，注释坦言这是 O(len²) 的实现，"不特别快，但只在 debug 跑，还免去了对 `Eq + Hash` 或 `Ord` 的要求"。这句话点出了整个设计的取舍核心：为了对元素类型只要求 `ContainsSimd`，宁可让唯一性检查走线性扫描、且只在开发构建里做。

<figure class="wiki-viz" data-viz="diskann-adj-collection" data-kind="collection-state" data-title="同一顶点在插入前后的边集合快照"></figure>

## 怎么实现的

### 第一步：读出邻接表

`add_edge_and_prune` 先 `AdjacencyList::with_capacity(max_degree_with_slack())` 建一张空表，再 `accessor.neighbors().get_neighbors(source, &mut adj_list)` 从 provider 读出 source 现有邻接表。容量按度数上限预分配，避免回填时反复扩容。

### 第二步：删除场景先过滤

若传了 `to_remove` 集合（就地删除路径会传），`adj_list.retain(|i| !set.contains(i))` 先移除待删 ID，同时记下 `did_remove` 标志。这一步发生在判重追加之前——先删后加，保证删除与新增不会在同一条边上打架。

### 第三步：判重追加，拿到新增数

`let num_new_edges = adj_list.extend_from_slice(targets)` 把新点 ID 逐个判重追加。如果 `num_new_edges == 0 && !did_remove`，说明这次什么都没改，直接 `return Ok(())`——重复回填在这里被彻底短路。这是"反向边反复回填不会撑爆表"的第一道也是最主要的一道闸。

### 第四步：按长度走快路径或重剪

若 `adj_list.len() <= max_degree_with_slack()`，走快路径：有删除就整体 `set_neighbors`，没有就用 `adj_list.last(num_new_edges)` 取新增段调 `append_vector` 只追加尾部。只有超过上限才调 `robust_prune_list` 重剪回目标度，并用 `set_neighbors` 写回剪枝结果。注意重剪分支的 `Options.force_saturate = false`——反向边场景候选有限，保留最好的即可。

### 第五步：ContainsSimd 的判重内核

`ContainsSimd` trait 在 `diskann-vector/src/contains/mod.rs` 定义，只有 `contains_simd(vector, target)` 一个方法，`u32` 与 `u64` 各有实现。`x86_64.rs` 用 SIMD 指令一次比较多个元素，`fallback.rs` 是标量循环。把判重放在元素类型而不是邻接表类型上，让同一套 `AdjacencyList<I>` 能服务于不同 ID 宽度（内存索引用 `u32`，大库用 `u64`），运行时分派交给 `diskann-wide` 那套机制。

### 第六步：受信构造与调试兜底

`from_iter_unique` 接受 `UniqueIter` 标记的直接收集——`HashSet` 迭代、有序 `Range`、`Once`、以及它们的 `Copied` 适配器都在实现列表里。`overwrite_trusted` 先 `clear` 再 `extend_from_slice`，最后 `debug_check_uniqueness`。`remap_trusted` 对每个元素应用函数后同样在 debug 下查重。这些路径的共同点是：调用方"知道"结果唯一，所以省掉运行时的 O(n²) 检查，只在开发构建里用 `debug_assert!` 验证假设。

### 第七步：批量反向边先聚合再写入

`multi_insert` 的 `aggregate_backedges` 用 `BackedgeBuffer` 把同一个 source 的多条入边先聚合去重，再一次交给 `add_edge_and_prune`。这一步让"同一个老点被一批新点同时选中"的情况只触发一次邻接表读写：四条以内零分配，超过才落到 `Many(AdjacencyList)`。聚合 + `extend_from_slice` 判重构成双保险——即使聚合漏了重复，追加时还会再查一次。

<figure class="wiki-viz" data-viz="diskann-adj-dedup-flow" data-kind="flow-chart" data-title="追加一条边时判重命中与新增的分叉"></figure>

## 一次操作里数据怎么变

设老点 A 的邻接表当前是 `[12, 18, 24, 31]`（4 条），`max_degree = 6`（示意值）。现在要把新点 X 的 ID=42 作为反向边回填给 A。

| 步 | 动作 | A 的邻接表 | 返回值 | 说明 |
|---|---|---|---|---|
| 0 | `get_neighbors` | `[12,18,24,31]` | — | 从 provider 读出，容量预分配 6 |
| 1 | `extend_from_slice(&[42])` | `[12,18,24,31,42]` | 1 | `contains(42)` 为假，追加 |
| 2 | 长度判定 5 ≤ 6 | 不变 | — | 走快路径，`last(1)` 取 `[42]` |
| 3 | `append_vector(A, [42])` | `[12,18,24,31,42]` | — | 只写尾部，不整体重写 |
| 4 | 另一个插入再次回填 42 | `[12,18,24,31,42]` | 0 | `contains(42)` 为真，不追加 |
| 5 | `num_new_edges==0 && !did_remove` | 不变 | — | 直接 return，不写 provider、不剪枝 |
| 6 | 若 A 已满（6 条）再回填 55 | 追加后 7 > 6 | 1 | 触发 `robust_prune_list` 重剪 |

关键在第 4、5 步：重复回填被 `extend_from_slice` 挡在写入之前，所以哪怕同一条边被十条路径反复回填，邻接表的长度和 provider 的写入次数都只增加一次。第 6 步则展示了"去重不等于免剪枝"——真正新增的边若把表撑过上限，仍然要走重剪。

把这张表和 f01 的插入轨迹对起来看，会更清楚"长度在什么时候越过目标度"。f01 里剪枝把新点出边压到 `pruned_degree=64` 写入，这是新点那一侧的长度；而老点 A 的邻接表允许在 `[pruned_degree, max_degree]` 区间里浮动（默认 `[64, 83]`），回填 42 只是把它从 64 涨到 65，远没到上限。只有那些反复被选作邻居的热点老点，才会在一批插入里连续收到反向边、逐步逼近 83。也就是说"中间态短暂超过目标度数"是预料之中的常态：设计者用这段 slack 换取少剪枝，去重约束则保证这个中间态里没有重复边在凑数——超出的每一条都是真实的新方向。真正到了上限要重剪时，`robust_prune_list` 面对的也是一张干净的无重复邻接表，遮挡判定不会因为重复边而失衡。

再看批量路径上的差异。单插入里 `targets` 只有一个元素，`extend_from_slice` 扫一遍现有边就完事；批插入里同一个 source 会收到多条入边，`multi_insert` 先用 `BackedgeBuffer` 把它们聚合成一个切片——四以内走内联档、超过才落 `Many(AdjacencyList)`——再一次交给 `add_edge_and_prune`。聚合阶段已经去掉了重复，追加阶段还会经 `extend_from_slice` 再查一次。两道去重叠加的效果是：即便一批里有十个点同时选中 A 作为邻居，A 的邻接表也只按"真正不同的新点"数量增长，不会因为批内重复而虚胖。这也是为什么 `num_new_edges` 这个返回值很重要——它是聚合与追加两层去重之后剩下的净增量，调用方只需对这部分做 `append_vector`，写放大被压到最小。

## 关键取舍

### 线性判重 vs 哈希集合

`ContainsSimd` 是线性扫描（虽有 SIMD 加速），每次 `push` 的代价与表长成正比。选择它而不是 `HashSet`，是因为邻接表通常只有几十到一百多条边，哈希表的分配与哈希计算反而更贵；而且 `I` 只需 `ContainsSimd`，不需要 `Eq + Hash`，约束更少。代价是长表上的批量插入会变慢——这正是 `max_degree` 不宜无限调大的另一个理由。

### 受信快车道 vs 安全性

`from_iter_unique` / `overwrite_trusted` 省掉运行时判重，换来批量构造的速度；代价是正确性依赖调用方判断。源码用 `UniqueIter` 标记 trait 与 debug 断言收窄风险，但明确声明 unsafe 代码不能依赖——这是 Rust 里"soft invariant"的典型形态：方便、快，但不是类型级保证。

### 分档免分配 vs 代码复杂度

`BackedgeBuffer` 为 0–4 条边写了六档枚举，代码明显比一个 `Vec` 复杂；换来的是绝大多数反向边聚合零堆分配。源码注释用"长度分布严重偏向 1 或 2"解释这个取舍——这是典型的"按实测分布特化常见情形"。代价是每种档位都要写一遍匹配分支（`push` 里 `mem::replace` 后逐档重建），维护成本高于单一 `Vec`。只有当反向边长度的分布真的高度倾斜时，这笔复杂度才划算；这也是为什么这个特化只出现在反向边这一条路径上，而不是推广到所有邻接表。

### 判重开销 vs 度数上限

线性判重让 `max_degree` 不宜无限调大：表越长，每次 `push` 的扫描越贵，而批量插入会对同一批 source 反复追加。这与 f03 里"`max_degree` 是性能旋钮"的结论遥相呼应——它不只影响内存与扇出，还直接抬高邻接表写入的判重成本。把度数压在合理区间（默认 slack 1.3），既是内存取舍，也是写入性能取舍。

## 边界与常见误解

- 以为邻接表在类型层保证唯一，其实注释明说 unsafe 代码不能依赖；`UniqueIter` 不是 `unsafe trait`，唯一性是 API 纪律而非类型证明。
- 以为邻接表自带 `len` / `capacity` 字段，其实它只有一个 `edges: Vec<I>` 字段，`#[repr(transparent)]`，长度与容量都是底层 Vec 的元数据。
- 以为重复回填会触发重剪，其实 `extend_from_slice` 返回 0 且无删除时 `add_edge_and_prune` 直接返回，连 provider 都不写。
- 以为 `push` 会保持边按距离排序，其实它保持插入顺序，排序要显式调 `sort`（`sort_unstable`）。
- 以为 `ResizeGuard` 丢弃后数据保留，其实 `Drop` 会 `clear()` 整张表——必须调 `finish(at_most)` 才算收口。
- 以为 `BackedgeBuffer` 总是用 `Vec` 存，其实 0–4 条走 `Inner::None/One/Two/Three/Four` 内联档，只有超过四条才落到 `Many(AdjacencyList)`。
- 以为 `ContainsSimd` 是邻接表自己的方法，其实它是 `diskann-vector` crate 的元素类型 trait，x86_64 与 fallback 两套实现。
- 以为 `all_unique` 用了哈希或排序来查重，其实它新建一张空表把自身元素 `extend_from_slice` 进去、比较新增数——复用 `push` 的判重语义，代价是 O(len²)。
- 以为 `num_new_edges` 只是"追加成功与否"的布尔值，其实它是本次真正新增的条数——调用方用它取 `last(num_new_edges)` 精确追加尾部，而不是整体重写邻接表。
- 以为 `to_remove` 过滤发生在判重追加之后，其实 `add_edge_and_prune` 先 `retain` 掉待删 ID、记下 `did_remove`，再 `extend_from_slice` 追加，避免删除与新增在同一条边上冲突。
- 以为邻接表的顺序反映边的距离，其实 `push` 保持插入顺序，最近边未必排在数组前面；要看距离得在剪枝时现算，写出磁盘前若要确定性才显式 `sort`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann/src/graph/adjacencylist.rs` | `AdjacencyList` | 一层 Vec 包装的去重邻接表 |
| `diskann/src/graph/adjacencylist.rs` | `push` / `extend_from_slice` | 判重追加与新增计数 |
| `diskann/src/graph/adjacencylist.rs` | `ResizeGuard` / `finish` | 扩容写入与收口校验 |
| `diskann/src/graph/adjacencylist.rs` | `from_iter_unique` / `UniqueIter` | 受信构造快车道 |
| `diskann-vector/src/contains/mod.rs` | `ContainsSimd` | 判重下放到元素类型 |
| `diskann/src/graph/index.rs` | `add_edge_and_prune` | 用新增数决定跳过、追加还是重剪 |
| `diskann/src/graph/internal/backedge.rs` | `BackedgeBuffer` | 反向边聚合的小集合免分配 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：本文所有符号的出处，注意本地是 Rust workspace v0.63.0，目录结构为各 crate，而非旧 C++ 的 `src/` + `include/`。
- [DiskANN 项目 Wiki：论文与机制总览](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)：Vamana 图构建与反向边回填的上游论文背景。

## 与主核 / AI 的关系

这一页讲的是"用一层薄包装把不变量变成 API"的通用手法，对工程与 AI 系统都有迁移价值。其一，**写入口收窄比文档约束更有效**：把 `Vec` 包成 `AdjacencyList`，让所有追加都走 `push`，重复的边就进不来——agent 在设计可变状态时，优先把"保证"做进写入 API，而不是写在注释里。其二，**让操作返回"改动量"**：`extend_from_slice` 返回真实新增数，调用方据此短路后续工作，这是一种比布尔值更丰富的接口——生成更新逻辑时，让写操作报告"改了什么"能省掉大量无谓的下游计算。其三，**软约束要标注边界**：源码明说 unsafe 代码不能依赖唯一性，这种"哪里可信、哪里不可信"的坦白，是避免不变量被误用的关键；把约束的适用范围写在类型旁边，比写在远处文档里可靠得多。
