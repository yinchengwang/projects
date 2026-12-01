---
project: clickhouse
feature: aggregation
title: 分组聚合的哈希表、两级与落盘
page_type: feature
schema_version: 1
refs:
  - path: src/Interpreters/Aggregator.h
    symbols: [Aggregator, executeOnBlock, mergeOnBlockSmall, writeToTemporaryFile, max_rows_to_group_by]
  - path: src/AggregateFunctions/AggregateFunctionSum.cpp
    symbols: [AggregateFunctionSum, registerAggregateFunctionSum, AggregateFunctionFactory]
---


## 一句话职责

把多路 `Block` 流按分组键累积成「聚合状态」，并在内存不够时降级为两级哈希表或落盘，最后把状态翻成结果 `Block`。

## 机制是什么

`GROUP BY` 的执行在列式引擎里是三件独立的事，`Aggregator` 把三件都攥在手里：

1. **键 → 槽（lookup）**：把分组键的列值编码成一个可哈希的键，在哈希表里找到对应槽，找不到就新建。
2. **累加（accumulate）**：把这一批行里每行的键喂给聚合函数，让它在槽里更新自己的状态（`sum` 加、`count` 加一、`uniq` 塞进 HLL…）。
3. **输出（finalize）**：把哈希表里的状态翻成列。

关键在于**第 2 步的状态不是值，是「可变字节块」**。`sum(UInt64)` 的状态就是一个 `UInt64` 累加器，`uniq` 的状态可能几百字节。源码里处处可见 `AggregateDataPtr` —— 一个指向「状态所在字节」的指针，聚合函数的接口是「给我这块字节，我按自己的布局解释它」。这个设计让**聚合函数可以任意复杂而聚合器完全不必知道它复杂**。

**第二条关键设计是「一个查询有多份哈希表」。** 多线程各自聚合本地分片（`ManyAggregatedDataVariants`），最后合并。这解释了为什么 `Aggregator` 有 `executeOnBlock`（处理一个块）与 `mergeOnBlockSmall`（把一个块当成「已有状态」合并进去）两套入口——**本地累加与跨线程合并走的是不同的代码路径**，而不是同一段代码跑两遍。

**第三条是「溢出策略」不是一种而是一族。** `max_rows_to_group_by` 一到，行为由 `group_by_overflow_mode` 决定：默认抛错；`'any'` 则「the data is aggregated as usual, except for the keys that did not fit in max_rows_to_group_by」，这些没能塞进主表的键被聚合进**一行额外的溢出行**（源码里叫 `overflow_row`）。这是分析型引擎特有的取舍：宁可给一个近似的答案并标注，也不要整条查询失败。

**第四条是「两级哈希表」。** 当键的数量超过阈值（`group_by_two_level_threshold` / `group_by_two_level_threshold_bytes`），哈希表从单级变成两级：按键的高位分桶，每个桶一张小表。好处是**桶可以独立落盘**——这直接接上「外部聚合」。

## 怎么实现的

**入口签名把「可复用的列缓冲」显式传进来。**

```cpp
bool executeOnBlock(Columns columns,
    size_t row_begin, size_t row_end,
    AggregatedDataVariants & result,
    ColumnRawPtrs & key_columns,
    AggregateColumns & aggregate_columns, /// Passed to not create them anew for each block
    bool & no_more_keys,
    AdaptiveAggregationProducer * adaptive) const;
```

注释「Passed to not create them anew for each block」说明 `key_columns` 与 `aggregate_columns` 是**跨块复用的暂存**——每块都重新分配一次 vector 会显著拖慢（一个 65536 行的块，键列指针数组本身不大，但 `AggregateColumns` 要按聚合函数数量 × 线程数分配）。`row_begin` / `row_end` 而非「整块」是因为 `WHERE` 可能已经把块内行裁掉了，只剩一个选择向量的区间。

返回值是 `bool`，注释说「Return false if the processing should be aborted (with group_by_overflow_mode = 'break')」——**溢出策略的一种是「以部分结果正常结束」**，那条路径必须能让执行器知道「别再喂了但这不是错误」。

**两级切换有专门的判定函数，且区分「键数」与「字节」。**

```cpp
bool worthConvertToTwoLevel(
    params.group_by_two_level_threshold,
    hint->sum_of_sizes,
    /*group_by_two_level_threshold_bytes*/ 0,
    /*result_size_bytes*/ 0))
```

`initDataVariantsWithSizeHint` 里，如果这个查询是**自适应聚合**（`enable_adaptive_aggregator`）就跳过单级/两级的预判——注释解释得很细：两级表**不能冻结（freeze）**，而自适应路径要靠冻结来限制表的大小，于是「一次大跑留下的尺寸会让下一次跑变成不可冻结的」。为了「warm run 的冻结点与 cold run 一致」，它宁可**忽略尺寸提示**。

**落盘（外部聚合）走 `writeToTemporaryFile`。**

```cpp
void writeToTemporaryFile(AggregatedDataVariants & data_variants, size_t max_temp_file_size = 0, bool capture_kept_keys_seed = false) const;
```

`max_temp_file_size` 为 0 表示「不设上限」，`capture_kept_keys_seed` 是为「溢出模式下 `any` 的保留键集合」做交接用的。落盘之后 `hasTemporaryData()` 为真，最终由一个 `MergingAggregated` 步骤把临时文件读回来再合并——**这就是为什么查询计划里 `addAggregationStep` 与 `addMergingAggregatedStep` 是两个独立步骤**（见 d02）。

**聚合函数在工厂里注册，注册即带文档。** `AggregateFunctionSum.cpp` 的 `registerAggregateFunctionSum(AggregateFunctionFactory & factory)` 里先构造一个 `FunctionDocumentation::Description description`（多行 raw string），最后：

```cpp
factory.registerFunction("sum", {createAggregateFunctionSum<AggregateFunctionSumSimple>, documentation, {.variant_arguments_conversion = ...}});
factory.registerFunction("sumWithOverflow", {createAggregateFunctionSum<AggregateFunctionSumWithOverflow>, documentation_overflow, ...});
```

**注册项里带文档对象**——这意味着 `SELECT sum(...)` 的语义说明是从源码里出来的，不是另写一份文档。`sum` 用 `AggregateFunctionSumSimple`（结果类型放宽，`UInt16` 的和是 `UInt64`），`sumWithOverflow` 用 `AggregateFunctionSumWithOverflow`（结果类型保持原宽度，溢出回绕）。

**类型参数化在编译期完成。** 

```cpp
using AggregateDataType = AggregateFunctionSumData<ResultType>;
using Function = AggregateFunctionSum<T, ResultType, AggregateDataType, AggregateFunctionTypeSum>;
```

所以 `sum(UInt8)` / `sum(Decimal128)` 各自是一个独立的 C++ 模板实例，**状态布局在编译期就定下来了**，运行时没有虚函数分派。

**`optimize_aggregation_in_order` 是另一条路径。**

> Used for optimize_aggregation_in_order:
> - No two-level aggregation
> - No external aggregation
> - No without_key support (it is implemented using executeOnIntervalWithoutKey())

即当数据已经按分组键有序时，聚合退化成「顺序扫描 + 只在一段连续相同键上累加」——`executeOnBlockSmall` / `executeOnIntervalWithoutKey` 是这条路径的入口。**明确声明「不支持两级、不支持落盘」**，因为有序路径本来就不需要它们。

## 关键取舍

**源码事实：** `src/Interpreters/Aggregator.h`（2153 行）第 111 行 `class Aggregator final`；第 466 行 `bool executeOnBlock(...)` 的参数表含 `ColumnRawPtrs & key_columns` 与 `AggregateColumns & aggregate_columns`，注释「Passed to not create them anew for each block」；第 142 行 `size_t max_rows_to_group_by = 0;`；第 73–76 行注释说明 `WITH TOTALS` 与 `group_by_overflow_mode = 'any'` 时溢出行的处理；第 778 行 `void writeToTemporaryFile(...)`；第 622 行 `/// Used for optimize_aggregation_in_order:` 并列出「No two-level aggregation / No external aggregation / No without_key support」；第 170 行 `bool enable_adaptive_aggregator = false;`。`src/Interpreters/Aggregator.cpp` 第 138 行 `worthConvertToTwoLevel`、第 200 行 `convertToTwoLevelTypeIfPossible`。`src/AggregateFunctions/AggregateFunctionSum.cpp`（248 行）第 90 行 `registerAggregateFunctionSum`、第 155 行与第 210 行两处 `factory.registerFunction`。

**架构推论：** **「状态是字节 + 指针」是聚合可扩展的唯一办法。** 若聚合状态必须是 C++ 类，`AggregateFunctionFactory` 就得为每种类型组合生成一个类，组合爆炸。用 `AggregateDataPtr` 让状态成为「一段带已知布局的内存」，聚合器只需知道「多大、怎么 init、怎么 merge、怎么 serialize」。

**架构推论：** **本地累加与跨线程合并必须是两条代码路径。** 累加是「按行喂」，合并是「按块并」。混在一条路径里会让两个场景都付出对方的开销。`executeOnBlock` 与 `mergeOnBlockSmall` 并列，就是这个取舍的物证。

**架构推论：** **溢出要能「部分成功」。** `'any'` 模式与 `'break'` 模式的存在，说明分析型引擎把「结果可用性」排在「结果精确性」之前（配合 `overflow_row` 让用户知道被截断了）。

**架构推论：** **两级表是「可落盘」的前提。** 单级哈希表整体是一个不可分的结构，落盘只能整表写；两级表的每个桶是独立结构，可以逐桶写、逐桶读。**所以「两级」不是性能优化，是功能前提。**

**架构推论：** **自适应路径宁可放弃尺寸提示，也要保证行为可复现。** `initDataVariantsWithSizeHint` 里那段注释说「Ignoring the size keeps a warm run's freeze point identical to a cold run's」——**同一查询在冷热缓存下表现一致**被当成比「预热后更快」更重要的目标。

**而有一处主核明显更强：** ClickHouse 的聚合状态有**统一的序列化契约**（`IMergeTreeIndexGranule` 式的 `serializeBinary` / `deserializeBinary` 一族，聚合函数亦然），因此「落盘 → 读回 → 继续合并」是无损的；主核 `engine/db/` 的 `query/exec_group.h` 里聚合器是固定字段结构体（`u64 count` / `i64 isum` / `double dsum` / `DbValue mm`），只覆盖 `COUNT`/`SUM`/`AVG`/`MIN`/`MAX` 五种，**没有「聚合状态可序列化」这个概念**，因此无法落盘、无法跨进程合并。主核要支持大结果集分组，第一件事是给聚合状态定义 `init/merge/serialize` 三件套。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/Interpreters/Aggregator.h` | `Aggregator` | 分组聚合的总持有者：键编码、状态累积、输出 |
| `src/Interpreters/Aggregator.h` | `executeOnBlock` | 一块的本地累加（键列缓冲跨块复用） |
| `src/Interpreters/Aggregator.h` | `mergeOnBlockSmall` | 把「已有状态」合并进另一个表 |
| `src/Interpreters/Aggregator.h` | `writeToTemporaryFile` | 外部聚合：把状态表落盘 |
| `src/Interpreters/Aggregator.h` | `max_rows_to_group_by` | 分组数上限，触发 `group_by_overflow_mode` |
| `src/AggregateFunctions/AggregateFunctionSum.cpp` | `AggregateFunctionSum` | SUM 的模板化实现与状态数据类型 |
| `src/AggregateFunctions/AggregateFunctionSum.cpp` | `registerAggregateFunctionSum` | 向工厂注册 `sum` 与 `sumWithOverflow`（携带文档） |
| `src/AggregateFunctions/AggregateFunctionSum.cpp` | `AggregateFunctionFactory` | 聚合函数的注册表与创建入口 |

## 参考

- [ClickHouse 源码仓库](https://github.com/ClickHouse/ClickHouse)
- [GROUP BY 与外部聚合文档](https://clickhouse.com/docs/sql-reference/statements/select/group-by)
- [HyperLogLog 原始论文（Flajolet et al., 2007）](https://hal.science/inria-00431674)
- [MonetDB/X100 向量化聚合（CIDR 2005）](https://www.cidrdb.org/cidr2005/papers/P19.pdf)

## 与主核 / AI 的关系

ClickHouse 的 `Aggregator` 与主核 `engine/db/` 的 `exec_group` / `exec_agg` 组合，是「聚合器该做到多深」的两种答案。

**其一，聚合状态的表示。** ClickHouse 用 `AggregateDataPtr` + 编译期定布局（`AggregateFunctionSum<T, ResultType, AggregateDataType, ...>` 的模板实例），状态是一段可变字节；主核 `query/exec_group.h` 用固定字段结构体：

```c
typedef struct {
    AggKind kind;
    int     col;        /* 聚合的列下标；COUNT(*) = -1 */
    u64     count;      /* 非 NULL 的个数（COUNT(*) 是行数） */
    i64     isum;       /* SUM 的整数部分 */
    double  dsum;       /* SUM/AVG 的浮点部分 */
    bool    is_real;    /* SUM 的结果是不是浮点（出现实数就转） */
    bool    seen;       /* 有没有见过非 NULL 的值 */
    DbValue mm;         /* MIN/MAX 的当前值 */
} ...
```

主核的选择更简单也更可预测：五种聚合函数、一种累加器、无虚分派。**代价是无法支持 `uniq`、`quantile`、`groupArray` 这类状态可变长的聚合。**

**其二，落盘能力。** ClickHouse 的 `writeToTemporaryFile` 让「分组数超过内存」的查询可以跑完；主核**没有落盘路径**，内存用完就是 `E_NOSPACE`。这是主核很明确的能力缺口，也是「无状态序列化契约」缺失的直接后果。

**其三，溢出策略。** ClickHouse 用 `max_rows_to_group_by` + `group_by_overflow_mode`（含 `'any'` 的溢出行）；主核的 `exec_group.c` 用一张定长 hash 组表，没有溢出模式的概念。**「部分结果 + 标注」是分析型引擎的必备能力**，主核若要做大分组必须补。

**其四，有序优化。** ClickHouse 的 `optimize_aggregation_in_order` 走 `executeOnBlockSmall` / `executeOnIntervalWithoutKey`，并且明确声明这条路径**不支持两级、不支持落盘**；主核 `exec_group.h` 有一条很有意思的不变式：「组键的**字节序 == 值的序**」，注释说「因为输出按组键排序，编码乱了就等于结果顺序错」，并用「生产实现按字节排序、参照实现按 `val_cmp` 值序排序」两个独立实现对拍。**主核已经在做「编码即排序」这件事，这正是 ClickHouse 有序聚合路径的思想。**

**其五，注册即文档。** ClickHouse 的 `factory.registerFunction("sum", {..., documentation, ...})` 把函数文档塞进注册表；主核的 `AggKind` 是一个枚举，没有文档对象。**前者的「能力自描述」可以直接搬。**

对 agent 工程有五条直接可用的启示。

**其一，「状态是字节 + 指针」让能力可无限扩展。** agent 的工具结果缓存、评测累加器，都该做成「一块带已知 init/merge 协议的内存」，而不是固定字段的 struct。

**其二，「本地累加」与「跨源合并」必须是两条路径。** 单条流内累加和跨多个来源合并，优化目标不同（前者要快，后者要不重不漏）。

**其三，溢出要能「部分成功并标注」。** agent 的长任务同样会遇到预算耗尽；给出「已处理 N 条、剩余 M 条被聚合进 other 桶」的结果，比直接抛错有用得多。

**其四，「编码即排序」是最省的排序实现。** 若键的字节编码与值序一致，那么「按字节序输出」就自动是「按值序输出」，省掉一次比较器。主核用两个实现对拍来保证这条不变式——**对拍是这个设计的安全带**。

**其五，注册项携带文档。** 让「系统能做什么」与「怎么做」在同一处声明，agent 的工具清单才不会和数据字典脱节。
