---
project: lancedb
feature: job-handle-terminal-polling
title: 作业句柄与终态轮询
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/job.rs
    symbols: [Job, JobHandle, JobState, JobWaitOptions, JobEventsRequest, JobCache, TerminalResult, Outcome, SpawnedJob, job_event_page_token, wait_with_options]
  - path: rust/lancedb/src/job/state.rs
    symbols: [JobState, is_terminal, is_success]
  - path: rust/lancedb/src/remote/job.rs
    symbols: [RemoteJob, DescribeJobResponse, ReportedFailure, INITIAL_POLL_INTERVAL, MAX_POLL_INTERVAL, fetch_description, fetch_job_events, wait_with_progress, state, into_description, retry_attempt]
  - path: rust/lancedb/src/remote/db.rs
    symbols: [open_job, cancel_job, pause_job, resume_job]
  - path: rust/lancedb/src/database.rs
    symbols: [JobDescription, progress_snapshot]
---

# 作业句柄与终态轮询

## 先讲个场景

一次长任务提交出去，服务端可能几秒就完事，也可能在远端节点上排几十秒队。如果只想等它结束，调用者就会一直阻塞；然而现实里往往还得同时做别的事——等的时候想看到进度，跑久了想取消，失败后想知道原因，甚至服务重启了还想把这条作业重新接上。开发者手里的句柄不能只是一张“正在运行”的纸条，它要能回答四个问题：现在怎么样、结果是什么、能不能叫停、能不能重试。这四个答案的来历各不相同：状态靠轮询一份服务端描述，结果只有到终态才交付，取消是独立一个请求，重试则要服务端生成后继作业。把这四个动作塞进同一条连接或同一个缓存里，就会出现“超时一次把任务算作失败”“读到一半的结果被丢掉”这类错判。所以这一页讲两件事：句柄里到底存了什么，以及轮询如何在不误判的前提下推进到终态。

<figure class="wiki-viz" data-viz="lancedb-job-wait-sequence" data-kind="sequence-diagram" data-title="轮询等待、事件历史与取消三条通路"></figure>

## 一句话职责

`Job<T>` 是可能仍在运行的异步操作的句柄，它借后端实现 `JobHandle` 查询状态、等待终态并解码结果；远端作业由 `RemoteJob` 通过 `/v1/jobs` 的 HTTP 接口轮询描述。本页只讲这条句柄与轮询契约，不重复说明怎样用名字等一个索引变成可查询。

## 机制是什么

有三样东西经常被说成“作业”，实现里却是三套。第一是作业描述 `DescribeJobResponse`，它一次往返就把状态、进度、失败原因、结果等放在一起带回来；第二是 `JobHandle` 这个内部 trait，它规定每种后端要提供哪些动作，远端的实现是 `RemoteJob`，本地的是 `SpawnedJob`；第三才是调用方手里的 `Job<T>`，它把句柄和一份最近一次学到的缓存拼在一起。等一次作业终结，等于反复调用描述接口，直到某一刻的描述说它到了终态。

远端轮询的节奏由两个常量决定：第一次等待 `INITIAL_POLL_INTERVAL` 是 200 毫秒，之后每次翻倍，直到 `MAX_POLL_INTERVAL` 一秒封顶，所以完成事件最迟大约晚一秒被观察到。每次往返都用独立的 `request_id`，但传的是同一个 `job_id`；状态取 `lifecycle_state`，拿不到才退回 `job_state`；成功、失败、取消三个终态分别走到交付结果、构造 `JobFailed` 或构造 `JobCancelled` 三条出口。过程中这个句柄不缓存结果，缓存只在看到终态或主动刷新时更新。

取消和事件是另外两条通路。取消走 `/v1/jobs/cancel`，是否真的停下要看下一次描述的状态；事件走 `/v1/jobs/query_events`，一次返回 Arrow 批次，翻页游标放在 schema 元数据里而不是单独字段。两者都不改变句柄等终态的循环。

## 数据结构长什么样

### 句柄和缓存

`Job<T>` 只有两个字段：`inner` 与 `cache`。`inner` 是二选一：`JobInner::Handle` 拿着一个 `Box<dyn JobHandle>` 和一个把 `TerminalResult` 解码成 `T` 的函数，或者 `JobInner::Completed(T)` 表示操作在句柄创建之前就完成了，连描述接口都没有提供。`cache` 是一个读写锁保护的 `JobCache`，里面四个槽位：`state` 是最近一次观察到的旧式状态字符串，`lifecycle_state` 是映射后的 `JobState`，`description` 是完整描述，`local_operation_id` 只给本地任务用。`Job::state`、`job_id`、`operation_id` 这些读取器只读缓存，不发请求；`Job::refresh` 与 `Job::status` 才会拉取，并由返回值或缓存顺带更新其它槽位。

| 对象 | 位置 | 职责 |
|---|---|---|
| `JobHandle` | `job.rs` | 后端动作契约：状态、等待、取消、重试、描述、事件等，不匹配的后端默认报不支持 |
| `RemoteJob` | `remote/job.rs` | 把每个动作翻成 `/v1/jobs/...` 的一次 POST，再解 JSON 或 Arrow |
| `SpawnedJob` | `job.rs` | 进程内任务：一个 `watch::Receiver<Option<Outcome>>` 让所有等待者共享同一个结局 |
| `TerminalResult` | `job.rs` | 后端无关的成功载荷；本地任务没有请求编号，远端任务带请求编号 |
| `JobCache` | `job.rs` | 最近观察到的状态、类型化状态、描述与本地编号 |

### 类型化状态及其分层

`JobState` 定义在单独的 `state` 模块里，有 `Created`、`Queued`、`InProgress`、`Succeeded`、`Failed`、`Canceled`、`TimedOut`、`Unknown(String)` 八个值。`is_terminal` 只认成功、失败、取消、超时四个终态；`is_success` 只认成功；未知值保留原始字符串，既不算成功也不算终态。这个模块分两层：远端 `remote/job.rs` 里另有一个私有 `JobState` 只作旧式客户端标签的折叠，把 `in_progress`、`created`、`queued` 都折成“运行中”，把 `DONE`、`succeeded` 折成“完成”，把 `TIMED_OUT` 折成“失败”，其余原样作 `Other`。公开的 `Job::status_typed` 则用前一个细粒度枚举，并保留服务端报的未知细节。

可见“正在运行”这个旧标签在远端折叠里对应四种服务端原文；而细节状态里 `Created`、`Queued` 与 `InProgress` 是分开的，`Unknown` 是独立的。两套枚举不能互相替代：一个只看旧标签的客户端可能把未知状态当作继续等待，而一个只看细节状态的客户端能进一步区分是首次排队、还是已经执行了一段时间。

### 等待选项与事件请求

`JobWaitOptions` 两个字段：`timeout` 与一个私有的进度回调。回调是 `Arc<Mutex<dyn FnMut(&JobDescription) + Send>>`，文档要求它尽快返回。`JobWaitOptions::timeout` 的注释把它定为包含请求和退避在内的总上限，`None` 表示无限等待，零值只允许已经就绪的结果通过。`JobEventsRequest` 有三个可选字段：`limit`、`filter`、`page_token`。限制是每页行数，不是整个历史总量；过滤器作用在 `state`、`updated_by`、`emitted_from`、`emitted_by`、`claim_entity` 这些列上；游标是不透明字符串，必须原样传回。`fetch_job_events` 解完 Arrow IPC 流后，如果批次数为零，会补一个带 schema 的空批次，这样“没匹配到”也保留列定义。

<figure class="wiki-viz" data-viz="lancedb-job-state-cancel-matrix" data-kind="matrix-grid" data-title="作业状态与是否可终止的对应矩阵"></figure>

## 怎么实现的

### 一是远端接口的命名与载荷

`RemoteJob<S: HttpSend>` 只有一个 HTTP 客户端与一个 `job_id` 字符串。它把每个动作落到一个 `/v1/jobs` 下的路径：描述走 `describe`，等待也走 `describe` 反复轮询，取消、重试、时间线、worker 栈、统计、事件各有自己的路径。描述请求体只有一个字段，响应体用 `DescribeJobResponse` 解析，所有字段都带 `#[serde(default)]`，因此老服务端少给字段不会被当成版本不兼容，多给字段也能被忽略。重试接口要求响应带非空的 `job_id`，缺失时报“job retry response omitted the successor job_id”；时间线要求 `traceEvents` 是数组；worker 栈要求返回的 `worker_id` 与请求一致、`status` 在 `captured`、`unavailable`、`unsupported` 里，并且有整型的 `execution_epoch`；统计要求返回同一个 `job_id` 且报告是字符串或 null。这些校验都发生在解码层，不会把不相干的响应悄悄当成成功。

### 二是描述如何变成终态判断

`DescribeJobResponse::state` 优先取 `lifecycle_state`，为空才退回 `job_state`，再交给远端私有 `JobState::from`。所以一个旧服务端只回 `job_state` 也能继续用，新服务端报了细节状态时清单以新字段为准。`wait_with_progress` 每取得一份描述，先交给进度回调（回调锁被毒化时只记一条警告，不中断等待），然后看状态：`Done` 立刻用这一次的 `request_id` 构造 `TerminalResult::remote`；`Failed` 把描述里的 `failure` 取出来转成 `JobFailure`，如果 `result` 里有 `terminal_server` 这段构建信息，就把它的文本拼进消息末尾，保证报出来的是持久化那份终态的撰写者版本，而不是当下应答的查询节点版本；`Cancelled` 立刻返回 `JobCancelled`；`InProgress` 与归入 `Other` 的未知值都继续，只是未知值会打一条调试日志。

继续等待时先睡 `interval`，再把间隔翻倍并封顶一秒。这个“读完再睡”的次序说明两点：第一次描述不用等满一个间隔就发出；如果服务端第一个响应就说完成，一个间隔都不睡。单测 `wait_polls_at_most_every_second` 把前五次都回成 `IN_PROGRESS`，第六次回 `UNIT_JOB`，断言总描述次数为六、总耗时约 3.4 秒，对应的间隔序列是 200、400、800、1000、1000。注意这里的“约三秒半”是测试里的时钟读数，源码没有在别处对这个总时长做承诺。

### 三是超时只结束等待，不改写作业

`wait_with_options` 在有 `timeout` 时算出一个截止时刻（溢出就报输入非法），用 `timeout_at` 把整个内部等待包起来，然后才调用 `wait_with_progress_opt`。无论是正在等一次描述请求，还是正在睡退避间隔，截止一到都立即返回一个 `Error::Timeout`；错误消息里带着作业编号或“operation”，并针对不同情况给出不同提示：本地或查询句柄提示“保留句柄继续等”，有注册表编号且类型不是查询的提示可以继续用这个句柄，也可以用 `Connection::open_job` 重新挂上去。超时不会调用后端取消，不会把作业标成失败，也不清缓存；下一次 `wait` 会从头再走同一个循环，`state()` 仍停在最后一次观察到的值。远端单测 `timed_wait_stops_polling_and_can_resume_or_reopen_typed_maintenance_jobs` 就是这样验证的：小超时让轮询只跑了两次就停，之后再等能等到结果，用同一编号重新描述并构造新句柄也能等到同一份结果。

### 四是等待时观察进度是复用同一个轮询器

`Job::wait_with_progress` 用默认等待选项外加一个回调实现，真正的内部循环由后端提供。远端的实现每次描述之后、判定状态之前调用回调，所以最后一个终态描述本身也会被看到；而本地后端没有描述可看，`JobHandle::wait_with_progress` 的默认实现直接忽略回调调用 `wait`。`wait_with_progress_opt` 还在回调外面再包一层观察者，把最近一次描述里的状态记下来，等 `handle.wait_with_progress` 返回后用 `terminal_state` 把结果映射成完成、失败或取消并写进缓存；其它错误不算对作业的裁决，所以不写。

### 五是进度与类型化状态从哪里来

`Job::refresh_state` 先看句柄是否存在，已完成的直接给出“finished”。有句柄时先调 `handle.describe()`；报不支持（本地任务）就退回 `handle.status()` 拿字符串；其它错误原样上抛。缓存里的 `lifecycle_state` 优先取描述中的细节状态，没有才用标签折算；`status` 返回值的例外只有一种：一个处于运行中、类型是 `function_refresh`、尚未暂停、阶段恰好是 `waiting_for_capacity` 的作业报成“waiting_for_capacity”。`Job::status` 与 `Job::progress` 都会刷新一次，`Job::status_typed` 刷新后返回类型化状态。`Job::wait` 只保证终态已被观察到，顺带写入 `state` 与 `lifecycle_state`，不会顺带填满描述，其它细节仍要 `refresh`。

### 六是取消与完成是同一个句柄的两个出口

`RemoteJob::cancel` 只发一次取消请求并检查响应，不立刻改状态；取消是否生效由之后的描述体现。进程内作业的取消更微妙：有取消函数时就先 `select!`，若在取消执行之前已经观察到结局就直接返回，否则等取消函数返回后再中止任务；没有取消函数的任务直接中止。`SpawnedJob` 用第二个任务观察原任务，原任务成功就把序列化后的结果装进 `TerminalResult::local`，返回错误就装成因共享的 `Error`，被中止则记为取消；序列化失败也算失败，并在消息里写明“failed to serialize job result”。`Outcome::into_result` 把原始错误包成 `JobFailed`，因此不管在哪个后端，等待者看到的失败形态是一致的。

### 七是句柄的身份不止一个编号

`Job::id` 返回后端持有的不透明编号：注册表句柄是服务端作业编号，查询句柄是连接内的 SQL 查询编号，本地句柄没有。`Job::job_type` 对查询句柄直接报“query”，其它情况读缓存里的描述。更细的身份读取器 `job_id`、`operation_id`、`attempt`、`retry_of`、`source_table_version`、`execution_epoch` 都读最近一次描述。对于持久操作句柄，`job_id` 优先返回 `attempt_job_id`；`refresh` 或者 `status` 期间选中的尝试可能变化，但 `id` 不会变。做分页诊断时要先刷新再保存“当前选中的尝试编号”并用它做后续查询，而不是每次调用都读最新字段。`retry` 在新同事上复用原来的解码函数，缓存则是全新的；它要求后端给出后继句柄，本地已完成或没有可重放规格的操作会被拒绝。

### 八是事件与分页游标

`Job::events` 直接把请求交给句柄并返回一批 Arrow 批次；本地句柄没有事件历史，已完成的句柄若是服务端跑的也没有编号可查，两种情况都报不支持。`Job::history` 反复调用 `events`，从每页第一批的 schema 元数据里读游标，直到没有下一页；随后把所有页的批次返回，并把暂存的游标元数据逐个清掉，避免调用方把中间页的游标误当成结果的一部分。如果服务端返回的游标与请求里的一样，就报“job history repeated its page token”错，而不是死循环。`limit` 是每页大小而非总量上限，因此要拿全量历史应调用 `history` 并自行汇总。

### 九是超时之后重新接上与暂停状态

`wait_with_options` 的错误消息里提到 `open_job`。远端实现是先发一次 `describe`，成功就拿这份描述构造一个已经填充缓存的句柄；服务端回 404 时改报 `JobNotFound`，并保留原始 HTTP 错误作为来源，其它错误照常返回。因此挂接并不是重建一个空壳，而是开局就带着一份描述。另外一些继续执行相关的动作是放在连接对象上的：`cancel_job` 请求成功回真，404 回假，其它错误上抛；`pause_job` 与 `resume_job` 分别读取 `paused`、`committing`、`resumed`、`still_pausing` 四个布尔值，映射成暂停、提交中、已暂停三种暂停结果与恢复、仍在暂停中、未暂停三种恢复结果。这些动作都不伪装成 `JobWaitOptions` 的一部分。

<figure class="wiki-viz" data-viz="lancedb-job-state-transitions" data-kind="step-machine" data-title="从提交到终态：未知状态与等待超时怎么走"></figure>

## 一次操作里数据怎么变

以一个远端维护作业为例，从拿到句柄到读完完整历史，观察到的数据是这样一层层变的。**句柄初建**：`Job::new` 只装入 `RemoteJob` 与解码函数，缓存全是 `None`，`status` 与 `job_type` 都还答不上来。**首轮观察**：`wait` 发出第一次描述请求，回调收到整份 `JobDescription`，缓存记下状态；此时若服务端报 `IN_PROGRESS`，循环只睡一个间隔，不留下任何终态。**等待期间**：每轮描述替换缓存里的状态与类型化状态，可能由“创建”走到“运行”，也可能一直停在未知值上。**看到 `DONE`**：立即把该轮的 `request_id` 与 `result` 装进 `TerminalResult`，缓存写上“finished”；返回时若结果类型固定，解码函数把它变成 `T`，缺结果或解析不了时变成带请求编号的错误。**看到 `FAILED`**：构造 `JobFailed`，错误里带着服务端格式化的作业编号与 `JobFailure`，其中可能补充持久终态撰写者的构建标记。**看到取消请求生效**：描述显示取消，返回 `JobCancelled`。**等待超时**：抛出超时错误，前面说的状态一项不变，循环停下，之后重复上述任一过程。

还有一种与轮询无关、却被调用方绑在一起的观察：`events` 返回的批次本身。第 k 页第一次到达时，批次 schema 上挂着下一页游标；`history` 把它原样作为下一页请求的 `page_token`。最后一页没有游标，于是循环结束、游标从所有批次的 schema 里删掉。行数据本身从头到尾没被改写，碎的只是暂存的分页信息。

再补一个慢路径上的细节：如果服务端在中途汇报的是 `Unknown` 字符串，轮询不会因此离开循环，也就不会把缓存写成终态；如果到某个时刻描述接口本身报错，等待直接把这个错误交还给调用方，同样不动作业的终态。只有 `DONE`、失败、取消三种回答才会让一次等待结束并留下终态标签。已经完成后再调用 `wait`，第一次描述就能拿到结果和同一个终态，不会重新进入等待。

## 关键取舍

- **轮询而不是长连接推送。** 每次状态查询都是普通短请求，客户端能重启、别的调用者也能用编号重新接上；代价是完成通知有一秒的延迟，而更细的进度要靠描述里的样本而不是独立推送。
- **等待超时与作业终态分开。** 超时只是调用方这次不再等，不取消也不标注失败；好处是重试等待不会破坏作业，代价是调用方必须自己保存句柄或编号。
- **未知状态按未完成处理。** 旧式折叠把不认识的字符串原样保留并继续轮询，细节 `JobState` 也把未知值视作非终态、非成功；宁可让客户端多等，也不把更新服务端才有的中间态误判成成功。代价是遇到服务端永久卡在未知状态的缺陷时，客户端会一直轮询到调用方超时。
- **缓存只放最近看到的东西。** 状态读取器不发请求让解析零成本、轮询不额外翻倍；代价是要先 `refresh` 一次才能拿到描述细节，否则读到 `None`。
- **终态失败告诉你是谁写的。** 失败消息尽量带持久终态那台服务器的构建号，而不是当前应答请求的查询节点，避免升级期间误导；代价是只在服务端确实发了 `terminal_server` 时才添这段文本。

## 边界与常见误解

- **“`status()` 是纯读取”不准确。** `Job::status` 会刷新一次服务端记录；不发请求的是 `state()` 与 `lifecycle_state()` 这两个缓存读取器。
- **“`status()` 返回 finished 就等于作业成功”不对。** 状态字符串是给展示用的；要判断成功必须看类型化状态或等 `wait` 的结果。未知状态在旧标签里会原样透传，`wait` 不会把它当终态。
- **“等待超时会取消作业或把它标成失败”不成立。** 超时只结束这一次等待，`wait_with_options` 的文档明确说可以继续等或重新挂接；服务端仍然在跑。单测也验证了超时后的轮询确实停下，再次等待能拿到结果。
- **“本地任务失败时 `status` 就是 failed”要说清。** 进程内任务靠 `Outcome` 映射状态与等待结果，失败细节只保证在 `JobFailed` 里；`status` 只是给一个粗分类，不保证完整原因。
- **“恢复只需要 `wait` 的编号就行”看编号哪种。** `Connection::open_job` 只接受注册表编号；查询句柄的编号是连接内 UUID，源码注释写明不能交给注册表接口，也不能在重启后恢复。
- **“按数量或者行数拼游标”不对。** 外部调用方拿到的 `history` 批次里游标已被清理；要翻页只能用 `events` 再 `page_token` 把上一次返回的原值传回去。`limit` 只是每页大小，不是总量。
- **“`Job::progress` 自带一个内部定时器”不准确。** 它只刷新一次并读快照；周期性进度来自 `wait` 的轮询回调，两者由 `JobWaitOptions` 联系起来。
- **清单里“读事件流”需要校正。** 实现是一次带 limit、filter、page_token 的 `query_events` 请求，返回一批保留的事件行，并按游标分页；不是一条持续推送的事件流，也不是取终态结果。

## 源码落点

- [job.rs](<D:/opensource-repos/vector/lancedb/rust/lancedb/src/job.rs>)：`Job`、`JobHandle`、`JobCache`、`TerminalResult`、`Outcome`、`SpawnedJob`、`wait_with_options`、`wait_with_progress_opt`、`refresh_state`、`events`、`history`、`retry`、`job_event_page_token`。
- [job/state.rs](<D:/opensource-repos/vector/lancedb/rust/lancedb/src/job/state.rs>)：公开的细粒度 `JobState`、`as_str`、`is_terminal`、`is_success`。
- [remote/job.rs](<D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/job.rs>)：`RemoteJob`、`DescribeJobResponse`、`ReportedFailure`、`INITIAL_POLL_INTERVAL`、`MAX_POLL_INTERVAL`、`fetch_description`、`fetch_job_events`、`wait_with_progress`、`retry_attempt`、`state`。
- [remote/db.rs](<D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/db.rs>)：`open_job`、`cancel_job`、`pause_job`、`resume_job`。
- [database.rs](<D:/opensource-repos/vector/lancedb/rust/lancedb/src/database.rs>)：`JobDescription` 与 `progress_snapshot`。

## 参考

- [Tokio watch 通道文档](https://docs.rs/tokio/latest/tokio/sync/watch/index.html)：`SpawnedJob` 用 `watch::Receiver<Option<Outcome>>` 让所有等待者读到同一结局。
- [Apache Arrow IPC 流式格式](https://arrow.apache.org/docs/format/Columnar.html#ipc-streaming-format)：`fetch_job_events` 用 `arrow_ipc::reader::StreamReader` 解码事件批次，游标放在 schema 元数据上。

## 与主核 / AI 的关系

长任务在检索系统里很常见：建索引、合并写入、刷新全量嵌入都会耗时。这个句柄把“任务怎样了”从调用路径里剥出来，让服务端在后台继续跑，客户端可以按自己的节奏等待、观察进度或取消。对本地 CPU 任务它是进程内共享结局；对远端维护任务它是 `/v1/jobs` 上的一份描述与一个编号。混合载荷的语义取决于具体任务类型给出的 `JobDescription`，本页不假设任何一类任务的内部实现。若作业里的函数再调用嵌入模型，耗时与失败原因也只在服务端记录，客户端能看到的仍是描述里的消息、阶段与构建标记，而不是本地堆栈。
