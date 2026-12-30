---
project: bleve
feature: document-mapping
title: 文档字段与映射遍历
page_type: feature
schema_version: 2
refs:
  - path: document/document.go
    symbols: [Document, NewDocument, AddField, VisitFields, AddIDField]
  - path: document/field.go
    symbols: [Field]
  - path: mapping/index.go
    symbols: [IndexMappingImpl, MapDocument, determineType, FieldAnalyzer, AnalyzerNamed]
  - path: mapping/field.go
    symbols: [FieldMapping, Options, processString, analyzerForField]
---

<figure class="wiki-viz" data-viz="bleve-a02-document-mapping" data-kind="flow-chart" data-title="Bleve 文档字段与映射遍历：Field 自分析，选项压成位集"></figure>

## 一句话职责
把任意 Go 值按一份可 JSON 序列化的映射递归遍历成扁平的字段列表，并为每个字段决定它是否存储、是否索引、是否带词向量、是否进列存 —— 从而把「业务对象」翻译成「索引器能吃的文档」。

场景一：结构体 {Name, Age} 按默认映射变成两个 Field（text、number）。

场景二：嵌套对象 —— DocumentMapping.Nested 把子对象当成一个复合项。

场景三：把字段名设成自定义类型（_type 字段）—— determineType 按它的值选映射。

这一页讲三件事：Document 与 IndexMappingImpl（机制）、遍历与选项压缩（实现）、以及索引/存储两套开关（取舍）。

## 先讲个场景
### 为什么是「翻译」而不是「索引」

映射层只做一件事：把 Go 值变成字段列表。真正建倒排的是底层索引实现（scorch/upside_down）。于是同一份映射 JSON 可以被任何实现读 —— 映射与实现在结构上解耦。

### 可 JSON 序列化的映射

IndexMappingImpl 可以被 JSON 序列化往返 —— 这就是「新建索引时把映射存进内部键，打开时读回并 Validate」的基础。

### 场景四：把数组字段存成多值

Go 切片 { Tags: [a, b] } 映射后是同一字段名 Tags 的两个 Field —— ArrayPositions 记下它在数组里的下标（0 与 1），查询时能按位置过滤。

### 场景五：Dynamic 关闭后的字段被丢弃

映射里把某个对象设成 Dynamic=false，其中没显式声明的字段在 MapDocument 时被直接丢弃 —— 不报错、不入索引。

### 场景六：日期字段的格式

EventDate 用默认 rfc3339 解析失败、按 DateFormat 指定的 date_time_optional 成功 —— 格式名要在 DateTimeParser 注册表里存在。

### 场景七：高亮要用的映射信息

高亮时要知道字段用了什么分析器、是否存了 term vector —— 这些都在 FieldMapping 里，所以高亮与写入共用同一次映射。

## 数据结构长什么样
document.Document：一个文档 id、一串 Field、一串 CompositeField（典型是 _all）、一串嵌套子文档 NestedDocuments，加一个 indexed 标志。

Field 接口方法：Name、ArrayPositions、Options、Analyze、Value、NumPlainTextBytes、Size、EncodedFieldType、AnalyzedLength、AnalyzedTokenFrequencies。Analyze() 是字段自己做的 —— 字段持有名字、值、索引选项和可选的 analysis.Analyzer。

mapping.IndexMappingImpl：TypeMapping（文档类型 → 映射）、DefaultMapping、三个字段名约定（_type、_default、_all）、三个动态开关（StoreDynamic/IndexDynamic/DocValuesDynamic）、ScoringModel、CustomAnalysis。

DocumentMapping：Enabled、Dynamic、Properties（子路径 → 子节点）、Fields、Nested。FieldMapping：Type（text/number/datetime/boolean/geopoint/geoshape/IP/vector）、Analyzer、Store、Index、IncludeTermVectors、IncludeInAll、DateFormat、DocValues、SkipFreqNorm、Dims、Similarity。

### Document 的字段与遍历

Document 持有 id、fields（[]Field）、compositeFields（[]CompositeField）、nestedDocuments、indexed 标志。AddField 追加、VisitFields 按名字查、AddIDField 加主键字段。

### Field 接口的十来个方法

Name、ArrayPositions、Options、Analyze、Value、NumPlainTextBytes、Size、EncodedFieldType、AnalyzedLength、AnalyzedTokenFrequencies。其中 Analyze() 返回分析结果 —— 字段自己完成分词（持有 Analyzer）。

### IndexMappingImpl 的定义

TypeMapping（map[string]*DocumentMapping）、DefaultMapping、typeField（_type）、defaultType（_default）、defaultField（_all）、StoreDynamic/IndexDynamic/DocValuesDynamic、ScoringModel、CustomAnalysis —— 一份可 JSON 化的配置。

### DocumentMapping 的规则树

Enabled、Dynamic、Properties（子路径 → 子节点）、Fields（该路径上的字段映射）、Nested。Dynamic=false 时未声明字段被忽略 —— 就是「显式 declared 才索引」。

### FieldMapping 的叶子定义

Type（text/number/datetime/boolean/geopoint/geoshape/IP/vector）、Analyzer、Store、Index、IncludeTermVectors、IncludeInAll、DateFormat、DocValues、SkipFreqNorm、Dims、Similarity、VectorIndexOptimizedFor、SynonymSource、GPU。

### 选项位集

FieldMapping.Options() 把六个布尔折成 FieldIndexingOptions 的按位或。下游索引实现只看这一个整数，不用理解映射结构。

### CompositeField 与 _all

CompositeField 把内嵌字段列表合并成一个虚拟字段（典型是 _all）。它的值就是所有 IncludeInAll=true 的字段值拼接 —— 所以查询 default 字段能命中整个文档的内容。

### NestedDocuments

Document.nestedDocuments 是嵌套子文档（[]*Document）—— Nested 映射把子对象变成一个复合项，保留它的内部结构而不是压平成字段路径。

### ArrayPositions 的意义

ArrayPositions 记录字段值在数组里的位置 —— 让路径查询能找到具体元素。

### 映射的两种用途

同一份 IndexMappingImpl 既用于「写时翻译」（MapDocument），也用于「读时解释」（查询的字段解析、高亮、facet 的 key）。所以映射是读写共同依赖的单一真相。

### CustomAnalysis 的五类原始配置

字符过滤器、分词器、token 过滤器、分析器、日期解析器（另有同义词源）—— 它们的原始配置存在 CustomAnalysis 里，Validate 时逐个实例化。

### DefaultMapping 与类型映射的选择顺序

文档带 _type 字段时用 TypeMapping[_type]；否则用 DefaultMapping。determineType 负责这一步。

### 日期解析器的注册

日期字段的 DateFormat 指向 DateTimeParser 的名字（如 date_time_optional / rfc3339）；解析失败则该字段进不了索引。

### geohash 等特殊类型的字段

geopoint 字段的值是 [lon, lat] —— 映射后变成内部的 geohash/经纬度结构；geoshape 支持多边形。

### 字段名的约定

默认类型 _default、默认全文字段 _all、类型字段 _type —— 这三个常量出现在 IndexMappingImpl 上，可被配置覆盖。

### FieldMapping 的布尔开关

Store、Index、IncludeTermVectors、IncludeInAll、DocValues、SkipFreqNorm 六个布尔 —— 它们的组合就是字段的「行为模式」；SkipFreqNorm 让字段不进频率/位置统计（省空间）。

### DocumentMapping 的 Fields 与 Properties 的差别

Fields 是「这条路径自己的字段映射」，Properties 是「子路径的映射树」。同一个 DocumentMapping 可以同时有两者。

### FieldMapping 的布尔开关

Store、Index、IncludeTermVectors、IncludeInAll、DocValues、SkipFreqNorm 六个布尔 —— 它们的组合就是字段的「行为模式」；SkipFreqNorm 让字段不进频率/位置统计（省空间）。

### DocumentMapping 的 Fields 与 Properties 的差别

Fields 是「这条路径自己的字段映射」，Properties 是「子路径的映射树」。同一个 DocumentMapping 可以同时有两者。

## 一次操作里数据怎么变
MapDocument 递归遍历值：每遇到一个字段就按 FieldMapping 分析（AnalyzerNamed / analyzerForField），生成 Field；遇到子对象按 Properties 下钻。

FieldMapping.Options() 把六个布尔值（Store、Index、IncludeTermVectors、DocValues、SkipFreqNorm、IncludeInAll）折成 FieldIndexingOptions 的按位或 —— 下游所有索引实现只看这一个整数。

processString 是把字符串字段切成 token 的地方；analyzerForField 决定用哪个分析器（默认或具名）。

### 一次 MapDocument 的递归

依次处理：确定文档类型（determineType）→ 取模型 → 逐字段映射 → 字符串字段过解析器（processString）→ 得到 Field 列表。

### 一次字段名规则的匹配

字段名可以带点路径（a.b）—— Properties 树按路径下钻；没声明且 Dynamic=false → 该字段被丢弃。

### 一次日期/布尔/数字的类型转换

每个 FieldMapping 的 Type 决定值怎么解析：number → ParseFloat、datetime → DateParser、boolean → true/false、vector → []float32。

### 一次 _all 复合字段汇总

IncludeInAll=true 的字段会被汇总进 _all（默认字段）—— 它是 CompositeField，查询 default 字段时全库检索。

### 一次按名取映射的路径解析

字段名带点（user.name）时，Properties 树逐段下钻：先 user 再 name。中途某段没声明且 Dynamic=true → 用默认节点；Dynamic=false → 丢弃。

### 一次默认值填充

没指定 Analyzer 时用 DefaultAnalyzer（standard）；没指定 Similarity 时用 Scores 模型默认。

### 一次错误的兜底

值解析失败（比如 number 字段给了非数字）时该字段会被跳过（或报错，取决于配置）—— 这就是映射校验在写入时起作用的地方。

### 一次向量字段的映射

vector 类型字段的映射要带 Dims 与 Similarity（cosine/dot/L2），映射完会变成 []float32 进向量索引。

### 一次嵌套文档的递归

Nested=true 的映射下，遇到子对象时先生成一个嵌套 Document 再递归 —— 嵌套文档有自己的一套字段路径（相对父）。

### 一次 Dynamic=true 时的自动映射

未声明字段按值类型猜映射：字符串→text、数字→number、布尔→boolean、时间→datetime。这就是「动态映射」。

### 一次多值字段（数组）的展开

切片类型每个元素一个 Field；ArrayPositions 中的下标决定它在该字段的第几个位置。

### 一次空值/零值处理

Go 的零值（nil、空字符串）通常不生成字段 —— 除非映射显式要求（如 Store 允许存空）。

### 一次多值字段（数组）的展开

切片类型每个元素一个 Field；ArrayPositions 中的下标决定它在该字段的第几个位置。

### 一次空值/零值处理

Go 的零值（nil、空字符串）通常不生成字段 —— 除非映射显式要求（如 Store 允许存空）。

## 边界与常见误解
本页只是翻译：不负责倒排索引与存储字段的实际落盘（那是 segment 的事）。

映射了字段不等于索引了字段：Index=false 时只存不索引；Store=false 时连原值都不存。

Dynamic 关闭后，未在 Properties 里声明的字段一律忽略 —— 这就是「先声明后索引」。

IncludeTermVectors 影响是否保存词位置；DocValues 影响列存。

- 本页只是翻译

不负责倒排索引与存储字段的实际落盘（那是 segment 的事）。

- Index 与 Store 是两条独立的路

Index=false 时只存不索引；Store=false 时连原值都不存；两者都为 false 时这个字段只是参与 _all 或列存。

- Dynamic 关闭的含义

未在 Properties 里声明的字段一律忽略 —— 必须先声明。

- 映射是可序列化的配置：新建时存进内部键，打开时读回并 Validate —— 改了映射而不走更新接口不会被持久化。
- A02 只负责翻译；字段如何进倒排、如何存值，属于段（segment）与 store 的职责。

- 字段类型错了（比如 number 里放字符串）会在映射阶段报错或跳过，不会悄悄存错类型。

- 字段类型错了（比如 number 里放字符串）会在映射阶段报错或跳过，不会悄悄存错类型。

## 机制是什么
这一层有两个对偶的数据结构。`document.Document` 是**索引器的输入**：一个文档 id、一串 `Field`、一串 `CompositeField`（复合字段，典型是 `_all`）、一串嵌套子文档 `NestedDocuments`，加一个 `indexed` 标志。`Field` 接口只声明十来个方法：`Name`、`ArrayPositions`、`Options`、`Analyze`、`Value`、`NumPlainTextBytes`、`Size`、`EncodedFieldType`、`AnalyzedLength`、`AnalyzedTokenFrequencies`。注意 `Analyze()` 是**字段自己做的**，字段持有自己的名字、值、索引选项和一个可选的 `analysis.Analyzer`；文档本身不碰分词。

`mapping.IndexMappingImpl` 是**翻译规则**：一个类型表 `TypeMapping`（key 是文档类型名）、一个 `DefaultMapping`、三个「字段名约定」常量（`TypeField` 默认 `_type`、`DefaultType` 默认 `_default`、`DefaultField` 默认 `_all`）、三个动态开关（`StoreDynamic`/`IndexDynamic`/`DocValuesDynamic`）、一个 `ScoringModel`，以及一份 `CustomAnalysis`（自定义字符过滤器/分词器/过滤器/分析器/日期解析器/同义词源的原始配置）。

`DocumentMapping` 是规则树的节点，字段有 `Enabled`、`Dynamic`、`Properties`（子路径 → 子节点）、`Fields`（该路径上的字段映射）、`Nested`。`FieldMapping` 是叶子的定义：`Type`（text/number/datetime/boolean/geopoint/geoshape/IP/vector 等）、`Analyzer`、`Store`、`Index`、`IncludeTermVectors`、`IncludeInAll`、`DateFormat`、`DocValues`、`SkipFreqNorm`、`Dims`、`Similarity`、`VectorIndexOptimizedFor`、`SynonymSource`、`GPU`。

关键设计：**是否索引、是否存储这类决定被压缩成一个位集**。`FieldMapping.Options()` 把上面六个布尔值折成 `index.FieldIndexingOptions` 的按位或，下游所有索引实现只看这一个整数，不再关心映射结构。

还有一层容易被忽略：映射本身是可 JSON 序列化的结构（`TypeMapping`/`DefaultMapping`/`CustomAnalysis` 都带 json tag），它随索引一起持久化到内部键 `util.MappingInternalKey`，打开索引时读回并 `Validate`。`Validate` 不是格式检查，而是**实例化检查**——它把 `DefaultAnalyzer`、`DefaultDateTimeParser`、每个自定义分析器的子组件都从注册表实例化一遍，名字写错在这里就失败。于是「映射文件能读」与「映射能用」被区分开：前者是 JSON 合法，后者是所有具名组件都真实存在。

另一条隐式约定是字段路径的编码。`pathString` 由 `encodePath(path)` 生成，子文档字段变成 `parent.field` 这样的点分形式；数组下标不进路径，而是进 `ArrayPositions`。所以「同一个字段名在不同数组元素下」在索引里是**同一个字段**，只是每份值带不同的下标向量——这正是 `Field.ArrayPositions()` 存在的原因，也是嵌套查询能还原结构的前提。

## 怎么实现的
`MapDocument` 的流程分四步。第一步 `determineType` 判文档类型，优先级是：实现 `bleveClassifier` 接口的 `BleveType()` → 实现 `Classifier` 接口的 `Type()` → 用 `TypeField` 从数据里取（`lookupPropertyPath`）→ 落到 `DefaultType`。第二步按类型取 `DocumentMapping`，`Enabled` 为假就整篇不处理。第三步建 `walkContext` 并调 `walkDocument` 递归遍历：值走反射，遇到 map/slice/struct 下钻并累积 `path` 与数组下标 `indexes`，遇到标量调 `processProperty`。第四步补一个 `_all` 复合字段——先把 `_id` 放进 `excludedFromAll` 初始列表，名字为 `_all` 的映射若被显式关掉就不加。

`processProperty` 是反射分派的核心，按 `reflect.Kind` 分支：整型统一转 `float64` 后递归复用浮点分支（避免每种宽度各写一遍）；字符串先查该路径有没有显式 `FieldMapping`，有就按 `Type` 分派到 `processGeoShape`/`processGeoPoint`/`processVectorBase64`/`processGeoShapeV2`/`processString`，没有就看最近一层 `DocumentMapping` 的 `Dynamic` 是否为真，为真则做**动态推断**：先拿默认日期解析器试解析，成功就建 datetime 字段，失败就当文本字段。数组/切片在遍历时把下标推进 `indexes`，最终写进字段的 `ArrayPositions()`。

`processString` 里有一个关键判断：文本字段取哪个分析器由 `analyzerForField(path, context)` 决定——先看 `FieldMapping.Analyzer`，空则沿路径向上找 `DocumentMapping.DefaultAnalyzer`，再空则用 `IndexMappingImpl.DefaultAnalyzer`（默认 `standard`）。拿到名字后从注册表缓存 `AnalyzerNamed` 取实例。同时若 `IncludeInAll` 为假，把字段名追加进 `walkContext.excludedFromAll`，`_all` 就不用它。

`Field.Analyze()` 与 `document.Document` 之间是解耦的：`Document` 提供 `VisitFields`/`VisitComposite`/`VisitSynonymFields`/`VisitNestedDocuments` 四个访问器，索引实现（如 scorch 的 `analyze`）遍历字段逐个 `Analyze`，把结果留在字段里，再读 `AnalyzedLength()` 与 `AnalyzedTokenFrequencies()`。这样「分析」是文档级并行、字段级独立的两层循环。

`AddField` 做类型分派：`*CompositeField` 进 `CompositeFields`，其余进 `Fields`。`AddIDField` 追加一个 `_id` 文本字段，索引选项是 `IndexField|StoreField`、分析器为 nil（即不分词），这样 `_id` 能按精确值检索也能取回。

## 关键取舍
**源码事实：** `MapDocument` 在映射 `Enabled` 为假时直接返回 nil 错误，文档被**静默丢弃**，不报错也不留统计（`Scorch.Batch` 里另有 `TotMutationsFiltered` 计数，但那是在分析之后）。**源码事实：** 动态推断只对字符串做日期试探（`DateTimeParserNamed(DefaultDateTimeParser)`），失败即当文本；数字、布尔一律按类型直落。**源码事实：** 整型统一升成 `float64`，超过 2^53 的 int64 会丢精度。**源码事实：** `_all` 复合字段的构建发生在遍历之后，通过 `walkContext.excludedFromAll` 反向排除 `IncludeInAll=false` 的字段，所以「进不进 `_all`」是一条**由字段映射在遍历期累积、遍历后一次性消费**的隐式通道。**源码事实：** `Field.Options()` 把布尔折叠成位集，`mapping.FieldMapping.Options` 是唯一出口，索引实现只认位集。

**架构推论：** 「映射遍历 + 字段自带分析器」这个结构把「结构」与「语义」分开：树决定字段名与层级，字段自己决定怎么分词。代价是字段成了可变对象（`Analyze` 就地写结果），复用一个 `Document` 做多次索引不安全。

**架构推论：** 动态推断让「随便塞个 JSON 进去」可以立刻检索，但把类型判定放在了写入路径上：同一字段在不同文档里可能一个是 datetime 一个是 text，产生分裂的倒排表。生产用法必须显式映射。

**架构推论：** `_all` 是 Lucene 时代留下的「全字段兜底检索」方案。它把每个可进 `_all` 的字段再存一遍词向量，空间放大明显；Bleve 保留它是为了 `DefaultSearchField` 的兼容语义。

**而有一处主核明显更强：schema 与类型的静态约束。** 主核 `engine/db/` 的表 schema 在 catalog 里是强类型的，tuple 编码、null 位图、定长/变长列区都按 schema 固定下来，写入时类型不匹配直接报错；Bleve 的映射是动态的、类型靠推断，同一字段可以有多种词项形态，没有 catalogs 层的类型校验。

## 源码落点
| 路径 | 符号 | 作用 |
|---|---|---|
| `document/document.go` | `Document` | 索引器输入：字段、复合字段、嵌套子文档、indexed 标志 |
| `document/document.go` | `NewDocument` | 建空文档，预分配 Fields 与 CompositeFields |
| `document/document.go` | `AddField` | 按是不是复合字段分派到两个切片 |
| `document/document.go` | `VisitFields` | 字段访问器，供索引实现遍历分析 |
| `document/document.go` | `AddIDField` | 追加不分词的 `_id` 字段（索引 + 存储） |
| `document/field.go` | `Field` | 字段契约，含自带 `Analyze()` 与选项位集 |
| `mapping/index.go` | `IndexMappingImpl` | 映射总配置：类型表、默认映射、三个动态开关、打分模型 |
| `mapping/index.go` | `MapDocument` | 遍历入口：判类型 → 取映射 → walk → 补 `_all` |
| `mapping/index.go` | `determineType` | 四级类型判定：两个接口 → 类型字段 → 默认类型 |
| `mapping/index.go` | `FieldAnalyzer` / `AnalyzerNamed` | 字段名 → 分析器名 → 注册表实例 |
| `mapping/field.go` | `FieldMapping` | 叶子定义：类型、分析器、六类布尔、日期格式、维度 |
| `mapping/field.go` | `Options` | 六个布尔折成 `FieldIndexingOptions` 位集 |
| `mapping/field.go` | `processString` / `analyzerForField` | 文本字段的三类处理与三级分析器回退 |

## 参考
- [Bleve 源码仓库](https://github.com/blevesearch/bleve)
- [Bleve 文档：索引映射](https://blevesearch.com/docs/Index-Mapping/)
- [Bleve 文档：文本分析](https://blevesearch.com/docs/Analyzers/)
- [Go 标准库 reflect](https://pkg.go.dev/reflect)

## 与主核 / AI 的关系
主核 `engine/db/` 的行编码与 Bleve 的文档映射解决的是同一个问题的两端：前者在写入前就知道每一列的偏移，后者在写入时才逐个字段猜类型。

**其一，schema 与推断的边界要显式。** Bleve 允许 `Dynamic` 推断，代价是同一字段可能分裂成多种词项；主核强制 schema，代价是不能塞任意 JSON。做 agent 记忆或工具输出入库时，**建议保留一个显式的「动态区」列（如 JSONB/全文列）**，其余字段强类型——两者兼得。

**其二，位集是最省事的选项表达。** 六个布尔折成一个 `FieldIndexingOptions`，让下游只处理一个整数；agent 的工具权限、输出格式约束同样适合压成位集，避免在每层都写一遍 if。

**其三，遍历与语义分离。** 映射树只管「路径」，字段只管「怎么分词」；这种分工让新增字段类型只加一个 `processXxx`，不动遍历骨架。**扩展点应加在最内层，而不是遍历入口。**

**其四，隐式累积通道是隐患。** `excludedFromAll` 靠遍历期累积、遍历后消费，一旦有人在中途复制 `walkContext` 就会静默错。**跨阶段传递的信息要显式声明在返回值里**，不要塞进可变上下文。

**其五，字段自带分析器便于并行。** 因为分析器挂在字段上，scorch 才能用 `analysisQueue` 并行分析同一批文档。**把「算它」绑定在「它」自己身上**，是获得并行度的最轻做法。
