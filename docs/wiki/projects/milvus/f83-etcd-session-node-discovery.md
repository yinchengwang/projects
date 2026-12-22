---
project: milvus
feature: etcd-session-node-discovery
title: 节点发现：etcd Session 租约、心跳与协调者视图
page_type: feature
schema_version: 2
refs:
  - path: internal/util/sessionutil/session_util.go
    symbols: [Session, SessionRaw, SessionEvent, SessionEventType, NewSessionWithEtcd, Init, Register, registerService, revokeLease, processKeepAliveResponse, checkKeepaliveTTL, startKeepAliveLoop, GetSessions, GetSessionsWithVersionRange, WatchServices, WatchServicesWithVersionRange, sessionWatcher, handleWatchResponse, handleWatchErr, handleReWatch, GoingStop, RevokeLeasesBeforeExit]
  - path: pkg/util/paramtable/component_param.go
    symbols: [DefaultSessionTTL, DefaultSessionRetryTimes]
  - path: internal/util/streamingutil/service/discoverer/session_discoverer.go
    symbols: [NewSessionDiscoverer, sessionDiscoverer, Discover, watch, handleETCDEvent, initDiscover, parseSession, parseState]
  - path: internal/util/streamingutil/service/resolver/resolver_with_discoverer.go
    symbols: [resolverWithDiscoverer, GetLatestState, Watch, watchStateChange]
  - path: internal/querynodev2/client/manager/manager_client_impl.go
    symbols: [managerClientImpl, RegisterNodeChangedNotifier, startWatchLocked, watchNodeChanged, GetAllQueryNodes, RegisterQueryNodeListener, publishNodeState]
  - path: internal/views/coord/nodeview/querynode_publisher.go
    symbols: [QueryNodeStatePublisher, ResourceGroupStatePublisher, nodeFacts, QueryNodePublisher, NewQueryNodePublisher, RegisterNodeListener, onNode, onGroup, publishLocked]
---

# 节点发现：etcd Session 租约、心跳与协调者视图

## 先讲个场景

一个查询节点启动后，协调者要能找到它的地址，才能把新视图同步过去。协调者不需要逐个探测进程是否存活，也不应该让节点以「我现在还在」的直连请求持久更新协调者的内存表：后者既要维护另一套服务发现，又可能在协调者自己重启时丢失全部已注册节点。Milvus 把这条线放到 etcd 的 Session 上：节点以租约把自己的会话键写进去，运行时持续延长租约；协调者所依赖的发现客户端观察这些键，再把变化交给自己的内存节点表。

这里最容易混淆的是三个时间。节点注册时会话键产生的 etcd Put 可以成为「新节点出现」的事件；进程运行期间的 KeepAlive 更新票据，通常不改变键值、也不每个心跳都发一条应用级新增；进程停止或响应超时后，键消失，观察者才收到相应的删除。最后一点带来延迟：节点可能早已没有执行能力，租约却还没到期。看清三种时间和实际写入的键，才能理解为什么“实时增删”的基础是一个带租约的状态机，而不是节点每过几秒便直接改别人内存。

<figure class="wiki-viz" data-viz="milvus-etcd-discovery-heartbeat-gantt" data-kind="timeline-gantt" data-title="租约、心跳与发现：谁写入，谁接收删除"></figure>

## 一句话职责

`Session` 管理一个组件在 etcd 的注册身份、持久地址与会话租约；`sessionDiscoverer` 从 etcd 前缀的键构造一份服务地址快照；`resolverWithDiscoverer` 在快照版本变化时唤醒消费者；查询节点客户端通过监听把这些事实变成内存 `nodes`；新的协调视图用 `QueryNodePublisher` 再合并节点事实与资源组归属。它们共同完成“谁在、如何联系它”，不做向量检索、数据写入和负载均衡本身的决策。

## 机制是什么

节点的注册分成先形成身份、再写入事实两步。`Init` 填入服务名、地址、独占设置，取得协调实例编号及 ServerLabels；`Register` 才开始与 etcd 打交道。`registerService` 获取一份会话 TTL 对应的租约，将会话 JSON 写入相应服务前缀下的键，并确保该次 Put 关联这份租约。一旦租约不再被续期，etcd 将使关联键失效；而不必启动另一个会话 GC 来定期扫描节点。`DefaultSessionTTL` 是十五秒，相应配置键为 `common.session.ttl`；它规定的是租约到期窗口，不是每隔十五秒才去发送一次普通 Put。

发现消费者先从 etcd 读当前前缀的键，再建立从这个 revision 之后的 Watch。初始读取留下 revision，才能避免“读完后又开始看”期间插入或删除的会话被漏掉。`sessionDiscoverer.handleETCDEvent` 对收到的 Put 解码会话对象，对 Delete 按原键删除，并推进 revision；随后 `parseState` 从内存 peerSessions 生成地址列表。这个列表只随发现状态产生，不随 KeepAlive 响应重发，因为续租没有改变该前缀里的节点集合。

视图的系统里“在”还有归属条件。查询节点的 `managerClientImpl` 订阅 resolver 的版本化状态，更新自己的节点表并通知监听者。`QueryNodePublisher` 把节点事实与资源组 Assignments 结合，选出有效资源组标签，然后才发布带 `Alive`、`Stopping` 与 `NodeID` 的 `api.NodeInfo`。没有标签或分配也存在于会话表，却不会成为有资源组归属的已发布节点；这个层的删除和停顿必须放到整条发现链上看，不能一概当成 etcd 已经无此 Session 键。

## 数据结构长什么样

`Session` 中持久身份与动态状态分开：`SessionRaw` 包含 `ServerID`、`ServerName`、`Address`、`HostName`、`Version`、`ServerLabels`、`Stopping`、`LeaseID` 等字段。外层 `Session` 还持有 `etcdCli`、键前缀、租约编号指针、会话 TTL、注册重试次数与上下文。租约关联是 etcd 键与 Lease 的关系，并非靠把它写成 JSON 的一个时间戳字段就实现续期。注册一侧用 `liveSessions` 登记活着并正在维持租约的会话，退出时可撤销这些票据。

```go
// sessionDiscoverer 的发现视图，不是通用 etcd 目录
peerSessions map[string]*sessionutil.SessionRaw // etcd key -> session
revision     int64                               // 下一次 Watch 的读起点
```

发现器把原键和会话值保存在 map 中，每次向外提交的是一份带上 `Address`、`ServerID`、以及 BalancerAttributes 里 Session 信息的 `VersionedState`。状态里的每个地址都单独保存对应身份，因为不同节点虽可共用同一地址的不同端口或网络入口，仍要靠 ServerID 区别选路；强制端口时优先 `OptSDForcePort`，保留不同 ServerID 的意义。`resolverWithDiscoverer` 的 `latestState` 与条件变量保护着向外读的结果，`Watch` 看到的版本不相等就再次提交。这份可变的最新状态属于发现器，而不替消费者保存历史版本；单个消费者可以慢些到达回调，下一份快照到来时仍按自己当前的游标读最新，两个消费者因此不必互相等待。消费端 `managerClientImpl.nodes` 是上一轮的 `map[int64]*NodeInfo`，以及 `nodeListeners` 回调表；发布状态通知时，该表连同自身互斥锁一起受保护。`QueryNodePublisher` 另有 `facts`、`groups`、`bindings` 和 `published` 四张关系表。`facts` 记节点注册事实里的标签与停止标记；`groups` 是资源组名到节点 ID 的名单；`bindings` 从节点侧反向列出当前所属组，使没有人直接标组时也能求最少的一层；`published` 留给已生成的可读节点报告和监听者比较，只有节点存在且归属可确定才有有效输出。会话键、发现器 map、客户端内存表与资源组发布记录不是同一张表；只在其中一层的增删不能替你证明其他层状态相同。初始读取缺少键意味着一个已知空版本，首次读取未完成才是等待未知，这两个状态在数据结构的空值与就绪条件上应分开。字段也不是自然只增不减：会话键删除后发现器也会删掉它，命名地址由新值替换，节点标签和停止标志随节点事实更新。内存里的一份地址列表是最近输出快照，不承担历史日志的作用；需要诊断成功注册、撤销与过期分别在哪个版本发生，要查阅原始通知和节点状态日志，而不能从最终 map 的长度倒推已发生事件的总数。结构是否为空与发现是否已建立、成员是否已归组，分别用不同对象表达。

## 怎么实现的

### 心跳：通过续约，而不是重写节点对象

`registerService` 里先用租约的 ID 提交条件事务，让注册键绑定到该租约，再开始 `startKeepAliveLoop`。KeepAlive 是 etcd 客户端针对租约的通道。`processKeepAliveResponse` 获取该通道后持续接收响应；它并没有每次响应都调用 Grant、Put，也没有把节点统计塞进这条保活通道。换句话说，“心跳”在这个意义上是在证明持有会话的进程还有续租能力，而不是节点上报心跳计数；历史名称里的 lastHeartbeat 不能当作本版本 Session 的字段。

续租失败时客户端不把它当成一次成功，也不会立即删除自己的注册键：它先等指数退避，初值十毫秒、最大间隔一百秒，再查租约实际 TTL 后尝试重新连接。租约 TTL 为零、租约不存在或本地端给等待续约的同一个上下文设了底线而超时，走 `checkKeepaliveTTL` 的会话已过期分支，清理日志并退出该进程。通道成功重新取得后，保留初期的续租状态；如果服务端已让票据过期，这条发现链不能让旧的一个 HTTP/gRPC 会话仍冒充活跃节点。

进程停止时 `Stop` 取消上下文、等待保活与撤销收尾；保活循环返回时用独立短超时上下文撤销票据，减少等待自然过期。源码另有 `GoingStop` 将停止状态写回对应会话键，让读者能看到显式停止标志，而不必仅依赖到期。`RevokeLeasesBeforeExit` 为强制退出提供撤销仍被本进程维持的租约的入口，使备用协调者不必总等完整租约期限才能接管。

### 注册冲突与分角色前缀

`registerService` 用 etcd 事务比较拟用键的版本，避免两个同身份实例直接互相覆盖；冲突或网络失败就撤销刚新取得的租约并在该次注册里重试。重试次数受 `common.session.retryTimes` 控制，默认三十。版本不构造一个已经锁住的通用“集群节点表”：协调组件可以走独占占位与主备处理，普通查询会话则按其角色和地址出现为不同键。同一角色下允许不同服务实例并存，因此把节点发现理解成一个唯一注册键，会漏掉扩展节点的正常路径。

`Init` 先通过 `getServerID` 取得编号，它来自 etcd 中相应键的创建序列，不单纯是客户端随意选择的随机整数。重连时若复用节点编号，识别时仍必须结合键和服务前缀；不能只看两个 Session 对象中 `ServerID` 相同就断言先前的 Lease 仍然是当前有效归属。对协调者来说，独占的控制面判断会被 `getOpsForCoordinator` 交给事务比较；不同实例之间的主备顺序和租约关系是另一条更具体的协调路径，不等同于采集所有查询节点的地址。

### 读取与监听：先读版本，再消费游标之后的事件

`sessionDiscoverer.Discover` 先调用 `initDiscover`：用带前缀（或独占时的单个键）的 Get 读取会话值，把当前响应作为发现的基线并记下 revision，再输出初始状态。它重新连接时不是只在旧 map 上继续追加，而是先建立空映射、重新填入读到的那批键，否则缺口期间删掉的旧会话会永久残留在内存。随后 `watch` 从 revision 加一开始接收事件。初始 cadence 使一个已有节点能在监听建立前后得到一致快照，以及在连接重建时完成全量回填。

持续 Watch 时，Put 先解析会话、再覆盖同键的值；Delete 移除同键。即使到过非解析成功的 Put 会跳过该坏值，不能让它伪装成一个可寻址节点；如果前面同键是有效旧值，这里也不会把坏数据的解析错误自动抹掉原记录。每处理完响应就推进 revision 并重新构造版本化状态。`parseState` 会按版本范围过滤会话，可按配置过滤或强制端口，但停止中的会话不会被这里随意删掉，因为「已声明停止」和「租约键消失」是两种不同事实。

Watch 流终止或发生可重试错误时，不能直接把它理解为所有会话已删除。等待结构会进入重新发现，先向 etcd 获取当前会话与下一个读取位置，再以新版本重开 Watch。`sessionWatcher` 还携带 `Rewatch` 回调，在重新开始前先回放重建的会话；不是用定期扫描来固定冒充实时变化。不可重试错误可以关闭事件通道并暴露失败，不能把连接故障当成正常过期而删除仍存的成员。

### 唤醒：版本变化才让协调者重新整理

`resolverWithDiscoverer.Watch` 一开始就确保拿到一份非空的当前状态，并调用消费者一次；后续在条件变量上等待状态版本发生变化，再把那份结果交给回调。`Watch` 会输出版本化状态里的地址和会话信息，消费端能在一次回调里构造局部 maps。这样发现器的下一次改写不会直接改动消费者正在遍历的数据。连接失败时 resolver 可以等待再重试发现，重试间隔是它的固定策略，和 `Session` 自己为 KeepAlive 增加的指数退避是两条独立的线。

`managerClientImpl.watchNodeChanged` 依赖这里的 `Watch` 变更通知；`publishNodeState` 比较上一轮 `nodes`，对消失的节点通知空值以便监听者清理，对新增或关键字段改变的节点通知新对象，完全相同的地址、停止状态和标签不随每个周期重发。`RegisterQueryNodeListener` 必须等发现器首次给出状态后才注册并回放现有节点，所以新监听者不会在尚未探测完时误解为空集群。`RegisterNodeChangedNotifier` 也通过启动同一条 Watch 逻辑获取变化，二者不是分别轮询等价的节点列表。

### 组合事实：地址存在并不意味着能接货

在视图协调中，`QueryNodePublisher.onNode` 根据外部状态把节点的标签与停止标志记到 `facts`，空信息则删除事实；`onGroup` 处理资源组名单变化，通过 `bindings` 求某节点现在属于哪个组。`publishLocked` 优先取会话资源组标签，缺省才取按字典序最小的已分配组；两者都没有就发布空值，因此节点已从发现中出现但未被归到组，也不会因为 `Alive` 为真就进入严谨的组合视图。停止标志改变可能使原先的节点变成不可承接工作的状态，删除则可能使最后一条 publish 记录被移除，二者不可混写。

`QueryNodePublisher.RegisterNodeListener` 在锁下登记新监听者并回放所有已经发布的值，`managerClientImpl` 的监听注册则先等待发现就绪再回放它自己的节点表。`NewQueryNodePublisher` 捆绑两组订阅，订阅失败会把另一组退订防止泄漏。由于发现快照、资源组管理、发布去重属于不同层，不能跳过组合层认为每条发现记录都立刻形成一条完整的资源组状态。这里的发布状态不是实际加载了哪一份数据的证明，它只帮助调度挑选能联系的节点。

### 发现断链时：重新读、重新发、去重

如果 Watch 在一段缺口后恢复，`initDiscover` 可能看到节点集合已经变化：旧成员键不再出现，新成员已经写入，某些键地址则更新。重启的发现从当前键集合重建完整快照，重复输出当前版本，`publishNodeState` 再对比上一轮节点。因此旧成员可以被清理、已有成员可以不重复回放，已知节点标签变化仍能传递给上层；无须假定每次收到快照就是一次全新成员名单。反过来，如果观察者只是因为网络断开而没收到删除事件，单靠连接恢复不能凭空把已知节点判死；租约续期是否已经过期、查询组件本身是否正常，以及消费者是否实际收到了更新，仍影响着协调者的动作。

`Session.Init` 在注册前形成的地址只是打算提供服务的地址，`SessionRaw` 单个值出现在 etcd 需要先完成注册事务。停止中的标记由更新会话得到，而不是 `Reset` 一个作用在 API 调用手上的本地标志后就自动传播。若上层想通过资源组或可分配任务来决定哪些节点可以接受工作，应在真实组合结果和自身约束下判断，不把本地猜测的心跳时间当成最新来源。

读前缀的 `Watch` 收到并处理的每个键事件都要更新对应的内存记录，发现器会在 watch 返回后立刻构造新状态，消费者拿完整快照而不是逐条猜变化。`VersionedState` 的 `Version` 来自发现的 revision，发现器用 `parseState` 过滤不合范围的会话，然后才会向外提供地址。新消费者只拿经过该过滤、又通过资源组组合的节点结果，不直接相信文本里的地址字符串；`LeaseID` 即使被序列化在会话里，也不作为后续 RPC 的认证票据。

## 一次操作里数据怎么变

以一个查询节点启动的流程为例，从数据库集群的运行时间线看，节点在启动时填好编号与地址；注册事务让会话键出现、发现器按版本读见新入口；运行时继续续租，保持这个入口一直关联活着的租约；退出或异常时键消失，发现器输出成员减少的快照。续租是可观察到的租约延长，但不要求协调者表每秒重写一次节点表。节点可能早于键消失就已然失联，因此发现集合只能支持“已知地址”的判断，不能直接证明之后所有 RPC 都能送达。一个节点自己的写入、发现器读到的版本、客户端发布的版本与业务工作不是同一个时刻；对依赖装载成功才能服务的请求，仍须等对应的任务或状态机会话确认。初始读取的 revision 和后续 Watch Return 的事件是普通快照机制中最主要的顺序依据。若网络中断，缺失的事件可由重新读取当前键和集合差异补正，但不能根据一次 keepalive 收到响应就认为所有其他流也已经同步。
- **三种时间不要混为一谈。** 租约期的默认十五秒是有效窗口，不是必然每十五秒写出一条新节点；KeepAlive 的通道错误与响应间隔也不等同于业务 RPC 的超时；状态收集或恢复重新读取写入的 revision 才是状态版本的推进。这个分工能减少反复写入和全量解析，但让键删除有所延迟。高可用系统要能应付此延迟，不应以注册已成功为由略过实际连接检查。
若一个 Watch 在断开后恢复，读取当前前缀会丢弃在重连前已消失的键，因此不会无限保留旧地址；如果它只是收到同一状态的新版本，新对象的字段与旧对象完全一致，消费者也可抑制重复通知。资源组分配先来、节点会话后到，可能只出现一个绑定、没有有效发布；节点先注册但权限和资源未具备时，也没有理由被消费者当成就已能运行。看一遍这张成员表只能识别可供选择的对象，选择之后真正发送 RPC 仍要考虑失败与重试逻辑。

<figure class="wiki-viz" data-viz="milvus-etcd-discovery-member-states" data-kind="collection-state" data-title="成员状态：注册、续租、正常下线和过期"></figure>

## 从缓存唤醒到节点选择的实现

### 从续租重连看失败持续多久

节点在发起服务注册时，`Session.Init`、`Register` 和 `registerService` 为它建立身份、票据与所写入的键。服务看到的是带标识的节点。保活与撤销在独立循环中进行；`Session.Stop` 取消等待登记停止的会话并等保活收尾完毕，因此停止并不表示其它组件立刻结束处理。`SetDisconnected` 与 `Registered` 则用原子值表示本地连接状态；它们并不自行变得比 `Watch` 更可信。“会话在册”“连接可达”和“正在提供服务”可处在三个不同状态，不同组件各取自己需要的维度。这种独立循环使 etcd 短暂抖动时可以先重尝试恢复，不把第一个请求失败直接广播为节点已注销。

### 告诉消费者的是事实差而不是逐条通道

节点通过 Put 与删除使会话集变化，Watch 也会发每一次合并事件。消费者不需要保留所有历史版本，所以在客户端用一个新 map 计算差异，只回传受影响的节点标识。`publishNodeState` 最先处理消失节点，再对新来的记录比较地址、停止状态与 ServerLabels，相同的跳过。这对于并发备份和管理协调器都重要：事件可能被并行处理，所以消费者内存里某一份 NodeInfo 只是它们最近一次收到且确认后的结果。因此一个发现器的修订数不必等于消费者收到通知数；两个消费者对同一成员集合的更新处理速度也可不同，不能以一边的节点内存判断另一边所见。

### 空集合与未知状态不同

新建的发现器可能尚未取得第一份 state，此时 `GetLatestState` 会等条件变量而不是把它当作零个节点。`managerClientImpl` 有新监听者时也会等待发现就绪，否则用户刚启动就看到的空结果可能只是尚未扫描完成；`QueryNodePublisher` 则要取得状态快照与资源组两组来源才完整。相反，如果从 etcd 读到的那一版确实没有任何会话，它会被视为一个空且已知的版本，不再无限等待。比如首次读在空环境发生，随后的 Watch 看到第一个 Put，这份空基线是有效的；当发现尚未就绪时则不知道它应不应该为空，二者不能合成一种结果。

### 异常退出、强制退出与主备激活的退出路径

`Session` 的 KeepAlive 已经给出过期和退出动作，但调用者也需要区分自己的正常退出和需要强制的退出。`Stop` 是取消并收尾；`RevokeLeasesBeforeExit` 用于强退路径，撤销所有仍被本进程维持的租约，给等待者更快看到删除。`ProcessActiveStandBy` 对协调器主备的接管另有自己的租约、激活键与校验流程，不能假定任何查询节点租约过期就意味着领导者已经切换；两者可能都使用 etcd 键，但对“谁可执行控制决策”的作用不同。发生故障时先问是哪一层失去事实，再决定调用哪条恢复路径，比根据进程是否在 etcd 有键直接派活更可靠。

### 查询节点发布时还要把资源归属拼好

在视图协调使用的节点信息中，会话的 ServerLabels 是事实，资源组管理器的名单也是事实，但两者不一定同时改变。`QueryNodePublisher.onNode` 对节点替换标签、停止标志与删除分别更新，`onGroup` 把旧组先移除、再登记新名单，对受影响 ID 统一重新生成结果。有效资源组选取会话标签优先，如果没有，便取绑定的最小组名；只有事实和组都成立时才带有效信息发布。在节点刚进入 etcd 而资源组分配还没送达的窗口，发现者并不等于资源组管理者，组合层可能保持无有效发布记录；分析一个问题时要沿两层都查，不能把这一阶段的空结果当成该节点从未注册。

### 连接中止不能直接当作注销

在 KeepAlive 返回错误或连接断开后，`processKeepAliveResponse` 重置此前的通道并重试；真正的会话过期分支必须依据票据查询或本地期限判断。`sessionWatcher` 是另一条读前缀的消息通道，它有自己的重连、revision 与重放规则；它的故障不能只从一份静态配置推导成成员的退出。在 resolver 上，稳定的旧快照和新的 etcd 版本还是两回事：它可能仍给出已有节点相关的状态，也可能因上游断线而尚未看到 Delete。因此连接健康检查与实际 RPC 失败处理仍是系统的一部分。

### 观察者的版本与地址同样有边界

`GetSessions` 把寻找前缀的时间线与结果一起返回；`WatchServices` 接续使用那个 revision，才能不让首次读和后续看的路口出现缺口。`WatchServicesWithVersionRange` 另外过滤支持的版本。它回调的 `Rewatch` 先重建成员，再开始下一个 Watch，并未在每次成功的心跳时执行。对查询节点的通用发现端，`SessionDiscoverer` 用 `WithSerializable` 读取并记录 revision，先发布读到的 snapshot，再处理从读点之后流入的事件。可见版本模型比简单定时轮询有更确定的收敛点，但不承诺不丢网络消息：连接错误和 etcd 压缩都要经过重建与再读。

`handleWatchErr` 只对按规则可重试的错误重新建立 watch，并为 auth token 或临时 etcd 不连通的情况重新发出一个一元请求。它先通过 GetSessions 重读状态、先回放再建立 Watch，不把这个 ReWatch 当作确认某节点仍活着。连续失败的边界由会话保活是否已到达租约期负责，不能把 watch 连接无回应无限当成上游仍可服务。对于取消上下文导致的失败，不应再作恢复尝试，也不应把它当成集体下线。

### 租约恢复、退出与观察窗口

`processKeepAliveResponse` 在建立 KeepAlive 前，使用 `checkKeepaliveTTL` 检查实际剩余票据；发现不存在或剩余时间不再为正即走过期退出路径。客户端也可以把此前服务正常运行所算出的期限作为检查的最迟点，到点仍流不出响应就无法重试。连接重试间隔由指数退避决定，但真正的退出条件仍是票据/会话期限，而非失败一次立即撤销成员。`RevokeLeasesBeforeExit` 使得强制退出的进程也能主动撤销仍然活跃的租约，`Stop` 的保活循环收尾则先取消再撤销，这减少普通退出被其余观察者多等一个 TTL 的情况。`ProcessActiveStandBy` 处理备选协调器的激活与主键事务，单看 `Session` 的“还有键”不等于控制者已经切到本地或完成加载。

### 从 found 到 published 的局部去重

`managerClientImpl.publishNodeState` 在客户端自己的互斥锁下对比 `c.nodes` 与 state 提供的新 id 集合，发现消失的通知 `nil`，对新增或变化的构造 `NodeInfo`，随后把下一轮 map 更新。`QueryNodePublisher` 收到 `onNode` 后只提取标签与停止标志作为 facts，`onGroup` 也只把组到节点名单写回。发布时优先用会话的资源组标签，否则从当前有效绑定里选字典序最小的一项，只有同时有存在事实与组身份才发 `Alive`。因此当资源组的分配先到达、节点后出现时，出版物可能随后才生成；节点消失时，即使还在名单里也不会继续发布一个没有在册事实的节点。这套组合层保持与通过地址列表取节点列表的差异，避免“可联系”被误当作“有资格接任务”。

### 消费者在恢复和策略间怎样分工

`QueryNodePublisher` 将每个查询节点变化当作信号，与分片、资源组等变化一起供平衡器发现需要重规划的工作；它不把成员列表当成每台查询机的实时负载。资源归组的变更与节点变化两条输入分别被更新，重新计算受影响节点，去重后对外通知。`RegisterNodeListener` 先注册再回放，保证新消费者不会错过已经在编的节点；同时 `onNode` 的加锁与回放都在同一把锁下，多个并发注册不会使同一个对象被两个顺序完全相反的 map 更新交错。消费者侧的 Watch 连接失败不能直接等同节点事实删除，仍需恢复后的快照与事实比较决定输出。

### 端到端失败方式的辨认

最终能把失效和地址变化归结到几类事件：解除会话键可撤销、异常可使过期、纠正快照则需在发现断链后再读。代价是每个类别都在不同的观察位置显现：即时的 `Stopping` 不一定伴随键删除，断链的 Watch 也不一定意味着服务实例已停。读源码时应注意 `session_util.go` 的保活与 watch 是两种循环，且它们的状态并不都由 `WatchServices` 瞬间回报给上层；消费者如果想判断一个节点是否能响应当前工作，还要看发布属性与传输失败。将这些信号量拆开，才能知道延迟到底来自租约、发现器重建，还是被调度的业务 RPC。

### 租约数据与资源组数据各持一面

`SessionRaw` 保存了节点声称的角色群组和正在停止状态，`querynode client manager` 把这些信息封装在 `NodeInfo` 中，而 `QueryNodePublisher` 的 `groups`、`bindings` 不是会话副本。资源组名单本身可能改变，即使节点注册地址未变，输出中的资源组字段也会变化；这与注意 `onGroup` 的旧名单移除优先、再把新名单登记的逻辑相对应。组等级优先级不由心跳周期推断，而是这种明确合并的结果。上层错误地把两者看成一个结构，就可能误以为资源组设置变更也被 KeepAlive 立即带上；实际会话只传递事实，由协调者组合成带资源组归属的视图。

另一个消费者对已有节点的地址更新，也可能是原有的 ID 不变但地址或停止状态已改变。`managerClientImpl.publishNodeState` 比较旧 `NodeInfo` 的地址、停止状态与服务器标签，矛盾事实出现时只把受影响 ID 再交给监听者；它不会因为版本变了就把全部未变化节点无谓重建。所谓的去重是按有意义字段而非整个解析对象文本的字节比较，故日志、JSON 顺序或无关属性存在差异时，仍不应期待一定有新的业务发布。后一个监听者注册，是在发现器首次就绪之后读取内存表并回放，而不是只等待未来；这避免了初始期空表掩盖之前已到的节点。

## 关键取舍

租约让服务发现与故障检测不必各自维护一套定时探活协议：etcd 负责在租约过期时令键失效，消费者复用前缀 Watch 和版本快照；节点通过续租给出在世信号。它的检测时间由租约剩余寿命决定，故障到键被删除之间可能接近整个 TTL。假如把 TTL 缩得很短，更早发现失联的代价是租约和续期对 etcd 更频繁；固定为永久有效的普通键则无法自动移除异常崩溃的节点。故真正可接受的延迟必须权衡错误判活与误判死亡，而不能仅用发现接口名来判断。

使用一次性初始读加带 revision 的 Watch，是为了处理快照与事件流之间的空窗，且重连时必须先全量重建；这比“从上次的地址缓存保持不动，等下一次给全量”更稳妥，因为后者可能保留已删除的节点。将续租留在客户端库、把成员的当前事实发送给观察者，也避免每次心跳都写、解析一份完整会话并让全网广播。取整状态、资源组归属和真实服务连接是不同事实，以上分离允许协调者把发现当输入而非吞掉所有错误，因此即使 etcd 能列出某地址，也不能预言该地址上的每次表格装载会成功。

在发现断链和订阅空窗期间，消费者可看到的是上一份已知交付结果；真正删除只有到达下一份读当前键或 Watch Delete 后的状态才可确认。消费者如果还想将发现状态绑定到某一次装载任务，应查询任务自身的进度与完成报告，而不是把节点在 etcd 中存在的期限当成业务提交期限。消费者对同一节点已经发出的查询请求，也不能由后来的一次发现删除令其自动成功或失败：发出后仍可能返回、失败或受超时取消，新的请求才依据新视图换目标。注册身份、地址元数据与派发工作的关系在此有所分工。租约延长的最低成本和检测间隔之间也有取舍，正常节点必须保有在 TTL 内续期以及网络中断恢复的能力；否则消费者把它视为暂停参与，属于系统有意容忍的误报。客户端恰在主动撤销租约时可能依旧短暂看见键，消费者也需要给已存在的 RPC 以失败、取消与重选的路径，这不是发现机制可以单方面擦掉的。

## 边界与常见误解

- **etcd 注册成功不等于服务就绪。** 注册与续租只让发现层知道有这些地址与元数据，查询节点是否加载了目标视图、资源足够、能够承接请求，仍由其它状态和控制面确认。保留 `GoingStop` 标记也不代表键当即消失；等租约被撤销或过期之后的发现快照，与停止标记是不同信息。

- **心跳不是带新地址的周期性全量写。** `KeepAlive` 续的是租约，只有注册或明确的会话更新才改变值。发现的回调个数不应按约每几秒一次去估算；同样，event 的版本改变来自实际关心的事实变化，不等于网络包的全部计数。

- **重新 Watch 不等价于把所有节点删掉重注册。** 连接故障先触发读当前会话及版本重开，正常停止则是撤销租约或到期后的删除。由于上次快照可能落后，重连后先作全量校正，但只有真的从 updated state 消失的节点才会被内存客户端判删；这不能用来保证分布式请求都不遇到陈旧地址。

<figure class="wiki-viz" data-viz="milvus-etcd-discovery-flow" data-kind="graph-relate" data-title="节点、etcd、发现器与协调者之间的读写关系"></figure>

## 源码落点

- `internal/util/sessionutil/session_util.go`：`Session` 的注册、续约、撤销、前缀发现与版本化 Watch。
- `internal/util/streamingutil/service/discoverer/session_discoverer.go`：初始 Get、revision、前缀事件、重连后的全量状态。
- `internal/util/streamingutil/service/resolver/resolver_with_discoverer.go`：等待非空状态、版本变化通知与消费回调。
- `internal/querynodev2/client/manager/manager_client_impl.go` 和 `internal/views/coord/nodeview/querynode_publisher.go`：两层从发现快照到协调器使用的节点信息。

## 参考

- [Milvus：Session 注册与 WatchServices](https://github.com/milvus-io/milvus/blob/master/internal/util/sessionutil/session_util.go)。
- [Milvus：SessionDiscoverer 初始快照与 Watch](https://github.com/milvus-io/milvus/blob/master/internal/util/streamingutil/service/discoverer/session_discoverer.go)。
- [Milvus：Resolver 版本化状态订阅](https://github.com/milvus-io/milvus/blob/master/internal/util/streamingutil/service/resolver/resolver_with_discoverer.go)。

## 与主核 / AI 的关系

这套发现机制给向量检索的调度层提供可联系的查询节点，也决定了节点异常之后多久会从资源集合中消失。数据是否落盘、删除是否可见、向量索引与距离计算是否正确，都不由租约决定。对上层检索应用，一次服务不可达可能同时是目标节点失联和路由仍持有旧快照；对运维和自动体，应该从节点停止标记、发现删除、实际 RPC 和资源组归属分别判断，不能把注册键仍存在解释为检索已经成功或数据仍然安全。
