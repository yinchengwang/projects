---
project: vespa
feature: summary-expression-storage
title: SummaryExpression 与摘要读取：返回内容如何从独立文档路径取回
page_type: feature
schema_version: 2
refs:
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/SummaryExpression.java
    symbols: [SummaryExpression, SummaryExpression, equals]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/OutputExpression.java
    symbols: [OutputExpression, doExecute, setInputType, setOutputType, getFieldName]
  - path: config-model/src/main/java/com/yahoo/schema/document/SDField.java
    symbols: [SDField, doesSummarying, addSummaryFieldSources, setIndexingScript, getSummaryFields]
  - path: config-model/src/main/java/com/yahoo/schema/derived/VsmSummary.java
    symbols: [VsmSummary, doMapField, getConfig]
  - path: searchcore/src/vespa/searchcore/proton/docsummary/documentstoreadapter.cpp
    symbols: [DocumentStoreAdapter, get_document]
  - path: searchlib/src/vespa/searchlib/docstore/documentstore.cpp
    symbols: [DocumentStore, read]
  - path: searchsummary/src/vespa/searchsummary/docsummary/docsum_store_document.cpp
    symbols: [DocsumStoreDocument, get_field_value, insert_summary_field, insert_juniper_field]
  - path: searchsummary/src/vespa/searchsummary/docsummary/docsumwriter.cpp
    symbols: [DynamicDocsumWriter, insertDocsum, resolveClassInfo]
  - path: searchcore/src/vespa/searchcore/proton/docsummary/summaryflushtarget.cpp
    symbols: [SummaryFlushTarget, SummaryFlushTarget, internal_init_flush]
  - path: config-model/src/main/java/com/yahoo/vespa/documentmodel/SummaryField.java
    symbols: [SummaryField, getSourceField, getTransform, getVsmCommand, setTransform]
---

# SummaryExpression 与摘要读取：返回内容如何从独立文档路径取回

## 先讲个场景

一篇商品文档记录 `title` 为 `Running Shoes`、`stock` 为 `42`，还可能有用于过滤的属性与用于检索的索引字段。用户搜索后，界面只请求两个字段：`title` 和 `stock`，不需要查询命中时匹配过的倒排词项，也不需要把全部属性列返回。在这条路径里，处理结果的代码先确定返回类，再以命中的局部文档 ID 打开一份文档存储视图，按 `title` 等名字取值并组装成返回对象。`summary` 表达式的意义就在于，**某一份计算后的字段值可以有摘要用途**；但这句话不意味着它把内容写进倒排，也不意味着搜索就在摘要里匹配。

把这一页同上一页连起来看：三个 `OutputExpression` 在脚本运行阶段都只把一个名字和当前值交给上下文。到返回时，是摘要适配器、摘要文档读取与动态 writer 决定能拿到什么。这里也不把「属于摘要返回类」与「之前在脚本里写过 `SummaryExpression`」视为同义；配置可以把一个摘要输出指向某些源字段，并在请求时选择不同的摘要类。下面以包含普通摘要文档的常用路径解释，区分摘要值的存在、被取回和被展示三个状态。

## 一句话职责

`SummaryExpression` 是向输出适配器写一个字段名的 `OutputExpression` 子类；它自身没有把内容推入倒排或立即生成响应对象的逻辑。配置侧的摘要角色、摘要字段的源定义及 writer 选择决定可展示的数据；返回时 `DynamicDocsumWriter` 根据所需字段选择读取或生成，普通摘要路径经 `IDocsumStore` 取得文档视图，再从其中按字段名填空，并把结果写入返回对象。

## 机制是什么

### 脚本侧只是一个可识别的输出点

在 `input title | lowercase | summary title` 这样的脚本中，`summary` 前的当前值会成为父类 `doExecute` 传给 `setFieldValue` 的值。若目标字段确有摘要与存储安排，后续喂入可以带上这份值；但返回路径常要的是一条文档是否被检索到以及它有哪些返回字段，不只是收到了这个脚本节点。`doesSummarying` 通过 `containsExpression(SummaryExpression.class)` 回答某种脚本中是否出现摘要输出；`addSummaryFieldSources` 在摘要字段声明中加源名时也检查这个事实。脚本的结构、字段的摘要配置、哪一类摘要在查询时被要求，是三层相互关联但可分别排查的对象。

### 摘要存储与倒排/属性并不共用同一张查询表

`DocumentStore` 是 `search::IDocumentStore` 的实现；有关文档序列化的读写及缓存能在这里看到。`DocumentStoreAdapter.get_document` 用局部 `docId` 调 `docStore.read`，把返回文档封装为 `DocsumStoreDocument`。当我们只追普通文档摘要，真正的数据源是这份文档视图，`get_field_value` 再按字段名取值。它没有先向倒排求一个词项、再找包含该词项的文档；匹配发生在处理器之前，返回只根据命中文档 ID 与请求字段进行装配。属性列可由具体字段 writer 使用，但并非所有摘要字段都是列，也不是每一条请求都会执行属性或索引访问。

### 常用一对多关系：一个输出类选多个摘要文档字段

`DynamicDocsumWriter.insertDocsum` 遍历结果类的条目。若此次字段被要求且值不是默认值，一般输出条目会作为一个新输出对象成员填入相应名称。如果条目没有专用 field writer，它调用 `doc.insert_summary_field`。这解释了一个输出类可以用多个字段分别取内容，而不从倒排侧累积字段值列表。检索命中集与每个命中的返回内容并非同一对象：处理器用命中的 ID 顺序引用文档，writer 为每个需要返回的命中构造它对应的输出内容。

### 并非所有生成字段都保存了一份普通摘要

`resolveClassInfo` 算出 `all_fields_generated`。若这个返回类的字段可以全部现场生成，writer 直接跳过取摘要文档这一块；在各条目上调用各自的 `DocsumFieldWriter.insert_field`，传入的是空文档指针。这里属性值、计算量或其他生成过程都由 writer 负责，不应误读为源码证明读取文档能返回任何计算字段。普通保存的字段、可计算字段、专用字段 writer 的混用路径都从同一个返回类入口出发，缺少文档存储值不一定意味着返回一定失败，要看这条分支。

<figure class="wiki-viz" data-viz="vespa-summary-retrieve" data-kind="graph-relate" data-title="从命中文档到摘要返回字段的指向关系"></figure>

## 数据结构长什么样

**返回字段配置与脚本节点不同。** `com.yahoo.vespa.documentmodel.SummaryField` 不是 `indexinglanguage` 的那个 `SummaryExpression`。`SummaryField` 有名字、类型、`SummaryTransform transform`、`VsmCommand` 以及 `LinkedHashSet<Source> sources` 等配置状态；它还要描述哪些结构子字段参与输出。`getSourceField()` 通常以摘要名对应的名字开始，若配置了源便取优先源名；`getTransform()`/`setTransform()` 和 `getVsmCommand()` 告诉下游采用何种摘要处理。`setTransform` 对 `DYNAMICTEASER` 或 `BOLDED` 会设置 `VsmCommand.FLATTENJUNIPER`。这些字段是配置行为的描述，而不是请求到来时为每条返回值实时建立的缓存表。

**VsmSummary 的分类映射。** 该类以 `LinkedHashMap<SummaryField, List<String>>` 存摘要字段与文档源名列表。`derive` 用默认摘要类作来源，经 `doMapField` 决定是否增加该映射，再经 `getConfig` 写出 `summary`、`document.field` 和 `command`。`doMapField` 检查同名普通字段、结构子字段、来源总数与 `FLATTENJUNIPER` 等条件；某些满足默认布局的字段不必再生成一条显式映射。这是流式 VSM 摘要派生的一条具体路径，不等于普通文档存储里曾经按它配置了一张新磁盘表。

**命中文档、存储响应与返回条目。**

1. `DocumentStore` 的文档字节值构造为 `DocsumStoreDocument`。它持有 `std::unique_ptr<document::Document>`，要访问时，通过文档类型和值查找函数取得 `DocsumStoreFieldValue`。
2. `IDocsumStore` 的 `get_document` 产出可查询的 `IDocsumStoreDocument`。这些接口把一次请求中命中的文档值与组装字段的代码区分开；`DocsumStoreDocument` 实现了接口中普通摘要、Juniper 和文档 ID 的插入动作。
3. 动态 writer 持有 `ResultConfig`；`resolveClassInfo` 查出名字对应的结果类和是否所有字段生成，处理函数确定返回条目时再查 `need_field`。响应表达式写在 `vespalib::slime` 对象中，不是把整篇源 Document 直接塞成正文。

**返回空值的几种表示。** `DocumentStoreAdapter.get_document` 拿不到文档时返回空指针；`DocsumStoreDocument.get_field_value` 在不存在命中文档、字段找不到或源中没取到值时最终返回空 `DocsumStoreFieldValue`。`insert_summary_field` 只在字段值有效时才调用填充。若请求字段全部由 writer 现场生成，源文档本身可为空。字面上都能显示为「没东西」，后端却是不同层级的事实；不能一律称为索引没有命中，也不能都称为摘要未配置。

**摘要字段的声明和实际取值对象不可混成一张表。** 配置里 `SummaryField` 对象说明某个对外摘要字段的名字、数据、候选来源和显现方式；它不保存每次请求的 `title`、`stock`。反过来，`DocsumStoreDocument` 持有一个已反序列化的源文档，能按名字查字段，并不携带整个请求类会为该名字选何种展示 transform。把这两类对象分开看，就可以理解为何同一条命中的文档能够应对不同返回类：取自存储的是字段值，如何选择与格式化由本次请求的 writer 与配置图表来控制。字段在摘要存储里被存下但本次结果类没有要它时，也会在返回装配时被跳过；同名而不同的外层摘要定义仍各有自己的候选来源和目标类型。`DocsumStoreFieldValue` 是从文档取到的结果封装，并非要求写端每次都将一个完整的 `SummaryField` 实例上传到索引。**执行写入时的 `SummaryExpression`、取回后的文档视图、最后组装对象的条目，是三层结构，任一层缺项都不宜仅凭另一层名称补齐。**

<figure class="wiki-viz" data-viz="vespa-summary-fields-layout" data-kind="struct-layout" data-title="摘要文档中的字段与返回结果按名选取"></figure>

## 怎么实现的

### 1. 从脚本得到可选内容，再由字段配置接入

`InputExpression` 给当前值，随后 `lowercase` 或 `normalize` 等节点改变它；`SummaryExpression` 继承的唯一写入动作把最终当前值记到自己的字段名。执行这个摘要节点不会读取情态的匹配信息，也没有自动先摘要再按请求裁剪。`SDField.doesSummarying` 遍历索引脚本可见的节点，使派生摘要来源时有依据；`addSummaryFieldSources` 对扁平字段把字段名加入来源。因此「一个名为 `title` 的摘要字段」与「脚本中的一个 `summary title`」到运行时可以由数据流接上，但仍不是同名就一定存在的即插即用约定。分开脚本、schema 派生和值导入这三件事，比只按位置搜索关键字更能解释数据是否真的到了摘要存储。

### 2. 从摘要字段推导与默认映射

在 `VsmSummary` 的路径里，构造过程从 schema 的 `default` 摘要类开始。枚举 `summaryField` 时， `sourceIterator` 转为文档字段名列表；`doMapField` 根据显式来源和结构 / 默认字段判断是否实际放 `summaryMap`。对 `FLATTENJUNIPER` 会保留映射，对没有同名字段或普通单值字段的一些情形也会决定保留或跳过。最终配置把来源字段放进 `document` 的 `field` 列表，同时写摘要名与命令。这能说明名字可以投影到不同源字段，而不是摘要总是倒排字段的反向折叠。

### 3. 把摘要存储单独规划为可取回的文档

在 Proton 的 `SummaryFlushTarget` 构造时，接受到的描述是 `DOCUMENT_STORE`、名为 `summary.flush`；它保存 `IDocumentStore&` 并安排摘要服务的 `Flusher.run` 调用 `_docStore.flush(_currSerial)`。因此源码确实把「摘要文档存储的刷新」列为独立工作目标，进程内赶不上查询时该看的是这里而不是 `SummaryExpression.doExecute`。这也说明摘要数据有自己的维护路径。对象存在内存与持久化的切换会受提交与刷新状态影响，比方说后台 Flush 未完成不能直接推断读不到，重读还有缓存会返回已存在项。

### 4. 读路径先找命中文档 ID 对应的文档

`DocumentStoreAdapter.get_document(docId)` 调用 `_docStore.read(docId, _repo)`。若文档为空，返回空并写调试日志说明未找到此 ID 的 summary 文档；否则用 `DocsumStoreDocument(std::move(document))` 包装。这里 `docId` 是检索返回的局部文档标识形式，可以通过同一次检索对应的存储与缓存观察。文档读取不是重新按用户输入的查询词执行一次匹配。

### 5. 缓存与文档反序列化是读取层自己的过程

`DocumentStore::read(lid, repo, allowCache)` 若允许缓存且缓存有用，先从 `_cache->read(lid)` 读；边框返回空则直接返回空指针。值存在时调用 `decompressed`，成功就用反序列化的 `Document` 构造对象。失败会写摘要缓存损坏告警、取消该 ID 的缓存，再继续读取后备存储。后备层找到数据也需解压并构造文档，最终能为空则返回空指针。因此「从摘要取一个字段」的上游不仅要读字段，通常还经历按 ID 取值和文档序列化解释；不是对每个命名返回字段都访问同一份倒排词典。

### 6. 字段值从文档类型和已经读出的文档取得

`DocsumStoreDocument::get_field_value` 只有在持有 `_document` 时尝试 `_document->getField(field_name)`，然后用 `field.getDataType().createFieldValue()` 获取值对象，`_document->getValue(field, *value)` 成功才返回封装。没有找到字段类型时捕获 `FieldNotFoundException`，按注释返回空值。原文中没有把缺失字段变成异常直接抛向查询响应的动作；空白在这里作为可处理的不足值沿路径返回。

### 7. 普通取值与专用 writer 是两种插入方式

在 `DynamicDocsumWriter.insertDocsum` 的普通文档分支，先 `docinfos.get_document(docid)`；若为空直接返回。随后才按返回类条目建立输出 JSON / Slime 类对象。对每个输出条目要求 `need_field` 为真，才建立相应名称的游标。writer 指针为空时，按上述查询做 `doc->insert_summary_field`；writer 非空且值不是默认值时由该 writer 的 `insert_field` 负责。也就是即使摘要文档里存着这个字段，它也可能没有被选中，或被 writer 换一种方式解读，不能简单说每次返回就是名单直接投影。

### 8. 填充时保留字段选择与响应结构

`insert_summary_field` 得到 `field_value` 后调用 `SlimeFiller::insert_summary_field_with_field_filter`，传入想要的元素选择与可选结构过滤。Juniper 路径调用同名值的 `insert_juniper_field`，并包上 `AnnotationConverter`。`docinfos` 取出来的是一个命中文档视图，具体字段、元素及注释处理由 writer 和配置控制。动态返回结果可出现带命中的源字段与不存在的源字段两种名称形态；不把查询接口中所有候选字段认成已经填进顶层对象的东西。

### 9. 生成字段跳过普通摘要存储

`resolveClassInfo` 除查结果类，还计算 `all_fields_generated`。在 `insertDocsum` 的分支中，为每个需要字段先调用写入者的 `isDefaultValue`，然后 `insert_field` 的文档实参为空指针。这条路径会少走文档存储查询，让一部分如属性、排名表达式所驱动的结果能够直接生成。只要对应 writer 现场计算，就不必给每个响应字段保存一份完整正文。反过来，普通分支中丢了命中的文档便不填摘要；并不是所有返回类都会在缺少文档时掉落。

### 10. 缺值、空响应对象与异常各自处理

普通文档分支中，writer 为空时走 `doc->insert_summary_field`；若 `field_value` 无效，插入调用没有往内容中填值。`IDocsumStoreDocument` 的接口允许一种解释实施某些访问时变换；例如普通存储对象的值查找不进行 NLP 改写，但别的实现可将其字段映射到 VSM 文档。最后写结果时针对一个输出类条目建立一个字段名。`insertDocsum` 对非法返回类在 `resolveClassInfo` 中报告并使用空摘要，对文档为空直接退；这些错误与普通字段缺值是不同层级的流程。

### 11. 后台压缩/刷新与读端各自承担约束

`SummaryFlushTarget.internal_init_flush` 创建 Flusher，`Flusher.run` 记后台 flush 的开始事件，调用 `_docStore.flush(_currSerial)` 并更新统计。行号里，`SummaryFlushTarget` 本身描述同步类型、时间估计和内存估计；任务被派入摘要服务。这个结构说明存在独立的摘要存储维护职责，不意味着每次脚本输出都立即把数据送入 Flush。取回 42 的返回和磁盘何时刷盘是相互关联的运行时事件，但不在同一个 `doExecute` 里顺次执行。

<figure class="wiki-viz" data-viz="vespa-summary-missing-branch" data-kind="flow-chart" data-title="摘要读取缺失值时不从倒排补抄内容"></figure>

## 一次操作里数据怎么变

设想 `title` 在写入前由 `lowercase` 处理为 `running shoes`，并真实执行了 `summary title`，另外 `stock` 保留 `42`。当用户输入词项检索命中这篇局部文档 ID 为 7 的记录，返回类选中 `title` 与 `stock`，没有特殊 writer 接管这两个普通字段。下面的「值」是逻辑字段示意，不是运行日志。路径着重说明何时进入读取，不是把检索匹配和响应返回压进同一个 `doExecute` 调用。

1. **写入阶段**：脚本当前值经过 `lowercase` 后为 `running shoes`。`SummaryExpression.doExecute` 用 `title` 为名字发一次同步写；适配器决定这次操作的输出文档是否保留字段，`currentValue` 本身不因此改变。存储按自身文档角色承接，摘要不等同于倒排词项表，也没有在返回前被 `generate` 默认调用。
2. **命中已有的 ID**：搜索之前已为本类请求准备返回信息。`resolveClassInfo` 拿到类并检查 `all_fields_generated`；对本例走普通文档路径，`get_document(7)` 读取特定命中的摘要视图。如果该视图在缓存可取得便返回对应文档；命中文档并不等于把全部属性和倒排页展成响应。
3. **按名取值**：`DocsumStoreDocument` 处理 `title` 时，先找到字段类型，再创建 `StringFieldValue` 并读 `running shoes`；处理 `stock` 时根据数字字段类型取得 42。这个移动是从存储文档值到 `DocsumStoreFieldValue`，要经过文档视图的存在判断与字段查找，但不会为了判断这些内容是否符合查询而在下游重建匹配。
4. **装配请求字段**：`need_field` 判断为需要的条目被填入；`insert_summary_field` 的 `SlimeFiller` 会按配置对原始字段内容做选取和格式插入，对外条目仍是 `title`、`stock`。没有选中的正文和别的源字段不当然出现在返回对象里；若返回类的某些条目由现场 writer 生成，则其计算数据可以旁开步骤 3。
5. **空字段的观察**：假设某个源根本没有 `title`，普通对象的字段查找如果发现这个名字根本不在文档类型，会吞下 FieldNotFound 并回报空值，填充阶段不再写字段内容。若整个文档视图没取到，writer 不构造这个命中的输出。出示一个空展示值或根本没有字段，需要看具体分支和对应 writer，不能一概归为摘要离线。

也可把页面数据流与风控问题分开：将 `stock` 改成 `43` 不会因为两个字段同在一个摘要文档就自动让 `title` 变化；要更新标题，应是新的值经字段写入、再通过摘要视图读取。脚本的文本处理变更后，已有摘要是否一致又依赖存储文档中的现有值。无状态纯查询读取常可见到目前文档视图的字段，但更新、缓存与 Flush 有各自时序，不能从示意步骤推出任意时刻全局一致。

## 关键取舍

- **匹配数据与展示数据分开取。** 正常职分是处理器确定文档有没有被搜索命中，返回类决定此命中需展示哪些字段并由文档视图取值。这样可以裁剪大部分不用的属性与正文，计算型字段还可能旁路摘要文档；代价是要维护返回类定义与 writer 的映射，不是每个脚本输出都无条件成为显示字段。
- **一次请求按字段取而不是整文档序列化给用户。** 普通摘要路径从同一个文档值中多次选字段并生成响应对象，避免把未请求的属性与内部编码放进返回。代价是仍可能需要访问文档、解压及字段选择，某些字段还有文本处理；「只取摘要」无法与「绝不碰属性列」绝对等价。
- **现场生成能少读，但依赖相应生成路径。** 全生成分支允许 writer 在无普通文档时组装所需字段，普通源不能因为要展示就以为一定要存一份；但只供其他 writer 生成亦不保证能供普通摘要直接读，需看类及配置。
- **分别报告存储维护状态。** 摘要 Flush 有自己的目标与内存统计，文档有 ID 级缓存和后备读取；调优返回统计时需区分文档检索、字段生成、缓存和序列化转码。本页避开猜测固定耗时倍率或未读取代码的暗文数据格式。

## 边界与常见误解

**独立的存储路径不是绝对不读属性列。** 有专门的属性 writer，也可能在摘要文档里读取字段。本页通过两条源码路径证明普通摘要值来自文档视图，而现场生成可走 writer，这两种方式都不需要拿倒排倒推出文本。但「返回耗时突然升高，因此一定查了错误索引」缺乏依据；要区分文档缺失、writer 计算、选取深层匹配元素以及读字段所触发的变换。

**模型中的字段是可独立缺少的，并无一条「整篇摘要一条只能取一个字段」的限制。** 配置里一个摘要类含很多名字，动态 writer 会对每个被需求的字段分支。`doesSummarying` 只查脚本中摘要表达式的存在，加上多条摘要文字输出不等于能靠这个布尔量给字段精确排序或描述变换过程；具体源与变换要从 `SummaryField`、派生映射与 writer 三方看。

**源码里的动态 `lowercase` 不是此脚本将字段自动改动。** 在本页普通读取链路中，`DocsumContext` 另有与动态 teaser 相关的处理，和脚本的 `SummaryExpression` 不是同一时段执行。摘要字段若存放的是处理后的文本，是因为写入时输出的内容是处理后的；取回时应按源中已有值，不能假定返回路径又自动对它做一次语义重排。

**一个返回类或类选择器不会自动变更摘要写入规则。** 请求未要求某字段只是这次响应构造时跳过它；另有类选择字段和格式规则会把字段裁切或换成另一种表示。这不意味着它删掉了存储文档中的值。若要确认哪些输出能带回，要连 schema 的 `summary` 定义、请求类与脚本放置的顺序一并核对，不只看已存的某个字段名字。

## 源码落点

| 层 | 源码入口 | 证明的边界 |
|---|---|---|
| 表达式的写入 | [SummaryExpression](D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/SummaryExpression.java#L7-L16)、[OutputExpression](D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/OutputExpression.java#L46-L49) | 只设置字段输出，不执行存储或响应生成 |
| 脚本与摘要字段定义 | [SDField](D:/opensource-repos/vector/vespa/config-model/src/main/java/com/yahoo/schema/document/SDField.java#L250-L258)、[SummaryField](D:/opensource-repos/vector/vespa/config-model/src/main/java/com/yahoo/vespa/documentmodel/SummaryField.java#L28-L45) | 识别摘要输出、源字段、转换和目的配置 |
| 收到文档再读出字段 | [DocumentStoreAdapter](D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/docsummary/documentstoreadapter.cpp#L20-L34)、[DocumentStore](D:/opensource-repos/vector/vespa/searchlib/src/vespa/searchlib/docstore/documentstore.cpp#L157-L186) | 按 lid 读存储、缓存及解压反序列化 |
| 取值和逐字段组装 | [DocsumStoreDocument](D:/opensource-repos/vector/vespa/searchsummary/src/vespa/searchsummary/docsummary/docsum_store_document.cpp#L23-L58)、[DynamicDocsumWriter](D:/opensource-repos/vector/vespa/searchsummary/src/vespa/searchsummary/docsummary/docsumwriter.cpp#L39-L89) | 字段来源、现场生成、所需字段与缺失处理 |
| 单独维护 | [SummaryFlushTarget](D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/docsummary/summaryflushtarget.cpp#L61-L87) | 摘要存储与后台 Flush 职责 |

## 参考

- [Vespa 官方文档：文档摘要与 summary](https://docs.vespa.ai/en/document-summaries/index.html)：返回摘要类、摘要格式与展示字段的文档语境，本页不把文档描述替代源码的缓存和字段查找路径。
- [Vespa 官方文档：schema 参考](https://docs.vespa.ai/en/reference/schemas/document.html)：字段 declaration 中 `summary` 与 `indexing` 的角色背景，字段具体判定见本页源码。
- [Vespa 官方文档：Java 索引语言](https://docs.vespa.ai/en/reference/advanced-indexing-language.html)：理解 `summary` 表达式可连接管道中的字段值，物理读回仍以本页存储路径为准。

## 与主核 / AI 的关系

面向 AI 的资料平台常要同时服务词项检索、候选精排和生成回答。若所有模型输入都从很大的原文或全属性中抽取，不必让展示字段为所有检索分析完整承担成本；本页可借鉴的是普通摘要存储、返回字段裁剪与现场形成计算值之间的明确分界。对主核或 AI，这类似结果投影与实际来源分离：原来的倒排词和数值列用于定位或排序，用户请求的项目才形成返回集合，计算特征可以由相应生成器提供。这里不能用这个示意图推导每个生成器只读摘要，更不能把摘要文本自动作为模型上下文而不受返回类、位号与字段长度规则约束。若要在工程中验证，最小实验是设置两个有名普通输出和一个明确计算字段，发送只选一部分字段的请求，观察返回对象中实际出现哪些成员，并单独变更一个源字段检查哪项跟着变化。若需定位读取性能，应从 writer 类型、存储缓存、文档字段是否已生成逐步排查，而不是只看响应里文本长短决定是否查对了倒排。
