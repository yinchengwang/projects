---
project: m3
feature: m3tsz-encoding
title: M3TSZ 的 delta-of-delta 时间戳与 int 优化
page_type: feature
schema_version: 1
refs:
  - path: src/dbnode/encoding/m3tsz/encoder.go
    symbols: [NewEncoder, Encode, writeFirstValue, writeNextValue, writeIntVal, writeIntSigMult]
  - path: src/dbnode/encoding/m3tsz/timestamp_encoder.go
    symbols: [TimestampEncoder, WriteTime, writeDeltaOfDeltaTimeUnitUnchanged]
  - path: src/dbnode/encoding/m3tsz/m3tsz.go
    symbols: [convertToIntFloat, createMultipliers, maxMult, numMultBits]
  - path: src/dbnode/encoding/m3tsz/int_sig_bits_tracker.go
    symbols: [IntSigBitsTracker, TrackNewSig]
  - path: src/dbnode/encoding/m3tsz/iterator.go
    symbols: [NewReaderIterator, Next, Current]
---
## 一句话职责

M3TSZ 是 M3DB 的**时序压缩格式**：把同一个 series 在一个时间块内的数据点压成一条连续的比特流，靠两套技巧——时间戳的 **delta-of-delta**（二阶差分，规律采样时接近零比特）与值的 **int 优化**（把浮点数乘以 10 的幂变成整数，再用「差分 + 有效位数 + 乘子」三件套编码）。它只管「一个块内怎么压」，不决定块边界（那是 `retention` 与 `flush`），也不负责块文件的封装（那是 `persist/fs`）。

## 机制是什么

**时间戳：二阶差分 + 分桶变长码。** `TimestampEncoder.WriteTime` 记录 `PrevTime` 与 `PrevTimeDelta`，每次写入时算 `timeDelta = currTime - PrevTime`，再算 `deltaOfDelta = curDelta - prevDelta`。`writeDeltaOfDeltaTimeUnitUnchanged` 按 `deltaOfDelta` 落在哪个桶选不同位宽：**等于 0 只写一个零桶 opcode**；否则遍历 `tes.Buckets()` 找 `[Min, Max]` 覆盖它的桶，写「桶 opcode + 固定位数的值」；都不落在就用 `DefaultBucket`。**时间单位一变，`PrevTimeDelta` 被强制清零**（注释：`we can't guarantee that dt is a multiple of the new time unit`），后续 delta-of-delta 重新起算。

**值：float 模式与 int 模式可切换，两条路径各带重复值优化。** 编码器有 `isFloat bool` 与 `maxMult uint8` 两个状态。`writeFloatVal` 先判 `val == floatEnc.PrevFloatBits` 则只写「更新 + 重复」两位；否则写「不更新 + 走浮动编码器（Gorilla 风格的 XOR）」。`writeIntVal` 先判 `valDiff == 0 && isFloat == enc.isFloat && mult == enc.maxMult` 则写「更新 + 重复」；否则按「差分是否变小、乘子是否变大、生效位是否变化」决定写「更新 + 不重复 + int 模式 + 有效位 + 乘子」还是只写「不更新 + 差分」。

**int 优化靠乘子（10 的幂）。** `createMultipliers` 生成 `multipliers[0..6]`（`maxMult = 6`，即 10^0 到 10^6），`numMultBits = 3` 恰好能编码 0..7。`convertToIntFloat(v, curMaxMult)` 从 `curMaxMult` 开始往上试：`v * multipliers[mult]` 若取整后余数为 0 就直接用；余数 `< 0.1` 时用 `math.Nextafter(val, 0) <= i` 确认「往小一个 ULP 也不会改变整数部分」才接受；余数 `> 0.9` 时对称地往上试。注释明确承认这是**有损的**：`46.000000000000001 would be returned as 46`，但只发生在「相邻 ULP 已经改变整数部分」的情形。还有 `maxOptInt = math.Pow(10.0, 13)` 的上界，超出就放弃 int 优化退回 float。

**有效位数跟踪是带阈值的滞后器。** `IntSigBitsTracker` 只有三个字段：`NumSig`（当前使用位宽）、`CurHighestLowerSig`、`NumLowerSig`。`TrackNewSig(numSig)` 的规则是：**新需求更大就立刻升**；**小到 `NumSig - numSig >= sigDiffThreshold`（3）时先不降**，只累计 `NumLowerSig`，且记住这段时间里的最大需求 `CurHighestLowerSig`；**连续 `sigRepeatThreshold`（5）次都偏小才降**到那个最大值。`WriteIntSig` 只在 `NumSig != sig` 时写「更新 + 零有效位 / 非零有效位 + 6 位（`NumSigBits = 6`）」，否则写一个「不更新」位。

## 怎么实现的

**一条数据点 = 时间戳部分 + 值部分，按顺序写进同一比特流。** `Encode` 先 `tsEncoderState.WriteTime(...)`（含注解与时间单位的可选前置），再按 `numEncoded == 0` 决定走 `writeFirstValue` 还是 `writeNextValue`，最后 `numEncoded++`。**首值必须写全量**：非 int 优化时 `floatEnc.writeFullFloat`，int 优化时先 `writeFirstValue` 里判 `isFloat` 决定写 `opcodeFloatMode` 还是 `opcodeIntMode`，再 `writeIntSigMult` + `sigTracker.WriteIntValDiff`。

**首值还处理符号。** `writeFirstValue` 里若 `val < 0` 则 `negDiff = false` 并把 `val = -1 * val`，然后 `sigTracker.WriteIntValDiff(enc.os, valBits, negDiff)`——注意这个 `negDiff` 变量的语义是「差分是否为负」，首值场景下它被反着用，因为首值写的是绝对值而非差分。

**注释与时间单位都走 marker 机制。** `TimestampEncoder` 里 `emptyAnnotationChecksum = xxhash.Sum64(nil)`；`shouldWriteAnnotation` 用 `xxhash.Sum64(ant)` 与 `PrevAnnotationChecksum` 比较，**只有校验和变了才写**。时间单位变化则通过 `encoding.WriteSpecialMarker(stream, scheme, scheme.TimeUnit())` 写一个特殊标记，再 `WriteTimeUnit` 写一字节的单位值，并置 `timeUnitEncodedManually = true`——这个标志保证「手工写了单位」之后的那一次时间戳走 `writeDeltaOfDeltaTimeUnitChanged` 分支。

**解码是严格对称的有限状态机。** `readerIterator.Next` 先 `tsIterator.ReadTimestamp(it.is)` 拿到 `first bool`，再 `readFirstValue` / `readNextValue`，最后按 `intOptimized` 与 `isFloat` 决定 `curr.Value` 是 `math.Float64frombits(floatIter.PrevFloatBits)` 还是 `convertFromIntFloat(intVal, mult)`。`readIntSigMult` 逐位读：1 位判「有效位是否更新」，更新则再 1 位判「是否零有效位」，非零则读 6 位（`NumSigBits`）再加 1；然后 1 位判「乘子是否更新」，更新则读 3 位（`numMultBits`），**并校验 `mult > maxMult` 时报 `errInvalidMultiplier`**。

**读差分有快慢两条路。** `readIntValDiff` 在 `it.sig != 64` 时**一次读 `sig + 1` 位**把符号位与数值一起拿下（注释：`check if we can read both sign bit and digits in one read`），`sig == 64` 时退回 `readIntValDiffSlow` 分两次读——因为 65 位超出 `uint64` 的读能力。

**位流读写是独立的一层。** `encoding.IStream` / `OStream` 提供 `ReadBits` / `WriteBits` / `WriteBit` / `WriteByte`，`NewReaderIterator` 里 `is: encoding.NewIStream(reader)` 就是这层。**编解码都是池化的**：`encoder.NewEncoder` 走 `newBuffer(capacity)` 从 `opts.BytesPool()` 取，`NewReaderIterator` 也可以由 `DefaultReaderIteratorAllocFn` 从池里分配。

## 关键取舍

**源码事实：** `maxMult = uint8(6)`、`numMultBits = 3`、`NumSigBits = 6`、`maxOptInt = math.Pow(10.0, 13)`；`sigDiffThreshold = uint8(3)`、`sigRepeatThreshold = uint8(5)`；`convertToIntFloat` 的注释直接承认精度损失并举例 `46.000000000000001 would be returned as 46`；`maxInt = float64(math.MaxInt64)` 与 `minInt = float64(math.MinInt64)` 是 `writeNextValue` 里「差分超出 int64 就退回 float」的判据；`readIntValDiff` 对 `sig == 64` 单独开慢路径；时间单位变化后 `PrevTimeDelta = 0`；`DefaultIntOptimizationEnabled = true`。

**架构推论：**
- **这套编码的收益完全依赖「数据是规律采样的」这一假设。** delta-of-delta 对等间隔采样给出全零，一个数据点只需 1 位；间隔抖动越大，位宽越大。int 优化也是同一取向：监控指标常是「毫秒值」或「两位小数」，乘 10^k 后变成整数，差分后有效位很少。**两个优化都针对同一个数据假设，因此它们叠加时收益最好，数据一旦不规律则双双失效**。
- **有效位数用滞后器而不是精确值，是在省「切换成本」而不是省「当前位宽」。** 每次切换都要多写一位更新标志加 7 位新值；若位宽频繁抖动，切换成本会吃掉降位的收益。3/5 两个阈值就是这笔账的答案：容忍短暂偏大，换取稳定。
- **乘子只升不降（`mult > enc.maxMult` 才写更新）。** 这是单向棘轮：一旦某次需要 10^6，之后全部按 10^6 编码。代价是「小数位变少后仍然按大乘子写」，收益是不用反复传乘子。这与有效位数的双向调整形成对照——**两个维度的调整策略刻意不同**。
- **精度损失被显式接受。** 注释用具体数字承认了「46.000000000000001 → 46」。这是一个产品决策而不是疏忽：时序数据不需要 float64 的最后几位。

**而有一处主核明显更强：** 主核 `engine/db/` 的存储层是**定长页 + 变长记录 + 可选溢出页**（`storage/page.c` / `storage/record.c` / `storage/record_json_ovf.c`），一条记录的字节布局由 `catalog` 里的 schema 决定，读取时按偏移取字段，**没有任何跨记录的状态依赖**——第 N 条记录怎么解只取决于它自己的字节。M3TSZ 则是一条**强状态依赖的比特流**：解第 N 个点必须先解完前 N-1 个点（`PrevTime` / `PrevTimeDelta` / `NumSig` / `mult` / `isFloat` / `PrevFloatBits` 六个状态全在迭代器里）。这带来两个后果：① 无法随机访问，任意时间点查询必须从块头顺序解；② 无法局部修复，任何一个比特错位都会让后续全部读错，只能整块丢弃。主核的 `wal/recovery.c` 与 `storage/record.c` 在这一点上更强：坏掉一条记录只损失一条，边界由长度字段独立保证。M3DB 用 `segment.CalculateChecksum()` 在块级兜底，但那是「整块校验」而非「逐条校验」——**压缩率换来的正是这种恢复粒度**。

## 源码落点

- `src/dbnode/encoding/m3tsz/m3tsz.go` —— 全部 opcode 与常量集中处：`OpcodeZeroSig = 0x0` / `OpcodeNonZeroSig = 0x1`、`NumSigBits = 6`、`opcodeZeroValueXOR` / `opcodeContainedValueXOR` / `opcodeUncontainedValueXOR`、`opcodeUpdate` / `opcodeNoUpdate`、`opcodeUpdateSig` / `opcodeNoUpdateSig`、`opcodeUpdateMult` / `opcodeNoUpdateMult`、`opcodePositive` / `opcodeNegative`、`opcodeRepeat` / `opcodeNoRepeat`、`opcodeFloatMode` / `opcodeIntMode`、`sigDiffThreshold = 3` / `sigRepeatThreshold = 5`、`maxMult = 6` / `numMultBits = 3`、`maxOptInt = 10^13`；`convertToIntFloat`（含 Nextafter 边界确认与精度损失注释）、`convertFromIntFloat`、`createMultipliers`。
- `src/dbnode/encoding/m3tsz/encoder.go` —— `NewEncoder`、`Encode` 的时间戳 + 值两段、`writeFirstValue` 的符号处理、`writeNextValue` 的 `valDiff >= maxInt || valDiff <= minInt` 退回 float、`writeFloatVal` 的重复值短路、`writeIntVal` 的三条件判定、`writeIntSigMult` 的乘子单向棘轮、`segmentZeroCopy` / `segmentTakeOwnership`、`SetSchema` 的空实现。
- `src/dbnode/encoding/m3tsz/timestamp_encoder.go` —— `TimestampEncoder`（`PrevTime` / `PrevTimeDelta` / `TimeUnit` / `PrevAnnotationChecksum` / `timeUnitEncodedManually` / `markerEncodingScheme`）、`WriteTime`、`WriteFirstTime` / `WriteNextTime`、`writeDeltaOfDeltaTimeUnitUnchanged` 的零桶与分桶查找、`writeDeltaOfDeltaTimeUnitChanged`、`maybeWriteTimeUnitChange` 与 `shouldWriteTimeUnit`、`shouldWriteAnnotation` 的 xxhash 比较、`WriteTimeUnit`、`initialTimeUnit` 的整除校验。
- `src/dbnode/encoding/m3tsz/int_sig_bits_tracker.go` —— `IntSigBitsTracker` 三字段、`WriteIntValDiff`、`WriteIntSig` 的三种写法、`TrackNewSig` 的滞后规则。
- `src/dbnode/encoding/m3tsz/iterator.go` —— `NewReaderIterator`、`DefaultReaderIteratorAllocFn`、`Next` 的三段、`readFirstValue` / `readNextValue`、`readIntSigMult` 的逐位读与 `errInvalidMultiplier`、`readIntValDiff` 的快路径（`sig + 1` 位一次读）与 `readIntValDiffSlow`（`sig == 64`）、`Current`。

## 参考

- [M3DB 官方文档：压缩与编码](https://m3db.io/docs/architecture/compression/)
- [Gorilla 时序压缩论文](https://www.vldb.org/pvldb/vol8/p1816-teller.pdf)
- [Facebook Gorilla 时间序列数据库](https://research.facebook.com/publications/gorilla-a-fast-scalable-in-memory-time-series-database/)
- [m3db/m3 GitHub 仓库](https://github.com/m3db/m3)

## 与主核 / AI 的关系

主核 `engine/db/` 用「定长页 + 变长记录 + 独立长度字段」保证任意记录可独立解析；M3TSZ 用「二阶差分 + 有效位滞后 + 乘子棘轮」换取极限压缩率。对照两者，给 agent 五条工程启示：

1. **有损设计必须把损失写在注释里，并给可复现的例子。** `convertToIntFloat` 用 `46.000000000000001 would be returned as 46` 说明了损失边界。主核若引入任何有损压缩（如浮点列编码），也应当给出等价的具体例子，而不是只写「可能有精度损失」。
2. **压缩格式一经落盘就是不可回退的契约。** 六个解码状态（`PrevTime` / `PrevTimeDelta` / `NumSig` / `mult` / `isFloat` / `PrevFloatBits`）全在迭代器里，任何一处语义变更都会让旧文件读不出来。主核的 `wal_hdr.h` 用 32 字节文件头加版本标记解决了这个问题；M3TSZ 侧的版本信息在 `schema.IndexInfo` 的 `MajorVersion` 字段里，**编解码器自身的兼容策略必须单独审计**。
3. **滞后阈值这类参数要成对出现并解释为什么是两个。** `sigDiffThreshold = 3` 与 `sigRepeatThreshold = 5` 分别管「多小算小」与「连续几次才降」。主核若给 B-tree 加填充因子或给 freelist 加批量阈值，也应当把「触发条件」与「确认次数」分开，而不是一个数字兼两用。
4. **随机访问能力是压缩率的直接代价。** 想查块内某一个时间点，必须从块头顺序解。主核若要在压缩存储上加「按时间/主键定位」的能力，必须在格式里留索引结构（如 summaries 那种抽样偏移），否则只能全扫。
5. **快慢两条解码路径是性能工程的标准做法。** `readIntValDiff` 为 `sig == 64` 单开慢路径，避免常见情形被边界逻辑拖慢。主核的 `storage/record.c` 里若存在「变长字段跨页」这种罕见情形，同样值得为它单开一条慢路径，而不是让常见路径承担判断成本。
