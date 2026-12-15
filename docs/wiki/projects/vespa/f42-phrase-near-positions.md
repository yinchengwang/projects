---
project: vespa
feature: phrase-near-positions
title: 短语与近邻位置项：Phrase与Near的匹配语义
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/prelude/query/PhraseItem.java
    symbols: [PhraseItem, addItem, setIndexName, setExplicit, getItemType, acceptsItemsOfType]
  - path: container-search/src/main/java/com/yahoo/prelude/query/NearItem.java
    symbols: [NearItem, defaultDistance, setDistance, setNumNegativeItems, setExclusionDistance, toProtobuf, getItemType]
  - path: searchlib/src/vespa/searchlib/queryeval/simple_phrase_blueprint.cpp
    symbols: [SimplePhraseBlueprint, addTerm, createLeafSearch, createFilterSearchImpl, calculate_flow_stats, sort]
  - path: searchlib/src/vespa/searchlib/queryeval/simple_phrase_search.cpp
    symbols: [PhraseMatcher, match, hasMatch, fillPositions, allTermsHaveMatch, phraseSeek, doUnpack, doStrictSeek]
  - path: searchlib/src/vespa/searchlib/queryeval/simple_phrase_search.h
    symbols: [SimplePhraseSearch, _eval_order, _iterators, _unpacked_docid, doSeek]
  - path: searchlib/src/vespa/searchlib/queryeval/nearsearch.cpp
    symbols: [NearSearchBase, NearSearch, seekNext, doSeek, doUnpack, calc_window_end_pos, Iterators, NegativeTermChecker]
  - path: searchlib/src/vespa/searchlib/queryeval/nearsearch.h
    symbols: [NearSearchBase, MatcherBase, match, get_match_spans, _window, _num_negative_terms, _exclusion_distance]
  - path: searchlib/src/vespa/searchlib/query/proto_tree_converter.hpp
    symbols: [handle, addPhrase, addNear, ItemPhrase, ItemNear]
---

# 短语与近邻位置项：Phrase与Near的匹配语义

## 先讲个场景

你在做全文检索，用户输入 `"wireless charging"`（带引号）。如果拆成两个普通词项再用 And 连接，只要文档里出现"wireless"和"charging"就算命中——哪怕一个在标题、一个在三百字之后的正文里，语义完全跑偏。用户加引号的意图是：这两个词必须**按这个顺序、紧挨着**出现。Vespa 把这种查询编译成 `PhraseItem`，要求两个词在 posting 的位置序列上连续；稍微宽松一点的是 `NearItem`，给一个位置窗口（默认距离 2），词只要在窗口内出现就算命中，不要求严格相邻。

这两类项与普通布尔项的差别只有一句话，却影响整条执行链：**它们要读 posting 里的位置信息，而不只是文档号**。普通倒排迭代器吐出"这篇文档命中这个词"，位置项还要吐出"在第几个元素、第几个位置命中"。`PhraseMatcher::match` 拿一组位置iterator 逐词对齐，`NearSearch::match` 用优先队列扫一个滑动窗口。窗口越大命中越松，代价也越高——因为位置序列要扫得更远。这一页从 Java 查询项的构造讲到 C++ 侧的位置对齐与窗口匹配，把"顺序约束"这笔账算清楚。

## 一句话职责

`PhraseItem` 与 `NearItem` 把"词按序近邻出现"编码成查询项：容器侧序列化时分别写 `ItemPhrase` / `ItemNear`（后者带 distance、negative terms 与 exclusion distance），内容侧 `SimplePhraseSearch` 按位置序列找连续对齐、`NearSearch` 在位置窗口内找覆盖，只有找到对齐或窗口覆盖的文档才成为命中。

## 机制是什么

### 普通倒排给的是文档号，位置项还要位置

普通词项的 posting 是 docid 列表，迭代器 `seek(docid)` 只回答"这篇文档有没有这个词"。短语与近邻的 posting 里还带着 `TermFieldMatchDataPosition`：每个命中位置有 `getElementId()`（第几个字段元素，比如数组字段的下标）和 `getPosition()`（元素内的位置序号）。`SimplePhraseSearch` 的 `_childMatch` 持有每个词的位置迭代器，`NearSearch` 的 `Iterators::_queue` 把多个词的位置iterator 按当前位置放进优先队列。没有位置数据，这类项就无法工作——这正是"字段必须开位置索引"的原因。

### 短语是位置序列上的严格对齐

`PhraseMatcher::match` 的逻辑是递归的：取求值顺序里第一个词的当前位置作为锚点 `_position = position(first) - word_index`，然后对每个后续词检查 `position(word_index) == _position + word_index`。也就是说，第二个词必须在锚点+1、第三个词在锚点+2，以此类推。若某词位置大于期望值，立即返回 false（不可能在更后面找到对齐）；若小于期望值，推进该词的迭代器继续找。整个过程按 `_eval_order` 排——命中估计最少的词先求值，减少无谓的位置推进。

### Near 是位置窗口内的覆盖

`NearSearch` 不要求连续，只要求所有正项出现在同一个窗口内。`calc_window_end_pos(pos, window, element_gap)` 算出从当前位置起、跨过 window 个位置的窗口终点——若元素长度加 element gap 已经超过窗口，就跨到下一个元素继续算。`Iterators::match` 把每个词的位置iterator 按 `(elementId, position)` 放进优先队列，队首是最小位置，`_maxOcc` 记录目前见过的最大位置。当 `lastAllowed >= _maxOcc` 时，说明所有词的位置都落在窗口内，记一次命中；否则推进队首迭代器，把窗口往后滑。这是典型的多路归并滑动窗口。

### 负项与排除距离：ONEAR 的额外约束

`NearItem` 有三个整数：`distance`（窗口大小，默认 2）、`numNegativeItems`（最后几个孩子是负项）、`exclusionDistance`（负项周围的"砖块半径"）。`NegativeTermChecker::check_window` 检查候选窗口是否被负项打破：若某个负项位置落在窗口内或其 exclusion distance 范围内，该窗口作废。`max_window_end` 进一步把窗口终点收缩到负项的排除边界之前。这让 ONEAR 能表达"A 与 B 在 5 个词内相邻，且中间不能出现 C"——普通 Near 做不到。

### 它不解决什么

它不做模糊匹配——位置必须精确对齐或在窗口内，拼写变体要靠分词器解决。它不保证跨字段元素匹配——`PhraseMatcher::iterateToElement` 会把位置推进到相同 element id，短语只在同一个元素（如数组的同一项）内成立；`NearSearch` 则用 element gap 处理跨元素窗口，行为与短语不同。它不做打分——位置和占比会影响 BM25 等特征，但匹配本身只回答"命中/不命中"。

<figure class="wiki-viz" data-viz="vespa-phrase-posting-segments" data-kind="array-segments" data-title="posting 位置序列上对齐短语的段布局：每个词的出现位置排成序列、短语在序列上找连续对齐"></figure>

## 数据结构长什么样

### 容器侧：PhraseItem 是词项容器，NearItem 是普通复合项

`PhraseItem extends CompositeIndexedItem`，只接受 `WordItem` / `PhraseSegmentItem` / `WordAlternativesItem` / `IntItem` / `PhraseItem` / `AndSegmentItem`——`acceptsItemsOfType` 把白名单写死；`addItem` 遇到 `PhraseItem` 或 `AndSegmentItem` 会把它们的孩子摊平成一个个词。`setIndexName` 会把索引名递归设给所有孩子。`explicit` 字段记录这个短语是不是用户显式用引号写的，影响某些改写器是否把它拆开。`NearItem extends CompositeItem`，持有 `distance`、`numNegativeItems`、`exclusionDistance` 三个整数，`setDistance` 拒绝负数，默认距离 2。`toProtobuf` 把三者都写进 `ItemNear`，负项作为末尾的孩子放在 children 列表里——这个顺序约定在 C++ 侧用 `num_negative_terms` 切分。

### 蓝图侧：求值顺序按命中估计排

`SimplePhraseBlueprint::createLeafSearch` 把孩子按命中估计放进 `std::multimap<uint32_t, uint32_t> order_map`，遍历时自然按 estHits 升序生成 `eval_order`。注释写得很直白："The term with fewest hits should be evaluated first."  `_estimate` 取所有孩子里最小的命中估计——短语命中不可能比最稀疏的词还多。构造 `SimplePhraseSearch` 时把 `children`、`childMatch`、`eval_order`、`tmd`、`strict` 一起传进去。`createFilterSearchImpl` 走 `create_atmost_and_filter`：作过滤器时短语退化成 And 过滤，不再检查位置——这是"位置约束只在召回路径生效"的又一个例子。

### 位置迭代器与复用缓冲

`SimplePhraseSearch` 持有一个 `std::vector<TermFieldMatchData::PositionsIterator> _iterators`，构造时按孩子数分配，`PhraseMatcher` 每次匹配都复用这块缓冲，避免为每篇文档重新分配。`_unpacked_docid` 记录上次解包的文档号，`doUnpack` 若发现是同一篇文档就直接返回——严格模式下 `doSeek` 可能多次 unpack 同一 docid，这个去重很关键。`fillPositions` 把找到的短语位置写进 `_tmd`，设置 `matchLength = _phraseLength`，并按需填 `numOccs` 与 `fieldLength`。

`TermFieldMatchDataPosition` 是位置项的最小数据单元：它带 `getElementId()`（字段元素下标）、`getPosition()`（元素内词位置）与 `getElementLen()`（元素长度）。`TermFieldMatchDataPositionKey` 把前两者组成可比较的键，优先队列按它排序。`calc_window_end_pos` 结合 `ElementGap` 决定窗口能否跨元素：当 `pos.getElementLen() + element_gap > pos.getPosition() + window` 时窗口留在本元素内，否则终点跨到下一个元素并把位置减去已越过的长度。Near 因此能表达"跨数组元素的近邻"，而 Phrase 的 `iterateToElement` 要求同一 element id——两者对元素边界的处理完全不同。

### Near 侧：位置键与优先队列

`TermFieldMatchDataPositionKey` 是 `(elementId, position)` 的组合，支持 `<` 比较——优先队列按它排序。`Iterators` 持有一个 `PriorityQueue<PosIter>`，`PosIter` 有 `curPos` / `endPos` / `lookahead` 三个迭代器：`lookahead` 用于 `get_max_pos` 在窗口终点内找最远的位置，避免重复扫描。`NegativeTermChecker` 也有自己的优先队列，按负项位置排序。`setup_fields` 按 field id 分组，只有"所有词都出现在同一字段"的组合才建 matcher——这解释了为什么跨字段的 near 查不出东西。

### 匹配结果的两类载体

`BoolMatchResult` 是最轻的结果：只要有任意一个位置窗口命中就置位，`shortcut_return` 为真时第一轮命中即返回。`SpanMatchResult` 则收集 `MatchSpan(field_id, start, end)`——`register_match` 把窗口起点与用 `get_max_pos` 扩展后的终点记下来，供高亮、`sameElement` 这类上层算子使用。`NearSearch::doUnpack` 在 `NearSearchFlags::filter_terms()` 打开时先 `get_match_spans` 再 `filter_positive_terms`，把正项位置上不属于任何匹配 span 的部分过滤掉——否则高亮会把窗口外的词也标出来。这套"匹配时记跨度、解包时按跨度过滤"的设计，让位置项既服务召回也服务展示。

<figure class="wiki-viz" data-viz="vespa-phrase-window-trace" data-kind="trace-path" data-title="文本上滑动位置窗匹配的轨迹：首词定位锚点、后续词在窗内依次对上才算中"></figure>

## 怎么实现的

### 第一步：容器侧构造与序列化

YQL 里的引号短语被 `YqlParser` 解析成 `PhraseItem`，每个词是一个 `WordItem`；`NearItem` 由 `near(field, distance)` 函数构造，`addNegativeItem` 的等价操作把负项追加到孩子末尾。`PhraseItem.toProtobuf` 写 `ItemPhrase`，`NearItem.toProtobuf` 写 `ItemNear` 并带上 `distance` / `num_negative_terms` / `exclusion_distance`。这两个消息类型与普通的 `ItemWord` 完全不同——内容节点据此知道要走位置匹配路径。

### 第二步：反序列化成 C++ 节点树

`proto_tree_converter.hpp` 的 `handle(ItemPhrase&)` / `handle(ItemNear&)` 读回词项与参数，构造对应的 Proton 节点。`BlueprintBuilderVisitor` 把短语节点改写成 `SimplePhraseBlueprint`（带 expensive cost tier，因为位置匹配比普通词贵），把 near 节点改写成对应的 near blueprint。`addTerm` 逐孩子加词，短语蓝图按最小命中估计定 `_estimate`。

### 第三步：短语的 docid 预筛

`SimplePhraseSearch::phraseSeek(doc_id)` 先调 `allTermsHaveMatch`：按 `eval_order` 对每个孩子的迭代器 `seek(doc_id)`，只要有一个词不在这篇文档就立刻返回 false。这一步只用 docid 倒排，不碰位置——绝大多数候选在这一层就被过滤掉。只有所有词都命中同一文档，才进 `matchPhrase` 做位置对齐。这是位置项能保持可接受性能的关键：**位置检查只在少数候选上做**。

### 第四步：短语的位置对齐递归

`matchPhrase` 先 `MultiSearch::doUnpack(doc_id)` 把所有孩子的位置数据解出来，再交给 `PhraseMatcher::hasMatch()`。若只有一个词，直接返回 true。多个词时，以 `eval_order[0]` 词的当前位置为锚点：`_element_id = elementId(first)`，`_position = position(first) - first_word_index`——若该位置太靠前（小于词序号），这篇文档不可能容纳整个短语，直接 false。之后递归检查第 2、3…个词：`position(word_index) == _position + word_index` 才算对上；大于期望值就放弃当前锚点，外层循环推进首词迭代器试下一个锚点。

### 第五步：Near 的滑动窗口

`NearSearchBase::doSeek` 先让所有正项 seek 到 docid，全部命中才调 `match(docid)`。`NearSearch::match` 对每个 matcher 调 `Iterators::match(window, ...)`：初始化时把每个正项的第一个位置放进优先队列，`_maxOcc` 记最大位置。每轮取队首位置算 `lastAllowed = calc_window_end_pos(front, window, gap)`；若 `lastAllowed >= _maxOcc`，所有词落在窗口内，记命中；否则推进队首迭代器、更新 `_maxOcc`、调整堆，继续滑。队列让"当前最小位置"始终在队首，避免了每轮扫所有词。

### 第六步：负项排除与 span 收集

有负项时 `NegativeTermChecker::setup` 把负项位置也放进优先队列。`check_window` 检查每个负项是否落在当前窗口的排除范围内——若是，窗口作废。`max_window_end` 把窗口终点收缩到负项排除边界之前，保证后续扩展不越过这条线。若查询还要求返回 match span（`collect_spans` 为真），`get_max_pos` 用 lookahead 迭代器在窗口内找最远位置，`register_match(MatchSpan(field_id, start, end))` 把跨度记下来，供高亮与 `sameElement` 这类上层算子使用。

### 第七步：严格模式与解包去重

`SimplePhraseSearch::doSeek` 在非严格模式下只检查当前 docid；严格模式下还要 `doStrictSeek`：若当前 docid 没匹配，就用命中估计最少的孩子 (`best_child`) 跳到下一个候选，再试 `phraseSeek`，直到匹配或到末尾。`doUnpack` 用 `_unpacked_docid` 去重——同一文档被多次 unpack 时只做一次 `fillPositions`。这两处配合让 strict 路径既能找到下一个真实命中，又不会重复填位置数据。

### 第八步：过滤器降级

短语与 near 的 `createFilterSearchImpl` 都走 And/AtMost 过滤：作过滤器时只要求所有词出现在文档中，不检查位置。这意味着同一个查询项放在 filter 位置与 recall 位置语义不同——过滤路径更快但更松。把该做短语匹配的项放进 filter 会带回大量位置不符的候选，这是配置错误而非机制缺陷。

<figure class="wiki-viz" data-viz="vespa-phrase-order-diff" data-kind="state-diff" data-title="词全在不按序与按序时的命中差异：词集合相同、顺序约束改变结果"></figure>

## 一次操作里数据怎么变

设文档 d 的 `title` 字段位置序列是：`0:wireless, 1:mobile, 2:charging, 3:fast, 4:wireless, 5:charging`。查询短语 `"wireless charging"` 有两个词。看位置怎么被消费。

1. **构造**：`PhraseItem` 持有两个 `WordItem`，`explicit = true`。`toProtobuf` 写 `ItemPhrase`，children 是 `wireless` 与 `charging`。
2. **docid 预筛**：`allTermsHaveMatch(d)` 让两个词的迭代器都 seek 到 d，都命中，进入 `matchPhrase`。这一步还不知道位置是否连续。
3. **锚点 1**：首词 `wireless` 的第一个位置是 0，`_position = 0 - 0 = 0`。检查第二词是否在同一 element 的位置 1——实际是 `mobile` 在位置 1，`charging` 在位置 2。递归判定 `position(1) = 2 != 1`，且 `2 > 1`，返回 false。锚点 1 失败。
4. **锚点 2**：外层推进首词迭代器到位置 4 的 `wireless`，`_position = 4`。检查第二词期望位置 5——`charging` 恰好在位置 5，对上。递归走完，返回 true。文档 d 命中短语。
5. **解包**：`fillPositions` 以第二个词的位置迭代器写回一个 `TermFieldMatchDataPosition`，`matchLength = 2`，`numOccs = 1`。高亮据此标出位置 4-5 这段。
6. **对照 Near**：若查询是 `near(title, 3)` 的两个词，`calc_window_end_pos(位置0, window=3)` 得到窗口终点 3，而 `charging` 在位置 2，落在窗口内——锚点 1 就命中。Near 比 Phrase 松：不要求紧邻，只要求在窗口内。

整条链里最值得记住的是**位置检查发生在 docid 预筛之后**：`allTermsHaveMatch` 先砍掉绝大多数候选，位置递归只在少数文档上跑。没有这层预筛，短语查询就得对每篇候选扫位置序列，代价不可接受。

位置数据本身也在这条链上被复用：同一个 `TermFieldMatchData` 先供 `allTermsHaveMatch` 判断词在不在文档，再供 `PhraseMatcher` 做位置对齐，最后 `fillPositions` 把命中位置写回同一个对象供排序与高亮使用。一次 seek 解出的位置数据服务了"召回判定、短语对齐、结果展示"三个阶段，没有重复解析 posting。严格模式下的 `_unpacked_docid` 去重进一步保证同一文档的这三个阶段只走一遍。

对照 ONEAR 的情形再多看一步：若查询是 `onear(title, 5, 1, 2)`（窗口 5、一个负项、排除距离 2），负项位置放进 `NegativeTermChecker` 的优先队列。`check_window` 检查锚点 0 到终点 5 的窗口是否被负项位置落在排除范围内——若负项在位置 3，它会打破窗口，这个锚点作废；`max_window_end` 把窗口终点收缩到位置 0（3 减去排除距离 2 再减 1），避免后续扩展越过负项。这就是"near 再加一个不能出现的词"的机械过程：同一套滑动窗口，多挂一个优先队列做排除检查。

## 关键取舍

**Phrase 严格 vs Near 宽松。** Phrase 要求位置连续（差 1），召回最准但漏掉插入一个词的变体；Near 给一个窗口，容忍插入词，代价是可能匹配语义不相干的组合。`defaultDistance = 2` 是折中值。

**求值顺序按命中估计排。** `_eval_order` 把最稀疏的词放前面，锚点最少、位置递归次数最少。`multimap` 的插入天然按 estHits 升序，不需要额外排序。

**位置匹配只在候选上做。** docid 预筛先过滤，位置递归只跑在"所有词都命中"的文档上。这是位置项能与普通布尔项性能可比的前提——窗口越大，通过预筛的候选越多，位置扫描代价随之上升。

**负项排除的优先队列。** ONEAR 用第二个优先队列维护负项位置，`check_window` 逐窗口检查。这让"A 与 B 近邻且 C 不插在中间"能表达，代价是每篇候选多一次归并。

## 边界与常见误解

- **以为 And 连接两个词等价于短语，其实 And 只看文档号不看位置。** 两个词相隔几百字也会命中 And；短语要求位置连续，这是完全不同的语义。

- **以为 Near 也要求按序，其实 Near 只看窗口覆盖。** `Iterators::match` 用最小位置出队、检查最大位置是否在窗口内，不要求词的相对顺序；ONEAR 才加顺序约束（由 Matcher 的另一种实现处理）。

- **以为负项可以放在任意位置，其实它们必须是 children 列表的末尾 N 个。** `num_negative_terms` 用下标切分，放错位置会把正项当负项排除。

- **以为短语能跨字段元素匹配，其实 `iterateToElement` 要求同一个 element id。** `wireless` 在数组第 0 项、`charging` 在第 1 项不算短语命中；Near 用 element gap 处理跨元素窗口，行为不同。

- **以为作过滤器时也检查位置，其实走 And/AtMost 过滤。** `createFilterSearchImpl` 退化成纯文档号匹配，位置约束只在召回路径生效。放错位置会带回大量位置不符的候选。

- **以为 `explicit` 影响匹配语义，其实它只记录是不是用户写引号。** 它影响的是改写器是否拆短语，不改变 `PhraseMatcher` 的对齐逻辑。

- **以为严格模式每篇文档都做完整位置递归，其实 `_unpacked_docid` 会去重。** 同一 docid 被多次 unpack 时只填一次位置，避免 strict seek 反复扫位置序列。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `container-search/src/main/java/com/yahoo/prelude/query/PhraseItem.java` | `PhraseItem` | 词项白名单、索引名下传、显式标记 |
| `container-search/src/main/java/com/yahoo/prelude/query/NearItem.java` | `NearItem` | 窗口、负项数与排除距离的声明与序列化 |
| `searchlib/src/vespa/searchlib/queryeval/simple_phrase_blueprint.cpp` | `SimplePhraseBlueprint` | 按命中估计排求值顺序、过滤器降级 |
| `searchlib/src/vespa/searchlib/queryeval/simple_phrase_search.cpp` | `PhraseMatcher` | 位置序列上的递归对齐与位置写回 |
| `searchlib/src/vespa/searchlib/queryeval/nearsearch.cpp` | `NearSearch` / `Iterators` | 优先队列滑动窗口与负项排除 |
| `searchlib/src/vespa/searchlib/queryeval/nearsearch.h` | `NearSearchBase` | 窗口、负项、element gap 的状态 |

## 参考

- [Vespa 文档：查询语言中的短语与 NEAR](https://docs.vespa.ai/en/query-language.html)：引号短语与 `near` 算子的写法与语义。
- [Vespa 文档：文本索引与位置数据](https://docs.vespa.ai/en/reference/schema-reference.html)：为什么位置项要求字段开启位置索引。
- [Vespa 源码：simple_phrase_search.cpp](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/queryeval/simple_phrase_search.cpp)：位置对齐递归实现。

## 与主核 / AI 的关系

位置项是"同一个倒排结构能回答不同粒度问题"的典型：普通词项回答"有没有"，短语与近邻回答"在什么位置、按什么顺序"。这种粒度升级不需要新索引结构，只需 posting 多存一列位置、迭代器多一层归并。

五条工程启示：其一，**先廉价筛选再昂贵验证**——docid 预筛砍掉大部分候选，位置递归只跑在少数文档上，这是所有位置查询能可接受的前提。其二，**求值顺序按区分度排**——最稀疏的词当锚点，减少位置推进次数。其三，**窗口大小是显式旋钮**——Phrase 与 Near 的松紧差别直接映射成召回与性能的兑换。其四，**负项要有独立数据结构**——ONEAR 用第二个优先队列维护排除位置，避免每窗口重扫负项。其五，**过滤器与召回路径要分清**——同一项在 filter 位置只做文档号匹配，放错位置等于悄悄放宽语义。
