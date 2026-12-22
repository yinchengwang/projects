---
project: elasticsearch
feature: mapping-json-to-field-tree
title: Mapping 的解析：从 JSON 映射到字段定义树、查找表与文档语义
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/mapper/MappingParser.java
    symbols: [MappingParser, parseToBuilder, convertToMap, checkNoRemainingFields, parse]
  - path: server/src/main/java/org/elasticsearch/index/mapper/MappingBuilder.java
    symbols: [MappingBuilder, merge, mergeWith, build, toXContent, normalize]
  - path: server/src/main/java/org/elasticsearch/index/mapper/RootObjectMapper.java
    symbols: [RootObjectMapper, parse, processField, parseDynamicTemplates]
  - path: server/src/main/java/org/elasticsearch/index/mapper/ObjectMapper.java
    symbols: [ObjectMapper, TypeParser, parseObjectFields, parseObjectOrDocumentTypeProperties, parseProperties]
  - path: server/src/main/java/org/elasticsearch/index/mapper/MapperService.java
    symbols: [MapperService, merge, doMerge, mergeBuilders, updateMapping, isNoOpUpdate, newDocumentMapper, parseMapping]
  - path: server/src/main/java/org/elasticsearch/index/mapper/DynamicMappingUpdateMerger.java
    symbols: [DynamicMappingUpdateMerger, add, merged, identicalWhereOverlapping, definesNothingNew]
  - path: server/src/main/java/org/elasticsearch/index/mapper/DocumentMapper.java
    symbols: [DocumentMapper, parse, mappingLookup]
  - path: server/src/main/java/org/elasticsearch/index/mapper/MappingLookup.java
    symbols: [MappingLookup, fromMapping, fieldMappers, objectMappers, getMapper, getFieldType]
  - path: server/src/main/java/org/elasticsearch/index/mapper/DocumentParser.java
    symbols: [DocumentParser, parseDocument, parseObject, parseObjectDynamic, parseValue, parseDynamicValue, parseNullValue, getLeafMapper, createDynamicUpdate]
  - path: server/src/main/java/org/elasticsearch/index/mapper/FieldMapper.java
    symbols: [FieldMapper, parse, parseCreateField, IGNORE_MALFORMED_SETTING, COERCE_SETTING]
---

# Mapping 的解析：从 JSON 映射到字段定义树、查找表与文档语义

## 先讲个场景

用户提交索引映射：一个对象下面有文本字段和子对象，文本另有一个关键字子字段，查询时还希望通过运行时脚本按价格计算区间。映射 JSON 只是入口，后续写入和查询必须从它获得稳定的字段类型、全路径、分词方式、值提取规则与对象边界。不能每处理一个文档值都重新遍历 JSON 并问“它像数字还是字符串”，也不能把文档内携带的可选属性全过滤掉，因为合法的未映射字段可能由动态模板决定类型。于是 Elasticsearch 在索引创建、更新或恢复时把映射源码变成可由类型解析器构建的定义；在运行时，另一套文档解析器拿当前定义查询一个字段应交给谁处理。这两段读同一个词，却输出完全不同的对象。

若每次写入都从配置文本重新认出字段类型，再处理局部策略与前级约束，便难以让模板和限额检查维持统一顺序。单留一张扁平字典又容易丢掉 `nested` 子文档、带点号的键和子对象字段的边界。因此，要把配置构建和单份文档的定向处理分开。

<figure class="wiki-viz" data-viz="es-mapjson-machine" data-kind="step-machine" data-title="映射 JSON 成为字段定义树的步骤"></figure>

### 从映射定义到单个请求值

映射更新由构造器确认有哪些数据路径，并为每条可用路径建立可查询、可解析的定义；每次写文档沿该份输入走到相应定义，返回该条目的字段值与映射材料。后者无需再次处理完整配置，也不会因为一个未知键，就把整份映射重新创建。准确区分这两个入口，是读懂下面的定义树和查找表的关键。

## 一句话职责

Mapping 的解析把索引的映射配置变成可验证、可合并、可序列化的字段定义树，并以此为文档解析和查询提供按路径与类型分派的结构，而不是把配置文本保存在原处让每个请求临时解释。

## 机制是什么

### 从配置字节到可执行定义要经过哪些表示

`MappingParser` 先把 `CompressedXContent` 转为普通键值结构，`RootObjectMapper.parse` 及 `ObjectMapper.TypeParser` 消费根对象、对象字段、叶字段和类型专属参数。类型解析器经 `MappingParserContext.typeParser(type)` 查注册的 `Mapper.TypeParser`，每个类型识别自己的配置并返回相应 `Mapper.Builder`。配置参数能否识别、最后如何构建映射器、查找时如何解释路径，分别落在这些不同职责中。

配置中的 `properties` 是显式字段字典，`type` 决定构建器，子对象的 `properties` 再次递归。解析会消费识别过的配置键，再由这些 builder 构造 `RootObjectMapper`、字段映射器和元数据映射器，根据路径、对象及嵌套关系建立查找表，供文档解析使用。配置也依赖索引上下文，例如字段深度超限、或所选索引模式不支持某项功能，都会在相关入口被拒绝。

### 配置解析与文档解析是两个分工

配置树由 `MappingParser` 和 `MappingBuilder` 产出。写到字段值时执行 `DocumentParser`：先开输入 token 和 `RootDocumentParserContext`，按当前对象定位映射器；已知字段调用 `FieldMapper` 解析值，未映射字段进入动态规则。输出是 `ParsedDocument`，持有文档身份、路由、源材料和原生 `LuceneDocument`，并带回可选的动态映射增量。这些定义成了处理文档的决策表，而不是预先打包全部输入数据；配置构建器不处理某个提交文档，文档解析器也不替代发布配置的 `MapperService`。

### 活动映射是快照，不等于可编辑的 Builder

`DocumentMapper` 持有 `mappingLookup`、`mappingSource` 和 `documentParser`。`MappingLookup` 是搜索和解析采用的，注释称之为通常不可变的视图，里面有 `fieldMappers`、`objectMappers` 及派生字段类型表。映射配置被接进索引时，`MapperService` 的合并与构建会换出 `DocumentMapper`；旧 reader 或拿着旧 `MappingLookup` 的操作继续按它们拿到的引用解释，不必因另一个请求更新字段而改变中途规则。动态增量还可能先在请求间协商和验证，再进入索引映射，不能把它当成本次文档必须已经写入成功。

### 静态类型与动态规则都进入同样的生产路径

动态模板不是“未知就存原文”的注解。`dynamic_templates` 将匹配条件与构建参数保存在根映射，文档解析时为新字段选一个 `Builder`；局部 `dynamic:false`、`strict`、`runtime` 分别控制不同动作。可能新增的 mapper builder 汇集为 `createDynamicUpdate` 写出的压缩映射；重写文档值后仍可适用已有定义，不必立刻重新解析整个配置树。运行时字段则让搜索期可计算，不等同于在 Lucene 写入新的倒排表。

## 数据结构长什么样

### 四层对象各自的拥有者

字段配置树的根是 `RootObjectMapper`。根控制 `dynamic`、日期探测、模板；带 `getMappers()` 的 `ObjectMapper` 是内部节点，`FieldMapper` 子类负责叶字段，`MetadataFieldMapper` 管理内建元数据字段。这是可能的树，不是每个对象都必须同时具备每一种节点。`TextFieldMapper` 可拥有同值子字段，例如 `fields` 下配置的 `keyword`。字段的全路径由节点和路径规则生成，`fieldMappers` 是按全名的索引；两者位置不同，不能因此把子字段从对象树里直接删去。

### 三种可见产物

| 产物 | 主要所有者 | 读者和截面 | 能做与不能做 |
|---|---|---|---|
| 配置定义树 | 已构建的 `Mapping`；可变阶段是根及字段的Builder | 建定义、序列化、计算 paths | 不是本进程里文档值的结果集合 |
| 查找表 | `MappingLookup` 的 `fieldMappers`、`objectMappers` 等 | 一次解析、查询使用时拿到 | 可按完整路径查找，不能拿它代替原本父子树 |
| 运行时材料 | `ParsedDocument` 与动态增量 | 本次文档解析输出、后续写入与映射协调 | 把文档交给引擎，不等同于更新配置 |

配置映射的 `MappingBuilder` 把 `rootBuilder`、`metadataBuilders`、`_meta` 分开持。`_meta` 是用户元数据，不是普通字段定义；构建器把它交给 `Mapping` 以便存储与序列化，却没有按普通 `properties` 子节点来建索引。`MappingLookup.fromMapping` 从已构建对象创建路径索引。`fieldMappers` 注释为全字段名到 mapper 的映射；`objectMappers` 与 path 查询一起支撑动态解析。查找表的键是逻辑全路径，不用把 `.` 当作跨对象边界的全局分隔保证。

### 对象解析时的上下文是另一棵树

`DocumentParserContext` 的父子态跟输入位置、当前嵌套对象、忽略字段与动态构建材料有关；`RootDocumentParserContext` 在文档入口创建。`DocumentParser` 通过 `context.path().add(currentFieldName)` 与 `remove()` 记当前对象路径，而 `createNestedContext` 区分 `nested` 的独立文档实例。`XContentParser` 是输入的游标，上下文先是它的读取策略和记账，不是保存整份文档的树。相同对象路径可能被处理成根文档字段、独立子文档或嵌套文档的某个子路径，可见性取决于映射边界。

### 从配置词表映射到操作

`dynamic` 不是索引类型的同义词。对象上的 `dynamic` 决定出现未知子字段时的规则，`enabled:false` 不建可搜索值，对象 `subobjects:false` 涉及组织形态与点号路径的处理，`doc_values:false` 等会改变相关字段的写入和搜索能力，却不把字段从定义中删除。设置 `coerce` 和 `ignore_malformed` 也不是同一个开关；例如非法数字究竟由 `FieldMapper.parse` 拒绝还是因 `IGNORE_MALFORMED_SETTING` 忽略，是值解析阶段由有效索引设置与字段选项共同决定的。

## 怎么实现的

### 一、外部映射先解成可检查的键值数据

`MappingParser.convertToMap` 经 `XContentHelper.convertToMap` 读取压缩源码，产出普通映射；`parseToBuilder` 根据来源与传入类型解包根名，并取得针对 `MergeReason` 的 `MappingParserContext`。解包后才是 `RootObjectMapper.parse` 处理的根节点。解析失败、类型名不能成立，以及非旧式兼容索引延续的未知参数，会被在配置构造阶段拒绝或辨识，无论在进入构建器前还是之后，都不是通过动态规则蒙混过去。

### 二、根节点先分类，再决定谁处理

`RootObjectMapper.parse` 读 `subobjects`，建立根 `Builder`，并给上下文设置 `sliceEnabled` 与 namespace validator 等信息。它逐个检查根键：`parseObjectOrDocumentTypeProperties` 与 `processField` 识别动态开关、日期探测、数字探测、动态模板、运行时字段等；不是所有配置都是 `properties` 的子项。若需要建树，根 `processField` 处理 `properties`，对象解析器逐键 `validateFieldName`、检查长度，再按 `properties` 或显式 type 识别子对象。根自身的一些约束、子对象约束与某字段类型自身参数必须分别在各自 parser 里消费。

### 三、按类型选择构建器并保留字段命名

`ObjectMapper.TypeParser.parse` 增加映射对象深度计数，解析 `subobjects` 并创建节点，结束后减计数。`parseProperties` 从节点取 `type`；只有 `type` 不存在时，源码才看 `properties` 或单键 `enabled` 这类可推导信息。没有可推导类别时抛出 `No type specified for field`。若类型不在此索引的解析上下文或插件中，由 `parserContext.typeParser` 查不到，抛类型不存在提示。这里的 `properties` 判为对象的线索与“对象中声明了哪个字段”不同，前者在映射构造时处理，后者在文档输入时处理。

### 四、子字段、点号名与递归树不是同一种结构

走到叶字段后，该类型 parser 的职责包括自己的数据约束、multifields 等构建关系。对象 `properties` 中既可看到嵌套的 `properties`，也可能出现点号名称；源码按 `subobjects` 是否启用决定是否把点号部分构造成中间对象。点号字段名与普通对象显式嵌套的配置语法，在构建拓扑上需要协调，查询 `getMappers()` 与对象路径时不能假设都是同一层。`mapperService` 在建立 lookup 时处理合并后的路径与类型冲突，不能手工跳过解析就向同一个查找表塞两套不相容节点。

### 五、模板和解析器上下文不是一张配置表

`RootObjectMapper.parse` 的 `dynamic_templates` 调 `parseDynamicTemplates`，后者从数组读取有名字的 `match`、`mapping` 等参数，创建 `DynamicTemplate` 并校验。`dynamic_date_formats`、`date_detection`、`numeric_detection` 也进入根构建器，供后续文档处理动态类型推断。模板匹配是文档到来时的决策信息，不是预先把所有可能的字段名展开；存在模板也不意味着字段立刻被创建，它还需要实际值、当前动态模式与创建结果进入映射更新协调。根不能单独配置全体 source 保留的非法组合，特定对象规则还有自己的 `validateDynamicFlattened` 检查。

### 六、元数据与新映射中的未知关键字

`MappingParser.parseToBuilder` 随后捡取自身负责的元数据字段并删除对应节点。映射正文与元数据、`_meta`、普通字段不是同一集合，不能拿递归遍历 `properties` 的结果当整个索引状态。`_meta` 专门取出，响应和序列化顺序考虑后传递下来，缺少 `removed` 时有空表示。现代非 legacy 索引最后经 `checkNoRemainingFields`，让不明的根或字段参数报错；这是处理配置拼写错误，不是拒绝应用以后才出现的一个文档属性。旧索引可保留并忽略不认识的额外定义，不过这是恢复兼容条件，不应外推给新建索引。

### 七、构建器把定义变成类型对象

`parseToBuilder` 只负责得到可变定义，还不打开数据 reader。`MappingBuilder.build` 经 `rootBuilder.build` 构造根及子映射器，并验证元数据构建器依赖根的条件，再构造 `Mapping`。对非恢复原因，构建前后还有规范化序列化一致性断言，捕获构建过程意外改写配置的问题。正式构建路径的语义来自各类型的创建与验证方法，不是把原始 JSON 包在根下就算完成。`MapperService.newDocumentMapper` 接着建立 `DocumentMapper` 和 `MappingLookup`，再调用映射校验；跨字段、元数据相关的检查在表已建成后仍有机会拒绝它。

### 八、热更新先合并再构建

`MapperService.merge` 先检查是否和现有源码字节完全相同，`isNoOpUpdate` 会按给定原因试算组合是否真的没变化。`mergeBuilders` 把已有 builder、输入转换出来的 builder、merge reason 与剩余字段预算带到 `RootObjectMapper.Builder` 的合并逻辑；多份来源还可以先在原始映射层合并，再走一次解析。`MappingBuilder.mergeWith` 合并根、元数据与 `_meta`，其中 `_meta` 在索引模板场景采用 `mergeDefaults`，普通更新不能一律当重叠字段逐项加成。只有合并后能构建出通过校验的新快照，才由 `MapperService` 换到 `this.mapper`；不是在旧可查询对象里改掉一行的字段类型。

### 九、恢复读入与现场主动更新原因不同

`MapperService.updateMapping` 收到集群状态的 `newIndexMetadata`，映射版本没变就立即返回；否则按 `MAPPING_RECOVERY` 的原因解析、构建并发布。注释说明主节点已做验证，这里跳过字段上限、集群特性等依赖完整集群视图的前置检查。`MappingParserContext` 另外承载类型注册表、索引版本、设置和 namespace validator；同一层 JSON 在不同环境下得以有不同的合法解释。例如 `dynamic:runtime` 在当前模式不支持时会被拒绝。因此解析器不是在脱离环境的 JSON Schema 上生成一棵通用树。

### 十、文档解析先查上下文，再看输入值与未知策略

`DocumentParser.parseDocument` 先检查源不是空，解析器位于起始，检查 metadata mappers，再进入根对象。`getLeafMapper` 优先用当前对象的 mapper；未找到时，若有同名运行时字段则给出不写倒排表的处理者。未映射的普通值进入 `parseDynamicValue`：取局部解析的 `dynamic`，`strict` 经 `ensureNotStrict` 报 `StrictDynamicMappingException`，`false` 会先检查路由路径约束并按 source 保留能力采集或跳过；`runtime` 不只创建索引字段，`true` 则先看模板推断。配置存在而值类型不匹配时，先按确认的字段处理者解析，不因“看起来更像反字段类型”就转给另一个动态模板。

### 十一、动态字段的创建和账目如何进入下一次更新

`getDynamicMapper` 返回实际处理者，`addDynamicMapper`、`getDynamicMappers` 属于文档解析上下文，保存待上报的 builder；`createDynamicUpdate` 在完成后将这些与动态运行时字段取回，借根 builder 输出映射。`addDynamicRuntimeField` 把动态运行时候选保存在解析上下文，稍后交给构建器，不一定先加到已确认的索引表中。`MappingLookup` 面向当前确认的映射，文档上下文有自己的未发布材料。若子字段是对象或 nested，解析器先验证新路径的组织方式，再决定文档值应在哪个文档实例写入，不能在顶层直接对任何子路径建叶字段。

### 十二、值、空槽位与运行时字段的分支

`parseValue` 在找到 mapper 后调用字段执行路径。`FieldMapper.parse` 先核对单值要求和必需字段，再调 `parseCreateField`，后面的多字段分支还可能运行在同一值上，并最终返回 `ParseResult`。`parseNullValue` 对映射字段执行它的空处理，对未知字段则按动态规则走，在可达的 flattened 分支中会 `UnmappedSinkFieldMapper.absorb` 以保留列式位置。

这里的 `getLeafMapper` 若找不到普通字段而找到运行时字段，会给一个不建倒排的 no-op 处理者，值可在源保留需要时被采集。当前上下文同时能记录被忽略字段与元素失败，供元数据 mapper 写回的 `_ignored` 字段使用。文档入口最后还有索引时间脚本、必需字段、数组偏移和元数据处理，完成之后才回报给 `ParsedDocument`。因此 `parseCreateField` 是值生成的主要入口，却不是整个文档不变量检查的唯一位置。

<figure class="wiki-viz" data-viz="es-mapjson-layout" data-kind="struct-layout" data-title="映射定义树、查找快照和解析上下文的布局"></figure>

### 字段路径、类型表和动作表是不同索引

`MappingLookup` 在 `fieldMappers` 中不仅存普通叶字段，也会接入字段别名和处理 source 的 pass-through 条目；因而 `getMapper` 返回的处理者不一定是具体 `FieldMapper`，还要按它的职责区分。另建的 `fieldTypeLookup` 提供搜索所需字段类型，索引时的 `indexTimeLookup` 可以排除运行时字段，二者不能混当同一个字典。`Mapping.EMPTY` 可以作为真正无字段的测试和辅助建表样本，但不是实际文档解析的完整环境：此时没有有效的设置、分析器或可运行 parser。

对对象字段，`objectMappers` 让父路径与之对应；对根和元数据，单独的查找入口也能找到它们。例如 `DocumentParser.getMapper` 在根上下文先调用 `findMetadataOrRootMapper`，未找到时还要识别 `_unmapped.*` 这类保留前缀。源码这样处理是为了防止普通用户路径绕过 sink 的名称限制。可见索引中的全名字典并非仅凭 `properties` 就可以一项项复现，保留名和特殊节点要在各自入口受约束。

### 构造层与执行层各自的完成条件

对于定义侧，只有映射已合并、已校验且对应版本成为可用快照，才应把新类型介绍给后续查询。已构造一个 builder、生成一段归一化文本或返回预检结果，都不足以说明该定义已经进入写入路径。对于文档侧，只有这份输入正确找到字段处理者、完成值解析和必要的多字段处理，才能在当次响应里看到字段结果与源的产物。动态报告若产生，也必须走相应的发现路径，而不能把所在请求的可选数据当作已持久化的配置。

## 一次操作里数据怎么变

以小例追踪创建索引映射之后接到一条文档。假定映射声明价格对象并启用了可推断数字的规则；每次操作都应遵守真实索引模式和预算，这里的字段名只是说明输入步骤。

| 时刻 | 定义侧的对象 | 查找/当前文档 | 下一步看到的 |
|---|---|---|---|
| 收到配置文本 | `MappingParser` 解析来源，暂存可变 builder 树 | 尚无此次构建的读取快照 | 配置解析的高峰不等于数据已入库 |
| 定义构建、发布 | 合并与验证完成，换成新的 `DocumentMapper` 和 `MappingLookup` | `price.amount` 作为已确认类型，取得权威解析器 | 新写入和之后取出的映射能看到类型 |
| 同一映射下的文档值 | 已知路径交给字段 mapper；已知对象下的未知键才走局部动态规则 | 输入解析器持路径，生成倒排值、存储值或字段数据 | 发生的是一次文档处理，不是把 `properties` 全部重写 |
| 待接受动态增量 | `createDynamicUpdate` 带出新字段候选和候选类型 | 索引映射不一定立刻包含新类型 | 动态更新要协调并通过后的定义才能用于以后文档 |

<figure class="wiki-viz" data-viz="es-mapjson-unknown-flow" data-kind="flow-chart" data-title="未知字段在文档解析中的分支"></figure>

### 多个提交如何变成一次映射更新

`MapperService.dynamicMappingUpdateMerger` 创建合并器时，剩余字段预算从当前 `MappingLookup` 算出。`DynamicMappingUpdateMerger.add` 先收集本次普通字段路径、组合字段路径与运行时名；`identicalWhereOverlapping` 检查重叠定义，任何新增普通字段路径命中已有字段、或新增运行时名与普通路径交叉，都被拒绝；`definesNothingNew` 则让重复的相同内容直接接受，不强行再并入。只有确实有新定义的输入，才解析 builder 并加入累计。

它只为连续已接受的文档合并：第一次拒绝后 `closed` 为真，后续不能越过它继续追加。`merged()` 能构建候选后返回压缩源码，但调用方仍需走索引更新路径发布。若不能形成成功映射更新，不能拿一个候选模板当成已完成配置。`add` 明确分开“无新定义”与“冲突拒绝”，避免把重复的同一字段报告当类型冲突，也避免把无效增量并入后文。这个合并器自身的接受与关闭规则，和跨节点的规则采纳还要区分：本地提议收敛或是被拒绝，不是数据节点在没有任何协调的情况下就能单独修改集群状态。

### 查找、分派和生成实际值

配置读取与文档值处理之所以互相配合，在于同一个全路径都能在类别、父子关系和设置中找到相应解释。一个对象下的未知键需要先知道是哪个对象的未知键，才能决定本地的 `dynamic` 与模板是否适用，不能把它从整份配置任意匹配到同名叶节点。查到对象后还是会向下处理每个键；查不到已知处理者时，才创建动态候选或选择忽略，因此查找是每层都发生的工作，不是一次覆盖全局的唯一结果。

如果遇到已定义字段，数值解析、分词字段构建或关键词子字段处理分别由对应字段调用自己的规则完成。普通叶字段可能有 doc values、索引字段与存储材料分别生成，同一原始值也可以进入多字段或 `copy_to`，这些行为共享当次值解析上下文。动态创建器只是在未映射分支给出新增候选，不会把值生成推迟到下一次请求。相反，运行时定义供搜索执行脚本，当前请求还会保存它需要还原的源材料；两者进入生命周期的路径不同。

下面的分支图仅追踪普通未知值；它把 `true` 与模板合并为同一格，实际模板可能按匹配结果改变推测类型、动态或对象选项。核心是看出“有字段定义时按类型处理，无定义时按对象局部策略处理”，而不是按 JSON 字面数据类型确定一个全局默认。冷暖色不同也不是对错标记，而是用于区分解析器将取值转成字段、保留材料或报告约束的不同去向。

## 关键取舍

### 递归配置产生有限、可验证的树

按显式对象结构递归，把 `properties` 的表与节点本身区分开，使查询可以定位字段、签名和父对象条件，也让类型解析器不必了解整个定义格式。代价是每层需要上下文、路径规范和限额，解析器要用 `MappingParserContext` 携带索引版本、模式与插件等环境。用扁平 Map 不保留父子时解析更便宜，但 `nested`、对象限制和搜索路径会失去边界信息。

### 原始文本留下可复述的证据，类型对象给出执行能力

`CompressedXContent` 保留用于字节对比、传输和可见响应，真实处理却交给构建出的映射器。这意味着 serializer 的规范顺序必须受到关注，恢复需要的结构与刚创建的配置并非只依赖字符串相同。维护两条表示要在变更时保持语义一致，换来查询与文档解析无需每次重建。

### 配置动态规则，而不是猜测任意 JSON

`dynamic_templates`、日期与数值探测、`dynamic` 为对象局部决定，使新字段的索引能力可以被协调与显式化，同一字段在不同文档中未必允许悄悄换成另一类型。动态输入方便接入，也带来字段上限和映射推进的成本；`dynamic:false`、`runtime` 和 strict 是不同取舍，并非“所有未映射数据都一定原文保留”这么简单。

## 边界与常见误解

**“映射 JSON 的解析就是在逐字段解析文档值。”** 错。`MappingParser` 把配置成为定义；`DocumentParser` 用 `MappingLookup` 在每次写文档时按 token 与路径分派。同一个 `properties` 一词分别出现在配置描述对象和文档描述数据中，处理对象不同。

**“某个字段没有 `type` 就一定错误。”** 根对象的属性与对象 `properties` 中的键有不同规则；后者可能从 `properties`、`enabled` 推断对象类别，否则才报缺 type。不要为所有结点补一个想当然的类型，sparse 配置和根级元数据各有解析分支。

**“未映射字段只要写了就一定报错或者一定原文删除。”** 动态模式按当前祖先和模板判断，有 `strict`、明确拒绝、转为运行时、创建普通映射或交给扩展 sink 等分支；配置中 `source_keep` 影响数据保留，不能拿 source 中存在值就推断它一定被倒排。

**“每次传入相同语义的 JSON，都必然跳过全部工作。”** 单份完全相同的源码在 `MapperService.merge` 能快速复用，`isNoOpUpdate` 另有序列化比较但会解析与核算生成结构。不同空白、顺序、多份来源组合或字段限额预算通过条件，不保证一路短路；也不要把预检当成已经提交了映射。

## 源码落点

| 源码路径 | 符号 | 入口 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/mapper/MappingParser.java` | `parseToBuilder`、`checkNoRemainingFields` | 认根、分派元数据、校验未知配置 |
| `server/src/main/java/org/elasticsearch/index/mapper/ObjectMapper.java` | `TypeParser.parse`、`parseProperties` | 对子对象递归、按类型找构造器 |
| `server/src/main/java/org/elasticsearch/index/mapper/RootObjectMapper.java` | `parse`、`processField`、`parseDynamicTemplates` | 根参数、模板与属性的拆分 |
| `server/src/main/java/org/elasticsearch/index/mapper/MappingBuilder.java` | `mergeWith`、`build`、`toXContent` | 合并、规范化及成型定义 |
| `server/src/main/java/org/elasticsearch/index/mapper/MapperService.java` | `merge`、`mergeBuilders`、`updateMapping` | 发布、动态候选与恢复路径 |
| `server/src/main/java/org/elasticsearch/index/mapper/MappingLookup.java` | `fromMapping`、`getMapper`、`getFieldType` | 不可变路径索引和字段类型查找 |
| `server/src/main/java/org/elasticsearch/index/mapper/DocumentParser.java` | `parseDocument`、`getLeafMapper`、`parseDynamicValue`、`createDynamicUpdate` | 文档的值处理与未知字段 |
| `server/src/main/java/org/elasticsearch/index/mapper/FieldMapper.java` | `parse`、`parseCreateField` | 类型处理规则进入实际输出 |

## 参考

- [Elasticsearch 源码](https://github.com/elastic/elasticsearch)：`MappingParser`、`ObjectMapper`、`DocumentParser` 与 `MappingLookup`。
- [Mapping 参数说明](https://www.elastic.co/guide/en/elasticsearch/reference/current/mapping-params.html)：字段、动态及对象配置概念；此页以当前源码分支可确认的分支为准。

## 与主核 / AI 的关系

主核可以借鉴这里的“配置构建与文档解析解耦”：catalog 负责拒绝不合法类型，写入路径按缓存好的字段解析器生成物理值，查询路径用同一份定义解释意义。变更字段类型时，不能只换 lookup 而让已经按旧格式生成的索引文件被新解析器解释；结构签名与旧 reader 的生命周期还要约束这一点。AI 排障先问错误是映射配置、字段值还是动态更新冲突，再查未知字段的父级 `dynamic`、模板与 source 保留设置；不要用一份模板或另一条请求的样例推断当前分片类型。
