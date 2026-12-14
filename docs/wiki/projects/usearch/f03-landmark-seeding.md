---
project: usearch
feature: landmark-seeding
title: Landmark 与播种：随机起点、提示与饥饿重开
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/basic/ram_index.hpp
    symbols: [traversal_context, sample_landmarks_, search_around_, stage_hints_, stage_seeds_, splitmix64_t, uniform_below, hinted_ids, hinted_held]
  - path: include/usearch/basic/ram_indexes.hpp
    symbols: [search_if, unseeded_t, merge_shards_, hints]
  - path: include/usearch/dense/types.hpp
    symbols: [ranked_hints_view, hints_of, hints_refusal]
  - path: include/usearch/utilities/types.hpp
    symbols: [traversal_stats_t, connectivity_32_k]
---

# Landmark 与播种：随机起点、提示与饥饿重开

## 先讲个场景

同一个图、同一个查询，连续查两次，起点应该在哪？如果每次都从固定入口出发，那么所有查询共享同一条起始路径，图另一头的簇永远要靠很长的游走才能碰到；如果完全随机，又可能出现「恰好抽到远离查询的起点，游走提前收敛」的坏运气。usearch 的选择是**两者都要**：每个 `traversal_context` 自带一个 `splitmix64_t` 随机生成器，调用方给它不同的种子就能让各线程独立抽样；同时调用方还可以递一批 landmark 提示（按 key 给出），让游走先把这些节点钉成首批种子，之后才用随机抽样补齐。

更微妙的是「走干」这件事。best-first 游走每轮从 `frontier` 取最近的待扩展点，展开它的邻居。如果某一轮把 frontier 抽空了而候选还没攒满，说明当前这片区域已经走尽——这时不是返回「没找到」，而是**重新播一批种子**，并把 `restarts` 计数器加一。重开次数因此成了图连通性的信号：频繁重开意味着游走反复掉进孤立的片区。这一页讲清三件事：随机种子怎么抽、landmark 提示怎么插到随机抽样前面、以及 frontier 饥饿时怎么在不丢已访问标记的前提下重开。

<figure class="wiki-viz" data-viz="usearch-seeding-step-machine" data-kind="step-machine" data-title="一次游走从播种、展开到饥饿重开的状态推进"></figure>

## 一句话职责

`traversal_context` 用一个 `splitmix64_t` 随机生成器和 `hinted_ids` / `hinted_held` 两组缓冲保存每线程的起点策略；`sample_landmarks_` 先取调用方通过 `stage_hints_` 解析出的提示节点，再用 `uniform_below` 从随机生成器补齐，按批评分后写进 `results` 与 `frontier`；`search_around_` 发现 frontier 空且候选未满时重新播种，`restarts` 计数器据此记录饥饿重开次数。提示只影响起点，不改变收敛判据。

## 机制是什么

### 它解决什么

**用每线程种子消除相关性。** 一个 `traversal_context` 带一个 `splitmix64_t random_generator`，构造时由调用方传入种子。源码注释写得很直白：seed distinctly per thread to decorrelate the walks——每个线程给不同种子，游走起点就不相关，并发查询不会一窝蜂从同一批节点出发。这是最轻量的「随机化并行」：不共享状态、不加锁，只靠整数种子。

**用 landmark 提示把上次的好结果变成这次的起点。** `ranked_hints_view` 每行存每个查询的若干 key，源码注释说它是「a read-only half of a ranking，so one search's matches hint the next」。调用方把上一次搜到的好节点 key 作为下一次的提示，`stage_hints_` 通过 `key_map_.find_each` 把它们解析成节点 ID，按提示顺序压进 `hinted_ids`，同时用 `hinted_held` 的一个字节记下「这个 key 至少有一个分片持有节点」。提示节点在随机抽样之前被取走，因此确实成为首批种子。

**把饥饿变成可见信号，而不是失败。** frontier 空且候选未满时，游走重开；`restarts += restarting`，`restarting` 的定义是 `!context.results.empty()`——第一次播种不算重开，后续每次算。重开次数与 `missing_hints`、`saturated_walks` 一样进 `traversal_stats_t`，调用方看到异常值就知道图可能有孤岛或提示失效。

### 它不解决什么

它不保证提示一定命中。key 在任何分片都找不到时，`hinted_held` 对应字节保持零，`missing_hints` 累加；提示只是「优先起点」而非「必须包含的锚点」。它也不按提示调整收敛——`round_radius_` 与停止判据只看 `results.top()` 与 frontier 堆顶，与种子来自提示还是随机无关。它更不替调用方生成提示：谁拿上一次的结果喂下一次，是上层的事。

### 上下游是谁

- **上游**：`basic` 层 `ram_index` 的 `search` / `search_if` 调用方构造 `traversal_context(seed)` 并可选地传 `hints`；分片版 `ram_indexes` 的 `search_if` 接受 `std::span<key_t const> hints`，按 `hinted_held.capacity()` 截断成每个查询的 landmark 数。
- **下游**：`stage_hints_` → `stage_seeds_` → `sample_landmarks_` → `search_around_` 是提示变成起点的完整链路；度量与 fold 在这一层之后照常工作。
- **邻居**：NVMe 与 VRAM 索引有各自的 `seeding` 机制（例如 `unseeded_factory_t`、按草图先走一遍的 `seeding`），语义相同但实现不同；本页只讲 RAM 层的 `splitmix64_t` + 提示路径。

## 数据结构长什么样

```cpp
// traversal_context 里与播种直接相关的字段
splitmix64_t random_generator;                    // 每线程种子源
scratch_buffer<node_id_t> hinted_ids;             // 提示与补入的种子，按优先顺序
scratch_buffer<u8_t> hinted_held;                 // 每个提示 key 一个字节：是否被某分片持有
results_array_t results;                          // 已评分候选，升序
frontier_queue_t frontier;                        // 待扩展，距离优先
visited_set_t visited;                            // 已精确检查，永不丢失
```

`hinted_ids`  reservation 的大小在 `reserve_traversal` 里定为 `max_of(connectivity, expansion_factor)`：至少一批提示的宽度，最多一批候选的宽度。`hinted_held` 只按提示 key 数预留，每个 key 一个字节——它是「命中标记」而不是距离或计数。

`ranked_hints_view<key_type_>` 是提示的用户侧形态：一个 `nk::matrix_view<key_type_> keys`（每行一个查询的若干 key）加一个 `std::span<std::size_t const> counts`（每行实际有效几个）。`hints_of(hints, query)` 返回该查询行前 `counts[query]` 个 key；`hints_refusal` 在行数不等于查询数或某行计数超过矩阵宽度时返回 `config_mismatch_k` / `shape_mismatch_k`。

| 字段 | 位置 | 作用 |
|---|---|---|
| `random_generator` | `traversal_context` | 每线程的伪随机源，决定随机种子序列 |
| `hinted_ids` | `traversal_context` | 「先提示后随机」的种子队列 |
| `hinted_held` | `traversal_context` | 每个提示 key 是否被某分片命中 |
| `restarts` | `traversal_stats_t` | 饥饿重开次数，连通性信号 |
| `missing_hints` | `traversal_stats_t` | 没有任何分片持有的提示 key 数 |

### 两个种子缓冲为什么要分开

`hinted_ids` 存的是**节点 ID**，顺序是「提示解析出的节点在前、随机与草图补入的在后」；`hinted_held` 存的是**提示 key 的命中位**，下标与调用方传进来的 `hints` 一一对应。两者都不是对方能替代的：前者决定 `sample_landmarks_` 先取谁，后者让调用方知道哪几个提示 key 在整个索引里根本找不到。把命中信息压成一个字节数组，是为了在分片合并时能简单累加——每个分片 `stage_hints_` 把自己的命中写进同一份 `hinted_held`，全部分片走完后，某个字节仍为零就说明没有任何分片持有该 key。

### 种子队列的容量从哪来

`reserve_traversal` 给 `hinted_ids` 预留 `max_of(connectivity, expansion_factor)`，`hinted_held` 预留 `connectivity`。这个尺寸不是随意的：一批种子至少要填满一个邻居表的宽度，才值得单独评分一轮；上限则是候选宽度，因为 `sample_landmarks_` 每轮最多把这么多节点写进 `results`。因此提示再多也会被截断，截断发生在 `stage_hints_` 的 `hinted_ids.size() != capacity()` 判断上——先到的提示优先进，后来的提示即使 key 命中也可能因队列满而被丢弃。

### 草图游走的两级种子

当 `seeding` 不是 `unseeded_t` 时，种子有两个来源等级。第一级是 key 提示解析出的节点，第二级是草图游走（`seeding.query` / `seeding.metric`）留下的候选。`stage_seeds_` 把第二级追加到第一级后面、并去掉重复。这套结构的语义是：先用便宜的草图距离在提示附近走一圈，把它的结果交给精确度量当起点；草图评分的开销单独记在 `computed_distances_in_seeding`，不计入正式游走的评分账。默认路径把整套机制编译掉，不留下任何运行时分支。

### 随机源的形态

`splitmix64_t` 与 `uniform_below<u32_t>` / `uniform_below<u64_t>` 都在 `utilities/types.hpp`。前者是一台确定性的整数混合器，后者把混合器的输出映射到 `[0, span)` 区间。游走抽样时 `sampling_bound - sampling_first` 是当前可见节点数，`uniform_below` 保证落点均匀。碰到已访问的 ID 时，代码不做二次随机，而是环形向前探测——这既省了一次混合器调用，又让抽样在热点区域快速滑开。

<figure class="wiki-viz" data-viz="usearch-seeding-trace-compare" data-kind="trace-path" data-title="带 landmark 提示的游走与默认随机起点的轨迹对比"></figure>

## 怎么实现的

### 第一步：构造 context 时就定下随机源

`traversal_context(u64_t seed = 0, allocator_t allocator = {})` 把 `random_generator{seed}` 与各缓冲一起构造。种子为零也能工作，只是所有零种子的线程起点相同——所以源码注释要求每线程不同种子。这里没有全局随机数、没有线程本地隐式状态，种子完全由调用方掌握。

### 第二步：提示 key 先截断到缓冲容量

分片版 `search_if` 里，`taken = hints.first(min_of(hints.size(), context.hinted_held.capacity()))`，先把提示行截断到每查询能容纳的 landmark 数，再多给了也放不下。`hinted_held.resize(taken.size())` 每个 key 预留一个字节。然后每个分片调 `one.stage_hints_(taken, watermark, context)`，把自己的命中结果压进同一份 `hinted_ids`——多个分片的提示节点合并成一批种子。

### 第三步：`stage_hints_` 按 key 解析并标记命中

`stage_hints_` 先 `hinted_ids.clear()`，然后对每个 hint key 调 `key_map_.find_each(hint, first_invisible_id, callback)`。回调里先把 `hinted_held[hint] = 1`，表示该 key 在这个分片命中；再把对应节点 ID 压进 `hinted_ids`，但受 `hinted_ids.capacity()` 限制——超出容量的节点不再加入。注意 `find_each` 只枚举水印以下的已发布节点，所以提示不会指到尚未可见的批次。

### 第四步：可选的 seeding 草图游走在提示节点之前

`search_if` 还支持 `seeding` 参数：若不是 `unseeded_t`，先用 `seeding.query` / `seeding.metric` 从 `hinted` 出发走一遍未过滤的草图游走，把它的候选记进 `computed_distances_in_seeding`，再 `stage_seeds_(context)` 把草图游走留下的候选节点补进 `hinted_ids`。于是最终种子队列的顺序是：**key 提示 → 草图游走候选 → 精确度量**。这是一条「先验 cheap 草图、再算精确距离」的两级路径；走默认路径时 `seeding` 就是 `unseeded_t`，这一步整个被编译掉。

### 第五步：`stage_seeds_` 去重补位

`stage_seeds_` 遍历 `context.results`，把其中尚未出现在 `hinted_ids` 里的节点按距离升序追加到末尾，直到容量满。这样无论是否有草图游走，最终交给 `sample_landmarks_` 的种子队列都包含了「提示在前、其余候选在后」的完整列表，而且没有重复 ID。它是「上次结果喂下次」的具体落点。

### 第六步：`sample_landmarks_` 先把提示取完再随机

`sample_landmarks_` 的关键在抽样循环：`if (!seeds.empty())` 时 `draw = seeds.front()` 并推进 `seeds`，然后检查准入与 `visited`，不通过就 `continue` 取下一个种子；只有 `seeds` 用尽才走 `uniform_below<node_id_t>{sampling_bound - sampling_first}(random_generator)` 随机抽。这条顺序保证提示确实优先，且每个种子只取一次。

### 第七步：随机抽到已访问节点就环形探测

随机分支里，若抽到的 ID 已在 `visited`，就 `draw = draw + 1 == sampling_bound ? sampling_first : draw + 1` 环形向前探测，直到找到未访问的。这避免了「反复抽到同一热点」的浪费，同时保持抽样的确定性——给定种子与访问集合，结果完全可复现。若抽到的 ID 不准入（但在采样区间内），`unwired_draws` 累加，超过阈值就结束这一轮抽样，避免在尚未接线的节点上打转。

### 第八步：所有种子先标记 visited 再评分

无论来自提示还是随机，抽到的 ID 都先 `visited.insert(draw)` 再压进 `staged_ids`，然后整批 `reset` / `push` / `drain` 评分，按距离写进 `results` 与 `frontier`。这一步的顺序很关键：**种子阶段就落下访问标记**，后续展开邻居时若碰到种子节点，`visited.contains` 直接命中，不会重复评分。源码注释写得很清楚：Drawn before any scoring, so a staging size never changes which landmarks a walk sees——种子集合在评分前就定死，度量暂存大小不会影响看到哪些起点。

### 第九步：提示也走 fold，可以被提前终止

种子评分后每批都把距离交给 `fold.absorb` 并 `settle_fold(fold)`；`sated_k` 会直接结束游走。所以提示种子不是「无条件插入的锚点」——如果过滤谓词或批算子的 fold 在种子阶段就满足了，游走可以立刻结束。它只影响起点，不影响结束规则。

### 第十步：饥饿重开的判定

`search_around_` 每轮开头检查 `frontier.empty()`。空时先看 `stopping.size() >= expansion_factor`：候选已满说明结果够了，直接 `return`；否则 `restarting = !context.results.empty()`（第一次播种时 results 为空，后续重开时为非空），调 `sample_landmarks_` 重新抽一批，`context.telemetry.restarts += restarting`，然后 `continue`。重开和首轮播种走的是同一条代码路径，区别只在 `restarting` 这个布尔与 `seeds` 参数是否还有剩余提示。

### 第十一步：重开不清空已访问集合

这是最容易被误解的一点。`sample_landmarks_` 开头只 `context.staged_ids.clear()`，从未清 `context.visited`。已有候选 `results` 与 frontier（此时为空）也不重置——重开只是往这批状态上补新种子。于是重开后的抽样会跳过所有已访问节点，不会把上次走过的路径再走一遍。这就是「重开不等于从头再走」的物理含义：它是一次**带记忆的重新播种**。

### 第十二步：重开次数为什么是连通性信号

如果一张图是连通的，从一批随机种子出发通常能走到大部分近邻区域，frontier 很少提前枯竭。若图被切成多个孤岛，游走从一个岛出发很快把该岛走完、frontier 空而候选未满，只能重开。源码把 `restarts` 注释为 a connectivity signal，正是这个意思：`search_result_t.telemetry.restarts` 高，提示这次查询反复掉进小片区。同理 `missing_hints` 高说明提示 key 大多找不到，`saturated_walks` 高说明 scratch 不够——三者从不同侧面诊断同一次游走的质量。

## 一次操作里数据怎么变

一次带两个提示 key、每线程种子不同的查询，观察种子队列与记数器的演变：

| 步 | 动作 | `hinted_ids` | `hinted_held` | `visited` | `restarts` |
|---|---|---|---|---|---|
| 0 | 构造 context（seed=线程号） | 空 | 空 | 空 | 0 |
| 1 | `stage_hints_` 解析两个 key | [17, 42] | [1, 1] | 空 | 0 |
| 2 | 提示 42 分片里找不到 | [17] | [1, 0] | 空 | 0 |
| 3 | `sample_landmarks_` 取提示 17，再随机补 31 个 | [17] → 已取 | [1, 0] | 32 | 0 |
| 4 | 首轮展开 frontier 至枯竭，候选未满 | — | — | 增长 | 0（首轮不计） |
| 5 | 重开：再抽一批种子 | 种子已用尽 | 不变 | 继续增长（不重置） | 1 |
| 6 | 返回 | — | — | — | 1 |

第 2 步里 `hinted_held[1] = 0`，采集结束时会 `missing_hints += 1`。第 5 步是关键：重开不会清 `hinted_held`、不会清 `visited`、不会清 `results`；`hinted_ids` 里的提示种子早已取走，重开实际只走随机分支，但因为 visited 记住了第一轮所有节点，重抽会主动避开它们，直接落到图的其他区域。

### 提示命中与随机补齐的分工

把第 1 到第 3 步再放大：假设提示 key A 解析到节点 17、提示 key B 在任一分片都找不到。那么 `hinted_ids = [17]`、`hinted_held = [1, 0]`。进入 `sample_landmarks_` 后，循环先取 `seeds.front()` 得到 17，检查准入与 `visited` 都通过后压进 `staged_ids`；`seeds` 此时已空，余下 31 个位置全部走 `uniform_below` 随机抽。若随机抽到 17 本身，环形探测会跳到下一个未访问 ID。这批 32 个种子一次性评分后，`results` 与 `frontier` 都有 32 个节点，游走正常进入展开阶段。

### 重开那一步的实际效果

第 4 步结束后 `frontier` 空了，但 `results` 只有 40 个候选、未达 64。`restarting = !results.empty() = true`，于是重新播种一批种子。新种子全部来自随机分支（提示已在第一轮取尽），但 `visited` 里已经有第一轮走过的上百个节点，所以新种子几乎必然落在图的新区域。新种子评分后进入 frontier，展开它们的邻居——这些邻居里若也有第一轮访问过的，同样被跳过。重开一次，`restarts` 加一，候选从 40 继续往上攒，直到达到 64 或再次饥饿。如果这张图其实是一个连通整体，那么第二批随机种子展开后通常会碰到第一批走过的区域，`visited` 命中率上升，候选很快攒满 64 并进入正常收敛；如果图被切成孤岛，第二批种子落在另一个岛上，会把那个岛的近邻补进候选，但两批之间没有图边可达——这时 `restarts` 会继续增加，直到候选终于攒满或所有岛都被采样过。两种情形在结果上都能返回 Top-k，区别全在 telemetry 的 `restarts` 里。

<figure class="wiki-viz" data-viz="usearch-seeding-restart-diff" data-kind="state-diff" data-title="重开与不重开时的已访问集合差异：补入新起点但保留旧标记"></figure>

## 关键取舍

**提示优先于随机，换来可控性也换来偏差。** 提示把起点钉在已知好节点上，适合连续查询复用上次结果；但如果提示本身偏离查询，游走先浪费几步在差的起点上。随机兜底缓解了这一点——提示用尽后仍按均匀抽样补种子。

**每线程种子而非全局随机源。** 换来零锁、可复现、易排查；代价是调用方必须自己保证种子不同，且随机序列质量取决于 `splitmix64_t` 的实现。源码选择把责任交给调用方，换来 context 完全没有共享状态。

**重开带记忆而非清空重来。** 保留 visited 让重开能探索新区域，代价是 visited 集合持续增长、哈希成本随游走上升。若图连通性差，重开会反复发生，visited 可能膨胀到覆盖大部分节点——这正是重开次数要被上报的原因。

**提示 key 按字节记命中，而非按节点记。** `hinted_held` 一个 key 一个字节，用来统计「哪些提示整个索引都找不到」；至于某个分片找到几个节点，交给 `hinted_ids` 与 `find_each`。两级标记让「提示没命中」与「命中但太多装不下」成为两种可区分的情形。

## 边界与常见误解

**误解一：以为 landmark 提示是查询必须返回的结果。** 不是。提示只排在 `hinted_ids` 前面、作为种子参与评分，之后照常按距离竞争与淘汰；收敛判据完全不看种子来自哪里。

**误解二：以为随机起点每次查询重新生成一个种子。** 种子在 `traversal_context` 构造时给定，之后同一 context 的游走共用同一个 `splitmix64_t`，序列持续推进。想让每次查询重新随机，调用方要重建 context 或换种子。

**误解三：以为 frontier 空就是「没找到，返回空」。** frontier 空先触发重开，只有候选已满或度量再也抽不出种子时才终止。返回空的是 `exhausted_k` 分支，与重开是两件事。

**误解四：以为重开会清空 visited 从零再走。** 不会。`sample_landmarks_` 只清 `staged_ids`，`visited`、`results`、`hinted_held` 全部保留。重开是带记忆的重新播种。

**误解五：以为 `hinted_held` 记录每个提示命中了几个节点。** 它每个 key 只有一个字节，取值是 0/1「是否被某分片持有」。命中的具体节点在 `hinted_ids` 里，数量受 reserve 容量约束。

**误解六：以为输入提示一定有效。** `dense/types.hpp` 的 `hints_refusal` 会在行数不等于查询数或某行计数超过矩阵宽度时返回配置/形状错误；分片检索里找不到的 key 则累计到 `missing_hints`。两种失败路径都存在。

**误解七：以为重开次数多了就是 bug。** 它是连通性信号，不是错误。孤岛图本来就靠重开覆盖多个片区，次数高只说明这张图的游走需要多次播种才能覆盖近邻。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/basic/ram_index.hpp` | `traversal_context` / `splitmix64_t` | 每线程随机源与种子缓冲 |
| `include/usearch/basic/ram_index.hpp` | `sample_landmarks_` | 提示优先、随机补齐、批量评分 |
| `include/usearch/basic/ram_index.hpp` | `search_around_` | 饥饿重开与 `restarts` 计数 |
| `include/usearch/basic/ram_index.hpp` | `stage_hints_` / `stage_seeds_` | key 解析成节点、去重补位 |
| `include/usearch/basic/ram_indexes.hpp` | `search_if` / `unseeded_t` | 分片提示与可选草图游走 |
| `include/usearch/dense/types.hpp` | `ranked_hints_view` / `hints_of` / `hints_refusal` | 提示矩阵与合法性检查 |
| `include/usearch/utilities/types.hpp` | `traversal_stats_t` | `restarts` / `missing_hints` 计数器 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`basic/ram_index.hpp` 中 `sample_landmarks_`、`stage_hints_` 与 `search_around_` 的原始实现。
- [USearch README](https://github.com/unum-cloud/usearch/blob/main/README.md)：随机游走起点与提示输入的用法说明。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：多重入口与随机起点对抗局部最优的背景。
- [SplitMix64 伪随机数生成器](https://prng.di.unimi.it/)：`splitmix64_t` 所用的整数混合器来源。

## 与主核 / AI 的关系

主核的查询执行同样面对「起点选择」与「执行路径统计」问题，但把执行状态做成了可查询关系而不是 per-call 计数器。对照这一页，五条工程启示：

1. **随机化要显式播种。** 每线程一个种子、context 自带生成器，比全局随机源更可复现、更易排查。给 agent 写并发抽样时，把种子作为显式输入。
2. **提示是优先级不是约束。** landmark 把节点排到种子队列前面，但不改变收敛判据。把「提示」与「必须满足」分开，才能让过滤与批算子的 fold 照常工作。
3. **饥饿要变成计数器。** frontier 空而候选未满时重开并记数，让孤岛图的行为可观测。执行路径的异常信号要能累加上报，而不是吞掉。
4. **重开保留记忆。** visited 不重置，重开才能探索新区域而非原地打转。带记忆的重试比从头再走更省算力。
5. **提示命中与形状错误分开报。** `missing_hints` 统计「找不到」， `hints_refusal` 拒绝「形状不对」——两种失败不同类，调用方需要的处理也不同。
