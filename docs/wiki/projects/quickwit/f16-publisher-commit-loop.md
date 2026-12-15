---
project: quickwit
feature: publisher-commit-loop
title: Publisher 的提交闭环：一次 PublishSplits 把新 split 发布并推进 checkpoint
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-indexing/src/actors/publisher.rs
    symbols: [Publisher, PublisherType, publish_with_retry, is_invalid_publish_token, serialize_checkpoint_delta, terminate_pipeline, suggest_truncate, DisconnectMergePlanner]
  - path: quickwit/quickwit-indexing/src/models/publisher_message.rs
    symbols: [SplitsUpdate]
  - path: quickwit/quickwit-indexing/src/models/publish_lock.rs
    symbols: [PublishLock, NewPublishLock]
  - path: quickwit/quickwit-proto/protos/quickwit/metastore.proto
    symbols: [PublishSplitsRequest, staged_split_ids, replaced_split_ids, publish_token_opt]
  - path: quickwit/quickwit-metastore/src/metastore/file_backed/file_backed_index/mod.rs
    symbols: [publish_splits, mark_splits_as_published_helper]
  - path: quickwit/quickwit-metastore/src/metastore/postgres/metastore.rs
    symbols: [publish_splits, try_apply_delta_v2]
  - path: quickwit/quickwit-indexing/src/source/mod.rs
    symbols: [SuggestTruncate, suggest_truncate]
---

# Publisher 的提交闭环：一次 PublishSplits 把新 split 发布并推进 checkpoint

## 先讲个场景

一批日志经历了封口、打包、上传，文件已经在对象存储里，但 metastore 仍把它们记为 `Staged`——此时搜索找不到它们，因为 root 规划只会挑 `Published` 的 split。真正让数据「可见」的动作发生在最后一段 actor：`Publisher`。它收到一条 `SplitsUpdate`，里面同时带着新 split 的元数据、要替换的旧 split id、以及这次消费对应的 checkpoint 增量。它把这些装进一个 `PublishSplitsRequest` 发给 metastore，对方在一个事务里完成三件事：把新 split 从 `Staged` 改成 `Published`、把被替换的旧 split 标成 `MarkedForDeletion`、把位点推进到新位置。三条变化要么一起发生、要么一起不发生。

真正有意思的是「失败之后怎么办」。如果 metastore 返回 `InvalidPublishToken`，说明 source 的租约已经被新的计划取代，这次发布必须放弃；如果是别的瞬时错误，则可能重试。Publisher 用一个最多三次、间隔 1 秒与 3 秒的重试循环处理可重试错误，并在彻底失败时决定是杀掉整条管道还是让监管层重派生。这一页讲清楚这套提交闭环：发布与位点推进为什么是同一条消息、publish lock 与 publish token 两把锁各管什么、`PublishSplitsRequest` 如何在 metastore 侧变成原子状态迁移，以及成功与失败两条路径下 split 列表的差别。读完你会明白：为什么 quickwit 的提交被设计成幂等的，以及中途失败时该不该重发。

## 一句话职责

`Publisher` 是索引管道的最后一段 actor：拿到 `SplitsUpdate` 后先获取 `PublishLock` 守护，把 checkpoint 序列化进 `PublishSplitsRequest`，经 `publish_with_retry` 最多三次调用 metastore 的 `publish_splits` 完成原子发布；成功后向 source 发 `SuggestTruncate` 并把新 split 通知 merge planner，失败时按错误类型决定重试、终止管道或交给监管重启。

## 机制是什么

### 发布是整条流水线唯一的事务边界

从 `SourceActor` 到 `Publisher` 的八段 actor 之间，文档流、封口、打包、上传都不是事务性的——它们各自失败只留下临时文件或未完成批次。只有 `Publisher` 这一步借助 metastore 的事务把「哪些 split 可见」与「消费到哪」绑成一个原子提交。metastore 的两个后端都把这件事放在一个事务里：Postgres 用 `run_with_tx!` 包住整段 SQL，文件后端用一次 `mutate` 闭包把状态改动整体落盘。这解释了为什么 checkpoint 增量必须与 split 列表同时出现在一个请求里——它们是一次提交的两个面，拆开就会出现「数据可见但位点没进」或「位点进了但数据不可见」的不一致。

### 两条消息：发布请求与截断建议

一次成功的提交实际上发出两条消息：一条是给 metastore 的 `publish_splits`（发布 + 位点推进），另一条是给 source 的 `SuggestTruncate`（告诉 source 可以丢掉位点之前的缓冲）。两条消息解决两个不同问题：前者是权威的状态变更，后者只是资源回收建议。`SuggestTruncate` 的 handler 里明确写着「处理截断失败不会杀死 source 也不会杀死索引管道，只记一条 error」——它是尽力而为的清理，不是提交的一部分。如果 source 重启或 truncate 丢失， checkpoint 仍在 metastore 里，重放会被去重；但若把两者合成一条，truncate 的失败就会拖累提交本身。

<figure class="wiki-viz" data-viz="quickwit-publisher-commit-sequence" data-kind="sequence-diagram" data-title="Publisher 与 metastore 之间的一次提交往返"></figure>

### publish lock 与 publish token 是两把不同的锁

`PublishLock` 是进程内的 `Arc<PublishLockInner>`，内部是一个 `AtomicBool alive` 加一把 `tokio::sync::Mutex`。它保证「同一时刻只有一个发布动作在跑，且已过期的代不能发布」：publisher 在发请求前 `acquire()` 拿到 mutex guard，锁死了就跳过整批；source 在重分片时会先 `acquire`、再 `kill`、再 release，把旧锁作废。`PublishToken` 则是跨平台持久化的租约凭证，装在 `SharedPublishToken`（`Arc<ArcSwapOption<PublishToken>>`）里，由 publisher 每次发请求时 `load()` 出来，写进 `publish_token_opt`。前者管「这一代管道还有没有权发布」，后者管「这个 source 的位点还能不能被推进」。metastore 在 shard API 模式下会校验 token 匹配，不匹配就返回 `InvalidPublishToken`。

### 一次提交的状态迁移是三合一的

metastore 侧 `publish_splits` 做的是三件事：新 split 从 `Staged` 变 `Published`，被替换的 split 从 `Published` 变 `MarkedForDeletion`，checkpoint 前进。Postgres 的 SQL 用一条 `UPDATE splits` 配合 `CASE split_state WHEN 'Staged' THEN 'Published' ELSE 'MarkedForDeletion' END` 同时处理两类 split，并在 `NOT EXISTS (actual_split_state != expected_split_state)` 的条件下才执行——任何预期状态不符就让更新落空，随后根据返回的计数返回 `NotFound` 或 `FailedPrecondition`。文件后端的 `publish_splits` 则先 `try_apply_delta`（或 shard 模式下的 `try_apply_delta_v2`）推进位点，再 `mark_splits_as_published_helper` 改状态、再 `mark_splits_for_deletion` 标记旧 split。两条路径都保证「位点推进与 split 状态变更」在同一个事务/闭包里原子完成。

### 幂等来自状态前置条件

提交能被安全重发，是因为 metastore 会拒绝「重复发布」：再次发同一个 `staged_split_ids`，metastore 发现它们已经是 `Published` 而不是 `Staged`，返回 `FailedPrecondition`；`replaced_split_ids` 如果已经 `MarkedForDeletion`，同理返回错误。这种「状态机 + 前置条件检查」让重试天然幂等——重发不会把同一个 split 发布两次，也不会把位点推进两次（checkpoint delta 不兼容时 `try_apply_delta` 直接失败）。这也是选题里「失败路径保留 staged split 供重试」的深层含义：失败的事务整体回滚，split 仍是 `Staged`，下一次重试能从头来过。

<figure class="wiki-viz" data-viz="quickwit-publisher-split-state-diff" data-kind="state-diff" data-title="提交成功与失败两条路径下 split 列表的差别"></figure>

## 数据结构长什么样

### Publisher：七字段的窄状态

| 字段 | 类型 | 作用 |
|---|---|---|
| `publisher_type` | `PublisherType` | 主发布器或合并发布器，决定名字、指标标签与邮箱容量 |
| `metastore` | `MetastoreServiceClient` | 远程 metastore 客户端 |
| `merge_planner_mailbox_opt` | `Option<Mailbox<MergePlanner>>` | 发布成功后通知 merge planner |
| `source_mailbox_opt` | `Option<Mailbox<SourceActor>>` | 发 `SuggestTruncate` 与退出命令 |
| `publish_token` | `SharedPublishToken` | 可热替换的 source 租约凭证 |
| `counters` | `PublisherCounters` | 发布数、替换数、空批数 |

`PublisherCounters` 只有三个 u64：`num_published_splits`、`num_replace_operations`、`num_empty_splits`，作为 `ObservableState` 暴露给监管层。它不统计失败次数——失败通过 actor 退出状态体现。三个计数器覆盖了一次提交的三种结果：纯新增、替换、空批次。测试 `test_publisher_publish_operation` 与 `test_publisher_replace_operation` 分别断言前两种计数加一，`test_publisher_publish_operation_with_empty_splits` 断言第三种。计数是累加的、不会因重派生清零吗？不会——每次 actor 重建 counters 从 `default()` 开始，跨代累计由 f10 讲过的 `IndexingStatistics` 在父 actor 层负责，Publisher 只看自己这一代。

`PublisherType` 的枚举值还决定 `name()` 返回的字符串，这个字符串会出现在日志与 actor 状态观测里。同一个 `Publisher` 结构在主管道与合并管道各有一个实例，靠 `actor_name` 区分——这是 quickwit 里常见的复用方式：用枚举把少量行为差异收敛到几个方法，而不是复制两份实现。

### PublisherType 决定两种运行形态

`PublisherType` 有 `MainPublisher` 与 `MergePublisher` 两档。`actor_name()` 分别返回 `Publisher` 与 `MergePublisher`；`task_metrics_label()` 返回 `publisher` 与 `merge_publisher`；`queue_capacity()` 前者是 `Bounded(1)`，后者是 `Unbounded`。主发布器每次只处理一个更新，让位点推进严格串行；合并发布器可积压多个更新，因为合并产出的 split 不携带需要严格排序的 checkpoint 增量。同一个 `Publisher` 实现被索引管道与合并管道复用，靠这个枚举区分策略。

### SplitsUpdate：提交的载荷

`SplitsUpdate` 有七个字段：`index_uid`、`new_splits: Vec<SplitMetadata>`、`replaced_split_ids: Vec<SplitId>`、`checkpoint_delta_opt`、`publish_lock`、`merge_task`、`parent_span`。它的 `Debug` 实现刻意简洁，只打印 index_id、new split id 列表与 checkpoint delta。uploader 的 `make_publish_operation` 负责构造它：把一批里所有 `replaced_split_ids` 用 `HashSet` 去重后收集，保证同一个旧 split 不会因为出现在多个新 split 的血缘里而被重复标记。

### PublishSplitsRequest：发给 metastore 的线格式

proto 定义的 `PublishSplitsRequest` 关键字段：`index_uid`、`staged_split_ids`（要发布的）、`replaced_split_ids`（要标记删除的）、`index_checkpoint_delta_json_opt`（序列化的位点增量）、`publish_token_opt`（租约凭证）。checkpoint 之所以以 JSON 字符串传输而非结构化字段，是因为 `IndexCheckpointDelta` 是 Rust 侧的类型；`serialize_checkpoint_delta` 用 `serde_json::to_string` 把它序列化，metastore 侧再 `deserialize_index_checkpoint` 解回来。

### PublishLock：进程内的发布守护

`PublishLock` 的两个客户端是 publisher 与 source。publisher 必须 `acquire()` 并确认锁还活着才能发布；source 在重分片时依次 `acquire` → `kill` → release，再把新锁通过消息传给下游。`acquire()` 先拿 mutex，再检查 `is_dead()`；`kill()` 也拿同一把 mutex，所以「正在发布的动作」与「作废锁的动作」互斥。`NewPublishLock` 是包了一层的新类型消息，用于在 actor 之间传递新锁。

`SharedPublishToken` 的定义在 `models/mod.rs`：`pub type SharedPublishToken = Arc<ArcSwapOption<PublishToken>>`。外层 `Arc` 让多个 actor 共享同一个可替换槽位，`ArcSwapOption` 允许在不阻塞读的情况下整体替换里面的 `Option<PublishToken>`。source 在获得新分片分配时更新这个槽位，publisher 每次发请求时 `load()` 当前值——这种「无锁读、整体换」的形态让租约更新与发布请求之间不需要额外的同步消息，代价是读到的可能是上一瞬间的旧 token，而这正是 `InvalidPublishToken` 可重试机制要弥补的窗口。

### SuggestTruncate：尽力而为的清理

`SuggestTruncate` 带 `checkpoint: SourceCheckpoint` 与 `created_at: Instant`。`created_at` 用于记录消息延迟：超过 `SUGGEST_TRUNCATE_DELAY_WARN_THRESHOLD`（100 毫秒）就打一条限速 warn。handler 调用 `self.source.suggest_truncate(checkpoint, ctx)`，失败只记 error 不返回错误——清理失败不影响提交的正确性。

## 怎么实现的

### 第一步：收到 SplitsUpdate 并拆包

`Handler<SplitsUpdate>::handle` 用 `#[instrument(name="publisher", parent=split_update.parent_span.id(), skip(self, ctx))]` 挂进父 span，让这一批从 indexer 到 publisher 的全链路出现在同一条 trace 里。方法先打 `fail_point!("publisher:before")` 测试钩子，然后解构 `SplitsUpdate`，取出 `index_uid`、`new_splits`、`replaced_split_ids`、`checkpoint_delta_opt`、`publish_lock`，其余字段用 `..` 忽略。此时 `merge_task` 与 `parent_span` 虽然不参与发布请求，但 `parent_span` 已被 instrument 宏消费——这就是整批上下文的接力点。

### 第二步：序列化 checkpoint delta

`serialize_checkpoint_delta(&checkpoint_delta_opt)` 把 `Option<IndexCheckpointDelta>` 转成 `Option<String>`：有值就 `serde_json::to_string`，失败时用 `anyhow::Context` 附一句「failed to serialize `IndexCheckpointDelta`」。这一步在发请求之前完成，且只做一次——重试时复用同一份 JSON 字符串。把序列化放在重试循环之外，是因为位点增量在整次提交里不变，重复序列化既浪费又可能引入不确定性。

### 第三步：从 split 元数据收集 id 列表

`split_ids` 从 `new_splits` 里逐个 `split_id.to_string()` 收集成 `Vec<String>`。这份列表用于两处：一是构造 `PublishSplitsRequest.staged_split_ids`，二是日志里的 `split_ids` 字段。注意这里用的是 split 自己的 id，而不是文件路径——metastore 只认 id，文件早已由 uploader 上传到对象存储。id 与路径的解耦正是「元数据与字节分离」这条主线在提交环节的体现。

### 第四步：获取 publish lock 守护

`let Some(guard) = publish_lock.acquire().await else { ... return Ok(()) }`：拿不到锁（锁已死）就打一条 info「Splits' publish lock is dead」并正常返回。这里返回 `Ok(())` 而非错误，是刻意选择——锁死意味着这一代已被替代，跳过发布是正确的，不该让 actor 因此失败。`guard` 持有到发布结果出来才 `drop(guard)`，期间 source 的 `kill()` 会被 mutex 阻塞，保证一次发布不会被重分片拦腰截断。

### 第五步：进入 publish_with_retry

`publish_with_retry(ctx, "publish splits", closure)` 的第三个参数是一个 `FnMut() -> Fut` 闭包，每次调用返回一次新的 `metastore.publish_splits(request)` future。重试数组是 `[Some(1s), Some(3s), None]`：前两次失败会 sleep 后重试，第三次失败则放弃。用闭包而非预先构造的 future 是关键——注释写明「把请求构造放进闭包以便每次重试捕获新值，例如 publish token 的更新」。若把 request 提到闭包外，重试时会用到旧的 token。

### 第六步：protect_future 包住每次调用与 sleep

循环里 `ctx.protect_future(publish()).await` 把每次 metastore 调用置于 actor 保护区；失败后的 `ctx.protect_future(ctx.sleep(retry_delay)).await` 同理。保护区保证 actor 在关停时先完成或中断这些等待，不会卡在不可取消的 future 上。这与 f10 讲的 `spawn_pipeline` 里保护信号量等待是同一套机制——actor 框架对「可能在关闭期间悬挂的异步操作」提供统一的保护入口。

### 第七步：判断错误是否可重试

`retryable = matches!(error, MetastoreError::InvalidPublishToken { .. })`：只有 `InvalidPublishToken` 被当作可重试错误。这有点反直觉——token 无效通常意味着权限被撤销，为什么还要重试？原因是租约更新存在竞态：publisher 持有的 `SharedPublishToken` 可能比 metastore 侧滞后一次，短暂不一致会返回这个错误。重试两次给租约传播留出时间；若三次都失败，才判定为真正撤销。其他错误（网络、InvalidArgument、NotFound）一律不重试，直接放弃。

### 第八步：重试耗尽时的失败分支

`Some(retry_delay) if retryable` 之外的分支打一条 warn「metastore publish failed, giving up after 3 tries」，并把错误用 `anyhow::Error::from(error).context(...)` 包装后转成 `ActorExitStatus::Failure` 返回。注意 warn 里也打印 `retryable` 字段，方便运维区分「可重试但耗尽」与「不可重试直接放弃」。循环末尾的 `unreachable!` 是因为最后一个元素 `None` 一定会在 `_` 分支返回——编译器看不到这一点，需要显式兜底。

### 第九步：发布成功后的指标记录

发布结果 `Ok` 后先 `drop(guard)` 释放锁，再检查是否 `Err`。成功路径对每个新 split 调 `record_published_split(&index_id, split)`，把 split 计入索引级指标；再算 `num_docs`（各 split 的 `num_docs` 之和）与 `split_size_bytes`（各 split 的 `footer_offsets.end` 之和——注释明确说 end 就是 split 文件在磁盘上的字节数）。一条 info 日志把 `num_splits`、`num_docs`、`split_size_bytes` 打出来，这是运维观察「这次提交发布了多少数据」的最直接信号。

### 第十步：向 source 建议截断

`suggest_truncate(ctx, &self.source_mailbox_opt, checkpoint_delta_opt)` 从 checkpoint 里取 `source_delta.get_source_checkpoint()`，构造 `SuggestTruncate::new(source_checkpoint)` 发给 source。这里的 checkpoint 是『消费到哪』的绝对位置，而不是相对增量——source 据此可以安全地丢弃更早的缓冲。发送结果被 `let _ = ...` 忽略：截断失败不阻塞提交闭环。测试 `test_publisher_publish_operation` 断言 source mailbox 收到恰好一条 `SuggestTruncate`，且其位置是 `Position::offset(2)`（增量 `1..3` 的末尾）。

### 第十一步：通知 merge planner

若 `new_splits` 非空且 `merge_planner_mailbox_opt` 存在，发一条 `NewSplits { new_splits }` 给 merge planner，让新发布的 split 进入合并候选池。发送结果同样被忽略——合并是后台优化，不影响提交正确性。测试验证这条消息在替换操作里也会发出（新 split 仍要参与合并），但在空批次里不会发（没有新 split）。这个分支把「发布」与「后续优化」解耦：Publisher 只负责让数据可见，合并规划由另一个 actor 异步接力。

### 第十二步：更新计数器

计数器按三种情况分支：`replaced_split_ids` 为空且 `new_splits` 非空 → `num_published_splits += 1`；`replaced_split_ids` 非空 → `num_replace_operations += 1`；`new_splits` 为空 → `num_empty_splits += 1`。注意计数的是「操作数」而非「split 数」——一次批次发布多个 split 只加一次。最后 `fail_point!("publisher:after")` 打点，方法返回 `Ok(())`。

### 第十三步：InvalidPublishToken 的特殊处理

发布失败后先 `is_invalid_publish_token(&publish_error)` 判断：把错误 downcast 成 `MetastoreError`，看是不是 `InvalidPublishToken`。若是，调用 `terminate_pipeline`；否则直接 `return Err(publish_error)` 让监管层处理。这条判断把「租约被撤销」与「metastore 暂时不可用」区别对待：前者是确定性终止，后者是可恢复失败。f10 里 `IndexingPipeline::Handler<Spawn>` 对 `MetastoreError::NotFound` 的特判是同一类思路——用错误类型编码恢复策略。

### 第十四步：terminate_pipeline 的三步收尾

`terminate_pipeline` 先检查 `source_mailbox_opt`：没有 source 邮箱（例如合并管道）就直接返回原错误。有的话打 error 日志「failed to publish splits, terminating the pipeline」，然后 `publish_lock.kill().await` 作废发布锁——注释解释这是为了防止 kill 信号传播回来时的最后一次 flush 又尝试发布；最后 `ctx.send_exit_with_success(source_mailbox).await` 通知 source 正常退出，消息沿管道传播让整条链结束。返回 `Ok(())` 表示 publisher 自己按预期结束，不是失败崩溃。测试 `test_publisher_terminates_pipeline_on_invalid_publish_token_error` 验证三次重试都返回 InvalidPublishToken 后，锁被杀、source 收到 `Command::ExitWithSuccess`、publisher 以 success 退出。

### 第十五步：为什么发布锁在终止前先杀

若先发退出命令再杀锁，kill 信号在管道里传播时，上游可能还在把最后一批 `SplitsUpdate` 往下推；publisher 若在退出前又收到一批，会尝试最后发布一次——而那一刻租约已撤销，注定失败并可能触发新一轮终止循环。先杀锁让 `acquire()` 立即返回 `None`，后续所有批次被静默跳过，退出路径变得干净。这个顺序细节是「终止幂等」的一部分：无论退出消息传播多慢，都不会有新的发布动作被启动。

### 第十六步：主发布器与合并发布器的邮箱差异

主发布器 `Bounded(1)`，合并发布器 `Unbounded`。为什么不同？主发布器的每次提交都推进 source checkpoint，必须严格按批次顺序执行——容量 1 让队列里最多只有一个待处理更新，位点推进因此串行。合并发布器处理的 split 不携带 source checkpoint（`make_publish_operation` 里 `checkpoint_delta_opt` 传的是合并任务的位点，往往为 `None`），顺序不那么关键，用无界邮箱避免合并产出的 split 因背压卡住。两种邮箱策略服务于两种不同的数据语义，却共用同一个 `Handler<SplitsUpdate>`——这份复用是靠 `PublisherType` 这个枚举把差异收敛到几个方法里实现的。

### 第十七步：从测试看提交的不变量

`publisher.rs` 末尾的测试把提交语义钉得很死。`test_publisher_publish_operation` 验证正常发布 + 一条 truncate 建议 + 一条 merge 通知；`test_publisher_publish_operation_with_empty_splits` 验证空批次仍推进位点但不发 merge 通知；`test_publisher_replace_operation` 验证替换操作时 `replaced_split_ids` 被正确传入且 `num_replace_operations` 加一；`publisher_acquires_publish_lock` 验证锁死时 metastore 完全不被调用；`test_publisher_retries_then_succeeds_on_retryable_error` 验证第一次 InvalidPublishToken、第二次成功；`test_publisher_terminates_pipeline_on_invalid_publish_token_error` 与 `test_publisher_propagates_publish_errors_other_than_revoked_token` 一起把「token 撤销 → 终止」与「其他错误 → 传播失败」两条路径分开。这几条测试共同构成提交闭环的可执行规格。

### 第十八步：DisconnectMergePlanner 的收尾角色

`Handler<DisconnectMergePlanner>` 把 `merge_planner_mailbox_opt` 设为 `None`。这条消息用于切断合并管道的回环，让它能终止——合并管道里 publisher 通知 merge planner、merge planner 又产出新 split 回到 publisher，形成循环；关停时需要先剪断这条边。它体现了「闭环」的另一面：提交闭环在运行时是有环的（发布→合并→再发布），关停必须显式打破环，否则管道无法自然结束。这与 f10 讲的父 actor 关停整代是互补的两种终止路径。

### 第十九步：与主核事务的对照

主核的提交用两阶段提交与 WAL 保证原子性，事务期间持有锁、失败整体回滚；quickwit 的提交把原子性外包给 metastore 的一个事务，actor 层只做编排与重试。两者都在解决「多件事要么全成要么全不成」，但主核把一致性边界放在本地存储引擎里，quickwit 放在远程元数据服务里。这意味着 quickwit 的提交延迟取决于网络与 metastore 实现，换来的是元数据可以独立扩容、索引节点保持无状态。

<figure class="wiki-viz" data-viz="quickwit-publisher-retry-flow" data-kind="flow-chart" data-title="publish_with_retry 的三次重试与错误分派"></figure>

## 一次操作里数据怎么变

以「一批文档封口打包上传后，Publisher 提交一次发布」为例：

| 步 | 触发 | Publisher 状态 | metastore 状态 |
|---|---|---|---|
| 0 | 收到 `SplitsUpdate` | instrument 挂到父 span | — |
| 1 | `serialize_checkpoint_delta` | JSON 字符串就绪 | — |
| 2 | `publish_lock.acquire()` | 拿到 guard | — |
| 3 | 构造 `PublishSplitsRequest` | token 从 SharedPublishToken 加载 | — |
| 4 | `publish_splits` 第一次 | 在 protect_future 中等待 | 事务：Staged→Published、旧→Marked、位点前进 |
| 5 | 成功 | `drop(guard)`，记指标 | 三件事已原子落盘 |
| 6 | `SuggestTruncate` | 发给 source，忽略结果 | — |
| 7 | `NewSplits` | 发给 merge planner | — |
| 8 | 计数器 + `publisher:after` | `num_published_splits += 1` | — |

第 4 步是关键：metastore 在一个事务里做三件事，任何一件失败整体回滚。若这次返回 `InvalidPublishToken`，Publisher 会 sleep 1 秒后重试（第 4 步重复），最多三次；若三次都失败且仍是 token 错误，走终止路径；其他错误直接让 actor 失败。

### 失败路径下的 split 列表

若事务回滚，`new_splits` 在 metastore 里仍是 `Staged`——搜索看不到它们，但文件已在对象存储里。下次重试（或管道重派生后的新 publisher）可以用同一批 id 再发一次 `PublishSplitsRequest`，因为状态前置条件仍满足。若事务已提交但响应在网络中丢失，重试会遇到 `FailedPrecondition`（split 已是 Published），这次「失败」其实代表上次已成功——幂等设计让这种歧义不会造成重复发布。这是选题里「失败路径保留 staged split 供重试」的真正价值。

### checkpoint 与文件的一致性

checkpoint 增量描述的是「这批 split 消费了哪些分区的哪些位置」。它必须与 split 列表同生共死：若只推进位点不发布 split，数据会永久丢失（source 认为已消费，但搜索看不到）；若只发布 split 不推进位点，source 重放会产生重复 split。把两者放进同一个 `PublishSplitsRequest`、由 metastore 在一个事务里落地，是消除这两种不一致的唯一办法。

### publish token 的热替换时机

`SharedPublishToken` 是 `Arc<ArcSwapOption<PublishToken>>`，source 在接受到新分片分配时会更新它。publisher 在每次构造请求时 `load()` 当前值——若重试期间 token 被更新，闭包里的 `self.publish_token.load()` 会拿到新值（这正是把请求构造放进闭包的原因）。这种「读时解析」让租约传播与发布重试能自然对齐，不需要额外的同步消息。

### 空批次的特殊语义

空批次没有新 split，但 `checkpoint_delta_opt` 有值。Publisher 仍发 `PublishSplitsRequest`（`staged_split_ids` 为空），让位点推进；成功后 `num_empty_splits += 1`，不发 merge 通知。这条路径让「source 读了一段但没有有效文档」的情况也能推进位点——否则 source 会一直卡在同一位置重试。它是 f04 讲的 checkpoint 机制在提交环节的直接体现。

## 关键取舍

**一次请求携带三件事 vs 拆成三次调用。** 把 split 发布、旧 split 标记、位点推进放进一个 `PublishSplitsRequest`，换来 metastore 单次事务的原子性；代价是请求结构较宽、错误码需要区分三种状态前置条件。

**只重试 InvalidPublishToken vs 重试所有瞬时错误。** 前者把「租约传播竞态」与「真正常久故障」分开，避免对确定性错误浪费三次尝试；代价是需要精确判断错误类型，且其他网络错误不会自动重试（交给上层监管重派生）。

**publish lock 与 publish token 双层 vs 单一锁。** 进程内锁管「这一代能否发布」，持久化 token 管「这个 source 能否推进位点」。两层各自解决不同作用域的问题，代价是要维护两套状态与它们的传播路径。

**发布失败时杀锁再退出的顺序 vs 先退出。** 先杀锁防止退出传播期间的最后一次 flush 再发布，让终止幂等；代价是这几行代码的执行顺序成为必须被测试钉死的不变量。

**截断建议尽力而为 vs 纳入事务。** truncate 失败只记日志，不拖累提交；代价是 source 缓冲可能晚一点回收，但 checkpoint 本身是权威记录，重放可去重。

## 边界与常见误解

**误解一：以为 Publisher 直接写 split 文件。** 不。文件早已由 uploader 上传到对象存储，Publisher 只改 metastore 里的元数据状态。

**误解二：以为发布与截断是一条原子操作。** 不是。`publish_splits` 是权威提交，`SuggestTruncate` 是事后的资源回收建议，失败不影响正确性。

**误解三：以为 `InvalidPublishToken` 意味着永久失败。** 不一定。它可能是租约传播的短暂竞态，所以 `publish_with_retry` 会重试两次，三次都失败才终止管道。

**误解四：以为所有错误都会重试。** 不。只有 `InvalidPublishToken` 重试；其他错误直接让 actor 失败并交给监管层。

**误解五：以为 publish lock 与 publish token 是一回事。** 不是。前者是进程内 `AtomicBool` + mutex，管这一代管道的发布权；后者是持久化的 source 租约，位点推进时由 metastore 校验。

**误解六：以为重试会重新序列化 checkpoint。** 不会。序列化在循环外只做一次；放进闭包的是请求构造，目的是每次拿到最新的 publish token。

**误解七：以为失败回滚后要重写文件。** 不用。文件已在对象存储，回滚只影响 metastore 状态；split 仍是 `Staged`，下次重试用同样的 id 即可。

**误解八：以为 `footer_offsets.end` 是某种内部偏移。** 它不是——源码注释明确说它就是 split 文件在磁盘上的字节大小，Publisher 用它汇总 `split_size_bytes` 指标。

**误解九：以为主发布器与合并发布器行为完全相同。** 邮箱容量不同：主发布器 `Bounded(1)` 保证位点串行，合并发布器 `Unbounded` 避免合并不被背压卡住。

**误解十：以为 `DisconnectMergePlanner` 是发布失败的处理。** 不是。它是主动切断「发布→合并→再发布」环、让合并管道能终止的关停消息。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-indexing/src/actors/publisher.rs` | `Publisher` / `PublisherType` | 提交 actor 与两种运行形态 |
| 同上 | `publish_with_retry` / `is_invalid_publish_token` | 三次重试与错误分派 |
| 同上 | `serialize_checkpoint_delta` / `terminate_pipeline` | 位点序列化与终止收尾 |
| `quickwit/quickwit-indexing/src/models/publisher_message.rs` | `SplitsUpdate` | 提交载荷 |
| `quickwit/quickwit-indexing/src/models/publish_lock.rs` | `PublishLock` | 进程内发布守护 |
| `quickwit/quickwit-proto/protos/quickwit/metastore.proto` | `PublishSplitsRequest` | 线格式与三合一字段 |
| `quickwit/quickwit-metastore/src/metastore/postgres/metastore.rs` | `publish_splits` | Postgres 事务实现 |
| `quickwit/quickwit-metastore/src/metastore/file_backed/file_backed_index/mod.rs` | `mark_splits_as_published_helper` | 文件后端状态迁移 |
| `quickwit/quickwit-indexing/src/source/mod.rs` | `SuggestTruncate` | 截断建议与延迟告警 |

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit-indexing/actors/publisher.rs` 与 `quickwit-metastore/src/metastore/postgres/metastore.rs`。
- [Quickwit split 格式文档](https://github.com/quickwit-oss/quickwit/blob/main/docs/internals/split-format.md)：发布后 split 的最终布局。
- [Quickwit 架构文档](https://quickwit.io/docs/overview/architecture)：索引管道末段与 metastore 的职责边界。

## 与主核 / AI 的关系

主核的提交是一个本地事务：WAL 记录、锁持有、两阶段提交都在同一进程的地址空间里完成，失败靠回滚与 WAL 重放。quickwit 的提交把事务边界推到远程 metastore：actor 层只负责编排、重试与错误分派，原子性由 metastore 的一个 SQL 事务或文件后端的一次 mutate 闭包提供。前者强一致、低延迟、难水平扩展；后者最终一致、跨网络、可独立扩容元数据层。

三条启示：**其一，把一次提交的多个面塞进同一个请求**，让原子性有唯一的落点——拆开成多次调用就会留下不一致窗口。**其二，幂等要靠状态前置条件而非去重表**——metastore 用「必须是 Staged」这一条件让重复发布自然失败，比重维护一份已发布集合更简单。**其三，错误类型应该编码恢复策略**——可重试、终止管道、交给监管三类错误被显式区分，恢复逻辑因此可评审、可测试。给 agent 设计带外部状态的工作流时，这三条同样成立：单一原子边界、状态机幂等、错误驱动恢复。
