---
project: milvus
feature: fulltext-phrase-bool
title: 全文短语与布尔查询的执行
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/exec/expression/UnaryExpr.cpp
    symbols: [PhyUnaryRangeFilterExpr, ExecTextMatch, PhraseMatch, min_should_match, max_edit_distance, ExprCacheHelper]
  - path: internal/core/src/index/scalar/text/TextIndexReader.cpp
    symbols: [TextIndexReader, MatchQuery, PhraseMatchQuery, FuzzyMatchQuery, Validity]
  - path: internal/core/thirdparty/tantivy/tantivy-binding/src/index_reader_text.rs
    symbols: [tokenize_terms, match_query, match_query_with_minimum, fuzzy_match_query, phrase_match_query, PhraseQuery]
  - path: internal/core/thirdparty/tantivy/tantivy-binding/src/direct_bitset_collector.rs
    symbols: [DirectBitsetCollector, collect_segment, read_postings, batch_set]
  - path: internal/core/src/exec/expression/LogicalBinaryExpr.cpp
    symbols: [PhyLogicalBinaryExpr, Eval, LogicalElementFunc]
  - path: internal/core/src/exec/expression/LogicalBinaryExpr.h
    symbols: [LogicalOpType, LogicalElementFunc]
  - path: internal/core/src/exec/expression/MatchExpr.cpp
    symbols: [MatchSingleRow, MatchType, TargetBitmapView, valid_bitset]
  - path: internal/core/src/index/contracts/query/ITextMatchReader.h
    symbols: [ITextMatchReader, PhraseMatchQuery]
---

# 全文短语与布尔查询的执行

## 先讲个场景

文章集合的正文列开启了分析器，用户输入两个查询。第一个是「向量 AND 数据库」这样的布尔组合——凡正文里同时出现两个词的文章都要命中，只出现一个的不要。第二个是短语查询 `phrase_match(body, "向量数据库", 1)`——只有「向量」「数据库」两个词按这个顺序紧挨着（最多允许 1 个词的位移偏差）出现才算命中，中间夹了别的词或顺序颠倒都不算。

两者看着都是「在文本里找词」，执行路径却完全不同。布尔组合交给逻辑表达式节点：每个子树先算出自己的命中位图，AND 就是两张位图按位与、OR 就是按位或。短语查询则要走文本索引 reader：先用分析器把查询串切成带位置的词项，再交给 Tantivy 的 `PhraseQuery` 做位置校验——它查的不只是「词在不在」，还有「词在第几个位置、相邻词的位置差是否符合 slop」。这两条路径最后都收敛成一张命中行位图，喂给后续的距离计算或直接作为查询结果返回。这一页按 `UnaryExpr.cpp`、`TextIndexReader.cpp`、Tantivy binding 与 `LogicalBinaryExpr.cpp` 的真实代码，把「短语位移校验」和「布尔集合运算」两条执行路径逐段还原。

<figure class="wiki-viz" data-viz="milvus-fulltext-bool-tree" data-kind="tree-ops" data-title="布尔表达式树的求值下切路径：与走小集合、或走大集合"></figure>

## 一句话职责

全文短语与布尔查询把文本谓词变成行级命中位图：`text_match` / `phrase_match` / `text_match_fuzzy` 经 `PhyUnaryRangeFilterExpr::ExecTextMatch` 调 `TextIndexReader` 的对应 reader，再由 Tantivy binding 把查询切成词项、构造 `BooleanQuery` 或 `PhraseQuery`、用 `DirectBitsetCollector` 直接置位；AND/OR 组合则由 `PhyLogicalBinaryExpr::Eval` 用 `LogicalElementFunc` 对两张位图做按位与/或，得到最终命中集。

## 机制是什么

### 三条文本算子一条入口

文本匹配不是一种算子，而是三种：`TextMatch`（词项或运算，带 `min_should_match`）、`PhraseMatch`（位置敏感，带 slop）、`TextMatchFuzzy`（编辑距离，带 `max_edit_distance`）。它们在 C++ 侧共用 `ExecTextMatch` 这一个入口：先取出查询串，按算子类从 `extra_values_` 读参数——短语的第一 extra value 是 slop，文本匹配的第一 extra value 是 `min_should_match`，模糊匹配的第一 extra value 是编辑距离。参数校验在这里再做一遍，即便 parser 已经检查过，因为计划可能来自老版本 proto 或裸构造。

slop 的合法区间是 `[0, UINT32_MAX]`，越界抛 `InvalidParameter`；编辑距离只允许 0/1/2，因为 Tantivy 的模糊自动机只支持这三档，注释里还提醒 256 会被 `as u8` 截断成 0，把模糊查询悄悄变成精确查询，所以 binding 侧也拦了一道。

### reader 抽象与位图收集

`TextIndexReader` 实现了 `ITextMatchReader` 接口。`PhraseMatchQuery(query, slop)` 建一张长度等于存储计数的 `TargetBitmap`，调 `storage->engine_->phrase_match_query(...)` 把结果写进去。`DirectBitsetCollector` 是关键的收集器：它不走 Tantivy 默认的打分收集路径，而是直接对每个词项 `read_postings` 拿到倒排链，用 4096 大小的缓冲批量读 doc id，`batch_set` 到位图里。`requires_scoring()` 返回 false——文本匹配只要命中/不命中，不需要 BM25 分数。

这条设计让文本命中的结果是纯位图，能和标量过滤位图、删除位图直接用同一套逻辑运算组合——这正是布尔查询能跨算子的前提。

### 布尔组合是位图运算，不是二次扫描

`PhyLogicalBinaryExpr::Eval` 先递归算左右子树，各自得到一张 `ColumnVector`（命中位图 + valid 位图）。它把两张命中位图包成 `TargetBitmapView`，按 `OpType::And` 或 `OpType::Or` 调 `LogicalElementFunc`：And 走 `inplace_and`、Or 走 `inplace_or`。valid 位图则用 Or 合并——任一子表达式有值就算有效。结果复用左子树的 vector 落地。

值得留意的是「短路」没有在这里做：左右子树都会完整求值。真正的代价优化发生在上层——`ConjunctExpr` 一类节点按代价重排、把最便宜的子树放前面，或两阶段搜索先用过滤算 valid_count 再决定是否跑距离计算（这是 f47 谓词下推那篇的范围）。这里只保证位图运算语义正确。

### 元素级匹配：数组列的逐元素计数

`MatchExpr.cpp` 处理的是另一类问题：数组列的 `array_contains_any/all` 这类匹配。它按 64 位字块读位图，`MatchAll` 要求每个字块全 1（空行真值成立），`MatchAny` 见到非 0 就返回真，`MatchLeast`/`MatchMost`/`MatchExact` 用 `__builtin_popcountll` 累计数、与阈值比较。UNKNOWN 元素（valid 位为 0）按 miss 处理——`m &= valid_bitset.read(pos, n)` 把它们清掉。这一路径与文本匹配并行存在，服务于数组列的成员匹配语义。

## 数据结构长什么样

### 带位置的词项：tokenize_terms

Tantivy binding 的 `tokenize_terms` 用字段的分析器切查询串，收集 `(token.position, Term)` 二元组的向量。位置是分析器给出的词序下标，短语校验靠它判断相邻关系。它用克隆的 tokenizer 保证线程安全，并注明这是唯一切查询词的地方。查询词与建索引时的词必须来自同一套分析器，否则位置与词项都对不上——这也是换分析器必须重建索引的执行层原因。

### PhraseQuery 与 slop

`phrase_match_query` 拿到带位置的词项后，若词项数 ≤1 就退回 `match_query`（Tantivy 在这种情况下会 panic），否则构造 `PhraseQuery::new_with_offset_and_slop(terms_with_offset, slop)` 搜索。slop 衡量的是「词项实际位置与期望连续位置的偏差总和」：slop=0 要求严格相邻顺序，slop=1 允许一个词的位移偏差。它校验的是序列结构，不是简单的共现。

### match_query 的两条构造路径

`match_query` 把词项收集成 `Vec<Term>`，用 `BooleanQuery::new_multiterms_query` 构造多词 OR 查询，再用 `DirectBitsetCollector` 收集命中。`match_query_with_minimum` 则把每个词项包成 `Occur::Should` 的 `TermQuery`，用 `BooleanQuery::with_minimum_required_clauses(subqueries, max(1, min_should_match))` 要求至少命中若干词。`min_should_match` 从执行层传下来（默认 1），实现「至少匹配 N 个词」的语义。

### 文本结果缓存的可见性边界

`ExecTextMatch` 用 `ExprCacheHelper::GetOrCompute` 缓存整段位图。注释点明一个关键边界：增长段的文本索引可见性可能在 commit/reload 后变化而 `active_count_` 不变，所以**只有 sealed 段的结果可以跨请求缓存**；缓存段参数为 `segment_->type() == SegmentType::Sealed ? segment_ : nullptr`，null 段跳过读写。缓存计算里还把命中位图裁到 `covered`（索引覆盖行数），对未覆盖的尾部追加空位图，再用 `null_reader_->IsNotNull()` 得到有效位图——缓存里同时存命中与有效两张位图。

### 位图视图与原地运算

`LogicalElementFunc` 接收的不是整张位图对象，而是 `TargetBitmapView`——对原始字节的只读/可写视图，带 policy 类型与位宽。And/Or 运算在这个视图上原地做（`inplace_and` / `inplace_or`），不分配新位图。注释里保留了最初的逐位循环版本作为文档：当时是 `left[i] &= right[i]` 逐位处理，现在换成按机器字批量运算。这个替换是纯性能优化——语义不变，但让「与/或/异或/差」四种运算共用一套模板，代价是视图的边界对齐要靠 `size` 参数显式传入。

### 缓存键与表达式身份

`ExprCacheHelper::GetOrCompute` 用 `ToString()` 作为缓存键，这要求表达式的字符串化是稳定的——同一谓词每次生成同样的键。`Expr.h` 的注释还强调子表达式结果缓存不能跨查询复用，每个 query 有自己的位图快照。这个设计把缓存边界卡在「段 × 表达式 × 快照」三元组上：段决定可见性是否稳定、表达式决定语义、快照决定时间点，三者任一变化都不复用。

<figure class="wiki-viz" data-viz="milvus-fulltext-phrase-trace" data-kind="trace-path" data-title="短语位移校验的一次轨迹：候选行内逐词查位置差，差符才命中"></figure>

## 怎么实现的

### 第一步：parser 把文本函数翻译成表达式节点

查询串里的 `text_match` / `phrase_match` / `text_match_fuzzy` 在 `parser_visitor.go` 里由专门的 visitor 处理。它们先解析字段名（要求该字段启用 text match），把查询串与可选参数放进表达式节点：查询串进 `val_`，slop / `min_should_match` / `max_edit_distance` 进 `extra_values_`。规划期就检查字段是否有 match 能力，没有就直接拒绝，不会下发一个执行期必然失败的计划。

### 第二步：C++ 侧选择文本索引路径

`IndexPathSelection` 根据 reader 能力（`caps.text_match`）决定走文本索引还是原始数据。相关索引存在时选 `TextMatch` 执行路径，选不上就 `ClearSelectedIndex()` 并落到 `ExprExecPath::RawData`——原始数据路径对文本做逐行扫描，代价高但语义兜底。选路发生在表达式构造期，不在每行上判断。

### 第三步：ExecTextMatch 取参数并校验

执行时 `ExecTextMatch` 先惰性初始化 `value_arg_`，取出查询串。然后按 op_type 读参数：`PhraseMatch` 读 slop 并校验 `[0, UINT32_MAX]`（老的 proto 可能没有这个字段，缺省 0）；`TextMatch` 读 `min_should_match`（缺省 1）；`TextMatchFuzzy` 读编辑距离并校验 `[0,2]`。任何非法值抛 `InvalidParameter` 错误，随 CStatus 返回给调用方。

### 第四步：缓存查询，只有 sealed 段命中

`ExprCacheHelper::GetOrCompute` 用表达式的 `ToString()` 做缓存键，传入 sealed 段指针（增长段为 null）、快照、active_count 与计算闭包。缓存命中就直接拿两张位图；未命中才真正调 reader。这个设计让同一条文本谓词在多个 query 之间复用整段位图，同时通过段类型判断避开可见性变化的坑。

### 第五步：reader 把查询交给 Tantivy engine

计算闭包里先断言 text reader 与 null reader 都存在，然后按 op_type 分派：`TextMatch` 调 `text_reader_->MatchQuery(query, min_should_match)`；`PhraseMatch` 调 `PhraseMatchQuery(query, slop)`；`TextMatchFuzzy` 调 `FuzzyMatchQuery(query, max_edit_distance)`。`TextIndexReader` 各方法都先建一张 `TargetBitmap(count_)`，把 engine 的结果写进去返回。

### 第六步：Tantivy 切词并构造查询

Rust binding 侧，`match_query` 与 `phrase_match_query` 都先 `tokenize_terms(q)`。`match_query` 用多词 OR 查询加 `DirectBitsetCollector`；`phrase_match_query` 词项 ≤1 退回 `match_query`，否则构造 `PhraseQuery::new_with_offset_and_slop`；`fuzzy_match_query` 对编辑距离 0 走普通 match（省掉自动机构造），1/2 时对每个词项建 `FuzzyTermQuery` 再用 `BooleanQuery::union` 组合。`match_query_with_minimum` 用 `with_minimum_required_clauses` 实现 N-of-M。

### 第七步：DirectBitsetCollector 批量置位

collector 对每个词项取倒排链 (`read_postings`)，在 4096 个 doc id 的缓冲里循环读满一批、`batch_set` 到位图，直到 `TERMINATED`。它完全跳过打分与文档收集，直接把命中 doc id 写成位图。doc id 与行号一一对应（sealed 段保证 doc id < 位图大小），所以出来的位图可以直接当行命中集用。

### 第八步：裁剪与有效性对齐

回到 `ExecTextMatch`，计算出的命中位图被裁到 `selected_covered_row_end_`，若覆盖行数小于 `active_count_`，尾部追加空位图补齐；同时从 null reader 取 `IsNotNull()` 得到有效位图并做同样的裁剪与补齐。两张位图一起进缓存。执行时按批取 `current_data_global_pos_` 到 `current_data_global_pos_ + real_batch_size` 的切片返回，或在执行整段且缓存独占时直接 move 出来省一次拷贝。

### 第九步：布尔组合的位图按位运算

当查询里用 AND/OR 连接多个谓词，`PhyLogicalBinaryExpr::Eval` 递归求值每个子树。它断言恰好两个输入，各自求得 `ColumnVector`，包成 `TargetBitmapView`。按 `OpType::And` / `Or` 选 `LogicalElementFunc<And>` / `<Or>`，模板实例化成 `inplace_and` / `inplace_or`，对命中位图做原地的按位运算；有效位图统一用 Or 合并。结果复用左 vector 返回。Xor/Minus 在枚举里预留但这里只支持 And/Or，其他值抛 `unsupported logical operator`。

### 第十步：数组列的逐元素匹配

若谓词是数组列的成员匹配，走 `MatchSingleRow`：按 64 位字块读 match 与 valid 位图，`MatchAll` 要求每块全 1（空行真值成立），`MatchAny` 见非 0 即真，`MatchLeast` 累加 popcount 达阈值即真，`MatchMost`/`MatchExact` 累加超过阈值即假。UNKNOWN 元素按 miss 处理。模板参数 `all_valid` 让已知全有效的列跳过 valid 位图读取，省一遍内存访问。

### 第十一步：命中集交给下游

文本匹配与布尔运算产出的位图进入 `FilterBitsNode` 或搜索流程：条件查询直接把命中行取回；向量搜索则把位图转成 `BitsetView` 传给 Knowhere，ANN 索引扫描时跳过被过滤的行。两阶段搜索里，过滤可以单独先跑（FilterOnly）返回 valid_count，再决定是否执行距离计算。这就是「命中行再按词频排序或做向量检索」的衔接点——文本层只负责给出行集合，排序交给打分/向量层。

<figure class="wiki-viz" data-viz="milvus-fulltext-op-matrix" data-kind="matrix-grid" data-title="布尔连词与结果集运算的对应格：与交、或并、非差各一格"></figure>

## 一次操作里数据怎么变

看两个具体例子。

**布尔组合**：查询 `text_match(body, "向量") AND text_match(body, "数据库")`。左子树用 `match_query` 切出「向量」一个词项，倒排链给出命中文档 `{1, 3, 5, 7}` → 位图 `10101010`（示意）；右子树切出「数据库」，命中 `{3, 4, 7}` → `00111010`。`LogicalElementFunc<And>` 做 `inplace_and`，得 `{3, 7}` → `00100010`。这两张位图都是 4096 批量从倒排链置位的，And 是一次按字的位运算，不重新扫文本。若查询改成 OR，`inplace_or` 得 `{1, 3, 4, 5, 7}`。

**短语查询**：`phrase_match(body, "向量 数据库", 1)`。分析器把查询串切成两个带位置的词项 `(pos=0, "向量")`、`(pos=1, "数据库")`。候选行 R1 的文本切成 `["向量","数据库","系统"]`，位置 0 与 1 相邻且顺序一致，位置差 0 ≤ slop=1 → 命中。行 R2 切成 `["向量","检索","数据库"]`，两词实测位置 0 与 2，偏差 1（把「检索」挤掉才能连续），若 slop=1 恰好允许一个位移则命中，slop=0 则不命中。行 R3 切成 `["数据库","向量"]`，顺序反了，位置校验失败，不管 slop 多大都不命中。这就是短语比单字严在哪：它逐词比对位置差，差符才放行。

**缓存效果**：同一条 `text_match(body,"向量")` 在 10 个 query 里重复出现，第一次 sealed 段算完整位图并缓存，后 9 次直接按批切切片返回，不再读倒排链。而增长段因为可见性可能变，每次都重算——这是正确优先于缓存命中的取舍。

**fuzzy 边界**：`text_match_fuzzy(body, "向量", 2)` 对每个词项建编辑距离 2 的 `FuzzyTermQuery` 再 OR；若距离写成 3，执行层与 binding 双重校验都会抛错；若写成 0，则走普通 `match_query` 而非构造 Levenshtein 自动机。

**带 min_should_match 的变体**：查询 `text_match(body, "向量 数据库 系统", minimum_should_match=2)` 走的是 `match_query_with_minimum`：每个词项包成 `Occur::Should` 的 `TermQuery`，用 `BooleanQuery::with_minimum_required_clauses` 要求至少命中两个词。一行文本若只出现「向量」一个词不会命中，出现「向量」和「系统」两个词就命中，三个词都出现也命中。它和短语查询的差别在于这里不关心词的位置与顺序——「系统…向量」照样算两个词命中，而 `phrase_match` 会拒绝顺序颠倒。

**valid 位图的合并**：布尔组合里除了命中位图，还有 valid 位图表示「该行的子表达式是否有定义」。`PhyLogicalBinaryExpr::Eval` 对命中位图按 And 运算、对 valid 位图按 Or 运算。举例：左子表达式在第 3 行命中但 valid=0（值未知），右子表达式在第 3 行不命中但 valid=1。And 结果是命中=0、valid=1——这一行被判为不命中，但「判断有效」。这种区分让上层能知道「这一行没命中」与「这一行无法判断」的差别，是三值逻辑在位图上的落地。

## 关键取舍

**直接置位而非打分收集。** `DirectBitsetCollector` 跳过 Tantivy 的 score 与文档收集，直接读倒排链置位。收益是文本命中与标量位图同构、可位运算组合；代价是拿不到词频/相关性分数，全文相关性排序要靠 BM25 函数字段或 separate 的打分路径。

**slop 位置校验而非共现。** `PhraseQuery` 校验词项位置与 slop，保证短语结构。收益是「向量数据库」不会被「向量…数据库」误命中；代价是要存位置信息、索引更大，且分析器必须与建索时一致。

**sealed 段才缓存。** 增长段可见性可能变，缓存会读到过期位图。收益是缓存不会返回错误结果；代价是增长段反复付倒排链读取成本。

**布尔不短路。** 左右子树都完整求值。收益是实现简单、位图运算规整；代价是把短路优化留给上层的代价重排和两阶段搜索。

**元素匹配按 64 位字块。** `MatchSingleRow` 用 `__builtin_popcountll` 按字统计，比逐位快。收益是数组列成员匹配高效；代价是 `all_valid` 与 NULL 语义要在模板分支里分别处理。

**参数双重校验。** parser 与执行层都校验 slop/编辑距离。收益是裸 proto、老版本计划也安全；代价是同一规则写两遍，必须保持一致。

## 边界与常见误解

**误解一：text_match 和 phrase_match 的执行路径相同。** 不同。前者是 `BooleanQuery` 多词 OR 加 `DirectBitsetCollector` 置位；后者是 `PhraseQuery` 加位置/slop 校验。只有词项数 ≤1 时 phrase 才退回 match。

**误解二：slop 越大越容易命中任何排列。** 不是。slop 衡量位置偏差，不翻转顺序；「数据库 向量」的顺序反了，slop 再大也不命中。

**误解三：文本查询会产生相关性分数并据此排序。** 这条路径不产生分数——`requires_scoring()` 返回 false，collector 只置位。相关性排序要走 BM25 函数字段或函数打分路径（f51 提到 `CreateSearchScorers`），不是文本谓词本身。

**误解四：增长段的文本命中结果也能跨请求缓存。** 不行。`ExecTextMatch` 只对 sealed 段传缓存段指针；增长段传 nullptr，跳过缓存读写，因为 commit/reload 会让可见性变化而 active_count 不变。

**误解五：布尔组合会短路，只算必要的子树。** 不会。`PhyLogicalBinaryExpr::Eval` 左右子树都完整求值再按位运算；代价优化在上层的重排与两阶段搜索里。

**误解六：`min_should_match=0` 表示无需命中任何词。** 不是。`match_query_with_minimum` 用 `max(1, min_should_match)`，最小值被钳到 1。

**误解七：全文匹配可以直接在普通 VARCHAR 列上用。** 不行。字段必须启用分析器与 text match（`IsTextMatchEnabled`），parser 与建集校验都会拒绝未启用的字段；查询路径要求 reader 具备 `caps.text_match`，否则落到原始数据逐行扫描。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/core/src/exec/expression/UnaryExpr.cpp` | `ExecTextMatch` / `ExprCacheHelper` | 参数校验、sealed 段缓存与三种算子分派 |
| `internal/core/src/index/scalar/text/TextIndexReader.cpp` | `MatchQuery` / `PhraseMatchQuery` | reader 抽象：建位图并调 Tantivy engine |
| `internal/core/thirdparty/tantivy/tantivy-binding/src/index_reader_text.rs` | `tokenize_terms` / `phrase_match_query` | 切词、PhraseQuery 构造与 N-of-M |
| `internal/core/thirdparty/tantivy/tantivy-binding/src/direct_bitset_collector.rs` | `DirectBitsetCollector` | 读倒排链批量置位、跳过打分 |
| `internal/core/src/exec/expression/LogicalBinaryExpr.cpp` | `PhyLogicalBinaryExpr::Eval` | 布尔组合的位图按位与/或 |
| `internal/core/src/exec/expression/MatchExpr.cpp` | `MatchSingleRow` | 数组列逐元素匹配与 NULL 处理 |

## 参考

- [Milvus 源码：UnaryExpr.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/exec/expression/UnaryExpr.cpp)：文本算子的入口、参数校验与缓存。
- [Milvus 源码：index_reader_text.rs](https://github.com/milvus-io/milvus/blob/master/internal/core/thirdparty/tantivy/tantivy-binding/src/index_reader_text.rs)：Tantivy 词项切分、短语与模糊查询构造。
- [Milvus 文档：全文搜索](https://milvus.io/docs/full-text-search.md)：用户侧 text_match / phrase_match 的用法与参数。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）若接入全文检索，Milvus 的实现给出五条经验：

1. **把不同检索形态收敛到同一种中间表示。** 文本、数组、标量过滤都产出命中位图，才能用一套位运算组合。给 agent 设计多源过滤时，也应先把各源结果归一成同一结构。
2. **位置敏感查询要让索引保留位置。** 短语与共现的区别全靠位置信息；想支持「按顺序出现」就得在建索时存偏移，事后补不出来。
3. **缓存要绑定数据可见性。** sealed 段能缓存、增长段不能，这个判断来自可见性是否会无声变化。任何缓存策略都要先问「底层不变时结果会不会偷偷变」。
4. **热路径跳过不必要的工作。** `DirectBitsetCollector` 不要打分、fuzzy=0 走普通 match，都是「用更便宜的等价路径」的实例。
5. **参数在多层校验。** parser 与执行层双校验 slop/编辑距离，能兜住老计划与裸 proto；代价是规则要两处一致，适合用共享常量或生成代码约束。
