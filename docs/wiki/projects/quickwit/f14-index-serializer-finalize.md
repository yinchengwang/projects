---
project: quickwit
feature: index-serializer-finalize
title: IndexSerializer 的 split 落盘：把内存索引封口成可打包的段文件
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-indexing/src/actors/index_serializer.rs
    symbols: [IndexSerializer, IndexedSplitBatchBuilder, IndexedSplitBatch, EmptySplit]
  - path: quickwit/quickwit-indexing/src/models/indexed_split.rs
    symbols: [IndexedSplitBuilder, IndexedSplit, finalize, CommitTrigger]
  - path: quickwit/quickwit-indexing/src/models/split_attrs.rs
    symbols: [SplitAttrs, create_split_metadata, uncompressed_docs_size_in_bytes]
  - path: quickwit/quickwit-indexing/src/controlled_directory.rs
    symbols: [ControlledDirectory, BUFFER_NUM_BYTES, set_io_controls, check_if_alive]
  - path: quickwit/quickwit-indexing/src/actors/indexer.rs
    symbols: [Indexer, create_indexed_split_builder, OTHER_PARTITION_ID]
---

# IndexSerializer 的 split 落盘：把内存索引封口成可打包的段文件

## 先讲个场景

一批日志刚被 doc processor 解析成 tantivy 文档，`Indexer` 把它们写进了内存索引：此刻它们还只是 `IndexedSplitBuilder` 手里一个 `SingleSegmentIndexWriter`，加上一个临时目录里正在增长的段文件。metastore 完全不知道这批数据的存在，对象存储上也没有任何字节。要让它变成一个可搜索的 split，必须先给这个内存索引「封口」——让 tantivy 把段文件刷完并写出 `meta.json`，把文档数、未压缩字节数、时间范围这些统计固化进 `SplitAttrs`，最后把整个目录变成一个可打包的 `IndexedSplit`。这一步就是 `IndexSerializer` 干的。它不解析文档、不查 metastore、不上传对象存储，只做一件事：把一批 builder 变成一批已经落盘、统计齐全的 split，然后把整批交给下游 Packager。用户看不到这一步；但如果它失败，整批文档既不会被上传，也不会被发布——这正是「不可变 split」这条架构假设在写入侧的第一道闸门。对运维来说，这一段也是观察索引进度的窗口：`finalize` 写出的字节数会计入 `IoControls` 的进度，再通过 actor 状态一路反映到流水线观测里。

## 一句话职责

`IndexSerializer` 是跑在 Blocking 运行时上的 actor：对每个 `IndexedSplitBuilder` 注入 `IoControls`（吞吐限流器、进度、kill switch、组件名）后调用 `finalize()` 把内存索引封口成 `IndexedSplit`，再把整批连同 checkpoint delta 与 `PublishLock` 一起转发给 Packager。

## 机制是什么

### 它在流水线里的确切位置

在八段 actor 链里，序列化器夹在 `Indexer` 与 `Packager` 之间。上游 `Indexer` 按分区维护若干 `IndexedSplitBuilder`：每个 builder 持一个 `single_segment_index_writer`（由其 `new_in_dir` 以 15 MB 内存预算创建），文档按 `partition_id` 落到不同的 builder 上，超过 `max_num_partitions` 的分区被兜到 `OTHER_PARTITION_ID`。当提交触发（`CommitTrigger` 有 `MemoryLimit`、`NumDocsLimit`、`Timeout`、`ForceCommit`、`Drained`、`NoMoreDocs` 六种）到来时，`Indexer` 把这些 builder 装进一个 `IndexedSplitBatchBuilder` 发给序列化器。序列化器只在此时介入：它不决定何时提交，也不决定按哪个分区切——它只把已经准备好的 builder 变成落盘的 split。

### finalize 才是真正的落盘动作

`IndexSerializer` 的 `handle` 里没有自己写文件。真正的落盘是 `IndexedSplitBuilder::finalize()`：它调 `index_writer.finalize()`（或在启用 fingerprinter 时调 `finalize_with_doc_id_mapping(&doc_id_mapping)`）让 tantivy 完成段文件的刷写与 `meta.json` 的生成，返回一个 `tantivy::Index`。若开了内存索引（`QW_ENABLE_IN_MEMORY_INDEXING`），还要把 `RamDirectory` 用 `persist(&controlled_directory)` 拷到磁盘，再用 `tantivy::Index::open` 重新打开一个磁盘支撑的索引。源码注释专门说明：persist 只拷文件、不清 RAM，返回磁盘索引是为了让打包阶段不再持有 RAM 文件。这段注释对应一个真实测试——persist 之后往 RAM 里新写的文件，不能通过返回的索引可见。

### IoControls 把三种控制合成一个写入闸门

序列化器在 `finalize` 之前给 `controlled_directory` 调 `set_io_controls`，注入一个 `IoControls`：吞吐限流器来自 `indexing_io_throughput_limiter_opt`，进度来自 `ctx.progress()`，kill switch 来自 `ctx.kill_switch()`，组件名被钉成 `index_serializer`。`ControlledDirectory` 内部用 `HotswappableIoControls`（`ArcSwap`）保存这份控制，每个 `open_write`、`atomic_write`、`delete`、`get_file_handle` 等Directory 方法都先 `check_if_alive()`——kill switch 一旦触发，下一次写就直接返回 IO 错误。写路径还套了 `BUFFER_NUM_BYTES = 8192` 的 `BufWriter`：进度只在缓冲区真正 flush 时才记，所以「有写入活动」的判定按 8 KB 粒度而非每次 `write_all`。序列化器自己又在循环外拿了一个 `ctx.protect_zone()`，让整个 finalize 处于 actor 保护区——源码里留了 TODO，说理论上受控目录已经足够，这个保护也许可以去掉。

### 整批转发是一个原子边界

`handle` 先 `Vec::with_capacity(batch_builder.splits.len())`，逐个 finalize 后 push；只有循环全部成功，才组装 `IndexedSplitBatch { splits, checkpoint_delta_opt, publish_lock, merge_task_opt: None, batch_parent_span }` 发给 Packager。任何一个 `finalize()` 返回 `Err`，`?` 直接把错误交给 actor 框架，一个 split 都不会进入下游。这是「中途失败不会有半可用 split」的真正含义：不是 tantivy 写文件的顺序保证了这一点，而是**整批转发这个边界**保证了——失败批永远不会走到上传与发布。split 在 metastore 侧仍是 Staged 之前不可搜，见 f02 的三态语义。

<figure class="wiki-viz" data-viz="quickwit-serializer-finalize-machine" data-kind="step-machine" data-title="serialize_split_batch 的五步推进"></figure>

## 数据结构长什么样

### IndexSerializer 本身只有两个字段

`IndexSerializer` 结构体极简：`packager_mailbox: Mailbox<Packager>` 与 `indexing_io_throughput_limiter_opt: Option<Limiter>`。没有计数器、没有状态枚举、没有观测数据——`ObservableState` 是空元组 `()`。它甚至不实现 `name()` 与 `task_metrics_label()`：在八段流水线里，它是「最没个性」的一段。这份简约是刻意的：序列化是 CPU 密集且可能 IO 密集的动作（源码注释说取决于 term 基数与索引是否排序），把限流与进度都挂在 `IoControls` 上，比挂在 actor 自身状态上更容易被统一观测。

### IndexedSplitBuilder：封口前的可变状态

| 字段 | 类型 | 作用 |
|---|---|---|
| `split_attrs` | `SplitAttrs` | 随文档累积更新的统计与身份 |
| `index_writer` | `SingleSegmentIndexWriter` | 单段 tantivy writer，15 MB 内存预算 |
| `split_scratch_directory` | `TempDirectory` | split 级临时目录 |
| `controlled_directory` | `ControlledDirectory` | 包了写控的 tantivy Directory |
| `doc_id_clusterer_opt` | `Option<DocIdClusterer>` | 可选指纹聚类，影响 finalize 路径 |
| `ram_directory_opt` | `Option<RamDirectory>` | 可选内存索引，由环境变量打开 |

`new_in_dir` 从 `pipeline_id` 里取出 `node_id`、`index_uid`、`source_id`，加上传进来的 `partition_id`、`doc_mapping_uid`、`last_delete_opstamp` 一起塞进 `SplitAttrs`，`num_docs` 与 `uncompressed_docs_size_in_bytes` 从 0 起步，`split_id` 是新建的 ULID。注意 `delete_opstamp` 在 split 出生时就带上 source 的最新水位——删除任务不需要回头改这个 split。

### IndexedSplit：封口后的不可变快照

`finalize()` 返回的 `IndexedSplit` 只有四个字段：`split_attrs`、`index`（已封口的 `tantivy::Index`）、`split_scratch_directory`、`controlled_directory`。相比 builder，它丢掉了 `index_writer` 与两个可选目录的句柄——这意味着封口之后没有人能再往这个 split 写文档。它的 `Debug` 实现只打印 `split_id`、目录路径与 `num_docs`，刻意不展开整个索引。

### SplitAttrs 里的统计字段

`SplitAttrs` 共十二个字段，其中与「搜索计划估算代价」直接相关的是：`num_docs`（有效文档数）、`uncompressed_docs_size_in_bytes`（发往 indexer 的文档原始字节和，含无效文档）、`time_range`（可选时间闭区间）。这三个数字在 `create_split_metadata` 里被原样搬进 `SplitMetadata`，搜索侧的 `SearchJob` 成本公式正是拿它们估代价——所以估算不需要读取 split 正文。另有 `replaced_split_ids`、`num_merge_ops`、`delete_opstamp` 三个字段，服务于合并与删除的血缘追踪。

### IndexedSplitBatch：一批的边界

`IndexedSplitBatch` 把 `splits: Vec<IndexedSplit>` 与 `checkpoint_delta_opt`、`publish_lock`、`merge_task_opt: Option<MergeTask>`、`batch_parent_span` 绑在一起。`merge_task_opt` 为 `None` 表示这批来自索引管道而非合并管道——同一个 `IndexSerializer` 被两条管道复用，靠这个字段区分上下文。它同时在批次层面携带 `batch_parent_span`，让下游 Packager、Uploader、Publisher 的 instrument 都能挂进同一条 trace：一个 split 从封口到发布的全过程因此可以在一次追踪里完整还原。注意 `checkpoint_delta_opt` 与 `publish_lock` 也在这个结构里——它们是「位点推进」与「发布闸门」两件跨 actor 的大事，序列化器既不消费也不修改，只原样保管到整批转发那一刻。这份批次结构实际上定义了「一次提交」的最小原子单元：同一批的 split 共享同一个位点增量与同一把发布锁，要么一起进入下一阶段，要么一起被丢弃。

<figure class="wiki-viz" data-viz="quickwit-serializer-indexed-split-layout" data-kind="struct-layout" data-title="IndexedSplit 与 SplitAttrs 的字段排布"></figure>

## 怎么实现的

### 第一步：把邮箱容量设成 Bounded(0)

`Actor::queue_capacity` 返回 `QueueCapacity::Bounded(0)`。这是零容量邮箱：上游 `Indexer` 发来的 `IndexedSplitBatchBuilder` 不会排队等候，必须等序列化器空出来才能投递。序列化是 CPU 密集动作，让它在邮箱里堆积只会把内存吃掉——Bounded(0) 把背压直接顶回 `Indexer`，让整条链按最慢的一段减速。

### 第二步：绑到 Blocking 运行时

`runtime_handle()` 返回 `RuntimeType::Blocking.get_runtime_handle()`。tantivy 的 segment 刷写是阻塞 IO，放进异步运行时会拖慢其他 actor；独立Blocking 运行时把这类工作隔离出去。这与 Packager 的选择一致——打包同样是重活。

### 第三步：处理普通批次

`Handler<IndexedSplitBatchBuilder>::handle` 用 `#[instrument(name="serialize_split_batch", parent=batch_builder.batch_parent_span.id(), skip_all)]` 挂进追踪树，让整条批次链路能在同一个 trace 里串起来。方法先预分配 `Vec::with_capacity`，然后进入循环。

### 第四步：为每批拿一个保护区

循环内第一行是 `let _protect_guard = ctx.protect_zone();`。保护区让 actor 在等待关闭时先完成这一步，避免 finalize 写到一半被杀。紧随其后的 TODO 指出：受控目录本身已经能在 kill switch 触发时让写失败，所以这个额外保护也许是冗余的——但代码选择保守。

### 第五步：注入 IoControls

`IoControls::default()` 依次调 `set_throughput_limiter_opt`（吞吐限流器）、`set_progress`（`ctx.progress()`）、`set_kill_switch`（`ctx.kill_switch()`）、`set_component("index_serializer")`，然后 `controlled_directory.set_io_controls(io_controls)`。这里用的是热替换而非构造期注入——因为同一个 builder 的目录从 indexer 阶段就存在，序列化阶段只是换一份控制策略。

### 第六步：走哪条 finalize 路径

若 `doc_id_clusterer_opt` 为 `Some`，先 `observe_cluster_group_sizes` 上报聚类规模，再 `into_doc_id_mapping()` 得到文档 ID 映射，走 `finalize_with_doc_id_mapping(&doc_id_mapping)`；映射构造失败会打一条 error 日志再返回。否则走普通的 `index_writer.finalize()`。两条路径都返回 `tantivy::Index`。

### 第七步：内存索引的持久化

若 `ram_directory_opt` 为 `Some`，`ram_directory.persist(&controlled_directory)` 把 RAM 文件拷到磁盘目录，再 `tantivy::Index::open(self.controlled_directory.clone())` 重新打开。源码注释强调：persist 不清除 RAM，返回磁盘索引是为了让打包阶段不持有 RAM 文件；builder 的 RAM 句柄在这个 block 结束时 drop。这个细节由 `test_finalize_ram_split_uses_disk` 钉死。

### 第八步：失败就不转发

`finalize()?` 把任何错误直接交回 actor 框架。此时 `handle` 的剩余代码不会执行——`IndexedSplitBatch` 根本不会被构造，更不会发给 Packager。这是整批原子性的实现：要么这一批的所有 split 都成功落盘，要么一个都不进入下游。至于已经写在临时目录里的半成品字节，它们随 `TempDirectory` 的生命周期被清理，不会出现在对象存储上。

### 第九步：组装批次并保留上下文

循环结束后构造 `IndexedSplitBatch`：`splits` 是刚落盘的向量，`checkpoint_delta_opt` 与 `publish_lock` 原样从 builder 里搬过来，`merge_task_opt` 显式设为 `None`，`batch_parent_span` 保留父 span 以便下游续接 trace。注意序列化器不修改 `publish_lock`——它既不杀也不复制，只是传递。

### 第十步：发给 Packager

最后 `ctx.send_message(&self.packager_mailbox, indexed_split_batch).await?` 把整批投递给 Packager。邮箱容量 `Bounded(1)`，这里也会形成背压，但那是下一个 actor 的节奏问题。

### 第十一步：空 split 的直通路径

`Handler<EmptySplit>` 只做一件事：把 `EmptySplit` 原样转给 Packager。空 split 表示「这一批没有新文档，但 checkpoint 前进了」——例如 source 读到一个空批次却需要推进位点。序列化器对它不做任何 finalize，因为根本没有 builder 要封口。这条路径让位点推进能穿过整条流水线到达 Publisher，见 f04 与 f16。

### 第十二步：从测试看契约

`indexed_split.rs` 末尾的 `test_finalize_ram_split_uses_disk` 验证：persist 后往 RAM 目录新写的文件不会出现在返回索引里；`packager.rs` 的测试则通过 `make_indexed_split_for_test` 构造带多个时间戳的 split，确认 finalize 出来的 `time_range` 覆盖首尾。这些测试把「封口后的不可变性」变成可断言的事实，也是理解这一步最好的入口。

<figure class="wiki-viz" data-viz="quickwit-serializer-finalize-branch" data-kind="flow-chart" data-title="finalize 的两条写入路径与失败分支"></figure>

## 一次操作里数据怎么变

以「一批两个分区的文档，其中分区 7 带 fingerprinter」为例：

| 步 | 触发 | builder 状态 | 落盘产物 |
|---|---|---|---|
| 0 | `Indexer` 提交 | 两个 `IndexedSplitBuilder`，`num_docs` 已累加 | 临时目录里只有段文件 |
| 1 | `IndexedSplitBatchBuilder` 投递 | 邮箱容量为 0，序列化器接手 | — |
| 2 | 分区 0 循环开始 | `set_io_controls` 注入限流/进度/开关 | 尚无 |
| 3 | 分区 0 `finalize()` | writer 封口 | 段文件 + meta.json 落盘 |
| 4 | 分区 7 循环开始 | 有 `doc_id_clusterer` | 聚类规模先上报 |
| 5 | 分区 7 finalize | `finalize_with_doc_id_mapping` | 带 doc id mapping 的段文件 |
| 6 | 若开内存索引 | `persist` + `Index::open` | 磁盘目录被重新打开 |
| 7 | 整批组装 | `IndexedSplitBatch` 成形 | 两个 `IndexedSplit` |
| 8 | 发给 Packager | — | 统计随 `SplitAttrs` 一起下传 |

第 6 步是关键：persist 之后，返回的索引是磁盘支撑的，后续打包阶段的 `list_split_files` 与 `build_hotcache` 都基于这个磁盘目录。若关掉内存索引，这一步不存在，writer 直接落盘。无论哪条路，两个 split 的 `num_docs` 与 `uncompressed_docs_size_in_bytes` 在第 7 步已经定型——搜索计划估算代价时读的就是这些字段，不需要打开 split。

### 为什么统计跟着数据一起走

`SplitAttrs` 既在 builder 阶段被累加，又在 finalize 后原样留在 `IndexedSplit` 里，最后被 `create_split_metadata` 搬进 `SplitMetadata`。这条链路没有第二次计算：统计随数据一次成型，因此元数据与正文永远描述同一批文档。若把统计改成打包时再算，就需要重新打开索引，既浪费 IO 又可能因为读取时点不同而与正文不一致。

### 零点容量邮箱的背压效果

第 1 步的 `Bounded(0)` 让上游必须等序列化器接手才能投递。当 finalize 变慢（例如 term 基数很高），背压会一路顶到 `Indexer`，使内存里的 builder 暂停累积文档——这是保护内存的最后一道闸门。相比让批次在邮箱里排队，零容量把「有多少文档在途」这件事变成常量而不是变量。

### kill switch 的两层保护

第 2 步注入的 kill switch 来自 actor 上下文，而 `ControlledDirectory` 的每个写操作都 `check_if_alive()`。若 kill switch 在第 3 步中途触发，下一次写直接返回 IO 错误，`finalize()?` 向上传播，整批被丢弃。第 4 步的 `protect_zone()` 是另一层：它让 actor 在关停时先完成当前保护区内的动作。两层保护粒度不同——前者立即打断写，后者防止半途退出——但目标一致：不让半成品进入下游。

## 关键取舍

**整批原子 vs 逐 split 转发。** 逐个 finalize 并逐个发给 Packager 会让吞吐看起来更高，但一个批次里的 split 共享 checkpoint delta 与 publish lock：若只转发成功的一半，位点推进与文件集合会错位。整批转发换的是一致性，代价是一个慢 split 拖住整批。

**Blocking 运行时 vs 异步运行时。** tantivy 的刷盘是阻塞的，放进 Blocking 池不会挤占其他 actor 的异步任务；代价是线程切换与限流配置更复杂。序列化器与打包器都选 Blocking，形成一条「重活专用车道」。

**零容量邮箱 vs 有界队列。** `Bounded(0)` 把背压顶到上游，避免内存里堆积待序列化的 builder；代价是 `Indexer` 可能在 finalize 期间停摆。对 CPU 密集步骤，停摆比 OOM 更可接受。

**IoControls 热替换 vs 构造期注入。** 目录从 indexer 阶段就存在，序列化阶段换一份控制策略比重建目录便宜；代价是 `set_io_controls` 的调用点必须被严格审查，漏掉一次就会让限流与 kill switch 失效。

**保守的 protect zone vs 完全依赖受控目录。** 源码 TODO 承认两者可能重复，但保留保护区让关闭语义不依赖 Directory 内部的写粒度，属于「宁可多一层也不赌」的取舍。

## 边界与常见误解

**误解一：以为序列化器自己写段文件。** 不是。它只注入 `IoControls` 并调用 `IndexedSplitBuilder::finalize()`，实际的段文件与 meta.json 由 tantivy 写出。

**误解二：以为「不会半可用 split」靠写文件顺序保证。** 不靠顺序。靠的是整批转发边界：任何一个 finalize 失败，整批都不进入 Packager、更不会上传与发布。

**误解三：以为 `Bounded(0)` 是「不限制」。** 恰恰相反，它是零容量：上游必须等序列化器接手才能投递，背压被顶到 `Indexer`。

**误解四：以为 `finalize` 只有一条路径。** 有两条。`doc_id_clusterer_opt` 为 `Some` 时走 `finalize_with_doc_id_mapping`，否则走普通 `finalize`。

**误解五：以为内存索引 persist 之后 RAM 被清空。** 不清空。`persist` 只拷文件；返回磁盘索引是为了让打包阶段不持有 RAM 文件，原 RAM 句柄在 block 结束时才 drop。

**误解六：以为 `EmptySplit` 也要 finalize。** 不用。它没有 builder，序列化器原样转给 Packager，只让 checkpoint 穿过流水线。

**误解七：以为 `merge_task_opt` 总是 `None`。** 在索引管道里是 `None`，但同一个序列化器也被合并/删除管道复用，那时它会带上真实的 `MergeTask`。

**误解八：以为 `num_docs` 在打包时重算。** 不重算。它在 builder 阶段累加，finalize 后随 `SplitAttrs` 一路带到 `SplitMetadata`。

**误解九：以为序列化器会消费 checkpoint delta。** 不会。它只是把 `checkpoint_delta_opt` 与 `publish_lock` 原样装进 `IndexedSplitBatch` 转发，真正推进位点的是 Publisher 在 metastore 上做的那次原子提交。

**误解十：以为 `uncompressed_docs_size_in_bytes` 只算有效文档。** 不是。源码注释写明它统计的是发给 indexer 的所有文档字节和，valid 与 invalid 都算——它与 `num_docs` 的口径不同，前者描述写入体量，后者描述可搜索文档数。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-indexing/src/actors/index_serializer.rs` | `IndexSerializer` / `IndexedSplitBatchBuilder` | 序列化 actor 与整批处理入口 |
| 同上 | `IoControls` / `protect_zone` | 写入控制注入与保护区 |
| `quickwit/quickwit-indexing/src/models/indexed_split.rs` | `IndexedSplitBuilder` / `finalize` | 封口动作与两条写入路径 |
| 同上 | `IndexedSplit` / `CommitTrigger` | 封口后的快照与六种提交触发 |
| `quickwit/quickwit-indexing/src/models/split_attrs.rs` | `SplitAttrs` / `create_split_metadata` | 统计字段及其到元数据的搬运 |
| `quickwit/quickwit-indexing/src/controlled_directory.rs` | `ControlledDirectory` / `BUFFER_NUM_BYTES` | 写控闸门与 8 KB 缓冲 |
| `quickwit/quickwit-indexing/src/actors/indexer.rs` | `create_indexed_split_builder` / `OTHER_PARTITION_ID` | builder 的来源与超限分区兜底 |

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit-indexing/actors/index_serializer.rs` 与 `models/indexed_split.rs`。
- [Quickwit split 格式文档](https://github.com/quickwit-oss/quickwit/blob/main/docs/internals/split-format.md)：段文件与 footer 的最终布局。
- [tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`SingleSegmentIndexWriter::finalize` 的写入语义。

## 与主核 / AI 的关系

主核把写入拆成「WAL 追加 + 页刷盘」，写坏一页可以靠 WAL 重放补齐；quickwit 把写入拆成「内存索引封口 + 整批转发」，封口失败就整批丢弃、靠 source 的 checkpoint 重放。前者追求行级一致性与即时可见，后者追求批级原子性与对象存储经济性。

三条启示：**其一，把「不可变」做成架构级假设，落盘点就要一次成型**——`finalize` 之后没有回头路，统计与正文一起定型，省掉二次校验。**其二，背压要放在昂贵步骤的入口**——`Bounded(0)` 让 CPU 密集的序列化直接顶住上游，比在队列里堆积半成品安全。**其三，失败边界要显式选择**——整批转发把「哪些文件算一批」变成一个可评审的边界，比让下游猜测「这一半是不是完整的」更可维护。给 agent 设计写入管道时，这三条同样成立：一次成型、入口背压、显式批次边界。
