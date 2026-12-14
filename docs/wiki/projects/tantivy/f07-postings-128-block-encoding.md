---
project: tantivy
feature: postings-128-block-encoding
title: postings 的 128 文档块编码：几百万 DocId 为什么只占很小磁盘
page_type: feature
schema_version: 2
refs:
  - path: src/postings/compression/mod.rs
    symbols: [COMPRESSION_BLOCK_SIZE, compressed_block_size, BlockEncoder, BlockDecoder, compress_block_sorted, compress_block_unsorted, MAX_VINT_SIZE]
  - path: src/postings/serializer.rs
    symbols: [PostingsSerializer, Block, write_block, write_doc, close_term, last_doc_id_encoded]
  - path: src/postings/block_segment_postings.rs
    symbols: [BlockSegmentPostings, decode_bitpacked_block, decode_vint_block, split_into_skips_and_postings, block_max_score]
  - path: src/postings/skip.rs
    symbols: [SkipReader, SkipSerializer, BlockInfo, read_block_info, block_max_score]
  - path: src/postings/block_search.rs
    symbols: [kary_search, search_block]
  - path: src/postings/compression/vint.rs
    symbols: [compress_sorted, compress_unsorted]
---

# postings 的 128 文档块编码：几百万 DocId 为什么只占很小磁盘

## 先讲个场景

一个热门词（比如 `the`）出现在一百万篇文档里。如果每个 DocId 用 4 字节的 `u32` 直接存，倒排表就要 4MB；而这还只是这一个词。真实索引里几百万个词项各自的文档列表加起来，体积会是灾难性的。tantivy 的实测做法是：把 DocId 排序后做差分，再按块位打包——一百万个稠密 DocId 常常压到几百 KB，而且查询时还能按块跳读，不必逐个文档对齐。

这里有两个必须同时满足的目标。第一，**压缩比**：稀疏或稠密的 DocId 列表都要省空间，所以先差分（把绝对编号变成增量）再按「这一块里最大增量需要几位」位打包。第二，**可跳读**：查询 `A AND B` 时不能把两个词的所有文档逐个 next 对齐，必须能一次跳过整块。tantivy 的答案是固定块长 128（来自 `BitPacker4x::BLOCK_LEN`），块内位打包、块间跳表记录「块末 DocId + 位宽 + 块内最高分」。尾部不足 128 的文档用变长整数（varint）编码，避免为几个文档硬填一个整块。

这一页讲清楚这套编码：差分包怎么算位宽、128 这个数从哪来、尾部 varint 分支为什么必要、以及跳表怎样支撑块间跳读。

## 一句话职责

`PostingsSerializer` 按 DocId 升序把文档攒进 128 大小的 `Block`，`write_block` 对 DocId 做差分后用 `BlockEncoder::compress_block_sorted` 位打包、对词频用 `compress_block_unsorted(minus_one=true)` 打包，并把「块末 DocId + 位宽 + 块最高分」写进跳表；读取侧 `BlockSegmentPostings` 用 `SkipReader` 按块定位，一次解压 128 个 DocId。

## 机制是什么

### 块长 128 来自 SIMD 位打包器

`COMPRESSION_BLOCK_SIZE = BitPacker4x::BLOCK_LEN`，即 128。这不是随便挑的数：底层 `bitpacking` crate 的 `BitPacker4x` 一次用 SIMD 压缩/解压 128 个 `u32`，块长与它的天然宽度对齐，才能一次解压一批。`compressed_block_size(num_bits)` 的公式是 `num_bits * 128 / 8`——位宽越大块越大，但永远是「位数 × 块长 / 8」。

### 差分 + 按最大值定位宽

文档列表是升序的绝对 DocId，先转成相邻差分（delta）后数值范围通常小得多。`compress_block_sorted(block, offset)` 里 `offset` 是上一块的末 DocId，它把本块第一个 DocId 也变成差分；`offset == 0` 时转成 `None`（因为块首可能真的是 0，要区分「没有基准」与「基准为 0」）。`bitpacker.num_bits_strictly_sorted(offset, block)` 算出「装下所有 delta 需要几位」，`compress_strictly_sorted` 按这个位宽打包。稀疏列表（DocId 跨度大）delta 大、位宽大；稠密列表（DocId 连续）delta 小、位宽小——这就是「稀疏 DocId 列表为什么压缩比高」的反面：真正省空间的是**局部稠密**，差分后每个 delta 只需几位。

### 词频单独打包，且减一编码

词频（term frequency）不是单调的，用 `compress_block_unsorted` 打包。因为词频至少是 1，`minus_one_encoded = true` 让每个值先减一再编码，能省一位（数值范围从 `[1, MAX]` 变成 `[0, MAX-1]`）。源码注释解释了这个技巧：0 对词频不是合法值，所以可以安全地用「存 value-1」换来更窄的位宽；但位置列表里 0 合法，就不能这么干。写入顺序是「先 DocId 包、紧接词频包」——`decode_bitpacked_block` 里先 `uncompress_block_sorted` 解 DocId，拿到消耗字节数，再从剩余字节里解词频。

### 尾部不足 128 用 varint

`write_doc` 每来一个文档就往 `Block` 里塞，满了（128）才 `write_block`。`close_term` 收尾时若 block 非空（文档数不是 128 的整数倍），走 `compress_vint_sorted` / `compress_vint_unsorted` 用变长整数编码剩下的几个。这是关键的取舍：若强行用固定块长硬填，得给不足的槽位塞哨兵或补齐值，既浪费空间又让解码复杂；varint 让「3 个文档的 term」只花几个字节。代价是尾块没有跳表信息、也没有块最高分——`SkipReader` 对 `BlockInfo::VInt` 直接返回 `None`，`BlockSegmentPostings::block_max_score` 对未加载的尾块只能退回 `bm25_weight.max_score()` 这个保守上界。

### 跳表让 AND 查询跳过整块

`write_block` 每次把「块末 DocId + doc_num_bits + strict_delta 标记 + tf_num_bits」写进 `SkipSerializer`，存在独立的 skip 数据区。查询时 `SkipReader` 用 `read_block_info` 读出这些字段，`last_doc_in_block()` 给出块末 DocId。AND 查询比较两个 posting 游标的当前块末 DocId：谁小就整块跳过去——跳一块只需比较块首/块末，不必逐个文档对齐。`block_max_score` 还让 WAND 用「块内最高分」判断整块能否跳过：若块上界低于当前 Top-K 门槛，整块不算。

<figure class="wiki-viz" data-viz="tantivy-postings-128-block-array" data-kind="array-segments" data-title="一个 posting 块里 DocId delta 包与词频包的两段布局"></figure>

### 它不解决什么

- **不压缩单个文档。** 块是最小解压单位，哪怕只要块里一个 DocId，也得整块解压 128 个。
- **尾块不参与 WAND 剪枝。** 变长编码的尾块没有块最高分信息，只能用全局上界。
- **不存绝对 DocId。** 只存 delta，读时必须按块累加还原；随机跳到某个 DocId 需要从头扫到所在块。
- **不压缩位置表。** positions 是另一套 varint 编码，块编码只管 DocId 与词频。

### 上下游是谁

- **上游**：`PostingsWriter` 按 term 收集 DocId + 词频，`PostingsSerializer::write_doc` 逐个喂入块。
- **核心**：`BlockEncoder` / `BlockDecoder` 做位打包与解压；`SkipSerializer` / `SkipReader` 维护跳表。
- **下游**：`BlockSegmentPostings` 提供块级游标；`SegmentPostings` 在其上做逐文档迭代；`TermScorer` 用 `block_max_score` 做 WAND 剪枝；`boolean_weight` 用块跳读做交集。

## 数据结构长什么样

### Block 与 PostingsSerializer

```rust
struct Block {
    doc_ids: [DocId; COMPRESSION_BLOCK_SIZE],
    term_freqs: [u32; COMPRESSION_BLOCK_SIZE],
    len: usize,
}
```

`Block` 是固定大小的两个数组加长度；`append_doc` 写入并递增长度，`is_full()` 判断 `len == 128`，`last_doc()` 断言满块后返回最后一个 DocId。`PostingsSerializer` 持有 `last_doc_id_encoded`（上一块末 DocId，作为本块差分的基准）、`block_encoder`、`block`、`postings_write`（倒排字节缓冲）、`skip_write`（跳表）、`mode`（Basic/Freq/Positions）、`fieldnorm_reader` 与 `bm25_weight`（用于算块最高分）。

### 三档跳表块信息

`BlockInfo` 有两个变体。`BitPacked` 记录 `doc_num_bits`、`strict_delta_encoded`、`tf_num_bits`、`tf_sum`、`block_wand_fieldnorm_id`、`block_wand_term_freq`——这些是块内解压与 WAND 剪枝所需的全部元信息。`VInt { num_docs }` 用于尾块，只记文档数。位宽字段 `decode_bitwidth` 从 1 字节解出 doc 位宽与 strict 标记；`read_block_info` 读出块末 DocId（4 字节）与位宽字节，再按 mode 决定后续读多少字节。Basic 模式只读 5 字节（4 字节末 DocId + 1 字节位宽）；带词频时再读 `tf_num_bits`，带位置时还读 `tf_sum`，带 WAND 时读 fieldnorm_id 与 term_freq。每种 mode 的跳过长度在 `read_block_info` 里算成 `advance_len`，保证跳表能顺序读到下一块。

### 为什么块最高分在写入期算

`write_block` 里那段遍历块内所有 (doc, tf) 算 BM25 tf 因子的代码只在写入期跑一次。它依赖三个东西：`bm25_weight`（由 term_doc_freq、段文档数、平均字段长度构造）、`fieldnorm_reader`（按 doc 取字段长度）、块内词频。取最大的 (fieldnorm_id, tf) 组合存进跳表，查询期 `block_max_score()` 只需一次 `bm25_weight.score(fieldnorm_id, tf)` 就得到块上界。若改到查询期算，每次查询都要为每块重扫 128 个文档——WAND 剪枝本身是为了省算力，把统计搬到查询期会适得其反。

### Block 的两个数组为什么分开

`doc_ids` 与 `term_freqs` 是两个独立的定长数组，而不是一个结构体数组。原因是编码路径不同：DocId 严格单调走 `compress_block_sorted` 用基准差分，词频无序走 `compress_block_unsorted` 减一编码。分开存才能各自选最优编码，写进文件也是「先 DocId 包、紧接词频包」两段。解码时 `decode_bitpacked_block` 用第一个包返回的 `num_consumed_bytes` 定位第二个包的起点——两段首尾相接，不需要额外偏移表。

### 编码后的字节排布

一个 term 的 posting 数据在文件里的顺序是：若为满块数 ≥1，先写一个 varint 的 skip 数据长度，再写 skip 数据，最后写所有 postings 块。每个块内是「DocId 位包 + 词频位包」；尾块是「varint DocId 序列 + varint 词频序列」。`read_block_info` / `last_doc_in_block()` 给跳读用，`position_offset` 记录到当前块为止的词频总和，供位置表定位。

| 段 | 内容 | 何时写 | 谁读它 |
|---|---|---|---|
| skip 长度 | varint | doc_freq ≥ 128 | `split_into_skips_and_postings` |
| skip 数据 | 每块元信息 | 每个满块 | `SkipReader::read_block_info` |
| 满块 | DocId 位包 + 词频位包 | 每 128 文档 | `decode_bitpacked_block` |
| 尾块 | varint DocId + 词频 | 收尾不足 128 | `decode_vint_block` |

### skip 数据的整体前缀

`close_term` 在 doc_freq ≥ 128 时会在文件最前面写「skip 数据长度的 varint」，再写整个 skip 区，最后写所有 postings 块。读取侧 `split_into_skips_and_postings` 反过来：先读这个 varint 得到 `skip_len`，再把字节流切成 skip 区与 postings 区。这么设计让 reader 不需要知道块数就能定位 postings 起点——长度自描述。若 doc_freq < 128，`split_into_skips_and_postings` 直接返回 `(None, bytes)`，整个 posting 就是一段 varint，没有任何跳过信息。

<figure class="wiki-viz" data-viz="tantivy-postings-128-block-steps" data-kind="step-machine" data-title="序列化器把有序 DocId 变成 delta 再位打包的步骤"></figure>

## 怎么实现的

### 第一步：攒块

`write_doc(doc_id, term_freq)` 调 `block.append_doc`，块满就 `write_block()`。攒块的意义是让差分与位打包有个固定窗口：只有凑够 128 个，才值得算一次位宽、写一次跳表条目。块内 DocId 由上游保证升序（term 收集阶段按 DocId 顺序喂入），这是 `compress_block_sorted` 的严格单调前提。

### 第二步：差分与位宽

`write_block` 先调 `compress_block_sorted(self.block.doc_ids(), self.last_doc_id_encoded)`。基准是上一块末 DocId：第一个块基准 0，之后每块基准是前一块最后一个绝对 DocId。位打包器对 `[基准, doc0, doc1, ...]` 算严格单调递增序列的最小位宽，然后按该位宽把每个 delta 写成定长位串。位宽记录进跳表（`skip_write.write_doc(last_doc_id, num_bits)`），写进 postings 缓冲的是打包后的字节。`last_doc_id_encoded` 随即更新为本块末 DocId，成为下一块基准。

### 第三步：词频减一打包与块最高分

若 `term_has_freq`，用 `compress_block_unsorted(freqs, true)` 减一位打包，字节追加到 DocId 包后面，`tf_num_bits` 写进跳表。若 mode 还带 positions，`skip_write.write_total_term_freq(sum_freq)` 记录块内词频总和，让位置表能定位。若有 `bm25_weight` 与 `fieldnorm_reader`，遍历块内每个 (doc, tf) 算 BM25 的 tf 因子，取最大那对 (fieldnorm_id, tf) 作为块最高分写进跳表——这一步在写入期完成，查询期只读，是 WAND 剪枝的基础。

### 第四步：收尾的 varint 分支

`close_term` 里未填满的块走 `compress_vint_sorted` / `compress_vint_unsorted`。varint 每字节 7 位数据，u32 最多 5 字节（`MAX_VINT_SIZE = 5`）；delta 小的文档只花一两字节。若 `doc_freq >= 128`，把 skip 数据长度以 varint 写在最前面，再写 skip 数据，最后写 postings 缓冲；否则没有 skip 区，整个 posting 只有 varint 尾块。

### 第五步：读取侧的拆包与跳读

`BlockSegmentPostings::open` 调 `split_into_skips_and_postings`：doc_freq < 128 时 `(None, bytes)`，否则读开头的 varint 长度切出 skip 区。`SkipReader::new` 按 doc_freq 与 mode 初始化：满块走 `BlockInfo::BitPacked` 并立即 `read_block_info()`，尾块走 `VInt`。`FreqReadingOption` 按 (record_option, requested_option) 决定 `NoFreq`/`SkipFreq`/`ReadFreq`——查询不需要词频时根本不解词频包，省一半解压。

### 第六步：块内定位

`decode_bitpacked_block` 先解 DocId 包（拿到消耗的字节数），再解词频包。块内的二分查找由 `block_search.rs` 的 `kary_search` / `search_block` 完成：在 128 个已解压 DocId 里找目标位置，用 K 叉搜索减少比较次数。`SegmentPostings` 的 `seek` 用跳表先跳到目标所在块，再块内定位——这正是「跳过整块只需比较块首 DocId」的落点。

### 第七步：WAND 与交集怎么受益

`block_max_score()` 优先用跳表里的块最高分（`SkipReader::block_max_score`），若当前块未加载则手动算已加载块的分数，都没有就退回 `bm25_weight.max_score()` 上界。布尔交集里 `BooleanWeight` 按块推进：比较各 posting 的 `last_doc_in_block()`，把落后的游标整块前推，而不是逐文档 next。位打包让块解压成 128 个连续 u32 的数组，块内 AND 可以用位运算批量做——这就是「块是最小计算单位」的含义。

### 第八步：为什么这个设计省空间又快

空间上：delta 把绝对编号压到局部小值，位宽由块内最大值决定，稠密块每文档只需几位；词频减一又省一位；尾块 varint 不留空洞。速度上：跳表让查询跳过整块，块内一次 SIMD 解压 128 个值，位图交集批量算。两者共用同一个 128 块边界——压缩单位与计算单位对齐，是这套编码最核心的设计决定。

### 位宽是怎么算出来的

`compress_block_sorted` 里那句 `num_bits_strictly_sorted(offset, block)` 是压缩比的真正来源。它不假设「DocId 是 u32 就要 32 位」，而是扫描本块所有 delta，找出最大值，再取能装下它的最小位数。首块基准 0，delta 是绝对 DocId；后续块基准是上一块末 DocId，delta 是「离上一块多远」。这意味着同一个 posting 列表里，不同块的位宽可以不同——文档密集的段位宽小，稀疏段位宽大。位宽写进跳表（`skip_write.write_doc(last_doc, num_bits)`），所以读取端解压某块前先拿到它的位宽，不需要读整块才知道怎么解。这种「每块自描述位宽」的设计让块可以独立解压，是跳读的前提。

严格单调的假设也在这里发挥作用：既然 delta 都非负且有序，`compress_strictly_sorted` 能用一个更紧的编码——它把「第一个值相对 offset」也纳入差分，且知道序列不会再回头。`compress_block_unsorted`（词频走这条）没有这个假设，只能按普通位打包。两条路径一个省得多、一个更通用，调用方按数据形状选择。

### 跳表条目的字节布局

`read_block_info` 先从跳表数据里读 4 字节的 `last_doc_in_block`，再读 1 字节经 `decode_bitwidth` 拆出 `doc_num_bits` 与 `strict_delta_encoded`。之后按 `skip_info`（Basic / Freq / Positions）决定继续读多少：Basic 只需 5 字节；带词频再读 `tf_num_bits`；带位置再读 4 字节 `tf_sum`；带 WAND 再读 `block_wand_fieldnorm_id`（1 字节）与 `block_wand_term_freq`（4 字节）。`advance_len` 把这条记录的总长度算出来，读完后游标正好落在下一条记录的开头。这种「按 mode 变长」的记录格式让 Basic 字段的跳表最紧凑——只有频次/位置需求才多存几个字节。

`decode_bitwidth` / `encode_bitwidth` 把两个信息塞进一字节：低位存位宽、高位存 strict 标记。这个微优化在每块只省几字节，但热门词的 posting 可能有上千块，累加起来可观。源码对跳表字节数的抠门程度，反映了倒排格式「每字节都算数」的设计文化。

### 尾块为什么必须有独立的 VInt 路径

`close_term` 里的判断 `if !self.block.is_empty()` 只处理「不足 128 的尾巴」。这段文档数可能是 1 到 127——若用位打包，得先算位宽、再按位宽写 128 个槽（不足的填充），既浪费空间又让解压端要处理填充。varint 让每个文档按自身大小编码：delta 小的只占 1 字节，大的最多 5 字节（`MAX_VINT_SIZE = 5`，因为 32 位整数每 7 位一字节，向上取整是 5）。`compress_sorted` 里那个循环每字节存 7 位、最高位置 1 表示结束——这是标准的 LEB128 变体。

尾块的代价也很明确：它没有跳表条目、没有块最高分。`SkipReader` 对 `BlockInfo::VInt` 的 `block_max_score` 返回 None，`BlockSegmentPostings::block_max_score` 若块未加载只能退回全局 `bm25_weight.max_score()`——一个合法但很松的上界，剪枝效果最差。对只有几个文档的尾块，这点损失无关紧要；若强行把它凑成满块，空间浪费与填充复杂度反而更大。这是「用一点剪枝精度换空间与实现简洁」的明确取舍。

### 词频的减一编码细节

`compress_block_unsorted(block, true)` 里那个 `true` 是 `minus_one_encoded`。它先把每个词频减一存进 `block_minus_one`，再按普通位打包。词频至少是 1，所以减一后最小是 0，数值上界降低——若某块词频都在 1..16，减一后是 0..15，位宽从 4 位降到 4 位（看似没省），但若词频都恰好是 1，减一后全是 0，位宽降到 0 位，整块几乎零成本。`debug_assert!(!minus_one_encoded || !block.contains(&0))` 在调试模式守住「词频不为 0」的前提。位置列表不能用这个技巧，因为位置 0 合法——源码注释专门点了这一点。

### 解压侧的需求裁剪

`BlockSegmentPostings::open` 里 `FreqReadingOption` 的三个分支值得单独看：`(Basic, _) → NoFreq`、`(_, Basic) → SkipFreq`、`(_, _) → ReadFreq`。第一个是字段本来就没存词频；第二个是字段存了但查询方不需要，于是解压时传 `freq_decoder_opt = None`，词频包完全不碰；第三个才真正解词频。这个裁剪发生在 `decode_bitpacked_block` 的 `freq_decoder_opt` 参数上——一个 Option 决定了一半的解压工作做不做。对 `count` 这类只要 docid 不要 scoring 的查询，跳过词频解压是实实在在的延迟节省。

### block max 的三级回退

`BlockSegmentPostings::block_max_score` 有三条路径，优先级清晰：若缓存里有 `block_max_score_cache` 直接返回；否则问 `SkipReader::block_max_score`（满块的跳表有预计算值）；都没有就看当前块是否已加载——已加载就遍历 128 个 (doc, tf) 现场算最大值并缓存；连块都没加载就退回 `bm25_weight.max_score()` 全局上界。这三级从「最精确且免费」到「最松但总能给」，让 WAND 在任何状态下都有一个可用上界。源码注释明确说全局上界「is a valid upperbound」——WAND 的正确性只要求上界不小于真实分数，松一点只会少剪枝，不会漏结果。

### skip 区与 posting 区的切分

`split_into_skips_and_postings` 是读取端的第一个动作：若 `doc_freq < 128` 直接返回 `(None, bytes)`——整个 posting 就是一段 varint；否则从字节流开头读一个 varint 得到 `skip_len`，按它把流切成 skip 区与 postings 区。跳表长度自描述地写在最前面，让 reader 不必知道块数就能定位正文。`SkipReader::new` 拿到 skip 区后，若 doc_freq ≥ 128 就立即 `read_block_info()` 载入第一块的元信息——`last_doc_in_block` 与位宽在 `open()` 阶段就就绪，第一次 `shallow_advance` 可以直接比较块边界。

### 块间游走：SkipReader 的状态推进

`SkipReader` 内部维持 `last_doc_in_block`、`last_doc_in_previous_block`、`block_info`、`byte_offset`、`remaining_docs` 与 `position_offset` 六个状态。`shallow_advance(target)` 在块层面跳到「块末 DocId ≥ target」的那一块：比较 `last_doc_in_block` 与目标，不够就读下一条跳表记录，同时更新 `byte_offset`（postings 区里的块起点）与 `remaining_docs`（从当前块到列表尾的文档数）。这个推进不解压数据——只看跳表——所以跳过一千个块只花一千次小读取，不碰正文。`block_info()` 暴露当前块的类型（BitPacked 还是 VInt），`position_offset()` 给出到当前块为止的词频总和，供 positions 文件定位。

`decode_bitwidth` 把跳表里 1 字节的位宽字段拆成 `(doc_num_bits, strict_delta_encoded)`：低几位是位宽，高位是严格单调标记。后者告诉解码器用 `compress_strictly_sorted` 的逆过程还是普通 `compress` 的逆过程——两种打包格式不同，解错会读出错误 DocId。这个标记随每块存进跳表，因为同一个 term 的不同块可能走不同编码路径（比如词频有无）。

### 块内定位的 K 叉搜索

`block_search::search_block` 在已解压的 128 个 DocId 里找「第一个 ≥ target 的下标」。朴素二分需要约 7 次比较（log2(128)）；`kary_search::<K>` 用 K 叉搜索把每次比较的分支数从 2 提到 K，减少比较轮数——代价是每轮多做几次比较。因为解压后的数组在 CPU 缓存里，比较很便宜，K 叉的价值主要在处理大量块时累积。源码里 `kary_search` 的泛型参数 K 是编译期常量，让编译器能展开内层循环。`TERMINATED` 哨兵值（`u32::MAX`）填在块尾未用槽位，搜索时自然排在所有真实 DocId 之后，不需要单独判断有效长度。

### 一个 term 的字节总量估算

把各部分加起来：跳表区 = 满块数 × 每条约 5–14 字节（视 mode 而定），postings 区 = 满块数 × (doc 位宽 + tf 位宽) × 128 / 8 + 尾块 varint 字节。一个出现在一百万篇文档的词（约 7813 个满块），若 delta 平均需要 8 位、词频 4 位，postings 约 7813 × (8+4) × 16 ≈ 1.5MB——相对存绝对 DocId 的 4MB 省约 60%。词频减一、按块自定位宽、尾块不留空洞，三者共同贡献了这个压缩比。这正是「几百万 DocId 只占很小磁盘」的量化答案：不是某个神奇算法，而是「局部差分 + 每块最小位宽 + 严格单调专用打包」三件事叠在一起。

### 这套编码和 128 这个数的绑定

整条链上每一环都依赖 128：`COMPRESSION_BLOCK_SIZE` 是 `BitPacker4x::BLOCK_LEN`，位打包器一次处理 128 个整数；`Block.doc_ids` 与 `term_freqs` 是长度 128 的定长数组；跳表每满 128 个文档写一条；`block_search` 的 K 叉搜索针对 128 元素优化；尾块判定是 `doc_freq < 128`。改这个数会同时改动编码器、解码器、跳表、搜索与尾块逻辑——它不是配置，而是贯穿文件格式的结构常量。这也是为什么它绑定在底层 SIMD 位宽上而不是暴露给用户：一旦写入磁盘，格式就固定了。

<figure class="wiki-viz" data-viz="tantivy-postings-128-block-skip" data-kind="tree-ops" data-title="skip 数据在块间跳读的路径"></figure>

## 一次操作里数据怎么变

一个 term 出现在 DocId `[3, 9, 40, 200, 205, ...]`（130 个文档），词频都是 2：

| 步 | 动作 | block.len | last_doc_id_encoded | 产物 |
|---|---|---|---|---|
| 0 | 收前 128 个 write_doc | 渐增到 128 | 0（首块基准） | 无 |
| 1 | 第 128 个触发 write_block | 0（clear） | 更新为第 128 个 DocId | 满块 1：DocId 位包 + 词频位包 + 跳表条目 |
| 2 | 收剩下 2 个 write_doc | 2 | 保持 | 无 |
| 3 | close_term 走 varint 分支 | 0 | — | 尾块：2 个 varint DocId + 2 个词频 |
| 4 | 写 skip 长度 + skip 数据 + postings | — | — | 完整 term posting |

首块基准 0，delta 是 `[3, 6, 31, 160, 5, ...]`；若块内最大 delta 是 160，位宽就是 8（2^8 > 160），128 个 delta 占 128 字节——对比绝对 DocId 的 512 字节，省了四倍。尾块两个文档基准是上一块末 DocId，delta 很小，varint 只花几字节。跳表记录首块末 DocId、位宽 8、词频位宽与块最高分。

再看解码侧怎么还原这 130 个 DocId。`SkipReader::new` 发现 doc_freq ≥ 128，先 `read_block_info()` 拿到首块的 `last_doc_in_block` 与 `doc_num_bits`，据此到 postings 数据区定位首块起点。`decode_bitpacked_block` 把 128 个 delta 解进 `doc_decoder.output_array()`，同时用 `doc_offset`（即上一块末 DocId）累加还原成绝对 DocId——首块 offset 是 0，解出来就是原始的绝对序列。词频包紧接在 DocId 包后，`num_consumed_bytes` 告诉解码器从哪开始解。读完首块后，`SkipReader` 前进到下一块的跳表条目，尾块因为 doc_freq 不是 128 的整数倍而标记为 `VInt`，走 `decode_vint_block` 逐字节解出剩下两个 DocId。

### 一个块内的查询代价

AND 查询要找同时在两个 posting 列表里的文档，每个列表有 130 个文档。不用块跳读时，最坏要对齐 260 次 next；用块跳读时，比较两个 `last_doc_in_block()`，落后的游标一次推进 128 个。对只有两三个满块的小列表，收益有限；对上百万文档、上千个块的热门词，跳读把 O(文档数) 的对齐压到 O(块数)。块内定位用 `search_block` 的 K 叉搜索，在 128 个已解压值里找目标比线性扫描少若干次比较。这就是「几百万 DocId 既省空间又能快速跳到目标块」的完整含义：空间来自差分位打包，速度来自块边界对齐的跳读。

### 一个容易被误读的细节

`last_doc_id_encoded` 在 `write_block` 里被更新为 `self.block.last_doc()`（满块最后一个绝对 DocId），但传给 `compress_block_sorted` 的基准是更新**之前**的值。也就是说第一块以 0 为基准，后续每块以前一块末 DocId 为基准——差分是「相对上一块末」而不是「相对上一文档」。解码时 `uncompress_block_sorted(data, doc_offset, ...)` 用跳表里的 `last_doc_in_block()` 作为 `doc_offset` 累加还原。读代码时若把基准当成「上一文档」，会误解 delta 的还原方式。

## 关键取舍

**固定块长 vs 变长。** 128 与 SIMD 位打包器对齐，换来一次解压一批与统一跳表粒度；代价是尾块必须另走 varint，且尾块没有块最高分。

**差分 + 位宽 vs 直接 varint。** 位打包对「块内最大值小」的稠密列表压缩比极高，且解压是定长位串、SIMD 友好；varint 对稀疏小列表更省但解码是逐字节循环。tantivy 用「满块位打包 + 尾块 varint」把两者的适用区间各取所长。

**减一编码 vs 原值。** 词频至少为 1，减一省一位；位打包器只管数值，语义约束由调用方保证——`debug_assert!(!minus_one_encoded || !block.contains(&0))` 在调试模式兜底。

**块最高分写入期算 vs 查询期算。** 写入期用 `bm25_weight` 遍历块内文档取最大 tf 因子存进跳表，查询期只读一次比较；代价是写入时多一遍 BM25 计算，且块最高分依赖写入时的统计（fieldnorm、avg），所以编码与打分统计绑定。

## 边界与常见误解

**误解一：以为块长是可配参数。** `COMPRESSION_BLOCK_SIZE` 直接绑定 `BitPacker4x::BLOCK_LEN = 128`，不是配置——换块长要换底层位打包器。

**误解二：以为 DocId 存的是绝对值。** 存的是相对上一块末 DocId 的 delta，读时按块累加还原；绝对 DocId 不落盘。

**误解三：以为词频用和 DocId 一样的严格单调打包。** 不是。DocId 严格递增用 `compress_block_sorted`，词频无序用 `compress_block_unsorted`，且减一编码省一位。

**误解四：以为尾块也有块最高分。** 没有。`BlockInfo::VInt` 的 `block_max_score` 返回 None；只有满块的 `BitPacked` 才存 WAND 信息。

**误解五：以为跳表每文档一条。** 每满块一条，记录块末 DocId、位宽与块最高分。跳读比较的是块边界，不是文档边界。

**误解六：以为查询不需要词频时也要解压词频包。** 不会。`FreqReadingOption::SkipFreq` 时 `decode_bitpacked_block` 传 `freq_decoder_opt = None`，词频包完全不碰。

**误解七：以为 128 个 delta 一定占 128 字节。** 不是。块大小是 `num_bits * 128 / 8`，位宽由块内最大 delta 决定；连续 DocId 的 delta 全是 1，位宽 1，整块只要 16 字节。相邻文档越密，块越小。

**误解八：以为 `max_score` 上界只在尾块用。** 它是对「没有任何更好上界」时的保守回退。满块通常用跳表里的块最高分；只有块未加载又没缓存时 `BlockSegmentPostings::block_max_score` 才退回全局 `bm25_weight.max_score()`——这个上界一定合法，但剪枝能力最弱。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/postings/compression/mod.rs` | `COMPRESSION_BLOCK_SIZE` | 块长 128，绑定 BitPacker4x |
| `src/postings/compression/mod.rs` | `BlockEncoder` | 差分 + 位打包；sorted/unsorted 两条路径 |
| `src/postings/serializer.rs` | `PostingsSerializer` | 攒块、写块、收尾 varint |
| `src/postings/serializer.rs` | `write_block` | DocId 与词频打包 + 跳表条目 |
| `src/postings/block_segment_postings.rs` | `decode_bitpacked_block` | 读取侧解包 |
| `src/postings/skip.rs` | `SkipReader` | 块间跳读与块最高分 |
| `src/postings/block_search.rs` | `search_block` | 块内 K 叉定位 |

## 参考

- [tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`src/postings` 下的块编码、序列化与跳表实现。
- [tantivy ARCHITECTURE.md](https://github.com/quickwit-oss/tantivy/blob/main/ARCHITECTURE.md)：倒排表「两段式」结构与块压缩的设计说明。
- [Bitpacking 库（bitpacking crate）](https://docs.rs/bitpacking/latest/bitpacking/)：`BitPacker4x` 一次处理 128 个整数的 SIMD 位打包。
- [Lucene 的 posting 格式与跳表](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/codecs/lucene90/package-summary.html)：同类块编码与 skip 数据的对照。

## 与主核 / AI 的关系

主核的倒排索引用行式 KV 与位图，tantivy 用「差分 + 块位打包 + 跳表」把压缩与计算单位对齐。三条启示：

1. **压缩单位要与计算单位对齐。** 128 既是打包窗口也是跳读粒度，让解压一次就够一次块运算；设计 AI 特征存储时也应让压缩块与批量推理的 batch 对齐。
2. **把统计预计算进元数据。** 块最高分写入期算好存进跳表，查询期零成本剪枝；这是「用写入算力换查询延迟」的典型，适合读多写少的检索场景。
3. **边界情况要有独立编码路径。** 尾块 varint 让「几个文档」不浪费整个块，也让 WAND 明确知道哪些块没有上界信息——显式处理边界比硬填更省空间也更可推理。
