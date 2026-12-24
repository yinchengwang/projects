---
project: diskann
feature: element-types-vector-repr
title: "元素类型转换与向量表示：VectorRepr 接通距离与还原，f16 和整数并不是同一张图精度选项"
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/utils/vector_repr.rs
    symbols: [VectorElement, VectorRepr, NativeTypeLengthError, distance, query_distance, as_f32, as_f32_into, BufferedDistance]
  - path: diskann-vector/src/half.rs
    symbols: [Half]
  - path: diskann-vector/src/conversion.rs
    symbols: [CastFromSlice, SliceCast, SIMDConvert, simd_convert, handle_small, emit_length_error, test_cast_from_slice]
  - path: diskann/src/internal/convert_f32.rs
    symbols: [ConvertF32, convert_f32]
  - path: diskann-wide/src/traits.rs
    symbols: [SIMDCast, SIMDReinterpret, SIMDFloat, SIMDUnsigned, SIMDSigned]
  - path: diskann-wide/src/arch/x86_64/v3/conversion.rs
    symbols: [simd_cast, from]
---
## 先讲个场景

同一个特征数组可以计算两个节点的距离，也能还原用于后端模型的其他计算步骤；两种用途不能只看宽度。模型通常输出一维 f32 特征。若索引想把每个节点改存 f16 或整数，就要明确原图和查询用的是什么元素、谁负责转换、比较后还取不取回高精度向量。半精度尾数更短，写入可能舍入；整数须有相应度量与尺度，不能仅凭精确转换一个样本就认定适用于全部输入。能否存储、积分或还原维度要先检查各自接口，单比字节宽度不能判定。下表箭头是能力关联，不代替实际内存所有权。同一个嵌入存入索引时，识别其原有元素类型，不能说明距离如何算或还原后会得到什么值。下面仅用图例解释这些接口之间的分工，它们并不替代测得的运行速度。

## 一句话职责

`VectorRepr` 为一类元素声明计算距离、预处理查询和还原 f32 的接口；`CastFromSlice` 与 `SIMDCast` 负责数值转换，`SIMDReinterpret` 只重新解释相同比特。能作为元素存放，不等于每种度量都可用；同一存储资格不保证已提供距离或还原方法。



<figure class="wiki-viz" data-viz="diskann-f84-vector-traits" data-kind="graph-relate" data-title="元素资格、度量能力与 f32 还原是三道接口；恢复出向量不消除原始节点 ID"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f84-vector-traits.html" title="元素资格、度量能力与 f32 还原是三道接口；恢复出向量不消除原始节点 ID" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 机制是什么

`VectorElement` 要求大小已知、`Pod`、`FromPrimitive`、`Default`、`Debug`、`Send`、`Sync`，使数据可保存与安全共享。`VectorRepr` 另有 `Error`、`Distance`、`QueryDistance`、`full_dimension`、`distance`、`query_distance`、`as_f32` 和 `as_f32_into`。`Distance` 对两端同类型的切片求分数，`QueryDistance` 接收固定一侧，可预存查询。`full_dimension` 取自还原后的向量维数；对于压缩表示，这不等于其原始切片长度。

`VectorElement` 实现的通用条件允许 `i8`、`i16`、`u8`、`u16` 等原始类型；这不表示每种都实现 `VectorRepr`。`VectorRepr` 的全精度实现及注释列及 `f32`、`Half`、`i8`、`u8`，而 `Half` 是 `half::f16` 的别名。每个 `distance(metric,dim)` 由元素类型和选项决定实际实现；不能仅见一个底层 functor 有相同数学定义，就把一种元素替换成另一种。若外部只剩原始类型，应查询该类型实际提供的度量，而不是假设所有整数均可按 f32 一样求每个度量。

`CastFromSlice` 面向目标可写切片，尝试保留可逆转换，否则对浮点采用最近舍入，对整数遵循相应数值转换规则。它与十进制文本解析不是一回事。`SIMDCast` 改变每个槽的标量类型，目标保持同样的槽数。`SIMDReinterpret` 改变位视图，例如 `u32x8` 可以解释成 `i8x32`，这仍常占同一段字节，但没有八份独立的 u8 数据；同样，读取位模式不能看作对每个浮点分量进行类型提升。

<figure class="wiki-viz" data-viz="diskann-f84-convert-pipeline" data-kind="flow-chart" data-title="转换路线先分数值规则与目标类型：f16 往返和整数转 f32 不同，重解比特又不同"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f84-convert-pipeline.html" title="转换路线先分数值规则与目标类型：f16 往返和整数转 f32 不同，重解比特又不同" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

<figure class="wiki-viz" data-viz="diskann-f84-width-buffer" data-kind="array-segments" data-title="同样的四维数据：f32 一行占16字节，f16 占8，i8 占4；只比较原始存储槽宽"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f84-width-buffer.html" title="同样的四维数据：f32 一行占16字节，f16 占8，i8 占4；只比较原始存储槽宽" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

`VectorElement` 要求大小已知、`Pod`、`Default`、`Debug`、`Send` 和 `Sync`，容许普通比特模式及基础类型默认构造。对于调用方，`VectorRepr` 还说明了可以怎样取得距离。它额外为距离 `Distance`、查询 `QueryDistance`、误差 `Error` 及还原方法提供声明，包括 `full_dimension`、`distance`、`query_distance`、`as_f32` 和 `as_f32_into`。`full_dimension` 表示还原后的向量维数，对压缩表示可以不同于原切片长度；`distance` 给两端同类型切片求分，`query_distance` 接固定一侧以便预处理。源码通用测试列出的基础元素不止 f32，但这不保证它们都有同等还原方法，更不保证每个度量都实际实现。

`BufferedDistance` 把查询、原生距离比较器和候选类型放在一起，f32 查询可以直接持有原来的 f32 切片，另一种表示则可能先借 `as_f32` 得到数值容器。其构造使用 `Box<[U]>` 与 `Distance<U,T>`，例如查询一侧已经转 f32，被比较的候选仍是 f16。关键是查询前处理只做一次，后面重复使用；并不是所有求距现在都需对每个候选重建缓冲。另一方面，调用者若需要坐标作为别的运算输入，就要另处理 `as_f32` 返回的对象，没有原生 f32 切片借用时可拥有临时数组。


`f16` 转 f32 只扩展二进制表示，不能补回 f32 转 f16 时舍掉的尾数。图中四槽只比较原始宽度：对相同数量的项，f32 项占四字节，f16 两字节，i8 一项一字节。能够把四位装进寄存器与能表示相同数值是两回事；例如 0.125 不是 i8 可表示的数值，而 -1、0、2 可存并转为相应 f32。对不同类型对拍时先核对可表示的数和编码；若目标已经具备所需距离，也不必先把所有向量取回到多维全精度表。

`SIMDReinterpret` 可以让一组 u32 位模式被读成更多 i8 槽，保存的字节并未因此膨胀；这只是对应寄存器宽度的再次解释。数值 `SIMDCast` 相反会执行转换，同一目标槽位的标量类型改变，目标槽数与源一致。槽数也是 CPU 操作概念，不能把同宽寄存器里有多少槽当作向量维数。例如一个 f32 转 f16 的向量仍是同样数量的分量，只是每项更短；缩放到新的范围、舍入相邻精度，再用于乘加，与只读未变的位不能相混。


## 怎么实现的

### 1. 原生距离与按需 f32 缓冲

`VectorRepr::distance` 接度量与可选维度，为具体元素配对给出比较器；`query_distance` 为查询侧创建某种 `QueryDistance`。如果该侧需要 f32，`BufferedDistance` 同时保存新缓冲和比较器。`ConvertF32::convert_f32` 对 f32 直接返回借用，对 i8、u8 和 f16 转换会拥有一个 Vec，f16 用 `CastFromSlice` 填出数值。后者是取 f32 数据的辅助，不是要求每个内部距离都先展开。需要就地看值时考虑返回对象的拥有关系，不能借出比临时容器活更久的引用。

### 2. 宽度转换和舍入边界

x86 V3/V4 的 f16 向量路径使用 `_mm256_cvtps_ph` 写入，参数选择最近舍入，读取则走 `_mm256_cvtph_ps`。f16 尾数比 f32 少，因此两个相邻 f32 可落成同一个半精度编码；再读到 f32 不会恢复原值。比如 `0.5`、`-0.5`、`0.125` 可以用二进制分数精确表示，但并不说明任意很接近的分量都无损。实际误差须看具体输入和比较的度量；本页不给出未经测试的召回保留率或加速倍数。

### 3. 等长写入、成批处理与尾部

`SliceCast` 挂接 f16 和 f32 的两个方向，`CastFromSlice` 又给可变切片与定长数组入口。`simd_convert` 先检查两段是否等长，不相等由已标明的错误路径终止，不能自行裁短再成功返回。长度够时按向量分块，剩余部分通过最后一段完整合法读写覆盖几个相同位置；这要求安全实施并保证结果对应。短于一个向量的输入走 `handle_small`，其前提不是只剩一小段就可越过切片边界。宽数及向量展开由具体架构决定，不可把 x86 八槽推广成所有实现。

### 4. 同一寄存器，数值或位解释

`SIMDCast` 表示数值转换，`SIMDReinterpret` 仅改变解读类型。x86 的实现里 `_mm256_cvtepi8_epi16` 等是逐项的扩展，而透明的重解释保留已存在位组，改变可读取的槽数量。`SIMDUnsigned`、`SIMDFloat` 等是向量运算能力组合，不依赖对新类型像素映射的猜想。不能拿 `i16` 和 `f32` 在某类指令里的透明包装猜同一数据分量，也不能用重解释将一串原始字节当数值舍入结果。

### 5. 查询比较和最后的标签仍须配对

预处理后的 `BufferedDistance` 使用 `DistanceProvider` 按查询长度创建具体比较器；如果调用传入的维度与固定维度不符，已特化的距离可能 panic。输出为 f32 不代表它与数学内积值同号，图搜索用较小分的相似度约定。写到输出结束时得到的是标量分值，索引仍凭原节点 ID 找目标；若另行用还原全精度向量重排，必须回到真实标签，不把一个分量值当 ID，也不能把它混作另一条度量的分数。

### 6. 随机测试不能覆盖每个实际损失机制

`conversion.rs` 用 `half::f16` 参考转换和随机 f32/f16 数据覆盖多种长度，包含比拟向量短和需要尾部覆盖的情况。Miri 的模式使用参考数值转换以避开其不持有的 intrinsics；它仍可查读取位置和正确引用范围，但不是实际硬件分支的性能证明。对新的压缩表示，须按自身精度和还原维查表与在产品数据上核实。若只把 f16 写到磁盘、重新读出后再看分数，这一步对应的损失大于仅在查询时加宽原有精确表示。

## 一次操作里数据怎么变

先取一位模型输入的 f32 分量。写进 f16 会舍去更多尾数，遇到相邻的半精度区间就可能舍入成同一数值；重新读到 f32 只得到编码所决定的值，无法区分原来的两个输入。取 `1.0`、`-0.5`、`0.125` 等可精确表示的二进分数，能观察无损的一侧，却不能保证任意特征无损。整数例子只取可表示的整值，如 `-1`、`0`、`2`，转为 f32 后仍是这些数；类型不能容纳的小数，不应写到整数例子中。

求距时，查询侧原有的 f32 查询不必先加工；若选择 f16 缓冲先转成 f32，再和仍保存的原生 f16 切片计算。`BufferedDistance<f16,f32>` 会在保存查询缓冲和比较器，在同一查询上的多次距离调用可复用预处理；它并未预先读入全部候选或给每个候选分配数组。若每次先用 as_f32 转换某个候选，虽然也可输入一个 f32 距离函数，却可能先创建新容器。两种方式允许的输入、内存承担和耗时要分别核对，不能只比两个函数的名称。

如果目标是先拿回所有高分候选的向量再排序，找得哪个 ID，与是否能在原图中存放 f16 是两回事。先由邻居 ID 取得候选，还原并核分值仍按相应约定；在结果表中混合做排序的数值、还原后的向量和原始输入字段时，别把重建坐标当成原来的查询缓存。尤其训练中从未量化过的高精度模型输出，与训练量化器逆映射的结果不是同一流程。这里仅做类型和数值转换，不能补足训练、码本或任何两精度检索之间未声明的一致性。

还原方法也不能被当作训练或校准步骤。例如只要求某次查询还原成一个 f32 向量，并不表示自动选好下一个码字或缩放因子。如果需要将还原向量写回，应先拥有可写存储，再使用对应的类型规则；不应越过合适类型反复把其当另一精度存入。若为某个物理引擎提供了整数坐标转换，那些坐标的运算约定由对象语义给出，通用的逐分量数值转换只做转换，不能代替其几何定义。

## 关键取舍

原生 f32 视图便宜、便于直接用 f32 算子，但每元素字节多；f16 占用两字节，精度与可能值变化是代价；整数更小，却要求相应尺度与度量。`BufferedDistance` 用一次查询变换换多次候选比较，内存要固定保存缓冲。`Deref` 返回的借用或拥有体不同，读取时须保证对象还活着；转换值写回目标需要另一个可写缓冲。原始类型资格、原生距离实现和还原接口不能一概视作同一个承诺，是否变快还须测真实硬件与访问模式。

## 边界与常见误解

- **不是所有存储元素都提供相同度量。** `VectorElement` 的普通数据、默认构造、调试与线程要求不包含 `VectorRepr` 的距离与还原；不同基础类型和压缩代理不能互相替代。任何未实现的度量组合都不因别处的 functor 存在而自动可调用。
- **不是 f16 和 f32 都表示同精度。** f16 对很多 f32 有损，重转回 f32 不会复原原尾数；比较并非只关乎缓存行可以容纳多少项。距离误差、节点排序与具体集的召回还须实际数据。
- **不是重解位与数值转换同一个动作。** `SIMDReinterpret` 不是类型提升，槽数或位分组可改变；`SIMDCast` 才执行相应数值规则。不能仅凭同一寄存器编组就把读码写成数值累加。
- **不是每次还原返回都是借来的切片。** f32 可直接借，f16 与整数可通过拥有容器转换；不要丢弃临时拥有者再持有它的 f32 视图。不同入口的失败方式可能为 Err 或 panic，先核输入长度，写目标也要能接收完整输出。
- **不是还原 F32 就改变了原节点或学习规则。** 这里的转换未训练码本或新增学术性逆过程。整数原值对应其度量约定，从量化码恢复出来的值仍是近似，不代表可以自动找回原全精度嵌入。

## 源码落点

| 位置 | 符号 | 观察点 |
|---|---|---|
| `diskann/src/utils/vector_repr.rs` | `VectorElement`、`VectorRepr`、`NativeTypeLengthError` | 资格、距离与还原接口 |
| `diskann/src/utils/vector_repr.rs` | `BufferedDistance`、`BufferedDistance::new` | 查询侧 f32 缓冲和已定维度的比较器 |
| `diskann-vector/src/conversion.rs` | `CastFromSlice`、`SliceCast`、`simd_convert`、`handle_small` | f16/f32 往返、长度检查、重叠尾段 |
| `diskann/src/internal/convert_f32.rs` | `ConvertF32`、`convert_f32` | f32 借用、f16 和整数转换分配 |
| `diskann-wide/src/traits.rs` | `SIMDCast`、`SIMDReinterpret` | 数值转换与位重解的区分 |

## 参考

- [DiskANN 源码](https://github.com/microsoft/DiskANN)：`diskann` 的 `VectorRepr`、`BufferedDistance` 和 `diskann-vector` 的转换测试。
- [IEEE 754 浮点格式](https://standards.ieee.org/ieee/754/6210/)：二进制浮点有效精度、指数和舍入标准基础；具体指令和 DiskANN 各路径还须单独核对。

## 与主核 / AI 的关系

主核若把模型给出的 f32 嵌入存为 f16，既可采用对应类型的原生距离，也可保存 f32 查询缓冲；输入误差与相似候选是否改变，需要带真实数据做 tolerant 测试。整数元素仅在相应量化或度量约定下有用：专家码本调参、量化训练与对原生整数运算的定义都不能凭 `VectorElement` 本自由完成。检索里即使先转换查询，节点仍按原 ID 存储；提高还原精度也不会凭空恢复丢弃的尾数。这页把存储、算分、还原分开，避免只改数组类型就声称压缩和召回都已解决。
