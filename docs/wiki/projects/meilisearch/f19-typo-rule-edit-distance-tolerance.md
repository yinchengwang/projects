---
project: meilisearch
feature: typo-rule-edit-distance-tolerance
title: Typo 规则与编辑距离容错：错一两个字母怎么在字典里展开，又怎么按词长分桶
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/search/new/ranking_rule_graph/typo/mod.rs
    symbols: [TypoGraph, TypoCondition, resolve_condition, build_edges, rank_to_score]
  - path: crates/milli/src/search/new/query_term/parse_query.rs
    symbols: [number_of_typos_allowed, make_ngram]
  - path: crates/milli/src/search/new/query_term/compute_derivations.rs
    symbols: [compute_fully_if_needed, find_one_typo_derivations, find_one_two_typo_derivations]
  - path: crates/milli/src/search/new/query_term/mod.rs
    symbols: [QueryTermSubset, max_typo_cost, NTypoTermSubset]
  - path: crates/milli/src/search/mod.rs
    symbols: [build_dfa, LEVDIST0, LEVDIST1, LEVDIST2, TermsMatchingStrategy]
  - path: crates/milli/src/score_details.rs
    symbols: [Typo, from_rank, rank]
---

# Typo 规则与编辑距离容错：错一两个字母怎么在字典里展开，又怎么按词长分桶

## 先讲个场景

用户在搜索框里敲「bluetooh headphnes」，两个词都拼错了。如果引擎只做精确匹配，这次搜索会返回空——用户看到一个冷冰冰的「没有结果」。Meilisearch 的处理分两层：第一层在查询解析阶段，为每个词算出它「允许错几个字母」，再用有限状态自动机在词项字典里把错拼扩展成一组成对的候选词形——`bluetooh` 找到 `bluetooth`，`headphnes` 找到 `headphones`。第二层在排名阶段，Typo 规则把候选文档按「用了几个容错命中」切成桶：两个词都精确命中的文档进第一桶，有一个词靠一个容错命中的进第二桶，靠两个容错命中的排更后。这样用户既不会因为拼写错误一无所获，也不会让错拼结果盖过精确结果。理解这条链，要同时看清三件事：容错预算怎么按词长算、错拼词形怎么通过自动机在字典 FST 上扫出来、以及 Typo 规则怎么把这些派生组织成一条降序的漏斗。

## 一句话职责

把每个查询词按词长允许的编辑距离展开成零、一、两容错三组候选词形，再由 Typo 排名规则按命中实际用了几个容错把候选文档切成有序桶。

## 机制是什么

### 容错的两条链：派生与排名

容错这件事横跨两个阶段。查询解析阶段负责「把错拼词变成一组可能的正确词形」：`number_of_typos_allowed` 按词长给出预算，`compute_derivations` 用自动机在字典上扫出派生词，填进 `QueryTerm` 的 `zero_typo`、`one_typo`、`two_typo` 三个槽。排名阶段负责「按用了几个容错给文档分档」：Typo 规则在词图上为每个词节点建三类边，分别对应零容错、一容错、两容错命中，按容错数给边定成本，成本相同的一批路径合成一个桶。前者是「能匹配什么」，后者是「匹配得多好」，两者共享同一套派生数据。

### 编辑距离与三档自动机

容错的实现基于 Levenshtein 编辑距离——把一个词改成另一个词所需的最少插入、删除、替换次数。`crates/milli/src/search/mod.rs` 的 `build_dfa(word, typos, is_prefix)` 按 `typos` 取 `LEVDIST0`、`LEVDIST1`、`LEVDIST2` 三档自动机；前缀模式再套一层 `build_prefix_dfa`。扫描时把自动机与「首字母相同」的约束取交，在词项 FST 上流式搜索，对每个候选取自动机的距离值分类。首字母不同的错拼被归为两容错，因为改首字母通常要两步编辑。三档预算上限让扫描在候选过多时提前停止。

### 按词长分级，而非一刀切

`number_of_typos_allowed` 返回一个闭包，读 `authorize_typos` 总开关与 `min_word_len_one_typo`、`min_word_len_two_typos` 两个阈值（默认 5 与 9）：总开关关、词太短或词在 `exact_words` 里就给 0；词长小于 9 给 1；否则给 2。这条规则背后是误匹配的权衡——短词如 `tv` 改一个字母就成了另一个常见词，容错只会制造噪声；长词如 `headphones` 错一两个字母仍高度可辨，容错能显著挽回用户体验。

### Typo 是第二优先级

`criterion.rs` 的默认规则清单把 Typo 放在 Words 之后、Proximity 之前。这意味着引擎先在「命中了几个词」的桶里分档，再在每档内部按「用了几个容错」细分。一个命中两个词但有一个靠容错、另一个精确的文档，会排在「两个词都精确命中」之后，但排在「只命中一个词但精确」之前——因为 Words 的档位比 Typo 更高位。理解这个层级，才能明白为什么 Typo 规则的输入 universe 已经是 Words 切出的某个桶。

<figure class="wiki-viz" data-viz="meilisearch-typo-rule-dfa-expand-tree" data-kind="tree-ops" data-title="错拼词按编辑距离在字典 FST 上展开成派生词树的路径"></figure>

## 数据结构长什么样

### TypoGraph 与 TypoCondition

`TypoGraph` 是空枚举标记类型，真正的数据在 `TypoCondition`：它包一个 `LocatedQueryTermSubset` 加一个 `nbr_typos: u8`。前者是带位置与词元编号的词子集，后者记录这个条件对应几容错。同一个词节点在 Typo 图上会对应最多三条边、也就是三个 `TypoCondition`，分别装零、一、两容错的子集。这个结构让「词的哪档派生」成为图上的一条独立条件，可以被单独解析成位图、单独打分。

### QueryTerm 的三档派生槽

`QueryTerm` 持有 `max_levenshtein_distance` 与 `zero_typo`、`one_typo`、`two_typo` 三个槽，后两个是 `Lazy<T>`——默认 `Uninit`，只有 `compute_fully_if_needed` 判定需要时才算。`ZeroTypoTerm` 装原词精确形、前缀命中、短语与同义词；`OneTypoTerm` 装一个编辑距离的候选词；`TwoTypoTerm` 装两个编辑距离的候选词。`QueryTermSubset` 则持这三类子集的某种选取（`NTypoTermSubset`），Typo 规则建边时通过清空某些子集，让每条边只保留某一档。

### max_typo_cost：一个词实际有几档

`QueryTermSubset::max_typo_cost` 决定一个词节点在 Typo 图上最多有几档边。它读原词的 `max_levenshtein_distance`：为 0 时，若词允许拆分成多个词（ngram）就返回 1，否则 0；为 1 时，若 `one_typo_subset` 为空返回 0，否则 1；为 2 时，看 `two_typo_subset` 是否非空决定 2，再看 `one_typo_subset` 决定 1，否则 0。这个「实际档数」可能小于预算上限——比如一个长词恰好在字典里没有任何一容错或两容错派生，图里就只建零容错一条边，省掉无意义的档位。

### 容错预算闭包

`number_of_typos_allowed` 返回的闭包捕获四个量：`authorize_typos`、`min_word_len_one_typo`、`min_word_len_two_typos`、`exact_words` FST。它按字符数（不是字节数）判断词长，用 `chars().count()`。这个细节对中文、emoji 等多字节字符很重要——容错预算按可见字符算，不会因为 UTF-8 编码长度而误判。

### Typo 分数结构

`score_details.rs` 的 `Typo { typo_count, max_typo_count }` 提供 `rank()` 与 `from_rank()` 互逆转换。`rank()` 把容错数反转为排名：`rank = (max_typo_count + 1) - typo_count`，于是零容错得到最高 rank、两容错得到较低 rank。`from_rank` 则从 rank 反推回容错数。这个反转让「用的容错越少排名越高」直接表达在 Rank 的语义里，和 Words 的「命中越多越高」同构。

### 从派生槽到边条件的转换链

把这几块数据结构串起来看，容错信息经历三次形态变化：解析阶段把它记成 `QueryTerm.max_levenshtein_distance` 这个预算数字；惰性展开阶段把它变成 `one_typo_subset`、`two_typo_subset` 里实际的候选词形；建边阶段再通过清空其他档，把每个子集裁成一条 `TypoCondition { term, nbr_typos }` 边。同一份派生数据因此既能回答「字典里有哪些错拼形」，也能回答「这一档命中带来多少代价」。理解这条转换链，就能看懂为什么 Typo 规则不需要自己扫描字典——它消费的是解析阶段已经备好的派生槽。

<figure class="wiki-viz" data-viz="meilisearch-typo-rule-cost-gate" data-kind="flow-chart" data-title="按词长、总开关与精确词表决定一个词允许几容错的分支"></figure>

## 怎么实现的

### parse_query 里的预算分配

查询串经过分词后，`parse_query` 为每个词调 `number_of_typos_allowed` 得到预算，再用它构造 `QueryTerm`。预算决定 `max_levenshtein_distance`：为 0 的词不派生任何错拼形，为 1 或 2 的词则登记相应档位。这一步只记录「允许几容错」与词的原始形态，真正的派生词形要等 `compute_fully_if_needed` 才展开——这个惰性设计让大多数拼写正确的查询不付扫描代价。

### compute_fully_if_needed 的惰性展开

`Interned<QueryTerm>::compute_fully_if_needed` 检查 `max_levenshtein_distance`：若不超过 1 且 `one_typo` 未初始化，就调 `initialize_one_typo_subterm` 只算一档，并把 `two_typo` 设为空的已初始化值；若大于 1 且 `two_typo` 未初始化，就调 `initialize_one_and_two_typo_subterm` 同时算两档。注意预算为 0 的词也可能因为「可拆分词」（ngram）而需要一档派生——代码注释明确说「even if max_nbr_typo is 0 because of split words」。这组断言保证后续 Typo 规则读取派生槽时，槽要么已初始化、要么明确为空，不会出现未计算的 `Lazy::Uninit`。

### 一容错的扫描路径

`find_one_typo_derivations` 用在预算为 1 时。它取全局词项 FST，用 `build_dfa(word, 1, is_prefix)` 构造一容错自动机，与 `StartsWith(Str::new(get_first(word)))` 取交，在 FST 上流式搜索。对每个候选，用自动机的 `distance(state)` 判定编辑距离：为 0 的跳过、为 1 的收进 `one_typo_words`，达到 `MAX_ONE_TYPO_COUNT` 就停止。首字母相同这个约束把搜索空间限制在以同一字母开头的词上——因为一容错且首字母相同意味着只改了后面的字母，首字母改动的错拼要归到两容错档。

### 两容错的合并扫描路径

`find_one_two_typo_derivations` 用在预算为 2 时，一次扫描同时收一容错与两容错两组。它构造两个自动机取并：`first` 是「首字母不同的一容错」（一容错自动机与首字母约束的补集求交），`second` 是「首字母相同的两容错」（两容错自动机与首字母约束求交）。扫描时若候选首字母与原词不同且两容错组未满，就直接归进两容错——注释说明「the typo is on the first letter, we know the number of typo is two」；否则用 second_dfa 的距离分类成 1 或 2。两组上限都达到就提前 `break`。这个合并扫描用一次遍历覆盖了两种情形，比分两次扫更高效。

### 首字母约束的正确性

首字母约束不是随意优化，而是有编辑距离的数学依据：若两词首字母不同，至少要把第一个字母替换掉，若再加上其他位置的改动，总编辑距离往往达到 2。引擎把「首字母不同」的候选一律算两容错，避免把它们错误地当作一容错高分命中。这也是 f16 提到的「首字母拼错算两容错」这一常见误解的来源——它是有意的设计而非疏漏。

### Typo 规则的 build_edges：三类边

`TypoGraph::build_edges` 为一个词节点建边。它先算 `base_cost = term_ids.len() - 1`——ngram 由多个词拼成，2-gram 相当于 1 个容错、3-gram 相当于 2 个，所以基础成本按词元数减一。然后循环 `nbr_typos` 从 0 到 `max_typo_cost`：每档克隆词子集，清空其他两档只保留当前档——`0` 清掉 one/two，`1` 清掉 zero/two，`2` 清掉 zero/one。最后把边成本设为 `nbr_typos + base_cost`，条件设为带该档子集的 `TypoCondition`。这样零容错边成本最低、两容错边成本最高，ngram 还会额外叠加基础成本。

### resolve_condition 与位图解析

每条 Typo 边的条件最终通过 `resolve_condition` 解析成文档位图。它调 `compute_query_term_subset_docids(ctx, Some(universe), &term.term_subset)`——因为边子集已经被清空成只含某一档，这里求出的位图就是「用这一档容错命中这个词的文档集合」，且被限制在传入的 universe 内。这个函数把单字词、短语、前缀三类派生分别取位图求并，最后与 universe 求交，保证不越过父桶边界。于是 Typo 规则不需要自己碰 FST 或位图库，只负责组织边与档位。

### next_bucket 的分桶与打分

图框架的 `next_bucket` 按成本档枚举路径。对 Typo 而言，成本等价于「这一路径累计用了几个容错加 ngram 基础成本」。成本最低的路径——所有词都走零容错边——构成第一桶；每多用一个容错就进入更高成本档。桶产出时用 `rank_to_score` 把路径 rank 折算成 `ScoreDetails::Typo(Typo::from_rank(rank))`，记录的正是「用了几个容错、最多能用几个」。桶的 `query` 用 `build_from_paths` 只保留实际用到的子图，交给子规则继续细分。

### 死端缓存与长查询的可扩展性

和所有图规则一样，Typo 规则用 `dead_ends_cache` 记住「某条件在当前 universe 下为空」与「某前缀之后接某词无结果」。当一个错拼派生在候选里完全没人命中，对应边会被标记死端并从图上删掉，后续档位不再枚举它。对多词查询而言，档位组合数随词数指数增长，死端缓存让已经证明无结果的组合被剪掉——这是 Typo 规则在长查询上保持可用的关键。

### ngram 的预算传递

`make_ngram` 把相邻词拼成组合词时，容错预算要减去组成词的个数：`max_nbr_typos = number_of_typos_allowed(ngram_str).saturating_sub(terms.len() - 1)`。这与 Typo 规则的 `base_cost` 相呼应——ngram 本身已经包含了若干个词的容错消耗，图边成本再加基础成本，避免「拼错 + 连写」叠加出过多候选。这条细节让组合词的容错不会比拆分后的原词更宽松。

<figure class="wiki-viz" data-viz="meilisearch-typo-rule-strictness-curve" data-kind="curve-plot" data-title="容错严格度与召回、误匹配噪声、查询延迟的变化曲线"></figure>

## 一次操作里数据怎么变

看一次具体搜索。索引里搜 `bluetooh headphnes`，两词都拼错一处，默认阈值 `{oneTypo: 5, twoTypos: 9}`，`authorize_typos` 为真，`exact_words` 为空。

**派生阶段。** `bluetooh` 与 `headphnes` 都是 8 个字符，小于两容错阈值 9、不小于一容错阈值 5，所以每个词预算为 1。`compute_fully_if_needed` 因预算不超过 1，只算一档派生：`find_one_typo_derivations` 用一容错自动机在字典上扫，`bluetooh` 找到 `bluetooth`、`headphnes` 找到 `headphones`，分别收进各自的 `one_typo_subset`。两档子集被设为空。

**Words 先切桶。** 两个词在查询图里各是一个节点。Words 规则先按命中词数分桶：两个词都（以某种容错）命中的文档进最高档。假设有 400 篇。这 400 篇成为 Typo 规则的输入 universe。

**Typo 分桶。** Typo 规则为每个词建三条边，但 `max_typo_cost` 因两档子集为空而只返回 1，所以实际只建零容错边（成本 0）与一容错边（成本 1）两条。成本 0 的路径要求两个词都精确命中——但库里没有 `bluetooh` 与 `headphnes` 这两个精确词形，这条路径位图为空，被死端缓存标记并删边。成本 1 的路径允许一个词走一容错：两个词分别靠 `bluetooth`、`headphones` 命中，得到 400 篇，构成第一桶。这些文档的 Typo 分数记为「用了 1 个容错」，排在结果里。

**换成精确查询。** 若用户改搜 `bluetooth headphones`，派生阶段两词预算仍为 1，但字典里存在精确形，零容错边能命中。成本 0 的路径直接得到全部候选，Typo 第一桶就是零容错文档，排在前面——错拼的那批文档即使也在候选里，也会落到更高成本档，被压到后面。

**调高阈值。** 若把 `oneTypo` 调到 12，8 个字符的错拼词预算变 0，派生集合只有精确形，`bluetooh` 在字典里找不到精确匹配，两词都没命中，搜索直接返回空。这就是「容错等级」在用户侧最直接的效果：阈值决定错拼能不能被挽回。

**保护品牌词。** 若把 `bluetooth` 加进 `exact_words` FST，即使词长足够，预算也会被 `number_of_typos_allowed` 判为 0——品牌名不会被误拼命中。这是防止专有名词被噪声匹配的常用手段。

## 关键取舍

### 惰性派生 vs. 全量展开

`compute_fully_if_needed` 只在预算允许时才算错拼派生，短词与 exact_words 里的词完全跳过 DFA 扫描。代价是派生结果依赖 `Lazy` 状态，读代码要留意初始化时序；收益是大多数拼写正确的查询完全不付两档扫描的代价。

### 首字母约束的精度与边界

把首字母不同的候选一律算两容错，抑制了大量误匹配噪声，代价是「首字母单字母拼错」会被判成两容错档、排得更靠后。这是用召回换精度：宁可让错拼结果靠后，也不让它盖过正确命中。

### 候选上限与不确定性

一容错、两容错各有派生上限，扫描达到上限就停。收益是延迟可控；代价是同一个错拼词在不同字典分布下可能找到不同的派生集合——截断即不确定性，这与同义词上限是同一种取舍。

### ngram 基础成本的保守性

ngram 边叠加 `base_cost`，让组合词的容错不会比拆分原词更宽松。代价是连写词的可容错空间被压缩；收益是避免「拼错 + 连写」叠加出过多候选。这是偏向精确性的保守选择。

## 边界与常见误解

**误解一：以为容错是按整个查询统一算的。** 不是。`number_of_typos_allowed` 对每个词单独算，短词 0、中等词 1、长词 2，exact_words 里的词永不容错。

**误解二：以为首字母拼错算一容错。** 算两容错。`find_one_two_typo_derivations` 把首字母不同的候选一律归进 two_typo。

**误解三：以为三档派生一定都会计算。** 不会。`compute_fully_if_needed` 惰性展开，预算为 0 或 1 的词不会算两档；字典里没有对应派生时 `max_typo_cost` 会把档位砍掉。

**误解四：以为 Typo 规则给每篇文档算一个编辑距离分数。** 它是按「命中用了几个容错」分桶，分数是 `Typo { typo_count, max_typo_count }`，由 `from_rank` 从路径 rank 反推，不是逐文档重算编辑距离。

**误解五：以为 ngram 继承了原词的全部容错。** 不是。`make_ngram` 要减去组成词个数，Typo 边又叠加 `base_cost`，组合词可容错空间更小。

**误解六：以为 Typo 排在 Words 前面。** 恰好相反。默认顺序是 Words、Typo、Proximity，Typo 在 Words 切出的桶内部继续细分。

**误解七：以为预算按字节算词长。** 不是。`number_of_typos_allowed` 用 `chars().count()` 按 Unicode 字符计数。

**误解八：以为零容错边一定存在。** 不一定。零容错边要求词子集里有精确形（`zero_typo_subset`），而一个全是错拼的查询词在字典里没有精确形，这条边的位图为空，会被死端缓存标记并从图上删掉。

**误解九：以为 Typo 规则和 Words 规则各算各的。** 它们共享同一张查询图与同一套派生槽，Words 先按命中词数切桶，Typo 只在桶内按容错数继续切。两者是串联的漏斗，不是并列的打分器。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/milli/src/search/new/ranking_rule_graph/typo/mod.rs` | `TypoGraph` / `TypoCondition` / `build_edges` / `max_typo_cost` | 三档边构建、子集清空与 ngram 基础成本 |
| `crates/milli/src/search/new/query_term/parse_query.rs` | `number_of_typos_allowed` / `make_ngram` | 词长到容错预算的映射与 ngram 预算传递 |
| `crates/milli/src/search/new/query_term/compute_derivations.rs` | `compute_fully_if_needed` / `find_one_typo_derivations` / `find_one_two_typo_derivations` | 惰性派生与两档自动机扫描 |
| `crates/milli/src/search/new/query_term/mod.rs` | `QueryTermSubset` / `max_typo_cost` | 派生子集与实际档数 |
| `crates/milli/src/search/mod.rs` | `build_dfa` / `LEVDIST0` / `LEVDIST1` / `LEVDIST2` | 三档编辑距离自动机 |
| `crates/milli/src/score_details.rs` | `Typo` / `from_rank` | 容错数到排名分数的反转折算 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli/src/search/new/ranking_rule_graph/typo` 与 `crates/milli/src/search/new/query_term/compute_derivations`。
- [Meilisearch 官方文档：拼写容错](https://www.meilisearch.com/docs/reference/api/settings#min-word-size-for-typo)：词长阈值与容错行为的对外说明。
- [Levenshtein 自动机与 FST](https://github.com/BurntSushi/fst)：编辑距离自动机在有限状态转换器上的流式搜索。

## 与主核 / AI 的关系

主核 `engine/db/` 的全文检索没有内置的编辑距离容错，命中靠精确词项；meilisearch 把容错做成「字典自动机展开 + 排名规则分桶」两层。两点对 agent 工程尤其值得借用。

1. **把容错预算按实体属性分级，而不是全局统一。** 短词不容错、长词容错、受保护词永不容错——这种分级让容错在提升召回的同时抑制噪声。agent 做模糊匹配时，也应按词长、专名、字段重要性分别决定容错幅度。
2. **把「能匹配什么」与「匹配得多好」分成两层。** 派生阶段只负责扩展候选词形，排名阶段按用了几档容错分桶。agent 做检索增强时，同样应把「候选召回」与「相关性排序」解耦，让每一层独立调节与观测。
3. **惰性展开与上限控制延迟。** 只在预算允许时算派生、达到候选上限就停，把不确定性显式化。agent 在生成候选或做模糊匹配时，也应设明确的预算与上限，并为截断带来的不确定性留下可观测信号。
