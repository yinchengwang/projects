---
project: meilisearch
feature: ranking-rules
title: 排序规则链与桶排序
page_type: feature
schema_version: 1
refs:
  - path: crates/milli/src/criterion.rs
    symbols: [Criterion, default_criteria, AttributeState]
  - path: crates/milli/src/search/new/ranking_rules.rs
    symbols: [RankingRule, start_iteration, next_bucket, RankingRuleOutput, RankingRuleId]
  - path: crates/milli/src/search/new/bucket_sort.rs
    symbols: [bucket_sort, BucketSortOutput]
  - path: crates/milli/src/search/new/mod.rs
    symbols: [execute_search, get_ranking_rules_for_placeholder_search]
---
## 一句话职责

排序规则不是「算一个分数再排序」，而是一串把候选集层层切桶的规则对象；`bucket_sort` 用显式栈做深度优先下钻，凑够一页就停。

## 机制是什么

`RankingRule` 这个 trait 的注释把契约写得极严：

```rust
/// The returned candidates MUST be a subset of the given universe.
///
/// The universe given as argument is either:
/// - a subset of the universe given to the previous call to [`next_bucket`](RankingRule::next_bucket); OR
/// - the universe given to [`start_iteration`](RankingRule::start_iteration)
```

三个方法构成一次迭代：`start_iteration` 准备、`next_bucket` 每次吐一个桶、`end_iteration` 收尾把控制交回父规则。还有第四个方法 `non_blocking_next_bucket`，默认返回 `Poll::Pending`，注释说「Default implementation conservatively returns that it would block」——超时后才用它试探「能不能不阻塞地再拿一个桶」。

`RankingRuleOutput` 只有三个字段：

```rust
pub struct RankingRuleOutput<Q> {
    pub query: Q,
    pub candidates: RoaringBitmap,
    pub score: ScoreDetails,
}
```

`query` 是给子规则用的**收窄后的查询**——这是整套设计的核心：父规则切出一个桶，不只是缩小文档集，还缩小「这个桶里该按什么查」。例如 proximity 规则切出「pretty 与 house 相距 1」这一桶后，子规则只在这个前提下继续切。

规则清单在 `criterion.rs` 的 `Criterion` 枚举里，默认顺序：

```rust
pub fn default_criteria() -> Vec<Criterion> {
    vec![
        Criterion::Words,
        Criterion::Typo,
        Criterion::Proximity,
        Criterion::AttributeRank,
        Criterion::Sort,
        Criterion::WordPosition,
        Criterion::Exactness,
    ]
}
```

注意 `Sort` 夹在 `AttributeRank` 与 `WordPosition` 之间——排序规则不是排在最后，它是「在属性重要性之后、词位置之前」的一个插槽。`Criterion` 的每个变体都带一句语义注释（`Words` 是「Sorted by decreasing number of matched query terms」、`Typo` 是「Sorted by increasing number of typos」），而 `Attribute` 已被拆成 `AttributeRank` 与 `WordPosition` 两个可独立出现的规则，`AttributeState` 负责判断配置走的是合一还是分离：

```rust
if criterion.into_iter().any(|r| matches!(r, AttributeRank | WordPosition)) {
    AttributeState::Separated
} else {
    AttributeState::Unified
}
```

`RankingRuleId` 则是运行期标识，比 `Criterion` 多出 `GeoSort`、`VectorSort`、`Asc(String)`、`Desc(String)`——查询期的 sort 参数会临时造出这些规则。

## 怎么实现的

`bucket_sort` 的函数签名有 13 个参数，其中 `from` / `length` 是分页、`scoring_strategy` 是是否算分、`ranking_score_threshold` 是截断阈值、`max_total_hits` 是总量上限。骨架是一个**两层宏 + 显式索引**的深度优先搜索：

- `cur_ranking_rule_index` 是当前下钻到第几条规则；
- `ranking_rule_universes: Vec<RoaringBitmap>` 每条规则各持一个「尚未分配」的文档集；
- `ranking_rule_scores: Vec<ScoreDetails>` 是路径上累积的打分；
- `back!()` 宏负责回溯：清空当前规则的 universe、调 `end_iteration`、索引减一、弹掉对应的 score。

三个提前返回条件决定了复杂度：

```rust
if universe.len() < from as u64 { return Ok(...empty...); }
if ranking_rules.is_empty() { ...只按 distinct 或自然序取页... }
```

主循环的退出条件是 `while valid_docids.len() < max_len_to_evaluate`，而 `max_len_to_evaluate` 的算法是：

```rust
let max_len_to_evaluate =
    match (max_total_hits, exhaustive_number_hits && ranking_score_threshold.is_some()) {
        (Some(max_total_hits), true) => max_total_hits,
        _ => length,
    };
```

也就是说：**默认只要凑够 `length` 条就停**，只有「要求穷尽命中数 + 给了分数阈值」时才评估到 `max_total_hits`。这是分页性能的关键——大多数查询不需要把所有候选排完。

阈值截断的逻辑本身也在主循环里：每次拿到 `next_bucket` 后压入 `next_bucket.score`，用 `ScoreDetails::global_score(ranking_rule_scores.iter())` 算出当前累积分，若低于阈值则把这一桶与尚未分配的 universe 全部从 `all_candidates` 里减去，并以 `degraded: true` 提前返回：

```rust
let is_below_threshold = ranking_score_threshold.is_some_and(|ranking_score_threshold| {
    let current_score = ScoreDetails::global_score(ranking_rule_scores.iter());
    current_score < ranking_score_threshold
});
```

注意这里算的是**部分分**：`ranking_rule_scores` 只包含已下钻的规则贡献，`Rank::merge` 的语义保证它是对完整分的上界估计——所以「低于阈值」判定是提前的、保守的。

`execute_search` 是入口分流：有 `QueryGraph` 时用 `get_ranking_rules_for_query_graph_search` 并按 `TermsMatchingStrategy` 收窄 universe；没有 query 时用 `get_ranking_rules_for_placeholder_search`（占位搜索只看 sort / geo，不做相关性）。`check_sort_criteria` 先校验 sort 字段是否可排序，错了直接返回用户错误。

## 关键取舍

**源码事实：** `ranking_rules.rs` 的 trait 注释写「The returned candidates MUST be a subset of the given universe」并显式列出 universe 的两种合法来源；`non_blocking_next_bucket` 默认返回 `Poll::Pending`；`bucket_sort.rs` 的 `max_len_to_evaluate` 只在「`exhaustive_number_hits` 且设了阈值」时扩到 `max_total_hits`，否则只等于 `length`；阈值判定用 `ScoreDetails::global_score(ranking_rule_scores.iter())` 并在命中时返回 `degraded: true`；`default_criteria()` 里 `Criterion::Sort` 位于 `AttributeRank` 与 `WordPosition` 之间。

**架构推论：** 「切桶而非打分排序」让排序规则能从查询语义里借力——每个桶都带一个收窄后的 `query` 给子规则，于是 Rule 之间不是独立打分再相加，而是逐层条件化；代价是规则的实现必须自洽地维护「桶内 universe 是父桶子集」这条不变量，写错就是静默少结果。

**架构推论：** 默认只取 `length` 条就停，把分页从「排完全部再切页」变成「只算需要的那一页」，代价是 `estimatedTotalHits` 只能估算；要精确总数就必须打开 `exhaustive_number_hits`，而那会把代价推到接近全量。

**架构推论：** 阈值截断基于部分分且返回 `degraded: true`，把「不确定性」显式暴露给调用方；代价是 `_rankingScore` 在降级结果里不是最终分，调用方要自己判断。

**而有一处主核明显更强：** 主核 `engine/db/` 的全文检索把排序收敛成一次 BM25 扫描（`ft_index_search` 的语义是「分数降序，分数相同按 doc_id 升序」），排序完全由 `ft_bm25_score` 的三个量决定，没有任何迭代式下钻；它的 `bench` 与 `page_reads` 计数能把一次检索的页读摊开看。meilisearch 的桶排序虽然更快，但一次查询到底切了多少桶、每条规则贡献了哪一档，只能靠 `SearchLogger` 的 trace 或 `_rankingScoreDetails` 事后重建，没有「本次检索访问了哪些库、几个桶」这样的直接度量。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `crates/milli/src/criterion.rs` | `Criterion` | 七种排序规则的枚举与字符串解析 |
| `crates/milli/src/criterion.rs` | `default_criteria` | 默认规则顺序（sort 夹在中间） |
| `crates/milli/src/criterion.rs` | `AttributeState` | attribute 合一/分离两种口径 |
| `crates/milli/src/search/new/ranking_rules.rs` | `RankingRule` | 排序规则 trait，三方法一试探 |
| `crates/milli/src/search/new/ranking_rules.rs` | `start_iteration` / `next_bucket` | 迭代开始与逐桶产出 |
| `crates/milli/src/search/new/ranking_rules.rs` | `RankingRuleOutput` | 桶的查询、候选与打分三元组 |
| `crates/milli/src/search/new/ranking_rules.rs` | `RankingRuleId` | 运行期规则标识（含 sort/geo/vector） |
| `crates/milli/src/search/new/bucket_sort.rs` | `bucket_sort` | 深度优先切桶与分页取数 |
| `crates/milli/src/search/new/bucket_sort.rs` | `BucketSortOutput` | docids、scores、candidates、degraded |
| `crates/milli/src/search/new/mod.rs` | `execute_search` | 有关键词/占位两条路径的分流 |
| `crates/milli/src/search/new/mod.rs` | `get_ranking_rules_for_placeholder_search` | 占位搜索只保留 sort 类规则 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)
- [Meilisearch 文档：排序规则](https://www.meilisearch.com/docs/learn/relevancy/ranking_rules)
- [Meilisearch 博客：桶排序如何工作](https://www.meilisearch.com/blog/bucket-sort)
- [RoaringBitmap 论文与实现](https://roaringbitmap.org/)

## 与主核 / AI 的关系

主核（`engine/db/`）与 meilisearch 在「怎么把相关度变成顺序」上走了两条路：主核用一个公式给分，meilisearch 用一串规则切桶。

**「切桶而非打分」对应主核 `ft_index_scores.c` 的 BM25 扫描。** 主核每个候选文档算一个 BM25 分，排序是纯粹的比较器；meilisearch 的每条规则只回答「这一桶比下一桶更相关」，分数事后才折算。前者可解释性好（一个数），后者召回层次更细（七条规则）。

**「默认只算一页」对应主核的 `top_k` 与 `max_out` 双参数。** 主核不静默截断，`top_k > max_out` 直接 `E_NOSPACE`；meilisearch 用 `degraded: true` 表达「结果是抽样过的」。两种态度都承认「精确总数很贵」，但主核选择报错，meilisearch 选择标记。

**「Sort 夹在规则中间」对应主核的排序与过滤分层。** 主核把排序放在扫描之后，过滤放在扫描之内；meilisearch 把 sort 当成一条普通规则插进链里，于是「先按相关性分层，再层内排序」成了默认行为。

**「部分分阈值截断」对应主核的 `ranking_score_threshold` 缺失。** 主核没有这个能力：它要么全算要么不算。meilisearch 用一个上界估计提前退出，并显式标记降级。

对 agent 工程最直接的五条启示：其一，**排序规则要能「条件化下钻」而不只是打个分**，把收窄后的查询交给下一层是层次感的来源；其二，**默认只算需要的那一页**，精确总数要单独开开关；其三，**降级要显式标记**，`degraded` 比静默少结果诚实得多；其四，**提前退出要用上界估计**，不能拿部分分冒充终值；其五，**规则顺序本身就是产品决策**，`Sort` 的位置必须写进文档而不是留在代码里。
