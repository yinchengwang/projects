---
project: meilisearch
feature: prefix-exact-match
title: 前缀与精确匹配：输入一半也能命中，品牌名为何能靠 exactness 规则抬高分数
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/search/new/query_term/compute_derivations.rs
    symbols: [find_zero_typo_prefix_derivations, partially_initialized_term_from_word]
  - path: crates/milli/src/search/new/db_cache.rs
    symbols: [word_prefix_docids, get_db_word_prefix_docids, get_db_exact_word_prefix_docids, get_db_word_fid_docids]
  - path: crates/milli/src/search/new/exact_attribute.rs
    symbols: [ExactAttribute, FieldCandidates, start_with_exact, exact_word_count, count_all_positions]
  - path: crates/milli/src/search/new/query_term/mod.rs
    symbols: [QueryTerm, is_prefix, is_cached_prefix, use_prefix_db, all_single_words_except_prefix_db]
  - path: crates/milli/src/search/new/mod.rs
    symbols: [RestrictedFids, is_prefix_search_allowed, PrefixSearch]
  - path: crates/milli/src/index.rs
    symbols: [word_prefix_docids, exact_word_prefix_docids, prefix_search, exact_attributes_ids]
  - path: crates/milli/src/search/new/query_term/parse_query.rs
    symbols: [located_query_terms_from_tokens]
---

# 前缀与精确匹配：输入一半也能命中，品牌名为何能靠 exactness 规则抬高分数

## 先讲个场景

用户在一个商品库里搜 `nike`，期望两件事同时成立：一是输入还没打完时，`nike air`、`nike`，甚至把 `nike` 当词首的长词都能被召回；二是如果某篇文档的 `brand` 字段**恰好**等于 `nike`，它应该排在「`brand` 以 `nike` 开头但更长」的文档之前，更远排在「正文里顺带提到 nike」的文档之前。前者是前缀匹配，后者是精确属性匹配——它们看着都跟「词要完全一致」有关，落到 meilisearch 里却是两条完全不同的通路：一条在查询词派生阶段扩充候选，一条在排名规则阶段做分桶。

必须先纠正一个措辞。选题写「开发者可以声明某些属性做前缀匹配或精确匹配」，容易让人以为前缀匹配也是按属性声明的开关。源码事实是：前缀匹配由 `PrefixSearch` 设置全局控制（`IndexingTime` 或 `Disabled`），是否启用还要看这个词是不是查询的最后一个词；精确匹配则由 `exact_attributes_ids`（索引的 `exactness` 配置）按字段声明，作用在排名阶段。两者一个管「召回哪些候选」，一个管「候选怎么排序」，不能混为一谈。本页按源码各自的位置讲。

## 一句话职责

查询词派生阶段用前缀库或前缀枚举把「以某词开头的词」并进候选位图，让输入一半也能命中；排名阶段用 `ExactAttribute` 规则按字段比较「字段值恰好等于查询」与「字段值以查询开头」，把前者排到更高的分数桶。

## 机制是什么

### 前缀匹配的两种实现路径

meilisearch 的前缀匹配有两条路，选择哪条由 `partially_initialized_term_from_word` 在派生词时决定。第一条是用**建索引时预生成的前缀库**：`word_prefix_docids` 与 `exact_word_prefix_docids`。当词是查询前缀（`is_prefix=true`）且这两个库里存在对应 key 时，`use_prefix_db` 被设为该词，后续解析节点位图时走一次 `word_prefix_docids` 查询即可拿到所有以前缀开头的文档——这是 `PrefixSearch::IndexingTime` 的含义：代价付在建索引阶段。

第二条是**查询时枚举前缀词**：`find_zero_typo_prefix_derivations` 对 `word_docids` 和 `exact_word_docids` 做 `prefix_iter`，把所有以该词开头的实际词收进 `prefix_of` 集合（最多 `MAX_PREFIX_COUNT` 个）。这些词随后作为普通词项参与派生与位图并集。这条路不需要额外前缀库，但每次查询都要扫前缀区间——适合词前缀命中数量有限的场景。

### 精确匹配不是「查询条件」，而是排名规则

`ExactAttribute` 实现 `RankingRule<QueryGraph>`，它的 `id()` 返回 `RankingRuleId::Exactness`。它在 `start_iteration` 里先做一件事：从查询图的每个 `QueryNodeData::Term` 节点调 `term_subset.exact_term(ctx)`，只有能取出 `ExactTerm::Phrase` 或 `ExactTerm::Word` 的节点才算「有精确值可比」。若节点是 ngram（`ngram_words` 非空）或派生子集里不含精确词/短语，`exact_term()` 返回 `None`，这个节点就被跳过。换句话说：**精确属性排名只处理零 typo、非 ngram、确实存在的词或短语**，typo 命中与同义词命中不参与精确分档。

### 三个不相交的分数桶

`ExactAttribute` 的文档注释写明产出三个不相交的桶：字段值恰好等于查询、字段值以查询开头但不等于、其余。源码里对应 `State` 枚举的三个状态：`ExactAttribute`（第一桶）、`AttributeStarts`（第二桶）、`Empty`（第三桶，直接返回整个 universe）。`next()` 每被调用一次吐出一个桶并把状态推进到下一档。分数详情分别是 `ExactMatch`、`MatchesStart`、`NoExactMatch`。这就是「品牌名排在前面」的落点：排在 ranking rules 配置里的 exactness 规则把候选按这三档切开，下游桶排保证第一桶稳定压在第二桶之前。

<figure class="wiki-viz" data-viz="meilisearch-prefix-exact-tree-lookup" data-kind="tree-ops" data-title="前缀词在 word_prefix_docids 里按前缀扫描并合并位图"></figure>

## 数据结构长什么样

### 前缀库：两张库，精确与宽容分开

`Index` 声明了 `word_prefix_docids` 与 `exact_word_prefix_docids` 两张库，value 都是 `CboRoaringBitmapCodec` 编码的位图。`DatabaseCache::word_prefix_docids(universe, prefix)` 对 `Word::Original` 会同时取两张库：精确前缀库 `get_db_exact_word_prefix_docids` 与宽容前缀库 `get_db_word_prefix_docids`，然后按 `(exact, tolerant)` 四种组合合并——两边都有就求并集。`Word::Derived` 只取宽容库。把「精确词的前缀」与「容忍 typo 的词的前缀」分开存，让查询时可以按词的类型选择读哪张库。

### use_prefix_db 与 prefix_of：一个查询词的两种前缀形态

`ZeroTypoTerm` 里有两个前缀相关字段：`use_prefix_db: Option<Interned<String>>` 表示「这个词能直接用前缀库查」，`prefix_of: BTreeSet<Interned<String>>` 表示「查询时枚举出来的同前缀词集合」。`partially_initialized_term_from_word` 的逻辑是互斥的：若 `use_prefix_db` 命中（前缀库里有 key），就不调 `find_zero_typo_prefix_derivations`；只有 `is_prefix && use_prefix_db.is_none()` 时才走枚举。`QueryTerm::is_cached_prefix()` 就是看 `use_prefix_db.is_some()`，用来区分这个词走的是哪条路。

### FieldCandidates：精确匹配阶段的中间状态

`exact_attribute.rs` 的 `FieldCandidates` 只有两个位图字段：`start_with_exact`（在该字段里以查询词开头的所有候选）与 `exact_word_count`（该字段词数恰好等于查询词数的候选）。第一桶取两者交集 `(start_with_exact & exact_word_count) & universe`；第二桶取差集 `start_with_exact - exact_word_count`；第三桶是整个 universe。一个字段能否产生 `FieldCandidates`，取决于 `restricted_fids`：它把可搜索字段分成 `exact`（声明为 exact 的字段）与 `tolerant` 两组，`get_db_word_position_docids` 与 `get_db_word_fid_docids` 在 `restricted_fids` 非空时只对这两组字段取值。`searchable_attributes` 设置就是从这里把 exact 字段挑出来的。

### PrefixSearch 与 exact_attributes_ids：两个不同层级的配置

`PrefixSearch` 定义在 `index.rs`，只有 `IndexingTime`（默认）与 `Disabled` 两个取值，`prefix_search(txn)` 从索引设置里读，`SearchContext` 构造时缓存进 `self.prefix_search`。它是**全局**开关，管的是「要不要把查询最后一个词当前缀处理」。`exact_attributes_ids(txn, fields_ids_map)` 则读另一份索引设置，返回声明为 exact 的字段号集合——它是**按字段**的，只影响排名阶段哪些字段参与 `ExactAttribute` 的分桶。两者不共享存储、不互相影响：一个索引可以开着前缀匹配、同时只把 `brand` 声明为 exact。把这两类配置放在不同阶段消费，正是 meilisearch 能把「召回」与「排序」解耦的配置基础。

### word_docids 与 word_prefix_docids：普通词库与前缀库的对称

`Index` 里 `word_docids` 的 key 是完整的词，`word_prefix_docids` 的 key 是前缀串，两者的 value 都是 `CboRoaringBitmapCodec` 位图——结构上同构，语义上一个答「哪些文档含这个词」，一个答「哪些文档含以这个串开头的词」。`exact_word_docids` 与 `exact_word_prefix_docids` 是它们各自的「精确」版本，只收录属于 exact 字段的词。派生阶段之所以要读两张库而非一张，是因为一个词可能既在普通字段出现、又在 exact 字段出现，而精确排名只对 exact 字段的那部分感兴趣。`DatabaseCache` 把这两组读取分别缓存在 `word_prefix_docids` 与 `exact_word_prefix_docids` 两个 map 里，查询同一前缀时不会重复读 LMDB。

<figure class="wiki-viz" data-viz="meilisearch-prefix-exact-field-candidates" data-kind="struct-layout" data-title="FieldCandidates 里 start_with_exact 与 exact_word_count 的字段排布"></figure>

## 怎么实现的

### 前缀开关：PrefixSearch 只在派生阶段问一次

`SearchContext::is_prefix_search_allowed()` 检查 `self.prefix_search != PrefixSearch::Disabled`。`PrefixSearch` 枚举只有 `IndexingTime`（默认）与 `Disabled` 两个值。`parse_query` 在处理最后一个 token 时把这个开关传给 `partially_initialized_term_from_word`：只有最后一个词才会被标记为 `is_prefix=true`，中间的词哪怕看起来像前缀也不启用前缀匹配。这解释了「输入一半也能命中」的典型场景——用户没打完的总是最后一个词。设了 `attributes_to_search_on` 时，`restricted_fids` 还会进一步限定前缀查询只在指定字段上生效（通过 `get_db_word_prefix_fid_docids`）。

### 前缀枚举：prefix_iter 的合并细节

`find_zero_typo_prefix_derivations` 对 `word_docids` 与 `exact_word_docids` 各自 `remap_data_type::<DecodeIgnore>().prefix_iter(ctx.txn, word)`，然后用 `merge_join_by` 按键合并两条有序流。对每次出现的 `(derived_word, _)`，若派生词不同于原词就 intern 并插入 `prefix_of`，到达 `MAX_PREFIX_COUNT` 即停。这里用 `DecodeIgnore` 是因为只关心 key（词本身），不关心 value 位图——枚举前缀词不需要读文档集合，读库只为拿到词表。

### 位图解析：前缀词走 word_prefix_docids

`compute_query_term_subset_docids` 处理一个 `QueryTermSubset` 时做三件事：对每个普通词取 `word_docids` 并集，对每个短语取 `get_phrase_docids` 并集，最后若 `use_prefix_db` 存在则追加一次 `word_prefix_docids(universe, prefix)` 的结果，再统一与 universe 求交。注意 `all_single_words_except_prefix_db` 的名字——它故意排除了 `use_prefix_db` 那个词，避免「枚举出的普通词」与「前缀库查出的文档」被重复合并。这是个容易被忽略的细节：两条前缀路径互斥，不能同时把同一个词当普通词又当前缀词。

### 精确排名：start_iteration 的四道闸门

`ExactAttribute::start_iteration` 依次做四件事。第一，遍历查询图节点，`exact_term()` 收集可比较的词或短语，记下起始位置、起始 term_id 与位置数。第二，按 term_id 排序去重，算 `count_all_positions`，并检查 exact_terms 是否从 term_id=0 开始且编号连续——若查询中间有被删掉的词（`hole`），直接返回 `State::Empty`，这一档整条规则不生效。第三，对每个词用 `bucketed_position(position + offset)` 从 `word_position_docids` 取位图并与 candidates 求交，确保词出现在正确位置。第四，对每个 searchable fid 用 `MultiOps::intersection` 求「该字段含所有词」的位图，再用 `(fid, count_all_positions)` 从 `field_id_word_count_docids` 取「词数恰好相等」的位图，组装成 `FieldCandidates`。若 `count_all_positions >= u8::MAX`，词数位图取空——这是和字段词数上限一致的边界处理。

### 三档输出：交集、差集、全集

`next()` 的状态机很紧凑。`ExactAttribute` 状态输出 `start_with_exact & exact_word_count & universe`，标 `ExactMatch`，然后转到 `AttributeStarts`。`AttributeStarts` 状态对每字段做 `start_with_exact -= exact_word_count` 再与 universe 求交，标 `MatchesStart`，转到 `Empty`。`Empty` 状态输出整个 universe，标 `NoExactMatch`，并保持 `Empty`——所以后续所有调用都返回「其余文档」。三档互斥且穷尽 universe，这让 exactness 规则既能把精确命中顶到前面，又不会漏掉任何候选。

## 一次操作里数据怎么变

看一个 `brand` 被声明为 exact 字段、`title` 为普通可搜索字段的商品索引。库里有三篇文档：`doc1` 的 `brand = "nike"`、`title = "running shoes"`；`doc2` 的 `brand = "nike air"`、`title = "sneakers"`；`doc3` 的 `brand = "puma"`、`title = "nike review"`。用户搜索 `nike`。

**前缀派生阶段。** `nike` 是最后一个词，`is_prefix_search_allowed()` 为真，标记 `is_prefix=true`。若建索引时预生成了前缀库且 `word_prefix_docids` 里有 `nike` 这个 key，`use_prefix_db=Some(nike)`，`prefix_of` 留空；否则 `find_zero_typo_prefix_derivations` 枚举出 `nike`、`nikeair` 等词（原词 `nike` 被跳过，因为它已在 `zero_typo.exact` 里）。`compute_query_term_subset_docids` 把普通词位图与前缀库位图并起来：含 `nike` 或含 `nikeair` 的文档都进入候选——本例是 doc1、doc2、doc3（doc3 的 title 提到 nike）。

**精确排名的位置检查。** `exact_term()` 从查询图节点取出 `ExactTerm::Word(nike)`，`start_position=0`、`term_ids=0..=0`、`position_count=1`。用 `bucketed_position(0)` 查 `word_position_docids` 得到「第 0 个位置有 nike」的文档：doc1 的 brand 首词是 nike，doc2 的 brand 首词是 nike，doc3 的 title 里 nike 是第 1 个位置（假设 `nike review`），可能不在 bucket(0) 里——这一步先把候选收窄到 doc1、doc2。

**按字段求交与词数过滤。** 遍历 searchable fid：`brand` 字段里含 nike 的是 doc1、doc2，`start_with_exact={doc1,doc2}`；`brand` 字段词数恰好为 1 的只有 doc1（doc2 有 2 个词），所以 `exact_word_count={doc1}`。`title` 字段里含 nike 的只有 doc3，但它没通过位置检查已被剔除。`FieldCandidates` 于是只有 brand 一条有效记录。

**三档出桶。** 第一次 `next()`：`{doc1,doc2} & {doc1} = {doc1}` → `ExactMatch` 桶，doc1 排最前。第二次：`{doc1,doc2} - {doc1} = {doc2}` → `MatchesStart` 桶，doc2 次之。第三次：universe → `NoExactMatch`，其余文档殿后。如果关掉前缀匹配（`PrefixSearch::Disabled`），`nikeair` 不再由前缀库召回，但 doc1、doc2 的 brand 里本来就含完整的 `nike` 这个词，仍会被普通词位图命中——前缀开关影响的是「nike air 里的 nikeair 这种连写变体」与「输入更短前缀时」的召回，不会让已完整出现的词消失。对比要看的典型例子是查询 `nik`：开前缀时能召回 doc1/doc2，关前缀时普通词位图里没有 `nik` 这个词，候选为空。

**排序细节的连锁反应。** `exactness` 规则在 ranking rules 链里的位置决定这三档如何与 words、proximity 等规则叠加。默认规则链里 `exactness` 排在 `words`、`typo`、`proximity`、`attribute` 之后——先把「含所有词」「typo 少」「顺序近」「字段权重高」的候选逐层筛出，再由 exactness 在最细的候选集上切三档。因此 doc1 即使 words 分数与 doc2 相同，只要都进了同一个上游桶，exactness 仍能把 doc1 顶到前面；但若 doc2 在更早的规则里就被淘汰，它根本到不了 exactness 这一关。这说明「精确匹配抬高分数」是有前提的：候选得先活到 exactness 执行那一刻。

**词数上限的边界。** 若查询是四个词，而某字段恰好有四个词且顺序正确，`count_all_positions=4`，从 `(fid, 4)` 取词数位图正常；若查询有 300 个词（实际有 `words_limit` 钳制，不会到这个量级），`count_all_positions >= u8::MAX` 时 `exact_word_count` 取空位图，第一档为空。这是 `field_id_word_count_docids` 的 key 只用一个 `u8` 存词数带来的边界，与 f10 里 `MAX_COUNTED_WORDS` 的取舍一脉相承。

<figure class="wiki-viz" data-viz="meilisearch-prefix-exact-state-diff" data-kind="state-diff" data-title="开启与关闭前缀匹配时同一查询的命中集合变化"></figure>

## 关键取舍

### 建索引时预生成 vs. 查询时枚举

前缀库把代价前置到建索引：多存一份 `word_prefix_docids` 与 `exact_word_prefix_docids`，查询时一次查库搞定。枚举法不额外占空间，但每次查询要 `prefix_iter` 扫词表并 intern 派生词。源码让两者共存并优先用库：能命中 `use_prefix_db` 就不枚举。这是典型的「空间换时间，并在运行时按可用性降级」。

### 精确与宽容字段分开

`RestrictedFids` 把可搜索字段拆成 `exact` 与 `tolerant` 两组，前缀查询与精确排名都按这两组分别取库或取位图。这样声明为 exact 的字段可以享受更严格的匹配语义，而普通字段仍保留 typo 与前缀的宽容能力。代价是同一批位图操作要按两组字段各做一遍，字段多时开销上升。

### 精确排名只认零 typo 的精确词

`exact_term()` 对 ngram 返回 `None`，对派生子集不含原词的情况也返回 `None`。这让 exactness 规则不会被「typo 恰好拼成对」或「ngram 碰巧拼成品牌名」误触发。代价是用户拼错品牌名时拿不到精确档——但那本来就该由 typo 规则处理，不该占精确桶。

### 三档用交集/差集/全集而非重算

`AttributeStarts` 用 `start_with_exact -= exact_word_count` 从第二桶里减掉第一桶的文档，而不是重新扫一遍位置库。这依赖两个位图的包含关系：`exact_word_count` 是 `start_with_exact` 的子集（词数恰好等于查询词数必然以查询开头吗？源码注释承认存在 false positive——不同字段各自满足条件时可能误判，但位图差集仍能保证三档互斥）。用集合差而不是重算，是排名规则能便宜地切桶的关键。

## 边界与常见误解

**误解一：以为前缀匹配是按属性声明的。** 不是。`PrefixSearch` 是全局设置（`IndexingTime`/`Disabled`），`is_prefix` 只标记查询最后一个词；精确匹配才是由 `exact_attributes_ids` 按字段声明的排名语义。

**误解二：以为精确匹配是一种过滤条件。** 不是。它是 `RankingRuleId::Exactness` 排名规则，产出的是分数桶，不改变候选是否命中——第三档仍然返回整个 universe。

**误解三：以为 `prefix_of` 与 `use_prefix_db` 会同时生效。** 互斥。`partially_initialized_term_from_word` 只在 `use_prefix_db.is_none()` 时才枚举 `prefix_of`；`all_single_words_except_prefix_db` 也刻意排除已走前缀库的词，避免重复合并。

**误解四：以为每个词都能前缀匹配。** 只有查询的最后一个词会被标 `is_prefix=true`，中间词不行。

**误解五：以为 typo 命中也能进精确桶。** 不能。`exact_term()` 对 ngram 与不含原词的派生子集返回 `None`，只有零 typo、确实存在的词或短语能被精确排名比较。

**误解六：以为「字段以查询开头」就是精确匹配。** 不是。精确匹配桶是 `start_with_exact & exact_word_count`，还要求字段词数恰好等于查询词数；只满足开头那档是 `MatchesStart`，排在第二桶。

**误解七：以为精确档文档一定字段值等于整个查询串。** 不完全。源码用 `word_position_docids` 与 `(fid, count)` 位图近似判断，注释明确承认存在 false positive（不同字段各自满足条件的组合）；它追求的是排序质量而非严格布尔判定。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/milli/src/search/new/query_term/compute_derivations.rs` | `find_zero_typo_prefix_derivations` / `partially_initialized_term_from_word` | 前缀枚举与 use_prefix_db 判定 |
| `crates/milli/src/search/new/db_cache.rs` | `word_prefix_docids` / `get_db_exact_word_prefix_docids` | 两张前缀库的读取与合并 |
| `crates/milli/src/search/new/exact_attribute.rs` | `ExactAttribute` / `FieldCandidates` / `count_all_positions` | 三档桶排与字段候选 |
| `crates/milli/src/search/new/query_term/mod.rs` | `QueryTerm` / `is_cached_prefix` / `use_prefix_db` | 词的两种前缀形态 |
| `crates/milli/src/search/new/mod.rs` | `RestrictedFids` / `is_prefix_search_allowed` | exact/tolerant 字段分组与前缀开关 |
| `crates/milli/src/index.rs` | `word_prefix_docids` / `exact_word_prefix_docids` / `prefix_search` | 前缀库声明与设置 |
| `crates/milli/src/search/new/resolve_query_graph.rs` | `compute_query_term_subset_docids` | 前缀词并入节点位图 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli/src/search/new/exact_attribute.rs` 的三档桶排与 `compute_derivations.rs` 的前缀派生。
- [Meilisearch 官方文档：前缀搜索](https://www.meilisearch.com/docs/learn/engine/prefix)：前缀匹配的用户可见行为与配置。
- [Meilisearch 官方文档：精确属性](https://www.meilisearch.com/docs/reference/api/settings#exact-attributes)：哪些字段声明为 exact 及其排序效果。

## 与主核 / AI 的关系

主核 `engine/db/` 把前缀与精确匹配都做成查询条件，meilisearch 把前缀做成召回扩张、把精确做成排序分档。三条做法对 agent 工程可直接借用。

1. **召回扩张与排序分档要分开设计。** 前缀影响「哪些候选进池」，exactness 影响「池里谁排前面」。agent 检索时也应把「放宽召回」与「重排打分」做成两个独立阶段，否则一个开关同时改两件事，很难调。
2. **精确性用近似判定换取排序稳定。** exactness 的三档用位图交并差实现，容忍 false positive，因为排序场景只要相对顺序对。agent 做相关性重排时不必追求严格布尔精确，能用集合运算稳定分档更有价值。
3. **把代价前置要有降级路径。** 前缀库空间换时间，但没命中时回退到运行时枚举。agent 缓存工具结果或向量时，同样应设计「缓存命中走快路、未命中当场算」的双路径，而不是缓存缺失就报错。
