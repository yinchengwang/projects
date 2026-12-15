---
project: weaviate
feature: rotational-quantization-rq-rq4
title: 旋转量化RQ与RQ4：随机旋转分散能量
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/vector/compressionhelpers/rotational_quantization.go
    symbols: [RotationalQuantizer, NewRotationalQuantizer, encode, Restore, RQCode, RQDistancer, Distance, DistanceBetweenCompressedVectors, RQStats, CompressionRatio, OutputDimension, NewDistancer]
  - path: adapters/repos/db/vector/compressionhelpers/rq4.go
    symbols: [FourBitRotationalQuantizer, NewFourBitRotationalQuantizer, NewCenteredFourBitRotationalQuantizer, RQ4Code, rq4Header, Encode, encode, Restore, rq4SelectOutliers, rq4ClipFactors, rq4Interval, FourBitRQDistancer, Distance, RQ4Stats, CompressionRatio, rq4CenteredLayout, rq4CompactLayout, rq4WideLayout]
  - path: adapters/repos/db/vector/compressionhelpers/rq4_quantize.go
    symbols: [rq4QuantCorrImpl, rq4MinMaxSumImpl, rq4QuantCorrGo, rq4MinMaxSumGo, rq4MaxCode]
  - path: entities/vectorindex/compression/fast_rotation.go
    symbols: [FastRotation, NewFastRotation, Rotate, RotateInto, UnRotateInPlace, fwhtBlocks, DefaultFastRotationSeed, Swap, RestoreFastRotation]
  - path: entities/vectorindex/hnsw/rq_config.go
    symbols: [RQConfig, ValidateRQConfig, DefaultRQRescoreLimit, DefaultRQRescoreFactor, DefaultRQCentering, DefaultRQTrainingLimit]
  - path: adapters/repos/db/vector/compressionhelpers/compression.go
    symbols: [NewRQCompressor, NewCenteredRQ4Compressor, NewRQMultiCompressor]
---

# 旋转量化RQ与RQ4：随机旋转分散能量

## 先讲个场景

你有一批嵌入向量，直接做标量量化（SQ）时总担心某些维能量特别集中：一两个维度的绝对值远大于其他维，按全局区间切分位宽，大部分码点就浪费在少数极端值上，普通维度挤在很窄的一段里。RQ 给出的解法不是调量化器，而是**先改坐标系**：用一个固定的随机正交变换把向量旋一旋，让能量均匀摊到各维，再逐维量化。旋转是可逆的，距离在旋转前后保持不变（正交变换保内积），所以查询侧只要用同一个旋转，就能在旋转空间里算近似距离。

源码里这套旋转不是稠密矩阵乘法，而是 `FastRotation`：随机符号翻转加随机两两交换，再接快速 Walsh–Hadamard 变换（FWHT），按 64 或 256 元素分块。默认三轮，输出维度向上取整到 64 的倍数。种子是常量 `DefaultFastRotationSeed`，因此每一维怎么拌都是确定的，重启后能从持久化的 `swaps` 与 `signs` 精确还原。

RQ 家族在本仓实际有三个位宽分支：1 位走 `BinaryRotationalQuantizer`，4 位走 `FourBitRotationalQuantizer`（RQ4），8 位走 `RotationalQuantizer`。这一页聚焦后两者：8 位 RQ 把每条向量编码成「16 字节元数据 + 每维一字节」，`RQStats.CompressionRatio` 按 `dim×4 / (16+dim)` 计算，1536 维时约 3.8 倍；4 位 RQ4 把两维塞进一字节（低位半字节 + 高位半字节），加 16 字节元数据，1536 维时压缩到约 7.5 倍。RQ4 还带一层「重排校正」——挑出两只最极端的异常值单独记录偏移位置与残差，让其余维度的量化区间更紧。这就是清单里「带重排校正的四比特变体」的源码落点。

## 一句话职责

`NewFastRotation` 用固定种子生成随机符号与两两交换，`RotateInto` 每轮做「带符号置换 + 分块 FWHT」把能量拌匀；8 位 `RotationalQuantizer.encode` 在旋转空间按每向量自己的 `[min,max]` 逐维落码并写入 `RQCode`（16 字节元数据 + 每维一字节），4 位 `FourBitRotationalQuantizer.encode` 额外做区间收缩、异常值旁路（`rq4SelectOutliers`）与半字节打包（两维一字节）。

## 机制是什么

### 它解决什么

**第一，用随机旋转把「少数维主导」变成「能量均摊」。** `FastRotation` 的每轮由三件事组成：按 `Swaps[i]` 做两两交换、按 `Signs[i]` 翻符号、对每块做 FWHT。FWHT 是一种正交变换，把各维信息线性混合；三轮之后，原本集中在少数维的能量被摊到更多维上。源码注释解释为什么是三轮：两轮会在部分单测里表现出编码偏置，三轮是性能与质量的折中。

**第二，旋转可逆且保距。** `UnRotateInPlace` 按逆序执行各轮：先逆 FWHT（FWHT 自逆），再逆交换与符号。`Decode` 先 `Restore` 出旋转空间的近似向量再 unrotate，得到原空间的近似；距离侧甚至不需要还原——`RQDistancer.Distance` 在旋转空间里用 `dotByteImpl` 估算点积，再用 `cos`/`l2` 指示变量拼回目标度量。

**第三，每向量自适应的量化区间，不需要训练。** 8 位分支的 `encode` 直接对旋转结果调 `rq4MinMaxSumImpl(rx)` 取 min/max，`step = (upper-lower)/255`，逐维 `byte((v-lower)/step + 0.5)`。4 位分支更进一步：用 `rq4Interval` 在一组收缩因子 `rq4ClipFactors = [0.6,0.7,0.8,0.9]` 上试算，挑重建质量最好的区间，并把两只最极端的异常值用 `rq4SelectOutliers` 挪到旁路，使剩余维度的区间收紧。

<figure class="wiki-viz" data-viz="weaviate-rq-rotate-quantize-machine" data-kind="step-machine" data-title="旋转后逐维量化的推进过程：种子生成、带符号置换、FWHT、逐维落码"></figure>

### 它不解决什么

- **不是精确的稠密随机旋转。** 实现是「随机符号 + 两两交换 + FWHT」的快速近似，输出维度取整到 64 的倍数，等价于一类结构化的正交变换，不是高斯随机矩阵。
- **不按高斯分布固定区间。** 4 位分支的注释专门指出这是与 RaBitQ 论文的区别：论文用旋转后高斯分布的固定区间，本仓用每向量自己的 `[min,max]`，无需训练、能适配实际分布。
- **RQ4 的对称压缩距离依赖 centering。** `DistanceBetweenCompressedVectors` 里 `rq.mean != nil && rq.l2 == 0` 才走带 `|mean|²` 修正的分支；其他度量走常规估算。
- **不支持任意位宽。** `ValidateRQConfig` 只接受 8、4、1 位；开 centering 时只接受 4 或 1 位，且要求 `TrainingLimit > 0`。
- **不把查询压到 4 位。** RQ4 的注释写明数据向量存 4 位，查询在 distancer 内部按 8 位量化（`rq4QueryBits = 8`），这是非对称估计，存储不增加、精度多数补回。

### 上下游是谁

- **上游**：`compression.go` 的 `NewRQCompressor` 按 `bits` 分派——1 位到 `NewBinaryRotationalQuantizer`、4 位到 `NewFourBitRotationalQuantizer`、8 位到 `NewRotationalQuantizer`；中心化场景走 `NewCenteredRQ4Compressor`（先算 `MeanVector`）。
- **下游**：压缩码由 `quantizedVectorsCompressor[byte]` 写进 LSM 桶与字节缓存；查询时造 `RQDistancer` / `FourBitRQDistancer`，逐条调 `Distance`。
- **邻居**：`FastRotation` 定义在 `entities/vectorindex/compression`，通过 `fast_rotation.go` 的别名变量 `NewFastRotation` / `RestoreFastRotation` 暴露给量化器；持久化走 `PersistCompression` 写 `RQData`。

## 数据结构长什么样

### `FastRotation` 的三轮结构

```go
type FastRotation struct {
    OutputDim uint32
    Rounds    uint32
    Swaps     [][]Swap    // 每轮的随机两两交换
    Signs     [][]float32 // 每轮的随机符号（存 float32 避免转换）
    derived   *fastRotationDerived // 展平成置换表 + 复用缓冲池
}
```

`NewFastRotation(inputDim, rounds, seed)` 先把输出维度从 64 起每次加 64 直到不小于输入维度——所以 1536 维的输出还是 1536，1000 维会补到 1024。然后用 PCG 随机数生成器按种子造每轮的 `randomSwaps` 与 `randomSigns`：交换保证每个下标恰好参与一次，按 `I` 排序让访问更顺序。

`derived` 把交换网络展平成每轮的带符号置换表 `perm[r][i]`，使 `RotateInto` 的主循环变成「顺序写、随机读」`dst[j] = signs[j] * a[perm[j]]`，比原地交换更容易流水化。两条路径必须位一致：`RotateInto` 在 `derived == nil` 时退回 `rotateSwapLoop`，注释保证两条路逐位相同。

### `RQCode`：16 字节元数据 + 每维一字节

`RQCode` 是 `[]byte`，前 16 字节是元数据，之后每维一字节：

| 偏移 | 字段 | 读取方法 | 语义 |
|---|---|---|---|
| 0–3 | `lower` | `Lower()` / `setLower()` | 旋转向量最小值 |
| 4–7 | `step` | `Step()` / `setStep()` | 量化步长 |
| 8–11 | `codeSum` | `CodeSum()` / `setCodeSum()` | `step × Σ码字`，点积估算用 |
| 12–15 | `norm2` | `Norm2()` / `setNorm2()` | 原向量平方范数 |
| 16+ | 逐维码字 | `Byte(i)` / `setByte(i,b)` | 第 i 维的 8 位码 |

`encode` 的步骤：先 `rx := rq.rotation.Rotate(x)`，再 `maxCode = (1<<bits)-1`（8 位分支即 255），`lower, upper, _ := rq4MinMaxSumImpl(rx)`，`step = (upper-lower)/maxCode`；若 `step <= 0` 返回零码；否则逐维 `c := byte((v-lower)/step + 0.5)`，累加 `codeSum`、写码，最后回填元数据，`norm2` 记的是原向量 `dotProduct(x,x)`。

`Restore` 是逆：`x[i] = lower + step*Byte(i)`，但**不 unrotate**——unrotate 只在 `Decode` 里做。这个区分很重要：距离计算完全在旋转空间进行，`Restore` 只是把码还原成旋转空间的近似值，供压缩向量 distancer 用。

### `RQDistancer.Distance` 的非对称点积估算

8 位分支的距离公式在注释与实现里都写得很清楚。查询侧把查询编码成 `RQCode` 后，从 `RQDistancer` 的预计算字段读 `lower`、`step`、`codeSum`（构造时用 `newDistancer` 从查询 `RQCode` 抽出 `a = D*lower + codeSum`），数据侧每条 `RQCode` 通过 `Lower()`、`Step()`、`CodeSum()`、`Norm2()` 取同样的量。令 `a` 是上面预计算的查询量，则点积估算：

```
dotEstimate = cx.Lower()*d.a + cx.CodeSum()*d.lower + cx.Step()*d.step*dotByteImpl(cx.Bytes(), d.bytes)
```

最终距离 `d.l2*(cx.Norm2()+d.norm2) + d.cos - (1+d.l2)*dotEstimate`，其中 `cos`、`l2` 是 0/1 指示变量，按 `distancer.Type()` 在构造时设定——支持 `cosine-dot`、`l2-squared`、`dot` 三种，其余在 `distancerIndicatorsAndError` 里返回错误。用指示变量而非分支，是为了让热路径无分支。

### `RQ4Code`：4 位两维一字节 + 中心化布局

RQ4 的一段类注释把布局讲清楚了：two dimensions packed per byte in a plane layout——字节 j 的低半字节存第 j 维、高半字节存第 `j + D/2` 维。旋转输出维度一定是 64 的倍数，所以打包从不需要补位。`Encode` 里 `packed[i] = byte(ci[i]) | byte(ci[half+i])<<4`，距离侧 `dotByteNibbleImpl` 用两条 uint64 掩码一次解开 8 个打包字节，保持维度自然顺序。

非中心化时元数据是 `RQ4MetadataSize = 16`；中心化时按输出维度分两种布局：`rq4CompactLayout`（≤4096 维，16 字节，`step` 在偏移 0、`norm2/dmu` 在 4、nibble 和在 8、lower 在 10、两只 12 位异常位置在 11、两只 int8 残差在 14）与 `rq4WideLayout`（>4096 维，20 字节，和用 u32、位置用两个 u16）。`rq4LayoutFor(outputDim)` 按 `rq4CenteredCompactMaxDim` 选布局。

### `rq4QueryCode` 只活在 distancer 里

4 位分支的查询码 `rq4QueryCode` 从不被写入存储。`encodeRotatedQuery` 把已旋转的查询按 8 位量化，同时保留两份整数表示：解包字节 `codes`（一维一字节，供标量 kernel 用）与 `codesInt8`（每元素减 128，供 SIMD int8 点积用）。后者在距离估算里做代数修正：`Σ c'_i·c_i = Σ (c'_i-128)·c_i + 128·Σ c_i`，其中 `128·Σ c_i` 折进数据向量已存的 `codeSum`。`FourBitRQDistancer` 的预计算字段 `a = D*lower + codeSum`、`b = lower + 128*step` 就是把这套修正提前算好——热路径里只剩一次 SIMD 点积与几次乘加。

<figure class="wiki-viz" data-viz="weaviate-rq-rq4-matrix" data-kind="matrix-grid" data-title="RQ 与 RQ4 在码宽、元数据与校正步骤上的对照矩阵"></figure>

## 怎么实现的

### 第 1 步：种子决定旋转，三轮拌匀能量

`NewRotationalQuantizer` 与 `NewFourBitRotationalQuantizer` 都写死 `rotationRounds = 3`，调 `NewFastRotation(inputDim, 3, seed)`；`NewRQCompressor` 传的是 `DefaultFastRotationSeed`，值 `0x535ab5105169b1df`。`NewFastRotation` 里输出维度从 64 起累加到覆盖输入，然后为每轮生成 `randomSwaps` 与 `randomSigns`。种子确定 => 交换与符号确定 => 任意时刻都能从持久化的 swaps/signs 还原同一旋转。

### 第 2 步：`RotateInto` 每轮「置换 + 符号 + FWHT」

若 `derived` 可用，`RotateInto` 从池里取一块 scratch，选好起止缓冲使最后一轮写回 `out`（轮数为偶数时交换 a/b 起点），先 `copy(a, x)` 并清零尾部，然后每轮：取 `perm = derived.perm[i]`、`signs = Signs[i]`，做 `dst[j] = signs[j]*a[p]`，紧接着 `fwhtBlocks(b)`，最后交换 a/b。`fwhtBlocks` 按剩余长度选 256 或 64 元素块，分别调 `FastWalshHadamardTransform256/64`。轮数为奇数时，最后一轮落回 out——代码用 `r.Rounds%2` 决定起始缓冲，保证结果总在 out。

### 第 3 步：逆旋转严格反序

`UnRotateInPlace` 用 `for i := Rounds-1; i >= 0; i--`：先 `fwhtBlocks(x)`（FWHT 自逆），再按逆序应用交换的逆变换 `x[s.I], x[s.J] = Signs[i][s.J]*x[s.J], Signs[i][s.I]*x[s.I]`。逆交换公式是正变换公式的镜像，注释专门推导了它。最后 `return x[:OutputDim]` 把可能补过零的尾维截掉。

### 第 4 步：8 位 RQ 的逐维落码

`RotationalQuantizer.encode` 处理空向量、超长向量后，调 `rq4MinMaxSumImpl(rx)` 一次性拿 min/max/sum（融合扫描，取代三次独立的 SIMD 扫描），算 `step = (upper-lower)/255`。`step <= 0` 说明输入接近零向量，返回 `ZeroRQCode(outDim)`。否则建 `NewRQCode(outDim)`，逐维 `c := byte((v-lower)/step + 0.5)` 写入，累加 `codeSum`，回填 `lower`、`step`、`codeSum = step*codeSum`、`norm2 = dotProduct(x,x)`。

`rq4MinMaxSumImpl` 是 `rq4_quantize.go` 里的函数变量，纯 Go 兜底 `rq4MinMaxSumGo` 一次扫描算 min/max/sum；amd64/arm64 有 SIMD 覆盖实现。min/max 与顺序无关是精确值，sum 的累加顺序依架构而略有不同——注释坦承这一点。

### 第 5 步：RQ4 的区间搜索与异常值旁路

RQ4 的 `encode(x, withSidecar)` 比 8 位分支多三步。第一，若启用中心化，`centerInto(scratch.cx, x, rq.mean)` 先减均值，返回中心化向量与 `dmu = dot(x-mean, mean)`。第二，`rq := rq.rotation.RotateInto(x, scratch.rx)` 旋转后，若 `withSidecar` 则 `rq4SelectOutliers(rx)` 挑出两只绝对值最大的旋转坐标，把它们从 `rx` 里**置零**并返回位置与值——这一步就是清单说的「重排校正」：极端值离开主码流后，剩余维度的区间变窄。

`rq4Interval(rx, scratch)` 在 `rq4ClipFactors = [0.6,0.7,0.8,0.9]` 加 1.0（无收缩）上试算，用 `rq4Correlation` 的相关性分数挑最佳区间。注释解释了为什么不加密网格：参数扫描表明 9 或 13 个因子在真实数据集上并不提升召回——搜索优化的是样本上的重建质量代理，过细只会过拟合。挑定后 `lower`、`step`、最小二乘重缩放因子 `t`、`codeSum` 一起写进头（`putHeader(code, t*lower, t*step, codeSum, norm2Slot(x,dmu))`），把重缩放折叠进仿射参数，查询期零成本。

### 第 6 步：半字节打包与还原

`packed := code[metaSize : metaSize+outDim/2]`，`half := len(packed)`，`packed[i] = byte(ci[i]) | byte(ci[half+i])<<4`——第 i 字节低位存维 i、高位存维 `i+half`。`Restore` 反向拆：`x[i]=lower+step*(v&0x0F)`，`x[half+i]=lower+step*(v>>4)`，若 center 则在两只异常位置加 `int8_delta × rq4OutlierAlpha × step`。`rq4OutlierAlpha = 0.25` 是残差网格的粒度。

`Decode` 在 `Restore` 之后调 `UnRotateInPlace`，再按 `rq.mean` 把均值加回去——所以中心化码解出的是原向量的近似，而不是中心化向量。

### 第 7 步：RQ4 的非对称距离

`FourBitRQDistancer.NewDistancer(q)` 在中心化时先 `centerInto`，再旋转查询 `rquery = rq.rotation.Rotate(qx)`，用 `encodeRotatedQuery(rquery)` 把查询按 8 位量化（`rq4QueryBits = 8`），同时保留 `rquery` 供异常值校正用。为什么查询是 8 位而数据是 4 位？类注释写明：存储零成本，却能补回粗数据码的大部分精度损失。

`Distance` 的公式是 `dotEstimate = lower_x*a + codeSum_x*lower_q + step_x*step_q*dotByteNibbleImpl(...)`，其中 `a = D*lower_q + codeSum_q`、`b = lower_q + 128*step_q`（`codesInt8 = code-128` 的偏移修正折叠进 `b`）。中心化时再加 `outlierCorrection`：读 `readOutlierSidecar` 的两只 int8 残差，乘 `alpha*step` 与查询旋转值。最后 `centeredDot` 分支返回 `cos - (dotEstimate + norm2 + qMeanDot)`，常规分支返回 `l2*(norm2_x+norm2_q) + cos - (1+l2)*dotEstimate`。标量兜底 `distanceScalar` 用 `dotByteNibbleGo`，与 SIMD 版语义一致。

### 第 8 步：配置校验把位宽与中心化绑死

`ValidateRQConfig` 只在 `Enabled` 时生效：`Bits` 必须是 8、4 或 1；`Centering` 为真时 `Bits` 只能是 4 或 1；`Centering` 为真时 `TrainingLimit` 必须大于 0。默认值在 `rq_config.go`：`DefaultRQRescoreLimit = 20`、`DefaultRQRescoreFactor = 2.0`、`DefaultRQCentering = false`、`DefaultRQTrainingLimit = 10000`。中心化需要训练均值——`NewCenteredRQ4Compressor` 先 `MeanVector(vectors, dim)` 算均值再建量化器，这是「RQ4 带重排校正」之外的另一层可选校正。`MeanVector` 刻意用 `float64` 累加器、最后转回 `float32`，注释说明默认训练上限下约 6.3 ms。

### 两条恢复路径都要重建旋转

持久化只存 `RQData`（输入维度、位宽、旋转的 swaps/signs），不存码本。恢复时 `RestoreRotationalQuantizer` 与 `RestoreFourBitRotationalQuantizer` 都调 `RestoreFastRotation` 重建 `FastRotation`，再由 `buildFastRotationDerived` 把每轮交换展平成置换表。这条校验很关键：它检查每个下标在每轮最多参与一次交换，不满足就返回 nil，`RotateInto` 随即退回 `rotateSwapLoop` 的原地交换实现。结果是损坏的持久化数据最多让旋转变慢，不会静默产生与训练时不同的旋转——这是「位一致降级」而非「静默错误」。

### 第 9 步：压缩比分两种算

8 位 `RQStats.CompressionRatio(dim)` 是 `dim*4 / (16+dim)`，1536 维得 6144/1552 ≈ 3.96 倍。4 位 `RQ4Stats.CompressionRatio` 是 `dim*4 / (metaSize + dim/2)`，非中心化时 metaSize=16，1536 维得 6144/784 ≈ 7.84 倍；中心化宽布局时元数据 20 字节。`Stats()` 报告 `Bits`（4 或 8）与 `Centering`、元数据尺寸，供统计层展示。

### 第 10 步：持久化保存旋转本身

`PersistCompression` 把 `RQData{InputDim, Bits, Rotation: *rq.rotation}` 交给提交日志，`FastRotation` 的 `OutputDim`、`Rounds`、`Swaps`、`Signs` 全部写进去。恢复侧 `RestoreRotationalQuantizer` / `RestoreFourBitRotationalQuantizer` 调 `RestoreFastRotation` 重建旋转，`buildFastRotationDerived` 会校验持久化的交换列表是否「每个下标每轮最多参与一次交换」，不满足就返回 nil，让 Rotate 退回位一致的旧交换循环——防止损坏数据静默产生不同旋转。

<figure class="wiki-viz" data-viz="weaviate-rq-codewidth-curve" data-kind="curve-plot" data-title="码位增加时重构误差下降、体积翻倍的曲线：RQ4 位数的选取依据"></figure>

## 一次操作里数据怎么变

以 8 位 RQ、原始维度 1536、旋转输出 1536、一轮完整编码为例：

| 步 | 动作 | 关键数字 | 数据形态 |
|---|---|---|---|
| 0 | 构造 | `Rounds=3`、`OutputDim=1536` | swaps/signs 三轮 + derived 置换表 |
| 1 | `CenterAt` 无关，直接编码一条 | 初始值 1536 个 float32 | 6144 字节 |
| 2 | `RotateInto` | 3 轮 × (置换 + FWHT256 块) | 1536 个旋转后 float32 |
| 3 | `rq4MinMaxSumImpl` | min、max、sum 一次扫描 | 得 lower、upper |
| 4 | 算 step | `step=(upper-lower)/255` | 逐维 `byte((v-lower)/step+0.5)` |
| 5 | 写 `RQCode` | 头 16 字节 + 1536 字节码 | 1552 字节，压缩约 3.96 倍 |
| 6 | 查询 `Distance` | `dotByteImpl` 点积 + 指示变量 | 旋转空间近似距离 |

RQ4 的对应路径多两处：先 `centerInto`（可选），再 `rq4SelectOutliers` 挪走两只极端值；区间在 5 个候选因子上试算；最终码是 16（或 20）字节头 + 768 字节半字节打包 = 784 字节，压缩约 7.84 倍。

### 一次查询的距离是怎么拼出来的

查询侧不还原任何向量。`FourBitRQDistancer.NewDistancer(q)` 先把查询中心化（若启用了 centering），旋转一次，用 `encodeRotatedQuery` 压成 8 位查询码 `cq`，并保留旋转后的浮点查询 `rquery` 供异常值校正用。扫到一条数据码时，`Distance` 用 `dotByteNibbleImpl` 算查询码与数据半字节流的整数点积，再按 `dotEstimate = lower_x*a + codeSum_x*cq.lower + step_x*cq.step*dot` 拼出旋转空间的点积估计；若中心化则叠加 `outlierCorrection`（两只 int8 残差乘 `alpha*step` 再乘查询旋转值），最后用 `l2`/`cos` 指示变量把这同一个点积翻译成 l2 平方距离或余弦距离。

整个过程中，旋转从未被撤销——因为正交变换保内积，旋转空间的点积就是原空间的点积。`UnRotateInPlace` 只在 `Decode` 里被调用，服务的是「要把码还原成可读向量」的场景，而不是搜索热路径。这也是 RQ 能把「旋转」与「量化」两层解耦的原因：变换层只需要在编码与解码时各跑一次，查询距离估算完全待在旋转空间里。

### 为什么要挑两只异常值

4 位只有 16 个码点（0–15），若把区间 `[min,max]` 全给极端值，普通维度只能落在很窄的几档里。`rq4SelectOutliers` 按 `rq4OutlierKey`（取绝对值的 float32 位模式）找两只最大的，把它们从 `rx` 置零，使 `rq4Interval` 看到的 min/max 收紧，剩余维度获得更细的分辨率；两只异常值的位置与 `-delta×0.25×step` 残差写进元数据旁路。Restore 时再把残差加回去。这是「用少量元数据换主码流精度」的典型折中。

### 中心化把范数槽位改成修正项

`norm2Slot(x, dmu)` 在 `mean != nil && l2 == 0`（cosine/dot）时返回 `dmu = dot(x-mean, mean)`，而不是平方范数——因为中心化点积 `dot(x,y) = dot(x-mean,y-mean) + dot(x-mean,mean) + dot(mean,y)`，后两项一个随数据存在范数槽、一个随查询在 `qMeanDot` 里。注释强调这个槽位零额外字节，同时让中心化距离估算精确。

## 关键取舍

**旋转换量化友好度，代价是变换本身有成本。** 每轮一个置换加一次 FWHT，三轮下来比直接标量量化贵；收益是能量均摊后每维量化更均匀。输出维度向上取整到 64 的倍数，输入不是 64 倍数时多存几个补零维。

**每向量自适应区间 vs 固定分布区间。** 本仓用每向量自己的 min/max（加收缩因子试算），不需要训练、能适配实际分布；相比 RaBitQ 论文用旋转后高斯分布的固定区间，这是工程上的简化，代价是每条向量都要走一次区间搜索。

**数据 4 位、查询 8 位的非对称。** 存储只用 4 位，查询在 distancer 里量化到 8 位，用 SIMD 点积核补回精度；这是 RQ4 能在 4 位下保持可用召回的关键，而且不需要额外存储。

**中心化与位宽绑定。** `ValidateRQConfig` 只允许 4/1 位开中心化，并要求正的 `TrainingLimit`——中心化均值必须训练得到，8 位分支刻意不提供这条路径。

**重排校正花元数据换主码精度。** 两只异常值的位置与残差占几字节元数据，换来其余维度更紧的区间；`rq4ClipFactors` 刻意只用 4 个收缩因子加 1.0，因为更细的网格只会过拟合样本上的重建代理指标。

## 边界与常见误解

**误解一：以为旋转矩阵是稠密高斯随机矩阵。** 实际是「随机符号 + 两两交换 + 分块 FWHT」的快速结构，输出维度取 64 的倍数，是正交但不是高斯随机矩阵。

**误解二：以为 RQ 需要训练码本。** 8 位与非中心化 RQ4 都是每向量自适应 min/max，没有码本、无需训练；只有中心化 RQ4 需要 `MeanVector` 算均值并受 `TrainingLimit` 约束。

**误解三：以为 RQ4 的查询也压成 4 位。** 数据是 4 位、查询在 distancer 里按 8 位（`rq4QueryBits = 8`）编码，非对称估计；把查询也压到 4 位会明显掉精度。

**误解四：以为 `Restore` 会把向量转回原空间。** `Restore` 只还原旋转空间的近似值，unrotate 只在 `Decode` 里做；距离计算全程在旋转空间。

**误解五：以为 RQ4 的两维打包是「低位维 0、高位维 1」。** 实际是平面布局：字节 j 低位是维 j、高位是维 `j + D/2`，这样 SIMD 一次解开 8 字节后两条半字节流仍是自然维度顺序。

**误解六：以为异常值被丢弃。** `rq4SelectOutliers` 把它们从 `rx` 置零只影响主码流区间，原值与位置、残差写进旁路元数据，Restore 时会加回。

**误解七：以为紧凑与宽元数据布局按维度随机选。** `rq4LayoutFor` 按 `rq4CenteredCompactMaxDim = 4096` 切：输出维度超过它就用 20 字节宽布局（和用 u32、位置用 u16）。

**误解八：以为持久化的 swaps 可以任意填写。** `buildFastRotationDerived` 校验每个下标每轮最多参与一次交换，违反就返回 nil 让 Rotate 退回位一致的旧循环，避免损坏数据产生不同旋转。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `entities/vectorindex/compression/fast_rotation.go` | `FastRotation` | 符号、交换、FWHT 三轮旋转；`derived` 展平置换表 |
| `entities/vectorindex/compression/fast_rotation.go` | `RotateInto` | 带符号置换加分块 FWHT 的旋转主循环 |
| `adapters/repos/db/vector/compressionhelpers/rotational_quantization.go` | `RotationalQuantizer` | 8 位旋转量化器，逐维自适应区间 |
| `adapters/repos/db/vector/compressionhelpers/rotational_quantization.go` | `RQCode` | 16 字节头 + 每维一字节的码 |
| `adapters/repos/db/vector/compressionhelpers/rotational_quantization.go` | `RQDistancer` | 旋转空间点积估算与度量拼装 |
| `adapters/repos/db/vector/compressionhelpers/rq4.go` | `FourBitRotationalQuantizer` | 4 位旋转量化器，区间收缩加异常值旁路 |
| `adapters/repos/db/vector/compressionhelpers/rq4.go` | `rq4SelectOutliers` | 挑两只极端值挪到旁路元数据 |
| `adapters/repos/db/vector/compressionhelpers/rq4.go` | `RQ4Code` | 半字节打包码与中心化布局 |
| `adapters/repos/db/vector/compressionhelpers/rq4_quantize.go` | `rq4MinMaxSumImpl` | 融合 min/max/sum 扫描，SIMD 可覆盖 |
| `entities/vectorindex/hnsw/rq_config.go` | `RQConfig` | 位宽、中心化、重排与训练上限校验 |

## 参考

- [Weaviate 官方文档：RQ 压缩配置](https://docs.weaviate.io/weaviate/config-refs/schema/vector-index)
- [RaBitQ: Quantizing High-Dimensional Vectors with a Theoretical Error Bound（Gao 等）](https://arxiv.org/abs/2405.12497)
- [Weaviate GitHub 源码仓库](https://github.com/weaviate/weaviate)

## 与主核 / AI 的关系

RQ/RQ4 给出五条可迁移到 AI 工程的设计经验：

1. **换坐标系有时比调参数更有效。** 数据分布偏斜时，先做保距的可逆变换把能量摊匀，再量化——这比反复调标量量化的边界更根本。给 agent 设计编码管线时，把「表示变换」当成一等公民。
2. **快速结构变换替代稠密矩阵。** FWHT 加随机符号与交换，复杂度远低于稠密随机矩阵，且可逆、可持久化。性能敏感场景下，结构化正交变换是值得优先评估的折中。
3. **非对称编码是免费的比例尺。** 数据压得更狠、查询留得更精细，存储不增加而精度多数补回。凡是要用粗码做召回，先想清楚「哪一侧值得多花几位」。
4. **把异常值隔离能让主码流更高效。** 两只极端值占几字节旁路，换来剩余维度更细的分辨率；收缩因子网格刻意保持稀疏以防过拟合代理指标。这是「少量例外 + 简单主体」的实用折中。
5. **持久化要能自校验。** `buildFastRotationDerived` 对恢复的交换列表做合法性检查，不合法就退回位一致的旧路径。给 agent 写恢复逻辑时，「损坏数据必须显式降级而不是静默产生不同结果」是应当复制的纪律。
