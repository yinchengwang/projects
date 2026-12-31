---
project: clickhouse
feature: aggregation
title: 分组聚合的哈希表、两级与落盘
page_type: feature
schema_version: 2
refs:
  - path: src/Interpreters/Aggregator.h
    symbols: [Aggregator, executeOnBlock, mergeOnBlockSmall, writeToTemporaryFile, max_rows_to_group_by]
  - path: src/AggregateFunctions/AggregateFunctionSum.cpp
    symbols: [AggregateFunctionSum, registerAggregateFunctionSum, AggregateFunctionFactory]
---

<figure class="wiki-viz" data-viz="clickhouse-b02-aggregation" data-kind="flow-chart" data-title="ClickHouse 分组聚合：哈希表、两级桶与外部落盘"></figure>

## 先讲个场景

### 场景一：GROUP BY 是三件事

lookup、accumulate、finalize —— 三件。

### 场景二：状态是字节块而不是值

AggregateDataPtr —— 一个指针。

### 场景三：一个查询有多份哈希表

多线程各自聚合本地分片 —— 一设计。

### 场景四：溢出是一族策略

默认、any、break —— 三种。

### 场景五：本地累加与跨线程合并

两条代码路径 —— 不混。

### 场景六：两级是落盘前提

不是性能优化 —— 一功能。

### 场景七：溢出给近似答案

标注 —— 一取舍。

### 场景八：有序路径声明不支持两级与落盘

明确 —— 一约定。

### 场景九：cold/warm 表现一致

忽略尺寸提示 —— 一目标。

### 场景十：注册带文档

registerFunction —— 一能力。

### 场景十一：状态大小与类型有关

sum 8 字节、uniq 几百字节 —— 一差异。

### 场景十二：聚合器只懂接口

init/merge/serialize —— 三件套。


### 场景十三：溢出模式可抛错

也可近似 —— 一选。


### 场景十四：注册项带文档

与能力一起 —— 一设计。


### 场景十五：溢出可给近似值

而不是失败 —— 一取向。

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

## 数据结构长什么样

### Aggregator

executeOnBlock、mergeOnBlockSmall、writeToTemporaryFile、max_rows_to_group_by。

### 状态指针

AggregateDataPtr —— 指向状态所在字节，聚合函数自己解释布局。

### 两种入口

executeOnBlock（本地累加）与 mergeOnBlockSmall（跨线程合并）—— 两路。

### 溢出行为

max_rows_to_group_by 与 group_by_overflow_mode，溢出先进 overflow_row。

### 为什么有 AggregateDataPtr

状态字节 —— 一指针。

### 为什么有 AggregateColumns

聚合列 —— 一对象。

### 为什么有 ManyAggregatedDataVariants

多份表 —— 一集合。

### 为什么有 overflow_row

溢出行 —— 一行。

### 为什么有 overflow_mode

模式 —— 一值。

### 为什么有 two_level_threshold

阈值 —— 一值。

### 为什么有 tmp file

临时文件 —— 一对象。

### 为什么有 merge aggregated

合并 —— 一步。

### 为什么有 merging step

步骤 —— 一对象。

### 为什么有 key_columns

键 —— 一列。

### 为什么有 aggregate_columns

聚合列 —— 一列。

### 为什么有 row_begin/end

行 —— 一区间。

### 为什么有 TwoLevelTable

两级 —— 一类型。

### 为什么有 SingleLevel

单级 —— 一类型。

### 为什么有 hash map

哈希 —— 一对象。

### 为什么有 variant

变体 —— 一对象。

### 为什么有 key

键 —— 一对象。

### 为什么有 state

状态 —— 一对象。

### 为什么有 reap

回收 —— 一动作。

### 为什么有 conversion

转换 —— 一模块。

### 为什么有 extent

范围 —— 一值。

### 为什么有 size hint

提示 —— 一值。

### 为什么有 mode

模式 —— 一值。

### 为什么有 aggregate

聚合 —— 一动作。

### 为什么有 Stats

统计 —— 一对象。

### 为什么有 Timer

计时 —— 一对象。

### 为什么有 total

总数 —— 一值。

### 为什么有 rows

行数 —— 一值。

### 为什么有 bytes

字节 —— 一值。

### 为什么有 Result

结果 —— 一对象。


### 为什么有 Aggregator 参数结构

参数 —— 一结构。

### 为什么有 max_rows_per_bucket

桶内上限 —— 一值。

### 为什么有 min_free_disk_space

余量 —— 一值。

### 为什么有 stats

统计 —— 一对象。

### 为什么有 result

结果 —— 一对象。

### 为什么有 hasTemporaryData

临时 —— 一方法。

### 为什么有 memory

内存 —— 一值。

### 为什么有 counter

计数 —— 一值。

### 为什么有 row

行 —— 一值。

### 为什么有 temporary file

临时 —— 一文件。


### 为什么有 DataVariants

变体 —— 一集合。

### 为什么有 Aggregator::Params

参数 —— 一对象。

### 为什么有 group by key

键 —— 一值。

### 为什么有 overflow mode

模式 —— 一值。

### 为什么有 tmp

临时 —— 一对象。

### 为什么有 buckets

桶 —— 一列表。

### 为什么有 partition

分区 —— 一值。

### 为什么有 spill

落盘 —— 一动作。

### 为什么有 spill_queue

队列 —— 一结构。

### 为什么有 write

写 —— 一动作。

### 为什么有 read

读 —— 一动作。

### 为什么有 hash

哈希 —— 一对象。


### 为什么有 state 字段

状态 —— 一对象。

### 为什么有 ptr 字段

指针 —— 一值。

### 为什么有 key 字段

键 —— 一值。

### 为什么有 slot 字段

槽 —— 一值。

### 为什么有 row 数

行 —— 一值。

### 为什么有 map 大小

大小 —— 一值。

### 为什么有 offset

位置 —— 一值。

### 为什么有 size

大小 —— 一值。

### 为什么有 type

类型 —— 一值。

### 为什么有 doc

文档 —— 一文本。


### 为什么有 hash table 的变体

single / two level —— 一类型。

## 一次操作里数据怎么变

### 一次 一次 executeOnBlock

拿块、按 row_begin/row_end 处理、返回 bool。

### 一次 一次 mergeOnBlockSmall

把已有状态表合并进另一个表 —— 另一条路。

### 一次 一次 writeToTemporaryFile

落盘 → hasTemporaryData 为真 → MergingAggregated 读回。

### 一次 一次两级切换

worthConvertToTwoLevel 判键数或字节超阈值。

### 一次 一次 lookup

键到槽 —— 一动作。

### 一次 一次 accumulate

累加 —— 一动作。

### 一次 一次 finalize

翻成列 —— 一动作。

### 一次 一次落盘

writeToTemporaryFile —— 一动作。

### 一次 一次读回

MergingAggregated —— 一动作。

### 一次 一次注册

registerFunction —— 一动作。

### 一次 一次写临时

writeToTemporaryFile —— 一动作。

### 一次 一次合并

mergeOnBlockSmall —— 一动作。

### 一次 一次读回

MergingAggregated —— 一动作。

### 一次 一次输出

finalize —— 一动作。

### 一次 一次切换

two level —— 一动作。

### 一次 一次溢出

overflow —— 一动作。

### 一次 一次加计数

count —— 一动作。

### 一次 一次累加和

sum —— 一动作。

### 一次 一次去重

uniq —— 一动作。

### 一次 一次分位数

quantile —— 一动作。

### 一次 一次收集

groupArray —— 一动作。

### 一次 一次优化

优化 —— 一动作。


### 一次 一次算 sum

sum —— 一动作。

### 一次 一次算 avg

avg —— 一动作。

### 一次 一次算 min

min —— 一动作。

### 一次 一次算 max

max —— 一动作。

### 一次 一次算 count

count —— 一动作。

### 一次 一次结果的类型

类型 —— 一值。

### 一次 一次扩宽

扩宽 —— 一动作。

### 一次 一次回绕

回绕 —— 一动作。

### 一次 一次溢出处理

溢出 —— 一动作。

### 一次 一次重试

重试 —— 一动作。


### 一次 一次清表

清 —— 一动作。

### 一次 一次扩表

扩 —— 一动作。

### 一次 一次切表

切 —— 一动作。

### 一次 一次回表

回 —— 一动作。

### 一次 一次写盘

写 —— 一动作。

### 一次 一次读盘

读 —— 一动作。

### 一次 一次分配

分配 —— 一动作。

### 一次 一次释放

释放 —— 一动作。

### 一次 一次提交

提交 —— 一动作。

### 一次 一次结束

结束 —— 一动作。


### 一次 一次初始化

init —— 一动作。

### 一次 一次合并

merge —— 一动作。

### 一次 一次序列化

serialize —— 一动作。

### 一次 一次反序列化

deserialize —— 一动作。

### 一次 一次输出

finalize —— 一动作。

### 一次 一次计数

count —— 一动作。

### 一次 一次追加

append —— 一动作。

### 一次 一次清空

clear —— 一动作。

### 一次 一次检测

check —— 一动作。

### 一次 一次报告

report —— 一动作。

## 边界与常见误解

- 不是只有一种溢出：默认抛错，any 近似，break 以部分结果结束。
- 不是单级表能耗尽？（可以）但只能是整表落盘。
- 不是两级是纯性能：它是可落盘的前提。
- 不是有序路径支持落盘：明确声明不支持。
- 不是尺寸提示总用：自适应路径宁可忽略。
- 不是聚合函数运行时虚分派：类型参数化在编译期完成。

- 不是状态恒为标量：可以是变长。
- 不是聚合器懂状态：只懂大小与接口。
- 不是有序路径可两级：不支持。
- 不是自适应用尺寸提示：宁可忽略。
- 不是每个函数都有文档：注册可带。

- 不是聚合结果马上出：先累加再输出。
- 不是内存总够：会落盘。
- 不是每个键都进主表：溢出行收纳。
- 不是阈值单一：键数与字节两维。
- 不是有序聚合一样快：它省去不必要的。

- 不是每个状态都小：变长。
- 不是每个查询都能顺序聚合：要数据有序。
- 不是注册没有开销：一次注册。
- 不是聚合器无锁：有锁。
- 不是落盘即失败：是可继续。
