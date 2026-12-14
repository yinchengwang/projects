---
project: diskann
feature: inner-product-occluding-prune
title: 内积度量下的遮挡剪枝变体：相似度倍数比较替代距离比值
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/config/mod.rs
    symbols: [PruneKind, TriangleInequality, Occluding, from_metric, update_occlude_factor, OCCLUDING_MASK]
  - path: diskann/src/graph/internal/prune.rs
    symbols: [robust_prune, update_occlude_factor, State, occlude_factor]
  - path: diskann-vector/src/distance/metric.rs
    symbols: [Metric, L2, Cosine, CosineNormalized, InnerProduct]
  - path: diskann-vector/src/distance/reference.rs
    symbols: [reference_innerproduct_f32_similarity, reference_cosine_f32_similarity, reference_cosine_normalized_f32_similarity, SimilarityScore]
  - path: diskann/src/graph/index.rs
    symbols: [occlude_list, prune_kind, alpha]
---

# 内积度量下的遮挡剪枝变体：相似度倍数比较替代距离比值

## 先讲个场景

RobustPrune 的核心是"遮挡判定"：候选 k 若已被某个入选邻居 j 代表，就淘汰它，把度数预算留给别的方向。在 L2 或余弦空间里这个判定写成距离比 `d(p,k)/d(j,k)`——若 j 离 k 比 p 离 k 还近，比率大于 alpha，就说明 k 已被 j 遮住。这是一套关于"距离"的直觉。

但内积（Inner Product）度量不是距离，是相似度。DiskANN3 把所有度量统一成"越小越好"的分数：内积相似度取负后返回，所以越相似的向量分数越负（`reference_innerproduct_f32_similarity` 返回 `-inner_product`）。在这种语义下，`d(p,k)/d(j,k)` 的比值公式不再适用——两个负分数的比值既不直观也不单调。源码为此准备了另一条规则 `PruneKind::Occluding`：若 j 与 k 的相似度比 p 与 k 的相似度好 alpha 倍（即 `distance_jk < alpha * distance_ik`，分数越负越好），就把 k 整个淘汰。

这一页讲清三件事：`PruneKind` 如何按度量自动选规则、两条判定公式在数学上各在比较什么、以及为什么余弦归一化后仍走距离比那条路。读完你应该能解释：为什么一份 `robust_prune` 主循环能同时服务两套规则、为什么内积场景更容易"剪过头"、以及 `OCCLUDING_MASK` 那个 0.01 的小常数是干什么的。

## 一句话职责

`PruneKind` 是度量驱动的剪枝策略枚举：`from_metric` 把 L2/余弦/归一化余弦映射到 `TriangleInequality`（距离比），把内积映射到 `Occluding`（相似度倍数）；`update_occlude_factor` 在同一份 RobustPrune 主循环里按策略执行对应公式。

## 机制是什么

### 一份主循环，两条判定公式

`robust_prune` 主循环在比较两个向量时，只调用一行 `prune_kind.update_occlude_factor(*neighbor_distance, distance, occlude_factor, current_alpha)`，然后把返回的遮挡因子与 `current_alpha` 比较——超过就淘汰。两条规则的差异被封装在这个方法内部，主循环完全不感知度量类型。这是整个过程能复用同一份代码的关键：**策略对象携带规则，算法只管调用**。

`PruneKind` 只有两个变体：`TriangleInequality` 与 `Occluding`。`Config` 持有选中的 `prune_kind`，`occlude_list` 从配置里取出来传给 `robust_prune`。选择发生在建图前——`Builder::new` 的文档明确警告"prune_kind 的选择依赖距离函数，选错会严重损害图质量，拿不准就用 `Metric` 的转换函数"。

### from_metric：按度量自动选边

`PruneKind::from_metric` 的匹配很干净：`Metric::L2`、`Metric::Cosine`、`Metric::CosineNormalized` → `TriangleInequality`；`Metric::InnerProduct` → `Occluding`。它同时实现了 `From<Metric> for PruneKind`，所以构建代码可以直接写 `PruneKind::from(metric)` 或 `metric.into()`。`pipnn/dataset.rs` 里也是用 `PruneKind::from_metric(self.0.metric())` 为建图配规则。测试 `test_prune_kind_conversion` 把四种度量的映射逐条断言，等于把"哪条度量走哪条规则"锁死。

这个映射是理解整页的第一把钥匙：三种度量共用距离比的一条路，只有内积走倍数比较那条路。余弦归一化尤其值得注意——它虽然本质是余弦，但向量在建索引前已被归一化，距离函数退化为内积的数学形式，源码仍把它归到 `TriangleInequality`，因为归一化后的分数仍满足"距离比"所需的几何性质。

<figure class="wiki-viz" data-viz="diskann-prunekind-route-flow" data-kind="flow-chart" data-title="按度量类型选择三角不等式规则或遮挡规则的分叉"></figure>

### TriangleInequality：距离比的单调最大值

这条规则的实现是：`if distance_jk == 0.0 { f32::MAX } else { current_factor.max(distance_ik / distance_jk) }`。它维护的是历史最大比率——对每个候选，扫描所有已选邻居，比率越大越说明"有邻居能代表它"，一旦比率超过 alpha 就淘汰。

两个细节。其一，`distance_jk == 0.0` 直接返回 `f32::MAX`，表示 j 与 k 重合，k 必被淘汰（除零保护兼语义正确）。其二，用 `current_factor.max(...)` 而非直接赋值，因为候选会被多个邻居检查，只要有一个比率越阈就出局——记录最大值让判定变成"最大值是否超过 alpha"，与主循环的早停逻辑天然契合。测试 `test_update_occlude_factor` 覆盖了"比率小于/等于/大于当前因子"三种情形，确认输出始终是最大值，且与 alpha 取值无关。

### Occluding：相似度倍数比较

这条规则的实现是：`if distance_jk < current_alpha * distance_ik { current_alpha + OCCLUDING_MASK } else { current_factor }`。注意这里的分数含义：内积相似度取负后越小越好，所以 `distance_jk < alpha * distance_ik` 意思是"j 与 k 的相似度比 p 与 k 好 alpha 倍"——j 离 k 更"近"（相似度更高、分数更负），于是 k 被淘汰。

触发后不返回真实的倍数，而是返回 `current_alpha + OCCLUDING_MASK`。`OCCLUDING_MASK = 0.01`，目的是产生一个"确定大于 current_alpha 的值"——主循环拿到因子后发现 `occlude_factor > current_alpha`，立即淘汰候选。为什么要加一个 mask 而不直接返回 `alpha`？因为判定条件是严格小于 `<`，而淘汰条件是 `>`；若触发时恰好返回 `current_alpha`，`>` 不成立，候选反而不会被淘汰。加 0.01 保证越过阈值，相当于一个微小的"淘汰哨兵值"。这是理解那个常数最关键的一点：它不是容差，是强制越阈的标记。

测试给的三个例子很精确：`update_occlude_factor(-3.0, -4.0, 0.0, 1.0)` → `1.0 + OCCLUDING_MASK`（j 的分数 -4 比 p 的 -3 更负、更好，淘汰）；`(-3.0, -3.0, 0.0, 1.0)` → `0.0`（相等不淘汰）；`(-2.0, -1.0, 0.0, 3.0)` → `0.0`（j 比 p 差，不淘汰）。倍数比较只在"邻居明显优于当前点"时触发。

### 为什么内积场景更容易剪过头

两条规则的淘汰条件的"严格程度"不同。

距离比那条，`d(p,k)/d(j,k)` 要超过 alpha 才淘汰。alpha 默认 1.2，意味着 j 必须比 p 离 k 近 1.2 倍以上才淘汰——门槛明确、数值稳定。

倍数那条，`distance_jk < alpha * distance_ik` 在分数为负数的语义下有个隐患：当 `distance_ik` 接近 0（p 与 k 相似度接近 0，分数接近 0）时，`alpha * distance_ik` 也接近 0，几乎任何负的 `distance_jk` 都满足"更负"条件，候选很容易被淘汰。也就是说，内积规则在"p 与 k 本来就不太相似"的区域特别激进——图会变稀。源码用渐近 alpha（f01/f02 讲过，α 从 1.0 逐步乘到目标值）缓解这个问题：小 alpha 时阈值松，与大 alpha 的稀疏化形成梯度，但相比距离比规则，内积路径整体上仍更容易剪过头。这个结论可以从公式直接推导；仓库没有给出专门的对比基准数据。

<figure class="wiki-viz" data-viz="diskann-ip-occlude-curves" data-kind="curve-plot" data-title="内积场景下遮挡阈值放宽时边数与召回的变化曲线"></figure>

### 主循环里的统一处理

`robust_prune` 内外两层循环对两条规则一视同仁：外层把 `current_alpha` 从 1.0 乘到目标 alpha（增量 `alpha.min(1.2)`），内层逐候选扫已选邻居，调 `update_occlude_factor` 更新遮挡因子，一旦 `> current_alpha` 就早停并记录淘汰。策略差异只体现在那一个方法里——这正是"策略模式"的价值：新增或修改某条度量规则，不必动主循环。

`occlude_list` 传给 `robust_prune` 的距离闭包是 `computer.evaluate_similarity((*neighbor).reborrow(), result.reborrow())`——它返回的是统一语义的相似度分数（越小越好）。无论底层是 L2 还是内积，交给剪枝的都是这一个分数；`PruneKind` 决定怎么解释这个分数。这条链把"距离函数"与"剪枝规则"解耦：距离函数负责产出可比较的分数，剪枝策略负责把分数变成淘汰判定。

## 数据结构长什么样

### PruneKind 枚举

`PruneKind` 定义在 `diskann/src/graph/config/mod.rs`，`#[derive(Clone, Copy, PartialEq, Debug)]`，两个无字段变体。它很轻，`Copy` 让主循环每次调用都能廉价传值。配套的 `OCCLUDING_MASK: f32 = 0.01` 是模块级常量，仅供 `Occluding` 分支使用。文档注释分两段详述两条规则：TriangleInequality 用于欧氏与余弦，比率越高越像"被遮住"；Occluding 用于内积，分数是负值，倍数比较越严格图越密（alpha 大时要求更苛刻，剔除更少，图更密）。

### Metric 枚举与四种度量

`diskann-vector/src/distance/metric.rs` 定义 `Metric`：`L2`（平方欧氏）、`InnerProduct`（内积）、`Cosine`（余弦相似度）、`CosineNormalized`（归一化余弦）。四种都实现 `FromStr` / `Display` 与 `TryFrom<i32>`，字符串形式分别是 `l2`、`innerproduct`、`cosine`、`cosinenormalized`。剪枝只关心"哪条规则"，不关心具体是哪种距离函数——所以四种度量被压成两条规则。

### 统一分数类型 SimilarityScore

距离函数返回 `SimilarityScore<f32>`，源码里"越小越相似"。内积的参考实现 `reference_innerproduct_f32_similarity` 返回 `SimilarityScore::new(-inner_product)`——把通常"越大越好"的内积取负，塞进统一语义。余弦的参考实现返回 `1.0 - cosine_similarity`，同样转成"越小越好"。`CosineNormalized` 的参考实现直接算归一化后的点积再 `1.0 - ...`。这些转换让剪枝主循环只看到一种分数语义，`PruneKind` 再按度量解释它。

### Config 里的 prune_kind 字段

`Config` 持有 `prune_kind: PruneKind`，由 `Builder` 的同名字段供给。`Builder::new` 要求显式传 `PruneKind`（文档建议用 `Metric.into()` 自动转换），`try_from_builder` 把它原样写进 Config，Accessor `prune_kind()` 返回它。`occlude_list` 在调用 `robust_prune` 时传入 `self.config.prune_kind()`。这条链说明规则选择是构建期决策——一次建图全程用同一条规则，不会在插入中途切换。

### 两条规则的数学对照

把 `update_occlude_factor(distance_ik, distance_jk, current_factor, current_alpha)` 的两个分支并排放，差异一目了然：

| 方面 | TriangleInequality | Occluding |
|---|---|---|
| 适用度量 | L2 / Cosine / CosineNormalized | InnerProduct |
| 分数语义 | 非负距离，小=近 | 负相似度，小=近 |
| 比较式 | `max(current, distance_ik / distance_jk)` | `distance_jk < alpha * distance_ik` 则淘汰 |
| 零值处理 | `distance_jk == 0.0` → `f32::MAX` | 无特殊处理 |
| 返回值 | 历史最大比率 | `alpha + OCCLUDING_MASK` 或原因子 |
| 与 alpha 关系 | 比率 > alpha 淘汰 | 倍数成立即淘汰，与 alpha 同向 |

两条规则都以"返回超过 current_alpha 的因子"作为淘汰信号，都以"保持原因子"作为放行信号——这正是它们能塞进同一个主循环的原因。差异只在"怎么算出这个因子"，而主循环从不去解释因子的数值含义，只做一次 `>` 比较。这种"策略把差异收敛到统一信号"的设计，是把同一算法复用到多种度量的关键。

### 渐近 alpha 的乘性推进

主循环外层用 `current_alpha = (current_alpha * increment_factor).min(alpha)` 从 1.0 推进，增量 `increment_factor = alpha.min(1.2)`。这个推进对两条规则共用：距离比路径随 alpha 升高放宽比率门槛，内积路径随 alpha 升高收紧"邻居必须好多少倍"的要求——方向一致，都是让图变密。规则选择的差异因此只体现在"给定 alpha 时图有多密"，不改变"alpha 越大越密"这个总体趋势。这也是为什么调参者常误以为两种度量可以共用同一组 alpha 值：趋势相同，绝对密度却不同。

## 怎么实现的

### 第一步：建图前按度量确定规则

用户配置里写度量（如 `SimilarityMeasure::InnerProduct`），构建代码转成 `diskann_vector::distance::Metric`，再通过 `PruneKind::from_metric(metric)` 或 `metric.into()` 得到规则。`test_prune_kind_conversion` 把四种映射逐条断言：L2/Cosine/CosineNormalized → TriangleInequality，InnerProduct → Occluding。这一步在建图开始前完成，规则随 `Config` 一路传到 `occlude_list`。

### 第二步：距离函数产出统一分数

`occlude_list` 的闭包调 `computer.evaluate_similarity(...)`，底层按 provider 与量化类型分派到对应的距离函数。内积路径返回负内积，余弦路径返回 `1 - cos`，L2 路径返回平方距离——但无论哪条，主循环拿到的都是 `f32` 分数，语义统一为"小=近"。这一步把"度量的多样性"收敛成"分数的单一语义"。

### 第三步：主循环调策略更新遮挡因子

对每个候选 i，主循环从 `states[i]` 取出 `occlude_factor` 与 `last_checked`，从 `last_checked` 续扫已选邻居 j；每比一个 j，就调 `prune_kind.update_occlude_factor(neighbor_distance, distance, occlude_factor, current_alpha)`。这里 `distance_ik` 是"候选到源点 p 的分数"，`distance_jk` 是"候选到已选邻居 j 的分数"。两条规则对这两个数做不同运算，但接口一致。

### 第四步：TriangleInequality 分支的具体动作

`current_factor.max(distance_ik / distance_jk)` 累积最大比率。若 j 与 k 距离为 0（完全重合），直接 `f32::MAX` 淘汰。比率若超过 `current_alpha`，主循环 `break` 早停并把候选排除。这个公式在几何上的含义是"j 比 p 更靠近 k 多少倍"——比率越大越该淘汰。

### 第五步：Occluding 分支的具体动作

先比较 `distance_jk < current_alpha * distance_ik`。由于内积分数为负，"j 的分数更小"意味着"j 与 k 更相似"。若 j 比 p 好 alpha 倍，就返回 `current_alpha + OCCLUDING_MASK`，确保主循环的 `occlude_factor > current_alpha` 成立、候选被淘汰。若不成立，保持 `current_factor` 不变，继续检查下一个已选邻居。测试覆盖了"更优/相等/更差"三种比较，锁住严格小于的边界。

### 第六步：渐近 alpha 与两条规则的配合

主循环外层从 1.0 开始，每轮 `current_alpha = (current_alpha * increment_factor).min(alpha)`，增量是 `alpha.min(1.2)`。对 TriangleInequality，alpha 变大让比率门槛升高，更多候选入选，图变密；对 Occluding，alpha 变大让倍数要求更苛刻（j 要更好更多倍才淘汰），同样让更多候选入选、图变密。两条规则对 alpha 的响应方向一致——alpha 越大图越密——但达到同一密度的阈值不同，这正是调参时不能把内积与 L2 的 alpha 当同一个旋钮用的原因。

### 第七步：余弦归一化的特殊位置

`CosineNormalized` 在 `PruneKind` 映射里走 TriangleInequality，但它的距离函数（见 `reference_cosine_normalized_f32_similarity`）算的是归一化后向量的点积再取 `1.0 - ...`。归一化把向量长度统一，余弦相似度退化成点积的形式，但值域仍在 `[0, 2]`（`1 - cos`），满足距离比公式所需的非负性与几何意义。源码因此没有为它单独开一条规则——归一化改变的是"分数怎么算"，没改变"用距离比判定剪枝"这件事。这是矩阵图要展示的核心：四种度量、两条规则，归一化落在距离比那一侧。

<figure class="wiki-viz" data-viz="diskann-prunekind-metric-matrix" data-kind="matrix-grid" data-title="四种度量与两条剪枝规则的对应矩阵"></figure>

## 一次操作里数据怎么变

拿三个向量 p（源点）、k（候选）、j（已选邻居），分数语义"越小越好"，看两条规则在同一组数上的不同判定。

| 场景 | `distance_ik` | `distance_jk` | current_alpha | TriangleInequality | Occluding |
|---|---|---|---|---|---|
| j 与 k 重合 | 2.0 | 0.0 | 1.2 | `f32::MAX`（淘汰） | 不触发（0 < 2.4 触发，但语义是 j 更优，淘汰） |
| 距离比超阈 | 2.0 | 1.0 | 1.2 | 2.0 > 1.2 → 淘汰 | `1.0 < 1.2*2.0=2.4` → 淘汰 |
| 比值恰为阈值 | 2.0 | 1.667 | 1.2 | 1.2 不 > 1.2 → 保留 | `1.667 < 2.4` → 淘汰 |
| 邻居更差 | 2.0 | 3.0 | 1.2 | 0.667 → 保留 | `3.0 < 2.4` 假 → 保留 |
| 分数接近 0 | -0.01 | -0.5 | 1.2 | 比值 0.02 → 保留 | `-0.5 < -0.012` → 淘汰（激进） |

最后一行是内积路径"更容易剪过头"的直观来源：当 p 与 k 几乎不相似（分数接近 0）时，`alpha * distance_ik` 也接近 0，一个 moderately 负的 `distance_jk` 就触发淘汰。距离比规则在同组数上比值只有 0.02，远不达阈值，候选被保留。两条规则对"边缘区域"的判定分歧巨大。

### OCCLUDING_MASK 的作用链

触发时返回 `current_alpha + 0.01`。主循环随后检查 `occlude_factor > current_alpha`——`1.21 > 1.2` 成立，候选被写入 `f32::MAX` 等效的永久排除状态。若少了这个 mask，返回恰好 `current_alpha`，`>` 不成立，候选会被错误保留。测试里 `update_occlude_factor(-3.0, -4.0, 0.0, 1.0) == 1.0 + OCCLUDING_MASK` 正是把这条行为固定下来。

### 从分数到最终图

无论走哪条规则，淘汰的候选都不会写进邻接表；通过的候选由 `states[found].neighbor` 记录位置，最后映射回池中的图 ID。规则差异只影响"哪些候选被淘汰"，进而影响图的稀疏程度与搜索路径。内积路径因淘汰更激进，图更稀——搜索时可选方向更少，对起点与 l 更敏感。这就是为什么 f09 讲起点质量、f03 讲 l_build 时都强调"参数联动"：内积场景把这些旋钮的敏感度又放大了一档。

### 一个完整的内积剪枝判定实例

取一个内积场景的候选池：源点 p 到候选 k 的分数 `distance_ik = -0.02`（几乎不相似），已选邻居 j 到 k 的分数 `distance_jk = -0.5`（相当相似），当前 alpha = 1.2。Occluding 分支算 `alpha * distance_ik = 1.2 * (-0.02) = -0.024`，再判 `-0.5 < -0.024`——成立，说明 j 对 k 的相似度远好于 p，k 被淘汰，返回 `1.2 + 0.01 = 1.21`。主循环看到 `1.21 > 1.2`，把 k 标成永久排除。

若换成距离比分支（L2 场景，同样的正数分数 0.02 与 0.5），算 `0.02 / 0.5 = 0.04`，远小于 1.2，k 被保留。同一组"相对关系"的数字，两条规则给出完全相反的判定——不是哪条规则错了，而是它们各自针对不同的分数语义：距离比在正数域比较"谁离 k 更近"，倍数比较在负数域比较"谁与 k 更相似"。这个实例把"为什么内积不能用距离比"讲得最直白：把负数塞进 `distance_ik / distance_jk`，`(-0.02)/(-0.5)=0.04` 看着像"不遮挡"，但两个负分数的比值在几何上没有"谁代表谁"的含义，剪枝会失效。

### 规则影响的是图的稀疏度，不是搜索算法

`robust_prune` 之上的搜索（Knn、Range、Filtered 等）完全不感知 `PruneKind`——它们只看到一张稀疏度不同的图。内积剪枝图更稀，意味着每次 `expand_beam` 能展开的邻居更少，搜索更容易被局部结构困住，对 l_build 与起点更敏感。这条因果链把 f09（起点）、f11（剪枝规则）、f03（l_build）串成一条线：起点决定起跑线，剪枝规则决定图有多密，l 决定探索窗口——三者共同决定内积场景的召回与延迟。

## 关键取舍

### 取舍一：内积专用规则 vs 强行套距离比

为内积单独开一条规则，换来语义正确的剪枝判定；代价是维护两套公式与一个 mask 常数。若强行把内积分数塞进距离比公式，负分数的比值没有几何意义，剪枝会变得不可解释。源码选择多一条分支，而不是削足适履。

### 取舍二：倍数比较 vs 差值比较

内积规则用 `distance_jk < alpha * distance_ik`（倍数）而非 `distance_jk < distance_ik + delta`（差值）。倍数比较与 alpha 的乘法语义一致（alpha 本身就是倍率旋钮），在相似度尺度变化时仍保持相对关系；差值比较对绝对尺度敏感，不同数据集的分数范围不同，delta 难以通用。

### 取舍三：OCCLUDING_MASK 的哨兵值 vs 真实倍数

返回 `alpha + 0.01` 而非真实倍数，是为了复用主循环现有的 `> alpha` 判定——不改主循环就能让 Occluding 规则工作。代价是遮挡因子不再表达真实比值，但主循环本来就只用"是否越阈"这一个布尔结果，真实值没有被用到。这是一个用"语义简化"换"代码复用"的选择。

### 取舍四：余弦归一化仍走距离比 vs 为新度量开规则

`CosineNormalized` 数学上接近内积，但归一化后的分数仍满足距离比的性质，源码把它留在 TriangleInequality 一侧。这避免了为"内积的一个特例"再开第三条规则——规则数量保持在最小的两条。前提是用户真的做了归一化；若把未归一化的内积数据标成 CosineNormalized，距离比公式会失效——这正是 `Builder` 文档警告"选错规则严重损害图质量"的具体情形。

## 边界与常见误解

**误解一：以为内积越大越好，所以剪枝直接用原值。** 不是。DiskANN3 把内积相似度取负（`reference_innerproduct_f32_similarity`），统一成"越小越相似"，剪枝规则在这个语义上工作。

**误解二：以为 Occluding 返回真实遮挡倍数。** 不是。触发时返回 `current_alpha + OCCLUDING_MASK`，只是强制越阈的哨兵值；主循环只关心是否 `> alpha`。

**误解三：以为余弦归一化应该走 Occluding。** 不走。`from_metric` 把 `CosineNormalized` 映射到 `TriangleInequality`——归一化改变分数的计算方式，没改变剪枝规则。

**误解四：以为两条规则对 alpha 的响应方向相反。** 相同。alpha 越大，两条规则都让更多候选入选、图更密；只是达到同一密度所需的具体 alpha 值不同。

**误解五：以为内积规则在分数接近 0 时更保守。** 相反，更激进。`distance_ik` 接近 0 时 `alpha * distance_ik` 也接近 0，几乎任何负值都触发淘汰——这是内积场景容易剪过头的根源。

**误解六：以为主循环要为两条规则写两份。** 不。`robust_prune` 只调 `update_occlude_factor`，策略差异全在方法里。主循环、状态跟踪、早停逻辑完全共用。

**误解七：以为 `distance_jk == 0.0` 对内积也触发特殊处理。** 不。除零保护只在 TriangleInequality 分支里；Occluding 分支没有零值判断，直接走倍数比较。

**误解八：以为规则可以在插入中途切换。** 不能。`prune_kind` 是 `Config` 的字段，建图期固定，全程不变。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann/src/graph/config/mod.rs` | `PruneKind` / `OCCLUDING_MASK` | 两条规则枚举与越阈哨兵常数 |
| `diskann/src/graph/config/mod.rs` | `from_metric` / `update_occlude_factor` | 度量到规则的映射、两条判定公式 |
| `diskann/src/graph/internal/prune.rs` | `robust_prune` / `State` / `occlude_factor` | 共用主循环，策略方法接入 |
| `diskann-vector/src/distance/metric.rs` | `Metric` / `L2` / `Cosine` / `CosineNormalized` / `InnerProduct` | 四种度量，映射到两条规则 |
| `diskann-vector/src/distance/reference.rs` | `reference_innerproduct_f32_similarity` / `reference_cosine_f32_similarity` / `SimilarityScore` | 统一"越小越相似"分数语义 |
| `diskann/src/graph/index.rs` | `occlude_list` / `prune_kind` / `alpha` | 把配置规则传入剪枝，统一分数闭包 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：`graph/config/mod.rs` 的 `PruneKind` 与 `diskann-vector/src/distance/` 的度量实现，本页全部符号出处。
- [DiskANN 论文（NeurIPS 2019）](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)：Vamana 遮挡剪枝与 alpha 参数的原始论述。
- [内积与余弦相似度关系](https://en.wikipedia.org/wiki/Cosine_similarity)：归一化后内积等价于余弦的数学背景，解释 `CosineNormalized` 为何仍走距离比。

## 与主核 / AI 的关系

内积剪枝变体给出一个很实用的工程原则，在主核与 agent 系统里反复出现。

其一，**统一接口承载多样语义，但要显式标注解释方式**。`robust_prune` 只认"越小越好的分数"，`PruneKind` 负责解释这个分数。主核的索引比较器、执行器的排序键也是同一道理——先把异构的度量收敛成统一可比较的量，再让策略对象决定如何解释。agent 做多源检索融合时，各源的打分尺度不同，必须先归一到统一语义再融合，且把"怎么解释"做成可配置策略，而不是散落 if-else。

其二，**一个常数可能是语义标记而非数值参数**。`OCCLUDING_MASK = 0.01` 看着像容差，实际是"强制越阈"的哨兵——返回 `alpha + 0.01` 只为让主循环的 `>` 成立。读源码时，遇到这种"小常数"要追它流到哪个判断，别想当然当容差或平滑项。主核与 agent 代码里类似的 epsilon、mask 很多，区分"数值精度用途"与"控制流标记用途"是代码审查的基本功。

其三，**同一旋钮在不同语义下敏感度不同**。alpha 在 L2 与内积下都调"图密度"，但内积路径的淘汰更激进，达到同等密度需要更谨慎的取值。把 agent 的多后端检索参数混成一个"召回旋钮"，会在切换度量时悄悄改变行为——参数必须与语义绑定，配置来源与生效值要可查。这正是主核 `pg_settings.source` 那套"当前值来自哪里"的observation面在向量索引里的对应缺口：DiskANN 的规则选择藏在 `Config` 里，没有系统视图能查"这张图用的是哪条剪枝规则、为什么"。
