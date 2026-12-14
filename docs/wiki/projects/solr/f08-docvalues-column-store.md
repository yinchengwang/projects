---
project: solr
feature: docvalues-column-store
title: DocValues 的列式存储
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/schema/SchemaField.java
    symbols: [hasDocValues, useDocValuesAsStored, docValuesType, docValuesSkipIndexType, checkFieldCacheSource, getDocValuesFormat]
  - path: solr/core/src/java/org/apache/solr/schema/FieldType.java
    symbols: [createFields, checkSchemaField, checkSupportsDocValues, enableDocValuesByDefault, setArgs, getDocValuesFormat]
  - path: solr/core/src/java/org/apache/solr/schema/StrField.java
    symbols: [createFields, SortedDocValuesField, SortedSetDocValuesField, getBytesRef]
  - path: solr/core/src/java/org/apache/solr/search/DocValuesIteratorCache.java
    symbols: [DocValuesIteratorCache, FieldDocValuesSupplier, getDocValues, getSupplier, funcMap, minLocalIds, noMatchSince, ceilingIds, perLeaf]
  - path: solr/core/src/java/org/apache/solr/core/SchemaCodecFactory.java
    symbols: [SchemaCodecFactory, getDocValuesFormatForField]
  - path: solr/core/src/java/org/apache/solr/search/facet/FacetFieldProcessorByHashDV.java
    symbols: [FacetFieldProcessorByHashDV, collectDocs, SortedDocValues, advanceExact, collectValFirstPhase]
---

# DocValues 的列式存储

## 先讲个场景

你给一个商品索引加排序和分面：按价格从低到高排列、按品牌统计每个取值下有多少商品。如果 Solr 只有倒排索引，这两件事都得先把命中文档一篇篇取出来、从每篇文档里把价格字段解出来，再在内存里重建一张"文档号到取值"的表。命中一百万篇，就要把一百万篇文档的内容都翻一遍——排序和分面因此成了内存与延迟的重灾区。

DocValues 给出的办法是：在写文档的时候，除了倒排索引，再为每个开启了 docValues 的字段另存一份"按文档号对齐的取值列"。价格字段就是一列价格，品牌字段就是一列品牌，行号就是文档号。排序时顺着这列扫下去，分面时对这列计数，都不必读整篇文档。

真正让人迷惑的是三件事。第一，docValues 不是一个布尔开关那么简单——它在字段类型层有"默认是否开启"的策略，在字段层有 `hasDocValues()` 位标志，在写入层有 `createFields` 的二次校验，任何一层不支持都会在加载或写入时报错。第二，docValues 是"按文档号顺序"优化的，可 `/export`、实时取字段这些场景偏偏要"按任意文档号随机访问"，Solr 专门写了 `DocValuesIteratorCache` 来把随机访问尽量变成顺序推进。第三，docValues 有五种类型，字符串与数值、单值与多值走的路径完全不同。这一页就沿着这三层，把 DocValues 从声明、写入到读取的路径讲透。

<figure class="wiki-viz" data-viz="solr-docvalues-column-layout" data-kind="struct-layout" data-title="DocValues 按文档号排列的列式字段布局"></figure>

## 一句话职责

DocValues 为字段另存一份按文档号对齐的取值列，让排序、分面与脚本能以顺序扫描或受控随机访问的方式读值，而不必把整篇文档取出来；Solr 侧负责声明校验、写入时生成对应的 Lucene DocValues 字段，以及读取时的迭代器复用。

## 机制是什么

### 一个位标志决定是否开启

`SchemaField` 用位掩码保存字段属性，`hasDocValues()` 的实现就是 `(properties & DOC_VALUES) != 0`。同族的方法还有 `useDocValuesAsStored()`，它读的是另一个位 `USE_DOCVALUES_AS_STORED`。所以"字段有没有 docValues"在 Solr 内部不是一张表，而是一个整数里的一个比特——判断极快，但一旦置位，后面整条写入与读取路径都要配合。

### 默认策略绑定在字段类型上

`FieldType.setArgs` 按 schema 版本设置默认位：版本不小于 1.6 时置 `USE_DOCVALUES_AS_STORED`，版本不小于 1.7 且 `enableDocValuesByDefault()` 为真时置 `DOC_VALUES`，版本小于 1.7 时置 `UNINVERTIBLE`。`enableDocValuesByDefault()` 默认返回 false，注释写得很直白：不能给 Solr 9.7 之前不支持 docValues 的字段翻默认值，否则升级后旧索引的兼容性会被破坏。这解释了为什么"升级 schema 版本"这件事需要谨慎——它会改变字段的默认属性集合。

### 字段类型必须真的支持

开启 docValues 不是免费得到的。`FieldType.checkSchemaField` 在字段有 docValues 时调 `checkSupportsDocValues()`，基类实现直接抛 `SERVER_ERROR` 说该类型不支持 doc values；只有覆盖了 `createField` 或 `createFields` 返回带 docValues 字段的类型才算支持。`FieldType.createFields` 还有一道运行时兜底：字段声明了 docValues，但 `createField` 返回的字段 `docValuesType()` 为空，就抛 `UnsupportedOperationException`，消息是 "This field type does not support doc values"。

### 字符串类型怎么造列

`StrField.createFields` 是支持 docValues 的范本：它先造倒排字段 `fval`，若字段有 docValues，再按 `multiValued()` 选 `SortedSetDocValuesField` 或 `SortedDocValuesField`，用 `getBytesRef(value)` 把值转成字节，两个 `IndexableField` 一起返回。也就是说同一个输入值在索引里有两份表示：一份进倒排，一份进 docValues 列。这正是后面空间代价图要表达的事实。

### 五种 DocValues 类型

`DocValuesIteratorCache.funcMap` 是一个 `EnumMap<DocValuesType, IOBiFunction>`，登记了五种类型到 `LeafReader` 取数方法的映射：`NUMERIC`、`BINARY`、`SORTED`、`SORTED_NUMERIC`、`SORTED_SET`。其中 `SORTED` 与 `SORTED_SET` 多一道判断——`dvs == null || dvs.getValueCount() < 1` 时当作没有值返回 null。这个细节说明"字段存在"和"字段有值"是两件事，空值字段会被短路掉。

### 数值类型与字符串类型用不同列

数值字段常用 `NUMERIC` 或 `SORTED_NUMERIC`，字符串字段用 `SORTED` 或 `SORTED_SET`。`IndexSizeEstimator.estimateDocValues` 按类型分别估算：numeric 每个值记 8 字节，sorted numeric 每个文档记 `docValueCount() * 8`，sorted 与 sorted set 走 `termsEnum()` 统计词项。类型不同，列的物理形态和占用都不同，这也是选字段类型时不能只看"能不能查"的原因。

## 数据结构长什么样

### 字段层：属性位与格式名

`SchemaField` 除了位标志，还持有 `docValuesFormat` 字符串。`getDocValuesFormat()` 先取字段自身声明的值，没有就回落到字段类型的 `type.getDocValuesFormat()`。另有 `docValuesSkipIndexType()` 默认返回 `DocValuesSkipIndexType.NONE`，留给支持跳过索引的编码使用。字段层保存的是"意图"：要不要 docValues、用哪种格式、是否把 docValues 当存储值用。

### 类型层：默认值与校验钩子

`FieldType` 侧保存 `docValuesFormat` 字段和 `getDocValuesFormat()`，并暴露 `checkSupportsDocValues()` 与 `enableDocValuesByDefault()` 两个可覆盖的钩子。`setArgs` 把 schema 版本翻译成默认位集合，这一步发生在字段类型初始化时，之后所有引用该类型的字段都继承这套默认值。所以"改字段类型定义影响所有引用字段"这条规则，在 docValues 上同样成立。

### 写入层：一对 IndexableField

`StrField.createFields` 返回的是列表：单值字段返回 `[倒排字段, SortedDocValuesField]`，多值字段把第二个换成 `SortedSetDocValuesField`。列表里的两个字段同名，但一个是倒排表示、一个是列式表示，由 Lucene 在写段时分别落到各自的数据结构。Solr 在这一层只负责"造出正确的字段对象"，具体的列式编码由字段声明的 `DocValuesFormat` 决定——这部分在 Lucene 仓里，不在 Solr 仓内。

### 编码层：SchemaCodecFactory 的按字段分派

`SchemaCodecFactory` 覆盖了 `getDocValuesFormatForField`：对某个字段名先取 `schemaField.getDocValuesFormat()`，非空就用 `DocValuesFormat.forName(name)` 找指定编码，否则回落到 `super.getDocValuesFormatForField(field)`。这让"字段级指定编码格式"成为可能，而无需改全局 codec。注意这里按字段名查 schema，所以字段必须在 schema 中存在，编码分派才能生效。编码格式的解析结果最终交给 Lucene 的 codec，由它决定列在段文件里如何落盘。

### 头部检查：索引文件里是否真的有这一列

`IndexSizeEstimator.estimateDocValues` 在估算 docValues 占用时，对每个字段取不同类型的迭代器（`getBinaryDocValues`、`getNumericDocValues`、`getSortedDocValues`、`getSortedNumericDocValues`、`getSortedSetDocValues`），按类型计量后汇总进 `DOC_VALUES` 统计。这条路径与 `DocValuesIteratorCache.newEntry` 相呼应：后者同时要求 schema 声明与 `FieldInfo` 物理存在，前者则说明物理列在索引文件里是独立的一块。两份表示的空间因此可以在估算里分开呈现——这正是空间对比图所依据的事实，而不是凭空画出的比例。

### 读取层：五张迭代器与四个并行数组

`FieldDocValuesSupplier` 为每个字段、每个 leaf 维护四个数组：`minLocalIds`、`ceilingIds`、`noMatchSince`、`perLeaf`，都按 `leafOrd` 索引。`minLocalIds` 初值 -1 表示未初始化，`ceilingIds` 初值 `DocIdSetIterator.NO_MORE_DOCS`，`perLeaf` 存该 leaf 的迭代器。这四个数组是"随机访问缓存"的核心：它们记录了上次访问留下的知识，让下一次访问能判断该顺序推进、该复用、还是该直接判无匹配。

### 全局缓存：一个哨兵与一次 computeIfAbsent

`DocValuesIteratorCache` 持有一个 `Function<String, FieldDocValuesSupplier> getSupplier`。构造时若 `cache` 为真，用 `HashMap` 加 `computeIfAbsent(f, this::newEntry)` 按字段名缓存；否则直接 `this::newEntry`。静态 `NONE` 是一个特殊哨兵，`getSupplier` 用引用相等（注释特意说明这是有意的 identity check）把哨兵翻译成 null。`newEntry` 里若字段不存在、没有 docValues 或 `FieldInfo` 为空，就返回哨兵——所以"查一个没有 docValues 的字段"不会抛异常，只会拿到 null。

<figure class="wiki-viz" data-viz="solr-docvalues-space-scale" data-kind="space-scale" data-title="同一字段的倒排索引与 DocValues 两份表示占用空间对比"></figure>

## 怎么实现的

### 第一步：schema 加载期决定默认属性

`FieldType.setArgs` 在字段类型初始化时按 schema 版本设置默认位。版本不小于 1.7 且 `enableDocValuesByDefault()` 为真时置 `DOC_VALUES`；基类的 `enableDocValuesByDefault()` 返回 false，所以只有显式覆盖该方法并声明支持的字段类型才会默认开启。这一步的意义在于：docValues 的默认值不是全局常量，而是字段类型与 schema 版本共同决定的结果，升级 schema 版本会改变它，因此基类刻意保守。

### 第二步：字段构造期校验支持性

`SchemaField` 构造时调用字段类型的 `checkSchemaField(field)`。该方法看到 `field.hasDocValues()` 为真就调 `checkSupportsDocValues()`，基类实现抛 `SERVER_ERROR`。这一步把"字段声明了 docValues 但类型实现不了"的错误提前到 schema 加载阶段，而不是留到写入时才发现。字段类型若支持 docValues，必须覆盖这个钩子，同时覆盖 `createField` 或 `createFields` 来真正返回结果。

### 第三步：排序与 FieldCache 的前置检查

`SchemaField` 在排序场景会检查 docValues：`checkFieldCacheSource` 附近的逻辑指出，字段没有 docValues 时，只有同时满足 `indexed()`、`isUninvertible()` 且类型提供 `getUninversionType` 才能继续，否则抛 `BAD_REQUEST`，消息是 "can not use FieldCache on a field w/o docValues..."。排序路径也有几乎相同的判断："can not sort on a field w/o docValues unless it is indexed=true uninvertible=true..."。这就是"没有 docValues 也能排序"的真相——它靠的是从倒排索引反推（uninvert），而不是免费的。

### 第四步：写入时生成两份字段

`DocumentBuilder` 对字段调 `field.getType().createFields(field, value)`。`StrField.createFields` 先造倒排字段，再按字段属性造 docValues 字段，两个一起返回。基类 `FieldType.createFields` 的默认实现只造一个字段，并在字段声明了 docValues 而结果的 `docValuesType()` 为空时抛 `UnsupportedOperationException`。这个兜底很关键：它让"忘记覆盖创建方法"的字段类型无法悄悄产出没有列的文档。

### 第五步：多值字段的列形态

`StrField.createFields` 用 `field.multiValued()` 分叉：单值用 `SortedDocValuesField`，多值用 `SortedSetDocValuesField`。`FieldType` 还提供 `shouldCreateFieldsFromAllValues()` 与 `createFieldsFromAllValues()`，让需要一次拿到全部值才能编码的类型（注释举例：把多个区间打进一个 `BinaryDocValues` blob）能按字段累积所有值，而不是逐值调用。多值列的读取侧因此是"先定位文档，再消费该文档的多个 ordinal 或多个数值"。

### 第六步：编码格式按字段解析

`SchemaCodecFactory.getDocValuesFormatForField` 按字段名查 `SchemaField`，取到非空 `docValuesFormat` 就用 `DocValuesFormat.forName` 解析，否则走父类默认。字段侧的 `getDocValuesFormat()` 又先看自身声明、再回落类型声明。这条链让编码格式可逐级覆盖：字段类型给全局默认，个别字段可以指定自己的格式。Solr 侧不实现编码本身，只负责把正确的格式名交给 Lucene 的 codec。

### 第七步：构造随机访问缓存

`/export` 和 `useDocValuesAsStored` 这类场景要按任意文档号取字段值，与 docValues 天生的"按文档号顺序"相冲突。`DocValuesIteratorCache` 为此而建：构造时算出 `nLeaves = searcher.getTopReaderContext().leaves().size()`，按字段名缓存 `FieldDocValuesSupplier`。每个 supplier 预分配四个长度为 `nLeaves` 的数组，让 leaf 编号直接当作数组下标，省去查表。

### 第八步：newEntry 决定字段有没有列

`getSupplier(fieldName)` 内部走 `getSupplier.apply`，命中 `NONE` 哨兵则返回 null。`newEntry` 先 `searcher.getSchema().getFieldOrNull(fieldName)` 和 `searcher.getFieldInfos().fieldInfo(fieldName)`，若 schemaField 为空、`hasDocValues()` 为假或 FieldInfo 为空就返回 `NONE`。通过后取 `fi.getDocValuesType()`，按五种类型 switch，命中就 new 一个 `FieldDocValuesSupplier`，其他类型返回哨兵。注意它同时要求 schema 声明和 FieldInfo 实际存在——只有声明没有物理列，同样被当作无值。

### 第九步：按类型选迭代器函数

`funcMap` 把五种 `DocValuesType` 映射到 `LeafReader` 的取数方法。`getNumericDocValues`、`getBinaryDocValues`、`getSortedDocValues` 调 `getDocValues` 时传 `singleValued = true`；`getSortedNumericDocValues`、`getSortedSetDocValues` 传 `false`。这个布尔量决定了迭代器在当前位置能否直接返回——单值迭代器的当前值一定属于当前文档，多值迭代器则可能已被消费过，需要额外判断。

### 第十步：首次访问初始化下界

`getDocValues` 若 `minLocalIds[leafOrd] == -1`，说明该字段在该 leaf 还没初始化。它调 `dvFunction.apply(leafReader, name)` 取迭代器；取不到就把 `minLocalIds` 设为 `NO_MORE_DOCS` 缓存"这个 leaf 根本没有这个字段"，返回 null。取到则 `min = dv.nextDoc()`，把最小文档号记进 `minLocalIds`，迭代器存进 `perLeaf`。若请求的 `localId` 小于 min，说明这个文档没有值，设 `noMatchSince = 0` 后返回 null；若恰好等于 min，设 `noMatchSince = NO_MORE_DOCS` 并直接返回已定位的迭代器。

### 第十一步：用上界与下界快速判无匹配

后续访问先检查 `localId < minLocalIds[leafOrd]` 或 `localId >= ceilingIds[leafOrd]`，任一成立直接返回 null。前者表示请求的文档早于该字段在这个 leaf 里的最小文档，后者表示已经越过已知的最大边界。`ceilingIds` 在 `advance` 返回 `NO_MORE_DOCS` 时被压到当前 `localId`，从此比它还大的文档号都不用再试。这两个边界把"每次都重新 advance 一遍"的开销省掉了。

### 第十二步：命中与复用判定

迭代器取到后，`currentDoc = dv.docID()`。若 `localId == currentDoc` 且 `singleValued`，直接返回；若多值且 `noMatchSince[leafOrd] != NO_MORE_DOCS`，说明该迭代器在当前位置还没被返回过、值没被消费，重置 `noMatchSince` 后返回。若 `localId <= currentDoc` 且 `localId >= noMatchSince`，说明上次已经确认这一段没有匹配，直接返回 null；否则重新取一个迭代器。这里的 `noMatchSince` 一物两用：既记录"从哪之后确定不匹配"，又当"多值迭代器是否已被消费"的信号。

### 第十三步：advance 而非 advanceExact

真正定位时调用 `dv.advance(localId)` 而不是 `advanceExact`。注释解释得很清楚：advance 对复用没有额外代价，因为 miss 的信息已经由 `noMatchSince` 跟踪。`found == localId` 时设 `noMatchSince = NO_MORE_DOCS` 并返回迭代器；`found == NO_MORE_DOCS` 时收紧 `ceilingIds`、把 `noMatchSince` 设为当前 id 并返回 null。这一整套逻辑的目的，是把乱序的随机请求尽量折叠成少量有序的 advance。

### 第十五步：checkFieldCacheSource 的完整判断

`FieldType` 的注释专门说明了"没有 docValues 但字段 indexed 时，仍可以从索引构造 docvalues"的路径。`SchemaField.checkFieldCacheSource` 把这条规则落成两个条件：字段有 docValues，或者同时满足 `indexed()`、`isUninvertible()` 且类型返回非空的 `getUninversionType`。任一条件不成立就抛 `BAD_REQUEST`。这条判断把 `SchemaField` 的排序检查与函数查询检查统一到一个入口——排序与 `FunctionValues` 都要求"值能被按文档号高效取到"，docValues 是直接来源，uninvert 是间接来源。理解这一点才能解释为什么属性位 `UNINVERTIBLE` 与 `DOC_VALUES` 在 `setArgs` 里按 schema 版本此消彼长：1.7 以前靠反推，1.7 以后靠列。

### 第十六步：把列当存储值用

`useDocValuesAsStored()` 读的是与 `DOC_VALUES` 并列的另一个属性位。字段开了这个开关，查询返回的 stored 字段就从 docValues 列里取，而不必再存一份原文。`DocValuesIteratorCache` 的类注释明确把 `useDocValuesAsStored` 与 `/export` 并列为它服务的两个场景——它们共同的特点是"按任意文档号取字段值"，恰好是列式结构不擅长的访问模式。因此这个类不是给顺序扫描用的，而是给这两条随机访问路径兜底：没有它，每次取字段都要重新定位迭代器。

### 第十七步：启动期校验编码格式

`SolrCore` 在核心初始化时检查字段类型的 docValues 格式：若 `ft.getDocValuesFormat()` 非空，就确认当前 codec 支持该格式，否则报错说字段"configured with a docValues format, but the codec does not support it"。这一步与 `SchemaCodecFactory.getDocValuesFormatForField` 首尾呼应——后者把字段名解析成格式名，前者确保这个格式名在运行期真的可用。格式校验发生在建索引之前，因此"配了一个不存在的编码格式"会在核心加载阶段暴露，而不是等到第一次写入才失败。

### 第十八步：原子更新与版本字段的依赖

`AtomicUpdateDocumentMerger` 在合并增量时检查 `schemaField.hasDocValues()`——原子更新要取旧值再合并，列是能按文档号取旧值的来源之一。`VersionInfo` 的要求更严格：版本字段必须在 schema 中存在、可搜索（indexed 或 docValues）、可检索（stored 或 docValues）且不能多值，代码里分别有 `if (!sf.indexed() && !sf.hasDocValues())` 与 `if (!sf.stored() && !sf.hasDocValues())` 两道检查。这两处说明 docValues 不只是排序分面的加速器，它还是更新链路里"取回单字段值"的正式通道——关掉它，某些依赖旧值的功能会直接不可用。

### 第十九步：分片分裂时的兜底

`SolrIndexSplitter` 在分裂分片时通常按某字段的 term 索引切分；若字段只有 docValues 没有倒排，就走 `splitUsingDocValues`，用列里的值派生路由键。它同样先检查 `field.hasDocValues()`，否则抛错说字段"has no term index to split by and lacks docValues; unable to split shard"。这条兜底把 docValues 的能力边界又往外推了一层：当倒排不存在时，列是唯一还能按值分组的表示。但代价是必须遍历列而不是跳 term 字典——所以它是兜底，不是首选。

<figure class="wiki-viz" data-viz="solr-docvalues-access-flow" data-kind="flow-chart" data-title="随机访问 DocValues 时迭代器的初始化、剪枝与复用分支"></figure>

## 一次操作里数据怎么变

跟踪字符串字段 `brand`（单值，开启 docValues）从声明到被分面统计的全过程，看六个量：声明、默认位、写入产物、物理列、读取入口、最终计数。

| 步 | 阶段 | 关键对象 | 发生的事 | 结果 |
|---|---|---|---|---|
| 0 | 类型初始化 | `FieldType.setArgs` | 按 schema 版本设置默认属性位 | 决定是否默认带 DOC_VALUES |
| 1 | 字段构造 | `SchemaField` | `hasDocValues()` 读位；类型校验支持性 | 不支持则加载期报错 |
| 2 | 写入 | `StrField.createFields` | 造倒排字段 + `SortedDocValuesField` | 一篇文档两份表示 |
| 3 | 读取入口 | `DocValuesIteratorCache.newEntry` | 查 schema 与 FieldInfo，取 DocValuesType | 得到 supplier 或 null |
| 4 | 定位 | `FieldDocValuesSupplier.getDocValues` | advance 到文档号，维护 min/ceiling/noMatchSince | 返回已定位的迭代器 |
| 5 | 分面 | `collectDocs` | `advanceExact` + `ordValue` + 全局映射 | 槽位计数加一 |

### 第 0 步：默认值来自类型与版本

`StrField` 的类型在 `setArgs` 里按 schema 版本设置属性位。若版本不小于 1.7 且该类型覆盖 `enableDocValuesByDefault()` 返回真，`DOC_VALUES` 位被置上；否则字段必须在 schema 里显式写 `docValues="true"`。这一步只决定默认，不决定结果——显式声明永远能覆盖默认。

### 第 1 步：字段构造时校验

`SchemaField` 构造完毕后调类型的 `checkSchemaField`。因为 `hasDocValues()` 为真，`StrField` 必须能通过 `checkSupportsDocValues()`——它覆盖了创建方法返回 `SortedDocValuesField`，所以通过。若换成一个没实现 docValues 的类型，这里立刻抛 `SERVER_ERROR`，不会走到写入。

### 第 2 步：一次写入两份字段

文档入库时 `createFields` 返回两个同名 `IndexableField`：一个文本字段进倒排，一个 `SortedDocValuesField` 进列。两者都携带同一个品牌值，但用途不同——倒排回答"哪些文档含这个词"，列回答"这个文档的这个词是什么"。 Lucene 在写段时把它们分别落到各自的表示里。

### 第 3 步：读取前先确认列存在

分面或导出开始时创建 `DocValuesIteratorCache`，按字段名 `brand` 调 `getSupplier`。`newEntry` 同时查 `SchemaField` 与 `FieldInfo`：前者确认声明了 docValues，后者确认物理索引里真有这一列。任何一个不满足就返回 `NONE` 哨兵，对外表现为 null——调用方据此改用 stored 字段或跳过。

### 第 4 步：把乱序请求折叠成有序推进

`FieldDocValuesSupplier.getDocValues` 收到 leaf 内文档号 `localId`。首次访问记下该 leaf 的最小文档号；之后用 `ceilingIds` 排除已越界的请求，用 `noMatchSince` 排除已知无匹配的区间。定位用 `advance` 而非 `advanceExact`，命中就把迭代器返回给调用方且已经停在目标文档上。

### 第 5 步：分面对 ord 计数

`FacetFieldProcessorByHashDV.collectDocs` 在遍历命中集合时对每个文档 `advanceExact`，取 `ordValue()` 得到该文档品牌在词项表里的序号，经 `toGlobal` 映射到全局槽位，再 `collectValFirstPhase` 给槽位计数。一轮下来得到"每个品牌多少文档"，全程没有读取文档正文。

## 关键取舍

### 取舍一：另存一份列 vs. 从倒排反推

docValues 用空间换时间：写入时多存一列，排序分面时顺序扫描。`uninvertible` 路径不占这份空间，但要从倒排重建"文档到值"的映射，代价高且只支持部分类型。`SchemaField` 的报错信息把这条分叉写得很清楚——没有 docValues 时只有满足反推条件才能排序。

### 取舍二：字段类型默认保守 vs. 默认开启

`enableDocValuesByDefault()` 默认返回 false，注释给出的理由是旧索引兼容性。代价是用户常常要显式开 docValues；收益是升级 schema 版本不会悄悄改变已有字段的物理布局。这是"兼容性优先于便利"的典型选择。

### 取舍三：随机访问缓存 vs. 每次重新定位

`DocValuesIteratorCache` 用四个数组按 leaf 维护边界和迭代器，把乱序访问折叠成少量有序推进；代价是缓存结构与状态机相当复杂，`noMatchSince` 一个变量要同时承担"无匹配区间"与"是否已消费"两种含义。换来的是 `/export` 这类场景不必退化成逐文档全扫。

### 取舍四：五种类型分开处理 vs. 统一抽象

`funcMap` 为五种 DocValuesType 各配一个取数函数，单值与多值还走不同 `singleValued` 分支。好处是每种形态都能用最合适的迭代方式；代价是调用方必须知道自己面对的是哪种类型，`FacetFieldProcessorByHashDV` 才会在构造期就拒绝不支持的类型。

### 取舍五：编码交给 Lucene vs. Solr 自己实现

`SchemaCodecFactory` 只把格式名解析成 `DocValuesFormat` 交给 codec，不实现列式编码。好处是 Solr 随 Lucene 升级自动获得编码改进；代价是"列到底怎么按文档号压缩存储"这件事在 Solr 仓里查不到，要读 Lucene 源码才能解释物理布局。

## 边界与常见误解

**误解一：以为 docValues 是免费的。** 每个开启的字段多存一份列，`IndexSizeEstimator` 把 docValues 与 term/postings 分开统计，空间代价是真实存在的。

**误解二：以为字段声明了 docValues 就一定有列。** `DocValuesIteratorCache.newEntry` 同时要求 schema 有声明且 FieldInfo 有物理列，任一不满足都当 null 处理。

**误解三：以为没有 docValues 就不能排序。** 还可以走 uninvertible 路径从倒排反推，但必须 `indexed()` 为真且类型支持 `getUninversionType`，否则 `SchemaField` 抛 `BAD_REQUEST`。

**误解四：以为所有字段类型都支持 docValues。** `FieldType.checkSupportsDocValues` 基类直接抛 `SERVER_ERROR`，只有覆盖了创建方法的类型才支持。

**误解五：以为单值和多值用同一种列。** `StrField.createFields` 按 `multiValued()` 分派 `SortedDocValuesField` 与 `SortedSetDocValuesField`，读取侧 `singleValued` 参数也随之不同。

**误解六：以为空值字段也有可用迭代器。** `funcMap` 对 SORTED 与 SORTED_SET 判断 `getValueCount() < 1`，空值字段当 null 返回。

**误解七：以为随机访问每次都重新 advance。** `FieldDocValuesSupplier` 用 `minLocalIds`、`ceilingIds`、`noMatchSince` 记住边界，已知无匹配的区间直接返回 null。

**误解八：以为定位用 advanceExact。** 源码注释特意说明用 `advance()`，因为 miss 信息由 `noMatchSince` 跟踪，advanceExact 反而丢掉了复用线索。

**误解九：以为编码格式是全局固定的。** `SchemaCodecFactory.getDocValuesFormatForField` 允许字段级指定格式，`SchemaField.getDocValuesFormat()` 先看字段再看类型。

**误解十：以为 `docValuesFormat` 在 Solr 仓里就能找到列式编码实现。** Solr 只把格式名解析为 `DocValuesFormat` 交给 codec；真正的列式压缩与存储逻辑在 Lucene 仓，Solr 侧的 `IndexSizeEstimator` 只是按五种迭代器估算占用。

**误解十一：以为 docValues 只服务排序与分面。** 它同样支撑 `/export` 导出与 `useDocValuesAsStored` 把列当存储值用，这两条路径正是 `DocValuesIteratorCache` 存在的原因。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/schema/SchemaField.java` | `hasDocValues` / `useDocValuesAsStored` | 属性位判定与存储值开关 |
| `solr/core/src/java/org/apache/solr/schema/FieldType.java` | `setArgs` / `checkSupportsDocValues` | 默认策略与类型支持性校验 |
| `solr/core/src/java/org/apache/solr/schema/StrField.java` | `createFields` | 倒排字段与 DocValues 字段成对生成 |
| `solr/core/src/java/org/apache/solr/search/DocValuesIteratorCache.java` | `FieldDocValuesSupplier.getDocValues` | 随机访问的迭代器复用与剪枝 |
| `solr/core/src/java/org/apache/solr/core/SchemaCodecFactory.java` | `getDocValuesFormatForField` | 按字段解析 DocValues 编码格式 |
| `solr/core/src/java/org/apache/solr/search/facet/FacetFieldProcessorByHashDV.java` | `collectDocs` | 分面按列计数 |

## 参考

- [Apache Solr 官方仓库](https://github.com/apache/solr)：`SchemaField`、`FieldType`、`DocValuesIteratorCache` 的源码出处。
- [Solr DocValues 文档](https://solr.apache.org/guide/solr/latest/indexing-guide/docvalues.html)：字段声明、类型支持与使用场景的官方说明。
- [Lucene DocValues 文档](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/index/LeafReader.html)：五种 DocValues 类型与 `advance` 语义的定义。

## 与主核 / AI 的关系

主核用行存加索引表达字段，Solr 为排序分面额外维护一列式表示。五条工程启示：

1. **同一份数据可以有多种表示。** 倒排回答"哪些文档命中"，列回答"这篇文档的值是什么"；按访问模式选表示，比强行用一种结构覆盖所有查询更实际。
2. **默认值要考虑存量兼容。** `enableDocValuesByDefault()` 默认 false 的理由是旧索引不能因为升级就变换物理布局——默认值的改动等价于数据格式的改动。
3. **声明与实现必须双校验。** schema 层的 `checkSupportsDocValues` 与写入层的 `createFields` 兜底，分别在加载期和运行时拦住"声明了但实现不了"的情况。
4. **随机访问要显式优化。** `DocValuesIteratorCache` 用边界数组把乱序请求折叠成有序推进——任何"列式存储 + 随机取字段"的系统都要面对这道题。
5. **把 miss 当成可复用的状态。** `noMatchSince` 既记无匹配区间又记是否消费，说明优化的关键往往不是更快的算法，而是把上次的结果记住。
