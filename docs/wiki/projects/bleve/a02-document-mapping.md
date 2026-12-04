---
project: bleve
feature: document-mapping
title: 文档字段与映射遍历
page_type: feature
schema_version: 1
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
## 一句话职责

把任意 Go 值按一份可 JSON 序列化的映射递归遍历成扁平的字段列表，并为每个字段决定它是否存储、是否索引、是否带词向量、是否进列存，从而把「业务对象」翻译成「索引器能吃的文档」。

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
