---
project: rocksdb
feature: compaction-picker
title: 压缩选层与归并迭代器
page_type: feature
schema_version: 2
refs:
  - path: db/compaction/compaction_picker.h
    symbols: [CompactionPicker, PickCompaction, LevelCompactionPicker]
  - path: db/compaction/compaction_iterator.cc
    symbols: [CompactionIterator, NextFromInput]
---

<figure class="wiki-viz" data-viz="rocksdb-c01-compaction-picker" data-kind="flow-chart" data-title="压缩选层与归并迭代器：picker 选文件、CompactionIterator 做 MVCC 过滤"></figure>

## 一句话职责


根据 LSM 层级压力挑选输入 SST，并在归并迭代中按快照、删除与 Merge 规则决定哪些版本可以输出或丢弃。

把「该压哪些文件、从哪层压到哪层」交给可替换的策略对象 CompactionPicker（level / universal / FIFO），产出 Compaction 描述对象；再让 CompactionIterator 按 MVCC 语义处理归并后的版本流——保留快照可见版本、丢弃多余旧值与可删墓碑、合并 Merge 操作数。

## 先讲个场景


你的 RocksDB 里同一个键 `user:7` 被改了 50 次，每次都带着新的序号写进 memtable，刷盘后在 L0 生成好几个 SST。L0 文件一多，读一次点查就要在每一层、每个文件里各找一遍，读放大变得不可接受。后台必须做 compaction：把多个互相重叠的文件合并、丢掉已被覆盖的旧版本和不再需要的墓碑，再按新的层级写出更少、更有序的文件。

这件事由两个角色分工完成。**picker** 回答「现在该压哪些文件、从哪层压到哪层」——它是一个纯策略对象，返回 `Compaction*` 描述而不做任何 I/O；**CompactionJob 加 CompactionIterator** 回答「压的时候哪些版本该留、哪些该丢、合并值怎么算、墓碑何时能删」——它是一个按快照可见性工作的垃圾收集器。理解这个分工，才能明白为什么 level / universal / FIFO 三种压缩风格能共用同一个执行器，而语义正确性只写在一处。

一个更具体的情形：L0 里现在有 12 个 SST，读放大已经明显。分数计算会把 L0 的 12 除以触发阈值，得到大于一的分数，所以 picker 首先考虑 L0。它从 L0 的文件里挑出键范围重叠的一组，再去 L1 里找所有与这组范围相交的文件；这些文件一起构成这次压缩的输入。执行器把输入做 k 路归并，按 internal key 排好，然后迭代器逐条判断：这个版本还有谁看得到？下面更深层还有没有同类的旧值？它是墓碑吗、覆盖范围是什么？留下来的版本交给表构建器写出新的 L1 文件，然后通过版本编辑一次性替换旧的 L0 与 L1 文件。

## 数据结构长什么样


### `Compaction` 描述对象

`Compaction`（`db/compaction/compaction.h`）是 picker 的输出、job 的输入。它的关键字段：

| 字段 | 含义 |
|---|---|
| `start_level_` / `output_level_` | 输入来自哪一层、输出写到哪一层 |
| `inputs_[0]`、`inputs_[1]` | 输入文件集合。level 压缩时 `inputs_[0]` 是起始层文件（可多个），`inputs_[1]` 是输出层与之重叠的文件；universal/FIFO 时按各自风格解释 |
| `edit_` | 一个 `VersionEdit`，记录本次压缩输入文件删除、输出文件新增，用于事后安装新版本 |
| `grandparents_` | 输出层再下一层的重叠文件列表，用于限制输出文件边界（`ShouldStopBefore`） |
| `max_output_file_size_` | 单个输出文件的目标大小（`target_file_size_base` 与层系数） |
| `manual_compaction_` | 是否由 `CompactRange`/`CompactFiles` 手动触发 |
| `is_trivial_move_` | 是否只在层间挪动文件而不重写数据 |
| `compaction_reason_` | 压缩原因枚举（kLevelMaxLevelSize、kManualCompaction 等），供统计 |

### picker 家族的继承关系

`CompactionPicker` 是抽象基类（`compaction_picker.h`），定义 `NeedsCompaction()`、`PickCompaction()`、`MaxOutputLevel()` 等虚函数；子类 `LevelCompactionPicker`（`compaction_picker_level.cc`）、`UniversalCompactionPicker`（`compaction_picker_universal.cc`）、`FIFOCompactionPicker`（`compaction_picker_fifo.cc`）、`NullCompactionPicker`。每个 `ColumnFamilyData` 持有一个按 `compaction_style` 选出的 picker 实例。

### `CompactionIterator` 的成员

`CompactionIterator` 继承自 `InternalIterator`，被 `CompactionJob` 构造。它包着一个 `MergingIterator* input_`（多个子迭代器按 internal key 归并）、一个 `Compaction* compaction_`、`CompactionFilter* filter_`、`MergeOperator* merge_operator_`、`SequenceNumber snapshot_`（可能是一个快照序列的检查器 `SnapshotChecker* snapshots_`）、`const bool is_bottommost_level_`、`CompactionFilter::Context filter_context_`、当前 user key 的状态（`has_current_user_key_`、`current_user_key_`、`current_user_key_sequence_` 等）。它还有 `merge_out_iter_` 与 `at_next_` 两个与 merge 边界有关的状态。

### 文件与层在内存里的样子

每一层在版本对象里是一组按最小键排序的文件元数据，每个元数据有文件号、最小与最大 internal key、文件大小、是否正在压缩这些字段。层与层之间还额外记着两件事：这一层当前的分数以及它是否已被标记为需要压缩；一个「压缩游标」记录上一次从这一层的哪里开始挑文件，使下一次挑选轮转到别处，不至于总是压同一个热点范围。对于分层风格，还要为每一层准备一个目标字节数，它由基础值乘上逐层的倍数递推得到；这就是判断某一层是否「太大」的尺子。

### 策略对象怎么拿到这些信息

选层器不自己持有版本状态，而是在每次需要判断时由列簇数据把当前版本存储信息、数据库与列簇的可变选项、快照检查器一并传进来。这也是为什么同一个选层器实例能服务同一个列簇的许多次压缩：它只需记住自己的游标就可以，其余都是每次从当前状态重新读的。正因为如此，快照信息可以作为参数进入选层——通用风格会利用快照避免把一个大 run 拆开时切在快照需要保留的范围中间，而分层风格通常不看它。

## 机制是什么


**RocksDB 的 compaction 不是一个「把文件合并」的单函数，而是「策略选择 + 语义归并」两段式机制**。`CompactionPicker` 抽象类的注释（`db/compaction/compaction_picker.h`）说得很明确：每种 compaction style 继承它实现自动压缩；`NeedsCompaction()` 为 true 时调用 `PickCompaction()` 找出需要压缩的文件与输出层。**选层与执行分离**，让 level/universal/FIFO 等策略共享同一执行器。

**`PickCompaction` 返回的是一个描述对象，不是立刻执行**：接口返回 heap-allocated `Compaction*`，其中含输入层、输出层、输入文件列表、grandparent overlap、是否 manual 等信息；若没有压缩需求返回 nullptr。**策略只决定「压哪些」，不做 I/O**。

**归并阶段由 `CompactionIterator` 负责语义过滤**。它消费一个合并后的 internal-key iterator，处理同 user key 的多个 sequence：保留快照仍可见的版本，删除已经对所有快照不可见的墓碑，调用 compaction filter，执行 merge operator，处理 range tombstone 与 blob index。**它不是简单的 k-way merge，而是「按 MVCC 语义的垃圾收集器」**。

**输入文件集合要先被规范化**：`SanitizeAndConvertCompactionInputFiles` 会把用户给出的文件编号集合修正成合法集合——不足时自动补齐必要文件，无法补齐则返回非 OK。**「用户请求可能不合法，但引擎不能直接拒绝」是 manual compaction 的现实约束**。

**输出层上限是策略的一部分**：`MaxOutputLevel()` 默认返回 `NumberLevels() - 1`，`PickCompaction` 还接受 `require_max_output_level` 参数。**「把输出压到最高层」是让数据尽快老化、减少未来写放大的手段**。

**压缩风格由子类表达**：`LevelCompactionPicker` 做分层压缩，`NullCompactionPicker` 表示不做自动压缩。策略差异集中在「怎么选文件、怎么算优先级」，而「归并时怎么处理版本」完全共享。

### 为什么「选文件」与「处理版本」要分成两个对象

选文件依赖的是层级规模、文件重叠关系、快照集合与压缩风格——是策略问题，且是可替换的（level/universal/FIFO）；处理版本依赖的是 MVCC 语义——同一个 user key 的多个序号哪个还能被谁看到——是正确性问题，且必须对所有风格一致。把两者放进同一个函数，任何一种风格都要重新实现语义过滤且极易写错；分开之后，`CompactionIterator` 只面对一条已按 internal key 有序的流，而 picker 只面对文件元数据，两者都不需要知道对方内部怎么工作。

## 怎么实现的


**选择入口：`CompactionPicker::PickCompaction`**（头文件）接收 ColumnFamily 名、可变 DB/CF options、`existing_snapshots`、`SnapshotChecker`、`VersionStorageInfo`、日志缓冲等。**快照列表作为参数传入选层器**，universal compaction 可利用快照做更精确的选择，level compaction 则通常不使用。接口的 `require_max_output_level` 允许调用方要求输出落在最高层——**策略可通过参数表达手工 compaction 的约束**。

**`CompactionIterator::NextImpl`（`compaction_iterator.cc`）先处理 merge 输出**：如果 `merge_out_iter_.Valid()`，先推进 merge iterator；若仍有结果且 merge order 是 `kMergeBeforeFilter`，调用 `SelectMergeOutput`；merge 输出耗尽后释放 pinned iterator，再回到 `NextFromInput()`。若没有 merge 输出，则推进底层输入 iterator，再调用 `NextFromInput`。**状态变量 `at_next_` 防止重复推进输入**，保证 merge 输出与底层输入的边界正确。

**`NextFromInput`是语义过滤核心**：循环条件要求 `!Valid() && input_.Valid() && !IsPausingManualCompaction() && !IsShuttingDown()`，每轮读取 `input_.key()/value()` 并解析 `ParseInternalKey`；解析失败立即设置 `status_` 并返回，绝不静默跳过损坏 key。遇到 range deletion sentinel 直接标记 `kRangeDeletion`。随后按 `cmp_->EqualWithoutTimestamp` 和 timestamp 比较判断 user key 是否变化；同 user key 的后续版本会根据 snapshot stripe、full history timestamp、deletion 规则决定是否保留。**「先解析、再按 user key 分组、最后按快照裁剪」是 LSM GC 的固定顺序**。

**选层策略与归并迭代器通过 `Compaction` 对象连接**：picker 选好 `CompactionInputFiles`，job 创建 internal iterators，iterator 输出的每条记录由 job 的 table builder 写入新 SST。**策略输出的文件集合必须满足层级不重叠与 grandparent overlap 约束，否则读放大或写放大会失控**。

**`existing_snapshots` 只在部分风格使用**：接口注释明确说「only universal compaction will query existing snapshots and pass it to aid compaction picking. And it's only passed when user-defined timestamps is not enabled」。**这是「参数存在但不总被使用」的显式契约**——reading 代码时不应假定每个 picker 都看快照。

**`CompactionIterator` 的过滤与 merge 顺序**：`InvokeFilterIfNeeded` 只在 `kTypeValue` / `kTypeBlobIndex` / `kTypeWideColumnEntity` 等值类型上调用 compaction filter，键类型为删除时跳过；merge 输出与 filter 的先后由 `CompactionFilter::MergeOrder::kMergeBeforeFilter` 决定。**「先 merge 后 filter」与「先 filter 后 merge」语义不同，所以要用枚举显式声明**。

### 选层的分数计算

`VersionStorageInfo::ComputeCompactionScore` 为每一层算一个 `compaction_score_` 与 `compaction_level_`：L0 的分数是文件数除以 `level0_file_num_compaction_trigger`；L1 及以上的分数是该层总字节除以 `MaxBytesForLevel(level)`（由 `max_bytes_for_level_base` 与 `max_bytes_for_level_multiplier` 递推）。`LevelCompactionPicker::NeedsCompaction` 检查所有列簇中是否有分数 ≥ 1 的层，或存在 `files_marked_for_compaction`；`PickCompaction` 则取分数最高的层作为 `start_level`，扫描该层文件找出被标记需要压缩的候选，再按 key 范围找出输出层（`start_level + 1`）所有重叠文件。若该层文件太多且没有显式标记，它会按游标 `compact_cursor_` 轮转选取一个文件，避免总是压同一个热点。

### 输出层文件选取与 trivial move

`LevelCompactionBuilder::SetupOtherL01Files` / `SetupOtherL1PlusFiles` 负责找输出层重叠文件：对 L0 输入，取每个 L0 文件的最小最大键在 L1 里找所有相交文件；对 L1+ 输入，取起始文件的最小键，在下一层找覆盖它的文件集合。若输入文件与输出层无重叠、且输出层尚未有文件落在这个键范围（或允许 trivial move），构建器直接标记 `is_trivial_move_`。此外 `atomic compaction unit`（同一层内文件之间键范围互相重叠的连通分量）会保证选中的文件集合是整组一起的，不会拆开相互重叠的同层文件。

## 一次操作里数据怎么变


### 一个键的 50 个版本在归并输出里如何收敛

设 `user:7` 有 50 个版本（序号 100..149，均为 `kTypeValue`），最近一次是删除墓碑（序号 150，`kTypeDeletion`），另有一个活跃快照 seq=149。归并迭代器按 internal key 排序后吐出的顺序是：seq=150 的墓碑、seq=149 的旧值、seq=148 … 100。

`CompactionIterator::NextFromInput` 逐条读入并做如下判断：

1. seq=150 的墓碑：`snapshots_` 表明存在快照 149 看不到这个墓碑（快照 149 下键仍存在），因此墓碑**必须保留**——否则快照 149 会误认为键从未存在（或掉到更早的层看到更旧的值）。
2. seq=149 的值：它是该 user key 在输出里「对快照最友好」的第一个版本，**保留**。
3. seq=148..101 的值：它们既比快照 149 旧、上面又已有更新的版本，**丢弃**。
4. seq=100：它是否可丢取决于**更底层是否还有同 key**——若 `is_bottommost_level_` 为真且没有更低层，可以丢；否则要保留，因为删除这个版本可能会让下面更深层的老值「复活」。

最终这次 compaction 输出里 `user:7` 只剩两条：墓碑（150）与值（149）。等快照 149 被释放、且将来这项数据被压到最底层时，墓碑才会在另一次 compaction 里被顺势丢掉。

### 一个 Merge 操作数的变化

`user:7` 有两个 merge 操作数（seq=200 加 `"+1"`，seq=201 加 `"+2"`）与一个底值 `"10"`。归并序列是 seq=201、200、底值。当 `merge_operator_` 存在且没有未决定是否保留的快照落在中间时，`CompactionIterator` 会把两个操作数与底值一起交给 `MergeOperator::FullMerge`，算出 `"13"`，并作为一条 `kTypeValue`（序号取合并后最旧或最新的合法序号）写出，其余操作数丢弃。若中途存在快照，合并只能在快照之后的那些操作数上进行，快照之前的操作数保持原样以维持它当时看到的叠加结果。

### 输出文件怎样切分

执行器把归并后保留下来的内键流逐条交给表构建器。每写一条，就检查两个条件：当前输出文件的大小是否达到目标文件大小；以及这个键是否已经进入与祖父层重叠过多的范围。只要任一条件满足，就结束当前输出文件、开始下一个。于是同一个输入范围可能写成多个输出文件，每个文件内部的键有序、文件之间按最小键排序，方便以后按范围二分找到只需要读的那几个文件。写完以后，所有这些输出文件的新增与全部输入文件的删除会一起打包成一次版本编辑，在安装新版本时原子生效。

## 边界与常见误解

1. **「compaction 会把所有旧版本都删掉」——不是。** 只要还有快照需要看到某个版本，或更底层还存有同 key 的旧值，该版本就不会被丢。丢弃的充分条件三者同时成立：无快照可见、不是底层存在的唯一版本、未被范围墓碑保护。
2. **「墓碑一压就删」——不能。** 墓碑只有被压到最底层（确认下面没有更旧值）且对任何快照都不可见时才能删；提前删会让旧值「复活」。
3. **「picker 会直接改写文件」——不会。** picker 只产出 `Compaction*` 描述对象，实际 I/O 由 `CompactionJob` 在其线程池任务里执行。
4. **「层级压缩总是把所有输入文件重写一遍」——不一定。** 当输入文件恰好只落在输出层范围内且与输出层无重叠时，picker 可以设置 `is_trivial_move_`，只做 MANIFEST 级别的移动，不重写数据。
5. **「L0 的压缩分数按字节数算」——按文件个数。** L0 文件之间键范围互相重叠，读放大的直接来源是文件数，所以 L0 的触发条件是文件数量。
6. **「手动指定压缩输出到哪层都会照做」——会先被规范化。** `SanitizeAndConvertCompactionInputFiles` 会补齐必要文件、调整到合法层级；无法补齐时返回错误而不是产生非法的压缩任务。

## 关键取舍


**源码事实：** `db/compaction/compaction_picker.h`列出 `CompactionPicker`、`LevelCompactionPicker`、`NullCompactionPicker`，注释规定 `NeedsCompaction()` 为 true 后调用 `PickCompaction()`，接口返回 `nullptr` 表示无需压缩并接收 `existing_snapshots`/`SnapshotChecker`。`db/compaction/compaction_iterator.cc` `NextImpl` 处理 merge 输出与 `NextFromInput`， `NextFromInput` 在循环中解析 internal key，损坏时设置 status 返回，识别 range deletion，起按 user key/timestamp 分组。

**架构推论：** 「picker 与 iterator 解耦」让 compaction style 可插拔，**策略变更不触碰语义正确性代码**。

**架构推论：** 「快照列表传入 picker」说明压缩选择本身也受 MVCC 影响，**调度策略不是纯文件大小函数**。

**架构推论：** 「损坏 key 立即失败」体现数据完整性优先，**后台 GC 也不能吞掉错误**。

**架构推论：** 「merge 输出单独的 pinned iterator」避免 merge operator 产生的多条输出与输入推进互相干扰，**复杂语义需要显式状态机**。

**而有一处主核明显更强：「VACUUM/压缩进度可观测」。** 主核 `txn/vacuum.c` 与 `storage/heap_compact.c` 能按表/页统计清理进度，查询层可通过 `EXPLAIN ANALYZE` 看到扫描与回写成本；RocksDB 的 picker/iterator 统计主要进入内部 `CompactionIterationStats`，**缺少用户可查询的「哪些 key 因哪个 snapshot 被保留」视图**。

对 agent 工程最直接的价值有五条。其一，**「策略与执行分离」**：调度器只选资源，执行器只做动作。其二，**「快照约束显式传参」**：GC 不能隐藏全局状态。其三，**「损坏即失败」**：后台清理不吞错误。其四，**「复杂语义用状态机」**：merge/filter/skip 互相作用时显式建模。其五，**「GC 进度可查询」**：清理任务要能解释保留与删除原因。

### 分层 vs 通用：写放大与空间放大的交换

分层压缩把每层的规模限制在 `MaxBytesForLevel`，因此读放大被控制在「层数 × 层内查找成本」，空间放大也很小；代价是每字节数据在逐层下移时会被反复重写，写放大约为层数乘以一个系数。通用压缩只在空间放大超过阈值时才合并相邻的若干个 sorted run，写放大接近一，但读放大随 run 数量线性增长、空间放大也可能到两倍以上。picker 把这两种完全不同的取舍做成了可替换的策略；而无论选哪一个，归并时的 MVCC 规则不变。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `db/compaction/compaction_picker.h` | `CompactionPicker` | 压缩选择抽象基类 |
| `db/compaction/compaction_picker.h` | `PickCompaction` | 选择输入文件与输出层 |
| `db/compaction/compaction_picker.h` | `LevelCompactionPicker` | 分层压缩策略 |
| `db/compaction/compaction_iterator.cc` | `CompactionIterator` | MVCC 语义归并迭代器 |
| `db/compaction/compaction_iterator.cc` | `NextFromInput` | 版本裁剪与损坏处理 |

### 符号与文件对应

- `db/compaction/compaction_picker.h`：`CompactionPicker` 抽象基类（`PickCompaction`、`NeedsCompaction`、`MaxOutputLevel`、`SanitizeAndConvertCompactionInputFiles` 的声明）。
- `db/compaction/compaction_picker.cc`：公共实现——输入规范化、`Compaction*` 的构造与填充、文件范围计算。
- `db/compaction/compaction_picker_level.cc`：`LevelCompactionPicker` 与 `LevelCompactionBuilder` 的分层选层逻辑。
- `db/compaction/compaction_picker_universal.cc`、`db/compaction/compaction_picker_fifo.cc`：另外两种风格。
- `db/compaction/compaction_iterator.cc`：`CompactionIterator::NextImpl`、`NextFromInput`、`SelectMergeOutput` 与墓碑/版本丢弃判断。
- `db/compaction/compaction.h`：`Compaction` 描述对象与 `CompactionReason` 枚举。

## 参考



- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [CompactionPicker 源码](https://github.com/facebook/rocksdb/blob/main/db/compaction/compaction_picker.h)
- [RocksDB Wiki: Compaction](https://github.com/facebook/rocksdb/wiki/Compaction)
- [RocksDB Wiki: Leveled Compaction](https://github.com/facebook/rocksdb/wiki/Leveled-Compaction)

- [RocksDB Wiki：Compaction 综述](https://github.com/facebook/rocksdb/wiki/Compaction)
- [RocksDB Wiki：Leveled Compaction 与 Universal Compaction](https://github.com/facebook/rocksdb/wiki/Compaction)
- [compaction_picker.h 源码](https://github.com/facebook/rocksdb/blob/main/db/compaction/compaction_picker.h)
- [compaction_iterator.cc 源码](https://github.com/facebook/rocksdb/blob/main/db/compaction/compaction_iterator.cc)

- [RocksDB Wiki：Compaction 三种风格与选层策略](https://github.com/facebook/rocksdb/wiki/Compaction)
- [compaction_picker.h 源码](https://github.com/facebook/rocksdb/blob/main/db/compaction/compaction_picker.h)
- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)

## 与主核 / AI 的关系

RocksDB 的压缩机制与主核（多模态数据库内核 `engine/db/`）的 `txn/vacuum.c` + `storage/heap_compact.c` 在「**如何回收无效版本并控制空间放大**」这个问题上给出两种答案。

**「LSM 分层压缩 vs B+ 树页内清理」是根本差异。** RocksDB 用 `CompactionPicker` 选多层 SST 归并到下一层，重写整个文件；主核的 `heap_compact.c` 在页内整理元组、`freelist.c` 回收空闲空间，不需要重写整棵树。**前者把随机更新变成顺序重写，后者保留原地更新能力**。

**「CompactionIterator 的快照裁剪 vs MVCC 的 xmin/xmax」是第二种差异。** RocksDB 用 sequence stripe 与传入的 `existing_snapshots` 判断版本是否可回收；主核的 `txn/mvcc.c` 用 xid 边界与版本链判断可见性。**RocksDB 的裁剪发生在压缩热路径，主核的可见性判断发生在每次读取**。

**「merge operator vs 主核的增量更新」是第三种差异。** RocksDB 在归并时执行 merge operator 合并多条更新；主核倾向于更新堆元组或 TOAST 大字段，不在 GC 时执行用户逻辑——**前者把计算推迟到压缩，后者把计算放在写入时**。

**「range tombstone vs 主核的索引删除」是第四种差异。** RocksDB 用专门的 `range_del_table_` 与 sentinel key 在压缩时清理范围删除；主核在 `index/btree.c` 删除键时直接调整页内槽位——**前者是延迟清理，后者是即时清理**。

**而有一处主核明显更强：「清理可解释与可查询」。** 主核有 `EXPLAIN ANALYZE` 与 `pg_stat`-风格的活动视图，能回答「VACUUM 扫了多少页、回收了多少元组」；RocksDB 的压缩统计是内部计数器，**没有用户可查询的「哪个快照导致哪个版本被保留」视图**。

对 agent 工程最直接的价值有五条。其一，**「策略与执行分离」**：调度器选资源、执行器做动作。其二，**「快照约束显式传参」**：GC 不能隐藏全局状态。其三，**「损坏即失败」**：后台清理不吞错误。其四，**「复杂语义用状态机」**：merge/filter/skip 显式建模。其五，**「GC 进度可查询」**：清理任务能解释保留与删除原因。
