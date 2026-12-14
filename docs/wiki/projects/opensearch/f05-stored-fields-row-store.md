---
project: opensearch
feature: stored-fields-row-store
title: Stored Fields 与行存：按文档号取回原文
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/mapper/StoredFieldFetcher.java
    symbols: [StoredFieldFetcher, fetch, SingleFieldsVisitor, storedFields, document]
  - path: server/src/main/java/org/opensearch/index/fieldvisitor/SingleFieldsVisitor.java
    symbols: [SingleFieldsVisitor, needsField, addValue, valueForDisplay, binaryField, stringField]
  - path: server/src/main/java/org/opensearch/index/fieldvisitor/FieldsVisitor.java
    symbols: [FieldsVisitor, needsField, postProcess, requiredFields, Status]
  - path: server/src/main/java/org/opensearch/search/fetch/FetchPhase.java
    symbols: [FetchPhase, createStoredFieldsVisitor, storedFieldsContext, CustomFieldsVisitor, storedFields]
  - path: server/src/main/java/org/opensearch/search/fetch/StoredFieldsContext.java
    symbols: [StoredFieldsContext, fetchFields, fieldNames]
  - path: server/src/main/java/org/opensearch/index/get/ShardGetService.java
    symbols: [ShardGetService, get, storedFields, fieldVisitor]
---

# Stored Fields 与行存：按文档号取回原文

## 先讲个场景

你在 OpenSearch 里执行一条 GET，指定 `_source` 或 `_fields` 拿回原始 JSON；或者在搜索命中里打开 `_source`。倒排索引只回答"哪个文档含这个词"，并不保留当初提交的原文。原文存在 Lucene 的行存里——写入时把文档需要保留的字段序列化进压缩块，取回时给一个 doc id 就定位到块、解压、按字段名取出值。这就是 Stored Fields：一条与倒排方向相反、按文档号组织的读取路径。

OpenSearch 这一侧有意思的地方不在文件格式——它直接用 Lucene 的 `StoredFieldsFormat`——而在"怎么决定读哪些字段、怎么把 Lucene 的原值转成用户看到的值"。`FetchPhase.createStoredFieldsVisitor` 根据请求构造不同的 `FieldsVisitor`；`StoredFieldFetcher` 为派生字段用一个只取单字段的 `SingleFieldsVisitor`。理解"需求先变成 visitor，再由 visitor 决定 Lucene 解压时要不要取某个字段"，是理解 OpenSearch 取回路径的关键。

这种设计把"取回策略"与"文件格式"分开：Lucene 管字节怎么压、怎么按 doc id 定位；OpenSearch 管业务层需要哪些字段、值怎么展示。两侧的边界就是 `StoredFieldVisitor` 接口——一边是 Lucene 在解压时不断问"这个字段要不要"，另一边是 OpenSearch 在 visitor 里回答并收集。把这条边界看清楚，就不会把"字段筛选"误以为是 Lucene 文件格式的一部分。

## 一句话职责

Stored Fields 把文档原文按 doc id 分块压缩存储；OpenSearch 用 `StoredFieldsContext` 汇总请求需要哪些字段，用 `FieldsVisitor`/`SingleFieldsVisitor` 在 Lucene 解压行存块时只挑需要的字段，再经 `valueForDisplay` 转成展示值。

## 机制是什么

### 行存与倒排是相反的组织方式

倒排索引把"词项 → 文档号列表"组织成词项字典加 postings，适合"哪个文档含这个词"。行存把"文档号 → 字段值"组织成按 doc id 排列的压缩块，适合"这篇文档的原文是什么"。两者在写入时同时生成，查询时各自服务不同阶段：倒排决定命中集合，行存提供取回内容。OpenSearch 没有自己重写这套格式——`FetchPhase` 里 `currentReaderContext.reader().storedFields()::document` 直接拿 Lucene 的 `StoredFields` 读取器。

### visitor 把"要哪些字段"下推进解压过程

`StoredFieldVisitor` 是 Lucene 在解压行存块时回调的接口，核心方法是 `needsField(FieldInfo)`——返回 `YES` 表示这个字段要取，`NO` 不要，`STOP` 表示后面都不用看了。OpenSearch 的 `FieldsVisitor.needsField` 先从 `requiredFields` 集合里 remove 字段名，命中返 YES；`_ignored` 字段总是 YES；`requiredFields` 空了就返 STOP，否则 NO。这个设计让"只取部分字段"真正省下反序列化的成本，而不是解压后再丢掉。

### 三种 visitor 对应三种取回形态

`FieldsVisitor` 是全功能版：它同时处理 `_source`（二进制）、`_id`（Uid 解码）与普通字段，并在 `postProcess` 里把每个值经 `fieldType.valueForDisplay` 转成展示形式。`CustomFieldsVisitor` 继承它，指定一组字段名。`SingleFieldsVisitor` 最精简，只服务一个 `MappedFieldType`：`needsField` 只比对这一个字段的名字，且明确不返回 STOP，因为多值字段可能还有后续值。

### createStoredFieldsVisitor 是请求到 visitor 的翻译

`FetchPhase.createStoredFieldsVisitor(context, storedToRequestedFields)` 先取 `context.storedFieldsContext()`。若为 null 且既没有脚本字段也没有 fetchSource 上下文，就默认打开 `_source`；若 `fetchFields() == false` 则彻底不取行存，返回 null。否则遍历请求里的字段名：`_source` 特殊处理，转成 `FetchSourceContext`；其余名字经 `simpleMatchToFullName` 展开，再按 `fieldType.name()` 归并到 `storedToRequestedFields`，最后构造 `CustomFieldsVisitor`。

### StoredFieldFetcher 服务派生字段

`StoredFieldFetcher` 继承 `FieldValueFetcher`，构造时接收一个 `MappedFieldType` 与字段名。它的 `fetch(reader, docId)` 只有三步：造一个 `SingleFieldsVisitor`、调 `reader.storedFields().document(docId, singleFieldsVisitor)`、返回 visitor 收集的 `values`。`BinaryFieldMapper`、`BooleanFieldMapper`、`DateFieldMapper`、`KeywordFieldMapper`、`NumberFieldMapper`、`TextFieldMapper` 等都在派生字段生成路径里用它——这些字段值不在 `_source` 里时，就从行存里按单字段取回。

<figure class="wiki-viz" data-viz="os-stored-fields-visitors" data-kind="struct-layout" data-title="三种 StoredFieldVisitor 的职责与字段布局"></figure>

## 数据结构长什么样

### StoredFieldsContext 的三态

| 请求形态 | storedFieldsContext | createStoredFieldsVisitor 的返回 |
|---|---|---|
| 未指定 `_fields` | null | `FieldsVisitor`，默认打开 `_source` |
| `fetchFields() == false` | 非空且关闭 | null，完全不读行存 |
| 指定了字段名 | 非空且打开 | `CustomFieldsVisitor`，只取列出的字段 |

这里的三态直接决定 IO：返回 null 时 `FetchPhase` 完全不碰行存；返回 `CustomFieldsVisitor` 时 Lucene 只反序列化需要的字段；返回 `FieldsVisitor` 时取 `_source` 与元数据。一个看似普通的 `_fields` 参数，落到源码里就是三套不同的读取路径。

### FieldsVisitor 的内部状态

`FieldsVisitor` 构造时接收 `loadSource`、source 字段名、includes/excludes、codecSourceExcludes，初始化 `requiredFields` 为 `HashSet` 并调 `reset()`。`needsField` 用 `requiredFields.remove(name)` 做成员判断兼删除——判断"要不要"与"已经取过就别再取"合成一步。`_ignored` 被特殊对待，注释解释它作为第一个元数据 mapper 加入，所以它的 stored 字段总是出现在列表前面，必须显式接住。

### SingleFieldsVisitor 只持有一个字段

`SingleFieldsVisitor` 只有两个字段：`field`（MappedFieldType）与 `destination`（List<Object>）。`addValue` 调 `field.valueForDisplay(value)` 后加入列表；`binaryField` 对 `_id` 做 `Uid.decodeId(value)`，其他二进制值包成 `BytesRef`；`stringField`、`intField`、`longField` 都直接 addValue。`needsField` 比对 `fieldInfo.name.equals(field.name())`，只匹配这一个字段。

### postProcess 把原值转成展示值

`FieldsVisitor.postProcess(fieldTypeLookup)` 遍历 `fields()` 的每个条目，按字段名查 `MappedFieldType`，找不到就抛 `IllegalStateException` 说字段在索引里却不在 mapping 里。找到就对值的每个元素调 `valueForDisplay` 原地替换。`SingleFieldsVisitor` 在 `addValue` 时就做转换，两者时机不同但结果一致——Lucene 返回的是内部存储表示，用户看到的是展示表示，中间必须有这一步。

### FetchPhase 里的字段归并

`storedToRequestedFields` 是 `Map<String, Set<String>>`：key 是 stored 字段名，value 是请求里的字段模式集合。`FetchPhase` 遍历请求字段，把每个模式经 `simpleMatchToFullName` 展开成具体字段名，再按 `fieldType.name()` 归并。这样多个请求模式指向同一个 stored 字段时只取一次行存，最后再按各自的展示规则返回——"一次解压、多种展示"的归并。

### codecSourceExcludes 与源过滤

`FieldsVisitor` 构造时除了 includes/excludes，还有一个 `codecSourceExcludes` 参数。`FetchPhase.codecSourceExcludes(context, requestSourceExcludes)` 在请求顶层算出这组排除项，传给 visitor。注释指出 `_source` 里某些字段可以在读取时安全剪除（例如 `RecoverySourcePruneMergePolicy` 处理过的字段）——这些字段在写入时被 codec 排除了一部分内容，读取时再按这组规则过滤。也就是说 source 的过滤分两层：写入时的 codec 排除与读取时的 visitor 排除，两者都要对齐才能让返回的 JSON 符合请求。

### 元数据字段的优先级

`FieldsVisitor.needsField` 对 `_ignored` 特殊处理，注释说它作为第一个元数据 mapper 加入，所以 stored 字段出现在行的最前面。这个"位置即优先级"的约定让 visitor 不必为 `_ignored` 单独维护状态——它总在 requiredFields 判断之前被接住。`_id` 与 `_source` 也各有专属处理分支（`Uid.decodeId`、`BytesArray`），不进普通字段 map。于是行存里的字段被分成三类：元数据、source、普通字段，各自走不同的解析路径，最后才在 GetResult 里汇合。

<figure class="wiki-viz" data-viz="os-stored-fields-fetch-flow" data-kind="flow-chart" data-title="从请求字段名到 StoredFieldVisitor 的分叉"></figure>

## 怎么实现的

### 第一步：请求侧解析 storedFields

`StoredFieldsContext` 从 REST 请求构造，保存 `fetchFields` 布尔与 `fieldNames` 列表。`SearchService` 在构建搜索上下文时调 `context.storedFieldsContext(source.storedFields())` 把它挂到上下文。`DefaultSearchContext.hasStoredFields()` 判据是 `storedFields == null || storedFields.fetchFields()`——未指定或显式开启都算有，显式关闭才算无。

### 第二步：FetchPhase 决定 visitor 形态

`createStoredFieldsVisitor` 先看 `storedFieldsContext == null`。为 null 时若没有脚本字段与 fetchSource 上下文，就补一个 `FetchSourceContext.FETCH_SOURCE`，再按 `sourceRequired(context)` 决定是否 loadSource。非 null 且 `fetchFields() == false` 直接返回 null。否则进入字段遍历分支，构造 `CustomFieldsVisitor`。

### 第三步：字段名归并到 storedToRequestedFields

遍历 `storedFieldsContext.fieldNames()`，遇到 `_source` 就转成 `FetchSourceContext` 并 continue；其余用 `context.mapperService().simpleMatchToFullName(fieldNameOrPattern)` 展开。对每个具体字段查 `context.fieldType(fieldName)`：为 null 且是对象字段就抛 `isn't a leaf field`，否则用 `fieldType.name()` 作为 key、`computeIfAbsent` 出 HashSet，加入请求字段名。若字段不存在但也不是对象字段，静默忽略——缺失路径不该让查询失败。

### 第四步：Lucene 解压时 visitor 筛选字段

`FetchPhase` 用 `fieldReader = currentReaderContext.reader().storedFields()::document` 作为读取函数。它把 fieldReader 与 visitor 传给 `loadStoredFields`。Lucene 在遍历行的字段时回调 `visitor.needsField(FieldInfo)`，`FieldsVisitor` 从 requiredFields 里 remove 决定取不取；集合空了返回 STOP，让 Lucene 提前结束这一行的字段遍历。

### 第五步：visitor 收集原值

`FieldsVisitor` 的 `binaryField`/`stringField`/`intField`/`longField` 把值加进 `fields()` map；`_source` 存成 `BytesArray`，`_id` 经 `Uid.decodeId` 解码。`SingleFieldsVisitor` 则只收集它关心的那一个字段，其他字段的 `needsField` 返回 NO。两者都把"字段筛选"与"值收集"合在同一个 visitor 里，不做两遍扫描。

### 第六步：postProcess 统一转展示值

`FieldsVisitor.postProcess(fieldTypeLookup)` 把收集到的内部值逐个换成展示值。若字段在索引里但不在 mapping 里，抛 `IllegalStateException`——这是个明确的契约：行存里的字段必须都能在 mapping 里找到类型定义。`SingleFieldsVisitor` 在 `addValue` 里直接转，因为只有一个字段，无需延迟。

### 第七步：派生字段走 StoredFieldFetcher

对于 `_source` 里没有、但 mapping 里声明了 `store: true` 的字段，派生字段机制用 `StoredFieldFetcher.fetch` 取值。它每次 new 一个 `SingleFieldsVisitor`，读一次行存，返回一个 list。`DerivedFieldGenerator` 把这个 list 包装成派生字段的值。这条路径让"字段值不在 _source 里"的情况也能通过 `_fields` 取回。

### 第八步：GET 路径复用同一套 visitor

`ShardGetService` 在 get 请求里也用 `FieldsVisitor`，构造后调 `fieldVisitor.postProcess(mapperService::fieldType)`，再生成 `GetResult`。搜索抓取与单文档 GET 共用同样的 visitor 与展示转换逻辑——区别只在入口，取回机制是同一套。这也是为什么 `_fields` 参数在 search 与 get 两个 API 里行为一致。

### 字段名的两层映射

请求里的字段名与行存里的 stored 字段名不是一回事。`FetchPhase` 用 `simpleMatchToFullName` 把用户写的模式展开成具体字段路径，再按 `MappedFieldType.name()` 归并出真正的 stored 字段名——一个 stored 字段可能对应多个请求路径（例如同一个多字段的多个子字段）。`storedToRequestedFields` 这个 `Map<String, Set<String>>` 就是把"多个请求名"映射到"一个 stored 名"。取回时 Lucene 只按 stored 名找字段，返回时再按请求名分别展示——这层映射让"一次解压、多个字段视图"成立。

### 空结果的三态差异

`_fields` 请求的三种形态会产出不同的空结果：未指定时取 `_source`，返回完整文档；显式 `fetchFields()==false` 时 visitor 为 null，连空 map 都没有；指定了字段但字段没有 stored 值时，`CustomFieldsVisitor` 的 `fields()` 是空 map，`fillDocAndMetaFields` 不会往 hit 里写任何 DocumentField。三种"空"在源码里是三个不同对象，不是一个 null 走天下。理解这一点，才能解释为什么有时 `_fields` 返回空对象、有时连字段都不出现。

### 第九步：不取行存时彻底跳过

`storedFieldsContext.fetchFields() == false` 时 `createStoredFieldsVisitor` 返回 null，`FetchPhase` 不会为这个命中读任何行存字节。这对只做聚合、只要 `_source` 中某些路径、或完全不需要文档内容的查询很重要——少一次随机读、少一次解压。OpenSearch 把这个决定放在请求解析阶段，而不是读了一半再判断。

<figure class="wiki-viz" data-viz="os-stored-fields-absence" data-kind="state-diff" data-title="有无 stored 与不同 _fields 请求下的取回结果"></figure>

## 一次操作里数据怎么变

跟踪一篇文档写入后以四种方式取回，看四个量：visitor 形态、读取字段、展示转换、结果。

| 步 | 请求 | visitor | 读取内容 | 结果 |
|---|---|---|---|---|
| 0 | GET 默认 | FieldsVisitor | `_source` + `_id` | 完整 JSON |
| 1 | `_fields: title` | CustomFieldsVisitor | title 的 stored 值 | 只有 title |
| 2 | `_fields: false` | null | 不读行存 | 没有文档字段 |
| 3 | 派生字段读取 | SingleFieldsVisitor | 单个字段的 stored 值 | 派生字段值 |

### 第 0 步：默认取回整篇 source

未指定 storedFields 时，`createStoredFieldsVisitor` 补上 `FETCH_SOURCE`，构造 `FieldsVisitor(loadSource=true, ...)`。visitor 的 `needsField` 会接住 `_source` 与 `_id`，`binaryField` 把 source 存成 `BytesArray`、把 id 解码。`postProcess` 把普通字段转成展示值。用户拿到完整原文。

### 第 1 步：只取 title

`_fields: title` 让 `storedFieldsContext.fieldNames()` 包含 "title"。归并后 `storedToRequestedFields` 的 key 是 title 的 stored 字段名，`CustomFieldsVisitor` 只把它放进 requiredFields。Lucene 解压行存块时，`needsField` 对其他字段返回 NO/STOP，只把 title 的值收进 map。结果里只有 title，省下其他字段的反序列化成本。

### 第 2 步：显式关闭 stored fields

`_fields: false` 让 `fetchFields()` 返回 false，`createStoredFieldsVisitor` 返回 null。`FetchPhase` 完全不读行存——没有解压、没有 visitor、没有 postProcess。这对只要聚合结果的查询是纯粹的节省。

### 第 3 步：派生字段从行存取值

若某字段值只在行存里（mapping 配了 store），派生字段生成器用 `StoredFieldFetcher`。`fetch(reader, docId)` 造 `SingleFieldsVisitor`，`reader.storedFields().document(docId, visitor)`，`needsField` 只认这一个字段，`addValue` 用 `valueForDisplay` 转换。返回一个 list 交给上游。注意它不返回 STOP——多值字段需要继续收集后续值。

### 筛选发生在解压时而非解压后

回看四步，OpenSearch 的"取哪些字段"不是先把整行读出来再过滤，而是通过 `needsField` 把决定下推到 Lucene 遍历 stored 字段的过程中。这是 visitor 模式在这里的核心价值：字段筛选与值收集合成一遍扫描，既省 IO 又省对象分配。理解这一点，才会明白为什么 `SingleFieldsVisitor` 的 `needsField` 不能简单返回 STOP——那会漏掉多值字段的后续值。

### 派生字段为何单独走一条路

有人会问：既然 `FieldsVisitor` 已经能取任意字段，为什么还要 `StoredFieldFetcher` + `SingleFieldsVisitor` 这一套？答案是派生字段的取值时机不同。搜索命中时，`FetchPhase` 已经知道要取哪些字段，可以一次构造一个多字段 visitor；而派生字段是在生成 `DerivedFieldGenerator` 时按需取值——每次只有一个目标字段、一个 doc id。为这种"单点查询"造一个带 source、id、requiredFields 的完整 `FieldsVisitor` 太重，`SingleFieldsVisitor` 用两个字段就够。两条路径服务两种访问形态，不是重复实现。

### valueForDisplay 的统一边界

`FieldsVisitor.postProcess` 与 `SingleFieldsVisitor.addValue` 都调 `fieldType.valueForDisplay`，只是时机不同。这个方法是 Lucene 内部值与用户可见值的分界：日期字段把毫秒时间戳转成格式化字符串，地理字段把编码值转成坐标对象，数值字段处理缺失值。所有取回路径都必须经过它，否则用户会看到编码后的原始字节。把这条边界固定在一个方法上，意味着新增字段类型时只需实现一次转换，所有取回路径自动生效——这是 visitor 之外另一处值得注意的收敛点。

## 关键取舍

### 取舍一：全功能 visitor vs. 单字段 visitor

`FieldsVisitor` 一次取多个字段与元数据，适合搜索命中；`SingleFieldsVisitor` 一次只取一个字段，适合派生字段。前者功能全但状态多，后者极简但每次都要 new。两种形态并存让常见路径都能走最精简的实现。

### 取舍二：needsField 返回 STOP vs. NO

`FieldsVisitor` 在 requiredFields 空后返回 STOP，让 Lucene 提前结束；`SingleFieldsVisitor` 明确不返回 STOP，因为多值字段可能还有值。同一接口在不同场景有不同策略——正确性优先于微小的性能收益。

### 取舍三：延迟 postProcess vs. 立即转换

`FieldsVisitor` 收集完再统一 postProcess，便于批量处理与一致性校验；`SingleFieldsVisitor` 在 addValue 时立即转换，因为字段唯一、无需批量。时机不同但语义一致——用户永远看到展示值而非内部编码。

### 取舍四：缺字段静默忽略 vs. 报错

`FetchPhase` 对"字段不存在且不是对象字段"静默忽略，因为 schema 演进来里缺失路径是正常的；但 `postProcess` 遇到"索引里有、mapping 里没有"的字段则抛错，因为那是真正的不一致。区分对待让系统在演进与损坏之间划出清晰界限。

## 边界与常见误解

**误解一：以为 OpenSearch 自己实现行存格式。** 它直接用 Lucene 的 `StoredFieldsFormat`，`FetchPhase` 里是 `reader().storedFields()::document`。

**误解二：以为取回字段是先读整行再过滤。** 字段筛选通过 `needsField` 下推到 Lucene 遍历 stored 字段的过程中，一遍完成。

**误解三：以为 SingleFieldsVisitor 会返回 STOP 提速。** 明确不会——多值字段可能还有后续值，返回 STOP 会漏数据。

**误解四：以为 `_fields: false` 只是不显示字段。** 它让 visitor 为 null，完全不读行存字节。

**误解五：以为 `_source` 字段走 stringField。** `FieldsVisitor.binaryField` 处理它，存成 `BytesArray`；`_id` 也是二进制，用 `Uid.decodeId` 解码。

**误解六：以为行存里的值就是用户看到的值。** `postProcess`/`addValue` 会调 `fieldType.valueForDisplay` 转成展示形式。

**误解七：以为字段不存在就报错。** 非对象字段的缺失路径被静默忽略；只有对象字段被指定为叶子字段时才报 `isn't a leaf field`。

**误解八：以为搜索与 GET 用的 visitor 不同。** 两者都用 `FieldsVisitor` 与 `postProcess`，只是入口不同。

**误解九：以为 source 的过滤只有请求 excludes 一层。** 还有写入时 codec 的 `codecSourceExcludes`，两层要对齐。

**误解十：以为三个 visitor 只是性能变体。** 它们对应三种语义不同的请求形态，返回空结果时也走不同路径。

**误解十一：以为派生字段复用 FieldsVisitor。** 它用极简的 `SingleFieldsVisitor`，每次只取一个字段的 stored 值。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/opensearch/search/fetch/FetchPhase.java` | `createStoredFieldsVisitor` | 请求三态翻译成不同 visitor |
| `server/src/main/java/org/opensearch/index/fieldvisitor/FieldsVisitor.java` | `needsField` | 字段筛选下推到 Lucene 遍历 |
| `server/src/main/java/org/opensearch/index/fieldvisitor/FieldsVisitor.java` | `postProcess` | 内部值转展示值 |
| `server/src/main/java/org/opensearch/index/fieldvisitor/SingleFieldsVisitor.java` | `fetch` 对应实现 | 单字段派生值取回 |
| `server/src/main/java/org/opensearch/index/mapper/StoredFieldFetcher.java` | `fetch` | 派生字段从行存取一个字段 |

## 参考

- [OpenSearch 官方仓库](https://github.com/opensearch-project/OpenSearch)：`FetchPhase`、`FieldsVisitor`、`StoredFieldFetcher` 的源码出处。
- [Lucene StoredFieldVisitor 文档](https://lucene.apache.org/core/9_12_0/core/org/apache/lucene/index/StoredFieldVisitor.html)：字段筛选回调接口。
- [OpenSearch fields 与 _source 文档](https://opensearch.org/docs/latest/search-plugins/searching-data/fields/)：`fields` 参数的行为说明。

## 与主核 / AI 的关系

主核按行读取时用固定的列解码，OpenSearch 把"读哪些列"下推到解压过程。五条工程启示：

1. **筛选要下推到数据源。** `needsField` 让字段筛选发生在遍历时，而不是读完整行再丢——少一次分配就少一次 GC。
2. **同一接口按场景给不同实现。** 全功能与单字段两种 visitor 并存，各自把状态降到最少。
3. **正确性别牺牲于微优化。** `SingleFieldsVisitor` 明知 STOP 更快仍不用，因为多值语义不允许。
4. **内部表示与展示表示要显式分层。** `valueForDisplay` 是这条边界，所有取回路径都必须经过它。
5. **区分"演进中的缺失"与"真实不一致"。** 缺失字段静默忽略、索引里有 mapping 里没有则抛错——把两类情况分开处理。
