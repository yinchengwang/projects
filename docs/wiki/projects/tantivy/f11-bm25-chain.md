---
project: tantivy
feature: bm25-chain
title: BM25 评分链路：从 term 命中到分数落地
page_type: feature
schema_version: 2
refs:
  - path: src/query/bm25.rs
    symbols: [Bm25Weight, Bm25StatisticsProvider, idf, for_terms, compute_tf_cache, cached_tf_component, score, tf_factor, max_score]
  - path: src/query/term_query/term_query.rs
    symbols: [TermQuery, specialized_weight]
  - path: src/query/term_query/term_weight.rs
    symbols: [TermWeight, specialized_scorer, fieldnorm_reader, for_each_pruning]
  - path: src/query/term_query/term_scorer.rs
    symbols: [TermScorer, score, fieldnorm_id, term_freq, block_max_score]
  - path: src/query/phrase_query/phrase_weight.rs
    symbols: [PhraseWeight, phrase_scorer_danger]
  - path: src/core/searcher.rs
    symbols: [Searcher, doc_freq]
  - path: src/fieldnorm/reader.rs
    symbols: [FieldNormReader, fieldnorm_id]
---

# BM25 评分链路：从 term 命中到分数落地

## 先讲个场景

用户在搜索框里输入 `rust`，索引里有一千篇文档。第一篇是一篇 200 词的短文，作者为了强调主题把 `rust` 写了 20 遍；第二篇是一篇 5000 词的长文，`rust` 只出现了 3 次；第三篇是几千篇文档里都出现的常见词，谁都带一份。如果按「出现次数」直接排序，第一篇会遥遥领先，第二篇几乎沉底——可第二篇很可能才是在认真讨论 Rust 的那篇。如果按「出现次数除以文档长度」排序，短文档又会因为分母小而系统性占便宜。

BM25 要解的就是这个两难：词频要算，但要**饱和**——第 20 次出现带来的加分远小于第 1 次；文档长度要罚，但要**按全索引的平均长度归一**——一篇 5000 词的长文只有在明显长于平均值时才被罚。tantivy 把这套公式固定成不可配置的常数（`K1 = 1.2`、`B = 0.75`），并在工程上把它拆成两段：查询构造期算一次与文档无关的统计量，文档命中后只剩一次查表、一次乘法、一次除法。

这一页就顺着代码把这条链路走完：从 `TermQuery::specialized_weight` 向 `Bm25StatisticsProvider` 要三个统计量，到 `Bm25Weight::new` 把 idf 与 256 项 tf 缓存一起构造好，再到 `TermScorer::score` 对每篇命中文档把 `fieldnorm_id` 与 `term_freq` 代进公式。还要讲清楚两个容易被跳过的问题：为什么 `average_fieldnorm` 用的是全索引口径而不是命中文档口径，以及为什么 `max_score` 用了一个现实里根本不可能达到的 `2_013_265_944` 当词频。

## 一句话职责

`Bm25Weight` 是「绑定一次查询统计后的打分器」：构造时通过 `Bm25StatisticsProvider` 取 `total_num_tokens`、`total_num_docs`、`doc_freq`，算出 idf 与按 `fieldnorm_id` 索引的 256 项 tf 分母缓存；`TermScorer` 每命中一篇文档，只需取当前文档的 `fieldnorm_id` 与 `term_freq` 调 `Bm25Weight::score`，得到 `weight × tf_factor` 这一个分数。

## 机制是什么

### idf 用带平滑的 Lucene 形式，且带口径断言

`idf(doc_freq, doc_count)` 的实现只有三行：先断言 `doc_count >= doc_freq`，再算 `x = ((doc_count - doc_freq) + 0.5) / (doc_freq + 0.5)`，最后返回 `(1.0 + x).ln()`。这就是 `ln(1 + (N - n + 0.5) / (n + 0.5))`，Lucene 与 Elasticsearch 默认相似度的同一形式。两边各加 0.5 是平滑：当 `n = 0` 时不会除零、当 `n = N` 时 idf 仍是一个有限正值而不是零。开头那句 `assert!(doc_count >= doc_freq, "{doc_count} >= {doc_freq}")` 把统计口径错误变成显式 panic——词频比文档总数还大，说明 provider 的实现有问题，宁可在原地炸掉，也不静默给一个负的、看起来合理的分数。

### tf 因子饱和，长度因子做归一

`tf_factor(fieldnorm_id, term_freq)` 是 `term_freq / (term_freq + norm)`，其中 `norm` 来自 256 项缓存表的当前项，`norm = K1 × (1 - B + B × dl / avgdl)`。这里 `K1 = 1.2` 控制饱和速度：词频从 1 涨到 2，因子接近翻倍；从 19 涨到 20，因子只涨一点点，因为分母里那个 `norm` 不再可忽略。`B = 0.75` 控制长度归一的强度：`B = 0` 时完全不罚长文档，`B = 1` 时完全按长度线性归一；0.75 是经验折中。`dl` 不是精确 token 数，而是经 `FieldNormReader::id_to_fieldnorm` 解出的近似值，这一点在 f09 已经讲过——BM25 对长度本来就不敏感，用一字节近似足够。

### 三项统计来自一个可替换的 provider

`Bm25StatisticsProvider` trait 只有三个方法：`total_num_tokens(field)` 返回某字段在全索引里的 token 总数，`total_num_docs()` 返回文档总数，`doc_freq(term)` 返回包含该词的文档数。它的文档明确写着标准实现是 `Searcher`，但调用方可以自己实现来「adjust the statistics」。这个口子很重要：跨多个索引做统一打分时，`Searcher` 的默认实现只累加当前索引的段， idf 会与别的索引不一致；换一个 provider 就能把所有索引的统计合并进来，而打分公式本身不用动。

`Searcher` 的实现就是遍历 `segment_readers()` 求和：`total_num_tokens` 累加每段的 `inverted_index(field)?.total_num_tokens()`，`total_num_docs` 累加每段的 `max_doc()`，`doc_freq` 转调 `Searcher::doc_freq`。注意这里是**每次查询现算**，没有缓存层，段数多时是一笔纯重复开销。

### 构造期算一次，命中期只做常量级工作

`Bm25Weight::new` 在构造时把两件事一次做完：一是 `weight = idf × (1 + K1)`，把 idf 与饱和参数里的常数项折进去；二是调 `compute_tf_cache(average_fieldnorm)` 为 0..256 的每个 `fieldnorm_id` 算一次 `cached_tf_component`，包成 `Arc<[Score; 256]>`。于是热路径上每个文档的打分只剩两步：用 `fieldnorm_id` 查缓存得 `norm`，再算 `term_freq / (term_freq + norm)` 乘上 `weight`。缓存里**不含** `term_freq`——那是每文档变化的量，缓存只装公式里段内恒定的那一半。名字 `cached_tf_component` 指的就是「tf 公式里可缓存的部分」。

### 打分是固定契约，不是可调参数

两个常数写死在 `bm25.rs` 顶部：`const K1: Score = 1.2;` 与 `const B: Score = 0.75;`。ARCHITECTURE.md 的原话是「The relevance score implemented in the tantivy is not configurable」。这不只是少几个配置项：分数不可配意味着跨版本、跨索引可比，也意味着打分函数里没有任何运行期分支。`boost_by` 是唯一的调节口，但它只把一个乘性因子并进 `weight`，不改公式形状。

<figure class="wiki-viz" data-viz="tantivy-bm25-chain-steps" data-kind="step-machine" data-title="从 term 命中到 BM25 分数落地的六个计算步骤"></figure>

## 数据结构长什么样

### `Bm25Weight` 的四个字段

| 字段 | 类型 | 谁写它 | 语义 |
|---|---|---|---|
| `idf_explain` | `Option<Explanation>` | `for_terms` / `for_one_term` | 可选的 idf 解释树；无解释路径是 `None` |
| `weight` | `Score`（f32） | `new` / `boost_by` | `idf × (1 + K1)`，再乘 boost |
| `cache` | `Arc<[Score; 256]>` | `compute_tf_cache` | 按 `fieldnorm_id` 索引的 tf 分母表 |
| `average_fieldnorm` | `Score` | 构造参数 | 全索引平均字段长度，留在结构体里供 `explain` 输出 |

结构体上带 `#[derive(Clone)]`，而 `cache` 是 `Arc`，所以 `boost_by` 返回新结构体时克隆的是引用计数而不是 256 个浮点数。同一字段上多个词各自 boost 不同，也不会重复建表。

### 一张表装下所有字段长度

`compute_tf_cache` 对 `fieldnorm_id` 从 0 到 255 逐个调 `FieldNormReader::id_to_fieldnorm(id)` 解出近似长度，再算 `cached_tf_component(fieldnorm, average_fieldnorm)`。表的下标是**已经压过的一字节 id**，不是原始 token 数，所以查表前不需要再做 `fieldnorm_to_id`。`TermScorer::fieldnorm_id()` 直接从 `FieldNormReader` 取这个字节，正好和表的下标对齐。

### 三层查询对象的分工

| 对象 | 生命周期 | 持有什么 | 做什么 |
|---|---|---|---|
| `TermQuery` | 查询配方，可复用 | `term`、`index_record_option` | 在 `specialized_weight` 里校验字段是否 indexed，按 `EnableScoring` 造权重 |
| `TermWeight` | 绑一次搜索 | `term`、`similarity_weight`、`scoring_enabled` | 每段构造 scorer；提供 `for_each`、`for_each_pruning`、`explain` |
| `TermScorer` | 段内游标 | `postings`、`fieldnorm_reader`、`similarity_weight` | 沿倒排单向推进，逐文档算分 |

`Weight::scorer` 是每段调一次，`Scorer::score` 是每文档调一次。这条分界是整个链路的性能骨架：凡是只依赖统计量的工作都必须留在前者。

### `EnableScoring` 决定统计从哪来

`EnableScoring` 有 `Enabled { statistics_provider, .. }` 与 `Disabled { .. }` 两个变体，另有一批 `enabled_from_searcher`、`disabled_from_searcher` 之类的构造函数。`TermQuery::specialized_weight` 在 `Enabled` 分支里走 `Bm25Weight::for_terms(statistics_provider, ...)`，在 `Disabled` 分支里造一个 `Explanation::new("<no score>", 1.0f32)` 的权重，`average_fieldnorm` 传 1.0。此时分数恒为 1.0，但代码路径与算分路径完全同构——`Count` 收集器与 `TopDocs` 收集器可以共用同一套遍历代码，只是前者不需要真的算 BM25。

`scoring_enabled` 还会改变读取的倒排选项：算分时保留 `index_record_option`（通常需要词频），不算分时强制降级成 `IndexRecordOption::Basic`，省掉词频解码。

### `TermOrEmptyOrAllScorer` 的三态分支

`TermWeight` 内部用 `TermOrEmptyOrAllScorer` 枚举，而不是直接返回 `Box<dyn Scorer>`。三个变体是 `TermScorer`、`Empty` 与 `AllMatch(AllScorer)`。`specialized_scorer` 在三种情况下分别返回它们：词不存在（`get_term_info` 拿不到）返回 `Empty`；算分关闭且 `term_info.doc_freq == reader.max_doc()` 返回 `AllMatch`；其余才是带 postings 的 `TermScorer`。`into_boxed_scorer` 再把三态统一装箱。这个分层的意义在于「词不存在」与「所有文档都命中」是两种完全相反的语义——前者一个结果都不该出，后者每个文档都要出，二者不能用同一个空 scorer 表达。把区分放在枚举里，下游的 `for_each`、`for_each_no_score`、`count` 各自写一次三路 match 即可，不必靠 `TERMINATED` 之类的哨兵去猜。

### `index_record_option` 决定词频要不要解码

`TermQuery` 构造时带一个 `IndexRecordOption`，它决定 postings 里是否读词频。`specialized_weight` 在 `scoring_enabled` 为假时把它强制降成 `IndexRecordOption::Basic`，因为既然分数恒为 1.0，解码词频就是纯粹浪费；算分打开时保留调用方给的值（通常是 `WithFreqs`），`TermScorer::term_freq()` 才能拿到当前文档的真实词频交给 BM25。这就是「同一套遍历代码服务 Count 与 TopDocs 两种收集器」的前提：算分与否不改变 scorer 的类型，只改变它内部读不读词频。一个字段如果只声明了 `Basic` 而调用方又要算分，`specialized_weight` 不会替你补上词频——它会按现有选项读，拿不到频率时打分自然失去意义，所以字段的索引选项必须与查询意图匹配。

### `Explanation` 是一棵树而不是一行文字

`Explanation` 不是拼好的字符串，而是一棵带 `value` 的树。`for_one_term` 用 `Explanation::new` 建一个值为 idf 的节点，再用 `add_const` 挂上 `n` 与 `N` 两个常量子节点；`explain` 用 `Explanation::new("TermQuery, product of...", score)` 做根，再用 `add_detail` 挂 `(K1+1)`、idf 子树与 tf 子树，子节点本身还能继续 `add_const`。因此一个分数能展开成「乘积 → 各因子 → 各常量实际取值」的多层结构，而不是一行难以解析的文字。注意 `idf_explain` 是 `Option`：走 `for_one_term_without_explain` 时是 `None`，`explain` 会跳过 idf 明细但分数不变。短语查询把各词 idf 累加后只包一层 `Explanation::new("idf", idf_sum)`，不再逐词展开，这是多词路径与单词路径在可解释性上的唯一差别。

<figure class="wiki-viz" data-viz="tantivy-bm25-chain-struct" data-kind="struct-layout" data-title="Bm25Weight 的四个字段与 256 项 tf 缓存"></figure>

## 怎么实现的

### 第一步：入口先查字段是否 indexed

`TermQuery::specialized_weight` 第一件事是从 `EnableScoring` 拿 schema，取 `get_field_entry(self.term.field())`，若 `!field_entry.is_indexed()` 就返回 `TantivyError::SchemaError("Field … is not indexed.")`。这个检查发生在建 weight 阶段，而不是每文档打分时——一个没建索引的字段从根上就不可能有倒排表，早点拒掉比在段里发现空 postings 更清楚。

### 第二步：`EnableScoring` 分叉出两条权重构造路径

算分路径把 `statistics_provider` 交给 `Bm25Weight::for_terms`，用 `std::slice::from_ref(&self.term)` 把单个词包成切片；不算分路径直接 `Bm25Weight::new(Explanation::new("<no score>", 1.0f32), 1.0f32)`。两条路径最后都返回 `TermWeight::new(term, index_record_option, bm25_weight, scoring_enabled)`，所以下游 scorer 完全看不到分叉——它只拿到一个已经算好 `weight` 与 `cache` 的 `Bm25Weight`。

### 第三步：`for_terms` 取三项统计并断言同字段

`Bm25Weight::for_terms` 先断言 `terms` 非空，取 `terms[0].field()` 作为基准，再对其余词逐个 `assert_eq!(term.field(), field, "All terms must belong to the same field.")`。这一点是硬性前提：idf 里的 `N` 与 `avgdl` 都是**单字段**统计量，跨字段混算毫无意义。然后依次取 `total_num_tokens(field)`、`total_num_docs()`，算出 `average_fieldnorm = total_num_tokens / total_num_docs`。这一步对整个查询只做一次，不在段内重复。

### 第四步：单词与多词走不同的 idf 汇总

`terms.len() == 1` 时走 `for_one_term`：取该词 `doc_freq`，算 idf，并构造一条带公式原文的 `Explanation`——`"idf, computed as log(1 + (N - n + 0.5) / (n + 0.5))"`，再挂上 `n`（含该词的文档数）与 `N`（总文档数）两个常量。多词时对每个词各算一次 idf 并累加成 `idf_sum`，只包一层 `Explanation::new("idf", idf_sum)`，不再逐词展开。短语查询正是走这条路：`PhraseWeight` 持有 `similarity_weight_opt`，在构造时用多个短语词调 `Bm25Weight::for_terms`，打分时把短语出现次数当 `term_freq` 交给同一个 `score`。

### 第五步：`new` 把公式折成 `weight × tf_factor`

`new(idf_explain, average_fieldnorm)` 取 `idf_explain.value() * (1.0 + K1)` 作为 `weight`，调 `compute_tf_cache` 生成表，然后把四件事一起装进结构体。原公式 `idf × (1 + k1) × tf / (tf + k1·(1 - b + b·dl/avgdl))` 因此被拆成「与文档无关的乘积」和「与文档有关的比值」两半。这不是纯数学整理：`idf` 与 `avgdl` 在一次搜索里是常量，任何逐文档重复计算它们的实现都会白白付代价。

### 第六步：256 项表在构造期一次算完

`compute_tf_cache` 遍历 `0..256`，对每个 `fieldnorm_id` 用 `id_to_fieldnorm` 解出近似长度，再调 `cached_tf_component`。后者就是 `K1 * (1.0 - B + B * fieldnorm / average_fieldnorm)`，只有这一个表达式被缓存，`term_freq` 不在其中。表用 `Arc` 包起来，是因为它要在多个段之间共享——一次搜索会对每个段调 `Weight::scorer`，而 `Bm25Weight` 是 clone 进去的。

### 第七步：`boost_by` 只动一个乘子

`boost_by(boost)` 在 `boost == 1.0f32` 时直接 `self.clone()`，否则构造一个新 `Bm25Weight`：`weight = self.weight * boost`，`cache` 与 `average_fieldnorm` 原样克隆，`idf_explain` 也克隆。所以 boost 不改变 idf 的解释树，也不重建 256 项表；`explain` 输出的 idf 部分仍是原始值，boost 只体现在最终分数上。

### 第八步：每段构造 scorer 时取 postings 与 fieldnorm

`TermWeight::specialized_scorer` 先从 `reader.inverted_index(field)` 取倒排索引，`get_term_info(&self.term)?` 拿不到就返回 `TermOrEmptyOrAllScorer::Empty`——词不存在时连 scorer 都不造。若算分关闭且 `term_info.doc_freq == reader.max_doc()`，直接返回 `AllScorer`，因为这篇段里每个文档都命中，逐个走倒排没有意义。其余情况调 `read_postings_from_terminfo`，再取 fieldnorm reader，把 `similarity_weight.boost_by(boost)` 一起塞进 `TermScorer::new`。

### 第九步：fieldnorm 有常量回退路径

`TermWeight::fieldnorm_reader` 在算分打开时优先取段里的真实 reader；算分关闭、或段里没有 fieldnorm 数据时，退回 `FieldNormReader::constant(segment_reader.max_doc(), 1)`。这条回退保证「没开 fieldnorm 的字段也能用 TermQuery 做过滤」：分数此时不重要，把所有文档的 `dl` 当成 1 即可得到一致的行为，而不需要真的分配一列字节。常量路径先把 1 压成 id 再解回近似值，与数组路径给出的分数完全一致。

### 第十步：热路径上每文档只做查表、除法和乘法

`Scorer::score` 的实现是三行：`fieldnorm_id = self.fieldnorm_id()`，`term_freq = self.term_freq()`，`similarity_weight.score(fieldnorm_id, term_freq)`。前者来自 `fieldnorm_reader.fieldnorm_id(self.doc())`，后者来自 postings 当前文档的词频。`Bm25Weight::score` 再转一层到 `tf_factor`：把 `term_freq` 转成 f32，用 `fieldnorm_id` 查 `cache`，返回 `term_freq / (term_freq + norm)`，最后乘 `weight`。整条路径没有分配、没有字符串操作、没有跨段同步。

### 第十一步：`explain` 把三层乘积还原给人看

`Bm25Weight::explain` 先算 `score`，再取同样的 `norm` 与 `term_freq`，构造一条 `"freq / (freq + k1 * (1 - b + b * dl / avgdl))"` 的解释项，挂上 `freq`、`k1`、`b`、`dl`（由 `id_to_fieldnorm` 解出）、`avgdl` 五个常量。顶层是 `"TermQuery, product of..."`，明细依次挂 `(K1+1)`、构造期保存的 idf 解释树、以及这条 tf 解释。源码注释写明格式「directly copied from Lucene's」。这保证解释与分数同源：两者读的是同一个 `cache` 项，不会出现「解释算出来和分数对不上」的漂移。

### 第十二步：`max_score` 用理论极值当保守上界

`max_score()` 返回 `self.score(255u8, 2_013_265_944)`——最大的 fieldnorm id 与 `FIELD_NORMS_TABLE` 末项（2,013,265,944）的组合。文档里不可能出现二十亿次词频，所以这不是可达上界，但它一定不低于任何真实分数。`TermScorer::block_max_score` 在跳表里读不到可靠的块内极大值时用它兜底，供 Block-WAND 剪枝。这里的安全取向很明确：上界偏松只是少剪几个块，上界偏小则会丢掉本该返回的结果。

### 第十三步：短语查询复用同一套权重

`PhraseWeight` 的 `similarity_weight_opt: Option<Bm25Weight>` 与 `TermWeight` 的 `similarity_weight` 是同一个类型。`phrase_scorer_danger` 为每个短语词取倒排后，`PhraseScorer` 在命中文档上算出 `phrase_count`，打分时把这个短语次数当 `term_freq` 交给 `similarity_weight.score(fieldnorm_id, phrase_count)`。所以短语评分与单词评分共享 idf、tf 饱和、长度归一三件事，唯一的区别是「词频」的含义从「单个词出现次数」变成「整句短语出现次数」。

### 第十四步：剪枝路径把打分提前到交集之前

`TermWeight::for_each_pruning` 不走普通 `scorer`，而是把 `TermScorer` 交给 `block_wand_single_scorer`，用阈值过滤候选。布尔查询的 intersection 分支则调 `block_wand_intersection`：先按 `size_hint` 排序选出最稀的词当 leader，对每个窗口比较「leader 的块内最大分 + 各 secondary 的块内最大分之和」与当前阈值，不够就整窗跳过；够才解码 leader 的块、批量算 BM25 分数、只对 survives 的文档做 secondary seek。这整套剪枝成立的前提，正是 BM25 分数能被拆成可查表的 `tf_factor` 与可预计算的块内极大值。

<figure class="wiki-viz" data-viz="tantivy-bm25-chain-curve" data-kind="curve-plot" data-title="词频上升时 BM25 分数的饱和曲线"></figure>

## 一次操作里数据怎么变

设索引共 `N = 1000` 篇文档，字段总 token 数 20000，因此 `avgdl = 20`。查询词 `rust` 出现在 `n = 10` 篇文档里。代入公式：`idf = ln(1 + (1000 - 10 + 0.5) / (10 + 0.5)) ≈ ln(99.095) ≈ 4.596`，`weight = 4.596 × 2.2 ≈ 10.11`。

| 文档 | `dl` | `tf` | `norm = 1.2×(0.25+0.75×dl/20)` | `tf_factor` | 分数 `10.11×tf_factor` |
|---|---|---|---|---|---|
| A | 10 | 1 | `1.2×(0.25+0.375)=0.75` | `1/1.75≈0.571` | ≈5.77 |
| A' | 10 | 20 | `0.75` | `20/20.75≈0.964` | ≈9.74 |
| B | 100 | 3 | `1.2×(0.25+3.75)=4.8` | `3/7.8≈0.385` | ≈3.89 |
| C | 20 | 1 | `1.2×(0.25+0.75)=1.2` | `1/2.2≈0.455` | ≈4.60 |

从 A 到 A'，`tf` 翻了 20 倍，分数只从 5.77 涨到 9.74——这就是饱和：重复堆词能把分数推近 `weight` 这个渐近线，但永远越不过它。从 A 到 B，`tf` 从 1 涨到 3，但文档长度从 10 涨到 100，`norm` 涨了 6.4 倍，分数反而下降。长度罚的是「这篇文档有多长」，不是「这个词占这篇文档多大比例」——这是 BM25 与纯 tf-idf 的关键差别。

### 一篇文档从命中到出分的逐帧状态

把「一篇文档」放进整个搜索流程里看，它经历的状态变化比公式本身更能说明分工：

| 帧 | 发生在哪 | 这篇文档携带的数据 | 谁在读它 |
|---|---|---|---|
| 1 | 建索引 | term + DocId + tf + 一字节 fieldnorm | `PostingsSerializer` / `FieldNormsSerializer` |
| 2 | `specialized_weight` | 只有查询词与三项统计，还没有任何文档 | `Bm25StatisticsProvider` |
| 3 | `specialized_scorer` | postings 游标定位到段内第一个命中 DocId | `TermWeight` |
| 4 | `Scorer::score` | 当前 DocId 的 `term_freq` 与 `fieldnorm_id` | `Bm25Weight::score` |
| 5 | 收集器 | `(DocId, Score)` 进入 TopDocs 的堆 | `TopDocs` collector |
| 6 | 解释期（可选） | 同一对 `(fieldnorm_id, term_freq)` 再算一次得到 `Explanation` | `Bm25Weight::explain` |

第 2 帧容易看错：`Bm25Weight` 此时不含任何文档信息，它只有 `weight` 与 256 项表——所以它可以被 clone 到每个段、被多个段共享，而不需要重新取统计。第 4 帧是唯一一处「文档数据」与「查询统计」相遇的地方，相遇点就是那一次 `tf_factor` 查表。第 6 帧之所以能与第 4 帧对上，是因为两者读的是同一个 `cache` 项与同一对输入；如果 explain 另起一套计算，很快就会出现「分数对、解释错」这种最难排查的漂移。

### 如果不做查表会发生什么

假设把 256 项表去掉，每次打分都现算 `K1 * (1.0 - B + B * dl / avgdl)`。一次 TopDocs 查询可能命中几十万篇文档，每篇都要做一次浮点乘法、一次除法、再一次加法，而其中 `K1`、`B`、`avgdl` 三项在整个查询里完全不变。表把这些重复计算压缩到构造期的 256 次，并且因为用 `Arc` 包住，多个段之间只共享一份物理内存。代价是「段内平均长度必须恒定」这个前提被写进了结构里——如果将来允许 provider 按段返回不同统计，这张表就得按段重建，而不是一次构造用到底。

### 词频从倒排到公式走过的几道转换

`tf` 在写索引时先减一编码进倒排块（词频至少为 1，减一省一位），读取时 `SegmentPostings::term_freq()` 把它还原成真实次数；`TermScorer::term_freq()` 只是把 postings 的当前值转出来；到了 `tf_factor` 里又被转成 f32 参与除法。短语查询里这个值换成 `phrase_count`，语义从「单词出现次数」变成「整句出现次数」，但后续路径一模一样。这条链说明 BM25 层的接口非常窄：它只认 `(fieldnorm_id: u8, term_freq: u32)` 两个数，不关心它们来自单词倒排、短语位置交集，还是别的什么 scorer——这正是它能被 `TermScorer` 与 `PhraseScorer` 同时复用的原因。

再看数据形态的几次变换：查询对象里只有一个 `Term`；`specialized_weight` 把它变成一个携带 `weight` 与 256 项表的 `TermWeight`；每段 `specialized_scorer` 把它变成持有 postings 与 fieldnorm reader 的 `TermScorer`；每次 `score` 把当前文档的 `(fieldnorm_id, term_freq)` 变成 f32 分数；TopDocs 收集器只保留前 K 个。字段长度在这个过程里被压过两次：写索引时 token 数经 `fieldnorm_to_id` 变成一字节，构造缓存时这个字节经 `id_to_fieldnorm` 解回近似长度——两次都不是无损的，但 BM25 对误差不敏感。

## 关键取舍

**固定公式 vs 可配置相似度。** tantivy 把 `K1`、`B` 写成常量，换来跨索引可比与零运行期分支；Lucene 允许替换 `Similarity` 实现，换来按语料调参的自由。选前者等于把「分数语义稳定」放在「检索质量可调」前面——对以搜索为唯一能力的库，这是合理的默认。

**统计现算 vs 持久化。** `Searcher` 的三个统计方法每次查询遍历所有段累加，永远新鲜、没有陈旧统计的概念，代价是段数多时重复开销。主核的 catalog 会把统计持久化到系统表，由 `ANALYZE` 刷新，查询便宜但有陈旧风险。tantivy 选了「不可变段 + 查询期现算」这一侧，与「段落盘后只读」的整体架构一致。

**256 项查表 vs 每文档现算。** 表在构造期花 256 次浮点运算，换来每文档省掉一次乘法和一次除法。段内 `average_fieldnorm` 恒定是这个优化成立的前提；一旦允许 provider 按文档改变统计，表就得重建。

**近似 fieldnorm vs 精确长度。** 一字节非单射映射有误差且写明了「永远不高于真实长度」，换来每文档固定一字节。BM25 的长度项本来就钝，这点误差对排序的影响小于节省下来的内存带宽。

**保守上界 vs 紧上界。** `max_score` 用现实中不存在的 `tf = 2_013_265_944`，保证永不剪错；代价是剪枝力度偏弱。对 Top-K 查询，漏结果的代价远大于多算几个块。

## 边界与常见误解

**误解一：以为 `idf` 是 `ln(N/n)`。** 实际是 `ln(1 + (N - n + 0.5)/(n + 0.5))`，两边各加 0.5 做平滑。`n = N` 时 idf 不是零，`n = 0` 时不会除零。

**误解二：以为 `average_fieldnorm` 只在命中该词的文档上算。** 它是 `total_num_tokens(field) / total_num_docs()`，分母是全索引文档数、分子是该字段全部 token 数。test 里专门注释「average fieldnorm is over the entire index, not necessarily the docs that are in the posting list」。

**误解三：以为 256 项缓存里装的是完整分数。** 它只装 `k1 × (1 - b + b × dl / avgdl)`，即 tf 分母；`term_freq` 每文档变化，不能缓存。

**误解四：以为 `boost_by` 会重建缓存或改 idf。** 它只把 `weight` 乘一个因子，`cache` 是 `Arc` 克隆，`idf_explain` 也原样保留。解释树里的 idf 仍是 boost 前的值。

**误解五：以为 `score` 关闭时完全没有 BM25 对象。** 仍有 `Bm25Weight`，只是走 `<no score>` 解释与 `average_fieldnorm = 1.0`，分数恒为 1.0；同时倒排读取降级成 `Basic` 省掉词频。

**误解六：以为短语查询用单个词的词频打分。** 它用 `phrase_count`（短语在文档中出现的次数）当 `term_freq`，但 idf 是各短语词 idf 之和，走的是 `for_terms` 的多词分支。

**误解七：以为 `max_score` 是可达到的上界。** 它用 `FIELD_NORMS_TABLE` 末项当词频，现实中不可能；这是刻意的保守值，用来保证剪枝不漏结果。

**误解八：以为 `doc_freq` 是从某个全局统计表里读的。** `Searcher::doc_freq` 每次遍历 `segment_readers()` 累加，没有缓存；`Bm25StatisticsProvider` 允许替换实现，但默认路径不做任何持久化。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/query/bm25.rs` | `Bm25Weight` | 四个字段的定义与打分入口 |
| `src/query/bm25.rs` | `Bm25StatisticsProvider` | 三项统计的可替换来源 |
| `src/query/bm25.rs` | `idf` | 平滑 idf 公式与 `assert!(doc_count >= doc_freq)` |
| `src/query/bm25.rs` | `for_terms` | 单词/多词两条 idf 汇总路径 |
| `src/query/bm25.rs` | `compute_tf_cache` | 构造 256 项 tf 分母表 |
| `src/query/bm25.rs` | `score` / `tf_factor` | 热路径的乘法与查表 |
| `src/query/bm25.rs` | `max_score` | 用理论极值做保守上界 |
| `src/query/term_query/term_query.rs` | `TermQuery` | 查询配方与 `specialized_weight` |
| `src/query/term_query/term_weight.rs` | `TermWeight` | 每段构造 scorer 与剪枝入口 |
| `src/query/term_query/term_scorer.rs` | `TermScorer` | 取 fieldnorm 与词频并打分 |
| `src/query/phrase_query/phrase_weight.rs` | `PhraseWeight` | 短语复用 `Bm25Weight` |
| `src/core/searcher.rs` | `Searcher` | 统计 provider 的默认实现 |
| `src/fieldnorm/reader.rs` | `FieldNormReader` | 一字节 fieldnorm 与常量回退 |

## 参考

- [tantivy 源码：src/query/bm25.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/query/bm25.rs)：`Bm25Weight`、idf、tf 缓存与 explain 的完整实现。
- [tantivy ARCHITECTURE.md](https://github.com/quickwit-oss/tantivy/blob/main/ARCHITECTURE.md)：打分不可配置的架构声明。
- [Okapi BM25 的 Wikipedia 条目](https://en.wikipedia.org/wiki/Okapi_BM25)：词频饱和与长度归一的公式背景。
- [Lucene 的 BM25Similarity 实现](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/search/similarities/BM25Similarity.html)：平滑 idf 与 `explain` 格式的同源对照。

## 与主核 / AI 的关系

主核 `engine/db/` 的代价估算与 tantivy 的 BM25 处在同一个位置——都是「用统计量把候选排序」——但一个是可插的、持久化的，一个是固定的、现算的。

1. **常量即契约。** `K1 = 1.2`、`B = 0.75` 写死，让分数跨版本可比；给 agent 设计评分函数时，固定常数能消除一整类「同一份数据不同配置结果不同」的复现问题。
2. **把与输入无关的部分提前算完。** `weight` 与 256 项表在构造期算一次，热路径只剩查表与乘除。凡是能在初始化阶段折叠的计算，都不该留在每文档的循环里。
3. **统计的口径必须写进断言。** `assert!(doc_count >= doc_freq)` 让 provider 实现错误立刻暴露；`average_fieldnorm` 用全索引口径这件事如果没有单测注释，极容易被误读成「只在命中文档上算」。
4. **上界宁松勿错。** `max_score` 用一个不可达的极值，保证 Block-WAND 剪枝不会漏结果；任何基于上界的优化都应先证明上界安全，再追求紧度。
5. **解释与计算必须同源。** `score` 与 `explain` 读同一个 `cache` 项，避免「分数对但解释错」这种最难排查的 bug；AI 系统给出可解释分数时，解释应当从计算过程中顺带产出，而不是另写一份。
