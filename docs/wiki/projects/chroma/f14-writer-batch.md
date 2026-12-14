---
project: chroma
feature: writer-batch
title: Writer 追加与 BatchManager 批处理：把零散 append 攒成一个片段
page_type: feature
schema_version: 2
refs:
  - path: rust/wal3/src/writer.rs
    symbols: [LogWriter, EpochWriter, OnceLogWriter, append, append_batch, append_batch_internal, handle_errors_and_contention, ensure_open]
  - path: rust/wal3/src/interfaces/batch_manager.rs
    symbols: [BatchManager, ManagerState, take_work, push_work, set_next_write, select_for_write, upload_parquet, count_compatible_required_fragment_starts, refresh_backoff_after_split]
  - path: rust/wal3/src/interfaces/mod.rs
    symbols: [AppendWork, FragmentPublisher, FragmentPin]
  - path: rust/wal3/src/lib.rs
    symbols: [LogWriterOptions, ThrottleOptions]
---

# Writer 追加与 BatchManager 批处理：把零散 append 攒成一个片段

## 先讲个场景

假设你负责一个向量库的写入口，客户端每秒发来几千条 `append`，每条只有几百字节。如果每条 append 都直接往对象存储写一个 parquet 文件，几天之后日志目录下会堆出几千万个小文件：对象存储的每个 PUT 请求有固定的请求费用与延迟，小文件还会把清单撑到几百万条，读方加载一次清单就要拉几兆字节。这显然不可接受。

chroma 的回答是把写入拆成两层：上层 `LogWriter` 提供「我调一次 append，拿到这条记录的位点」的简单契约；下层 `BatchManager` 在进程内维护一个队列，把短时间内到达的许多条 append 攒成一批，等攒够条件再一次性上传成一个 parquet 片段，并把这一批里每条记录的位点通过各自的 oneshot 通道回送给调用方。于是单次 append 的延迟里，真正昂贵的"上传到对象存储、发布清单"成本被摊到了整批记录上。

这页要回答三个绕不开的问题。第一，一条 append 从 `LogWriter::append` 到真正落盘，中间到底经过几层、在哪一层被合并。第二，`BatchManager` 凭什么决定「现在可以写一批了」——它同时看字节数、时间间隔、吞吐限流与片段 pin，这几个条件怎么叠加。第三，攒批失败、写争用、pin 未释放时，那些正在等待的 oneshot 通道怎么办。把这三点讲清，就理解了为什么高频小写入不会在对象存储上留下碎片。

## 一句话职责

`LogWriter` 是 wal3 日志的写入门面，它把单条或批量的 `append` 包装成 `AppendWork` 交给 `BatchManager`；`BatchManager` 作为 `FragmentPublisher` 的实现，把这些工作项攒成满足字节阈值与时间窗口的一批，选一个片段位点后上传 parquet 并发布到清单，最后把批内每条记录的位点回送给对应的等待者——整套机制的目的就是把单条 append 的存储成本摊薄成一次批写。

## 机制是什么

### 它解决什么

**第一，把"一条记录一次 PUT"变成"一批记录一次 PUT"。** 调用方调 `append(message)`，底下的 `OnceLogWriter::append` 并不马上写存储，而是构造一个带 oneshot Sender 的 `AppendWork` 推进 `BatchManager` 的队列，然后挂起等待。一个后台 flusher 任务反复调用 `take_work`，取出一批工作项，`append_batch` 把这些工作项的 `messages` 顺序拼成一个大向量，一次 `upload_parquet` 上传，一次 `publish_fragment` 发布到清单。批内每条 append 各自拿到自己的返回位点，但只付了一次上传与一次清单发布的价格。

**第二，把"何时写"做成多个正交闸门。** `take_work` 要同时满足：队列非空、没有正在写的 writer、没有未消费的 fragment pin、字节数超过 `batch_size_bytes` 或已等到 `next_write` 时刻、选出的批在 `required_fragment_start` 上相互兼容。任何一个不满足就返回 `None`，让后台任务继续等。这套闸门保证批既不会太小（浪费请求），也不会无限等（时间到了就写），还不会越过限流与一致性约束。

**第三，把争用与失败显式化。** `LogWriter::handle_errors_and_contention` 识别 `LogContentionRetry`、`LogContentionDurable`、`LogContentionFailure`、`Backoff` 等不同错误，对可重试的争用关闭当前 epoch 并重建 writer，对不可重试的错误原样上抛。每条 append 的等待者要么收到位点，要么收到一个明确的错误，不会永远挂住。

### 它不解决什么

**不保证单条 append 的即时持久化。** 一条 append 进队后要等到所在批被写出才算是 durable，所以它的延迟包含等待批满的时间。想要更低延迟的调用方可以调小批间隔（`batch_interval_us`），代价是片段更碎。

**不替调用方做幂等。** `append` 接受的是不透明字节 `Vec<u8>`，writer 不解析内容、不去重。重复提交同一条消息会得到两个不同位点；字段级的幂等由上层（例如 OCC 条件写）负责。

**不决定位点语义。** 位点如何分配给一个片段，是 `ManifestPublisher::assign_timestamp` 的职责，`BatchManager` 只负责把"这一批有多少条记录"告诉它，拿到一个 `FragmentPointer` 后按序给批内每条记录推进位点。

### 上下游是谁

- **上游**：`LogService::push_logs` 把 `OperationRecord` 序列化成字节后调 `LogWriter::append_many`；条件写路径会用 `acquire_fragment_pin` 先占住一代片段再 append。
- **下游**：`BatchManager::upload_parquet` 把字节写成 parquet 对象，`ManifestPublisher::publish_fragment` 把片段边界追加进 manifest，读方随后靠 `LogReader` 扫到它。
- **邻居**：`ThrottleOptions` 提供限流参数，`ExponentialBackoff` 在字节超阈值时置 backoff 标志，`ManifestManager` 负责清单的 CAS 更新与争用判定。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="chroma-writer-layers" data-kind="arch-layers" data-title="从 LogWriter 到对象存储的写入分层：AppendWork 在哪一层被合并"></figure>

### LogWriter 的三层外壳

`LogWriter<P, FP, MP>` 持有 `LogWriterOptions`、`new_fragment_publisher`、`new_manifest_publisher` 两个工厂，以及一个 `Mutex<EpochWriter<P, FP::Publisher, MP::Publisher>>`。`EpochWriter` 只做两件事：记住一个递增的 `epoch`，持有一个可选的 `Arc<OnceLogWriter>`。`OnceLogWriter` 才是真正干活的那一代 writer，它持有 `manifest_manager`、`batch_manager`、`cmek` 和一个 `done: AtomicBool`。三层外壳的存在是为了争用恢复：一旦这一代 writer 检测到争用，`handle_errors_and_contention` 就把它标记 done 并重建下一代，而 builder 与工厂保持不变。

### AppendWork：一个等待中的 append

```rust
pub struct AppendWork {
    pub messages: Vec<Vec<u8>>,
    pub options: Option<AppendOptions>,
    pub tx: tokio::sync::oneshot::Sender<Result<LogPosition, Error>>,
    pub span: Span,
}
```

`messages` 是一次 append 携带的一条或多条记录字节，`options` 装着 `required_fragment_start` 与准入谓词，`tx` 是回送位点或错误的 oneshot 通道，`span` 用于把调用方的 tracing 上下文串到批处理的异步任务里。`record_count()` 返回 `messages.len()`，`byte_count()` 求和每条字节长度，`required_fragment_start()` 从 options 里取出强制片段起点。这三个访问器是 `take_work` 攒批判定用到的全部信息。

### ManagerState：攒批的现场

```rust
struct ManagerState {
    backoff: bool,
    next_write: Instant,
    writers_active: usize,
    pin_generation: u64,
    fragment_pins: usize,
    pinned_bytes: usize,
    enqueued: Vec<AppendWork>,
    admission_metadata: Vec<Vec<Arc<[u8]>>>,
    tearing_down: bool,
}
```

`enqueued` 是核心队列，`admission_metadata` 与它一一对应（有 `debug_assert_eq!` 守护）。`writers_active` 记录当前是否有写任务在途，`fragment_pins`/`pinned_bytes` 跟踪未消费的 pin，`backoff` 表示队列字节数已经达到批大小上限、`push_work` 应开始拒绝新工作，`next_write` 是下一批最早可写时刻，`tearing_down` 标记关闭。`BatchManager` 本身只是把 `ManagerState` 包进 `Arc<BatchCoordination>` 的 `Mutex`，外加一个 `tokio::sync::Notify` 用于唤醒后台任务。

### FragmentPin：跨校验的代际租约

`FragmentPin` 持有 `coordination` 的弱引用、`generation` 与 `reserved_bytes`。它在 `acquire_fragment_pin` 里被创建，占用 `batch_size_bytes` 的一部分额度，直到被 `push_work` 原子地消费或自身被 drop 才释放。代际号 `pin_generation` 在每次 `take_work` 取出一批后自增，所以一个持有旧代际 pin 的 append 无法混入新片段——这正是 OCC 条件写能"读到哪个位点就写到哪个位点"的底层保证。

### ThrottleOptions：四个限流旋钮

```rust
pub struct ThrottleOptions {
    pub batch_size_bytes: usize,
    pub batch_interval_us: usize,
    pub throughput: usize,
    pub headroom: usize,
}
```

默认值分别是 64MB、100000 微秒（100ms）、2000 次每秒、1500 次预留给重试。这几个数字不是孤立的：`set_next_write` 用 `max(1_000_000/throughput, batch_interval_us)` 算出下一批时刻，取两者较大值以同时满足吞吐上限与最小批间隔。注释还指出这些选项按逻辑分组配置——每个前缀一套，因此不同集合可以有不同的批大小与时间窗口。

### ManagerState 与 AppendWork 如何对应

`enqueued` 与 `admission_metadata` 是两个长度始终相等的向量，前者装工作项，后者装每个工作项的准入元数据，`take_selected_work` 用同一个 `split_off` 同时切分两者，`debug_assert_eq!` 在每处切分后校验长度相等。`AppendWork::admission_metadata` 从 options 里取出元数据，没有 options 时返回空向量——这让条件写能携带自己的准入断言，而普通 append 不占额外空间。`occupied_bytes` 把队列里所有工作项的 `byte_count` 与 `pinned_bytes` 相加，`can_reserve` 据此判断新的预留是否还能塞进当前这一代片段。

### 三个并发控制原语

`BatchCoordination` 把 state 包进 `Mutex`、`write_finished` 用 `tokio::sync::Notify`，两者配合构成攒批的并发骨架。`Mutex` 只保护短暂的入队/出队判定，不覆盖上传与清单发布的慢 I/O——`take_work` 在锁内取出一批后就释放锁，`append_batch` 在锁外完成远程写。`Notify` 有两种等待形式：`wait_for_writable` 用 `notified().await` 等单个通知，pin 释放与 backoff 刷新则用 `notify_waiters` 广播给所有等待者。理解这一点才能看懂为什么源码在关键路径上总是两个通知方法一起调用。

## 怎么实现的

### 第一步：append 的入口分层

`LogWriter::append` 只是薄封装，转调 `append_with_options`，后者把单条消息包成 `vec![message]` 交给 `append_many_with_options`。真正决定要不要内部重试的是这里：`retry_contention_internally = pin.is_none() && (options 无 required_fragment_start)`。带 pin 或带强制片段起点的 append 关闭内部重试，因为 pin 无法转移到恢复后的新一代 writer；普通 append 则可以在争用时由 `handle_errors_and_contention` 自动重建 writer 重试，最多三次。

### 第二步：handle_errors_and_contention 的错误门

`handle_errors_and_contention` 是一个循环三遍的包装器。它每次先 `ensure_open` 拿到当前代 writer 与 epoch，再执行闭包。成功就直接返回；遇到 `LogContentionDurable` 会关闭当前 epoch、再试一次 `ensure_open`，成功则把原始错误上抛，失败则退化为 `LogContentionFailure`；遇到 `LogContentionRetry` 关闭 epoch 后按 `retry_contention_internally` 决定是重试还是上抛；`Backoff` 直接上抛，不重建 writer；其余错误关闭 epoch 后上抛。三遍循环走完仍失败，返回 `LogContentionFailure`。这套分类把"可恢复的争用"与"必须让调用方决策的错误"分开。

### 第三步：ensure_open 的代际重建

`ensure_open` 在 `reopen_protection` 异步锁内工作，最多循环三次。若当前 writer 存在且 `done` 为假，直接返回它的 Arc 与 epoch；若 `done` 为真，先 `shutdown`、移除、epoch 加一，继续循环。若没有 writer，则用工厂造出 `batch_manager` 与 `manifest_manager`，调 `OnceLogWriter::open`。open 内部会先 `manifest_manager.recover()` 恢复清单，再把 `done` 置假、构造 Arc，并 spawn 那个常驻的后台 flusher 任务；`Arc::downgrade` 拿到弱引用，让任务不持有强引用、writer 被丢弃时任务自然退出。

### 第四步：AppendWork 入队

`OnceLogWriter::append` 先拒绝空批（`EmptyBatch`），建一个 `append_span`，构造 oneshot 通道并把 `AppendWork::new(messages, options, tx, span)` 交给 `batch_manager.push_work`。随后它自己也调一次 `take_work`——这是一个优化：如果队列已经满足写出条件，当前调用者直接 spawn `append_batch` 任务，而不必等后台任务被 Notify 唤醒。最后它在 `wait_for_durability` span 里 await 那个 oneshot rx，拿到的结果就是本条 append 的返回位点或错误。

### 第五步：push_work 的准入判定

`push_work` 是一个多分支闸门。先校验 pin：若带了 pin 但它不属于本 coordination 或预留字节不够，立即回送 `LogContentionRetry`。再锁住 state：若在 tearing_down，回送 `LogContentionRetry` 并唤醒等待者；若在 backoff，或（无 pin 且已有 pin 占用且预留不下）回送 `Backoff`；若带了准入谓词且谓词拒绝，回送 `AdmissionRejected`。只有全部通过，才把工作项压入 `enqueued`、把元数据压入 `admission_metadata`。所有拒绝分支都会 `notify_one`，避免把后台任务睡死。

### 第六步：take_work 的攒批循环

后台 flusher 的主循环是：`wait_for_writable().await`（等 Notify），然后 `take_work(&manifest_manager)`。若拿到一批就 spawn `append_batch`；若返回 `None` 就按 `until_next_time()` 睡到下一个可写时刻；若报错也睡同样时长并记录日志。`take_work` 自己在锁内做攒批：队列空、tearing_down、有 pin 未消费都返回 `None`。然后它从队首累加 `record_count`/`byte_count`，用 `split_off` 记录取到第几个工作项；一旦取过至少一项且累计字节达到 `batch_size_bytes`，置 `did_split` 并 break——这保证批不会超过字节上限。

### 第七步：时间闸门与选点

若没有因字节触顶提前 break，且 `next_write > Instant::now()`，说明还没到最小批间隔，`take_work` 会 `notify_one`（让后台到时醒来）后返回 `None`。这是"时间换批大小"的关键：轻载时一条 append 不会立刻上传，而是等到 100ms 窗口到点。过了时间闸门，调用 `state.select_for_write(options, manifest_manager, acc_count)`：它再次检查 `next_write` 与 `writers_active`，然后调 `manifest_manager.assign_timestamp(record_count)` 拿到片段指针；若返回 `None` 报 `LogFull`。成功后 `writers_active` 加一、`set_next_write` 重置下一批时刻。

### 第八步：兼容起点切分

`count_compatible_required_fragment_starts` 检查已选出的这批工作项的 `required_fragment_start`：遇到两个不同的强制起点，就在第一个不同处切分，返回 `(index, Some(current))`。`take_work` 据此把 `split_off` 缩短到兼容前缀，并重新累加 `acc_count`。这一步把"必须写进同一片段"条件写与普通写入分开：混在一批里会让某些 append 的强制起点落空，所以宁可切成两批。

### 第九步：代际校验与拒绝

`select_for_write` 之后 `pin_generation` 自增。若这批有 `required_fragment_start` 且选出的片段 `pointer.fragment_start()` 与它不等，说明这一代片段已经不是append 校验时看到的那一代——此时 `take_selected_work` 取出这批、`finish_write`、`refresh_backoff_after_split`、`notify_waiters`/`notify_one`，然后对这批工作项逐个回送 `LogContentionRetry`。这是 OCC 与批处理交汇处的一致性闸门：宁可让这一批全部重试，也不写进错误的片段起点。

### 第十步：append_batch 的合并与回送

选中的一批工作项进入 `append_batch`。它遍历每个 `AppendWork`，解构出 `messages`、`tx`、`span`，把消息长度与 tx 存进 `notifies`，把所有 `messages` 顺序 extend 成一个大向量，并给每个 span 加上指向 `append_batch` span 的 link（注释特别指出 `add_link` 只是返回上下文，不是新建 span）。然后调 `append_batch_internal`。成功时得到一个起始位点 `log_position`，按 `notifies` 顺序逐个 `tx.send(Ok(log_position))`，每发一个就把位点加上该 append 的消息数——这样批内每条 append 拿到连续且互不重叠的位点。失败时给所有 tx 回送同一个克隆的错误。

<figure class="wiki-viz" data-viz="chroma-writer-sequence" data-kind="sequence-diagram" data-title="一条 append 从 LogWriter 到对象存储再回到 oneshot 调用方的完整时序"></figure>

### 第十一步：append_batch_internal 的落盘两连

`append_batch_internal` 断言消息非空，取 `now_micros()` 作为 epoch，先 `batch_manager.upload_parquet(&pointer, messages, cmek, epoch_micros)` 上传，拿到 `path`、`num_bytes`、`setsum` 与成功区域；再 `manifest_manager.publish_fragment` 把片段路径、记录数、字节数、setsum、必需起点与成功区域写进清单，拿到这批的起始位点。两个调用都用 `inspect_err(|_| self.shutdown())` 挂钩：任一步失败就关闭当前 writer，避免半写状态被继续使用。最后调 `batch_manager.finish_write()` 释放 `writers_active`。整个"上传 + 发布"是这一批唯一的两次远程写，这正是摊薄的核心。

### 第十二步：切分后的 backoff 与唤醒

`refresh_backoff_after_split` 在切分后检查剩余队列：若剩余工作项字节数之和达到 `batch_size_bytes`，置 `backoff = true` 并返回真，让 `take_work` 唤醒等待者；否则清 backoff。`BatchManager::finish_write` 调 `ManagerState::finish_write` 把 `writers_active` 减一，然后 `notify_waiters` 加 `notify_one`。`FragmentPin` 被 drop 时也会做同样的双唤醒，保证 pin 释放后后台任务能重新评估攒批条件。所有唤醒路径都成对使用 `notify_waiters` 与 `notify_one`，分别照顾 `wait_for_writable` 与 `notified()` 两种等待形式。

### 第十三步：片段指针的选择交给清单

批写位点来自 `ManifestPublisher::assign_timestamp(record_count)`，由 `ManifestManager` 实现。它按记录数抢占下一个片段序号与位点区间，返回一个 `FragmentPointer`。`BatchManager` 不自己算位点，只把"这批有多少条"传下去。这样位点分配与清单 CAS 更新集中在 manifest 层，`BatchManager` 只需关心攒批与上传，职责边界清晰。

### 第十四步：关闭时的排空

`BatchManager` 的 `ManagerState::drop` 会把 `enqueued` 里所有工作项逐个回送 `LogContentionRetry`，并清空 `admission_metadata`。`FragmentPin::drop` 释放预留字节并唤醒等待者。这保证 writer 被关闭或重建时，没有任何 oneshot 调用方被永久挂起——每个等待者要么等到位点，要么收到一个可重试错误，由 `handle_errors_and_contention` 决定是否重建 writer 重来。

<figure class="wiki-viz" data-viz="chroma-writer-segments" data-kind="array-segments" data-title="enqueued 队列按字节阈值切出的连续分段与 split_off 偏移"></figure>

## 一次操作里数据怎么变

一批里三条 append，每条 10 条记录、每条记录约 1KB，`batch_size_bytes` 默认 64MB，`batch_interval_us` 默认 100ms。

| 步 | 动作 | ManagerState 关键字段 | 三条 append 的状态 |
|---|---|---|---|
| 0 | 三条 `append` 先后入队 | `enqueued.len()=3`，`admission_metadata.len()=3` | 各自挂起在 oneshot rx |
| 1 | 后台 `wait_for_writable` 被 Notify 唤醒 | `writers_active=0`，`fragment_pins=0` | — |
| 2 | `take_work` 累加：30 条 / 30KB | `split_off=3`，未触字节顶 | — |
| 3 | `next_write` 未到 | 返回 `None`，`notify_one` | 继续等 |
| 4 | 100ms 到点，`select_for_write` | `writers_active=1`，`pin_generation+=1` | — |
| 5 | `upload_parquet` 一次上传 | — | 仍挂起 |
| 6 | `publish_fragment` 得到起始位点 1000 | — | 仍挂起 |
| 7 | `append_batch` 依次回送 | `writers_active` 经 `finish_write` 回 0 | 位点 1000 / 1010 / 1020 |

如果第 4 步时三条 append 里有一条带 `required_fragment_start = 2000`，而选中片段起点是 1000，`count_compatible_required_fragment_starts` 会在兼容边界切分；若这条普通 append 与强制 append 的起点冲突，`take_work` 走到代际校验分支，把这一批全部以 `LogContentionRetry` 拒绝，调用方由 `handle_errors_and_contention` 重建 writer 重试。三条 append 最终仍会各自拿到位点，但可能分属两批、两次上传。

再看字节阈值提前 break 的情形。假设每条 append 携带 30MB，第二条入队时累计 60MB 未触顶，第三条到来后 `acc_bytes + cur_bytes = 90MB >= 64MB` 且 `split_off > 0`，`did_split = true` 立即 break，`split_off = 2`——前两条成一批、第三条留在队列。此时 `next_write` 检查被跳过，两批连续写出，第三条要么等下一次时间窗口，要么被后续 append 凑成新批。字节阈值与时间窗口两条路径因此互补：大写入靠字节提前触发，小写入靠时间兜底。

这里要把"批次"和"片段"的关系说清：一批工作项最终只对应一个片段、一次 parquet 上传与一次清单追加。批内无论有一条 append 还是三十条，对象存储上都只多一个文件。`BatchManager` 的 `split_off` 决定了批的边界，`append_batch` 的 `notifies` 决定了位点如何在这批里分配——前者是空间上的合并，后者是时间上的顺序，两条线在 `publish_fragment` 拿到的起始位点上交汇。

还有一条容易被忽略的变化发生在 `ManagerState` 内部：每取出一批，`pin_generation` 都会自增一次，`writers_active` 从零变一，写完后 `finish_write` 再把它减回零。这三个字段不出现在对外返回值里，却决定了下一个 append 能不能进队、一个旧 pin 还有效没有。换句话说，一次批写除了在对象存储留下片段，还在 `BatchManager` 的内存状态里留下三处跃迁——理解这三处，才能解释为什么带 pin 的条件写在某些时刻会收到 `LogContentionRetry` 而不是位点。

最后看位点回送的顺序敏感性。`append_batch` 把三条消息拼成大向量时是 W1、W2、W3 的顺序，`notifies` 也按这个顺序记录条数 10、10、10。回送时从起始位点 1000 开始，先给 W1 回 1000，加 10 得 1010 给 W2，再加 10 得 1020 给 W3。若拼接顺序与 `notifies` 顺序错位调用方就会拿到不属于自己的位点——这正是源码里两个向量用同一个循环同步构建的原因，也是这段看似啰嗦的代码真正的约束所在。

## 关键取舍

### 字节阈值 vs 时间窗口

`take_work` 同时看 `batch_size_bytes` 与 `next_write`。字节阈值让大写入尽早成批，时间窗口让小写入不会无限等待。代价是两条路径都要维护，且 `did_split` 的布尔判定容易读错——它是"是否因字节提前 break"，而不是"是否该写"。

### 批内合并 vs 位点回送顺序

`append_batch` 把所有消息拼成一个大向量一次上传，靠 `notifies` 顺序逐个回送并递增位点。好处是只有一次远程写，代价是回送顺序必须与拼接顺序严格一致，否则位点会错位。批内任何一条 append 的错误也会回送给所有人。

### 内部重试 vs 上抛

`retry_contention_internally` 对普通 append 打开、对带 pin 或强制起点的 append 关闭。好处是常见争用对调用方透明，代价是带一致性约束的写入必须自己处理重试——因为 pin 无法跨代际转移，静默重试反而会破坏位点承诺。

### 固定批大小 vs 动态

`batch_size_bytes` 在 `ThrottleOptions` 里静态配置，不随负载动态调整。好处是可预测、可按前缀独立配置（注释明确说 options 是按 S3 前缀划分的），代价是突发流量下要么批太大延迟高、要么批太小请求多，只能靠调参适配。

## 边界与常见误解

**误解一：以为 `append` 立即写对象存储。** 它只是把 `AppendWork` 入队并挂起等 oneshot，真正上传发生在后台任务凑齐一批之后。单条 append 的延迟包含等待批满的时间。

**误解二：以为 `handle_errors_and_contention` 对所有错误都重试。** 只有 `LogContentionRetry` 在 `retry_contention_internally` 为真时重试；`Backoff` 与各类解析失败直接上抛，`LogContentionDurable`/`Failure` 会关闭 epoch 后上抛或退化。

**误解三：以为 pin 可以跨 writer 代际使用。** 不能。`FragmentPin` 带 `pin_generation`，`take_work` 每次成功取出一批就自增代际；带旧代际 pin 的 append 在 `push_work` 与 `consume` 里都会被拒，这正是条件写不能静默重试的原因。

**误解四：以为 `take_work` 取满字节阈值就一定写出。** 不一定。若选出的工作项 `required_fragment_start` 不兼容，会在 `count_compatible_required_fragment_starts` 处切分；若选中片段起点与强制起点不等，整批被 `LogContentionRetry` 拒绝。

**误解五：以为 `notify_one` 与 `notify_waiters` 可以互换。** 不可以。前者唤醒单个 `notified()` 等待者，后者唤醒所有等待者；源码在 pin 释放与批切分处刻意两者都用，缺一个都可能让后台任务或调用方睡死。

**误解六：以为 `backoff` 是退避睡眠。** 在 `ManagerState` 里它只是一个布尔标志，表示队列字节已达上限、`push_work` 应回送 `Backoff` 错误；真正的指数退避在 `ExponentialBackoff` 类型里，两者名字相近但不是一回事。

**误解七：以为位点由 `BatchManager` 计算。** 位点来自 `ManifestPublisher::assign_timestamp(record_count)`，`BatchManager` 只把记录数传下去，拿到指针后按批内顺序推进，不自己决策片段边界。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/wal3/src/writer.rs` | `LogWriter` / `append` / `append_many_with_options` | 写入门面与重试决策 |
| `rust/wal3/src/writer.rs` | `handle_errors_and_contention` / `ensure_open` | 错误分类与代际重建 |
| `rust/wal3/src/writer.rs` | `append_batch` / `append_batch_internal` | 批内合并、位点回送与落盘两连 |
| `rust/wal3/src/interfaces/batch_manager.rs` | `ManagerState` / `push_work` / `take_work` | 攒批现场、准入判定与切分 |
| `rust/wal3/src/interfaces/batch_manager.rs` | `set_next_write` / `select_for_write` / `refresh_backoff_after_split` | 时间闸门、选点与 backoff 刷新 |
| `rust/wal3/src/interfaces/batch_manager.rs` | `count_compatible_required_fragment_starts` | 强制起点兼容切分 |
| `rust/wal3/src/interfaces/mod.rs` | `AppendWork` / `FragmentPin` / `FragmentPublisher` | 工作项、代际租约与发布接口 |
| `rust/wal3/src/lib.rs` | `LogWriterOptions` / `ThrottleOptions` | 写入选项与四个限流旋钮 |

## 参考

- [Chroma 官方源码仓库](https://github.com/chroma-core/chroma)：`rust/wal3/src/writer.rs` 与 `rust/wal3/src/interfaces/batch_manager.rs` 中本页符号出处。
- [Chroma 官方文档：写入与集合](https://docs.trychroma.com/)：append 接口与位点返回的使用背景。
- [Tokio oneshot 通道文档](https://docs.rs/tokio/latest/tokio/sync/oneshot/index.html)：`AppendWork::tx` 回送位点所用的单次通道。
- [Rust tokio::sync::Notify 文档](https://docs.rs/tokio/latest/tokio/sync/struct.Notify.html)：`BatchCoordination::write_finished` 唤醒后台任务的机制。

## 与主核 / AI 的关系

主核的 WAL 写入走组提交：多个事务的日志在一次 fsync 中落盘，再按 LSN 顺序回送提交确认。Chroma 的 `BatchManager` 做的是同一类"摊销"——把多条 append 攒成一次对象存储上传与一次清单发布，再按批内顺序把位点回送给各等待者。对照这一页，五条工程启示：

1. **把昂贵操作放到批边界。** 单条 append 只做入队与等待，远程写集中在 `append_batch_internal` 一次完成。给 agent 设计高频写入接口时，先把"用户可见的调用"与"实际的持久化动作"分层，批边界是摊销成本的自然位置。

2. **用多个正交闸门表达"何时执行"。** 字节阈值、时间窗口、限流、pin 占用各自独立，`take_work` 逐一把关。给 agent 的批处理任务，把触发条件拆成可解释的谓词，比塞进一个魔法数字更容易调试与调参。

3. **让每个等待者有明确结局。** 成功回送位点、失败回送错误、关闭时 `Drop` 回送重试——没有永远挂起的 oneshot。agent 编排异步任务时，必须为"成功/失败/取消"三条路径都安排回送，否则会留下不可见的挂起。

4. **代际号是跨代一致性的廉价护栏。** `pin_generation` 一自增，旧 pin 立即失效。给 agent 设计跨重试的状态租约时，用一个单调代际号把"校验时的世界"与"提交时的世界"绑定，比共享可变锁更安全。

5. **错误分类要显式。** `handle_errors_and_contention` 把争用、退避、解析失败分成不同分支，各自决定重试或上抛。agent 处理外部服务错误时，把"可重试/需退避/必须上抛"写成显式枚举，比统一的 try/catch 更可预测，也更容易生成正确的调用方代码。
