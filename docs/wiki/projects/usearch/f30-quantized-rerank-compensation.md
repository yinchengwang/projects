---
project: usearch
feature: quantized-rerank-compensation
title: 有损量化的召回补偿：广搜后重排
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_index.hpp
    symbols: [search, search_config_t, expansion_factor, non_zero_expansion_factor, get, vector, export_row, context.results]
  - path: include/usearch/dense/types.hpp
    symbols: [default_expansion_factor, candidates_count_t, search_config_t]
  - path: include/usearch/dense/ram_indexes.hpp
    symbols: [search, merge_search_results, for_each_row_]
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [convert_to_distances, euclidean_from_dot, angular_from_dot, inner_product_distance_]
  - path: include/usearch/dense/ram_index.hpp
    symbols: [import_row, rmscast_kit_t, elementwise_kit_t]
---
# 有损量化的召回补偿：广搜后重排

## 先讲个场景

你有一个很多条向量的索引。为了节省内存，存储的是量化后的字节——i8 每维一个字节、bf16 两个字节、或者 1-bit 每维八分之一字节。查询时，游走用这些量化字节算近似距离，取回最像的几十条。前几条里偶尔混进一两个「看着近、其实远」的，也有些真近邻被挤到后面。

怎么办？最直接的做法是拿原始浮点向量重新排一次序。但 USearch 的库里**并不保存原始浮点向量**——存的只有量化行。于是补偿只能换一种分工：让量化索引负责「**把候选找进来**」（粗取，广搜），再由调用方按 key 把原始向量取回来「**算精确距离**」（重排），最后从重排后的列表取前 k 条（截断）。USearch 的 README 把这条用法写得直白：先建量化索引，把召回的候选读出来，再拿原始向量重排。这一页就把这条流水线的三段——粗取、重排、截断——各自靠什么支撑、候选不够时放宽哪个参数、以及「补偿」为什么不改动任何索引结构，讲清楚。

<figure class="wiki-viz" data-viz="usearch-quantized-rerank-timeline" data-kind="sequence-diagram" data-title="粗取、重排、截断三段的重排时序"></figure>

## 一句话职责

USearch 用 `search()` 在量化索引上按 `expansion_factor` 粗取候选列表，调用方再用 `get(key)` 按 key 取出原始精度的向量、对候选做一次精确重排并截前 k；库内不做任何重排，也不得保存原始向量；「召回补偿」是**分工**而非库内功能——量化行由 `quantization` 决定，两次搜索之间磁盘/内存里的图、键列、邻接表一个字节都不变。

## 机制是什么

### 粗取、重排、截断三段各归谁管

一次带补偿的检索拆成三段，每段归属明确：

1. **粗取**归 USearch 的 `search()`。它遍历入口、按量化距离打分、把 `expansion_factor` 个最像的节点留下——返回 `Matches`（每行 `wanted` 列以内的 key 与距离）。这个阶段召回的全部来源是图加上量化距离。
2. **重排**归**调用方**。库内没有 `rerank()` 这样的 API。调用方拿到候选的 key 后调 `get()` 取回该 key 对应的原始精度行，再和查询向量重新算距离。`get` 是 `ram_index` 的直接读取口：`vector(node)`、`export_row`、`keyed_` 查表、`get(key_t, rows_span_t, std::size_t)` 就是它的全套实现。
3. **截断**归调用方。重排后的列表取了前 k 作为最终答案。

把三段连起来的只有 **key**：`search` 返回 key，`get` 吃 key。USearch 不需记住「哪些候选已经被重排」，也不保存重排的中间状态——因为重排完全发生在库外的调用方内存里。

### 为什么补偿必须发生在重排而不是「修距离」

量化的误差有两个来源，而且性质不同：

- **量化格误差**：把一个 4 字节 f32 压成 1 字节 i8 时，每个分量被四舍五入到 uint8 的某个整数值，还原时乘回同一个 scale。两个真实距离 0.812 与 0.815 的向量在量化后可能落在同一个格，于是它们的量化点积完全相等。这种误差**在量化距离公式里无法消除**——已经丢了的信息不可能从结果里推出来。要修只能回到未量化的原始数据，也就是**重排**。
- **算术偏差**：i8 指令 `VPDPBUSD` 在累加时引入了与被加数之和相关的系统偏差。这属于**计算误差**，可以在核内用预存的范数和 `sum` 校正（见 [范数列：补偿和与平方和](f29-norms-column-inline.md)）。

USearch 把两类误差分开处理：算术偏差在核内用 `vector_norms` 修正（零额外召回损失），量化格误差交给调用方重排。这种「库修算术、调用方修数据」的分层，是 [i8 量化页](f24-i8-i32-compensation.md) 里「量化负责召回、重排负责精度」的具体分工。

### 两次搜索之间，索引结构一个字节都不变

这是重排补偿最重要的性质：**粗取之后索引保持原样，重排不改图**。原因很直接——重排是调用方在库外对 `Matches` 的副本做的，`get` 也是一次纯读取（`rows_span_t` 输出缓冲是调用方的），索引中的 `vectors_`、`neighbors_`、`keyed_`、水印、ID 发放器都没有被触碰。所以：

- 一次带补偿的查询和一次不带补偿的查询，走的是同一个 `search()`，返回的是同一个 `Matches`；差别只在调用方接下来怎么用这个列表。
- 补偿不要求加锁、不创建临时结构、不改变水印。
- 同一个索引可以同时被「直接取前 k」和「重排后取前 k」的调用方使用——两者都在读，只是后者多做一步。

### 召回率的上限由粗取决定

重排能把名次改对，但**改不出不存在的候选**。如果一条真近邻在粗取阶段就没进候选列表（因为量化误差让它排在外面，或图游走没走到），重排时看不到它，最终也就找不到它。所以整条流水线的召回上限等于「候选列表里多大比例包含真近邻」——也就是粗取阶段的召回。

这就把重排倍数的选择问题变成了一个约束优化：**候选列表要多大，才能让召回达到目标**。候选少、重排快但漏得多；候选多、漏得少但重排成本和粗取游走的成本都涨。后面的曲线图会把这个拐点画出来。

### 一个容易被忽略的推论：重排修复的是「排序」不是「召回」

如果只需要输出集合（例如「返回最近的 k 条，不用管顺序」），重排能修复的只是**集合正确性**里的排序部分——它把被量化格并列打乱的相邻名次理回来。但如果某个真近邻在粗取时已经掉了，重排也救不回来。所以：

- 需要**前 k 精确排名**（如推荐解释、逐条阈值过滤）：重排收益大。
- 需要**只要集合**：重排只在「粗取把两个邻居顺序弄反」时改变结果；召回上限仍由粗取决定。

这也解释了为什么大倍数的候选重排到一定程度收益就会饱和：候选列表大到基本包含所有真近邻后，再加候选也不会让真近邻从缺席变成在场，只会增加无用的重排计算。

## 数据结构长什么样

### 候选列表里的一条是什么

`search()` 的输出是 `context.results`——一个 `sorted_buffer<scored_node_t, closer_scored_node_t>`。一条典型候选只有两个字段：

```cpp
struct scored_node_t {
    node_id_t node_id;     // 索引内部 ID，需要再经 keyed_ 映射成 key
    distance_t distance;   // 量化点积算出来的近似距离
};
```

- `node_id` 是 32 位内部节点号；调用方感兴趣的是外部 key，所以 API 返回时会把 `node_id` 翻成 `keyed_[node_id]`。
- `distance` 是 `f32`（或 i32 转换来的）近似距离，量化的全部误差都体现在这个数上。

候选在 `results` 里已经按 distance 升序排好。`sorted_buffer` 的插入按 `closer_scored_node_t` 维持顺序，容量被 `k`（`wanted`）和 `expansion_factor` 限制。

### 取回原始向量的通道：`get` 与 `vector(node)`

`get` 的签名是：

```cpp
std::size_t get(key_t const& key, rows_span_t vectors, std::size_t wanted) const noexcept;
```

它做三件事：`keyed_` 查 key 得到候选的 `node_id` 列表；对每个 `node_id` 调 `vector(node)` 拿字节视图；用 `export_row` 把内部标量（可能是量化过的）转换成调用方请求的标量输出到 `rows_span`。

**关键点**：`get` 返回的行是索引**存储的标量**转换来的，不一定就是原始精度——如果索引以 i8 量化存，`get` 返回的也是量化值还原后的 f32，而不是量化前的 f32。所以「重排用的原始向量」需要调用方自己保留一份（在另一个 f32 索引或外部存储里），`get` 只是把索引里那份**按请求标量导出来**。当索引以 f32 存储（`quantization = Scalar.F32`）时，`get` 返回的就是原值——这就是「精确」的来源。

### 请求的标量为什么能独立于存储标量

`get` 的输出宽度（`rows_span_t`）有独立的 `dtype`——这就是 [f28 页](f28-storage-query-scalar-dual.md) 讲的「存储标量与查询标量分离」在出口的体现：索引里可以是 i8，`get` 可以按 f32 返回，`export_row` 用 `elementwise_kit_type_` 做逐元素转换。这种分离让「重排用原始精度」这条路径在接口上成立，但要注意它仍然受限于「索引里存的是什么标量」。

### 游走的候选列表本身不依赖「补偿」

`search_config_t` 里有 `expansion_factor`（候选宽度）与 `traversal`（walk / scan），但没有 `rerank` 字段。也就是说配置里根本没有「开不开重排」——重排是调用方在收到 `Matches` 之后自己决定的事。`search()` 返回后，索引与配置对这次查询的记忆就结束了；`context.results` 里的列表只要没被再次用，就会被下一次查询覆盖。

### 三条视图的字段对照

`search()` 侧与 `get()` 侧的入口类型是两种不同的 span，各管一列，别混：

| 角色 | 类型 | 关键字段 | 谁填 |
|---|---|---|---|
| 粗取请求 | `search_config_t` | `expansion_factor`（0 推导 2×connectivity）、`traversal`（walk/scan）、`synchronization`、`cache_bytes` | 调用方 |
| 粗取结果（每行一条） | `scored_node_t` | `node_id`（32 位内部节点号）、`distance`（f32 近似距离） | `search()` |
| 粗取结果（整批） | `Matches`（`search_result_t` + key/score 矩阵 span） | 每行的 key、近似距离；`wanted` 为列宽上限 | API 层把 `node_id` 翻成 key 后的产物 |
| 取数结果 | `rows_span_t` | `start`（字节首地址）、`rows`、`stride`、`dtype`（输出标量） | 调用方预先分配，`get()` 写入 |
| 中间结果（重排后） | 调用方自有容器 | 按精确距离升序的 key 列表 | 调用方 |

几条关系值得记住：

- `node_id_t` 是 `u32_t`，`node_id_unknown_k` 是全 1 哨兵——候选在 `results` 里用内部 ID 表示，ID 空间到 4 亿（见源码「Up to 4 billion entries」的注释）。
- `distance_t` 是 `f32_t`（CPU 侧 `convert_to_distances` 返回 `quad<f32_t>`）；即使存储是 i8、点积核是 `nk_i32`，距离也被转成 f32 来排序——这就是「近似距离」的类型来源。
- `rows_span_t` 的 `dtype` 与 `vectors_` 的标量无关：索引存 i8 也可以按 f32 导出（`export_row` 的转换），但导出的值只是 i8 精度还原——类型变宽不等于精度恢复。

### 粗取内部用哪个容器装候选

游走的候选最终落在 `context.results`，类型是 `sorted_buffer<scored_node_t, closer_scored_node_t, candidates_allocator_t>`（`results_array_t`）。它有两个要点：

1. **顺序**：`closer_scored_node_t` 比较两个 `scored_node_t` 的 `distance`，小的在前。所以 `context.results` 一经填充就是升序，NOT 乱序。
2. **容量**：`queue_sizes_(expansion_factor, connectivity)` 给 `results` 预留的大小是 `expansion_factor + connectivity`（一个被重选节点的邻接宽度也要装得下）。实际准入由 `bound` 的半径与容量控制，不是硬性截断到 `expansion_factor`。

`insert` 路径、`search` 路径、以及插入期间的重选共用同一个 `results_array_t` 定义（`typedef ... results_array_t` 在三处出现，同一个类型）——但 `search` 后的调用方不需要知道内部是 `sorted_buffer` 还是 `std::vector`，只看到 `Matches`。

## 怎么实现的

### 第一步：游走打分用的是量化行

`search()` 的内部是 `search_around`，它使用的 `quads_kit_t` 是按 `scalar_t`（索引的存储标量）实例化的。也就是说，游走每次距离计算读的都是 `vectors_` 里那行量化字节——`i8` kit 读 128 个 i8，`bf16` kit 读 128 个 bf16。距离函数 `convert_to_distances` 返回的是 F32 距离，但这个 F32 只承载了量化点积的信息。

### 第二步：expansion_factor 决定粗取宽度

游走里有两个宽度参数，要区分：

- `connectivity`：图每个节点的固定邻接宽度，构造时冻结、不能改。
- `expansion_factor`：本次游走保留的候选数，由 `search_config_t.expansion_factor` 指定，**每次查询可调**。零值由 `non_zero_expansion_factor(config)` 推导成 `default_expansion_factor(connectivity)`（即 `connectivity × 2`）。

`expansion_factor` 就是重排补偿里的「倍数」：候选数约等于 `expansion_factor`，重排后在最后的 `k` 条答案里看到的成员来自这 `expansion_factor` 条候选。调大它，粗取就会多看一些节点。

### 第三步：`results` 里的距离都是近似的

`context.results` 的 `distance` 来自 `convert_to_distances` 的输出，而这个输出用的是 `nk_kernel_dot_k` 起点积和量化范数。因为 `vectors_` 里的值是量化后的，`distance` 是「量化距离」——两个真实距离差在 0.001 的候选，其量化距离可能完全相等，`sorted_buffer` 会按插入顺序决定它们的相对位置。这就是「排序不准」的来源。

### 第四步：返回时把 node_id 换成 key

`search()` 的 `search_result_t` 只报统计量（`count`、`visited_members`、`computed_distances`），真实候选在 `context.results` 里以 `node_id` 存在。API 层（`ram_indexes` 的 `search`、各语言绑定）负责把 `node_id` 翻成外部 key，然后填进 `matches.keys` / `matches.distances` 给调用方。调用方拿到的是 **key + 近似距离**——仅此而已。

### 第五步：调用方用 `get` 取原始行

拿到 key 后，调用方对每个候选调 `get(key, vectors, wanted)`。`get` 的实现路径：

- `keyed_.find_each(key, watermark, callback)` 找到持有该 key 的节点（key 与 node_id 的映射存在 `keyed_` 哈希表里）。
- 对每个 node，`vector(node)` 返回该节点的字节视图（量化的）。
- `export_row<...>(vector(node).byte_data(), vector_dtype_k, target, total)` 用 `elementwise_kit_type_` 把这个标量转成目标 dtype。

当索引以 f32 存时，这一路是原样拷回；当索引量化存时，`get` 给的是量化后还原的值——所以调用方若需要**真正原始**的精度，必须自己另存一份 f32（或让索引本身以 f32 存储，牺牲内存）。

### 第六步：重排发生在库外，不触碰索引

调用方在拿到原始向量后，用自己的一段代码重新算距离并排序。USearch 没有任何 API 会在索引内部重排——这一点必须说清楚，因为任务简述里「量化索引先按近似距离取回比最终答案多几倍的候选，再用原始精度重排」容易被理解成库内机制。源码里的实际形态是：

- 量化索引负责粗取（`search` + `expansion_factor`）。
- 原始精度重排由调用方完成（`get` 导出行，自己算距离）。
- 截断同样由调用方完成。

### 第七步：粗取不够时放宽什么

如果重排候选数不到 `expansion_factor`（例如索引行数少于它，或者图游走提前因为访问半径而终止），有两条放宽路径：

1. **调大本次游走的 `expansion_factor`**——只改这一次查询，不改图。这会让 frontier 更宽、半径更晚收紧、更多节点被评分，候选取到更多。
2. **调大 `connectivity` 或跑 `refine()`**——改图，需要重建或重写索引。这解决的是「图太稀导致游走本身找不到邻居」的问题。

源码里的入口是 `search_config_t`（对应 C ABI 的 `usearch_dense_search_t`）；`connectivity` 则在构造时固化在 `geometry_.connectivity`。分清「本次可调」与「重建才可改」是选参时最关键的一点。

<figure class="wiki-viz" data-viz="usearch-quantized-rerank-insufficient-flow" data-kind="flow-chart" data-title="重排候选不够时的放宽回落分叉"></figure>

### 第八步：重排倍数与召回的关系

候选越多，粗取列表包含真近邻的概率越高，重排后召回也越高。但这条曲线在某个点之后会变平：过了这个点，再加候选不再带来召回增益，而粗取与重排的算术量都随倍数线性增长。所以「重排倍数」应按目标召回率定，而不是越大越好。

<figure class="wiki-viz" data-viz="usearch-quantized-rerank-convergence-curve" data-kind="curve-plot" data-title="重排倍数与最终召回率的收敛曲线"></figure>

### 第九步：截断时的两种语义

重排之后「取前 k」有两种合法理解，要分清：

- **按名次截断**：排序后取第 1 到第 k 条。此时重排改变的不只是顺序，还可能改变成员——原本排第 k 近的节点被重排到第 k+1，被挤掉。
- **按阈值截断**：保留所有精确距离 ≤ 某个阈值的候选。此时重排只用于保证「距离计算精确」，成员由阈值决定。

USearch 的 API 返回的 `wanted` 上限（`search(query, wanted)` 的 wanted）对应第一种。想要阈值过滤，需要调用方在重排后自己过滤。

### 第十步：一个例子看名次如何翻转

设 k=5，粗取返回 5 个候选（近似距离升序示意）：`{11: 0.815, 7: 0.815, 23: 0.941, 5: 1.102, 30: 1.204}`。此时 11 和 7 的距离被量化写成相等，11 排在了前面。重排用原始 f32 算出精确距离：7=0.812，11=0.815——于是重排后的顺序是 `{7: 0.812, 11: 0.815, 23: 0.941, ...}`，7 回到第一位。

<figure class="wiki-viz" data-viz="usearch-quantized-rerank-rank-swap" data-kind="collection-state" data-title="重排前后候选集合名次的前后变化"></figure>

## 一次操作里数据怎么变

以 i8 索引、查询 k=10、粗取 expansion_factor=100、调用方另存一份 f32 原始向量为例：

| 步骤 | 在哪执行 | 数据变化 |
|---|---|---|
| 1 | 调用方 | 准备查询向量 q（f32） |
| 2 | `ram_index::search` | `query_norms = norms(q)`，一次算好查询范数 |
| 3 | `search_around` | 游走：量化点积累加 → 候选进 frontier / results；按 `expansion_factor=100` 保留 100 条近似候选，`context.results` 升序 |
| 4 | API 返回 | `node_id` 经 `keyed_` 翻成外部 key，填进 `Matches`：100 个 key + 100 个近似距离 |
| 5 | 调用方 | 对 100 个 key 逐个 `get(key, ...)`，拿回原始 f32 行（或量化还原行） |
| 6 | 调用方 | 用 q 与原始行重新算精确距离，重排这 100 个候选，得到按精确距离升序的列表 |
| 7 | 调用方 | 取前 10 条作为最终答案 |

数据在此间的三条不变量：

- `vectors_`、`neighbors_`、`keyed_` 的内容在整个过程中不变——`search` 只读，`get` 只读。
- 节点 `node_id` 与 key 的对应不变——重排的是同一批 `node_id`。
- 没有新增或删除任何节点——重排不触发插入或图更新。

### 若调用方不重排：误差留在哪里

同一批候选、同样 10 条答案，只把最后两步换成「直接取前 10」：

- 量化格误差仍在：如果两个真近邻的精确距离 0.812/0.815 被量化成同一个 0.815，它们按到达先后定名次，可能把 7 排在 11 后面。结果集是 `{11,7,23,...}` 而不是 `{7,11,23,...}`——`k=1` 时召回直接掉了。
- `computed_distances` 的计数相同：游走阶段的开销在两种做法里完全一样；差别只在调用方是否额外花 `get` 的取数和重排算力。
- 稠密度上升（`expansion_factor` 调大）能不能把名称修对：不能。只要量化格还是那么粗，两个近邻还是并列；变宽只增加候选数，不改变同格内谁先到。

### 若把量化换成 f32

把同一份数据的 `quantization` 从 `i8` 改成 `f32` 重新建索引，重排的收益就变小了：

- 量化格误差消失，`get` 取回的 f32 就是原始值，`search` 返回的近似距离已精确（算术上只剩 f32 舍入），名次不再需要修正。
- 代价是每行内存变成 4 B/维（压缩版 1 B/维）：128 维一行从 128 B 变成 512 B，四倍。对一千万条，多出约 3.6 GB 的 `vectors_`。
- 这正是「有损量化的召回补偿」这个取舍的出发点：用重排的 CPU 算力换回流计算省下的内存。

## 关键取舍

**重排 vs 库内直出：调用方要不要多付一次往返。** 带补偿的查询多了 `get` 的往返和库外重排的计算；库里直接返回的 `Matches` 虽然快，但名次停留量化精度。前提是「量化已经省了内存」——重排恰好为省内存换来的精度损失买回召回。

**粗取倍数 vs 重排成本。** expansion_factor 越大，粗取越宽、重排候选越多，召回越高，但两者成本都线性涨。拐点之后边际召回趋近于零，成本仍在涨，所以倍数应按目标召回率定，而不是「越大越保险」。

**库里存原始 vs 另存一份。** 如果索引以 f32 存储，`get` 就能返回原值，重排*真正*精确；但这就放弃了量化的内存收益。实际部署通常是「量化索引 + 外部一份原始向量」的双存储：索引省召回成本，外部存储补精度。

**i8 的算术偏差 vs 量化格误差。** 前者能靠 `vector_norms` 在核内修掉（零额外召回），后者只能靠重排。分清这两类误差能避免误以为「有补偿项就不用重排」或「重排能修算术偏差」。

**connectivity 改图 vs expansion_factor 改查询。** 前者改的是拓扑，需要重建；后者只影响本次游走的宽度，代价是每次查询多扫一些节点。候选不够优先调大后者（便宜），只有在图本身太稀时才动前者。

## 边界与常见误解

**误解一：USearch 库内有重排 API。** 没有。源码里 `search()` 返回候选后没有任何内部重排步骤。重排是调用方对 `Matches` 做的后处理：`get` 只是取回精确/精度转换后的行，真正的排序由调用方完成。把「有损量化的召回补偿」实现为**库外后处理**，是 USearch 与那些在索引内部自带 `refine` 功能的系统的区别；这里的补偿完全在调用侧。

**误解二：补偿会修改索引。** 不会。重排是调用方对查询结果列表的副本做的，索引内存里没有一处被写入。想验证：带补偿与不带补偿的两次查询，中间索引的大小、版本、哈希都不变。

**误解三：重排就能把召回做到 100%。** 不能。重排不能把粗取阶段没找到的候选「创造」进候选列表。粗取阶段漏掉的真近邻，重排也找不回来。整条链路的最大召回由粗取阶段决定。

**误解四：expansion_factor 是 `connectivity` 的别名。** 不是。`connectivity` 是图每个节点的固定邻接宽度，构造时定型、变更要重建；`expansion_factor` 是每次查询可调的游走宽度，零值默认按 `connectivity` 的两倍推导。两者一个属于图、一个属于查询。

**误解五：get 返回的一定是原始精度。** 取决于索引的量化类型。索引以 i8/bf16 存储时，`get` 返回的是量化标量经 `export_row` 转换后的值，不是量化之前的原始浮点。要获得真正的原始精度，需要在索引之外另存一份 f32 向量。

**误解六：重排和「节选重排」是一回事。** USearch 没有 `oversampling_factor` 这类自动重排配置；`search_config_t` 里没有 `rerank`、`oversample` 一类字段。所谓「先用近似距离取回更多候选再精排」是调用方用 `expansion_factor + k` 加 `get` 组合出来的用法，不是库内机制。

**误解七：bf16 量化就不需要重排。** bf16 只有 8 位有效尾数，0.812 与 0.815 级别的差异（约 0.4%）本来就不在它的分辨能力内。位宽越小，量化格越粗，排序误差越常见。

**误解八：重排只影响排序，不影响结果集。** 如果重排后取前 k，排序变化会改变集合成员——被重排到 k 之外的候选会被挤出。sorted_buffer 在粗取阶段保留 `expansion_factor` 数量，正是为了在重排后仍有足够的候选可供截断。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/usearch/dense/ram_index.hpp` | `search` / `search_around` | 游走粗取；按 `expansion_factor` 填充 `context.results` |
| `include/usearch/dense/ram_index.hpp` | `search_config_t` / `non_zero_expansion_factor` | 每次查询可调宽度，零值推导 |
| `include/usearch/dense/ram_index.hpp` | `get` / `vector` / `export_row` | 按 key 取行并按目标标量导出，重排的取数通道 |
| `include/usearch/dense/types.hpp` | `default_expansion_factor` | 零值默认规则 = `connectivity × 2` |
| `include/usearch/dense/ram_metric.hpp` | `convert_to_distances` / `euclidean_from_dot` / `angular_from_dot` | 量化距离的收尾与分派 |
| `include/usearch/dense/ram_index.hpp` | `results_array_t` / `sorted_buffer` | 近似距离保持升序的候选缓冲 |
| `include/usearch/dense/ram_indexes.hpp` | `search` / `merge_search_results` | 多 shard 的 `node_id → key` 翻译与合并 |
| `src/dense/ram_variants_intel_icelake.cpp` | i8 kit 实例化 | 量化游走用的内核来源 |

## 参考

- [USearch README：量化与召回补偿](https://github.com/unum-cloud/usearch/blob/main/README.md)：`search` / `get` 的用法与「retrieve widely, rerank against originals」的说明。
- [USearch 源码 `include/usearch/dense/ram_index.hpp`](https://github.com/unum-cloud/usearch)：`search`、`get`、`non_zero_expansion_factor` 的实现。
- [NumKong 张量库](https://github.com/unum-cloud/numkong)：`nk_kernel_dot_k` 与量化点积核的定义处。
- [HNSW（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：图粗取的背景。

## 与主核 / AI 的关系

**全精度与近似索引的双轨分工。** 主核（如 pgvector 的向量索引）同样面对「索引近似、精确为真」的落差，常见解法是 ANN 粗取 + 精确重排。USearch 把这一套做成调用方约定（`search` + `get`），主核把它做进 SQL 引擎（`ORDER BY <-> ... LIMIT k` 的扫描与重排）——相同思想，不同落点。

**在 RAG 检索里**，量化索引用于召回候选文档，重排模型（cross-encoder）对候选做精确打分。这和「expansion_factor 粗取 → 原精度重排 → 截断」完全同构：召回阶段看数量，重排阶段看质量。

**物化中间结果的边界**：量化产生的误差有两类，能修的在核内修（算术偏差），不能修的交回给持有原始数据的上层（重排）。这一分界对任何有损压缩系统都是通用的：不要把无法在压缩域恢复的信息，伪装成索引内部能修好的东西。
