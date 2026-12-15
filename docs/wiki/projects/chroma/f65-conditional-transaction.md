---
project: chroma
feature: conditional-transaction
title: ConditionalTransaction 条件事务：读立刻执行，写缓冲到一次提交
page_type: feature
schema_version: 2
refs:
  - path: rust/types/src/conditional_transaction.rs
    symbols: [ConditionalTransactionState, ConditionalBufferedWrite, ConditionalCommitRequest, ConditionalCommitAction, prepare_commit, record_get_response, validate_buffered_write, validate_write_precondition, ConditionalTransactionError]
  - path: rust/chroma/src/conditional_transaction.rs
    symbols: [ConditionalCollectionTransaction, run, get, commit, is_conditional_run_retryable_error]
  - path: rust/frontend/src/server.rs
    symbols: [collection_conditional_get, collection_conditional_commit, conditional_operation_to_buffered_write, enforce_conditional_write_quota]
  - path: rust/frontend/src/impls/service_based_frontend.rs
    symbols: [conditional_commit, conditional_commit_append, conditional_commit_observed_offset, ensure_conditional_transactions_supported_for_tenant]
  - path: rust/api-types/src/get.rs
    symbols: [OccReadToken, OccReadMode, log_upper_bound_offset]
  - path: chromadb/api/models/ConditionalCollectionTransaction.py
    symbols: [ConditionalCollectionTransaction, run, _commit_after_run]
---

# ConditionalTransaction 条件事务：读立刻执行，写缓冲到一次提交

## 先讲个场景

一个应用要在集合里维护一份"任务队列"：先读出 `task-7` 的当前状态，确认它不存在，再把它连同向量与 metadata 一起写进去；另一个客户端同时在确认同一条记录不存在，也准备写入。如果只是把一次 `get` 和一次 `add` 依次发出，两次 `get` 都可能看到空位，两次 `add` 都会被日志接受，最终状态由谁后追加决定——而两个调用方都坚信自己读到的是干净的起始状态。要避免这种静默覆盖，必须把"读到的那一刻"变成可重验的断言，并把一批写绑在这条断言上：断言成立就整批生效，断言被破坏就整批失败，不允许只写一半。

Chroma 给出的答案叫 `ConditionalTransaction`。它把事务限定在**单个集合**内：读走专门的 `conditional/get` 端点，立刻执行并顺手钉住一个 OCC 读令牌；`add`/`update`/`upsert`/`delete` 不在调用时发往服务端，而是本地排队；直到 `commit` 被调用，整批缓冲写才随读令牌与读集一起被送出。Python 侧通过 `chromadb.api.models.ConditionalCollectionTransaction` 暴露同一组原语，Rust 侧的 `ConditionalCollectionTransaction` 则把 `get` 与 `commit` 封装成异步方法，并额外提供 `run` 做自动重试。两端共用一份 `ConditionalTransactionState` 定义的核心规则，所以"先读后写"的一致性语义是跨语言一致的。

这一页要讲清楚四件事：读令牌与读集是怎样被捕获和复用的；为什么写只能缓冲、且在缓冲时就要做前置校验；本地状态机怎样把缓冲写翻译为一次提交；以及 `run` 的重试与手动 `commit` 的边界在哪里。三张图分别沿跨组件时序、本地状态的连续分段、以及事务所处的架构层次切入，让读者看到"预读与提交的分界"到底落在哪些组件之间。

## 一句话职责

`ConditionalTransaction` 把单集合内的一组读后写打包成一次乐观事务：读立刻执行并捕获 `OccReadToken`，写在本地缓冲并校验前置条件，`commit` 时把整批写与读集一并交给 OCC 条件提交；条件被并发写破坏就整批失败，调用方可重读重试。

## 机制是什么

### 读与写的不对称：一个立即可见，一个排队等待

理解这套机制的关键，是先接受一个看似奇怪的设计：**事务里的读是立即发出并立即返回的，写却迟迟不发**。`rust/chroma/src/conditional_transaction.rs` 的文件头注释把这个契约写得非常直白：Reads execute immediately and writes are buffered until an explicit commit or an implicit `run` commit succeeds. 换句话说，事务并不提供"读己之写"的快照隔离——恰恰相反，读完一个 id 之后再用同一个 id 缓冲写，是被明令禁止的（`ReadAfterBufferedWrite`）。这套系统优化的是"多个客户端在同一份快照上做条件写"，而不是让单个客户端看到自己的中间结果。

读的路径是这样的：`ConditionalCollectionTransaction::get` 先构造 `GetRequest`，再交给 `state.prepare_get_request` 打上 OCC 读模式——还没有令牌时用 `OccReadMode::Capture`（让服务端侦察当前日志上界并返回令牌），已有令牌时用 `OccReadMode::AtToken`（钉在同一份快照上）。请求发往服务端的 `collection_conditional_get`，响应携带的 `read_token` 被包装成 `OccReadToken` 塞回 `GetResponse`，最后 `state.finish_get` 记录这次读的 id 集合。写路径则完全不同：`add` 先做常规的 embedding 解析与请求构造，随后只调用 `state.buffer_add`，把一个 `ConditionalBufferedWrite::Add` 压入队列；它返回的 `AddCollectionRecordsResponse` 是默认值，不表示任何服务端写入已经发生。

<figure class="wiki-viz" data-viz="chroma-ct-seq" data-kind="sequence-diagram" data-title="条件事务从预读到条件提交的跨组件时序"></figure>

### 事务状态：七个字段撑起一次乐观事务

`rust/types/src/conditional_transaction.rs` 里的 `ConditionalTransactionState` 是整个机制的中枢，七个字段各司其职：

1. `read_ids: BTreeSet<String>`——读过哪些 id。点读取请求的 id 全记入；过滤读只记返回的 id。
2. `read_token: Option<OccReadToken>`——第一次读捕获的令牌，之后的读必须复用同一个。
3. `known_present: BTreeSet<String>`——在捕获快照里确认存在的 id。
4. `known_absent: BTreeSet<String>`——确认不存在的 id；只有无过滤的点读能证明缺席，因为过滤读没返回某个 id 可能只是过滤条件不满足。
5. `buffered_writes: Vec<ConditionalBufferedWrite>`——按调用顺序暂存的写，每个条目保留该次调用的 id 顺序。
6. `buffered_write_ids: BTreeSet<String>`——第 5 项里所有 id 的成员索引，用来快速判断读后写与重复写。
7. `closed: bool`——事务是否已关闭，关闭后读写一律拒绝且不再 reopen。

源码注释特意强调：`buffered_write_ids` 只是加速校验的集合镜像，**不替代** `buffered_writes` 里按顺序保存的载荷；后者才是真正发往日志的内容。这个区分很重要——如果误把集合镜像当成写内容，整批写的调用顺序就会丢失，而提交时的日志顺序必须和调用顺序一致。

### 捕获：第一次读决定快照，后续读必须对齐

`record_get_response` 是读侧最核心的状态迁移。它先按 `OccReadMode` 取出令牌：`Capture` 模式从响应里取 `occ_read_token()`，缺失就报 `MissingReadToken`；`AtToken` 模式用请求里钉住的令牌；`None` 模式直接报错。接着它校验 `observed_log_offset(read_token)` 能转成 i64，再检查令牌是否与事务已有的令牌一致——不一致就报 `ReadTokenMismatch`，并把两个 `log_upper_bound_offset` 都带在错误里。这一步保证了"一个事务的所有读都在同一份快照上"：如果不强制复用，读到的可能是不同日志位点，读集就失去意义。

令牌一致后，函数按请求形态更新读集。点读（`request.ids` 有值）把请求的 id 全记入 `read_ids`，把返回的 id 记入 `known_present` 并从 `known_absent` 移除；如果请求没有 `where` 过滤，那些请求了但没返回的 id 被标成 `known_absent`，并从 `known_present` 移除——这就是"无过滤点读能证明缺席"的落点。过滤读（`request.ids` 为 None）只把返回的 id 记入读集与 present，不碰 absent。这个区分直接决定了后面哪些写能被缓冲。

读写交错还有一个硬约束：`validate_get_request` 会检查点读请求的 id 是否已被缓冲写过，命中就报 `ReadAfterBufferedWrite`；过滤读则要求 `limit` 必须为正，否则报 `FilterReadRequiresPositiveLimit`。前一条避免了"自己读到自己的中间写"这种破坏快照语义的情况，后一条保证过滤读的读集是有界的。

<figure class="wiki-viz" data-viz="chroma-ct-segments" data-kind="array-segments" data-title="事务状态从读集到缓冲写的连续分段布局"></figure>

### 缓冲：写还不能发，先过本地前置条件

`buffer_write` 在压入队列前先调 `validate_buffered_write`，逐条校验：事务已关闭直接拒绝；`Delete` 若带 `where`、`limit` 或空 id 列表，报 `PredicateDeleteUnsupported`；同一请求内 id 重复报 `DuplicateWriteIdInRequest`；该 id 已经在 `buffered_write_ids` 里报 `DuplicateBufferedWrite`。通过后才把 id 加入索引并把写压入 `buffered_writes`。

真正体现"条件"的是 `validate_write_precondition`：`Add` 要求 id 在 `known_absent` 里，否则报 `AddRequiresKnownAbsent`；`Update` 与 `Delete` 要求 id 在 `known_present` 里，否则分别报 `UpdateRequiresKnownPresent` 与 `DeleteRequiresKnownPresent`；`Upsert` 无条件放行；`BackfillFn` 报 `UnsupportedWriteOperation`。也就是说，事务不会替你"假定" id 的状态——你必须先读出它是存在还是不存在，它才允许你写。这正是读后写一致性的本地一半：本地保证你基于自己读到的快照写，远端（日志服务的 OCC）保证这份快照没被别人改变。

### 提交：两段式 prepare / finish 与 run 的自动重试

`commit` 是本地状态机与服务端的交接点。它先调 `state.prepare_commit`：事务已关闭报 `Closed`；若缓冲写为空，直接给出 `NoOp` 结果（`record_count: 0`）并把状态关闭，不产生任何网络写；否则把 `buffered_writes` 克隆进 `ConditionalCommitRequest`，用 `observed_log_offset(read_token)` 把 u64 位点转成 i64，并把 `read_ids` 从 BTreeSet 展成有序 Vec。随后构造 `ConditionalCommitPayload`，把 `read_token`、`read_ids` 与 `operations` 发到 `conditional/commit`。成功返回后 `state.close()` 收尾。注意 `prepare_commit` 与 `finish_commit` 拆成两段：前者产出请求，后者在服务端确认后计算结果并关闭状态——这样网络失败时状态还有机会重试，不会被提前关死。

`run` 在 `commit` 之上加了一层自动重跑。它用一个 `AsyncFn` 回调作为事务体，第一次用当前事务，后续重试则用 `collection.conditional()` 开一个全新的事务。回调执行期间若某个操作返回可重试的 OCC 错误，且未超过 `max_retries`，就从头重跑回调；回调成功后再隐式 `commit`，若提交也遇到可重试错误，同样重跑。`is_conditional_run_retryable_error` 把三类 HTTP 错误判为可重试：`412 Precondition Failed`、`409 Conflict` 且消息含 `CONDITIONAL_WRITE_CONFLICT_MESSAGE` 或 `ConditionalWriteConflictError`、`429` 且消息含 `Backoff`，以及 `StaleReadError`。这三类恰好对应"快照过期""写冲突""稍后重试"三种乐观失败。回调里如果用户自己调 `commit`，会被 `commit_blocked_by_run` 拦下并返回 `ConditionalCommitInsideRun`，避免双重提交。

### 服务端：同一套规则在 Python 与 Rust 两端汇合

HTTP 侧的两个端点是 `collection_conditional_get` 与 `collection_conditional_commit`。前者先校验租户是否启用事务、日志实现是否支持条件事务，再鉴权、计量，并把请求翻译成带 OCC 模式的 `GetRequest`；响应里补回 `read_token`。后者从 payload 里取出每个 `ConditionalTransactionOperationPayload`，经 `conditional_operation_to_buffered_write` 转成服务端的 `ConditionalBufferedWrite`，逐条做配额校验，最后组装 `ConditionalCommitRequest` 调用 frontend 的 `conditional_commit`。frontend 的 `conditional_commit_append` 把写转成 `OperationRecord`，把观测位点与读集装进 `PushLogsCondition`，交给日志服务做真正的 OCC 冲突判定——那是 f05 已经讲过的另一半机制，这里只说它是本页事务的最终落点。

Python 侧的 `ConditionalCollectionTransaction.run` 与 Rust 的 `run` 是对称的封装（方法名一样，Python 版把最大重试数默认成 3）：它们都在遇到可重试错误时从头重跑回调；而 `chromadb.api.rust.RustBindings` 与 `chromadb.api.segment.SegmentAPI` 对条件事务方法直接抛 `unsupported`，说明**只有 HTTP 前端与 Rust 绑定**真正支持这一机制，本地嵌入式通道明确不支持。这就是为什么事务能力有"租户级开关"和"日志实现必须支持"两道前置检查——它们不是冗余，而是对能力边界的忠实表达。

## 数据结构长什么样

### ConditionalBufferedWrite：四种写的一种联合

`ConditionalBufferedWrite` 是 Add/Update/Upsert/Delete 四种请求的枚举。它的 `operation()` 把变体映射回 `Operation` 枚举，`ids()` 返回该次写涉及的 id 切片（Delete 的 ids 是 `Option`，取不到就返回空切片）。它保留完整的请求载荷，因此序列化后能还原成带 embedding、document、uri、metadata 的操作；同时又能在本地快速回答"这次写是哪个操作、涉及哪些 id"。这两个能力分别被提交路径与校验路径使用。

### ConditionalCommitRequest / Action / Result

`ConditionalCommitRequest` 装三样东西：`buffered_writes`、`observed_log_offset: Option<i64>`、`read_ids: Vec<String>`；`record_count()` 把所有写的 id 数求和。`ConditionalCommitAction` 只有两个出口：`NoOp(ConditionalCommitResult)` 与 `Append(ConditionalCommitRequest)`。`ConditionalCommitResult` 回传 `first_inserted_record_offset: Option<i64>` 与 `record_count: usize`。这组类型精确地表达了"提交要么什么都不做，要么整批追加，要么整批失败"——没有"部分写入"的第三种结果。

### OccReadToken 与 OccReadMode：快照的两个面

`rust/api-types/src/get.rs` 里 `OccReadToken` 只有一个私有字段 `log_upper_bound_offset: u64`，`try_new` 拒绝零（零保留给"没有钉在快照上"的读），`log_upper_bound_offset()` 读取它。`OccReadMode` 有三态：`None`、`Capture`、`AtToken(OccReadToken)`。`GetRequest` 的 `with_occ_read_token` / `with_occ_read_token_generation` 分别设置后两者。事务状态在 `prepare_get_request` 里按"是否已有令牌"选择模式，从而把一个事务的所有读钉在同一位点。

<figure class="wiki-viz" data-viz="chroma-ct-layers" data-kind="arch-layers" data-title="条件事务横跨的四层与单向依赖"></figure>

### 在线路上的载荷：请求、响应与操作联合

本地状态机之外，还有一组只活在序列化边界上的类型。`rust/types/src/api_types.rs` 里 `ConditionalGetRequestPayload` 装着 `ids`、`where_fields`（用 `serde(flatten)` 摊平的原始 where）、`limit`、`offset`、`include` 与 `read_token: Option<u64>`；`into_get_payload` 把前五项拆成普通的 `GetRequestPayload`，令牌单独留给前端设置 OCC 模式。回应侧的 `ConditionalGetResponse` 镜像 `GetResponse` 的六个数据字段，再补一个 `read_token: u64`，`from_get_response` 负责把普通读响应与侦察到的位点拼成它——注意这个响应里的令牌是非 `Option` 的，前端保证一定填得上，否则返回 `InvalidArgument`。

写侧的线路类型是 `ConditionalTransactionOperationPayload`，它用 `#[serde(tag = "operation", content = "payload", rename_all = "snake_case")]` 把 Add/Update/Upsert/Delete 编成带判别字段的 JSON；`ConditionalCommitPayload` 则把 `read_token: Option<u64>`、`read_ids: Vec<String>` 与这批 operations 合成一次提交请求。这组类型解释了为什么 Rust 客户端的 `ConditionalCollectionTransaction` 要同时维护 `state`（本地校验）与 `operations`（线路载荷）两份写：`state.buffered_writes` 用于前置条件判断与 `prepare_commit`，`operations` 是已经转成 payload、可以直接塞进 HTTP body 的形态。两者内容对应但职责不同——前者服务本地状态机，后者服务网络序列化。

### 错误分类：本地校验与远端失败的三种语义

`ConditionalTransactionError` 的每个变体都映射到 gRPC 状态码：`Closed`、`FilterReadRequiresPositiveLimit`、`ReadAfterBufferedWrite`、`PredicateDeleteUnsupported`、`AddRequiresKnownAbsent`、`UpdateRequiresKnownPresent`、`DeleteRequiresKnownPresent`、`DuplicateWriteIdInRequest`、`DuplicateBufferedWrite`、`UnsupportedWriteOperation`、`UnsupportedLogImplementation` 归 `InvalidArgument`；`TransactionsDisabled` 归 `Unimplemented`；`MissingReadToken`、`ReadTokenMismatch`、`ReadTokenOutOfRange` 归 `FailedPrecondition`。这个分类本身就是一张"错误从哪一层来"的地图：前一类多是本地状态校验，后一类多是快照或能力问题。服务端的 `ConditionalCommitError` 再叠一层：`Transaction(_)` 透明包裹事务错误，`TransactionsNotSupported` 表示日志实现不支持，`InvalidArgument` 用于范围校验失败，`Backoff` 表示 wal3 让稍后重试，其余归 `Other`。错误从本地状态机冒到客户端、再冒到 HTTP 层，类型一层层换名字但语义不变，调用方按状态码就能判断该改请求、该重读重试，还是该放弃。

## 怎么实现的

### 一次完整事务的逐步推进

把上面几节串起来，一次典型的事务 following 这条链：应用通过 `collection.conditional()` 拿到一个 `ConditionalCollectionTransaction`；第一次 `get` 让 `state.prepare_get_request` 打上 `Capture` 模式；服务端 `collection_conditional_get` 侦察日志上界、返回 `read_token`；客户端把令牌包装成 `OccReadToken` 交给 `state.finish_get`，记下 `read_ids` 与 present/absent。随后若干次 `add`/`update` 只做 embedding 解析与 `state.buffer_*`，每次都过一遍前置条件校验。最终 `commit` 触发 `state.prepare_commit`，产出带令牌与读集的 `ConditionalCommitRequest`，发往 `conditional/commit`；服务端逐条转写、配额校验，组装 `PushLogsCondition` 交给日志服务做 OCC 冲突判定；成功则 `state.close()`，返回 `first_inserted_record_offset` 与 `record_count`。

### 读后写为什么被禁止

这是理解事务语义最容易踩的坑。因为读是立即执行的，如果允许"先缓冲一个写，再读同一个 id"，返回的将是快照里的旧值——调用方可能误以为这个旧值代表写之后的实时状态，据此做下一步判断。Chroma 选择直接禁止：`validate_get_request` 在点读请求里发现 id 已在 `buffered_write_ids` 时抛 `ReadAfterBufferedWrite`，`record_get_response` 在响应 id 里发现已缓冲写的 id 时也抛同样的错误。两条检查分别覆盖"读之前已写"与"写之后才返回"两个方向。这个约束也解释了为什么 `run` 的回调每次重试都要从头执行：重试会拿到全新生的事务状态，之前缓冲的写不会残留。

### known_present / known_absent 的对称性

这两个集合不是随便维护的：只有无过滤的点读能把一个 id 标成 absent，因为"过滤读没返回它"无法排除它存在但被过滤掉的可能。代码里 `if request.r#where.is_none()` 才执行 absent 标记，正是这条规则的守卫。`Update`/`Delete` 只接受 present，`Add` 只接受 absent，`Upsert` 两边都不要求——这个不对称恰好对应四种写的语义：Update 与 Delete 必须有目标，Add 必须没有目标，Upsert 无论有无目标都能工作。

### 位点从 u64 到 i64 再到 proto

同一个"观测位点"在链上换三次形态。`OccReadToken.log_upper_bound_offset()` 是 `u64`，只存在于进程内存；`prepare_commit` 用 `observed_log_offset()` 做 `i64::try_from`，超范围报 `ReadTokenOutOfRange`；`PushLogsCondition.observed_log_offset` 是 proto 的 `int64`，跨进程传到日志服务。服务端 `conditional_commit_append` 里若请求没带位点，还会用 `scout_logs` 侦察一个补上——这覆盖"事务只读没令牌、但缓冲了 Upsert"这类边界。每一次换型都有明确目的：内存里用 u64 避免负数，proto 用 int64 兼容现有的日志偏移表示，缺失时侦察保证条件永远不会退化成无条件追加。

### commit 的两段式与关闭状态

`prepare_commit` 与 `finish_commit` 拆开不是偶然。前者只产出请求与读集、不关闭状态；后者在收到成功响应后才算 `record_count` 并置 `closed = true`。这意味着一次网络失败（非 OCC 冲突）之后，调用方还有机会对同一个事务重新 `commit`——状态还没关。相反，`run` 的隐式提交一旦走到 `commit` 成功路径，事务立即关闭，回调返回值被保留。手动 `commit` 若在 `run` 回调内被调用，会被 `commit_blocked_by_run` 拦下——这条护栏防止回调与框架各提交一次，造成重复追加。

### 能力开关与租户白名单

`ensure_conditional_transactions_supported_for_tenant` 先查 `should_enable_transactions_for_tenant`：全局开关关着且租户不在白名单，报 `TransactionsDisabled`；再查 `log_client.supports_conditional_transactions()`，不满足报 `UnsupportedLogImplementation`。`ensure_conditional_commit_supported_for_tenant` 同理但报 `ConditionalCommitError::TransactionsNotSupported`。HTTP 端点在真正做任何工作前就调用它们，说明事务能力是"租户 × 日志实现"的二维门控，而不是默认可用。

### 与其他机制的边界

事务本身不做冲突判定——那是日志服务里 `PushLogsCondition` 与 wal3 准入谓词的事（见 f05）。事务本身不做 embedding——写在缓冲前已经过正常的 `resolve_embeddings` / `resolve_update_embeddings`。事务本身不做配额与计量——它们照常在 HTTP 层对每个缓冲写执行 `enforce_conditional_write_quota`。把它理解成"读快照钉住 + 写前置校验 + 一批原子提交请求"的本地 orchestrator，就不会误以为它自己实现了 ACID 的全部。

## 一次操作里数据怎么变

看一条具体轨迹：集合里原本没有 `task-7`。事务第一次 `get(["task-7"])`，`prepare_get_request` 因还没有令牌而打上 `Capture`；服务端 `collection_conditional_get` 在日志上界 42 侦察后返回空结果和 `read_token = 42`，`ConditionalGetResponse.from_get_response` 把令牌拼进响应；客户端把令牌包装成 `OccReadToken` 交给 `finish_get`，`record_get_response` 把 `task-7` 记入 `read_ids` 与 `known_absent`，同时 `read_token` 字段被钉住。应用调用 `add(["task-7"], ...)`，`validate_write_precondition` 看到 `Add` 且 id 在 `known_absent`，放行；一个 `ConditionalBufferedWrite::Add` 被压入 `buffered_writes`，`buffered_write_ids` 加入 `task-7`，而 `operations` 里同步多出一条 Add payload。应用调用 `commit`，`prepare_commit` 产出 `observed_log_offset = 42`、`read_ids = ["task-7"]`、一批 Add 写；服务端 `collection_conditional_commit` 逐条转写并做配额校验，frontend 转成 `PushLogsCondition` 交给日志服务。

如果此刻没有别的客户端在位点 42 之后写过 `task-7`，条件成立，批追加成功，`first_inserted_record_offset` 指向新记录起点，`record_count = 1`。如果另一个客户端抢先把 `task-7` 写进了位点 43，日志服务在重扫已提交日志时发现冲突，返回 `409 ConditionalWriteConflictError`；`run` 会把这个错误判为可重试，用全新事务从头再跑回调——重新读到 `task-7` 已存在，这次应用若选择 `upsert` 而不是 `add`，就能在新快照上成功提交。手动 `commit`（不经 `run`）则把冲突直接抛给调用方，由它决定重试策略。

再走一个失败分支：应用在 `add(["task-7"])` 之后又调 `get(["task-7"])`，期望看到自己刚缓冲的写。`validate_get_request` 发现 `task-7` 已在 `buffered_write_ids`，立刻抛 `ReadAfterBufferedWrite`，请求根本不会发到服务端。这不是 bug，而是"读的是快照、不是自己的草稿"这条语义的直接体现。

还有一个只读分支值得单看：事务只调用 `get` 而没有缓冲任何写，然后 `commit`。`prepare_commit` 看到 `buffered_writes` 为空，直接返回 `NoOp`（`first_inserted_record_offset: None`、`record_count: 0`）并把状态关闭，服务端不会收到任何 `conditional/commit` 写请求。这个设计保证"探一下快照"不会污染日志，也解释了为什么 OCC 的位点只由读产生、写只由提交消费。反过来，如果缓冲了写却没有先读，`read_token` 为 None、`read_ids` 为空，提交仍可发生——`PushLogsCondition` 只剩一个位点或干脆靠 `scout_logs` 补一个，这就是"无读事务"的边界：它退化成一次带位点断言的普通追加，保护力度弱于完整的读后写事务。

## 关键取舍

**读立即、写缓冲**：换来的是"所有读都在同一快照"，代价是读己之写不被支持，且应用不能用事务实现"读改写循环"这种需要看到中间结果的模式。

**本地校验 + 远端冲突判定分离**：本地只判断事务内部自洽（前置条件、重复、读后写），跨客户端冲突全部推迟到日志服务。这让本地状态机保持纯函数式、可单测，但要求网络往返才能最终确认提交。

**只支持单集合、不支持嵌套、不支持查询、不支持谓词删除**：文件头注释把这些限制列成一节。把边界写清楚比假装支持更重要——`PredicateDeleteUnsupported`、`UnsupportedWriteOperation` 这些错误让调用方立刻知道越界，而不是得到静默的错误结果。

**`run` 自动重试 vs 手动 `commit` 自主控制**：`run` 用回调重跑把冲突处理内建，适合"读改写"的幂等场景；手动 `commit` 把冲突抛给调用方，适合需要自定义退避或人工介入的场景。两者不能混用（回调里调 `commit` 会被拦）。

**Upsert 无条件放行**：因为 upsert 的语义覆盖"存在则更新、不存在则插入"，它不需要 present/absent 前置条件。这是四种写里唯一的"无条件"操作，也是 `run` 重试里最常用的写——重试时快照可能变了，upsert 仍能安全落盘。

## 边界与常见误解

- **误解：事务提供读己之写。** 实际上读的是捕获快照，写完再读同一 id 会抛 `ReadAfterBufferedWrite`。事务优化的是多客户端条件写，不是单客户端的草稿视图。
- **误解：`add` 返回成功表示数据已写入。** 它只是把写缓冲进本地队列，返回的是 `AddCollectionRecordsResponse::default()`；只有 `commit` 成功才真正落盘。
- **误解：所有 API 通道都支持事务。** `chromadb.api.rust.RustBindings` 与 `chromadb.api.segment.SegmentAPI` 对条件事务方法直接抛 unsupported；只有 HTTP 前端与 Rust 绑定通道支持。
- **误解：位点相同就安全。** 位点只钉住快照；并发写是否碰到读集或写集里的 id，由日志服务的 OCC 判定，这就是 f05 的内容。
- **误解：过滤读能把没返回的 id 标成"已知不存在"。** 只有无 `where` 的点读能证明缺席；过滤读没返回某 id 可能只是过滤条件不满足。
- **误解：`run` 回调里可以手动 `commit`。** 会被 `commit_blocked_by_run` 拦下，返回 `ConditionalCommitInsideRun`——`run` 自己会隐式提交。
- **误解：事务能跨多个集合。** 文件头明确写着 Transactions are scoped to one collection；跨集合一致性不在它的能力范围。
- **误解：只读事务也会产生一条空日志。** `prepare_commit` 看到缓冲写为空会直接返回 `NoOp`，`record_count = 0`，不触碰日志；但状态仍会关闭，之后不能再往里加写。
- **误解：`add`/`update` 的 embedding 由事务层生成。** 写缓冲之前已经过正常的 `resolve_embeddings` / `resolve_update_embeddings`，事务层只保存已就绪的载荷，不碰向量计算。

## 源码落点

| 关心什么 | 去哪看 |
|---|---|
| 事务状态与本地校验 | `rust/types/src/conditional_transaction.rs` 的 `ConditionalTransactionState` |
| Rust 客户端的读写与 `run` | `rust/chroma/src/conditional_transaction.rs` 的 `ConditionalCollectionTransaction` |
| HTTP 端点与鉴权/配额 | `rust/frontend/src/server.rs` 的 `collection_conditional_get` / `collection_conditional_commit` |
| 服务端提交组装 | `rust/frontend/src/impls/service_based_frontend.rs` 的 `conditional_commit_append` |
| 令牌与读模式 | `rust/api-types/src/get.rs` 的 `OccReadToken` / `OccReadMode` |
| Python 封装与支持边界 | `chromadb/api/models/ConditionalCollectionTransaction.py`、`chromadb/api/rust.py`、`chromadb/api/segment.py` |

## 参考

- [Chroma 官方文档：条件事务示例](https://docs.trychroma.com/docs/collections/conditional-transaction)
- [Chroma GitHub 仓库](https://github.com/chroma-core/chroma)
- [Chroma conditional transaction Rust 示例](https://github.com/chroma-core/chroma/blob/main/rust/chroma/examples/conditional_transactions.rs)

## 与主核 / AI 的关系

条件事务是向量库里少见的"显式事务"接口，它把传统数据库里的乐观并发控制搬到了"日志即真相"的向量存储上。对 RAG 应用而言，最有价值的场景是维护带状态的记录：把某条文档标记为已处理、在确认 id 不存在后插入新向量、或在重试时用 upsert 覆盖旧值——这些操作都需要"读到的事实与写入的动作一致"，否则就会出现重复处理或静默覆盖。它不做跨集合事务、不做查询快照，也不替代日志服务层的冲突判定；理解这一点，就能把它放在正确的位置：一个单集合内、读快照钉住、整批条件提交的轻量事务门面。
