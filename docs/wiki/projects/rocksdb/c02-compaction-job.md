---
project: rocksdb
feature: compaction-job
title: 压缩执行与刷盘
page_type: feature
schema_version: 2
refs:
  - path: db/compaction/compaction_job.cc
    symbols: [CompactionJob, Run, ProcessKeyValueCompaction, OpenCompactionOutputFile]
  - path: db/flush_job.cc
    symbols: [FlushJob, Run, WriteLevel0Table, PickMemtablesToFlush]
---

<figure class="wiki-viz" data-viz="rocksdb-c02-compaction-job" data-kind="flow-chart" data-title="压缩执行与刷盘：CompactionJob 的副区间并行与 FlushJob 的 L0 写出"></figure>

## 一句话职责


把 picker 选出的输入文件或 immutable memtable 归并成新的 SST，完成校验、文件落盘、MANIFEST 更新前的输出准备。

压缩的执行端：把 picker 给出的 Compaction 描述变成实际 I/O——按 key 范围切成若干子区间并行，逐条经 CompactionIterator 过滤后写入 BlockBasedTableBuilder，按目标文件大小与祖父层重叠度滚动输出文件，最后以「先写完并关闭输出文件、再把版本编辑写入 MANIFEST」的两阶段方式原子安装；刷盘任务走同一条输出协议把不可变内存表写成 L0 文件。

## 先讲个场景

picker 已经决定：把 L0 的三个文件与 L1 的两个重叠文件合并，输出到 L1。现在要真正干活了：打开这五个 SST，把它们的记录按 internal key 归并成一条有序流，逐条决定哪些留下，把留下的写进新文件，写完关闭、校验，再生成一个版本编辑让整个数据库原子地切换到新的文件集合。期间如果有一次磁盘写失败，整个任务必须干净地放弃，不能留下半套文件、也不能让版本指向未写完的文件。

如果数据量大，一个压缩任务还会被按 key 范围切成几段，各自在单独的线程上写自己的输出文件——不同范围的输出键区间互不重叠，所以并行不需要互相协调。flush 是这条流水线的一个简化版：输入只有一个不可变内存表，不需要归并，直接顺序写成 L0 文件。

这一页讲 `CompactionJob` 怎样把一份「压缩描述」变成一组新 SST 并原子地安装，以及 `FlushJob` 怎样走同一条输出协议。

## 数据结构长什么样


### `SubcompactionState`

`CompactionJob` 里每个并行的子区间对应一个 `SubcompactionState`：

- `Compaction* c`：整次压缩的描述（所有子任务共享）。
- `BuilderGroup builders`：本子区间用到的各表格式的 TableBuilder 集合。
- `Output* output`：当前正在写的输出文件（`WritableFileWriter`、`TableBuilder*`、`FileMetaData meta`、`std::string smallest/largest`）。
- `std::vector<Output> outputs`：本子区间已完成的输出文件列表。
- `std::vector<FileMetaData*>` 等统计字段：供 `CompactionJobStats` 累计。

### `CompactionJobInfo` 与 `CompactionJobStats`

`CompactionJobInfo`（`include/rocksdb/listener.h`）在事件回调时传给 `EventListener`：`column_family_name`、`status`、`thread_id`、`job_id`、`base_input_level`、`output_level`、`inputs`、`outputs`（文件名列表）、`compaction_reason`、`compaction_stats`。`CompactionJobStats` 是计数器结构：`elapsed_micros`、`num_input_records`、`num_input_files`、`num_output_records`、`num_output_files`、`total_input_bytes`、`total_output_bytes`、`num_records_replaced`、`num_single_del_mismatch`、`num_merge_*` 等。

### `FileMetaData`：输出文件的元数据

`FileMetaData`（`db/version_edit.h`）是 MANIFEST 与版本里的文件描述：`fd`（文件号、路径）、`file_size`、`smallest` / `largest`（InternalKey）、`largest_seqno` / `smallest_seqno`、`num_entries`、`num_deletions`、`raw_value_size`、`raw_key_size`、`compensated_file_size`，以及 `marked_for_compaction`、`being_compacted` 等状态位。压缩输出文件写完后，这些值全部被填进对象，随后序列化进 `VersionEdit::AddFile`。

### 一个子任务里有哪些对象

每个并行的子区间持有一个子任务状态对象。它最重要的成员是当前正在写的输出：一个输出描述里面装着底层文件写入器、表构建器、这份文件的元数据，以及本文件迄今的最小键与最大键；本子任务已经写完的文件则放进一个向量，待全部结束后统一交给上层。子任务还共享整次压缩的描述对象，那里给出输出层号、压缩方式、目标文件大小、祖父层重叠文件列表等配置。换句话说，子任务状态的形状正是「一份描述 + 一个当前文件 + 一串已完成文件」——所有能变的东西都在当前文件里，已完成的文件不再改动。

### 元数据里为什么留着键的边界

输出文件元数据除了文件号、文件大小、路径之外，最要紧的是这份文件的最小内部键与最大内部键，以及其中的最大序号、最小序号。最小与最大键让后续版本在查找某个键时能先把不相关的文件排除掉，这是分层结构「不需要读所有文件」的依据；序号范围则告诉读路径这份文件里记录的最新与最老版本，可用于判断是否还需要在这份文件里继续找更旧的版本。此外还有条目数、删除条数、原始键字节、原始值字节等统计量，它们既是压缩决策的输入，也会随表属性一起写进文件本身。文件没写完之前这些值都不完整，只有表构建器收尾之后才能一次性填齐并放进已完成列表。

## 机制是什么


**`CompactionJob` 是 LSM 后台写放大的执行端**。picker 只返回一个 `Compaction` 描述对象，job 才真正打开输入 SST、创建 internal iterator、跑 `CompactionIterator`，把输出交给 `TableBuilder` 写成新文件。**执行器不关心「为什么选这些文件」——它只相信输入描述满足层级约束**。

**`CompactionJob::Run` 的职责是协调整个生命周期**：准备 subcompaction 状态、并行处理子范围、关闭输出文件、验证文件、收集统计。如果启用 subcompaction，会按 key range 把一个 compaction 拆成多个 `SubcompactionState` 并行执行，最后按输出文件号合并结果。**「按 key range 拆分」让多核并行而不破坏有序输出**。

**flush 是 compaction 的特殊前置阶段**。`FlushJob` 把 immutable memtable 直接写成 L0 SST，不需要跨 SST 归并；`WriteLevel0Table` 读取 memtable iterator、把每条 internal key 传给 `TableBuilder`。flush 成功后，`MemTableList::InstallMemtableFlushResults` 把 immutable 从列表移除并生成 `VersionEdit`。**「memtable → L0」与「多层 SST → 高层 SST」共享 TableBuilder，但输入来源不同**。

**subcompaction 让一个压缩任务多线程**：`CompactionJob` 按 key range 把输入切成多个 `SubcompactionState`，各子任务独立遍历输入、独立写输出文件，最后按文件号合并结果。**并行度来自键空间划分，而不是共享状态加锁**——这正是 LSM 相比 B+ 树更容易水平扩展的原因。

**文件滚动有两条理由**：一是达到 `target_file_size`，二是 `ShouldStopBefore(key)` 判断与 grandparent 层重叠过多。前者控制单文件大小利于后续调度，后者控制未来压缩的输入规模。**「两条理由、一个动作」让输出文件边界同时服务两个目标**。

**Listener 与统计在关键节点回调**：`Run` 里在开始、进行中、结束分别打 `TEST_SYNC_POINT`，并可向 `EventListener` 报告 `CompactionJobInfo`。**「可观测性钩子放在阶段边界而非循环内部」避免热路径开销**。

### 为什么压缩要按 key 范围并行而不是按文件并行

compaction 的输入是多个文件按 internal key 归并的一条有序流，输出必须整体有序、文件之间键范围不重叠。若按输入文件分线程，每个线程的输出键范围会互相交叉，最后还得再归并一次；按 key 范围切则每个子任务只负责一段连续的键空间，输出天然互不相交、可直接拼成下一层的有序文件集合。代价是每个子任务都要各自打开所有与它区间相交的输入文件（即「输入是按区间裁剪过的」），但这只是多几次打开，换来的是无锁并行。

## 怎么实现的



**`CompactionJob::Run`（`compaction_job.cc`）通常经历五步**：

1. 初始化 `CompactionJobStats` 与 `SubcompactionState`；
2. 为每个子范围创建 input iterator，并注册 `TEST_SYNC_POINT`；
3. 调用 `ProcessKeyValueCompaction` 逐条处理 internal key；
4. 在 `OpenCompactionOutputFile` 中创建输出文件与 `TableBuilder`，滚动文件大小或遇到 range 边界时关闭；
5. 读取回写文件做校验（`VerifyOutputFiles`），返回 `Status` 与输出列表。

**`ProcessKeyValueCompaction`是热循环**：它创建 `CompactionIterator`，按 `SeekToFirst` / `Valid` / `Next` 迭代；每个有效 key/value 写入当前 `TableBuilder`。遇到 `ShouldStopBefore(key)`（grandparent overlap 超阈值）就结束当前 SST、打开下一个；遇到目标文件大小达到 `target_file_size` 也滚动。**切分条件同时受空间与重叠度约束**，以平衡写放大与读放大。

**`OpenCompactionOutputFile`负责文件编号与环境选项**：从 `VersionSet` 分配新 file number，创建 `WritableFileWriter`，构造 `BlockBasedTableBuilder`，把 compression、checksum、table properties collector 等 options 注入。输出文件写完后先 `Finish`，再 `Sync`/`Close`，最后把 `FileMetaData`（smallest/largest key、file size、sequence bounds）填入 subcompaction 状态。**文件元数据是后续 VersionEdit 的输入**。

**`FlushJob::Run`（`flush_job.cc`）在 flush 路径上做同样的资源协调**：先调用 `PickMemtablesToFlush` 取得要刷的 immutable 列表，创建 `FileMetaData`，然后 `WriteLevel0Table`逐条写入 L0。flush 期间仍允许新的 active memtable 接收写入，**写线程不会被磁盘 I/O 阻塞**。

**错误处理是 fail-fast**：任一 `Status` 非 OK，job 停止写当前文件，删除临时输出，返回错误；不会把部分 SST 安装进版本集合。只有 `Finish`、`Sync`、`Close` 全成功才把输出元数据交给 `VersionSet::LogAndApply`。**「先完整写文件，再原子更新 MANIFEST」确保崩溃后旧版本仍可用**。

**输出文件的元数据收集**：`OpenCompactionOutputFile` 分配 file number、创建 `WritableFileWriter`、构造 `BlockBasedTableBuilder`，并设置 `TablePropertiesCollector`。写完后把 smallest/largest key、文件大小、sequence 边界填进 `FileMetaData`——**这些正是 `VersionEdit::AddFile` 需要的字段**。

### `CompactionJob::Run` 的内部步骤

`Run()` 开头 `CompactionJobStatsReset`，构造 subcompactions：若 `compaction->max_subcompactions() > 1` 且输入满足条件，`CompactionJob` 计算本 job 的 key range（所有输入文件 smallest 的最小、largest 的最大），然后 `CalculateSubcompactionBoundaries` 按 `Compaction::GetSubcompactionBoundaries` 切出边界键，为每段构造一个 `SubcompactionState` 并把与区间相交的输入文件分配给它们。随后对每个子任务调用 `ProcessKeyValueCompaction`（单线程时直接在主线程调用，多线程时交给线程池）。每个子任务内部：`CompactionIterator` 初始化 → `SeekToFirst` → 循环 `Valid`/`Next`；每当需要滚动输出就 `FinishCompactionOutputFile` 再 `OpenCompactionOutputFile`。全部完成后 `InstallCompactionResults` 把各子任务输出合并、构造 `VersionEdit`、调任务上下文里的 `LogAndApply`。

### `CompactionIterator` 的构造参数

`CompactionIterator(input, compaction, earliest_write_conflict_snapshot, snapshot_checker, env, should_report_bottom_level_compaction_time, merge_operator, compaction_filter, ..., allow_data_in_errors, ...)`：它拿到归并后的 inner iterator、整次压缩的描述（含输出层、是否 bottommost）、最新快照序号、快照检查器、环境与合并/过滤钩子，并据此构造内部状态（`is_bottommost_level` 等）。这些参数决定它对每个键的「保留或丢弃」判断，而它本身不写文件——`ProcessKeyValueCompaction` 才把 `input->key()/value()` 交给 `TableBuilder`。

### 子任务之间怎么共享文件号与输出目录

所有输出文件号都从同一个版本集合申请，因此并发子任务不会撞号；输出目录与数据库的写路径相同，文件名就是文件号加扩展名。每个子任务打开自己的表构建器时，把同一套表选项（压缩算法、校验类型、过滤策略、块大小、索引类型、属性收集器）注入进去，所以无论是哪个子任务、哪一次压缩写出的文件，格式都完全一致。压缩任务本身不直接修改版本：它只负责写出文件并把它们的元数据收集起来，等全部子任务成功之后才由上层把这些元数据变成版本编辑；因此任何一个子任务失败，其余子任务已经写出的文件也只是孤儿，不会被版本引用。

## 一次操作里数据怎么变



### 一个输出文件的完整一生

1. `OpenCompactionOutputFile` 向 `VersionSet` 申请文件号 `N`，在输出目录创建名为 `N.sst` 的文件，包一层 `WritableFileWriter`，再按表格式构造 `BlockBasedTableBuilder`，把压缩方式、校验类型、过滤策略、表属性收集器等选项注入。此时 `output->meta.fd = FileDescriptor(N, 0, file_size=0)`，`smallest`/`largest` 为空。
2. 热循环给 `TableBuilder->Add(key, value)` 喂数据。每喂一条，构建器把它追加进当前数据块；块满就压缩、计算校验、写进文件，并把块句柄记进索引块。
3. 当 `ShouldStopBefore(key)` 为真或已写字节数达到 `target_file_size`，调用 `FinishCompactionOutputFile`：`TableBuilder->Finish()` 写出剩余数据块、过滤块、元索引、属性块与 Footer；`Sync()` 若配置要求；`Close()` 关闭文件。随后把 `TableBuilder->GetTableProperties()` 里的条目数、原始键值大小等填进 `meta`，`meta.smallest`/`largest` 用本文件第一条与最后一条内部键，`meta.fd.file_size` 用实际写出字节数，`meta` 被 `push_back` 进 `outputs`。
4. 整个 compaction 结束后，所有输入文件号放入 `edit_->DeleteFile(level, number)`，所有输出文件号放入 `edit_->AddFile(output_level, number, file_size, smallest, largest, largest_seqno, ...)`。`VersionSet::LogAndApply` 把编辑写进 MANIFEST 并安装新版本；旧文件在确认没有任何版本引用后由清理逻辑删除。

### 一个失败场景：写到一半磁盘满

假设某个子任务的第二个输出文件写到一半，底层追加返回了输入输出错误。热循环检查到状态非成功，立刻结束当前子任务的迭代，不会再尝试滚动出新文件；收尾阶段把这个尚未关闭的表构建器放弃，半成品文件被关闭并从目录里删掉，已经写完的其它输出文件也一并标记删除。整个压缩任务向上返回错误，版本集合没有任何变化：旧的输入文件仍在原来的层、仍被当前版本引用，数据库照旧可以读。这也解释了为什么版本编辑要等所有文件写完才提交——如果边写边改版本，中途失败就会留下指向残缺文件的版本。

### 刷盘完成后的变化

当一个不可变内存表被写成 L0 文件并安装之后，情况是：内存表从不可变列表中移除，此前持有它的读线程仍可以借用旧版本视图读完，引用计数归零后它的跳表与内存竞技场整体释放；版本中新增一条 L0 文件元数据，其中最大序号就是这张表里最大的那条记录的序号；那次刷盘的版本编辑同时会把这个内存表对应的日志编号记进「最小待保留日志号」，于是更早的日志文件此后就不再需要保留。写线程那边早在内存表被切换出去的时候就已经在新的活动表上继续写了，所以整个刷盘对它几乎透明。

## 边界与常见误解


1. **「subcompaction 的输出会互相重叠」——不会。** 子区间是按连续 key 范围切的，边界键只归一个区间，所以各子任务的输出键范围不相交，合并进同一层时仍保持层内有序。
2. **「flush 与 compaction 是两套写文件代码」——共用一套。** 两者都通过 `BlockBasedTableBuilder`（或其它表格式的 TableBuilder）写 SST；区别只在输入来源（MemTable 迭代器 vs 归并迭代器）与有没有经过 `CompactionIterator` 的 MVCC 过滤。
3. **「文件写完就算成功」——还要 `Finish`/`Sync`/`Close` 全成功并写进 MANIFEST。** 只有 `VersionEdit` 经 `LogAndApply` 安装后，新文件才对读可见；此前崩溃，输出文件只是孤儿，由启动清理删除。
4. **「compaction 期间写线程被阻塞」——不会（flush 同理）。** 写线程继续往 active memtable 写，compaction/flush 只读 immutable 或已有 SST，写与压缩在大部分时间里并行。
5. **「一个 compaction 只产生一个输出文件」——可以很多个。** 达到目标文件大小或祖父层重叠度过大都会滚动出新文件。
6. **「压缩失败会留下部分输出让版本引用」——不会。** 错误走 fail-fast：停止、清理半成品、返回错误，版本不变。

7. **「输出文件必须先 fsync 才能写 MANIFEST」——默认行为是每次写完就 Sync，但也可以按选项推迟。** 无论是否立即落盘，MANIFEST 的更新都在文件关闭之后；若把文件系统缓存的刷盘交给后台，崩溃时可能出现 MANIFEST 引用了尚未落盘的文件，恢复流程会把这种情况识别为文件缺失并报告。
8. **「每个子任务的输出文件号是连续的」——不保证。** 文件号由版本集合统一发放，并发子任务交错申请，所以同一次压缩的输出文件号可能是不连续的整数；文件之间的排序依据是它们的最小键，而不是文件号。

## 关键取舍


**源码事实：** `db/compaction/compaction_job.cc`定义 `CompactionJob::Run`、`ProcessKeyValueCompaction`、`OpenCompactionOutputFile`，`Run` 内通过 `ProcessKeyValueCompaction` 处理子任务并在结束时验证输出。`db/flush_job.cc` 定义 `FlushJob::Run`、`WriteLevel0Table`，`Run` 调用 `PickMemtablesToFlush` 选 immutable。

**架构推论：** 「flush 与 compaction 共用 TableBuilder」是代码复用与格式统一的关键，**不同输入阶段共享同一输出协议**。

**架构推论：** 「subcompaction 按 key range 并行」把并行度放在有序键空间上，**避免跨范围锁**。

**架构推论：** 「先写文件、后写 MANIFEST」是两阶段提交：文件是准备阶段，VersionEdit 是提交记录，**崩溃恢复只需丢弃未提交文件**。

**架构推论：** 「grandparent overlap + target size 双约束」在写放大与读放大之间做可调节折中。

**而有一处主核明显更强：「页级 checkpoint 的原子安装」。** 主核 `storage/pager.c`/`wal/recovery.c` 以页号与 LSN 做 checkpoint，`heap_compact.c` 可在页级别回滚；RocksDB compaction 输出是文件级，**单个大 SST 的失败只能整文件丢弃，无法页级增量恢复**。对 agent 工程而言，**资源产物越大，越需要可分段提交**。

对 agent 工程最直接的价值有五条。其一，**「输出产物与提交记录分离」**：先生成 artifact，再原子登记。其二，**「按 key range 并行」**：分区应保证边界有序。其三，**「双重滚动条件」**：同时考虑大小与重叠度。其四，**「失败清理临时产物」**：未提交 artifact 不可见。其五，**「进度与统计」**：后台执行要暴露可查询的子任务状态。

### 写放大、读放大、空间放大的三角

每次 compaction 都要把输入字节重写成输出字节，这就是写放大；输出文件的数量与重叠关系决定读时要碰多少文件，这是读放大；被覆盖的旧版本在压缩前一直占着磁盘，这是空间放大。目标文件大小太小 → 文件数多、读放大上升；太大 → 单次压缩的输入过宽、后续写放大上升。RocksDB 用 `target_file_size_base`（按层递推）控制文件大小，用祖父层重叠度控制输出文件边界，用 `level_compaction_dynamic_level_bytes` 等方式调整每层容量，本质上是在三者之间找一个可调的平衡点，而不是消除其中任何一个。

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

### 符号与文件对应

- `db/compaction/compaction_job.cc`：`CompactionJob` 的构造函数、`Run`、`ProcessKeyValueCompaction`、`OpenCompactionOutputFile`、`FinishCompactionOutputFile`、`ShouldStopBefore`、`InstallCompactionResults`、`SubcompactionState`。
- `db/compaction/compaction_job.h`：`CompactionJob` 与 `SubcompactionState` 的声明。
- `db/flush_job.cc`：`FlushJob::Run`、`WriteLevel0Table`、`PickMemtablesToFlush`。
- `db/version_edit.cc` / `db/version_set.cc`：`VersionEdit::AddFile`/`DeleteFile`、`VersionSet::LogAndApply`。
- `include/rocksdb/listener.h`：`CompactionJobInfo`、`CompactionJobStats`、`EventListener`。

## 参考



- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [CompactionJob 源码](https://github.com/facebook/rocksdb/blob/main/db/compaction/compaction_job.cc)
- [RocksDB Wiki: Compaction](https://github.com/facebook/rocksdb/wiki/Compaction)
- [RocksDB Wiki: Flush](https://github.com/facebook/rocksdb/wiki/Flush)

- [RocksDB Wiki：Compaction 与 Flush 的工作原理](https://github.com/facebook/rocksdb/wiki/Compaction)
- [RocksDB Wiki：Subcompaction](https://github.com/facebook/rocksdb/wiki/Compaction)
- [compaction_job.cc 源码](https://github.com/facebook/rocksdb/blob/main/db/compaction/compaction_job.cc)
- [flush_job.cc 源码](https://github.com/facebook/rocksdb/blob/main/db/flush_job.cc)

- [RocksDB Wiki：Compaction 与多线程子压缩的实现说明](https://github.com/facebook/rocksdb/wiki/Compaction)
- [compaction_job.cc 源码](https://github.com/facebook/rocksdb/blob/main/db/compaction/compaction_job.cc)
- [flush_job.cc 源码](https://github.com/facebook/rocksdb/blob/main/db/flush_job.cc)

## 与主核 / AI 的关系

RocksDB 的 compaction/flush 执行与主核 `engine/db/` 的 `storage/heap_compact.c`、`storage/pager.c` 在「**后台整理数据并把结果原子安装**」上同构。

**「SST 文件级产物 vs 页级产物」是第一种差异。** RocksDB 一个 subcompaction 产出完整 SST；主核 heap compact 以页为单位整理并通过 pager 回写。**文件级产物简单高效，页级产物更容易增量恢复**。

**「VersionEdit 提交 vs WAL LSN 提交」是第二种差异。** RocksDB 写完文件后通过 VersionEdit + MANIFEST 登记；主核先写 WAL，再在 checkpoint 更新页状态。**两者都是准备-提交两阶段，但提交日志的粒度不同**。

**「target file size + grandparent overlap vs 页面碎片率」是第三种差异。** RocksDB 用文件大小与重叠度控制输出边界；主核用页内空闲空间与碎片率决定 compact。**前者控制读放大，后者控制页利用率**。

**而有一处主核明显更强：「EXPLAIN ANALYZE 能看到后台 I/O 成本」。** 主核可把 heap compact 的页读写、锁等待纳入执行统计；RocksDB 的 CompactionJob 统计主要通过内部 properties 暴露，**用户难以在一次查询里看到「这次 compaction 为何慢」**。

对 agent 工程最直接的价值有五条。其一，**「artifact 与提交分离」**：先生成再原子登记。其二，**「按范围并行」**：分区边界要可证明。其三，**「大小与重叠双约束」**：同时控制资源放大与查询放大。其四，**「失败清理临时产物」**：未提交 artifact 不可见。其五，**「后台统计可查询」**：为慢任务提供解释路径。
