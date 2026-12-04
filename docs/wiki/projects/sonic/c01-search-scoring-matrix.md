---
project: sonic
feature: search-scoring-matrix
title: 搜索打分矩阵与 IDF 加权
page_type: feature
schema_version: 1
refs:
  - path: core/src/executor/search.rs
    symbols: [search, scoring_matrix, higher_limit, alternates_try, minimum_idf, prefix_score, typo_score, overall_score, document_frequency, bm25_lite_idf, merge_suggestions, update_score]
  - path: core/src/executor/types.rs
    symbols: [QuerySearchLimit, QuerySearchOffset, QueryMatchScore, QueryResultScore]
  - path: core/src/config.rs
    symbols: [SearchConfig, retain_word_objects, query_alternates_try, query_minimum_term_idf_default, query_minimum_term_idf_minimum_object_count, typo_factor_word_lengths]
---
## 一句话职责

`Executor::search` 为每个候选对象维护一列「按查询词位置打分的数组」，精确、前缀、纠错三档分别用三个公式折成 0..1 的分值，再按覆盖词数的平均值排序、翻页、还原成用户 id。

## 机制是什么

查询不是「求交集」，而是**累加一张稀疏矩阵**。`scoring_matrix: IndexMap<StoreObjectIid, Vec<Option<QueryMatchScore>>>` 的键是候选对象，值是一个长度等于查询去重词数的数组，第 `i` 位存「第 i 个词在该对象上的最好得分」；`None` 表示该词在这个对象上没有命中。选 `IndexMap` 而非 `HashMap` 的注释写明：要保留插入顺序，而插入顺序对应反向的摄入顺序。

三个得分公式都在 `search.rs` 底部：

- **精确命中**：基准 `1.0`，再乘 `bm25_lite_idf(document_count, document_frequency)`。这个「lite」版 IDF 是 `(1.0 + (N - df + 0.5) / (df + 0.5)).ln()`，即 BM25 的 IDF 项截掉负值部分，保证稀有词得分更高、且不会出现负数。
- **前缀命中** `prefix_score`：`20 / (20 + lev_distance/word_len)`。注释说明 `20` 是「凑出来的魔法数字」，含义是「自动补全后长度是原词 20 倍时得 0.5」；它永远大于 0，也不会超过 1。
- **纠错命中** `typo_score`：`1 - lev_distance/word_len`，且 `.min(1.)` 兜底。

`overall_score` 是**简单平均**：`sum(score.unwrap_or(0)) / 词数`。所以少命中一个词就按比例扣分：3 个词命中 2 个得 2/3 ≈ 0.667，全中得 1.0。测试里直接锁了这条语义（`Missing one term is better than missing all terms`）。

矩阵的对角结构决定了它的上限：每个对象最多占 `term_count` 个格子，`term_count` 等于**去重后**的查询词数（`UniqueBy` 用 `Token::hash` 去重，所以 `the dog the dog` 只算两个词）。查询词越多，矩阵越宽、每个词对最终分数的贡献越小——这是平均语义的必然结果，也是「长查询难拿高分」的根源。

`higher_limit` 与 `alternates_try` 是两个不同性质的额度：前者是**候选池容量**（`store.kv.retain_word_objects`，默认 1000），由配置决定、影响内存与后续排序成本；后者是**建议词预算**（`search.query_alternates_try`，默认 4），是一个**跨阶段的递减计数器**——前缀与纠错两段共享同一个 `alternates_try`，因此前缀阶段每插入一个 iid 就消耗一格，纠错阶段能用的额度就少一格。这个共享是有意的：它把「词形扩展的总工作量」封在一个常量里，而不是让两段各跑各的上限。

`document_frequency` 的实现值得单独看一眼：它并不是从已读到的 `iids` 里取 `len()`，而是**再调一次 `get_term_to_iids(term_hash)`** 再 `.len()`。也就是说同一个键在一次查询里会被读两次（精确匹配读一次拿 iids，算 df 再读一次）。这显然是个可优化点，源码里没写理由，只写了 `inspect_err` 把错误折成 0——**df 读失败会被当成 0，而无意义的 df=0 会让 IDF 变成极大值**，于是那个词的命中反而被赋予最高权重。

## 怎么实现的

搜索是四段流水，每段都有早退条件：

**第一段：精确匹配。** 先把查询 token 用 `UniqueBy` 去重（`Token::hash` 作为键，配 `NoopU32HasherBuilder`），拿到 `term_count`。然后逐词 `get_term_to_iids(term_hash)`；若配置没开 unicode 归一化（`normalization.unicode_normalization.is_none()`），额外再查一次 NFC 与 NFD 变体并 append 结果——这是给「旧索引未归一化」留的兼容路径。接着算 `bm25_lite_idf`，若 `minimum_idf > 0` 且当前词的实际 IDF 低于阈值就**整词跳过**（`continue`），实现「高频词不贡献结果」的近似停用词。每个命中的 iid 调 `update_score` 写入矩阵；插入新键后若 `scoring_matrix.len() >= higher_limit`（`higher_limit` = `store.kv.retain_word_objects`，默认 1000）立刻 `break 'matches` 停止。

**第二段：前缀补全。** 仅当候选不足、`alternates_try > 0`（默认 4）且 `prefix_matching_enabled` 时进入。逐词 `fst_store.lookup_begins(term, original_len)`，把流里的每个词映射成 `prefix_score`，交给 `merge_suggestions`。

**第三段：纠错。** 条件同上且 `fuzzy_matching_enabled`。特殊 token（`token.is_special()`）直接被跳过——注释说明「UUID 这类只需要精确匹配」。`max_typo_factor` 由 `typo_factor(original_word_len, typo_factor_word_lengths)` 算出（默认 `[4, 7, 10]`：4 字母起 1 个错、7 字母起 2 个、10 字母起 3 个），然后从 1 递增到上限，每档再跑一次 `lookup_typos`。

**第四段：收敛与翻页。** 若查询里**任一** token 是特殊 token，切到隐式 AND：任何 `scores` 里出现 `None` 的对象整条剔除。之后 `overall_score` 压成 f32，`sort_by(|a, b| a.1.total_cmp(&b.1).reverse())` 降序，`skip(offset).take(limit)` 后逐条 `get_iid_to_oid` 还原用户 id。

`merge_suggestions` 与 `update_score` 是两个支撑函数。前者对每个建议词先跳过与自身相同的词，再查 posting、算 IDF、算 `base_score × bm25_score`，然后 `take(*alternates_try)` 逐个递减额度，额度耗尽或候选满额即停。后者用 `entry` API 分两支：已存在就 `score.max(entry_score)` 取较大值（注意**不是**累加）；不存在就新建一个全 `None` 的 vec 再填第 `term_idx` 位。

## 关键取舍

**源码事实：** 打分矩阵是 `IndexMap<StoreObjectIid, Vec<Option<f32>>>`；`overall_score` 是 `total / count` 的纯平均、没有除以 `term_count` 以外的归一；`bm25_lite_idf` 用 `(1.0 + (N - df + 0.5)/(df + 0.5)).ln()`；`prefix_score` 的 `20.` 常量注释自称「魔法数字」；`typo_score` 的测试断言 `typo_score(20, 40) == typo_score(1, 2)`，即**只看比例不看绝对距离**；`update_score` 对已存在的格取 `max` 而非相加。

**架构推论：** 「矩阵 + 平均」让「覆盖更多查询词」天然优于「某个词精确命中」，这与 BM25 的「TF 越高越好」是相反的价值取向——Sonic 明确选择**词面覆盖**而非词频。代价是同一个词在文档里出现 100 次与 1 次得分完全相同（`update_score` 取 max 抹掉了频次）。

**架构推论：** 三个公式都被压进 0..1 且都不需要交叉归一，于是不同档位的分数可以直接比较、直接平均。这是**为了让平均合法而设计的分数空间**；代价是 `20` 这类魔法常数一旦不调，前缀命中的相对权重就不可解释。

**架构推论：** `minimum_idf` 用一个绝对阈值实现近似停用词（默认 0.1，且当对象数少于一 `query_minimum_term_idf_minimum_object_count`（默认 100）时整体停用），把「这个库太小、IDF 不可信」这个统计前提写成了配置项。这比按词频截断更省，但也意味着**小库上高频词不会被剪掉**。

**架构推论：** 三档分数的组合顺序决定了一个反直觉的性质：**纠错与前缀命中的分数上限都是 1.0，而精确命中的实际上限远低于 1**。`typo_score(0, n)` 为 1.0（零距离），`prefix_score(0, n)` 也是 `20/20 = 1.0`，而精确命中的基准 1.0 还要再乘 `bm25_lite_idf`——后者在 `df` 接近 `document_count` 时 `(N - df + 0.5)/(df + 0.5)` 趋近 0，于是 `ln(1 + 极小值)` 也趋近 0。取 `N = 1000`：`df = 1` 时该因子约 6.5，`df = 500` 时约 0.69，`df = 1000` 时约 0.0005。也就是说**出现在所有文档里的词，其精确命中的贡献几乎为零**，远低于一次前缀补全的 0.95。这不是 bug，而是 IDF 加权与档位权重两套机制叠加后没有做交叉归一的结果；它说明**分数在跨词比较时不可解释**，只在同一词的不同候选间有意义。

**架构推论：** 矩阵用 `IndexMap` 保留插入顺序，而插入顺序等于「第一次被某个词命中」的顺序，于是同分候选的次序实际上由**查询词的遍历顺序与 posting 列表的顺序**共同决定。后者来自 `prepend_u32_list` 的前插（新对象在前），前者来自查询文本本身的词序。两条隐式顺序叠加成最终排序的 tie-breaker，但没有任何测试锁住它——`search.rs` 的测试只验证分数公式，不验证结果次序。

**而有一处主核明显更强：** 主核 `engine/db/` 的全文模态用闭式 BM25（`ft_bm25_score`，`FT_BM25_K1` / `FT_BM25_B` 钉死且注释说明不做可配置），有明确的 TF 与长度归一，可对照 TF-IDF 基准验算；Sonic 的分数是三段魔法公式的加权平均，**没有闭式表达、没有长度归一、没有可审计的排序基准**，调整 `typo_factor_word_lengths` 或 `20.` 这类常量都会静默改变排序而不留痕。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/executor/search.rs` | `search` | 四段流水的总调度（精确 / 前缀 / 纠错 / 收敛翻页） |
| `core/src/executor/search.rs` | `scoring_matrix` | 对象 → 按词位打分的稀疏矩阵 |
| `core/src/executor/search.rs` | `higher_limit` / `alternates_try` | 候选池上限与建议词额度 |
| `core/src/executor/search.rs` | `minimum_idf` | 高频词整词跳过的阈值 |
| `core/src/executor/search.rs` | `bm25_lite_idf` | BM25 IDF 项截掉负值后的轻量版 |
| `core/src/executor/search.rs` | `prefix_score` / `typo_score` | 两种扩展匹配的 0..1 折算 |
| `core/src/executor/search.rs` | `overall_score` | 覆盖词数的简单平均 |
| `core/src/executor/search.rs` | `merge_suggestions` | 建议词结果并入矩阵并扣额度 |
| `core/src/executor/search.rs` | `update_score` | 同一格取 max，不累加频次 |
| `core/src/executor/search.rs` | `document_frequency` | 从 posting 长度反推 df |
| `core/src/executor/types.rs` | `QuerySearchLimit` / `QuerySearchOffset` | u16 limit、u32 offset |
| `core/src/config.rs` | `SearchConfig` / `retain_word_objects` / `query_alternates_try` | 打分相关配置全家 |

## 参考

- [Sonic 内部实现说明 INNER_WORKINGS.md](https://github.com/valeriansaliou/sonic/blob/master/INNER_WORKINGS.md)
- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)
- [BM25 维基百科条目](https://en.wikipedia.org/wiki/Okapi_BM25)
- [Levenshtein 距离维基百科条目](https://en.wikipedia.org/wiki/Levenshtein_distance)

## 与主核 / AI 的关系

主核（`engine/db/`）用闭式 BM25 打分，Sonic 用三段公式的加权平均——这是「可验算的排序」与「可调参的排序」的分野。

**「矩阵平均」对应主核的 BM25 单项打分。** 主核的 `ft_bm25_score` 有 TF、IDF、长度归一三个因子，参数钉成宏、可对照 TF-IDF 验算；Sonic 的 `overall_score` 是 `total / count` 的纯平均，`update_score` 取 max 抹掉了词频，因此**同一词出现 100 次与 1 次同分**。前者回答「这篇文档有多相关」，后者回答「这篇文档覆盖了几个查询词」。

**「prefix_score 的 20」对应主核的 `FT_BM25_K1` / `FT_BM25_B`。** 主核把参数钉死并注明「不做成可配置，避免排序随配置漂移」；Sonic 的 `20.` 自称魔法数字却仍然生效在每次前缀命中上，`typo_factor_word_lengths` 则是可配置的。差别在**是否允许排序随配置变化**。

**「minimum_idf 近似停用词」对应主核的停用词表与 `FT_MAX_TOKEN_LEN`。** 主核在写入阶段就丢弃超长词并维护停用词；Sonic 在读路径用 IDF 阈值动态跳过高频词，于是同一份索引在不同库里会有不同结果——这是**用统计替代词表**的取舍。

**「特殊 token 切隐式 AND」对应主核的查询语义显式化。** 主核把查询语义（AND/OR/短语）做成一等参数；Sonic 的 AND 是「查询里有 UUID/URL 就自动切」的隐式规则，客户端无法显式表达。隐式规则让常见场景省事，代价是**不可预测**。

对 agent 工程最直接的五条启示：其一，**打分公式要么闭式要么把常数写清理由**，`20` 这种魔法数会被下一个维护者当真；其二，**取 max 与累加是两种产品语义**，想清楚再选，别让「词频无效」变成意外；其三，**分数可比是平均的前提**，三档分数都要落在同一区间才允许直接平均；其四，**用统计阈值替代词表时要标注适用规模**，小库上 IDF 不可信必须显式关闭；其五，**给检索结果加一个可解释字段**（命中了哪几档、扣了哪几个词），否则调参无从验证。
