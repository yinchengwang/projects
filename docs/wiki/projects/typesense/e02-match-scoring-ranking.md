---
project: typesense
feature: match-scoring-ranking
title: 匹配分位打包与排序聚合
page_type: feature
schema_version: 1
refs:
  - path: include/match_score.h
    symbols: [Match, get_match_score, TokenOffset, token_positions_t, WINDOW_SIZE, MAX_DISPLACEMENT]
  - path: include/topster.h
    symbols: [Topster, KV, is_greater, is_smaller, swapMe, group_kv_map]
  - path: src/index.cpp
    symbols: [search_across_fields, score_results2, score_results, compute_sort_scores, populate_sort_mapping, search]
  - path: include/index.h
    symbols: [Index, search_args, search_field_t, override_t, ARRAY_FACET_DIM]
---
## 一句话职责

把「命中几个词、离得多近、改了几个字母、是否整串精确」压成一个可比较的 64 位整数，再与用户指定的排序字段、地理距离、字段权重一起合成最终的文档名次。

## 机制是什么

Typesense **没有 BM25，也没有 tf-idf**。全仓搜索 `BM25`/`bm25`/`tf-idf`/`idf` 零命中，`match_score.h` 里也没有任何词频、逆文档频率、文档长度归一的概念。它的相关性模型是「匹配质量」而不是「统计相关性」，压缩在一个 `uint64_t` 里。

**`Match` 是全部相关性信息的载体。** 它的四个半字段是：`words_present`（窗口内命中了几个查询词）、`distance`（这些词在文档里的最小跨度）、`exact_match`（是否整串精确匹配）、`phrase_match`（是否短语匹配），外加 `offsets`（每个词在最佳窗口里的位置）。`get_match_score(total_cost, unique_words)` 把它们按位拼起来：

```
(unique_words << 32) | (words_present << 24) | ((255 - total_cost) << 16) | ((100 - distance) << 8) | exact_match
```

也就是**五个字节字段从高到低依次决定比较结果**：唯一词数 → 窗口内命中数 → 纠错代价（取反，代价越低分越高）→ 邻近度（取反）→ 精确匹配。因为是一个整数，排序就是整数比较，没有浮点误差。

**`Match` 的构造函数是全库最精巧的一段。** 头注释把算法写成四步：「为每个词取第一个位置建窗口、降序排序、只保留距离窗口下界 `WINDOW_SIZE` 以内的词、算出距离后弹出最小者并压入该词的下一个位置，直到队列只剩一个」。`WINDOW_SIZE = 10` 定义了「多近算近」；`MAX_DISPLACEMENT = UINT16_MAX` 是「无位置」的哨兵。循环里有三处优化：2 元素与 3 元素时用 `sort2` / `sort3` 的展开式排序而不是 `std::sort`；当 `best_num_match == tokens_size && best_displacement == window.size()-1` 时提前 `break`（已是最优）；只有 `populate_window` 为真才真的保存 `best_window`（聚合阶段不需要窗口内容时可以省掉拷贝）。

**`phrase_match` 与 `exact_match` 是两个不同的判据。** `phrase_match` 在窗口内判断「token_id 是否单调递增」—— 有逆序就不是短语。`exact_match` 只在 `check_exact_match` 为真时计算，逻辑很细：先用 `distance > token_offsets.size()-1` 提前排除；再累加 `total_offsets`，若总位置数超过查询长度且 `distance == 查询长度-1` 就不可能精确；最后要求最后一个词的 `last_token` 标记存在、且 `last_token_index == 查询长度-1`（最后一个查询词确实是文档的最后一个词）。

**`Topster` 是带哈希索引的 K 元素最小堆。** 它用 `KV* data`（预分配）与 `KV** kvs`（指针数组）两层：`data` 提供稳定的内存，`kvs` 允许 O(1) 交换。`kv_map`（`kv->key → KV*`）让「同一个文档再次出现」可以 O(1) 找到原槽并原地升级，不必先插再删。`add()` 的分支逻辑是：非 distinct 且堆已满且新值小于堆顶 → 直接丢弃；键已存在 → 比较后决定是否替换并 sift down；否则插到末尾 sift up 或替换堆顶 sift down。`distinct` 非零时它退化成一个「按 distinct_key 分组的 Topster 字典」（`group_kv_map`），注释写明「分组不能流式处理，只能把每组关联的 KV 聚起来」。

**`KV` 装三种分。** `scores[3]` 是「匹配分 + 两个自定义属性」，`match_score_index` 指出哪个下标记的是匹配分（因为用户可能把 `_text_match` 排在第 2 或第 3 位），`key`/`distinct_key` 是文档号与分组键，`token_bits`/`query_index`/`array_index`/`field_id` 是高亮与去重用的上下文。比较函数 `is_greater`/`is_smaller` 用 `std::tie(scores[0], scores[1], scores[2], key)` 逐级比较 —— 分数完全相同就按文档号排，保证结果稳定。

**排序字段最多三个，每个都被归一成 int64。** `populate_sort_mapping` 把 `sort_by` 翻译成 `field_values[i]`：`_text_match` 用哨兵、`_seq_id` 用哨兵、字符串用 `str_sentinel_value`、`GEOPOINT_ARRAY` 置空并记入 `geopoint_indices`、其余直接指向 `sort_index` 里的稀疏表。`sort_order[i]` 是 `-1`（ASC）或 `1`（DESC），`compute_sort_scores` 最后统一 `if (sort_order[i] == -1) scores[i] = -scores[i]` —— **用一个符号位替掉两套比较逻辑**。

## 怎么实现的

**单 token 与多 token 走两条打分路径。** `score_results2` 在 `posting_lists.size() <= 1` 时构造一个 `Match(words_present, distance, is_verbatim_match)`，其中 `words_present` 在「单查询词且有同义词展开」时用 `syn_orig_num_tokens`，否则 1；多 token 时调 `posting_list_t::get_offsets` 拿到每个文档的 `token_positions_t`，对每个数组下标（数组字段可能有多组位置）各算一个 `Match`，取最大分。注意此时的字段顺序被重新排列：`(this_words_present << 32) | (unique_words << 24) | typo | proximity | verbatim` —— **与 `get_match_score` 的位序不同**（那里是 `unique_words` 在高位）。

**多字段聚合成一个数。** `search_across_fields` 在 `or_iterator_t::intersect` 的回调里：把「词→字段」转置成「字段→词」，逐字段调 `score_results2` 得 `field_match_score`，取最大者为 `max_field_match_score` 并记下字段下标；然后 `compute_sort_scores` 把排序字段归一；最后算

```
aggregated_score = (query_len << 48) | (max_field_match_score << 8) | 字段权重
```

其中 `query_len` 在有同义词时用 `syn_orig_num_tokens`。这条公式的位宽分配说明了优先级：**命中词数（16 位）> 匹配分（40 位）> 字段权重（8 位）**。注释特别写明「`query_len` 是跨字段命中的总词数，单个字段内只可能命中一部分」。

**排序键的三种来源在同一函数里分支。** `compute_sort_scores` 对三个位置重复同一段逻辑：`_text_match` 取 `max_field_match_score`、`_seq_id` 取 `seq_id`、geo 取 `geopoint_distances[i]`、字符串取 `adi_tree_t::rank(seq_id)`（缺失时按 `missing_values` 与升降序改成 `INT64_MAX` 或 `-INT64_MAX`）、数值走稀疏表查（查不到用 `INT64_MIN`，再按 `missing_values` 调整）。geo 距离在算之前先做两件事：小于 `exclude_radius` 的归零（「太近了不计距离」）、按 `geo_precision` 做向下取整分桶（把距离量化，避免抖动影响排序）。

**三种缺省值语义各不相同。** 数值字段查不到用 `INT64_MIN`（注释：「默认情况下缺失的数值总是排最后，因为 `-INT64_MIN == INT64_MIN`」）；字符串缺失用 `adi_tree_t::NOT_FOUND`（`INT64_MAX`）；而 `missing_values == first` 时要把这两个值改成「取负后正好排最前」的那个数。字符串还有一条相反的修正：`asc + first` 或 `desc + last` 时 `scores = -scores`。**这套「用取负表达降序」的做法让缺失值处理必须在取负之前完成**，顺序一错就全反。

**Topster 是流式的，但分组不是。** 非分组场景下每命中一个文档就 `topster->add(&kv)`，堆只保留 `per_page * page` 量级的元素；分组（`group_limit != 0`）时 `KV::distinct_key` 是 `get_distinct_id(group_by_fields, seq_id)`，`Topster::add` 把它塞进 `group_kv_map[distinct_key]` 的子 Topster，最后 `aggregate_topster` 再把各子 Topster 的 KV 重新 `add` 进聚合器。

**排序只在最后做一次。** `Topster::sort()` 用 `std::stable_sort(kvs, kvs+size, is_greater)`，注释提醒「topster 必须先排序再迭代，否则会读到死槽位」—— 因为堆里 `kvs[0]` 是最小值，直接遍历会得到「近似反序」的结果。

**运营干预在打分之外。** `curate_results` 处理 pinned/hidden hits 与 overrides：hidden 优先于 includes（先填 `excluded_set`），override 的 `drop_hits` 优先于 `add_hits`；`collate_included_ids` 给被打入的文档造一个 `match_score = 64000 - outer_pos - inner_pos` 的 KV 塞进 `curated_topster` —— **这个 64000 是个魔法数，用来保证 curated 结果排在正常结果之前但彼此间仍有顺序**。

## 关键取舍

**源码事实：** `Match::get_match_score` 与 `score_results2` 里的 `mod_match_score` 位序不同 —— 前者是 `unique_words << 32 | words_present << 24`，后者是 `this_words_present << 32 | unique_words << 24`；两处都对，因为语义不同（前者用于单字段、后者用于数组字段的聚合），但同名位段在两个函数里含义互换。**源码事实：** 排序字段上限 3 由 `Collection::validate_and_standardize_sort_fields` 强制（返回 422「Only upto 3 sort_by fields can be specified.」），而 `Index` 侧的 `scores[3]`、`sort_order[3]`、`field_values[3]` 三个数组也定长 3；同一个函数在用户没指定 `_text_match` 且字段数少于 3 时，会**自动补一个 `_text_match` 降序键**。**源码事实：** `Topster::add` 的「键已存在」分支会先 `kv_map.erase` 再 `kv_map.emplace`，同键更新是「删了再插」。**源码事实：** `collate_included_ids` 的 `match_score = 64000 - outer_pos - inner_pos` 没有任何注释解释 64000 的来源，实际效果是「pinned 结果一律高于自然匹配分」。**源码事实：** `Topster::sort` 用 `stable_sort`，而 `is_greater` 已把 `key` 当最后 tie-breaker，稳定性其实用不到。

**架构推论：** 把相关性压成一个整数，是这套设计的最大简化：排序、去重、分组、游标都能用整数比较完成，也没有浮点 NaN 污染的风险。代价是**无法表达「分数差多少」** —— 你只知道 A 比 B 好，不知道好了多少，因此无法做「分数阈值过滤」或「加权融合」。主核的 BM25 输出是 `double`，可以直接做阈值与融合。

**架构推论：** 「匹配质量而非统计相关性」这个选择与全内存架构互相成就：没有 IDF 就不需要全局统计、不需要维护 `df`、不需要在删除时递减计数；反过来，如果要做 BM25，就必须在每次增删时维护 `df` 与 `avgdl`，那会显著加重写入路径。`DESIGN.md` 把「typo-tolerance out-of-the-box」列为第一动机，这套打分正是为此服务。

**架构推论：** 三级聚合（字段内 → 字段间 → 排序字段）让「多字段检索」的语义可解释；分组则不能流式，`group_kv_map` 为每个 distinct 值建一个完整 Topster，内存与「分组数 × group_limit」成正比，所以 `PER_PAGE_MAX = 250`、`GROUP_LIMIT_MAX = 99` 是内存预算而非随意取值。

**而有一处主核明显更强：可解释、可调的统计相关性打分。** 主核 `engine/db/` 的 `modalities/ft/bm25.c` 把 BM25 与 tf-idf 两条公式都实现了，`k1`/`b` 是显式常量（`FT_BM25_K1` / `FT_BM25_B`），Lucene 式 idf 的「+1」与 `avgdl == 0` 的除零防护都写在注释里（坑 M4-9、M4-10），输出是 `double` 可以直接做阈值与融合；这里的匹配分是不可解释的位打包整数，公式散落在 `match_score.h`、`score_results2`、`search_across_fields` 三处，没有任何评分质量测试。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/match_score.h` | `Match` | 相关性载体：命中数、距离、短语、精确匹配 |
| `include/match_score.h` | `get_match_score` | 五段位打包：唯一词 → 命中数 → 代价 → 邻近 → 精确 |
| `include/match_score.h` | `TokenOffset` | 窗口里的一个位置项：token 号、偏移、偏移下标 |
| `include/match_score.h` | `token_positions_t` | 单词在某文档里的全部位置 + 是否末词标记 |
| `include/match_score.h` | `WINDOW_SIZE` | 邻近窗口大小 10 |
| `include/match_score.h` | `MAX_DISPLACEMENT` | 「无位置」哨兵 `UINT16_MAX` |
| `include/topster.h` | `Topster` | K 元素最小堆 + `kv_map` 去重 + 分组子堆 |
| `include/topster.h` | `KV` | 一个候选：三分数组、去重键、上下文位域 |
| `include/topster.h` | `is_greater` / `is_smaller` | 三元组 + 文档号逐级比较 |
| `include/topster.h` | `swapMe` | 交换指针并同步 `array_index` |
| `include/topster.h` | `group_kv_map` | 分组模式下的子 Topster 字典 |
| `src/index.cpp` | `search_across_fields` | 词→字段 OR、跨词 AND、字段取最大分、三层合分 |
| `src/index.cpp` | `score_results2` | 单字段打分：单 token 直接构造、多 token 取窗口最优 |
| `src/index.cpp` | `score_results` | 带排序/分组/geo 的打分包装，构造最终 `KV` |
| `src/index.cpp` | `compute_sort_scores` | 三个排序位各自归一成 int64 并按方向取负 |
| `src/index.cpp` | `populate_sort_mapping` | 把 `sort_by` 翻译成哨兵/稀疏表/空指针 |
| `src/index.cpp` | `search` | 检索总装配：过滤 → 短语 → 排序映射 → 候选检索 → 丢弃词 |
| `include/index.h` | `Index` | 持有全部索引并暴露 `search` 主入口 |
| `include/index.h` | `search_args` | 一次检索的全部参数与输出容器 |
| `include/index.h` | `search_field_t` | 搜索字段的优先级与权重 |
| `include/index.h` | `override_t` | 运营干预规则（pinned/hidden/filter_by） |
| `include/index.h` | `ARRAY_FACET_DIM` | facet 表分片数 4 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)
- [Typesense 排序与相关性文档](https://typesense.org/docs/latest/api/search.html)
- [ART 论文](https://db.in.tum.de/~leis/papers/ART.pdf)
- [BM25 与 tf-idf 对比](https://en.wikipedia.org/wiki/Okapi_BM25)
- [Typesense 设计说明](https://github.com/typesense/typesense/blob/master/DESIGN.md)

## 与主核 / AI 的关系

主核 `engine/db/` 的相关性是「统计的」（BM25/tf-idf，输出 double），Typesense 的相关性是「结构的」（位打包整数，输出可比较但不可度量）。这个差别决定了上层能做什么。

**其一，整数分排不出「差多少」。** 位打包让比较变廉价，但也让「A 比 B 好 0.3 分」不可表达，因此无法做分数阈值、无法做加权融合、无法做 A/B 之间的分数校准。对 agent 的启示：**如果下游需要「融合多路召回」，召回分必须是可度量的浮点**；整数排名只能做「单一来源的排序」。

**其二，位段含义会随版本漂移。** 同一个位段在两个函数里分别是 `unique_words` 与 `words_present`。对 agent 的启示：**打包编码必须有唯一的结构体定义与访问器**，手写移位在两处以上就一定会分叉。

**其三，堆 + 哈希是 top-K 的标准解。** `Topster` 用 `kvs` 指针数组做堆、`kv_map` 做去重索引，同键更新走「删了再插」。对 agent 的启示：**流式 top-K 必须同时维护「堆」与「键索引」**，否则重复候选项会挤占名额。

**其四，排序字段上限是内存预算。** 三个 `scores[3]` 定长。对 agent 的启示：**多字段排序要么定上限、要么把排序键编码成一个可比较串**（主核就是这么做的），前者简单但僵硬，后者灵活但要维护编码顺序。

**其五，运营干预要能压过自然排序。** `collate_included_ids` 用魔法常数让 pinned 结果永远靠前。对 agent 的启示：**「人工置顶」与「自然相关性」必须是两套通道再合并**，把 pin 当成一次加分迟早会被高分文档盖过。
