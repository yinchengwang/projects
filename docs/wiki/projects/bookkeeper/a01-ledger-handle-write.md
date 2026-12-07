---
project: bookkeeper
feature: ledger-handle-write
title: LedgerHandle 的追加写与 quorum
page_type: feature
schema_version: 1
refs:
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/client/LedgerHandle.java
    symbols: [LedgerHandle, addEntry, getCurrentEnsemble]
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/client/BookKeeper.java
    symbols: [BookKeeper, createLedger, openLedger]
---
## 一句话职责

`LedgerHandle` 是客户端对一个已打开 ledger 的句柄：它负责追加条目、按 ensemble 与 write/ack quorum 参数决定「写到哪几个 bookie」、等待足够多的确认后返回。它不负责服务端落盘（那是 `Journal` 与 `EntryLogger`），也不负责元数据持久化。

## 机制是什么

**ledger 是「只能追加的字节序列」，条目按 entryId 顺序编号。** `addEntry(byte[] data)` 返回 `long` —— 就是这次写入的 entryId。**追加语义意味着「没有更新、没有删除单个条目」**，只能整条 ledger 删除。

**三个数值决定一个 ledger 的冗余模型。** `ensembleSize`（E，参与者数量）、`writeQuorumSize`（W，每条写几份）、`ackQuorumSize`（A，等几个确认）。**约束是 `A <= W <= E`**。典型配置 `E=3, W=3, A=2` —— **容一个 bookie 挂掉仍可写**（等 2 个确认，第 3 个可以慢）。

**`getCurrentEnsemble()` 返回「当前这一段用哪些 bookie」。** 注意 `LedgerHandle` 的写入路径里是 `getCurrentEnsemble()` 而**不是固定的 ensemble** —— 说明 ledger 的 ensemble 会「分段替换」。**当某个 bookie 失败时，新的一段 ensemble 会换掉它**，已写入的历史条目仍留在旧 ensemble 上。

**写入是「按 write set 分发」，不是「发给所有 E 个」。** `PendingAddOp` 里 `for (int i = 0; i < lh.distributionSchedule.getWriteQuorumSize(); i++) sendWriteRequest(ensemble, lh.distributionSchedule.getWriteSetBookieIndex(entryId, i))` —— **只发 W 个副本**。**`DistributionSchedule` 决定「第 entryId 条该发给哪 W 个」**。

**这个分发的意义是「轮转」：** 若每条都发给前 W 个 bookie，序号靠后的 bookie 会永远空闲。**轮转让负载均匀分布到 E 个上**，同时保证任何 W 个里总有一个最新副本。

**确认的判定用 `AckSet`。** `PendingAddOp` 持有 `DistributionSchedule.AckSet ackSet` 与 `int pendingWriteRequests`。每收到一个成功响应就 `ackSet.completeBookieAndCheck(bookieIndex)`，**返回 true 表示已达到 ack quorum**。**`AckSet` 内部记录「已确认了哪几个 bookie」**。

**失败的处理是「记入 addEntrySuccessBookies 再判断」。** 代码里有 `if (addEntrySuccessBookies.size() >= lh.getLedgerMetadata().getAckQuorumSize())` —— **即使部分 bookie 失败，只要成功数够 A 就算这次写入成功**。

**`pendingWriteRequests` 是「还未响应的请求数」。** 每次发送 `++pendingWriteRequests`，每次响应 `--pendingWriteRequests`。**它归零时表示「所有 W 个都回应了」（无论成功失败）** —— 此时若成功数 < A 则整次写入失败。

**`BookKeeper.createLedger` / `openLedger` 是句柄的来源。** `createLedger` 分配 ledgerId、选初始 ensemble、写元数据；`openLedger` 打开已有 ledger（可能只读）。**`BookKeeper` 是客户端的「连接池 + 元数据客户端」**。

**`addEntry` 有多个重载，全部收敛到 `addEntry(data, offset, length)`。** 最外层 `addEntry(byte[] data)` 直接 `return addEntry(data, 0, data.length)`。**这是「统一实现、多层便捷签名」的典型做法**。

**同步与异步两套接口并存。** `addEntry` 是同步（内部用 `SyncAddCallback` 等待），`asyncAddEntry` / `appendAsync` 返回 `CompletableFuture`。**`appendAsync` 的实现是 `SyncAddCallback callback = new SyncAddCallback(); asyncAddEntry(...); return callback;`** —— 说明底层只有异步，同步是「创建 Future 再等」。

## 怎么实现的

**写入路径全貌**：`addEntry(data, 0, data.length)` → 分配 entryId（当前 `lastAddConfirmed + 1` 或 `pendingAddOps` 序号）→ `PendingAddOp.create(this, clientCtx, getCurrentEnsemble(), data, writeFlags, cb, ctx)` → `doAsyncAddEntry(op)` → 按 `distributionSchedule.getWriteSetBookieIndex(entryId, i)` 逐个发到 W 个 bookie → 收集响应更新 `ackSet` → 达到 A 时完成回调。

**`PendingAddOp.create` 是「一次写入的状态容器」。** 它持有 ackSet、pendingWriteRequests、成功列表、回调。**每次写入一个新实例，避免共享状态**。

**entryId 的分配要保证「严格顺序」。** 并发的多次 `addEntry` 必须拿到递增且不重叠的 entryId。**实现上靠「按顺序排队」**（`pendingAddOps` 是有序队列），不是简单原子自增 —— 因为「分配了但写失败的条目」需要特殊处理。

**超时是「每个请求单独计时」。** 发到每个 bookie 的写请求有自己的超时；超时视为失败。**因此 `pendingWriteRequests` 不一定等到「全部响应」，超时也会递减**。

**连接层用 `PerChannelBookieClient`（见 e01 篇）。** `LedgerHandle` 不直接管 socket，它通过 `clientCtx.getBookieClient()` 拿到连接客户端。**这个分层让「quorum 逻辑」与「网络细节」解耦**。

**ensemble 变更在写入过程中可能发生。** 若某 bookie 连续失败，客户端会触发「ensemble 替换」：关闭当前 ensemble 段，用新的 bookie 组成新段。**此时 entryId 仍连续，但「第 N 条在哪个 ensemble 上」需要靠元数据记录**。

**`LedgerHandleAdv` 是「允许指定 entryId」的子类。** 普通 `LedgerHandle` 的 entryId 由客户端内部递增；`LedgerHandleAdv` 允许调用方传 entryId（`addEntry(long entryId, byte[] data)`）。**用于「幂等重试」场景** —— 重试用同一个 entryId 就不会产生重复。

## 关键取舍

**源码事实：** `addEntry(byte[] data)` 返回 `long` 即 entryId；写入按 `distributionSchedule.getWriteSetBookieIndex(entryId, i)` 只发 W 个（`for i < getWriteQuorumSize()`）；`PendingAddOp` 用 `AckSet ackSet` + `int pendingWriteRequests` 判完成；成功判定是 `addEntrySuccessBookies.size() >= getAckQuorumSize()`；`getCurrentEnsemble()` 说明 ensemble 分段可替换；`appendAsync` 用 `SyncAddCallback` 包装 `asyncAddEntry`（底层只有异步）；`LedgerHandleAdv` 允许指定 entryId。

**架构推论：**

- **W < E 的「写副本」轮转，是「冗余 + 负载均衡」的组合。** 若每条写全部 E 个，冗余最高但写放大 E 倍；若只写 W 个且轮转，冗余相同（任意 W 个里有一个最新）但写放大只有 W。**代价是「读时要可能需要读多个副本才能找到最新」**。
- **A < W 让「慢 bookie 不阻塞写入」。** 等 A 个确认就返回，剩下的 W-A 个可以慢慢来。**这让「个别 bookie 抖动」不影响延迟**，代价是「A 个确认后若其余全失败，那条数据实际只有 A 份」。
- **ensemble 分段替换是「不停机容忍节点故障」的关键。** 一个 bookie 挂了，不是「整个 ledger 不可写」，而是「新的一段换掉它」。**代价是元数据要记录「每段覆盖哪些 entryId 范围」**。
- **entryId 严格顺序是「读的正确性」前提。** 读者按 entryId 顺序读，若中间有空洞就无法判断「是还没写还是永久丢失」。**顺序 + LAC（最后确认条目）共同定义了「可读边界」**。
- **底层只有异步、同步是包装，是正确的分层。** 若只有同步，异步接口就得「起线程池」，浪费资源。**反过来（只有异步 + 包装成同步）是自然的**，主核的异步 IO 也是这个模式。
- **`LedgerHandleAdv` 的「指定 entryId」解决幂等重试。** 失败重试时若 entryId 由客户端自增，重试会写入两条（不同 id）；指定 id 则重试是幂等的。**这个能力在「至少一次投递」的上层（如 Pulsar）里很重要**。
- **`pendingWriteRequests` 与 `ackSet` 两个状态是必要的。** 前者判「是否全部有回应」（含超时），后者判「成功数是否够 A」。**只有其中一个都无法正确处理「部分成功部分失败」**。

**而有一处主核明显更强：** 主核 `engine/db/` 的写入是**单点、单事务、有明确持久性边界**：`db_insert` 写进页（在 buffer pool 里）+ 追加 WAL，返回时数据已对当前事务可见。BookKeeper 的 `addEntry` 要处理：分发到 W 个 bookie、等 A 个确认、可能触发 ensemble 替换、可能超时重试、entryId 严格排序。**同一个「写入一条数据」的操作，在主核里是一次函数调用（几百纳秒到几微秒），在 BookKeeper 里是一次分布式写入（毫秒级，取决于最慢的 A 个 bookie）。** 主核之所以快，是因为它假设「磁盘是本地的、可靠的」；BookKeeper 之所以慢，是因为它假设「bookie 会挂」—— 而「容忍节点故障」的代价就是「等网络确认」。**这是 Pulsar 选 BookKeeper 做存储层的根本原因**：它把「副本一致性」从消息系统里剥离出来，让 Pulsar 的 broker 可以无状态。

## 源码落点

- `bookkeeper-server/src/main/java/org/apache/bookkeeper/client/LedgerHandle.java` —— 客户端句柄。`LedgerHandle`（类本身）、`addEntry`（多个重载，收敛到 `(data, offset, length)`）、`appendAsync`（返回 `CompletableFuture`）、`getCurrentEnsemble`（当前 ensemble 段）、`readEntries` / `close` / `getLastAddConfirmed`（见 a02 篇）。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/client/PendingAddOp.java` —— 单次写入的状态。`PendingAddOp`、`ackSet`、`pendingWriteRequests`、`addEntrySuccessBookies`、`sendWriteRequest`。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/client/BookKeeper.java` —— 客户端门面。`BookKeeper`、`createLedger`、`openLedger`。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/client/LedgerHandleAdv.java` —— 允许指定 entryId 的子类。
- 分发策略：`DistributionSchedule`（`getWriteSetBookieIndex` / `getAckSet`，与 `LedgerHandle` 同包）。

## 参考

- [Apache BookKeeper 官方文档](https://bookkeeper.apache.org/docs/overview/)
- [BookKeeper 概念：Ledger 与 Quorum](https://bookkeeper.apache.org/docs/getting-started/concepts)
- [Apache BookKeeper GitHub 仓库](https://github.com/apache/bookkeeper)
- [BookKeeper 复制模型](https://bookkeeper.apache.org/docs/reference/config)

## 与主核 / AI 的关系

主核 `engine/db/` 与 BookKeeper 的 `LedgerHandle` 代表两种「写入持久性」的实现。对照两者，给 agent 五条工程启示：

1. **先问「写入要等谁」。** 主核等本地 fsync，BookKeeper 等 A 个远端 bookie 确认。**等待对象决定了延迟下界与故障模型** —— 等本地是「毫秒级」，等网络是「十毫秒级且受最慢者影响」。
2. **E/W/A 三元组是「冗余、写放大、延迟」的显式旋钮。** 同一套代码可以配出「高冗余高延迟」或「低冗余低延迟」。**主核若有类似参数（如 `synchronous_commit`、`wal_level`），也应显式暴露这层权衡**。
3. **底层只有异步，同步是包装。** 这个分层让「批量异步写」不必额外线程。**主核的异步 IO 路径同理**。
4. **ensemble 分段替换让「节点故障不停服」成为可能。** 代价是元数据要记「每段覆盖哪些 entryId」。**主核若做「表空间迁移」，同样需要「分段 + 元数据记录范围」**。
5. **幂等重试需要「客户端指定标识」。** `LedgerHandleAdv` 允许指定 entryId。**主核若有「重试可能重复」的写入路径（如外部导入），同样应支持「幂等键」**。
