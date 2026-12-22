---
project: usearch
feature: prefetch-cache-hints
title: 预取与缓存提示：object_prefetcher 的逐行提示
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/types.hpp
    symbols: [dummy_cache_hints_t, cache_line_tags, object_prefetcher, prefetches_k, prefetch, promote, demote, hint_]
  - path: include/usearch/utilities/ram_device.hpp
    symbols: [cache_line_tags, prefetches_k, prefetch_k, demote_k, promote_k]
  - path: include/usearch/dense/ram_index.hpp
    symbols: [prefetcher_t, prefetch_neighbors_, prefetch_vector_, vectors_quad_of, search_around, back_link_neighbors]
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [invoke_scores_, next_candidates, prefetcher]
  - path: src/lib.hpp
    symbols: [cache_hints_for_cpu_class, machine_cache_line_bytes]
  - path: include/usearch/utilities/nvme_walks.hpp
    symbols: [query_walker, route_completion_, prefetcher_]
---

# 预取与缓存提示：object_prefetcher 的逐行提示

## 先讲个场景

走图时每展开一个节点，CPU 至少要做两件读内存的事：读这行的邻居表，挑出下一跳；按选中的邻居读出向量行，算距离。邻居表是随机的，图上的下一跳不可预测，所以每次换到一条新行都很可能是一级缓存缺失：CPU 在此前把当前行的乘加算完以后，发出一条读指令，随后整个流水线停下来等它从内存上来。`object_prefetcher` 是源码里最小的策略对象，只有一个字段 `line_bytes` 和三个方法，它把“等会要读的那几行”提前向硬件递话：一次 `prefetch` 不读数据，只是在缓存层级上把地址举向本核的 L2；不等于把整段搬进寄存器，也不保证一定命中。本页看它在哪里发出、按什么粒度、以及哪些情况它什么都不做——这后一点是理解这份代码的关键，因为它的默认形态就是“什么都不做”。

<figure class="wiki-viz" data-viz="usearch-f42-prefetch-hierarchy" data-kind="cache-hierarchy" data-title="object_prefetcher 按行发提示：当前四路与下一行在哪一级缓存"></figure>

## 一句话职责

`object_prefetcher<cache_hints_type_>` 把 [address, address + bytes) 按 `line_bytes` 等分成一个个对齐到行的地址，对每个地址调一次缓存提示仿函数；`prefetches_k` 是编译期布尔，`dummy_cache_hints_t` 下设 false，整个调用被 `if constexpr` 编掉。它提供三份意图：`prefetch`（读意图，拉向本核 L2）、`promote`（写意图，拉向本核）、`demote`（推离本核，留在末级）。稠密索引的两个包装 `prefetch_neighbors_` 与 `prefetch_vector_` 分别把整条邻居行与向量行交给他。

## 机制是什么

### `object_prefetcher` 的全部状态

它只有一个字段 `std::size_t line_bytes = default_alignment_k`。三个公开方法都写成 `if constexpr (prefetches_k) hint_(...)`：一个编译期开关决定整条路径存不存在。`prefetches_k` 取自 `cache_line_tags<cache_hints_type_>::prefetches_k`，而 `cache_line_tags` 对 `dummy_cache_hints_t` 的特化直接给 `false`（[types.hpp L1553](<D:/opensource-repos/vector/usearch/include/usearch/utilities/types.hpp#L1553>)）。这就是 README 级的“默认静态特化不生成预取代码”的机制来源。

### `hint_` 的循环：地址步进，不改数据

私有 `hint_` 的循环是 `for (std::size_t offset = 0; offset < bytes; offset += line_bytes) cache_hints_type_ {}(static_cast<byte_t const*>(address) + offset, tag);`。它只把地址加行宽，并给同一个 `tag`。真正的指令由 `cache_hints_type_` 的仿函数发出，分派给谁在 [ram_device.hpp](<D:/opensource-repos/vector/usearch/include/usearch/utilities/ram_device.hpp#L46>) 的 ForkUnion 桥里：`fu::prefetch_line_t`、`fu::demote_line_t`、`fu::promote_line_t` 三个标签，外加 `prefetches_k = !std::is_same_v<cache_hints_type_, fu::standard_cache_hints_t>`——ForkUnion 的标准提示不编译任何指令。

### 谁把提示类型填进来

[src/lib.hpp 的 `cache_hints_for_cpu_class`](<D:/opensource-repos/vector/usearch/src/lib.hpp#L730>) 决定运行时选出来的是哪种：默认 `fu::standard_cache_hints_t`，x86 若干类（Haswell、Skylake、IceLake、Genoa、Sapphire、Granite、Sierra、Diamond）在 `FORKUNION_TARGET_X8664_CLDEMOTE` 打开时用 `fu::x86_cache_hints_t`，Arm 若干类（AWS G2、Apple M2/M4、AWS G5、Nvidia Vera）在 `FORKUNION_TARGET_ARM64_PRFM` 打开时用 `fu::arm64_prefetch_cache_hints_t`，单版本构建用 `fu::preferred_cache_hints_t`。这一层 DNM 对应 f35 的 CPU 类分派：某一类切换到更宽指令，同一处策略表就换一个预取类型。

同一头文件的 [`machine_cache_line_bytes`](<D:/opensource-repos/vector/usearch/src/lib.hpp#L799>) 把 `fu::cache_line_bytes()` 翻成机器行宽，无平台来源时退回 `default_alignment_k`；`ram_index` 的构造参数 `line_bytes` 默认 `default_alignment_k`，稠密特化在构造时显式传 `machine_cache_line_bytes()`（见 [dense_specializations.cuh](<D:/opensource-repos/vector/usearch/src/dense_specializations.cuh#L311>)）。所以“行宽”是每台机器探测一次，不是本页写死的常数。

### 两个包装：整对象交给提示

稠密索引里的两行包装最直接：

```cpp
inline void prefetch_neighbors_(location_t const& location) const noexcept {
    prefetcher_.prefetch(neighbors_[location], neighbors_.columns() * sizeof(node_id_t));
}
inline void prefetch_vector_(location_t const& location) const noexcept {
    prefetcher_.prefetch(vectors_[location], vectors_.columns() * sizeof(scalar_t));
    if (stores_norms()) prefetcher_.prefetch(&norms_[location], sizeof(vector_norms_t));
}
```

`neighbors_[location]` 指向该行的首字节，行宽 = 列数 × 一个节点键，交给 `hint_` 便按 `line_bytes` 均分。`prefetch_vector_` 则对向量行发，再补 `norms_` 的一个值——范数是一列而非一行，但同样跨缓存行。`stores_norms()` 决定要不要补这一下（点积且未补偿的 kit 不存范数，见 `ram_index::stores_norms`）。

## 数据结构长什么样

`object_prefetcher` 只有一个 `std::size_t` 字段，因此它不需要额外表示；真正决定行为的是类型参数 `cache_hints_type_` 与 `line_bytes` 这个运行值。没有显式的结构体，全部“结构”就是一字段、一常量、三个方法，把它们与缓存的对应关系列出来：

```text
object_prefetcher<cache_hints_type_>               // 一个字段，没有虚表
  line_bytes   = default_alignment_k | machine_cache_line_bytes()
  prefetches_k = cache_line_tags<cache_hints_type_>::prefetches_k
  prefetch(addr, bytes) → if prefetches_k: hint_(addr,bytes,tags_t::prefetch_k)
  promote (addr, bytes) → if prefetches_k: hint_(addr,bytes,tags_t::promote_k)
  demote  (addr, bytes) → if prefetches_k: hint_(addr,bytes,tags_t::demote_k)
```

三个方法走同一条 `hint_`：从 `offset = 0` 每次加 `line_bytes`，直到超过 `bytes`，对每个地址调一次 `cache_hints_type_{}` 并附上各自的 tag。tag 的类型在 [ram_device.hpp](<D:/opensource-repos/vector/usearch/include/usearch/utilities/ram_device.hpp#L39>) 的 ForkUnion 桥上定义，那里同时对 `prefetches_k` 给出判据：只要类型不是 `fu::standard_cache_hints_t` 就为真。于是三类类型形成三档：

```text
dummy_cache_hints_t              prefetches_k = false → 整段提示被 if constexpr 删掉
fu::standard_cache_hints_t       prefetches_k = false → ForkUnion 的空提示
fu::x86_cache_hints_t 等         prefetches_k = true  → 才真的生成提示指令
```

在 `ram_index` 这一侧，结构要加上“谁拿它、拿它做什么”：`prefetcher_t = object_prefetcher<cache_hints_type_>` 是成员 `prefetcher_` 的类型，构造时以 `line_bytes` 初始化；两个小函数把整行邻居表与整行向量表切成提示交给它；`search_around` 则判断“哪些节点值得提示”。单位是行：一条 `prefetch_neighbors_` 对应一块 `columns × sizeof(node_id_t)` 的连续字节，一条 `prefetch_vector_` 对应一块 `columns × sizeof(scalar_t)` 再可能加一个范数值。

结构体本身没有第二份表示，但读者可以把“一个提示对象的输入”和“它要对谁发”分开看：左边的输入是构造时定下的 `cache_hints_type_`（编译期，决定有没有指令）与 `line_bytes`（运行期，决定每条走多少字节）；右边要发的是两类对象，邻居表是每行 `connectivity + 1`（含哨兵槽）个节点键，向量表是每行补齐后的标量个数，范数列每节点一个值。两类对象都落在 chunked 矩阵里，行与行不相邻，所以一条提示只覆盖一块连续行内字节，而不会顺带把下一节点的行也“顺手”拉来——这正是逐行循环存在的原因。

还有一层是“谁在什么时候写它”。`prefetcher_` 是 `const` 被各处读取的成员，任何路径都不会改它的值；`object_prefetcher` 自身没有修改器，三个方法里只有向硬件发出提示这一个副作用，而这个副作用不落在程序可见的数据上。因此一份 `ram_index` 无论被多少线程同时读，`prefetcher_` 都是只读的，不需要原子、锁或版本号。`line_bytes` 在构造时一次定好，之后整份索引共用，包括 `nvme_walks` 里的 `query_walker` 也是从它的索引拷贝出同一个。把这些放回一张表，便得到三种使用者共用同一个提示对象、区别只在地址来自哪块缓冲：稠密索引的走图读 RAM 里的矩阵行，写路径读同一矩阵的锁字，NVMe 走图读 DMA 落进缓冲的行。

<figure class="wiki-viz" data-viz="usearch-f42-prefetch-timeline" data-kind="timeline-gantt" data-title="invoke_scores_ 的循环体：当前四路在算，下一四路在“来”"></figure>

这块时间轴就是 `invoke_scores_` 的循环体，下面展开说。

## 怎么实现的

### 打分核里的预取位置

`invoke_scores_`（[ram_metric.hpp](<D:/opensource-repos/vector/usearch/include/usearch/dense/ram_metric.hpp#L3607>)）的签名里带 `next_candidates` 与 `prefetcher` 两个参数，都是 `[[maybe_unused]]` 的——因为 1-to-1 实例化不传下一组。每轮 `for (; passed_dimensions + kit_::step_dimensions <= total_dimensions; passed_dimensions += kit_::step_dimensions)` 里先对四路做 `load_step` 与 `update_accumulator`，然后在块尾：

```cpp
if constexpr (prefetcher_type_::prefetches_k) {
    bool const line_starts = value_offset * sizeof(scalar_t) % default_alignment_k == 0;
    for (std::size_t lane = 0; line_starts && lane != fan_out_; ++lane)
        prefetcher.prefetch(next_candidates[lane].data() + value_offset, default_alignment_k);
}
```

两个细节：`line_starts` 判断 `value_offset`（标量下标）在行内的偏移是否对齐到 `default_alignment_k`，只有块恰好落在整行起点才发，避免对同一行重复发提示；`lane != fan_out_` 让 1-to-1 时只预取 lane 0。`default_alignment_k` 在这里是矩阵补齐宽，与 `prefetcher.line_bytes` 可能相等于同、但职责不同：前者是发提示的间隔，后者是行内切分。

如果实例化时不传 `next_candidates` 对应的重载，`scores` 走的是四参数版本，内部用 `object_prefetcher<dummy_cache_hints_t>{}`：即对原位查询打分时不做下一路的预取。`scores` 的 5 参数重载把 `prefetcher_` 传进 `invoke_scores_`（[ram_index.hpp L5015](<D:/opensource-repos/vector/usearch/include/usearch/dense/ram_index.hpp#L5015>)），1 到 4 打分里预取的是传进来的那一组。

### 走图：先整行邻居，再整行向量

`search_around` 里至少有三处成组发出预取，且都放在“当前节点刚出堆、下一组已知”的位置：

```cpp
// 6498: 当前节点的邻居列表里，尚未访问者的向量行整行预取
if constexpr (prefetcher_t::prefetches_k)
    for (candidates_count_t slot = 0; slot != candidate_neighbors.capacity(); ++slot) {
        node_id_t const neighbor_id = slot ? candidate_neighbors.load_slot(slot) : first_neighbor_id;
        if (neighbor_id == node_id_unknown_k) break;
        if (admission.admits(neighbor_id) && !visited.contains(neighbor_id))
            prefetch_vector_(chunk_schedule_t::locate(neighbor_id));
    }
```

这里先用 `admission.admits(neighbor_id)` 与 `!visited.contains(neighbor_id)` 过滤掉注定不会读、或已经读过的候选，只对“下一段真要算的邻居”发 `prefetch_vector_`。同时它把“整行走图宽度”拿出来：`while (context.ahead.size() + 1 < context.walk_width && ...)` 把前沿顶部的节点推进 `context.ahead`，并对每个 `prefetch_neighbors_`（整行邻居表）。`walk_width` 来自 `walk_width(concurrent_walks, live_walks, unstarted_walks, filling_nodes)`：硬件并发路数在正在走的查询间均分，至少 1、至多 `filling_nodes`；`ahead` 里就是“先弹出、邻居行已经发过预取”的那批。这解释 `walk_width` 为 1 时退化为普通的贪心走法（`context.walk_width` 默认 1）。

第三个位置在 `gather` 之后按 `quad` 做最后一块的打分：`scores` 拿到 `next_candidates` 时，取的是“当前邻居列表下一组的 ID”或“`ahead` 顶部节点那行邻居的首组”——[ram_index.hpp L6560](<D:/opensource-repos/vector/usearch/include/usearch/dense/ram_index.hpp#L6560>) 那一串三元选择。于是预取的“下一组”跨了行边界：当前邻居表的最后一个 `quad` 会预取 `ahead` 顶部那一行的第一组向量。

`vectors_quad_of` 用 `if constexpr (prefetcher_t::prefetches_k)` 包住按槽位取邻居的分支：`load_slot` 的循环只有真要发提示才有意义。

### back_link：写路径上的写意图

统计里 `prefetcher_` 唯一一处 `promote` 在 `back_link_neighbors`（[ram_index.hpp L5523](<D:/opensource-repos/vector/usearch/include/usearch/dense/ram_index.hpp#L5523>)）：

```cpp
node_id_t const first_slot_value = neighbors.lock();
if (selected_index + 1 != selected.size())
    prefetcher_.promote(neighbors_[chunk_schedule_t::locate(selected[selected_index + 1].node_id)],
                        sizeof(node_id_t));
```

正在改第 k 个邻居时，下一个邻居的邻居表首字（第 0 槽的锁字）被发出写意图的提示——因为下一步 `neighbors.lock()` 会原子交换那里的哨兵。长度为 `sizeof(node_id_t)`，只是行首一个字，不是整行；原因读起来很简单：只要锁字，行内其他槽等真正要逐槽比对时再慢慢读。

### 别漏掉 `nvme_walks` 的那一处

不只 RAM 走图。`include/usearch/utilities/nvme_walks.hpp` 的 `query_walker` 也带 `object_prefetcher<cache_hints_type_> prefetcher_`。它在 `route_completion_` 里，一条 NVMe 读完成、且是 `nvme_purpose_t::score_k` 时：

```cpp
prefetcher_.prefetch(fetched_row_(flight_index, nvme_purpose_t::score_k, flight_index),
                     row_bytes_(flight, nvme_purpose_t::score_k));
```

即：DMA 把一行从盘读到缓冲后、在四路打分凑满之前，先对落在缓冲里的那一行发预取，请求从内存层提前进入缓存层。`query_walker` 的默认模板参数仍是 `dummy_cache_hints_t`，也就是只有显式给一个真实提示类型才生效——这是与稠密走图相同的一条“可有可无、不参与正确性”的策略线。

### 哪些地方**没有**预取

`demote` 在头文件里声明并有实现（推离本核、留在末级），但本仓 `include/` 下 grep 不到任何调用点；它属于 `object_prefetcher` 的接口面，不是当前热路径。也没有针对距离累加器的预取——四路累加器在栈上、已被编译器放进寄存器。`cache_hints_type_` 为 dummy 时，所有这些分支都被 `if constexpr` 编译期去掉，走图不承担任何额外比较或地址计算。

## 一次操作里数据怎么变

取一段展开过程为例：4 路状态，只看行。当前已弹出节点 x，它的邻居表第 1 槽写着 y，且 `visited` 里没有 y，`walk_width` = 2，`ahead` 为空。选一个 `prefetches_k` 为真的实例化看有提示时的数据流；把同一步的 `prefetches_k` 换成假，就是默认形态，提示操作整段消失而结果不变。

1. **当前行 x**：`source.pop()` 后 `++context.visited_members`。此时预取分支跑邻居列表（slot 0 来自 `peek_first`，slot > 0 用 relaxed `load_slot`，遇 `node_id_unknown_k` 停）并给每个“admit 且未访问”的邻居发 `prefetch_vector_`。y 满足条件，于是 y 的向量行与 norms 被举向 L2。注意此处是逐个邻居发的，不是对整张邻居表发：因为接下来真正要读的是被 admit 的那些向量行。
2. **前沿顶 z**：`context.ahead.size() + 1 < context.walk_width` 成立（0+1<2），把 `frontier.top()` 弹进 `ahead` 并发 `prefetch_neighbors_`——z 的邻居整行被举向 L2。此时 `ahead` 里是 1 个节点。若 z 的距离超出已满上界（`bound_full && frontier.top().distance > bound.top().distance`），则不发也不弹；如果这个上界在一跳时收紧了，`ahead` 中已经发过提示的节点也会被清掉。
3. **gather + scores**：`gathered_vectors` 按 `quad` 从 x 的邻居表取出实际向量，同时 `scores` 收到 `next_candidates` = x 的下一组（还有剩余）或 `ahead.top()`（z）那行邻居的首组。预取在 `invoke_scores_` 里遇到 `line_starts` 为真的块时发出——这一组正在算，下一组已在来的路上。块尾的那一次循环是 `for (lane = 0; line_starts && lane != fan_out_; ++lane)`，1-to-1 时只预取一个 lane。
4. **结果变化**：`visited` 标记、前沿并入都照旧发生在打分之后。预取不进入任何可见状态；第 1 步发过提示的 y 仍要等被真正弹出时才在 `visited.contains` 里出现；z 的邻居行被读时只是缓存里多半已有。`walk_width` 为 1 时第 2 步条件不成立，`ahead` 始终为空，`next_candidates` 只取当前邻居表下一组。

一轮下来，`prefetches_k` 为 false 时，上面第 1 步的 `if constexpr` 整个删掉、第 2 步的整段 while 不会进入、`scores` 的传参换回无 `next_candidates` 的重载，只有数据结果与原来一致。换从数据这个角度看：`prefetcher_` 这个成员在所有路径上都不会被写，`line_bytes` 构造之后是常量；提示调用不读写任何会进入 `visited`、`frontier` 或 `results` 的值，因此两条编译路径在可观察状态上逐位一致，差别只在硬件缓存里曾出现过哪些行。这也是为什么能放心地按 CPU 类换 `cache_hints_type_` 而不必改动任何测试的期望值。

<figure class="wiki-viz" data-viz="usearch-f42-prefetch-miss" data-kind="state-diff" data-title="有预取与无预取：一条邻居行的缺失停顿对比"></figure>

## 关键取舍

- **建议而非保证。** 硬件会把预取实现为异步请求，可能被替换策略淘汰、可能因带宽被丢弃；`invoke_scores_` 只在块尾发一次，因此即使命中不了也不会比不发更慢（除了一点点指令数和带宽）。源码把它当作可开关的性能调整，而不是语义的一部分。
- **类型级开关，不是运行期开关。** 是否生成预取只看 `prefetches_k` 这个 constexpr；要给某个实例化关掉，换一个 `cache_hints_type_`（`dummy_cache_hints_t`）就够。这避免了热路径一次分支判断，代价是需要在编译期选型时确定。
- **行宽与类别相关。** `line_bytes` 来自 `machine_cache_line_bytes()`，x86 的大多数是 64 字节（由 ForkUnion 提供）；L2 的粒度或非确定性会被忽略，它只是泛化的指令。
- **预取的是地址不是内容。** `hint_` 不读数据、不改数据，所以它既不依赖并发协议，也不引入可见性约束；在 `search_around` 里它放在`source.pop()` 后，即便别的线程正好锁住目标行也安全——那只是多拉一行。
- **写路径用 `promote` 而非 `prefetch`**：`back_link_neighbors` 马上要做原子交换，带写意图的提示能让该行的独占状态更早到手；读意图的提示对随后要写的同一行帮助有限。

## 边界与常见误解

- **清单里说“把下一跳的行拉进缓存”在源码里不是唯一形态。** 稠密索引实际有三处：邻居列表展开时对“所有未访问邻居”的向量行整行预取；`walk_width` 允许时对前沿顶部的邻居行预取；`invoke_scores_` 在每个行起点的块尾对 `next_candidates` 一组逐行发提示。它不是单独一个“取下一跳”的动作。见 [ram_index.hpp L6498–6512](<D:/opensource-repos/vector/usearch/include/usearch/dense/ram_index.hpp#L6498-L6512>) 与 [ram_metric.hpp L3649](<D:/opensource-repos/vector/usearch/include/usearch/dense/ram_metric.hpp#L3649>)。
- **`prefetch` 不等于 `load`。** 没有预取指令会把值送进寄存器、FU 或 flag；`invoke_scores_` 的下一路真正开始用的是 `load_step`，不是等待一条预取完成的 join。预取不改变结果，因此不可能出现“预取命中率低导致召回变差”。
- **`prefetches_k` 为 false 时所有代码都被删掉**（`if constexpr` 而非普通 `if`）。默认的 `dummy_cache_hints_t` 因此是“零开销关闭”，不是“调用了空函数”。这也意味着不同 CPU 类在 `cache_hints_for_cpu_class` 里拿到不同类型时，走的实际是不同机器码。
- **`demote` 定义了但没有调用。** 本仓 `include/` 下找不到 `demote(`；不要把 `promote`/`demote` 当作当前走图都在用的三段。`promote` 只在 `back_link_neighbors` 里出现一次（见 [ram_index.hpp 中该处](<D:/opensource-repos/vector/usearch/include/usearch/dense/ram_index.hpp#L5524>)），带写意图指向下一个邻居的锁字。
- **`standard_cache_hints_t` 是 ForkUnion 的标准（空）提示**，与 `dummy_cache_hints_t` 都让 `prefetches_k = false`。前者是 ForkUnion 的类型域默认，后者是 usearch 默认模板参数里的空类型；`cache_line_tags` 对前者另有一条基于 `!is_same_v` 的特化。
- **`nvme_walks` 的预取在 DMA 完成之后**，而不是译码之前：先由异步读把行搬进内存缓冲，再在打分凑满前发 `object_prefetcher::prefetch`。两者分属 I/O 队列与 CPU 缓存两级。

## 源码落点

1. [工具类型](<D:/opensource-repos/vector/usearch/include/usearch/utilities/types.hpp#L1544-L1593>)：`dummy_cache_hints_t`、`cache_line_tags` 主模板与 `dummy` 特化、`object_prefetcher` 及其 `prefetch/promote/demote/hint_`。
2. [RAM 设备桥](<D:/opensource-repos/vector/usearch/include/usearch/utilities/ram_device.hpp#L38-L46>)：`cache_line_tags<cache_hints_type_>` 的 ForkUnion 特化与 `prefetches_k` 判据。
3. [稠密 RAM 索引](<D:/opensource-repos/vector/usearch/include/usearch/dense/ram_index.hpp#L5152-L5161>)：`prefetch_neighbors_` 与 `prefetch_vector_`；同文件 [L6498–6512](<D:/opensource-repos/vector/usearch/include/usearch/dense/ram_index.hpp#L6498-L6512>) 的 ahead 走图；[L5523](<D:/opensource-repos/vector/usearch/include/usearch/dense/ram_index.hpp#L5523>) 的 `promote`。
4. [打分核](<D:/opensource-repos/vector/usearch/include/usearch/dense/ram_metric.hpp#L3607-L3696>)：`invoke_scores_` 的 `line_starts` 判断与 `prefetch(next_candidates[lane].data() + value_offset, default_alignment_k)`。
5. [CPU 类提示选型](<D:/opensource-repos/vector/usearch/src/lib.hpp#L728-L802>)：`cache_hints_for_cpu_class` 的各特化与 `machine_cache_line_bytes`。
6. [NVMe 走图预取](<D:/opensource-repos/vector/usearch/include/usearch/utilities/nvme_walks.hpp#L1044-L1059>)：`route_completion_` 在 DMA 完成后对取回行发提示。

## 参考

- [USearch 源码](https://github.com/unum-cloud/usearch)：上述头文件与测试的出处。
- [ForkUnion 缓存提示](https://github.com/ashvardanian/forkunion)：`fu::x86_cache_hints_t`、`fu::arm64_prefetch_cache_hints_t` 与 `cache_line_bytes()` 的实现所在。
- Intel/AMD 架构手册关于 `PREFETCHT0/T1/T2`、`CLDEMOTE` 的条目：解释“提示而非保证”的语义。

## 与主核 / AI 的关系

向量检索的热点不在乘加数量而在访存延迟：每一跳都要访问一条随机行、下一次计算要等它——这就是为何 `invoke_scores_` 的预取放在块尾而非头部、为何 `search_around` 要把 `walk_width` 个前景节点提前弹出并先把元数据拉进来。对数据库执行器，同样的模式是算子内“下一批页”的预取：扫描遇到随机索引页时，提前把下一段要用的页举进缓存，而不是等页缺失由解析器慢慢走一趟。对 Agent 自身的检索工具链，意义是“带宽与延迟是被编排出来的，不是靠把 SIMD 宽度开得更大”——一次查询的时延取决于“算”与“等”的重叠程度，而不是纯算力。

但要克制：预取只能遮住延迟，不能降低总工作量。当图本身要算的距离数不变时，它不改进渐近复杂度，只是把可重叠的部分重叠掉；当线程已经占满内存带宽、或数据已常驻 L2 时，多发一条提示只会多耗一点带宽。源码因此把它做成按 CPU 类编译期选择的可开关策略，并在 `prefetches_k` 为假时彻底删去所有相关代码——这是一个可以随平台与负载关闭的优化，而不是核心正确性的组成部分。理解这一点，才能既用上它，又不把浅层命中率当成程序正确与否的判据。
