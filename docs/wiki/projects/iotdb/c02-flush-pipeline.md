---
project: iotdb
feature: flush-pipeline
title: 刷盘任务与三级流水线
page_type: feature
schema_version: 1
refs:
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/flush/FlushManager.java
    symbols: [FlushManager, registerTsFileProcessor, FlushThread]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/flush/MemTableFlushTask.java
    symbols: [MemTableFlushTask, CHUNK_BUFFER_HEADROOM_NUMERATOR]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/flush/pool/FlushTaskPoolManager.java
    symbols: [FlushTaskPoolManager]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/flush/pool/FlushSubTaskPoolManager.java
    symbols: [FlushSubTaskPoolManager]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/flush/TsFileFlushPolicy.java
    symbols: [TsFileFlushPolicy, DirectFlushPolicy]
---
## 一句话职责

刷盘子系统的职责只有一个：把一张内存表按 TsFile 的编码规则写成不可变文件的片段，并把「已经写到哪个点」回填给 `TsFileResource`。`FlushManager` 是入口与线程池持有者，`MemTableFlushTask` 是一次刷盘的三级流水线（排序 → 编码 → 写盘），两级线程池负责并发，`TsFileFlushPolicy` 决定「文件满了以后谁有权关它」。它不决定内存表里存什么，也不负责把多个文件合并。

## 机制是什么

**`FlushManager` 极短（155 行），但它的注释把设计意图说清了。** 类上的 javadoc 与 `TsFileFlushPolicy` 呼应：单机 IoTDB 刷盘或关文件不受约束，分布式版本里关文件由 leader 控制、follower 不得自行关。字段只有两个池的引用：`flushPool = FlushTaskPoolManager.getInstance()`；同时 `start()` 里还会 `FlushSubTaskPoolManager.getInstance().start()`，并注册 JMX MBean 与 `FlushManagerMetrics`。

`FlushManager` 的三个暴露指标值得看：`getNumberOfWaitingTasks` / `getNumberOfWorkingTasks` / `getNumberOfPendingTasks`（后两者与 waiting 同源）、`getNumberOfWorkingSubTasks` / `getNumberOfPendingSubTasks`。也就是说**两级线程池的排队长度都单独上报**，而不是合成一个「刷盘繁忙度」。

**内部类 `FlushThread` 是一个 while 循环。** `runMayThrow()` 里：`if (null == tsFileProcessor) return;` 然后 `while (tsFileProcessor.getFlushingMemTableSize() > 0) { tsFileProcessor.flushOneMemTable(); }`，最后 `setManagedByFlushManager(false)`。即一条刷盘线程会把当前 processor 上排队的 memtable **全部刷完**才退出，而不是一张表一个任务。

`registerTsFileProcessor` 用 `synchronized (tsFileProcessor)` 做去重：已在管理中就返回已完成的 future；`getFlushingMemTableSize() > 0` 才真正 `flushPool.submit(new FlushThread(...))` 并置 `managedByFlushManager = true`。

**两级池的线程模型完全不同。** `FlushTaskPoolManager` 是 `newFixedThreadPool(config.getFlushThreadCount(), ThreadName.FLUSH)`，继承 `AbstractPoolManager`；`FlushSubTaskPoolManager` 是 `newCachedThreadPool(ThreadName.FLUSH_SUB_TASK)`。固定池跑「一次刷盘任务」，缓存池跑「流水线里的编码子任务与 IO 子任务」。

**`FlushStatus` 只有三个值**：`WORKING`（还在写）、`FLUSHING`（正在刷）、`FLUSHED`（已刷完），注释逐条给出。

**「信号表」是流水线的空转占位。** `NotifyFlushMemTable` 的 javadoc：只在同步刷盘与异步关文件时用于启动一次刷盘任务，这张表不由 `MemTablePool` 管理、也不存数据；它的 `copy()` 返回 `null`，`isSignalMemTable()` 返回 `true`。

## 怎么实现的

**一次刷盘的临时内存要事先预留。** `MemTableFlushTask.syncFlushMemTable()` 先 `estimateTemporaryMemory(memTable.memSize(), memTable.getSeriesNumber(), config.getIoTaskQueueSizeForFlushing(), encodingFasterThanIo)`，再把它塞进 `try (SystemInfo.FlushMemoryReservation ignored = SystemInfo.getInstance().reserveTemporaryMemoryForFlushing("Flush[<db>/<region>/<memtableId>]", estimatedBytes))` —— 预留对象是个 `AutoCloseable`，作用域结束即归还。随后才 `subTaskPool.submit(encodingSubTask)` 与 `submit(ioSubTask)`，再 `doSyncFlushMemTable()`。

**`estimateTemporaryMemory` 的注释把系数讲透了。** `CHUNK_BUFFER_HEADROOM_NUMERATOR = 5` / `CHUNK_BUFFER_HEADROOM_DENOMINATOR = 2`，即 2.5 倍；理由写在 javadoc 里：编码后数据可能是原始值体积的 1.25 倍（变长整数对 `int` 取 5 字节、对 `long` 取 10 字节，其它编码约在 6% 内），而 buffer 是倍增扩容，容量可达编码数据的两倍。函数的另一段注释解释为什么原始份额要按 `memSize` 封顶：IO 队列最多放 `ioTaskQueueSize` 个编码后的 chunk，若序列数不超过队列槽位，队列装的不会超过整张内存表；不封顶时一张 3 序列的内存表会预留出自身 3.3 倍，可能超过整个 MemTable 预算并让拒绝阈值变成负数。

**构造期就把编码参数装配好。** 构造函数接 `IMemTable`、`RestorableTsFileIOWriter`、`storageGroup`、`dataRegionId`、`isTableModel`；其中 `ignoreAllNullRows = !isTableModel`（表模型下不忽略全空行），然后用 `config.getTargetChunkPointNum()` 与 `config.getTargetChunkSize()` 建一个 `BatchEncodeInfo(0, 0, 0, maxNumberOfPointsInPage, MAX_NUMBER_OF_POINTS_IN_CHUNK, TARGET_CHUNK_SIZE)`。`MAX_NUMBER_OF_POINTS_IN_PAGE` 来自 `TSFileDescriptor`，是 TsFile 侧的参数而不是 IoTDB 侧的。

**`flushOneMemTable` 用 `writer.mark()` 做回滚点。** 在真正建任务之前调 `writer.mark()`，刷完记 `memTableFlushPointCount = memTableToFlush.getTotalPointsNum()`。若中途失败，writer 可以退回到 mark，这就是「刷盘也是一次可截断的事务」的实现方式。

## 关键取舍

**源码事实：** `FlushManager` 只有 155 行，全部逻辑集中在一个内部类 `FlushThread` 的 `while` 循环与 `registerTsFileProcessor` 的 `synchronized`；两级线程池一个是 fixed 一个是 cached；一次刷盘前用 `estimateTemporaryMemory` 预留临时内存，`AutoCloseable` 作用域归还；`CHUNK_BUFFER_HEADROOM_NUMERATOR/DENOMINATOR` 是 5/2，注释给出「编码后约 1.25 倍、buffer 倍增扩容达 2 倍」的推导；`NotifyFlushMemTable` 是一张不存数据的信号表。

**架构推论：**
- **「一条线程刷完一个 processor 的全部待刷表」是刻意的批处理。** 每张表一个任务会让固定线程池被大量小任务塞满，且每张表都要重新建 `MemTableFlushTask`。批处理让一次线程唤醒摊薄多次建对象的成本，代价是一条慢刷盘会长时间占用一个线程。
- **固定池 + 缓存池的两级结构对应「任务」与「阶段」。** 任务数应该受控（否则 IO 打满），阶段数可以弹性（编码与 IO 交替流水），所以一个 fixed 一个 cached。若两级都用 cached，一次大批量 flush 会产生不可控的线程数。
- **刷盘临时内存也必须预留而不是随手申请。** 排序与编码会临时放大内存，不预留就会让「内存预算」在刷盘期间失效，进而让拒绝阈值失真 —— `estimateTemporaryMemory` 注释里「reject threshold 可能变成负数」正是这个后果。
- **信号表是「空任务」的标准做法。** 关文件时需要一个事件来驱动流水线，但此刻没有真实数据可刷，于是塞一张不存数据的表。比在流水线里加 `if (noData)` 分支更干净。

**而有一处主核明显更强：** 主核 `engine/db/` 的脏页回写是**单层**的：buffer pool 选 victim、若脏则写、写完成即清脏位，路径短且失败可直接重试。IoTDB 的刷盘是三层（`FlushManager` → 固定池 → 缓存池里的编码/IO 子任务），一次失败要在三层之间反向传播：子任务失败 → `CompletableFuture<Void> subTaskFailure` → `syncFlushMemTable` 抛出 → `flushOneMemTable` 用 `writer.mark()` 回退。要在 IoTDB 里定位「这次刷盘为什么没生效」，需要同时看三级的状态；主核看脏位与 WAL 尾部即可。

## 源码落点

- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/flush/FlushManager.java` —— `FlushThread` 的 while 刷完即退出、`registerTsFileProcessor` 的 `synchronized` 去重与 `isManagedByFlushManager` 标志、六个 JMX 指标（两级池分别报 waiting/working）。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/flush/MemTableFlushTask.java` —— `ignoreAllNullRows = !isTableModel`、`BatchEncodeInfo` 的六个参数、`CHUNK_BUFFER_HEADROOM_NUMERATOR/DENOMINATOR` 的 2.5 倍推导、`estimateTemporaryMemory` 里「3 序列预留 3.3 倍会让拒绝阈值为负」的注释、`syncFlushMemTable` 的 `SystemInfo.FlushMemoryReservation`。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/flush/pool/FlushTaskPoolManager.java` —— fixed 池与 `getFlushThreadCount()`、`start()` 里的惰性重建。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/flush/pool/FlushSubTaskPoolManager.java` —— cached 池与 `ThreadName.FLUSH_SUB_TASK`。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/flush/TsFileFlushPolicy.java` —— 「分布式下关文件由 leader 决定」的 javadoc 与 `DirectFlushPolicy.apply` 转调 `asyncCloseOneTsFileProcessor`。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/flush/NotifyFlushMemTable.java` —— 「不存数据、不受 MemTablePool 管理」的信号表。

## 参考

- [Apache IoTDB 官方文档：存储引擎](https://iotdb.apache.org/UserGuide/latest/Technical-Insider/Storage-Engine.html)
- [Apache IoTDB GitHub 仓库](https://github.com/apache/iotdb)
- [Apache TsFile 项目主页](https://tsfile.org/)

## 与主核 / AI 的关系

主核 `engine/db/` 的脏页回写是单层，IoTDB 的刷盘是三级流水线加内存预留。对照两者，给 agent 五条启示：

1. **临时内存要预留，不要「用了再说」。** `reserveTemporaryMemoryForFlushing` + `AutoCloseable` 让刷盘期间的放大有账可查。主核若在 checkpoint 或 vacuum 时临时申请大块内存，必须同样进统一预算，否则用户写入的拒绝阈值会失真。
2. **两级池分别设线程数。** 固定池跑任务、缓存池跑阶段。主核的后台线程若只用一个池，一次慢 IO 会同时卡住所有后台动作。
3. **批处理要「刷完再退出」，而不是一表一任务。** `FlushThread` 的 while 循环是低成本高收益的写法。主核的 checkpoint 若按页提交任务，提交开销会盖过实际工作。
4. **给可回滚的写操作留 mark。** `writer.mark()` 让一次失败的刷盘不留下半截数据。主核追加写文件时若没有 mark/rollback 点，恢复期就只能靠扫描判定尾部完整性。
5. **空任务用一个空对象表达。** `NotifyFlushMemTable` 的做法比到处判空干净。主核里凡是有「这轮没东西可做」的场景，用一个 no-op 实现能显著减少分支。
