---
project: bookkeeper
feature: replication-worker
title: ReplicationWorker 的副本修复与下线
page_type: feature
schema_version: 1
refs:
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/replication/ReplicationWorker.java
    symbols: [ReplicationWorker]
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/server/http/service/DecommissionService.java
    symbols: [DecommissionService]
---
## 一句话职责

`ReplicationWorker` 消费「待修复队列」，把副本不足的 ledger 补齐：读健康副本、写到缺失的 bookie、更新元数据。`DecommissionService` 提供「优雅下线一台 bookie」的 HTTP 入口 —— 它把该 bookie 上的全部数据迁走后再删掉它的 cookie。两者不负责「发现」（那是 d01 篇的 Auditor）。

## 机制是什么

**ReplicationWorker 是一个 `Runnable`，靠循环持续工作。** `public class ReplicationWorker implements Runnable` 且 `public void run()` 里是 `if (!rereplicate()) { waitBackOffTime(rwRereplicateBackoffMs); }` —— **「做一轮 → 没事干就退避等待 → 再来一轮」**。

**退避时间 `rwRereplicateBackoffMs` 是「没活干时的等待」。** 若队列空，worker 不能忙等（浪费 CPU），也不能睡太久（延迟响应）。**这个参数是「空转开销」与「响应延迟」的权衡**。

**`rereplicate()` 无参版本是「取一个待修的 ledger」。** 代码里 `.getLedgerToRereplicate();` 与 `success = rereplicate(ledgerIdToReplicate);` —— **两级：先领取任务，再修具体 ledger**。

**修复单个 ledger 的路径以 `readLedgerMetadata` 开始。** `CompletableFuture<Versioned<LedgerMetadata>> future = ledgerManager.readLedgerMetadata(...)` —— **必须重读元数据，因为「登记时的缺失可能已变化」（d01 篇提到 `missingReplica` 只是提示）**。

**修复的核心是「按片段找缺失副本」。** 一个 ledger 的 `getAllEnsembles()` 可能有多个段，每段有不同的 bookie 列表。**要逐个段、逐个 entryId 检查「哪些副本存在、哪些缺失」**，然后只补缺失的。

**读数据用「选一个健康副本」。** 若某个 entryId 在 3 个 bookie 上有副本，其中 1 个坏了，从另外 2 个读一个即可。**这正是 E/W/A 冗余的意义** —— 只要还有一个健康副本，数据就能救回来。

**写回是「写到缺失的那个 bookie」。** 不是「重写全部副本」，只补缺的。**这让修复的代价与「损坏量」成正比，而非与「数据量」成正比**。

**修复完成后要「更新元数据」。** 若修复涉及「替换 bookie」（某个 bookie 永久下线），新 ensemble 段要写进元数据。**纯「补副本」（bookie 只是暂时挂了又回来）则不需要改元数据**。

**最后 `markLedgerReplicated(ledgerId)` 标记完成。** 这一步幂等（d01 篇），重复调用无害。

**`REPLICATION_WORKER_SCOPE` 与 `REREPLICATE_OP` 是两个指标作用域。** `rereplicateOpStats` 记录「每次修复的耗时分布」。**修复是「秒级到分钟级」的操作，耗时分布能反映「修复健康度」**。

**多 worker 并行靠「租约」隔离。** `acquireUnderreplicatedLedger` 保证「一个 ledger 只有一个 worker 在修」。**这是「无锁并行」的实现** —— 不需要全局锁，靠 ZK 的临时顺序节点竞争。

**`DecommissionService` 是「优雅下线」的入口。** 注释：`The PUT method will send decommission bookie command running at backend`。**它是 HTTP 接口，不阻塞请求线程** —— `bka.decommissionBookie(bookieSrc)` 提交给 `ExecutorService`（构造函数有 `ExecutorService executor` 参数）。

**下线（decommission）与「节点死亡检测」不同。** 死亡检测是「被动发现」（Auditor + lostBookieRecoveryDelay），下线是「主动迁移」（运维发起）。**后者可以在节点还活着时就把数据迁走**，避免「节点挂了才开始慌」。

**下线的完整流程**：标记 bookie 为「正在下线」（它不再接收新数据）→ 找出该 bookie 上的全部 ledger → 逐个触发修复（补到别的 bookie）→ 全部迁完后删除 bookie 的 cookie（证明它已彻底下线）。

**「删除 cookie」是最后的确认。** `Cookie of the decommissioned bookie is deleted successfully` —— **cookie 是 bookie 的身份文件，删了它 bookie 就不会再被集群认可**。**这是「不可逆」的操作，必须在数据全部迁走后才做**。

**`DecommissionService` 走 HTTP 而非 NATS/RPC，是为了「幂等与可重试」。** HTTP PUT 是幂等的，重复调用不会造成额外损害。**这让「运维脚本重试」变得安全**。

## 怎么实现的

**修复循环**：`run()` → `rereplicate()` 取任务 → 对于取到的 `ledgerIdToReplicate` → `rereplicate(ledgerId)` → `readLedgerMetadata` → 遍历 `getAllEnsembles()` → 对每个段算出「哪些 bookie 缺哪些 entryId」→ 从健康副本读 → 写到缺失副本 → 若需替换 bookie 则更新元数据 → `markLedgerReplicated` → 回到循环。

**「算哪些缺」靠「试读」。** 没有「副本清单」可以查（元数据只记「应该有哪些 bookie」，不记「实际有哪些数据」）。**只能「尝试从每个 bookie 读，读不到就是缺」**。**代价是「检查本身就要一次网络往返」**。

**修复的并发是「按 entryId 批量」。** 逐条修复太慢，实际实现会批量读、批量写。**批量大小受「内存」与「超时」约束**。

**超时处理要「区分「node 慢」与「node 死」。** 若读超时，worker 可能重试或换副本；若多次失败，则认为该副本永久丢失。**这个判定依赖「重试次数 + 时间窗口」**。

**「替换 bookie」的元数据更新是 CAS。** 若两个 worker 同时想替换同一个 bookie（罕见但可能），只有一个成功。**失败的 worker 重读元数据后发现「已修好」，直接 `markLedgerReplicated`**。

**下线流程**：`PUT /decommission` 带 bookie 地址 → `bka.decommissionBookie(bookieSrc)` → 查该 bookie 上的全部 ledger（`getLedgersContainingBookie`）→ 对每个 ledger 触发一次修复 → 全部成功后「删 cookie」→ 返回成功。

**下线过程中「新数据不会再写到该 bookie」。** 因为它在元数据里被标记为「decommissioning」，放置策略（c02 篇）的 `excludeBookies` 会排除它。**这保证「迁移完成时不会有新数据又写进来」**。

**下线可能耗时极长（小时级）。** 若 bookie 上有 TB 级数据，迁移要很久。**所以它是「后台任务 + 状态查询」的模式**，不是「同步等待」。

**`DecommissionService` 的 `response.setBody("Null request body for DecommissionService.")` 是「参数校验」的错误响应。** **HTTP 接口要处理「请求体为空」这类边界**，不能假定调用方总是正确的。

## 关键取舍

**源码事实：** `ReplicationWorker implements Runnable`，`run()` 里 `if (!rereplicate()) { waitBackOffTime(rwRereplicateBackoffMs); }`；`rereplicate()` 调 `.getLedgerToRereplicate()` 领取任务；修复以 `ledgerManager.readLedgerMetadata(...)` 开始（必须重读）；指标作用域 `REPLICATION_WORKER_SCOPE` 与 `REREPLICATE_OP`；`DecommissionService implements HttpEndpointService`，注释 `The PUT method will send decommission bookie command running at backend`，调 `bka.decommissionBookie(bookieSrc)`，最后 `Cookie of the decommissioned bookie is deleted successfully`；构造函数接收 `ExecutorService executor`。

**架构推论：**

- **「按缺失补」而非「整体重写」，让修复代价与损坏量成正比。** 这是冗余存储的核心价值 —— 坏 1 个副本只补 1 个。**若整体重写，修复成本会与数据量成正比，大 ledger 永远修不完**。
- **「试读」是判断副本是否存在的唯一手段，因为元数据不记「实际有什么」。** 代价是「检查即网络往返」。**这是「元数据只记意图、不记事实」的必然结果** —— 若要避免试读，就得维护「实际副本清单」，但那本身就要同步，成本更高。
- **退避时间 `rwRereplicateBackoffMs` 是「幂等循环」的必要参数。** 没活干时等待，有活干时立刻。**没有它就只能忙等或睡很久**。
- **主动下线（decommission）优于被动等待节点死亡。** 前者可以在节点还活着时迁移，避免「数据暂时不可用」。**这是「计划内维护」与「计划外故障」的区别**。
- **「删 cookie」作为最后一步，是不可逆的承诺。** 必须确保数据全部迁走。**这类「不可逆操作」必须放在流程末尾且日志明确**。
- **HTTP PUT 作为下线入口，利用「幂等」语义。** 运维脚本重试安全。**对比「POST 一次」的语义，PUT 更适合「达成某状态」的操作**。
- **多 worker 靠租约而非全局锁并行。** 这允许「线性扩展修复能力」—— 加 worker 就加吞吐。**主核的后台任务若做多实例，同样应「按对象分片 + 无全局锁」**。
- **下线可能耗时小时级，所以是「异步 + 状态查询」。** 同步等待会让 HTTP 超时。**所有「可能长时间」的操作都应异步化**。

**而有一处主核明显更强：** 主核 `engine/db/` 没有「副本修复」概念，但有类似的「坏页修复」：若某页校验和错误，`VACUUM` 或 `REINDEX` 可以从索引重建数据。**区别在于主核的「修复」只涉及一个存储，BookKeeper 的修复要跨网络、跨节点、还要更新元数据**。**同一个「数据坏了要修」的需求，在主核里是「本地重建」，在 BookKeeper 里是「读健康副本 → 写缺失副本 → 更新元数据 → 标记完成」四阶段。** 主核之所以简单，是因为「修复源」就在本地；BookKeeper 之所以复杂，是因为「修复源」在别的节点上，且「修复过程本身可能再失败」。**这是「分布式修复」相比「本地修复」的本质复杂度增量**。

## 源码落点

- `bookkeeper-server/src/main/java/org/apache/bookkeeper/replication/ReplicationWorker.java` —— 修复执行者。`ReplicationWorker implements Runnable`、`run()`（主循环 + 退避）、`rereplicate()`（无参：领任务；带参：修单个）、`rwRereplicateBackoffMs`（退避时间）、`rereplicateOpStats`（耗时统计）、`REPLICATION_WORKER_SCOPE` / `REREPLICATE_OP`（指标作用域）。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/server/http/service/DecommissionService.java` —— 优雅下线入口。`DecommissionService implements HttpEndpointService`、`bka.decommissionBookie(bookieSrc)`（实际下线）、`ExecutorService executor`（异步执行）、cookie 删除的日志。
- 上游：`bookkeeper-server/src/main/java/org/apache/bookkeeper/meta/LedgerUnderreplicationManager.java`（见 d01 篇）。
- 相关：`BookKeeperAdmin` 的 `decommissionBookie` / `getLedgersContainingBookie`（工具类）。

## 参考

- [Apache BookKeeper 官方文档](https://bookkeeper.apache.org/docs/overview/)
- [BookKeeper 自动修复机制](https://bookkeeper.apache.org/docs/admin/autorecovery)
- [BookKeeper 节点下线](https://bookkeeper.apache.org/docs/admin/decommission)
- [Apache BookKeeper GitHub 仓库](https://github.com/apache/bookkeeper)

## 与主核 / AI 的关系

主核 `engine/db/` 与 BookKeeper 的 ReplicationWorker 代表两种「修复」实现。对照两者，给 agent 四条工程启示：

1. **先问「修复源在哪」。** 主核在本地（索引、旧版本页），BookKeeper 在别的节点。**跨网络的修复要处理「超时、部分成功、元数据更新」三件事**。
2. **「按缺失补」而非「整体重写」是冗余存储的核心价值。** 主核的增量备份恢复也是同一原则。
3. **退避 + 租约让「幂等循环 + 多实例」成为可能。** 主核的后台任务若做多实例，需要同样的结构。
4. **不可逆操作（删 cookie）必须放在流程末尾。** 主核的 `DROP DATABASE` 也应确保「无活动连接」后才执行不可逆操作。
