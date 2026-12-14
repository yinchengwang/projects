---
project: tantivy
feature: schema-document-contract
title: Schema 与 Document 的强类型契约：先声明再写入
page_type: feature
schema_version: 2
refs:
  - path: src/schema/schema.rs
    symbols: [SchemaBuilder, Schema, add_field, build, InnerSchema, add_text_field, get_field]
  - path: src/schema/field.rs
    symbols: [Field, from_field_id, field_id]
  - path: src/schema/field_entry.rs
    symbols: [FieldEntry, is_indexed, is_fast, has_fieldnorms, is_stored]
  - path: src/schema/field_type.rs
    symbols: [FieldType, value_type, index_record_option, is_indexed, is_fast, has_fieldnorms, value_from_json]
  - path: src/schema/flags.rs
    symbols: [STORED, INDEXED, FAST, COERCE, SchemaFlagList]
  - path: src/schema/text_options.rs
    symbols: [TextFieldIndexing, TextOptions, STRING, TEXT, set_indexing_options, set_tokenizer]
  - path: src/schema/document/default_document.rs
    symbols: [add_field_value, parse_json, from_json_object, convert_named_doc]
  - path: src/index/inverted_index_plugin.rs
    symbols: [index_document, make_schema_error, per_field_text_analyzers]
---

# Schema 与 Document 的强类型契约：先声明再写入

## 先讲个场景

你第一次用 tantivy 建索引，照着文档写下这样几行：拿 `Schema::builder()` 起一个构造器，用一个 `add_text_field("title", TEXT)` 声明标题字段，又用一个 `add_u64_field("num_stars", INDEXED)` 声明数值字段，然后 `build()` 交给 `Index::create_in_ram`。接着你从 JSON 里读数据，把 `{"title":"hello","num_stars":"five"}` 交给 `TantivyDocument::parse_json`，却得到一个 `DocParsingError::ValueError`——错误信息说字段 `num_stars` 期望 `a u64`，却拿到了字符串 `"five"`。

你把 `"five"` 改成 `5`，这次解析过了，但搜索 `title:hello` 有结果，按 `num_stars` 做聚合却报 `Field 'num_stars' is not a fast field`。你回头看声明，才发现 `INDEXED` 只让字段可搜，没有让它成为 fast field；要排序、聚合还得在选项里加 `FAST`。两个问题一个出在「值的类型和声明不符」，一个出在「用法超出了声明时打开的功能」——它们看起来是两件事，其实是同一条契约的两面。

这一页讲的就是这条契约：tantivy 把每个字段的类型与能力（是否进倒排、是否存原文、是否列存、是否带 fieldnorm）全部压缩进一个 `FieldEntry`，在 `Schema::build()` 时定死；之后所有文档写入、查询、聚合都必须顺着这份声明走。写错类型会在入库前被拒，用错能力会在查询期被拒——而「字段一旦建好就不能删」这条硬规则，让「先想清楚 schema」从建议变成了必须。

## 一句话职责

`SchemaBuilder` 用 `add_field` 把每个 `FieldEntry` 按声明顺序编号成 `Field(u32)`，`build()` 把字段表与名字映射封进 `Arc<InnerSchema>` 成为不可变的 `Schema`；`Document` 只持有 `Field` 与值的地址，写入时由 `inverted_index_plugin::index_document` 按 `FieldEntry.field_type()` 分派——类型不符就抛 `SchemaError`，未打开的能力就跳过对应的写入器。这是一份「编译期不查、运行期在入口查」的强类型契约。

## 机制是什么

### 它解决什么

**第一，把「一个字段有几种用法」显式化。** 同一个 text 字段可以同时进倒排（可搜）、进 docstore（可回显原文）、进 fast field（可聚合排序），但这三路互不等价。`FieldType::is_indexed()`、`is_stored()`、`is_fast()` 三个判定各自独立，开发者用 `TextOptions` / `NumericOptions` 的 `set_indexing_options`、`set_stored`、`set_fast` 分别打开。tantivy 的文档注释写得很直白：「You need to specify in advance, whether a field is indexed or not, stored or not, and RAM-based or not」——先声明，再写入。字段的编号、值类型、三路写入器的行为，全部在这一刻确定下来。

<figure class="wiki-viz" data-viz="tantivy-schema-document-contract-flags" data-kind="struct-layout" data-title="FieldType 里 stored、indexed、fast 三个开关各自的归属与读取点"></figure>

**第二，把字段名压成紧凑整数。** `Field` 本质是 `Field(u32)`，`SchemaBuilder::add_field` 用 `self.fields.len() as u32` 当编号。文档里的每个字段值只存这个 `u32` 加一个值地址，不存原始字段名字符串；term 的编码也以 `Field` 为前缀。这是后面所有紧凑存储（128 文档块位打包、一字节 fieldnorm）的前提——字段名这种长字符串不能出现在每条 posting 里。

**第三，把类型错误挡在写盘之前。** `TantivyDocument::parse_json` 先把 JSON 字段名映射成 `Field`，再调 `field_type.value_from_json`。值类型不符时返回 `ValueParsingError::TypeError`，包装成 `DocParsingError::ValueError(field_name, e)`；即使绕过 JSON、直接 `doc!(field => value)` 构造，`index_document` 也会在写 posting 前用 `value.as_u64().ok_or_else(make_schema_error)` 之类的检查兜底，错误信息是 `Expected a U64 for field "xxx"` 这样的 `SchemaError`。

### 它为什么值得单独讲

这三点合起来解释了一个常见困惑：为什么 tantivy 不像动态 schema 的数据库那样「写入时自动猜类型」？因为一旦允许猜，`Field(u32)` 的紧凑编号就失去了稳定含义——同一个编号在不同文档里可能指向不同值类型，倒排里的 term 编码就没法统一。强类型契约是紧凑编码的前提，而不是附加限制。

### 它不解决什么

- **不帮你迁移 schema。** `Schema` 的文档注释明确写着「It is for the moment impossible to remove fields」，字段只能加不能删。要改一个字段的类型或索引方式只能重建索引。
- **不保证跨版本一致。** 字段名与 `Field` 编号的绑定存在 `meta.json` 里，换一个 schema 打开旧索引会报 `An index exists but the schema does not match.`；但 schema 没有版本号，什么时候能在线演进、什么时候必须整库重写靠人判断。
- **不在编译期检查值和字段是否匹配。** `doc!` 宏与 `add_field_value` 接受任意 `Field` 与值，类型检查全部发生在运行期；编译期能帮的只有 Rust 自己的类型系统（`add_u64` 要求 `u64` 参数）。
- **不为每个字段单独存 tokenizer 定义。** `TextFieldIndexing` 只记 tokenizer 的名字字符串，真正的 tokenizer 要由 `TokenizerManager` 按名字注册；换机器打开索引时若没注册同名 tokenizer，查询会失败。

### 上下游是谁

- **上游**：`Schema::builder()` 产出的 `SchemaBuilder`，以及 `TEXT`、`STRING`、`STORED`、`INDEXED`、`FAST`、`COERCE` 这些常量组合。`FieldEntry::new_text` / `new_u64` 等构造函数把选项塞进对应的 `FieldType` 变体。
- **下游**：`Index::create_in_ram(schema)` 或 `Index::create(dir, schema, settings)` 把 schema 写进 `meta.json`；`SegmentWriter::add_document` 依次调 `inverted_index.index_document`、`fast_fields.index_document`、`store_writer.store`，三路都读同一份 `FieldEntry` 决定写不写、怎么写。
- **邻居**：`QueryParser::for_index(&index, default_fields)` 按 schema 解析查询；`ExistQuery`、聚合的 `check fast field`、排序键的 `sort_by_static_fast_value` 都在查询期二次校验字段能力，报 `FieldNotFound` 或 `Field '{}' is not a fast field`。

## 数据结构长什么样

### Schema 是字段表 + 名字映射的只读壳

`Schema` 是 `Schema(Arc<InnerSchema>)`，`InnerSchema` 只有两个字段：`fields: Vec<FieldEntry>` 与 `fields_map: HashMap<String, Field>`。前者是按编号排布的字段表，后者是名字到 `Field` 的临时索引。文档注释里把 `fields_map` 标成 `transient`——它可由 `fields` 重建，不参与相等性比较：`InnerSchema::eq` 只比 `fields`。

`SchemaBuilder::add_field` 的核心只有六行：用字段表长度当新 `Field` 的编号，把名字插入 `fields_map`（重名直接 `panic!("Field already exists in schema …")`），把 `FieldEntry` 推进 `fields`。`build()` 把两个集合包进 `Arc` 返回 `Schema`。之后 `Schema::get_field_entry(field)` 就是 `&self.0.fields[field.field_id() as usize]`——一次数组下标，无任何查找开销。这解释了为什么字段顺序敏感：编号就是声明顺序，schema 一旦 build，字段的「位置」就成了索引格式的一部分。

### FieldEntry 把名字和类型压在一起

```rust
pub struct FieldEntry {
    name: String,
    #[serde(flatten)]
    field_type: FieldType,
}
```

`#[serde(flatten)]` 让序列化结果把 `FieldType` 的内容摊平到 `FieldEntry` 这一层——JSON 里看到的是 `{"name":"title","type":"text","options":{...}}`，而不是嵌套的 `field_type` 对象。`FieldEntry::new` 第一步就 `assert!(is_valid_field_name(&field_name))`，所以名字不能以 `-` 开头、不能为空，非法名字在构造期就 panic。

`FieldEntry` 自己不存三个布尔，而是转发给 `FieldType`：`is_indexed()` → `field_type.is_indexed()`，`is_fast()` → `field_type.is_fast()`，`has_fieldnorms()` → `field_type.has_fieldnorms()`，只有 `is_stored()` 在 `FieldEntry` 里重新 match 了一遍 `FieldType`（数值、日期、文本、facet、bytes、json、ip 各自的 options 里取 `is_stored()`，`TieBreaker` 与 `Custom` 恒 false）。这处不对称是历史遗留——读者不要以为三个布尔真的存在 `FieldEntry` 里。

### FieldType 是 12 个变体的枚举

`FieldType` 的变体包括 `Str(TextOptions)`、`U64/I64/F64/Bool(NumericOptions)`、`Date(DateOptions)`、`Facet(FacetOptions)`、`Bytes(BytesOptions)`、`JsonObject(JsonObjectOptions)`、`IpAddr(IpAddrOptions)`、`TieBreaker`、`Custom(CustomOptions)`。每个变体自带自己的选项对象，所以「这个字段能干什么」是按类型分派的，不是统一的一套 flag。

三个能力判定的分派规则各不相同：

| 判定 | text | 数值/日期 | facet | json | TieBreaker/Custom |
|---|---|---|---|---|---|
| `is_indexed()` | `text_options.get_indexing_options().is_some()` | `options.is_indexed()` | 恒 `true` | `options.is_indexed()` | 恒 `false` |
| `is_fast()` | `text_options.is_fast()` | `options.is_fast()` | 恒 `true` | `options.is_fast()` | TieBreaker=true, Custom=false |
| `has_fieldnorms()` | `indexing.fieldnorms()`（默认 true） | `options.fieldnorms()` | 恒 `false` | 恒 `false` | 恒 `false` |
| `is_stored()` | `options.is_stored()` | `options.is_stored()` | `options.is_stored()` | `options.is_stored()` | 恒 `false` |

`index_record_option()` 决定 posting 里存到哪一级：`Str` 与 `JsonObject` 取 `TextFieldIndexing::index_option()`，其余类型在 `is_indexed()` 为真时一律是 `IndexRecordOption::Basic`。所以 text 字段能存 position（短语查询靠它），数值字段只有基本 posting，没有位置概念。

### TextFieldIndexing 管三件事

`TextFieldIndexing` 只有三个字段：`record: IndexRecordOption`、`fieldnorms: bool`、`tokenizer: Cow<'static, str>`。`set_tokenizer("default")` 存的是名字，不是 tokenizer 实例；`fieldnorms` 默认 `true`（`default_fieldnorms()`），tokenizer 默认是 `DEFAULT_TOKENIZER_NAME`。两个快捷常量把常见组合固化下来：

- `STRING`：`tokenizer = RAW_TOKENIZER_NAME`、`record = Basic`、`fieldnorms = true`，即不分词、整串当一个 term。
- `TEXT`：`tokenizer = DEFAULT_TOKENIZER_NAME`、`record = WithFreqsAndPositions`、`fieldnorms = true`，即分词、存词频与位置、带字段长度。

`TextOptions::set_indexing_options` 把 `indexing: Option<TextFieldIndexing>` 设成 `Some`——这个 `Option` 本身就是「字段是否 indexed」的开关：为 `None` 时 `FieldType::is_indexed()` 返回 false。数值字段走另一条路，`NumericOptions::set_indexed()` 把独立的 `indexed` 位设为 true。

### 标志位的类型技巧：`STORED | INDEXED | FAST`

`flags.rs` 定义的 `STORED`、`INDEXED`、`FAST`、`COERCE` 都是 `SchemaFlagList<Flag, ()>`，靠 `BitOr` 重载拼成链表：`SchemaFlagList { head, tail }`。`STORED | FAST` 得到一个 `SchemaFlagList<FastFlag, SchemaFlagList<StoredFlag, ()>>`，再由 `BitOr<TextOptions>` / `BitOr<NumericOptions>` 的重载折叠进具体的 options 对象。所以 `add_u64_field("stars", INDEXED | STORED | FAST)` 这种写法编译期就能确定选项类型，不需要运行时解析字符串。

### Document 只存字段号与值地址

`TantivyDocument`（`Document` trait 的默认实现）内部把值与字段值分开存：`node_data` 是值的字节缓冲，`field_values: Vec<FieldValueAddr>` 每个元素存一个 `u16` 字段号加一个 `ValueAddr`。`add_field_value` 里有一句 `field.field_id().try_into().expect("support only up to u16::MAX field ids")`——文档层只支持 65,535 个字段，虽然 `Field` 本身是 `u32`。值按类型编码：`Str`/`Bytes` 写字节，`U64`/`I64`/`F64` 写定长数，`Bool` 与 `Null` 直接内联进地址，`Date` 写纳秒时间戳，`IpAddr` 写 `u128`。这种布局让同一个字段的多个值共享一份字节池，而不是每个值都带字段名。

<figure class="wiki-viz" data-viz="tantivy-schema-document-contract-routing" data-kind="graph-relate" data-title="一个 text 字段的三种开关分别通向 termdict、fieldnorm 与 docstore 三路写入器"></figure>

## 怎么实现的

### 第一步：声明字段，编号即位置

`add_text_field("title", TEXT)` 最终进 `SchemaBuilder::add_field(FieldEntry::new_text(...))`。编号来自字段表长度：`Field::from_field_id(self.fields.len() as u32)`。重名字段会 panic，所以字段顺序与名字集合在 `build()` 那一刻就冻结。`build()` 把 `fields` 与 `fields_map` 包进 `Arc<InnerSchema>`，之后 `Schema` 可以廉价 clone 共享，但不能再改。

这里有个容易忽略的细节：`add_field` 的编号是 `u32`，而文档层的 `FieldValueAddr` 用 `u16` 存字段号。schema 允许你声明超过 65,535 个字段，但一旦往文档里加值就会 `expect` panic——这是一条没有在 builder 层拦截的边界。

### 第二步：值从 JSON 进来时，先查字段再验类型

`TantivyDocument::parse_json` 先把 JSON 字符串解析成 `serde_json::Map`，再调 `from_json_object`。后者遍历每个 `(field_name, json_value)`：先 `schema.get_field(&field_name)`，取不到字段就**静默跳过**（`if let Ok(field)` 这一句没有 else）；取到字段才 `get_field_entry(field).field_type().value_from_json(json_value)`，失败时包装成 `DocParsingError::ValueError(field_name.clone(), e)`。

`value_from_json` 是一棵按 JSON 类型 × `FieldType` 分派的匹配树。以字符串值为例：`Str` 直接收，`Date` 要求 RFC3339 且落在 1677-09-21 到 2262-04-11 之间，`U64` 只有在 `should_coerce()` 为真时才解析字符串否则报 `TypeError { expected: "a u64" }`，`Bytes` 走 base64 解码，`IpAddr` 走 `IpAddr::from_str`。`COERCE` 标志就是这里用的——它只影响「字符串能不能转数字」，不改变字段类型本身。

### 第三步：即使绕过 JSON，写 posting 前还有第二道

`IndexWriter::add_document` 只给文档盖一个 opstamp 就塞进管道，不做校验。真正的类型检查在 `SegmentWriter::add_document` 调用的 `inverted_index.index_document` 里。它先把文档的所有 `(field, value)` 按字段号排序、分组，然后对每组：

1. `schema.get_field_entry(field)` 拿声明；
2. 若 `!field_entry.is_indexed()` 直接 `continue`，不为未索引字段建 posting；
3. 按 `field_entry.field_type()` 分派到不同的值提取分支。

每个分支都用 `ok_or_else(make_schema_error)` 取值：`U64` 分支是 `value.as_u64().ok_or_else(make_schema_error)?`，`Date` 分支是 `value.as_datetime()`，`Facet` 分支是 `value.as_facet()`。`make_schema_error` 闭包生成的错误信息是 `Expected a {:?} for field {:?}`，带上 `value_type()` 与字段名。`Str` 分支稍有不同：它先看 `value.as_str()`，拿不到再看 `into_pre_tokenized_text()`，两者都不是就 `continue` 跳过——文本字段的值类型不符不会报错，而是静默忽略。这是「强类型契约」里一个真实的软肋，务必记住。

### 第四步：三个开关各走一条写入路径

`SegmentWriter::add_document` 按顺序调三路写入器，每一路都自己判断字段能力：

- **倒排**：`inverted_index.index_document` 只对 `is_indexed()` 为真的字段建 posting，并在 `has_fieldnorms()` 为真时向 `fieldnorms_writer.record(doc_id, field, num_tokens)` 记录字段长度。
- **列存**：`fast_fields.index_document` 内部按 `is_fast()` 过滤，未标 FAST 的字段不写列。
- **行存**：`store_writer.store(&document, &schema)` 按 `is_stored()` 决定哪些字段进 docstore；未标 STORED 的字段在 `Searcher::doc()` 回显时不会出现。

<figure class="wiki-viz" data-viz="tantivy-schema-document-contract-reject" data-kind="flow-chart" data-title="Document 写入时类型不符与能力未开的拒绝分支"></figure>

所以一个 text 字段若只用 `TEXT` 声明，它只进倒排和 fieldnorm；加上 `STORED` 才能回显原文；加上 `FAST` 才能被聚合。三个开关彼此独立，改一个不影响另外两个——这也是「复制一个字段要自己建两个 Field」的原因：想要两种 tokenizer 配置，就得声明两个字段、写两份值。

### 第五步：查询期二次校验，错误分散在各处

写入期验的是「值符合声明」，查询期验的是「用法符合能力」。`QueryParser` 解析 `field:value` 时会查字段是否存在、是不是 text 字段；`ExistQuery` 要求字段存在且是 fast field，否则 `FieldNotFound` 或 `Field {} is not a fast field`；聚合的 `check fast field` 报 `Field '{}' is not a fast field. Aggregations require fast fields.`；排序键的 `sort_by_static_fast_value` 也查 fast 能力。这些检查没有统一入口，错误文案散落在 `query/`、`collector/`、`aggregation/` 多个模块——同一语义不同措辞，是这份契约在工程上的代价。

### 第六步：schema 进了 meta.json，但没有版本号

`Schema` 通过 `serde` 序列化进索引根目录的 `meta.json`，`FieldEntry` 用 `#[serde(flatten)]` 把 `FieldType` 摊平。重新打开索引时反序列化出同样的 `schema`，`Index::create` 会比对现有索引的 schema 与传入的 schema，不一致就报 `An index exists but the schema does not match.`。但 schema 自身没有版本号——每一个组件文件的格式有版本，`meta.json` 没有——于是「加一个字段」（向后兼容）与「改一个字段类型」（必须重建）在格式层无法区分，全靠调用方自律。

### 第七步：字段不可删，改配置只能重建

`Schema` 的文档注释写「It is for the moment impossible to remove fields」。字段编号是数组下标，删一个字段会让后面所有编号错位，已写盘的 posting 全部失效。因此改 `indexed` 从 false 到 true、换 tokenizer、改 fieldnorms 开关，都只能在新建的 schema 上重建索引——旧段不会自动补索引。这一条与「不可变段 + 批量合并」的整体架构一致：索引格式一旦落盘就是只读的，任何 schema 变更都走整库重写。

## 一次操作里数据怎么变

走一遍 `{"title":"hello world","num_stars":5}` 的入库，只看 schema 与文档两侧的状态：

1. **声明**：`add_text_field("title", TEXT)` 让 `fields[0]` 是 `FieldEntry{name:"title", field_type:Str(TEXT)}`，`fields_map["title"] = Field(0)`；`add_u64_field("num_stars", INDEXED | FAST)` 让 `fields[1]` 是 `U64(NumericOptions{indexed:true, fast:Some(...), stored:false})`，`fields_map["num_stars"] = Field(1)`。
2. **build**：`Schema` 包住 `Arc<InnerSchema>`，字段表冻结。`get_field_entry(Field(0))` 直接返回 `&fields[0]`。
3. **解析**：`parse_json` 拿 `"title"` → `Field(0)`，`value_from_json` 返回 `OwnedValue::Str("hello world")`；拿 `"num_stars"` → `Field(1)`，JSON 数字 5 匹配到 `FieldType::U64` 分支返回 `OwnedValue::U64(5)`。文档里存的是 `(field_id: 0, value_addr)` 与 `(field_id: 1, value_addr)`，没有字段名字符串。
4. **写入倒排**：按字段号分组后，`Field(0)` 的 `is_indexed()` 为真、`TEXT` 带 tokenizer "default"，于是 "hello world" 被切成两个 token，各写一条 posting，`fieldnorms_writer.record(doc_id, Field(0), 2)`；`Field(1)` 的 `is_indexed()` 为真，写一条值为 5 的 posting，若 `FAST` 打开了 fieldnorms 也记一条（数值字段的 fieldnorm 是值的个数 1）。
5. **写入列存与行存**：`Field(1)` 因 `FAST` 进 fast field 列，可被 `TermAggregation` 读取；两个字段都没标 `STORED`，所以 `Searcher::doc()` 回显时是空文档——想回显就得在声明时加上 `STORED`。
6. **查询**：`title:hello` 命中，`num_stars:[3 TO 10]` 也命中；但按 `title` 做 terms 聚合会报 not a fast field，因为 `TEXT` 没开 `FAST`。想让 `title` 既能搜又能回显，正确的声明是 `TEXT | STORED`，而不是事后改 schema——schema 一旦 build 就不可变。

再看一次错误输入的流向。若 JSON 里把 `num_stars` 写成字符串 `"five"`，`value_from_json` 在 `FieldType::U64` 分支上发现 `should_coerce()` 为假，直接返回 `TypeError { expected: "a u64", json: String("five") }`；`from_json_object` 把它包成 `DocParsingError::ValueError("num_stars", ...)`，文档根本没有进入 `IndexWriter::add_document` 的管道。若绕开 JSON，用 `doc!(num_stars => "five")` 直接构造文档，则 JSON 检查完全不经过；`SegmentWriter` 收到后按字段号分组，走到 `FieldType::U64` 分支，`value.as_u64()` 返回 `None`，`ok_or_else(make_schema_error)` 抛 `Expected a U64 for field "num_stars"`。两种输入、两个检查点、两条错误路径，但都发生在写盘之前。

值得单独记住的是「字段未声明」这条静默分支：若 JSON 里多写一个 `"views":100` 而 schema 里没有 `views` 字段，`from_json_object` 的 `if let Ok(field) = schema.get_field(&field_name)` 不成立，这个键值对被直接丢掉，不报错也不计数。一个拼写错的字段名就这样消失在入库过程里，查询时永远搜不到——这是严格 schema 里唯一一处彻底宽松的入口，需要在调用层自己把守。

整条链路里，schema 是唯一的事实来源：字段名到编号的映射、值类型、三路写入、查询期能力校验，全部从同一份 `FieldEntry` 读出来。改任何一处声明，影响的不是一行代码，而是从写盘到查询的整条数据路径——这正是「先声明再写入」的分量。

## 关键取舍

**严格 vs 灵活。** tantivy 选择「schema 先定死、字段不可删」，换来的是紧凑字段号、按类型分派的零拷贝写入、以及查询期对能力的确定判断。代价是任何配置变更都要重建索引，且跨机器打开索引依赖 tokenizer 注册一致。主核 `engine/db/` 的 catalog 允许 `ALTER TABLE ADD COLUMN`、按名字查列、按版本演进，灵活得多但每行都要带类型标记与事务可见性信息。

**三个开关独立 vs 一个总和。** `is_indexed` / `is_stored` / `is_fast` 分开控制，让「可搜但不回显」「可回显但不可搜」「可聚合但不进倒排」都是合法组合，空间与功能按需付费。代价是开发者必须理解三者的差别，常见误解是「INDEXED 了就能聚合」——实际上聚合要 `FAST`。

**编译期标志链表 vs 运行时选项对象。** `STORED | FAST` 靠泛型 `BitOr` 拼成类型级链表，编译期就能算出最终 options 类型；比字符串解析快且不会拼错。代价是 API 表面对新手不友好，看到 `SchemaFlagList<FastFlag, SchemaFlagList<StoredFlag, ()>>` 这种类型签名会发怵。

**入口拒绝 vs 静默跳过。** JSON 路径的类型错误一律返回 `ValueError`，但 `index_document` 的 `Str` 分支遇到非字符串值直接 `continue`。这是严格契约里的一处务实妥协：pre-tokenized 文本与普通字符串走不同分支，无法统一成一种错误。代价是「直接 `doc!` 塞错值」可能静默丢数据而不报错——排障时要先看写入路径是不是走了 JSON。

## 边界与常见误解

- **以为 `INDEXED` 就能聚合排序**：不能。聚合与排序要求 `FAST`，`INDEXED` 只建倒排；`AggregationCollector` 会报「Field 'x' is not a fast field. Aggregations require fast fields.」，`sort_by_static_fast_value` 也报「Field `x` is not a fast field.」。`TEXT` 常量只带 indexed + fieldnorm，既没 STORED 也没 FAST。
- **以为 JSON 里写错的字段名会报错**：不会。`from_json_object` 里 `if let Ok(field) = schema.get_field(&field_name)` 没有 else 分支，未知字段被静默丢弃。想发现拼写错误得在调用解析前自己校验字段名集合。
- **以为 schema 能删字段或改类型**：不能。`Schema` 的文档注释明确写「It is for the moment impossible to remove fields」，字段编号是 `Vec<FieldEntry>` 的下标，改动会让已写盘数据错位，只能重建索引。
- **以为 `Field` 是字符串**：它是 `Field(u32)`，编号等于 `SchemaBuilder` 里的声明顺序。`TantivyDocument` 进一步把它压成 `u16`，所以超过 65,535 个字段虽然能 build，但写文档时会 `expect` panic。
- **以为 `COERCE` 让字段类型变灵活**：它只在 `value_from_json` 里让「字符串数字」能转成 `U64/I64/F64/Bool`，字段的 `value_type()` 不变，倒排里的 term 编码也不变。且 `Bool` 分支的期望文案写的是「a i64 or a bool as string」——源码里这处措辞与类型不完全对应，排障时别被它误导。
- **以为 tokenizer 跟着 schema 一起持久化**：`TextFieldIndexing` 只存 tokenizer 的名字字符串，实例在 `TokenizerManager` 里注册。换机器打开索引若没注册同名 tokenizer，查询会因找不到 tokenizer 失败，而 `meta.json` 里不会告诉你缺了谁。
- **以为字段一旦声明就能随意换配置**：`indexed` 从 false 改成 true、换 tokenizer、改 fieldnorms 开关，旧段都不会自动补上对应的索引产物。查询一个新打开的旧段时，`FIELD_NORMS_TABLE`、term dictionary、fast field 列里都没有这个字段的数据，只能重建索引——这是不可变段架构的直接后果，不是 bug。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/schema/schema.rs` | `SchemaBuilder` / `Schema` | `add_field` 按声明顺序编号；`build` 冻结成 `Arc<InnerSchema>`；字段不可删 |
| `src/schema/field.rs` | `Field` | `Field(u32)`；`from_field_id` / `field_id` |
| `src/schema/field_entry.rs` | `FieldEntry` | 名字 + `#[serde(flatten)]` 的 `FieldType`；四个能力转发方法 |
| `src/schema/field_type.rs` | `FieldType` | 12 变体枚举；`value_type`、`is_indexed`、`is_fast`、`has_fieldnorms`、`value_from_json` 分派 |
| `src/schema/flags.rs` | `STORED` / `INDEXED` / `FAST` / `COERCE` | `SchemaFlagList` 链表与 `BitOr` 重载，拼出 options 对象 |
| `src/schema/text_options.rs` | `TextFieldIndexing` / `TEXT` / `STRING` | record、fieldnorms、tokenizer 三件事；两个快捷常量 |
| `src/schema/document/default_document.rs` | `TantivyDocument` / `parse_json` | 字段号 + 值地址布局；JSON 解析先查字段再验类型 |
| `src/index/inverted_index_plugin.rs` | `index_document` | 按字段分组后按 `FieldType` 分派写入；`make_schema_error` 二道防线 |

## 参考

- [tantivy 官方仓库](https://github.com/quickwit-oss/tantivy)：`src/schema/` 下 schema、field_type、document 的全部实现，本页所有符号的出处。
- [tantivy schema 模块文档](https://docs.rs/tantivy/latest/tantivy/schema/index.html)：`SchemaBuilder`、`FieldType`、各 options 对象的公开 API 与示例。
- [tantivy 的 ARCHITECTURE.md](https://github.com/quickwit-oss/tantivy/blob/main/ARCHITECTURE.md)：不可变段、紧凑 DocId 与写入架构的设计说明。

## 与主核 / AI 的关系

主核 `engine/db/` 的 catalog 是可 SQL 查询的活元数据：列类型、约束、索引、依赖都在系统目录里，支持 `ALTER TABLE ADD COLUMN`，运行期能 `EXPLAIN ANALYZE` 看每个算子的实际行数。tantivy 的 schema 则是「一次性声明、写进 meta.json、之后只读」，换来的是按类型分派的零拷贝写入与紧凑编码。

对 agent 工程的启示有三条。其一，**默认要朝安全一侧倒**：未知字段静默丢弃、文本类型不符静默跳过，看似宽容，实则让错误在远离源头的地方暴露——agent 生成写入代码时，入口校验必须显式且报错。其二，**能力开关要显式且正交**：`INDEXED`/`STORED`/`FAST` 三路独立，让「用途」成为声明的一部分，agent 才能从 schema 推断「这个字段能做什么」，而不是靠运行时试错。其三，**没有版本号的格式迟早付出代价**：schema 进了 meta.json 却没有版本号与 tokenizer 依赖清单，跨机器重建时的失败难以诊断；让元数据自描述（版本、依赖、能力）是 agent 能自主排障的前提。
