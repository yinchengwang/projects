---
project: clickhouse
feature: background-merge
title: 后台合并的选批、合成与原子换名
page_type: feature
schema_version: 2
refs:
  - path: src/Storages/MergeTree/MergeTreeDataMergerMutator.h
    symbols: [MergeTreeDataMergerMutator, selectPartsToMerge, mergePartsToTemporaryPart, mutatePartToTemporaryPart, renameMergedTemporaryPart, merges_blocker]
  - path: src/Storages/MergeTree/MergeTreeBackgroundExecutor.h
    symbols: [MergeTreeBackgroundExecutor, TaskRuntimeData, executeStep, CurrentMetrics]
---

<figure class="wiki-viz" data-viz="clickhouse-a02-background-merge" data-kind="flow-chart" data-title="ClickHouse 后台合并：选批、合成与原子换名，有界线程池与双队列"></figure>

## 先讲个场景

### 场景一：合并三段

选批、合成、换名 —— 三段各自可失败。

### 场景二：相邻是硬约束

不相邻合并会覆盖别人的区间 —— 一不变式。

### 场景三：一个 part 不能同时在两处合并

否则两个任务同时读它 —— 一约束。

### 场景四：临时 part 换名

要么旧都在、要么新就位 —— 一原子。

### 场景五：part 数不随插入涨

合并 —— 一目的。

### 场景六：决策与执行分离

选批纯函数、合成重活、换名极短 —— 三段。

### 场景七：失败要说明原因

std::expected —— 一带原因。

### 场景八：有界 + 拒绝

trySchedule 返回 bool —— 一设计。

### 场景九：手写协程

executeStep 返回 true 挂起 —— 一机制。

### 场景十：指标 RAII

构造加、析构减 —— 一纪律。

### 场景十一：三段可各自重试

选批可、合成不 —— 一段。

### 场景十二：合并慢只影响查询

不影响写入 —— 一性质。

### 场景十三：合并占用约束

一 part 不能两处 —— 一约束。

### 场景十四：严重拥堵就降级

trySchedule 返回否 —— 一策略。

## 一句话职责

在后台把「一堆相邻的小 part」持续合成「更大的 part」，并把这部机器调度在有界线程池与两条队列上，使写入不等待、读取不抖动。

## 机制是什么

INSERT 只产生 `level = 0` 的小 part。如果没人管，一天之后一张表就是几十万个 3MB 的目录，读一个 `SELECT count()` 要打开几十万个文件——**合并就是为了让 part 数量不随插入量线性增长**。

一次合并（merge）由三段组成，三段各自都是一个可以独立失败的阶段：

1. **选批（select）**：从同分区的候选 part 里挑出一组**相邻**的、可合并的窗口。这一步是纯决策，不改任何数据，因此可以反复重试、可以按各种策略打分。
2. **合成（merge）**：把这组 part 的列逐个读出来、归并、写出一个**临时 part**。这一步是纯计算 + IO，最耗资源。
3. **换名（rename）**：临时 part 校验通过后原子改名为正式 part，同时把旧 part 标记为 Outdated 并从正式集合移除。

`MergeTreeDataMergerMutator` 就是这三段的持有者，它同时管**变异（mutation，按 `ALTER` 命令重写 part）**——两者流程几乎一样，只是「读列」中间多了一步表达式改写，所以 `mutatePartToTemporaryPart` 与 `mergePartsToTemporaryPart` 并列在同一个小类里。

**为什么「相邻」是硬约束。** 合并后的 part 要用 `min_block`/`max_block` 声明一段连续行号区间。若合并了两个不相邻的 part，新区间会**覆盖**它们之间那个 part 的区间——那会破坏「同分区 part 互不相交」这个不变式（见 a01）。所以「可合并」等价于「区间相邻且中间没有别人」。源码把这条写成了选批函数的语义：

> `can_merge` - a function that determines if it is possible to merge a pair of adjacent parts.
>  - Parts between which another part can still appear can not be merged. Refer to METR-7001.
>  - A part that already merges with something in one place, you can not start to merge into something else in another place.

第二条尤其关键：**一个 part 在某一处被选进合并，就不能同时在另一处再被选一次**。否则两个合并任务会同时读它、同时产生两份新 part，最后谁也不认识谁。所以选批函数不是「找出一组好的 part」，而是**在「别人正在合并」这个约束下做一次分配**——因此它返回 `std::expected<MergeSelectorChoices, SelectMergeFailure>` 而不是简单的 vector：失败要能说明原因（候选不够、全被占用、空间不够…），而不是静默返回空。

**为什么换名要「原子」。** 合成阶段写的是 `tmp_` 前缀的临时 part；写完之后必须确保「要么旧 part 全都还在、要么新 part 已经就位且旧的全都不在」。中间态一旦被读路径看到，就会读到「既包含旧 part 又包含新 part」的重复数据，或者两条都不包含的漏洞。`renameMergedTemporaryPart` 做的正是这件事：它把新 part 换名、把旧 part 移入 Outdated、并更新 `MergeTreeData::Transaction`。

## 怎么实现的

**选批在有序区间上滑窗，不两两比对。** `selectPartsToMerge(const PartsCollectorPtr & parts_collector, const MergePredicatePtr & merge_predicate, const MergeSelectorApplier & selector, const std::optional<PartitionIdsHint> & partitions_hint)` 一次只处理**某些分区**（`partitions_hint` 用来把范围缩小——注释说这是为了减少 ReplicatedMergeTree 构造合并谓词时的 ZooKeeper 请求数）。具体做法在 `MergeTreeDataMergerMutator.cpp` 里：`splitByMergePredicate` 沿一个有序 `PartsRange` 往前走，对相邻两 part 调 `merge_predicate->canMergeParts(prev_part, current_part)`，一旦不可合并就**关掉当前区间**并记录原因：

```cpp
if (auto result = merge_predicate->canMergeParts(prev_part, current_part); !result.has_value())
{
    LOG_TRACE(series_log, "Can't merge parts {} and {}. Reason: {}", ...);
    return mergeable_range;
}
```

`canMergeParts` 返回 `std::expected` 而不是 bool，**是为了把「为什么不能合并」带出来并写进日志**。分析型引擎的合并策略常被质疑「为什么不合并」，这个字段就是给运维的答案。

**选择器与谓分解耦。** 谓词回答「能不能」，选择器回答「值不值得」——`MergeSelectorApplier` 是策略层。`selectAllPartsToMergeWithinPartition` 是它的极端版：把一整个分区全合了（对应 `OPTIMIZE TABLE ... FINAL`），并且显式允许「一个 part 自己和自己合并」（`force_full_partition_merge`），同时提供 `skip_merged_partition` 以避免对 `level > 0` 且没有过期 TTL 的单 part 白做一次全量重写。

**任务是一个可挂起/恢复的「手写协程」。** 后台执行器不是「一个线程干完一次合并」，而是一个步进机：

> Executor for a background MergeTree related operations such as merges, mutations, fetches and so on.
> It can execute only successors of ExecutableTask interface.
> Which is a self-written coroutine. It suspends, when returns true from executeStep() method.

`executeStep()` 返回 `true` 就表示「我这一步做完了但还没完，把我放回队列」。这样**一个合并任务的 IO 等待不会占住线程**：线程把这一步做完就转去推进另一个任务。`TaskRuntimeData` 把这个任务的所有可观测面集中在一处：

```cpp
TaskRuntimeData(ExecutableTaskPtr && task_, CurrentMetrics::Metric metric_, TaskProfileEvents events_)
{
    CurrentMetrics::values[metric].fetch_add(1);
}
~TaskRuntimeData() { CurrentMetrics::values[metric].fetch_sub(1); }
```

**「在跑多少个任务」这个指标由 RAII 维护**——构造加一、析构减一。注释解释了为什么用顺序一致序而不是 relaxed：「在单测里这个指标从另一个线程读，并检查某个不变式」。

**两条队列对应两种策略。** 头文件把取舍写得很清楚：

> 1) `RoundRobinRuntimeQueue`. Uses `boost::circular_buffer` as FIFO-queue. … With this architecture all merges / mutations are fairly scheduled and never starved.
> 2) `PriorityRuntimeQueue`. Uses heap to select task with smallest priority value. … **WARNING: Starvation is possible in case of overload.**

也就是说默认的「公平轮转」保证每个任务都能推进，而「优先级」换更小的合并更快完成但可能饿死大任务。`DynamicRuntimeQueue` 把两者放进一个 `variant`（`DynamicRuntimeQueueImpl<RoundRobinRuntimeQueue, PriorityRuntimeQueue>`），策略可以热切。

**有界。** `MergeTreeBackgroundExecutor(ThreadName name_, size_t threads_count_, size_t max_tasks_count_, CurrentMetrics::Metric metric_, ...)`——线程数与最大任务数都是构造参数，`trySchedule` 返回 bool 表示「排不进来」。`increaseThreadsAndMaxTasksCount` 只支持**增大**，注释说「implementing tasks eviction will definitely be too error-prone and buggy」——热重载只做安全的那一半。

**合并与变异共享一把闸。** `PartitionActionBlocker merges_blocker;` 与 `ActionBlocker ttl_merges_blocker;` 取消/阻塞所有进行中的合并与变异：注释说「on cancel() call all currently running actions will throw exception soon, and all new attempts to start a merge or mutation will throw until all LockHolder objects are destroyed」。

## 关键取舍

**源码事实：** `src/Storages/MergeTree/MergeTreeDataMergerMutator.h`（195 行）里，`selectPartsToMerge` 返回 `std::expected<MergeSelectorChoices, SelectMergeFailure>`，其上方注释写明「can_merge - a function that determines if it is possible to merge a pair of adjacent parts.」并列出两条约束（`METR-7001` 与「一个 part 不能同时在两处合并」）；`mergePartsToTemporaryPart` 的参数多达 16 个（含 `time_t time_of_merge`、`ReservationSharedPtr space_reservation`、`MergeTreeTransactionPtr txn`）；`renameMergedTemporaryPart` 与 `PartitionActionBlocker merges_blocker` 同在类中。`src/Storages/MergeTree/MergeTreeBackgroundExecutor.h`（415 行）第 265 行注释「Which is a self-written coroutine. It suspends, when returns true from executeStep() method.」，第 289 行「WARNING: Starvation is possible in case of overload.」，第 50 行 `CurrentMetrics::values[metric].fetch_add(1);`。

**架构推论：** **把「决策」与「执行」劈开是这套机制的骨架。** 选批是纯函数、可重试、可日志；合成是不可中断的重活；换名是极短的原子段。三段粒度差异巨大，如果混在一起就没法给每段配不同资源（选批要 ZooKeeper，合成要磁盘，换名要元数据锁）。

**架构推论：** **`std::expected` 而不是 bool，是把「失败原因」当成产品的一部分。** 合并策略的失败原因会进 `system.merges` 与日志，这是运维唯一的可解释性来源。

**架构推论：** **「手写协程 + 步进」把线程从 IO 等待里解放出来**，代价是每个任务必须把状态搬到堆上（`TaskRuntimeData` 持有 `ExecutableTaskPtr`），且**任意步骤之间都必须可中断**。这与「一次函数跑到底」的写法相比，代码可读性明显更差——但换来了线程数不随并发任务数增长。

**架构推论：** **指标由 RAII 维护，才可能不出错。** 计数器的加减若散落在业务分支里，异常路径必然漏。让「对象存在」等价于「计数已加」是唯一可靠的写法。

**而有一处主核明显更强：** ClickHouse 的合并是**后台异步、与写入解耦**的——INSERT 完成即返回，合并慢只影响查询速度不影响写入延迟；主核 `engine/db/` 的 `heap_compact.c` / `vacuum.c` 是**同步前台**的空间回收（`VACUUM` 走 `pager_free` + `pager_free_rebuild`），没有任何后台任务队列，也没有 `MergeTreeBackgroundExecutor` 那种「有界任务池 + 公平轮转」的调度设施。主核一旦要做「后台整理」，这套调度器是最值得抄的一块。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/Storages/MergeTree/MergeTreeDataMergerMutator.h` | `MergeTreeDataMergerMutator` | 合并/变异的总持有者 |
| `src/Storages/MergeTree/MergeTreeDataMergerMutator.h` | `selectPartsToMerge` | 在相邻与占用约束下选出一组可合并 part |
| `src/Storages/MergeTree/MergeTreeDataMergerMutator.h` | `mergePartsToTemporaryPart` | 合成临时 part（含去重、空间预留、事务） |
| `src/Storages/MergeTree/MergeTreeDataMergerMutator.h` | `mutatePartToTemporaryPart` | 按 ALTER 命令重写单个 part |
| `src/Storages/MergeTree/MergeTreeDataMergerMutator.h` | `renameMergedTemporaryPart` | 临时 part 换名为正式 part 的原子段 |
| `src/Storages/MergeTree/MergeTreeDataMergerMutator.h` | `merges_blocker` | 取消/阻塞所有进行中的合并 |
| `src/Storages/MergeTree/MergeTreeBackgroundExecutor.h` | `MergeTreeBackgroundExecutor` | 有界线程池 + 双队列的任务调度器 |
| `src/Storages/MergeTree/MergeTreeBackgroundExecutor.h` | `TaskRuntimeData` | 任务运行时态，RAII 维护任务计数指标 |
| `src/Storages/MergeTree/MergeTreeBackgroundExecutor.h` | `executeStep` | 步进接口：返回 true 表示挂起回队列 |
| `src/Storages/MergeTree/MergeTreeBackgroundExecutor.h` | `CurrentMetrics` | 在跑任务数、最大任务数的可观测指标 |

## 参考

- [ClickHouse 源码仓库](https://github.com/ClickHouse/ClickHouse)
- [MergeTree 合并与 part 生命周期文档](https://clickhouse.com/docs/engines/table-engines/mergetree-family/mergetree)
- [LSM-tree 原始论文（O'Neil et al., 1996）](https://dl.acm.org/doi/10.1145/223784.223858)
- [bLSM：带合并排序的 LSM 变体（SIGMOD 2010）](https://dl.acm.org/doi/10.1145/1807167.1807278)

## 与主核 / AI 的关系

「谁来做整理、什么时候做」，是 ClickHouse 与主核 `engine/db/` 分歧最明显的地方。

**其一，后台异步 vs 前台同步。** ClickHouse 的合并跑在 `MergeTreeBackgroundExecutor` 里，INSERT 写完小 part 就返回；主核的 `vacuum.c` / `heap_compact.c` 是被 `VACUUM` 语句直接驱动的同步过程，调用方必须等它做完。**主核的选择是对的**——它要保证 `VACUUM FULL` 之后 `pager_min_dirty_lsn` 立刻反映真实状态，而 ClickHouse 允许「合并在跑时数据是两份」（读路径靠 part 快照合并结果）。

**其二，有界任务池 vs 无限调用。** `MergeTreeBackgroundExecutor` 的 `trySchedule` 会返回 false（任务排不进来），`max_tasks_count` 是硬上限；主核没有任何「后台任务」概念，`pager_free` 的注释写得很直白：「归还之前必须保证这个页已经不属于任何结构了……本函数只做两件事：把页号放进空闲栈、检查这页当前没被 pin 住。」**它是同步语义，因此不需要队列、不需要准入控制。**

**其三，公平轮转 vs LIFO 复用。** ClickHouse 用 `RoundRobinRuntimeQueue` 保证「all merges / mutations are fairly scheduled and never starved」，并明确警告优先级策略「Starvation is possible in case of overload」。主核的全局页空闲栈是 LIFO（注释：「有空闲页时优先复用（后进先出），没有才在文件尾追加」）——**LIFO 是缓存局部性最优，但它确实可能饿死早期归还的页**。两者在「公平」和「局部性」上做了相反的权衡。

**其四，`std::expected` 的失败原因 vs `E_*` 错误码。** ClickHouse 的 `selectPartsToMerge` 返回 `std::expected<MergeSelectorChoices, SelectMergeFailure>`，把「这次为什么选不出」变成可日志的结构体；主核用 `int` 返回 `E_NOSPACE` / `E_INVAL` 这类枚举码，**语义更粗但更稳定**。前者的可解释性更强，后者的兼容性更好。

**其五，要求写进参数 vs 要求写进注释。** `mergePartsToTemporaryPart` 的 16 个参数里，`space_reservation`、`txn`、`table_lock_holder` 都是「调用方必须保证成立」的前置条件——**用类型把它们逼到调用点**。主核的 `pager_set_wal_flush` 用函数指针钩子强制「日志先于页落盘」，`wal_append_xid` 的注释则明确批评过「把 xid 放进共享对象」的写法。**两者都在用「让它没法写错」的办法替代注释。**

对 agent 工程有五条直接可用的启示。

**其一，「决策 / 执行 / 提交」三段要分开建模。** agent 里凡是「选一批任务 → 跑 → 落定」的流程，都该拆成三个可独立重试与观测的阶段，而不是一个函数跑到底。

**其二，「失败要带原因」。** 不要返回 false；返回一个能进日志的结构体。合并策略排不出批次的原因，和 agent 选不出下一步的原因，都是最有价值的诊断信息。

**其三，「一个对象不能被两处同时占用」这条约束必须显式建模。** ClickHouse 用选批函数的语义把它写出来；agent 里两个子任务同时抓同一个网页/同一条记忆，就是同一类 bug。

**其四，「步进式任务」让 IO 等待不占线程。** agent 的长任务（等 API、等工具）应当做成「一步一状态机」而不是阻塞调用，线程才能去推进别的任务。

**其五，「有界 + 拒绝」比「无界 + 排队」安全。** `trySchedule` 返回 false 让上层决定降级策略；无界队列只会把过载变成延迟，最后变成 OOM。

## 数据结构长什么样

### MergeTreeDataMergerMutator

合并与变异共用的持有者 —— 一个类。

### MergeTreeBackgroundExecutor

线程池 + 双队列 + 指标 —— 一对象。

### TaskRuntimeData

任务运行时态，RAII 维护任务计数。

### 两种队列

RoundRobinRuntimeQueue（circular_buffer FIFO）与 PriorityRuntimeQueue（heap 最小 priority）。

### expect

std::expected<MergeSelectorChoices, SelectMergeFailure> 与 std::expected 的其他返回。

### 为什么有 MergeSelectorChoices

选择结果 —— 一类型。

### 为什么有 SelectMergeFailure

失败 —— 一类型。

### 为什么有 PartsRange

有序区间 —— 一结构。

### 为什么有 PartsCollector

收集 —— 一对象。

### 为什么有 MergePredicate

谓词 —— 一对象。

### 为什么有 MergeSelectorApplier

选择器 —— 一对象。

### 为什么有 Transaction

事务 —— 一对象。

### 为什么有 MergePredicatePtr

谓词 —— 一指针。

### 为什么有 PartitionsHint

分区提示 —— 一集合。

### 为什么有 MergeSelectorApplier

策略 —— 一函数。

### 为什么有 SelectorChoices

选择 —— 一结构。

### 为什么有 ThreadName

线程名 —— 一值。

### 为什么有 PartsRange

区间 —— 一结构。

### 为什么有 Range

范围 —— 一值。

### 为什么有 CanMerge

判断 —— 一方法。

### 为什么有 Blocker

阻塞器 —— 一对象。

### 为什么有 Key

键 —— 一对象。

### 为什么有 Slot

槽 —— 一值。

### 为什么有 Expected

错误 —— 一结果。

### 为什么有 Choices

结果 —— 一集合。

### 为什么有 parts

部分 —— 一列表。

### 为什么有 range

范围 —— 一对象。

### 为什么有 Hint

提示 —— 一集合。

### 为什么有 Runtime

运行时 —— 一对象。

### 为什么有 Applier

应用 —— 一函数。

### 为什么有 SelectorPtr

指针 —— 一值。

### 为什么有 Failure

错误 —— 一对象。

### 为什么有 Kind

类型 —— 一值。

### 为什么有 chunks

块 —— 一列表。

### 为什么有 merge tree

树 —— 一对象。

### 为什么有 merge predicate

谓 —— 一对象。

### 为什么有 selector

选择 —— 一对象。

### 为什么有 runtime

运行 —— 一对象。

### 为什么有 task

任务 —— 一对象。

### 为什么有 step

步 —— 一方法。

### 为什么有 queue

队列 —— 一对象。

### 为什么有 merge name

名字 —— 一值。

### 为什么有 progress

进度 —— 一值。

### 为什么有 elapsed

耗时 —— 一值。

### 为什么有 bytes

字节 —— 一值。

### 为什么有 rows

行数 —— 一值。

### 为什么有 part 统计

统计 —— 一值。


### 为什么有 segment

段 —— 一对象。

### 为什么有 range 比较

比较 —— 一动作。

### 为什么有 struct 字段

字段 —— 一值。

### 为什么有 m_ 成员

成员 —— 一值。

### 为什么有 merge tree data

数据 —— 一对象。

### 为什么有 merge predicate ptr

谓词指针 —— 一值。

### 为什么有 select

选择 —— 一方法。

### 为什么有 const 引用

引用 —— 一值。


### 为什么有 Range of parts

一组 part —— 一区间。

### 为什么有 parts_collector

收集器 —— 一对象。

### 为什么有 merge_predicate

判定 —— 一对象。

### 为什么有 selector_applier

应用 —— 一函数。

### 为什么有 expected 返回

结果 —— 一类型。

### 为什么有 failure 原因

原因 —— 一结构。

### 为什么有 choices 列表

列表 —— 一集合。


### 为什么有 metric 字段

指标 —— 一值。

### 为什么有 executor 名字

名字 —— 一值。

### 为什么有 task 名字

任务名 —— 一值。

### 为什么有线程名

线程 —— 一值。

## 一次操作里数据怎么变

### 一次 一次选批

splitByMergePredicate 沿有序 PartsRange 走，canMergeParts 不可合并就关区间。

### 一次 一次合成

mergePartsToTemporaryPart → 临时 part。

### 一次 一次换名

renameMergedTemporaryPart → 正式 part，旧 part 标 Outdated。

### 一次 一次调度

executeStep 返回 true → 放回队列；trySchedule 返回 false → 排不进来。

### 一次 一次集合更新

旧 part 移出，新 part 加入 —— 一动作。

### 一次 一次标记 outdated

旧 part —— 一状态。

### 一次 一次事务

MergeTreeData::Transaction —— 一对象。

### 一次 一次预留空间

space_reservation —— 一动作。

### 一次 一次提交

commit —— 一动作。

### 一次 一次失败

失败 —— 一状态。

### 一次 一次选批调用

selectPartsToMerge —— 一调用。

### 一次 一次滑窗

splitByMergePredicate —— 一调用。

### 一次 一次分区全合

selectAllPartsToMerge —— 一调用。

### 一次 一次变异

mutatePartToTemporaryPart —— 一调用。

### 一次 一次换名

renameMergedTemporaryPart —— 一调用。

### 一次 一次完成

登记 —— 一动作。

### 一次 一次得到结果

成功 —— 一分支。

### 一次 一次失败

失败 —— 一分支。

### 一次 一次放弃

放弃 —— 一动作。

### 一次 一次重试

重试 —— 一动作。

### 一次 一次继续

继续 —— 一动作。

### 一次 一次排队

排队 —— 一动作。

### 一次 一次调度成功

入队 —— 一动作。

### 一次 一次调度失败

拒绝 —— 一动作。

### 一次 一次挂起

回队 —— 一动作。

### 一次 一次结束

移除 —— 一动作。

### 一次 一次取消

取消 —— 一动作。

### 一次 一次恢复

恢复 —— 一动作。


### 一次 一次预检

预检 —— 一动作。

### 一次 一次校验

校验 —— 一动作。

### 一次 一次落盘

落盘 —— 一动作。

### 一次 一次读列

读 —— 一动作。

### 一次 一次合并排序

并 —— 一动作。

### 一次 一次写

写 —— 一动作。

### 一次 一次提交

提交 —— 一动作。

### 一次 一次回收

回收 —— 一动作。


### 一次 一次选批完成

选 —— 一动作。

### 一次 一次合成临时

合 —— 一动作。

### 一次 一次校验临时

校 —— 一动作。

### 一次 一次换名

换 —— 一动作。

### 一次 一次登记

登 —— 一动作。

### 一次 一次释放

释 —— 一动作。


### 一次 一次调度

一轮 —— 一动作。

### 一次 一次完成

完成 —— 一状态。

### 一次 一次出错

出错 —— 一状态。

### 一次 一次恢复

恢复 —— 一动作。

### 一次 一次退出

退出 —— 一状态。

### 一次 一次收尾

收尾 —— 一动作。

## 边界与常见误解

- 不是任意两 part 可合并：必须相邻。
- 不是 part 能同时在两处合并：一约束。
- 不是选批只返回 bool：带失败原因。
- 不是队列只有一种：轮转与优先级可热切。
- 不是热重载可缩容：只支持增大。
- 不是合并与变异各一把锁：共享 merges_blocker。

- 不是合并先于写入：并发。
- 不是合并影响写入延迟：后台。
- 不是合并结果立马可见：换名后。
- 不是有空间就不拒：trySchedule 给否。
- 不是任务数无上限：有 max_tasks_count。

- 不是每段一样长：差异大。
- 不是序列化全表：只部分分区。
- 不是选批无成本：要遍历。
- 不是合并不占空间：预留空间。
- 不是合并任务不会饿死：优先级会。

- 不是所有分区同时压 —— 分批。
- 不是合并后旧 part 立刻没：ToOutdated。
- 不是选批没副作用：看占用。
- 不是线程数固定：只增。
- 不是合并任务都公平：优先队列会饿死。

- 不是所有情况都可合并 —— 空间不足会拒。
- 不是先合最后更优：策略决定。
- 不是合并不耗时：重活。
- 不是没任务时线程闲：一直等。
- 不是任务量不设限：有上限。
