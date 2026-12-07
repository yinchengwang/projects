---
project: bookkeeper
feature: ledger-read-fence
title: 读取、关闭与 fencing 语义
page_type: feature
schema_version: 1
refs:
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/client/LedgerHandle.java
    symbols: [LedgerHandle, readEntries, close, getLastAddConfirmed]
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/client/LedgerHandleAdv.java
    symbols: [LedgerHandleAdv, addEntry]
---
## 一句话职责

`LedgerHandle` 的读侧负责：按 entryId 读条目、维护「最后确认条目」（LAC）、在关闭时冻结 ledger。fencing 是「关闭后拒绝后续写入」的保证 —— 它让「新打开者能安全接管」成为可能。它不负责副本修复，也不推进元数据版本。

## 机制是什么

**LAC（LastAddConfirmed）是「读者可见的边界」。** 它是 `volatile long lastAddConfirmed` —— **只对「已经被 ack quorum 确认」的条目推进**。所以「写入者知道 entryId N 已发」不等于「读者能读到 N」，必须等确认。

**LAC 与 `lastAddPushed` 是两个不同的值。** 代码里 `lastEntry = lastAddPushed = LedgerHandle.this.lastAddConfirmed;` 出现多次 —— **`lastAddPushed` 是「已发出写入的最大 entryId」，`lastAddConfirmed` 是「已确认的最大 entryId」**。**两者之差是「在途写入数」**。

**`setLastAddConfirmed(lac)` 是 LAC 唯一的推进方式。** 它带 `synchronized`，且 `getLastAddConfirmed()` 也是 `synchronized`。**读写都要锁，因为 LAC 是「读者看到的边界」，必须是单调且一致的**。

**打开时的初始 LAC 来自元数据。** 代码里 `lastAddConfirmed = lastAddPushed = metadata.getLastEntryId();` —— **打开一个已关闭的 ledger 时，LAC 就是元数据里记录的最后一个条目**。若是新建的 ledger，则 `lastAddConfirmed = lastAddPushed = INVALID_ENTRY_ID`（`INVALID_ENTRY_ID` 是哨兵，表示「还没有条目」）。

**`INVALID_ENTRY_ID` 是显式哨兵，不是 -1 或 0。** 因为 0 是合法的第一个 entryId。**用 `INVALID_ENTRY_ID` 常量表达「无」，避免「0 到底是空还是第一条」的歧义**。

**关闭（close）的语义是「冻结 ledger」。** `close()` 内部 `SyncCallbackUtils.waitForResult(closeAsync())` —— **同步接口包装异步实现**（与 a01 篇 `appendAsync` 同一个模式）。

**`closeAsync()` 有三段逻辑。** 从代码片段看：先检查 `metadata.isClosed()`（已关闭则直接返回），再 `asyncClose(callback, null)` 执行实际关闭。**「已关闭则幂等返回」是重要的语义** —— 重复关闭不应报错。

**关闭时必须等「最后一条写入完成」。** 代码注释写 `This ensures that, once the ledger has been closed, all`（后面应该是「all entries are durable」之类）。**若不等待，关闭后 LAC 会小于实际写入量，读者会漏读**。

**fencing 的本质是「元数据的 closed 标志 + 打开时的版本检查」。** `if (metadata.isClosed())` 在两处出现 —— 一处在关闭路径，一处在打开/写入路径。**打开一个已关闭的 ledger 时，客户端拿到的是「只读句柄」，写入会失败**。

**为什么需要 fencing：** 若一个 bookie 与客户端之间网络分区，客户端以为「写入失败」，但 bookie 实际收到了。此时如果别的客户端打开同一 ledger 继续写，就会出现「两个写者」。**fencing 保证「关闭后旧写者无法再写」**。

**`LedgerState` 枚举（代码里 `CLOSED` 是其中一个值）表达 ledger 的状态机。** 通常有 `OPEN` / `CLOSED` / `IN_RECOVERY`。**`IN_RECOVERY` 是「正在修复中」的中间态** —— 此时不可写也不可读全部条目。

**`LedgerHandleAdv` 允许指定 entryId 的写入。** 它的注释说明：`user supplied entryIds. Through this interface Ledger Length may not be accurate while the` —— **意思是「用指定 entryId 时，ledger 的「长度」可能不准」**，因为 entryId 可能不连续（用户跳着写）。**这个注释是要紧的警告：不能用 `getLastAddConfirmed()+1` 当条目数**。

**`LedgerHandleAdv.addEntry(long entryId, ...)` 内部 `return addEntry(entryId, data, 0, data.length)`。** 与普通版同一套写路径，只是 entryId 由外部传入。

**读取 `readEntries` 的语义是「从 firstEntryId 读到 lastEntryId」。** 但实际读取受 LAC 限制 —— **不能读超过 LAC 的条目，因为那些可能还未确认**。这是「脏读防护」的实现。

## 怎么实现的

**读取路径**：`readEntries(first, last, cb, ctx)` → 校验范围（`first <= last <= lastAddConfirmed`）→ 按 entryId 算出「该从哪个 bookie 读」（`DistributionSchedule` 的 `getReadSet`）→ 发读请求 → 收集响应 → 若某个副本数据损坏，尝试其它副本（见 e01 篇的校验）→ 回调返回。

**读的副本选择是「按 entryId 轮转」。** 与写的「按 entryId 轮转 W 个」对称 —— **第 N 条在写时被发到了某 W 个，读时可以从这 W 个里任意选一个**。**默认选第一个存活的**，损坏时换下一个。

**关闭路径**：`close()` → `closeAsync()` → 检查是否已关闭 → 等待在途写入完成 → 更新元数据「closed=true, lastEntryId=当前 LAC」→ 通知 bookie「这个 ledger 不再接受写入」→ 释放资源。

**「通知 bookie」是 fencing 的实际动作。** 元数据更新只是「逻辑标记」，bookie 侧的「拒绝后续写入」才是「物理隔离」。**两者都要做**：只改元数据的话，旧客户端可能仍能写；只通知 bookie 的话，新打开者不知道「已关闭」。

**打开已关闭 ledger 的路径**：`openLedger` → 读元数据 → 发现 `isClosed()` 为 true → 创建「只读句柄」（`LedgerHandle` 的只读模式）→ 此时 `lastAddConfirmed` 就是元数据的 `lastEntryId`。

**打开「打开状态」的 ledger 触发的恢复。** 若元数据显示「未关闭」但实际没有活跃写者（写者崩溃了），打开者会触发「恢复流程」：找出真正的 LAC（读各 bookie 的最后一个条目）、补齐元数据、标记关闭。**这一步是「崩溃后继续使用」的关键**。

**恢复流程要靠「读所有 bookie 的最后条目」。** 因为写者崩溃时可能只写了一部分副本，**必须取「多数副本都有的最大连续 entryId」作为真正的 LAC**。

**`getLastAddConfirmed()` 的 `synchronized` 让「读者判断边界」是原子的。** 若不加锁，读者可能读到「LAC 是 N」但实际 N 的条目还没落地。**这个锁的粒度很小（只读一个 long），开销可接受**。

## 关键取舍

**源码事实：** `volatile long lastAddConfirmed` 与 `lastAddPushed` 是两个不同的值（前者已确认、后者已发出）；`setLastAddConfirmed` / `getLastAddConfirmed` 都带 `synchronized`；新建 ledger 时 `lastAddConfirmed = lastAddPushed = INVALID_ENTRY_ID`；打开已关闭 ledger 时 `lastAddConfirmed = lastAddPushed = metadata.getLastEntryId()`；`close()` 是 `SyncCallbackUtils.waitForResult(closeAsync())`；`closeAsync` 检查 `metadata.isClosed()` 后调 `asyncClose`；`LedgerState.CLOSED`；`LedgerHandleAdv` 的注释警告 `Ledger Length may not be accurate`（因 entryId 可能不连续）。

**架构推论：**

- **LAC 而非「最后写入」定义可见边界，是「写确认」与「读可见」的解耦。** 写入者可以连续发 N 条不等确认（提高吞吐），但读者只能读到已确认的部分。**这个分离让「流水线写入」与「一致性读」共存**。
- **`INVALID_ENTRY_ID` 这个显式哨兵避免了「0 是空还是第一条」的经典歧义。** 任何「可能为空」的 id 字段都应有显式无效值。**主核的 `InvalidTransactionId`、`InvalidBlockNumber` 是同一原则**。
- **fencing 需要「元数据标记 + bookie 侧拒绝」双重动作。** 只做一层都会漏。**这是所有「租约/所有权」机制的通例** —— 逻辑层与物理层都要执行。
- **关闭必须等在途写入完成，否则 LAC 会偏小。** 若不等，读者会漏读最后几条。**代价是「关闭变慢」**（要等最慢的副本），但正确性优先。
- **打开「未关闭」的 ledger 触发恢复，是「崩溃自愈」的核心。** 恢复要「读所有副本找真正的 LAC」—— 因为崩溃时各副本进度可能不同。**这个「打开即恢复」的模式让使用方不必显式触发修复**。
- **`LedgerHandleAdv` 的「长度不准」警告是重要的文档债。** 允许用户指定 entryId 意味着「entryId 可能不连续」，此时 `getLastAddConfirmed()+1` 不等于条目数。**这个坑不写清楚，使用方必然算错**。
- **读的副本选择按 entryId 轮转，与写的轮转对称。** 这让「每个 bookie 都持有大致相同比例的数据」且「读时可从多个副本选」。**对称设计减少了「热点副本」的可能**。

**而有一处主核明显更强：** 主核 `engine/db/` 的 MVCC 可见性判定是**纯内存、无网络、精确到 xid**：`mvcc_visible(xid, snapshot)` 只看事务状态与快照，不涉及「哪个副本有这条数据」。BookKeeper 的 LAC 是**分布式协商的结果**：要等 ack quorum 确认，还要处理「恢复时找真正的 LAC」。**同一个「读者能看到哪些数据」的问题，在主核里是一次内存判断，在 BookKeeper 里是「等确认 + 可能触发恢复」的异步过程。** 主核之所以简单，是因为它只有一个副本、一个事务状态表；BookKeeper 之所以复杂，是因为它有 E 个副本、且写者可能崩溃 —— **「哪个副本的进度是真的」这个问题只有在多副本场景下才存在**。这也是为什么 Pulsar 需要 BookKeeper：它把「多副本的 LAC 协商」封装起来，让消息层只关心「追加 + 读」。

## 源码落点

- `bookkeeper-server/src/main/java/org/apache/bookkeeper/client/LedgerHandle.java` —— 读侧与关闭。`lastAddConfirmed`（`volatile long`）、`lastAddPushed`、`getLastAddConfirmed` / `setLastAddConfirmed`（均 `synchronized`）、`readEntries`（读条目）、`close` / `closeAsync` / `asyncClose`（三段关闭）、`INVALID_ENTRY_ID`（哨兵）、`metadata.isClosed()`（fencing 检查）、`LedgerState.CLOSED`。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/client/LedgerHandleAdv.java` —— 指定 entryId 的子类。`LedgerHandleAdv`、`addEntry(entryId, ...)`，以及「长度可能不准」的注释警告。
- 恢复逻辑：`LedgerRecoveryOp`（与 `LedgerHandle` 同包，负责「打开未关闭 ledger 时找真正的 LAC」）。
- 下游：`bookkeeper-server/src/main/java/org/apache/bookkeeper/proto/PerChannelBookieClient.java` 的读请求（见 e01 篇）。

## 参考

- [Apache BookKeeper 官方文档](https://bookkeeper.apache.org/docs/overview/)
- [BookKeeper 概念：LAC 与恢复](https://bookkeeper.apache.org/docs/getting-started/concepts)
- [BookKeeper 复制与 fencing](https://bookkeeper.apache.org/docs/reference/config)
- [Apache BookKeeper GitHub 仓库](https://github.com/apache/bookkeeper)

## 与主核 / AI 的关系

主核 `engine/db/` 与 BookKeeper 的读/关闭语义代表两种「可见性边界」。对照两者，给 agent 四条工程启示：

1. **先问「可见边界是本地算的还是协商出来的」。** 主核靠 MVCC 快照（本地），BookKeeper 靠 LAC（协商）。**协商出来的边界必然有「等待」和「恢复」两个额外阶段**。
2. **「已发出」与「已确认」必须分开成两个值。** `lastAddPushed` 与 `lastAddConfirmed` 的分离让「流水线写入」与「一致读」共存。**主核的 `xid` 分配与「已提交」也是两个概念**。
3. **fencing 要「逻辑标记 + 物理拒绝」双管齐下。** 只改元数据不够，bookie 也要拒绝。**主核的「连接级锁」与「元数据标记」是同类双保险**。
4. **「打开即恢复」让崩溃自愈对使用方透明。** 代价是打开可能变慢（要读所有副本）。**主核的 WAL 重放也是「打开即恢复」，同一模式**。
