---
project: milvus
feature: memory-planner-batching
title: 索引构建的内存与分片策略 MemoryPlanner
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/segcore/memory_planner.h
    symbols: [RowGroupBlock, RowGroupSplitStrategy, ParallelDegreeSplitStrategy, LoadWithStrategy, kDefaultFieldDataLoadBatchTargetBytes, kDefaultFieldDataReadWindowBytes, FieldDataLoadBatchSplitTargetBytes, FieldDataReadWindowBytes, CellSpec, CellLoadBatch, PlanCellLoadBatches, LoadCellBatchesAsync, BatchReaderFactory, CellFinalizeFunc]
  - path: internal/core/src/segcore/memory_planner.cpp
    symbols: [PositiveBytes, FieldDataLoadBatchSplitTargetBytes, CellLoadingOverheadBytes, BatchReaderMemoryLimit, LoadWithStrategy, PlanCellLoadBatches, LoadCellBatchesAsync, SaturatingAdd]
  - path: internal/core/src/segcore/MemoryPlannerTest.cpp
    symbols: [MemoryBasedSplit, LoadingOverheadBasedSplitKeepsReaderMemoryLimit, SingleCellExceedsLimit, UnevenCellSizes, FileBoundarySplit, ContiguityBreak, ReaderMemoryLimitUsesReadWindowFloor]
  - path: internal/core/src/segcore/SegmentGrowingImpl.cpp
    symbols: [PlanCellLoadBatches, FieldDataLoadBatchSplitTargetBytes, CellSpec, LoadAdmissionController, consume_cell]
  - path: internal/core/src/segcore/storagev2translator/GroupChunkTranslator.cpp
    symbols: [LoadCellBatchesAsync, FieldDataLoadBatchSplitTargetBytes]
---

# 索引构建的内存与分片策略 MemoryPlanner

## 先讲个场景

给一个上亿行的段建索引或把它加载进查询节点，第一步都是把字段数据从对象存储读进内存。这些字段数据不是一整块，而是被切成很多行组（row group）或单元（cell）散在 Parquet 文件里。如果一次性把所有行组读进来，几十 GB 的输入加中间 Arrow 缓冲会直接把进程内存打爆；如果一行组一个任务地读，又会因为任务太碎、I/O 次数太多而慢得无法接受。真正需要的是一个" planner"：在读取之前，根据当前可用内存预算，把行组或单元切成若干批次（batch），每批的大小正好卡在预算内，既能并行推进又不会 OOM。

Milvus 把这件事收在 `internal/core/src/segcore/memory_planner.h/.cpp` 里。它提供两套互补的规划：一套是 `LoadWithStrategy` 配 `RowGroupSplitStrategy`，按并行度把行组切成连续块；另一套是 `PlanCellLoadBatches` 配 `LoadCellBatchesAsync`，按内存上限把单元切成批次，并在真正读取前向 `LoadAdmissionController` 申请预算租约。两者共用"按预算切分、按批推进"的核心思路——分片数由内存而不是行数决定，这正是这一页要讲清楚的东西。

先厘清边界：选题里写"建大索引前规划内存分片避免 OOM"，而源码里这套 planner 的实际职责是**加载字段数据时的内存分片**，服务对象是 sealed 段加载与 growing 段恢复，不是索引训练本身。索引构建会话（`BuildSession`）另有自己的读取路径，但两者共享同一个"按内存预算分批处理"的哲学。本页严格按源码写，不把 planner 说成它并不承担的"索引训练规划器"。

<figure class="wiki-viz" data-viz="milvus-memplan-batch-fork" data-kind="flow-chart" data-title="按剩余内存决定切批大小的计算分支"></figure>

## 一句话职责

`PlanCellLoadBatches` 把一列单元按 `(file_idx, local_rg_offset)` 排序后，用 `memory_limit` 作为加载期开销的切分目标，把相邻单元聚成一个个 `CellLoadBatch`；`LoadCellBatchesAsync` 再为每个批次申请内存租约、按批读取并在完成后释放，从而用内存上限而不是行数决定分片数。

## 机制是什么

### 两套规划接口，一个比并行度，一个比内存

`memory_planner.h` 先定义 `RowGroupBlock`（`offset` 起始行组、`count` 块内行组数）与抽象策略 `RowGroupSplitStrategy::split`。`ParallelDegreeSplitStrategy` 按并行度切分：把输入行组排序后算出 `avg_block_size = ceil(n / parallel_degree)`，再按连续区间切块。`MemoryPlannerTest.cpp` 的 `Basic` 用例把 0..9 十个行组按并行度 3 切，得到 `{0,4}`、`{4,4}`、`{8,2}` 三块。这是"按并行度"的分片：块数最多等于并行度，与内存无关。

另一套接口是 `CellSpec` / `CellLoadBatch` / `PlanCellLoadBatches`。`CellSpec` 描述一个单元在哪个文件、从哪个行组开始、几个行组、最终内存 `memory_size` 与加载期额外开销 `loading_overhead_size`。`PlanCellLoadBatches` 用 `memory_limit` 作切分目标——这才是"按内存"的分片，块数由累计开销决定。两套接口共存在同一头文件里，服务于不同阶段：前者用于 growing 段恢复时按并行度读 insert 文件，后者用于 sealed 加载与同步恢复时按内存预算读单元。

### 切分目标受 admission 预算约束

`FieldDataLoadBatchSplitTargetBytes()` 先取 `FieldDataLoadBatchTargetBytes()`（默认值 `kDefaultFieldDataLoadBatchTargetBytes = DEFAULT_FIELD_MAX_MEMORY_LIMIT / 4`），再读 `LoadAdmissionController::GetInstance().CapacityBytes()`。若预算容量为 0 就直接用目标值；否则取 `min(target, budget_capacity)`，且至少为 1。`MemoryPlannerTest.cpp` 的两个用例验证了这一点：容量是目标 4 倍时仍用目标值，容量设成 8 MB 时就降到 8 MB。这条"取两者较小值"的规则让切批粒度随全局内存预算自动收紧——机器内存紧张时批次变小，批数变多，但单批峰值不会超预算。

### 排序与连续段聚合是切批的前提

`PlanCellLoadBatches` 第一件事是把 `cell_specs` 按 `(file_idx, local_rg_offset)` 排序，这样同一文件里相邻行组的单元排在一起，可以合并成一次连续读取。然后逐个单元累加：若 `spec.file_idx` 变了、`local_rg_offset` 不连续了，或累计加载开销超限（`batch_full`），就结束当前批次、开启新批次。这里的 `batch_full` 判定写得很细：当前批开销已经超过上限，或者新单元的开销大于"上限减去当前开销"，都算满。用差值而不是简单相加，可以避免溢出，也能正确处理"当前批已超限"的边界。

### 单单元超限不拆，独占一批

`CellLoadingOverheadBytes` 取 `loading_overhead_size`（大于 0 时）否则退回 `memory_size`，并断言它为正。`SingleCellExceedsLimit` 用例给一个 256 MB 的单元配 128 MB 上限，期望得到 1 批——因为单元是最小单位，不能拆开。相比之下 `MemoryBasedSplit` 用例给 10 个 64 MB 单元配 128 MB 上限，得到 5 批，每批 2 个。这两个用例一起说明策略：能合并就合并到预算边缘，单元本身超限就让它独占一批由读取器自己处理，而不是伪造一个拆开的单元。

### 读取窗口有下限，防止reader频繁空转

`BatchReaderMemoryLimit` 取 `min(batch_loaded_memory_bytes, memory_limit)` 与 `FieldDataReadWindowBytes()` 的较大值。`FieldDataReadWindowBytes()` 默认 `kDefaultFieldDataReadWindowBytes = DEFAULT_INDEX_FILE_SLICE_SIZE`，可用 `PositiveBytes` 保证为正。`ReaderMemoryLimitUsesReadWindowFloor` 用例给一个 1 字节的单元配 1 字节上限，期望读取器的窗口恰好是 `FieldDataReadWindowBytes()`——也就是说，预算再紧也不会让读取窗口小于一个切片，避免为一点点数据反复建 reader。这个下限是"内存要省，但不能省到 I/O 失效"的工程取舍。

<figure class="wiki-viz" data-viz="milvus-memplan-space" data-kind="space-scale" data-title="规划中单元的输入、加载开销与最终内存构成"></figure>

## 数据结构长什么样

### CellSpec：一个单元的自我描述

`CellSpec` 有六个字段：`cid`（单元 ID）、`file_idx`（在 `remote_files` 列表里的下标）、`local_rg_offset`（文件内行组起始偏移）、`rg_count`（单元含几个行组）、`memory_size`（最终加载后的内存字节数，默认 0）、`loading_overhead_size`（加载期额外临时字节，默认 0，注释写"0 = memory_size"）。这六个字段把"数据在哪、多大、加载时要多少临时内存"三件事一次说清。规划器不读数据，只靠这些估算值做决策——因此调用方必须提供真实的 `memory_size`，`PlanCellLoadBatches` 里对每个 spec 断言 `memory_size > 0`，`ZeroMemorySizeAsserts` 用例专门验证填 0 会抛异常。

### CellLoadBatch：一次连续读取的单位

`CellLoadBatch` 记录 `file_idx`、`rg_offset`、`rg_count`、`batch_loaded_memory_bytes`、`batch_loading_overhead_bytes` 与 `cells`（该批包含的 `CellSpec` 列表）。它代表同一文件里一段连续行组，可以交给一个 reader 一次读完。批次的"连续"属性由 `file_idx` 与 `rg_offset + rg_count` 保证——`ContiguityBreak` 用例在行组 2 处制造断层（offset 从 1 跳到 3），期望切成 2 批，即使内存还装得下。这是为了让每批只对应一次 `SetRowGroupOffsetAndCount` 调用，把随机行组访问变成顺序访问。

### RowGroupBlock 与并行度策略

`RowGroupBlock` 只有 `offset` 与 `count` 两个 `int64_t`，并实现 `operator==` 便于测试。`ParallelDegreeSplitStrategy` 持有 `parallel_degree_`，`split` 先复制并排序输入，再把并行度限制到 `min(parallel_degree, input.size())`，用 `avg_block_size = ceil(size / degree)` 做块长上限，最后通过 `create_continuous_blocks` 把相邻行组聚成块。`MixedContinuousAndNonContinuous` 用例验证输入 `{1,2,3,5,6,7,9,10}` 配并行度 2 会切成 `{1,3}`、`{5,3}`、`{9,2}` 三块——因为 1-2-3、5-6-7、9-10 各自连续，中间的断层无法合并。这个策略保证每块内部是连续的，块数与并行度同阶。

### 规划常量与原子开关

`FIELD_DATA_LOAD_BATCH_TARGET_BYTES` 与 `FIELD_DATA_READ_WINDOW_BYTES` 是两个 `std::atomic<int64_t>`，默认值来自头文件常量，可通过 `PositiveBytes(bytes, fallback)` 在读取时兜底为正数。把这两个值做成原子量，意味着运行时可以调整目标批大小与读取窗口而无需重启。注释里 `FieldDataLoadBatchSplitTargetBytes` 与容量取最小值，实际生效的是"配置目标"与"全局预算"的较小者，这保证单个加载任务不会因为配置过大而挤占其他任务的预算。

### 回调类型把读取与消费解耦

`BatchReaderFactory` 是一个 `std::function`，签名 `(batch_key, rg_offset, total_rg_count, reader_memory_limit) -> arrow::Result<vector<shared_ptr<arrow::Table>>>`；`CellFinalizeFunc` 是 `(tables, cid) -> unique_ptr<GroupChunk>`。`LoadCellBatchesAsync` 只负责规划、申请预算、提交任务与回收结果，具体"怎么读"由 `MakeFileReaderFactory`（Parquet 文件 reader）或 `MakeChunkReaderFactory`（ChunkReader 的 `get_chunks`）提供，"读完怎么变成 GroupChunk"由调用方的 finalize 回调决定。这种解耦让同一套 planner 能服务 sealed 加载、growing 恢复与向量数组等多种数据形态。

### 预算租约与优先级

`LoadCellBatchesAsync` 从 `LoadAdmissionController` 取 `budget`，按 `PriorityForLoad(priority)` 映射到线程池与 admission 优先级，为每个批申请 `{batch.batch_loading_overhead_bytes, 1}` 的租约（字节数 + 槽位）。`budget.AcquireAsync` 是协程等待点——内存不够时任务在这里挂起，不占用加载线程池的 worker。`WaitingForBudgetDoesNotOccupyLoadPoolWorker` 用例把线程池缩到 1 个 worker，验证等待预算期间这个 worker 仍能响应其他任务。这是"用内存预算限流"而不是"用线程池排队"的关键区别。

<figure class="wiki-viz" data-viz="milvus-memplan-batch-diff" data-kind="state-diff" data-title="规划前后单批内存上限的变化"></figure>

## 怎么实现的

### 第一步：调用方给出单元及其估算大小

以 `SegmentGrowingImpl.cpp` 的恢复路径为例：它先从 `chunk_reader->get_chunk_rows()` 拿到每个行组的行数，按 `row_limit` 决定要读哪些行组；再从 `get_chunk_estimated_size()` 拿到每个行组的字节估算；对每个要读的行组构造一个 `CellSpec{chunk_index, 0, chunk_index, 1, bytes}`。若某个行组的估算大小未知（0），就用一个完整窗口 `window_bytes` 占位——注释写"Unknown sizes occupy a full window instead of packing unbounded rows"，避免未知大小导致无限堆积。这一步把"要读什么、大概多大"交给 planner，planner 不看实际数据。

### 第二步：确定批次切分目标

`window_bytes` 的取值有两条路：`enable_async_load` 为真时用 `storage::LoadFieldDataReadWindowSizeBytes()`，否则用 `FieldDataLoadBatchSplitTargetBytes()`。后者正是前面说的"配置目标与全局预算取较小值"。也就是说，即使调用方给了窗口大小，非异步路径仍会把切批目标压到 admission 预算以内。这条规则让 planner 的切分与全局内存治理连在一起，而不是各读各的。

### 第三步：PlanCellLoadBatches 排序聚合出批次

`PlanCellLoadBatches` 把单元排序后逐个考察：遇到文件边界、行组不连续、或累计开销将超限时，`batches.push_back(current)` 并清空当前批。`current.batch_loaded_memory_bytes += spec.memory_size`，`current.batch_loading_overhead_bytes = SaturatingAdd(...)` 用饱和加法避免溢出。批内 `rg_count` 累加各单元的 `rg_count`，`cells` 保存原始 spec 列表。函数返回 `vector<CellLoadBatch>`，顺序与排序后的单元一致。整个过程不申请任何资源，只是内存里的分组计算。

### 第四步：为空与非法输入设门禁

`LoadCellBatchesAsync` 若 `batches.empty()` 直接 `co_return` 空结果；`PlanCellLoadBatches` 对每个 spec 断言 `memory_size > 0`；`CellLoadingOverheadBytes` 断言开销为正。这些断言让"调用方没填估算值"这类错误在规划阶段就暴露，而不是等到读取器拿到一个奇怪的窗口才出错。`EmptyCells` 用例验证空输入返回零批，`ZeroMemorySizeAsserts` 验证零大小抛异常。

### 第五步：为每批申请预算租约

进入提交循环后，对每个批 `co_await budget.AcquireAsync({batch.batch_loading_overhead_bytes, 1}, budget_priority, token)`，并用 `QueryStageTimer` 记录等待耗时（`LoadBatchBudgetWait`）。租约在任务 lambda 里以 `lease` 捕获，任务开始时 `auto admitted = std::move(lease)` 持有，任务结束（含失败路径）时释放。`ReleasesBatchBudgetBeforeResultConsumption` 用例验证租约在 cell finalize 之后、结果被消费之前就释放——这样调用方消费结果时不会看到被预算阻塞的其他任务。`KeepsBudgetWhileSharedBatchTablesRemain` 则验证如果多个 cell 共享同一份 Arrow buffer，租约会保留到最后一个 cell 处理完，避免过早释放导致缓冲区被回收。

### 第六步：按批提交读取与 finalize

拿到租约后，`folly::via(&pool, ...)` 把 `ReadCellBatch` 提交到对应优先级的线程池。`ReadCellBatch` 调用 `reader_factory` 拿到该批的 tables，断言返回数量等于 `batch.rg_count`，然后按 `batch.cells` 把 tables 切给每个 cell，逐个调 `finalize_cell` 生成 `GroupChunk`，并在每个 cell 之间检查取消。`FinalizesCellsBeforeCompletion` 用例验证所有 cell 在批次完成前都已 finalize，且结果顺序与规划顺序一致。读取器的具体形态由工厂决定：文件工厂调 `ReadFileRowGroupBlock`（`MakeReader` + `SetRowGroupOffsetAndCount` + 逐个 `ReadNextRowGroup`），chunk 工厂调 `get_chunks(rg_indices, parallelism=1)`。

### 第七步：失败与取消要回收所有在途任务

`LoadCellBatchesAsync` 用 `submission_error` 记录提交阶段的异常，用 `error` 记录先完成的批次异常，并保证"早批失败优先于晚批提交失败"。所有已提交的 future 都会被 `co_awaitTry` 等到——取消不能丢弃仍在借用调用方 finalize 回调的任务。`DrainsStartedReadersBeforeFailureOrCancellation` 用例注入一个批失败与另一个批阻塞，验证即使失败也要等另一个 reader 跑完才返回。`CancellationStopsMidBatchFinalize` 验证取消在批中途生效后，finalize 数量小于总 cell 数——取消停止的是后续工作，不是已完成的步骤。

### 第八步：按并行度切块用于文件级加载

另一条路径 `LoadWithStrategy` 用调用方传入的 `RowGroupSplitStrategy` 切块，为每个文件建一个 prepared reader，把每个块提交成一个任务：`MakeReader` → `SetRowGroupOffsetAndCount(block.offset, block.count)` → 逐个 `ReadNextRowGroup`，把结果 push 进 channel。每个 reader 的内存上限是 `max(memory_limit / blocks.size(), FILE_SLICE_SIZE.load())`——块数越多，每块 reader 的窗口越小，但不少于一个切片。这里体现了与 `PlanCellLoadBatches` 相同的原则：总预算固定时，分片越细每片越小。

### 第九步：什么被复用到索引构建

回到索引构建视角：建索引 / 加载段时，最终被读进内存的是字段列，planner 保证这批列的读取峰值不超过预算，从而不会在构建中途 OOM。但 planner 不训练码本、不建图、不做量化——那些是 knowhere 的事。它做的是"把输入切成可独立跑的批，每批内存可控，批与批之间可并行且失败可恢复"。`space-scale` 图里"峰值在合并阶段"是架构示意：源码里 planner 实际保证的是每批加载期开销受控（`batch_loading_overhead_bytes`），而不是显式标注某个合并阶段——写作时必须区分示意与源码事实。

## 一次操作里数据怎么变

以 `MemoryBasedSplit` 用例为模型：有 10 个单元，每个 64 MB，`memory_limit = 128 MB`。规划前，10 个单元散在文件里，如果不切分，一次性读取需要 640 MB 内存。调用 `PlanCellLoadBatches` 后，排序聚合得到 5 个批次，每批含 2 个单元，`batch_loaded_memory_bytes = 128 MB`。每批向 admission 申请 128 MB 租约，5 个批可并行提交（若预算允许），但每批 reader 的窗口被 `BatchReaderMemoryLimit` 设为 `min(128 MB, 128 MB) = 128 MB`，与 `FieldDataReadWindowBytes()` 取最大值。读取完成后，`finalize_cell` 把每批的 tables 变成 `GroupChunk`，租约释放，结果按规划顺序返回。

把内存换成具体故障场景：若把上限降到 96 MB 且每个单元有 64 MB 加载开销（`LoadingOverheadBasedSplitKeepsReaderMemoryLimit` 用例），两个单元合计 128 MB 超过上限，于是被切成 2 批，各含 1 个单元；每批 reader 窗口是 64 MB。这说明"切批"的依据是加载期开销而不是最终内存——两个单元最终各占 32 MB 也能塞进 96 MB，但加载期临时 Arrow 缓冲各有 64 MB，这就是必须分开的原因。反过来，若某单元本身 256 MB 超过 128 MB 上限（单单元超限），planner 不拆它，只让它独占一批；reader 窗口被压到上限，由读取器自己在窗口内流式处理。这就是"防 OOM 靠拆批，拆不了就靠读取窗口兜底"的完整逻辑。

再看两次切批之间的差别如何随数据分布变化。`UnevenCellSizes` 用例给出 5 个大小不等的单元：两个 16 MB、一个 96 MB、再两个 16 MB，上限 48 MB。规划器排序后得到的批次是 `[0,1]=32MB`、`[2]=96MB`（单单元超限独占）、`[3,4]=32MB` 三批——中间的 96 MB 单元没有因为超限就被强行和邻居拼在一起，而是单独成批。这个例子把两条规则同时展示出来：能合并的连续单元尽量合并到预算边缘，超限单元独享一批但不影响两侧单元继续按预算聚合。如果只按行数切批，这 5 个单元可能被均分成若干大小悬殊的组，无法保证每批峰值受控——这正是"按字节而非按行数"的现实收益。

失败路径也能在这一节看清。假设 5 个批次里有 1 个读取失败，`LoadCellBatchesAsync` 不会立刻返回：它先用 `co_awaitTry` 等齐所有已提交的 future，记下第一个错误，再统一抛给调用方。如果这时又来一个取消信号，取消的批次会抛 `FollyCancel`，但最终错误取决于哪批先失败——源码注释明确"早批失败优先于晚批提交失败"。对调用方来说，这意味着一次规划的执行是原子的：要么所有批都成功、结果按规划顺序返回，要么整体失败、不留下半途写入的状态。这与 growing 段恢复路径里 `DrainFutures` 的守卫是同一思路——reader 和 finalize 回调借用了外部引用，必须等它们全部退出才能安全返回。

还有一处容易混淆的边界值得记下：这套 planner 管的是"读进来"的峰值内存，而 `LoadResource.cpp` 另一套逻辑管的是"加载完之后索引常驻多少内存"。后者按索引类型算 `final_memory_cost` 与 `max_memory_cost`，把临时流式开销单列出来，与 planner 的 `loading_overhead_size` 是同一思路在不同层的应用——一个管批次切分，一个管加载准入。两者都把"峰值"与"稳态"分开估算，而不是拿稳态值当峰值用。写文档时若看到"峰值在合并阶段"这类示意说法，应回源码确认具体是哪一个成本字段：planner 里对应的是 `batch_loading_overhead_bytes`，资源估算里对应的是 `max_memory_cost`，它们都不是一个叫"合并阶段"的显式步骤。

## 关键取舍

**按内存切批 vs 按行数切批。** planner 用 `memory_size` / `loading_overhead_size` 决定批边界，行数只用于调用方决定读哪些行组。收益是不同列宽、不同压缩率的单元都能被正确限流；代价是调用方必须提供准确的字节估算，未知大小只能用一个完整窗口占位。

**合并连续单元 vs 保持连续读取。** 排序后相邻行组合并成一次读取，减少 I/O 次数；代价是遇到断层必须切批，`ContiguityBreak` 用例专门守住这条边界。

**预算取最小值 vs 固定目标。** `FieldDataLoadBatchSplitTargetBytes` 取配置目标与全局预算的较小值，让单任务自动服从全局限流；代价是批次大小会随其他任务的内存占用动态变化，同一份数据在负载高低时可能被切成不同批数。

**单单元不拆 vs 读取窗口兜底。** 单元是最小单位，超限就独占一批；reader 窗口压到预算上限。收益是 planner 保持简单；代价是超大单元的峰值内存仍可能接近上限，需要读取器内部流式处理配合。

**租约早释放 vs 共享缓冲。** 一般情况下 cell finalize 完就释放租约，但若多个 cell 共享同一份 Arrow buffer，`KeepsBudgetWhileSharedBatchTablesRemain` 保证租约留到最后——正确性优先于资源利用率。

## 边界与常见误解

**误解一：MemoryPlanner 负责训练索引或建图。** 不。它规划的是字段数据的加载批次，训练码本、建 HNSW 图、量化都在 knowhere 内核里；planner 只保证输入读取不 OOM。

**误解二：分片数由行数决定。** 不。批边界由 `batch_loading_overhead_bytes` 与 `memory_limit` 决定，行数只决定要读哪些行组；同一批里的行数可能相差很大，只要加载开销合计不超限就行。

**误解三：切批依据是最终内存。** 不。是加载期开销 `loading_overhead_size`（缺省时退回 `memory_size`）。`LoadingOverheadBasedSplitKeepsReaderMemoryLimit` 用例明确验证了这一点。

**误解四：单个超限单元会被拆开。** 不。单元是最小单位，`SingleCellExceedsLimit` 用例期望它独占一批；超出部分由读取窗口 `BatchReaderMemoryLimit` 在读取器内部消化。

**误解五：读取窗口越小越好。** 不。`BatchReaderMemoryLimit` 有 `FieldDataReadWindowBytes()` 下限，预算再紧也不会低于一个切片，否则 reader 会频繁重建、I/O 空转。

**误解六：等待内存预算会占用加载线程。** 不。`AcquireAsync` 是协程等待点，`WaitingForBudgetDoesNotOccupyLoadPoolWorker` 用例把线程池缩到 1 个 worker 验证等待期间 worker 仍可服务其他任务。

**误解七：取消会让所有任务立刻停。** 不。`DrainsStartedReadersBeforeFailureOrCancellation` 要求所有已提交任务都被等到，因为 finalize 回调借用了调用方的引用；取消只停止尚未开始的工作。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/core/src/segcore/memory_planner.h` | `CellSpec` / `CellLoadBatch` / `PlanCellLoadBatches` | 单元与批次的数据结构及规划接口 |
| `internal/core/src/segcore/memory_planner.cpp` | `PlanCellLoadBatches` / `BatchReaderMemoryLimit` | 排序聚合切批、读取窗口下限 |
| `internal/core/src/segcore/memory_planner.cpp` | `LoadCellBatchesAsync` / `CellLoadingOverheadBytes` | 预算租约、按批提交、失败回收 |
| `internal/core/src/segcore/MemoryPlannerTest.cpp` | `MemoryBasedSplit` / `SingleCellExceedsLimit` | 切批策略的可执行样例 |
| `internal/core/src/segcore/SegmentGrowingImpl.cpp` | `PlanCellLoadBatches` / `CellSpec` | growing 段恢复时的单元构造与切批 |
| `internal/core/src/segcore/storagev2translator/GroupChunkTranslator.cpp` | `LoadCellBatchesAsync` | 封存段加载路径的规划调用 |

## 参考

- [Milvus 源码：memory_planner.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/segcore/memory_planner.cpp)：按内存切批、预算租约与失败回收的实现。
- [Milvus 源码：MemoryPlannerTest.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/segcore/MemoryPlannerTest.cpp)：切批策略的边界用例。
- [Milvus 设计文档：Storage V2 异步字段加载](https://github.com/milvus-io/milvus/blob/master/docs/design-docs/design_docs/20260811-async-storage-v3-field-data-loading.md)：异步加载路径的设计背景。

## 与主核 / AI 的关系

主核（`engine/db/`）若要给大索引构建加内存分片，这套实现提供四条可借鉴经验：

1. **规划与执行分离。** `PlanCellLoadBatches` 只做内存分组，`LoadCellBatchesAsync` 负责申请预算、提交与回收；纯计算的规划器可独立测试（`MemoryPlannerTest.cpp` 全是单元测试），执行细节可替换。
2. **用加载期开销而非最终大小限流。** 临时 Arrow 缓冲往往比最终列大得多，按 `loading_overhead_size` 切批才能真的防住峰值 OOM。
3. **预算等待不占 worker。** `AcquireAsync` 把内存限流做成协程等待点，而不是让工作线程排队，线程池容量与内存预算互不挤占。
4. **失败与取消要回收全部在途任务。** 已提交的 reader 借用调用方回调，必须等到它们结束才能返回；否则悬垂引用比内存超限更危险。

对 agent 工程的启示：把"资源规划"做成纯函数并在昂贵操作前执行、用峰值而不是稳态估算内存、把资源等待做成不占工作线程的挂起点，并让取消路径显式回收所有借用外部引用的在途任务。
