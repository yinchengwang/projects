---
project: bookkeeper
feature: ledger-metadata
title: Ledger 元数据与版本化接口
page_type: feature
schema_version: 1
refs:
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/meta/LedgerManager.java
    symbols: [LedgerManager, createLedgerMetadata]
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/meta/AbstractZkLedgerManager.java
    symbols: [AbstractZkLedgerManager]
---
## 一句话职责

`LedgerManager` 定义 ledger 元数据的读写契约：创建、读取、更新、删除，以及「元数据变更通知」。`AbstractZkLedgerManager` 是 ZooKeeper 后端的抽象基类。元数据描述「这个 ledger 用了哪些 bookie、写到哪、是否已关闭」。它不存条目数据，也不做副本放置决策。

## 机制是什么

**元数据的五个核心字段来自 `LedgerMetadata` 接口。** `getEnsembleSize()` / `getWriteQuorumSize()` / `getAckQuorumSize()`（E/W/A 三元组）、`getLastEntryId()`（最后条目）、`isClosed()`（是否已封存）、`getAllEnsembles()`（全部 ensemble 段）。**这五个字段足以描述一个 ledger 的完整状态**。

**`getLastEntryId` 与 `isClosed` 有明确的联动语义。** 注释写明：`If this ledger is not sealed, it returns -1L`（未封存时 `getLastEntryId` 返回 **-1**）。**这意味着「未关闭的 ledger 没有确定的最后条目」—— 读者不能依赖它**。

**`getAllEnsembles()` 返回 `NavigableMap<Long, ? extends List<BookieId>>`。** **key 是「起始 entryId」，value 是「这一段的 bookie 列表」**。这正是 a01 篇提到的「ensemble 分段替换」的落地：一个 ledger 可以有多个 ensemble 段，每段覆盖一个 entryId 区间。

**`NavigableMap` 而非普通 `Map` 是有意的。** 需要「给定 entryId 找它所在的段」= `floorEntry(entryId)`。**`NavigableMap` 的 `floorEntry` 是 O(log n)**，普通 `Map` 做不到。

**元数据操作全部返回 `CompletableFuture`。** `createLedgerMetadata` / `readLedgerMetadata` / `writeLedgerMetadata` / `removeLedgerMetadata` 都返回 `CompletableFuture`。**异步是因为底层是 ZooKeeper 或 Etcd 这类网络存储**。

**`Versioned<LedgerMetadata>` 是「元数据 + 版本」的封装。** 所有读写都带 `Versioned`。**这是乐观并发的实现基础** —— 写入时带旧版本，版本不匹配则失败重试。

**`writeLedgerMetadata(ledgerId, metadata, version)` 的第三个参数是「期望的旧版本」。** **这就是 CAS（compare-and-swap）**：只有当前版本等于期望版本才写入成功。**多客户端并发修改元数据时，靠这个保证不丢更新**。

**`removeLedgerMetadata(ledgerId, version)` 同样带版本。** **删除也要 CAS** —— 防止「A 在删除，B 刚更新完，A 把 B 的更新一起删了」。

**`registerLedgerMetadataListener(ledgerId, listener)` 是「变更订阅」。** 用于「另一个客户端改了元数据，我要知道」（比如恢复流程中「另一个客户端接管了」）。**这是「分布式协调」的基础能力**。

**`asyncProcessLedgers(processor, finalCb, ctx, concurrency, successCb)` 是「遍历全部 ledger」。** 签名里带 `concurrency` 参数，**说明「遍历可能涉及百万 ledger，必须并发且可控」**。**Auditor（d01 篇）就靠它扫全库**。

**`AbstractZkLedgerManager` 实现 `LedgerManager` 与 `Watcher` 两个接口。** **`Watcher` 是 ZooKeeper 的接口** —— 说明它用 ZK 的 watch 机制实现「元数据变更通知」。

**`private final LedgerMetadataSerDe serDe` 是序列化器。** **元数据在 ZK 里是字节串，需要序列化/反序列化**。**把 serDe 独立出来，让「存储格式」与「存储后端」解耦**。

**ZK 路径的组织是 `/ledgers/<ledgerId>`。** ledgerId 被分段（如 `00/00/00/00`）以避免单目录下文件过多。**这是 ZooKeeper 使用的标准技巧**。

## 怎么实现的

**创建路径**：`createLedgerMetadata(ledgerId, metadata)` → 序列化元数据 → 在 ZK 创建 `/ledgers/<ledgerId>` 节点（`CreateMode.PERSISTENT`）→ 若节点已存在则返回 `LedgerExistsException` → 返回 `Versioned(metadata, version=0)`。

**读取路径**：`readLedgerMetadata(ledgerId)` → ZK 读节点（含 `Stat`）→ 反序列化 → 返回 `Versioned(metadata, version=stat.getVersion())`。**版本来自 ZK 的 `Stat.version`** —— 每次写入 ZK 自动递增。

**写入路径**：`writeLedgerMetadata(ledgerId, metadata, expectedVersion)` → 序列化 → ZK `setData(path, data, expectedVersion)` → **ZK 原子地「检查版本 + 写入」** → 返回新版本。**版本不匹配则抛 `BadVersionException`**。

**更新元数据的典型场景有三个**：关闭 ledger（`isClosed=true, lastEntryId=N`）、ensemble 替换（新增一个段）、恢复（更新 `lastEntryId` 到真实值）。

**关闭时的 CAS 是关键。** 多个客户端可能同时尝试关闭同一 ledger（都以为自己是唯一写者），**只有第一个 CAS 成功，其余失败并意识到「已被别人关闭」**。

**`registerLedgerMetadataListener` 在 ZK 里是 `exists(path, watcher)` + `getData(path, watcher)`。** **ZK 的 watch 是一次性的** —— 触发后要重新注册。**`AbstractZkLedgerManager` 实现 `Watcher` 接口就是为了「在 `process()` 回调里重新注册」**。

**`asyncProcessLedgers` 的实现是「列举 + 并发处理」。** 先列 `/ledgers` 下的所有子节点，再按 `concurrency` 分批处理。**关键点是「列完之后可能还有新 ledger 创建」** —— 需要处理这种竞态（通常是「记录起始点，只处理已存在的」）。

**元数据后端可插拔。** 除 ZK 还有 Etcd（`meta-etcd` 模块）与内存（测试用）。**`LedgerManagerFactory` 是抽象工厂**，按配置创建对应实现。**这让「ZK → Etcd 迁移」成为可能**。

**序列化格式有过演进。** `LedgerMetadataSerDe` 有版本号与兼容逻辑 —— **新版本要能读旧格式**。**这是「元数据格式演进」的必要设计**。

## 关键取舍

**源码事实：** `LedgerManager` 的六个方法全部返回 `CompletableFuture`（异步）；`createLedgerMetadata` / `readLedgerMetadata` / `writeLedgerMetadata` / `removeLedgerMetadata` 都带 `Version` 或返回 `Versioned`；`LedgerMetadata.getLastEntryId()` 在未封存时返回 `-1L`（注释明写）；`getAllEnsembles()` 返回 `NavigableMap<Long, ? extends List<BookieId>>`（key 是起始 entryId）；`asyncProcessLedgers(..., concurrency, ...)` 带并发参数；`AbstractZkLedgerManager implements LedgerManager, Watcher`；持有 `private final LedgerMetadataSerDe serDe`。

**架构推论：**

- **元数据操作全部异步，是因为底层是网络存储。** ZK/Etcd 的延迟是毫秒级，同步会阻塞调用线程。**异步 + `CompletableFuture` 让「打开一个 ledger」可以流水线化**。
- **`Versioned` + CAS 是「多客户端并发改元数据」的唯一正确解法。** 若用「读-改-写」，两个客户端都会以为自己的修改生效。**CAS 让第二个失败，逼它重读重试**。
- **`getLastEntryId()` 在未封存时返回 -1，是「明确的语义边界」。** 读者看到 -1 就知道「这个 ledger 还能写，最后条目不确定」。**若返回 0 或「当前最大」，会被误当成确定值**。
- **`NavigableMap<Long, List<BookieId>>` 的 key 用「起始 entryId」，让「查某条在哪个段」是 `floorEntry`。** 这是「分段范围」的标准表示法。**主核的分区裁剪（`FOR VALUES FROM ... TO ...`）也是同一结构**。
- **`asyncProcessLedgers` 带 `concurrency` 参数，说明「遍历规模」是设计时的第一考虑。** 百万 ledger 串行遍历要几小时。**任何「全量扫描」接口都必须暴露并发度**。
- **ZK watch 是一次性的，`Watcher` 接口的 `process()` 里必须重新注册。** 忘记重新注册 = 「只收到第一次变更」。**这是 ZK 使用中最常见的 bug**。
- **元数据后端可插拔（ZK/Etcd/内存）让「迁移」与「测试」都变容易。** 内存后端让单元测试不必起 ZK。**这是「存储抽象」的价值**。
- **序列化格式的版本兼容是长期维护的必需品。** 若不兼容，升级就要停机。**新旧格式共存的代码量不小，但省不了**。

**而有一处主核明显更强：** 主核 `engine/db/` 的 catalog 是**事务内的一部分**：`catalog_create_table` 与数据插入在同一个 xid 下，提交时一起生效。BookKeeper 的元数据是**独立于数据的网络存储**：`createLedgerMetadata` 是一次 ZK 写、`addEntry` 是一次 bookie 写，**两者没有共同的提交点**。**同一个「创建一个对象」的操作，在主核里是一个事务，在 BookKeeper 里是「ZK 写一次 + 若干 bookie 写若干次」。** 主核之所以能原子，是因为它只有一个存储；BookKeeper 之所以分裂，是因为它「元数据要全局一致（ZK）」而「数据要分布式冗余（bookies）」—— **两个目标的最优存储不同，只能分开**。这也是为什么 BookKeeper 必须有「恢复流程」：分离存储必然产生「元数据与数据不一致」的窗口。

## 源码落点

- `bookkeeper-server/src/main/java/org/apache/bookkeeper/meta/LedgerManager.java` —— 元数据契约。`LedgerManager`（接口）、`createLedgerMetadata` / `readLedgerMetadata` / `writeLedgerMetadata` / `removeLedgerMetadata`（四个 CRUD，均 `CompletableFuture` + `Versioned`）、`registerLedgerMetadataListener` / `unregisterLedgerMetadataListener`（变更订阅）、`asyncProcessLedgers`（全量遍历，带 `concurrency`）。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/meta/AbstractZkLedgerManager.java` —— ZK 后端基类。`AbstractZkLedgerManager implements LedgerManager, Watcher`、`serDe`（序列化器）。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/client/api/LedgerMetadata.java` —— 元数据结构接口。`getEnsembleSize` / `getWriteQuorumSize` / `getAckQuorumSize` / `getLastEntryId`（未封存返回 -1）/ `isClosed` / `getAllEnsembles`（`NavigableMap<Long, List<BookieId>>`）。
- 相关：`LedgerMetadataSerDe`（序列化）、`LedgerManagerFactory`（后端工厂）、`LedgerMetadataListener`（监听器接口）、`Versioned` / `Version` / `LongVersion`（版本化封装）。

## 参考

- [Apache BookKeeper 官方文档](https://bookkeeper.apache.org/docs/overview/)
- [BookKeeper 元数据存储](https://bookkeeper.apache.org/docs/reference/metadata)
- [Apache BookKeeper GitHub 仓库](https://github.com/apache/bookkeeper)
- [BookKeeper Ledger 元数据格式](https://bookkeeper.apache.org/docs/getting-started/concepts)

## 与主核 / AI 的关系

主核 `engine/db/` 与 BookKeeper 的元数据层代表两种「元数据存储」设计。对照两者，给 agent 四条工程启示：

1. **先问「元数据与数据是否同一存储」。** 主核同（catalog 与数据同 pager、同事务）；BookKeeper 不同（ZK 存元数据、bookie 存数据）。**不同存储必然产生「不一致窗口」，必须有恢复机制**。
2. **`Versioned` + CAS 是并发改元数据的唯一正确解法。** 「读-改-写」会丢更新。**主核的行锁是另一种解法**（悲观），CAS 是乐观 —— 选择取决于「冲突频率」。
3. **「未封存返回 -1」这类显式语义边界必须写进文档。** 把「不确定」用哨兵值表达，比返回「看起来合理的值」安全得多。
4. **`NavigableMap<起始id, 段>` 是「分段范围」的标准结构。** 主核的分区、时间线、段管理都用得上。**`floorEntry` 查「属于哪段」是 O(log n)**。
