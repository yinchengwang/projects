---
project: iotdb
feature: compaction
title: 分层合并与内外空间整理
page_type: feature
schema_version: 1
refs:
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/compaction/schedule/CompactionScheduler.java
    symbols: [CompactionScheduler]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/compaction/schedule/CompactionTaskManager.java
    symbols: [CompactionTaskManager, MAX_WAITING_TIME, candidateCompactionTaskQueue]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/compaction/selector/impl/SizeTieredCompactionSelector.java
    symbols: [SizeTieredCompactionSelector]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/compaction/execute/task/CrossSpaceCompactionTask.java
    symbols: [CrossSpaceCompactionTask]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/compaction/schedule/constant/CompactionPriority.java
    symbols: [CompactionPriority, INNER_CROSS, CROSS_INNER, BALANCE]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/compaction/schedule/constant/CompactionType.java
    symbols: [CompactionType, INNER_SEQ_COMPACTION, CROSS_COMPACTION]
---
## 一句话职责

合并子系统的职责是「把多个小的 TsFile 整理成少数大的、并按时间去重」。IoTDB 把这件事拆成三段：`CompactionScheduler` 定期挑任务并提交，`SizeTieredCompactionSelector` 按文件大小决定「哪些文件该合」，`CrossSpaceCompactionTask` / `InnerSpaceCompactionTask` 执行重写并在 `TsFileManager` 上记账替换。它不接收写入、不参与查询裁剪。

## 机制是什么

**合并分成两个空间、五种任务类型。** `CompactionType` 只有三个枚举：`INNER_SEQ_COMPACTION("inner_seq_compaction")`、`INNER_UNSEQ_COMPACTION("inner_unseq_compaction")`、`CROSS_COMPACTION("cross_compaction")`；而 `CompactionTaskType` 有六个：`INNER_SEQ`、`INNER_UNSEQ`、`CROSS`、`INSERTION`、`SETTLE`、`REPAIR`。两层枚举的差别说明：前三类是「按空间分类的常规合并」，后三类是「按触发场景分类的特殊合并」（插入式、落定式、修复式）。

**三种调度偏好构成优先级策略。** `CompactionPriority` 只有三个值：`INNER_CROSS`、`CROSS_INNER`、`BALANCE`。`CompactionScheduler` 的类注释直接写出含义：三种策略导致不同的合并偏好；对不同类型任务，调度器会按该任务的合并机制（Level / SizeTiered）调用对应 selector，选择与提交都在 selector 的 `selectInnerSpaceTask` 与 `selectCrossSpaceTask` 里完成。

**调度器是纯静态类，靠一把读写锁区分定时与手动。** `CompactionScheduler` 私有构造、字段只有 `compactionTaskSelectionLock`（注释：避免定时合并调度与手动触发冲突）与配置引用。它对外暴露四个方法：`sharedLockCompactionSelection` / `sharedUnlockCompactionSelection` / `exclusiveLockCompactionSelection` / `exclusiveUnlockCompactionSelection` —— **锁被显式暴露给调用方**，因为选择与提交过程本身需要跨方法持锁。

**`scheduleCompaction` 的执行顺序是「先内后外，且插入式延后」。** 方法先判 `tsFileManager.isAllowCompaction()`，然后：先 `tryToSubmitInnerSpaceCompactionTask(..., true, ...)`（有序），再 `(..., false, ...)`（无序），累计 `submitInnerTaskNum`；只有当 `submitInnerTaskNum == 0` 且 `context.isInsertionSelectionDelayed(timePartition)` 为真时才 `scheduleInsertionCompaction`；然后 `tryToSubmitCrossSpaceCompactionTask`；最后 `tryToSubmitSettleCompactionTask(..., false)`。注释还解释了变量名：叫 `trySubmitCount` 是因为提交进队列的任务可能因优先级低被挤出。

**`CompactionTaskManager` 是两个池加一条优先队列。** 字段：`taskExecutionPool`（注释：执行合并任务的线程池，默认 10 线程）、`subCompactionTaskExecutionPool`、`candidateCompactionTaskQueue`（`FixedPriorityBlockingQueue<AbstractCompactionTask>`，容量取 `config.getCandidateCompactionTaskQueueSize()`，比较器 `DefaultCompactionTaskComparatorImpl`）、`volatile boolean stopAllCompactionWorker`、`MAX_WAITING_TIME = 120_000L`，以及按「StorageGroup-DataRegionId -> future 集合」记录的进行中任务表。

**`SizeTieredCompactionSelector` 是按大小分层的选择器。** 类注释把算法讲透了：按文件大小选择待合并文件；选择器从旧到新遍历文件列表；当选中的文件体积或数量超过阈值就向 `CompactionTaskManager` 提交任务；任务在管理器里按 `ICompactionTaskComparator` 排序；为提高效率，选择器从「0 次合并过的文件」（即 level 0）开始向上层搜索。

## 怎么实现的

**Selector 与任务之间用纯数据解耦。** `CrossSpaceCompactionTask` 的字段是 `selectedSequenceFiles` / `selectedUnsequenceFiles` / `targetTsfileResourceList` / `emptyTargetTsFileResourceList` / `holdWriteLockList` / `selectedSeqFileSize` / `selectedUnseqFileSize` / `logFile`。构造期就把两个源文件列表的体积加出来，并 `createSummary()`；另一条构造接 `File logFile` 走恢复路径 —— 即任务可以被日志重建。

**内存估算有独立的全局缓存。** `AbstractCompactionEstimator` 的注释：按具体实现估算一次合并任务的内存成本。它有 `globalCompactionFileInfoCacheSize = 1000`、`globalCompactionRoughFileInfoCacheSize = 100000`、`maxRatioToAllocateFileInfoCache = 0.1` 三个常量，以及两张静态表 `globalFileInfoCacheForFailedCompaction` 与 `globalRoughInfoCacheForCompaction`；`allocateMemoryCostForFileInfoCache(compactionMemorySize)` 用固定条目数乘单条目内存算出一块专供估算缓存的内存预算。

## 关键取舍

**源码事实：** `CompactionScheduler` 是私有构造的纯静态类，并把选择锁的四个获取/释放方法公开给调用方；`scheduleCompaction` 里插入式合并只在「内部合并数为 0 且该分区延迟标记为真」时才做；`CompactionTaskManager` 的队列是 `FixedPriorityBlockingQueue` 且比较器可替换；`SizeTieredCompactionSelector` 从 level 0 向上搜索；`AbstractCompactionEstimator` 为「估算用的文件信息」单独分配一块最多占 10% 的内存预算。

**架构推论：**
- **合并的「选择」与「执行」分离，是为了让选择可以只跑在调度线程上。** Selector 只读元数据、产出纯数据的 `CrossCompactionTaskResource`，执行才去碰文件。这样选择阶段可以持共享锁快速扫完，执行阶段长时间 IO 不占选择锁。
- **锁被公开暴露，说明「选择」是一个跨多个调用的临界区。** `sharedLockCompactionSelection` / `exclusiveLockCompactionSelection` 把临界区边界交给调用方，好处是手动触发能整段独占，坏处是任何忘记 unlock 的调用都会永久阻塞定时调度。
- **插入式合并被刻意延后。** 只在内部合并无事可做时才做插入式，等于承认它性价比低于常规合并：它只在「乱序文件把有序文件的部分点覆盖」时才有增益。
- **给估算器单独划 10% 内存预算。** 这说明估算本身会读大量文件尾部的元数据，若与真实合并共用预算，估算就会把真实合并挤掉。

**而有一处主核明显更强：** 主核 `engine/db/` 的整理是**页内整理 + vacuum**，一个函数就能说清「搬哪些页、怎么写回、怎么更新空闲表」，且事务边界内可见性不变。IoTDB 的合并要同时处理「有序空间与乱序空间两个独立文件集合」的交叉重写：`CrossSpaceCompactionTask` 必须先按时间归并、再按设备去重，产出物要保证有序空间里同一时间戳唯一。这套语义在单机 LSM（如 RocksDB）里由内部 key 的版本号天然解决；IoTDB 因为要保证 TsFile 的列式可读性，只能靠跨空间重写，代价是多一类任务、多一套选择器、多一份内存估算。

## 源码落点

- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/compaction/schedule/CompactionScheduler.java` —— 类注释里的三策略说明与 selector 分工、`compactionTaskSelectionLock` 的「定时 vs 手动」注释、`scheduleCompaction` 的五步顺序与 `trySubmitCount` 的命名理由。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/compaction/schedule/CompactionTaskManager.java` —— `taskExecutionPool`（默认 10 线程）、`subCompactionTaskExecutionPool`、`candidateCompactionTaskQueue` 的比较器、`MAX_WAITING_TIME = 120_000L`、按 region 记录 future 集合。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/compaction/selector/impl/SizeTieredCompactionSelector.java` —— 类注释里的「从旧到新遍历 / 阈值 / level 0 向上搜索」。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/compaction/execute/task/CrossSpaceCompactionTask.java` —— 源文件与目标文件列表字段、`selectedSeqFileSize` / `selectedUnseqFileSize` 的构造期求和、`holdWriteLockList`、接 `File logFile` 的恢复构造。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/compaction/selector/estimator/AbstractCompactionEstimator.java` —— 三个缓存规模常量与 `maxRatioToAllocateFileInfoCache = 0.1`、两张静态 file info 缓存。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/compaction/schedule/constant/CompactionPriority.java` 与 `CompactionType.java` —— 三值与三值的完整枚举。

## 参考

- [Apache IoTDB 官方文档：合并](https://iotdb.apache.org/UserGuide/latest/Technical-Insider/Compaction.html)
- [Apache IoTDB GitHub 仓库](https://github.com/apache/iotdb)
- [Apache TsFile 项目主页](https://tsfile.org/)

## 与主核 / AI 的关系

主核 `engine/db/` 的整理是页内 + vacuum 的单层结构，IoTDB 的合并是「两空间交叉重写」。对照两者，给 agent 五条启示：

1. **选择与执行分离，且选择只产出纯数据。** `CrossCompactionTaskResource` + `CrossSpaceCompactionTask` 的切法让选择能持短锁、执行能持长 IO。主核若要做 vacuum 或索引重建，也应先产出「待处理清单」再执行。
2. **临界区暴露给调用方时必须成对提供四方法。** `sharedLock` / `sharedUnlock` / `exclusiveLock` / `exclusiveUnlock` 的成对形态至少让审计容易。主核若有跨函数的锁，务必同样成对命名并加注释。
3. **优先级队列容量要显式配置。** `candidateCompactionTaskQueue` 以 `getCandidateCompactionTaskQueueSize()` 为界，并接受「提交后被挤出」这一事实（`trySubmitCount` 的命名）。主核若用无界队列堆后台任务，内存会在压力下爆掉。
4. **估算本身要有预算。** `maxRatioToAllocateFileInfoCache = 0.1` 是「元数据读放大」的护栏。主核任何「先扫描统计再决定」的逻辑都该有配额。
5. **特殊任务类型单独枚举，不要塞进通用类型。** `INSERTION` / `SETTLE` / `REPAIR` 与常规三类并列而非混用，让调度器能用 `switch` 明确处理。主核若加「修复」「迁移」类后台任务，也应单独成类型。
