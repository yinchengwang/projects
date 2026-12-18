---
project: quickwit
feature: fieldmappingtype-recursive-expand
title: FieldMappingType 的递归展开：嵌套对象与数组如何拍平成叶子字段
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-doc-mapper/src/doc_mapper/field_mapping_type.rs
    symbols: [FieldMappingType, quickwit_field_type, QuickwitFieldType, parse_type_id, to_type_id, parse_primitive_type]
  - path: quickwit/quickwit-doc-mapper/src/doc_mapper/field_mapping_entry.rs
    symbols: [deserialize_mapping_type, FieldMappingEntry, QuickwitObjectOptions, validate_field_mapping_name]
  - path: quickwit/quickwit-doc-mapper/src/doc_mapper/mapping_tree.rs
    symbols: [build_mapping_tree, build_mapping_tree_from_entries, build_mapping_from_field_type, field_name_for_field_path, build_field_path_from_str, MappingNode, MappingTree, MappingLeaf, LeafType]
  - path: quickwit/quickwit-doc-mapper/src/lib.rs
    symbols: [Cardinality]
---

# FieldMappingType 的递归展开：嵌套对象与数组如何拍平成叶子字段

## 先讲个场景

用户写映射时喜欢按业务结构组织字段：一个 `user` 对象里嵌 `name`、`id`，一个 `tags` 声明成 `array<text>`，一个 `metrics` 里套 `latency`。这种嵌套写法对人友好，但 tantivy 的 schema 是扁平的——它只认一串点号拼起来的字段名和一个类型，没有「对象节点」这个概念。于是映射层必须做一次翻译：把嵌套的 JSON 映射递归展开成一棵树，每个对象变成中间节点，每个叶子字段变成一个带 tantivy `Field` 编号的 `MappingLeaf`，最后再用「点号连接的路径」给每个叶子起一个扁平字段名。查询 `user.name` 时，沿着同一棵树按点号分段走下去就能唯一定位到那个叶子。

如果没有这一步展开，写入侧就得在每个字段类型里各自处理「我嵌在第几层对象里」，读取侧又得反向把扁平字段拼回嵌套 JSON——两遍逻辑极易错位。quickwit 把这件事收进 `FieldMappingType` 的递归展开：类型枚举自己知道哪些是「容器」（object、concatenate）、哪些是「带基数的叶子」（text、i64 等配 `Cardinality`），展开器据此决定是继续递归还是落地成叶子。读完这一页你会明白，为什么点号路径能唯一定位字段、数组为什么不产生新类型、以及存储层为什么只认扁平字段。

<figure class="wiki-viz" data-viz="quickwit-fieldtype-tree-expand" data-kind="tree-ops" data-title="嵌套对象映射展开成字段树：每层对象产生中间节点，叶子才绑定类型"></figure>

## 一句话职责

`FieldMappingType` 描述一个字段的类型与索引选项；展开器 `build_mapping_from_field_type` 递归遍历它——遇到 object 就继续向下建子树，遇到带 `Cardinality` 的叶子就注册 tantivy 字段并挂一个 `MappingLeaf`，最终把嵌套映射拍平成「点号路径 → 字段编号」的扁平结构。

## 机制是什么

### 类型枚举把「容器」与「叶子」分开表达

`FieldMappingType` 的变体分成三类。第一类是带 `(选项, Cardinality)` 的原始类型：`Text`、`I64`、`U64`、`DateTime`、`F64`、`Bool`、`IpAddr`、`Bytes`、`Json`，它们的基数决定单值还是多值。第二类是容器：`Object(QuickwitObjectOptions)` 持有子字段列表，`Concatenate(QuickwitConcatenateOptions)` 声明要吸收哪些字段。第三类是引擎生成的 `TieBreaker`。这个划分是递归展开的基础——展开器只要 `match` 类型变体，就能判断「继续递归」还是「落地成叶子」。

### 数组不是独立类型而是基数

用户写 `array<i64>`，内部并不是一个 `Array` 变体。`QuickwitFieldType::parse_type_id` 把 `array<...>` 这种带尖括号的写法拆成「元素类型 + `Cardinality::MultiValued`」，`deserialize_mapping_type` 据此构造 `FieldMappingType::I64(options, MultiValued)`。反向的 `to_type_id` 用 `format!("array<{}>", ...)` 拼回去。这意味着数组字段与同类型单值字段共享一套索引配置：同样的 tokenizer、同样的数值选项、同样的 tantivy 字段类型，唯一区别是写入时允许一个字段名对应多个值。

### 点号路径是写入与查询的共同语言

`field_name_for_field_path` 把穿过对象层的字段名用 `.` 连接成 tantivy 字段名，若字段名本身含点则用反斜杠转义。`build_field_path_from_str` 做反向拆分：按 `.` 分段，`\` 作为转义标志。于是 `user.name` 在映射树里对应「根 → user 节点 → name 叶子」这条路径，在 schema 里对应一个叫 `user.name` 的扁平字段。两套表示由同一条路径串起来：写入时沿树走到叶子拿 `Field` 编号写文档，查询时按点号找到同一个字段编号建词项。

### 空对象值被当作「无数据」

`is_empty_json_value` 把 `null`、空数组、只含 `null` 的数组判为「这个 object 字段没有数据」，展开器遇到这类值直接跳过整棵子树而不报错。这是一条实用软化：一条日志里 `user` 字段为空时，不应该因为它下面声明了五个必填子字段就拒绝整条文档。注意数组只看一层——嵌套数组 `[[]]` 不算空，避免把深层结构误判。

## 数据结构长什么样

### FieldMappingType 的变体表

| 变体 | 携带数据 | 展开结果 |
|---|---|---|
| `Text` / `I64` / `U64` / `F64` | 选项 + `Cardinality` | `MappingTree::Leaf` |
| `Bool` / `IpAddr` / `DateTime` / `Bytes` / `Json` | 选项 + `Cardinality` | `MappingTree::Leaf` |
| `Object` | `QuickwitObjectOptions`（子字段列表） | `MappingTree::Node`（递归） |
| `Concatenate` | `QuickwitConcatenateOptions` | 单独收集，挂到已有叶子 |
| `TieBreaker` | 无 | 叶子，引擎生成值 |

`quickwit_field_type()` 把变体归一成 `QuickwitFieldType`：`Object`/`Concatenate`/`TieBreaker` 直接返回对应变体，其余按 `Cardinality` 映射成 `Simple(Type)` 或 `Array(Type)`。这个归一是反序列化与序列化的共同入口——用户写的类型字符串通过 `parse_type_id` 变成 `QuickwitFieldType`，再经 `deserialize_mapping_type` 变成 `FieldMappingType`；反向序列化时走 `to_type_id`。

### MappingTree 的两种节点

展开器产出的是 `MappingTree` 枚举：`Leaf(MappingLeaf)` 或 `Node(MappingNode)`。`MappingLeaf` 持有四样东西——`field: Field`（tantivy 编号）、`typ: LeafType`（值解析规则）、`cardinality: Cardinality`（单值/多值）、`concatenate: Vec<Field>`（这个叶子同时喂给哪些 concatenate 字段）。`MappingNode` 持有 `branches: FnvHashMap<String, MappingTree>`（按字段名索引子节点）与 `branches_order: Vec<String>`（记录声明顺序，保证序列化往返稳定）。节点本身不带类型——它只是路径的中间一站。

### FieldMappingEntry 与 QuickwitObjectOptions 的声明面

用户写的映射先落到 `FieldMappingEntry { name: String, mapping_type: FieldMappingType }` 两个字段：`name` 是这一层的字段名（不含父路径），`mapping_type` 是已反序列化的类型与选项。`QuickwitObjectOptions` 只有一个字段 `field_mappings: Vec<FieldMappingEntry>`，因此每一层 object 的子字段表就是一个有序 `Vec`，而不是哈希表——声明顺序在这里被原样保留，递归展开时再逐项转成 `MappingNode` 的 `branches` 与 `branches_order`。反序列化时走的是 `FieldMappingEntryForSerialization`：它把 `type` 字符串放进 `type_id`，其余参数用 `#[serde(flatten)]` 收进 JSON map，所以「数组写法 `array<i64>`」与「普通类型加选项」在语法层是同一个扁平结构，只有 `parse_type_id` 才把两者分开。

### MappingNodeRoot 与动态字段收集

展开入口返回的不是裸节点，而是 `MappingNodeRoot { field_mappings: MappingNode, concatenate_dynamic_fields: Vec<Field> }`。前者是整棵字段树的根，后者记录「哪些 concatenate 字段开启了 `include_dynamic_fields`」——递归过程中每个子树的动态字段列表会一路冒泡回根，最终交给 `DocMapperBuilder` 在运行时把未声明的 JSON 字段塞进这些聚合字段。这个结构解释了为什么 `build_mapping_from_field_type` 的返回类型是 `(MappingTree, Vec<Field>)`：一个普通叶子只产出树节点，而 object 递归时还要把子树收集到的动态字段继续向上传递。`MappingLeaf` 本身只有四个字段——`field: Field`（tantivy 字段编号）、`typ: LeafType`（JSON 值解析规则）、`cardinality: Cardinality`（单值/多值）、`concatenate: Vec<Field>`（反向引用哪些聚合字段）——全部是定长或小对象，不持有原始 JSON；原始文档在写入时解析完即丢，树上只留索引所需的编号与规则。

<figure class="wiki-viz" data-viz="quickwit-fieldtype-array-handling" data-kind="flow-chart" data-title="数组类型在展开时对元素类型的处理：数组沿用元素类型，多值字段共享索引配置"></figure>

### 从类型字符串到展开结构的两次翻译

用户看到的 `array<i64>` 经历两次翻译。第一次在 `parse_type_id`：字符串被拆成 `QuickwitFieldType::Array(Type::I64)`。第二次在 `deserialize_mapping_type`：`Array(typ)` 被转成 `(typ, Cardinality::MultiValued)`，再按 `typ` 匹配到 `FieldMappingType::I64(numeric_options, MultiValued)`。两次翻译把「语法层的数组写法」收敛成「语义层的基数标记」，展开器后续只看到 `FieldMappingType`，不再区分数组写法。这也是为什么 `array<bytes>` 要单独拒绝 `fast`——在语义层它只是 `Bytes` 类型加多值基数，而多值列式存储不被支持。

## 怎么实现的

### 第一步：反序列化时把类型字符串拆成枚举

`FieldMappingEntryForSerialization` 用 `type_id` 承接用户写的 `type` 字符串，其余参数被 `#[serde(flatten)]` 收进一个 JSON map。`TryFrom<FieldMappingEntryForSerialization>` 先跑 `validate_field_mapping_name` 校验字段名（正则 `FIELD_MAPPING_NAME_PATTERN`、保留名、长度上限），再调 `QuickwitFieldType::parse_type_id`：`object`、`concatenate`、`tie_breaker` 是直接匹配的关键字；`array<...>` 走前缀/后缀判断后递归解析尖括号里的原始类型；其它字符串交给 `parse_primitive_type` 匹配 `text`/`u64`/`i64`/`f64`/`bool`/`ip`/`datetime`/`bytes`/`json`。解析失败返回 `None`，上游报 `unknown type`。

### 第二步：deserialize_mapping_type 把 QuickwitFieldType 变成 FieldMappingType

`deserialize_mapping_type` 接收 `QuickwitFieldType` 与参数 JSON，做第二层翻译。`Simple(typ)` 配 `SingleValued`、`Array(typ)` 配 `MultiValued`，然后按 `typ` 把 JSON 解成对应的选项结构（如 `i64` 解成 `QuickwitNumericOptions`）。`Object` 解成 `QuickwitObjectOptions`，并要求 `field_mappings` 非空，否则 `bail!("object type must have at least one field mapping")`。`Concatenate` 要求至少有 `concatenate_fields` 或开启 `include_dynamic_fields`。`TieBreaker` 不接受任何参数，带了参数就报 `tie_breaker type does not accept any parameters`。这些约束在类型层面保证「容器不空、叶子参数合理」。

### 第三步：数组与 fast 的冲突在这一层被挡住

`Bytes` 类型有个特殊检查：`if numeric_options.fast && cardinality == Cardinality::MultiValued` 就 `bail!("fast field is not allowed for array<bytes>")`。原因是列式 fast 字段按单值设计，多值 bytes 无法 collapsing 成固定宽度列。这条检查放在 `deserialize_mapping_type` 而不是展开器里，是因为它需要同时看到「类型选项」与「基数」——这两样正好在这一步合流。类似的检查模式贯穿整个反序列化层：凡是「两个维度交叉才成立的约束」都在这里判定。

### 第四步：build_mapping_tree 建立根并扫两遍字段

`build_mapping_tree(entries, schema)` 建一个空 `field_path` 后转给 `build_mapping_tree_from_entries`。后者创建 `MappingNode::default()`，然后**扫两遍**：第一遍遍历所有 entry，把 `Concatenate` 字段单独推进 `concatenate_fields` 列表，其余字段立即递归展开并 `mapping_node.insert(name, child_tree)`；第二遍才处理 `concatenate_fields`——因为 concatenate 要引用别的叶子字段，必须等所有普通字段都进树之后才能 `find_field_mapping_leaf(sub_field)`。这个两遍顺序是硬约束：颠倒过来就会出现「引用的字段还没进树」。

### 第五步：每个普通字段先查重再展开

第一遍里，普通字段先把名字压入 `field_path`，再查 `mapping_node.branches.contains_key(&entry.name)`——重复定义直接 `bail!("duplicated field definition")`。通过后才调 `build_mapping_from_field_type(&entry.mapping_type, field_path, schema)`，拿回 `(child_tree, dynamic_fields)`，弹出路径，把 child_tree 挂到节点上。`concatenate_dynamic_fields` 从每个字段收集回来并累加——object 递归时，子树的动态字段收集结果会一路冒泡到根，最终由 `MappingNodeRoot` 返回给 `DocMapperBuilder`。

### 第六步：叶子类型各自注册 tantivy 字段

`build_mapping_from_field_type` 先用 `field_name_for_field_path(field_path)` 算出扁平字段名，再按 `FieldMappingType` 分支。`Text` 把选项转成 tantivy `TextOptions` 后 `add_text_field`，`I64`/`U64`/`F64` 转成 `NumericOptions` 后加对应数值字段，`Bool` 走 `get_numeric_options_for_bool_field`，`IpAddr`/`Bytes`/`Json`/`DateTime` 各有自己的选项构造函数。每个分支都构造一个 `MappingLeaf { field, typ, cardinality, concatenate: Vec::new() }` 并包成 `MappingTree::Leaf` 返回。注意 `typ` 存的是 LeafType（如 `LeafType::I64(options.clone())`），与 tantivy 字段类型同源但分开保存——前者用于解析 JSON 值，后者用于建索引。

### 第七步：Object 触发递归展开

`FieldMappingType::Object(entries)` 分支是递归的核心：它不注册 schema 字段，而是把当前 `field_path` 继续往下传，调用 `build_mapping_tree_from_entries(&entries.field_mappings, field_path, schema_builder)`。子调用返回一个新的 `MappingNodeRoot`，其 `field_mappings` 被包成 `MappingTree::Node(field_mappings)` 返回，`concatenate_dynamic_fields` 则向上传播。举例：`user.name` 这个映射先由 `user` 这一层压入路径，object 分支递归时 `name` 再压入路径，`build_mapping_from_field_type` 算出扁平名 `user.name` 并注册字段。递归返回的节点挂在 `user` 分支下，形成「根 → user(Node) → name(Leaf)」的树形结构。`build_mapping_tree` 入口处的空 `field_path` 正是这条递归链的起点。

### 第八步：点号路径的转义与反解

`field_name_for_field_path` 用 `map(escape_dots).join(".")` 生成 schema 字段名：正常路径 `["user","name"]` 变成 `user.name`；字段名本身含点如 `["one.two","three"]` 变成 `one\.two.three`，反斜杠把字段内部的点转义掉。反向的 `build_field_path_from_str` 逐字符扫描，`\` 打开 `escaped` 标志，下一个字符原样收进当前片段，`.` 才切分路径；末尾非空片段补进结果。测试 `test_field_name_from_field_path` 覆盖 `[]`、`["hello"]`、`["one","two","three"]`、`["one.two","three"]` 四种情形。这一对函数是写入与查询两侧解释字段名的唯一入口，`validate_timestamp_field` 也靠它把配置里的 `a.b` 切成路径去树里查。

### 第九步：数组/多值在写入时按基数分叉

展开只决定结构；多值的实际处理发生在 `MappingLeaf::doc_from_json`：拿到 JSON 值后，若是 `JsonValue::Array(els)`，先检查 `cardinality == SingleValued`——是则 `Err(MultiValuesNotSupported(path))`；否则逐个处理数组元素，跳过 `null`，对每个元素走 `typ.value_from_json` 得到 `TantivyValue`，再 `document.add_field_value(self.field, &value)` 全部写进同一个 `Field` 编号。也就是说，多值字段在 tantivy 里就是一个字段名挂多个值，不需要新类型、不需要新字段编号。`validate_from_json` 有对称的分支：数组元素逐个按元素类型校验，单值字段收到数组就报错。

### 第十步：链接字段作为后期挂接的反向边

`Concatenate` 字段在第二遍处理：先按选项 `add_json_field` 注册 tantivy 字段，再遍历 `concatenate_fields` 中声明的子字段名，用 `find_field_mapping_leaf` 在树里找到对应叶子，检查 `supported_for_concat`（Text/U64/I64/F64/Bool/Json 支持，IpAddr/DateTime/Bytes/TieBreaker 不支持），通过后给叶子的 `concatenate: Vec<Field>` 压入这个 concatenate 字段编号。于是叶子写值时，除了写自己的字段，还会把值同时喂给所有引用它的 concatenate 字段——这是一条「叶子 → 聚合字段」的反向边，在递归展开完成后才挂上。

### 第十一步：展开结果如何被读取侧复用

展开产出的 `MappingNode` 同时服务两个方向。`doc_from_json` 路径上，节点逐字段匹配 `branches` 找到子树，走到叶子由 `MappingLeaf::doc_from_json` 写 tantivy 文档。`populate_json` 反方向遍历 `branches`，叶子用 `extract_json_val` 从扁平字段名取值——先按完整路径查 `named_doc`，查不到再按 `full_path + '.'` 的前缀范围收集子字段，最后按 `cardinality` 决定输出单值还是 `JsonValue::Array`。这意味着「嵌套 JSON 展开成扁平字段」与「扁平字段还原成嵌套 JSON」走的是同一棵树，只是方向相反；存储层从头到尾只看见扁平字段。

<figure class="wiki-viz" data-viz="quickwit-fieldtype-flatten-diff" data-kind="state-diff" data-title="递归展开前后字段定义的形态差异：嵌套 JSON 被拍平成路径列表"></figure>

## 一次操作里数据怎么变

以映射片段 `user: object{ name: text, age: u64 }` 加 `tags: array<text>` 为例：

| 步 | 输入 | 动作 | 输出 |
|---|---|---|---|
| 0 | `type: "object"` + 子字段 JSON | `parse_type_id` → `Object` | `QuickwitFieldType::Object` |
| 1 | 参数 JSON | `deserialize_mapping_type` | `FieldMappingType::Object` |
| 2 | 字段列表 | `build_mapping_tree` 第一遍 | `user` 进 `branches` |
| 3 | object 分支 | 递归 `build_mapping_tree_from_entries` | 路径压入 `user` |
| 4 | `name: text` | `field_name_for_field_path(["user","name"])` | 扁平名 `user.name` |
| 5 | `name` 叶子 | `add_text_field` | `Field` 编号 + `MappingLeaf` |
| 6 | `age: u64` | 同上 | `user.age` 叶子 |
| 7 | object 返回 | 包成 `MappingTree::Node` | 挂在 `user` 分支下 |
| 8 | `tags: array<text>` | `parse_type_id` → `Array(Str)` | `Cardinality::MultiValued` |
| 9 | `tags` 叶子 | `add_text_field` + 基数标记 | 单字段编号，允许多值 |
| 10 | 全部完成 | `MappingNodeRoot` | 根 + 动态字段列表 |

### 每一步只改一处结构

第 2 步把字段插进 `branches` 的同时记进 `branches_order`，第 4 步只算名字不改树，第 5 步只往 schema 加一个字段并造一个叶子。这种「一步一处」的推进让失败点可定位：重复字段在第 2 步的 `contains_key` 报错，未知类型在第 0 步的 `parse_type_id` 报错，空 object 在第 1 步报错。

### 为什么字段顺序不影响结果

`branches` 是哈希表，但 `branches_order` 单独记录声明顺序。展开过程中「字段先后来」只影响 `branches_order`，不影响每个叶子绑定哪个类型与编号之外的语义——查询按路径查哈希表，不依赖遍历顺序。`branches_order` 的作用在序列化往返：`ordered_field_mapping_entries` 按它重建 `Vec<FieldMappingEntry>`，保证 `DocMapper → DocMapperBuilder → DocMapper` 的往返不把字段顺序打乱。这也是 f20 里「builder 累积的中间结构」那张图讲的同一件事：顺序信息被显式保存，而不是靠哈希表的偶然迭代顺序。

### 数组为什么不产生新类型

`tags` 与一个单值 `text` 字段在 tantivy schema 里是同一种字段类型、用同一个 tokenizer，唯一的差别是 `MappingLeaf.cardinality`。写入时 `doc_from_json` 看到数组就按基数分支，逐个写值；查询时两者都用同样的词项查询命中——区别只在一个 `Field` 编号挂一个值还是多个值。把数组建成基数而不是类型，省掉了「数组类型 × 元素类型」的笛卡尔积变体，也保证多值字段与单值字段共享全部索引配置。

### 存储层为什么只认扁平字段

tantivy 的 segment 里没有「对象」概念，倒排表、fast field、doc store 都以 `Field` 编号为键。`user.name` 在磁盘上就是一个普通字段，跟一个顶层 `name` 没有结构差别——差别只在名字里带了点号。展开器的全部工作就是把「人写的嵌套」翻译成「引擎认的扁平」，并让查询侧能用同一条路径反查回来。schema 演进时，老 split 里的字段编号可能与当前不同，这也是 f19 里 `DocMapper::query` 要接收 `split_schema` 参数的原因——扁平字段的编号解释必须按 split 自己的 schema 来。

## 关键取舍

**递归展开 vs 每个类型自己处理嵌套。** 递归集中在 `build_mapping_tree_from_entries`，字段类型只管「怎么解析值、怎么生成 tantivy 选项」；新增类型不用碰路径逻辑，新增路径规则也不用改各类型。代价是树的构建与值的解析分处两层，读代码要跨函数。

**数组作为基数 vs 数组作为类型。** 用 `Cardinality::MultiValued` 表示数组，让多值与单值共享索引配置，省去类型组合爆炸；代价是「fast+多值 bytes」这类不兼容要靠反序列化时的专门检查来挡。

**哈希表 + 顺序数组 vs 有序树。** `branches` 用 `FnvHashMap` 查找快，`branches_order` 单独保序；代价是两个结构必须同步维护——`insert` 同时更新两者，`ordered_field_mapping_entries` 还用 `assert_eq!` 断言长度一致。

**空对象值跳过 vs 严格报错。** `is_empty_json_value` 让空对象/空数组整个跳过，避免一条缺字段的日志被拒；代价是空对象里声明的必填约束不会被触发——这是一种「数据缺失不等于违规」的取舍。

**叶子反向边 vs  concatenate 独立收集。** 叶子用 `concatenate: Vec<Field>` 记录「我喂给哪些聚合字段」，让写值一次就能同时写多处；代价是这根反向边要在递归完成后第二遍挂接，顺序不能颠倒。

## 边界与常见误解

**误解一：以为 `array<i64>` 是独立类型。** 不是。它被拆成 `Cardinality::MultiValued` 加元素类型 `I64`，内部没有 `Array` 变体。

**误解二：以为 object 会注册 tantivy 字段。** 不会。object 分支只递归建子树，不 `add_xxx_field`；只有叶子才注册字段拿编号。

**误解三：以为字段名里的点就是层级分隔符。** 不一定。字段名自身含点时用 `\` 转义，`one\.two.three` 表示两个字段 `one.two` 与 `three`，`build_field_path_from_str` 按转义规则反解。

**误解四：以为空对象值会触发子字段校验。** 不会。`is_empty_json_value` 把 `null`、空数组、全 null 数组判为无数据，整棵子树被跳过；嵌套数组 `[[]]` 不算空。

**误解五：以为 `fast` 可以配任意数组。** 不行。`array<bytes>` 且 `fast: true` 会在 `deserialize_mapping_type` 里 `bail`，因为多值列式存储不支持。

**误解六：以为 concatenate 字段第一遍就处理。** 不是。它引用其它叶子，必须在所有普通字段入树后的第二遍才能 `find_field_mapping_leaf` 找到目标。

**误解七：以为多值字段会占多个 Field 编号。** 不会。数组的所有值写进同一个 `Field` 编号，tantivy 里就是一个字段挂多个值。

**误解八：以为展开只服务写入。** 不是。`populate_json` 用同一棵树把扁平字段还原成嵌套 JSON，`extract_json_val` 还处理「老字段从 object 改成 json」的兼容读取。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-doc-mapper/src/doc_mapper/field_mapping_type.rs` | `FieldMappingType` / `quickwit_field_type` | 类型枚举与归一化 |
| 同上 | `QuickwitFieldType` / `parse_type_id` / `to_type_id` | 类型字符串的解析与拼回 |
| `quickwit/quickwit-doc-mapper/src/doc_mapper/field_mapping_entry.rs` | `deserialize_mapping_type` / `QuickwitObjectOptions` | 参数 JSON 到类型枚举的第二层翻译 |
| `quickwit/quickwit-doc-mapper/src/doc_mapper/mapping_tree.rs` | `build_mapping_tree` / `build_mapping_tree_from_entries` | 两遍扫描与递归展开入口 |
| 同上 | `build_mapping_from_field_type` / `field_name_for_field_path` | 叶子注册与扁平名生成 |
| 同上 | `MappingNode` / `MappingTree` / `MappingLeaf` / `LeafType` | 树节点与叶子的运行期结构 |
| `quickwit/quickwit-doc-mapper/src/lib.rs` | `Cardinality` | 单值/多值基数标记 |

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit-doc-mapper/src/doc_mapper/` 下的类型枚举与映射树实现。
- [Quickwit 索引配置文档](https://quickwit.io/docs/configuration/index-config)：`object`、`array<type>`、字段类型的用户侧语义。
- [tantivy schema 文档](https://docs.rs/tantivy/latest/tantivy/schema/)：扁平字段编号与多值字段的表示。

## 与主核 / AI 的关系

主核把嵌套结构存进目录与元组，查询侧按 schema 逐层解释；quickwit 在映射阶段就把嵌套拍平，让存储层只认扁平字段。对照这一页，四条工程启示：

1. **把「结构差异」收敛成「标记差异」。** 数组不是新类型而是基数标记，让下游全部复用同一套逻辑。给 agent 设计类型系统时，优先问「这个差异能不能表示成一个正交的标记」，而不是忙着加新变体。

2. **递归展开让「每层只做一件事」。** object 只负责往下传路径，叶子只负责解析值，类型层不碰路径。总控复杂度被拆成可独立测试的小块。

3. **点号路径是写入与查询的共同契约。** 同一个 `field_name_for_field_path` / `build_field_path_from_str` 被两侧共用，加上转义规则覆盖字段名含点的边界。凡是「两边要对齐」的编码，都要做成一对互逆函数并配往返测试。

4. **反向边要在正向结构就位后再挂。** concatenate 的反向引用必须等普通字段都入树后才连，这是「先建主体、再补关联」的通用顺序。凡是结构间有引用关系，都要显式安排挂接时点，避免「引用还没建立就被查询」。
