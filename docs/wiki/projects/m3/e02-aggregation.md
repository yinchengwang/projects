---
project: m3
feature: aggregation
title: 聚合类型矩阵与 64 位聚合 ID 压缩
page_type: feature
schema_version: 1
refs:
  - path: src/metrics/aggregation/type.go
    symbols: [Type, ValidTypes, IsValidForGauge, Quantile, ParseType]
  - path: src/metrics/aggregation/id.go
    symbols: [ID, IDLen, CompressTypes, ToProto]
  - path: src/aggregator/aggregation/counter.go
    symbols: [Counter, NewCounter, ValueOf]
  - path: src/aggregator/aggregation/timer.go
    symbols: [Timer, NewTimer, Quantile, AddBatch]
---
## 一句话职责

这一篇讲 M3DB 的**聚合算子与聚合集合的二进制表示**：`aggregation.Type` 定义「有哪些聚合」（last / min / max / mean / median / count / sum / sum_sq / stdev / 14 个分位数），`aggregation.ID` 把一组聚合压成一个 `uint64` 位图，`aggregator/aggregation` 里三套累加器（`Counter` / `Gauge` / `Timer`）负责真的算。它不负责降采样窗口怎么切（那是 `metrics/rules` 与 `aggregator/aggregator`），也不负责聚合结果写回哪里。

## 机制是什么

**类型枚举是 iota 连续的，且带一张「哪些类型对哪些指标有意义」的合法性矩阵。** `type.go` 里 `const ( UnknownType Type = iota; Last; Min; Max; Mean; Median; Count; Sum; SumSq; Stdev; P10; P20; P30; P40; P50; P60; P70; P80; P90; P95; P99; P999; P9999; P25; P75; nextTypeID = iota )`——注意 `P25` 与 `P75` 排在 `P9999` 之后，是后期追加的。`ValidTypes` 是一个 `map[Type]struct{}`，共 24 个条目。**合法性按指标类型三分**：`IsValidForGauge` 允许 `Last / Min / Max / Mean / Count / Sum / SumSq / Stdev`；`IsValidForCounter` 允许同样一组但**去掉 `Last`**；`IsValidForTimer` 只排除 `Last`（分位数都允许）。

**名字与枚举值不是同名映射。** `typeStringNames` 里 `Min` 对应 `"lower"`、`Max` 对应 `"upper"`，其余基本同名（`SumSq` 是 `"sum_sq"`）。`ParseType(str)` 先精确查 `typeStringMap`，未命中再遍历做 `strings.ToLower` 的宽松匹配，两次都失败才报 `invalid aggregation type`。

**ID 是一个 64 位位图，长度由编译期常量算出。** `IDLen = (maxTypeID)/64 + 1`，`maxTypeID = nextTypeID - 1`。`ID` 类型是 `[IDLen]uint64`。`id.go` 里有一对常量 `idBitShift = 6` 与 `idBitMask = 63`（即 2^6 = 64），以及一段**编译期自检**：`init()` 里若 `IDLen != 1` 就 `panic("id length %d cannot be represented by a single integer")`——**当前枚举总数恰好塞进一个 64 位字，代码显式禁止它长大**。

**压缩就是「置位」。** `idCompressor.Compress(aggTypes)` 先 `c.bs.ClearAll()`，对每个类型校 `IsValid()`（无效则返回 `DefaultID` + 错误），然后 `c.bs.Set(uint(aggType.ID()))`——`ID()` 就是 `int(a)`。最后 `codes := c.bs.Bytes()` 拷进 `ID` 数组，注释说明 `len(id) == len(codes) == IDLen`，必须拷贝因为 bitset 内部是切片。**没有任何旋转、哈希或前缀编码，就是位图**。

**三套累加器各管一类指标，共享同一套「值提取」接口。** `Counter` 的字段全是 `int64`（`sum` / `sumSq` / `count` / `max` / `min`），`Gauge` 全是 `float64`，`Timer` 是 `count int64` + `sum` / `sumSq float64` + 一个 `stream *cm.Stream`（分位数流）。三者都有 `ValueOf(aggType aggregation.Type) float64` 方法，把「聚合类型」翻译成具体字段：`Counter.ValueOf` 只处理 7 个类型（`Min` / `Max` / `Mean` / `Count` / `Sum` / `SumSq` / `Stdev`），其余 `return 0`；`Timer.ValueOf` 先 `if q, ok := aggType.Quantile(); ok { return t.Quantile(q) }` 再走同一套 switch。

## 怎么实现的

**`Update` 里「最后值」的判定用的是数据时间戳而不是到达顺序。** `Counter.Update` 的注释写得极清楚：`Only set the last value if this value arrives after the wall clock timestamp of previous values, not the arrival time (i.e. order received)`。实现是 `if c.lastAt.IsZero() || timestamp.After(c.lastAt) { c.lastAt = timestamp } else { c.Options.Metrics.Counter.IncValuesOutOfOrder() }`——**迟到的数据点不更新 last，只记一个「乱序值」计数**。`sum` / `count` / `max` / `min` 则**无条件累加**，因为它们是可交换的。

**`sumSq` 是「贵聚合」，按开关决定算不算。** `Counter.Update` 里 `if c.HasExpensiveAggregations { c.sumSq += value * value }`。`common.go` 的 `isExpensive(aggTypes)` 就是查「有没有 `SumSq` 或 `Stdev`」——**因为 stdev 需要 sumSq，而 sumSq 需要每值一次乘法**。`Timer.AddBatch` 里同样的开关还决定了循环体是两个还是三个语句。

**标准差用总体标准差公式，且对 `count < 2` 特判。** `common.go` 的 `stdev(count, sumSq, sum)`：`div := count * (count - 1)`，`div == 0` 返回 0，否则 `math.Sqrt((count*sumSq - sum*sum) / div)`。这是**样本标准差**（分母 `n(n-1)`），不是总体标准差。

**分位数靠流式算法，且每次取值前必须 `Flush()`。** `Timer.Quantile(q)` 是两行：`t.stream.Flush()` 再 `t.stream.Quantile(q)`。`Min` / `Max` 也是如此——因为它们也走 `cm.Stream` 而不用累加字段。**`Sum` / `SumSq` / `Count` / `Mean` / `Stdev` 则直接读字段，不需要 Flush**。这个区别很重要：分位数与极值依赖流状态，求和类只依赖计数器。

**注释替换有一个「保持最后一次」的语义与一个扩容策略。** `MaybeReplaceAnnotation(current, new)`：`new` 为空则原样返回；否则 `result := current[:0]`（复用旧底层数组），若 `cap(result) < len(new)` 就 `make([]byte, 0, 2*len(new))`——注释解释 `Twice as long in case another one comes in and we could avoid realloc`。**这是「留一倍余量」的标准做法**。

**ID 与 proto 的互转假设「只有一个字」。** `ToProto` 只有 `pb.Id = id[0]`，`FromProto` 只有 `(*id)[0] = pb.Id`——**丢掉了 `ID` 数组的其余部分**。这与 `init()` 的 `IDLen != 1` panic 是一致的：整份代码假定 64 位足够。`NewIDFromProto` 里还有一条 `TODO(cw): consider pooling these compressors, this allocates one extra slice of length one per call.`——**每次构造一个 compressor 都会多分配一个长度 1 的切片**。

**`MustCompressTypes` 是 panic 版本，`CompressTypes` 是 error 版本。** 两者实现完全一样，只是前者 `panic(err)`。`IsDefault()` 判 `id == DefaultID`（全零），`Types.IsDefault()` 判 `len(aggTypes) == 0`——**两种「默认」：位图全零 vs 列表为空**，语义等价但表示不同。

**`Types` 是一等集合类型，带 `Contains` / `String`（逗号分隔）/ 三个 `IsValidFor*` 的批量版本。** `NewTypesFromProto` 逐个转并把错误直接返回，同时把 `DefaultTypes` 作为错误时的返回值——**失败即退化到默认集合**。

## 关键取舍

**源码事实：** `P25` 与 `P75` 追加在 `P9999` 之后而不是按序插入；`typeStringNames` 里 `Min` → `"lower"`、`Max` → `"upper"`；`IDLen = (maxTypeID)/64 + 1` 且 `init()` 里 `if IDLen != 1 { panic(...) }`；`ToProto` / `FromProto` 只处理 `id[0]`；`Counter.ValueOf` 对 `Last` / `Median` / 分位数一律 `return 0`；`IsValidForCounter` 排除 `Last` 而 `IsValidForGauge` 包含它；`stdev` 的分母是 `count * (count - 1)`；`Timer.Quantile` / `Min` / `Max` 都先 `t.stream.Flush()`；`MaybeReplaceAnnotation` 的 `cap` 判断会 `2*len(newAnnotation)`；`isExpensive` 只认 `SumSq` 与 `Stdev`。

**架构推论：**
- **位图 ID 是「集合语义 + 定长传输」的最优解。** 一个聚合集合在存储与 RPC 里只占 8 字节，且 `&` / `|` 直接就是集合交并。代价是**类型总数被钉死在 64**，`init()` 的 panic 就是这个代价的显式化——加第 65 个聚合类型必须改存储格式，这条硬约束被写在代码里而不是文档里。
- **「Last 对 counter 无意义」是一条领域知识，落在合法性矩阵里。** counter 是单调累加量，取「最后一个值」在聚合上下文里没有定义（它不是瞬时值）；gauge 则正好相反。**这条知识没有写在文档里，而是写在 `IsValidForCounter` 的 switch 里**——这是把领域约束变成类型系统的正确方式。
- **「贵聚合」开关让精度与成本可权衡。** `sumSq` 需要每值一次乘法且要多存一个 int64/float64 字段；如果不查 stdev 就不该付这个成本。`isExpensive` 是一个纯函数，可以在规则编译期算一次，然后决定累加器要开哪些字段。
- **分位数与求和类走两条完全不同的实现路径。** 求和类靠加法（精确、可交换、无需 Flush），分位数靠流式近似（有误差、需要 Flush）。**同一个 `ValueOf` 接口背后是两种精度语义**，调用方必须知道 `P99` 是近似值而 `Sum` 是精确值。

**而有一处主核明显更强：** 主核 `engine/db/` 的聚合走的是 `query/exec_agg.c` 与 `query/exec_group.c`：**聚合函数是执行计划里的算子节点**，它的输入输出类型由 `catalog` 的列类型决定，`GROUP BY` 的分组键哈希、聚合状态的中间表示、以及「哪些聚合可以下推到索引」都在同一个类型系统里。M3DB 这里的聚合类型是一个**独立的、与存储 schema 无关的枚举**：`aggregation.Type` 不知道自己作用在哪个 series 上，`Counter.ValueOf` 对不适用的类型静默返回 0（而不是报错），合法性检查靠调用方主动调 `IsValidForCounter`。**主核在「聚合与类型系统绑定」这一点上明显更强**：若在 SQL 里对文本列求 `AVG`，`query/parser.c` 会在解析期就拒绝；M3DB 里对一个 gauge 请求 `P99` 只会在 `ValueOf` 里拿到 0 且毫无提示。此外主核的聚合状态是算子私有且可被 `exec_explain.c` 打印的，M3DB 的聚合状态散在 `Counter` / `Gauge` / `Timer` 三个结构体里，没有统一的中间表示。

## 源码落点

- `src/metrics/aggregation/type.go` —— `Type` 的 iota 枚举（24 个有效值 + `UnknownType` + `nextTypeID`）、`maxTypeID = nextTypeID - 1`、`typesSeparator = ","`、`ValidTypes` 的 24 条 `emptyStruct`、`typeStringNames`（`Min` → `"lower"`、`Max` → `"upper"`、`SumSq` → `"sum_sq"`）、`typeQuantileBytes`（`"0.1"` 到 `"0.9999"`）、`NewTypeFromProto`、`ID()` / `IsValid()` / `IsValidForGauge()` / `IsValidForCounter()` / `IsValidForTimer()`、`Quantile()` 与 `QuantileBytes()`、`Proto()` / `MarshalText()` / `Name()`、`ParseType` 的精确 + 宽松两级匹配、`Types` 集合类型与 `Contains` / `IsDefault` / `String` / 三个批量 `IsValidFor*`。
- `src/metrics/aggregation/id.go` —— `IDLen = (maxTypeID)/64 + 1`、`idBitShift = 6` / `idBitMask = 63`、`DefaultID`、`type ID [IDLen]uint64`、`NewIDFromProto`（含 compressor 池化的 TODO）、`IsDefault` / `Equal` / `Contains` / `Types()`、`ToProto` / `FromProto` 只碰 `id[0]`、`CompressTypes` 与 `MustCompressTypes`、`init()` 里 `if IDLen != 1 { panic(...) }`。
- `src/metrics/aggregation/id_compress.go` —— `idCompressor.Compress` 的 `ClearAll` → 逐类型 `IsValid` → `bs.Set(uint(aggType.ID()))` → `codes := c.bs.Bytes()` 拷贝进 `ID`，以及 `MustCompress` 的 panic 版本、`idDecompressor` 与 `NewIDDecompressor`。
- `src/aggregator/aggregation/counter.go` —— `Counter` 的七个 `int64` 字段、`NewCounter` 把 `max` 初始化为 `math.MinInt64`、`min` 初始化为 `math.MaxInt64`、`Update` 的「按数据时间戳判 last」与 `IncValuesOutOfOrder`、无条件累加的 `sum` / `count` / `max` / `min`、`HasExpensiveAggregations` 门控的 `sumSq`、`ValueOf` 的七类型 switch 与默认 `return 0`。
- `src/aggregator/aggregation/timer.go` —— `Timer` 的 `stream *cm.Stream` 字段、`NewTimer` 的 `streamPool.Get()` + `ResetSetData(quantiles)`、`AddBatch` 的 `recordLastAt` 与双循环（贵/不贵）、`Quantile` / `Min` / `Max` 都先 `stream.Flush()`、`ValueOf` 先查 `aggType.Quantile()` 再走 switch。
- `src/aggregator/aggregation/common.go` —— `stdev(count, sumSq, sum)` 的样本标准差公式（分母 `count * (count - 1)`）、`isExpensive` 只认 `SumSq` 与 `Stdev`、`MaybeReplaceAnnotation` 的「保持最后一次」与 `2*len(newAnnotation)` 扩容。

## 参考

- [M3DB 官方文档：聚合与降采样](https://m3db.io/docs/architecture/aggregation/)
- [M3DB 官方文档：指标类型](https://m3db.io/docs/architecture/metric_types/)
- [t-digest 与流式分位数估计](https://github.com/tdunning/t-digest)
- [m3db/m3 GitHub 仓库](https://github.com/m3db/m3)

## 与主核 / AI 的关系

主核 `engine/db/` 的聚合是执行计划里的算子、与 catalog 的列类型绑定、非法聚合在解析期就被拒；M3DB 的聚合类型是独立枚举、合法性靠调用方查、非法类型静默返回 0。对照两者，给 agent 五条工程启示：

1. **位图 ID 的容量上限要写成编译期自检而不是注释。** `init()` 里 `if IDLen != 1 { panic(...) }` 让「加第 65 个聚合类型」这件事在启动时就炸掉，而不是在某个存储路径上静默截断。主核若有任何定长位图或定长枚举打包（如权限位、错误码打包），都应当有等价的编译期静态断言或启动期检查。
2. **领域约束要落成合法性矩阵函数，不要靠文档。** `IsValidForCounter` 排除 `Last` 这件事，只在代码里。主核的 `query/exec_agg.c` 若支持多种聚合，应当有一个 `db_agg_valid_for_type()` 形状的判定，并在规划期调用。
3. **「贵聚合」应当是一个可查询的纯函数。** `isExpensive(aggTypes)` 可以在规则编译期算一次就决定累加器开哪些字段。主核若在 `query/` 里做类似「是否需要额外统计量」的判断，也应当抽成纯函数而不是散在分配逻辑里。
4. **静默返回 0 是最危险的失败模式。** `Counter.ValueOf` 对不适用类型 `return 0`，调用方拿到 0 无法区分「真的零」与「不支持」。主核的 `spi/` 若要暴露类似 `ValueOf` 的接口，应当返回 `(值, 是否支持)` 而不是单值。
5. **两种精度语义并存时必须在接口上标注。** `Sum` 精确而 `P99` 近似，但两者都从 `ValueOf` 出来。主核若在 `query/` 里同时提供精确聚合与估算聚合（如 HLL 基数），应当在类型名或注释里显式区分，否则下游会把近似值当精确值用。
