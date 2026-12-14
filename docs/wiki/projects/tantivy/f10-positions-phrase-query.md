---
project: tantivy
feature: positions-phrase-query
title: positions 与短语查询：按顺序匹配的短语搜索
page_type: feature
schema_version: 2
refs:
  - path: src/positions/serializer.rs
    symbols: [PositionSerializer, write_positions_delta, flush_block, close_term, bit_widths]
  - path: src/positions/reader.rs
    symbols: [PositionReader, open, read, load_block, advance_num_blocks]
  - path: src/postings/segment_postings.rs
    symbols: [SegmentPostings, append_positions_with_offset]
  - path: src/query/phrase_query/phrase_query.rs
    symbols: [PhraseQuery, new, set_slop, phrase_weight]
  - path: src/query/phrase_query/phrase_weight.rs
    symbols: [PhraseWeight, phrase_scorer_danger, fieldnorm_reader]
  - path: src/query/phrase_query/phrase_scorer.rs
    symbols: [PhraseScorer, intersection, intersection_count_with_slop, phrase_match, compute_phrase_match]
---

# positions 与短语查询：按顺序匹配的短语搜索

## 先讲个场景

用户在搜索框里输入带引号的 `"the art of war"`，期望只返回这四个词**连续按序出现**的文档——如果一篇文章里只是零散提到 the、art、of、war 四个词，不该命中。这叫短语查询，它和普通的词袋查询有本质区别：词袋只关心「有哪些词」，短语还关心「词在文档里的先后顺序与相邻关系」。

要做到这一点，索引阶段必须额外记下每个词在每篇文档里的**位置**（第几个 token）。tantivy 在普通倒排表之外再写一份 `.pos` 文件：对每个 term，按文档顺序记录它每次出现的位置增量，用与倒排同样的 128 位打包块压缩。查询阶段 `PhraseQuery` 把短语拆成一个个 term，先取各自的倒排表做文档交集，再对交集里的每篇文档读位置序列，按「对齐后相等」判定短语是否真的出现。

这一页讲清楚：位置怎么序列化进 `.pos` 文件、`PositionReader` 怎么跳块读取、`PhraseScorer` 怎么用位置交集训证顺序、slop 参数怎么放宽相邻要求、以及字段没开 positions 时短语查询为什么被 schema 层直接拒绝。

## 一句话职责

`PositionSerializer` 把每个 term 的位置增量按 128 一块位打包写进 `.pos` 文件；`PhraseWeight` 为每个短语词取 `WithFreqsAndPositions` 的倒排，`PhraseScorer` 在文档交集内读各词位置序列、用带偏移的交集验证顺序与相邻，命中后用 BM25 对短语次数打分。

## 机制是什么

### 位置是倒排之外的第三份数据

ARCHITECTURE.md 把倒排索引描述成两级结构：`Term → TermInfo` 与 `TermInfo → Posting`。位置是挂在这条链上的第三份数据——`TermInfo.positions_range` 指向 `.pos` 文件里这个 term 专属的字节区间。`InvertedIndexReader::read_postings_from_terminfo` 只有在请求选项含 positions 时才按这个区间建 `PositionReader`，否则位置数据完全不读。这带来一个明确的成本模型：不开短语查询的索引可以完全不写 `.pos` 文件（字段级开关 `set_indexing_options` 控制），省下可观空间；一旦要用短语查询，位置开销就不可避免。

### 位置存的是增量，不是绝对位置

一篇文档里 `war` 出现在 token 位置 12、45、99，序列化时不会存 12、45、99 三个绝对数，而是存 12、33、54 三个增量（相对上一个出现位置）。读取时 `SegmentPostings::append_positions_with_offset` 用 `cum += *output_mut` 累加还原成绝对位置。这与倒排表存 DocId 增量是同一种思路：增量把数值范围压小，位打包才有效。

### 128 块 + 位打包 + 尾块 varint

`PositionSerializer` 复用了 postings 的 `BlockEncoder`：满 128 个位置用 `compress_block_unsorted(&block, false)` 位打包（位置 0 合法，所以不能减一编码），不足 128 的尾巴用 `compress_vint_unsorted` 变长编码。每个 term 收尾时 `close_term` 写「位打包块数」的 VInt、每块的位宽字节数组、再写压缩数据。读取端 `PositionReader::open` 读第一个 VInt 得到块数，把头部的位宽区与数据区分开。

<figure class="wiki-viz" data-viz="tantivy-positions-phrase-array" data-kind="array-segments" data-title="position 文件中每个 term 的位置序列"></figure>

## 数据结构长什么样

### `.pos` 文件里一个 term 的布局

`PositionSerializer::close_term` 依次写三段：

| 段 | 内容 | 谁产生 |
|---|---|---|
| 块数 | VInt（位打包块数） | `VInt(self.bit_widths.len())` |
| 位宽数组 | 每块 1 字节位宽 | `self.bit_widths` |
| 压缩数据 | 满块位包 + 尾部 varint | `self.positions_buffer` |

`written_bytes()` 在写 term 前后各调一次，差值就是 `TermInfo.positions_range` 的长度。多个 term 的位置数据在同一字段的 `.pos` 文件里首尾相接，`TermInfo.positions_range.start` 是每个 term 的入口。

### `PositionReader` 的游标状态

`PositionReader` 持有 `bit_widths` 与 `positions` 两段 `OwnedBytes`，加一个 `block_decoder`。三个游标量：`block_offset` 是当前加载块第一个位置的绝对下标（初始为 `i64::MAX`，表示还没加载），`anchor_offset` 是 `positions` 字节流当前锚点对应的位置下标，`original_*` 两份副本用于 `reset()`。跳块时 `advance_num_blocks(n)` 把 n 块的位宽求和、跳过 `sum_bits * 128 / 8` 字节、`anchor_offset += n * 128`——跳过整块只需要读位宽字节，不解压数据。

### `PostingsWithOffset` 的位置偏移包装

`PhraseScorer` 不直接读 term 的位置，而是把每个 term 的 postings 包进 `PostingsWithOffset { offset, postings }`。它的 `positions(output)` 调 `postings.positions_with_offset(self.offset, output)`——在累加还原绝对位置后，每个位置再统一加上 `offset`。这个 offset 来自构造时的 `max_offset - 该词的短语下标`：第一个词偏移最大、最后一个词偏移 0。这样一来，**原本相邻的位置经过偏移后恰好相等**——比如短语 "the art of war" 里，`the` 在位置 5、`art` 在 6、...，各自偏移后落到同一个值，位置交集就能直接验证短语。

### 位宽数组为什么单独放

`PositionReader::open` 读的第一个 VInt 是位打包块数，随后把数据切成「位宽区」与「压缩数据区」。位宽单独成区而不是塞进每块头部，是为了跳块时能只读几个字节就算出要跳多少字节：`advance_num_blocks` 把前 n 个块的位置位宽求和，乘 128 再除 8 就得到要跳的字节数。如果位宽藏在压缩块头里，跳过一块就得先读那块的头，跳一千块要一千次随机读取；现在位宽区是连续字节，顺序扫描即可。这与 postings 把跳表单独成区是同一种「把导航元数据与数据分离」的思路。

### `Intersection` docset 的双层角色

`PhraseScorer` 的 `intersection_docset` 是 `Intersection<PostingsWithOffset<..>, PostingsWithOffset<..>>`。它同时承担两件事：作为 `DocSet` 推进到「所有短语词都出现」的文档（粗粒度），以及作为位置来源——`docset_mut_specialized(i).positions()` 取出第 i 个词在当前文档的位置（细粒度）。一个结构服务两个阶段，避免维护两套游标。它的 `size_hint` 还会按短语词数打折（`size_hint() / (10 * num_terms)`），反映「所有词都出现」远多于「真正构成短语」这一事实。

### `PhraseScorer` 的字段

`phrase_scorer.rs` 里 `PhraseScorer` 持有：`intersection_docset`（各词倒排的交集，作为 DocSet 推进）、`num_terms`、`left_positions` / `right_positions` 两个位置缓冲、`phrase_count`、`fieldnorm_reader`、`similarity_weight_opt`、`slop`、`left_slops` / `slops_buffer` / `positions_buffer`（slop 累计用）。它实现了 `DocSet`（`advance` / `seek` / `doc`）与 `Scorer`（`score`）。

<figure class="wiki-viz" data-viz="tantivy-positions-phrase-steps" data-kind="step-machine" data-title="短语 scorer 逐文档检查位置递增"></figure>

## 怎么实现的

### 第一步：建索引时记录位置增量

分词器产出 token 时，每个 token 带 position 属性。对某个 term 的每次出现，`PositionSerializer::write_positions_delta` 接收位置增量（相对上一次出现），把增量填进 128 大小的 `block`，满了就 `flush_block`。满块用位打包，尾块用 varint。字段的 `.pos` 文件路径由段组件决定，`TermInfo.positions_range` 记录每个 term 在这份文件里的字节区间。

### 第二步：短语查询的构造期校验

`PhraseQuery::new_with_offset_and_slop` 要求至少两个 term、全部属于同一字段，按 offset 排序。`phrase_weight` 在构造 weight 时读字段 schema，检查 `field_type().get_index_record_option().has_positions()`；若为 false，直接返回 `TantivyError::SchemaError("Applied phrase query on field …, which does not have positions indexed")`。这个校验发生在构造 scorer **之前**——坏查询在建 weight 阶段就被拒，不会拖垮搜索线程。

### 第三步：为每篇候选文档取位置

`PhraseWeight::phrase_scorer_danger` 为每个短语词调 `inverted_index(field).read_postings(term, WithFreqsAndPositions)`，若任一词不存在返回 `None`（短语不可能命中）。然后 `PhraseScorer::new_danger` 把每个 postings 包成带偏移的 `PostingsWithOffset`，构造 `Intersection` 作为 docset——只有同时包含所有短语词的文档才进入位置验证。这个「先文档交集、后位置验证」的两阶段过滤避免了在不含某词的文档上白读位置。

### 第四步：位置对齐验证顺序

`compute_phrase_match` 取第 0 个 postings 的位置进 `left_positions`，然后对每个中间词调它的 `positions` 进 `right_positions`，再用 `intersection(&mut left_positions, &right_positions)` 求交集——因为位置已经过偏移，相邻词的位置值相等，交集中剩下的就是「满足相邻顺序」的起点。任一步交集为空立即返回，当前文档被判为不命中；最后与末词的位置再交一次，得到最终命中位置集合。slop=0（默认）时要求严格相邻，`intersection` 用双指针在线性时间内求两个有序数组的交。

### 第五步：slop 放宽相邻要求

`set_slop(value)` 允许词之间隔几个其他词。此时 `compute_phrase_count` 走 `intersection_count_with_slop`：两个位置差的绝对值 `abs_diff <= slop` 就算匹配，并用 `left_slops` 记录已消耗的 slop 预算，保证多词短语的累计间隔不超过 slop。源码注释说明：互换两个词算消耗 2（每个词移动 1 位），所以 "A B" 配 slop=1 不命中 "B A"，配 slop=2 才命中。slop 是「预算」而非「每个间隔的上限」，这是理解其行为的关键。

### 第六步：命中后打分

`phrase_match` 在打分开启时调 `compute_phrase_count` 得到短语在当前文档出现的次数，存进 `phrase_count`；`Scorer::score` 用 `fieldnorm_reader.fieldnorm_id(doc)` 取字段长度 id，交给 `similarity_weight.score(fieldnorm_id, phrase_count)` 算 BM25 分数——注意参与 BM25 的 term_freq 是短语出现次数，不是单个词的次数。打分关闭时 `phrase_exists` 只判存在性，分数恒为 1.0。

### 第七步：推进与 danger 协议

`PhraseScorer::advance` 循环调 `intersection_docset.advance()`，对每个新文档跑 `phrase_match()`，直到命中或文档集耗尽（`TERMINATED`）。`seek_danger` 实现快速跳转的 danger 协议：交集跳到目标后若短语不命中，返回 `SeekLowerBound(target + 1)` 让上层继续调 seek_danger，而不是在当前位置反复扫描。`new_danger` 在构造时就用这个协议定位到第一个命中位置。

<figure class="wiki-viz" data-viz="tantivy-positions-phrase-flow" data-kind="flow-chart" data-title="位置不连续时短语判定失败的分支"></figure>

## 一次操作里数据怎么变

以文档「the quick art of war」为例，位置依次是 the=0、quick=1、art=2、of=3、war=4。查询短语 `"art of war"`，三个词的 offset 分别是 0、1、2，max_offset=2，所以偏移分别是 2、1、0。

| 步 | 动作 | 数据 |
|---|---|---|
| 1 | 读 `art` 位置 | [2] + 2 = [4] |
| 2 | 读 `of` 位置 | [3] + 1 = [4] |
| 3 | intersection([4],[4]) | [4]（相等，保留） |
| 4 | 读 `war` 位置 | [4] + 0 = [4] |
| 5 | intersection([4],[4]) | [4]，短语命中，count=1 |

再看反例文档「war of art」：war=0、of=1、art=2。偏移后 `art`=[2]+2=[4]，`of`=[1]+1=[2]，intersection([4],[2]) 为空——第二步就判定不命中，直接跳下一个文档。这就是「war of art 不命中 art of war」的具体机制：偏移让相邻关系变成数值相等，顺序错了或隔了词就对不上。

slop=1 时，文档「art quick of war」（art=0、of=2、war=3）：`art`+2=2，`of`+1=3，abs_diff=1 ≤ slop，记一次匹配并消耗 1 预算；`war`+0=3，与 3 相等，累计预算 1 ≤ 1，命中。而「art x of y war」隔了两个词，累计预算 2 > 1，不命中。

### 一个容易忽略的细节

`PostingsWithOffset` 的 offset 是 `max_offset - offset`，即第一个词偏移最大、末词偏移 0。这个方向不能反：它让所有词的位置「向末尾对齐」。若反过来（首词 0、末词最大），相邻关系依然相等但方向反了，交集数学上仍成立——tantivy 选这个方向是因为 `Intersection` 的文档推进与位置对齐共用一套逻辑，统一到末词基准更简洁。

### 位置读取的块内定位

`SegmentPostings::append_positions_with_offset` 先算 `read_offset = block_cursor.position_offset() + 当前块内前面所有文档的词频之和`。`position_offset()` 来自倒排跳表记录的「到本块为止的词频总和」，加上块内累积词频，就得到这个 term 在当前文档的位置序列在其位置流里的起点。`PositionReader::read(offset, output)` 检查 offset 是否落在已加载块内（block_offset..block_offset+128），不在就按 `(offset - anchor_offset) / 128` 算要跳几块，`advance_num_blocks` 只更新字节游标、`load_block` 才解压一块。位置读取因此是「顺序友好」的：短语查询在交集文档上单调推进，位置 offset 也单调，块的命中率很高。

### 为什么先做文档交集是必要条件

假设短语有 4 个词，每个词出现在 10% 的文档里。若逐文档读位置验证，命中 4 个词的文档比例约为万分之一，但每个候选都至少要读第一个词的位置；更糟的是若不先做交集，就得对每篇含第一个词的文档去读其余三个词的位置，绝大多数会在中途因「这个词在这篇文档里不存在」而失败。`Intersection` 先用倒排交出「同时含全部词」的文档集合，才把昂贵的位置读取限制在极小候选集上——这是短语查询性能的关键所在。

## 关键取舍

**存位置 vs 不存。** 位置数据显著增大索引（常见膨胀 30%–100%），换来短语查询与高亮能力；字段级 `set_indexing_options` 让用户按字段决定是否值得。只做关键词过滤的字段关掉位置能省大量空间。

**增量 + 128 块 vs 绝对位置数组。** 增量让位打包有效，128 块与 postings 共用编码器；代价是读取时要累加还原、跳块要读位宽。对顺序扫描位置的短语查询，块结构几乎不增加成本反而省空间。

**先文档交集后位置验证 vs 逐文档读位置。** 两阶段过滤避免在不含全部短语词的文档上白读位置；代价是维护一个 Intersection docset。对稀疏短语（大多数文档不含全部词）收益巨大。

**slop 预算 vs 固定间隔。** 累计预算允许「一处隔两词、另一处相邻」这类灵活匹配，比「每个间隔必须 ≤ k」更符合人对短语宽容的直觉；代价是语义更复杂，源码注释专门解释互换成本为 2。

## 边界与常见误解

**误解一：以为短语查询只靠倒排表就能做。** 不能。倒排表只给文档与词频，顺序信息在 `.pos` 文件里；没开 positions 的字段根本无法做短语查询。

**误解二：以为位置存的是绝对 token 下标。** 存的是相对上一次出现的增量，读取时累加还原。

**误解三：以为位置块也减一编码。** 不减。位置 0 是合法值，`compress_block_unsorted(&block, false)` 用原值打包；词频才用减一编码。

**误解四：以为 slop 是每个相邻间隔的上限。** 不是，是整句短语的累计预算。互换两个词消耗 2 的预算。

**误解五：以为没匹配短语的文档也会参与打分。** 不会。`compute_phrase_match` 任一步交集为空就返回，`advance` 跳到下一个文档。

**误解六：以为短语 BM25 用的是单词词频。** 用的是 `phrase_count`（短语在文档中出现的次数），不是任一词的总频率。

**误解七：以为位置读取一定解压全部位置。** 不是。`PositionReader::read` 按 offset 跳块，只解压包含所需位置的块，跨块时按 128 推进。

**误解八：以为 slop>0 一定更慢很多。** 增量成本主要在位置交集的累计预算计算（`intersection_count_with_carrying_slop`），文档交集阶段不受影响；对短短语影响有限。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/positions/serializer.rs` | `PositionSerializer` | 位置增量写入 128 块与尾块 |
| `src/positions/reader.rs` | `PositionReader` | 按 offset 跳块读位置 |
| `src/postings/segment_postings.rs` | `append_positions_with_offset` | 累加还原并施加短语偏移 |
| `src/query/phrase_query/phrase_query.rs` | `PhraseQuery` | 构造校验与 positions 开关检查 |
| `src/query/phrase_query/phrase_scorer.rs` | `PhraseScorer` | 位置交集、slop 与短语打分 |

## 参考

- [tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`src/positions` 与 `src/query/phrase_query` 下的实现。
- [tantivy ARCHITECTURE.md](https://github.com/quickwit-oss/tantivy/blob/main/ARCHITECTURE.md)：倒排索引与位置数据的分层说明。
- [Elasticsearch 的 phrase query 与 slop 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/query-dsl-match-query-phrase.html)：同类短语匹配与 slop 语义的对照。
- [Okapi BM25 的 Wikipedia 条目](https://en.wikipedia.org/wiki/Okapi_BM25)：短语出现次数如何进入评分公式。

## 与主核 / AI 的关系

主核的全文检索若只建词袋倒排，就无法回答「按顺序出现」这类问题；tantivy 用额外的位置列补齐了这块能力。

1. **能力开关要在 schema 层显性化。** 位置数据贵但有用，tantivy 把这个选择交给字段级 indexing 选项，并在构造期拒绝无位置的短语查询。AI 特征库设计类似的可选索引（如向量与标量混合）时，也应把能力开关放在声明层、在使用期显式报错。
2. **两阶段过滤是通用优化。** 先用廉价结构（文档交集）缩小候选，再用昂贵数据（位置序列）精验。这个模式同样适用于「先向量粗排 Top-K，再精确重排」的多阶段检索。
3. **有损与无损要分清。** 位置必须精确存增量，fieldnorm 可以有损近似——同一套索引里不同数据按各自需求选择编码策略，是「按数据形状设计压缩」的又一例证。
