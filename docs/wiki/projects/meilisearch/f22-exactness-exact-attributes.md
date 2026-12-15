---
project: meilisearch
feature: exactness-exact-attributes
title: Exactness 与精确属性：三档精确桶、exact_attribute 权重配置与非精确属性的常规打分分支
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/search/new/exact_attribute.rs
    symbols: [ExactAttribute, State, FieldCandidates, start_iteration, next, ExactMatch, MatchesStart, NoExactMatch]
  - path: crates/milli/src/search/new/ranking_rule_graph/exactness/mod.rs
    symbols: [ExactnessGraph, ExactnessCondition, resolve_condition, build_edges, rank_to_score]
  - path: crates/milli/src/search/new/query_term/mod.rs
    symbols: [ExactTerm, exact_term, keep_only_exact_term, make_mandatory]
  - path: crates/milli/src/search/new/mod.rs
    symbols: [RestrictedFids, exact_attributes_ids, Criterion]
  - path: crates/milli/src/index.rs
    symbols: [exact_attributes, exact_attributes_ids, put_exact_attributes]
  - path: crates/milli/src/score_details.rs
    symbols: [ExactAttribute, ExactWords, Rank, global_score]
---

# Exactness 与精确属性：三档精确桶、exact_attribute 权重配置与非精确属性的常规打分分支

## 先讲个场景

你在给一个商品库做搜索，用户搜 `nike air`。库里有三篇文档：一篇的 `brand` 字段恰好是 `nike air`，一篇的 `brand` 是 `nike air max 90`，还有一篇只是在 `description` 里顺带提到「很多人搜 nike air」。三篇都命中了查询词，Words 规则给它们同一个桶，Typo 规则也分不出高下——都是精确命中。用户心里的排序却很清楚：品牌完全等于查询的那篇最相关，品牌以查询开头的次之，正文里顺带提到的排在最后。

Meilisearch 把这件事拆成两个互补的机制。第一个是 `Exactness` 排名规则族：它包含一个按字段比较「值是否恰好等于查询」的 `ExactAttribute` 规则，产出三档不相交的桶——`ExactMatch`、`MatchesStart`、`NoExactMatch`。第二个是图规则 `ExactnessGraph`：它在查询图上为「精确命中」与「跳过精确、走常规命中」各造一条边，让后续的 Typo、Proximity、Attribute 规则知道「这一桶里哪些词是精确选中的」。两者在规则链上成对出现，`score_details.rs` 的注释直说 Exactness 是「一条虚拟规则，永远跟在 ExactAttribute 后面」。

真正让这套机制可控的是 `exact_attributes` 设置。开发者把 `brand` 声明成精确属性后，`SearchContext` 会把可搜索字段分成 `exact` 与 `tolerant` 两组：精确属性里的词不允许 typo 展开，命中必须经过精确校验；其余字段走宽容路径。于是「品牌名不被拼错命中」与「品牌完全匹配排在最前」同时成立。这一页就从字段声明讲起，拆到三档桶的构造、图规则的边成本，以及非精确属性为什么走另一条打分分支。

## 一句话职责

`ExactAttribute` 规则按「字段值恰好等于整个查询 / 以查询开头 / 其余」把候选切成三档桶并给出 `ExactMatch`、`MatchesStart`、`NoExactMatch` 分数；紧随其后的 `ExactnessGraph` 在查询图上为每条词项建「精确命中」与「常规命中」两条边，成本分别是 0 与词元数，把精确选中的词传给下游图规则；字段是否享有这条待遇由 `exact_attributes` 配置决定，未声明的字段走宽容打分路径。

## 机制是什么

### 两兄弟规则：ExactAttribute 与 Exactness

一个容易踩的坑是把「精确属性」当成一条规则。源码里 `Criterion::Exactness` 对应的是**两条**规则：在 `crates/milli/src/search/new/mod.rs` 的 `get_ranking_rules_for_query_graph_search` 等函数里，遇到 `Criterion::Exactness` 会连续压入 `ExactAttribute::new()` 与 `Exactness::new()`，再用 `exactness` 布尔量保证只压一次。前者是旧式规则实现，按字段比较值并切桶；后者是基于查询图的规则，按边成本分桶并把精确词下传。`score_details.rs` 的 `to_json_map` 也把两者合并在一个 `exactness` 详情对象里——`ExactAttribute` 先建立对象，`ExactWords` 再往里补 `matchingWords`。

### 三档桶不是「一个分数公式」

`ExactAttribute::next()` 每调用一次吐出一个桶，状态机从 `ExactAttribute` 推进到 `AttributeStarts` 再到 `Empty`。第一桶是「某字段的值恰好等于整个查询」，第二桶是「以查询开头但不等于」，第三桶是 `universe.clone()`——把剩下所有文档兜底收下。三档的 rank 分别是 3、2、1（`ExactAttribute::rank()`），折算成 0..1 局部分数就是 1、0.67、0.33。它没有把「精确程度」算进一个连续分数，而是切成有序的三段，这和 meilisearch 其他规则「切桶而非打分」的整体风格一致。

### 图规则的两条边

`ExactnessGraph` 的 `build_edges` 对每个目标节点造两条边：`ExactnessCondition::ExactInAttribute` 的成本是 0，`ExactnessCondition::Any` 的成本是 `dest_node.term_ids.len()`。成本 0 的边意味着「精确命中优先」——图框架按成本升序枚举路径，精确路径先出桶。成本按词元数算，ngram 节点因为占多个词位，跳过精确的代价更高。两条边把「精确选中的词」与「任意命中的词」编码成同一张图的两条路径，下游的 Typo、Proximity 就能在这张收窄后的图上继续工作。

### exactAttributes 把字段分成两组

`SearchContext::new` 取 `index.exact_attributes_ids(txn, fields_ids_map)`，遍历可搜索字段：字段号在集合里就进 `exact` 组，否则进 `tolerant` 组。`attributes_to_search_on` 也按这个集合把用户指定的搜索字段拆成 `restricted_fids.exact` 与 `restricted_fids.tolerant`。精确组里的词在解析阶段不允许 typo 派生——这是「品牌名不会被拼错命中」的落点；宽容组正常派生。`exact_attributes_ids` 从索引的 `main` 库读 `EXACT_ATTRIBUTES` 键，里面存的是字段名列表，再经 `FieldsIdsMap` 换成字段号集合。

<figure class="wiki-viz" data-viz="meilisearch-exactness-bucket-state-diff" data-kind="state-diff" data-title="精确命中、前缀命中与正文提及的文档经三档桶后的顺序差异"></figure>

## 数据结构长什么样

### ExactAttribute 的状态枚举

`crates/milli/src/search/new/exact_attribute.rs` 里的 `State` 有四个取值：`Uninitialized` 是迭代间隙的默认态；`ExactAttribute(QueryGraph, Vec<FieldCandidates>)` 表示下一次 `next` 吐第一桶；`AttributeStarts(...)` 表示吐第二桶；`Empty(QueryGraph)` 表示后续都吐整个 universe。`std::mem::take(&mut self.state)` 在 `next_bucket` 里把状态取走、推进后写回，让状态机跨调用保持。

`FieldCandidates` 是桶构造的核心，每个可搜索字段一份，含两张位图：`start_with_exact` 是「字段里所有词以正确顺序出现」的文档，`exact_word_count` 是「字段词数恰好等于查询词数」的文档。第一桶取两者的交（`start_with_exact & exact_word_count`），第二桶取差（`start_with_exact -= exact_word_count`）——这两个集合运算就是「完全等于」与「以查询开头」的精确定义。

### ExactnessCondition 的两态

`crates/milli/src/search/new/ranking_rule_graph/exactness/mod.rs` 里 `ExactnessCondition` 是枚举：`ExactInAttribute(LocatedQueryTermSubset)` 带一个词项子集，`Any(LocatedQueryTermSubset)` 同样带一个。`resolve_condition` 对前者先 `keep_only_exact_term(ctx)` 把子集裁成只含精确词，再 `make_mandatory()` 把它标成必选，然后 `compute_docids` 取精确词的位图；对后者直接 `compute_query_term_subset_docids` 取常规子集位图。前者对应成本 0 的边，后者对应成本 `term_ids.len()` 的边。

### ExactTerm 与精确词的判定

`ExactTerm` 枚举在 `crates/milli/src/search/new/query_term/mod.rs`，两个变体是 `Phrase(Interned<Phrase>)` 与 `Word(Interned<String>)`。`QueryTermSubset::exact_term(ctx)` 的判定很严格：先取原词 `QueryTerm`，若有 `ngram_words` 直接返回 `None`；否则看 `zero_typo.phrase` 是否存在且当前子集包含该短语，或 `zero_typo.exact` 是否存在且子集包含该词。也就是说，只有**零 typo、非 ngram、确实在派生子集里**的词或短语才算精确项——typo 派生词与同义词不参与精确分档。

### 配置与分数结构

`index.exact_attributes` 返回 `Vec<&str>`，`exact_attributes_ids` 返回 `HashSet<FieldId>`，`put_exact_attributes` 写入 `main` 库。`score_details.rs` 里 `ExactAttribute` 枚举的 `rank()` 返回 `Rank { rank: 3|2|1, max_rank: 3 }`，即三档局部分数分别是 1、约 0.67、约 0.33。

`ExactWords` 是图规则给出的词级计数：`matching_words: u64` 与 `max_matching_words: u64`。它的 `rank()` 给两者各加一——零精确词得到 rank 1（末位），全部精确词得到 rank `max_rank`，于是「用了几个精确词」直接变成有序 rank；`from_rank` 则反向减一还原计数。源码注释指出一个反直觉之处：精确词数可以是 0 而分数非零，那是因为最大词数也小——这是相对次序，不是绝对命中数。

`to_json_map` 把两条规则的详情并进同一个 `exactness` 对象：`ExactAttribute` 建对象并写 `matchType`，`ExactWords` 再补 `matchingWords` 与 `maxMatchingWords`。只有在 `matchType == NoExactMatch` 时才用 `Rank::global_score([NoExactMatch.rank(), ExactWords.rank()])` 把两者折算合并；其余两档保留 `ExactAttribute` 自己的分数，不让「命中几个词」稀释「字段完全相等」这个主信号。源码注释把这条设计写成一条硬约束：Exactness 必须跟在 ExactAttribute 后面，否则 `to_json_map` 里的 `expect("Exactness not preceded by exactAttribute")` 会 panic。

### 与 Attribute 规则的权重对照

容易混淆的是「精确属性」与「字段权重」。字段权重由 `FidGraph` 的 `build_edges` 处理：它从 `fieldids_weights_map` 取每个字段的 `weight`，边成本是 `weight * term_ids.len()`，没有权重就跳过（并记一条 `FieldidsWeightsMapMissingEntry` 告警）。精确属性不做数值加权，而是把查询结果分成「精确组」与「宽容组」，让精确组里的词免于 typo、并在排序时走成本 0 的边。一个是连续权重，一个是离散分组，两者在查询图上用同一套边成本机制表达，但语义完全不同。

<figure class="wiki-viz" data-viz="meilisearch-exactness-attribute-config-layout" data-kind="struct-layout" data-title="exactAttributes 配置与可搜索字段的 exact/tolerant 分组结构"></figure>

## 怎么实现的

### 第一步：从设置读出精确属性集合

`Index::exact_attributes(txn)` 从 `main` 库读 `EXACT_ATTRIBUTES` 键，值是 `SerdeBincode<Vec<&str>>` 序列化的字段名列表；缺省返回空列表。`exact_attributes_ids(txn, fields_ids_map)` 把每个名字经 `fields_ids_map.id(attr)` 换成 `FieldId`，找不到的名字被 `filter_map` 丢掉。设置变更时 `put_exact_attributes` 写入列表、`delete_exact_attributes` 删除键；`SettingsDelta` 会把 `exact_attributes` 的变化记进 `cache_exact_attributes`，触发相关字段的后台重索引——因为词项派生方式变了，倒排必须重建。

### 第二步：构造搜索上下文时分组

`SearchContext::new` 取 `index.searchable_fields_and_weights(txn, fields_ids_map)` 得到 `(字段名, fid, weight)` 三元组，再对每个字段判 `exact_attributes_ids.contains(&fid)`：在集合里进 `exact`，否则进 `tolerant`。`attributes_to_search_on` 也按同一集合把通配符匹配出的字段分成两组，压进 `RestrictedFids { exact, tolerant }`。这两处分组是后续派生的总开关——精确字段的词在 parse 阶段拿到 0 typo 预算，宽容字段按词长分档。

### 第三步：ExactAttribute::start_iteration 找精确短语

`State::start_iteration` 遍历查询图节点，对 `QueryNodeData::Term(term)` 调 `term.term_subset.exact_term(ctx)`，取出精确项后连同 `start_position`、`start_term_id`、`position_count` 组成 `ExactTermInfo` 收进向量。接着按 `start_term_id` 排序去重，若第一个词的 `start_term_id != 0` 或中间出现「洞」（相邻 term id 差大于 1），直接返回 `State::Empty`——查询被 Words 删过词后无法组成连续精确短语，这一档就放弃。这保证了「只有查询词完整保留时才谈字段完全相等」。

### 第四步：按位置与字段求候选位图

对每个精确词，代码用 `bucketed_position(position + offset)` 查 `word_position_docids`，逐步与候选求交，任一为空就提前返回 `State::Empty`。然后遍历 `searchable_fields_ids`，对每个字段用 `MultiOps::intersection` 把该字段里所有词的 `word_fid_docids` 求交，得到 `start_with_exact`。再查 `field_id_word_count_docids` 的 `(fid, count_all_positions)` 键得到 `exact_word_count`——字段词数恰好等于查询词数的文档。两座位图合进一个 `FieldCandidates`。源码注释承认这里可能有假阳性：不同字段各自凑齐了词的顺序，但没有任何单一字段真正按顺序包含全部词。

### 第五步：next() 吐出三档桶

`State::next` 按当前状态分派。`ExactAttribute` 态对每个字段取 `start_with_exact & exact_word_count` 再并起来，与 universe 求交，附 `ScoreDetails::ExactAttribute(ExactMatch)`，状态推进到 `AttributeStarts`。`AttributeStarts` 态取 `start_with_exact -= exact_word_count` 后并起来，附 `MatchesStart`，状态推进到 `Empty`。`Empty` 态直接返回 `universe.clone()`，附 `NoExactMatch`。三档互斥且降级：第一桶的文档不会在第二桶再出现，因为第二桶已把第一桶集合减掉。

### 第六步：ExactnessGraph 建两条边

`ExactnessGraph` 的 `build_edges` 对每个目标词项造 `ExactInAttribute` 与 `Any` 两条边，分别入 interner，返回 `vec![(0, exact_condition), (dest_node.term_ids.len() as u32, skip_condition)]`。成本 0 让精确路径优先出桶；跳过精确的成本随词元数增长。`resolve_condition` 里，`ExactInAttribute` 分支调 `keep_only_exact_term` 与 `make_mandatory`，保证这一条路径的子集只剩精确词且不可被 Words 删掉；`Any` 分支用常规 `compute_query_term_subset_docids`。

### 第七步：rank_to_score 落进详情

`ExactnessGraph::rank_to_score(rank)` 返回 `ScoreDetails::ExactWords(ExactWords::from_rank(rank))`，记录这条路径用了几个精确词。`to_json_map` 把 `ExactAttribute` 与 `ExactWords` 合并到同一个 `exactness` 对象：`matchType` 来自 `ExactAttribute`（`exactMatch` / `matchesStart` / `noExactMatch`），`matchingWords` 与 `maxMatchingWords` 来自 `ExactWords`；只有 `noExactMatch` 时才用 `Rank::global_score([NoExactMatch.rank(), ExactWords.rank()])` 重算分数，其余情况沿用 `ExactAttribute` 的 rank。这让「字段完全等于查询」的分数不被「命中了几个词」稀释。

### 第八步：非精确属性走宽容分支

没被声明进 `exact_attributes` 的字段落在 `tolerant` 组，它们的词在 parse 阶段按词长拿到 1 或 2 的 typo 预算，派生出容错词形；查询图的 Typo 规则为这些派生建零/一/两容错的边并分桶。`ExactnessGraph` 的精确边对它们可能根本取不到 `exact_term`（派生子集里没有零 typo 精确词），于是精确路径为空，只剩 `Any` 边带着成本 `term_ids.len()` 把宽容命中接进排序。换句话说，非精确属性不是「精确规则报错」，而是精确边无结果、常规边接管——规则链继续走，只是没有精确加成。

### 第九步：与 Words 规则的前后关系

`crates/milli/src/search/new/tests/exactness.rs` 的模块注释写明：exactness 规则必须跟在 words 后面；如果 words 已经删掉查询里的词，exactness 只对「剩余查询且没有洞」判精确。这与 `start_iteration` 里的洞检测一致——Words 用 `last` 策略删词后，剩下的词在 `start_term_id` 上不连续，`State::Empty` 直接放弃精确分档。顺序错了（exactness 在 words 前）会让精确规则在完整查询上分桶、随后 words 又删词，两档语义对不上。

### 第十步：两条实现的共存

`ExactAttribute` 与 `ExactnessGraph` 都实现 `RankingRule` 家族的接口，但数据来源不同：前者查 `word_position_docids`、`word_fid_docids`、`field_id_word_count_docids` 这些倒排库；后者消费查询图里的词项子集并复用 `compute_query_term_subset_docids`。前者负责「这个字段的值是否等于查询」的字段级判断，后者负责「这条路径用的是不是精确词」的词级标注。规则链把两者绑在一起压入，才让「字段完全匹配」的文档同时拿到 ExactMatch 分数与成本 0 的精确边。

<figure class="wiki-viz" data-viz="meilisearch-exactness-attribute-flow" data-kind="flow-chart" data-title="字段不在精确列表时的分支：精确边取不到精确词，常规打分路径接管"></figure>

## 一次操作里数据怎么变

看一次具体搜索。索引里三篇文档：`id=1 {brand: "nike air", description: "运动鞋"}`、`id=2 {brand: "nike air max 90", description: "运动鞋"}`、`id=3 {brand: "adidas", description: "很多人搜 nike air"}`。设置里 `searchableAttributes = ["brand", "description"]`，`exactAttributes = ["brand"]`。查询是 `nike air`。

**派生阶段。** `SearchContext` 把 `brand` 放进 exact 组、`description` 放进 tolerant 组。nike 与 air 都是短词（各 4/3 个字符），在 tolerant 组里 typo 预算为 0；exact 组本来就禁止 typo。三个字段的词项派生都只有精确形。

**Words 切桶。** 三篇文档都命中两个词，`id=1` 与 `id=2` 在 `brand`，`id=3` 在 `description`，进同一个桶，universe 是 `{1,2,3}`。

**ExactAttribute 分桶。** `start_iteration` 取出两个查询词（term 0 是 nike、term 1 是 air），term id 连续，没有洞。按位置查 `word_position_docids` 后，对 `brand` 字段：`start_with_exact` 是 `{1,2}`（两篇 brand 都以 `nike air` 开头），`exact_word_count`（词数恰好 2）是 `{1}`。对 `description` 字段：`start_with_exact` 是 `{3}`，但词数远多于 2，`exact_word_count` 为空。

- 第一桶 `ExactMatch`：`brand` 的 `{1,2} & {1}` 与 `description` 的空集并起来，得 `{1}`。
- 第二桶 `MatchesStart`：`brand` 的 `{1,2} - {1}` 得 `{2}`，`description` 的 `{3}` 减去空集还是 `{3}`，并起来是 `{2,3}`。
- 第三桶 `NoExactMatch`：universe 减去前两桶已空，但仍会吐一个空桶。

注意 `id=3` 的 `description` 里「很多人搜 nike air」两个词顺序正确，`start_with_exact` 判它「以查询开头」是合理的（源码的 `start_with_exact` 只要求词按正确顺序出现，不要求真的在字段开头），而词数不等让它落进第二桶。最终顺序是 `id=1 → id=2, id=3`。

**图规则下传。** `ExactnessGraph` 为两条词项各建精确边（成本 0）与常规边（成本 2）。`id=1` 走精确边，`ScoreDetails::ExactWords` 记 2 个精确词；`id=2` 与 `id=3` 走成本 2 的常规边或被后续 Attribute 规则按字段权重再分——`brand` 权重高于 `description`，`id=2` 会压过 `id=3`。

**换成字段不在精确列表。** 若把 `brand` 从 `exact_attributes` 移除，两个字段都进 tolerant 组。`ExactAttribute` 规则仍会跑，但 `exact_term` 判定「只处理零 typo、非 ngram、确实存在的词或短语」—— tolerant 组里词仍可能为 0 typo（短词预算 0），所以精确分档依然存在。**精确规则本身不因字段未声明而停用**——配置影响的是派生的 typo 预算与 `restricted_fids` 分组，不是这条规则是否存在。真正的差别在：一旦用户把品牌词拼成别的拼法（多打一个字母），tolerant 字段会派生出正确拼写让文档命中；exact 字段不会，错拼直接不命中。这正是「品牌名不被拼错命中」的含义。

**换成查询被 Words 删词。** 若用 `last` 策略删掉 `air`，查询只剩 `nike`，term id 从 0 起连续，`ExactAttribute` 仍按剩余查询判精确，`brand = "nike"` 的文档进第一桶；若删的是 `nike` 留下 `air`，`start_term_id` 不为 0，`start_iteration` 直接返回 `State::Empty`，三档都不分，顺序交给后续规则。

## 关键取舍

### 离散三档 vs 连续分数

`ExactAttribute` 用三个不相交的桶而不是给「精确程度」打一个连续分。收益是桶之间次序确定、可解释——`exactMatch` 永远压过 `matchesStart`；代价是「稍微长一点的品牌名」与「完全无关」都落在同一个兜底桶里，粒度较粗。选择离散桶符合 meilisearch 整体「切桶而非打分」的哲学：规则的职责是收窄与排序，不是产出闭式分数。

### 精确字段免 typo vs 召回

把字段声明进 `exact_attributes` 后，该字段的词不参与 typo 派生，拼错品牌名的查询不会命中——保护了专名的精确性，代价是用户拼错品牌时得不到结果。这是「宁可不召回也不误匹配」的取舍，适合品牌、型号、SKU 这类字典值；对长文本正文则应保持宽容。

### 字段完全相等 vs 词级精确命中

`ExactAttribute` 判的是「某字段的值」是否等于整个查询，是字段级比较；`ExactnessGraph` 判的是「这条路径用的词」是不是精确派生，是词级标注。两套判定互补：前者决定文档进哪一档，后者让下游规则知道「这一桶里哪些词可以放心继续细分」。把它们绑成一对规则是把「字段语义」与「词项语义」接起来的工程办法。

### 假阳性容忍

`FieldCandidates` 的构造注释承认可能有假阳性：不同字段各自凑齐了词的顺序，但没有任何单一字段真正按顺序包含全部词，仍会被算作 `start_with_exact`。milli 选择容忍这类误判而不是加更严格的跨字段位置校验——后者要额外查 `word_position_docids` 的连续位置组合，代价高。用少量精度换查询期成本，是这条规则的性能取向。

### 详情合并 vs 分数稀释

`to_json_map` 在 `noExactMatch` 时才用 `Rank::global_score` 把 `ExactAttribute` 与 `ExactWords` 合并，其余档沿用 `ExactAttribute` 的 rank，避免「精确匹配」被「命中了几个词」的次要信号稀释。这是把「主信号主导、次信号兜底」写进详情构造的例子。

## 边界与常见误解

**误解一：以为 `exact_attributes` 是「精确匹配查询」的开关。** 不是。它控制的是字段的 typo 预算与 `restricted_fids` 分组——精确字段的词不做 typo 派生，拼错不会命中。它不决定 `Exactness` 规则是否存在，规则对 tolerant 字段同样会跑。

**误解二：以为精确匹配只有一个分数。** 实际是两条规则：`ExactAttribute` 给字段级三档分数，`ExactnessGraph` 给词级的 `ExactWords` 分数，两者在 `to_json_map` 里合并进同一个 `exactness` 对象。

**误解三：以为三档桶是连续分数切段。** 它们是三个互不相交的集合，rank 分别是 3、2、1，不是某个公式在 0..1 上的取值。

**误解四：以为 typo 派生词也算精确命中。** 不算。`exact_term()` 要求零 typo 子集里确实包含该词或短语，且词不是 ngram；派生词与同义词都不参与精确分档。

**误解五：以为查询被 Words 删词后还按原查询判精确。** 不。`start_iteration` 检测 term id 的「洞」，有洞直接返回 `State::Empty`；删掉首词时 `start_term_id != 0` 也放弃。精确分档只对「剩余查询且无洞」成立。

**误解六：以为 `start_with_exact` 要求字段值真的以查询开头。** 它的判定是「字段里所有词按顺序出现」，不检查词是不是字段的第一个词；真正区分「完全等于」的是与 `exact_word_count` 求交那一步。

**误解七：以为精确属性是字段权重的一种。** 不是。`FidGraph` 用 `fieldids_weights_map` 的连续 `weight` 作边成本，精确属性是离散分组加成本 0 的边，两者机制不同。

**误解八：以为 Exactness 可以放在 Words 前面。** `tests/exactness.rs` 明确要求 exactness 跟在 words 后面，否则 words 删词后两档语义对不上。源码的洞检测保证「删词后只对剩余查询分档」这一前提成立。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/milli/src/search/new/exact_attribute.rs` | `ExactAttribute` / `State` / `FieldCandidates` / `ExactMatch` / `MatchesStart` / `NoExactMatch` | 字段级三档桶：位置校验、字段求交、状态推进 |
| `crates/milli/src/search/new/ranking_rule_graph/exactness/mod.rs` | `ExactnessGraph` / `ExactnessCondition` / `build_edges` / `rank_to_score` | 词级精确边与常规边、成本 0/词元数、ExactWords 分数 |
| `crates/milli/src/search/new/query_term/mod.rs` | `ExactTerm` / `exact_term` / `keep_only_exact_term` / `make_mandatory` | 精确词判定与子集裁剪 |
| `crates/milli/src/search/new/mod.rs` | `RestrictedFids` / `exact_attributes_ids` / `Criterion` | 搜索上下文的 exact/tolerant 分组与规则注册 |
| `crates/milli/src/index.rs` | `exact_attributes` / `exact_attributes_ids` / `put_exact_attributes` | 精确属性设置的读写与字段号转换 |
| `crates/milli/src/score_details.rs` | `ExactAttribute` / `ExactWords` / `Rank` / `global_score` | 两档分数的 JSON 详情合并与 rank 折算 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli/src/search/new/exact_attribute.rs` 与 `crates/milli/src/search/new/ranking_rule_graph/exactness/mod.rs` 是本页所有符号的出处。
- [Meilisearch 官方文档：精确属性](https://www.meilisearch.com/docs/reference/api/settings#exact-attributes)：`exact_attributes` 设置的语义与精确值匹配行为。
- [Meilisearch 官方文档：排名规则](https://www.meilisearch.com/docs/reference/api/settings#ranking-rules)：Exactness 在默认规则链中的位置与调序方法。

## 与主核 / AI 的关系

主核 `engine/db/` 的全文检索按 BM25 单公式排序，没有「声明精确属性后按字段值分档」的通路；meilisearch 把精确性拆成字段级三档桶与词级图边两套互补机制。三点对 agent 工程尤其值得借用。

1. **把「精确」做成一个可配置的正交维度。** `exact_attributes` 不改写打分公式，只改变派生阶段的 typo 预算与规则链上的边成本。agent 做实体匹配时，同样应让「哪些字段必须精确」成为声明式配置，而不是散落在匹配逻辑里的若干 `if`。

2. **主信号主导、次信号兜底。** `to_json_map` 只在 `noExactMatch` 档合并 `ExactWords` 分数，避免次要信号稀释主档。agent 融合多路信号时，应明确「哪一路在什么时候可以改写最终次序」，而不是一律加权平均。

3. **容忍可控的假阳性，但把不确定性写进注释与详情。** `FieldCandidates` 的假阳性注释、`ExactWords` 的详情字段都让「哪里不精确」可见。agent 生成检索代码时也应为已知的近似与降级留下可观测标记，而不是把它们藏在实现细节里。
