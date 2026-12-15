---
project: vald
feature: client-address-pool-dns
title: 客户端侧地址池与 DNS 发现：先查 discoverer，失败退回 DNS，再按集合差异增删连接
page_type: feature
schema_version: 2
refs:
  - path: internal/client/v1/client/discoverer/discover.go
    symbols: [Start, updateDiscoveryInfo, dnsDiscovery, discover, discoverNodes, discoverAddrs, disconnectOldAddrs, GetAddrs, GetReadClient, connect, disconnect, compareNodeMemory, comparePodMemory]
  - path: internal/client/v1/client/discoverer/option.go
    symbols: [WithServiceDNSARecord, WithDiscoverDuration, WithAutoConnect, WithPort, WithNodeName, WithNamespace]
  - path: internal/net/grpc/client.go
    symbols: [New, RoundRobin, StartConnectionMonitor, RangeConcurrent, GetBackoff]
  - path: internal/errors/discoverer.go
    symbols: [ErrAddrCouldNotDiscover, ErrNodeNotFound]
  - path: internal/errors/grpc.go
    symbols: [ErrGRPCClientNotFound, ErrGRPCClientConnNotFound]
  - path: internal/sync/atomic/alias.go
    symbols: [Pointer]
---

# 客户端侧地址池与 DNS 发现：先查 discoverer，失败退回 DNS，再按集合差异增删连接

## 先讲个场景

网关要向几百个 agent 分发向量请求，它得先知道这些 agent 的地址。最直接的办法是把地址写进配置，但 K8s 里 Pod 随时滚动更新，IP 每次都在变；另一种办法是让网关每次现查 K8s API，可那会把控制面压垮。vald 的解法是让每个网关进程自己维护一份**agent 地址池**：启动时问 discoverer 服务要一份当前拓扑，之后每个发现周期再问一次，把新旧地址集做个对比，只对变化的部分增删连接。

但 discoverer 本身也可能没准备好——它可能还在等第一个 K8s watch 事件，快照是空的；或者 discoverer 服务根本连不上。这时候如果网关就停在"无地址"状态，整个搜索链路就瘫了。因此地址池有第二条腿：DNS 解析。配置里给一个 service DNS 名，`net.DefaultResolver.LookupIPAddr` 把它解成一组 IP，拼上端口就能立刻建连接。第一条腿给出精确的、按内存热点排序的拓扑；第二条腿给出"至少能通"的兜底。两条路都汇进同一个 `atomic.Pointer[[]string]` 地址池，广播逻辑只读这个池子，不必关心地址来自哪条路。这一页就把地址池的初始化、周期刷新、双路回退与差量调整讲清楚。

## 一句话职责

`client.Start` 启动时先 `updateDiscoveryInfo` 问 discoverer，失败或空结果就 `dnsDiscovery` 兜底，把地址存进 `addrs` 并逐个 `connect`，再每 `dscDur` 触发一次 `discover`；`discover` 拿新地址集对比旧集，`disconnectOldAddrs` 只对不在新集里的旧地址 `disconnect`，从而避免整池重建。

## 机制是什么

### 两条发现路径解决不同问题

discoverer 路径（`updateDiscoveryInfo` → `discoverNodes` → `discoverAddrs`）返回的是 K8s 视角的精确拓扑：哪个节点上有哪些 Pod，Pod 的 IP 是什么，还能按内存用量排序。它让网关知道每个 agent 的健康与热点情况。DNS 路径（`dnsDiscovery`）只做一次 `LookupIPAddr`，拿到 service 后面的所有 IP，拼上端口就建连；它不知道 Pod 归属、不知道资源用量，但几乎总能用——只要 K8s service 存在就有 DNS 记录。

两条路径在 `Start` 和 `discover` 里都是同样的组合顺序：先试 discoverer，失败就退回 DNS。这个顺序不是随意的：discoverer 给出的信息更丰富，应该优先；DNS 是降级方案，只在前者失效时启用。若 DNS 也失败，才把错误往上报。

### 地址池是一个原子指针

`client` 结构体里 `addrs atomic.Pointer[[]string]` 是唯一的状态出口。`GetAddrs` 若 `Load` 到 nil 就现场做一次 DNS 发现，否则解引用返回切片。`discover` 拿到新地址集后 `c.addrs.Store(&connected)`，替换整个指针。读路径（网关广播前取地址）只读这一个原子指针，无锁、无拷贝；写路径只在刷新时发生，且用新切片整体替换，不存在"半更新"状态。

### 差量调整而不是整池重建

`disconnectOldAddrs` 先把新旧地址各建一个 `map[string]struct{}`，遍历旧地址里不在新集里的那些，异步 `disconnect`；再用 `RangeConcurrent` 扫连接池，把既不在新集也不在 stale 集里的孤立连接也清掉。新地址则通过 `connect` 逐个建连。结果是滚动发布时只有被替换的 Pod 连接被摘掉，其余连接原样保留——如果整池重建，一次发布就会让全部 agent 瞬间断连。

<figure class="wiki-viz" data-viz="vald-pool-arch-layers" data-kind="arch-layers" data-title="discoverer 服务与客户端地址池的分层依赖：两条发现路径汇入同一地址池"></figure>

## 数据结构长什么样

### client 结构体的关键字段

`client` 里与发现直接相关的字段有：`dscClient grpc.Client` 指向 discoverer 服务；`client grpc.Client` 是写/主 agent 客户端；`readClient grpc.Client` 是只读副本客户端，可为 nil；`addrs atomic.Pointer[[]string]` 是地址池；`nodeName`、`name`、`namespace` 是查询 discoverer 的三个维度；`dns` 是 service DNS 名；`port` 是 agent 端口；`dscDur` 是发现周期；`autoconn` 决定是否自动建断连；`readReplicaReplicas` 与 `roundRobin` 控制读写客户端的选择比例；`eg errgroup.Group` 管后台 goroutine；三个回调 `onConnect`、`onDisconnect`、`onDiscover` 让上层感知地址变化。

### 三条 gRPC 客户端通道

GetClient 直接返回写客户端 `c.client`。GetReadClient 在 `readClient == nil` 或 `readReplicaReplicas == 0` 时返回写客户端；否则用 `roundRobin.Add(1) % (readReplicaReplicas + 1)` 决定：整除时返回写客户端，其余返回只读客户端。这个比例意味着"每 N+1 次里有一次走主、N 次走只读副本"，把读流量按副本数摊到只读节点上。地址池本身不区分读写——同一个地址既可能进写客户端也可能进只读客户端，具体由网关的广播类型决定。

### 地址集的两套容器

`discoverAddrs` 用 `make([]string, 0, podLength)` 预分配切片，容量是所有节点 Pod 数之和。`disconnectOldAddrs` 用两个 `map[string]struct{}`（`cur` 与 `stale`）做集合判定，再让 `RangeConcurrent` 扫连接池。切片用于有序遍历与广播轮转，map 用于 O(1)  membership 判定——两种容器各司其职。pool 里的连接既不在新集也不在 stale 集时才被 sweep 掉，这个三重判定保证"正在被摘的旧地址"不会被并发扫连接的代码重复处理。

### 排序键与轮转取地址

`discoverNodes` 拿到 `Info_Nodes` 后 `slices.SortFunc(nodes.Nodes, compareNodeMemory)` 按节点内存用量升序排；`discoverAddrs` 对每个节点的 Pod 列表也用 `comparePodMemory` 排。然后外层按 `i` 从零到 `maxPodLen`、内层遍历节点，取"每个节点的第 i 个 Pod"。这样内存用量相近的 Pod 在各节点上处于同一排名位置，跨节点轮转时不会每次都把最热节点排在前面。两个比较器都基于 nil-safe 的 `GetMemory().GetUsage()`——没有 metrics 的对象按零处理。

### 起始地址怎么拼出来

`WithServiceDNSARecord` 把 service 的 A 记录名存进 `c.dns`，`WithPort` 存 `port`。DNS 路径里 `net.JoinHostPort(ip.String(), uint16(c.port))` 把解析出的每个 IP 与端口拼成一个地址字符串；discoverer 路径里同样用 `JoinHostPort(node.GetPods().GetPods()[i].GetIp(), uint16(c.port))` 把 Pod IP 拼成地址。两条路产出的地址格式完全一致——都是 `host:port` 字符串，这正是它们能汇入同一个 `[]string` 池子的前提。池子里不存端口以外的任何元信息：没有 Pod 名、没有节点名、没有资源用量，那些只在构造阶段用来排序，排序完就丢弃。

### 连接监控通道与错误循环

`Start` 同时监听三个 `<-chan error`：`dech` 来自 discoverer 客户端，`aech` 来自 agent 客户端，`rrech` 来自只读客户端（可能为 nil）。channel 关闭时把它置 nil，select 里 nil channel 永远阻塞，相当于自动摘掉这条监听。任何通道送来错误都 `log.Error` 后写进 `ech`，对外暴露的连接异常就在这个 channel 上。这套结构意味着发现周期与连接异常共用同一个事件循环：连接抖动立刻可见，周期刷新照常进行，两者不会互相阻塞。退出时 `finalize` 关客户端并把非取消的 context 错误合并返回，保证goroutine 不会泄漏。

<figure class="wiki-viz" data-viz="vald-pool-step-machine" data-kind="step-machine" data-title="discover 到 compare 再到 connect/disconnect 的推进"></figure>

## 怎么实现的

### 第一步：New 只应用选项

`New(opts...)` 把默认选项与传入选项依次应用到新 `client`，任何选项失败都包成 `ErrOptionFailed`。此时还没建任何连接、没有 goroutine。真正的启动在 `Start`。

### 第二步：Start 启动连接监控并定初始地址

`Start(ctx)` 先给 `dscClient` 启 `StartConnectionMonitor`，若 `readClient` 非 nil 也启一个。然后 `addrs, err := c.updateDiscoveryInfo(ctx)`；若出错或 `len(addrs) == 0`，就 `addrs, err = c.dnsDiscovery(ctx)`。注意这里用 `||` 而不是只判错误：discoverer 成功但返回空列表也要回退 DNS——一个能连上却没有 Pod 的 discoverer，对网关同样没用。

### 第三步：首批地址建连

若 `c.client == nil`（首次启动），用 `grpc.New("Agent Client", append(opts, grpc.WithAddrs(addrs...), grpc.WithErrGroup(c.eg))...)` 建客户端，启连接监控，再逐个调 `onConnect` 回调。若客户端已存在，则对每个地址调 `c.connect`，再启监控。`c.connect` 只在 `autoconn && c.client != nil` 时调 `c.client.Connect`，并触发 `onConnect` 回调；`autoconn` 关闭时它什么都不做，连接由调用方自己管。最后 `c.addrs.Store(&addrs)` 发布地址池。

### 第四步：周期循环

`Start` 起一个 goroutine，用 `time.NewTicker(c.dscDur)` 每周期调 `c.discover(ctx)`。循环同时监听三个监控 channel（discoverer、写客户端、读客户端）的错误与 context 取消；任何错误都 `log.Error` 后推进 `ech`，并把 `err` 归零继续监听。退出时 `finalize` 关掉 discoverer 客户端，若 `autoconn` 则也关写客户端，并把非取消的 context 错误合并返回。这个结构让"连接抖动"与"周期刷新"在同一事件循环里处理，不需要额外的锁。

### 第五步：discover 的双路回退

`discover(ctx)` 先判 `c.dscClient == nil || (c.autoconn && c.client == nil)`，命中就直接返回 `ErrGRPCClientNotFound`。接着若有 backoff 就用 `bo.Do` 包住 `updateDiscoveryInfo`，错误为 `ErrGRPCClientNotFound` 或 `ErrGRPCClientConnNotFound("*")` 时不算致命，继续重试；其余错误立刻返回。没有 backoff 时直接调一次。若结果仍出错，`log.Warnf` 后转 `dnsDiscovery`；DNS 也失败才返回错误。成功后 `oldAddrs := c.GetAddrs(ctx)` 拿到旧池，`c.addrs.Store(&connected)` 发布新池，最后 `disconnectOldAddrs(ctx, oldAddrs, connected)` 做差量清理。**发布在前、清理在后**：新地址已经可用，旧连接的摘除是后台行为，不会阻塞地址切换。

### 第六步：updateDiscoveryInfo 组装拓扑

`updateDiscoveryInfo` 先 `discoverNodes(ctx)`，节点为 nil 返回 `ErrNodeNotFound("all")`；再 `discoverAddrs(ctx, nodes)`，地址为空返回 `ErrAddrCouldNotDiscover`。最后若 `onDiscover` 非 nil 就调它，回调失败也算整个发现失败。这条路径把"查节点、取地址、通知上层"三步串成一个事务：任何一步失败，新地址集都不会被发布。

### 第七步：discoverAddrs 跨节点轮转

`discoverAddrs` 先遍历所有节点，对有 Pod 的节点按 `comparePodMemory` 排序，累计 `podLength`、记录 `maxPodLen`。然后 `for i := 0; i < maxPodLen; i++` 外层循环，内层遍历节点，取第 i 个 Pod 的 IP 拼端口，调 `c.connect`。连接失败只记 Debug 日志并把 `err` 归零，不把它计为失败——Pod 正在启动或正在关闭时连不上是常态。内层还检查 `ctx.Done()`，让取消能及时打断大规模拓扑的遍历。

### 第八步：disconnectOldAddrs 的差量清理

`disconnectOldAddrs` 在 `!c.autoconn` 时直接返回 nil。否则先造 `cur` 与 `stale` 两个 map：遍历新地址填 `cur`，遍历旧地址，不在 `cur` 里的记入 `stale` 并用 `eg.Go(safety.RecoverFunc(...))` 异步 `disconnect`。最后 `c.client.RangeConcurrent(ctx, len(connectedAddrs)/3, ...)` 扫连接池里的地址，只摘既不在 `cur` 也不在 `stale` 的那些。`len/3` 是并发度：地址多时并发扫，地址少时至少为一。`RangeConcurrent` 的回调拿到连接对象但这里不使用它，只按地址判定。

### 第九步：GetAddrs 的惰性回退

`GetAddrs` 若原子指针为 nil，就现场做一次 `dnsDiscovery`，失败返回 nil。这是地址池还没发布时的最后防线——广播逻辑调用 `GetAddrs` 时不会因为尚未 Start 而拿到空地址。正常情况下指针非 nil，直接解引用返回切片，零分配、零锁。

### 第十步：DNS 发现怎么建连

`dnsDiscovery` 调 `net.DefaultResolver.LookupIPAddr(ctx, c.dns)`，解析失败或结果为空返回 `ErrAddrCouldNotDiscover(err, c.dns)`。对每个 IP 用 `net.JoinHostPort(ip.String(), uint16(c.port))` 拼地址，逐个 `connect`；连接失败的只记 Debug 日志、不进结果切片。若所有地址都连不上，返回同样的错误。非空时调 `onDiscover` 回调。注意它与 `updateDiscoveryInfo` 的差别：DNS 路径连不上就丢掉那个地址，discoverer 路径连不上也照样把地址放进结果——前者是"能连才用"，后者由后续广播的熔断逻辑去处理坏地址。

### 第十一步：选项怎么影响链路

`WithServiceDNSARecord` 设置 `dns`，`WithPort` 设置 `port`，`WithDiscoverDuration` 解析周期字符串写 `dscDur`，`WithAutoConnect` 决定 `autoconn`，`WithNodeName` / `WithName` / `WithNamespace` 决定查 discoverer 时的三个维度，`WithErrGroup` 注入 errgroup，`WithOnConnect` / `WithOnDisconnect` / `WithOnDiscover` 装回调。这些选项不改变发现算法本身，只改变"问谁、多久问一次、连上了通知谁"。

<figure class="wiki-viz" data-viz="vald-pool-state-diff" data-kind="state-diff" data-title="地址集变化前后的连接集合对比：旧地址被摘、新地址建池"></figure>

## 一次操作里数据怎么变

一次滚动发布：网关原本连着 agent-a、agent-b、agent-c 三个地址，发布后 agent-a 被替换成 agent-d。

1. **周期触发**：`dt.C` 到点，`discover(ctx)` 被调用。旧池 `oldAddrs = ["agent-a", "agent-b", "agent-c"]`。

2. **查节点**：`discoverNodes` 用 `grpc.RoundRobin` 调 discoverer 的 `Nodes` RPC，请求里带 `namespace`、`name`、`nodeName`。返回四个节点，`slices.SortFunc(..., compareNodeMemory)` 按内存用量升序排。

3. **取地址**：`discoverAddrs` 对每个节点的 Pod 按 `comparePodMemory` 排序，再按"第 i 个 Pod"跨节点轮转。agent-a 已成旧 Pod，被连接失败挡在结果外；agent-d 是新 Pod，连接成功进入结果。得到 `connected = ["agent-b", "agent-c", "agent-d"]`。

4. **发布**：`c.addrs.Store(&connected)` 把原子指针指向新切片。此刻任何广播立即用新地址，agent-a 不再收到新请求。

5. **建新连**：`discoverAddrs` 在为 agent-d 拼地址时已调过 `c.connect`，所以新连接在发布前就建好了。地址切换时 agent-d 是热连接，不会有一个"有地址没连接"的窗口。

6. **摘旧连**：`disconnectOldAddrs` 造 `cur = {b, c, d}`、`stale = {a}`，异步对 agent-a 调 `disconnect` 并触发 `onDisconnect`。随后 `RangeConcurrent` 扫连接池，b、c 在 `cur` 里、d 在 `cur` 里、a 在 `stale` 里，都不动；只有既不在新集也不在 stale 集的孤立连接才被 sweep。

7. **最终结果**：三个连接里两个原样保留、一个新建、一个摘除。整池不重建，发布期间的广播不中断。若 discoverer 这一步返回错误，`discover` 会转 DNS：DNS 给出 service 后面的全部 IP，其中可能含尚未就绪的新 Pod 与正在退出的旧 Pod，网关按连接是否成功筛一遍，仍能维持可用地址集——精度差一些，但不会断服。

8. **另一端的视角**：discoverer 服务那边，`GetPods` 已经把每个 Pod 按内存排好序、`responsePod` 已经剥掉递归嵌套；客户端这里的 `comparePodMemory` 再排一次，是为了跨节点合并时"每个节点的第 i 个 Pod"能对齐同一个热点排名。服务端排序保证组内有序，客户端排序决定跨节点合并后的次序，两者用同一个比较函数但解决不同问题。

把这八步连起来，真正变化的只有三样东西：**地址视图**（`atomic.Pointer` 从旧切片整体切到新切片）、**连接集合**（按 cur/stale 差量增删）、**错误归属**（discoverer 失败被 DNS 兜住，DNS 也失败才上报）。值得记住的是发布顺序：`addrs.Store(&connected)` 一定在 `disconnectOldAddrs` 之前——先把新地址交给广播，再去摘旧连接。反过来做的话，摘旧连期间广播会拿到"新地址还没发布、旧连接已断"的空窗，这正是差量更新里最容易写错的一步。

## 关键取舍

**精确拓扑 vs 可用性。** discoverer 给出按资源排序的精确地址，但依赖 K8s watch 与快照发布；DNS 只给一组 IP，却几乎总能用。先精确后兜底的顺序，让正常情况下的质量与异常情况下的可用性兼得。

**整池替换 vs 逐连接变更。** 地址池用 `atomic.Pointer` 整体替换，读路径零锁；连接层用 `disconnectOldAddrs` 做差量，避免滚动发布时全量断连。这两层的选择互不冲突：池是一份不可变快照，连接是可变资源，各自用最合适的更新方式。

**discoverer 连接失败不剔除 vs DNS 连接失败剔除。** `discoverAddrs` 把连不上的地址仍放进结果，由广播层熔断处理；`dnsDiscovery` 只保留连得上的地址。前者保留拓扑完整性，后者因为 DNS 本身没有归属信息，只能靠连接结果判断可用性。

**autoconn 开关。** `autoconn` 关闭时，`connect` / `disconnect` 都不做实际动作，`disconnectOldAddrs` 直接返回。地址池仍然更新，但连接生命周期交给上层——这让客户端既能当"自带连接管理"的组件用，也能当"只给地址"的发现库用。

## 边界与常见误解

- **以为网关每次广播都现查 discoverer，其实它只读 `atomic.Pointer[[]string]` 地址池**：discoverer 只在启动与每个发现周期被调用，读路径零网络往返。
- **以为 discoverer 失败就停服，其实会退回 DNS**：`Start` 和 `discover` 都在 discoverer 出错或返回空地址时调 `dnsDiscovery`，service DNS 仍在就有地址。
- **以为滚动发布会整池重建连接，其实 `disconnectOldAddrs` 只摘不在新集里的旧地址**：`RangeConcurrent` 那一步只清既不在新集也不在 stale 集的孤立连接。
- **以为 `GetAddrs` 只读不动，其实池为 nil 时它现场做一次 DNS 发现**：这是 Start 之前广播仍能拿到地址的兜底。
- **以为 `GetReadClient` 总返回只读客户端，其实每 `readReplicaReplicas+1` 次有一次走写客户端**：`roundRobin.Add(1)` 的取模决定这个比例。
- **以为 `discoverAddrs` 连接失败会把地址丢掉，其实它照样把地址放进结果**：K8s 侧地址是拓扑事实，坏地址的熔断交给广播层；只有 DNS 路径才按连接结果筛。
- **以为地址池更新与旧连接清理由同一把锁保护，其实发布在前、清理在后**：`addrs.Store` 先完成，摘旧连是之后的异步行为，不阻塞地址切换。
- **以为 `autoconn` 关闭时地址池也不更新，其实池照更不误**：关掉的只是 `connect` / `disconnect` 的实际动作，上层仍然能拿到最新地址自行管理连接。

## 源码落点

地址池主链在 `internal/client/v1/client/discoverer/discover.go` 的 `Start`、`discover`、`updateDiscoveryInfo`、`discoverNodes`、`discoverAddrs`、`disconnectOldAddrs`、`GetAddrs`、`GetReadClient`、`connect`、`disconnect`，比较器是 `compareNodeMemory` 与 `comparePodMemory`。DNS 回退在同文件的 `dnsDiscovery`，它用 `net.DefaultResolver.LookupIPAddr` 与 `net.JoinHostPort`。配置旋钮在 `internal/client/v1/client/discoverer/option.go` 的 `WithServiceDNSARecord`、`WithDiscoverDuration`、`WithAutoConnect`、`WithPort`、`WithNodeName`、`WithNamespace`。底层 gRPC 原语在 `internal/net/grpc/client.go` 的 `New`、`RoundRobin`、`StartConnectionMonitor`、`RangeConcurrent`、`GetBackoff`。错误构造器在 `internal/errors/discoverer.go` 的 `ErrAddrCouldNotDiscover`、`ErrNodeNotFound` 与 `internal/errors/grpc.go` 的 `ErrGRPCClientNotFound`、`ErrGRPCClientConnNotFound`。地址池的原子指针来自 `internal/sync/atomic/alias.go` 的 `Pointer`。

## 参考

- [Vald 官方文档：Discoverer 与网关配置](https://vald.vdaas.org/docs/)
- [Vald GitHub 源码仓库](https://github.com/vdaas/vald)
- [Kubernetes Service DNS 记录说明](https://kubernetes.io/docs/concepts/services-networking/service/#dns)

## 与主核 / AI 的关系

这一页讲的是"不可变快照 + 差量副作用"的组合：地址池用原子指针整体发布、读路径零锁；连接层按集合差异增量增删、滚动发布不中断。对 AI 工程而言，这是一个通用模式——把"当前视图"做成不可变快照供高频读取，把"副作用"限制在对旧新快照差异的处理上。这与主核在"索引状态可见性"上的做法同构：目录版本一次性发布新索引状态，读事务看到一致快照，副作用（清理旧文件、释放旧缓冲）延后到切换之后。差别在于主核靠事务与锁管理生命周期，vald 靠原子指针与异步 `disconnect`，更轻，也更依赖回调与连接监控把异常及时暴露出来。
