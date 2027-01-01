---
project: postgres
feature: logical-replication-apply
page_type: feature
schema_version: 2
refs:
  - path: src/backend/replication/logical/worker.c
    symbols: [ApplyWorkerMain, apply_dispatch, apply_handle_insert]
  - path: src/backend/replication/logical/launcher.c
    symbols: [ApplyLauncherMain, logicalrep_worker_launch]
---

# 逻辑复制应用

<figure class="wiki-viz" data-viz="postgres-i05-logical-replication-apply" data-kind="flow-chart" data-title="逻辑复制应用"></figure>

## 一句话职责


订阅端的 apply 系列后台 worker 接收发布端按逻辑复制协议推送的事务变更消息，把其中的行变更与 DDL 元数据在本地库上真正执行，并回送进度确认。

讲逻辑复制的订阅端：worker 概念与 launcher 的拉起/节流、apply worker 的连接与起手、协议消息如何分派并翻译成本地行操作、以及权限身份与冲突处理。

## 先讲个场景


逻辑复制让一个数据库（订阅端）持续跟随另一个数据库（发布端）的变化：发布端上的 INSERT、UPDATE、DELETE 等，会以协议消息的形式流到订阅端，由订阅端在本地表上重放。和物理复制不同，订阅端不需要读 WAL，也不是「同一份数据的字节副本」—— 它只是一个**普通的客户端**，连到发布端、请求一份「已经解码好的变更流」，然后把这些变更在本地的表上执行。

订阅端的核心是一个（或多个）后台 worker。`launcher` 进程不断扫描 `pg_subscription`，为每个启用的订阅保证有一个 leader apply worker 活着；leader apply worker 连接发布端，从上次的进度（origin 状态）继续接收变更消息，并把每一条 INSERT/UPDATE/DELETE 翻译成本地对表的插入/更新/删除。此外还有做了特殊工作的 worker：`tablesync` 负责表的初始数据拷贝、`sequencesync` 同步序列、`parallel apply` 用于大事务的并行应用。

本页讲订阅端：worker 的种类与生命周期（launcher 如何拉起、apply worker 如何连接并起手）、应用循环如何把协议消息分派给各 handler、以及一行的插入如何走「解析远端元组 → 打开本地关系 → 组装 slot → 执行」的路径，还会讲到权限身份与冲突处理。发布端的解码与快照、初始表拷贝、origin 进度的存储、物理复制协议，都不在本页。

## 数据结构长什么样



### `LogicalRepCtx` 与 `LogicalRepWorker` 槽位

订阅端的 worker 在共享内存里登记：`LogicalRepCtx->workers[]` 是一组 `LogicalRepWorker` 槽位（数组大小由 `max_logical_replication_workers` 决定），每项包含 `type`（worker 类型：apply/table sync/sequence sync/parallel apply）、`dbid`、`subid`、`relid`（tablesync 针对的表）、`generation`（本次启动的代号，用来识别「同一个槽位被重新拉起」）、`pid`、`ready`/`attached` 等状态。`LogicalRepWorkerLock` 保护这个数组的分配与修改。`logicalrep_worker_launch` 在锁内找到空槽、填字段、构造 `bgworker` 描述并注册。

### `LogicalRepRelMapEntry`：关系映射与列对应

应用端会缓存一份「发布端关系 ↔ 本地关系」的映射：`LogicalRepRelation`（远端关系的列名、类型、发布列、键列等）和 `LogicalRepRelMapEntry`（本地关系的 `Relation`、`LogicalRepRelation *`、列映射、是否本地有额外列等）。它由 `logicalrep_rel_open` 按远端 relation 的 OID 打开/建立，用 `RowExclusiveLock` 锁定本地关系；`should_apply_changes_for_rel` 检查这个关系是否在订阅的发布集合里；`logicalrep_rel_mark_updatable` 等辅助函数还会决定它的 key 与更新策略。关系映射不是每行都重建的，而是缓存在一个哈希表里，直到收到新的 `RELATION` 消息（发布端 schema 变化）才更新。

### `RemoteTransaction` 与流式事务状态

应用循环维护一个「远端事务上下文」：`remote_final_lsn` 或 `remote_ctx.finish_lsn`（远端 COMMIT 声明的最终 LSN）、`remote_xid`（远端事务号）、以及 `in_remote_transaction`（是否正在重放一个远端事务）。当协议启用流式大事务（`streaming = 'parallel'` 或 `'on'`）时，还有 stream 相关的状态：`streamed_txns`（正在流式接收的远端事务的列表，每个带 xid 与 `first_streamed_change_lsn` 等）以及「stream 段」相关记录，供 `apply_handle_stream_start`/`stream_stop`/`stream_commit`/`stream_abort` 维护。普通（非流式）事务的变更在提交前全部缓存在发布端的 ReorderBuffer，到了订阅端是按序到达的一整个事务的消息流。

### `ApplyExecutionData`：一次行应用的执行状态

为了执行一行变更，`worker.c` 需要「像执行器一样」建立一次微型的执行环境：`ApplyExecutionData` 里持有 `EState`（意图是仅用于简单插入的运行时状态）、要写的本地关系（`target_relation`）、结果关系信息（`ResultRelInfo`）、以及槽位映射等。它由 `apply_handle_insert/update/delete` 共同创建与使用，配合 `ExecSimpleRelationInsert`/`ExecSimpleRelationUpdate`/`ExecSimpleRelationDelete`（`execReplication.c`）完成一次写入。由于这些行操作发生在 `ExecSimpleRelation*` 的简化路径上（不经过完整的 ModifyTable 节点），它同样会处理索引维护、约束检查、触发器等，但并不建立完整的查询计划。

### 发布端的 `pg_publication` / `pg_publication_rel` / `pg_subscription_rel`

订阅端还要维护「每张表同步到哪一步」的状态，存在 `pg_subscription_rel` 目录里：一行对应订阅与一张表的组合，字段包括 `srsubid`、`srrelid`，以及 `srsubstate`（状态机：`i` initializing 初始数据同步中、`d` data copy、`f` finished 已完成、`s` synchronized 同步中、`r` ready 可正常应用增量）、`srsublsn`（这张表同步到哪）。tablesync worker 正是靠它记录初始拷贝进度，apply worker 在应用某表的增量前也会看它是否已 ready（未 ready 的表会触发或等待 tablesync）。地方在 `pg_subscription_rel.h`，由 `subscriptioncmds.c` 与 `tablesync.c` 读写。

### `origin` 进度与 `pg_replication_origin_status`

应用端的续传位置存在 origin 体系中：该订阅有一个 origin（名字来自 `pg_replication_origin`），其进度（`remote_lsn`、`local_lsn`）可以通过 `pg_replication_origin_status` 查看。它记录了「我已经应用到发布端哪个 LSN」——重启后 worker 从 `replorigin_by_name`/`replorigin_session_setup` 拿到的 `origin_startpos` 就是它。这个进度的存储与崩溃一致性由 origin 子系统负责（`origin.c`），本页只把它当作起点的来源与提交后需要推进的对象。

## 机制是什么



订阅端不需要 WAL 读取权：它以普通客户端身份连接发布端，用 libpqwalreceiver 走 `START_REPLICATION`，收到的是已经解码并序列化成协议消息的流（BEGIN/COMMIT/INSERT/UPDATE/DELETE/RELATION 等）。`worker.c` 负责把这些消息翻译成本地 SQL 执行——打开本地关系、按 relation map 建立发布端列与本地列的对应、设置会话用户、执行行操作并维护事务边界。launcher 进程不处理数据，它周期性扫描 `pg_subscription`，为每个启用的订阅保证一个 leader apply worker 存活，按需拉起 tablesync、sequencesync 与 parallel apply 子 worker。

本页只管订阅端的 worker 生命周期与消息到本地执行。不复述发布端的解码与快照构建（i04 与 i07），不描述表的初始数据拷贝流程细节（i08），也不负责 origin 进度状态的存储机制（i09）——这里只是作为调用方使用 `replorigin_session_setup` 与 `replorigin_xact_state`。物理流复制协议本身（i01）与此无关。

从架构上看，订阅端可以看作「一个永远在线的客户端 + 一个把变更写回本地表的执行器」。`launcher` 是监督者，确保每个启用的订阅都有 leader apply worker 在跑；leader apply worker 负责与发布端的连接、接收与分派；当需要做表的初始拷贝、序列同步或大事务并行时，它会请求拉起其它类型的 worker。应用的核心是「协议消息 → 本地操作」的翻译：`BEGIN`/`COMMIT` 定义本地事务边界，行消息定义了对某表某行的操作，`RELATION` 维护远端到本地的列映射。整个过程的关键约束是：**本地应用必须与发布端的事务保持一致的顺序和边界**，并且进度（origin）必须与真正提交的位置同步 —— 否则断线重连后可能重复或跳过数据。

从架构上看，订阅端可以看作「一个永远在线的客户端 + 一个把变更写回本地表的执行器」。`launcher` 是监督者，确保每个启用的订阅都有 leader apply worker 在跑；leader apply worker 负责与发布端的连接、接收与分派；当需要做表的初始拷贝、序列同步或大事务并行时，它会请求拉起其它类型的 worker。应用的核心是「协议消息 → 本地操作」的翻译：`BEGIN`/`COMMIT` 定义本地事务边界，行消息定义了对某表某行的操作，`RELATION` 维护远端到本地的列映射。整个过程的关键约束是：**本地应用必须与发布端的事务保持一致的顺序和边界**，并且进度（origin）必须与真正提交的位置同步 —— 否则断线重连后可能重复或跳过数据。

而且，这个「客户端」获得的是**已经解码好的结果**：解析 WAL、按事务累积、构造一致的 catalog 快照、把行变更编码成协议消息，这些工作都在发布端完成。订阅端拿到的是一系列自描述的消息（RELATION 告诉它每张表的列与类型，行消息告诉它每一列的值），它据此在本地表上执行等价的行操作。于是逻辑复制的两端可以有不同版本、部分不同的表结构（通过列子集与类型映射），甚至一段时间内表不同步 —— 这些都要靠协议与冲突处理来应对。

## 怎么实现的



1. `logicalrep_worker_launch` 在 `LogicalRepWorkerLock` 保护下取一个 `LogicalRepCtx->workers[]` 空槽，登记 `type`/`dbid`/`subid`/`relid`/`generation` 等字段，构造 `BackgroundWorker` 描述（`ApplyWorkerMain`、`TableSyncWorkerMain`、`ParallelApplyWorkerMain`、`SequenceSyncWorkerMain` 之一）并 `RegisterDynamicBackgroundWorker`；启动失败要按 `generation` 校验后清理槽位，成功则等待 worker attach。
2. 请求类型决定受限资源：tablesync/sequencesync 受 `max_sync_workers_per_subscription` 限制，parallel apply 受 `max_parallel_apply_workers_per_subscription` 限制，全部 worker 受 `max_logical_replication_workers` 限制；额度不足时 tablesync 请求静默返回 false，完全无空槽才告警。
3. `ApplyLauncherMain` 每轮在临时内存上下文中取订阅列表，跳过未启用订阅，已运行者跳过；未运行且距上次启动已超过 `wal_retrieve_retry_interval` 才重新拉起，避免故障订阅被无限快速重启。若订阅开启 `retain_dead_tuples`，先建立/维护冲突检测槽位并计算要保护的 `oldest_nonremovable_xid` 下限。
4. `ApplyWorkerMain` 先走 `SetupApplyOrSyncWorker` 完成 attach、信号设置与 libpqwalreceiver 加载，再进 `run_apply_worker`：连接发布端、`replorigin_by_name`/`replorigin_create` 取得 origin、`replorigin_session_setup` 绑定会话 origin 并从 origin 进度得到 `origin_startpos`，然后设置流选项并进入 `start_apply`。
5. `LogicalRepApplyLoop` 读到一条消息后交给 `apply_dispatch`，后者按消息类型分派到对应 handler。`apply_handle_begin` 记录远端 xid 与 `final_lsn` 并置 `in_remote_transaction`；行消息逐条处理；`apply_handle_commit` 校验 `commit_lsn` 与 `remote_ctx.finish_lsn` 一致，提交本地事务并回送确认。
6. `apply_handle_insert` 在跳过模式或流式事务处理分支先行返回，否则 `logicalrep_read_insert` 解析远端元组、`logicalrep_rel_open` 加 `RowExclusiveLock` 打开本地关系，用 `should_apply_changes_for_rel` 过滤不发布的关系；随后按 `runasowner` 切换到表 owner 用户，建 `ApplyExecutionData`/`EState`、把远端元组装进 virtual slot 并填默认值，普通表直接 `ExecSimpleRelationInsert`，分区表则走 `apply_handle_tuple_routing` 找目标分区。
7. 每条行消息被 `begin_replication_step`/`end_replication_step` 包住以界定内部执行步；出错时 `start_apply` 的 PG_CATCH 先 `replorigin_xact_clear` 阻止 origin 进度被错误推进，再根据 `disableonerr` 走 `DisableSubscriptionAndExit` 或中止事务后重抛。

实现上的要点包括：协议的流式处理（`LogicalRepApplyLoop` 边读边解，`apply_dispatch` 按消息类型分派）以及对「进度」的谨慎维护。`origin` 会话进度（`replorigin_session_advance`）只在事务真正提交后推进（配合 `replorigin_xact_clear` 在出错时避免错误推进）；`begin_replication_step`/`end_replication_step` 给每条消息限定一个内部执行步，保证错误处理能定位到当前事务状态。关系映射被缓存并在收到 `RELATION` 消息时更新；`logicalrep_rel_open` 用 `RowExclusiveLock` 打开本地关系并构造 `LogicalRepRelMapEntry`。行应用会先确定会话用户：默认（`run_as_owner` 为真）切换到表 owner 执行，否则以订阅 owner 执行，然后再做 ACL 检查。`apply_handle_commit` 严格比较 `commit_lsn` 与 `finish_lsn`，不一致即视为协议违规 —— 因为一旦位置错乱，origin 进度与断点续传就不可信了。

实现上的要点包括：协议的流式处理（`LogicalRepApplyLoop` 边读边解，`apply_dispatch` 按消息类型分派）以及对「进度」的谨慎维护。`origin` 会话进度（`replorigin_session_advance`）只在事务真正提交后推进（配合 `replorigin_xact_clear` 在出错时避免错误推进）；`begin_replication_step`/`end_replication_step` 给每条消息限定一个内部执行步，保证错误处理能定位到当前事务状态。关系映射被缓存并在收到 `RELATION` 消息时更新；`logicalrep_rel_open` 用 `RowExclusiveLock` 打开本地关系并构造 `LogicalRepRelMapEntry`。行应用会先确定会话用户：默认（`run_as_owner` 为真）切换到表 owner 执行，否则以订阅 owner 执行，然后再做 ACL 检查。`apply_handle_commit` 严格比较 `commit_lsn` 与 `finish_lsn`，不一致即视为协议违规 —— 因为一旦位置错乱，origin 进度与断点续传就不可信了。

还有一些工程细节值得记下。**列映射与默认值**：发布端发布的列可能是本地表列的子集，本地多出来的列在插入/更新时由默认值或 NULL 填充；相反，如果本地没有某个发布列，则忽略它。`LogicalRepRelMapEntry` 里存着列映射与「本地是生成列还是普通列」等信息，由 `logicalrep_rel_open` 在收到 RELATION 消息时建立。**关系的可更新性**：`logicalrep_rel_mark_updatable` 根据 replica identity 判定更新/删除能否在本地被正确执行（例如发布表没设合适 replica identity 时，UPDATE/DELETE 可能无法定位目标行）。**跳过模式**：当应用 worker 以 `skipping` 状态追赶时，它只推进位置而不真正执行变更（`apply_handle_insert` 开头就有「跳过模式先返回」的分支）。**并行应用**：parallel apply worker 在同一个订阅下与 leader 协作，按事务把变更交给工作进程执行，受 `max_parallel_apply_workers_per_subscription` 限制。

## 一次操作里数据怎么变


以「发布端向表 `t` 插入一行，订阅端应用」为例。

发布端的逻辑解码把这条 INSERT 编码成协议消息：先在需要时发 `RELATION`（描述表 `t` 的列与类型），然后 `BEGIN`（带最终 LSN），再 `INSERT`（带远端关系 OID 与这一行的列值），最后 `COMMIT`。订阅端的 `logicalrep` 客户端收到这些消息，`LogicalRepApplyLoop` 读出后交给 `apply_dispatch`。收到 `BEGIN` 时，`apply_handle_begin` 把远端事务 id、最终 LSN 记进 `remote_ctx`，并置 `in_remote_transaction`；此时本地事务尚未开始（或视实现由后续操作启动）。收到 `RELATION` 时 `apply_handle_relation` 按远端 OID 找到/更新本地缓存的关系映射（这里是第一次见到 `t`，于是打开本地关系并建缓存）。收到 `INSERT` 时 `apply_handle_insert` 解析这条消息里的远端元组：按 `LogicalRepRelMapEntry` 的列对应把发布端列映射到本地列（本地有而发布端没有的列要填默认值，发布列在本地没有则忽略等），然后在本地执行一次简单的行插入（`ExecSimpleRelationInsert`）：组装一个 virtual slot、填默认值、调用堆插入与索引维护，触发器/约束/权限照常生效。

收到 `COMMIT` 时，`apply_handle_commit` 检查消息里的 `commit_lsn` 与之前记录的 `remote_ctx.finish_lsn` 是否一致（不一致是协议违规，直接报错），然后提交本地事务，并把新的已应用位置更新到 origin 进度（`replorigin_session_advance`）并回送确认。发布端收到确认后可以推进它的槽的 `confirmed_flush`。

如果这一步执行出错（例如本地唯一约束冲突），`start_apply` 的 `PG_CATCH` 会先调用 `replorigin_xact_clear` 防止 origin 的进度被这个失败事务错误地推进，然后根据 `disable_on_error` 决定是禁用订阅并退出 worker，还是中止本地事务并把错误抛出。

### 如果事务里有更新与删除

`apply_handle_update` 的流程与插入相近但多两步：它先从消息里读出「远端旧值/新值」以及用于定位本地行的键列（由发布表的 replica identity 决定，可以是主键、唯一索引、或整行），然后按这些键在本地表里查找目标行（`SearchSysCache` 不适用 —— 它用索引扫描）。找到后检查本地行是否与远端旧值一致（一致性检查），再执行 `ExecSimpleRelationUpdate`。`apply_handle_delete` 类似，用键列定位本地行后调用 `ExecSimpleRelationDelete`。若找不到目标行（本地行不存在）或找到了但旧值不匹配，就属于「冲突」：按冲突处理设置决定报错/跳过/保留旧元组（`retain_dead_tuples`）。这些处理都受 `disable_on_error` 与冲突检测设置影响，并且出错时同样要先 `replorigin_xact_clear` 再中止。

## 边界与常见误解


- **误解：订阅端必须能读发布端的 WAL。** 不需要。订阅端是一个普通的客户端，走的是逻辑复制协议（`START_REPLICATION` 的逻辑模式），收到的是发布端解码后的协议消息。
- **误解：订阅端收到的是 SQL 语句文本，直接执行。** 不是。收到的是协议消息（BEGIN、INSERT、UPDATE、DELETE、TRUNCATE、RELATION 等），由 `worker.c` 翻译成本地的行操作（组装元组、调用插入/更新/删除）。
- **误解：订阅可以绕过目标表的权限。** 默认情况下行应用是以目标表的 owner 身份执行的（`run_as_owner` 为真时改为订阅 owner），并且会做 ACL 检查；这是一个有意的设计，防止普通订阅用户借复制越权。
- **误解：launcher 也应用数据。** 不。launcher 只负责监督：周期扫描订阅、按需拉起 worker、并做退避节流；实际的数据应用在 apply worker。
- **误解：出错后订阅总能自动跳过继续。** 取决于设置：`disable_on_error` 时出错会禁用订阅并退出 worker；否则中止当前事务并重抛。
- **边界**：本页讲订阅端的 worker 生命周期与消息到本地执行。发布端的解码与快照（i04/i07）、初始表拷贝（i08）、origin 进度状态的存储（i09）、物理复制协议（i01）都不在本页。

## 关键取舍


- **源码事实：**leader apply worker 的连接 `application_name` 用订阅名，tablesync 用同步槽位名，以便发布端区分二者（同步复制、槽位命名都依赖这一点）。放弃统一命名换来可分辨的会话身份。
- **源码事实：**launcher 对同一订阅的 apply worker 重启用 `wal_retrieve_retry_interval` 节流，避免错误订阅把 worker 反复拉起。代价是配置变更后需要等待，除非有进程显式清除该订阅的 last-start 记录（`ApplyLauncherForgetWorkerStartTime` 的调用点如 `DisableSubscriptionAndExit`）。
- **源码事实：**行应用默认以表 owner 身份执行（除非 `run_as_owner` 为真），并对目标表做 `ACL_INSERT` 等权限检查；这使触发器/默认表达式以 owner 权限运行，同时也意味着订阅的普通用户不能借复制绕过目标表权限。
- **源码事实：**`apply_handle_commit` 会严格比对远端 commit LSN 与已记录的 `finish_lsn`，不一致直接报协议违规；宁可中断也不接受位置错乱的消息序列，因为错位会破坏 origin 进度与断点续传的可信度。

- **源码事实：**leader apply worker 的连接 `application_name` 用订阅名，tablesync 用同步槽位名。**架构推论：**发布端（及同步复制配置）据此区分二者；代价是命名规则要统一，否则会话身份会混淆。
- **源码事实：**launcher 对同一订阅的 apply worker 重启使用 `wal_retrieve_retry_interval` 节流。**架构推论：**避免一个坏订阅把 worker 反复拉起；代价是配置变更后可能要等一段时间才生效（除非显式清除该订阅的 last-start 记录，例如 `ApplyLauncherForgetWorkerStartTime`）。
- **源码事实：**行应用默认以表 owner 身份执行，并对目标表做 ACL 检查。**架构推论：**让触发器/默认表达式以 owner 权限运行，符合预期；同时订阅的普通用户不能借复制绕过目标表权限。代价是订阅 owner 需要是目标表的 owner，或使用 `run_as_owner` 时必须具备相应权限。
- **源码事实：**`apply_handle_commit` 严格比对远端 commit LSN 与已记录的 `finish_lsn`。**架构推论：**宁可中断也不接受位置错乱的消息序列，因为那会破坏 origin 进度与断点续传的可信度。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/replication/logical/worker.c` | `ApplyWorkerMain` | leader apply worker 入口：attach 槽位、初始化环境后进入应用主循环 |
| `src/backend/replication/logical/worker.c` | `apply_dispatch` | 按逻辑复制协议消息类型分派到各 handler 并保存/恢复当前命令上下文 |
| `src/backend/replication/logical/worker.c` | `apply_handle_insert` | 把一条远端 INSERT 消息解析为本地插入，含关系映射、权限切换与分区路由 |
| `src/backend/replication/logical/launcher.c` | `ApplyLauncherMain` | 周期扫描订阅，按节流策略保证每个订阅的 apply worker 存在 |
| `src/backend/replication/logical/launcher.c` | `logicalrep_worker_launch` | 分配 worker 共享槽位、注册动态后台 worker 并等待其 attach |

- `src/backend/replication/logical/worker.c`：`ApplyWorkerMain`、`LogicalRepApplyLoop`、`apply_dispatch`、`apply_handle_begin`、`apply_handle_insert`、`apply_handle_update`、`apply_handle_delete`、`apply_handle_commit`、`apply_handle_relation`、`start_apply`。
- `src/backend/replication/logical/launcher.c`：`ApplyLauncherMain`、`logicalrep_worker_launch`、`ApplyLauncherForgetWorkerStartTime`。
- `src/backend/replication/logical/relation.c`：`logicalrep_rel_open`、`logicalrep_rel_mark_updatable`、`should_apply_changes_for_rel`。
- `src/backend/replication/logical/tablesync.c`、`sequencesync.c`、`parallel.c`：其它 worker 类型（本页只提到，不展开）。
- `src/backend/replication/origin.c`：`replorigin_session_setup`、`replorigin_session_advance`、`replorigin_xact_clear`。

## 与主核 / AI 的关系


暂无直接对应。

逻辑复制是 PostgreSQL 把数据库当成「可组合的数据流」用的一个例子：发布端产出变更流，订阅端消费并应用，两端可以是不同的集簇、不同的表布局（通过列映射）。它展示了与物理复制相反的一套取舍 —— 不追求磁盘页面的逐字节一致，而是传递「逻辑上发生了什么」，从而允许部分复制、选择性列、跨版本/跨平台。对自研内核的启发是：若 WAL 记录了足够的逻辑信息（表、行标识、旧值/新值），就能在另一侧重放成 SQL 层的变更；但需要好好管理进度、冲突与权限。

## 参考

- [PostgreSQL 文档：逻辑复制](https://www.postgresql.org/docs/current/logical-replication.html) —— 支撑订阅端 worker 应用变更的整体模型。
- [PostgreSQL 官方源码：worker.c](https://github.com/postgres/postgres/blob/master/src/backend/replication/logical/worker.c) —— 支撑消息分派、行应用与冲突/错误处理。
- [PostgreSQL 官方源码：launcher.c](https://github.com/postgres/postgres/blob/master/src/backend/replication/logical/launcher.c) —— 支撑 apply worker 的启动、节流与额度限制。
