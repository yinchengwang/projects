---
project: tantivy
feature: postings-block-compression
title: 128 文档块位打包与跳表
page_type: feature
schema_version: 1
refs:
  - path: src/postings/compression/mod.rs
    symbols: [COMPRESSION_BLOCK_SIZE, BlockEncoder, BlockDecoder, compress_block_sorted, compress_block_unsorted, compressed_block_size]
  - path: src/postings/block_segment_postings.rs
    symbols: [BlockSegmentPostings, decode_bitpacked_block, split_into_skips_and_postings, block_max_score]
  - path: src/postings/skip.rs
    symbols: [SkipReader, BlockInfo, decode_bitwidth, SkipSerializer]
  - path: src/index/inverted_index_reader.rs
    symbols: [InvertedIndexReader, read_postings_from_terminfo, read_block_postings_from_terminfo, total_num_tokens]
---
## 一句话职责

把一条倒排表切成 128 个文档一块，块内文档号做差分后位打包、词频单独打包，块间用跳表记录上界以便跳跃与剪枝。

## 机制是什么

**块大小是 128，来自 `BitPacker4x::BLOCK_LEN`。** `COMPRESSION_BLOCK_SIZE = BitPacker4x::BLOCK_LEN`，不是随手选的常量而是 SIMD 位打包器的固有块长（4 路 × 32 = 128）。ARCHITECTURE.md 的原话：「The posting list is organized in block of 128 documents. One block of doc ids is followed by one block of term frequencies.」

**块内编码分两种：满块位打包、尾块变长整数。** ARCHITECTURE.md 继续写：「The doc ids are delta encoded and bitpacked. The term frequencies are bitpacked.」以及「Because the number of docs is rarely a multiple of 128, the last block may contain an arbitrary number of docs between 1 and 127 documents. We then use variable int encoding instead of bitpacking.」因此一条倒排表 = 若干个满块 + 至多一个 vint 尾块。

**块压缩的字节数由位宽现算。** `compressed_block_size(num_bits) = num_bits * COMPRESSION_BLOCK_SIZE / 8`。跳表只要知道块里 doc 与 tf 各占几位，就能算出下一块从哪开始，不必存块长。`COMPRESSED_BLOCK_MAX_SIZE = COMPRESSION_BLOCK_SIZE * MAX_VINT_SIZE`，`MAX_VINT_SIZE = 5`，注释解释：「in vint encoding, each byte stores 7 bits of data, so we need at most 32 / 7 = 4.57 bytes to store a u32 in the worst case, rounding up to 5 bytes total」。

**排序块用 `strictly_sorted`，非排序块另有编码，且可选「减一编码」。** `compress_block_sorted(block, offset)` 先把 `offset == 0` 转成 `None`，注释解释「This is correct as long as we do the same when decompressing. It's required in case the block starts with an actual zero.」——因为 `BitPacker4x` 的 strictly-sorted 模式用 `None`/`Some` 区分「有没有公共前缀偏移」，若首块第一个文档号恰好是 0，直接传 0 会被误当成「无偏移」。`compress_block_unsorted(block, minus_one_encoded)` 支持把每个元素减 1 后再打包，注释说明用途：「This is useful for some values where 0 isn't a correct value, such as term frequency, but isn't correct for some usages like position lists, where 0 can appear.」——词频恒 ≥ 1，减一能省一位。

**跳表本身不存完整数据，只存「定位当前块所需的最小信息」。** `BlockInfo` 有两个变体：`BitPacked { doc_num_bits, strict_delta_encoded, tf_num_bits, tf_sum, block_wand_fieldnorm_id, block_wand_term_freq }` 与 `VInt { num_docs }`。`SkipReader` 的字段里 `last_doc_in_block`、`last_doc_in_previous_block`、`byte_offset`、`remaining_docs`、`position_offset` 全是「块级游标」，没有一条文档号。

**跳表条目长度随记录选项变化，从 5 字节起。** `read_block_info` 里：`Basic` 只读 4 字节 `last_doc_in_block` + 1 字节位宽字节 = 5；`WithFreqs` 再加 `tf_num_bits` 与 block-wand 的 `fieldnorm_id`、`term_freq` = 8；`WithFreqsAndPositions` 再加 4 字节 `tf_sum` = 12。位宽字节被 `decode_bitwidth` 拆成两部分：`delta_1 = (raw >> 6) & 1`，`bitwidth = raw & 0x1f`。

**`block_max_score` 是 Block-WAND 剪枝的依据。** 建索引时就把每块里「能让 BM25 最大」的 `(fieldnorm_id, term_freq)` 组合算好写进跳表（`write_blockwand_max(fieldnorm_id, term_freq)`），查询时 `SkipReader::block_max_score(bm25_weight)` 直接 `bm25_weight.score(block_wand_fieldnorm_id, block_wand_term_freq)`。注释点明「The block max score is available for all full bitpacked block, but no available for the last VInt encoded incomplete block.」

## 怎么实现的

**打开一条倒排表要先拆跳表区与数据区。** `split_into_skips_and_postings(doc_freq, bytes)`：若 `doc_freq < COMPRESSION_BLOCK_SIZE` 直接返回 `(None, bytes)`（只有一个尾块，不需要跳表）；否则从开头 `VInt::deserialize_u64` 读跳表长度，剩下的才是倒排数据。开头存长度而不是结尾存指针，是为了让数据区可以连续切片。

**记录选项会在打开时被降级。** `BlockSegmentPostings::open` 里若 `skip_data.len() < 8 * block_count` 就把 `record_option` 改成 `Basic`，注释举了真实场景：「This can happen for JSON field with term frequencies: text terms are encoded with term freqs, numerical terms are encoded without term freqs.」——同一个字段里不同 JSON 路径的词可能有不同编码。

**「要不要读词频」由调用方与存储方共同决定。** `freq_reading_option` 三态：`(Basic, _) => NoFreq`、`(_, Basic) => SkipFreq`、其余 `ReadFreq`。也就是说存储里有词频但调用方不需要时，解码器会**跳过**词频块（不分配、不解码），这是纯性能优化。

**块解码是「先文档后词频」的顺序解。** `decode_bitpacked_block` 先 `doc_decoder.uncompress_block_sorted(data, doc_offset, doc_num_bits, strict_delta)` 拿到消耗字节数，再从 `&data[num_consumed_bytes..]` 解词频。`doc_offset` 是块内文档号的累加基准（差分编码需要它）。

**尾块解 vint 时有一处防误判。** `decode_vint_block` 里注释：「if it's a json term with freq, containing less than 256 docs, we can reach here thinking we have a freq, despite not really having one.」因此加了 `if data.len() > num_consumed_bytes` 的保护，只有确实还有字节才解词频。

**`advance` 是纯粹的算术推进，不解码。** `BlockInfo::BitPacked` 分支里：`remaining_docs -= COMPRESSION_BLOCK_SIZE`、`byte_offset += compressed_block_size(doc_num_bits + tf_num_bits)`、`position_offset += tf_sum`。注释「position_offset += tf_sum as u64」——位置表是按词频累加的，所以跳过一整块只需要加一次 tf 总和。`VInt` 分支则把 `byte_offset` 设为 `usize::MAX` 当哨兵。

**`seek` 是线性扫跳表，`seek_block` 之后还要 `load_block`。** `SkipReader::seek(target)` 若 `last_doc_in_block() >= target` 直接返回 false（已在目标块内），否则循环 `advance()` 直到覆盖目标。`BlockSegmentPostings::seek_block` 的注释警告「Dangerous API! This calls seeks the next block on the skip list, but does not `.load_block()` afterwards.」——把「定位块」与「解码块」拆成两步，是为了让调用方能先看 `block_max_score` 再决定值不值得解码。

**`rank` 展示了这套结构真正的收益。** 它的文档注释给出了复杂度：「This jumps to the block that may contain `target` through the skip list, so no skipped block is decoded; a single block is then decoded to locate `target` within it. The cost is therefore `O(number_of_skip_list_entries)` plus one block decode, rather than `O(doc_freq)`.」实现是 `docs_before_block = doc_freq - skip_reader.remaining_docs()` 加上块内偏移。

**位置是另一条文件流，靠 `position_offset` 对齐。** `read_postings_from_terminfo` 先 `option.downgrade(self.record_option)`，只有当 `option.has_positions()` 时才去 `.pos` 切片打开 `PositionReader`。所以「要不要位置」是读侧决定的，写侧只保证有就写好。

## 关键取舍

**源码事实：** `src/postings/compression/mod.rs` 的 `COMPRESSION_BLOCK_SIZE = BitPacker4x::BLOCK_LEN`、`MAX_VINT_SIZE = 5` 及 7bit/字节的注释；`compress_block_sorted` 里 `offset == 0 => None` 的转换与其注释；`compress_block_unsorted` 的 `minus_one_encoded` 及「词频恒 ≥1、位置可能为 0」的理由；`src/postings/skip.rs` 里 `BlockInfo` 双变体、跳表条目 5/8/12 字节三档、`decode_bitwidth` 把符号位塞进高 2 位；`src/postings/block_segment_postings.rs` 里 `record_option` 的降级与 `data.len() > num_consumed_bytes` 的保护。

**架构推论：** 「128 定长块 + 位宽现算」让随机定位变成纯算术：给定块号即可算出字节偏移，无需块目录，这是全篇最关键的空间-时间交换。

**架构推论：** 「跳表存上界而非数据」使 Block-WAND 成为可能：先读跳表算上界、低于阈值整块跳过，一次跳表读换 128 条文档的解码。

**架构推论：** 「写侧存最坏、读侧按需解」把词频与位置的读取成本转嫁给查询方，让 `count`、`delete` 这类只要文档号的路径完全不解码词频。

**架构推论：** 尾块用 vint 而不是「补齐到 128 再打包」，代价是出现两种块格式（`BlockInfo` 双变体）与相应分支，收益是不为末尾几十个文档浪费几十字节。

**而有一处主核明显更强：块的校验与损坏定位。** 主核 `engine/db/` 的页带校验和与 LSN，读到坏页能明确报「哪个文件的第几页坏了」并触发恢复；tantivy 的倒排块没有任何校验和，解码出错只能表现为「文档号不单调」这类逻辑异常，`BlockInfo` 里的 `debug_assert_eq!(num_docs, self.remaining_docs)` 在 release 构建里根本不会执行。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/postings/compression/mod.rs` | `COMPRESSION_BLOCK_SIZE` | 128（BitPacker4x 块长） |
| `src/postings/compression/mod.rs` | `BlockEncoder` | 满块位打包（排序/非排序两路） |
| `src/postings/compression/mod.rs` | `BlockDecoder` | 满块解包到 `[u32; 128]` |
| `src/postings/compression/mod.rs` | `compress_block_sorted` | 文档号差分 + strictly-sorted 打包 |
| `src/postings/compression/mod.rs` | `compress_block_unsorted` | 词频/位置打包，可选减一编码 |
| `src/postings/compression/mod.rs` | `compressed_block_size` | 由位宽算块字节数 |
| `src/postings/block_segment_postings.rs` | `BlockSegmentPostings` | 块级游标（文档/词频双解码器） |
| `src/postings/block_segment_postings.rs` | `decode_bitpacked_block` | 先解文档再解词频 |
| `src/postings/block_segment_postings.rs` | `split_into_skips_and_postings` | 跳表区与数据区切分 |
| `src/postings/block_segment_postings.rs` | `block_max_score` | Block-WAND 的块上界 |
| `src/postings/skip.rs` | `SkipReader` | 跳表游标（不解码数据） |
| `src/postings/skip.rs` | `BlockInfo` | BitPacked / VInt 两种块形态 |
| `src/postings/skip.rs` | `decode_bitwidth` | 位宽字节拆成 delta 标志 + 5 位宽度 |
| `src/postings/skip.rs` | `SkipSerializer` | 写侧跳表条目构造 |
| `src/index/inverted_index_reader.rs` | `InvertedIndexReader` | 段级倒排读入口 |
| `src/index/inverted_index_reader.rs` | `read_postings_from_terminfo` | 按 TermInfo 打开倒排与位置 |
| `src/index/inverted_index_reader.rs` | `read_block_postings_from_terminfo` | 只开块级游标（不带位置） |
| `src/index/inverted_index_reader.rs` | `total_num_tokens` | 段内 token 总数（BM25 统计） |

## 参考

- [tantivy 源码：src/postings/block_segment_postings.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/postings/block_segment_postings.rs)
- [tantivy 源码：src/postings/skip.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/postings/skip.rs)
- [bitpacking crate 的 SIMD 位打包实现](https://github.com/quickwit-oss/bitpacking)
- [Block-Max WAND 论文（Ding 与 Suel）](https://dl.acm.org/doi/10.1145/1835449.1835522)
- [tantivy 作者关于倒排压缩的博客](https://fulmicoton.com/posts/behold-tantivy-part2/)

## 与主核 / AI 的关系

tantivy 的倒排块与主核 `engine/db/` 的页是同一层抽象——「定长单元 + 单元内偏移」——但一个面向「有序文档号扫描」，一个面向「随机键查找」。

**其一，128 文档块 vs 8KB 页。** 两者的定长假设都为了「地址可算」：tantivy 靠 `compressed_block_size` 从位宽推偏移，主核靠页号乘页大小。区别是 tantivy 的块长随位宽变化，主核的页大小固定。

**其二，跳表 vs 页内 slot 目录。** `SkipReader` 只存「块末文档号 + 位宽 + block max」，是稀疏索引；主核 slot 存每条记录的偏移，是稠密索引。稀疏索引更省空间，代价是块内还要一次线性/分支查找。

**其三，alive bitset 过滤 vs 可见性判断。** 倒排块里包含已删除文档，过滤发生在收集器或 `Scorer::count(alive_bitset)`；主核在索引扫描时就按 xid 判可见。前者让倒排格式不受删除影响，后者让索引不必返回无效项。

**其四，block max score vs 无等价物。** tantivy 把「本块最高分」预计算进跳表，是典型的 rank-aware 剪枝；主核的 B-tree 扫描没有「区间内最大评分」这种预聚合，只能全扫。

**其五，vint 尾块 vs 变长记录。** tantivy 为「凑不满一块」专门造了第二种格式，主核用变长 tuple 加 slot 偏移消化同问题，代价是每条记录都要存偏移。

对 agent 工程的 5 条启示：其一，**定长块是随机访问的前提**，凑不满就单独造一种格式，别为对齐浪费空间；其二，**把位宽现算而不是固定**，全局最优往往输给局部最优；其三，**跳表只存剪枝需要的信息**，别顺手存全量索引；其四，**把「定位」与「解码」拆成两个 API**，才能先看代价再决定值不值得；其五，**预计算上界给上层剪枝**，`block_max_score` 这种「写时多存一点、读时省一大片」的钩子值得在每个层级都留一个。
