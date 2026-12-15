---
project: meilisearch
feature: words-rule-query-term-matching
title: Words 规则与查询词匹配：命中词数怎样变成第一道漏斗，删词又怎样改变桶
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/search/new/ranking_rule_graph/words/mod.rs
    symbols: [WordsGraph, WordsCondition, resolve_condition, build_edges, rank_to_score]
  - path: crates/milli/src/search/new/resolve_query_graph.rs
    symbols: [compute_query_term_subset_docids, compute_query_term_subset_docids_within_field_id]
  - path: crates/milli/src/search/new/query_term/mod.rs
    symbols: [QueryTermSubset, LocatedQueryTermSubset, is_mandatory, zero_typo_subset]
  - path: crates/milli/src/search/new/query_graph.rs
    symbols: [removal_order_for_terms_matching_strategy_last, removal_order_for_terms_matching_strategy_frequency, removal_order_for_terms_matching_strategy, words_in_phrases_count]
  - path: crates/milli/src/search/new/graph_based_ranking_rule.rs
    symbols: [GraphBasedRankingRule, start_iteration, next_bucket]
  - path: crates/milli/src/score_details.rs
    symbols: [Words, from_rank, Rank, global_score]
---

# Words 规则与查询词匹配：命中词数怎样变成第一道漏斗，删词又怎样改变桶

## 先讲个场景

用户在一个商品库里搜「wireless noise cancelling headphones」四个词。库里有文档四个词全命中，有文档只命中「wireless headphones」两个词，也有文档只碰巧出现了「noise」一个词。用户心里的预期很朴素：四个词都命中的排最前，只命中两个的次之，只命中一个的不该跟它们混在一起。Meilisearch 把这份预期交给我们这里讲的 Words 规则。它几乎总是排名管线的第一道关卡：先把整批候选按「命中了几个查询词」切成若干桶——四词桶、三词桶、双词桶、单词桶——每个桶内部才交给 typo、proximity 等后续规则继续细分。这里的巧妙之处在于，Words 并不是简单给每篇文档数一遍词就完事，它把这件事表达成一张图上的路径枚举：查询图里每个词是一个节点，PathVisitor 从起点走到终点、途经几个词节点，就代表「一条命中了几个词的路径」；成本相同的路径合起来构成一个桶。更微妙的是，用户配置的匹配策略（last、frequency、all）会改变「哪些词允许被删掉」，从而改变图的边和最终的分桶。理解 Words 规则，就是理解「命中词数」这一看似朴素的排序维度背后那套图驱动的机制。

## 一句话职责

作为排名管线的第一道漏斗，把候选按命中查询词的个数切成有序桶，并把「哪些词可以删、按什么顺序删」的匹配策略编码进切桶过程。

## 机制是什么

### 第一优先级的历史与现状

`criterion.rs` 的默认规则清单把 Words 放在首位，注释写着「按命中查询词数降序排序」。`get_ranking_rules_for_query_graph_search` 还额外保证：无论用户怎么调整规则顺序，任何较新的相关性规则（typo、attribute、proximity、exactness 等）出现在 Words 之前时，构造器都会先插入一个 Words 规则。注释点明原因——否则会跳过 Words 做的「按命中词数丢弃文档」，静默返回更少的命中。这条隐式约束说明 Words 在语义上被当成不可绕过的基础层：后续规则都建立在「已经按命中数分过桶」的前提之上。

### 用路径长度表达命中词数

Words 规则基于通用图规则框架实现。`WordsGraph` 实现 `RankingRuleGraphTrait`，它的 `build_edges` 对每个「从某节点走向一个词节点」的边，只产出一条成本为 0、条件为该词本身的一条边。由于每条词边的成本都是 0，从起点走到终点途经的节点数，就等价于命中词数。图框架按「路径成本」枚举桶：成本相同的一批路径合并成一个桶。为了把「途经更多词」排到前面，框架把词的删去成本设为正数——一条删掉某个词的边会带有成本，途经少一个词就多付一份成本。于是「一个词都不删」的路径成本最低、排第一桶；删掉一个词的路径成本次之、排第二桶；以此类推。命中词数被巧妙地翻译成「路径成本越小越好」。

### 条件就是词本身

`WordsCondition` 只包一个 `LocatedQueryTermSubset`：带位置区间与词元编号的查询词子集。`resolve_condition` 拿这个条件调 `compute_query_term_subset_docids`，在传入的 universe 范围内取出命中的文档位图。这个求解函数把词子集的各部分依次展开：所有单字词、所有短语、前缀数据库命中的词，各自取位图后求并，最后再与 universe 求交，保证结果不越过父桶边界。于是图里一条边对应的条件，能被翻译成「在当前候选里命中了这个词的文档集合」。

### Words 分数是命中数本身

图框架在产出桶时用 `rank_to_score` 把路径排名折算成分数。`WordsGraph` 的实现是 `ScoreDetails::Words(Words::from_rank(rank))`，而 `Words` 结构只有两个字段：`matching_words` 与 `max_matching_words`。也就是说，Words 规则这一档的分数不经过复杂公式，它就是「这条路径命中了几个词 / 最多能命中几个词」。最终全局分由 `ScoreDetails::global_score` 用 `Rank::merge` 把各规则的 Rank 依次折叠得到，但 Words 这一维的原始语义始终保持为命中词数。

<figure class="wiki-viz" data-viz="meilisearch-words-rule-match-buckets-machine" data-kind="step-machine" data-title="Words 按命中词数切桶、下钻与匹配策略改变的推进步骤"></figure>

## 数据结构长什么样

### WordsGraph 与 WordsCondition

`WordsGraph` 是一个空枚举，只作为类型标记，没有任何运行时值；真正的数据在关联类型 `WordsCondition` 上。它包一个 `LocatedQueryTermSubset`，因此天然携带三样信息：`term_subset`（这个词的派生集合）、`positions`（词在查询里的位置区间）、`term_ids`（词元编号区间）。同一条件可能对应一个原词、一个短语或一个带前缀的词，但对外都统一成「一个词节点上的命中条件」。

### QueryTermSubset：一词的全部派生

`QueryTermSubset` 持有一组派生集合：`zero_typo_subset`、`one_typo_subset`、`two_typo_subset` 分别装零拼写、一个拼写错误、两个拼写错误的词形；`mandatory` 标记这个词能否被匹配策略删掉。`is_mandatory` 直接返回这个标志。短语、前缀与同义词都归在零拼写派生里。Words 规则在解析一个词条件时，正是把这些派生全部展开成文档位图再求并——所以「命中一个词」实际包含「命中它的一次拼写错误变体」这类更宽的语义，除非后续 typo 规则再把它分出去。

### 查询图节点与删除顺序

`QueryGraph` 的节点分为起点、终点、词节点与已删节点。`removal_order_for_terms_matching_strategy_last`、`removal_order_for_terms_matching_strategy_frequency` 与通用的 `removal_order_for_terms_matching_strategy` 一起，决定各个词「删掉要付多少成本」。last 策略按词在查询中的位置算成本：越靠后的词成本越低、越先被删；frequency 策略按词在语料里的文档频率算成本：命中文档越多的高频词成本越低、越先被删。所有可变词被按成本分组，成本相同的一组同时进入 `SmallBitmap`。`words_in_phrases_count` 则统计短语里的词数，用来修正最高桶的上界。

### 图框架的状态

规则的内部状态 `GraphBasedRankingRuleState` 在图框架里统一定义：当前规则图、条件到位图的缓存、死端缓存、每个节点到终点的最低成本、当前成本档 `cur_cost` 与最高档上界 `next_max_cost`。对 Words 而言，这些状态在每次 `start_iteration` 时重建：图由查询图派生，删除成本由匹配策略算出，然后从成本最低的档开始逐桶吐出。

### Words 分数结构

`score_details.rs` 的 `Words { matching_words, max_matching_words }` 提供 `rank()` 与 `from_rank()` 两个互逆的转换：一个把命中数包装成 `Rank { rank, max_rank }`，另一个把 Rank 还原回命中数。这个结构让「命中词数」既是用户可见的 `_rankingScoreDetails`，又能无缝参与全局 Rank 的折算。

### 一条条件携带的三层信息

把上面几块拼起来看，一个 `WordsCondition` 实际携带着三层信息：词子集的派生集合决定「命中这个词的哪些变体算数」；位置与词元编号区间决定「这个词在删词顺序里的成本」；强制标记决定「这个词有没有资格被跳过」。Words 规则切桶时同时用到这三层——派生集合交给位图求解、编号区间交给删词成本表、强制标记交给分组函数。理解这三层，就能看懂同一个「词节点」为什么既参与命中判断、又参与删词决策。

<figure class="wiki-viz" data-viz="meilisearch-words-rule-subset-layout" data-kind="struct-layout" data-title="WordsCondition、QueryTermSubset 派生集合与命中词数分数的结构排布"></figure>

## 怎么实现的

### start_iteration：把匹配策略编译成图的成本

Words 规则进入一次迭代时，核心工作是把 `TermsMatchingStrategy` 编译成「删词成本表」。`GraphBasedRankingRule::start_iteration` 里，如果规则带了匹配策略，就先算 `next_max_cost`：它从 1 起步，加上 `words_in_phrases_count` 减去 1 的结果——这多出来的一段专门留给「文档只命中了短语、没命中其他词」的情形。随后按策略分支：Last 调 `removal_order_for_terms_matching_strategy_last`，Frequency 调 `removal_order_for_terms_matching_strategy_frequency`，两者都返回一组按成本分组的可删节点位图。函数遍历每一组，把组内每个节点记上「删掉它的成本是 1，并附带这一组及之前组里禁止再用的节点」。All 策略不产生删词列表，所有节点映射为 `None`，意味着没有词可删。

### last 策略的成本算法

`removal_order_for_terms_matching_strategy_last` 先扫描查询图里所有词节点，找出最小和最大的词元编号。若最小值不小于最大值就返回空表——词太少无从删除。否则对每个词元编号，删去成本被算成 `1 + last_idx - term_idx`：越靠后的词成本越低，比如四个词里最后一个词删掉只要付 1，第一个词要付 4。这样在删词时自然优先丢掉查询末尾的词，符合「用户开头写的词更重要」的直觉。

### frequency 策略的成本算法

`removal_order_for_terms_matching_strategy_frequency` 先为每个词元算它在语料里的命中文档数：遍历词节点，调 `compute_query_term_subset_docids`（这一次不传 universe，取全量）拿到位图，再按词元编号合并。命中数为零的词被记成 `u64::MAX`（最不该删），其余按命中数降序排序。随后给每个词分配成本：命中数相同的词共享一个成本档，命中数不同的词逐档递增——于是「出现得越频繁的词越先被删掉」，把信息量更低的词当成可牺牲项。最后把这个成本函数交给通用的 `removal_order_for_terms_matching_strategy` 分组。

### mandatory 词不参与删除

通用的 `removal_order_for_terms_matching_strategy` 在分组时逐个检查词节点：若这个词属于原始短语（`original_phrase` 有值）或 `is_mandatory()` 为真，就把 `at_least_one_mandatory_term` 置为真并跳过，不把它列入可删集合。分组完成后，若一个强制词都没有，函数会 `pop()` 掉成本最高的一组——这对应「若所有词都可删，就别把全部词一起删光」的边界：至少保留一个词参与匹配。这两条约束说明删词不是无限制的宽松化，而是有下界的。

### 图构建：零成本词边加可变成本跳过边

`RankingRuleGraph::build` 逐节点遍历查询图的后继。走向终点的边成本为 0。走向词节点的边，一方面通过 `G::build_edges` 加一条常规边——`WordsGraph` 给出的这条边成本为 0、条件是该词；另一方面若该词在删词成本表里，就再加一条「跳过边」：它的成本是删词成本乘以该词覆盖的词元个数，没有条件，但带 `nodes_to_skip` 记录被禁止复用的节点。这样图里同时存在「命中这个词」与「跳过这个词」两类走法，路径成本自然编码了删词代价。

### next_bucket 的逐档枚举

`next_bucket` 每次取 `cur_cost`，用 `PathVisitor` 枚举该成本档的所有路径。对每条路径，`visit_path_condition` 逐个条件取位图并与已有前缀求交，路径走完得到这一路径命中的文档集合；同一成本档的多条路径结果求并成一个桶。桶产出后，`next_max_cost - cost` 折算成 `Rank`，再交给 `rank_to_score` 变成 Words 分数。函数还用 `QueryGraph::build_from_paths` 只保留本次真正用到的子图，作为桶的 `query` 交给子规则——这条「收窄后的查询」让 typo 规则知道下一步该在哪些词上算拼写错误。

### 死端缓存如何省算力

当某条路径的条件位图为空，`visit_path_condition` 会调 `dead_ends_cache.forbid_condition` 把该条件标成死端，并用 `remove_edges_with_condition` 从图上删掉相关边；若某条件与已有前缀不相交，则用 `forbid_condition_after_prefix` 记住「这个前缀之后不能接这个词」。后续成本档枚举路径时就能跳过这些分支。对四词查询而言，第二档要枚举的路径数量远多于第一档，死端缓存让已经证明无结果的组合不再重复计算——这是 Words 规则在长查询上不至于爆炸的关键。

### compute_query_term_subset_docids：一个条件怎么变成位图

词的命中位图来自 `compute_query_term_subset_docids`。它按三类派生依次展开：`all_single_words_except_prefix_db` 给出的每个单字词，经 `ctx.word_docids` 取位图；`all_phrases` 给出的每个短语，经 `ctx.get_phrase_docids` 取位图；`use_prefix_db` 给出的前缀，经 `ctx.word_prefix_docids` 取位图。三类结果全部 `|=` 求并，若传入了 universe 就在返回前 `& universe` 收窄。单词、短语与前缀在同一函数里合并，意味着 Words 规则不需要关心命中的是哪一个派生——它只看到「这个词被命中了」。

### 分数如何汇总到最终排序

Words 桶产出时携带的 `ScoreDetails::Words` 会被 `bucket_sort` 压入分数栈，并在文档收集时复制到每条文档。用户看到的 `_rankingScoreDetails` 里，Words 那一维的 `matching_words` 就是这条路径的节点数。全局分由 `Rank::merge` 逐规则折叠：它把外层 Rank 减一后乘以内层的 `max_rank`，再加上内层 rank，最终 `local_score` 给出 0 到 1 的分数。Words 作为最外层规则，其命中数差异在折叠中占据最高位——这就是为什么「多命中一个词」几乎总能压过后续任一规则的提升。

<figure class="wiki-viz" data-viz="meilisearch-words-rule-match-state-diff" data-kind="state-diff" data-title="命中一词与命中两词的文档在 Words 桶与最终排序上的差异"></figure>

## 一次操作里数据怎么变

看一次具体搜索。索引里搜四词查询「wireless noise cancelling headphones」，匹配策略是默认的 last，`from=0`、`length=10`。

**初始状态。** universe 是命中任一词的 6000 篇。Words 的 `start_iteration` 算出删词成本：headphones 为 1、cancelling 为 2、noise 为 3、wireless 为 4。图里每个词节点既有成本 0 的命中边，也有成本为「删词成本 × 词元数」的跳过边。`next_max_cost` 设为 5（四词加短语修正），`cur_cost` 从 0 开始。

**第一桶：四词全中。** 成本 0 的路径只有一条——四个词节点全走命中边。它对应的位图是四词同时命中的 300 篇。`rank = 5 - 0 = 5`，分数记为 `Words { matching_words: 4, max_matching_words: 4 }`。这 300 篇从 universe 里减掉，作为第一桶下传给 typo 规则。由于已经足够取满 10 条，后面的桶不会在本次普通分页里被展开——但它们仍留在 words 的未分配 universe 里，供回溯用。

**第二桶：删掉一个词。** `cur_cost` 加到 1，成本 1 的路径是「删掉 headphones、命中其余三词」。这条路径命中 500 篇里未被第一桶收走的那部分，分数记为命中三词。若第一桶被后续规则全部淘汰（例如全被过滤掉），`bucket_sort` 回溯到 words 层，就会展开这一桶继续找结果。

**切换成 all 策略。** 若用户把匹配策略改成 `all`，`start_iteration` 不给任何词生成跳过边，图上只剩全命中路径。`get_ranking_rules_for_query_graph_search` 在策略为 All 时会预先把 `words` 标志置真，保证 Words 规则已加入——但此时它产出的桶只有四词全中那一档，只命中三个词的文档根本不进入可选范围。用户的直接感受是「结果变少、但更精确」。

**切换成 frequency 策略。** 若改成 frequency，成本按词频重算：假设 noise 是高频词、成本最低，wireless 是低频词、成本最高。删词顺序从「先丢末尾词」变成「先丢最常见的词」，第二桶变成「删掉 noise、命中其余三词」。命中集合与第一档不同，但桶的分档结构不变——变的只是「哪一档对应哪些词组合」。

这几种情形共享同一套图框架，差别只在 `start_iteration` 编译出来的删词成本表。这正是 Words 规则的设计优点：匹配策略不是散落在求值里的分支，而是被提前编译成图的结构。

## 关键取舍

### 命中数作为第一维度

把命中词数放在最高优先级，收益是符合直觉——多命中一个词几乎总被认为更相关；代价是低频词与高频词一视同仁，一个恰好命中的常见虚词也会抬高文档的 Words 档位。frequency 策略通过「优先删高频词」缓解这一点，但默认策略并不启用它。

### 图表达 vs. 直接计数

用图上的路径成本表达命中数，比「给每篇文档数一遍词」复杂得多，但换来三个收益：桶天然有序（按成本）、子规则能拿到收窄后的查询（子图）、删词策略能被编译成边成本。代价是调试困难——一次分桶到底走了哪些路径，要靠 `SearchLogger` 的 trace 才能重建。

### 严格性与召回的旋钮

匹配策略本质上是「允许删几个词、先删谁」的策略。all 最严格、召回最低；last 与 frequency 允许逐步删词、召回更高但相关性更松。把这个选择暴露给用户，而不是写死一种，让同一套引擎能同时服务「精确查找」与「宽泛发现」两类场景。

### 强制词与短语的下界

删词不是无限制的。强制词不可删、短语整体保留，且若一个强制词都没有就不把全部词一起删掉。这些约束保证宽松策略不会退化成「匹配任意词」——漏斗底部始终有最低的语义要求。

## 边界与常见误解

**误解一：以为 Words 就是数文档里出现了几个查询词。** 它是按命中词数分桶没错，但「命中一个词」包含这个词的零拼写、一次拼写、两次拼写派生以及前缀与短语命中，具体派生集合由 `QueryTermSubset` 决定。

**误解二：以为匹配策略只影响结果数量。** 它不仅影响哪些档位存在，还改变每一档对应的词组合。last 先删末尾词，frequency 先删高频词，第二桶的实际命中集合完全不同。

**误解三：以为用户能把 Words 规则排到后面。** 构造器保证任何较新的相关性规则出现时都会先补一个 Words 规则——这是为了防止跳过按命中词数丢弃文档的步骤。配置顺序与执行顺序不总是一一对应。

**误解四：以为 all 策略意味着什么都不删、所以最快。** 它确实只产一档桶，但这一档要同时满足所有词，命中集合最小；对宽泛查询反而更容易返回空结果。

**误解五：以为删词会把查询词真的从文档里删掉。** 不会。删词只是图上多走一条跳过边，表示「这篇文档即使没命中这个词，也可以落进这一档」。词子集本身不变。

**误解六：以为 Words 分数是引擎算出来的一个 0 到 1 的小数。** 这一档的原始数据就是命中数与最大命中数，0 到 1 的全局分是后来由 `Rank::merge` 折叠各规则得到的。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/milli/src/search/new/ranking_rule_graph/words/mod.rs` | `WordsGraph` / `WordsCondition` / `resolve_condition` / `build_edges` | 词条件的图边构造、位图解析与命中数分数 |
| `crates/milli/src/search/new/resolve_query_graph.rs` | `compute_query_term_subset_docids` | 词派生展开成位图并与 universe 求交 |
| `crates/milli/src/search/new/query_term/mod.rs` | `QueryTermSubset` / `LocatedQueryTermSubset` / `is_mandatory` | 一词各拼写档派生与强制词标记 |
| `crates/milli/src/search/new/query_graph.rs` | `removal_order_for_terms_matching_strategy_last` / `_frequency` / `words_in_phrases_count` | 删词成本表的两种算法与短语修正 |
| `crates/milli/src/search/new/graph_based_ranking_rule.rs` | `GraphBasedRankingRule` / `start_iteration` / `next_bucket` | 图规则状态、策略编译与逐桶枚举 |
| `crates/milli/src/score_details.rs` | `Words` / `from_rank` / `Rank` | 命中数到分数与全局 Rank 的折算 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli/src/search/new/ranking_rule_graph/words` 与 `graph_based_ranking_rule` 的实现。
- [Meilisearch 官方文档：排序规则](https://www.meilisearch.com/docs/learn/relevancy/ranking_rules)：Words 规则作为第一优先级的语义说明。
- [Meilisearch 官方文档：匹配策略](https://www.meilisearch.com/docs/reference/api/settings#matching-strategy)：last、all、frequency 三种策略的对外行为。

## 与主核 / AI 的关系

主核 `engine/db/` 的全文检索把命中词数直接算进 BM25 分数，排序由一个公式完成；meilisearch 把命中词数做成第一道独立的桶漏斗，后续规则只在桶内继续细分。三点值得 agent 工程借用。

1. **把最重要的排序维度做成漏斗的第一层。** 与其把所有信号加权成一个分数，不如先用最强维度分桶，让后续信号只在桶内竞争。这样做的结果更可解释，也更省算力。
2. **把策略编译成数据结构，而不是散落的分支。** 匹配策略在 `start_iteration` 里变成图的删词成本表，求值阶段只负责遍历图。agent 做可配置策略时，也应先把策略编译成一张表或一张图，再让执行层统一处理。
3. **宽松化要有下界。** 强制词不可删、短语保留、全删时至少留一个词——这些约束防止「放宽匹配」退化成「随便命中」。agent 在给检索加容错时，同样要显式定义「不能再放宽的底线」。
