---
project: elasticsearch
feature: docvalues-columnar
title: DocValues 列式字段：排序与聚合不读倒排
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/store/LuceneFilesExtensions.java
    symbols: [LuceneFilesExtensions, DVD, DVM, DVS, CND, CNM, CNA, CNL, CNN, CNS]
  - path: server/src/main/java/org/elasticsearch/index/codec/PerFieldFormatSupplier.java
    symbols: [PerFieldFormatSupplier, getDocValuesFormatForField, docValuesFormat, columnarDocValuesFormat, idBloomFilterDocValuesFormat, tsdbDocValuesFormat]
  - path: server/src/main/java/org/elasticsearch/index/codec/PerFieldMapperCodec.java
    symbols: [PerFieldMapperCodec, getDocValuesFormatForField, formatSupplier]
  - path: server/src/main/java/org/elasticsearch/index/mapper/NumberFieldMapper.java
    symbols: [NumberFieldMapper, DocValuesDiskFormat, SORTED_NUMERIC, BINARY]
  - path: server/src/main/java/org/elasticsearch/index/mapper/TextFieldMapper.java
    symbols: [TextFieldMapper, SortedSetDocValuesField]
  - path: server/src/main/java/org/elasticsearch/index/fielddata/IndexNumericFieldData.java
    symbols: [IndexNumericFieldData, sortField, buildSortField, canUseOptimizedSort, comparatorSource, NumericType]
  - path: server/src/main/java/org/elasticsearch/search/sort/FieldSortBuilder.java
    symbols: [FieldSortBuilder, build, getForField, sortField]
---

# DocValues 列式字段：排序与聚合不读倒排

## 先讲个场景

你在一个有上亿文档的日志索引上执行 `sort: [{"@timestamp": "desc"}]`，或者跑一个按 `status` 分组的 terms 聚合。查询本身可能只命中几千条文档，但排序要对每条命中读 `@timestamp`，聚合要对每条命中读 `status`。如果这些值只能从倒排表「词项 → 文档号列表」里反查，就得遍历词项、解 postings 块、按文档号拼回每文档的值——成本与词项数、文档数成正比，还会把 `.tim`/`.doc` 这些为倒排查询优化的文件拖进随机读路径。

Elasticsearch 的答案是 DocValues：字段在写入时额外建一份**按文档号排列的列式结构**，排序和聚合直接按 doc id 取值，不再碰倒排表。你在 mapping 里给字段设 `doc_values: true`（数值、日期、关键字默认开启），写入时值就被写进 `.dvd`/`.dvm` 文件；查询时 `FieldSortBuilder.build` 拿到 `IndexFieldData`，由它生成 `SortField`，Lucene 的收集器按 doc id 顺序读列。

但「按 doc id 排的列」只是默认形态。Elasticsearch 在这套基础之上叠了几条专用路径：时序字段可以用 TSDB 的随机访问格式，`_id` 字段可以用 Bloom filter DocValues，列式字段（columnar）可以把多个值塞进一条二进制 payload。`LuceneFilesExtensions` 里甚至为 columnar 单列了 `.cnd`、`.cnm`、`.cna`、`.cnl`、`.cnn`、`.cns` 六个扩展名。这一页就讲清楚：默认列布局长什么样、为什么按 doc id 排、格式是怎么逐字段选的、以及排序查询从字段到列的完整读取路径。

## 一句话职责

DocValues 为可排序、可聚合字段另存一份**文档号到值的列式数组**，与倒排索引并列存在；写入时由字段映射决定值的类型与格式，查询时由 `IndexFieldData` 生成 `SortField`，收集器按 doc id 直接取值。`PerFieldFormatSupplier.getDocValuesFormatForField` 按字段把请求分派给默认 `Lucene90DocValuesFormat`、columnar、TSDB 或 Bloom filter 格式。**它牺牲写入时的额外磁盘与 CPU，换取排序/聚合时的随机读取效率。**

<figure class="wiki-viz" data-viz="elasticsearch-docvalues-struct" data-kind="struct-layout" data-title="DocValues 按文档号排列的列布局与相关文件"></figure>

## 机制是什么

### 用户能用它做什么

对用户来说，DocValues 是透明的：`sort`、`terms` 聚合、`cardinality`、`geo` 聚合、脚本里的 `doc['field'].value` 都靠它。它有一个明确的边界条件——**text 字段默认没有 DocValues**。源码注释写得很直白：`TextFieldMapper.Builder` 不设置 `docValuesType`，因为 text 被分词，若设了就会为每个 token 存 doc values；真正的关键词列由 `parseCreateField()` 手工创建的 `SortedSetDocValuesField` 提供。也就是说，`message: "hello world"` 的 `message` 本身没有列，但 `message.keyword` 有。

### 倒排与列式是两种相反的排列

倒排索引把「词项 → 文档号列表」组织成词项字典加 postings：适合「哪个文档含这个词」。DocValues 把「文档号 → 值」组织成按 doc id 紧密排列的数组：适合「这篇文档在这个字段上是什么值」。前者按词项压缩（d-gap、PFOR 块），后者按文档号顺序压缩。一个查询若既要筛选又要排序，就同时读两种结构：倒排决定命中集合，DocValues 提供排序键。

### `.dvd` 与 `.dvm` 是默认格式的一对文件

`LuceneFilesExtensions.DVD("dvd", "DocValues", false, true)` 的注释写 doc values 性能敏感、是页缓存热点，所以用 mmap；`DVM("dvm", "DocValues Metadata", true, false)` 描述元数据。`DVS("dvs", "DocValues Skip data", true, true)` 是跳过数据。读取时元数据文件告诉读者字段有哪些列、每列的编码与偏移，数据文件按 doc id 顺序存值。

### columnar 是另一种磁盘布局

`NumberFieldMapper.DocValuesDiskFormat` 枚举列出三种形态：`NONE`、`SORTED_NUMERIC`（每个值是一个可排序 long）、`BINARY`（每个文档一条 `ColumnarNumericDocValuesField` payload，按写入顺序保存非空值，null 不保留，所以没有 `.offsets` 伴随文件；目前只有 long 字段这么写，具体 codec 由 `PerFieldFormatSupplier` 决定）。columnar 对应 `LuceneFilesExtensions` 里 `.cnd`、`.cnm`、`.cna`、`.cnl`、`.cnn`、`.cns` 六个扩展名——数据、元数据、寻址、长度、导航、跳过数据各自独立。这是「值按文档号排列」之外的另一种组织：把整条文档的值打包，适合批量读取与导航。

### 格式选择是逐字段的

`PerFieldMapperCodec.getDocValuesFormatForField` 只有一行：`return formatSupplier.getDocValuesFormatForField(field)`。`PerFieldFormatSupplier` 里的选择顺序是：先 `useTSDBSyntheticId(field)` → `idBloomFilterDocValuesFormat`；再 `columnarDocValuesFormat != null && columnarFields.stores(field)` → columnar 格式；再 `useTSDBDocValuesFormat(field)` → `_id` 字段用 `idRandomAccessDocValuesFormat`、其他用 `tsdbDocValuesFormat`；最后兜底 `docValuesFormat`（一个 `new Lucene90DocValuesFormat()`）。注释强调这些实例「built once per supplier and reused across every getDocValuesFormatForField」——格式对象是复用的，不按字段新建。

### 它不解决什么

DocValues 不加速词项查询，那是倒排的事；不决定字段是否索引——`index: false, doc_values: true` 依然可排序；不缓存聚合结果，那是 fielddata cache 与查询缓存的事。它只回答一个问题：给定 doc id 和字段名，怎样用最少跳转把值取出来。

### 上下游与真实调用链

上游有两条：写入侧是字段映射的 `parseCreateField()` 把值交给 codec；查询侧是 `FieldSortBuilder.build` 或聚合的 `ValuesSource`。两条链在段文件处汇合，但彼此不知道对方。中间层是 `PerFieldFormatSupplier`（写入格式选择）与 `IndexFieldData`（查询侧适配）。下游是 Lucene 的 `SortedNumericDocValues` 与 `DocValues` 抽象基类——前者给排序比较器按文档号读 long，后者提供 `advanceExact(docId)` 与取值的通用接口。Elasticsearch 自己不实现这些迭代器，它负责的是「字段 → 格式」与「字段 → 比较器」这两端的选择。

### 为什么 mmap 决策在这里尤其重要

`LuceneFilesExtensions` 对 `.dvd` 的注释不是泛泛而谈：排序与聚合会在大量文档上随机跳读列，正是页缓存最该介入的场景。若用普通文件 I/O，每次 `advanceExact` 都可能陷入系统调用；mmap 后页由操作系统按需换入，热列留在内存里，随机读退化成内存偏移计算。columnar 的 `.cnd`、`.cnn`、`.cns` 同样是 true，说明导航与跳过数据也走 mmap；元数据文件 `.cnm` 是 false，因为只在打开段时读一次。这个逐文件决策在段不可变的前提下才安全——文件写完即冻结，页缓存里的映射永远不用失效。

<figure class="wiki-viz" data-viz="elasticsearch-docvalues-scale" data-kind="space-scale" data-title="倒排索引与 DocValues 在段内文件的空间占比"></figure>

## 数据结构长什么样

### 默认列：doc id 是隐式数组下标

默认 DocValues 不存文档号本身——值按 doc id 从 0 到 `maxDoc-1` 连续排布，第 i 个槽就是文档 i 的值。删除的文档位置仍在，值可能为空；读取器靠 `.liv` 存活位过滤，但列的长度仍覆盖全部文档。这个设计让「按 doc id 随机取值」变成一次偏移计算加一次解压，不需要一个「doc id → 偏移」的查找表。代价是文档稀疏时空间利用率下降——这也是 columnar 格式把 null 省掉的理由。

| 形态 | 值排列 | 伴随文件 | 谁选它 |
|---|---|---|---|
| 默认 `SORTED_NUMERIC` | 按 doc id 连续排列的可排序 long | `.dvd` / `.dvm` / `.dvs` | `PerFieldFormatSupplier` 兜底 |
| columnar `BINARY` | 每文档一条 payload，按写入顺序 | `.cnd` / `.cnm` / `.cna` / `.cnl` / `.cnn` / `.cns` | `columnarFields.stores(field)` |
| TSDB 随机访问 | `_id` 字段专用随机访问列 | TSDB 格式自有文件 | `useTSDBDocValuesFormat(field)` |
| Bloom filter 包装 | `_id` 合成字段的 Bloom 加速 | Bloom 格式自有文件 | `useTSDBSyntheticId(field)` |

### `DocValuesDiskFormat` 描述「怎么落盘」

`NumberFieldMapper` 的注释写这个枚举「describes how a numeric field's doc values are laid out on disk, which the readers of them dispatch on」。三个值分别对应无列、排序 long 列、二进制 payload 列。读者按这个枚举分派读取路径——这意味着「列式」并不只有一种物理形态，但逻辑契约一致：给 doc id 能拿到值。

### 字段映射决定列的类型

`TextFieldMapper` 的注释解释了为什么 text 字段不直接设 `docValuesType`：`FieldType` 上的 docValues 会为每个 token 存一份，浪费且语义错误；改为在 `parseCreateField()` 里手工创建 `SortedSetDocValuesField`。`NumberFieldMapper.INDEX_TERMS_FIELD_TYPE.setDocValuesType(DocValuesType.SORTED_NUMERIC)` 则给索引词项字段声明了明确的列类型。这两处说明列的类型是在 mapping 层确定的，codec 只负责编码。

### 读取侧的类型矩阵

`IndexNumericFieldData.NumericType` 枚举把每种数值类型映射到 `SortField.Type`：BOOLEAN/DATE/DATE_NANOSECONDS/LONG → LONG；BYTE/SHORT/INT → INT；HALF_FLOAT/FLOAT → FLOAT；DOUBLE → DOUBLE。这个映射决定了 `SortedNumericSortField` 用哪种比较器读列。`buildSortField` 在满足条件时生成 `SortedNumericSortField`（直接读列并可选 points 优化），否则生成带 `XFieldComparatorSource` 的通用 `SortField`（自定义比较器）。

每个 `NumericType` 还带一个 `CoreValuesSourceType`：BOOLEAN → BOOLEAN，DATE/DATE_NANOSECONDS → DATE，其余数值 → NUMERIC。聚合侧按这个类型选 `ValuesSource`，所以列式字段在排序与聚合之间共享的不只是文件，还有类型语义。枚举里 `floatingPoint` 标志进一步区分整数与浮点——前者可直接按 long 排，后者要走浮点比较路径。一个字段从 mapping 到列、从列到比较器、再到聚合值来源，类型信息一路传递，没有在中间层重新推断。

### 列的空值与多值

默认 `SORTED_NUMERIC` 列允许一个文档多个值；`SortMode` 的 MIN/MAX 决定取哪个，SUM/AVG/MEDIAN 则需要自定义比较器。`FieldSortBuilder.build` 对后几种模式显式检查字段必须是 `IndexNumericFieldData`，否则抛异常。缺失值由 `missingObject` 表示，`SortedNumericSortField` 把它交给 `DocValueFormat` 处理，日期字段还会按版本决定 `_last` 对应 `Long.MIN_VALUE` 还是 0。这些细节说明：列本身只存原始值，语义（多值怎么挑、缺失怎么排）在读取层决定。

<figure class="wiki-viz" data-viz="elasticsearch-docvalues-flow" data-kind="flow-chart" data-title="排序查询从 FieldSortBuilder 到 DocValues 列的路径"></figure>

## 怎么实现的

### 第一步：mapping 决定要不要列、列是什么类型

字段映射在解析时确定 `docValuesType`：数值/日期/关键字默认有列；text 字段不设 `docValuesType`，由 `parseCreateField()` 手工加 `SortedSetDocValuesField` 提供 keyword 列；`NumberFieldMapper.DocValuesDiskFormat` 进一步决定数值列用 `SORTED_NUMERIC` 还是 columnar `BINARY`。这一步只产生「字段元数据」，还没写任何列数据。

### 第二步：写入时按列格式编码

`PerFieldMapperCodec.getDocValuesFormatForField(field)` 把字段交给 `PerFieldFormatSupplier`。后者按四条短路选格式：TSDB 合成 id → Bloom filter 格式；columnar 字段 → `columnarDocValuesFormat`；TSDB 数值 → `tsdbDocValuesFormat` 或 `_id` 专用随机访问格式；其余 → 默认 `Lucene90DocValuesFormat`。选中的格式把值按 doc id 写进对应文件：默认格式写 `.dvd`/`.dvm`/`.dvs`，columnar 写六个 `.cn*` 文件。这些文件一旦写完就随段不可变。

### 第三步：查询构建阶段解析字段数据

`FieldSortBuilder.build(context)` 先处理 `_doc`、`_shard_doc` 这类特殊字段，再 `context.getFieldType(fieldName)` 拿 `MappedFieldType`，然后 `context.getForField(fieldType, FielddataOperation.SEARCH)` 得到 `IndexFieldData`。`IndexFieldData` 是字段数据与 Lucene 排序之间的桥：它知道该字段用哪种列、如何生成比较器。若 `sortMode` 是 SUM/AVG/MEDIAN 而字段不是数值类型，这里直接抛 `QueryShardException`。

### 第四步：生成 SortField

`IndexNumericFieldData.sortField` 判断是否需要自定义比较器：存在 nested、sortMode 不是 MIN/MAX、或目标类型与字段类型不一致时置 `requiresCustomComparator = true`。随后 `buildSortField` 走两条路：需要自定义比较器时用 `comparatorSource(...)` 构造 `XFieldComparatorSource` 并包进通用 `SortField`；否则生成 `SortedNumericSortField`，按 `sortMode` 选 `SortedNumericSelector.Type.MAX/MIN`，并把 `missingObject` 传进去。`FieldSortBuilder` 还按 `numericType` 做类型转换，并把 `DocValueFormat` 处理成 `enableFormatSortValues` 与 `withNanosecondResolution`。

### 第五步：Lucene 收集器按 doc id 读列

查询执行时，TopFieldCollector 持有上一步生成的 `SortField`。对于 `SortedNumericSortField`，Lucene 直接用 `SortedNumericDocValues` 按 doc id 取值；对于通用 `SortField`，则通过 `XFieldComparatorSource` 拿到比较器，后者最终也落到 DocValues。两种路径都不读倒排表——倒排只在查询阶段决定命中集合。

### 第六步：优化路径用 points 或 skipper 跳过无关文档

`buildSortField` 末尾调 `sortField.setOptimizeSortWithPoints(optimizeSortWithPoints && canUseOptimizedSort())`。`canUseOptimizedSort()` 的实现是 `indexType().hasPoints() || indexType().hasDocValuesSkipper()`：字段如果有 BKD points 或 DocValues skipper，排序时可以跳过不可能进入 Top-k 的文档。`IndexVersions.UPGRADE_TO_LUCENE_10_0_0` 与 `INDEX_INT_SORT_INT_TYPE_8_19` 参与版本判定——旧索引在跨版本时走兼容路径而不是直接换排序类型。

### 第七步：聚合走同一份列

terms、cardinality、数值聚合通过 `ValuesSource` 读字段数据，底层同样是 `IndexFieldData` 提供的 `LeafFieldData`/`LeafNumericFieldData`。`IndexNumericFieldData.NumericType` 里的 `CoreValuesSourceType`（BOOLEAN/NUMERIC/DATE）就是给聚合侧识别值类型用的。所以排序与聚合并不是两套存储，而是同一列式结构的两个消费者。

## 一次操作里数据怎么变

跟着一个 `keyword` 字段 `status` 和一个数值字段 `latency` 看 DocValues 的生命周期。

1. **建 mapping**：`status` 是 keyword，默认有 DocValues，列类型为 `SORTED_SET`；`latency` 是 long，默认 `SORTED_NUMERIC`。字段映射里记下类型，不写列数据。
2. **写三条文档**：`status` 值分别是 `ok`/`error`/`ok`，`latency` 是 12/45/7。写入时这些值同时进 `_source`、倒排表（若 indexed）与 DocValues 列缓冲。
3. **refresh**：段 `_0` 生成。默认格式下 `.dvd` 里 `status` 列按 doc 0/1/2 存 `ok/error/ok` 的序号（词项表在元数据里），`latency` 列按 doc 0/1/2 存 12/45/7。`.dvm` 记字段与编码，`.dvs` 记跳过数据。
4. **排序查询**：`FieldSortBuilder.build` 拿到 `latency` 的 `IndexNumericFieldData`，生成 `SortedNumericSortField(LONG, MIN/MAX)`。Lucene 收集器按 doc id 读 `.dvd`，得到 12/45/7，排成 7/12/45。
5. **聚合查询**：`terms` 聚合对 `status` 读同一份列，按序号计数得到 `ok:2, error:1`。没有重新分词、没有遍历倒排词项。
6. **更新一条**：把 doc 1 的 `latency` 改成 9。新值写进新段 `_1` 的列，旧段 `_0` 的 doc 1 被标记为删除。合并时旧版本被丢弃，新段只保留存活文档的值——列始终随段不可变。

整个过程里，倒排表负责「哪些文档命中」，DocValues 负责「命中文档的排序/聚合键是什么」。两份结构在段里并列存在，谁也不替代谁。

把第 4 步再展开一层：`SortedNumericSortField` 在收集阶段拿到 doc id 后，调用 `advanceExact(doc)` 把列迭代器定位到该文档，再 `longValue()` 取值。因为列按 doc id 连续排列，这次定位通常是顺序推进或一次小跳；若同时开启 `setOptimizeSortWithPoints(true)`，收集器还会先用 points/BKD 判断某文档的值是否可能进 Top-k，不可能就跳过，连列都不读。第 5 步的 `terms` 聚合则用一个 `SortedSetDocValues` 迭代器顺序扫全部存活文档，按序号计数——它是顺序扫描，比排序的随机跳读更接近列的理想访问模式。

更新场景里还有一处值得强调：新段 `_1` 的列只包含新值，旧段 `_0` 的列仍保留旧值。搜索时两份列都存在，但 `.liv` 把 doc 1 标记为删除，聚合与排序都跳过它。合并之后，旧版本才从列中物理消失。因此「同一文档的 DocValues 值是什么」取决于你读的是哪个段、哪份提交点——这正是提交点机制与列式结构协作的地方。

## 关键取舍

**源码事实：** `LuceneFilesExtensions.DVD` 的注释写 doc values「typically performance-sensitive and hot in the page cache, so we use mmap」；`TextFieldMapper.Builder` 的注释写「we don't set docValuesType on the FieldType here. This is because text fields are tokenized, and setting docValuesType would cause Lucene to store doc_values for each token」。 `NumberFieldMapper.DocValuesDiskFormat.BINARY` 的注释写 columnar payload「Nulls aren't kept, so the field has no `.offsets` companion」。`IndexNumericFieldData.canUseOptimizedSort` 的实现是 `indexType().hasPoints() || indexType().hasDocValuesSkipper()`。

**架构推论：** DocValues 是按 doc id 排列的隐式数组，换取 O(1) 偏移取值；它不存 doc id 本身，因此删除文档留下的空洞仍占列空间。columnar 格式用「每文档一条 payload、不存 null」换回空间效率，代价是读取要解 payload 并做导航——`.cna` 寻址与 `.cnn` 导航文件就是为此存在。两种布局服务于不同负载，没有绝对优劣。

**架构推论：** 逐字段格式选择复用了 Lucene 的 NamedSPI 机制，使 ES 能在不改 Lucene 的前提下给 `_id`、TSDB、columnar 特殊待遇。`PerFieldMapperCodec` 一行转发、`PerFieldFormatSupplier` 四条短路，把「特殊字段的特殊格式」收敛到一个方法里——比散落在 mapper 里更容易审计。

**架构推论：** 排序路径在通用 `SortField` 与 `SortedNumericSortField` 之间切换，本质是在「灵活性」与「乱序剪枝能力」之间取舍：自定义比较器支持 nested、多值模式与类型转换，但 Lucene 无法动态剪枝；原生 `SortField` 条件更苛刻，却能用 points/skipper 跳过不可能竞争的文档。版本字段参与判定，说明这条优化路径是随 Lucene 升级逐步放开的。

**对 AI 工程的启示：** 向量检索里的「按向量 id 取嵌入」与 DocValues 的「按 doc id 取值」同构：把随机访问键设计成连续数组下标，可以省掉索引结构；但删除留下的空洞要有回收策略（ES 靠段合并）。给不同字段类型选不同物理格式、同时保持统一读取契约，也是多模态系统值得复制的分层方式。

## 边界与常见误解

- **误解：DocValues 是倒排表的加速缓存。** 不是。它是写入时另建的一份独立列式结构，与倒排表并列存于段中；即使字段 `index: false`，只要 `doc_values: true` 仍可排序与聚合。
- **误解：text 字段也能直接排序。** 默认不行。`TextFieldMapper` 明确不设 `docValuesType`，因为分词后每个 token 存列没有意义；要排序得用 `.keyword` 子字段或显式开 fielddata。
- **误解：DocValues 列里存了文档号。** 默认格式不存。值按 doc id 连续排布，下标就是文档号；删除文档留下空洞，靠 `.liv` 过滤，不靠列里的 doc id 字段。
- **误解：所有数值字段都用 `.dvd`。** 不一定。columnar 字段写六个 `.cn*` 文件，TSDB 与 `_id` 合成字段还能走专用格式；`PerFieldFormatSupplier.getDocValuesFormatForField` 的四条短路决定实际落点。
- **误解：排序一定比倒排查询慢。** 不一定。Lucene 的 `SortedNumericSortField` 配合 points/DocValues skipper 能跳过不可能进 Top-k 的文档，`IndexNumericFieldData.buildSortField` 里的 `setOptimizeSortWithPoints` 就是这条路径的开关。
- **误解：`doc_values: false` 的字段完全不能聚合。** 不绝对。脚本、fielddata 或其他回退路径仍可能提供值，但代价是从 `_source` 或倒排重建，既慢又吃内存——这正好是 DocValues 要避开的路径。
- **误解：一个文档只能有一个 DocValues 值。** 默认 `SORTED_NUMERIC` 列支持多值，`SortMode` 的 MIN/MAX/SUM/AVG/MEDIAN 决定怎么挑；只有部分物理形态（如 columnar BINARY）按写入顺序保存任意数量的值，null 被省略。
- **误解：DocValues 列在段合并时需要重写。** 会重写，但不是「更新」旧段——合并只是把存活文档的值拷进新列，新段写完后旧列随旧段一起被丢弃。这跟倒排表的合并路径一致，都受益于不可变段模型。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/store/LuceneFilesExtensions.java` | `DVD` / `DVM` / `DVS` | 默认 DocValues 的数据、元数据、跳过文件 |
| `server/src/main/java/org/elasticsearch/index/store/LuceneFilesExtensions.java` | `CND` / `CNM` / `CNA` / `CNL` / `CNN` / `CNS` | columnar 格式的六个扩展名 |
| `server/src/main/java/org/elasticsearch/index/codec/PerFieldFormatSupplier.java` | `getDocValuesFormatForField` | 四条短路的逐字段格式选择 |
| `server/src/main/java/org/elasticsearch/index/codec/PerFieldMapperCodec.java` | `getDocValuesFormatForField` | 把格式请求转发给 supplier |
| `server/src/main/java/org/elasticsearch/index/mapper/NumberFieldMapper.java` | `DocValuesDiskFormat` | 数值列的三种磁盘形态 |
| `server/src/main/java/org/elasticsearch/index/mapper/TextFieldMapper.java` | `SortedSetDocValuesField` | text 字段的 keyword 列手工创建 |
| `server/src/main/java/org/elasticsearch/index/fielddata/IndexNumericFieldData.java` | `buildSortField` | 原生/通用 SortField 的分派与优化开关 |
| `server/src/main/java/org/elasticsearch/search/sort/FieldSortBuilder.java` | `build` | 从字段解析到 SortField 的完整构建 |

## 参考

- [Lucene 官方文档：DocValues](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/index/DocValuesType.html)
- [Elasticsearch 官方文档：doc_values](https://www.elastic.co/guide/en/elasticsearch/reference/current/doc-values.html)
- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)
- [Elasticsearch 官方文档：sort](https://www.elastic.co/guide/en/elasticsearch/reference/current/sort-search-results.html)

## 与主核 / AI 的关系

主核的 B+ 树索引把「键 → 行位置」组织成树，取行值要按位置再去堆表；DocValues 把「文档号 → 值」组织成列，按文档号直接取值。两者在「索引结构与值存储分离」上同构，但主核的行是变长的、可原地更新，DocValues 的列随段不可变、靠合并收敛。

对 AI 工程，DocValues 最值得借鉴的是**读写路径的结构分离**：写入侧按字段选格式、按文档号排列；查询侧通过 `IndexFieldData` 这一层把具体列布局适配成统一的 `SortField`/`ValuesSource` 契约。向量库里「标量字段过滤 + 向量排序」的组合同样需要这两种访问模式——倒排/BKD 负责过滤，列式结构负责标量排序。把两种结构放在同一段里、用同一套提交点管理，可以让过滤与排序读到完全一致的版本。

另一条经验是 `canUseOptimizedSort` 的剪枝思路：当底层有 points 或 skipper 时，排序不必读完所有列的候选，可以跳过不可能竞争的值。向量检索里的 HNSW/IVF 剪枝与此异曲同工——**先粗筛再精算**，让昂贵的随机读取只发生在有希望的候选上。
