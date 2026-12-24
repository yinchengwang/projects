---
project: typesense
feature: raft-state-machine-snapshot
title: "Raft 状态机与快照恢复：写转发、捕集器游标、RocksDB Checkpoint 和安全重载"
page_type: feature
schema_version: 2
refs:
  - path: include/raft_server.h
    symbols: [ReplicationState, ReplicationClosure, OnDemandSnapshotClosure, SnapshotArg, is_read_caught_up, is_write_caught_up, refresh_nodes]
  - path: src/raft_server.cpp
    symbols: [write, on_apply, save_snapshot, on_snapshot_save, on_snapshot_load, refresh_catchup_status, do_dummy_write, shutdown]
  - path: include/store.h
    symbols: [create_check_point, reload, get_updates_since, get_latest_seq_number, batch_write, disableWAL]
  - path: src/http_server.cpp
    symbols: [HttpServer::process_request, is_write_request, needs_readiness_check]
  - path: src/batched_indexer.cpp
    symbols: [enqueue, persist_applying_index, serialize_state, load_state, clear_skip_indices]
  - path: src/typesense_server_utils.cpp
    symbols: [start_raft_server]
---

# Raft 状态机与快照恢复

## 先讲个场景

三个 Typesense 节点中，客户端可把商品导入与配置修改发到任意一个。某个副本落后几分钟后，管理员替换它的磁盘并重启，它需要取得比本地剩余日志更完整的库和 Raft 状态。另一个场景是请求只到达一台刚追上日志的副本，但捕集器里仍有未完成的文档操作。这里的“追上”“写响应”“快照存在”并非同义词。

真实代码用 braft 管理复制，用 `ReplicationState` 接受状态机回调，本地 RocksDB 存集合等业务字节，`BatchedIndexer` 是状态机交给工作线程的另一种输入。本页沿着三类数据的生成和恢复来读：哪些由日志负责，哪些由后台批索引负责，哪些映射到同一快照里。各节点能否运行、是否复制到磁盘以及是否快速可用还需要明确边界。图的序列只画局部主路径，不表示原以为“收到 HTTP 就会直接改库”的理想流程。

## 一句话职责

`ReplicationState` 把普通主写变成 braft 日志任务，在每个副本的 `on_apply` 把已提交请求交给捕集器；补齐状态并为追赶、运维快照提供带捕集状态的 RocksDB checkpoint。`on_snapshot_load` 先拒绝业务读写，再通过 `Store::reload` 和设备集合加载把新快照引入运行中的副本。

## 机制是什么

### 分成三层：业务入口、Raft 节点、捕集与存储

<figure class="wiki-viz" data-viz="typesense-f25-raft-layers" data-kind="arch-layers" data-title="HTTP 代理写、braft 日志与本地捕集器及 RocksDB 的职责"></figure>

启动进程先设置 `Store`、捕集器和 HTTP 服务，再创建 `ReplicationState`。在 `typesense_server_utils.cpp` 的启动分支里给复制后台分配线程，`start_raft_server` 建立对等 RPC 服务、初始化 `braft::Node`，周期性刷新成员与追赶状态。同一个默认操作组由 braft 的节点、日志、元数据与快照目录管理。API 的 HTTP 服务和对等 service 各有监听，HTTP 收到写后并不是自己变成另一个完全独立数据库；它先经过持有复制角色的对象。

如果处理它的节点不是 leader，`ReplicationState::write` 调 `write_to_leader`。它按节点的 leader_id 生成 URL，转发原方法和路径，响应异步或同步发回。POST 中 `import` 前缀有异步代理特例，先处理正在传输的流，再处理回传。其他方法也有指定分支：POST、PUT、DELETE、PATCH 各自转发，不支持的方法返回错误。代理路径发生的失败处理后发回原响应，不应冒称本副本已经提交原始文档。此处的复制入口没有把 HTTP 请求变成各节点互不协调的本地写。

### 主写首先提交成日志，再由每个本地状态机重放

<figure class="wiki-viz" data-viz="typesense-f25-raft-sequence" data-kind="sequence-diagram" data-title="从主节点任务提交到各副本捕集器与响应的局部时序"></figure>

`ReplicationState::write` 先检查正在关闭与写入所需磁盘空间。后者通过 `has_enough_space` 缓存文件系统统计。通过后锁住节点并查询本角色。主节点把 `request.to_json()` 写入 builder，组装一个 `braft::Task`：data 指向当前 builder 的 buffer、done 是带本次请求和响应的 `ReplicationClosure`，expected_term 从当前 leader term 来。`node->apply(task)` 将写入交给框架，随后增加 pending_writes；`ReplicationClosure::Run` 只管理自身释放，该文件里并未自动向客户端发出响应。因此，Callback 执行本身不是业务成功的证明。

`on_apply` 由另一线程遍历日志项，与 HTTP 调用交错。对于本节点有 done 的项，从 Closure 取原请求；没有原请求时则是副本从 `iter.data` 反序列化。它把 `iter.index()` 标在请求的 log_index 上，然后 **enqueue** 到 `BatchedIndexer`，不是逐字段直接写 CollectionManager。本地拥有的任务另有 pending_writes 减计数。这样，快速收下日志项与较慢的批索引处理分离。即使共识已接受请求，文档写入和回复仍要经过后续流程。

### 一次快照取样的是几个不同阶段

<figure class="wiki-viz" data-viz="typesense-f25-snapshot-transition" data-kind="state-diff" data-title="保存时捕集器状态、Checkpoint 与异步交付；装载时阻断读写和重载"></figure>

`start` 先解析节点配置，把 `node_options.fsm` 指向当前 `ReplicationState`，由本地 `raft_dir` 拼接 `log`、`meta`、`snapshot` 三种 URI。初始化的节点若没有旧快照会通过 `Store.reload(true, "")` 清理库目录后新建集合；已有快照时依赖框架回调加载。它不只是业务数据目录，还由 braft 管理描述快照覆盖哪些日志位置的元数据以及配置。

`on_snapshot_save` 在 `pause_mutex` 的独占锁中调用 `serialize_state`，把捕集器的排队数、请求映射、每请求的开始时间、当前块号、进度、是否完整、原始请求和 `prev_req_body` 等写为 JSON，插进 `BATCHED_INDEXER_STATE_KEY`；它主动 `clear_skip_indices`。随后通过 Store 调 RocksDB `create_check_point` 得独立目录，释放暂停锁。写入该 JSON 与取得 checkpoint 在同一暂停阶段，但这里不是所有后续 IO 都停止或均已刷到物理设备。捕集器字段有传输状态与部分输入，保存的是当前应用记录，不含所有终端连接和上层模型状态。

实际 `db_snapshot` 路径是 writer 给的位置加名称。创建成功的 `Checkpoint` 仅要保护文件共享，外层变量还被延迟到后台处理；错误把 done status 置非 OK。代码另在独立 bthread 执行 `save_snapshot` 加入快照文件并触发 done，随后处理外置系统 snapshot 复制。旧的 `ext_snapshot_path` 在一次保存中被取出并清空；外部导出把系统 snapshot 和 meta 目录拷到所给路径下的 state，完成后 notify 主动请求的处理方。主动快照闭包等待这个完成信号，根据状态返回，并非入队就创建了可直接使用的归档。真正关注备份的人不应只验证 `db_snapshot` 文件夹存在。

### 加载先挡住可读资格，再替换 DB 与内存集合

快照装载由 Raft 调 `on_snapshot_load`。它检查非领导身份，立刻设置 read_caught_up 和 write_caught_up 为 false；`Store::reload(true, snapshot_path)` 使用独占锁删除当前内存 DB 句柄，清除本地 state 目录，再复制新快照 DB 文件，`init_db` 打开新的环境。这里的 Store 不是删掉所有 CollectionManager 的对象，主要经随后 `init_db` 调 `CollectionManager.load` 来重建集合。如果复制或打开失败，各层错误不一定能把所有新状态滑回旧版本，必须让恢复失败可见，而不能只对所有业务返回成功。本段没有提供一个把任意命名目录作为官方校验快照导入的钩子，也不以存在的一半文件作为恢复成功。

`refresh_catchup_status` 先看节点是否有 leader 和可用的 apply index，再查 Raft 应用进度与捕集器 queued_writes。它由 `on_start_following` 和启动轮询调用。超过读或写阈值时对应标志为 false，重新检查后才可能恢复。HTTP 准入还取决于路由：读路径若 `read_caught_up` 为 false 返回 503；写经过识别后若 `write_caught_up` 为 false 也可 503。health、metrics、operations 等管理入口不在这一统一检查内，但其鉴权等条件仍各自存在。

### 为什么既有 Checkpoint 又有捕集器状态

`BatchedIndexer::enqueue` 用请求开始时间作与会话相关的标识，将请求内容和响应句柄放到对应记录与持久块中，后续工作线程再按集合散列选择队列。映射中还有分段进度、部分输入、排队量等状态。快照时同时写入这些控制结构，恢复不只是拿到某条已知新文档。工作线程可看到 `skip_index` 或调用 `populate_skip_index`，跳过导致过崩溃的已应用项；但跳过本身不说明该业务已经完整成功。

`persist_applying_index` 可在正常状态下把当前 write_log_index 写进 meta_store。这是给进程崩溃后的恢复提供当前记录，与每个写入点的持久提交不是同一机制。快照保存时 `serialize_state` 与 `clear_skip_indices` 在锁下处理，`load_state` 会重新建立请求记录，给已完整请求排队并保留排序。恢复后仍可能还有排队和待回发的请求；持久日志与快照一起推进，不会自动撤销已提交的记录。

### 读写的两个追赶上界不等于端到端一致性

<figure class="wiki-viz" data-viz="typesense-f25-snapshot-gates" data-kind="flow-chart" data-title="read/write catch-up 门、HTTP 路由排除与主动快照各在什么位置"></figure>

`node_options.catchup_margin` 取配置的 healthy read lag，但 HTTP 资格不是只比一个总数。`refresh_catchup_status` 用 `last_index - applying_index`，在 applying_index 为零时用 known_applied_index，并另外查捕集器队列积压。read 和 write 分支分别使用各自阈值，超过后可能返回 503。因此“节点能连”与“本地队列健康”各有贡献，捕集器计数也不会修正日志差距。

这是该程序对节点就绪的本地近似条件，不是对每个副本线性化读的证明。`ReplicationState::read` 在代码中注明未实现；具体普通读怎么访问由业务入口决定。图上两个 catch-up 标志变化，不意味着依赖它的应用都已完成更新。磁盘、后台加载和外部嵌入系统还有各自结果。即使快照已保存成功，其在导出转交、换盘和恢复索引时也需要按各自的动作验证。

## 数据结构长什么样

### 复制对象与日志任务

`ReplicationState` 持有 `node`、`leader_term`、`store`、`batched_indexer`、HTTP 服务、消息派发器与配置，另有读写状态和加载参数。`node_mutex` 保护节点指针等需配合的操作；`mcv`、`cv` 与 `ready` 用于导出完成通知，不负责串行化所有索引工作。`pending_writes` 为本节点任务记账，在发任务和状态机处理可回应的入口调整。关机先置 shutting_down，等这个计数归零后才关 Raft node，避免新请求进入要拆的组件；计数不代表所有后台索引文本都已持久化。

`braft::Task` 共带数据 buffer、请求/响应回调和 expected_term，复制、确认与重试等由框架完成。此文件中的 `ReplicationClosure::Run` 只释放自身。`on_apply` 取回请求后转交捕集器，是否返回响应由后续流程决定。

`ReplicationState` 还保存 `shutdown` 与故障处理相关状态：`shutting_down` 是关闭；`leader_term` 随主资格回调变化，读写资格则主要由追赶函数设置。`cached_disk_stat` 记录容量估计和最近检查时间，跟当前 Raft 日志以及业务数据的实际大小区分。`OnDemandSnapshotClosure` 有请求、响应、状态机和完成回调：它等待显式通知 `notify` 后才发最终 JSON，而不能把普通后台 bthread 得到 CPU 当作快照已写完。`RefreshNodesClosure` 记录成员变更回调的状态，与发送日志、改本地业务数据的请求不共用完成条件。

`SnapshotArg` 把临时 writer、目的路径、完成回调和业务目录放在一个由后台接管的参数对象里。`save_snapshot` 先按 writer 的路径枚举 Checkpoint 文件并 `add_file`，然后才触发 done；外置导出则等待临时目录交给框架后，再复制 snapshot 和 meta 两类目录到目标 state 下，并发出条件变量通知。HTTP 完成回调同时依赖文件交付结果和这个显式等待，不只是看到目标目录出现就返回。

### 业务库、Raft 文件与前缀范围

快照中有名为 `db_snapshot` 的 RocksDB Checkpoint 子目录，Raft 内部的 `log`、`meta`、`snapshot` 则在它自己的路径。`create_check_point` 调用 RocksDB 的 Checkpoint 创建器，生成独立路径，不是把当前库目录重命名给读者。Store 的 `reload(clear_state_dir, snapshot_path)` 接收此路径，独占 DB handle 的锁，先关当前 DB，再清目录、复制文件、重新打开。

捕集器的 `req_res_map` 保存请求、响应句柄和已经处理的分块序号。序列化时转成 JSON 对象，加载时重新构造 `req_res_t` 再建立映射；已完整请求按集合散列分到工作队列。`prev_req_body` 保留分块边界，避免恢复后丢掉上一块末尾。`skip_index` 也是恢复契约的一部分。拥有捕集状态不等于工作线程的所有内存索引已经持久化，恢复后的检索仍取决于批处理和日志推进。

## 怎么实现的

### 建立节点及选主相关分支

在 `start` 中先读并规范化 nodes 配置，重试无效配置时也查看退出标志。Raft 目录以 `local://` 前缀组织日志、元数据与快照；`filter_before_copy_remote` 启用，并禁用 CLI。`start_raft_server` 启动 braft 的 service 后，主循环每到第十次尝试重读成员配置；读取失败仅记录告警，下轮再试，不会用空列表清空集群。`refresh_nodes` 把新配置交框架并设置回调；它不保证下一次写都到每个新成员。
`refresh_nodes` 有单节点无领导且只有一名 Peer 时单独 `reset_peers` 的例外，源码注释说明为容器 IP 或租约改变，但提醒可能放弃一致性保证；不能把这段当作多节点集群转换主或修复分裂的通用方法。开机的 `on_leader_start`/`on_leader_stop` 更新 leader_term 的存储值，`on_error` 记错误，`on_start_following`/`on_stop_following` 记上下文。它们有的只做状态记账或刷新，不等于在所有错误时都直接修复本地 DB。

`shutdown` 先等 in-flight 计数，然后锁住节点调用 shutdown、join，最终置空。新主写会因 shutting_down 被拒。`raft_server.Stop` 与 `Join` 再负责对等服务层；主写回调可能发生在其他线程，不能仅因 HTTP 关闭就假定没有其他工作。排障也需要看对等端端口。

### 备份捕获与追赶使用同一状态机的不同起点

`on_snapshot_save` 写出捕集器状态，清除 skip 标记后取得 Checkpoint。暂停锁和工作线程在读取记录前共享该锁，Raft 状态机回调的串行性也约束取样位置。成功获得 checkpoint 后，另一个 bthread 用 `add_file` 向 writer 交付 db 文件，完成 done，复制并通知外置系统 snapshot，最后发 dummy write。`do_dummy_write` 用主 HTTP 的 health 路径发请求，主未知时返回；它不保证产生新的业务记录。

快照减少需回放的旧日志，Raft 日志携带增量。装载把本地业务 Store 和内存集合切到指定快照，之后仍需后续日志和捕集器状态。Checkpoint 使用 RocksDB 创建方法，不作逐字节热机快照；外部复制和后端打开还要核对版本。`Store` 的 WAL 可按参数关闭，注释说明主写走 Raft 的 WAL，副本仍各有本地选项。要按实际 `disable_wal`、环境及日志路径看持久化，不能由 Raft 有日志推断本机所有临时磁盘故障都不会丢失待处理状态。

### 恢复后的待处理状态与可读性

工作线程在批索引中记录所处理日志号，若某次看到 skip_index 即记录信息并重填跳过集合。这类机制用于已观察到易使工作线程崩溃、需要继续的特定条目：通常重放是否成功也应看回调输出与真实集合，而不是把跳过数标成成功业务数。快照序列化存储的 complete/next_chunk 不是每组索引真正完成了多少次独立过滤重写，应用原请求后工作线程还要更新相应存储和响应，这会接着影响 read/write 健康量。因此 cold start 的 snapshot load、初始化集合、状态机与捕集器恢复可能是若干不同阶段的调用。一个 HTTP 层的 503 可能最早来自被关闭的 catch-up 标记；而 `on_snapshot_load` 内真正 Set 值只做了拒绝，要等检查到恢复条件才会解锁，不能把这处代码修成“加载完成就必然马上 ready”。

`do_snapshot` 经外置导出闭包复制系统快照和元数据到指定路径的 state，完成后以 JSON 回报任务。它是导出动作，与内置追赶快照的分支不同，不能据此声称任何文件格式都跨版本兼容。管理员要确认权限、目标存储、覆盖的日志位置、部署版本和还原步骤；有任务队列或关闭了 HTTP，也不能作为全系统一致性的证据。

## 一次操作里数据怎么变

**一个文档新增正常到达。** 请求和响应先进入主节点，复制入口把它编成日志任务。副本的 `on_apply` 带上 log_index 把请求 enqueue，捕集器暂存输入，等工作线程按业务路由写本地数据、回应并推进游标。主节点有该任务、日志被接受和业务可见也有不同时点。读取入口通过准入后仍可能读得更早状态，或启动后收到 503；排队和少量滞后在阈值内是允许的。

**替换落后副本。** 该节点的 Raft 日志可能从最后一个本地快照继续回放；而追不上或重启后被要求接受更新的 leader snapshot 时，`on_snapshot_load` 先将其业务 read/write flags 变为未就绪。旧业务 RocksDB 句柄被关闭，state_dir 被清后拷入新快照中的 db_snapshot 文件，重新打开，CollectionManager 从库中加载集合。Snapshot 内的捕集控制信息随后续恢复流程恢复到工作待办；那些已经从快照过时且还需要补的日志另行回放。就绪刷新看应用差距与队列；即使突然得到布尔 true，也要再查看要用的集合和索引是否正确。读者不应把此时读到的所有成功页面都想象成同一快照事务的标志。

**运维请求创建备份。** 导出方调用带目的目录的接口，后台把该路径交给保存回调。StateMachine 回调中先序列化捕集器、清 skip，再取得 Checkpoint；后台把文件交给 braft，并复制外置的系统快照和元数据，最后完成信号让 HTTP 闭包回报成功或错误。目标文件与正在可读的业务挂载点分开；外部的 TLS、密钥或向量索引不自动包含在这份备份中。

**节点要关机或调度变更。** shutting_down 拒主节点新写，等待已发出的任务计数归零。成员更新和角色变化有各自路径；旧的成员配置不会撤销已提交的日志。启动时已有快照可由加载回调接管，没有快照则清空业务库后新建。一次成功启动不能说明所有宿主机与快照路径都可互换。

## 关键取舍

- **Raft 负责复制、业务库负责执行。** 状态机让各副本按框架的应用顺序接收请求，广播与本地工作分开。代价是短期状态有多个刻度：Raft 应用、捕集器队列、本地写入与响应、对外读资格。因此并不承诺“任何副本收到写入立即查到”。本地读写锁也用于保护独立对象，不由复制单锁代替。
- **用 RocksDB Checkpoint 加捕集器快照减少追赶所需日志。** Checkpoint 使用独立文件，保存时先记后续所需的队列信息，并清掉旧的跳过索引。代价是回调与后台文件检查必须协同；装载会清掉现有库文件，失败后这个函数本身不提供回滚。应用恢复演练与持续备份，不把改名目录当作恢复。
- **用缓存空间检查、追赶上界和定时维护保护健康。** 它们能在一定滞后时抑制请求或恢复标志。代价是资源估算有窗口，读、写健康受队列积压和 Raft 偏移影响；待办溢出、成员变化或坏日志要另作治理。外部要搭配重试幂等和拓扑控制。

## 边界与常见误解

- **“主节点收到写入就写入了一个节点本地的 RocksDB；从节点各自算一遍但互不协调。”** 正常主写先到一个复制入口，在 `on_apply` 交给每个节点的捕集器，braft 决定应用；非主通常转发到主。RocksDB、braft 的日志与快照存储不在一组文件中，不能以同一个数据目录替代复制。
- **“快照就是复制 data_dir，恢复只要换好文件重启；reload 失败也代表前一个库还在。”** 本页处理的是保存在 Raft snapshot 中的指定 Checkpoint 与捕集状态，恢复有清本地目录和重新打开步骤。失败分支不会表述成可以继续用已关闭的句柄，也不能自动保证旧内容已无损复原。备份保留哪些部件、位置和 WAL 要按完整恢复路径取证。
- **“追上进度就保证读到最新写入；on_apply 完成就把每条文档都索引完了。”** catch-up 是有阈值的本地近似，读取还要通过业务路由条件；`on_apply` 交给捕集器，不直接更新每条索引。捕集器另有 pending、持久化、回复与失败处理。健康响应或某条回调完成都不能证明所有检索可用或已持久化。
- **“手动快照成功就是所有外部服务一致；关闭节点只是关 HTTP 端口。”** 代码组织的是本进程及复制的业务状态，不包含派生数据与外部模型；完成回调按实际结果回报，保存与交付有异步阶段。shutdown 会先等在途计数并撤 Raft node，还有对等服务停止，健康标志和半成品要分别处理。

## 源码落点

- `include/raft_server.h`：`ReplicationState`、`ReplicationClosure`、可读/写健康接口，以及快照参数和节点生命周期回调的内部类型。
- `src/raft_server.cpp`：`start`、`write`、`write_to_leader`、`on_apply`、`save_snapshot`、`on_snapshot_save`、`on_snapshot_load`、`refresh_catchup_status`、`do_dummy_write` 与 `shutdown`。
- `src/http_server.cpp` 的 `HttpServer::process_request` / `is_write_request`：读写分类与 503 门，以及流式代理的回传；`src/typesense_server_utils.cpp` 的 `start_raft_server` 接起 Raft 后台。
- `include/store.h` 的 `reload`、`create_check_point`、Store 的 WAL 参数；`src/batched_indexer.cpp` 的 `enqueue`、`persist_applying_index`、`serialize_state`、`load_state`、`clear_skip_indices`。

## 参考

- [Typesense Raft 状态机与同步写入入口](https://github.com/typesense/typesense/blob/main/src/raft_server.cpp)：复制入口、应用、保存、加载与健康检查。
- [Typesense Store 接口与 RocksDB 包装](https://github.com/typesense/typesense/blob/main/include/store.h)：Checkpoint、重新打开和本地持久化选项。
- [Typesense HTTP 请求与就绪过滤](https://github.com/typesense/typesense/blob/main/src/http_server.cpp)：读写归类、异常和流式响应。
- [Typesense 批索引器恢复记录](https://github.com/typesense/typesense/blob/main/src/batched_indexer.cpp)：捕集器输入、游标和快照序列化。

## 与主核 / AI 的关系

AI 系统的资料库、向量索引和生成回复很可能准备在不同地方，而用户看到的是一个回答。复制日志保的是已达成的写顺序，RAG 的召回仍受候选集、嵌入版本、清理快照和模型输入缓存影响。要在多副本恢复后验证回答，不应只检查日志号，还要重查同一不可删除文档、查看能力与搜索结果，并区分删旧库和构建新版本。此类应用中的保管和回滚任务应设计可重复的恢复步骤与显式状态，不把“快照接口返回 success”当作模型答案一定可以重现；如需防旧数据在检索时复活，应另行控制记录保留时间、删除传播与发布版本。
