---
project: tantivy
feature: term-dictionary-fst
title: FST 词典与 TermInfo 块存储
page_type: feature
schema_version: 1
refs:
  - path: src/termdict/mod.rs
    symbols: [TermDictionary, TermDictionaryBuilder, TermOrdinal, DictionaryType, TermMerger]
  - path: src/termdict/fst_termdict/termdict.rs
    symbols: [TermDictionary, TermDictionaryBuilder, ord_to_term, term_ord, FST_VERSION, term_info_from_ord]
  - path: src/termdict/fst_termdict/term_info_store.rs
    symbols: [TermInfoStore, TermInfoStoreWriter, BLOCK_LEN, bitpack_serialize, write_term_info]
  - path: src/postings/term_info.rs
    symbols: [TermInfo, postings_range, positions_range]
---
## 一句话职责

把「Term 到 TermInfo」的一次查找拆成两级地址换算：先用有限状态转换器把 Term 换成排序序号，再用序号取定长块里的元信息。

## 机制是什么

**倒排索引的入口是一张函数表。** `src/termdict/mod.rs` 的模块文档原文：「The term dictionary main role is to associate the sorted `Term`s to a `TermInfo` struct that contains some meta-information about the term.」而实现方式是两级：「Internally, the term dictionary relies on the `fst` crate to store a sorted mapping that associate each term to its rank in the lexicographical order.」例子给得很具体：字典含 "abba"、"bjork"、"blur"、"donovan" 时，`TermOrdinal` 分别是 0、1、2、3。

**`TermOrdinal` 就是一个 `u64` 类型别名。** 注释「Position of the term in the sorted list of terms.」FST 里存的值不是文件偏移，而是序号——这一点是整条设计的地基：序号是稠密的整数，后续 TermInfo 可以按块位打包；如果存偏移，就只能存稀疏的大数。

**数字类型的 Term 也走同一张表，靠编码保序。** 模块文档写明：`u64` 用 `BigEndian` 表示以保证「lexicographical order matches the natural order of integers」；`i64` 用连续映射 `val - i64::MIN` 转成 `u64`；`f64` 用保序映射转 `u64`。结论是「所有类型比较大小都等价于比较字节串」，词典层不需要知道字段类型。

**词典有两种实现，靠 feature 切换。** `DictionaryType` 枚举只有 `Fst = 1` 与 `SSTable = 2`；`CURRENT_TYPE` 在非 `quickwit` feature 下是 `Fst`，在 `quickwit` 下是 `SSTable`。`TermDictionary::open` 从文件尾部切 4 字节读类型，一旦与编译期 `CURRENT_TYPE` 不符就报错，错误文案是「Unsupported dictionary type, compiled tantivy with {CURRENT_TYPE:?}, but got {dict_type:?}」。源码里留了 `// TODO in the future this should become an enum of supported dictionaries`，坦白这是过渡态。

**文件布局是「FST 主体 + TermInfo 存储 + 12 字节页脚」。** `TermDictionary::open` 先 `split_from_end(12)`，读 `footer_size: u64` 与 `version: u32`，校验 `version != FST_VERSION (1)` 就报「Unsupported fst version」；接着按 `footer_size` 从主体尾部切出 TermInfo 存储，剩下前面那段才是 FST。

**TermInfo 是三个字段的定长结构。** `TermInfo { doc_freq: u32, postings_range: Range<usize>, positions_range: Range<usize> }`。`FixedSize::SIZE_IN_BYTES = 3 * u32 + 2 * u64` = 28 字节，注释解释了为什么不担心浪费：「This is large, but in practise, `TermInfo` are encoded in blocks and only the first `TermInfo` of a block is serialized uncompressed. The subsequent `TermInfo` are delta encoded and bitpacked.」

## 怎么实现的

**写入必须按 key 升序，因为 FST 构建器就要求有序。** `TermDictionaryBuilder::insert` 的注释是「Inserting must be done in the order of the `keys`」，内部 `insert_key` 往 `MapBuilder` 插 `(key, self.term_ord)` 并把 `term_ord` 自增；`insert_value` 把 TermInfo 推给 `TermInfoStoreWriter`。代码里还留着两个「Horribly dangerous internal API」的 `insert_key` / `insert_value` 分离接口，警告必须严格交替调用。

**TermInfo 存储每 256 个词一条元信息。** `BLOCK_LEN = 256`，`TermInfoStoreWriter` 攒够 256 条就 `flush_block`。块内第一条 TermInfo（`ref_term_info`）原样存进元信息，其余 255 条先减掉基准偏移：`term_info.postings_range.start -= ref_term_info.postings_range.start`，位置范围同理。

**位宽按块内最大值现算。** `flush_block` 里算 `postings_end_offset`、`positions_end_offset`、`max_doc_freq` 三个上界，再用 `compute_num_bits` 得 `postings_offset_nbits`、`positions_offset_nbits`、`doc_freq_nbits` 写入 `TermInfoBlockMeta`。所以「一个块用几个 bit 存偏移」是数据决定的，不是固定格式。`bitpack_serialize` 把三个值按各自位宽依次 `bit_packer.write`，块尾还补写 postings 与 positions 的结束偏移，最后 `bit_packer.flush` 对齐到字节。

**每块元信息的偏移是「块在 TermInfo 存储内的字节偏移」。** `TermInfoBlockMeta` 里 `offset: self.buffer_term_infos.len() as u64`，即写完元信息后当前缓冲长度。这样 `get(term_ord)` 可以 `term_ord / BLOCK_LEN` 定位元信息、`term_ord % BLOCK_LEN` 定位块内第几条，一次随机读加一次位解包就够。

**反查（序号到词）是 FST 上的显式路径行走。** `ord_to_term(ord, bytes)` 从 `fst.root()` 出发循环：遍历当前节点的 transitions，用 `take_while(|t| t.out.value() <= ord).last()` 找最后一个不超过剩余序号的边，`ord -= transition.out.value()`、把 `transition.inp` 推入缓冲、跳到 `fst.node(addr)`；终止条件是 `ord == 0 && node.is_final()`。这个写法利用了 FST 边上的输出值是「该前缀下所有词的最小序号」，因此可以像索引一样逐级逼近。

**正查是两次查表。** `term_ord(key)` 直接 `fst_index.get(key)` 返回 `Option<TermOrdinal>`；`get(key)` 再 `.map(|ord| term_info_from_ord(ord))`。`term_info_from_ord` 只是一次 `term_info_store.get`。因此「找一个词的倒排」= FST 一次前缀遍历 + 一次定长块解包。

**空词典是有意支持的常量。** `EMPTY_TERM_DICT_FILE` 是 `Lazy<FileSlice>`：用 `TermDictionaryBuilder::create(Vec::new())` 现场建一份空词典再 `finish`，`TermDictionary::empty()` 直接打开它，省掉「空」这个特殊分支。

**区间流式读取与自动机搜索都基于同一条 stream 抽象。** `range()` 返回 `TermStreamerBuilder`，`stream()` 就是无界 range；`search(automaton)` 用 `fst_index.search(automaton)` 得到按自动机过滤的流。`TermMerger` 则把多个段的词典流合并成一份全局有序流——合并段时必须用它，因为各段的 `TermOrdinal` 只在段内有效。

## 关键取舍

**源码事实：** `src/termdict/mod.rs` 的 `DictionaryType` 只有两个值且带 `// TODO in the future this should become an enum of supported dictionaries`；`TermDictionary::open` 同时校验「字典类型」与「FST 版本」，任一对不上就硬失败；`src/termdict/fst_termdict/term_info_store.rs` 的 `BLOCK_LEN = 256`，`flush_block` 把块内 255 条 TermInfo 减去首条基准后按位宽打包；`src/postings/term_info.rs` 的 `SIZE_IN_BYTES` 注释说明「only the first TermInfo of a block is serialized uncompressed」。

**架构推论：** 「先序号再元信息」把「不定长 key 的查找」与「定长元信息的随机读」解耦，两者可以分别优化：FST 管前缀压缩与自动机，块存储管位打包。

**架构推论：** 位宽按块内最大值现算，是「局部最优压缩」：热点块（doc_freq 小）省字节，冷块多花几 bit，避免全局位数被个别大词拖高。

**架构推论：** 用编译期 feature 决定字典实现，等于「格式与二进制绑定」：同一个 index 目录，`quickwit` 编译的 tantivy 与非 `quickwit` 编译的读不了对方的词典，这换来的是两套实现都不必为对方留运行时分支。

**架构推论：** 段内序号 + `TermMerger` 的全局归并，是「局部有序、全局靠归并」的经典做法；代价是每次跨段查询都要重建归并流。

**而有一处主核明显更强：词典的统计信息与可审计性。** 主核 `engine/db/` 的 catalog 里，索引与列的统计（基数、空值数、页数）是可查的结构化元数据，`ANALYZE` 能刷新；tantivy 的词典除 `num_terms()` 与 `total_num_tokens()` 之外几乎不暴露任何分布信息，`TermInfoStore` 的块元信息（位宽、基准偏移）只在解码路径内部使用，没有对外查询接口。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/termdict/mod.rs` | `TermDictionary` | 对外门面，包住 FST 或 SSTable 实现 |
| `src/termdict/mod.rs` | `TermDictionaryBuilder` | 写入端门面，末尾补 4 字节类型 |
| `src/termdict/mod.rs` | `TermOrdinal` | `u64` 别名，词在有序表中的名次 |
| `src/termdict/mod.rs` | `DictionaryType` | Fst=1 / SSTable=2 的格式标识 |
| `src/termdict/mod.rs` | `TermMerger` | 多段词典的全局有序归并流 |
| `src/termdict/fst_termdict/termdict.rs` | `term_ord` | Term → TermOrdinal（FST get） |
| `src/termdict/fst_termdict/termdict.rs` | `ord_to_term` | TermOrdinal → Term（FST 路径行走） |
| `src/termdict/fst_termdict/termdict.rs` | `term_info_from_ord` | TermOrdinal → TermInfo |
| `src/termdict/fst_termdict/termdict.rs` | `FST_VERSION` | 词典格式版本（当前 1） |
| `src/termdict/fst_termdict/term_info_store.rs` | `TermInfoStore` | 256 词一块的元信息随机读 |
| `src/termdict/fst_termdict/term_info_store.rs` | `TermInfoStoreWriter` | 按块位打包写 TermInfo |
| `src/termdict/fst_termdict/term_info_store.rs` | `BLOCK_LEN` | 每块词数 256 |
| `src/termdict/fst_termdict/term_info_store.rs` | `bitpack_serialize` | 三字段按各自位宽打包 |
| `src/termdict/fst_termdict/term_info_store.rs` | `write_term_info` | 攒批并触发 flush |
| `src/postings/term_info.rs` | `TermInfo` | doc_freq + 两个字节范围 |
| `src/postings/term_info.rs` | `postings_range` | 倒排表在 `.idx` 内的字节区间 |
| `src/postings/term_info.rs` | `positions_range` | 位置表在 `.pos` 内的字节区间 |

## 参考

- [tantivy 源码：src/termdict/fst_termdict/termdict.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/termdict/fst_termdict/termdict.rs)
- [tantivy 源码：src/termdict/fst_termdict/term_info_store.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/termdict/fst_termdict/term_info_store.rs)
- [tantivy-fst：保序有限状态转换器](https://github.com/quickwit-oss/tantivy-fst)
- [FST 论文（Daciuk 等人的增量最小化算法）](https://www.aclweb.org/anthology/J00-1002.pdf)
- [Lucene 的 Term Dictionary 与 BlockTree](https://blog.mikemccandless.com/2013/06/build-your-own-blocktree.html)

## 与主核 / AI 的关系

tantivy 的词典层与主核 `engine/db/` 的索引查找解决同一件事——「给定 key 找到数据位置」——但 tantivy 用「有序字符串集合 + 名次」，主核用 B-tree 页加多版本键。

**其一，FST 名次表 vs B-tree 键目录。** FST 把共同前缀合并成一条边，空间随「不同前缀数」而非「词数」增长；B-tree 每个键都存一份，但支持原地插入与分裂。前者写一次只读、后者可增量改。

**其二，`TermOrdinal` 稠密整数 vs RID/页号。** 名次是 0..n 的稠密整数，因此可以位打包、可以 `term_ord / BLOCK_LEN` 直接算块号；主核的物理地址本身带空洞，取块要用页目录。

**其三，块内基准 + 位宽 vs 页内 slot 数组。** `TermInfoStore` 每 256 条设一个基准并现算位宽，与主核页里的 slot 目录同思路；差别是 tantivy 的位宽是数据驱动的，主核的 slot 是定长。

**其四，`ord_to_term` 的路径行走 vs B-tree 的父子指针回溯。** 两者都是「用子树的聚合值做二分」：FST 用边上的最小序号，B-tree 用子树的键范围。

**其五，格式版本 + 编译期 feature vs 页头校验。** tantivy 把「词典类型」与「FST 版本」写进文件并硬校验，主核用页头与校验和；两者都在防「用旧代码读新格式」。

对 agent 工程的 5 条启示：其一，**把「查找」拆成「键空间映射」与「值定位」两层**，两层可独立优化与独立演进；其二，**用稠密序号而不是物理偏移做中间值**，序号让后续一切压缩成为可能；其三，**块级元信息现算**，比全局统一参数更省字节；其四，**格式标识要写进文件而不是只认目录**，否则混版本时无法给出可读错误；其五，**反查要单独实现**，别指望正查的索引能反向用——`ord_to_term` 的路径行走是独立算法。
