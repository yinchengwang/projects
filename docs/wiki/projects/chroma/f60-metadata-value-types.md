---
project: chroma
feature: metadata-value-types
title: MetadataValue 元数据值类型：枚举变体与按类型比较的过滤
page_type: feature
schema_version: 2
refs:
  - path: rust/types/src/metadata.rs
    symbols: [MetadataValue, MetadataValueType, Metadata, MetadataComparison, PrimitiveOperator, logical_size_of_metadata]
  - path: rust/segment/src/sqlite_metadata.rs
    symbols: [EmbeddingMetadata, create_union_subquery_for_int_float_ops, MetadataExpression]
  - path: rust/segment/src/blockfile_metadata.rs
    symbols: [MetadataSegmentWriter, set_metadata]
  - path: rust/types/src/collection_schema.rs
    symbols: [FilterValidationError, IndexingDisabled]
  - path: rust/types/src/data_record.rs
    symbols: [DataRecord, metadata]
---

# MetadataValue 元数据值类型：枚举变体与按类型比较的过滤

## 先讲个场景

用户给一条文档挂元数据：`{"year": 2024, "rating": 4.5, "published": true, "title": "hello", "tags": ["a","b"]}`，然后想查出 `year > 2020 且 published = true` 的记录。看起来只是两个条件，但在 chroma 里每个值都要先变成一个明确的 `MetadataValue` 变体——`Int(2024)`、`Float(4.5)`、`Bool(true)`、`Str("hello")`、`StringArray([...])`。过滤时比较的是同类型的列：整数走整数列，字符串走字符串列。把数字写成字符串 `"2024"` 会落到 `Str` 变体，存进字符串列，数值比较 `year > 2020` 在这列上根本命中不了——这就是"类型写错就查不到"的根源。

这一页讲清楚 `MetadataValue` 的九个变体、类型标签 `MetadataValueType`、它们在 SQLite 元数据段与 blockfile 元数据段里各存到哪、过滤表达式怎么按变体选列、以及为什么跨 Int/Float 的数值比较要走一段 union 子查询。理解这条链之后，"为什么把数字写成字符串会导致过滤查不到"就不再是经验之谈，而是从类型到存储列的必然结果。

元数据的覆盖面和想象中不一样。它不只是用户挂的自定义字段：`CHROMA_DOCUMENT_KEY = "#document"` 这类特殊键也走同一套 Metadata 表示；`DataRecord` 里带的是 `Option<Metadata>`，写入时由 blockfile 的 Arrow 编码把元数据转成 protobuf 字节；SQLite 元数据段里每个值按类型落到 `EmbeddingMetadata` 的不同列。整条链上类型信息一次都不丢，丢一次就会查错列。

## 一句话职责

`MetadataValue` 把元数据值收敛到九个带类型的变体（Bool/Int/Float/Str/SparseVector 及四个数组变体），`MetadataValueType` 是对应的类型标签；写入按变体分列/分构建器，过滤按变体选比较列。类型写错就会落到错误的列而查不到——这不是疏忽，而是类型信息贯穿选列全过程的直接结果。

## 机制是什么

### 九个变体与类型标签

`rust/types/src/metadata.rs` 里 `MetadataValue` 是 `#[serde(untagged)]` 枚举，九个变体：`Bool(bool)`、`Int(i64)`、`Float(f64)`、`Str(String)`、`SparseVector(SparseVector)`、`BoolArray(Vec<bool>)`、`IntArray(Vec<i64>)`、`FloatArray(Vec<f64>)`、`StringArray(Vec<String>)`。`#[serde(untagged)]` 意味着 JSON 里不带类型标签，靠值的 JSON 类型自动判别——数字落 Int 或 Float，字符串落 Str，数组落对应数组变体。

`MetadataValueType` 是 `#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]` 的枚举，九个变体与值一一对应。`MetadataValue::value_type()` 做映射，`From<&MetadataValue> for MetadataValueType` 也是转调它。这个标签用在 Schema 的索引配置里（`ValueTypes.int`、`ValueTypes.float` 等槽），也用在 `FilterValidationError::IndexingDisabled` 里告诉用户哪个 key 的哪个类型没开索引。

### Python 侧的类型推断顺序

`FromPyObject` 实现里，Python 值按严格顺序尝试：`bool` → `i64` → `f64` → `String` → `SparseVector` → `PyList`。注意 bool 排在最前，因为 Python 里 `bool` 是 `int` 的子类，不先判就会把 `True` 当成整数 1。列表分支里先拒绝空列表，再依次尝试整表转成 `Vec<bool>`/`Vec<i64>`/`Vec<f64>`/`Vec<String>`——mixed 列表如 `[1, 2.5, 3]` 能整体转成 `Vec<f64>`，因此被推断成 `FloatArray`。都不匹配就报 `PyTypeError`。这段顺序就是"类型从哪来"的第一手答案。

### 按类型落列：SQLite 元数据段

`rust/segment/src/sqlite_metadata.rs` 里 `EmbeddingMetadata` 表按类型分列：`BoolValue`、`IntValue`、`FloatValue`、`StringValue`，`EmbeddingMetadataArray` 表也有对应的 `*Value` 列。写入时 `MetadataExpression::eval` 根据比较值选列：`Bool` 选 `BoolValue`，`Int` 选 `IntValue`，`Float` 选 `FloatValue`，`Str` 选 `StringValue`；`SparseVector` 直接 `unimplemented!`，数组值做 primitive 比较也 `unimplemented!`。也就是说，SQLite 路径的标量过滤只支持四种标量类型，数组与稀疏向量各有单独的比较路径（Set/ArrayContains）。

<figure class="wiki-viz" data-viz="chroma-metadata-cache" data-kind="cache-hierarchy" data-title="MetadataValue 在缓存层级间的搬运"></figure>

## 数据结构长什么样

### Metadata 与它的容器形态

`pub type Metadata = HashMap<String, MetadataValue>`——一个键映射一个带类型的值。`DeletedMetadata = HashSet<String>` 记录被删的键。`logical_size_of_metadata` 按变体估算占用：键长加值大小，Bool/Int/Float 用 `size_of_val`，Str 用字符串字节长度，SparseVector 用 indices/values 切片大小，数组变体用切片或逐元素长度求和。这个估算用在执行器的 work 估算里（`segment/src/types.rs`、`types/src/execution/operator.rs`），决定批处理规模——不同类型的值大小差异直接进了调度算式。

### 过滤表达式的形状

`MetadataComparison` 有三个变体：`Primitive(PrimitiveOperator, MetadataValue)`、`Set(SetOperator, MetadataSetValue)`、`ArrayContains(ContainsOperator, MetadataValue)`。`PrimitiveOperator` 六种：`Equal`、`NotEqual`、`GreaterThan`、`GreaterThanOrEqual`、`LessThan`、`LessThanOrEqual`。`MetadataSetValue` 只支持 Bool/Int/Float/Str 四种集合。注意 `ArrayContains` 的第二参数是标量值——它检查数组字段是否包含某个标量，而不是数组对数组比较。这正好对应前面的"数组做 primitive 比较不支持，但可以用 contains"。

### 跨进程表示：protobuf 转换

`From<Metadata> for chroma_proto::UpdateMetadata` 把每个变体转成 protobuf 的 `UpdateMetadataValue`；反向 `TryFrom<chroma_proto::UpdateMetadata> for Metadata` 逐个解析，任一条失败就报 `MetadataValueConversionError::InvalidValue`。在 blockfile 元数据段的 Arrow 编码里，元数据被 `encode_to_vec()` 压成字节存进 `BinaryBuilder`（`data_record_value.rs`），读取时 `UpdateMetadata::decode` 再解回来。所以同一份元数据在目录/日志里是 JSON（untagged），在 blockfile 里是 protobuf 字节，在内存里是枚举——三种表示，类型标签全程保留。

### 顺序与相等性

`MetadataValue` 实现了 `Eq` 与 `Ord`（`#[allow(clippy::derive_ord_xor_partial_ord)]`）。跨类型比较按变体位置定义全序：`Bool < Int < Float < Str < SparseVector < BoolArray < IntArray < FloatArray < StringArray`，同类型再比具体值（Float 用 `total_cmp`）。这让 `MetadataValue` 能当 `BTreeMap` 的键——比如 blockfile 的字符串索引里把值本身作为排序键。这也是"类型写错就查不到"的另一面：字符串 `"2024"` 与整数 `2024` 在序里位于不同区段，不可能相等。

### 标量值与数组值的两张表

`SqliteMetadataWriter` 的 `split_metadata` 把一个 `UpdateMetadata` 拆成三份：`scalars`（标量 + `None` 条目，进 `embedding_metadata` 表）、`arrays`（只含数组值，进 `embedding_metadata_array` 表）、`deleted_keys`（置为 `None` 的键，两张表都要删）。这里有个容易看漏的一致性动作：一个键从标量改成数组时，代码往 scalars 里塞一条 `UpdateMetadataValue::None` 把它从标量表先删掉；反过来从数组改成标量时也把数组表的同名键删掉。类型变了就换表，绝不允许同一个键在两张表里同时存在——这与 `MetadataValue` 的变体身份是同一条纪律的两种表现。

`ensure_schema_for_update_value` 则在写入前用 `MetadataValue::try_from(value).value_type()` 调 `schema_mut.ensure_key_from_metadata(key, type)`：新键第一次写入时按值的类型自动在 Schema 里登记索引槽。也就是说，类型不仅决定写哪张表，还反过来决定 Schema 给这个键开哪个类型的索引——类型是贯穿写入与建索引的同一个量。

### protobuf 比较算子的不对称

`PrimitiveOperator` 的 protobuf 转换是不对称的。`TryFrom<GenericComparator>` 只认 `Eq` 与 `Ne`，遇到 `ArrayContains`/`ArrayNotContains` 会报错并提示不能转成 primitive；`From<NumberComparator>` 则覆盖 `Gt`/`Gte`/`Lt`/`Lte` 四个数值比较。反方向 `TryFrom<PrimitiveOperator>` 只把 `Equal`/`NotEqual` 转回 `GenericComparator`，大于小于这类算子转回去会报 `WhereConversionError`。这套不对称说明：等值比较是通用比较器，范围比较是数值专用比较器，数组包含又是第三条通道——过滤算子自己也按类型分层，跟值的类型分槽是配套的。

## 怎么实现的

### Int/Float 的数值比较为什么要 union

SQLite 路径里 `create_union_subquery_for_int_float_ops` 是关键。写入时一个整数 42 存在 `IntValue` 列，但用户可能传浮点比较值 `42.0`；反过来浮点值 4.5 存 `FloatValue`，用户可能传整数 `4`。为了让数值比较跨 Int/Float 生效，这个函数把值同时转成两路：Int 值 i 变成 `(i, i as f64)`，Float 值 f 变成 `(f as i64, f)`，然后构造两个子查询——一个查 `IntValue`、一个查 `FloatValue`，用 `UNION DISTINCT` 合并。这是"过滤条件按类型比较"的一个受控例外：只有数值类型之间允许跨类型比较，字符串与数字之间绝不打通。

<figure class="wiki-viz" data-viz="chroma-metadata-sequence" data-kind="sequence-diagram" data-title="MetadataValue 的跨组件时序"></figure>

### 写入端按变体选构建器

`rust/segment/src/blockfile_metadata.rs` 的 `MetadataSegmentWriter::set_metadata` 按 `MetadataValue` 变体分发：`Str` 写 `string_metadata_index_writer`，`Int` 写 `u32_metadata_index_writer`（`v as u32`），`Float` 写 `f32_metadata_index_writer`，`Bool` 写 `bool_metadata_index_writer`。索引没初始化就 `panic!("Invariant violation...")`——说明元数据段的 writer 必须与 Schema 声明的索引类型一致。Schema 说这个字段是 int 并开了索引，段 writer 就准备好整数索引；用户却写进一个 Str 值，就会走字符串 writer 或违反不变式——类型一致性是写入时就检查的，不是查询时才补救。

### 类型过滤在 Schema 上的前置校验

Schema 侧 `FilterValidationError::IndexingDisabled { key, value_type }` 明确告诉用户：某个 key 的某个 `MetadataValueType` 没开索引，过滤不可用。`Schema::is_metadata_where_indexing_enabled` 在处理 `Where::Metadata` 时，先从比较值算出 `value_type`（三种 `MetadataComparison` 变体各有取值方式），再调 `is_metadata_type_index_enabled(key, value_type)`；返回 false 就报 `IndexingDisabled`。这意味着"能不能过滤"分两层：先要有对应类型的索引（Schema 决定），再要有匹配的变体（值本身决定）。把数字写成字符串，即便字符串索引开着，也会去字符串列查 `year > 2020`——字符串列上的大于比较按字典序，结果和数值序完全不同，查不到或查错都在意料之中。

### 从 Python 到磁盘的完整类型链

把类型的一生串起来：Python `2024`（int）→ `FromPyObject` 判成 `MetadataValue::Int(2024)` → `value_type()` 返回 `MetadataValueType::Int` → 写 SQLite 时选 `IntValue` 列（blockfile 路径则选 `u32_metadata_index_writer`）→ 查询 `year > 2020` 经 `create_union_subquery_for_int_float_ops` 同时查整数列与浮点列 → 命中返回 offset_id。任何一步把类型换成 `Str("2024")`，第二步就走 string 分支，第三步写进 `StringValue` 列，第四步的字符串比较不会去整数列找——链断了，结果自然为空。

<figure class="wiki-viz" data-viz="chroma-metadata-space" data-kind="space-scale" data-title="MetadataValue 的空间占用对比"></figure>

## 一次操作里数据怎么变

以"写入一条带 year=2024（整数）的记录，再查询 year>2020"为例：

1. **类型判定**：Python 端传入 `{"year": 2024}`，`FromPyObject` 先试 bool 失败，再试 i64 成功 → `MetadataValue::Int(2024)`。
2. **Schema 校验**：查 `Schema` 里 year 这个 key 的 `ValueTypes.int` 槽是否开启了 `int_inverted_index`；没开就在过滤时报 `IndexingDisabled`。
3. **写入落列**：SQLite 路径把 2024 写进 `EmbeddingMetadata.IntValue` 列；blockfile 路径把它交给 `u32_metadata_index_writer` 建整数索引。
4. **查询构造**：`where` 子句解析成 `MetadataComparison::Primitive(GreaterThan, Int(2020))`，`MetadataExpression::eval` 识别到 Int 类型。
5. **数值 union**：`create_union_subquery_for_int_float_ops` 把 2020 转成 `(2020i64, 2020.0f64)`，构造"整数列 > 2020"与"浮点列 > 2020.0"两个子查询，`UNION DISTINCT` 合并出命中 offset_id。
6. **结果回读**：记录段按 offset_id 取 `DataRecord`，元数据从 protobuf 字节解回 `MetadataValue::Int(2024)`。

第 2 步与第 5 步是同一条类型链的两端：入口把 Python 值判成变体，查询把 where 值也判成变体，两端靠 `value_type()` 对齐到同一列。中间任何一步的类型漂移都会让两端指向不同列。这也是为什么 Schema 要在第一次写入时通过 `ensure_key_from_metadata` 把键的类型登记下来——它相当于给每个键钉了一个"这一列是什么类型"的锚，后续写入与过滤都按这个锚走。

空列表被拒的决定也发生在第 1 步：Python 侧 `PyList` 分支先检查 `list.is_empty()`，空表直接返回 `PyValueError`。这不是随意限制——空数组无法推断元素类型，落不到四个数组变体中的任何一个，强行存下就会让后续 `ArrayContains` 的比较无类型可依。同样地，混类型列表 `[1, "a"]` 在四个 `Vec<T>` 里都提取失败，报 `PyTypeError`，从源头上杜绝"一个数组里混着两种 MetadataValueType"。

如果第 1 步用户写的是 `"2024"`（字符串）：`FromPyObject` 走 `String` 分支 → `MetadataValue::Str("2024")` → 写进 `StringValue` 列 → 查询 `year > 2020` 虽然仍是 Int 比较值，只会去整数/浮点列查，字符串列里的 "2024" 完全不参与比较 → 结果为空。这不是 bug，而是类型系统的直接后果。

再看数组：写 `tags: ["a","b"]` 得到 `StringArray`，primitive 比较会 `unimplemented!`，但 `ArrayContains(Contains, Str("a"))` 走数组包含路径——第二参数是标量，不是数组。这段设计说明"数组值"和"集合过滤"是两条独立通道，别把 `tags = ["a","b"]` 这样的 primitive 相等比较当成能用。

整个流程有个值得点明的的顺序依赖：Schema 登记（第 2 步）必须发生在写入（第 3 步）之前，否则段 writer 不知道该为这个键准备哪种索引构建器；而查询（第 4、5 步）又依赖写入时落下的列。三步串行，缺一步后面的类型对齐就无从谈起。这也是为什么 `ensure_schema_for_update_value` 被放在写元数据的事务内部——把"登记类型"和"按类型写列"绑在同一个原子操作里，不会出现登记了 Int 却写进 Str 列的中间状态。

## 关键取舍

**untagged 枚举 + 严格推断顺序。** JSON 不带类型标签，靠值的形态自动判别；Python 侧用 bool→int→float→str 的顺序避免 bool 被当整数。代价是"合法但类型不同"的输入会静默落到另一个变体——这正是数字写成字符串查不到的根因。

**跨 Int/Float 比较用 union 而非强转。** 不把整数强行转浮点（会丢大整数精度），而是两列各查一次再合并。代价是两条子查询，收益是数值类型间比较正确。字符串与数值之间不打通，保持类型边界清晰。

**数组与标量分路径。** 数组做 primitive 比较直接 `unimplemented!`，但提供 Set 与 ArrayContains 两条专用路径。表达力受限，但避免了"数组等于标量"这种语义模糊的比较。

**全序让值可作键。** `Ord` 按变体位置排序，让 `MetadataValue` 能进 BTreeMap；代价是跨类型比较按声明顺序而非数值大小——这正提醒调用方必须先对齐类型再比较。

## 边界与常见误解

- **误解：把数字写成字符串只是显示不同，过滤照常。** 不。`Int(2024)` 与 `Str("2024")` 是两个变体，写进不同列，数值比较只看整数/浮点列——字符串值完全不参与。
- **误解：Int 与 Float 字段不能互相比较。** 不。`create_union_subquery_for_int_float_ops` 让数值比较同时查两列；这是唯一打通的类型对，Bool/Str 不与数值互通。
- **误解：数组字段可以用等于号比较。** 不。`MetadataComparison::Primitive` 遇到数组值会 `unimplemented!`；数组要用 `MetadataSetValue` 或 `ArrayContains`（第二参数是标量）。
- **误解：MetadataValue 的 JSON 形态带类型标签。** 不。`#[serde(untagged)]` 让它在 JSON 里就是裸标量/字符串/数组，类型由值的形态推断。
- **误解：SparseVector 元数据能做普通过滤。** 不。SQLite 路径里 `MetadataValue::SparseVector(_)` 在 primitive 比较里直接 `unimplemented!`；它是稀疏向量载荷，不走标量过滤列。
- **误解：空列表可以存成元数据。** 不。`FromPyObject` 明确拒绝空 PyList，报 "Empty lists are not allowed as metadata values"。
- **误解：元数据的类型只影响写入，过滤时会按值内容自动判别。** 不。过滤表达式里的比较值本身也是 `MetadataValue`，`eval` 按它的变体选列；值内容相同但变体不同，走的列就不同——类型不是"顺带信息"，而是选列的唯一依据。
- **误解：`PrimitiveOperator` 的 protobuf 形态能完整往返。** 不。`GenericComparator` 只承载 `Equal`/`NotEqual`，`NumberComparator` 才承载四个范围算子；把 `GreaterThan` 转回 `GenericComparator` 会报 `WhereConversionError`，范围过滤走的是另一套 wire 表示。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/types/src/metadata.rs` | `MetadataValue`、`MetadataValueType`、`MetadataComparison`、`logical_size_of_metadata` | 九个变体、类型标签、过滤表达式与空间估算 |
| `rust/segment/src/sqlite_metadata.rs` | `EmbeddingMetadata`、`create_union_subquery_for_int_float_ops` | 按变体选列与数值 union 比较 |
| `rust/segment/src/blockfile_metadata.rs` | `MetadataSegmentWriter::set_metadata` | 按变体选写入构建器 |
| `rust/types/src/collection_schema.rs` | `FilterValidationError`、`is_metadata_where_indexing_enabled` | 过滤前的类型索引校验 |
| `rust/types/src/data_record.rs` | `DataRecord::metadata` | 记录里的元数据存储位置 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)
- [serde untagged enum 文档](https://serde.rs/enum-representations.html)

## 与主核 / AI 的关系

与主核的类型化列类似：`MetadataValue` 的九个变体相当于九种列类型，过滤必须按列类型比较；区别在于 chroma 把值本身做成带类型的枚举（而非 schema 单独描述列类型），类型信息随值一路传到 blockfile 字节与 protobuf，所以"数字写成字符串"这种错误在写入时就改变了值的身份，而不是仅仅改了显示格式。
