---
project: typesense
feature: schema-coerce-dirty-values
title: schema 推断与脏值强转：首条文档定类型、auto 判定树与四档 dirty_values 改写
page_type: feature
schema_version: 2
refs:
  - path: src/collection.cpp
    symbols: [detect_new_fields, init_index, parse_dirty_values_option]
  - path: include/field.h
    symbols: [field_types, get_type, get_single_type, is_auto, is_dynamic, is_string_or_array, has_valid_type, is_num_sort_field]
  - path: src/index.cpp
    symbols: [validate_index_in_memory, coerce_string, coerce_int32_t, coerce_int64_t, coerce_float, coerce_bool, coerce_geopoint]
  - path: include/index.h
    symbols: [DIRTY_VALUES, index_record]
  - path: include/collection.h
    symbols: [COLLECTION_FALLBACK_FIELD_TYPE]
---

# schema 推断与脏值强转：首条文档定类型、auto 判定树与四档 dirty_values 改写

## 先讲个场景

一位开发者建集合时偷懒，字段定义只写了 `{"name": "title", "type": "auto"}`，其余字段一概不写，想让引擎自己看着办。第一批文档里 `price` 是 `"19.9"` 这样的字符串，`year` 是 `2021` 这样的整数，`tags` 是 `["a","b"]`。引擎会怎么给这三个字段定类型？答案藏在 `Collection::detect_new_fields` 里：它拿每条文档第一个能解析的值去问 `field::get_type`，字符串落到 `STRING`、整数落到 `INT64`、数组落到某个元素类型加 `[]` 后缀。于是 `price` 被定成字符串——即使它看起来像数字，因为 `auto` 只认 JSON 值的物理形态，不做语义猜测。

另一位开发者把 schema 写死成 `price: float`，结果上游传来 `{"price": "19.9"}`。这一次是报错、丢弃还是把字符串改写成浮点数 19.9？答案取决于 `dirty_values` 参数：`REJECT` 直接返回 400，`DROP` 在字段为 optional 时抹掉它，`COERCE_OR_REJECT` 尝试强转、转不动就报错，`COERCE_OR_DROP` 尝试强转、转不动就丢弃。理解这条分支，才知道同一条脏文档在不同配置下会走出完全不同的下场。这一页把「类型怎么推断」「脏值怎么强转」「四档配置怎么改写文档」三件事逐层拆开。

## 一句话职责

在文档进入索引之前，把「字段类型未知时的自动推断」与「字段类型已知但值不合规时的强转或丢弃」集中处理，产出一份类型完全合规的文档供后续写索引使用。

## 机制是什么

### 两条独立的线：推断与校验

Typesense 处理字段类型分两条线，容易混淆。第一条线是 schema 推断，入口在 `Collection::detect_new_fields`：当集合开启了 `fallback_field_type` 或定义了动态字段（`string*`、`auto`、正则通配字段）时，文档里出现 schema 尚未声明的新键，就在这里现场推断出类型并追加到 schema。第二条线是脏值校验与强转，入口在 `Index::validate_index_in_memory`：对已经在 schema 里的每个字段，检查文档里的值是否符合声明类型，不符合就按 `dirty_values` 策略调用对应的 `coerce_*` 函数去强转、丢弃或报错。前者决定「这个字段该是什么类型」，后者决定「这个字段的值如果是脏的该怎么办」。两者都在文档写入内存索引之前完成。

### 推断走的是 JSON 物理类型

`field::get_type` 和它调用的 `field::get_single_type` 是推断的核心。判定规则非常朴素：`is_string` 判成 `field_types::STRING`，`is_number_float` 判成 `FLOAT`，`is_number_integer` 判成 `INT64`，`is_boolean` 判成 `BOOL`，其余（object、null）返回不可解析。数组则取第一个元素的类型再拼上 `[]` 后缀，空数组直接判失败。注意整数一律推断成 `INT64` 而不是 `INT32`——`auto` 模式下不会因为数值小就选窄类型。这条「只看物理形态、第一条值定类型」的规则是理解后续一切行为的前提：一旦首个可解析值把字段定成 `STRING`，后面来的数字文档就得靠 `coerce_string` 强转成字符串才能入库。

### 强转是逐字段、逐元素的

`validate_index_in_memory` 遍历 `search_schema`，按 `a_field.type` 做一长串 if/else 分派：字符串类型不匹配走 `coerce_string`，`INT32` 非整数走 `coerce_int32_t`，`INT64` 走 `coerce_int64_t`，`FLOAT` 非数值走 `coerce_float`，`BOOL` 非布尔走 `coerce_bool`，`GEOPOINT` 不是两元素数值数组走 `coerce_geopoint`。数组类型则进入 `a_field.is_array()` 分支，遍历每个元素按元素类型分别强转。每个 `coerce_*` 都接收同一个 `dirty_values` 策略和一个 `array_ele_erased` 引用参数，用来告诉调用方「这个数组元素被我删掉了，迭代器要重新赋值」。这种设计让脏值处理粒度细到单个字段、单个数组元素，而不是整条文档一刀切。

## 数据结构长什么样

### DIRTY_VALUES 四档枚举

`include/index.h` 里定义了 `enum class DIRTY_VALUES`，四个取值是 `REJECT = 1`、`DROP = 2`、`COERCE_OR_REJECT = 3`、`COERCE_OR_DROP = 4`。语义分别是：直接拒绝并报错；丢弃脏值；能转则转、不能转则拒绝；能转则转、不能转则丢弃。这里有个关键限制——`DROP` 与 `COERCE_OR_DROP` 的丢弃行为都受 `a_field.optional` 门控：非 optional 字段即使配置成 `DROP`，脏值到来时依然返回 400，因为一个必填字段不能被悄悄抹掉。这条门控写在每一个 `coerce_*` 函数的开头，是贯穿全套强转逻辑的不变式。

### field 结构与它的类型谓词

`include/field.h` 的 `field` 结构持有 `name`、`type`、`facet`、`optional`、`index`、`locale`、`sort`、`infix` 八个字段。`field_types` 命名空间里是一组字符串常量：`AUTO`、`STRING`、`INT32`、`INT64`、`FLOAT`、`BOOL`、`GEOPOINT` 以及六种数组类型。围绕这些常量，`field` 提供了一族谓词：`is_auto` 判断类型是不是 `auto`，`is_dynamic` 判断是不是动态字段，`is_string_or_array` 识别 `string*`，`is_array` 识别六种数组类型，`is_num_sort_field` 判断能不能进数值排序索引，`has_valid_type` 校验类型字符串是否合法。推断和校验两条线都靠这族谓词驱动，读源码时把它们当成「类型系统的查询接口」即可。

### index_record 承载的文档状态

`Index::validate_index_in_memory` 处理的对象是 `index_record`，它同时持有 `doc`（本次请求带来的文档，可能只是局部）、`old_doc`（磁盘上的完整旧文档）、`new_doc`（要写回磁盘的完整新文档）、`del_doc`（需要从索引里删掉的字段）、`seq_id` 和 `dirty_values`。强转直接改写的是 `doc`——因为 `coerce_*` 接收 `nlohmann::json& document` 引用，把 `"19.9"` 改成 `19.9` 是原地写入。理解这点很重要：强转不是生成一个副本，而是就地变形即将入库的那份文档，所以后续的分词、facet、sort 索引都基于改写后的值。

### fallback_field_type 与动态字段表

`Collection` 持有 `fallback_field_type` 字符串和 `dynamic_fields` 映射，前者对应元数据键 `COLLECTION_FALLBACK_FIELD_TYPE`。`Collection::init_index` 遍历 `fields`，把 `is_dynamic()` 的字段塞进 `dynamic_fields`，把 `.*` 跳过，其余塞进 `search_schema`。`parse_dirty_values_option` 用 `magic_enum::enum_cast` 把请求参数字符串转成枚举；当参数为空字符串时，它返回 `REJECT` 还是 `COERCE_OR_REJECT` 取决于 `fallback_field_type` 是否为空且 `dynamic_fields` 是否为空——都没开启就 `REJECT`，否则 `COERCE_OR_REJECT`。这条规则意味着「开了自动推断的集合默认更宽容」。

### 静态 schema 与动态字段表的双表结构

理解推断逻辑，先要理解它面对的两张表。`search_schema` 是静态字段的有序映射，键是字段名、值是已经确定类型的 `field` 对象；`dynamic_fields` 则是「模式表」，键可能是 `.*` 这样的正则串或 `auto`、`string*` 这样的通配声明，值是一个模板 `field`。一条文档里的键先在静态表里精确查找，没找到才拿正则去动态表里试。`has_valid_type` 在建 schema 阶段就校验过所有类型串的合法性，所以推断时拿到的模板类型一定是六种基本类型、六种数组类型或 `auto`、`string*` 之一，不必再防非法输入。这种双表设计把「确定的字段」与「不确定的模式」分开存放，让推断只在静态表缺席时才启动，既不污染已有字段的类型，也能为新字段提供默认模板。

### 推断结果的临时性与落盘

`detect_new_fields` 产出的 `new_fields` 在这一刻还只是内存里的临时结论，并没有立刻写进集合元数据。上层 `Collection::add` 拿到这批新字段后，会触发 schema 变更并把新字段持久化到磁盘，随后索引才会用更新后的 schema 重建。换句话说，一次写请求里的推断结果会改变集合的字段定义——这是「首条文档定类型」能成立的根本原因：第一条文档推断出的类型被落盘成 schema，第二条文档就被这份 schema 约束。这也解释了为什么生产环境常建议在正式导入前先灌一条样例文档来「定型」，否则后续类型不符的文档全都要靠强转来补救。

<figure class="wiki-viz" data-viz="typesense-schema-type-decision-tree" data-kind="flow-chart" data-title="field 类型判定树：auto、string、int32、float 四条分支的先后顺序"></figure>

## 怎么实现的

### detect_new_fields 的入口与遍历骨架

`Collection::detect_new_fields` 接收五个参数：待处理的 `document`、策略 `dirty_values`、静态 `schema`、动态字段表 `dyn_fields`、`fallback_field_type`，以及一个输出参数 `new_fields`。它用 `document.begin()` 拿到迭代器，逐个 key 检查：`schema.count(kv.key()) == 0 && kv.key() != "id"` 的才是候选新字段——已经在 schema 里的字段和保留的 `id` 键直接跳过。每处理一个候选，构造一个默认 `field(fname, field_types::STRING, false, true)`，也就是默认字符串类型、非 facet、optional 为 true、index 为 true，后续再根据推断结果覆盖 `type`。这个默认构造保证了「即使推断失败，字段也是个可索引的 optional 字符串」的安全兜底。

### 动态字段正则匹配与 skip_field 分支

对候选字段，函数先遍历 `dyn_fields`，用 `std::regex_match(kv.key(), std::regex(dynamic_field.first))` 做正则匹配。命中后有个微妙的例外：如果 `kv.key() == dynamic_field.first` 且该动态字段既不是 `is_auto()` 也不是 `is_string_star()`，就置 `skip_field = true` 并跳出循环——这是为了避免一个精确命名的非通配动态字段被自己匹配到、造成重复定义。命中且未被跳过时，把 `dynamic_field.second` 复制成 `new_field` 并把名字改成实际字段名，置 `found_dynamic_field = true`。没命中任何动态字段、且 `fallback_field_type` 又为空时，函数直接 `kv++` 跳过——「没开自动检测就不给非动态字段推断类型」，这是对误操作的保护。

### 六种类型推断场景的取舍

源码注释列出了 a 到 f 六种场景：非动态字段 + 显式 fallback 类型用 fallback；动态字段 + 显式类型用显式类型；非动态 + fallback 为 auto 则现场检测；动态 + 类型 auto 也现场检测；非动态 + fallback 为 string* 映射成字符串或字符串数组；动态 + string* 同理。所有场景汇聚到一行关键代码：`const std::string& test_field_type = found_dynamic_field ? new_field.type : fallback_field_type;`。也就是说，最终用哪种策略，取决于字段来自动态定义还是来自全局 fallback。这个三元表达式是整段推断逻辑的枢纽，读懂它就能把六种场景压缩成一个判断。

### field::get_type 的逐值判定细节

当 `test_field_type` 是 `AUTO` 或 `string*`，函数先跳过 `.*` 这个通配键，再调用 `field::get_type(kv.value(), field_type)`。`get_type` 对数组取首个元素交给 `get_single_type`，再给结果拼 `[]`；对 object 直接返回 false。推断失败时有几条兜底路径：值为 null 且字段 optional，就把这个键从文档里抹掉；值为 object，跳过不建字段；值为空数组，也跳过。剩下的情况才看 `dirty_values`——若是 `REJECT` 或 `COERCE_OR_REJECT`，返回 400「Type of field is invalid」；否则（`DROP` 或 `COERCE_OR_DROP`）把键从文档里抹掉继续。注意这里的丢弃针对的是「整个字段类型无法识别」的情形，与后面 `coerce_*` 里的丢弃是同一套策略在不同层面的应用。

### AUTO 与 string* 的分叉

推断成功后，若 `test_field_type == AUTO`，直接把 `new_field.type` 设成推断出的 `field_type`（比如 `INT64`、`STRING`、`FLOAT[]`）；若不是 AUTO（即 `string*`），则粗暴地按「值是否为数组」映射成 `STRING_ARRAY` 或 `STRING`——不管原值看起来多像数字。这就是 `string*` 的语义：把所有落在通配范围内、类型未识别或显式要求的值，统一收编成字符串。场景 e 与 f 的差异只在于字段来源是 fallback 还是动态定义，落到代码上都是这同一个 if/else。理解这一分叉，才能解释为什么同一个值在 `auto` 下进数字索引、在 `string*` 下进 ART 词项索引。

### is_num_sort_field 自动开排序

推断完类型后，函数检查 `new_field.is_num_sort_field()`，若为真就把 `new_field.sort = true`。`is_num_sort_field` 只对 `INT32`、`INT64`、`FLOAT`、`BOOL` 这几类数值型返回 true。这意味着自动推断出的数值字段默认就能参与排序——省得用户再手动声明 sort。这是个便利，也是个隐性行为：一个本来只想过滤的数值字段，因为被推断成数值型而自动进了排序索引 `sort_index`，占用额外内存。`detect_new_fields` 最后把 `new_field` 塞进 `new_fields` 输出参数，供上层 `Collection::add` 触发 schema 变更与重建。

### validate_index_in_memory 的类型分派树

进入校验阶段，`Index::validate_index_in_memory` 先处理 `default_sorting_field` 缺失（非 UPDATE/EMPLACE 时缺默认排序字段直接 400），再遍历 `search_schema`。它先跳过 `id` 键，再对 optional 字段或 UPDATE/EMPLACE 操作中缺失的键 `continue`，对非 optional 字段缺失则报 400。optional 字段值为 null 时在 CREATE 路径被 `document.erase(field_name)` 抹掉（UPDATE 路径留到后面擦除，因为要保留键用于覆盖）。通过前置检查后，才进入按 `a_field.type` 的类型分派：字符串、INT32、INT64、FLOAT、BOOL、GEOPOINT 各走各的 `coerce_*`，数组字段进 `is_array()` 分支。这就是那棵决定脏值命运的类型判定树。

<figure class="wiki-viz" data-viz="typesense-coerce-call-chain" data-kind="sequence-diagram" data-title="validate_index_in_memory 到 coerce_* 的强转调用链"></figure>

### coerce_string 的强转规则

`coerce_string` 开头先按策略短路：`REJECT` 直接返回「must be a string」错误；`DROP` 时若字段非 optional 也返回错误，是 optional 则擦除字段（数组场景则用 `array_iter = document[field_name].erase(array_iter)` 删除单个元素并置 `array_ele_erased = true`）后返回 200。通过短路后进入实际强转：`is_number_integer` 用 `std::to_string((int64_t)item)` 转成十进制串，`is_number_float` 用 `StringUtils::float_to_str` 转成串，`is_boolean` 转成 `"true"` 或 `"false"`。无法转换的值（如 object）落到最后的 else：`COERCE_OR_DROP` 且 optional 就擦除，否则返回 400。注意 suffix 变量随 `is_array` 在「a string」与「an array of strings」之间切换，错误信息会区分标量字段与数组字段。

### coerce_int32_t 的强转与溢出检查

`coerce_int32_t` 的前置短路与 `coerce_string` 完全同构。实际强转分三种：`is_number_float` 用 `static_cast<int32_t>(item.get<float>())` 截断，`is_boolean` 把 true/false 变成 1/0，`is_string` 且 `StringUtils::is_int32_t(item)` 成立时用 `std::atol` 转成整数——字符串 `"123"` 就是这样被强转成数字 123、进而进 `num_tree` 数字索引的。末尾还有一段独有的溢出检查：若 `document[field_name].get<int64_t>() > INT32_MAX`，optional 字段在 `DROP` 或 `COERCE_OR_REJECT` 下被擦除，否则返回 400「exceeds maximum value of int32」。这段检查把「能转但放不下」与「根本转不了」区别对待。

### coerce_int64_t 与 coerce_float 的差异

`coerce_int64_t` 与 int32 版本几乎一样，区别在于字符串判定换成 `StringUtils::is_int64_t`、转换用 `std::atoll`，且没有上界溢出检查（int64 已是最大整型）。`coerce_float` 接受 `is_string` 且 `StringUtils::is_float` 的值，用 `std::atof` 转成浮点；`is_boolean` 转成 1.0/0.0；整数因为 `is_number()` 判定为真，在 `validate_index_in_memory` 的 `a_field.type == FLOAT && !is_number()` 判断里根本不会进强转，直接被当成合法值——源码注释明确写着「using is_number allows integer to be passed to a float field」。这正是宽松入口的体现：整数喂给 float 字段不算脏值。

### coerce_bool 与 coerce_geopoint 的边界

`coerce_bool` 只接受两种强转来源：整数 1 或 0 变成 true/false；字符串经 `StringUtils::tolowercase` 后精确等于 `"true"` 或 `"false"`。字符串值为其他内容时直接返回 400，不受 `COERCE_OR_DROP` 影响——源码在这里提前 return，没有走通用的擦除分支。`coerce_geopoint` 要求值是两元素数组，逐个把字符串元素用 `StringUtils::is_float` 判定后用 `std::stof` 转成浮点；若转完仍不是数值，再按 `COERCE_OR_DROP` + optional 决定擦除还是报错。地理点的数组长度检查在 `validate_index_in_memory` 里先行完成（不是两元素直接 400），`coerce_geopoint` 只负责元素类型的转换。

### 数组字段的逐元素强转与迭代器维护

当 `a_field.is_array()` 为真，校验函数遍历 `document[field_name]` 的每个元素，置 `array_ele_erased = false`，按数组元素类型调用对应的 `coerce_*`（`is_array = true`）。每个元素强转后检查 `array_ele_erased`：若为真说明该元素被删除、迭代器已被 `coerce_*` 重新赋值，不能再 `it++`；否则正常推进。这段迭代器维护是整套强转逻辑里最容易出错的地方——如果元素被删后仍然推进迭代器，会跳过下一个元素甚至越界。数组字段与标量字段共用同一批 `coerce_*` 函数，靠 `is_array` 布尔量和 `array_iter` 迭代器区分操作对象是整个字段还是单个元素。

### DROP 与 COERCE_OR_DROP 的 optional 门控

每个 `coerce_*` 开头都有同一段逻辑：`if (dirty_values == DROP)` 时先看 `a_field.optional`，非 optional 就返回 400；最后 else 分支里 `COERCE_OR_DROP` 也先检查 optional。这条门控在所有六类强转函数里逐字重复，形成一条铁律：丢弃只发生在 optional 字段上。原因很实际——必填字段是 schema 对用户的承诺，若被静默丢弃，后续索引里这个字段永远缺席，查询与 facet 结果会出现不可解释的空值。因此 `DROP` 的真实语义是「丢弃那些本来就可有可无的脏字段」，而不是「无条件吞掉所有脏值」。

### parse_dirty_values_option 的默认值决策

`Collection::parse_dirty_values_option` 把请求里的字符串参数（来自 `core_api.cpp` 的 `dirty_values` 查询参数）转成枚举：先 `StringUtils::toupper`，再 `magic_enum::enum_cast<DIRTY_VALUES>`。若参数合法就取值；若参数为空字符串，就按集合配置决策——`fallback_field_type.empty() && dynamic_fields.empty()` 时返回 `REJECT`，否则返回 `COERCE_OR_REJECT`。这个默认值让「静态 schema 集合」采取严格策略、「开了自动推断的集合」采取宽容策略。理解它能解释一个反直觉现象：同样一条脏文档，在没开自动推断的集合里被拒，在开了 `auto` 的集合里却被强转入库。

### 从请求到强转的完整调用链

把整条链串起来：`core_api.cpp` 取出 `dirty_values` 参数交给 `Collection::parse_dirty_values_option`；`Collection::add` 用 `to_doc` 解析 JSON 并分配 `seq_id`，构造 `index_record`；若开了自动推断就调 `detect_new_fields` 补 schema；随后 `batch_memory_index` 在分片线程里调 `validate_and_preprocess`，后者对每个 `index_record` 调 `validate_index_in_memory`；强转就地改写 `record.doc`；通过校验的文档才进入 `index_field_in_memory` 写各类索引。强转发生在校验与写索引之间这道关口，是文档入库前最后一次「整容」机会。这条链也解释了为什么强转后的值会被分词、facet、sort 全部看见——它们在强转之后才执行。

## 一次操作里数据怎么变

把视角从「代码怎么分派」切到「一条文档沿着管线走一遍发生了什么」，能更直观地看清强转的时序与副作用。下面用一条具体文档把推断、校验、改写、索引四步串起来。

### 场景设定与进入管线

假设 schema 声明了三个字段：`title: string`（非 optional）、`price: float`（optional）、`age: int32`（非 optional），`dirty_values` 配成 `COERCE_OR_DROP`。一条文档 `{"id": "1", "title": 123, "price": "19.9", "age": "abc"}` 进来，逐字段走一遍。`id` 键在校验里被直接跳过，由 `Collection::to_doc` 负责分配或解析 `seq_id`；其余三个键都要过 `validate_index_in_memory` 的类型分派。

### title：整数被改写成字符串

`title` 是 string 类型，值 `123` 是整数，不匹配，进 `coerce_string`。策略是 `COERCE_OR_DROP`，`123` 是 `is_number_integer`，被 `std::to_string` 改写成 `"123"`，强转成功，字段保留。文档里此刻 `title` 已经是字符串。注意这里没有走 `DROP` 擦除路径，因为 `COERCE_OR_DROP` 优先尝试强转——只有当值根本转不动时才考虑丢弃。

### price：字符串被改写成浮点

`price` 是 float 类型，值 `"19.9"` 是字符串，不匹配，进 `coerce_float`。`'19.9'` 满足 `StringUtils::is_float`，被 `std::atof` 改写成浮点数 `19.9`，强转成功，字段保留。后续 `index_field_in_memory` 会用 `float_to_in64_t` 把它编码进 `num_tree`，同时因为 float 是 `is_num_sort_field`，还会写进 `sort_index`。这条链说明强转结果会同时影响过滤索引与排序索引，而不只是一处。

### age：转不动且必填，整条文档被拒

`age` 是 int32 类型，值 `"abc"` 是字符串，不匹配，进 `coerce_int32_t`。`StringUtils::is_int32_t("abc")` 不成立，落到 else 分支：`COERCE_OR_DROP` 且 `age` 非 optional——门控触发，返回 400，整条文档索引失败。注意这里不是「丢弃 age 字段、保留其余」，而是整条文档被拒：因为 `age` 非 optional，策略不允许静默丢弃。若把 `age` 声明成 optional，同样输入会被擦除 `age` 键，文档的 `title` 与 `price` 仍正常入库。这个对比正是 optional 门控的实际意义，也说明强转是逐字段决策、但失败会上升到整条文档级别。

### 改写后的值才被后续阶段看见

假设 `age` 被改成 optional（或输入换成可解析的 `"25"`），通过校验的文档进入 `index_field_in_memory`：`title` 的字符串 `"123"` 被分词器切成词项写进 ART，`price` 的 `19.9` 被编码进 `num_tree`，被擦除的字段在任何索引里都不留痕迹。磁盘上存回 RocksDB 的也是这份改写后的文档——用户当初提交的原始值就此消失。这条「改写—索引—落盘」的顺序，是理解「强转不可逆」的关键。

<figure class="wiki-viz" data-viz="typesense-dirty-value-fate" data-kind="state-diff" data-title="同一条脏文档在 DROP 与 COERCE_OR_DROP 下的两种下场"></figure>

## 关键取舍

**强转换来的宽容，代价是数据变形。** `COERCE_OR_*` 让上游不必严格对齐 schema，但改写是原地发生的——文档入库后的值与用户提交的值不再一致。用户搜 `"123"` 命中的是字符串字段，但原始提交是整数 `123`，这类「变形」在审计与回溯时无法从存储里还原，因为磁盘上存的是改写后的 `doc`。

**自动推断的便利，代价是首值定类型的脆弱。** `auto` 只看第一条可解析值的物理类型，一批数据里若第一条 `price` 恰好是空字符串或 null，字段可能被跳过或定错类型，后续文档全部跟着这个初始决定走。这种"先到先得"的策略把类型治理的责任推给了数据导入顺序。

**逐字段逐元素强转换来的精细，代价是实现的重复。** 六个 `coerce_*` 函数各自重复一遍策略短路与 optional 门控，数组分支还要维护迭代器。这种重复让逻辑清晰可控，但也意味着任何策略调整都要同步改六处——源码里这些函数高度同构，就是这种取舍的痕迹。

**丢弃只作用于 optional 字段，是对查询正确性的保护。** 若允许必填字段被静默抹掉，facet 与 sort 索引里会出现无法解释的缺席值。宁可返回 400 让用户显式修正，也不吞掉脏值——这条原则让 `DROP` 的语义收窄成「丢弃可缺省字段的脏值」，而不是「宽松模式」。

## 边界与常见误解

1. **误解：「auto 字段里的 \"123\" 一定进字符串索引。」** 源码里 `get_single_type` 对 `is_string()` 才判 `STRING`，对 `is_number_integer()` 判 `INT64`。`auto` 看的是 JSON 值的物理形态——真正的整数 123 会被推断成 `INT64` 并进 `num_tree`；只有字符串 `"123"` 才是 `STRING`。而若 schema 写死成 `int32`，字符串 `"123"` 又会被 `coerce_int32_t` 用 `is_int32_t` 判定后强转成数字 123。**类型由 schema 与值的物理形态共同决定，不是由值的字面外观决定。**

2. **误解：「配成 DROP 就会无条件丢掉所有脏值。」** 每个 `coerce_*` 开头都检查 `a_field.optional`，非 optional 字段的脏值在 `DROP` 下照样返回 400。丢弃只对 optional 字段生效。

3. **误解：「强转会保留原值，只是加个类型标签。」** `coerce_*` 接收 `nlohmann::json&` 引用并原地改写，`"19.9"` 变成 `19.9`、`true` 变成 `1`。改写后的值才被分词、facet、sort，原值在内存与磁盘里都不复存在。

4. **误解：「int32 字段收到大数会被截断成 int32 最大值。」** `coerce_int32_t` 有专门的溢出检查：`> INT32_MAX` 时 optional 字段在 `DROP`/`COERCE_OR_REJECT` 下被擦除，否则返回 400「exceeds maximum value of int32」，从不静默截断。

5. **误解：「coerce_bool 接受任意大小写或任意字符串。」** `coerce_bool` 先把字符串转小写，只接受精确等于 `"true"` 或 `"false"` 的值，其余字符串直接 400，不受 `COERCE_OR_DROP` 门控影响——这是布尔强转比其他类型更严格的地方。

6. **误解：「数组字段里一个坏元素会毁掉整条文档。」** 数组走逐元素强转，坏元素在 optional 条件下可被单独擦除（置 `array_ele_erased` 维护迭代器），其余元素照常入库。是否上升到整条文档失败，取决于该字段是否 optional。

## 源码落点

类型常量与谓词在 `include/field.h` 的 `field_types` 命名空间与 `field` 结构（`get_type`、`get_single_type`、`is_auto`、`is_dynamic`、`is_string_or_array`、`has_valid_type`、`is_num_sort_field`）。推断入口在 `src/collection.cpp` 的 `Collection::detect_new_fields`（六种场景注释、`regex_match` 动态匹配、`AUTO`/`string*` 分叉）与 `Collection::init_index`、`Collection::parse_dirty_values_option`。校验与强转在 `src/index.cpp` 的 `Index::validate_index_in_memory`（类型分派树）与 `coerce_string`/`coerce_int32_t`/`coerce_int64_t`/`coerce_float`/`coerce_bool`/`coerce_geopoint`。策略枚举 `DIRTY_VALUES` 与 `index_record` 在 `include/index.h`，`COLLECTION_FALLBACK_FIELD_TYPE` 在 `include/collection.h`。相关测试见 `test/collection_all_fields_test.cpp` 的 `parse_dirty_values_option` 用例。

## 参考

- [Typesense Schema 官方文档：字段类型与 auto](https://typesense.org/docs/guide/schema-design.html)
- [Typesense 导入文档参数：dirty_values 语义](https://typesense.org/docs/api/collections/documents.html#import-documents)
- [Typesense GitHub 源码](https://github.com/typesense/typesense)

## 与主核 / AI 的关系

schema 推断与脏值强转是索引写入的入口守门人：它决定了后续所有子索引（ART、num_tree、geo、facet、sort）拿到的是什么样的值。对 AI 检索场景而言，向量或嵌入字段常以数组形态喂入，若 schema 声明为 `float[]` 而上游传入数字字符串，正是 `coerce_float` 在数组分支里逐个改写，才让嵌入向量能进 `num_tree`。理解这一层，才能解释为什么同样一份含脏值的知识库文档在不同 `dirty_values` 配置下，召回结果会出现字段级别的差异。
