---
project: rocksdb
feature: compaction-picker
title: 压缩选层与归并迭代器
page_type: feature
schema_version: 1
refs:
  - path: db/compaction/compaction_picker.h
    symbols: [CompactionPicker, PickCompaction, LevelCompactionPicker]
  - path: db/compaction/compaction_iterator.cc
    symbols: [CompactionIterator, NextFromInput]
---

## 一句话职责

根据 LSM 层级压力挑选输入 SST，并在归并迭代中按快照、删除与 Merge 规则决定哪些版本可以输出或丢弃。

## 机制是什么

**RocksDB 的 compaction 不是一个「把文件合并」的单函数，而是「策略选择 + 语义归并」两段式机制**。`CompactionPicker` 抽象类的注释（`db/compaction/compaction_picker.h` 第 37–42 行）说得很明确：每种 compaction style 继承它实现自动压缩；`NeedsCompaction()` 为 true 时调用 `PickCompaction()` 找出需要压缩的文件与输出层。**选层与执行分离**，让 level/universal/FIFO 等策略共享同一执行器。

**`PickCompaction` 返回的是一个描述对象，不是立刻执行**：接口返回 heap-allocated `Compaction*`，其中含输入层、输出层、输入文件列表、grandparent overlap、是否 manual 等信息；若没有压缩需求返回 nullptr。**策略只决定「压哪些」，不做 I/O**。

**归并阶段由 `CompactionIterator` 负责语义过滤**。它消费一个合并后的 internal-key iterator，处理同 user key 的多个 sequence：保留快照仍可见的版本，删除已经对所有快照不可见的墓碑，调用 compaction filter，执行 merge operator，处理 range tombstone 与 blob index。**它不是简单的 k-way merge，而是「按 MVCC 语义的垃圾收集器」**。

**输入文件集合要先被规范化**：`SanitizeAndConvertCompactionInputFiles` 会把用户给出的文件编号集合修正成合法集合——不足时自动补齐必要文件，无法补齐则返回非 OK。**「用户请求可能不合法，但引擎不能直接拒绝」是 manual compaction 的现实约束**。

**输出层上限是策略的一部分**：`MaxOutputLevel()` 默认返回 `NumberLevels() - 1`，`PickCompaction` 还接受 `require_max_output_level` 参数。**「把输出压到最高层」是让数据尽快老化、减少未来写放大的手段**。

**压缩风格由子类表达**：`LevelCompactionPicker` 做分层压缩，`NullCompactionPicker` 表示不做自动压缩。策略差异集中在「怎么选文件、怎么算优先级」，而「归并时怎么处理版本」完全共享。

## 怎么实现的

**选择入口：`CompactionPicker::PickCompaction`**（头文件第 63–69 行）接收 ColumnFamily 名、可变 DB/CF options、`existing_snapshots`、`SnapshotChecker`、`VersionStorageInfo`、日志缓冲等。**快照列表作为参数传入选层器**，universal compaction 可利用快照做更精确的选择，level compaction 则通常不使用。接口的 `require_max_output_level` 允许调用方要求输出落在最高层——**策略可通过参数表达手工 compaction 的约束**。

**`CompactionIterator::NextImpl`（`compaction_iterator.cc`（第 311 行））先处理 merge 输出**：如果 `merge_out_iter_.Valid()`，先推进 merge iterator；若仍有结果且 merge order 是 `kMergeBeforeFilter`，调用 `SelectMergeOutput`；merge 输出耗尽后释放 pinned iterator，再回到 `NextFromInput()`。若没有 merge 输出，则推进底层输入 iterator，再调用 `NextFromInput`。**状态变量 `at_next_` 防止重复推进输入**，保证 merge 输出与底层输入的边界正确。

**`NextFromInput`（第 1023 行）是语义过滤核心**：循环条件要求 `!Valid() && input_.Valid() && !IsPausingManualCompaction() && !IsShuttingDown()`，每轮读取 `input_.key()/value()` 并解析 `ParseInternalKey`；解析失败立即设置 `status_` 并返回（第 1040–1047 行），绝不静默跳过损坏 key。遇到 range deletion sentinel 直接标记 `kRangeDeletion`。随后按 `cmp_->EqualWithoutTimestamp` 和 timestamp 比较判断 user key 是否变化；同 user key 的后续版本会根据 snapshot stripe、full history timestamp、deletion 规则决定是否保留。**「先解析、再按 user key 分组、最后按快照裁剪」是 LSM GC 的固定顺序**。

**选层策略与归并迭代器通过 `Compaction` 对象连接**：picker 选好 `CompactionInputFiles`，job 创建 internal iterators，iterator 输出的每条记录由 job 的 table builder 写入新 SST。**策略输出的文件集合必须满足层级不重叠与 grandparent overlap 约束，否则读放大或写放大会失控**。

**`existing_snapshots` 只在部分风格使用**：接口注释明确说「only universal compaction will query existing snapshots and pass it to aid compaction picking. And it's only passed when user-defined timestamps is not enabled」。**这是「参数存在但不总被使用」的显式契约**——reading 代码时不应假定每个 picker 都看快照。

**`CompactionIterator` 的过滤与 merge 顺序**：`InvokeFilterIfNeeded` 只在 `kTypeValue` / `kTypeBlobIndex` / `kTypeWideColumnEntity` 等值类型上调用 compaction filter，键类型为删除时跳过；merge 输出与 filter 的先后由 `CompactionFilter::MergeOrder::kMergeBeforeFilter` 决定。**「先 merge 后 filter」与「先 filter 后 merge」语义不同，所以要用枚举显式声明**。

## 关键取舍

**源码事实：** `db/compaction/compaction_picker.h`（346 行）第 28–30 行列出 `CompactionPicker`、`LevelCompactionPicker`、`NullCompactionPicker`，第 37–42 行注释规定 `NeedsCompaction()` 为 true 后调用 `PickCompaction()`，第 54–69 行接口返回 `nullptr` 表示无需压缩并接收 `existing_snapshots`/`SnapshotChecker`。`db/compaction/compaction_iterator.cc`（2457 行）第 311–381 行 `NextImpl` 处理 merge 输出与 `NextFromInput`，第 1023–1047 行 `NextFromInput` 在循环中解析 internal key，损坏时设置 status 返回，第 1055–1057 行识别 range deletion，第 1093 行起按 user key/timestamp 分组。

**架构推论：** 「picker 与 iterator 解耦」让 compaction style 可插拔，**策略变更不触碰语义正确性代码**。

**架构推论：** 「快照列表传入 picker」说明压缩选择本身也受 MVCC 影响，**调度策略不是纯文件大小函数**。

**架构推论：** 「损坏 key 立即失败」体现数据完整性优先，**后台 GC 也不能吞掉错误**。

**架构推论：** 「merge 输出单独的 pinned iterator」避免 merge operator 产生的多条输出与输入推进互相干扰，**复杂语义需要显式状态机**。

**而有一处主核明显更强：「VACUUM/压缩进度可观测」。** 主核 `txn/vacuum.c` 与 `storage/heap_compact.c` 能按表/页统计清理进度，查询层可通过 `EXPLAIN ANALYZE` 看到扫描与回写成本；RocksDB 的 picker/iterator 统计主要进入内部 `CompactionIterationStats`，**缺少用户可查询的「哪些 key 因哪个 snapshot 被保留」视图**。

对 agent 工程最直接的价值有五条。其一，**「策略与执行分离」**：调度器只选资源，执行器只做动作。其二，**「快照约束显式传参」**：GC 不能隐藏全局状态。其三，**「损坏即失败」**：后台清理不吞错误。其四，**「复杂语义用状态机」**：merge/filter/skip 互相作用时显式建模。其五，**「GC 进度可查询」**：清理任务要能解释保留与删除原因。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `db/compaction/compaction_picker.h` | `CompactionPicker` | 压缩选择抽象基类 |
| `db/compaction/compaction_picker.h` | `PickCompaction` | 选择输入文件与输出层 |
| `db/compaction/compaction_picker.h` | `LevelCompactionPicker` | 分层压缩策略 |
| `db/compaction/compaction_iterator.cc` | `CompactionIterator` | MVCC 语义归并迭代器 |
| `db/compaction/compaction_iterator.cc` | `NextFromInput` | 版本裁剪与损坏处理 |

## 参考

- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [CompactionPicker 源码](https://github.com/facebook/rocksdb/blob/main/db/compaction/compaction_picker.h)
- [RocksDB Wiki: Compaction](https://github.com/facebook/rocksdb/wiki/Compaction)
- [RocksDB Wiki: Leveled Compaction](https://github.com/facebook/rocksdb/wiki/Leveled-Compaction)

## 与主核 / AI 的关系

RocksDB 的压缩机制与主核（多模态数据库内核 `engine/db/`）的 `txn/vacuum.c` + `storage/heap_compact.c` 在「**如何回收无效版本并控制空间放大**」这个问题上给出两种答案。

**「LSM 分层压缩 vs B+ 树页内清理」是根本差异。** RocksDB 用 `CompactionPicker` 选多层 SST 归并到下一层，重写整个文件；主核的 `heap_compact.c` 在页内整理元组、`freelist.c` 回收空闲空间，不需要重写整棵树。**前者把随机更新变成顺序重写，后者保留原地更新能力**。

**「CompactionIterator 的快照裁剪 vs MVCC 的 xmin/xmax」是第二种差异。** RocksDB 用 sequence stripe 与传入的 `existing_snapshots` 判断版本是否可回收；主核的 `txn/mvcc.c` 用 xid 边界与版本链判断可见性。**RocksDB 的裁剪发生在压缩热路径，主核的可见性判断发生在每次读取**。

**「merge operator vs 主核的增量更新」是第三种差异。** RocksDB 在归并时执行 merge operator 合并多条更新；主核倾向于更新堆元组或 TOAST 大字段，不在 GC 时执行用户逻辑——**前者把计算推迟到压缩，后者把计算放在写入时**。

**「range tombstone vs 主核的索引删除」是第四种差异。** RocksDB 用专门的 `range_del_table_` 与 sentinel key 在压缩时清理范围删除；主核在 `index/btree.c` 删除键时直接调整页内槽位——**前者是延迟清理，后者是即时清理**。

**而有一处主核明显更强：「清理可解释与可查询」。** 主核有 `EXPLAIN ANALYZE` 与 `pg_stat`-风格的活动视图，能回答「VACUUM 扫了多少页、回收了多少元组」；RocksDB 的压缩统计是内部计数器，**没有用户可查询的「哪个快照导致哪个版本被保留」视图**。

对 agent 工程最直接的价值有五条。其一，**「策略与执行分离」**：调度器选资源、执行器做动作。其二，**「快照约束显式传参」**：GC 不能隐藏全局状态。其三，**「损坏即失败」**：后台清理不吞错误。其四，**「复杂语义用状态机」**：merge/filter/skip 显式建模。其五，**「GC 进度可查询」**：清理任务能解释保留与删除原因。
