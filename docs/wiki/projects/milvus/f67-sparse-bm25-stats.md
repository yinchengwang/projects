---
project: milvus
feature: sparse-bm25-stats
title: 稀疏索引与 BM25 统计字段
page_type: feature
schema_version: 2
refs:
  - path: internal/storage/stats.go
    symbols: [BM25Stats, NewBM25Stats, AppendBytes, rowsWithToken, numRow, numToken, BuildIDF, bm25TermIDF, GetAvgdl, Serialize, Deserialize]
  - path: internal/storage/bm25_stats_concurrent.go
    symbols: [ConcurrentBM25Stats, BuildIDF, Merge, numRow, rowsWithToken, shardLocks]
  - path: internal/querynodev2/delegator/idf_oracle.go
    symbols: [IDFOracle, idfOracle, BuildIDF, statsTable, SyncDistribution, current, sealedBm25Stats]
  - path: internal/querynodev2/delegator/delegator_data.go
    symbols: [BatchRun, BuildIDF, SetBM25Params, SparseVectorDataToPlaceholderGroupBytes]
  - path: internal/querynodev2/delegator/util.go
    symbols: [SetBM25Params, Bm25Avgdl, SerializedExprPlan, PlanNode_VectorAnns]
  - path: internal/util/indexparamcheck/constraints.go
    symbols: [BM25K1, BM25B, SparseDropRatioBuild, SparseInvertedIndexAlgo, SparseFloatVectorMetrics, SparseMetrics]
---

# 稀疏索引与 BM25 统计字段

## 先讲个场景

用户在 Milvus 里存一批文档，每篇文档经过分析器切词后变成一个稀疏向量：下标是词表里的词 ID，值是这个词在文档里的词频。查询时用户输入一句话，也切成一个稀疏查询向量。朴素的稀疏点积会把"常见词"和"稀有词"一视同仁，结果里到处都是"的""是""在"这类高频词命中的文档，真正相关的反而排不上去。BM25 要解决的正是这件事：给每个查询词乘一个逆文档频率权重，词越稀有权重越高，同时按文档长度做归一，避免长文档因为词多就天生占便宜。

难点在于：逆文档频率要统计"包含某个词的文档数"，平均文档长度要统计"全部分词的平均数"——这些都是跨段的全局量，不能靠单条向量算出来。Milvus 的做法是把这些量单独做成 BM25 统计字段（`BM25Stats`），随写入累加、随段封存落盘、随段加载进内存，查询时由 `idfOracle` 把各段统计汇总成 shard 级的当前视图，再据此把查询词频换算成带权稀疏向量。稀疏索引本身只负责按非零项快速定位候选，BM25 负责算分——两者分工明确。

这一页要讲清楚的就是这条链：统计字段长什么样、它怎么累加与合并、查询时怎么用它把词频变成 IDF 权重、长度归一因子从哪来、以及为什么同一个词在不同段视图下权重会变。

<figure class="wiki-viz" data-viz="milvus-bm25-stats-layout" data-kind="struct-layout" data-title="BM25Stats 的词频、文档数与总词数字段布局"></figure>

## 一句话职责

`BM25Stats` 把稀疏文本字段的全局统计量收成三个数——`rowsWithToken`（每个词出现在多少行）、`numRow`（总行数）、`numToken`（总词数）——查询时 `idfOracle.BuildIDF` 用它们把查询词频换算成带逆文档频率的稀疏向量，`GetAvgdl` 给出长度归一的平均文档长。

## 机制是什么

### BM25 统计不跟着单行走，是段级聚合量

`internal/storage/stats.go` 里 `BM25Stats` 结构体只有三个字段：`rowsWithToken`（注释写 "mapping token => row num include token"，即每个词出现在多少行）、`numRow`（总行数）、`numToken`（总词数）。注意它**不存每个词在每行出现几次**——那是稀疏向量本身的事；统计字段只关心"多少行含这个词"这个文档频率。这个取舍让统计结构非常小：一个词一个整数，而不是一行一个词频表。

### 写入时按稀疏行累加

`AppendBytes` 接收稀疏向量的字节表示，逐元素取出词 ID 与词频：`index := SparseFloatRowIndexAt`、`value := SparseFloatRowValueAt`，对每个词把 `rowsWithToken.add(index, 1)` 加一行，把 `numToken += int64(value)` 累加词频，最后 `numRow += 1`。关键细节是文档频率只加 1——同一行里同一个词出现 5 次也只是"这行含这个词"，而总词数加的是词频值。这正是 BM25 区分"词频"与"文档频率"的地方。

### 合并与相减支持段的增删

`Merge` 把另一个 `BM25Stats` 的 `rowsWithToken`、行数、词数全部相加，`Minus` 相减。`ValidateDelta` 在发布替换前做完整性校验：算出的行数、词数不能为负，每个词的文档频率不能为负、不能超过总行数、不能超过 `math.MaxInt32`。`ApplyDelta` 在校验通过后先减后加，并清掉频率为 0 的词键，词表大幅缩小还会压缩分片 map。这组方法服务于段生命周期——段加载进目标视图时合并统计，段离开时减去统计，且相减结果必须自洽。

### IDF 公式把稀有词权重放大

`BuildIDF(tf)` 遍历查询稀疏行的每个元素，把词频 `value`、总行数 `numRow`、该词的文档频率 `nq` 交给 `bm25TermIDF`，公式是 `value * log(1 + (numRow - nq + 0.5) / (nq + 0.5))`。当 `nq` 很小（稀有词），分子大、分母小，对数值大，权重高；当 `nq` 接近 `numRow`（几乎所有文档都含这个词），分子接近 0，权重接近 0。这就是"高频词权重低、稀有词权重高"的数学根据。注意乘进去的是查询词的词频 `value`——查询里重复出现的词也会被放大。

### 长度归一是另一个数：avgdl

`GetAvgdl()` 返回 `numToken / numRow`，即平均每个文档的分词数；任一项为 0 时返回 0。这个数不是 IDF 的一部分，而是 BM25 打分里的文档长度归一因子。`delegator_data.go` 里拿到 `avgdl` 后调 `SetBM25Params` 把它写进查询计划的 `queryInfo.Bm25Avgdl`——也就是说，长度归一是在查询计划层生效的，长文档与短文档的差距在这一步拉开。

### 并发版统计用分片锁

`internal/storage/bm25_stats_concurrent.go` 的 `ConcurrentBM25Stats` 把词表拆成 `bm25StatsShards` 个分片，每片一把 `sync.RWMutex`，行数与词数用 `atomic.Int64`。`Merge` / `MergeFrom` 可并发，`BuildIDF` 对每个词只锁对应分片读文档频率，最后再读行数——注释特意说明这个顺序保证不会读到"含某词的行数大于总行数"的负 IDF。`BuildIDFUnlocked` 是给"保证无并发写"的调用方准备的快速路径，注释写锁切换在循环里会让速度慢约一倍。

### idfOracle 把段统计汇总成 shard 当前视图

`internal/querynodev2/delegator/idf_oracle.go` 的 `idfOracle` 持有 `current`（一个 `statsTable`，按字段存 `ConcurrentBM25Stats`）、`growing`（增长段统计）、`sealed`（封存段统计）。`RegisterGrowing` / `UpdateGrowing` 把增长段统计并入 `current`，`LoadSealed` 从远端下载封存段统计到本地目录。`SyncDistribution` 按目标快照激活或停用封存段：进入目标的段把统计并进 `current`，离开的段减去贡献。查询时 `BuildIDF` 只读 `current`，因此同一个词在不同目标版本下的文档频率不同，权重自然不同。

<figure class="wiki-viz" data-viz="milvus-bm25-idf-trace" data-kind="trace-path" data-title="查询词频经 IDF 权重与长度归一得到最终分的轨迹"></figure>

## 数据结构长什么样

### 一份统计是三个数加一个分片词表

`BM25Stats` 的逻辑结构可以看成：顶部两个 `int64`（`numRow`、`numToken`）加一张 `rowsWithToken` 表。这张表按 `shardOf(key)` 拆成若干 map，每个 map 是 `uint32`（词 ID）到 `int32`（含该词的行数）的映射。序列化时先写 `BM25VERSION`（常量 0），再写 `numRow`、`numToken`，最后遍历所有分片写键值对，每个键 4 字节、值 4 字节。反序列化 `Deserialize` 从 20 字节头部之后按 8 字节一组读回，并按分片累加——分片结构因此是纯内存优化，落到文件里就是扁平的键值对。

### 分片是并发合并的单位

`bm25TokenCounts` 的分片设计让不同词的合并可以并行：`ConcurrentBM25Stats.apply` 对每个来源分片加锁写入目标分片，`MergeFrom` 合并两个并发统计时按分片推进。分片数 `bm25StatsShards` 是编译期常量，`shardOf(key)` 把词 ID 映射到分片。这样设计的原因是 shard 级统计要同时服务多个段的并发加载——读锁只加在正在合并的分片上，不会阻塞其他词的查询。

分片还带来一个有用的性质：词表大小与文档数无关，只跟词表规模有关。即使集合有上亿行，`rowsWithToken` 的表项数最多等于词表大小，每个表项只占 8 字节（4 字节词 ID + 4 字节行数）。这也是为什么 `MemSize()` 用 `BM25StatsBytesPerEntry` 乘表项数来估算内存——统计的内存占用可以精确预测，不会随行数线性膨胀。代价是词表倾斜时某个分片可能聚集大量热点词，并发收益下降，但分片锁的粒度已经足够让大多数段加载并行推进。

### 封存段统计落在本地文件目录

`sealedBm25Stats` 记录 `localDir`、`fieldList`、`diskSize`、`activate`、`version`。`streamLoad` 从远端把统计文件下载到本地 `{dirPath}/{channel}/{segmentID}-{随机}/` 下的 `{fieldID}/{i}.data` 路径；`needParse` 为真时用 `TeeReader` 一边落盘一边反序列化，实现流式加载而不必先整文件读入内存。`fetchFieldsLocked` 按字段目录逐个读文件、调 `DeserializeFromReader` 累加成字段统计。统计文件因此是"可流式解析、可只加载缺失字段"的形态。

### 查询计划里只多一个 avgdl 字段

`SetBM25Params` 反序列化 `SerializedExprPlan`，找到 `PlanNode_VectorAnns` 节点，把 `queryInfo.Bm25Avgdl` 设为算出的 `avgdl`，再序列化回去。只有一个字段被改写，其他计划结构不动。节点类型不是 `PlanNode_VectorAnns` 时走 default 分支只打日志不报错。这个设计让 BM25 的长度归一以最小侵入方式注入现有查询计划。

### 参数侧的三个 BM25 常量

`constraints.go` 里 `BM25K1 = "bm25_k1"`、`BM25B = "bm25_b"` 是 BM25 打分公式的两个超参键，`SparseDropRatioBuild`、`SparseInvertedIndexAlgo` 是稀疏索引构建参数，度量表里 `SparseFloatVectorMetrics = [IP, BM25]`、`SparseMetrics = [IP, BM25]` 说明 BM25 是稀疏向量专属度量，与浮点向量的 L2/IP/COSINE 分表。`SparseInvertedIndexAlgos` 列出 `TAAT_NAIVE`、`DAAT_WAND`、`DAAT_MAXSCORE`、`BLOCK_MAX_MAXSCORE`、`BLOCK_MAX_WAND`、`SINDI` 六种算法——稀疏索引的"怎么查"与 BM25 的"怎么打分"是两层。

<figure class="wiki-viz" data-viz="milvus-bm25-df-state" data-kind="collection-state" data-title="当前段视图里查询词项的文档频率状态"></figure>

## 怎么实现的

### 第一步：写入时把文本切成稀疏向量并同时累加统计

文本字段经分析器切词后得到词频映射，一方面写成稀疏向量行（词 ID → 词频）供索引使用，另一方面 `BM25Stats.Append` / `AppendBytes` 把这一行累加进统计：`rowsWithToken` 每个词加 1（文档频率），`numToken` 加词频总和，`numRow` 加 1。这一步的关键在于统计与向量是同一写入路径的两份产物，不需要回头扫全段重新统计。

### 第二步：统计随段封存写成 binlog

段 flush 时 `BM25Stats.Serialize` 把版本、行数、词数、键值对写成一个字节流，作为 stats 类 binlog 落盘。 compaction 合并段时用 `Merge` / `Minus` 把被合并段的统计累加或相减，`internal/compaction/load_stats.go` 的 `LoadBM25StatsFromPaths` 按字段分组从路径加载统计。`internal/datanode/external/function_executor.go` 的注释说明 avgdl/IDF 需要全段计数，所以统计必须由外部函数执行器按段累积——单条写入看不出全局量。

### 第三步：段加载时进入 idfOracle 的当前视图

查询节点加载封存段时，`LoadSealed` 用 `packed.NewStatsResolverFromLoadInfo(loadInfo).BM25StatsPaths()` 解析出统计文件路径，`streamLoad` 下载到本地。注册时 `registerSealedStats` 在 oracle 读锁内把段插入 `sealed` 表，并在预加载条件下把内存统计并入 `current`。增长段则通过 `RegisterGrowing` / `UpdateGrowing` 维护在 `growing` 表里并并入 `current`。两个来源合并成 shard 级当前统计。

### 第四步：目标视图切换时同步统计

`SyncDistribution` 是 oracle 的一致性核心：它按 `snapshot.targetVersion` 判断哪些封存段应激活、哪些应停用，对需要变化的段从本地磁盘读取统计（`fetchStatsDiff` 用最多 8 个 goroutine 并发读），折成一个 diff，最后在写锁内把 diff 合并进 `current` 并发布目标版本。读取在锁外进行以缩短持锁时间；段的 `version` 字段用来检测读取期间段被 reopen 或字段被改动，检测到变化就重试，最多 `idfSyncMaxAttempts = 3` 次。这保证 `current` 始终对应一个一致的目标快照。

### 第五步：查询时把查询词频换成带权稀疏向量

`delegator_data.go` 的处理链是：`functionRunner.BatchRun(datas...)` 对查询文本跑同样的分析器，产出 `tfArray`（查询词频稀疏向量）；`idfOracle.BuildIDF(fieldID, tfArray)` 用当前统计把每个词频乘上 IDF 权重，返回 `idfSparseVector` 与 `avgdl`；`avgdl <= 0` 时直接返回（空统计不算分）；`SetBM25Params(req, avgdl)` 注入计划；最后 `SparseVectorDataToPlaceholderGroupBytes(idfSparseVector)` 把带权向量写回查询请求的 placeholder。内核拿到的查询向量已经是"稀有词权重大、常见词权重小"的形态。

### 第六步：BuildIDF 在读锁下按字段取统计

`idfOracle.BuildIDF` 在 `RLock` 下从 `current.GetStats(fieldID)` 取该字段的 `ConcurrentBM25Stats`，然后对每个查询稀疏行调 `buildIDF(tf)`。当 `targetVersion == 0`（首次目标还没同步）时走带分片锁的 `BuildIDF`，否则走 `BuildIDFUnlocked`——因为首次同步之后所有写都持写锁，读锁足够独占。这个快路径选择是注释里明确写过的性能取舍。

### 第七步：稀疏索引按非零项定位候选

BM25 算分之前，稀疏索引先把查询里非零的词定位到候选文档。`SparseInvertedIndexAlgo` 列出六种算法，`drop_ratio_build` 控制构建时丢弃低价值词的比例，`BM25K1` / `BM25B` 是内核打分公式的超参。`constraints.go` 把稀疏度量限定为 IP 与 BM25——BM25 度量走的是"带长度归一的稀疏点积"这一路径，而不是稠密向量的 L2/IP。索引层负责"哪些文档含这些词"，统计层负责"每个词权重多大、文档多长"。

### 第八步：统计与查询的一致性由版本保证

同一个词在不同段视图下文档频率不同：`current` 随目标快照切换而变。因此查询时算出的 IDF 权重取决于该查询落在哪个目标版本上。系统用 `targetVersion`、`sealedBm25Stats.version`、`schemaEpoch` 三个版本号协调：段激活状态变化、字段增删、目标切换都会推进对应版本，`SyncFunctions` 改动 BM25 字段集会让进行中的同步重试。这套机制保证"统计视图"与"段视图"对齐，不会出现段已卸载但统计还在贡献权重的错配。

## 一次操作里数据怎么变

以一次带 BM25 的全文查询为例。写入阶段，文档"向量数据库很快"被分析器切成词 `[向量, 数据库, 快]`，稀疏行写入字段，`BM25Stats.AppendBytes` 把三个词各加一行文档频率、`numToken` 加 3、`numRow` 加 1。段封存后统计被序列化成 stats binlog。查询节点加载该段时，`LoadSealed` 把统计下载到本地并在目标同步时并入 `current`：`current` 里"向量"含 100 行、"快"含 5000 行，总行数 10000、总词数 30000、`avgdl=3`。

查询"向量"时，`functionRunner.BatchRun` 产出查询词频稀疏行 `{向量: 1}`，`BuildIDF` 取 `nq=100`、`numRow=10000`，算出 `1 * log(1 + (10000-100+0.5)/(100+0.5)) ≈ log(1+98.5) ≈ 4.6`，得到带权查询向量 `{向量: 4.6}`。同一个词若换成"快"（`nq=5000`），权重只有 `log(1+1)≈0.69`——稀有词"向量"被放大了六倍多。`avgdl=3` 被写进查询计划，内核算分时对长文档做长度归一。最终稀疏索引按"向量"这个词定位候选，BM25 打分按带权向量与长度因子排序，输出 Top-K。整个过程里统计只读不写，查询不会改变任何 `BM25Stats`。值得注意的是这条链上每一步的输入输出都可在源码里定位：分析器输出是 `tfArray`，权重换算发生在 `BuildIDF`，长度因子落在 `queryInfo.Bm25Avgdl`，稀疏索引的候选定位由度量 BM25 对应的内核完成。四段各自独立，调试时可以逐段打印中间值来定位排序异常——是权重算错、长度因子没注入、还是候选根本没召回，一眼可分。

再看统计本身的生命周期：文档写入时累加，段封存时序列化，段加载时下载到本地并并入 `current`，段离开目标时从 `current` 减去，集合删除时 `Close()` 清理整个本地目录。每一步都有对应的方法与明确的所有者：`BM25Stats` 属于段，`BM25Stats` 的远程文件属于段 binlog，`sealedBm25Stats` 的本地目录属于 idfOracle，`current` 属于 shard。所有者清晰，才使得"哪个统计在什么时候对哪个查询可见"这个问题有确定答案——这正是分布式算分最容易出错的地方。反过来，如果把统计直接挂在每段查询请求上现算，既要扫全段又无法在段间共享，延迟和一致性都不可接受；这也解释了为什么 Milvus 宁可维护一整套带版本号的统计视图，也不走"查询时现算"的捷径。

## 关键取舍

**统计存文档频率而非逐行词频。** `rowsWithToken` 每个词只存"含该词的行数"，把存储从"行数×词数"降到"词数"，代价是算不出行级词频——但行级词频本来就在稀疏向量里，不需要重复存。

**分片锁换并发。** `ConcurrentBM25Stats` 把词表分片，让不同段的合并并行、查询只锁命中的分片，代价是分片数与 `shardOf` 映射固定，词表倾斜时某片会成为热点。

**锁外读统计 + 版本校正。** `SyncDistribution` 在锁外读各段统计再折成 diff，用 `version` / `schemaEpoch` 检测冲突并重试，收益是持锁时间短，代价是冲突时最多重试三次后报错。

**BuildIDF 双路径。** 首次目标同步前走带锁版本保证正确性，之后走无锁版本省去循环内的锁切换（注释说快约一倍），代价是正确性依赖"写都持写锁"这个不变量。

**BM25 与稀疏索引分层。** 稀疏索引负责按非零项定位候选（六种算法、drop ratio 构建参数），BM25 统计负责算词权重与长度归一，两者通过度量 BM25 衔接，不混在一个结构里。

## 边界与常见误解

**误解一：BM25Stats 存了每行每个词的词频。** 不存。`rowsWithToken` 只存每个词的文档频率（含该词的行数），行级词频在稀疏向量字段里，两处职责分开。

**误解二：IDF 权重来自查询端。** 不。查询端只产生查询词频 `tfArray`；IDF 权重由查询节点的 `idfOracle` 用 shard 当前统计算出，`bm25TermIDF` 在服务端执行。

**误解三：avgdl 是 IDF 公式的一部分。** 不是。`bm25TermIDF` 只用行数与文档频率算词权重；`avgdl = numToken / numRow` 是通过 `SetBM25Params` 单独写进查询计划的长度归一因子，两者在不同环节生效。

**误解四：同一个词在所有段权重相同。** 不同。`current` 随目标快照切换，段的激活/停用改变各词的文档频率，因此同一个词在不同目标版本下 IDF 权重会变。

**误解五：稀疏索引与 BM25 是同一个东西。** 不是。稀疏索引（倒排、WAND、SINDI 等）负责定位候选，BM25 统计负责打分权重；度量 BM25 只是把打分路径标出来，不代表索引用的是稠密 ANN。

**误解六：并发 BuildIDF 可能算出负权重。** 设计上避免。`ConcurrentBM25Stats` 的 `Merge` 先加行数再加词计数，`BuildIDF` 先读词计数再读行数，两者顺序配合保证 `nq <= numRow`，对数值不会为负；`Minus` 明确不能与 `BuildIDF` 并发。

**误解七：BM25 度量能用于稠密向量。** 不能。`SparseFloatVectorMetrics = [IP, BM25]`、`FloatVectorMetrics = [L2, IP, COSINE]` 分表，BM25 只对稀疏浮点向量合法，创建期按度量表拦截。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/storage/stats.go` | `BM25Stats` / `AppendBytes` | 统计字段结构、写入累加与序列化 |
| `internal/storage/stats.go` | `BuildIDF` / `bm25TermIDF` / `GetAvgdl` | IDF 权重公式与平均文档长 |
| `internal/storage/bm25_stats_concurrent.go` | `ConcurrentBM25Stats` / `BuildIDF` | 分片锁并发合并与查询快路径 |
| `internal/querynodev2/delegator/idf_oracle.go` | `idfOracle` / `SyncDistribution` | 段统计汇总与目标视图同步 |
| `internal/querynodev2/delegator/delegator_data.go` | `BatchRun` / `BuildIDF` | 查询词频到带权稀疏向量的转换链 |
| `internal/querynodev2/delegator/util.go` | `SetBM25Params` | avgdl 注入查询计划 |
| `internal/util/indexparamcheck/constraints.go` | `BM25K1` / `BM25B` / `SparseMetrics` | BM25 参数键与稀疏度量表 |

## 参考

- [Milvus 源码：stats.go](https://github.com/milvus-io/milvus/blob/master/internal/storage/stats.go)：BM25 统计结构、IDF 公式与序列化。
- [Milvus 源码：idf_oracle.go](https://github.com/milvus-io/milvus/blob/master/internal/querynodev2/delegator/idf_oracle.go)：段统计汇总与目标视图同步。
- [Milvus 文档：Full Text Search](https://milvus.io/docs/full-text-search.md)：用户侧 BM25 全文检索流程。

## 与主核 / AI 的关系

主核（`engine/db/`）若要给文本列加 BM25 全文检索，这套实现提供四条可借鉴经验：

1. **全局统计与行数据分离。** 稀疏向量存行级词频，BM25 统计只存文档频率与总数，统计随段生命周期独立 Accumulate/Minus，避免与行数据耦合。
2. **统计量可流式加载。** 统计文件先写版本与总数再写扁平键值对，`TeeReader` 边落盘边解析，段很大也不必整文件读入内存。
3. **视图切换用版本对齐。** `targetVersion`、`sealedBm25Stats.version`、`schemaEpoch` 三版本号协调统计视图与段视图，锁外读 + 版本校正保证一致性又不长时间持锁。
4. **打分参数与索引参数分层。** 稀疏索引的候选定位（算法、drop ratio）与 BM25 的打分权重（k1/b、avgdl、IDF）分属两层，通过度量 BM25 衔接，职责清晰。

对 agent 工程的启示：把"每个词多少文档含它"这类全局量单独建模并随数据生命周期维护，查询时用它把用户词频换成带权表示；区分"定位候选"与"算分排序"两个阶段；并用显式版本号保证统计视图与数据视图同步，避免读到过期权重。
