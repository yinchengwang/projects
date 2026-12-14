---
project: quickwit
feature: split-state-checkpoint-publish
title: SplitState 状态机与 checkpoint 提交
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-metastore/src/split_metadata.rs
    symbols: [SplitState, Split, Staged, Published, MarkedForDeletion, from_str]
  - path: quickwit/quickwit-metastore/src/metastore/file_backed/file_backed_index/mod.rs
    symbols: [stage_split, mark_splits_as_published_helper, publish_splits, mark_splits_for_deletion]
  - path: quickwit/quickwit-metastore/src/metastore/file_backed/mod.rs
    symbols: [stage_splits, publish_splits, mutate, MutationOccurred]
  - path: quickwit/quickwit-proto/protos/quickwit/metastore.proto
    symbols: [StageSplitsRequest, PublishSplitsRequest, MarkSplitsForDeletionRequest, staged_split_ids, replaced_split_ids]
  - path: quickwit/quickwit-indexing/src/actors/uploader.rs
    symbols: [Uploader, StageSplitsRequest, try_from_splits_metadata, upload_split, make_publish_operation]
  - path: quickwit/quickwit-indexing/src/actors/publisher.rs
    symbols: [Publisher, SplitsUpdate, publish_with_retry, publish_splits, suggest_truncate]
---

# SplitState 状态机与 checkpoint 提交

## 先讲个场景

想象一个正在持续摄入日志的 Quickwit 集群。索引节点把文档写成 tantivy segment，打成一个 `.split` 文件传到对象存储，但这一刻查询端还看不到它。只有当一批 split 被"发布"之后，它们才会进入搜索计划；与此同时，摄取源记录下"我已经处理到这里"的位点。发布与位点推进必须绑在一起：如果位点先推进了而 split 还没可见，重启后就会跳过这批数据；反过来如果 split 可见了而位点没推进，重启后又会重复摄入同一批文档。

更微妙的是失败路径。假设发布请求发到 metastore 后网络断了，重试一次会发生什么？如果 metastore 把"标记 split 可见"和"推进位点"拆成两次独立的写，重试就可能只完成其中一半——要么数据重复，要么数据丢失。Quickwit 的答案不是靠调用方小心重试，而是把这两个动作塞进同一次 metastore 变更里，让它们要么一起成功、要么一起不发生。

你在排查一个"重启后数据没丢也没重"的集群时，真正该看的是 `SplitState` 的三态跃迁和 `IndexCheckpointDelta` 的应用顺序。这一页讲的就是：写入端如何先把 split 标成 staged、再通过一次原子发布把它变成 published 并顺手推进位点，以及失败时那些没被发布的 staged split 最终怎么被回收。

## 一句话职责

`SplitState` 用一个三态字段描述 split 的可见性生命周期（`Staged` → `Published` → `MarkedForDeletion`），而发布动作通过 `publish_splits` 把"标记新 split 可见、标记被替换的旧 split 待删、推进 checkpoint 位点"三件事塞进 metastore 的一次 `mutate` 原子变更里；读取端只查询 `Published` 的 split，因此 staged 文件即使已经躺在对象存储里也不会被发现。

## 机制是什么

### 三态构成一条单向可见性链

`split_metadata.rs` 里的 `SplitState` 枚举只有三个变体：`Staged`、`Published`、`MarkedForDeletion`。`Split` 结构体把状态放在可变外壳上——`split_state`、`update_timestamp`、`publish_timestamp` 三个字段围着一份不可变的 `SplitMetadata`。每次状态跃迁改的都只是这三个外壳字段，正文文件一个字节都不动。

`Staged` 的语义是"文件可能已经上传，但查询还看不见"。`Published` 才进入 `list_relevant_splits` 的结果——搜索侧明确调用 `with_split_state(SplitState::Published)` 过滤。`MarkedForDeletion` 表示这份 split 已经被新 split 取代，但可能还在宽限期里被在途查询引用，要等 GC 走过租约期才物理删除。三个状态构成一条单向链，没有从 `Published` 退回 `Staged` 的路。

`SplitState` 的 `from_str` 还保留了两个历史别名：`ScheduledForDeletion` 映射成 `MarkedForDeletion`，`New` 映射成 `Staged`，都标了 Deprecated。这说明状态机演进中发生过改名，但反序列化时把老值收敛到新值，语义保持兼容。

### staged 是"先落地、后可见"的中间态

为什么需要 staged？因为文件上传和元数据发布是两个时刻。uploader 先把 split 的元数据登记进 metastore（此时是 staged），再把正文上传到对象存储，最后才让 publisher 去发布。如果文件写到一半就可见，查询会读到残缺内容；先 staged 再 published，把"可见"变成一个原子的元数据开关。

file_backed metastore 的 `stage_split` 做了一件防御性的事：如果 split 已存在且状态不是 `Staged`，就返回 `FailedPrecondition`（"splits are not staged"），而不是覆盖它。新建时写入 `split_state: SplitState::Staged`、`publish_timestamp: None`、当前 `update_timestamp`。这条防御让"重复 stage 一个已发布的 split"变成显式错误，而不是悄悄改变可见性。

### 发布是一次包含位点推进的原子变更

`publish_splits` 是整个机制的核心。file_backed 后端在 `mod.rs` 里把它包成一个 `mutate` 闭包：闭包内调用 `file_backed_index::publish_splits`，返回 `MutationOccurred::Yes`，最后统一把新 manifest 写回存储。因为整段在同一个闭包里，checkpoint 推进和 split 状态变更共享一次持久化——这就是"崩溃重放不丢不重"的根基。

闭包内部的顺序值得看清：`publish_splits` 先处理 `checkpoint_delta_opt`。它用 delta 里的 `source_id` 找到 source，若 `use_shard_api` 为真则要求 `publish_token` 并走 `try_apply_delta_v2`，否则调用 `checkpoint.try_apply_delta`。位点的兼容性校验通过后，才调 `mark_splits_as_published_helper` 把 staged split 变成 published，最后调 `mark_splits_for_deletion` 把 `replaced_split_ids` 里的旧 split 标成待删。注意：位点校验若失败会返回 `FailedPrecondition`，此时整次 `mutate` 不落盘，split 仍是 staged——没有"位点没推进但 split 已可见"的中间态。

### checkpoint delta 自带期望起点

`IndexCheckpointDelta` 不只带新位置，还带每个分区的期望起点（`PartitionDelta.from`）。这是防御重复摄入的关键：`SourceCheckpoint::check_compatibility` 比较当前位点与 delta 起点，相等兼容、大于（delta 落后）兼容但有 warn（"some positions were skipped"）、小于（delta 起点在当前位点之前）则返回 `IncompatibleCheckpointDelta`。位点不兼容时 `try_apply_delta` 返回错误且不修改原 checkpoint。用区间语言说，delta 表达的是 `(from, to]`，checkpoint 表达的是"每个分区最后处理到的位置"，两者只在 from 不早于当前位置时才能衔接。

### 失败时 staged split 不会变成幽灵数据

如果发布失败，split 会停在 staged。它不会进入搜索计划（查询只认 `Published`），所以不会造成重复可见。清理有两条路：`mark_splits_for_deletion` 的 `deletable_split_states` 参数在 file_backed 后端里显式包含 `Staged`、`Published`、`MarkedForDeletion` 三态，所以未发布的 staged split 可以直接被标记待删；之后 GC 才真正删除文件。另一条路是 publisher 在 `publish_lock` 已死时放弃发布并 `terminate_pipeline`，这批 split 同样留在 staged 等待回收。重试发布时若位点 delta 已不兼容，metastore 会拒绝，不会让同一批数据被应用两次。

<figure class="wiki-viz" data-viz="quickwit-state-publish-transition" data-kind="state-diff" data-title="staged→published→marked 三态跃迁：每一步改的只是 metastore 记录而不是 .split 文件"></figure>

## 数据结构长什么样

### `Split` 的可变外壳

`Split` 结构体有三个外壳字段加一个展平的元数据：

```rust
pub struct Split {
    pub split_state: SplitState,
    pub update_timestamp: i64,
    pub publish_timestamp: Option<i64>,
    #[serde(flatten)]
    pub split_metadata: SplitMetadata,
}
```

`split_state` 是唯一决定可见性的字段。`update_timestamp` 在每次 stage / publish / mark 时刷新为当前 Unix 秒，用于按更新时间筛选 split。`publish_timestamp` 只在发布时被填上 `Some(now)`，staged 阶段是 `None`——搜索侧按 `SortBy::Staleness` 排序时会把它和 `delete_opstamp` 一起用。三条状态路径都只碰这三个字段，`split_metadata` 里的十几个字段保持冻结。

### `SplitState` 的三个变体与历史别名

| 变体 | 字符串 | 含义 | 谁能看到 |
|---|---|---|---|
| `Staged` | "Staged" | 文件已登记/上传，未发布 | 只有写入端与 metastore 管理操作 |
| `Published` | "Published" | 已进入搜索计划 | 查询端 `list_relevant_splits` |
| `MarkedForDeletion` | "MarkedForDeletion" | 已被替换，待 GC | 宽限期内可能在途查询 |

`from_str` 把历史值 `New` 收敛到 `Staged`、`ScheduledForDeletion` 收敛到 `MarkedForDeletion`。加上 `Display` 实现，状态字符串是 metastore 记录与 proto 序列化时的稳定表示。

### `PublishSplitsRequest` 的字段

proto 把发布所需的一切塞进一条请求：

```protobuf
message PublishSplitsRequest {
  quickwit.common.IndexUid index_uid = 1;
  repeated string staged_split_ids = 2;
  repeated string replaced_split_ids = 3;
  optional string index_checkpoint_delta_json_opt = 4;
  optional string publish_token_opt = 5;
}
```

`staged_split_ids` 是本次要发布的 split（由 uploader 产出），`replaced_split_ids` 是被它们取代的旧 split，`index_checkpoint_delta_json_opt` 序列化了 `IndexCheckpointDelta`，`publish_token_opt` 只在 shard API 源上需要。对比 `StageSplitsRequest`（只有 index_uid 和序列化的 split 元数据列表）可以看出：stage 阶段不携带位点，位点只随 publish 一起走。`MarkSplitsForDeletionRequest` 更简单，只有 index_uid 与 split_ids。

### `IndexCheckpointDelta` 的双层结构

`IndexCheckpointDelta` 有两个字段：`source_id` 与 `source_delta: SourceCheckpointDelta`。后者内部是 `BTreeMap<PartitionId, PartitionDelta>`，每个 `PartitionDelta` 是一对 `Position`（`from` 与 `to`）。`Position` 有三档：`Beginning`、`Offset`、`Eof`，按 `Beginning < Offset < Eof` 排序。位点因此能精确到"某个 source 的某个分区处理到了哪个 offset"。

`IndexCheckpoint` 本身是 `BTreeMap<SourceId, SourceCheckpoint>` 的扁平化包装，`SourceCheckpoint` 又是 `BTreeMap<PartitionId, Position>` 的包装。三层 map 对应三层身份：索引 → source → partition。这个结构决定了位点推进只能是"按 source 定位、按 partition 逐个应用"。

`PartitionId` 是对 `Arc<String>` 的包装，既可以是 Kafka 分区号，也可以是 ingest API 的队列号。`From<u64>` 把数字格式化成 20 位左补零的字符串，这样字符串排序与数值排序一致——位点 map 用 `BTreeMap` 就能按分区号稳定迭代。位点之所以用字符串而不是整数，是因为不同 source 的"位置"含义不同：文件 source 用字节偏移，Kafka 用消息 offset，ingest API 用队列 offset；`Position` 枚举用 `Beginning`、`Offset`、`Eof` 三档统一承载，排序时 `Beginning < Offset < Eof`，让"分区读到末尾"成为一个可取值的确定状态。

`Represented as (from, to]` 的区间语义还有一处细节：`TryFrom<Range<u64>>` 把 Rust 的 `[start, end)` 转成 `(start-1, end-1]`，因为位点记的是"最后处理的那条"而不是"下一条的起点"。这就是为什么 delta 里 `from` 与 `to` 都能用 `Position::Beginning` 表达"从最开始"或"到最开始（空区间）"——理解这个换算，才能读懂为什么位点能精确回到分片级而不是粗略地停在批次边界。

<figure class="wiki-viz" data-viz="quickwit-publish-sequence" data-kind="sequence-diagram" data-title="uploader 到 publisher 到 metastore 的发布时序：位点校验与状态变更在同一 mutate 内完成"></figure>

## 怎么实现的

### 第一步：uploader 先 stage 再上传

`Uploader` actor 处理一批打包好的 split。它先调用 `prepare_split_for_upload` 把每个 `PackagedSplit` 变成 `SplitMetadata` 与上传载荷，然后构造 `StageSplitsRequest::try_from_splits_metadata(index_uid, split_metadata_list)`，调用 `metastore.stage_splits`。只有 stage 成功后，它才逐份调用 `upload_split` 把正文传到 split store。

这里有个容易看错的顺序：stage 在上传之前。也就是说 metastore 里先出现一条 staged 记录，正文文件随后才到位。之所以安全，是因为 staged 对查询不可见——即便上传中途进程崩溃，那条 staged 记录也不会污染查询结果，只会成为待回收的孤儿。stage 请求里带了完整的 `SplitMetadata`（含 `footer_offsets`），所以发布后查询能立刻打开它，没有补写元数据的窗口。

### 第二步：make_publish_operation 汇总变更

上传完成后，uploader 调 `make_publish_operation`，把 index_uid、新 split 列表、`checkpoint_delta_opt`、`publish_lock`、`merge_task_opt` 打包成一个 `SplitsUpdate` 发给 publisher（或 sequencer）。`checkpoint_delta_opt` 是 indexer 一路累积下来的：文档处理器给每批文档记录 `(from, to]` 分区增量，indexer 用 `extend` 把它们串起来，直到这里才随 split 一起发出。位点和 split 在这一步被绑进同一个消息，后面再也不分开。

### 第三步：publisher 串行化发布

`Publisher` 收到 `SplitsUpdate` 后先序列化位点 delta（`serialize_checkpoint_delta`），再 `publish_lock.acquire()` 拿发布锁。锁的作用是串行化同一 source 的发布，防止两个批次乱序推进位点。拿到锁后，`publish_with_retry` 在重试闭包里构造 `PublishSplitsRequest`——注意请求是在闭包内构造的，每次重试都会重新读 `publish_token`，这样 token 更新后重试能拿到新值。构造完调用 `metastore.publish_splits`。

发布成功后，publisher 记录已发布 split 的指标，`suggest_truncate` 通知 source 可以截断已确认位点之前的数据。如果失败且错误是 `is_invalid_publish_token`，它会 `terminate_pipeline`——token 失效意味着位点契约已经破裂，继续重试没有意义，必须让整条流水线重启重新对齐。

### 第四步：metastore 把三件事合成一次 mutate

file_backed 后端的 `publish_splits` 用 `self.mutate(&index_uid, |index| { ... })` 包住整个操作。闭包里依次做三件事：其一，校验并应用 checkpoint delta（`try_apply_delta` 或 shard API 的 `try_apply_delta_v2`）；其二，`mark_splits_as_published_helper(staged_split_ids)`；其三，`mark_splits_for_deletion(replaced_split_ids, &[SplitState::Published], true)`。闭包返回 `MutationOccurred::Yes`，`mutate` 统一把新的索引状态序列化成 manifest 写回存储。

这一步是整页最重要的因果链：因为三件事在同一个闭包、同一次 manifest 写入里，崩溃要么发生在写之前（三件都没发生），要么发生在写之后（三件都发生）。不存在"位点推进了但 split 没可见"的半状态。Postgres 后端走的是事务，语义等价——`publish_splits` 里更新 index metadata 的 checkpoint 与更新 splits 表在同一个事务里。

### 第五步：mark_splits_as_published_helper 的严格前置

这个 helper 只接受处于 `Staged` 的 split。它逐个查 `self.splits.get_mut`，如果状态是 `Staged` 就改成 `Published`、刷新 `update_timestamp`、填上 `publish_timestamp`；否则记入 `split_not_staged_ids`。遍历结束后，若有找不到的 split 返回 `NotFound`，若有状态不对的返回 `FailedPrecondition`"splits are not staged"。这条严格前置意味着重复发布同一个 split 会被拒绝——发布不是幂等的"设为可见"，而是"从 staged 跃迁到 published"。

### 第六步：被替换 split 的语义

`mark_splits_for_deletion` 只接受 `Published` 状态的被替换 split（注意参数 `&[SplitState::Published]` 和 `return_error_on_splits_not_found = true`）。它在 file_backed 实现里把状态改成 `MarkedForDeletion`、刷新 `update_timestamp`；已经是 `MarkedForDeletion` 的则跳过。若传入的 split 处于不可删除状态，返回 `FailedPrecondition`"splits are not deletable"。

为什么被替换的必须是 `Published`？因为只有已发布的 split 才可能出现在查询计划里、才有"被替换"的意义。一个 staged split 不应该出现在 `replaced_split_ids` 里——它根本没被搜到过。这个约束把状态机的单向性又加固了一层。

### 第七步：位点兼容性的比较细节

`SourceCheckpoint::check_compatibility` 对每个 delta 分区做三分比较。当前位点与 delta 起点相等，兼容（正常衔接）；当前位点小于 delta 起点，兼容但 warn（"some positions were skipped"）——例如 Kafka 分区超过保留期后位点被跳过；当前位点大于 delta 起点，返回 `IncompatibleCheckpointDelta`，错误信息里同时给出 `partition_position`（当前，inclusive）和 `delta_from_position`（delta 起点，exclusive）。

`try_apply_delta` 先跑 `check_compatibility`，通过后才逐个 `insert(partition_id, partition_position.to)`。注释明确写着不兼容时"returns an error without modifying the original checkpoint"。这条"先校验后写入"的顺序，是位点不会越过未确认数据的直接保证——不合法的 delta 连一个分区都不会写入。

### 第八步：分片 API 源的额外门禁

对启用 shard API 的 source，`publish_splits` 走 `try_apply_delta_v2`，它要求 `publish_token_opt` 必须存在，否则返回 `InvalidArgument`"publish token is required for publishing splits for source"。这个 token 由摄取服务给出，代表"这批位点已被摄取侧确认"。普通 source（如文件、Kafka）没有这道门禁，直接走 `try_apply_delta`。两条路径共用同一个 `mutate` 闭包，所以原子性对两类 source 都成立。

### 第九步：失败重试为什么不会重复数据

综合以上几步看一次失败重试。第一次发布：位点 delta `(10, 20]` 应用成功、split A 标为 published，但 manifest 写入前的进程崩溃让整个世界回滚——A 还是 staged、位点还在 10。重试时同样的 delta 再次应用，兼容性检查通过，一切正常。若第一次已经完整提交，重试时 split A 已是 `Published`，`mark_splits_as_published_helper` 会返回 `FailedPrecondition`——publisher 会把这次当作失败处理，但位点不会二次推进（因为整次 mutate 在状态检查处失败、不落盘）。

### 第十步：从状态机看崩溃重放

崩溃重放的核心不变量是：位点与 split 可见性共享一次持久化。metastore 的 manifest 是原子替换的——`mutate` 写好新 manifest 后一次落盘，没有"写了一半的 manifest"。因此重启后读到的永远是某个完整快照：要么 staged + 旧位点，要么 published + 新位点。查询端只看 published，摄取端只看位点，两边从不同时前进一步。这就是 Quickwit 能在对象存储 + 无事务文件系统上做到"不丢不重"的机制根基。

<figure class="wiki-viz" data-viz="quickwit-staged-cleanup" data-kind="flow-chart" data-title="发布失败的清理分支：staged split 经 MarkedForDeletion 被 GC 回收"></figure>

## 一次操作里数据怎么变

跟踪一批 200 个文档从摄入到发布，只盯五个量：split 状态、对象存储上的文件、`update_timestamp`/`publish_timestamp`、checkpoint 位点、查询可见性。

| 步 | 动作 | split 状态 | 文件 | 时间戳 | checkpoint | 查询可见 |
|---|---|---|---|---|---|---|
| 0 | 文档进 indexer | — | 无 | — | 分区 p: 10 | 否 |
| 1 | 打包并 stage | `Staged` | 尚未上传 | update=now, publish=None | p: 10 | 否 |
| 2 | 上传正文 | `Staged` | 1 个 .split | 不变 | p: 10 | 否 |
| 3 | 发布（原子） | `Published` | 1 个 .split | update=now, publish=now | p: 20 | 是 |
| 4 | 被新 split 替换 | `MarkedForDeletion` | 2 个 .split | update=now | p: 20 | 否（旧） |
| 5 | GC 清理 | 记录删除 | 1 个 .split | — | p: 20 | 否 |

### 第 1 步：stage 先于文件存在

`stage_split` 写入一条 `Staged` 记录，`publish_timestamp` 留空。此时对象存储上还没有 `.split` 文件。这个"记录先于文件"的顺序看似危险，但因为查询只认 `Published`，staged 记录对读取路径完全隐形。它的作用是在 metastore 里占一个位置，让后续上传有明确的归属。

### 第 2 步：上传不改状态

`upload_split` 把正文写到 split store，但 split 状态仍是 `Staged`。这一步失败时，kill switch 会让流水线退出，staged 记录留下但不会可见。上传用的 `metadata` 就是 stage 时登记的那份，`footer_offsets` 与之严格一致——发布后查询拿到的元数据和文件是对得上的。

### 第 3 步：一次 mutate 改三处

发布闭包里 checkpoint 从 10 推进到 20、split 从 staged 变 published、`publish_timestamp` 从 None 变成 now。三处改动写进同一个 manifest。查询端下一次 `list_relevant_splits` 就会带上这个 split，摄取端下一次 `fetch_checkpoint` 就会从 20 继续。两边看到的是同一个快照。

### 第 4 步：替换产生待删态

当合并或后续写入生成新 split 取代它时，`replaced_split_ids` 触发 `mark_splits_for_deletion`，状态变成 `MarkedForDeletion`。文件还在，宽限期内在途查询仍能读完；位点不动——位点只随发布推进，删除不回退位点。

### 第 5 步：GC 是唯一删文件的动作

GC 确认没有在途引用后删除 `.split` 文件和 metastore 记录。至此整个生命周期完成。注意全程没有任何一次对已发布 split 正文的写入——这正是不可变设计的兑现。

### 位点与状态的两条时间线互不越过

把状态列和位点列并排看：状态在 stage 时先走一步（Staged，位点不动），在 publish 时两者同时走一步（Published，位点从 10 到 20），在替换时状态单独走一步（MarkedForDeletion，位点不动）。两条时间线只在 publish 这一刻对齐，其余时刻各自独立。这正是"读端只看状态、摄取端只看位点"得以并发运行的原因——它们不需要互相加锁，只需要相信 publish 那一刻的原子快照。如果未来排查"查询看到了数据但位点没推进"这类问题，第一现场就是这次 mutate 是否完整落盘。

## 关键取舍

### 取舍一：原子发布 vs. 分两步提交

把"改状态"和"推进位点"拆成两次 metastore 调用会让实现更简单，但会留下半状态窗口：进程在两次调用之间崩溃，数据要么重复要么丢失。Quickwit 选择把它们塞进一次 `mutate`，代价是 metastore 的写路径更复杂（一个闭包里做三件事、要处理 `use_shard_api` 分支），收益是不变量从"调用方小心"变成"存储层保证"。

### 取舍二：stage 在上传之前 vs. 之后

先上传再 stage 也能保证可见性，但那样上传过程中 metastore 对这批 split 一无所知，失败后难以统计和回收。先 stage 让每次上传都有明确的元数据归属，代价是 metastore 里会短暂存在"有记录无文件"的 staged split——查询不可见所以无害，回收路径也能处理。

### 取舍三：严格前置 vs. 幂等发布

`mark_splits_as_published_helper` 拒绝重复发布（非 staged 就报错），而不是"已经是 published 就当成功"。这让状态机保持单向、让重试的失败显式可见，代价是 publisher 必须把"已发布"类错误当作终态而非可重试错误。对位点一致性而言，显式失败比静默成功更安全。

### 取舍四：delta 带起点 vs. 只带终点

`PartitionDelta` 同时记 `from` 与 `to`，只记终点会让 metastore 无法判断一个 delta 是否落在当前位点之前，也就无法防御重复应用。多存一个起点的代价是 delta 体积翻倍、需要维护链式衔接（`record_partition_delta` 要求相邻 delta 首尾相接），收益是重复摄入在元数据层就被拦住。

## 边界与常见误解

**误解一：以为 staged split 能被搜到。** 查询侧 `list_relevant_splits` 明确只取 `Published`。staged 文件即使已经在对象存储里，也完全不进入搜索计划。

**误解二：以为发布时先把 split 标可见、再推进位点。** 实际在 file_backed 的 `publish_splits` 里，位点 delta 的校验与应用在前，`mark_splits_as_published_helper` 在后——但两者在同一个 `mutate` 闭包里，是一次原子写，顺序只影响错误分支，不产生可见的中间态。

**误解三：以为位点推进可以跳过检查。** `check_compatibility` 发现 delta 起点早于当前位点就返回 `IncompatibleCheckpointDelta`，`try_apply_delta` 不修改任何分区。只有"起点不早于当前位置"的 delta 才会被应用。

**误解四：以为 mark_splits_for_deletion 只处理已发布 split。** file_backed 后端传入的可删状态包含 `Staged`、`Published`、`MarkedForDeletion` 三态；但发布路径里传的是 `&[SplitState::Published]`，所以"被替换"场景只接受已发布的 split。

**误解五：以为 `publish_timestamp` 在 stage 时就有值。** `stage_split` 写的是 `publish_timestamp: None`，只有 `mark_splits_as_published_helper` 才填 `Some(now)`。它是区分"已上传"与"已可见"的时间证据。

**误解六：以为所有 source 发布都要 publish token。** 只有 `use_shard_api(&source.source_params)` 为真的 source 才要求 `publish_token_opt`；文件、Kafka 等 source 直接走 `checkpoint.try_apply_delta`。

**误解七：以为位点 delta 必须首尾严格相接。** `try_apply_delta` 接受有间隙的 delta——当前位点小于 delta 起点时会 warn 而不报错（例如 Kafka 超过保留期后的跳位），只有 delta 起点早于当前位点才判不兼容。相比之下，delta 内部的 `record_partition_delta` 拼接才要求严格相接。

**误解八：以为 `SplitState` 会直接控制物理删除。** 三态只决定逻辑可见性，`MarkedForDeletion` 之后文件仍然留在对象存储里，真正删文件的是 GC 走完租约期后的动作。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-metastore/src/split_metadata.rs` | `SplitState` | 三态枚举与历史别名 |
| `quickwit/quickwit-metastore/src/metastore/file_backed/file_backed_index/mod.rs` | `stage_split` | staged 登记与防御性前置 |
| `quickwit/quickwit-metastore/src/metastore/file_backed/file_backed_index/mod.rs` | `publish_splits` | 位点应用 + 状态变更的闭包 |
| `quickwit/quickwit-metastore/src/metastore/file_backed/file_backed_index/mod.rs` | `mark_splits_as_published_helper` | staged→published 的严格跃迁 |
| `quickwit/quickwit-metastore/src/metastore/file_backed/mod.rs` | `mutate` | 把闭包结果一次落 manifest |
| `quickwit/quickwit-proto/protos/quickwit/metastore.proto` | `PublishSplitsRequest` | 发布请求字段（split id + 位点 delta + token） |
| `quickwit/quickwit-indexing/src/actors/uploader.rs` | `StageSplitsRequest` | stage 先于上传的调用点 |
| `quickwit/quickwit-indexing/src/actors/publisher.rs` | `publish_with_retry` | 带 token 重读的重试发布 |

## 参考

- [Quickwit 官方仓库](https://github.com/quickwit-oss/quickwit)：`SplitState`、`publish_splits`、`IndexCheckpointDelta` 等符号的出处。
- [Quickwit 架构概览](https://quickwit.io/docs/overview/architecture)：索引、metastore 与摄取位点如何协作。
- [Quickwit Metastore 设计](https://quickwit.io/docs/internals/metastore)：manifest 原子写入与 checkpoint 语义。

## 与主核 / AI 的关系

主核的事务系统用 WAL + 提交记录保证"提交即持久"；Quickwit 在对象存储上没有跨文件事务，于是把关联的变更塞进一次 manifest 原子写。五条工程启示：

1. **相关联的状态要同一次落盘。** 位点与 split 可见性分两次写就会留出半状态窗口；塞进一个 `mutate` 闭包把不变量交给存储层。
2. **中间态是并发安全的廉价工具。** `Staged` 让"文件已到位"和"数据可见"分离，上传失败也不会污染查询。
3. **增量要带期望起点。** `PartitionDelta.from` 让重复应用和落后 delta 在元数据层就被识别，比靠调用方去重可靠。
4. **拒绝幂等有时更安全。** 重复发布显式报错，让重试的异常被看见，而不是静默吞掉可能的不一致。
5. **给 agent 设计状态机时先划清可见性边界。** 把"内部已完成"与"对外可见"拆成两个状态，失败清理和重启恢复都会简单得多。
