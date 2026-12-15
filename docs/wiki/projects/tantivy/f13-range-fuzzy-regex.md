---
project: tantivy
feature: range-fuzzy-regex
title: Range / Fuzzy / Regex 查询：范围、编辑距离与正则如何落到 term 枚举
page_type: feature
schema_version: 2
refs:
  - path: src/query/range_query/range_query.rs
    symbols: [RangeQuery, weight, field, value_type, InvertedIndexRangeWeight, term_range, scorer]
  - path: src/query/range_query/range_query_fastfield.rs
    symbols: [FastFieldRangeWeight, search_on_u64_ff, bound_to_value_range, search_on_json_numerical_field, maps_to_u64_fastfield, Cardinality]
  - path: src/query/range_query/fast_field_range_doc_set.rs
    symbols: [RangeDocSet, fetch_horizon, fetch_block, seek_danger, DEFAULT_FETCH_HORIZON, MAX_HORIZON]
  - path: src/query/fuzzy_query.rs
    symbols: [FuzzyTermQuery, automaton, DfaWrapper, LevenshteinAutomatonBuilder, AUTOMATON_BUILDER, build_prefix_dfa, transposition_cost_one]
  - path: src/query/regex_query.rs
    symbols: [RegexQuery, from_pattern, from_regex, specialized_weight, Regex]
  - path: src/query/automaton_weight.rs
    symbols: [AutomatonWeight, automaton_stream, get_match_term_infos, WithoutKeys]
---

# Range / Fuzzy / Regex 查询：范围、编辑距离与正则如何落到 term 枚举

## 先讲个场景

用户想查「2020 到 2024 年出版的书」，或输入 `rust` 却拼成了 `ruxt` 仍希望找到结果，或用 `ho.*se` 这种通配模式找 house/horse。这三类需求都不是精确词查找：范围要比较大小、模糊要容忍编辑距离、正则要匹配模式。tantivy 给出的答案是**把它们全部规约成「在词项字典上枚举一批 term，再把这批 term 的倒排文档号并进一个 bitset」**。

但规约的方式分两条路。数值范围如果字段建了 fast field，就直接扫描列存、按值域过滤 DocId，不碰词项字典；否则退回倒排路径，用 `term_dict.range()` 枚举区间内的 term，逐个读 postings 塞进 `BitSet`。模糊与正则没有 fast field 这条路，它们把编辑距离或正则编译成自动机（`DFA` / `Regex`），用 `term_dict.search(automaton)` 在 FST 上走状态转移，找出所有匹配的 term。共同点是：命中的每篇文档得常数分 1.0，不走 BM25——因为这些查询的语义是「是否落在集合里」，不是「相关性多高」。

这一页讲清楚三件事：`RangeQuery::weight` 怎么在 fast field 与倒排两条路之间分叉、fast field 路径上 `RangeDocSet` 的自适应批大小与 `seek_danger` 点查、以及自动机路径上 `AutomatonWeight` 如何用同一个 `BitSet` 汇聚结果，和编辑距离为什么只允许 0/1/2 三档。

## 一句话职责

`RangeQuery` 按字段是否 fast 分派到 `FastFieldRangeWeight`（扫列存）或 `InvertedIndexRangeWeight`（枚举 term 区间读倒排）；`FuzzyTermQuery` 把编辑距离编译成 `DfaWrapper`、`RegexQuery` 持有 `Arc<Regex>`，两者都交给 `AutomatonWeight` 在 FST 上用自动机枚举匹配 term，最后统一塞进 `BitSet` 由 `ConstScorer` 给常数分。

## 机制是什么

### 范围查询的两条分叉由 schema 决定

`RangeQuery::weight` 读字段类型，若 `field_type.is_fast()` 且 `is_type_valid_for_fastfield_range_query(value_type)` 为真，就返回 `FastFieldRangeWeight`；否则若字段是 JSON 类型且不是 fast，直接返回 `InvalidArgument("RangeQuery on JSON is only supported for fast fields currently")`；其余返回 `InvertedIndexRangeWeight`。这个判断发生在建 weight 阶段，与具体段无关——一旦选定路径，该次查询的所有段都走同一条。

倒排路径的核心是 `term_range`：把 `Bound<Term>` 转成 `Bound<Vec<u8>>`（取 `serialized_value_bytes`），再用 `term_dict.range().without_keys()` 建流，`Included` 对应 `ge`/`le`、`Excluded` 对应 `gt`/`lt`、`Unbounded` 不加约束。`without_keys()` 表示只要 `TermInfo` 不要 term 本身——后续只用它读倒排。每条 term 的 postings 按 `Basic` 选项读入（不需要词频），把每个 DocId 插进 `BitSet`，最后包成 `BitSetDocSet` 交给 `ConstScorer`。源码注释直说：默认实现是「collects all documents _upfront_ into a BitSet」，term 多时可能很贵。

### fast field 路径把值域变成 inclusive 区间

`FastFieldRangeWeight::scorer` 先处理无界情况：两端都 `Unbounded` 直接返回 `AllScorer`。然后按字段类型分派：JSON 按子类型走字符串字典（把 term 映射成 term ordinal 再扫 u64 列）或数值转换；IP 走 `Column<Ipv6Addr>` 与 `bound_range_inclusive_ip`；字符串与 bytes 走各自的 dictionary 把边界映射成 ordinal；其余数值类型走 `search_on_u64_ff`。`maps_to_u64_fastfield` 明确只有 `U64/I64/F64/Bool/Date` 映射到 u64 列，`IpAddr/Str/Facet/Bytes/Json/Custom` 都不映射。

`bound_to_value_range` 把 `Bound<T>` 归一成 `RangeInclusive<T>`：`Included(v)` 取 v，`Excluded(v)` 取 `v ± 1`（用 `checked_add/checked_sub`，溢出返回 `None` 表示空区间），`Unbounded` 取列的最小/最大值；下界还会被抬到列最小值。这段转换把「开区间、无界、溢出」全部折叠成一个闭区间，后面 `RangeDocSet` 只需判断一个值是否 `contains`。

### 短路：整列在范围内就是 AllScorer

`search_on_u64_ff` 有两个重要短路。其一，`value_range.is_empty()` 直接返回 `EmptyScorer`。其二，若列的最小值 ≥ 区间起点、最大值 ≤ 区间终点，且列的 `index.get_cardinality() == Cardinality::Full`（每个文档都有值），就返回 `AllScorer`（boost 非 1 时包一层 `ConstScorer`）——连列都不用扫。测试 `test_range_query_simplified` 逐项验证了这些特化：全含返回 `AllScorer`、部分含返回 `ConstScorer<RangeDocSet<u64>>`、空集返回 `EmptyScorer`。这个短路对「查全量」这类查询意义很大。

### 模糊查询:编辑距离编译成 DFA

`FuzzyTermQuery` 持有 `term`、`distance`、`transposition_cost_one`、`prefix` 四个字段。`automaton()` 用一张 `[[OnceCell<LevenshteinAutomatonBuilder>; 2]; 3]` 的静态表按 `(distance, transposition_cost_one)` 取构造器——第一维只有 3 项意味着距离只能是 0、1、2，越界返回 `InvalidArgument("Levenshtein distance of N is not allowed. Choose a value less than 3")`。构造器用 `get_or_init` 懒加载一次，然后 `build_dfa(term_text)` 或 `build_prefix_dfa(term_text)` 生成 DFA，包进 `DfaWrapper`。

`DfaWrapper` 实现 FST 的 `Automaton` trait：状态是 `u32`，`is_match` 看 `DFA::distance(state)` 是否为 `Distance::Exact`（`AtLeast` 表示至少这么多距离，不算精确匹配），`can_match` 排除 `SINK_STATE`，`accept` 直接转 `transition(state, byte)`。这层包装让 DFA 能直接在 FST 上做前缀共享的状态遍历，而不需要逐 term 算编辑距离。

### 正则查询把编译好的 Regex 存成 Arc

`RegexQuery` 只有两个字段：`regex: Arc<Regex>` 与 `field: Field`。`from_pattern` 用 `tantivy_fst::Regex::new` 编译模式，失败包成 `InvalidArgument("RegexQueryError: …")`；`from_regex` 直接接收一个已构造的 `Regex`（或 `Arc<Regex>`），便于跨多个 Query 复用同一个编译结果。`specialized_weight` 只是 `AutomatonWeight::new(field, self.regex.clone())`——`Regex` 在 FST 里本身就实现了 `Automaton` trait，所以与 DFA 走同一条路径。源码注释还提示通配符可用正则等价式表达。

### 三者共用的汇聚器：AutomatonWeight

`AutomatonWeight<A>` 泛型持有 `field`、`automaton: Arc<A>` 与 `json_path_bytes: Option<Box<[u8]>>`。`automaton_stream` 用 `term_dict.search(automaton).without_keys()` 建流，JSON 路径额外用 `ge(path)` 与 `lt(prefix_end(path))` 把枚举限制在该路径的 term 区间内。`scorer` 把每个匹配 term 的 postings 读进来、把 DocId 塞进同一个 `BitSet`，最后 `BitSetDocSet` + `ConstScorer` 给常数分。`get_match_term_infos` 是公开的辅助方法，可以在不读倒排的情况下枚举匹配 term——它存在的意义是让调用方能看到「模式展开成了哪些词」。

<figure class="wiki-viz" data-viz="tantivy-range-fuzzy-regex-flow" data-kind="flow-chart" data-title="RangeQuery 在 fast field 与 term dict 两条路径的分叉"></figure>

## 数据结构长什么样

### `RangeQuery` 与两个专用 Query 的关系

| 类型 | 持有 | 用途 |
|---|---|---|
| `RangeQuery` | `bounds: BoundsRange<Term>` | 通用入口，weight 时按字段类型分派 |
| `InvertedIndexRangeQuery` | `bounds` + `limit: Option<u64>` | 强制走倒排；`limit` 限制**枚举的 term 数**而非命中文档数 |
| `FastFieldRangeQuery` | `bounds` | 强制走 fast field；weight 总是返回 `FastFieldRangeWeight` |

`InvertedIndexRangeQuery::limit` 的注释特别澄清：它限制的是「经过多少个不同 term」，不限制命中文档数；且源码里这个 limit 只在 `quickwit` feature 下生效（`#[cfg(feature = "quickwit")]` 才 `term_stream_builder.limit(limit)`）。测试 `test_range_query_with_limit` 用 `limit(5)` 与跳过一个年份的数据，验证结果只覆盖到 1965。

### `RangeDocSet` 的自适应批大小

`RangeDocSet<T>` 持有 `value_range: RangeInclusive<T>`、`column: Column<T>`、`next_fetch_start`、`loaded_docs: VecCursor`、`last_seek_pos_opt`，以及一个关键旋钮 `fetch_horizon`。`DEFAULT_FETCH_HORIZON = 128`，`MAX_HORIZON = 100_000`。`fetch_block` 在加载的文档为空时循环：`fetch_horizon(h)` 扫一批，若没扫完就把 h 翻倍（上限 100000）再来——这是「先小批探路、发现是顺序扫描就指数放大批大小」的策略。源码注释解释了两种访问模式：全扫描可以加载大块；与 seek 交错时，大跳跃用小批、小跳跃可以按全扫描处理。

`is_last_seek_distance_large` 用「新 seek 与上次 seek 相距 ≥128」判定大跳跃，命中就 `reset_fetch_range()` 把 horizon 收回 128。`seek_danger` 则走完全不同的路径：它只在目标 DocId 上做一次点查 `column.values_for_doc(target).any(...)`，命中就把 target 放进 loaded_docs 并返回 `Found`，不命中返回 `SeekLowerBound(target + 1)`——避免了普通 `seek` 的向前扫描。测试 `seek_danger_matches_seek` 对每个 target 交叉验证这个下界永远不会跳过真正的最近命中。

### 自动机的三个包装层

| 层 | 类型 | 职责 |
|---|---|---|
| 编译 | `LevenshteinAutomatonBuilder` / `tantivy_fst::Regex` | 把距离或模式编译成可执行状态机 |
| 适配 | `DfaWrapper` | 把 `levenshtein_automata::DFA` 接到 FST 的 `Automaton` trait |
| 执行 | `AutomatonWeight<A>` | 在 FST 上搜索、读 postings、汇聚 BitSet、出常数分 |

三层分离让模糊与正则共用执行器：`FuzzyTermQuery` 产出 `DfaWrapper`，`RegexQuery` 产出 `Regex`，两者都塞进同一个 `AutomatonWeight`。`DfaWrapper` 的 `State = u32` 是 DFA 的状态编号，`SINK_STATE` 表示死状态——`can_match` 一旦为假，FST 遍历会剪掉整条前缀分支，这是自动机比逐 term 算编辑距离快的根本原因。

### 常数分的载体

`BitSetDocSet` 把 `BitSet` 包装成 `DocSet`（按位图顺序出 DocId），`ConstScorer` 再把它包成 `Scorer`（每篇文档返回 boost 值，默认 1.0）。`explain` 也只返回 `Explanation::new("RangeQuery", 1.0)` 或 `"AutomatonScorer"`。这说明三类查询在打分层完全不参与相关性计算——它们做的是集合选择，不是排序依据；若与 BM25 查询做布尔组合，只有 BM25 那一侧贡献分数差异。

### `VecCursor`：RangeDocSet 的已加载文档游标

`RangeDocSet` 不直接持有 `Vec<DocId>`，而是把它包在 `VecCursor { docs, current_pos }` 里。`current()` 取当前位置的 DocId，`next()` 先把游标加一再取，`get_cleared_data()` 在复用缓冲前先 `clear()` 并把位置归零——这个「清空后返回可变引用」的写法让 `fetch_horizon` 能直接把新一批 DocId 填进同一块内存，避免每批都分配新 `Vec`。`last_doc()` 与 `is_empty()` 则服务于跨批去重与循环终止：加载新批时若上一批末尾的 DocId 还在新批里，就把游标推进到它之后，保证 DocSet 单调递增、不重复出同一个 DocId。这个小小的游标结构是 `fetch_block` 能安全指数放大批大小的前提。

### JSON 路径过滤为什么用 `prefix_end`

`AutomatonWeight` 对 JSON term 的过滤不是「取出路径字段比较」，而是用 `term_dict.search(automaton).without_keys()` 之后再套一层字节区间：`ge(json_path_bytes)` 与 `lt(prefix_end(json_path_bytes))`。`prefix_end` 来自 phrase-prefix-query 模块，作用是给出「这个字节串的所有前缀扩展都小于它」的上界——于是落在 `[path, prefix_end(path))` 这个字典序区间里的 term，恰好都是该路径下的 term。这与 `RangeQuery` 用 `ge/gt/le/lt` 划区间是同一种「把语义约束转成 FST 字典序区间」的手法，区别只在前者约束路径字节、后者约束数值编码。

<figure class="wiki-viz" data-viz="tantivy-range-fuzzy-regex-tree" data-kind="tree-ops" data-title="模糊查询把编辑距离展开成自动机状态并枚举匹配 term"></figure>

## 怎么实现的

### 第一步：`RangeQuery::weight` 读 schema 选路

`weight` 先 `schema.get_field_entry(self.field()).field_type()`，若 `is_fast()` 且值类型合法就造 `FastFieldRangeWeight`；否则 JSON 直接报错、其余造 `InvertedIndexRangeWeight`。字段是否 fast 在 schema 声明时就定了（`FAST` 标志），所以要让范围查询走快路，建索引时必须给字段加上该标志——查询期无法补救。

### 第二步：倒排路径把边界变成 FST 区间扫描

`InvertedIndexRangeWeight::term_range` 用 `common::bounds::map_bound` 把 `Bound<Term>` 转成 `Bound<Vec<u8>>`，然后 `term_dict.range().without_keys()`，按 `Included/Excluded/Unbounded` 调 `ge/gt/le/lt`。`scorer` 里 `while term_range.advance()` 逐 term 取 `TermInfo`，`read_block_postings_from_terminfo(term_info, IndexRecordOption::Basic)` 读块式倒排，内层的 `docs()` 循环把每个 DocId 插进 bitset，`advance()` 推进到下一块。term 流耗尽后一次性构造 `BitSetDocSet` 与 `ConstScorer`。这是「upfront 物化」策略：scorer 建好时全部命中文档已在内存位图里。

### 第三步：fast field 路径先归一化边界

`FastFieldRangeWeight::scorer` 断言 term 类型与字段类型一致，再按类型分派。`search_on_u64_ff` 调 `bound_to_value_range` 把有界/无界/开闭统一成闭区间，空区间直接 `EmptyScorer`。全含且 `Cardinality::Full` 时短路到 `AllScorer`。其余构造 `RangeDocSet::new(value_range, column)` 并包 `ConstScorer`。注意 boost 的处理：全含且 boost≠1 时用 `ConstScorer::new(AllScorer::new(...), boost)` 包一层；boost=1 时直接返回裸 `AllScorer`。

### 第四步：数值类型的边界转换要跨类型

`search_on_json_numerical_field` 处理「用户给的类型与列实际类型不一致」的情况，例如用户给 i64 边界但列是 u64/f64。它用 `transform_inner` 在边界上做转换，负数对无符号列会变成 `Bound::Unbounded` 或「无命中」的 `Excluded(0)`；超出 i64 上限的 u64 值类似处理。`transform_from_f64_bounds` 对浮点边界做取整：小数下界向上取整、小数上界向下取整，因为「没有整数等于小数边界」，包含与否结果相同。测试 `test_json_fractional_range_bounds` 验证了 1.5..3.5 这类边界对所有开闭组合都返回同样的两个文档。

### 第五步：`RangeDocSet` 按批扫描列存

`RangeDocSet::new` 若区间与列值域无交集（`start > max_value` 或 `end < min_value`）就把 `next_fetch_start` 设成 `TERMINATED`，后续 advance 直接结束；否则 `reset_fetch_range()` + `fetch_block()` 预取第一批。`fetch_horizon(h)` 调 `column.get_docids_for_value_range(range, start..end, buffer)` 把命中 DocId 填进 `loaded_docs`，并跳过与上一批末尾重复的 DocId。`advance()` 优先从 `loaded_docs.next()` 取，取空了才 `fetch_block()`。`size_hint` 是 `num_docs / 10`，`cost` 是 `num_docs * 0.8`——注释解释这个偏高的估计是为了让 fast field 范围查询在交集里不被当作 driver，尽管它实际用 SIMD 扫描并不慢。

### 第六步：模糊查询的距离只允许三档

`FuzzyTermQuery::automaton` 的静态 `AUTOMATON_BUILDER` 是 `[[OnceCell<...>; 2]; 3]`，第一维 3 对应距离 0/1/2，第二维 2 对应 `transposition_cost_one` 真假。距离 ≥3 直接返回 `InvalidArgument`。`get_or_init` 让每个 `(distance, transposition)` 组合的构造器只构造一次，之后所有相同参数的查询共享。`new_prefix` 生成 prefix 查询，走 `build_prefix_dfa`——DFA 在词前缀匹配后进入接受态，不再要求后续字符匹配。

### 第七步：JSON term 只取文本，不取路径

`automaton()` 对 JSON term 有特殊处理：`if term_value.typ() == Type::Json`，先检查 `json_path_type` 是否为 `Str`（否则报错），再用 `std::str::from_utf8(serialized_value_bytes())` 取文本；普通 term 用 `as_str()`。构造出的 DFA 只匹配文本部分。`specialized_weight` 若 term 有 JSON 路径，用 `AutomatonWeight::new_for_json_path` 把路径字节一起传进去，执行时再按路径过滤。

### 第八步：`AutomatonWeight` 在 FST 上走状态机

`automaton_stream` 用 `term_dict.search(automaton).without_keys()`，JSON 路径用 `ge(path_bytes)` 与 `lt(prefix_end(path_bytes))` 限定区间。`scorer` 边 `advance()` 边收集 `TermInfo`，对每个 term 读 `Basic` postings 并把 DocId 塞进 bitset。这里没有 BM25：返回的 `ConstScorer` 给固定分数，所以模糊/正则查询与布尔组合时只影响命中集合，不影响排序。

### 第九步：正则的编译期错误在构造期暴露

`RegexQuery::from_pattern` 用 `Regex::new` 编译，失败返回 `InvalidArgument("RegexQueryError: unclosed group")` 之类。测试 `test_pattern_error` 用 `(foo` 验证这一点。把错误放在构造期而不是搜索期，意味着坏查询在 `search` 之前就被拒，不会在段内跑到一半才失败。

### 第十步：三类查询的「常数分」语义

范围、模糊、正则的共同点是 `ConstScorer`。当它们单独用于 `TopDocs::order_by_score` 时所有命中文档同分，顺序由 DocId 或收集器 tie-break 决定；当与 BM25 term 查询做 `BooleanQuery::intersection` 时，`Intersection::score` 把各子 scorer 分数相加，常数 1.0 只是给命中项加一个固定偏移，不改变 BM25 之间的相对顺序。理解这一点很重要：这些查询是**过滤器**，不是排序器。

<figure class="wiki-viz" data-viz="tantivy-range-fuzzy-regex-struct" data-kind="struct-layout" data-title="三类查询的核心结构与它们共享的 AutomatonWeight 执行器"></figure>

## 一次操作里数据怎么变

以 `year` 是 `INDEXED | FAST` 的 u64 字段、查 `[1960, 1970)` 为例。

| 步 | 动作 | 数据形态 |
|---|---|---|
| 1 | `RangeQuery::weight` | 读到 `is_fast() = true`，造 `FastFieldRangeWeight(bounds)` |
| 2 | `scorer` 读列 | 取 `Column<u64>`，`bound_to_value_range` 归一成 `1960..=1969` |
| 3 | 短路检查 | 列最小 1950 < 1960，不全含，继续 |
| 4 | `RangeDocSet::new` | 区间与值域有交集，`next_fetch_start = 0`，`horizon = 128` |
| 5 | `fetch_block` | 扫 `[0,128)`，把值在区间的 DocId 填进 `loaded_docs` |
| 6 | `advance` | 从 `loaded_docs` 逐个出 DocId，空了再取下一批，批大小翻倍 |
| 7 | `seek_danger(500)` | 直接 `values_for_doc(500)` 点查，命中返回 `Found`、不命中给下界 501 |
| 8 | 收集器 | `ConstScorer` 给每篇文档 1.0 分 |

对比倒排路径：同样查询若字段只 `INDEXED` 没有 `FAST`，`term_range` 会在 FST 上从 1960 扫到 1969，每读一个 term 就解码它整条倒排把 DocId 塞进 bitset——term 数量决定成本。这就是 schema 里 `FAST` 标志的价值：同一语义的查询，一条路按值域扫列（O(文档数/批)），一条路按 term 数读倒排（O(区间内 term 数 × 各倒排长度)）。

模糊查询的例子：查 `Diary`、距离 1、`transposition_cost_one = true`。`automaton()` 取 `AUTOMATON_BUILDER[1][1]` 的构造器，懒加载后 `build_dfa("Diary")` 得到一个 DFA；`AutomatonWeight::automaton_stream` 用 `term_dict.search(&dfa_wrapper)` 在 FST 上遍历，自动剪掉不可能到达接受态的分支，匹配的 term（如 `diary`、`Diary`、`diaries` 是否在距离内取决于 DFA）逐个读倒排塞进 bitset。整个过程中没有对每篇文档算编辑距离——匹配只在 term 层面发生，文档只是「含匹配 term」的集合成员。

### 从倒排路径看一次范围查询的内存形态

同一批命中文档在两条路径上的物化方式完全不同。倒排路径先把 FST 区间里的 term 全部枚举出来，每个 term 对应一条压缩倒排；`scorer` 逐条解压、把 DocId 插入同一个 `BitSet`。此时内存里同时存在「term 流迭代器 + 当前解压块 + 全局 bitset」三份数据，且 bitset 的构建是一次性的——scorer 建好后 term 流就被丢弃，只剩 bitset。fast field 路径则没有 term 概念，内存里只有「列引用 + 当前加载批（`loaded_docs`）+ `next_fetch_start`」，批与批之间复用同一块 `Vec` 缓冲。`seek_danger` 命中时还会临时把单个 target 放进 `loaded_docs` 并设 `next_fetch_start = target + 1`，让后续 advance 从它之后继续——这是「点查后无缝续扫」的关键状态转换。

### 常数分在收集器里的实际表现

单独执行 `searcher.search(&range_query, &TopDocs::with_limit(10).order_by_score())` 时，所有命中文档的分数都是 1.0（或 boost 值），TopDocs 的稳定性决定了返回哪十篇——顺序没有语义意义。真正有意义的是组合：把范围查询与 BM25 的 `TermQuery` 放进 `BooleanQuery::intersection`，`Intersection::score` 把两者的分数相加，范围查询贡献固定的 1.0 偏移，BM25 部分决定相对顺序。换句话说，这三类查询在查询 DSL 里应当被当作 **where 条件**而不是 **order by 依据**；把它们当排序器用会得到「结果都对但顺序看不懂」的困惑。测试 `verify_regex_query` 里 `assert_nearly_equals!(1.0, score)` 正是把这个常数分契约固化了下来。

## 关键取舍

**fast field vs 倒排。** fast field 按 DocId 顺序扫列，能 SIMD、能自适应批大小，但需要额外列存空间且只支持有限类型；倒排路径对所有 indexed 字段可用，但要先枚举 term 再读每条倒排，区间内 term 多时昂贵。`RangeQuery::weight` 把这个选择绑定在 schema 上，查询期不改。

**upfront bitset vs 惰性游标。** 自动机与倒排范围都在 scorer 构造时把所有命中文档物化进 `BitSet`，简单可靠、常数分场景够用；代价是内存与首次延迟。`RangeDocSet` 走的是另一条路：按批惰性加载、自适应 horizon，适合大范围扫描但实现复杂得多。

**自动机枚举 vs 逐 term 比较。** DFA 在 FST 上共享前缀路径、`can_match` 剪枝，比「遍历全部 term 逐个算 Levenshtein」快得多；代价是距离只支持 0/1/2，且构造器要按 `(distance, transposition)` 缓存。这是明确的能力边界，不是实现偷懒。

**开区间归一成闭区间。** `bound_to_value_range` 用 ±1 把开边界折叠进闭区间，让下游只处理 `RangeInclusive`；代价是要处理 `checked_add/sub` 溢出与浮点取整这些边角，源码里专门有 `transform_from_f64_bounds` 与两个回归测试。

**常数分 vs BM25。** 三类查询不做相关性排序，换成常数分与简单实现；代价是单独使用时 TopDocs 的顺序没有语义意义。把它们当过滤器与 BM25 组合才是设计用途。

## 边界与常见误解

**误解一：以为 `limit` 限制命中文档数。** `InvertedIndexRangeQuery::limit` 限制的是枚举的 **term 数**，而且只在 `quickwit` feature 下生效。

**误解二：以为范围查询总能走 fast field。** 只有字段声明了 `FAST` 且值类型在 `maps_to_u64_fastfield` 白名单（或 IP/Str/Bytes/JSON 的专门分支）才行；JSON 字段若不是 fast 直接报错。

**误解三：以为编辑距离可以设成任意值。** `AUTOMATON_BUILDER` 只有 3 档（0/1/2），距离 ≥3 返回 `InvalidArgument`。

**误解四：以为 `transposition_cost_one` 与距离无关。** 它是构造器的第二维，决定相邻字符互换算 1 还是 2 次编辑；同一距离下两种构建的 DFA 不同。

**误解五：以为模糊/正则查询会给更相关的文档更高分。** 它们返回 `ConstScorer`，所有命中文档同分；相关性只能由组合里的 BM25 子句提供。

**误解六：以为 `RangeDocSet` 一次加载全部命中文档。** 它按 `fetch_horizon` 分批加载，初始 128，顺序扫描时指数放大到上限 100000，遇到大跳跃 seek 又收回 128。

**误解七：以为 `seek_danger` 会向前扫描找下一个命中。** 它只点查目标 DocId，命中返回 `Found`，不命中给 `target+1` 下界，刻意避开扫描开销。

**误解八：以为 JSON term 的模糊匹配会连路径一起做编辑距离。** 不会，`automaton()` 只取文本部分；路径过滤发生在 `new_for_json_path` 传入的字节区间上。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/query/range_query/range_query.rs` | `RangeQuery` | 通用入口与 fast/倒排分派 |
| `src/query/range_query/range_query.rs` | `InvertedIndexRangeWeight` | term 区间枚举与 upfront bitset |
| `src/query/range_query/range_query_fastfield.rs` | `FastFieldRangeWeight` | 按类型分派的 fast field 扫描 |
| `src/query/range_query/range_query_fastfield.rs` | `search_on_u64_ff` | 空集/全含短路与 RangeDocSet 构造 |
| `src/query/range_query/fast_field_range_doc_set.rs` | `RangeDocSet` | 自适应批大小与 seek_danger 点查 |
| `src/query/fuzzy_query.rs` | `FuzzyTermQuery` | 距离三档与 DFA 构造 |
| `src/query/fuzzy_query.rs` | `DfaWrapper` | DFA 到 FST Automaton 的适配 |
| `src/query/regex_query.rs` | `RegexQuery` | 正则编译与 Arc 复用 |
| `src/query/automaton_weight.rs` | `AutomatonWeight` | 自动机枚举 term 与 bitset 汇聚 |

## 参考

- [tantivy 源码：range_query.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/query/range_query/range_query.rs)：范围查询的 fast field 与倒排两条路径。
- [tantivy 源码：fuzzy_query.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/query/fuzzy_query.rs)：Levenshtein 自动机与三档距离。
- [tantivy 源码：automaton_weight.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/query/automaton_weight.rs)：自动机查询的共用执行器。
- [Levenshtein 自动机原理（Wikipedia）](https://en.wikipedia.org/wiki/Levenshtein_automaton)：编辑距离如何编译成有限状态机。

## 与主核 / AI 的关系

主核 `engine/db/` 的索引扫描与 tantivy 这三类查询都在回答「怎样把一个谓词变成候选集合」，但一个是按 B-tree 区间与位图索引，一个是按 FST 自动机与列存扫描。

1. **能力开关写在声明层。** `FAST` 标志决定范围查询走哪条路，查询期无法补救；AI 检索系统设计混合字段时，也应在 schema 里显式声明哪些列可范围扫描、哪些只可精确查。
2. **把模式编译成状态机再执行。** 模糊与正则不在文档上跑模式，而是先编译 DFA 词层面枚举 term——这是「把昂贵计算前移到可共享的结构上」的通用套路。
3. **短路优先于扫描。** 空集、全含两个短路让很多范围查询连列都不用扫；写查询执行器时应先判边界与列的 min/max，再决定要不要真正扫描。
4. **自适应批大小要对访问模式敏感。** `RangeDocSet` 用 seek 距离决定放大还是收回 horizon，这是「同一结构服务顺序扫描与随机跳转两种负载」的实用折中。
5. **区分过滤器与排序器。** 三类查询返回常数分，语义是集合选择；给 agent 设计查询 DSL 时，明确哪些子句只过滤、哪些贡献相关性，能避免「为什么加了正则后分数全一样」这类困惑。
