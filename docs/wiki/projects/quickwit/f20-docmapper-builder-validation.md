---
project: quickwit
feature: docmapper-builder-validation
title: DocMapperBuilder 的构造校验：坏映射为什么在建索引时就被拒绝
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-doc-mapper/src/doc_mapper/doc_mapper_builder.rs
    symbols: [DocMapperBuilder, try_build, legacy_type_tag, default_search_fields]
  - path: quickwit/quickwit-doc-mapper/src/doc_mapper/doc_mapper_impl.rs
    symbols: [TryFrom, validate_timestamp_field, validate_fields_tokenizers, validate_tag, build_field_path_from_str]
  - path: quickwit/quickwit-doc-mapper/src/doc_mapper/field_mapping_entry.rs
    symbols: [FieldMappingEntryForSerialization, deserialize_mapping_type, validate_field_mapping_name, FIELD_MAPPING_NAME_PATTERN]
  - path: quickwit/quickwit-doc-mapper/src/doc_mapper/tokenizer_entry.rs
    symbols: [TokenizerEntry, TokenizerConfig, text_analyzer, TokenizerType]
  - path: quickwit/quickwit-doc-mapper/src/doc_mapper/mapping_tree.rs
    symbols: [build_mapping_tree, MappingNodeRoot, concatenate_dynamic_fields]
---

# DocMapperBuilder 的构造校验：坏映射为什么在建索引时就被拒绝

## 先讲个场景

运维给一个新索引写映射配置，手滑把时间戳字段 `timestamp` 的类型写成了 `text`，又给一个字段引用了拼错的分词器名 `rawr`。如果校验发生在数据写入过程中，那么前一千条文档会被静默丢弃、监控上只看到摄入速率掉了一大截，等排查到配置错误时已经浪费了一轮写入。quickwit 选择把这类错误挡在更早的地方：索引创建阶段，`DocMapperBuilder::try_build` 会把这份配置编译成一个 `DocMapper` 对象，编译过程中任何一条规则不满足就 `bail!` 返回错误，索引根本建不起来。

这不是「多此一举的严格」。字段类型、分词器名、时间戳格式、tag 字段类型、默认搜索字段这几类配置彼此有依赖：时间戳必须能被排序，所以它得是 `fast` 的 `datetime`；分词器名字在写入与查询两侧共用，所以拼错的名字会让查询永远命不中；tag 字段要从倒排词典里抽取，所以 text 类型的 tag 必须用 `raw` 分词器保留完整词项。这些约束如果不在构造期一次性检查，就会在运行期变成「写进去了却查不到」的隐性故障。构造校验的价值，正在于把这些隐性故障变成显性的启动失败。

<figure class="wiki-viz" data-viz="quickwit-builder-validation-branch" data-kind="flow-chart" data-title="构建映射器时的字段校验分叉路径：类型冲突与未知分词器分别报错"></figure>

## 一句话职责

`DocMapperBuilder` 是用户配置到运行时 `DocMapper` 之间的「编译关卡」：它把反序列化出的配置逐条校验——时间戳字段、分词器名、默认搜索字段、tag 字段、分区表达式——全部合法才产出 mapper，任何一条不合法就在构造期 `bail`。

## 机制是什么

### 三道校验关卡叠在一起

构造校验不是一个函数，而是三个层次的校验叠在一起。第一层在**反序列化**：`FieldMappingEntry` 通过 `FieldMappingEntryForSerialization` 这个中间结构做 `TryFrom`，用 `validate_field_mapping_name` 按 `FIELD_MAPPING_NAME_PATTERN` 正则检查字段名、用 `QuickwitFieldType::parse_type_id` 拒绝未知类型（包括拼错的 `array<...>`）；`DocMapperBuilder` 自身带 `#[serde(deny_unknown_fields)]`，配置里多写一个字段会直接报错。第二层在**映射树构建**：`build_mapping_tree_from_entries` 遇到重复字段定义就 `bail!("duplicated field definition")`，遇到空 object、concatenate 无子字段、未知 concatenate 子字段也报错。第三层在**最终编译** `TryFrom<DocMapperBuilder>`：把前两层收集到的 schema 与配置做交叉校验。三层都不通过才允许 `DocMapper` 诞生。

### 校验失败发生在启动时而非写入时

关键的设计取舍是「早失败」。配置错属于确定性错误——它不会因为文档内容不同而有时对有时错，所以在第一次读取配置时判定最经济。源码里 `try_build` 只是 `self.try_into()` 的一层包装，真正的编译在 `impl TryFrom<DocMapperBuilder> for DocMapper` 里，返回 `anyhow::Result<DocMapper>`。调用方拿到 `Err` 就意味着这份映射不合法，索引创建流程直接终止。与之相对，运行期的 `validate_json_obj` 校验的是「这份文档符不符合已经合法的映射」——它挡的是脏数据，而不是坏配置。两者分工明确：构造期挡坏配置，运行期挡坏文档。

### 校验的对象是「交叉约束」

单独看每一个字段配置都可能合法，但组合起来会冲突。最典型的是时间戳：`validate_timestamp_field` 先检查路径不能以 `.` 开头或结尾，再在映射树里 `find_field_mapping_type` 找到它的类型，然后要求它是 `FieldMappingType::DateTime`、是单值、且 `fast` 为真。任何一条不满足都是不同的错误文案。另一个典型是 tag：`validate_tag` 要求字段名不以 `.` 开头/结尾、能在 schema 里找到、类型是 `Str`/`U64`/`I64` 之一，且对 `Str` 额外要求 tokenizer 必须是 `raw`，最后还要 `is_indexed()`。这些都是「字段与字段之间」「配置与 schema 之间」的约束，只有把所有字段汇总成 schema 之后才能检查——这正是为什么校验必须放在 builder 阶段而不是单个字段解析阶段。

## 数据结构长什么样

### builder 只存三样东西

`DocMapperBuilder` 结构体只有三个字段：`doc_mapping` 是被 `#[serde(flatten)]` 平铺进来的 `DocMapping`（包含字段映射、mode、时间戳字段、tag 字段、分区键、tokenizer 列表等），`default_search_fields` 是默认搜索字段名列表，`legacy_type_tag` 是一个 `Option<IgnoredAny>`——这是 `DocMapper` 还是 trait 时代遗留的 `type` 字段，反序列化时忽略、序列化时跳过。结构体上挂着 `#[serde(deny_unknown_fields)]`，所以配置里出现未声明的键会在反序列化阶段就被拒。builder 本身不做校验，它只是「待校验的配置快照」。

<figure class="wiki-viz" data-viz="quickwit-builder-intermediate-layout" data-kind="struct-layout" data-title="builder 累积的中间映射结构：配置字段被逐条解析后再统一编译"></figure>

### 字段定义先被解析成 FieldMappingEntry

用户写的每个字段在反序列化时变成 `FieldMappingEntry`，它只有 `name: String` 与 `mapping_type: FieldMappingType` 两个字段。但反序列化用的中间结构 `FieldMappingEntryForSerialization` 是扁平的：`name`、`type_id`（对应 JSON 里的 `type`）与一堆 `#[serde(flatten)]` 收集的参数。`deserialize_mapping_type` 根据 `type_id` 决定参数怎么解释：`array<i64>` 这类带尖括号的类型被 `parse_type_id` 拆成「元素类型 + `Cardinality::MultiValued`」，object 类型要求至少有一个子字段，concatenate 类型要求至少有子字段或开启 `include_dynamic_fields`，`tie_breaker` 不接受任何参数。这一步把「用户友好的 JSON 语法」翻译成「内部统一的枚举 + 基数」。

### 编译期构建出的中间结构

`TryFrom` 在执行过程中会累积几样中间结构，它们不出现在最终 `DocMapper` 里但决定了校验结果：`SchemaBuilder` 里被逐条加入的 tantivy 字段（每个字段拿一个 `Field` 编号）、`build_mapping_tree` 返回的 `MappingNodeRoot`（含映射树根 `field_mappings` 与需要吸收动态字段的 `concatenate_dynamic_fields`）、`custom_tokenizer_names` 这个 `HashSet`（用于查自定义分词器重名）、以及 `schema_builder.build()` 产出的 `Schema`。校验就是在这几样结构上跑的：分词器引用校验遍历 `Schema` 的每个字段，tag 校验查 `Schema` 里的字段类型，时间戳校验查映射树里的字段类型。换言之，**schema 与映射树是校验的「共同事实来源」**，builder 把它们交给各条校验函数，而不是让每条校验各自重新解释配置。

### FieldMappingType 是交叉校验的共同语言

`FieldMappingType` 枚举列出所有可声明类型：`Text`、`I64`、`U64`、`DateTime`、`F64`、`Bool`、`IpAddr`、`Bytes`、`Json` 每个都带选项与 `Cardinality`，此外还有 `Object`、`Concatenate` 与引擎生成的 `TieBreaker`。时间戳校验匹配 `FieldMappingType::DateTime(date_time_option, cardinality)`，tag 校验则走 tantivy 的 `FieldType`，两者通过 `mapping_tree` 与 `schema` 保持同步——同一份字段映射在映射树里是 `FieldMappingType`，在 schema 里是 tantivy `FieldType`，构造期校验保证两者对同一个字段的解释一致。

### 三类内部字段先于用户字段入 schema

除了用户声明的字段，`try_from` 还会按配置开关在编译期加入三个内部字段，它们的类型与开关一一对应：`Mode::Dynamic` 时加 `DYNAMIC_FIELD_NAME` 的 json 字段承接未映射字段；`store_document_size` 为真时加 `DOCUMENT_SIZE_FIELD_NAME` 的 u64 字段并 `set_fast()`；`store_source` 为真时加 `SOURCE_FIELD_NAME` 的 json 字段且只 `STORED`。它们与 0 号存在性字段一起，构成 schema 的前若干编号；用户字段的 `Field` 编号从它们之后依次分配。这个固定顺序既是运行期写文档时的寻址契约，也是校验时 `find_field_with_default(name, dynamic_field)` 能把动态字段作为兜底查找的依据——内部字段与用户字段共用一张编号表，构造期校验正是基于这张表判断「字段是否存在、是否 indexed」。

## 怎么实现的

### 第一步：搭 schema 骨架并把字段号 0 钉死

`try_from` 的第一句是 `let mut schema_builder = Schema::builder();`，紧接着加 `FIELD_PRESENCE_FIELD`：`add_u64_field(FIELD_PRESENCE_FIELD_NAME, INDEXED)` 并用 `assert_eq!(field_presence_field, FIELD_PRESENCE_FIELD)` 断言它拿到字段号 0。字段号 0 是写死的语义——存在性位图直接往这个编号写，运行期不再查字段名。之后按配置开关决定是否加其它内部字段：`Mode::Dynamic` 加 `DYNAMIC_FIELD_NAME` 的 json 字段，`store_document_size` 加一个 `set_fast()` 的 u64 字段，`store_source` 加一个 `STORED` 的 json 字段。这四个内部字段先于用户字段进入 schema，所以用户字段的编号从它们之后开始排；这个顺序是构造期契约，不能随意改。

### 第二步：建映射树并做动态字段一致性检查

接着调用 `build_mapping_tree(&doc_mapping.field_mappings, &mut schema_builder)`，它递归遍历用户字段定义：每个叶子字段调用 `schema_builder.add_xxx_field` 拿到 `Field` 编号，把 `MappingLeaf` 挂到树对应路径上；每个 object 字段递归展开成子树节点；concatenate 字段被单独收集，最后统一处理。`build_mapping_tree` 返回的 `MappingNodeRoot` 携带 `concatenate_dynamic_fields`——那些声明了 `include_dynamic_fields` 的 concatenate 字段。编译期立刻检查：如果这个列表非空但索引 mode 不是 `Dynamic`，就 `bail!("concatenate field has include_dynamic_fields set, but index isn't dynamic")`。这是一条典型的交叉约束：动态字段吸收器只有在动态模式下才有意义。

### 第三步：时间戳字段的五连校验

`validate_timestamp_field` 把一条路径字符串查到映射树上，连续过五道检查：不能以 `.` 或 `\.` 开头，不能以 `.` 结尾，必须能在 `find_field_mapping_type` 里找到对应类型，类型必须是 `FieldMappingType::DateTime`，且 `cardinality` 必须是 `SingleValued`、`date_time_option.fast` 必须为 `true`。每条失败都有独立文案（比如「should be single-valued」「should be a fast field」「should be a datetime field」），用户能一眼看出错在哪。通过后 `build_field_path_from_str` 把点号字符串切成 `Vec<String>` 路径，供运行期沿树定位。

### 第四步：分词器注册与查重

`tokenizer_manager = create_default_quickwit_tokenizer_manager()` 先造出内置分词器集合。然后遍历 `doc_mapping.tokenizers`：每条先查 `custom_tokenizer_names` 是否重名（重名 `bail!("duplicated custom tokenizer")`），再查是否与内置分词器撞名（撞名 `bail!("custom tokenizer name ... should be different from built-in tokenizer's names")`），再调 `text_analyzer()` 真正构造 `TextAnalyzer`（ngram 的 `min_gram > max_gram`、regex 的非法模式都会在这里失败），然后扫描 filters 里有没有 `LowerCaser` 决定 `does_lowercasing` 标志，最后 `register` 进 manager。这串检查保证「名字唯一 + 能构造 + 行为标志正确」。

### 第五步：全 schema 分词器引用校验

分词器注册完后，`validate_fields_tokenizers(&schema, &tokenizer_manager)` 遍历 `schema.fields()`：对 `FieldType::Str` 取 `get_indexing_options().tokenizer()`，对 `FieldType::JsonObject` 取 `get_text_indexing_options().tokenizer()`，其它类型跳过。如果某个字段引用的 tokenizer 名在 manager 里 `get_tokenizer` 取不到，就 `bail!("unknown tokenizer ... for field ...")`。这一步是第四步的「闭环检查」：第四步保证注册的名字都合法，第五步保证被引用的名字都已注册——两面对上，写入侧与查询侧用同一个 `TokenizerManager` 按名切词时才不会出现「写了却查不到」。

### 第六步：默认搜索字段与 tag 字段校验

默认搜索字段逐个处理：先查重（重复 `bail!("duplicated default search field")`），再用 `schema.find_field_with_default(name, dynamic_field)` 找字段（找不到报 `unknown default search field`），最后检查 `is_indexed()`（未索引报 `default search field ... is not indexed`）。tag 字段逐个走 `validate_tag`：名字不能带首尾点号、必须在 schema 里存在、类型必须是 `Str`/`U64`/`I64`，`Str` 必须配 `raw` tokenizer，且字段必须 indexed。源码注释解释了为什么排除 `bytes`/`bool`/`f64`——它们表示形式多样，tag 又严重依赖字符串操作，容易出「`0.100` 搜不到 `0.1`」「`myflag:1` 搜不到 `myflag:true`」这类问题。

### 第七步：分区表达式编译并自动扩 tag

最后 `partition_key` 从 `doc_mapping.partition_key` 取字符串（缺省空串），`RoutingExpr::new` 把它编译成表达式树（语法错会 `with_context` 报错）。然后有一段关键逻辑：`for partition_key in partition_key.field_names()`，对每个路由字段名调 `validate_tag`，合法就插进 `tag_field_names`。这意味着分区键字段不需要用户重复声明为 tag——只要它满足 tag 的类型约束就自动成为 tag，查询侧便能按它做 tag 剪枝。七步全部通过才构造出 `DocMapper` 返回。

<figure class="wiki-viz" data-viz="quickwit-builder-to-mapper-diff" data-kind="state-diff" data-title="校验通过前后从 builder 到 DocMapper 的形态变化"></figure>

## 一次操作里数据怎么变

以一份含 `timestamp: datetime(fast)`、`body: text`、`tenant: text(raw)`、`partition_key: hash_mod(tenant, 50)` 的配置为例，看构造期发生了什么：

| 步 | 输入 | 动作 | 产出 / 失败点 |
|---|---|---|---|
| 0 | JSON 配置文本 | serde 反序列化 `DocMapperBuilder` | 未知字段 → 报 `unknown field` |
| 1 | 字段定义数组 | `deserialize_mapping_type` 解析每个 `type_id` | 未知类型 → 报 `unknown type` |
| 2 | builder | `try_into` 进入 `TryFrom` | 加 0 号存在性字段并断言 |
| 3 | 字段映射 | `build_mapping_tree` 递归展开 | 重复字段 / 空 object → bail |
| 4 | 时间戳路径 | `validate_timestamp_field` | 非 datetime / 非单值 / 非 fast → bail |
| 5 | tokenizer 列表 | 查重 + `text_analyzer()` + `register` | 重名 / 撞名 / 构造失败 → bail |
| 6 | schema + manager | `validate_fields_tokenizers` | 未知分词器引用 → bail |
| 7 | 默认字段 + tag | `find_field_with_default` / `validate_tag` | 未索引 / tag 类型错 → bail |
| 8 | 分区键表达式 | `RoutingExpr::new` + 自动 tag | 语法错 → bail；合法字段进 tag 集合 |
| 9 | 全部通过 | 构造 `DocMapper` | 索引创建成功 |

### 每一步只改一处状态

这张表的关键不在步骤多，而在**每步只做一件事且只往一个方向走**：要么往 `SchemaBuilder` 里加一个字段，要么往 `TokenizerManager` 里注册一个名字，要么读 schema 做一次判定。没有一步会回头修改已加入的字段，也没有一步依赖「后面会补上」的假设。这让失败点可定位：`bail` 在哪一步，错误文案就指向哪一类配置。

### 为什么 schema 与映射树必须同时建

叶子字段在 `build_mapping_from_field_type` 里一边往 `schema_builder` 加 tantivy 字段拿 `Field` 编号，一边把 `MappingLeaf { field, typ, cardinality }` 挂到映射树上。二者共享同一个 `Field` 编号：schema 侧用它建倒排索引，映射树侧用它把 JSON 值写进文档。如果只建树不建 schema，运行期写文档时就没有字段编号可用；如果只建 schema 不建树，读取时就无法把扁平字段还原成嵌套 JSON。构造校验之所以必须在两者都建好之后跑，正是因为它要检查的是「两者对同一字段的解释是否一致」。

### 坏配置与坏文档的失败时机不同

走到第 9 步成功的配置，只保证「映射合法」。文档本身的问题（未知字段在 strict 模式、时间戳值格式错、数组写入单值字段）由运行期的 `validate_json_obj` 与 `MappingLeaf::validate_from_json` 处理，返回的是 `DocParsingError`，结果是文档被跳过而不是索引建不起来。把两类失败分开，运维才能区分「配置要改」和「数据要清洗」——这是构造校验最重要的工程价值。

## 关键取舍

**构造期全量校验 vs 运行期惰性发现。** 全量校验让启动稍慢一点（要建完整 schema、注册所有分词器、遍历所有字段），但换来「配置错一定能建索引失败」的确定性。惰性发现会让错误散落在读写路径上，难以复现。

**字段号 0 钉死 vs 动态分配。** 把存在性字段固定为 0 号并加断言，牺牲了 schema 布局的自由度，换来写入与查询两侧都不用查字段名。代价是 `try_from` 里第一句必须是加这个字段——顺序成了契约。

**查重集合 vs 事后覆盖。** 自定义分词器用 `HashSet` 查重、默认搜索字段用 `Vec::contains` 查重，宁可报错也不静默覆盖。覆盖会让「后写的生效」这种隐式规则变成配置陷阱。

**分区字段自动成 tag vs 显式声明。** 省去用户重复声明，也让 tag 剪枝天然覆盖路由字段；代价是 `validate_tag` 的类型约束反向限制了分区键能引用哪些字段——想用 `bool` 字段做分区键就行不通。

**三层校验分散 vs 集中一处。** 反序列化、映射树构建、最终编译各有校验，读起来要跨文件；好处是每层只校验「自己能判定的事」，参数解析错误在解析时就报，不必等到 schema 建好。

## 边界与常见误解

**误解一：以为 `try_build` 里有大量校验逻辑。** 不。`try_build` 只是一行 `self.try_into()`，所有校验都在 `TryFrom<DocMapperBuilder>` 及它调用的函数里。它只是给用户一个语义清晰的入口。

**误解二：以为字段名可以随便写。** 不行。`validate_field_mapping_name` 按 `FIELD_MAPPING_NAME_PATTERN` 正则检查，名字不能以点或数字开头，只能含特定字符集，最长 255 字符。

**误解三：以为 `array<i64>` 是新类型。** 不是。`QuickwitFieldType::parse_type_id` 把它拆成元素类型 `i64` 加 `Cardinality::MultiValued`，内部 `FieldMappingType::I64` 同一个枚举，只是基数不同。

**误解四：以为时间戳字段只要是 datetime 就行。** 不够。还必须是单值、必须 `fast`，且路径不能以点开头或结尾。四条任一不满足都有独立报错文案。

**误解五：以为自定义分词器重名会覆盖内置的。** 不会。撞内置名直接 `bail`，自定义分词器之间重名也 `bail`——源码明确要求名字空间不冲突。

**误解六：以为 tag 字段可以配任意文本分词器。** 不行。text 类型的 tag 必须是 `raw` tokenizer，因为 tag 抽取依赖完整词项；`bytes`/`bool`/`f64` 类型直接不允许做 tag。

**误解七：以为分区键字段要手动加进 `tag_fields`。** 不用。`partition_key.field_names()` 里通过 `validate_tag` 的字段会被自动插入 `tag_field_names`。

**误解八：以为构造校验也检查文档内容。** 不。它只校验配置；文档内容由运行期 `validate_json_obj` / `MappingLeaf::validate_from_json` 校验，失败返回 `DocParsingError`，不阻止索引创建。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-doc-mapper/src/doc_mapper/doc_mapper_builder.rs` | `DocMapperBuilder` / `try_build` | 配置快照与编译入口 |
| `quickwit/quickwit-doc-mapper/src/doc_mapper/doc_mapper_impl.rs` | `TryFrom` / `try_from` | 七步编译与交叉校验主流程 |
| 同上 | `validate_timestamp_field` / `validate_fields_tokenizers` / `validate_tag` | 时间戳、分词器引用、tag 三类校验 |
| `quickwit/quickwit-doc-mapper/src/doc_mapper/field_mapping_entry.rs` | `FieldMappingEntryForSerialization` / `deserialize_mapping_type` | 字段名与类型 id 的反序列化校验 |
| `quickwit/quickwit-doc-mapper/src/doc_mapper/tokenizer_entry.rs` | `TokenizerEntry` / `text_analyzer` | 自定义分词器的构造校验 |
| `quickwit/quickwit-doc-mapper/src/doc_mapper/mapping_tree.rs` | `build_mapping_tree` / `MappingNodeRoot` | 映射树构建与动态字段一致性检查 |

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit-doc-mapper/src/doc_mapper/` 下的 builder 与 mapper 实现。
- [Quickwit 索引配置文档](https://quickwit.io/docs/configuration/index-config)：`field_mappings`、`tokenizers`、`tag_fields` 的用户侧语义。
- [tantivy schema 文档](https://docs.rs/tantivy/latest/tantivy/schema/)：字段编号、字段类型与 tokenizer 的关系。

## 与主核 / AI 的关系

主核在建表时也做 schema 校验，但把大量约束留到执行期（类型检查、约束检查分散在 DDL 与执行器里）；quickwit 把「这份映射能不能用」集中到一次构造里，编译出一个只读对象。对照这一页，四条工程启示：

1. **把确定性错误提到启动阶段。** 配置类的错误不随数据变化，越早判定越省事。「构造期校验 + 运行期不可变」比「运行期处处判断」更容易推理，也更容易测试。

2. **让校验建立在共同事实上。** schema 与映射树是各条校验的共同输入，避免了每条校验各自重新解释配置。给 agent 设计校验链时，「先归一化成一份结构，再多处消费」比「每个检查点各解析一次」更不容易漂移。

3. **早失败要配清晰的错误文案。** `validate_timestamp_field` 的每条失败都有独立说明，把「哪里错」直接写进错误。对自动化系统而言，可定位的错误文案比一个笼统的 `invalid config` 有用得多。

4. **交叉约束要在所有部件就位后检查。** 分词器引用校验必须等 schema 与 manager 都建好——单独看任一部分都发现不了「引用了未注册的名字」。凡是「A 引用 B」的约束，都要在 A、B 都齐备的那个时点检查。
