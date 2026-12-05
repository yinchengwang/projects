---
project: zookeeper
feature: watch-manager
title: watch 注册、触发与清理
page_type: feature
schema_version: 1
refs:
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/watch/WatchManager.java
    symbols: [WatchManager, addWatch, removeWatcher, triggerWatch, watchTable, watch2Paths]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/watch/WatchManagerOptimized.java
    symbols: [WatchManagerOptimized, addWatch, triggerWatch, pathWatches, watcherBitIdMap]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/watch/PathParentIterator.java
    symbols: [PathParentIterator, asIterable, atParentPath]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/DataTree.java
    symbols: [addWatch, removeWatch, getWatches, triggerWatch]
---
## 一句话职责

`WatchManager` 记的是「哪个客户端关心哪个路径、关心哪类事件」，并在写操作发生时挑出该通知的人、把一次性条目删掉、把通知交给上层去发。它不负责把事件写进 socket（那是 `NIOServerCnxn` 的事），也不负责判断这个客户端有没有权限看这个路径（那是 ACL 层的事）。

## 机制是什么

**两套实现并存，接口一致。** `WatchManager` 是经典版，内部两张 map：`watchTable: HashMap<String, Set<Watcher>>`（路径 → 关心它的 watcher 集合）与 `watch2Paths: HashMap<Watcher, Set<String>>`（watcher → 它关心的路径集合）。两张表互为反向索引：前者用于「路径变了该通知谁」（写路径的快路径），后者用于「这个客户端断了该清理哪些注册」（连接关闭时的清理路径）。`WatchManagerOptimized` 是它的替代实现，用 `pathWatches: Map<String, BitSet>` 加 `watcherBitIdMap: Map<Watcher, Integer>`，把每个 watcher 映射成一个 bit 位，用位图代替 `Set<Watcher>`。

**watch 是一次性的。** `triggerWatch(path, eventType)` 在取出 watcher 集合后**立即**把它们从 `watchTable` 与 `watch2Paths` 两张表里删除，然后才发通知。这个"先删后发"的顺序保证了就算通知发送失败、就算客户端没收到，这条 watch 也不会残留 —— 客户端的契约是「没收到 watch 通知就说明注册没成功」，而不是「watch 会重发」。

**父路径 watch 是递归展开的。** `PathParentIterator` 把 `/a/b/c` 展开成 `/a/b/c`、`/a/b`、`/a` 三条路径（`asIterable` 返回迭代器，`atParentPath` 判断是否还在祖先路径上）。`DataTree.addWatch(path, watcher, mode, ...)` 在 `PERSISTENT_RECURSIVE` 模式下会把这条 watch 注册到路径本身及其全部祖先；触发时对每条祖先路径都查一次 `watchTable`。这是 ZooKeeper 3.6 引入的新能力，此前只能 watch 精确路径。

**watch 的类型编码在 `Watcher.Event` 里。** 事件类型有 `NodeCreated`、`NodeDeleted`、`NodeDataChanged`、`NodeChildrenChanged`、`None`（连接状态变化）五种；`KeeperState` 是另一维度（`SyncConnected`、`Disconnected`、`Expired`、`AuthFailed`）。**`None` 类型是特殊的**：它不挂在任何路径上，而是挂在连接本身，由 `ZooKeeperServer` 在会话状态变化时直接发给 `ServerCnxn`。

**`WatchManagerOptimized` 的位图不是无脑优化。** 它把 `Watcher` 映射成 `Integer` id（`watcherBitIdMap`），每个路径对应一个 `BitSet`。触发时遍历 `BitSet` 的置位再用反向映射找出 `Watcher`。**它的优势在「同一路径被大量客户端 watch」的场景**（如配置中心的根节点），此时 `Set<Watcher>` 的哈希开销与内存占用都远高于 `BitSet`；劣势是 `BitSet` 无法自动回收 —— 一个 id 被释放后位图里对应的位需要显式清理，而 id 空间是有限的（`Integer` 上限）。所以 `WatchManagerOptimized` 有一个 `watcherBitIdMap` 的 id 复用逻辑，这也是它比经典版复杂的地方。

## 怎么实现的

**注册路径是 `DataTree.addWatch` → `WatchManager.addWatch`。** `DataTree` 先做 ACL 与路径校验，再按 `WatcherMode` 决定注册到哪些路径：`STANDARD` 只注册精确路径；`PERSISTENT` 注册精确路径但触发后不删；`PERSISTENT_RECURSIVE` 注册到路径及全部祖先。**`PERSISTENT` 与 `PERSISTENT_RECURSIVE` 是 3.6 之后新增的**，此前只有一次性 watch，这也解释了为什么 `triggerWatch` 里要区分"是否删除"。

**触发路径是 `DataTree.processTxn` → `triggerWatch`。** 每次 `processTxn` 在改完内存树之后，会收集本次事务涉及的路径与事件类型，逐个调 `DataTree.triggerWatch`。**这里有个关键设计：`processTxn` 在 `txnPath` 里累积变更路径，而不是立即触发** —— 因为一条 `multi` 事务可能影响多个路径，要在事务语义完成后再统一触发，避免"通知发到一半发现事务失败"。

**通知的发送在 `FinalRequestProcessor` 与 `DataTree.triggerWatch` 之间。** `DataTree.triggerWatch` 拿到 `Watcher` 集合后调用 `watcher.process(event)`，而服务端的 `Watcher` 实现通常是 `ServerCnxn` 的包装 —— 它把事件序列化成 `WatcherEvent` 响应，塞进该连接的发送队列。**这一步是异步的**：进入队列就算"已通知"，实际发出由 IO 线程负责。因此「watch 已触发」与「客户端已收到」之间永远存在时间差。

**清理路径是连接关闭时的 `removeWatcher`。** `WatchManager.removeWatcher(watcher)` 从 `watch2Paths` 里拿到该 watcher 的全部路径，逐个从 `watchTable` 的对应 `Set` 里移除，最后删掉 `watch2Paths` 条目。**这个方法必须与 `triggerWatch` 互斥**，否则可能出现「`triggerWatch` 刚取出 `Set`，`removeWatcher` 同时把它清空」的竞态。实现上 `WatchManager` 用 `synchronized` 方法包住全部公开方法，代价是同一 `WatchManager` 实例上的所有 watch 操作串行化。

**`getWatches` 与 `getWatchesSummary` 是可观测接口。** 它们返回当前的注册数（`WatchedEvent` 数量、去重后的路径数、去重后的 watcher 数），`zookeeper-server` 的 `FourLetterCommands` 里的 `wchs` / `wchc` / `wchp` 三个命令就靠它们。**这是排障的关键**：客户端报"watch 没触发"时，第一件事就是 `wchp` 看这个路径到底有没有注册。

**`DataTree` 与 `WatchManager` 的分工是「谁管语义、谁管存储」。** `DataTree` 知道"这次写影响了哪些路径、该发什么事件"，`WatchManager` 只知道"路径 → watcher"的映射。把语义判断留在 `DataTree`，让 `WatchManager` 可以替换实现（经典版 / 优化版），这是典型的策略分离。

## 关键取舍

**源码事实：** `WatchManager` 用 `watchTable`（路径 → watcher 集合）与 `watch2Paths`（watcher → 路径集合）双向索引，全部公开方法 `synchronized`；`triggerWatch` 先删条目再发通知；`WatchManagerOptimized` 用 `pathWatches: Map<String, BitSet>` 加 `watcherBitIdMap` 实现位图版本；`PathParentIterator` 提供祖先路径迭代，`asIterable` 与 `atParentPath` 是它的两个方法；`DataTree.addWatch` 按 `WatcherMode` 决定注册范围，`processTxn` 累积 `txnPath` 后统一触发；`getWatches` / `getWatchesSummary` 支撑 `wchs` / `wchc` / `wchp` 三个四字命令。

**架构推论：**

- **watch 的一次性是「简化服务端」换「客户端负担」的经典取舍。** 一次性意味着服务端不需要维护"已通知但未确认"的状态，也不会因客户端缓慢堆积通知；代价是客户端必须在每次收到通知后重新注册，网络往返翻倍。ZooKeeper 选这条路的根本原因是它要服务「配置变更」这类低频事件 —— 如果事件频率高（如每毫秒一次的数据变更），这个模型会立刻崩掉。
- **双向索引是「两个方向都要快」的必然结果。** 只维护 `watchTable`（路径 → watcher），则连接关闭时「找出这个连接的哪些注册要清理」需要遍历全表；只维护 `watch2Paths`，则写发生时「找出关心这个路径的人」需要遍历全表。两向都是高频路径，所以只能两张表都留，代价是每次增删都要改两处且必须保持一致。
- **`synchronized` 全包住是正确的，但有明确的天花板。** watch 注册是纯内存操作，微秒级；但一个 ZooKeeper 实例可能有十万级 watch，全部串行化后单核吞吐约几十万 QPS —— 对协调服务够用，对高频 watch 场景则不够。`WatchManagerOptimized` 把 `Set` 换成 `BitSet` 是在同一把锁下减少单次操作成本，而不是突破锁本身。
- **位图版的复杂度来自「id 生命周期」而非「位运算」。** `BitSet` 本身很简单，真正麻烦的是：id 用完要不要回收？回收后位图里残留的位怎么清？并发注册/注销时 id 分配与位图更新如何原子？这些问题在经典版里由 `HashMap` 的增删天然解决，在位图版里必须显式处理。**这是「用更紧凑的数据结构换更复杂的生命周期管理」的典型案例**。
- **`PERSISTENT_RECURSIVE` 引入了「N 倍注册」的成本。** 注册 `/a/b/c` 的递归 watch 实际注册了 3 条（`/a/b/c`、`/a/b`、`/a`）。深度为 d 的路径就是 d 倍成本，且触发时对每条祖先路径都要查表。这让「深路径 + 高频注册」的组合成为性能陷阱 —— 而这个问题在只支持精确路径的旧版本里根本不存在。
- **通知异步化意味着「已触发」不等于「已送达」。** 事件进发送队列就算完成，实际发送由 IO 线程负责，客户端可能因断网、慢消费、缓冲区满而永远收不到。**因此 watch 不能当作可靠的变更通知使用** —— 需要可靠通知的场景必须用「处理完全部变更后重新读一次全量并设置新 watch」的模式，这也是为什么 ZooKeeper 官方文档反复强调「watch 只保证你看到的是变化，不保证看到全部变化」。

**而有一处主核明显更强：** 主核 `engine/db/` 的变更通知（若存在类似机制）与数据可见性**同源**：`mvcc_visible` 判定与 latch 边界一致，「数据已改」与「观察者能看见」在同一个事务边界内确定，不存在异步窗口。ZooKeeper 的 watch 与数据变更之间有**三段异步**：`processTxn` 改内存树 → 收集 `txnPath` → 进发送队列 → IO 线程发出 → 客户端收到。**在这条链上任何一点断开（队列丢、连接断、客户端崩），这条 watch 都永久消失且服务端不知道**。主核因为没有这层异步，做「变更订阅」时可以直接在事务提交点同步回调，语义更强；代价是回调本身会拖慢写路径，必须严格控制回调的工作量。ZooKeeper 选择异步正是为了让写路径不被慢客户端拖累。

## 源码落点

- `zookeeper-server/src/main/java/org/apache/zookeeper/server/watch/WatchManager.java` —— 经典实现。`watchTable`（`HashMap<String, Set<Watcher>>`）、`watch2Paths`（`HashMap<Watcher, Set<String>>`）、`addWatch` / `removeWatcher` / `triggerWatch` / `size` / `getWatchesSummary`。
- `zookeeper-server/src/main/java/org/apache/zookeeper/server/watch/WatchManagerOptimized.java` —— 位图实现。`pathWatches`（`Map<String, BitSet>`）、`watcherBitIdMap`（`Map<Watcher, Integer>`）、`addWatch` / `triggerWatch`，以及内部 id 分配与回收逻辑。
- `zookeeper-server/src/main/java/org/apache/zookeeper/server/watch/PathParentIterator.java` —— 祖先路径迭代器。`asIterable`（返回可迭代对象）、`atParentPath`（判断是否到达祖先边界）。
- `zookeeper-server/src/main/java/org/apache/zookeeper/server/DataTree.java` —— 语义层。`addWatch`（按 `WatcherMode` 决定注册范围）、`removeWatch`、`getWatches`、`triggerWatch`（被 `processTxn` 调用）。
- 上游触发方：`zookeeper-server/src/main/java/org/apache/zookeeper/server/FinalRequestProcessor.java`（把 `WatcherEvent` 写进响应）；下游接收方：`zookeeper-server/src/main/java/org/apache/zookeeper/server/ServerCnxn.java`（服务端 `Watcher` 的实现者）。

## 参考

- [Apache ZooKeeper 官方文档](https://zookeeper.apache.org/doc/current/)
- [ZooKeeper Programmer's Guide（Watch 语义与一次性保证）](https://zookeeper.apache.org/doc/current/zookeeperProgrammers.html)
- [Apache ZooKeeper GitHub 仓库](https://github.com/apache/zookeeper)
- [ZOOKEEPER-1416：Persistent Recursive Watch 设计](https://issues.apache.org/jira/browse/ZOOKEEPER-1416)

## 与主核 / AI 的关系

主核 `engine/db/` 与 ZooKeeper 的 watch 子系统代表两种「变更通知」实现方式。对照两者，给 agent 五条工程启示：

1. **先问「通知是否需要可靠」，再选模型。** ZooKeeper 的 watch 是一次性、可能丢、不保证看到全部变更 —— 这是刻意的，因为可靠的变更流需要「确认 + 重发 + 去重」，成本高一个量级。主核若要做变更订阅，必须先明确是「尽力通知」还是「可靠事件流」，两者实现完全不同。
2. **双向索引是双向查询的对价。** `watchTable` 与 `watch2Paths` 必须同步维护，任何一处改动漏掉另一处就是内存泄漏或漏通知。主核里若有类似的「正查 + 反查」结构，写入方必须统一走一个函数，不能分别改。
3. **数据结构替换（Set → BitSet）的收益在数据规模，成本在生命周期管理。** `WatchManagerOptimized` 只在「同路径大量 watcher」时才划算，且引入了 id 分配与回收的复杂度。主核若要替换热点数据结构，必须先量化数据规模，再评估生命周期管理的额外代码是否值得。
4. **「先删后发」是幂等性的保证。** `triggerWatch` 先删条目再发通知，保证了即使发送失败也不会残留。主核里任何「取出后消费」的场景（如任务队列、回调注册表）都应采用同一顺序，避免"发了但没删"导致重复。
5. **四字命令（`wchs` / `wchc` / `wchp`）是排障接口，不是调试便利。** 它们的存在让"watch 到底注册了没有"成为可查的事实而非猜测。主核的 `pg_stat_*` 类比 —— 任何复杂子系统都必须有「当前内部状态是什么」的查询入口，否则线上问题只能靠重启复现。
