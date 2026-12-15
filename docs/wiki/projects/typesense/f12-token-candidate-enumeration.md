---
project: typesense
feature: token-candidate-enumeration
title: Token 候选枚举与 next_suggestion：笛卡尔积组合与最小 cost 优先
page_type: feature
schema_version: 2
refs:
  - path: src/index.cpp
    symbols: [fuzzy_search_fields, get_bounded_typo_cost, search_all_candidates, search_candidates, next_suggestion, next_suggestion2, find_across_fields, token_cost_cache, query_hashes]
  - path: src/art.cpp
    symbols: [art_fuzzy_search, art_fuzzy_recurse, art_topk_iter, compare_art_leaf_score]
  - path: include/index.h
    symbols: [tok_candidates, token_candidates, token_t, COMBINATION_MIN_LIMIT, COMBINATION_MAX_LIMIT, MAX_CANDIDATES_DEFAULT, TYPO_TOKENS_THRESHOLD]
  - path: include/art.h
    symbols: [token_ordering, FREQUENCY, MAX_SCORE, art_leaf]
---

# Token 候选枚举与 next_suggestion：笛卡尔积组合与最小 cost 优先

## 先讲个场景

用户输入“michal jordan”想搜“Michael Jordan”：两个词都各有一个字母的拼写错误；再加一个字段过滤，引擎要在毫秒级里决定“先试哪种纠错组合”。直觉做法是穷举所有可能的改法——每个词有原词、一错、两错若干候选，全组合起来可能有几百上千种，每种都要跑一次倒排表求交，代价不可接受。Typesense 的答案是把这件事拆成两层：先为每个 token 在 ART 树上枚举出实际存在的候选词（不是编造的编辑距离变体），每个候选带一个 typo cost；再用 `next_suggestion` 把这些候选数组按整数 n 分解成组合，按 n 递增的顺序逐个尝试。因为 n 的顺序天然对应“各维下标从小到大”，而候选数组又按 cost 排序，所以先试到的一定是总体最便宜的组合——精确命中优先于纠错，一错优先于两错。这一页把“候选怎么枚举”和“组合怎么按 cost 递增取出”两件事拆开讲清楚。

## 一句话职责

为每个查询 token 在多个字段上枚举带 typo cost 的候选词形成候选数组，再用 `next_suggestion` / `next_suggestion2` 把整数 n 按混合基数分解成各 token 的下标组合，按 n 递增也就是总 cost 从小到大的顺序交给倒排求交与打分。

## 机制是什么

### 两层枚举，不是一个循环

候选枚举分两层，很多人会混为一谈。第一层在 `fuzzy_search_fields` 里：它决定“每个 token 允许哪些 cost”，对每个 (token, cost, field) 调 `art_fuzzy_search` 把真实存在的叶子取回来，填入 `token_candidates_vec`。第二层在 `search_candidates` / `search_all_candidates` 里：它用 `next_suggestion` 把整数 n 分解成“每个 token 选哪个候选”，逐个组合跑求交。第一层产出的是“每个维度有哪些取值”，第二层产出的是“某一轮取哪组值”。两层都由整数 n 驱动，但 n 的含义不同——第一层的 n 枚举的是 cost 向量，第二层的 n 枚举的是候选下标向量。

### cost 是 typo 距离，前缀另算

`art_fuzzy_search` 返回叶子的 typo 距离，它有界：`get_bounded_typo_cost(2, token.length(), min_len_1typo, min_len_2typo)` 根据词长决定上限——短于 `min_len_1typo` 时直接返回 0（太短的词不做纠错），短于 `min_len_2typo` 时最多 1，长词最多 2。候选数组按 cost 分组枚举：n=0 对应所有 token 取 cost 0，n 递增时某些 token 的 cost 抬到 1、2。`fuzzy_search_fields` 的外层循环把这些 cost 组合逐个试，当某个 token 在某个 cost 下找不到任何叶子时，它会把该 cost 从 `token_to_costs[token_index]` 里删掉并重置 n=-1 重来——这是“这个错字级别在本词上不存在，别在它身上浪费后续组合”的剪枝。

### 候选来自真实索引，不是编辑距离工厂

一个关键点：候选不是对原词做编辑距离生成所有变体再去查，而是用 `art_fuzzy_search` 在 ART 上按有界编辑距离遍历，只把索引里**真实存在**的叶子收进结果。`art_fuzzy_search` 内部用两行 DP 数组 `irow`/`jrow` 剪枝，找出代价不超过 `max_cost` 的节点，交给 `art_topk_iter` 按 `token_order` 取前 `max_words` 个叶子，最后按 `compare_art_leaf_score` 或 `compare_art_leaf_frequency` 排序。精确叶子在 `min_cost == 0` 时会被插到结果最前面。这解释了为什么一个生僻错字可能没有任何候选——索引里没有相近的词，枚举结果为空。

### 组合按 n 递增就是按 cost 递增

`next_suggestion2` 与 `next_suggestion` 都用 `ldiv` 把 n 分解成各维下标：`q = ldiv(q.quot, candidates.size())`，余数 `q.rem` 是该 token 的下标。这本质上是混合基数计数——第 0 维变化最慢，最后一维变化最快。如果每个候选数组按 cost 从小到大排列，那么 n 从 0 递增时，先遍历到的是“各 token 都取第 0 个（最便宜）候选”的组合，然后才逐步把靠后的维度升级到更贵的候选。这个性质让“先试便宜的”不需要额外的优先队列：只要按顺序枚举 n，顺序天然就是 cost 顺序。

<figure class="wiki-viz" data-viz="typesense-token-candidate-tree" data-kind="tree-ops" data-title="token_candidates_vec 中每个 token 的候选叶子树：多词纠错为何是笛卡尔积"></figure>

## 数据结构长什么样

### tok_candidates：一个 token 的候选数组

`include/index.h` 里 `tok_candidates` 有四个字段：`token`（原始 `token_t`，带 `position`、`value`、`is_prefix_searched`、`root_len`、`num_typos`）、`cost`（本轮允许/得到的 typo cost）、`prefix_search`（是否前缀搜索）、`candidates`（`std::vector<std::string>`，实际候选词文本）。注意 `tok_candidates` 用的是字符串候选，而旧的 `token_candidates`（标记了 `// FIXME: deprecated`）用的是 `art_leaf*` 指针候选——新路径 `search_all_candidates` 用前者，老路径 `search_candidates` 用后者。这个区别在读源码时很容易看错，因为两个结构只差一个字母。

### token_to_costs 与 token_cost_cache

`fuzzy_search_fields` 还维护两个辅助结构：`token_to_costs` 是 `vector<vector<int>>`，每个 token 一个 cost 列表（如 [[0,1,2],[0,1]]），它的乘积就是 cost 组合总数 N；`token_cost_cache` 是 `sparse_hash_map<string, vector<art_leaf*>>`，key 是 `token + to_string(cost)`，缓存 (token, cost) 到叶子的映射，避免同一 token 在不同 cost 组合里重复跑 ART 遍历。缓存的 emplace 只在叶子非空时发生——空结果不缓存，因为后续可能因为 cost 变化而有不同结果。

### 组合参与者的字段

`next_suggestion` 接收 `token_candidates_vec`、`n`，输出 `actual_query_suggestion`（按原始 token 顺序的 `art_leaf*` 数组）、`query_suggestion`（可能重排过的数组）、`syn_orig_num_tokens`（同义词原始词数，-1 表示无同义词）、`token_bits`（命中的 token 位置位图）、`qhash`（组合哈希）。`next_suggestion2` 接收 `tok_candidates`，输出 `query_suggestion`（`token_t` 数组）与 `qhash`。`token_bits` 用 `1UL << token.position` 置位，让打分阶段能算出“有多少个不同的查询词被命中”，`syn_orig_num_tokens` 不为 -1 时会覆盖这个计数，避免同义词展开后虚增命中词数。

### 组合数的三个上限

`N` 是各维候选数的乘积，可能很大；`combination_limit` 有三道闸门：`fuzzy_search_fields` 里按 `exhaustive_search` 取 `COMBINATION_MIN_LIMIT`（10）或 `COMBINATION_MAX_LIMIT`（10000）；`search_all_candidates` 里单字段加前缀搜索时取 `max_candidates`，否则取 `max(COMBINATION_MIN_LIMIT, max_candidates)`；`search_candidates` 里取 `COMBINATION_MAX_LIMIT` 或 `COMBINATION_MIN_LIMIT`。`max_candidates` 默认来自 `MAX_CANDIDATES_DEFAULT`（4），manager 层在 exhaustive 时填 10000。这三道闸门层层收窄，保证长尾查询不会把组合枚举拖到天文数字。

### 从 token 位置到位图的两套编号

`token_t.position` 与 `token_bits` 用的是两套很容易混淆的编号。前者是查询词在原查询里的位置，由 `parse_search_query` 在切词时写入——它决定 `next_suggestion` 里 `1UL << token.position` 的置位位置，也决定混合基数分解时“哪个词是最后一维”。后者是位图本身，打分阶段用 `__builtin_popcount(token_bits)` 数出命中了几个不同的查询词，作为 `unique_tokens_found` 参与 `Match::get_match_score`。同义词场景下 `syn_orig_num_tokens != -1`，`next_suggestion` 会把 token_bits 重新置成前 N 位全 1，让命中词数按原查询计而不是展开后的同义词数——否则一句两词的查询展开成四词同义词后，明明只命中两个词却会被算成四个，文本分虚高。

### token_cost_cache 的键为什么是字符串拼接

缓存键是 `token + std::to_string(cost)`，而不是叶子的地址或结构体。原因是同一个词在不同的 cost 组合轮次里会反复出现：三词查询的 cost 向量 [0,0,0]、[0,0,1]、[0,1,1] 中，第一个词的 cost 0 被用了三次，每次重跑 `art_fuzzy_search` 都是浪费。字符串键把 (词, cost) 这个二元组压成一个可哈希值，`token_cost_cache.count(...)` 命中就直接复用 leaves。缓存只在 leaves 非空时 emplace——空结果不缓存，因为同一 (token, cost) 在不同字段配置下可能有不同结论，而且空结果的重复遍历本来就很便宜。这是典型的“用一点内存换掉热路径上的重复树遍历”。

### 两条组合路径的结构对照

`search_all_candidates` 用 `tok_candidates`（字符串候选），走 `next_suggestion2`；`search_candidates` 用 `token_candidates`（`art_leaf*` 候选），走 `next_suggestion`。两条路径并存是因为历史演进——`token_candidates` 在头文件里标了 `// FIXME: deprecated`，但老路径仍在 override、同义词等场景被调用。对照着读才能理解为什么 `next_suggestion` 要额外算 `exact_match`（它需要叶子的 `key_len` 与首字节来判断逐字匹配），而 `next_suggestion2` 只需要比较字符串长度。读懂这层，就不会把两条路径的 qhash 算法混为一谈。

<figure class="wiki-viz" data-viz="typesense-next-suggestion-machine" data-kind="step-machine" data-title="next_suggestion 的 ldiv 分解：状态向量逐维递增、总 cost 随之变化"></figure>

## 怎么实现的

### 第一步：构造 cost 列表

`fuzzy_search_fields` 开头为每个 token 调一次 `get_bounded_typo_cost(2, token.length(), min_len_1typo, min_len_2typo)`，把 0 到 bounded_cost 的所有整数压进 `all_costs`，再 push 到 `token_to_costs`。这里的上限固定传 2，但会被词长与两个 min_len 参数压低——短词只跑 cost 0，长词才跑 0/1/2。这个列表的长度决定了 cost 组合的总数 N，也决定了后面每个 token 有多少种“纠错预算”可选。读代码时别把这里的 2 误认为“永远允许两个错字”，真正上限由 `get_bounded_typo_cost` 决定。

### 第二步：外层循环枚举 cost 组合

`while (n < N && n < combination_limit)` 每轮先用 `ldiv` 把 n 分解成各 token 的 cost 向量：`for i from last to 0`，`q = ldiv(q.quot, token_to_costs[i].size())`，`costs[i] = token_to_costs[i][q.rem]`。这就是混合基数分解——最后一维变化最快。注释里给了三词查询的例子：[0,0,0]、[0,0,1]、[0,1,1]……。每轮开头有 `RETURN_CIRCUIT_BREAKER`，超时直接返回。

### 第三步：逐 token 取候选叶子

对每个 token，`fuzzy_search_fields` 先拼 `token_cost_hash = token + to_string(costs[token_index])`，查 `token_cost_cache`；命中就用缓存的 leaves，未命中就在每个字段上跑 `art_fuzzy_search`。跑之前有两个前置判断：字段 locale 非空且非 en、且不是西里尔语时，把 `field_num_typos` 强制为 0——源码注释写明“disable fuzzy trie traversal for non-english locales”，这是为了避免在ICU 断词的字段上做字符级纠错。若本轮 cost 超过字段允许的 typo 数，跳过该字段。前缀搜索时 `token_len = token.length()`，否则是 `token.length()+1`（把结尾的 `\0` 算进 key）。

### 第四步：空候选的回退

若某 token 在所有字段上都没找到叶子，`fuzzy_search_fields` 不会傻等：它从 `token_to_costs[token_index]` 里删掉当前 cost，若该列表空了就 `return`（这个 token 在允许范围内根本无解，drop tokens 会在上层处理）；否则把 n 设为 -1、重算 N、`goto resume_typo_loop` 重新枚举 cost 组合。这个回退很关键——它让“cost=2 无结果”自动退化到只试 cost=0/1 的组合，而不需要调用方预先知道哪些 cost 可行。

### 第五步：候选去重与封装

拿到 leaves 后，代码用 `leaf_token_set`（`unordered_set<string>`）把同一文本的多字段叶子去重——同一个词在 title 和 desc 两个字段都命中，只保留一个候选文本。然后封装成 `tok_candidates{query_tokens[i], costs[i], is_prefix_searched, leaf_tokens}` push 进 `token_candidates_vec`。当该向量长度等于查询词数（所有 token 都有候选）时，才调用 `search_all_candidates` 进入候选组合阶段。任何一个 token 在某种 cost 下无解并触发 return，整轮 cost 组合就结束。

### 第六步：裁剪过长的前缀候选

`search_all_candidates` 开头处理一个特例：若 `token_candidates_vec.back().candidates.size() > max_candidates`，说明最后一个 token 的前缀搜索匹配了太多长尾词。它先调 `find_across_fields(query_tokens, ..., temp_ids)` 拿到其他词约束下的可行 ID 集合，再对每个候选词做 `art_search` + `posting_t::contains_atleast_one`：候选词只有在可行 ID 集合里至少命中一个文档时才被保留，最多留 `max_candidates` 个（`goto outer_loop` 提前跳出）。这一步把“前缀展开出的几百个词”砍到与真实文档交集相关的少数几个。

### 第七步：next_suggestion2 分解组合下标

`search_all_candidates` 的组合循环里，`next_suggestion2(token_candidates_vec, n, query_suggestion, qhash)` 用 `ldiv` 把 n 分解为各 token 的下标：`q = ldiv(q.quot, candidates.size())`，取 `candidates[q.rem]` 作为该 token 的本轮候选文本。它还判断 `is_prefix_searched`——候选文本比原词长度加 cost 还长时视为前缀命中；`actual_cost = 2 * cost + is_prefix_searched`，把前缀额外记一分。每个候选文本用 `StringUtils::hash_wy` 哈希后 `hash_combine` 进 `qhash`，供上层去重。这里用 `2*cost` 而不是 `cost`，是为了给前缀搜索留出权重空间。

### 第八步：next_suggestion 的叶子版分解

老路径 `search_candidates` 用 `next_suggestion` 处理 `token_candidates`（`art_leaf*` 候选）。它同样用 `ldiv` 分解，但多出几件事：判断 `exact_match = cost == 0 && token_size == leaf->key_len-1`（本轮候选是否精确等于原词），据此决定 `incr_for_prefix_search`；计算 `actual_cost = 2*cost + incr_for_prefix_search`；把 `1UL << token.position` 并进 `token_bits`；用叶子地址做 `qhash`。最后若 `syn_orig_num_tokens != -1`，把 `token_bits` 重置为前 `syn_orig_num_tokens` 位全置——同义词场景下命中词数以原查询为准。

### 第九步：qhash 跳过重复组合

`search_candidates` 每轮先查 `query_hashes.find(qhash)`，已存在就 `continue`，否则插入。这解决的是“不同 n 落到同一组叶子”的问题：同义词归约后多个 n 可能选中相同的叶子组合，用地址哈希能精确识别。注意 `next_suggestion2` 用文本哈希（`hash_wy`），`next_suggestion` 用地址哈希——前者跨字段同文本会合并，后者不会，这与两条路径的候选形态（字符串 vs 叶子指针）一致。

### 第十步：组合交给求交与打分

每轮组合取出后，`search_candidates` 把选中的叶子 `values`（posting 指针）收进 `posting_lists`，构造 `result_iter_state_t`，交给 `block_intersector_t` 并行求交。单 token 且 `total_cost == 0` 时打开 `single_exact_query_token`，让 `score_results` 做逐字匹配加分。`total_cost` 直接参与打分：`Match::get_match_score` 用 `255 - total_cost` 作为 typo 分项——cost 越大，typo 分越低。这就是“先试便宜的”在排序上的体现：即使两个组合命中同一批文档，低 cost 组合也会得到更高的文本分。

### 第十一步：穷举顺序如何决定首屏

把 n 递增的顺序展开看：三词查询各有两个候选（cost 0 与 1），N=8。n=0 是 [0,0,0] 全精确，n=1 是 [0,0,1] 最后一个词一错，n=2 是 [0,1,0]，n=3 是 [0,1,1]，……最后才是 [1,1,1] 全错。由于 `combination_limit` 默认只有 10，这 8 种都会试完；但四词各三个候选时 N=81，默认只试前 10 种——全是前几个词精确、最后一两个词纠错的组合。这意味着“哪个词先被放宽”由 `token_t.position` 顺序决定，也意味着穷举顺序直接决定了首屏能看到哪些结果。

<figure class="wiki-viz" data-viz="typesense-suggestion-cost-compare" data-kind="flow-chart" data-title="find_across_fields 的跨字段聚合分支：候选先按字段再合并"></figure>

## 一次操作里数据怎么变

设两词查询 `michal jordan`，`min_len_1typo=4`、`min_len_2typo=7`、两个字段 title/desc、`max_candidates=4`、`combination_limit=10`。跟踪组合枚举的几轮状态。

| 轮次 n | cost 向量 | 各 token 候选（cost→叶子） | 选中组合 | total_cost |
|---|---|---|---|---|
| 0 | [0,0] | michal→[michael], jordan→[jordan] | michael + jordan | 0 |
| 1 | [0,1] | michal→[michael], jordan→[jordan, judan] | michael + jordan | 0（judan 未选中） |
| 2 | [0,2] | jordan 在 cost2 无解 → 删除该 cost，n 重置 | — | — |
| 0（重来） | [0,0]/[0,1] | jordan→[jordan, judan] | michael + jordan | 0 |
| 1 | [0,1] | 同上 | michael + judan | 2 |

几个观察：`n=1` 时虽然 jordan 的候选数组里多了 judan，但下标 0 仍是精确词 jordan，所以先试的还是精确组合；`n=2` 触发 cost2 无解的回退，通过 `goto` 重列组合，避免了无谓尝试。注意回退后 cost 列表变成 [0,1]，长度从 3 缩到 2，重跑时 `n=1` 的 cost 向量才是 [0,1]——上表把“尝试 cost2 失败”单列一行，正是为了让这次列表收缩可见。

### 前缀命中为什么额外记一分

`next_suggestion2` 判定候选文本比 `token_size + cost` 还长时把 `is_prefix_searched` 置位，`actual_cost` 从 `2*0` 抬到 `2*0+1`。以查询 `mich*` 为例，若 `michael`、`micheal`、`michigan` 都在索引里，恰好等长的 `michael` 记 0 分，而长一截的 `michigan` 记 1 分——精确命中优先于长尾前缀，这就是前缀额外记一分的实际效果。`total_cost = 2*cost` 让一错候选拿到 2 分代价，直接压低 typo 分项。若字段 locale 是 zh，所有 cost 被强制为 0，检索只会覆盖精确词——这是非英文 locale 不纠错策略的直接后果。

### 一轮组合里哪些字段会被跳过

`find_across_fields` 在跨字段收集候选时，对每个 token 遍历所有搜索字段，但有两道关卡会跳过字段：字段的 `field_num_typos` 小于该 token 的 `num_typos` 时跳过（候选词来自别的字段，不能绕过本字段的错字上限）；token 是前缀搜索而字段的 `prefixes[i]` 为 false 时跳过（前缀结果不能用于禁止前缀的字段）。这两条判断在 `find_across_fields` 与 `search_across_fields` 里重复出现，保证“一个 token 的候选来自任意字段”不会破坏每个字段自己的配置。理解这点，才能解释为什么某字段配了 `prefix=false` 后即使别的字段找到了长尾词，本字段也搜不到。

### 组合枚举与超时预算的交互

`fuzzy_search_fields` 的 cost 组合循环、`search_all_candidates` 的候选组合循环、`search_candidates` 的叶子组合循环，三处都有 `RETURN_CIRCUIT_BREAKER`。它们共用同一个 `search_begin` 与 `search_stop_ms`——这意味着超时预算是三层循环共享的，而不是每层各给一份。一个慢查询可能前两层就耗光预算，第三层一轮都跑不到；这也是为什么 `max_candidates` 与 `combination_limit` 要设得保守：它们不只是限制计算量，还在决定超时到来前能覆盖多少组合。

## 关键取舍

### 真实叶子候选 vs 编辑距离工厂

只枚举索引里真实存在的词，代价是错字若无相近词就查不到结果；换来的是候选数受词表规模约束而非受字母表组合爆炸约束，且每个候选自带可用的 posting list。若用编辑距离生成所有变体，绝大多数变体在索引里不存在，纯属浪费。

### 混合基数枚举 vs 优先队列

用整数 n 加 `ldiv` 分解组合，不需要维护一个按 cost 排序的优先队列。前提是候选数组按 cost 有序——这个前提由 `fuzzy_search_fields` 的 cost 分组枚举保证。代价是“cost 相同但文本不同”的候选之间没有语义优先级，全靠 ART 的 `token_order`（FREQUENCY 或 MAX_SCORE）排列。

### 有界 typo vs 无限纠错

`get_bounded_typo_cost` 把纠错深度限制在 0/1/2，并用词长门槛挡住短词。这牺牲了长错字的召回，换来控制候选数与组合数——两错候选的数量是一错的平方级，放开就会拖垮延迟。

### 前缀裁剪 vs 全量组合

`find_across_fields` 的前缀裁剪多花一次跨字段求交，但把长尾前缀词砍到与真实文档相关。`max_candidates` 默认只有 4，是“默认快、显式 exhaustive 才全”的取舍；用户要全量召回必须自己打开 `exhaustive_search`。

## 边界与常见误解

**误解一：以为 `next_suggestion` 生成的是错别字。** 它只是把整数 n 分解成“各 token 选第几个已有候选”的下标组合，候选词早在 `fuzzy_search_fields` 里由 `art_fuzzy_search` 从索引取回。它不做任何编辑距离计算。

**误解二：以为 cost 就是编辑距离。** `total_cost = 2*cost + is_prefix_searched`，前缀命中额外记一分；打分时用的是 `255 - total_cost`，所以 cost 只是一个相对权重，不是最终扣分数。

**误解三：以为所有词都允许两个错字。** `get_bounded_typo_cost` 按词长与 `min_len_1typo`/`min_len_2typo` 压低上限，短词只允许 cost 0；非英文 locale 在字段层被强制 cost 0。

**误解四：以为 `token_candidates` 和 `tok_candidates` 是同一个东西。** 前者存 `art_leaf*` 且已标记 deprecated，后者存字符串候选，两条路径分别用 `next_suggestion` 与 `next_suggestion2`。看错结构会误判 qhash 的哈希方式。

**误解五：以为前缀候选越多越好。** 超过 `max_candidates` 会触发 `find_across_fields` 裁剪，只留与可行 ID 有交集的候选；前缀搜索的 `token_len` 不带结尾 `\0`，与精确搜索的 key 长度差一，这是 ART 前缀匹配的约定。

**误解六：以为 `token_bits` 数的是候选数组长度。** 它按 `token.position` 置位，数是“多少个查询词被命中”，与候选数量无关；同义词场景下还会被强制重置为原查询词数的前 N 位。把它当候选计数会让邻近度打分里的 `unique_words` 完全错掉。

**误解七：以为前缀候选的字段开关可以忽略。** `find_across_fields` 与 `search_across_fields` 都会检查 `field_num_typos` 与 `prefixes[i]`——候选词可能来自别的字段，但不能带着别的字段的宽容度进入本字段。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/index.cpp` | `fuzzy_search_fields` | cost 组合枚举、ART 候选叶子收集、空候选回退 |
| `src/index.cpp` | `get_bounded_typo_cost` | 按词长限制 typo 上限 |
| `src/index.cpp` | `token_cost_cache` | (token, cost) 到叶子的缓存 |
| `src/index.cpp` | `search_all_candidates` | 前缀候选裁剪与字符串候选组合 |
| `src/index.cpp` | `search_candidates` | 叶子候选组合、qhash 去重、求交打分调度 |
| `src/index.cpp` | `next_suggestion2` | 字符串候选的 ldiv 分解与前缀 cost |
| `src/index.cpp` | `next_suggestion` | 叶子候选的 ldiv 分解、token_bits 与 qhash |
| `src/index.cpp` | `find_across_fields` | 跨字段可行 ID 求交，用于前缀裁剪 |
| `src/art.cpp` | `art_fuzzy_search`、`art_topk_iter`、`compare_art_leaf_score` | 有界编辑距离遍历与候选排序 |
| `include/index.h` | `tok_candidates`、`token_candidates`、`COMBINATION_MIN_LIMIT`、`MAX_CANDIDATES_DEFAULT` | 候选结构与组合上限常量 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：本文全部符号与组合枚举逻辑的出处。
- [混合基数记数法](https://en.wikipedia.org/wiki/Factoradic)：`ldiv` 逐维分解组合的数学背景。
- [Levenshtein 距离](https://en.wikipedia.org/wiki/Levenshtein_distance)：`art_fuzzy_search` 有界编辑距离遍历的度量基础。
- [Typesense 官方文档：typo tolerance](https://typesense.org/docs/guide/typo-tolerance.html)：`min_len_1typo`、`min_len_2typo` 的用户侧语义。

## 与主核 / AI 的关系

主核（`engine/db/`）的查询多以“构造一条执行计划”为核心；Typesense 把纠错表达成“候选数组 × 混合基数枚举”，把排序偏好编码进枚举顺序。五条工程启示：

1. **用整数编码搜索顺序。** 一个递增的 n 加 `ldiv` 分解，就替代了优先队列与复杂的排序逻辑——前提是把“便宜的”放在低下标。
2. **只枚举真实存在的候选。** 从索引取叶子而不是生成所有编辑变体，把候选数从组合爆炸拉回词表规模。
3. **不可行维度要动态删除。** `token_to_costs` 中删掉无解的 cost 并重列组合，比让循环空转更省。
4. **穷举顺序就是产品语义。** 哪个词先被放宽、cost 怎么加权，直接决定首屏结果——设计检索管线时要显式设计顺序，而不是任由枚举顺序决定体验。
5. **上限要分层。** 词长门槛、cost 上限、候选裁剪、组合闸门各管一层，比单一阈值更能兼顾延迟与召回。
