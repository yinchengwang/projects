---
project: weaviate
feature: bm25-term-frequency-saturation
title: BM25搜索：词频饱和与长度归一
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/inverted/terms/terms.go
    symbols: [DocPointerWithScore, FromKeyVal, Idf, Term, NewTerm, Score, SetIdf, CurrentBlockImpact]
  - path: adapters/repos/db/inverted/bm25_searcher.go
    symbols: [BM25F, queryStats, generateQueryTermsAndStats, createTerm, GetPropertyLengthTracker]
  - path: adapters/repos/db/inverted/config.go
    symbols: [validateBM25Config, BM25Config]
  - path: usecases/config/config_handler.go
    symbols: [DefaultBM25k1, DefaultBM25b]
  - path: adapters/repos/db/lsmkv/segment_blockmax.go
    symbols: [computeCurrentBlockImpact, BlockEntry]
---

# BM25搜索：词频饱和与长度归一

## 先讲个场景

你在 Weaviate 里搜「向量数据库」，有两篇文档都可能命中：一篇短文里这个词各出现一次，另一篇长文里同一个词反复出现了二十次。直觉上，词出现得越多应该越相关，但如果一篇几百页的手册把「向量数据库」重复二十次就排到短文前面，搜索结果会被刷词的文档淹没。BM25 用两个机制解决这件事：**词频饱和**让词的第 2 次、第 20 次出现带来的边际收益越来越小，最终趋近一个上限；**长度归一**则对明显长于集合平均长度的文档打折，抵消长文档天然更容易积攒词频的优势。

Weaviate 的实现把这两个机制压进一个极短的公式里，落在 `terms/terms.go` 的 `Term.Score`：`tf = freq / (freq + k1*(1 - b + b*propLength/averagePropLength))`。`freq` 是词在文档里的出现次数，`propLength` 是该文档这个属性的长度，`averagePropLength` 是集合平均属性长度，`k1` 与 `b` 是两个可调参数。最终分数再乘上逆文档频率 `idf` 与属性 boost。这一页从这条公式出发，讲清楚每个量从哪来、饱和与归一分别由哪项控制、参数怎么校验、以及它与 WAND 上界剪枝如何共用同一套打分逻辑。

<figure class="wiki-viz" data-viz="weaviate-bm25-tf-saturation-curve" data-kind="curve-plot" data-title="词频增加时BM25词频项趋于饱和的曲线"></figure>

## 一句话职责

`Term.Score(averagePropLength, additionalExplanations)` 用 `tf = freq/(freq + k1*(1-b+b*propLength/averagePropLength))` 算词频饱和与长度归一的乘积项，乘上 `idf` 与 `propertyBoost` 得到单文档单词得分；`k1` 控制饱和速度、`b` 控制长度归一强度，`averagePropLength` 由 `generateQueryTermsAndStats` 从属性长度统计器取各属性均值得出。

## 机制是什么

### 它解决什么

**第一，词频饱和防止刷词。** 公式的分母里 `freq + k1*(...)` 随 `freq` 一起增长，当 `freq` 很大时 `tf` 趋近 1，再多的重复也不会让分数无限上涨。`k1` 决定趋近速度：`k1` 越小饱和越快，词频刚过几次就接近上限；`k1` 越大则词频的话语权保留得越久。默认 `k1 = 1.2`。

**第二，长度归一抵消长文档优势。** 括号里的 `1 - b + b*propLength/averagePropLength` 是关键：文档长度等于平均值时这一项等于 1，回到标准饱和公式；文档比平均长时该项大于 1，分母变大、`tf` 变小，长文档被压分；比平均短则相反。`b` 控制归一强度：默认 `b = 0.75`，即长度对打分有明显但不完全的影响；`b = 0` 时完全不归一，`b = 1` 时完全按长度线性归一。

**第三，逆文档频率区分词的稀有度。** `terms.Idf(n, N)` 用 `log(1 + (N-n+0.5)/(n+0.5))` 计算，其中 `n` 是命中该词的文档数、`N` 是集合文档总数。罕见的词 `n` 小，idf 大；常见的词 idf 小。源码特别做了保护：若 `N < n`（近似的 N 被低估），先把 `N` 钳到 `n`，否则会得到负 idf，腐蚀分数与 WAND 的剪枝上界。

### 它不解决什么

- **不做语义匹配。** BM25 是纯词法打分，词形不同就命中不了；语义召回由向量近邻那条路负责。
- **不内联算 idf。** `Term.Score` 只读预先 `SetIdf` 进去的 `idf`，idf 由 `createTerm` 或块路径的全局归并算好。
- **不直接读原始文档长度。** 它读的是倒排帖子对里存的 `PropLength`（写入时算好的属性长度），集合均值和来自属性长度跟踪器。
- **不负责排序取 Top-k。** `Score` 只算单文档单词分，跨词相加与堆排序由 WAND/BlockMax 循环完成。

### 上下游是谁

- **配置侧**：`validateBM25Config` 校验 `k1 >= 0`、`b ∈ [0,1]`；默认常量在 `usecases/config/config_handler.go`。
- **统计侧**：`generateQueryTermsAndStats` 从 `propLenTracker.PropertyMean` 取各属性均值，算出 `averagePropLength`，同时给出文档总数 `N`。
- **打分侧**：`createTerm` 把 idf 与 property boost 设进 `Term`，WAND 或 BlockMax 循环逐 pivot 调 `Score`。
- **解释侧**：`additionalExplanations` 为真时，`Score` 连同 `DocPointerWithScore`（含 frequency 与 propLength）一起返回，写进对象的 `BM25F_<term>_frequency` / `_propLength` 附加字段。

## 数据结构长什么样

### `DocPointerWithScore`：帖子里的频率与长度

`terms.go` 的 `DocPointerWithScore` 只有三个字段：`Id uint64`（文档编号）、`Frequency float32`（词频）、`PropLength float32`（该属性长度）。注释明确：`Frequency == 0` 表示墓碑。`FromKeyVal` 从倒排 MapList 的 key/value 字节里解出字段，其中 `Frequency = Float32frombits(value[:4]) * boost`——属性 boost 在解码时就已经乘进词频，所以打分公式里的 `freq` 已经是加权后的频率。`FromBytesInverted` 长度恰好为 8 时判为墓碑。

这条帖子结构是饱和与归一的输入载体：每个命中文档都带着自己的词频与属性长度，打分时不需要再回读对象。

### 帖子在倒排桶里的 16 字节布局

写入侧 `shard_write_inverted_lsm.go` 的 `pairPropertyWithFrequency` 把一条帖子编码成 16 字节的小端/大端混合布局：前 8 字节是 `searchableDocID(docID)`（大端 uint64）作 MapPair 的 Key，中间 4 字节是频率（小端 float32），最后 4 字节是属性长度（小端 float32）作 Value。`addToPropertyMapBucket` 按桶策略分派：`StrategyInverted` 直接调 `InvertedSet(key, docID, tf, propLen)`，其余走 `MapSet(key, pair)`。读取侧 `FromKeyVal` 先校验 key 恰好 8 字节，再用 `BigEndian.Uint64(key)` 取 docID、`LittleEndian.Uint32(value[:4])` 取频率、`value[4:]` 取属性长度，并在解码时把频率乘上传入的 boost。

这里有个值得注意的细节：tombstone 帖子的 value 长度不足 8 字节（issue 4125），`FromKeyVal` 遇到 `isTombstone || len(value) < 8` 就直接返回，让频率与属性长度保持零值——零频率既是「墓碑标记」，也确保这条帖子在打分时贡献为零。解码器把「数据缺失」与「语义为零」统一到一个哨兵上，省掉单独的删除状态字段。

### idf 与 boost 放在哪

`Term` 的 `idf` 字段由 `SetIdf` 单独写入，打分时直接读；`propertyBoost` 在 `NewTerm` 时存成 float64，同样在打分末尾相乘。属性 boost 还有一条更早的路径：写帖子时 `FromKeyVal` 已经把传入的 boost 乘进 `Frequency`。这意味着 boost 可能在不同时机被应用两次——`createTerm` 调用 `DocPointerWithScoreList(ctx, key, propertyBoosts[propName])` 时传入的 boost 正是为了统一这一层，而 `Score` 末尾再乘的 `propertyBoost` 是词项级权重。读代码时要分清「帖子解码期的 boost」与「词项打分期的 boost」是两个来源，别把它们当成同一个量重复计算。

### `BM25Config` 从哪里进入打分

`schema.BM25Config` 只含 `K1` 与 `B` 两个可配量，由 `NewTerm` 原样存进 `Term.config`。建集合时 `config.go` 的 `validateBM25Config` 校验边界，缺省值由 `usecases/config/config_handler.go` 的常量填 1.2 / 0.75。查询期 `Term.Score` 只读这两个字段，不回查 schema——所以配置一旦在查询开始时定下，整次查询的饱和与归一语义稳定，不会因为中途改配置而前后不一致。

### `Term` 与 `BM25Config`

`Term` 持有一个 `schema.BM25Config`（含 `K1` 与 `B`）、`idf`、`propertyBoost`，以及当前 pivot 位置 `posPointer`/`idPointer`。`NewTerm` 把 `propertyBoost`（float32）转成 float64 存好。`SetIdf` 只写一个字段——idf 的计算完全在 `Term` 之外。`CurrentBlockImpact()` 在无块元数据时返回 `idf * propertyBoost`（假设 tf≤1），供 BlockMax 上界用。

### `queryStats`：打分需要的集合级量

`generateQueryTermsAndStats` 产出 `queryStats`，其中 `n` 是集合文档数（BM25 的 N，取自 `Bucket.CountApproximate`，近似值可能被低估，故 Idf 做钳制）、`averagePropLength` 是平均属性长度、`allBucketsAreInverted` 决定是否可走块路径。这三个量是上一节公式里除单文档频率与长度之外的全部输入。

### 属性长度统计器

`BM25Searcher` 持有 `propLenTracker`（接口 `propLengthRetriever`）。写入时属性长度被统计进 `JsonShardMetaData`；查询时 `generateQueryTermsAndStats` 遍历涉及的属性，对每个调 `PropertyMean(property)` 拿均值。若某属性的均值为 NaN（统计器损坏，issue 6247），跳过该属性；若所有均值都无效，把 `averagePropLength` 兜底为 40.0，避免 0 或 NaN 分数。

<figure class="wiki-viz" data-viz="weaviate-bm25-length-norm-diff" data-kind="state-diff" data-title="同词频下短文档与长文档经长度归一前后的得分差异"></figure>

## 怎么实现的

### 第 1 步：配置校验设下参数边界

`validateBM25Config` 在 schema 层拦截非法参数：`K1 < 0` 报「BM25.k1 must be >= 0」，`B < 0 || B > 1` 报「BM25.b must be >= 0 and <= 1」。默认值 `DefaultBM25k1 = 1.2`、`DefaultBM25b = 0.75` 定义在 `usecases/config/config_handler.go`。配置更新 `validateBM25ConfigUpdate` 在用户未提供 Bm25 配置时沿用旧值，其余交给同一校验函数——所以建集合与改配置走的是同一套边界。

### 第 2 步：写入期把词频与长度塞进倒排帖子

文本属性写入时经 analyzer 切成词元，每个词元生成一条指向 docID 的帖子。`pairPropertyWithFrequency` 把词频与属性长度配成 `MapPair`；`DocPointerWithScore.FromKeyVal` 解码时把属性 boost 乘进 `Frequency`。于是查询期读到的每条帖子已经自带「这个词在这篇文档出现几次（加权后）」与「这篇文档这个属性多长」，打分不需要回读对象。

### 第 3 步：查询期提取词项与统计

`BM25F` 先校验查询属性都有 searchable index，再调 `generateQueryTermsAndStats`。这个函数做三件与打分直接相关的事：一是按 tokenization 把查询切成词元并记下重复 boost（`AnalyzeAndCountDuplicates`）；二是遍历属性从 `PropertyMean` 取均值，累加成 `averagePropLength` 并处理 NaN；三是算集合文档数 `N`。返回值里的 `queryStats` 就是上一节公式的统计输入。

### 第 4 步：平均属性长度的兜底逻辑

`generateQueryTermsAndStats` 只对 `meanValid` 为真（均值不是 NaN）的属性累加 propMean 与计数，最后除以有效属性数。若结果是 NaN 或 0（统计器完全损坏或集合为空），把 `averagePropLength` 设为 40.0。源码注释把这个兜底与 issue 6247 关联，说明它是为损坏数据准备的韧性措施——没有这个兜底，公式里的除法要么得 NaN，要么除零，整批查询分数都会废掉。

### 第 5 步：idf 的计算与钳制

`createTerm`（非块路径）为每个词从倒排桶取帖子列表，算命中文档数 `n`（有过滤时加上被过滤掉的命中数），再 `SetIdf(terms.Idf(n, N) * duplicateTextBoost)`。`Idf` 函数先把 N 钳到不小于 n，再算 `log(1 + (N-n+0.5)/(n+0.5))`。重复 boost 直接乘进 idf——这意味着重复词项相当于提高该词的权重，而不是多算一个独立词。块路径 `wandBlock` 则在各属性 job 并行返回后，按 tokenization 组汇总 idfCount，算全局 idf 再回填到每个 `SegmentBlockMax`，保证多属性查询的 idf 一致。

### 第 6 步：核心打分公式逐项拆解

`Term.Score` 是整个机制的落点：

```
tf = freq / (freq + k1*(1 - b + b*propLength/averagePropLength))
score = tf * idf * propertyBoost
```

拆开看：

- `freq` 来自 `pair.Frequency`，已经含属性 boost 与重复 boost 的一部分语义。
- `1 - b + b*propLength/averagePropLength` 是长度归一因子。当 `propLength == averagePropLength` 时为 1；长文档时大于 1。
- `k1 * (长度归一因子)` 构成分母的常数项。词频 `freq` 相对这个常数项越大，tf 越接近 1——这就是饱和。
- `idf` 与 `propertyBoost` 作为乘数，把稀有度与字段权重叠加到饱和后的 tf 上。

对同一个词、同一个 `k1/b`，两篇文档词频相同但长度不同：长文档的归一因子更大，分母更大，tf 更小，分数更低。这正是长度归一「罚长不罚短」的代数来源。

### 第 7 步：饱和的数学性质

把长度归一因子固定为 1（即文档长度等于平均），`tf = freq/(freq + k1)`。当 `freq = k1` 时 `tf = 0.5`；`freq = 3*k1` 时 `tf = 0.75`；`freq` 趋于无穷时 `tf` 趋于 1 但永远达不到。所以第 1 次出现贡献最大，后续出现的边际收益依次递减——这就是防刷词的数学保证。默认值 `k1 = 1.2` 意味着频率到 1.2 时饱和到一半。

### 第 8 步：长度归一的数学性质

把词频固定，看归一因子随长度的变化。`b = 0` 时因子恒为 1，长度完全不影响打分；`b = 1` 时因子就是 `propLength/averagePropLength`，分数与相对长度成反比；默认 `b = 0.75` 介于两者之间。文档长度是平均值一半时，默认因子约 `0.25 + 0.75*0.5 = 0.625`，分母更小、分数更高；是平均值两倍时因子约 `1.75`，分数明显被压。

### 第 9 步：explanation 的旁路输出

`additionalExplanations` 为真时，`Score` 的第三个返回值是 `&pair`，即那条 `DocPointerWithScore`。WAND 循环把这个指针按 `QueryTermIndex()` 放进解释数组，`getObjectsAndScores` 把 frequency 与 propLength 写进对象的 `BM25F_<term>_frequency` 与 `BM25F_<term>_propLength` 附加字段。这样调用方能看到「这个词为什么给这篇文档这个分」，是打分可解释性的最小实现。

### 第 10 步：块路径复用同一公式

BlockMax 路径没有独立的 BM25 打分公式。`computeCurrentBlockImpact` 用块头里的 `MaxImpactTf` 与 `MaxImpactPropLength` 代入同一个饱和/归一式子，算出该块任意文档的得分上界；`Score` 在真正打分时走 `SegmentBlockMax.Score`，仍然落在同一套 k1/b/长度归一的语义上。也就是说，剪枝上界与真实分数是同一公式在「块内最大值」与「具体文档」两种输入上的结果——这正是上界剪枝不丢高分文档的前提。

### 第 11 步：枚举顺序与 WAND 循环的配合

`Term.Advance`、`AdvanceAtLeast` 让 `idPointer` 沿帖子列表单调前进，耗尽时置 `math.MaxUint64`。WAND 循环按 docID 找 pivot，对每个对齐的 term 调 `Score` 累加。饱和与归一只改变单个 term 的分数大小，不改变 pivot 的推进逻辑——两件事正交：BM25 决定「分数多少」，WAND 决定「算哪些文档」。

<figure class="wiki-viz" data-viz="weaviate-bm25-k1-b-matrix" data-kind="matrix-grid" data-title="参数k1与b各自管辖饱和与长度归一的对照矩阵"></figure>

## 一次操作里数据怎么变

以一次 BM25 查询「database」、k1=1.2、b=0.75、集合平均属性长度 40 为例：

| 阶段 | 数据形态 | 关键点 |
|---|---|---|
| 配置 | `BM25Config{K1:1.2, B:0.75}` | 建集合时校验通过才落库 |
| 写入 | 帖子 `{Id, Frequency:3×boost, PropLength:20}` | 词频与长度随倒排一起写入 |
| 统计 | `N=10000`, `averagePropLength=40` | 来自属性长度统计器 |
| idf | `Idf(50, 10000) ≈ 5.28` | 钳制保护后取对数 |
| 打分 | `tf = 3/(3 + 1.2*(0.25+0.75*20/40)) = 3/(3+0.9) ≈ 0.77` | 短文档归一因子 0.625 |
| 合计 | `score = 0.77 * 5.28 * boost` | 乘 idf 与属性 boost |
| 解释 | `BM25F_database_frequency / _propLength` | 可选写回对象附加字段 |

同一 query 换成一篇长 200 词的文档（词频也是 3）：归一因子 `0.25+0.75*200/40 = 4`，`tf = 3/(3+4.8) ≈ 0.385`，只有短文档的一半——长度归一把长文档的权重压了下来。

### 一个反直觉的数字

注意「词频相同、长文档分数更低」的前提是「平均长度固定」。如果整个集合的文档都变长，`averagePropLength` 也随之上升，`propLength/averagePropLength` 的比值不变，长度归一的相对效果不变。BM25 归一的是**相对**长度，不是绝对字数——这是理解 `b` 语义的关键。

### 为什么 idf 要钳制 N

`Bucket.CountApproximate()` 返回的是近似计数，可能低估文档总数。若不钳制，`N < n` 时 `(N-n+0.5)/(n+0.5)` 为负，`log(1+负数)` 可能得 NaN 或负数，idf 变负会让 WAND 的上界（`cumScore += idf*boost`）失效，剪枝逻辑可能漏掉高分文档。`If N < n { N = n }` 一行把这个风险挡住——注释里明确写了「corrupting scores and WAND pruning bounds」。

### 一次查询里 idf 是怎么定下来的

`BM25F` 触发 `generateQueryTermsAndStats` 后，非块路径的 `createTerm` 对每个词从倒排桶取帖子列表，算出命中文档数 `n`；有过滤条件时还会把被过滤掉的命中数加回去，保证 idf 反映的是过滤前的集合统计。然后 `SetIdf(Idf(n, N) * duplicateTextBoost)` 把 idf 与重复词 boost 合成一个乘数。块路径 `wandBlock` 则按 tokenization 分组做全局归并：每个属性 job 返回自己的 idfCounts，主 goroutine 把同词的 count 求和、算平均，再 `SetIdf` 回填到每个 `SegmentBlockMax`——多属性查询里同一个词因此得到一致的 idf，不会因为属性Boost 不同而产生分裂的打分基线。

### 平均长度是怎么从统计器汇出来的

`generateQueryTermsAndStats` 不是简单地取一个全局平均，而是先遍历查询涉及的属性，对每个调 `PropertyMean(property)` 拿该属性在集合里的平均 token 长度，只累加 `meanValid` 为真的属性均值，最后除以有效属性数。这样做的原因是不同属性的长度尺度可能差很远（标题几词、正文几百词），只统计真正被查询的属性能让归一基线更贴近这次查询的语义。若某属性均值是 NaN（统计器局部损坏），跳过它而不是让整批查询分数变 NaN；若所有属性都无效，才兜底 40.0。这个两级容错把「局部坏数据」与「整体坏数据」分开处理。

### 解释字段是怎么随结果返回的

需要解释时，`Score` 把 `&pair` 作为第三个返回值交给 WAND 循环，循环按 term 的 `QueryTermIndex()` 把 frequency 与 propLength 放进解释数组。`getTopKIds` 把它连同 id、分数一起带到 `getObjectsAndScores`，后者写进对象的 `BM25F_<term>_frequency` 与 `BM25F_<term>_propLength` 附加字段。这些字段让调用方看到「这个词在这篇文档出现几次、这篇文档多长」，配合公开的 k1/b 就能复算分数——这是打分可解释性的最小实现，不依赖额外的解释服务。

## 关键取舍

**饱和强度与词频话语权。** `k1` 小则饱和快、抗刷词强，但真实的高频相关文档也被压制；`k1` 大则保留词频区分度，但长文档堆词更容易冒头。默认 1.2 是经典 BM25 的经验值。

**长度归一的强度。** `b` 大则长文档被压得狠，适合文档长度差异大的集合；`b = 0` 则完全不归一，适合长度相近的字段。默认 0.75 偏重归一。

**guard 与纯粹性。** `averagePropLength` 的 NaN/0 兜底（40.0）牺牲了一点公式纯粹性，换来损坏统计器下仍有可用分数——这是工程韧性对理论干净的让步。

**idf 在 Term 之外算。** `Score` 只读 `idf`，把文档频率统计与打分解耦，让块路径能用全局归并后的 idf 回填——代价是调用方必须记得 `SetIdf`，否则 score 为零。

## 边界与常见误解

**误解一：以为词频越高分数线性增长。** 实际是饱和曲线，freq 增大时 tf 趋近 1 但永不达到，边际收益递减。

**误解二：以为长度归一是罚绝对字数。** 它罚的是 `propLength/averagePropLength` 的相对长度；整集合同时变长时归一效果不变。

**误解三：以为 `b=0` 会禁用 BM25。** `b=0` 只关闭长度归一，词频饱和与 idf 仍在工作。

**误解四：以为 `k1` 越大越好。** `k1` 越大饱和越慢、词频话语权越大，反而更容易被刷词文档冒头。

**误解五：以为 idf 在 `Term.Score` 里现算。** `Score` 只读预先 `SetIdf` 的值；idf 由 `createTerm` 或块路径全局归并算出。

**误解六：以为 `Frequency == 0` 表示词频很低的文档。** 源码注释明确：0 表示墓碑，该帖子对应已删除文档，会被跳过。

**误解七：以为 `averagePropLength` 永远不会是 0。** 属性长度统计器损坏时会得 NaN 或 0，代码兜底为 40.0（issue 6247）。

**误解八：以为 BlockMax 用另一套打分公式。** 块头 impact 与真实 Score 都用同一个 k1/b/归一式子，只是输入分别是块最大值与具体文档值。

**误解九：以为 boost 只在打分末尾乘一次。** 帖子解码时 `FromKeyVal` 已把传入的 boost 乘进 Frequency，`Score` 末尾还乘词项级 `propertyBoost`——两者来源不同，读代码时别当成同一个量重复计算。

**误解十：以为平均长度取全局单一值。** `generateQueryTermsAndStats` 只累加本次查询涉及且均值有效的属性，再取平均；这让归一基线贴近查询语义。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `adapters/repos/db/inverted/terms/terms.go` | `Term.Score` | 词频饱和与长度归一的打分公式 |
| `adapters/repos/db/inverted/terms/terms.go` | `DocPointerWithScore` / `FromKeyVal` | 帖子里的频率、长度与墓碑标记 |
| `adapters/repos/db/inverted/terms/terms.go` | `Idf` / `SetIdf` | 逆文档频率与钳制保护 |
| `adapters/repos/db/inverted/bm25_searcher.go` | `generateQueryTermsAndStats` | 平均属性长度与集合文档数统计 |
| `adapters/repos/db/inverted/config.go` | `validateBM25Config` | k1 与 b 的取值边界 |
| `usecases/config/config_handler.go` | `DefaultBM25k1` / `DefaultBM25b` | 默认参数 1.2 / 0.75 |

## 参考

- [Weaviate 文档：BM25 配置](https://docs.weaviate.io/weaviate/config-refs/schema/inverted-index)
- [BM25 论文：Some Simple Effective Approximations to the 2-Poisson Model（Robertson 等）](https://www.researchgate.net/publication/220565324_Some_simple_effective_approximations_to_the_2-Poisson_model_for_probabilistic_weighted_retrieval)
- [Weaviate GitHub 源码仓库](https://github.com/weaviate/weaviate)

## 与主核 / AI 的关系

BM25 的词频饱和与长度归一给 AI 检索工程的第一条经验是：**用有界的单调函数把「次数」翻译成「相关性」，防止高频刷票**。任何按出现次数打分的场景（标签频次、工具调用次数、记忆提及次数）都应该问一句「第 N 次出现还应不应该等量计分」——BM25 的 `freq/(freq+k)` 是一个可直接复用的饱和骨架。

其次，长度归一的本质是「相对基线归一」而非绝对惩罚。给 agent 设计打分时，先想清楚基线是什么（这里是可查询的集合平均长度），再决定罚多狠（`b`）。第三，`idf` 的 N 钳制展示了「近似统计进入数学公式前必须做域保护」的纪律——一个低估的计数就能让对数变负、进而让整条剪枝链失效。第四，NaN/0 兜底提醒我们：理论公式落到工程里，必须为损坏的统计输入准备一个已知安全的默认值，而不是让 NaN 扩散。第五，块 impact 与真实分数共用同一公式，说明「上界剪枝能成立」的前提是剪枝判据与精算判据同源——两处各写一套公式迟早会漂移。
