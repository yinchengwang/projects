---
project: bleve
feature: multivalue-nested
title: 多值字段与嵌套文档：数组展开、父子关系与类型拒绝
page_type: feature
schema_version: 2
refs:
  - path: mapping/document.go
    symbols: [DocumentMapping, walkDocument, processProperty, Nested, AddNestedDocument, validateFieldType]
  - path: document/document.go
    symbols: [Document, AddNestedDocument, VisitNestedDocuments, AddField]
  - path: document/field.go
    symbols: [Field, ArrayPositions]
  - path: mapping/field.go
    symbols: [FieldMapping, processString, processFloat64]
  - path: search/collector/nested.go
    symbols: [collectStoreNested, ProcessNestedDocument, Ancestors]
  - path: search/query/conjunction.go
    symbols: [ConjunctionQuery, NestedDepth, NewNestedConjunctionSearcher]
---

# 多值字段与嵌套文档：数组展开、父子关系与类型拒绝

## 先讲个场景

你给一篇商品文档塞了两个数组：`tags: ["sale", "blue", "new"]` 与 `variants: [{color:"red",size:"S"},{color:"blue",size:"L"}]`。你期望三件事：搜 `tags:sale` 只返回这一篇文档（不是三条）；搜 `variants.color:blue` 也能命中这篇；但如果 `tags` 映射写的是单值 text 而值传成了数组，你希望在建索引阶段就被拒绝，而不是索引出坏数据。

Bleve 的答案分成两条路径。普通数组字段（没开 `Nested`）会把每个元素展开成带数组位置的 term，共享同一个文档号——所以多值命中只返回一条文档。嵌套数组（`Nested=true`）会把每个对象元素造出一个子文档，挂在父文档之下——查子字段命中后要靠祖先信息归并回父文档。而类型不合的拒绝，则发生在映射解析阶段：`validateFieldType` 只认几个固定类型名，未知类型直接返回错误。

这一页沿这三条线讲清：数组怎么在倒排里展开成多 term、嵌套子文档的父子关系怎么建立与归并、以及类型检查在哪一层把坏数据挡住。

## 一句话职责

`walkDocument` 遇到 slice/array 时按每个元素递归 `processProperty`，普通元素把下标记进 `Field.ArrayPositions()` 共享父 DocId，`Nested=true` 的对象元素则 `AddNestedDocument` 造出 id 为 `父id_$路径_$下标` 的子文档；`documentMappingForPathElements` 先查精确映射再回退 Dynamic；`validateFieldType` 在建索引前拒绝未知 `FieldMapping.Type`，解析期对类型不合的值静默跳过。

## 机制是什么

### 普通数组：多值共享 DocId，下标进 ArrayPositions

`walkDocument` 的 `reflect.Slice, reflect.Array` 分支先取子映射的 `Nested` 属性，然后对每个元素：`allowNested` 为假时直接 `processProperty(actual, path, append(indexes, uint64(i)), context)`——注意下标被追加进 `indexes` 切片。这个切片一路传到 `processString` 等构造函数，成为 `Field.ArrayPositions()`。倒排里，同一字段的每个元素各产生 term，但都指向同一个文档号；term 的 posting 里用数组位置区分「这是第几个值」。因此查 `tags:sale` 命中一篇文档，而不是三条。

`document.Field` 接口的 `ArrayPositions()` 注释写得很清楚：它返回解析字段值所需的中间文档与字段下标，例如 `doc1.doc2.field` 路径下 doc1、doc2 是数组时返回两个下标。多值字段的回传也靠它还原顺序——`IndexSnapshot.Document` 回读时把 store 里的 `pos` 复制进新 Field。

### 嵌套数组：对象元素变成子文档

当 `allowNested` 为真且元素是对象（`reflect.Struct` 或 `reflect.Map`，经 `baseType` 解指针后判 Kind），`walkDocument` 造一个子文档：`document.NewDocument(fmt.Sprintf("%s_$%s_$%d", context.doc.ID(), encodePath(path), i))`——id 形如 `父id_$路径_$下标`。随后用 `context.im.newWalkContext(nestedDocument, dm)` 建嵌套 context，递归处理元素，再 `context.doc.AddNestedDocument(nestedDocument)`。非对象元素（比如嵌套数组里混了标量）即使 `Nested=true` 也走普通分支，不造子文档。

子文档在 `Document` 里通过 `NestedDocuments []*Document` 与 `AddNestedDocument`/`VisitNestedDocuments` 管理。它在索引里有自己的文档号，字段路径相对于子映射；查询时要靠祖先信息把子文档的命中归并回根文档——这正是 nested 查询与普通多值的本质区别：普通多值是一条文档多个 term，嵌套是多条父子文档各自独立打分。

### 嵌套查询：NestedDepth 决定走哪条搜索器

`ConjunctionQuery.Searcher` 在 nested 模式下先 `ExtractFields` 收集查询字段，再 `nm.NestedDepth(qfs)` 得出 `commonDepth` 与 `maxDepth`。若 `commonDepth == maxDepth`，所有字段在同一嵌套层，用普通 `NewConjunctionSearcher`；否则用 `NewNestedConjunctionSearcher`，它靠 `Ancestors` 把子文档命中映射到祖先。查询字段含 `_all` 或 `_id` 时 commonDepth 被强制设为 0（只在根层匹配）。`NestedDepth` 的数据来自 `buildNestedPrefixes`：遍历映射树，遇到 `Nested=true` 的属性就把路径前缀与深度记进 map，按前缀长度选最长匹配。

### 类型拒绝分两层：建索引前的类型名校验与解析期的值跳过

`validateFieldType` 只接受 `text`、`datetime`、`number`、`boolean`、`geopoint`、`geoshape`、`geoshape_v2`、`IP` 八个类型名，其余返回 `unknown field type` 错误。这是 `Validate()` 在打开索引/建映射时做的校验——写错类型名会在这里报错，不会等到写入。

而「字段类型不是数组却收到数组值」不是通过报错处理，而是解析期静默：`processProperty` 的 `reflect.Map, reflect.Slice` 分支检查子映射的 `Fields`，若某字段类型是 `vector` 就走 `processVector`，是 geopoint/IP/geoshape 就走专门方法并设 `walkDocument = true` 继续展开；其余类型（包括 text/number）落到 `default: walkDocument = true`，把数组展开成多个元素逐个按该类型处理。所以一个 text 映射收到 `["a","b"]` 会变成两个带不同数组位置的 text 字段，而不是被拒绝——清单里「类型不是数组却收到数组值的拒绝」这一卡点，实际答案是：**Bleve 没有单值/多值的类型声明，数组总是被展开；拒绝只发生在未知类型名上**。写页时必须纠正这一点，不能编造一个不存在的拒绝分支。

<figure class="wiki-viz" data-viz="bleve-mv-array-terms" data-kind="array-segments" data-title="tags 数组展开成三个 term、共享同一 DocId、各带数组位置的排布"></figure>

## 数据结构长什么样

### Document 的多值与嵌套容器

| 字段 | 类型 | 作用 |
|---|---|---|
| `Fields` | `[]Field` | 每个数组元素展开成一个 Field，带各自 `ArrayPositions` |
| `NestedDocuments` | `[]*Document` | 嵌套子文档列表，每个有自己的 id 与字段集 |
| `AddNestedDocument` | 方法 | 把子文档挂到父文档 |
| `VisitNestedDocuments` | 方法 | 索引器遍历子文档并各自建段项 |
| `ArrayPositions` | `Field` 接口方法 | 返回该值在数组路径里的下标序列 |

父文档与子文档在 `Document` 层面是显式的父子容器关系，不是扁平字段列表。这使索引器能把子文档当独立文档建倒排项，同时保留祖先链供查询归并。

### walkDocument 的数组分支

`walkDocument` 的 slice/array 分支核心是 `allowNested`：

| 情形 | 处理 | 产物 |
|---|---|---|
| `Nested=false`，元素是标量 | `processProperty(元素, path, indexes+[i])` | 一个带数组位置的 Field |
| `Nested=true`，元素是对象 | 造子文档，`processProperty(元素, path, indexes+[i], nestedContext)` | 一个 NestedDocument |
| `Nested=true`，元素非对象 | 走普通分支 | 一个带数组位置的 Field |
| 元素本身是 Map/Slice（递归） | `processProperty` 再调 `walkDocument` | 按内层结构继续展开 |

`baseType` 函数负责解指针，判出元素真实 Kind 是否为 Struct/Map。数组下标从 0 开始，作为 `uint64` 追加进 `indexes`——这就是 `Field.ArrayPositions()` 的来源。

值得注意的是，数组元素与路径是两层独立的概念：`path` 描述字段在映射树里的位置（如 `variants.color`），`indexes` 描述该值在数组路径里的第几个元素。一个三维数组 `a[2][3][4]` 的元素会带三个下标，路径仍是 `a` 这一层字段。`walkDocument` 对 `reflect.Slice/Array` 与 `reflect.Map` 的处理不同：Map 用键名追加进 `path`，Slice 用下标追加进 `indexes`。这两条线索在 `processProperty` 合并，最终一个是字段名、一个是位置数组，分别服务于倒排的字段定位与短语/高亮的位置校验。

### NestedMapping 与 NestedDepth

`mapping/mapping.go` 的 `NestedMapping` 接口暴露 `CountNested()`、`NestedDepth(fs FieldSet)`、`IntersectsPrefix(fs FieldSet)`。`IndexMappingImpl` 实现它们，数据来自 `buildNestedPrefixes` 构造的 `prefixDepth map[string]int`——键是嵌套字段路径前缀（用 `pathSeparator` 连接），值是深度。`NestedDepth` 对查询字段集找最长前缀匹配，返回 `(commonDepth, maxDepth)` 供查询构造分派。

### 类型校验的白名单

`validateFieldType` 的白名单：text、datetime、number、boolean、geopoint、geoshape、geoshape_v2、IP。注意 vector 类型不在其中——向量字段走单独的 `validateFieldMapping` 分支（在 `mapping_vectors.go` 里）。类型名写错会在 `IndexMappingImpl.Validate()` 递归到 `DocumentMapping.Validate` 时由 `validateFieldType` 报出。

Validate 的递归很彻底：它先查 DocumentMapping 自己的 `DefaultAnalyzer` 与 `DefaultSynonymSource` 能否在注册表里找到，再递归每个 `Properties` 子映射，最后遍历 `Fields`——逐个检查 `Analyzer`、`DateFormat`、`SynonymSource` 是否注册过，并调用 `validateFieldType`。这意味着一个拼写错的分析器名或类型名，在打开索引之前就会被拒绝，而不是等到写入第一篇文档——是 Bleve 少有的 fail fast 环节。

### 嵌套前缀表的结构

`buildNestedPrefixes` 返回 `map[string]int`，键是嵌套路径前缀（如 `"variants"`、`"variants.details"`），值是从根算起的嵌套深度。它从 `DefaultMapping` 与每个启用的 `TypeMapping` 分别递归：遇到 `Nested=true` 的属性就把深度加一并记录该前缀，否则保持当前深度继续往下。查询字段集进来时，`NestedPrefixes.NestedDepth(fs)` 按字段名查最长前缀匹配——例如查 `variants.color` 命中前缀 `"variants"` 得到深度 1，查普通字段 `title` 匹配不到任何前缀得到 0。这个表惰性构建一次（`InitOnce`），之后所有查询共享，所以映射改动必须重建索引才能刷新它。

<figure class="wiki-viz" data-viz="bleve-mv-parent-child" data-kind="graph-relate" data-title="父文档与 variants 数组里两个子文档的父子关系及祖先归并路径"></figure>

## 怎么实现的

### 第一步：walkDocument 进入数组，先查 Nested

`walkDocument` 对 slice/array 先 `dm.documentMappingForPathElements(path)` 拿子映射，`allowNested := subDocMapping != nil && subDocMapping.Nested`。这一步决定了同一份数组走「展开成多 Field」还是「拆成子文档」——`Nested` 是路径上的 DocumentMapping 属性，不是 FieldMapping 属性。

### 第二步：普通元素逐个 processProperty，下标进 positions

`for i := 0; i < val.Len(); i++` 循环里，`actual := val.Index(i).Interface()`，然后 `processProperty(actual, path, append(indexes, uint64(i)), context)`。`processProperty` 最终调 `processString` 时，`indexes` 作为参数传给 `NewTextFieldCustom` 之类构造函数，落进 Field 的 `arrayPositions`。三个 tags 值因此变成三个 Field，各有 `[0]`、`[1]`、`[2]` 的位置。

### 第三步：嵌套对象造子文档并挂父

`allowNested && 对象是 Struct/Map` 时，`nestedDocument := document.NewDocument(fmt.Sprintf("%s_$%s_$%d", context.doc.ID(), encodePath(path), i))`，再 `nestedContext := context.im.newWalkContext(nestedDocument, dm)`，`dm.processProperty(actual, path, append(indexes, uint64(i)), nestedContext)`，最后 `context.doc.AddNestedDocument(nestedDocument)`。子文档 id 含父 id、路径、下标三段，保证同一父文档的多个子文档 id 不冲突。

### 第四步：processProperty 对数组值做专门分派

当属性本身是 Map/Slice 时，`processProperty` 检查子映射 Fields：vector 走 `processVector`，geopoint/IP/geoshape 走各自方法并设 `walkDocument=true`，default 也设 true——于是数组被递归展开。这里没有「单值字段收到数组就拒绝」的分支；text/number 字段收到数组会展开成多个 Field，每个带独立 ArrayPositions。

### 第五步：嵌套查询先算深度，再选搜索器

`ConjunctionQuery.Searcher` 在 nested 模式下收集字段集、查 `NestedDepth`。若各字段跨不同嵌套层（`commonDepth < maxDepth`），用 `NewNestedConjunctionSearcher`：它 `initialize` 时对每个当前文档调 `Ancestors` 取祖先链，在 `Next`/`Advance` 里按祖先 ID 归并，保证返回的是根文档而非散落的子文档。`collectStoreNested.ProcessNestedDocument` 在收集阶段做同样的事：对每条命中查 `Ancestors`，最后一个祖先是 rootID，已有 interim root 且同属一个 root 就把子命中 `descAdder` 合并进去并回收文档对象，root 切换时把上一个完整 root 返回处理。

### 第六步：类型不合的两条拒绝路径

建映射时，`IndexMappingImpl.Validate()` 递归调 `DocumentMapping.Validate` → `validateFieldType`，未知类型名返回 `unknown field type`。这是显式拒绝。而值类型与字段类型不合（如字符串塞进 number）走 `processString`/`processFloat64` 里的 switch，不匹配就不建字段、静默跳过——这是隐式丢弃。写错类型名在建索引阶段报错，值类型不合在写入阶段静默少字段，两条路径要分清。

<figure class="wiki-viz" data-viz="bleve-mv-type-reject" data-kind="flow-chart" data-title="数组值按 Nested 开关分派，以及未知类型名在建索引前的拒绝分支"></figure>

## 一次操作里数据怎么变

设映射：`tags` 为 text 数组（Nested=false），`variants` 为 `Nested=true` 的子映射，含 `color` text。索引文档 `id="p:1"`，`{"tags":["sale","blue"],"variants":[{"color":"red"},{"color":"blue"}]}`。

| 步 | 动作 | 产物 |
|---|---|---|
| 0 | `MapDocument` → `walkDocument` | 根 Document("p:1") |
| 1 | 处理 `tags` 数组 | `allowNested=false`，逐元素 processProperty |
| 2 | "sale" / "blue" 各一次 | 两个 text Field，ArrayPositions 分别 `[0]`、`[1]` |
| 3 | 倒排写 term | sale、blue 的 posting 都含 DocId(p:1)，位置 0/1 |
| 4 | 处理 `variants` 数组 | 子映射 Nested=true，元素都是 Map |
| 5 | 造两个子文档 | id 为 `p:1_$variants_$0`、`p:1_$variants_$1` |
| 6 | 子字段 color | 各自一个 text Field：red、blue |
| 7 | 查询 `tags:sale` | 倒排命中 DocId(p:1)，返回一条父文档 |
| 8 | 查询 `variants.color:blue` | 命中子文档 `p:1_$variants_$1`，靠 Ancestors 归并回父 |

### 多值为什么只返回一条

tags 的三个 term 都在同一个字段、同一个 DocId 的 posting 里，区别只是 ArrayPositions。倒排按文档号去重打分，所以不管命中几个 term，调用方拿到的都是一条 `DocumentMatch`——数组位置只用于短语查询的位置校验与高亮还原，不改变命中文档数量。

再看一个反例：如果 `tags` 字段是 `IncludeTermVectors=false`（数值字段默认关，文本默认开），数组位置信息不会写进倒排。此时 `tags:sale` 照样命中，但短语查询 `tags:"sale blue"` 无法验证两个词是否相邻——因为 posting 里没有位置可供比对。这是数组位置的实际用途：它只在开了词位置的字段上才有意义，多值本身不依赖它来去重或打分。

### 嵌套为什么需要额外一步归并

子文档有独立 DocId，命中 `variants.color:blue` 时搜到的是子文档的文档号。若直接返回，结果里会出现「一个 variant 一条结果」，而不是「父商品一条结果」。`collectStoreNested` 把子命中按 `Ancestors` 归到 rootID，多个子命中合并进同一个 interim root；`NestedConjunctionSearcher` 在搜索器层做同样的祖先对齐。这一步是 nested 查询比普通多值多出来的开销，也是它能表达「同一个子文档同时满足多个条件」的原因——普通多值无法保证两个值出现在同一个数组元素里。

归并过程还有两个细节值得记下。其一，`collectStoreNested` 的实现依赖「文档按 internal ID 递增顺序到达」这个前提，源码注释明确写了这是所有 searcher 保证的；正因为有序，同一个 root 的子文档才会连续到达，interim root 才能只保留一个。其二，子命中合并进 interim root 后会调 `ctx.DocumentMatchPool.Put(doc)` 回收对象——嵌套查询在满足语义的同时仍走对象池，避免每条子命中都分配一个新 DocumentMatch。这两点说明 nested 归并是「借有序性简化状态 + 复用内存对象」，而不是简单的遍历拼接。

## 关键取舍

### 多值展开换简单倒排

把数组展开成共享 DocId 的多个 term，不需要新的索引结构，复用普通倒排与打分。代价是无法表达「两个值必须来自同一个数组元素」——tags:sale AND tags:blue 只要两个值出现在任意位置就命中，不要求同一个元素。要表达这种约束就得用 Nested。

### Nested 换结构约束，代价是归并

Nested 给父子文档各自独立文档号，能表达「同一个子对象同时满足多条件」，代价是查询期要查祖先链并归并，收集器还要维护 interim root。Bleve 用 `NestedDepth` 在构造期就决定走普通还是嵌套搜索器，避免所有查询都付归并成本。

### 解析期静默跳过换写入韧性

值类型不合（字符串塞 number、未知类型名之外的错配）不报错、少一个字段，让异构数据能继续写入。代价是坏数据难发现——必须靠 `validateFieldType` 在建映射阶段先挡住类型名错误，再把值类型检查交给调用方或测试。

### 全局 Dynamic 换未知键覆盖

未映射的数组元素若所在路径 `Dynamic=true`，会按值的 Go 类型自动生成 text/number/boolean 字段；关掉就静默丢弃。便利与可预测性的取舍和 f02 一致：关键字段建议显式映射。

## 边界与常见误解

**误解一：以为 text 字段收到数组会被拒绝。** 不会。Bleve 没有单值/多值类型声明，数组总是展开成带 ArrayPositions 的多个 Field；显式拒绝只针对未知 `FieldMapping.Type`（`validateFieldType`）。

**误解二：以为多值命中会返回多条文档。** 不会。所有值共享同一 DocId，倒排按文档号去重，一条命中只返回一篇文档；ArrayPositions 只用于位置校验与高亮。

**误解三：以为 Nested 是字段级开关。** 不是。它是 `DocumentMapping.Nested`，定义在路径级；数组里的对象元素才会被拆成子文档，非对象元素即使 Nested=true 也按普通元素展开。

**误解四：以为子文档命中就直接返回子文档。** 不对。`collectStoreNested` 与 `NestedConjunctionSearcher` 靠 `Ancestors` 把子命中归并回 rootID，返回的是父文档。

**误解五：以为 `NestedDepth` 每次查询都重建前缀表。** 不是。`buildNestedPrefixes` 经 `InitOnce` 惰性构建一次，之后查询复用缓存；改映射后要重建索引才能让前缀表更新。

**误解六：以为类型名写错会在写入时报错。** 在 `IndexMappingImpl.Validate()` 阶段就由 `validateFieldType` 报 `unknown field type`；而值类型不合是写入期静默跳过。两条拒绝路径的分界要记清。

**误解七：以为向量类型在 validateFieldType 白名单里。** 不在。vector 走 `mapping_vectors.go` 里的 `validateFieldMapping` 单独校验，白名单里只有八个基础类型名。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `mapping/document.go` | `walkDocument` | 数组按 Nested 开关分派，下标进 ArrayPositions |
| `mapping/document.go` | `processProperty` | Map/Slice 值按字段类型分派或递归展开 |
| `mapping/document.go` | `Nested` / `AddNestedDocument` | 子文档开关与挂载 |
| `document/document.go` | `NestedDocuments` / `VisitNestedDocuments` | 子文档容器与遍历 |
| `document/field.go` | `ArrayPositions` | 多值在数组路径里的下标 |
| `mapping/document.go` | `validateFieldType` | 八个合法类型名的白名单校验 |
| `mapping/index.go` | `NestedDepth` / `buildNestedPrefixes` | 嵌套路径前缀表与查询深度判定 |
| `search/query/conjunction.go` | `ConjunctionQuery.Searcher` | 按 NestedDepth 选普通或嵌套搜索器 |
| `search/collector/nested.go` | `collectStoreNested` | 按祖先把子命中归并回父文档 |

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`mapping/document.go` 与 `search/collector/nested.go`，本页符号的出处。
- [Bleve 官方文档：Mapping](https://blevesearch.com/docs/Mapping/)：Nested 对象与数组字段的配置说明。
- [Bleve 源码：mapping_vectors.go](https://github.com/blevesearch/bleve/blob/master/mapping/mapping_vectors.go)：vector 类型的独立校验分支。
- [Go reflect 包文档](https://pkg.go.dev/reflect)：`walkDocument` 判 Slice/Array 与元素 Kind 的依赖。

## 与主核 / AI 的关系

主核 `engine/db/` 的 tuple 是扁平强类型，Bleve 用数组展开与 Nested 子文档处理层级。对照这一页，四条工程启示：

1. **多值展开是最省事的层级表示，但表达力有限。** 共享 DocId 让多值零成本接入倒排，代价是无法约束「同一元素内」。让 agent 选模型时，先问查询是否需要这种元素级约束——不需要就别上 Nested。

2. **父子文档要有显式祖先链，别靠位置隐含。** Bleve 用 `Ancestors` 与临时 root 归并，把「命中哪篇」变成可查询的数据。给 agent 设计层级数据时，显式存祖先链比靠顺序推断可靠得多。

3. **「拒绝」要分清配置期与写入期。** 类型名错在建映射时报错，值类型错在写入期静默跳过。让 agent 写校验时，把「结构性错误」和「数据级容错」放到不同阶段，前者 fail fast、后者可容错但要计数。

4. **查询构造期决定走哪条路径，避免所有查询付归并成本。** `NestedDepth` 在构造 searcher 时就分流，简单查询走普通搜索器。给 agent 设计「可选昂贵路径」时，能在计划期分流就别在运行期每次判断——把决策提前是控制成本的有效手段。
