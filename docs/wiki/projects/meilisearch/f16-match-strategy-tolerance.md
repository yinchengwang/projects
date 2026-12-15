---
project: meilisearch
feature: match-strategy-tolerance
title: 匹配策略与容错等级：查询词能被放宽多少，拼写又能错几个字母
page_type: feature
schema_version: 2
refs:
  - path: crates/meilisearch/src/search/mod.rs
    symbols: [MatchingStrategy, matching_strategy, prepare_search]
  - path: crates/meilisearch/src/search/ranking_rules.rs
    symbols: [RemoveWords, MatchingStrategyAll]
  - path: crates/milli/src/index.rs
    symbols: [MatchingStrategy, DEFAULT_MIN_WORD_LEN_ONE_TYPO, DEFAULT_MIN_WORD_LEN_TWO_TYPOS, PrefixSearch]
  - path: crates/milli/src/search/mod.rs
    symbols: [TermsMatchingStrategy, build_dfa, LEVDIST0, LEVDIST1, LEVDIST2]
  - path: crates/milli/src/search/new/query_term/parse_query.rs
    symbols: [number_of_typos_allowed, make_ngram]
  - path: crates/milli/src/search/new/query_term/compute_derivations.rs
    symbols: [compute_fully_if_needed, find_one_typo_derivations, find_one_two_typo_derivations]
  - path: crates/milli/src/search/new/query_graph.rs
    symbols: [removal_order_for_terms_matching_strategy, removal_order_for_terms_matching_strategy_last, removal_order_for_terms_matching_strategy_frequency, is_mandatory]
  - path: crates/milli/src/search/new/mod.rs
    symbols: [resolve_maximally_reduced_query_graph]
  - path: crates/milli/src/search/new/graph_based_ranking_rule.rs
    symbols: [GraphBasedRankingRule, Typo, TermsMatchingStrategy]
---

# 匹配策略与容错等级：查询词能被放宽多少，拼写又能错几个字母

## 先讲个场景

用户在一个商品库里搜 `wireless bluetooth headphones`。库存里有的商品标题三个词齐全，有的只有 `bluetooth headphones`，有的写成 `bluetooh headphones`（拼错一个字母）。这三个商品该不该命中、又该排什么顺序，由两组看似无关、实际在同一条查询链上协作的开关决定：一组是 `matchingStrategy`，它决定「三个查询词必须全中，还是可以丢掉靠后的词」；另一组是 `minWordSizeForTypos`，它决定「多长的词才允许拼错一两个字母」。前者作用在查询图的节点删除上，把「必须匹配几个词」变成图的可选路径；后者作用在词项的派生集合上，决定每个词除了精确形还挂了哪些错拼形。两者最后都在排名规则里汇合：words 规则数命中了几个词，typo 规则数每个命中用了几个容错。理解这一页，就理解了 Meilisearch 为什么既能「放宽匹配」又不至于「放宽到全是噪声」。

## 一句话职责

用 `matchingStrategy` 决定结果不足时按什么顺序放宽查询词（last / all / frequency），用 `minWordSizeForTypos` 按词长决定每个词允许 0、1 还是 2 个编辑距离，两者分别作用于查询图节点与词项派生集合，再由 words 与 typo 两条排名规则消费。

## 机制是什么

### 两个开关，两个层次

`matchingStrategy` 是查询级开关，取值为 `last`、`all`、`frequency`，默认 `last`。它回答的问题是「一个文档最少要命中几个查询词才算匹配」。默认 `last` 表示：先要求全部命中，结果不够时从最后一个词开始依次放宽；`all` 表示所有词都必须命中，不放宽；`frequency` 表示先放宽最常出现的词，保留罕见的区分词。`minWordSizeForTypos` 是设置级开关，含 `oneTypo` 与 `twoTypos` 两个阈值，默认分别是 5 与 9。它回答的问题是「一个词要多长，才允许它拼错」。短词如 `tv` 不容错，中等长度如 `phone` 容一个错，长词如 `headphones` 容两个错。

### 两者作用在不同数据结构上

匹配策略作用于 `QueryGraph` 的节点：它不改变图里有哪些词，而是给每个节点标上「删除成本」——成本越低的节点越先被当作「可跳过」。`Typo` 与 `Words` 等基于图的排名规则在切桶时读取这些成本，把「跳过了哪些词」编码进桶的代价。容错等级作用于 `QueryTerm` 的派生集合：它决定 `max_levenshtein_distance` 是 0、1 还是 2，进而决定零容错之外的 `one_typo`、`two_typo` 子项要不要计算、用哪个 DFA 扫字典。两者一个管「词的数量」，一个管「词的写法」，互不干扰却又在排序时叠加。

### 容错用 Levenshtein DFA 在字典上扫

容错的实现方式是 `build_dfa(word, typos, is_prefix)`：按 0、1、2 三档分别用 `LEVDIST0`、`LEVDIST1`、`LEVDIST2` 构造自动机，前缀模式再套一层 `build_prefix_dfa`。查派生词时，它把自动机与「首字母相同」的 `StartsWith(Str)` 取交集，在词的 FST 上流式搜索，对每个候选取自动机的距离值分类成零、一、两容错。首字母不同的错拼被归为两容错——因为首字母改了通常意味着两个编辑步骤。每个档位有独立上限（1000/150/50 一类的候选上限），达到就停止扫描。

<figure class="wiki-viz" data-viz="meilisearch-match-strategy-tolerance-matrix" data-kind="matrix-grid" data-title="匹配策略与容错等级的组合矩阵"></figure>

## 数据结构长什么样

### 两组开关如何汇合

虽然一个决定「几个词要中」，另一个决定「词怎么写都算中」，两者最后都在查询图上碰头：容错扩大了每个节点能匹配的词形，匹配策略决定这些节点里哪些可以跳过。这种分层让「放宽词数」和「放宽写法」可以独立调节，而不用为每种组合写一套搜索逻辑。

### MatchingStrategy：两份重复的枚举

`MatchingStrategy` 定义了两次：一次在 `crates/meilisearch/src/search/mod.rs`（带 `#[routes::request(no_error, proxied)]`），一次在 `crates/milli/src/index.rs`（带 `#[routes::request(no_error, setting)]`）。源码注释直说这是「不幸的重复」——milli 不能依赖 meilisearch，否则会循环引用。两个枚举都只有 `Last`、`All`、`Frequency` 三个变体，`Last` 是默认。服务层在 `SearchQuery` 里声明 `matching_strategy`，由 `prepare_search` 刷进引擎的 `TermsMatchingStrategy`——名字变了，语义一一对应。

### TermsMatchingStrategy：引擎里的三态

引擎侧的 `TermsMatchingStrategy` 同样有 `Last`、`All`、`Frequency` 三态，`From<MatchingStrategy>` 实现逐项映射。它出现在两个地方：一是 `Search` 结构体的 `terms_matching_strategy` 字段，由 `prepare_search` 从请求刷进去；二是 `GraphBasedRankingRule` 的可选字段 `Option<TermsMatchingStrategy>`——注意只有 words 等少数规则传了它，typo、exactness 等规则传的是 `None`。这个差异很关键：匹配策略主要改变 words 规则的桶代价，而不是全局地改所有规则。

### 容错预算：词长到编辑距离的映射

`number_of_typos_allowed` 返回一个闭包，它读三个索引设置：`authorize_typos`（是否允许容错的总开关）、`min_word_len_one_typo`、`min_word_len_two_typos`，再加 `exact_words` 这个 FST（在里面的词不允许容错）。闭包的逻辑是：若总开关关闭、词长小于一容错阈值、或词在 exact_words 里，返回 0；否则若词长小于两容错阈值，返回 1；否则返回 2。默认阈值 5 与 9 定义在 `crates/milli/src/index.rs`，与 `meilisearch-types` 的设置默认值保持一致。

### QueryTerm 的三档派生槽

每个 `QueryTerm` 有 `max_levenshtein_distance` 字段与 `zero_typo`、`one_typo`、`two_typo` 三个派生槽，后两个是 `Lazy` 类型——默认未初始化，只有 `compute_fully_if_needed` 判断需要时才算。`compute_fully_if_needed` 的规则是：若最大容错不超过 1 且 one_typo 未初始化，就只算 one_typo、把 two_typo 设为空；若最大容错大于 1 且 two_typo 未初始化，就算 one_typo 与 two_typo 两者。这个惰性设计很重要：词在 exact_words 里或太短时，容错预算是 0，就不会去扫两档 DFA，省下大量计算。

### 删除成本与强制节点

`removal_order_for_terms_matching_strategy` 把节点按「删除成本」分组装进 `BTreeMap<u16, SmallBitmap<QueryNode>>`。每个词的成本来自策略函数：`last` 用「1 + 最后一个词序号 − 当前词序号」，越靠后的词成本越低；`frequency` 用词的文档频率排序，越常见成本越低。特殊的节点是「强制节点」——`term_subset.is_mandatory()` 为真，或 `original_phrase()` 有值（属于引号短语）的节点永不进入删除列表。最后，如果整张图没有强制节点，代码会 `res.pop()` 丢掉成本最低的那一组，保证至少留一个词必须匹配——否则所有词都能被删空，查询就退化成全匹配了。

<figure class="wiki-viz" data-viz="meilisearch-match-strategy-tolerance-machine" data-kind="step-machine" data-title="从查询串到删除成本分组的匹配策略计算步骤"></figure>

## 怎么实现的

### 服务层：三个辅助函数与默认 last

服务层在 `SearchQuery` 里声明 `matching_strategy: MatchingStrategy`（`#[request(default, error = ...)]`，缺省走 `Last`），由 `prepare_search` 一行 `search.terms_matching_strategy(query.matching_strategy.into())` 刷进引擎。`MatchingStrategy` 与 `TermsMatchingStrategy` 一一对应，`Last` 是 `#[default]`；大多数请求什么都不写就得到「从后往前放宽」。这个默认值经过权衡：用户输入的词序通常是从泛到具体（如 `wireless bluetooth headphones`），最后一个词最具体、最可能是用户在补充限定，所以先放宽它损失最小。`crates/meilisearch/src/search/ranking_rules.rs` 里还有一个 `RemoveWords::MatchingStrategyAll` 变体，专门记录「因为策略是 all 而移除查询词」的排名规则预览。

### 策略进入查询图：maximally reduced graph

`resolve_maximally_reduced_query_graph` 是策略真正生效的地方。它克隆一张查询图，按策略算出要删的节点：`Last` 调 `removal_order_for_terms_matching_strategy_last`，`Frequency` 调 `removal_order_for_terms_matching_strategy_frequency`（要读每个词的文档频率），`All` 直接给空列表。随后 `graph.remove_nodes_keep_edges(&nodes_to_remove)` 删除节点但保留「跨过被删节点」的边——这让删掉中间词后，前后的词仍然相邻。这张「最大化放宽」的图只用来算初始候选位图 `compute_query_graph_docids`：它给出「最宽松的匹配集合」，后面的排名规则再在这个集合里按严格程度切桶。

### 排名规则里的删除成本

在 `GraphBasedRankingRule::start_iteration` 里，匹配策略被用于给图的节点算 `removal_cost`。当规则带 `terms_matching_strategy`（目前主要是 words 规则）时，代码调对应的 `removal_order_*`，把每一批可删节点记上成本 1，并把已删节点累积进 `forbidden_nodes`；`All` 策略则所有节点成本为 `None`（不可删）。这些成本进入 `RankingRuleGraph::build`，被转成路径代价。于是 words 规则的桶按「命中了几个词」切分：全命中的文档在成本最低的桶，少命中一个的文档在成本更高的桶。策略在这里决定的是「少命中允许的惩罚」，而不是简单过滤。

### 容错扫描：两条 DFA 路径

容错派生有两条路径。`find_one_typo_derivations` 用在预算为 1 时：用 `build_dfa(word, 1, is_prefix)` 与首字母约束求交，在 FST 上扫，把距离恰为 1 的候选收进 `one_typo_words`，上限 `MAX_ONE_TYPO_COUNT`。`find_one_two_typo_derivations` 用在预算为 2 时：把「首字母不同的 1 容错」与「首字母相同的 2 容错」两个自动机取并，一次扫描同时收 one_typo 与 two_typo 两组候选；首字母不同的候选一律算两容错。两条路径都在候选数达到上限时提前 `break`，这是为什么超长常用词在不同数据分布下派生结果可能不同——截断即不确定性。

### ngram 的预算传递

`make_ngram` 把相邻词拼成组合词时，容错预算要跟着调整：`max_nbr_typos = number_of_typos_allowed(ngram_str).saturating_sub(terms.len() as u8 - 1)`。原因是 ngram 由多个原词拼成，每个原词本身可能已经用了容错，留给组合词的剩余预算要减去这些消耗，且不能为负（`saturating_sub`）。例如两个词各允许 1 容错，拼成的 ngram 就只剩 0 容错。这条细节让「拼错 + 连写」的组合不会叠加出过多候选。

### 词数统计与强制节点的相互作用

`words_in_phrases_count` 统计查询图里所有短语节点的词数，`start_iteration` 用它调整 `next_max_cost`——因为短语里命中一个词就要算命中整段短语，桶的最大成本要把这段长度考虑进去。同时 `removal_order_for_terms_matching_strategy` 把带短语的节点当强制节点，不参与删除。这两处合起来的语义是：引号包裹的短语是一个不可分割的匹配单元，既不能被匹配策略拆开放宽，也要在 words 计数里按词数加权。

<figure class="wiki-viz" data-viz="meilisearch-match-strategy-tolerance-flow" data-kind="flow-chart" data-title="策略与容错设置走向候选集合与切桶的分叉流程"></figure>

## 一次操作里数据怎么变

看一个索引上的三次搜索。索引有三个词：`wireless`、`bluetooth`、`headphones`，`minWordSizeForTypos` 是默认的 `{oneTypo: 5, twoTypos: 9}`，`authorize_typos` 为真，`exact_words` 为空。

**请求一：默认 last，三个词拼对一个。** `q="wireless bluetooth headphones"`。三个词都超过 9 个字符，`number_of_typos_allowed` 给每个词 2 容错。查询图有三个 Term 节点。`resolve_maximally_reduced_query_graph` 在 `last` 策略下算删除顺序：`headphones` 成本最低、`bluetooth` 次之、`wireless` 最高；若没有强制节点，成本最低那一组会被 pop 掉，所以至少保留 `wireless`。初始候选是「命中 wireless 即可」的集合。words 规则切桶时，三个词全中的文档进第一桶，少一个的进更贵的桶。结果里三个词齐全的商品排最前。

**请求二：改成 all。** 同样查询，`matchingStrategy=all` 让删除列表为空，初始候选就是三个词全中的文档。那个只有 `bluetooth headphones` 的商品直接不进候选，无论它其他方面多相关。策略在这里从「放宽后仍给低分」变成了「硬门槛」。

**请求三：frequency 策略。** 假设 `wireless` 出现在 90% 的文档里，`bluetooth` 出现在 5%，`headphones` 出现在 10%。`removal_order_for_terms_matching_strategy_frequency` 先给每个词查文档位图算频率，把它们按频率降序排：`wireless` 最常出现、成本最低、最先被放宽；`bluetooth` 最罕见、成本最高、最后才放宽。结果里「命中 bluetooth 但没写 wireless」的商品能进入候选，而「只有 wireless」的商品被优先排除——罕见词被当作更有区分度的锚点。

再看容错的变化。把查询改成 `q="bluetooh headphones"`（`bluetooth` 少了一个 o）。该词 9 个字符，恰好达到两容错阈值，预算为 2。`compute_fully_if_needed` 触发两档派生：`find_one_two_typo_derivations` 用首字母不同的 1 容错自动机与首字母相同的 2 容错自动机求并，在 FST 上扫，把 `bluetooth` 收进 one_typo 集合（改动一个字母，首字母相同）。typo 排名规则再按「用了几个容错」切桶：精确命中 `bluetooth` 的文档在零容错桶，误拼命中 `bluetooth` 的文档在一容错桶，前者排在前面。

若把 `minWordSizeForTypos.oneTypo` 调到 12，9 个字符的 `bluetooh` 低于阈值，预算变 0，派生集合只有精确形，误拼完全不命中——这就是「容错等级」对用户可感知的直接效果。若同时把这个词加进 `exact_words` FST，即使词长足够也不容错，用来保护品牌名或专有名词不被误匹配。

## 关键取舍

### last 作为默认：便利与语义偏移

默认 `last` 让用户少输入一个词仍有结果，符合「搜索框逐步补充限定词」的直觉。代价是词序有了语义——同样的词换个顺序，匹配的宽松程度可能不同。这个取舍偏向「少给结果不如多给结果」，把精确性交给排序而非过滤。

### 惰性容错计算 vs. 一次算全

`compute_fully_if_needed` 只在必要时算 typo 派生，短词与 exact_words 里的词完全跳过 DFA 扫描。代价是派生结果依赖惰性时序，读代码时要留意 `Lazy` 状态；收益是大多数正常拼写的查询不会付两档扫描的代价。

### 强制节点防止空查询

`removal_order_for_terms_matching_strategy` 在没有强制节点时丢掉最低成本组，保证至少留一个词。这是一个防御性设计：否则 `all` 之外的策略可能把所有词删光，把查询变成占位搜索，结果与用户意图完全不符。

### 候选上限带来的不确定性

typo 派生的三档上限让扫描在海量候选时提前停。收益是延迟可控；代价是「同一查询在不同字典分布下可能命中不同集合」。这与 f15 里同义词的两个上限是同一种取舍——可观测性被降级，换来确定性的延迟上界。

## 边界与常见误解

**误解一：以为 `matchingStrategy` 是硬过滤。** 默认 `last` 不是——它通过切桶代价影响排序，少命中的词仍可能出现在结果里。`all` 才是硬门槛。

**误解二：以为三个策略作用在排名规则上。** 它们主要作用在 words 规则：`GraphBasedRankingRule::new` 中只有部分规则传了 `Option<TermsMatchingStrategy>`，typo 等规则传的是 `None`。

**误解三：以为容错是按整个查询统一算的。** 不是。每个词由 `number_of_typos_allowed` 单独算预算，短词不容错、长词容错，exact_words 里的词永不容错。

**误解四：以为首字母拼错算一容错。** 算两容错。`find_one_two_typo_derivations` 明确把首字母不同的候选归进 two_typo。

**误解五：以为 ngram 继承原词的全部容错。** 不是，它要减去组成词的个数：`saturating_sub(terms.len() - 1)`，两词 ngram 的预算比原词少 1。

**误解六：以为引号短语能被匹配策略拆开放宽。** 不能。带 `original_phrase` 的节点是强制节点，永不进入删除列表，且在词数统计里按短语长度加权。

**误解七：以为 `All` 策略下删除成本全是 0。** 是 `None`（不可删），不是 0。`All` 直接给 `query_graph.nodes.map(|_| None)`，节点没有删除成本。

**误解八：以为两份 `MatchingStrategy` 枚举是意外重复。** 是刻意的：milli 不能依赖 meilisearch，否则循环引用，源码注释明确写了这一点。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/meilisearch/src/search/mod.rs` | `MatchingStrategy` / `matching_strategy` | 服务层策略枚举与查询字段 |
| `crates/milli/src/index.rs` | `MatchingStrategy` / `DEFAULT_MIN_WORD_LEN_TWO_TYPOS` | 引擎层枚举与容错默认阈值 |
| `crates/milli/src/search/mod.rs` | `TermsMatchingStrategy` / `build_dfa` | 引擎三态与三档自动机 |
| `crates/milli/src/search/new/query_term/parse_query.rs` | `number_of_typos_allowed` / `make_ngram` | 词长到容错预算的映射与 ngram 预算传递 |
| `crates/milli/src/search/new/query_term/compute_derivations.rs` | `compute_fully_if_needed` / `find_one_two_typo_derivations` | 惰性派生与两档扫描 |
| `crates/milli/src/search/new/query_graph.rs` | `removal_order_for_terms_matching_strategy` | 删除成本分组与强制节点 |
| `crates/milli/src/search/new/mod.rs` | `resolve_maximally_reduced_query_graph` | 策略驱动的图删点与初始候选 |
| `crates/milli/src/search/new/graph_based_ranking_rule.rs` | `GraphBasedRankingRule` / `Typo` | 策略进入桶代价 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli/src/search/new/query_graph.rs` 的删除成本与 `crates/milli/src/search/new/query_term` 的容错派生。
- [Meilisearch 官方文档：匹配策略](https://www.meilisearch.com/docs/reference/api/search#matching-strategy)：`last` / `all` / `frequency` 的对外语义。
- [Meilisearch 官方文档：拼写容错](https://www.meilisearch.com/docs/reference/api/settings#min-word-size-for-typos)：`oneTypo` / `twoTypos` 阈值配置。
- [Levenshtein automata](https://github.com/BurntSushi/levenshtein-automata)：三档 DFA 的构造与距离判定。

## 与主核 / AI 的关系

主核 `engine/db/` 的全文检索用 BM25 单公式排序，没有「放宽匹配词数」这一层；meilisearch 的匹配策略与容错等级提供了两条可直接借用的思路。

1. **把「放宽程度」编码进排序代价而不是硬过滤。** 默认 `last` 让少命中的词仍进结果但排后面，避免「用户少写一个词就零结果」。agent 做检索工具时，同样可以让召回宽松、把严格性交给重排，而不是在入口就把候选砍光——这对关键词不完整的用户查询尤其重要。
2. **容错预算按词长与白名单分级。** 短词不容错、长词容两错、专有名词用 exact_words 保护，避免了全局统一阈值「短词误匹配、长词拼不错」的两难。agent 做模糊匹配时，也应按 token 长度与领域白名单分配不同的编辑距离预算，而不是一刀切。
3. **惰性计算加候选上限**：typo 派生只在需要时算、每档有上限，延迟可控但结果有截断不确定性。agent 系统做模糊扩展或同义扩展时也应该设上限，并把「因上限被丢弃的候选」记进日志，避免把不确定性藏在静默截断里。
