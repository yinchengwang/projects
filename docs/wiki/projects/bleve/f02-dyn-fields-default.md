---
project: bleve
feature: dyn-fields-default
title: 动态字段与默认字段：路径回退、分析器继承与查询落地
page_type: feature
schema_version: 2
refs:
  - path: mapping/document.go
    symbols: [DocumentMapping, documentMappingForPathElements, defaultAnalyzerName, walkDocument, processProperty]
  - path: mapping/field.go
    symbols: [FieldMapping, analyzerForField, newTextFieldMappingDynamic, getFieldName, IndexDynamic, StoreDynamic, DocValuesDynamic]
  - path: mapping/index.go
    symbols: [IndexMappingImpl, AnalyzerNameForPath, DefaultSearchField, MapDocument]
  - path: mapping/mapping.go
    symbols: [IndexMapping, DefaultSearchField]
---

# 动态字段与默认字段：路径回退、分析器继承与查询落地

## 先讲个场景

你接手一个日志检索需求：上游每天塞进索引的 JSON 对象结构不固定，除了 `title`、`level` 这几个固定键，还会冒出 `user_1`、`user_2`、`tag_中文` 这类事先不知道的键。你不想为每个可能的键写一遍映射，于是去找「用星号规则匹配整片字段名」的配置——像某些库那样写 `user_*` 就覆盖一片键。翻遍 `mapping/` 目录，你会发现一个反直觉的事实：**Bleve 根本没有星号通配规则**。它实现「覆盖未知键」的方式，是一个布尔开关 `Dynamic` 加上沿字段路径向上回溯的「最近匹配」。

紧接着你又遇到两个问题。其一，同一个键 `title` 在根映射下用 standard 分析器切词，在 `product` 类型映射下却声明成 keyword 整段成项——你搞不清分析器到底从哪一层继承。其二，查询时不写字段名，Bleve 到底查哪个字段？是写入期合成的 `_all`，还是映射里的 `DefaultField`？这两个「默认」看起来像一回事，源码里却是两条独立的路径。

这一页把三个问题一次讲清：未知键怎么被自动索引（Dynamic + 路径回退），分析器怎么按层级继承（三级回溯），不写字段名的查询落到哪里（`DefaultSearchField`）。三者共享同一套「精确优先、逐级回退」的思路，这正是 Bleve 映射设计的核心气质。

## 一句话职责

`DocumentMapping.Dynamic` 是一个布尔开关：路径上找不到显式字段映射时，`processProperty` 回退到最近一层 `DocumentMapping` 的 `Dynamic`，为真就按值的 Go 类型自动生成字段；`analyzerForField` 按「字段自带 → 路径默认 → 全局默认」三级取分析器；`DefaultField` 通过 `DefaultSearchField()` 决定查询期不带字段名的查询落到哪个字段，与写入期的 `_all` 复合字段分工不同。

## 机制是什么

### 「动态字段」不是星号规则，而是布尔开关加路径回退

这是本页最需要先纠正的心智模型。Bleve 的映射里找不到任何 `*` 通配符、pattern 列表或正则规则。覆盖未知键的唯一机制，是 `DocumentMapping` 结构体上的 `Dynamic bool` 字段，配合 `documentMappingForPathElements` 这个路径匹配函数。理解它的关键，是这个函数返回**两个**结果：精确匹配 `subDocMapping` 与最近匹配 `closestDocMapping`。

精确匹配指整条字段路径在 `Properties` 树上逐段都能走通；最近匹配指沿路径往下走，走到第一个走不通的节点就停，把当时所在的 `DocumentMapping` 作为「最近」返回。于是你可以只在父路径上开 `Dynamic`，就覆盖它下面所有没显式声明的键——不必为每个键写映射。所谓「星号规则覆盖整片字段名」的效果，实际是「在共同父节点开一次 Dynamic，靠最近匹配继承下来」。

### 显式字段优先，动态规则只是兜底

`processProperty` 的分派顺序决定了「精确优先」：`documentMappingForPathElements` 若返回非空精确匹配，就遍历 `subDocMapping.Fields` 里所有 `FieldMapping` 按各自 `Type` 处理；只有精确匹配为空、且 `closestDocMapping.Dynamic` 为真时，才走自动规则。这里不存在「两个动态规则互相竞争、按最长匹配或定义顺序二选一」的情形——因为动态兜底只读一个布尔值，命中显式映射就直接跳过它。多个 `FieldMapping` 同时挂在一个字段上时也不是二选一，而是全部生效（同一个值可被索引成多个字段）。

### 分析器按三级继承，不是全局唯一

`FieldMapping.Analyzer` 字段的注释写明了回溯规则：字段名自己写了 Analyzer 就用它；为空则沿 `DocumentMapping` 树向根走，取第一个非空的 `DefaultAnalyzer`；还找不到就用 `IndexMappingImpl.DefaultAnalyzer`。`analyzerForField` 正是这三级的落点。这意味着分析器不是全索引一个值，而是可以在 `product` 类型映射的 `DefaultAnalyzer` 上整体改掉该类型所有未单独指定分析器的字段。

### 「默认字段」有两套，写入期与查询期各一套

写入期，`MapDocument` 收尾会造一个 `_all` 复合字段，把 `IncludeInAll=true` 的字段拢进来——这是写入时真实生成的字段。查询期，`IndexMappingImpl.DefaultField` 通过 `DefaultSearchField()` 暴露给查询构造器：当 `TermQuery`、`WildcardQuery` 等没写字段名时，用这个名字作为落地字段。两者都叫「默认」，但一个在写时合成、一个在查时兜底，且默认值可以不同（`_all` 对 `DefaultField`），配置时要分别理解。

### 动态字段的开关是包级变量，全进程共享

`mapping/field.go` 里 `IndexDynamic`、`StoreDynamic`、`DocValuesDynamic` 是包级 `var`（默认都 true），`newTextFieldMappingDynamic` 等工厂函数把它们拷进动态字段的 `FieldMapping`。这意味着动态字段的 store/index/docvalues 行为由全局开关决定，不写进某个索引的映射配置——同一进程里所有索引共享，这是一处需要留意的隐性全局状态。

<figure class="wiki-viz" data-viz="bleve-dyn-analyzer-priority" data-kind="struct-layout" data-title="字段 Analyzer、DocumentMapping.DefaultAnalyzer 与 IndexMapping.DefaultAnalyzer 的三级继承位置"></figure>

## 数据结构长什么样

### DocumentMapping：承载 Dynamic 与默认分析器的那一层

| 字段 | 类型 | 作用 |
|---|---|---|
| `Enabled` | `bool` | 整棵子树的开关，false 时 `processProperty` 直接返回 |
| `Dynamic` | `bool` | 未显式映射的属性是否走自动规则，本页主角 |
| `Properties` | `map[string]*DocumentMapping` | 子路径映射，路径回退就在这棵树上走 |
| `Fields` | `[]*FieldMapping` | 该路径下的显式字段定义，精确命中时逐个处理 |
| `Nested` | `bool` | 数组里的对象是否拆成嵌套子文档 |
| `DefaultAnalyzer` | `string` | 该子树下字段的分析器兜底，`defaultAnalyzerName` 沿路径取它 |
| `DefaultSynonymSource` | `string` | 同类的同义词源兜底 |
| `StructTagKey` | `string` | 覆盖 struct tag 键名，默认 `json` |

`NewDocumentMapping` 把 `Enabled` 与 `Dynamic` 都设为 true；`NewDocumentStaticMapping` 只设 `Enabled=true`、`Dynamic` 保持 false，这就是「静态映射」与「动态映射」的唯一差别。`UnmarshalJSON` 里也先把两者默认成 true 再按 JSON 覆盖——所以从 JSON 反序列化出来的映射，缺省就是动态可索引的。

### FieldMapping：动态工厂与显式字段的差别

`FieldMapping` 描述单字段：`Name`、`Type`、`Analyzer`、`Store`、`Index`、`IncludeTermVectors`、`IncludeInAll`、`DocValues` 等。显式字段用 `NewTextFieldMapping` 等模板构造；动态字段走 `newTextFieldMappingDynamic`、`newNumericFieldMappingDynamic`、`newDateTimeFieldMappingDynamic`、`newBooleanFieldMappingDynamic`——它们先调对应的显式模板，再用 `im.StoreDynamic`/`IndexDynamic`/`DocValuesDynamic` 覆盖三个开关，但 `Analyzer` 保持空，于是自然落到三级继承。

### 路径匹配的两个结果

`documentMappingForPathElements(pathElements)` 的返回值是一对 `*DocumentMapping`：

| 结果 | 含义 | 在分派里的用途 |
|---|---|---|
| 精确匹配 `subDocMapping` | 整条路径每段都在 `Properties` 里命中 | 非空时遍历它的 `Fields`，按显式映射处理 |
| 最近匹配 `closestDocMapping` | 路径走到第一个断点时所在的节点 | 精确为空时读它的 `Dynamic` 决定兜底 |

这段逻辑很短但很关键：函数从根 `dm` 出发，逐段查 `current.Properties[pathElement]`，命中就继续；一旦某段没命中就 `return nil, current`。走完全程才 `return current, current`（此时两者相同）。「最近」因此是「走不通之前的最后一层」，天然实现了沿路径的开关继承。

### 三级分析器继承的字段落点

| 层级 | 字段位置 | 读取函数 | 优先级 |
|---|---|---|---|
| 字段级 | `FieldMapping.Analyzer` | `analyzerForField` 首取 | 最高 |
| 路径默认级 | `DocumentMapping.DefaultAnalyzer` | `defaultAnalyzerName(path)` 沿路径向根 | 中 |
| 全局默认级 | `IndexMappingImpl.DefaultAnalyzer` | `analyzerForField` 末取 | 最低 |

查询侧还有一条平行的 `AnalyzerNameForPath`：它遍历所有 `TypeMapping` 找显式字段的 Analyzer，再试 `DefaultMapping`，再试各类型的 `defaultAnalyzerName`，最后回 `im.DefaultAnalyzer`。映射期用 `analyzerForField`、查询期用 `AnalyzerNameForPath`，两条路径要得出同一个名字，字段才查得中。

### IndexMappingImpl：全局默认与查询默认字段的所在

`IndexMappingImpl` 上与本页直接相关的字段有 `DefaultAnalyzer`、`DefaultDateTimeParser`、`DefaultField`，以及三个包级动态开关的镜像 `StoreDynamic`/`IndexDynamic`/`DocValuesDynamic`。`DefaultAnalyzer` 是三级分析的最后一站，`DefaultDateTimeParser` 决定动态字符串先试哪个日期解析器，`DefaultField` 经 `DefaultSearchField()` 供查询期兜底——这三者分别管「词怎么切」「日期怎么认」「不带字段时查哪里」，彼此不能互换。它们都带 `json` tag，可以从映射 JSON 反序列化，但三个 Dynamic 开关是包级变量，不随索引配置走。

## 怎么实现的

### 第一步：MapDocument 定类型，选一棵映射树

`MapDocument` 先 `determineType(data)` 得到文档类型，再 `mappingForType` 取到对应的 `DocumentMapping`。若它 `Enabled`，建 `walkContext` 并 `walkDocument(data, []string{}, []uint64{}, walkContext)`。类型选错会导致整篇文档走错映射树——这一步与动态规则无关，但决定了后续路径匹配从哪棵树开始。

### 第二步：walkDocument 逐层累积路径

`walkDocument` 用反射遍历：map 用键名、struct 用 json tag、slice/array 用下标，把每一层拼进 `path` 切片传给 `processProperty`。路径在这里从空数组逐段长成 `["product", "tags", "0"]` 这样的形式。路径怎么拼，直接决定后面 `documentMappingForPathElements` 在哪一段可能走不通、从而回退到哪一层 `Dynamic`。

### 第三步：processProperty 拿精确与最近两个结果

`processProperty` 对每个属性第一行就是 `subDocMapping, closestDocMapping := dm.documentMappingForPathElements(path)`。接着先看精确匹配是否 `Enabled=false`，是就直接返回。这一步把「显式声明的字段」与「未声明但落在动态区域的键」分到了两条完全不同的处理路径上。

### 第四步：显式命中走 Fields，未命中看 Dynamic

值的 Go 类型决定进入哪个分支，但每个分支内部都是同一个模式：字符串分支里，若 `subDocMapping != nil` 就遍历 `Fields` 按 `Type` 分派（geoshape、geopoint、vector_base64、geoshape_v2 各有专门方法，其余走 `processString`）；否则若 `closestDocMapping.Dynamic` 为真才自动生成。浮点、布尔、时间分支同样如此。注意字符串自动规则会先试默认日期解析器：解析成功造动态 datetime 字段，失败造动态 text 字段——若解析器本身为 nil，则连这个兜底都不会发生，字段静默丢失。

### 第五步：动态工厂造字段，开关来自全局

以字符串失败日期解析为例，`newTextFieldMappingDynamic(im)` 先调 `NewTextFieldMapping()`（Type=text、Store/Index/TermVectors/InAll/DocValues 全 true），再用 im 的三个 Dynamic 开关覆盖 Store/Index/DocValues，Analyzer 留空。接着调 `processString`，它内部通过 `analyzerForField(path, context)` 取分析器。动态字段的字段名则由 `getFieldName(pathString, path, fm)` 决定：`fm.Name` 为空时直接用完整路径名，非空时拼上父路径前缀。

### 第六步：analyzerForField 走完三级回溯

`analyzerForField` 先取 `fm.Analyzer`；为空就把 `path` 交给 `context.dm.defaultAnalyzerName(path)`——它从当前 DocumentMapping 出发，沿路径逐段 descend，每经过一层若有非空 `DefaultAnalyzer` 就更新返回值，走不通就停。仍为空则取 `context.im.DefaultAnalyzer`。最后 `context.im.AnalyzerNamed(name)` 从注册表缓存取出分析器实例。这条链解释了「为什么 product 类型下未指定的字段整体换了分析器」——改的是类型级 DefaultAnalyzer，不是逐字段。

### 第七步：查询侧用 DefaultField 与 AnalyzerNameForPath 对齐

不带字段名的查询（如 `NewTermQuery`）在 `field == ""` 时调 `m.DefaultSearchField()` 拿到落地字段名。查询分析器则由 `AnalyzerNameForPath(field)` 按与映射期平行的优先级选出。写入期用 `analyzerForField` 把词切进倒排，查询期用 `AnalyzerNameForPath` 把查询词切成同样形态——两条路径必须一致，否则动态字段「能被自动索引却查不中」。

<figure class="wiki-viz" data-viz="bleve-dyn-process-flow" data-kind="flow-chart" data-title="processProperty 按精确匹配、Enabled、Dynamic 分派到显式或自动字段的分支"></figure>

## 一次操作里数据怎么变

设映射：根 `DefaultMapping` 开 `Dynamic=true`、`DefaultAnalyzer="standard"`；类型 `product` 的映射把 `title` 显式声明为 text 且 `Analyzer="keyword"`。现在索引一个 map：`{"title": "Blue Widget", "debug_note": "2026-12-14", "score": 9.9}`。

| 步 | 动作 | 结果 |
|---|---|---|
| 0 | `determineType` 判定为 product | 取 product 的 DocumentMapping |
| 1 | `walkDocument` 遍历三个键 | 路径分别是 `title`、`debug_note`、`score` |
| 2 | `title` 路径匹配 | `Properties` 里有 title，`subDocMapping` 非空，精确命中 |
| 3 | 遍历 title 的 Fields | keyword 分析器，整段 "Blue Widget" 成一个 term |
| 4 | `debug_note` 路径匹配 | 无显式映射，`subDocMapping=nil` |
| 5 | 读 `closestDocMapping.Dynamic` | 根为 true → 试日期解析器，"2026-12-14" 解析成功 |
| 6 | 造动态 datetime 字段 | 开关取 im 的三个 Dynamic 全局值，Analyzer 空 |
| 7 | `score` 走浮点分支 | 无映射且 Dynamic=true → 动态 number 字段 |
| 8 | 收尾造 `_all` | 拢进各 IncludeInAll 字段；`_id` 被排除 |

日程之外再补一例：若把 `debug_note` 的值换成 `"release candidate"`（解析不成日期），同一条动态路径会在第五步走「解析失败 → 造动态 text 字段」的分支，分析器仍从三级继承取根上的 standard，于是 `release` 与 `candidate` 各成一个 term，能被单词查询命中。两个例子对照，动态字符串「先试日期、失败当文本」的分支就一目了然——字段类型随值漂移，正是「便利换可预测性」的具体表现。

再看一个不带字段名的查询：`NewTermQuery("Widget")`，映射的 `DefaultField` 配成 `_all`。查询构造器在 `field == ""` 时调 `DefaultSearchField()` 得到 `_all`，再用 `AnalyzerNameForPath("_all")` 选分析器。注意这里查的是写入期合成好的 `_all` 复合字段，而不是把每个字段现查一遍——若某个字段的 `IncludeInAll=false`，它的值根本不在 `_all` 里，这个查询就查不到它。这一进一出，把「写入期默认」与「查询期默认」两条路径接在了一起。

<figure class="wiki-viz" data-viz="bleve-dyn-path-match" data-kind="tree-ops" data-title="debug_note 沿路径逐级匹配，精确未中后回退到根 Dynamic 开关的过程"></figure>

### 同一份数据换个映射会怎样

把 product 映射的 `Dynamic` 关掉，`debug_note` 与 `score` 会静默消失——不是报错，是 `processProperty` 里 `closestDocMapping.Dynamic` 为假时什么都不做。再把根的 `DefaultAnalyzer` 改成 "keyword"，`debug_note` 若被解析成 text 就会整段成项，查单个词再也查不中。这些变化都不改数据本身，只改解释规则，且只对写入生效——旧段不受影响。

### 显式字段为什么不走动态兜底

因为 `title` 精确命中后，`processProperty` 直接遍历它的 `Fields`，压根不读 `closestDocMapping.Dynamic`。哪怕根上 Dynamic 开得再大，显式字段仍按自己声明的 Type 与 Analyzer 走。这就是「显式字段不被通配规则覆盖」的机制层原因——所谓规则其实是布尔回退，精确命中天然短路了它。

## 关键取舍

### 便利换可预测性：Dynamic 的类型漂移

开 Dynamic 省去为每个键写映射，代价是同一个键的值若有时像日期、有时像普通文本，会被解释成 datetime 或 text 两种字段，搜索行为随之漂移。字符串动态分支「先试日期、失败当文本」的顺序是固定的，因此一串看起来普通的数字或日期样文本会悄悄改变字段类型。要稳定，就把关键键显式映射。

### 精确优先换可控性：不做规则竞争

Bleve 没有「多个动态规则取最长匹配」的复杂度——精确映射存在就短路，动态只在精确缺席时兜底。这让结果完全可预测，代价是表达力有限：你无法写两条不同前缀的动态规则给不同键不同的分析器，只能通过层级化的 DocumentMapping 结构间接实现。

### 三级继承换局部可配：分析器的隐式耦合

字段 Analyzer → 路径 DefaultAnalyzer → 全局 DefaultAnalyzer 的三级让类型级、子树级整体换分析器成为可能，代价是这条规则在映射期（`analyzerForField`）与查询期（`AnalyzerNameForPath`）各实现一遍，必须保持一致。任何一侧改了优先级，另一侧不跟就会「写得进、查不出」。

### 全局开关换简单：包级 Dynamic 三兄弟

`IndexDynamic`/`StoreDynamic`/`DocValuesDynamic` 是包级变量，所有索引共享，改一次影响全进程。这让动态字段配置极简，却无法按索引定制——需要差异化时就只能放弃自动规则、逐字段显式声明。

## 边界与常见误解

**误解一：以为 Bleve 支持 `user_*` 这样的星号通配规则。** 源码里没有任何通配符匹配。所谓「覆盖整片字段名」是父节点 `Dynamic=true` + `documentMappingForPathElements` 最近匹配继承的效果，本质是布尔开关沿路径下传。

**误解二：以为字段名同时命中两条动态规则时按最长匹配或定义顺序选一条。** 不存在规则竞争。精确 `FieldMapping` 命中就短路；动态兜底只读一个 `closestDocMapping.Dynamic` 布尔。多个显式 `FieldMapping` 挂同一字段是全部生效，不是二选一。

**误解三：以为 `_all` 和 `DefaultField` 是同一个「默认字段」。** 不是。`_all` 是写入期由 `MapDocument` 合成的复合字段；`DefaultField` 经 `DefaultSearchField()` 供查询期兜底，两者可以配成不同名字。

**误解四：以为动态字段的分析器随机或固定用全局默认。** 实际按字段 → 路径 `DefaultAnalyzer` → `IndexMappingImpl.DefaultAnalyzer` 三级继承，`defaultAnalyzerName` 沿路径向根取第一个非空值。

**误解五：以为动态字符串一定能索引成字段。** 只有默认日期解析器非 nil 时才走「日期或文本」兜底；解析器为 nil 时，`processProperty` 的字符串动态分支什么都不做，字段静默丢失。

**误解六：以为改 Dynamic 或 DefaultAnalyzer 会重写旧段。** 不会。映射只在写入时解释数据，旧段里的字段与倒排保持不变，要让新规则覆盖全部文档必须重建索引。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `mapping/document.go` | `DocumentMapping` / `Dynamic` | 动态开关的载体，含 Properties、Fields、DefaultAnalyzer |
| `mapping/document.go` | `documentMappingForPathElements` | 返回精确与最近匹配，实现路径回退 |
| `mapping/document.go` | `defaultAnalyzerName` | 沿路径向根取第一个非空 DefaultAnalyzer |
| `mapping/document.go` | `walkDocument` / `processProperty` | 反射遍历与显式/动态分派 |
| `mapping/field.go` | `analyzerForField` | 三级分析器继承的落点 |
| `mapping/field.go` | `newTextFieldMappingDynamic` 等 | 动态字段工厂，用全局 Dynamic 开关覆盖 |
| `mapping/field.go` | `IndexDynamic` / `StoreDynamic` / `DocValuesDynamic` | 包级动态开关，全进程共享 |
| `mapping/index.go` | `IndexMappingImpl` / `DefaultSearchField` | 全局映射配置与查询默认字段暴露 |
| `mapping/index.go` | `AnalyzerNameForPath` / `MapDocument` | 查询期分析器解析与写入期 _all 合成 |
| `mapping/mapping.go` | `IndexMapping` | 映射接口，声明 DefaultSearchField 契约 |

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`mapping/document.go` 与 `mapping/field.go`，本页所有符号的出处。
- [Bleve 官方文档：Mapping](https://blevesearch.com/docs/Mapping/)：动态字段、默认分析器与默认字段的配置说明。
- [Bleve 查询语法文档](https://blevesearch.com/docs/Query-String-Query/)：不带字段名的查询如何落到默认字段。
- [Go reflect 包文档](https://pkg.go.dev/reflect)：`walkDocument` 路径累积依赖的 Kind 分派语义。

## 与主核 / AI 的关系

主核 `engine/db/` 的 schema 是强类型、写入即校验，Bleve 用布尔动态开关加路径回退做「弱声明」。对照这一页，四条工程启示：

1. **「通配规则」未必是正则，布尔继承常常更可控。** Bleve 用一个 Dynamic 开关加树形最近匹配就实现了覆盖未知键的效果，没有引入规则语法。给 agent 设计配置时，先问「真需要表达多条竞争规则吗」——多数场景布尔继承足够，且结果更可预测。

2. **精确优先、动态兜底是可解释性的好默认。** 显式映射短路动态规则，让「为什么这个字段这样处理」有单一答案。让 agent 生成推断逻辑时，保留一条明确的「显式优先」短路，比混一堆优先级规则更易排障。

3. **同一规则在写入与查询两端各实现一遍，是隐性耦合。** 分析器在映射期与查询期走两条平行路径，必须一致。让 agent 实现这类双端逻辑时，把规则收敛到单一函数，或写交叉校验测试，否则「写得进查不出」很难定位。

4. **「默认」要分清作用于写入期还是查询期。** `_all` 与 `DefaultField` 都叫默认却落在不同阶段。给 agent 设计配置时，用命名或阶段标注把这类同名不同义的旋钮区分开，避免使用者按直觉配错。
