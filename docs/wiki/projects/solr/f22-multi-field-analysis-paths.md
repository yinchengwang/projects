---
project: solr
feature: multi-field-analysis-paths
title: 多字段分析路径：一份文本、多条分析链
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/schema/IndexSchema.java
    symbols: [registerCopyField, getCopyFieldsList, isCopyFieldTarget, copyFieldTargetCounts, getFieldOrNull, getFieldType]
  - path: solr/core/src/java/org/apache/solr/schema/CopyField.java
    symbols: [CopyField, getSource, getDestination, getMaxChars, getLimitedValue, UNLIMITED]
  - path: solr/core/src/java/org/apache/solr/update/DocumentBuilder.java
    symbols: [toDocument, getCopyFieldsList, addCopyFields, addOriginalField, addField, usedFields]
  - path: solr/core/src/java/org/apache/solr/schema/TextField.java
    symbols: [TextField, getFieldQuery, parseFieldQuery, getQueryAnalyzer, getMultiTermAnalyzer, getIndexAnalyzer]
  - path: solr/core/src/java/org/apache/solr/schema/FieldType.java
    symbols: [FieldType, getIndexAnalyzer, getQueryAnalyzer, supportsAnalyzers, createField]
  - path: solr/core/src/test/org/apache/solr/schema/CopyFieldTest.java
    symbols: [testCopyFieldFunctionality, testGetMaxChars, text_en, highlight, functionality]
  - path: solr/core/src/test-files/solr/collection1/conf/schema-copyfield-test.xml
    symbols: [title_stemmed, title_lettertok, text_en, highlight, maxChars]
---

# 多字段分析路径：一份文本、多条分析链

## 先讲个场景

一篇文档的标题是 `Wi-Fi at the Café`。产品需求同时要三件事：用户搜 `wifi` 或 `wi fi` 要能命中（全文路径，切词并小写）；管理员按标题原文排序、精确过滤要拿到未切词的形态（字符串路径）；搜索结果里要高亮出用户真正输入的那段文本（高亮路径）。如果只有一个 `title` 字段、只挂一条分析链，这三件事互相打架——为全文召回挂了切词器，精确排序就失去原始词形；为每个字段各写一份值，写入方又得知道所有字段的存在。Solr 的做法是把同一份输入在写入阶段复制到多个目标字段，每个目标字段用自己的字段类型与分析链：`title` 做全文，`title_stemmed` 做词干化，`highlight` 保留可高亮的原文。查询时由查询里指定的字段名决定走哪条分析链。这一页讲清楚这份「复制 + 按字段分派」的机制，以及为什么查错字段会得到看似意外的结果。

<figure class="wiki-viz" data-viz="solr-multifield-copy-relations" data-kind="graph-relate" data-title="原始字段到多个分析字段的复制关系"></figure>

## 一句话职责

写入时 `IndexSchema.getCopyFieldsList` 找出源字段的全部 `CopyField` 目标，`DocumentBuilder.addCopyFields` 把同一份值按各目标字段的类型写进多个字段；查询时 `TextField.getFieldQuery` 按查询里指定的字段取对应分析器，于是精确匹配与全文匹配能在同一个索引里并存。

## 机制是什么

### CopyField 是一张「源 → 目标 → 最多字符数」的映射

`CopyField` 类持有 `source`、`destination` 两个 `SchemaField` 与一个 `maxChars`。构造时 `maxChars` 可以是 `UNLIMITED` 常量，也可以是正整数；测试 `CopyFieldTest.testGetMaxChars` 断言传 1000 时 `getMaxChars()` 返回 1000。文件里还有一个对负数的校验——传 -1000 会抛异常，消息含 "can't have a negative value"。`getLimitedValue(String)` 在 `maxChars>0` 时截断输入，`DocumentBuilder` 正是靠它实现「复制时最多留多少字符」。`schema-copyfield-test.xml` 里的 `<copyField source="text_en" dest="highlight" maxChars="25"/>` 就是这条能力的实际用例：把进全文路径的文本截短后再写进高亮字段。

### 字段类型是分析链的载体

每个字段声明时带一个 `type`，比如 `title` 用 `text`、`title_stemmed` 用 `porterfilt`、`highlight` 用 `text`。`FieldType` 持有 `indexAnalyzer` 与 `queryAnalyzer` 两套分析器（这就是前面「索引与查询双分析路径」那页讲的三件套），`supportsAnalyzers()` 表明这个类型是否有分析能力。`TextField.getFieldQuery` 的实现是一行：`return parseFieldQuery(parser, getQueryAnalyzer(), field.getName(), externalVal);`——查询用的分析器来自「这个字段的类型」，字段名决定分析器，这是整页最核心的一行代码。写入侧则是 `FieldType.createField` 把值变成可索引的 `IndexableField`，由索引分析器处理文本。同一个值复制到不同字段，就自然走了不同的分析链——不需要在复制逻辑里显式指定分析器，字段类型已经决定了。

### registerCopyField 在 schema 加载期建映射

`IndexSchema.registerCopyField(String source, String dest, int maxChars)` 在加载 schema 时把 `<copyField>` 声明变成内存映射。它先解析 source 与 dest 是不是 glob（含单个 `*` 且在开头或结尾才算合法 glob，否则抛 `SolrException`），再分别解析源/目标 `SchemaField`：可能是显式字段、动态字段原型，或显式 glob 匹配的字段集合。解析成功后做两件事：`copyFieldsMap.get(source).add(new CopyField(sourceSchemaField, destSchemaField, maxChars))`，以及 `incrementCopyFieldTargetCount(destSchemaField)` 把目标字段的引用计数加一。第二个动作支撑 `isCopyFieldTarget(SchemaField)`，让 schema 知道哪些字段是复制目标——`BadIndexSchemaTest` 里 uniqueKey 不能是 copyField 目标这条校验，正是靠它拦下的。

### getCopyFieldsList 把静态与动态复制合并

`IndexSchema.getCopyFieldsList(String sourceField)` 返回该源的所有复制目标：先遍历 `dynamicCopyFields`，对每个 `dynamicCopy.matches(sourceField)` 的条目生成一个新的 `CopyField`（用 `getField(sourceField)` 做源、`dynamicCopy.getTargetField(sourceField)` 做目标、带上 `dynamicCopy.maxChars`）；再把 `copyFieldsMap.get(sourceField)` 里静态登记的复制目标追加进去。静态与动态两条来源在这里合并成一个列表交给写入路径。这也是 `<copyField source="*_t" dest="text"/>` 这类通配声明能生效的原因——它不预先展开成每个字段的条目，而是在查询复制关系时按模式匹配现场生成。

### DocumentBuilder 在写 Document 阶段做复制

`DocumentBuilder.toDocument` 遍历输入文档的字段，对每个字段先 `schema.getCopyFieldsList(name)` 取目标列表，再用 `addCopyFields` 把值写进目标字段。核心循环在 `addCopyFields`：遍历每个 `CopyField cf`，取 `cf.getDestination()`，检查目标是否已用过——非 multiValued 的目标收到第二个值就抛 `SolrException(BAD_REQUEST)`，消息 "Multiple values encountered for non multiValued copy field"；再把值（必要时用 `cf.getLimitedValue` 截断）交给 `addField(out, destinationField, fieldValue, ...)`，最后把目标字段名记进 `usedFields`。这段逻辑说明复制发生在「建 Lucene Document」的时刻，而且目标字段的分析由它自己的 `FieldType.createField` 完成。

### 复制不是万能：类型约束与 uniqueKey 保护

`addCopyFields` 里有一条特殊约束：源类型是 `DenseVectorField` 而目标不是时，若源字段由 `*` 通配复制则跳过，否则抛 `SolrException("The copy field destination must be a DenseVectorField: ...")`。`DocumentBuilderTest` 里 `vector3` 复制到 `vector_f_p` 的失败断言就是这条。uniqueKey 也不能作为复制目标——`BadIndexSchemaTest.doTest("bad-schema-uniquekey-is-copyfield-dest.xml", ...)` 断言 schema 加载期就报 "can not be the dest of a copyField"。这些约束说明复制是「同构的值再分发」，不是任意类型转换：目标字段的类型必须对源值有意义，唯一标识不能被绕过。

<figure class="wiki-viz" data-viz="solr-multifield-query-route" data-kind="flow-chart" data-title="查询按字段选择分析器的完整路径"></figure>

## 数据结构长什么样

### schema-copyfield-test.xml 的复制拓扑

这份测试 schema 定义了多组复制声明：`<copyField source="title" dest="title_stemmed"/>`、`<copyField source="title" dest="title_lettertok"/>`、`<copyField source="title" dest="text"/>`、`<copyField source="subject" dest="text"/>`、`<copyField source="*_t" dest="text"/>`、`<copyField source="text_en" dest="highlight" maxChars="25"/>`、`<copyField source="title_*" dest="text"/>`、`<copyField source="*" dest="catchall_t"/>`。这几条覆盖了本页要讲的全部形态：一对多（title 复制到三个目标）、多对一（title、subject、`*_t` 都汇进 `text`）、动态源（`*_t`、`*`）与字符截断（text_en→highlight 限 25 字符）。`schema-copyfield-test.xml` 里还定义了 `title_stemmed`、`title_lettertok`、`highlight` 等字段类型，各自挂不同分析器。

### CopyFieldTest 的实测用例

`testCopyFieldFunctionality` 写入一个文档：`id=5`、`title="test copy field"`、`text_en="this is a simple test of the copy field functionality"`。随后两次查询揭示复制效果：查 `text_en:simple` 命中 id=5（直接查源字段），查 `highlight:simple` 也命中 id=5（复制目标字段），而且返回的高亮片段是 `this is a simple test of `——正好是 `maxChars=25` 截出来的前缀。接着查 `text_en:functionality` 命中，但查 `highlight:functionality` 返回 0——因为 25 字符的截断把 `functionality` 切掉了。这一对断言把「复制 + 截断 + 按字段分析」三件事串成一个可验证的事实链，引用时必须限定在这几个具体词与 25 字符上，不外推其他截断长度。

### copyFieldsMap 与 copyFieldTargetCounts

`IndexSchema` 用 `protected Map<String, List<CopyField>> copyFieldsMap = new HashMap<>()` 存静态复制映射，键是源字段名，值是该源的 CopyField 列表；用 `protected Map<SchemaField, Integer> copyFieldTargetCounts = new HashMap<>()` 记目标字段被多少条规则引用。`getCopyFieldsMap()` 返回不可修改视图，`getDynamicCopyFields()` 返回动态复制数组。两个结构服务不同目的：前者是写入时取目标的快表，后者是 schema 演进时判断「删字段会不会留下悬空复制」的依据——`ManagedIndexSchema` 增减字段时都要同步维护这两个结构以及 `dynamicCopyFields`。

### 一条值在四个字段里的形态

以 `text_en="this is a simple test of the copy field functionality"` 为例，同一份文本在不同字段里经历不同处理：`text_en` 字段用它自己的 `text` 类型分析链，保留全文词项；`highlight` 字段先被截断到 25 字符（`"this is a simple test of "`），再用 `text` 类型分析，只留下前缀里的词；`text` 字段汇入 title/subject 等多个来源的值，形成一个多值全文(field)；`catchall_t` 通过 `*` 收到几乎所有字段的值。物理上这是四份索引项，逻辑上是同一份输入——这份冗余是「一个字段一条分析链」的直接代价。

### usedFields  preventing 重复值

`DocumentBuilder.addCopyFields` 用 `usedFields` 这个 `Set<String>` 记录已经写过的目标字段名。每次复制前检查 `destHasValues = usedFields.contains(destinationField.getName())`，若目标不是 multiValued 且已经有值，就抛异常。这个集合同时覆盖原始字段与复制目标——`addOriginalField` 写完后也把字段名放进 `usedFields`。它的作用是让「多个源复制进同一个单值目标」在写入期就失败，而不是静默覆盖。多对一复制要想成立，目标字段必须声明 `multiValued="true"`。

### 查询侧的字段名分派

`TextField.getFieldQuery` 只有一行有效代码，但它把「查询字段名 → 分析器」的绑定做实了：查询 `q=text_en:simple` 时，`QParser` 解析出字段名 `text_en`，从 schema 取到对应 `SchemaField` 与 `FieldType`（`TextField`），调 `getFieldQuery` 拿到查询分析器，文本 `simple` 经该分析器切成词项，生成 TermQuery 或短语查询。查询 `q=highlight:simple` 时走的是 `highlight` 字段的类型——虽然值是复制过去的，分析链却是目标字段自己的。这条分派解释了一个常见困惑：为什么同一段文本在两个字段里查出来的高亮和命中数不同——因为查询字段名换了分析器。

## 怎么实现的

### 第一步：className 与 name 两种声明都在 schema 里

`<copyField>` 节点只描述「源、目标、最多字符数」，不描述任何分析器。分析器属于字段类型，由 `<fieldType>` 声明。写入方只需提供 `text_en` 一个字段的值，复制规则由 schema 静态定义；查询方按字段名指定要走哪条链。这个分离让「一份输入、多条分析」成为可能：复制逻辑不关心分析，分析逻辑不关心复制来源。

### 第二步：加载期解析复制规则

`IndexSchema` 构造时读 `<copyField>` 节点，调 `registerCopyField(source, dest, maxChars)`。方法先校验 source/dest 的 glob 合法性（多于一个 `*`、`*` 不在首尾都判非法），再根据显式字段表与动态字段表把源名与目标名解析成 `SchemaField`。解析可能命中四种情况：显式字段、动态字段原型、显式 glob 匹配、动态 glob 匹配——每种都决定 `CopyField` 里两个 `SchemaField` 的来处。解析成功写进 `copyFieldsMap` 并给目标计数加一。

### 第三步：写入阶段取目标列表

`DocumentBuilder.toDocument` 处理每个输入字段时先调 `schema.getCopyFieldsList(name)`。这个方法把动态匹配的 CopyField 与静态列表合并返回。注意 `getField(sourceField)` 在这里被调用——如果源字段名不存在会怎样取决于 schema 的严格程度，但通配匹配的源一定来自已知字段。返回列表为空时 `copyFields` 被置 null，跳过复制逻辑。这一步是「按源字段找目标」的快路径。

### 第四步：逐目标写入并校验

`addCopyFields` 的循环做四件事：取目标字段；检查非 multiValued 目标是否已有值；按 `maxChars` 截断（只对 `CharSequence` 且 `maxChars>0` 生效）；调 `addField` 写入。写入时用的是目标字段的 `FieldType.createField`，因此目标字段的分析器在这一步生效——源值经过目标分析链才变成倒排词项。`usedFields.add(destinationField.getName())` 把目标记下，防止后续源再写进同一个单值目标。

### 第五步：分析器由字段类型提供，不随复制传递

`FieldType.getIndexAnalyzer()` 与 `getQueryAnalyzer()` 返回该类型的两套分析器，`supportsAnalyzers()` 表明类型是否支持分析。复制过去的 `CharSequence` 在目标字段里走目标类型的 `createField`，由目标类型的索引分析器处理；查询时 `TextField.getFieldQuery` 用目标类型的查询分析器处理查询词。源字段用了什么分析器对目标毫无影响——这正是「每条目标字段有独立分析链」的实现含义。多字段并存不需要复制代码知道任何分析细节。

### 第六步：查询字段名决定分析器

查询解析阶段，`QParser` 把 `field:value` 里的字段名交给 schema 查到 `SchemaField`，再调其类型的 `getFieldQuery`。对 `TextField` 而言就是 `parseFieldQuery(parser, getQueryAnalyzer(), field.getName(), externalVal)`。这一步把所有「为什么查这个字段命中、查那个字段不命中」的问题收敛到一个变量：查询里写的是哪个字段。前面三页讲的停用词、字符过滤、词干还原，都是各字段分析链里的一段过滤器——查询落到哪个字段，就吃到哪条链的处理。

### 第七步：多词项查询走独立分析器

`TextField.getMultiTermAnalyzer()` 返回多词项分析器，供通配符、前缀、范围查询使用。它与 `getQueryAnalyzer()` 是独立的两份——`FieldTypePluginLoader` 在加载时可通过 `constructMultiTermAnalyzer` 显式构造。若某字段没有显式声明多词项分析器，它会退回查询分析器。对复制字段而言，这意味着精确查询与通配查询在同一字段里也可能走不同的字符/词元处理路径——排查复制字段的通配查询异常时，要同时看这两份分析器。

### 第八步：schema 演进时维护复制结构

`ManagedIndexSchema.addFields` 在加新字段时检查 `copyFieldNames`（新增字段要挂的复制规则），逐个 `newSchema.registerCopyField(newField.getName(), copyField)`；删字段时走 `removeCopyFieldSource` 与遍历 `copyFieldsMap`，把涉及被删字段的复制规则收集到 `copyFieldsToRebuild`，再从新 schema 里剔除，`copyFieldTargetCounts` 相应减少。`SchemaManager` 的 v2 API 也提供 `ADD_COPY_FIELD` / `DELETE_COPY_FIELD` 操作，经 `managedIndexSchema.addCopyFields` / `deleteCopyFields` 落库。这些路径保证运行期增删字段后，复制映射与计数不会留下悬空引用——`TestBulkSchemaAPI` 里「不能删被复制规则引用的字段」的断言正是这条约束的外显。

### 第九步：测试把行为固化成契约

`CopyFieldTest` 把复制行为钉成断言：`getSource`/`getDestination`/`getMaxChars` 三个 getter 的返回值、`testCopyFieldFunctionality` 中 `text_en:simple` 与 `highlight:simple` 都命中 id=5、`highlight:functionality` 返回 0（因为 25 字符截断）。`TestSchemaResource` 与 `TestCopyFieldCollectionResource` 用 `source`/`dest`/`maxChars` 三元组断言 REST 视图里的复制规则清单。这些断言是本页能确信「复制字段可查、截断会砍词、REST 可枚举复制规则」的依据——所有事实都限定在测试覆盖的具体字段与词上，不外推。

### 第十步：回源码核标识符

本页出现的标识符都能定位：`registerCopyField`、`getCopyFieldsList`、`isCopyFieldTarget`、`copyFieldTargetCounts` 在 `IndexSchema.java`；`CopyField`、`getLimitedValue`、`UNLIMITED` 在 `CopyField.java`；`toDocument`、`addCopyFields`、`usedFields` 在 `DocumentBuilder.java`；`getFieldQuery`、`parseFieldQuery`、`getMultiTermAnalyzer` 在 `TextField.java`；`testCopyFieldFunctionality`、`testGetMaxChars` 在 `CopyFieldTest.java`；`title_stemmed`、`title_lettertok`、`maxChars` 在 `schema-copyfield-test.xml`。

<figure class="wiki-viz" data-viz="solr-multifield-analysis-branches" data-kind="flow-chart" data-title="同一份文本经不同字段分析链的分叉"></figure>

## 一次操作里数据怎么变

跟踪一个文档写入与两次查询，看同一份文本在源字段与复制目标里怎么分叉。

| 阶段 | 数据形态 | 发生了什么 |
|---|---|---|
| 输入文档 | `id=5`、`title="test copy field"`、`text_en="this is a simple test of the copy field functionality"` | 写入方只提供这两个字段的值 |
| 取复制目标 | `text_en → [highlight(maxChars=25)]`；`title → [title_stemmed, title_lettertok, text]` | `getCopyFieldsList` 合并静态与动态规则 |
| 写源字段 | `text_en` 按自身类型分析，全文词项进倒排 | `addOriginalField` + 源类型 `createField` |
| 写复制目标 | `highlight` 收到 `"this is a simple test of "`（截断到 25 字符）再按 highlight 类型分析 | `addCopyFields` → `getLimitedValue` → 目标类型 `createField` |
| 查 `text_en:simple` | 命中 id=5 | 查询字段名 `text_en` → 该字段查询分析器 → 词项 `simple` 命中 |
| 查 `highlight:simple` | 命中 id=5，高亮片段为 `"this is a simple test of "` | 查询字段名 `highlight` → 截断后的词项仍含 `simple` |
| 查 `highlight:functionality` | 0 命中 | `functionality` 落在第 25 字符之后，被 `maxChars` 截掉 |

七个观察点。**第一，写入方无感知**：`adoc` 只传了 `title` 与 `text_en`，复制目标由 schema 定义，调用方不需要知道 `highlight` 的存在。**第二，截断发生在分析之前**：`getLimitedValue` 先把 CharSequence 截短，再交给目标字段类型处理，所以 `highlight` 字段里根本没有 `functionality` 的词项——不是查询分析器把它过滤了，而是它从未被写进去。**第三，目标字段的分析链独立**：`highlight` 用 `text` 类型、`title_stemmed` 用 `porterfilt` 类型，同一份 `title` 复制到两者后分别按各自链切词，互不干扰。**第四，多对一并入多值字段**：`title`、`subject`、`*_t` 都汇进 `text`，因此 `text` 必须 `multiValued="true"`，否则 `addCopyFields` 的 `destHasValues` 检查会抛异常。**第五，通配源按模式现场展开**：`<copyField source="*" dest="catchall_t"/>` 不预先列出所有字段，`getCopyFieldsList` 调用时按 `DynamicCopy.matches` 动态匹配。**第六，查询字段决定分析器**：同一份文本在 `text_en` 与 `highlight` 都能查到 `simple`，是因为两个字段的查询分析器都能从各自文本里切出 `simple`；查 `functionality` 只在 `text_en` 命中，是因为只有它的文本里还保留着这个词。**第七，删除与演进有约束**：uniqueKey 不能是复制目标，删字段前要先删掉引用它的复制规则——`isCopyFieldTarget` 与 `copyFieldTargetCounts` 支撑这些校验。

把这组事实与前一页的字符过滤对照，会看到两条不同的「改变文本形态」路径：字符过滤在分词前改写**同一个字段**的 Reader，影响该字段所有词元；多字段复制则在写入阶段把**同一份值**分给多个字段，每个字段再按自己的链改写。前者是纵向的一层，后者是横向的分叉。两者都遵循「两侧对称」原则——复制字段的查询侧必须用目标字段的查询分析器，正如字符过滤必须在索引侧与查询侧都声明。查错字段之所以得到意外结果，本质上就是这条对称性被破坏：用一个字段的分析器去查另一个字段的分析结果。

## 关键取舍

**源码事实**：`CopyField` 持有 source/destination/maxChars 与 `UNLIMITED`；`registerCopyField` 校验 glob 并写 `copyFieldsMap` 与 `copyFieldTargetCounts`；`getCopyFieldsList` 合并动态匹配与静态列表；`DocumentBuilder.addCopyFields` 检查非 multiValued 目标重复值、按 `getLimitedValue` 截断、用目标类型 `addField`；`TextField.getFieldQuery` 用 `getQueryAnalyzer()`；`CopyFieldTest` 断言 `text_en:simple` 与 `highlight:simple` 都命中、`highlight:functionality` 为 0。

**架构推论**：把复制放在写入阶段而不是查询阶段，换来的是查询路径极简——查询只按字段名取分析器，不需要「同时查五个字段再合并」的额外逻辑。代价是写入放大：一份输入在索引里存多份，磁盘与写入成本上升，而且改复制规则要重建索引才能影响已有文档。这是典型的「读快写重」取舍。

**取舍点**：复制 vs eDisMax 的多字段查询。前者在写入时把值分散到多个字段，查询只打一个字段，适合「精确字段与全文字段并存」；后者在查询时把一个词打到多个字段并取最大分（`qf`），适合「临时跨字段检索、不想改 schema」。两者解决不同问题，测试目录里两套都存在。

**取舍点**：截断长度。`maxChars=25` 让高亮字段保持短小，代价是尾部词永远查不到——`CopyFieldTest` 的 `highlight:functionality` 返回 0 就是证据。截断长度是产品决策：太短丢词，太长失去节省空间的意义，必须按字段用途定。

**架构推论**：`copyFieldTargetCounts` 用整数引用计数支撑 schema 演进，是一种「用简单数据结构换复杂约束校验」的手法。它让「删字段会不会破坏复制」变成一次 HashMap 查找，而不是遍历全部规则。agent 设计可演进系统时，与其每次全量扫描，不如在写入时就维护一份计数或索引，让约束检查变成常数时间。

## 边界与常见误解

- **以为复制会复制分析器**：其实复制的只是值；每个目标字段用自己的 `FieldType.createField` 与分析链处理，源字段的分析器对目标毫无影响。
- **以为 `maxChars` 在查询时截断**：其实 `getLimitedValue` 在写入阶段就截了，目标字段里根本没有尾部词；`highlight:functionality` 返回 0 是因为词没写进去，不是查询侧过滤。
- **以为多个源能复制到同一个单值字段**：其实 `addCopyFields` 的 `destHasValues` 检查会抛 `SolrException("Multiple values encountered for non multiValued copy field")`；多对一复制的目标必须 `multiValued="true"`。
- **以为 uniqueKey 可以作为复制目标**：其实 `BadIndexSchemaTest` 断言 schema 加载期就报 "can not be the dest of a copyField"。
- **以为 `<copyField source="*">` 会预先展开成所有字段**：其实它存在 `dynamicCopyFields` 里，`getCopyFieldsList` 调用时按模式现场匹配生成 CopyField。
- **以为查任何字段都用同一个查询分析器**：其实 `TextField.getFieldQuery` 用 `getQueryAnalyzer()`，而分析器属于字段类型；查询字段名换了，分析链就换了，查错字段会得到意外结果。
- **以为复制目标字段不需要声明类型**：其实每个目标字段必须有自己的 `type`，分析器与 `createField` 都由它提供；复制规则只管「值去哪」，不管「怎么分析」。
- **以为改复制规则立即影响已有文档**：其实复制发生在写入阶段，规则改动只影响之后写入的文档；已有文档要重建索引才会按新规则分发。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/schema/IndexSchema.java` | `registerCopyField` / `getCopyFieldsList` / `isCopyFieldTarget` | 建复制映射、合并动态与静态目标、支撑演进校验 |
| `solr/core/src/java/org/apache/solr/schema/CopyField.java` | `getMaxChars` / `getLimitedValue` / `UNLIMITED` | 承载源、目标与截断长度 |
| `solr/core/src/java/org/apache/solr/update/DocumentBuilder.java` | `addCopyFields` / `usedFields` / `addField` | 写入阶段复制值、拒绝单值目标多值、按目标类型建字段 |
| `solr/core/src/java/org/apache/solr/schema/TextField.java` | `getFieldQuery` / `parseFieldQuery` / `getMultiTermAnalyzer` | 查询字段名决定分析器 |
| `solr/core/src/java/org/apache/solr/schema/FieldType.java` | `getIndexAnalyzer` / `getQueryAnalyzer` / `supportsAnalyzers` | 字段类型提供两套分析器 |
| `solr/core/src/test/org/apache/solr/schema/CopyFieldTest.java` | `testCopyFieldFunctionality` / `testGetMaxChars` | 固化复制命中与 25 字符截断行为 |
| `solr/core/src/test-files/solr/collection1/conf/schema-copyfield-test.xml` | `title_stemmed` / `title_lettertok` / `highlight` / `maxChars` | 一对多、多对一、动态源与截断的声明样本 |

## 参考

- [Apache Solr 源码仓库](https://github.com/apache/solr)
- [Solr 参考指南：复制字段](https://solr.apache.org/guide/solr/latest/indexing-guide/schema-elements.html)
- [Solr 参考指南：分析器、分词器与过滤器](https://solr.apache.org/guide/solr/latest/indexing-guide/analyzers.html)
- [Lucene Analyzer API](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/analysis/Analyzer.html)

## 与主核 / AI 的关系

对照主核 `engine/db/`：主核的表列是单一物理存储，一个值只按该列的类型处理一次；Solr 在写入阶段把同一份值复制到多个字段，各字段按自己的分析链建倒排——用写入放大换查询侧的灵活分派。这是「一份数据、多种访问路径」的经典实现。

**其一，按访问路径决定物理布局。** `title` 为全文复制出去、`highlight` 为展示复制出去、`catchall_t` 为兜底复制出去——每条路径有独立的物理表示。agent 存记忆时同样该问：这段内容将来要被精确查、模糊查、还是展示？按答案决定写入时要建几种索引，而不是查询时再临时转换。

**其二，字段名就是路由键。** `TextField.getFieldQuery` 一行代码把查询字段名绑定到分析器——路由信息藏在查询里，不需要额外元数据。agent 的工具调用与检索接口也应让「走哪条处理链」显式体现在请求的一个字段里，让分派点单一、可审计。

**其三，截断是产品决策，不是技术细节。** `maxChars=25` 让 `functionality` 永远查不到，这不是 bug 而是取舍。agent 设计缓存、摘要、索引裁剪时也要把「截到哪里」当契约来定，并在文档与测试里写清后果。

**其四，读快写重的边界要清楚。** 复制把成本放在写入与存储，换来查询路径极简；一旦复制规则变化，已有数据要重建。agent 面对类似选择时，要明确「变更规则的代价由谁承担」，并让这个代价可见——Solr 用 schema 演进校验与测试把复制规则的约束钉死，是值得借鉴的做法。
