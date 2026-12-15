---
project: tantivy
feature: boolean-block-wand
title: 布尔查询的块交集与 WAND 跳读：A AND B 为什么不用逐文档对齐
page_type: feature
schema_version: 2
refs:
  - path: src/query/boolean_query/boolean_query.rs
    symbols: [BooleanQuery, new, with_minimum_required_clauses, weight, intersection, union]
  - path: src/query/boolean_query/boolean_weight.rs
    symbols: [BooleanWeight, with_minimum_number_should_match, complex_scorer, create_aligned_scorers_for_intersection, for_each_pruning, SpecializedScorer]
  - path: src/query/boolean_query/occur_weights.rs
    symbols: [OccurWeights, push, promote_should_to_must, get]
  - path: src/query/boolean_query/block_wand_intersection.rs
    symbols: [block_wand_intersection, size_hint, block_max_score, seek_block, last_doc_in_block, secondary_suffix_block_max]
  - path: src/query/intersection.rs
    symbols: [Intersection, intersect_scorers, go_to_first_doc, seek_from_candidate, count_including_deleted_dense, and_blocks_and_return_is_empty]
  - path: src/postings/block_search.rs
    symbols: [kary_search, search_block]
  - path: src/query/score_combiner.rs
    symbols: [ScoreCombiner, SUPPORTS_BLOCK_WAND, SumCombiner, DisjunctionMaxCombiner]
  - path: src/docset.rs
    symbols: [BLOCK_NUM_TINYBITSETS, BLOCK_WINDOW, fill_bitset_block]
---

# 布尔查询的块交集与 WAND 跳读：A AND B 为什么不用逐文档对齐

## 先讲个场景

你在搜索框里输入 `rust AND tokio`，索引里有三百万篇文档。`rust` 出现在六十万篇里，`tokio` 出现在三万篇里。最直觉的实现是「两个游标都从 0 开始，谁落后就把谁往前推，直到两者相等」——这就是经典的倒排交集。它能正确工作，但有个隐藏成本：每推进一次都要解码一个文档号，即使这两个词在很长一段文档里根本没有任何交集，你也要一篇一篇跳过去确认「这篇没有、下一篇也没有」。三百万次循环里绝大多数是空转。

tantivy 换了一种思路。既然倒排表是 128 文档一块、且每块在写入时就预计算了「块内最高 BM25 分数」，那么交集就可以**按块推进**：先挑最稀的词当 leader，用它的块定义 128 文档的窗口；把所有词的块内最高分加起来，如果连这个乐观上界都低于当前 Top-K 的第 K 名分数，整个窗口直接跳过，一个文档都不解码。只有上界够高的窗口才进入第二阶段——解码 leader 的块、批量算分、再对幸存文档去其他词里做精确的 seek 验证交集。这就是 Block-WAND（Weak AND）的跳读。

这一页把这条链路从 `BooleanQuery` 的子句分发一直拆到块内定位：`Must`/`Should`/`MustNot` 三个 `Occur` 怎么进各自的权重桶、`minimum_should_match` 的三种重写、`SpecializedScorer` 的三态分派、普通交集怎么用 `seek_danger` 协议对齐、WAND 交集的两阶段剪枝、以及 count 路径上 1024 文档窗口的 bitset 与运算。

## 一句话职责

`BooleanQuery` 把带 `Occur` 的子句交给 `BooleanWeight`，后者按 Must/Should/MustNot 分桶并选出 scorer 组合：全是 term 且需要词频时走 `SpecializedScorer::TermIntersection`/`TermUnion`，在 `for_each_pruning` 阶段交给 `block_wand_intersection`/`block_wand`，用块内最高分之和与当前阈值比较来跳过整个 128 文档窗口，只对幸存文档做精确交集与打分。

## 机制是什么

### 布尔语义由三色 `Occur` 表达

文档要命中一个 `BooleanQuery`，必须同时满足三条：匹配所有 `Must` 子句、不匹配任何 `MustNot` 子句、并且至少匹配一个 `Must` 或 `Should` 子句——最后这条在只有 Should 时由 `minimum_number_should_match` 决定具体数量。`BooleanQuery::new` 的默认值与 Elasticsearch 兼容：如果子句里有至少一个 Should 且没有 Must/MustNot，则 `minimum_required = 1`，否则为 0。这意味着纯 Should 查询默认「至少命中一个」，而一旦有 Must，Should 就退化成只加分不影响命中。这个默认规则是很多「为什么加了个 Must 后 OR 行为变了」疑问的根源。

### 三种 `Occur` 进三个桶，不用 HashMap

`OccurWeights` 的文档注释直接写明它是「A replacement for `HashMap<Occur, Vec<Box<dyn Weight>>>`」：因为 `Occur` 只有三个变体，所以各存一个 `Vec` 比付哈希代价划算。三个字段 `must`、`should`、`must_not` 各自收纳对应权重，`push` 按枚举分派，`get` 按枚举取切片，`iter` 固定按 `[Must, Should, MustNot]` 顺序遍历。`len` 是三桶之和。这个结构很小，但把「布尔语义的分组」变成了一件编译期确定的事——没有哈希、没有动态分配键。

### `minimum_should_match` 有三种重写

`BooleanWeight::with_minimum_number_should_match` 拿到所有 `(Occur, Weight)` 后进 `OccurWeights`，然后比较 Should 子句数与最低匹配数：

- `Greater`（Should 数 > 最低数）：保留原状，搜索时真的要用 minimum-should-match 逻辑。
- `Equal`：所有 Should 都变成必需，直接 `promote_should_to_must()`——把 should 桶的权重整体搬进 must 桶，并把最低数清零。这时 `OR` 在语义上等价于 `AND`。
- `Less`（Should 数 < 最低数）：永远不可能满足门槛，返回一个全空的 `per_occur_weights`，查询匹配零文档。

这个重写发生在构造期，不在每文档判断。它把「3 个 Should 至少命中 3 个」这种查询变成纯粹的交集，省掉运行期的计数逻辑。

### 交集游标必须先「对齐」

`create_aligned_scorers_for_intersection` 负责把 Must 的多个 weight 变成一组**停在同一篇文档上**的 scorer。它的做法是用 `scorer_danger` 协议：第一个 scorer 从候选 0 开始，每个后续 scorer 用当前候选去构造；如果返回 `SeekLowerBound(new_candidate)`，就把候选推到下界并把已对齐计数清零，否则计数加一。然后循环用 `seek_danger(candidate)` 把落后的 scorer 往前推，直到所有 scorer 都对齐到同一个 DocId 或某个 scorer 返回 `TERMINATED`。源码注释说明这个循环一定会终止，因为 `(candidate, num_scorer_aligned)` 这个二元组按字典序严格递增。对齐之后交集才能用「一篇文档 + 所有 scorer 都在它上面」的不变式工作。

### 普通交集靠 `seek_from_candidate` 推进

`Intersection::seek_from_candidate` 用一个 candidate 变量在循环里反复推进：先 `left.seek(candidate)` 固定左游标，再对 right 与 others 调 `seek_danger`；谁返回 `SeekLowerBound`，就把 candidate 抬到那个下界、重新开始一轮。candidate 在循环里严格递增，因此必然终止到某个所有游标都对齐的文档或 `TERMINATED`。`advance()` 就是从上一次交集的 doc + 1 再走一次这个过程。这里的 `seek_danger` 是「可以跳过目标、只要告诉我下一个下界」的宽松协议，比严格 `seek` 便宜——因为它允许实现用块级信息直接给出下界而不解码到目标本身。

### 数交集时用 1024 文档窗口的 bitset 与 popcount

`Intersection::count` 有稀疏与密集两条路：`size_hint().saturating_mul(DENSITY_THRESHOLD_INVERSE) < segment_num_docs` 时走稀疏路径逐个 advance，否则走 `count_including_deleted_dense`。密集路径把文档空间切成 1024 文档一个窗口（`BLOCK_NUM_TINYBITSETS = 16` 个 64 位桶 × 64），每个 scorer 用 `fill_bitset_block` 填一份位图，`and_blocks_and_return_is_empty` 逐桶求交并判断是否全空，最后对每个桶 `len()`（popcount）累加。窗口起点取各 scorer 返回值的最大值，保证下一窗口不倒退。这条路径只在「词很常见、交集很密」时才划算——稀疏时大部分窗口全空，填位图反而是浪费。

### 块内定位用无分支的 k 叉搜索

`block_search.rs` 的 `search_block` 是 `kary_search::<8>`：在一个 128 元素的升序数组里找第一个 ≥ target 的下标。它不像传统二分那样每次只探一个中点，而是每轮探 `K-1` 个段末枢轴、用无分支的 `(arr[...] < target) as usize` 累加计数，一次缩小 8 倍（128→16→2），最后线性扫剩下的 ≤8 个元素。源码注释说明这是 Schlegel 等人的 k-ary search 变体，目的是利用 CPU 指令级并行，避免分支预测失败的代价。WAND 第二阶段用 `seek_within_block(window_end + 1)` 找窗口右边界，底层就是这套无分支搜索。

<figure class="wiki-viz" data-viz="tantivy-boolean-block-wand-steps" data-kind="step-machine" data-title="WAND 交集器在两个 posting 块间推进的六个步骤"></figure>

## 数据结构长什么样

### `SpecializedScorer` 的三态分派

`complex_scorer` 最终产出一个 `SpecializedScorer` 枚举，三个变体：

| 变体 | 何时出现 | 后续交给谁 |
|---|---|---|
| `TermUnion` | 全是可读词频的 `TermScorer`，做 OR | `block_wand` 或 `BufferedUnionScorer` |
| `TermIntersection` | ≥2 个可读词频的 `TermScorer`，做 AND | `block_wand_intersection` 或 `intersect_scorers` |
| `Other` | 有非 term scorer、或不可读词频、或含 special scorer | 普通 scorer / `Exclude` / `RequiredOptionalScorer` |

三条路都能 `into_box_scorer` 统一装箱。分派的前提很严格：必须**全部**是 `TermScorer` 且 `freq_reading_option() == ReadFreq`。只要有一个子句是短语、范围、或非词频模式，就无法做块级 WAND 剪枝——因为块内最高分的概念只对能算 BM25 的 term scorer 有意义。

`into_box_scorer` 服务于 `scorer`、`for_each`、`for_each_no_score` 这些普通遍历：它把 `TermIntersection` 变成 `intersect_scorers(...)`、把 `TermUnion` 变成 `BufferedUnionScorer`。而 `for_each_pruning` 不调 `into_box_scorer`，它直接在 `match SpecializedScorer` 里看变体：`TermUnion` 且 `SUPPORTS_BLOCK_WAND` 为真才走 `block_wand`，`TermIntersection` 无条件走 `block_wand_intersection`。也就是说，同一份构造好的 scorer 组合有两条出口——普通遍历与剪枝遍历，Count 收集器走前者、TopDocs 走后者，两者共享全部构造期工作，只是执行时一个逐文档、一个按块跳。

交给 `Other` 变体的两类胶水也值得单独看。`Exclude` 包住 include 与 exclude scorer：先按正向条件出文档与分数，再剔除命中禁词的文档；单个 `TermScorer` 会 downcast 走特化构造，其余走 `Vec<Box<dyn Scorer>>` 版本。`RequiredOptionalScorer` 则是 MUST 与 SHOULD 的组合：MUST 决定命中，SHOULD 只贡献分数，内部用一个 `ScoreCombiner` 把两部分相加。算分关闭时这两种胶水都会被跳过——`complex_scorer` 直接返回 MUST scorer，因为既不需要额外分数，也不该让 SHOULD 影响命中。它们不是额外的查询语义，而是把三桶语义落到一段 scorer 组合上的实现方式。

### `block_wand_intersection` 的关键局部变量

| 变量 | 作用 |
|---|---|
| `leader` | `size_hint` 最小（最稀）的 scorer，用它定义窗口 |
| `secondaries` | 其余 scorer，只用于上界求和与交集验证 |
| `leader_max_score` / `secondaries_global_max_sum` | 全局上界，用于入口早退与回调后早退 |
| `secondary_block_max_scores` | 每个 secondary 当前块的 max 分 |
| `secondary_suffix_block_max` | 后缀和：`suffix[i] = sum(secondaries[i+1..] 的块 max)` |
| `window_end` | 所有 scorer 当前块末 DocId 的最小值，保证块 max 在整个窗口有效 |

其中 `window_end` 取最小值这一点最容易漏掉：不同 scorer 的 128 文档块是各自独立对齐的，一个 scorer 的块可能覆盖 `[0,127]`，另一个覆盖 `[0,95]`（尾块更短）。只有 `[doc, min(last_doc_in_block)]` 这段区间里所有块 max 都成立，窗口才能安全地整段跳过。

### `Occur` 与评分组合器的正交关系

`ScoreCombiner` 有 `SUPPORTS_BLOCK_WAND` 常量：默认 false，`SumCombiner` 把它设成 true，`DisjunctionMaxCombiner` 保持 false。注释写得很清楚：Block-WAND 用「各词块 max 之和」剪枝并以求和方式给幸存文档打分，只有求和处理器（sum）才与之一致；`dis_max` 取的是最大值，必须看到每个命中词，不能被这套剪枝。`TermIntersection` 分支不看这个标志——因为 `Intersection::score` 硬编码求和，交集本来就总是 sum，所以任何 combiner 下 WAND 交集都与未剪枝结果同序。

<figure class="wiki-viz" data-viz="tantivy-boolean-block-wand-bitset" data-kind="tree-ops" data-title="交集计数：1024 文档窗口填 bitset、逐桶求交与块内 k 叉定位"></figure>

## 怎么实现的

### 第一步：`BooleanQuery::weight` 收集子权重并固定用 `SumCombiner`

`weight` 遍历 `subqueries`，对每个 `(occur, subquery)` 调 `subquery.weight(enable_scoring)` 收集成 `Vec<(Occur, Box<dyn Weight>)>`，再构造 `BooleanWeight::with_minimum_number_should_match(sub_weights, minimum_number_should_match, enable_scoring.is_scoring_enabled(), Box::new(SumCombiner::default))`。注意 combiner 在这里被固定为 `SumCombiner`——用户通过 `QueryParser` 用 dis_max 语法时，会在 AST 层换成 `BooleanQuery` 的不同配置或另外的 query 类型，而不是改这个 `weight` 的参数。

### 第二步：`OccurWeights` 分桶并按最低 Should 数重写

`with_minimum_number_should_match` 先把所有权重按 `Occur` 推进三个桶，再按「Should 数 vs 最低数」做上文那三种重写。`promote_should_to_must` 用 `std::mem::take` 把 should 桶整体搬走、`extend` 进 must 桶，不逐个遍历。重写后的 `BooleanWeight` 持有 `per_occur_weights`、`minimum_number_should_match`、`scoring_enabled` 与 `score_combiner_fn` 四个字段。构造期就把语义定死，运行期只做执行。

### 第三步：`scorer` 按子权重数量短路

`Weight::scorer` 先看 `per_occur_weights.len()`：0 个返回 `EmptyScorer`；1 个时直接短路返回那个唯一子权重（但如果它是 `MustNot`，返回 `EmptyScorer`——「只有禁止条件」没有正向命中集）。多于 1 个时按 `scoring_enabled` 分两路进 `complex_scorer`，一路传真正的 combiner 工厂，一路传 `DoNothingCombiner::default`——不算分时连 `score()` 都不调。

### 第四步：Must 子句先对齐成交集 scorer

`complex_scorer` 第一件事是把 Must 桶交给 `create_aligned_scorers_for_intersection`。它逐个调 `weight.scorer_danger(reader, candidate, boost)`，用返回的 `SeekLowerBound` 抬高候选；随后循环 `seek_danger` 把所有 scorer 推到同一文档。若任何一个 scorer 到达 `TERMINATED`，返回一个 `EmptyScorer`。这个对齐是不变式的基础：后续 `remove_and_count_all_and_empty_scorers` 才能「只测第一个 scorer 的 doc 就代表全体」。

### 第五步：清理 `AllScorer` 与 `EmptyScorer` 两个特殊件

`remove_and_count_all_and_empty_scorers` 用 `retain` 把 `AllScorer` 与 `EmptyScorer` 从各桶里剔除并记录数量。Must 桶出现任何 `EmptyScorer` 意味着交集必空，直接返回空；MustNot 桶出现 `AllScorer` 意味着「排除全部文档」，也直接返回空。被移除的 `AllScorer` 数量要记下来，因为 `effective_must_scorer` 在 Must 桶被清空后要判断「这是曾有 match-all 还是根本没有 Must 约束」——前者必须恢复成 `AllScorer`，后者才是 `None`。`effective_minimum_number_should_match` 也会用 Should 桶里被移除的 AllScorer 数量做 `saturating_sub`，因为一个 match-all 的 Should 子句必然满足最低数。

### 第六步：Should 子句按最低数走四种组合

`complex_scorer` 用一个 `match effective_minimum_number_should_match` 分派：

- 0 且没有 Should scorer：`Ignored`。
- 0 且有 Should：`Optional(scorer_union(...))`，Should 只加分不影响命中。
- 1：`Required(scorer_union(...))`，至少一个 Should 命中即可，等价于把 union 用作命中条件。
- n 且 n 等于 Should 总数：把所有 Should append 进 Must，走 `Ignored`——这就是构造期 `promote_should_to_must` 之后运行期再确认的一次。
- 其他 n：`Required(scorer_disjunction(..., n))`，用 `Disjunction` 维护「至少命中 n 个」的状态。

`scorer_union` 内部会检测「全是 TermScorer 且可读词频」，是则返回 `TermUnion`，否则退化到 `BufferedUnionScorer`。`Optional` 且有 Must 时用 `RequiredOptionalScorer` 把 MUST 命中与 SHOULD 加分组合；`Required` 且有 Must 时把两者再做一次交集。

### 第七步：MustNot 子句包一层 `Exclude`

include scorer 定下来后，若 exclude scorer 非空，就包 `Exclude`。单个 `TermScorer` 会被 downcast 后用 `Exclude::new(include, *exclude_scorer)` 的特化版本，其余走 `Vec` 版本。这一步在评分之后做剔除：先算出命中与分数，再排除命中禁词文档的分数。

### 第八步：`for_each_pruning` 是 WAND 的入口

普通 `for_each` 走 `complex_scorer` 再逐个 scorer 遍历。`for_each_pruning(threshold, ...)` 才是 TopDocs 路径：它拿 `complex_scorer` 的结果做三路分派——`TermUnion` 时若 `TScoreCombiner::SUPPORTS_BLOCK_WAND` 为真走 `block_wand`，否则退回 `for_each_pruning_scorer`；`TermIntersection` 无条件走 `block_wand_intersection`；`Other` 走普通剪枝。threshold 由收集器提供（Top-K 堆满后是第 K 名分数），callback 返回一个可能更高的新 threshold——这个反馈让后续块用更严格的上界剪枝。

### 第九步：WAND 交集的入口早退与排序

`block_wand_intersection` 先断言 scorer 至少 2 个，再 `scorers.sort_by_key(TermScorer::size_hint)` 把最稀的放第 0 位。`split_first_mut` 分出 leader 与 secondaries，预计算 `leader_max_score` 与 `secondaries_global_max_sum`（每个 scorer 的 `max_score()`，即 f11 讲过的理论保守上界）。如果两者之和已经 ≤ 传入 threshold，直接返回——连一个块都不看。随后把 leader 的 `fieldnorm_reader` 与 `bm25_weight` clone 出来：两者与 `block_cursor` 是不相交的不可变字段，Rust 借用检查器看不穿方法调用，所以先提取一次，避免在主循环里反复借。

### 第十步：第一阶段——块级剪枝

主循环里 `leader.seek_block(doc)` 把跳表定位到含 doc 的块——注意 `seek_block` 只推进跳表、不解压块，很便宜。取 `leader.block_max_score()`；对每个 secondary 也 `seek_block(doc)`，若没有剩余文档就返回；把 `window_end` 更新为各 scorer `last_doc_in_block()` 的最小值，累加各自的 `block_max_score()`。若 `leader_block_max + secondary_block_max_sum <= threshold`，说明这个窗口里任何文档的理想分数都追不上当前第 K 名，`doc = window_end + 1` 整窗跳过。这就是「按 128 文档块跳读」的核心：跳过的窗口一个文档都没解码。

### 第十一步：第二阶段——批量打分 + 无分支过滤

窗口值得看时，`block_cursor.seek(doc)` 解压 leader 的块并返回块内起始下标，`seek_within_block(window_end + 1)` 找右边界，切出 `block_docs` 与 `block_freqs` 两个切片。第一遍遍历用 `fieldnorm_reader.fieldnorm_id(candidate_doc)` 与 `bm25_weight.score(...)` 批量算 leader 分数，把 `(doc, score)` 写进长度 128 的栈上数组，并用 `num_candidates += (leader_score > score_threshold) as usize` 这个无分支写法决定是否推进计数——源码注释明确说编译器能把它变成 cmov，避免分支预测失败的代价。`score_threshold = threshold - secondary_block_max_sum`：即使所有 secondary 都拿块 max，leader 分数不够的文档也注定追不上，连精确交集都不必做。

### 第十二步：后缀和与交集验证

若 `num_candidates == 0`，整个窗口跳过。否则倒序预计算 `secondary_suffix_block_max`：`for idx in (0..num_secondaries).rev()`，记录 `suffix[idx] = 后面所有 secondary 的块 max 之和`。第二遍对每个幸存候选，依次对每个 secondary 检查：`secondary.doc() > candidate_doc` 说明它已被前一个候选推过，当前文档不可能在交集里，跳过；`secondary.seek(candidate_doc) != candidate_doc` 说明它不含这篇文档，跳过；匹配则累加 `secondary.score()`。若 `total_score + suffix[idx] <= threshold`，连剩余 secondary 全取 max 都追不上，提前淘汰。全部 secondary 匹配且 `total_score > threshold` 时调 `callback(candidate_doc, total_score)`，并把返回的新 threshold 写回；若新阈值已高到全局上界都够不着，直接 return。

### 第十三步：`threshold` 的保守性保证不漏结果

源码注释指出 `score_threshold` 可能是过时的——因为 callback 会把 threshold 抬高——但这是保守方向：多用几个候选做精确检查，绝不会漏掉本该返回的文档。同理，`block_max_score` 在极少数情况下可能不精确，此时返回较低值，可能导致某些本该出的文档被跳过——但注释说的是「may lead us to return a lesser document」，即分数更低的文档，而非漏掉真正的高分文档。整套剪枝的正确性建立在「上界只高不低」的方向性上。

### 第十四步：bool 交集与 bitset 计数是两条独立路径

`Intersection` 的 `seek_from_candidate` 用于 TopDocs 逐文档出结果；`count_including_deleted_dense` 用于 `count` 查询直接数交集大小。后者不用逐文档推进，而是把 1024 文档窗口填成位图：`fill_bitset_block` 让每个 scorer 在 `[base, base+1024)` 上填 16 个 TinySet 桶，返回下一个窗口起点；`and_blocks_and_return_is_empty` 逐桶 `intersect` 并累积「是否全空」；全空就 `continue`，否则继续与其余 scorer 的位图求交；最后对每桶 `len()` 累加得到交集数。稀疏时切到 `count_including_deleted_sparse` 逐 advance。两条路径服务于不同收集器：TopDocs 要分数与文档号，Count 只要个数。

### 第十五步：回归测试如何证明 WAND 与朴素交集同序

`block_wand_intersection.rs` 的测试用 proptest 随机生成多个 posting 列表与 fieldnorm，分别跑优化版 `block_wand_intersection` 与朴素版 `compute_checkpoints_naive_intersection`（按 cost 排序、逐文档 seek 交集），断言「checkpoint 数量相等、每个 (doc, score) 严格相等」。它还有一个专门的回归用例 `test_block_wand_intersection_three_scorers_regression`，来自 CI 上 proptest 找到的最小反例：leader 的 doc 8 有 tf=80，导致 WAND 上界估算跳过了朴素交集会返回的文档——这个用例被固化下来防止上界逻辑回退。测试还覆盖了不相交 posting 列表（交集为空）与完全重叠（结果数一致）两种边界。

<figure class="wiki-viz" data-viz="tantivy-boolean-block-wand-flow" data-kind="flow-chart" data-title="WAND 依据块上界与当前阈值跳过整个窗口的分支"></figure>

## 一次操作里数据怎么变

设 `rust` 的 posting 有 60 万个 DocId、`tokio` 有 3 万个，当前 Top-10 堆里第 10 名的分数是 2.0。两个词都开了词频，走 `TermIntersection` + `block_wand_intersection`。

| 步 | 动作 | 数据状态 |
|---|---|---|
| 1 | 排序 scorer | `tokio`（size_hint 3 万）成 leader，`rust` 成 secondary |
| 2 | 全局早退检查 | `max_tokio + max_rust > 2.0`，继续 |
| 3 | 定位块 | leader 在块 `[0,127]`，secondary 也在覆盖 0 的块；`window_end = min(127, ...)` |
| 4 | 块上界比较 | `block_max_tokio + block_max_rust = 1.7 ≤ 2.0`，整窗跳过，`doc = 128` |
| 5 | 下一个窗口 | 上界 3.1 > 2.0，进入第二阶段；解压 leader 块，批量算分 |
| 6 | 无分支过滤 | `score_threshold = 2.0 - secondary_block_max`；128 个候选里只剩 4 个幸存 |
| 7 | 精确交集 | 4 个候选逐个 `seek` 进 rust；2 个命中，累加分数 |
| 8 | 回调更新阈值 | 2 个分数都 > 2.0，callback 把第 10 名抬到 2.4；后续窗口用更严阈值 |

关键在于第 4 步：整个 128 文档窗口被一个浮点比较跳过，没有解码任何一个 DocId、没有读任何词频、没有访问 fieldnorm。三百万文档若有大量这样的低分窗口，节省的解压缩与访存非常可观。第 6 步的 `num_candidates += (...) as usize` 把「是否保留」变成整数加法，让 CPU 不必为 128 个候选各猜一次分支。

### 把阈值反馈串起来看

TopDocs 收集器在堆未满时传入 `Score::MIN`，此时任何块都够得上阈值，WAND 不做剪枝——这是冷启动阶段。堆一满，传入的阈值变成第 K 名的分数，剪枝才真正生效。callback 每接收一个超过阈值的文档就返回一个新的第 K 名分数，阈值单调上升，后续窗口的上界比较越来越容易成立，跳过的窗口越来越多。源码注释还点出 `score_threshold` 可能在迭代中途「过时」——因为 threshold 已被 callback 抬高——但这是保守方向：多用几个候选做精确检查，绝不会漏掉本该返回的文档。换句话说，WAND 的效率来自「尽早抬高阈值」与「用上界快速跳过」的正反馈，而正确性来自上界只高不低与阈值只升不降这两个方向保证。

### 一条查询在对象层留下的痕迹

从调用方看只发了一次 `search(&boolean_query, &top_docs)`，内部对象是逐层展开的：`BooleanQuery` 的 `weight` 把每个子句变成 `(Occur, Box<dyn Weight>)`；`BooleanWeight` 分桶、重写 minimum-should、把 Must 对齐成 scorer；`SpecializedScorer::TermIntersection` 被识别出来；`for_each_pruning` 把它交给 `block_wand_intersection`；后者按块推进、批量算分、精确验证，把 `(doc, score)` 喂给收集器。每一层只做一层的事：查询层管语义，weight 层管组合，scorer 层管推进，收集器管阈值。这种分层是后面「换一个收集器就换一条执行路径」的前提。

另一个值得注意的点是窗口边界：若 `rust` 的块只覆盖到 DocId 95，而 `tokio` 覆盖到 127，`window_end` 取 95——因为超过 95 之后 `rust` 的块 max 不再适用（它属于下一个块），拿它当上界不安全。宁可把窗口切小一点，也不用一个失效的上界去跳。

## 关键取舍

**块级上界 vs 逐文档交集。** WAND 用一个保守上界换掉大量精确计算，代价是每条 term 必须在写索引时预计算块内 max，并额外存进跳表；多一个字段要存，换来了 Top-K 查询的跳读能力。对 Count 这类不需要分数的查询，tantivy 另走 bitset 计数，不用这套上界。

**最稀词当 leader vs 任意词当 leader。** 按 `size_hint` 排序让窗口覆盖的候选最少、批量解码成本最低；代价是一次排序。对两三个 term 的布尔查询这次排序可以忽略，对几十个 term 的查询则明显受益。

**无分支 cmov vs 显式 if。** `num_candidates += (score > threshold) as usize` 让 128 次过滤不产生分支预测失败；读起来别扭，但在候选密集、阈值随机的 Top-K 场景里收益稳定。这是「为已知的热循环形状写特化代码」的典型例子。

**求和处理器可用 WAND，dis_max 不行。** `SUPPORTS_BLOCK_WAND` 把「能不能用求和上界剪枝」变成一个编译期常量，避免运行期判断；代价是 combiner 接口多一个关联常量，且新增 combiner 的人必须自己判断语义是否匹配。

**1024 bitset 计数 vs 逐 advance。** 密集交集按位求交加 popcount，稀疏交集逐文档推进；`DENSITY_THRESHOLD_INVERSE = 32` 这条阈值是经验值——估算交集密度低于约 3% 时位图里几乎全零，填位图不划算。

## 边界与常见误解

**误解一：以为 WAND 会跳过整个倒排表不看任何文档。** 它只跳过「块上界低于当前阈值」的窗口；上界够高的窗口仍要解码 leader 块并逐候选验证交集。

**误解二：以为块上界是精确最大值。** 源码承认极少数情况下 `block_max_score` 不精确，此时返回较低值；并且分段场景下段的平均 fieldnorm 与全局平均值不同，块内 max 对应的文档未必是全局 max。它是保守上界，不是精确值。

**误解三：以为窗口边界就是 leader 的块末。** 各 scorer 块独立对齐，`window_end` 必须取所有 scorer `last_doc_in_block()` 的最小值，否则会在 secondary 的块 max 已失效的区间里误用上界。

**误解四：以为 `minimum_should_match` 在运行期逐文档计数。** 构造期就按 Should 数做了三种重写：大于保留、等于提升为 Must、小于变空查询。运行期只有「大于」那一档真的需要 minimum-match 逻辑。

**误解五：以为 `dis_max` 也能走块 WAND。** `DisjunctionMaxCombiner::SUPPORTS_BLOCK_WAND` 是 false——dis_max 要看到每个命中词才能取最大值并加 tie-breaker，求和上界不适用，会退化到普通 union 遍历。

**误解六：以为交集里的 scorer 一开始就在同一篇文档上。** 不是。`create_aligned_scorers_for_intersection` 要用 `scorer_danger` 与循环 `seek_danger` 反复抬高候选，直到全部对齐；`go_to_first_doc` 也做类似的事。

**误解七：以为 `count` 与 TopDocs 共用同一条交集路径。** TopDocs 走 `seek_from_candidate` 逐文档出结果并打分；Count 走 `count_including_deleted_dense` 的 1024 窗口 bitset 与 popcount，稀疏时切换到逐 advance。

**误解八：以为块内定位是普通二分。** 是 `kary_search::<8>`：每轮并行探 7 个枢轴、8 倍缩小范围、末尾线性扫 ≤8 个元素，为的是利用指令级并行并避开分支预测失败。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/query/boolean_query/boolean_query.rs` | `BooleanQuery` | 子句与默认 minimum_should_match 规则 |
| `src/query/boolean_query/boolean_weight.rs` | `BooleanWeight` | 三桶分派、scorer 组合与 WAND 入口 |
| `src/query/boolean_query/boolean_weight.rs` | `create_aligned_scorers_for_intersection` | `scorer_danger` 协议对齐交集游标 |
| `src/query/boolean_query/occur_weights.rs` | `OccurWeights` | 三 Vec 替代 HashMap，Should 提升 Must |
| `src/query/boolean_query/block_wand_intersection.rs` | `block_wand_intersection` | 两阶段块剪枝与交集验证 |
| `src/query/intersection.rs` | `Intersection` | 普通交集的 seek 与 bitset 计数 |
| `src/postings/block_search.rs` | `kary_search` | 块内无分支 k 叉搜索 |
| `src/query/score_combiner.rs` | `SUPPORTS_BLOCK_WAND` | 哪些 combiner 允许 WAND 剪枝 |
| `src/docset.rs` | `fill_bitset_block` | 1024 文档窗口的位图填充 |

## 参考

- [tantivy 源码：block_wand_intersection.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/query/boolean_query/block_wand_intersection.rs)：两阶段 WAND 交集与回归测试。
- [tantivy 源码：boolean_weight.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/query/boolean_query/boolean_weight.rs)：三桶分派与 SpecializedScorer 选择。
- [WAND 算法论文（Broder 等，2009）](https://www.cs.cmu.edu/~wcohen/postscript/wand.pdf)：Weak AND 的块上界跳读思想。
- [Schlegel 等：k-Ary Search on Modern Processors](https://dl.acm.org/doi/10.1145/1565694.1565705)：`kary_search` 的无分支 k 叉搜索出处。

## 与主核 / AI 的关系

主核 `engine/db/` 的执行器用「代价估算 + 谓词下推」决定先扫哪个索引，tantivy 的 WAND 用「块上界 + 当前阈值」决定跳过哪些文档——两者都在做「用便宜的上界避免昂贵计算」，但一个在算子级、一个在文档级。

1. **上界裁剪要有明确方向。** WAND 的上界只高不低，因此剪枝只会多算、不会漏结果；主核的代价估算可以偏紧导致选错计划，但同样不能漏结果。任何基于上界的优化都必须先证明误差方向。
2. **把统计与数据分开存。** 块内 max 写在跳表而不是压缩块里，让 `seek_block` 只读跳表就能判断跳不跳；这与主核把统计放进 catalog、与堆数据分离是同一种思路。
3. **默认语义要写进注释。** `BooleanQuery::new` 的默认 minimum_required 规则与 Elasticsearch 兼容，源码专门注明；agent 生成查询构造器时，这类默认值必须显式，否则极易误用。
4. **抗回归要固化最小反例。** `test_block_wand_intersection_three_scorers_regression` 把 CI 上 proptest 找到的反例写成固定测试；比只留随机测试更可靠，值得在关键优化上照搬。
5. **为热循环写特化代码要配测试。** 无分支 cmov、k 叉搜索这类写法牺牲可读性换性能，只有配上与朴素实现的同序对照测试，才能在后续重构中保住正确性。
