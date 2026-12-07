---
project: bookkeeper
page_type: overview
display_name: Apache BookKeeper
repo: https://github.com/apache/bookkeeper
license: Apache-2.0
language: Java
stars: 2020
stars_as_of: 2026-11-29
refs:
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/client/LedgerHandle.java
    symbols: [LedgerHandle, addEntry]
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/bookie/Journal.java
    symbols: [Journal, logAddEntry, LastLogMark]
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/bookie/storage/EntryLogger.java
    symbols: [EntryLogger, addEntry]
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/meta/LedgerManager.java
    symbols: [LedgerManager, createLedgerMetadata]
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/replication/Auditor.java
    symbols: [Auditor]
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/proto/BookieServer.java
    symbols: [BookieServer]
---
## 一句话职责

Apache BookKeeper 是一个分布式只追加日志存储：客户端把数据写成「ledger」，每条 ledger 是一串按 entryId 编号的条目；存储由多个 bookie 冗余，任意 W 个副本中的最新一个就是正确值。它本身不是消息系统，而是消息系统的存储层 —— Pulsar 用它存消息，它负责「不丢、可修、可扩展」。

## 机制是什么

BookKeeper 的机制可以按五条主线切分，本目录的 10 篇机制页正好一一对应：

**A 客户端写入与读取。** 一个 ledger 由 E/W/A 三个数字定义冗余：E 个参与者、每条写 W 份、等 A 个确认。`LedgerHandle.addEntry` 按 `distributionSchedule.getWriteSetBookieIndex(entryId, i)` **只发给 W 个**并轮转，`PendingAddOp` 用 `AckSet` + `pendingWriteRequests` 判完成。读取受 `lastAddConfirmed`（LAC）限制 —— LAC 只对「已 ack quorum 确认」的条目推进，与 `lastAddPushed`（已发出）是两个值。

**B 服务端 Journal 与 EntryLog。** 写入是两级：先 `logAddEntry` 进 Journal（顺序追加、快），再由后台搬进 EntryLog（最终存储）。`LastLogMark` 只有两个 long（`logId` + `logPosition`），落盘就是 16 字节的 `lastMark` 文件。EntryLog 按块文件组织，文件头有 `BKLE` 魔数、数据从 `START_OF_DATA = 1024` 开始；位置编码成一个 `long`（文件 id + 偏移），索引（`LedgerCache`）是派生的、可从数据重建。

**C 元数据与放置策略。** `LedgerManager` 的四个 CRUD 全部返回 `CompletableFuture<Versioned<LedgerMetadata>>`，靠 CAS 保证并发改元数据不丢更新。`getLastEntryId()` 在未封存时返回 **-1**。`getAllEnsembles()` 是 `NavigableMap<Long, List<BookieId>>`（key 是起始 entryId），支撑 ensemble 分段替换。放置策略分 `PlacementPolicyAdherence` 三值（`FAIL(1)` / `MEETS_SOFT(3)` / `MEETS_STRICT(5)`），机架感知的约束是「**任意连续 W 个副本**要跨够机架数」，不是「ensemble 整体跨机架」。

**D 复制与自愈。** Auditor 周期扫全库标记「副本不足」的 ledger（跳过未关闭的），`LedgerUnderreplicationManager` 是持久化队列，带 `acquire` / `release` 租约（ZK 临时顺序节点）。ReplicationWorker 消费队列，**按缺失补**而非整体重写。`lostBookieRecoveryDelay` 避免把网络抖动误判为节点死亡。优雅下线（`DecommissionService`）可以在节点还活着时迁走数据，最后一步才删 cookie。

**E 协议与部署。** 每个 bookie 一个 `PerChannelBookieClient`（故障隔离在连接层），读写超时分开（`addEntryTimeoutNanos` / `readEntryTimeoutNanos`）。`BookieNettyServer` 有普通与 `LocalChannel`（进程内）两套 bootstrap。TLS 支持 FIPS 与非 FIPS 双提供者，与认证分层（传输加密 vs 身份）。

**盘点范围**：仓库 3325 个文件。Java 源码主体在 `bookkeeper-server/src/main/java/org/apache/bookkeeper/`，602 个 `.java` 文件，子包：`client` / `bookie` / `meta` / `proto` / `replication` / `tls` / `auth` / `net` / `server` 等。本目录 10 篇覆盖核心路径；`bookkeeper-benchmark`、`stats`、`metadata-drivers`、`stream`、`circe-checksum`、`cpu-affinity`、`native-io` 不单独建页。

## 怎么实现的

10 篇机制页按 5 组组织，每组 2 篇：

- **A-客户端写入与读取**：`a01-ledger-handle-write`（追加写与 quorum）、`a02-ledger-read-fence`（读取、关闭与 fencing）
- **B-服务端 Journal 与 EntryLog**：`b01-journal-write-ahead`（Journal 预写与 LastLogMark）、`b02-entrylogger-storage`（EntryLog 分文件存储与索引）
- **C-元数据与放置策略**：`c01-ledger-metadata`（元数据与版本化）、`c02-ensemble-placement`（Ensemble 机架感知放置）
- **D-复制与自愈**：`d01-auditor-underreplication`（Auditor 与副本不足检测）、`d02-replication-worker`（ReplicationWorker 与下线）
- **E-协议与部署**：`e01-bookie-netty`（网络服务与客户端连接）、`e02-bookie-server-auth`（装配与安全接入）

**读的顺序建议**：先读 A 组理解「一条写入的完整语义」（E/W/A 与 LAC 是全篇基础），再读 B 组看「bookie 怎么落盘」；C 组是元数据与放置（控制面），D 组是自动修复（运维闭环），E 组是接入层。**A 组是全局骨架** —— 其余各组都在回答「怎么让 A 组的承诺成立」。

**为什么这 10 个机制最可验证**：每篇的 refs 都指向有明确类名与方法的 Java 文件，且符号在正文里被真实解释。`getWriteSetBookieIndex` 的轮转逻辑、`ackSet.completeBookieAndCheck` 的确认判定、`LastLogMark(long logId, long logPosition)` 的两个字段、`byte[] buff = new byte[16]` 的检查点、`SIGNATURE = ByteBuffer.wrap("BKLE".getBytes(UTF_8)).getInt()`、`PlacementPolicyAdherence.FAIL(1)/MEETS_SOFT(3)/MEETS_STRICT(5)`、`isRunning()` 的三重取与 —— 全部可在源码中直接对照。

## 关键取舍

**源码事实：** 写入只发 W 个副本且按 entryId 轮转；`PendingAddOp` 用 `AckSet` + `pendingWriteRequests` 双状态判完成（前者判够不够 A，后者判是否全部有回应）；`lastAddConfirmed` 与 `lastAddPushed` 是两个值；`LastLogMark` 只有 `logId` + `logPosition`，落盘 16 字节；`FileInfo.SIGNATURE = "BKLE"`、`START_OF_DATA = 1024`；`LedgerMetadata.getLastEntryId()` 未封存返回 `-1L`；`PlacementPolicyAdherence` 是三值枚举带 1/3/5 权重；`minNumRacksPerWriteQuorum = Math.min(writeQuorumSize, minNumRacksPerWriteQuorum)`；`LedgerUnderreplicationManager` 有 `acquire` / `release` 租约与三个独立 CTime；`BookieServer.isRunning()` 是三重取与。

**架构推论：**

- **BookKeeper 的全部设计都在为「只追加 + 多副本 + 自动修复」这一个组合服务。** 追加让写是顺序 IO；多副本让节点故障不丢数据；自动修复让「故障后」能回到「多副本」状态。**代价是「更新」必须追加新条目、「删除」只能删整个 ledger**。
- **E/W/A 三元组把「冗余度、写放大、延迟容忍」变成三个独立旋钮。** 同一套代码可以配出「高冗余高延迟」或「低冗余低延迟」。**这是它作为「存储层」而非「应用」的体现** —— 交给上层决定。
- **元数据（ZK/Etcd）与数据（bookie）分离，是「全局一致」与「分布式冗余」两个目标的最优存储不同所致。** 代价是「两者无共同提交点」，必然产生不一致窗口 —— 所以必须有恢复流程（打开未关闭 ledger 时找真正的 LAC）。
- **「索引可重建」是抗故障的核心设计。** EntryLog 文件自描述（每条有 ledgerId/entryId/长度），扫一遍就能重建 `.idx`。**对比「索引即权威」的设计，这种更抗损坏**。
- **「任意连续 W 个副本跨够机架」比「ensemble 整体跨机架」严格得多。** 一次写入只碰 W 个副本 —— 若这 W 个都在同一机架，机架断电就丢数据。**这个约束容易被误解，是 BookKeeper 最值得记的一个细节**。
- **检测（Auditor）与修复（ReplicationWorker）分离，让两类负载独立扩缩容。** 检测轻、修复重；合成一个会让「修复慢」拖累「检测快」。
- **每个常量都对应具体的场景假定。** `MAX_PENDING_SIZE` 式的阈值、`lostBookieRecoveryDelay`（防误判）、`START_OF_DATA = 1024`（为未来扩展留空间）、`maxNumActiveEntryLogs`（fd 限制）。**场景一变，全部需要重估**。

**而有一处主核明显更强：** 主核 `engine/db/` 是**单进程数据库内核**：数据落地由「页 + B+ 树 + WAL」保证，事务由 MVCC 判定可见性，catalog 与数据共享同一个 xid。BookKeeper 把同一条「写入 → 持久 → 可读」的路径拆成：客户端按 W 分发 → bookie 侧 Journal 预写 → 后台搬进 EntryLog → 等 ack quorum → 推进 LAC → 元数据可能更新 ensemble。**同一个「这条数据写成功了吗」的问题，在主核里读一个 `txn/` 目录，在 BookKeeper 里要跨五层取证**。这是「分布式日志存储」定位的必然代价 —— 但它换来的是主核给不了的东西：跨机架容错、水平写扩展、节点故障自动修复。**Pulsar 之所以选 BookKeeper 而不是自己存，正是因为它把这些都封装好了。**

## 源码落点

盘点与选择依据（路径均在 `.cache/repos/bookkeeper` 下）：

- `bookkeeper-server/src/main/java/org/apache/bookkeeper/client/` —— 客户端。`LedgerHandle.java`（句柄、读写、关闭）、`PendingAddOp.java`（单次写入状态）、`BookKeeper.java`（门面）、`LedgerHandleAdv.java`（可指定 entryId）、`EnsemblePlacementPolicy.java` / `TopologyAwareEnsemblePlacementPolicy.java` / `RackawareEnsemblePlacementPolicyImpl.java` / `DefaultEnsemblePlacementPolicy.java`（放置策略）、`api/LedgerMetadata.java`（元数据结构）。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/bookie/` —— 服务端存储。`Journal.java`（预写日志与 LastLogMark）、`storage/EntryLogger.java`（最终存储）、`FileInfo.java`（文件头）、`LedgerCache.java` / `LedgerCacheImpl.java`（索引）、`EntryLogManager*.java`（两种文件组织策略）。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/meta/` —— 元数据。`LedgerManager.java`（契约）、`AbstractZkLedgerManager.java`（ZK 基类）、`LedgerUnderreplicationManager.java`（待修复队列）。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/replication/` —— 自愈。`Auditor.java`（检测）、`ReplicationWorker.java`（修复）。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/proto/` —— 协议与装配。`BookieNettyServer.java`（服务端网络）、`PerChannelBookieClient.java`（客户端连接）、`BookieServer.java`（装配根）。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/tls/TLSContextFactory.java` 与 `auth/AuthProviderFactoryFactory.java` —— 安全接入。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/server/http/service/DecommissionService.java` —— 优雅下线入口。

未建页但作为上下文引用的模块：`bookkeeper-proto`（protobuf 定义）、`metadata-drivers`（ZK/Etcd/内存后端）、`stats`（指标框架）、`circe-checksum`（校验和）、`cpu-affinity`（CPU 亲和性）、`native-io`（native 优化）。

## 参考

- [Apache BookKeeper 官方文档](https://bookkeeper.apache.org/docs/overview/)
- [BookKeeper 核心概念](https://bookkeeper.apache.org/docs/getting-started/concepts)
- [BookKeeper 自动修复](https://bookkeeper.apache.org/docs/admin/autorecovery)
- [BookKeeper 安全配置](https://bookkeeper.apache.org/docs/security/tls)
- [Apache BookKeeper GitHub 仓库](https://github.com/apache/bookkeeper)

## 与主核 / AI 的关系

主核 `engine/db/` 与 BookKeeper 代表两种截然不同的系统定位：**单机数据库内核**与**分布式日志存储层**。对照两者，给 agent 五条工程启示：

1. **先确定「数据有几份、坏一份谁来修」。** 主核一份（坏了就是坏了），BookKeeper 多份（Auditor + ReplicationWorker 自动修）。**引入多副本就等于引入「检测 + 修复」的完整闭环**，这是不可分割的。
2. **E/W/A 三个数字比「副本数」一个数字表达力强得多。** 它们分别控制冗余、写放大、延迟容忍。**主核若有复制方案，同样应该把这三个维度分开暴露**。
3. **「元数据与数据分离」必然带来不一致窗口，必须有恢复流程。** 主核因为共享事务边界而不需要。**一旦拆开，就要回答「两者不一致时以谁为准」**。
4. **约束要落在「实际访问模式」上。** 「任意连续 W 个副本跨机架」而非「ensemble 跨机架」—— 因为一次写入只碰 W 个。**主核的分区裁剪、索引选择同样要基于「单次查询读什么」**。
5. **「索引可重建」比「索引即权威」更抗故障。** 代价是重建耗时与数据量成正比。**主核的索引重建（`REINDEX`）也是这个思路** —— 数据是权威，索引是派生的。
