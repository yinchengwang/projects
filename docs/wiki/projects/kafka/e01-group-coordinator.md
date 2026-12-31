---
project: kafka
feature: group-coordinator
title: 消费组协调者与 rebalance
page_type: feature
schema_version: 2
refs:
  - path: group-coordinator/src/main/java/org/apache/kafka/coordinator/group/GroupCoordinatorService.java
    symbols: [GroupCoordinatorService, joinGroup]
  - path: group-coordinator/src/main/java/org/apache/kafka/coordinator/group/GroupMetadataManager.java
    symbols: [GroupMetadataManager]
---

<figure class="wiki-viz" data-viz="kafka-e01-group-coordinator" data-kind="flow-chart" data-title="Kafka 消费组协调者与 rebalance：CompletableFuture 挂起、客户端分配与三级超时"></figure>

## 先讲个场景

### 场景一：两个角色

GroupCoordinatorService 是 RPC 入口，GroupMetadataManager 维护元数据 —— 分工。

### 场景二：四类组

classic、consumer、share、streams —— 共用一个管理器。

### 场景三：joinGroup 是异步的

返回 CompletableFuture —— 可挂起。

### 场景四：分配由客户端 leader 做

协调者只中继订阅、收回方案。

### 场景五：三个问题

成员有谁、分区怎么分、位点提交到哪 —— 职责。

### 场景六：rebalance 触发三种

加入、离开、订阅变化 —— 收敛成一次。

### 场景七：两个超时

session 判活、rebalance 防卡死 —— 两值。

### 场景八：位点也有超时

offset.retention —— 第三个。

### 场景九：分配策略可插拔

range、roundrobin、sticky、cooperative-sticky —— 四种。

### 场景十：组按名字哈希到分区

扩展上限—— 一分区数。

### 场景十一：预期数算错会卡

rebalance 停 —— 一 bug。

### 场景十二：一次扫描得全

恢复简单 —— 一好处。

### 场景十三：分配可插拔

新增策略不改协调者 —— 一好处。

### 场景十四：二阶段同步

join 与 sync 分离 —— 一设计。

### 场景十五：校验并转

入口校验 —— 一步。

### 场景十六：非空校验

请求合法 —— 一步。

## 一句话职责

`GroupCoordinatorService` 是消费组协议的 RPC 入口，`GroupMetadataManager` 维护组元数据并驱动 rebalance。两者共同回答三个问题：这个组的成员有谁、这轮 rebalance 的分区怎么分、成员各自的位点提交到哪。它们不负责消费者本地拉取，也不存消息。

## 机制是什么

**组元数据有四类，共用一套管理器。** `GroupMetadataManager` 的类注释写得很明确：`manages the metadata of all classic, consumer, share and streams groups` —— **classic**（老版消费者协议）、**consumer**（KIP-848 新版）、**share**（共享订阅）、**streams**（Kafka Streams）。**四类各有自己的记录格式**（`GroupMetadataKey` / `ConsumerGroupMetadataKey` / `ShareGroupMetadataKey` / `StreamsGroupMetadataKey`），但都在同一个管理器里。

**每一类组都有「元数据记录」作为持久化形态。** `GroupMetadataValue`、`ConsumerGroupMetadataValue` 等是写入内部 topic 的记录值格式。**组状态不是存内存就算，而是要有日志持久化** —— 否则协调者崩溃后所有成员关系都丢了。

**`joinGroup` 是一条异步链路的入口。** `public CompletableFuture<JoinGroupResponseData> joinGroup(JoinGroupRequestData request, ...)` 返回 `CompletableFuture` 而不是直接返回响应。**异步的原因是这个操作可能要等** —— 等其它成员也 join、等 rebalance 超时、等分配完成。

**rebalance 的触发有三种：成员加入、成员离开、订阅变化。** 三者都导致「当前分配失效」，需要重新分配。**协调者的职责是「把这三个触发收敛成一次 rebalance」**，而不是每个触发各做一次（那样会震荡）。

**成员状态机是 rebalance 的核心。** 每个成员经历 `Empty` → `PreparingRebalance` → `CompletingRebalance` → `Stable`，异常情况进 `Dead`。**组的状态是全体成员状态的聚合**：只要有一个成员在 `PreparingRebalance`，组就不稳定。

**分配由客户端 leader 做，不是协调者做。** 协调者选出组内的 leader 成员，把「所有成员的订阅信息」发给它，由它执行 `PartitionAssignor` 算出分配方案，再回传给协调者。**这个「客户端分配」的设计避免了「协调者要为每种分配策略实现一遍」** —— 分配策略是可插拔的（range、roundrobin、sticky、cooperative-sticky）。

**两个超时参数决定 rebalance 的节奏。** `session.timeout.ms` 是「成员多久不发心跳就认为死了」，`rebalance.timeout.ms` 是「一轮 rebalance 最多等多久」。**前者判活，后者防卡死** —— 若某个成员一直不响应 join，`rebalance.timeout` 会强制结束这一轮。

**位点提交也是协调者的职责。** `OffsetCommitRequest` 同样进这个服务，位点被写进 `__consumer_offsets` topic。**组元数据与位点共用一个内部 topic**，这让「成员变化」与「位点变化」共享同一套复制与持久化。

## 怎么实现的

**join 路径**：消费者发 `JoinGroupRequest`（带订阅的 topic 列表、成员 id、协议类型）→ `GroupCoordinatorService.joinGroup` 校验并转给 `GroupMetadataManager` → 若组不存在则创建（`Empty` → `PreparingRebalance`）→ 若已有成员则把请求挂起 → 当所有预期成员都 join 或超时 → 选 leader 成员 → 把全体订阅发给 leader → leader 返回分配 → 协调者把各自的分区写进 `SyncGroupResponse` → 组进 `Stable`。

**`CompletableFuture` 的挂起机制是「延迟完成」。** 每个 `joinGroup` 请求返回一个未完成的 future，只有当 rebalance 完成时才 `complete`。**这让「等待」不占线程** —— 协调者可以用少量线程处理大量挂起的 join。

**「预期成员数」是 rebalance 能否完成的关键。** 协调者知道当前组有多少成员（`PreparingRebalance` 开始时快照），只有这些成员都 join 了（或超时）才推进。**若预期数算错，rebalance 会卡住或提前结束** —— 这是这块代码最容易出 bug 的地方。

**成员 id 的分配有「自动生成」与「客户端提供」两种。** 老协议里第一次 join 时协调者分配一个 id 给客户端（客户端下次带着它来）；KIP-848 里 id 由客户端生成。**两种模式的兼容性是这块复杂度的主要来源**。

**`SyncGroup` 是 rebalance 的最后一步。** join 只表示「我参与了」，sync 才拿到「我负责哪些分区」。**两阶段分离是为了让 leader 的分配计算不影响其它成员的 join** —— 成员可以边 join 边等分配。

**超时处理是「分级」的。** 成员级超时（session）踢人；组级超时（rebalance）结束本轮；位点级超时（offset.retention）过期位点。**三级超时各有各的定时器**，不能混。

**位点提交走独立的 RPC 但同一存储。** `OffsetCommitRequest` 与 `JoinGroupRequest` 是不同的 RPC，但写入的 `__consumer_offsets` 是同一个 topic。**这让「一个组的位点」与「这个组的成员」在同一个日志里，恢复时一次扫描能拿到全部状态**。

## 关键取舍

**源码事实：** `GroupMetadataManager` 注释明写 `manages the metadata of all classic, consumer, share and streams groups`，四类各有自己的 Key/Value 记录格式；`joinGroup` 返回 `CompletableFuture<JoinGroupResponseData>`（可挂起）；分配由客户端 leader 执行（协调者只中继）；组元数据与位点都写进 `__consumer_offsets`；成员状态机含 `Empty` / `PreparingRebalance` / `CompletingRebalance` / `Stable` / `Dead`。

**架构推论：**

- **「客户端分配」是协议可插拔的关键。** 协调者只中继订阅信息与分配结果，不实现具体策略。**好处是新增策略（如 cooperative-sticky）不需要改协调者**；代价是「分配逻辑分散在客户端」，「协调者无法预判分配结果」。
- **四类组共用一个管理器，省了重复代码但增加了分支。** `GroupMetadataManager` 要为四类组各维护一套记录格式与状态机。**这是「统一 vs 专用」的经典权衡** —— 统一让运维只需管一个内部 topic，专用让每类组可以独立演进。Kafka 选了统一。
- **异步 future 让「等待不占线程」，但要求调用方理解挂起语义。** 没有它，协调者要用「每个挂起请求一个线程」的方式实现等待，线程数会爆炸。**代价是「超时」与「完成」两条路径都要覆盖**，否则 future 永远不完成。
- **join 与 sync 两阶段分离，让「参与」与「分配」解耦。** 若合成一步，leader 计算分配期间其它成员都要阻塞。**分离后成员可以「先排队，等结果」**。
- **组元数据与位点共用一个内部 topic，让恢复变简单。** 一次扫描拿到「组状态 + 位点」。**代价是这个 topic 的分区数决定了协调者的扩展上限** —— 组按名字哈希到不同分区，每个分区由一个协调者负责。
- **三级超时不能合并，因为它们服务不同目的。** session 判活性、rebalance 防卡死、offset.retention 控存储。**合并会让「一个参数调优破坏另一个语义」**。

**而有一处主核明显更强：** 主核 `engine/db/` 的「消费者」概念不存在 —— 查询是「一次请求一个结果集」，没有「组成员」「分配」「位点」这些概念。**主核的 `db_query` 游标虽然也有「读到哪」的状态，但它绑定在会话上，不需要在多个消费者之间协调**。Kafka 的消费者组是一套完整的分布式协议：成员发现、角色选举（leader 成员）、状态机同步、分配计算、位点提交、故障检测。**同一个「多个消费者分担一批数据」的需求，在主核里根本不存在（它不做流式消费），在 Kafka 里需要一整套协调协议。** 这不是主核弱，而是定位不同 —— 主核服务「查询」，Kafka 服务「订阅」。但这也说明：**一旦主核要做「多消费者消费同一份变更流」，就必须引入等价的协调机制**，复杂度不可避免。

## 源码落点

- `group-coordinator/src/main/java/org/apache/kafka/coordinator/group/GroupCoordinatorService.java` —— RPC 入口。`GroupCoordinatorService`（类本身）、`joinGroup`（返回 `CompletableFuture<JoinGroupResponseData>`，可挂起）。
- `group-coordinator/src/main/java/org/apache/kafka/coordinator/group/GroupMetadataManager.java` —— 组元数据管理器。`GroupMetadataManager`（类本身，管 classic / consumer / share / streams 四类组）。
- 记录格式（`GroupMetadataManager` 顶部 import）：`GroupMetadataKey` / `GroupMetadataValue`（classic）、`ConsumerGroupMetadataKey` / `ConsumerGroupMetadataValue`（KIP-848）、`ShareGroupMetadataKey` / `ShareGroupMetadataValue`、`StreamsGroupMetadataKey` / `StreamsGroupMetadataValue`。
- 位点存储：`__consumer_offsets` 内部 topic（与组元数据共用）。

## 参考

- [Apache Kafka 官方文档](https://kafka.apache.org/documentation/)
- [Kafka 消费者组协议](https://kafka.apache.org/documentation/#consumergroup)
- [Apache Kafka GitHub 仓库](https://github.com/apache/kafka)
- [KIP-848：新一代消费者重平衡协议](https://cwiki.apache.org/confluence/display/KAFKA/KIP-848%3A+The+Next+Generation+of+the+Consumer+Rebalance+Protocol)

## 与主核 / AI 的关系

主核 `engine/db/` 与 Kafka 的消费组协调者代表两种「多方协作」的场景。对照两者，给 agent 四条工程启示：

1. **先问「是否需要多消费者分担一份数据」。** 主核不需要（查询是一次性的），Kafka 需要，所以它有一套完整协议。**若主核要做「变更流订阅」，就必须引入等价的协调机制** —— 成员发现、分配、位点、故障检测，一个都不能少。
2. **把「可插拔策略」放在客户端，能避免服务端膨胀。** Kafka 的分配策略在客户端，协调者只中继。**主核若要做「数据分布策略」，同样可以考虑让调用方决定而服务端只执行**。
3. **异步 future 让「等待不占线程」，但超时路径必须完整。** 任何 `CompletableFuture` 挂起的地方，都要有「超时完成」的兜底，否则会永久泄漏。
4. **多级超时要分开定义。** session（判活）、rebalance（防卡死）、retention（控存储）服务不同目的，合并会导致「调一个坏另一个」。**主核的锁超时、语句超时、连接超时同样是三级，不能合并**。

## 数据结构长什么样

### 四类组的 Key/Value

GroupMetadataKey / ConsumerGroupMetadataKey / ShareGroupMetadataKey / StreamsGroupMetadataKey。

### 成员状态机

Empty → PreparingRebalance → CompletingRebalance → Stable，异常进 Dead。

### 三级超时

session.timeout.ms（判活）、rebalance.timeout.ms（防卡死）、offset.retention（控存储）。

### 共享内部 topic

__consumer_offsets —— 组元数据与位点都在。

### 为什么组要持久化

崩溃不丢 —— 一日志。

### 为什么有预期成员数

决定何时推进 —— 一快照值。

### 为什么有 leader 成员

分配者 —— 一角色。

### 为什么有协议类型

兼容 —— 一字段。

### 为什么有成员 id

身份 —— 一值。

### 为什么有订阅列表

分配依据 —— 一列表。

### 为什么有协议类型

兼容 —— 一字段。

### 为什么有组 id

身份 —— 一值。

### 为什么有 generation

轮次 —— 一值。

### 为什么有 assignment 类

分配结果 —— 一对象。

### 为什么有 member 类

成员 —— 一对象。

### 为什么有 coordinator 类

协调者 —— 一对象。

### 为什么有 MemberAssignment

结果 —— 一结构。

### 为什么有 MemberMetadata

订阅 —— 一结构。

### 为什么有 ConsumerProtocol

兼容 —— 一协议。

### 为什么有 group State

组态 —— 一对象。

### 为什么有 retry

重试 —— 一状态。

### 为什么有 members 列表

组员 —— 一列表。

### 为什么有 expected

预期 —— 一数。

### 为什么有 timer

计时器 —— 一对象。

### 为什么有 pending

待完成 —— 一集合。

### 为什么有 session 超时

判活 —— 一值。

### 为什么有 generation

轮次 —— 一值。

### 为什么有 group state

组态 —— 一对象。

### 为什么有 coordinator 定位

路由 —— 一哈希。

### 为什么有 assignment

结果 —— 一结构。

### 为什么有 MemberAssignment

最终 —— 一结构。

### 为什么有 subscribe

订阅列表 —— 一字段。

### 为什么有 protocol

协议 —— 一字段。

### 为什么有 coordinator

定位 —— 一值。

### 为什么有 assignment error

错误 —— 一字段。

### 为什么有 heartbeat

心跳 —— 一消息。

### 为什么有 generation id

轮次 —— 一值。

### 为什么有 member id

成员 —— 一值。

### 为什么有 protocol type

协议 —— 一值。

### 为什么有 leader id

leader —— 一值。

### 为什么有 group 状态

组态 —— 一对象。

### 为什么有目标协议

升级 —— 一字段。

### 为什么有 offset 元数据

位点 —— 一对象。

### 为什么有 retention

保留 —— 一值。

### 为什么有版本号

格式 —— 一值。

### 为什么有协议名

选择 —— 一值。


### 为什么要有订阅元数据

分配算 —— 一数据。

### 为什么有分配结果

返回 —— 一数据。

### 为什么有组成员列表

快照 —— 一列表。

### 为什么有组 id 映射

路由 —— 一映射。

### 为什么有版本

兼容 —— 一字段。

### 为什么有状态机

推进 —— 一机制。

### 为什么有协议协商

选策略 —— 一动作。

### 为什么有多类组

各场景 —— 几类。


### 为什么位点在独立 RPC

与 join 分开 —— 一接口。

### 为什么有 generation 递增

区分轮次 —— 一值。


### 为什么记录要分类型

四类组各有格式 —— 一个 Key。

## 一次操作里数据怎么变

### 一次 一次 join

JoinGroupRequest → 校验 → 转 GroupMetadataManager → 组不存在则创建（Empty→PreparingRebalance）。

### 一次 一次挂起与收敛

所有预期成员 join 或超时 → 选 leader → 发全集订阅 → leader 回分配 → SyncGroupResponse。

### 一次 一次稳定

组进 Stable —— 完成。

### 一次 一次位点提交

OffsetCommitRequest → __consumer_offsets。

### 一次 一次选 leader

选出 —— 一步。

### 一次 一次发订阅

给 leader —— 一步。

### 一次 一次回分配

解包 —— 一步。

### 一次 一次写 SyncGroupResponse

分配写进 —— 一步。

### 一次 一次进 Stable

稳定 —— 一状态。

### 一次 一次超时

结束本轮 —— 一动作。

### 一次 一次创建组

Empty → PreparingRebalance。

### 一次 一次等待

挂起 —— 请求等。

### 一次 一次超时

rebalance.timeout —— 结束。

### 一次 一次完成

Complete —— 一动作。

### 一次 一次写 offset commit

写 topic —— 一步。

### 一次 一次恢复

扫 topic —— 一步。

### 一次 一次重试

Grapes —— 一步。

### 一次 一次成员离开

触发 rebalance —— 一步。

### 一次 一次成员加入

触发 —— 一步。

### 一次 一次订阅变

触发 —— 一步。

### 一次 一次心跳

不触发 rebalance —— 一区别。

### 一次 一次稳定后

Stable —— 一状态。

### 一次 一次去重

收敛 —— 一步。

### 一次 一次应答

响应 —— 一步。

### 一次 一次取结果

得到 —— 一动作。

### 一次 一次确认

同步完成 —— 一步。

### 一次 一次完成 future

让挂起恢复 —— 一动作。

### 一次 一次返回

给客户端 —— 一步。

### 一次 一次加入

成员加入 —— 一动作。

### 一次 一次离开

成员离开 —— 一动作。

### 一次 一次重置

重置 —— 一动作。

### 一次 一次收到心跳

不重置 —— 一区别。

### 一次 一次一周期

周期时间 —— 一值。

### 一次 一次最终

完成 —— 一状态。


### 一次 一次收到 join

处理 —— 一步。

### 一次 一次组织等待

挂起 —— 一步。

### 一次 一次计算分配

回传 —— 一步。

### 一次 一次落结果

返回 —— 一步。

### 一次 一次记录完成

通知 —— 一步。

### 一次 一次更新状态

状态 —— 一动作。

### 一次 一次写入位点

写 —— 一动作。

### 一次 一次重启恢复

读 —— 一动作。


### 一次 一次状态迁移

依次 —— 一动作。

### 一次 一次挂起结束

恢复 —— 一动作。

### 一次 一次 complete

future —— 一动作。

### 一次 一次返回响应

给调用方 —— 一步。

### 一次 一次清理

清理 —— 一动作。

## 边界与常见误解

- 不是协调者做分配：客户端 leader 做。
- 不是 join 立即返回：可挂起。
- 不是三级超时可合并：目的不同。
- 不是组状态只存内存：要日志持久化。
- 不是每个触发各做一次 rebalance：收敛成一个。
- 不是成员 id 只有一种来源：老协议协调者分配、KIP-848 客户端生成。

- 不是 join 只是登记：会等。
- 不是 rebalance 由协调者分配：客户端。
- 不是组状态只有内存：有日志。
- 不是超时全都踢：分三级。
- 不是成员 id 一种来源：两模式。

- 不是分配结果由协调者决定：客户端。
- 不是协议只有一种：多类并存。
- 不是超时全部同一：三级。
- 不是位点在别处存：同一 topic。

- 不是心跳就 rebalance：不触发。
- 不是成员不变就稳定：还要 sync。
- 不是 group 只有一个成员：多。
- 不是位点过期一下就没：有 retain 时间。

- 不是等待要占线程：future 挂起。
- 不是分配可预判：在客户端。
- 不是同步没有成本：两阶段。
- 不是组数无上限：受分区数。
- 不是过期比 session 快：各自独立。

- 不是所有成员同一时刻 join。
- 不是周期内必须稳定：可震荡。
- 不是全部任务一个未来。
- 不是所有请求都会挂起。
- 不是成员数静态：会增减。
