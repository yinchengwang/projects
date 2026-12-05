---
project: greptimedb
feature: compaction
title: 分层压缩与时间窗口
page_type: feature
schema_version: 1
refs:
  - path: src/mito2/src/compaction/picker.rs
    symbols: [Picker, PickerOutput, new_picker]
  - path: src/mito2/src/compaction/twcs.rs
    symbols: [TwcsPicker]
  - path: src/mito2/src/compaction/compactor.rs
    symbols: [Compactor, DefaultCompactor, SstMerger]
---
## 一句话职责

压缩（compaction）负责把「很多小的、时间范围重叠的 SST」重写成「更少的、范围更整齐的 SST」，同时顺手执行 TTL 过期删除。它被拆成两个不相交的职责：`Picker` 决定**哪些文件该合并**（纯规划，可序列化、可下发到远端），`Compactor` 决定**怎么合并且怎么记账**（读、归并、写新文件、更新 manifest）。它不接收写入（那是 memtable 与 WAL）、不服务查询（那是 `read/`），也不自己决定什么时候跑（那是 `compaction/scheduler.rs` 与作业池）。

## 机制是什么

**`Picker` 是一个只有一个方法的 trait**：`async fn pick(&self, compaction_region: &CompactionRegion) -> Result<Option<PickerOutput>>`。返回 `None` 表示「没有值得做的压缩」。trait 注释强调「不同压缩策略实现不同的 picker」，所以策略是可插拔的。

**`PickerOutput` 是一份完整的施工单**：`outputs: Vec<CompactionOutput>`（每个 output 是一次输出，带 `output_level`、`inputs`、`filter_deleted`、`output_time_range`）、`expired_ssts: Vec<FileHandle>`（TTL 判定过期的文件，不参与合并、直接删）、`time_window_size: i64`、`max_file_size: Option<usize>`。它还有一个镜像类型 `SerializedPickerOutput`，把 `CompactionOutput` 换成 `SerializedCompactionOutput`、`FileHandle` 换成 `FileMeta`，并实现 `From<&PickerOutput>` 与 `from_serialized`——**这就是「规划可以在一个节点做、执行在另一个节点做」的落点**。

**`new_picker` 是策略选择的唯一入口。** 它的签名吃 `compact_request_options`、`region_options`、`max_background_tasks`、`time_range`、`manual` 五个输入，逻辑是：如果请求是 `StrictWindow(window)`，且 `window_seconds == 0` 就当作 `None`，返回 `WindowedCompactionPicker::new(window).with_time_range(time_range)`，注释解释「严格窗口的输出已经在每个不相交的半开区间里包含了全部重叠文件段，包括 `LastNonNull`」；否则先建 TWCS picker，再判断 `region_options.merge_mode() == MergeMode::LastNonNull`，是则**用 `LastNonNullPicker` 把 TWCS picker 包起来**（注释：「LastNonNull 的正确性跨越窗口与层级，所以要在种子 picker 外面包一层，而不是相信 TWCS 各自的独立窗口」）。

**`TwcsPicker` 是主力策略，字段即策略参数。** 它持 `trigger_file_num`、`active_window_l1_merge_trigger`、`inactive_window_trigger_file_num`、`inactive_window_l1_merge_trigger`、`time_window_seconds: Option<i64>`、`max_output_file_size: Option<u64>`、`append_mode: bool`、`merge_mode: MergeMode`、`max_background_tasks: Option<usize>`、`time_range: Option<TimestampRange>`、`all_windows_inactive: bool`。类注释一句话：`TwcsPicker picks files of which the max timestamp are in the same time window as compaction candidates.` —— **按「文件最大时间戳落在哪个窗口」分组**。

**`Compactor` 是两个方法的 trait**：`merge_ssts(compaction_region, picker_output) -> MergeOutput` 与 `update_manifest(compaction_region, merge_output) -> (RegionEdit, ManifestVersion)`。注意它**刻意把「合并」与「更新 manifest」分成两步**，中间那步 `MergeOutput` 是纯数据（`files_to_add`、`files_to_remove`、`compaction_time_window`、以及 `#[serde(skip)] sst_infos`），并提供 `is_empty()`、`input_file_size()`、`output_file_size()` 三个读数——写放大可以直接从这两个 size 算出来。

**`SstMerger` 是把「合并单个输出」再抽出来的第二层 trait**，注释写明动机：「从 `DefaultCompactor` 里抽出来，是为了在测试里注入 mock 实现」。它的方法 `merge_single_output(context, output, write_opts, cancellation)` 带一个 `CancellationToken`，注释要求「在安全边界观察取消，返回前把在途 writer 排空」。

## 怎么实现的

**规划在 blocking 线程池里做。** `TwcsPicker::discover_with_limit` 把 levels 快照与 picker 一起 `move` 进 `common_runtime::spawn_blocking_compact`，在闭包里做四件事：`get_expired_ssts(levels, ttl, Timestamp::current_millis())` 算过期文件（非空就打一条 `Expired SSTs in region ...` 的 info）、把过期 file id 收成 `HashSet` 以便排除、用 `current_version.compaction_time_window` 或 `picker.time_window_seconds` 定出 `time_window_size`、再按窗口分组。把纯 CPU 的分组放进 blocking 池，是为了不占 async 运行时。

**时间窗口有三层回落。** `WindowedCompactionPicker::calculate_time_window` 的注释把优先级写成了序列：**先尊重用户显式参数，其次用持久化下来的窗口，若持久化窗口不存在则看建表时给的窗口，全都缺省时从 level0 的文件推断**。推断靠 `compaction/buckets.rs` 的 `infer_time_bucket` 与 `common_time` 的 `BucketAligned`。这解释了为什么 `time_window_size` 会同时出现在 `PickerOutput` 与 `RegionEdit.compaction_time_window` 上——**推断出来的窗口要写回 manifest，下次就不必再推断**。

**输入是一个「MitoRegion 的只用得到的子集」。** `CompactionRegion` 的类注释一句话：`It's the subset of MitoRegion.` 字段里既有 `region_id`、`region_options`、`region_metadata`、`access_layer`、`manifest_ctx`、`cache_manager`、`ttl`、`plugins`，也有 `current_version: CompactionVersion` 与 `file_purger: Option<Arc<LocalFilePurger>>`。`max_parallelism` 的注释很精确：「控制这个压缩任务的并行度，默认 1；**并行是在这个任务内部，不是跨压缩任务**，可以是同一任务的不同窗口之类」。

`CompactionVersion` 里有一个专门为 LastNonNull 准备的字段 `memtable_min_sequence: Option<SequenceNumber>`，注释是 `Keep only the value so background compaction cannot pin flushed memtables.` ——**只留序列号值、不留 memtable 引用**，否则后台压缩会把已 flush 的 memtable 钉在内存里。而 `CompactionContext` 的注释进一步说明资源归属：「没有 region 级 SST 快照，输入由每个 output 或 unit 自己持有，**这样一个慢的兄弟单元不能留住另一个单元已经替换掉的文件**」。

**输入文件数量有硬上限且可 env 覆盖。** `DEFAULT_MAX_INPUT_FILES = 16`，`MAX_INPUT_FILES_ENV = "GREPTIME_TWCS_MAX_INPUT_FILES"`，`MAX_INPUT_FILES` 是 `LazyLock<usize>` 惰性读取并用 `parse_max_input_files` 校验（`>= 2` 才接受，否则回落默认）。另有一个 `CLOSED_MERGE_INPUT_FACTOR = 4`：注释解释「非活跃窗口里的一次闭合合并可以取 `MAX_INPUT_FILES` 的这个倍数，因为跨越整个窗口解析重叠需要一次拿到全部重叠文件，而每个字节在每个窗口只重写一次」。

**混合 L0/L1 压缩有行数比例上限。** `MAX_L1_L0_ROW_RATIO = 2`，注释是「一次混合 L0/L1 压缩每行 L0 最多可以重写这么多行 L1」。这是一个**写放大保险丝**：没有它，一次小 L0 合并可能触发整个 L1 的重写。

**pick 结果有结构化日志。** `info!` 一行打出 `current window`、`active window`、`branch`、`found runs`、`file num`、`max output file size`、`filter deleted`、`input files`——把一次压缩规划的全部决策依据记在日志里，事后能只靠日志复盘「为什么合了这批」。

**`pick_with_output_limit` 的返回判定是「有输出或有过期」**：`(!output.outputs.is_empty() || !output.expired_ssts.is_empty()).then_some(output)`。也就是说，即使没有任何合并输出，只要有 TTL 过期文件，也返回 `Some`——过期删除不依赖合并。

## 关键取舍

**源码事实：** `Picker` 只有一个方法，但 `PickerOutput` 与 `SerializedPickerOutput` 成对存在并互转；`new_picker` 在 `MergeMode::LastNonNull` 时**把 TWCS picker 包进 `LastNonNullPicker`**，注释理由是「LastNonNull 的正确性跨越窗口与层级」；`DEFAULT_MAX_INPUT_FILES = 16`、`CLOSED_MERGE_INPUT_FACTOR = 4`、`MAX_L1_L0_ROW_RATIO = 2` 三个常量分别约束输入文件数、闭合合并的输入倍数、混合压缩的行数比；`Compactor` 把「合并」与「更新 manifest」拆成两个方法；同时有 `Compactor` 与 `SstMerger` 两层 trait，后者的注释写明动机是「注入 mock 实现」。

**架构推论：**
- **规划与执行分离，且规划结果可序列化。** `SerializedPickerOutput` 的存在不是为了测试，而是为了**让 pick 能在 control node 做、让 merge 能在 data node 做**。这是「把 CPU 密集的分组放在离元数据近的地方，把 I/O 密集的合并放在离数据近的地方」的分布式分工。
- **策略是包装而不是改写。** `LastNonNullPicker::new(twcs_picker)` 保留了 TWCS 的窗口划分，只在外面补「跨窗口跨层级的正确性」。这样每加一种 merge mode，只需加一层包装，不必改 TWCS 本体。**这是「策略组合优先于策略分支」的教科书用法。**
- **写放大有三级保险丝。** 输入文件数上限（16）、闭合合并倍数（4）、混合压缩行数比（2）分别约束「一次合多少」「跨窗口能合多少」「L0 能拖动多少 L1」。三级都设了上限，才敢把压缩做成完全后台、不与写入互斥。
- **TTL 过期删除挂在压缩路径上，但独立于合并。** `pick_with_output_limit` 的返回条件包含 `!expired_ssts.is_empty()`，说明「只删不合并」也是合法的压缩任务。这让 TTL 有了一个不需要额外调度的执行通道。
- **`SstMerger` 的存在说明「测试缝」被当成设计一等公民。** 把「合并一个输出」单独抽成 trait，注释直接写「为了在测试里注入 mock」——这种做法在 Rust 生态里不常见（通常靠泛型 + `cfg(test)`），但让 `DefaultCompactor` 的逻辑不必自己构造真实 SST。

**而有一处主核明显更强：** 主核 `engine/db/` 的回收是**显式的、按引用计数与事务状态驱动的**：`txn/` 里的 xid 决定哪些行版本可回收，`storage/heap.c` 的页在回收时做页内整理，整个「谁还能看到旧数据」的判断集中在一个地方。mito2 的「哪些文件可删」分散在**四个判据**上：TTL（`get_expired_ssts`）、压缩替换（`files_to_remove`）、引用计数（`sst/file_ref.rs` 的 `FileReferenceManager`，因为 `LEVEL_SHARED` 让同一份 SST 可能被多个 region 共享）、以及 manifest 的 `removed_files` 保留策略（`experimental_manifest_keep_removed_file_count` 与 `_ttl`）。agent 想回答「这个文件现在能不能删」必须同时读这四处，而主核只需读 `txn/` 一处。这是共享存储模型必然付出的代价，但也是 agent 最容易写出 UAF 式「删了还在用的文件」的地方。

## 源码落点

- `src/mito2/src/compaction/picker.rs` —— `Picker` trait、`PickerOutput` / `SerializedPickerOutput` 互转、`new_picker` 的三条分支（StrictWindow / LastNonNull 包装 / 裸 TWCS）。
- `src/mito2/src/compaction/twcs.rs` —— `TwcsPicker` 全字段与类注释、`DEFAULT_MAX_INPUT_FILES` 与 env 覆盖、`CLOSED_MERGE_INPUT_FACTOR`、`MAX_L1_L0_ROW_RATIO`、`impl Picker for TwcsPicker`、`discover_with_limit` 的 `spawn_blocking_compact` 与 `get_expired_ssts`。
- `src/mito2/src/compaction/compactor.rs` —— `Compactor` / `SstMerger` 两个 trait、`DefaultCompactor` / `DefaultSstMerger`、`MergeOutput` 三个读数方法、`CompactionRegion` / `CompactionVersion`。
- `src/mito2/src/compaction/window.rs` —— `WindowedCompactionPicker`（StrictWindow 的实现）。
- `src/mito2/src/compaction/last_non_null.rs` —— `LastNonNullPicker` 的包装语义。

## 参考

- [GreptimeDB 官方文档：存储引擎与压缩](https://docs.greptime.com/user-guide/concepts/storage-engine)
- [RocksDB Compaction 设计文档](https://github.com/facebook/rocksdb/wiki/Compaction)
- [GreptimeDB 源码仓库](https://github.com/GreptimeTeam/greptimedb)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的回收与页整理，这一页给出五条 agent 启示：

1. **规划与执行分离，并让规划结果可序列化。** `SerializedPickerOutput` 是这条设计的物理证据。主核若要把「哪些页可整理」的决策搬出临界区，同样需要一个可序列化的施工单，而不是在锁内直接改页。
2. **策略用包装组合，不要在主策略里加 `if mode == ...`。** `LastNonNullPicker::new(twcs)` 是标准做法。主核的 `index/` 与 `query/` 若按「模式」分支，会迅速退化成不可维护的条件金字塔。
3. **写放大要给「上限」而不是「启发式」。** 三个常量（16 / 4 / 2）都是硬上限，都能在代码里一眼查到时。主核的 `storage/heap.c` 若做页整理，也应该给出「一次最多整理多少页」的常量。
4. **把决策依据打进结构化日志。** `pick result` 那一行 `info!` 记了窗口、分支、runs、文件数、最大输出尺寸、是否过滤删除、输入文件列表。**事后复盘压缩抖动只需要日志，不需要复现**——这是生产系统里最便宜的可观测性。
5. **测试缝要显式抽 trait。** `SstMerger` 的注释直言「为了注入 mock」。主核若要让 agent 能测「压缩/整理」这类 I/O 密集逻辑，同样需要把「写一个输出」抽成可替换接口。
