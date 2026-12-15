---
project: qdrant
feature: binary-quantization
title: 二值量化 BinaryQuantization：一位一维的极致压缩
page_type: feature
schema_version: 2
refs:
  - path: lib/quantization/src/encoded_vectors_binary.rs
    symbols: [EncodedVectorsBin, Encoding, QueryEncoding, EncodedQueryBQ, EncodedBinVector, EncodedScalarVector, BinaryParameters, Metadata, encode, encode_one_bit_vector, encode_two_bits_value, encode_one_and_half_bits_vector, encode_query_vector, encode_scalar_query_vector, stored_bits, get_quantized_vector_size_from_params, xor_metric, calculate_metric, score_bytes, encode_internal_vector, BitsStoreType]
  - path: lib/segment/src/types.rs
    symbols: [BinaryQuantization, BinaryQuantizationConfig, BinaryQuantizationEncoding, BinaryQuantizationQueryEncoding, memory_placement]
  - path: lib/segment/src/vector_storage/quantized/quantized_vectors.rs
    symbols: [convert_binary_encoding, convert_binary_query_encoding, quantized_vector_size]
  - path: lib/segment/src/vector_storage/quantized/quantized_vectors/binary/create.rs
    symbols: [create_binary, create_binary_multi]
---

# 二值量化 BinaryQuantization：一位一维的极致压缩

## 先讲个场景

你要在千万级、768 维的向量库上做"先粗召回、再精排"的两级检索。原始 f32 每条 768×4 = 3072 字节，一千万条是 30 GB；标量量化能压到四分之一，乘积量化能压到几十分之一，但你想让粗召回这一层的码本尽可能小、运算尽可能便宜，因为候选池要开得很大。qdrant 的二值量化把每一维压成一个比特：正数记 1、负数记 0，768 维只占 96 字节——正好是 f32 的三十二分之一。打分时把查询也二值化，两条位串做异或再数 1 的个数（popcount），一次 CPU 指令就能处理 128 位。

这里有一个必须先说清的事实：**qdrant 的"二值量化"不只有一位一维一种编码**。`Encoding` 枚举有三个变体：`OneBit`（一维一位）、`TwoBits`（一维两位，按均值/标准差划三档）、`OneAndHalfBits`（一维 1.5 位，把相邻值的第二位用 OR 合并）。而且查询侧还有独立的 `QueryEncoding`：`SameAsStorage`、`Scalar4bits`、`Scalar8bits`——查询可以保留 4 位或 8 位标量精度，与库内的位串做非对称打分。把 BQ 简单理解成"符号位 + 汉明距"只说对了最基础的一条路径。

第二个事实是体积账要按字长算：`get_quantized_vector_size_from_params::<u128>` 先算有效位数，再按 `u128` 向上取整到"字"的倍数并乘字长。768 维的 OneBit 恰好是 768 位 = 6 个 u128 = 96 字节；但 100 维要占 128 位 = 16 字节，不是 12.5 字节。单向量存储用 u128 作字，多向量存储用 u8——源码注释明确点出这个差异。这一页从位打包布局出发，一路拆到编码、非对称查询、popcount 打分与重打分恢复。

<figure class="wiki-viz" data-viz="qdrant-bq-bit-packed-layout" data-kind="array-segments" data-title="符号位打包成字节串：每维一位挤进位字，行长按维度除以字长"></figure>

## 一句话职责

`EncodedVectorsBin` 把每维数值压成 1/1.5/2 位（默认 1 位符号位）并按字打包，查询可用同形态位串或 4/8 位标量做非对称打分，用异或 popcount 数出不同位数换成距离，体积最低压到 f32 的三十二分之一，适合超大库粗召回后靠原始向量重打分纠偏。

## 机制是什么

### 它解决什么

**第一，把维度压到比特级。** `encode_one_bit_vector` 的核心判断是 `if v > 0.0`，为真就在 `encoded_vector[i / bits_count]` 的第 `i % bits_count` 位写 1。源码注释写明"期望向量值在 [-1, 1] 范围"——这是符号位编码成立的前提。`bits_count = u8::BITS × size_of::<TBitsStoreType>()`：单向量用 u128 时是 128 位一个字。

**第二，用异或 popcount 替代浮点距离。** `BitsStoreType::xor_popcnt(v1, v2)` 对两个等长位串逐字异或再数置位位数。x86 上检测到 SSE4.2 / AVX 会切到 `impl_xor_popcnt_sse_uint128` 等内联汇编内核，一次处理多个字；u8、u32、u64、u128 各有分支。二值打分的成本因此低到接近内存带宽，而不是浮点算力。

**第三，用非对称查询提高粗召回质量。** `QueryEncoding::Scalar4bits` / `Scalar8bits` 把查询编码成每维 4 位或 8 位的标量，再通过位转置布局（`EncodedScalarVector`）与库内位串做批量比较。源码注释引用论文 arxiv 2405.12497 的 Figure 2：把标量查询按位转置后，一次取一个字就能和 BQ 位串的多个位并行比较，避免逐位提取。这是"查询保精度、库内压到极致"的又一种非对称设计。

### 它不解决什么

- **不是无损压缩。** 一位符号把幅值全丢掉；两位虽然保留三档，但仍是有损分档。
- **不自带精确结果。** 粗召回的汉明距与真实距离只是近似同序，必须靠过采样候选 + 原始向量重打分纠偏。
- **一位编码假定值域 [-1, 1]。** 超出这个范围的幅值不影响符号位，但会让距离近似变差；这也解释了为什么下游经常配归一化。
- **两位与 1.5 位要统计。** `TwoBits` / `OneAndHalfBits` 需要 `VectorStats`（每维 mean/stddev）来定档位边界；`OneBit` 不需要，所以 `encode` 里 `storage_encoding_needs_states` 对 OneBit 是 false。
- **不是所有量化都不写原始数据。** BQ 的码可增量 upsert（`EncodedVectorsWrite::upsert_vector` 存在），走 `BinaryChunkedMmap` 可变后端；这与 PQ/标量"拒绝可变存储"不同。
- **不是只有汉明距一种分数。** `xor_metric` 按 `DistanceType` 与 `invert` 决定返回 NXOR 还是 XOR 方向的分数，Dot/Cosine 与 L1/L2 走相反的分支。

### 上下游是谁

- **上游**：`BinaryQuantizationConfig` 提供 `encoding`、`query_encoding`、`memory` 与废弃的 `always_ram`；段优化器或写入路径把向量、`keep`、`VectorParameters` 交给 `create_binary`。
- **下游**：`QuantizedVectorStorage::BinaryRam`、`BinaryMmap`、`BinaryChunkedMmap`（及多向量变体）存码；`QuantizedQueryScorer` 用 `EncodedQueryBQ` 打分；粗排候选经公共的过采样与重打分路径回到原始向量。
- **邻居**：`EncodedVectorsBin::encode_internal_vector` 返回 `Some`，因为两条 BQ 码可以直接异或比较——这一点与 PQ 明确返回 `None` 形成对照。

## 数据结构长什么样

### 配置三件套

`BinaryQuantizationEncoding` 枚举有 `OneBit`（默认）、`TwoBits`、`OneAndHalfBits` 三档；`BinaryQuantizationQueryEncoding` 有 `SameAsStorage`（默认）、`Scalar4bits`、`Scalar8bits`。`BinaryQuantizationConfig` 把两者与 `memory`、`always_ram` 装在一起。`memory_placement()` 沿用统一规则：`memory` 优先于废弃的 `always_ram`，后者为 true 时映射到 `Memory::Pinned`。

### 编码枚举与有效位数

`Encoding` 决定每维用几位：`stored_bits(dim, encoding)` 对 OneBit 返回 `dim`、TwoBits 返回 `dim*2`、OneAndHalfBits 返回 `(dim*3).div_ceil(2)`（即向上取整的 1.5 位）。`get_quantized_vector_size_from_params::<TBitsStoreType>(dim, encoding)` 再用 `TBitsStoreType::get_storage_size(extended_dim.max(1))` 算出字数，乘 `size_of::<TBitsStoreType>()` 得到字节数。单向量用 u128，多向量用 u128 参数走段侧分支时也能切成 u8 字——段侧 `quantized_vector_size` 对多向量传 `<u8>`、单向量传 `<u128>`。

### 位串：EncodedBinVector

`EncodedBinVector<TBitsStoreType>` 只有一个字段 `encoded_vector: Vec<TBitsStoreType>`，`as_bytes()` 用 `bytemuck::cast_slice` 零拷贝转成字节片。编码时先按 `get_quantized_vector_size_from_params` 算出字数并 `vec![Default::default(); size]` 清零，再按 encoding 分派到三个编码函数。位写用 `|= one << (i % bits_count)`，即"置 1 不改其他位"。

### 一、二、1.5 位的编码规则

`encode_one_bit_vector`：`v > 0` 记 1，否则 0。`encode_two_bits_value` 用 z-score 分三档：先取每维 `mean` 与 `stddev`，`v_z = (value - mean) / sd`，常量 `SIGMAS = 2/3`；`v_z <= -SIGMAS` 写 `00`，`v_z < SIGMAS` 写 `10`，否则写 `11`；标准差接近 0 时退回符号判断。两个 bit 分别写在位图的两个半区：第一 bit 在 `i`，第二 bit 在 `dim + i`（1.5 位编码把第二 bit 压到 `dim + i/2`，与相邻值的第二 bit 用 OR 合并）。`OneAndHalfBits` 的源码注释给了两组 `[1,0]`+`[1,1]` → `[1,1,1]`、`[0,0]`+`[1,0]` → `[0,1,0]` 的例子。

### 查询：EncodedQueryBQ 三态与位转置标量

`EncodedQueryBQ` 是三分支枚举：`Binary(EncodedBinVector)`、`Scalar4bits(EncodedScalarVector)`、`Scalar8bits(EncodedScalarVector)`。`EncodedScalarVector` 的注释用整段解释了位转置：把 `[scalar_1..scalar_N]` 按字长分组，把每组同一 bit 位置的位抽到一起存——打分时取一个 BQ 字，与转置后的标量位批量异或、移位累加，省掉逐位提取。4 位查询用 `u8::BITS/2` 作 bits_count，8 位用 `u8::BITS`。`score_bytes` 按查询分支把 bits_count 传给 `calculate_metric`：二进制分支传 1、4 位分支传 4、8 位分支传 8。

### 元数据与加载校验

`Metadata` 存 `vector_parameters`、`encoding`（默认 OneBit 时序列化省略）、`query_encoding`（默认 SameAsStorage 时省略）、`vector_stats`（可选）。`load` 用 `read_json_via` 读回后立刻 `validate_storage_vector_size`，让热路径"位串与查询等长、逐字异或"的不变式在 release 构建里也成立。`parameters()` / `from_parameters()` 支持远程建图只传码不传元数据；`from_parameters` 会校验 `vector_stats.elements_stats.len()` 等于 `dim`，防止用错统计量解读码。

### 三类量化码的物理布局对照

把三种量化的单条码放在一起看，BQ 的极致压缩就更具体。768 维 f32 是 3072 字节；标量量化是 `actual_dim + 4` 字节（768 已是 16 的倍数，即 772 字节，约四分之一）；PQ 的 X16 档切成 192 段、每条 192 字节（约十六分之一）；BQ 的 OneBit 按 u128 字取整是 6 个字共 96 字节（三十二分之一）。注意"约四分之一""约十六分之一"都带额外开销：标量多一个 f32 头，PQ 的段数由维度除以子段宽度向上取整，BQ 的字数由位数除以 128 向上取整。只有维度恰好整除时，标称压缩比才严格成立。

### 统计量为什么只算一次

`VectorStats::build(calibration_data, dim)` 对校准集逐维累计 `min`、`max`、`mean`、`stddev`，产出 `elements_stats` 数组。TwoBits 编码时每个值都要查对应维的 `mean`/`stddev` 算 z-score，若每条向量编码都重算一遍统计量，成本远超位打包本身。源码把这一步提到编码循环之外：先按 `storage_encoding_needs_states || query_encoding_needs_stats` 判断是否需要，需要就只算一次，再让所有向量共用。`keep` 过滤让删除占位不进入统计量，与训练阶段的真实点过滤保持一致。

<figure class="wiki-viz" data-viz="qdrant-bq-coarse-rescore-steps" data-kind="step-machine" data-title="粗筛取候选后重打分精排：汉明距捞一批、原向量重排"></figure>

## 怎么实现的

### 第一步：建段或写入时接住配置

`create_binary` 是段侧入口，接收向量迭代器、`keep`、`VectorParameters`、`vectors_count`、`BinaryQuantizationConfig`、存储类型、路径、冷热标志与停止标志。先把配置里的枚举转成量化库枚举：`convert_binary_encoding(binary_config.encoding)`、`convert_binary_query_encoding(binary_config.query_encoding)`，再按 `get_quantized_vector_size_from_params::<u128>` 算出码长。与 PQ/标量不同，这里没有 `is_immutable()` 的硬拒绝——`match (in_ram, storage_type)` 的三条分支里，`Mutable` 明确走 `BinaryChunkedMmap`，让写入期能增量追加码。

### 第二步：按形态选后端

三条分支：`(_, Mutable)` 用 `QuantizedChunkedStorageBuilder::<ReadFile>` 构造 `BinaryChunkedMmap`；`(true, Immutable)` 用 `QuantizedRamStorageBuilder` 构造 `BinaryRam`；`(false, Immutable)` 用 `QuantizedStorageBuilder` 构造 `BinaryMmap`。`in_ram` 由 `is_ram(binary_config.memory_placement(), cold_vector_storage)` 决定：Pinned 强制内存、冷存储走 mmap、未设跟随原始向量冷热。多向量分支 `create_binary_multi` 用 u8 字打包，保留一点多条向量的变长布局与偏移表。

### 第三步：判断要不要统计量

`EncodedVectorsBin::encode` 开头用两个 match 决定统计需求：`storage_encoding_needs_states` 对 OneBit 为 false、TwoBits/OneAndHalfBits 为 true；`query_encoding_needs_stats` 对 SameAsStorage 继承前者、对 Scalar4bits/Scalar8bits 为 true。只要任一为真，就用 `calibration_vectors(orig_data.clone(), keep)` 取真实点、再 `VectorStats::build(calibration_data, dim)` 算每维 mean/stddev。删除占位被 `keep` 挡在统计之外——这一点和标量/PQ 的训练过滤同构，只是 BQ 的默认一位路径根本不需要训练。

### 第四步：逐向量编码并落盘

主循环遍历全部向量，先查 `stopped`，再 `EncodedBinVector::<TBitsStoreType>::encode(vector, &vector_stats, encoding)`。内部 `match encoding` 分派三个函数，结果用 `bytemuck::cast_slice` 转成字节片交给 `storage_builder.push_vector_data`。注意编码循环没有并行化（不像 PQ 用 rayon 加令牌环），因为位打包写入极快，瓶颈在存储追加而非计算。每条向量的码长度固定，后端按它预留每条记录的字节数。

### 第五步：写元数据并校验尺寸

编码完成后组装 `Metadata`，用 `atomic_save_json` 把元数据原子写到 `meta_path`（先 `create_dir_all` 建父目录）。`load` 时读回元数据，再 `validate_storage_vector_size(&result.encoded_vectors, result.quantized_vector_size())` 确认码文件每条记录长度与按维度/编码算出的码长一致。这个一次性校验让热路径的 `score_bytes` 可以信任"位串与查询等长"这一前提，不必每次打分都检查长度。

### 第六步：查询编码成三种形态

`encode_query` 先 `debug_assert` 查询维度等于配置维度，再 `encode_query_vector(query, &vector_stats, encoding, query_encoding)`。`SameAsStorage` 分支把查询也按库内 encoding 编成位串；`Scalar8bits` / `Scalar4bits` 分支调 `encode_scalar_query_vector`，用 8 或 4 位标量表示查询。若库内是 TwoBits / OneAndHalfBits，标量查询会先把向量复制两遍凑成扩展查询再编——源码注释解释了这与两位编码的两个 bit 半区对应。

### 第七步：位转置标量查询的构造

`_encode_scalar_query_vector` 把查询标量按"每维 4 或 8 位"写进 `TBitsStoreType` 序列，然后做位转置：按字长分批，把每批同一 bit 位置的值抽到一起。注释里的例子把 `[scalar_1..scalar_N]` 切成批，再把第 1 位、第 2 位……分别聚到连续的词里。这样 `xor_popcnt_scalar` 对一个 BQ 字能一次批量算出与多个标量位的异或贡献，省掉"从 BQ 位串里逐位取值"的循环。这是论文 Figure 2 的工程实现，也是非对称查询能保持高速的关键。

### 第八步：异或 popcount 打分

`score_bytes` 把码字节零拷贝转回 `TBitsStoreType` 切片，按查询分支算分：二进制分支调 `calculate_metric(vector_data_usize, &encoded_vector.encoded_vector, 1)`；标量分支传 4 或 8。`calculate_metric` 逐字调 `BitsStoreType::xor_popcnt`——u128 的 x86 实现按长度选择 SSE uint128/uint64/uint32 内核或标量兜底，aarch64 用 NEON。`HwMetric::Cpu` 按处理的字节数记账。打分结果再交给 `xor_metric` 换成配置语义下的距离分数。

### 第九步：把不同位数换成统一分数

`xor_metric(params, xor_product)` 先把 `xor_product` 当作不同位数的计数，`zeros_count = dim - xor_product`。Dot/Cosine 分支看 `params.invert`：invert 为真时返回 `xor_product - zeros_count`，否则返回 `zeros_count - xor_product`——也就是 NXOR 方向；L1/L2 分支条件取反，返回 XOR 方向。源码注释用 ±0.5 的四行小表说明：同号贡献正点积、异号贡献负点积，汉明距与点积在其中一一对应。注释还说明"一次减法换操作数顺序，而不是每个 case 都分支"，让矩阵内核能按块分支而非逐对混合。

### 第十步：库内两点比较与增量写

`score_internal(i, j)` 取两条库内码，逐字异或 popcount 后走同一个 `xor_metric`；冷存储时给 `HwMetric::VectorIoRead` 记账。`encode_internal_vector(id)` 直接把库内码复制成 `EncodedQueryBQ::Binary` 返回 `Some`——BQ 的码可以直接当查询，这使建图等场景能复用同一打分路径。`EncodedVectorsWrite::upsert_vector` 让可变后端能追加新向量：按当前编码重新打包一条码，交给存储后端的 `upsert_vector`，`flusher()` 落盘。这正是 `BinaryChunkedMmap` 存在的意义——BQ 是四种量化里唯一支持写入期增量维护的。

### 第十一步：粗召回后的重打分

BQ 粗排的分数与精确距离只是近似同序，位压缩越狠误差越大。搜索路径沿用公共逻辑：先 `is_quantized_search` 判断是否走量化，再 `get_oversampled_top` 把 TopK 放大若干倍，用位串粗排捞出候选；随后 `postprocess_search_result` 判断 `rescore`，用 `FilteredScorer` 传 `None` 量化存储强制回原始向量精排、`sort_unstable` 后截断回 TopK。BQ 页不重复展开这条路径，只记住结论：位压缩的误差被关在候选召回阶段，最终结果由原始向量矫正。

### 第十二步：从参数重建与文件清单

`parameters()` 把 `encoding`、`query_encoding`、`vector_stats` 打成 `BinaryParameters`，`from_parameters(encoded_vectors, vector_parameters, parameters)` 在另一处用同一组参数装配编码器——远程建图只传码不传元数据的场景靠它。`files()` / `immutable_files()` 把元数据路径纳入清单，保证段快照不漏元数据。`heap_size_bytes` 把码存储堆占用与 `vector_stats.elements_stats` 的容量相加，让内存计量覆盖统计量。这些接口让 BQ 码既能在只读段里被 mmap 高速扫描，也能在可变段里被追加。

### 第十三步：SSE4.2 与 AVX 的按长度分派

`BitsStoreType::xor_popcnt` 的 u8 实现展示了按长度分派的细节：x86 上若检测到 SSE4.2，长度大于 16 时调 `impl_xor_popcnt_sse_uint128` 一次吞 16 字节，大于 8 时退到 uint64 内核，大于 4 时退到 uint32，最后才逐字节标量累加。u128 实现类似但基数更大。这种"按剩余长度选最宽指令"的分派让短尾段也不浪费：主循环用宽指令吃掉整块，尾部用窄内核扫完。注释里标注了 `debug_assert!(v1.len() == v2.len())`——`validate_storage_vector_size` 在加载期保证位串等长，热路径才敢直接按等长假设逐字遍历。

### 第十四步：位转置为何省掉逐位提取

非对称标量查询的最大开销本应是"从 BQ 位串里逐位取值，再与标量对应位异或"。`EncodedScalarVector` 用位转置把这个循环翻转过来：把查询标量按字分批后，把每批第 0 位聚到一个字、第 1 位聚到下一个字……打分时取一个 BQ 字，与转置后的标量字批量异或、移位累加，一次算出多个位的贡献。源码注释引用论文 arXiv:2405.12497 的 Figure 2 作为这个布局的来源。4 位查询传 `u8::BITS/2 = 4`、8 位传 8 作 `query_bits_count`，`xor_popcnt_scalar` 据此决定一个标量字覆盖多少位。`score_bytes` 对三种查询形态分别传 1、4、8，让同一 `calculate_metric` 服务对称与非对称两条路径。

### 第十五步：统计量如何随配置传播

`BinaryParameters` 把 `encoding`、`query_encoding`、`vector_stats` 打成可迁移的参数包。`parameters()` 从元数据里抽出这三项，`from_parameters` 在远程建图、TQ-as-datatype 重编码等"只传码不传元数据"的场景里用它装配编码器，并校验 `stats.elements_stats.len() == dim`。统计量随配置传播的意义在于：TwoBits 的档位边界是每维 mean/stddev 决定的，换一批数据用同一份码时，必须带着原统计量解读，否则 `z-score` 的参考系就错了。这也是为什么 `encoding` 与 `query_encoding` 在元数据里序列化时用了 `skip_serializing_if`——默认 OneBit 与 SameAsStorage 不需要落盘，但一旦非默认就必须与统计量一起持久化。

### 第十六步：可变后端与只读后端的取舍

`create_binary` 的三分支不仅是"存哪儿"的选择，更是"能不能写"的选择。`Mutable` 恒走 `BinaryChunkedMmap`，即便设置 `in_ram=true` 也用分块存储——因为分块结构支持在尾部追加新块，而整块 mmap 文件一旦定长就难以扩容。这也解释了为什么 `EncodedVectorsWrite::upsert_vector` 只对可变后端有意义：它按当前 encoding 重新打包一条码，交给 `storage_builder` 的对应 id 位置写回。只读段走 `BinaryRam`/`BinaryMmap`，布局更紧凑、可整段映射，代价是不再接受写入，更新要靠段优化器产出新段。BQ 是四种量化里唯一支持增量写的，代价就是可变分支多一层分块管理。

### 第十七步：与标量、PQ 的恢复公式对比

三种量化的"打分后还原"方式截然不同，值得并排看。标量量化在码里存一个 f32 `vector_offset`，打分后乘 `alpha` 再补交叉项；乘积量化把查询侧做成 LUT，码字节直接查表，没有还原公式；二值量化既不存 offset 也不建 LUT，而是把 popcount 经 `xor_metric` 一次线性映射成距离。BQ 的还原最便宜——没有额外乘法表，只有 `dim`、`xor_product` 与一次减法——这也是它适合超大库粗召回的根本原因：候选池 Opening 得越大，每条距离计算省下的乘加就越可观。代价是这棵"便宜"换来的距离信号最粗糙，几乎必须配 `oversampling` 才能真正补回排序质量。

### 第十八步：从 `examples` 与测试看不变量

`encoded_vectors_binary.rs` 的测试覆盖了各编码位宽的往返、查询形态与打分方向。其中一个典型断言是"同号向量点积为正、异号为负"——用 ±0.5 的四个组合钉住 `xor_metric` 的符号语义；若哪天有人把 `invert` 的判断方向写反，这类测试会立刻失败。另一个不变量是 `validate_storage_vector_size`：加载期确认码文件每条长度与 `get_quantized_vector_size_from_params` 一致，热路径才敢假设"位串与查询等长"而逐字异或。把这两类不变量放在加载期与测试里，而不是散在打分数百万次的循环内，是 BQ 能在保持极简内核的同时不牺牲正确性的关键。

### 第十九步：矩阵批量打分路径

除了逐条的 `score_bytes`，BQ 还有面向多条候选批量打分的矩阵路径。`BinaryOperands` 把库内位串包装成 `MatrixOperands`，`depth` 用 `get_quantized_vector_size_from_params` 算出；`BinaryCombine` 持有 `VectorParameters`，把每个点积结果交给同一个 `xor_metric` 换算。这条路径让 `score_internal` 与批量候选打分共享同一套分数语义——无论是一次算一对库内向量，还是一批向量对一批向量，最终的方向判断（NXOR 还是 XOR）都收敛到 `xor_metric` 一处。`HwMetric::VectorIoRead` 只在冷存储时记账（`mul = usize::from(is_cold())`），内存读取不计 IO——这个细节让批量打分的性能统计不会把内存访问误算成磁盘 IO。

<figure class="wiki-viz" data-viz="qdrant-bq-code-size-scale" data-kind="space-scale" data-title="不同码长下的体积占比：一位码长只有标量的八分之一"></figure>

## 一次操作里数据怎么变

拿一条 8 维、值在 [-1,1] 的向量 `[0.9, -0.3, 0.1, -0.8, 0.5, -0.2, 0.7, -0.6]` 走 OneBit 编码，假设存储字长是 u8（每字 8 位，便于手算；真实单向量用 u128，每字 128 位）。

| 步 | 动作 | 数据状态 | 结果 |
|---|---|---|---|
| 0 | 判符号 | `v > 0.0` | `[1,0,1,0,1,0,1,0]` |
| 1 | 置位打包 | `encoded[0/8] |= 1 << (i%8)` | 位串 `0b01010101` |
| 2 | 落盘 | 一条向量 1 字节 | f32 原向量 32 字节 |
| 3 | 查询编码 | 查询也取符号位 | 查询位串 |
| 4 | 异或 | `v1 ^ v2` | 不同位的位置 |
| 5 | popcount | 数异或结果的 1 | 汉明距 |
| 6 | 换分数 | `xor_metric` 按距离与 invert | 近似分 |
| 7 | 过采样 | 多捞候选 | 候选池 |
| 8 | 重打分 | 原始向量精排 | TopK |

第 2 步的体积账：8 维 f32 是 32 字节，一位编码是 1 字节，正好三十二分之一；换成 768 维则一组 u128 字（6 字=96 字节）对 3072 字节，还是三十二分之一。第 3 步若改用 `Scalar8bits` 查询，查询不再是 1 字节而是 8 字节（每维一字节），但打分时能区分"同为 1 但幅值不同"的候选，粗召回质量更高——这就是非对称查询的空间换精度。

第 6 步的 `xor_metric` 让同一个 popcount 结果服务不同度量：Dot/Cosine 用 NXOR 方向（同号越多分越高），L1/L2 用 XOR 方向（不同位越多距离越大），`invert` 再决定最终符号。这一步没有浮点乘加，只是几次整数减法。

### 两位编码的分档例子

同一向量若用 TwoBits，先按每维统计量算 z-score，再按 `SIGMAS = 2/3` 分三档：`00`（远低于均值）、`10`（接近均值）、`11`（远高于均值）。两位需要两个半区，8 维占 16 位＝2 字节，是 f32 的十六分之一——仍比一位大，但保留了"接近零"这一档，避免符号位在 0 附近抖动。1.5 位把第二半区压到相邻值共享，8 维占 12 位、`(8*3).div_ceil(2)`，仍按字长取整到字节。

### 为什么必须配重打分

一条 `[0.01, 0.02, ...]` 的全小正值向量与 `[0.9, 0.8, ...]` 的全大正值向量在 OneBit 下位串相同，汉明距为 0，但语义完全不同。粗排只能把这类候选一视同仁地捞进来；真正的区分靠原始向量重打分。所以 BQ 的定位是"极便宜的候选生成器"，不是"最终排序器"——这与它的三十二分之一压缩一起构成了超大库粗召回的完整方案。

## 关键取舍

**一位符号 vs 两位分档。** OneBit 极省空间且无需训练，但丢掉全部幅值；TwoBits 用每维 mean/stddev 分三档，多一倍空间换回"接近零"信息。SIGMAS=2/3 是源码常量，不是可调参数。

**对称位串 vs 非对称标量查询。** `SameAsStorage` 查询也是位串，打分最快；`Scalar4bits`/`Scalar8bits` 查询保留精度，靠位转置布局维持速度。这是一条显式的召回/成本曲线，由 `query_encoding` 配置选择。

**可变后端 vs 更紧凑布局。** BQ 允许 `BinaryChunkedMmap` 增量写入，代价是分块映射的管理复杂度；只读段走 `BinaryRam`/`BinaryMmap`，布局更紧凑。这是四种量化里唯一支持 upsert 的。

**u128 单向量 vs u8 多向量。** 单向量按 128 位字打包，SSE/AVX 一次吞多个字；多向量按 u8 字打包，便于变长切分。同一套编码因驻留形态换了字长，段侧 `quantized_vector_size` 对两者传不同泛型参数。

**按距离换分数而非固定汉明距。** `xor_metric` 按 DistanceType 与 invert 选 NXOR/XOR 方向，让同一 popcount 内核服务四种度量。代价是分数是近似值，不能直接当精确距离用。

## 边界与常见误解

- **以为 BQ 只有一位编码。** 错。`Encoding` 有 OneBit、TwoBits、OneAndHalfBits 三个变体；后两者要 `VectorStats`。
- **以为一维压一位就一定是维度除以八字节。** 要按字长向上取整：单向量用 u128，100 维占 128 位＝16 字节，不是 12.5 字节。
- **以为查询也二值化。** 不一定。`QueryEncoding` 可选 `Scalar4bits`/`Scalar8bits` 做非对称查询，查询保留更多精度。
- **以为打分就是原始汉明距。** 错。`xor_metric` 按距离类型与 `invert` 把 popcount 换成 NXOR 或 XOR 方向分数。
- **以为 BQ 码不能当查询。** 与 PQ 相反：`encode_internal_vector` 返回 `Some`，BQ 码可直接组成对称查询。
- **以为改 `memory` 不用重建。** `memory_placement()` 把新参数与废弃 `always_ram` 合并，改放置策略会触发配置不匹配重建（与其余量化一致）。
- **以为 BQ 不可变。** 错。`create_binary` 的 `Mutable` 分支走 `BinaryChunkedMmap`，`upsert_vector` 支持增量写；这是 BQ 与 PQ/标量最大的工程差异。
- **以为一位编码适合任意值域。** 源码注释写明期望值在 [-1,1]；幅度信息被完全丢弃，值域不匹配会让近似变差。
- **以为体积严格三十二分之一。** 对 768 维恰好成立（96 字节对 3072 字节）；维度不能被 128 整除时要按 u128 字向上取整，略高于 1/32。
- **以为粗排分数能直接当最终分。** 不能。必须 `get_oversampled_top` 放大候选、`postprocess_search_result` 用原始向量重打分，否则同符号不同幅值的向量会误排。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/quantization/src/encoded_vectors_binary.rs` | `EncodedVectorsBin::encode` | 编码总入口，按需决定是否建统计量 |
| `lib/quantization/src/encoded_vectors_binary.rs` | `encode_one_bit_vector` / `encode_two_bits_value` | 符号位与 z-score 分档编码 |
| `lib/quantization/src/encoded_vectors_binary.rs` | `stored_bits` / `get_quantized_vector_size_from_params` | 有效位数到按字取整的码长换算 |
| `lib/quantization/src/encoded_vectors_binary.rs` | `EncodedQueryBQ` / `encode_scalar_query_vector` | 三种查询形态与位转置标量 |
| `lib/quantization/src/encoded_vectors_binary.rs` | `BitsStoreType::xor_popcnt` / `xor_metric` | 异或 popcount 内核与分数换算 |
| `lib/quantization/src/encoded_vectors_binary.rs` | `encode_internal_vector` / `upsert_vector` | 码可当查询、可变后端增量写 |
| `lib/segment/src/types.rs` | `BinaryQuantizationConfig` | 编码/查询编码/内存放置配置 |
| `lib/segment/src/vector_storage/quantized/quantized_vectors.rs` | `quantized_vector_size` | 单向量 u128、多向量 u8 的码长分派 |
| `lib/segment/src/vector_storage/quantized/quantized_vectors/binary/create.rs` | `create_binary` | 三分支后端选取与段侧构建 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`encoded_vectors_binary.rs`、`binary/create.rs` 的直接出处。
- [BQ 与非对称标量查询论文（arXiv:2405.12497）](https://arxiv.org/abs/2405.12497)：位转置标量查询布局的来源，源码注释引用其 Figure 2。
- [Qdrant 量化文档](https://qdrant.tech/documentation/guides/quantization/)：二值量化配置与重打分的用户侧说明。

## 与主核 / AI 的关系

主核（`engine/db/`）若要实现二值量化，这一页提供四条可迁移的经验。

1. **极致压缩要与粗召回配对。** 一位丢掉幅值，单独用必然误排；用"极便宜候选生成 + 原始向量精排"两级结构才可控。给 agent 设计检索时，先想清楚近似层输出的是候选还是结果。
2. **非对称是有方向的设计。** 查询可用 4/8 位标量、库内仍是位串，靠位转置维持速度。给 agent 写近似打分时，别默认"查询和库内必须同形态"。
3. **不变式要在加载期校验。** `validate_storage_vector_size` 让热路径的逐字异或不用每次判长度。给 agent 写二进制格式时，把"能让热路径省掉判断"的不变式集中校验。
4. **同一内核服务多种度量。** `xor_metric` 用一次减法换操作数方向，避免逐对分支。给 agent 写 SIMD 打分时，把度量差异收敛到块级分支，而不是塞进最内层循环。
