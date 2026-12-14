---
project: vespa
feature: schema
title: Schema：.sd 模式里的文档类型与字段集合
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/java/com/yahoo/schema/Schema.java
    symbols: [Schema, addDocument, getDocument, fieldSets, addIndex, getSummaries, getConcreteField, addExtraField]
  - path: config-model/src/main/java/com/yahoo/schema/document/SDDocumentType.java
    symbols: [SDDocumentType, addField, fieldSet, inherit, ownedTypes, annotationTypes, addType, getFieldSets]
  - path: config-model/src/main/java/com/yahoo/schema/Application.java
    symbols: [Application, schemas, rankProfileRegistry, documentModel, DocumentModelBuilder]
  - path: config-model/src/main/java/com/yahoo/schema/RankProfileRegistry.java
    symbols: [RankProfileRegistry, rankProfiles, getGlobal, resolve, rankProfilesOf, extractName]
  - path: config-model/src/main/java/com/yahoo/schema/parser/ConvertParsedSchemas.java
    symbols: [ConvertParsedSchemas, convertDocument, convertSchema, addDocument]
  - path: config-model/src/main/java/com/yahoo/schema/document/Attribute.java
    symbols: [Attribute, getSorting, distanceMetric, CollectionType, fastSearch]
---

# Schema：.sd 模式里的文档类型与字段集合

## 先讲个场景

你在 `schemas/music.sd` 里写下这样一段：

```
schema music {
  document music {
    field title type string {
      indexing: summary | index
    }
    field year type int {
      indexing: attribute | summary
      attribute: fast-search
    }
  }
  field popularity type float {
    indexing: attribute
  }
  rank-profile fresh inherits default {
    first-phase { expression: freshness(year) }
  }
}
```

部署过了。然后你开始做三件很平常的事，三件都出问题。

第一件，你往 `music` 里喂一条文档，请求体里多写了一个字段 `album`——`music.sd` 里没有它。喂数据的入口不会告诉你「schema 里没有这个字段」，它按 `DocumentTypeManager.getDocumentType("music")` 拿到的类型去构造文档，多余字段被丢掉或者报一条你从没见过的反序列化错误。你回头翻 `.sd`，发现自己以为「schema 是个宽松的 JSON 模板」，其实它是**强类型的字段清单**。

第二件，你把 `year` 的 `indexing` 从 `attribute | summary` 改成了 `summary | index`，想着「这样就能按年份做全文检索了」。部署照样成功，但排序表达式里的 `year` 从此取不到值——因为你刚刚把 `year` 从 attribute 变成了 index，而**排序读的是 attribute，不是 index**。这两者名字不同、存储不同、能做的事也不同，只是它们都写在同一个 `indexing:` 语句里。

第三件，同事在 `video.sd` 里也写了个叫 `fresh` 的 rank-profile，你想在 `music` 的查询里引用它。查询报「unknown rank profile」。你不服：整个应用只有一个 `services.xml`，凭什么同一个名字在 `video` 里能用、到了 `music` 就不行？答案是 rank-profile 的注册表以 **schema 名** 为第一层键，`music` 和 `video` 是两个互不相通的格子，只有一个叫 `[global]` 的特殊格子是共享的。

三件事指向同一个东西：`.sd` 不是配置文件，是**编译期契约**。它被解析成 `Schema` 对象，`Schema` 再派生出喂数据、建索引、查询三端各自要用的配置；三端都按名字去取，而名字的每一层都在解析期被钉死。这一页讲的就是这份契约由哪些表构成、`.sd` 怎么变成这些表、以及为什么改一个字段的 `indexing` 会同时动到三端。

## 一句话职责

`Schema` 是 `.sd` 文件在内存里的唯一表示：它持有**一个** `SDDocumentType`（文档类型）、若干文档外额外字段、一组显式 `Index`、一组 `DocumentSummary` 与一个 `FieldSets`，并记住自己继承哪个 schema、属于哪个 `Application`；它不持有任何文档数据，只是被 `Processing` 里七十多个处理器逐轮补齐之后，交给派生层去生成搜索端、索引端与喂数据端三套配置。

## 机制是什么

### 一份 `.sd` 一个文档类型：`addDocument` 只允许调一次

这是最容易搞反的一条。`Schema` 里的文档类型字段是单数的 `SDDocumentType documentType`，而 `addDocument` 的第一段就是：

```java
public void addDocument(SDDocumentType document) {
    if (documentType != null) {
        throw new IllegalArgumentException("Schema cannot have more than one document");
    }
    documentType = document;
}
```

所以「一个 schema 装多个文档类型」在结构上不成立。多文档类型的场景（比如 `music` 和 `video` 互相引用）是靠**多个 `.sd` 文件、多个 `Schema`、装在同一个 `Application` 里**实现的，不是靠一个 `.sd` 里塞两段 `document`。

那 `Map<String, SDDocumentType>` 在哪？有两处，但都不在 `Schema` 里。一处是 `Application` 的 `Map<String, Schema> schemas`——它按 **schema 名** 索引，构造时发现重名直接抛「Duplicate schema」。另一处是 `SDDocumentType` 自己的 `ownedTypes`（`Map<NewDocumentType.Name, SDDocumentType>`）——它装的是这个文档类型**名下拥有的 struct 类型**，不是并列的文档类型；`addType` 会拒绝「和定义它的文档同名」的 struct。第三处是最后才出现的 `DocumentTypeManager`，它按 `DataTypeName` 索引，是喂数据端真正查名字的地方。

### `Schema` 持有的是「配置的五张表」，不是数据

把 `Schema` 的字段按用途分一下类，`Schema` 的职责边界就清楚了：

| 类别 | 字段 | 类型 | 装的是什么 |
|---|---|---|---|
| 身份 | `name`、`inherited`、`documentsOnly` | `String`、`Optional<String>`、`boolean` | 我是谁、我继承谁、我是不是只有文档没有搜索 |
| 文档形状 | `documentType` | `SDDocumentType` | 唯一的那份字段清单与类型结构 |
| 文档外字段 | `fields` | `Map<String, SDField>` | `document` 块之外声明的额外字段 |
| 索引 | `indices` | `Map<String, Index>` | schema 级显式索引设置 |
| 摘要 | `summaries` | `Map<String, DocumentSummary>` | 显式 `document-summary` |
| 字段集 | `fieldSets` | `FieldSets` | 用户字段集 + 内置字段集 |
| 排序期资源 | `constants`、`onnxModels`、`largeRankingExpressions` | Map / 对象 | rank-profile 可引用的常量与模型 |
| 归属 | `owner`、`applicationPackage`、`deployLogger` | `Application` 等 | 我在哪个应用里、从哪个应用包来 |

没有一列是「文档数据」。`Schema` 里既没有文档 ID，也没有字段值——连一个 `Document` 对象都没有。这一点决定了它的生命周期：它在部署期被构造、被处理、被派生成配置，然后随着配置分发离开 JVM；运行期的查询进程与搜索节点只拿到派生出来的配置，拿不到 `Schema` 本身。

### `index / attribute / summary`：同一条 `indexing` 语句的三个动词

`.sd` 里最像「一行配置干很多事」的就是 `indexing:`。它的语法是一串用 `|` 串联的表达式，解析后落到 `SDField` 的 `indexingScript`（一个 `ScriptExpression`）上。里面真正会「产出结构」的只有三个输出动词，它们各自对应一个 `OutputExpression` 子类：

| 动词 | 表达式类 | 产出什么 | 谁读它 |
|---|---|---|---|
| `index` | `IndexExpression` | 文本倒排索引（词项、位置、posting list） | 索引端派生出的 `indexschema` 配置 |
| `attribute` | `AttributeExpression` | 每文档一份的列存值，可取、可排序、可过滤、可做向量近邻 | 属性端派生出的 `attributes` 配置 |
| `summary` | `SummaryExpression` | 返回给查询端的摘要字段 | 摘要派生出的 `summaries` 配置 |

三者共用同一条语句、同一个输入字段，但落到完全不同的两个数据结构上：`index` 落到 `SDField.indices`（`Map<String, Index>`），`attribute` 落到 `SDField.attributes`（`Map<String, Attribute>`）。`Index` 与 `Attribute` 是两个不相干的类：`Index` 有 `rankType`、`prefix`、`stemming`、`boolIndex`、`hnswIndexParams`；`Attribute` 有 `sorting`、`fastSearch`、`fastAccess`、`mutable`、`paged`、`distanceMetric`、`quantizationParams`。**它们唯一的关系是同名**，`indexing` 语句里没写名字时，`IndexingOutputs` 处理器会把当前字段名补进去。

链路末尾还有一道校验：`AttributeProperties` 处理器会遍历每个字段上声明的 `Attribute`，逐个确认它**确实被某条 `indexing` 语句创建过**，找不到就抛「Attribute '...' in field '...' is not created by the indexing statement」。所以 `attribute: fast-search` 这种参数只能在已经 `indexing: attribute` 的字段上写——参数是给结构的，不是结构本身。

### 名字是唯一的粘合剂：文件名、schema 名、文档类型名

Vespa 里同一个东西有三层名字，每一层都在解析期被校验或使用：

- **文件名 = schema 名**。`IntermediateCollection` 读 `.sd` 时会比对文件名与 `schema` 块里声明的名字，不等就抛「The file containing schema 'X' must be named 'X.sd'」。
- **schema 名 = 注册键**。`Application` 用 `Map<String, Schema>` 按 schema 名装；`RankProfileRegistry` 的第一层键也是 schema 名；搜索端的 `SchemaDef` 同样按 schema 名注册进 `SearchManager`（重名抛「There already exist a schema with this content」）。
- **文档类型名 = 喂数据端的键**。`com.yahoo.document.DocumentTypeManager.getDocumentType(String)` 查的是文档类型名，内部是 `Map<DataTypeName, DocumentType> documentTypes`。配置模型侧另有一个同名职责的仓库 `com.yahoo.documentmodel.DocumentTypeRepo`，它用 `typeByName` 与 `typeById` 双索引装 `NewDocumentType`（重名或重 ID 都抛「already registered」）——两者是两个不同模块的类，不是同一条链的上下游。

平时这三层名字相等，所以看不出区别。但文档类型名**可以**和 schema 名不同：`.sd` 的 `document` 块允许带一个显式标识符，文档类型名就以它为准；`ConvertParsedSchemas` 里搁置了「schema 只能包含同名文档」的校验（源码里那段 `verifyThat` 被注释掉，注释是 `TODO - disallow?`）。更值得记的是 `SearchMustHaveDocument` 这个处理器——它抛的文案是「A search specification must have an equally named document inside of it」，而它的实际判据只有 `schema.getDocument() == null`，**根本不比较名字**。文案在说一件事，代码在做另一件事，排障时按文案推断会走偏。

## 数据结构长什么样

### `Schema` 与 `SDDocumentType` 的分层

`Schema` 站在最上面，`SDDocumentType` 是它唯一的文档形状，字段级对象（`SDField`、`Attribute`、`Index`）挂在下面，派生配置在最底层被产出。

<figure class="wiki-viz" data-viz="vespa-schema-arch-layers" data-kind="arch-layers" data-title="Schema 持有文档类型、额外字段、索引、摘要与字段集五张表，底下才是字段级对象与派生配置"></figure>

### `SDDocumentType` 的四张内部表

`SDDocumentType` 看起来只是「一个文档类型」，实际上它内部叠了四张表，每张表的用途完全不同：

| 字段 | 类型 | 装什么 | 为什么在这里 |
|---|---|---|---|
| `docType` | `DocumentType` | 真正的字段清单（`contentStruct` + 字段迭代器） | 字段存在这里，`fieldSet()` 合并继承字段后返回 |
| `ownedTypes` | `Map<NewDocumentType.Name, SDDocumentType>` | 本类型名下声明的 struct 类型 | struct 不是并列文档类型，但要有名字可用于字段类型 |
| `inheritedTypes` | `Map<DataTypeName, SDDocumentType>` | 继承来的父类型 | 每个类型构造时都会 `inherit(VESPA_DOCUMENT)`，即默认继承 `document` |
| `annotationTypes` | `AnnotationTypeRegistry` | 该文档类型的 annotation 类型 | annotation 是文档级的，跟着文档类型走 |

两个细节值得单独看一眼。其一，`addField` 做的是**大小写不敏感**的重名检查（遍历本类型独有字段逐个 `equalsIgnoreCase`），再加上一条继承期类型检查：父类型里已有同名字段时，数据类型必须完全相等，否则抛「Datatype cannot be different from that of same field in the supertype」。其二，`getField` 支持点号路径：带 `.` 的名字会先取点号前那段、再向它的 struct 追问子字段，取不到再沿 `inheritedTypes` 逐个回退。所以嵌套 struct 的子字段可以按「父字段名.子字段名」一路查下去，不需要在文档类型里平铺。

字段集（field set）是半挂在 `Schema`、半挂在 `SDDocumentType` 上的：`FieldSets` 对象由 `Schema` 创建并持有，`SDDocumentType.getFieldSets()` 一开始是 null；`BuiltInFieldSets` 这个处理器在末尾写一句 `schema.getDocument().setFieldSets(schema.fieldSets())`，把引用「钩」到文档类型上——注释明说这是为了让字段集跟着文档配置一起分发出去。这是一处典型的两段式装配：解析期各建各的，处理期再接线。

### `Attribute` 与 `Index` 的对照

把 `Attribute` 和 `Index` 摆在一起看，`indexing` 语句的两条输出支路就分清了：

| 维度 | `Index` | `Attribute` |
|---|---|---|
| 存储形态 | 倒排表（词项 → 文档列表） | 每文档一份的列存值 |
| 能排序吗 | 不能 | 能（`Sorting`：`UCA` / `RAW` / `LOWERCASE`，含 locale 与 strength） |
| 能取原值吗 | 不能 | 能（`getDataType()` 反推字段类型） |
| 向量近邻 | `hnswIndexParams`（挂索引参数） | `distanceMetric`、`hnswIndexParams`、`quantizationParams`（真正存张量） |
| 集合形态 | 无 | `SINGLE` / `ARRAY` / `WEIGHTEDSET` |
| 特殊能力 | `prefix` 前缀检索、`boolIndex` 布尔检索、`interleavedFeatures` | `fastSearch` / `fastAccess` / `fastRank` / `mutable` / `paged` / `prefetch` |
| 名称来源 | 字段名或显式索引名 | 字段名或显式属性名 |

表格里最实用的一行是「能排序吗」。`.sd` 里写 `sorting: -uca(locale) year` 时，改的是 `Attribute.sorting`，所以字段必须 `indexing: attribute`；写成 `indexing: index` 的话，`SortingSettings` 这个处理器根本看不到它——它压根不是 attribute。

`Attribute` 还有一个隐含默认值：`DEFAULT_DISTANCE_METRIC` 是 `EUCLIDEAN`。也就是说一个张量字段只要变成 attribute，默认就按欧氏距离算近邻；要改成内积得显式写 `distance-metric: innerproduct`。

### 排序配置挂在哪一层

这里有个容易混的点：`.sd` 里有两个「sorting」相关的东西。

- **`attribute` 上的 `sorting`**：影响这个字段能不能被排、怎么排（大小写、locale、升降序）。它在 `Schema` 之下，属于字段级配置。
- **`rank-profile`**：影响一次查询怎么打分、怎么分阶段。它**不在 `Schema` 里**——`Schema` 里没有任何 `rankProfiles` 字段。rank-profile 由 `ParsedRankingConverter` 转换后 `add` 进 `RankProfileRegistry`，而这个注册表的持有者是 `Application`。

`Application` 的构造函数把 `rankProfileRegistry` 直接存成成员，并暴露 `rankProfileRegistry()` 访问器。所以「全应用的 rank-profile 统一注册」这个说法是成立的，但成立的方式很具体：注册表是应用级的，**键的第一层是 schema 名**。`RankProfileRegistry` 内部是 `Map<String, Map<String, RankProfile>>`，`extractName(search)` 把 schema 名当第一层键，schema 为 null 时用字符串 `[global]`。

## 怎么实现的

### 第一步：文件到 `ParsedSchema`，只有一个文档类型的位置

解析入口是 `IntermediateCollection`：它把每个 `.sd` 交给 JavaCC 生成的 `SchemaParser`，产出 `ParsedSchema`。`ParsedSchema` 里能装文档类型的地方只有一个字段 `myDocument`，`addDocument` 的前置检查就是「已经有了就不能再加」。这一层就把「一份 `.sd` 只有一个文档类型」钉死了，比 `Schema.addDocument` 的运行时检查更早。

同一层还做了两件与名字有关的事：`addSchemaFromStringWithFileName` 校验文件名与 schema 名一致；`InheritanceResolver.resolveDocumentInheritance` 把每个文档类型名放进一张跨 schema 的 `Map`，撞名直接抛「duplicate document declaration for X」——所以文档类型名在整个应用里必须唯一，哪怕分属两个 `.sd`。

### 第二步：`ParsedSchema` 到 `Schema` + `SDDocumentType`

`ConvertParsedSchemas.convertToSchemas` 按「被继承者先建」的顺序逐个处理。对每个 `ParsedSchema`：先决定建普通 `Schema` 还是 `DocumentOnlySchema`（后者对应只有 `document` 块、没有 `schema {}` 外壳的纯文档文件），再调 `convertSchema`。

`convertSchema` 的顺序是有讲究的：

1. `convertDocument`：`new SDDocumentType(parsed.name())` → 依次 `addType` 装 struct、`inherit` 接父类型、`addAnnotation` 注册 annotation、`addField` 装字段，最后 `schema.addDocument(document)`。到这一步文档类型才算挂进 schema。
2. 文档外字段：`convertExtraField` → `schema.addExtraField`（重名只记一条 WARNING，不抛错）。
3. 文档外索引：`convertExtraIndex` → `schema.addIndex`。
4. `import field`：先记成 `TemporaryImportedField`，真正解析推迟到处理期。
5. `document-summary`：`convertDocumentSummary` → `schema.addSummary`。
6. `fieldset`：`convertFieldSet` → `schema.fieldSets().addUserFieldSetItem`。
7. rank-profile：先为每个 schema 各加一份 `DefaultRankProfile` 和 `UnrankedRankProfile`，再用 `ParsedRankingConverter` 转换用户写的 profile，逐个 `add` 进注册表。

第 7 步那句「每个 schema 各加一份 default 与 unranked」是理解注册表结构的关键：`default` 这个名字在 `music` 和 `video` 下各存在一份，它们是两个不同的 `RankProfile` 对象，各自 `schema()` 指向自己的 schema。注册表的 `checkForDuplicate` 只对 `default` 与 `unranked` 放行覆盖，其余重名一律抛「Duplicate rank profile」。

### 第三步：处理期把引用补齐

`Schema` 建完时还有一堆悬空引用：字段集没挂到文档类型上、`indexing` 语句里的输出没写字段名、隐式摘要没生成、属性参数没校验。这些由 `Processing.processors()` 里七十多个处理器按固定顺序跑完。

顺序本身是契约。举三个位置敏感的：

- `IndexFieldNames` 用一个以字母开头、其余只允许字母数字与下划线的正则校验字段名。名字合法性在解析期不管，放到这里管——注释说明了原因：解析器允许任意 token 当标识符，语法层面限不住。
- `ReservedDocumentNames` 检查文档类型名不能撞上内置类型名。它的保留集不是手写的，而是从 `SDDocumentType.VESPA_DOCUMENT.getTypes()` 里现场收集的。`Schema` 自己也有一份更长的 `RESERVED_NAMES`（含 `index`、`summary`、`attribute`、`sddocname`、`relevancy` 这些）与 `isReservedName` 判断方法，但它是一个公开的静态工具方法，`config-model` 里没有调用点——这份清单是给别的模块用的，不是这里的关卡。
- `IndexingOutputs` 遍历每个字段的 `indexingScript`，把没写名字的输出补上当前字段名，并在 `validate` 打开时拒绝「写到别的字段」：「Indexing expression '...' attempts to write to a field other than '...'」。
- `AddExtraFieldsToDocument` 把文档外字段里「有索引、有属性或有摘要」的那些真的塞回文档类型（`document.addField`），其余丢弃；撞名时抛「Field shadows another.」。

最后两个是 `IndexingValidation` 与 `IndexingValues`。后者检查的是「文档块里的字段不能被 `indexing` 语句改写」：一旦发现某个输出表达式出现在输入表达式之前、且会 mutate 值，就抛「attempts to modify the value of the document field '...'。Use a field outside the document block instead」。这条规则解释了 `.sd` 的一个写法约束：想在 `indexing` 里做变换（转小写、分词、编码），得在 `document` 块外面声明额外字段，因为文档字段是不可变的。

### 第四步：`Application` 收口，按名字建三张注册表

`Application` 的构造函数是「收口点」，它做五件事：

1. 把 `schemas` 列表转成 `Map<String, Schema>`，重名抛「Duplicate schema 'X'」；逐个 `setOwner(this)`。
2. 收集文档类型：`VESPA_DOCUMENT` 打头，再逐个 schema 取 `getDocument()`。
3. `DocumentReferenceResolver` 解析跨 schema 的引用，`ImportedFieldsEnumerator` 枚举 `import field` 出来的字段。
4. 按 `SearchOrderer` 排出的顺序，对每个 schema 跑一遍 `Processing.process`。
5. `DocumentModelBuilder().build(...)` 产出 `DocumentModel`。

第 5 步产出的 `DocumentModel` 是下游真正用的东西，它内部有两张表：`DocumentTypeRepo`（`typeByName` + `typeById`，文档类型名 → 类型）与 `SearchManager`（`TreeMap<String, SchemaDef>`，schema 名 → 搜索定义）。`DocumentModelBuilder` 对每个 schema 建一个 `SchemaDef`，把字段、索引名、别名灌进去；再建一个 `NewDocumentType` 注册进 `DocumentTypeRepo`。

于是「喂数据 / 建索引 / 查询三端是不是都从同一个 `Schema` 取名字」这个问题有了准确答案：**不是三端各自读 `.sd`，而是三端消费同一批从 `Schema` 派生的产物，且产物里的名字就是 `Schema` 里的名字**。喂数据端查 `DocumentTypeManager.getDocumentType(名字)`；索引端与查询端读派生配置，配置里的 schema 名与字段名直接来自 `Schema`。

<figure class="wiki-viz" data-viz="vespa-schema-name-registry" data-kind="graph-relate" data-title="一份 .sd 到运行时三张按名注册表的链路：文件名、schema 名、文档类型名在哪一步各自登记"></figure>

### 第五步：派生配置，每条支路只读自己关心的那几个字段

`config-model` 的 `derived` 包里，每个 `Derived` 子类对应一份下发配置，它们都是只读 `Schema` 然后吐出配置。`IndexSchema` 是索引端的例子：它跳过没有 `doesIndexing()` 的字段，并且明确注释「tensor 字段的索引不属于文本字段的 index schema」——张量字段的索引走的是属性端那套。`AttributeFields` 走属性端，`Summaries` 走摘要端，`RankProfileList` 走排序端。

分工的后果是：一个字段在 `.sd` 里同时写了 `index` 和 `attribute`，它会出现在两份配置里；只写 `index`，属性端那份配置里就没有它，任何依赖 attribute 的功能（排序、`fast-search` 过滤、张量近邻、`matching-phase` 里的属性访问）全都不可用。

## 一次操作里数据怎么变

拿一个只有两字段的 schema，走一次完整部署加一次喂数据，只看五个东西：`Schema.documentType` 是否非空、文档类型里字段数、`Schema.indices` 条目数、`RankProfileRegistry` 里该 schema 的 profile 数、`DocumentTypeRepo` 里的类型数。

| 步 | 动作 | `documentType` | 文档字段数 | `Schema.indices` | profile 数 | `DocumentTypeRepo` |
|---|---|---|---|---|---|---|
| 0 | `new Schema("music", ...)` | null | 0 | 0 | 0 | 0 |
| 1 | `convertDocument`：建 `SDDocumentType` 并 `addField` 两个字段 | 非空 | 2 | 0 | 0 | 0 |
| 2 | `convertExtraIndex`：`schema.addIndex` | 非空 | 2 | 1 | 0 | 0 |
| 3 | 加 `DefaultRankProfile` 与 `UnrankedRankProfile` | 非空 | 2 | 1 | 2 | 0 |
| 4 | `ParsedRankingConverter` 加用户 profile | 非空 | 2 | 1 | 3 | 0 |
| 5 | `Processing`：`IndexingOutputs` 补字段名 | 非空 | 2 | 1 | 3 | 0 |
| 6 | `Processing`：`AddExtraFieldsToDocument` 回填文档外字段 | 非空 | 3 | 1 | 3 | 0 |
| 7 | `DocumentModelBuilder` 注册文档类型 | 非空 | 3 | 1 | 3 | 1 |

第 1 步之后 `documentType` 就不再是 null，而这正是 `SearchMustHaveDocument` 唯一的判据——所以这个处理器实际拦的是「`.sd` 里没写 `document` 块」，不是「名字不一致」。

第 6 步是最容易被低估的一步。`schemas/music.sd` 里那个在 `document` 块外面的 `popularity` 字段，直到这一步才真正成为文档类型的一部分。在那之前它只是 `Schema.fields` 里的一条额外字段。也就是说：**同名文档类型在派生前的字段数，和派生后的字段数可能不一样**，中间差了「文档外的额外字段里被索引/属性/摘要引用的那些」。

第 2 步的 `addIndex` 值不值得单独做，取决于这个词是否出现在多个字段上。`Schema.getIndex(String)` 会把「schema 级索引」与「所有字段上同名索引」收集到一起，多于一个时调 `consolidateIndices` 合成一个：`rankType` 不一致只记 WARNING 并用第一个，`prefix` 与 `interleavedFeatures` 取或。所以 `index` 语句既可以写在字段里，也可以写在 schema 级——写在哪不影响取用，只影响合并时的优先级。

### 三次偏离正常路径的写入，各自停在哪一步

上面七步是顺利路径。把三个常见改动分别做一次，可以看到失败点分布得很散，而且报错文案与真正原因往往隔着一层：

| 改动 | 停在哪一步 | 报什么 | 实际原因 |
|---|---|---|---|
| `.sd` 里写了两段 `document` | 第 1 步之前 | `already has ... so cannot add ...` | `ParsedSchema` 只有一个 `myDocument` 槽位 |
| 文档类型名与另一个 `.sd` 里的撞了 | 第 1 步的 `InheritanceResolver` | `duplicate document declaration for X` | 文档类型名在整个应用内唯一，不是按文件唯一 |
| `document` 块里只声明 `attribute: fast-search` 而不写 `indexing: attribute` | 第 6 步之后的 `AttributeProperties` | `is not created by the indexing statement` | 属性参数不能凭空造出属性结构 |

第二行是最容易误判的：你改的明明是 `video.sd`，报错却在 `music.sd` 的解析路径上冒出来，因为跨 schema 的重名检查发生在应用级的 `InheritanceResolver` 里，而不是单文件解析里。第三行则说明「参数」与「结构」必须成对出现——`.sd` 里凡是形如 `xxx: 参数` 的写法，都是在给某个已存在的结构加设置，而不是声明结构本身；唯一能声明结构的是 `indexing` 语句里的输出动词。

### 一次喂数据，只碰三张表的最后一张

部署完成后再喂一条文档，走的是完全不同的路径：`DocumentTypeManager.getDocumentType("music")` 按名字取到文档类型，`createDocument(buf)` 走反序列化工厂，产出一个 `Document`。这条路径上不出现 `Schema`、不出现 `Application`、不出现 `RankProfileRegistry`——它们都在部署期结束了生命周期。喂数据端能看到的只有 `DocumentTypeManager` 这张按文档类型名索引的表，以及它背后由 `DocumentModelBuilder` 注册进去的 `NewDocumentType`。

这就是为什么「改 `.sd`」必须重新部署才能生效：三张注册表都是部署期建好、随配置分发的，运行期没有任何一条路径会回头解析 `.sd`。

## 关键取舍

### 取舍一：一个 schema 只装一个文档类型，多类型靠多文件

如果允许一个 `.sd` 写多个 `document`，继承与引用会立刻变复杂：`RankProfileRegistry` 的第一层键该用 schema 名还是文档类型名？`Application.schemas` 与 `DocumentTypeRepo` 两套名字怎么对齐？Vespa 选了最简单的一条：一份 `.sd` = 一个 schema = 一个文档类型，跨类型关系统统通过 `Application` 这一层用「多份 schema + 引用/继承」表达。

代价是「一份配置描述一个应用的全部数据形状」变成「N 份配置 + 一份应用级装配」，好处是每个 `Schema` 都能被独立解析、独立校验、独立派生。**用「文件数量」换掉了「单文件表达力」**，这也是为什么 `DocumentModelBuilder` 需要 `sortDocumentTypes` 做拓扑排序——类型之间的关系直到装配期才需要处理。

### 取舍二：rank-profile 注册表放应用级，键用 schema 名

放在 schema 里最省事，查询时 `schema.rankProfile(name)` 一句就到；但跨 schema 共享一个 profile 就没办法了。Vespa 的做法是把注册表提到 `Application`，内部用 `Map<schemaName, Map<profileName, RankProfile>>`，再加一个 `[global]` 键装 schema 为 null 的 profile。

这份结构同时支持三种查找语义：`get(schema, name)` 严格按 schema 取；`getGlobal(name)` 只取全局；`resolve(docType, name)` 先按文档类型名取、再沿 `getInheritedTypes()` 递归、最后回落到全局。`rankProfilesOf(schema)` 则反过来沿着 schema 的 `inherited()` 向上合并，用 `putIfAbsent` 保证子 schema 覆盖父 schema。

代价是「同名不同 schema」变成一个真实的坑：`video` 里叫 `fresh` 的 profile，`music` 的查询取不到，也没有任何提示说「你是不是想要 video.fresh」。**用「按 schema 隔离」换掉了「随便重名」**。

<figure class="wiki-viz" data-viz="vespa-schema-rankprofile-matrix" data-kind="matrix-grid" data-title="rank-profile 注册键与取用方式的引用矩阵：哪一格命中、哪一格不可见、哪一格靠 [global] 兜底"></figure>

### 取舍三：`index` 与 `attribute` 彻底分成两个类

把两者合成一个「字段存储描述」看起来更整洁：一个字段一份配置，里面标「要倒排、要列存」。Vespa 没这么做，`Index` 与 `Attribute` 各自独立，字段名只是把它们串起来的字符串。

分开的好处是每份派生配置只需要读自己那一半：`IndexSchema` 完全不关心 `sorting`，`AttributeFields` 完全不关心 `stemming`。坏处是**改一个动词的代价不显眼**：把 `indexing: attribute | summary` 改成 `summary | index`，代码上只是字符串变了，配置上却是一个字段从「可按可排可过滤」变成「只能全文检索」，并且在派生阶段不会报错——`AttributeProperties` 只校验「声明了 attribute 就一定要有 indexing 语句创建它」，不校验反向。

### 取舍四：校验分散在处理期，而不是解析期

`Schema` 建完时是一棵「可能不完整」的树：`indexing` 语句里没写输出字段名、字段集没挂到文档类型、隐式摘要没生成。这些统一交给 `Processing` 的固定顺序解决。好处是解析器只管语法，语义规则可以按依赖顺序层层推进（先补字段名，再校验属性是否被创建，最后校验文档字段没被改写）。

代价是**错误位置与错误原因隔了一层**。`AttributeProperties` 报「attribute 不是由 indexing 语句创建的」时，真正的问题可能在三步之前——`OptimizeIlscript` 把某条语句优化掉了，那个 attribute 就再没有创建者。同理，`SearchMustHaveDocument` 的文案与判据不一致，也是「校验散在几十个处理器里、文案各自手写」的直接后果。

## 边界与常见误解

**误解一：以为一个 `Schema` 持有多个 `SDDocumentType`。** `Schema` 里只有单数字段 `documentType`，`addDocument` 第二次调用直接抛「Schema cannot have more than one document」。装多份的是 `Application.schemas`（键是 schema 名）与 `DocumentTypeRepo`（键是文档类型名），两者都不在 `Schema` 里。

**误解二：以为 `Schema` 里存着文档数据。** 它连一个 `Document` 对象都没有。文档值在运行期从 `DocumentTypeManager.createDocument(...)` 反序列化出来，与部署期的 `Schema` 不在同一个生命周期里。把 `Schema` 理解成「运行期的表」会得出「改 `.sd` 能热生效」的错误结论。

**误解三：以为 `SearchMustHaveDocument` 校验 schema 名与文档名相同。** 它的文案是「must have an equally named document inside of it」，但判据只有 `schema.getDocument() == null`。解析期那条同名校验在 `ParsedSchema.addDocument` 里被注释掉了（注释写着 `TODO - disallow?`）。真正强制同名的是**文件名与 schema 名**，那一条在 `IntermediateCollection` 里。

**误解四：以为 `indexing: index` 的字段可以排序。** 排序读的是 `Attribute.sorting`，`index` 产出的是倒排索引，两者是不同的类。要排序必须 `indexing: attribute`，并且 `sorting:` 语句作用在属性上。

**误解五：以为 `attribute: fast-search` 可以单独声明。** `AttributeProperties` 会逐个校验「这个 attribute 有没有被某条 `indexing` 语句创建过」，没有就抛「is not created by the indexing statement」。属性参数是给结构的，不能凭空造结构。

**误解六：以为 schema 级 `index` 语句和字段级 `index` 语句是两个东西。** 取用时会被 `getIndex` 合并：`consolidateIndices` 把同名索引的设置合成一个，`rankType` 冲突只记 WARNING。写在哪只影响合并顺序，不影响最终能不能查到。

**误解七：以为 `document` 块里的字段能在 `indexing` 里被改写。** `IndexingValues` 会检查文档字段索引脚本的不可变性，发现「先 mutate 再输出」就抛错并提示用文档外字段。想在索引期做变换，字段必须声明在 `document` 块外面。

**误解八：以为 `default` 与 `unranked` 是全局共享的一份。** 每个 schema 都会各自 `add` 一份 `DefaultRankProfile` 和 `UnrankedRankProfile`，它们的 `schema()` 指向各自的 schema。注册表对这两个名字放行覆盖，对其它名字一律拒绝重名。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `config-model/src/main/java/com/yahoo/schema/Schema.java` | `Schema` | 配置五张表的持有者 |
| `config-model/src/main/java/com/yahoo/schema/Schema.java` | `addDocument` | 唯一性检查：第二次调用即抛错 |
| `config-model/src/main/java/com/yahoo/schema/Schema.java` | `getConcreteField` | 额外字段优先于文档字段的取用顺序 |
| `config-model/src/main/java/com/yahoo/schema/Schema.java` | `consolidateIndices` | schema 级与字段级同名索引的合并 |
| `config-model/src/main/java/com/yahoo/schema/document/SDDocumentType.java` | `SDDocumentType` | 文档形状：字段、struct、annotation、继承 |
| `config-model/src/main/java/com/yahoo/schema/document/SDDocumentType.java` | `fieldSet` | 合并继承字段后的字段快照 |
| `config-model/src/main/java/com/yahoo/schema/Application.java` | `Application` | 收口点：schema 表、rank-profile 注册表、文档模型 |
| `config-model/src/main/java/com/yahoo/schema/RankProfileRegistry.java` | `extractName` | 第一层键：schema 名或 `[global]` |
| `config-model/src/main/java/com/yahoo/schema/RankProfileRegistry.java` | `resolve` | 文档类型 → 继承链 → 全局的三级回落 |
| `config-model/src/main/java/com/yahoo/schema/parser/ConvertParsedSchemas.java` | `convertDocument` | `.sd` 的文档块变成 `SDDocumentType` 并挂进 schema |
| `config-model/src/main/java/com/yahoo/schema/processing/Processing.java` | `processors` | 七十多个处理器的固定执行顺序 |
| `config-model/src/main/java/com/yahoo/schema/processing/IndexingOutputs.java` | `IndexingOutputs` | 给 `index`/`attribute`/`summary` 补字段名 |
| `config-model/src/main/java/com/yahoo/schema/document/Attribute.java` | `Attribute` | 属性结构：sorting、fast-search、距离度量 |
| `config-model/src/main/java/com/yahoo/schema/DocumentModelBuilder.java` | `addToModel` | 把 schema 变成 `SchemaDef` 与 `NewDocumentType` |

## 参考

- [Vespa 源码仓库](https://github.com/vespa-engine/vespa)：`Schema`、`SDDocumentType`、`RankProfileRegistry` 与派生层的全部实现。
- [Vespa 官方文档：Schemas](https://docs.vespa.ai/en/schemas.html)：`.sd` 的完整语法，含 `document`、`field`、`rank-profile`、`document-summary`。
- [Vespa 官方文档：Attributes](https://docs.vespa.ai/en/attributes.html)：`attribute` 与 `index` 的存储差别、可排序性与内存代价。
- [Vespa 官方文档：Ranking](https://docs.vespa.ai/en/ranking.html)：rank-profile 的继承、分阶段打分与全局 profile 语义。

## 与主核 / AI 的关系

主核的 catalog 与这份 `Schema` 解决同一个问题：**如何把「数据的形状」变成编译期契约，让写入端、索引端、查询端都不靠自己猜**。差别在契约放在哪。

**契约的载体 vs 契约的持久化。** `Schema` 是部署期内存对象，派生成配置后分发出去；主核把类型写进系统表，任何会话都能用 SQL 查。前者省掉了元数据的存储与事务，后者换来了「schema 可以被查询、被版本追溯」。给 agent 做长期记忆时，后者更重要——agent 需要随时问「我有哪些实体类型、字段是什么」，而不是重读一遍配置文件。

**名字的三层 vs 名字的一层。** Vespa 这里有文件名、schema 名、文档类型名三层，平时相等所以看不出成本，一旦不等就出现「文案说同名、代码不比较」这类裂缝。主核只有一套 `schema.table.column` 命名空间，反而没有这个问题。**能用一层名字就别用三层**，这是这一页最便宜的一条教训。

**`index` 与 `attribute` 分离的启示。** 同一个字段宣称「可检索」和「可排序」是两个能力，Vespa 用两个类把它们分开，于是「改一个动词」变成一次能力切换。给 agent 设计存储时应当显式建模这种能力位（可检索 / 可过滤 / 可排序 / 可近邻），而不是一个笼统的 `indexed: true`。

**校验顺序即语义。** 七十多个处理器按固定顺序跑，`AddExtraFieldsToDocument` 必须在 `IndexingOutputs` 之后、`AttributeProperties` 之后，顺序一动校验结论就变。凡是「靠顺序保证」的约束，重构一次就丢——这一条与主核里靠 DDL 顺序建目录、靠 WAL 顺序恢复是同一类风险，值得在 agent 的编排层显式写成阶段名而不是隐含在函数调用次序里。
