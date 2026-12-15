---
project: quickwit
feature: sequencer-ordering
title: Sequencer 的顺序保证：并发上传与按位置放行
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-indexing/src/actors/sequencer.rs
    symbols: [Sequencer, SequencerCommand, Discard, Proceed, Handler, queue_capacity]
  - path: quickwit/quickwit-indexing/src/actors/uploader.rs
    symbols: [SplitsUpdateMailbox, SplitsUpdateSender, get_split_update_sender, discard, send, Uploader, max_concurrent_split_uploads]
  - path: quickwit/quickwit-indexing/src/actors/indexing_pipeline.rs
    symbols: [Sequencer, QueueCapacity, max_concurrent_split_uploads_index, publisher_mailbox, sequencer_mailbox]
  - path: quickwit/quickwit-actors/src/mailbox.rs
    symbols: [Mailbox, send_message, QueueCapacity]
  - path: quickwit/quickwit-indexing/src/models/publisher_message.rs
    symbols: [SplitsUpdate, new_splits, checkpoint_delta_opt, replaced_split_ids]
---

# Sequencer 的顺序保证：并发上传与按位置放行

## 先讲个场景

索引流水线按分区写出一批 split，Uploader 把它们并发上传到对象存储。上传耗时取决于 split 大小与网络抖动：第一批可能 200 KB、第二批 2 GB，后者几乎肯定更晚完成。但发布不能被上传完成顺序决定——checkpoint 是一段连续位点区间，若第二批先完成就先发布，metastore 里的位点会先跳到后面，第一批就永远补不回来了（位点回退会造成重复消费）。

Quickwit 的解法很轻：`Uploader` 在真正开始上传之前，先给 `Sequencer` 寄一个 `oneshot::Receiver`，占住队列里的一个位置；上传完成后，再通过这个位置的发送端把 `SequencerCommand::Proceed(SplitsUpdate)` 送回去。`Sequencer` 按它邮箱里 receiver 的到达顺序逐个 await：轮到某个位置时，若发送端已经写好 Proceed 就转发给 Publisher；若写的是 Discard 就跳过；若还没写好，就一直等。于是"消息实际完成的顺序"与"消息被转发的顺序"被解耦——并发上传照跑，发布严格按预约顺序发生。这一页拆开这套预约机制：位置是怎么占的、Discard 为什么必须保留、以及队列容量为什么必须不小于并发上传数。

## 一句话职责

`Sequencer<A>` 是一个泛型代理 actor：生产者先把 `oneshot::Receiver<SequencerCommand<M>>` 依次寄进它的邮箱预约位置，它按邮箱顺序逐个 await 这些 receiver，只对 `Proceed(msg)` 调用 `ctx.send_message(&self.mailbox, msg)` 转发给目标 actor，`Discard` 则占着位置但什么都不做。在 Quickwit 里它夹在 `Uploader` 与 `Publisher` 之间，让并发上传的 split 按被创建的顺序发布。

## 机制是什么

### 它不是"按分区排序"，而是"按预约顺序放行"

标题里的"同一个分区按位置顺序进入索引"容易被读成 Sequencer 按 `partition_id` 排序。源码不是这样：它根本不知道分区、`DocId` 或位置号这些概念，它只知道"消息寄进我邮箱的先后就是顺序"。真正把顺序定义好的是上游——`Uploader` 在处理每个 `PackagedSplitBatch` 时，**在 spawn 上传任务之前**先 `get_split_update_sender`，把 receiver 发进 sequencer 邮箱。两个批次谁先占位置，谁就先发布；上传完成得再快也不能插队。

所以顺序保证的准确表述是：**预约顺序 = 生产顺序 = 发布顺序**，与上传完成顺序无关。分区之间的"互不阻塞"来自上传任务并发执行，而不是 Sequencer 内部有什么分区调度器——它对所有消息一视同仁，逐条按队列顺序处理。

### oneshot 预约的三个角色

一次预约涉及三个对象：`oneshot::Sender<SequencerCommand<SplitsUpdate>>`（握在 Uploader 的异步任务手里）、`oneshot::Receiver<...>`（已经躺在 Sequencer 邮箱里），以及 `SplitsUpdate` 本身（只在 Proceed 时随 sender 送过去）。`SplitsUpdate` 带 `new_splits`、`replaced_split_ids`、`checkpoint_delta_opt` 等字段——这些正是 Publisher 做 `PublishSplits` 的原料。

关键在于 receiver 先入队、sender 后填值：`ctx.send_message(sequencer_mailbox, split_uploaded_rx).await?` 把 receiver 发进邮箱时，sender 还什么都没送；等上传、stage、payload 准备都做完，才 `split_uploaded_tx.send(SequencerCommand::Proceed(split_update))`。Sequencer 的 handler 在 `ctx.protect_future(message).await` 处阻塞，直到轮到它且发送端写好值。

<figure class="wiki-viz" data-viz="quickwit-sequencer-reservation-flow" data-kind="flow-chart" data-title="Sequencer 按预约位置放行的判定：Proceed 转发、Discard 跳过、未到则等待"></figure>

### Discard 是"占位但不发布"

若一批 split 的 `publish_lock` 在上载任务执行期间死了（说明这一代管道已被新管道取代），源码走 `split_update_sender.discard()`，它给 sender 送 `SequencerCommand::Discard`。Sequencer 收到后什么都不做——但这个 receiver 已经占了队列位置，后面已经预约的位置仍然排在它之后。这样设计的原因是：如果失败批次直接不预约，后面批次的发布顺序虽然也对，但取消信号无法与"已预约但还没轮到"的位置对齐；保留一个空位让队列语义自洽。

`SplitsUpdateSender::discard()` 只在 Sequencer 变体下有意义；若发送失败（`send` 返回 Err，说明 Sequencer 已死），它 `bail!("failed to send cancel command to sequencer: it is probably dead")`。Publisher 直连路径（合并/删除管道）没有 sender，自然也不需要 Discard。

### 队列容量必须兜住所有并发生产者

`Sequencer::new(mailbox, queue_capacity)` 的注释写明：队列必须大到能容纳所有并发生产者的预约，否则它的背压会变成比生产者信号量更低的并发上限。在索引流水线里，`indexing_pipeline.rs` 用 `QueueCapacity::Bounded(self.params.max_concurrent_split_uploads_index)` 构造 Sequencer——同一个数字也是 Uploader 的 `max_concurrent_split_uploads` 与信号量容量。三者对齐后，最坏情况下所有上传任务都占着一个预约，邮箱刚好装得下，不会有人被额外的背压卡住。

`Mailbox` 的底层是 `channel_with_priority` 的双通道：高优先级放命令与定时消息，低优先级放普通消息。Sequencer 收到的 receiver 是低优先级消息，`QueueCapacity::Bounded` 只限制低优先级通道的容量。

### 它只用于索引管道，不用于合并/删除

`SplitsUpdateMailbox` 有两个变体：`Sequencer(Mailbox<Sequencer<Publisher>>)` 与 `Publisher(Mailbox<Publisher>)`。源码注释把理由写得清清楚楚：索引管道要按 indexer/packager 的生产顺序发布 split，避免 checkpoint 出现"空洞"，所以走 Sequencer；合并与删除管道里发布顺序无关紧要，直接发给 Publisher 即可，省掉一层代理。这个分支说明 Sequencer 不是全局必需件，而是为"位点连续性"这个特定约束付的代价。

<figure class="wiki-viz" data-viz="quickwit-sequencer-reservation-slots" data-kind="collection-state" data-title="Sequencer 预约队列的三种槽位：待填、Proceed、Discard"></figure>

<figure class="wiki-viz" data-viz="quickwit-sequencer-shard-timeline" data-kind="timeline-gantt" data-title="两个分区的 split 上传与 sequencer 放行交错：并行上传、按预约顺序发布"></figure>

## 数据结构长什么样

### Sequencer 本体：两个字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `mailbox` | `Mailbox<A>` | 目标 actor 的邮箱；索引管道里是 Publisher 的邮箱 |
| `queue_capacity` | `QueueCapacity` | 自己的邮箱容量，必须不小于并发生产者数 |

`ObservableState` 是空元组 `()`，`observable_state()` 返回空——Sequencer 不暴露任何内部状态，没有计数器、没有待处理队列的快照。它的全部"状态"就是邮箱里那串尚未 await 的 receiver，由 actor 框架持有。`Actor` 实现里也没有覆写 `name()`、`runtime_handle()` 或 `finalize()`：它是一个极致简单的代理。

### SequencerCommand：两态命令枚举

`SequencerCommand<T: Debug>` 只有两个变体：`Discard`（丢弃位置）与 `Proceed(T)`（转发携带的值）。它不带序号、不带分区键、不带时间戳——顺序完全由 receiver 在邮箱里的位置表达。想引入"按位置号重排"或"跳跃式放行"都不可能，因为 Sequencer 根本没有比较位置的代码。

### Handler 的约束

`impl<A, M> Handler<oneshot::Receiver<SequencerCommand<M>>> for Sequencer<A>` 要求 `A: Actor + Handler<M>`，`M: Send + Sync + 'static + Debug`。这使 Sequencer 对消息类型完全泛型：它不关心 `M` 是 `SplitsUpdate` 还是测试里的 `usize`，只要目标 actor 能处理 `M` 即可。handler 里 `ctx.protect_future(message).await` 取到命令；`if let SequencerCommand::Proceed(msg) = command` 才 `ctx.send_message(&self.mailbox, msg).await`。Discard 分支与 sender 断开（生产者提前 drop）都会让这条位置静默消失。

### SplitsUpdate：被转发的载荷

`SplitsUpdate` 的字段包括 `new_splits: Vec<SplitMetadata>`、`replaced_split_ids: Vec<SplitId>`、`checkpoint_delta_opt: Option<IndexCheckpointDelta>` 等。它正是 Publisher 发布时的输入：新 split 置 Published、被替换的 split 标记删除、checkpoint delta 原子推进。Sequencer 保证的是这些更新**按生产顺序**到达 Publisher，而不是按上传完成顺序。

`checkpoint_delta_opt` 是 Option 而不是裸值，因为合并/删除管道产生的更新可以不携带位点——只有索引管道要推进 checkpoint。这个类型层面的可选性正好对应 `SplitsUpdateMailbox` 的两条路径：走 Sequencer 的索引更新带 delta，直发 Publisher 的合并更新可以没有。Sequencer 自己不查看这个字段，它只是把整个 `SplitsUpdate` 原样转交；位点连续性的责任在上游 Uploader 与下游 Publisher，Sequencer 只负责别把顺序搞乱。换句话说，它守的是"次序"这一条不变式，至于这次更新具体改了哪些 split、推进到哪个位点，它一概不解释也不改写——这也是它能保持泛型、能被测试里的 `usize` 消息复用的原因。

### 邮箱里的 receiver 为什么是低优先级消息

`Mailbox` 底层是 `channel_with_priority` 的双通道：高优先级放 `Command`（暂停、恢复、Nudge、定时消息），低优先级放普通消息。预约用的 receiver 走低优先级，但 `QueueCapacity::Bounded` 只约束低优先级通道——高优先级通道始终无界。这意味着即使所有预约位置都占满、Uploader 被背压卡住，监管命令与 kill switch 仍能立刻送达 Sequencer。对一条"队首可能长期阻塞"的 actor 来说，这是必要的安全阀：取消与杀管道的信号不能被业务消息的背压挡在门外。

### 一个空状态的 Purposely 极简结构

Sequencer 没有计数器、没有 `workbench`、没有乐观并发控制。`ObservableState = ()` 与空 `observable_state()` 不是偷懒，而是声明"这段没有可观测的内部世界"——它的状态完全等于 actor 邮箱里待处理的 receiver 序列，而那是框架的东西。任何想给 Sequencer 加观测的尝试，本质上都是在重复框架已经维护的队列视图。

### Uploader 侧的两个枚举

`SplitsUpdateMailbox` 决定"预约还是直发"；`SplitsUpdateSender` 是预约后的句柄，分 `Sequencer(Sender<...>)` 与 `Publisher(Mailbox<Publisher>)` 两个变体。`get_split_update_sender` 在 Sequencer 分支里当场建 channel 并把 receiver 发进邮箱，返回 sender；Publisher 分支只克隆邮箱。`send` 与 `discard` 两个方法对两个分支分别处理：Sequencer 分支写 channel，Publisher 分支直接 `ctx.send_message`。

## 怎么实现的

### 第一步：索引流水线构造 Sequencer

`indexing_pipeline.rs` 的 `spawn_pipeline` 先建 Publisher，再建 Sequencer：`Sequencer::new(publisher_mailbox, QueueCapacity::Bounded(max_concurrent_split_uploads_index))`，然后给它挂 kill switch 与背压计数器。随后建 Uploader 时把 `sequencer_mailbox` 包进 `SplitsUpdateMailbox::Sequencer` 传给构造函数。这四个动作把 `Publisher ← Sequencer ← Uploader` 这段链接死。

### 第二步：每批上传前先预约

`Handler<PackagedSplitBatch> for Uploader` 一进来就 `get_split_update_sender(ctx).await?`。Sequencer 分支里 `oneshot::channel::<SequencerCommand<SplitsUpdate>>()`，把 receiver 送进 sequencer 邮箱，返回 sender。这个动作发生在获取上传信号量与 spawn 任务**之前**——所以预约顺序严格等于批次到达 Uploader 的顺序，与上传任务何时被调度无关。

### 第三步：并发上传

Uploader 拿一个 `max_concurrent_split_uploads` 信号量许可后 spawn 一个异步任务：准备 split 元数据、stage 到 metastore、逐个 `upload_split` 到对象存储，最后 `make_publish_operation` 组装 `SplitsUpdate`。这些任务并发跑，谁的 split 小谁先完成。但在完成之前，它们对应的 receiver 已经按序躺在 Sequencer 邮箱里——这就是把并发与顺序解耦的关键。

### 第四步：完成即写回 Proceed

任务末尾 `split_update_sender.send(splits_update, &ctx_clone).await`。Sequencer 分支把 `SequencerCommand::Proceed(split_update)` 写进 sender；若 channel 已断开（Sequencer 死了），`bail!("failed to send upload split...")`。写完 sender，任务的持有结束；真正转发发生在 Sequencer 那边轮到这个 receiver 的时候。

### 第五步：Sequencer 按序 await 并转发

Sequencer 的 handler 第一行 `let command = ctx.protect_future(message).await.context("failed to receive command from uploader")?`。因为 actor 框架逐条处理邮箱消息，这条 await 会阻塞住后续 receiver 的处理——队列里第 N 个还没填值，第 N+1 个即使已经填好也必须等。`if let Proceed(msg)` 时 `ctx.send_message(&self.mailbox, msg).await` 把更新发给 Publisher；Discard 或 sender 断开都只消费位置、不产生转发。

### 第六步：PublishLock 死亡时占位跳过

上传任务循环里每次准备 split 前都检查 `batch.publish_lock.is_dead()`。若死了，`split_update_sender.discard()` 送一个 Discard，Sequencer 保留位置但跳过。这样即使一批被取消，后面已经预约的批次仍在它之后发布——队列的偏序关系不被破坏。注意取消只发生在任务内部检查点：已经上传完并写好 Proceed 的批次不会被追回，所以"锁死" Cut-off 的是尚未完成的批次，不是已经进入 Sequencer 队列的值。

### 第七步：测试如何证明顺序

`sequencer.rs` 的 `test_sequencer` 用一个记录 `Vec<usize>` 的测试 actor：三个 receiver 依次入队，第三个发 `Discard`，第二个发 `Proceed(2)`，第一个才发 `Proceed(1)`（故意逆序填值）。最终测试 actor 收到的序列是 `[1, 2]`——证明转发严格按 receiver 入队顺序，而不是按 sender 写值顺序；Discard 的位置被跳过且不阻塞后面的 2。测试最后 drop 掉 sequencer 邮箱并 join 两个 actor，两者都以 `ActorExitStatus::Success` 退出，说明队列排空后的关闭路径也干净。

## 一次操作里数据怎么变

两个批次 A、B 先后进入 Uploader；A 是 2 GB 大 split，B 是 100 KB 小 split。队列容量 4（与最大并发上传数相同）。

| 步 | 动作 | Sequencer 邮箱 | A 的 sender | B 的 sender | Publisher 收到 |
|---|---|---|---|---|---|
| 0 | A 进 Uploader，预约位置 1 | [rxA] | 未填 | — | — |
| 1 | B 进 Uploader，预约位置 2 | [rxA, rxB] | 未填 | 未填 | — |
| 2 | B 上传完成，写 Proceed(B) | [rxA, rxB] | 未填 | Proceed(B) | — |
| 3 | Sequencer await rxA，阻塞 | [rxA, rxB] | 未填 | Proceed(B) | — |
| 4 | A 上传完成，写 Proceed(A) | [rxA, rxB] | Proceed(A) | Proceed(B) | — |
| 5 | Sequencer 转发 A，再转发 B | [] | 已消费 | 已消费 | A，然后 B |

第 5 步里两次转发之间存在一次 `ctx.send_message` 的 await：Sequencer 把 A 发给 Publisher 后才去处理 B 的 receiver。若 Publisher 邮箱满，这会把背压顺着 Sequencer 一路传回队列——但绝不会让 B 越过 A。顺序保证在背压场景下同样成立，只是整条链一起慢下来。

第 2、3 步是这套机制的灵魂：B 明明已经完成，却因为位置 1 还没填值而卡在队列里。第 3 步的"阻塞"不是浪费——它保证 Publisher 看到的 checkpoint 增量是连续的：A 的位点区间在前，B 在后，发布后位点一路推进不回退。

这个例子还揭示了为什么队列容量恰好取 4：最大并发上传数是 4，意味着最多有 4 个 sender 同时握在上传任务手里、4 个 receiver 同时在邮箱里排队。容量若只有 2，第 3 个批次预约时就会被背压挡住，即使上传信号量还有空位——Sequencer 会变成比 Uploader 更低的并发上限，源码注释专门警告了这一点。

### sender 提前断开时的行为

若上传任务在写 Proceed 之前 panic 或提前 drop 了 sender，`oneshot` 会断开。Sequencer 在 `ctx.protect_future(message).await` 处收到 `Err`，`context("failed to receive command from uploader")?` 把错误转成 `ActorExitStatus::Failure`，Sequencer 退出。这个位置不会产生转发，也没有"跳过继续"的兜底——监管层会看到整条管道失败并重启它。顺序保证宁可整体失效重来，也不默默制造一个位点空洞。

### 分区交错的视角

把 A、B 想成两个不同分区：分区 1 有批次 A1、A2，分区 2 有批次 B1、B2，预约顺序是 A1、B1、A2、B2。上传完成顺序可能是 B1、A2、B2、A1。Sequencer 转发顺序仍是 A1、B1、A2、B2——分区 1 内部的 A1→A2、分区 2 内部的 B1→B2 都保序，同时两个分区的上传阶段全程并行，互不等待。这就是"并行摄取与顺序保证共存"的全部秘密：并不存在分区级的调度逻辑，只有全局的预约队列与并发的任务执行。

## 关键取舍

### 取舍一：用 oneshot 预约，而不是给消息编号排序

给每条消息带一个 `seq_no` 再在 Sequencer 里维护一个按编号排序的 buffer 也能实现顺序，但要处理缺口、重复、超时清理，还要决定 buffer 多大。oneshot 方案把"顺序"编码进邮箱的物理次序，Sequencer 只需逐条 await，没有任何索引或比较逻辑。代价是：一旦队首的生产者永远不写值（任务 panic 或 sender 被 drop 前卡死），后续所有位置都会一直等——不过 `oneshot` 在 sender drop 时会断开，handler 的 `context("failed to receive command from uploader")?` 会让 actor 以失败退出，由上层监管重启整条管道，而不是无限挂住。

### 取舍二：Discard 占位而不是直接消失

取消的批次仍然占用一个队列位置、写 `Discard`，换来的是队列语义统一：每个预约都有一个结局（Proceed 或 Discard），后面的位置不需要知道前面发生了什么。代价是一个被取消的位置仍会被 Sequencer 处理一次（一次 await + 一个空 match 分支），成本可忽略。

### 取舍三：只在索引管道启用，合并/删除直发

顺序保证不是免费的：多一层 actor、每条消息一次 oneshot 往返、队首阻塞带来的尾延迟。合并与删除管道没有位点连续性的硬约束，就用 `SplitsUpdateMailbox::Publisher` 直接发。把复杂度付给真正需要它的管道，是一种节制。

### 取舍四：队列容量与并发数对齐，而不是留余量

`QueueCapacity::Bounded(max_concurrent_split_uploads_index)` 让 Sequencer 邮箱恰好能装下所有并发预约。容量给大了不会提升并发（受信号量限制），给小了会让 Sequencer 的背压成为新的瓶颈。选"刚好"是因为这里的容量有明确含义：它就是"最多有多少个上传任务同时持有预约"。

## 边界与常见误解

**误解一：以为 Sequencer 按 `partition_id` 或位置号排序。** 没有任何排序代码。顺序就是 receiver 进邮箱的先后，由 Uploader 的预约动作决定。

**误解二：以为上传完成顺序决定发布顺序。** 恰恰相反。上传任务并发跑，完成的先后只决定 sender 何时写值；转发严格按 receiver 的队列次序。

**误解三：以为 Discard 会让后续消息"前移"。** 不会。Discard 占着原位置，Sequencer 消费它但不转发，后面的消息仍在它之后。

**误解四：以为队首没填值时 Sequencer 会跳过它去处理后面的。** 不会。`ctx.protect_future(message).await` 阻塞在当前 receiver 上，后面的即使早就写好也只能等——这是顺序保证的直接代价。

**误解五：以为合并/删除管道也经过 Sequencer。** 不。`SplitsUpdateMailbox::Publisher` 变体直接把更新发给 Publisher，只有索引管道用 Sequencer。

**误解六：以为 Sequencer 内存里维护着一个待发布队列。** 它没有自己的队列字段；待处理的位置就是 actor 邮箱里的 receiver，状态由框架持有，`observable_state()` 返回空元组。

**误解七：以为 sender 断开时 Sequencer 会跳过继续。** 不会。await 收到 Err 后 `.context(...)?` 让 actor 以 Failure 退出，由监管层重启整条管道——宁可整体重来也不产生位点空洞。

**误解八：以为 Sequencer 会影响上传并发度。** 它不会让上传变慢（上传任务并发跑），但它的邮箱容量若小于最大并发上传数，预约动作本身会被背压，间接压低并发。索引流水线把两者设成同一个值来避免这件事。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-indexing/src/actors/sequencer.rs` | `Sequencer` | 泛型代理 actor，按邮箱顺序 await 并转发 |
| `quickwit/quickwit-indexing/src/actors/sequencer.rs` | `SequencerCommand` | `Discard` / `Proceed(T)` 两态命令 |
| `quickwit/quickwit-indexing/src/actors/uploader.rs` | `SplitsUpdateMailbox` | 选择走 Sequencer 预约还是直发 Publisher |
| `quickwit/quickwit-indexing/src/actors/uploader.rs` | `SplitsUpdateSender` | 预约后的句柄，`send` / `discard` 的两个分支 |
| `quickwit/quickwit-indexing/src/actors/uploader.rs` | `get_split_update_sender` | 在 spawn 上传前建 channel、把 receiver 寄进邮箱 |
| `quickwit/quickwit-indexing/src/actors/indexing_pipeline.rs` | `Sequencer::new` | 用 Publisher 邮箱与并发数容量构造 Sequencer |
| `quickwit/quickwit-actors/src/mailbox.rs` | `Mailbox` | 预约消息与转发消息共用的高/低优先级邮箱 |
| `quickwit/quickwit-indexing/src/models/publisher_message.rs` | `SplitsUpdate` | 被转发的载荷：新 split、替换 split、checkpoint delta |

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit-indexing/src/actors/sequencer.rs` 是本文所有核心符号的出处。
- [tokio oneshot 文档](https://docs.rs/tokio/latest/tokio/sync/oneshot/index.html)：`Sender` / `Receiver` 的语义与 sender drop 时的断开行为。
- [Quickwit 索引流水线架构](https://quickwit.io/docs/overview/architecture)：Uploader、Sequencer、Publisher 在八段 actor 链中的位置。
- [Quickwit 一致性模型](https://quickwit.io/docs/overview/architecture)：checkpoint 原子发布与位点连续性为何要求按序发布。

## 与主核 / AI 的关系

主核（`engine/db/`）用事务与 WAL 保证"提交顺序 = 逻辑顺序"，Quickwit 用一个 oneshot 预约队列在 actor 层达到同样效果。五条工程启示：

1. **把顺序编码进结构，而不是靠比较。** oneshot 队列用物理先后表示顺序，比维护序号 + 排序 buffer 简单得多；能用数据结构表达的不变式，就别用运行时比较去重建它。
2. **并发执行与顺序交付可以彻底解耦。** 上传任务只管完成，Sequencer 只管按序放行；两者之间用一个 channel 连接。这是"并行计算、串行提交"模式的教科书实现。
3. **取消也要占位。** Discard 让每个预约都有明确结局，避免后续消息在前置取消时产生语义空洞。分布式系统里的 tombstone 是同一思路。
4. **背压容量要有业务含义。** Sequencer 的邮箱容量等于最大并发上传数——不是随意留的余量，而是"所有生产者都能同时预约"的精确下限。容量参数应当能从业务约束推出来。
5. **队首阻塞要有出口。** Sequencer 在 sender drop 时借 `oneshot` 的断开让 actor 失败退出，交给监管重启，而不是无限等待。任何按序阻塞的系统都必须回答"队首永远不来怎么办"。
