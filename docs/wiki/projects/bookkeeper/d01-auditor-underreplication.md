---
project: bookkeeper
feature: auditor-underreplication
title: Auditor 与副本不足检测
page_type: feature
schema_version: 1
refs:
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/replication/Auditor.java
    symbols: [Auditor]
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/meta/LedgerUnderreplicationManager.java
    symbols: [LedgerUnderreplicationManager]
---
## 一句话职责

Auditor 是 bookie 集群的「体检医生」：它周期性地扫描全部 ledger，判断「副本数是否低于期望」，把不合格的 ledger 标记为「待修复」。`LedgerUnderreplicationManager` 是「待修复队列」的持久化接口。它只负责**发现问题并登记**，实际搬数据是 `ReplicationWorker`（d02 篇）。

## 机制是什么

**检测与修复是分离的两个角色。** Auditor 扫全库标记，ReplicationWorker 消费标记修复。**分离的好处是「扫描密集（读元数据）与修复密集（读写数据）可以独立扩缩容」** —— 一个大集群可能配 1 个 Auditor + 10 个 ReplicationWorker。

**`LedgerUnderreplicationManager` 的本质是「待修复工作的持久化队列」。** 它的方法清单暴露了完整协议：`markLedgerUnderreplicated`（登记）、`getLedgerToRereplicate` / `pollLedgerToRereplicate`（领取）、`acquireUnderreplicatedLedger` / `releaseUnderreplicatedLedger`（加锁/释放）、`markLedgerReplicated`（完成）、`isLedgerBeingReplicated`（是否有人在修）。

**「领取」有两个变体，语义不同。** `getLedgerToRereplicate()` 与 `pollLedgerToRereplicate()` —— **`poll` 是「取一个并标记为已被领取」，`get` 只是「看一眼」**。**这是「队列的 peek vs consume」区分**。

**`acquireUnderreplicatedLedger` / `releaseUnderreplicatedLedger` 是「租约」。** 一个 ReplicationWorker 领取后要 `acquire`，修完 `release`。**若 worker 崩溃未 release，租约会过期，别的 worker 可以接手**。**这是「分布式任务队列」的核心机制** —— 保证「一个 ledger 同时只有一个修复者」，且「修复者崩溃后能重试」。

**`isLedgerBeingReplicated` 是「防重复修复」的快速查询。** ReplicationWorker 在开始前查一次，避免「两个 worker 同时修同一个」。

**`markLedgerUnderreplicated(ledgerId, missingReplica)` 的第二个参数是「缺哪个副本」。** 注释写明：`Mark a ledger as underreplicated. The replication should then check which fragments are underreplicated and rereplicate them`。**注意「missingReplica」只是「提示」，实际修复时要自己检查各个片段** —— 因为登记之后可能又坏了更多。

**`markLedgerUnderreplicatedAsync(ledgerId, missingReplicas)` 支持批量缺失副本。** 参数是 `Collection<String>` 而非单个。**这对应「一个 ledger 有多个副本同时坏」的场景**。

**`markLedgerReplicated(ledgerId)` 的注释说明了幂等语义。** 原文：`Mark a ledger as fully replicated. If the ledger is not already marked as underreplicated, this is a noop`。**重复标记为「已修复」是安全的**。

**`listLedgersToRereplicate(Predicate<List<String>> predicate)` 支持「按缺失副本过滤」。** **用途：运维只想修「某个 bookie 上的数据」时，可以用 predicate 筛选**。

**`enableLedgerReplication` / `disableLedgerReplication` 是「全局开关」。** **这是「维护窗口」的控制手段** —— 比如要下线一个 bookie 时，先禁用自动修复，避免「一边迁移一边修复」打乱计划。

**`notifyLedgerReplicationEnabled(GenericCallback<Void> cb)` 是「等待启用」的回调。** ReplicationWorker 在「被禁用时」可以注册这个回调，等启用后立刻开始工作。**这是「事件驱动」而非「轮询」的细节**。

**`lostBookieRecoveryDelay` 是「节点失联后等多久才认定它真死」。** `initializeLostBookieRecoveryDelay` 与 `setLostBookieRecoveryDelay` 两个方法说明它可配置。**这个延迟的意义是「避免把网络抖动误判为节点死亡」** —— 若立刻开始修复，抖动恢复后会浪费大量带宽。

**三个 `CTime` 方法形成一个「检查任务的上次执行时间」记录。** `getCheckAllLedgersCTime` / `setCheckAllLedgersCTime`（全库扫描）、对应的 `PlacementPolicyCheckCTime`（放置策略合规检查）、`ReplicasCheckCTime`（副本数检查）。**用「上次执行时间」而非「下次执行时间」，因为「集群重启后应该立刻检查而不是等」**。

**`checkAllLedgersLastExecutedCTime = -1` 是「从未执行」的哨兵。** Auditor 的代码里 `if (checkAllLedgersLastExecutedCTime == -1)` 分支处理「首次启动」的情况。**用 -1 而非 0，因为 0 是合法的时间戳（1970）**。

**`Auditor` 有多个 `AuditorTask` 子类。** `auditorCheckAllLedgersTask` 只是其中之一。**还有「放置策略检查任务」「副本数检查任务」** —— 它们各自独立调度。

**`synchronized Future<?> submitAuditTask()` 是「提交任务」的同步入口。** **同步是为了「防止同一类任务被重复提交」**。

## 怎么实现的

**全库扫描路径**：`scheduleCheckAllLedgersTask` 读 `checkAllLedgersCTime` 判断是否该跑 → 到点则提交 `AuditorCheckAllLedgersTask` → 任务用 `asyncProcessLedgers`（c01 篇提到的全量遍历接口）逐个读元数据 → 对每个 ledger 检查「实际副本数 vs 期望副本数」→ 不足则 `markLedgerUnderreplicated`。

**「实际副本数」的计算要看 `getAllEnsembles()` 里的每个段。** 一个 ledger 可能有历史段（旧的 bookie 列表）和当前段。**要检查「每个段的每个 entryId 是否都有足够副本」**，而不是「整个 ledger 有多少 bookie」。

**检测要「跳过未关闭的 ledger」。** 未关闭（`!isClosed()`）的 ledger 可能还在写，副本数暂时不足是正常的。**只检查已封存的**。**这是「避免误报」的关键判断**。

**`markLedgerUnderreplicated` 最终写进 ZooKeeper 的 `/underreplicated/ledgers/<ledgerId>` 节点。** **元数据后端与 ledger 元数据共用 ZK**（也有 Etcd 变体）。

**待修复队列的持久化是「抗重启」的保证。** 若只在内存里维护队列，Auditor 重启后「发现过的问题」全丢。**持久化让「检测一次，修复可以慢慢来」**。

**`acquireUnderreplicatedLedger` 的实现是「在 ZK 节点下创建临时顺序节点」。** 谁先创建谁拿到租约。**临时节点在会话断开时自动删除** —— 这就是「崩溃后自动释放」的实现。

**`listLedgersToRereplicate(predicate)` 的实现是「列举 + 过滤」。** 对百万 ledger 可能很慢，**所以有 predicate 让「只在必要时全扫」**。

**三个 CTime 的记录让「多个 Auditor 实例」能协调。** 若部署 2 个 Auditor，它们都读同一个 `checkAllLedgersCTime`，**只有一个能「抢到」执行权**（通过 CAS 更新 CTime）。**这是「无主节点的选主」简化实现** —— 不需要选主，只需要「抢任务」。

**`Auditor` 同时可以「自动触发复制」。** 配置 `auditorReplicasCheckEnabled` 之类的开关，让 Auditor 在发现问题后「直接提交给 ReplicationWorker」。**这是「检测 + 触发」的紧耦合变体**，与「只标记不触发」的松耦合并存。

## 关键取舍

**源码事实：** `LedgerUnderreplicationManager` 有 `markLedgerUnderreplicated(ledgerId, missingReplica)`（注释说「replication should then check which fragments are underreplicated」）、`markLedgerUnderreplicatedAsync(ledgerId, missingReplicas)`（集合）、`markLedgerReplicated`（注释 `If the ledger is not already marked as underreplicated, this is a noop`）、`getLedgerToRereplicate` / `pollLedgerToRereplicate`（peek vs consume）、`acquireUnderreplicatedLedger` / `releaseUnderreplicatedLedger`（租约）、`isLedgerBeingReplicated`、`enableLedgerReplication` / `disableLedgerReplication`、`notifyLedgerReplicationEnabled(cb)`、`lostBookieRecoveryDelay`（初始化和设置）、三个 `CTime`（`CheckAllLedgers` / `PlacementPolicyCheck` / `ReplicasCheck`）；`Auditor` 里 `checkAllLedgersLastExecutedCTime == -1` 是「从未执行」哨兵，`submitAuditTask()` 带 `synchronized`。

**架构推论：**

- **检测与修复分离，让两类负载独立扩缩容。** 检测是「读元数据」（轻），修复是「搬数据」（重）。**合并成一个进程会让「修复慢」拖累「检测快」**。
- **「租约 + 租约过期」是分布式任务队列的标准结构。** 保证「同一任务只有一个执行者」且「执行者崩溃后能重试」。**主核的「后台任务」（如 autovacuum）用类似的「advisory lock」机制**。
- **用「上次执行时间 + CAS」替代选主，是「简化协调」的好办法。** 多个 Auditor 不需要选主，只要「谁能更新 CTime 谁执行」。**代价是「时钟偏差」可能让两个同时执行**（但重复执行无害）。
- **`lostBookieRecoveryDelay` 是「避免误判」的必要延迟。** 网络抖动是常态，立刻修复会浪费带宽。**所有「故障检测」机制都需要这个「确认延迟」**。
- **`missingReplica` 只是提示而非精确判据，是「登记与修复解耦」的必然。** 登记时缺 1 个，修复时可能缺 3 个。**修复者必须自己重新检查**。
- **`markLedgerReplicated` 的幂等语义很重要。** 重复标记不报错，让「修复者崩溃后重试」变得简单。**任何「完成任务」的标记都应是幂等的**。
- **`disableLedgerReplication` 的全局开关是「运维可控性」的体现。** 下线 bookie 时要避免自动修复干扰。**没有这个开关，运维只能「停整个服务」**。
- **「跳过未关闭 ledger」是「避免误报」的关键。** 未封存的 ledger 副本数暂时不足是正常的。**任何「体检」都要区分「暂时状态」与「永久故障」**。
- **三个独立的 CTime 说明「体检项目」是分开的。** 全库扫描（重）、放置策略检查（中）、副本数检查（轻）各有各的周期。**合成一个会让「轻检查」被「重检查」拖慢**。

**而有一处主核明显更强：** 主核 `engine/db/` 没有「副本检测」概念：数据只有一份，坏了就是坏了（靠检查页校验和发现）。BookKeeper 的 Auditor 要处理：全库扫描、跳过未关闭、计算每段的实际副本、登记待修、租约防重复、崩溃重试。**同一个「数据是否完整」的问题，在主核里是「读页校验和」，在 BookKeeper 里是「一次全库体检 + 修复队列」。** 主核之所以简单，是因为它假设「磁盘可靠」；BookKeeper 之所以需要这一整套，是因为它假设「节点会永久下线」—— **而「多副本」的意义就是「坏了能修」，所以必须有「检测 + 修复」的闭环**。

## 源码落点

- `bookkeeper-server/src/main/java/org/apache/bookkeeper/replication/Auditor.java` —— 体检医生。`Auditor`（类）、`AuditorCheckAllLedgersTask`（全库扫描任务）、`submitAuditTask()`（`synchronized` 提交）、`scheduleCheckAllLedgersTask()`（按 CTime 调度）、`checkAllLedgersLastExecutedCTime`（-1 表示从未执行）。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/meta/LedgerUnderreplicationManager.java` —— 待修复队列。`markLedgerUnderreplicated` / `markLedgerUnderreplicatedAsync`（登记）、`getLedgerToRereplicate` / `pollLedgerToRereplicate`（领取）、`acquireUnderreplicatedLedger` / `releaseUnderreplicatedLedger`（租约）、`markLedgerReplicated`（完成，幂等）、`isLedgerBeingReplicated`、`listLedgersToRereplicate`（带 predicate）、`enableLedgerReplication` / `disableLedgerReplication` / `isLedgerReplicationEnabled` / `notifyLedgerReplicationEnabled`、`lostBookieRecoveryDelay`（初始化与设置）、三个 `CTime` 的 get/set。
- 具体实现：`ZkLedgerUnderreplicationManager.java`（ZK 后端）。
- 下游：`bookkeeper-server/src/main/java/org/apache/bookkeeper/replication/ReplicationWorker.java`（见 d02 篇）。

## 参考

- [Apache BookKeeper 官方文档](https://bookkeeper.apache.org/docs/overview/)
- [BookKeeper 自动修复](https://bookkeeper.apache.org/docs/reference/config#autorecovery)
- [Apache BookKeeper GitHub 仓库](https://github.com/apache/bookkeeper)
- [BookKeeper 运维：Auditor 与 Replication](https://bookkeeper.apache.org/docs/admin/autorecovery)

## 与主核 / AI 的关系

主核 `engine/db/` 与 BookKeeper 的 Auditor 代表两种「数据完整性保障」。对照两者，给 agent 五条工程启示：

1. **先问「数据有几份，坏了靠什么发现」。** 主核一份（靠校验和发现页损坏），BookKeeper 多份（靠副本数检查发现节点丢失）。**副本数检查需要「全库扫描」，成本远高于「单页校验」**。
2. **检测与修复必须分离，否则无法独立扩缩容。** 检测轻、修复重。**主核的「坏页检测」与「坏页重建」（如索引重建）同样应分离**。
3. **租约 + 过期是分布式任务队列的必备。** 保证「一个任务一个执行者」且「崩溃能重试」。**主核的后台任务若做多实例，同样需要 advisory lock**。
4. **「故障确认延迟」避免误判。** `lostBookieRecoveryDelay` 让「网络抖动」不被当成「节点死亡」。**主核的「连接超时」「锁等待超时」也是同类延迟**。
5. **「完成标记」必须幂等。** `markLedgerReplicated` 重复调用无害。**主核的任何「任务完成」标记都应幂等**，否则崩溃重试会报错。
