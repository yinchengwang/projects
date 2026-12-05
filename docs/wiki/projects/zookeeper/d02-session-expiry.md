---
project: zookeeper
feature: session-expiry
title: 会话跟踪与分桶过期
page_type: feature
schema_version: 1
refs:
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/SessionTrackerImpl.java
    symbols: [SessionTrackerImpl, createSession, touchSession, setSessionClosing, sessionExpiryQueue, initializeNextSessionId]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/ExpiryQueue.java
    symbols: [ExpiryQueue, update, poll, expiryMap, nextExpirationTime]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/SessionTracker.java
    symbols: [SessionTracker, createSession, touchSession, isTrackingSession]
---
## 一句话职责

`SessionTrackerImpl` 管三件事：给新连接分配全局唯一的 session id、在每次请求时把该会话的超时时间往后推、以及在一个后台线程里定期把已经过期的会话挑出来交给上层清理。它不负责删除临时节点（那是 `DataTree.killSession` 的事），也不负责客户端的重连握手（那是 `ZooKeeperServer` 与 `NIOServerCnxn` 的事）。

## 机制是什么

**核心数据结构是「按到期时间分桶」的 `ExpiryQueue`。** 它不是给每个会话存一个绝对到期时间戳再排序，而是把时间轴切成固定宽度的桶（默认 `expirationInterval = tickTime`，通常 2000ms），每个桶里挂一个 `Set<Long>`（会话 id 集合）。`ExpiryQueue` 内部维护 `expiryMap: ConcurrentHashMap<Long, Long>`（会话 → 下次到期时间）与 `elemMap: ConcurrentHashMap<Long, Set<Long>>`（到期时间 → 会话集合）。要判断"哪些会话过期了"，只需看时间戳最小的那个桶，而不必遍历全部会话。

**时间戳被向上取整到桶边界。** `update(sessionId, timeout)` 计算的不是 `now + timeout`，而是 `nextExpirationTime = now + timeout` 再对齐到桶的整数倍（`(nextExpirationTime / expirationInterval + 1) * expirationInterval`）。这个「向上取整」让所有落在同一桶内的会话共享同一个到期时刻，代价是最多提前一个 tick 触发，收益是桶的数量有界（≈ 最大超时 / tick），内存可控。

**续约会把人从旧桶挪到新桶。** `ExpiryQueue.update` 先查 `expiryMap` 拿到旧的到期时间，若与新的相同就直接返回（绝大多数请求都是这种情况，属于快路径）；不同则从旧桶的 `Set` 里 `remove`，再 `add` 到新桶。**注意这里没有加全局锁** —— 两个并发 `update` 同一会话时理论上可能产生"旧桶里残留"的短暂不一致，但因为 `poll` 时还会二次校验 `expiryMap` 里的实际值，残留不会导致误杀。

**`sessionExpiryQueue.poll()` 返回的是「一个桶的全部会话」。** 它取 `elemMap` 里时间戳最小的键，若该键 `<= now` 就把整个 `Set` 摘下来返回。调用方（`SessionTrackerImpl` 的 `ExpireThread`）对返回的每个会话再逐个判断：若 `isClosing` 或已不在 `sessionExpiryQueue` 里就跳过，否则调 `setSessionClosing` 并交给 `ZooKeeperServer.expire`。

**session id 是「时间戳 + 机器号」拼出来的。** `initializeNextSessionId(long id)` 的做法是：高 8 位放 `serverId`，中间 48 位放 `System.currentTimeMillis()` 左移若干位，低位留空给自增。这样不同机器在同一毫秒内生成的 id 也不会撞（因为机器号不同），而同一机器上即使时钟回拨，只要 `nextSessionId` 的自增计数没耗尽也不会重号。

## 怎么实现的

**`SessionTrackerImpl` 继承 `ZooKeeperCriticalThread`，是一个死循环的守护线程。** `run()` 的主循环是：`expireSessions()` → `Thread.sleep(expirationInterval / 2)`。**取一半间隔是刻意的** —— 保证即使某一轮处理慢了，下一轮也还有机会在会话真正超时后不久就发现它，不会因为「刚好错过桶边界」而多等一整个 tick。

**`touchSession(sessionId, timeout)` 是续约入口，但它的返回值很关键。** 它返回 `boolean`：`true` 表示这个会话**第一次**出现在 `expiryQueue` 里（即新建），`false` 表示已经存在（续约）。`ZooKeeperServer.processPacket` 就用这个返回值区分"新会话需要注册"与"老会话只需续约"。**这个返回值的语义被注释明确标注为"很重要"**，因为早期版本曾因为忽略它导致会话重复创建。

**`expireSessions()` 内部有两层过滤。** 第一层是 `sessionExpiryQueue.poll()` 给出的候选集；第二层是对每个候选查 `sessionExpiryQueue.getExpiryTime(sessionId)`，若返回 `-1`（说明已被别的线程移走）就跳过。**为什么要第二层？** 因为 `poll` 摘下桶之后、逐个处理之前，另一个线程可能刚对这个会话做了 `touchSession` 把它挪到新桶（这个会话的旧桶条目还在返回的 Set 里）。第二层校验就是为了避免误杀正在活跃的会话。

**`ExpiryQueue.poll()` 有 150ms 的最小等待阈值。** 若最小时间戳距现在不足 `EXPIRATION_INTERVAL / 2`（更准确地说代码里是一个小的容忍窗口），`poll` 会 `sleep` 一小段再重试，避免在桶边界附近空转。这个细节说明设计者对 CPU 占用很敏感 —— 因为 `ExpireThread` 是个常驻线程，空转成本会被放大。

**`setSessionClosing(sessionId)` 是「标记待关闭」。** 它不立即删会话，而是往 `SessionTrackerImpl` 的 `closingSessions` 集合里加一条。后续的过期判定看到这个标记就直接判过期（不再看时间），但客户端仍可在标记后、真正过期前完成重连。**这个两阶段设计是为了容忍网络抖动**：服务端已决定放弃该会话，但客户端的重连请求可能还在路上。

**关闭路径在 `ZooKeeperServer.expire()`。** 它先 `submitRequest` 一条 `closeSession` 事务（走正常事务流程，因此会进日志、会被复制），成功后由 `DataTree.killSession` 删临时节点、`SessionTrackerImpl.removeSession` 摘除跟踪。**注意顺序**：先提交事务、后摘跟踪，否则若事务失败，会话就已经不在跟踪表里了，永远不会被再次处理。

## 关键取舍

**源码事实：** `ExpiryQueue` 用 `expiryMap`（会话 → 到期时间）与 `elemMap`（到期时间 → 会话集合）两张 map 实现分桶，`update` 把时间向上取整到 `expirationInterval` 的整数倍，`poll` 取最小时间戳的桶；`SessionTrackerImpl` 是 `ZooKeeperCriticalThread` 的子类，主循环 `expireSessions()` 后 `sleep(expirationInterval / 2)`；`touchSession` 返回 boolean 表示是否新建；`expireSessions` 对 `poll` 的候选集做第二层 `getExpiryTime != -1` 校验；`setSessionClosing` 只加标记不立即删；`initializeNextSessionId` 用「机器号 + 时间戳」拼接；`ZooKeeperServer.expire` 先提交 `closeSession` 事务再摘跟踪。

**架构推论：**

- **分桶的本质是用「精度」换「可预测的内存与 CPU」。** 精确实现应为每个会话维护绝对到期时间并放进按时间排序的结构（如最小堆），`poll` 就是取堆顶。但最小堆在「频繁续约」场景下每次 `update` 都是 O(log n) 且涉及结构调整；分桶的 `update` 是 O(1)（改两张 map），代价是到期检测精度退化为一个 tick。ZooKeeper 的 `tickTime` 默认 2 秒、会话超时通常 10-40 秒，牺牲 2 秒精度完全可接受 —— **但如果场景要求亚秒级会话超时，这个结构就必须换掉**。
- **「两阶段关闭」是把网络不确定性编码进状态机。** `setSessionClosing` 不立即删、`killSession` 走正常事务 —— 这个设计承认了「服务端决定」与「客户端收到」之间存在时间差。相比之下，如果直接删跟踪再通知客户端，一旦通知丢失，客户端会带着一个"服务端认为已死"的会话继续发请求，且永远不会被清理（因为跟踪表里已经没有了）。
- **session id 的构造决定了它能在多大规模下不出错。** 「机器号 + 时间戳 + 自增」的组合保证了跨机不撞（机器号不同）、同机不撞（自增兜底）、时钟回拨也不撞（自增兜底）。代价是 id 不可读、且机器号只有 8 位（最多 255 台）。**如果集群规模超过 255 台，这个方案就会开始产生重复 id** —— 这是一个通过常量硬编码在代码里的容量上限。
- **`expireSessions` 的第二层校验是必要开销，不是冗余。** 它解决的问题是「候选集是快照，处理时状态已变」。任何「先批量取出候选、再逐个处理」的设计都必须有这一层，否则在并发续约场景下会误杀活会话 —— 而误杀会话意味着误删临时节点，可能引发下游的连锁故障。
- **`ExpireThread` 取半间隔睡眠，是对「桶边界错过」的廉价防御。** 若按整间隔睡，最坏情况是「会话在桶边界后 1ms 过期，但线程刚睡下」，实际延迟接近 2 个 tick。取半间隔把最坏延迟压到 1.5 个 tick，代价是线程唤醒次数翻倍 —— 对一个每 1 秒醒一次的线程，这个代价可以忽略。
- **关闭路径「先事务后摘表」的顺序是崩溃安全的必要条件。** 若反过来（先摘表再提交事务），一旦提交失败或进程崩溃，会话既不在跟踪表里、临时节点也没删 —— 这部分状态永远无法被后续的 `expireSessions` 发现，成为泄漏。**这类顺序依赖是 ZooKeeper 里反复出现的模式，也是 agent 改这类代码时最容易出错的地方。**

**而有一处主核明显更强：** 主核 `engine/db/` 的连接/事务生命周期与数据可见性**同源**：`xid` 显式传参、`mvcc_visible` 在 `txn/` 一处判定、`latch_lock/latch_unlock` 成对、WAL 与数据页共用同一个事务边界 —— 也就是说「这个会话/事务是否还有效」与「它对数据的修改是否可见」是同一个判断。ZooKeeper 把这条链拆成：`SessionTrackerImpl` 判过期 → `ZooKeeperServer.expire` 提交 `closeSession` 事务 → `CommitProcessor` 等 quorum → `DataTree.killSession` 删临时节点 → `ephemerals` 表维护反向索引；**「会话死了」与「它的临时节点消失」之间存在一个异步窗口**，客户端在这个窗口里读到的可能是「会话已死但仍能看到临时节点」的中间态。主核如果要支持类似的"连接级临时资源"，因为事务与 latch 同源，可以在一次 `latch` 内完成「标死 + 清理 + 可见性切换」，不需要三段异步。

## 源码落点

- `zookeeper-server/src/main/java/org/apache/zookeeper/server/SessionTrackerImpl.java` —— 会话跟踪主体。`createSession` / `touchSession` / `setSessionClosing` / `removeSession` 四个方法构成完整生命周期；`sessionExpiryQueue` 字段是 `ExpiryQueue` 实例；`initializeNextSessionId` 是 id 生成算法；内部类 `ExpireThread` 是后台过期检测线程。
- `zookeeper-server/src/main/java/org/apache/zookeeper/server/ExpiryQueue.java` —— 分桶过期队列。`expiryMap`（会话 → 到期时间）、`elemMap`（到期时间 → 会话集合）、`update`（续约/新入）、`poll`（取出到期桶）、`nextExpirationTime`（当前最小到期时间）。
- `zookeeper-server/src/main/java/org/apache/zookeeper/server/SessionTracker.java` —— 接口契约。`createSession` / `touchSession` / `isTrackingSession` 等方法定义了上层可用的操作，`SessionTrackerImpl` 与测试桩都实现它。
- 上游调用方：`zookeeper-server/src/main/java/org/apache/zookeeper/server/ZooKeeperServer.java` 的 `processPacket`（判 `touchSession` 返回值）与 `expire`（提交 closeSession 事务）、`zookeeper-server/src/main/java/org/apache/zookeeper/server/DataTree.java` 的 `killSession`（真正的临时节点清理）。

## 参考

- [Apache ZooKeeper 官方文档](https://zookeeper.apache.org/doc/current/)
- [ZooKeeper Programmer's Guide（Session 与临时节点）](https://zookeeper.apache.org/doc/current/zookeeperProgrammers.html)
- [Apache ZooKeeper GitHub 仓库](https://github.com/apache/zookeeper)
- [ZooKeeper Internals：会话与过期处理](https://zookeeper.apache.org/doc/current/zookeeperInternals.html)

## 与主核 / AI 的关系

主核 `engine/db/` 与 ZooKeeper 的会话跟踪代表两种「临时资源生命周期」实现方式。对照两者，给 agent 五条工程启示：

1. **先问「过期检测的精度要求是多少」，再选数据结构。** 分桶是 O(1) 续约换精度损失，最小堆是 O(log n) 换精确到期。ZooKeeper 选分桶是因为 `tickTime` 2 秒已经满足需求；主核若要做连接级资源回收，同样应先确认精度要求，不要默认上堆。
2. **「批量取候选 + 逐个处理」必须带二次校验。** `expireSessions` 对 `poll` 结果再查 `getExpiryTime != -1` 是因为候选集是快照。主核里任何 `for (i = 0; i < n; i++)` 遍历快照并做破坏性操作的循环，都要问"这个元素在此期间是否可能状态已变"。
3. **两阶段关闭（标记 → 真正删除）是网络系统的必需品。** `setSessionClosing` 与真正的 `killSession` 分离，是为了容忍"决定已下、通知未达"。主核的 `db_abandon` 之类接口若有类似的"标记 + 延后清理"语义，其存在理由通常是同一个。
4. **顺序依赖要显式记录。** 「先提交事务、后摘跟踪」这个顺序决定崩溃后是否会泄漏。这类地方必须注释清楚"反过来会怎样"，否则下一个改动者极可能顺手调换。
5. **id 生成算法的容量上限要写进注释。** `initializeNextSessionId` 用 8 位存机器号，意味着超过 255 台就会重复。主核若有类似硬编码位宽的 id 方案，同样应在定义处标注上限，否则扩容时会以最隐蔽的方式出错。
