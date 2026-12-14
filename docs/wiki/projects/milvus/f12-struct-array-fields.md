---
project: milvus
feature: struct-array-fields
title: 结构字段与组列：嵌套记录的列组织
page_type: feature
schema_version: 2
refs:
  - path: internal/rootcoord/util.go
    symbols: [validateStructArrayFieldDataType]
  - path: internal/proxy/ddl/util_ddl.go
    symbols: [transformStructFieldNames, ValidateField]
  - path: internal/proxy/util.go
    symbols: [storedStructSubFieldName]
  - path: pkg/util/typeutil/schema.go
    symbols: [GetAllFieldSchemas, ConcatStructFieldName]
  - path: internal/proxy/dml/util_dml.go
    symbols: [checkAndFlattenStructFieldData]
  - path: internal/proxy/dml/struct_subfield_fill.go
    symbols: [fillOmittedStructSubFields, structChildRawName, newNullStructSubFieldData]
  - path: internal/core/src/common/Schema.cpp
    symbols: [struct_field_children_, struct_field_ids_, struct_external_fields_]
  - path: internal/core/src/common/ArrayValue.h
    symbols: [ArrayValueStorage, ArrayValueView, ArrayOffset]
---

# 结构字段与组列：嵌套记录的列组织

## 先讲个场景

你在给一个技术文档库建集合，每条记录是一篇文章，里面有个"作者信息"对象：姓名、邮箱、文章列表、每篇文章的向量。你很自然地在客户端写下一个嵌套结构——`author` 里有 `name`、`email`、`articles` 三个子字段，`articles` 又是一个数组，每个元素带标题和向量。提交建集请求，服务端回成功；但接下来写入时，你发现请求体里没有 `author` 这一列，取而代之的是 `author[name]`、`author[email]`、`author[articles]` 三列，而且每列都已经是数组形态。读取时你按 `author.name` 这种路径过滤，引擎把它翻译成结构子列名，再到对应列上取数。

这一页要回答的是：一份嵌套对象是怎么被拆成多列、以什么名字落盘、空的子字段怎么表示、读取时又怎么按路径拼回去。关键事实是——**Milvus 并没有一列叫"结构体"**。结构体数组在建集期就被改写成一组子字段，每个子字段是一个普通的 `Array` 或 `ArrayOfVector` 列；"组"的概念只保留在 schema 的 `StructArrayFieldSchema` 与一张父子映射表里。写入期还会进一步摊平，让数据节点与查询节点根本不必认识结构体。理解这一点，就不会再去存储层找一个不存在的"嵌套列"。

## 一句话职责

结构字段用 `StructArrayFieldSchema` 声明，它的每个子字段只能是 `Array` 或 `ArrayOfVector`；建集期 `transformStructFieldNames` 把子字段改名为 `structName[fieldName]`，RootCoord 侧用 `struct_field_children_` 记录父子归属；写入期 `checkAndFlattenStructFieldData` 校验各子列元素数一致并把它们摊平成普通列，缺的子列由 `fillOmittedStructSubFields` 补齐；读取时按结构路径翻译到子列名，在拆开的列上定位、取数、再按路径重组。空子字段靠有效位图与占位值表达，不需要在每个父行里存一个标记。

## 机制是什么

### 它解决什么

**第一，把嵌套对象变成列存能处理的形状。** 列式存储里的"列"是扁平的：一列有固定类型、固定元素类型、一批值。结构体数组本来是"每行一个变长数组，数组里每个元素有多个字段"，直接存会破坏列式布局。`StructArrayFieldSchema` 的做法是把它拆开：每个子字段独立成列，类型必须是 `Array` 或 `ArrayOfVector`（RootCoord 的 `validateStructArrayFieldDataType` 明确拒绝其他类型），元素类型必须是合法枚举且不是 `None`。于是"对象的每个属性"变成"每个数组列"，父行的结构语义变成"这些列在第 i 行各有几个元素"。

**第二，用改名解决命名空间冲突。** `transformStructFieldNames` 把子字段从 `name` 改成 `author[name]`。这样不同结构体里都能有 `name` 子字段而不冲突；代价是用户如果真写了一个叫 `author[name]` 的普通字段，改名后就会撞名——所以 `validateDuplicatedFieldName` 必须排在改名之后。改名是结构字段从"对象视图"切换到"列视图"的分界点。

**第三，把"组"的语义收敛到 schema 映射表。** C++ 侧 `Schema.cpp` 在建 Schema 时遍历 `struct_array_fields()`，记下 `struct_field_ids_[child.name()]`、`struct_external_fields_[child.name()]`，并给每个子字段建 `struct_field_children_[child.name()]`。父字段还把自己的 `Nullable` 传给子字段（`field.set_nullable(field.nullable() || child.nullable())`）。这些映射让 C++ 侧知道哪些 field id 属于同一个结构，哪些列要按同一批父行对齐。

### 它不解决什么

- **不保留一个"结构体列"。** 存储层没有名为 `author` 的整列，只有拆开的子列；想读整个对象必须按路径逐列取。
- **不把缺子列静默跳过。** `fillOmittedStructSubFields` 遇到缺的子字段时，若该子字段 `ElementNullable=false` 会报 "sub-field is required"；只有元素可空的缺子列才会补成空值列。
- **不允许同一父行内子字段元素数不一致。** `checkAndFlattenStructFieldData` 用第一个子列当参照，逐父行比对其余子列的元素数，不一致报 "inconsistent struct element count in struct field"。同一子列跨行可以有不同长度，但同一父行的各子列必须逐行对齐。
- **不允许子字段是普通标量。** `validateStructArrayFieldDataType` 只放行 `Array` 与 `ArrayOfVector`；想存"每个作者一个整数"也得写成单元素数组列。
- **不自己做嵌套过滤计算。** 过滤谓词下推到子列上做，结构层只负责把路径翻译成列名。
- **不在写入路径里保留结构体。** `checkAndFlattenStructFieldData` 把结构数据摊平后，`insertMsg.FieldsData` 里只剩普通列；下游看到的就是扁平批次。

### 上下游是谁

- **上游**：客户端 SDK 的 struct 列构造器、建集请求里的 `StructArrayFields`、导入服务的外部字段映射（`external_field`）。
- **下游**：Proxy 的写入摊平逻辑、C++ 侧 `Schema` 的父子映射、段上的列读取与路径投影。
- **邻居**：`ArrayOfVector` 的维度锁定沿用 f11 的规则；动态字段 `$meta` 是另一条"额外列"的路，与结构子字段互不混用。

<figure class="wiki-viz" data-viz="milvus-struct-field-layout" data-kind="struct-layout" data-title="结构字段按子字段拆开的列布局：每个子字段独立成列，空值子字段仍占位"></figure>

## 数据结构长什么样

### StructArrayFieldSchema 的字段

`StructArrayFieldSchema` 有 `Name`、`FieldID`、`Nullable`、`ExternalField` 和一个 `Fields` 数组。子字段是 `FieldSchema`，但类型只能是 `Array` 或 `ArrayOfVector`。`ExternalField` 用于外部数据源映射：`externalStructParent` 按成员关系找到子字段所属的父结构，优先返回父的 `ExternalField`，否则返回父名。C++ 侧对应地建了 `struct_external_fields_` 与 `external_struct_parents_` 两张反向表。

`GetAllFieldSchemas` 是消费侧拿到完整字段集合的入口：它把普通 `Fields` 与结构子字段一起收进一个扁平列表，所以写入校验与索引任务都按这份扁平列表工作，不会在半路遇到一个"结构体列"。这也是为什么结构子字段在摊平前后都必须有独立 `field_id`——它们从建集那一刻起就是一等公民，而不是父字段的附属数据。

### 改名后的列名

`storedStructSubFieldName` 与 `ConcatStructFieldName` 都把 `structName` 与 `fieldName` 拼成 `structName[fieldName]`。这一形态贯穿写入、导入与查询：Proxy 的 `checkAndFlattenStructFieldData` 用 `storedStructSubFieldName` 给摊平后的 `FieldData` 命名，C++ 侧按同样的名字从 schema 里找 field id。列名不是可选项——改名后子字段的 `Name` 已经是带括号的形式，任何按原名查找的代码都会扑空。

| 层 | 名字形态 | 谁生成 | 谁消费 |
|---|---|---|---|
| 客户端/建集请求 | `name`（子字段原名） | SDK 构造 | `transformStructFieldNames` |
| schema 落库后 | `author[name]` | `transformStructFieldNames` | 写入摊平、导入、查询投影 |
| 摊平后的 FieldData | `author[name]` | `checkAndFlattenStructFieldData` | DataNode / QueryNode |
| C++ Schema 映射 | 按 field id + 父子表 | `Schema.cpp` | 段加载、路径读取 |

### 数组列的偏移段

结构子字段落盘后就是普通的 `Array` 列。C++ 侧 `ArrayValueStorage` 存一个 `ArrayOffset length`、一个 `bool is_null`、一块 `buffer` 和一个指向子列的 `Chunk` 指针；`ArrayValueView` 通过 `begin_`/`end_` 界定一行里的元素区间，`get_data_unchecked(index)` 按下标取元素。注释写得很清楚：sealed 段持有 `ColumnarArrayChunk`，growing 段每行持有一个指向批次 chunk 的 `ArrayValueView`；`ArrayValue` 只在 binlog 读写或段加载时作为 `FieldData<ArrayValue>` 的元素出现。也就是说，行偏移并不存在每个值里，而是由列式 chunk 的偏移段给出——这正是"空子字段不用特殊标记也能定位"的底层原因：一行有 0 个元素时 begin 与 end 相等，取数时直接得到空，不需要额外的 null marker。

### 可空子字段的占位

结构父字段的 `Nullable` 会传给每个子字段；子字段还可以有自己的 `Nullable` 与 `ElementNullable`。缺子列时 `fillOmittedStructSubFields` 调 `newNullStructSubFieldData` 生成一列，名字用 `structChildRawName`（子字段原名），并按父行有效位图补齐每个父行的元素数。写入摊平逻辑则先检查子字段有没有真实 payload（`subFieldHasData` 区分"protobuf 初始化了空 wrapper"和"真有数据"），再把有效位图规范化后写进摊平列。所以"空子字段"有两层：整列缺失（补齐）与某父行的数组为空（偏移段长度为 0）。

<figure class="wiki-viz" data-viz="milvus-struct-array-segments" data-kind="array-segments" data-title="组列的父行偏移段与子列数据段：偏移指向各子列同行位置"></figure>

## 怎么实现的

### 第一步：建集期判定子字段类型

RootCoord 的 `validateStructArrayFieldDataType` 遍历 `StructArrayFields`：空子字段数组直接拒；每个子字段的 `DataType` 只能是 `Array` 或 `ArrayOfVector`，否则报 "fields in StructArrayField can only be array or array of vector"；`ElementType` 必须是合法枚举且不是 `None`。这一步把结构字段的合法形状钉死，后面的组件可以假设子列都是数组列。

### 第二步：改名与去重

Proxy 的 `transformStructFieldNames` 把每个子字段的 `Name` 改成 `structName[fieldName]`（通过 `ConcatStructFieldName`）。改名发生在 `validateDuplicatedFieldName` 之前，所以不同结构的同名子字段不会互撞；而用户手写的 `author[name]` 会与改名后的子字段撞上，正好被去重检查抓到。改名后 schema 里已经没有"原名"子字段，写入与读取都按带括号的名字走。

### 第三步：C++ 侧建父子映射

`Schema.cpp` 遍历两份字段数组：普通字段走 `process_field`，结构字段先记下 `struct_field_ids_[child.name()]` 与外部字段映射，再对每个子字段调 `process_field`，并把子字段 id 追加到 `struct_field_children_[child.name()]`。父字段的 `Nullable` 被或进子字段。这三张表让 C++ 侧能回答两个问题：给定结构名有哪些子列，给定子字段属于哪个结构。

### 第四步：写入期校验元素数

`checkAndFlattenStructFieldData` 先建两张名字映射表（结构名 → schema、子字段名 → schema），再按结构名把请求里的 `StructArrayField` 归组。对每个子列，用 `newStructSubFieldRowCounter` 数出父行数；所有子列的父行数必须一致，否则报 "inconsistent array length in struct field"。接下来做逐行元素数校验：取第一个子列当参照，逐父行比对其余子列的元素数，不一致报 "inconsistent struct element count in struct field"。这里还处理了可空结构行的逻辑行号映射：若第一子列有 `ValidData`，先把它转成 `physicalToLogical`，报错里显示的是逻辑行号。

### 第五步：摊平成普通列

校验通过后，每个子字段被复制成一个新的 `FieldData`：`FieldName` 用 `storedStructSubFieldName`，`FieldId`、`Type`、`Field`、`IsDynamic` 原样保留，并把规范化后的 `ValidData` 同时写到源子列与副本上（两者共享 `Field` wrapper）。整个结构数组字段本身不进入 `insertMsg.FieldsData`——它已经完成使命。之后 `checkFieldsDataBySchema` 按摊平后的列做齐全性检查，缺的非空结构子列也会被抓到。

### 第六步：缺子列补齐

`fillOmittedStructSubFields` 在写入更早一步运行：对请求里没给的子字段，按父行有效位图数出每行的元素数，用 `newNullStructSubFieldData` 造一列空值数据。这样后面的摊平逻辑看到的是完整子列集合，不必在摊平过程中再补。`structChildRawName` 返回子字段原名（不带结构前缀），`newNullStructSubFieldData` 用它命名，随后摊平阶段再改成带前缀的名字——两步名字不同是有意的，因为补齐发生在改名之前。

### 第七步：读取按路径投影

查询写 `author[name] = 'Alice'` 时，表达式层按结构路径翻译成子列名，落到对应的 `Array` 列上做过滤。读整行时，按 `struct_field_children_` 找到所有子列，对第 i 个父行分别从各子列的偏移段取出元素，再按路径组装成嵌套对象。代价在列定位：每个子列都要单独定位到第 i 行的偏移区间；计算本身只是把取出的值塞回对象字段。这也是为什么结构过滤的代价主要在"找到哪几列、各自哪段"，而不是在比较谓词。

### 第八步：外部字段的父归属

导入场景下，结构父字段可能带 `ExternalField` 指向外部数据源的列名。`externalStructParent` 用 schema 成员关系判断某子字段属于哪个父，返回父的 `ExternalField` 或父名；`validateUniqueExternalFieldOwners` 保证一个外部列最多被一个用户字段引用。这把外部列到结构子列的映射收敛到 schema 层，不让导入路径自己解析列名。

## 一次操作里数据怎么变

一条记录：`author` 结构有 `name`（单元素字符串数组）、`tags`（三元素字符串数组）、`embeddings`（三元素向量数组）。写入时 `name` 子列缺失，其余两列给出。

| 步 | 位置 | `author[name]` | `author[tags]` | `author[embeddings]` |
|---|---|---|---|---|
| 0 | 建集 | 子字段 `name` 改名落库 | 子字段 `tags` 改名落库 | 子字段 `embeddings` 改名落库 |
| 1 | C++ Schema | id 进 `struct_field_children_["author"]` | 同左 | 同左 |
| 2 | 写入补齐 | `fillOmittedStructSubFields` 造空列 | 原样 | 原样 |
| 3 | 元素数校验 | 父行 1 个元素（空值占位） | 父行 3 个元素 | 父行 3 个元素 |
| 4 | 摊平 | 成为普通 `Array` 列 | 成为普通 `Array` 列 | 成为 `ArrayOfVector` 列 |
| 5 | 段读取 | 偏移段 begin=end，取到空 | 偏移段覆盖 3 个元素 | 偏移段覆盖 3 个向量 |
| 6 | 按路径重组 | `author.name` = null | `author.tags` = [3 项] | `author.embeddings` = [3 向量] |

这张表要读出的是"空子字段不用特殊标记"：第 2 步补齐的空列在第 5 步只是偏移段长度为 0，读取时自然得到空数组或 null，不需要在每个父行里额外存一个"这个子字段为空"的位。有效位图（`ValidData`）处理的是"整行是否可空"，偏移段处理的是"这一行有几个元素"，两者正交。

再看一次跨行的情形，能看清校验到底比的是什么。一个结构有 `name`、`tags`、`embeddings` 三个子列：第 0 行三者各有 1 个元素、第 1 行三者各有 2 个元素——这两行都合法，因为"每行几个元素"本来就可以不同；但如果第 2 行 `name` 有 1 个、`tags` 有 2 个，`checkAndFlattenStructFieldData` 用第一个子列当参照逐行比对，就会触发 `inconsistent struct element count in struct field`。注意它比的是**同一父行内不同子列的元素数**，不是同一个子列跨行的变化。这个例子也解释了为什么"组列"这个概念只在校验期有意义：校验一过，三列就各走各的偏移序列，谁也不再记得自己属于同一个父结构。

摊平之后，`insertMsg.FieldsData` 里字段数从"一个结构 + 若干普通列"变成"三个普通数组列 + 若干普通列"。`checkFieldsDataBySchema` 按这个扁平列表核对齐全性，若建集时某子字段是非空且无缺省值，而客户端又整列没给，就会在这里以普通缺字段的形式报错——它已经不知道这一列来自结构，错误文案里也只有子列名 `author[name]`。这是"写入路径认识扁平列"的直接体现。

<figure class="wiki-viz" data-viz="milvus-struct-path-seq" data-kind="sequence-diagram" data-title="按结构路径查询时跨子列取数的往返：先定位子列再读整行、最后抽路径"></figure>

## 关键取舍

### 取舍一：拆列存 vs 整列存结构体

把每个子字段拆成独立列，换来的是列存能直接对子列做过滤、投影与压缩；代价是读整个对象要跨多列定位，写整个对象要摊平多列。Milvus 选拆列，因为向量检索的过滤条件通常只命中少数几个子字段，按列读能少扫大量无关数据。

### 取舍二：改名 `structName[fieldName]` vs 嵌套命名空间

`transformStructFieldNames` 用字符串拼接做命名空间，而不是引入真正的嵌套 schema 树。好处是下游所有按列名索引的代码无需改动；坏处是列名必须唯一，用户手写一个带括号的名字就会撞——去重检查必须排在改名之后，这个顺序本身就是设计的代价。

### 取舍三：写入期摊平 vs 存储层理解结构

`checkAndFlattenStructFieldData` 在 Proxy 就把结构拆成普通列，让 DataNode 与 QueryNode 完全不认识结构体。这把复杂度集中在入口一层，好处是存储与查询路径保持简单；代价是任何绕过 Proxy 的写入路径（比如某些导入场景）必须自己完成等价的摊平，否则结构数据到不了段里。

## 边界与常见误解

**误解一：以为存储层有一列叫 `author`。** 没有。只有 `author[name]`、`author[tags]` 等子列；结构语义保存在 schema 的父子映射表里。

**误解二：以为同一父行的子字段长度可以不同。** 不行。`checkAndFlattenStructFieldData` 逐父行比对所有子列的元素数，第 i 行 `name` 有 1 个而 `tags` 有 3 个会报 `inconsistent struct element count`；但同一个子列在不同父行可以有不同长度（第 0 行 1 个、第 1 行 2 个是合法的）。

**误解三：以为子字段可以是普通标量。** 不可以。`validateStructArrayFieldDataType` 只放行 `Array` 与 `ArrayOfVector`，单个值也要写成单元素数组。

**误解四：以为 `transformStructFieldNames` 排在去重之前是 bug。** 恰恰相反，先改名再去重才能让不同结构里的同名子字段不冲突；代价是用户手写的 `author[name]` 会被当成撞名。

**误解五：以为空子字段要在每行存一个标记。** 不需要。C++ 侧 `ArrayValueView` 用 begin/end 界定元素区间，长度为 0 就是空；整行可空性另由 `ValidData` 表达。

**误解七：以为结构字段的 `Nullable` 与普通字段的 `Nullable` 完全一样。** 父结构的 `Nullable` 会被 C++ Schema 用 `field.set_nullable(field.nullable() || child.nullable())` 或进每个子字段，所以父可空等价于所有子列可空；但子字段自己还能设 `ElementNullable`，那是数组元素层的可空性，与"这一行有没有值"是两件事。两层可空性叠加时，读取要同时看行有效位图与元素有效位图。

**误解八：以为摊平只是换个名字。** 摊平还要规范化 `ValidData`（先 `SetFieldDataValidData` 再复制给副本），并让副本与源子列共享同一个 `Field` wrapper；任何一步漏掉，下游要么读到错位的可空性，要么读到丢失的 payload。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/rootcoord/util.go` | `validateStructArrayFieldDataType` | 建集期限制子字段只能是数组/向量数组 |
| `internal/proxy/ddl/util_ddl.go` | `transformStructFieldNames` | 子字段改名为 `structName[fieldName]` |
| `internal/proxy/util.go` | `storedStructSubFieldName` | 摊平列的新名字生成 |
| `internal/proxy/dml/util_dml.go` | `checkAndFlattenStructFieldData` | 子列元素数校验与摊平 |
| `internal/proxy/dml/struct_subfield_fill.go` | `fillOmittedStructSubFields` | 缺子列补齐 |
| `internal/proxy/dml/struct_subfield_fill.go` | `newNullStructSubFieldData` | 生成空值子列 |
| `internal/core/src/common/Schema.cpp` | `struct_field_children_` | 结构名到子字段 id 列表的映射 |
| `internal/core/src/common/ArrayValue.h` | `ArrayValueView` | 按偏移段读取一行数组元素 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：`StructArrayFieldSchema`、`ArrayValue` 与摊平逻辑的出处。
- [Milvus 文档：Array & Struct](https://milvus.io/docs/array.md)：结构体数组的用户侧声明方式与限制。
- [Milvus 文档：Schema](https://milvus.io/docs/schema.md)：字段类型与结构字段在集合模式中的位置。

## 与主核 / AI 的关系

主核的多模态列也面对"一个对象含多个属性"的问题，但用固定的列族与显式类型描述，而不是把嵌套对象改写成带括号的列名。对照这一页，五条工程启示：

1. **嵌套数据进列存必然要拆。** 让 agent 设计存储结构时，如果目标是列式扫描，应从一开始就按属性拆列，而不是先存嵌套对象再在查询时展开。

2. **命名空间可以用编码换兼容。** `structName[fieldName]` 是低成本的命名空间方案，前提是去重顺序正确。给 agent 写改名逻辑时，要明确"改名后再查重"这个顺序，否则同名子字段会被误判。

3. **复杂度要集中在一层。** 摊平放在 Proxy，让存储与查询路径保持简单。让 agent 设计流水线时，选一个入口做格式转换，比在每层都兼容多种格式更省事。

4. **空值是两层语义。** 整行可空（`ValidData`）与数组元素数为 0（偏移段）是正交的；把两者混成一个"null"会让很多校验失去精度。

5. **路径查询的代价在定位不在计算。** 按 `author[name]` 过滤要先找到列、再定位行偏移；让 agent 设计嵌套查询时，应当把"列定位"当成主要成本来优化，而不是只盯着谓词计算。
