---
project: opensearch
feature: cluster-state-persistence-and-snapshot
title: 集群状态落盘与快照恢复
page_type: feature
schema_version: 1
refs:
  - path: server/src/main/java/org/opensearch/gateway/PersistedClusterStateService.java
    symbols: [PersistedClusterStateService, writeFullStateAndCommit, loadBestOnDiskState, OnDiskState, MetadataIndexWriter]
  - path: server/src/main/java/org/opensearch/gateway/GatewayMetaState.java
    symbols: [GatewayMetaState, LucenePersistedState, AsyncLucenePersistedState, GatewayClusterApplier]
  - path: server/src/main/java/org/opensearch/gateway/GatewayService.java
    symbols: [GatewayService, performStateRecovery, STATE_NOT_RECOVERED_BLOCK]
  - path: server/src/main/java/org/opensearch/snapshots/SnapshotsService.java
    symbols: [SnapshotsService, createSnapshot, endSnapshot, ensureBelowConcurrencyLimit]
  - path: server/src/main/java/org/opensearch/snapshots/SnapshotShardsService.java
    symbols: [SnapshotShardsService, startNewShards, currentSnapshotShards]
  - path: server/src/main/java/org/opensearch/snapshots/RestoreService.java
    symbols: [RestoreService, restoreSnapshot]
  - path: server/src/main/java/org/opensearch/repositories/blobstore/BlobStoreRepository.java
    symbols: [BlobStoreRepository, finalizeSnapshot, writeUpdatedShardMetaDataAndComputeDeletes]
  - path: server/src/main/java/org/opensearch/index/snapshots/IndexShardSnapshotStatus.java
    symbols: [IndexShardSnapshotStatus, moveToStarted, moveToFinalize, Stage]
  - path: server/src/main/java/org/opensearch/cluster/SnapshotsInProgress.java
    symbols: [SnapshotsInProgress, State]
---
## 一句话职责

用一份裸 Lucene 索引记录「节点最后一次接受的集群状态」，并让索引数据通过增量文件映射进出快照仓库。

## 机制是什么

**集群状态不写 JSON，写 Lucene。** `PersistedClusterStateService` 的类注释给了完整表结构：裸 Lucene 索引里每篇文档三个字段 —— `type`（string）、`index_uuid`（string）、`data`（SMILE 格式的 stored binary）。`type` 只有两个取值：`GLOBAL_TYPE_NAME = "global"`（全局元数据，无 uuid）与 `INDEX_TYPE_NAME = "index"`（每索引一篇，带 uuid）。增量写靠的正是「一篇文档 = 一个索引的元数据」，变了的才重写。注释还强调「leaving alone any documents that have not changed」。

**commit 的 userData 记四件事。** `CURRENT_TERM_KEY = "current_term"`（节点当前 term，≥ 已接受 term 与所有已发 join 的 term）、`LAST_ACCEPTED_VERSION_KEY = "last_accepted_version"`、`NODE_ID_KEY`、`NODE_VERSION_KEY`。注释末尾补一句：「the last-accepted term is recorded in Metadata → CoordinationMetadata so does not need repeating here」—— term 只记 current，accepted 那份在元数据里。

**gateway 恢复是「等到够数才开工」。** `GatewayService.clusterChanged` 的判据链：不是 cluster-manager 就不管 → 没有 `STATE_NOT_RECOVERED_BLOCK` 说明已恢复过 → 没有选出 cluster-manager 就等 → `recover_after_data_nodes` 不够就等 → 否则 `performStateRecovery(enforceRecoverAfterTime, reason)`。注释里解释了 `expectedDataNodes` 与 `recover_after_time` 的交互：设了期望节点数就不看超时，没设就按超时。

**gateway 的持久化有两套实现，本地与远端。** `GatewayMetaState` 里 `LucenePersistedState`（同步写本地 Lucene 索引）与 `AsyncLucenePersistedState`（异步写，写失败只记 `WriteStateException` 而不阻塞）；另有一个 `RemotePersistedState` 用于远端集群状态。`GatewayClusterApplier` 是它注册给 `ClusterApplierService` 的回调壳。

**快照是「cluster-manager 编排 + 数据节点执行」的两层。** `SnapshotsService`（cluster-manager 侧）负责 `createSnapshot` → 在集群状态里登记 `SnapshotsInProgress` → 收各分片的状态更新 → `endSnapshot` → 调 `BlobStoreRepository.finalizeSnapshot` 写全局元数据。`SnapshotShardsService`（数据节点侧）负责 `startNewShards`：从状态里取出属于本节点的分片，投到 `ThreadPool.Names.SNAPSHOT` 线程池执行真正的文件复制。

**分片级快照有明确状态机。** `IndexShardSnapshotStatus.Stage` 六值：`INIT`（未开始）、`STARTED`（正在拷索引文件）、`FINALIZE`（正在写快照元数据）、`DONE`、`FAILURE`、`ABORTED`。状态对象还要记 `generation`、文件计数（total / incremental / processed）、字节计数（total / incremental / processed）、索引版本、失败原因。

**并发快照有硬上限。** `SnapshotsService.ensureBelowConcurrencyLimit` 把「进行中的快照数 + 进行中的删除数」与 `maxConcurrentOperations` 比，超了抛 `ConcurrentSnapshotExecutionException`，错误信息里直接给出当前数量与上限。

## 怎么实现的

`PersistedClusterStateService` 的两个写入口区分得很清楚：`writeFullStateAndCommit` 写全量（首次或格式变更），`updateMetadata` / `overwriteMetadata` / `addMetadata` 做增量。`makeDocument` 把一份 `Metadata` 拆成「一篇 global + N 篇 index」，`makeIndexMetadataDocument` 与 `makeGlobalMetadataDocument` 各自负责序列化；`DocumentBuffer` + `allocateBuffer` 是复用内存缓冲，避免每篇文档都新分配。

`loadBestOnDiskState` / `loadOnDiskState` 的命名暗示了策略：可能有多个数据路径、各自一份状态，要挑「last_accepted_version 最高」的那份。`OnDiskState` 就是「这个数据路径上的状态快照」。

`PersistedClusterStateService` 还有一个 `SLOW_WRITE_LOGGING_THRESHOLD`（默认 10 秒），慢写会打日志。这是给「状态写盘成了瓶颈」这条故障路径留的观测点。

`SnapshotsService.createSnapshot` 的动作序列很典型：`validate` 前置校验 → 生成 `new SnapshotId(snapshotName, UUIDs.randomBase64UUID())`（注释里有个 TODO：「create snapshot UUID in CreateSnapshotRequest and make this operation idempotent to cleanly deal with transport layer retries」）→ `repository.isReadOnly()` 就拒绝 → `repository.executeConsistentStateUpdate(...)` 在一个集群状态更新任务里做 `createSnapshotPreValidations`、读 `SnapshotsInProgress`、`ensureBelowConcurrencyLimit`、算出具体索引列表。

`endSnapshot` 处理三种收尾：`repositoryStateId == UNKNOWN_REPO_GEN` 说明「还没开始就被 abort」，直接 `removeFailedSnapshotFromClusterState`；clone 且 FAILED 直接移除；正常情况 `tryEnterRepoLoop(repoName)` 拿到该仓库的执行权才 `finalizeSnapshotEntry`，拿不到就把这次 finalization 塞进 `repositoryOperations` 队列（注释：「Try starting to run a snapshot finalization or snapshot delete for the given repository」）。**同一个仓库同一时刻只允许一个 finalization / deletion**，这是仓库元数据的一致性保护。

`SnapshotShardsService.startNewShards` 三行关键逻辑：把 `entry.indices()` 转成 `Map<String, IndexId>`（按索引名查 id）、遍历属于本节点的 `startedShards`、调 `snapshot(...)` 并在回调里 `notifySuccessfulSnapshotShard` / `notifyFailedSnapshotShard`。`AbortedSnapshotException` 被单独识别为 `failure = "aborted"`，与真正的失败分开上报。

`IndexShardSnapshotStatus` 提供了 `moveToStarted` / `moveToFinalize` / `moveToDone` / `moveToFailed` / `abortIfNotCompleted` 五个显式转移方法，`abortIfNotCompleted` 只对还没到 DONE 的状态生效——这让「abort 一个已完成的快照」是空操作而不是错误。

`BlobStoreRepository` 的两个方法概括了仓库侧职责：`finalizeSnapshot` 把全局元数据（`RepositoryData` + 快照元数据）写成新 generation；`writeUpdatedShardMetaDataAndComputeDeletes` 在写分片元数据的同时算出「哪些文件不再被任何快照引用」，减法的结果是可删列表。`getSnapshotShardPathBlobContainer` 与 `SnapshotShardPaths` 是 OpenSearch 加的「每分片路径文件」，用来加速「这个分片的文件在哪」。

`RestoreService.restoreSnapshot` 读仓库数据 → 校验 `snapshotUuid` 是否匹配（防止同名不同快照）→ `validateSnapshotRestorable` → 解析要恢复的索引与 data stream → 走普通的「建索引」流程但用 `RecoverySource.SnapshotRecoverySource` 作为数据来源。也就是**恢复复用了创建索引与分片恢复两条已有路径**，没有单独的「从仓库直接写盘」通道。

## 关键取舍

**源码事实：** `PersistedClusterStateService` 的 `GLOBAL_TYPE_NAME = "global"` / `INDEX_TYPE_NAME = "index"` / `INDEX_UUID_FIELD_NAME` 与那张「type / index_uuid / data（SMILE）」表；四个 commit userData 键；`createSnapshot` 里那个「make this operation idempotent」的 TODO；`endSnapshot` 的 `tryEnterRepoLoop` 与「一个仓库同时只跑一个 finalization / deletion」；`IndexShardSnapshotStatus.Stage` 的六值；`ensureBelowConcurrencyLimit` 的「already running [N] operations ... limit is set to [M]」；`GatewayService` 的 `STATE_NOT_RECOVERED_BLOCK` 判据；`SLOW_WRITE_LOGGING_THRESHOLD` 默认 10 秒。

**架构推论：** 用 Lucene 索引存集群状态，等于免费获得「增量更新 + 原子提交 + 段合并」三件事：改一个索引的元数据只重写一篇文档，提交是一次 `IndexWriter.commit`（原子），历史提交点由 `IndexDeletionPolicy` 管。代价是「人不能直接读」——排查状态问题必须用工具或代码。

**架构推论：** 把「快照编排」放在 cluster-manager、「快照执行」放在数据节点，是为了让编排只依赖集群状态（可重放），执行只依赖本地磁盘（可并行）。副作用是跨节点协议变长：一次快照的状态更新次数 ≈ 分片数 × 阶段数。

**架构推论：** 「同一仓库同时只跑一个 finalization / deletion」是仓库元数据一致性的必要条件：`RepositoryData` 是一个 JSON，并发写会让后写者覆盖先写者。用「按仓库排队」而不是「按快照加锁」，把冲突粒度压到仓库级，简化了推理。

**而有一处主核明显更强：** 主核 `engine/db/` 的备份是**页级、可校验、可离线**的：`db_ckpt.c` 写检查点，`crc.c` 给每块数据算校验，`tools/` 下有离线校验工具，可以在不启库的情况下判断「这份备份是否自洽」。OpenSearch 的快照是**文件级、按段引用、需仓库配合**的：正确性依赖 `RepositoryData` 的 generation 链与 `snapshots/` 目录结构，一旦某次 finalize 半途失败，只能靠 `BlobStoreRepository.cleanup` 清理孤立 blob，且「这个快照能不能恢复」需要真的去 restore 才知道（`validateSnapshotRestorable` 只查版本与索引名）。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `gateway/PersistedClusterStateService.java` | `GLOBAL_TYPE_NAME` / `INDEX_TYPE_NAME` | 状态文档的两类 type |
| `gateway/PersistedClusterStateService.java` | `writeFullStateAndCommit` | 全量写 + 提交 |
| `gateway/PersistedClusterStateService.java` | `loadBestOnDiskState` | 多数据路径择优加载 |
| `gateway/GatewayMetaState.java` | `AsyncLucenePersistedState` | 异步写状态（失败只记异常） |
| `gateway/GatewayService.java` | `performStateRecovery` | 够数才恢复的判据链 |
| `snapshots/SnapshotsService.java` | `createSnapshot` | 编排入口（含幂等 TODO） |
| `snapshots/SnapshotsService.java` | `endSnapshot` | 按仓库串行的 finalization |
| `snapshots/SnapshotShardsService.java` | `startNewShards` | 数据节点侧的快照执行 |
| `index/snapshots/IndexShardSnapshotStatus.java` | `Stage` | 分片级六状态 |
| `repositories/blobstore/BlobStoreRepository.java` | `writeUpdatedShardMetaDataAndComputeDeletes` | 写元数据同时算可删文件 |

## 参考

- [OpenSearch 官方文档：Snapshot 与 restore](https://docs.opensearch.org/latest/api-reference/snapshots/create-snapshot/)
- [OpenSearch 官方文档：Register repository](https://docs.opensearch.org/latest/api-reference/snapshots/create-repository/)
- [OpenSearch 官方文档：Cluster settings（gateway 恢复）](https://docs.opensearch.org/latest/install-and-configure/configuring-opensearch/cluster-settings/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)

## 与主核 / AI 的关系

对照主核 `engine/db/`：主核的持久化以「页 + WAL + 检查点」为核心，状态与数据同一套页格式，可用 `tools/` 离线校验；OpenSearch 把「元数据」与「数据」分成两条完全不同的持久化路径：元数据进裸 Lucene 索引（`PersistedClusterStateService`），数据进段文件 + translog，备份进对象存储（`BlobStoreRepository`）。主核的备份是「拷贝页文件」，OpenSearch 的备份是「按段引用去重后的文件集合」。

对 agent 工程的启示：其一，**复用已有引擎而不是自造格式**（用 Lucene 存状态，白拿原子提交与增量写）；其二，**把「编排」与「执行」分到不同角色**（cluster-manager 只算状态、数据节点只搬文件，agent 排障时能立刻判断该看谁的日志）；其三，**并发保护要按资源粒度排队**（按仓库串行而不是全局串行，既保证一致又不至于让一个慢仓库阻塞所有仓库）；其四，**状态机要允许「空操作的非法转移」**（`abortIfNotCompleted` 对已完成快照是 no-op，避免 agent 在重试路径上踩「abort 已完成」的坑）；其五，**把「可删文件」当计算结果而不是副作用**（`writeUpdatedShardMetaDataAndComputeDeletes` 在写的同时算出可删列表，删除因此是可审计的，而不是「顺手清理」）。
