---
project: quickwit
feature: split-recovery
title: Split 恢复：从 checkpoint 位点与 bundle 内嵌元数据重建索引状态
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-indexing/src/source/mod.rs
    symbols: [SourceRuntime, fetch_checkpoint, SourceActor, AssignShards]
  - path: quickwit/quickwit-indexing/src/source/file_source.rs
    symbols: [FileSourceFactory, typed_create_source, position_for_partition, ObjectUriBatchReader]
  - path: quickwit/quickwit-indexing/src/split_recovery_tests.rs
    symbols: [recover_and_publish_split, test_recover_split_from_bundle_and_publish_it, test_recover_merged_split_from_bundle_and_publish_it]
  - path: quickwit/quickwit-metastore/src/split_metadata.rs
    symbols: [SplitMetadata, try_from_recovery_metadata, footer_offsets, SplitMaturity]
  - path: quickwit/quickwit-storage/src/bundle_storage.rs
    symbols: [BundleStorage, open_from_storage, get_all]
  - path: quickwit/quickwit-common/src/shared_consts.rs
    symbols: [SPLIT_RECOVERY_METADATA_FILE_NAME]
  - path: quickwit/quickwit-proto/protos/quickwit/metastore.proto
    symbols: [SplitRecoveryMetadata, StageSplitsRequest, PublishSplitsRequest]
---

# Split 恢复：从 checkpoint 位点与 bundle 内嵌元数据重建索引状态

## 先讲个场景

一个索引节点跑到一半突然断电。重启之后，`IndexingService` 会按控制面的分配重新派生索引管道，但一个新进程的内存里什么都没有：source 不知道上次读到哪，indexer 的内存索引没了，uploader 里在途的批次也没了。如果它从头开始读，就会把已经写进 split 的文档再索引一遍；如果它什么都不读，位点之后的文档就永久丢失。

真实答案是两件事的组合。第一，**消费位点不在内存里**——`SourceRuntime::fetch_checkpoint` 每次都从 metastore 拿当前 `SourceCheckpoint`，source 用它定位到 `(PartitionId -> Position)`，从那个位置继续读。第二，**已发布的 split 也不在内存里**——它们在对象存储上是不可变的 `.split` 文件，metastore 里保留着它们的 `SplitMetadata`。所以「恢复」在 quickwit 里不是一个叫 `recover` 的大函数，而是「重建内存态、复用外部权威状态」的一组动作：metastore 的 checkpoint 与 split 列表是权威，本地内存是可丢弃的缓存。

还有一条更深的自愈路径：如果连 metastore 都丢了，bundle 自己带着一份 `SplitRecoveryMetadata`，能从文件里把 `SplitMetadata` 重建出来再重新登记。这一页把这两条恢复路径讲清楚——前者是节点重启的常规路径，后者是元数据灾难恢复的路径，并说明它们的边界在哪里：哪些状态丢了还能补回，哪些永远回不来。

## 一句话职责

节点重启后，`SourceRuntime::fetch_checkpoint` 从 metastore 取回每个 source 的 `SourceCheckpoint`，各 source 用 `position_for_partition` 定位到上次位点继续拉取，从而不重复索引；与此同时，已经发布的 split 保留在 metastore 与对象存储里无需重建，而万一 metastore 记录丢失，bundle 尾部的 `SplitRecoveryMetadata` 可通过 `SplitMetadata::try_from_recovery_metadata` 把 split 元数据重建出来并重新 stage、publish。

## 机制是什么

### 恢复的权威状态只有两处：metastore 与不可变 split

先看清楚「什么算状态」。source 的消费进度是 `SourceCheckpoint`，一个 `(PartitionId -> Position)` 映射；它随每次 `PublishSplits` 在一个事务里推进，存在 metastore 里。split 的元数据（`SplitMetadata`，含文档数、时间范围、tag、footer 偏移、成熟度、删除水位）也存在 metastore 里。split 的字节是不可变的 `.split` 文件，存在对象存储里。三样东西都不在新节点的内存中——这正是恢复能成立的前提。**内存里唯一重要的东西是「还没提交的那一批」**：indexer 的内存段、uploader 的在途批次、尚未 publish 的 staged split 元数据。这些在崩溃时丢失，而它们的共同特征是「位点还没推进」——因此重放会重新产生它们，不会漏数据。

### checkpoint 是「已确认处理到哪」的水位线

`source/mod.rs` 的模块注释把 exactly-once 策略写得很清楚：消息按分区排序、每个分区内有唯一位置；一批文档的处理结果可以完全表示成一个 checkpoint；新 split 发布时与 checkpoint 更新原子地一起提交；**「If the indexing pipeline is restarted, the source will simply be recreated with that checkpoint」**。这句话就是常规恢复的全部契约：source 是被「重建」的，不是被「延续」的，而重建的输入只有 checkpoint。位点之后的数据会被重新读、重新索引；位点之前的数据因为已经原子地随 split 发布，不会被重复处理。

### 恢复先定位已完成位点，再决定从哪里续读

`fetch_checkpoint` 的实现是一次 `index_metadata` 调用：取回 `IndexMetadata`，再从里面按 `source_id()` 找 `source_checkpoint`。找不到就返回 `MetastoreError::Internal`——这条错误说明「这个 source 在 metastore 里没有位点记录」，通常意味着索引配置有问题，而不是「从零开始」。找到之后，各 source 按自己的分区语义定位：`FileSourceFactory::typed_create_source` 里，文件路径就是 `PartitionId`，用 `position_for_partition` 取出该分区的位置，`unwrap_or_default()` 表示没记录就从分区起点开始，然后把这个位置交给 `ObjectUriBatchReader::try_new`，后者从该字节偏移继续读。整个过程是「先定位位点，再从位点续读」，不存在「扫一遍看哪些 split 已经有」这种事后去重。

<figure class="wiki-viz" data-viz="quickwit-recovery-checkpoint-trace" data-kind="trace-path" data-title="恢复时从 checkpoint 到 split 列表的读取轨迹"></figure>

### bundle 内嵌的恢复元数据是第二道保险

上传前，`Uploader::create_split_recovery_metadata` 把 `SplitMetadata` 里那些「重建所需」的字段抽出来，序列化成 `SplitRecoveryMetadata` 并写进 bundle 的固定文件 `SPLIT_RECOVERY_METADATA_FILE_NAME`（常量值是 `"split_recovery_metadata"`）。这份记录包括 split_id、index_uid、source_id、node_id、doc_mapping_uid、partition_id、num_docs、时间范围、tag、delete_opstamp、num_merge_ops、父 split id 列表，以及成熟期的毫秒表示。注意它**不包含** `footer_offsets`——因为 footer 偏移只有把 bundle 字节拼起来才算得出来，恢复时从 bundle 里现场读取。

反向操作是 `SplitMetadata::try_from_recovery_metadata(recovery_metadata, footer_offsets)`：它校验时间范围（起止必须成对且 start ≤ end）、校验 footer 偏移非空、把成熟期毫秒还原成 `SplitMaturity::Mature` 或 `Immature`，再把所有字段组装回一个 `SplitMetadata`，同时返回父 split id 列表。这个函数在 `split_recovery_tests.rs` 的 `recover_and_publish_split` 里被完整走了一遍，是「元数据库全丢也能自愈」这条承诺的可执行规格。

### 恢复的边界：什么丢得、什么丢不得

崩溃前后对比一下最清楚。`SourceActor` 的内存读缓冲、`Indexer` 的未提交内存段、`Uploader` 的在途任务、`Publisher` 里还没发出去的 `SplitsUpdate`——这些都丢了，但它们的共同点是位点没推进，重放会自然补回。metastore 里 `Published` 的 split、对象存储里的 bundle、checkpoint 水位——这些都还在，是恢复的锚点。唯一尴尬的中间态是「stage 了但没 publish」的 split：文件可能已经上传，metastore 里是 `Staged`，搜索看不到它；GC 按宽限期回收它，下次重放重新生成一份，不会污染查询结果。流程上，「文件存在但 metastore 没登记」被 stage-before-upload 的顺序挡住了，因此不会留下无主文件。

<figure class="wiki-viz" data-viz="quickwit-recovery-crash-boundary" data-kind="state-diff" data-title="崩溃前后索引任务状态与数据的变化"></figure>

### 它不解决什么

恢复**不保证**「同一个 split 被原样重建」——位点之后的文档会被重新索引成新的 split（新 ULID），而不是把崩溃前的半成品续完。**不保证**未提交数据零丢失——只保证「位点之前的数据不丢」，位点之后到崩溃之间的那一段会被重放。**不替代** metastore 备份——bundle 内嵌恢复元数据能重建单条 split 的元数据，但索引级配置、source 列表、删除任务这些仍需从 metastore 或配置恢复。**不处理** source 分区本身的拓扑变化——`AssignShards` 重新分配分片属于控制面职责，本页只讲「拿到分配之后怎么从位点续读」。

### 上下游是谁

上游是 `IndexingService` 重新派生的 `IndexingPipeline` 与控制面下发的 `AssignShards`。下游是 `ObjectUriBatchReader`（从位点续读文件）与 metastore 的 `list_splits` / `index_metadata`。邻居是 f16 的 `Publisher`——恢复后的第一批 publish 仍然走同一条原子提交链路，checkpoint 由它推进。

## 数据结构长什么样

### SourceCheckpoint：分区到位置的映射

`SourceCheckpoint` 的内部是 `HashMap<PartitionId, Position>`，对外提供 `position_for_partition` 与 `per_partition`。恢复时只需要「这个分区上次到哪」这一条信息，所以 `position_for_partition` 返回的 `Option<&Position>` 直接决定了 reader 的起始偏移。`Position` 有 `Beginning` / `Offset` / `Eof` 等形态，文件源默认从 `unwrap_or_default()` 得到的位置开始——这个默认值就是分区起点，语义是「没有记录就从头读」。

### SplitRecoveryMetadata 的十六个字段

| 字段 | 来源 | 恢复时怎么用 |
|---|---|---|
| `split_id` / `index_uid` / `source_id` / `node_id` | `SplitMetadata` 同名 | 重建身份与归属 |
| `doc_mapping_uid` | 同上 | 让读端按同一份映射解释字段 |
| `partition_id` | 同上 | 归属哪个分区 |
| `num_docs` / `uncompressed_docs_size_bytes` | 同上 | 搜索计划估算代价 |
| `time_range_start_inclusive` / `end` | `time_range` | 还原为 `RangeInclusive`，时间裁剪用 |
| `create_timestamp` / `tags` | 同名 | 过滤与排序 |
| `delete_opstamp` / `num_merge_ops` | 同名 | 删除水位与合并代数 |
| `parent_split_ids` | `replaced_split_ids` | 让合并/删除的血缘可追 |
| `maturation_period_millis` | `SplitMaturity` | 还原成熟度，`None` 即成熟 |

对照 metastore 里的 `SplitMetadata`，恢复记录唯一少的是 `footer_offsets`——它由 `BundleStorage::open_from_storage` 打开 bundle 时现场算出来，作为 `try_from_recovery_metadata` 的第二个参数传进去。这种「能现场算的就不存」减小了内嵌记录的体积，也避免了一个不一致源。

### `try_from_recovery_metadata` 的三道校验

第一道，时间范围必须成对：`(Some, Some)` 且 start ≤ end 才合成 `Some(start..=end)`；`(None, None)` 合成 `None`；只有一边、或 start > end，都 `bail!`。第二道，`footer_offsets` 不能为空——空范围意味着 bundle 没有可定位的尾部，恢复出来的 split 打开就会失败。第三道，必填身份字段：`index_uid` 与 `doc_mapping_uid` 是 `Option`，缺失就报错。三道校验都过，才返回 `(SplitMetadata, Vec<SplitId>)`。这些校验的测试在 `uploader.rs` 的 `test_split_recovery_metadata_preserves_maturity` 里：1500 毫秒的未成熟期能被原样还原，成熟 split 的 `maturation_period_millis` 是 `None`。

### `SourceCheckpoint` 在恢复中的三重身份

`SourceCheckpoint` 在这里同时扮演三个角色。其一，它是**进度**：每个分区一个 `Position`，合起来表示「这批 source 已确认消费到哪」。其二，它是**幂等键**：`try_apply_delta` 用它与新到的 `SourceCheckpointDelta` 比对，不兼容就拒绝，从而让重放的批次不会把位点推回过去。其三，它是**新节点的启动参数**：`fetch_checkpoint` 取回它之后，`SourceActor` 才构造得出 reader——没有位点，source 连从哪读都不知道。这三重身份解释了为什么位点必须存在 metastore 而非随 split 文件走：split 可以有成百上千个，而位点是「这一条 source 到目前为止」的单一事实，必须由能原子更新的元数据服务持有。

### `SplitMaturity` 为什么也要能恢复

成熟度不是可有可无的装饰字段：merge planner 用 `retain_immature` 只挑未成熟的 split 做合并，搜索侧也有对应的裁剪。`maturation_period_millis` 用 `Option` 表达「有值即未成熟、时长多少；无值即成熟」，恢复时 `try_from_recovery_metadata` 把有值分支还原成 `SplitMaturity::Immature { maturation_period: Duration::from_millis(...) }`，无值分支还原成 `SplitMaturity::Mature`。`test_split_recovery_metadata_preserves_maturity` 专门断言 1500 毫秒的未成熟期能被原样带回——如果这一字段丢了，恢复出来的 split 会被当成成熟、立刻进入合并候选，行为与崩溃前不一致。

### `recover_and_publish_split`：把重建走成一条闭环

`split_recovery_tests.rs` 里的这个辅助函数把恢复步骤钉得很死：先 `BundleStorage::open_from_storage(storage, split_path)` 拿到 bundle 与 footer 偏移；再用 `get_all(Path::new(SPLIT_RECOVERY_METADATA_FILE_NAME))` 读出序列化记录；`SplitRecoveryMetadata::deserialize` 解出结构；`try_from_recovery_metadata` 还原元数据并断言与原始元数据相等；接着**模拟 metastore 丢失**——新建一个 `FileBackedMetastore`，在里面 create index 拿到全新的 `index_uid`，把恢复出来的元数据 `index_uid` 显式改成新 uid；然后 `stage_splits`、`publish_splits`，最后 `list_splits` 断言结果只有一条、状态是 `Published`、元数据与恢复出来的完全一致。这段流程说明恢复不是「读出来看看」，而是「读出来重新登记并发布」。

## 怎么实现的

### 第一步：节点重启，管道被重新派生

崩溃后，`IndexingService` 在 supervise 循环里发现管道失败或进程重启后按控制面分配重新 `spawn_indexing_pipeline`。新管道里的 `SourceActor` 是全新的对象，没有上一代的任何内存状态。它能拿到的输入只有 `PipelineId`（index_uid、source_id、pipeline_uid）与 metastore 客户端——恢复的全部依据就藏在这两样东西里。

### 第二步：source 初始化时拉取 checkpoint

各 source 的工厂在 `typed_create_source` 里调 `source_runtime.fetch_checkpoint().await?`。`SourceRuntime` 把它转成一次 `IndexMetadataRequest::for_index_uid(index_uid)` 调用，取回 `IndexMetadata` 后再 `source_checkpoint(self.source_id())` 找对应 source 的位点。找到就返回；找不到就返回 `MetastoreError::Internal`，消息里带着 index 与 source 名字——这是一种「配置错误」信号，而不是「从零开始」的兜底。

### 第三步：按分区定位起始位置

文件源里，文件路径是分区 id，`position_for_partition(&partition_id).cloned().unwrap_or_default()` 得到起始位置。这个位置交给 `ObjectUriBatchReader::try_new(storage_resolver, partition_id, file_uri, position)`，reader 从该偏移开始构造批次。其它 source 各有自己的分区语义：Kafka 用 topic partition + offset， ingest source 用 shard，但共同点都是「从 metastore 的 checkpoint 里找位置，而不是自己记」。这一段是 f04 讲的 checkpoint 机制在恢复场景的直接落地。

### 第四步：从位点续读，的第一批照常走完整链路

reader 发出的 `RawDocBatch` 带着 `checkpoint_delta`，经过 `DocProcessor`、`Indexer`、`IndexSerializer`、`Packager`、`Uploader` 一路处理，最后 `Publisher` 在一次 `PublishSplits` 里把新 split 发布并推进位点。这一步与正常运行完全相同——**恢复没有专用的写入路径**，区别只在于起点来自 metastore 而不是内存里的读游标。这也是为什么恢复逻辑很薄：把「从哪开始」这一个参数补上，其余流水线原样复用。

### 第五步：checkpoint 无洞保证不重复

因为 checkpoint 只在 `PublishSplits` 事务里推进，且 split 发布与位点推进是原子的，所以「位点之前的文档一定已经进了某个 `Published` split」是硬不变量。恢复时从位点续读，就不会再读到那些文档。反过来说，位点之后到崩溃之间的文档没有对应的已提交位点，会被重新读、重新索引成新 split——原先那批 staged split 因为是 `Staged` 而对搜索不可见，不会造成双份结果。

### 第六步：已有 split 不需要重建

metastore 里的 `Published` split 列表在崩溃前后不变，对象存储里的 bundle 也是不可变的。新节点打开 split 时走的是 f09 的 footer 偏移读取：一次范围请求拿尾部热区，再按需拉正文。恢复路径里没有任何「重新打开并修复旧 split」的动作——它们本来就是只读的，不存在修复的必要。需要重建的只有那些「位点没推进、元数据还没提交」的内存态。

### 第七步：元数据灾难恢复——从 bundle 读回内嵌记录

当 metastore 整个丢失时，常规恢复失效（没有 checkpoint 可读）。这时走第二道保险：`BundleStorage::open_from_storage` 打开对象存储上的 bundle，返回 `(split_bundle, hotcache, footer_offsets)`；`split_bundle.get_all(Path::new(SPLIT_RECOVERY_METADATA_FILE_NAME))` 读出内嵌的序列化记录；`SplitRecoveryMetadata::deserialize` 解出结构；`try_from_recovery_metadata(recovery_metadata, footer_offsets)` 把 footer 偏移与内嵌字段合成完整的 `SplitMetadata`。这条路径的前提是「对象存储还在」——它是最后一层保险，不是常规手段。

### 第八步：重新登记并发布

恢复出来的元数据要重新进 metastore 才会被搜索看到。`recover_and_publish_split` 里先新建一个 metastore（模拟全丢），`create_index` 得到新的 `index_uid`，把恢复元数据的 `index_uid` 改成新值（因为新建索引的 uid 必然不同），然后 `stage_splits(StageSplitsRequest::try_from_split_metadata(...))` 登记、`publish_splits(PublishSplitsRequest { staged_split_ids, ..})` 发布。最后 `list_splits` 验证状态与元数据。测试还覆盖了合并 split 的场景：`test_recover_merged_split_from_bundle_and_publish_it` 先让两个 split 合并成一个 `num_merge_ops == 1` 的 split，再从 bundle 恢复，断言返回的 `parent_split_ids` 与 metastore 里 `MarkedForDeletion` 的那两个父 split 一致——合并血缘能被完整带回。

<figure class="wiki-viz" data-viz="quickwit-recovery-bundle-steps" data-kind="step-machine" data-title="从 bundle 重建 split 元数据的五个步骤"></figure>

### 第九步：恢复不重放删除任务

删除任务的进度靠 `delete_opstamp` 水位表达，存在 split 元数据里。bundle 内嵌记录带上了 `delete_opstamp`，所以恢复出来的 split 保留它与删除任务的关系；但删除任务本身（谁是目标、什么条件）仍存在 metastore 的 delete task 表里。metastore 全丢时，janitor 会按水位重新规划——已完成的删除因为 split 的 opstamp 已更新而不会重复执行，这正是水位语义的价值。换句话说，恢复粒度是 split 级，不是「整个索引状态快照」级。

## 一次操作里数据怎么变

一次「节点崩溃 → 重启 → 恢复 → 发布第一批」的状态演变：

| 步 | checkpoint（metastore） | 内存读游标 | split（metastore） | 对象存储 |
|---|---|---|---|---|
| 0 崩溃前 | 位点 P | 读到 P 之后 X | 一批 `Published` + 一批 `Staged` | bundle 完整 |
| 1 崩溃 | 位点 P（不变） | 丢失 | `Published` 不变、`Staged` 保留 | bundle 完整 |
| 2 重启 | 位点 P | 尚未建立 | 同上 | 同上 |
| 3 `fetch_checkpoint` | 读到 P | — | — | — |
| 4 `position_for_partition` | — | 定位到 P | — | — |
| 5 续读 + 索引 | 仍是 P | 从 P 往前推进 | 新 split 仍在内存/暂存 | 新 bundle 出现 |
| 6 `PublishSplits` | P → P' | — | 新 split 变 `Published` | 新 bundle 完整 |

### 为什么位点 P 在续读期间不动

从表里可以看到，第 3 步到第 5 步之间 checkpoint 一直是 P。这不是遗漏，而是「提交闭环」的直接体现：位点只在 `PublishSplits` 事务里推进，新读到的文档在 `RawDocBatch` 里只是携带 `checkpoint_delta`，此刻还停留在 actor 链的内存与暂存文件中。如果此时再崩一次，恢复仍然从 P 开始，刚读的那一段会被重读——安全但浪费。换句话说，checkpoint 的推进频率等于发布频率，而不是等于读频率。索引器可以很频繁地产出批次，但只有经过完整流水线、被 uploader 传到对象存储并被 publisher 发布之后，位点才向前挪一步。这个频率差解释了为什么恢复后可能重读一小段数据，却永远不会丢掉位点之前的数据：两者是同一个事务的两个面，不存在「位点进了但数据没进」的中间状态。对于批量小、发布快的负载，这段重读窗口只有几秒；对于大批次、慢上传的负载，窗口可能更长，代价也更大——但换来的是恢复逻辑完全不需要判断某个 split 到底传到哪一步了。

### 三个值得记住的细节

第 1 步里 `Staged` split 的命运：文件可能已经上传，但位点没推进，搜索看不到。GC 会在宽限期后回收它，而恢复后的重放会生成一份新 split——重复的文件是「孤儿但不可见」，不会造成重复结果。第 3 步里 `fetch_checkpoint` 失败的情形：如果 metastore 里根本没有这个 source 的 checkpoint，返回的是 `MetastoreError::Internal` 而不是空站点——这让「配置错 source_id」在恢复阶段就暴露，而不是静默从头读。第 6 步里位点从 P 推到 P'：它覆盖的是「这次续读消费的位置」，而不是「崩溃前那批 staged split 的位置」——后者的文档会被重读，因此 P' 一定 ≥ 崩溃前的内存读位置。

### 从 bundle 恢复时的数据流

`BundleStorage::open_from_storage` → `get_all(split_recovery_metadata)` → `deserialize` → `try_from_recovery_metadata(..., footer_offsets)` → `SplitMetadata` + `parent_split_ids`。这五步里没有一步依赖旧 metastore：身份、字段、血缘全部来自 bundle 自身。唯一需要外部决定的是新的 `index_uid`——因为新建索引时 uid 会变，恢复代码必须显式把元数据的 `index_uid` 改成新值，否则 stage 会落到错误的索引下。

## 关键取舍

**checkpoint 水位 vs 扫已有 split 去重。** quickwit 选择前者：位点存在 metastore 里、随 split 原子推进，恢复时直接读。后者要在重启后扫描所有 split、提取每个文档的位置再和输入比对，代价高且难以处理乱序分区。水位的代价是「位点之前的 split 必须真的都发布成功」——这靠 f16 的原子提交保证。

**内存态可丢 vs 必须持久化。** indexer 的内存段、uploader 的在途任务都不持久化，崩溃就丢；换来的是写入路径没有额外的落盘开销。由于位点没推进，丢掉的那部分会被自然重放——用「重算」替代「持久化」，前提是重算便宜且幂等。

**bundle 内嵌恢复元数据 vs 只依赖 metastore。** 内嵌一份让 split 在元数据全丢时仍可自愈，代价是每个 bundle 多带一条记录、且恢复时要与 footer 偏移现场合成。这是把「元数据冗余」放在最可靠的介质（对象存储）上，用一点空间换灾难恢复能力。

**不重放未提交批次 vs 续完半成品。** 崩溃前的 staged split 不续完，直接让重放生成新 split，旧的交给 GC。这让恢复逻辑极简（不需要判断「这个 split 传到哪了」），代价是短暂存在不可见的孤儿文件——但因为它们不可见，对用户没有影响。

## 边界与常见误解

**误解一：以为恢复会把崩溃前的半成品 split 续完。** 不会。未提交的批次整个丢弃，位点之后的文档重新索引成新 split（新 ULID），旧的 staged split 由 GC 回收。

**误解二：以为 `fetch_checkpoint` 读的是 source 自己记的本地位点。** 不是。它读的是 metastore 里 `IndexMetadata` 的 `checkpoint`，按 `source_id()` 取对应分区映射——本地没有权威位点。

**误解三：以为没有 checkpoint 记录就从零开始读。** 不是。`fetch_checkpoint` 找不到记录时返回 `MetastoreError::Internal`，提示 index/source 配置有问题，不会静默从头读。只有 `position_for_partition` 在某个分区上没有记录时才用 `unwrap_or_default()` 从该分区起点读。

**误解四：以为恢复需要重新打开并修复已发布的 split。** 不需要。split 是不可变的，崩溃前后字节没变，metastore 的 `Published` 列表也没变，恢复路径里没有修复旧 split 的动作。

**误解五：以为 `SplitRecoveryMetadata` 里存了 footer 偏移。** 没有。它存的是身份、统计、时间范围、血缘、成熟度等字段；footer 偏移由 `BundleStorage::open_from_storage` 打开 bundle 时现场算出来，作为 `try_from_recovery_metadata` 的第二个参数。

**误解六：以为 bundle 恢复是常规重启路径。** 不是。常规重启靠 checkpoint + metastore 里的 split 列表；bundle 内嵌恢复元数据是 metastore 全丢时的最后一道保险，由 `split_recovery_tests.rs` 的测试覆盖。

**误解七：以为恢复出来的 split 直接就能查。** 不是。`try_from_recovery_metadata` 只还原出 `SplitMetadata` 对象，还必须 `stage_splits` 再 `publish_splits` 才会进入 `Published` 状态被 root 规划选中。

**误解八：以为恢复会重放删除任务的定义。** 不会。它只通过 `delete_opstamp` 水位保留 split 与删除进度关系；删除任务本身的定义仍在 metastore 里，metastore 全丢时由 janitor 按水位重新规划。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-indexing/src/source/mod.rs` | `fetch_checkpoint` / `SourceRuntime` | 从 metastore 取回 source 位点 |
| 同上 | `SourceActor` / `AssignShards` | 重建后的 source actor 与分片分配 |
| `quickwit/quickwit-indexing/src/source/file_source.rs` | `FileSourceFactory` / `typed_create_source` | 文件源用位点构造 reader |
| 同上 | `position_for_partition` / `ObjectUriBatchReader` | 分区定位与从偏移续读 |
| `quickwit/quickwit-indexing/src/split_recovery_tests.rs` | `recover_and_publish_split` | bundle 恢复的完整闭环测试 |
| `quickwit/quickwit-metastore/src/split_metadata.rs` | `try_from_recovery_metadata` | 内嵌记录 + footer 偏移合成元数据 |
| `quickwit/quickwit-storage/src/bundle_storage.rs` | `open_from_storage` / `get_all` | 打开 bundle 并读内嵌恢复文件 |
| `quickwit/quickwit-common/src/shared_consts.rs` | `SPLIT_RECOVERY_METADATA_FILE_NAME` | 内嵌恢复条目的固定文件名 |
| `quickwit/quickwit-proto/protos/quickwit/metastore.proto` | `SplitRecoveryMetadata` | 内嵌恢复记录的线格式 |

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`source/mod.rs` 的 checkpoint 注释、`split_recovery_tests.rs` 的恢复闭环测试。
- [Quickwit split 格式文档](https://github.com/quickwit-oss/quickwit/blob/main/docs/internals/split-format.md)：bundle 尾部内嵌恢复条目的布局。
- [Quickwit 架构文档：索引与恢复](https://quickwit.io/docs/overview/architecture)：source、split 与 metastore 的职责边界。

## 与主核 / AI 的关系

主核的恢复靠 WAL 重放：内存页丢了，从日志把已提交事务重新应用到磁盘页上，恢复点是 LSN。quickwit 的恢复靠水位重读：内存态丢了，从 metastore 取 checkpoint，然后从那个位置重新拉数据、重新生成不可变 split。对照这一页，四条工程启示：

1. **把「已确认到哪」做成独立、可查询的水位。** checkpoint 存在 metastore 里、随提交原子推进，恢复时一处读取就能定位全部分区。给 agent 设计长任务时，显式水位比「扫描产物推断进度」更简单、更可靠。

2. **让内存态可丢，前提是重算便宜且幂等。** quickwit 不持久化未提交批次，因为位点没推进，重放会自然补回。若重算代价高或不能幂等，就必须考虑把中间态落盘。

3. **把恢复所需的最小元数据放在最可靠的介质上。** bundle 内嵌的恢复记录随数据一起存在对象存储里，metastore 全丢也能重建单条 split。冗余放在哪一层，取决于哪一层最不容易同时失效。

4. **用测试把恢复闭环钉成可执行规格。** `recover_and_publish_split` 把「打开 bundle → 读内嵌记录 → 还原元数据 → 改 uid → stage → publish → 断言」写成一个函数，合并场景另有测试验证血缘。恢复逻辑平时不跑，更需要测试来保证它没烂掉。
