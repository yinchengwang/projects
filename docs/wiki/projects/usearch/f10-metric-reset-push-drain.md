---
project: usearch
feature: metric-reset-push-drain
title: 度量概念：reset、push、drain 三步一轮
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/basic/ram_index.hpp
    symbols: [metric_staging_t, a_metric, a_query, a_batched_metric, a_transparent_metric, is_transparent, unbounded_radius, score_queries, open_queries, drain_round, traversal_context, staged_ids, staged_distances, expand_frontier_, score_staged_, sample_landmarks_, computed_distances, round_radius_]
  - path: include/usearch/geospatial/ram_metric.hpp
    symbols: [init, staging_limit_, staged_count_, query_coordinates_, reset, push, drain, sqeuclideans3d]
  - path: include/usearch/basic/nvme_index.hpp
    symbols: [score_staged_by_, drain, refused_k, staged]
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [convert_to_distances, a_quads_kit, quads_compensated]
  - path: include/usearch/utilities/types.hpp
    symbols: [status_code_t, config_mismatch_k, traversal_stats_t]
---

# 度量概念：reset、push、drain 三步一轮

## 先讲个场景

想象一个距离函数很贵：它要把候选先搬到 GPU、或者先把一批字符串分词成整数、或者把一批地理坐标打包成 NumKong 的向量再一次性算平方距离。单个算一次不划算，凑够一批算才划算。可图游走天然是「一个一个邻居冒出来」的——先看当前节点的第一个邻居，再看第二个，谁也不知道这一轮会冒出多少。

如果距离接口是传统的 `distance(query, value)`，游走每冒出一个候选就调用一次，昂贵的批量准备完全无从下手；要么在库里硬编码「攒够 32 个再算」，把批量大小写死在图代码里。usearch 的做法是把度量定义成一个**有状态的 builder**：`reset(query)` 开一轮、`push(value)` 把候选塞进自己的暂存、`drain(distances, radius)` 把这一轮暂存的一次性结算。庫只认识这三个动词，不认识距离公式；批量大小、是否上传设备、是否预打包，全由度量自己决定。

更妙的是 `push` 会回答「暂存满了没有」。满了就返回 `refused_k`，游走立刻停下塞入、先调 `drain` 结算，再重新 `reset` 开下一轮继续塞。于是「批量大小由谁决定」这个问题有了干净的答案：由度量自己的暂存容量决定，图代码只需要尊重这个回答。这一页就把这三步的时序、接口分层、以及「满了就排空」的分叉讲清楚。

<figure class="wiki-viz" data-viz="usearch-metric-round-sequence" data-kind="sequence-diagram" data-title="一轮度量里 reset、push、drain 的调用时序"></figure>

## 一句话职责

`a_metric` 概念把任意距离实现收敛成 `reset(query)` / `push(value)` / `drain(distances, radius)` 三个无锁动词：`reset` 开一轮并保留可复用的查询准备，`push` 把候选塞进度量自持的暂存并回答是否满，`drain` 一次性结算暂存、按 push 顺序写距离并清空，使昂贵距离能把批量成本摊薄，而游走代码不必知道具体度量。

## 机制是什么

### 它解决什么

**让昂贵距离拥有自己的批量节奏。** 度量不再被逐个调用，而是自己掌管暂存：地理度量 `init(staging_limit)` 先按上限分配暂存，`push` 把候选的三个轴坐标写进 `staged_`，满 `staging_limit_` 就返回 `refused_k`，`drain` 一次 `sqeuclideans3d` 调用把整批算完。字符串度量把每个候选切成规范串再塞入，tiled 距离核把一批查询打包上传。批量大小不是库写死的，而是度量按自己的成本模型选的。

**让游走与度量彻底解耦。** `a_metric` 只要求三个表达式合法：`metric.reset(value)`、`metric.push(value)` 返回 `metric_staging_t`、`metric.drain(distances, radius)`。游走、选择器、扫描、refine 全都通过这三个动词与度量交互；换一个度量不用改任何图代码。`a_transparent_metric` 用一个嵌套类型标记 `is_transparent`，允许 `reset` 接受与存储值不同的查询形式（例如给 `std::string` 存的值传 `std::string_view`），`a_query` 概念据此放宽入口类型。

**让半径成为可选精度契约。** `drain(distances, radius)` 的 `radius` 不是摆设：距离在半径内必须精确，半径之外可以填任意大于半径的值，好让核算到「不可能再回来」时提前停。想要全部精确就传 `unbounded_radius<distance_t>()`，它在有无穷大时返回无穷大，否则返回类型最大值。这一约定把「早停优化」藏进度量内部，调用方只负责给出关心的阈值。

### 它不解决什么

它不规定距离公式、不规定暂存大小、也不规定并行方式；这些全是度量实现自己的事。它不保证 `push` 的顺序就是结果顺序之外的任何语义——`drain` 只承诺按 push 顺序写距离，一轮里的条目没有顺序含义，平局按节点 ID 打破。它不负责生命周期之外的引用：`push` 塞入的候选值引用只在本次 `drain` 返回前有效，度量不能把它们留到下一轮。它也不在锁内调用任何动词——三个动词都在「无锁持有」的前提下运行，所以一次耗时数毫秒的 `drain` 不会卡住其他线程；代价是度量自己若共享状态就得自行同步，通常的做法是每个线程自带一个度量实例。

### 上下游是谁

- **概念定义**：`include/usearch/basic/ram_index.hpp` 的 `a_metric` / `a_query` / `a_transparent_metric` / `a_batched_metric` 与枚举 `metric_staging_t`。
- **轮次驱动器**：`drain_round` 把暂存数写进距离缓冲、调 `drain` 并累加 `computed_distances`；`score_staged_` 按半径给新一批结算并交给 fold。
- **游走调用点**：`expand_frontier_` 在展开邻居时逐个 `push`，遇 `refused_k` 先 `score_staged_` 再 `reset`；`sample_landmarks_` / `scan_below_` 走同样的「reset—push—drain」循环。
- **批量变体**：`a_batched_metric` 允许 `reset(queries)` 一次准备多查询，`open_queries` / `score_queries` 为扫描路径提供两条重载。
- **具体实现样本**：`geospatial/ram_metric.hpp` 的 `init` / `reset` / `push` / `drain` 展示了一个自持暂存、一次 N×M 调用的实现；`dense/ram_metric.hpp` 的 `convert_to_distances` 则是「点积 + 通过函数」收尾的内核族。

<figure class="wiki-viz" data-viz="usearch-metric-layering" data-kind="arch-layers" data-title="度量概念与游走、选择器、扫描之间的接口分层"></figure>

## 数据结构长什么样

三个动词围着一个很小的状态机转。参与方与数据如下：

| 参与方 | 持有什么 | 与三步的关系 |
|---|---|---|
| 调用方/游走 | `traversal_context` 的 `staged_ids` / `staged_distances` | 负责什么时候 `reset`、塞哪些 ID、给哪个距离缓冲 `drain` |
| 度量实例 | 自有暂存（如 `staged_` / `staging_limit_` / `staged_count_`）、查询准备（如 `query_coordinates_`） | `reset` 开轮并清暂存；`push` 写入暂存并回报容量；`drain` 结算并清空 |
| 返回值 | `metric_staging_t` 枚举：`staged_k` / `refused_k` | 只有两个值，是容量回答，不是失败回答 |
| 半径 | `distance_t`，或 `unbounded_radius<distance_t>()` | `drain` 的精度契约：半径内精确，半径外可早停 |

`metric_staging_t` 定义为一个 `enum class : bool`，只有 `refused_k = false` 和 `staged_k = true`。它表达的是「这一轮还装得下吗」，不是「这个距离算得对吗」——这个区分很关键：`refused_k` 不是错误，游走遇到它的标准反应是排空再塞，而不是放弃查询。

```cpp
enum class metric_staging_t : bool {
    refused_k = false, // 暂存已满，先 drain 再塞
    staged_k = true,   // 已暂存，本轮 drain 会评分
};

template <typename metric_type_, typename value_type_, typename distance_type_>
concept a_metric = a_value<value_type_> && requires(
    metric_type_& metric, value_type_ const& value, distance_type_ radius, std::span<distance_type_> distances) {
    { metric.reset(value) } noexcept;
    { metric.push(value) } noexcept -> std::same_as<metric_staging_t>;
    { metric.drain(distances, radius) } noexcept;
};
```

### 两个「暂存」不是一回事

游走的 `traversal_context` 有自己的 `staged_ids` 与 `staged_distances`：前者是这一轮要评分的节点 ID 列表，后者是 `drain` 写入的距离缓冲。度量实例自己还可能有第二层暂存（地理度量的 `staged_` 坐标数组）。游走用 `staged_ids` 决定「塞谁」，度量用自有暂存决定「能不能塞、怎么批量算」；`drain` 把两者对接：距离写回 `staged_distances`，位置与 `staged_ids` 一一对应。两层暂存解耦的意义在于：游走只管候选集合的拓扑语义，度量只管计算批次的物理成本，任一侧替换实现都不影响另一侧。

### 透明的查询类型与批量准备

`a_transparent_metric` 让读者用 `std::string_view` 去查 `std::string` 存的值，只要度量的 `reset` 接受这个类型。`a_query` 概念据此把「查询形式」与「存储值类型」分开：两者相同自然可以，标了透明则允许任意 `reset` 接受的类型。`a_batched_metric` 再进一步：`reset(queries)` 一次准备多个查询，随后 `drain` 写出 `[queries, staged]` 的距离矩阵，第 q 个查询对第 r 个暂存项落在 `distances[q * staged + r]`。`open_queries` 用重载区分两者——普通度量什么也不做，批量度量一次性 `reset` 全部查询。这三个增强概念都是可选的，不满足就走 `a_metric` 的基础路径，图代码无需分支判断。

### 为什么三个动词都是无锁的

注释明确写「Every verb runs with no locks held」。这意味着 `drain` 可以耗时数毫秒而不阻塞别的线程，也意味着度量的暂存是调用方私有的。库因此采用「每线程一个度量实例 + 每线程一个 `traversal_context`」的模型：线程之间不共享度量状态，锁与原子只出现在索引侧（节点锁、水印），不出现在距离计算侧。代价是线程数乘以度量暂存的常驻内存，换来的是最慢的批量结算也不阻塞任何读者——对图游走这种延迟敏感的负载，这个交换几乎总是划算的。

## 怎么实现的

### 第一步：概念把接口钉成三行

`a_metric` 只用 requires 表达式检查三个调用是否合法且 `noexcept`，`push` 的返回类型必须是 `metric_staging_t`。它是「调用有效性检查」，不是继承——任何满足这三个表达式的类型都能当度量，包括一个只含指针与向量的小结构体。README 里的 `manhattan_metric_t` 就是这样一个度量：持有查询指针与暂存指针数组，`reset` 记录指针并清空，`push` 追加指针返回 `staged_k`，`drain` 逐个算曼哈顿距离。

### 第二步：reset 开轮，且可以重复开同一个查询

`reset` 的语义是「为某个查询开一轮评分」。游走在每一轮都会重新 `reset` 同一个查询——这不是浪费：一个做了查询准备的度量（比如把查询预打包或上传）会在查询没变时保留那份准备，只清候选暂存。地理度量 `reset(earth_fixed_t const&)` 记下查询、清空坐标数组、追加查询轴、把 `staged_count_` 归零；它还提供 `geodetic_t` 与观测位置的重载，转换一次后就走同一路径。

### 第三步：push 把候选塞入并回报容量

`push` 写进度量自持的暂存并回答 `staged_k` / `refused_k`。地理度量的实现很直白：`if (staged_count_ == staging_limit_) return refused_k`，否则把三个轴坐标写进 `staged_ + staged_count_ * 3` 并自增。暂存上限由 `init(staging_limit)` 在构造期定下，零上限会被 `config_mismatch_k` 拒绝。批量大小因此是度量的配置，而不是游走的常量。

### 第四步：满了就排空再继续——expand_frontier_ 的分叉

游走展开一个节点的前沿条目时，把过滤后的邻居逐个 `push`。一旦某个 `push` 返回 `refused_k`，游走调 `score_staged_` 结算已暂存的部分，然后 `metric.reset(query)` 开新一轮，再把刚才被拒的那个候选重新 `push`。若空暂存下 `push` 仍被拒，说明这个度量连一个候选都装不下，游走返回 `saturated_k` 并终止——这也是唯一把「拒收」当失败处理的场景。暂存中途填满时，前面的候选已经评分，后面的进入下一轮，整轮只在最后统一排名一次。

### 第五步：score_staged_ 把距离交给 fold

`score_staged_` 先算 `fresh_count = staged_count - scored_count`，把距离缓冲 resize 到暂存数，对 `[scored_count, staged_count)` 这段调 `drain`，半径取 `round_radius_(expansion_factor, stopping)`——停止候选集满了就用其中最远者的距离，否则用 `unbounded_radius`。`drain` 返回后累加 `computed_distances`，再把节点 ID 与距离切片交给 `fold.absorb`，由 fold 决定继续、满足还是收手。

### 第六步：半径把早停下沉到度量

`drain` 的半径契约让度量可以在「距离已超过半径」时填任意大于半径的值。dense 度量的 `convert_to_distances` 通过 `angular_from_dot` / `euclidean_from_dot` 等 through 函数从点积收尾；在这些 through 里，超过半径的候选可以停止精确计算。图代码只负责给半径，不知道哪一步被早停——这正是接口分层的收益。

### 第七步：drain_round 是扫描路径的薄包装

`drain_round(metric, staged_count, context, radius)` 把 `context.staged_distances` resize 到暂存数、调 `metric.drain`、累加 `computed_distances`。`sample_landmarks_` 与 `scan_below_` 都用它：先 `reset`，循环 `push` 直到满或无候选，再 `drain_round`，把结果交给 fold。三种调用场景共享同一个尾段，区别只在候选从哪来。

### 第八步：批量扫描的两条重载

`score_queries` 有两个重载：对普通度量，逐查询、逐轮地 `reset`—`push`—`drain`；对 `a_batched_metric`，`open_queries` 已在入口一次 `reset(queries)`，随后一轮 `push` 把候选塞满、`drain` 直接写出 `[queries, staged]` 矩阵，半径取所有查询阈值里最松的那个。两套重载让「多查询扫描」既兼容简单度量，也能吃满批量度量的吞吐。

### 第九步：暂存大小由度量决定，库只是尊重回答

如果度量把 `staging_limit_` 设为 4，游走每塞 4 个就排空一次；设为 1024，就攒一大批。库不会为了「方便」把 4 改成 32——`push` 的回答就是唯一权威。地理度量的 `init` 把这个上限与暂存数组一起分配，拒绝零上限，保证每个度量实例自洽。

### 第十步：引用有效性支撑无锁

三个动词都在无锁状态下运行，`push` 塞入的候选引用必须在 `drain` 返回前有效。库通过「发布后的值不可变」保证这一点：游走 `published_value_of(id)` 拿到的是已发布、不再改写的载荷引用，度量在下一轮 `reset` 前用完即可。若度量想把引用留到下一轮，就违背契约——这是文档明确划出的边界。

### 第十一步：为什么换度量不用改图代码

`expand_frontier_` / `sample_landmarks_` / `scan_below_` / `keep_diverse_t` 全都只调三个动词，没有一个提到具体距离公式。新增一种度量只要满足 `a_metric`，就能被这些路径直接使用；`a_transparent_metric` 与 `a_batched_metric` 是可选增强，不满足就走基础重载。接口越窄，图代码越稳定——这正是「度量概念」被抽成独立一页的原因。

<figure class="wiki-viz" data-viz="usearch-metric-refusal-flow" data-kind="flow-chart" data-title="暂存满时排空再塞入、空暂存拒收则终止的分叉"></figure>

## 一次操作里数据怎么变

以「一轮展开冒出 5 个邻居、度量暂存上限为 4」为例：

| 步 | 度量暂存 | 游走 `staged_ids` | 发生了什么 |
|---|---|---|---|
| 0 | 0/4 | 空 | `expand_frontier_` 调 `metric.reset(query)`，开一轮 |
| 1 | 1/4 | [n1] | `push(n1)` 返回 `staged_k`，ID 记入 staged_ids |
| 2 | 4/4 | [n1,n2,n3,n4] | 前四个候选都暂存成功 |
| 3 | 4/4（满） | 同上 | `push(n5)` 返回 `refused_k`，触发挥空分叉 |
| 4 | 4/4 → drain → 0 | 距离写入 staged_distances[0..3] | `score_staged_(...)` 以当前半径结算四个候选并交给 fold |
| 5 | 0/4 → 1/4 | [n5] | `metric.reset(query)` 开新一轮，`push(n5)` 成功 |
| 6 | 1/4 → drain → 0 | 距离写入 [0] | 轮末 `rank_round_` 再 `drain` 一次，把 n5 的距离交给 fold |

整轮只在最后统一排名一次；中间那次排空只是为了腾出暂存空间，不改变候选的处理顺序——`score_staged_` 结算的是 `[scored_count, staged_count)` 这段新候选，之前的轮次已经评分过，不会被重复计算。每个候选的距离只写一次，且写在与 `staged_ids` 相同的位置，fold 拿到的节点 ID 与距离因此始终对齐。若度量连一个候选都拒收（暂存上限为零被 `init` 拒绝，或实现恒返回 `refused_k`），第 5 步的 `push` 仍失败，游走返回 `saturated_k` 并停止——这是「度量配置不成立」而非「图走不下去」的信号，`computed_distances` 也不会把这次空转计入。

### 多查询扫描的一轮

若调用方传 8 个查询且度量满足 `a_batched_metric`，`open_queries` 一次 `reset(queries)` 准备全部查询，随后 `push` 把候选攒满一轮，`drain` 写出 `[8, staged]` 的距离矩阵，半径取 8 个阈值里最松的。对比普通度量要为每查询重复「reset—push—drain」，批量度量把准备成本摊到一次。

### 透明度带来的改写

若度量标记了 `is_transparent`，调用方可以把 `std::string_view` 直接传给 `reset`，库通过 `a_query` 概念允许这种查询形式，不必先构造一个完整的 `std::string`。这只是入口类型放宽，三个动词的时序完全不变——`push` 仍然按候选存储值调用，`drain` 仍然按 push 顺序写回距离。换句话说，透明性只改变「查询怎么进来」，不改变「一轮怎么走完」，因此图代码对它是无感的。

### 批量与逐查询的差异落在准备次数上

同样 8 个查询、每轮 16 个候选：逐查询度量要为每个查询各开一轮、各准备一次，重复 8 次 `reset`—`push`—`drain`；批量度量只在入口准备一次，一轮 `drain` 就写出 8×16 的距离矩阵。两者写回的距离在各自半径内都精确，差别只在准备成本被摊薄到什么程度——这正是「昂贵度量攒起来算」的全部意义。

## 关键取舍

**三动词 vs 单个 distance 函数。** builder 接口多了一次 `reset` 和一次状态管理，换来昂贵距离可以按自己的节奏批量化；单个函数更简单，但把批量策略写死在调用方，无法适配 GPU 上传、分词、打包等多样成本模型。

**度量自持暂存 vs 库统一暂存。** 度量自己管暂存使批量大小由实现决定，代价是每个度量要自己维护上限与清空逻辑；库统一暂存会让所有度量共享一个批量大小，简单但僵化。usearch 让游走的 `staged_ids` 与度量的自有暂存分工，前者管「塞谁」、后者管「怎么算」。

**半径可早停 vs 全精确。** 允许半径外填近似值让核算提前退出，代价是调用方必须传对半径；传 `unbounded_radius` 可换回全精确，但失去早停收益。这个取舍被收进 `drain` 的一个参数，而不是散落在各距离函数里。

**每线程度量 vs 共享度量。** 每线程一个实例让三个动词无需加锁，`drain` 可以慢而不阻塞别人；代价是线程数乘以度量暂存内存。对图索引来说，论文级别的批量收益远大于这点内存。

**容量回答用 bool 枚举 vs 异常/状态码。** `metric_staging_t` 只有两个值，把「暂存满了」表达成正常控制流分支；但若度量连一个候选都拒收，库仍用 `saturated_k` 报失败，避免无限的 reset-push 循环。

## 边界与常见误解

**误解一：以为 `refused_k` 是错误。** 不是。它只说「这一轮暂存满了」，游走的标准反应是 `drain` 后 `reset` 再塞；只有空暂存仍被拒才按 `saturated_k` 失败处理。

**误解二：以为 `reset` 每一轮都从头准备查询。** 不是。游走每轮都 `reset` 同一个查询，但支持查询准备的度量可以在查询未变时保留准备，只清候选暂存——这正是「重复 reset」的用意。

**误解三：以为 `drain` 半径只是优化提示，填错也无所谓。** 半径内的距离必须精确，半径外才可以任意大于阈值；把半径传错会改变结果的正确性契约。`unbounded_radius` 是「全精确」的显式选择。

**误解四：以为 `push` 的候选引用可以留到下一轮。** 不可以。引用只在本次 `drain` 返回前有效，库依赖「已发布载荷不可变」保证这点；度量若跨轮持有引用就违背契约。

**误解五：以为三个动词会在锁内调用。** 不会。它们都在无锁状态下运行；度量若自己共享状态必须自行同步，通常做法是每线程一个实例。

**误解六：以为所有度量都支持批量查询。** 不是。只有满足 `a_batched_metric`（`reset(queries)`）的度量才走批量扫描重载；普通度量由 `open_queries` 的空实现走逐查询循环。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/basic/ram_index.hpp` | `metric_staging_t` / `a_metric` / `a_query` | 三步接口与容量回答的概念定义 |
| `include/usearch/basic/ram_index.hpp` | `a_transparent_metric` / `is_transparent` / `a_batched_metric` | 透明查询与批量准备的可选增强 |
| `include/usearch/basic/ram_index.hpp` | `drain_round` / `score_staged_` / `round_radius_` | 一轮评分的薄包装与半径派发 |
| `include/usearch/basic/ram_index.hpp` | `expand_frontier_` / `sample_landmarks_` / `unbounded_radius` | 游走、landmark 与扫描的三步驱动 |
| `include/usearch/basic/ram_index.hpp` | `traversal_context` / `staged_ids` / `staged_distances` / `computed_distances` | 游走侧的候选与距离暂存 |
| `include/usearch/geospatial/ram_metric.hpp` | `init` / `staging_limit_` / `staged_count_` / `sqeuclideans3d` | 自持暂存、一次 N×M 结算的实现样本 |
| `include/usearch/basic/nvme_index.hpp` | `score_staged_by_` / `drain` / `refused_k` | NVMe 游走里的满暂存排空分叉 |
| `include/usearch/dense/ram_metric.hpp` | `convert_to_distances` / `a_quads_kit` | 点积收尾到各度量的通过函数 |
| `include/usearch/utilities/types.hpp` | `status_code_t` / `config_mismatch_k` / `traversal_stats_t` | 零暂存上限拒绝与统计计数 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`include/usearch/README.md` 的 Writing Metrics 一节给出 `manhattan_metric_t` 完整范例。
- [USearch README](https://github.com/unum-cloud/usearch/blob/main/README.md)：reset/push/drain 三动词与半径契约的官方说明。
- [C++ concepts 参考](https://en.cppreference.com/w/cpp/language/constraints)：`a_metric` 用的 requires 表达式与 `std::same_as` 返回类型约束。
- [NumKong 张量库](https://github.com/unum-cloud/numkong)：`nk_sqeuclideans3d` 等一批多候选距离核的定义处。

## 与主核 / AI 的关系

主核的执行器面对同样的问题——昂贵算子如何批量化、又不把批量策略写死在上层。对照这一页，五条工程启示：

1. **把昂贵算子做成 builder 而不是纯函数。** `reset/push/drain` 让实现自己决定批量节奏，调用方只管喂候选；SQL 聚合、批量向量评分都适用这个形状。
2. **容量回答是正常控制流。** `refused_k` 不是错误而是「先结算再继续」的信号，把背压表达成分支而非异常，热路径更可控。
3. **精度契约要参数化。** 半径内精确、半径外可早停，让优化下沉到算子内部而不污染调用方；全精确用显式哨兵表达。
4. **中间状态按线程隔离。** 每线程一份度量暂存让最慢的 `drain` 也不阻塞别人；这是无锁热路径的前提。
5. **接口越窄，上层越稳。** 游走、选择器、扫描只认三个动词，换距离不动图代码——执行器与算子之间应保持这种窄接口。
