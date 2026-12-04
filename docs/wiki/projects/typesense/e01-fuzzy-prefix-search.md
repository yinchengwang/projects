---
project: typesense
feature: fuzzy-prefix-search
title: 分词、前缀与模糊纠错检索
page_type: feature
schema_version: 1
refs:
  - path: include/tokenizer.h
    symbols: [Tokenizer, get_stream_mode, index_symbols, separator_symbols, is_cyrillic, no_op]
  - path: src/tokenizer.cpp
    symbols: [Tokenizer::init, Tokenizer::next, get_stream_mode, is_cyrillic, transliterator]
  - path: src/art.cpp
    symbols: [art_fuzzy_search, art_fuzzy_recurse, fuzzy_search_state, levenshtein_dist, art_topk_iter]
  - path: src/index.cpp
    symbols: [fuzzy_search_fields, get_bounded_typo_cost, search_field, resolve_space_as_typos, search_across_fields]
  - path: include/index.h
    symbols: [token_t, tok_candidates, TYPO_TOKENS_THRESHOLD, DROP_TOKENS_THRESHOLD, COMBINATION_MIN_LIMIT, COMBINATION_MAX_LIMIT, FIELD_LIMIT_NUM]
---
## 一句话职责

把查询串切成词、为每个词在 ART 树上按编辑距离找出候选、把候选按「每个词改几个字母」组合成若干查询去跑，直到结果够多；同时处理前缀匹配、分词歧义与语言归一化。

## 机制是什么

Typesense 的检索入口是一个多阶段流水线，输入是原始查询串，输出是一批「候选词组合」的命中结果。

**分词由字符级策略表决定，而不是由正则决定。** `Tokenizer` 构造时把 `symbols_to_index`（要当词一部分的符号）与 `token_separators`（要当分隔符的符号）分别写进两个 256 字节查表 `index_symbols` / `separator_symbols`。`get_stream_mode(c)` 一张 256 项的判定：`std::isalnum(c)` 或 `index_symbols[c] == 1` 就是 `INDEX`（词内字符）；空格、换行或 `separator_symbols[c] == 1` 就是 `SEPARATE`；其余是 `SKIP`（既不进词也不断词，直接跳过）。**这套设计让「连字符算不算词的一部分」变成集合级配置**，而不是硬编码。

**locale 决定走哪条分词路径。** `Tokenizer::init` 有五个分支：`zh` 用 ICU 的 `Traditional-Simplified` transliterator 先做繁简归一；`ja` 交给 `JapaneseLocalizer::normalize`；`is_cyrillic(locale)`（`el`/`ru`/`sr`/`uk`/`be`）注册 `Any-Latin; Latin-ASCII` 的转写器；其他非空非 `en` 的 locale 走 ICU `BreakIterator` 的 `createWordInstance`；空或 `en` 走自研的字节扫描。`is_cyrillic` 单独开放给模糊搜索 —— `fuzzy_search_fields` 里有一句「非英文 locale 关闭模糊遍历」，因为 BreakIterator 切出来的词做编辑距离纠正没有意义；并且那个判断里排除了西里尔字母，所以西里尔语系仍可纠错。

**非 ASCII 字符靠 `iconv` 做 ASCII 转写。** 字节扫描路径遇到 `>= 0x80` 的字节就按 UTF-8 的 `0xC0` 掩码聚成 4 字节以内的序列，再用 `iconv_open("ASCII//TRANSLIT", "UTF-8")` 转写；转写失败（`errno == EILSEQ`）就把原字节照抄。注释点明「这一步也可以交给 ICU 的 Latin-ASCII」—— 说明作者知道有两条路可选。

**模糊搜索是在树上跑 Levenshtein 行。** `art_fuzzy_recurse` 带着三行滚动缓冲（`row0/row1/row2` 加 `rotate(i,j,k)`）沿树下降：每下降一个字符就推进编辑距离矩阵一行，然后 `fuzzy_search_state` 判定三件事 —— 是否已达目标代价（`return 1`，收集该节点）、是否已超过 `max_cost` 剪枝（`return -1`）、否则继续。`levenshtein_dist` 是标准的单行 DP，`copyIntArray2` 复制上一行。

**前缀匹配与模糊匹配共用同一套遍历。** `art_fuzzy_search` 的 `prefix` 参数控制 `art_fuzzy_recurse` 在「词还没走完但键已经到 `\0`」时是否继续：`prefix` 为真时会把 `\0` 之后的内容视为可忽略（`key_len >= term_len && prefix` 分支取 `cost_row[term_len]`），于是「`pst` 匹配 `platinum`」这类前缀关系能被识别；前缀为假时到 `\0` 就按整词代价判定。

**typo 预算按词长分级。** `get_bounded_typo_cost(max_cost, token_len, min_len_1typo, min_len_2typo)` 三条规则：`token_len < min_len_1typo` 直接返 0（短词不允许纠错）；`token_len < min_len_2typo` 最多返 1；否则最多返 2，一律 `std::min(max_cost, ...)` 封顶。`Collection::search` 的签名给的是 `min_len_1typo = 4`、`min_len_2typo = 7`，源码注释写明「两处 typo 只在词长 7 字符时才启用」；facet 查询走的 `search_field` 调用则显式传 `3` 与 `1000`，即放宽第一次纠错、基本关掉二次纠错。

**候选组合是笛卡尔积，但有上限。** `fuzzy_search_fields` 对每个查询词生成 `[0, bounded_cost]` 的代价集合，然后以混合进制的方式枚举所有组合（`ldiv` 逐位分解），注释给了例子：「3 词查询依次是 `[0,0,0]`、`[0,0,1]`、`[0,1,1]`」。组合总数 `N` 与 `COMBINATION_MIN_LIMIT = 10` / `COMBINATION_MAX_LIMIT = 10000` 取小（`exhaustive_search` 用后者，否则前者）。

## 怎么实现的

**候选词查找有缓存。** `token_cost_cache`（`token + std::to_string(cost)` → `std::vector<art_leaf*>`）避免同一词在同一代价上重复走树。查到的叶子被解成 token 字符串放进 `unique_tokens` 去重，再填进 `tok_candidates`。

**找不到就调整代价集合，而不是放弃。** 若某词在某个 cost 上没有任何叶子，它把这个 cost 从该词的候选代价表里 `erase`，若表空就整体 `return`（这个词在允许的代价范围内根本不存在）；否则 `n = -1` 重算 `N` 并 `goto resume_typo_loop` 重新从头枚举 —— **这是动态收缩的枚举空间**，比预先固定组合更省。

**提前收工的判据是「结果够多」。** 每轮组合跑完 `search_all_candidates` 后，若 `!exhaustive_search && all_result_ids_len >= typo_tokens_threshold` 就 `return`。`TYPO_TOKENS_THRESHOLD = 1` 与 `DROP_TOKENS_THRESHOLD = 1` 两个默认值意味着「一有结果就停」，显式调大才会穷举。

**候选过多时会先按「有结果」筛选一遍。** `search_all_candidates` 里若最后一个词的候选数超过 `max_candidates`，先 `find_across_fields` 拿一批临时结果 ID，再对每个候选 token 在各字段上查叶子、用 `posting_t::contains_atleast_one` 判断「它是否真的命中临时结果」，只保留命中的，最多留 `max_candidates` 个。注释写「过滤查询需要更少候选，因为我们已经只挑有结果的 token」。

**多字段检索先做「按词合并字段」再求交。** `search_across_fields` 的核心是两层转置：外层对每个查询词，把「该词在各个 `query_by` 字段上的倒排」组成一个 `or_iterator_t`（等价于「这个词在任一字段命中即可」）；然后 `or_iterator_t::intersect` 对「各词的并集」求交（等价于「每个词都必须命中」）。命中一个文档号后，内层再把「词→字段」转置回「字段→词」，对每个字段单独打分，取最高分作为 `max_field_match_score`。

**组合分最终叠成三层。** `aggregated_score = (query_len << 48) | (max_field_match_score << 8) | 字段权重`，其中 `query_len` 是查询词数（同义词展开时用 `syn_orig_num_tokens`）。这条公式说明：**先按「命中词数」排、再按匹配位打包分排、最后按字段权重排**。

**分词歧义有专门的补救。** `resolve_space_as_typos` 先用逐词 `art_search` 试「全部词都命中且有公共结果」，成功就返回；否则尝试**拼接**（全部词连成一个串、或两词滑窗拼接）与**切分**（对每个词从尾部切一段，看前缀与后缀是否都是有效词且命中同一批文档）。切分分支的循环是 `for(ci = 1; ci < token.size(); ci++)` 取 `first_part = substr(0, size-ci)` 与 `second_part = substr(size-ci, ci)`，并用 `common_results_exist(..., true)` 要求后缀部分与前面构成短语。**整条路径的作用是把「`newyork` 与 `new york`」这类分词差异补救回来。**

**丢弃词是最后一道兜底。** 若结果数低于 `drop_tokens_threshold`，`Index::search` 会按「先右丢、再左丢」的顺序逐步截断查询词：丢右半时把前缀当普通词，丢左半时置 `prefix_search = true`（因为丢掉了开头，剩下的词要靠前缀匹配才能接上）。每轮重跑一次搜索，直到结果够或丢到只剩一个词。

## 关键取舍

**源码事实：** `get_bounded_typo_cost` 的两个阈值一路从 `Collection::search` 的默认参数（4 与 7）透传到 `Index::search`、`fuzzy_search_fields`，中间没有任何校验；facet 查询又单独传了另一组（3 与 1000），两条路径的纠错强度因此不同。**源码事实：** `art_fuzzy_search` 里 `exact_leaf = art_search(t, term, key_len)` 的 `key_len` 在 `prefix` 为真时是 `term_len + 1`、否则 `term_len` —— 前缀搜索时把 `\0` 计入长度，这依赖「键一律以 `\0` 结尾」这条约定。**源码事实：** `art_topk_iter` 的循环上限是 `results.size() < max_results * 4`（4 倍余量），且 `exclude_leaves` 与 `exact_leaf` 会被跳过；精确命中的叶子另有一条通道 —— 当 `min_cost == 0` 时用 `results.insert(results.begin(), exact_leaf)` 直接插到结果最前面。**源码事实：** `resolve_space_as_typos` 只看前 5 个 token（`std::min<size_t>(5, qtokens.size())`），后面的词不参与拼接/切分尝试。**源码事实：** `search_across_fields` 里 `token_num_typos > field_num_typos` 或「token 是前缀而字段禁前缀」时直接 `continue` 跳过该字段，即**字段级开关会真的一票否决该词在该字段的命中**。

**架构推论：** 把「分词」做成 256 字节查表 + locale 分支，而不是可插拔的分析器链，让整个分词器保持极简（288 行）；代价是**不支持自定义分析器**，也不支持「同一字段用两种分词」。这与 `DESIGN.md` 的「简单优先」一致，但把扩展性锁在了编译期。

**架构推论：** 模糊搜索直接在树上跑 DP，而不是先建 BK-tree 或 Levenshtein automaton。好处是复用同一棵 ART 树、无需额外内存；代价是**单次模糊查询的成本与「树中与前缀相似的子树大小」成正比**，长公共前缀多的大词典上开销可观。`max_words` 与 `art_topk_iter` 的 4 倍余量是对此的缓解。

**架构推论：** 「动态收缩枚举空间」这条设计很实用：某个词在某代价上无结果就砍掉该代价而不是直接放弃整个查询。它让「多词查询里只有一个词写错」的情形能正确降级，而不是整条查询失败。

**架构推论：** 「按词合并字段、再按字段打分」的两次转置，是多字段检索的关键。它保证了「同一个词在多个字段命中不重复计数，而不同词命中不同字段仍可组合」，同时让字段权重在最后一步生效。这也解释了为什么 `aggregate` 需要一个 `max_field_match_index`。

**而有一处主核明显更强：分词与评分的可插拔与可配置。** 主核 `engine/db/` 的全文检索模态有独立的分词器（`modalities/ft/tokenizer.c`）与评分器（`modalities/ft/bm25.c`），BM25 的 `k1`/`b` 是编译期常量、idf 公式与 `avgdl` 归一都有显式注释与除零防护；而 Typesense 的检索既没有可替换的分析器，也没有真正的 tf-idf/BM25 —— 它的排序完全依赖位打包的「命中词数 + 编辑代价 + 邻近度」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/tokenizer.h` | `Tokenizer` | 单遍扫描分词器，支持 locale 与符号表 |
| `include/tokenizer.h` | `get_stream_mode` | 256 项查表：`INDEX` / `SEPARATE` / `SKIP` |
| `include/tokenizer.h` | `index_symbols` / `separator_symbols` | 集合级符号表，控制词内符号与分隔符 |
| `include/tokenizer.h` | `is_cyrillic` | `el`/`ru`/`sr`/`uk`/`be` 走转写而非 BreakIterator |
| `include/tokenizer.h` | `no_op` | 不分词模式，整串当一个 token（用于数值/facet） |
| `src/tokenizer.cpp` | `Tokenizer::init` | 五个 locale 分支 + `iconv_open("ASCII//TRANSLIT")` |
| `src/tokenizer.cpp` | `Tokenizer::next` | 两条主路径：ICU BreakIterator 与自研字节扫描 |
| `src/tokenizer.cpp` | `transliterator` | 繁简归一与西里尔拉丁化 |
| `src/art.cpp` | `art_fuzzy_search` | 模糊搜索入口，定位精确叶子并插回结果头部 |
| `src/art.cpp` | `art_fuzzy_recurse` | 沿树下降并推进三行 DP，处理叶子与内联前缀 |
| `src/art.cpp` | `fuzzy_search_state` | 三值返回：收集 / 继续 / 剪枝 |
| `src/art.cpp` | `levenshtein_dist` | 单行编辑距离递推 |
| `src/art.cpp` | `art_topk_iter` | 按分数或词频优先队列遍历，取上限 4 倍余量 |
| `src/index.cpp` | `fuzzy_search_fields` | 代价组合枚举 + 候选缓存 + 动态收缩 |
| `src/index.cpp` | `get_bounded_typo_cost` | 按词长分级封顶纠错代价 |
| `src/index.cpp` | `search_field` | 单词段的检索主循环（含 facet 查询复用） |
| `src/index.cpp` | `search_across_fields` | 词→字段 OR、跨词 AND、再按字段打分 |
| `src/index.cpp` | `resolve_space_as_typos` | 拼接/切分补救分词歧义，只看前 5 个词 |
| `include/index.h` | `token_t` | token 值 + 是否前缀 + 根长度 + 纠错代价 |
| `include/index.h` | `tok_candidates` | 一个 token 在某代价下的候选串列表 |
| `include/index.h` | `TYPO_TOKENS_THRESHOLD` / `DROP_TOKENS_THRESHOLD` | 都是 1，一有结果就停 |
| `include/index.h` | `COMBINATION_MIN_LIMIT` / `COMBINATION_MAX_LIMIT` | 10 / 10000 两档组合上限 |
| `include/index.h` | `FIELD_LIMIT_NUM` | 单次查询最多 100 个搜索字段 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)
- [ART 论文（树上做编辑距离遍历的来源）](https://db.in.tum.de/~leis/papers/ART.pdf)
- [Lucene 的 Levenshtein Automaton](https://www.baeldung.com/cs/lucene-levenshtein-automata)
- [ICU BreakIterator 文档](https://unicode-org.github.io/icu/userguide/boundaryanalysis/)
- [Typesense 搜索参数文档](https://typesense.org/docs/latest/api/search.html)

## 与主核 / AI 的关系

主核 `engine/db/` 的全文检索走「分词 → 倒排 → BM25 打分」的经典路线，Typesense 走「分词 → ART 编辑距离 → 位打包匹配分」。两者对「相关性」的定义完全不同，这决定了下游一切。

**其一，纠错要有预算。** 按词长分级（4 字符才允许 1 次纠错、7 字符才允许 2 次）是防止短词误纠的关键手段。对 agent 的启示：**任何「容错匹配」都必须带预算，且预算应随输入长度变化**；短输入上放宽容错等于放大误召回。

**其二，候选枚举要能动态收缩。** 某个词在某代价上无结果就砍掉该代价、重算组合空间。对 agent 的启示：**搜索/召回的重试不该是「换个参数再问一次」，而应是「从搜索空间里剔掉这次确定无效的维度」**。

**其三，分词是配置而非代码。** `symbols_to_index` / `token_separators` 两个字符表把「连字符算不算词」交给集合配置。对 agent 的启示：**把领域相关的切分规则暴露成配置，而不是写在正则里**；同时要给出「这串文本会被切成什么」的调试入口。

**其四，两次转置换来正确的多字段语义。** 词→字段的 OR、跨词 AND、再按字段打分。对 agent 的启示：**多路召回合并时必须先明确「哪些维度是 OR、哪些是 AND」**，把它们混在一个打分里会让相关性不可解释。

**其五，没有评测基准的排序是脆的。** 这里的排序完全靠位打包与阈值（`TYPO_TOKENS_THRESHOLD = 1`），源码里没有任何排序质量测试；而主核的 BM25 有公式、有参数、有除零边界说明。对 agent 的启示：**排序逻辑必须能被单独测**（给定候选与语料，输出确定的名次），否则每次调参都是盲改。
