---
project: milvus
feature: vector-array-query
title: VECTOR_ARRAY 向量数组字段的查询
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/common/VectorArray.h
    symbols: [VectorArray, VectorArrayView, length_, physical_length_, element_valid_data_, element_nullable_, output_data, get_element_type, dim]
  - path: internal/core/src/common/Chunk.h
    symbols: [VectorArrayChunk, offsets_, logical_offsets_, offsets_lens_, View]
  - path: internal/core/src/index/vector/KnowhereEngine.cpp
    symbols: [IsEmbListEngine, ValidatePhysicalTypes, get_el_metric_type, DecodeEmbListByIdsResult, CreateTypedIndex]
  - path: internal/core/src/index/vector/KnowhereEngine.h
    symbols: [KnowhereEngine, IsEmbeddingList, IsEmptyEmbListIndex, SetEmptyEmbListOffsets, EmptyEmbListOffsets, PrepareVectorSearchParams]
  - path: internal/core/src/index/vector/VectorReaderUtils.h
    symbols: [RetrieveEmbeddingLists, DecodeEmbListByIdsResult, ValidateIdRequest]
  - path: internal/core/src/query/PlanImpl.h
    symbols: [Placeholder, offsets_, num_of_queries_, element_level_, get_offsets]
  - path: internal/core/src/common/Types.h
    symbols: [VECTOR_ARRAY, IsFloatVectorMetricType, IsBinaryVectorMetricType]
  - path: internal/core/src/common/Utils.h
    symbols: [PositivelyRelated, IsMetricType]
  - path: internal/core/src/query/Utils.h
    symbols: [ApplyElementIDMapping, FinalizeVectorSearchOffsets]
  - path: internal/core/src/common/QueryResult.h
    symbols: [element_level_, element_indices_]
---

# VECTOR_ARRAY 向量数组字段的查询

## 先讲个场景

多模态搜索里有一条查询叫「神经工程」风格：一行数据不是一条向量，而是一组向量。比如一张图片切成 16 个图块，每个图块各有一条 768 维向量；用户查询也切成若干子向量，想知道「查询里的每个子向量，在图片里有没有一个语义相近的图块」。如果只支持单向量字段，只能给整张图算一条汇总向量，图块级的细节就丢了。

Milvus 为此提供了 `VECTOR_ARRAY` 字段：一行里装的是一组同维度子向量，可以整体带元素级有效性位图。查询时不再是「一条查询向量对一条行向量算一次距离」，而是「查询的每个子向量对行内每个有效子向量分别比对，再按某种规则汇总成一个行级分数」。这页按 `VectorArray.h`、`Chunk.h`、`KnowhereEngine.cpp`、`VectorReaderUtils.h` 与 `query/Utils.h` 的真实代码，把这条「子向量分段比对再汇总」的链路逐段还原：先看行内在内存里怎么分段，再看索引与查询怎么把整行当成一个 embedding list 处理，最后看缺子向量时结果怎么定序。

<figure class="wiki-viz" data-viz="milvus-varray-segments" data-kind="array-segments" data-title="子向量分段的段布局：每子向量独立段、偏移表索引"></figure>

## 一句话职责

`VECTOR_ARRAY` 查询把一行里的多条子向量按段表示成 `VectorArrayView`，在建索引与查询两条路上分别以「embedding list」形态交给 Knowhere：查询侧由 `Placeholder` 的 `offsets_` 把多条查询子向量拍平成一片、记录每段起点，Knowhere 按 embedding-list 度量逐子向量算距再汇总；返回时 `ApplyElementIDMapping` 把命中的物理元素编号拆成「父行号 + 行内元素下标」，让调用方知道命中的是哪一行的第几个子向量。

## 机制是什么

### 一行不是一条向量而是一组子向量

`VectorArray` 是「一行向量数组」的内部表示：`length_` 记逻辑子向量个数，`physical_length_` 记实际存下来的有效子向量个数，`dim_` 是每个子向量的维度，`element_type_` 是子向量的物理类型。`element_nullable_` 打开时，行内某些位置可以没有向量——此时 `data_` 只按紧凑顺序存有效向量，`element_valid_data_` 这张位图记录哪些逻辑位置有效。构造函数会断言位图长度等于 `length_`，且紧凑负载字节数等于 `valid_count × vector_bytes_per_element(element_type_, dim_)`；非可空行则不允许携带有效性位图。这套不变量让「缺子向量」不是用零向量占位，而是根本不出现在数据区里，只体现在位图与计数上。

### 存储层不存 `VectorArray` 对象，只存视图

`VectorArray.h` 顶部的注释点明：增长段按批在块里存 `VectorArrayView`，封存段存 `VectorArrayChunk`，读取时一律按 `VectorArrayView` 交出去。`VectorArray` 只在几种转换中存在——插入 payload 写入块前、binlog 读写时的 `FieldData<VectorArray>` 元素、增长段加载、向量索引构建、以及封存行输出成 protobuf。`ConcurrentVector<VectorArray>` 与 `VariableLengthChunk<VectorArray>` 只是拿这个类型当标签，实际存的也是 `VectorArrayView`。这个设计把「拥有内存的对象」和「借用内存的视图」分开：热路径上大量行只做视图传递，不发生拷贝。

### 段布局：偏移表与紧凑负载

`VectorArrayChunk` 的注释给了一个实例：非可空行时，chunk 头部是 `[(byte_offset, physical_count) × rows]` 加一个末尾偏移，后面是所有子向量数据顺序拼接。`Offsets()` 返回的是「物理向量个数」的前缀和，不是逻辑元素个数。`offsets_lens_` 指向头部数组，`offsets_` 与 `logical_offsets_` 是构造期在堆上算出的前缀和，不落进 mmap 文件。元素可空时头部还会多一段 `logical_count × rows`，紧随行位图的是元素位图，再后面才是紧凑负载。注释里刻意区分「行 1 为 null」与「行 2 为空列表」：两者物理偏移相同，差别只在行位图——这说明行级空与列表级空是两个正交的状态。

### embedding-list 模式：一条行当多个查询向量

`KnowhereEngine.cpp` 里的 `IsEmbListEngine(elem_type, metric_type)` 是分模式的开关：当 `elem_type != NONE` 且度量类型能取出 embedding-list 度量（`get_el_metric_type(metric_type).has_value()`）时，引擎进入 embedding-list 模式，否则走元素级普通向量索引。换句话说，「这行是什么」由字段类型决定，「怎么算距离」由度量决定。常见的 embedding-list 度量包括 `MAX_SIM`、`MAX_SIM_L2`、`MAX_SIM_IP`、`MAX_SIM_COSINE`——`IsFloatVectorMetricType` 明确把它们列为浮点向量合法度量，而 `PositivelyRelated` 把前三个归为正向相关（分数越大越近），`MAX_SIM_L2` 则归为负向相关。排序方向正是由这张表决定的，不是查询期猜的。

### 查询侧：占位符把多条子向量拍平

`query/PlanImpl.h` 的 `Placeholder` 注释解释了 embedding-list 搜索：`num_of_queries_` 此时表示子向量条数，`offsets_` 记录每个 embedding list 在拍平向量里的起点，因此 `offsets_.size() - 1` 就是查询行数。`get_offsets()` 把这段偏移暴露给执行层。查询不再是一条 blob，而是「一片连续子向量 + 一张分段起点表」——和行内 `VectorArrayChunk` 的偏移表是同一种思路，只是一个在查询侧、一个在数据侧。

### 汇总距离谁来做

本仓有 `MAX_SIM`、`MAX_SIM_L2`、`MAX_SIM_IP`、`MAX_SIM_COSINE` 这类度量名（代码里以 `MAX_SIM` 为前缀的一组常量），距离核在 Knowhere 内核里，wiki 不越界编造内核实现。本页能确证的是边界行为：引擎用 `IsEmbeddingList()` 自报模式；`RetrieveEmbeddingLists` 在非 embedding-list 索引上直接抛 `Unsupported`；`DecodeEmbListByIdsResult` 从结果集读回 `EMB_LIST_OFFSET`，校验它从 0 开始且单调，再按 `dim × sizeof(T)` 算出每行字节数拷出数据。也就是说，「逐子向量算距再汇总」的具体公式封装在 Knowhere，Milvus 侧负责的是把多行子向量正确送进去、把分段偏移正确带出来、并把命中的元素映射回父行。

<figure class="wiki-viz" data-viz="milvus-varray-steps" data-kind="step-machine" data-title="分段比对再汇总的推进：逐子段算距、汇总成总距"></figure>

## 数据结构长什么样

### `VectorArray` / `VectorArrayView`

`VectorArray` 用 `std::unique_ptr<char[]> data_` 拥有紧凑负载，`length_` / `physical_length_` / `size_` 分别记逻辑个数、物理个数与字节数；`output_data()` 按 `element_type_` 把数据写回 `VectorFieldProto`，可空行还会回填 `valid_data`。`VectorArrayView` 是其借用版本：`data_` 是指针，`element_valid_data_` 是 `TargetBitmapView`，构造时同样校验 `size_ == physical_length_ × bytes_per_vector`。视图没有所有权，生命周期由持有它的 chunk 或块保证。

### `VectorArrayChunk`

`VectorArrayChunk` 头部的 `offsets_lens_` 依次存每行 `(byte_offset, physical_count)`，末尾再存一个最终偏移。构造时从 `offsets_lens_[0]` 与 `offsets_lens_[rows*2]` 取负载起止，校验它们落在元数据末尾与 chunk 大小之间。元素可空时，`logical_lengths_` 指向 `offsets_lens_ + rows*2 + 1`，`element_bitmap_` 紧跟其后，`logical_offsets_` 由逐行 `logical_lengths_` 累加得到——物理与逻辑两套偏移并存，正是为了「缺子向量不占负载但要占逻辑位置」。

### `Placeholder` 的查询偏移

`Placeholder` 的 `blob_` 或 `sparse_matrix_` 存拍平后的向量，`offsets_` 存分段起点，`num_of_queries_` 在 embedding-list 查询时是子向量总数。查询执行层用 `get_offsets()` 取出这段表，和行的 `logical_offsets_` 对齐——这是「查询侧分段」与「数据侧分段」在接口上的交汇点。

### 结果里的父行与元素下标

`query/Utils.h` 的 `FinalizeVectorSearchOffsets` 处理回程：若存在 `struct_element_offsets`，就把 `result.seg_offsets_` 里的物理元素编号经 `ApplyElementIDMapping` 拆成父行号与元素下标，分别写回 `seg_offsets_` 与 `element_indices_`，并置 `element_level_ = true`。`RetrieveResult` 的注释写明：`element_level_` 为真时 `result_offsets_` 只含唯一父行号，`element_indices_[i]` 列出该行所有命中元素的下标。对「一张图哪几个图块命中」这类问题，返回结果本身就是二维的。

### 段布局里的三类边界

`VectorArrayChunk` 的头部布局把三类边界编码进同一片区域：行级有效位、每行物理子向量个数、以及逻辑元素个数。非可空行只需要前两者，`offsets_lens_` 依次存 `(byte_offset, physical_count)` 对，末尾再多存一个最终偏移；元素可空时，`offsets_lens_` 之后紧跟 `logical_count × rows`，再之后才是元素位图与紧凑负载。三类边界叠在一起时，读者要按固定顺序拆：`null_bitmap_bytes_num` 决定行位图宽度，`(rows × 2 + 1) × sizeof(uint32_t)` 决定偏移对宽度，`rows × sizeof(uint32_t)` 决定逻辑计数宽度，三者相加才是负载起点 `payload_begin`。构造期用这些算式校验 `size >= header_end`、`payload_start >= payload_begin`、`payload_end <= size`——任何一处越界都抛 `DataFormatBroken`，坏 chunk 不会带病进入搜索。

### 两套前缀和为什么都要在堆上算

`offsets_` 与 `logical_offsets_` 都不是 mmap 文件里的字段，而是 `VectorArrayChunk` 构造时在堆上从 `offsets_lens_` 与 `logical_lengths_` 累加出来的。这样做的原因是两套前缀和的元素宽度与文件里存的 `uint32_t` 不同：文件为省空间存 32 位，运行期用 `size_t` 可以避免大 chunk 累加溢出。注释里那组例子给出精确对照：`Offsets() = [0, 2, 2, 2, 2, 3]` 数的是有效子向量，`logical_offsets_ = [0, 3, 3, 3, 4, 5]` 数的是含缺失槽位的逻辑位置。行 1 为 null、行 2 为空列表、行 3 只有一个无效元素——三种「没有可用向量」的状态在物理偏移上完全一样，靠行位图与逻辑计数区分。把这两套前缀和放在构造期算好，查询路径上 `View(idx)` 只要两次数组索引就能定位一行，不必每次重新累加。

### 取回路径对偏移的二次校验

`DecodeEmbListByIdsResult` 在拿到 Knowhere 结果后并不直接信任偏移：先 `CheckedElementCount` 读行数，断言 `offsets.front() == 0`，再逐项检查 `offsets[i] >= offsets[i-1]` 的单调性，最后用 `offsets.back()` 算总字节数。这段校验与 `VectorArrayChunk` 构造期的边界校验是同一种防御：偏移表是「元数据」，一旦被写坏就会越界读，所以每次跨边界交接都要验一遍。`RetrieveEmbeddingLists` 的空列表分支同样验 `IsRowValid` 与逻辑 id 范围——「没有向量」的行也能被安全查询，前提是其偏移与有效性自洽。

<figure class="wiki-viz" data-viz="milvus-varray-absence" data-kind="state-diff" data-title="子向量缺失时总距的变化：缺子段按缺失处理，残缺向量排序靠后"></figure>

## 怎么实现的

### 第一步：建集时声明 `VECTOR_ARRAY` 与子向量类型

`Types.h` 把 `VECTOR_ARRAY` 定为一种 `DataType`，`FieldMeta` 与 `Schema` 校验要求为它指定 `element_type`。`VectorArray` 构造时按 `element_type_` 与 `dim_` 算出每个子向量的字节宽度 `vector_bytes_per_element(element_type, dim)`，后续所有字节数校验都以这个宽度为基准。子向量类型可以是浮点、二值、float16、bfloat16 或 int8，稀疏向量被 `ValidatePhysicalTypes` 明确排除在 embedding-list 元素之外。

### 第二步：写入时构造 `VectorArray` 并按紧凑布局装块

插入 payload 转成 `FieldData<VectorArray>`，每个元素是一个 `VectorArray`。可空行只把有效向量拷进 `data_`，并用 `element_valid_data_` 记录哪些逻辑位置有效。写入 chunk 时按 `[(byte_offset, physical_count) × rows]` 布局写头部，可空行再写 `logical_count` 与元素位图，最后顺序拼接所有紧凑负载。行级 null 只翻行位图，不占负载；列表为空则 `physical_count = 0`，偏移停在原地。

### 第三步：封存段加载时构造 `VectorArrayChunk` 与视图

`VectorArrayChunk` 构造时解析头部，算出两套前缀和 `offsets_` 与 `logical_offsets_`。`View(idx)` 按行取出一个 `VectorArrayView`：它的 `data_` 指向负载中该行起点，`length_` 取逻辑长度，`physical_length_` 取有效个数，`element_valid_data_` 取元素位图切片。这样查询层拿到的始终是视图，不需要把整行向量拷出来。

### 第四步：建索引时按度量决定引擎模式

`KnowhereEngine` 构造时接收 `physical_type`、`elem_type`、`index_type`、`metric_type`、`version`。`ValidatePhysicalTypes` 先检查物理类型合法、元素类型与物理类型一致、且不是稀疏向量；`ValidateMetricType<T>` 再按物理类型选 `IsFloatVectorMetricType` / `IsBinaryVectorMetricType` / `IsIntVectorMetricType` 之一校验度量。随后 `IsEmbListEngine(elem_type, metric_type)` 根据 `get_el_metric_type` 是否有值决定 `embedding_list_` 标志。该标志在构造期锁定，之后查询只读不改——这正是「索引类型、度量与维度在创建时锁定」在代码里的落地。

### 第五步：`CreateIndex` 做类型擦除后落到 Knowhere 内核

`CreateIndex` 先 `ValidatePhysicalTypes`、`ValidateVersion`，再用 `DispatchPhysicalVectorDataType` 按物理类型分派到模板 `CreateTypedIndex<T>`。模板里再校验度量、检查不支持的内存组合，最后调 `knowhere::IndexFactory::Instance().Create<T>(index_type, version[, engine_object])`。工厂返回 `expected`，失败时把 Knowhere status 翻成 Milvus 错误码；即使返回成功也检查 `Node()` 非空，防止 `new(std::nothrow)` 的空指针被当成成功。调用方只见 `Create<T>` 一个入口，类型参数 `T` 在这里被擦除。

### 第六步：查询解析阶段把多子向量放进 `Placeholder`

查询串里的多个子向量先拍平成一片，写入 `Placeholder::blob_`（或稀疏矩阵），每段起点写进 `offsets_`，`num_of_queries_` 记子向量总数。解析期还会依据 `get_el_metric_type(metric).has_value()` 判断这是否是 embedding-list 查询，从而决定后面按哪种形态构造搜索参数。查询侧偏移表与行内偏移表形状一致，都是「拍平数据 + 起点数组」。

### 第七步：搜索参数转成 Knowhere 配置

`PrepareVectorSearchParams(params)` 从 `VectorSearchParams` 取 `search_params_`，塞进 `METRIC_TYPE` 与 `TOPK`，若有 trace 上下文再补 `TRACE_ID` / `SPAN_ID` / `TRACE_FLAGS`。这一步不改引擎锁定的类型与度量——`EffectiveSearchParams` 反而用 `engine.Metric()` 覆盖请求里的 `metric_type_`，保证「创建时锁定的度量」说话。配置错了会在这一层暴露，而不是等到内核里。

### 第八步：执行搜索并拿回分段结果

执行层把查询偏移表与行内分段一起交给 Knowhere。结果集里带 `EMB_LIST_OFFSET`，`DecodeEmbListByIdsResult` 校验它从 0 开始且单调，按 `CheckedVectorRowBytes<T>(dim)` 与 `CheckedPayloadBytes` 算出负载大小，拷出数据并连同偏移返回。空列表索引走单独分支：`IsEmptyEmbListIndex()` 为真时，用 `EmptyEmbListOffsets()` 与 `IsRowValid` 校验逻辑 id，结果偏移全为 0——没有向量也要给每个有效父行留一个位置。

### 第九步：把元素命中映射回父行

Knowhere 返回的是物理元素编号。`FinalizeVectorSearchOffsets` 用 `ApplyElementIDMapping` 把它拆成 `(doc_id, elem_index)`：无效编号映射成 `INVALID_SEG_OFFSET` 与 `-1`，有效编号经 `struct_element_offsets.ElementIDToRowID` 转换。结果置 `element_level_ = true` 并带上 `element_indices_`。从调用方视角，搜出来的是「哪些行、各行的哪些子向量命中」。

### 第十步：缺子向量与排序方向

元素可空行在块里只存有效向量，缺失位置由元素位图标记，不参与子向量比对；一个行若所有元素都无效，它的负载为空、偏移不前进。`IsEmptyEmbListIndex` 分支保留这种「有父行、无向量」的合法性。`PositivelyRelated` 决定分数方向：`MAX_SIM` / `MAX_SIM_IP` / `MAX_SIM_COSINE` 是越大越近，`MAX_SIM_L2` 是越小越近；RangeSearch 与归并都按这张表决定比较方向。缺失元素多的行有效子向量少，在同类度量下自然处于劣势——这是「残缺向量排序靠后」在数据表示层的根因，不是查询期额外加的罚分公式。

### 第十一步：取回子向量详情

调用方若需要把命中的子向量取回，`VectorIndexReader::GetEmbListByIds` 按 `engine.PhysicalType()` 分派到 `RetrieveEmbeddingLists<T>`。后者先断言 `engine.IsEmbeddingList()`，校验请求的 id 集合，再调 `native_index.GetEmbListByIds(dataset, metric_type)`，经 `DecodeEmbListByIdsResult<T>` 得到紧凑数据与偏移。稀疏元素在这里也被明确拒绝。取回路径与搜索路径共用同一套引擎与偏移不变量，保证「搜到的分段」与「取回的分段」是同一份。

## 一次操作里数据怎么变

看一个具体例子：图片表的一行 `R1` 装 3 个 4 维子向量，其中第 2 个位置无效。

**写入**：可空行构造 `VectorArray(length_=3, physical_length_=2, element_valid_data_=101)`，`data_` 紧凑存向量 A 与 C。写入 chunk 时头部记 `(byte_offset=0, physical_count=2)`，逻辑长度记 3，元素位图记 101。行 `R1` 的 `Offsets()` 从 0 前进 2，`logical_offsets_` 从 0 前进 3。

**建索引**：`metric_type = MAX_SIM`，`get_el_metric_type` 有值，`embedding_list_ = true`。`CreateTypedIndex<float>` 在 Knowhere 工厂里建一个 embedding-list 索引，引擎记住 `dim_=4`、物理类型 `VECTOR_FLOAT`、元素类型 `VECTOR_FLOAT`。

**查询**：用户给 2 个查询子向量 Q1、Q2，`Placeholder.blob_` 拍平成 8 个 float，`offsets_ = [0, 1, 2]`（`size()-1 = 2` 个查询行——这里示意「一行查询含两个子向量」的情形时是 `[0, 2]`，取决于请求把两个子向量视为一行还是两行；代码不区分，只看偏移表）。`PrepareVectorSearchParams` 把 `MAX_SIM` 与 top-k 写进配置。

**内核比对与汇总**：Knowhere 按 embedding-list 度量对每个查询行的子向量集合与候选行子向量集合逐段算距、按该度量的规则汇总成一个行级分数。这个公式在 Knowhere 内核里，Milvus 边界只保证送进去的分段与偏移正确。`PositivelyRelated(MAX_SIM) = true`，所以归并取最大分数。

**缺子向量的影响**：`R1` 只有 2 个有效子向量，参与比对的元素比满行的少；在 MAX_SIM 这类「取最大相似度再汇总」的度量下，有效元素少通常意味着累计分数低，排序自然靠后。另一个行 `R2` 全 3 个子向量有效且都相近，分数更高排在前面。Milvus 侧没有写「缺一个扣多少分」的硬编码规则——排序差异来自数据本身与度量语义。

**结果回程**：假设命中 `R1` 的第 0 个与第 2 个子向量，Fetch 时 `ApplyElementIDMapping` 把物理元素编号拆成 `(R1, 0)` 与 `(R1, 2)`，`element_indices_[R1] = [0, 2]`。调用方据此知道命中的是哪一行的哪两个图块。

**三种「空」的差别**：同一张表可能有三类看似都没有向量的行——整行 null、列表为空、列表里全是无效元素。它们在 `VectorArrayChunk` 的物理偏移上完全一样，但行位图、逻辑计数与元素位图各不相同：行 null 翻行位图、偏移不前进；空列表物理计数为 0、逻辑计数也为 0；全无效元素则逻辑计数 >0 但物理计数为 0，元素位图全 0。搜索时前两类不会命中，第三类会保留父行位置但没有任何有效子向量参与比对。把这三种状态分开，是「缺子向量不等于零向量」能够成立的前提。

**偏移被写坏时**：若某行的 `physical_count` 与后续负载字节数不符，`VectorArrayChunk` 构造期的 `AssertInfo(size_ == physical_length_ * bytes_per_vector)` 或字节对齐断言会当场抛错；取回侧 `DecodeEmbListByIdsResult` 的单调性检查也会拦下坏偏移。两层校验分别在「加载段」与「跨内核边界」两个时点，避免坏数据一路走到排序阶段才暴露成莫名其妙的分数。

## 关键取舍

**视图而非拥有对象。** 热路径只传 `VectorArrayView`，`VectorArray` 只在转换边界出现。收益是少拷贝；代价是视图生命周期必须与 chunk/块绑定，越界使用会读到悬空指针，构造期的 `AssertInfo` 是第一道防线。

**物理与逻辑两套偏移。** `offsets_` 按有效子向量计数，`logical_offsets_` 按含缺失的槽位计数。收益是缺子向量不浪费负载、又能记住它原本的位置；代价是两套表都要维护，构造时还要额外算 `logical_count`。

**模式在构造期锁定。** `embedding_list_` 由 `elem_type` 与度量一起决定，构造后只读。收益是查询期不做模式分支、配置错误在建索引时就暴露；代价是换度量必须重建索引，不能在已有索引上切换。

**类型擦除只在一处。** `DispatchPhysicalVectorDataType` 把物理类型分派成模板 `T`，工厂创建与结果解码都围绕 `T` 展开。收益是上层只写一套逻辑；代价是每种物理类型都要显式实例化（`DecodeVectorByIdsResult<float/bin1/float16/bfloat16/int8>` 在文件末尾逐条列出）。

**空列表独立成态。** `IsEmptyEmbListIndex` 与 `EmptyEmbListOffsets` 让「全是空列表」的索引也能合法加载与校验。收益是不会把空父行误判为坏数据；代价是加载与取回都要多走一个分支。

**映射放到回程。** 物理元素编号在 Knowhere 内部用，`ApplyElementIDMapping` 在结果阶段才拆成父行与元素下标。收益是内核只管一维编号、父行语义留给 Milvus；代价是结果阶段多一次映射与 `element_indices_` 的存储。

## 边界与常见误解

**误解一：`VECTOR_ARRAY` 就是 `ARRAY` 里装向量。** 不是。`VECTOR_ARRAY` 是独立 `DataType`，`FieldMeta` 为它要求专门的 `element_type`，`Schema` 也单独校验；存储布局用 `VectorArrayChunk` 的双偏移表，不走普通 `ARRAY` 的 `offsets_ptr_` 路径。

**误解二：缺子向量用零向量占位。** 不行。元素可空行的 `data_` 只按紧凑顺序存有效向量，缺失位置只在 `element_valid_data_` 位图里标记；物理偏移不前进，逻辑偏移照常累加。

**误解三：任何度量都能对 `VECTOR_ARRAY` 做 embedding-list 查询。** 不行。`IsEmbListEngine` 要求 `get_el_metric_type(metric_type).has_value()`；普通 `L2` / `IP` / `COSINE` 不满足，会走元素级普通向量索引而不是整行 embedding-list 模式。

**误解四：稀疏向量可以做 embedding-list 元素。** 明确禁止。`ValidatePhysicalTypes` 对 `elem_type == VECTOR_SPARSE_U32_F32` 抛 `Unsupported`，`RetrieveEmbeddingLists` 对稀疏 `T` 也走编译期拒绝。

**误解五：查询的多子向量是多条独立请求。** 不是。`Placeholder` 把它们放进同一个 `blob_`，用 `offsets_` 分段；`num_of_queries_` 在 embedding-list 查询时表示子向量条数，`offsets_.size() - 1` 才是查询行数。

**误解六：`element_level_` 结果里每个父行只出现一次。** 对。`RetrieveResult` 注释写明 `element_level_` 为真时 `result_offsets_` 是唯一父行号，多个命中元素放在 `element_indices_[i]` 里；想看「一行里哪几个子向量命中」要读这个二维结构。

**误解七：查询条数 `num_of_queries_` 等于 embedding list 个数。** 不等于。`Placeholder` 注释明确：embedding-list 搜索时 `num_of_queries_` 是子向量条数，`offsets_.size() - 1` 才是 list 个数。把两者混淆会把一个查询的多个子向量当成多行。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/core/src/common/VectorArray.h` | `VectorArray` / `VectorArrayView` | 行内子向量的逻辑长度、物理长度与有效性位图 |
| `internal/core/src/common/Chunk.h` | `VectorArrayChunk` / `offsets_` / `logical_offsets_` | 物理与逻辑双偏移的段布局 |
| `internal/core/src/index/vector/KnowhereEngine.cpp` | `IsEmbListEngine` / `CreateTypedIndex` / `DecodeEmbListByIdsResult` | 模式判定、类型擦除创建与分段结果解码 |
| `internal/core/src/index/vector/KnowhereEngine.h` | `KnowhereEngine` / `IsEmbeddingList` / `EmptyEmbListOffsets` | 引擎自描述与空列表偏移的不可变发布 |
| `internal/core/src/query/PlanImpl.h` | `Placeholder` / `offsets_` | 查询子向量的拍平与分段起点 |
| `internal/core/src/query/Utils.h` | `ApplyElementIDMapping` / `FinalizeVectorSearchOffsets` | 元素命中回程映射到父行与元素下标 |

## 参考

- [Milvus 源码：VectorArray.h](https://github.com/milvus-io/milvus/blob/master/internal/core/src/common/VectorArray.h)：一行向量数组的紧凑表示与视图边界。
- [Milvus 源码：KnowhereEngine.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/index/vector/KnowhereEngine.cpp)：embedding-list 模式判定、类型擦除创建与结果解码。
- [Milvus 文档：向量字段](https://milvus.io/docs/vector-field.md)：用户侧向量字段与多向量检索的概念说明。

## 与主核 / AI 的关系

主核（`engine/db/`）若要承接多模态子向量检索，Milvus 的这页给出五条可借鉴经验：

1. **一行多向量要有显式的分段表示。** 用「紧凑负载 + 偏移表 + 有效性位图」而不是把缺失子向量塞零向量，既能省空间又能表达「哪几个子向量有效」。
2. **物理与逻辑位置分开计数。** 有效元素前缀和与含缺失的槽位前缀和并存，才能既紧凑存储又保留原始位置语义；缺元素靠位图表达，不靠偏移重复来猜。
3. **模式在构造期由类型与度量共同锁定。** 换度量就换索引，不让查询期偷偷改解释；调用方只见统一接口，类型擦除集中在一处。
4. **映射放到结果回程做。** 内核只认一维物理编号，父行与元素下层的二维语义由查询层恢复，结果结构本身就表达「哪些行的哪些元素命中」。
5. **越界检查前置为不变量。** `AssertInfo` 把位图长度、字节宽度、偏移单调这些条件卡在构造期，坏数据在建块与建索引时就报错，而不是在搜索时悄悄给出错分。
