---
project: janusgraph
feature: consistent-key-protocol
title: 写—等待—读回的一致键锁与 ID 申请
page_type: feature
schema_version: 1
refs:
  - path: janusgraph-core/src/main/java/org/janusgraph/diskstorage/locking/consistentkey/ConsistentKeyLocker.java
    symbols: [ConsistentKeyLocker, lockWait, lockRetryCount, AbstractLocker]
  - path: janusgraph-core/src/main/java/org/janusgraph/diskstorage/idmanagement/ConsistentKeyIDAuthority.java
    symbols: [ConsistentKeyIDAuthority, blockClaimLocks, partitionBitWidth, rollbackWaitTime]
  - path: janusgraph-core/src/main/java/org/janusgraph/graphdb/idmanagement/IDManager.java
    symbols: [IDManager, getPartitionId, getVertexID, getSchemaId]
---
## 一句话职责

在只保证「单行强一致」的键值后端上，用「写一列 → 等待 → 读回判定谁先」的协议实现跨进程的排他锁和全局唯一 ID 块分配。

## 机制是什么

JanusGraph 面向 Cassandra/HBase 这类后端，它们只承诺「同一行的读改写有序」，不承诺跨行事务。于是 JanusGraph 自己实现了一层**一致键（consistent key）协议**——同一套思路既用来加锁，也用来申请 ID 块。

`ConsistentKeyLocker` 的类注释用 7 步写清了锁协议：

1. 往锁表里写一列，key = `KeyColumn.getKey() + getColumn()`，column = **纳秒时间戳 + 进程 rid**，value = 单字节 0（保留未用）；
2. 如果写失败或耗时超过 `lockWait`，用更新的时间戳重试，超过重试次数就放弃；
3. 等到「成功写的时间戳 + lockWait」过去；
4. 读回该 key 的所有列；
5. 丢弃时间戳早于 `lockExpire` 的列；
6. **如果自己的列是第一列，或前面的列都是自己的 rid，就获得锁**；否则失败；
7. 释放时删掉自己的列。

核心洞察是：**「谁先写」由列的字节序决定，而列序由后端保证一致**。注释还专门解释了锁列为什么是「8 字节时间戳 + 变长 rid」以及上下界为什么取 1 字节零 / 17 字节全一——因为「一个字节全为 1 在 UTF-8 中非法」，所以第 9 字节必有零位，能保证上界一定排在真实 rid 之前。

**进程内和进程间是两层锁。** `AbstractLocker` 用 `LocalLockMediator` + `java.util.concurrent` 保证同一 JVM 内每个 `KeyColumn` 只有一个线程持有； mediator 无法跨进程通信，所以才有上面那套写读协议。`rid` 只在进程级唯一，所以两层缺一不可——注释写得很清楚：没有 mediator，两个线程写同样 rid 就无法区分。

`ConsistentKeyIDAuthority` 用同样手法分配 ID 块：往 ID 表的某个分区行写「8 字节 counter + 8 字节时间戳 + rid/uid」（≥17 字节），等待 `ids.authority.wait-time`，再读回判定自己的申请是否最早。注释开头的总结是：「ID blocks are allocated by first applying for an id block, waiting for a specified period of time and then checking that the application was the first received for that particular id block.」

## 怎么实现的

**ID 是分层的位模式，不是自增整数。** `IDManager` 的类注释画了一整张 bit mask 表：`0` 是用户顶点，`000` 是普通顶点，`010` 是分区顶点，`100` 是不可变顶点（TTL），`1` 是不可见，`01` 是模式顶点，`00101` 是属性键，`10101` 是边标签……**ID 的高位编码了元素的种类**，所以读到一个 ID 就能判断「这是顶点还是属性键、是否分区、是否系统类型」，无需查表。`getPartitionId(long)`、`getVertexID(count, partition, type)`、`getSchemaId(type, count)` 就是这套编码的构造器。`IDHandler` 进一步把「关系类型 + 方向」压进 3 位前缀：`DirectionID` 的 `PROPERTY_DIR = 0`、`EDGE_OUT_DIR = 2`、`EDGE_IN_DIR = 3`，配合 `PREFIX_BIT_LEN = 3` 写进列头。

**ID 分配是「块申请 + 本地池」。** `ConsistentKeyIDAuthority` 向后端申请的是一段 ID 块（block），本地 `IDPool.nextID()` 从块里逐个发。这样跨进程的 consistent-key 协议只在块耗尽时跑一次，而不是每个顶点跑一次。`blockClaimLocks` 是一个 `ConcurrentMap<Long, ClaimLock>`，按分区 + 命名空间做细粒度互斥——注释解释：同一进程内两个线程同时申请同一分区同一时间戳会写相同 claim、都拿到块，所以每个分区/命名空间一把锁；不同分区的行互不干扰，可以并行等待。

**回滚与清理是协议的一部分。** `ConsistentKeyIDAuthority` 有 `ROLLBACK_ATTEMPTS = 5`、`rollbackWaitTime = 200ms`，以及 `LOWER_SLICE = zeroBuffer(1)` / `UPPER_SLICE = oneBuffer(17)`——1 字节零排在任何真实 ID 列之前，17 字节全一排在其后，保证切片扫描覆盖所有 claim。锁侧有 `LockCleanerService` 专门清理过期锁列，否则崩溃进程的锁会永远留着。

## 关键取舍

**源码事实：** `ConsistentKeyLocker` 类注释列出完整的 7 步 I/O 序列，并解释锁列为「8 字节 timestamp + 变长 rid」、上界取 17 字节全一是因为「a byte with all bits set is illegal」在 UTF-8 中；字段有 `lockWait`、`lockRetryCount`、`cleanerService`；`AbstractLocker` 用 `LocalLockMediator` 做进程内仲裁；`ConsistentKeyIDAuthority` 的 ID 列是「8 字节 counter + 8 字节 timestamp + 变长 rid/uid」，`blockClaimLocks` 是按分区的细粒度锁，`rollbackWaitTime = 200ms`、`ROLLBACK_ATTEMPTS = 5`；`IDManager` 的位模式注释定义了 UserVertex / NormalVertex / PartitionedVertex / UnmodifiableVertex / 模式顶点等编码。

**架构推论：** **「用时间做序、用 rid 做身份」是在弱一致性后端上造锁的最小协议。** 它不依赖后端的事务，只依赖行内列序一致——把一致性要求压到了最低。

**架构推论：** **等待时间是协议的一部分，不是性能调优。** `lockWait` 既防「写还没被别的进程看到就判定」，又决定失败检测延迟；调小会破坏正确性。

**架构推论：** **把元素种类编进 ID 高位，是零存储的元数据。** 代价是 ID 不再是连续整数，且位宽一旦定下就很难扩展。

**架构推论：** **块分配把昂贵的全局协议摊薄。** 只有当本地 ID 池耗尽才走一次 consistent-key 申请，这是「批量申请 + 本地消费」的经典模式。

**而有一处主核明显更强：** 主核 `engine/db/` 的 `txn/lock.c` / `txn/mvcc.c` 用进程内的闩锁和 xid 顺序直接给出确定性互斥与可见性，`wal/wal.c` 用 LSN 保证提交顺序——**不需要「写、睡一会儿、再读回猜谁赢了」这种基于时钟的判定**。JanusGraph 的协议正确性依赖各进程时钟大致同步与等待时间足够长，在时钟漂移或 GC 停顿下存在理论风险；主核的锁与 LSN 是因果序，不依赖物理时钟。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `janusgraph-core/src/main/java/org/janusgraph/diskstorage/locking/consistentkey/ConsistentKeyLocker.java` | `ConsistentKeyLocker` | 跨进程一致键锁：写列—等待—读回判定 |
| 同上 | `lockWait` / `lockRetryCount` | 写入生效等待与重试上限 |
| 同上 | `AbstractLocker` | 进程内 mediator 仲裁的抽象基类 |
| `janusgraph-core/src/main/java/org/janusgraph/diskstorage/idmanagement/ConsistentKeyIDAuthority.java` | `ConsistentKeyIDAuthority` | 用同一协议申请全局唯一 ID 块 |
| 同上 | `blockClaimLocks` | 按分区/命名空间的细粒度申请锁 |
| 同上 | `rollbackWaitTime` / `partitionBitWidth` | 回滚等待与分区位宽 |
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/idmanagement/IDManager.java` | `IDManager` | 顶点/模式 ID 的位模式编码 |
| 同上 | `getPartitionId` / `getVertexID` / `getSchemaId` | ID 构造与解析 |

## 参考

- [JanusGraph 一致性文档](https://docs.janusgraph.org/storage/backend/consistency/)
- [JanusGraph 源码仓库](https://github.com/JanusGraph/janusgraph)
- [Bigtable 论文](https://research.google/pubs/pub27898/)

## 与主核 / AI 的关系

**其一，时钟序 vs 因果序。** 主核 WAL 的 LSN 是严格的因果顺序，JanusGraph 的一致键协议用纳秒时间戳做序、靠 `lockWait` 抵消时钟与传播延迟。**前者在单进程内确定，后者在分布式下务实。**

**其二，进程内 + 进程间双层锁 vs 单一闩锁。** `AbstractLocker` 的 mediator 加 `ConsistentKeyLocker` 的写读，对应主核 latch + MVCC 的组合，但主核不需要跨进程协调。

**其三，ID 位模式 vs 顺序 OID。** 主核 xid 是单调递增整数，JanusGraph 的顶点 ID 高位带元素类型/分区信息——**一个便于路由，一个便于判定类型**。

**其四，块分配 vs 单条 WAL 记录。** `IDPool.nextID()` 本地发号、耗尽才走全局协议；主核的事务 ID 直接来自全局计数器。

**其五，过期锁清理 vs 事务结束自动释放。** `LockCleanerService` 处理崩溃遗留，主核靠 latch 的 RAII 配对释放。

对 agent 工程有五条启示：

**一，弱一致性环境下用「写—等—读回」判定先者**，比要求强一致后端更可移植。

**二，等待时间是正确性参数**，不能当性能旋钮随意调。

**三，全局稀缺资源用批量申请 + 本地池**，能摊薄协调成本。

**四，把种类编进 ID 高位**，让下游无需查表即可路由——但要预留位宽。

**五，任何带租约的锁都要配清理服务**，否则崩溃留下的锁会永久污染系统。
