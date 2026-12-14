---
project: weaviate
feature: inverted-analyzer
title: 倒排分析器：从文本属性到按词反查的帖子列表
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/inverted/analyzer.go
    symbols: [Analyzer, Countable, Property, NestedProperty, DedupItems, PropertyOverlay, NewAnalyzer, NewAnalyzerWithRawValues, WithSchemaOverlay, preparedFor]
  - path: adapters/repos/db/inverted/objects.go
    symbols: [analyzeProps, analyzeValue, HasAnyInvertedIndex, HasSearchableIndex, HasFilterableIndex, HasRangeableIndex]
  - path: entities/tokenizer/analyze.go
    symbols: [Analyze, AnalyzeResult, PreparedAnalyzer, AnalyzeAndCountDuplicates]
  - path: adapters/repos/db/shard_write_inverted_lsm.go
    symbols: [extendInvertedIndicesLSM, addToPropertyValueIndex, pairPropertyWithFrequency, searchableDocID, SetPropertyLengths, subtractPropLengths]
  - path: adapters/repos/db/lsmkv/bucket.go
    symbols: [InvertedSet, InvertedDeleteDoc, GetAveragePropertyLength]
  - path: adapters/repos/db/lsmkv/strategies_inverted.go
    symbols: [invertedPair, sortAndDedup, compareInvertedPairByKey]
---

# 倒排分析器：从文本属性到按词反查的帖子列表

## 先讲个场景

你给一个对象写进 `title: "Hello, World!"`，然后搜 `"hello"`。数据库没有把整句字符串存起来再去逐条比对——那样每次查询都要扫描所有对象。它在写入时就把这句话拆成 `hello` 和 `world` 两个词元，为每个词元建一条"帖子"，帖子内容大致是"对象 42 里这个词出现了 1 次，这个属性一共 2 个词"。查询 `"hello"` 时，它直接定位到 `hello` 这个词的帖子列表，读出里面的对象编号 42，再把对象取回来。这就是倒排索引：不看对象找词，而是看词找对象。

这条链路比"切词"要长得多。`Analyzer.Object` 先遍历属性模式，按数据类型分派分析函数；文本值走 `Text` → `TextArray` → `Analyze`，产出带词频的 `Countable`；再由 `extendInvertedIndicesLSM` 按属性上的三个索引开关，把同一批 `Countable` 分别写进不同的 LSMKV 桶；最后 `InvertedSet` 把一条帖子追加进 memtable，等待刷盘合并成段。写入侧与查询侧共用同一套分词与折叠配置，否则词元集合对不上。

这页要处理一个特别容易踩空的点：同一个词元会同时进多个桶，不同桶的形状完全不同。带词频的 searchable 桶用 `StrategyInverted`，每条帖子是 `docID + tf + propLen`；不带词频的 filterable 桶用 `StrategyRoaringSet`，只存 docID 位图。很多人以为"倒排"就是一张表，实际上我们面对的是按用途分裂的多张表，分析器的职责正是把一次属性分析的结果分发到这些表去。

## 一句话职责

`Analyzer` 把一个对象属性转换成 `[]Property`，每个 `Property` 里的 `Items` 是带 `TermFrequency` 的 `Countable` 列表；`extendInvertedIndicesLSM` 再按 `HasFilterableIndex` / `HasSearchableIndex` / `HasRangeableIndex` 三个开关，把同一份词元分别写进位图桶、带词频的倒排桶或范围桶，查询侧按词反查这些桶里的 docID。

## 机制是什么

### 分析链条的五个环节

`Analyzer.Object(input, props, uuid)` 是顶层入口：它把 `props` 转成按名字索引的 map，调 `analyzeProps` 得到普通属性与嵌套属性两组结果，再追加 `_id` 属性与可选的时间戳属性。真正处理文本的是 `analyzeProps` → `HasAnyInvertedIndex` 门 → `extendPropertiesWithPrimitive` / `extendPropertiesWithArrayType` / `extendPropertiesWithReference` → `analyzeValue` → `Text` → `TextArray` → `Analyze`。

`analyzeValue` 按 `schema.DataType` 分派：文本走 `Text`，整数走 `Int`（用 `LexicographicallySortableInt64` 编码成可比较字节），浮点走 `Float`，布尔走 `Bool`，日期先转 int64 再走 `Int`，UUID 走 `UUID`，引用类型由 `schema.IsRefDataType` 判定后走 `Ref`（把 `Beacon` 字符串当词元）。也就是说，倒排索引不是文本专属的——所有标量类型都被编码成字节词元，只是文本多一道分词。

`TextArray` 对每个值调 `Analyze`，把 `Indexed` 里的每个词元计数，最后转成 `Countable{Data: []byte(term), TermFrequency: float32(count)}`。注意计数的是 `Indexed` 而不是 `Query`：**索引侧保留停用词**，查询侧才过滤。这个非对称是 BM25 能正确计算停用词权重的前提。

`DedupItems` 再做一次属性内的去重：它从后往前遍历 `Items`，用 `seen` map 剔除重复，注释写明"逆序是为了保留最后出现的元素"。这是数组属性场景下的兜底——同一个词在 `text[]` 的多个元素里出现时，只留最后一次的计数条目。

### 三个索引开关决定写进哪个桶

`Property` 上的 `HasFilterableIndex`、`HasSearchableIndex`、`HasRangeableIndex` 是三个独立布尔，分别对应三类物理桶。`analyzeProps` 开头有一道 `HasAnyInvertedIndex(effective)` 门：三个开关全关的属性直接 `continue`，一个字节都不分析——这是"某些属性查得快"的真正原因：快不是因为查询时走了捷径，而是因为写入时就为它多走了一遍分析并建好了桶。

写入时 `addToPropertyValueIndex` 按开关分三路：

- `HasFilterableIndex`：找 `BucketFromPropNameLSM`，按桶策略调 `SetAdd`（SetCollection）或 `RoaringSetAddOne`（RoaringSet）。这里不写词频，因为过滤只关心"这个 docID 有没有这个词"。
- `HasSearchableIndex`：找 `BucketSearchableFromPropNameLSM`，先算 `propLen`——Inverted 策略下是各条目 `TermFrequency` 之和，Map 策略下是 `len(property.Items)`——再对每个条目调 `InvertedSet(key, searchableDocID(docID), tf, propLen)` 或老式 `MapSet`。
- `HasRangeableIndex`：找 `BucketRangeableFromPropNameLSM`，调 `RoaringSetRangeAdd`，key 必须是 8 字节的可比较编码。

同一份 `Countable` 因此被写三遍，形状各不相同。这个"一分析、多落桶"的设计让过滤、BM25 打分、范围查询共享一次分词成本，代价是写放大。

<figure class="wiki-viz" data-viz="weaviate-inverted-analyzer-seq" data-kind="sequence-diagram" data-title="写对象时分析器与分片三类桶的跨组件时序"></figure>

### 帖子在桶里的物理形状

`StrategyInverted` 桶里一行就是一个词元，行内是一条帖子列表。`Bucket.InvertedSet(rowKey, docID, tf, propLen)` 把这个帖子转成 `invertedPair{docID, tfBits: Float32bits(tf), propLenBits: Float32bits(propLen)}` 追加到 active memtable 的 `keyInverted` 树里。这个结构体刻意不含指针——源码注释说这样 GC 就不会遍历 memtable 保留的帖子切片。

刷盘时帖子按 docID 排序，`sortAndDedup` 用稳定排序保留同一 docID 的最新写入。注释说明一个优化：帖子本来就是按 docID 升序到达的，所以 `slices.IsSortedFunc` 检查通常能直接跳过排序。墓碑用 `tombstone: true` 的 `invertedPair` 表示，`InvertedDeleteDoc` 先追加墓碑再 `SetTombstone(docID)`——顺序很关键，注释写明重放会按持久化记录重建位图，所以 WAL 写入必须先成功。

老式 `StrategyMapCollection` 桶用 `MapPair`：`Key` 是 8 字节大端 docID，`Value` 是 4 字节词频加 4 字节属性长度。`pairPropertyWithFrequency` 负责拼这 16 字节。`searchableDocID` 处理了一个历史兼容问题：索引版本小于 2 的分片把 docID 按小端写，新版本按大端写，所以它会在旧版本上 `bits.ReverseBytes64(docID)`。这是"格式演进留在代码里"的一个典型例子。

<figure class="wiki-viz" data-viz="weaviate-inverted-analyzer-array" data-kind="array-segments" data-title="倒排桶一行里词元与帖子列表的连续布局"></figure>

### 属性长度与 BM25 的衔接

每条 searchable 帖子都带 `propLen`，它来自 `TextArray` 里各词元词频之和。BM25 打分需要它做长度归一：桶的 `GetAveragePropertyLength` 从 active 与 flushing 两个 memtable 累加 `GetPropLengths()` 得到均值。写入侧还有 `SetPropertyLengths` / `subtractPropLengths`，通过 `PropertyLengthTracker` 维护每个属性的长度统计——删除对象时要反向扣减。所以"BM25 为什么对长文档降权"的答案不在打分器里，而在分析器写入的每个帖子里都带了长度这个字段。

除了词元桶，`extendInvertedIndicesLSM` 还写两类辅助索引：`IndexPropertyLength` 打开时调 `addToPropertyLengthIndex`，把属性长度写进以属性名为桶键的结构；`IndexNullState` 打开时调 `addToPropertyNullIndex`，记录该属性是否为空。它们使用的也是倒排桶语义，但服务于"长度过滤"与"is null 过滤"，不是全文检索。

### 它不解决什么

不处理语言歧义。`word` 模式只做小写化，不会把 `running` 归到 `run`；中文、日文、韩文要靠可选分词器与字典，那是 `entities/tokenizer` 的另一层。不保证写入与查询用同一配置——如果属性 tokenization 在线改了而没触发 reindex，新写入的词元与旧帖子的词元集合会不一致。不替 BM25 打分——分析器只产出 `TermFrequency` 与 `propLen`，打分在 `bm25_searcher.go` 里。

也不写向量索引。文本属性的向量由批量写路径另行处理，`extendInvertedIndicesLSM` 只管倒排。两者在同一个 shard 上并存但互不调用。

### 上下游是谁

上游是 `Shard.putObjectLSM` / `putObjectBatch` 里的对象分析调用（`inverted.Analyzer.Object`），以及在线 reindex 的 backfill 扫描——后者会带 `NewAnalyzerWithRawValues` 来保留分词前的原文，因为 retokenize 策略需要原文重切。

下游是 LSMKV 的 `Bucket.InvertedSet` / `MapSet` / `RoaringSetAddOne`，以及 `BM25Searcher` 与 `inverted.Searcher` 的按词查询。旁路还有 `PropertyLengthTracker` 与 null-state 桶。

<figure class="wiki-viz" data-viz="weaviate-inverted-analyzer-flow" data-kind="flow-chart" data-title="属性是否建倒排以及三个开关分别落哪个桶的写入分叉"></figure>

## 数据结构长什么样

### Property：一次属性分析的完整产物

```go
type Property struct {
    Name      string
    Items     []Countable        // 词元 + 词频
    RawValues []string           // 仅迁移期保留的分词前原文
    Length    int                // 文本按 rune 数，数组按元素数，其他为 -1
    HasFilterableIndex bool
    HasSearchableIndex bool
    HasRangeableIndex  bool
    OverlayForcedOnly  bool
    OverlaySearchable  bool
}
```

`Length` 来自原始值而不是 `Items`，注释明确说它喂给属性长度索引与 null-state 索引。`OverlayForcedOnly` 与 `OverlaySearchable` 来自运行时 reindex 的 schema overlay：前者表示"这个属性在真实 schema 里还没有倒排桶"，后者表示"searchable 是 overlay  forced 的，tracker 里没有对应条目"。

### Countable：一个词元一条

`Countable{Data []byte, TermFrequency float32}` 只有两个字段。`Data` 是词元字节——对文本是 UTF-8 字符串，对整数/浮点是字典序可比较编码，对 UUID 是 16 字节，对引用是 beacon 字符串。`TermFrequency` 对文本是出现次数，对其他类型通常是零值。把不同类型统一成字节加权重，是倒排桶能只实现一套写入逻辑的前提。

### PropertyOverlay：不改动 live schema 的迁移视图

`PropertyOverlay` 有 `ForceFilterable` / `ForceSearchable` / `ForceRangeable` 与 `Tokenization` 四个字段。`BeyondLiveSchema(live)` 把那些 live schema 已经打开的 flag 清掉，并把与 live 相同的 tokenization 清空——只留下真正"超出 live schema"的部分。`Analyzer.analyzeProps` 通过 `effectiveProperty` 拿到一个浅拷贝，只替换这些 flag 与 tokenization，原属性对象从不改动。源码注释强调生产写入路径**不能**调用 `WithSchemaOverlay`，只有迁移 backfill 可以。

### invertedPair 与 MapPair 的对照

| 桶策略 | 帖子结构 | docID 编码 | 附带信息 |
|---|---|---|---|
| `StrategyInverted` | `invertedPair` | `uint64`（大端读） | `tfBits`、`propLenBits`、`tombstone` |
| `StrategyMapCollection` | `MapPair` | 8 字节大端 | 4 字节词频 + 4 字节长度 |
| `StrategySetCollection` | `[]byte` docID | 8 字节小端 | 无 |
| `StrategyRoaringSet` | roaring bitmap | 压缩位图 | 无 |

四种形态对应四种查询需求：Inverted 供 BM25，Map 是老版 BM25，Set/RoaringSet 供精确过滤。倒排分析器产出的词元集合相同，落桶形态完全不同。

### NewAnalyzer 与 NewAnalyzerWithRawValues

前者是热路径，不抓原文；后者把分词前的文本存进 `Property.RawValues`，只在迁移重切时用，源码注释明确说它是为了避免热路径上的额外分配。两个构造函数都接受 `isFallbackToSearchable` 回调与 class 名，后者用于 kagome 自定义字典的分派。

### Length 与 RawValues 的分工

`Length` 与 `RawValues` 看起来都和"原文"有关，语义却完全不同。`Length` 是数值摘要：文本取 rune 数、数组取元素个数、引用取引用数，其他类型一律为 -1（表示"这个类型没有长度概念"）。它会被写进属性长度索引，供 BM25 归一与长度范围过滤使用。`RawValues` 是原始字符串切片，只有迁移期才会被填充，目的是让 retokenize 策略能把旧词元按新 tokenization 重切——没有原文，重切就无从谈起。一个是给查询算分用的紧凑数字，一个是给迁移用的完整文本，把它们放在同一个 `Property` 里只是因为都来自"分析这个属性"这一个动作。这个区别也解释了为什么 `captureRawValues` 是一个构造期开关而不是每个属性都开：热路径上多存一份原文，对那些永远不会重切的属性来说是纯浪费。

<figure class="wiki-viz" data-viz="weaviate-inverted-analyzer-step" data-kind="step-machine" data-title="一句话经分析管线逐词变成三条帖子的推进过程"></figure>

## 怎么实现的

### 第一步：Object 入口组装属性列表

`Analyzer.Object` 把 `props []*models.Property` 转成 `propsMap`，调 `analyzeProps` 拿到普通属性与嵌套属性。随后 `analyzeIDProp(uuid)` 生成一个 `_id` 属性，`analyzeTimestampProps` 生成可选的时间戳属性。注意 `_id` 的 `HasSearchableIndex` 常量是 `false`——它走 filterable 索引而不是 searchable，因为 ID 是精确匹配而非全文检索。

### 第二步：analyzeProps 的门与分派

`analyzeProps` 遍历 `propsMap`：数据类型为空直接报错；blob 类型跳过；嵌套类型走专门分支并受 `NestedFilteringEnabled` 预览开关控制；其余先经 `effectiveProperty` 应用 overlay，再用 `HasAnyInvertedIndex(effective)` 判断——三个开关全关就 `continue`。通过门的属性按引用、数组、标量三类分派到对应的 `extendPropertiesWith*` 函数。最后如果 overlay 带来了额外 flag，就给这一轮新产出的属性打上 `OverlayForcedOnly` / `OverlaySearchable`。

### 第三步：analyzeValue 把值变成 Countable

标量路径最终汇入 `analyzeValue`：`DataTypeText` 调 `Text`，`Int` / `Float` / `Bool` / `Date` / `UUID` 各自编码；引用类型走 `extendPropertiesWithReference` 分支，不进 `analyzeValue`。未知类型返回 `nil, nil`——不报错但也不产词元，与 tokenizer 未知模式静默返空的行为一致。这个设计让新增数据类型可以先加枚举再补分析器，不会让旧数据写入失败。

### 第四步：TextArray 的计数与双视图

`TextArray` 先 `preparedFor(propName, TextAnalyzer)` 拿缓存的 `PreparedAnalyzer`——它在 fold 配置或 `ASCIIFoldIgnore` 列表变化时才重建。缓存放在 `Analyzer.cache` 这个 `sync.Map` 里，键是属性名，值是 `{fold, ignore, prepared}` 三元组；`preparedFor` 每次读出来先比对 fold 布尔与 ignore 列表是否和当前配置一致，一致直接复用，不一致才调 `NewPreparedAnalyzer` 重建并写回。ignore 列表存的是 `slices.Clone` 的副本，避免 schema 对象后续被改动时悄悄污染缓存。这个缓存存在的理由是：一个数组属性可能有几十个值，每个值都要分析，如果每次都重建忽略集合，代价会随数组长度线性放大。

对每个输入值调 `tokenizer.Analyze(in, tokenization, className, prepared, nil)`，这里传 nil stopwords 是为了索引侧保留全部词元。返回的 `Indexed` 逐个计数到 `counts` map，最后转成 `Countable` 切片。输出顺序来自 map 遍历，是不确定的——这不影响正确性，因为倒排桶写入时按 docID 排序，词元顺序不影响查询结果。

### 第五步：effectiveProperty 让迁移不碰 live schema

`analyzeProps` 拿到的属性未必就是 schema 里的原对象。`effectiveProperty` 先查 `a.schemaOverlay` 里有没有这个属性名，没有就原样返回（这是绝大多数情况，零开销）；有则返回一份浅拷贝，把 `ForceFilterable`、`ForceSearchable`、`ForceRangeable` 三个覆盖按 `BeyondLiveSchema` 的结果写进拷贝里的对应布尔指针，并把 `Tokenization` 换成 overlay 指定的值。原属性的指针字段从不改写——源码注释强调 "original is never modified"。之所以能用浅拷贝，是因为 `DataType` 与 `NestedProperties` 下游只读，不会被修改。这样一轮 backfill 扫描就能用目标 schema 的开关与分词规则分析对象，而 live schema 在 RAFT 里保持原样，读写两侧靠桶名代际切换而不是改 schema。`BeyondLiveSchema` 还会把"live 已经打开"的 flag 清掉、把"与 live 相同"的 tokenization 清空，只留下真正超出 live 的那部分差异——这让 overlay 的语义收敛到"目标相对源的增量"。

### 第六步：数组属性与逆序去重

`extendPropertiesWithArrayType` 与标量路径不同：它遍历数组元素，对每个元素调 `analyzeValue`，把所有结果平铺进同一个 `Property.Items`。这带来一个后果——同一个词可能在多个元素里出现，产生多条 `Data` 相同的 `Countable`。`DedupItems` 负责收拾：它从后往前遍历，用 `seen` map 记录已见词元，遇到重复就删掉前面的那条。逆序是为了"保留最后一次出现的元素"，源码注释写得很直白。对 `text[]` 属性来说，这意味着词频不是跨元素累加，而是取最后一次出现时的计数——这是当前实现的口径，不要想当然地以为它会把整个数组的词频求和。`Length` 字段对数组取的是元素个数而不是 rune 总数，这个数字来自原始值，与 `Items` 的长度无关。

### 第七步：词频与属性长度的计算口径

`addToPropertyValueIndex` 算 `propLen` 时分两路：Inverted 策略下把所有 `item.TermFrequency` 加起来，注释说这是 BM25 的标准口径；Map 策略下用 `len(property.Items)`，注释明确标它是"老办法，重复出现的词只算一次，不是 BM25 标准"。同一个词频字段在两种策略下被解读成不同含义，这是兼容旧桶格式留下的差异。理解这一点很重要：同一份分析产物写到不同策略的桶里，长度语义并不相同。

### 第八步：三个开关的落桶函数

`addToPropertyValueIndex` 对每个开关分别取桶、循环 `property.Items`。取不到桶直接返回 "no bucket for prop" 错误——说明 schema 声称要建索引但物理桶不存在，这是配置与存储不一致的硬错误，不是静默跳过。filterable 分支写 docID，searchable 分支写 docID + tf + propLen，rangeable 分支校验 key 必须是 8 字节后写范围位图。写完这三类之后还有一段迁移双写逻辑：`fireAddToPropertyValueIndex` 在 `st.scope.props` 里标记正在迁移的属性，让它们按目标 schema 再写一份。

### 第九步：辅助索引与删除路径

`extendInvertedIndicesLSM` 在主循环之外还处理 nil 属性：它们没有 `Items`，但要写长度 0 与 null-state 标记。内部属性（`_` 开头）与 meta count 属性被跳过，不进这些辅助索引。`subtractPropLengths` 是删除时的对称操作，调 `UnTrackProperty` 扣减长度统计——删除路径在 `shard_write_inverted_lsm_delete.go` 里还会对每个词元调 `InvertedDeleteDoc` 写墓碑。

### 第十步：一次写入的最终形态

一轮 `putObjectLSM` 完成后，对象自身在 objects 桶里，每个打开了索引的属性在各自的词元桶里多了一条或多条帖子，属性长度与 null-state 各有一条记录，向量在向量队列里等待建图。这些写入共享同一个 docID——它是把五份数据重新关联起来的唯一线索。分析器本身不知道 docID，它由 `extendInvertedIndicesLSM` 的调用方传入；这种"分析器只产词元、写入层附加标识"的分工让分析器可以在迁移 backfill 里复用，只是把 docID 换成被重扫对象的编号。

### 第十一步：刷盘时墓碑与帖子被分开编码

`flushDataInverted` 展示了帖子从 memtable 到段的最终变形。它先 `flattenKeyInverted()` 把词元树摊平，再逐行重建：非墓碑的 `invertedPair` 被保留并计数，墓碑则从行里剔除、改为 `tombstones.Set(docId)` 汇入一张全局位图。源码注释写明墓碑是"以位图而不是行持久化，所以每行在编码前都要去掉墓碑重建"。这一步让行数只反映真实存在的帖子，删除信息独立成一张 `sroar.Bitmap`，两类数据不再混在一起。

段的头部 `HeaderInverted` 还声明了帖子的两列编码：`DataFields: []varenc.VarEncDataType{varenc.DeltaVarIntUint64, varenc.VarIntUint64}`，即 docID 用 delta varint、词频用普通 varint，块大小取 `SegmentInvertedDefaultBlockSize`。docID 用差值编码是因为行内帖子按 docID 升序，相邻差值远小于绝对值；词频没有这个性质，所以用普通 varint。查询时 `cursor_segment_inverted_reusable.go` 用 `VarIntDeltaEncoder` 解码 docID 列、`VarIntEncoder` 解码 tf 列，再重建为 `MapPair`。这就是为什么帖子在 memtable 里是 16 字节左右的定长结构、落到段上却变成变长压缩列——同一份分析产物在不同生命周期有不同物理表示，读代码时要先分清看的是哪一层。

### 第十二步：平均属性长度如何进入段头

`flushDataInverted` 在遍历帖子时顺手维护 `docIdsLengths`：`propLenBits` 解出的字段长度按 docID 记录，每个 docID 只累加一次，最后汇总成这次刷盘的 `propLengthSum` 与 `propLengthCount`。如果 `m.averagePropLength` 还是零，就直接用本次均值初始化；否则用 `(旧均值 × 旧计数 + 本次和) / (旧计数 + 本次计数)` 做加权平均，并把计数累加。源码注释称这是"weighted average"，NaN 会被归零。这个均值随后随 `HeaderInverted.PropertyLengthsOffset` 一起写进段，查询侧 `Bucket.GetAveragePropertyLength` 从 active 与 flushing 两个 memtable 的 `GetPropLengths()` 求和——它正是 BM25 长度归一的基数。

这条链路解释了 BM25 打分里一个常见困惑：为什么长文档会被降权，却不需要在查询时扫描所有对象算平均长度？因为平均值是写入期就逐段算好、随段头持久化的标量，查询期只需读几个数做算术。分析器在每条帖子里都塞进 `propLen`，正是为了让这个统计量能在刷盘时按 docID 去重后聚合——如果帖子只存词元与 docID，长度归一的基数就只能另建一套全量扫描。

### 第十三步：辅助索引的两张专用倒排桶

`extendInvertedIndicesLSM` 除了词元桶，还维护长度与 null-state 两类辅助索引。`addToPropertyLengthIndex` 把 `prop.Length` 以属性名为线索写进长度桶；属性长度是文本 rune 数、数组元素数，其他类型为 -1，值为 -1 时根本不写。null-state 索引则记录"这个对象在这个属性上是不是空值"，判定用的是 `prop.Length == 0`，nil 属性走单独的循环、统一记成长度 0 且 null 为 true。两个开关分别由 `s.index.invertedIndexConfig.IndexPropertyLength` 与 `IndexNullState` 控制，关掉就不写——这意味着"按属性长度过滤"和"is null 过滤"这两类查询能力也是写入期决定的，没开开关的历史数据同样需要 reindex 才能补上。

内部属性（`_` 开头）与 meta count 属性被显式跳过，不进这两张辅助桶；`OverlayForcedOnly` 的属性也跳过——它还没有真实的长度桶，写了会造成读到不存在的桶。删除路径 `deleteFromPropertyLengthIndex` 与 `deleteFromPropertyNullIndex` 是这两个写入的逆运算，把统计值反向扣减。这一对正负操作让辅助索引始终反映当前存活对象的分布，而不是历史写入的累积。

### 第十四步：词元写入按桶策略分三种形态

回到 `addToPropertyValueIndex` 的三个分支，每种开关对应的桶策略不是任意的。`HasFilterableIndex` 走 `addToPropertySetBucket`，它接受 `StrategySetCollection` 或 `StrategyRoaringSet` 两种策略：前者把 docID 编成 8 字节小端、`SetAdd` 进集合桶，后者直接 `RoaringSetAddOne` 写位图。两者都不带词频，因为过滤只关心"在不在"。"在不在"这个语义让位图特别高效——一个词的所有 docID 压成一张位图，多个词的过滤条件就是位图的与或运算，不需要逐条比对。

`HasRangeableIndex` 走 `addToPropertyRangeBucket`，只接受 `StrategyRoaringSetRange`，并要求 key 恰好是 8 字节——它用 `binary.BigEndian.Uint64` 把 key 解成数值边界，再 `RoaringSetRangeAdd` 把 docID 放进对应区间。这里 key 的字典序可比较编码（由 `LexicographicallySortableInt64` 等函数产出）与 docID 的位图是两回事：前者定义区间边界，后者记录命中对象。把三种桶形态放在一起看，分析器产出的 `Countable.Data` 是唯一共享的输入，其余全是按查询语义定制的落桶格式——这正是"一次分析、多种索引"的完整含义。

## 一次操作里数据怎么变

一个对象 `docID = 42`，属性 `title = "Hello, World!"`，`tokenization = word`，`indexSearchable = true`，`indexFilterable = true`，走一遍分析到落桶。

1. **入口**：`Analyzer.Object` 拿到属性 map 与模式列表，把 title 模式放进 `propsMap`。此时只有一个原始字符串。
2. **门判定**：`analyzeProps` 取 title 的 effective property，`HasAnyInvertedIndex` 为真，进入标量分派。若两个开关都关，这一步就直接跳过——后面全部不会发生。
3. **分词与计数**：`analyzeValue` 走 `Text` → `TextArray`，`Analyze` 把 `"Hello, World!"` 切成 `hello`、`world`（fold 未开），`counts` 得到两项。`Indexed` 与 `Query` 相同，因为没传停用词检测器。
4. **Countable**：产出 `{Data:"hello", TF:1}`、`{Data:"world", TF:1}`；`Length` 来自原文 rune 数 13，不是词元数 2。
5. **filterable 落桶**：按 `BucketFromPropNameLSM("title")` 取桶，对两个词各调 `RoaringSetAddOne(key, 42)`。桶里现在有两个 key，各自的位图包含 42。
6. **searchable 落桶**：`propLen = 1 + 1 = 2`，按 `BucketSearchableFromPropNameLSM("title")` 取桶，对 `hello` 与 `world` 各调 `InvertedSet(key, 42, 1, 2)`。每条帖子记作 `(docID=42, tf=1, propLen=2)`。
7. **辅助索引**：属性长度索引记下 `title → 42 → 13`，null-state 记下 `42 → 非空`。若 `IndexPropertyLength` 关闭，这一步只有 null-state（如果也关闭则完全没有）。
8. **查询反查**：搜 `"hello"` 时查询侧用同样的 tokenization 切成 `hello`，定位到 `hello` 这一行，读出帖子里的 docID 42，再回 objects 桶取对象。BM25 打分时用帖子里的 `tf=1` 与 `propLen=2`，配合 `GetAveragePropertyLength` 的均值做长度归一。

这个例子里有个值得停留的细节：filterable 与 searchable 两个桶的写入各自返回错误，但它们不共享事务。如果 `RoaringSetAddOne` 成功而 `InvertedSet` 失败（比如桶不存在），对象会处在"能过滤但不能 BM25 检索"的中间态，`addToPropertyValueIndex` 返回的错误会让整个槽位报错，但已写入的那个桶不会回滚。分析器对这种情况无能为力——它只负责产出词元，落桶的一致性是写入层与后续修复流程的职责。这也是为什么批量导入页强调错误槽与数据槽要绑在一起：调用方需要知道这次写入是不完整的，才能决定重试。

整条链路里，`hello` 这个字符串出现了三次分析产物：filterable 桶的 key、searchable 桶的 rowKey、以及帖子列表里隐含的"这一行属于哪个词"。真正的帖子数据只有 16 字节左右（Inverted 策略下是 docID + 两个 float 的位模式），却是查询能从千万对象里直接定位到 42 的全部依据。

## 关键取舍

**一次分析、多次落桶 vs 单一倒排表。** 三个开关让同一份词元服务三种查询，省掉三次分词，代价是写放大与桶间一致性问题——schema 改了某个开关，旧桶不会自动补写，需要 reindex。PropertyOverlay 的存在正是为了在迁移期间让分析器按目标 schema 工作而不改 live schema。

**Inverted 与 Map 双格式并存。** 新桶用 `StrategyInverted` 存 `invertedPair`，老桶用 `StrategyMapCollection` 存 `MapPair`。源码在 `propLen` 计算、`searchableDocID` 字节序上都留了兼容分支。好处是老数据不用一次性迁移，坏处是同一份分析产物在不同桶里语义不同，读代码时必须先看 `bucket.Strategy()`。

**索引侧保留停用词、查询侧过滤。** `Analyze` 的 `Indexed` 与 `Query` 两条列表让停用词只影响查询而不影响存储。好处是 BM25 能给停用词一个低权重而不是彻底丢掉，坏处是"索引里有但查不到"需要解释——这是设计选择而非 bug。

**分析器不碰 docID。** `Analyzer` 只产出词元与词频，`extendInvertedIndicesLSM` 才把 docID 附加进去。这让分析器能在迁移 backfill 里复用，代价是调用方必须保证同一份产物配对了正确的 docID——配错了就把词写到别人的帖子里，而分析器自身无法察觉。

**原始值只在迁移期保留。** `NewAnalyzerWithRawValues` 多存一份 `RawValues` 供 retokenize 重切，热路径用 `NewAnalyzer` 省掉这份分配。这是一个明确的"正确性工具不进热路径"的取舍：迁移需要原文，正常运行不需要，那就让两个构造函数分开表达意图。

## 边界与常见误解

**误解一：以为倒排索引只处理文本。** `analyzeValue` 按数据类型分派，整数、浮点、布尔、日期、UUID、引用都被编码成字节词元写进各自的桶，只是文本多一道分词与词频。

**误解二：以为倒排表是一张统一的表。** filterable 用位图桶、searchable 用带词频的倒排桶、rangeable 用范围位图桶。同一份词元写到三个物理桶里，形状完全不同。`Property` 上的三个布尔开关决定写哪几张。

**误解三：以为 `TermFrequency` 在所有桶里含义相同。** Inverted 策略下它是 `TextArray` 数出的出现次数，Map 策略下 `propLen` 退化为 `len(Items)`，filterable 桶根本不写词频。源码注释专门标了 Map 的老口径"不是 BM25 标准"。

**误解四：以为停用词不会进索引。** `Analyze` 传 nil stopwords 给 `TokenizeForClass`，`Indexed` 保留全部词元；只有 `Query` 走 `filterStopwords`。索引里有停用词，只是查询不再用它。

**误解五：以为改 tokenization 后旧数据自动重切。** 不会。live schema 改了 tokenization，旧帖子的词元仍是旧切法。在线 reindex 用 `PropertyOverlay` 让 backfill 按目标 tokenization 分析并双写，迁移完成前的读写要同时看新旧两个桶——这是 overlay 那一整套机制存在的原因。

**误解六：以为 `DedupItems` 保留第一次出现。** 它逆序遍历，注释写明"reverse order to keep latest elements"，保留的是最后一次。对 `text[]` 属性里重复出现的词，最后那个元素的计数胜出。

**误解七：以为删除对象只是把帖子从桶里抹掉。** 实际上 `InvertedDeleteDoc` 先追加一条 `tombstone: true` 的 `invertedPair`，再 `SetTombstone(docID)`；刷盘时由 `sortAndDedup` 按 docID 保留最新写入。墓碑是追加而不是删除，这是 LSM 结构的必然。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/inverted/analyzer.go` | `Analyzer` / `Countable` / `Property` | 一次属性分析的数据形状 |
| `adapters/repos/db/inverted/analyzer.go` | `DedupItems` / `PropertyOverlay` | 逆序去重与迁移期 schema 视图 |
| `adapters/repos/db/inverted/objects.go` | `analyzeProps` / `analyzeValue` / `HasAnyInvertedIndex` | 分派与门判定 |
| `entities/tokenizer/analyze.go` | `Analyze` / `AnalyzeAndCountDuplicates` | 折叠→分词→停用词过滤管线 |
| `adapters/repos/db/shard_write_inverted_lsm.go` | `extendInvertedIndicesLSM` / `addToPropertyValueIndex` | 三个开关的落桶分发 |
| `adapters/repos/db/shard_write_inverted_lsm.go` | `pairPropertyWithFrequency` / `searchableDocID` | 16 字节帖子与旧版字节序兼容 |
| `adapters/repos/db/lsmkv/bucket.go` | `InvertedSet` / `InvertedDeleteDoc` | 帖子追加与墓碑写入 |
| `adapters/repos/db/lsmkv/strategies_inverted.go` | `invertedPair` / `sortAndDedup` | 帖子结构与按 docID 去重 |

## 参考

- [Weaviate 文档：倒排索引](https://docs.weaviate.io/weaviate/concepts/inverted-index)：属性索引开关与 searchable / filterable 桶的官方说明。
- [Weaviate 文档：BM25](https://docs.weaviate.io/weaviate/concepts/search/bm25)：词频与属性长度如何参与打分。
- [Weaviate 官方仓库](https://github.com/weaviate/weaviate)：`adapters/repos/db/inverted/` 与 `adapters/repos/db/lsmkv/` 下的分析器与桶策略源码。

## 与主核 / AI 的关系

倒排分析器是"写入时预处理换查询时快"的经典范例，对 AI 工程有三条启示。

其一，**索引结构决定查询能力的上限**。一个属性在写入时没建 searchable 桶，查询侧再聪明也无词可查；`HasAnyInvertedIndex` 那道 `continue` 把这件事说得非常直白。给 agent 设计记忆系统时，"哪些字段可检索"必须在写入前定好，而不是查询时临时决定。

其二，**同一份分析产物可以有多种物理形态**。词元集合相同，位图桶服务过滤、倒排桶服务 BM25、范围桶服务区间查询。把"分析"与"落桶"分成两层，让新增一种查询能力只需加一个桶，不必重写分词——这是值得借鉴的分层。

其三，**迁移期要有显式的双视图**。`PropertyOverlay` 让 backfill 按目标 tokenization 分析，又不改 live schema；读写两侧都要同时看新旧桶。agent 的长期任务一旦涉及"改配置后重处理历史数据"，就需要类似的过渡态表示——否则新旧数据会用两套规则解释，而且没人说得清哪条属于哪套。
