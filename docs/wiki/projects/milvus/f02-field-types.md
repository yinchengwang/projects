---
project: milvus
feature: field-types
title: 字段类型体系：标量、向量与稀疏列的统一表示
page_type: feature
schema_version: 2
refs:
  - path: pkg/util/typeutil/schema.go
    symbols: [EstimateSizePerRecord, IsVectorType, IsSparseFloatVectorType, GetVectorFieldSchemas, AppendFieldData, GetDynamicField]
  - path: internal/core/src/common/Types.h
    symbols: [DataType, GetDataTypeSize, IsBinaryVectorDataType, IsDenseFloatVectorDataType, IsSparseFloatVectorDataType, IsVectorArrayDataType]
  - path: internal/core/src/common/FieldData.h
    symbols: [FieldData, FieldDataVectorImpl, FieldDataSparseVectorImpl, FieldDataPtr, FillFieldData, DataSize]
  - path: pkg/util/typeutil/field_length_limit.go
    symbols: [GetSparseFloatVectorEstimateLength]
---

# 字段类型体系：标量、向量与稀疏列的统一表示

## 先讲个场景

你建了一个商品集合，字段有：`id`（`Int64`）、`price`（`Double`）、`title`（`VarChar`）、`title_vec`（`FloatVector`，768 维）和 `tag_vec`（`SparseFloatVector`）。客户端把一批商品写进去，服务端回「成功」。这时你大概不会去想：这些类型完全不同的值，进了服务端之后走的是同一条路吗？

答案是「先合流、再分派」。protobuf 里它们都装进同一个 `FieldData` 消息，只是 `Field` 一个 oneof 分支不同——标量走 `FieldData_Scalars`，向量走 `FieldData_Vectors`。写入链路上，`AppendFieldData` 按这个 oneof 再按具体的 `ScalarField` / `VectorField` 子类型一层层 switch，把一行行的值追加到目标列；到了 segcore，C++ 侧又用 `FieldData<T>` 模板为每个类型生成一个特化，稠密向量走 `FieldDataVectorImpl<float, false>`，稀疏向量走 `FieldDataSparseVectorImpl`，整数走 `FieldDataImpl<Type, true>`。同一张表里的不同列，在内存里根本不是同一种对象。

这就带出三个真问题。第一，类型枚举在 Go 侧和 C++ 侧各有一份，数值必须对得上，否则 Go 写出的字节会被 C++ 解成另一种类型。第二，稀疏向量没有固定维度——一列里每行的非零下标个数都不同，它凭什么和「768 维占满」的稠密列共用一套列抽象？第三，估算一行占多少内存时，变长类型和稀疏类型没法给出精确值，源码用的是什么近似？这一页沿着「枚举 → FieldData → 列布局」三层把这套分派讲清楚。

## 一句话职责

字段类型体系把标量、稠密向量、稀疏向量统一成一份 `DataType` 枚举和一个 `FieldData` 容器：Go 侧按类型分派序列化与大小估算（`EstimateSizePerRecord`、`AppendFieldData`），C++ 侧按类型把 `FieldData` 特化成不同的内存列（`FieldData<T>` 家族）；稠密向量按维度乘元素宽定长占满，稀疏向量按每行实际非零项动态占空间。

## 机制是什么

### 一份枚举，两段区间，两份镜像

`internal/core/src/common/Types.h` 里的 `enum class DataType` 是这套体系的权威定义。它按数值分三段：标量 `NONE=0` 到 `TIMESTAMPTZ=26`（中间 `BOOL=1`、`INT8=2`、`INT16=3`、`INT32=4`、`INT64=5`、`FLOAT=10`、`DOUBLE=11`、`VARCHAR=21`、`ARRAY=22`、`JSON=23`、`GEOMETRY=24`、`TEXT=25`），内部保留段 `ROW=50`，向量段 `VECTOR_BINARY=100` 到 `VECTOR_ARRAY=106`（`VECTOR_FLOAT=101`、`VECTOR_FLOAT16=102`、`VECTOR_BFLOAT16=103`、`VECTOR_SPARSE_U32_F32=104`、`VECTOR_INT8=105`、`VECTOR_ARRAY=106`）。紧挨着枚举的注释写着「See also: milvus-proto/proto/schema.proto」——Go 侧 `schemapb.DataType` 的取值必须与它逐一对齐。

这不是冗余：Go 侧用 protobuf 生成的结构体写 schema 与 `FieldData`，C++ 侧用这份 C++ 枚举解释字节。任何一个值在两边对不上，列就会被按错误的宽度解读。

### 定长与变长的分水岭

`GetDataTypeSize(data_type, dim)` 把定长类型的宽度写成一张 switch 表：`BOOL` 是 `sizeof(bool)`、`INT8` 是 1 字节、`INT16` 是 2 字节、`INT32`/`FLOAT` 是 4 字节、`INT64`/`DOUBLE`/`TIMESTAMPTZ` 是 8 字节；向量里 `VECTOR_FLOAT` 是 `sizeof(float) * dim`，`VECTOR_BINARY` 是 `dim / 8`（前面断言 `dim % 8 == 0`），`VECTOR_FLOAT16`/`VECTOR_BFLOAT16` 是各自宽度乘 `dim`，`VECTOR_INT8` 是 `dim`。

关键在 default 分支：它直接抛 `DataTypeInvalid`，注释写明「故意不支持 `VECTOR_SPARSE_U32_F32` 和 `VARCHAR` 这类变长类型」。也就是说，稀疏向量和字符串**不能**用这个函数估宽——它们每行的大小都不一样，调用方必须自己处理。这一个设计决定，直接造成了 Go 侧和 C++ 侧各有一套变长类型的特殊逻辑。

### 七个判定函数，各管一类

C++ 侧没有用「数值 >= 100 就是向量」这种偷懒判法，而是列了一组谓词：`IsBinaryVectorDataType`（只认 `VECTOR_BINARY`）、`IsDenseFloatVectorDataType`（`VECTOR_FLOAT`/`VECTOR_FLOAT16`/`VECTOR_BFLOAT16`）、`IsSparseFloatVectorDataType`（只认 `VECTOR_SPARSE_U32_F32`）、`IsIntVectorDataType`（只认 `VECTOR_INT8`）、`IsVectorArrayDataType`（只认 `VECTOR_ARRAY`），再由 `IsFloatVectorDataType` 把稠密和稀疏合起来。Go 侧同理，`IsVectorType` 由 binary/float/int/vectorArray 四类组合而成，`IsSparseFloatVectorType` 只有一个判定。判定函数的粒度刚好对应内存布局的差异：稠密定宽、稀疏变长、二进制按位、数组按元素，不能混为一谈。

<figure class="wiki-viz" data-viz="milvus-fieldtypes-dispatch" data-kind="matrix-grid" data-title="FieldData 按数据类型分派写读的矩阵：从 oneof 分支到列特化"></figure>

### 稀疏列为什么单独走一条路

稠密向量的一行是 `dim` 个浮点，宽度固定，所以 `FieldDataVectorImpl<float, false>` 能开出一块 `valid_count * dim` 的连续缓冲，用 `RawValue(offset)` 按 `物理偏移 * dim` 直接定位。稀疏向量的一行是 `knowhere::sparse::SparseRow`，里面只有非零项的下标和值；`FieldDataSparseVectorImpl` 虽然继承了 `FieldDataVectorImpl`，但构造时把 `dim` 传成 1，真正用到的维度记在 `vec_dim_` 里，并且每来一行都用 `std::max` 更新成当前见过的最大维度。它的 `DataSize()` 不是「宽度乘行数」，而是循环每行调一次 `data_byte_size()` 累加——这就是「稀疏列省空间的代价是每行要单独算宽度」在代码里的样子。

## 数据结构长什么样

### `FieldData` 的 oneof 与两级分派

protobuf 侧的 `FieldData` 用一个 `Field` oneof 区分两大类：`FieldData_Scalars` 里套 `ScalarField`（它自己的 `Data` 又是 `BoolData`/`LongData`/`FloatData` 等 oneof），`FieldData_Vectors` 里套 `VectorField`（`Data` 是 `FloatVector`/`BinaryVector`/`Float16Vector` 等 oneof）。这个结构决定了 `AppendFieldData` 的分派必然是两层的：先看 `FieldData.Field` 是 scalars 还是 vectors，再看内层 `Data` 的具体类型。

```go
switch fieldType := fieldData.Field.(type) {
case *schemapb.FieldData_Scalars:
    switch srcScalar := fieldType.Scalars.Data.(type) {
    case *schemapb.ScalarField_BoolData:   // 追加 bool
    case *schemapb.ScalarField_LongData:   // 追加 int64
    // …其余标量
    }
case *schemapb.FieldData_Vectors:
    // 按 VectorField.Data 的具体类型追加
}
```

`AppendFieldData(dst, src, idx, fieldIdxs...)` 每次只复制一行。它先按 `FieldId` 在 `dst` 里找目标列——常见情况下 `dst` 与 `src` 下标平行，直接按 index 命中；不平行时才惰性建一张 `dstMap`。找不到就新建 `FieldData`，并继承 `Type`、`FieldName`、`FieldId`、`IsDynamic` 四个头字段。这里能看出「统一表示」的含义：无论哪种类型，列的身份都由 `FieldId` 决定，类型只是这一列如何解释字节的属性。

### 两套 oneof 把类型拆成两级

protobuf 侧的类型表达不是单个字段，而是嵌套的两级 oneof。外层 `FieldData.Field` 只有两种合法形态：`FieldData_Scalars` 装标量、`FieldData_Vectors` 装向量。内层才真正区分具体类型——`ScalarField.Data` 可以是 `BoolData`、`LongData`、`DoubleData`、`StringData` 等，`VectorField.Data` 可以是 `FloatVector`、`BinaryVector`、`Float16Vector`、`SparseFloatVector` 等。

这个结构直接决定了读取代码必须写两层 switch：外层判标量还是向量，内层判哪一种。好处是新增一个类型只需在内层加一个 case，不破坏外层结构；代价是任何"遍历所有列"的逻辑都要完整覆盖两级分支，漏掉内层某个 case 就会静默丢列。`AppendFieldData` 里那一长串 case 就是这样来的——它不是风格问题，而是 protobuf 结构强加的形状。

### 定宽表覆盖不到哪里

`GetDataTypeSize` 的 switch 覆盖了 `BOOL`、`INT8`、`INT16`、`INT32`、`INT64`、`FLOAT`、`DOUBLE`、`TIMESTAMPTZ` 八种标量，以及 `VECTOR_FLOAT`、`VECTOR_BINARY`、`VECTOR_FLOAT16`、`VECTOR_BFLOAT16`、`VECTOR_INT8` 五种向量。`VECTOR_SPARSE_U32_F32` 与 `VARCHAR` 这类变长类型故意留在表外，default 分支抛 `DataTypeInvalid`。源码注释写得很清楚：调用方必须自己处理变长类型，不能把它们传进来。

这也是为什么 Go 侧的估算函数另起一套：`EstimateSizePerRecord` 对变长标量走 `getVarFieldLength`，对稀疏向量走 `GetSparseFloatVectorEstimateLength`。两条路互不复用，正对应「定宽走乘法、变长走策略」的分界。

### C++ 侧的 `FieldData<T>` 家族

`internal/core/src/common/FieldData.h` 用模板特化给出了每种类型的内存列：

| 特化 | 基类 | 一行如何定位 |
|---|---|---|
| `FieldData<int64_t>` 等标量 | `FieldDataImpl<Type, true>` | `RawValue(offset)` 按元素宽度取 |
| `FieldData<FloatVector>` | `FieldDataVectorImpl<float, false>` | `物理偏移 * dim` 起连续 `dim` 个浮点 |
| `FieldData<BinaryVector>` | `FieldDataVectorImpl<uint8_t, false>` | 同上，元素宽 1 字节 |
| `FieldData<SparseFloatVector>` | `FieldDataSparseVectorImpl` | `data_[i].data_byte_size()` 逐行变长 |
| `FieldData<Json>` / `FieldData<Array>` | 各自的 Impl | 变长，单独实现 |

所有列的句柄都是 `FieldDataPtr`（`std::shared_ptr<FieldDataBase>`），管道里传的是基类指针，具体类型靠虚方法 `RawValue`、`DataSize`、`FillFieldData` 多态。这就是跨语言边界的终点：Go 字节进来，按 `DataType` 造出对应的 `FieldDataPtr`，之后 segcore 只面向基类编程。

### 可空列的逻辑偏移映射

`FieldDataVectorImpl` 里藏着一个 `LogicalToPhysicalMapping`：可空列里，空行不占数据缓冲，所以「第 i 行」和「缓冲里第 i 个元素」不是一回事。它有两个结构——有效比例低于 10% 时用 `l2p_map`（哈希表），否则用 `l2p_vec`（数组）；`get_physical_offset(logical_offset)` 先查映射，查不到返回 -1 表示空。`RawValue` 拿到 -1 就返回空指针。这段逻辑对稠密和稀疏向量是共用的，因为两者都可能可空。

<figure class="wiki-viz" data-viz="milvus-fieldtypes-layers" data-kind="arch-layers" data-title="Go 侧字段定义到 C++ 侧列布局的层级：类型在哪里被翻译"></figure>

## 怎么实现的

### 第一步：建集时先定枚举，写入时只读枚举

字段类型在建集那一刻就固化进 `FieldSchema.DataType`。写入路径不再判定「这个字段该是什么类型」，而是直接拿 schema 里的类型去分派。`GetVectorFieldSchemas` 从 collection schema 里筛出所有向量字段，`GetDynamicField` 找出动态列，两者都是遍历 `fields` 数组按 `DataType` 判定——类型体系是写入分派的输入，不是写入时才产生的结论。

### 第二步：Go 侧估算一行大小

`EstimateSizePerRecord(schema)` 把 `customPolicy` 交给 `estimateSizeBy`，逐字段按类型累加：定长标量直接加 1/2/4/8；`VarChar`/`Text`/`Array`/`JSON`/`Geometry` 走 `getVarFieldLength` 按策略取长度；`BinaryVector` 取 `dim / 8`；`FloatVector` 取 `dim * 4`；`Float16Vector`/`BFloat16Vector` 取 `dim * 2`；`Int8Vector` 取 `dim`；`SparseFloatVector` 走 `GetSparseFloatVectorEstimateLength()`。数据节点用这个估算值当写缓冲的阈值——这是类型宽度第一次真正影响运行时行为。

### 第三步：稀疏向量的估算为什么是个常数

`GetSparseFloatVectorEstimateLength()` 从 `sparseEstimateLength` 原子值里读一个可热更的近似值，小于等于 0 时回退到 `defaultSparseFloatEstimateLength`。源码注释解释了这个近似从哪来：稀疏向量的大小取决于非零项个数，没有统一值，于是拿 SPLADE 生成的、约 150 个非零项的向量当参考。这是一个诚实的妥协——它只用于容量规划，不用于精确计费。

### 第四步：追加一行时的两级 switch

`AppendFieldData` 对每个源列调 `GetFieldDataValidData` 取有效性位图，算出 `valid` 值，然后按 oneof 分支追加。标量分支里再按 `BoolData`/`LongData`/`DoubleData`/`StringData` 等子类型把 `src[].Data[idx]` 拷进目标；向量分支按 `FloatVector`/`BinaryVector` 等拷。新列创建时继承的三个身份字段里，`IsDynamic` 尤其重要——它让动态列在归并时依然能被识别为动态，不会被当成固定列。

### 第五步：字节过 CGO 边界后按类型造列

segcore 收到的仍是 protobuf 字节。`FieldData` 的特化构造函数按 `DataType` 分配缓冲：定长列开 `num_rows * 元素宽`（向量再乘 `dim`），稀疏列开 `num_rows` 个 `SparseRow`。`FillFieldData` 把字节填进去时，稠密向量按连续块 memcpy，稀疏向量走 `CopyRowsAndUpdateDim` 逐行拷贝并更新 `vec_dim_`。同一份字节，因为类型不同，走了完全不同的内存路径。

### 第六步：读取时按类型还原

查询路径拿到 `FieldDataPtr` 后调虚方法：`RawValue(offset)` 返回一行起点，`DataSize(offset)` 返回这一行的字节数。稠密向量的 `DataSize(offset)` 恒等于 `sizeof(Type) * dim`，稀疏向量的则是 `data_[offset].data_byte_size()`。上层归并（`AppendFieldData` 等服务侧逻辑）不关心这个差异——它只负责按字节把结果拼回 `FieldData`，类型解释权始终在 schema 手里。

### 第七步：判定函数把边界钉死

`IsBinaryVectorDataType` 等谓词看似简单，却是很多分支的入口：`GetDataTypeSize` 的 default 抛错、`FieldData` 特化的选择、索引构建路径的类型检查，都以它们为门。把「是不是向量」拆成五个细粒度谓词而不是一个大而全的判断，好处是每类向量的特殊处理都有明确的落点；代价是新增类型时必须同时更新 Go 与 C++ 两份列表，漏一处就出现跨语言不一致。

<figure class="wiki-viz" data-viz="milvus-fieldtypes-width" data-kind="state-diff" data-title="稠密向量与稀疏向量的存储宽度差异：定宽缓冲 vs 逐行变长"></figure>

## 一次操作里数据怎么变

拿前面那张商品表的一次插入看，只追踪 `price`、`title_vec`、`tag_vec` 三列从客户端到 segcore 的形态：

| 步 | `price`（Double） | `title_vec`（FloatVector,768） | `tag_vec`（SparseFloatVector） |
|---|---|---|---|
| 客户端 | JSON 里的数字 | 768 个浮点数组 | `{下标:值}` 的映射 |
| protobuf | `FieldData_Scalars.DoubleData` | `FieldData_Vectors.FloatVector` | `FieldData_Vectors.SparseFloatVector` |
| `EstimateSizePerRecord` | +8 | +768×4 = 3072 | +`GetSparseFloatVectorEstimateLength()` |
| `AppendFieldData` | 按 `DoubleData` 子类型拷一行 | 拷 768 个浮点 | 拷非零项映射 |
| segcore 列 | `FieldDataImpl<double,true>` | `FieldDataVectorImpl<float,false>` | `FieldDataSparseVectorImpl` |
| 单行宽度 | 8 字节 | 3072 字节 | `data_[i].data_byte_size()` |

三点值得留意。第一，`price` 在表里声明成 `Double`，估算宽度是 8——同一张表里三列的单行宽度差了三个数量级，这正是「统一表示」必须建立在类型分派之上的原因。第二，稠密列的 3072 字节是常量，稀疏列的宽度到 `FillFieldData` 那一刻才算出来——所以它不能进 `GetDataTypeSize` 的定长表。第三，`vec_dim_` 在多行之间取最大值，意味着稀疏列声明的「维度」是所有行里最宽的那行，而不是每行的真实维度。

### 有效性位图怎么跟着走

`AppendFieldData` 在拷贝前先调 `GetFieldDataValidData` 取源列的有效性位图。新列创建时若源列带有效性信息，目标列也会带上对应的位图；`valid` 值在追加时被写进目标。到了 segcore，可空向量列的 `resize_field_data(num_rows, valid_count)` 会同时扩两块内存——行位图按 `(num_rows + 7) / 8` 字节扩，数据缓冲按 `valid_count * dim` 扩。也就是说，可空列的行数和数据元素数是两个不同的计数，`RawValue` 必须先经过 `LogicalToPhysicalMapping` 才能定位。

### 为什么新列要继承 `IsDynamic`

新建列时继承的四个头字段里，前三个（类型、名字、ID）是列的基本身份，缺了就没法被 schema 解释。`IsDynamic` 则是一个语义标记：它让这一列在后续归并、查询回填时仍被识别为"未声明列"，而不是被当成固定列。这个标记在两次 `AppendFieldData` 之间必须保持——一次结果归并经过多个段、多次调用，若某次新建列时漏掉它，动态字段就会在结果里"降级"成普通列，前端按固定列展示时就可能出错。

### 类型宽度决定了谁负责估算

回头看这张表，三列在 `EstimateSizePerRecord` 里走的是三条完全不同的路：`Double` 直接 `+8`，`FloatVector` 查 `dim` 参数算乘法，`SparseFloatVector` 读一个可热更的原子近似值。它们最终都汇进同一个 `res` 整数，但来源一个是语言层常量、一个是 schema 参数、一个是运行时可调的启发值。写缓冲拿这个和当阈值，意味着稀疏列越多，这个估算的误差就越大——这是"用近似换速度"在真实系统里的样子。

## 关键取舍

### 取舍一：定长用乘法，变长用近似

`GetDataTypeSize` 对定长类型直接乘，对变长类型直接抛错。好处是快且无歧义——定长列的宽度是一个编译期可知的数。代价是稀疏列与变长标量被排除在公共接口之外，Go 侧只能另写 `getVarFieldLength` 和 `GetSparseFloatVectorEstimateLength` 两套近似。这是「把变长从快路径里赶出去」的取舍。

### 取舍二：一份枚举两处维护

`DataType` 在 proto 和 C++ `Types.h` 各一份，靠注释里的 See also 约定对齐。好处是 C++ 侧不依赖 protobuf 生成代码，可以独立编译；代价是每次加类型都要改两处，而且没有任何自动检查——这是全仓最需要靠测试守住的一处约定。

### 取舍三：稀疏向量继承稠密列抽象但重写宽度

`FieldDataSparseVectorImpl` 继承 `FieldDataVectorImpl`，复用了有效性映射、可空处理、锁与容量管理，却重写了 `DataSize` 和 `FillFieldData`。好处是上层拿到的仍是 `FieldDataPtr`，无需为稀疏单独开一套接口；代价是继承来的 `dim` 字段语义被偷换成了 1，真实维度另放在 `vec_dim_`——读代码时容易误把构造参数 `dim=1` 当成稀疏向量的真实维度。

### 取舍四：判定按细粒度拆开

五个向量谓词各认一类，而不是一个 `IsVector` 打天下。好处是每类的特殊宽度、特殊索引都有明确落点；代价是"是不是向量"这个问题要组合四个函数才能回答，Go 侧 `IsVectorType` 就是这种组合。

## 边界与常见误解

**误解一：以为 `GetDataTypeSize` 能算所有类型的宽度。** 它对 `VECTOR_SPARSE_U32_F32` 和 `VARCHAR` 这类变长类型直接抛 `DataTypeInvalid`，调用方必须自己处理。

**误解二：以为稀疏向量的 `dim` 是某个固定值。** `FieldDataSparseVectorImpl` 构造时传的 `dim=1` 只是占位，真实维度是 `vec_dim_`，取所有行里非零项最大下标对应的维度，逐行更新。

**误解三：以为稀疏列和稠密列一样按 `元素宽 × dim × 行数` 占空间。** 稠密列确实是 `FieldDataVectorImpl::DataSize()` 里的乘法；稀疏列的 `DataSize()` 是逐行 `data_byte_size()` 累加，没有统一的乘法公式。

**误解四：以为 `FieldData` 只有一种 `Field` 形态。** 它有 `FieldData_Scalars` 和 `FieldData_Vectors` 两种 oneof，`AppendFieldData` 据此做第一层分派，`ScalarField.Data` / `VectorField.Data` 再做第二层。

**误解五：以为可空列的行偏移就是物理下标。** `FieldDataVectorImpl` 用 `LogicalToPhysicalMapping` 做转换，有效比例低于 10% 用 `l2p_map`，否则用 `l2p_vec`，空行返回 -1，`RawValue` 返回空指针。

**误解六：以为 `EstimateSizePerRecord` 给出精确字节数。** 稀疏向量用的是 `GetSparseFloatVectorEstimateLength()` 返回的可热更近似值，回退值参考 SPLADE 约 150 个非零项的场景，只用于容量估算。

**误解七：以为向量判定靠数值区间。** 源码列了 `IsBinaryVectorDataType`、`IsDenseFloatVectorDataType`、`IsSparseFloatVectorDataType`、`IsIntVectorDataType`、`IsVectorArrayDataType` 五个独立谓词，没有"数值 >= 100"这种判法。

**误解八：以为 `AppendFieldData` 只拷数据不拷身份。** 新建列时会一并继承 `Type`、`FieldName`、`FieldId`、`IsDynamic`，其中 `IsDynamic` 保证动态列在归并后不被误认成固定列。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/core/src/common/Types.h` | `DataType` | 三段区间的权威枚举，Go/C++ 两份镜像 |
| `internal/core/src/common/Types.h` | `GetDataTypeSize` | 定长类型宽度表，变长类型抛错 |
| `internal/core/src/common/Types.h` | `IsBinaryVectorDataType` / `IsDenseFloatVectorDataType` / `IsSparseFloatVectorDataType` / `IsIntVectorDataType` / `IsVectorArrayDataType` | 五类向量的细粒度判定 |
| `internal/core/src/common/FieldData.h` | `FieldData` / `FieldDataVectorImpl` | 稠密定宽列的模板特化与逻辑/物理偏移映射 |
| `internal/core/src/common/FieldData.h` | `FieldDataSparseVectorImpl` | 稀疏变长列，`vec_dim_` 与逐行 `data_byte_size()` |
| `internal/core/src/common/FieldData.h` | `FieldDataPtr` | 所有列句柄的统一基类指针 |
| `pkg/util/typeutil/schema.go` | `EstimateSizePerRecord` | 按类型估算单行大小，变长走策略 |
| `pkg/util/typeutil/schema.go` | `AppendFieldData` / `GetVectorFieldSchemas` / `GetDynamicField` | 写入分派与按类型筛列 |
| `pkg/util/typeutil/field_length_limit.go` | `GetSparseFloatVectorEstimateLength` | 稀疏向量的可热更估算宽度 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：本文所有符号的出处，`Types.h` 与 `FieldData.h` 覆盖 C++ 侧类型定义与列布局。
- [Milvus 数据类型文档](https://milvus.io/docs/supported_data_types.md)：`DataType` 各值的用户侧语义与限制。
- [milvus-proto 仓](https://github.com/milvus-io/milvus-proto)：`schemapb.FieldData` 与 `DataType` 的 protobuf 定义源头。
- [Milvus 架构总览](https://milvus.io/docs/architecture_overview.md)：Go 代理与 C++ segcore 之间的数据与类型边界。

## 与主核 / AI 的关系

主核 `engine/db/` 的多模态列把标量、向量、JSON 都存成同一套槽位与页结构，列身份靠 `table_id` 加列序号，宽度靠固定的 `ColDesc` 描述；Milvus 的做法是让 protobuf 的 `FieldData` oneof 承载所有类型，再把宽度解释权下放到 C++ 侧 `FieldData<T>` 模板特化。两者都在解决"一张表里不同类型如何共存"，但主核把类型信息集中在 catalog，Milvus 把类型信息分散在枚举、oneof 和模板特化三处。

四条工程启示：

1. **定长与变长必须走两条路。** `GetDataTypeSize` 对变长类型直接抛错而不是返回一个 guesses，逼着调用方显式处理稀疏与字符串。给 agent 设计类型系统时，"这个函数不适用于某些类型"最好让它失败，而不是悄悄返回一个看似合理的值。
2. **跨语言枚举要有可验证的镜像。** `DataType` 在 proto 和 C++ 各一份，只靠注释约定对齐。这种"两份字面量必须相同"的约定，应该配一个自动生成或一致性测试，否则迟早漂移。
3. **继承可以复用机制，但不要复用语义。** `FieldDataSparseVectorImpl` 复用了可空映射与锁，却重写了宽度计算；构造参数 `dim=1` 是占位不是真实维度。给 agent 写扩展类时，被改写的字段要显式标注，否则后来者会误读。
4. **估算值要标注它是估算。** `GetSparseFloatVectorEstimateLength()` 用可热更原子值、回退到 SPLADE 参考值，源码把"这是容量规划用的近似"写在注释里。把近似值的来源和用途写清楚，能省掉大量"为什么和实际占用不符"的追问。
