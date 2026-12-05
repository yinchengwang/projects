---
project: zookeeper
feature: datatree-znode
title: 数据树、znode 与提交点
page_type: feature
schema_version: 1
refs:
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/DataTree.java
    symbols: [DataTree, createNode, deleteNode, setData, processTxn, lastProcessedZxid, killSession]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/DataNode.java
    symbols: [DataNode, stat, data, children, copyStat]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/NodeHashMap.java
    symbols: [NodeHashMap, get, put, remove]
---
## 一句话职责

`DataTree` 是 ZooKeeper 服务端内存里唯一的 znode 树：它把 `ZooDefs` 命名空间下的每条路径映射成一个 `DataNode`（数据 + stat + 子节点集合），并在每提交一条事务时同步推进 `lastProcessedZxid`。它只负责「内存里的树长什么样、提交到哪了」，不负责把变更写进事务日志或快照，也不负责会话超时计时。

## 机制是什么

**树是"路径 → 节点"的扁平哈希表加一份子节点列表。** `DataTree` 内部并不真的用树形结构递归下去，而是持有一个 `NodeHashMap<String, DataNode>`（`nodes`），键是完整路径（如 `/app/config/db.url`）；父子的层级关系靠每个 `DataNode` 的 `children` 集合表达。这样一次 `getData("/a/b/c")` 就是一次哈希查找，复杂度与树的深度无关 —— 这是 ZooKeeper 在高读场景下能扛住的基础。

**每个节点是"数据 + 元信息"两件套。** `DataNode` 就两个字段：`data`（`byte[]`，znode 的实际内容，上限 1MB）与 `stat`（`Stat`，含 czxid/mzxid/ctime/mtime/version/cversion/aversion/ephemeralOwner/dataLength/numChildren）。**版本号不是装饰**：`setData` 的 `version` 参数用于 CAS 语义（客户端带 `-1` 表示"不检查"），`cversion` 单独记录子节点变更次数，`aversion` 记录 ACL 变更次数。`copyStat` 是给快照与响应序列化用的浅拷贝，避免把可变 `Stat` 直接泄露给调用方。

**提交点是单调递增的 zxid。** `lastProcessedZxid` 是 `DataTree` 的 volatile 字段，只有 `processTxn` 会推进它。这个字段是「这台机器已经把哪些事务应用到内存」的唯一权威，也是 follower 与 leader 之间做同步检查的依据：follower 重连时会带上自己的 `lastProcessedZxid`，leader 据此决定要发全量快照还是增量 DIFF。

**临时节点的生命周期挂在会话上。** `DataNode.stat.ephemeralOwner` 存创建者的 session id；`killSession(session)` 遍历一张 `ephemerals` 表（`HashMap<Long, HashSet<String>>`，会话 → 该会话创建的临时节点路径集合），把该会话的临时节点逐个 `deleteNode`。这张表的存在让"会话过期"与"删临时节点"解耦：`SessionTracker` 只负责发现过期，`DataTree` 负责清理副作用。

## 怎么实现的

**写路径统一收口到 `processTxn`。** 无论是 leader 自己产生的写、还是 follower 从 leader 收到的 `PROPOSAL` 提交，最终都调 `processTxn(header, txn, txnPath)`：先按 `txn` 的 `type` 分派（`create` / `delete` / `setData` / `setACL` / `check` / `multi` / `createSession` / `closeSession` / `error`），执行对应分支修改 `nodes` 与 `ephemerals`，再把变化追加到 `txnPath`（供后续 watch 触发），最后 `lastProcessedZxid = header.getZxid()`。

**`create` 分支要先查父在不在、子有没有重名。** 它先取 `parent` 的 `DataNode`，若为 null 直接返回 `NONODE`；再 `parent.children.add(path)` 前检查是否已存在，返回 `NODEEXISTS`。随后新建 `DataNode` 并 `nodes.put(path, node)`。**注意顺序**：先改父的 `children` 再 `nodes.put`，因为若中途失败（如序列化异常）宁可留下"父认为有这个子、子不存在"的中间态，也不要留下"子存在但父不知道"的孤儿节点 —— 前者能被后续的一致性检查与修复发现，后者会永久泄漏。

**`delete` 分支要求"节点存在且没有子节点"。** 它先查 `nodes.get(path)` 是否为 null、`node.children` 是否非空，两个条件都不满足才继续；然后从父的 `children` 里移除、`nodes.remove(path)`，若是临时节点还要从 `ephemerals` 表里清掉。**这里没有事务回滚**：ZooKeeper 的原子性靠"每个事务单条生效"，`multi` 操作是靠把多个 op 打包成一条 `MultiTxn` 一次性 `processTxn` 来保证的。

**`setData` 分支只改数据与版本。** 它检查节点存在、`version` 匹配（`-1` 跳过），然后 `node.data = txn.getData()`，`stat.version++`、`stat.mzxid = zxid`、`stat.mtime = time`。**它不碰 `children` 也不碰 `ephemerals`** —— 这条边界让 `setData` 成为最轻的写操作。

**`killSession` 是两阶段清理。** 先 `ephemerals.remove(session)` 拿到该会话的路径集合，再逐个 `deleteNode(path, -1, ...)`。**顺序很重要**：先摘表再删节点，因为 `deleteNode` 内部会检查 `ephemeralOwner`，若表还在可能因并发（另一个线程刚给这个会话建了新临时节点）产生不一致。注释里明确说明了这个次序是为「会话关闭后不再有新临时节点」这个前提服务的。

**`NodeHashMap` 是个可插拔的抽象。** 默认实现是 `NodeHashMapImpl`（`ConcurrentHashMap` 加一级 digest 摘要，用于快照序列化时快速算树摘要），另有 `NodeHashMapImplV2` 等变体。把它抽成接口的原因是**快照序列化需要遍历整棵树并计算摘要**，而普通读写只需要哈希查找 —— 两个场景的锁粒度要求不同。

## 关键取舍

**源码事实：** `DataTree` 用 `NodeHashMap<String, DataNode>` 扁平存储全部节点，层级关系由 `DataNode.children` 表达；`DataNode` 只有 `data` 与 `stat` 两个字段，`copyStat` 做浅拷贝；`lastProcessedZxid` 是 volatile 字段，只在 `processTxn` 末尾推进；`processTxn` 按 `txn` 类型分派，`create` 分支先改父 `children` 再 `nodes.put`，`delete` 分支要求无子节点，`setData` 只改数据与版本；`ephemerals` 是 `HashMap<Long, HashSet<String>>`，`killSession` 先摘表再逐个删节点；`NodeHashMap` 是接口，默认实现基于 `ConcurrentHashMap` 带 digest 摘要。

**架构推论：**

- **扁平哈希表换取 O(1) 路径查找，代价是丢掉了树形结构的天然局部性。** 想列出某目录的全部子节点只需读 `children` 集合（便宜）；但想做"遍历某子树全部节点"或"按路径前缀扫描"就退化成全表扫描。ZooKeeper 的设计假设是「znode 总数有限（万级）且访问以精确路径为主」，这个取舍在协调服务场景成立，在做元数据存储（百万级 znode）时就会成为瓶颈 —— 这也是为什么后来有 `RequestThrottler` 与 `snapCount` 之类的补充机制。
- **`lastProcessedZxid` 单一字段承担了「一致性水位」的全部语义。** 它同时被用于：follower 重连同步判断、快照与日志的边界、`stat.mzxid` 的取值、`sync` 请求的返回点。这个设计极其省事，但也意味着**任何"部分应用"的状态都无法表达** —— 一个事务要么完全应用、要么完全没应用，没有中间态。这在单机事务里是优点，在需要"部分回滚"的场景（如 `multi` 里某一项失败）就必须靠打包成单条 `MultiTxn` 来绕开。
- **版本号三件套（version / cversion / aversion）是把 CAS 语义编码进存储。** 客户端可以带 `version` 做乐观并发控制，服务端不需要额外锁表。代价是每次写都要维护三个计数器，且 `cversion`（子节点变更）与 `version`（自身数据变更）的分离常被使用者忽略 —— 很多"为什么我改了子节点，父节点的 version 没变"的困惑都源于此。
- **临时节点与会话的绑定靠一张反向索引表。** `ephemerals` 让"会话过期"的清理变成一次哈希查找加批量删除，而不是"遍历全树找 ephemeralOwner == session 的节点"。这张表的代价是每次创建/删除临时节点都要维护它，且它本身要参与快照序列化（否则重启后临时节点就永远删不掉了）。
- **`processTxn` 的顺序敏感性是隐式契约。** `create` 先改父再插子、`killSession` 先摘表再删节点 —— 这两个顺序都没有注释解释"为什么不能反过来"以外的强制机制，全靠代码作者的理解。这对 agent 是个警示：**改这类代码时必须先问"反过来的失败模式是什么"，而不是只看当前顺序能否跑通**。

**而有一处主核明显更强：** 主核 `engine/db/` 的可见性判断集中在 `txn/` 一处，一条写入从拿到 latch 到返回可以在一个函数栈里读完，`mvcc_visible` 是唯一的判定入口，WAL 与数据页在同一个 pager 下**共用同一个事务边界**。ZooKeeper 把这条路径拆成：`PrepRequestProcessor` 生成 `TxnHeader` + `Record` → `ProposalRequestProcessor` 广播 → `CommitProcessor` 等 quorum 提交 → `FinalRequestProcessor` 调 `DataTree.processTxn` → 内存树变更；而**日志落在 `FileTxnLog`、快照落在 `FileSnap`、内存树在 `DataTree`、会话在 `SessionTrackerImpl`、临时节点在 `ephemerals` 表**五处，且这五处的更新时机不同步（日志先写、树后改、快照异步）。**同一个"这次写是否生效"的问题，在主核里读一个 `txn/` 目录，在 ZooKeeper 里要读五个类并理解它们的时序关系。** 这是「把日志、快照、内存树解耦以换取写吞吐」的必然代价。

## 源码落点

- `zookeeper-server/src/main/java/org/apache/zookeeper/server/DataTree.java` —— 内存树主体。字段 `nodes`（`NodeHashMap`）、`ephemerals`（会话 → 临时节点路径）、`lastProcessedZxid`；方法 `processTxn`（写路径总入口）、`createNode` / `deleteNode` / `setData`（三条核心分支）、`killSession`（会话清理）、`addWatch` / `removeWatch` / `triggerWatch`（与 watch 子系统的接口）。
- `zookeeper-server/src/main/java/org/apache/zookeeper/server/DataNode.java` —— 节点结构。`data`（`byte[]`）、`stat`（`Stat`）、`children`（`Set<String>`），`copyStat` 浅拷贝。
- `zookeeper-server/src/main/java/org/apache/zookeeper/server/NodeHashMap.java` —— 节点表的抽象接口，`get` / `put` / `remove` 三个方法；默认实现带 digest 摘要以支持快照的树级校验。
- 上游接口：`zookeeper-server/src/main/java/org/apache/zookeeper/server/RequestProcessor.java`（`processTxn` 的调用方 `FinalRequestProcessor`）、`zookeeper-server/src/main/java/org/apache/zookeeper/server/txn/`（`TxnHeader` / `Record` 的定义）。

## 参考

- [Apache ZooKeeper 官方文档](https://zookeeper.apache.org/doc/current/)
- [ZooKeeper Programmer's Guide（znode 与 stat 结构）](https://zookeeper.apache.org/doc/current/zookeeperProgrammers.html)
- [Apache ZooKeeper GitHub 仓库](https://github.com/apache/zookeeper)
- [ZooKeeper Internals: DataTree 与事务](https://zookeeper.apache.org/doc/current/zookeeperInternals.html)

## 与主核 / AI 的关系

主核 `engine/db/` 与 ZooKeeper 的 `DataTree` 代表两种「内存中的权威状态」实现方式。对照两者，给 agent 四条工程启示：

1. **先问「一致性水位是哪个字段」，再问「它怎么推进」。** 主核是 `txn/` 里的事务状态，ZooKeeper 是 `lastProcessedZxid` 一个 volatile 字段。定了这个字段，日志边界、快照边界、客户端可见性、重连同步全都有依据。agent 读陌生存储代码时，第一步就该 grep 出这个字段并看它被谁写。
2. **扁平哈希 + 子节点列表 vs 真正的树：选哪个取决于访问模式。** 主核的 B+ 树为「范围扫描 + 有序遍历」优化，`DataTree` 的扁平表为「精确路径查找」优化。没有普适答案，但**必须能说出当前选择牺牲了什么**。
3. **把「顺序敏感」的地方显式标注出来。** `create` 先改父再插子、`killSession` 先摘表再删节点，这两个顺序是关键正确性依赖却没有强制机制保护。主核若存在类似顺序依赖，注释里必须写清"反过来会怎样"。
4. **反向索引表是有代价的。** `ephemerals` 让会话清理变 O(1)，但它本身要维护、要序列化、要参与恢复。主核若要加任何"按某维度快速定位"的辅助表，同样要回答"它怎么参与崩溃恢复"。
