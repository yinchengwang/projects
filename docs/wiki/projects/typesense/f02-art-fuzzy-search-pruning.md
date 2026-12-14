---
project: typesense
feature: art-fuzzy-search-pruning
title: art_fuzzy_search 的编辑距离剪枝：错字查询为何不是全表扫描
page_type: feature
schema_version: 2
refs:
  - path: src/art.cpp
    symbols: [art_fuzzy_search, art_fuzzy_recurse, fuzzy_search_state, levenshtein_dist, art_fuzzy_children, art_topk_iter, compare_art_leaf_score, compare_art_node_score]
  - path: include/art.h
    symbols: [art_tree, art_leaf, art_node, token_leaf, max_score, MAX_PREFIX_LEN]
  - path: src/index.cpp
    symbols: [fuzzy_search_fields, get_bounded_typo_cost, art_fuzzy_search, token_cost_cache]
  - path: include/index.h
    symbols: [token_t, tok_candidates, COMBINATION_MIN_LIMIT, COMBINATION_MAX_LIMIT]
---

# art_fuzzy_search 的编辑距离剪枝：错字查询为何不是全表扫描

## 先讲个场景

用户在搜索框里敲了 `platinum`，但拼成了 `pltinum`——少了一个 `a`。Typesense 依然能把包含 `platinum` 的文档找回来。这件事看起来平常，背后的代价却可能天差地别：如果引擎把 ART 树里的每个词都和 `pltinum` 算一遍编辑距离，一个百万词的索引就是一百万次 DP，查询延迟直接爆掉。Typesense 的做法是**把 Levenshtein 距离的计算嵌进树的递归里，一边沿子节点下降，一边只保留还可能在允许成本内的路径**。

这里有三个不易察觉的设计点。第一，成本计算用的是「三行滚动数组」而不是完整的 DP 矩阵：每下降一个字符，就把旧的两行旋转成新的两行，始终只占 `term_len + 1` 的三个数组。第二，剪枝判定集中在 `fuzzy_search_state` 这个函数里，它返回 −1（整枝放弃）、0（继续递归）、1（命中并加入结果）三种动作，而 `bounded_cost = max_cost + 1` 这条边界让递归比最终阈值多走一步——因为下一步可能恰好把成本降到阈值内。第三，prefix 与非 prefix 的终止条件不同：prefix 模式在 `key_len >= term_len` 时只算到词尾的成本就算命中，非 prefix 必须让词的结尾 `\0` 也对上。

这一页把这些机制逐层拆开：从顶层的 `art_fuzzy_search` 入口，到 `art_fuzzy_recurse` 的三行 DP，再到 `fuzzy_search_state` 的三种动作与 `art_topk_iter` 的聚合分数剪枝，最后看 `fuzzy_search_fields` 如何为多个查询词枚举成本组合。

## 一句话职责

`art_fuzzy_search` 在 ART 树上做带编辑距离约束的词项搜索：它把查询词初始化成两行 DP 的代价数组，递归时对每个子节点调用 `levenshtein_dist` 增量更新三行滚动数组，用 `fuzzy_search_state` 依据 `min_cost` / `max_cost` 与 prefix 语义决定「整枝返回 / 继续下降 / 命中收集」，最后经 `art_topk_iter` 按 `max_score` 优先队列取 Top-K 并按分数或频次排序。

## 机制是什么

### 它解决什么

**把错字代价嵌进树的遍历，而不是遍历完整词表。** ART（自适应基数树）按字节分岔存储词项，公共前缀在路径压缩的 partial 里共享。`art_fuzzy_search` 让递归沿树下降时同步维护一行编辑距离代价，代价超限的分支当场停止——所以查询 `pltinum` 的耗时取决于允许几个错字与树的形态，而不是索引里有多少个词。

**把「多错字」变成受控的组合枚举。** 上层 `fuzzy_search_fields` 不一次搜「最多两个错」，而是为每个查询词枚举「恰好 0 个、恰好 1 个、恰好 2 个错」的成本组合，用 `COMBINATION_MIN_LIMIT` / `COMBINATION_MAX_LIMIT` 封顶，并用 `token_cost_cache` 让同一词同一成本只搜一次。这既避免同一叶子在多轮重复出现，又把总工作量钉在上限内。

**把候选收窄交给聚合分数。** 每个 `art_node` 与 `art_leaf` 都带一个 `max_score`，在插入子节点时用 `MAX(...)` 一路聚合上来。`art_topk_iter` 用优先队列让高分子树先展开，且只收到 `max_results * 4` 个叶子就停——这是「搜得全」与「搜得快」之间的一道可工程化旋钮。

### 它不解决什么

- **不保证 Top-K 精确。** `art_topk_iter` 是带上限的最佳优先展开，`max_score` 是子树上界而非叶子的精确分数，低分子树里的高分文档可能被截断。
- **不按编辑距离排序。** 最终顺序由 `compare_art_leaf_score`（`max_score`）或 `compare_art_leaf_frequency`（倒排 ID 数）决定，编辑距离只用于剪枝与精确叶子置顶。
- **不对所有语言放开纠错。** 非英文且非西里尔语的 locale 会把 `field_num_typos` 归零，禁用模糊树遍历。
- **不留干净的日志。** `art_fuzzy_children`、`art_topk_iter` 等处残留 `printf` 调试语句，生产查询路径上会直接写标准输出。

### 上下游是谁

- **上游**：`Index::fuzzy_search_fields`（`src/index.cpp`）计算每个词的 `bounded_cost`、枚举成本组合、按字段调 `art_fuzzy_search`；`get_bounded_typo_cost` 按词长决定放开几个错字。
- **下游**：`art_topk_iter` 把候选节点展开成 `art_leaf` 列表，入口按分数排序、去重、截断；返回的 `art_leaf` 带着 `values`（posting 指针）进入打分阶段。
- **邻居**：`token_leaf`（`include/art.h`）把叶子、前缀长度、错字数与 is_prefix 标志打包成候选 token 元数据，交给 `qtoken_set` 参与后续打分。

## 数据结构长什么样

### 三行滚动数组：为什么不是完整矩阵

`levenshtein_dist(depth, p, c, term, term_len, irow, jrow, krow)` 计算新的一行。`krow[0] = jrow[0] + 1`（多读一个 key 字符的删除代价），然后对每个 `column in 1..=term_len`：

- `cost = (c == term[column-1]) ? 0 : 1`——当前 key 字符与查询字符相同则替换代价为 0，否则为 1；
- `delete_cost = jrow[column] + 1`（删除 key 字符）；
- `insert_cost = krow[column-1] + 1`（插入 key 字符）；
- `substitution_cost = jrow[column-1] + cost`；
- `krow[column] = min(delete, insert, substitution)`。

这里还多了一条 Damerau 转置规则：`if depth > 1 && column > 1 && c == term[column-2] && p == term[column-1]`，则 `krow[column] = min(krow[column], irow[column-2] + 1)`——即相邻两字符互换算一次编辑（换位的两个字符是 `p` 与 `c`，对应查询里相邻的两位）。`p` 是上一个 key 字符，在递归里随 `rotate(i, j, k)` 与 `p = c` 更新。三行数组 `row0/row1/row2` 通过 `int* rows[3]` 与 `i/j/k` 三个下标轮换，每次算完 `levenshtein_dist` 就 `rotate(i, j, k)`，永远只保留最近三行——空间是 `3 × (term_len + 1)`，与树深无关。

<figure class="wiki-viz" data-viz="typesense-fuzzy-dp-matrix" data-kind="matrix-grid" data-title="两行 DP 矩阵随查询字符推进：min_cost 与 max_cost 把大多数格子判为越界"></figure>

### 节点与叶子的分数字段

`include/art.h` 里每个 `art_node` 的公共头部都有 `unsigned char partial[MAX_PREFIX_LEN]`（最长 8 字节的路径压缩前缀）与 `int64_t max_score`。`MAX_PREFIX_LEN = 8` 决定一个节点最多缓存 8 个公共字节，超过就不再压进 partial；`max_score` 在 `alloc_node` 时置 0，之后每次 `add_child*` 都用 `MAX(n->max_score, child_leaf->max_score)` 向上刷新，因此它永远是「这棵子树里最好的叶子分数」的上界。

`art_leaf` 同样带 `max_score`，并挂一个 `art_values *values`——即该词项的 posting 列表指针。`compare_art_leaf_score` 直接比较 `a->max_score > b->max_score`，`compare_art_leaf_frequency` 改比 `posting_t::num_ids(a->values)`。这意味着「按分数排序」与「按频次排序」只换一个比较器，底层数据结构不动。`token_leaf` 则把 `art_leaf* leaf`、`root_len`、`num_typos`、`is_prefix` 打包，让上层知道这个候选来自哪条路径、带几个错字。

### 成本组合的枚举结构

`fuzzy_search_fields` 用 `std::vector<std::vector<int>> token_to_costs` 存每个查询词可用的成本列表，`std::accumulate` 把各列表长度相乘得到笛卡尔积总量 `N`。`ldiv` 把循环变量 n 逐位拆成 `costs[i] = token_to_costs[i][q.rem]`——这是一个「用整数当组合编号」的技巧，不需要递归枚举。`tok_candidates` 收集单轮里每个词的候选叶子，`token_cost_cache` 用 `token + std::to_string(cost)` 作键缓存跨轮结果，`unique_tokens` 用集合去重。这些结构一起把「多错字 × 多词 × 多字段」的搜索空间压进 `combination_limit` 之内。

### `cost_row` 的长度与边界含义

`levenshtein_dist` 与 `fuzzy_search_state` 反复操作的 `cost_row` 长度恒为 `term_len + 1`，下标 0..term_len 对应「把查询词前 j 个字符转成当前 key 前缀的代价」。下标 0 恒为「删除全部已读 key 字符」，在每轮计算里 `krow[0] = jrow[0] + 1` 递推。下标 term_len 是「整词代价」——`last_key_char` 分支与 prefix 分支都直接读 `cost_row[term_len]` 作最终判定。

这个固定长度解释了 `fuzzy_search_state` 普通分支里的 `min(key_len, term_len)`：key 可以比查询长（尾部错字场景），但数组没有更长的位置，只能钳在 term_len 上。而 `iter_len = min(l->key_len, term_len + max_cost)` 又允许叶子段多看 max_cost 个字符——这两处「钳制」与「放宽」配合，才让「pltinum 搜 platinum」这类尾部缺字能被捕捉到。

### `filter_ids` 与 `exclude_leaves` 的容器类型

`art_fuzzy_search` 的 `filter_ids` 是 `const uint32_t* filter_ids` 加 `size_t filter_ids_length` 的裸指针+长度对，`exclude_leaves` 是 `const std::set<std::string>&`。前者用于 `posting_t::contains_atleast_one` 快速判断某词的倒排里是否至少有一个 ID 属于过滤集；后者按 token 字符串排除已经被处理过的词（例如同义词去重）。两个容器都不进结果结构，只在 `art_topk_iter` 收集叶子时读——这与 ART 树本身完全解耦，同一棵树可以被不同过滤集并发查。

## 怎么实现的

### 入口：两行初始化，根叶子分两路

`art_fuzzy_search(t, term, term_len, min_cost, max_cost, max_words, token_order, prefix, filter_ids, filter_ids_length, results, exclude_leaves)` 的第一件事是建两个长度 `term_len + 1` 的数组 `irow`、`jrow`，把它们都初始化成 `for i in 0..=term_len: irow[i] = jrow[i] = i`。这是标准 Levenshtein DP 的第一行——把空 key 变成查询词的前 i 个字符需要 i 次插入。

接着分两路：若根本身就是叶子（`IS_LEAF(t->root)`），直接从 `l->key[0]` 开始递归；否则传 `depth = -1` 作为「这是内部根节点」的标记。根为空则直接返回 0。递归结束后，入口还单独做一次精确查找 `art_search(t, term, key_len)`，其中 `key_len = prefix ? term_len + 1 : term_len`——prefix 模式多查一个 `\0` 结尾，非 prefix 用原长度。这个精确叶子在 `min_cost == 0` 时被插到结果最前面，即使它之前已被 `art_topk_iter` 收进结果也会通过 `exclude_leaves` 机制去重。

### `fuzzy_search_state`：三种动作的剪枝判定

这是整条链的核心，返回值语义写在函数上方的注释里：`-1: return without adding, 0: continue iteration, 1: return after adding`。

**last_key_char 分支（遇到 key 的结尾 `\0`）**：`key_len = key_index + 1`。若 `key_len > 5 && term_len > key_len && (term_len - key_len) <= max_cost`，取 `cost = min(cost_row[key_len], cost_row[term_len])`——这是为「key 比查询短、尾部少几个字符」的边界情况开的口子，但限制在较长 key 上以免过早命中；否则 `cost = cost_row[term_len]`。随后 `cost >= min_cost && cost <= max_cost` 返回 1（命中），否则返回 −1（放弃）。

**prefix 分支**：若 `key_len >= term_len && prefix`，取 `cost = cost_row[term_len]`，在 `[min_cost, max_cost]` 内返回 1。这正是「输一半就出结果」：只要前缀部分匹配成本够低，就不再要求后续字符对齐。

**普通分支**：`cost = cost_row[min(key_len, term_len)]`（key_len 不会超过 term_len，因为数组只有 `term_len + 1` 长）。关键在最后一行：`bounded_cost = (max_cost == 0) ? max_cost : (max_cost + 1)`，若 `cost > bounded_cost` 返回 −1，否则返回 0。这个 `+1` 是剪枝能做到「不漏解」的关键——它允许递归走到成本比阈值大一的地方，因为后续字符匹配时成本可能不再增长，最终仍落在阈值内。

### 递归：`art_fuzzy_recurse` 的四段

递归函数有四个工作段：

1. **初始化三行**：`row0/row1/row2` 各 `columns = term_len + 1` 个 int，`copyIntArray2(irow, rows[i], columns)` 与 `copyIntArray2(jrow, rows[j], columns)` 把入口传来的前两行复制进来。
2. **处理当前 key 字符**：`depth == -1`（根节点）时直接把 depth 改成 0 不计算；否则 `last_key_char = (c == '\0')`，若 `!prefix || !last_key_char` 就 `levenshtein_dist(...)` 并 `rotate(i, j, k); p = c`。prefix 模式遇到 `\0` 时跳过 DP 计算——因为前缀搜索不关心结尾。然后 `fuzzy_search_state(...)` 决定动作：1 就把节点压进 `results` 并 return，−1 就 return，0 就把 `depth++` 继续。
3. **叶子段**：`IS_LEAF(n)` 时取 `art_leaf *l`，`iter_len = min(l->key_len, term_len + max_cost)`——允许看多 `max_cost` 个字符以捕捉尾部错字，例如 `pltinum` 搜 `platinum`（`@ max_cost = 1`）。若 `depth >= iter_len`，再调一次 `fuzzy_search_state(..., last_key_char = true, ...)` 判定是否收集，然后 return。否则 `while (depth < iter_len)` 逐字符推进 DP 与状态判定，还会 `l->key[depth]` 取叶子剩余字节——这说明路径压缩的 partial 前缀在叶子段被逐字节展开计算。
4. **内部节点段**：`prefix_mismatch` 算当前节点 partial 与查询的失配位置，若失配提前 `break`，否则继续；最后 `art_fuzzy_children(c, n, depth, ...)` 遍历所有孩子。

### 子节点遍历：四档节点的分支代价

`art_fuzzy_children` 按 `n->type` 分四种：NODE4/NODE16 用 `for i = num_children-1 .. 0` 按 `keys[i]` 取字符；NODE48 遍历 0..255 的字节空间，`ix = keys[i]`，`ix == 0` 跳过，孩子是 `children[ix-1]`；NODE256 同样遍历 0..255，跳过空指针。每个孩子都递归调 `art_fuzzy_recurse`。注意这里没有按 `max_score` 排序——遍历顺序是节点内部顺序，剪枝完全靠 `fuzzy_search_state` 在递归里提前返回。

这里有一处值得记录的源码事实：**`art_fuzzy_children` 与各分支里残留了 `printf` 调试语句**（`printf("\nNODE4\n")`、`printf("leaf char: %c\n", ...)`、`printf("INSIDE art_topk_iter...")` 等）。这些不在注释里，是真实会执行的标准输出。它们不影响正确性，但在生产查询路径上会产生非预期输出——这是阅读这段实现时绕不开的观察。

### `art_topk_iter`：用 max_score 把结果收窄

递归收集的是候选 `art_node*`（不是直接收集叶子），入口再对每个节点调 `art_topk_iter(node, token_order, max_words, filter_ids, filter_ids_length, exclude_leaves, exact_leaf, results)`。它内部是一个 `std::priority_queue<const art_node*>`，比较器是 `compare_art_node_score_pq` 或 `compare_art_node_frequency_pq`（后者是前者的取反），把 `root` 压进队列，然后 `while (!q.empty() && results.size() < max_results * 4)` 循环：

- 出队一个节点；若为叶子：无 filter 时直接把 token 字符串检查 `exclude_leaves` 与 `exact_leaf` 后 `push_back`；有 filter 时用 `posting_t::contains_atleast_one` 判断倒排里是否至少有一个 ID 命中 filter，命中才收。
- 若为内部节点：按 NODE4/16/48/256 把孩子全部压进队列。

优先队列的排序依据是 `compare_art_node_score` / `compare_art_node_frequency`：对叶子取 `max_score` 或 `posting_t::num_ids(values)`，对内部节点取节点自己的 `max_score`（在 `add_child` 时用 `MAX(n->max_score, child_leaf->max_score)` 一路聚合上来）。所以 **max_score 高的子树先被展开**，配合 `results.size() < max_results * 4` 的上限，队列不会把整棵候选子树走完——这就是聚合分数减少递归次数的机制。注意它取的是 `max_results * 4` 而不是 `max_results`：多收四倍候选，再在入口按 `compare_art_leaf_score` 或 `compare_art_leaf_frequency` 排序、`resize(max_words)` 截断。

<figure class="wiki-viz" data-viz="typesense-fuzzy-recurse-tree" data-kind="flow-chart" data-title="fuzzy_search_state 的插入/删除/替换/匹配四条分支：返回 -1/0/1 三种动作"></figure>

### prefix 与非 prefix 的命中边界

`fuzzy_search_state` 里 prefix 与非 prefix 的分歧在两处：

- 非结尾字符：prefix 模式在 `key_len >= term_len` 时直接用 `cost_row[term_len]` 判命中，非 prefix 用 `cost_row[min(key_len, term_len)]` 只判越界、不命中。
- 结尾 `\0`：prefix 模式在递归里 `!prefix || !last_key_char` 的条件下会跳过对 `\0` 的 DP 计算，非 prefix 必须把 `\0` 也并进 DP，让词的完整长度参与成本。

结果差异是：查 `plati`（输入一半）时，prefix=true 能在 `platinum` 上以「前 5 个字符零成本」命中并返回；prefix=false 时 `cost_row[term_len]` 对应的是完整词 `platinum` 的距离，`plati` 少了三个字符，成本超阈值，不会命中。入口对 prefix 还多查一个 `\0` 结尾的精确叶子（`key_len = term_len + 1`），这是为了让「输入恰好等于词的前缀」时能拿到精确叶子并置顶。

<figure class="wiki-viz" data-viz="typesense-fuzzy-prefix-diff" data-kind="state-diff" data-title="prefix=true 与 prefix=false：同一查询在 platinum 词项上的不同命中结果"></figure>

### 上层 `fuzzy_search_fields`：成本组合的笛卡尔积

单个词的模糊搜索之上还有多词查询的编排。`Index::fuzzy_search_fields` 先为每个查询词算 `bounded_cost = get_bounded_typo_cost(2, token.length(), min_len_1typo, min_len_2typo)`：`token_len < min_len_1typo` 返回 0（短词禁纠错）；`token_len < min_len_2typo` 返回 `min(max_cost, 1)`（两错要够长）；否则 `min(max_cost, 2)`。然后为每个词构造 `all_costs = [0..=bounded_cost]`，`token_to_costs` 的笛卡尔积大小 `N` 用 `std::accumulate` 算出。

主循环 `while (n < N && n < combination_limit)` 用 `ldiv` 把整数 n 拆成各词的成本组合（例如三词查询 `[0,0,0] → [0,0,1] → …`），`combination_limit = exhaustive_search ? COMBINATION_MAX_LIMIT : COMBINATION_MIN_LIMIT` 限制枚举量。每组成本对每个字段调一次 `art_fuzzy_search`，`min_cost` 与 `max_cost` 都传 `costs[token_index]`——注意这是**精确成本**而非上限范围：每轮只找恰好 c 个错的词，避免同一批叶子在多轮重复出现。结果用 `token + cost` 作键存进 `token_cost_cache`，下一轮直接复用。非英文 locale（`locale != "" && locale != "en" && !is_cyrillic`）会把 `field_num_typos` 归零，禁用这些字段的模糊树遍历。

### 精确叶子为什么单独查一次

递归收集候选节点时，`fuzzy_search_state` 在 `cost >= min_cost && cost <= max_cost` 时才返回 1。对 `min_cost = 0` 的组合，精确匹配的词当然会以成本 0 命中——但入口仍然在递归之后单独调一次 `art_search(t, term, key_len)`，并在排序后 `results.insert(results.begin(), exact_leaf)`。这不是冗余：递归阶段收集的是候选 `art_node*`，经 `art_topk_iter` 展开时，精确叶子可能因为 `results.size()` 已达 `max_results * 4` 而被截断，也可能被 `filter_ids` 过滤掉。单独查一次并强制置顶，保证「用户输入完全正确的词」一定排在第一位——这是搜索体验的硬要求，不能交给 Top-K 的近似机制。

`exclude_leaves` 集合与 `l == exact_leaf` 判断配合这件事：`art_topk_iter` 遇到精确叶子时直接 `continue`，不重复收；入口插入时才把它放到最前。prefix 模式下 `key_len = term_len + 1` 让 `art_search` 带上 `\0`，因此「输入恰好等于某个词的前缀」时也能拿到对应的精确叶子。

### `token_cost_cache` 与跨轮复用

`fuzzy_search_fields` 的 `token_cost_cache` 用 `std::string token + std::to_string(costs[token_index])` 作复合键。为什么要缓存？因为成本组合是笛卡尔积：三词查询在 `[0,0,0]` 与 `[0,1,0]` 两轮里，第 0 个词与第 2 个词的成本都没变，若每轮都重新跑 `art_fuzzy_search`，同一棵子树会被搜索多次。缓存让每个「词 × 成本」组合只真正执行一次 ART 遍历，后续轮次直接 `leaves = token_cost_cache[token_cost_hash]` 取回。

代价是内存：`art_leaf*` 列表按词和成本各存一份。考虑到 `combination_limit` 与 `max_words`（这里是 100000）的乘积可能很大，这份缓存是实打实的空间开销——用空间换掉了重复的子树遍历。

### `RETURN_CIRCUIT_BREAKER` 与查询超时

成本组合循环第一行是 `RETURN_CIRCUIT_BREAKER` 宏。它是一个熔断器：当请求已经超过截止时间时直接跳出循环，避免长时间查询占住线程。放在组合循环而不是 `art_fuzzy_search` 内部，意味着熔断粒度是「一个成本组合」——一轮 ART 模糊搜索跑完才检查下一次。对单个特别长的词，一轮搜索本身可能已经超时，但宏不会再深入。

### `posting_t::contains_atleast_one` 的过滤时机

`art_topk_iter` 收叶子时若有 `filter_ids`，它不是先收全部再过滤，而是在叶子出队时用 `posting_t::contains_atleast_one(l->values, filter_ids, filter_ids_length)` 判断倒排里是否至少有一个 ID 命中过滤集。这个时机很关键：过滤发生在候选收窄阶段，因此 `results.size() < max_results * 4` 的上限是「过滤后的叶子数」而不是「过滤前的」——带 filter 的查询能拿到足够多的有效候选，不会因为大量无效叶子提前占满名额而被截断。

### 子节点遍历顺序与剪枝的独立性

`art_fuzzy_children` 的四档分支按节点内部顺序遍历孩子（NODE48/NODE256 是 0..255 的字节序），没有按 `max_score` 排序。这意味着递归阶段的剪枝只看 `fuzzy_search_state` 的成本判定，与分数无关；分数只在后续的 `art_topk_iter` 里起作用。两条剪枝路径彼此独立：前者砍「编辑距离不可能达标」的枝，后者限制「收多少候选」。把它们分开的好处是编辑距离的正确性不受分数近似影响——即使 `max_score` 排序不精确，也不会漏掉任何成本达标的词项，只会影响候选收窄的先后。

### 一次递归里三行数组的完整轮换序列

把 `irow/jrow/krow` 看成「从查询前缀到当前 key 前缀的代价行」，`levenshtein_dist` 每算一行就 `rotate(i, j, k)`，让 `rows[j]` 始终指向最新行。以 key 字符序列 `p-l-a-t-i-n-u-m`、查询 `pltinum` 为例：初始 `rows[0] = rows[1] = [0,1,...,7]`；读 `p` 后算出的新行写进 `rows[2]`，`rotate` 后 `j=2`；读 `l` 后新行写进原来的 `rows[0]`（此时 `k` 指向它），再 rotate，如此循环。三块数组像传送带一样轮转，`irow`（两行前）、`jrow`（上一行）、`krow`（待算行）的语义随下标保持。Damerau 换位规则要读 `irow[column-2]`，正是因为它保存的是「两个字符之前」的那一行——换位涉及相邻两位，必须回看两行。这也是为什么不能用两行滚动（只能回看一行）：相邻换位需要 `d[i-1][j-1]` 这一格，两行数组里它已经被覆盖掉了。`p` 参数保存上一个 key 字符，配合当前 `c` 判断「是否发生了相邻字符对调」——这三行与一个 `p` 变量，就是整个增量 DP 的全部状态。

### `USE_FREQUENCY_SCORE` 对聚合分数的切换

`art_inserts` 的 `docs_max_score` 参数既可以是某篇文档的真实分数，也可以是特殊值 `USE_FREQUENCY_SCORE`。后者表示「不按文档分数聚合，改按倒排 ID 数（频次）排序」：`recursive_insert` 里若 `docs_max_score != USE_FREQUENCY_SCORE` 才 `n->max_score = MAX(n->max_score, docs_max_score)`，否则走频次分支（`leaf->max_score = posting_t::num_ids(...)`）。`art_topk_iter` 据此选 `compare_art_node_score_pq` 或 `compare_art_node_frequency_pq`，入口再按 `token_order == FREQUENCY` 决定最终用 `compare_art_leaf_frequency` 还是 `compare_art_leaf_score`。这条开关从建索引一直贯穿到模糊搜索收尾：同一个 ART，既能服务「按相关性排序」的搜索，也能服务「按词频排序」的建议——`max_score` 字段在两种模式下承载不同含义，这是读懂 `compare_art_node_score` 里那段「叶子取自己的 max_score、内部节点取节点的 max_score」代码的前提。

## 一次操作里数据怎么变

拿查询词 `pltinum`（7 个字符，`term_len = 7`）、`max_cost = 1`、`prefix = false`、索引里有词 `platinum`（8 个字符）走一遍。

1. **入口**：`irow = jrow = [0,1,2,3,4,5,6,7]`。根是内部节点，传 `depth = -1`。
2. **根层**：`depth` 改为 0，不计算 DP，直接按根节点 partial 与查询前缀推进到孩子 `p`（假设 `platinum` 与 `pltinum` 共享前缀 `pl`）。
3. **走到第三个字符**：key 字符是 `a`，查询对应位是 `t`（因为少了个 `a`）。`levenshtein_dist` 算出新行：`krow[0] = 1`，逐列取 insert/delete/substitution 的最小值。`p` 更新为 `a`。`fuzzy_search_state` 取 `cost_row[min(depth, 7)]`，成本大概在 1 左右，不超过 `bounded_cost = 2`，返回 0，继续。
4. **叶子段**：`iter_len = min(8, 7+1) = 8`。逐字符推进剩余 `tinum`，每步三行旋转。结尾 `\0` 时 `last_key_char = true`，`cost = cost_row[term_len] = cost_row[7]`，若等于 1（在 `[0,1]` 内）返回 1，把该节点压进 `results`。
5. **其他分支**：若某个孩子的 `fuzzy_search_state` 算出 `cost > 2`，返回 −1，整枝不再展开——一个错字查询不会遍历整棵树。
6. **topk 收窄**：对每个候选节点 `art_topk_iter` 用 max_score 优先队列展开，收集最多 `max_words * 4` 个叶子；叶子的 `max_score` 来自它倒排里的最高文档分数。
7. **入口收尾**：`art_search` 找精确叶子（这里没有），按 `compare_art_leaf_score` 排序，`resize(100000)`，返回。上层 `fuzzy_search_fields` 把 `platinum` 记进 `qtoken_set`，带着 `num_typos = 1` 进入打分阶段。

整个过程里，DP 只在「成本仍可能达标」的路径上计算，代价随 `max_cost` 受控——这正是「不是全表扫描」的具体含义。

再把同一组参数切到 prefix=true 看差异。查询词改成 `plati`（5 个字符，`term_len = 5`），`max_cost = 0`（不允许错），prefix=true。入口的 `key_len = term_len + 1 = 6`，先做一次 `art_search(t, "plati", 6)` 找精确前缀叶子。`art_fuzzy_recurse` 沿 `p-l-a-t-i` 走，每步 DP 成本为 0；走到第 5 个字符时 `key_len = 5 >= term_len = 5`，prefix 分支取 `cost_row[5] = 0`，落在 `[0,0]` 内，`fuzzy_search_state` 返回 1——节点被收集，递归 return。此时索引里 `platinum` 的叶子根本没被展开，因为 prefix 模式在 `plati` 结尾就判定命中了。若 prefix=false，`fuzzy_search_state` 在 `key_len < term_len` 之前只返回 0 或 −1，必须把 `platinum` 的 8 个字符与 `\0` 全部走完，`cost_row[5]` 对应的是完整词的距离（少三个字符，成本 3），远超 `max_cost = 0`，不会命中。同一棵树、同一查询前缀，两种模式收的是不同集合——这就是「输一半就出结果」的边界。

最后看一次「整枝被砍」的样例。假设索引里还有词 `xyzzy`，查询 `pltinum`。递归走到子节点 `x` 时，`levenshtein_dist` 算出 `cost_row[1]` 已经是 1（把 `x` 换成 `p`）。继续走到 `xy`，`cost_row[2]` 变成 2（再把 `y` 换成 `l`）。`fuzzy_search_state` 的 `bounded_cost = max_cost + 1 = 2`，`cost = 2` 尚未超限，继续；走到 `xyz`，`cost_row[3] = 3 > 2`，返回 −1，整枝停止。若没有这道剪枝，`xyzzy` 的后续字符、它的倒排、它的 `max_score` 全部会被计算——而它根本不可能成为候选。一个错字查询里，绝大多数分支都是在类似的位置被砍掉的。

## 关键取舍

**三行滚动 vs 完整矩阵。** 完整 `term_len × key_len` 矩阵更好理解，但递归里每个节点都要一份，空间会随树深线性增长。三行滚动把空间压到常数，代价是 `irow/jrow/krow` 的轮换与 `p` 的维护让代码可读性下降。

**`bounded_cost = max_cost + 1` 的宽松边界。** 严格用 `max_cost` 剪枝会漏掉「当前超一点、后续匹配回来」的解。多走一步换来正确性，代价是多展开一些分支——这是典型的用少量额外工作换不漏解。

**精确成本组合 vs 增量累积。** `fuzzy_search_fields` 每轮传 `min_cost = max_cost = c` 只找恰好 c 个错，配合 `token_cost_cache` 避免重复搜索。好处是同一个叶子只在一轮出现，坏处是要枚举笛卡尔积并用 `combination_limit` 封顶——这是另一处「用受控枚举换不重复」。

**max_score 优先队列 vs 全量收集。** `art_topk_iter` 收集 `max_results * 4` 就停，让高分子树先展开。好处是候选集有界，坏处是 `max_score` 是聚合上界而非精确分数，低分子树里可能藏着真正高分文档——这是 Top-K 近似的固有风险。

## 边界与常见误解

**误解一：以为 `art_fuzzy_search` 只收「最终距离 ≤ max_cost」的词。** 它收的是 `fuzzy_search_state` 判定为 1 的节点，包括 prefix 模式「算到词尾就算命中」的分支——那不是完整词的编辑距离。

**误解二：以为 `min_cost` 传 0 表示「不限制下限」。** 它是精确成本组合的一部分：`fuzzy_search_fields` 每轮传 `min_cost = max_cost = c`，只找恰好 c 个错的词。

**误解三：以为 `max_score` 剪枝发生在 `art_fuzzy_children` 里。** 不。子节点遍历没有按分数排序或跳过；分数剪枝在 `art_topk_iter` 的优先队列里，且只限制收集数量上限，不是按阈值砍子树。

**误解四：以为 prefix 模式会把词的 `\0` 也算进编辑距离。** 不会。递归里 `!prefix || !last_key_char` 的条件让 prefix 模式跳过结尾 `\0` 的 DP 计算，只算到词的实际字符。

**误解五：以为短词也能纠两个错。** `get_bounded_typo_cost` 按 `min_len_1typo` / `min_len_2typo` 分档：`token_len < min_len_1typo` 直接返回 0，短词根本不纠错。

**误解六：以为非英文语言也能走模糊树。** `fuzzy_search_fields` 对 `locale != "" && locale != "en" && !is_cyrillic(locale)` 的字段把 `field_num_typos` 归零，禁用模糊遍历。

**误解七：以为结果按精确编辑距离排序。** `art_fuzzy_search` 按 `compare_art_leaf_score`（`max_score`）或 `compare_art_leaf_frequency`（倒排 ID 数）排序，`min_cost == 0` 时把精确叶子插到最前；编辑距离本身不参与最终排序键。

**误解八：以为 `min_cost == 0` 的精确叶子置顶意味着它会重复出现。** 不会。`art_topk_iter` 遇到 `l == exact_leaf` 会 `continue` 跳过，入口在排序后再 `results.insert(results.begin(), exact_leaf)`，`exclude_leaves` 集合也参与去重。

**误解九：以为 `fuzzy_search_state` 的 `+1` 边界会放宽最终命中。** 不会。它只放宽「继续递归」的判定；真正收进结果仍需 `cost >= min_cost && cost <= max_cost`，`+1` 只影响 0（继续）与 −1（放弃）的分界。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/art.cpp` | `art_fuzzy_search` | 入口：初始化两行 DP、精确查找、topk 收集与排序 |
| `src/art.cpp` | `art_fuzzy_recurse` | 递归：三行滚动数组、四段处理、depth=-1 根标记 |
| `src/art.cpp` | `levenshtein_dist` | 增量 DP：插入/删除/替换 + Damerau 相邻换位 |
| `src/art.cpp` | `fuzzy_search_state` | 剪枝判定：−1/0/1 三态与 bounded_cost |
| `src/art.cpp` | `art_fuzzy_children` | 四档节点的孩子遍历（含残留 printf） |
| `src/art.cpp` | `art_topk_iter` / `compare_art_node_score` | 按 max_score 的优先队列收窄候选 |
| `include/art.h` | `art_leaf` / `max_score` / `token_leaf` | 叶子的分数与 posting 指针、候选 token 元数据 |
| `src/index.cpp` | `fuzzy_search_fields` / `get_bounded_typo_cost` | 多词成本组合枚举与按词长放开错字数 |
| `include/index.h` | `tok_candidates` / `COMBINATION_MIN_LIMIT` | 每轮候选与枚举上限 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`src/art.cpp`、`src/index.cpp` 与 `include/art.h`，本页所有符号出处。
- [Typesense DESIGN.md](https://github.com/typesense/typesense/blob/master/DESIGN.md)：开箱即用模糊搜索的设计动机。
- [Damerau–Levenshtein distance（Wikipedia）](https://en.wikipedia.org/wiki/Damerau%E2%80%93Levenshtein_distance#Optimal_string_alignment_distance)：`levenshtein_dist` 注释里引用的相邻换位规则。
- [Adaptive Radix Tree 论文](https://db.in.tum.de/~leis/papers/ART.pdf)：ART 四档节点与前缀压缩的原始设计。

## 与主核 / AI 的关系

主核 `engine/db/` 的全文检索用闭式 BM25，参数钉死、可验算；Typesense 把模糊搜索做成树上的增量 DP，用剪枝换延迟。五条启示：

1. **把算法嵌进索引结构，而不是在索引外做全表。** `levenshtein_dist` 沿 ART 边增量推进，代价随 `max_cost` 受控。给 agent 设计模糊查询时，优先考虑「算法与数据结构协同」而不是「先取全部再过滤」。
2. **剪枝边界要留一格余量。** `bounded_cost = max_cost + 1` 防止漏掉「先超后回」的解。任何基于上界的剪枝都要问一句：当前超限后还可能降回来吗？
3. **滚动数组是递归 DP 的标配。** 三行空间与树深无关，让模糊搜索可以跑在深树上而不用担心内存。
4. **聚合上界适合做候选收窄，但要标清近似。** `max_score` 优先队列收 `max_results*4` 就停，快但非精确。给 agent 写 Top-K 时要显式标注近似边界，别让调用方误以为是精确 Top-K。
5. **残留调试输出是真实缺陷。** `art_fuzzy_children` 里的 `printf` 会污染生产输出。代码自审时要把「注释掉的逻辑」与「还在执行的调试语句」分开看。
