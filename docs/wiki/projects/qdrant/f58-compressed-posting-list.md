---
project: qdrant
feature: compressed-posting-list
title: 压缩倒排：CompressedPostingList 省内存
page_type: feature
schema_version: 2
refs:
  - path: lib/sparse/src/index/compressed_posting_list.rs
    symbols: [CompressedPostingList, CompressedPostingBuilder, CompressedPostingListView, CompressedPostingListIterator, CompressedPostingChunk, CHUNK_SIZE, decompress_chunk, for_each_till_id, count_le_sorted, reliable_max_next_weight]
  - path: lib/sparse/src/common/types.rs
    symbols: [Weight, QuantizedU8, QuantizedU8Params, from_f32, to_f32, quantization_params_for]
  - path: lib/sparse/src/index/compressed_posting_list/validate.rs
    symbols: [validate]
  - path: lib/sparse/src/index/inverted_index/inverted_index_compressed_mmap.rs
    symbols: [InvertedIndexCompressedMmap, PostingListFileHeader]
  - path: lib/sparse/src/index/posting_list_common.rs
    symbols: [GenericPostingElement, PostingListIter]
---

# 压缩倒排：CompressedPostingList 省内存

## 先讲个场景

上一页讲的 `PostingList` 把每个词项的点行号与权重存成 `Vec<PostingElementEx>`：一个元素 12 字节（u32 行号 + f32 权重 + f32 上界）。热门词的表有上百万行，几十个热门词就占掉可观的常驻内存。而倒排表的行号是严格升序的——相邻行号往往只差几到几十，用完整的 u32 存每一个绝对值非常浪费。权重的精度要求也不高，打分时乘上查询权重的近似值就够粗排。

`CompressedPostingList` 就是针对这两点做的压缩：行号按「块」位打包，只存差分后的位宽；权重交给泛型 `Weight` 量化，例如 `QuantizedU8` 把权重映到 0–255 的一字节。搜索时不必整表解压——迭代器每次只解压当前 128 个元素一个的块，边解边把分累加进批次数组。内存省下数倍，代价是多一层解码开销，以及失去了 `max_next_weight` 上界带来的剪枝能力。

这一页讲清楚三件事：行号差分与权重量化怎么打包进文件、搜索时怎么按块按需解压并累分、以及哪些词表值得压、哪些收益有限。它是上一页普通倒排的「省内存版本」，两者实现同一个 `PostingListIter` 契约，因此 `SearchContext` 对存储形态无感。

<figure class="wiki-viz" data-viz="qdrant-compressed-posting-pack-layout" data-kind="struct-layout" data-title="行号差分与权重量化的打包布局图"></figure>

## 一句话职责

把倒排表的行号按块位打包、权重量化成一字节，搜索时按块解压边扫边累分，用数倍内存节省换一层解码开销，并以牺牲剪枝上界为代价。

## 机制是什么

### 它解决什么

**第一，行号差分压缩。** 表按 `record_id` 升序，块内记录绝对差很小。`CompressedPostingBuilder::build` 用 `BitPacker4x::num_bits_strictly_sorted` 算出「以块首前一个编号为基准，严格递增序列需要几位」，再按这个位宽 `compress_strictly_sorted` 压成字节。块长 `CHUNK_SIZE = BitPacker4x::BLOCK_LEN`（128）。行号密集的表每元素只占几个 bit，而不是 32 bit。

**第二，权重量化。** 权重类型 `W: Weight` 是泛型。`Weight` trait 提供 `quantization_params_for`、`from_f32`、`to_f32`、`into_f32_slice`：构建时先扫一遍整表权重算参数，逐元素编码成 `W`，打分时再还原成 f32。`QuantizedU8` 用 `min` 与 `diff256=(max-min)/255` 两个参数把权重映到 0–255 一字节，还原时 `min + byte × diff256`。`f32`、`f16` 也能作为 `W` 原样存——量化是可选项，不是硬编码。

**第三，按块按需解压。** 迭代器不整表展开：`peek` 时若当前块没解过才调 `decompress_chunk`，把 128 个行号还原进 `decompressed_chunk` 缓冲；`for_each_till_id` 逐块循环，只在跨块时才重新解压。整块解压一次、扫完块内多个元素，摊薄了解码成本。

### 它不解决什么

- **不提供剪枝上界。** 压缩迭代器 `reliable_max_next_weight()` 返回 `false`，`CompressedPostingListView` 的元素 `max_next_weight` 用默认值。这会让 `SearchContext` 自动关闭剪枝——压缩路径省了内存，少了这层加速。
- **不改变查询接口。** 它和普通 `PostingList` 实现同一个 `PostingListIter` trait，`SearchContext` 照常调用 `peek`/`skip_to`/`for_each_till_id`，不知道表是压缩的还是普通的。
- **不保存权重绝对精度。** 量化是有损的（一字节量化误差约 1/255 值域），粗排够用但精确重打分要走别的路径——不过 qdrant 的稀疏打分直接用量化后的 `to_f32` 还原值，这是设计内的近似。
- **不做增量 upsert。** 压缩表是构建期一次性生成、之后只读（快照与 mmap 形态），没有普通 `PostingList::upsert` 那样的中途插入接口。

### 上下游是谁

- **打包层**：`compressed_posting_list.rs` 的 `CompressedPostingBuilder`、`CHUNK_SIZE`、`CompressedPostingChunk`、位打包调用。
- **量化层**：`common/types.rs` 的 `Weight` trait 与 `QuantizedU8`/`QuantizedU8Params` 实现。
- **视图层**：`CompressedPostingListView` 是非拥有视图，能从 mmap 字节直接构造；`validate.rs` 校验来自快照的可信度。
- **落盘层**：`inverted_index_compressed_mmap.rs` 的 `InvertedIndexCompressedMmap` 与 `PostingListFileHeader` 描述文件布局。
- **消费层**：`SearchContext` 通过 `CompressedPostingListIterator` 累分，与普通表共用一条搜索路径。

<figure class="wiki-viz" data-viz="qdrant-compressed-posting-decode-steps" data-kind="step-machine" data-title="边解压边累分的一遍走表推进过程"></figure>

## 数据结构长什么样

### CompressedPostingList 的字段

`CompressedPostingList<W>` 持有五份数据：`id_data: Vec<u8>` 是所有块的行号压缩字节；`chunks: Vec<CompressedPostingChunk<W>>` 是定长块描述；`remainders: Vec<GenericPostingElement<W>>` 是不足一块的尾巴元素（原样存，不压缩）；`last_id: Option<PointOffsetType>` 记最后一个行号，避免解压最后一块；`quantization_params: W::QuantizationParams` 是权重量化参数。`CompressedPostingListView<'a, W>` 是这些字段的借用版，能从 mmap 的字节直接 `ref_from_bytes` 拆出三个切片。

### CompressedPostingChunk：一块的描述

`CompressedPostingChunk<W>` 是 `#[repr(C)]`、可从字节安全读取的结构：`initial` 是块内第一个行号，`offset: u32` 是这块压缩字节在 `id_data` 里的起点，`weights: [W; CHUNK_SIZE]` 是这 128 个元素的量化权重（与行号一一对应）。块字节长度不存，靠相邻块的 `offset` 之差算出，最后一块用 `id_data.len() - offset`——省一个字段。

### 行号怎么位打包

构建时对每个满块：`this_chunk` 收集 128 个绝对行号，`initial = this_chunk[0]`，`num_bits_strictly_sorted(initial - 1, &this_chunk)` 算出需要的位宽，再用 `compress_strictly_sorted(initial - 1, ...)` 把「相对 initial-1 的递增差分」压进字节。解压时 `decompress_strictly_sorted(initial - 1, bytes, out, bits)` 还原出绝对行号。`CompressedPostingListView::decompress_chunk` 每次只解一个块，并记一笔 `HwMetric::VectorIoRead` 计量——解码就是一次「读数据」的成本。

### 权重量化的参数

`Weight` trait 把「怎么量化」抽象掉。`QuantizedU8` 的实现：`quantization_params_for` 用 `minmax` 扫出最小最大，`diff256 = (max - min) / 255`；`from_f32` 算 `((value - min) / diff256).round().clamp(0,255) as u8`；`to_f32` 用 `min + byte × diff256` 还原。参数 `QuantizedU8Params` 本身 `#[repr(C)]` 且可从字节读，跟着文件头一起落盘——打开索引时不必重新训练，直接读参数解码。

### 迭代器状态

`CompressedPostingListIterator` 持 `list: CompressedPostingListView`、`unpacked: bool`（当前块是否已解）、`decompressed_chunk: [u32; CHUNK_SIZE]`（当前块的行号缓冲）、`pos: (usize, Option<u32>)`（位置与缓存元素）。跨过 128 的倍数时把 `unpacked` 置 false，下次 `peek` 重新解压。这个「块级缓存」是边扫边解的核心状态。

### store_size：三份存储各记一笔

`CompressedPostingListView::store_size()` 返回 `CompressedPostingListStoreSize`，把占用拆成三栏：`id_data_bytes`（位打包字节）、`chunks_count`（块数）、以及隐含的 `remainders_count`。总大小是 `id_data_bytes + chunks_count × size_of::<CompressedPostingChunk<W>>() + remainders_count × size_of::<GenericPostingElement<W>>()`。这个公式解释了一个重要边界：块描述本身有固定成本（每块一个 `initial + offset + [W;128]`），短表若不足一个满块就全进 `remainders`，既没有位打包收益还要付描述开销——这正是「冷门短表不值得压」的量化依据。

### 从视图到 owned

`CompressedPostingListView::to_owned()` 把借用的三片字节拷成拥有所有权的 `CompressedPostingList`：`id_data`、`chunks`、`remainders` 各自 `to_vec()`，`last_id` 与 `multiplier` 直接复制。这让 mmap 上的只读视图能在需要时被提升成可驻留内存的副本——例如某些优化阶段要重写倒排时，先把视图 owned 再操作，避免直接改映射文件。`InvertedIndexCompressedMmap` 与 `InvertedIndexCompressedImmutableRam` 两种形态共用这套视图，差别只在数据是从 mmap 还是从堆里的字节构造出来。

### 与普通表的字段对照

把两张表并排看最能体会取舍：普通 `PostingList` 只有 `elements: Vec<PostingElementEx>` 一个向量，每元素自带行号、权重与剪枝上界，改起来方便、查起来直接二分，但固定 12 字节；压缩 `CompressedPostingList` 把一份逻辑数据拆成 `id_data`、`chunks`、`remainders` 三份，行号压缩、权重量化、上界干脆不存，省空间但结构复杂、只能只读。两者都实现 `PostingListIter`，所以上层 `SearchContext` 的累分代码一行都不用改——这是 trait 抽象在这里的真正价值。

<figure class="wiki-viz" data-viz="qdrant-compressed-posting-space-diff" data-kind="state-diff" data-title="原始倒排与压缩倒排同规模占用差异对照图"></figure>

## 怎么实现的

### 构建：从元素到压缩块

`CompressedPostingBuilder::add` 把 `(record_id, weight)` 追加进 `Vec<PostingElement>`。`build` 先 `sort_unstable_by_key(|e| e.record_id)` 按行号排，debug 构建检查重复行号；再用 `W::quantization_params_for` 扫全部权重算量化参数。接着按 `CHUNK_SIZE` 切块：满块记下 `initial`、算位宽、压进 `id_data`，权重逐个 `Weight::from_f32` 编码进块的 `weights` 数组；不足一块的尾巴写成 `GenericPostingElement<W>`（行号原样 + 量化权重）存进 `remainders`。最后一遍把每块的压缩字节真正写进 `id_data` 的对应 `offset` 区间。

### 视图：从 mmap 字节还原结构

`CompressedPostingListView::new(header, data)` 用 `header.ids_len` 切出 `id_data`，按 `chunks_count × size_of::<CompressedPostingChunk<W>>()` 切出块数组，余下按 `GenericPostingElement<W>` 切片还原 `remainders`。`last_id = header.last_id - 1`。文件头 `PostingListFileHeader` 的 `ids_len` 取值是 0、4、8 … 512（位打包块按 4 字节对齐），注释写明步长 4 = `BLOCK_LEN / u32::BITS`、上限 512 = `BLOCK_LEN × 4`。视图的 `parts()` 与 `store_size()` 支持查账与转 owned。

### 解压：peek 触发块级解码

`CompressedPostingListIterator::peek` 看 `pos.0 / CHUNK_SIZE` 是否落在块区：是则若 `!unpacked` 就 `decompress_chunk`，把行号还原进缓冲，然后取 `decompressed_chunk[pos % CHUNK_SIZE]` 作为行号、`list.get_weight(pos).to_f32(multiplier)` 作为权重，`max_next_weight` 用默认值；落在尾巴区则直接从 `remainders` 取元素并 `to_f32` 还原。跨块时 `next_from` 把 `unpacked` 置 false，下一元素重新解压。

### 批次累分：for_each_till_id 一遍走表

这是 `SearchContext` 的累分热路径。`for_each_till_id(id, ctx, f)` 从 `pos.0` 起循环：块区内若 `need_unpack` 就解压当前块，用 `count_le_sorted(id, &decompressed_chunk[start..])` 二分算出块内有多少元素 <= 目标 id，`weights_range` 取量化权重、`into_f32_slice` 批量还原成 f32，`zip(行号, 权重)` 逐个回调 `f`；尾巴区逐个元素判断 `record_id > id` 就停，否则还原权重回调。整块只解压一次、批量还原权重，把解码成本摊到多个元素上。

### 跳转：skip_to 先定位块再线性找

`skip_to(record_id)` 分两步：先用 `chunk_id_by_id` 在块的 `initial` 数组上二分，判断目标落在哪个块（或块之前、块之后、尾巴）；把 `pos` 调到目标块起点并把 `unpacked` 置 false，然后 while 循环 `peek` 逐元素比较，相等返回、大于返回 None、小于就 `next_from` 前进。块之间用二分省掉整段解压，块内用线性扫描定位精确元素——这与普通表全程二分不同，是压缩布局下的折中。

### 校验：快照(bytes) 的安全前提

`validate.rs` 的 `validate()` 对来自快照的不可信字节做完整性检查：每块字节长度必须是合法位打包块（`compressed_block_size(bits) == 数据长度`）、解压后首元素必须等于 `chunk.initial`、跨块与尾巴的行号不能递减、存储的 `last_id` 必须是实际末元素。源码注释点明原因：批量搜索 `scores` 写入不带边界检查（`get_unchecked_mut`），只有行号有序且止于 last id 时，局部下标才安全——压缩表的这份校验正是为了让那个 unsafe 成立。

### 为什么关闭剪枝

`reliable_max_next_weight()` 对压缩迭代器返回 `false`。理由是量化权重经过有损编码，且元素结构里没有 `max_next_weight` 字段（视图返回的 `PostingElementEx.max_next_weight` 是默认值），无法给出可靠的上界。`SearchContext::new` 把 `use_pruning` 设为 `reliable_max_next_weight && 全非负查询权重`，压缩表第一项就是 false，因此整条剪枝路径关闭。这是「宁可少加速，不可错跳过」的正确性取舍。

## 一次操作里数据怎么变

### 一批行号被打包

原始元素行号 `[10000, 10003, 10009, 10012, ...]`：块首 `initial=10000`，基准 `initial-1=9999`，差分是 `[1, 4, 10, 13, ...]`，位宽只需 4 bit，128 个元素压成 64 字节，而原始 u32 数组要 512 字节。权重若用 `QuantizedU8`，从 `min..max` 映到 0–255，每元素 1 字节。查询时 `to_f32` 用 `min + byte × diff256` 还原近似权重参与累分。

### 一次 peek 的解码

迭代器停在块起点，`unpacked=false`。`peek` 发现当前块没解 → `decompress_chunk(0, &mut buf)` 把 128 个行号还原进 `buf`，记一笔 `VectorIoRead` → `unpacked=true` → 返回 `buf[0]` 与 `get_weight(0).to_f32(multiplier)`。接下来 127 次 `peek`/`next` 都直接读缓冲，不再解码。

### 一次跨块

`pos` 走到 128，`next_from` 把 `unpacked` 置 false。下一次 `peek` 发现新块，再解一次 128 个元素。整表扫描的解码次数是「块数」，不是「元素数」。

### 一次 for_each_till_id 批扫

`SearchContext` 给的目标 id 是本批终点，`for_each_till_id` 在每个块里用 `count_le_sorted` 二分算出 ≤ 终点的元素个数，只对这些元素回调累分；跨过块尾再解下一块。若目标落在块中间且块内还有更大行号，`start + count != CHUNK_SIZE` 时把 `pos` 停在正确位置并 return，留给下一批继续——不重复、不漏。

### 一次剪枝被跳过

查询走压缩表时，即便 TopK 已装满、权重全非负，`use_pruning` 仍为 false——因为 `reliable_max_next_weight()` 返回 false。`prune_longest_posting_list` 不会被调用，长表的低价值段照常逐块扫过。内存省了，这层加速没了。

### 一次快照加载校验

从快照读入一块字节：`validate` 检查 `compressed_block_size(bits)` 是否等于实际数据长度、解压首元素是否等于 `chunk.initial`、行号是否全程递增、末元素是否等于 `last_id`。任一项失败就拒绝加载——因为搜索侧的无边界检查累加依赖这些不变量，宁可报错也不返回半可信的表。

### 一次 owned 转换

读取 mmap 上的倒排表时拿到的是 `CompressedPostingListView`，三片数据都是借用。若某个后台优化要重写这张表，先 `to_owned()`：把 `id_data`、`chunks`、`remainders` 拷成自己的 `Vec`，`last_id` 与 `multiplier` 复制。之后可以释放原 mmap，视图变成可独立驻留内存的拥有型表——这是只读视图与可写副本之间唯一的桥。

### 一次尾巴元素的走表

表有 300 个元素：前 256 个（两个满块）走位打包，后 44 个是尾巴，原样存成 `GenericPostingElement<W>`。`for_each_till_id` 扫完两块后进入尾巴区，逐个比较 `record_id > id` 就停，否则 `e.weight.to_f32(multiplier)` 还原后回调。尾巴不解压——短尾的解码开销比直接读元素还大，原样存是划算的。

### 一次权重还原的误差

`QuantizedU8` 扫出权重范围 min=0.09、max=0.88，`diff256≈0.0031`。原始权重 0.42 编码成 `round((0.42-0.09)/0.0031)≈107`，还原成 `0.09 + 107×0.0031≈0.422`。误差约 0.002（值域的 1/255 量级）。稀疏打分把它直接乘查询权重累进分数，这点误差在粗排里可忽略——它换来的是每个权重只占一字节。

## 关键取舍

**位打包省内存 vs 解码开销。** 行号差分后每元素几个 bit，权重一字节，内存比普通表省数倍；代价是每次跨块都要解压 128 个元素。批次累分摊薄了解码——整块解一次、扫多个元素，让这笔开销可接受。

**块内二分 vs 全程二分。** `skip_to` 在块首数组上二分定位块，再在块内线性找精确元素。相比全程二分少了解压整表的需要，代价是块内线性步数（最多 128）——用可控的线性换掉了不可控的全表解压。

**量化权重 vs 精确权重。** 一字节量化把权重压到 1/4，`to_f32` 还原有约 1/255 值域的误差。稀疏粗排对精度不敏感，这点误差可接受；换来的是权重数组体积的显著下降。

**关剪枝 vs 保留上界。** 若要保留剪枝，就得为每个压缩元素存 `max_next_weight`——那会把省下的空间又吃掉一大半。选择关剪枝，是明确的「内存优先于这层加速」取舍。

**满块压缩 vs 尾巴原样。** 不足 128 的尾巴不压缩，直接存 `GenericPostingElement<W>`。短表的尾巴占比高、压缩收益低，原样存反而省掉位宽计算与块描述开销——只对值得压的满块下手。

## 边界与常见误解

- **以为压缩表也支持 upsert 中途插入。** 不支持。它是构建期一次成型、之后只读的视图，没有普通 `PostingList::upsert` 那样的大 insertion 接口。
- **以为压缩表能剪枝。** 不能。`reliable_max_next_weight()` 返回 false，`max_next_weight` 用默认值，`SearchContext` 自动关闭剪枝。
- **以为搜索会把整表解压。** 不会。迭代器按 128 元素一块按需解压， Decode 次数是块数而非元素数。
- **以为行号存的是绝对 u32。** 不是。块内以 `initial - 1` 为基准做差分位打包，位宽按序列实际需要算，行号密集时每元素只需几个 bit。
- **以为权重一定是量化成 u8。** 不一定。`Weight` 是泛型测试里用了 `f32`、`f16`、`u8`；`QuantizedU8` 是带 min/diff256 参数的有损量化实现，是不是用它取决于索引配置。
- **以为尾巴元素也被位打包。** 不是。不足 `CHUNK_SIZE` 的尾巴原样存成 `GenericPostingElement<W>`，只有满块才压缩。
- **以为块字节长度存在结构里。** 不是。靠相邻块 `offset` 之差算，最后一块用 `id_data.len() - offset`。
- **以为快照字节可以直接用而不校验。** 不行。`validate` 必须确认位包块合法、行号递增、末 id 正确，否则搜索侧的无边界检查累加会越界。
- **以为压缩表跟普通表占用一样。** 不是。普通表固定 12 字节/元素；压缩表行号按位打包、权重一字节，密集长表能省数倍，但块描述本身也有固定成本。
- **以为视图可以原地改写。** 不能。`CompressedPostingListView` 是借用视图，只读；要改先 `to_owned()` 拷成拥有型表，避免直接动 mmap 文件。
- **以为量化权重完全无损。** 不是。`QuantizedU8` 有约 1/255 值域的还原误差，稀疏粗排接受这个近似；需要精确分数时得走别的路径，不能指望从量化码里还原出原始 f32。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/sparse/src/index/compressed_posting_list.rs` | `CompressedPostingBuilder` / `CHUNK_SIZE` / `CompressedPostingChunk` | 构建期差分位打包与块描述 |
| `lib/sparse/src/index/compressed_posting_list.rs` | `CompressedPostingListView` / `decompress_chunk` / `for_each_till_id` | 视图、块级解压与批量累分 |
| `lib/sparse/src/index/compressed_posting_list.rs` | `CompressedPostingListIterator` / `skip_to` / `reliable_max_next_weight` | 迭代、块定位跳转与剪枝开关 |
| `lib/sparse/src/common/types.rs` | `Weight` / `QuantizedU8` / `QuantizedU8Params` | 量化抽象与一字节权重实现 |
| `lib/sparse/src/index/compressed_posting_list/validate.rs` | `validate` | 快照字节的完整性校验 |
| `lib/sparse/src/index/inverted_index/inverted_index_compressed_mmap.rs` | `InvertedIndexCompressedMmap` / `PostingListFileHeader` | mmap 倒排文件布局 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`lib/sparse/src/index/compressed_posting_list.rs` 的直接出处。
- [Bitpacking 与 SIMD 压缩](https://en.wikipedia.org/wiki/Bit_field)：定长位打包的经典背景。
- [Qdrant 稀疏向量文档](https://qdrant.tech/documentation/concepts/vectors/#sparse-vectors)：稀疏检索的用户侧入口。

## 与主核 / AI 的关系

主核（`engine/db/`）若要为 agent 的倒排索引做内存优化，这一页给出四条可迁移经验。

1. **有序整数序列优先做差分位打包。** 行号升序时相邻差很小，按块算实际位宽压缩，比存绝对 u32 省数倍空间。
2. **权重交给泛型量化策略。** 把「怎么量化」抽象成 trait，构建期算一次参数随文件落盘，查询时还原——同一套表结构能换不同精度。
3. **按块按需解压，别整表展开。** 迭代器的块级缓存让解码次数等于块数而非元素数，批次累分进一步摊薄成本。
4. **省内存与剪枝不可兼得时要显式取舍。** 压缩表放弃上界、关掉剪枝，用一层解码开销换数倍内存节省——这个边界要在设计时就写清楚，而不是事后发现。
