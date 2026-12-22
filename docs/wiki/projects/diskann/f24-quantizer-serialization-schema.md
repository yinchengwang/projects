---
project: diskann
feature: quantizer-serialization-schema
title: 量化器序列化与模式演进：版本写在文件标识符里，按字段槽位解析而不是按固定偏移硬读
page_type: feature
schema_version: 2
refs:
  - path: diskann-quantization/src/minmax/quantizer.rs
    symbols: [MinMaxQuantizer, try_deserialize, serialize, DeserializationError, GridScaleNotPositive, InvalidIdentifier]
  - path: diskann-quantization/src/algorithms/transforms/mod.rs
    symbols: [Transform, pack, try_unpack, TargetDim, InvalidTransformKind]
  - path: diskann-quantization/src/algorithms/transforms/double_hadamard.rs
    symbols: [pack, try_unpack, try_from_parts, DoubleHadamardError, Signs0Empty, SubsampleNotMonotonic]
  - path: diskann-quantization/src/algorithms/transforms/utils.rs
    symbols: [sign_to_bool, bool_to_sign, is_sign, subsample_indices]
  - path: diskann-quantization/src/spherical/iface.rs
    symbols: [try_deserialize, try_deserialize_from, InvalidIdentifier, UnsupportedBitWidth]
  - path: diskann-quantization/src/spherical/quantizer.rs
    symbols: [pack, try_unpack, DeserializationError, DimMismatch, MissingNorm, PreScaleNotPositive]
  - path: diskann-quantization/src/flatbuffers/minmax/quantizer_generated.rs
    symbols: [QUANTIZER_IDENTIFIER, root_as_quantizer, Quantizer, VT_TRANSFORM, VT_GRID_SCALE]
  - path: diskann-quantization/src/flatbuffers/transforms/transform_kind_generated.rs
    symbols: [TransformKind, RandomRotation, PaddingHadamard, DoubleHadamard, NullTransform, ENUM_VALUES_TRANSFORM_KIND]
  - path: diskann-quantization/schemas/minmax_v001.fbs
    symbols: [Quantizer]
  - path: diskann-quantization/schemas/spherical_v001.fbs
    symbols: [Quantizer, SphericalQuantizer, SupportedMetric]
  - path: diskann-quantization/schemas/transforms_v001.fbs
    symbols: [Transform, TransformKind, DoubleHadamard, PaddingHadamard, RandomRotation, NullTransform]
---

# 量化器序列化与模式演进：版本写在文件标识符里，按字段槽位解析而不是按固定偏移硬读

## 先讲个场景

训练一个 PQ 码本或一个 MinMax 量化器要花不少时间——PQ 要在每个分段上跑 k-means++ 和若干轮 Lloyds 迭代，球形量化还要拟合质心与均值范数。这些参数一旦算出来，使用者当然希望存盘：进程重启后直接加载，同一个量化器的压缩码和查询距离仍能对上号，不必强制使用者把整个训练集再跑一遍。问题在于存下去的字节以后怎么读回来——今天写入的文件，明天代码里多了一个「预缩放」字段，文件布局就变了，旧文件还能不能读？

一般的做法是「版本号 + 分支解析」。但 DiskANN 量化 crate 的做法更贴近 FlatBuffers 的惯用法：**结构版本编码在文件标识符里**。MinMax 的量化器缓冲以四字节 `mq00` 开头（`QUANTIZER_IDENTIFIER`），球形量化器是 `sq00`（`QUANTIZER_IDENTIFIER`）。加载器先做 `quantizer_buffer_has_identifier` 检查，再交给 `root_as_quantizer` 解析。FlatBuffers 的每个表字段带自己的 vtable 槽位偏移，所以「加字段」只要不改变已有字段的语义就不用改版本号——缺省字段读出来是默认值，旧代码会忽略新字段；只有语义不兼容的变更才需要换标识符。这一页讲清序列化的入口、文件里的内容长什么样、嵌套的变换 `Transform` 如何用一个 `union` 把四种变换装进同一个字段、加载时如何校验，以及为什么不能按「第 4 字节到第 8 字节是网格缩放」这种固定偏移去硬读。

<figure class="wiki-viz" data-viz="diskann-qser-buffer-lane" data-kind="struct-layout" data-title="FlatBuffer 缓冲的头部字节：根偏移、文件标识符与向后生长的表"></figure>

## 一句话职责

`MinMaxQuantizer::serialize(allocator)` 把 `transform` 与 `grid_scale` 两个字段写成一个带 `mq00` 标识的 FlatBuffer 字节缓冲（`Poly<[u8]>`）；`SphericalQuantizer` 的 `serialize` 写 `centroid` 向量、`transform`、`metric`、`mean_norm`、`pre_scale` 与 `nbits` 到 `sq00` 缓冲里。读回时 `MinMaxQuantizer::try_deserialize(data)` 先核对标识符、再从根表取 `transform` 和 `grid_scale`，把 `Transform` 的 `union` 按 kind 分支还原为对应变换枚举，并对每个数值字段重新做合法性校验。

## 机制是什么

### 版本信息的两种载体：文件标识符与 schema 名

`schemas/minmax_v001.fbs` 第一行 `include "transforms_v001.fbs"`，声明 `namespace Minmax` 与 `file_identifier "mq00"`，根类型是只有一个表的 `Quantizer { transform: Transforms.Transform (required); grid_scale: float32; }`。`spherical_v001.fbs` 类似，但标识符是 `sq00`，根表 `Quantizer` 包着 `SphericalQuantizer` 并以带 bits 的 `nbits:uint32` 区分位宽。文件名里的 `v001` 只是命名惯例，真正运行时被校验的是那四字节标识符。

FlatBuffers 的平面缓冲结构里，文件起始位置是一个 `uoffset` 指向根表；若不使用表首的 `root` 偏移前缀，则文件标识符固定位于字节偏移 4 到 8 之间。`minmax/quantizer.rs` 的测试 `deserialize_rejects_invalid_identifier` 正是翻写第 4 个字节验证它：`serialized[4] ^= 0xff` 后，`try_deserialize` 返回 `Err(DeserializationError::InvalidIdentifier)`。这说明加载器确实信任的是标识符而不是文件扩展名或文件名。

### 只能用 FlatBuffers 的解析器读它，不能固定偏移

表内每个字段的位置不保证等于声明顺序的连续排布：字段通过 vtable 中的 `VOffsetT`（如 `VT_TRANSFORM = 4`、`VT_GRID_SCALE = 6`）间接定位，标量字段还可能因对齐被填充，变长向量与字符串只存相对偏移。因此读 `grid_scale` 不能写成「从根表指针 + 某个常数」——正确做法是调用生成代码的访问器 `root.grid_scale()`。这也是为什么读取路径唯一入口是 `root_as_quantizer(data)` 而不是手工 `transmute`。

一个相关的设计点：`Transform` 表的字段是 `union TransformKind`，生成代码里每个 union 变体在运行时由两个值确定——类型标签（`TransformKind` 枚举：`RandomRotation = 1`、`PaddingHadamard = 2`、`DoubleHadamard = 3`、`NullTransform = 4`，`NONE = 0`）与一个共用槽位里的字段偏移。只改类型标签、或只改槽位引用的数据都会被解析器识别为不一致。

### 序列化的入口与返回类型

`MinMaxQuantizer::serialize<A: Allocator>(&self, allocator)` 返回 `Result<Poly<[u8], A>, AllocatorError>`。它用一个以该分配器分配的 `FlatBufferBuilder` 建缓冲（测试环境初始只预分配 1 字节，用于逼出扩容路径；生产是 1024 字节），先 `transform.pack(&mut buf)` 把变换写到缓冲里，再 `Quantizer::create` 造根表，`finish_quantizer_buffer` 收尾，最后 `Poly::from_iter(buf.finished_data().iter().copied(), allocator)` 把完成的字节拷进一个从属分配器的连续块并返回。之所以要再拷一遍，是因为 `FlatBufferBuilder` 内部按反向顺序把数据写进一块可增长的临时缓冲，`finished_data()` 只是这块缓冲的视图；返回的 `Poly` 则是一段长度与 `finished_data()` 完全一致、拥有所有权的独立副本，调用方在 builder 被 drop 之后依然能使用它。

### 加载端的三层校验

第一层是标识符：`fb::minmax::quantizer_buffer_has_identifier(data)` 返回假即 `InvalidIdentifier`。第二层是结构：`root_as_quantizer(data)?` 会把 `flatbuffers::InvalidFlatbuffer` 转成 `DeserializationError::InvalidFlatBuffer`。第三层是语义：`Transform::try_unpack(GlobalAllocator, root.transform())` 在还原变换时可能返回 `TransformError`，`Positive::new(root.grid_scale())` 若值为零、负或 NaN 则映射成 `DeserializationError::GridScaleNotPositive`。错误枚举还带 `AllocatorError` 与 `TransformError` 的透明转发，字段声明为 `#[non_exhaustive]`，后续添加新错误不会破坏调用方 `match`。

### 变换的 pack / unpack：四种变体各有自己的字段

`Transform::pack` 对 `Self` 的四个变体分支：`PaddingHadamard` 写到 `TransformKind::PaddingHadamard` 的 `t.pack(buf)`，`DoubleHadamard`、`Null`、以及 `cfg(feature = "linalg")` 下的 `RandomRotation` 同理。最后用 `Transform::create` 填入 `transform_type: kind` 与 `transform: Some(offset)`——注意 union 的值以 `WIPOffset::as_union_value` 取成统一类型。

`Transform::try_unpack` 的方向相反：依次尝 `proto.transform_as_padding_hadamard()`、`transform_as_random_rotation()`、`transform_as_double_hadamard()`、`transform_as_null_transform()`，每个成功即调对应变体的 `try_unpack`；全不匹配返回 `TransformError::InvalidTransformKind`。注意 `RandomRotation` 分支带 `#[cfg(feature = "linalg")]`：不启用 linalg 特性时即便数据里有随机旋转也读不回来，会落到 `InvalidTransformKind`——这是编译特性改变可读内容集合的实际例子。

### DoubleHadamard 的字段布局与校验

`schemas/transforms_v001.fbs` 里 `DoubleHadamard` 表有 `signs0:[bool] (required)`、`signs1:[bool] (required)`、`subsample:[uint32]` 三个字段（没有 `uint32` 的 `required` 标记，所以 `subsample` 可为空）。`pack` 先把 `self.signs0` 与 `self.signs1` 两个 `Poly<[u32]>`（每项是 `0` 或 `0x8000_0000`，即 `f32` 符号位）通过 `sign_to_bool` 映射成 `bool` 向量，`subsample` 若存在则 `create_vector(indices)`，然后 `DoubleHadamard::create`。`try_unpack` 反向把 `bool` 经 `bool_to_sign` 还原成 `u32` 符号位，`subsample` 用 `Some` / `None` 分支，最后调 `Self::try_from_parts(signs0, signs1, subsample)`。

`try_from_parts` 做一组不信任输入的一致性校验：`signs0` 不能为空（`Signs0Empty`）；`signs1.len() >= signs0.len()`（`Signs1TooSmall`）；所有 `signs0` 项必须是 0 或 `0x8000_0000`（`Signs0Invalid`，`signs1` 同理 `Signs1Invalid`）；`subsample` 若存在必须**严格递增**（`SubsampleNotMonotonic`）、非空（`InvalidSubsampleLength`）、末元素小于 `signs1.len()`（`LastSubsampleTooLarge`）。这些检查说明「从文件读出的变换矩阵」并非无条件可信——序列化的字节可以来自磁盘损坏、恶意修改或旧版 bug，重构对象时必须重新验证不变量。

### 球形量化器：更多字段与更严格的语义检查

`SphericalQuantizer` 的 `pack` 把 `self.shift`（质心）写成 `centroid` 向量、`self.transform.pack(buf)` 写嵌套变换、`metric` 经 `Into` 转成 `SupportedMetric`（枚举标记 SquaredL2 / InnerProduct / Cosine）、`mean_norm` 与 `pre_scale` 取 `Positive` 内部值。`try_unpack` 逐一还原并做四类检查：`metric().try_into()` 失败为 `InvalidMetric`；`shift.len() != transform.input_dim()` 报 `DimMismatch`（质心维度必须等于变换的输入维度）；`mean_norm` 非正报 `MissingNorm`；`pre_scale` 非正报 `PreScaleNotPositive`。`iface.rs` 的外层 `try_deserialize` 还先核对 `sq00` 标识、读取根表 `nbits` 与 `quantizer` 子表，若 `nbits != NBITS`（编译期特化的位宽）返回 `UnsupportedBitWidth(nbits)`。

<figure class="wiki-viz" data-viz="diskann-qser-load-flow" data-kind="flow-chart" data-title="加载分叉：标识、根解析、变换还原与语义校验"></figure>

## 数据结构长什么样

### 缓冲物理布局：偏移 0、4、8 各是什么

一个用 `finish_quantizer_buffer` 完成的普通（非 size-prefixed）FlatBuffer 缓存是这样组织的：

- **字节 0..4**：`uoffset_t`，指向根表位置（相对该字段起点的偏移）。
- **字节 4..8**：四字节文件标识符，MinMax 是 ASCII `mq00`，球形是 `sq00`。生成代码里 `QUANTIZER_IDENTIFIER: &str = "mq00"`。
- **字节 8 起**：数据区。FlatBuffers 是「从后往前」构建的：根表、嵌套表、向量都按写入顺序往前（低地址方向）增长，最后 `finish` 把根偏移与标识符补到头部。所以偏移 8 之后的具体内容取决于字段写入顺序与对齐，不能假设网格缩放紧跟标识符。

对应 schema，MinMax 根表 `Quantizer` 有两个字段：`transform`（表引用，槽 `VT_TRANSFORM = 4`）与 `grid_scale`（f32 标量，槽 `VT_GRID_SCALE = 6`）。槽号不是字节偏移，而是 vtable 内的 16 位条目索引。

### vtable 与表：读字段为何是间接的

FlatBuffers 每个表在对象前放一张 vtable，其中记录对象长度、vtable 长度以及各槽相对于对象起点的偏移；字段不存在于旧版数据里时，vtable 对应槽是 0，访问器返回默认值。生成代码把「按槽号读偏移」封装成 `Table::get::<T>(slot, default)`。因此同一个读取函数能同时服务「只有两个字段的旧表」与「多了一个可选字段的新表」——前提是新字段是可选的，旧数据缺它时用默认值。

### 变换子表与 union 的字节语义

`Transform` 表有一个 union 字段。FlatBuffers 的 union 在序列化时占两个槽：一个 `u8` 类型标签和一个表偏移；枚举 `TransformKind` 的合法值为 0 到 4（`ENUM_MIN_TRANSFORM_KIND` 到 `ENUM_MAX_TRANSFORM_KIND`）。对应的生成访问器 `transform_as_padding_hadamard()` 等，只在类型标签与请求类型匹配时把共用槽位解释成该类型的表，否则返回 `None`。当表对象里的 `transform_type` 与槽位不匹配、或类型标签越界时，解析要么返回 `None` 落到 `InvalidTransformKind`，要么被 `root` 解析前置校验拒绝。

### 变换三张表（按 schema 声明顺序）

| schema 表 | 字段 | 说明 |
|---|---|---|
| `RandomRotation` | `data:[float32]`（required）、`nrows:uint32`、`ncols:uint32` | 稠密旋转矩阵，仅在 `linalg` 特性下可读写 |
| `PaddingHadamard` | `signs:[bool]`（required）、`padded_dim:uint32`、`subsample:[uint32]` | 填充哈达玛的随机符号、补齐维与可选子采样下标 |
| `DoubleHadamard` | `signs0:[bool]`（required）、`signs1:[bool]`（required）、`subsample:[uint32]` | 两级带符号变换的两组符号与子采样下标 |
| `NullTransform` | `dim:uint32` | 仅记录维度 |

### 标识符与根表访问器

生成代码提供 `quantizer_buffer_has_identifier(buf)`、`root_as_quantizer(buf)`、`finish_quantizer_buffer(fbb, root)` 等函数；测试用的 `flatbuffers::to_flatbuffer` 辅助函数用 `FlatBufferBuilder::new()` 建一个默认分配器的缓冲，调用闭包填内容然后 `finish`。`QUANTIZER_IDENTIFIER` 以 `pub const` 暴露，调用方可以据此做外层检查。

### 一个具体例子：从 `MinMaxQuantizer` 到字节再回来

假设 `MinMaxQuantizer` 持有维度 16 的 `DoubleHadamard` 变换与 `grid_scale = 0.9`。调用 `serialize` 后返回约几百字节的 `Poly<[u8]>`（长度依赖变换表和向量的规模）。`try_deserialize` 读这些字节得到的新量化器与原来 `PartialEq` 相等（测试 `test_roundtrip_inner` 对 1/2/4/8 位四种位宽都验证了这一点，因为 Roundtrip 保证的是「量化器参数不变」而非码字不变）。对于 `DoubleHadamard`，被保留下来的不只是维度，还有两组由种子生成的随机符号位和可选子采样下标——它们是变换行为的一部分，丢掉就让重建后的量化结果不再一致。测试用 `make_hadamard_quantizer(dim, grid_scale, seed)` 特意用随机种子构造非平凡的变换，就是因为「只保存维度」的序列化在这种情形下会失败。同一份字节 `MinMaxQuantizer::try_deserialize` 能读，而 `root_as_quantizer` 也能直接读成只读视图；区别在于前者会做语义校验并把所有权迁入一个新的量化器结构。

<figure class="wiki-viz" data-viz="diskann-qser-vtable-offsets" data-kind="state-diff" data-title="同一张表在只有标量字段时与新加字段后的 vtable 对比"></figure>

## 怎么实现的

### 第一步：确认 feature 门禁与分配器

`serialize` / `try_deserialize` 全部标在 `#[cfg(feature = "flatbuffers")]` 下：Cargo.toml 里 `flatbuffers = ["dep:flatbuffers"]` 是可选依赖，没启用时这些方法根本不存在。方法签名泛型于 `A: Allocator + std::panic::UnwindSafe`，返回 `Poly<[u8], A>` 绑定分配器。Dimension 注释 `DEFAULT_SERIALIZED_BYTES` 在生产是 1024，测试里改为 1，以便触发多次 realloc 的路径，验证扩容时不 panic、且最终字节正确。

### 第二步：在 builder 内构造变换表

`serialize` 闭包主体：

```rust
let offset = transform.pack(&mut buf);
let root = fb::minmax::Quantizer::create(&mut buf, &fb::minmax::QuantizerArgs {
    transform: Some(offset),
    grid_scale: self.grid_scale.into_inner(),
});
(root, buf)
```

先写子表 `transform`，再写根表，因为 FlatBuffers 要求被引用的对象先于引用者落位。`Transform::pack` 内对四个变体分别构造 `WIPOffset`，并记住 `kind`：`TransformKind::PaddingHadamard`、`DoubleHadamard`、`NullTransform` 以及条件编译下的 `RandomRotation`。`fb::transforms::Transform::create` 接受 `TransformArgs { transform_type: kind, transform: Some(offset) }`。

### 第三步：在 builder 闭包外捕获分配失败

`FlatBufferBuilder::new_in(Poly::broadcast(0u8, DEFAULT_SERIALIZED_BYTES, allocator.clone())?)` 用一个初始缓冲起步；其后构造如果在扩容时遇到 `Allocator` 失败会 panic。外层 `std::panic::catch_unwind(move || { ... })` 捕获闭包，若 panic 载荷 downcast 成 `String` 且包含 `"AllocatorError"`，返回 `AllocatorError`；其余 panic 用 `resume_unwind` 重抛，不吞错。这是在内部使用会 panic 的构建器却对外返回 `Result` 的常见包装。

### 第四步：定稿并拷出最终字节

`fb::minmax::finish_quantizer_buffer(&mut buf, root)` 把 root offset 与 identifier 写到已定好的 buffer 头部；随后 `Poly::from_iter(buf.finished_data().iter().copied(), allocator)` 读出 `finished_data()` 的精确长度（不是预分配的 1024），复制到一块精确大小的 `Poly` 中返回。`finished_data()` 反映的是最终字节范围，所以调用方拿到的切片就正好可以被 `root_as_quantizer` 解析。

### 第五步：读取端先验标识符，再验 FlatBuffer 结构

`try_deserialize` 拿到 `&[u8]`。第一步 `fb::minmax::quantizer_buffer_has_identifier(data)` 读字节 4..8 与 `mq00` 比较，不符直接 `InvalidIdentifier`，连后续解析都跳过。第二步 `fb::minmax::root_as_quantizer(data)?` 走 FlatBuffers 生成的安全验证路径（可能失败于缓冲区太短、偏移越界、vtable 不一致等），失败映射为 `InvalidFlatBuffer`。第三步 `Transform::try_unpack(GlobalAllocator, root.transform())` 与第四步 `Positive::new(root.grid_scale()).map_err(...)` 做语义检查并组装新的 `MinMaxQuantizer`。

### 第六步：unpack 变换与子表一致性

`Transform::try_unpack` 实际依次检查 `transform_as_padding_hadamard`、`transform_as_random_rotation`（`linalg` 特性下）、`transform_as_double_hadamard`、`transform_as_null_transform`，逐一调对应变体的 `try_unpack`。对 `DoubleHadamard` 而言，子表必须同时给出 `signs0` 与 `signs1`，且被 `try_from_parts` 重新验证为空否、长度比较、每项是否合法符号位、子采样下标是否严格单调以及是否越界。这样即便缓冲区通过 FlatBuffers 结构校验，表内字段间的交叉约束仍会被检查，错误从 `DoubleHadamardError` 通过 `TransformError` 上卷到外层。

### 第七步：其他量化器上的同一模式

`MinMaxQuantizer` 之外，球形量化器采用同样的入口：`serialize` 在 root 表 `Quantizer` 内嵌 `SphericalQuantizer` 子表，并对 `nbits` 显式记录；`iface.rs` 中的 `try_deserialize` 先查 `sq00` 标识，再读 `root.nbits()` 与 `root.quantizer()`，若 `nbits != NBITS` 返回 `UnsupportedBitWidth(nbits)`，相等才调 `Self::try_deserialize_from(proto, alloc)` 进而 `SphericalQuantizer::try_unpack`。`SphericalQuantizer` 的 `pack` 与 `try_unpack` 负责 `shift`、嵌套变换、`metric`、`mean_norm`、`pre_scale` 的往返；`try_unpack` 额外验证质心长度等于变换输入维度、均值范数与预缩放为正。

### 第八步：为什么 `v001` 文件可以加字段

最简单的小结：FlatBuffers 的 vtable 机制解耦了「字段声明顺序」和「schema 升级」——读代码以槽号请求字段，不存在就取默认值，存在就按 vtable 给出的偏移读。因此，加字段（比如在收敛 transform 参数上追加一个可选布尔校验位）不需要改动旧文件，旧版本读新文件时也会忽略这个字段。代价是：若语义发生不兼容变化（例如 `grid_scale` 的单位或缩放公式调整），则必须修改标识符、换文件名或换 schema 版本；使用者读到了旧标识符就能明确区分。仓库当前的 schema 文件名带 `_v001` 正体现了这种「版本升级即改名」的约定，但运行时检查只依赖四字节标识本身。

### 第九步：校验错误可被调用方分支处理

`MinMaxQuantizer` 的 `DeserializationError` 变体包括 `InvalidIdentifier`、`InvalidFlatBuffer`、`AllocatorError`、`TransformError`、`GridScaleNotPositive`；`SphericalQuantizer` 这类还多出 `DimMismatch`、`MissingNorm`、`PreScaleNotPositive`、`InvalidMetric`、`UnsupportedBitWidth`（见其错误枚举与 `iface.rs` 的引用）。每个错误类型是 `thiserror` 派生，能用 `matches!` 判类别，因此调用方可以按「文件损坏」vs「以不兼容位宽读取」vs「分配失败」分流处理。

### 第十步：分配的成败不会让序列化半途崩溃

在测试部分（`serialize_allocation_failure_does_not_panic`），一个 `FlakyAllocator` 第一次分配成功以后总失败，调用 `serialize` 期望返回 `Err(AllocatorError)` 不 panic：`new_in` 初始化成功、真正写字段触发扩容时失败，被 `catch_unwind` 捕获后返回错误。`poly.rs` 说明 `Poly` 是「可自定义分配器的所有权缓冲区」。对使用方而言，序列化失败时没有半截文件写入：`serialize` 只在全部成功时返回 `Poly`，写盘是调用方在拿到字节之后的事。

## 一次操作里数据怎么变

一次「存盘再加载」从数据结构角度看，数据经过的形态变化如下：

| 阶段 | 调用 | 数据形态 | 读 / 写 |
|---|---|---|---|
| 1 | `quantizer.serialize(allocator)` | `MinMaxQuantizer` 对象（`transform` + `grid_scale`） | 只读 |
| 2 | `FlatBufferBuilder::new_in` | 分配器上 1024 字节（测试 1 字节）的初始 builder 缓存 | 分配 |
| 3 | `transform.pack(&mut buf)` | 在 builder 里写入变换子表 + union 的 `Transform` 表 | 写 |
| 4 | `Quantizer::create` + `finish_quantizer_buffer` | 根表写入；`finished_data()` 头四个字节是根偏移，紧接着四字节 `mq00` | 写 |
| 5 | `Poly::from_iter` | 长度精确等于 `finished_data()` 的 `Poly<[u8]>` | 拷贝并返回 |
| 6 | 调用方保存到磁盘 / 数据库 | 字节序列（带 `mq00` 标识） | — |
| 7 | `MinMaxQuantizer::try_deserialize(data)` | 检查 `mq00` 标识 → 验证并读到根表 | 只读数据切片 |
| 8 | `Transform::try_unpack` + `Positive::new(grid_scale)` | 从 union 类型标签分派，还原四个变体之一；校验网格缩放为正 | 构造新对象 |
| 9 | 返回值 | 新的 `MinMaxQuantizer`（拥有自己的分配器条目） | — |

为了看清字节层面的变化，可以把 `mq00` 文件的前 12 个字节按语义标注：偏移 0..4 是 32 位根偏移（小端，值取决于表在缓冲中的位置——由构建器决定，不同字段数量会导致不同的根偏移）；偏移 4..8 固定为 ASCII `mq00`（字节 0x6d、0x71、0x30、0x30）；偏移 8 起属于表与向量的区域，第一段是 vtable（两个槽：表对象长度 + 槽偏移）。测试里把第 4 个字节（偏移 4）翻转后加载失败，正说明校验针对的是标识字段，而不是整个文件长度或扩展名。

另一个重要状态变化在「校验失败」时：`try_deserialize` 只在全部检查通过后返回 `Ok(Self)`；任何一步失败都会返回对应 `Err`，不会产生半个初始化对象。并且它返回的 `Self` 通过 `Transform::try_unpack(GlobalAllocator, ...)` 使用全局分配器重新构建内部 `Poly`，与传入 `&[u8]` 的生命周期无关——因此加载完的量化器不借用输入缓冲，调用方随后即可释放或改写磁盘文件对应的内存。

还要区分两种返回结果的使用方式。`serialize` 返回 `Poly<[u8], A>` 是拥有所有权的数据块，既能继续被 `root_as_quantizer` 只读解释，也能直接复制到文件或发送到别的进程；它的长度等于 `finished_data().len()`，不含任何额外的前缀或填充。`try_deserialize` 返回的 `MinMaxQuantizer` 是「参数对象」而非缓冲：它的 `transform` 字段里每个 `Poly` 都是新分配并填充的，所以它不保存原字节的布局，下一次 `serialize` 生成的字节也不保证与原来逐字节相同（字段写入顺序、对齐与构建器版本都可能不同），但语义相同。对需要做内容寻址、版本对比的系统，应当把「同一量化器」比较建立在字段相等（`PartialEq`）而非字节相等上。

最后看一个外部分支：对球形量化器，文件根表还需要校验位宽参数。若数据由 `nbits=4` 的量化器写出而以特化于 `nbits=8` 的类型调用 `try_deserialize`，即使 `sq00` 标识正确，也会停在 `UnsupportedBitWidth(nbits)`——它描述的是位宽不匹配的格式不兼容，而不是文件损坏。这提醒调用方：加载前应知道目标类型期望的位宽，别指望类型系统从字节里自动推。相比之下，`MinMaxQuantizer` 的序列化不含位宽，因为每个压缩向量在自身 `NBITS` 常量下解释，量化器参数与位宽正交。

## 关键取舍

**取舍一：文件标识符而非单独版本号字段。** FlatBuffers 惯例用四个 ASCII 字符标识格式族（`mq00`/`sq00`），探测快（读四个字节即可）、能与文件头/魔数惯例一致；代价是无法在同一个标识符下区分 0.1 与 0.2 这种细微语义变化——那种情况只能靠 schema 演进（加字段）或换标识。仓库用 schema 文件名 `_v001` 记录，但那是开发者文档层面的版本，不是运行时校验对象。

**取舍二：FlatBuffers 而非自定二进制定长格式。** FlatBuffers 用 vtable 支持可选字段、向后兼容，不用按固定偏移读字节；代价是依赖 flatbuffers 库、生成代码体量更大、读取是相对 offset 的跳转访存。对于小到几百字节的量化器元数据，这些代价可以接受。

**取舍三：严格语义校验 vs 信任反序列化对象。** `DoubleHadamard::try_from_parts` 检查符号位合法与子采样单调；`SphericalQuantizer::try_unpack` 检查质心维度与变换一致、均值和预缩放为正。这些校验让载入外部数据不会构造出违反不变量的对象。代价是加载时有若干额外循环（符号位与子采样），但这些都只发生一次。

**取舍四：默认分配器 vs 可传分配器。** `serialize` 泛型于 `Allocator`，既能用全局堆，也能走 `Poly` 从属区域分配器以把整段缓冲放在指定 arena；`try_deserialize` 目前用 `GlobalAllocator` 构建 `Transform` 和 `Poly` 结构，内存来源较固定。分配器出错时常见做法是返回 `AllocatorError`，序列化里这靠 `catch_unwind` 捕获 builder 的 panic 并甄别 `"AllocatorError"` 消息，略显脆（依赖消息文本）。

**取舍五：`linalg` 特性决定可读的变体集合。** 不编译 `linalg` 时 `Transform::try_unpack` 不认 `RandomRotation`；有数据的旧文件要在无 `linalg` 的构建中加载会得到 `InvalidTransformKind`。这是把可选依赖（稠密随机旋转需要 `diskann-linalg` 的 `sgemm`）的可用性反映到反序列化接受集合上的直接后果。

## 边界与常见误解

**误解一：以为版本号是一个独立的整数版本字段。** 没有独立整数版本。版本体现在四字节文件标识符（`mq00` / `sq00`）与 schema 文件名 `_v001` 这种开发约定上；FlatBuffers 的 vtable 承担字段增删兼容，不是整数版本比较。

**误解二：以为「加了字段旧文件就读不了」。** 不一定。通过 FlatBuffers 增加可选字段，旧文件读取时新字段取默认值（例如 `subsample` 缺失就是 `None`）。只有必填字段缺失、类型标签未知、或新旧字段语义不兼容才真正读不了。

**误解三：以为可以直接按固定偏移读字段。** 不能。字段位置由 vtable 给出，变长向量与嵌套表以相对偏移存放，构建器的写入顺序还会影响布局。正确做法是调用生成的访问器或 `root_as_quantizer`。

**误解四：以为 `try_deserialize` 只检查标识符。** 还有结构校验（`InvalidFlatBuffer`）与语义校验（`GridScaleNotPositive`、`TransformError`、球形量化器的 `DimMismatch`/`MissingNorm`/`PreScaleNotPositive`）。FlatBuffers 结构合法并不代表字段间约束成立。

**误解五：以为 `serialize` 产出的是可原地 mmap 修改的文件。** `Poly<[u8]>` 是只读返回的字节缓冲；FlatBuffers 支持直接读取（不改表结构），但若调用方改了字节再 `try_deserialize` 需要重新验证。仓库做法是加载为 `MinMaxQuantizer` 对象而不是工作态直接使用。

**误解六：以为 `catch_unwind` 吞掉所有 panic。** 只有载荷是包含 `"AllocatorError"` 的字符串时才转为 `AllocatorError`，其他 panic 用 `resume_unwind` 重新抛出，防止把程序缺陷藏成分配错误。

**误解七：以为不带 flatbuffers 特性也能编译调用 `serialize`。** 不能，相关方法与 `flatbuffers::minmax` 模块都由 `#[cfg(feature = "flatbuffers")]` 门控；Cargo 清单里它是可选依赖。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann-quantization/src/minmax/quantizer.rs` | `MinMaxQuantizer::serialize` / `try_deserialize` | 存与读入口、`catch_unwind` 包装与错误枚举 |
| `diskann-quantization/src/algorithms/transforms/mod.rs` | `Transform::pack` / `try_unpack` | union 分支写入与按 kind 还原 |
| `diskann-quantization/src/algorithms/transforms/double_hadamard.rs` | `pack` / `try_unpack` / `try_from_parts` | 两组符号与子采样数组的往返与不变量校验 |
| `diskann-quantization/src/algorithms/transforms/utils.rs` | `sign_to_bool` / `bool_to_sign` | `u32` 符号位与 FlatBuffers bool 互转 |
| `diskann-quantization/src/spherical/iface.rs` | `try_deserialize` / `try_deserialize_from` | 球形量化器的标识检查、位宽比对与子表解包 |
| `diskann-quantization/src/spherical/quantizer.rs` | `pack` / `try_unpack` | 质心、指标、均值范数、预缩放的往返与校验 |
| `diskann-quantization/src/flatbuffers/minmax/quantizer_generated.rs` | `QUANTIZER_IDENTIFIER` / `root_as_quantizer` / `VT_TRANSFORM` / `VT_GRID_SCALE` | 生成代码：标识符常量、根解析与槽号 |
| `diskann-quantization/schemas/*.fbs` | `Quantizer` / `TransformKind` / `DoubleHadamard` | 字段定义与文件标识声明 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：量化器 FlatBuffers schema 与序列化代码出处。
- [FlatBuffers：FlexBuffers / 指南与 schema 语言](https://flatbuffers.dev/flatbuffers_guide_writing_schema.html)：vtable、union、file_identifier 与 required 字段的语义。
- [FlatBuffers Rust API 文档](https://docs.rs/flatbuffers/latest/flatbuffers/)：`FlatBufferBuilder`、`finished_data` 与生成的根解析函数。

## 与主核 / AI 的关系

主核或 agent 平台的持久化同样会面对「保存的对象将来格式变了怎么读」的问题：检查点、召回索引、量化器参数都可能跨版本。DiskANN 这个模块给出的五条做法可以直接借鉴：

1. **标识符先于内容。** 读文件前先验证魔数/格式标识，避免把做了压缩或改名的文件误当本格式解析。agent 平台的记忆文件可以同样以固定格式标签开头，加载器先验标签再分配结构。

2. **给字段留向后兼容槽位。** FlatBuffers 的 vtable 让旧数据缺新字段时取默认值。平台 JSON/Protobuf 也有类似能力，但关键是**新字段应可选**且默认值合理（像 `subsample: None`），否则新增一个必填字段就破坏全部旧文件。

3. **读入不可信数据要逐层校验。** 先结构（解析成功）再语义（数值为正、维度一致、子采样单调）。agent 从外部环境载入索引或配置时，任一数值型字段都应按同样标准复核，不要因为「能解析」就信任。

4. **失败不能留下半初始化对象。** `try_deserialize` 只在全部检查通过后返回 `Ok`；平台在从磁盘恢复记忆/索引时也应如此，失败时保持空态并给出可分支的错误类别（损坏/不兼容/资源不足）。

5. **分配器与缓冲区解耦。** `Poly<_, Alloc>` 可以在指定 arena 里分配，序列化结果不借用输入。agent 运行时把大块量化码放到受管内存区而不是普通堆，是可预测内存上限的一种做法。

量化器序列化本身就是「多模态索引持久化」的一环：f15 训练出的码本、f19 学到的网格缩放、本页的存读之外，还需要 transformer 的随机符号与子采样下标一并保存，否则重建后的压缩和距离与原先不一致。这页证明的是：这些参数能以带版本标识、可校验、向后兼容的方式落盘并读回。
