---
project: vald
feature: response-pod-strip-nodes
title: responsePod 响应专用拷贝与递归剥离：leaf 共享、嵌套切断，共享快照全程只读
page_type: feature
schema_version: 2
refs:
  - path: pkg/discoverer/k8s/service/discover.go
    symbols: [responsePod, responseNode, stripResponsePodNodes, GetPods, GetNodes, GetServices, byMemoryUsage]
  - path: apis/grpc/v1/payload/payload.pb.go
    symbols: [Info_Pod, Info_Node, Info_Pods, Info_Memory, Info_Pods]
  - path: pkg/discoverer/k8s/handler/grpc/handler.go
    symbols: [Pods, Nodes, Services, singleflightKey, wrapDiscoverError, CloneVT]
  - path: internal/errors/discoverer.go
    symbols: [ErrInvalidDiscoveryCache, ErrNodeNotFound, ErrNamespaceNotFound, ErrPodNameNotFound]
---

# responsePod 响应专用拷贝与递归剥离：leaf 共享、嵌套切断，共享快照全程只读

## 先讲个场景

一个客户端向 discoverer 请求 `node-a` 上的全部 Pod。快照里 `node-a` 挂着 200 个 Pod，每个 Pod 的 `Node` 字段都指向同一个节点对象；而那个节点对象的 `Pods` 字段又装着这 200 个 Pod。如果把这份结构原样序列化，节点里嵌 Pod、Pod 里又嵌节点，体积不是 200 份 Pod 而是 200 份"Pod + 整个节点子树"——响应体随集群规模平方级膨胀，极端情况下还会形成环，序列化器直接卡死。

更隐蔽的是并发问题。这 200 个 Pod 与那个节点被所有并发查询共享，发布后任何写都是禁止的。但响应构造偏偏有两个写需求：按内存排序要重排切片顺序，剥离嵌套要把 `p.Node = nil`。若直接改在共享指针上，一个请求的重排会污染另一个请求看到的顺序，一次剥离会把全局的节点链接抹掉。vald 的做法是把写限制在**响应专用拷贝**上：leaf 消息继续共享，凡是要改的那一层先造新对象。这一页就把 `responsePod`、`responseNode`、`stripResponsePodNodes` 三个函数的拷贝边界与剥离时机讲清楚。

## 一句话职责

`responsePod` 为每个 Pod 造响应专用浅拷贝：标量字段复制、`Cpu`/`Memory` leaf 沿用、`Node` 换成不带 `Pods` 的 `responseNode` 拷贝；`GetPods` 只把这层拷贝交给排序；`GetNodes` 再把 Pod 列表嵌回节点时用 `stripResponsePodNodes` 把 Pod 的 `Node` 置 nil，切断"节点→Pod→节点"的递归链，共享快照全程只读。

## 机制是什么

### 为什么必须切断递归而不是压缩它

快照里节点带一个 `Pods` 占位是为了让 `GetNodes` 能列出该节点的 Pod，但同一批 Pod 的 `Node` 字段也指向这个节点。若响应保留双向链接，gRPC 序列化会沿两条路各走一遍：节点的 `Pods` 里每个 Pod 又带一个完整节点，节点又带全部 Pod。源码注释点明，早期原地实现甚至让单节点 `GetNodes` 响应变成**循环结构**。这不是"体积大一点"的问题，而是正确性缺陷。`responseNode` 在构造节点拷贝时干脆不带 `Pods` 字段，从源头切断这条链；`GetNodes` 随后把真正的 Pod 列表单独填进响应节点的 `Pods`，形成单向的"节点→Pod"，不再有回路。

### 拷贝边界：只隔离会被写的那一层

`Info_Pod` 带 `AppName`、`Name`、`Namespace`、`Ip`、`Cpu`、`Memory`、`Node`；`Info_Node` 带 `Name`、`InternalAddr`、`ExternalAddr`、`Cpu`、`Memory`、`Pods`。`responsePod` 把标量字段原样复制，`Cpu` 与 `Memory` 两个指针直接沿用，`Node` 调 `responseNode` 另造。**leaf 共享、嵌套另拷**：leaf 在快照发布后没人写，共享它是安全的；`Node` 会被剥离置 nil，`Pods` 会被填响应内容，因此必须另造。全深拷贝会让每次响应分配成倍增长，只隔离会被改的一层，既安全又便宜。

### 三个函数各管一段

`responsePod` 管 Pod 壳与节点链接的替换，`responseNode` 管节点壳与递归聚合的丢弃，`stripResponsePodNodes` 管"节点作用域响应"里冗余链接的二次清理。三者互不调用对方的上层逻辑，只在职责交界处衔接：`GetPods` 每个命中都过 `responsePod`，`responsePod` 内部过 `responseNode`；`GetNodes` 拿到 `GetPods` 的结果后再过 `stripResponsePodNodes`。这条链保证响应里的每个 Pod 都是新对象，任何剥离与排序都落在响应内。

<figure class="wiki-viz" data-viz="vald-respod-struct" data-kind="struct-layout" data-title="Info_Pod 与嵌套 Info_Node 的字段布局及共享/拷贝边界"></figure>

## 数据结构长什么样

### Info_Pod 与 Info_Node 的字段分工

`Info_Pod` 的七个字段里，前四个是标量，两个资源 leaf 是消息指针，最后一个 `Node` 是嵌套消息。`Info_Node` 的六个字段里，前三个是标量，两个 leaf 是消息指针，最后一个 `Pods` 是 `*Info_Pods`——嵌套在节点里的 Pod 列表。快照中每个节点的 `Pods` 被初始化成非 nil 空列表，真正的 Pod 内容由 `GetNodes` 在响应阶段补进去。这个"快照不持有 Pod 聚合"的选择让节点快照保持小巧，也避免 Pod 变化时同时更新节点表。

### 拷贝前后的对象归属

| 对象 | 快照里 | 响应里 |
|---|---|---|
| `*Info_Pod` | 四张索引表共享同一指针 | `responsePod` 造新对象 |
| `*Info_Node` | 节点表与 Pod 的 `Node` 共享 | `responseNode` 造新对象，不带 `Pods` |
| `*Info_CPU` / `*Info_Memory` | leaf 消息共享 | 仍指向同一 leaf，只读 |
| `Info_Node.Pods` | 空但非 nil 的聚合占位 | `GetNodes` 填入响应专用拷贝 |
| `[]*Info_Pod` 分组切片 | 按 usage 升序、发布后只读 | 响应切片可再排序 |

这张表是理解整页的钥匙：**复制的是会被写的一层，不复制的是只读 leaf**。

<figure class="wiki-viz" data-viz="vald-respod-space-scale" data-kind="space-scale" data-title="剥离前后响应体里 node 部分占的体积比例随集群规模放大"></figure>

### nil-safe getter 让比较不必写防御代码

`Info_Memory` 的 `GetUsage` 在接收者为 nil 时返回零。`byMemoryUsage` 因此能直接写 `left.GetMemory().GetUsage()`，不必为每个没有 metrics 的 Pod 写 nil 检查。客户端侧的 `comparePodMemory`、`compareNodeMemory` 用同一个约定。若 nil 返回不是零而是别的哨兵值，排序比较就会破坏严格弱序，`slices.SortFunc` 的结果就不可信。拷贝边界与 getter 约定是配套的：前者保证写隔离，后者保证读路径简洁。

### 为什么 handler 还要再 CloneVT

`pkg/discoverer/k8s/handler/grpc/handler.go` 的 `Pods` / `Nodes` / `Services` 走 singleflight 合并后，`Do` 会返回一个 `shared` 标记。当同键请求共享了一次响应构造，handler 用 `CloneVT` 再复制一份交给等待者。service 层的 `responsePod` 保证响应内部不含共享快照指针，handler 层的 `CloneVT` 则保证多个 gRPC 调用之间不共享同一个消息对象——两层拷贝解决的是不同问题：前者隔离快照，后者隔离调用方。

### 拷贝粒度决定了 GC 压力

一次 node 作用域的 `GetNodes` 若有 200 个 Pod，就要造 200 个 `Info_Pod` 壳、200 个不带 `Pods` 的 `Info_Node` 壳，再乘上 handler 层 `CloneVT` 的一份深拷贝。这个数字在高频发现路径上很可观：网关每隔一个发现周期就重新拉一次全量拓扑，每次都完整重建这套响应对象。之所以还扛得住，是因为每个壳都很小——只装标量与指针，不含 kubeconfig 里的领域字段，那些字段早在 CRD 转换阶段就被丢弃了。leaf 继续共享则进一步把分配数压掉三分之一。**拷贝边界画在哪，直接决定了这套系统能不能撑住每秒数千次的发现请求**，这也是为什么响应拷贝必须用浅拷贝而不是图遍历式的深拷贝。

## 怎么实现的

### 第一步：responseNode 只保留五个字段

`responseNode` 先判 `n == nil` 返回 nil，然后构造新的 `Info_Node`，只填 `Name`、`InternalAddr`、`ExternalAddr`、`Cpu`、`Memory`，**不填 `Pods`**。两个 leaf 指针沿用原对象。这个函数是递归剥离的源头：节点拷贝天然不带子列表，无论它被嵌进多少 Pod，都不会把整棵 Pod 子树拖出来。

### 第二步：responsePod 替换节点链接

`responsePod` 同样先判 nil，再构造新的 `Info_Pod`，复制四个标量字段与两个 leaf 指针，`Node` 字段填 `responseNode(p.GetNode())`。它不复制 `Labels`、`Annotations` 这类领域字段——那些只存在于内部 Pod 结构，早在快照构建阶段就被丢弃。每个 Pod 一次对象分配、每个节点一次对象分配，换来的是零共享写。

### 第三步：GetPods 的每个出口都走拷贝

`GetPods` 有四个出口：node 作用域按 name 查、node 作用域全量查、全局按 name 查、全局全量查。四个出口里的每一条 append 都是 `responsePod(p)`，没有一条直接 append 共享指针。源码注释明确写着"responsePod 与下面的排序都绝不能碰共享快照"。这条纪律靠代码审查守住，门禁查不到——一旦有人图省事直接 append，数据竞争不会立刻暴露，而是在高 QPS 下偶发。

### 第四步：响应排序只碰新切片

node 作用域分支收集完拷贝后，若 `len(pods.Pods) > 1` 就 `slices.SortFunc(pods.Pods, byMemoryUsage)`。全局全量分支同理。排序改的是新造的 `Info_Pods.Pods` 切片里指针的顺序，共享分组切片本身不动。命名查询命中单个分组时直接返回、不排序，因为快照分组在构建阶段已经用同一个 `byMemoryUsage` 排过序。写路径排序与读路径排序必须用同一个比较函数，否则这层"直接返回"的 optimization 会静默产生乱序。

### 第五步：stripResponsePodNodes 只在 node 作用域调用

`stripResponsePodNodes` 遍历 `ps.GetPods()`，把每个 Pod 的 `Node` 置 nil。它只在 `GetNodes` 里调用：那些 Pod 已经嵌在 `rn.Pods` 里，再保留 `Pod.Node` 等于把同一个节点嵌两次。函数注释强调 `ps` 装的是 `GetPods` 返回的响应专用拷贝，所以这里的写完全落在响应内。若某个调用方误把共享快照传进来，这个 `p.Node = nil` 会把快照里所有 Pod 的节点链接抹掉——这是拷贝边界最脆弱的一处。

### 第六步：GetNodes 单节点路径

`GetNodes` 先 `Load` `nodeByName`，nil 返回 `ErrInvalidDiscoveryCache`。给了具体 node 时从 `nbn[req.GetNode()]` 取节点，找不到返回 `ErrNodeNotFound`；然后 `rn := responseNode(n)`，调 `d.GetPods(req)`，成功就 `stripResponsePodNodes(ps)` 并把 `rn.Pods = ps`，最后返回只含一个节点的 `Info_Nodes`。注意 `GetPods` 的错误在这里被吞掉：节点本身存在，只是没有匹配的 Pod，仍返回带空 Pod 列表的节点响应。这与直接调 `Pods` 时返回 NotFound 的语义不同。

### 第七步：GetNodes 全量路径与局部请求

没给具体 node 时，先造 `nodes` 容器，再造局部请求 `nreq := &payload.Discoverer_Request{Namespace: req.GetNamespace(), Name: req.GetName()}`，循环里只改 `nreq.Node`。为什么不直接改 `req`？调用方的对象可能被别的 goroutine 读，原地改会制造数据竞争——这与网关写路径"另造转发请求、绝不原地改调用方对象"是同一条纪律。每个节点若快照 `n.GetPods() != nil`，先给响应节点一个空的非 nil `Pods` 占位，再 `GetPods(nreq)`，成功则剥离后替换。最后按 `left.GetMemory().GetUsage()` 对节点响应排序。

### 第八步：GetServices 为什么不需要拷贝

`GetServices` 从 `svcsByName` 直接取或遍历，`append(svcs.Services, v)` 把共享指针原样塞进响应。它没有排序、没有拷贝、没有嵌套剥离，因为 `*Info_Service` 是 leaf，没有会被响应改写的可变字段。这条路径反衬出前两条路径的拷贝都是被具体需求逼出来的，不是无脑防御式编程。

### 第九步：错误分类与缓存未就绪

查不到节点、命名空间、Pod 名分别有 `ErrNodeNotFound`、`ErrNamespaceNotFound`、`ErrPodNameNotFound`，快照 nil 用 `ErrInvalidDiscoveryCache`。handler 的 `wrapDiscoverError` 把前三类映射成 gRPC `NotFound`，最后一类映射成 `Unavailable`。客户端对前者不重试、不计熔断，对后者重试并计入熔断。这个区分与拷贝边界一样属于发布契约的一部分：缓存没准备好是瞬时状态，对象不存在是确定答案。

<figure class="wiki-viz" data-viz="vald-respod-strip-machine" data-kind="step-machine" data-title="从快照指针到响应拷贝再到剥离嵌套的推进"></figure>

## 一次操作里数据怎么变

客户端请求 `node=node-a`、`namespace=vald`、`name=`（通配）。快照里 `node-a` 有 200 个 Pod，分属 3 个 namespace。

1. **拼键与合并**：handler 的 `singleflightKey` 拼出 `nodes/node-a/vald/`。若此刻另有客户端问同一组合，只跑一次 `GetNodes`，其余挂起等结果。

2. **节点收窄**：`GetNodes` 从 `nodeByName` 取到 `node-a`，`responseNode(n)` 造一个五字段拷贝，`Pods` 为空。此刻响应节点与快照节点是两个独立对象。

3. **Pod 收集**：`d.GetPods(req)` 走 node 作用域分支，遍历三个 namespace 分组，每个 Pod 经过 `responsePod` 造新壳：`Cpu`/`Memory` 沿用 leaf，`Node` 经 `responseNode` 另造一个不带 `Pods` 的节点拷贝。200 次对象分配，共享快照一个字段未改。

4. **响应排序**：`slices.SortFunc(pods.Pods, byMemoryUsage)` 对新切片按 memory usage 升序排列。共享分组切片仍是构建阶段排好的那份顺序，没有被重排。

5. **剥离嵌套**：`stripResponsePodNodes(ps)` 把 200 个新 Pod 的 `Node` 全置 nil。此刻响应结构是"一个节点 → 200 个 Pod"，每条 Pod 不再反向指回节点，序列化只需走一条路。

6. **定型与挂载**：`rn.Pods = ps`，返回 `Info_Nodes`。handler 发现 `shared` 为真时用 `CloneVT` 再复制一份给等待者。客户端拿到的是一份完全自包含、无环、体积与 Pod 数成正比的响应。

7. **反向对照**：若同一个请求走 `Pods` 而非 `Nodes`，没有 `stripResponsePodNodes` 这一步，每个 Pod 会带一个不带 `Pods` 的节点拷贝——仍有节点信息但体积更小。两条路径按调用方的需要提供不同形状，靠的正是同一套拷贝原语。

把这 7 步连起来看，真正发生变化的只有三样东西：**对象身份**（共享指针变成响应专用新对象）、**链接方向**（双向嵌套变成单向的"节点→Pod"）、**切片顺序**（在响应新切片上重排，共享分组不动）。快照在这整个过程中静止不变——两次 map 索引与三次指针读取就是它在读路径上承受的全部操作。这也解释了为什么 discoverer 不需要给查询加读锁：写只发生在每个 tick 的快照重建里，发布之后全是读，而响应侧的写都落在刚造出来的新对象上。把写隔离到"刚造的、没人共享的"对象，是把锁从热路径上拿掉的前提。

## 关键取舍

**浅拷贝 vs 深拷贝。** 深拷贝会把 leaf 也复制一遍，安全但昂贵；只拷会被写的一层，代价是必须守住"leaf 发布后只读"的纪律。在每秒数千次发现请求的热路径上，这个取舍直接决定 GC 压力。

**剥离 vs 保留双向链接。** 保留 `Pod.Node` 能让客户端少一次查询，但节点里嵌 Pod、Pod 里嵌节点会形成递归放大甚至环。vald 选择按调用形状决定：只查 Pod 时保留节点摘要，查节点时剥掉 Pod 的反向链接。

**排序前置 vs 读时排序。** 快照分组发布前排好序，命名查询直接返回；跨分组收集时才在响应切片上重排。这把排序成本从每次读挪到每个 tick 一次，代价是两处必须用同一个 `byMemoryUsage`。

**吞错 vs 透传。** `GetNodes` 吞掉 `GetPods` 的错误并给节点留空 Pod 列表，`Pods` 接口则直接报 NotFound。前者保证"节点存在"这个事实不被 Pod 缺失掩盖，后者给"查 Pod 却查不到"一个明确答案。

## 边界与常见误解

- **以为 `responsePod` 会深拷贝整个 Pod 图，其实它只造一个新壳**：`Cpu`/`Memory` leaf 仍然共享，安全的前提是 leaf 发布后没人写；`Node` 之所以另拷，是因为它会被剥离置 nil。
- **以为快照里的节点带着完整 Pod 列表，其实 `Info_Node.Pods` 只是个非 nil 空占位**：真正的 Pod 内容由 `GetNodes` 在响应阶段通过 `GetPods` 补进去。
- **以为 `stripResponsePodNodes` 会改共享快照，其实它只作用于 `GetPods` 返回的响应拷贝**：若传错对象，这行 `p.Node = nil` 会抹掉全局节点链接；这是拷贝边界最需要审查的一处。
- **以为 `GetNodes` 给具体节点时会透传 Pod 查不到的错误，其实它吞掉错误并返回空 Pod 列表**：节点存在这个事实比 Pod 缺失更重要。
- **以为命名查询也会再排一次序，其实它直接返回**：分组在快照构建阶段已按内存升序排好，读侧重复排是浪费。
- **以为 handler 的 `CloneVT` 与 service 的 `responsePod` 重复，其实两者隔离的对象不同**：前者隔离多个 gRPC 调用之间的响应对象，后者隔离共享快照与响应，缺一层都会在并发下出现写竞争。
- **以为 `GetServices` 也要走拷贝，其实它直接返回共享 `*Info_Service`**：服务是 leaf，没有会被响应改写的可变字段。

## 源码落点

响应拷贝与剥离在 `pkg/discoverer/k8s/service/discover.go` 的 `responsePod`、`responseNode`、`stripResponsePodNodes`；调用方在同文件的 `GetPods`、`GetNodes`、`GetServices`，共享排序键是 `byMemoryUsage`。消息字段在 `apis/grpc/v1/payload/payload.pb.go` 的 `Info_Pod`、`Info_Node`、`Info_Pods`、`Info_Memory`。gRPC 层的 singleflight 合并与 `CloneVT` 在 `pkg/discoverer/k8s/handler/grpc/handler.go` 的 `Pods`、`Nodes`、`Services`、`singleflightKey`、`wrapDiscoverError`。错误构造器在 `internal/errors/discoverer.go` 的 `ErrInvalidDiscoveryCache`、`ErrNodeNotFound`、`ErrNamespaceNotFound`、`ErrPodNameNotFound`。

## 参考

- [Vald 官方文档：Discoverer API](https://vald.vdaas.org/docs/api/)
- [Vald GitHub 源码仓库](https://github.com/vdaas/vald)
- [Go sync/atomic 指针发布语义](https://pkg.go.dev/sync/atomic#Pointer)

## 与主核 / AI 的关系

这一页讲的是"不可变共享数据 + 写时拷贝"的经典组合。对 AI 工程而言，它给出一个可复用模式：同一份数据被多请求共享时，把会被改写的一层单独拷出来，其余保持共享；同时按响应形状决定是否切断反向链接，避免序列化时的递归放大。这与主核在"索引状态可见性"和"副作用原子性"问题上是同构的——主核用目录版本与元数据发布不可变状态，vald 用 `atomic.Pointer` 加响应拷贝做到同样的事。差别在于主核的隔离靠事务与锁，vald 靠"发布后只读 + 需要时拷贝"的纪律，更轻，但更依赖代码审查守住那条边界。
