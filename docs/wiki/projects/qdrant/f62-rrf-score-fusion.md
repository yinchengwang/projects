---
project: qdrant
feature: rrf-score-fusion
title: 混合检索融合：rrf_scoring 与 score_fusion
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/common/reciprocal_rank_fusion.rs
    symbols: [rrf_scoring, DEFAULT_RRF_K, position_score]
  - path: lib/segment/src/common/score_fusion.rs
    symbols: [ScoreFusion, score_fusion, dbsf_weighted, distr_norm, min_max_norm, welfords_mean_variance]
  - path: lib/collection/src/collection/query.rs
    symbols: [FusionInternal, rrf_scoring, score_fusion]
  - path: lib/shard/src/query/mod.rs
    symbols: [FusionInternal]
  - path: lib/shard/src/query/validation.rs
    symbols: [validate_fusion, validate_weights_len]
  - path: lib/api/src/rest/schema.rs
    symbols: [Fusion, Rrf, Dbsf]
---

# 混合检索融合：rrf_scoring 与 score_fusion

## 先讲个场景

一个检索请求同时发出两路子查询：一路用稠密向量在 HNSW 图里找语义相近的点，一路用 BM25 稀疏向量在倒排表里找关键词命中的点。两路各自返回一组按自己分数排好序的结果。问题来了：稠密那路给的是余弦相似度，范围大致在 0 到 1；稀疏那路给的是 BM25 分，可能上不封顶。把两个数字直接相加？量纲都不一样，相加毫无意义。按各自的分数阈值卡？阈值也不可比。

qdrant 在这个位置提供两种融合器，都不要求两路分数可比。`rrf_scoring` 干脆无视分数值，只看每个点在各路结果里的名次，把名次变成倒数秩累加；`score_fusion` 则先把每一路内部的分数做分布归一化，压到同一尺度，再乘权重求和。前者不需要学任何参数，后者能利用分数本身的强弱。开发者在请求里写 `"fusion": "rrf"` 或 `"fusion": "dbsf"`，融合发生在集合层，把多路中间结果变成用户看到的那一份最终结果。

理解这一页要抓住四件事：名次怎么变成可加的数、分数怎么归一化到同尺度、权重与校验怎么约束多路输入、以及融合为什么必须放在集合层而不是分片层。这四件事合起来，就是"两路各自检索、一份统一结果"的全部秘密。

## 一句话职责

把多路 prefetch 的中间结果合成一份有序结果：RRF 按名次取倒数秩累加、不看分数，DBSF 先把每路分数按分布归一化再加权求和，两者都在集合层执行并输出统一排序的 `ScoredPoint` 列表。

## 机制是什么

### RRF 只看名次，不看分数

`rrf_scoring` 接收 `Vec<Vec<ScoredPoint>>`——每一路 prefetch 一组已排好序的点——加上一个 `k` 参数和可选权重。源码注释写得很直白："The input scores are irrelevant, only the order matters." 遍历每一路时，对每个位置 `pos` 调用 `position_score(pos, k, weight)` 算出一个贡献分：

```rust
fn position_score(position: usize, k: usize, weight: f32) -> f32 {
    if weight <= 0.0 {
        return 0.0;
    }
    1.0 / ((position + 1) as f32 / weight + k as f32 - 1.0)
}
```

默认权重 1.0 时公式化简为经典的 `1.0 / (position + k)`。这里 `position + 1` 是因为代码按下标从 0 枚举，而 RRF 公式传统上从 1 开始计数。`DEFAULT_RRF_K = 2`，源码注释称它"Mitigates the impact of high rankings by outlier systems"——k 越大，头部名次的贡献被压得越平，某一路把某个点排第一就不再有压倒性优势。

权重不是简单的乘数，而是"压缩或拉伸名次轴"：`weight = 3.0` 相当于把位置除以 3，第 2 名的贡献等同于权重 1.0 时的第 0 名。注释给了一个直观解释——3:1 的权重比意味着"第一路每 3 条结果，才轮到第二路 1 条"。所以权重为 0 或负数时贡献直接为 0（负数权重在校验层是允许的，用来主动压低某一路）。

### 累加与排序：同名次点合并分数

融合的核心是一个 `AHashMap<ExtendedPointId, ScoredPoint>`：用点 ID 作键，第一次遇到某个点就把它的 `score` 设成这一路的倒数秩贡献；再遇到就把贡献加到已有分数上。一个点被越多路排在靠前位置，累加分越高。最后把 map 里的值收集成向量，按分数降序 `sort_unstable_by` 排序。源码注释明确"Does not break ties"——同分点的相对顺序不保证稳定。

这里有个关键细节：累加时保留的是**第一次**插入的那个 `ScoredPoint` 结构体，只改它的 `score` 字段。也就是说 payload、vector 这些字段来自第一个命中该点的那一路，不会从其他路合并。两路都返回同一个点时，元数据取先到的那份。

<figure class="wiki-viz" data-viz="qdrant-rrf-fusion-rank-accumulate" data-kind="step-machine" data-title="多路名次表转倒数秩累加的融合推进"></figure>

### DBSF 先归一化再加权求和

`score_fusion` 走的是另一条路。它的参数结构 `ScoreFusion` 有四个字段：`method`（当前只有 `Aggregation::Sum`）、`norm`（`Normalization::MinMax` 或 `Normalization::Distr`）、`weights`（每路一个乘数）、`order`（`Order::LargeBetter` 或 `Order::SmallBetter`）。`ScoreFusion::dbsf_weighted(weights)` 是构建入口，固定为 `Sum + Distr + LargeBetter`——这就是"Distribution-Based Score Fusion"的全部配置。

处理流程是一条迭代器流水线：先对每一路调用归一化函数，把这一路的分数压到 0 到 1；再 `zip(weights)` 给每路的每个点分数乘上对应权重（没有对应权重的路用 1.0 填充）；再用 `fold` 按点 ID 去重并累加；最后按 order 排序返回。与 RRF 一样，同 ID 的点分数相加、元数据保留首次插入的那份。

### 分布归一化为什么用三倍标准差

`distr_norm` 是 DBSF 的关键。它先用 Welford 方法（`welfords_mean_variance`）一趟算出这一路分数的均值和样本方差，再取 `min = mean - 3.0 * std_dev`、`max = mean + 3.0 * std_dev` 作为归一化区间，交给 `norm` 把每个分数压成 `(score - min) / (max - min)`。如果 `min == max`（方差为 0），所有点分数统一置 0.5，避免除零。

选三倍标准差而不是最大最小值，是为了抗离群点：BM25 分里偶尔有一个词把某篇文档顶到极高值，用最大值做上界会把其余所有点压到接近 0；用均值加三倍标准差做上界，离群点被截断到 1，其余点仍保留可分辨的差距。`min_max_norm` 作为另一种归一化实现也在同一文件里，但 DBSF 的路径固定走 `distr_norm`。

<figure class="wiki-viz" data-viz="qdrant-rrf-fusion-decay-curve" data-kind="curve-plot" data-title="名次靠后时RRF贡献快速衰减曲线图"></figure>

### 融合发生在集合层

`planned_query.rs` 里的 `RescoreStages` 把重打分分两级：`shard_level` 用于分数与点无关的变换，`collection_level` 用于分数相互依赖的变换——源码注释直接点名 "like in Fusion"。原因很朴素：分片只知道本地候选，只有集合层才拿到所有分片的中间结果，才能跨分片按名次或分布归一化融合。`collection/query.rs` 里融合是在 `resolve_collection_level` 阶段分派的，而 `local_shard/query.rs` 里也有同样的分派——分片各做各的融合准备，但全局融合以集合层结果为准。

### 参数从 REST 到内部枚举

用户写的 `"fusion": {"type": "rrf", "k": 2, "weights": [...]}` 由 `api/src/rest/schema.rs` 的 `Fusion`、`Rrf`、`Dbsf` 三个类型承接，再经 `shard/src/query/conversions.rs` 转成内部 `FusionInternal::Rrf { k, weights }` 或 `FusionInternal::Dbsf { weights }`。`k` 缺省填 `DEFAULT_RRF_K`。校验在 `shard/src/query/validation.rs` 的 `validate_fusion`：权重个数必须等于 prefetch 路数（`validate_weights_len`），RRF 允许负权重（压低某路），DBSF 额外要求权重非负且有限。

<figure class="wiki-viz" data-viz="qdrant-rrf-fusion-normalize-gate" data-kind="flow-chart" data-title="量纲不同需先归一再加权的分叉判定图"></figure>

## 数据结构长什么样

### FusionInternal 两个变体

`lib/shard/src/query/mod.rs` 里的内部枚举只有两个变体：

```rust
pub enum FusionInternal {
    Rrf {
        k: usize,
        weights: Option<Vec<OrderedFloat<f32>>>,
    },
    Dbsf {
        weights: Option<Vec<OrderedFloat<f32>>>,
    },
}
```

权重用 `OrderedFloat<f32>` 包装，让整个枚举可以派生 `Hash` 和 `Eq`——查询计划需要可哈希。`Option` 表示未提供权重时所有路等权。

### ScoreFusion 四个字段

```rust
pub struct ScoreFusion {
    pub method: Aggregation,
    pub norm: Normalization,
    pub weights: Vec<f32>,
    pub order: Order,
}
```

`Aggregation` 当前只有 `Sum` 一个变体，`Normalization` 有 `MinMax` 和 `Distr` 两个，`Order` 来自 segment 的 types 模块。`dbsf()` 是空权重版本的快捷构造，`dbsf_weighted(weights)` 带每路乘数。结构上它是"策略对象"——把聚合方式、归一化方式、权重、排序方向打包成一个参数传给 `score_fusion` 函数。

### 两路输入与一路输出

| 环节 | 形态 | 关键字段 |
|---|---|---|
| 输入 | `Vec<Vec<ScoredPoint>>` | 每路内部已按各自分数排好序 |
| RRF 中间 | `AHashMap<ExtendedPointId, ScoredPoint>` | 点 ID 到累加分的映射 |
| DBSF 中间 | `AHashMap<PointIdType, ScoredPoint>` | 归一化并加权后的点映射 |
| 输出 | `Vec<ScoredPoint>` | 按融合分降序排列 |

注意两个 map 的键类型略有不同：RRF 用 `ExtendedPointId`（支持字符串 ID），DBSF 用 `PointIdType`。这是历史演进留下的差异，不影响使用——对数字 ID 的集合两者等价。这两个哈希表都由 `ahash` 提供——它在 Rust 里以速度快、对哈希洪水不敏感著称，适合查询热路径上按点 ID 的高频查找与累加。

### 倒数秩贡献的精确数值表

把默认参数 `k = 2` 的前几名贡献列出来，能直观看到衰减速度：

| 名次 | 贡献 = 1/(pos+1+k-1) | 说明 |
|---|---|---|
| 0 | 1/2 = 0.500 | 第一名，贡献最大 |
| 1 | 1/3 ≈ 0.333 | 掉 0.167 |
| 2 | 1/4 = 0.250 | 掉 0.083 |
| 3 | 1/5 = 0.200 | 掉 0.050 |
| 9 | 1/11 ≈ 0.091 | 已不足头名的五分之一 |

头部三名与长尾之间差了五倍以上，这正是 RRF 对长尾容忍的量化依据：一个点就算在某路排到很后面，累加进来的贡献也几乎不改变它在融合排序里的位置。反过来，一个点若在多路都排前三，累加分会迅速拉开与其余点的距离——这就是"多路共识"在分数上的体现。

### 权重在结构里的形态

两处权重的关键差异也写在结构上：`FusionInternal` 里的权重是 `Option<Vec<OrderedFloat<f32>>>`，缺省表示等权；`ScoreFusion` 里的权重是 `Vec<f32>`，且 `dbsf_weighted` 在末尾用 `iter::repeat(1.0)` 补齐短权重列表——调用方可以只给前几路指定权重，后面的路自动取 1.0。内部枚举用 `Option` 是为了让查询计划可哈希、可缓存（缺省值参与 Hash），策略对象用 `Vec` 是为了流水线里 zip 时无限补 1.0。两种形态服务于不同阶段：一个在查询计划里传递，一个在融合函数里执行。

### 分数在融合链上的形态变化

`ScoredPoint` 的 `score` 字段在链上被反复改写：输入时是各路原始分（余弦或 BM25），RRF 里被替换成倒数秩贡献再累加，DBSF 里被压到 0 到 1 再乘权重再累加。无论哪种路径，用户最终看到的 `score` 都不是某一种原始分，而是融合分——这是调用方需要注意的语义变化：融合后不能再拿 `score` 当余弦相似度解释。

## 怎么实现的

### RRF 的三步实现

第一步建立按点 ID 索引的哈希表；第二步双层循环遍历每路每个点，`position_score` 算贡献，Occupied 分支累加、Vacant 分支初始化；第三步收集所有值按分数降序排。整个函数不到 50 行，没有外部状态，输入不含分数含义。

权重校验在循环之前完成：若传入权重切片长度与路数不符，直接返回 `validation_error`，错误信息写明"got X, expected Y"。没有权重时用 `std::iter::repeat(1.0f32)` 无限流与路 zip，天然等权。

### position_score 的权重语义

权重不是乘在结果分上，而是除在位置上。默认 `k = 2` 时，`weight = 1.0` 的第 0 名贡献 `1/(0+1+2-1) = 1/2`，第 1 名 `1/(1+1+2-1) = 1/3`；`weight = 3.0` 时第 2 名贡献 `1/(3/3+2-1) = 1/2`，与权重 1.0 的第 0 名相同。这就是注释里"名次压缩"的含义：高权重路的结果在名次轴上被拉近，同样靠后位置能拿到更高贡献。

### DBSF 的迭代器流水线

`score_fusion` 把全部逻辑串在一条 chain 上：`.into_iter()` 逐路 → `.map` 按 norm 归一化 → `.zip(weights)` 绑定权重 → `.flat_map` 给每个点分数乘权重 → `.fold` 按 ID 累加去重 → `.into_values().sorted_by` 排序。每一环都是纯函数，没有可变外部状态。Welford 算法保证方差计算数值稳定，一趟扫描即可完成。

归一化函数是共用的：`norm(points, min, max)` 在 `min == max` 时把所有分数置 0.5，否则逐点线性映射。`min_max_norm` 取实际最小最大值，`distr_norm` 取均值 ± 三倍标准差。DBSF 路径固定选后者。

### 校验层的约束

`validate_fusion` 对两种融合语义区别对待：RRF 的负权重合法（注释写"they demote the points of a prefetch"），DBSF 的负权重被 `validate_weights_non_negative` 拒绝，因为归一化后的分数非负，负权重会把融合分压成负数，破坏"分数越高越好"的排序契约。两者都要求权重有限（非 NaN/Inf）且个数匹配路数。

### 与 prefetch 的衔接

融合器本身不执行检索——它接收的 `Vec<Vec<ScoredPoint>>` 来自 prefetch 子查询的结果。`ShardQueryRequest` 的 `prefetches` 字段列出各路子查询，`query` 字段是 `ScoringQuery::Fusion(...)` 时，集合层把各路中间结果喂给融合器。所以融合是"组装"而非"检索"：它不碰索引、不读倒排表、不访问 HNSW 图，只处理已经排好序的点列表。

## 一次操作里数据怎么变

### 用户发起混合查询

请求带两个 prefetch：一个 `nearest` 稠密向量查询、一个 `nearest` 稀疏向量查询，各带自己的 `limit`；根查询是 `{"fusion": "rrf"}`。每路 prefetch 在自己的索引上跑，返回各自 TopK 的 `ScoredPoint` 列表，分数是各路的原始分。

### 集合层收到两路中间结果

`collection/query.rs` 的融合分派分支被触发：若 `k` 和 `weights` 都缺省，走默认 RRF；否则带上用户参数。两路结果按 prefetch 顺序排列，权重切片与之对应。校验在更早的请求转换阶段已经完成，这里不再重复。

### RRF 路径：名次变分数

第一路的第 0 名贡献 `1/(0+1+2-1) = 0.5`，第 1 名 `1/3 ≈ 0.333`；第二路的第 0 名也贡献 0.5。如果同一个点在第一路排第 0、第二路排第 1，它的融合分就是 `0.5 + 0.333 = 0.833`。所有点算完后按融合分降序排，取前 `limit` 条返回。

### DBSF 路径：分布先对齐

第一路分数范围 0.7 到 0.95，均值 0.85、标准差 0.05，归一化区间 `[0.70, 1.00]`，0.95 被映射成约 0.833；第二路分数范围 5 到 40，均值 15、标准差 8，区间 `[-9, 39]`，20 分被映射成约 0.604。两路现在同尺度，乘上权重（如稠密 0.7、稀疏 0.3）再相加，得到可比的融合分。

### 阈值与分页在融合后应用

源码里 `score_threshold` 在融合结果上用 `take_while` 过滤——因为融合后分数已降序，遇到第一个低于阈值的点就可以停。offset 与 limit 在融合结果上应用。这意味着阈值是对融合分而非原始分设的，用户需要按融合分的尺度来调参。

### 一个完整的两路融合演练

把前面几步串起来看一遍：稠密路返回 A(0.94)、B(0.91)、C(0.88)，稀疏路返回 B(37)、A(29)、D(21)。RRF 忽略括号里的原始分，只看顺序。第一路：A=0.5、B=0.333、C=0.25。第二路：B 已存在，0.333+0.5=0.833；A 已存在，0.5+0.333=0.833；D 新插入，0.333。最终按融合分降序是 A=0.833、B=0.833（同分，顺序不保证）、D=0.333、C=0.25。C 虽然稠密分最高（0.94），但只在一路出现且排第一，反而不及两路都靠前的 A 与 B——这正是"多路共识优于单路高分"的直观例子。

若改用 DBSF：第一路分数区间 0.88~0.94，均值 0.91、标准差约 0.025，归一化区间 `[0.835, 0.985]`，A 的 0.94 映射成 0.7；第二路区间 21~37，均值 29、标准差约 6.5，区间 `[9.4, 48.6]`，B 的 37 映射成 0.71。两路同尺度后乘权重相加，B 因在两路都拿到较高归一化分而领先。两条路径的结论一致，但 DBSF 保留了"领先多少"的信息。

## 关键取舍

**RRF 的免调参 vs DBSF 的信息利用。** RRF 完全丢弃分数值，只靠名次，因此天然免疫两路尺度差异，也不需要样本就能用；代价是丢了"第一名领先第二名多少"的信息。DBSF 保留分数强弱，能区分"遥遥领先"和"微弱优势"，但依赖分布假设——样本少或分布偏斜时归一化不稳定。默认值选 RRF，是因为混合检索场景里尺度不可比是常态。

**三倍标准差抗离群 vs 最小最大值简单。** DBSF 用 `mean ± 3σ` 而非 `[min, max]`，牺牲了一点线性映射的直接性，换来离群高分不把整路分数压扁。对 BM25 这种长尾分布尤其重要。方差为 0 的退化情形统一置 0.5，保证函数不 panic。

**权重是名次轴缩放 vs 分数乘数。** RRF 的权重改变的是"名次压缩比"，DBSF 的权重是直接的线性乘数。同样是 `weights: [2.0, 1.0]`，在 RRF 里意味着第一路每两条抵第二路一条，在 DBSF 里意味着第一路归一化分数乘 2。混用时要清楚语义差异。

**集合层融合 vs 分片层。** 融合放在集合层，避免分片各自归一化造成分布割裂；代价是集合层要等所有分片返回才能开始融合。分片层只做与点无关的 rescore，两者分工明确。

## 边界与常见误解

- **误解：融合后的 `score` 还是余弦相似度。** 不是。RRF 把它换成倒数秩累加，DBSF 把它换成归一加权和。融合分只能用于排序，不能当距离或相似度解释，也不能跨查询比较绝对值。

- **误解：RRF 的权重直接乘在倒数秩上。** 不是。`position_score` 把权重除在位置上（`position / weight`），高权重是"压缩名次轴"，让同名的靠后位置拿到更高贡献。只有 `weight <= 0.0` 时直接返回 0。

- **误解：DBSF 也接受负权重。** 不接受。`validate_fusion` 对 DBSF 调用 `validate_weights_non_negative`，负权重会被请求校验拒绝；RRF 则允许负权重主动压低某路。

- **误解：融合在分片里做，因为分片已经有 TopK。** 分片只返回候选；`RescoreStages::collection_level` 注释明确 Fusion 属于集合层，因为分数相互依赖、必须在完整中间结果上算。

- **误解：一路里某个点的 payload 会从另一路合并。** 不会。累加只改 `score`，`ScoredPoint` 其余字段保留第一次插入那份，元数据来自先命中该点的那一路。

- **边界：`sort_unstable_by` 不保证同分稳定。** 源码注释写明"Does not break ties"，同分点顺序不保证；需要稳定顺序的场景不能依赖融合返回的次序。

- **边界：空路或单点路的归一化退化。** `distr_norm` 在处理少于 2 个点的路时直接跳过（单点置 0.5、空路原样返回），`min_max_norm` 在 0 或 1 个点时也原样返回——这些退化分支保证融合不会因为样本不足而 panic，但融合分的可分辨性也随之下降。

## 源码落点

| 职责 | 路径 | 关键符号 |
|---|---|---|
| RRF 倒数秩与累加 | `lib/segment/src/common/reciprocal_rank_fusion.rs` | `rrf_scoring`、`position_score`、`DEFAULT_RRF_K` |
| DBSF 归一化与加权求和 | `lib/segment/src/common/score_fusion.rs` | `score_fusion`、`ScoreFusion`、`distr_norm`、`welfords_mean_variance` |
| 融合分派与阈值过滤 | `lib/collection/src/collection/query.rs` | `FusionInternal`、`rrf_scoring`、`score_fusion` |
| 内部融合枚举 | `lib/shard/src/query/mod.rs` | `FusionInternal` |
| 权重与路数校验 | `lib/shard/src/query/validation.rs` | `validate_fusion`、`validate_weights_len` |
| REST 参数类型 | `lib/api/src/rest/schema.rs` | `Fusion`、`Rrf`、`Dbsf` |

## 参考

- [Qdrant 官方文档：混合查询与融合](https://qdrant.tech/documentation/concepts/hybrid-queries/)
- [Reciprocal Rank Fusion 论文](https://plg.uwaterloo.ca/~gvcormac/cormacksigir09-rrf.pdf)
- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)
- [Distribution-Based Score Fusion 说明](https://qdrant.tech/documentation/concepts/hybrid-queries/#distribution-based-score-fusion)

## 与主核 / AI 的关系

这一页对应主核里"多种召回通道各跑各的、上层统一归并"的架构思路：融合器不碰索引、不读数据，只处理已排好序的点列表，是一个纯粹的组装层。对 AI 工程而言，混合检索的落地难点不在"能不能跑两路"，而在"两路分不可比时怎么合成一份"——RRF 用名次绕开尺度问题，是零配置的稳妥默认；DBSF 用分布归一化保留分数信息，适合分数分布稳定、有调优空间的场景。要留意的是融合分的语义已变：RAG 管线里若把融合后的 `score` 直接当相似度阈值用，会静默出错；阈值必须按融合分的尺度重新标定。
