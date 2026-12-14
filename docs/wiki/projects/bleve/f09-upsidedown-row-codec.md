---
project: bleve
feature: upsidedown-row-codec
title: Upsidedown 的行式倒排编码：一行一个词频项、backindex 对账与字典计数
page_type: feature
schema_version: 2
refs:
  - path: index/upsidedown/row.go
    symbols: [ByteSeparator, ParseFromKeyValue, DictionaryRow, dictionaryRowKeyTo, TermFrequencyRow, termFrequencyRowKeyTo, ValueTo, BackIndexRow, AllTermKeys]
  - path: index/upsidedown/upsidedown.go
    symbols: [Version, batchRows, UpdateWithAnalysis, mergeOldAndNew, indexField, frequencyFromTokenFreq]
  - path: index/upsidedown/reader.go
    symbols: [UpsideDownCouchTermFieldReader, newUpsideDownCouchTermFieldReader, Next, Advance, Count]
  - path: index/upsidedown/row_merge.go
    symbols: [upsideDownMerge, FullMerge, PartialMerge, dictionaryTermIncr, dictionaryTermDecr]
  - path: index/upsidedown/index_reader.go
    symbols: [IndexReader, TermFieldReader, FieldDict, InternalID]
  - path: index/upsidedown/field_cache.go
    symbols: [FieldCache, FieldNamed, FieldIndexed]
---

# Upsidedown 的行式倒排编码：一行一个词频项、backindex 对账与字典计数

## 先讲个场景

把一篇文档写进倒排索引，最直觉的做法是给每个词建一条「词 → 文档列表」的记录，往列表里追加 DocId。但 UpsideDownCouch（Bleve 的第一代索引后端）建在 KV 存储之上，KV 只有 `Get`/`Set`/`Delete`/前缀迭代四种动作，没有「往值里追加一个元素」的原语。它的解法是把倒排彻底摊平：**不为每个 term 存一条长 posting，而是为每个 `(term, docID)` 对存一条独立的行**。词 `beer` 出现在 10 篇文档里，KV 里就有 10 条以 `t|field|beer|0xff` 为前缀、以 DocId 结尾的键，按字节序天然排好。读时从前缀起点做一次前缀迭代，就能按 DocId 递增顺序逐条吐出——倒排列表被 Encoding 到了**键空间**，而不是值里。

这带来两个容易被误判的后果，也是本页要纠正的两个常见说法。第一，**读一行拿不到完整 posting**：一行只有一个词频项，完整列表要靠前缀扫描多行拼出来；恰恰因为 DocId 编码在键尾且小端/字节序保证有序，扫描才是有序的。第二，**更新不会把新 DocId 合并进旧行**：文档重写时，后端先从 backindex 行读出这篇文档旧的 term 键集合，与新生成的 term 键对账，得到「新增/改写/删除」三组行，再一次提交。所谓「合并」发生在**行集合层面**，不是把 DocId 塞进同一个值里。

词频本身也存在值里吗？只存标量：varint 编码的 `freq` 与字段 norm 的 IEEE 位模式，再跟可选的 term vector 列表。词典行数则是另一条独立的行，值是一个 varint 计数，靠 KV 后端可选的 merge 算子做 ±1 增量，避免「读词典行—改计数—写回」的读改写竞争。这一页把七种行类型、`(term, doc)` 键布局、更新对账、两次 KV 查找的读路径与 merge 计数逐层拆开。

## 一句话职责

把倒排摊平成七种带类型字节的 KV 行：`TermFrequencyRow` 一行装一个 `(term, docID)` 的词频标量，`DictionaryRow` 只装词项计数，写入靠 `mergeOldAndNew` 按 backindex 对账出增删改写三集，读取靠 `dictionaryRowKeyTo` 定位计数再做前缀迭代还原 posting。

## 机制是什么

### 七种行共用一个 KV 键空间

`ParseFromKeyValue` 按 key 的首字节分派七种行：`'v'` 版本行、`'f'` 字段行、`'d'` 词典行、`'t'` 词频行、`'b'` backindex 行、`'s'` stored 行、`'i'` 内部存储行。所有行共享同一个 KV 命名空间，靠首字节区分类型，靠 `0xff`（`ByteSeparator`）分隔变长字段。这让整个索引只需要一个 KV 后端实例，代价是键空间的布局约定全靠这一层的编码函数维护——`termFrequencyRowKeyTo`、`dictionaryRowKeyTo`、`NewStoredRowK` 各自必须和对应的 `parseK` 严格对称。

版本行是唯一固定键的行：`VersionKey = []byte{'v'}`，值是 `Version` 常量的一个字节，当前为 7。打开索引时 `Get(VersionKey)` 读回，不等于 7 就返回 `IncompatibleVersion`。这是一条硬版本门禁——与 scorch 靠段类型+段版本两级注册表并存老段的路线相反，upsidedown 选择可重建索引的运维现实：格式不兼容就直接拒绝，不花力气兼容。

### 词频行的键：字段号、词项、分隔符、DocId

`termFrequencyRowKeyTo` 写出的字节序是：`'t'`（1 字节）→ 字段号（2 字节小端）→ 词项原文（变长）→ `0xff` 分隔符 → DocId（变长，直到键尾）。`TermFrequencyRow` 结构体里有 `term`/`doc`/`freq`/`norm`/`vectors`/`field` 六个字段，但写入时只有 `term`、`field`、`doc` 进键，`freq`、`norm`、`vectors` 进值。这个切分直接决定了查询能力：前缀 `t|field|term|0xff` 能一次扫出该词在该字段的全部文档，前缀 `t|field` 能扫出该字段全部词项，`Seek(t|field|term|0xff|docX)` 能直接跳到指定 DocId。

<figure class="wiki-viz" data-viz="bleve-upside-row-layout" data-kind="struct-layout" data-title="词频行与词典行的键/值字段布局：DocId 编码在键尾，词频标量在值里"></figure>

### 词频行的值：两个 varint 加可选 term vector

`ValueTo` 先写 `freq` 的 uvarint，再写 `math.Float32bits(norm)` 的 uvarint，然后对每个 `TermVector` 依次写 `field`、`pos`、`start`、`end`、`arrayPositions` 长度与每个位置。`ValueSize` 按最坏情况预留（`binary.MaxVarintLen64` × 4 加位置数组），使调用方一次分配就够。解析侧 `parseV` 反过来用 `binary.Uvarint` 依次读回，norm 用 `math.Float32frombits` 还原。注意 norm 不是直接存浮点字节，而是转成 uint32 再 varint——小 norm 值（接近 0）编码后更短，这是为节省空间的 deliberate 选择。

### 词典行只存计数

`DictionaryRow` 的键是 `'d'` + 2 字节字段号 + 词项，没有分隔符也没有 DocId；值是 `count` 的 uvarint，`ValueSize` 固定为 `binary.MaxVarintLen64`。这个计数表示该词在多少篇文档里出现（即 posting 长度），由索引层在写删时增减。`UpsideDownCouchTermFieldReader.Count()` 直接返回这个数，供打分器算 IDF，不必先扫一遍 posting。

### backindex 行是文档的反向清单

`BackIndexRow` 键为 `'b'` + DocId，值是一个 protobuf 编码的结构，含 `termsEntries`（字段号 + 该文档在此字段的全部词项）与 `storedEntries`（字段号 + 数组位置）。`AllTermKeys()` 把每个词项重建为 `TermFrequencyRow` 的键，`AllStoredKeys()` 同理重建 stored 键。它是「这篇文档写过哪些行」的账本——删除与更新都靠它知道要删哪些旧行，否则就得全表扫描。

### 读路径是两次 KV 操作

`newUpsideDownCouchTermFieldReader` 先用 `dictionaryRowKeyTo` 造词典键做一次 `Get`：取不到就返回一个 count=0、无 iterator 的空 reader；取到就解析出 `count`，再用 `termFrequencyRowKeyTo(term, nil)` 造出只到分隔符的前缀键，调 `kvreader.PrefixIterator` 拿到迭代器。这就是「精确查词是两次 KV 操作」：一次定位词典行拿计数，一次前缀迭代拿 posting。`Next` 靠 `tfrNext` 兼作初始化标志——第一次不调 `iterator.Next()` 直接取 `Current()`，之后每次先推进再取，避免漏掉第一条。

## 数据结构长什么样

### 七种行的职责矩阵

| 首字节 | 行类型 | 键组成 | 值内容 |
|---|---|---|---|
| `v` | VersionRow | 固定 `v` | 格式版本号（uint8） |
| `f` | FieldRow | `f` + 字段号 | 字段名 + `0xff` |
| `d` | DictionaryRow | `d` + 字段号 + 词项 | 文档频次 count（uvarint） |
| `t` | TermFrequencyRow | `t` + 字段号 + 词项 + `0xff` + DocId | freq、norm、vectors |
| `b` | BackIndexRow | `b` + DocId | 词项与 stored 字段的 protobuf 清单 |
| `s` | StoredRow | `s` + DocId + `0xff` + 字段号 + 数组位置 | 字段类型字节 + 原值 |
| `i` | InternalRow | `i` + 自定义键 | 自定义值 |

字段号是 `uint16`，由 `FieldCache.FieldNamed` 分配并缓存，字段名到号的映射存在 `FieldRow` 里。这让每行键里的字段标识只有 2 字节，代价是字段号是索引局部的——换索引就得重新分配。

### 词频项与 posting 的关系

```text
t|0000|beer|0xff|catz   → freq=2, norm=...
t|0000|beer|0xff|budweiser → freq=1, norm=...
d|0000|beer             → count=2
```

两条 `t` 行构成词 `beer` 在字段 0 的完整 posting；`d` 行记着它的长度 2。`TermFieldReader.Next` 依次吐出 `catz`、`budweiser`，DocId 顺序由键的字节序保证——DocId 是内部编号，写入时按递增分配，编码到键尾后自然有序。`Advance(docID)` 则用 `tfr.KeyAppendTo` 造出 `t|field|term|0xff|docID` 直接 `Seek`，实现跳表式对齐，不必线性跳过中间 DocId。

### 为什么这个键布局能支持范围查询

`FieldDictRange(field, startTerm, endTerm)` 把起点编码成 `d|field|startTerm`、终点编码成 `d|field|endTerm`（或 `0xff` 边界），底层 KV 迭代器在这个键区间内顺序扫描。因为字段号是定长小端、词项紧随其后，同一字段的词典键在键空间里天然连续——前缀比较等价于字段与词项的字典序比较。`FieldDictPrefix(field, prefix)` 更直接：造出 `d|field|prefix` 作为前缀迭代器起点，所有以该前缀开头的词项依次返回。这种「用键布局换查询能力」的设计，让自动补全与模糊查询的候选收集复用同一个 `KVReader.PrefixIterator`，不必为词典单独建一层树。

### 键压缩与可读性的取舍

键里重复携带字段号与词项，导致一篇含一千个不同词的文档在 KV 里存一千份字段号与词项字节。若按「一个 term 一条 posting 列表」设计，这些前缀只存一次。Bleve 接受这份重复，换来的是写入路径极简——加一篇文档就是加一批独立的短行，不需要读旧列表、不需要处理变长值的页分裂、不需要在值里维护有序数组。对一个以追加为主的倒排索引，这个取舍把复杂度从「管理变长列表」转移到了「利用有序键空间」，而后者恰好是 KV 后端最擅长的操作。

### 词频的来源

`frequencyFromTokenFreq` 求和一个 term 的所有 `TokenLocation`——同一词在一篇文档里出现几次，`freq` 就是几。`indexField` 计算 `fieldNorm = 1/sqrt(fieldLength)`，其中 `fieldLength` 是该字段的 token 总数，这正好是 BM25/tf-idf 打分需要的长度归一化因子。norm 在索引期算好存进每行，查询期不再重算。

### merge 算子与字典增量

`row_merge.go` 定义 `upsideDownMerge`：`FullMerge(key, existingValue, operands)` 先解析出 `DictionaryRow`，对每个 operand 按 `int64` 解释——负数减去、正数加上，减到 0 以下就钳到 0 防下溢；`PartialMerge` 把两个 operand 直接相加，写一个 8 字节小端结果。`dictionaryTermIncr`/`dictionaryTermDecr` 是预分配的 ±1 字节片，避免每次增量都分配。后端若支持 merge 算子（LevelDB 支持，boltdb 不支持），`batchRows` 就走增量路径；不支持时退化为普通 Set。

## 怎么实现的

### 第一步：文档分析成行

`UpdateWithAnalysis` 接收文档与已算好的 `AnalysisResult`，是整个写路径的入口。它先开一个 KV reader，用 `backIndexRowForDoc` 按 DocId 查这篇文档的旧 `BackIndexRow`——这是「这篇文档上一次写进了哪些行」的账本。查不到说明首次写入，查到就带着旧行清单往下走。随后它遍历分析结果里的每个字段：对每个字段调 `indexField`，把 `index.TokenFrequencies` 里的每个 token 频率变成一条 `TermFrequencyRow`（带 fieldNorm 与可选的 term vectors）；对需要 stored 的字段调 `storeField`，变成一条 `StoredRow`。两路都往同一个 `rows` 切片里追加，同时分别收集 `BackIndexTermsEntry`（字段号 + 该字段的词项列表）与 `BackIndexStoreEntry`（字段号 + 数组位置）。循环结束后造一条新的 `BackIndexRow`，把两份 entry 列表塞进去，加入 `rows`。此刻的产物是「这篇文档现在应该有哪些行」的完整列表，KV 里一行都还没动——分析、编码与提交被清楚地分成三段。

### 第二步：backindex 对账

`mergeOldAndNew` 接旧 `BackIndexRow` 与新行集。旧行为 nil（首次写入）时走快路径：全部新行直接进 `addRows` 返回，update/delete 两个切片保持 nil。非空时先把旧账本展开成两个集合：`AllTermKeys()` 把每个旧词项重建为 `TermFrequencyRow` 的键、`AllStoredKeys()` 把每个旧 stored 字段重建为 `StoredRow` 的键，各自装进 `map[string]struct{}`。然后逐条检查新行——`TermFrequencyRow` 与 `StoredRow` 用行 buffer 算出自己的键，若命中旧集合就进 `updateRows` 并从旧集合删掉该键（表示该旧行已被新文档覆盖），否则进 `addRows`；其他类型的行（如 `BackIndexRow` 自身）一律进 `updateRows`。循环结束后，旧集合里剩下的键就是「这次更新后再也不该存在」的行，用 `NewTermFrequencyRowK`/`NewStoredRowK` 从键反解出行对象，转成 `deleteRows`。三个切片互不重叠，合起来恰好覆盖旧态与新态的全部差异——这是「按行集合做差集更新」的完整语义。

### 第三步：字典增量的推导

`batchRows` 遍历 `addRows` 与 `deleteRows`（**明确不含 updateRows**），对每个 `TermFrequencyRow` 用 `DictionaryRowKeyTo` 造出词典键：add 记 +1、delete 记 −1，累加进 `dictionaryDeltas` 这个 `map[string]int64`。`update` 不计入的原因是 posting 长度不变——同一篇文档改写前后都含这个词，词典计数（文档频次）自然不变，变的只是那一行的 freq 值。这个细节说明「更新」在行式倒排里的语义是「同一键的值被覆盖」，而不是删旧加新；只有文档集合层面的变化才动词典。接着把 `dictionaryDeltas` 里每个键变成一个 merge operand：+1 或 −1 的 8 字节小端片（`dictionaryTermIncr`/`dictionaryTermDecr`）。这样一批写里同一个词的多次增删先合并成一个净增量，交给后端一次 merge。

### 第四步：一次批量提交

`batchRows` 先做一次容量预扫描，分别统计三类行的条数、键字节与值字节，再加上 merge 的键值开销，算出 `totBytes` 与 `NumSets`/`NumDeletes`/`NumMerges`，调 `writer.NewBatchEx(KVBatchOptions{...})` 一次申请足够大的共用缓冲 `buf`。然后逐条把行编码进去：`row.KeyTo(buf)` 写键、`row.ValueTo(buf[keySize:])` 写值，add/update 走 `wb.Set`，delete 走 `wb.Delete`，词典增量走 `wb.Merge`。编码全部落在这块复用缓冲上，`rowBuffer` 由 `rowBufferPool` 池化，`defer wb.Close()` 保证归还。最后 `writer.ExecuteBatch(wb)` 一次提交。这一步把「几十次乃至上千次 KV 写」压成「一次批量提交」——每行很短但行很多，若逐条开事务，日志与提交开销会把倒排写拖垮；批提交是把行式倒排做得可用的关键。

### 第五步：boltdb 后端如何落实批

boltdb 的 `Writer.NewBatchEx` 返回一个 `store.NewEmulatedBatch(mo)` 与一块 `make([]byte, TotalBytes)` 的缓冲。`EmulatedBatch` 把 Set/Delete 收进 `Ops` 切片、把 Merge 收进按 key 聚合的 `Merger.Merges`。`ExecuteBatch` 断言批类型是 `*store.EmulatedBatch`（不是就返回 `wrong type of batch`），开一个 `bolt.Tx(true)` 写事务，`defer` 里按 err 决定 Commit 还是 Rollback。它先遍历 `Merger.Merges`：对每个键 `bucket.Get` 旧值，调索引注入的 `mo.FullMerge` 算出新值（词典计数在这里完成 ±N 并做下溢钳位），再 `bucket.Put` 写回；随后遍历 `Ops`，值非 nil 走 `bucket.Put`、nil 走 `bucket.Delete`。`bucket.FillPercent` 用建索引时的配置值，影响 B+tree 页分裂阈值。因为 bolt 没有原生 merge 算子，整个增量合并被展开成事务内的读改写，但仍在同一个写事务里，原子性不打折。moss 后端则走原生 merge 路径，不读旧值——索引层不关心这条差别，这正是 KV 可插拔的价值。

### 第六步：读词项的两段式

`newUpsideDownCouchTermFieldReader` 先用 `dictionaryRowKeyTo` 拼出词典键做一次 `Get`；取不到就返回一个 `count=0`、`iterator` 为 nil 的空 reader（`tfrNext` 指向预分配的 `tfrPrealloc`，`Next` 直接返回 nil），不建迭代器。取到就用 `dictionaryRowParseV` 解出 `count`，再用 `termFrequencyRowKeyTo(field, term, nil)` 造出只到 `0xff` 分隔符的前缀键，调 `kvreader.PrefixIterator` 拿到有序迭代器。这就是「精确查词是两次 KV 操作」：一次定位词典行拿 posting 长度，一次建前缀迭代拿 posting 本身。`Next` 有个巧妙的初始化约定：`tfrNext` 为 nil 时只把它设成 `&tfrPrealloc`、不调 `iterator.Next()`，直接取 `Current()`——否则会跳过第一条；之后每次才先推进再取。取到后用 `parseKDoc` 从键尾切出 DocId、`parseV` 解析 freq/norm/vectors，填进 `index.TermFieldDoc` 的 `ID`/`Freq`/`Norm`/`Vectors`。`preAlloced` 参数让调用方复用结果对象，省掉每条 posting 一次分配——读取热路径的零分配优化与写入侧的缓冲池是同一思路。

### 第七步：Advance 的 Seek 对齐

`Advance(docID)` 不做线性扫描。它用 `InitTermFrequencyRow` 造一个临时行，把目标 DocId 编成完整键 `t|field|term|0xff|docID`，`KeyAppendTo` 复用调用方的 `keyBuf`（容量不够才重新分配），然后 `iterator.Seek(keyBuf)`。由于 posting 按 DocId 字节序递增，Seek 一次就跳到第一个不小于目标的文档，取 `Current()` 解析返回。`ConjunctionSearcher` 的 leapfrog 求交就是靠多个 `TermSearcher` 各自 `Advance` 到当前最大 DocId 来对齐——行式倒排的有序键空间让这个算法不需要额外的排序步骤，对齐成本接近对数级。`Count()` 直接返回构造期解析的词典计数，打分器算 IDF 时不必扫一遍 posting。

### 第八步：字典遍历与字段字典

`FieldDictPrefix` 与 `FieldDictRange` 构造 `UpsideDownCouchFieldDict`，它内部同样靠前缀迭代器扫 `d` 行：`Next` 用 `parseDictionaryK`/`parseDictionaryV` 把键值解成 `DictEntry{Term, Count}`，`Cardinality` 返回字段的词项数。因为词典键是 `d|field|term`，同字段的词在键空间里连续，范围与前缀查询都退化成迭代边界的设定。自动补全、模糊查询与前缀查询最初就从这里拿到候选词集合，再交给各自的 searcher 精确匹配。词典行和词频行共享 `0xff` 分隔符与字段号定长编码的约定——`parseK` 用 `bytes.IndexByte(key[3:], ByteSeparator)` 找 term 的边界，两侧编码函数必须严格对称，否则解析出的 term 会错位。

### 第九步：删除路径复用同一套对账

`Delete(id)` 先查 backindex，取不到就直接记一次删除计数返回，不碰 KV。取到就造一份「只含 `BackIndexRow` 删除」的操作：`AllTermKeys()`/`AllStoredKeys()` 把账本里列的所有 term 键与 stored 键转成 `deleteRows`，并把 `BackIndexRow` 自身也加入删除。词典计数通过 `dictionaryTermDecr` 各减 1（合并进 `dictionaryDeltas`）。删除与更新复用同一个 `batchRows` 提交通道，唯一的不一致来源是并发写——`udc.writeMutex` 把整个「读 backindex → 对账 → 提交」串成临界区，保证同一文档不会被两个写者交错更新。值得注意的是删除从不重写其他文档的行：一篇文档被删，只动它自己 backindex 列出的键，其余文档的 posting 原封不动。

### 第十步：值编码的可逆性

`ValueTo` 用 `binary.PutUvarint` 写 freq，把 `norm` 经 `math.Float32bits` 转成 uint32 再写成一个 uvarint，然后对每个 `TermVector` 依次写 field、pos、start、end、arrayPositions 长度与每个位置。`ValueSize` 按最坏情况预留（`binary.MaxVarintLen64 × 4` 加位置数组），让调用方一次分配就够。读侧 `parseV` 用 `binary.Uvarint` 逆向读回，norm 用 `math.Float32frombits` 还原。编码完全可逆，且把接近 0 的小 norm 压到 1 字节——这是为高维 posting 省空间的刻意选择。任何一侧改动编码顺序，都会让另一侧解析出错，所以 row.go 里 `ValueTo` 与 `parseV` 必须成对维护。

### 第十一步：版本门禁放在读之前

`Open()` 在构造完 KVStore 后第一件事就是开 reader 读 `VersionKey`，取到值 (`v`) 就 `loadSchema` 并 `countDocs`，取不到就当新索引写初始行（版本行、字段行等）。若版本不等于 `Version`（当前 7），返回 `IncompatibleVersion`，读写全部拒绝。这个门禁发生在任何倒排解析之前——避免用老格式的行结构去解析新数据。它把兼容成本压到零，代价是老索引无法原地升级，必须重建。

### 第十二步：字段号的分配与复用

每行键里的字段号不是业务字段名本身，而是 `uint16` 的内部编号，由 `FieldCache` 分配。`FieldCache.FieldNamed(field, createIfMissing)` 先查 `map[string]uint16`，命中就返回；未命中且允许创建时，从一个 `next` 计数器取号并缓存，同时把反向映射写进 `FieldIndexed(index)` 供读取时还原字段名。字段号随 `FieldRow` 持久化到 KV——`NewFieldRow(index, name)` 造出的键是 `f`+字段号、值是字段名加 `0xff` 分隔符，`loadSchema` 时把它们读回缓存。这个间接层让每行键只需 2 字节表示字段，代价是字段号与具体索引绑定：换一个索引要重新分配，字段名相同也未必是同一个号。对倒排键空间来说这是必要的压缩——若把字段名原样塞进每行键，短词 posting 的键会比值还长。

### 第十三步：文档计数与统计口径

`Open()` 读到版本行后会调 `countDocs(kvreader)` 遍历 backindex 行数，得到 `docCount` 供搜索侧做 IDF 与结果统计。每篇文档恰好一条 `b` 行，因此 backindex 行数就是文档数——这也是为什么 backindex 既是删除账本又是计数来源，一份数据两用。写入统计（updates/deletes/errors/indexTime）用 `atomic` 累加，避免锁竞争；读统计（termSearchersStarted/Finished）也在 reader 构造与关闭时原子递增。这些计数器不参与正确性，只供 `StatsMap` 暴露给运维——与词典计数那种「漂移就排序失真」的关键数字不同，它们是纯诊断数据。

### 第十四步：编码与解析的对称约束

整个行式编码能成立，靠的是每对编码/解析函数严格对称：`termFrequencyRowKeyTo` 对 `parseK`、`ValueTo` 对 `parseV`、`dictionaryRowKeyTo` 对 `parseDictionaryK`、`NewStoredRowK` 对 `StoredRow.KeyTo`。对称性一旦破坏，读出来的 term、DocId 或计数就会错位，而且往往不报错——解析出的字符串仍合法，只是内容错了，查询静默漏命中。这也是为什么 `row.go` 把编码与解析放在同一文件、相邻位置维护：`row_test.go` 的 `TestRows` 用一批已知的键值字节直接锁住这套对称关系，任一侧改动都会让测试失败。对读者来说，理解这页最实用的两点是：键里 `0xff` 之后全是 DocId（或词典行里 `0xff` 之后全是 term），以及值里 freq 与 norm 都是 varint——这两条约定解释了为什么前缀迭代能直接得到 posting，也解释了为什么同一词的多篇文档能按 DocId 自然有序。

<figure class="wiki-viz" data-viz="bleve-upside-merge-machine" data-kind="step-machine" data-title="一次文档更新穿过 mergeOldAndNew 的行集对账：读旧 backindex、分三组、一次提交"></figure>

## 一次操作里数据怎么变

以字段 0 的 `beer` 为例。文档 `catz` 首次写入含 `beer` 两次：写一条 `t|0000|beer|0xff|catz`（freq=2）、一条 `d|0000|beer`（count=1）、一条 `b|catz`（词项清单含 beer）。

| 步骤 | KV 变化 | 说明 |
|---|---|---|
| 首次写入 | Set t 行、Set d 行(count=1)、Set b 行 | backindex 为空，全进 addRows |
| 再写文档 `budweiser` 含 beer | Set t 行、Merge d +1(count=2)、Set b 行 | 另一篇文档，词典计数增量 |
| 重写 `catz` 且不再含 beer | Delete `t|...|catz`、Merge d −1(count=1)、Update b 行 | 旧键命中 backindex 但不在新行集，进 deleteRows |
| 重写 `catz` 且 beer 出现三次 | Update `t|...|catz`(freq=3)、d 不变、Update b 行 | 键相同进 updateRows，posting 长度不变 |

注意第三、四行的差别：删除词导致 `deleteRows` 与词典 −1；仅改词频走 `updateRows`，词典计数完全不动。这正是「行式倒排把 posting 编码进键空间」的直接结果。

<figure class="wiki-viz" data-viz="bleve-upside-lookup-flow" data-kind="flow-chart" data-title="精确查词的两次 KV 操作分支：词典行缺失直接返回空，命中才建前缀迭代器"></figure>

### 有序键空间带来的三个好处

其一，`Next` 不用排序——前缀迭代天然按 DocId 升序。其二，`Advance` 用 `Seek` 跳转，合取查询的对齐成本是对数级而非线性。其三，范围/前缀查询（词项自动补全）与全文 posting 共用同一个 KV 迭代器抽象，不需要为两种用途维护两套索引结构。

### 从词典计数到 IDF 打分

`Count()` 返回的词典计数直接进入打分器。`TermQueryScorer.computeIDF` 用 totalDocCount 与词典计数算逆文档频率：某词出现在越少文档里，IDF 越高、区分度越大。这意味着 `d` 行的计数是检索相关性的输入，不只是诊断信息——如果这个计数因 bug 漂移，排序结果会整体失真。`batchRows` 用 merge 增量而不是覆盖绝对值，正是为了保证这个数在并发写下始终精确：每个 add/delete 对应一次 ±1，累加起来必然等于实际 posting 行数。读路径不重数 posting 也基于同一个信任——写侧把计数当契约维护，读侧直接采信。

### 词典行的并发增量

若两个写者同时给同一个词加文档，各自算出的 +1 operand 通过 `wb.Merge` 提交。在 moss 这类支持 merge 算子的后端，`PartialMerge` 可把多个 +1 先合成 +N 再落盘；在 boltdb，`ExecuteBatch` 的写事务串行化了读改写。索引层只表达「加一」或「减一」的意图，不表达「把计数设成几」，这是避免写冲突的关键——增量可交换，绝对值不可。

<figure class="wiki-viz" data-viz="bleve-upside-dict-diff" data-kind="state-diff" data-title="同一 term 词典行在增删前后的字节：计数由 merge 算子加减，键字节不变"></figure>

### 版本行的硬门禁

打开索引时读 `v` 键，版本不等于 7 就返回 `IncompatibleVersion`。这个检查发生在任何读写之前，且写死在 `NewUpsideDownCouch` 的打开路径里。与 scorch 的「段类型 + 段版本两级注册表」相比，这条门禁把兼容成本降为零，代价是老索引无法原地升级——运维必须重建。这是同一项目里两代索引对「格式兼容」给出的两种相反答案。

## 关键取舍

### 取舍一：posting 编码进键空间而非值

一行一个 `(term, doc)` 让写操作变成「加一行」而非「读长列表—改—写回」，KV 后端不需要支持追加。代价是 posting 跨多行，读时要迭代；以及 DocId 必须可比较且有序——Bleve 用内部递增编号满足这一点。

### 取舍二：backindex 换 O(1) 删除

额外存一份「这篇文档有哪些行」的清单，让删除/更新不必扫全表。代价是每篇文档多一条 protobuf 行，写放大一次；对一个「更新不频繁、查询密集」的负载这是划算的。

### 取舍三：词典计数走 merge 而非读改写

`dictionaryDeltas` 把一批写压缩成每词一个 ±N 增量，交给后端 merge 算子。支持 merge 的后端能省掉读，不支持的后端仍正确但退化成事务内读改写。索引层用「表达增量」换来了跨后端的正确性一致。

### 取舍四：硬版本号而非并存格式

`Version=7` 不等即拒绝，省掉兼容代码；代价是索引不可原地迁移。选择这条是因为 upsidedown 定位为老后端，新写入已转向 scorch，重建老索引是可接受的运维路径。

## 边界与常见误解

**误解一：以为一行 term 里装了完整 DocId 列表。** 不是；一行只有一个 `(term, doc)`，完整 posting 靠前缀迭代多行拼出。

**误解二：以为写入就是把新 DocId 合并进旧行。** 不是；`mergeOldAndNew` 对账的是行集合，同一 `(term, doc)` 键重复出现走 update（覆盖值），不产生重复 DocId。

**误解三：以为词典计数是扫描 posting 得到的。** 不是；`d` 行的 varint count 直接由写入/删除的 ±1 增量维护，读路径直接拿来算 IDF。

**误解四：以为 norm 以浮点字节原样存储。** 不是；先 `math.Float32bits` 转 uint32 再 varint 编码，读时 `Float32frombits` 还原。

**误解五：以为 update 会改动词典计数。** 不会；同一文档仍含该词，posting 长度不变，`batchRows` 只把 add/delete 计入 `dictionaryDeltas`。

**误解六：以为 `0xff` 分隔的是所有字段。** 它只分隔变长字段（词项/DocId/字段名）；字段号是定长 2 字节小端，不需要分隔符。

**误解七：以为 boltdb 后端原生支持 merge 算子。** 不支持；`ExecuteBatch` 在写事务里展开成读改写，原子性由事务保证。

**误解八：以为 `Next` 第一次就调 `iterator.Next()`。** 恰恰相反；`tfrNext` 为 nil 时只设标志、直接取 `Current()`，否则会跳过第一条。

**误解九：以为 `Advance` 靠线性扫描对齐。** 它用完整键 `Seek`，前缀有序让它一次跳到目标 DocId。

**误解十：以为删除会重写整篇文档的其他行。** 不会；只删 backindex 列出的 term/stored 键并减词典计数，其余文档互不影响。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `index/upsidedown/row.go` | `ParseFromKeyValue` | 按首字节分派七种行 |
| `index/upsidedown/row.go` | `termFrequencyRowKeyTo` | `t|field|term|0xff|doc` 键编码 |
| `index/upsidedown/row.go` | `ValueTo` | freq/norm/vectors 的值编码 |
| `index/upsidedown/row.go` | `AllTermKeys` | 从 backindex 还原旧 term 键集合 |
| `index/upsidedown/upsidedown.go` | `mergeOldAndNew` | add/update/delete 三组行对账 |
| `index/upsidedown/upsidedown.go` | `batchRows` | 字典增量推导与一次批量提交 |
| `index/upsidedown/row_merge.go` | `FullMerge` | 词典计数的 ±N 增量合并 |
| `index/upsidedown/reader.go` | `newUpsideDownCouchTermFieldReader` | 词典 Get + 前缀迭代的两次查找 |
| `index/upsidedown/reader.go` | `Advance` | 用完整键 Seek 对齐 DocId |

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`row.go`、`upsidedown.go`、`reader.go` 的全部符号出处。
- [Bleve 架构说明](https://blevesearch.com/docs/Architecture/)：两代索引后端（upsidedown 与 scorch）的定位差异。
- [bbolt 事务文档](https://pkg.go.dev/go.etcd.io/bbolt)：`ExecuteBatch` 依赖的写事务与 bucket Put/Delete 语义。
- [LevelDB Merge Operator](https://github.com/google/leveldb/blob/main/doc/impl.md)：`upsideDownMerge` 借鉴的增量合并思路。
- [Bleve 索引格式演进](https://github.com/blevesearch/bleve/issues/1423)：upsidedown 向 scorch 迁移的设计讨论。

## 与主核 / AI 的关系

主核（`engine/db/`）的索引页与 WAL 同层、按页组织；UpsideDownCouch 把索引彻底摊平成 KV 行，把「结构化」从内存挪到键空间编码。五条工程启示：

1. **把列表编码进键空间是一种可行的索引设计。** 没有追加原语时，一行一个元素 + 有序前缀迭代，比在值里维护变长列表更简单，也天然获得有序性。给 agent 设计可检索记忆时，若底层只有 KV，这是首选形态。
2. **反向清单是更新效率的通行证。** backindex 用一份额外数据换取 O(1) 的删除定位；任何支持更新的索引都要回答「怎么知道旧值在哪」，回避这个问题就会退化成全表扫描。
3. **增量可交换，绝对值不可。** 词典计数用 ±1 merge 而非写绝对值，让并发写与多后端实现都能正确。这类「表达操作而非结果」的接口在多写者场景里更稳。
4. **硬版本门禁与并存格式各有适用域。** 老后端用单版本号硬拒绝，新后端用段格式注册表并存；选型取决于索引是否可重建，而不是哪个更先进。
5. **有序性要由编码保证，不能靠读时排序。** DocId 编在键尾、字段号用定长小端，才让 `Next`/`Advance` 零排序成本。给 agent 做向量与文本的混合检索时，倒排侧的对齐效率同样取决于这个编码细节。
