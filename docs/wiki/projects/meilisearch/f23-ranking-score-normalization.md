---
project: meilisearch
feature: ranking-score-normalization
title: 排序分与 ranking score 归一：局部 Rank、混进制 Rank::merge 与 _rankingScore 的导出
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/score_details.rs
    symbols: [ScoreDetails, Rank, local_score, global_score, merge, ScoringStrategy, WeightedScoreValue]
  - path: crates/milli/src/criterion.rs
    symbols: [AttributeState, from_criteria]
  - path: crates/milli/src/search/new/bucket_sort.rs
    symbols: [bucket_sort, BucketSortOutput, maybe_add_to_results]
  - path: crates/milli/src/search/new/graph_based_ranking_rule.rs
    symbols: [GraphBasedRankingRule, next_bucket, start_iteration, rank_to_score]
  - path: crates/milli/src/search/new/exact_attribute.rs
    symbols: [ExactAttribute, next, State]
  - path: crates/milli/src/search/new/ranking_rule_graph/typo/mod.rs
    symbols: [rank_to_score, TypoGraph]
  - path: crates/milli/src/search/mod.rs
    symbols: [Search, execute, execute_single_search, merge_partial_results]
  - path: crates/meilisearch/src/search/mod.rs
    symbols: [prepare_search, perform_search, search_from_kind, make_hit, SearchHit, RankingScoreThreshold]
  - path: crates/milli/src/search/hybrid.rs
    symbols: [compare_scores, results_good_enough, ScoreWithRatioResult, execute_hybrid, GOOD_ENOUGH_SCORE]
---

# 排序分与 ranking score 归一：局部 Rank、混进制 Rank::merge 与 _rankingScore 的导出

## 先讲个场景

你调 `GET /indexes/movies/search?q=hello`，加了 `showRankingScore=true`，每篇文档多出一个 `_rankingScore`：0.8333、0.6667、0.5。它看起来很像是「相关度百分比」，于是你很自然地做两件事：拿 `_rankingScore >= 0.8` 当过滤器，或者把两路结果按分相加。结果第一次发现，一篇「命中全部查询词但同义词多命中一次」的文档分反而更低；第二次发现，给同一查询加一条 `typo` 规则后分数整体漂移。

原因在于 Meilisearch 的排序从来不靠一个标量。排名规则是逐层切桶的，每条规则只负责把自己能分清的那段次序定下来；真正决定先后的是**规则产出的有序档位（rank/max_rank）在同一个序列里的字典序比较**。`_rankingScore` 是这套档位序列做一次混进制折叠后的副产品，用来展示与设阈值，而不是打分模型的「相似度」。理解这一点，才能解释为什么 `score_details.rs` 里既有 `local_score` 又有 `global_score`，为什么 `Rank::merge` 长得像进制转换而不是加权平均，以及为什么混合检索里还要再乘一个权重。

## 一句话职责

`ScoreDetails` 把排名规则产出的排序证据（rank/max_rank、词数、错字计数、排序键、向量相似度）统一成可序列化的明细栈；`Rank::merge` 把这些证据折成一个 0..1 的混进制序号供 `_rankingScore`、阈值与混合融合使用；`bucket_sort` 负责把每条规则的明细深拷贝进结果，`make_hit` 负责把明细原样导出成 `_rankingScore` 与 `_rankingScoreDetails`。

## 机制是什么

### 一分两义：排序证据与展示读数

`ScoreDetails::rank()` 对能折算的变体返回 `Rank { rank, max_rank }`，对 `Sort`、`GeoSort`、`Vector` 返回 `None`。这说明两件事：第一，不是所有规则都产「分」——排序键、地理距离、向量相似度都是直接比较值；第二，`global_score` 文档注释明确写「computed from the ranks of the ranking rules, excluding the sort/geo sort rules」，它只汇总能折算成 `Rank` 的那部分。所以同一篇文档可以排序很靠前（因为 `sort` 规则把价格低的排前面），而 `_rankingScore` 与相关度无关。

### Rank 不是分数，是「位次 / 总数」

`Rank` 结构注释说得很直白：`max_rank` 是第一档，0 是最后一档，越高越好。`local_score()` 就是 `rank as f64 / max_rank as f64`，落在 0..1。它不是该规则的「好坏程度」，而是**在有序档位里的相对位置**。一个 5 档规则的中间档是 0.6，一个 2 档规则的最低档是 0.5 或 0（看规则），跨规则不可比。同一组 `matching_words` 在不同查询里也会落到不同档位：因为图规则的 `max_rank` 取自 `all_costs.get(root_node).iter().copied().max()`，候选查询图里更难凑齐的匹配方式越多，`max_rank` 越大，零错字那档的相对位置随之变化。所以 `_rankingScore` 的绝对值是「这次查询图的成本上限」的函数，不是文档自身性质的度量。

### 三档来源：图的代价、计数的反折算、枚举的硬编码

落到 rank 的机制其实有三条来源。图规则（Words、Typo、Proximity、Exactness）统一在 `GraphBasedRankingRule::next_bucket` 里算 `rank = next_max_cost - cost`；`Words::from_rank` 与 `Typo::from_rank` 把它拆回「命中词数、最大词数」「错字数、最大错字数」放进 `Words`、`Typo` 结构，等到 `merge` 时再各自 `rank()` 算回去。`ExactWord` 是唯一带 +1 的：`ExactWords::rank` 返回 `Rank { rank: matching_words + 1, max_rank: max_matching_words + 1 }`，于是「精确词数为 0」得 rank 1（最后一档）而不是 0，反折算 `from_rank` 用 `saturating_sub(1)` 对齐。第三条来源是 `score_details::ExactAttribute::rank()`：三档枚举直接映射成 `Rank { rank: 3|2|1, max_rank: 3 }`，与 `ExactnessGraph` 的成本 0/词元数无关。

### 与 AttributeState 的关系

`score_details` 里 `to_json_map` 需要 `AttributeState` 参数：索引规则里同时出现 `AttributeRank` 或 `WordPosition` 时为 `Separated`，否则 `Unified`。这个状态只影响 `Fid` 与 `Position` 两条规则在 JSON 里怎么合并成一个 `attribute` 对象，不影响 `global_score`——`ScoreDetails::rank()` 对 `Fid`、`Position` 都直接返回其中的 `Rank`。也就是说，同一个 `Fid(n)` 在两套属性模型下对 `_rankingScore` 的贡献一样，只是 `_rankingScoreDetails` 的键名和 `order` 不同。

### 排序键、地理与向量：分数之外的证据

`ScoreDetails` 并不全是「分」。`Sort(Sort { field_name, ascending, redacted, value })` 记录的是排序字段名、方向、是否被隐藏、以及 JSON 值；`GeoSort(GeoSort { target_point, ascending, value })` 记录查询点、方向与文档坐标；`Vector(Vector { similarity })` 记录语义相似度。三者的 `rank()` 都返回 `None`，所以它们既不进 `global_score` 的折叠，也不产生局部分数。`Sort` 的 `redacted` 字段有实际用途：`to_json_map` 里若 `redacted` 为真，输出的键写成 `"<hidden-rule-{order}>"`、值写成 `"<hidden>"`，用于把敏感字段的排序信息从 `_rankingScoreDetails` 里隐去。这批变体在明细栈里仍然存在，只是 `score_values` 对它们返回的是 `Sort` 或 `GeoSort` 比较值——这正是混合检索的 `compare_scores` 能按排序键而不是分数对齐两路归并的原因。

### `WeightedScoreValue::compare_partial` 的剩余组计数

`WeightedScoreValue` 的手写 `PartialOrd` 里有一段容易忽略的逻辑：当一堆 `WeightedScore` 与另一堆 `WeightedScore` 在浮点容差 `f64::EPSILON` 内视为相等而继续比较时，对比会退回到 `compare_partial` 的迭代器层——两边同时遍历，真正的先后在某个 `partial_cmp` 返回 `None`（不可比，例如排序值一个是 `Sort` 另一个是 `WeightedScore`）时由剩余项的「组数」决定：`left_count.cmp(&right_count)`，剩余组更多的一方胜出。同一 `asc` 的 `Sort` 之间走 `compare_sort_values`，不同方向直接返回 `None`；`GeoSort` 则把 `None` 距离排在 `Some` 之前（`None, Some(_) => Ordering::Less`）。这些细节让联邦合并能在「有的路有排序键、有的路只有相关性分」的情形下仍有确定的次序，而不是落进 `NaN` 式的不确定。

### global_score 在空明细与全 Sort 时的 1.0

`Rank::global_score` 的 fold 从 `Rank { rank: 1, max_rank: 1 }` 起步，如果 `details` 里没有任何能产 `RankOrValue::Rank` 的项（纯排序、纯地理排序、或者明细为空），`ranking_ranks` 是空迭代器，`global_score` 函数立刻返回 `local_score()` = `1 / 1` = 1.0。`score_details::ScoreDetails::global_score` 在此之上再看有没有 `semantic_score`：纯 `Vector` 明细会给出它自己的相似度，而不是 1.0。两种行为分别对应「没有相关度证据」与「只有语义证据」两类查询，`results_good_enough` 的短路判断也正是依赖这一点：只有 `Sort` 的查询，每篇文档 `global_score` 为 1.0，会被认为「足够好」而直接返回关键词结果，跳过向量检索。

### merge 的数值不单调

merge 的算术有一个反直觉的推论：`Words{2,3}`（缺一个词）之后接上 `Typo` 的满分档，比 `Words{3,3}` 低一整个 `Typo.max_rank`。但若后续规则数不同，两条明细的总分母也不同，直接拿两个来自不同规则长度的 `local_score` 比大小会误导。因此 `global_score` 的消费者（阈值、混合短路的 `GOOD_ENOUGH_SCORE`）只看「同一查询、同一规则链」内的相对高低；跨查询比较数值没有意义，跨规则长度比较也一样。

### merge：混进制折叠

`Rank::merge(outer, inner)` 的三行算术是整页的核心：先 `outer.rank -= 1`（把 1..max 平移到 0..max-1），再 `outer.rank *= inner.max_rank` 与 `outer.max_rank *= inner.max_rank`，最后 `outer.rank += inner.rank`。这等价于把两个有序序列的字典序编码成一个整数：外层每差 1 档，内层差 `inner.max_rank` 个位；分母是各层 `max_rank` 的连乘。`global_score` 从 `Rank { rank: 1, max_rank: 1 }` 出发逐个 merge，最后取 `local_score()`。初始值 1/1 不是零分，而是「还没有任何证据」的恒等元：第一层真分数会把 rank 变成 `max_rank` 并保持满分 1。

初始 1/1 的意义要结合空列表看：`global_score` 传入空迭代器时返回 `1/1 = 1.0`；对于只有 `Sort` 规则的查询，由于 `Sort` 的 rank 是 `None`，`global_score` 也会落到这个初始值，`_rankingScore` 因而是 1 而不是 0。这是把「无相关度证据」与「最差」区分开来的保守设计：没有相关度信号时，阈值 0.5 不会误杀全部排序结果；但如果你真的在一个空 `rankingRules` 的索引上依赖 `_rankingScore` 做拦截，它恒为 1，这个陷阱要单独记住。

merge 还有一个容易忽略的映射：`Words::from_rank` 与 `Typo::from_rank` 把图规则的 `Rank` 反向还原成计数，`ExactWords::from_rank` 用 `saturating_sub(1)` 让「零精确词」对应 rank 1 而不是 0。所以明细里的 `matchingWords`、`typoCount` 是计数，真正被 fold 进去的是它们对应的 rank，而不是计数本身。

<figure class="wiki-viz" data-viz="meilisearch-ranking-score-evidence-compare" data-kind="state-diff" data-title="同一对文档在比较器眼里有两段证据：words 的局部 rank 先定序，typo 的分数只能在后面追"></figure>

## 数据结构长什么样

### ScoreDetails 枚举的全部变体

`ScoreDetails` 有十一个承载数据的变体加一个 `Skipped`：`Words(Words { matching_words, max_matching_words })`、`Typo(Typo { typo_count, max_typo_count })`、`Proximity(Rank)`、`Fid(Rank)`、`Position(Rank)`、`ExactAttribute(ExactAttribute)`（三档枚举 `ExactMatch`/`MatchesStart`/`NoExactMatch`）、`ExactWords(ExactWords { matching_words, max_matching_words })`、`Sort(Sort { field_name, ascending, redacted, value })`、`GeoSort(GeoSort { target_point, ascending, value })`、`Vector(Vector { similarity })`、`Skipped`。一条文档的 `document_scores` 是这些变体逐规则追加成的栈——`maybe_add_to_results` 在桶落袋时把当前 `ranking_rule_scores: Vec<ScoreDetails>` 克隆一份，同一桶里的候选共享它。

### Rank 与 WeightedScoreValue

`Rank { rank: u64, max_rank: u64 }` 是唯一参与 `global_score` 的类型。`WeightedScoreValue` 是联邦搜索场景的枚举：`WeightedScore(f64)`、`Sort { asc, value }`、`GeoSort { asc, distance }`、`VectorSort(f64)`，并实现了 `compare_partial` 与手写的 `PartialOrd`。它比 `ScoreValue` 多了「权重已乘入」的语义，供 `weighted_score_values` 生成、联邦 merge 比较。

### ScoringStrategy 枚举与直方图

`ScoringStrategy` 只有两个变体：`Skip`（默认，不计算分数）与 `Detailed`（输出完整明细）。`detailed` 路径上 `Rank::merge` 的多级折叠保留每一层的 `max_rank`；`Skip` 路径上桶大小不超过 1 时提前结束——`bucket_sort` 的 `if scoring_strategy == ScoringStrategy::Skip && universe.len() == 1` 这一支，意味着平局只剩一篇文档时不再跑后续靠后的规则。枚举的文档注释解释了为什么这个策略要一路传进内部而不只留在结果层：某些优化（今天主要是「单个文档的 universe 跳过后续规则」）在算分时不成立。

### 直方图式的明细栈与 BucketSortOutput

`BucketSortOutput` 是桶排序交给上层的结果包：`docids: Vec<u32>` 是已确定顺序的文档号列表，`scores: Vec<Vec<ScoreDetails>>` 与它一一对应（每篇文档一份明细栈），`all_candidates: RoaringBitmap` 是全部候选（用于估算总数），`degraded: bool` 标记是否因截止时间提前返回。上层 `PartialSearchResult` 几乎原样搬过去：`document_scores` 就是 `scores`。`Vec<Vec<ScoreDetails>>` 的嵌套结构也正是 `Rank::global_score(details.iter())` 接收 `impl Iterator<Item=&ScoreDetails>` 的原因——每一篇文档的明细是独立的一行栈。

逐字段看，`document_scores` 的每个内层 `Vec<ScoreDetails>` 的元素次序等于规则在 `ranking_rules` 列表里的次序（同一个 `Criterion::Exactness` 会展开成 `ExactAttribute` 与 `Exactness` 两条，因此明细里可能相邻出现 `ExactAttribute` 与 `ExactWords`）。`order` 在 `to_json_map` 里从 0 开始累加，但 `Fid` 与 `Position` 在 `Unified` 合并时共享一个 `order`——所以展示层的 `order` 与栈下标不是一一对应。`WordPosition` 与 `AttributeRank` 被拆成两条规则时（`Separated`）各自占一个 `order`，而 `Unified` 下 `Fid` 与 `Position` 合并成 `attribute` 一个对象。这些字段的组合决定了 JSON 的键名，不改变 `global_score` 的折叠。

### 枚举到 rank 的完整对照

把 `ScoreDetails` 的变体按 `rank()` 分三类读最省事：直接返回 `Rank` 的有 `Proximity(Rank)`、`Fid(Rank)`、`Position(Rank)`；需要调用自身 `rank()` 方法折算的有 `Words`（`matching_words / max_matching_words`）、`Typo`（`max_typo_count + 1 - typo_count` 对 `max_typo_count + 1`）、`ExactAttribute`（`3|2|1` 对 `3`）、`ExactWords`（`matching_words + 1` 对 `max_matching_words + 1`）；返回 `None` 的有 `Sort`、`GeoSort`、`Vector`、`Pin`、`Scale`，外加 `Skipped` 返回 `Rank { rank: 0, max_rank: 1 }`。写新规则时只要决定它落在哪一类：能排成档位的给 `Rank`，有多项计数要展示的给独立结构并实现 `rank()`，只影响次序不影响相关度语义的给 `None`。

再从序列化的角度补一句：`ScoreDetails` 只在 `to_json_map` 里被拆成 `serde_json::Map`，它本身没有派生 `Serialize`，因此明细的对外形状完全由「哪个变体写哪些键」的 `match` 分支决定；而 `to_json_map` 又依赖 `AttributeState`（`Unified` 或 `Separated`）与「规则出现次序」两个上下文参数。换句话说，同一个 `ScoreDetails` 值在不同的索引规则配置下可能序列化成不同的 JSON 键名，读 `_rankingScoreDetails` 的客户端不应假设键集合固定。

<figure class="wiki-viz" data-viz="meilisearch-ranking-score-rank-merge-machine" data-kind="step-machine" data-title="Rank::merge 把外层 3/3 与内层 2/3 折成 8/9：先减一、再乘内层 max、再加内层 rank"></figure>

## 怎么实现的

### 第一步：prepare_search 决定 Detailed 还是 Skip

`crates/meilisearch/src/search/mod.rs` 的 `prepare_search` 在构造 `milli::Search` 之后调用 `search.scoring_strategy(...)`：只要 `show_ranking_score`、`show_ranking_score_details` 或 `ranking_score_threshold.is_some()` 任一为真，就给 `ScoringStrategy::Detailed`；否则给 `Skip`。这是「展示成本只在展示时付」的总开关——普通搜索完全不算分数，只有要输出或要截断时才让桶排序保留明细。

### 第二步：bucket_sort 逐层调用规则并收集 score

`bucket_sort` 维护一组 `ranking_rule_universes: Vec<RoaringBitmap>`，深度优先地让第 `cur_ranking_rule_index` 条规则吐出 `next_bucket` 的 `RankingRuleOutput { query, candidates, score }`。每拿到一个桶，先 `ranking_rule_scores.push(next_bucket.score)`，再把桶内候选从当前规则 universe 里减掉；当已经是最后一条规则、或桶里只剩一个候选且策略是 Skip、或这桶落在 offset 之前时，调用 `maybe_add_to_results`。该函数在文档进最终列表的同时把 `ranking_rule_scores` 整段 `to_owned()` 复制进 `valid_scores`——这就是同一桶所有候选共享同一份明细的来源。

### 第三步：maybe_add_to_results 与 offset 的切片

`maybe_add_to_results` 先对候选应用 `apply_distinct_rule` 过滤，然后处理分页：`cur_offset < from` 且整桶都落在 offset 之前时直接 `skip_bucket_ranking_rule` 丢弃；跨过 offset 的桶用 `split_at(from - cur_offset)` 切开，只留下从目标位置起的部分，再 `repeat_n(ranking_rule_scores.to_owned(), candidates.len())` 把明细补到每篇文档。这里没有为每篇文档重新算分——分数是「规则路径」的属性，按桶拷贝即可。

### 第四步：继续下钻时把前面规则的明细留在栈上

当当前桶没被收下（还有细分空间），`cur_ranking_rule_index += 1`，把 `next_bucket.candidates` 拷进下一层 universe 并 `start_iteration`。此时 `ranking_rule_scores` 栈上已经压着前面几条规则的 `ScoreDetails`，后续规则继续 push。`back!()` 返回上层时用 `ranking_rule_scores.pop()` 弹掉刚才那层，保证栈深与当前规则深度一致。这份「栈」就是最终文档明细的前缀。

### 第五步：图规则用 cost 生成 Rank

`GraphBasedRankingRule<G>::start_iteration` 里 `next_max_cost` 从 1 起，加上查询图节点到终点的最大 cost（`find_all_costs_to_end` 取 root 那一列的最大值），得到 `max_rank`。`next_bucket` 每次找当前 `cur_cost` 之后最小的 cost，计算 `rank = next_max_cost - cost`，再调 `G::rank_to_score(Rank { rank, max_rank })`。也就是说图规则里 **cost 越小、rank 越大**；cost 是规则特定的代价（Typo 是错字数、Words 是被删的词数、Proximity 是位置距离），所以同一条规则内 rank 与代价反序。

<figure class="wiki-viz" data-viz="meilisearch-ranking-score-pipeline-sequence" data-kind="sequence-diagram" data-title="ScoreDetails 从 prepare_search 到 make_hit 的五个落点：算不算是入口决定，深拷贝发生在桶落袋"></figure>

### 第六步：各规则的 rank_to_score 各有各的映射

`WordsGraph::rank_to_score` 把 `Rank` 经 `Words::from_rank` 还原成计数对 `Words`；`TypoGraph::rank_to_score` 同样走 `Typo::from_rank` 得错字数与最大错字数；`ProximityGraph` 直接返回 `ScoreDetails::Proximity(rank)`；`ExactnessGraph` 返回 `ExactWords::from_rank`，它的 `rank()` 把计数加一——0 个精确词不是 rank 0，而是 rank 1。`ExactAttribute` 不走图框架，它的 `next_bucket` 直接构造 `ScoreDetails::ExactAttribute(ExactMatch)` 或 `MatchesStart`，`rank()` 映射为 3/3、2/3、1/3。

### 第七步：ExactAttribute 的 Rank 与别的规则叠加

`score_details::ExactAttribute::rank()` 返回 `Rank { rank: 3|2|1, max_rank: 3 }`。三档互斥，第一桶的文档不会出现在第二桶，因此 `global_score` 对同一文档只会收到其中一个。值得注意的是 `Skipped` 在 `rank()` 里被当作 `Rank { rank: 0, max_rank: 1 }`——当一条规则因时间预算没算完而写入 `Skipped`，它贡献的局部分数是 0，会把全局分往下拉，这也是 `drop` 规则下的「降级在分数上可见」。

### 第八步：global_score 的 fold 与第一项

`ScoreDetails::global_score(details)` 过滤出所有 `RankOrValue::Rank(r)`（`Sort`/`GeoSort` 被丢弃，`Vector` 的相似度被当成 `RankOrValue::Score` 另存），然后 `Rank::global_score(ranking_ranks)` 从 `Rank { rank: 1, max_rank: 1 }` 开始逐个 `merge`。当同时存在 `Vector` 相似度时，函数末尾 `semantic_score.unwrap_or(ranking_score)` 直接返回语义分——词法相关度被语义分取代，而不是相加。`global_score` 的注释还提醒「最多一个 semantic score，否则只用最后一个」。

### 第九步：weighted_score_values 与 Scale 前缀

`weighted_score_values(details, weight)` 是联邦/动态规则那条路的读数：迭代过程中若遇到 `ScoreDetails::Scale { actions }`，把其中各 action 的 `weight` 连乘后更新 `Cell` 里的当前权重，之后每个 `Rank` 或 `Score` 都乘上它。`used_weight` 保证即使一条相关性规则都没有，最终也会补一个 `WeightedScoreValue::WeightedScore(weight)`。`score_values` 是它的简化版——不乘传入权重，只处理 Scale。

### 第十步：make_hit 只读不算，只在要求时导出

`crates/meilisearch/src/search/mod.rs` 的 `prepare_search` 会把 `show_ranking_score` 与 `show_ranking_score_details` 传进 `AttributesFormat`，`HitMaker::make_hit` 拿到文档的 score 切片后：`show_ranking_score` 为真时执行 `ScoreDetails::global_score(score.iter())` 写进 `SearchHit.ranking_score`（serde 重命名为 `_rankingScore`）；`show_ranking_score_details` 为真时调 `ScoreDetails::to_json_map(attribute_state, score.iter())` 写进 `ranking_score_details`（`_rankingScoreDetails`）。`make_hit` 里 `SearchHit` 结构体注释写明 `_rankingScore` 是「Global ranking score from 0.0 to 1.0」，`_rankingScoreDetails` 是「Per-rule score breakdown」。

### 第十一步：execute_hybrid 用 global_score 做短路，再按权重比大小

`execute_hybrid` 先拿关键词结果跑 `results_good_enough`：它由 `if keyword_results.document_scores.len() < self.limit + self.offset { return false; }` 把关，再逐个检查 `ScoreDetails::global_score(score.iter()) * (1.0 - semantic_ratio) >= GOOD_ENOUGH_SCORE`。常量注释给的例子是「关键词分 0.9、语义比 0.5 ⇒ 0.9×0.5」，阈值 `0.45`。全部达标就直接返回关键词结果，省掉向量检索；不达标才对每条路 `ScoreWithRatioResult::new` 附上各自权重（向量 `semantic_ratio`、关键词 `1.0 - semantic_ratio`），再用 `compare_scores` 做两路归并：每一对 `ScoreValue::Score(left./right)` 乘上各自 ratio 后比较，遇到 `Sort` 则直接比较排序键，`Score` 对非 Score 时按是否为零定序。

### 第十二步：合并后的明细回落到 _rankingScore

`ScoreWithRatioResult::merge` 归并时对每个来自向量或关键词路的文档，把 `main_score`（`Vec<ScoreDetails>`）推入 `document_scores`，同时用 `excluded_documents` 去重（先看到的一方保留）。最终 `SearchResult.document_scores` 上的这些明细再经 `make_hit` 的 `global_score` 变成 `_rankingScore`。若文档来自关键词路带 `Scale{actions}` 的记录，`global_score` 会跳过 `Scale`（它不产 rank），而 `weighted_score_values` 在联邦合并里才会乘进去——两处对 Scale 的处理不同。`global_score` 一旦遇到 `ScoreDetails::Vector` 的相似度就直接用它、不再折叠词法——要观察词法贡献得看 `_rankingScoreDetails` 里的逐条明细。

### 第十三步：degraded 的 Skipped 会写进明细

当 `deadline` 被超过，`bucket_sort` 走 `non_blocking_next_bucket`：若它返回 `Poll::Pending`，就把 `ScoreDetails::Skipped` 推进 `ranking_rule_scores` 并直接把当前桶收下，`degraded` 置真。落袋的文档因此带着一个 `Skipped` 明细——它在 `to_json_map` 里对应 `skipped` 段，`global_score` 里对应 rank 0。这就是为什么超时降级时 `_rankingScore` 会明显偏低：未跑完的规则贡献 0，而不是被省略。

### 第十四步：to_json_map 是另一套展示口径

`ScoreDetails::to_json_map` 不调用 `global_score`，而是逐变体拼 JSON 对象：`Words` 写 `matchingWords`/`maxMatchingWords`/`score`；`Typo` 写 `typoCount`/`maxTypoCount`/`score`；`ExactAttribute` 写 `matchType`；`ExactWords` 在 `matchType == noExactMatch` 时用 `Rank::global_score([NoExactMatch.rank(), details.rank()])` 重算 `exactness.score`；`Fid` 与 `Position` 在 `AttributeState::Unified` 下把 `queryWordDistanceScore` 与 `attributeRankingOrderScore` 合并成 `attribute.score`。它保留 `order` 字段记录每条规则的出现次序。`to_json_map` 里 `Exactness not preceded by exactAttribute` 的 `expect` 是显式 panic 点：规则顺序被配置错时这里会炸。

### 第十五步：ScoreDetails 作为展示与阈值的两条消费路

`global_score` 的调用点有两类：`make_hit` 给响应字段赋值，以及 `bucket_sort` 阈值截断。`bucket_sort` 在每次 push/pop 时重新计算 `ScoreDetails::global_score(ranking_rule_scores.iter())` 与 `ranking_score_threshold` 比较，若当前分低于阈值就 `all_candidates -= &next_bucket.candidates` 并把这一桶的候选从 `all_candidates` 里扣掉，然后返回。这意味着阈值是「按当前已算出的规则栈」实时截断的后果：同一篇文档在更后面的规则拿分之前可能先被截掉。

## 一次操作里数据怎么变

一次 `q=la maison`、`showRankingScore=true` 的普通搜索。索引里有三篇候选：文档 1 三个词全中、零错字；文档 2 三个词全中但有一处错字（`mison`）；文档 3 只中两个词但零错字。

**入口。** `prepare_search` 看到 `show_ranking_score=true`，把 `ScoringStrategy::Detailed` 交给 `milli::Search`；`limit=3`、`offset=0`。

**Words 切桶。** `Words` 图规则按命中词数分三桶：文档 1、2 同桶（3/3），文档 3 单独一桶（2/3）。`bucket_sort` 先取 3/3 桶，`ranking_rule_scores` 从 `[Words{3,3}]` 变成 `rank_to_score(Rank{3,3})` 后再 push 一条，栈里是 `[Words(...)]`。对 `Words` 而言 `max_rank=3`、当前桶 rank=3，局部分数 3/3=1。

**Typo 下钻。** 3/3 桶进入 Typo 规则，按错字数分桶：文档 1 零错字（桶 cost 0），文档 2 一错字（桶 cost 1）。Typo 规则 `next_max_cost` 计算后给零错字桶 `rank = max_rank - 0`，一错字桶 `rank = max_rank - 1`。栈现在变成 `[Words{3/3}, Typo{typo_count:0, max_typo_count:2}]`。文档 1 的这桶被 `maybe_add_to_results` 收下，`valid_scores` 里出现第一条完整明细。

**继续规则。** `bucket_sort` 依次对 Proximity、Attribute 等规则继续下钻；每层把当前规则的 `next_bucket.score` 压栈，桶落袋时整段克隆。最后每篇文档的明细栈包含它在每一步经过的所有规则，长度等于「该文档实际被处理到的规则层数」。

**全局分。** 对文档 1：`Words` 给 3/3，`Typo` 给零错字对应的 rank（2/2=1.0）。`Rank::merge` 先 `Words` 的 3/3 得 3/3；再与 `Typo` 的 2/2 merge：外层 rank 减一到 2，乘内层 max 2 得 4，加内层 rank 2 得 6；分母 3×2=6，`_rankingScore` = 6/6 = 1.0。对文档 2：`Words` 同样 3/3，`Typo` 是 1 错字、rank 1/2 ⇒ 合并后 rank = (3-1)×2 + 1 = 5，分母 6，`_rankingScore` = 5/6 ≈ 0.8333。

**再算文档 3。** 它的 Words rank 是 2/3。若它 Typo 零错字，`Typo` 桶 max 取决于它自己的规则状态，`Typo{rank 2/2}`：合并 `(2-1)×2 + 2 = 4`，分母 3×2=6 ⇒ 0.6667。与文档 2 的 5/6 相比，文档 2 命中全部词排前面，文档 3 尽管零错字也排在后面——这就是 Words 作为第一层「主导」的数值表现。

**展示。** `make_hit` 用 `show_ranking_score=true` 调 `global_score` 得 1.0、0.8333、0.6667 写入 `_rankingScore`。如果再加 `showRankingScoreDetails=true`，同一份明细栈被 `to_json_map` 展开成 `words`、`typo`、`proximity` 等键——它们是**同一份栈**的两种视图，不是两套打分。

**阈值短路。** 若查询带 `rankingScoreThreshold=0.9`，在 `bucket_sort` 里每压入一个规则就把当前栈 `global_score` 与 0.9 比较：文档 2 在 Typo 算出之前只能看到 `Words` 的 1.0，可能已入候选；一旦 Typo 让栈的全局分掉到 0.8333 以下，`all_candidates -= &next_bucket.candidates` 把它从候选集里扣掉，后续也不再为它继续算 —— 返回列表里不会出现分低的那桶。阈值截断还有一条更早的出口：当当前桶本身超过 `max_len_to_evaluate`（`max_total_hits` 与 `exhaustive_number_hits && ranking_score_threshold.is_some()` 同时成立时是 `max_total_hits`，否则是 `length`）时，`bucket_sort` 在循环顶部就已返回；`exhaustive_number_hits` 只由 HTTP 层的 `is_finite_pagination`（请求里带 `page` 或 `hitsPerPage`）置位，所以有限分页下阈值会先把整个候选宇宙按规则筛一遍，而普通 `limit` 模式下超过 `length` 的桶根本不进入阈值判断。这解释了为什么同一个阈值在两种分页模式下可能给出不同的 `estimatedTotalHits`，而列表里的文档顺序不变。

**再看一篇文档的明细栈长度。** 文档 3（只中两个词）在 Words 桶里就与另外两篇分开，它的明细里只有 Words 和它之后真正进入过的规则；如果它在某个规则的第一桶就被 Offset 前面的切片跳过，`valid_scores` 里根本不会出现它。因此最终响应里每篇文档的明细长度可以不同——它与该文档被处理到的规则层数一致，`global_score` 的分母也因此不同。`_rankingScore` 的两个值不能脱离「各自由哪几条规则参与」来比较，这一点在展示与告警阈值上尤其容易踩坑。

## 关键取舍

### 为什么是位次归一而不是论文里的打分公式

`Rank::local_score` 只做 `rank / max_rank`，没有任何可学习权重。好处是每条规则只需产出有序档位，实现简单、桶间次序确定、可解释；代价是标量 `_rankingScore` 的绝对值随规则配置变化而漂移，跨查询不可直接比较。选位次而非分数，是 meilisearch「规则切桶、桶内继续细分」架构的自然结果：桶之间本来就只保证顺序，把顺序映射成均匀档位已经是最小假设。

### 为什么 Skip 是默认、Detailed 是 opt-in

`ScoringStrategy` 默认是 `Skip`，只有请求里带 `showRankingScore`、`showRankingScoreDetails` 或 `rankingScoreThreshold` 任意一项时 `prepare_search` 才切成 `Detailed`。这是把「算分明细」当作显式成本来收：默认路径不构造任何 `ScoreDetails`、不克隆明细栈，桶排序也能在桶内只剩一个候选时提前收下（`bucket_sort` 的 Skip 分支）。代价是同一查询在开启与关闭明细时可能走不同剪枝，极少数边缘文档的桶内顺序会不同——所以别把 `showRankingScore=true` 当作对分页顺序无影响的纯展示开关。

### 从 configure 到展示的整条线

把整个链路串起来只有四站：配置层（`rankingRules` 列表决定 `ScoringStrategy` 之外还有哪些规则在跑）、执行层（`bucket_sort` 用深度优先栈把每条规则的 `next_bucket` 串起来，桶落袋时把当前 `RankingRuleOutput.score` 深拷贝进明细）、归一化层（`ScoreDetails::global_score` 把明细里的 `Rank` 用 `merge` 折成一个混进制数）、展示层（`make_hit` 只在要求时算 `global_score` 与 `to_json_map`）。四站里任何一站的输入都来自前两站，`_rankingScore` 不是第四条独立路径算出来的。理解这一点，排查「为什么排序正确但分数看起来不对」时就知道该先查明细栈里有没有缺段或错段，而不是去猜打分公式。

`ScoringStrategy` 默认 `Skip`。正常搜索不为任何文档构造 `Vec<ScoreDetails>`、不跑多余的子桶（`bucket_sort` 的 Skip 分支里桶大小 ≤1 时直接收下），少数场景才付 Detailed 的代价。代价是同一查询在 `showRankingScore=true` 与 false 时可能走不同的剪枝路径，理论上导致极少数边缘排序差异——源码注释也承认 Skip 下的 `next_bucket` 短路是一种优化，要在评分的正确性上小心。

### 为什么 global_score 用混进制而不是各项加权

`Rank::merge` 的连乘分母把每层规则对总分的贡献按「外层优先」编码——外层差 1 档等价于内层差一整轮。这与排序时逐层下钻的字典序完全同构：能证明「`global_score` 的数值序与排序规则栈的字典序一致」是这套编码的目的。代价是数值上不可线性分解：你不能从 `_rankingScore=0.83` 反推出「Words 占多少、Typo 占多少」——那要看 `_rankingScoreDetails`。另一面的代价是规则数量增长会让分母指数膨胀：七条规则每层两档，`max_rank` 的连乘就达 128，任一中间档位在标量上被压得很小，于是 `rankingScoreThreshold` 的实际效果对规则链长度高度敏感，调默认规则链时要重新校准阈值，不能照搬旧值。

### 为什么阈值是实时按栈比较而不是最后过滤

`bucket_sort` 在每次 `next_bucket` 之后立刻用 `ScoreDetails::global_score(ranking_rule_scores.iter())` 与阈值对比，低于就把这桶候选从 `all_candidates` 里扣掉并直接返回。这样做的收益是尽早停止、少算下游规则；代价是阈值语义依赖「当前已经算到哪条规则」：同一篇文档如果在前面的规则栈里已经低于阈值，连后面的规则都不会有机会把它拉回来。这也解释了为什么要按栈比较而不是按文档的最终明细比较——桶排序是深度优先、流式产出桶的，它根本不会为被截掉的文档算完后面几层。

### 为什么 hybrid 要重新乘权重而不用 global_score 相加

`compare_scores` 对两路的原始 `ScoreValue` 序列分别乘 `semantic_ratio` 与 `1 - semantic_ratio` 后再逐位比较，而不是各自算一个 `global_score` 相加。这样每段证据的相对次序仍保留（乘同一常数不改变该段内的对比），只调整两路在比较中的整体幅度。`global_score` 只在 `results_good_enough` 这类「是否够好、能否短路」的判断里作为标量使用。

## 边界与常见误解

**误解一：`_rankingScore` 是相关度百分比。** 它是混进制档位的归一值，规则集不同、档位划分不同都会改变数值；`sort`、`geoSort` 规则不参与 `global_score`，所以按价格排序的结果可能分很高而相关度并不高。

**误解二：空规则或全排序时 `_rankingScore` 为 0。** 实际降到初始 `Rank { rank: 1, max_rank: 1 }`，值为 1.0。`global_score` 对没有 rank 的明细返回这个初始值；依赖它做「有相关度才保留」的判断要另想办法。

**误解三：global_score 是把各项分数加权平均。** 不。`Rank::merge` 是混进制：外层 rank 减一后乘内层 `max_rank` 再加内层 rank，分母连乘。数值上通常不线性。

**误解四：Sort/GeoSort/Vector 会给 global_score 加贡献。** `rank_or_value` 把 `Sort`/`GeoSort` 归为不产 rank 的值，`global_score` 的 filter 只保留 `Rank`，把 `Vector` 当单独的 `Score`；有 `Vector` 时 `semantic_score.unwrap_or(ranking_score)` 直接返回语义分。

**误解五：Skipped 在分数里会被忽略。** 在 `to_json_map` 里 `Skipped` 产 `{"order": n}` 不计分，但在 `rank()` 里它是 `Rank{0,1}` 参与 `global_score`，会把总分拉低——超时降级时表现最明显。

**误解六：`_rankingScore` 越大排序越靠前。** 排序由 `bucket_sort` 的规则栈决定，`global_score` 只是规则栈的折叠读数。两篇文档 `global_score` 相等时排序仍可能不同（例如更靠后的规则决定了先后），比较器比的是逐段序列而不是折叠后的标量。`compare_scores` 只在两路融合时乘权重比序列；纯词法排序在 milli 内部按规则顺序定序。

**误解七：`ScoringStrategy::Detailed` 只影响返回值。** 它也影响 `bucket_sort` 的剪枝分支（Skip 时桶大小 ≤1 会提前收下），因此开启明细可能让极少数边缘结果的桶内顺序不同。

**误解八：`_rankingScoreDetails` 有 `score` 字段就等于该段参与全局折叠。** `to_json_map` 是另一套展示映射：`ExactWords` 只在 `noExactMatch` 时用 `Rank::global_score` 重算 `exactness.score`，其他档有各自的 `order`/字段组合；看全局分要看 `global_score`，不能把各段的 `score` 相加。

**误解九：rank 是文档在全库里的名次。** Rank 是「某规则档位」的相对位置，`max_rank` 是该规则的档位总数，跟文档总数、跟其他文档无关。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/milli/src/score_details.rs` | `ScoreDetails` / `Rank` / `global_score` / `merge` / `local_score` | 明细枚举、位次归一、混进制折叠、逐项比较 |
| `crates/milli/src/search/new/graph_based_ranking_rule.rs` | `next_bucket` / `rank_to_score` / `start_iteration` | 图规则的 cost→rank 换算 |
| `crates/milli/src/search/new/exact_attribute.rs` | `ExactAttribute` / `State` | 三档精确桶直接产出 `ExactAttribute` 明细 |
| `crates/milli/src/search/new/ranking_rule_graph/typo/mod.rs` | `rank_to_score` / `TypoGraph::rank_to_score` | 错字规则把 Rank 还原成计数对 |
| `crates/meilisearch/src/search/mod.rs` | `prepare_search` / `make_hit` / `SearchHit` / `RankingScoreThreshold` | 是否 Detailed、`_rankingScore` / `_rankingScoreDetails` 导出、阈值类型 |
| `crates/milli/src/search/hybrid.rs` | `GOOD_ENOUGH_SCORE` / `results_good_enough` / `compare_scores` / `ScoreWithRatioResult` | 短路判据、两路逐段乘权重比较 |
| `crates/milli/src/criterion.rs` | `AttributeState` / `from_criteria` | 明细 JSON 的两套属性口径（Unified/Separated） |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：本页所有符号出自 `crates/milli/src/score_details.rs`、`crates/milli/src/search/new/bucket_sort.rs`、`crates/milli/src/search/hybrid.rs`、`crates/meilisearch/src/search/mod.rs`。
- [Meilisearch 官方文档：排名分](https://www.meilisearch.com/docs/learn/relevancy/ranking_score)：`_rankingScore` 的语义与「0..1 越大越相关」的对外说明，以及它不用于排序的依据。
- [Meilisearch 官方文档：排名规则](https://www.meilisearch.com/docs/learn/relevancy/ranking_rules)：规则链顺序与 `showRankingScore`、`showRankingScoreDetails` 两个参数的接口位置。

## 与主核 / AI 的关系

主核 `engine/db/` 的全文本检索用 BM25 单公式出一个连续分，可以对任意两篇文档比较大小；meilisearch 的排名是先分桶定序、再把有序档位折成标量的两层结构。对 agent 做检索排序与融合有三点可借鉴。

1. **排序依据与展示读数分离。** 排序用逐段证据（Words、Typo、Proximity 的档位）决定，展示用的 `_rankingScore` 只是折叠读数。agent 做检索合并时若只拿一路的标量分做加权，会丢掉「前一段决定、后一段追分」的次序信息；应保留结构化明细，分阶段比较。

2. **不要把混制动标量当权重相加。** `Rank::merge` 的连乘分母保证全局分的序与规则栈字典序同构，但它不可线性分解；跨路融合（hybrid、federated）改用 `score_value × ratio` 后逐段比较。agent 设计多路召回融合时，要在「可解释的字典序」与「可加权的连续分」之间显式选一种，而不是默认后者。

3. **降级要留在返回值里。** `Skipped` 在分数里占位为 rank 0/1，超时降级会让 `_rankingScore` 如实走低并置 `degraded`。agent 的检索链在预算耗尽时也应把「哪些段没算完」写进结果结构，而不是悄悄省略——否则下游分不清「相关度低」与「没算完」。
