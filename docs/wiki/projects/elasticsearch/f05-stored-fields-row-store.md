---
project: elasticsearch
feature: stored-fields-row-store
title: Stored Fields 与行存：按文档号取回原文
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/codec/ElasticsearchStoredFieldsFormat.java
    symbols: [ElasticsearchStoredFieldsFormat, MODE_KEY, Mode, fieldsWriter, fieldsReader, modeOf, formatFor, legacyMode]
  - path: server/src/main/java/org/elasticsearch/index/codec/zstd/Zstd814StoredFieldsFormat.java
    symbols: [Zstd814StoredFieldsFormat, Mode, BEST_SPEED_BLOCK_SIZE, BEST_COMPRESSION_BLOCK_SIZE, MODE_KEY, ZstdCompressionMode]
  - path: server/src/main/java/org/elasticsearch/index/codec/storedfields/TSDBStoredFieldsFormat.java
    symbols: [TSDBStoredFieldsFormat, TSDBStoredFieldsReader, fieldsReader, fieldsWriter, delegate, hasSyntheticId, document]
  - path: server/src/main/java/org/elasticsearch/index/store/LuceneFilesExtensions.java
    symbols: [LuceneFilesExtensions, FDT, FDX, FDM, CFE, CFS]
  - path: server/src/main/java/org/elasticsearch/search/fetch/StoredFieldsSpec.java
    symbols: [StoredFieldsSpec, requiresSource, requiredStoredFields, NO_REQUIREMENTS, NEEDS_SOURCE, merge, build]
  - path: server/src/main/java/org/elasticsearch/index/fieldvisitor/StoredFieldLoader.java
    symbols: [StoredFieldLoader, fromSpec, reader, sequentialReader, hasSequentialDocs, fieldsToLoad]
---

# Stored Fields 与行存：按文档号取回原文

## 先讲个场景

你执行一条 `GET my-index/_doc/42`，或者在搜索结果里打开 `_source`，希望拿回当初提交的那份 JSON。倒排索引帮不上忙——它只记录"词项出现在哪些文档"，并不保存原始文本。Lucene 另存一份按文档号排列的行存：写入时把整篇文档需要保留的字段序列化进数据块，取回时给一个 doc id 就定位到块、解压、按字段名取出值。这就是 Stored Fields。它的方向与 DocValues 类似（都是按 doc id 组织），但用途不同：DocValues 是给排序聚合用的列，Stored Fields 是给取回原文用的行。

ES 在 Lucene 的行存之上又加了一层选择：同一个索引可以用 Lucene 默认的压缩行存，也可以用 Zstandard 压缩的行存，时序索引还可能为合成 `_id` 多加一个读取器。`ElasticsearchStoredFieldsFormat` 把选择记进 SegmentInfo 的属性里，读取时从段里反解出当时用的格式——所以同一个索引里不同段可以用不同实现，读侧不必知道写侧的设置。理解"格式按段记录、读写两侧通过属性对接"，是理解这一层的关键。

## 一句话职责

Stored Fields 把文档原文按 doc id 分块压缩存进 `.fdt`，索引用 `.fdx` 定位块；ES 的 `ElasticsearchStoredFieldsFormat` 按段把写入与读取分派给 Lucene 默认格式或 Zstandard 格式，并在时序段上叠加合成 `_id` 的读取。

## 机制是什么

### 行存是"文档号 → 字段值"的另一种排列

倒排表按词项组织，适合回答"哪个文档含这个词"。行存按文档号组织，适合回答"这篇文档的原文是什么"。`LuceneFilesExtensions` 里 `FDT("fdt", "Field Data", false, false)` 是数据文件，`FDX("fdx", "Field Index", false, false)` 是索引文件，`FDM("fdm", "Field Metadata", true, false)` 是元数据。注意 `FDT` 与 `FDX` 的 mmap 标志都是 `false`——与 DocValues 的 `DVD`、norms 的 `NVD` 不同，行存不走内存映射，因为取回通常是随机跳到某个 doc id 读一块，不是热点列的全量扫描。

### 压缩块让随机取回只读一小段

Lucene 的压缩行存把多文档打成一个块，块内记录每篇文档包含哪些字段以及字段值，`.fdx` 给出 doc id 到块位置的索引。ES 的 Zstandard 实现继承了 `Lucene90CompressingStoredFieldsFormat`，`Zstd814StoredFieldsFormat` 的构造器传了 mode 对应的 level、blockSizeInBytes、blockDocCount 与 10（压缩模式之外的参数）。`BEST_COMPRESSION` 的块上限是 `(256 - 16) * 1024` 字节、每块最多 2048 篇文档；`BEST_SPEED` 是 `(16 - 2) * 1024` 字节、每块 128 篇。块越大压缩率越好，但取回时要解压的字节也越多——这就是行存最核心的取舍。

### 格式选择按段写进 SegmentInfo

`ElasticsearchStoredFieldsFormat.fieldsWriter` 先 `si.putAttribute(MODE_KEY, mode.name())`，若该段已经有不同模式的记录就抛 `IllegalStateException`。`fieldsReader` 则调 `formatFor(modeOf(si, legacyMode))`——从段属性里读出模式，再选实现。`modeOf` 遇到没有属性的旧段就退回 `legacyMode`，这是兼容旧 codec 的开关；遇到无法识别的值则抛错。写入模式与读取模式分离，让一个只在写侧持有的设置不必传到读侧。

### Zstandard 不用字典

`Zstd814StoredFieldsFormat` 的类注释说明：虽然 Zstandard 支持字典，这个实现不用字典。理由是 LZ4/DEFLATE 的滑动窗口短（64kB/32kB），要靠字典找重复串；Zstandard 没有这个限制，大压缩缓冲就能吃下重复。`BEST_SPEED` 与 `BEST_COMPRESSION` 两个枚举在构造时各自 new 一个格式实例，通过 `getFormat()` 复用——与 DocValues 那页"格式对象只造一次、逐字段复用"是同一手法。

### 时序段叠加合成 _id 读取器

`TSDBStoredFieldsFormat` 是组合格式：写入直接委派给 delegate；读取时若 `SyntheticIdField.hasSyntheticId(fn)` 为真，就返回一个 `TSDBStoredFieldsReader`，它在 delegate 的普通读取器之外再挂一个 `TSDBSyntheticIdStoredFieldsReader`。`document(docID, visitor)` 先读合成 `_id`，再读普通字段，注释说明有些客户端期望 `_id` 先出现。没有合成 id 的段直接走 delegate，连读取器类型都不变——这一点很关键，因为 Lucene 会靠读取器是否是 `Lucene90CompressingStoredFieldsReader` 来选择行存合并策略。

<figure class="wiki-viz" data-viz="es-stored-fields-blocks" data-kind="array-segments" data-title="行存文件按块压缩的分段与 fdx 偏移索引"></figure>

## 数据结构长什么样

### 三个文件各司其职

| 文件 | 扩展名 | 内容 | mmap |
|---|---|---|---|
| Field Data | `.fdt` | 压缩后的文档字段数据块 | 否 |
| Field Index | `.fdx` | doc id 到数据块位置的索引 | 否 |
| Field Metadata | `.fdm` | 字段与块的元信息 | 是 |

`FDT` 与 `FDX` 的 `mmap=false` 与 `FDM` 的 `mmap=true` 形成对照：元数据小且打开目录时整体读入，所以用 mmap；数据块大且随机访问，走普通文件 IO。段属性 `es.stored_fields.mode` 记在 `.si` 里，`SI("si", "Segment Info", true, false)` 标记为元数据、`mmap=false`。

### Mode 枚举决定压缩实现

`ElasticsearchStoredFieldsFormat.Mode` 有两个值：`LUCENE`（Lucene 默认行存，压缩级别由传入的 `luceneFormat` 携带）与 `ZSTD_BEST_COMPRESSION`（Zstandard 最佳压缩级别）。`formatFor` 的 switch 把 `LUCENE` 映射到传入的 `luceneFormat`，把 `ZSTD_BEST_COMPRESSION` 映射到 `Zstd814StoredFieldsFormat.Mode.BEST_COMPRESSION.getFormat()`。也就是说，模式名只指实现，压缩级别各实现自己记——类注释明确写了这一点。

### Zstandard 的块参数

`Zstd814StoredFieldsFormat.Mode` 是三元组 `(level, blockSizeInBytes, blockDocCount)`。BEST_SPEED 是 `(1, 14336, 128)`，BEST_COMPRESSION 是 `(3, 245760, 2048)`。选择在枚举构造时完成：`this.format = new Zstd814StoredFieldsFormat(this)`。构造器再调 `super("ZstdStoredFields814", new ZstdCompressionMode(mode.level), mode.blockSizeInBytes, mode.blockDocCount, 10)`。压缩段名前缀固定为 `ZstdStoredFields814`。

### 块大小为什么要留余量

两个块大小的常量都刻意从 Zstandard 的优化阈值往下减：`BEST_SPEED_BLOCK_SIZE = (16 - 2) * 1024` 从 16kB 减 2kB，`BEST_COMPRESSION_BLOCK_SIZE = (256 - 16) * 1024` 从 256kB 减 16kB。注释说明 Zstandard 对小于 16kB 和小于 256kB 的输入有专门优化，所以把块上限压在阈值之下，让实际输入"unlikely to grow beyond"这两档。也就是说块大小不是随手取的整负数——它绕着压缩库的快路径设计。

### MODE_KEY 的两层命名

`ElasticsearchStoredFieldsFormat.MODE_KEY` 是字符串 `es.stored_fields.mode`，而 `Zstd814StoredFieldsFormat.MODE_KEY` 用 `Zstd814StoredFieldsFormat.class.getSimpleName() + ".mode"` 拼成 `Zstd814StoredFieldsFormat.mode`。前者是 ES 层的实现选择，后者是 Zstd 实现内部的调试属性——注释明确说 Zstd 的两个模式互相兼容，写属性"only for debug purposes"。两层属性各管各的：外层决定用哪个实现，内层记录实现里用了哪一档。

### 合成 _id 的双读取器布局

`TSDBStoredFieldsReader` 有两个字段：`storedFieldsReader`（普通行存读取器）与 `syntheticIdStoredFieldsReader`（可空）。`document()` 先调后者再调前者；`prefetch()`、`checkIntegrity()`、`close()`、`clone()`、`getMergeInstance()` 都把操作转发给两者。构造函数用 `fn.fieldInfo(IdFieldMapper.NAME)` 查 `_id` 的 FieldInfo，再用 `SyntheticIdField.hasSyntheticIdAttributes(fieldInfo.attributes())` 判断是否需要打开合成读取器。

### 取回需求先被合并成 StoredFieldsSpec

`StoredFieldsSpec` 是 record，五个分量：`requiresSource`、`requiresMetadata`、`requiredStoredFields`、`ignoredSourceFormat`、`sourcePaths`。`NO_REQUIREMENTS` 与 `NEEDS_SOURCE` 是两个常用常量；`build(sources, converter)` 从一组来源逐个 `merge` 出总需求。合并规则里，若对方的 `requiredStoredFields` 为空就不复制集合；`sourcePaths` 的合并则考虑"任一方要全量 source 就把路径集清空"的语义。`noRequirements()` 把五个分量全判空，供下游直接走空加载器。

### 从 spec 到读取器的分派

`StoredFieldLoader.fromSpec(spec)` 先看 `noRequirements()`，为真返回 `empty()`；再看 `IgnoredSourceFieldLoader.supports(spec)`；否则 `create(spec.requiresSource(), spec.requiredStoredFields(), false)`。`fieldsToLoad(loadSource, fields)` 总会加入 `_id` 与 `_routing`，需要 source 时再加 `_source`，最后排序返回。`reader(ctx, docs)` 有个启发式：当 `docs.length > 10` 且 `hasSequentialDocs(docs)`（首尾差等于长度减一）时，改用 `sequentialReader(ctx)`，后者若 reader 是 `SequentialStoredFieldsLeafReader` 就拿它的顺序读取器。

<figure class="wiki-viz" data-viz="es-stored-fields-read-path" data-kind="trace-path" data-title="一次取回从 StoredFieldsSpec 到压缩块的读取轨迹"></figure>

## 怎么实现的

### 第一步：写入端确定模式并打段属性

`ElasticsearchCodec` 构造 `ElasticsearchStoredFieldsFormat` 时传入写模式、旧模式与 Lucene 格式对象。`fieldsWriter(directory, si, context)` 把模式名写进 `SegmentInfo` 的 `es.stored_fields.mode` 属性，若已有不同值则抛 `IllegalStateException`。这一步让段自带"我是怎么写的"标签。

### 第二步：按模式选出实际写入格式

`formatFor(mode)` 的 switch 返回对应实现。LUCENE 模式用构造时传入的 `luceneFormat`（它携带 Lucene 的压缩级别）；ZSTD_BEST_COMPRESSION 模式取 `Zstd814StoredFieldsFormat.Mode.BEST_COMPRESSION.getFormat()`。返回的 `StoredFieldsFormat` 再调 `fieldsWriter` 产出真正的 writer。ES 这一层本身不压缩任何字节，它只做分派。

### 第三步：压缩格式按块组织文档

`Zstd814StoredFieldsFormat` 继承 Lucene 的压缩行存，把文档按 `blockDocCount` 分成块，每块字节数上限由 `blockSizeInBytes` 控制。`BEST_COMPRESSION` 每块最多 2048 篇、约 240KB；`BEST_SPEED` 每块 128 篇、约 14KB。类注释强调不用字典，靠大缓冲找重复。压缩级别 1 与 3 分别对应速度与压缩率两端。

### 第四步：读取端从段属性反解模式

`fieldsReader` 先 `modeOf(si, legacyMode)`：取 `si.getAttribute(MODE_KEY)`，有值就 `Mode.valueOf`，无值退回 `legacyMode`，值不认识抛 `IllegalStateException`。拿到模式后再 `formatFor` 选实现。这样同一索引里不同段即使写模式不同，读侧也不会读错——这是"属性记录在段上"带来的核心好处。

### 第五步：时序段先检查合成 id

`TSDBStoredFieldsFormat.fieldsReader` 先用 `SyntheticIdField.hasSyntheticId(fn)` 判断段里有没有合成 `_id`。有就返回 `TSDBStoredFieldsReader`：它内部打开 delegate 的普通读取器，再查 `_id` 的 FieldInfo 属性决定是否打开 `TSDBSyntheticIdStoredFieldsReader`。没有合成 id 就原样返回 delegate 的读取器，保证 Lucene 的合并策略识别不受影响。

### 第六步：取回时先读合成 id 再读其他字段

`TSDBStoredFieldsReader.document(docID, visitor)` 先调合成读取器的 `document`，再调普通读取器的 `document`。注释解释有些客户端期望 `_id` 在其他字段之前出现，所以顺序不能反。`prefetch(docID)` 也先预制合成部分，再预制普通部分——把两次 IO 尽量并到一起。

### 第七步：搜索侧先汇总需要哪些字段

`FetchPhase` 调 `StoredFieldsSpec.build(processors, FetchSubPhaseProcessor::storedFieldsSpec)` 把各子阶段的需求合并。`merge` 逐项处理：`requiresSource`/`requiresMetadata` 取或，`requiredStoredFields` 在对方为空时复用原集合、否则复制后并集，`ignoredSourceFormat` 有冲突就抛 `IllegalStateException`。`StoredFieldsPhase.getProcessor` 则在 `_fields` 请求里遍历字段名，跳过 `_id` 与 `_source`（它们总会被取回），只把 `ft.isStored()` 为真且不是元数据字段的加入 `fieldsToLoad`。

### 第八步：按 doc id 读块并转成 DocumentField

`StoredFieldLoader.create` 产出 `ReaderStoredFieldLoader`，其 `advanceTo(doc)` 在 doc 变化时先 `visitor.reset()`，再调 `reader.accept(doc, visitor)`。`reader` 要么是 `storedFields::document`，要么是顺序读取器的 `document`。`StoredFieldsPhase.process(HitContext)` 最后遍历 `storedFields` 列表，对每个在 `loadedFields` 里有值的字段调 `ft.valueForDisplay` 转成展示值，写入 `DocumentField`。这一步把 Lucene 的原值转成用户看到的 JSON 字段。

### 第九步：顺序文档用专用读取器

`reader(ctx, docs)` 的启发式是：`docs != null && docs.length > 10 && hasSequentialDocs(docs)` 时用 `sequentialReader(ctx)`。`hasSequentialDocs` 检查 `docs[last] - docs[0] == docs.length - 1`，即文档号连续。`sequentialReader` 若 `ctx.reader()` 是 `SequentialStoredFieldsLeafReader` 就取 `getSequentialStoredFieldsReader()`。抓取一批连续命中的 `_source` 时，顺序读取器避免反复定位块——这是"知道访问模式就走快路"的典型例子。

<figure class="wiki-viz" data-viz="es-stored-fields-compare" data-kind="state-diff" data-title="有无 stored 时取回同一文档的差别"></figure>

## 一次操作里数据怎么变

跟踪一篇文档写入后以三种方式取回，看四个量：写模式、块参数、读取器、取回结果。

| 步 | 场景 | 写模式 | 块大小 | 读取器 | 取回结果 |
|---|---|---|---|---|---|
| 0 | 默认索引，GET 单文档 | LUCENE | Lucene 默认 | Lucene 行存读取器 | 返回 _source 全文 |
| 1 | best_compression 索引 | ZSTD_BEST_COMPRESSION | 240KB / 2048 篇 | Zstd 读取器 | 返回 _source，解压一块 |
| 2 | 时序索引，合成 _id | 委派模式的模式 | 同委派 | TSDBStoredFieldsReader | 先拿到 _id 再拿其他字段 |
| 3 | 字段未 stored | 任意 | 任意 | 空加载器 | 取不到该字段 |

### 第 0 步：默认模式走 Lucene 行存

未配置压缩模式时，写模式是 LUCENE，`formatFor` 返回构造时传入的 `luceneFormat`。段属性写入 `es.stored_fields.mode = LUCENE`。取回时从属性读出同名模式，走同一实现。`_source` 默认 stored，所以 GET 能拿回完整 JSON。

### 第 1 步：换成 Zstandard 最佳压缩

写入模式变为 ZSTD_BEST_COMPRESSION，段属性记录该值，实际写入走 `Zstd814StoredFieldsFormat.Mode.BEST_COMPRESSION` 的格式实例：level 3、块上限 245760 字节、每块 2048 文档。取回一篇文档时要解压它所在的整块，因此单文档延迟可能略高，但索引体积更小。读侧解析段属性后自然走 Zstd 读取器，不需要外部设置。

### 第 2 步：时序段的合成 id

`TSDBStoredFieldsFormat` 的写入仍委派给底层格式，读取时才按 `hasSyntheticId(fn)` 决定是否包一层。`TSDBStoredFieldsReader.document` 先读合成 `_id` 再读普通字段，保证 visitor 看到字段的顺序符合客户端预期。这一步发生在行存读取器内部，FetchPhase 完全感知不到。

### 第 3 步：没有 stored 就没有行存值

若一个字段在 mapping 里没有 `store: true`，它不会进入行存。`StoredFieldsPhase.getProcessor` 也会跳过 `ft.isStored() == false` 的字段。`_source` 仍是整篇原文的副本，所以"字段没 stored"不等于"文档取不回来"——只是这个字段不能直接从行存按字段名取出。要在 `_source` 里过滤路径时，`StoredFieldsSpec.sourcePaths` 提供比全量 `_source` 更省的路径集合。

### 模式名只指实现，级别各自记

回看四步，`Mode` 只有 LUCENE 与 ZSTD_BEST_COMPRESSION 两个值，压缩级别不在模式名里。Lucene 格式的压缩级别由构造时传入的对象持有，Zstd 的级别在它自己的枚举里。这样设计让"实现选择"与"实现参数"解耦——换实现不必改参数命名，改参数也不必动段属性。

## 关键取舍

### 取舍一：行存按文档号 vs. 倒排按词项

行存让取回原文是 O(1) 定位加一次解压，但搜词仍要走倒排。两套结构并存，写入成本翻倍；收益是两类查询各自走最优路径。ES 没有试图用一种结构同时服务两者。

### 取舍二：块大压缩好 vs. 块小随机读快

`BEST_COMPRESSION` 的 240KB/2048 篇块换来更高压缩率，代价是单文档取回要解压更多字节；`BEST_SPEED` 的 14KB/128 篇块反过来。Zstd 不用字典正是对大块策略的配套决定。

### 取舍三：属性记在段上 vs. 读侧查全局设置

段自带模式让不同段可以用不同实现，读侧无需知道写侧设置。代价是每段多一个属性、旧段要留 legacyMode 兜底；收益是滚动升级与配置变更后老段仍可读。

### 取舍四：顺序读取器 vs. 通用随机读取

`hasSequentialDocs` 用 10 篇门槛和连续性检查决定是否切到顺序读取器。门槛避免小批量白白走专用路径，连续性检查避免随机 doc id 走顺序路径反而更慢。启发式不是精确预测，但覆盖了抓取连续命中这种常见形态。

## 边界与常见误解

**误解一：以为倒排表能取回原文。** 它只记词项到文档号，原文在行存里。

**误解二：以为 mmap 一定更快。** `FDT`/`FDX` 的 mmap 标志是 false，行存的随机访问不用内存映射；`FDM`/`SI` 这类元数据才标 mmap 或元数据。

**误解三：以为压缩级别写在段属性里。** `es.stored_fields.mode` 只记实现，级别由各实现自己持有。

**误解四：以为同一索引所有段用同一种行存格式。** 格式按段记录，不同段可以不同；旧段用 legacyMode 兜底。

**误解五：以为 Zstd 实现用了字典。** 类注释明确说不用字典，靠大压缩缓冲。

**误解六：以为合成 _id 读取器会改变 Lucene 的合并策略。** 没合成 id 的段原样返回 delegate 读取器，正是为了不破坏策略识别。

**误解七：以为字段没 stored 就取不回文档。** `_source` 默认 stored，整篇原文仍可取回，只是该字段不能直接按 stored field 取出。

**误解八：以为每次取回都走顺序读取器。** 只有文档数超过 10 且连续时才切；否则用 `storedFields::document`。

**误解九：以为 Zstd 外层模式区分速度档。** `ElasticsearchStoredFieldsFormat.Mode` 只有 LUCENE 与 ZSTD_BEST_COMPRESSION；速度档在 Zstd 实现自己的枚举里。

**误解十：以为合成 _id 读取器会替换普通读取器。** 它是叠加——`document()` 先读 `_id` 再读普通字段，两者都要走。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/codec/ElasticsearchStoredFieldsFormat.java` | `modeOf` | 从段属性反解写模式，旧段走 legacyMode |
| `server/src/main/java/org/elasticsearch/index/codec/zstd/Zstd814StoredFieldsFormat.java` | `Mode` | 块大小与文档数的两档配置 |
| `server/src/main/java/org/elasticsearch/index/codec/storedfields/TSDBStoredFieldsFormat.java` | `TSDBStoredFieldsReader` | 合成 _id 与普通字段的双读取器 |
| `server/src/main/java/org/elasticsearch/index/store/LuceneFilesExtensions.java` | `FDT` / `FDX` | 行存数据与索引文件的 mmap 标记 |
| `server/src/main/java/org/elasticsearch/search/fetch/StoredFieldsSpec.java` | `merge` | 汇总各子阶段的取回需求 |
| `server/src/main/java/org/elasticsearch/index/fieldvisitor/StoredFieldLoader.java` | `reader` | 连续文档走顺序读取器的启发式 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`ElasticsearchStoredFieldsFormat`、`Zstd814StoredFieldsFormat` 等符号的出处。
- [Lucene Stored Fields 文档](https://lucene.apache.org/core/9_12_0/core/org/apache/lucene/codecs/StoredFieldsFormat.html)：行存格式的基础契约。
- [Elasticsearch 字段与 _source 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/mapping-source-field.html)：`_source` 与 stored 字段的关系。

## 与主核 / AI 的关系

主核用一套行格式存整行，ES 把行存格式做成按段可替换的插件点。五条工程启示：

1. **把写入选择记在数据旁边。** 段属性让读侧自描述，免去全局配置同步。
2. **实现与参数解耦。** 模式名只指实现，压缩级别由实现自己持有，扩展新档位不动协议。
3. **访问模式决定读取路径。** 连续 doc id 走顺序读取器，随机走通用读取器——知道访问模式就能省 IO。
4. **组合格式要保住下游的识别信号。** TSDB 读取器只在需要时包一层，避免破坏 Lucene 的合并策略判断。
5. **需求先合并再执行。** 各子阶段先汇总成 `StoredFieldsSpec`，一次扫描就知道要读哪些字段，避免多次取回。
