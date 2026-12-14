---
project: milvus
feature: sparse-vector-field
title: 稀疏向量字段：高维稀疏列的建模与检索
page_type: feature
schema_version: 2
refs:
  - path: pkg/util/typeutil/schema.go
    symbols: [IsSparseFloatVectorType, EstimateSizePerRecord, GetSparseFloatVectorEstimateLength, IsFieldSparseFloatVector]
  - path: pkg/util/typeutil/field_length_limit.go
    symbols: [defaultSparseFloatEstimateLength, SetSparseFloatVectorEstimateLength, GetSparseFloatVectorEstimateLength]
  - path: internal/core/src/common/FieldData.h
    symbols: [FieldDataSparseVectorImpl, DataSize, vec_dim_]
  - path: internal/core/src/common/Utils.h
    symbols: [ValidateSparseRow, CopyAndWrapSparseRow, SparseRowsToProto]
  - path: internal/proxy/ddl/util_ddl.go
    symbols: [ValidateField, validateDimension]
  - path: internal/proxy/ddl/task_index.go
    symbols: [CreateIndexTask]
---

# 稀疏向量字段：高维稀疏列的建模与检索

## 先讲个场景

你在做文本检索：把一段文本过一遍 SPLADE 之类的词表扩展模型，得到的是一份"词表下标 → 权重"的映射。词表有三十多万项，但每段文本真正被激活的词只有一两百个。如果用稠密向量存，每行要开三十万个浮点槽位，绝大部分是零；写入要传几兆字节，内存和磁盘都被零值吃掉。

Milvus 的稀疏向量字段（`DataType_SparseFloatVector`）就是为这种数据准备的：一列可以声明十万甚至更高维度，但每行只存非零项的下标和值。查询同样只带非零项；引擎要么走稀疏倒排索引，要么在段上做稀疏暴力扫描。

这里有三个值得追问的点，它们分别落在三个不同的层面。第一，**建模层**：稀疏行在内存与 binlog 里到底怎么排布，凭什么只花与非零数成正比的字节？答案是每行一个字节串，内部是严格升序的「uint32 下标 + float 值」二元组序列，由 `SparseRow` 包装。第二，**维度层**：维度这么高，为什么建集时不像稠密向量那样锁定 `dim` 参数？因为稀疏列的真实维度来自数据里出现过的最大下标，字段容器用 `vec_dim_` 维护这个上界，而不是让用户在建集时声明一个固定宽度。第三，**检索层**：稀疏检索的距离度量与稠密有什么不同？稀疏索引只接受 IP 与 BM25，暴力扫描则按两个有序游标的相等/不等比较推进。

这三点合起来决定了一条与稠密向量完全不同的数据路径：建集不锁维度、写入按非零项计费、查询按稀疏度量分派。这一页沿"建模 → 存储布局 → 写入校验 → 估算与检索"把这条链走完，并在每一步对照稠密列，说明为什么同一套列式骨架需要这些分叉。

## 一句话职责

稀疏向量字段用 `SparseFloatVector` 类型声明，每行是一个 `SparseRow`：只存非零项的（uint32 下标，float 值）二元组，按下标严格升序排列，真实维度取所有行里出现过的最大维度上界（`vec_dim_`，初值 0，逐行用 `std::max` 抬升）。存储宽度由非零数决定而非声明维度；`FieldDataSparseVectorImpl::DataSize` 逐行累加 `data_byte_size()`，`EstimateSizePerRecord` 对稀疏列用可热更新的近似常数而不是维度乘法。检索侧只允许 IP 与 BM25 度量，查询走稀疏索引或段上暴力稀疏扫描。

把这条职责拆开看，四个词最关键：**二元组、升序、数据推导维度、近似估算**。二元组决定了非零项的表达方式，升序决定了距离计算能否双指针一次扫完，数据推导维度决定了建集时不需要锁 `dim`，近似估算决定了写入缓冲只能用保守常数做预算。这四件事互相支撑：如果没有有序的二元组，稀疏点积就必须先排序；如果维度在建集时锁死，词表扩展模型的新下标就写不进来；如果按维度精确估算，写入缓冲就得为每行扫描字节串。Milvus 把这四个选择做进了字段类型本身，而不是留给调用方约定。

这一职责也划清了它与其他字段类型的边界：它仍是向量字段，参与"集合至少一个向量列"的建集约束，享受统一的列式容器与索引 registry；但它的元素类型、尺寸算法、维度来源和度量集合都与稠密向量分叉。理解这一页，就是理解同一套骨架上"哪些环节必须因稀疏而改变"。

## 机制是什么

### 它解决什么

**第一，把维度与存储解耦。** 稠密 FloatVector 一行的字节数恒等于 `dim × 4`，无论里面有多少零；稀疏列一行只存非零项，每项是一个下标加一个值，`ValidateSparseRow` 里用 `element_size()` 做步长逐项读取。所以"维度十万、非零一百"的行只占约一百个条目的空间，与十万这个数字几乎无关。

**第二，让下标有序成为可验证的契约。** `ValidateSparseRow` 逐项 `memcpy` 出 `index` 与 `value`，检查值有限且非负、下标不等于 uint32 最大值，并且当 `offset > 0` 时要求 `index > previous`，否则报"id should be strict ascending"。有序的二元组序列让稀疏距离可以双指针一次扫完——两个游标各走各的，下标相等才累乘，不等只推进小者，完全不需要把行展开成稠密数组。

**第三，把"维度"从建集参数改成数据推导值。** 稠密向量在建集时用 `validateDimension` 锁定 `dim`；稀疏列的 `FieldDataSparseVectorImpl` 构造时给基类传的 `dim` 只是占位 `1`，真实维度记在成员 `vec_dim_` 里，每来一行用 `std::max(dim, row.dim())` 更新。也就是说，稀疏列的维度是"目前见过的最大非零下标"推导出来的，建集时不锁死。

### 它不解决什么

- **不支持任意距离度量。** 建稀疏索引时只接受 IP 与 BM25，其他度量会被拒绝；文档里常见提示是"only IP&BM25 is the supported metric type for sparse index"。
- **不存零值，也不允许重复下标。** `ValidateSparseRow` 要求严格升序，所以同一行的下标不能重复；值为负或 NaN/Inf 也会被拒。
- **不按声明维度估算内存。** `EstimateSizePerRecord` 对稀疏字段只能返回一个可配置的近似值（回退 1200 字节，参考 SPLADE 约 150 个非零项），不是精确尺寸。
- **不是所有向量操作都支持。** 一些向量读取接口明确写着 "sparse vectors are not supported as embedding-list"，即稀疏不能走某些面向稠密的批量向量读取路径。
- **不替你做词表扩展。** 稀疏行里的下标与值由客户端或函数字段生成，引擎只负责存储、校验与检索。

### 上下游是谁

- **上游**：客户端写入的 `SparseFloatArray.Contents`（每行的字节串）与 `Dim`，或者由 BM25 函数字段从文本字段生成。
- **下游**：`FieldDataSparseVectorImpl` 把字节包装成 `SparseRow` 存进列；索引构建用稀疏专用的 builder registry；查询侧按稀疏度量走倒排索引或暴力扫描。
- **邻居**：动态字段与 TTL 属性在大小估算里与稀疏列并列，都是"宽度不固定"的字段类型；稠密向量则走精确的 `dim × width` 公式。

<figure class="wiki-viz" data-viz="milvus-sparse-layout" data-kind="struct-layout" data-title="稀疏字段行的下标段与值段排布：严格升序的二元字节序列"></figure>

## 数据结构长什么样

### 一行稀疏向量的字节布局

`FieldDataSparseVectorImpl` 的底层元素是 `knowhere::sparse::SparseRow<SparseValueType>`，`SparseValueType` 是 `sparse_u32_f32::ValueType`，也就是 float。每一行的内存是一个连续的二元组数组：

| 段 | 类型 | 宽度 | 含义 |
|---|---|---|---|
| 下标 | uint32 | 4 字节 | 词表/维度下标，必须小于 uint32 最大值 |
| 值 | float | 4 字节 | 该下标上的权重，必须有限且非负 |

`ValidateSparseRow` 用 `size % element_size()` 检查字节数是否是条目的整数倍，再以 `element_size()` 为步长逐条读取；`CopyAndWrapSparseRow` 会先验证、再按条目数构造 `SparseRow` 并 `FastMemcpy` 整段复制。写入字节串格式与内存布局一致，所以从 binlog 读回时可以直接包装，不必逐条解析 JSON。

### 维度记在 vec_dim_ 里

```cpp
void CopyRowsAndUpdateDim(const SparseRow* source,
                          size_t count,
                          SparseRow* dest) {
    auto dim = vec_dim_;
    for (size_t i = 0; i < count; ++i) {
        dest[i] = source[i];
        dim = std::max(dim, dest[i].dim());
    }
    vec_dim_ = dim;
}
```

`vec_dim_` 初值是 0，`FillFieldData` 每收到一批行就把它更新成"当前见过的最大行维度"。`Dim()` 直接返回这个数。这与稠密列完全不同：稠密列的 `dim` 是构造参数，`DataSize(offset)` 恒等于 `sizeof(Type) × dim`；稀疏列的 `DataSize(offset)` 返回该行 `data_[offset].data_byte_size()`，是逐行变化的。

### 估算宽度用的近似常数

`EstimateSizePerRecord` 对 `SparseFloatVector` 的分支有一行注释：稀疏向量大小随非零数变化，用 SPLADE 生成的稀疏向量作参考，返回 150 个非零项的大小。实际返回的是 `GetSparseFloatVectorEstimateLength()`，回退常量 `defaultSparseFloatEstimateLength = 1200` 字节，且可以通过 `SetSparseFloatVectorEstimateLength` 热更新。这个估算值会进入写入缓冲区的批次大小计算与流式节点的分片内存估算，用一个偏保守的常数换取可控的预算，而不是精确的逐行尺寸。

### 建集与建索引的校验边界

`ValidateField` 在字段类型检查里把稀疏列识别为向量类型，但 `validateDimension` 针对的是稠密向量的 `dim` 参数；稀疏列在建集时不需要锁定维度。`IsFieldSparseFloatVector` 可以按 field id 判断某个字段是不是稀疏浮点向量，查询与索引路径用它分派。创建索引时，稀疏索引只允许 IP 与 BM25 两种度量，其他度量在 Proxy 的索引任务校验里被拒。

### 稠密与稀疏在同一张表里的对照

| 维度 | 稠密 FloatVector | 稀疏 SparseFloatVector |
|---|---|---|
| 元素类型 | `float` 数组 | `SparseRow<SparseValueType>` |
| 维度来源 | 构造参数 `dim`，建集锁定 | `vec_dim_`，随数据逐步取最大值 |
| 单行字节数 | `sizeof(Type) × dim`，恒定 | 各行 `data_byte_size()` 累加，随非零数变 |
| 零值 | 占满槽位 | 根本不存 |
| 大小估算 | 精确乘法 | 可热更新的近似常数（回退 1200 字节） |
| 索引度量 | L2 / IP / Cosine 等 | 仅 IP / BM25 |

这张表的关键不在每一格本身，而在它解释了"为什么稀疏不能照搬稠密路径"：稠密的固定宽度让 SIMD、维度校验、索引构建都能用同一个 `dim` 参数推进，而稀疏的每行宽度都不同，任何依赖"一行占多少字节"的公式都必须改成逐行查询。这也解释了 `DataSize` 为什么要重写成遍历累加，以及为什么估算尺寸只能退回到一个保守常数。

### ValidateSparseRow 的校验顺序

校验函数按四步走：先算 `size % element_size()` 拒掉截断的字节串；再在 `validate_values` 打开时逐条 `memcpy` 出下标和值；值用 `isfinite` 与 `value < 0` 挡住 NaN、Inf 和负数；下标用 `index == uint32_max` 与 `index <= previous` 挡住越界值与乱序/重复。注释还说明，调用方可以传 `is_sorted` 指针，让函数以"报告是否有序"代替"拒绝无序"——这给已经来自可信 Go 层校验的插入数据留了一条不重复校验的路径。segcore 只在搜索请求上开完整验证，写入路径的默认参数 `validate = false` 正是基于这个分工。

<figure class="wiki-viz" data-viz="milvus-sparse-scale" data-kind="space-scale" data-title="同样声明十万维：稠密列按维度占满，稀疏列只按非零数占用"></figure>

## 怎么实现的

### 第一步：写入字节串的验证

稀疏行以字节串进入 segcore。`ValidateSparseRow` 先检查长度是 `element_size()` 的整数倍，再逐条取出下标与值：值必须 `isfinite` 且非负，下标不能是 uint32 最大值，且必须严格大于前一个下标。注意注释里的细节：segcore 只对搜索请求做完整验证，插入/更新数据在 Go 层已经校验过——`CopyAndWrapSparseRow` 的 `validate` 参数默认就是 false。

### 第二步：包装成 SparseRow 并更新维度

`CopyAndWrapSparseRow` 按字节数除以 `element_size()` 算出条目数，构造 `SparseRow`，把整段字节 `FastMemcpy` 进去。`FieldDataSparseVectorImpl::FillFieldData` 收到一批行时调 `CopyRowsAndUpdateDim`，逐行复制并用 `std::max` 把 `vec_dim_` 抬到最大行维度。整个过程不展开稠密数组，内存占用与非零条目数成正比。

### 第三步：逐行计算存储尺寸

`DataSize()` 遍历所有行累加 `data_[i].data_byte_size()`；`DataSize(offset)` 返回单行的 `data_byte_size()`。两者都是逐行查询，没有"维度 × 宽度"的闭式公式。这意味着同一列里不同行的存储尺寸可能相差很大，批次预算只能靠 `EstimateSizePerRecord` 的近似常数来估。

### 第四步：转回 proto 时记录最大维度

`SparseRowsToProto` 把一批 `SparseRow` 转回 `SparseFloatArray`：逐行 `add_contents(row->data(), row->data_byte_size())`，同时用 `max_dim = max(max_dim, row->dim())` 累计，最后 `set_dim(max_dim)`。所以写出去的 `Dim` 是这一批里最大的行维度，而不是建集时的固定值——这就是"维度由数据推导"的落实点。

### 第五步：检索分派到稀疏索引或暴力扫描

查询侧用 `IsFieldSparseFloatVector` 判断字段类型；稀疏索引的度量被限制在 IP 与 BM25。走暴力扫描时，查询行同样是一个有序的（下标，值）序列，距离计算按双指针推进：两游标的下标相等才累乘并各自前进，不等则只推进下标较小的那个。因为两边都严格升序，每个非零项只被访问一次，不需要展开成十万维的稠密数组。索引路径则把稀疏行送进稀疏 builder registry（如 `VectorBuildInput<sparse_u32_f32>`），由 knowhere 的稀疏倒排索引完成候选召回。

### 第六步：稀疏与稠密共用列式骨架

从 `FieldDataVectorImpl` 到 `Chunk`，稀疏列与稠密列共用一套列式容器骨架；差异集中在元素类型（`SparseRow` vs `float`）、`DataSize` 的计算方式、以及索引类型的分派上。`GetVectorFieldSchemas` 同时识别两者，所以"集合至少有一个向量字段"的建集约束对稀疏列同样成立。

<figure class="wiki-viz" data-viz="milvus-sparse-trace" data-kind="trace-path" data-title="稀疏点积中两个游标单调推进的轨迹：相等才累乘，不等只推进小者"></figure>

## 一次操作里数据怎么变

一个稀疏字段 `sparse_vec`，客户端写入三行，声明维度十万但每行只有几个非零项。

1. **建集**：`ValidateField` 识别 `SparseFloatVector` 为向量类型，按稀疏路径校验；不锁定固定 `dim`，字段进入 schema。
2. **写入**：三行字节串分别是 `[3:0.5, 17:1.2]`、`[1:0.8]`、`[17:2.0, 42:0.3]`（下标严格升序）。segcore 的 `ValidateSparseRow` 确认长度、值有限非负、下标严格递增。
3. **包装**：`CopyAndWrapSparseRow` 把它们转成三个 `SparseRow`，`CopyRowsAndUpdateDim` 把 `vec_dim_` 更新为 42（`row.dim()` 取该行最大下标加一或最大下标，取决于 knowhere 实现，总之来自数据）。
4. **存储**：`DataSize()` 累加三行的 `data_byte_size()`——大约是 `(2+1+2) × 8 = 40` 字节加少量元数据，而不是 `3 × 100000 × 4 = 1.2 MB`。
5. **转出与索引**：`SparseRowsToProto` 把 `Dim` 写成这批的最大行维度；索引构建走稀疏 registry，度量只能是 IP 或 BM25。
6. **查询**：查询行 `[3:0.9, 42:0.4]` 与三行做点积：第一行下标 3 相等累乘 0.45、17 与 42 不相等各自推进，得到 0.45；第二行没有匹配下标得 0；第三行下标 42 相等累乘 0.12。两个游标始终单调向前，没有任何一步展开到十万维。

这段演变里有两个容易被忽略的观察点。第一，`vec_dim_` 是单调不减的：三行数据把上界抬到 42，之后再写入更低下标的非空行，维度也不会退回；它是"至今见过的最大维度"，而不是"当前批次的最大维度"。只有 `SparseRowsToProto` 在导出批次时才按该批的最大行维度写 `Dim`，两个数字来源相同但作用范围不同——一个用于容器内部布局判断，一个用于对外传递批次元信息。第二，写入时的字节串与查询时的字节串走的是同一套校验逻辑：插入路径在 Go 层已经验证过升序与取值范围，segcore 因此默认不再完整校验；搜索请求则把 `validate` 打开，逐条确认值有限、非负、下标严格递增。这个分工让高吞吐写入不必重复扫描每个字节，又把来自不可信查询的脏数据挡在计算之前。

从成本角度看，最值得注意的是"存储"与"预算"这两步的错位。真实存储是 40 字节上下，完全由非零数决定；但写入缓冲区在决定一批能攒多少行时，用的是 `EstimateSizePerRecord` 给出的 1200 字节近似常数。这个常数故意偏保守——以 SPLADE 约 150 个非零项为参考，覆盖比示例三行更重的真实文本向量。于是短行多估、长行少估，整体预算仍然可控；若某张集合的非零分布远超 150 项，可以通过 `SetSparseFloatVectorEstimateLength` 调整，让预算贴近实际负载。

## 关键取舍

**非零点积 vs 稠密展开。** 稀疏表示省下与维度成正比的存储，代价是需要有序下标与专用距离实现；稠密表示浪费零值，但可以用 SIMD 与矩阵运算。Milvus 用字段类型把两条路分开，让超高维文本向量走稀疏路。

**维度由数据推导 vs 建集锁定。** 稀疏列不锁 `dim`，代价是不同行的维度可能不一致、需要 `vec_dim_` 维护上界；好处是词表扩展模型输出的高维下标无需在建集时预知上限。稠密列锁死维度，换来的是固定布局与 SIMD 友好的连续内存。

**近似估算 vs 精确尺寸。** `EstimateSizePerRecord` 对稀疏列用 1200 字节的可调常数，代价是预算可能偏离真实占用；好处是估算成本恒定，写入缓冲与分片内存管理不需要逐行扫描字节串。

**只支持 IP/BM25 vs 全度量。** 稀疏索引把度量限制在两种，代价是余弦等度量不能直接建索引；换来的是索引结构与距离语义匹配，不会出现"用稠密度量解释稀疏下标"的错配。

## 边界与常见误解

**误解一：以为稀疏列的维度在建集时锁定。** 它没有固定 `dim`；构造时传 1 只是占位，真实维度由 `vec_dim_` 在数据加载中逐步取最大行维度得到。

**误解二：以为稀疏列按声明维度占内存。** `DataSize()` 逐行累加 `data_byte_size()`，只算非零条目；十万维里只有一百个非零，就只占约一百个条目的空间。

**误解三：以为稀疏行允许重复或乱序下标。** `ValidateSparseRow` 要求严格升序，重复或下降的下标会被拒绝——这是双指针点积能一次扫完的前提。

**误解四：以为稀疏索引支持任意距离。** 建索引时只接受 IP 与 BM25；其他度量在 Proxy 的索引校验里被拒。

**误解五：以为 `EstimateSizePerRecord` 给出的稀疏尺寸是精确的。** 它是可热更新的近似常数，回退 1200 字节，参考 SPLADE 约 150 个非零项的场景，不是逐行实际字节数。

**误解六：以为稀疏向量能走所有稠密向量读取接口。** 部分接口明确标注 "sparse vectors are not supported as embedding-list"，稀疏与稠密共用列式骨架，但并非所有向量操作都对称。

**误解七：以为稀疏列的 Dim 是建集时声明的那个值。** 写入转出时 `SparseRowsToProto` 把 `Dim` 写成当前批次里最大的行维度；不同批次导出时这个值可能不同，它不是 schema 层面的固定参数。

**误解八：以为 segcore 对每次写入都重复做完整校验。** `ValidateSparseRow` 的完整验证主要留给搜索请求；插入/更新数据在 Go 层已校验过，`CopyAndWrapSparseRow` 的 `validate` 参数默认关闭，只在需要时通过 `is_sorted` 报告有序性。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `pkg/util/typeutil/schema.go` | `IsSparseFloatVectorType` | 识别稀疏浮点向量字段类型 |
| `pkg/util/typeutil/schema.go` | `EstimateSizePerRecord` | 稀疏列尺寸估算的近似分支 |
| `pkg/util/typeutil/field_length_limit.go` | `defaultSparseFloatEstimateLength` | 稀疏尺寸回退常量 1200 字节 |
| `internal/core/src/common/FieldData.h` | `FieldDataSparseVectorImpl` | 稀疏字段列容器与逐行 DataSize |
| `internal/core/src/common/FieldData.h` | `vec_dim_` | 数据推导的维度上界 |
| `internal/core/src/common/Utils.h` | `ValidateSparseRow` | 字节串的升序/有限/非负校验 |
| `internal/core/src/common/Utils.h` | `SparseRowsToProto` | 转出 proto 并记录最大行维度 |
| `internal/proxy/ddl/task_index.go` | `CreateIndexTask` | 稀疏索引度量的校验边界 |

## 参考

- [Milvus 源码仓库](https://github.com/milvus-io/milvus)：稀疏字段类型、FieldData 与索引校验的全部符号出处。
- [Milvus 稀疏向量文档](https://milvus.io/docs/sparse_vector.md)：稀疏向量的声明、写入与检索方式。
- [SPLADE: Sparse Lexical and Expansion Model](https://arxiv.org/abs/2109.10086)：高维稀疏文本表示的来源，也是 150 非零项估算的参考场景。

## 与主核 / AI 的关系

主核的向量列是固定宽度类型，AI 侧的稀疏特征常来自词表扩展模型。对照这一页，五条工程启示：其一，**维度的上界不要写死在数据模型里**，让维度由实际非零下标推导，才能容纳词表增长；其二，**有序存储是高效计算的前提**，严格升序的下标序列让点积可以双指针一次扫完；其三，**存储成本要与实际非零数成正比**，用逐行 `data_byte_size()` 取代维度乘法；其四，**估算可以用保守常数换恒定成本**，但要知道它是近似值而非精确预算；其五，**度量与索引要匹配数据形态**，稀疏只开 IP/BM25，避免用错距离语义。
