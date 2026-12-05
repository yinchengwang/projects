---
project: questdb
feature: intrinsic-interval-pruning
title: Intrinsic 区间剪枝
page_type: feature
schema_version: 1
refs:
  - path: core/src/main/java/io/questdb/griffin/WhereClauseParser.java
    symbols: [WhereClauseParser, extract, IntrinsicModel]
  - path: core/src/main/java/io/questdb/griffin/model/IntrinsicModel.java
    symbols: [IntrinsicModel, buildIntervalModel, keyColumn, keyExcludedValueFuncs]
  - path: core/src/main/java/io/questdb/griffin/model/IntervalUtils.java
    symbols: [IntervalUtils, parseTickExpr, unionInPlace, intersectInPlace]
  - path: core/src/main/java/io/questdb/cairo/IntervalFwdPartitionFrameCursor.java
    symbols: [IntervalFwdPartitionFrameCursor, next, intervalsLo]
  - path: core/src/main/java/io/questdb/cairo/TimestampFinder.java
    symbols: [TimestampFinder, maxTimestampUpperBound, minTimestampLowerBound]
---
## 一句话职责

时序查询的性能几乎全在「少读」。QuestDB 的做法是在 WHERE 里**把关于指定时间戳的谓词抽出来变成一组区间**，剩下的谓词才留给行级过滤。`WhereClauseParser.extract` 负责识别与抽取，抽出的结果装进 `IntrinsicModel`（区间集合 + 一个可选的 symbol 列作为「初始高效过滤」），`IntervalUtils` 提供区间的解析与集合运算，`IntervalFwdPartitionFrameCursor` 在扫描时把区间与分区边界求交、只返回真正要扫的帧。它不负责 SQL 改写（那是 `SqlOptimiser`），也不负责表达式求值。它回答的问题是：**「这次查询到底要碰哪些分区的哪些行段」。**

## 机制是什么

**`IntrinsicModel` 的注释开门见山：`Part of implicit rule optimizer. Extracts important timestamp and indexed symbol parts from the query filter.`** 它有三个正交的部分：
- **区间**：藏在 `RuntimeIntervalModelBuilder` 里（`buildIntervalModel()` 返回 `runtimeIntervalBuilder.build()`）；
- **key 列**：`keyColumn`（注释：「用作查询初始高效过滤的已索引 symbol 列」）配 `keyValueFuncs` 与 `keyExcludedValueFuncs`、`keyExcludedNodes`、`keySubQuery`；
- **三值状态**：`intrinsicValue` 取 `TRUE = 1` / `FALSE = 2` / `UNDEFINED = 0`——**当区间运算得出空集时直接置 `FALSE`，整条查询可以短路成空结果**，不用扫任何分区。

**区间是 `LongList` 里的 lo/hi 对，不是对象数组。** `IntervalUtils` 的全局约定是「一个 `LongList` 里按 `lo, hi, lo, hi, ...` 平铺」。`parseTickExpr(timestampDriver, configuration, seq, lo, lim, position, out, sink, nowTimestamp)` 把字符串区间解析进 `out`，`unionInPlace(intervals, dividerIndex)` 与 `intersectInPlace(concatenatedIntervals, dividerIndex)` 都是**双区段原地合并**：把「0..divider 是 A、divider..end 是 B」的两段已排序区间在原地合成一段。

**区间表达式支持的不只是字面量。** `parseTickExpr` 的 javadoc 列了错误情形（未闭合括号、非法范围、空括号、非法时区、非法 duration）；`parseTickExprAndIntersect` 是「解析并求交」的组合入口；`IntervalUtils` 里还有 `applyLastEncodedInterval`、`encodeInterval` / `decodeIntervalLo` / `decodeIntervalHi`、`invert`、`subtract`、`sortAndUnionInPlace`。也就是说区间是一个**完备的小代数**（并、交、差、取反、排序）。

**分区裁剪靠「区间与分区边界求交」。** `IntervalFwdPartitionFrameCursor` 的类注释是「Cursor for partition frames that chronologically intersect collection of intervals. Partition frame low and high row will be within intervals inclusive of edges」——**返回的帧已经把行范围收窄到区间边界内**，不是「整个分区」再过滤。`next(long skipTarget)` 里 `intervalsLo` / `intervalsHi` 是当前区间指针，循环条件 `while (intervalsLo1 < intervalsHi1 && partitionLo1 < partitionHi1)` 就是「两边都没走完」。

## 怎么实现的

**抽取是「识别 + 分派 + 三值判定」的循环。** `WhereClauseParser.extract(...)` 返回 `IntrinsicModel`，内部 `extract0` 做实际工作。它从 `ObjectPool<IntrinsicModel> models` 里取模型（`IntrinsicModel.FACTORY` 是 `IntrinsicModel::new`），也就是说这条路径上不分配对象。抽取时会区分：谓词是否只关于指定时间戳（才能变区间）、symbol 的等值/IN 能否作为 key、以及「引号常量是区间、裸常量是点」这种细节——`analyzeInInterval` 附近有注释「a quoted constant is an interval ('2022-01' spans a month), a bare one a point」。

**每次区间运算后都要回填 `intrinsicValue`。** `intersectIntervals(seq, lo, lim, position)` 在 `runtimeIntervalBuilder.isEmptySet()` 为真时置 `intrinsicValue = FALSE`；`subtractIntervals` 同理。这个模式在 `IntrinsicModel` 里重复出现十余次——**空集是可短路信号，必须立刻传播到模型上**，否则后续还会去建扫描器。

**偏移谓词要么变区间、要么留 residual。** `mergeIntervalModelWithAddMethod(other, addMethod, offset, isInjective, shiftInputCeiling)` 的 javadoc 写得很精确：返回值「true 表示偏移谓词被完整表示成区间（调用方可以消费它）；false 表示必须留作 residual filter」。`WhereClauseParser` 里对应的注释解释得更细：合并可能产生**放宽（superset）**区间，此时「消费掉谓词会返回不满足谓词的行」，所以「保留区间用于裁剪、重建谓词用于正确性」；单位不可单射（'M'、'y'）时也走这条。

**「能否下推」是逐情形判断，不是一刀切。** `WhereClauseParser` 里有一段注释：只有对指定时间戳的谓词才能变区间（`intrinsicOps`），临时模型 `tempModel` 抽完后若 `isExtracted || tempModel.hasIntervalFilters()` 就合并，否则保留。也就是说**同一个 WHERE 里的不同合取项命运不同**，抽取器要把「抽走的」与「留下的」精确分开。

**扫描侧还有一个「时间戳查找器」抽象。** `TimestampFinder` 接口给 `maxTimestampUpperBound()` 与 `minTimestampLowerBound()`——扫描前先问「这段数据的时间边界是多少」，从而在没有任何区间谓词时也能做「超出 TTL / 早于最早数据」的短路。`NativeTimestampFinder` 与 `ParquetTimestampFinder` 是两个实现。

**区间集合本身必须保持「有序且不相交」。** `sortAndUnionInPlace(intervals, startIndex)` 的 javadoc 说：「list 里是已合并前缀 + 无序批，批可以任意顺序到达」，O(D log D) 代价；`unionInPlace` 的注释更进一步：若 B 区段严格晚于 A 的结尾，**并集就是拼起来，O(1) 返回**，因此「按升序追加并每次 union 的调用方总共只付线性代价」。这条是给增量构造区间的调用方省代价的关键。

## 关键取舍

**源码事实：** `IntrinsicModel` 有 `TRUE = 1` / `FALSE = 2` / `UNDEFINED = 0` 三值状态，且每个 `intersectIntervals` / `subtractIntervals` 重载都会在 `isEmptySet()` 时置 `FALSE`；`IntervalUtils` 用「`LongList` 里平铺 lo/hi 对」表示区间集合，`unionInPlace` / `intersectInPlace` 都是双区段原地合并，且 `unionInPlace` 对「B 严格晚于 A」有 O(1) 快路径；`mergeIntervalModelWithAddMethod` 明确区分「完整表示成区间」与「必须留 residual」；`IntervalFwdPartitionFrameCursor` 返回的帧行范围已被区间边界收窄。

**架构推论：**
- **把区间做成「小代数 + 扁平数组」，让裁剪能在编译期完成。** 不需要在运行期构造区间对象，所有运算都是对 `LongList` 的原地扫描；代价是每条运算都要自己维护「有序不相交」不变量（`sortAndUnionInPlace` 就是补这个不变量）。
- **三值状态让「空集」能短路整条计划。** 这是最省的一次优化：`intrinsicValue == FALSE` 时不需要任何游标。若没有这个状态，空区间集合会退化成「扫遍所有分区但都过滤掉」。
- **放宽区间 + residual filter 是正确性与性能的折中。** 偏移谓词数学上不一定能表示成区间（非单射单位、多段区间），QuestDB 的选择是「用放宽区间减少扫描量，用 residual 保证正确性」。这比「不能精确表示就完全不下推」高效得多。
- **key 列作为「初始高效过滤」而不是独立的索引扫描算子。** `keyColumn` 与区间并列出现在同一个模型里，说明执行器期望的是「先按 key 收窄、再按区间扫」。这与主核「先选索引访问方法再回表」的做法不同，更贴近时序场景里「symbol + 时间」的固定组合。
- **时间戳查找器把「边界查询」从扫描里拆出来。** 这让「无谓词也能短路」成为可能，也避免了每个扫描算子各写一遍边界探测。

**而有一处主核明显更强：** 主核 `engine/db/src/query/exec_scan.c` 走的是**通用谓词下推 + 索引访问方法选择**：谓词被归约成索引可回答的形式（等值 / 范围），再由 `spi/pushdown.h` 交给具体访问方法，返回的是「候选行集合」而不是「行段」。QuestDB 的 intrinsic 只覆盖「指定时间戳 + 一个 symbol 等值」这一种形状，**其他谓词（多列组合、函数谓词、范围 symbol）都退化为行级过滤**，`PostingIndexUtils` 那套索引也没有被 intrinsic 模型引用（`keyColumn` 只带等值/IN）。主核的 `storage/heap_scan.c` 还能配合 `storage/page.c` 做页级跳过，而 QuestDB 的跳过粒度是「帧」——由 `IntervalFwdPartitionFrameCursor` 决定，粒度更粗。此外主核有 `exec_cost.c` 能在多个访问路径间做选择，QuestDB 的 intrinsic 是「抽得出来就必须用」，没有代价比较。

## 源码落点

- `core/src/main/java/io/questdb/griffin/WhereClauseParser.java` —— `extract(...)` 与 `extract0`、`models` 这个 `ObjectPool<IntrinsicModel>`、`analyzeInInterval` 的「引号常量是区间、裸常量是点」注释、`tempModel` 的临时抽取与 `isExtracted || tempModel.hasIntervalFilters()` 的合并判断、偏移谓词的「放宽区间 + residual filter」注释。
- `core/src/main/java/io/questdb/griffin/model/IntrinsicModel.java` —— `TRUE = 1` / `FALSE = 2` / `UNDEFINED = 0`、`FACTORY`、`keyColumn` 的注释、`keyValueFuncs` / `keyExcludedValueFuncs` / `keyExcludedNodes` / `keySubQuery`、`buildIntervalModel`、十余个 `intersectIntervals` / `subtractIntervals` 重载与它们对 `intrinsicValue` 的回填、`mergeIntervalModelWithAddMethod` 的布尔返回语义、`clear` / `clearBetweenTempParsing`。
- `core/src/main/java/io/questdb/griffin/model/IntervalUtils.java` —— `parseTickExpr`（含 `nowTimestamp` 重载）、`parseTickExprAndIntersect`、`unionInPlace` 的 O(1) 快路径注释、`intersectInPlace` 的「a 是 0..divider、b 是 divider..end」约定、`sortAndUnionInPlace` 的 O(D log D) 与「批可任意顺序」、`encodeInterval` / `decodeIntervalLo` / `decodeIntervalHi` / `invert` / `subtract` / `applyLastEncodedInterval`、`applyExchangeFilterAndDuration` 与 `tzMarkerPos` 后的 `sortAndUnionInPlace` 调用。
- `core/src/main/java/io/questdb/cairo/IntervalFwdPartitionFrameCursor.java` —— 类注释「Partition frame low and high row will be within intervals inclusive of edges」、`next(long skipTarget)` 的 `intervalsLo1` / `intervalsHi1` 双指针循环、`toTop`。
- `core/src/main/java/io/questdb/cairo/IntervalBwdPartitionFrameCursor.java` —— `next()` 的自顶向下镜像实现。
- `core/src/main/java/io/questdb/cairo/TimestampFinder.java` 与 `NativeTimestampFinder.java` / `ParquetTimestampFinder.java` —— `maxTimestampUpperBound` / `minTimestampLowerBound` 两个边界查询与两个实现。

## 参考

- [QuestDB 官方文档：WHERE 与时间区间语法](https://questdb.com/docs/reference/sql/where/)
- [GitHub：questdb/questdb](https://github.com/questdb/questdb)
- [QuestDB 官方文档：时间戳与分区裁剪](https://questdb.com/docs/concept/partitions/)

## 与主核 / AI 的关系

主核用通用谓词下推 + 访问方法选择，QuestDB 用「intrinsic 区间 + 一个 symbol key」。这个对照给 agent 五条工程启示：

1. **空集必须是一个能短路整条计划的显式状态。** `intrinsicValue == FALSE` 让 `IntrinsicModel` 在编译期就否掉整个扫描；没有它，空区间集会变成「扫完再过滤」。主核 `query/exec_scan.c` 里的谓词归约同样应当把「恒假」提升成计划级信号，而不是留给运行期。
2. **放宽区间 + residual filter 是下推的正确姿势。** `mergeIntervalModelWithAddMethod` 返回 `false` 时就明确「保留区间用于裁剪、重建谓词用于正确性」。给主核加下推优化时，这条「放宽可以、但谓词不能丢」的原则要照抄——否则会静默返回多余的行。
3. **区间集合做成「有序不相交的扁平数组」比对象树省得多，但要自己维护不变量。** `sortAndUnionInPlace` 与 `unionInPlace` 的 O(1) 快路径都是为了低成本地维持这个不变量。主核若也做区间/范围谓词，优先选扁平表示 + 显式归一化步骤。
4. **「边界查询」值得独立成接口。** `TimestampFinder` 只有两个方法，却让「无谓词也能短路」成为可能，并允许 Native 与 Parquet 两种分区各给实现。主核 `storage/heap.c` 的元数据里同样有 min/max，把它抽成接口能让 TTL、LIMIT 1、空表判断共享同一入口。
5. **抽取器要能精确区分「抽走的」与「留下的」。** `WhereClauseParser` 的 `tempModel` + `isExtracted` 组合就是在做这件事：合并成功才消费谓词，否则原地保留。主核做谓词下推时，最危险的是「下推了但没从 residual 里删掉」（重复求值）或「删掉了但没真正下推」（漏过滤）——两侧都必须有显式布尔。
