---
project: meilisearch
feature: query-graph-terms
title: 查询图与词项连接：分词结果怎样变成节点和边，边又怎样决定匹配语义
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/search/new/query_graph.rs
    symbols: [QueryNode, QueryNodeData, QueryGraph, from_query, build_initial_edges, simplify, remove_nodes, remove_nodes_keep_edges, removal_order_for_terms_matching_strategy_last]
  - path: crates/milli/src/search/new/query_term/parse_query.rs
    symbols: [ExtractedTokens, located_query_terms_from_tokens, make_ngram, PhraseBuilder]
  - path: crates/milli/src/search/new/query_term/mod.rs
    symbols: [QueryTermSubset, QueryTerm, LocatedQueryTermSubset, exact_term, all_single_words_except_prefix_db, use_prefix_db]
  - path: crates/milli/src/search/new/resolve_query_graph.rs
    symbols: [compute_query_graph_docids, compute_query_term_subset_docids, compute_phrase_docids]
  - path: crates/milli/src/search/new/mod.rs
    symbols: [resolve_universe, resolve_maximally_reduced_query_graph, resolve_negative_phrases]
  - path: crates/milli/src/search/mod.rs
    symbols: [resolve_query, ExtractedTokens]
---

# 查询图与词项连接：分词结果怎样变成节点和边，边又怎样决定匹配语义

## 先讲个场景

用户搜 `summer house by`。如果引擎只把三个词各自查一遍再求交，就表达不了「`summerhouse` 是一个词」「`houseby` 连在一起」「三个词必须挨着」这三种读法。meilisearch 的做法是把这次查询铺成一张图：每个原始词是一个节点，相邻词拼出的 ngram（`summerhouse`、`houseby`）与三词 ngram（`summerhouseby`）也是节点，节点之间用边连出「哪些读法可以首尾相接」。一个文档只要走过一条从起点到终点的完整路径，就算命中。短语、邻近、单词、ngram 这几种原本不同的查询语义，于是被统一成同一种结构——图上的路径存在性判断。

这里要先把一个容易误解的点说清：查询图不是倒排索引，也不存文档。图只描述「这次查询可以怎么解释」；真正的文档集合是在 `resolve_query_graph.rs` 里把每个节点解析成位图、沿边传播求交后得到的。选题把连接词说成「端点词与连接词共同决定匹配语义」，落到源码上对应的实体是 `QueryNodeData::Term` 与 `build_initial_edges` 生成的 `successors`/`predecessors` 边集——本页按这些真实符号展开，不另造「连接词」类型。

## 一句话职责

把分词得到的词项列表加工成一张 `QueryGraph`：词项与 ngram 作节点、相邻位置关系作边，并提供删除节点、保留边、简化孤立节点等操作，让匹配策略能在同一张图上表达「全部命中 / 从后往前放宽 / 按词频放宽」。

## 机制是什么

### 图只编码「解释方式」，不编码文档

`QueryGraph` 结构只有三个字段：`root_node`（起点）、`end_node`（终点）与 `nodes`（固定大小的 `FixedSizeInterner<QueryNode>`）。每个 `QueryNode` 有 `data`、`predecessors`、`successors` 三部分。`data` 是 `QueryNodeData` 枚举，四种取值：`Start`（唯一起点）、`End`（唯一终点）、`Term`（一个词项子集）、`Deleted`（已删节点，从起点不可达）。文档位图不在这里——它在解析阶段由 `compute_query_graph_docids` 现算。把「查询结构」与「候选集合」分开，是后面能对不同匹配策略反复改写同一张图的前提。

### 节点携带位置与词项编号区间

`QueryNodeData::Term` 装载的是 `LocatedQueryTermSubset`，它有三样东西：`term_subset`（哪些派生词/短语/同义词参与）、`positions`（这个词项覆盖的位置区间）、`term_ids`（覆盖的原始词编号区间，u8）。位置区间让短语与 ngram 能表达「我占第 1 到第 2 个位置」；词项编号区间让建边能判断「这两个节点表示的词在查询里是否相邻」。源码注释里的例子很直观：`summer` 的 positions 是 `0..=0`，`houseby` 是 `1..=2`；两节点之间有边，表示它们在查询串里可能相邻。

### 边按「最小后继位置」连接

`build_initial_edges` 遍历每个节点，取它 `term_ids` 的末端作为「我结束在第几个词」，再扫描所有节点的 `term_ids` 起点。只保留起点编号严格大于当前末端编号的节点，并在其中挑编号最小的那批——等于或大于最小值的更远节点都不连。这样每个节点只连向「紧接其后的那一层」节点，正是路径表达「相邻」所需的边。起点 `Start` 的末端记作 -1，终点 `End` 的起点记作 `i16::MAX`，于是起点能连到第一个词，最后一个词能连到终点。边同时写进后继的 `predecessors`，保持双向一致。

<figure class="wiki-viz" data-viz="meilisearch-query-graph-node-edges" data-kind="graph-relate" data-title="查询图里词项节点、ngram 节点与起止节点的连接形状"></figure>

## 数据结构长什么样

### QueryNodeData 的四种取值

| 取值 | 数量 | 作用 | 谁能删除 |
|---|---|---|---|
| `Start` | 唯一 | 图的入口，`term_ids` 末端当 -1 | 不可删 |
| `End` | 唯一 | 图的出口，`term_ids` 起点当最大 | 不可删 |
| `Term` | 多个 | 词项/ngram/短语的派生集合 | 可被匹配策略删除（mandatory/phrase 除外） |
| `Deleted` | 任意 | 已移除节点，边已清空，从起点不可达 | 本身就是删除结果 |

`Deleted` 不是「从数组里抹掉」，而是把 `data` 改成 `Deleted` 并清空两侧边集。节点下标是固定的 `u16` 编号，删除后仍占位——这让 `SmallBitmap` 能用下标直接当位索引，也让删除是 O(被删节点数) 的原地操作，不需要搬动整个 `nodes` 数组。

### QueryTermSubset：节点里到底装了什么

`QueryTermSubset` 持有原始 `QueryTerm` 的 intern 索引，加上三档 typo 子集（`zero_typo_subset` / `one_typo_subset` / `two_typo_subset`，类型都是 `NTypoTermSubset`）与一个 `mandatory` 标记。三档子集决定「这个节点在 0/1/2 个 typo 下有哪些可选词」，`mandatory` 决定它能否被匹配策略删除。`full()` 把三档都设成 `All`，`empty()` 都设成 `Nothing`，两者是构造图时最常用的两个起点。`QueryTerm` 本体则存 `original`（interned 词串）、`ngram_words`（若这个词是 ngram，记录它由哪些词拼成）、`max_levenshtein_distance`、`is_prefix`，以及 0/1/2 typo 的派生集合——其中 1/2 typo 集合用 `Lazy::Uninit` 懒计算，图构造期不急着展开。

### 一个查询串的图长什么样

以 `summer house by` 为例。起点连三个单词节点 `summer`、`house`、`by`；`house` 之前会插入两词 ngram `summerhouse`（覆盖位置 0..=1）；`by` 之前会插入两词 ngram `houseby`（1..=2）与三词 ngram `summerhouseby`（0..=2）。边按最小后继位置连接，形成「单词路径」与「ngram 捷径」并存的有向无环图：从起点走到终点既可以是 `summer → house → by`，也可以是 `summerhouse → by` 或 `summerhouseby` 直达。一个文档只要在任一路径上都有对应词，就命中。这正是源码注释里那张 ASCII 图描述的形状——本页用交互图重画，避免死文本图。

### 图的元数据与解析产物分离

`parse_query.rs` 的 `ExtractedTokens` 把词项与图一起返回：词项是 `Vec<LocatedQueryTerm>`，正词进图，负词与负短语单独成列表。`resolve_query` 对负词走 `resolve_negative_words`、对负短语走 `resolve_negative_phrases`，各自解析成位图后从 universe 里减掉，只有正词的那张图被交给 `execute_search`。也就是说，图上永远只有正向语义；「排除」是图外的位图运算。这个分工让图保持纯粹的「正向解释方式」。

### Interner 与 SmallBitmap：图为什么用下标而不是指针

`QueryGraph.nodes` 的类型是 `FixedSizeInterner<QueryNode>`，每个节点拿到一个 `u16` 下标；`predecessors`/`successors` 是 `SmallBitmap<QueryNode>`，本质是按这些下标索引的位集。选择「下标 + 位图」而非指针或 `HashMap`，有三个直接收益：一是删除节点只是把 `data` 改成 `Deleted`、清空位图，下标不动，其他节点的边引用不会失效；二是 `is_subset` 这类集合判断能直接对位图做按位与，非常快，这正是 `compute_query_graph_docids` 判断「前驱是否全部解析」与 `build_initial_edges` 连接后继时用到的操作；三是整个图能克隆后原地改写——`resolve_maximally_reduced_query_graph` 每次都 `query_graph.clone()`，在副本上删节点，正图永远不被破坏。理解这一点，才能明白为什么源码里的「删除」从不真正收缩节点数组。

<figure class="wiki-viz" data-viz="meilisearch-query-graph-build-steps" data-kind="step-machine" data-title="从原始查询串到查询图的分词建节点连边步骤"></figure>

## 怎么实现的

### 第一步：分词产出带位置的词项

`located_query_terms_from_tokens` 遍历归一化后的 token。普通词直接 `partially_initialized_term_from_word` 变成 `QueryTerm`，包进 `LocatedQueryTerm` 并记下 `positions = position..=position`；硬分隔符会把 position 额外 +7，制造「这里有明显间隔」的距离惩罚。引号内的词交给 `PhraseBuilder`，攒到闭合引号时 `build()` 产出一个 phrase 节点。减号前缀的词进 `negative_words`，减号短语进 `negative_phrases`。词数达到 `words_limit` 时提前收尾，先调 `QueryGraph::from_query` 建图再返回——保证任何出口都带着一张完整的图。

### 第二步：from_query 为每个词建节点并生成 ngram

`QueryGraph::from_query` 先放好 `Start` 与 `End` 两个节点，然后逐个处理词项。每个词项至少产生一个 `Term` 节点（`QueryTermSubset::full`）。若存在前一个词（`prev1` 非空），尝试 `make_ngram` 构造两词 ngram；若存在前两个词（`prev2` 非空），再尝试三词 ngram。`make_ngram` 有几道硬约束：任一词含 phrase 就不拼；相邻词位置必须连续；每个词必须是「原始单词」；拼出的串长度不超过 `MAX_WORD_LENGTH`。通过后把词串拼起来、intern、计算允许的 typo 数（`saturating_sub(terms.len() - 1)`，ngram 越长容错越少），并把 ngram 也追加进返回的词项列表。这一步让「查询词派生」与「图节点」一次到位。

### 第三步：build_initial_edges 连边

节点数据铺好后，`FixedSizeInterner` 被 freeze 成不可变节点数组，再逐个填 `data`。随后 `build_initial_edges` 用前面说的「最小后继位置」规则连接。因为边存储在 `SmallBitmap` 里，判断「某节点的所有后继是否已解析」可以直接用位图的 `is_subset`，这是后面图解析算法能高效推进的关键。

### 第四步：建图后简化与按策略删节点

`simplify` 反复扫描：非 `End`/`Deleted` 节点若没有后继，或非 `Start`/`Deleted` 节点若没有前驱，就收进待删列表，循环调用 `remove_nodes` 直到没有可删节点。这是「孤立节点降级」的落点。`remove_nodes` 只断开边并把 `data` 改成 `Deleted`；`remove_nodes_keep_edges` 则会把被删节点的前驱与后继直接相连——后者用于匹配策略放宽：去掉某个查询词，但保留它在图里连接的路径，让文档不必含这个词也能沿路径命中。

### 第五步：把图解析成文档位图

`compute_query_graph_docids` 从起点开始 BFS。`nodes_resolved` 记录已解析节点，`path_nodes_docids` 存每个节点对应的文档位图。处理一个节点前先检查它的所有前驱是否都已解析，否则重新入队。节点文档位图的算法是：对 `Term` 节点调 `compute_query_term_subset_docids`，并限制在前驱位图的并集内；`Start` 直接用 universe；走到 `End` 就把前驱位图并集作为结果返回。每个词项节点的位图来自 `compute_query_term_subset_docids`：正向词取 `word_docids`、短语取 `get_phrase_docids`、前缀词取 `word_prefix_docids`，全部并起来再与 universe 求交。图在这里从「解释方式」变成「候选集合」。

<figure class="wiki-viz" data-viz="meilisearch-query-graph-simplify-flow" data-kind="flow-chart" data-title="图中无连接节点被 simplify 删除或保留的分支"></figure>

## 一次操作里数据怎么变

看查询 `big fat cat` 在默认 `last` 匹配策略下，图怎样从构造走到解析。索引里有文档同时含三词、只含前两词、只含首词的若干篇。

**构造完成。** 节点是 `Start`、`big`、`fat`、`cat`、`End`，外加尝试过的 ngram 节点（`bigfat`、`fatcat`、`bigfatcat`，若长度与连续性满足条件则存在）。边按位置连接：起点 → `big`，`big` → `fat`，`fat` → `cat`，`cat` → 终点；ngram 节点作为捷径并入。此时每个 `Term` 节点的位图还没算，`one_typo`/`two_typo` 派生还是 `Lazy::Uninit`。

**求候选 universe。** `resolve_query` 先把负词位图从 universe 减掉（本例没有负词），然后把 `(graph, query_terms)` 交给 `execute_search`。`resolve_universe` 调 `resolve_maximally_reduced_query_graph`，按 `TermsMatchingStrategy::Last` 向 `removal_order_for_terms_matching_strategy_last` 要删除顺序：越靠后的词代价越小、越先被移走——本例顺序大致是 `cat` → `fat` → `big`。`All` 策略直接返回空删除列表，`Frequency` 则用位图基数按文档频率给词加权。

**删除并解析。** 对 `last` 策略，图先按「最大放宽」把可删节点一次性 `remove_nodes_keep_edges`，再做一次 `compute_query_graph_docids` 得到「至少匹配首词」的最大候选集。这决定 `estimatedTotalHits` 的量级。随后 ranking rules 在桶排过程中逐步把节点加回，每加一层就重新解析图，候选集逐轮收窄：只含 `big` 的文档先出桶，含 `big fat` 的下一桶，含三词的最后留在最高的 words 桶。边在这期间始终保留，所以「删掉 `fat`」不会把 `big` 与 `cat` 之间切断——这正是 `remove_nodes_keep_edges` 与 `remove_nodes` 的区别。

**走到终点。** 当最后一个词被加回、路径必须从 `big → fat → cat` 完整走通时，`compute_query_graph_docids` 遇到 `End` 就返回前驱位图并集，得到严格含全部三词的文档集合。整条过程里图结构被反复改写，但节点下标不变、文档位图每次现算——这是「同一张图服务多种匹配强度」的核心。

**另一个细节：短语节点不会被删。** 如果查询写成 `"big fat" cat`，引号里的两个词会由 `PhraseBuilder` 合成一个 phrase `QueryTerm`，`exact_term()` 返回 `ExactTerm::Phrase`。在 `removal_order_for_terms_matching_strategy` 里，`original_phrase().is_some()` 的节点会被判为不可删并跳过；`QueryTermSubset::make_mandatory()` 也能手动达到同样效果。于是「放宽」时短语内部不能被拆散——图会保留这条短语路径，只放宽外围的 `cat`。这也是为什么 `exact_attribute.rs` 在读精确匹配时要从 `QueryNodeData::Term` 里调 `exact_term()` 取出短语或单词——它依赖的正是「短语节点不会被策略拆掉」这个不变量。

从位图角度看，每一轮解析都是「前驱并集 ∩ 本节点词项位图」的传播：起点把整个 universe 往后传，每个词项节点在传入的候选上再筛一次含该词的文档，终点把最后一批候选作为命中集合。删除节点等于跳过一次筛选，保留边则保证跳过之后候选仍沿着路径往下流。

## 关键取舍

### 用图而非树：一个查询串有多条路径

短语、ngram、单词三种读法若用树表达，需要复制共享词项；图让 ngram 捷径与单词路径共享同一批节点。代价是解析算法要处理「前驱未全部解析就重排」的队列逻辑，比树的后序遍历复杂。收益是 `compute_query_graph_docids` 只需一套 BFS 就能处理所有读法。

### 删除节点时保留边，而不是重建图

匹配策略放宽的本质是「忽略某些词，但保留它们的邻接关系」。`remove_nodes_keep_edges` 把前驱直接接到后继，`simplify` 的 `remove_nodes` 则彻底断开——两者服务不同目的：前者用于放宽，后者用于清理无连接的死节点。把两种删除语义分开，避免「放宽一个词却把路径切断」的错误。

### 懒计算 typo 派生

`QueryTerm` 的 `one_typo`/`two_typo` 用 `Lazy` 包装，建图期不展开。只有真要解析节点位图时才计算。这让「构造图、删节点、简化」这些纯结构操作不必付出派生词枚举的成本——尤其在 `last` 策略下很多节点最终会被删掉，提前算派生就是浪费。

### 图与位图分离，支持反复解析

`resolve_maximally_reduced_query_graph` 先算一次「最大放宽」的候选，ranking rules 桶排时又反复解析图。如果图里直接存位图，每次结构改写都要同步刷新位图；分开存则让「结构改写」是廉价的位操作，「位图计算」按需发生。

## 边界与常见误解

**误解一：以为查询图里存着命中文档。** 不存。图只描述查询的解释方式，文档位图由 `compute_query_graph_docids` 沿边现算。

**误解二：以为负词也进图。** 不进。`negative_words`/`negative_phrases` 由 `resolve_negative_words`/`resolve_negative_phrases` 单独解析成位图从 universe 减掉；图上只有正向语义。

**误解三：以为删除节点就是把它从数组里抹掉。** 不是。`data` 改成 `Deleted`、边清空、下标仍占位，这样 `SmallBitmap` 的下标位索引始终稳定。

**误解四：以为 `remove_nodes` 与 `remove_nodes_keep_edges` 一样。** 不一样。前者连边一起断（用于 `simplify` 清理孤立节点），后者把前驱接到后继（用于匹配策略放宽）。用错会让放宽后的查询断成互不连通的碎片。

**误解五：以为所有相邻词都会拼成 ngram。** 不是。`make_ngram` 要求词位置连续、每词都是原始单词、不含 phrase，且拼串不超过 `MAX_WORD_LENGTH`；任一条件不满足就返回 `None`。

**误解六：以为 `All` 匹配策略也需要删节点。** 不需要。`resolve_maximally_reduced_query_graph` 对 `All` 返回空删除列表，图原样解析。

**误解七：以为边会连向所有后续词。** 不会。`build_initial_edges` 只连「起点编号最小」的那一批后继，表达的是紧邻关系而非任意先后关系。

**误解八：以为放宽时短语会被拆开。** 不会。`removal_order_for_terms_matching_strategy` 跳过 `original_phrase().is_some()` 的节点，`QueryTermSubset::make_mandatory()` 也能把节点钉成不可删。短语内部作为一个整体参与放宽。

**误解九：以为 `Lazy::Uninit` 的 typo 派生会一直不算。** 不会。只有节点真正要解析成位图时，`compute_query_term_subset_docids` 才会触发 `one_typo`/`two_typo` 的计算；纯结构改写阶段确实不算，但解析阶段会按需补上。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/milli/src/search/new/query_graph.rs` | `QueryNodeData` / `QueryGraph` / `from_query` | 节点类型、图结构与构造 |
| `crates/milli/src/search/new/query_graph.rs` | `build_initial_edges` / `simplify` / `remove_nodes_keep_edges` | 连边、清理与放宽 |
| `crates/milli/src/search/new/query_graph.rs` | `removal_order_for_terms_matching_strategy_last` | 按位置给删除代价 |
| `crates/milli/src/search/new/query_term/parse_query.rs` | `located_query_terms_from_tokens` / `make_ngram` | 分词与 ngram 派生 |
| `crates/milli/src/search/new/query_term/mod.rs` | `QueryTermSubset` / `LocatedQueryTermSubset` / `exact_term` | 节点载荷与派生集合 |
| `crates/milli/src/search/new/resolve_query_graph.rs` | `compute_query_graph_docids` / `compute_query_term_subset_docids` | 图到文档位图的解析 |
| `crates/milli/src/search/new/mod.rs` | `resolve_universe` / `resolve_maximally_reduced_query_graph` | 按策略改写图并求候选 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli/src/search/new/query_graph.rs` 的图结构与 `resolve_query_graph.rs` 的解析。
- [Meilisearch 官方文档：搜索的工作方式](https://www.meilisearch.com/docs/learn/core_concepts/search)：前缀、短语与 typo 容忍如何共同作用。
- [charabia 分词器](https://github.com/meilisearch/charabia)：`TokenKind`、`SeparatorKind` 与归一化 token 流的产出。

## 与主核 / AI 的关系

主核 `engine/db/` 把一次查询编成固定的执行计划树，meilisearch 把查询编成可反复改写的图。三条做法对 agent 工程有直接启发。

1. **把「多种解释」统一成一种可遍历结构。** agent 处理模糊用户意图时，与其为每种读法写一套分支，不如像查询图那样把候选解释铺成图，让下游只做一次统一遍历。短语、ngram、单词在图里只是不同形状的路径。
2. **结构改写与结果计算分开。** 图改写是廉价的位操作，位图计算按需发生。agent 在规划阶段反复调整方案时，也应该让「改方案」与「算结果」解耦，避免在每次试探性改写时都付全量计算成本。
3. **放宽不等于删除上下文。** `remove_nodes_keep_edges` 在忽略一个词时仍保留它连接的路径。agent 裁剪工具调用或上下文窗口时同样要注意：删掉一个中间步骤不应切断前后步骤的因果关系，否则后续推理会断链。
