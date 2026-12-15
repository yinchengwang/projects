---
project: weaviate
feature: blockmax-pruning
title: Blockmax 索引：跳表式块最大值剪枝
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/lsmkv/segment_blockmax.go
    symbols: [loadBlockEntries, SegmentBlockMax, decodeBlock, computeCurrentBlockImpact, AdvanceAtLeastShallow, AdvanceAtLeast, currentBlockImpact, currentBlockMaxId]
  - path: adapters/repos/db/lsmkv/segment_serialization_inverted.go
    symbols: [createBlocks, KeyIndexAndWriteTo]
  - path: adapters/repos/db/inverted/terms/terms_block.go
    symbols: [BLOCK_SIZE, ENCODE_AS_FULL_BYTES, BlockEntry, DecodeBlockEntryInto]
  - path: adapters/repos/db/lsmkv/search_segment.go
    symbols: [DoBlockMaxWand, ShouldEnqueue, currentBlockImpact]
  - path: adapters/repos/db/inverted/bm25_searcher_block.go
    symbols: [wandBlock, allBucketsAreInverted, DoBlockMaxWand]
  - path: adapters/repos/db/lsmkv/bucket.go
    symbols: [CreateDiskTerm]
  - path: adapters/repos/db/lsmkv/segment_inverted.go
    symbols: [getInvertedNodeAndDocCount]
  - path: adapters/repos/db/inverted/terms/terms.go
    symbols: [FindMinIDWand]
---

# Blockmax 索引：跳表式块最大值剪枝

## 先讲个场景

BM25 查询「vector database」时，倒排桶要为每个词项取出它的帖子列表——所有包含该词的 docID 及词频。最朴素的做法是把每个词项的完整倒排列表解码进内存，再对候选 docID 逐个算 BM25 分、累加、排序取 Top-K。一个热门词可能有几十万条帖子，三个词就是几十万次打分，哪怕最后只返回 10 条。

BlockMax WAND 换了个问法：不去问「这个 docID 的分数是多少」，而是问「这整块帖子的分数上限，有可能挤进 Top-K 吗」。倒排列表被切成固定大小的块（默认 `BLOCK_SIZE = 128`），每块在写盘时算好这块里能达到的最大 BM25 贡献，连同块内最大 docID 一起存进块头。查询时，如果当前 Top-K 门槛已经高于「剩余所有词项块上限之和」，整块就可以跳过——块里的 128 个帖子一个都不解码、不打分。这就是「跳表式块最大值剪枝」：不是逐条比较，而是整块比较上限。

Weaviate 把这套机制落在两个地方：倒排段写入时由 `createBlocks` 生成块头与块数据；查询时由 `CreateDiskTerm` 构造每个词项在每个段上的 `SegmentBlockMax` 迭代器，再由 `DoBlockMaxWand` 在主循环里用块上限决定是「打分入堆」还是「整块跳过」。这一页讲清块头里到底存了什么、上限怎么算出来、以及跳过一块究竟省了什么。

<figure class="wiki-viz" data-viz="weaviate-blockmax-array-segments" data-kind="array-segments" data-title="倒排列表切块并记块最大值的布局"></figure>

## 一句话职责

倒排段把每个词项的帖子列表按 128 条一块切开，每块写一条 20 字节 `terms.BlockEntry`（`MaxId` / `Offset` / `MaxImpactTf` / `MaxImpactPropLength`）；查询时 `newSegmentBlockMaxFromNode` 用 `loadBlockEntries` 把块头读出，`computeCurrentBlockImpact` 用块头的最大词频与最大属性长度算出该块 BM25 贡献上界，`DoBlockMaxWand` 累加各词项当前块上界与 Top-K 门槛比较——上界不够就 `AdvanceAtLeastShallow` 跳过整块，够了才 `decodeBlock` + `Score` 逐条算分。

## 机制是什么

### 块头是 20 字节的 `BlockEntry`

`terms_block.go` 定义 `BLOCK_SIZE = 128`、`ENCODE_AS_FULL_BYTES = 1`，以及块头结构：

| 字段 | 类型 | 字节 | 含义 |
|---|---|---|---|
| `MaxId` | `uint64` | 8 | 块内最大 docID，用于跳块定位 |
| `Offset` | `uint32` | 4 | 块数据相对块数据区的偏移 |
| `MaxImpactTf` | `uint32` | 4 | 块内最大词频 |
| `MaxImpactPropLength` | `uint32` | 4 | 产生最大影响的那条帖子的属性长度 |

`BlockEntry.Size()` 返回 20，`EncodeInto` 按小端逐字段写，`DecodeBlockEntryInto` 从连续缓冲里逐个解出——`loadBlockEntries` 正是用它一次性把 `blockCount` 个块头解进 `[]terms.BlockEntry`。这里有一个关键的设计选择：块上限不是一个预存的分数，而是两个原始量（最大词频与该频率对应的属性长度）。原因是 BM25 的 tf 饱和项依赖属性长度——`tf / (tf + k1*(1-b+b*propLen/avgPropLen))`——同一个词频在不同文档长度下贡献不同，所以必须把「哪条帖子贡献最大」的两个输入都留着，查询期用当前查询的 `k1`、`b`、`averagePropLength`、`idf`、`propertyBoost` 现算上界。

### 块上限怎么算

`computeCurrentBlockImpact()` 用当前块的 `MaxImpactTf` 与 `MaxImpactPropLength` 代入 BM25 公式：`freq/(freq + k1*(1-b+b*(propLength/averagePropLength))) * idf * propertyBoost`，转成 `float32`。这条公式与 `Score()` 里逐条打分用的公式同构，只是输入换成块级最大值，因此得到的是「块内任意一条帖子分数的上界」——严格地说，因为 tf 与 propLength 的最大可能不在同一条帖子上，用它们组合出的上界是宽松的，但不会低估（测试 `segment_blockmax_impact_test.go` 专门断言必须用 `MaxImpactPropLength` 而不是驻留属性长度，否则带 boost 的词会被低估、Top-K 文档被错误剪掉）。

`SetIdf` 会在 idf 确定后重算 `currentBlockImpact`：全局 idf 在各段、各属性的 idf 计数汇总之后才定下来，所以块上限要等 idf 就绪才算得准。单值段走的是另一个分支，用唯一帖子的词频与属性长度算上界，而不是退化到裸 `idf*propertyBoost`。

### `SegmentBlockMax` 迭代器

`newSegmentBlockMaxFromNode`（由 `newSegmentBlockMax` 或 `NewSegmentBlockMax` 转入）构造一个词项在单段上的迭代器。它的热字段——`idPointer`、`currentBlockMaxId`、`currentBlockImpact`、`exhausted`、`decoded`、`freqDecoded`——被刻意放在结构体前部共享缓存行，冷字段（只在 profiling 时写入的 `Metrics`）放在尾部。`reset()` 调 `loadBlockEntries` 读块头、分配解码缓冲、算出块数据的起止偏移，然后 `decodeBlock()` 解出第一块的 docID 并把 `idPointer`、`currentBlockMaxId`、`currentBlockImpact` 就位，`advanceOnTombstoneOrFilter()` 再跳过墓碑与过滤集合外的 docID。

迭代器维护两个层次的指针：`blockEntryIdx` 指向当前块头，`blockDataIdx` 指向块内当前帖子。块头数组 `blockEntries` 常驻内存（小，每块 20 字节），块数据 `blockDataEncoded` / `blockDataDecoded` 只在需要打分时才解码——这正是剪枝能省 IO 的结构基础。

### 跳块分叉发生在哪

`DoBlockMaxWand`（`search_segment.go`）是主循环。每一轮先扫描所有未耗尽的词项迭代器，按 `idf * propertyBoost` 累加 `cumScore` 找 pivot：累加到 `>= worstDist`（当前 Top-K 堆里最差分数）时的那个词项位置就是 pivotPoint，它的 `idPointer` 是 pivotID。接着对 `[0, pivotPoint]` 的每个候选词项做 shallow advance：若 `currentBlockMaxId < pivotID`，说明该词项当前块的最大 docID 还赶不上 pivot，调 `AdvanceAtLeastShallow(pivotID)` 把块索引往前推（只动块头指针与块上限，不解码块数据），然后累加 `currentBlockImpact` 得 `upperBound`。

关键分叉在 `topKHeap.ShouldEnqueue(upperBound, limit)`：若上限够不着 Top-K 堆，走 else 分支——挑一个权重最大的词项 `AdvanceAtLeast(next)` 直接推进到下一个块/下一个 docID，整块帖子不打分；若上限够，才进 if 分支，对 pivotID 上的词项逐个 `Score()`、入堆、再 `Advance()`。所以「整块跳过」有两条路径：块最大 docID 不够时的 `AdvanceAtLeastShallow`（连块数据都不解码），以及块上限分数不够时的 else 推进——两者都不产生打分。

<figure class="wiki-viz" data-viz="weaviate-blockmax-skip-flow" data-kind="flow-chart" data-title="块上限不够当前门槛时的跳块分叉"></figure>

### 元数据开销与块大小的双面性

块头每块 20 字节，块越小、块数越多、块头总和越大；块越大、块头越省，但每块上限越宽松——128 条帖子里只要有一条高分词频，整块上限就被抬高，剪枝力度下降。`BLOCK_SIZE = 128` 是这个权衡的折中。源码里 `blockMaxBufferSize = 4096` 是预读缓冲大小，与块大小是两个概念：前者是一次 `preadInto` 读多少字节，后者是逻辑分组。

### 上限必须含 propertyBoost

`DoBlockMaxWand` 的 pivot 扫描与块上限都用 `idf * propertyBoost` 而不是裸 `idf`（源码注释两处强调：boosted 属性若用裸 idf 会漏掉本该进 Top-K 的文档）。`computeCurrentBlockImpact` 也把 `propertyBoost` 乘进上界。这条纪律说明块上限不是一个可以随手简化的量：它必须与 `Score()` 的真实打分函数同口径，否则剪枝会把真 Top-K 剪掉。

## 数据结构长什么样

### 倒排节点物理布局

`loadBlockEntries` 从一个 `segmentindex.Node` 读数据：节点头 8 字节是 `docCount`（`binary.LittleEndian.Uint64`）。若 `docCount <= ENCODE_AS_FULL_BYTES`，整节点是单值编码，直接 `blockenc.ConvertFixedLengthFromMemory` 出一条帖子，构造一个块头（`MaxId` 是唯一 docID，`MaxImpactTf` / `MaxImpactPropLength` 取那条帖子的值）。否则 `blockCount = (docCount + BLOCK_SIZE - 1) / BLOCK_SIZE`，从 `node.Start+16` 起读 `blockCount*20` 字节的块头数组，逐条 `DecodeBlockEntryInto`。块数据区从 `node.Start + 16 + blockCount*20` 开始，到 `node.End - (len(key)+4)` 结束（`reset()` 里的 `blockDataStartOffset` / `blockDataEndOffset`）。

### 块数据编码

`BlockData`（`terms_block.go`）是两条字节切片 `DocIds` 与 `Tfs`，`EncodeInto` 先写两个 uint16 长度各占 2 字节，再依次写 docID 字节与词频字节。解码用 `varenc.GetDecodeFunc(codecs[0/1])` 从段的 `invertedHeader.DataFields` 决定 docID 与 tf 的编码方式，解码函数作为 func 值挂在迭代器上，避免每条词项分配解码器对象。docID 常用差分编码（`varenc.VarIntDeltaEncoder`），词频用变长编码——这两者把块数据的体积压下来，代价是必须顺序解码，`AdvanceAtLeast` 只能在块内线性扫到目标 docID。

### 写入侧：`createBlocks`

`segment_serialization_inverted.go` 的 `createBlocks(nodes, propLengths, lookup, deltaEnc, tfEnc, k1, b, avgPropLen)` 把 `[]invertedPair` 切成块，对每块调 `encodeBlockParam` 编出 `BlockData`，并用 `propLengths` / `propLengthsView` 查每 docID 的属性长度，找出贡献最大的 `(tf, propLength)` 组合写进块头的 `MaxImpactTf` / `MaxImpactPropLength`。`segmentInvertedNode.KeyIndexAndWriteTo` 把块头与块数据写进倒排节点。所以块上限在写盘时就算好了——查询期只是读取与代入公式，不重新扫描帖子。

### 块数据缓冲的两条读法

`loadBlockDataReusable` 按段的驻留方式分叉：mmap 段直接从 `s.contents[offsetStart:offsetEnd]` 切一片交给 `terms.DecodeBlockDataReusable`，零拷贝；非 mmap 段则用 `io.SectionReader` 把块数据读进 4096 字节的 `blockDataBuffer`，只有目标块不在当前缓冲窗口时才 `Seek` + `Read` 一次。`blockMaxBufferSize = 4096` 正是这个预读窗口——它决定了「连续跳几个块才真的发一次磁盘读」。所以跳块省下的不只是打分，还有块数据的读取：连续跳过的多个块如果落在同一个 4KB 窗口里，连一次 `preadInto` 都不用发；出了窗口才付一次读。这与布隆过滤器「段已驻留内存就不启用」是同一种 IO 经济学的不同层次。

### 迭代器里的指针与状态机

`SegmentBlockMax` 用一组布尔位描述当前块的解码进度：`decoded` 表示 docID 已解、`freqDecoded` 表示词频已解、`exhausted` 表示已越过最后一块。这三个位决定了 `Advance()` / `Score()` / `decodeBlock()` 各自要不要做事——`decodeBlock()` 开头若 `exhausted` 直接返回，`Score()` 只在 `freqDecoded` 为假时解词频，`Advance()` 若 `!decoded` 就先解码再返回而不是盲目推进。块级指针 `blockEntryIdx` 与块内指针 `blockDataIdx` 则定位「当前是哪个块、块里第几条帖子」。把这三类字段放在一起看，迭代器本质是一个小状态机：块头驱动上限、块数据驱动打分、指针驱动推进。

### 墓碑与过滤集合的游标

`SegmentBlockMax` 尾部挂着 `tombCur` / `memTombCur` / `filterCur` 三个 `sroar.ContainsCursor`，`primeCursors()` 在构造期把它们绑到段墓碑、内存墓碑与过滤位图。`advanceOnTombstoneOrFilter()` 在每次推进后循环检查当前 docID：过滤集合里没有、或被墓碑标记，就 `blockDataIdx++`，越块则换块重解。这里的细节是「空但非 nil」的位图会被归一化成 nil（`newSegmentBlockMaxFromNode` 里做），否则每次推进都要付一次 `Contains` 探测。这些字段与块上限无关，却决定了「跳块之后落在哪个有效 docID 上」——剪枝和过滤是两条叠加的剪枝线。

<figure class="wiki-viz" data-viz="weaviate-blockmax-size-curve" data-kind="curve-plot" data-title="块大小与剪枝力度、块头开销的双向曲线"></figure>

## 怎么实现的

### 第一步：词项迭代器按 (段, 词) 构造

`BM25Searcher.wandBlock`（`bm25_searcher_block.go`）只在 `qstats.allBucketsAreInverted` 为真时走 BlockMax 路径，否则回退老的 `wandFromStats`。它为每个属性开一个 job，调 `createBlockTerm` → `bucket.CreateDiskTerm` → `createDiskTermFromCV`。后者取一致性视图，为每段、每词项调一次索引下降：`diskNodes` / `diskNodeOk` 缓存节点与 docCount，`diskSkip` 标记键不存在的倒排段。每个存在的 (段, 词) 生成一个 `SegmentBlockMax`，按段分组放进 `output [][]*SegmentBlockMax`——注意最后两个槽留给 flushing memtable 与 active memtable，memtable 走内存解码版本。这一步还统一了 tombstone 视图：active 与 flushing memtable 的墓碑位图合并成 `memTombstones`，每段自带 `tombstones`。

### 第二步：块头加载与首块就位

`reset()` 里先 `segment.propLengthsView()` 拿属性长度的只读游标（避免每条查询重建整张 map），再 `loadBlockEntries(node, &plView)` 读块头。若 `blockDataDecoded == nil`，按是否 mmap 决定要不要分配 4KB `blockDataBuffer`，再分配 `DocIds` / `Tfs` 两个长度 `BLOCK_SIZE` 的解码缓冲。随后 `decodeBlock()` 解第一块：用 `blockEntries[idx].Offset + blockDataStartOffset` 算起点、下一块 Offset 算终点，`loadBlockDataReusable` 在 mmap 路径直接从 `contents` 切片解码、在非 mmap 路径按需 `preadInto` 进缓冲。解码后 `idPointer` 取块内第一个 docID，`currentBlockImpact = computeCurrentBlockImpact()`，`currentBlockMaxId = blockEntries[idx].MaxId`。

### 第三步：浅推进只动块头

`AdvanceAtLeastShallow(docId)`（`segment_blockmax.go`）先用 `currentBlockMaxId` 快速判：若 `docId <= currentBlockMaxId` 直接返回。否则循环 `blockEntryIdx++`，把 `blockDataIdx` 归零、`decoded` / `freqDecoded` 置假，直到 `docId` 落进某块的 `MaxId` 范围；越过末尾就 `exhaust()`（`idPointer` 与 `currentBlockMaxId` 置 `MaxUint64`，`currentBlockImpact` 置 0，`idf` 置 0）。它不解码块数据、不算 tf，只更新块级标量——这是「跳块」最纯粹的形态。深推进 `AdvanceAtLeast(docId)` 则还会 `decodeBlock()` 并在块内线性把 `blockDataIdx` 推到目标 docID，再 `advanceOnTombstoneOrFilter()` 跳墓碑与过滤外文档。

### 第四步：`DoBlockMaxWand` 的上界比较

主循环里 `worstDist` 初始为 -10000（tf 分数可能为负）。每轮 pivot 扫描用 `cumScore += idf*propertyBoost` 找第一个让 `cumScore >= worstDist` 的词项位置；累加和里不含任何真实 docID 分数，纯用块上限做「是否值得继续」的粗筛。若所有词项耗尽（`pivotID == MaxUint64`）就返回堆。否则对 pivot 前缀逐项 `AdvanceAtLeastShallow(pivotID)` 并累加 `currentBlockImpact` 得 `upperBound`。`ShouldEnqueue(upperBound, limit)` 判断这个上限是否够进 Top-K 堆——不够就走 else 分支推进一个词项，够才对 pivotID 对齐的词项逐个 `Score()` 入堆。

### 第五步：打分与推进

`Score()` 只在 `freqDecoded` 为假时解码词频（`decodeTfs`），然后算 `tf = freq/(freq + k1*((1-b)+b*(propLength/averagePropLength)))`，`score = tf*idf*propertyBoost`。`Score` 不推进指针，推进由外层 `Advance()` 完成：块内 `blockDataIdx++`，越过块尾就换块 `decodeBlock()`，最后跳过墓碑与过滤。另一个路径 `FindMinIDWand`（`terms.go`）用 `CurrentBlockImpact()` 做类似的 pivot 判定，但它是 memtable 解码词项（`Term` 结构）的版本，块上限退化为 `idf*propertyBoost`——因为内存词项没有块元数据。

### 第六步：一致性与副作用

`CreateDiskTerm` 通过 `GetConsistentView()` 固定段集合，把 `ReleaseView` 交给调用方，保证从构造迭代器到打分结束期间段不会被合并删除。墓碑与过滤集合在构造期就绑进迭代器（`primeCursors` 把 `tombCur` / `memTombCur` / `filterCur` 绑到位图），`advanceOnTombstoneOrFilter` 在每次推进后把指针挪到有效 docID。空过滤集合直接让 `newSegmentBlockMaxFromNode` 返回 nil——本段不参与。这些细节说明块剪枝不是一个孤立的算法，它嵌在段生命周期、墓碑与过滤的整套读路径里。

## 一次操作里数据怎么变

假设某倒排段上词项 `database` 有 300 条帖子，分成 3 块（128/128/44），当前 Top-K 堆里最差分数 `worstDist = 2.4`，块上限分别是 3.1、1.2、0.6。

| 步 | 动作 | 当前块 | `currentBlockImpact` | `idPointer` | 决策 |
|---|---|---|---|---|---|
| 0 | `loadBlockEntries` 读出 3 个块头 | — | — | — | 只解 60 字节块头 |
| 1 | `decodeBlock()` 解第 0 块 | 0 | 3.1 | 第 0 块首 docID | 就位 |
| 2 | pivot 扫描累加 `idf*boost`，得 pivotID | 0 | 3.1 | 第 0 块首 docID | 进入上界比较 |
| 3 | `ShouldEnqueue(upperBound=3.1, limit)` | 0 | 3.1 | 不变 | 真 → 对 pivotID 打分入堆 |
| 4 | `Advance()` 越过第 0 块尾换块 | 1 | 1.2 | 第 1 块首 docID | 只解块头 + docID |
| 5 | `AdvanceAtLeastShallow(pivotID)` 因 `currentBlockMaxId < pivotID` 推块 | 2 | 0.6 | 第 2 块首 docID | 块头指针前移，块数据未解 |
| 6 | `upperBound=0.6 < worstDist` → else 分支推进 | 2 | 0.6 | 跳到下一块/耗尽 | 整块未打分 |

第 5、6 步是剪枝的实质：第 1 块上限 1.2、第 2 块上限 0.6 都够不着 2.4 的门槛，于是这两块的 128+44 条帖子一条都没解码词频、没算 BM25 分——省下的是 `decodeTfs`、`propLengthOf`、`Score` 以及入堆比较这一整条链路。若换成逐条打分，这 172 条帖子每条都要做一次浮点 tf 与一次堆判断。

### pivot 对齐时为什么不打分也推进

第 6 步的 else 分支里，如果 pivotID 已经对齐某个词项的 `idPointer`（即 `pivotID == firstTerm.idPointer`），说明这个词项当前正停在 pivot 文档上，但整块上界仍不够进堆——此时仍要对该词项调 `Advance()` 跳过 pivot，否则下一轮 pivot 会卡在同一个 docID 上死循环。源码注释把这条称为延迟墓碑命中（`deferTombstoneToScore`）的推进路径：即使不打分，指针也必须往前走。这是剪枝循环最容易写错的地方——「跳过」不等于「什么都不做」，指针推进是维持循环收敛的不变量。

### 全局 idf 汇总后才定上限

`createDiskTermFromCV` 为每个 job 收集 `idfCounts`（词项在各段的帖子数），`wandBlock` 在各 job 并行完成后汇总成 `globalIdfs`，再 `SetIdf` 把每个 `SegmentBlockMax` 的 `currentBlockImpact` 重算一遍。所以在 `DoBlockMaxWand` 真正开始 pivot 循环之前，所有块上限都已按全局 idf 更新——段内局部 idf 不参与剪枝判定。这是一个容易被忽略的数据流：块头在写盘时只存原始量，idf 在查询期跨段汇总后才注入，两者在 `SetIdf` 这一行会合。

### 假上界与真上界

块上限用 `MaxImpactTf` 与 `MaxImpactPropLength` 组合，可能来自块内不同帖子，因此它是「宽松上界」：真实最高分 ≤ 算出的上界。宽松意味着偶尔会「以为够、实际不够」，多打分但不剪错；反过来若低估上界就会剪掉真 Top-K。测试 `segment_blockmax_impact_test.go` 锁死了这条不变量——必须用块头里记录的属性长度，不能用当前驻留值。

### 单值段的退化

`docCount <= ENCODE_AS_FULL_BYTES` 时 `loadBlockEntries` 走单值分支：直接把唯一帖子解出来，造一个 `BlockEntry`（`MaxImpactTf` 取该帖词频、`MaxImpactPropLength` 取它的属性长度），`decodeBlock()` 也照常 seed 上界。这类段只有一条帖子，谈不上剪枝，但源码注释明确写了「若把 `currentBlockImpact` 留在 0，堆满后这条唯一文档会被误剪」，所以单值分支仍需算出上界。另有一条 `len(blockEntries)==0` 的退化（`computeCurrentBlockImpact` 返回 `idf*propertyBoost`）属于完全没有块元数据的内存构造路径，与单值段不是同一回事。

## 关键取舍

### 取舍一：块上限用原始量而非预存分数

存一个 `float32 maxScore` 更省空间、算得更快，但 BM25 分数依赖查询期才确定的 `idf`、`k1`、`b`、`averagePropLength`、`propertyBoost`。存原始量让同一份段能服务不同查询配置与属性 boost，代价是每条词项每次构造迭代器都要重算上界。这是「写一次、查多次」场景下典型的以计算换灵活。

### 取舍二：块大小 128 固定而非自适应

`BLOCK_SIZE = 128` 是编译期常量。自适应块大小能按词项频率调剪枝粒度，但会让块头解析、偏移计算、解码缓冲全部复杂化。固定值让块头解析可以一次 `DecodeBlockEntryInto` 连续解完，也让 `blockDataSize` 只在末块特殊处理。代价是冷词项（帖子少）也按 128 分块，块头占比偏高——源码对单值段做了专门退化来缓解。

### 取舍三：深推进与浅推进分离

`AdvanceAtLeast` 与 `AdvanceAtLeastShallow` 两套推进逻辑并存，前者用于「要打分」的路径（解块数据、跳墓碑），后者用于「只更新上界」的路径（动块头、不解码）。分开让上界循环极轻，代价是两个函数要维护一致的不变量（测试里有专门的对照），且 shallow advance 会打乱 `idPointer` 排序，`DoBlockMaxWand` 用 `needFullSort` / `reinsertRight` 两套重排策略来修复。

### 取舍四：只在全倒排桶启用

`wandBlock` 首先检查 `qstats.allBucketsAreInverted`，任何一个属性桶不是倒排策略就回退老路径。这让 BlockMax 的正确性前提（每个桶都有块元数据）被显式检查，代价是混合策略的 collection 享受不到剪枝。回退是安全的一侧：宁可慢，不可剪错。

## 边界与常见误解

**误解一：以为块上限是预存的分数。** 不是。块头存的是 `MaxImpactTf` 与 `MaxImpactPropLength` 两个原始量，`computeCurrentBlockImpact` 在查询期用当前 `idf`/`k1`/`b`/`averagePropLength`/`propertyBoost` 现算。这让段与查询配置解耦。

**误解二：以为 `MaxImpactTf` 与 `MaxImpactPropLength` 来自同一条帖子。** 不一定。它们分别是块内最大词频与产生最大影响的属性长度，可能属于不同帖子，所以算出的上界是宽松的——只会多打分，不会剪错。

**误解三：以为跳块就是跳过 docID。** 有两种跳法。`AdvanceAtLeastShallow` 只推块头指针、不解码块数据；else 分支的上界不足推进也不打分。两者都省掉的是 `decodeTfs` + `Score` 这条链路，不是简单地把 docID 加一。

**误解四：以为 `BLOCK_SIZE` 与 `blockMaxBufferSize` 是一回事。** 不是。前者是逻辑分块大小 128，定义在 `terms_block.go`；后者是 4KB 预读缓冲，定义在 `segment_blockmax.go`，用于非 mmap 路径的 `preadInto`。一个是索引粒度，一个是 IO 粒度。

**误解五：以为 boost 可以忽略。** 不能。pivot 扫描与上界累加都用 `idf*propertyBoost`，`computeCurrentBlockImpact` 也乘 boost。用裸 idf 会让 boosted 属性的真 Top-K 被错误剪掉——源码注释与测试都钉住了这条。

**误解六：以为所有 BM25 查询都走 BlockMax。** 不是。`wandBlock` 只在 `allBucketsAreInverted` 时启用，否则回退 `wandFromStats`；memtable 词项走 `Term.CurrentBlockImpact()` 的退化上界。启用条件是路径级的，不是每词项动态决定。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/lsmkv/segment_blockmax.go` | `SegmentBlockMax` | 词项在单段上的块迭代器，热字段前置 |
| `adapters/repos/db/lsmkv/segment_blockmax.go` | `loadBlockEntries` | 从段节点读块头数组与 docCount |
| `adapters/repos/db/lsmkv/segment_blockmax.go` | `computeCurrentBlockImpact` | 用块头原始量算 BM25 贡献上界 |
| `adapters/repos/db/lsmkv/segment_blockmax.go` | `AdvanceAtLeastShallow` | 只推块头、不解码的浅推进 |
| `adapters/repos/db/lsmkv/segment_blockmax.go` | `decodeBlock` | 解块数据 docID 并给上界字段就位 |
| `adapters/repos/db/inverted/terms/terms_block.go` | `BLOCK_SIZE` / `ENCODE_AS_FULL_BYTES` | 128 条分块与单值退化阈值 |
| `adapters/repos/db/inverted/terms/terms_block.go` | `BlockEntry` / `DecodeBlockEntryInto` | 20 字节块头布局与批量解码 |
| `adapters/repos/db/lsmkv/segment_serialization_inverted.go` | `createBlocks` | 写盘时算块头最大词频与属性长度 |
| `adapters/repos/db/lsmkv/search_segment.go` | `DoBlockMaxWand` | pivot 扫描、上界比较与跳块主循环 |
| `adapters/repos/db/lsmkv/search_segment.go` | `ShouldEnqueue` | 上界能否进 Top-K 堆的判定 |
| `adapters/repos/db/inverted/bm25_searcher_block.go` | `wandBlock` / `allBucketsAreInverted` | 启用条件与回退判定 |
| `adapters/repos/db/lsmkv/bucket.go` | `CreateDiskTerm` | 按一致性视图构造每段每词迭代器 |
| `adapters/repos/db/lsmkv/segment_inverted.go` | `getInvertedNodeAndDocCount` | 倒排词项的段索引下降（构造期复用） |
| `adapters/repos/db/inverted/terms/terms.go` | `FindMinIDWand` | 内存词项的 pivot 判定对照版本 |

## 参考

- [Weaviate 源码仓库](https://github.com/weaviate/weaviate)：`adapters/repos/db/lsmkv/` 与 `inverted/` 下块编码、迭代器与 WAND 主循环的出处。
- [BlockMax WAND 论文（arXiv:1704.05115）](https://arxiv.org/abs/1704.05115)：块上限与 pivot 选取的原始算法描述。
- [Elastic：Faster top-K retrieval with BlockMax WAND](https://www.elastic.co/blog/faster-retrieval-of-top-hits-in-a-bm25-based-search-engine)：块最大值剪枝在工程检索系统里的实践。
- [Weaviate BM25 文档](https://docs.weaviate.io/weaviate/search/bm25)：BM25 参数与属性 boost 的使用方式。

## 与主核 / AI 的关系

主核 `engine/db/` 的检索没有对应的 BlockMax 倒排剪枝——它更偏向精确索引路径。对照这一页，五条工程启示：

1. **上界必须与真实打分同口径。** 块上限用 `idf*propertyBoost`，pivot 扫描也用同一式；任何一边漏乘 boost 都会剪掉真 Top-K。给 agent 写近似剪枝时，把「上界函数」与「打分函数」放在一起维护，并写不变量测试锁住「上界 ≥ 真实分」。

2. **宽松上界是安全的，低估上界是致命的。** `MaxImpactTf` 与 `MaxImpactPropLength` 可能来自不同帖子，算出的上界偏大只多打分；反过来用错属性长度就剪错。近似优化要朝「宁可多算、不可漏算」的一侧偏。

3. **把元数据存成原始量而非派生结果，换取配置灵活。** 块头存 tf 与 propLength 而非预存分数，让同一段能服务不同 idf、boost 与 BM25 参数。agent 的缓存层也应尽量存「可重组」的原始量，而不是绑定某个查询配置的成品。

4. **浅推进与深推进分离让热路径极轻。** 上界循环只动块头标量，打分循环才解数据。把「粗筛」与「精算」拆成两套函数，能让粗筛保持缓存友好——代价是要用测试守住两套指针的不变量。

5. **启用条件要显式检查而非隐式假设。** `allBucketsAreInverted` 不满足就回退老路径，避免在不具备块元数据的桶上错误剪枝。给 agent 设计优化路径时，必须把「前提不成立时降级到安全路径」写成第一道门，而不是假设输入总是理想形态。
