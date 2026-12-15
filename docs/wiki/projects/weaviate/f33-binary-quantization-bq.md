---
project: weaviate
feature: binary-quantization-bq
title: 二值量化BQ：单比特压缩与快速距离
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/vector/compressionhelpers/binary_quantization.go
    symbols: [BinaryQuantizer, NewBinaryQuantizer, Encode, Decode, DistanceBetweenCompressedVectors, BQStats, CompressionRatio]
  - path: adapters/repos/db/vector/hnsw/distancer/hamming.go
    symbols: [HammingBitwise, hammingBitwiseImpl, bits, HammingProvider, ErrVectorLength]
  - path: adapters/repos/db/vector/hnsw/distancer/hamming_amd64.go
    symbols: [init, HammingAVX512, HammingAVX256]
  - path: adapters/repos/db/vector/compressionhelpers/compression.go
    symbols: [NewBQCompressor, NewBQMultiCompressor]
  - path: entities/vectorindex/hnsw/bq_config.go
    symbols: [BQConfig, DefaultBQRescoreLimit, DefaultBQRescoreFactor, DefaultBQEnabled]
---

# 二值量化BQ：单比特压缩与快速距离

## 先讲个场景

你有一个 1536 维的嵌入集合，用 `float32` 存是每条 6144 字节。开启 BQ 之后，压缩向量只剩 192 字节——`BinaryQuantizer.Encode` 把每一维压成一个比特：`vec[i] < 0` 记 1，否则记 0，然后每 64 个比特打进一个 `uint64`。1536 / 64 = 24 个 `uint64`，正好 192 字节，压缩比约 32 倍。

压缩只是第一半。查询时距离不再做浮点乘加：两个位图按 `uint64` 逐字异或，再对异或结果数 1 的个数，得到汉明距离。`hamming.go` 的默认实现是 `bits.OnesCount64(a[segment] ^ b[segment])`，在 x86 上 `init` 会把它换成 AVX2/AVX512 的汇编内核。一次 1536 维的距离计算变成 24 次「异或 + popcount」，候选集越大，这点越省。

但这里有个必须先纠正的误解：清单里写「维度除以八就是行长」，回源码看其实不是。`Encode` 的步长是 64——`blocks := (len + 63) >> 6`，代码里明写 `ceil(len / 64)`，每行是一个 `uint64`（8 字节）。所以正确的换算是「维度除以 64 向上取整得到 `uint64` 字数，再乘 8 才是字节数」。维度不能被 8 整除时，尾部比特用零补齐，`i == len` 时内层循环直接 `break`。这一页按源码事实走。

## 一句话职责

`BinaryQuantizer` 用 `Encode` 把每维的符号位打进 `[]uint64`（`vec[i] < 0` 置 1），用 `DistanceBetweenCompressedVectors` 调 `distancer.HammingBitwise` 做逐字异或加 `bits.OnesCount64` 的距离；`BQStats.CompressionRatio` 固定报约 32 倍，`BQConfig` 用默认重排参数 `DefaultBQRescoreLimit=512`、`DefaultBQRescoreFactor=4.0` 把粗排候选再精排一遍。

## 机制是什么

### 它解决什么

**第一，把存储压到每维一比特。** `Encode` 的输出是 `[]uint64`，长度 `blocks = (len(vec)+63) >> 6`。每维只留一个符号位，维数本身决定位图长度，与数值分布无关。这也解释了 `CompressionRatio` 为什么直接返回常数 32：原始 `dimensions × 4` 字节，压缩 `ceil(dimensions/64) × 8` 字节，对常见维度比值恒为 32。

**第二，把距离变成位运算。** `DistanceBetweenCompressedVectors` 直接 `return distancer.HammingBitwise(x, y)`，不做任何反量化。位图之间只比较「符号是否相同」，距离就是不同比特的数量。这一层极轻，HNSW 图游走或 Flat 扫描时每条候选的成本大幅下降。

**第三，按 CPU 能力自动选最快的 popcount。** `hamming_amd64.go` 的 `init` 先判 `cpu.X86.HasAMXBF16 && cpu.X86.HasAVX512`，命中就把 `hammingImpl` 换成 `asm.HammingAVX512`；否则有 AVX2 时用 `asm.HammingAVX256`。位图路径 `hammingBitwiseImpl` 在有 AVX2 时换成 `asm.HammingBitwiseAVX256`。纯 Go 兜底是 `bits.OnesCount64`，编译成单条 POPCNT 指令（在支持的 CPU 上）。

<figure class="wiki-viz" data-viz="weaviate-bq-bitmap-layout" data-kind="struct-layout" data-title="二值码按 64 位平铺：每维一比特，维度除 64 向上取整得字数"></figure>

### 它不解决什么

- **不支持解码。** `Decode` 的函数体是 `panic("unimplemented")`——一旦量化成位图，就无法还原原向量。需要精确距离时必须保留原始向量或另走重排路径，而不是调 `Decode`。
- **只比较符号，丢掉幅值。** 同一符号但幅值相差很大的两维，BQ 把它们当相等。这是粗糙排序，不是精确度量；`BQConfig` 的重排参数就是为弥补这一点而存在。
- **不保证任意维度整除。** 尾部不足 64 维时用零补齐，`if i == len { break }` 提前跳出，最后一段的高位保持为零。
- **不自己决定重排。** `BinaryQuantizer` 只产出粗排距离；重排由上层压缩助手按 `BQConfig` 完成。
- **不处理采样偏差。** 符号位以 0 为界，而不是以均值为界，所以对非零中心的嵌入分布，位图可能偏向一侧——这是使用方需要注意的输入假设，源码没有做中心化。

### 上下游是谁

- **上游**：`compression.go` 的 `NewBQCompressor` 与 `NewBQMultiCompressor` 构造 `BinaryQuantizer` 并把它装进 `quantizedVectorsCompressor[uint64]`；配置来自 `BQConfig`。
- **下游**：量化后的 `[]uint64` 由压缩助手写入 LSM 桶与 uint64 分片缓存；查询时由 `NewCompressedQuantizerDistancer` 造出 distancer，逐条调 `Distance`。
- **邻居**：`distancer` 包的 `HammingBitwise` 与 `asm` 子包的 AVX 内核共用同一份位图接口；`BQStats` 通过 `CompressionType() == "bq"` 向统计层报告压缩类型。

## 数据结构长什么样

### `BinaryQuantizer` 只有一个字段

```go
type BinaryQuantizer struct {
    distancer distancer.Provider
}
```

它没有码本、没有训练状态、没有可学习参数。`NewBinaryQuantizer(distancer)` 直接把度量 Provider 塞进去返回结构体。这与 PQ 形成鲜明对比——PQ 要 `Fit` 学码本、要维护 `globalDistances`，BQ 是纯函数式的符号抽取。

### 位图的二进制布局

`Encode` 的内层循环是理解布局的关键：

```go
blocks := (len + 63) >> 6      // ceil(len / 64)
code := make([]uint64, blocks)
i := 0
for b := range blocks {
    var bits uint64
    for bit := uint64(1); bit != 0; bit <<= 1 {
        if vec[i] < 0 {
            bits |= bit
        }
        i++
        if i == len {
            break
        }
    }
    code[b] = bits
}
```

每个 `uint64` 装 64 维，第 b 个字装维度 `[64b, 64b+63]` 的符号位；`bit` 从最低位 `1` 开始，每维左移一位。所以第 `b` 个 `uint64` 的第 `k` 位对应第 `64b+k` 维。尾部维度不足时高位置零。

| 维度范围 | 所在字 | 位偏移 | 置位条件 |
|---|---|---|---|
| 0–63 | `code[0]` | 0–63 | `vec[i] < 0` |
| 64–127 | `code[1]` | 0–63 | 同上 |
| … | … | … | … |
| 1536-N–1535 | `code[23]` | 0–(63-N) | 尾部补零 |

1536 维恰好整除 64，得 24 个 `uint64`，无补零。1600 维则是 25 个 `uint64`，最后 32 位为零——`CompressionRatio` 的注释专门举了这两个例子，说明比值都近似 32。

### 为什么用 `uint64` 而不是按字节平铺

清单里写「维度除以八就是行长」，但源码选择按 64 位字长打包，这个差异有实际后果。`Encode` 的内层以 `bit := uint64(1)` 为起点逐位左移，一个循环自然走满 64 位；选择 `uint64` 而不是 `uint8`，是为了让后续距离计算能一次对 64 维做一次异或。若按字节平铺，`hammingBitwiseImpl` 就得逐字节 `OnesCount8`，循环次数会多八倍。

`CompressionRatio` 的注释给出一整串算例：64 维是 `(64×4)/(1×8)=32`，128 维是 `(128×4)/(2×8)=32`，1536 维是 `(1536×4)/(24×8)=32`，1600 维是 `(1600×4)/(25×8)=32`。每一条都印证同一个事实：只要每个字装 64 维、每字占 8 字节，原始 `float32` 的 4 字节就对应压缩后的 1/8 字节，比值恒为 32。维度不是 64 的倍数时补零带来的偏差可以忽略，所以函数干脆忽略入参直接返回常数。

### `quantizedVectorsCompressor[uint64]` 的键与缓存

`compression.go` 里 BQ 压缩器用泛型参数 `uint64`，`storeId: binary.BigEndian.PutUint64` 与 `loadId: binary.BigEndian.Uint64` 决定码在 LSM 桶里的键序，缓存是分片 uint64 锁缓存。这意味着一条 BQ 码可以作为 `uint64` 序列整体读写，不必像 PQ 那样面对一字节码字数组。多目标向量版本只是把缓存换成多目标分片缓存，量化器本身完全复用——`NewBQCompressor` 与 `NewBQMultiCompressor` 的唯一实质差别在这一行。

### `BQConfig` 的三个旋钮

`bq_config.go` 里 `BQConfig` 只有 `Enabled`、`RescoreLimit`、`RescoreFactor` 三个字段。默认值是 `DefaultBQEnabled = false`、`DefaultBQRescoreLimit = 512`、`DefaultBQRescoreFactor = 4.0`。注释点明 `RescoreFactor` 给到 4.0 的理由：**每维一比特的粗排很粗糙，需要多留余量**（"One bit per dimension ranks candidates coarsely, so BQ keeps more headroom"）。这与 PQ 默认的 `DefaultPQRescoreFactor = 2.0` 形成对照——BQ 的粗排更粗，所以要把候选池放大更多倍再精排。`parseBQMap` 用 `OptionalBoolFromMap` 读 `enabled`、用 `parseRescoreLimit` 读倍数、用 `common.ParseRescoreFactor` 读因子；三者缺一都不改默认值。`DefaultBQEnabled`、`DefaultBQRescoreLimit`、`DefaultBQRescoreFactor` 三处定义都伴随「每维一比特很粗」的注释，这是理解 BQ 必须配重排的源码依据。

<figure class="wiki-viz" data-viz="weaviate-bq-rescore-curve" data-kind="curve-plot" data-title="维度越宽位运算加速比越大的曲线：宽向量上逐字异或放大优势"></figure>

## 怎么实现的

### 第一步：Encode 只写符号位

`Encode` 全程没有浮点运算，只有一次比较 `vec[i] < 0` 与一次按位或 `bits |= bit`。`blocks` 用 `(len + 63) >> 6` 而非 `len / 64 + 1`，保证整除时不浪费一个字。内层 `for bit := uint64(1); bit != 0; bit <<= 1` 用溢出条件 (`bit` 左移 64 次变 0) 自然走满 64 位，但当 `i == len` 时用显式 `break` 提前退出。

### 第二步：Decode 是不实现的

`Decode(compressed []uint64) []float32` 直接 `panic("unimplemented")`。这不是遗漏——单比特只保留符号，信息量不足以恢复幅值。任何想从位图还原向量的调用都会立刻失败，上层必须设计成不需要解码的路径。

### 第三步：距离走 HammingBitwise

`DistanceBetweenCompressedVectors(x, y)` 调用 `distancer.HammingBitwise(x, y)` 并原样返回。后者先检查 `len(x) != len(y)`，不符就返回包了 `ErrVectorLength` 的错误；符合则返回 `hammingBitwiseImpl(x, y)`。注意它检查的是 `uint64` 字数相等，而不是原始维度相等——两个不同维度但恰好同样字数的向量不会被这一步拒绝，这是调用方要保证的前提。

### 第四步：纯 Go 兜底是逐字异或加 popcount

`hammingBitwiseImpl` 的默认实现是：

```go
total := float32(0)
for segment := range a {
    total += float32(bits.OnesCount64(a[segment] ^ b[segment]))
}
return total
```

每个 `uint64` 字异或一次，结果里 1 的个数就是这两个字里符号不同的维度数；所有字累加就是汉明距离。切到汇编前，这段代码本身已经是「一次异或 + 一次 popcount」的紧凑循环。

### 第五步：init 按 CPU 特性升级内核

`hamming_amd64.go` 的 `init()` 检测 CPU：支持 `AMXBF16 && AVX512` 时 `hammingImpl = asm.HammingAVX512`，否则有 AVX2 时 `hammingImpl = asm.HammingAVX256`；位图路径有 AVX2 时 `hammingBitwiseImpl = asm.HammingBitwiseAVX256`。`asm` 包里还预置了 `lookup_avx`（每个字节的 popcount 查找表）与 `popcnt_constants`（位并行 popcount 的掩码常量），供汇编内核使用。ARM 分支在 `hamming_arm64.go` / `hamming_bitwise_arm64.go` 里有对应实现。

### 第六步：统计层固定报 32 倍

`BQStats.CompressionRatio(_ int) float64` 忽略传入维度，直接返回 32.0，注释逐条列出 64、128、1536、1600 维的算例。`CompressionType()` 返回 `"bq"`。这条固定值是可信的，因为位图宽度与维度严格成 64 倍比例（除补零外），比值对常见维度恒定。

### 第七步：压缩器把量化器接进存储层

`NewBQCompressor` 用 `quantizer := NewBinaryQuantizer(distance)` 造出值类型，塞进 `quantizedVectorsCompressor[uint64]`，参数里 `storeId: binary.BigEndian.PutUint64`、`loadId: binary.BigEndian.Uint64` 决定 `uint64` 键的字节序；缓存是 `cache.NewShardedUInt64LockCache`。多向量版 `NewBQMultiCompressor` 结构相同，只换成 `NewShardedMultiUInt64LockCache`。这说明 BQ 的码是 `uint64` 序列，可以整字读写和分片缓存。

<figure class="wiki-viz" data-viz="weaviate-bq-popcount-machine" data-kind="step-machine" data-title="异或后数差异位的逐字节推进：每字先异或再 popcount 累加"></figure>

## 一次操作里数据怎么变

以 128 维、`float32` 输入为例，走一次编码与距离计算：

1. **编码前**：一条向量是 128 个 `float32`，共 512 字节。
2. **分块**：`blocks = (128 + 63) >> 6 = 2`，`code := make([]uint64, 2)`，即 16 字节。
3. **第 0 字**：遍历维 0–63，`vec[i] < 0` 的位写入 `bits` 的对应位；`code[0] = bits`。
4. **第 1 字**：遍历维 64–127，同样写入 `code[1]`；此时 `i == 128 == len`，内层 `break`。
5. **查询距离**：`HammingBitwise(codeA, codeB)` 先查字数都是 2，再算 `bits.OnesCount64(codeA[0]^codeB[0]) + bits.OnesCount64(codeA[1]^codeB[1])`，得到一个 0–128 之间的整数。
6. **返回**：`float32` 化的汉明距离直接交给上层做候选排序；上层按 `BQConfig.RescoreLimit` 取更多候选，用原始向量重排。

整个过程里没有反量化，距离的整数语义贯穿到底。体积从 512 字节降到 16 字节（正好 32 倍），距离计算从 128 次浮点乘加降到 2 次异或与 2 次 popcount。

### 字数与字节数为什么容易记混

128 维里「2 个字」和「16 字节」是同一个东西的两种说法：源码按 `uint64` 分块，每字 8 字节。清单的「除以八」说的是字节数（128/8=16），源码的 `(len+63)>>6` 说的是字数（128/64=2）——两者只差一个「每字 8 字节」的常数。把这条换算写清楚，才不会在估算内存时把 BQ 码当成 128 位（实际是 128 字节浮点压成 16 字节）。同理，汉明距离循环 `for segment := range a` 遍历的是 `[]uint64`，循环次数是字数 2，不是维数 128，也不是字节数 16。

回到压缩器这一侧，`quantizedVectorsCompressor[uint64]` 的缓存键按 `BigEndian` 的 `uint64` 读写，一条 128 维 BQ 码在缓存里是 2 个 `uint64`，正好一个字对一字对齐。查询造 distancer 时，压缩向量以 `[]uint64` 形式喂给 `NewCompressedQuantizerDistancer`，距离计算全程不复制、不解码——这也是为什么 BQ 的查询延迟在大候选集上依旧可控。

### 补零只在尾部发生

把维度换成 130：`blocks = (130+63)>>6 = 3`，共 24 字节。第 2 个字只写 2 位（维 128、129），其余 62 位为零。两个这样的向量相比时，补零位异或恒为零，不会贡献距离——补零不会引入偏差，只会浪费一点空间。

### 粗排距离不能直接当精排距离

汉明距离的单位是「不同符号的维数」，与原始向量的欧氏距离或余弦相似度没有线性对应关系。`BQConfig` 的 `DefaultBQRescoreFactor = 4.0` 意味着粗排阶段要多取若干倍候选再精排，正因为两者的分数不同量纲。把 BQ 距离和 PQ 的 ADC 距离混进同一个堆排序，会得到无意义的顺序。

## 关键取舍

**32 倍压缩换掉全部幅值信息。** 每维一比特让存储与内存降到 1/32，代价是向量只剩符号。对以方向为主的嵌入（余弦相似度场景）这通常够做粗排；对依赖幅值的场景，必须靠重排补回。

**位运算换浮点运算。** 一次 `uint64` 异或加 popcount 替代 64 次浮点比较或乘加，维度越宽优势越明显；AVX512 内核还能一次处理多个字。代价是距离精度降到整数粒度。

**固定压缩比 vs 无码本。** BQ 不像 PQ 那样需要训练与持久化码本，`CompressionRatio` 可以直接返回常数；这让部署简单、重启无需恢复状态，但也意味着没有数据自适应的表达力。

**多留重排余量。** `RescoreFactor` 默认 4.0 高于 PQ 的 2.0，是用更多精排计算换取粗排的低质量。如果朴素地把 BQ 当 PQ 用同样的重排倍数，召回会明显下降。

## 边界与常见误解

**误解一：以为位图是一维按字节排、行长等于维度除以八。** 源码按 `uint64` 分块：(len+63)>>6 得字数，每字 8 字节。1536 维是 24 字 / 192 字节，不是 192 位。

**误解二：以为 BQ 能解码回原向量。** `Decode` 是 `panic("unimplemented")`，单比特只保留符号，幅值不可恢复。

**误解三：以为汉明距离是浮点距离。** `HammingBitwise` 返回的是 `float32` 包装的整数计数，量纲是「不同符号的维数」，不能和欧氏距离混排。

**误解四：以为阈值是均值而不是零。** `Encode` 的条件是 `vec[i] < 0`，以零为界；没有中心化步骤，输入若整体偏移，位图会严重偏斜。

**误解五：以为距离检查会验证原始维度。** `HammingBitwise` 只比较 `[]uint64` 长度，两个不同原始维度但同字数的向量不会被拦；维度一致性由调用方保证。

**误解六：以为 BQ 需要训练。** 没有码本、没有 `Fit`，`NewBinaryQuantizer` 只装一个度量 Provider，是纯确定性变换。

**误解七：以为压缩比随维度变化。** `CompressionRatio` 忽略维度参数直接返回 32.0；对 64 的整数倍维度这是精确值，非整数倍时近似。

**误解八：以为 AVX 内核总被启用。** `init` 只在检测到对应 CPU 特性时才替换实现，其他平台走 `bits.OnesCount64` 的纯 Go 兜底。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `adapters/repos/db/vector/compressionhelpers/binary_quantization.go` | `BinaryQuantizer` | 只持 distancer 的量化器 |
| `adapters/repos/db/vector/compressionhelpers/binary_quantization.go` | `Encode` | 逐维符号位打包进 `[]uint64` |
| `adapters/repos/db/vector/compressionhelpers/binary_quantization.go` | `Decode` | 未实现的反量化入口 |
| `adapters/repos/db/vector/compressionhelpers/binary_quantization.go` | `DistanceBetweenCompressedVectors` | 转调 `HammingBitwise` |
| `adapters/repos/db/vector/hnsw/distancer/hamming.go` | `HammingBitwise` | 字数校验 + 逐字异或 popcount |
| `adapters/repos/db/vector/hnsw/distancer/hamming_amd64.go` | `init` | 按 CPU 特性替换 AVX 内核 |
| `adapters/repos/db/vector/compressionhelpers/compression.go` | `NewBQCompressor` | 把量化器接进 uint64 分片缓存 |
| `entities/vectorindex/hnsw/bq_config.go` | `BQConfig` | 开关与重排倍数配置 |

## 参考

- [Weaviate 官方文档：BQ 压缩配置](https://docs.weaviate.io/weaviate/config-refs/schema/vector-index)
- [Weaviate GitHub 源码仓库](https://github.com/weaviate/weaviate)
- [Hamming distance（Wikipedia）](https://en.wikipedia.org/wiki/Hamming_distance)

## 与主核 / AI 的关系

对 AI 工程而言，BQ 是一个「极端简化的索引侧预筛选器」样本，五条经验值得迁移：

1. **结构性参数要回到源码核对。** 「维度除以八」在常识层面成立，但本仓按 `uint64` 分块——按字节描述会误导实现。写文档或生成代码时，把换算公式钉到具体循环上。
2. **不可逆的压缩要显式拒绝反向操作。** `Decode` 直接 panic，而不是返回一个看似合理但错误的近似值；让误用在第一时间暴露，比静默产生垃圾好。
3. **把热路径降到位运算，且让平台自动选最快实现。** `init` 按 CPU 特性升级内核，调用方无需改代码。给 agent 写性能敏感代码时，把平台差异封装在初始化层是值得模仿的分层。
4. **粗排与精排是不同的量纲。** BQ 距离是整数计数，必须经重排才能当最终分数；默认重排倍数 4.0 高于 PQ 的 2.0 正说明这点。把两种分数混排是常见且致命的错误。
5. **固定压缩比的前提是输入假设成立。** BQ 以零为符号界、无中心化，输入分布偏移时位图会退化。任何「无需训练」的方案都把假设推给了数据，部署前必须验证。
