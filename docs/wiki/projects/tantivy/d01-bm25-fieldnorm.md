---
project: tantivy
feature: bm25-fieldnorm
title: BM25 打分与单字节 fieldnorm
page_type: feature
schema_version: 1
refs:
  - path: src/query/bm25.rs
    symbols: [Bm25Weight, Bm25StatisticsProvider, idf, compute_tf_cache, cached_tf_component]
  - path: src/fieldnorm/code.rs
    symbols: [id_to_fieldnorm, fieldnorm_to_id, FIELD_NORMS_TABLE]
  - path: src/fieldnorm/reader.rs
    symbols: [FieldNormReader, fieldnorm_id]
  - path: src/query/term_query/term_scorer.rs
    symbols: [TermScorer, block_max_score, fieldnorm_id, term_freq]
---
## 一句话职责

用固定常量 k1=1.2、b=0.75 的 BM25 公式给文档打分，并把「字段长度」压成一字节的 fieldnorm 以省下每文档 3 字节。

## 机制是什么

**打分不可配置，是刻意的产品决定。** ARCHITECTURE.md 原文：「The relevance score implemented in the tantivy is not configurable. Tantivy uses the same score as the default similarity used in Lucene / Elasticsearch, called BM25.」两个参数写死在文件顶部：`const K1: Score = 1.2;` 与 `const B: Score = 0.75;`。

**idf 用 Lucene 的平滑形式。** `idf(doc_freq, doc_count)` 的实现是 `let x = ((doc_count - doc_freq) as Score + 0.5) / (doc_freq as Score + 0.5); (1.0 + x).ln()`，即 `ln(1 + (N-n+0.5)/(n+0.5))`。函数开头有一句 `assert!(doc_count >= doc_freq, "{doc_count} >= {doc_freq}")`——统计口径错就直接 panic，不给静默错误答案的机会。`for_one_term` 里还把公式原文写进 `Explanation`：「idf, computed as log(1 + (N - n + 0.5) / (n + 0.5))」，并附上 n 与 N 两个常量。

**统计量来自一个可替换的 provider。** `Bm25StatisticsProvider` 有三个方法：`total_num_tokens(field)`、`total_num_docs()`、`doc_freq(term)`。trait 文档：「The standard implementation is a [Searcher] but you can also create your own to adjust the statistics.」——这给「跨索引统一打分」留了口子。`Searcher` 的实现是把各段的数字相加。

**四项相乘被折叠成两部分。** `score(fieldnorm_id, term_freq) = self.weight * self.tf_factor(fieldnorm_id, term_freq)`，其中 `weight` 在构造时算好为 `idf * (1.0 + K1)`；`tf_factor = term_freq / (term_freq + norm)`，`norm` 来自一张按 `fieldnorm_id` 索引的 256 项缓存表。所以每个文档的打分只剩一次乘法、一次除法。

**`tf_factor` 的分母缓存按 fieldnorm_id 打表。** `cached_tf_component(fieldnorm, average_fieldnorm) = K1 * (1.0 - B + B * fieldnorm / average_fieldnorm)`，`compute_tf_cache(average_fieldnorm)` 对 0..256 每个 id 算一次，包成 `Arc<[Score; 256]>`。因为段内 `average_fieldnorm` 是常量，这 256 个值一次算完可反复用。注意它**不**含 `term_freq`，只有与 fieldnorm 相关的部分被缓存——名字里的 `cached_tf_component` 指的是「tf 公式里可缓存的那一半」。

**fieldnorm 是一字节查表，不是精确长度。** `src/fieldnorm/code.rs` 的 `id_to_fieldnorm(id) = FIELD_NORMS_TABLE[id as usize]`，反向 `fieldnorm_to_id(fieldnorm)` 用 `FIELD_NORMS_TABLE.binary_search(&fieldnorm).unwrap_or_else(|idx| idx - 1) as u8`。`FieldNormReader` 的文档说明：「Each fieldnorm is approximately compressed over one byte. We refer to this byte as `fieldnorm_id`.」「It is imprecise, and equal or lower than the actual number of tokens.」

**表是分段构造的：40 以内原值、之后近似等比。** ARCHITECTURE.md 说「The fieldnorm is therefore compressed. Values up to 40 are encoded unchanged.」实表前 41 项是 0..40，接着是 42、44、46、48、50、52、54、56、60、64、68…，越往后间距越大，末项是 `2_013_265_944`。单测 `test_fieldnorm_byte` 里给出了构造公式：`IDENTITY_PART = 24`，之后 `decode_field_norm_exp_part` 用低 3 位做尾数、高位做指数：`(bits | 8) << (shift - 1)`。

**对不上是允许的，映射天然不单射。** `fieldnorm_to_id` 的文档直接写「(This function is not injective)」；`binary_search` 失败时取 `idx - 1` 即「向下取整到表里不超过它的最大值」。单测断言 `fieldnorm_to_id(41) == 40`、`fieldnorm_to_id(42) == 41`、`fieldnorm_to_id(u32::MAX) == 255`。

## 怎么实现的

**构造 `Bm25Weight` 有三条路径，区别只在于要不要 `Explanation`。** `for_terms` 支持多词（短语）：先断言所有 term 属于同一字段（`assert_eq!(term.field(), field, "All terms must belong to the same field.")`），再取 `total_num_tokens`、`total_num_docs`，`average_fieldnorm = total_num_tokens as Score / total_num_docs as Score`；单词走 `for_one_term`，多词则把各词 `idf` 求和 `idf_sum` 后 `Explanation::new("idf", idf_sum)`。`for_one_term_without_explain` 与 `new_without_explain` 走 `idf_explain: None`，省掉构造 explain 字符串的开销。

**boost 只是改 `weight`，缓存整份克隆。** `boost_by(boost)` 在 `boost == 1.0` 时直接 `self.clone()`，否则返回新结构体：`weight: self.weight * boost`，`cache` 与 `average_fieldnorm` 原样克隆（`Arc` 克隆是引用计数）。所以「同一字段上多个词的 boost 不同」不会重复建缓存。

**`max_score` 是一个刻意的保守上界。** `self.score(255u8, 2_013_265_944)`——用「最大 fieldnorm id + 表里的最大 fieldnorm 值」当 `term_freq`。这不是真实可达的上界（文档不可能有 20 亿次词频），但它一定 ≥ 任何真实分数，因此可以安全用于剪枝。`BlockSegmentPostings::block_max_score` 在拿不到块内 max 时就用它兜底。

**块级 max score 是「建索引时算、查询时读」的预计算。** `TermScorer::block_max_score` 注释：「At index time, we store the (fieldnorm_id, term frequency) pair that maximizes the ...」——写入时对每块找让 BM25 最大的组合，写进跳表；查询时 `SkipReader::block_max_score(bm25_weight)` 直接用它算，不必解码整块。最后一块（vint 尾块）没有这个信息，只能退化成整体上界。

**`explain` 逐层还原公式。** `Bm25Weight::explain` 构造三层 `Explanation`：顶层「TermQuery, product of...」，明细里依次挂 `(K1+1)`、idf 的 explanation、以及 tf 的「freq / (freq + k1 * (1 - b + b * dl / avgdl))」，每层都用 `add_const` 标注 `freq`、`k1`、`b`、`dl`、`avgdl` 的实际取值。注释写：「The explain format is directly copied from Lucene's. (So, Kudos to Lucene)」。

**`TermScorer` 把三个输入凑齐。** `term_freq()` 来自倒排块，`fieldnorm_id()` 来自 `self.fieldnorm_reader.fieldnorm_id(self.doc())`，两者一起交给 `similarity_weight.score(...)`。`explain()` 里也是同样两个值，保证「打分」与「解释」永远同源。

**fieldnorm 支持常量模式，省掉整张表。** `FieldNormReader` 内部是 `ReaderImplEnum::{FromData(OwnedBytes), Const { num_docs, fieldnorm_id, fieldnorm }}`。`constant(num_docs, fieldnorm)` 会先把 `fieldnorm` 压成 id 再解回近似值，注释：「The fieldnorm will be subjected to compression as if it was coming from an array-backed fieldnorm reader.」——即常量路径与数组路径给出完全一致的分数。

**字段级容器让「每字段一张表」变成一次切片。** `FieldNormReaders` 包一个 `CompositeFile`，`get_field(field)` 从复合文件里切出该字段的字节流再 `FieldNormReader::open`。于是每字段每文档恰好 1 字节，段内总量 = 字段数 × 文档数。

## 关键取舍

**源码事实：** `src/query/bm25.rs` 的 `K1 = 1.2`、`B = 0.75`、`idf` 的 `assert!(doc_count >= doc_freq, ...)`、`tf_factor` 的 `term_freq / (term_freq + norm)`、`max_score` 用 `(255u8, 2_013_265_944)`、`explain` 注释「directly copied from Lucene's」；`src/fieldnorm/code.rs` 的 `FIELD_NORMS_TABLE` 末项 `2_013_265_944`、`fieldnorm_to_id` 的 `unwrap_or_else(|idx| idx - 1)`、单测里 `IDENTITY_PART = 24` 的构造公式；`src/fieldnorm/reader.rs` 的「approximately compressed over one byte」「equal or lower than the actual number of tokens」「(This function is not injective)」；`src/query/term_query/term_scorer.rs` 的块内 max 组合注释。

**架构推论：** 把「可缓存的公式部分」与「每文档变化的 term_freq」分离，是这张 256 项表存在的全部理由：段内 `average_fieldnorm` 恒定，缓存就能跨文档复用。

**架构推论：** 用非单射映射压 fieldnorm，等于承认「BM25 对长文档的区分度本来就钝」：与其精确存 4 字节，不如承认近似、把误差写成文档保证（永远 ≤ 真实值）。

**架构推论：** `max_score` 取理论最大值而非实际最大值，是「宁可少剪枝也不能剪错」的安全取向：剪枝不优只是慢，剪错就是丢结果。

**架构推论：** 打分不可配置牺牲了调参自由度，换来「分数可跨版本、跨索引比较」与「没有运行期分支」；对搜索库来说，这是把「可复现」放在了「可调优」前面。

**而有一处主核明显更强：统计信息的持久化与刷新。** 主核 `engine/db/` 把表/列的统计写进 catalog 并由 `ANALYZE` 显式刷新，规划器能读到「这个值的选择性是多少」；tantivy 的 `total_num_tokens` 与 `doc_freq` 是每次查询现场累加各段的（`Searcher::doc_freq` 遍历所有 `segment_reader`），既没有缓存也没有「统计已过期」的概念，段数多时这是一笔纯重复开销。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/query/bm25.rs` | `Bm25Weight` | 折叠后的打分器（weight + 256 项缓存） |
| `src/query/bm25.rs` | `Bm25StatisticsProvider` | 三项统计的可替换来源 |
| `src/query/bm25.rs` | `idf` | `ln(1 + (N-n+0.5)/(n+0.5))` 与口径断言 |
| `src/query/bm25.rs` | `cached_tf_component` | `k1 * (1 - b + b*dl/avgdl)` 单项 |
| `src/query/bm25.rs` | `compute_tf_cache` | 按 fieldnorm_id 预生成 256 项 |
| `src/fieldnorm/code.rs` | `FIELD_NORMS_TABLE` | 256 项近似长度表 |
| `src/fieldnorm/code.rs` | `id_to_fieldnorm` | 一字节 → 近似 token 数 |
| `src/fieldnorm/code.rs` | `fieldnorm_to_id` | 近似 token 数 → 一字节（向下取整） |
| `src/fieldnorm/reader.rs` | `FieldNormReader` | 每文档一字节的读取器（含常量模式） |
| `src/fieldnorm/reader.rs` | `fieldnorm_id` | 取某文档的 fieldnorm 字节 |
| `src/query/term_query/term_scorer.rs` | `TermScorer` | 把 tf 与 fieldnorm 交给 Bm25Weight |
| `src/query/term_query/term_scorer.rs` | `block_max_score` | 块级上界（Block-WAND 用） |
| `src/query/term_query/term_scorer.rs` | `fieldnorm_id` | 当前文档的 fieldnorm 字节 |
| `src/query/term_query/term_scorer.rs` | `term_freq` | 当前文档的词频 |

## 参考

- [tantivy 源码：src/query/bm25.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/query/bm25.rs)
- [tantivy 源码：src/fieldnorm/code.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/fieldnorm/code.rs)
- [BM25 的 Wikipedia 条目（Okapi BM25）](https://en.wikipedia.org/wiki/Okapi_BM25)
- [Lucene 的 BM25Similarity 实现](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/search/similarities/BM25Similarity.html)
- [Lucene 的 SmallFloat 字节编码（tantivy 表的同源思路）](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/util/SmallFloat.html)

## 与主核 / AI 的关系

tantivy 的 BM25 层与主核 `engine/db/` 的「代价估算」处在同一位置——都是「用统计量把候选排序」——但一个把公式固定、统计现算，一个把统计持久化、代价模型可插。

**其一，`Bm25StatisticsProvider` vs 统计目录。** 前者是运行期 trait，每次查询重算；后者是 catalog 里持久化的统计，`ANALYZE` 才更新。前者永远新鲜但每次付代价，后者有陈旧风险但查询便宜。

**其二，一字节 fieldnorm vs 直方图/MCV。** tantivy 用非单射映射把长度压到 1 字节，牺牲精度换固定空间；主核用直方图与高频值列表描述分布，空间大但能支撑选择性估算。

**其三，`max_score` 保守上界 vs 区间上界。** tantivy 的上界一定安全但偏松；主核的代价估算可以偏松也可以偏紧，偏紧会导致计划选错但不会丢结果——两者容忍的误差方向不同。

**其四，不可配打分 vs 可插代价模型。** tantivy 把「分数不可配」当契约，保证跨版本可比；主核允许替换代价函数，因为规划质量依赖具体数据分布。

**其五，解释的三层分解 vs `EXPLAIN` 的输出。** `Explanation` 与 `EXPLAIN` 都是「把打分/代价拆开给人看」，但 tantivy 的 `explain` 只对单文档单查询生效（`Query::explain`），主核的 `EXPLAIN ANALYZE` 能覆盖整棵计划树并带实际耗时。

对 agent 工程的 5 条启示：其一，**把「可缓存的公式部分」与「每输入变化的部分」显式分离**，这是所有打表优化的通用套路；其二，**近似要写明误差方向**，「equal or lower than the actual」比「approximate」有用得多；其三，**统计口径错就 panic**，`assert!(doc_count >= doc_freq)` 让错误在原地暴露；其四，**上界宁可松不可错**，剪枝优化的收益永远小于漏结果的代价；其五，**统计该不该持久化是个产品决策**：现算保证新鲜、持久化保证便宜，两者不能同时要。
