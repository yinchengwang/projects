---
project: weaviate
feature: prop-length-tracker
title: 属性长度统计：PropertyLengthTracker 与 BM25 长度归一
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/inverted/new_prop_length_tracker.go
    symbols: [JsonShardMetaData, ShardMetaData, TrackProperty, UnTrackProperty, PropertyMean, PropertyTally, bucketFromValue, MAX_BUCKETS]
  - path: adapters/repos/db/inverted/prop_length_tracker.go
    symbols: [PropertyLengthTracker, NewPropertyLengthTracker, valueFromBucket, BucketCount]
  - path: adapters/repos/db/shard_write_inverted_lsm.go
    symbols: [SetPropertyLengths, subtractPropLengths]
  - path: adapters/repos/db/shard_write_put.go
    symbols: [putObjectLSM, subtractPropLengths, SetPropertyLengths]
  - path: adapters/repos/db/inverted/terms/terms.go
    symbols: [Term, NewTerm, Score, DocPointerWithScore]
  - path: adapters/repos/db/inverted/bm25_searcher.go
    symbols: [BM25Searcher, GetPropertyLengthTracker, generateQueryTermsAndStats]
---

# 属性长度统计：PropertyLengthTracker 与 BM25 长度归一

## 先讲个场景

你往一个 collection 里写了两个对象。第一个对象的 `content` 属性只有一句话：`hello world`，两个词。第二个对象的 `content` 是一篇长文，几百个词，里面也包含 `hello world`。现在你用 BM25 搜 `hello`。直觉上，第一个对象里 `hello` 占了整段内容的一半，第二个对象里它只是汪洋中的一滴——第一个应该排得更靠前。

但 BM25 并不会数"占比"，它数的是词频 `tf`。两个对象的 `hello` 都只出现一次，`tf` 看起来完全一样。如果没有长度归一，它们在这一项上会得到相同的分数，长文不会因为是长文而被压低。数据库需要一个数来回答："在这个属性上，一篇'正常长度'的文本有多长？"——有了这个基准，才能把长文档的 `tf` 按比例打折。

这个基准不是查询时扫描所有对象临时算出来的。Weaviate 在**写入期**就为每个文本属性维护一个累加器：每个对象写进来，就把它的属性长度加进去；删掉一个对象，就把这个长度减回去。到查询时，`BM25Searcher` 只需从一个 JSON 文件里读出"总和"和"计数"两个数，做一次除法就得到均值。这页讲的就是这个累加器——`PropertyLengthTracker` 家族——以及它算出的均值怎样进入 BM25 打分公式。

需要先点破一个命名事实：源码里其实有**两代** tracker。老的实现叫 `PropertyLengthTracker`，是定长 4096 字节页的二进制格式；现在热路径上用的是 `JsonShardMetaData`，文件里那句注释写得很直白："This class replaces the old PropertyLengthTracker. It fixes a bug." 标题里说的"PropLengthTracker"是特性名，落到代码上要分清你读的是哪一代。

## 一句话职责

`JsonShardMetaData` 在写入期用 `TrackProperty` 累加每个文本属性的长度、用 `UnTrackProperty` 在删除时扣减，持久化到 `proplengths` 文件；查询期由 `PropertyMean` 读出均值，交给 `Term.Score` 做 BM25 的长度归一。

## 机制是什么

### 一个属性一组三个数

新 tracker 的全部状态装在一个 `ShardMetaData` 结构里，只有四个字段：`BucketedData`、`SumData`、`CountData`、`ObjectCount`。前三个都是 `map[string]...`，以属性名为键。

- `SumData[prop]`：这个属性所有存活对象长度的总和，精确的整数。
- `CountData[prop]`：参与统计的对象个数，也是精确的。
- `BucketedData[prop]`：一张 `map[int]int`，把长度按区间归到 64 个桶里，每个桶记出现次数。这是近似的分布视图。
- `ObjectCount`：分片里对象总数的增减计数。

`BucketedData` 之所以存在，是因为老格式要兼容——新 tracker 在加载旧文件时，会遍历老 tracker 的每个属性、每个桶，把桶值乘以桶内计数累加成 `SumData`，把计数累加成 `CountData`，从而完成格式迁移。文件注释说得很清楚，改桶的数量或取值会破坏兼容，所以 `-1` 桶被刻意保留下来。日常查询并不读 `BucketedData`，它只服务迁移与可能的分布诊断；BM25 要的均值来自精确的 `SumData / CountData`。

### 均值怎么算出来

`PropertyMean(propName)` 做一件事：取 `SumData[prop]` 除以 `CountData[prop]`，返回 `float32`。属性不存在或两个 map 缺键时返回 0。`PropertyTally` 是同一份数据的 Rich 版本，返回总和、计数、均值三元组，被 recount 测试与后台重建流程使用。两个方法都先加锁——`JsonShardMetaData` 内嵌了 `sync.Mutex`，所有改状态与读状态的方法都在锁内，`TrackProperty` 与 `UnTrackProperty` 天然串行，不会出现读到一半的均值。

`ObjectTally` 返回整个分片的对象计数，它由 `TrackObjects(delta)` 增减。这个计数与 BM25 的 `N`（语料库文档数）不是一回事：`BM25Searcher.generateQueryTermsAndStats` 里的 `n` 来自倒排桶计数，而 tracker 的 `ObjectCount` 更多是给备份/恢复与重建校验用的。读代码时别把两者混成一个。

### 长度从哪来

写入侧并不直接把"文本字符数"交给 tracker。`Shard.SetPropertyLengths` 遍历分析器产出的 `[]inverted.Property`，对每个 `prop` 调 `TrackProperty(prop.Name, float32(len(prop.Items)))`。注意这里喂进去的是 `len(prop.Items)`——分析后的**词元条目数**，不是原文的 rune 数。这与 f07 里说的"属性长度索引 `Property.Length` 取 rune 数"是两套口径：前者服务 BM25 长度归一，后者服务长度范围过滤。理解这一点，才能解释为什么 BM25 的均值看起来比文本"字数"小——它数的是词，不是字。

`SetPropertyLengths` 还有一道门：只有 `HasSearchableIndex` 为真、且不是 `OverlaySearchable` 的属性才会被跟踪。没开 searchable 的属性不参与 BM25，自然不需要长度统计；迁移期由 overlay 强制打开 searchable 的属性还没有真实桶，硬写统计会造成读到不存在的状态，所以也跳过。

<figure class="wiki-viz" data-viz="weaviate-proplen-state" data-kind="collection-state" data-title="长度统计器此刻维护的总和、计数与桶分布状态"></figure>

### 归一公式落在哪一列

BM25 的长度归一发生在 `Term.Score(averagePropLength, ...)`。它取当前帖子的 `Frequency` 作为 `freq`，按公式 `tf = freq / (freq + K1*(1 - B + B*propLen/averagePropLength))` 计算饱和后的词频，最后返回 `tf * idf * propertyBoost`。`propLen` 是每条倒排帖子自带的字段（分析期写入），`averagePropLength` 就是 `PropertyMean` 的结果。两个参数 `K1` 与 `B` 来自 `BM25Config`：`K1` 管词频饱和，`B` 管长度归一的力度，`B=0` 时长度项消失，`B=1` 时完全按长度比例归一。

这里有一个容易读反的细节：分子分母都含 `freq`，所以 `freq` 越大，`tf` 越接近 1——这是饱和，防止刷词；而 `propLen/averagePropLength` 越大，分母的括号越大，`tf` 越小——这就是"长文被压分"。两个效果是独立的，分别由 `K1` 与 `B` 控制，不要以为改一个参数能同时调两头。

<figure class="wiki-viz" data-viz="weaviate-proplen-curve" data-kind="curve-plot" data-title="同一词频下属性长度增长时 BM25 词频项被压低的曲线"></figure>

### 删除为什么要减回去

`subtractPropLengths` 是 `SetPropertyLengths` 的镜像：对每个属性调 `UnTrackProperty(prop.Name, float32(len(prop.Items)))`，同样跳过非 searchable 与 overlay 属性。`putObjectLSM` 在替换一个对象时，先取出 `prevProps`，写完后扣掉旧值的长度再加新值；`deleteObject` 在删除路径上只做扣减。少了这一步，均值会被历史对象抬高，存活对象的分数被系统性压低——所以"长度统计随写删双向更新"不是优化，而是正确性要求。

`UnTrackProperty` 里有个值得停一下的边界：它先查 `BucketedData[propName]` 是否存在，不存在直接返回 "property not found" 错误，不会去创建一条负值记录。这条错误会一路冒泡到写入层。相对地 `SumData` 与 `CountData` 没做下溢检查——如果调用方配对错误（减了一个从没加过的长度），计数可能变成负数，均值失去意义。这个不对称说明 tracker 依赖调用方保证"加过的才会减"，而不是自己校验每一笔。

<figure class="wiki-viz" data-viz="weaviate-proplen-delete-diff" data-kind="state-diff" data-title="删除对象前后 tracker 总和与计数的扣减对照"></figure>

## 数据结构长什么样

### ShardMetaData 的三个 map 与一个计数

```go
type ShardMetaData struct {
    BucketedData map[string]map[int]int
    SumData      map[string]int
    CountData    map[string]int
    ObjectCount  int
}
```

整个结构会被 `json.Marshal` 后写进 `proplengths` 文件。这也是"新格式 future-proof"的由来：JSON 对象加字段不会让旧版本读不了，相比之下老 tracker 的定长页格式一旦改布局就得迁移。加载时 `NewJsonShardMetaData` 先试着 `json.Unmarshal`，失败就当作老格式，走 `NewPropertyLengthTracker` 转换一遍，再把老 tracker 关掉、删掉文件——迁移是一次性的，成功后磁盘上只剩 JSON。

### 64 个长度桶的刻度

老 tracker 注释写明了桶值的公式 `4 * math.Pow(1.25, float64(bucket)-3.5)`，取值依次是 `0,1,2,3,4,5,6,8,10,13,17,21...` 一直到百万级。`bucketFromValue` 在 `value <= 5` 时直接用 `int(value)-1` 对应小值桶，超过 5 时用对数公式定位桶，封顶到 `MAX_BUCKETS`。桶值按几何级数增长，是因为文本长度分布通常长尾：短文本密集、长文本稀疏，等比刻度能用固定 64 桶覆盖从 0 到百万的跨度。注意小值段 `value=5` 落在桶 4，而 `value=6` 落到更靠后的桶——中间有一段不连续，这是公式凑出来的结果，别以为桶号等于长度。

### 内存与落盘的两种表示

`JsonShardMetaData` 自己持有一个打开的文件句柄吗？不——它只在 `path` 字段里存路径，每次 Flush 都 `writeTemp` 出一个 `path + ".tmp"`，再 `os.Rename` 覆盖目标。写临时文件再改名，是为了避免写到一半崩溃把正式文件截坏。真正的 fsync 不在普通 `Flush` 里：`Flush` 只写文件并置 `unsynced=true`，`Close` 里的 `lockFreeFlushDurably` 才做目录与文件的 fsync。这个设计把"什么时候必须持久化"交给调用方决定——批量路径每个批次 `Flush` 一次，退出或关闭分片时才 `Close` 做 durable 写。

### 老 tracker 的 4KB 页

`PropertyLengthTracker` 把每页定成 4096 字节：头部两字节记索引结束位置，接着是 `"属性名长度 + 属性名 + 桶偏移指针"` 的索引项，尾部是 64 个 float32 的桶（256 字节）。`addProperty` 从索引区向桶区"两头挤"，`canPageFit` 检查剩余空间是否放得下 `len(propName)+4+256` 字节，放不下就换下一页。页计数用 uint16，超过 16 页就报错——源码注释承认这个格式有溢出上限。后来换成 JSON tracker，正是为了摆脱这套手写指针算术。两套格式在磁盘上不共存：迁移时先读出老格式的全部属性与桶，换算成 JSON 结构写新文件，再关掉并删除老 tracker。因此升级过程中会短暂同时占用两个文件句柄，但完成后老格式文件消失，后续重启直接走 JSON 解析分支。

### dirty 与 unsynced 两个标志的分工

`JsonShardMetaData` 用两个布尔标志表达"数据到了哪一层"：`dirty` 表示内存状态与文件不一致，`unsynced` 表示文件写过了但还没 fsync。普通 `Flush` 从 dirty 走到 unsynced——写临时文件、改名、把两个标志挪到 `(false, true)`。只有 `Close` 里的 `lockFreeFlushDurably` 才把 unsynced 清成 false：它要么对刚写的临时文件 fsync 后再 rename-and-sync，要么对已写文件的路径与父目录补一次 fsync。两个标志让"逻辑持久化"与"物理落稳"分成两步，批量导入期间可以只做便宜的前一步，退出时再付一次昂贵的 fsync。这个取舍把崩溃窗口明确化了：进程硬崩时，最近一批已 Flush 未 fsync 的统计可能丢失，但不至于让文件变成半截的坏 JSON。

## 怎么实现的

### 构造与格式迁移

`NewJsonShardMetaData` 用 `defer recover` 兜住 panic：万一解析或迁移炸了，返回一个空的 tracker 而不是让分片起不来。文件不存在时创建空 tracker 并 Flush；文件存在但长度为 0 时直接报 sanity check 失败，提示用户删文件并设 `RECOUNT_PROPERTIES_AT_STARTUP`。解析失败就认为是老格式，转一遍、删掉老文件。所以"格式升级"对用户是透明的：重启时自动完成。

### 累加：TrackProperty

`TrackProperty` 加锁后把 `dirty` 置真，做三件事：`SumData[prop] += int(value)`、`CountData[prop] += 1`、在 `BucketedData[prop]` 里给 `bucketFromValue(value)` 对应的桶加一。属性第一次出现时先建内层 map。整个过程是纯内存操作，没有任何 IO——IO 被推迟到 Flush。

### 扣减：UnTrackProperty

`UnTrackProperty` 是反向操作：`SumData[prop] -= int(value)`、`CountData[prop] -= 1`、桶计数减一。它先检查属性是否存在，找不到就报错返回。与累加不同，它不处理"属性还没建但已被扣减"的情况——调用方必须保证配对。

### 查询：从均值到打分

`generateQueryTermsAndStats` 遍历查询属性，对每个调 `GetPropertyLengthTracker().PropertyMean(property)`，把结果存进 `propInfo.propMean`，并用 `meanValid` 标记它是不是 NaN。紧接着把各属性的均值累加起来除以有效个数，得到全局的 `averagePropLength`。若结果是 NaN 或 0，就回退到默认 40.0——源码注释把它标成一个 workaround，指向一个 issue：损坏的 tracker 会产生 NaN 分数。这个兜底很实用：它保证 tracker 出了问题时查询不会全变成 0 分或 NaN，代价是分数不再准确，但至少能返回结果。

### 打分：Term.Score

`Score` 用帖子自带的 `Frequency` 和 `PropLength`，配上 query 期算出的 `averagePropLength`，按 BM25 公式算出 `tf`，再乘 `idf` 与属性 boost 得到最终分。`idf` 由 `Idf` 给出，在 `createTerm` 阶段按命中文档数与总文档数算好。每条帖子的 `Frequency` 与 `PropLength` 在 `DocPointerWithScore.FromBytesInverted` 里从倒排行解出来——所以"长度"是随帖子走的，查询期不需要回读对象。

### Flush 与 Close 的分工

`Flush` 写临时文件、改名、置 unsynced；`Close` 调 `lockFreeFlushDurably`，若 dirty 就 fsync 临时文件再 rename-and-sync，若只是 unsynced 就补一次 fsync。`Drop` 则清空结构、标记 closed、删正式文件与 `.bak`。三个方法覆盖了正常写、正常关、彻底删三条路径。

### 与其他长度统计的边界

分片上还有一个独立的 `Bucket.GetAveragePropertyLength`，它从 LSM 段的 `HeaderInverted.PropertyLengthsOffset` 读段级均值，供段内 Blockmax 打分用。这和 tracker 的 `PropertyMean` 是两套统计：后者是全局 JSON 文件，前者跟着段走。写页时要分清——`BM25Searcher` 用的是 tracker，`Bucket` 的段级均值服务于另一条路径。

## 一次操作里数据怎么变

一个分片里已有两个对象：`doc1` 的 `content` 分析出 3 个词元，`doc2` 分析出 7 个。tracker 此刻 `SumData["content"]=10`、`CountData["content"]=2`、`PropertyMean("content")=5`。

1. **写入 doc3**：分析器产出 `Property{Name:"content", Items: 5条}`，`putObjectLSM` 调 `SetPropertyLengths`。
2. **累加**：`TrackProperty("content", 5)` 把 Sum 变成 15、Count 变成 3、桶里 5 那一格加一。`dirty=true`，但磁盘文件没动。
3. **Flush**：批量写路径的尾部调 `GetPropertyLengthTracker().Flush()`，把整个 `ShardMetaData` 序列化成临时文件再改名。此刻文件里 Sum=15、Count=3。
4. **查询**：`generateQueryTermsAndStats` 调 `PropertyMean("content")` 得到 5。`Term.Score` 对 `doc3` 的帖子（假设 `Frequency=1`、`PropLength=5`）算出 `tf = 1/(1+K1*(1-B+B*5/5))`。
5. **删除 doc2**：`deleteObject` 取出旧属性，`subtractPropLengths` 调 `UnTrackProperty("content", 7)`，Sum 回到 8、Count 回到 2、7 那一格减一。下一轮 Flush 把新状态落盘。
6. **再查询**：`PropertyMean` 返回 4。同一条 `doc3` 帖子的 `PropLength` 还是 5，但现在分母里的比值变成 `5/4`，`tf` 略降——因为平均长度变短了，同样长的文档相对显得更长。

这个例子暴露了一个设计取舍：均值变化会让**所有**文档的分数一起移动，而不只是被删除的那一个。这是全局归一的固有性质——基准变了，所有相对比较都会重算。好在这个重算只是查询期的一次除法，不需要重新分析任何对象。

再看一个替换对象的场景，能看清"先减后加"为什么要配对。`doc2` 的 `content` 原来是 7 个词元，现在用户把它改成 2 个词元的短句。`putObjectLSM` 在写之前先取出 `prevProps`，写完之后 `subtractPropLengths(prevProps)` 把 Sum 从 15 扣到 8、Count 从 3 扣到 2，紧接着 `SetPropertyLengths(newProps)` 再把 Sum 加回 10、Count 加回 3。如果实现里漏掉了那次扣减，Sum 会虚高到 20、Count 停在 3，均值被抬到 6.7——一个明明被改短的对象，在统计里却像变长了。这个"先减旧值再加新值"的顺序，是 tracker 与对象写入共享同一 docID 的必然结果：同一份 docID 上只有一份存活长度，tracker 只记录当前值，记历史是倒排桶里墓碑的事。

还要注意 `HasSearchableIndex` 这道门：如果 `content` 属性只开了 filterable 而没开 searchable，`SetPropertyLengths` 与 `subtractPropLengths` 都会跳过它，属性在 tracker 里根本没有条目，`PropertyMean` 返回 0。这不会让 BM25 报错——因为没开 searchable 的属性本来就不该被 BM25 搜到——但如果用户先按全文查、后来改了开关而没 reindex，就会出现"查得到词却没有长度统计"的中间态。这正是 f07 里说的 overlay 迁移要解决的问题。

## 关键取舍

**精确总量 + 近似桶。** `SumData`/`CountData` 是精确整数，保证均值正确；`BucketedData` 是近似分布，只服务迁移与诊断。文件注释称这套混合方案"fixes a bug"，同时保持与老格式兼容。代价是同一份长度被记了两遍，内存里多一张 map。

**写入期累计，查询期零扫描。** 均值在写入时算式、随 Flush 落盘，查询只做除法。这让 BM25 的打分开销与集合大小解耦。代价是写删路径都必须记得更新 tracker，漏一处（比如某条删除分支没调 `subtractPropLengths`）均值就会漂移。

**词元数口径。** tracker 记的是 `len(prop.Items)` 而不是 rune 数。这与长度范围过滤用的 `Property.Length` 不同。好处是统计口径与分析产物一致，坏处是同一属性有两个"长度"概念，读代码时必须看清楚用的是哪个。

**默认 40 的兜底。** tracker 损坏时回退到固定均值，宁可分数不准也要返回结果。可观测性的代价是：你无法从返回分数里看出它用了真实均值还是兜底值——只能靠慢查询日志或 tracker 文件本身排查。

## 边界与常见误解

**误解一：以为 `PropLengthTracker` 就是当前实现。** 当前热路径用的是 `JsonShardMetaData`；`PropertyLengthTracker` 是老格式，只在格式迁移时被加载一次。标题用的是特性名，不等于代码类名。

**误解二：以为长度是原文字符数。** 喂给 tracker 的是 `len(prop.Items)`，即分析后的词元条目数。文本 rune 数走的是另一条长度索引，两者服务不同查询。

**误解三：以为均值来自倒排段。** `BM25Searcher` 用的是 tracker 的 `PropertyMean`，不是 `Bucket.GetAveragePropertyLength`。后者是段级的另一套统计。

**误解四：以为 `Flush` 就 fsync 了。** 普通 `Flush` 只写临时文件并改名，真正的 fsync 在 `Close` 里。批量中途崩溃最多丢未 Flush 的统计，但已 Flush 的也可能还没落稳。

**误解五：以为 `UnTrackProperty` 会拒绝负值。** 它只检查属性是否存在，不检查被扣的桶是否存在、`SumData` 会不会变负。配对正确性是调用方的责任。

**误解六：以为 BM25 的 `N` 来自 tracker 的 `ObjectCount`。** `generateQueryTermsAndStats` 里的 `n` 来自倒排桶统计；tracker 的 `ObjectCount` 是分片级对象增减计数，用于备份与重建校验。

**误解七：以为均值兜底 40 是 BM25 的推荐默认值。** 40 只是 tracker 损坏（`PropertyMean` 返回 NaN 或 0）时的 workaround，源码注释直接指向一个已知 issue。它是"保底可用"而非"最优参数"，正常运行时均值应该来自真实统计。

**误解八：以为每个属性一个均值就够了。** `generateQueryTermsAndStats` 对每个查询属性各取 `PropertyMean`，汇总成全局 `averagePropLength` 后再打分。这意味着多属性 BM25 查询用的是所有属性均值的平均，而不是各自独立归一——查 `title^2 content` 时两个属性共享同一个基准。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/inverted/new_prop_length_tracker.go` | `JsonShardMetaData` / `ShardMetaData` | 当前 tracker 的状态容器 |
| `adapters/repos/db/inverted/new_prop_length_tracker.go` | `TrackProperty` / `UnTrackProperty` | 写删双向更新 |
| `adapters/repos/db/inverted/new_prop_length_tracker.go` | `PropertyMean` / `PropertyTally` | 查询期读均值与总量 |
| `adapters/repos/db/inverted/prop_length_tracker.go` | `PropertyLengthTracker` / `BucketCount` | 老格式与迁移读取 |
| `adapters/repos/db/shard_write_inverted_lsm.go` | `SetPropertyLengths` / `subtractPropLengths` | 分片侧的加/减封装 |
| `adapters/repos/db/inverted/terms/terms.go` | `Term.Score` / `DocPointerWithScore` | 长度归一进入 BM25 打分 |
| `adapters/repos/db/inverted/bm25_searcher.go` | `generateQueryTermsAndStats` | 汇总各属性均值并兜底 |

## 参考

- [Weaviate 文档：BM25](https://docs.weaviate.io/weaviate/concepts/search/bm25)：词频饱和与长度归一的官方说明。
- [Weaviate 源码仓库](https://github.com/weaviate/weaviate)：`adapters/repos/db/inverted/new_prop_length_tracker.go` 与 `terms/terms.go` 下的实现。
- [Okapi BM25 原理](https://en.wikipedia.org/wiki/Okapi_BM25)：`k1` 与 `b` 两个参数的标准定义。

## 与主核 / AI 的关系

长度统计是"写入期把查询期要用的统计量算好"的典型。对 AI 工程有三条启示。

其一，**统计口径要在写入时固定**。tracker 记的是词元数而不是字数，这个选择一旦落盘就影响所有历史数据；想改口径就得重算整个语料库。给检索系统设计特征时，先定死口径再写，比事后补迁移便宜得多。

其二，**全局基准变化的副作用要意识到**。均值一变，所有文档的 BM25 分数都会移动。用向量库做 RAG 时，如果混合检索的关键词 leg 分数在增删文档后整体漂移，根因可能就在这里——不是索引坏了，而是归一基准变了。

其三，**损坏兜底要有可观测出口**。tracker 用默认 40 兜住 NaN，保住了可用性，但分数失真不可见。生产系统里，任何"静默回退到默认值"的逻辑都应该配一条日志或指标，否则调排序质量的人根本不知道自己在拿兜底值做判断。
