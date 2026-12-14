---
project: vespa
feature: tensor-cross-end-bridge
title: TensorFieldValue：张量字段值的跨端桥接
page_type: feature
schema_version: 2
refs:
  - path: document/src/main/java/com/yahoo/document/datatypes/TensorFieldValue.java
    symbols: [TensorFieldValue, assignTypeFrom, lazyDeserialize, getSerializedTensor, assignSerializedTensor, canCastFloatToBFloat16]
  - path: document/src/main/java/com/yahoo/document/TensorDataType.java
    symbols: [TensorDataType, isValueCompatible, getTensorType, createFieldValue, tensorDataTypeCode]
  - path: document/src/main/java/com/yahoo/document/serialization/VespaDocumentSerializer6.java
    symbols: [VespaDocumentSerializer6, write]
  - path: document/src/main/java/com/yahoo/document/serialization/VespaDocumentDeserializer6.java
    symbols: [VespaDocumentDeserializer6, read]
  - path: vespajlib/src/main/java/com/yahoo/tensor/serialization/TypedBinaryFormat.java
    symbols: [TypedBinaryFormat, encode, decode]
  - path: searchlib/src/vespa/searchlib/tensor/tensor_attribute.h
    symbols: [TensorAttribute, checkTensorType, internal_set_tensor, _refVector, _tensorStore]
  - path: searchlib/src/vespa/searchlib/tensor/dense_tensor_attribute.h
    symbols: [DenseTensorAttribute, DenseTensorStore, extract_cells_ref]
---

# TensorFieldValue：张量字段值的跨端桥接

## 先讲个场景

你在喂数据代码里写一个 768 维稠密向量：`doc.setFieldValue("embedding", tensor)`，其中 `tensor` 的类型是 `tensor<float>(x[768])`。schema 里这个字段也声明成 `tensor<float>(x[768])`，配了 `attribute` 与距离度量。看起来只是「把一个向量塞进字段」，但源码里这件事横跨两端：Java 侧把向量包成 `TensorFieldValue`、序列化成一串带类型头的字节；C++ 侧读回字节、按声明的 `TensorType` 还原成张量，存进 `TensorAttribute` 的属性列，供近邻索引使用。

三件事让这条链不像看上去那么简单。第一，张量字段值里不只有格子，还有完整的类型字符串——`tensor<float>(x[768])` 里的维度名、维度长度、元素类型全在值里，两端靠这份类型对齐，不是靠「双方都约定是 768 维」这种口头约定。第二，序列化时先写类型编码、再写格子数据，反序列化时先读类型头才知道按什么格式解格子；改了维度声明而不重建属性列，落到这里的字节就对不上。第三，维度不匹配时是**整个字段值被拒**，不是截断写入——不会因为少写几个格子就留下半截向量。

这一页讲 `TensorFieldValue` 怎么把「向量」这件 Java 侧的事，可靠地搬到 C++ 侧的张量属性列。

## 一句话职责

`TensorFieldValue` 用一个 `Optional<Tensor>`、一个 `Optional<byte[]>` 序列化缓存和一个 `Optional<TensorDataType>` 类型槽承载张量字段值；赋值时 `assignTypeFrom` 按 `TensorType.isAssignableTo` 校验类型、不合就抛「Type mismatch」，序列化时 `getSerializedTensor` 调 `TypedBinaryFormat.encode` 写出带类型头的字节，C++ 侧 `TensorAttribute` 按声明的 `ValueType::from_spec` 还原成属性列里的张量行。

## 机制是什么

### 一个值对象装三种形态：张量、字节、类型

`TensorFieldValue` 有三个 `Optional` 字段：`tensor`（内存中的 `Tensor` 对象）、`serializedTensor`（`byte[]` 二进制缓存）、`dataType`（`TensorDataType`，里面包着 `TensorType`）。三个构造函数分别对应三种入口：无参构造三者全空（类型稍后由 `assignTensor` 决定）；`TensorFieldValue(TensorType type)` 只定类型、值与字节为空；`TensorFieldValue(Tensor tensor)` 从张量自身取类型并装入张量。

这套三态设计的用处是「懒反序列化」：`lazyDeserialize()` 只在 `tensor` 为空而 `serializedTensor` 非空时，用 `TypedBinaryFormat.decode` 把字节解成张量、再 `assignTypeFrom` 补上类型。所以从协议层读进来的张量值可以一直保持字节形态，直到有人真的要取值时才解码——这正是图规划里「值里带着完整类型而不只是长度」的物理基础：字节头里就有类型信息，不需要外部再传一份。

### 类型绑定发生在赋值那一刻

`assignTypeFrom(Optional<Tensor>)` 是关键的校验点。它取新张量的 `TensorType newType`，如果 `dataType` 还空就先建一个 `TensorDataType(newType)`；然后取当前声明类型 `curType`，判 `!newType.isAssignableTo(curType) && !canCastFloatToBFloat16(newType, curType)`，两者都不成立就抛「Type mismatch: Cannot assign tensor of type ... to field of type ...」。类型一旦绑定就固定——之后的赋值都对着这份 `curType` 校验，不会悄悄改成新类型。

`canCastFloatToBFloat16` 是唯一的例外通道：源是 `FLOAT`、目标是 `BFLOAT16`、维度完全相同，允许逐元素转换。这是量化路径的特许——它让 float 张量能写进 bfloat16 声明的属性列，但维度必须一致，不给你偷偷改形状的机会。

### 字段类型侧也有一道兼容判据

`TensorDataType.isValueCompatible(FieldValue)` 从值里取 `getDataType().getTensorType()`，判 `valueType.isConvertibleTo(tensorType) || canCastFloatToBFloat16(...)`。这道判据被 `Struct.doSetFieldValue` 在落槽前调用，与 `assignTypeFrom` 形成双重保险：前者在「值能不能进这个字段」这一层把关，后者在「这个字节/张量能不能归一成声明类型」这一层把关。`TensorDataType` 的 id 固定是 `tensorDataTypeCode = 21`——所有张量类型共享这个 code，额外的维度与元素类型信息序列化在类型字符串里，这正是「两端靠类型字符串对齐维度」的来源。

### 字节格式自带类型信息

`TypedBinaryFormat` 把张量编码成「格式类型字节 + 元素类型字节 + 维度信息 + 格子」。格式类型常量有 `SPARSE=1`、`DENSE=2`、`MIXED=3`，以及带元素类型的 `SPARSE_WITH_CELLTYPE=5`、`DENSE_WITH_CELLTYPE=6`、`MIXED_WITH_CELLTYPE=7`；元素类型 `DOUBLE=0`（默认不编码）、`FLOAT=1`、`BFLOAT16=2`、`INT8=3`。`decode(Optional<TensorType> type, buffer)` 的 type 参数可以是空——让字节里的类型自己说话——也可以传入一个期望类型做校验。所以序列化出来的不是「768 个 float」，而是「这是 tensor<float>(x[768])，后面跟 768 个 float」——改了维度，字节里的维度信息也跟着改。

### C++ 侧按声明类型建属性列

C++ 侧 `TensorAttribute` 在构造时接收 `Config& cfg`，里面装着 `tensorType()`（由 `ValueType::from_spec` 从类型字符串解析出来的 `ValueType`）。它持有 `_refVector`（`docId → TensorStore::EntryRef`）、`_tensorStore`（序列化张量的数据存储）、`_subspace_type`、`_is_dense`、`_is_quantized`。`checkTensorType` 校验送进来的 `vespalib::eval::Value` 的类型与声明一致，`internal_set_tensor` 把张量写进 store 并更新 ref vector；`DenseTensorAttribute` 再用 `DenseTensorStore` 提供 `extract_cells_ref` / `get_vector`，把格子暴露给近邻索引。这是一条完整的「Java 值 → 字节 → C++ 属性列 → 向量访问」链路。

> 注：C++ 侧 `checkTensorType` 的判据是 `TensorDataType::isAssignableType(fieldTensorType, tensorType)`——与 Java 侧同名但不同类（C++ 的 `TensorDataType` 在 `vespalib/datatype` 下），不合抛 `WrongTensorTypeException`。两端判据同名、语义相近，但分属两个实现，靠类型字符串这同一份契约对齐。

<figure class="wiki-viz" data-viz="vespa-tensor-type-binding" data-kind="graph-relate" data-title="TensorFieldValue 到 TensorType 的绑定关系：值里带完整类型，两端靠类型字符串对齐"></figure>

## 数据结构长什么样

### Java 侧的三 Optional 状态

| 字段 | 类型 | 作用 |
|---|---|---|
| `tensor` | `Optional<Tensor>` | 内存中的张量，取值时优先用它 |
| `serializedTensor` | `Optional<byte[]>` | 二进制缓存，`getSerializedTensor` 惰性生成 |
| `dataType` | `Optional<TensorDataType>` | 声明类型，里面是 `TensorType` |

`getTensor()` 先 `lazyDeserialize()`；`getTensorType()` 在 `dataType` 空时也先 `lazyDeserialize()`，再从 `TensorDataType.getTensorType()` 取。`getDataType()` 直接 `dataType.get()`——所以从协议层读进来、还没解码的张量值已经带着类型（由字节头解出并回填），可以直接参与字段类型校验。

### 兼容判据的两种放宽

`TensorDataType.isValueCompatible` 与 `TensorFieldValue.assignTypeFrom` 用两套近义判据：前者是 `isConvertibleTo`（字段能接受什么），后者是 `isAssignableTo`（值能赋给什么）。两者都额外放行 `canCastFloatToBFloat16`。区别在语义：`isConvertibleTo` 允许更宽的集合（比如稀疏到稠密的合法转换），`isAssignableTo` 更严——值真正写进槽位时必须能无损或经批准地归到声明类型。

把两处判据对照着看会更清楚。`TensorDataType.isValueCompatible(value)` 先取 `tensorValue.getDataType().getTensorType()`，再判 `valueType.isConvertibleTo(tensorType) || canCastFloatToBFloat16(valueType, tensorType)`；它回答的是「这个值能不能进这个字段」，被 `Struct.doSetFieldValue` 在落槽前调用。`assignTypeFrom` 拿的是 `newTensor.get().type()` 与 `dataType.get().getTensorType()`，判 `!newType.isAssignableTo(curType) && !canCastFloatToBFloat16(newType, curType)`；它回答的是「这个张量能不能归一成已绑定的类型」。字段层的兼容判据更宽、值层的绑定判据更严——两道门结果可能不同：一个稀疏张量可能 `isConvertibleTo` 为真却 `isAssignableTo` 为假，此时字段层放过、值层拒绝。C++ 侧 `checkTensorType` 用的又是第三套 `isAssignableType`（在 C++ 的 `TensorDataType` 上），与 Java 同名但不同实现。

### 三 Optional 的不变式与惰性收益

三个 Optional 并非随意组合：`getTensor()` 在 `tensor` 空且 `serializedTensor` 非空时解码，`getTensorType()` 在 `dataType` 空时也先解码补类型。所以从协议层读进来的值可以全程保持字节形态——`Document` 装配、字段校验、`getSerializedSize` 都不需要解码，只有真正取值或查询时才付解码成本。`getSerializedTensor()` 反过来：字节空而张量非空时，`TypedBinaryFormat.encode` 现场编码并缓存。字节与张量互为缓存，谁先有就由谁服务对方。

### 字节格式的七种类型码

`TypedBinaryFormat` 的格式类型常量把「稀疏/稠密/混合」与「是否带元素类型」两维编码进第一个字节：不带 celltype 的三种（1/2/3）用于默认 `DOUBLE`，带 celltype 的三种（5/6/7）用于显式元素类型。`encode` 按 `tensor.type().hasMappedDimensions()` / `hasIndexedDimensions()` 选编码器：`MixedTensor` 即使逻辑上是纯 indexed，也走 mixed 格式（源码注释说是当前实现的限制）。`decode` 从字节读格式码，选对应解码器，再按其中的类型信息还原 `TensorType`。

### C++ 侧的属性列骨架

`TensorAttribute` 的 `_refVector` 是 `TypeStableVectorBase<AtomicEntryRef>`，按 docid 直接寻址；每个 ref 指向 `_tensorStore` 里的一段序列化张量。`_subspace_type` 描述一个张量的子空间结构（稠密维度乘积、是否有映射维度）。`DenseTensorAttribute` 在构造时把 `DenseTensorStore` 交给父类，提供 `extract_cells_ref(docId)` 返回 `TypedCells`、`get_vector(docid, subspace)` 给近邻索引读向量、`prefetch_vector` 做预取。`default_nearest_neighbor_index_factory` 按配置建 HNSW 等索引，索引读的正是这列格子。

<figure class="wiki-viz" data-viz="vespa-tensor-cross-end-sequence" data-kind="sequence-diagram" data-title="向量从喂入端到张量属性列的跨端时序：先序列化类型，再序列化格子，落盘按同一类型建列"></figure>

## 怎么实现的

### 第一步：喂入端包成 TensorFieldValue

`doc.setFieldValue("embedding", tensor)` 走 `StructuredFieldValue.setFieldValue(Field, FieldValue)` 的便捷重载或显式值类。若传的是 `Tensor` 对象，`TensorFieldValue(Tensor)` 构造时就把 `dataType` 设成 `new TensorDataType(tensor.type())`、`tensor` 设为该张量、`serializedTensor` 空。若传的已是 `TensorFieldValue`，`assign(Object)` 会在目标类型已定且源类型可 cast 时先 `cellCast(targetType.valueType())`，再复制 `tensor` 与 `serializedTensor`。

### 第二步：类型判据在两处把关

`TensorDataType.isValueCompatible` 被 `Struct.doSetFieldValue` 调用，判 `valueType.isConvertibleTo(tensorType)` 或 bfloat16 cast；不通过抛「Incompatible data types in field 'embedding'」。写进值对象时 `assignTensor` → `assignTypeFrom` 再判 `isAssignableTo` 或 bfloat16 cast，不通过抛「Type mismatch」。两处文案不同、位置不同——前者在字段层、后者在值层，排障时看文案就知道是哪一层拦的。

### 第三步：序列化先写长度，字节里带类型

`VespaDocumentSerializer6.write(FieldBase, TensorFieldValue)` 取 `value.getSerializedTensor()`：有值就 `putInt1_4Bytes(length)` 再 `put(bytes)`，没值写 0。`getSerializedTensor()` 在 `serializedTensor` 空而 `tensor` 非空时调 `TypedBinaryFormat.encode(tensor)` 生成字节并缓存。所以字节流的形态是「4 字节长度 + N 字节带类型头的张量编码」——长度字段只是帧，真正的类型信息在字节内部。

### 第四步：反序列化按字节里的类型还原

`VespaDocumentDeserializer6.read(FieldBase, TensorFieldValue)` 读 `getInt1_4Bytes()` 得长度，大于 0 就 `getBytes` 取出字节、调 `value.assignSerializedTensor(encodedTensor)`：设置 `serializedTensor` 并把 `tensor` 清空（强制走懒解码）。`getTensorType()` 发现 `dataType` 空就 `lazyDeserialize()`，`TypedBinaryFormat.decode(Optional.empty(), buffer)` 让字节里的类型头决定还原成什么 `TensorType`，再 `assignTypeFrom` 补上 `dataType`。注意这里传给 decode 的是 `Optional.empty()`——类型校验推迟到 `assignTypeFrom` 对声明类型做，而不是在解码时立刻校验。

### 第五步：C++ 侧按声明 spec 建列

内容节点加载文档时，`TensorAttribute` 已由 schema 配置构造好，`Config::setTensorType(ValueType::from_spec("tensor<float>(x[768])"))` 把类型字符串解析成 `ValueType`。`checkTensorType` 校验送进来的 `Value` 类型与之一致；`internal_set_tensor` 把张量写进 `_tensorStore`、更新 `_refVector` 里该 docid 的 ref。稠密张量走 `DenseTensorAttribute`，格子存在 `DenseTensorStore`，`extract_cells_ref(docid)` 返回 `TypedCells` 供 `get_vector` / 近邻索引读取。这条链里 C++ 侧的类型来自 schema 声明，不来自字节——字节里的类型头只用于 Java 侧自描述，C++ 侧的类型一致性靠 `checkTensorType` 把守。

### 第六步：改维度为什么必须重建属性

`TensorAttribute` 的 `_subspace_type` 与 `DenseTensorStore` 的布局由构造时的 `tensorType` 决定：稠密维度的乘积决定每个文档占多少格子、ref 怎么定位。`Config::setTensorType` 一旦从 `tensor<float>(x[768])` 改成 `tensor<float>(x[512])`，store 的每行宽度就变了——旧 ref 指向的字节仍按 768 解析，读出来就错位。所以维度变更不是「覆盖写」能解决的，必须重建属性列。这正是「先序列化类型再序列化格子、落盘时按同一类型建列」这条设计的直接后果：类型既是写入契约，也是存储布局的依据。

### 第七步：维度不匹配时整个值被拒

`assignTypeFrom` 的判据 `newType.isAssignableTo(curType)` 是整体判定——`tensor<float>(x[512])` 对 `tensor<float>(x[768])` 返回 false，整行赋值路径当场抛「Type mismatch」，不会先写 512 个格子再补 256 个默认零。`TensorDataType.isValueCompatible` 同样整体判定。所以维度错配不会留下半截向量：要么整个值写进槽位，要么字段槽保持原值（或空）。这与标量字段的「逐元素归一化」形成对比——张量把类型当原子契约，不做部分写入。

<figure class="wiki-viz" data-viz="vespa-tensor-dimension-reject" data-kind="state-diff" data-title="维度与声明类型不一致时写入被拒的前后状态对比：整个字段值被拒而非截断写入"></figure>

## 一次操作里数据怎么变

一次喂入 `embedding = tensor<float>(x[3]):[1,2,3]` 到声明为 `tensor<float>(x[3])` 的属性字段，状态演变：

| 步 | 位置 | 状态 |
|---|---|---|
| 0 | 喂入端 | `Tensor` 对象，类型 `tensor<float>(x[3])` |
| 1 | 值对象 | `TensorFieldValue`：dataType=`TensorDataType(x[3])`，tensor=Tensor，serialized=null |
| 2 | 校验 | `isValueCompatible` 真（isConvertibleTo），`assignTypeFrom` 通过（isAssignableTo） |
| 3 | 序列化 | `getSerializedTensor()` → `TypedBinaryFormat.encode`：格式码 6（DENSE+celltype）+ FLOAT + 维度 x[3] + 3 个格子 |
| 4 | 字节流 | `putInt1_4Bytes(N)` + N 字节；文档经协议发往内容节点 |
| 5 | 反序列化 | `read` 取长度 N → `assignSerializedTensor(bytes)`，tensor 清空 |
| 6 | 惰性解码 | `getTensor()` → `lazyDeserialize()` → `decode(empty, bytes)` → 类型 x[3] 回填 dataType |
| 7 | C++ 属性列 | `checkTensorType` 通过 → `internal_set_tensor` → `_tensorStore` 写格子，`_refVector[docid]` 更新 |

第 3 步与第 6 步是同一份字节的两端：Java 侧 `encode` 写进去的类型信息，正是 `decode` 读出来的类型信息。第 7 步的 C++ 侧不从字节读类型，而从 schema 配置的 `ValueType::from_spec` 读——两边的对齐点是「同一个类型字符串 `tensor<float>(x[3])`」，而不是「双方都记得是 3 维」。

把维度从 `x[3]` 改成 `x[4]` 再喂一次：第 2 步 `isConvertibleTo` 与 `isAssignableTo` 都返回 false，当场抛「Type mismatch」，流程停在第 2 步，第 3–7 步完全不发生。字段槽保持上一次的值，不会出现「前 3 格是旧值、第 4 格是默认零」的半截状态。

跨端链路上有三处类型来源值得对照，理清它们就知道「靠类型字符串对齐」具体指什么。Java 喂入端来自 `Tensor.type()`（由 `tensor<float>(x[3])` 这个声明构造出来）；协议字节来自 `TypedBinaryFormat.encode` 写进头的格式码与维度信息；C++ 属性列来自 schema 配置的 `ValueType::from_spec("tensor<float>(x[3])")`。三者是同一个类型字符串的三种表示——Java 类型对象、字节头、C++ `ValueType`。只要 schema 改了维度而喂入端没改，第一处与第三处就在 `checkTensorType` 处分叉；只要喂入端改了维度而属性列没重建，第一处与第二处就在 `assignTypeFrom` 处分叉。两个分叉都当场拒绝，这正是把类型当原子契约的价值。

还有一处容易忽略的顺序：C++ 侧 `internal_set_tensor` 先 `consider_remove_from_index(docid)`，把旧向量从近邻索引中摘除，再 `_tensorStore.store_tensor(tensor)` 写新张量、最后 `setTensorRef` 更新 ref vector 并把旧 ref 交给 `_tensorStore.holdTensor` 延迟回收。也就是说一次覆盖写不是「原地改格子」，而是「旧 ref 进 hold 队列、新 ref 上位」——generation 回收保证正在读旧向量的查询不受影响。属性列里的张量是不可变条目，更新靠换 ref，这与 Java 侧 `serializedTensor`/`tensor` 缓存二选一的设计是同一种思路：不让读者看到写了一半的值。

## 关键取舍

**值自带类型字符串，而不是靠双方约定维度。** 收益是两端通过同一份 `TensorType` 自描述，不必在协议外再传类型元数据；代价是每篇张量文档都要付一份类型头的字节开销，且 `decode` 要先解析类型头才能解格子。

**懒反序列化：字节缓存与张量二选一。** `serializedTensor` 与 `tensor` 两个 Optional 总有一个为空，取值时才解码。收益是协议层转发文档不必解码张量；代价是 `getTensor()` / `getTensorType()` 里藏着一次可能触发解码的分支，调用方不易察觉成本。

**维度错配整体拒绝，不做部分写入。** 收益是不会留下半截向量，类型契约是原子的；代价是改维度必须重建属性列——`_subspace_type` 与 store 布局由构造期类型决定，在线改维度不可行。

**bfloat16 cast 是唯一的放宽通道。** `canCastFloatToBFloat16` 允许 float→bfloat16 且维度相同，服务量化场景。收益是量化属性列能接收全精度喂入；代价是这条特例要在 Java 两处判据与 C++ 量化器里各自保持一致，改一处漏一处就会出现两端判据漂移。

## 边界与常见误解

**误解一：以为张量字段值里只存向量格子。** 不是。`TensorFieldValue` 带完整 `TensorType`（维度名、长度、元素类型），序列化字节里有类型头；两端靠类型字符串对齐，不是靠约定长度。

**误解二：以为维度不匹配会截断写入、缺的补零。** 不会。`assignTypeFrom` 与 `isValueCompatible` 都是整体判定，不合就抛「Type mismatch」，整个字段值被拒，字段槽保持原值。

**误解三：以为 `serializedTensor` 与 `tensor` 会同时有值。** 不会。构造函数、`assignTensor`（清字节）、`assignSerializedTensor`（清张量）、`lazyDeserialize`（字节解出后填张量但不清字节）这条链保证二者不会冲突——严格说 `lazyDeserialize` 后两者可同时非空，但 `tensor` 非空时不会再解码。

**误解四：以为 `getTensorType()` 一定从 `dataType.get()` 直接取。** 不是。`dataType` 空时它先 `lazyDeserialize()` 从字节头解出类型再补上 `dataType`。所以「类型」在这套设计里既可能来自 Java 侧构造参数，也可能来自反序列化后的字节头。

**误解五：以为 float→bfloat16 是任意转换都行。** 不行。`canCastFloatToBFloat16` 要求源 `FLOAT`、目标 `BFLOAT16` 且 `dimensions().equals()`——维度不同一律拒绝。

**误解六：以为 C++ 侧从字节里读类型建列。** 不是。`TensorAttribute` 的 `ValueType` 来自 schema 配置的 `ValueType::from_spec`，`checkTensorType` 校验送进来的值是否符合声明；字节里的类型头只服务 Java 侧的自描述与懒解码。

**误解七：以为所有张量类型 code 不同。** 不是。`TensorDataType` 的 `dataTypeId` 固定是 `tensorDataTypeCode = 21`，所有张量类型共享它；区分靠的是 `tensorType.toString()` 这个名字与序列化时单独写的类型信息。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `document/src/main/java/com/yahoo/document/datatypes/TensorFieldValue.java` | `TensorFieldValue` | 张量值的三 Optional 形态 |
| `document/src/main/java/com/yahoo/document/datatypes/TensorFieldValue.java` | `assignTypeFrom` | 按 `isAssignableTo` 校验并绑定类型 |
| `document/src/main/java/com/yahoo/document/datatypes/TensorFieldValue.java` | `lazyDeserialize` | 字节 → 张量的懒解码 |
| `document/src/main/java/com/yahoo/document/datatypes/TensorFieldValue.java` | `getSerializedTensor` | 惰性生成带类型头的字节 |
| `document/src/main/java/com/yahoo/document/TensorDataType.java` | `TensorDataType` | 字段侧张量类型与兼容判据 |
| `document/src/main/java/com/yahoo/document/serialization/VespaDocumentSerializer6.java` | `write` | 写长度 + 带类型头字节 |
| `document/src/main/java/com/yahoo/document/serialization/VespaDocumentDeserializer6.java` | `read` | 读长度 + assignSerializedTensor |
| `vespajlib/src/main/java/com/yahoo/tensor/serialization/TypedBinaryFormat.java` | `TypedBinaryFormat` | 稀疏/稠密/混合的带类型编码 |
| `searchlib/src/vespa/searchlib/tensor/tensor_attribute.h` | `TensorAttribute` | C++ 侧属性列、类型校验与写入 |
| `searchlib/src/vespa/searchlib/tensor/dense_tensor_attribute.h` | `DenseTensorAttribute` | 稠密格子存储与向量访问 |

## 参考

- [Vespa 官方文档：tensor 字段类型](https://docs.vespa.ai/en/reference/schema-reference.html#tensor)：张量类型声明、稠密与稀疏维度。
- [Vespa 源码仓库：document 模块](https://github.com/vespa-engine/vespa/tree/master/document)：`TensorFieldValue` / `TensorDataType` 与序列化器。
- [Vespa 官方文档：近邻搜索](https://docs.vespa.ai/en/nearest-neighbor-search.html)：张量属性列与 HNSW 索引如何配合。

## 与主核 / AI 的关系

主核把向量当定长数组直接存进列，Vespa 把向量包成带完整类型的 `TensorFieldValue`、经带类型头的字节跨端桥接。三条工程启示：

1. **跨端传递要让值自带类型，而不是靠双方约定。** 类型字符串在字节头里，两端各自解析、各自校验，比「都记得是 768 维」可靠得多。给 agent 设计跨进程数据格式时，类型元数据应当随值走。
2. **类型错配要整体拒绝，别部分写入。** 张量把维度当原子契约，不合就整个字段值被拒，不会留半截向量。这让 agent 排查维度错误时能立刻定位，而不是面对一个悄悄补零的脏值。
3. **存储布局由构造期类型决定，改类型就得重建。** `_subspace_type` 与 store 宽度在属性创建时固定，在线改维度不可行。凡是把类型编译进物理布局的系统，都要把「改类型 = 重建」做成显式流程，而不是指望覆盖写。
