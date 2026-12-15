---
project: quickwit
feature: uploader-remote-storage
title: Uploader 与远端存储：先 stage 再上传，最后才交给发布者
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-indexing/src/actors/uploader.rs
    symbols: [Uploader, UploaderType, SplitsUpdateMailbox, SplitsUpdateSender, prepare_split_for_upload, upload_split, make_publish_operation, create_split_recovery_metadata]
  - path: quickwit/quickwit-indexing/src/actors/sequencer.rs
    symbols: [Sequencer, SequencerCommand, Discard, Proceed]
  - path: quickwit/quickwit-indexing/src/split_store/indexing_split_store.rs
    symbols: [IndexingSplitStore, store_split, move_into_cache]
  - path: quickwit/quickwit-storage/src/object_storage/s3_compatible_storage.rs
    symbols: [put_single_part, put_single_part_single_try, is_retryable, abort_multipart_upload]
  - path: quickwit/quickwit-common/src/retry.rs
    symbols: [Retry, Transient, Permanent, retry]
  - path: quickwit/quickwit-indexing/src/models/publisher_message.rs
    symbols: [SplitsUpdate]
---

# Uploader 与远端存储：先 stage 再上传，最后才交给发布者

## 先讲个场景

一批文档已经在本地被封口成段文件、又被 `Packager` 压成一个 `.split` bundle，现在要把它放进对象存储并让搜索看得见。直觉做法是「传上去，然后告诉 metastore 我传好了」，但这里有两个先后问题会立刻冒出来。

第一个问题是**顺序**：metastore 有一条硬规矩——「If a split has a file in the storage, it MUST be registered in the metastore」和「Before creating any file, we need to stage the split」。也就是说，文件出现在对象存储之前，split 必须先在 metastore 里登记为 `Staged`，否则 GC 会把这个「没主人的文件」当垃圾扫掉。所以真实顺序是反直觉的：**先在 metastore 里登记（stage），再把字节写到远端，最后才把登记升级成可见（publish）**。中间任何一步失败，split 都停在 `Staged`——搜索的 root 规划只挑 `Published`，因此一个传了一半的 split 永远不会出现在查询结果里。

第二个问题是**失败**：S3 会把网络抖动、限流这类瞬时错误和「参数错了」「凭证无效」这类永久错误混在 SDK 的同一个错误类型里返回。如果把两者一视同仁，网络抖一下就会把整条索引管道判死；如果把永久错误也无限重试，坏请求就永远卡在那里。源码把这件事拆成两层：底层存储用 `Retry::Transient` 与 `Retry::Permanent` 区分，瞬时错误由 `aws_retry` 吸收；uploader 层只看到「这次上传最终成功了没有」，失败就以故障杀掉 kill switch。这一页把从 `PackagedSplitBatch` 进入 `Uploader`、到 `SplitsUpdate` 离开、中间经过 stage、上传、重试、丢弃分叉的完整链路讲清楚。

## 一句话职责

`Uploader` 是索引管道里「字节出门」的那一站：拿到一批 `PackagedSplitBatch` 后先把每条 split 的元数据在 metastore 里 `stage_splits`，再通过 `IndexingSplitStore::store_split` 把 bundle 写到对象存储，全部成功后用 `make_publish_operation` 组装一条 `SplitsUpdate`，经 `SplitsUpdateSender` 发往 `Sequencer`（索引管道，保证发布有序）或直接发往 `Publisher`（合并/删除管道，顺序无关）；失败路径一律不发发布消息，从而不会污染 metastore。

## 机制是什么

### stage、upload、publish：三段各有独立职责

uploader 把「让一批 split 可见」拆成三次外部动作，每一次都是一个可能的失败点，也各自解决一个问题。`stage_splits` 在 metastore 里写入 split 的元数据（id、时间范围、tag、文档数、footer 偏移、内嵌的恢复元数据），状态是 `Staged`，此时搜索不可见——这一步先做，是为了满足「文件必须有主人」的硬规矩，让 GC 不会在上传途中把文件扫掉。`store_split` 把 bundle 字节推到对象存储，这是唯一真正搬大数据的一步，也是最慢、最容易失败的一步。`SplitsUpdate` 把「这批可以发布了」连同 checkpoint 增量一起交给下游 actor，由 `Publisher` 完成最终的状态提升。三段之间的不变量是：**只有第二段全部成功，第三段才会被发出**。任何一段失败都不会产生一条指向不存在文件的发布消息，这正是「查询为什么不会看到不存在的 split」的答案。

<figure class="wiki-viz" data-viz="quickwit-uploader-stage-upload-state" data-kind="state-diff" data-title="stage、upload、publish 三步里 split 状态与文件可见性的变化"></figure>

### 两类下游邮箱：顺序敏感与顺序无关

`SplitsUpdateMailbox` 只有两个变体：`Sequencer(Mailbox<Sequencer<Publisher>>)` 与 `Publisher(Mailbox<Publisher>)`。索引管道必须走前者——源码注释写得很清楚，索引管道要让 split 的发布顺序和 indexer/packager 的产生顺序一致，保证 checkpoint 里没有「洞」；合并与删除管道里，split 的发布顺序无所谓，直接发 `Publisher` 省掉一层代理。`get_split_update_sender` 为两种邮箱构造两种 sender：`Sequencer` 分支先 `oneshot::channel` 拿到一个 `SequencerCommand<SplitsUpdate>` 的发送端，把接收端立刻发给 sequencer 占位；`Publisher` 分支只是克隆邮箱。这个「先占位、后填值」的设计让上传可以并发完成，而发布仍然严格按占位顺序推进。

### 两把信号量把索引管道和合并管道隔开

`CONCURRENT_UPLOAD_PERMITS_INDEX` 与 `CONCURRENT_UPLOAD_PERMITS_MERGE` 是两个 `OnceLock<Semaphore>`，上限都来自索引器配置的 `max_concurrent_split_uploads`。源码注释点明动机：合并管道天生不规则，不能让它占满上传配额、把索引管道的吞吐拖下来。三个 `UploaderType` 里，`IndexUploader` 用 INDEX 信号量，`MergeUploader` 与 `DeleteUploader` 共用 MERGE 信号量。`acquire_semaphore` 在 `protect_zone()` 保护区内获取 permit，并把剩余许可数写进 `AVAILABLE_CONCURRENT_UPLOAD_PERMITS` 指标，分别打上 `indexer` 与 `merger` 标签。

### 背压靠 Bounded(0) 而不是大队列

`queue_capacity()` 返回 `QueueCapacity::Bounded(0)`，注释解释得很直白：uploader 只是派生上传任务，信号量本身已经在充当队列容量；而每条消息都是对 split 目录的一个 handle，攒大队列代价很高，所以这里需要激进的背压。容量 0 意味着上游 packager 必须等 uploader 接住消息才能继续——这是一种「以 سب siendo 信号量为准」的流控：真正的并发上限在信号量，邮箱只是不允许在它前面堆积。

### 它不解决什么

uploader **不做** checkpoint 的推进——那由 `Publisher` 在一个 metastore 事务里完成；它只把 checkpoint 增量原样塞进 `SplitsUpdate`。uploader **不做** split 的可见性提升——`Staged` 到 `Published` 的跃迁发生在 `Publisher`。uploader **不重试**失败的上传——它调用 `kill_switch.kill_with_fault` 让整条管道进入故障态，重来由上层 actor 监管重派生负责。uploader **不决定**某条 split 是否成熟——`is_mature` 的判断被委托给 `IndexingSplitStore::store_split`，只影响「要不要留一份本地缓存」，不影响上传本身。

### 上下游是谁

上游是 `Packager`，产出 `PackagedSplitBatch`（一批 `PackagedSplit` 加一个可选的 checkpoint 增量、`PublishLock`、可选的 `MergeTask`）。下游是 `Sequencer<Publisher>` 或 `Publisher`，再往后是 metastore 与对象存储。`EventBroker` 是旁路：stage 之后 `publish(ReportSplitsRequest { report_splits })` 把「这批 split 存在哪个存储 uri」广播给订阅者，与发布正确性无关。

## 数据结构长什么样

### Uploader 的九字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `uploader_type` | `UploaderType` | 索引 / 合并 / 删除三种形态，决定用哪把信号量与指标标签 |
| `metastore` | `MetastoreServiceClient` | 远程 metastore 客户端，只调 `stage_splits` |
| `merge_policy` | `Arc<dyn MergePolicy>` | 与保留策略一起决定 split 的成熟度元数据 |
| `retention_policy` | `Option<RetentionPolicy>` | 同上，写进 split 元数据 |
| `split_store` | `IndexingSplitStore` | 远端字节存储的包装，负责上传与本地缓存 |
| `split_update_mailbox` | `SplitsUpdateMailbox` | 决定发布消息发往 sequencer 还是 publisher |
| `max_concurrent_split_uploads` | `usize` | 信号量的初始许可数 |
| `counters` | `UploaderCounters` | 已 stage / 已上传的 split 计数 |
| `event_broker` | `EventBroker` | 广播 `ReportSplitsRequest` |

`UploaderCounters` 只有两个 `Arc<AtomicU64>`：`num_staged_splits` 在 `stage_splits` 成功后加上 `split_metadata_list.len()`，`num_uploaded_splits` 在每次 `upload_split` 成功后 `fetch_add(1, Ordering::SeqCst)`。两个计数器作为 `ObservableState` 暴露给监管层——注意两者的语义不同：stage 计数按整批累加，upload 计数按单条累加，因为它们各自标记的是不同层级的成功事件。

### SplitsUpdateMailbox 与 SplitsUpdateSender 的一一对应

| 变体 | sender 形态 | 转发方式 | 顺序保证 |
|---|---|---|---|
| `Sequencer` | `Sender<SequencerCommand<SplitsUpdate>>` | `oneshot` 发 `Proceed` | sequencer 按接收端入队顺序 resolve |
| `Publisher` | `Mailbox<Publisher>` | `ctx.send_message` | 无，直接进发布者邮箱 |

`SplitsUpdateSender::discard()` 只对 `Sequencer` 变体做事：发一条 `SequencerCommand::Discard`，让 sequencer 把那个占位点丢弃而不转发；`Publisher` 变体的 `discard()` 什么都不做。这个差异很重要——索引管道里，一个失败的批次必须在序列里留一个「空位」被丢弃，否则后续批次的发布顺序会错位；合并管道没有序列概念，丢弃就是真的什么都不做。

### SequencerCommand：一个两值枚举撑起顺序

`SequencerCommand<T>` 只有 `Discard` 与 `Proceed(T)` 两个变体。`Sequencer` 的 handler 接收 `oneshot::Receiver<SequencerCommand<M>>`，用 `ctx.protect_future(message).await` 等它 resolve；只有 `Proceed(msg)` 才 `ctx.send_message(&self.mailbox, msg)` 转发给目标 actor，`Discard` 则直接跳过。sequencer 的邮箱容量由构造时的 `QueueCapacity` 决定，源码注释提醒它必须大到能装下所有并发生产者的占位消息，否则邮箱背压会把并发上限压得比信号量还低。

### `prepare_split_for_upload` 产出的两样东西

对每个 `PackagedSplit`，`prepare_split_for_upload` 返回 `(SplitMetadata, SplitPayload)`。它先用一个默认的 `footer_offsets`（此时还不知道），调 `create_split_metadata` 生成元数据；再把元数据连同 `replaced_split_ids` 交给 `create_split_recovery_metadata`，序列化成内嵌的恢复条目；然后用 `SplitPayloadBuilder::get_split_payload` 把 split 文件、字段元数据、恢复条目、hotcache 一起打成 `SplitPayload`；最后把 `split_payload.footer_range` 回填到元数据的 `footer_offsets`。这一「先占位、后回填」的两步是必要的：footer 偏移只有把字节真正拼起来之后才算得出来，而恢复元数据必须在打包前就写进去。

### `make_publish_operation` 的载荷

`make_publish_operation` 用 `assert!(!packaged_splits_and_metadatas.is_empty())` 断言非空，然后构造 `SplitsUpdate`：`new_splits` 取自各条 split 的元数据，`replaced_split_ids` 由所有 split 的 `split_attrs.replaced_split_ids` 展平后收进 `HashSet` 去重，`checkpoint_delta_opt`、`publish_lock`、`merge_task`、`parent_span` 原样透传。去重是为了避免同一个旧 split 因为出现在多个新 split 的血缘里而被重复标记删除。

## 怎么实现的

### 第一步：接住批次并抢 permit

`Handler<PackagedSplitBatch>::handle` 用 `#[instrument(name = "uploader", parent = batch.batch_parent_span.id(), skip_all)]` 挂进父 trace，然后打 `fail_point!("uploader:before")` 测试钩子。第一件事是 `get_split_update_sender` 拿到 sender——sequencer 分支在这里就把 oneshot 接收端发出去占位。接着 `acquire_semaphore(ctx)` 在保护区内拿 permit；若 kill switch 已经死了，打一条 warn 并直接返回 `ActorExitStatus::Killed`。

### 第二步：派生上传任务，主 actor 立刻返回

拿到 permit 后，handle 把 metastore、split_store、counters、index_uid、ctx 克隆、merge_policy、retention_policy、event_broker 全都 move 进一个 `spawn_named_task` 异步任务，命名为 `upload_single_task`，用 `Span::current()` 串起 trace。主 actor 打完 `fail_point!("uploader:intask:after")` 就返回 `Ok(())`——真正的上传在后台任务里跑。这正是 `Bounded(0)` 能成立的原因：actor 本身只做派生，耗时动作不占用邮箱处理时间。

### 第三步：逐条准备，publish_lock 死了就 discard

后台任务遍历 `batch.splits`。每条先检查 `batch.publish_lock.is_dead()`：若死了，打一条 info「splits' publish lock is dead」，调 `split_update_sender.discard()` 在当前序列里丢弃这个占位，然后 `return`——整批都不再上传。注意这个检查在 `prepare_split_for_upload` 之前，所以锁死时连元数据都不会构造。若锁还活着，就调 `prepare_split_for_upload`；它失败则打 error 并 `return`，同样不发发布消息。

### 第四步：先 stage 再上传

所有 split 都准备好后，任务调 `StageSplitsRequest::try_from_splits_metadata(index_uid, split_metadata_list.clone())` 构造请求，再 `metastore.stage_splits(...).await`；失败打 error 并 `return`。成功后 `num_staged_splits` 加上列表长度，并 `event_broker.publish(ReportSplitsRequest { report_splits })` 广播存储位置。然后才进入上传循环——**stage 严格在 upload 之前**，这是满足 metastore 硬规矩的关键顺序。

### 第五步：上传失败杀 kill switch，成功才继续

对每条 split 调 `upload_split(&packaged_split, &metadata, split_payload, &split_store, counters.clone())`。它内部只是 `split_store.store_split(split_metadata, scratch_dir, Box::new(split_payload)).await`，成功后把 `num_uploaded_splits` 加一。若返回 `Err`，任务调 `kill_switch.kill_with_fault(error.context("failed to upload split `…`"))` 然后 `return`——没有 `SplitsUpdate` 被发出，metastore 里的 split 停在 `Staged`，搜索看不到它。这就是「网络抖动（若底层重试耗尽）或永久错误不会污染 metastore」的落点。

### 第六步：全部成功后才发发布消息

上传循环全部通过后，任务调 `make_publish_operation` 组装 `SplitsUpdate`，再根据 sender 类型选目标名字（`sequencer` 或 `publisher`），调 `split_update_sender.send(splits_update, &ctx_clone).await`。`Sequencer` 分支通过 oneshot 发 `Proceed`，`Publisher` 分支用 `ctx.send_message`。发送失败只打 error；最后 `mem::drop(permit_guard)` 把 permit 显式移进异步任务——注释说明这是为了强制 permit guard 的生命周期跟任务走，而不是在 handle 返回时就释放。

### 第七步：底层的 Transient / Permanent 分派

真正的重试在存储层。`S3CompatibleObjectStorage::put_single_part` 用 `aws_retry(&self.retry_params, || ...)` 包住 `put_single_part_single_try`；后者在 SDK 错误上调 `sdk_error.is_retryable()`，可重试就包成 `Retry::Transient(StorageError::from(sdk_error))`，否则包成 `Retry::Permanent(...)`。`Retry<E>` 枚举只有这两个变体，其 `is_retryable()` 对 `Transient` 返回真、对 `Permanent` 返回假，`retry` 函数据此决定是否再来一次。分段上传路径 `put_multipart` 里每一段都各自 `aws_retry`，全部失败则 `abort_multipart_upload` 清掉已上传的分段——中间态不会留在一个可见的对象里。uploader 层看到的只是「最终 Ok 还是 Err」，重试细节完全被封装在存储层。

### 第八步：空批次的特殊路径

`Handler<EmptySplit>` 是另一条出口：没有新 split 可传，但仍要推进 checkpoint。它直接构造一个 `new_splits` 为空、`checkpoint_delta_opt` 有值的 `SplitsUpdate`，调 `sender.send` 发出。这条路径完全跳过 stage 与 upload——没有文件要登记，也没有字节要传——但发布消息仍然要走，否则 source 会卡在同一位点反复重试。它与 f16 讲的 Publisher 空批次处理是同一条链路的两端。

<figure class="wiki-viz" data-viz="quickwit-uploader-fail-branch" data-kind="flow-chart" data-title="上传失败时的重试与丢弃分支：底层 Transient 重试、永久错误与 publish_lock 死亡"></figure>

<figure class="wiki-viz" data-viz="quickwit-uploader-publish-path" data-kind="sequence-diagram" data-title="上传完成消息从 Uploader 经 Sequencer 回到 Publisher 的路径"></figure>

## 一次操作里数据怎么变

一批两个 split 从进入 uploader 到发布，各处的状态这样演变：

| 步 | 动作 | metastore 状态 | 对象存储 | sender 序列 |
|---|---|---|---|---|
| 0 | `PackagedSplitBatch` 到达 | — | — | sequencer 占位已入队 |
| 1 | `acquire_semaphore` | — | — | 占位等待填充 |
| 2 | `prepare_split_for_upload` ×2 | — | — | 仍在等 |
| 3 | `stage_splits` | 两条 split = `Staged` | 无文件 | 仍在等 |
| 4 | `store_split` ×2 | 仍是 `Staged` | `.split` 文件出现 | 仍在等 |
| 5 | `make_publish_operation` | 仍是 `Staged` | 文件完整 | `Proceed(SplitsUpdate)` |
| 6 | sequencer resolve | 仍是 `Staged` | 文件完整 | 消息进 Publisher 邮箱 |
| 7 | Publisher 提交（f16） | 两条 → `Published` | 文件完整 | — |

### 三个失败点停在哪里

第 3 步的 `stage_splits` 失败：metastore 没有任何记录，文件也没上传，sender 里那个占位永远不会被填充——因为任务在 `return` 前没有调 `discard()`。这是一个值得注意的细节：stage 失败走的是「静默返回」而非「显式丢弃」，sequencer 会一直等在 `protect_future(message)` 上，直到整条管道被关停。第 4 步的 `store_split` 失败：`kill_switch.kill_with_fault` 让管道进入故障态，同样不发发布消息，两份 split 停在 `Staged`——它们的文件可能只传了一半，但因为不可见，不会被查到；GC 稍后按 `Staged` 超时规则回收。publish_lock 在第 2 步之前死亡：`discard()` 在序列里留下一个空位，后续批次照常发布，checkpoint 不会出现空洞。

### 谁来保证「文件存在才发布」

不是靠 uploader 里的某一行断言，而是靠控制流：发 `SplitsUpdate` 的那行代码位于上传循环之后，任何上传失败都会在它之前 `return`。加之 `Publisher` 只会发布 metastore 里已 `Staged` 的 split，而 stage 又严格在 upload 之前——三层顺序叠加，才得到「查询不会看到不存在的 split」这个性质。把它理解成一条不变量比理解成一个检查更准确：这里没有 `if file_exists then publish`，而是「能走到 publish 的路径上，文件必然已经传完」。

### 计数器的口径差异

`num_staged_splits` 在 stage 成功后一次加整批长度，`num_uploaded_splits` 在每条上传成功后逐条加一。因此在上传进行中，一个观察到两个计数器的监管者会看到前者领先于后者——这个差值正好是「还在上传中的 split 数」。它不是 bug，而是把两个阶段的成功分别记账，便于定位卡在上传还是卡在 stage。

## 关键取舍

**先 stage 后上传 vs 先上传后登记。** 前者满足 metastore「文件必须有主人」的硬规矩，代价是 metastore 里会短暂存在指向尚不存在文件的 `Staged` 记录；后者看起来更干净，但上传途中 GC 会把「没主人的文件」当垃圾扫掉。quickwit 选择前者，用一条可恢复的中间态换 GC 的正确性。

**失败即杀 kill switch vs 就地重试整批。** uploader 不在自己这一层重试，底层存储层已经吸收了 Transient 错误；若重试仍失败，说明问题超出瞬时抖动，交给监管重派生整条管道更干净。代价是恢复粒度较粗——一批里某个 split 坏掉会拖累同批其它 split，但换来的是 uploader 逻辑极简。

**Sequencer 占位 vs 上传后排序。** 让每个并发上传任务先在序列里占位、完成后填值，上传就能并发而发布仍有序；代价是 sequencer 邮箱必须足够大、且失败批次要显式 `discard`，否则序列会卡住。索引管道接受这份复杂度，因为 checkpoint 无洞是硬要求。

**Bounded(0) vs 大队列。** 容量 0 让背压直接传到 packager，杜绝在邮箱里堆积 split 目录 handle；代价是任何下游抖动都会立刻反压到上游，没有缓冲余量。这里选择「宁可早背压」是因为每条消息都持有文件资源，攒着才危险。

**索引与合并分用信号量 vs 共享。** 共享会让不规则的合并任务占满配额、拖慢实时索引；拆成两把信号量各管一摊，代价是两个全局 `OnceLock` 与两套指标标签，但索引吞吐因此不受合并影响。

## 边界与常见误解

**误解一：以为 uploader 会重试失败的上传。** 不。重试在 `S3CompatibleObjectStorage` 的 `aws_retry` 里，按 `Retry::Transient` / `Retry::Permanent` 区分；uploader 层看到最终失败就 `kill_switch.kill_with_fault`，交给监管重派生。

**误解二：以为上传成功后 split 就已可搜。** 不。上传成功后 split 仍是 `Staged`，只有 `Publisher` 在一次 metastore 事务里把它提升为 `Published` 才可见。uploader 只负责「字节到位 + 通知发布者」。

**误解三：以为所有下游都经过 Sequencer。** 不。只有索引管道走 `Sequencer` 以保证发布有序；合并与删除管道直接用 `SplitsUpdateMailbox::Publisher` 发到发布者邮箱，因为它们没有需要严格排序的 checkpoint 增量。

**误解四：以为 stage 失败也会 discard 序列占位。** 不。stage 失败走静默 `return`，没有调 `discard()`；只有 `publish_lock` 死亡那条路径才显式丢弃。这是源码里一处不对称的行为。

**误解五：以为 `footer_offsets` 在 stage 时就已经算好。** 不。`prepare_split_for_upload` 先用默认值构造元数据，等 `get_split_payload` 把字节拼好之后才把 `split_payload.footer_range` 回填进去。

**误解六：以为 `IndexUploader` 与 `DeleteUploader` 用不同信号量。** 不。`DeleteUploader` 与 `MergeUploader` 共用 `CONCURRENT_UPLOAD_PERMITS_MERGE`，只有 `IndexUploader` 单独用 INDEX 信号量。

**误解七：以为 `QueueCapacity::Bounded(0)` 意味着消息会被丢弃。** 不。它意味着邮箱不缓冲、上游必须等下游接住；消息不会丢，只是背压会立刻传导。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-indexing/src/actors/uploader.rs` | `Uploader` / `UploaderType` | 上传 actor 与三种运行形态、两把信号量 |
| 同上 | `SplitsUpdateMailbox` / `SplitsUpdateSender` | 两种下游邮箱与 send/discard 分派 |
| 同上 | `prepare_split_for_upload` / `create_split_recovery_metadata` | 元数据准备与内嵌恢复条目 |
| 同上 | `upload_split` / `make_publish_operation` | 上传调用与发布载荷组装 |
| `quickwit/quickwit-indexing/src/actors/sequencer.rs` | `Sequencer` / `SequencerCommand` | 占位排序、Discard 与 Proceed |
| `quickwit/quickwit-indexing/src/split_store/indexing_split_store.rs` | `store_split` / `move_into_cache` | 远端上传与未成熟 split 的本地缓存 |
| `quickwit/quickwit-storage/src/object_storage/s3_compatible_storage.rs` | `put_single_part` / `abort_multipart_upload` | 底层 Transient/Permanent 重试与分段清理 |
| `quickwit/quickwit-common/src/retry.rs` | `Retry` / `retry` | 瞬时与永久错误的分派原语 |
| `quickwit/quickwit-indexing/src/models/publisher_message.rs` | `SplitsUpdate` | 发布消息载荷 |

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit-indexing/src/actors/uploader.rs`、`sequencer.rs` 与 `quickwit-storage` 的上传实现。
- [Quickwit split 格式文档](https://github.com/quickwit-oss/quickwit/blob/main/docs/internals/split-format.md)：`.split` bundle 的尾部布局与 footer 偏移。
- [AWS S3 超时与重试最佳实践](https://docs.aws.amazon.com/whitepapers/latest/s3-optimizing-performance-best-practices/timeouts-and-retries-for-latency-sensitive-applications.html)：源码注释引用的「积极重试」依据。

## 与主核 / AI 的关系

主核的写入在单进程内靠 WAL 与锁保证「日志先于数据」；quickwit 把这条顺序约束搬到了跨服务的两次网络调用上：先 stage（写元数据），再 upload（写字节），最后 publish（提升可见）。对照这一页，四条工程启示：

1. **先登记再搬字节，让垃圾收集有据可依。** 分布式存储里「先写文件再登记」会留下无主对象，GC 无法区分它和垃圾。给 agent 设计外部写流程时，「先占位登记、再搬数据、最后确认」是比「做完再说」更稳的顺序。

2. **把瞬时错误和永久错误分层处理。** 底层 SDK 用 `Retry::Transient` / `Permanent` 吸收抖动，上层 actor 只看最终结果并决定杀管道——两层各自解决不同尺度的问题。给 agent 写重试逻辑时，区分「抖动」与「坏请求」比统一重试次数更重要。

3. **并发执行、顺序提交。** sequencer 用「先占位、后填值」让上传并发而发布有序，代价是失败批次必须显式丢弃。凡是需要「执行可并行、提交须有序」的场景，这个代理模式都适用。

4. **能走到提交的代码路径本身就是断言。** 这里没有 `if file_exists then publish`，而是把 publish 放在上传循环之后——错误的路径根本到不了那一行。用控制流表达不变量，比到处写检查更难被绕过，也更容易被测试钉死。
