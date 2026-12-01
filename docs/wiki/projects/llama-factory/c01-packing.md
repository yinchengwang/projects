---
project: llama-factory
feature: packing
title: 打包与贪心装填
page_type: feature
schema_version: 1
refs:
  - path: src/llamafactory/data/processor/processor_utils.py
    symbols: [DatasetProcessor, greedy_knapsack, search_for_fit, infer_seqlen]
  - path: src/llamafactory/data/processor/supervised.py
    symbols: [SupervisedDatasetProcessor, PackedSupervisedDatasetProcessor, PackingParams]
---
## 一句话职责

把大量变长样本装进固定长度的训练槽位，用贪心背包算法最小化 padding 浪费。

## 机制是什么

**训练样本长度不一**——**有的 100 token，有的 4000 token**。**如果每条都 pad 到 cutoff 长度，短样本会浪费大量算力**。

**两个应对手段**：

1. **打包（packing）**：**把多条短样本拼进一条定长样本**（**用 EOS/特殊 token 分隔**），**让每个训练槽位都填满**；
2. **截断（truncation）**：**对超长样本，按 source/target 的比例分配截断额度**。

**`greedy_knapsack` 就是打包算法**——**它把「样本长度」当成「物品体积」，把「cutoff」当成「背包容量」，**用「排序 + 二分」把尽可能多的样本装进一个槽位**。

**第二个要点是「`infer_seqlen` 的三分支截断」**——**target 短就截断 source，source 短就截断 target，都不短就按比例分配**。**这是「保留更重要的部分」的策略**。

## 怎么实现的

**`greedy_knapsack` 的完整实现**：

```python
def greedy_knapsack(numbers: list[int], capacity: int) -> list[list[int]]:
    r"""Implement efficient greedy algorithm with binary search for the knapsack problem."""
    numbers.sort()  # sort numbers in ascending order for binary search
    knapsacks = []

    while numbers:
        current_knapsack = []
        remaining_capacity = capacity

        while True:
            index = search_for_fit(numbers, remaining_capacity)
            if index == -1:
                break  # no more numbers fit in this knapsack

            remaining_capacity -= numbers[index]
            current_knapsack.append(numbers.pop(index))

        knapsacks.append(current_knapsack)

    return knapsacks
```

**四步**：

1. **`numbers.sort()`**：**升序排序**，**让二分查找能用**；
2. **外层 while**：**每轮填满一个背包**；
3. **`search_for_fit(numbers, remaining_capacity)`**：**二分找「能放进剩余容量的最大样本」**；
4. **`pop(index)`**：**取走并减少剩余容量**，**装不下就开新背包**。

**「贪心 + 二分」而非「精确背包」**——**精确背包是 NP 难**，**贪心给出足够好的近似**。**这是「训练数据预处理不值得用精确算法」的务实取舍**。

**「`search_for_fit` 找最大能放的」**——**先放大样本，避免后面小样本塞不进**（**这是 first-fit decreasing 的变体**）。

**`infer_seqlen` 的三分支**：

```python
def infer_seqlen(source_len, target_len, cutoff_len):
    if target_len * 2 < cutoff_len:  # truncate source
        max_target_len = cutoff_len
    elif source_len * 2 < cutoff_len:  # truncate target
        max_target_len = cutoff_len - source_len
    else:  # truncate both
        max_target_len = int(cutoff_len * (target_len / (source_len + target_len)))

    new_target_len = min(max_target_len, target_len)
    max_source_len = max(cutoff_len - new_target_len, 0)
    new_source_len = min(max_source_len, source_len)
    return new_source_len, new_target_len
```

**三个分支的意义**：

- **target 很短**：**全留给 target**，**source 用剩下的**；
- **source 很短**：**先给 source**，**target 用剩下的**；
- **都不短**：**按原始长度比例分配**。

**「`* 2 < cutoff_len`」是「不到一半」的判断**——**用倍数比较避免浮点**。

**`PackingParams` 与两个 Processor**：

- **`SupervisedDatasetProcessor`**：**普通处理**（**每条样本独立**）；
- **`PackedSupervisedDatasetProcessor`**：**打包处理**（**多条拼一条**）；
- **`PackingParams`**：**打包参数**（**cutoff / packing strategy**）。

**「两种 Processor 用参数切换」**——**与参数解析模块的「变体用参数表达」一致**。

## 关键取舍

**源码事实：** `src/llamafactory/data/processor/processor_utils.py`（88 行）定义 `class DatasetProcessor`、`def greedy_knapsack(numbers, capacity)`（docstring「Implement efficient greedy algorithm with binary search for the knapsack problem.」，`numbers.sort()` 后 `search_for_fit` 循环取最大可放样本）、`def search_for_fit`、`def infer_seqlen(source_len, target_len, cutoff_len)`（三分支：target 短截 source / source 短截 target / 都短按比例 `cutoff_len * (target_len / (source_len + target_len))`）。

**源码事实：** `src/llamafactory/data/processor/supervised.py`（252 行）定义 `PackingParams` / `SupervisedDatasetProcessor` / `PackedSupervisedDatasetProcessor`。

**架构推论：** 「贪心近似而非精确解」是**「预处理步骤的精度要与它的成本匹配」**。**精确背包 NP 难，**而训练数据打包只要「够好」**——**这与主核的「优化器用启发式而非穷举」是同一纪律**。

**架构推论：** 「先放大样本」是**「first-fit decreasing 的变体」**。**大样本先放能减少后续碎片**——**这与主核的「大对象先分配，减少内存碎片」是同一思想**。

**架构推论：** 「截断按 source/target 比例」是**「资源分配要按重要性/长度加权」**。**这与主核的「缓存配额按访问频率分配」是同一类决策**。

**架构推论：** 「用倍数比较避免浮点」是**「整数运算优先」**。**这与主核的「页号用整数、避免浮点偏移」一致**。

**而有一处主核明显更强：「装填决策要能被检验」。** **PG 的 `EXPLAIN ANALYZE` 能对比估算与实际行数**；**LlamaFactory 的 packing 没有「实际浪费了多少 padding」的统计输出**。

对 agent 工程最直接的价值有五条。其一，**「贪心近似而非精确解」**：agent 的资源分配不值得用 NP 难算法。其二，**「先放大对象减少碎片」**：agent 的上下文窗口先放大文档。其三，**「截断按重要性加权」**：agent 的超长上下文要按比例保留。其四，**「整数运算优先」**：agent 的计数用整数避免浮点误差。其五，**「装填决策要能被检验」**：agent 的批处理要能看实际利用率。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/llamafactory/data/processor/processor_utils.py` | `DatasetProcessor` | 样本处理器基类 |
| `src/llamafactory/data/processor/processor_utils.py` | `greedy_knapsack` | 贪心背包装填（排序 + 二分） |
| `src/llamafactory/data/processor/processor_utils.py` | `search_for_fit` | 二分找最大可放样本 |
| `src/llamafactory/data/processor/processor_utils.py` | `infer_seqlen` | 三分支截断（按比例分配额度） |
| `src/llamafactory/data/processor/supervised.py` | `SupervisedDatasetProcessor` | 普通样本处理 |
| `src/llamafactory/data/processor/supervised.py` | `PackedSupervisedDatasetProcessor` | 打包处理 |
| `src/llamafactory/data/processor/supervised.py` | `PackingParams` | 打包参数 |

## 参考

- [LlamaFactory 源码仓库](https://github.com/hiyouga/LlamaFactory)
- [LlamaFactory 源码：src/llamafactory/data/processor/processor_utils.py](https://github.com/hiyouga/LlamaFactory/blob/main/src/llamafactory/data/processor/processor_utils.py)
- [Efficient Training on Multiple Tasks（arXiv:2107.02196）](https://arxiv.org/abs/2107.02196)
- [PostgreSQL `EXPLAIN ANALYZE` 文档](https://www.postgresql.org/docs/current/using-explain.html)

## 与主核 / AI 的关系

LlamaFactory 的打包算法与主核（多模态数据库内核）在「**把变长对象装进定长容器**」这个问题上同构——**这正是数据库 buffer pool 与 WAL 段在做的事**。

**「贪心背包 + first-fit decreasing」在主核里有极其精确的对应：PostgreSQL 的 WAL 记录打包与 `XLogInsert`。** **PG 把多条 WAL 记录塞进一个页（8KB），**用的是「能放就放、放不下换页」的贪心策略**——**「精确装箱 NP 难，贪心够好」**。

**「先放大样本减少碎片」在主核里有精确对应：PG 的 `TOAST` 与大元组处理。** **大值被外置到 TOAST 表，**主表里只留指针**——**「大对象特殊处理，减少主结构的碎片」**。

**「截断按 source/target 比例」在主核里有非常有意思的对照：PostgreSQL 的 `toast_tuple_target` 与 `fillfactor`。** **PG 决定「一行里留多少空间给内联值」，**是按表的更新模式与目标填充率权衡**——**「空间分配要按需求比例」**。

**「整数运算优先」在主核里有教科书级对应：PG 的 `BlockNumber` 与 `OffsetNumber` 全是整数。** **PG 的页内偏移用 `uint16`，**所有定位都是整数加法**——**「定长结构用整数定位」是数据库的基本纪律**。

**「装填决策要能被检验」在主核里有精确对应：PG 的 `pgstattuple` 扩展。** **它能测出一张表的实际空闲空间比例、死元组比例、膨胀程度**——**「装填的实际效果要能看」**。

**对 agent 的启示很直接**：**agent 把多个文档塞进固定上下文窗口时，**也在做「背包问题」**——**「实际塞了多少、浪费了多少、有没有更好的装法」应该有统计**。

对 agent 工程最直接的价值有五条。其一，**「贪心近似而非精确解」**：agent 的资源分配不值得用 NP 难算法。其二，**「先放大对象减少碎片」**：agent 的上下文窗口先放大文档。其三，**「截断按重要性加权」**：agent 的超长上下文要按比例保留。其四，**「整数运算优先」**：agent 的计数用整数避免浮点误差。其五，**「装填决策要能被检验」**：agent 的批处理要能看实际利用率。**
