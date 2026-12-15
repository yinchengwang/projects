---
project: typesense
feature: score-results-proximity
title: score_results 的位置与邻近度打分：窗口扫描、分数位打包与三路合成
page_type: feature
schema_version: 2
refs:
  - path: include/match_score.h
    symbols: [Match, get_match_score, token_positions_t, TokenOffset, WINDOW_SIZE, MAX_DISPLACEMENT, sort2, sort3]
  - path: src/posting_list.cpp
    symbols: [get_offsets, token_positions_t, is_single_token_verbatim_match]
  - path: src/index.cpp
    symbols: [score_results, score_results2, get_distinct_id, block_intersector_t, token_bits, populate_sort_mapping]
  - path: include/field.h
    symbols: [sort_by, sort_field_const, text_match, seq_id]
  - path: include/topster.h
    symbols: [KV, Topster, match_score_index, scores]
---

# score_results 的位置与邻近度打分：窗口扫描、分数位打包与三路合成

## 先讲个场景

两篇文档都命中了查询词 `wireless bluetooth`：`A` 的正文是“wireless bluetooth headphones …”，`B` 是“wireless … 很长一段介绍 … bluetooth …”。两篇都命中两个词，typo 数也一样，谁该排前面？答案藏在倒排表的位置偏移里——`A` 的两个词紧挨着，`B` 的隔了几十个词；`A` 还把词放在开头，`B` 埋在段落中间。Typesense 在求交回调里为每个命中文档重新组装位置序列，用一个滑动窗口找出“两个词靠得最近”的那个窗口，把命中词数与窗口跨度压进一个 64 位整数；再把这个整数与默认排序字段、自定义排序值拼成 `scores[3]`，交给 Topster 做全序比较。这一页把“位置偏移怎么取”“窗口怎么滑”“分数怎么打包”“三路分数怎么合成”四件事逐层拆开，回答一个核心问题：为什么两个命中集合完全相同的文档会因为位置分布不同而换序。

还有 third 个维度值得提前摆出来：上面两篇都命中两个词，但若 `A` 的 popularity 很低而 `B` 很高，用户到底想看谁？Typesense 的答案是让文本分做第一关键字、业务排序字段做第二关键字——不是把它们加权求和。这意味着“词挨得近”永远压过“热度高”，热度只在文本分打平时决定先后。理解这条优先级，才知道 `default_sorting_field` 是次级旋钮而非相关性替代品。

这一页的路线图是：先看位置偏移如何从压缩 posting 里解出，再看滑动窗口如何在所有可能的词位置组合里挑出最优一组，然后看五路分量如何压进一个整数、整数又如何与排序字段合成三元组，最后用三篇文档的完整走位把换序过程落到具体数字上。读完应该能自己解释：为什么把查询词顺序从 `wireless bluetooth` 换成 `bluetooth wireless` 有时也会改变结果。

## 一句话职责

在倒排求交命中一个 seq_id 时，从各 token 的 posting 迭代器取回位置偏移数组，用滑动窗口算“命中词数、typo 分、邻近度、逐字匹配”并打包成 `match_score`，再与最多两个排序字段合成 `scores[3]`，构造 `KV` 交给 Topster。

## 机制是什么

### 打分的三个输入源

`score_results` 的输入可以分成三类：一是查询侧信息——`total_cost`（本轮组合的 typo 代价）、`token_bits`（哪些查询词位置被命中）、`query_suggestion`（选中的候选叶子）；二是文档侧信息——`posting_lists`（各候选词在该文档里的 posting 迭代器，带位置偏移）、`seq_id`；三是配置侧信息——`sort_fields`、`sort_order[3]`、`field_values[3]`、`default_sorting_field` 的映射结果。三类信息在 `score_results` 里汇合，产出一个 `KV`。理解这一点才不会把“文本分”和“排序字段分”混为一谈：前者来自查询与文档的位置关系，后者来自文档本身的属性。

### 单词与多词走两条路

`posting_lists.size() <= 1` 时走短路：`Match(words_present, distance, is_verbatim_match)` 直接构造，`words_present` 与 `distance` 来自同义词元信息或固定为 1 与 0，`is_verbatim_match` 在 `prioritize_exact_match && single_exact_query_token` 时由 `posting_list_t::is_single_token_verbatim_match` 判定。多词路径才需要 `get_offsets` 取位置、构造窗口。这个分叉很重要：它意味着“邻近度”只在至少两个查询词时才有意义，单词查询不存在“词彼此靠近”的概念。

### 位置偏移来自 posting 的压缩数组

`posting_list_t::get_offsets` 遍历每个 token 的 `iterator_t`，从当前块的 `offsets` 数组里按 `offset_index[curr_index]` 到 `offset_index[curr_index+1]` 取出一段压缩偏移。偏移里 `0` 是“本词是该文档最后一个词”的标记，`pos == prev_pos` 的重复值表示数组字段的一个 array_index 结束；普通位置写成 `pos-1`（因为 0 被标记占用）。结果按 array_index 分组塞进 `unordered_map<size_t, vector<token_positions_t>>`——普通字符串字段落在 key 0，数组字段每个下标一组。这一步把“按词组织的倒排偏移”转成“按文档位置组织的词序列”，是邻近度计算的数据基础。

### 滑动窗口找最近的一组命中

`Match(doc_id, token_offsets)` 构造时，先取每个 token 的第一个偏移组成 `window`，之后每轮把 window 按 offset 降序排（2 个用 `sort2`、3 个用 `sort3`、更多用 `std::sort`），以窗口里最小的 offset 为基准，统计“距它不超过 `WINDOW_SIZE`（10）的词”的数量与累积位移；然后把最小 offset 的那个 token 推进到它的下一个出现位置，重复直到窗口只剩一个元素。全程保留 `this_num_match` 最多、`this_displacement` 最小的那个窗口。这段代码回答的是“在文档所有可能的词位置组合里，哪一组让最多查询词挤在最窄的跨度内”——这正是“相邻词加分”的具体实现。

### 分数被打包进 64 位整数

`Match::get_match_score(total_cost, unique_words)` 把五个分量按位段拼成一个整数：`unique_words << 32`、`words_present << 24`、`(255 - total_cost) << 16`、`(100 - distance) << 8`、`exact_match << 0`。高位权重更大，所以比较顺序是“命中词数 → 窗口内词数 → typo → 邻近度 → 逐字匹配”。`score_results` 在收到这个分数后又做一次重打包：从 `match_score` 里解出各分量，用 `unique_tokens_found`（由 `token_bits` 的 popcount 或同义词词数决定）覆盖最高位段，重新组合后写进 `scores[match_score_index]`。这一层重打包解决了“多字段命中时 unique_words 可能只反映单字段窗口”的问题。

<figure class="wiki-viz" data-viz="typesense-token-position-array" data-kind="array-segments" data-title="token_positions_t 中每个词的偏移数组：普通字段与数组字段的分组"></figure>

## 数据结构长什么样

### token_positions_t 与 TokenOffset

`include/match_score.h` 里 `token_positions_t` 只有两个字段：`bool last_token`（本词是否是文档最后一个词）与 `std::vector<uint16_t> positions`（该词在文档里的所有出现位置，已经减去过 0 标记）。`TokenOffset` 是窗口里的一个游标：`token_id`（哪个查询词）、`offset`（该词当前考虑的出现位置）、`offset_index`（在 positions 里的第几个）。`WINDOW_SIZE = 10` 定义“多远算近”，`MAX_DISPLACEMENT = uint16_t 最大值` 作为“还没有可行窗口”的哨兵。

### Match 的六个字段

`Match` 有 `words_present`（最佳窗口内命中词数）、`distance`（最佳窗口的总位移）、`exact_match`（逐字匹配标记）、`phrase_match`（窗口内 token_id 是否按查询顺序递增）、`offsets`（最佳窗口的 TokenOffset 数组）。`phrase_match` 不在打包分数里，但构造时会被计算——它反映了“词在文档里出现的顺序是否与查询一致”，当前版本没有把它作为独立排序项。

### scores[3] 与 match_score_index

`KV` 的 `scores[3]` 是三个 `int64_t`，对应最多三个排序字段。文本分不一定总在 `scores[0]`：`score_results` 遍历 `sort_fields`，发现 `field_values[i] == &text_match_sentinel_value` 时把 `match_score` 写进 `scores[i]`，并记 `match_score_index = i`。其余槽位可能是 seq_id、geo 距离、字符串 rank 或数值字段值。`sort_order[i] == -1` 时取负——因为 Topster 全用“分数越大越好”的小顶堆比较，升序排序只能靠取负实现。

### 三路分数的来源

第一路是文本分 `match_score`，来自位置与 typo；第二路是 `default_sorting_field`，`Collection::search` 在没有用户 sort_by 时把它塞进 `sort_fields_std[1]`，值从 `field_values[1]->find(seq_id)` 取；第三路是用户自定义 sort_by（最多三个槽位，文本分若不在里面会被追加）。geo 字段单独走 `geopoint_indices`：`GeoPoint::distance` 算球面距离，`exclude_radius` 内归零，`geo_precision` 做向上取整，算完把 `field_values[i]` 换成 `geo_sentinel_value`，后续槽位读 `geopoint_distances[i]`。

### 哨兵：把“该槽位放什么”变成指针比较

`score_results` 判断一个槽位放文本分还是数值字段，用的不是字符串比较，而是指针比较：`field_values[i] == &text_match_sentinel_value`、`== &seq_id_sentinel_value`、`== &geo_sentinel_value`、`== &str_sentinel_value`。这些哨兵是几个全局地址，`populate_sort_mapping` 在装配阶段把对应槽位的 `field_values[i]` 设成哨兵地址或真实数值 map 的地址。这样打分热路径里只做一次指针相等判断，不必每命中一个文档就做字符串匹配。代价是可读性——只看 `score_results` 看不出哨兵从哪来，必须回到 `populate_sort_mapping` 与 `sort_field_const` 才能串起来。理解这一点，也就能解释为什么 `sort_fields_std` 的装配顺序（文本分在前、dsf 在后）如此关键：顺序直接决定哨兵落在哪个槽，进而决定全序比较的第一关键字。

### 位置序列为什么必须是完整数组而非只记最早一次

`token_positions_t` 保留每个词的全部出现位置，而不是只记第一次。原因是最佳窗口未必包含最早的出现：一个词在第 1 和第 20 位各出现一次，另一个词在第 19 位——最早位置组合的跨度是 19，但第二个出现组合的跨度只有 1。`Match` 构造函数每轮弹出窗口里 offset 最小的游标并推进到它的下一次出现，正是在枚举所有这类组合。若只存最早位置，这类“后出现的词挨得更近”的情况会被完全漏掉，邻近度打分就退化成“第一个词与第一个词的距离”，那显然不公平。这也解释了为什么 offset 用 `uint16_t` 数组连续存储——它要支撑反复的“推进到下一次出现”，必须是可随机访问的完整序列而非单值。

<figure class="wiki-viz" data-viz="typesense-get-match-score-window" data-kind="step-machine" data-title="get_match_score 的滑动窗口扫描：每步推进最小偏移的 token"></figure>

## 怎么实现的

### 第一步：短路的单词打分

`posting_lists.size() <= 1` 时，`score_results` 直接构造 `Match(words_present, distance, is_verbatim_match)`。`is_verbatim_match` 只在 `prioritize_exact_match`、`single_exact_query_token`（单词查询且本轮 cost 为 0）与 `is_single_token_verbatim_match` 三者同时成立时才为 1——它检查 posting 里这个 seq_id 是否逐字匹配且是文档最后一个词。同义词场景用 `syn_orig_num_tokens` 决定 words_present 与 distance，避免同义词展开后虚增词数。短路路径不碰位置数组，所以 `A`/`B` 那种“单词出现位置早晚”的差异在单词查询里不参与排序。

### 第二步：取回位置偏移

多词时调 `posting_list_t::get_offsets(posting_lists, array_token_positions)`。它从每个 `iterator_t` 的当前块取 `offsets` 与 `offset_index`，把连续区间 `[start_offset, end_offset)` 里的每个偏移解出：遇到 0 标记 `is_last_token`，遇到 `pos == prev_pos` 说明一个 array_index 结束，把当前 `positions` 封装成 `token_positions_t{is_last_token, positions}` 塞进对应 array_index 的向量。普通位置写 `pos-1`，因为 0 被占用。结果是以 array_index 为 key 的 map——数组字段的“同一个词出现在第几个元素里”被保留下来。

### 第三步：算 unique_tokens_found

`score_results` 用 `__builtin_popcount(token_bits)` 数出命中的查询词数。`token_bits` 由 `next_suggestion` 按 `token.position` 置位，多个组合命中同一批词时它不变；同义词场景 `syn_orig_num_tokens != -1` 时直接用它覆盖，理由与 f12 一致：同义词展开不能让“命中词数”虚高。这个数字会成为重打包后的最高位段，是文本分里权重最大的分量。

### 第四步：对每个 array_index 跑窗口

遍历 `array_token_positions`，跳过空向量，构造 `Match(seq_id, token_positions, false, prioritize_exact_match)`——第三个参数 `populate_window=false` 表示不保存最佳窗口的游标数组（只要分数），第四个参数控制是否做逐字校验。`Match` 构造函数里 `tokens_size = min(token_offsets.size(), WINDOW_SIZE)`：查询词多于 10 个时只取前 10 个参与窗口，避免窗口组合爆炸。窗口初始化取每个 token 的 `positions[0]`。

### 第五步：窗口排序与位移累计

每轮把 window 按 offset 降序排（2/3 个元素有专用的 `sort2`/`sort3`，更多用 `std::sort` 配合 `std::greater<TokenOffset>()`），取 `min_offset = window.back().offset`。遍历窗口：若 `window[i].offset - min_offset <= WINDOW_SIZE`，说明该词在窗口内，`this_num_match++`，同时累加 `window[i].offset - next_offset`（相邻两个词的位置差）；否则不计。这个 `this_displacement` 就是“词间距之和”——两个词紧挨着时是 1，隔五个词时是 5。

### 第六步：更新最佳窗口并推进游标

若本轮 `this_num_match > best_num_match`，或相等但 `this_displacement < best_displacement`，就更新最佳值。随后 `window.pop_back()` 弹出最小 offset 的 token，从它的 `positions` 里取下一位（`offset_index+1`），若已到末尾就跳过，否则把新游标塞回窗口。循环直到窗口只剩一个元素。这是典型的“多路归并滑窗”：每次推进当前最靠前的词，让窗口整体向右挪一格，遍历所有可能的相邻组合。

### 第七步：打包与重打包

`Match::get_match_score` 返回 `unique_words<<32 | words_present<<24 | (255-total_cost)<<16 | (100-distance)<<8 | exact_match`。`score_results` 解出各段并重新组合：用 `unique_tokens_found` 覆盖 `unique_words`，`this_words_present`、`typo_score`、`proximity`、`verbatim` 沿用解出的值。重打包后取所有 array_index 中最大的那个作为 `match_score`——数组字段里多个元素位置不同时，取“相关性最高”的那个元素的分数代表整篇文档。

### 第八步：三路合成 scores[3]

`score_results` 先按 `sort_fields` 逐个槽位填值：`text_match_sentinel_value` 填 `match_score` 并设 `match_score_index`；`seq_id_sentinel_value` 填 seq_id；`geo_sentinel_value` 填算好的 `geopoint_distances[i]`；`str_sentinel_value` 从 `str_sort_index` 取 rank；其余从 `field_values[i]` 按 seq_id 查数值，缺字段时填 `INT64_MIN`。`sort_order[i] == -1` 的槽位取负。最后 `distinct_id` 在有 group_by 时由 `get_distinct_id` 对 facet 哈希做 `hash_combine`，构造 `KV(field_id, query_index, token_bits, seq_id, distinct_id, match_score_index, scores)` 并 `add` 进 Topster。

### 第九步：score_results2 的变体

`score_results2` 是 infix 与 wildcard 路径用的简化版：它只返回 `match_score`（通过引用参数），不构造 KV、不填排序槽位。它的打包顺序与 `score_results` 略有不同——`this_words_present << 32 | unique_words << 24 | ...`，把窗口内词数放最高位，因为数组字段场景下 unique_words 只能从窗口近似。读代码时别把两个函数的位段语义混用。

### 第十步：排序字段的默认装配

`Collection::search` 在没有用户 sort_by 时把 `sort_fields_std` 装配成 `[_text_match:desc, default_sorting_field:desc]`（无默认排序字段时第二项是 `_seq_id:desc`）；若用户给了 sort_by 但没有 `_text_match`，会在不满三项时追加它。这解释了为什么 `scores[0]` 通常是文本分、`scores[1]` 是默认排序字段——不是硬编码，而是装配顺序的结果。用户最多只能给三项，超过 422 拒绝。

<figure class="wiki-viz" data-viz="typesense-score-composition-matrix" data-kind="matrix-grid" data-title="匹配词数 × 邻近度 × 静态分的合成分解：三路分数如何加权"></figure>

## 一次操作里数据怎么变

查询 `wireless bluetooth`，两篇文档命中同一组 token，但位置不同。设 `total_cost=0`、`token_bits=0b11`（两个词都命中）、`unique_tokens_found=2`。

| 文档 | token 0 位置 | token 1 位置 | 最佳窗口位移 | 打包 match_score（高位→低位） |
|---|---|---|---|---|
| A | [1] | [2] | 1 | 2 / 2 / 255 / 99 / 0 |
| B | [1] | [40] | 0（无共同窗口） | 2 / 1 / 255 / 100 / 0 |
| C | [1] | [8] | 7 | 2 / 2 / 255 / 93 / 0 |

`A` 的两词相邻，窗口内命中 2 词、位移 1，邻近度段是 `100-1=99`。`B` 的两词相距 39，超过 `WINDOW_SIZE=10`，窗口永远凑不齐 2 词，只能取 `this_num_match=1` 的窗口——`words_present` 从 2 掉到 1，在更高位段就输给 `A`，即使它的 `distance` 段是 100 也无济于事。`C` 相距 7 在窗口内，位移 7，邻近度段 93。于是排序是 `A > C > B`：不是简单计数，而是“窗口内词数优先、跨度次之”。

再看静态分干预：若 `default_sorting_field = popularity`，`A` 的 popularity=5，`C` 的 popularity=100，`scores[0]` 是文本分、`scores[1]` 是 popularity。Topster 用 `std::tie(scores[0], scores[1], scores[2], key)` 比较，文本分不同的 A 与 C 不会因 popularity 换序；但文本分相同的两篇文档会由 popularity 决定先后——这就是 `default_sorting_field` 干预文本排序的边界：它是次级键，不是替代品。

把查询词顺序换成 `bluetooth wireless` 又会怎样？`token_bits` 仍按 `token.position` 置位，两个词的位置从 `parse_search_query` 重新编号；`Match` 的 `phrase_match` 字段会检测窗口里 token_id 是否按查询顺序递增——A 的文档里 wireless 在 bluetooth 之前，换序后 token_id 序列变成降序，`phrase_match=0`。当前版本的位打包不把 phrase_match 写进 `match_score`，所以换序不会改变 A 的文本分；但代码里已经算好了这个标记，将来要加“短语顺序”权重不必重新扫描位置。这提醒读者：位置信息的价值不止邻近度，顺序信号也一并被算出来了。

最后看一个数组字段的例子。若文档有两个 tag 元素：元素 #0 只有 wireless（位置 [1]），元素 #2 只有 bluetooth（位置 [7]）。`get_offsets` 把它们分进 key 0 与 key 2 两组，每组各跑一次 `Match`，都只有 1 个词命中。另一篇文档把两个词都放进元素 #2（位置 [3,4]），该组命中 2 词、位移 1——它的 `mod_match_score` 在“窗口内词数”这一位上更高，整篇文档胜出。数组字段的分组让“同一个元素里同现”比“跨元素各出现一次”更相关，这正是按 array_index 分组而非把全文位置拼在一起的原因。

## 关键取舍

### 窗口内词数优先于跨度

打包时 `words_present` 在 `distance` 高位，所以“两个词都在窗口内但隔得远”仍优于“只有一个词在窗口内但位移为 0”。这是有意的取舍：召回更多查询词比词挨得更近更重要。若反过来，只命中一个词的文档会因为距离 0 排到前面，显然不合理。

### WINDOW_SIZE 固定为 10

窗口跨度上限写死为 10，不随查询词数或字段长度变化。代价是长文档的远端同现不算邻近，好处是计算量有界且语义稳定——“十词以内算相邻”对用户是可理解的近似。查询词超过 10 个时只取前 10 个参与窗口，同样是为了控计算量。

### 数组字段取最高分子元素

数组字段按 array_index 分组，每个元素各算一次 Match，最后取 `mod_match_score` 最大的。这让“某个元素里两词紧挨着”的文档胜过“每个元素里都只有一个词”的文档，符合直觉；代价是一个文档要算多次窗口，数组很长时开销上升。

### 文本分与静态分的层级

`scores[3]` 是定长的层级比较，文本分在某一槽、静态分在另一槽，不存在加权求和。好处是比较稳定、可解释；代价是用户无法表达“文本相关性权重 0.7、popularity 权重 0.3”这种连续权衡——只能靠调整槽位顺序实现离散优先级。

## 边界与常见误解

**误解一：以为邻近度是两个词的绝对距离。** 实际是窗口内相邻 offset 的差值累加（`this_displacement`），且只统计距最小 offset 不超过 `WINDOW_SIZE` 的词；超出窗口的词根本不参与。

**误解二：以为两个词命中就一定算邻近。** 若两词相距超过 10，窗口凑不齐 `this_num_match=2`，`words_present` 会掉到 1——这正是上例 B 换序的原因。

**误解三：以为文本分总在 `scores[0]`。** `score_results` 按 `sort_fields` 找到 `text_match_sentinel_value` 的槽位才写入，并用 `match_score_index` 记录位置；用户自定义排序可以把它放到别的槽。

**误解四：以为升序排序靠比较函数反转。** 所有槽位在 `sort_order[i] == -1` 时取负，Topster 仍然只做“越大越好”的比较。取负是升序的唯一实现方式。

**误解五：以为 `score_results2` 与 `score_results` 位段一样。** 前者把 `this_words_present` 放最高 8 位、`unique_words` 放次高，后者相反——两条路径的语义不同，不能混用解析代码。

**误解六：以为同义词展开会提高命中词数。** `syn_orig_num_tokens != -1` 时 `words_present` 与 `proximity` 都被覆盖成原查询词数对应的值，`token_bits` 也重置为前 N 位，就是为了防止虚高。

**误解七：以为 `phrase_match` 会影响当前排序。** `Match` 构造时会算它（窗口内 token_id 是否按查询顺序递增），但 `get_match_score` 的位打包没有写入这一项——它是为将来预留的信号，当前版本不参与比较。

**误解八：以为数组字段把全文位置拼成一个序列。** `get_offsets` 按 array_index 分组，每组单独跑窗口取最高分。"跨元素各命中一词"不会等同于"同元素命中两词"，这是数组字段与字符串字段在邻近度上的本质区别。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/match_score.h` | `Match`、`token_positions_t`、`TokenOffset` | 滑动窗口构造、位移累计、位段打包 |
| `include/match_score.h` | `WINDOW_SIZE`、`MAX_DISPLACEMENT`、`sort2`、`sort3` | 窗口上限、哨兵与有序数组专用排序 |
| `src/posting_list.cpp` | `get_offsets`、`is_single_token_verbatim_match` | 位置偏移解码与逐字匹配判定 |
| `src/index.cpp` | `score_results` | 单词短路、重打包、三路合成、KV 入堆 |
| `src/index.cpp` | `score_results2` | infix/wildcard 路径的简化打分 |
| `src/index.cpp` | `get_distinct_id`、`block_intersector_t` | 分组键计算与打分回调调度 |
| `include/field.h` | `sort_by`、`sort_field_const` | 排序字段装配与哨兵名 |
| `include/topster.h` | `KV`、`Topster`、`match_score_index` | scores 全序比较与文本分槽位标记 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：本文全部符号与位打包逻辑的出处。
- [Okapi BM25 与邻近度排序](https://en.wikipedia.org/wiki/Okapi_BM25)：词频与位置加权的经典信息检索背景。
- [Typesense 官方文档：sorting](https://typesense.org/docs/guide/sorting.html)：`sort_by` 与 `_text_match` 的用户侧语义。
- [位域打包（bit packing）](https://en.wikipedia.org/wiki/Bit_field)：把多个分量拼进一个整数的通用做法。

## 与主核 / AI 的关系

主核（`engine/db/`）的排序多靠标量比较；Typesense 把“位置邻近度”编码进一个可分段的整数，让 Topster 的四元组比较同时表达文本相关性与业务排序。五条工程启示：

1. **把多指标压进一个可比较整数。** 位段打包让一次整数比较就能表达“命中词数优先、跨度次之、typo 再次”，比多轮比较器更简洁。
2. **窗口扫描是“在组合空间里找最优”。** 每步推进最靠前的游标、保留最佳窗口——这类滑动窗口模式在很多“找最近同现”的场景都能复用。
3. **阈值要显式。** `WINDOW_SIZE=10` 写死在常量里，语义清晰；与其让它隐式随数据变化，不如固定一个用户能理解的值。
4. **次级排序键不是加权求和。** `scores[3]` 是层级比较，适合“先相关性再热度”；要连续权重就得另设计，别硬塞。
5. **注意同名函数的语义漂移。** `score_results` 与 `score_results2` 位段顺序不同，复用代码前必须逐位核对——这类细节是源码阅读最容易踩的坑。
