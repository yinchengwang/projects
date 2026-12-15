---
project: quickwit
feature: indexer-tantivy-write
title: Indexer 与 tantivy 写入：内存索引的增长、提交触发与 split 封口
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-indexing/src/actors/indexer.rs
    symbols: [Indexer, IndexerState, IndexingWorkbench, index_batch, get_or_create_workbench, get_or_create_indexed_split, send_to_serializer, OTHER_PARTITION_ID, CommitTrigger]
  - path: quickwit/quickwit-indexing/src/models/indexed_split.rs
    symbols: [IndexedSplitBuilder, IndexedSplit, new_in_dir, mem_usage, finalize, SingleSegmentIndexWriter]
  - path: quickwit/quickwit-config/src/index_config/mod.rs
    symbols: [IndexingSettings, IndexingResources, heap_size, split_num_docs_target, commit_timeout]
  - path: quickwit/quickwit-indexing/src/models/processed_doc.rs
    symbols: [ProcessedDoc, ProcessedDocBatch]
  - path: quickwit/quickwit-indexing/src/models/split_attrs.rs
    symbols: [SplitAttrs, num_docs, uncompressed_docs_size_in_bytes, time_range]
---

# Indexer 与 tantivy 写入：内存索引的增长、提交触发与 split 封口

## 先讲个场景

一批日志刚被 DocProcessor 转成 `ProcessedDoc`，每条都带着已经算好的分区键、时间戳与 tantivy 文档。现在的问题是：这些文档落在哪、什么时候能被搜到。如果你对着 metastore 查，这批文档此刻完全不存在——没有 split 记录，没有对象存储文件。它们甚至还没全部变成 tantivy 的段文件：索引器手里只有一个 `IndexingWorkbench`，里面按 `partition_id` 放着若干 `IndexedSplitBuilder`，每个 builder 持一个 `SingleSegmentIndexWriter`，文档一条条经 `add_document` 进去。

这里有个反直觉的点：默认配置下，"内存索引"并不等于全部字节都待在内存里。`IndexedSplitBuilder::new_in_dir` 默认把 tantivy writer 指向一个 mmap 支撑的临时目录（`ControlledDirectory`），只有显式设置 `QW_ENABLE_IN_MEMORY_INDEXING` 时才改用 `RamDirectory`。真正让这批文档"定型"的动作是 `finalize()`：它把 writer 刷完、写出 `meta.json`，产出一个 `tantivy::Index`，再交给下游 Packager。所以"攒够内存再落一个 split"里的"落"，讲的是**封口成一个不可变索引目录**，而不是"从内存搬到磁盘"这么简单。这一页讲清索引器如何按分区攒文档、三种提交触发如何决定何时封口、以及封口前后的目录状态差。

## 一句话职责

`Indexer` 是跑在 Blocking 运行时上的 actor：它维护一个可选的 `IndexingWorkbench`，按 `partition_id` 把 `ProcessedDoc` 投进各自的 `IndexedSplitBuilder`（超限分区兜到 `OTHER_PARTITION_ID`），逐条调 `index_writer.add_document` 并累加 `SplitAttrs` 统计；当内存用量、文档数或强制提交任一条件满足时，把整个 workbench 装进 `IndexedSplitBatchBuilder` 发给 `IndexSerializer` 封口。

## 机制是什么

### 它在流水线里的位置与职责边界

`DocProcessor → Indexer → IndexSerializer → Packager` 这条链上，索引器只做"写入内存段并维护统计"，不做封口、不写 `meta.json`、不上传、不发布。它的构造参数里有 `index_serializer_mailbox`（唯一出口）、`indexing_directory`（临时目录）、`indexing_settings`（阈值来源）、`doc_mapper`（拿 schema 与 tokenizer）、`metastore`（只为取 `last_delete_opstamp`）以及可选的限流器与协同索引周期。

它甚至不决定何时调用 `finalize`。提交决策散在三个地方：`index_batch` 末尾检查内存与文档数、`CommitTimeout` 消息处理超时、`on_drained_messages` 处理协同索引的排空。三条路最终都汇到同一个 `send_to_serializer(commit_trigger, ctx)`，由它把 workbench 整体取走（注意是 `take()`，不是 clone）。

### workbench：一次提交的原子单位

`IndexingWorkbench` 是 `Indexer` 的关键可变状态，包在一个 `Option` 里：没有文档时是 `None`，第一批文档到来时由 `get_or_create_workbench` 惰性创建。它持有 `indexed_splits: FnvHashMap<u64, IndexedSplitBuilder>`、`other_indexed_split_opt`、`checkpoint_delta`、`publish_lock`、`last_delete_opstamp`、`memory_usage: GaugeGuard` 与一个 `workbench_id: Ulid`。

把整个 workbench 作为提交单位，意味着同一批里的所有分区 split 要么一起进序列化器、要么一起不进。提交后 `checkpoint_delta` 也随批次下传，发布时和 split 一起原子生效——这是"位点不越过尚未落盘的文档"的保证。workbench 被 `take()` 后置为 `None`，下一批文档会创建一个新的 workbench 与新的 `workbench_id`。

### 按分区 builders 缓冲，而不是单队列

索引器内部没有一个"待提交文档队列"，而是 `FnvHashMap<u64, IndexedSplitBuilder>`：每个分区键对应一个独立的 tantivy writer 与临时目录。`get_or_create_indexed_split` 的行为是：分区已存在就复用对应 builder；不存在且未超 `max_num_partitions` 就新建一个；超出上限就统统塞进 `OTHER_PARTITION_ID` 的兜底 builder，并打一条 `warn!("Exceeding max_num_partition")`。所以索引器同时打开的段数与分区数同阶，上限由 doc mapper 决定。

<figure class="wiki-viz" data-viz="quickwit-indexer-split-builders" data-kind="collection-state" data-title="IndexingWorkbench 的按分区 builder 集合与内存计量"></figure>

### 一条文档的写入路径

`index_batch` 遍历 `ProcessedDocBatch.docs`，对每条文档做四件事：按 `partition` 取或建 builder；把 `num_bytes` 累加到 `split_attrs.uncompressed_docs_size_in_bytes`；用当前 `split_attrs.num_docs` 作为 tantivy 的 `DocId`（源码注释说明这个 doc id 在 split 内是局部的，且跨 ProcessedDocBatch 连续），随后 `num_docs += 1`；若配置了 fingerprinter 则把 `(fingerprint_opt, split_doc_id)` 推进 `DocIdClusterer`；若文档有时间戳则调 `record_timestamp` 扩展 `time_range`（新范围取 `min(start)` 与 `max(end)`）。最后在 `protect_zone` 内调 `index_writer.add_document(doc)`，并用 `mem_usage()` 的前后差值累计到 workbench 的 `memory_usage` gauge。

值得记的是：`num_docs` 在 `add_document` **之前**就递增了。如果 `add_document` 返回 Err，当前实现会让 actor 带着错误退出（整代管道重启），不会留下"num_docs 已加但文档没进"的中间状态继续服务。

### 三种提交触发

`CommitTrigger` 有六个变体：`MemoryLimit`、`NumDocsLimit`、`Timeout`、`ForceCommit`、`Drained`、`NoMoreDocs`。前两个在 `index_batch` 末尾判定：`memory_usage() >= resources.heap_size`（默认 `IndexingResources::default_heap_size()` 是 2 GB）触发 `MemoryLimit`；`num_docs_in_workbench >= split_num_docs_target`（默认 1000 万）触发 `NumDocsLimit`；批次的 `force_commit` 为 true 触发 `ForceCommit`。`CommitTimeout` 消息用 `workbench_id` 判定是否属于当前 workbench——旧 workbench 的超时消息会被忽略，避免误提交新批次。`on_drained_messages` 在协同索引排空时发 `Drained`，`finalize` 在正常退出时发 `NoMoreDocs`。

三个条件可以同时满足，此时会连续调用多次 `send_to_serializer`。但由于第一次调用就 `take()` 掉了 workbench，后续调用发现 `None` 直接返回——所以一次提交只会发出一个批次，不会重复。

<figure class="wiki-viz" data-viz="quickwit-indexer-memory-trigger" data-kind="step-machine" data-title="一批文档进入 Indexer 后内存索引的五步增长与提交判定"></figure>

### 为什么未提交的文档查不到

索引器只把 builder 发给序列化器，不直接让它们可搜。一个 split 要进入搜索视野，至少还要经过 `finalize()`（写出段文件与 `meta.json`）、Packager 打包、Uploader 上传与 stage、`Publisher` 的 `PublishSplits` 原子发布——在那之前 metastore 里没有这个 split 的 `Published` 状态，`list_relevant_splits` 根本不会把它列进查询计划。所以"未提交"在两层意义上是查不到的：既没封口成 `tantivy::Index`，也没有发布到 metastore。这一页只到第一层，第二层见 f02 与 f16。

### 提交即整批取走

`send_to_serializer` 先 `take()` workbench，再按两个来源收集 builders：`indexed_splits.into_values()` 加上可选的 `other_indexed_split_opt`。如果 builders 为空但 `checkpoint_delta` 非空，它仍会发一个 `EmptySplit`——源码注释写明这是为了"avoid reprocessing the same faulty documents"，让位点越过那些全被 DocProcessor 丢掉的坏文档。非空则组装 `IndexedSplitBatchBuilder`，带上 checkpoint、publish lock、commit trigger、span 与 gauge guard 发给序列化器。随后计数器清零并累加 `num_splits_emitted` 与 `num_split_batches_emitted`。

<figure class="wiki-viz" data-viz="quickwit-indexer-finalize-diff" data-kind="state-diff" data-title="提交前后 IndexedSplit 的目录内容：从 writer 状态到 meta.json 与段文件"></figure>

## 数据结构长什么样

### Indexer 本体：四个字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `indexer_state` | `IndexerState` | 跨 workbench 的稳定配置：schema、tokenizer、阈值、publish lock、metastore 等 |
| `index_serializer_mailbox` | `Mailbox<IndexSerializer>` | 唯一出口，发送 `IndexedSplitBatchBuilder` |
| `indexing_workbench_opt` | `Option<IndexingWorkbench>` | 当前正在攒的批次；`None` 表示没有在途文档 |
| `counters` | `IndexerCounters` | 可观测状态：emit 的 split 数、workbench 内文档数等 |

`IndexerCounters` 的 `num_docs_in_workbench` 与 `num_doc_batches_in_workbench` 直接被 `index_batch` 修改并用于提交判定，`num_splits_emitted` / `num_split_batches_emitted` 在提交后累加。对协同索引器还有 `pipeline_metrics_opt`，由 `CooperativeIndexingPeriod::end_of_work` 在排空时填充。

### IndexerState：一次构造，贯穿所有批次

`IndexerState` 持有 `pipeline_id`、`metastore`、`indexing_directory`、`indexing_settings`、`fingerprinter_opt`、`publish_lock`、`schema`、`doc_mapping_uid`、`tokenizer_manager`、`max_num_partitions`、`index_settings`、`cooperative_indexing_opt` 与 `indexing_io_throughput_limiter_opt`。其中 `index_settings` 是 tantivy 的 `IndexSettings`：`sort_by_field` 为 `None`，docstore 用 zstd 压缩（级别来自配置），`docstore_compress_dedicated_thread` 为 true，`manual_doc_id_mapping` 取决于是否配置了 fingerprinter。

`create_indexed_split_builder` 把 schema、tokenizers、fast field normalizers 装进 `IndexBuilder`，再套上 `IoControls`（吞吐限流器、进度、kill switch、组件名 "indexer"），最后调 `IndexedSplitBuilder::new_in_dir`。`doc_id_clusterer_opt` 只在有 fingerprinter 时创建。

### IndexingWorkbench：一次提交的完整上下文

| 字段 | 作用 |
|---|---|
| `workbench_id: Ulid` | 与 `CommitTimeout` 消息配对，防止旧超时误提交新批次 |
| `indexed_splits: FnvHashMap<u64, IndexedSplitBuilder>` | 按分区持有正在增长的索引段 |
| `other_indexed_split_opt` | 超出 `max_num_partitions` 的兜底 builder |
| `checkpoint_delta: IndexCheckpointDelta` | 随批次下传，发布时与 split 原子生效 |
| `publish_lock` | 锁死时 `index_batch` 直接丢弃 workbench |
| `last_delete_opstamp` | 创建 workbench 时从 metastore 取，写进每个 split 的 `SplitAttrs` |
| `memory_usage: GaugeGuard` | 累计 writer 内存增量，供 `MemoryLimit` 判定 |
| `split_builders_guard` | 另一个 gauge guard，随批次转移到序列化器 |
| `cooperative_indexing_period` | 协同索引的周期对象，排空时产出 metrics 与休眠时长 |

### IndexedSplitBuilder 与 IndexedSplit：同一目录的两种形态

`IndexedSplitBuilder` 有六个字段：`split_attrs`、`index_writer: tantivy::SingleSegmentIndexWriter`、`split_scratch_directory: TempDirectory`、`controlled_directory`、`doc_id_clusterer_opt`、`ram_directory_opt`。`IndexedSplit` 则只有四个：`split_attrs`、`index: tantivy::Index`、`split_scratch_directory`、`controlled_directory`——writer 与 RAM 句柄消失，取而代之的是已经打开的索引。这两个结构描述的是同一个临时目录的两种生命阶段：前者可变、持续接收文档；后者已经封口、只读且即将被打包。从前者到后者的唯一通道就是 `finalize()`。

`new_in_dir` 创建 `split-{split_id}-` 前缀的临时子目录，默认用 mmap scratch 目录包一层 `ControlledDirectory`；开 `QW_ENABLE_IN_MEMORY_INDEXING` 时改用 `RamDirectory`。writer 由 `index_builder.single_segment_index_writer(indexing_directory, 15_000_000)` 创建，15 MB 是 tantivy 的内存预算参数。这个数字不是 split 的最终大小上限——它只是 tantivy 内部触发段刷写的预算，`finalize()` 时所有段会合并成单段输出。`mem_usage()` 把 writer 的内存与可选的 `RamDirectory::total_mem_usage` 相加——这是 `MemoryLimit` 判定的数据来源，也是观察一个 builder 长大速度的直接窗口。

`doc_id_clusterer_opt` 只有在配置了 fingerprinter 时才存在。它与 `IndexSettings.manual_doc_id_mapping` 成对出现：有聚类器时，`finalize()` 走 `finalize_with_doc_id_mapping`，把 `DocIdClusterer` 产出的映射交给 tantivy；没有时走普通 `finalize()`。这说明文档聚类不是写入后的独立步骤，而是嵌在封口瞬间的一次决策。

### SplitAttrs：随写入累积的元数据

`split_attrs` 在 `new_in_dir` 里初始化：`node_id`、`index_uid`、`source_id`、`doc_mapping_uid`、`partition_id`、`split_id` 来自 pipeline 上下文；`num_docs`、`uncompressed_docs_size_in_bytes` 从 0 起；`time_range` 为 `None`；`delete_opstamp` 取自 workbench 创建时读到的 metastore 水位；`num_merge_ops` 为 0。这些字段在 `index_batch` 里逐条更新，最终由 `create_split_metadata` 转成 metastore 里的 `SplitMetadata`。

三个字段值得单独看：`num_docs` 既是统计也是 tantivy `DocId` 的来源（写入前就递增）；`uncompressed_docs_size_in_bytes` 是 DocProcessor 带来的 `num_bytes` 之和，供成熟度与合并策略判定，但不参与内存阈值；`time_range` 通过 `record_timestamp` 取每条时间戳与当前端点的 min/max 扩张，因此 split 的时间范围从第一条文档开始就是精确覆盖的，不需要在封口时再扫一遍。

### 统计与计量为何要分开

索引器里有两份"数字"：一份是 `SplitAttrs` 里的文档数、字节数、时间范围，随每个文档更新并最终落进 metastore；另一份是 `GaugeGuard` 维护的内存用量，随 writer 报告值更新并只活在进程内。前者回答"这个 split 装了什么"，后者回答"现在还能不能继续写"。把两者合并成一个字段会让两边都别扭——元数据不需要 tantivy 的内部开销，提交决策也不关心原始文档字节。代码的分离是有意的。

## 怎么实现的

### 第一步：惰性创建 workbench

`Handler<ProcessedDocBatch>` 直接调 `index_batch`。`IndexerState::index_batch` 先解构 `get_or_create_workbench(...).await?` 的引用。若 workbench 不存在，`create_workbench` 生成 `Ulid`、开 span、从 metastore 取 `last_delete_opstamp`、构造空 `IndexCheckpointDelta`、克隆 publish lock、建两个 gauge guard，然后通过 `ctx.schedule_self_msg(commit_timeout(), CommitTimeout { workbench_id })` 排一个超时消息。注意 `commit_timeout()` 默认 60 秒——这是"即使文档数没到阈值也要封口"的时间上限。

### 第二步：发布锁检查

拿到 workbench 后先查 `publish_lock.is_dead()`：锁死就把 `indexing_workbench_opt.take()` 丢弃并返回。这与 DocProcessor 的静默丢弃一致——旧管道已被新管道取代，未完成的工作不再有意义。

### 第三步：checkpoint delta 连续校验

`checkpoint_delta.source_delta.extend(batch.checkpoint_delta).context("batch delta does not follow indexer checkpoint")?`——每个批次的位点区间必须紧接上一个，否则整批失败。这是一个隐式不变式：`SourceCheckpointDelta::extend` 自己判断连续性。断点续读时位点从 metastore 恢复，第一轮批次的起点必须与恢复位点吻合。

### 第四步：逐文档路由与写入

循环里先取 `(indexed_split, split_created)`，若 `split_created` 则把 writer 的初始内存计入 `memory_usage_delta`。接着累加未压缩字节、分配局部 `DocId`、推进聚类器与时间戳范围，最后 `add_document` 并计入 writer 的内存增量。循环结束后一次性 `memory_usage.increment(delta)`——不是每条文档都动 gauge，避免高频原子操作。

### 第五步：提交判定

`Indexer::index_batch`（外层）在内存索引完成后依次检查三个条件并发 `CommitTrigger`。由于 `send_to_serializer` 第一次就 `take()` 了 workbench，连续多个触发条件只产生一个批次。`CommitTimeout` 用 `workbench_id` 过滤陈旧消息；`NewPublishLock` 则直接把 workbench 置 `None` 并替换锁。

### 第六步：整批交给序列化器

`send_to_serializer` 收集所有 builders（含兜底分区），处理空批兜底，组装 `IndexedSplitBatchBuilder`。此时 workbench 里的 `memory_usage` 与 `split_builders_guard` 随消息转移到下游，任务计量不间断。序列化器随后对每个 builder 调 `finalize()`——那是 split 从"可变的 writer 状态"变成"不可变的索引目录"的瞬间。

### 第七步：提交前后的目录差

`IndexedSplitBuilder::finalize()` 的核心是根据 `doc_id_clusterer_opt` 选择 `finalize_with_doc_id_mapping(&doc_id_mapping)` 或普通 `finalize()`，让 tantivy 写完段文件与 `meta.json`，返回一个 `tantivy::Index`。测试里 `split_path.join("meta.json").try_exists()` 确认了这个文件的存在。若开了 RAM 索引，还要 `ram_directory.persist(&controlled_directory)` 把 RAM 文件拷到磁盘，再用 `tantivy::Index::open` 重新打开一个磁盘索引——源码注释特意说明 persist 只拷贝、不清 RAM，返回磁盘索引是为了让打包阶段不再持有 RAM 文件。封口失败时 `?` 直接把错误交给 actor 框架，整批 split 不会进入下游。

## 一次操作里数据怎么变

假设一批 `ProcessedDocBatch` 有 4 条文档，分属分区 A（3 条）与分区 B（1 条），workbench 原本不存在，默认配置（2 GB 堆、1000 万文档目标、60 秒超时）。

| 步 | 动作 | workbench | 分区 A builder | 分区 B builder | 计数 |
|---|---|---|---|---|---|
| 0 | 收到批次，workbench 为 None | 即将创建 | — | — | — |
| 1 | `create_workbench`：取 opstamp、排 60 秒超时 | Some(id=W) | — | — | batches=0 |
| 2 | 文档 1（A） | memory +writer 初值 | num_docs=1，写入 1 条 | — | workbench docs=1 |
| 3 | 文档 2、3（A） | memory += 增量 | num_docs=3，时间范围扩到覆盖三条 | — | docs=3 |
| 4 | 文档 4（B） | memory += 初值+增量 | 不变 | num_docs=1 | docs=4，batches=1 |
| 5 | 三条阈值判定均不触发 | 保持 Some(W) | 未提交、不可搜 | 未提交、不可搜 | — |
| 6 | 60 秒后 `CommitTimeout(W)` | `take()` → None | 随批次交给序列化器 | 同左 | num_splits_emitted=2 |

第 5 步是关键：文档已经进了 tantivy writer，但 `meta.json` 尚未写出、metastore 里没有记录，所以查询侧看不到它们。第 6 步的 `take()` 把 workbench 整体转移；序列化器随后 `finalize()` 两个 builder，各自产出一个 `IndexedSplit`——这才是"落一个 split"的瞬间。之后还要打包、上传与发布，才会进入搜索结果。

整个过程中最容易被误读的是"内存增长"这一列：它记的是 writer 报告的用量增量，而不是 4 条文档的原始字节数。分区 B 只有一条文档，但它的 builder 一创建就带来一份 writer 初始内存，所以 memory 列在第 4 步有一次"初值+增量"的跳变。这也解释了为什么两个文档数悬殊的分区，最终 split 的物理大小未必成比例——索引结构的开销与文档数量不是线性关系。

### 位点与 split 一起生效

第 6 步转交给序列化器的不只有两个 builder，还有 workbench 里累积的 `checkpoint_delta`。下游发布时，位点与这两个新 split 在同一次 `PublishSplits` 里原子提交：要么两边都生效，要么都不生效。这个绑定关系说明 workbench 不只是"文档缓冲区"，它同时是一次原子发布的记账单位。若在提交前进程崩溃，writer 的临时目录会被丢弃，位点也不会推进，source 下次会从旧位点重读——这是一条完全靠"未提交就不发布"维持的恢复语义。

### 三种触发同时到达时

若某批文档既让内存超过 2 GB，又让文档数超过 1000 万，且 `force_commit` 为 true，`index_batch` 会连续调用三次 `send_to_serializer`。第一次的 `take()` 已经把 workbench 搬走，后两次看到 `None` 立即返回。因此即使三个条件同时命中，也只提交一次——不会生成两个内容重叠的 split。

## 关键取舍

### 取舍一：workbench 整体提交，而不是按分区独立提交

按分区独立提交可以让热分区更早可搜，但会让同一个 `checkpoint_delta` 被切成多份，发布时需要多次原子操作、位点推进也会出现空洞。整体提交换来的是"一批文档对应一次发布"的简单性，代价是冷分区会跟着热分区一起等阈值——即使它只有一条文档，也要等整批达到条件才封口。

### 取舍二：按分区多 writer，而不是单 writer 加 tag 字段

每个分区一个 `SingleSegmentIndexWriter`，好处是查询侧可以按 `partition_id` 剪枝、合并策略也能按分区分别处理；代价是同时打开的 writer 数量随分区数增长，内存占用与分区数同阶。`OTHER_PARTITION_ID` 是对无界分区键的兜底：宁可把超限分区混在一个 split 里，也不让 writer 数量失控。

### 取舍三：内存阈值用 writer 报告值，而不是原始字节数

`memory_usage` 取的是 `index_writer.mem_usage()` 与 RAM 目录用量的增量，不是 `uncompressed_docs_size_in_bytes`。后者只进 `SplitAttrs` 统计（供合并策略与成熟度判定），前者才决定何时提交。两份数字口径不同：tantivy 的内存开销包含词典、postings 缓冲等结构，通常远大于原始文档字节。

### 取舍四：默认写 mmap 临时目录，而不是纯内存

默认路径下 writer 直接写 `ControlledDirectory` 包裹的 scratch 目录，kill switch 与吞吐限流能作用到每一次写；只有设置 `QW_ENABLE_IN_MEMORY_INDEXING` 才切到 `RamDirectory`。这样默认就能用可控的 IO 行为支撑大批量写入，代价是提交前也有磁盘 IO——"攒内存"的说法只在内存计量意义上成立。

## 边界与常见误解

**误解一：以为未提交的文档已经在 tantivy 索引里可搜。** 它们只在 writer 里，尚未 `finalize()` 写出 `meta.json`，也没有 metastore 记录，查询侧完全看不到。

**误解二：以为"内存索引"全部驻留内存。** 默认 writer 指向 mmap scratch 目录；只有 `QW_ENABLE_IN_MEMORY_INDEXING` 开启才用 `RamDirectory`。提交判定用的内存数字来自 writer 的报告，不是文档字节总和。

**误解三：以为每个分区一个待提交队列。** 实际是 `FnvHashMap<u64, IndexedSplitBuilder>`：每个分区一个 writer，没有独立的文档队列。超过 `max_num_partitions` 的分区被塞进 `OTHER_PARTITION_ID` 兜底 builder。

**误解四：以为多个提交触发会生成多个 split 批。** 第一次 `send_to_serializer` 就 `take()` 掉 workbench，后续触发看到 `None` 直接返回；一批文档只会提交一次。

**误解五：以为文档计数在 `add_document` 成功后才增加。** `split_attrs.num_docs` 在调用前就递增并被当作 tantivy `DocId`。若写入失败，actor 整体退出重启，不会留下可服务的半状态。

**误解六：以为空批次什么都不发。** 若 builders 为空但 checkpoint delta 非空，仍会发 `EmptySplit`，让位点越过坏文档，避免重复处理。

**误解七：以为 `uncompressed_docs_size_in_bytes` 决定何时提交。** 它只进 `SplitAttrs` 供元数据与合并策略使用；`MemoryLimit` 判定用的是 `GaugeGuard` 维护的 writer 内存增量，两者口径不同。

**误解八：以为 `CommitTimeout` 到达时一定会提交。** 消息携带 `workbench_id`，若与当前 workbench 的 id 不符（说明属于上一代），直接被忽略——这是防止旧定时器误提交新批次的护栏。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-indexing/src/actors/indexer.rs` | `Indexer` | actor 本体，持有 workbench 与唯一出口邮箱 |
| `quickwit/quickwit-indexing/src/actors/indexer.rs` | `IndexingWorkbench` | 一次提交的原子单位：分区 builders、checkpoint、内存 gauge |
| `quickwit/quickwit-indexing/src/actors/indexer.rs` | `index_batch` | 逐文档路由、统计累加与 `add_document` |
| `quickwit/quickwit-indexing/src/actors/indexer.rs` | `get_or_create_indexed_split` | 按分区复用/新建 builder，超限走兜底分区 |
| `quickwit/quickwit-indexing/src/actors/indexer.rs` | `send_to_serializer` | `take()` workbench，组装批次发给序列化器 |
| `quickwit/quickwit-indexing/src/actors/indexer.rs` | `CommitTrigger` | 六种提交触发的来源与汇合点 |
| `quickwit/quickwit-indexing/src/models/indexed_split.rs` | `IndexedSplitBuilder` | 可变的 writer 状态，含 RAM/scratch 目录选择 |
| `quickwit/quickwit-indexing/src/models/indexed_split.rs` | `finalize` | writer 封口成 `tantivy::Index`，写出 `meta.json` |
| `quickwit/quickwit-indexing/src/models/indexed_split.rs` | `mem_usage` | writer + RAM 目录用量，供 `MemoryLimit` 判定 |
| `quickwit/quickwit-config/src/index_config/mod.rs` | `IndexingSettings` | 阈值来源：heap_size、split_num_docs_target、commit_timeout_secs |
| `quickwit/quickwit-indexing/src/models/split_attrs.rs` | `SplitAttrs` | 随写入累积的文档数、字节数、时间范围 |

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit-indexing/src/actors/indexer.rs` 与 `models/indexed_split.rs` 是本文所有符号的出处。
- [IndexingSettings 配置参考](https://quickwit.io/docs/configuration/index-config)：`indexing_settings` 下 `resources.heap_size`、`split_num_docs_target`、`commit_timeout_secs` 的默认值与含义。
- [tantivy IndexWriter 文档](https://docs.rs/tantivy/latest/tantivy/struct.IndexWriter.html)：`add_document`、`mem_usage` 与单段索引写入器的语义。
- [Quickwit split 格式文档](https://github.com/quickwit-oss/quickwit/blob/main/docs/internals/split-format.md)：split 目录里的段文件与 `meta.json` 如何组成不可变单元。

## 与主核 / AI 的关系

主核（`engine/db/`）的写入是"行进 buffer pool，随事务提交可见"，索引器则是"文档进 tantivy writer，随 split 封口与发布可见"。五条工程启示：

1. **把提交决策收敛到一个动作。** 六种触发汇到 `send_to_serializer`，而它 `take()` workbench 保证只提交一次。多触发条件并发时不加这层收敛，就会生成重叠的 split。
2. **计量口径要和决策目标对齐。** 内存阈值用的是 writer 报告的内存，不是文档字节数；后者只做元数据统计。用错口径会让大文档或小文档的 split 大小完全失控。
3. **不可变性要有明确起点。** split 的不可变不是从写第一个字节开始，而是从 `finalize()` 完成开始。把这个点写清，才能解释为什么未封口的数据对查询不可见。
4. **兜底分区是容量阀门。** `OTHER_PARTITION_ID` 让无界分区键不击穿 writer 数量上限；这类"超出就合并到一个桶"的设计在有租户维度的系统里很常见。
5. **超时消息要带代际标识。** `CommitTimeout` 带 `workbench_id`，旧 workbench 的超时不会误伤新批次。任何延迟消息都应当携带它所属状态的身份，而不是只带"该动手了"。
