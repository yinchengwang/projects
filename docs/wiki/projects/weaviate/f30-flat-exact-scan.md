---
project: weaviate
feature: flat-exact-scan
title: Flat 精确索引：暴力全扫描与小分片
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/vector/flat/index.go
    symbols: [flat, New, Add, AddBatch, SearchByVector, searchByVector]
  - path: adapters/repos/db/vector/flat/index.go
    symbols: [findTopVectors, createDistanceCalc, insertToHeap, extractHeap, normalized]
  - path: adapters/repos/db/vector/flat/index.go
    symbols: [initBuckets, storeGenericVector, getBucket, getBucketName, getCompressedBucketName]
  - path: adapters/repos/db/vector/flat/index.go
    symbols: [searchByVectorQuantized, searchTimeRescore, findTopVectorsQuantizedCached]
  - path: adapters/repos/db/vector/flat/index.go
    symbols: [ShouldUpgrade, Upgrade, ValidateBeforeInsert, Delete, count]
---

# Flat 精确索引：暴力全扫描与小分片

## 先讲个场景

你建了一个 collection，向量索引类型选了 `flat`，灌进去两万条 768 维向量，然后发一次带 `limit = 10` 的近邻查询。客户端拿到十条结果，距离排序严丝合缝——没有近似误差，因为引擎真的把两万条向量逐条算了一遍距离。你把数据量翻十倍到二十万，查询延迟也几乎翻十倍；换成 HNSW，同样数据量的延迟却只涨一点点，代价是召回率不再是百分之百。

这正是 Flat 的定位：**用小分片上的全表扫描换精确结果**。它没有图、没有聚类、没有码本，查询时不走任何导航结构，就是把桶里所有向量过一遍距离函数，用一个大小为 `k` 的堆留住最优的十条。实现上它比 HNSW 简单得多，但"简单"不等于"随便"——有几处设计会直接影响结果正确性：距离计算前要做余弦归一化，`allow` 列表为空时整次搜索直接跳过，量化模式下的候选必须用未压缩向量重排，还有 `cachePrefilled` 这个布尔决定能不能只扫缓存而不扫底层桶。这一页沿 `searchByVector` 一路拆到 `findTopVectors`，把这些点讲清楚，并说明为什么它只适合小分片。

<figure class="wiki-viz" data-viz="weaviate-flat-codes-layout" data-kind="struct-layout" data-title="Flat 的向量桶布局：8 字节大端 ID 作键、float32 向量字节流作值，逐条平铺无需额外结构"></figure>

## 一句话职责

`flat` 是一个不改写入顺序的精确索引：`Add` 把向量归一化后按 8 字节大端编号作键写进 Replace 策略的 LSMKV 桶，`SearchByVector` 从桶游标第一条扫到最后一条、逐条算距并用大小 `k` 的最大堆筛出全局 Top-k；压缩开启时先扫量化桶取多倍候选，再用未压缩原向量并发重排，结果依然来自同一次全表遍历。

## 机制是什么

### 它解决什么

**第一，把"精确"变成一种可选项。** 向量索引家族里，HNSW 用图加速、PQ 用码本压缩，二者都引入近似。Flat 不引入任何近似结构：只要走未压缩路径，`createDistanceCalc` 对每个候选调用 `distancerProvider.SingleDist`，算的就是查询向量与候选向量的真实距离。召回率在算法层面是满的，误差只可能来自浮点实现本身。

**第二，用 LSMKV 桶替代自定义存储。** Flat 没有自己的文件格式的向量数组——向量存在 `helpers.VectorsBucketNameForID(id)` 命名的 Replace 桶里，键是 `binary.BigEndian.PutUint64(idBytes, id)` 的 8 字节，值是向量经过 `byteops.CopySliceToBytes` 转成字节的连续内存。`initBuckets` 显式关掉布隆过滤器（`WithUseBloomFilter(false)`），因为全扫描从不按键点查，布隆过滤器在这里只会白占内存；同时设 `WithPread(false)`，注释解释 mmap 在并行缓存预填时比 pread 快。

**第三，把"相等距离"的行为交回给调用方。** `extractHeap` 逆序弹出堆元素填回切片，因此返回列表严格按距离升序；相同距离的先后顺序取决于堆的弹出次序，源码没有为稳定性额外排序。对于小分片上"我就是要最准的前十条"的场景，这个契约已经够用。

### 它不解决什么

- **不提供搜索期旋钮。** `SearchByVector` 的注释直说 `params` 只为接口一致性而接收、直接忽略。想调 HNSW 的 `ef` 这类搜索努力量旋钮得换索引类型。
- **不放大数据量还能保持低延迟。** 全扫描的成本与桶内条目数线性相关，`findTopVectors` 的 `for ; key != nil ... ; key, v = cursor.Next()` 每多一条就多一次 `SingleDist`。数据量大时这是实打实的 CPU 开销。
- **不维护多向量。** `Multivector()` 固定返回 `false`，它只服务"一个 docID 一个向量"的场景。
- **不自己做压缩训练。** 压缩类型从 `flatent.UserConfig` 里读，BQ 在 `New` 时就能建量化器（不需要训练数据），RQ 则等到第一次 `Add` 触发 `initializeDimensionsAndRQ` 才建量化器并落盘。

### 上下游是谁

- **上游**：shard 的向量索引工厂按配置创建 `flat`，`AddBatch` 成批灌入时逐条转调 `Add`，删除走 `Delete`，配置更新走 `UpdateUserConfig`。
- **下游**：`lsmkv.Bucket` 的 `CursorReplace` 提供遍历，`distancer.Provider` 提供 `SingleDist`，`priorityqueue.Queue` 作为 Top-k 堆，`cache.Cache` 在压缩且预填完成时提供内存遍历。
- **邻居**：Dynamic 索引在分片小的时候把查询直接委派给同一个 `flat` 实现；超过阈值后迁到 HNSW。所以这一页的机制也是 Dynamic 小分片阶段的真实执行体。

<figure class="wiki-viz" data-viz="weaviate-flat-scan-curve" data-kind="curve-plot" data-title="分片规模增长时全扫描耗时线性上升、召回恒定在满格，两条曲线交叉处就是 Flat 的分界"></figure>

## 数据结构长什么样

### flat 结构体的关键字段

```go
type flat struct {
    id, rootPath     string
    dims             int32
    store            *lsmkv.Store
    distancerProvider distancer.Provider
    rescore          atomic.Pointer[RescorePolicy]
    compressed       atomic.Bool
    compressionType  CompressionType
    quantizer        Quantizer
    cache            *Cache
    cachePrefilled   atomic.Bool
    count            uint64
    // ...
}
```

`dims` 用原子读写：第一次 `Add` 时 `initializeDimensionsAndRQ` 用 `atomic.LoadInt32` 读到 0 才用 `len(vector)` 写入并 `setDimensions` 持久化。压缩开关用 `atomic.Bool`，`rescore` 用 `atomic.Pointer` 整体替换——注释明确说这样配置更新时不会出现"新 limit 配旧 factor"的错配，而搜索热路径不需要加锁。`count` 用 `CompareAndSwapUint64` 自旋累加，`initBuckets` 时从 `bucket.CountAsync()` 读回初值。

### 键值如何落进桶

`storeGenericVector` 的逻辑只有几行：拿一个被 pin 住的 bucket、分配 8 字节缓冲、`binary.BigEndian.PutUint64(idBytes, id)`、`bucket.Put(idBytes, vector)`。未压缩路径的 `vector` 来自 `byteSliceFromFloat32Slice`：从对象池借一个 `[]byte`，用 `byteops.CopySliceToBytes` 把 `float32` 切片按内存布局拷成字节。读回来时 `float32SliceFromByteSlice` 做反向转换。

因此桶里的每条记录就是"编号 → 定长浮点向量的字节"，没有额外的偏移表或段内索引。`findTopVectors` 拿到的 `CursorReplace` 按键升序迭代，`binary.BigEndian.Uint64(key)` 解出编号，值直接交给 `distanceCalc`。这正是选题里说的"向量逐行平铺、编号紧跟其后"——不过要准确一点：编号是键、向量字节是值，两者不是同一段数组里的相邻字段，而是 LSMKV 桶里的键值对。

### Top-k 堆与对象池

`searchByVector` 一进来就 `heap := index.pqResults.GetMax(k)`，用完 `defer index.pqResults.Put(heap)`。`pqResults` 是 `common.NewPqMaxPool(100)`，池化的是最大堆——堆顶是当前保留候选里最差的那个，`insertToHeap` 只在 `heap.Len() < limit || heap.Top().Dist > distance` 时插入，其余直接丢弃。`extractHeap` 从堆里逆序弹出填回切片，于是下标 0 是最优候选。

量化路径的堆大小不同：`searchByVectorQuantized` 用 `min(rescore, maxPresizedRescoreCandidates)`，`maxPresizedRescoreCandidates = 1024`。注释解释预算只是"保留多少候选"的上界，可以远超索引实际大小，所以预分配一个典型值、让堆自己增长，避免一次按巨大 `k` 分配。

### 压缩与缓存相关的字段怎么协作

`compressionType` 决定走哪条量化分支：`CompressionBQ` 在 `New` 里就能建量化器，因为二值量化不需要训练数据；`CompressionRQ1` / `CompressionRQ8` 要等第一次 `Add` 测出维度后才由 `initializeDimensionsAndRQ` 建量化器并 `persistRQData`。`compressed` 标志与 `quantizer` 的赋值顺序有硬约束——源码注释写明量化器必须在压缩标志置位之前赋好，因为读者一旦观察到 `Compressed() == true` 就会无锁地访问它。

`cache` 与 `cachePrefilled` 是另一对：`New` 里只有 `extractCache(uc)` 判定要缓存时才 `NewCache`，而 `Cached()` 还额外要求 `compressed` 为真——未压缩模式下即使建了缓存对象也不启用。三个条件（压缩、有缓存、预填完成）一起决定 `searchByVectorQuantized` 走内存快路还是回底层桶，这套"证明等价才走快路"的纪律是 Flat 量化路径正确性的关键。

### 距离计算函数是一个闭包

`distanceCalc` 的类型是 `func(vecAsBytes []byte) (float32, error)`。`createDistanceCalc` 返回的闭包每次调用都从 `index.pool.float32SlicePool` 借一个长度合适的 `[]float32`，把候选字节还原成浮点切片，再调 `index.distancerProvider.SingleDist(vector, candidate)`，最后归还切片。池化的意义在高 QPS 全扫描里很直接：两万条向量一次查询就要借还两万次临时切片。

量化路径的 `createDistanceCalcQuantized` 按压缩类型分三支：BQ 先把查询编码成 `uint64` 位图再走 `DistanceBetweenUint64Vectors`；RQ1 用 `NewDistancer` 拿到 5 位查询量化器再算距；RQ8 直接 `EncodeBytes` 后用 `DistanceBetweenByteVectors`；其他类型返回"unsupported quantizer data type"。

## 怎么实现的

### 入口先分流，不按配置类型按运行时状态

`SearchByVector` 第一件事是判断 `index.Compressed()`，为真走 `searchByVectorQuantized`，否则走 `searchByVector`。注释特别强调要看运行时压缩状态而不是配置里的类型：RQ 的量化器只在第一次 `Add` 后才存在，在那之前未压缩桶才是唯一完整的数据源——如果按配置分流，空索引上的第一次查询会打到还没建好的量化器上。

### 未压缩全扫描的四步

`searchByVector` 顺序是：取堆、`normalized(vector)`、拿 bucket、调 `findTopVectors`、最后 `extractHeap`。`normalized` 只在 `distancerProvider.Type() == "cosine-dot"` 时才调 `distancer.Normalize`，因为点积与余弦只在向量归一化后才相等。`findTopVectors` 把游标、距离闭包、堆和 `allow` 接起来：有 `allow` 时先 `Seek(allow.Min())` 而不是 `First()`，循环条件里用 `id <= allowMax` 提前终止——键是升序的，越过最大允许编号后再往后扫没有意义；`allow.IsEmpty()` 直接返回空结果。无 `allow` 时从 `First()` 一路扫到游标耗尽。每条候选算完距离就 `insertToHeap`，全程只有一个堆，没有先收集再排序的中间数组。

### 量化扫描为什么还要重排

`searchByVectorQuantized` 先用量化距离扫出 `rescore` 个候选（`rescore = rescore.Load().Candidates(k)`，通常是 `max(k, rescoreLimit, ceil(k*factor))`），然后从堆里弹出这些候选的 ID，用 `concurrentCacheReads`（`GOMAXPROCS*2`）个 goroutine 并发调 `vectorById` 拿未压缩原向量、算精确距离，最后把所有候选连同精确距离重新塞进大小 `k` 的堆。这一步是量化模式仍能保证较高精度的关键：粗排用压缩距离，最终名次用原向量距离。注意重排阶段的并发是按 ID 分片（`idPos := workerID; idPos += concurrentCacheReads`），结果写进预分配的 `distancesUncompressedVectors[idPos]`，不需要锁。

### 缓存快路有严格前提

量化扫描里有一条快路：`Compressed() && Cached() && cachePrefilled.Load()` 三个条件同时成立才走 `findTopVectorsQuantizedCached`，否则回到底层压缩桶。注释解释得很明白——缓存窗口会静默跳过未缓存的向量，只有确定缓存装满了全索引，遍历缓存才等价于遍历全表。`cachePrefilled` 在启动预填成功、或索引从空开始且插入期一直在 preload 时才为真；若向量只存在于 memtable 而预填看不到，它就保持为假，查询老老实实扫桶。

### 写入与删除各做什么

`Add` 先查上下文、做 `ValidateBeforeInsert`，`initOnce` 里初始化维度与 RQ，然后归一化、写桶、`preload`、CAS 累加 `count`。`AddBatch` 只是逐条转调 `Add`，没有真正的批量合并——它省的是调用方的往返，不是引擎的写入次数。`Delete` 先删缓存项，再把编号编码成 8 字节，`deleteFromBuckets` 从向量桶与压缩桶里都删一遍。

### 带距离阈值的查询是递归分页

`SearchByVectorDistance` 用一个 `recursiveSearch` 闭包反复调 `SearchByVector(totalLimit, ...)`：按 `targetDistance` 筛出满足条件的条目，遇到第一条距离超过阈值就停；结果不够且上限没到就 `searchParams.Iterate()` 放大 `totalLimit` 再搜一轮。上限来自 `newSearchByDistParams(maxLimit)`，到达时打一条 `unlimited_vector_search` 告警。这条路径把 Flat 的全扫描重复多次，所以大分片上尤其昂贵。

<figure class="wiki-viz" data-viz="weaviate-flat-scan-trace" data-kind="trace-path" data-title="一次查询扫遍全表的轨迹：游标逐条推进、算距、入堆，不满足阈值的候选被淘汰"></figure>

## 一次操作里数据怎么变

一次 `Add` 加一次 `SearchByVector(k=10)`，数据形态这样演变。

| 步 | 动作 | 桶内条目 | 堆大小 | 返回值 |
|---|---|---|---|---|
| 0 | `New` 建桶 | 0 | — | `flat` 实例，`count=0` |
| 1 | `Add(id=7, v)` 归一化写桶 | 1 | — | 键 `00…07`，值为 768×4 字节 |
| 2 | CAS 累加 | 1 | — | `count=1` |
| 3 | `SearchByVector(k=10)` 取堆 | 1 | 0 | 归一化后的查询向量 |
| 4 | 游标扫到 id=7 | 1 | 1 | `SingleDist` 出一个距离 |
| 5 | `extractHeap` | 1 | 0 | `ids=[7]`, `dists=[d]` |

灌满两万条之后，第 4 步会重复两万次：每次借一个 `float32` 临时切片、算一次 `SingleDist`、可能触发一次堆替换。堆始终不超过 10，所以内存开销与分片大小无关；时间开销则完全正比于分片大小。这就是 Flat "小分片精确、大分片昂贵"的全部原因——没有隐藏的索引结构，全表遍历就是字面意义上的全表遍历。

带 `allow` 列表时轨迹会变：`cursor.Seek(allow.Min())` 让游标直接跳到最小允许编号，中间那些不在允许集中的 ID 只被读键、不算距离，遇到 `id > allowMax` 立即收工。过滤很严格时这一步能省掉大量 `SingleDist`，但游标仍需按顺序走过区间内的所有键。

量化模式下这条轨迹会变成两轮。第一轮扫量化桶（或预填完成的缓存），每个候选算的是量化距离，堆里留下 `rescore` 个 ID——比如 `k = 10`、`rescore = 30`，堆里就是 30 个按压缩距离排序的 ID。第二轮把这 30 个 ID 分给 `GOMAXPROCS*2` 个 worker，每个 worker 按步长领 ID、调 `vectorById` 从原始向量桶取回未压缩字节、算精确距离写回数组；全部完成后再重新塞进大小 10 的堆。注意第一轮扫的是压缩桶、第二轮读的是原始桶，两个桶由 `getCompressedBucketName` 与 `getBucketName` 分开定位——这正是 `initBuckets` 在压缩类型非 `CompressionNone` 时要额外建第二个桶的原因。

还有一个边界情形值得单独记：`SearchByVectorDistance` 的阈值查询可能把这条轨迹重复多轮。第一轮取 `totalLimit` 条，按距离阈值筛选，若结果数等于 `totalLimit` 说明后面可能还有满足条件的，`searchParams.Iterate()` 把上限放大再搜一轮；直到结果不足上限、触及最大搜索上限、或遇到第一条超过阈值的距离才停。所以带阈值的 Flat 查询成本是"若干次全扫描之和"，在大分片上比固定 `k` 的查询贵得多。这也解释了为什么阈值路径属于高级用法——它把"精确"的代价成倍放大。

## 关键取舍

**精确换延迟。** Flat 不做任何近似，代价是 O(n) 查询。小分片（几千到几万条）上绝对耗时仍可接受，而且结果没有召回损失；上百万条时同样的查询会慢到无法接受，必须换 HNSW。

**简单换功能。** 没有图、没有码本、没有训练，代码路径短、故障面小；相应地没有 `ef` 这类搜索期努力量旋钮，`params` 被直接忽略。想细调搜索努力量只能换索引类型。

**桶换数组。** 向量存在通用 LSMKV Replace 桶里，复用刷盘、合并、WAL 这一整套存储设施，不用自己维护向量文件；代价是遍历要走 LSMKV 游标和键值对解码，而不是直接扫描连续原生数组。

**量化重排换内存。** 压缩模式把候选粗排放在量化桶或缓存上，重排才读原向量，显著减少要扫描的字节；代价是两遍扫描加一次并发重排，CPU 路径比纯 Flat 长。

## 边界与常见误解

- **以为 Flat 的向量存成一段连续 `float32` 数组。其实它是 LSMKV Replace 桶里的键值对**，键是大端编号、值是向量字节，遍历靠桶游标而不是数组下标。
- **以为 `SearchByVector` 会读搜索参数调努力量。其实 `params` 被接收后直接忽略**，源码注释写明只为接口一致性而存在。
- **以为 `allow` 只是结果过滤。其实它还改变扫描范围**：`allow.IsEmpty()` 直接返回空，`Seek(allow.Min())` 起扫、`id > allowMax` 提前终止，不在允许集中的 ID 根本不算距离。
- **以为量化模式扫完量化距离就返回。其实它一定用未压缩原向量重排**，粗排只决定候选池，最终名次来自精确距离。
- **以为缓存命中就永远更快。其实 `cachePrefilled` 为假时必须扫底层桶**，因为缓存窗口会静默跳过没装进去的向量，只有确定装满才等价全表。
- **以为 `AddBatch` 做了真正的批量优化。其实它逐条转调 `Add`**，省的只是调用方往返次数，引擎侧没有合并写入。
- **以为相同距离的返回顺序稳定。其实 `extractHeap` 按堆弹出次序逆序填充**，源码没有为同距离候选做稳定排序。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/vector/flat/index.go` | `flat` / `New` | 结构体字段、桶初始化、量化器与缓存的创建时机 |
| `adapters/repos/db/vector/flat/index.go` | `Add` / `AddBatch` / `Delete` | 归一化写桶、CAS 计数、逐条批量、双桶删除 |
| `adapters/repos/db/vector/flat/index.go` | `SearchByVector` / `searchByVector` | 按运行时压缩状态分流、归一化、桶遍历主链 |
| `adapters/repos/db/vector/flat/index.go` | `findTopVectors` / `insertToHeap` / `extractHeap` | 游标扫全表、Top-k 堆维护、升序结果输出 |
| `adapters/repos/db/vector/flat/index.go` | `createDistanceCalc` / `normalized` | 借还临时切片算 `SingleDist`、余弦场景归一化 |
| `adapters/repos/db/vector/flat/index.go` | `searchByVectorQuantized` / `searchTimeRescore` | 量化粗排、多倍候选、并发精确重排 |
| `adapters/repos/db/vector/flat/index.go` | `initBuckets` / `storeGenericVector` | Replace 桶选项、大端编号键的读写 |

## 参考

- [Weaviate 官方仓库：flat 索引实现](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/vector/flat)：本页所有符号的出处。
- [Weaviate 文档：向量索引类型](https://docs.weaviate.io/weaviate/database/schema/indexing#vector-index)：Flat 与 HNSW、Dynamic 的选型说明。
- [LSMKV 设计说明](https://docs.weaviate.io/weaviate/concepts/storage)：Flat 所依赖的 Replace 桶与游标遍历的底层存储模型。

## 与主核 / AI 的关系

Flat 是理解"精确基线"的最好样本：任何近似索引的召回率，最终都要拿同数据集上的全扫描结果当标尺。三条工程启示：

1. **基线实现越简单，越适合当校正器。** Flat 没有导航结构、没有训练过程，结果是算法意义上的精确 Top-k；给 agent 写近似检索时，先保留这样一条可回退的精确路径，召回回归才有参照。
2. **运行时状态比配置更适合做分流依据。** `SearchByVector` 看 `Compressed()` 而非配置类型，是因为 RQ 量化器要等第一条数据才存在。给有"延迟初始化"的组件设计入口时，按实际就绪状态分流能避开空窗口。
3. **缓存加速要有"已装满"的证明。** `cachePrefilled` 为假就退回全表扫描，体现的是"没证明等价就不能走快路"。让 agent 优化读取路径时，快路的启用条件应当是可验证的不变式，而不是"通常没事"。
