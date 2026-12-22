---
project: milvus
feature: proxy-channel-blacklist-retry
title: Proxy 渠道黑名单：查询失败节点的渠道级剔除与重试
page_type: feature
schema_version: 2
refs:
  - path: internal/proxy/shardclient/channel_blacklist.go
    symbols: [ChannelBlacklist, NewChannelBlacklist, cleanupLoop, cleanup, Add, GetBlacklistedNodes, Clear]
  - path: internal/proxy/shardclient/lb_policy.go
    symbols: [LBPolicyImpl, NewLBPolicyImpl, Execute, ExecuteOneChannel, ExecuteWithRetry, selectNode, GetShard]
  - path: internal/proxy/shardclient/look_aside_balancer.go
    symbols: [LookAsideBalancer, SelectNode, checkQueryNodeHealthLoop, trySetQueryNodeUnReachable, trySetQueryNodeReachable]
  - path: internal/proxy/shardclient/resource_group_scope.go
    symbols: [scopedChannelWorkload, scopedCollectionWorkload]
  - path: internal/proxy/dql/task_search.go
    symbols: [SearchTask, Execute, searchShard]
  - path: internal/proxy/proxy.go
    symbols: [Proxy]
  - path: pkg/util/paramtable/component_param.go
    symbols: [ReplicaBlacklistDuration, RetryTimesOnReplica, RetryTimesOnHealthCheck]
---

# Proxy 渠道黑名单：查询失败节点的渠道级剔除与重试

## 先讲个场景

一个集合被分在两个虚拟渠道 `ch0`、`ch1` 上，每个渠道都有几个查询节点副本。此刻 `ch0` 的主节点 Q1 进程卡住了，发过去的搜索过了截止时间；同时 `ch1` 是健康的。排在队列里的下一次搜索还会来。有没有必要每次都先撞上 Q1、等满一个截止时间再换节点？如果答案是“没有必要”，那么“以后不要再挑 Q1”这个决定应该记在哪里，记多久，什么时候可以重新试 Q1？

`ChannelBlacklist` 正是这个决定的载体：它按渠道记住“最近在这里失败过的节点”，并带过期时间；`LBPolicyImpl.ExecuteWithRetry` 在每次选点前读取这张表，把命中节点放进排除集合。这里没有跨渠道的全局“慢节点名单”，没有看门狗周期扫描所有节点的心跳水位，也没有让 `ch1` 为 `ch0` 的卡顿买单——黑名单的键是渠道名，值是节点号到过期时刻的映射，全部在单个 Proxy 进程的内存里。

需要先纠一个提法：特性清单里 `g6.6` 的「看门狗与慢节点隔离」在当前源码树中没有对应实现。全仓检索 `watchdog`、`slowNode`、`SlowConsumer` 找不到这样一个按水位判定“标慢”、再“摘流量”的组件；流式侧只存在若干把“慢”写进日志或指标的地方。本篇按源码实际存在的机制写：失败驱动的渠道级剔除。

<figure class="wiki-viz" data-viz="milvus-blacklist-retry-loop" data-kind="trace-path" data-title="单次失败的轨迹：选点、执行、入表、下一轮被排除"></figure>

## 一句话职责

`ChannelBlacklist` 是 Proxy 分片客户端里的一张“渠道 → 节点 → 过期时刻”的内存表，由 `LBPolicyImpl` 在分片级读路径失败后写入、在选点时读取，用来让后续重试跳过刚刚失败的节点，并在租约到期后自动把它放回候选。它是请求级熔断的粗糙版本：按结果触发、按渠道隔离、按时间恢复，不提供跨 Proxy 的共享，也不基于任何持续的健康指标。

## 机制是什么

### 因失败而写入

`ChannelBlacklist.Add(channel, nodeID)` 只在 `ExecuteWithRetry` 观察到一个不可立即归因于请求本身的失败后被调用：拿不到 delegator 客户端，或 `workload.Exec` 返回错误。取客户端失败时，除调用方主动取消外，一律入表；执行出错时，输入错误与 `ErrSegcoreUnsupported` 直接返回且不入表，可重试的系统错误只加入“本请求排除集”，其他错误才入表。是否入表是三态判断，不是“只要出错就拉黑”。

### 按渠道隔离

`blacklist` 字段是 `map[string]map[int64]time.Time`：外层键是 `workload.Channel`，内层键是节点号。Q1 在 `ch0` 上失败，只影响 `ch0` 的下一次选点；同一个 Q1 若是 `ch1` 的 leader，`ch1` 的查询照常路由过去。这与 `LookAsideBalancer` 里按节点记的 `metricsMap[*].unavailable` 是两套并存的机制，语义不同：那个来自心跳检查失败计数，这个来自请求结果。

### 按配置过期

`Add` 读取 `proxy.replicaBlacklistDuration`（默认 30s）。若配置值不大于零，`Add` 直接返回，黑名单整体形同禁用——但 `ExecuteWithRetry` 里按请求的排除集仍然工作。过期条目不是只会堆着：`GetBlacklistedNodes` 在读取时就用 `now.Before(expireAt)` 过滤，`cleanupLoop` 按 `proxy.replicaBlacklistCleanupInterval`（默认 10s）定期整表清扫，空渠道键一并删掉。注意这带来一个“不会立刻恢复”的性质：从最后一次写入算起租约到期，但真正被重新选到要等下一次 `GetBlacklistedNodes` 读，而那每次选点前都会发生，所以实际生效点是租约到期之后的下一次尝试。

### 不覆盖全部候选时使用

`selectNode` 把黑名单节点并入 `excludeNodes` 后过滤服务候选。如果所有可用 leader 都被排除（且不是刚刷新过缓存），`selectNode` 就地 `excludeNodes.Clear()` 并继续选：宁可让某个请求再撞一次刚失败的节点，也不能让这个渠道永远没有候选。这是一种“局部可用性优先于记忆正确性”的取舍。

## 数据结构长什么样

### 表本身：三层嵌套的时效映射

`ChannelBlacklist` 的字段只有一把读写锁、那张三层映射，以及关闭通道和等待组：

| 字段 | 类型 | 含义 |
|---|---|---|
| `mu` | `sync.RWMutex` | 保护 `blacklist`；读路径 `GetBlacklistedNodes` 持读锁，写路径 `Add`、`Clear`、`cleanup` 持写锁 |
| `blacklist` | `map[string]map[int64]time.Time` | 渠道名 → 节点号 → `expireAt`（`time.Now().Add(duration)`） |
| `closeCh` | `chan struct{}` | `Close` 关闭它通知 `cleanupLoop` 退出 |
| `closeOnce`、`wg` | `sync.Once`、`sync.WaitGroup` | 保证重复关闭安全，并等待清扫循环结束 |

键的选择让“这张表有多大”完全由渠道数与每个渠道上的失败节点数决定，而不是节点总数或集合总数。表中没有请求号、没有时间水位、没有错误原因——它只记“最近失败过，到点前别再选”；失败原因只进日志。

<figure class="wiki-viz" data-viz="milvus-blacklist-table-states" data-kind="collection-state" data-title="同一张表在不同时刻：入表、读取时过滤、清扫删除"></figure>

### 使用它的三组集合

`ExecuteWithRetry` 一次调用内维护三组互相独立的候选排除信息，另有宿主字段记录跨调用的状态：

| 名称 | 类型 | 存活范围 | 用途 |
|---|---|---|---|
| `blacklist`（局部变量） | `[]int64` | 一次 `tryExecute` 内部 | 进入选点前从 `ChannelBlacklist` 读出的当前有效集合的快照 |
| `requestExcludedNodes` | `typeutil.NewUniqueSet()` | 一次 `ExecuteWithRetry` 调用 | 记本轮已在这个请求上尝试失败的可重试节点，刷新后发现候选全被排除时清空 |
| `excludeNodes` | `*typeutil.UniqueSet` | `selectNode` 内部 | 上面的并集，传给 balancer 前先按资源组过滤候选 |
| `LBPolicyImpl.blacklist` | `*ChannelBlacklist` | 整个 Proxy 生命周期 | 跨请求的渠道黑名单 |

`typeutil.UniqueSet` 的键就是节点号，去重由集合完成：同一个节点既在黑名单里、又被本请求排除，或在同一请求里失败两次，都不会让排除列表变长。`selectNode` 返回的释放函数也值得列入“状态”：`LookAsideBalancer.SelectNode` 在被调用时就把本次请求的 `Nq` 加到节点的 `executingNQ` 计数上，并把一个 `release` 闭包交还给调用方；`ExecuteWithRetry` 用 `defer release()` 保证无论本次尝试成功、失败还是被取消，这笔“在途查询量”都会在退出时扣回。因此读这张表时看到的“谁被排除”不影响负载统计，失败尝试同样先记入、后释放，选点打分始终基于当前未完成的请求量，而不是历史黑名单。

三者的可见性不同：`requestExcludedNodes` 是请求作用域的（下一次请求不记得），`ChannelBlacklist` 是进程作用域的（下一个请求记得，但要等 `Add` 被触发），`LookAsideBalancer.metricsMap` 才在节点作用域、由周期心跳维护。

### 候选节点的形态

`selectNode` 读到的 `shardLeaders` 是 `[]NodeInfo`，每项带有 `NodeID`、`Serviceable` 与资源组。资源组过滤 `FilterByResourceGroup` 先于排除集合生效，所以“所有候选都被排除”的判断只算本次请求实际范围内的 leader：一个限定在资源组 A 的请求，不会因为 A 组唯一 leader 被拉黑、而渠道上还有 B 组 leader，就认为自己已无路可走；反过来，A 组没有可用 leader 时后文会看到它得到可重试错误而不是直接非可重试。

## 怎么实现的

### 入口：从集合级任务到渠道级尝试

搜索（`SearchTask.Execute`）在旧路由下构造 `CollectionWorkLoad`，其 `Exec` 字段是一个签名固定的回调 `func(ctx, nodeID, QueryNodeClient, channel) error`——`SearchTask.searchShard`。`LBPolicyImpl.Execute` 先取渠道列表（`GetShardLeaderList`），单渠道时直接走 `ExecuteWithRetry`，多渠道时用 `errgroup` 为每个渠道并发发起一次 `ExecuteWithRetry`。也就是说，黑名单是在**渠道级**尝试里判断的：一个集合的搜索会扇出到多个渠道，每个渠道独立经历“读黑名单 → 选点 → 执行 → 也许入表”。`ExecuteOneChannel` 是“随便哪个渠道完成即可”的变体，供只需命中单渠道的调用者使用。

### 读黑名单发生在每一次尝试的开头

`tryExecute` 的第一行动作就是 `lb.blacklist.GetBlacklistedNodes(workload.Channel)`。注释写得很直白：每次重试都取一次，才能把刚刚被上一次尝试拉黑、或刚刚过期的节点纳入当前视图。读方法本身返回一个新切片：持读锁遍历未过期条目并 append，返回值不引用内部结构，所以后续调用拿着这个切片不需要再持锁。

### 选点：资源组、可服务性、排除集三者叠加

`selectNode` 的流程是：先按请求资源组过滤出候选；若过滤后为空而请求有组范围，返回 `ErrCollectionNotFullyLoaded`（可重试），让调用方走刷新路径；否则把 `excludeNodes` 从候选中去掉，分出 `candidateNodes` 与其中 `Serviceable` 的子集；若 `candidateNodes` 为空，返回 `ErrChannelNotAvailable`；若有首选节点 `PreferredNodeID` 且它在 `serviceableNodes` 里，直接使用；否则 `RegisterNodeInfo` 后交给策略的 `SelectNode`，优先从 `serviceableNodes` 里挑，没有可服务节点就在全部 `candidateNodes` 里挑；最后校验选出的节点确实在候选集内，否则把它从负载统计里释放并报 `ErrNodeNotAvailable`。

### 全部候选被排除时的就地清空

`selectNode` 还有一条兜底：如果 `withCache == false`（即这次是刷新后的选点）且所有 leader 都被排除，就 `excludeNodes.Clear()` 再选，并打一条警告。因为 `excludeNodes` 是 `selectNode` 的指针参数，这一清空会立即影响外层 `requestExcludedNodes`——它正是传进来的那个集合：一个请求在刷新后发现渠道上每个 leader 都被试过了，就重新允许尝试它们，而不是报“没有候选”让客户端自己重试。

### 失败分流：四种结局

`workload.Exec` 返回错误后，`ExecuteWithRetry` 依次判断：有错误 → 调用方主动取消则不入表、直接返回 `false, err`（`retry.Handle` 据此停止）；输入错误或 `ErrSegcoreUnsupported` 同样直接返回、不入表；可重试的系统错误把该节点加入 `requestExcludedNodes`；其余错误调用 `lb.blacklist.Add(workload.Channel, targetNode.NodeID)`。前一条路径说明：有的失败是请求自己的事，换个节点也过不了，惩罚健康节点是错的。

### 重试预算如何计

`retryTimes := len(shardLeaders) + max(lb.retryOnReplica, 1)`，其中 `shardLeaders` 是未初始化缓存时取的**全渠道** leader 列表（不受资源组过滤影响，注释解释：限定组内可能没有 leader 可换，这个预算就变成了按要求刷新并轮询的节拍）。`lb.retryOnReplica` 来自 `proxy.retryTimesOnReplica`，默认 5。因此无组范围的请求的预算是“把每个 leader 扫一遍，再加若干次请求级重试”；有组范围的请求的预算不变，因此不会因过滤后的列表变短而少试。

### 与 LookAsideBalancer 的健康判断并存

同一个包里还有一套节点级健康判断，写在 `LookAsideBalancer` 里：`checkQueryNodeHealthLoop` 按配置周期（`CheckQueryNodeHealthInterval`）遍历已知节点，仅当该节点超过一个周期没有新鲜成本指标时才发一次 `GetComponentStates`；失败或状态不是 Healthy 进入 `trySetQueryNodeUnReachable`，否则进入 `trySetQueryNodeReachable`。不可达标记是周期由阈值决定的：连续失败次数达到 `proxy.retryTimesOnHealthCheck`（默认 3）之后才把 `unavailable` 置真；失败次数还会与 `SessionTTL / HealthCheckTimeout` 比较，超过则更彻底地移除该节点。任一成功探测把计数与标记清掉。两者共存不冲突：一个看请求结果，一个看节点存活探测，过滤发生在不同层次。

## 一次操作里数据怎么变

设 `ch0` 的 leader 是 Q1、Q2，`ch1` 的 leader 是 Q3，集合搜索经由 `LBPolicyImpl.Execute` 扇出到两个渠道。某次搜索在 Q1 上返回的不是可重试错误，而是一次节点侧的系统错误。下面按时间顺序看数据怎么变，以及每个字段此刻的取值。

1. `tryExecute` 开头读 `GetBlacklistedNodes("ch0")`，表里还没有 `ch0` 这个键，得到空结果；`excludeNodes` 是空集合。
2. `selectNode` 先按资源组过滤候选，再逐一去掉排除集，Q1、Q2 都留在候选里；默认 `look_aside` 按负载打分挑中 Q1，并返回一个 `release` 闭包，此时 Q1 的 `executingNQ` 已增加本次请求的 `Nq`。
3. `workload.Exec` 返回错误。它既不是调用方取消，也不是输入错误或 `ErrSegcoreUnsupported`，又不是 `merr.IsRetryableErr` 判定的可重试错误，于是走 `lb.blacklist.Add("ch0", Q1)`：持写锁建立 `blacklist["ch0"]`，写入 `Q1 → now + 30s`。同时 `defer` 里的 `release` 执行，把上一步加上的 `Nq` 扣回。
4. `retry.Handle` 根据 `tryExecute` 返回的 `(true, lastErr)` 安排下一次尝试。再次进入时读到的切片已含 Q1，`excludeNodes` 因此多了 Q1，`selectNode` 从 `{Q1, Q2}` 里只能挑 Q2；这一次成功返回，函数返回 `nil`，本轮 `requestExcludedNodes` 始终是空集——只有上一步落入“可重试错误”分支时它才会有条目。与此同时 `ch1` 的并发尝试完全不受影响，仍按自己的黑名单读和选点走 Q3。
5. 之后 30 秒内凡经过 `ch0` 的选点都会收到含 Q1 的切片；`cleanupLoop` 到下一个 10 秒 tick 时，若租约已过，就在写锁内把它从表中删除，并在 `ch0` 没有剩余条目时一并删掉渠道键。即使清扫 tick 还没到，只要 `now` 越过 `expireAt`，`GetBlacklistedNodes` 的 `now.Before(expireAt)` 判断也会停止返回 Q1，所以 Q1 最迟在租约到期后的下一次尝试就能重新被选中；表里残留的条目只是在等下一次清扫回收。
6. 若换成 Q2 也失败、而且同样是不可重试错误，`Add` 会给 `ch0` 再添一条 `Q2 → now + 30s`，此后两条都处于租约内时，`selectNode` 在首轮会用缓存里的 leader，发现 `Q1`、`Q2` 都被排除、候选为空，于是自动发起一次不带缓存的刷新再算；若刷新后的候选仍全部被排除，就执行 `excludeNodes.Clear()` 再从中挑选，并让上层继续重试，直到预算耗尽，最终把最后一次错误返回给调用方。

<figure class="wiki-viz" data-viz="milvus-blacklist-decisions" data-kind="matrix-grid" data-title="五种结果各走哪条分支：谁进黑名单、谁只进本请求排除集"></figure>

## 关键取舍

**按渠道而非按节点记忆失败。** 同一节点可能在一个渠道上卡在重放或加载，而在另一个渠道上服务正常；按（渠道，节点）记键避免了“一个渠道的故障把节点整体摘掉”。代价是表会随渠道数量增长，不过它只在失败时才有条目，规模远小于节点列表。

**结果驱动的短租约，而不是指标驱动的长状态机。** 一次失败立即生效，不需要等多次采样；30 秒后自动放回，也不需要显式恢复信号。代价是：单次抖动就会触发剔除（没有连续失败计数），而被剔除的节点要等租约过期才有机会被重新选中，期间不会因为突然恢复正常而被提前放回。它不是熔断器的半开探测，只是带 TTL 的排除表。

**没有共享与持久化。** 表完全在每个 Proxy 进程内存里。多个 Proxy 各自拉黑、各自过期，A 进程清掉的条目 B 进程可能还留着，反之亦然。好处是零协调开销、无额外故障面；代价是“某个节点现在是否被剔除”不是集群级事实，也无法观测到一个单一视图。

**过期检查在读取侧也做一遍。** `GetBlacklistedNodes` 用 `now.Before(expireAt)` 过滤是必需的：清扫按 10 秒节拍运行，30 秒的租约可能在两次清扫之间越过零点，如果只在清扫里删除，最坏会多剔除一个清扫周期。写路径同样要注意 `duration <= 0` 的配置语义：它把功能变成 no-op，而不是“立即全部过期”。

## 边界与常见误解

- **不是“看门狗”。** 清单里 `g6.6` 写的“看门狗与慢节点隔离、长期不确认水位的节点被标记慢并摘流量”，在本仓库找不到实现；`ChannelBlacklist` 不读水位、不按滞后判定、也不主动周期性探测所有节点。真正会按周期探测的是 `LookAsideBalancer` 的心跳检查，它按可达性标记不可用，而不是按水位。
- **不区分快慢，只区分成败与错误类别。** 被入表的原因可能是连接失败、超时、节点返回系统错误，也可能是 `NotShardLeader` 这类会让上层先失效缓存再重试的错误；输入错误与 `ErrSegcoreUnsupported` 明确不会入表。因此不能用黑名单表来推断“谁是慢节点”。
- **可重试错误只排除于本请求。** `merr.IsRetryableErr(err)` 为真的错误走 `requestExcludedNodes.Insert`，不会调用 `Add`，下一次来自其他客户端的请求仍可能先选到这个节点。想让它跨请求生效，需要错误分类不落在“可重试”分支上。
- **表中的条目在租约到期后就不再被读取，但删除要等清扫。** 观测内存或调试时看到的条目数可能略大于当前有效集合。
- **资源组限定下的“没有 leader”不是黑名单。** `selectNode` 在组内候选为空时返回可重试的 `ErrCollectionNotFullyLoaded`，让上层等待或刷新，而不是把整个渠道从扇出表删除；排除集合全空时的 `Clear` 也只在刷新后的 `selectNode` 里发生，不是“任一节点失败就全清”。
- **跨版本提示。** `Execute` 的注释描述的是带 `QueryView` 的分支；`SearchTask.Execute` 在 `viewQueryClient != nil` 时先走 `executeByQueryView`，不经过 `LBPolicyImpl`，因而也不经过渠道黑名单。黑名单只覆盖旧的分片客户端路径。

## 源码落点

| 文件 | 符号 | 作用 |
|---|---|---|
| `internal/proxy/shardclient/channel_blacklist.go` | `ChannelBlacklist`、`Add`、`GetBlacklistedNodes`、`cleanup`、`cleanupLoop` | 渠道级失效节点表与过期清理 |
| `internal/proxy/shardclient/lb_policy.go` | `ExecuteWithRetry`、`selectNode`、`Execute`、`ExecuteOneChannel` | 读表、选点、错误分流、重试预算 |
| `internal/proxy/shardclient/look_aside_balancer.go` | `checkQueryNodeHealthLoop`、`trySetQueryNodeUnReachable`、`trySetQueryNodeReachable` | 与黑名单并存的节点级心跳可达性判断 |
| `internal/proxy/shardclient/resource_group_scope.go` | `scopedChannelWorkload`、`scopedCollectionWorkload` | 把上下文中的资源组范围写入负载 |
| `internal/proxy/dql/task_search.go` | `SearchTask.Execute`、`searchShard` | 搜索任务如何使用负载与回调，以及 QueryView 分支 |
| `internal/proxy/proxy.go` | `Proxy` | 构造并启动/关闭 `LBPolicy` |
| `pkg/util/paramtable/component_param.go` | `ReplicaBlacklistDuration`、`ReplicaBlacklistCleanupInterval`、`RetryTimesOnReplica`、`RetryTimesOnHealthCheck` | 租约、清扫与重试相关配置 |

## 参考

- [Milvus 源码：渠道黑名单](https://github.com/milvus-io/milvus/blob/master/internal/proxy/shardclient/channel_blacklist.go)
- [Milvus 源码：LBPolicy 重试与选点](https://github.com/milvus-io/milvus/blob/master/internal/proxy/shardclient/lb_policy.go)
- [Milvus 源码：LookAsideBalancer 健康检查](https://github.com/milvus-io/milvus/blob/master/internal/proxy/shardclient/look_aside_balancer.go)
- [Milvus 源码：配置项定义](https://github.com/milvus-io/milvus/blob/master/pkg/util/paramtable/component_param.go)

## 与主核 / AI 的关系

- **检索服务的入口侧也需要“别马上再撞同一堵墙”。** 对 RAG 或多副本检索网关，请求失败后短暂跳过刚失败的副本是通用手法：按分区或按索引维度切分子表，避免一个分片的故障把整个集群的副本都摘掉；用 TTL 而不是显式恢复信号，省掉了投票与状态同步。本例同时提醒：排除表只在某一层路径生效，换一条经过视图层的读路径就不走它。
- **区分“这个请求有问题”与“这个节点有问题”是重试系统的基本功。** 输入错误与不支持组合被排除在剔除之外，正是为了避免把调用方的错误转嫁给服务端。设计重试策略时，先把错误分类成：换个节点可能成功、换个时间可能成功、怎么换都不会成功。
- **不要把结果驱动的剔除表当成负载均衡或监控。** 它不产出任何“谁最慢”的度量，也不参与选点打分；需要发现慢节点并持续观察其恢复，要靠独立的探测与指标通道。
