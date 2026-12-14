---
project: tantivy
feature: fst-termdict-ordinal
title: FST 词项字典与 term ordinal：毫秒级定位一个词的磁盘位置
page_type: feature
schema_version: 2
refs:
  - path: src/termdict/mod.rs
    symbols: [TermDictionary, TermDictionaryBuilder, TermOrdinal, DictionaryType, term_ord, ord_to_term, search]
  - path: src/termdict/fst_termdict/termdict.rs
    symbols: [TermDictionary, TermDictionaryBuilder, term_ord, ord_to_term, term_info_from_ord, FST_VERSION]
  - path: src/termdict/fst_termdict/term_info_store.rs
    symbols: [TermInfoStore, TermInfoStoreWriter, BLOCK_LEN, bitpack_serialize, write_term_info]
  - path: src/postings/term_info.rs
    symbols: [TermInfo, postings_range, positions_range]
  - path: src/index/inverted_index_reader.rs
    symbols: [InvertedIndexReader, get_term_info, read_postings_from_terminfo, read_block_postings_from_terminfo]
---

# FST 词项字典与 term ordinal：毫秒级定位一个词的磁盘位置

## 先讲个场景

一个索引里有几百万个不同的词项，用户搜一个词 `war`。如果字典是一张无序的哈希表，要么整张表常驻内存（几百万个字符串本身就是几十 MB 甚至上百 MB），要么每次查询去磁盘上线性扫描——两者都不可接受。tantivy 的做法是把词项字典做成一个 **FST（Finite State Transducer，有限状态转换器）**：它把「字符串 → 序号」的映射压成一张有向无环的状态机，公共前缀只存一份；`war` 与 `warm` 共享 `w→a→r` 这条路径，只是终点状态不同。查一个词就是从根状态沿着字符一次次跳转，走到终点读出序号，代价只跟词的长度有关，跟词典大小无关。

但光有序号还不够。用户真正要的是这个词对应的倒排表在磁盘哪个字节区间。tantivy 把这件事拆成**两跳**：第一跳 `Term → TermOrdinal`（FST 给出字典序里的位置），第二跳 `TermOrdinal → TermInfo`（一个叫 `TermInfoStore` 的数组按序号给出元信息）。`TermInfo` 里装着 `doc_freq`、`postings_range` 与 `positions_range`，于是拿着它就能直接从 `.idx` 文件切出倒排字节、从 `.pos` 文件切出位置字节，不必再查任何字典。

这一页讲清楚这套两级寻址：FST 为什么既小又能前缀查、`TermOrdinal` 是什么、第二跳为什么按 256 个词一块做差分位打包、`ord_to_term` 怎么从序号反向还原出词、以及 `DictionaryType` 的版本闸门藏着什么隐式约束。

## 一句话职责

`TermDictionary` 对外提供 `term_ord`（词 → 序号）、`get`（词 → `TermInfo`）与 `ord_to_term`（序号 → 词）；内部由 FST 负责第一跳映射、`TermInfoStore` 负责第二跳随取，`InvertedIndexReader` 拿 `TermInfo` 里的两个字节区间去切倒排与位置文件。

## 机制是什么

### 第一跳：FST 把有序词项压成状态机

`TermDictionaryBuilder::insert_key` 调 `fst_builder.insert(key, self.term_ord)`，把词的字节序列作为路径、把当前序号作为路径终点的输出值写进 FST，然后 `term_ord += 1`。关键前提是**键必须按字典序插入**——源码注释写着「Keys have to be inserted in order」，FST 的构造算法依赖这个顺序来复用前缀状态。插入完成后 FST 被冻结，不能再改；这与 tantivy「段一旦落盘就只读」的架构正好吻合：段是不可变的，词典自然也可以是不可变的。

FST 的省空间来自前缀共享与后缀复用。假设词项是 `abba`、`bjork`、`blur`、`donovan`，字典序序号分别是 0、1、2、3；`bjork` 与 `blur` 共享 `b` 状态，从那里再分叉。状态数远小于「词数 × 平均词长」，所以整张字典可以 mmap 进内存而只占虚拟地址空间，实际物理页按需载入——这正是 ARCHITECTURE.md 说的「Search should be O(1) in memory」的一块拼图。

### 第二跳：`TermOrdinal` 到 `TermInfo` 的按序数组

`TermInfoStore` 是一个按下标随机访问的数组：`get(term_ord)` 先用 `block_id = term_ord / BLOCK_LEN`（`BLOCK_LEN = 256`）定位块，再用 `inner_offset = term_ord % BLOCK_LEN` 定位块内偏移。块的首个 `TermInfo` 不压缩，直接存成 `ref_term_info`；块内其余 255 个用「相对块首的增量 + 位打包」存。这就是第二跳的全部：一个整数下标，两次除法取模，一次位解包，读出频次与两个文件区间。

为什么按 256 分块而不是每个词直接存定长 `TermInfo`？`TermInfo` 的 `SIZE_IN_BYTES` 是 `3 * u32::SIZE_IN_BYTES + 2 * u64::SIZE_IN_BYTES`——28 字节。几百万个词乘 28 字节是几十 MB；而块内差分后，偏移量的数值范围通常远小于 64 位，`compute_num_bits` 按块内最大值算出只需几位。源码注释直说：「This is large, but in practise, `TermInfo` are encoded in blocks and only the first `TermInfo` of a block is serialized uncompressed.」

### 两跳为什么分开，而不是 FST 直接存 `TermInfo`

FST 的价值在于**用公共前缀省空间**，它擅长把 key 映射到一个小整数；而 `TermInfo` 是三个定长字段的结构体，直接塞进 FST 的输出值会让每条路径的输出变长、失去紧凑性。拆成「FST 存序号 + 数组存元信息」后，序号是 u64、天然定长且单调，FST 输出格式最简单；元信息交给专门的列式存储去压。代价是查一个词要做两次随机访问（FST 一次、TermInfoStore 一次），但两次都是 mmap 上的直接寻址，没有磁盘 seek，实测代价远小于省下的内存。

### `TermInfo` 同时指向倒排与位置

`TermInfo` 的三个字段是 `doc_freq: u32`、`postings_range: Range<usize>`、`positions_range: Range<usize>`。前者是含这个词的文档数，后两个是 `.idx` 与 `.pos` 文件里的字节区间。`InvertedIndexReader::read_postings_from_terminfo` 先 `option.downgrade(self.record_option)` 把请求选项降级到字段实际索引的档位，再按 `term_info.postings_range` 切出倒排字节交给 `BlockSegmentPostings::open`；只有 `option.has_positions()` 时才按 `positions_range` 切出位置字节交给 `PositionReader::open`。一次字典命中就把后面所有读取入口都拿到了——这就是「顺藤摸瓜」的起点。

### 有序性贯穿三层

整条链上每一层都依赖「有序」：FST 要求键按字典序插入；`TermOrdinal` 定义为词在有序列表里的位置，因此天然连续从 0 开始；`TermInfoStore` 按 ordinal 当下标，才能随机访问。用户的查询词无论何时来，索引侧的这三个结构在段构建期就已固定。反过来说，任何需要「插入新词到已有 FST 中间」的需求都会破坏这个前提——所以 tantivy 不提供在线改词典，只提供整段重写（合并）。

<figure class="wiki-viz" data-viz="tantivy-fst-termdict-ordinal-tree" data-kind="tree-ops" data-title="FST 前缀状态机如何逐字符走到 term"></figure>

## 数据结构长什么样

### 词典文件的三段布局

`TermDictionaryBuilder::finish` 的写入顺序是：先让 `fst_builder.into_inner()` 产出 FST 主体字节；接着用 `CountingWriter` 包住同一个文件，写入 `TermInfoStore::serialize` 的结果，记下它消耗了多少字节作为 `footer_size`；再写 `footer_size`（u64）与 `FST_VERSION`（u32）。外层 `src/termdict/mod.rs` 的 `TermDictionaryBuilder::finish` 还会在这之后追加一个 `CURRENT_TYPE as u32`（`DictionaryType::Fst = 1`，quickwit feature 下是 `SSTable = 2`）。于是文件尾巴是「term info 区 | footer_size | 版本 | 字典类型」，`open` 时反向拆包。

`TermDictionary::open` 先 `split_from_end(12)` 拿出最后 12 字节，解出 `footer_size` 与 `version`，校验 `version != FST_VERSION` 就报 `Unsupported fst version`；然后 `main_slice.split_from_end(footer_size)` 把主体切成 FST 区与 term info 区，分别交给 `open_fst_index` 与 `TermInfoStore::open`。注意外层 `mod.rs::open` 还要先读 4 字节的 `DictionaryType` 并比对 `CURRENT_TYPE`，不匹配报 `Unsupported dictionary type`。两道版本闸门一个管 FST 格式、一个管字典实现类型。

### `TermInfoBlockMeta` 的定长头

每个 256 词块在 `block_meta_bytes` 里有一条 `TermInfoBlockMeta`，字段依次是 `offset: u64`、`ref_term_info: TermInfo`、`doc_freq_nbits: u8`、`postings_offset_nbits: u8`、`positions_offset_nbits: u8`。它的 `SIZE_IN_BYTES = u64::SIZE_IN_BYTES + TermInfo::SIZE_IN_BYTES + 3`。`offset` 指向该块压缩数据在整个 `term_info_bytes` 里的起点；三个位宽字段（`doc_freq_nbits`、`postings_offset_nbits`、`positions_offset_nbits`）是块内三个字段各自的位宽，由 `compute_num_bits` 在写入期按块内最大值算出。

取词时 `deserialize_term_info(data, inner_offset)` 用这三个位宽算地址：`posting_start_addr = num_bits * inner_offset`（其中 `num_bits` 是三位宽之和），`positions_start_addr = posting_start_addr + postings_offset_nbits`，`doc_freq_addr = positions_start_addr + positions_offset_nbits`。三个字段在每个槽里按「postings 增量、positions 增量、doc_freq」的顺序交错存放，`extract_bits` 用 `LittleEndian::read_u64` 读 8 字节再移位掩码取值。这种「按位宽算偏移」的布局让块内任意一项都能 O(1) 定位，不必从头解包。

### 块内差分的具体做法

`TermInfoStoreWriter::flush_block` 把 `term_infos[1..]` 里每个 `postings_range.start` 与 `positions_range.start` 都减去 `ref_term_info` 的对应 start，得到相对块首的增量；再用块内最后一项的 end 减块首 start 得到 `postings_end_offset` 与 `positions_end_offset`（这两个是「下一段的起点」，作为隐式结束边界）。`bitpack_serialize` 按 `postings_offset_nbits / positions_offset_nbits / doc_freq_nbits` 的顺序写三个值，最后补写两个 end offset，再 `bit_packer.flush` 把块对齐到字节边界。读取端 `deserialize_term_info` 用「下一项的起点」当本项的终点，从而省掉单独存 end 字段。

### 三层结构的职责边界

| 结构 | 所在文件 | 存什么 | 谁读它 |
|---|---|---|---|
| FST | `fst_termdict/termdict.rs` 的 `fst_index` | term 字节 → `TermOrdinal` | `term_ord` / `ord_to_term` / `search` |
| `TermInfoStore` | `fst_termdict/term_info_store.rs` | ordinal → `TermInfo`（分块位打包） | `term_info_from_ord` |
| `TermInfo` | `postings/term_info.rs` | 频次 + 两个文件区间 | `InvertedIndexReader` |

<figure class="wiki-viz" data-viz="tantivy-fst-termdict-ordinal-steps" data-kind="step-machine" data-title="Term 到 TermOrdinal 再到 TermInfo 的两跳"></figure>

### 序号为什么是 u64 而不是 u32

`pub type TermOrdinal = u64;`（`src/termdict/mod.rs`）。词典可能超过 2^32 个词吗？实践上很少，但 FST 的输出值本身就是变长整数，用 u64 免去溢出边界。`ord_to_term` 里 `ord -= transition.out.value()` 也是 u64 减法，循环条件是 `ord != 0 || !node.is_final()`——两者配合保证「走到一个终止状态且剩余序号归零」才成功。

### 空词典也走真实文件

`TermDictionary::empty()` 不是造一个空壳结构，而是用 `EMPTY_TERM_DICT_FILE` 这个 `Lazy<FileSlice>`：它在首次访问时用 `TermDictionaryBuilder::create(Vec::new()).finish()` 真的写出一份空词典字节，再 `TermDictionary::open` 解包。这样「空索引」与「有数据的索引」走完全相同的打开路径，避免为特例写另一套读逻辑。

<figure class="wiki-viz" data-viz="tantivy-fst-termdict-ordinal-struct" data-kind="struct-layout" data-title="TermInfo 里的 doc_freq 与 posting 偏移"></figure>

## 怎么实现的

### 第一步：建索引时按序插入词与元信息

`TermDictionaryBuilder::insert(key, value)` 一次调用做两件事：`insert_key(key)` 写 FST 的 key→ordinal 映射，`insert_value(value)` 调 `term_info_store_writer.write_term_info(term_info)` 把元信息追加进第二跳数组。两者必须成对，否则 ordinal 与 term info 就对不上——源码把这两个 API 标成「Horribly dangerous internal API」，明确要求调用方「systematically alternating calls to insert_key and insert_value」，并推荐直接用 `insert`。`term_ord` 在 `insert_key` 里自增，因此第 N 个插入的词的序号就是 N，`TermInfoStore` 里第 N 个 term info 也对应它。

### 第二步：FST 的公共前缀怎么复用

FST 本质是一张按字符转移的状态图。插入 `warm` 之后再插 `war`，从根出发的 `w→a→r` 三条转移会被复用，只在 `r` 的终点状态上标记「这里是一个完整词，且输出值等于它的 ordinal」。查找 `war` 时从根依次读字符 `w`、`a`、`r`，每读一个字符就沿着匹配的 `transition.inp` 跳到 `transition.addr` 指向的节点；走完字符序列且当前状态是 final，就读出一个输出值。这个输出值在 tantivy 里就是 `term_ord`，因为 `MapBuilder::insert(key, ord)` 把 ordinal 作为该路径的累积输出写进 FST。查找不遍历所有词，只走与查询词等长的路径——这是「毫秒级定位」的时间复杂度来源。

### 第三步：`term_ord` 的查询路径

`TermDictionary::term_ord(key)` 先转成 `key.as_ref()` 的字节切片，调 `self.fst_index.get(key)`，返回 `io::Result<Option<TermOrdinal>>`。`tantivy_fst::Map::get` 内部就是上述状态机行走；词不存在时返回 `None`，调用方 `InvertedIndexReader::get_term_info` 于是返回 `None`，最终查询变成空结果——注意这条路径上没有任何异常，字典未命中是正常语义。`get(key)` 则把两跳串起来：`self.term_ord(key)?.map(|term_ord| self.term_info_from_ord(term_ord))`，先拿序号，再取元信息；缺任一步都返回 None。

### 第四步：`term_info_from_ord` 怎么随机取第二跳

`TermDictionary::term_info_from_ord(term_ord)` 只是 `self.term_info_store.get(term_ord)` 一层转发。真正的工作在 `TermInfoStore::get`：先算 block_id 与 inner_offset，从 `block_meta_bytes` 的 `block_id * TermInfoBlockMeta::SIZE_IN_BYTES` 处反序列化块头；若 `inner_offset == 0`，直接返回块头里的 `ref_term_info`（块首不压缩）；否则从 `term_info_bytes[block_meta.offset..]` 取压缩数据，调 `deserialize_term_info(data, inner_offset - 1)`。减一是因为块首已单独存，压缩区从第 1 项开始。

### 第五步：`extract_bits` 的位解包细节

`deserialize_term_info` 用 `extract_bits(data, addr_bits, num_bits)` 从位流里抠出每个字段。它先把 `addr_bits / 8` 作为字节起点，用 `LittleEndian::read_u64` 读 8 字节；若剩余数据不足 8 字节，就拷进一个补零的 8 字节缓冲再读（避免越界）。然后右移 `addr_bits % 8` 位，再用掩码 `(1u64 << num_bits) - 1` 取低位。三个字段的地址公式是：`posting_start_addr = num_bits * inner_offset`，`positions_start_addr = posting_start_addr + postings_offset_nbits`，`doc_freq_addr = positions_start_addr + positions_offset_nbits`；`posting_end_addr` 与 `positions_end_addr` 则各加一个 `num_bits`，即下一项的起点。读取端用「下一项起点」拼出 `Range`，所以写入端在块尾额外写的两个 end offset 正好被最后一项消费。

### 第六步：写入端 `flush_block` 的位宽决策

`TermInfoStoreWriter::write_term_info` 每来一个 term info 就 push 进 `term_infos`，长度到 `BLOCK_LEN = 256` 就 `flush_block`。flush 时先把块内后续项的 start 减块首 start（差分），再扫一遍求 `max_doc_freq`，用 `compute_num_bits` 分别算出 `max_doc_freq_nbits`、`max_postings_offset_nbits`、`max_positions_offset_nbits`。这三个位宽写进块头；块内每项按这三个位宽交错位打包。位宽是**按块自描述**的：不同块的数值范围不同，位宽就不同，读取端必须先读块头才能解包——这正是块头存在的原因，也是为什么 `TermInfoStore::get` 先反序列化 `TermInfoBlockMeta`。

### 第七步：从 `TermInfo` 到倒排与位置文件

拿到 `TermInfo` 后，`InvertedIndexReader::read_postings_from_terminfo(term_info, option)` 做三件事。其一，`option.downgrade(self.record_option)`：字段建索引时若只到 `WithFreqs`，请求 `WithFreqsAndPositions` 会被降级，不会读出不存在的位置数据。其二，`postings_file_slice.slice(term_info.postings_range.clone())` 切出 `.idx` 字节，交给 `BlockSegmentPostings::open(term_info.doc_freq, bytes, record_option, option)`——注意 `doc_freq` 也从 `TermInfo` 来，决定跳表分几块。其三，只有 `option.has_positions()` 时才 `positions_file_slice.read_bytes_slice(term_info.positions_range.clone())` 建 `PositionReader`，最后把块倒排游标与位置 reader 合成 `SegmentPostings`。整条路径没有任何二次字典查找。

### 第八步：`ord_to_term` 如何反向走 FST

`ord_to_term(ord, bytes)` 解决相反的问题：已知序号，还原词本身。它从 `fst.root()` 起步，循环条件是 `ord != 0 || !node.is_final()`；在每次迭代里用 `node.transitions().take_while(|t| t.out.value() <= ord).last()` 找到「输出值不超过剩余序号的最大转移」——因为 FST 的输出值是累积的字典序计数，这个转移一定通向序号所落的子树。找到后 `ord -= transition.out.value()`，`bytes.push(transition.inp)`，沿 `transition.addr` 跳到下一状态；找不到就返回 false。循环在「剩余序号归零且当前状态是 final」时结束，返回 true。这个函数支撑范围查询、前缀枚举与 facet 等需要把词序列还原出来的场景。

### 第九步：`search(automaton)` 的前缀与模糊入口

`TermDictionary::search(automaton)` 把 `tantivy_fst::Automaton` 交给 `fst_index.search`，返回一个 `TermStreamerBuilder`；`range()` 则是普通区间枚举。FST 上的自动机搜索天然支持前缀匹配与编辑距离模糊：自动机状态沿字符转移走，能匹配的词被枚举出来，每个词附带它的 `TermInfo` 一起返回。这就是 `Range` / `Fuzzy` / `Regex` 查询能在字典层统一实现的底座——先缩小成一组词，再对每组词取倒排。注意这与 `term_ord` 的精确查找共享同一张 FST，没有任何额外索引结构。

### 第十步：文件打开时的双重版本校验

`TermDictionary::open` 的 `split_from_end(12)` 假设 footer 恰好 12 字节（`footer_size` 8 字节 + `FST_VERSION` 4 字节）。若磁盘上的文件由不同版本写出，解出的 `version` 与编译时的 `FST_VERSION` 不符就报错；外层 `mod.rs::open` 再读 4 字节 `DictionaryType`，要求它等于 `CURRENT_TYPE`（`#[cfg(feature = "quickwit")]` 决定是 Fst 还是 SSTable）。这两道闸门把「格式不兼容」从运行期读到的数据错乱，提前到打开期显式失败。代价是同一个索引目录不能被两种 feature 构建的 tantivy 同时打开——这是一个编译期绑定、运行期校验的隐式契约。

### 第十一步：为什么字典必须整体构建

FST 不能像 B-tree 那样原地插入：构造算法要求 key 有序，且状态与转移在构建过程中被压缩。tantivy 的应对是「在内存里攒词、段提交时一次性 build」——`TermDictionaryBuilder::finish` 把 FST 与 TermInfoStore 一起写完，之后段只读。任何需要「改一个词的元信息」的需求都只能重写整段，这正是合并机制存在的理由之一。这里体现的取舍是：**用更新的笨重，换查询时的极简**。对一个读多写少、批量导入的检索引擎，这个交换是划算的。

### 第十二步：一次完整查询的字节路径

综合起来，查询 `war` 时的完整路径是：`InvertedIndexReader::get_term_info(term)` → `termdict.get(term.serialized_value_bytes())` → FST 走 `w→a→r` 得到 ordinal → `TermInfoStore::get(ordinal)` 解出 `TermInfo { doc_freq, postings_range, positions_range }` → `postings_file_slice.slice(postings_range)` → `BlockSegmentPostings::open` 按 128 文档块解压 → 需要位置时再按 `positions_range` 建 `PositionReader`。从用户敲下词条到拿到可迭代的倒排游标，中间只有两次 mmap 上的随机访问和若干次位运算，没有全表扫描，也没有二次查字典。这就是标题里「毫秒级找到磁盘位置」的具体含义。

## 一次操作里数据怎么变

假设某个字段按字典序收到词项 `abba`、`bjork`、`blur`、`donovan`（ordinal 依次为 0、1、2、3），它们的 term info 里 `postings_range.start` 依次是 100、180、260、400。

| 步骤 | FST 侧动作 | TermInfoStore 侧动作 | 结果 |
|---|---|---|---|
| 插入 `abba` | `insert_key("abba", 0)`，`term_ord→1` | `write_term_info(info0)`，`term_infos=[info0]` | 两条流各记一项 |
| 插入 `bjork` | 复用 `b` 前缀路径，输出 1 | push info1 | 块内累计 2 项 |
| 插入 `blur` | 与 `bjork` 共享 `b`，在 `l` 处分叉 | push info2 | 块内累计 3 项 |
| `finish` | 写 FST 主体 | 差分为 `[info0, 80, 160, 300]`，算位宽 9，位打包写 3 项 + 2 个 end offset | 落盘两段 + footer |
| 查询 `blur` | 走 `b→l→u→r`，读出 ordinal=2 | `get(2)`：block_id=0、inner_offset=2，位解包 | 得到 `postings_range=260..?` |

再看反向还原：`ord_to_term(3, bytes)` 从根出发，剩余序号 3。根节点的转移里 `a` 子树输出 1（`abba` 一个词）、`b` 子树输出 2（`bjork`、`blur` 两个词）、`d` 子树输出 1。`take_while(out <= 3).last()` 选 `d`，`ord` 变 2，push `d`；继续在 `d` 子树里走到终止状态且 ord 归零，得到 `donovan`。选择「输出值不超过剩余序号的最大转移」正是 FST 按累积计数编码字典序的必然结果。

当词数超过 256 时，`flush_block` 在写满第 256 项时触发，块头记录 `offset` 与三个位宽；第 257 项开始新块，它的 `ref_term_info` 是新块第一项，其后项再次减这个新基准。查询 ordinal=300 的词：`block_id=1`、`inner_offset=44`，直接跳到第二个块头解包，不碰第一块的压缩数据。

### 一个常见误读

有人以为 `doc_freq` 也存在 FST 的输出值里。不是。FST 输出只有 `TermOrdinal`；`doc_freq` 在 `TermInfo` 里，属于第二跳。这样分工让 FST 的输出值连续且单调，压缩效率最高；而频次随段变化，独立存在 term info 区更灵活。

### 从词到字节的完整时序

把插入与查询两条线放在一起看，才能体会「两跳」在数据流上的位置。写入时：`index_document` 经分词器产出词项，`PostingsWriter` 按字段收集到 `TermInfo`（含频次与两个空区间），词按字典序交给 `TermDictionaryBuilder::insert`——FST 追加 key→ordinal 路径，`TermInfoStoreWriter` 追加 term info，两个流用同一个 ordinal 对齐。段提交时 `finish` 把 FST 主体、term info 压缩区、footer 与字典类型顺序写盘。查询时反过来：`get_term_info` 把词字节交给 FST 得 ordinal，再用 ordinal 到 term info 区解出频次与两个区间，`InvertedIndexReader` 按区间切文件建游标。整个过程中 ordinal 是唯一的连接键，它把「词表」与「元信息表」两张表缝在一起。

### 块边界上的一次查询

假设一个 term 的 `doc_freq` 是 300，`postings_range` 是 `8000..12000`，`positions_range` 是 `30000..45000`。`read_postings_from_terminfo` 先检查请求选项：若字段只索引到 `WithFreqs`，请求 `WithFreqsAndPositions` 会被 `downgrade` 到 `WithFreqs`，位置区间根本不读。接着 slice 出 4000 字节倒排数据交给 `BlockSegmentPostings::open(doc_freq=300, ...)`：300 个文档分成两个满 128 块加一个 44 文档的 VInt 尾块，`term_info.doc_freq` 在这里决定块数。若选项含位置，才按 `positions_range` slice 出 15000 字节建 `PositionReader`，它按 128 位置一块跳读。从「拿到 TermInfo」到「可迭代的 SegmentPostings」，没有一次字典查找、没有一次全文件扫描。

### ordinal 的单调性为什么重要

`TermOrdinal` 按字典序从 0 连续递增，这带来三个便利。其一，`TermInfoStore` 可以用 ordinal 直接当下标，无需另建映射表。其二，`ord_to_term` 能从根沿累积输出值导航——输出值就是「该子树包含多少个词」，于是找第 N 个词变成一次树上的二分式下降。其三，范围查询 `range()` 与自动机搜索 `search()` 枚举出的词天然有序，`TermStreamer` 可以按字典序流式产出，进而让多段 `TermMerger` 能归并。若 ordinal 是哈希值而非字典序位置，这三点全部失效。

## 关键取舍

**FST vs 哈希表。** FST 用前缀共享把词典压到很小、支持前缀/模糊自动机搜索，代价是构造必须有序、不可原地更新；哈希表能 O(1) 精确查但内存占用大、无法按前缀枚举。tantivy 选前者，因为段不可变正好匹配。

**两跳 vs 一跳。** 把 `Term → TermInfo` 拆成 FST + 数组两跳，换来 FST 输出定长、元信息独立压缩；代价是一次查询多一次随机访问。两次访问都在 mmap 上，代价可忽略。

**块首不压缩 vs 全压缩。** `TermInfoStore` 每块首项存完整 `TermInfo`（28 字节），其余差分位打包。块首的「浪费」换来块内增量都从 0 附近开始、位宽更小，且随机访问有明确基准。

**双重版本闸门 vs 开放兼容。** `FST_VERSION` 与 `DictionaryType` 让不同格式/不同 feature 的索引打开时显式报错，代价是索引与构建 feature 绑定；好处是把隐性数据错乱变成显性失败。

## 边界与常见误解

**误解一：以为 FST 存的是词到倒排文件的直接映射。** 不是，它只存词到 `TermOrdinal`；文件偏移在第二跳 `TermInfo` 里。

**误解二：以为 `TermOrdinal` 是文档编号。** 完全不是。它是词在字典序里的位置，与 DocId 无关；DocId 属于倒排表内部。

**误解三：以为插入词可以乱序。** `insert_key` 的注释明确要求键有序；乱序会让 FST 构造失败或产生错误状态复用。

**误解四：以为块内每项都存完整的三个字段。** 只存相对块首的增量与位宽，块首 `TermInfo` 才完整存；`doc_freq` 也是位打包值，不是定长 u32。

**误解五：以为 `ord_to_term` 是简单的数组反查。** 它沿 FST 状态机走，靠转移的输出值做累积计数导航，走不到 final 状态就返回 false。

**误解六：以为未命中词会抛异常。** `term_ord` 返回 `Option`，`get` 返回 `None`，查询变空结果，这是正常路径。

**误解七：以为 `DictionaryType` 只是个标签。** 它决定底层实现（Fst 或 SSTable），`CURRENT_TYPE` 由编译 feature 决定，类型不符直接拒绝打开索引。

**误解八：以为位置信息也从 FST 来。** 位置区间 `positions_range` 在 `TermInfo` 里，与 `postings_range` 并列；FST 不参与位置读取。

**误解九：以为空词典是特殊路径。** `TermDictionary::empty()` 也会真的写出一份空 FST + footer 并走 `open` 解包，空索引与有数据的索引用完全相同的读取代码，没有特例分支。

**误解十：以为 footer 里的版本号可以省略。** `FST_VERSION` 写在固定 12 字节 footer 的末尾，`open` 时先校验；缺了它就无法在 mmap 之前发现格式不兼容，坏文件会静默读出错误数据。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/termdict/mod.rs` | `TermDictionary` / `TermOrdinal` / `DictionaryType` | 外层包装、序号类型、字典实现类型闸门 |
| `src/termdict/fst_termdict/termdict.rs` | `TermDictionaryBuilder` / `term_ord` / `ord_to_term` | FST 写入、精确查、序号反查 |
| `src/termdict/fst_termdict/term_info_store.rs` | `TermInfoStore` / `BLOCK_LEN` / `extract_bits` | 第二跳按 256 分块位打包随机访问 |
| `src/postings/term_info.rs` | `TermInfo` | 频次 + 倒排/位置两个文件区间 |
| `src/index/inverted_index_reader.rs` | `InvertedIndexReader` | 拿 TermInfo 切倒排与位置文件 |

## 参考

- [tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`src/termdict` 下的 FST 词典与 TermInfoStore 实现。
- [tantivy ARCHITECTURE.md](https://github.com/quickwit-oss/tantivy/blob/main/ARCHITECTURE.md)：倒排索引「两级数据结构串联」的设计说明。
- [Burger/Philipp 的 FST 论文与实现说明](https://docs.rs/fst/latest/fst/)：有限状态转换器如何共享前缀并输出关联值。
- [Lucene 的 term dictionary 与 term info](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/index/package-summary.html)：同类两跳寻址的对照。

## 与主核 / AI 的关系

主核的索引是 B-tree 加 WAL，tantivy 的词典是只读 FST；两者代表两种检索哲学：可变存储追求在线更新，不可变段追求查询极简。

1. **不可变性让压缩成为可能。** FST 不需要支持插入，才能把前缀压到极致；AI 特征库若采用「批量重建 + 只读服务」，也能对词表/ID 映射做同样的压缩，把映射表从 GB 级降到 MB 级。
2. **两级寻址是通用模式。** 「轻量索引给序号 + 紧凑数组给元信息」既能服务全文词典，也能服务向量库的 ID→偏移映射：前者省前缀，后者省定长结构体，思路同构。
3. **版本闸门要显式。** `DictionaryType` 与 `FST_VERSION` 让不兼容在打开期暴露；AI 特征存储的格式演进同样应在文件头标记实现类型，而不是靠调用方约定。
