---
project: clickhouse
feature: skip-index
title: 跳数索引的粒度、聚合器与条件判定
page_type: feature
schema_version: 1
refs:
  - path: src/Storages/MergeTree/MergeTreeIndices.h
    symbols: [IMergeTreeIndex, IMergeTreeIndexGranule, IMergeTreeIndexAggregator, IMergeTreeIndexCondition, alwaysUnknownOrTrue, getPossibleGranules]
  - path: src/Storages/MergeTree/MergeTreeIndexMinMax.h
    symbols: [MergeTreeIndexMinMax, MergeTreeIndexGranuleMinMax, MergeTreeIndexConditionMinMax]
---


## 一句话职责

为每 `granularity` 行生成一份独立的小索引（minmax / bloom_filter / text …），读查询时用它**跳过整个 granule**，而不是让查询引擎逐行判断。

## 机制是什么

ClickHouse 里有**两套完全不同的索引**，初看很像但作用互补：

- **主键索引**（`primary.idx`）：稀疏的「每 `index_granularity`（默认 8192）行取一个主键值」，用于**二分找到可能满足 `WHERE` 的 granule 区间**；
- **跳数索引**（`skp_idx_<name>.idx`）：**每 `granularity` 个 granule 一个索引片段**（注意：是 granule 的倍数，不是行！），里面是 minmax、bloom filter、全文 token 等结构，用于**在主键筛选之后进一步剪掉 granule**。

跳数索引的核心价值在于：**它不改变「哪些 granule 会被读」的精度，只减少数量**。一个 granule 一旦没被索引排除，里面 8192 行都会被完整读入、完整计算——**跳数索引是粗粒度的「排除器」，不是精确定位器**。这与 B+tree 的「索引直接给你行号」是完全不同的哲学。

**为什么这种粗粒度在列式引擎里足够好。** 因为列式读取的瓶颈是「打开文件 + 解压块 + 扫列」，而不是「定位一行」。只要能把 1000 个 granule 减到 10 个，就已经省了 99% 的 IO；再精确到行并不会更快，反而要为「行级索引」付出随机读的代价。

**第二个核心是「接口三件套」。** `MergeTreeIndices.h` 定义了三个抽象，各管一件事：

- `IMergeTreeIndexAggregator`：**构建期**——喂一批行，吐出一个 granule 的索引数据；
- `IMergeTreeIndexGranule`：**存储期**——能序列化/反序列化一份索引数据；
- `IMergeTreeIndexCondition`：**查询期**——拿一个 granule 与一个过滤条件，回答「这个 granule 可能满足吗」。

**把「写索引」与「读索引」拆成两个独立对象，是因为两者的生命周期完全不同**：写只在 INSERT / merge / mutation 时发生，读在每条查询里发生。它们之间没有共享状态（除了磁盘格式），因此可以独立演进。

**第三个核心是「格式版本与类型兼容性是一等公民」。** `IMergeTreeIndex` 把两个问题严格区分：

> - getPhysicalFormat(): what is ON DISK?
> - getDeserializedFormat(): may this part's copy of the index be DESERIALIZED?

并给后者加了一条硬规定：

> Deliberately NON-virtual: the usability checks below must not be bypassable by a format override.

**「磁盘上是什么」与「能不能读」必须是两个不同的问题，而且「能不能读」不允许被子类覆盖。** 如果允许覆盖，某个新索引类型就可能在格式异常时「自认为能读」，然后静默解出错误的 granule。

## 怎么实现的

**granule 接口是「序列化 + 内存占用」两件事。**

```cpp
struct IMergeTreeIndexGranule
{
    virtual void serializeBinary(WriteBuffer & ostr) const = 0;
    virtual void deserializeBinary(ReadBuffer & istr, MergeTreeIndexVersion version) = 0;
    [[nodiscard]] virtual bool empty() const = 0;
    [[nodiscard]] virtual size_t memoryUsageBytes() const = 0;
};
```

`memoryUsageBytes` 是纯虚的——**索引常驻内存，必须能报告自己多大**，否则缓存淘汰策略无从下手。`deserializeBinary` 带 `MergeTreeIndexVersion version`，说明**同一个索引文件可能有多个版本格式**。

**aggregator 是「滑动窗口 + 重置」。**

```cpp
struct IMergeTreeIndexAggregator
{
    virtual void update(const Block & block, size_t * pos, size_t limit) = 0;
    virtual MergeTreeIndexGranulePtr getGranuleAndReset() = 0;
};
```

`update` 里的 `pos` 是**输入输出参数**——它告诉 aggregator「从这一列的第几行开始，最多处理 limit 行」，返回时 `pos` 被推进到处理到的位置。**「一次 update 不一定消费完整块」**是因为索引粒度（granularity × index_granularity）可能与 Block 边界不对齐。`getGranuleAndReset()` 吐出当前累积的 granule 并清空——**「取走并重置」避免了额外一次拷贝**。

**condition 的关键是「短路」。**

```cpp
[[nodiscard]] virtual bool alwaysUnknownOrTrue() const = 0;
[[nodiscard]] virtual bool mayBeTrueOnGranule(MergeTreeIndexGranulePtr granule, ...) const = 0;
[[nodiscard]] virtual FilteredGranules getPossibleGranules(const MergeTreeIndexBulkGranulesPtr &) const;
```

`alwaysUnknownOrTrue()` 是**优化器入口**：如果这个索引对当前 WHERE 条件完全无用（例如 WHERE 里没有这个索引的列），就**连 granule 都不读**。这比「每个 granule 都问一遍 mayBeTrue」省得多。

`rpnEvaluatesAlwaysUnknownOrTrue` 实现了对过滤表达式的静态分析：它把 WHERE 转成 RPN（逆波兰式）栈，对四种状态求值：

```cpp
enum class RPNEvaluationIndexUsefulnessState : uint8_t
{
    TRUE,          // 这个索引可能有用
    FALSE,         // 无用
    ALWAYS_TRUE,   // 短路：整个条件恒真
    ALWAYS_FALSE   // 短路：整个条件恒假
};
```

`evalAndRpnIndexStates` / `evalOrRpnIndexStates` 对 AND / OR 做短路：AND 里只要有一个 `ALWAYS_FALSE`，整个表达式就是 `ALWAYS_FALSE`；OR 里有 `ALWAYS_TRUE` 就整体恒真。

**但这里有一个很细的语义点。** 函数末尾：

```cpp
/*
 * In case the result is `ALWAYS_TRUE`, it means we don't need any indices at all,
 * it might be a constant result.
 * Thus, we only check against the `TRUE` to determine the usefulness of the index.
 */
return rpn_stack.front() != Internal::RPNEvaluationIndexUsefulnessState::TRUE;
```

也就是说**只有明确「有用（TRUE）」才继续用索引；`ALWAYS_TRUE`（条件恒真、不需要索引）也算「不用」**。这是把「不需要索引」与「索引没用」合在同一返回值里——调用方只需要一个布尔决定「要不要跑索引路径」。

**minmax 是最简单的具体实现。** `MergeTreeIndexMinMax.h` 里三件套齐全：

- `MergeTreeIndexGranuleMinMax` 持有一个 `Ranges hyperrectangle`（**每一列一个 min/max 区间，合起来是一个超矩形**），以及 `Serializations serializations` / `DataTypes datatypes` / `FormatSettings format_settings` 用于序列化；
- `MergeTreeIndexAggregatorMinMax` 的 `update(const Block & block, size_t * pos, size_t limit)` 把这批行的每列值折进超矩形，`getGranuleAndReset()` 吐出当前矩形；
- `MergeTreeIndexConditionMinMax` 持有一个 `KeyCondition condition`，`mayBeTrueOnGranule` 判断「WHERE 条件与这个超矩形有没有交集」。

**它把 minmax 索引抽象成「高维超矩形与查询条件的相交测试」**——这是一个很干净的几何解释。

**读路径还有「类型兼容性」这道闸。** `isPartTypeCompatible()`（第 321–322 行）检查「part 里记录的列类型」与「当前元数据声明的类型」是否表示兼容：注释举的例子是「时区变化，或 `UInt8 -> Bool`，字节没变但表达式含义变了」。所以**「字节相同」不等于「语义相同」**——这是很细的一步。

## 关键取舍

**源码事实：** `src/Storages/MergeTree/MergeTreeIndices.h`（484 行）第 99 行 `struct IMergeTreeIndexGranule`（含纯虚 `serializeBinary` / `deserializeBinary(ReadBuffer &, MergeTreeIndexVersion)` / `empty()` / `memoryUsageBytes()`）；第 152 行 `struct IMergeTreeIndexAggregator`（`update(const Block &, size_t * pos, size_t limit)` / `getGranuleAndReset()`）；第 170 行 `class IMergeTreeIndexCondition`；第 175 行 `alwaysUnknownOrTrue() const = 0`；第 178 行 `mayBeTrueOnGranule(...)`；第 181 行 `getPossibleGranules(...)`；第 196 行 `rpnEvaluatesAlwaysUnknownOrTrue`，末尾注释「In case the result is `ALWAYS_TRUE`, it means we don't need any indices at all」。第 271 行 `size_t getGranularity() const { return index.granularity; }`；第 288 行注释严格区分 `getPhysicalFormat()` 与 `getDeserializedFormat()`，并在第 300 行左右写明「Deliberately NON-virtual: the usability checks below must not be bypassable by a format override」；第 321–322 行 `isPartTypeCompatible`。`src/Storages/MergeTree/MergeTreeIndexMinMax.h`（157 行）第 12 行 `MergeTreeIndexGranuleMinMax`、第 39 行 `MergeTreeIndexAggregatorMinMax`、第 54 行 `MergeTreeIndexConditionMinMax`、第 75 行 `MergeTreeIndexMinMax`，granule 持有 `Ranges hyperrectangle`。

**架构推论：** **粗粒度索引是列存的正确选择。** 只要能把 granule 数降一个数量级，逐行定位的额外收益很小；把索引做成「每 granule 一份」，序列化与缓存都简单得多。

**架构推论：** **「构建器 / 数据 / 查询器」三分离让索引可插拔。** 加一个新索引类型只需实现三件套，`IMergeTreeIndex` 基类不必知道它的语义。这是把「能力协商」放进类型系统，而不是优化器里的 if-else。

**架构推论：** **`getDeserializedFormat` 故意非虚，是「安全判定不允许被覆盖」。** 允许子类覆盖「能不能读」等于允许它绕过所有格式检查——这类口子迟早会被某个「我这个格式肯定没问题」的实现打开。

**架构推论：** **静态短路（RPN 分析）与动态判定（mayBeTrue）是两层过滤。** 前者决定「要不要读索引文件」，后者决定「这个 granule 要不要读数据文件」。**两层粒度差三个数量级**，这是跳数索引性能的关键。

**架构推论：** **「字节兼容」不等于「语义兼容」。** `isPartTypeCompatible` 对时区变化、`UInt8 -> Bool` 的拒绝，说明**索引的语义绑定在类型上而不只是字节上**；这一点很容易在 schema evolution 时被忽略。

**而有一处主核明显更强：** 主核 `engine/db/src/spi/index_am.h` 有显式的**能力位**（`#define IX_CAP_SEARCH 0x01u`、`IX_CAP_RANGE 0x02u`、`IX_CAP_KNN 0x04u`、`IX_CAP_UNIQUE 0x08u`），并注释「能力协商靠返回值，不靠类型判断……加新模态不需要改优化器」；ClickHouse 的 `IMergeTreeIndexCondition` 虽然也用虚函数做能力协商，但**没有统一的能力位图**——`alwaysUnknownOrTrue()` 是「对这条条件有没有用」，不是「这个索引支持什么操作」。**主核的能力位更适合让优化器在多种索引间做选择**，这是 ClickHouse 跳数索引抽象可以借鉴的一点。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/Storages/MergeTree/MergeTreeIndices.h` | `IMergeTreeIndex` | 跳数索引基类，管理粒度、格式与类型兼容 |
| `src/Storages/MergeTree/MergeTreeIndices.h` | `IMergeTreeIndexGranule` | 每 granule 一份索引数据的序列化/内存报告 |
| `src/Storages/MergeTree/MergeTreeIndices.h` | `IMergeTreeIndexAggregator` | 构建期：`update` 喂数据、`getGranuleAndReset` 吐出 |
| `src/Storages/MergeTree/MergeTreeIndices.h` | `IMergeTreeIndexCondition` | 查询期：条件是否可能命中某 granule |
| `src/Storages/MergeTree/MergeTreeIndices.h` | `alwaysUnknownOrTrue` | 静态短路：这条 WHERE 完全用不上索引就跳过 |
| `src/Storages/MergeTree/MergeTreeIndices.h` | `getPossibleGranules` | 批量 granule 的裁剪判定 |
| `src/Storages/MergeTree/MergeTreeIndexMinMax.h` | `MergeTreeIndexMinMax` | minmax 索引实现（三件套齐全） |
| `src/Storages/MergeTree/MergeTreeIndexMinMax.h` | `MergeTreeIndexGranuleMinMax` | 用 `Ranges hyperrectangle` 表示每列 min/max |
| `src/Storages/MergeTree/MergeTreeIndexMinMax.h` | `MergeTreeIndexConditionMinMax` | 条件与超矩形的相交测试 |

## 参考

- [ClickHouse 源码仓库](https://github.com/ClickHouse/ClickHouse)
- [跳数索引文档](https://clickhouse.com/docs/guides/developer/optimizing-pipelines/needle-in-haystack/skip-index)
- [Bloom Filter 原始论文（Bloom, 1970）](https://dl.acm.org/doi/10.1145/362686.362692)
- [Zone Maps 思想（Stonebraker, 1990s）](https://dl.acm.org/doi/10.1145/1310711.1310728)

## 与主核 / AI 的关系

跳数索引与主核 `engine/db/` 的索引抽象，是「能力如何被优化器知道」的两种设计。

**其一，能力位 vs 虚函数。** 主核 `spi/index_am.h` 定义了显式能力位：

```c
#define IX_CAP_SEARCH  0x01u   /* 支持等值查找 */
#define IX_CAP_RANGE   0x02u   /* 支持范围扫描 */
#define IX_CAP_KNN     0x04u   /* 支持近邻查询 */
#define IX_CAP_UNIQUE  0x08u   /* 唯一索引 */
```

并说明「B+tree 实现返回 `E_NOTSUP`，优化器看到 `E_NOTSUP` 就退回全表扫描——能力协商靠返回值，不靠类型判断……加新模态不需要改优化器」。ClickHouse 的 `IMergeTreeIndexCondition` 也是接口协商，但**表达方式不同**：`alwaysUnknownOrTrue()` 回答「这条条件能不能用这个索引」，`mayBeTrueOnGranule()` 回答「这个 granule 是否可能命中」——**它表达的是「过滤能力」，不是「索引种类」**。

**其二，粒度。** 主核的 `index/btree.c` 是**行级** B+tree 索引，给出精确 rid；ClickHouse 的跳数索引是**每 granule（8192 行 × N granule）一份**的粗粒度排除器。**这是行式 OLTP 与列式 OLAP 在索引粒度上的根本分歧。**

**其三，谓词下推。** 主核 `spi/pushdown.h` 把「过滤吸收进索引」做成接口，注释强调「下推只是少读一些行，不是替你判断；下推实现错了最多变慢，不会错——除非漏行，所以必须保守」。ClickHouse 的 `mayBeTrueOnGranule` 遵循同一条纪律：**返回 true 只代表「可能命中」，绝不声称「一定命中」**。这是所有粗粒度索引的正确性基础。

**其四，格式版本。** ClickHouse 的 `deserializeBinary(ReadBuffer &, MergeTreeIndexVersion version)` 让同一索引能读多版本；主核的 B+tree 索引**不写日志、崩溃后重建**（`spi/index_am.h` 注释），因此**根本不需要索引文件的格式演进**——两种策略同样正确，取舍不同。

**其五，安全判定不可覆盖。** ClickHouse 把 `getDeserializedFormat` 做成非虚，注释「usability checks below must not be bypassable by a format override」。主核的 `IndexAM` 用 `caps` 位图 + `E_NOTSUP` 返回值来做能力协商，**没有「子类覆盖安全检查」的问题**。前者靠 C++ 的 `virtual` 规则强制，后者靠 C 的接口简单性天然避免。

对 agent 工程有五条直接可用的启示。

**其一，「能力位」让选择可以自动。** agent 的工具/模型若都带一张能力位图，编排器就能自动筛选谁能处理当前任务，而不用写 if-else。

**其二，「可能命中」与「确实命中」要分开。** 所有预过滤器（检索召回、候选生成）都只能返回「可能相关」；**下推错了最多变慢，漏了就是错**。

**其三，静态短路要放在动态判定之前。** 先判断「这次要不要用索引」，再判断「这个 granule 要不要读」，能省掉整个索引文件的 IO。

**其四，「字节相同 ≠ 语义相同」。** `isPartTypeCompatible` 对时区变化、`UInt8 -> Bool` 的拒绝提醒 agent：记忆/缓存的键不能只比内容字节，还要比语义上下文。

**其五，安全判定不许被扩展点覆盖。** `getDeserializedFormat` 故意非虚；agent 的插件系统里，「这个东西能不能被信任」这类判定必须留在核心层，不能交给插件自己说。
