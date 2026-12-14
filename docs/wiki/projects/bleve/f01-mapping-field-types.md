---
project: bleve
feature: mapping-field-types
title: Mapping 的字段类型与文档解析：从 Go 值到字段去向的分派
page_type: feature
schema_version: 2
refs:
  - path: mapping/index.go
    symbols: [IndexMappingImpl, MapDocument, determineType, mappingForType, AnalyzerNamed, FieldAnalyzer, AnalyzerNameForPath]
  - path: mapping/field.go
    symbols: [FieldMapping, Options, processString, processFloat64, processTime, FieldIndexingOptions]
  - path: mapping/document.go
    symbols: [DocumentMapping, walkDocument, processProperty]
  - path: document/document.go
    symbols: [Document, NewDocument, AddField, VisitFields, AddIDField]
  - path: index_impl.go
    symbols: [indexImpl, Index, Batch]
---

# Mapping 的字段类型与文档解析：从 Go 值到字段去向的分派

## 先讲个场景

你第一次用 Bleve，写下一个看似平常的需求：给索引声明两个字段，`title` 是文本、`price` 是数字，然后把一个 JSON 对象塞进去。你以为字段名和值会被原样保存，搜索时 `title` 能按词命中、`price` 能按数值过滤。结果你发现三件怪事。

第一，你给对象加了一个没有在映射里声明的字段（比如 debug_note），它时而被索引、时而被丢掉，取决于你在哪一层映射上动了 `Dynamic` 开关。第二，你把一个数值塞进声明为 `text` 的字段，它没报错，只是走了文本处理；而把一个字符串塞进 `datetime` 字段，解析器失败后这个字段静默消失，连日志都没有。第三，你打开 `Store` 开关想取回原文，却发现另一个字段即使能被搜索，也永远取不回来——因为它的 `Store` 是关的。

这三件事的答案都在同一条链路上：`IndexMappingImpl.MapDocument` 先判定文档类型、选出 `DocumentMapping`，再用反射遍历对象，对每个属性查字段映射，查到就按 `FieldMapping.Type` 分派给对应的 process 方法，查不到就回退到动态规则或直接丢弃。这一页讲的就是这条「声明类型 → 遍历值 → 分派去向」的链条，以及那些开关（enabled、stored、index、docvalues）到底挂在哪一层、怎么折成一个位集。

## 一句话职责

`IndexMappingImpl` 是索引的映射总配置，持有一张按类型名索引的 `DocumentMapping` 表与一份默认映射；`MapDocument` 先 `determineType` 定类型、取到映射，再 `walkDocument` 用反射遍历 Go 值；每个属性经 `processProperty` 查字段映射，命中则按 `FieldMapping.Type` 分派给 `processString`/`processFloat64`/`processTime` 等方法，并把 `Store`/`Index`/`DocValues`/`IncludeTermVectors` 折成 `index.FieldIndexingOptions` 位集，挂到 `document.Document` 的字段上。

## 机制是什么

### 映射是三层结构，不是一个平面字段表

很多人以为 mapping 就是「字段名 → 类型」的字典。实际上 `IndexMappingImpl` 的第一层是**类型**：`TypeMapping` 是 `map[string]*DocumentMapping`，按文档类型名索引；`DefaultMapping` 是找不到类型时的兜底。`TypeField` 指定从对象的哪个属性读类型名，`DefaultType` 是读不到时的默认类型。

第二层是 `DocumentMapping`，它按字段路径组织。一个字段路径如 `author.name` 会对应嵌套的 DocumentMapping。第三层才是 `FieldMapping`，它描述某个具体字段的类型与开关。所以「同一个字段名在不同类型下可以有不同处理」是这套结构天然支持的——因为每种类型各有自己的 DocumentMapping 树。

`IndexMappingImpl` 上还有一批全局默认值：`DefaultAnalyzer`、`DefaultDateTimeParser`、`DefaultField`、`StoreDynamic`/`IndexDynamic`/`DocValuesDynamic` 三个动态字段开关，`ScoringModel`、`CustomAnalysis`。这些值不是每个字段都写一遍，而是在映射树里沿路径向上回溯时兜底——字段没写 analyzer 就往根上找第一个非空的 DefaultAnalyzer，还找不到就用 `IndexMappingImpl.DefaultAnalyzer`。

### determineType：先问对象自己，再问字段，最后兜底

`determineType` 的判定顺序很讲究：先看值是否实现 `bleveClassifier`（调 `BleveType()`），再看是否实现 `Classifier`（调 `Type()`），然后用 `lookupPropertyPath(data, im.TypeField)` 从对象里按 `TypeField` 路径取值并转字符串，最后返回 `DefaultType`。

这个顺序意味着「对象自己声明的类型」优先级最高，映射配置里的 `TypeField` 居中，全局默认最低。对 map 类型的文档，类型信息通常就藏在某个键里；对自定义 struct，实现 `BleveType()` 可以完全绕开字段查找。这一步决定了后面取哪棵 DocumentMapping 树——类型判错，整个字段解析都走错分支。

### walkDocument：反射驱动的通用遍历

拿到 `DocumentMapping` 后，`MapDocument` 检查它是否 `Enabled`，是则建一个 `walkContext`（持有 doc、im、dm 和 `excludedFromAll` 列表，初始排除 `_id`），然后调 `walkDocument`。

`walkDocument` 是一棵反射类型分派树：`reflect.Map` 且键为字符串时遍历所有键；`reflect.Struct` 时遍历字段、读 json tag（`StructTagKey` 默认 `json`）、处理匿名嵌入；`reflect.Slice/Array` 时按元素处理，若子映射 `Nested` 为真且元素是对象则建子文档；`reflect.Ptr` 解引用；标量类型（`String`、`Int`、`Uint`、`Float`、`Bool`）统一转成对应 Go 值交给 `processProperty`。注意整数与无符号整数都被转成 `float64` 再处理——这是数值字段统一走 `processFloat64` 的前提。

### processProperty：查映射、做分派的核心岔路

`processProperty` 是全页最关键的分叉点。它先 `documentMappingForPathElements(path)` 拿到精确匹配 `subDocMapping` 与最近匹配 `closestDocMapping`。然后：

- 若 `subDocMapping != nil && !subDocMapping.Enabled`，直接返回——这是「改 mapping 后字段被跳过」的落点。
- 按值的 Go 类型分派：`String` 走字符串分支，若有字段映射就按各自 `Type` 调 `processString`/`processGeoPoint`/`processVectorBase64` 等；若没有字段映射但 `closestDocMapping.Dynamic` 为真，走动态规则——先试默认日期解析器，解析成功当 datetime，失败当 text。
- `Float64` 分支：有映射就遍历字段逐个 `processFloat64`（只有 `Type == "number"` 才真正建字段），无映射且 Dynamic 就造一个动态数值映射。
- `Bool`、`Struct`（嵌套文档）、`Map` 各有对应分支。

「未映射字段为什么丢失」在这里有了精确答案：既没有字段映射、所在 DocumentMapping 又不是 Dynamic，这个属性就不会产生任何 field，静默跳过。

### Options：六个布尔折成一个位集

`FieldMapping.Options()` 把 `Store`、`Index`、`IncludeTermVectors`、`DocValues`、`SkipFreqNorm`、`GPU` 六个布尔逐位或进 `index.FieldIndexingOptions`。这就是「同一个值为什么能同时进倒排和 stored」的答案：`Store` 与 `Index` 是两个独立的位，默认文本映射 `NewTextFieldMapping` 把两者都设为 true，所以同一个字段值会同时写进倒排索引与 store。而 `IncludeTermVectors` 控制是否记录词位置（短语查询与高亮需要），`DocValues` 控制能否反解（facet 与排序需要）。

<figure class="wiki-viz" data-viz="bleve-map-fields-options" data-kind="struct-layout" data-title="FieldMapping 的开关字段如何折成 FieldIndexingOptions 位集"></figure>

## 数据结构长什么样

### IndexMappingImpl 的字段清单

| 字段 | 类型 | 作用 |
|---|---|---|
| `TypeMapping` | `map[string]*DocumentMapping` | 按类型名索引的映射表 |
| `DefaultMapping` | `*DocumentMapping` | 类型未命中时的兜底映射 |
| `TypeField` | `string` | 从对象哪个属性读类型名 |
| `DefaultType` | `string` | 读不到类型时的默认类型 |
| `DefaultAnalyzer` | `string` | 全索引默认分析器名 |
| `DefaultDateTimeParser` | `string` | 默认日期解析器名 |
| `StoreDynamic`/`IndexDynamic`/`DocValuesDynamic` | `bool` | 动态字段的三个默认开关 |
| `CustomAnalysis` | `*customAnalysis` | 自定义字符过滤/分词/过滤器配置 |
| `cache` | `*registry.Cache` | 分析器、解析器等的注册表缓存 |

这些字段可以分成三组：类型选择（`TypeMapping`、`DefaultMapping`、`TypeField`、`DefaultType`）、全局默认（`DefaultAnalyzer`、`DefaultDateTimeParser`、`DefaultField`、三个 Dynamic 开关）与扩展点（`CustomAnalysis`、`cache`、`ScoringModel`、`DefaultSynonymSource`）。`cache` 不参与 JSON 序列化，它是运行时把分析器名解析成实例的注册表。

### FieldMapping 的关键字段与开关

`FieldMapping` 描述单个字段：`Name`、`Type`、`Analyzer`、`Store`、`Index`、`IncludeTermVectors`、`IncludeInAll`、`DateFormat`、`DocValues`、`SkipFreqNorm`、`Dims`、`Similarity`、`SynonymSource`、`GPU` 等。其中真正决定「值往哪去」的是 `Options()` 折进位集的那六个布尔。

`NewTextFieldMapping` 是文本字段的默认模板：`Type="text"`、`Store=true`、`Index=true`、`IncludeTermVectors=true`、`IncludeInAll=true`、`DocValues=true`。`NewNumericFieldMapping` 与 `NewDateTimeFieldMapping` 类似但 `IncludeTermVectors` 默认 false（数值不需要词位置）。动态版本 `newTextFieldMappingDynamic`、`newNumericFieldMappingDynamic` 在此基础上用 im 的三个 Dynamic 开关覆盖 Store/Index/DocValues。

### Document 与 Field 的分离

`document.Document` 持有 `id string`、`Fields []Field`、`NestedDocuments []*Document`、`CompositeFields []*CompositeField`、`StoredFieldsSize uint64`、`indexed bool`。`Field` 是一个接口，方法包括 `Name()`、`ArrayPositions()`、`Options()`、`Analyze()`、`Value()`、`AnalyzedTokenFrequencies()` 等。

`document.Field` 接口把「字段名 + 值 + 索引选项 + 分析后的词频」封装在一起——映射阶段造出这个接口的实现，`VisitFields` 时索引器只认接口，不再关心它来自哪种 Go 值。`AddIDField` 把 `_id` 作为一个特殊字段加进去，`VisitFields` 把所有字段交给访问者（索引器）消费。

### DocumentMapping：三层结构的中间层

`DocumentMapping` 是三层映射里最容易被跳过、却承担最多决策的一层。它的关键字段包括 `Fields []*FieldMapping`（该路径下的字段定义）、`Enabled`、`Dynamic`、`Nested`、`DefaultAnalyzer` 与 `StructTagKey`。这些字段在 `walkDocument` 与 `processProperty` 里逐个被读：`StructTagKey` 决定从结构的哪个 tag 读字段名（默认 `json`）；`Dynamic` 决定未映射属性是否走自动规则；`Nested` 决定数组里的对象要不要拆成子文档；`Enabled` 是整棵子树的开关；`DefaultAnalyzer` 是分析器回溯时的第一站。

路径匹配有两个结果，这是理解动态字段的关键：`documentMappingForPathElements(path)` 同时返回「精确匹配」与「最近匹配」。精确匹配指这条路径上真的写了映射，最近匹配指沿路径向上最近的那个映射节点。两者分开带来的效果是——你可以只在父路径上开 `Dynamic`，就能覆盖它下面所有没显式声明的键，而不必为每个键写一遍映射；同时子路径若有自己的字段定义，仍然优先按自己的 Type 分派。

从 JSON 序列化的角度看，映射本身也是可持久化的配置：`IndexMappingImpl` 的每个公开字段都带 `json` tag，`CustomAnalysis` 把自定义分析器的配置按名字存下来。这意味着映射既能用 Go 代码构造（`NewTextFieldMapping` 等模板函数），也能从一份 JSON 反序列化——两种入口最终得到同一棵映射树，后续 `MapDocument` 的流程完全一样。

<figure class="wiki-viz" data-viz="bleve-map-fields-routes" data-kind="graph-relate" data-title="一次 Add 里 Document 的字段分别流向倒排、store 与 docvalues 三路"></figure>

## 怎么实现的

### 第一步：Index 入口把 data 交给 map 层

`indexImpl.Index(id, data)` 先用 id 造一个 `document.NewDocument(id)`，然后调 `i.m.MapDocument(doc, data)`，把映射后的 doc 送进批写。`Batch` 走的是类似路径，每个操作都先映射再攒批。映射层与索引层之间只通过 `document.Document` 这个中间产物耦合——映射器产字段，索引器消费字段，两边互不知晓实现细节。

这个分层很关键：它意味着「类型判断与字段分派」是完全独立于「倒排怎么存、段怎么合并」的一件事。你可以换索引实现（scorch 或 upside_down）而复用同一套映射逻辑，因为交付物只是一个 Document。

### 第二步：MapDocument 定类型、选映射、建上下文

`MapDocument` 第一行 `docType := im.determineType(data)`，第二行 `docMapping := im.mappingForType(docType)`。若 `docMapping.Enabled`，建 walkContext 并 `walkDocument`，然后处理 `_all` 字段：先 `documentMappingForPath("_all")` 查有没有针对 `_all` 的映射，若映射为 nil 或 Enabled，就用 `NewCompositeFieldWithIndexingOptions` 造一个 `_all` 复合字段加进去，其索引选项带 `IndexField|IncludeTermVectors`，并排除那些 `IncludeInAll=false` 的字段。最后 `doc.SetIndexed()` 标记这篇文档已映射。

注意一个容易忽略的细节：整个映射过程不返回错误（除了签名上的 error，实际路径里几乎不产生）。类型不符、解析失败都是静默跳过或降级，不会中断索引。这是 Bleve 作为「可嵌入库」的选择——它宁可少索引一个字段，也不让一批文档写入失败。

### 第三步：walkDocument 的反射分派把 Go 值变成属性流

`walkDocument` 用 `reflect.ValueOf(data)` 拿到值，按 Kind 分派。对 struct，它遍历每个字段，读 json tag：`tagFieldName == "-"` 直接跳过；匿名字段若类型是 struct 可以省略类型名前缀。对 slice/array，它先查子映射的 `Nested` 属性：若为真且元素是对象，就造一个嵌套文档，id 形如 `父id_$路径_$下标`，用嵌套 context 递归处理，再 `AddNestedDocument`；否则把元素当普通属性处理，索引位置记进 `indexes` 数组（这就是 `Field.ArrayPositions()` 的来源）。

整数与无符号整数在这里统一转成 `float64`。这意味着「Go 里是 int 还是 float64」不影响后续分派，字段类型完全由 mapping 的 `Type` 决定——一个 `int` 值若映射成 `text`，会走 `processString` 被当字符串处理。这是动态类型的代价：值的 Go 类型只决定分派到哪个 process 家族，最终解释权在 mapping。

### 第四步：processProperty 查映射的三种结局

`processProperty` 对每个属性调 `documentMappingForPathElements(path)`，得到精确匹配与最近匹配两个结果。这里有三种结局：

其一，精确命中且 `Enabled=false`——直接 return，这个字段彻底不进索引。这是「把 enabled 从 true 改成 false」后新写入的字段消失的落点，但旧段里已有的数据不会因此改变，因为映射只对写入时生效。

其二，精确命中且 Enabled——按值的 Kind 分派，遍历 `subDocMapping.Fields` 里的每个 FieldMapping，按其 Type 调对应 process 方法。一个属性可以挂多个 FieldMapping（比如既当 text 又当 keyword），于是同一个值会产生多个 field。

其三，没命中但 `closestDocMapping.Dynamic=true`——走动态规则：字符串先试默认日期解析器，成功当 datetime，失败当 text；浮点造数值映射；布尔造布尔映射。动态映射的 Store/Index/DocValues 用 im 上的三个 Dynamic 开关。若 Dynamic 也是 false，这个属性什么都不产生，静默丢弃。

### 第五步：processString 按 Type 走不同构造路径

`processString` 先 `getFieldName` 得到字段名、`fm.Options()` 得到位集，然后 switch `fm.Type`：

- `"text"`：调 `fm.analyzerForField(path, context)` 取分析器（沿映射树回溯，见下一节），用 `document.NewTextFieldCustom(name, indexes, []byte(value), options, analyzer)` 造字段并 AddField。若 `IncludeInAll=false`，把字段名追加到 `context.excludedFromAll`。
- `"datetime"`：取日期解析器（字段自己的 `DateFormat` 优先，否则 im 的默认），`ParseDateTime` 成功才调 `processTime`；失败什么都不做——这就是「字符串塞进 datetime 字段静默消失」的落点。
- `"IP"`：`net.ParseIP` 成功才 `processIP`，失败同样静默。
- 其他类型（geoshape、geopoint、vector_base64 等）在 `processProperty` 的字符串分支里已按 Type 分派到专门方法。

`analyzerForField` 的回溯规则写在 `FieldMapping.Analyzer` 的注释里：若为空，沿 DocumentMapping 树向根走，取第一个非空 DefaultAnalyzer；都没有则用 im 的 DefaultAnalyzer。`AnalyzerNameForPath` 实现了同样的优先级但用于查询期——映射期与查询期必须用同一个分析器，否则查询词与分析后的词对不上。

### 第六步：Options 把布尔开关变成索引行为的位集

`Options()` 的实现是一串条件或：`Store` → `StoreField`、`Index` → `IndexField`、`IncludeTermVectors` → `IncludeTermVectors`、`DocValues` → `DocValues`、`SkipFreqNorm` → `SkipFreqNorm`、`GPU` → `GPU`。这一个位集被传给 `NewTextFieldCustom`/`NewNumericFieldWithIndexingOptions`/`NewDateTimeFieldWithIndexingOptions` 等构造函数，最终决定索引器把这个字段写进哪些底层结构：

- `IndexField` 位：写进倒排索引（词 → 文档号），字段可被搜索。
- `StoreField` 位：写进 store，搜索结果里能通过 `Fields` 取回原文。
- `DocValues` 位：写进列存，支持 facet 与排序。
- `IncludeTermVectors` 位：记录词位置，支持短语查询与高亮。

这四路是独立的：一个字段可以只 Index 不 Store（能搜不能取回），也可以 Store 不 Index（能取回不能搜）。取回原文和排序各走各的路，正是因为 store 与 docvalues 是两个不同的位。

### 第七步：_all 复合字段把多个字段拢成一路

映射收尾时，`MapDocument` 造一个 `_all` 复合字段，把那些 `IncludeInAll=true` 的字段拢进来，索引选项固定带 `IndexField|IncludeTermVectors`。`processString` 里 `IncludeInAll=false` 的字段会被记进 `excludedFromAll`，构造 `_all` 时排除。这意味着「默认字段搜索」不是把所有字段重新分析一遍，而是写入时就把它们合成一个复合字段——查询 `_all` 就是查一个普通字段。代价是索引体积增大，且映射建好后改 `IncludeInAll` 对旧段无效。

### 第八步：从映射到落盘的职责边界

映射层产出 `document.Document` 后，索引层通过 `VisitFields` 消费每个 `Field`：调 `Analyze()` 让分析器把原文切成 token 流，按 `Options()` 的位决定写倒排、store、docvalues。`Field` 接口的 `AnalyzedTokenFrequencies()` 提供词频，`ArrayPositions()` 提供数组位置，`NumPlainTextBytes()` 提供统计。映射层不碰任何这些底层结构——它只负责「声明什么字段、值怎么解释、开关怎么折」。这条边界让 Bleve 能把倒排存储（upsidedown）与段存储（scorch）两代实现挂在同一套映射上。

<figure class="wiki-viz" data-viz="bleve-map-fields-dispatch" data-kind="flow-chart" data-title="processProperty 按映射命中与否、值类型分派到 text/number/datetime 的分支"></figure>

## 一次操作里数据怎么变

设索引映射声明：`docType="product"`，字段 `title` 为 text（Store+Index+DocValues+TermVectors 全开）、`price` 为 number（Index+Store）、`created` 为 datetime（Index+Store）。现在索引一个 Go map：`{"title": "Blue Widget", "price": 9.9, "created": "2026-12-14", "debug": true}`。

| 步 | 动作 | 产物 |
|---|---|---|
| 0 | `Index("p:1", data)` | 造 `Document("p:1")`，Fields 空 |
| 1 | `determineType` | 按 `TypeField` 没读到类型 → `DefaultType="product"` |
| 2 | `mappingForType("product")` | 取到 product 的 DocumentMapping |
| 3 | `walkDocument` 遍历 map 的四个键 | 四项属性依次进 `processProperty` |
| 4 | `title` 命中 text 映射 | `processString` 用分析器切词，造 text Field（Options 六位） |
| 5 | `price` 命中 number | `processFloat64` 造 numeric Field（Index+Store 位） |
| 6 | `created` 命中 datetime | 日期解析成功 → `processTime` 造 datetime Field；失败则无字段 |
| 7 | `debug` 无映射 | 若 Dynamic=false → 丢弃；若 true → 造动态 boolean Field |
| 8 | 收尾造 `_all` | 合成复合字段，排除 IncludeInAll=false 的字段 |
| 9 | `SetIndexed()` | doc 标记完成，交索引层消费 |

### 字段类型不符时的三种走向

把上面同一个对象稍作改动：`title` 传成数字 `42`。`walkDocument` 把整数转成 `float64`，`processProperty` 走数值分支，遍历 title 的 FieldMapping——但它的 Type 是 `"text"`，`processFloat64` 里 `if fm.Type == "number"` 不成立，于是什么都不产生。字段不会报错，也不会变成文本 "42"，而是直接消失。

再改：`created` 传成 `"not-a-date"`。字符串分支命中 datetime 映射，`ParseDateTime` 失败，`processString` 不调 `processTime`，字段静默消失。

最后：`price` 传成 `"9.9"` 字符串。字符串分支命中 number 映射，`processString` 的 switch 里没有 `"number"` case，字段同样静默消失。这三种「类型不符」的共同点是：不抛异常、不记日志、只少一个字段。这是排障时最该先想到的一层。

反过来看，哪些情况**会**产出字段也值得列清楚：字符串值 + text 映射一定产出（分析器可能切出零个 token，但字段对象仍在）；数字值 + number 映射一定产出；字符串能被日期解析器接受 + datetime 映射才产出；布尔值 + boolean 映射产出；嵌套的 map/struct 在 `Nested=true` 时产出子文档、否则按属性递归。把「产出」与「静默消失」两栏一起记，才能从搜索结果里某个字段的有无反推出当时走了哪条分支。

### enabled 从 true 改成 false 前后

映射里把某字段 `Enabled=false` 后，新写入的文档在 `processProperty` 第一步就 return，不再产生该字段。但已经写进旧段的文档不受影响——映射不回溯改写已有段。于是搜索结果里会同时出现「旧文档有这个字段的值、新文档没有」的现象。要让全部文档一致，必须重建索引。这就是「改 mapping 后为什么要重建索引」的机制层面原因：映射是写入时的解释规则，不是对已有数据的约束。

## 关键取舍

### 静默跳过而非报错：嵌入库的可用性优先

类型不符、解析失败、无映射字段全都是静默跳过，不中断写入。这让调用方可以放心地把结构各异的对象塞进索引，代价是「字段为什么没了」很难从日志里查——必须回到 mapping 与值类型的对照上推。作为可 import 的库，Bleve 选择「少索引一个字段」而不是「让整批写入失败」，这是与强 schema 数据库相反的默认。

### 动态规则兜底：便利换可预测性

`Dynamic=true` 时未映射字段会被自动解释（字符串先试日期再当文本，浮点当数值），省去为每个键写映射的功夫。代价是同一个键的值若有时像日期、有时像普通文本，会被解释成两种字段类型，搜索行为随之漂移。映射越显式，结果越可预测。

### 六个布尔折成位集：紧凑换表达能力

`Options()` 把 Store/Index/DocValues/TermVectors 等折进一个整数位集，字段接口只传一个值。这很紧凑，也让索引器能按位决定写哪几路。代价是这些开关之间无法表达「条件性」组合（比如「有值时才 store」）——要么全开要么全关。

### 映射期与查询期共用分析器名

`FieldAnalyzer`/`AnalyzerNameForPath` 让查询期按相同路径规则找分析器，避免映射与查询用不同分析器。代价是这套回溯规则必须两处实现保持一致，任何一侧改动都要同步另一侧——这是隐性耦合，不是显式契约。

## 边界与常见误解

**误解一：以为 mapping 是字段名到类型的平面字典。** 实际是三层：`IndexMappingImpl` 按类型索引 DocumentMapping，DocumentMapping 按路径组织，FieldMapping 描述具体字段。同一个字段名在不同类型下可有不同处理。

**误解二：以为类型不符会报错。** 不会。`"42"` 塞进 number 字段、`"bad"` 塞进 datetime 字段、数字塞进 text 字段，都是静默跳过——字段消失，写入继续，无日志。

**误解三：以为未映射字段一定会索引。** 不一定。只有所在 DocumentMapping 的 `Dynamic=true` 时才走动态规则；否则字段被静默丢弃。`Enabled=false` 的映射更是直接 return。

**误解四：以为 `Store` 和 `Index` 是一回事。** 它们是两个独立的位。`Index` 让字段可搜，`Store` 让字段可取回，`DocValues` 支持 facet 与排序，`IncludeTermVectors` 支持短语与高亮。能搜不等于能取回。

**误解五：以为改 mapping 会重写已有段。** 不会。映射只在写入时解释 Go 值，旧段里的字段数据保持不变。要让新映射对所有文档生效，必须重建索引。

**误解六：以为 `_all` 是查询时临时合成的。** 它是写入时用 `NewCompositeFieldWithIndexingOptions` 造好的真实复合字段，排除 `IncludeInAll=false` 的字段。改这个开关同样只影响新写入。

**误解七：以为映射一旦声明就能保证字段出现。** 映射只是「如何解释值」的规则，值本身的类型仍要匹配。`walkDocument` 把整数转成 float64，所以 int 字段只有 mapping.Type 是 number 才会建字段；一个 text 映射收到整数会静默跳过，不会因为「值能转字符串」就自动当文本索引。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `mapping/index.go` | `IndexMappingImpl` | 映射总配置：类型表、默认映射、全局默认与 Dynamic 开关 |
| `mapping/index.go` | `determineType` | 按 classifier、TypeField、DefaultType 的顺序判类型 |
| `mapping/index.go` | `MapDocument` | 选映射、walkDocument、造 _all、SetIndexed |
| `mapping/index.go` | `AnalyzerNamed` / `AnalyzerNameForPath` | 从注册表取分析器、按路径回溯分析器名 |
| `mapping/field.go` | `FieldMapping` | 单字段的类型与开关定义 |
| `mapping/field.go` | `Options` | 六个布尔折成 FieldIndexingOptions 位集 |
| `mapping/field.go` | `processString` / `processFloat64` / `processTime` | 按 Type 分派到不同字段构造路径 |
| `mapping/document.go` | `DocumentMapping` / `walkDocument` | 反射遍历 Go 值、json tag 与嵌套文档 |
| `mapping/document.go` | `processProperty` | 查映射、判 Enabled、分派或走动态规则 |
| `document/document.go` | `Document` / `AddField` / `VisitFields` | 映射产物与索引器消费接口 |
| `index_impl.go` | `indexImpl` / `Index` / `Batch` | 索引入口：造 Document 并交给 map 层 |

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`mapping/` 与 `document/` 目录，本页所有符号的出处。
- [Bleve 官方文档：Mapping](https://blevesearch.com/docs/Mapping/)：字段类型、动态字段与分析器的配置说明。
- [bleve_index_api 索引契约](https://github.com/blevesearch/bleve_index_api)：`FieldIndexingOptions` 位集与 `Field` 接口的定义处。
- [Go reflect 包文档](https://pkg.go.dev/reflect)：`walkDocument` 依赖的 Kind 分派与 StructTag 读取语义。

## 与主核 / AI 的关系

主核 `engine/db/` 的 schema 在 catalog 里强类型、写入即校验，Bleve 用动态映射、类型靠推断。对照这一页，五条工程启示：

1. **映射是写入时的解释规则，不是对数据的约束。** 改映射不回溯旧数据，字段的一致性只能靠重建。给 agent 设计可配置的数据解释层时，要明确它是「写入期转换」还是「读取期视图」——两者对已存数据的语义完全不同。

2. **静默跳过是可用性选择，但要有可观测出口。** Bleve 宁可少索引字段也不中断写入，代价是排障困难。让 agent 生成这类容错逻辑时，至少要把「跳过原因」计数或记录，否则「字段为什么没了」无从查起。

3. **一个位集表达多维开关，简洁但不可条件化。** Store/Index/DocValues/TermVectors 折成一个整数很紧凑，却无法表达条件组合。给 agent 设计配置时，先确认这些开关是否真的正交、是否需要按值动态决定。

4. **动态兜底要把优先级写清并两处一致。** 映射期与查询期用同一套分析器回溯规则，任何一侧改动都要同步。让 agent 实现这类「双处同规则」的逻辑时，应把规则收敛到单一函数，而不是各写一遍。

5. **中间产物是解耦的关键。** 映射层只产出 `document.Document`，索引层只消费它，于是两代索引实现能共用一套映射。给 agent 设计分层时，先问「这层之间的契约能不能是一个纯数据结构」——能，就比直接调接口更容易替换实现。
