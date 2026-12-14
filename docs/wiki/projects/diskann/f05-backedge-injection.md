---
project: diskann
feature: backedge-injection
title: 反向边注入与 BackedgeBuffer 小集合去重：插入新点后邻居如何零分配地回填
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/internal/backedge.rs
    symbols: [BackedgeBuffer, Inner, None, One, Two, Three, Four, Many, new, push, push_slow]
  - path: diskann/src/graph/index.rs
    symbols: [insert, add_edge_and_prune, aggregate_backedges, PendingEdge, max_back_edges, multi_insert, set_neighbors_bulk]
  - path: diskann/src/graph/config/mod.rs
    symbols: [Config, max_backedges, BackedgeSpec, pruned_degree, max_degree]
  - path: diskann/src/graph/adjacencylist.rs
    symbols: [AdjacencyList, extend_from_slice, with_capacity, last, resize]
  - path: diskann/src/graph/internal/prune.rs
    symbols: [Options, force_saturate, Scratch]
---

# 反向边注入与 BackedgeBuffer 小集合去重：插入新点后邻居如何零分配地回填

## 先讲个场景

Vamana 是 undirected 图：一条边不该只从新点指向它选中的邻居，邻居也必须把新点加进自己的邻接表。上一页（f04）讲的是邻接表怎么靠 `AdjacencyList` 的判重追加挡住重复边，这一页讲的是"谁把这些反向边收集起来、以什么粒度写回"。问题在批量插入时变得尖锐：一批几百个新点，每个都挑出几十个老邻居，于是同一个老点会在很短时间内收到几十条来自不同新点的反向边。如果每收到一条就立刻读写一次那个老点的邻接表，光是 `get_neighbors` / `set_neighbors` 的往返就能把插入时间拖垮；更糟的是每次都要重新判重、重新判断要不要剪枝。

DiskANN3 的做法分两层。第一层是"攒"：批量路径用 `aggregate_backedges` 把同一个目标点的所有反向边 source 先聚合成一张表，再一次交给 `add_edge_and_prune` 写回——这样几十条边只触发一次邻接表读写。第二层是"免分配"：聚合用的容器是 `BackedgeBuffer<I>`，它按长度分档，零到四条 reverse edge 完全放在枚举的内联槽里、不碰堆分配器，只有超过四条才落到背面的 `AdjacencyList<I>`。源码注释点明了这个特化的依据：反向边的长度分布"严重偏向 1 或 2"——一个老点在单次插入里通常只收到一两条反向边，分档存储正好命中这个长尾的大部分。

这一页要把两件事讲透：反向边究竟在哪几条路径上被注入（单插入的 `insert` 与批量的 `multi_insert` 走的是不同写法），以及 `BackedgeBuffer` 这个六档枚举为什么值得为它写这么多分支。前者决定"写几次"，后者决定"每次写花多少分配代价"。两者叠在一起，才是 DiskANN3 实时更新能扛住持续写入的真正原因。

## 一句话职责

`BackedgeBuffer<I>` 是一个按长度分档、去重、最多四条免堆分配的小集合，供 `aggregate_backedges` 把同一目标点的反向边 source 攒成一批，再由 `add_edge_and_prune` 判重后一次性回填，超过度数上限才触发重剪。

## 机制是什么

### 反向边为什么必须注入

Vamana 建图的核心循环是"搜索—剪枝—补边"三步（见 f01）。新点 X 沿图搜到 `l_build` 个候选，剪到 `pruned_degree` 条出边后写入 provider。但此时图是单向的：X 指向它的邻居，邻居却不知道 X 存在。搜索时从老点出发就永远走不到 X，新点等于半个隐身。所以剪枝之后必须把"X 是邻居"这条信息回填给每个被选中的老点，形成反向边（back edge）。这一步在单插入里紧跟出边写入之后：源码里 `set_neighbors(internal_id, &new_neighbors)` 写完出边，接着 `for source in new_neighbors.iter().take(num_back_edges)` 逐个调 `add_edge_and_prune`，把 `internal_id` 作为反向边塞进 `source` 的邻接表。

### 两条注入路径

**单插入路径**逐条回填：`insert` 遍历新点的邻居，每条边调一次 `add_edge_and_prune`。因为每次只传一个 target（`std::slice::from_ref(&internal_id)`），这里用不上聚合，反向边缓冲区分档也派不上用场——它主要服务批量路径。

**批量路径**先聚合后提交：`multi_insert` 完成候选生成后，所有 `PendingEdge` 先经 `aggregate_backedges` 得到一张 `HashMap<I, BackedgeBuffer<I>>`，键是被回填的目标点、值是所有要指向它的 source 集合。随后图更新分两小步：先 `set_neighbors_bulk` 一次性提交所有新点的出边，再启动 `num_tasks` 个任务并行处理反向边。每个任务按分区拿到一段 `backedges`，对 source 排序后调 `add_edge_and_prune`。排序那一步不是可选的：`HashMap` 的迭代顺序不确定，不排序会导致同一批数据在两次构建里产生不同的邻接表，破坏可复现性。

### BackedgeBuffer 解决什么

它解决两个具体问题。

**其一，把"多次写同一目标"折叠成"一次写"。** 没有聚合时，一个热老点收到十条反向边就要被读写十次；有了 `BackedgeBuffer`，十条 source 先进同一张表，最后作为一个切片一次性交给 `add_edge_and_prune`，读出邻接表一次、判重一次、写回一次。

**其二，让聚合本身不分配。** 大多数目标点只收到一两条反向边。若用一个 `Vec` 来聚合，每个目标点至少一次堆分配，几万个目标点就是几万次分配。`BackedgeBuffer` 的六档枚举把零到四条边直接内联在栈上，`test_sized` 测试断言 `size_of::<BackedgeBuffer<u32>>() == size_of::<Vec<u32>>()`——整个枚举和一个 Vec 一样大，却把常见情形的分配完全消掉。

### 它不解决什么

- **不做跨目标去重**：`aggregate_backedges` 的键是 target，值才是 source 集合；去重发生在值这一层（同一个 source 重复出现只存一次），不同 target 之间各算各的。
- **不保证邻接表唯一**：`BackedgeBuffer` 只保证自己内部 unique，写回时的判重由 `AdjacencyList::extend_from_slice` 再做一遍，这是两道独立的保险。
- **不负责剪枝**：它只是"攒边"的容器，真正决定保留哪些边的是 `add_edge_and_prune` 里的 `robust_prune_list`。
- **不参与单插入**：`insert` 逐条回填，用不上聚合；分档免分配只在批量路径发挥价值。

### 上下游是谁

- **上游**：`multi_insert` 的候选生成阶段产出 `Vec<PendingEdge<I>>`，每条 `PendingEdge` 记录一个 source 和它选中的边集合；`aggregate_backedges` 按 target 折叠这些边。
- **本层**：`BackedgeBuffer` 用 `Inner` 六档存 source 集合，超过四条时借 `AdjacencyList<I>` 承载。
- **下游**：`add_edge_and_prune` 经 `extend_from_slice` 判重追加、`last(num_new_edges)` 取新增尾部，必要时 `robust_prune_list` 重剪。
- **配置**：`Config::max_backedges` 限制单次插入最多回填几条反向边，默认等于 `pruned_degree`，且构造期校验不得超过它。

<figure class="wiki-viz" data-viz="diskann-backed-injection-array" data-kind="array-segments" data-title="反向边缓冲区分档存放的六种内联形态"></figure>

## 数据结构长什么样

### Inner 六档枚举

`BackedgeBuffer<I>` 只有一个字段 `inner: Inner<I>`。`Inner` 是私有枚举，六个变体：`None`（空）、`One(I)`、`Two([I; 2])`、`Three([I; 3])`、`Four([I; 4])`、`Many(AdjacencyList<I>)`。前五个变体把值直接内联在枚举里，不分配堆内存；第六个变体才持有 `AdjacencyList<I>`（它本质是一层 `Vec<I>` 包装）。源码注释说得很直接：反向边长度分布严重偏向 1 或 2，所以针对这个常见情形优化到"最多四个唯一值不分配"。

这个设计的精妙在于 `#[derive(Debug, Clone)]` 之外几乎没有任何额外状态——没有长度字段、没有容量字段，档位本身就是长度信息。`len()` 用 `match` 把各档映射成 0..4 或 `adj.len()`；`is_empty()` 是 `len() == 0`；`as_slice()` 通过 `Deref` 把六档都看作 `&[I]`。这些工具方法都标了 `#[cfg(test)]`，说明它们只在测试里用，生产路径靠 `Deref` 与 `push` 的返回值工作。

### push 怎么逐档推进

`push(value)` 先判重（与已有值都不等才插），返回是否真的插入。它的写法很讲究：用 `std::mem::replace(&mut self.inner, Inner::None)` 先把 `inner` 取出来、 temporarily 置空，再 `match` 旧值逐档重建。注释解释为什么不用可变引用直接改："以替换再覆盖的方式组织，生成的代码比通过可变引用操作好得多。" 这是 Rust 里一个经典的 codegen 技巧——按值 match 让编译器更容易把各档展开成分支，而不是在借用上做别名分析。

各档的推进是：空→`One(v)`；`One(v)` 若不同→`Two([v, value])`，相同→原样返回 false；`Two`→`Three`，`Three`→`Four`；到了 `Four`，若新值不同，才真正分配：`AdjacencyList::with_capacity(5)`、`resize(5)` 拿守卫、用 `unsafe get_unchecked_mut` 把四个旧值加新值写进五个槽、`guard.finish(5)` 收口，然后转成 `Many`。也就是说第五个元素是第一次堆分配的时刻。重复值在任意档都只返回 false、不改变档位。

### push_slow 与 codegen 隔离

`Many` 档的追加走 `push_slow(&mut AdjacencyList, value)`，它标了 `#[inline(never)]`，注释说是为了"防止 codegen 泄漏进 `push`"。意思是：把较慢的、带 SIMD 判重的 `list.push` 挪到一个不内联的函数里，让热乎的 `push` 主体保持精简——多数调用停在 `One/Two/Three/Four` 档，编译器生成的机器码不被 `Many` 分支的复杂代码撑大。这是把"常见情形快、罕见情形正确"贯彻到指令缓存层面的做法。

### Deref 让六档看起来像一个切片

`impl Deref for BackedgeBuffer<I>` 把 `Target` 设为 `[I]`，`deref` 里六档分别映射：`None`→`&[]`、`One`→`std::slice::from_ref(v)`、`Two/Three/Four`→数组切片、`Many`→`AdjacencyList` 的切片。这样上层完全不需要知道当前是第几档——`aggregate_backedges` 拿它当普通切片迭代，`add_edge_and_prune` 收 `&[I]` 也无需拆档。数据结构的复杂度被 `Deref` 藏在内部，对外只暴露"一串去重的 ID"。

### 它和 AdjacencyList 的分工

`BackedgeBuffer` 与 `AdjacencyList`（f04）是两层不同的容器。前者只活在图更新的短暂窗口里，是聚合期的临时小集合；后者是持久的邻接表，读写由 provider 负责。`BackedgeBuffer` 在第五个元素时才借 `AdjacencyList` 承载，并因此继承它的判重追加能力。两者都用"包装 + 约定"的思路，但 `AdjacencyList` 的唯一性是软约束（unsafe 代码不能依赖），`BackedgeBuffer` 的 unique 则是 `push` 逐档检查实打实维护的——两条路径在写回时还会再判重一次，形成双保险。

<figure class="wiki-viz" data-viz="diskann-backed-injection-collection" data-kind="collection-state" data-title="一个热老点邻接表在反向边回填前后的集合快照"></figure>

## 怎么实现的

### 第一步：单插入里先写出边，再逐条回填反向边

`insert` 的主流程是：先 `set_element` 拿到 internal id，构造搜索与剪枝 accessor，`for attempt in 0..num_insert_attempts` 跑搜索—剪枝循环（重试机制见 f06），然后把 `new_neighbors` 通过 `set_neighbors` 写成新点的出边。紧接着进入反向边阶段：`let num_back_edges = self.config.max_backedges().get()` 取出允许回填的最大条数，然后 `for source in new_neighbors.iter().take(num_back_edges)` 对每个被选中的邻居调 `add_edge_and_prune`，把新点的 internal id 作为反向边写进 `source` 的邻接表。注意 `take(num_back_edges)`：如果新点出边有 64 条而 `max_backedges` 配成 32，只有前 32 个邻居会收到反向边，其余邻居与新点之间保持单向。这是一个显式的写入预算控制——反向边越多，图越对称、召回越好，但每个老点被改写的次数也越多。

### 第二步：配置如何约束反向边数量

`Config::max_backedges` 在 `try_from_builder` 里解析：`BackedgeSpec::Amount(amount)` 直接用给定值，`BackedgeSpec::Ratio(ratio)` 则按 `ratio * pruned_degree` 向上取整换算成条数，两者都要求非零；没配时默认等于 `pruned_degree`。构造期还有一条硬校验：`max_backedges > pruned_degree` 直接返回 `Backedges` 错误。这个约束很有意思——反向边条数不能超过剪枝后的目标度数，因为一条出边最多对应一条反向边，超过没有意义。想减少反向边写入量，只能在这个上限内调小，不能突破它。

### 第三步：add_edge_and_prune 读出目标邻接表

无论单插入还是批量，最终都落到 `add_edge_and_prune(accessor, targets, source, scratch, to_remove)`。第一步是 `AdjacencyList::with_capacity(self.max_degree_with_slack())` 建空表，再 `accessor.neighbors().get_neighbors(source, &mut adj_list)` 把目标点当前邻接表读出来。容量按度数上限（已含 slack）预分配，避免回填时反复扩容。`max_degree_with_slack()` 直接返回 `config.max_degree().get()`——slack 因子已经在 builder 换算进 `max_degree` 里，所以这个方法名字带 slack、实际只是读一个值。

### 第四步：删除集合先过滤，再判重追加

如果传了 `to_remove`（就地删除路径会传），先 `adj_list.retain` 把待删 ID 过滤掉，同时用 `did_remove |= contains` 记录是否真的删了东西。然后 `let num_new_edges = adj_list.extend_from_slice(targets)` 逐项判重追加，返回真正新增的条数。这一步是反向边不重复的核心：即使 `BackedgeBuffer` 聚合时已经去重，这里还会再经 `ContainsSimd` 线性扫描一遍。两道去重叠加，保证跳过的边是真的已经在表里，而不是"聚合以为它不在"。

### 第五步：无新增且无删除直接短路

`if num_new_edges == 0 && !did_remove` 时函数立刻 `return Ok(())`，连 provider 都不写。这是最重要的一条快路径：重复回填在写入之前就被挡掉。设想一批插入里同一个老点被十个新点选中，`aggregate_backedges` 已经把十个 source 合成一张表；若这十条里有部分此前已存在，`extend_from_slice` 只返回真正新增的那几条；若全部都已存在，这里直接短路，省掉一次 `set_neighbors` 和一次可能的重剪。注释里 `tracked_trace!` 也明确写着"all edges already exist"。

### 第六步：长度未超上限走追加快路径

若 `adj_list.len() <= max_degree_with_slack()`，不需要剪枝。这里又分两种写回：如果发生过删除（`did_remove`），必须用 `set_neighbors` 整体写回，因为 `retain` 删掉了中间元素，光追加尾部无法表达删除；否则用 `adj_list.last(num_new_edges)` 精确取出本次新增的尾部切片，调 `append_vector(source, edges)` 只追加这一段。这个区分很关键——批量回填里绝大多数情况没有删除，走的是 `append_vector` 的增量写，避免整表重写带来的写放大。f04 里讲过 `num_new_edges` 这个返回值的重要性，这里正是它的主场。

### 第七步：超过上限才触发重剪

若追加后长度越过 `max_degree_with_slack()`，才进入重剪分支：`prune::Options { force_saturate: false }`，然后 `robust_prune_list(accessor, source, &adj_list, scratch, options)` 把邻接表剪回目标度，再用 `set_neighbors` 写回剪枝结果。为什么不饱和？源码注释解释：反向边插入时"处理的是数量有限的候选，目标是保留其中最好的"，没必要为了凑满度数去做贪心补齐（饱和逻辑见 f02）。另外这个分支用了 `.allow_transient(...)`，注释说硬删除 provider 里向量可能已经不可用，这种瞬时错误被容忍而不是冒泡。也就是说，反向边路径对"边被剪掉"这件事是宽容的——图不需要每条边都完美对称。

### 第八步：批量路径先 set_neighbors_bulk 再并行提交反向边

`multi_insert` 的图更新阶段在 `aggregate_backedges` 之后：先用一个 accessor 调 `set_neighbors_bulk`，把所有 `PendingEdge` 的出边一次性提交；然后启动 `num_tasks`（=`max_minibatch_par`）个 tokio 任务，每个任务用 `strategy.seeded_prune_accessor(...)` 建自己的剪枝 accessor，按 `partition(backedges.len(), num_tasks, i)` 拿到自己那段分区。每个任务对每个 `(source, adj_list)` 先把 `adj_list` 拷进 `sorted_buf`、`sort_unstable()` 排序，再调 `add_edge_and_prune`。排序是确定性的关键：`aggregate_backedges` 返回 `HashMap`，遍历顺序随机的，不排序会让邻接表顺序随每次运行抖动。

### 第九步：aggregate_backedges 的折叠逻辑

`aggregate_backedges(lists: &[PendingEdge<I>]) -> HashMap<I, BackedgeBuffer<I>>` 本身很短：遍历每个 `PendingEdge { source, edges }`，对 `edges.iter()` 里的每个 `target`，用 `map.entry(*target)` 取出该目标对应的 buffer，`.and_modify(|buf| buf.push(*source))` 追加 source，`.or_insert_with(|| BackedgeBuffer::new(*source))` 首次插入时新建一个只含一个值的 buffer。注意方向：键是 target（被回填者），值是 source（指向它的新点）。经过这一步，原本"每条边一条记录"的列表被折叠成"每个目标一条记录、值里挂着所有来源"的映射，写回次数从边数降到目标点数。这里正是 `BackedgeBuffer` 的主场——绝大多数目标只对应一两个 source，全部内联，零分配。

### 第十步：分档如何省掉分配

把前面几步串起来看分配行为：假设批里有 8 个新点都选中了老点 A，A 对应的 buffer 依次收到 8 个 source。前 4 个走 `None→One→Two→Three→Four`，全部栈上内联，零分配；第 5 个触发 `Four→Many`，此时才 `AdjacencyList::with_capacity(5)` 分配一次；第 6 到第 8 个在 `Many` 档追加，走 `push_slow`，因容量足够不再分配。整个过程 A 的聚合只发生一次堆分配。而对那些只收到一两条反向边的老点，从头到尾一次分配都没有。源码注释"长度分布严重偏向 1 或 2"正是这个收益的前提——如果大多数目标都要收到五条以上反向边，分档的复杂度就白付了。

### 第十一步：图更新后 guard.complete 收口

所有反向边任务 join 完之后（错误只记日志、不打断流程），`multi_insert` 对 `guards` 逐个 `guard.complete().await`——这些 guard 是 `set_elements` 阶段拿到的插入凭据，complete 表示这批向量已完全接入图（出边写完、反向边提交完），对 epoch 回收等机制而言此刻才可见。单插入路径同样在回填循环末尾 `guard.complete().await`。这一步把"反向边注入"纳入了插入的生命周期：反向边没写完，插入就不算完成。

### 第十二步：与搜索路径的呼应

反向边注入的最终目的是让图保持可达。f01 讲过搜索是从起点沿邻接表游走的；如果只写出边不补反向边，从老点出发的搜索会漏掉所有新点，召回率随插入持续下降。`max_backedges` 就是把"图对称性"与"写入成本"之间的旋钮交到调用方手里：默认等于 `pruned_degree`（全对称），调小则省写入但牺牲一部分可达性。批量路径通过聚合把写入成本再压一截，才让"每次插入都全对称回填"在实践中可接受。这就是这个机制在整个建图流程中的位置——它是让持续写入不破坏图连通性的那道补丁。

<figure class="wiki-viz" data-viz="diskann-backed-injection-flow" data-kind="flow-chart" data-title="反向边注入时判重、追加与重剪的分叉"></figure>

## 一次操作里数据怎么变

### 单插入的三步与短路

设新点 X 的 id=42，剪枝后出边为 `[7, 19, 23]`（3 条），`max_backedges=2`，`max_degree_with_slack=6`。走单插入路径，看三个老点各自发生什么。反向边注入不是「对每条出边立刻写一次目标邻接表」那么简单——源码在 `add_edge_and_prune` 里先 `take(max_backedges)` 只取前几条出边（23 因为超出预算被裁掉，这次插入根本不会回填到它），然后对每个目标读邻接表、追加新边、判重，最后按长度走快路径或重剪。读表的目的是拿到当前邻居集合，`extend_from_slice` 把新 source 接在尾部，判重统计真正新增了几条边；`num_new_edges == 0 && !did_remove` 时整个写回被短路——这是重复回填的代价为零的关键。

| 步 | 动作 | 目标邻接表 | 判定 | 说明 |
|---|---|---|---|---|
| 0 | X 写出边 `[7,19,23]` | — | — | `set_neighbors(42, ...)` |
| 1 | 取 `take(2)` | — | — | 只回填 7、19，23 被预算裁掉 |
| 2 | 回填 7：读出 `[3,11]` | `[3,11]` | — | `get_neighbors(7)` |
| 3 | `extend_from_slice(&[42])` | `[3,11,42]` | 新增 1 | 判重通过 |
| 4 | 长度 3 ≤ 6 | 不变 | 快路径 | `append_vector(7, [42])` |
| 5 | 回填 19：读出 `[3,11,42]` | `[3,11,42]` | — | 19 已有 42（此前插入写过） |
| 6 | `extend_from_slice(&[42])` | `[3,11,42]` | 新增 0 | 判重命中 |
| 7 | `num_new_edges==0 && !did_remove` | 不变 | 短路 | 直接 return，不写 provider |
| 8 | 若 19 当时是 `[..6 条..]` 且新增 | 追加后 7 > 6 | 重剪 | `robust_prune_list` + `set_neighbors` |

第 5–7 步是关键：同一个 id 42 可能因为之前的插入已经在 19 的邻接表里，重复回填被短路。短路条件里还带 `!did_remove`——如果追加的同时触发了删除标记清理，即便没有新增边也要写回，否则删除状态丢了。

### 批量路径上的聚合与档位推进

批量路径上重复回填更密集——想象一批 500 个新点，其中 200 个都选中老点 A，`aggregate_backedges` 会为 A 建一个 buffer：前 4 个 source 内联，第 5 个开始分配；随后排序、一次性 `add_edge_and_prune`。A 的邻接表只读一次、只写一次，而逐条回填要读 200 次、写 200 次。这就是聚合省下的重复写。

再看 buffer 档位随步数的推进。设 A 依次收到 source = `[101, 102, 101, 103, 104, 105]`（101 出现两次）：`new(101)`→`One(101)`；`push(102)`→`Two([101,102])`；`push(101)`→重复，返回 false，仍是 `Two`；`push(103)`→`Three`；`push(104)`→`Four`；`push(105)`→第一次分配，`Many(AdjacencyList[101,102,103,104,105])`。六个 source 里五个唯一值，只有第五个唯一值时分配一次——重复值 101 连档位都没推进。这个轨迹解释了为什么 `push` 要在每一档都先判重：重复值不仅不能进集合，也不能触发档位升级和分配。

### 快路径与重剪的分界

最后看写回的两种出口。追加后邻接表长度若不超过 `max_degree_with_slack`，直接 `append_vector` 追加新增那一段，不必重算遮挡关系——因为 slack 本来就是留给这类小变动的余量。一旦超过 slack，`robust_prune_list` 会重新跑一遍遮挡剪枝，把邻居压回 `max_degree` 以内，再用 `set_neighbors` 整体替换。这一步会改变 A 的出边集合，后续插值的搜索路径因此受到影响：反向边注入不是只改一条边，而是通过目标点的重剪间接改写了它的整个邻域。

## 关键取舍

### 分档免分配 vs 代码复杂度

`BackedgeBuffer` 为 0–4 条写了六档枚举，`push` 里逐档匹配、`mem::replace` 后重建，代码明显比一个 `Vec` 复杂。换来的是绝大多数反向边聚合零堆分配。源码注释用"长度分布严重偏向 1 或 2"解释这个取舍——典型的按实测分布特化常见情形。代价是每档都要写一遍判重分支，`Four→Many` 还要手写 unsafe 写入与 `finish` 收口。只有当反向边长度真的高度倾斜时，这笔复杂度才划算；这也是它被限制在反向边这一条路径、没有推广到所有邻接表的原因。

### 聚合后一次写 vs 边插边写

`aggregate_backedges` 把写回次数从"边数"降到"目标点数"，代价是多了一张 `HashMap` 和一次排序。对小批量（几条向量）来说这点开销未必划算，但批量插入本来就是为了摊薄每条的固定成本。排序那一步更是纯为了确定性——`HashMap` 顺序随机，不排序会让两次相同输入产生不同的邻接表，破坏可复现构建。这是"用一点 CPU 换确定性"的取舍。

### force_saturate=false vs 图密度

反向边重剪时关掉饱和，保留最好的候选而不是凑满度数。这让反向边路径更快，也符合"候选有限"的现实；代价是老点的邻接表可能达不到目标度，图比理论上的全对称略稀。设计者显然认为这点稀疏不影响召回——反向边的目的是补可达性，不是把每个点都填到满度。

### max_backedges 默认值 vs 写入放大

默认 `max_backedges = pruned_degree` 意味着完全对称回填，写入量最大；调小则省 IO、省邻接表改写，但部分新点对某些老点不可达。构造期硬校验它不超过 `pruned_degree`，把上限焊死在"一条出边最多一条反向边"这个事实上。这个旋钮把"图质量 vs 写入成本"的选择权交给调用方，而不是在库里写死。

## 边界与常见误解

- 以为反向边在任何情况下都全量回填，其实 `max_backedges` 会截断：只有新点出边的前 `max_backedges` 个邻居收到反向边，其余保持单向。
- 以为 `BackedgeBuffer` 总是用 `Vec` 存，其实 0–4 条走 `Inner::None/One/Two/Three/Four` 内联档，只有第五条唯一值才分配到 `Many(AdjacencyList)`。
- 以为 `push` 在 `Four` 档重复值也会升级到 `Many`，其实每档都先判重，重复只返回 false、不改变档位。
- 以为 `add_edge_and_prune` 每次都写回 provider，其实 `num_new_edges==0 && !did_remove` 时直接短路，连 `get_neighbors` 之后的写都不做。
- 以为反向边回填一律 `set_neighbors` 整表重写，其实无删除且未超限时走 `append_vector` 只追加 `last(num_new_edges)` 这段尾部。
- 以为反向边超度数会饱和补边，其实 `force_saturate: false`，只保留最好的候选，不贪心凑满目标度。
- 以为 `aggregate_backedges` 的键是新点，其实键是 target（被回填的老点），值才是 source（指向它的新点集合）。
- 以为批量里反向边任务失败会中断整个插入，其实错误只记 `tracked_error!` 日志、不冒泡；`guard.complete()` 照常收口。
- 以为 `max_backedges` 可以随意调大，其实构造期校验它不得超过 `pruned_degree`，否则直接返回 `Backedges` 配置错误。
- 以为 `push_slow` 只是普通的辅助函数，其实它标了 `#[inline(never)]`，专门把 `Many` 档的复杂 codegen 隔离出热路径 `push`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann/src/graph/internal/backedge.rs` | `BackedgeBuffer` / `Inner` | 六档免分配去重小集合 |
| `diskann/src/graph/internal/backedge.rs` | `push` / `push_slow` | 逐档推进与 codegen 隔离 |
| `diskann/src/graph/index.rs` | `insert` / `add_edge_and_prune` | 单插入回填与写回判定 |
| `diskann/src/graph/index.rs` | `aggregate_backedges` / `PendingEdge` | 批量按目标点折叠反向边 |
| `diskann/src/graph/index.rs` | `multi_insert` / `set_neighbors_bulk` | 批量并行提交反向边 |
| `diskann/src/graph/config/mod.rs` | `max_backedges` / `BackedgeSpec` | 反向边预算与构造期校验 |
| `diskann/src/graph/adjacencylist.rs` | `extend_from_slice` / `last` | 判重追加与新增尾部提取 |
| `diskann/src/graph/internal/prune.rs` | `Options` / `force_saturate` | 反向边重剪不饱和 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：本文所有符号的出处，本地为 Rust workspace v0.63.0，反向边聚合在 `diskann/src/graph/internal/backedge.rs`。
- [DiskANN 项目 Wiki：论文与机制总览](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)：Vamana 图构建与反向边回填的上游论文背景。
- [Fresh-DiskANN 论文](https://arxiv.org/abs/2105.09613)：实时更新场景下图索引的增量维护与一致性讨论。

## 与主核 / AI 的关系

这一页讲的是一个很有迁移价值的工程手法：**按实测分布特化常见情形，并把复杂度锁在一条路径上**。`BackedgeBuffer` 知道反向边长度集中在 1–2，于是用六档枚举把绝大多数情形的堆分配消掉；它没有把这个特化推广到所有容器，因为一旦分布不再倾斜，复杂度就变成净负担。对 AI 系统而言，这提示了一类优化思路：先测量分布的形状，再决定要不要为热点形态写专用结构，而不是一开始就做通用优化。

第二点是**写回前先折叠**。批量插入不是边插边写，而是先按目标点把反向边攒起来、判重、排序，再一次写回。这种"聚合—去重—批量提交"的模式在 agent 的记忆更新、向量库的实时索引里反复出现：把 N 次随机写折叠成 M 次（M ≪ N），往往比优化单次写本身收益更大。而排序换确定性这一点尤其值得强调——任何依赖哈希容器遍历顺序的输出，都要在进入持久化之前定序，否则可复现性会在最意想不到的地方崩掉。

第三点是**在同一个写入口叠两道保险**。聚合时 `BackedgeBuffer` 去了一次重，写回时 `AdjacencyList::extend_from_slice` 又去一次。看似冗余，实则让两层各自可以独立演进：聚合层专注"少分配、少写回"，邻接表层专注"任何路径写进来的边都不重复"。这种"每层都守一道底线"的设计，比"相信上游一定正确"要稳健得多——尤其在并发、删除、重试多条路径都会写同一张表的系统里。
