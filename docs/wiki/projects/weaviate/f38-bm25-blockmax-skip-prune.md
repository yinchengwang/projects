---
project: weaviate
feature: bm25-blockmax-skip-prune
title: BM25块搜索：Blockmax剪枝与跳块打分
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/lsmkv/segment_blockmax.go
    symbols: [SegmentBlockMax, computeCurrentBlockImpact, decodeBlock, AdvanceAtLeastShallow, AdvanceAtLeast, Score, currentBlockImpact, currentBlockMaxId, exhaust]
  - path: adapters/repos/db/lsmkv/search_segment.go
    symbols: [DoBlockMaxWand, ShouldEnqueue, sortByID, reinsertRight, needFullSort]
  - path: adapters/repos/db/inverted/terms/terms_block.go
    symbols: [BLOCK_SIZE, ENCODE_AS_FULL_BYTES, BlockEntry, DecodeBlockEntryInto, BlockData]
  - path: adapters/repos/db/lsmkv/bucket.go
    symbols: [CreateDiskTerm, createDiskTermFromCV]
  - path: adapters/repos/db/inverted/bm25_searcher_block.go
    symbols: [wandBlock, createBlockTerm, allBucketsAreInverted, combineResults]
  - path: adapters/repos/db/priorityqueue/queue.go
    symbols: [NewMinWithId, ShouldEnqueue, InsertAndPop]
---

# BM25块搜索：Blockmax剪枝与跳块打分

## 先讲个场景

一次 BM25 查询「vector database」，词项 `vector` 在一篇热门技术博客里出现了上百次，倒排桶里这条词项的帖子列表有几十万条 `docID`。最笨的搜法是先把这几十万条帖子全部解码进内存，对每个命中文档算一次 BM25 分，累加到候选列表，最后排序取 Top-K。哪怕查询只要 10 条结果，也要做几十万次打分——绝大多数分数根本进不了前 10，却被老老实实算了一遍。

Weaviate 的块搜索换了一种问法：不问「这个 docID 得多少分」，而问「这一整块帖子的分数上限，还够不够挤进当前 Top-K」。倒排列表在写盘时按 `BLOCK_SIZE = 128` 切成块，每块在块头里存一条 20 字节的 `BlockEntry`，其中包括块内最大词频 `MaxImpactTf` 与对应的最大属性长度 `MaxImpactPropLength`。查询时，如果当前 Top-K 门槛已经高于「所有词项当前块上限之和」，下一批文档无论怎么打分都进不了前 K，BlockMax WAND 主循环就直接把块跳过——块里的 128 个帖子一个都不解码、不打分。门槛够不着才 `decodeBlock` + `Score` 逐条精算。

这里有三个值得追问的点。第一，块上限凭什么不漏掉高分文档——答案是块头存的两个原始量与逐条打分用的是同一个 BM25 公式，只是输入换成块内最大值，因而上限是宽松的、绝不会低估。第二，跳块时具体跳过了什么——是块头的 `AdvanceAtLeastShallow` 推进与块内帖子的解码，而真正的打分要等到 `Score` 被调用。第三，跳过之后为什么还要 deform 回有序列表——WAND 主循环依赖各词项 `idPointer` 单调有序，浅推进会破坏这个不变式，于是有了 `needFullSort` 与 `reinsertRight` 两条恢复路径。这一页沿 `createBlockTerm` 到 `DoBlockMaxWand` 一路讲清楚。

<figure class="wiki-viz" data-viz="weaviate-bm25-blockmax-skip-flow" data-kind="flow-chart" data-title="块上限够门槛就逐条打分、不够门槛就整块跳过的主循环分叉"></figure>

## 一句话职责

`wandBlock` 为每个词项每个段构造一个 `SegmentBlockMax` 迭代器，迭代器的 `computeCurrentBlockImpact` 用块头最大值预算该块 BM25 贡献上界；`DoBlockMaxWand` 在主循环里累加各词项当前块上界 `currentBlockImpact`，与 Top-K 堆门槛 `worstDist` 比较——上界不够就 `AdvanceAtLeastShallow` 跳到下一块并累加跳过量，上界够才在对齐的 pivot 文档上逐条 `Score` 打分入堆，从而把打分次数从「全部帖子数」压到「少数有希望的块」。

## 机制是什么

### 它解决什么

**第一，把打分成本从「全倒排列表」压缩到「有希望的块」。** 传统 WAND 用每个词项当前帖子的 idf 上界做剪枝，BlockMax WAND 把上界换成块级最大值：一块 128 条帖子共享一个块头，只要块上限不够，128 次解码与打分一起省掉。块越大省得越多，代价是块上限越宽松、剪枝越保守——`BLOCK_SIZE = 128` 是二者的折衷。

**第二，让上界与精算同源，保证不漏高分。** 块头不存「预制分数」，而是存 `MaxImpactTf` 与 `MaxImpactPropLength` 两个原始量。`computeCurrentBlockImpact()` 在查询期用当前查询的 `idf`、`propertyBoost`、`k1`、`b`、`averagePropLength` 把它们代入和 `Score()` 完全相同的 BM25 公式。上限用最大词频与最大属性长度组合而出，虽然两条最大值可能不来自同一条帖子、使得上界偏宽松，但绝不会低于块内任一真实分数——这是「剪枝不丢高分文档」的代数前提。

**第三，把跳块做成两条不同深度的推进。** `AdvanceAtLeastShallow(docId)` 只比较块头 `MaxId`、跨块、刷新 `currentBlockImpact` 与 `currentBlockMaxId`，不解码块内帖子；`AdvanceAtLeast(docId)` 在此基础上还会 `decodeBlock()` 并在块内 docID 数组上推进 `blockDataIdx`。主循环的「上界不够」分支用前者，「对齐 pivot 打分」分支用后者。浅推进省下了解码，但会打破各词项按 `idPointer` 的有序性，于是代码用 `needFullSort` 标记，在需要时调 `sortByID()` 全排、否则用 `reinsertRight()` 只重插被推进的那一两项。

### 它不解决什么

- **不减少倒排索引的磁盘体积。** 块头是每条词项每块额外 20 字节的元数据，索引比无块头的版本更大。省的是查询期内存解码与打分，不是存储。
- **不保证每个词项都走块路径。** `wandBlock` 在 `allBucketsAreInverted` 为假时回退到老的 `wandFromStats` 路径，那里逐词项取全量帖子列表；块路径只服务于完全一致的可倒排桶集合。
- **不处理多属性融合。** `wandBlock` 按属性、按段并行跑 `DoBlockMaxWand`，得到的是每个属性每个段的局部 Top-K；跨段的「同 ID 取最高分」与跨属性的「同 ID 分数相加」在 `combineResults` 里做，不在剪枝循环里。
- **不替调用方决定 Top-K 条数。** `limit` 由 `BM25F` 传入；`limit == 0` 表示不限条数，此时 `wandBlock` 先把 `limit` 撑到所有词项 `Count()` 之和，让堆能装下全部候选。
- **不实现 AND 语义。** 同样的块结构由 `DoBlockMaxAnd` 处理 AND 查询，它按最小帖子列表排序、任一词项耗尽即停；主循环另有 `minimumOrTokensMatch` 控制 OR 查询至少命中几个词项。

### 上下游是谁

- **上游**：`BM25F` 检查 `USE_BLOCKMAX_WAND` 开关与 `queryStats.allBucketsAreInverted`，决定走 `wandBlock` 还是老的 `wand`。`generateQueryTermsAndStats` 先产出一侧的查询词项与统计。
- **构造侧**：`BM25Searcher.createBlockTerm` 调 `bucket.CreateDiskTerm`，后者用 `GetConsistentView()` 固定一个段集合一致性视图，为每个词项每个磁盘段构造 `SegmentBlockMax`，并为活跃/刷盘中的 memtable 构造 decoded 版本。
- **主循环**：`DoBlockMaxWand` 接收 `Terms`（`[]*SegmentBlockMax`）与 `limit`，维护一个容量 `limit+1` 的最小堆 `topKHeap` 与门槛 `worstDist`。
- **下游**：`getTopKIds` 从堆里取出局部 id 与分数，`combineResults` 先按属性内取最高、再跨属性求和、排序，最后 `getObjectsAndScores` 批量回读对象、可选写 `BM25F_<term>_frequency` 解释字段。

<figure class="wiki-viz" data-viz="weaviate-bm25-blockmax-block-layout" data-kind="array-segments" data-title="倒排按128条切块、块头存最大贡献与块内存帖子的布局"></figure>

## 数据结构长什么样

### `BlockEntry`：20 字节的块头

`terms_block.go` 定义 `BLOCK_SIZE = 128`、`ENCODE_AS_FULL_BYTES = 1`，以及块头结构。`BlockEntry.Size()` 返回 20，`EncodeInto` 按小端逐字段写，`DecodeBlockEntryInto` 从连续缓冲里逐个解出，`loadBlockEntries` 用它一次性把 `blockCount` 个块头读进 `[]terms.BlockEntry`。

| 字段 | 类型 | 字节 | 作用 |
|---|---|---|---|
| `MaxId` | `uint64` | 8 | 块内最大 docID，跳块定位的判据 |
| `Offset` | `uint32` | 4 | 块数据相对块数据区的偏移 |
| `MaxImpactTf` | `uint32` | 4 | 块内最大词频 |
| `MaxImpactPropLength` | `uint32` | 4 | 产生最大影响的帖子的属性长度 |

块上限不是预存的分数：BM25 的 tf 饱和项依赖属性长度，同一个词频在不同长度的文档里贡献不同，所以必须把「贡献最大的词频」与「那条帖子的属性长度」两个输入都留住，查询期用当前查询的 `k1`、`b`、`averagePropLength`、`idf`、`propertyBoost` 现算上界。块数据本身用 `BlockData`（`DocIds []byte` / `Tfs []byte`）存，编码时先写两个 `uint16` 长度再接两段字节；`decodeBlock` 调 `loadBlockDataReusable` 把这段字节复用进 `blockDataDecoded`。

### `SegmentBlockMax`：每个词项每个段一个游标

`SegmentBlockMax` 把热字段放在结构体开头以共享缓存行：`idPointer`、`idf`、`currentBlockMaxId`、`currentBlockImpact`、`exhausted`、`decoded`、`freqDecoded`。冷字段包括 `segment`、`blockEntries []terms.BlockEntry`、`blockEntryIdx`、`blockDataBuffer`、`blockDataEncoded`、解码函数 `decodeDocIds`/`decodeTfs`，以及 `propLengths`/`plView`、`tombstones`/`memTombstones`/`filterDocIds` 三套过滤源。末尾的 `Metrics` 块只在 `collectBlockMetrics` 打开时写，生产环境关闭。

| 字段 | 语义 | 谁更新它 |
|---|---|---|
| `idPointer` | 当前指向的 docID（WAND 排序键） | `decodeBlock` / `Advance` / `AdvanceAtLeast` |
| `currentBlockMaxId` | 当前块 `MaxId`，耗尽时为 `MaxUint64` | `decodeBlock` / `AdvanceAtLeastShallow` / `exhaust` |
| `currentBlockImpact` | 当前块 BM25 贡献上界 | `computeCurrentBlockImpact` / `SetIdf` |
| `blockEntryIdx` | 当前块在 `blockEntries` 里的下标 | 三个 Advance 与 `reset` |
| `blockDataIdx` | 当前帖子在块内解码数组里的下标 | `decodeBlock` / `Advance` / `AdvanceAtLeast` |
| `decoded` / `freqDecoded` | 块内 docID 与词频是否已解码 | `decodeBlock` / `Score` |

注意 `exhaust()` 不只置 `exhausted = true`，还把 `idPointer` 与 `currentBlockMaxId` 置为 `math.MaxUint64`、`currentBlockImpact` 与 `idf` 清零。这样耗尽词项在 WAND 的上界累加循环里天然贡献 0 且永不成为 pivot，省掉每一处的显式 `if exhausted` 判断。

### Top-K 最小堆与门槛

`DoBlockMaxWand` 用 `priorityqueue.NewMinWithId` 构造容量 `limit+1` 的最小堆：`Dist` 小的排堆顶，同分时 `ID` 大的排前面（ties 由 ID 决定，避免插入顺序影响结果）。`ShouldEnqueue(distance, limit)` 的判据是 `len(items) < limit || items[0].Dist < distance`——堆未满时任何候选都收，满时只有严格优于当前最差的候选才进。`InsertAndPop` 插入、裁到 `limit`，只在堆满时用 `q.Top().Dist` 回写 `worstDist`。容量之所以是 `limit+1`，注释写明：`InsertAndPop` 在插入与弹出之间持有 `limit+1` 项，恰好 `limit` 会导致每次查询多一次切片扩容。

### 一致性视图与浅推进的代价

`CreateDiskTerm` 先 `GetConsistentView()` 固定段集合，把释放回调交给调用方，直到本次搜索结束才释放。`wandBlock` 的注释解释：老路径会在持锁期间把完整帖子列表读进内存，块路径的目标恰恰是不这么做，所以锁挪到 `createBlockTerm` 一层——必须保证构造出的段在 `DoBlockMaxWand` 期间不消失。浅推进 `AdvanceAtLeastShallow` 只改 `blockEntryIdx`、`currentBlockMaxId`、`currentBlockImpact`，把 `idPointer` 设成上一块的 `MaxId`，不动 `decoded` 数组。这让跳块很便宜，但 `idPointer` 不再反映块内实际第一条帖子，而且跨块推进会让 `Terms` 切片局部失序——这正是主循环需要 `needFullSort` 与 `reinsertRight` 的原因。

<figure class="wiki-viz" data-viz="weaviate-bm25-blockmax-score-trace" data-kind="trace-path" data-title="一次块搜索实际打分过的文档与整块跳过的块轨迹"></figure>

## 怎么实现的

### 第 1 步：`wandBlock` 分派与回退

`wandBlock` 先检查过滤位图为空则直接返回空，再调 `generateQueryTermsAndStats` 拿到 `qterms`、`qstats`、`pins` 并 `defer pins.release()`。若 `qstats.allBucketsAreInverted` 为假，复用同一组 `qterms/qstats/pins` 回退到 `wandFromStats`。块路径把每个属性当一个独立 job，按 tokenization 分组；同组 job 的查询词项相同但顺序可能不同，跨属性 AND 时用 `qterms.crossPropQueryTerms` 统一词项索引，因为后续归并按 term index 对齐。

### 第 2 步：并行构造块迭代器并归并 idf

`createBlockTerm` 按属性并行（错误组 `_NUMCPU` 并发上限）调 `bucket.CreateDiskTerm`，每个 job 拿回该属性每段每词项的 `[]*SegmentBlockMax` 与 per-job idf 计数。并行 join 后，按 tokenization 组把同词的 `idfCounts` 求和、除以非零 job 数得 `n`，再 `terms.Idf(n, qstats.n) * duplicateBoosts` 算出全局 idf，通过 `SetIdf` 回填到每个 `SegmentBlockMax`。`SetIdf` 会重算 `currentBlockImpact`——这正是块上限随全局 idf 一起定的地方。释放回调收集在 `releaseCallbacks` 里，函数返回时统一调用。

### 第 3 步：确定 `limit` 与 `internalLimit`

`limit == 0` 表示无限查询，此时 `wandBlock` 遍历所有迭代器累加 `Count()` 把 `limit` 撑到候选总数。有限查询时 `internalLimit = max(limit*1.1, limit+10)`，让多属性/多段边界上的候选不被过早截掉；环境变量 `BLOCKMAX_WAND_PER_SEGMENT_LIMIT` 可覆盖，但代码会把低于 `defaultLimit` 的值重新抬回默认值——这是一道防止误配的护栏。然后每个属性每个段并行跑一次 `DoBlockMaxWand` 或 `DoBlockMaxAnd`。

### 第 4 步：初始化堆与有序状态

`DoBlockMaxWand` 开头 `results.sortByID()` 把所有词项按 `idPointer` 升序排好；`worstDist` 初值 `-10000`（tf 分数可能为负，不能用 0）；`topKHeap` 容量 `limit+1`。主循环还有一个 `needFullSort = false` 标记，记录自上次全排以来是否发生过浅推进——浅推进会移动 `idPointer` 并可能耗尽词项，让切片局部失序，只有全排能修复。ctx 检查用计数器而非 `iterations%N`，每 100000 次迭代查一次取消，避免热循环里做 64 位取模；超时时带 pivot、上界、各词项游标等字段打一条 Warn 并返回部分结果。

### 第 5 步：选 pivot 与累积上界

每轮先重置 `cumScore = 0`、`firstNonExhausted = -1`、`pivotID = MaxUint64`，沿 `results` 扫描未耗尽词项：累计 `idf * propertyBoost`（注意带上了 property boost，否则带 boost 属性的 Top-K 会被误剪），当 `cumScore >= worstDist` 时把当前 `idPointer` 定为 pivot，并把后面所有 `idPointer` 等于该 pivot 的词项并进这一段。若扫完仍无 pivot（`firstNonExhausted == -1` 或 `pivotID == MaxUint64`），说明堆已经足够好或所有词项耗尽，直接返回。

接着把 `results` 截到 `[0, pivotPoint]` 作为 `candidates`，对每个词项：若其 `currentBlockMaxId < pivotID`，说明当前块的最大 docID 还够不到 pivot，调用 `AdvanceAtLeastShallow(pivotID)` 跨块推进；若 `blockEntryIdx` 真的变了就把 `needFullSort = true`。然后把该词项的 `currentBlockImpact` 累加进 `upperBound`——这就是「剩余所有词项块上限之和」。耗尽词项的 `currentBlockImpact` 已被 `exhaust()` 清零、`currentBlockMaxId` 是 `MaxUint64`，所以无需显式判断。

### 第 6 步：上界够——对齐 pivot 逐条打分

若 `topKHeap.ShouldEnqueue(upperBound, limit)` 为真，说明这些块有可能产出进前 K 的文档。先确认 pivot 是否等于第一个未耗尽词项的 `idPointer`：相等才是对齐候选。`deferTombstoneToScore` 默认关闭（生产值为 false），打开时还会先查墓碑，命中则只推进不打分。对齐且非墓碑时：遍历 `results` 中所有 `idPointer == pivotID` 的词项，逐个调 `Score(averagePropLength, additionalExplanations)` 累加分数；`Score` 内部首次调用会 `decodeTfs` 解码块内词频，然后取 `propLengthOf(idPointer)` 代入 BM25 公式 `tf * idf * propertyBoost`。若 `additionalExplanations` 为真，还把 `DocPointerWithScore{Id, Frequency, PropLength}` 按 `QueryTermIndex()` 放进 `docInfos`，供解释字段使用。累加分数后再过一次 `ShouldEnqueue`，加上 `termsMatched >= minimumOrTokensMatch` 的命中词数门槛，才 `InsertAndPop` 入堆并更新 `worstDist`。

打分后推进所有 `idPointer == pivotID` 的词项：若 `needFullSort` 为真，调 `sortByID()` 全排并清零标记；否则从右往左对每个被推进的词项调 `reinsertRight(i)`——注释论证了这与全排等价：只有前缀的 `idPointer` 增大了，后缀仍有序，右往左重插时严格 `<` 的判定让相同 id 保持原索引顺序，和稳定插入排序一致。

### 第 7 步：上界不够——跳块并小心恢复顺序

若 `ShouldEnqueue` 为假，说明这些块的上限都够不着当前门槛，走跳块分支。先找 `nextList`（默认 `pivotPoint`，再在候选里挑 `idf*propertyBoost` 最大的词项），再算推进目标 `next`：取所有候选 `currentBlockMaxId` 的最小值加一，若下一个词项的 `idPointer` 更小则用那个，并保证严格大于 `pivotID`。然后 `results[nextList].AdvanceAtLeast(next)`——这是带块内解码的深推进。若 `needFullSort` 为真则 `sortByID()` 全排，否则 `reinsertRight(nextList)` 只重插被推进的这一项。这一分支的关键在于：跳块靠 `upperBound` 判定，推进靠 `currentBlockMaxId`，而顺序恢复靠 `needFullSort`/`reinsertRight` 两档——三者配合才让「跳过」既快又不破坏 WAND 的单调扫描。

### 第 8 步：局部结果如何变成全局 Top-K

每个属性每个段的 `DoBlockMaxWand` 返回局部 Top-K 堆，`getTopKIds` 抽出 id、分数、解释。属性内跨段用 `combineResultsForMultiProp(..., func(a,b){return b}, true)` 对同一 docID 取最高分（同一词在同一属性的不同段不可能重复，但多段结果并列时取最高）；跨属性用 `func(a,b){return a+b}` 把同一 docID 在不同属性上的分数相加。`sortResultsByScore` 按分数升序排，`getObjectsAndScores` 先反转数组从最高分开始，循环批量 `ObjectsByDocIDWithEmpty` 回读对象，跳过 docID 对不上的空位，最后按外部 ID 排、再反转回预期顺序。需要解释时把频率与属性长度写进 `BM25F_<term>_frequency` 与 `_propLength`。

### 第 9 步：AND 与跨属性 AND 的两种特化

`DoBlockMaxAnd` 按 `TermsBySize` 把词项按帖子数从小到大排，先把最短列表推进到 pivot，再对其余词项 `AdvanceAtLeastShallow` 并在任一耗尽时立即返回——AND 在任一词项耗尽时就不可能有更高 docID 满足全部词项。上界够时再深推检查是否所有词项 `idPointer == pivotID`，对齐才打分。跨属性 AND 走 `wandBlockCrossPropAnd`：`BuildCrossPropMergedTerms` 把多属性词项并成 `MergedTerm`，`DoBlockMaxAndCrossProp` 一次跑出全局 Top-K，跳过 `combineResults` 的按属性归并，因为合并分数已经在 `MergedTerm.Score` 里算好。

## 一次操作里数据怎么变

一次单属性、单词项、三块的 BM25 查询，`limit = 2`、堆里已装满两条候选：

| 轮次 | `upperBound` | `worstDist` | 判断 | 动作 | 堆变化 |
|---|---|---|---|---|---|
| 初始 | — | `-10000` | 堆未满 | `sortByID` 初始化 | 空 |
| 第 1 轮 | 块 0 的 `currentBlockImpact` | `-10000` | 上界够 | `Score` 打分块 0 的 pivot | 入堆 1 条，容量未满 |
| 第 2 轮 | 块 0 剩余上界 | 第 1 条分数 | 上界够 | 打分入堆 | 堆满 2 条，`worstDist` 更新 |
| 第 3 轮 | 块 1 上界 | 第 2 条分数 | 上界不够 | `AdvanceAtLeastShallow` 跨到块 2 | 不变 |
| 第 4 轮 | 块 2 上界 | 第 2 条分数 | 上界够 | 深推 + `Score` 打分 | 若分数更高则替换堆顶 |

第 3 轮是剪枝真正发生的地方：块 1 的 128 条帖子既没解码词频，也没算 BM25 分，只靠块头的 `MaxImpactTf`/`MaxImpactPropLength` 算出的上界就整块跳过。若 `k1` 很大、`b` 很小，块上限会更宽松，剪枝变少；若查询词罕见、`idf` 很大，块上限水涨船高，几乎每个块都要打分——这就是块剪枝的固有边界：决定跳不跳的是上限，而上限由词项稀有度与字段权重共同决定。

### 一个必须看清的数字

`computeCurrentBlockImpact` 把 `MaxImpactTf` 与 `MaxImpactPropLength` 分开存，是因为 tf 饱和项同时依赖两者。若只用块内最大词频配一个「典型属性长度」，长文档里的高词频可能被高估——反过来用块内最短属性长度则低估，会把真 Top-K 剪掉。源码里的 `segment_blockmax_impact_test.go` 专门断言必须用 `MaxImpactPropLength`：带 `propertyBoost` 的属性一旦被低估，Top-K 文档会被错误剪掉。宽松的上界只让剪枝少做一点，低估的上界直接破坏正确性。

### 为什么 `worstDist` 初值是 -10000 而不是 0

BM25 分数在某些配置下可能为负（`freq` 含 boost 后与长度归一项的组合），`ShouldEnqueue` 比较的是「候选分数是否严格大于当前最差」。若初值用 0，第一条负分候选会被误拒；用 `-10000` 保证任何真实分数都能先入堆，堆满后再用真实最差更新门槛。`InsertAndPop` 里也只有 `q.Len() >= limit` 时才回写 `worstDist`——堆未满时保持初值，避免第一个高分就把门槛抬得过高。

### 为什么 ctx 检查每 100000 次才做一次

`select` 与 channel 检查在热循环里并不便宜，WAND 主循环一轮可能只推进几个 docID，千万级帖子要跑很多轮。源码用 `ctxCheck` 计数器代替 `iterations % 100000`，每 100000 轮查一次 `ctx.Done()`；超时时打一条包含段路径、pivot、上界、各词项游标（term:pointer:count）的 Warn，方便从慢查询日志里定位卡在哪个块。注释明确说这是为了避免热循环里的 64 位取模开销。

### 墓碑的默认策略

`deferTombstoneToScore` 是一个包级变量，默认 `false`。关闭时在 `advanceOnTombstoneOrFilter` 里尽早跳过墓碑与不过滤的 docID；打开时则把墓碑判断推迟到打分阶段：对齐 pivot 命中墓碑就只推进不打分。这个开关主要用于测试墓碑处理路径，生产情况下走前一种，减少每次推进时的位图探测。

## 关键取舍

**块大小 128  versus 剪枝精度。** `BLOCK_SIZE` 越大，块头越少、跳一块省的解码越多，但块上限越宽松、能跳的块越少；128 是经验折衷。`ENCODE_AS_FULL_BYTES = 1` 让只有一条帖子的词项直接全字节编码，省掉块元数据开销——这类词项无需块上限，因为块里就一条。`createBlocks` 在写入期把这些元数据算好，查询期只读取不重算。

**宽松上界 versus 正确性。** 块上限取两个独立最大值的组合，几乎必然高于块内任一真实分数。这让剪枝偏保守（有些本可跳的块没跳），但换来「不漏高分」的硬保证。测试专门锁定这一点，宁可牺牲剪枝率也不接受低估。

**浅推进省解码 versus 顺序修复开销。** `AdvanceAtLeastShallow` 不解码块内帖子，跳块极快，但会让 `Terms` 切片失序。主循环用 `needFullSort` 标记动态选择：浅推进密集时全排一次，其余时候用 `reinsertRight` 只修一项。这是把「跳块省下的解码成本」与「恢复顺序的排序成本」放在两个分支里权衡。

**按属性/段并行 versus 归并复杂度。** 每个属性每个段独立跑 `DoBlockMaxWand`，能并行且各段互相不影响；代价是局部 Top-K 要在 `combineResults` 里做两级归并（属性内取最高、跨属性求和），多属性边界的候选靠 `internalLimit` 的 1.1 倍与 +10 冗余来兜底。

## 边界与常见误解

**误解一：以为块头存的是预计算好的分数。** 它只存 `MaxImpactTf` 与 `MaxImpactPropLength` 两个原始量；真正的块上限 `computeCurrentBlockImpact` 在查询期用当前 `idf`、`propertyBoost`、`k1`、`b`、`averagePropLength` 现算，所以同一段在不同查询里有不同上限。

**误解二：以为跳块就等于不动任何游标。** 跳块会调 `AdvanceAtLeastShallow` 改 `blockEntryIdx`、`currentBlockMaxId`、`currentBlockImpact`，只是不解码块内帖子。跳过之后词项的 `idPointer` 甚至被设成上一块的 `MaxId` 而非块内第一条，所以切片会失序，需要 `needFullSort`/`reinsertRight` 修复。

**误解三：以为块上限一定精确等于块内最大分数。** 两个最大值可能来自不同帖子，组合出的上限只是宽松上界。它宁可偏大也不偏小——偏大会少剪枝，偏小会剪掉真 Top-K。

**误解四：以为墓碑默认在打分阶段处理。** `deferTombstoneToScore` 默认是 `false`，墓碑在推进阶段就跳过；只有显式打开这个包级开关（主要供测试）才推迟到打分阶段。

**误解五：以为 `limit` 是传给堆的容量。** 堆容量是 `limit+1`，多出一位是为了让 `InsertAndPop` 在插入与弹出之间持有 `limit+1` 项时不扩容。`limit` 是最终保留条数。

**误解六：以为所有词项都走块路径。** `allBucketsAreInverted` 为假时 `wandBlock` 回退到 `wandFromStats`；活跃/刷盘中的 memtable 词项用 `NewSegmentBlockMaxDecoded` + `addDataToTerm` 全内存构造，没有磁盘块头，其上限退化为 `idf*propertyBoost`（假设 tf≤1）。

**误解七：以为 `DoBlockMaxWand` 直接产出全局结果。** 它只产出当前属性当前段的局部 Top-K 堆；跨段的去重与跨属性的求和在 `combineResults` 里，跨属性 AND 则另走 `wandBlockCrossPropAnd`。

**误解八：以为 `worstDist` 初值是 0。** 它是 `-10000`，因为 BM25 分数可能为负；堆未满时 `InsertAndPop` 也不更新它，否则第一条高分就会错误抬高门槛。

**误解九：以为有限查询的段级 `limit` 就等于客户端 `limit`。** `internalLimit` 取 `max(limit*1.1, limit+10)`，专门给多属性/多段边界留冗余；环境变量只能把它抬高，不能压低到默认值以下。

**误解十：以为 ctx 取消每轮都检查。** 实际每 100000 轮查一次 `ctx.Done()`，用计数器避开热循环里的取模；超时返回的是部分结果并在慢查询日志里记详细游标状态。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `adapters/repos/db/inverted/bm25_searcher_block.go` | `wandBlock` | 分派、并行造 term、idf 归并、两级归并 |
| `adapters/repos/db/lsmkv/bucket.go` | `CreateDiskTerm` / `createDiskTermFromCV` | 一致性视图下构造每段每词项的块迭代器 |
| `adapters/repos/db/lsmkv/segment_blockmax.go` | `SegmentBlockMax` | 块游标：块头、块数据、四档推进与打分 |
| `adapters/repos/db/lsmkv/segment_blockmax.go` | `computeCurrentBlockImpact` | 用块头最大值算 BM25 贡献上界 |
| `adapters/repos/db/lsmkv/segment_blockmax.go` | `AdvanceAtLeastShallow` / `AdvanceAtLeast` | 浅推进跳块 / 深推进带解码 |
| `adapters/repos/db/lsmkv/search_segment.go` | `DoBlockMaxWand` / `DoBlockMaxAnd` | WAND / AND 主循环与顺序恢复 |
| `adapters/repos/db/inverted/terms/terms_block.go` | `BlockEntry` / `BLOCK_SIZE` | 20 字节块头与 128 条分块 |
| `adapters/repos/db/priorityqueue/queue.go` | `ShouldEnqueue` / `InsertAndPop` | Top-K 最小堆门槛与更新 |

## 参考

- [Weaviate 源码：BlockMax WAND 检索](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/lsmkv)：`SegmentBlockMax`、`DoBlockMaxWand` 与块头编码的权威实现。
- [BlockMax WAND 论文：Faster BlockMax WAND with Variable-sized Blocks](https://arxiv.org/abs/2104.00376)：块上限剪枝的理论背景与变长块讨论。
- [Weaviate 文档：BM25 与混合检索](https://docs.weaviate.io/weaviate/search/bm25)：从用户视角看 BM25 查询与 Top-K 返回。

## 与主核 / AI 的关系

块剪枝展示了一条通用的检索工程原则：**把「算每一条」改成「先算每条的上界，再只对有希望的条目精算」**。给 AI 检索系统设计打分管线时，只要打分函数可分解出上界（词频饱和、向量距离下界、规则置信度上界），就能套同一套「块头/粗粒度元数据 + 门槛比较 + 精算」骨架。

三点可直接迁移：其一，上界必须与精算同源（这里两者共用 BM25 公式），否则剪枝正确性无从谈起；其二，宽松上界是可接受的，低估上界会直接破坏结果，宁可少剪不可错剪；其三，任何为了快而引入的捷径（浅推进）都要配对一个不变式恢复机制（`needFullSort`/`reinsertRight`），否则快路径会在多词项、多段场景下累积出错。这三点和主核为倒排扫描加缓存、为索引状态加显式字段的思路同构：加速手段必须自带正确性护栏。
