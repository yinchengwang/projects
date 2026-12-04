---
project: meilisearch
feature: ranking-score
title: 排序分与 ranking score 归一
page_type: feature
schema_version: 1
refs:
  - path: crates/milli/src/score_details.rs
    symbols: [ScoreDetails, Rank, merge, local_score, global_score, ScoringStrategy, WeightedScoreValue]
  - path: crates/milli/src/index.rs
    symbols: [RankingScoreThreshold]
  - path: crates/meilisearch/src/search/mod.rs
    symbols: [ranking_score]
  - path: crates/milli/src/search/hybrid.rs
    symbols: [compare_scores, ScoreWithRatio]
---
## 一句话职责

每条排序规则给出一个 `Rank{rank, max_rank}`，`Rank::merge` 把它按字典序折成 0..1 的全局分；`_rankingScore` 就是这个折算结果，`_rankingScoreDetails` 是逐规则的分解。

## 机制是什么

`Rank` 只有两个字段，注释把它定义得很死：

```rust
pub struct Rank {
    /// The ordinal rank, such that `max_rank` is the first rank, and 0 is the last rank.
    ///
    /// The higher the better. Documents with a rank of 0 have a score of 0 and are typically never returned
    /// (they don't match the query).
    pub rank: u64,
    /// The maximum possible rank. Documents with this rank have a score of 1.
    ///
    /// The max rank should not be 0.
    pub max_rank: u64,
}
```

单规则分数是 `local_score = rank / max_rank`。多规则不是简单平均，而是 `merge`：

```rust
pub fn merge(mut outer: Rank, inner: Rank) -> Rank {
    outer.rank = outer.rank.saturating_sub(1);
    outer.rank *= inner.max_rank;
    outer.max_rank *= inner.max_rank;
    outer.rank += inner.rank;
    outer
}
```

这五行是**混合进制**：外层先把自己降一档（`saturating_sub(1)`，让最小的外层秩留在内层区间之上），再乘以内层的满量程，最后加内层秩。以两层为例，外层 0..=2（`max_rank = 3`）、内层 0..=1（`max_rank = 2`）时，外层秩 1 会被压到 `(1-1)*2 + inner = inner`，外层秩 2 压到 `2*2+inner` ——**低外层秩永远低于高外层秩**，这正是字典序。而 `global_score = merged.rank / merged.max_rank` 落回 0..1。

`ScoreDetails` 枚举是逐规则的载荷：

```rust
pub enum ScoreDetails {
    Words(Words), Typo(Typo), Proximity(Rank), Fid(Rank), Position(Rank),
    ExactAttribute(ExactAttribute), ExactWords(ExactWords),
    Sort(Sort), Vector(Vector), GeoSort(GeoSort),
    Skipped,
    Pin { position: u32, precedence: Option<u64>, rule_uid: String },
    Scale { actions: Vec<ScaleAction> },
}
```

其中 `Words` / `Typo` / `ExactWords` 各带「匹配数 / 最大数」并有自己的 `rank()` 换算：`Words::rank` 直接返回 `Rank{rank: matching_words, max_rank: max_matching_words}`；`Typo::rank` 把「typo 越少越高」翻成正向秩（`rank: (max_typo_count + 1).saturating_sub(typo_count)`）；`ExactWords::rank` 整体加 1，注释解释「0 matching words means last rank (1)」——因为「一个词都没精确命中」也必须有非零分母。

三个非分值变体表达的不是分数：`Skipped` 是超时后「来不及算」，`Pin` 是「钉到指定位置（不参与打分比较）」，`Scale` 是「按权重缩放」。`ScaleAction::total_weight` 用 `OrderedFloat` 连乘，避免 NaN 污染比较。

## 怎么实现的

`global_score` 分两步：先 `rank_or_value` 过滤，再 `Rank::global_score` 折叠：

```rust
let mut semantic_score = None;
let ranking_ranks = details.filter_map(ScoreDetails::rank_or_value).filter_map(|rav| match rav {
    RankOrValue::Rank(rank) => Some(rank),
    RankOrValue::Score(score) => { semantic_score = Some(score); None }
    RankOrValue::Sort(_) => None,
    RankOrValue::GeoSort(_) => None,
});
let ranking_score = Rank::global_score(ranking_ranks);
semantic_score.unwrap_or(ranking_score)
```

三条语义在这里定死：**sort 与 geoSort 不参与打分**（返回 `None`），**向量分（`Score`）直接顶替全部相关性分**（`unwrap_or` 的优先位），`Skipped` 折算成 `Rank{rank: 0, max_rank: 1}` —— 也就是 0 分，但分母非零。

`score_values` 做的是另一件事：它把连续的 `Rank` 用 `coalesce` 先合并（`Rank::merge(left, right)`），再乘当前权重输出 `ScoreValue::Score`。权重来自 `ScoreDetails::Scale`：

```rust
if let ScoreDetails::Scale { actions } = detail {
    let mut weight = 1.0;
    for action in actions { weight *= action.weight; }
    return Some(either::Left(weight));
}
```

注释把顺序依赖写明：「In practice, the search implementation guarantees that scale is the first score detail, and as a result the weight is applied to all relevancy rules.」——**Scale 必须排在最前**，否则它只影响其后的规则。`weighted_score_values` 是同构的另一版，返回 `WeightedScoreValue` 供联邦检索跨索引比较，注释说「this allows weight to be effective even if there is no relevancy rule」。

阈值这一侧，`index.rs` 里 `RankingScoreThreshold(f64)` 附带 `TryFrom<f64>` 与 `InvalidSettingsRankingScoreThreshold`；`crates/meilisearch/src/search/mod.rs` 把它落到 `search.ranking_score_threshold(...)`，并在 `make_hit` 里按开关填 `_rankingScore`：

```rust
let ranking_score = self.show_ranking_score.then(|| ScoreDetails::global_score(score.iter()));
```

同一处文档注释留了一条重要边界：「The `sort` ranking rule does not affect the value of `_rankingScore`.」——与 `rank_or_value` 的 `None` 分支一致。

混合检索的比较器在 `hybrid.rs` 的 `compare_scores`，它把两侧的 `score_values` 迭代器逐项对齐比较，`Score(左) * ratio` 与 `Score(右) * ratio` 按浮点比较；一侧是 `Score`、另一侧不是时，规则是「分数为 0 的一方更小」：

```rust
(Some(ScoreValue::Score(x)), Some(_)) => return if x == 0. { Ordering::Less } else { Ordering::Greater }
```

`ScoreWithRatio` 是 `(Vec<ScoreDetails>, f32)` 的别名——一个文档的全部规则明细加它所属来源的权重。

## 关键取舍

**源码事实：** `Rank::merge` 用 `saturating_sub(1)` 再乘 `inner.max_rank` 实现混合进制，`global_score` 用 `Rank{rank:1, max_rank:1}` 作初始值逐次 merge；`global_score` 里 `RankOrValue::Sort(_)` 与 `GeoSort(_)` 都返回 `None`，`Score` 会顶替相关性分；`Skipped` 的 `rank()` 是 `Rank{rank: 0, max_rank: 1}`；`ExactWords::rank` 对两侧各加 1；`score_values` 的 `Scale` 分支注释要求 scale 必须排第一；`WeightedScoreValue::compare_partial` 在浮点不可比时改用「剩余规则组数多者胜」。

**架构推论：** 混合进制让「字典序」与「0..1 连续分」在同一条公式里共存：比较时是严格的规则优先，展示时是一个可截断的阈值量；代价是 `max_rank` 连乘会迅速放大分母（七条规则各 10 档就是 `10^7`），`u64` 在高基数下接近溢出边界。

**架构推论：** 把 sort / geoSort / Pin 排除在分之外，保证 `_rankingScore` 只表达「相关性」；代价是一个排在第一位却完全靠 sort 决定顺序的结果集，`_rankingScore` 会显示成同一批值，看起来像「打分失效」。

**架构推论：** 向量分直接顶替相关性分，混合检索才有单一可比标量；代价是关键词分与语义分不可同时保留在 `_rankingScore` 里，要靠 `compare_scores` 的分组逐项比较才能表达混合。

**而有一处主核明显更强：** 主核 `engine/db/` 的 BM25 分数是单一闭式公式（`ft_bm25_score` 用 `n_docs` / `avgdl` / `df` / `tf` / `doc_len` 五个量算出 double），可写出、可单元测试、可对照 TF-IDF 基准，且 `ft_score_linear_bm25` 提供了一条「无索引的语义基准」用于交叉验证；meilisearch 的排序分是七条规则折叠出的混合进制比值，既没有闭式表达，也没有一条「关掉索引后应得到同样顺序」的基准实现——它是「过程的产物」，而不是「可独立验算的量」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `crates/milli/src/score_details.rs` | `ScoreDetails` | 逐规则的打分载荷枚举 |
| `crates/milli/src/score_details.rs` | `Rank` | 秩与满量程二元组 |
| `crates/milli/src/score_details.rs` | `merge` | 混合进制折叠（字典序 + 归一分） |
| `crates/milli/src/score_details.rs` | `local_score` / `global_score` | 单规则分与全局分 |
| `crates/milli/src/score_details.rs` | `ScoringStrategy` | Skip / Detailed 两档算分开关 |
| `crates/milli/src/score_details.rs` | `WeightedScoreValue` | 跨索引比较用的加权分值 |
| `crates/milli/src/index.rs` | `RankingScoreThreshold` | 0..1 阈值的类型化包装与校验 |
| `crates/meilisearch/src/search/mod.rs` | `ranking_score` | 命中里的 `_rankingScore` 字段 |
| `crates/milli/src/search/hybrid.rs` | `compare_scores` | 关键词与语义结果逐项比较 |
| `crates/milli/src/search/hybrid.rs` | `ScoreWithRatio` | 明细加来源权重的别称 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)
- [Meilisearch 文档：ranking score](https://www.meilisearch.com/docs/learn/relevancy/ranking_score)
- [Meilisearch 文档：混合检索](https://www.meilisearch.com/docs/learn/experimental/hybrid_search)
- [Okapi BM25 原始论文](https://www.staff.city.ac.uk/~sbrp622/papers/foundations_bm25_review.pdf)

## 与主核 / AI 的关系

分数在两边承担的角色完全不同：主核的 BM25 分是「可独立验算的量」，meilisearch 的 ranking score 是「折叠过程的副产物」。

**「混合进制折叠」对应主核 `ft_bm25_score` 的闭式公式。** 主核的分数由 `idf * tf*(k1+1)/(tf + k1*(1-b+b*dl/avgdl))` 直接算出，任何一个分量都能单独抽查；meilisearch 的全局分要逐规则 merge 才得到，缺一条规则就换一个分母。

**「sort 不算分」对应主核把排序与评分分开。** 主核的 `ft_index_search` 只按 BM25 排序，sort 概念不存在于全文模态；meilisearch 把 sort 显式排除在分之外，并在文档里写明，这是把「顺序」与「相关性」两个概念分开的工程化表达。

**「向量分顶替」对应主核 `vector` 模态与全文模态各自打分。** 主核的 `hnsw.c` 与 `bm25.c` 互不认识，混合要上层做；meilisearch 在 `global_score` 里让 `Score` 顶替 `Rank`，再在 `compare_scores` 里按来源权重逐项比较。

**「`degraded` 与 `Skipped`」对应主核的 `E_NOSPACE`。** 主核宁可报错也不静默截断（`bm25.h` 注释：「截断出来的结果『看起来对其实错』」）；meilisearch 用 `Skipped` 折算成 0 分并让上层标 `degraded`。前者更硬，后者更可用，但都需要调用方知道「这不是终值」。

对 agent 工程最直接的五条启示：其一，**把「顺序」与「分值」当两个输出**，别用一个浮点数兼任；其二，**归一化公式要能写出五行以内的推导**，否则没法审；其三，**降级要变成类型而不是注释**（`Skipped` / `degraded` 比「可能不准」强）；其四，**任何「顺序依赖的修饰符」都要在文档里钉位置**（`Scale` 必须在首位）；其五，**跨来源比较要有显式权重**，浮点混比是事故高发区。
