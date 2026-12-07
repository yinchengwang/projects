---
project: bookkeeper
feature: ensemble-placement
title: Ensemble 放置与机架感知策略
page_type: feature
schema_version: 1
refs:
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/client/RackawareEnsemblePlacementPolicyImpl.java
    symbols: [RackawareEnsemblePlacementPolicyImpl]
  - path: bookkeeper-server/src/main/java/org/apache/bookkeeper/client/DefaultEnsemblePlacementPolicy.java
    symbols: [DefaultEnsemblePlacementPolicy]
---
## 一句话职责

放置策略决定「一个 ledger 的 ensemble 用哪些 bookie」：`DefaultEnsemblePlacementPolicy` 只做「随机选 N 个不同的」，`RackawareEnsemblePlacementPolicyImpl` 额外保证「同一 write quorum 的副本落在不同机架」。它不负责元数据存储，也不负责数据复制。

## 机制是什么

**策略是接口 `EnsemblePlacementPolicy` 的实现，可插拔。** 接口定义两个核心方法：`newEnsemble(ensembleSize, writeQuorumSize, ackQuorumSize, customMetadata, excludeBookies)` 与 `replaceBookie(...)`。**前者是「初始分配」，后者是「替换失败的副本」**。

**`replaceBookie` 与 `newEnsemble` 的签名高度对称。** 都接收 E/W/A 三元组与 `excludeBookies`。**区别在 `replaceBookie` 多一个「要替换的 bookie」参数**。**这保证「替换后仍满足同样的约束」**。

**`PlacementResult<List<BookieId>>` 是「结果 + 是否满足策略」的封装。** 返回值不是裸的 `List`，而是带「是否 strict/soft/not-adhering」信息的结果。**这让调用方能知道「这次分配的质量如何」**。

**`PlacementPolicyAdherence` 是三值枚举，不是布尔。** 代码里 `FAIL(1), MEETS_SOFT(3), MEETS_STRICT(5)` —— **三个值各带一个数字权重（1/3/5）**。**三值而非二值，是因为「部分满足」是常见状态**：机架数不够但仍可用。

**`numVal` 的 1/3/5 权重用于「比较哪个更好」。** 比如「两个候选方案，一个 MEETS_SOFT 一个 FAIL，选前者」；「两个都 SOFT，可能需要比其它指标」。**用权重而非 `ordinal()` 是为了「跨版本稳定」**。

**`isEnsembleAdheringToPlacementPolicy(...)` 是「事后校验」方法。** 它接收一个已存在的 ensemble，判断「它是否满足策略」。**用途：元数据加载时「检查历史分配是否仍合规」、替换时「验证新方案」**。

**`DefaultEnsemblePlacementPolicy` 的实现非常直白。** `newEnsemble(1, 1, 1, ...)` 被内部复用来「选单个 bookie」；`replaceBookie` 里 `List<BookieId> newBookies = new ArrayList<BookieId>(currentEnsemble); newBookies.set(...)` —— **复制原 ensemble，替换一个位置，再校验**。

**`RackawareEnsemblePlacementPolicyImpl` 继承 `TopologyAwareEnsemblePlacementPolicy`。** **机架感知是「拓扑感知」的子集** —— 还有区域感知（`RegionAwareEnsemblePlacementPolicy`）、可用区感知（`ZoneawareEnsemblePlacementPolicy`）。**共同基类是「拓扑感知」，各子类定义「什么是同一故障域」**。

**`TopologyAware` 里有 `minNumRacksPerWriteQuorum` 参数。** 它约束「每个 write quorum 至少要跨几个机架」。代码里 `this.minNumRacksPerWriteQuorum = Math.min(writeQuorumSize, minNumRacksPerWriteQuorum)` —— **不能超过 W**（因为 W 个副本最多跨 W 个机架）。

**`RackQuorumCoverageSet` 是「机架覆盖集合」的追踪结构。** 代码逻辑：`if (numRacks >= minNumRacksPerWriteQuorum || ((writeQuorumSize - seenBookies - 1) >= (minNumRacksPerWriteQuorum - numRacks)))` —— **意思是「已达够机架数，或剩余名额还够补足机架数」就继续**。**这是「贪心选点 + 可行性检查」的典型**。

**`REPP_DNS_RESOLVER_CLASS` 配置项决定「怎么把 bookie 地址映射到机架」。** 默认是 `ScriptBasedMapping` —— **调用外部脚本解析机架**。**这让「机架拓扑」与「bookie 部署」解耦**。

**`RackChangeNotifier` 是「机架变更通知」接口。** 代码里 `if (dnsResolver instanceof RackChangeNotifier) { ((RackChangeNotifier) dnsResolver).registerRackChangeListener(this); }` —— **若解析器支持通知，就注册监听**。**这处理「bookie 迁移到不同机架」的场景**。

**排除列表（`excludeBookies`）是「客户端侧黑名单」。** 写入失败的 bookie 会进这个集合，后续分配时跳过。**这让「坏 bookie 自动被规避」**。

**`customMetadata` 参数允许「机架信息由客户端提供」。** 不依赖 DNS 脚本时，可以直接传「bookie → 机架」的映射。**这让测试与特殊部署更容易**。

## 怎么实现的

**初始分配路径**：`BookKeeper.createLedger(E, W, A, ...)` → 调 `placementPolicy.newEnsemble(E, W, A, customMetadata, excludeBookies)` → 策略从「已知 bookie 列表」里选 E 个 → 每选一个检查「是否满足机架约束」→ 返回 `PlacementResult` → 若 `MEETS_STRICT` 则直接用；若 `MEETS_SOFT` 则可用但记警告；若 `FAIL` 则报错（或按配置降级）。

**机架感知的选点逻辑是「分层贪心」。** 先把 bookie 按机架分组 → 优先从「还没被选的机架」里选 → 机架数够后再从已有机架里补 → **每步检查「剩余名额能否满足机架约束」**，不能则回溯。

**`RackQuorumCoverageSet` 追踪「每个 write quorum 覆盖了几个机架」。** 关键点是「不是 ensemble 整体跨几个机架」，而是**「任意 W 个连续副本要跨够机架数」** —— 因为「一次写入只写 W 个」。**这个约束比「ensemble 跨机架」严格得多**。

**举个具体例子**：E=6, W=3, minNumRacksPerWriteQuorum=2。若分配是 `[r1, r1, r2, r2, r1, r2]`，则「第 0-2 个」是 `r1,r1,r2`（2 个机架，OK），「第 1-3 个」是 `r1,r2,r2`（2 个机架，OK）。**若分配是 `[r1, r1, r1, r2, r2, r2]`，则「第 0-2 个」全是 `r1`，失败**。**这就是「任意连续 W 个」的含义**。

**替换路径**：写入发现某 bookie 失败 → 客户端调 `replaceBookie(E, W, A, customMetadata, currentEnsemble, bookieToReplace, excludeBookies)` → 策略选一个「不在 exclude 列表、且替换后仍满足机架约束」的 bookie → 返回 `PlacementResult<BookieId>` → 客户端把它写进「新 ensemble 段」的元数据。

**替换要「重新校验整个 ensemble」而非「只校验新 bookie」。** 因为「换一个可能破坏某些 write quorum 的机架分布」。**代码里 `isEnsembleAdheringToPlacementPolicy(newBookies, quorumSize, ackQuorumSize)` 就是做这个**。

**替换失败时会「放宽约束」。** 如果没有「满足 strict 的候选」，策略会返回 `MEETS_SOFT` 的结果。**这是「可用性优先」的选择** —— 「稍微违反机架约束」比「无法写入」好。

**机架信息的来源是「DNS 解析 + 脚本」。** `ScriptBasedMapping` 调外部命令把 IP 映射到机架名。**缓存解析结果避免每次查**。**`RackChangeNotifier` 让「拓扑变化时」主动失效缓存**。

**`TopologyAwareEnsemblePlacementPolicy` 是抽象类而非接口。** 因为「机架/区域/可用区」三种感知共享大量逻辑（分组、贪心、覆盖检查），**只有「如何取故障域」不同**。**用抽象类避免三个实现各写一遍**。

## 关键取舍

**源码事实：** `EnsemblePlacementPolicy` 接口有两个核心方法 `newEnsemble(E, W, A, customMetadata, excludeBookies)` 与 `replaceBookie(E, W, A, customMetadata, currentEnsemble, bookieToReplace, excludeBookies)`；`PlacementPolicyAdherence` 是 `FAIL(1), MEETS_SOFT(3), MEETS_STRICT(5)` 三值枚举带权重；`isEnsembleAdheringToPlacementPolicy` 是事后校验；`TopologyAwareEnsemblePlacementPolicy` 里 `minNumRacksPerWriteQuorum = Math.min(writeQuorumSize, minNumRacksPerWriteQuorum)`；`RackQuorumCoverageSet` 的判定逻辑是「已达够机架数，或剩余名额还够补足」；`REPP_DNS_RESOLVER_CLASS` 默认 `ScriptBasedMapping`；`RackChangeNotifier` 支持拓扑变更通知。

**架构推论：**

- **「任意连续 W 个副本跨够机架数」比「ensemble 整体跨机架」严格得多，也更正确。** 因为一次写入只碰 W 个副本 —— 若这 W 个都在同一机架，机架断电就丢数据。**这个约束容易被误解成「ensemble 跨机架即可」，是个需要强调的点**。
- **三值 `PlacementPolicyAdherence` 比布尔更适合真实场景。** 「完全满足」「勉强满足」「不满足」三种状态，配合 1/3/5 权重可比较。**二值会逼出「要么全对要么报错」的僵硬行为**。
- **替换时重新校验整个 ensemble，而非只校验新 bookie。** 这是「局部改动可能破坏全局约束」的典型。**任何「替换/新增成员」的操作都应重新校验整体**。
- **`MEETS_SOFT` 的「降级可用」是运维友好性的体现。** 严格约束在「机架数本身不够」时无法满足，此时「宁可违反也不能不可写」。**但要能观测到「发生了降级」**（指标/日志），否则会静默失去机架保护。
- **`ScriptBasedMapping` 把「拓扑信息」外置，让 bookie 部署与策略解耦。** 代价是「每次解析要调外部命令」，所以必须缓存。**`RackChangeNotifier` 是这个缓存的失效通道**。
- **抽象类而非接口，因为三种拓扑感知共享 90% 逻辑。** 只有「取故障域」不同。**这避免了「三个实现各写一遍贪心算法」**。
- **`excludeBookies` 是「客户端侧故障规避」的基础。** 写失败的 bookie 自动被排除。**与 d02 篇的 ReplicationWorker（服务端侧修复）形成互补** —— 客户端避开坏的，服务端修复缺的。

**而有一处主核明显更强：** 主核 `engine/db/` 没有「放置策略」这个概念：数据放在本地文件里，位置由「表空间 + 页号」确定，不需要「选哪些节点」。BookKeeper 的放置策略要处理：候选 bookie 集合、机架拓扑、E/W/A 约束、任意连续 W 个的覆盖检查、替换时的重新校验、降级容忍。**同一个「把数据放到哪」的问题，在主核里是「分配一个页号」，在 BookKeeper 里是「一次带约束的组合优化」。** 主核之所以不需要，是因为它假设「存储是同质的、本地的」；BookKeeper 之所以需要，是因为它要保证「机架级故障不丢数据」—— **而「故障域」这个概念只在多机场景下存在**。

## 源码落点

- `bookkeeper-server/src/main/java/org/apache/bookkeeper/client/EnsemblePlacementPolicy.java` —— 策略接口。`EnsemblePlacementPolicy`、`newEnsemble` / `replaceBookie`、`isEnsembleAdheringToPlacementPolicy`、`PlacementPolicyAdherence`（`FAIL(1)` / `MEETS_SOFT(3)` / `MEETS_STRICT(5)`）。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/client/TopologyAwareEnsemblePlacementPolicy.java` —— 拓扑感知抽象基类。`TopologyAwareEnsemblePlacementPolicy`、`minNumRacksPerWriteQuorum`、`RackQuorumCoverageSet`。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/client/RackawareEnsemblePlacementPolicyImpl.java` —— 机架感知实现。`RackawareEnsemblePlacementPolicyImpl`、`REPP_DNS_RESOLVER_CLASS`、`RackChangeNotifier`、`newEnsembleInternal`。
- `bookkeeper-server/src/main/java/org/apache/bookkeeper/client/DefaultEnsemblePlacementPolicy.java` —— 最简实现（随机选不重复的）。`DefaultEnsemblePlacementPolicy`。
- 相关实现：`RegionAwareEnsemblePlacementPolicy.java`、`ZoneawareEnsemblePlacementPolicyImpl.java`、`LocalBookieEnsemblePlacementPolicy.java`。

## 参考

- [Apache BookKeeper 官方文档](https://bookkeeper.apache.org/docs/overview/)
- [BookKeeper 放置策略与机架感知](https://bookkeeper.apache.org/docs/reference/config)
- [Apache BookKeeper GitHub 仓库](https://github.com/apache/bookkeeper)
- [BookKeeper 拓扑感知配置](https://bookkeeper.apache.org/docs/reference/config#ensemble-placement)

## 与主核 / AI 的关系

主核 `engine/db/` 与 BookKeeper 的放置策略代表两种「数据位置决策」。对照两者，给 agent 四条工程启示：

1. **先问「是否存在『故障域』概念」。** 主核无（单机），BookKeeper 有（机架/区域/可用区）。**一旦引入故障域，就必须回答「同一份数据的副本要跨几个域」**。
2. **约束要落在「实际访问模式」上，不是「整体结构」上。** 「任意连续 W 个副本跨机架」比「ensemble 跨机架」正确。**主核的分区裁剪应基于「单次查询读哪些页」而非「整表分布」**。
3. **三值（FAIL/SOFT/STRICT）比布尔更贴合现实。** 「勉强可用」是常态。**主核的资源配额、索引可用性判断同样应允许「降级」状态**。
4. **替换成员时要重新校验整体约束。** 局部改动可能破坏全局性质。**主核的「替换索引/替换分区」操作同理**。
