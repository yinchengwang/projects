---
project: manticoresearch
feature: replication-cluster
title: 集群复制与事务序号
page_type: feature
schema_version: 1
refs:
  - path: src/replication/wsrep_cxx.h
    symbols: [ViewStatus_e, UUID_t, WRONG_SEQNO, GlobalTid_t, MemberInfo_t]
  - path: src/searchdreplication.h
    symbols: [RplBootstrap_e, ClusterCreate, ClusterJoin, HandleCmdReplicate, ReplicateBulkImportChunk, WaitClusterReady, ValidateClusterStatement]
  - path: src/replication/replicate_index.h
    symbols: [ReplicateIndexToNodes, ReplicateDistIndexToNodes]
  - path: src/replication/cluster_binlog.h
    symbols: [ClusterBinlog_i]
  - path: src/replication/grastate.h
    symbols: [NewClusterForce, CheckClusterNew]
  - path: src/replication/wsrep_v31.cpp
    symbols: [wsrep]
---
## 一句话职责

Manticore 的复制不是自研共识协议，而是接在 wsrep（Galera）之上；本页讲它如何把一次写操作表达成带全局序号的事务、如何判断该走增量同步还是全量 SST，以及一个节点为什么会被拒绝直接启动。

## 机制是什么

**事务的全局标识是一个「集群 UUID + 序号」二元组。** `Wsrep::GlobalTid_t` 只有两个字段：`UUID_t m_tUuid`（`std::array<BYTE,16>`）与 `int64_t m_iSeqNo`（初值 `WRONG_SEQNO = -1`）。`GlobalTid_t` 的两个比较运算符在 `Wsrep` 命名空间外定义，注释解释「comparing moved out from Wsrep namespace」——**因为它要在各种容器里当键用，必须在不引入整个命名空间的前提下可比**。配套有四个转换函数 `Uuid2Str`/`Str2Uuid`/`Gtid2Str`/`Str2Gtid`，注释写「these guys tested in gtests_wsrep.cpp」。

**视图状态是三种，而不是「主/从」两态。** `ViewStatus_e` 的取值是 `PRIMARY`（注释「have quorum」）、`NON_PRIMARY`（注释「haven't quorum」）、`DISCONNECTED`。**「有法定人数但可能不是主」与「连不上」是两件不同的事**，前者还能提供服务（只读），后者不能。`ViewInfo_t` 把一整次视图变更打包：`m_tStateId`（`GlobalTid_t`）、`m_ViewSeqNo`、`m_eStatus`、`m_bGap`（是否有空洞）、`m_iIdx`（自己是第几个成员）、`m_iNMembers`、`m_iProto`（协议版本）、`m_tMemInfo`（本节点信息）。

**成员信息是定长的。** `MemberInfo_t` 里 `char m_sName[32]` 与 `char m_sIncoming[256]` 都是固定数组，不是 `std::string`。**因为这份结构要跨节点按二进制传**，wsrep 的视图回调给的就是裸内存。

**写入路径的核心抽象是 `Writeset_i`，一组七个动作。** `LastSeqno()`、`LastOk()`、`AppendKeys( dBufKeys, bSharedKeys )`、`AppendData( dData )`、`Replicate()`、`PreCommit()`、`AbortPreCommit()`、`InterimCommit()`、`PostCommit()`。**「键」与「数据」分开追加**是关键：键用于冲突检测（`bSharedKeys` 说明同一批键可能被多个 writeset 共享），数据是 op 的负载。这套接口几乎逐字对应 wsrep 的 write-set 语义。

**四个接口共同构成一个 provider 的抽象。** `Cluster_i` 负责集群级事件（`ChangeView`、`SetSynced`、`DonateSST`、`OnRecvStarted`/`OnRecvFinished`、`OnSeqnoCommited`）；`Receiver_i` 负责应用（`ApplyWriteset`、`ApplyUnordered`、`Commit`）；`Applier_i` 是应用的两步钩子；`Provider_i` 把这一切组装起来（`Connect`、`StartListen`、`MakeWriteSet`、`GetApplier`、`GetCluster`、`SstReceived`、`SstSent`、`OptionsSet`、`EnumStatsVars`）。**`Provider_i::EnumFindStatsVar` 与 `EnumStatsVars` 让「集群内部统计」可以按名字查**——`WaitClusterCommit` 就是靠它查 `last_committed`。

**SST 的进度是五段式且双向可见。** `SstStage_e` 的取值 `WAIT_NODES`、`CALC_SHA1`、`RESERVE_FILES`、`SEND_FILES`、`ACTIVATE_TABLE`。`SstProgress_i` 分角色（`Role_e::DONOR`/`JOINER`/`NONE`），并在同一接口里同时提供「捐献方视角」（`StageBegin`、`AddComplete`、`UpdateTotal`、`SetTable`）与「接收方视角」（`UpdateFromRemote`、`StartLocalStage`、`FinishLocalStage`、`SetDonor4Joiner`）。**两视角合一意味着「进度」这件事实在两端是同一份数据，只是推进者不同。**

**全量传输与增量传输的分界靠一个序号。** `searchdreplication.cpp` 里 `SetFilesSeqNo` 的注释把规则写得极清楚：「an applied command whose replay needs table files: a node that missed it can not catch up by IST」。`ResetClusterFilesSeqNo` 的注释补上另一半：「a node that could not apply a command needing table files: 0 differs from the cluster value, so the node joins by SST next time; commands applied later do not change it while this object lives, only a received SST sets the donor value」。**即：有些命令的重放需要表文件，错过这类命令的节点无法靠增量追平，必须走全量。而「哪些命令需要表文件」被记录成一个序号，任何后续命令都不会刷新它。**

**Galera 的启动保护被显式处理。** `grastate.cpp` 里 `CheckClusterNew( sPath )` 读 `grastate.dat` 找 `safe_to_bootstrap` 键，三种情况放行：文件不存在、键不存在、键值为 1；否则报错「can not start cluster without 'safe_to_bootstrap: 1' at the '%s/grastate.dat', got '%d', use '--new-cluster-force' to bootstrap this node and bypassing cluster restart protection」。`NewClusterForce( sPath )` 则用 `.new` / `.old` 双文件 + `CSphWriter` 重写整个文件来实现「把 safe_to_bootstrap 置 1」——**这是对 Galera 私有文件格式的文本级修补，不是通过 API。**

## 怎么实现的

**第一步，两条命令创建与加入集群。** `ClusterCreate( sCluster, dNames, dValues )` 的执行序列是：拿 `Threads::ScopedCoroMutex_t tClusterLock { g_tClusterOpsLock }` → `TlsMsg::ResetErr()` → 检查 `g_bReplicationStarted` 否则报「can not create cluster '%s': %s」→ `ClusterDescFromSphinxqlStatement( ..., MAKE_E::CREATE )` → 权限检查（`IsAuthEnabled() && !CheckPerms( tDesc->m_sUser, AuthAction_e::REPLICATION, ... )`）→ `CleanClusterFiles( GetDatadirPath( tDesc->m_sPath ) )` 清掉上一个集群残留的 Galera 系统文件 → `MakeCluster( tDesc.value(), BOOTSTRAP_E::YES, PrepareMode_e::RUNTIME )` → `pCluster->Connect( BOOTSTRAP_E::YES )` → `AddAndStartCluster( pCluster )` → `pCluster->WaitReady()`。**`BOOTSTRAP_E::YES` 是「我是第一个节点」的显式标记，`ClusterJoin` 用的是 `BOOTSTRAP_E::NO`。**

**第二步，加入集群多了三步远端协商。** `ClusterJoin` 在 `MakeCluster` 之前先 `CheckRemotesVersions( tDesc.value(), sRemoteUser )` 与 `GetRemotesAuth( tDesc.value() )`——**先探清对方版本与认证方式，再用对方的用户名建本地描述**（`tDesc.value().m_sUser = sRemoteUser;`）。之后 `pCluster->m_bUserRequest = true;`、`pCluster->m_pSstProgress->Init( SstProgress_i::Role_e::JOINER );`、`Connect( BOOTSTRAP_E::NO )`、`AddAndStartCluster`，最后 `bool bOk = IsSyncedOrDonor( pCluster->WaitReady() );` 并把 `m_bUserRequest` 复位。**角色在连接前就初始化成 `JOINER`，说明进度追踪是从「我准备接收」那一刻开始的。**

**第三步，等待就绪有两个独立的等待面。** `WaitClusterReady( sCluster, iTimeoutS )` 只等**状态**：`WaitAny` / `WaitAnyForMs` 接受一个谓词 `i == ClusterState_e::SYNCED || i == ClusterState_e::DONOR`，返回 `szNodeState( eState )` 的字符串。`WaitClusterCommit( sCluster, iTxn, iTimeoutS )` 只等**序号**：它通过 `pProvider->EnumFindStatsVar` 找名字为 `last_committed` 的变量，取 `m_tValue.iVal64`，判 `iVal >= iTxn`，用 `WaitHeartBeat` / `WaitHeartBeatForMs` 轮询，返回 `{ iVal, "" }` 或 `{ iVal, "timeout" }`。**「状态就绪」与「我的事务被提交」是两件事，不能用一个等待代替另一个。**

**第四步，命令进入复制流只需要一行。** `HandleCmdReplicate( RtAccum_t& )` 的实现只是 `return HandleCmdReplicateImpl( tAcc, nullptr, nullptr, nullptr );`，另两个重载 `HandleCmdReplicateDelete`（带 `int& iDeletedCount`）与 `HandleCmdReplicateUpdate`（带 `CSphString& sWarning, int& iUpdated`）也只是把出参往前透传。**「累加器里已经有命令，就在这里交给复制层」——`RtAccum_t::m_dCmd` 是唯一的入口。**

**第五步，命令落地的分派在 `HandleCmdReplicated`。** 它先 `if ( tAcc.m_dCmd.IsEmpty() ) return TlsMsg::Err( "empty accumulator" );`；取第一条命令，判 `bCmdCluster`（长度恰为 1 且命令是 `CLUSTER_ALTER_ADD`/`CLUSTER_ALTER_DROP`/`CLUSTER_ALTER_UPDATE_USER`/`BULK_IMPORT_ATTACH` 之一）。集群类命令里，`CLUSTER_ALTER_ADD` 还要额外 `CheckIndexesExists( tCmd.m_sIndex )`，然后走 `CommitMonitor_c tCommit( tAcc ); return tCommit.CommitTOI();`；`AUTH_ADD`/`AUTH_DELETE` 走 `tCommit.Commit()`。**「有些命令要 TOI（全序隔离）、有些不需要」这条区分被编码在命令种类上。**

**第六步，`CommitMonitor_c` 是提交的三态开关。** 它有 `Commit()`（普通命令）、`CommitTOI()`（全序隔离）、`UpdateTOI()`（TOI 下的更新）三个动作，构造时有三种重载分别接「只给累加器」、「给警告与更新计数」、「再给删除计数」。**析构函数 `~CommitMonitor_c()` 承担了「没显式 Commit 就自动回滚」的职责**——这是 RAII 在事务语义上的典型用法。

**第七步，语句级校验有三个不同文案。** `ValidateClusterStatement( sIndexName, sIndexCluster, sStmtCluster, bHTTP )` 的逻辑：相同就放行；`sIndexCluster` 为空则报「table '%s' is not in any cluster, use just '%s'」；`!bHTTP` 时报「table '%s' is a part of cluster '%s', use '%s:%s'」（SphinxQL 的 `cluster:table` 语法）；HTTP 时报「table '%s' is a part of cluster '%s', use \"cluster\":\"%s\" and \"table\":\"%s\" properties」（JSON 的两个字段）。**错误的措辞按协议给出不同的修正建议**，这是很实在的可用性设计。

**第八步，SST 的两端各自记录同一份进度。** `ReplicateIndexToNodes( sCluster, sIndex, sUser, dDesc, pServedIndex, tProgress )` 是捐献方入口，`ReplicateDistIndexToNodes` 是分布式索引版本。内部 `ActivateIndexOnRemotes` 造一个 `ClusterIndexAddLocalRequest_t`（带 `m_sCluster`、`m_sIndex`、`m_eIndex`、`m_bSendFilesSuccess` 四个字段）发给每个节点，日志措辞按 `bSendOk` 分成「loading」与「rollback」两种——**`m_bSendFilesSuccess` 为假时远端做的是回滚而不是加载**。它还带一个「rolling lease」超时（`ReplicationSstQueryTimeout()`），日志里按 `%d.%03d sec` 打印。

**第九步，桶导入是复制的另一条通道。** `ReplicateBulkImportChunk( sCluster, sTable, uId, dFiles, tResult )` 的注释声明「cluster object is taken anew at every step, so a rejoin of this node does not wait for the delivery」——**每步重新取集群对象，这样节点重连不会被上一次投递卡住**。它用 `iRetryCount = ReplicationRetryCount() * 2`、`iRetryDelay = ReplicationRetryDelay() * 2` 做双倍重试预算。

**第十步，集群自己的 binlog 单独一份。** `ClusterBinlog_i` 的七个纯虚函数是 `Init`、`Close`、`OnClusterDelete`、`OnClusterLoad`、`InvalidateCluster`、`ClusterTnx`、`OnClusterSynced`。`ClusterBinlogData_c` 继承 `ClusterDesc_t` 并加一个 `Wsrep::GlobalTid_t m_tGtid`。**「集群元数据的变更」有独立于数据 binlog 的持久化路径**，因为集群成员变化必须在重启后仍能重建。

## 关键取舍

**源码事实：** `src/replication/wsrep_cxx.h` 里 `ViewStatus_e` 三值带注释（`PRIMARY`//have quorum、`NON_PRIMARY`//haven't quorum、`DISCONNECTED`）；`GlobalTid_t` 是 `UUID_t m_tUuid` + `int64_t m_iSeqNo { WRONG_SEQNO }`；`MemberInfo_t` 的 `m_sName` 是 `char[32]`、`m_sIncoming` 是 `char[256]`；`Writeset_i` 有 `LastSeqno`/`LastOk`/`AppendKeys`/`AppendData`/`Replicate`/`PreCommit`/`AbortPreCommit`/`InterimCommit`/`PostCommit` 九个方法；`Provider_i` 有 `EnumFindStatsVar` 与 `EnumStatsVars` 两个统计出口。`src/replication/cluster_sst_progress.h` 的 `SstStage_e` 五段、`Role_e` 三值。`src/searchdreplication.cpp` 的 `ValidateClusterStatement` 三处 `TlsMsg::Err` 措辞各不相同；`WaitClusterCommit` 用 `strcmp( tVar.m_szName, "last_committed" )` 找变量；`HandleCmdReplicate` 是 `return HandleCmdReplicateImpl( tAcc, nullptr, nullptr, nullptr );`。`src/replication/grastate.cpp` 的 `CheckClusterNew` 返回条件含「can start cluster without any safe_to_bootstrap flag」这条注释。

**架构推论：** 「不自研共识、直接接 wsrep」让 Manticore 省掉了一个分布式协议的全部复杂度，**代价是集群行为的关键语义由外部库定义，本仓只能观察到 `ViewStatus_e` 与 `last_committed` 这类出口**。所有关于「为什么这个节点不是 PRIMARY」的细节都要去读 Galera 的文档。

**架构推论：** 「`PRIMARY` / `NON_PRIMARY` / `DISCONNECTED` 三态」比「主/从」更贴近真实：有法定人数但不是主时仍可读，连不上时不可服务。**把这两种「不能写」区分开，让只读查询在多数派分家时仍可用。**

**架构推论：** 「`MemberInfo_t` 用定长 char 数组」是跨节点二进制传输的必然结果，**代价是名字超过 31 字节会被截断且没有任何检查**。这是一个被格式倒逼出来的限制。

**架构推论：** 「键与数据分开追加」是冲突检测的要求：键进冲突检测表，数据进 op 负载。**`bSharedKeys` 这个参数说明同一批键可能被多个 writeset 共享，即多个事务可能触及同一批行——这是冲突检测要处理的事。**

**架构推论：** 「`SetFilesSeqNo` / `ResetClusterFilesSeqNo` 这对函数」把「需要表文件的命令」这件事编码成一个单调推进的序号，**任何后续命令都不刷新它，只有收到 SST 才由捐献方设定**。这是「用序号表达能力缺口」的漂亮做法：不需要额外的状态机，一个整数就够了。

**架构推论：** 「`CommitMonitor_c` 的析构自动回滚」把「忘了提交」变成安全行为。**这类 RAII 事务守卫是 C++ 里表达原子性的标准手法**，比「每条路径都记得调 rollback」可靠得多。

**架构推论：** 「对 Galera 的 `grastate.dat` 做文本级修补」是接入外部系统的常见妥协：**没有 API 就只能改文件**。它用 `.new`/`.old` 双文件重写来降低「改一半崩了」的风险，但这本质上仍是「解析别人的私有格式」。

**而有一处主核明显更强：「复制状态可查询且与 SQL 视图合一」。** 主核的 `catalog/catalog.c` 与 `catalog_stats.c` 让表的定义、状态、统计在同一个 catalog 里，`query/exec.c` 的同一条 SQL 路径能查系统信息；Manticore 的集群状态必须经 `ReplicateClustersStatus( VectorLike& dStatus )` 这样的专用函数填充，**用户拿到的是一张拼接出来的状态表，与表的定义（`ServedDesc_t`）分处两个世界**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/replication/wsrep_cxx.h` | `GlobalTid_t` | 集群 UUID + 序号的事务标识 |
| `src/replication/wsrep_cxx.h` | `UUID_t` | 16 字节的集群 UUID |
| `src/replication/wsrep_cxx.h` | `WRONG_SEQNO` | -1，无效序号哨兵 |
| `src/replication/wsrep_cxx.h` | `ViewStatus_e` | PRIMARY / NON_PRIMARY / DISCONNECTED |
| `src/replication/wsrep_cxx.h` | `MemberInfo_t` | 定长成员信息 |
| `src/replication/wsrep_cxx.h` | `Writeset_i` | 九个动作的写集抽象 |
| `src/replication/wsrep_cxx.h` | `Provider_i` | 集群/接收/应用三者的组装 |
| `src/replication/wsrep_cxx.h` | `Cluster_i` | 集群级事件回调 |
| `src/searchdreplication.h` | `ClusterCreate` | 建集群（bootstrap） |
| `src/searchdreplication.h` | `ClusterJoin` | 加入已有集群 |
| `src/searchdreplication.h` | `HandleCmdReplicate` | 把累加器里的命令交给复制层 |
| `src/searchdreplication.h` | `ReplicateBulkImportChunk` | 批量导入的分块复制 |
| `src/searchdreplication.h` | `WaitClusterReady` | 等状态到 SYNCED/DONOR |
| `src/searchdreplication.h` | `ValidateClusterStatement` | 三套协议各自的报错措辞 |
| `src/searchdreplication.h` | `RplBootstrap_e` | OFF / ON / FORCED |
| `src/replication/replicate_index.h` | `ReplicateIndexToNodes` | 单表全量复制入口 |
| `src/replication/replicate_index.h` | `ReplicateDistIndexToNodes` | 分布式索引复制入口 |
| `src/replication/cluster_binlog.h` | `ClusterBinlog_i` | 集群元数据的独立日志 |
| `src/replication/grastate.h` | `CheckClusterNew` | 启动前的 safe_to_bootstrap 检查 |
| `src/replication/grastate.h` | `NewClusterForce` | 强制置 safe_to_bootstrap=1 |
| `src/replication/cluster_sst_progress.h` | `SstStage_e` | 五段式全量传输进度 |

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方文档：复制与集群](https://manual.manticoresearch.com/Server_settings/Setting_up_replication/Setting_up_a_cluster)
- [Galera Cluster 官方文档](https://galeracluster.com/library/documentation/)
- [wsrep API 规范](https://github.com/codership/wsrep-API)
- [Manticore 官方文档：恢复集群](https://manual.manticoresearch.com/Server_settings/Setting_up_replication/Restoring_a_cluster)

## 与主核 / AI 的关系

复制是分布式系统里最容易被低估的一块。Manticore 与主核（`engine/db/`）在**「复制归谁管」**这个问题上走了完全不同的路。

**其一，协议归属。** Manticore 把共识完全外包给 wsrep/Galera，本仓只做「把 op 变成 writeset」与「把 writeset 应用成 op」；主核的复制在 `engine/db/src/repl_*.c`（`repl_blob.c`、`repl_ft.c`、`repl_geo.c`、`repl_graph.c`、`repl_ts.c`、`repl_vec.c`）里按模态分别实现，`wal/wal.c` 提供底层记录。**前者是「薄接入」，后者是「按模态自持」**。

**其二，事务标识。** Manticore 用 `GlobalTid_t`（集群 UUID + 单调序号），序号由 wsrep 分配；主核用 `txn/txn.c` 的显式 xid 与 `wal/wal_group.c` 的组提交。**前者的序号是全局的，后者的 xid 是单机的**。

**其三，全量传输。** Manticore 有一套五段式 SST（`WAIT_NODES` → `CALC_SHA1` → `RESERVE_FILES` → `SEND_FILES` → `ACTIVATE_TABLE`），带双向进度与角色区分，且用「需要表文件的命令序号」精确判定「谁必须走全量」；主核的 `test/integration/test_checkpoint.c` 与 `db_ckpt.c` 做 checkpoint 复制，**没有「按命令能力判定同步方式」这一层**。

**其四，启动保护。** Manticore 显式检查 `grastate.dat` 里的 `safe_to_bootstrap`，并在缺失时给出「用 --new-cluster-force」的指引；主核的 `wal/recovery.c` + `db_recover.c` 按 LSN 重放，`test_recovery_xids.c` 对恢复边界做断言。**前者防的是「多个节点同时自认为第一个」，后者防的是「日志重放不一致」**。

**其五，元数据复制。** Manticore 有独立的 `ClusterBinlog_i` 记录集群成员变更（`OnClusterDelete`/`OnClusterLoad`/`ClusterTnx`/`OnClusterSynced`）；主核的 catalog 变更本身走 WAL，`catalog/catalog_write.c` 与 `catalog_load.c` 保证可重建。**前者把「集群元数据」与「数据」分成两条日志，后者用同一条**。

**而有一处主核明显更强：「复制与恢复的状态在同一处可查」。** 主核能把「这张表的定义、当前 LSN、上次 checkpoint、复制进度」放在同一个 catalog 语义下查询；Manticore 的集群状态要经 `ReplicateClustersStatus` 单独拼表，节点状态、SST 进度（`SstProgressStatus_t`）与表的 `ServedDesc_t` 分属三处，**没有一个「这张表在哪个集群、追到第几号、还差多少」的统一视图**。

**对 agent 工程的 5 条启示：**

1. **外部协议要薄接入，把语义映射做厚。** Manticore 把共识交给 wsrep，自己只做 writeset 的编解码；agent 接第三方服务时也该把「协议细节」与「业务语义」分层，别让业务逻辑长在协议回调里。
2. **「有 quorum 但不是主」值得单独建模。** 三态比两态更贴近现实，也让只读能力不被误伤。
3. **用序号表达能力缺口。** 「错过了需要文件的命令就记一个序号，之后必须走全量」比维护一个「节点是否落后」的布尔简单得多，也更准确。
4. **承诺与状态分开等待。** `WaitClusterReady` 等状态、`WaitClusterCommit` 等序号——agent 的「任务完成」也该区分「结构就绪」与「已持久化」。
5. **启动保护要有可执行的解法。** 报错里直接给出 `--new-cluster-force` 这个动作，比只报「不能启动」有用得多；agent 的阻塞错误同样该附带一条可执行的下一步。
