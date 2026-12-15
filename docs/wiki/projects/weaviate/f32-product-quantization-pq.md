---
project: weaviate
feature: product-quantization-pq
title: 乘积量化PQ：子空间码本与ADC距离
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/vector/compressionhelpers/product_quantization.go
    symbols: [ProductQuantizer, DistanceLookUpTable, PrecomputeTable, LookUp, buildGlobalDistances, DistanceBetweenCompressedVectors, CenterAt, Encode, Decode, ExtractCode8, DLUTPool, PQStats, CompressionRatio, NewProductQuantizer, Fit, NewDistancer, PQDistancer, DistanceToFloat]
  - path: adapters/repos/db/vector/compressionhelpers/kmeans_encoder.go
    symbols: [KMeansEncoder, NewKMeansEncoder, Fit, Encode, Centroid, centers, GraphPruning, RandomInitialization]
  - path: adapters/repos/db/vector/compressionhelpers/tile_encoder.go
    symbols: [TileEncoder, NewTileEncoder, Encode, Centroid, EncoderDistribution]
  - path: entities/vectorindex/compression/pq_data.go
    symbols: [PQSegmentEncoder, PQData, Encoder]
  - path: entities/vectorindex/hnsw/pq_config.go
    symbols: [PQConfig, DefaultPQSegments, DefaultPQCentroids, DefaultPQTrainingLimit, DefaultPQRescoreLimit, DefaultPQRescoreFactor, PQEncoderTypeKMeans, PQEncoderTypeTile, PQEncoderDistributionLogNormal]
  - path: adapters/repos/db/vector/compressionhelpers/compression.go
    symbols: [NewHNSWPQCompressor, NewHNSWPQMultiCompressor, NewProductQuantizerWithEncoders]
---

# 乘积量化PQ：子空间码本与ADC距离

## 先讲个场景

你给一个 collection 配了 1536 维嵌入，准备灌一百万条向量。每条向量按 `float32` 存是 1536 × 4 = 6144 字节，一百万条就是 6 GB——还没算 HNSW 图本身的连接表。你打开 HNSW 的 PQ 压缩开关，把段数设成 384、中心数保持默认 256，落盘后每条向量只占 384 字节，体积降到原来的十六分之一。内存降下来了，但新的疑问立刻冒出来：这 384 个字节凭什么还能算出近邻？

先回答最直觉的那个问题：PQ 不是把 1536 个数舍成低精度。它把 1536 维切成 384 段、每段 4 维，为每段单独学一套码本（256 个中心向量），然后每条向量在每段里只记录「离哪个中心最近」这一个数字。一个字节恰好能存 0 到 255，所以每段一个码字、全程 384 字节——码长等于段数不是巧合，而是「一字节一个中心索引」的直接结果。

更关键的是查距离的方式。如果先把两个 384 字节的码还原成近似向量再算距离，那就是对称量化，误差会在两边各叠一次。PQ 走的是另一条路：查询向量**不压缩**，按段对每段 256 个中心预先算好 384 × 256 = 98304 个距离，扫库时每条候选只做 384 次查表累加。这就是非对称距离计算（ADC）——一边是原精度查询，一边是压缩库向量，精度天然比「两边都压缩」高。

这一页要拆清楚的就是三件事：码本与码字在内存里怎么摆（`DistanceLookUpTable` 与 `globalDistances` 两块缓冲的分工）、ADC 的距离表怎么算出来又怎么被无分支地消费、以及段数与中心数这两个旋钮各自受什么硬约束。所有结论都回到 `compressionhelpers` 包的真实实现，不把教科书里的 PQ 直接套上来——尤其是「对称距离」那条路径在本仓确实存在，但它是给压缩向量之间用的，和查询路径不是一回事。

## 一句话职责

`ProductQuantizer` 把向量切成 `m` 段、每段用 `kms[i]`（`PQSegmentEncoder`）量化成一字节码字，落盘只占 `m` 字节；查询时由 `CenterAt` 从 `DLUTPool` 取一张 `DistanceLookUpTable`，`PrecomputeTable` 对每个「段 × 中心」算一次查询到中心的距离，扫库时 `LookUp` 只做 `m` 次查表累加并 `Wrap`，实现非对称距离估计。

## 机制是什么

### 它解决什么

**第一，把高维向量的存储压到可控区间。** `PQStats.CompressionRatio` 直接把账算出来：原始尺寸是 `dimensions × 4` 字节，压缩后是 `M` 字节（段数），比值就是压缩倍率。1536 维、384 段时是 6144 / 384 = 16 倍。这个倍率不依赖数据分布，只取决于维度与段数——它是一条可以用配置直接推算的确定值。

**第二，用非对称换精度。** 查询侧保留原始 `float32` 精度，只在码本中心上做距离查表；库侧存一字节码字。`PrecomputeTable` 里参与距离计算的是 `lut.center[i]`（查询向量按段切开的子段）与 `pq.kms[i].Centroid(byte(c))`（第 i 段的第 c 个中心），而不是某个被压缩的查询码。查询没有被再次量化，误差只来自库向量一侧——这正是 ADC 比对称编码准的原因。

**第三，把热路径的分支全部搬进预计算。** `PrecomputeTable` 一次把 `segments × centroids` 个距离写进 `distances` 缓冲；`LookUp` 从此「无分支」——源码注释明说它已经不能懒计算，必须先预计算，并为此做了 8 路手工展开。查表函数 `codeDist` 只是 `distances[segment*centroids + int(code)]` 的一次数组索引。

<figure class="wiki-viz" data-viz="weaviate-pq-codebook-layout" data-kind="struct-layout" data-title="PQ 子量化器码本与分段码的布局：每段一个码本、每码一字节"></figure>

### 它不解决什么

- **不是无损压缩。** `Decode` 把每个码字替换成该段对应中心的坐标再拼回去，得到的是近似向量，不是原值。段数越少、中心越少，近似越粗。
- **不在查询时训练码本。** `Fit` 必须先从训练数据学出每段的中心，随后 `buildGlobalDistances` 把中心间距离也预计算好。跳过 `Fit` 直接编码会读到空中心表。
- **不自动决定段数。** 默认配置里 `DefaultPQSegments` 是 0，意味着开启 PQ 时必须由用户给出段数；`DefaultPQCentroids` 是 256，恰好顶住一字节的编码上限。
- **不负责重排。** PQ 估距只是粗排，真正的精确重排由上层压缩助手的 rescore 承担，相关默认值是 `DefaultPQRescoreLimit` 与 `DefaultPQRescoreFactor`。
- **不把两种距离混用。** 有 `lut` 的 `PQDistancer` 走 ADC；`NewCompressedQuantizerDistancer` 造出的实例 `lut` 为 nil，`Distance` 会改走 `DistanceBetweenCompressedVectors` 的对称路径。两条路的数值语义不同，不能放在同一个分数序列里直接比较。

### 上下游是谁

- **上游**：`compression.go` 的 `NewHNSWPQCompressor` 与 `NewHNSWPQMultiCompressor` 按配置构造量化器，恢复场景走 `NewProductQuantizerWithEncoders`；配置来自 `pq_config.go` 的 `PQConfig`，其中 `PQEncoderTypeKMeans`、`PQEncoderTypeTile` 与 `PQEncoderDistributionLogNormal` 决定编码器种类与分布假设。
- **下游**：编码后的 `[]byte` 由压缩向量压缩器写进 LSM 桶；查询时 `quantizedVectorsCompressor` 用 `NewDistancer` 造出 `PQDistancer`，逐条调 `Distance`。
- **邻居**：`KMeansEncoder` 与 `TileEncoder` 都实现 `PQSegmentEncoder` 接口，持久化时写进 `PQData`；距离度量由 `distancer.Provider` 注入，`Step` 用于预计算、`Wrap` 用于收尾。

## 数据结构长什么样

### `ProductQuantizer` 的字段分组

```go
type ProductQuantizer struct {
    ks                  int // centroids
    m                   int // segments
    ds                  int // dimensions per segment
    distance            distancer.Provider
    dimensions          int
    kms                 []ent.PQSegmentEncoder
    encoderType         ent.Encoder
    encoderDistribution EncoderDistribution
    dlutPool            *DLUTPool
    trainingLimit       int
    globalDistances     []float32
    logger              logrus.FieldLogger
}
```

三个整数 `ks`、`m`、`ds` 是全部几何信息：段数、每段中心数、每段维度，且 `ds = dimensions / m`。`kms` 长度等于 `m`，每个元素负责一个子空间的编码与解码；`globalDistances` 是另一个大缓冲，长度 `m × ks × ks`，专门服务压缩向量之间的对称距离。`dlutPool` 是 `sync.Pool` 包装的距离表池，避免每次查询都分配一张 98304 元素的表。

| 字段 | 语义 | 谁写它 | 谁读它 |
|---|---|---|---|
| `ks` | 每段中心数，上限 256 | `NewProductQuantizer` 从配置取 | `PrecomputeTable`、`buildGlobalDistances` |
| `m` | 段数，等于码长 | 配置或 `len(encoders)` | `Encode`、`LookUp`、`CompressionRatio` |
| `ds` | 每段维度 | `dimensions / m` | `NewKMeansEncoder`、`PrecomputeTable` |
| `kms` | 每段一个 `PQSegmentEncoder` | `Fit` 或 `NewProductQuantizerWithEncoders` | `Encode`、`Decode`、`PrecomputeTable` |
| `globalDistances` | 段内中心两两距离 | `buildGlobalDistances` | `DistanceBetweenCompressedVectors` |
| `dlutPool` | 距离表复用池 | `NewDLUTPool` | `CenterAt`、`ReturnDistancer` |

### 码字布局：为什么码长恰好等于段数

`Encode` 的实现只有三行：分配 `codes := make([]byte, pq.m)`，对每个段调 `PutCode8(pq.kms[i].Encode(vec), codes, i)`，返回。`PutCode8` 是 `buffer[index] = code`，`ExtractCode8` 是 `encoded[index]`——两者都是最朴素的一字节读写，没有位打包。

所以 «一字节一个码字» 是这套实现的结构性事实：每个 `PQSegmentEncoder.Encode` 返回 `byte`，段数 `m` 直接就是字节数。`NewProductQuantizer` 因此硬性拒绝 `cfg.Centroids > 256`——超过 256 个中心就没有办法用单个字节表示中心索引了。`Decode` 是逆过程：对第 i 段取 `pq.kms[i].Centroid(ExtractCode8(code, i))`，把返回的中心坐标依次追加，拼成近似向量。

### `DistanceLookUpTable` 的三块内存

```go
type DistanceLookUpTable struct {
    distances  []float32
    center     [][]float32
    segments   int
    centroids  int
    flatCenter []float32
}
```

`distances` 长度是 `segments × centroids`，是 ADC 的查表主体；`center` 是把查询向量按段切开后的 `segments` 个子切片，`flatCenter` 是同一份查询向量的连续原始形态。`NewDistanceLookUpTable` 用 `ds := len(center) / segments` 算出每段宽度，再把 `center[c*ds:(c+1)*ds]` 挂到 `parsedCenter[c]`——注意这里没有复制数据，各段只是原查询向量上的窗口。

`Reset` 是复用的关键：当池里取出的表尺寸与新的 `segments`、`centroids` 不一致时，重新分配 `distances` 与 `center`，否则只重写窗口与 `flatCenter`。`flatCenter` 的用途在 `DistanceToFloat`：查询侧有 `lut` 时直接对 `x` 与 `lut.flatCenter` 调 `SingleDist`，相当于拿原始查询与自己的未量化副本算距，不经过任何码字。

### `globalDistances` 是对称矩阵，不是查表主体

`buildGlobalDistances` 分配 `m × ks × ks` 个 `float32`，对每段里每对中心算一次 `Step(cX, cY)`，填 `[segment*ks*ks + i*ks + j]`，同时把 `[j*ks + i]` 写成同一个值——因为 `Step` 应当对称，只算上三角就够了。这块缓冲供 `DistanceBetweenCompressedVectors` 使用：两个压缩向量 x、y 的距离是 `dist += globalDistances[segmentBase + cX*ks + cY]`，其中 `stride = ks*ks`。

要把它和 ADC 的 `distances` 分开记：`distances` 是「查询 × 中心」的 `m × ks`，每次查询重算；`globalDistances` 是「中心 × 中心」的 `m × ks × ks`，训练后固定。前者服务查询到库向量的非对称距离，后者服务两个库向量之间的对称距离。

### 两种编码器都实现同一个接口

`PQSegmentEncoder` 在 `entities/vectorindex/compression` 里定义，关键方法是 `Encode([]float32) byte` 与 `Centroid(byte) []float32`，所以 `ProductQuantizer` 完全不关心码本是怎么学出来的。`KMeansEncoder` 持有 `k`、`d`、`s`、`centers` 与一个 `L2SquaredProvider`，`Encode` 在 `point[s*d:(s+1)*d]` 这段上找最近中心并返回它的下标。`TileEncoder` 用 `NewTileEncoder(int(math.Log2(float64(ks))), i, distribution)` 构造，按配置的正态或对数正态分布在各段上切分位宽。两条路在 `Fit` 里按 `encoderType` 分叉，默认类型是 `PQEncoderTypeKMeans`。

<figure class="wiki-viz" data-viz="weaviate-pq-segments-curve" data-kind="curve-plot" data-title="段数增加时误差与查表长度的权衡：段越多误差越小、表越长"></figure>

## 怎么实现的

### 第 1 步：构造期的三道硬校验

`NewProductQuantizer` 在分配任何缓冲之前连拒三种配置：`cfg.Segments <= 0` 报「segments cannot be 0 nor negative」；`cfg.Centroids > 256` 报「centroids should not be higher than 256」；`dimensions % cfg.Segments != 0` 报「segments should be an integer divisor of dimensions」。接着 `parseEncoder` 与 `parseEncoderDistribution` 把字符串枚举转成内部类型，任何非法值都以错误返回。

三道校验对应三个物理事实。段数为零没有子空间可切；中心数超过 256 时一字节码字放不下索引；段数不能整除维度时 `ds` 不是整数，后面所有按 `c*ds` 取窗口的地方都会读错边界。注意默认段数是 0，所以「只开 `enabled` 不填 `segments`」会在构造期直接失败，而不是退化成什么自动推导。

### 第 2 步：`Fit` 按编码器类型分两条训练路

`Fit` 先看 `trainingLimit`：大于 0 时把训练数据截断到前 `trainingLimit` 条，默认值 `DefaultPQTrainingLimit` 是 100000。随后按 `encoderType` 分叉。`UseTileEncoder` 分支为每段建一个 `NewTileEncoder(bits, i, distribution)`，其中 `bits = int(math.Log2(float64(ks)))`，逐段 `Add` 全部训练向量后调 `Fit`。`UseKMeansEncoder` 分支先建 `pq.kms`，再用 `Concurrently` 并行跑每段：Mutex 保护一个 `errorResult`，任何一段失败就不再启动后续段。

KMeans 分支在并行结束后还有一轮完整性检查：段数为 0 报「pq encoders were not initialized」，某段为 nil 报「pq encoder for segment N was not initialized」，某段的 `centers` 为空报「pq encoder for segment N has no centroids after fitting」。这些检查不是形式主义——恢复路径里损坏的提交日志可能解出中心数不足的编码器。两个分支最后都调 `buildGlobalDistances`，把中心间对称距离一次性铺好。

### 第 3 步：`KMeansEncoder` 的训练参数不是默认 k-means

`KMeansEncoder.Fit` 里 `kmeans.New(m.k, m.d, m.s)` 之后显式改了四个参数：`DeltaThreshold = 0.01`、`IterationThreshold = 10`、`Initialization = kmeans.RandomInitialization`、`Assignment = kmeans.GraphPruning`。源码注释给了理由：随机初始化在 PQ 场景比 k-means++ 快约 20% 且召回相当；图剪枝赋值在短段上通常有约两倍加速，d = 8 时尤其明显，且不会比暴力赋值慢多少。

`m.s` 是段号，k-means 夹具用它决定读向量的哪一段。`Encode` 把 `point[m.s*m.d:(m.s+1)*m.d]` 取出来，对 `m.centers` 逐个算 `m.distance.SingleDist`，返回距离最小者的下标——这是每段一个 `byte` 的来源是代码层面直接可见的，不是文档推断。

### 第 4 步：`Encode` 逐段落码，`Decode` 逐段还原

`pq.Encode` 分配 `[]byte` 后循环 `m` 次，每次把 `pq.kms[i].Encode(vec)` 用 `PutCode8` 写到第 i 字节。`Decode` 反向：`vec := make([]float32, 0, pq.m)`，每段追加 `pq.kms[i].Centroid(ExtractCode8(code, i))`。注意 `Decode` 的容量只按 `m` 预留，实际长度会是 `m × ds`，这是近似的——每个码字换来的是该段 256 个中心之一的完整坐标，不是该段原始坐标。

`ExtractCode8` 与 `PutCode8` 都只有一行，注释写明「仅为可读性，依赖编译器内联」。这种写法让后面 `LookUp` 的 8 路展开不必担心函数调用开销。

### 第 5 步：`PQDistancer` 用 `lut` 是否为 nil 分流

`NewDistancer(a)` 先检查 `len(a) != pq.dimensions`，不符就返回一个带 `distancer.ErrVectorLength` 的 `PQDistancer` 并把错误记在 `err` 字段里；符合就调 `CenterAt(a)` 造表，返回 `PQDistancer{x: a, pq: pq, lut: lut, compressed: nil}`。`NewCompressedQuantizerDistancer(a)` 则造 `PQDistancer{x: nil, pq: pq, lut: nil, compressed: a}`。

`Distance(x)` 的分流完全由 `lut` 决定：`d.err != nil` 直接返回错误；`d.lut == nil` 时走 `pq.DistanceBetweenCompressedVectors(d.compressed, x)`；否则检查 `len(x) != d.pq.m` 后走 `pq.Distance(x, d.lut)`，也就是 `lut.LookUp(encoded, pq)`。同一结构体承载两种语义，没有第二个类型——这是读代码时最容易看漏的一处。

### 第 6 步：`CenterAt` 与 `DLUTPool` 的取还纪律

`CenterAt(vec)` 做两件事：`pq.dlutPool.Get(int(pq.m), int(pq.ks), vec)` 取表，然后 `lut.PrecomputeTable(pq, vec)` 填表。`DLUTPool` 的 `Get` 从 `sync.Pool` 取一个空 `*DistanceLookUpTable`，立刻 `Reset(segments, centroids, centers)`；`Return` 把表放回池子。`ReturnDistancer` 只在 `d.lut != nil` 时归还——压缩向量路径从未取过表，自然不需要还。

`Reset` 里那句「若尺寸不同就重新分配」是复用安全的保证：同一个池可能先后服务不同段数或不同中心数的量化器，不重新分配就会在 `setCodeDist` 时越界。池化的收益在 1536 维场景很实在——一张表 98304 个 `float32` 约 384 KB，查询 QPS 高时反复分配会显著抬高 GC 压力。

### 第 7 步：`PrecomputeTable` 是 ADC 的核心现场

```go
func (lut *DistanceLookUpTable) PrecomputeTable(pq *ProductQuantizer, queryVec []float32) {
    for i := range pq.kms {
        for c := range pq.ks {
            centroid := pq.kms[i].Centroid(byte(c))
            dist := pq.distance.Step(lut.center[i], centroid)
            lut.setCodeDist(i, byte(c), dist)
        }
    }
}
```

双重循环把「段 i 的查询子向量」对「段 i 的第 c 个中心」的距离写进 `distances[i*ks + c]`。这里的关键不是循环本身，而是参与比较的两个量：`lut.center[i]` 来自查询向量切片，`centroid` 来自码本。查询从未被 `Encode` 压缩，所以误差只来自库向量一侧。源码注释用 1536 维、每段 4 维的例子说明代价：384 段 × 256 中心 = 98304 次距离计算，仍然很快，而且换来 `LookUp` 完全无分支。

`setCodeDist` 最终落到 `posForSegmentAndCode(segment, code) = segment*centroids + int(code)`。这个一维索引布局让查表变成一次乘法加一次加法，编译器友好。

### 第 8 步：`LookUp` 的无分支 8 路累加

`LookUp` 开头有两个 `panic`，但它们是给编译器的边界检查消除提示：一个检查 `len(encoded) < len(pq.kms)`，一个检查 `len(lut.distances) < len(pq.kms)*lut.centroids`。注释明说后一个分支「不可能发生，预填充时早就 panic 了」。真正的热循环是 8 路手工展开：每轮用 `ExtractCode8(encoded, i)` 连续取 8 个码字，用 `codeDist(i, c)` 连续取 8 个距离，再 `sum += v0 + v1 + ... + v7`。尾段用普通逐段循环补齐，最后 `return pq.distance.Wrap(sum)`。

8 路展开的注释写得很诚实——「M1 macbook 上的甜蜜点，其他平台可能不同，但肯定不会有害」。它带来的收益是把循环控制与边界判断从每码一次摊薄到每 8 码一次，配合 `codeDist` 的内联，扫库时每条候选的 384 次查表几乎是纯内存顺序读。

### 第 9 步：对称路径 `DistanceBetweenCompressedVectors`

当 `lut` 为 nil 时，距离来自另一个函数。它先检查 `len(x) != pq.m || len(y) != pq.m`，不符就报「inconsistent compressed vector lengths」；然后用 `stride := pq.ks * pq.ks`，对每段算 `segmentBase := i * stride`，把 `globalDistances[segmentBase + cX*pq.ks + cY]` 累加进 `dist`，最后 `Wrap`。

这条路径的语义是「两个都已压缩的向量之间的距离」，用在 `NewCompressedQuantizerDistancer` 与 `DistanceToFloat` 的无表分支里。它与 ADC 的数值不在同一量尺：ADC 是查询原向量到码本中心的距离和，对称路径是两组码本中心之间的距离和。把两者混进同一个候选堆会破坏排序，这是调用方必须守住的边界。

### 第 10 步：`globalDistances` 的构建时机与损坏防御

`buildGlobalDistances` 在 `Fit` 末尾调用，也在 `NewProductQuantizerWithEncoders` 里恢复编码器后调用。后者多一道防御：遍历每个 `encoders[i]`，若它是 `*KMeansEncoder` 且 `len(km.centers) < pq.ks`，返回「pq segment i has N centers, fewer than the configured K configured centroids」。注释点明动机——损坏的提交日志可能解码出中心数偏少的 k-means 编码器，放任它会让 `Centroid(byte(c))` 越界。

`buildGlobalDistances` 本身利用对称性只算上三角：`for j := 0; j <= i; j++` 算一次 `Step(cX, cY)`，把值同时写到 `[i][j]` 与 `[j][i]`。这是训练阶段的一次性开销，换来查询阶段每条压缩-压缩距离只需 `m` 次加法。

### 第 11 步：`DistanceToFloat` 的两条分支

`DistanceToFloat(x)` 在 `d.lut != nil` 时调 `d.pq.distance.SingleDist(x, d.lut.flatCenter)`——用原始查询与自己的未量化副本算距，等于「精确自距离」；在 `d.lut == nil` 时把 `x` 先 `Encode` 成码，再走 `DistanceBetweenCompressedVectors(d.compressed, xComp)`。这条分支说明 `PQDistancer` 同时服务于「查询向量对库向量」与「两个码之间」两种场景，`DistanceToFloat` 必须按场景选择是否压缩输入。

### 第 12 步：持久化把码本完整写进提交日志

`PersistCompression` 调 `logger.AddPQCompression(ent.PQData{...})`，把 `Dimensions`、`EncoderType`、`Ks`、`M`、`EncoderDistribution`、`Encoders`、`TrainingLimit` 一次性写进去。恢复侧 `NewProductQuantizerWithEncoders` 用 `cfg.Segments = len(encoders)` 反推段数，先跑一遍中心数校验，再挂上 `pq.kms` 并重建 `globalDistances`。这条往返保证重启后的量化器与训练时逐字节一致——包括每段编码器自己持久化的中心或分位统计。

<figure class="wiki-viz" data-viz="weaviate-pq-adc-trace" data-kind="trace-path" data-title="查询预计算距离表再逐条累加的轨迹：表只算一次、扫库只查表"></figure>

## 一次操作里数据怎么变

拿 1536 维、`m = 384`、`ks = 256`、训练上限 10 万的配置走一遍，只看几个关键数字：

| 步 | 动作 | 关键数字 | 产生的内存 |
|---|---|---|---|
| 0 | `NewProductQuantizer` | `m=384`、`ds=4`、`ks=256` | 仅结构体与空 `dlutPool` |
| 1 | `Fit` 训练 384 段编码器 | 每段 256 个中心，随机初始化 + 图剪枝 | `kms` 384 份中心 |
| 2 | `buildGlobalDistances` | `m*ks*ks = 384×256×256` | 约 96 MiB 的 `float32` |
| 3 | 一条向量 `Encode` | 每段一字节 | 384 字节码 |
| 4 | 查询 `q` 进 `CenterAt` | `384×256 = 98304` 次 `Step` | 一张约 384 KB 的距离表 |
| 5 | 扫一条候选 `LookUp` | 48 轮 8 路 + 0 尾 = 384 次查表 | 零额外分配 |
| 6 | `ReturnDistancer` | 表回池 | 池里留存，下一查询复用 |

最值得盯住的是第 2 步与第 4 步的对比：`globalDistances` 约 96 MiB 是训练后固定的一次性成本，距离表约 384 KB 是每次查询要付的成本。两者都是「用内存换时间」，但换的东西不同——前者省掉压缩-压缩距离的中心对计算，后者省掉热路径的分支与懒计算。

第 5 步的 48 轮来自 8 路展开：`i+7 < len(pq.kms)` 时每轮处理 8 段，384 / 8 = 32 轮整……这里要按实际循环条件算，`i` 从 0 每次加 8，直到 `i+7 >= 384`，即最后一轮起点是 376，共 48 轮（0、8、…、376），尾部循环为空。也就是说 384 段恰好被 8 整除，全部走展开路径，没有尾段。

### 码字数与中心数各自卡住什么

段数 `m` 同时决定码长、距离表行数、查表次数和压缩倍率：翻倍段数，码长翻倍（内存涨），误差下降（每段更短、量化更细），但每次查询要多查一倍的表。中心数 `ks` 卡在 256 的天花板上——超过就无法用一字节表示。在 256 以内调大 `ks`，每段表达力增强，但距离表列数线性增长，`globalDistances` 更是按平方增长。这两个旋钮的取舍在 `curve-plot` 图里并排呈现。

### 为什么预计算不能被懒计算替代

早期实现可能在 `LookUp` 里第一次遇到某段某码时才算距离并缓存，本仓的注释明确否定了这条路：`LookUp is now branchless, it can no longer lazily compute distances on the fly. PrecomputeTable is called from CenterAt making sure that it's impossible to forget to precompute.` 这句话把责任边界钉死——表一定在 `CenterAt` 里算，`LookUp` 只消费，调用方无法通过忘记预计算让程序悄悄变慢或出错。

## 关键取舍

**精度换空间，且误差只在库侧。** 一字节码字把存储压到 1/16，代价是每条库向量近似化。ADC 把查询保在原始精度，把误差限制在一侧——这是选 PQ 而不是两边都量化时最核心的收益。

**段数多 versus 表长与矩阵大。** 段数翻倍让每段更短、量化更细，误差下降；但距离表行数翻倍、`globalDistances` 按段数线性放大（在中心数固定时），每次查询的查表次数也翻倍。1536 维用 384 段（每段 4 维）是本仓注释里的例子，不是通用最优。

**预内存换无分支热路径。** 每次查询先花 98304 次 `Step` 填表、占约 384 KB，换来 `LookUp` 里 8 路展开的纯查表累加。在候选集很大、每条都要算距的场景，这笔预付款会被摊薄；在极小候选集上，它未必划算。

**256 中心的硬上限。** 不是「推荐值」而是编码格式的物理约束：一个 `byte` 只能表示 256 个不同中心。`DefaultPQCentroids` 取 256 就是在顶格使用这个约束，任何 `cfg.Centroids > 256` 都在构造期被拒。

## 边界与常见误解

**误解一：以为 PQ 码能还原成原向量。** `Decode` 用每段中心坐标拼回近似值，信息在量化那一刻就丢了。段数越少、中心越少，近似越粗。

**误解二：以为中心数可以随便调大。** `NewProductQuantizer` 明确拒绝超过 256 的值，因为码字是一字节；调大到 512 不会「更准」，只会构造失败。

**误解三：以为段数可以是任意整数。** 必须整除 `dimensions`，否则 `ds` 不是整数、按 `c*ds` 切片会读错边界。构造期就会报错，不会拖到查询期。

**误解四：以为查询向量也被压成码。** ADC 的关键恰相反：`PrecomputeTable` 用 `lut.center[i]`（未量化的查询子段）对码本中心算距，查询侧不经过 `Encode`。

**误解五：以为 `LookUp` 会懒计算距离。** 注释明说它已经无分支、不能懒算，必须先由 `CenterAt` 调 `PrecomputeTable` 填好表；这是「不可能忘记预计算」的设计保证。

**误解六：以为两个压缩向量的距离也走 ADC。** 它们走 `DistanceBetweenCompressedVectors` 的对称路径，用 `globalDistances` 的段内中心两两距离，与查询路径的 `distances` 不是同一块缓冲。

**误解七：以为 PQ 一定省内存。** 主体码确实省了 16 倍，但 `globalDistances` 在 384 段、256 中心时约 96 MiB，是训练后常驻的固定成本；小分片上这笔开销可能超过省下的向量空间。

**误解八：以为 `DLUTPool` 取出的表可以直接用。** `Get` 一定会 `Reset`，尺寸不符时重新分配；跳过 `Reset` 的池化写法会在不同段数的量化器之间串味。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `adapters/repos/db/vector/compressionhelpers/product_quantization.go` | `ProductQuantizer` | 段数、中心数、码本与两块距离缓冲的持有者 |
| `adapters/repos/db/vector/compressionhelpers/product_quantization.go` | `DistanceLookUpTable` | ADC 查表主体，持有查询切片与 `flatCenter` |
| `adapters/repos/db/vector/compressionhelpers/product_quantization.go` | `PrecomputeTable` | 非对称距离表的构建现场 |
| `adapters/repos/db/vector/compressionhelpers/product_quantization.go` | `LookUp` | 8 路展开的无分支查表累加 |
| `adapters/repos/db/vector/compressionhelpers/product_quantization.go` | `buildGlobalDistances` | 压缩-压缩对称距离矩阵 |
| `adapters/repos/db/vector/compressionhelpers/product_quantization.go` | `DistanceBetweenCompressedVectors` | 两压缩向量间距离，走 `globalDistances` |
| `adapters/repos/db/vector/compressionhelpers/product_quantization.go` | `DLUTPool` | 距离表复用池，`Get` 必带 `Reset` |
| `adapters/repos/db/vector/compressionhelpers/kmeans_encoder.go` | `KMeansEncoder` | k-means 子量化器，随机初始化加图剪枝 |
| `adapters/repos/db/vector/compressionhelpers/tile_encoder.go` | `TileEncoder` | 按分布切位宽的子量化器 |
| `entities/vectorindex/compression/pq_data.go` | `PQSegmentEncoder` | 两个编码器共用的接口契约 |
| `entities/vectorindex/hnsw/pq_config.go` | `PQConfig` | 段数、中心数、训练上限与重排默认值 |

## 参考

- [Weaviate 官方文档：向量索引与压缩配置](https://docs.weaviate.io/weaviate/config-refs/schema/vector-index)
- [Product Quantization for Nearest Neighbor Search（Jégou 等）](https://hal.inria.fr/inria-00514462)
- [Weaviate GitHub 源码仓库](https://github.com/weaviate/weaviate)

## 与主核 / AI 的关系

主核的向量索引把压缩当可插拔的量化器，PQ 这一页给出五条可迁移到 AI 工程的经验：

1. **结构性上限要写进构造期校验。** 256 中心来自一字节编码格式，不是风格偏好；把这类约束放在 `NewProductQuantizer` 里拒绝，比让越界在查询期暴露便宜得多。给 agent 生成配置解析代码时，物理格式决定的上限应当是硬校验。
2. **非对称能省一半误差。** 查询保精度、库侧压缩，误差只来自一边。凡是要给近似检索设计打分路径，先问「哪一侧可以付全精度成本」，而不是默认两边都压缩。
3. **预计算把不确定性从热路径搬走。** `LookUp` 无分支的前提是 `CenterAt` 一定先填表；用「不可能忘记」的调用结构（在造 distancer 时就造表）代替「调用方记得先初始化」，是比文档约定更强的保证。
4. **复用池必须带重置。** `DLUTPool.Get` 连着 `Reset`，尺寸不符就重新分配。任何池化带尺寸参数的对象都要把「取即重置」写进接口，否则跨配置复用必然串味。
5. **对称与非对称距离不能混排。** 同一 `PQDistancer` 用 `lut` 是否为 nil 区分两种语义。给 agent 设计打分对象时，把度量语义编码进类型或构造路径，比靠调用方记住「这条是查表、那条是查矩阵」更可靠。
