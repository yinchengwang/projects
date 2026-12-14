---
project: opensearch
feature: docvalues-columnar
title: DocValues 列式字段：排序与聚合为什么不再扫倒排表
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/mapper/NumberFieldMapper.java
    symbols: [NumberFieldMapper, hasDocValues, createFields, SortedNumericDocValuesField, newSlowExactQuery]
  - path: server/src/main/java/org/opensearch/index/mapper/KeywordFieldMapper.java
    symbols: [KeywordFieldMapper, hasDocValues, SortedSetDocValuesField, parseCreateField, IndexOrDocValuesQuery]
  - path: server/src/main/java/org/opensearch/index/fielddata/IndexFieldData.java
    symbols: [IndexFieldData, load, sortField, newBucketedSort, XFieldComparatorSource]
  - path: server/src/main/java/org/opensearch/index/fielddata/LeafFieldData.java
    symbols: [LeafFieldData, getScriptValues, getBytesValues, getLeafValueFetcher]
  - path: server/src/main/java/org/opensearch/index/fielddata/fieldcomparator/DoubleValuesComparatorSource.java
    symbols: [DoubleValuesComparatorSource, getDoubleValues, newComparator, newBucketedSort]
  - path: server/src/main/java/org/opensearch/index/fielddata/fieldcomparator/BytesRefFieldComparatorSource.java
    symbols: [BytesRefFieldComparatorSource, getBytesValues, newComparator, ReplaceMissing]
  - path: server/src/main/java/org/opensearch/search/DocValueFormat.java
    symbols: [DocValueFormat, format, parseLong]
  - path: server/src/main/java/org/opensearch/index/codec/PerFieldMappingPostingFormatCodec.java
    symbols: [PerFieldMappingPostingFormatCodec, getDocValuesFormatForField, Lucene90DocValuesFormat]
  - path: server/src/main/java/org/opensearch/index/IndexSortConfig.java
    symbols: [IndexSortConfig, SortField, buildIndexSort]
  - path: server/src/main/java/org/opensearch/search/MultiValueMode.java
    symbols: [MultiValueMode, MIN, MAX, SUM]
---

# DocValues 列式字段：排序与聚合为什么不再扫倒排表

## 先讲个场景

你给日志索引的 `response_time` 字段建了 `keyword` 或数值映射，写一个按它排序、再按它做 terms 聚合的查询。若这个字段只写进倒排表，引擎要先找出命中文档，再逐文档从倒排结构里把值取出来——同一批文档要按词项反查多次，排序时还得在内存里临时构建「文档→值」的映射。OpenSearch 的默认解法是给字段另存一份列式结构：文档号按顺序排列，每个位置存该文档的值，排序与聚合直接顺序读这一列。这份结构叫 doc values。

这个选择的代价也很直观：同一份字段值存了两遍——倒排表一份、doc values 一份；磁盘空间与写入时间都增加。但在「一次查询要扫几十万文档的某个字段」这类负载下，列式顺序读远比从倒排表逐个反查便宜。于是边界变得清晰：doc values 服务排序、聚合、脚本取值；倒排表服务词项过滤；`_source` 服务原文取回。三者各占一份存储，谁也替代不了谁。

需要划清的另一点是：doc values 的字节级编码（`Lucene90DocValuesFormat` 的块布局）由 Lucene 提供，不在 OpenSearch 仓里；OpenSearch 自己负责的是「字段映射要不要生成 doc values」「排序聚合怎么通过 fielddata 层去读它」「读出来怎样格式化成用户看到的值」。这三件事分别落在 mapper、fielddata 与 `DocValueFormat` 上。

## 一句话职责

DocValues 是给字段另存的一份按文档号排列的列式数据：写入时由字段映射决定生成哪类 Lucene DocValues 字段（数值用 `SortedNumericDocValuesField`、字符串用 `SortedSetDocValuesField`），查询时由 `IndexFieldData.load(LeafReaderContext)` 按段加载，比较器与聚合再从这里取值。它让排序与聚合不必从倒排表逐文档反查，代价是额外的磁盘与写入开销。

<figure class="wiki-viz" data-viz="opensearch-docvalues-column-layout" data-kind="struct-layout" data-title="DocValues 按文档号排列的列布局：与倒排表、_source 三份数据各服务一种访问"></figure>

## 机制是什么

### 字段映射决定是否生成 doc values

每个字段类型在 Builder 里都有 `Parameter<Boolean> hasDocValues`，默认开启。数值字段的 `createFields` 在 `indexed` 之外按 `hasDocValues` 决定加不加 `SortedNumericDocValuesField`；字符串字段的 `parseCreateField` 则在 `fieldType().hasDocValues()` 为真时加 `SortedSetDocValuesField`。所以 doc values 不是查询时临时建的，而是**写入期就按映射写进段文件**——这正是它与 fielddata（内存里动态构建）的根本区别。映射可以把它关掉（`doc_values: false`）来省空间，代价是排序聚合不可用。

### 列式布局的核心：文档号即下标

逻辑上 doc values 是一列值，第 i 个位置对应第 i 个文档号；读取时 `advanceExact(docId)` 就能定位。数值字段存排序编码后的数字（浮点转成可比较的 long/int），字符串字段存 BytesRef 并通过 ord 表做字典序比较。这样的布局让「按字段值排序」变成顺序扫描一列，「按字段值聚合」变成对每文档取一次值再分桶——都不必再碰倒排表。

### 两条读取路径：fielddata 与比较器

`IndexFieldData` 是线程安全的按段加载入口，核心方法是 `load(LeafReaderContext)` 与 `loadDirect`，还有 `sortField(...)` 与 `newBucketedSort(...)` 供排序与聚合使用；`LeafFieldData.getBytesValues()`、`getScriptValues()` 提供按段的值集合。排序路径上，`DoubleValuesComparatorSource.getDoubleValues()` 与 `BytesRefFieldComparatorSource.getBytesValues()` 分别把数值与字符串列转成比较器；两者都继承 `IndexFieldData.XFieldComparatorSource`，提供 `newComparator` 与 `newBucketedSort`。多值字段用 `MultiValueMode`（MIN/MAX/SUM/AVG 等）决定取哪个值参与比较。

### 格式化是最后一公里

`DocValueFormat` 是把内部表示转成用户可见值的接口：`format(long)`、`format(double)`、`format(BytesRef)` 与反向的 `parseLong` 等。terms 与 histogram 聚合用它格式化桶键，日期字段借它把 long 转成时间字符串。它不参与取值，只在结果输出时做一次转换——把「排序用的可比较编码」与「展示给人的值」分开，是这里的关键取舍。

### 上下游与邻居

上游是 mapper 层（`NumberFieldMapper`、`KeywordFieldMapper`）与索引排序配置（`IndexSortConfig`）；下游是 fielddata 加载层与排序/聚合收集器。邻居是 codec 层：`PerFieldMappingPostingFormatCodec.getDocValuesFormatForField` 恒定返回 `Lucene90DocValuesFormat`，不做逐字段分派——这一点与 postings 的逐字段选择形成对照。另一个邻居是 `IndexOrDocValuesQuery`：`KeywordFieldMapper` 在某些 term/terms 查询上同时构造倒排查询与 doc values 查询，由 Lucene 按代价选其一。

### 它不解决什么

doc values 不提供倒排索引的词项定位能力（那是 postings 的事），不提供原文取回（那是 stored fields/`_source` 的事），也不提供跨段稳定的文档号（段内编号，合并会变）。它更不是内存缓存：doc values 在磁盘上预建，读取时由 OS 页缓存与 Lucene 自身缓存加速；fielddata 才是堆内动态构建的那一份。把这三者混为一谈，会把「磁盘够不够」与「堆内存爆没爆」误判成同一个问题。

<figure class="wiki-viz" data-viz="opensearch-docvalues-space-scale" data-kind="space-scale" data-title="倒排索引与 DocValues 的空间占比：同一字段两份额外存储的取舍"></figure>

## 数据结构长什么样

### 数值字段：排序编码 + SortedNumericDocValuesField

`NumberFieldMapper` 的 `createFields` 在每个数值类型里都做同一件事：按 `indexed`、`hasDocValues`、`stored` 决定往文档里加哪些 Field。以 float 为例，`createFields` 里若 `indexed` 加 `FloatPoint`（或 `SortedNumericDocValuesField.indexedField` 的复合形式），若 `hasDocValues` 则加 `new SortedNumericDocValuesField(name, NumericUtils.floatToSortableInt(value))`。注意浮点值先被转成可比较的 int/long——这是为了列式排序时能按数值顺序而非二进制位顺序比较。多个数值（多值字段）会在同一文档号下追加多个值，读取端按 `docValueCount` 展开。

### 字符串字段：BytesRef + ord 表

`KeywordFieldMapper.parseCreateField` 只把原始字符串转一次 `BytesRef`，然后分别喂给倒排字段与 `SortedSetDocValuesField`。字符串列不是每行存完整字符串，而是每行存一个 ord（字典序编号），字典本身单独存一份。`BytesRefFieldComparatorSource` 取到 `SortedBinaryDocValues` 后按 ord 比较，最后用 `lookupOrd` 还原成 BytesRef。字典序因此不需要逐文档比较字节串，只需比较整数 ord。

### `IndexFieldData` 是加载入口，不是数据本身

`IndexFieldData<FD extends LeafFieldData>` 定义 `getFieldName()`、`getValuesSourceType()`、`load(context)`、`loadDirect(context)`、`sortField(...)`、`wideSortField(...)`、`newBucketedSort(...)`。`load` 的注释明确说「possibly cached」——它可能返回缓存结果，`loadDirect` 才绕过缓存。它的泛型参数 `FD` 指向 `LeafFieldData`，后者提供 `getScriptValues()`、`getBytesValues()` 与 `getLeafValueFetcher(format)`。把「按段加载」抽象成接口，是为了让排序、聚合、脚本三条路径共享同一份列式数据。

### 比较器_source 把列转成可比较对象

`DoubleValuesComparatorSource` 继承 `XFieldComparatorSource`，`getDoubleValues(context)` 调 `indexFieldData.load(context).getDoubleValues()`；`newComparator` 返回一个 `FieldComparator`，内部用 `DoubleValues` 逐文档推进；`newBucketedSort` 供聚合分桶排序。`BytesRefFieldComparatorSource` 对应字符串路径，`getBytesValues(context)` 取 `SortedBinaryDocValues`，`ReplaceMissing` 静态类用 `AbstractSortedDocValues` 包装缺失值替换逻辑。这两个类是「列式数据 → 排序原语」的适配器。

### `DocValueFormat` 的内部值映射

`DocValueFormat` 的 `format(long/double/BytesRef)` 默认抛 `UnsupportedOperationException`，具体格式器按需实现。接口里还能看到 `MASK_2_63`、`BIGINTEGER_2_64_MINUS_ONE` 与 `parseUnsignedLong`——说明它同时承担 unsigned long 的符号位转换。日期格式器把 long（毫秒时间戳）转成字符串，IP 格式器把 BytesRef 转成点分地址。把格式放在读取链末端，让比较器只处理可比较编码，不需要关心展示格式。

### codec 层只决定格式，不决定列内容

`PerFieldMappingPostingFormatCodec.getDocValuesFormatForField` 直接返回构造期就 new 好的 `dvFormat = new Lucene90DocValuesFormat()`，不做 fieldType 查询，也不允许通过 mapping API 实时变更。这意味着 doc values 的编码格式对全索引所有字段统一；字段级差异只在「要不要生成」「生成哪种 Lucene DocValues 字段」上。postings 的逐字段分派不适用于这里。

### 三种列类型对应三种访问原语

Lucene 的 DocValues 家族在 fielddata 层露出三种形态：数值列经 `getDoubleValues()` 变成可推进的 `DoubleValues`；字符串列经 `getBytesValues()` 变成 `SortedBinaryDocValues`，靠 ord 做字典序；脚本场景再经 `getScriptValues()` 包成 `ScriptDocValues`。三者共享「文档号即下标、advanceExact 定位、逐文档推进」的同一套节奏，差别只在取出的值类型。`LeafFieldData.getLeafValueFetcher(format)` 则把这套节奏接到取回阶段——它内部先拿 `getBytesValues()`，再按 `DocValueFormat` 把每个文档的值格式化后产出。同一份列既能喂给比较器，也能喂给 fetch，靠的就是这几个窄接口。

### 多值字段的布局：一个文档号多个值

数值字段允许一个文档写多个值，`SortedNumericDocValuesField` 会在同一文档号下追加多个排序编码值；读取端用 `docValueCount()` 知道该文档有多少值，再逐个取。`MultiValueMode` 的 MIN/MAX/SUM/AVG 决定比较与聚合时取哪个——选 MIN/MAX 等价于在列里做一次局部归约，选 SUM/AVG 则要先跨值累加。字符串列同样支持多值，`SortedSetDocValuesField` 让一个文档对应多个 ord。理解「一个文档号可以对应多个列值」，才能解释为什么比较器需要 `MultiValueMode` 这个参数，而不是直接读一个值就完事。

## 怎么实现的

### 第一步：映射解析期确定 hasDocValues

`NumberFieldMapper.Builder` 用 `Parameter.docValuesParam(m -> toType(m).hasDocValues, true)` 声明开关，默认 true；`KeywordFieldMapper.Builder` 同样如此。用户在 mapping 里写 `doc_values: false` 就把它关掉。这个决定在字段类型构造时固定下来，写入期按它决定是否往 Lucene 文档里加 DocValues 字段；后续查询期不再重新决定。

### 第二步：写入期生成列式字段

数值字段 `createFields` 同时可能生成索引字段与 DocValues 字段：以 float 为例，若 `indexed` 加 `FloatPoint` 编码的索引字段，若 `hasDocValues` 则加 `new SortedNumericDocValuesField(name, NumericUtils.floatToSortableInt(value.floatValue()))`——浮点先转成可比较的 int；以 integer 为例则直接用 `value.intValue()`，无需转换。字符串字段 `parseCreateField` 先把值转成 `BytesRef`，若 `indexed` 或 `stored` 加 `KeywordField`，若 `hasDocValues` 再加 `SortedSetDocValuesField`。同一字段的值因此同时进入两套结构——这就是「空间换查询速度」的落点。

### 第三步：codec 把列写进段文件

段构造时 `PerFieldMappingPostingFormatCodec.getDocValuesFormatForField(field)` 恒返回 `Lucene90DocValuesFormat`。Lucene 的 DocValues 消费者按文档号顺序写入数值列或字符串字典+ord 列，写进该段自己的 doc values 文件。OpenSearch 在这层没有逻辑——它不挑格式、不重排数据，只是把决定权交给固定的格式实例。类注释明确：逐字段格式变更只对 postings 开放，doc values 不走这条路。

### 第四步：查询期由 fielddata 按段加载

排序或聚合开始时，比较器 source 调 `indexFieldData.load(LeafReaderContext)`，得到该段的 `LeafFieldData`。`load` 可能返回缓存结果，`loadDirect` 绕过缓存。数值路径取 `getDoubleValues()`（底层是 NumericDocValues/SortedNumericDocValues 的适配），字符串路径取 `getBytesValues()`（底层是 SortedBinaryDocValues）。数据仍是磁盘上的列，加载只是拿到可推进的迭代器，不是把整列读进堆。

### 第五步：比较器逐文档推进

`DoubleValuesComparatorSource.newComparator` 返回的 FieldComparator 在叶比较器里用 `DoubleValues` 的 `advanceExact(doc)` + `doubleValue()` 逐文档取值；`BytesRefFieldComparatorSource` 用 `SortedBinaryDocValues` 的 `advanceExact` + `lookupOrd(ordValue)`。多值字段按 `MultiValueMode` 选值：MIN/MAX 取极值，SUM/AVG 先聚合再比较。`XFieldComparatorSource` 还提供 `newBucketedSort`，让聚合的桶排序复用同一列数据。

### 第六步：索引排序在写入期就用上列

`IndexSortConfig` 根据 mapping 里的 index.sort 配置构造 Lucene `SortField` 列表，写入期 Lucene 按这些字段的顺序整理文档。`SortField` 的数据类型必须能由 doc values 提供——这也是为什么数值/keyword 字段能当索引排序键，而 text 字段不能。索引排序把「排序」提前到写入期做一次，读时按段顺序天然有序，是 doc values 的列式能力在另一处的复用。

### 第七步：脚本与聚合走同一列

`LeafFieldData.getScriptValues()` 把列包装成 `ScriptDocValues`，`getLeafValueFetcher(format)` 把值按 `DocValueFormat` 格式化后交给 fetch 阶段。聚合的 terms/histogram 用 `DocValueFormat.format` 把桶键转成用户看到的形式。排序、聚合、脚本、取回四条路径共享一份列式源，这正是 fielddata 抽象层的价值——避免每种查询各写一份取值逻辑。

### 第八步：索引查询与 doc values 查询的选择

`KeywordFieldMapper` 在 `termQuery`/`termsQuery` 里可能用 `IndexOrDocValuesQuery` 同时持有倒排查询与 doc values 查询：前者适合高选择性（少数文档命中），后者适合低选择性（要扫大量文档）。`context.keywordFieldIndexOrDocValuesEnabled()` 控制是否启用这个组合；关闭时只走倒排。这里的关键认知是：doc values 不只是排序聚合用，它也能兜底某些词项查询——但选择由 Lucene 按形状决定，不是 OpenSearch 在 mapper 里硬编码。

### 第九步：格式化发生在输出边界

`DocValueFormat.format(long)` 用于 long/date 字段的 terms 与 histogram 桶键，`format(BytesRef)` 用于 keyword/ip 字段；反向的 `parseLong`/`parseDouble` 用于 range 聚合把用户输入解析回内部值。数值字段在列里存的是排序编码（如浮点转 sortable int），但用户看到的还是原始浮点——中间转换就发生在这一层。把格式放在边界，保证排序比较永远在可比较编码上做。

### 第十步：与 fielddata/堆内存的分工

doc values 文件在磁盘上预建，读取靠 OS 页缓存；fielddata（text 字段的堆内动态结构）才占 JVM 堆。查不到 doc values 时，某些老版本字段类型会回退到 fielddata，但 OpenSearch 的 `NumberFieldMapper`/`KeywordFieldMapper` 都默认生成 doc values，所以回退不是常态。排障时若看到 fielddata 内存暴涨，先确认字段是否被显式关了 doc values 或用了 text 类型——而不是怀疑 doc values 没生效。

### 第十一步：空间账要算在索引设计阶段

一个同时 `indexed` 与 `hasDocValues` 的字段，值写两份：倒排表（词项字典 + 文档号 + 位置）与列（文档号 + 值/ord）。对高基数字段（如 UUID）这两份都不小。设计映射时若某字段只用于过滤、从不排序聚合，关掉 doc values 能省一份空间；若某字段只用于排序从不过滤，关掉 index 能省倒排。这个取舍必须在建索引时决定，因为 mappings 一旦写入，已存在段的格式不会因设置改变而重写。

### 第十二步：排障时的观察面

`DocValues` 状态通过 segments 与 fielddata 统计暴露：段级信息里能否看到 doc values 文件、fielddata 统计里堆占用多少。`IndexFieldData` 的 `load` 可能缓存，`loadDirect` 绕过缓存——若怀疑缓存陈旧，可用后者验证。`DocValueFormat` 的格式化错误通常表现为桶键显示异常而非查询失败，排障要先区分「取值错了」还是「显示错了」——前者看列数据，后者看格式器。

<figure class="wiki-viz" data-viz="opensearch-docvalues-read-flow" data-kind="flow-chart" data-title="排序查询读取 DocValues 的路径：mapper 生成、codec 落盘、fielddata 加载、比较器取值"></figure>

## 一次操作里数据怎么变

看一次「写入 → refresh → 排序查询 → 聚合」的链路，字段是 `response_time`（integer，默认 doc values 开）。

1. **映射解析**：`NumberFieldMapper.Builder` 把 `hasDocValues=true` 固化进 `NumberFieldType`；`IndexSortConfig` 若配置了这个字段为排序键，会构造对应的 `SortField`。
2. **写入文档**：`createFields` 为值 `120` 生成索引字段（点字段/倒排）与 `SortedNumericDocValuesField("response_time", 120)`。两者都进同一个 Lucene 文档，但落到不同文件集。
3. **refresh**：内存缓冲刷成段 `_0`，倒排文件与 doc values 文件一起落盘。此时字段值有两份：倒排表里按词项组织，doc values 里按文档号组织。
4. **排序查询**：比较器 source 调 `indexFieldData.load(context)` 取 `_0` 的 `LeafFieldData`，再 `getDoubleValues()` 拿到数值列迭代器；`advanceExact(doc)` 逐文档推进，多值字段按 `MultiValueMode` 选值。全程不碰倒排表。
5. **索引排序**：若 `IndexSortConfig` 把自己配成索引排序键，段内文档在写入时已排好序，查询可直接按段顺序归并，省掉一次完整排序。
6. **terms 聚合**：同一列被 `newBucketedSort` 与聚合收集器复用，`DocValueFormat.format(long)` 把桶键 120 转成用户看到的数字或日期字符串。
7. **关掉 doc values 的对照**：若映射里写 `doc_values: false`，第 2 步不生成 `SortedNumericDocValuesField`，第 4 步的排序会失败或回退到 fielddata 路径——查询语义变了，排障要看映射而不是怀疑数据丢了。
8. **多值场景**：若同一文档写了多个 `response_time`，`SortedNumericDocValuesField` 在该文档号下追加多个编码值；比较器用 `docValueCount()` 知道有几个，再按 `MultiValueMode` 取 MIN/MAX/SUM 之一参与排序。倒排表那边同样记多个词项，两份数据各自保留多值语义，但组织方式完全不同。
9. **格式化边界**：聚合桶里的键是内部 long 值 120，`DocValueFormat.format(long)` 把它转成用户看到的形式；若字段是日期类型，同一个 long 会被格式化成时间字符串。取值链和展示链在这里才汇合——桶键显示异常时，先看格式器，不要先怀疑列数据错了。

整条链的关键不是某个类，而是**列式数据在写入期一次性建好，读取期只做顺序推进**。倒排表负责「哪些文档」，doc values 负责「这些文档的值是什么」，`_source` 负责「原文是什么」。三份数据服务三种问题，谁都不越界。

## 关键取舍

**空间换查询速度。** 同一字段值写两份，磁盘与写入成本增加；换来的是排序聚合的顺序读，不必从倒排表反查。对「读多写少、按字段扫大批文档」的分析负载，这笔交易划算。

**编码值给机器，格式化值给人。** 列里存排序编码（浮点转 sortable int、字符串转 ord），比较器只处理可比较编码；`DocValueFormat` 在输出边界做一次转换。这让比较逻辑与展示逻辑互不污染。

**codec 固定，字段只决定生成。** doc values 格式全索引统一为 `Lucene90DocValuesFormat`，字段映射只决定「要不要生成、生成哪类字段」。相比 postings 的逐字段分派，这里牺牲了灵活性，换来了编码的一致性与可预测性。

**fielddata 抽象共享一条读取路径。** 排序、聚合、脚本、fetch 都经 `IndexFieldData`/`LeafFieldData` 取值，避免每种查询各写一份。代价是多层接口（source → fielddata → leaf values → comparator），读代码时要跟着调用链走。

**索引排序把工作提前到写入期。** doc values 让写入期就能按字段值排好段内文档，读时省一次排序；代价是写入变慢、且排序键必须在建索引时确定。

## 边界与常见误解

- **以为 doc values 是内存里临时建的。** 不是。它在写入期落段文件，`IndexFieldData.load` 只是按段拿迭代器，可能命中缓存；堆内动态构建的是 fielddata（text 字段那条路径）。
- **以为关掉 doc values 只省一点空间。** 还会让排序与聚合不可用或回退。`NumberFieldMapper`/`KeywordFieldMapper` 默认开，关之前先确认没有查询依赖它。
- **以为 doc values 编码逐字段可选。** 不是。`getDocValuesFormatForField` 恒返回 `Lucene90DocValuesFormat`，逐字段分派只对 postings 开放。
- **以为字符串列逐文档存完整字符串。** 实际存 ord（字典序编号），字典单独一份；`BytesRefFieldComparatorSource` 按 ord 比较，`lookupOrd` 还原。
- **以为 `IndexOrDocValuesQuery` 意味着 doc values 能替代倒排表。** 不能。它是查询期按形状二选一的优化，倒排表仍是词项定位的主路径。
- **以为 `DocValueFormat` 参与取值。** 不参与。它在输出边界格式化桶键与脚本值；比较器只处理可比较编码。桶键显示异常先查格式器，不要先怀疑列数据。
- **以为 `load` 每次都读磁盘。** 不一定。`IndexFieldData.load` 可能返回缓存，`loadDirect` 才绕过；排障缓存陈旧时用后者对照。
- **以为 text 字段也有 doc values。** OpenSearch 的 text 字段走 fielddata 路径（堆内动态构建），不是这里的列式预建结构；把 text 当 keyword 用会踩堆内存坑。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `index/mapper/NumberFieldMapper.java` | `hasDocValues` / `createFields` | 数值字段按开关生成 `SortedNumericDocValuesField` |
| `index/mapper/KeywordFieldMapper.java` | `parseCreateField` / `SortedSetDocValuesField` | 字符串字段生成列式字段与 `IndexOrDocValuesQuery` |
| `index/codec/PerFieldMappingPostingFormatCodec.java` | `getDocValuesFormatForField` | 编码格式固定为 `Lucene90DocValuesFormat` |
| `index/fielddata/IndexFieldData.java` | `load` / `sortField` / `newBucketedSort` | 按段加载与排序聚合入口 |
| `index/fielddata/LeafFieldData.java` | `getBytesValues` / `getScriptValues` | 段内值集合与脚本入口 |
| `index/fielddata/fieldcomparator/DoubleValuesComparatorSource.java` | `getDoubleValues` / `newComparator` | 数值列到比较器的适配 |
| `index/fielddata/fieldcomparator/BytesRefFieldComparatorSource.java` | `getBytesValues` / `ReplaceMissing` | 字符串列到比较器的适配 |
| `search/DocValueFormat.java` | `format` / `parseLong` | 输出边界的内部值↔展示值转换 |
| `index/IndexSortConfig.java` | `SortField` | 写入期索引排序复列能力 |
| `search/MultiValueMode.java` | `MIN` / `MAX` / `SUM` | 多值字段的取值策略 |

## 参考

- [OpenSearch 官方仓库](https://github.com/opensearch-project/OpenSearch)：`index/mapper`、`index/fielddata`、`search` 子树，本页符号的出处。
- [Lucene 官方文档：DocValues](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/index/DocValues.html)：数值/字符串/ ord 列的底层格式与 `DocValuesIterator` 契约。
- [OpenSearch 官方文档：doc_values 映射参数](https://docs.opensearch.org/latest/mappings/field-type-parameters/doc-values/)：用户视角的开关与代价。

## 与主核 / AI 的关系

**其一，同一份数据按访问模式存多份。** 倒排表答「哪些文档」，doc values 答「这些文档的值」，stored fields 答「原文是什么」。给 agent 设计索引时，先问「这个问题要的是定位、取值还是取原文」，再决定存哪几种结构；强行用一种结构回答所有问题，代价会藏在查询延迟里。

**其二，机器编码与人类展示分层。** 列里存排序编码，`DocValueFormat` 在边界做一次格式化。让内部计算永远在可比较编码上做，把「给人看」的转换收在出口，能避免排序逻辑被展示格式污染——这是很多排序 bug 的根因。

**其三，把重复读取抽象成一层入口。** 排序、聚合、脚本、fetch 都经 `IndexFieldData.load` 取同一列，避免每个调用方各写一份取值代码。对 agent 系统来说，凡是「多个消费者读同一份状态」的场景，都值得先建一层入口，而不是让消费者直接摸底层结构。

**其四，预建 vs 动态要有明确边界。** doc values 在写入期预建、读取期顺序推进；fielddata 在查询期动态建、占堆内存。两种策略各有成本曲线，混用而不区分会让容量规划彻底失准。给 agent 加缓存或预计算时，先写清「什么时候建、谁付成本、失败怎么降级」。

**其五，取舍要写进映射而不是运行时猜。** 要不要 doc values、要不要 index，必须在建索引时决定；运行时再改代价极高。这提示我们：把结构性决策放在系统边界（写入/配置期），比放在每次查询里试探性判断更可靠——前者可预测、可审计，后者会在压力下漂移。
