---
project: weaviate
feature: node-discovery-health
title: 节点发现与健康：成员 gossip、就绪门与存储候选
page_type: feature
schema_version: 2
refs:
  - path: usecases/cluster/state.go
    symbols: [Init, State, AllNames, StorageCandidates, storageNodes, NodeCount, ClusterHealthScore, LocalName, configureMemberlistSettings, memberView, record, remove, snapshot]
  - path: usecases/cluster/delegate.go
    symbols: [delegate, DiskUsage, NodeInfo, spaceMsg, init, LocalState, MergeRemoteState, updater, sortCandidates, events, NotifyJoin, NotifyLeave]
  - path: usecases/cluster/membership.go
    symbols: [NodeReader, StorageCandidateLister, RaftMembership]
  - path: cluster/store.go
    symbols: [Ready, WaitToRestoreDB]
  - path: adapters/handlers/rest/middlewares.go
    symbols: [nodeReady, readyPollInterval]
  - path: cluster/bootstrap/bootstrap.go
    symbols: [Bootstrapper, Do, ready]
---

# 节点发现与健康：成员 gossip、就绪门与存储候选

## 先讲个场景

一个五节点 Weaviate 集群正在服务查询，node-4 的网卡突然不通了。运维没有手动改任何配置，但几秒之内发生了几件事：node-4 与其他节点之间的 gossip 心跳不再到达，memberlist 把它从 alive 逐步标记为 suspect；各节点按 memberlist 的怀疑倍数与 dead 节点回收时间等待，确认它确实不会回来后触发 `NotifyLeave`，把它从本地成员视图里移除；节点上承载的磁盘用量信息因为超过 8 秒更新周期而变旧，`ClusterHealthScore` 抬升，就绪探针 `nodeReady` 随之返回 false；调度新分片时 `StorageCandidates` 按各节点可用磁盘排序，已经不在成员列表或健康分不为零的节点不会被选中。这一页讲清这条"发现—判活—摘除—路由避让"的链路：成员关系怎么靠 gossip 建立、磁盘与存活状态怎么周期上报、健康分与就绪门各自卡在哪一层、以及为什么说 Weaviate 里没有单独的"分片就绪心跳"而是一种分层判定。

## 一句话职责

用 hashicorp/memberlist 的 gossip 做节点发现与故障检测，用 delegate 的 `spaceMsg` 每 8 秒在 push/pull 中交换磁盘用量并汇聚成 `ClusterHealthScore`，用 `nodeReady` 把"就绪"定义为集群服务就绪、健康分为零且模块可用，再把 `StorageCandidates` 按可用空间排序交给分片放置；不可达节点经怀疑与回收时间后被 `NotifyLeave` 从成员视图摘除，路由自然不再选它。

## 机制是什么

### 它解决什么

**第一，让节点不需要中心注册表就能互相发现。** `usecases/cluster.Init` 根据环境选 memberlist 配置（本地、WAN 或 LAN），设置名称、地址、端口，把 `delegate` 与 `events` 挂进去，然后 `memberlist.Create(cfg)` 建出 gossip 集群。`events.NotifyJoin` / `NotifyLeave` / `NotifyUpdate` 在 memberlist 的节点锁下同步回调，把节点记进或移出 `memberView`。`AllNames()` 直接从 `s.list.Members()` 取活跃成员名——这就是"此刻集群里有哪些节点"的权威来源，不是一份手维护的静态名单。

**第二，让调度知道哪个节点还有空间。** `delegate` 的 `init` 先同步算一次本机 `DiskUsage`，再起 `updater` 每 `_ProtoTTL`（8 秒）刷新一次；`LocalState` 在 TCP push/pull 时把自己的磁盘用量编成 `spaceMsg`（带 opcode 与 proto 版本）发过去，`MergeRemoteState` 把对端带来的用量连同本地时间戳写进 `Cache`。`StorageCandidates()` 先排除非存储节点，再 `sortCandidates` 按可用空间降序排——源码特意用右移 25 位（32MB）做等价判定并先随机洗牌，避免多个发起节点并发时总选到同一批机器。

**第三，把"健康"与"就绪"分成两道不同的门。** `ClusterHealthScore()` 直接返回 memberlist 的 `list.GetHealthScore()`，注释写明越低越好；`nodeReady` 要求 `ClusterService.Ready()` 为真、`ClusterHealthScore() == 0`、模块元数据可取，三者缺一不可。`Store.Ready()` 又是 `open && dbLoaded && Leader() != ""`。前者是 HTTP 层的对外就绪探针 `/v1/.well-known/ready`，后者是集群服务内部的状态门；把两者当同一个会看错故障发生在哪一层。

### 它不解决什么

**不实现一套主动的"分片就绪探针"。** 源码里没有周期探测每个分片再上报中心的机制。分片级就绪是本地的 `ensureShardLocallyReady` 一类逻辑，节点级健康来自 memberlist 的失败检测与磁盘用量交换，HTTP 级就绪来自 `nodeReady`。把这三件事合成一个"分片探针"会编造出不存在的代码。

**不做中心化的健康服务器。** 健康信息是 gossip 的分布式视图，`ClusterHealthScore` 是本节点对 memberlist 状态的聚合读数，不是某个协调者下发的结果。

**不按健康分直接拒绝业务写。** 健康分主要用于就绪展示与调度参考；分片放置经 `StorageCandidates`，副本读经 Raft 的 leader 路由与版本等待。健康分为零是就绪条件，不等于"分数非零就封死所有数据面请求"——具体拒绝点要看各条路径自己的门。

### 上下游是谁

- **发现层**：`Init` → `selectMemberlistConfig` / `configureMemberlistSettings` → `memberlist.Create`；事件经 `events.NotifyJoin` / `NotifyLeave` 落到 `memberView`。
- **状态交换层**：`delegate.init` / `updater` / `LocalState` / `MergeRemoteState` 维护 `Cache` 中的 `NodeInfo`（磁盘用量 + 时间戳）。
- **读取层**：`State.AllNames` / `StorageCandidates` / `ClusterHealthScore` 实现 `NodeReader` 与 `StorageCandidateLister` 接口。
- **就绪层**：`Store.Ready`（集群服务）与 `nodeReady`（HTTP 探针）各管一层；`Bootstrapper.Do` 用 `isStoreReady` 决定何时停止尝试加入。

<figure class="wiki-viz" data-viz="weaviate-nodediscovery-heartbeat-gantt" data-kind="timeline-gantt" data-title="各节点 gossip 与磁盘上报的时间轴甘特图"></figure>

## 数据结构长什么样

### DiskUsage、NodeInfo 与 spaceMsg

`DiskUsage` 只有 `Total` 与 `Available` 两个 uint64（字节）；`NodeInfo` 在它之上加一个 `LastTimeMilli` 记录更新时间。`spaceMsg` 把 `header`（`OpCode` + `ProtoVersion`）、`DiskUsage`、`NodeLen` 与 `Node` 名字串起来，用大端 binary 序列化。操作码 `_OpCodeDisk = 1` 表明这类消息携带的是磁盘信息，协议版本 `_ProtoVersion = 1` 供将来兼容。这些结构都很小，适合塞进 memberlist 的 push/pull 负载，不需要额外的传输通道。

### memberView 与 delegate.Cache

`memberView` 保存每个节点的主机名与元数据（数据端口、版本等），`record` / `remove` / `snapshot` 由事件回调维护；`AllNames()` 从 `list.Members()` 读的是 memberlist 的活跃成员，两者各有用途：前者是节点地址的映射，后者是"现在活着谁"。`delegate.Cache` 则是 `map[string]NodeInfo`，由 `set` / `get` / `delete` 在锁下维护，存放磁盘用量与时间戳。故障检测改的是 memberlist 的成员状态与 `memberView`，磁盘上报改的是 `Cache`，两条数据分开。

### 健康分与计时常量

`_ProtoTTL = 8 * time.Second` 既是磁盘缓存的更新周期，也参与 `minUpdatePeriod := time.Second + _ProtoTTL/3`（约 3.67 秒）这个下限，避免刷新过于频繁压垮磁盘。`configureMemberlistSettings` 把 `DeadNodeReclaimTime` 默认设为 60 秒，`SuspicionMult` 默认取 memberlist 的值；当 `MemberlistFastFailureDetection` 打开时，`SuspicionMult` 降为 1、`DeadNodeReclaimTime` 降到 1 秒——这是测试用的加速档。`TCPTimeout` 按 WAN/LAN 分别取 30 秒或 10 秒，再乘上 Raft 超时乘子；WAN 用更长超时容忍广域网延迟。`ClusterHealthScore` 没有自定义算法，就是 memberlist 的聚合分数，越低越好——所以就绪探针里写的是 `== 0` 而不是某个自定阈值。

### 成员配置参数与端口

`Init` 里选好 memberlist 配置后还有一组细节会影响发现行为。`configureMemberlistPorts` 先处理 gossip 绑定端口，再看 `AdvertisePort`：若配了 `AdvertiseAddr` 却没配 `AdvertisePort`，就用 gossip 绑定端口补上，注释明确说这是为了"避免默认落到 memberlist 的 7946 端口"——在同一个 localhost 上跑多节点调试时这一点尤其关键。`validateClusterConfig` 在建群前先校验配置合法性，错误直接 wrap 返回。`NodeMeta(limit int)` 把节点元数据（REST/gRPC 端口与版本号）编成 JSON 挂到 gossip 的 alive 消息上，超过长度上限就返回 nil——这意味着节点一旦发现对端版本与元数据，不需要额外查询就能知道该往哪个端口发数据请求。把这些字段放在一起看，才能理解"发现"不只是知道一个名字，而是同时拿到寻址与版本信息。

### 就绪的两个谓词

`Store.Ready()` = `open.Load() && dbLoaded.Load() && Leader() != ""`，三者分别对应"store 打开过""本地库已按 schema 重建""已知 leader"。`nodeReady(state)` = 非维护模式 && `ClusterService.Ready()` && `ClusterHealthScore() == 0` && 模块元数据可取。前者是集群子系统内部判定，后者是对外 HTTP 探针；`readyPollInterval` 为 1 秒，因为 `GetMeta` 可能调用模块 sidecar，轮询要节流。

## 怎么实现的

### 第 1 步：Init 建出 gossip 集群

`Init` 先 `validateClusterConfig`，再 `selectMemberlistConfig`：本机多端口调试用 `DefaultLocalConfig`，配了 `AdvertiseAddr` 用 `DefaultWANConfig`，否则 `DefaultLANConfig`。随后塞入 `cfg.Name = Hostname`、配置地址与端口、`configureMemberlistSettings` 设置超时与回收时间。构造 `State` 时把 `delegate` 的 `Name`、`dataPath`、版本与端口元数据填好，`delegate.init(diskSpace)` 算一次本机磁盘并起更新协程。最后 `cfg.Delegate = &state.delegate`、`cfg.Events = events{...}`，`memberlist.Create(cfg)` 完成建群。

### 第 2 步：磁盘用量随 push/pull 交换

`delegate.LocalState(join bool)` 在 TCP push/pull 时被调用：先 `d.set(d.Name, info)` 刷新本机缓存，再把 `DiskUsage` 与节点名打成 `spaceMsg` 返回。`MergeRemoteState(data, join)` 在收到对端状态后校验 opcode，unmarshal 出 `spaceMsg`，用 `time.Now().UnixMilli()` 作时间戳 `d.set(x.Node, info)`。这样每个节点都持有一张"各节点可用空间 + 上次更新时间"的表，且时间随消息到达刷新——这就是"新鲜度"的来源。

### 第 3 步：周期更新与候选排序

`updater(period, minPeriod, du)` 用 `_ProtoTTL` 做 ticker，每次先检查距上次更新是否超过 `minPeriod`，未超过就跳过以免压垮磁盘；超过则重新 `du(dataPath)` 并 `setOwnSpace`。`StorageCandidates()` 走 `storageNodes()`（排除非存储节点）后交给 `sortCandidates`：先 `rand.Shuffle` 打破平局偏差，再按 `Available >> 25` 降序排，32MB 以内的差异视为等价。排序结果供 `WriteTenantNodes` 在提交前为租户选放置节点。

### 第 4 步：失败检测与摘除

memberlist 自带失败检测：心跳超时后把节点标为 suspect，超过 `SuspicionMult` 推算的时限后标为 dead，超过 `DeadNodeReclaimTime` 回收。每当节点加入、更新或离开，`events.NotifyJoin` / `NotifyUpdate` 调 `e.record(node)` 把地址与元数据写进视图，`NotifyLeave` 调 `e.view.remove(node.Name)` 并 `e.d.delete(node.Name)` 清掉磁盘缓存。回调在 memberlist 的节点锁下同步执行，注释强调这是拷贝 Node 字段唯一安全的位置，异步投递会破坏顺序性。节点从活跃成员列表消失后，`AllNames()` 与 `StorageCandidates()` 自然不再包含它。

### 第 5 步：健康分与就绪探针

`State.ClusterHealthScore()` 返回 `s.list.GetHealthScore()`，分数越低越好；`nodeReady` 把它与 `ClusterService.Ready()` 一起作为硬条件，任一不满足就返回 false。启动期 `Bootstrapper.Do` 用 `isStoreReady` 轮询：节点就绪就退出引导流程；否则先尝试加入已有集群，加入失败且自己是 voter 就通知其他节点一起引导。`Bootstrapper.ready` 还检查 `needsJoinBarrier`——wiped joiner 在真正加入前虽然"就绪"也不能提前退出，否则会丢掉加入屏障。

### 第 6 步：路由只用就绪集合

查询与放置只针对可用节点。`StorageCandidates` 按可用空间排序；`WriteTenantNodes` 用 `ns.PlacementNodes(candidates, info.ReplicationFactor)` 从候选里挑；副本读的 leader 路由与 Raft 版本等待则由 `cluster/raft_query_endpoints.go` 负责。故障节点被 `NotifyLeave` 摘除后不在这两个集合里，调度与路由自然绕开它——不需要在每处查询里写"跳过失败节点"的分支。反过来，一个节点被误摘除的代价也很直接：它虽然还在运行，却不再被新分片选中，直到重新加入 memberlist 并刷新 `Cache` 中的磁盘用量；这也是 `MemberlistFastFailureDetection` 不能贸然用于生产的原因——过早摘除会把健康的节点挡在候选之外。

把上面几步连起来看：gossip 让节点彼此发现并携带元数据，`LocalState` / `MergeRemoteState` 填充磁盘视图，`StorageCandidates` 把健康成员按粗粒度可用空间排序，`WriteTenantNodes` 在 Raft 提交前把选好的节点写进租户请求，`nodeReady` 决定这个节点是否对外声明可服务。链条上每一环的输入都是上一环的输出，而不是各自独立计算：成员视图变了候选会跟着变，候选变了放置结果会跟着变，健康分变了就绪声明会跟着变。理解这条链，才能解释为什么"节点下线"不需要在数据面到处写特判——它只是让链条上游少了一个成员，下游自然少了一个选项。

<figure class="wiki-viz" data-viz="weaviate-nodediscovery-failure-flow" data-kind="flow-chart" data-title="成员失败检测与摘除的分叉判定流程图"></figure>

## 一次操作里数据怎么变

一次"node-4 网卡断了"在集群中的状态变化：

| 阶段 | 数据结构 / 调用 | 关键点 |
|---|---|---|
| 心跳停止 | memberlist gossip | 不再收到 node-4 的 alive 消息 |
| 标记怀疑 | memberlist 失败检测 | `SuspicionMult` 决定怀疑多久后判 dead |
| 回收 | `DeadNodeReclaimTime` | 默认 60 秒，测试档 1 秒 |
| 摘除 | `events.NotifyLeave` | `view.remove` + `d.delete` 清缓存 |
| 健康抬升 | `ClusterHealthScore()` | memberlist 聚合分数不再是 0 |
| 探针失败 | `nodeReady` | 就绪探针返回 false，流量不再导入 |
| 路由绕开 | `StorageCandidates` | 活跃成员与候选列表不再含该节点 |

### 成员视图与磁盘缓存各管一件事

`memberView` 回答"谁是集群成员、地址端口是什么"，`delegate.Cache` 回答"每个成员还剩多少磁盘、什么时候报的"。故障检测先动前者，磁盘上报只动后者。混为一谈会导致误判：一个磁盘上报过期的节点仍然是成员，而一个刚被摘除的节点即便缓存里还留着旧磁盘值，也不会出现在 `StorageCandidates` 里（它先过 `storageNodes()` 的成员过滤）。反过来也一样：`sortCandidates` 只在传入的成员名单里排序，它不会自己把 `Cache` 里有记录但已不在 `AllNames()` 里的节点加回来。两个数据源的交集才构成真正的放置候选，缺任何一边都不行。

### "新鲜度"来自时间戳而非轮询中心

`NodeInfo.LastTimeMilli` 在 `setOwnSpace` 与 `MergeRemoteState` 时写入，随时间推进变旧；没有中心定期去问"你还活着吗"。判活与数据新鲜度是两条独立的时间线：gossip 心跳管前者，`_ProtoTTL` 的 push/pull 管后者。理解这一点才能解释为什么健康分变坏与磁盘缓存变旧不是同一时刻发生。

### 就绪是合取，不是任一条件

`nodeReady` 的三个条件缺一不可：集群服务就绪、健康分为零、模块元数据可取。维护模式还会直接短路为 false。任何一个单独满足都不能对外声明就绪——这是刻意把"我能启动"与"我能服务"分开。举例说，一个刚启动、Raft 已选出 leader 但本地库还在重放的节点，`Store.Ready()` 为假，探针必然失败；一个本地库就绪但 memberlist 视图里还有疑节点的集群，健康分非零，探针同样失败。两个失败原因在监控上要靠不同指标区分，这也是分层判定带来的可观测性收益。

<figure class="wiki-viz" data-viz="weaviate-nodediscovery-ready-set" data-kind="collection-state" data-title="活跃成员集合与就绪存储候选此刻包含的节点状态图"></figure>

## 关键取舍

**gossip 换去中心化，代价是检测有延迟。** memberlist 不需要注册中心，但故障感知要经过怀疑与回收时间（默认 60 秒），期间节点仍可能在视图里。测试可用 `MemberlistFastFailureDetection` 把回收压到 1 秒，生产则用较慢的默认值避免抖动误摘。

**32MB 等价换并发放置多样性，代价是排序非精确。** `sortCandidates` 先洗牌再按可用空间右移 25 位排序，让多个发起节点不会总挑同一批机器；代价是候选顺序不是磁盘余量的精确排名，只是粗分档。

**健康分与就绪分离换可观测性，代价是两套判定要对齐。** `ClusterHealthScore` 反映 gossip 视图，`Store.Ready` 反映本地库与 leader 状态，`nodeReady` 把两者与模块状态合起来；好处是能区分"节点没起来"和"集群不健康"，代价是排查时要看多层。

**磁盘上报走 push/pull 换低耦合，代价是信息有 8 秒量级延迟。** `LocalState` / `MergeRemoteState` 借用 memberlist 的 TCP 同步，不另开通道；代价是缓存里的磁盘值最多滞后一个 `_ProtoTTL` 周期，且更新过频会被 `minUpdatePeriod` 主动跳过。

## 边界与常见误解

**误解一：以为 Weaviate 有个中心健康服务在轮询探针。** 不。健康来自 memberlist gossip 的失败检测与各节点 `ClusterHealthScore` 的本地读数，没有中心裁判。

**误解二：以为有专门的"分片就绪上报"每周期发给调度器。** 不。分片就绪是本地判定，节点级健康来自 memberlist，HTTP 级就绪来自 `nodeReady`；源码里没有周期上报每个分片就绪状态的探针。

**误解三：以为 `StorageCandidates` 按精确剩余空间排序。** 不。它先随机洗牌，再按 `Available >> 25`（32MB 粒度）降序，粒内视为等价——注释明说是 "rough estimate"。

**误解四：以为健康分非零就会拒绝所有请求。** 不。健康分是 `nodeReady` 的条件之一与调度参考；数据面的具体拒绝点由各自路径的门决定，不能一概而论。

**误解五：以为 `MemberlistFastFailureDetection` 是生产推荐档。** 不。注释写明 "mostly for testing purpose"，它把 `SuspicionMult` 设为 1、`DeadNodeReclaimTime` 设为 1 秒，生产用默认值更稳。

**误解六：以为摘除节点只要把它从磁盘缓存删掉。** 不。`NotifyLeave` 同时 `view.remove` 与 `d.delete`，并从 memberlist 的活跃成员里消失；只删缓存不会让路由绕开它。

**误解七：以为 `nodeReady` 只查集群服务。** 不。它还要健康分为零、模块元数据可取，且非维护模式；`readyPollInterval` 为 1 秒是因为 `GetMeta` 可能调 sidecar。

**误解八：以为 `Bootstrapper` 一发现就绪就退出。** 不。`ready()` 还看 `needsJoinBarrier`，wiped joiner 在加入屏障达成前不能提前退出，否则会丢失恢复 barrier。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `usecases/cluster/state.go` | `Init` / `AllNames` / `StorageCandidates` / `ClusterHealthScore` | 建群、成员读取、候选排序与健康分 |
| `usecases/cluster/delegate.go` | `spaceMsg` / `LocalState` / `MergeRemoteState` / `updater` / `NotifyLeave` | 磁盘交换、周期刷新与摘除 |
| `usecases/cluster/membership.go` | `NodeReader` / `StorageCandidateLister` | 读取接口的契约 |
| `cluster/store.go` | `Ready` / `WaitToRestoreDB` | 集群服务内部就绪门 |
| `adapters/handlers/rest/middlewares.go` | `nodeReady` | 对外就绪探针的合取条件 |
| `cluster/bootstrap/bootstrap.go` | `Bootstrapper` / `ready` | 加入与引导的就绪判定 |

## 参考

- [Weaviate 文档：集群架构](https://docs.weaviate.io/weaviate/concepts/architecture)：节点发现与高可用的总体说明。
- [HashiCorp memberlist 文档](https://github.com/hashicorp/memberlist)：gossip 成员管理、失败检测与 push/pull 状态交换的权威资料。
- [Weaviate 源码：usecases/cluster/delegate.go](https://github.com/weaviate/weaviate/blob/main/usecases/cluster/delegate.go)：磁盘状态交换与候选排序的实现。

## 与主核 / AI 的关系

这一页的可迁移经验是**把"发现""健康""就绪"拆成三条独立时间线**：gossip 管成员发现与故障检测，周期状态交换管资源视图，就绪探针把多层状态合成一个对外的布尔。三者混在一起会让"节点还活着但磁盘快满"这类中间状态无法表达；分开之后每一层都能单独观测与调参。对 AI 工程尤其适用——推理集群里模型 worker 的注册、心跳、资源上报与对外就绪本就是不同频率与不同失败模式的事，照此分层可以让调度只在真正就绪的 worker 上放任务，而资源视图的 8 秒级滞后被显式接受而不是被误当成即时真相。另一个细节值得记下：`sortCandidates` 用 32MB 等价粒度加随机洗牌来避免并发放置的热点，这种"粗分档 + 随机化打破平局"的手法在多调度器争抢同一批资源时同样好用。
