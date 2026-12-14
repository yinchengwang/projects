---
project: vald
feature: snapshot-refresh-watch
title: K8s watch 到四张快照表：每 tick 全量重建再整体发布
page_type: feature
schema_version: 2
refs:
  - path: pkg/discoverer/k8s/service/discover.go
    symbols: [discoverer, refreshSnapshots, Start, listControllers, byMemoryUsage, responsePod, responseNode, GetPods]
  - path: pkg/discoverer/k8s/service/watch.go
    symbols: [listSyncController, syncOnReconcile, podEntries, nodeEntries]
  - path: pkg/discoverer/k8s/service/conversion.go
    symbols: [podsByAppName, toNodes, toPodMetricsMap, toNodeMetricsMap]
  - path: pkg/discoverer/k8s/handler/grpc/handler.go
    symbols: [server, singleflightKey, wrapDiscoverError]
  - path: internal/k8s/reconciler/list.go
    symbols: [NewListReconciler, listReconciler]
  - path: internal/client/v1/client/discoverer/discover.go
    symbols: [discoverNodes, compareNodeMemory]
---

# K8s watch 到四张快照表：每 tick 全量重建再整体发布

## 先讲个场景

vald 跑在 Kubernetes 上，agent 以 Pod 形式部署，随时可能因为扩缩容、滚动升级或节点驱逐而增删。网关与 discoverer 客户端要回答一个看似简单的问题："此刻集群里有哪些 agent 可以连，它们在哪个节点、哪个命名空间、内存占用多少。"但这个答案在 Kubernetes 里从来不是静态的：Pod 的创建、删除、状态变化通过 watch 事件零散地到达，Node 与 metrics 又是集群级资源，不受命名空间约束。

如果 discoverer 每收到一个事件就直接改动对外提供查询的那张表，读请求就可能撞上一个"半更新"的中间态——某个新 Pod 已经进了按名字的索引，却还没进按节点的索引；或者某个已删除 Pod 的资源还挂在快照里。更糟的是多张表之间需要保持一致，边改边读等于让读请求自己承担同步责任。vald 的做法是把"接收事件"和"对外发布"彻底拆开：watch 事件只更新进程内部的 `sync.Map`，一个周期性的 ticker 每隔 `csd` 触发一次 `refreshSnapshots`，从这些内部 map 全量重建四张快照、排好序、再整体替换对外发布的指针。读请求在整个过程中要么看到旧快照，要么看到新快照，永远不会看到正在构建的半成品。这一页就把这条"从 watch 到快照发布"的链路逐段拆开。

## 一句话职责

`discoverer` 用 `listSyncController` 为 Pod、Node、PodMetrics、NodeMetrics 四类资源各装一个 list reconciler，把 watch 到的列表镜像进内部 `sync.Map`；`Start` 里的 ticker 每个周期调用一次 `refreshSnapshots`，从这些 map 全量重建 `podsByNode`、`podsByNamespace`、`podsByName`、`nodeByName` 四张快照，三个 goroutine 并发排好序后用原子指针整体发布，read 侧直到新指针落地前始终只读旧快照。

## 机制是什么

### 写与读走两条完全隔离的路径

watch 回调 `syncOnReconcile` 只碰内部的四张 `sync.Map`：`pods`、`nodes`、`podMetrics`、`nodeMetrics`。它把转换后的新条目逐个 `Store`，再把快照里已经不存在的键 `Delete` 掉，完成陈旧清理。这条路不接触任何对外发布的 `atomic.Pointer`。读侧的 `GetPods`、`GetNodes`、`GetServices` 则只 `Load` 那几张已发布的快照指针，从不读内部 map。**两条路径唯一的交点是 `refreshSnapshots`**：它在 tick 时把内部 map 的内容拷成新快照并发布。正因为交点只有一个，读路径才不需要任何锁。

### 每 tick 全量重建，不做增量修补

`refreshSnapshots` 每次都 `make` 四张全新的 map，从 `d.nodes.Range` 和 `d.pods.Range` 完整走一遍，把每个节点和每个 Pod 重新构造成 `Info_Node` / `Info_Pod`，再填进四张表。它不会去比较"这次 watch 改了什么"然后增量打补丁。全量重建的代价是每个 tick 都要重新分配和填充整张表，换来的好处是构建期间旧快照完全不动，读请求零阻塞；而且构建逻辑只有一条，不必为新增、更新、删除分别写三套增量分支。注释把这点说得很清楚：这个函数"returns only after every snapshot has been sorted and stored"。

### 排序发生在发布之前，快照一经发布就只读

四张表里的 Pod 分组都按 `byMemoryUsage` 升序排好，`nodeByName` 里的节点也按内存用量排好，然后才 `Store`。所以客户端拿到的快照天然有序，读侧对结果切片做的排序只是针对响应专用拷贝的收尾动作。**发布即冻结**是这套设计的隐含契约：快照里的 `*payload.Info_Pod` 被多张表共享、被所有并发请求共享，任何请求都不能原地改它们。需要剥离嵌套 Node 或重新排序时，一律先做响应专用拷贝。

<figure class="wiki-viz" data-viz="vald-snap-refresh-machine" data-kind="step-machine" data-title="refreshSnapshots 从 watch 状态到四张快照发布的推进"></figure>

### 三类资源集群级、一类命名空间级

`listControllers` 装了四个 list reconciler：node metrics 与 node 的 namespace 传空串，因为它们是集群级资源，若套上 `WithNamespace` 会永远列出空集；pod metrics 与 pod 则传 `d.namespace`，只发现运维声明的那个命名空间。这个区别直接写在函数注释里，是很容易踩的坑。全 namespace 发现时，`podMetrics` 又按 Pod 名做键，同名不同命名空间的 metrics 会撞键——`refreshSnapshots` 在挂载 metrics 时额外校验 `pm.Namespace == "" || pm.Namespace == p.Namespace`，避免串数据。

### 读侧还有 singleflight 兜底

`server` 的 `Pods`、`Nodes`、`Services` 三个 gRPC handler 各自持一个 `singleflight.Group`，用 `singleflightKey` 按前缀、node、namespace、name 拼键。同一键的并发请求只构造一次响应，其余挂起等同一份结果。这层与快照发布是两件事：快照解决"读到一致状态"，singleflight 解决"别让并发请求重复构造同一份大响应"。

## 数据结构长什么样

### 五张发布指针各自指向什么

`discoverer` 结构体里有两组字段，界线很清楚。第一组是四个 `sync.Map`：`pods` 存 `map[string]*[]Pod`（按应用名分组的 Pod 指针切片）、`nodes` 存 `map[string]*Node`、`podMetrics` 存 `PodMetrics`、`nodeMetrics` 存 `NodeMetrics`。这是 watch 直接改写的内部可变状态，只有 `refreshSnapshots` 会读它们。第二组是五个 `atomic.Pointer`：`podsByNode`、`podsByNamespace`、`podsByName`、`nodeByName`、`svcsByName`。这是对外发布的只读快照，每个都指向一个 map，通过 `Load` / `Store` 整体换指针。read 侧所见即这五个指针，永远不碰第一组。

`New` 里先 `make` 五个空 map 并逐个 `Store`，保证任何时刻 `Load` 都不会拿到 nil。读侧因此不必写「快照还没初始化」的分支——这是「读路径无锁、无分支」的前提。内部 map 与发布指针一一对应但不共享存储：watch 改写前者，tick 时把内容拷进全新的后者。这种双缓冲结构让写路径和读路径彻底错开，唯一交点是 `refreshSnapshots`。

### 四张快照的层级与索引维度

`podsByNode` 是三层 map：`map[node]map[namespace]map[name][]pod`，最外层按节点名索引，中间按命名空间，内层按应用名，叶子是按内存排序的 `*Info_Pod` 切片。`podsByNamespace` 是两层：`map[namespace]map[name][]pod`。`podsByName` 是一层：`map[name][]pod`。`nodeByName` 是 `map[name]*Info_Node`，`svcsByName` 是 `map[name]*Info_Service`。四张表里装的都是同一批 `*Info_Pod` / `*Info_Node` 指针，只是索引维度不同——按节点查、按命名空间查、按名字查各自走自己那张表，避免全表扫。

这里的分组切片都是 append 各自分配出来的，互不共享底层数组，这是后面能并发原地排序的前提。每个叶子里装的 `*Info_Pod` 指针则被多张表共享，所以同一个 Pod 在四张表里是同一对象。**索引共享对象、分组不共享数组**，这两条一起成立才既省内存又支持并发排序。

### 领域模型与 protobuf 模型

`conversion.go` 定义了 `Pod` 与 `Node` 两个领域结构：`Pod` 带 `Name`、`NodeName`、`Namespace`、`IP` 与四种 CPU/内存 request/limit；`Node` 带内外网地址与 `CPUCapacity`、`CPURemain`、`MemCapacity`、`MemRemain`。`PodMetrics` 与 `NodeMetrics` 则记录 usage。`refreshSnapshots` 把领域模型转成 `payload.Info_Pod` / `payload.Info_Node`：limit 直接来自 request/limit 字段，request 由 `capacity - remain` 反推，usage 来自 metrics。每个 `Info_Node` 的 `Pods` 字段被初始化成非 nil 的空 `Info_Pods`，这样 `GetNodes` 仍能列出该节点的 Pod，而节点快照本身不携带 Pod 聚合——真正的 Pod 详情始终由 `GetPods` 走 `podsByNode` 提供。

`Info_Pod` 通过 `GetAppName()`、`GetName()`、`GetNamespace()`、`GetIp()`、`GetCpu()`、`GetMemory()`、`GetNode()` 暴露字段；`Info_Node` 除了 `GetName()`、`GetInternalAddr()`、`GetExternalAddr()`、`GetCpu()`、`GetMemory()`，还有 `GetPods()` 这个递归聚合。`Info_Memory` 自身带 `GetLimit()`、`GetRequest()`、`GetUsage()` 三个 getter，且都是 nil-safe：即便某个 Pod 没有 metrics，usage 也按零值参与排序，不会 panic。`Info_Pods` 用 `GetPods()` 暴露 `[]*Info_Pod` 切片，`Info_Services` 同理。这些 getter 让读侧不必到处写 nil 检查。

<figure class="wiki-viz" data-viz="vald-snap-watch-layers" data-kind="arch-layers" data-title="K8s API 到 discoverer 到 gateway 客户端的层次图"></figure>

### 不可变 leaf 与可剥离嵌套

`Info_Pod` 通过 `GetCpu()`、`GetMemory()`、`GetNode()` 暴露字段；`Info_Node` 除了地址与资源，还有 `GetPods()` 这个递归聚合。`responseNode` 只拷贝名字、地址、`Cpu`、`Memory`，丢掉嵌套的 Pod 列表；`responsePod` 拷贝标量字段与 leaf 消息，把 Node 换成 `responseNode` 的拷贝。leaf 消息（`Cpu`/`Memory`）保持共享，因为发布后没人再改它们。这个"共享 leaf、剥离嵌套"的边界是理解拷贝语义的关键。

## 怎么实现的

### 第一步：New 先装好空的发布指针与四类 watch

`New` 一开始 `new(discoverer)`，跑完 functional option 后，先 `make` 五个空 map 并逐个 `Store` 到对应的 `atomic.Pointer`——这一步保证任何时刻 `Load` 都不会拿到 nil，读侧因此不必处理"快照还没初始化"的分支。接着 `k8s.New` 装配 controller，`WithLeaderElection(false, "", "")` 关掉 leader election，把 `listControllers` 返回的四个 reconciler 用 `WithResourceController` 全部接进去。空指针先发布这一点看起来琐碎，实则是"读路径无分支"的前提：客户端永远能拿到一张（哪怕是空的）合法快照。

### 第二步：四个 list reconciler 的差异化配置

`listControllers` 返回四个 controller，每个都由 `listSyncController` 生成。node metrics 用 `toNodeMetricsMap` 并 `WithAddToScheme(k8s.AddMetricsToScheme)`，namespace 为空；pod metrics 用 `toPodMetricsMap`，namespace 为 `d.namespace`，还加了 `reconciler.WithFieldIndex("containers.name", podMetricsContainersNameIndexer)` 让字段选择器生效；pod 用 `d.podEntries`，带 `status.phase` 索引；node 用 `nodeEntries`，同样带 `status.phase` 索引且 namespace 为空。metrics 两类用 `debugLogged` 包一层，把每次转换结果打成 debug 日志。这套配置把"watch 什么、用什么转换、按什么键过滤"三件事集中在十几行里。

### 第三步：listSyncController 与 syncOnReconcile 的镜像

`listSyncController` 是个泛型函数，返回一个 `reconciler.NewListReconciler(name, obj, syncOnReconcile(dst, conv), opts...)`。每次 reconcile，list reconciler 会把匹配的对象列成完整列表传给回调。`syncOnReconcile` 返回的闭包先 `entries := conv(list)` 得到按名索引的新内容，然后两阶段同步：先遍历 `entries` 逐个 `dst.Store(name, val)`，再 `dst.Range` 一遍，凡是不在新快照里的键就 `dst.Delete` 掉。这个"先写新、再删旧"的顺序很关键——若反过来先删，短暂窗口里新条目还没写入，内部 map 会缺数据。陈旧清理放在这里而不是 `refreshSnapshots`，意味着删除事件在 watch 阶段就已经从内部 map 消失。

### 第四步：转换层把 K8s 对象压成领域模型

`podsByAppName` 遍历 `PodList`，跳过正在删除、命名空间不符、非 `PodRunning` 的 Pod；对每个 Pod 把所有容器的 request/limit 累加后按容器数取平均，得到 `CPULimit`、`CPURequest`、`MemLimit`、`MemRequest`；Pod 名优先取 label `app`，没有就把名字按 `-` 切开、去掉最后一段再拼回去。`toNodes` 跳过正在删除的 Node，从 `Status.Addresses` 里挑内外网 IP/DNS，容量取 `Status.Capacity`、剩余取 `Status.Allocatable`。`toPodMetricsMap` / `toNodeMetricsMap` 把 metrics API 的用量也按容器平均。这些转换只产出纯值结构，不含任何共享引用，写进 `sync.Map` 后由 `refreshSnapshots` 统一转成 protobuf 消息。

### 第五步：Start 的 ticker 与错误通道

`Start` 先 `d.ctrl.Start(ctx)` 拿到 controller 的错误流 `dech`，再建一个容量为 `startErrChanBufferSize`（值为二）的缓冲通道 `ech`。一个 goroutine 用 `safety.RecoverFunc` 包住主循环：先 `d.der.StartDialerCache(ctx)` 启动拨号缓存，再 `time.NewTicker(d.csd)`。循环里 `select` 四个分支：`<-ctx.Done()` 返回错误退出；`<-dt.C` 调用 `refreshSnapshots`；`<-dech` 收 controller 错误并转发到 `ech`；若 `dech` 被关闭就把它置 nil，避免关闭的通道永远就绪导致忙循环。缓冲通道让慢消费者不会阻塞这个 select 循环，而 goroutine 自己的 ctx 错误直接交给 errgroup，不塞进通道。

### 第六步：refreshSnapshots 第一段——先建节点快照

`refreshSnapshots` 进来先 `make` 四张空表。`d.nodes.Range` 遍历每个 `Node`，在 `ctx.Done()` 检查后构造 `Info_Node`：名字、内外网地址，`Cpu.Limit` 取 `CPUCapacity`、`Cpu.Request` 取 `CPUCapacity - CPURemain`，`Memory` 同理。若 `d.nodeMetrics.Load(nodeName)` 命中，就把 `nm.CPU` / `nm.Mem` 写进 `Usage`。`Pods` 字段 `new(payload.Info_Pods)` 保证非 nil。注意这里用的是 nil-safe getter：`GetCpu()` / `GetMemory()` 在后续读侧即使遇到 nil 也返回零值，所以排序比较不会 panic。节点快照在所有 Pod 之前建好，因为 Pod 要按 `NodeName` 去 `nodeByName` 找自己的节点指针挂上去。

### 第七步：第二段——遍历 Pod 同时填四张表

`d.pods.Range` 按应用名遍历每个 Pod 指针切片，对每个 Pod 构造 `Info_Pod`：字段与领域模型一一对应，`Cpu`/`Memory` 的 limit、request 直接来自 Pod 结构。metrics 挂载有命名空间校验：虽然 `podMetrics` 按裸 Pod 名做键，但只有 `pm.Namespace == "" || pm.Namespace == p.Namespace` 时才把 usage 写上，防止全 namespace 发现下同名 Pod 串数据。接着 `nodeByName[p.NodeName]` 命中就把节点指针挂到 `pi.Node`。然后一次遍历里同时填三张 Pod 表：`podsByNode[p.NodeName][p.Namespace][appName]`、`podsByNamespace[p.Namespace][appName]`、`podsByName[appName]` 都 append 同一个 `pi` 指针。四张表共享 Pod 指针，但各自的切片是独立分配的。

### 第八步：为什么不给分组切片预留容量

源码注释专门解释了这件事：`len(*pods)` 是应用在整个集群的 Pod 总数，若按它给每个 `(node, namespace, app)` 或 `(namespace, app)` 分组预留容量，会按节点数、命名空间数放大分配——在五十节点、一千 Pod 的量级下，这部分浪费占该 tick 分配字节的约七成。同理 `podsByAppName` 也不按 `len(list.Items)` 给每个分组预留。结论是让 `append` 自然增长。这是一种用少量扩容拷贝换取大幅内存节省的取舍，在周期全量重建的语境下尤其重要：每个 tick 都重建，预留过大等于每个 tick 都浪费。

### 第九步：三个 goroutine 并发排序，互不踩数据

填完表后，三个 goroutine 通过 `d.eg.Go(safety.RecoverFunc(...))` 并发跑，各自 `defer wg.Done()`。第一个遍历 `podsByNode`，顺手补 `nodeByName` 里缺的节点（Pod 引用的节点可能没被 Node watch 到，就造一个只有名字的 `Info_Node`），对每个分组 `slices.SortFunc(p, byMemoryUsage)`，最后 `Store` `nodeByName` 与 `podsByNode`。第二个遍历 `podsByNamespace` 排序后 `Store`。第三个遍历 `podsByName` 排序后 `Store`。三组互不共享底层数组——每个分组切片都是自己 append 出来的——并发原地排序只共享只读的 `*Info_Pod` 元素，因此不会互相踩。`wg.Wait()` 保证 `refreshSnapshots` 返回前所有排序完成。

### 第十步：原子发布与顺序

三个 goroutine 各自 `Store` 自己那张表，没有一把大锁把四张表一起换。这意味着一个极短的窗口里，某个请求可能读到新 `podsByNode` 配旧 `podsByName`。但每张表内部是一致的、已排序的，而读侧对每个 RPC 只用一张表，`GetPods` 不会同时跨 `podsByNode` 与 `podsByName` 取值，所以这种跨表的微小错位不会让单次请求看到撕裂。发布用 `atomic.Pointer.Store`，读用 `Load`，都是单次原子操作，读请求要么拿到旧 map 指针，要么拿到新 map 指针，不存在"指针换了但 map 还在填"的状态。`nodeByName` 由第一个 goroutine 和 Pod 遍历阶段共同写，但都在发布前完成，不会与读并发。

### 第十一步：响应专用拷贝保证快照不被改坏

`responseNode` 与 `responsePod` 是只读浅拷贝：前者丢掉递归的 `Pods`，后者把 `Node` 换成 `responseNode` 的结果。`GetNodes` 里给每个节点造 `rn := responseNode(n)`，再把 `GetPods` 的响应塞进 `rn.Pods`，并且用局部请求 `nreq := &payload.Discoverer_Request{...}` 查询，避免改写调用方的请求对象。`GetPods` 里凡是 append 到响应的都是 `responsePod(p)`，随后对响应切片排序——排的是拷贝，不是共享快照。`wrapDiscoverError` 把 `ErrNodeNotFound` 等映射成 NotFound、把 `ErrInvalidDiscoveryCache` 映射成 Unavailable，客户端据此决定重试还是报错。这一层把"共享快照只读"从约定变成代码事实。

### 第十二步：客户端侧的另一层排序

快照发布后，网关的 discoverer 客户端 `discoverNodes` 通过 `grpc.RoundRobin` 调 discoverer 的 `Nodes`，拿到结果后还用 `slices.SortFunc(nodes.Nodes, compareNodeMemory)` 再按内存排一遍。`compareNodeMemory` / `comparePodMemory` 都基于 `GetMemory().GetUsage()`，getter 的 nil-safe 特性让没有 metrics 的节点按 usage 零参与排序。客户端这层排序和服务端快照排序不重复：服务端的排序保证了按节点/命名空间/名字查询时每组内部有序，客户端排序解决的是多节点合并后的全局顺序。理解这一点，才不会把"快照排序"和"响应排序"混为一谈。

<figure class="wiki-viz" data-viz="vald-snap-parallel-sort" data-kind="timeline-gantt" data-title="四张快照并行构建与排序在时间轴上的重叠"></figure>

## 一次操作里数据怎么变

设想运维把 namespace 设为 `vald`，集群里新起一个名为 `agent-7` 的 Pod，落在 `node-a`、`vald` 命名空间，metrics 显示内存 usage 为 900Mi。

1. **watch 命中**：pod 的 list reconciler 重新列出全部 Pod，`syncOnReconcile` 调 `podEntries` → `podsByAppName`，把 `agent-7` 转成 `Pod` 领域结构，按 label `app`（假设是 `agent`）分组，`Store` 进 `d.pods`。`podMetrics` 的 reconciler 同步把 usage 存进 `d.podMetrics`，键为 `agent-7`。这一步只动内部 map，对外快照毫无变化。
2. **tick 到来**：`Start` 的 `dt.C` 触发 `refreshSnapshots`。它 `make` 四张空表，先 `d.nodes.Range` 建出 `nodeByName`，每个节点带地址、capacity、request 和可能的 metrics usage；`Cpu.Limit` 取 `CPUCapacity`、`Cpu.Request` 取 `CPUCapacity - CPURemain`，`Memory` 同理，metrics 命中时把 usage 填上，`Pods` 初始化为空但非 nil。
3. **填表**：`d.pods.Range` 走到 `agent` 组，构造 `Info_Pod`：`AppName` 为 `agent`、`Name` 为 `agent-7`、`Namespace` 为 `vald`、`Ip` 为 Pod IP，`Cpu`/`Memory` 的 limit 与 request 来自 Pod 结构。`podMetrics.Load("agent-7")` 命中且 namespace 一致，于是 `GetMemory().Usage` 写成 900Mi；`nodeByName["node-a"]` 命中，`pi.Node` 指向该节点。同一个 `pi` 被 append 进 `podsByNode["node-a"]["vald"]["agent"]`、`podsByNamespace["vald"]["agent"]`、`podsByName["agent"]` 三个各自分配的切片。
4. **并发排序**：三个 goroutine 分别给三张表的 `agent` 分组按 `byMemoryUsage` 比较 `GetMemory().GetUsage()` 做升序排序。`agent-7` 的 usage 最大，被排到分组末尾（升序）——注意快照里是升序，把「最吃紧的」放到末尾；读侧若要给运维看热点，会按需要再处理顺序。第一组还顺手补 `nodeByName` 里缺的节点、把 `Pods` 字段补成非 nil。三组排完 `wg.Wait()` 返回，函数才返回。
5. **发布**：三个 `atomic.Pointer.Store` 把新指针发布出去，`podsByNode`、`podsByNamespace`、`podsByName` 都在这一刻换到新 map。此前进来的读请求拿到的还是旧 map，看不到 `agent-7`；此后进来的拿到新 map，三张表里都能查到它。整个过程没有一把锁挡在读路径上。
6. **读请求**：一个 `Pods` 请求带 `node=node-a&namespace=vald&name=agent` 进来，handler 用 `singleflightKey(podPrefix, req)` 拼成 `pods/node-a/vald/agent`，`pgroup.Do` 合并同键的并发请求，`GetPods` 先 `Load` `podsByNode` 并按 `node` 收窄，再按 `namespace` 从 `podsByNamespace` 收窄，按 `name=agent` 找到分组，对每个 Pod 做 `responsePod` 拷贝（其中 `Node` 再走 `responseNode`，剥掉递归 Pod 列表），直接返回。命名查询不再排序，因为分组已按 usage 有序。客户端拿到的 `Info_Pod` 与共享快照互不干扰，快照原样不动。

7. **异常收尾**：若 `name` 在分组里找不到，`GetPods` 返回 `errors.ErrPodNameNotFound(req.GetName())`，`wrapDiscoverError` 把它映射成 gRPC `NotFound`；若 `Load` 到的快照指针为 nil（理论上 `New` 已避免），则映射成 `Unavailable`，客户端会重试并计入熔断。两种错误的处理完全不同，这正是错误映射分家的意义。

整个过程中，watch 写入、快照构建、结果排序、指针发布四个阶段彼此解耦，唯一的同步点是 tick。

## 关键取舍

**全量重建 vs 增量修补。** 增量只改变化的部分，CPU 更省，但要为新增、更新、删除各写一套分支，还要维护四张表之间的一致性，复杂度高。全量重建逻辑单一、天然一致，代价是每个 tick 重做一遍。discoverer 选了后者，因为快照规模有限、tick 间隔可控，而正确性更重要。

**每 tick 发布 vs 每事件发布。** 每事件发布能让读请求最快看到变化，但事件密集时会让读请求频繁看到中间态。每 tick 整体发布把不一致窗口压缩为零，代价是可见性延迟最多一个 `csd`。对服务发现来说，一个 tick 的延迟远小于一次 RPC 的生命周期，可以接受。

**并发排序 vs 串行排序。** 三组互不共享底层数组，并发排序能把构建延迟压到最慢一组的耗时。代价是要有明确的"不共享"证明——源码用注释固定了这条不变式，并靠"每组各自 append"来保证。若将来有人改成共享切片，并发排序就会数据竞争。

**放弃预分配。** 按全局 Pod 数给每个分组预留容量会放大七成内存，改用 append 自然增长，用少量扩容换大幅内存节省。在周期重建场景下，这类取舍比单次性能优化更划算。

**命名空间与集群级资源分开。** Node 与 NodeMetrics 必须跨命名空间发现，传空 namespace；Pod 与 PodMetrics 限定在 `d.namespace`。把这两类混用会要么列出空集、要么串数据。

## 边界与常见误解

- **以为 watch 事件直接更新对外快照，其实它只改内部 `sync.Map`**：对外发布只发生在 `refreshSnapshots` 的 tick 里。读请求永远不读内部 map，因此 watch 写得再频繁也不会让读请求看到半成品。
- **以为四张表是四份独立拷贝，其实它们共享同一批 `*Info_Pod` 指针**：只是索引维度不同。共享指针让内存翻倍的问题不存在，但也意味着任何请求都不能原地改快照里的 Pod，必须走 `responsePod` 拷贝。
- **以为并发给四张表排序会互相踩，其实三组分组切片互不共享底层数组**：每个分组都是自己 append 出来的，并发原地排序只共享只读的元素指针。这条不变式一旦被破坏就会数据竞争。
- **以为 `nodeByName` 只由 Node watch 填充，其实 Pod 引用的节点若没被 watch 到会在排序 goroutine 里补一个只有名字的 `Info_Node`**：这样 `GetNodes` 仍能列出节点，即便没有它的容量与地址信息。
- **以为全 namespace 发现下 metrics 按 Pod 名挂载不会串，其实同名不同 namespace 会撞键**：源码额外校验 `pm.Namespace == "" || pm.Namespace == p.Namespace`，不匹配就不挂 usage。这是全 namespace 模式下的关键防护。
- **以为 discoverer 客户端拿到结果就直接用，其实 `discoverNodes` 还会按内存再排一次**：服务端快照的排序保证分组内有序，客户端排序解决多节点合并后的全局顺序，两者层次不同。

## 源码落点

watch 镜像链在 `pkg/discoverer/k8s/service/watch.go` 的 `listSyncController`、`syncOnReconcile`、`podEntries`、`nodeEntries`；转换层在同目录 `conversion.go` 的 `podsByAppName`、`toNodes`、`toPodMetricsMap`、`toNodeMetricsMap`；快照构建与发布在 `pkg/discoverer/k8s/service/discover.go` 的 `discoverer`、`Start`、`refreshSnapshots`、`listControllers`、`byMemoryUsage`；响应拷贝在同文件的 `responsePod`、`responseNode`、`GetPods`。list reconciler 的泛型骨架在 `internal/k8s/reconciler/list.go` 的 `NewListReconciler`。gRPC 层的 singleflight 与错误映射在 `pkg/discoverer/k8s/handler/grpc/handler.go` 的 `server`、`singleflightKey`、`wrapDiscoverError`。客户端再排序在 `internal/client/v1/client/discoverer/discover.go` 的 `discoverNodes`、`compareNodeMemory`。

## 参考

- [Vald 官方文档：Discoverer 与服务发现](https://vald.vdaas.org/docs/)
- [Vald GitHub 源码仓库](https://github.com/vdaas/vald)
- [Kubernetes List-Watch 机制说明](https://kubernetes.io/docs/reference/using-api/api-concepts/#efficient-detection-of-changes)

## 与主核 / AI 的关系

这一页讲的是"状态从外部事件流进入系统"的那一侧：watch 把 Kubernetes 的期望状态镜像进内部 map，tick 再把内部状态物化成不可变快照发布。对 AI 工程而言，这套"写路径只改可变状态、读路径只读已发布快照、周期做一次原子交换"的模式，可以直接用在向量索引的元数据同步、模型版本热切换、特征表刷新等场景——只要读请求能容忍一个周期的可见性延迟，就换来了一个完全无锁的热路径。它与主核在"索引状态可见性"问题上是同构的：vald 用 `atomic.Pointer` 发布不可变快照，主核用目录/元数据版本控制发布索引状态，两者都在追求"读者永远看到一致版本"。差别在于 vald 的一致性边界是单张快照表内的严格一致、跨表允许极短错位，主核则需要更强的持久化原子性保证。
