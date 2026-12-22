---
project: lancedb
feature: index-progress-and-waiter
title: 索引构建进度与等待：作业句柄、名集轮询与超时边界
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/index/waiter.rs
    symbols: [DEFAULT_SLEEP_MS, MAX_WAIT, wait_for_index]
  - path: rust/lancedb/src/table.rs
    symbols: [wait_for_index, create_index, create_index_async]
  - path: rust/lancedb/src/index.rs
    symbols: [IndexBuilder, progress, execute_async, Job]
  - path: rust/lancedb/src/table/create_index.rs
    symbols: [prepare_index, build_index, test_create_index_progress, test_execute_async_job_waits_for_local_build, test_execute_async_validates_fts_input_before_starting_job, test_execute_async_job_reports_success_to_every_waiter, test_execute_async_failure_keeps_the_source_error, test_execute_async_job_reports_cancellation_to_every_waiter]
  - path: rust/lancedb/src/job.rs
    symbols: [Job, JobState, JobWaitOptions, Outcome, SpawnedJob, wait, wait_with_progress, wait_with_options]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [submit_create_index, create_index, create_index_async, index_job, wait_for_index, test_wait_for_index, test_wait_for_index_timeout]
  - path: python/python/lancedb/table.py
    symbols: [create_index, create_index_async]
---

# 索引构建进度与等待：作业句柄、名集轮询与超时边界

## 先讲个场景

大表开始建向量索引后，调用者想同时服务其他请求。一种代码只等构建完成；另一种先拿到任务句柄，稍后再查状态。两种要求看似都属于“建完通知我”，背后却存在独立的路线：原生索引构建通过异步接口在进程里派发任务，远端可能在服务端排入队列；另有 `wait_for_index` 按名称复查索引列表和统计。它们回答的问题并不完全相同。有时同名旧索引已经能命中，新的替代构建仍没有结束；有时统计虽已变为零，后续写入又带来尚未覆盖的行。更棘手的是，同一张表可以被不同调用者打开，一个持有服务端任务号，另一个只拿着表名；在服务端构建之外，客户端还有自己的截止时间。必须先说清等的是哪项工作、核对的是谁的状态，才能谈合理超时。

<figure class="wiki-viz" data-viz="lancedb-index-waiter-sequence" data-kind="sequence-diagram" data-title="按名字轮询：看到零未索引行才交还控制"></figure>

## 一句话职责

`execute_async` 返回可用于观察和等待的 `Job`，具体句柄有原生任务或远端作业两种来源。`Table::wait_for_index` 是另一种约定：按名称列出索引并查询统计，直到要求的名字都可以确认 `num_unindexed_rows == 0`，或者时间耗尽。`IndexBuildProgress` 回调则主要向构建阶段报告进度；这三者不能当成同一个通知机制。

## 机制是什么

### 先区分观察“索引现在怎样”和观察“这次构建怎样”

索引统计是名称、类型、已索引行和未索引行等描述。它能够说明现在有哪些覆盖信息，但统计对当前表的解释受覆盖和实现口径影响。`wait_for_index` 通过这类证据判断一组名字已就绪，没有把它提交时创建的某个作业 ID 作为输入。因此它并不自动知道：你这次要等的是新版本、旧定义，还是服务端正在后台准备的替代构建。源码在远端提交路径特别注释，同名的旧索引可能已经就绪。

`Job` 则是对某次操作可能的终态结果持有的句柄。在原生 `execute_async` 经准备后 `Job::spawned` 由任务返回操作结果，调用者持有 `Arc` 或克隆句柄时，多个等待者可共享结果；在远端，它可以从服务的 job ID 绑定轮询，或者在没有 ID 时直接给出已完成句柄。名称替换、旧索引和在服作业可以在时间上重叠。要关心本次提交何时结束，读本次句柄；要关心某个已存在的索引名是否覆盖全表，使用名集等待。

<figure class="wiki-viz" data-viz="lancedb-index-wait-branches" data-kind="flow-chart" data-title="超时和持续写入：按名字等待的终止条件"></figure>

## 数据结构长什么样

### `Job` 的成功结果、内部槽位和缓存不是同一份表

`Job<T>` 的 `inner` 可能是 `JobInner::Handle`，携带抽象 `JobHandle` 和解码函数，也可能是已经完成的 `JobInner::Completed(T)`。`cache` 是近期观察到的状态、类型和描述；注释强调它们未必在创建时就填充。`Job::wait` 能记录终态，却不代表所有注册表字段都已拉取，需要查看细节时还要 `refresh` 或 `status`。`Job::state` 等读取器观察的是上次或本次已获取的信息，不能看成每次读取自动做最新服务端往返。

`Job::new_done()` 没有网络句柄，却缓存了 `"finished"` 与 `JobState::Succeeded`。在 `create_index_async` 准备遇到 `exist_ok` 跳过时，返回这个已经完成的对象；调用者拿到它并等得到成功，并不证明刚执行了训练。它同样可能发生在远端响应不含作业 ID 的路径：会得到完成的 `Job`，但此次实际构建可能仍由服务端异步跑；这不是统一存在的 `wait_for_index` 自动调用，更不等于新的构建已经完成。拿到的“已完成”属于创建接口在该层的契约，与同名进程是否会覆盖原索引不能混为一谈。

### 构建阶段用的 `IndexBuildProgress` 比作业状态更细

`IndexBuilder` 持有 `Option<Arc<dyn IndexBuildProgress>>`。文档中的接口有 `stage_start(&self, stage: &str, total: Option<u64>, unit: &str)`、`stage_progress(&self, stage: &str, completed: u64)` 与 `stage_complete(&self, stage: &str)`，把阶段可观察量转给依赖构建器。它没有在这个构造器储存一个全局百分比，也没有由包装器每构建一行自己送一次回调。具体阶段名和调用频次属于实际训练内容。`test_create_index_progress` 核对示例的 `train_ivf`、`train_quantizer`、`shuffle` 与 `merge_partitions` 两个入口都经历了阶段开始与完成。

这个进度回调与 `Job::wait_with_progress` 不同。后者回调拿到的是服务端提供的 `JobDescription`，用于每次 wait 轮询取得的描述；`IndexBuilder::progress` 文档及远端提交代码明确限制在 Embedded，传给 Enterprise 会报不支持，若要基于作业进度则用异步句柄。这是避免把一个仅可实现于本机构建阶段的观察器误派发到远端。

### `JobWaitOptions` 的客户端截止是另一类时限

`JobWaitOptions` 有 `timeout` 与 `progress`；`wait_with_options` 给 `wait` 提供显式截止和观察回调。`wait_with_progress` 不另建生命周期或重试循环，类内实现借助底层 `handle.wait_with_progress(Some(observer))`，回调每次描述都会被通知。其中 `wait_for_index` 与 `JobWaitOptions` 的直接来源不同。前者只约束等待函数自己的截止，后者还影响状态查询与退避的等待过程。两类调用都没有用超时来取消后台工作。

## 怎么实现的

### 异步索引创建先经过同步可判定的一部分

原生 `create_index_async` 在派发任务前调用 `prepare_index`。成功得到 `PreparedIndex` 才会分配 task，失败就直接向调用者返回；特殊跳过会直接 `Job::new_done()`。所以 `execute_async().await` 能成功拿到句柄，不表示所有可能在后台发生的错误已在派发前发现。冲突、构建、训练与发布阶段可能出现的新失败，由 `job.wait()` 的结果呈现。`test_execute_async_validates_fts_input_before_starting_job` 观察了异常列、类型和粒度落在预备阶段；另一些测试则在拿到作业后才等到替换冲突的失败。

原生任务以 `SpawnedJob` 管理，内部有 `watch::Receiver<Option<Outcome>>`、终止任务的控制和可选取消函数；派发后由另一个任务观察原任务终止，以便把成功、错误和取消统一送给等待者。`Outcome` 里面保存 `Succeeded`、共享 `Arc<Error>` 的 `Failed` 或 `Cancelled`，以可复制的方式保存一次构建的结论。测试 `test_execute_async_job_reports_success_to_every_waiter` 用四个并发调用与一次成功后晚到的调用核验；`test_execute_async_job_reports_failure_to_every_waiter` 则确认不同等待者都看到失败，不是第一个消费掉错误后剩下的人被当成成功。

### `Job::wait` 的读取和结束有两个不同来源

`wait_with_progress_opt` 对普通句柄建立观察器，以每个 `JobDescription` 的 `lifecycle_state` 或 `state` 字符串更新它刚才见到的状态。底层返回后，`terminal_state(&settled)` 能把 `Error::JobFailed` 和 `Error::JobCancelled` 也记录为终态的观察。之后再解码结果，成功会返回值；失败和取消给出对应错误。已完成内部结果只回传缓存值和 `"finished"`。整条路径把“已经观察到哪个终态”和“完整描述或所有统计是否拉取”分开，这是 `Job` 缓存设计的实际用途。

本地失败的来源也不应被丢弃。`test_execute_async_failure_keeps_the_source_error` 期望收到 `Error::JobFailed`，其中 `failure.source` 留有最初的替换冲突错误，`failure.message` 与它的字符串对应；不能给本地构造一些只有远端才有的 phase 信息。Job 类中也有普通传输错误与终态错误的区分：不是每一个出错响应都能证明作业最终失败。

### 有服务端 ID 时，等待针对本次提交

远端 `submit_create_index` 读取响应是否有可提取的 `job_id`。`create_index_async` 有 ID 时返回 `self.index_job(job_id)`，没有时 `Job::new_done()`。如果同步入口指定了 `wait_timeout`，有 ID 就直接 `timeout(... self.index_job(job_id.clone()).wait())`，源码注释明确这样不会把已经就绪的同名旧索引当作本次替代已结束。反过来说，没有任务 ID 的旧服务路径则使用 `index.name.unwrap_or_else(|| format!("{}_idx", column))` 去调用按名等待。同名旧索引的风险仍存在，默认名逻辑也只是此处兼容路径，不应与原生所有路径同论。

`Job::wait_with_options` 对给定截止使用 `tokio::time::timeout_at`，包括状态请求或退避尚未结束时也能截止。超时错误文案说明操作仍在继续，并建议持有原句柄继续等，或对可重开的注册表作业用 `Connection::open_job`。这次等待的 future 被丢弃，不发送作业取消命令。取消是独立的 `cancel` 接口：已完成时是空操作，处理中是否可停止还取决于任务或服务端。

### 名集等待的循环逐轮缩小，不是所有名字必须同时出现

`wait_for_index` 输入 `index_names` 及 `timeout`，把名字复制到可变 `remaining`。超过 `MAX_WAIT`，也就是两小时，先返回 `Error::InvalidInput`。这个预检与已有名集是否真有工作无关。通过后启动计时，每轮在剩余时间内 `table.list_indices().await?`，再遍历本轮仍在等待的名字：本批不存在就记调试日志并继续；有列表项时调 `index_stats(idx.as_ref()).await?`，遇到 `None` 同样不算完成。只有 `Some(s)` 且 `s.num_unindexed_rows == 0`，才把该名字加到本轮 `completed`。

完成名单只包含这一轮真正确认的项。`remaining.retain(|idx| !completed.contains(idx))` 从剩余集合去掉它们，再检查是否为空；为空即可成功返回，否则本轮以固定的一千毫秒休眠。不把所有未返回的名字当作整批失败，也不要求同一列表结果立即覆盖所有名称。一个新名在本轮未列入，下一轮可以重新看到；一个已列入却稍后查到非零的名字会继续留下。这些转换的关键是 `completed` 的本轮范围和 `remaining` 的持久集合，而不是一次性的全局布尔量。

<figure class="wiki-viz" data-viz="lancedb-index-waiter-unindexed-set" data-kind="collection-state" data-title="等待是一组名下各自的条件，不是一个共享计数"></figure>

### 覆盖归零之后仍然可能有新写入

循环代码注释写明，在持续写入下 `num_unindexed_rows == 0` 可能永远无法稳定，并认为以后应换代到状态或作业模型。这里的等待不是保证从此没有未覆盖行，只是某一轮观测到零。对普通追加后能否让统计再变非零，还受索引与写入路径的维护和索引注册统计方法影响；要具体验证不能只把行的总数和上次已索引数相减。代码的完成条件就是返回来的统计字段为零，不是由等待函数自己重新数一次两者相减。

只对非零数据确认的路线也解释了哪些输入看似成功却没有发出网络查询：空名集在首轮没有需要查看的名字，剩余为空就返回 `Ok`。它不证明表上所有索引都已最新，更不会帮你估计未索引行。想要多个明确索引的最新覆盖，应传入准确名单；如果目标名称解析或命名不匹配，则未成立的等待只能凭 timeout 获知，不能期待它猜出原列名。

### 请求错误与超时并不是同一个出口

列表查询或统计查询使用 `?`。某次读取失败立即返回该错误；只有循环条件中的 `start.elapsed() < timeout` 已经判假后，才会进入末尾诊断。末尾又对每个 `remaining` 尝试 `index_stats`，存在则记录已索引行和未索引行，`None` 记录没找到，随后构造包含余下名字与输入时长的 `Error::Timeout`。这些诊断阶段查询自身还可能出错，不属于已经承诺发出的超时结果。所以标记一个包为“等待超时”前，也要分清是否是在获取状态时发生了别的错误。

### 调用结束不等于后台构建终止

按名等待在截止后返回失败，只是没有在这次调用期间确认全部为零。它没有获知本次构建身份，更不会据此发送取消。按作业等待出错时，文档同样强调：截止仅丢弃等待 future，不会取消操作或给任务标成失败。单独 `cancel` 或任务本身返回的错误才构成另一种结论。下结论时，“构建失败”“等的人提前离开”“索引尚在追赶”是不同的状态，不能只看客户端收到的一个超时来挑一项。

## 一次操作里数据怎么变

设有一张正在接收写入的表。若只关心已有 `text_idx` 此时的覆盖，程序把该名传给等待函数。第一轮可能尚未见到索引，接下来可能看到统计为 Some，但未索引行仍非零；调用保持原句柄和余下名单，每次等待后重新读取。直到一轮列表与该名统计一起确认是零，函数返回成功。名字列表在循环入口查询一次，再对名单中已列出的索引分别读统计；并非每查一个统计都重新枚举全表。若统计里是零，就把该名字标为本轮完成。示意未返回的索引以破折号表示，不把不可判定的值画为零。

若调用通过 `create_index` 配置 `.execute_async()` 并持有该 Job，顺序改变：入口已经完成必要的请求检查，任务开始或已在后台提交；调用返回句柄时任务可能尚不存在于索引列表。`job.wait()` 从该任务或者服务端作业观察终态，之后才把成功转成结果。构建的回调可提供训练、重排等较细的阶段进度；该句柄的 `JobDescription` 则是另一层观察。测试确认原生异步任务 `job.id()` 是 `None`，构建结束后 `list_indices` 才有一条索引；本地没有服务注册表 ID，并不意味着它无法异步运行。

对替代已有索引的提交，进一步区分同步等待中的两套来源。服务端给出任务 ID 时，等待目标被固定为这次提交，旧索引同名存在不会满足该 Wait；旧服务没有 ID 时才改用名字等待。后者可能在替代构建完成前返回。如果消费者拿到的是 async `Job::new_done()`，也不应再把它理解成“刚才那个没有返回 ID 的构建刚刚成功”，此时仍需按实际兼容路径确认覆盖和目标索引状态。

最后，若客户端等待最长时限到期，任务或服务状态可能一点未变。作业仍可继续，客户端可以持同一句柄或重新附着适合重开的对象；而按名等待从来就没有复制过这份任务身份。几轮未就绪后超时的代价是等待者暂时不能依赖新索引，而提前取消则是另一个明确动作。不要把超时恢复设计成再交一次创建请求：用现有身份继续观察，避免把“等超时”无意升级成一次新的替换。

## 关键取舍

按名等待复用现有的列表与统计查询，不要求服务返回 ID，对原生与较旧服务都可用；代价是读的是覆盖与命名信息，在持续写入与同名替换下未必能代表一次构建完成。有 ID 的等待获取本次作业的语义，却依赖服务能力以及客户端的状态读取。调用者必须按目标选路线，而不是看到两个接口都返回成功便认为意义相同。

速度、可靠性与轮询成本相互牵制。名集扫描默认一秒一次，所有名单会透过逐项查询统计获取证据；缩短等待会让客户端更灵快，但增加观察频率。延长可能错过响应时限，也可能在实际上早已无进展时占用等待者。只是超时既不能断定工作失败，也不能自动把失败风险归给训练；只取消等待更不会节省远端运行。应用应考虑真实的耗时预算和失败重试，而非给同一个时限人为套上三种含义。

原生回调和 Job 轮询是分开的观察窗口。`IndexBuildProgress` 提供细粒度阶段证据，`wait` 负责终态与结果，这有助于定位慢在何处，但示例阶段不是所有算法统一的进度枚举，也不能只因回调没有调用就认定没有进度。同一个错或超时可能来自请求阶段、构建阶段、执行器调度和通知读取。输出要分别保留调用前失败、Job 终态失败和客户端截止，评审者才能知道该修哪一个边界。

## 边界与常见误解

- **“返回 Job 意味着索引已经创建，或作业一定在远端执行。”** 原生任务可以尚在制作，`exist_ok` 跳过的原生路径返回直接的完成 Job；远端没有 ID 也可能给完成对象，而服务端构建仍在进行。必须看接口和实际返回证据，不能把同一个 `Job` 类型视为同一种执行位置。
- **“等待成功就是训练与索引覆盖永不出问题。”** `wait_for_index` 找名字再读统计，持续写入下注释明说零不保证稳定；无 ID 时按名的返回还可能受旧同名索引影响。核验本次作业完成和核验覆盖是两件事。
- **“超时会自动取消，取消就是工作失败。”** `wait_for_index` 超时报告未能确认全零；`JobWaitOptions` 超时丢弃等待 future，不调用取消。线程结束、服务端失败、显式取消须依各自结果区分。
- **“统计里未索引为零就是所有名字零，无需看名称集。”** 循环逐项处理，只要 `remaining` 里还有一个名字未确认就不返回。图中示意数值不代替源码读取；完整结果按输入名称及每轮观察变化。
- **“可以把进度回调统一送给 Enterprise，也可以用其替代作业状态。”** `progress` 对 Embedded 进行进度适配与远端拒绝是两条实际代码；远端说明指向任务及 `wait_with_progress`。本页不把什么阶段都会回调写成统一承诺。

## 源码落点

- [名集轮询、睡眠周期与上限](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/index/waiter.rs)：`DEFAULT_SLEEP_MS`、`MAX_WAIT`、`wait_for_index`。
- [公开等待入口](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table.rs)：`wait_for_index`、`create_index`、`create_index_async`。
- [原生准备、作业派发、取消与进度测试](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/create_index.rs)：`prepare_index`、`build_index`、`test_create_index_progress`、`test_execute_async_job_waits_for_local_build`、`test_execute_async_validates_fts_input_before_starting_job`、`test_execute_async_job_reports_success_to_every_waiter`、`test_execute_async_failure_keeps_the_source_error`、`test_execute_async_job_reports_cancellation_to_every_waiter`。
- [通用 Job 对象及进程内结果传播](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/job.rs)：`Job`、`JobState`、`JobWaitOptions`、`Outcome`、`SpawnedJob`、`wait`、`wait_with_progress`、`wait_with_options`。
- [远端提交、任务绑定与名集回退](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/remote/table.rs)：`submit_create_index`、`create_index_async`、`index_job`、`wait_for_index`、`test_wait_for_index`、`test_wait_for_index_timeout`。

## 参考

- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)：不依赖外部服务响应也能确认的名集、句柄和失败行为主要来自 Rust 源码及测试。
- [Python 索引接口的交替说明](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/table.py)：`create_index` 与 `create_index_async` 文档说明没有 ID 时需按名核对，有 ID 才可针对本次创建，提供了同一边界的使用场景。
- [建索引流水](f47-create-index-pipeline-replacement.md)：任务进入后台前与原生命名、替换的关系；本页只展开后续观察。

## 与主核 / AI 的关系

模型构建任务常并发运行，服务端还需接收新的 RAG 查询。把构建句柄交给监控器、用索引状态检查用户可见能力，比用一次固定的休眠时长更适合作为接口契约。客户端失败退避、用户取消、实际构建慢和未覆盖数据不能合并成同一个状态。对于协助编写程序或分析任务的 AI 助手，尤其要保留共享 Job 的查询方法、name-based waiter 的输入和终态的差异；不要用未经验证的完成百分比，也不要把读取 0 排队的估算当成已经通过测试的性能保证。
