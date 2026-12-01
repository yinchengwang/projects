---
project: rocksdb
feature: compaction-job
title: 压缩执行与刷盘
page_type: feature
schema_version: 1
refs:
  - path: db/compaction/compaction_job.cc
    symbols: [CompactionJob, Run, ProcessKeyValueCompaction, OpenCompactionOutputFile]
  - path: db/flush_job.cc
    symbols: [FlushJob, Run, WriteLevel0Table, PickMemtablesToFlush]
---

## 一句话职责

把 picker 选出的输入文件或 immutable memtable 归并成新的 SST，完成校验、文件落盘、MANIFEST 更新前的输出准备。

## 机制是什么

**`CompactionJob` 是 LSM 后台写放大的执行端**。picker 只返回一个 `Compaction` 描述对象，job 才真正打开输入 SST、创建 internal iterator、跑 `CompactionIterator`，把输出交给 `TableBuilder` 写成新文件。**执行器不关心「为什么选这些文件」——它只相信输入描述满足层级约束**。

**`CompactionJob::Run` 的职责是协调整个生命周期**：准备 subcompaction 状态、并行处理子范围、关闭输出文件、验证文件、收集统计。如果启用 subcompaction，会按 key range 把一个 compaction 拆成多个 `SubcompactionState` 并行执行，最后按输出文件号合并结果。**「按 key range 拆分」让多核并行而不破坏有序输出**。

**flush 是 compaction 的特殊前置阶段**。`FlushJob` 把 immutable memtable 直接写成 L0 SST，不需要跨 SST 归并；`WriteLevel0Table` 读取 memtable iterator、把每条 internal key 传给 `TableBuilder`。flush 成功后，`MemTableList::InstallMemtableFlushResults` 把 immutable 从列表移除并生成 `VersionEdit`。**「memtable → L0」与「多层 SST → 高层 SST」共享 TableBuilder，但输入来源不同**。

**subcompaction 让一个压缩任务多线程**：`CompactionJob` 按 key range 把输入切成多个 `SubcompactionState`，各子任务独立遍历输入、独立写输出文件，最后按文件号合并结果。**并行度来自键空间划分，而不是共享状态加锁**——这正是 LSM 相比 B+ 树更容易水平扩展的原因。

**文件滚动有两条理由**：一是达到 `target_file_size`，二是 `ShouldStopBefore(key)` 判断与 grandparent 层重叠过多。前者控制单文件大小利于后续调度，后者控制未来压缩的输入规模。**「两条理由、一个动作」让输出文件边界同时服务两个目标**。

**Listener 与统计在关键节点回调**：`Run` 里在开始、进行中、结束分别打 `TEST_SYNC_POINT`，并可向 `EventListener` 报告 `CompactionJobInfo`。**「可观测性钩子放在阶段边界而非循环内部」避免热路径开销**。

## 怎么实现的

**`CompactionJob::Run`（`compaction_job.cc`（第 1283 行））通常经历五步**：

1. 初始化 `CompactionJobStats` 与 `SubcompactionState`；
2. 为每个子范围创建 input iterator，并注册 `TEST_SYNC_POINT`；
3. 调用 `ProcessKeyValueCompaction` 逐条处理 internal key；
4. 在 `OpenCompactionOutputFile` 中创建输出文件与 `TableBuilder`，滚动文件大小或遇到 range 边界时关闭；
5. 读取回写文件做校验（`VerifyOutputFiles`），返回 `Status` 与输出列表。

**`ProcessKeyValueCompaction`（第 2151 行）是热循环**：它创建 `CompactionIterator`，按 `SeekToFirst` / `Valid` / `Next` 迭代；每个有效 key/value 写入当前 `TableBuilder`。遇到 `ShouldStopBefore(key)`（grandparent overlap 超阈值）就结束当前 SST、打开下一个；遇到目标文件大小达到 `target_file_size` 也滚动。**切分条件同时受空间与重叠度约束**，以平衡写放大与读放大。

**`OpenCompactionOutputFile`（第 2882 行）负责文件编号与环境选项**：从 `VersionSet` 分配新 file number，创建 `WritableFileWriter`，构造 `BlockBasedTableBuilder`，把 compression、checksum、table properties collector 等 options 注入。输出文件写完后先 `Finish`，再 `Sync`/`Close`，最后把 `FileMetaData`（smallest/largest key、file size、sequence bounds）填入 subcompaction 状态。**文件元数据是后续 VersionEdit 的输入**。

**`FlushJob::Run`（`flush_job.cc`（第 224 行））在 flush 路径上做同样的资源协调**：先调用 `PickMemtablesToFlush` 取得要刷的 immutable 列表，创建 `FileMetaData`，然后 `WriteLevel0Table`（第 899 行）逐条写入 L0。flush 期间仍允许新的 active memtable 接收写入，**写线程不会被磁盘 I/O 阻塞**。

**错误处理是 fail-fast**：任一 `Status` 非 OK，job 停止写当前文件，删除临时输出，返回错误；不会把部分 SST 安装进版本集合。只有 `Finish`、`Sync`、`Close` 全成功才把输出元数据交给 `VersionSet::LogAndApply`。**「先完整写文件，再原子更新 MANIFEST」确保崩溃后旧版本仍可用**。

**输出文件的元数据收集**：`OpenCompactionOutputFile` 分配 file number、创建 `WritableFileWriter`、构造 `BlockBasedTableBuilder`，并设置 `TablePropertiesCollector`。写完后把 smallest/largest key、文件大小、sequence 边界填进 `FileMetaData`——**这些正是 `VersionEdit::AddFile` 需要的字段**。

## 关键取舍

**源码事实：** `db/compaction/compaction_job.cc`（约 3000 行）定义 `CompactionJob::Run`（第 1283 行）、`ProcessKeyValueCompaction`（第 2151 行）、`OpenCompactionOutputFile`（第 2882 行），`Run` 内通过 `ProcessKeyValueCompaction` 处理子任务并在结束时验证输出。`db/flush_job.cc` 定义 `FlushJob::Run`（第 224 行）、`WriteLevel0Table`（第 899 行），`Run` 第 192 行调用 `PickMemtablesToFlush` 选 immutable。

**架构推论：** 「flush 与 compaction 共用 TableBuilder」是代码复用与格式统一的关键，**不同输入阶段共享同一输出协议**。

**架构推论：** 「subcompaction 按 key range 并行」把并行度放在有序键空间上，**避免跨范围锁**。

**架构推论：** 「先写文件、后写 MANIFEST」是两阶段提交：文件是准备阶段，VersionEdit 是提交记录，**崩溃恢复只需丢弃未提交文件**。

**架构推论：** 「grandparent overlap + target size 双约束」在写放大与读放大之间做可调节折中。

**而有一处主核明显更强：「页级 checkpoint 的原子安装」。** 主核 `storage/pager.c`/`wal/recovery.c` 以页号与 LSN 做 checkpoint，`heap_compact.c` 可在页级别回滚；RocksDB compaction 输出是文件级，**单个大 SST 的失败只能整文件丢弃，无法页级增量恢复**。对 agent 工程而言，**资源产物越大，越需要可分段提交**。

对 agent 工程最直接的价值有五条。其一，**「输出产物与提交记录分离」**：先生成 artifact，再原子登记。其二，**「按 key range 并行」**：分区应保证边界有序。其三，**「双重滚动条件」**：同时考虑大小与重叠度。其四，**「失败清理临时产物」**：未提交 artifact 不可见。其五，**「进度与统计」**：后台执行要暴露可查询的子任务状态。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `db/compaction/compaction_job.cc` | `CompactionJob` | 后台压缩执行器 |
| `db/compaction/compaction_job.cc` | `Run` | 协调子压缩、验证与提交准备 |
| `db/compaction/compaction_job.cc` | `ProcessKeyValueCompaction` | 归并热循环与输出滚动 |
| `db/compaction/compaction_job.cc` | `OpenCompactionOutputFile` | 创建 SST 输出文件 |
| `db/flush_job.cc` | `FlushJob` | immutable memtable 刷盘 |
| `db/flush_job.cc` | `WriteLevel0Table` | 写 L0 SST |
| `db/flush_job.cc` | `PickMemtablesToFlush` | 选择待刷 memtable |

## 参考

- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [CompactionJob 源码](https://github.com/facebook/rocksdb/blob/main/db/compaction/compaction_job.cc)
- [RocksDB Wiki: Compaction](https://github.com/facebook/rocksdb/wiki/Compaction)
- [RocksDB Wiki: Flush](https://github.com/facebook/rocksdb/wiki/Flush)

## 与主核 / AI 的关系

RocksDB 的 compaction/flush 执行与主核 `engine/db/` 的 `storage/heap_compact.c`、`storage/pager.c` 在「**后台整理数据并把结果原子安装**」上同构。

**「SST 文件级产物 vs 页级产物」是第一种差异。** RocksDB 一个 subcompaction 产出完整 SST；主核 heap compact 以页为单位整理并通过 pager 回写。**文件级产物简单高效，页级产物更容易增量恢复**。

**「VersionEdit 提交 vs WAL LSN 提交」是第二种差异。** RocksDB 写完文件后通过 VersionEdit + MANIFEST 登记；主核先写 WAL，再在 checkpoint 更新页状态。**两者都是准备-提交两阶段，但提交日志的粒度不同**。

**「target file size + grandparent overlap vs 页面碎片率」是第三种差异。** RocksDB 用文件大小与重叠度控制输出边界；主核用页内空闲空间与碎片率决定 compact。**前者控制读放大，后者控制页利用率**。

**而有一处主核明显更强：「EXPLAIN ANALYZE 能看到后台 I/O 成本」。** 主核可把 heap compact 的页读写、锁等待纳入执行统计；RocksDB 的 CompactionJob 统计主要通过内部 properties 暴露，**用户难以在一次查询里看到「这次 compaction 为何慢」**。

对 agent 工程最直接的价值有五条。其一，**「artifact 与提交分离」**：先生成再原子登记。其二，**「按范围并行」**：分区边界要可证明。其三，**「大小与重叠双约束」**：同时控制资源放大与查询放大。其四，**「失败清理临时产物」**：未提交 artifact 不可见。其五，**「后台统计可查询」**：为慢任务提供解释路径。
