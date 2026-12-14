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

`UpdateWithAnalysis` 接收文档与已算好的 `AnalysisResult`。它先开一个 KV reader 查这篇文档的 `BackIndexRow`（`backIndexRowForDoc`），拿到旧行清单；然后遍历分析结果里的每个字段，调 `indexField` 把每个 token 频率变成一条 `TermFrequencyRow`（带 fieldNorm 与可选 vectors），调 `storeField` 把需要 stored 的字段变成 `StoredRow`，同时收集新的 `BackIndexTermsEntry` 与 `BackIndexStoreEntry`。最后造一条新的 `BackIndexRow` 加入行集。整个过程的产物是「这篇文档现在应该有哪些行」的完整列表，还没有碰 KV。

### 第二步：backindex 对账

`mergeOldAndNew` 接旧 backindex 行与新行集。旧 backindex 为空（首次写入）时，全部新行进 `addRows` 直接返回。非空时，先把 `AllTermKeys()` 与 `AllStoredKeys()` 各转成 `map[string]struct{}`；再逐条检查新行：`TermFrequencyRow`/`StoredRow` 若键命中旧集合，进 `updateRows` 并从旧集合删除该键，否则进 `addRows`；其他类型行一律进 `updateRows`。循环结束后，旧集合里剩下的键就是「新文档不再有」的行，转成 `deleteRows`。对账完成，三个集合互不重叠，且覆盖旧新两态的全部差异。

### 第三步：字典增量的推导

`batchRows` 遍历 `addRows` 与 `deleteRows`（**不含 updateRows**），对每个 `TermFrequencyRow` 用 `DictionaryRowKeyTo` 造出词典键：`add` 记 +1，`delete` 记 −1，累加进 `dictionaryDeltas`。`update` 不改变某词的文档频次——同一篇文档改写前后都含这个词，posting 长度不变，所以不动词典计数。这个细节说明「更新」在行式倒排里的语义是「同一键的值被覆盖」，不是删旧加新。

### 第四步：一次批量提交

`batchRows` 先做一次容量预扫描，统计三类行的数量与键/值字节总长，算出 `totBytes` 与 `NumSets`/`NumDeletes`/`NumMerges`，调 `writer.NewBatchEx(KVBatchOptions{...})` 一次申请足够大的批缓冲。然后逐条把行编码进共用 `buf`：add/update 走 `wb.Set`，delete 走 `wb.Delete`，字典增量走 `wb.Merge`。共用缓冲区由 `rowBufferPool` 池化，`defer wb.Close()` 保证归还。这一步把「几十次 KV 写」压成「一次批量提交」，是把行式倒排做得可用的关键——每行很短，但行很多。

### 第五步：boltdb 后端如何落实批

boltdb 的 `Writer.NewBatchEx` 返回一个自己实现的 batch，把 Set/Delete/Merge 收进切片，在 `ExecuteBatch` 里开一个 `bolt.Tx` 写事务，循环调用 bucket 的 `Put`/`Delete`。因为 bolt 没有 merge 算子，`Merge` 被展开为「读旧值—解析字典计数—加上 operand—写回」，在同一写事务内完成，仍然是原子的。moss 后端则原生支持 merge 算子，走另一条更快路径。索引层不关心差别——这正是 KV 可插拔的价值。

### 第六步：读词项的两段式

`TermFieldReader` 构造期做词典 `Get` 拿 `count`；`Next` 从前缀迭代器取一条 `t` 行，先 `parseKDoc(key, term)` 从键尾切出 DocId，再 `parseV(val, includeTermVectors)` 解析标量，填进 `index.TermFieldDoc` 的 `ID`/`Freq`/`Norm`/`Vectors`。`preAlloced` 参数让调用方复用结果对象，避免每条 posting 分配一次——读取热路径上的零分配优化与写入侧的缓冲池是同一个思路。

### 第七步：Advance 的 Seek 对齐

`Advance(docID)` 用 `InitTermFrequencyRow` 造一个临时行，把目标 DocId 编成完整键尾，`KeyAppendTo` 复用 `keyBuf`，然后 `iterator.Seek(keyBuf)`。由于 posting 按 DocId 有序，Seek 一次就跳到第一个不小于目标的文档。`ConjunctionSearcher` 靠多个 term reader 的 `Advance` 互相对齐求交，行式倒排的有序键空间让 leapfrog 算法不需要额外的排序步骤。

### 第八步：字典遍历与字段字典

`FieldDict` 用 `FieldDictPrefix` 或 `FieldDictRange` 构造 `UpsideDownCouchFieldDict`，它同样靠前缀迭代器扫 `d` 行，`Next` 返回 `DictEntry{Term, Count}`。因为词典键是 `d|field|term`，同字段的词按字节序连续，范围查询与前缀查询都退化成 KV 的迭代边界。自动补全与模糊查询最初就从这里拿到候选词集合。

### 第九步：删除路径复用同一套对账

`Delete(id)` 先查 backindex，取不到就直接记一次删除计数返回；取到就造一份「只含 BackIndexRow 删除」的操作，把 backindex 里列的所有 term 键与 stored 键转成 deleteRows，并把 `BackIndexRow` 本身删掉。词典计数通过 `dictionaryTermDecr` 减 1。删除与更新共用 `batchRows` 的提交通道，不一致只可能来自并发写——`udc.writeMutex` 把整个「读 backindex → 对账 → 提交」串成临界区，保证同一文档不会交错。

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
