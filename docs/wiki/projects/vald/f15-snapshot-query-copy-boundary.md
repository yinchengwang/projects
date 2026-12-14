---
project: vald
feature: snapshot-query-copy-boundary
title: 四张快照表的查询语义与拷贝边界：组合过滤走索引，响应只碰拷贝
page_type: feature
schema_version: 2
refs:
  - path: pkg/discoverer/k8s/service/discover.go
    symbols: [GetPods, GetNodes, GetServices, responsePod, responseNode, stripResponsePodNodes, byMemoryUsage]
  - path: internal/errors/discoverer.go
    symbols: [ErrInvalidDiscoveryCache, ErrNodeNotFound, ErrNamespaceNotFound, ErrPodNameNotFound, ErrSvcNameNotFound]
  - path: pkg/discoverer/k8s/handler/grpc/handler.go
    symbols: [wrapDiscoverError, singleflightKey]
  - path: apis/grpc/v1/payload/payload.pb.go
    symbols: [Info_Pod, Info_Node, Info_Pods, Info_Memory]
  - path: internal/client/v1/client/discoverer/discover.go
    symbols: [comparePodMemory, compareNodeMemory, discoverAddrs]
---

# 四张快照表的查询语义与拷贝边界：组合过滤走索引，响应只碰拷贝

## 先讲个场景

一个网关客户端想知道"node-a 上、vald 命名空间里、应用名叫 agent 的那些 Pod 现在在哪"。它发出一个 `Discoverer_Request`，同时带上 `node`、`namespace`、`name` 三个条件。discoverer 的快照里此刻躺着上千个 Pod、几十个节点，如果每次查询都把全部 Pod 扫一遍再逐个比对字段，高并发下这些全表扫会直接把 CPU 打满。vald 的回答是：三个条件的任意组合都对应一张已经建好的索引表——只看 `node` 走 `podsByNode`，只看 `namespace` 走 `podsByNamespace`，只看 `name` 走 `podsByName`，两个条件同时给定时按"先收窄、再收窄"的顺序串起来，不合并临时 map。

但这里藏着一个更微妙的问题。四张表共享同一批 `*payload.Info_Pod` 指针，节点快照又被所有 Pod 的 `Node` 字段和所有并发请求共享。查询要按内存重新排序、要把 Pod 里嵌套的 Node 详情剥掉，这些动作如果直接改在共享对象上，就会污染别的请求看到的数据，甚至制造数据竞争。vald 的做法是：**凡是会被改写的，一律先做响应专用拷贝**。这一页就把"按哪张表查"和"拷贝边界画在哪"两件事讲透。

## 一句话职责

`GetPods` 按 `node`、`namespace`、`name` 的组合命中 `podsByNode`、`podsByNamespace`、`podsByName` 中最窄的那张索引，不拼临时 map；`GetNodes` 从 `nodeByName` 取节点并调 `GetPods` 补 Pod 列表；`GetServices` 走 `svcsByName`；三条路径都通过 `responsePod` / `responseNode` 做响应专用浅拷贝，再对拷贝排序、剥离递归嵌套，共享快照全程只读。

## 机制是什么

### 组合过滤的四条收敛路径

`GetPods` 的判定顺序是固定的：`node` 先、`namespace` 次、`name` 最后。给 `node` 时先进 `podsByNode[node]` 拿到该节点的 per-namespace 分组；给 `namespace` 时，若已经因 `node` 拿到一份 `podsByNamespace`，就直接从这份里再按 namespace 索引，否则才 `Load` 全局的 `podsByNamespace`。两个条件都给定时，实际走的是"node 表的 namespace 子表"，不是两张表各查一次再求交集。这就是"先按 node 收窄、再按 namespace 收窄"的具体含义——用层级 map 的嵌套天然完成收窄，不需要合并临时 map。

`name` 字段的处理有个分叉：如果此时 `podsByName` 仍为 nil（说明前面给的 `node`/`namespace` 已经把范围收窄到某个 `map[name][]pod`），就在已收窄的分组里按 name 找；否则才 `Load` 全局 `podsByName`。命名查询命中后直接返回一个分组的拷贝，不再排序；没有 name 时则遍历所有分组、收集全部 Pod 拷贝，再按内存排序后返回。

### 快照共享对象，响应独占拷贝

`*payload.Info_Pod` 指针被四张表共享，也被所有并发请求共享。快照发布后任何写都是禁止的。但响应有两个 legitimate 的改写需求：一是按内存排序（要重排切片顺序），二是剥掉 Pod 里嵌套的 Node 详情（要把 `p.Node = nil`）。两者若落在共享对象上就会污染全局。`responsePod` 把 Pod 的标量字段和 leaf 消息（`Cpu`、`Memory`）复制出来，`Node` 字段换成 `responseNode` 的拷贝——后者丢掉递归的 `Pods` 列表，只保留名字、地址与资源 leaf。**leaf 消息共享、嵌套列表剥离**，这条边界让拷贝既便宜又安全。

<figure class="wiki-viz" data-viz="vald-query-struct-layout" data-kind="struct-layout" data-title="podsByNode / podsByNamespace / podsByName 三层 map 的布局"></figure>

### 错误也要分家

查不到节点、命名空间、Pod 名各有专门的构造器：`ErrNodeNotFound`、`ErrNamespaceNotFound`、`ErrPodNameNotFound`、`ErrSvcNameNotFound`；快照指针为 nil 时用 `ErrInvalidDiscoveryCache`。gRPC 层的 `wrapDiscoverError` 把前四类统一映射成 `NotFound`（客户端不重试），把 `ErrInvalidDiscoveryCache` 映射成 `Unavailable`（客户端重试并计入熔断），其余落到 `Internal`。这种分类不是形式主义：NotFound 意味着"这个对象确实不存在，重试也没用"，Unavailable 意味着"缓存还没准备好，过一会儿再问可能有"。

### gRPC 层的 singleflight 合并

`server.Pods` / `Nodes` / `Services` 用 `singleflightKey` 按前缀加 node、namespace、name 拼键，同键并发请求只跑一次 `GetPods` / `GetNodes` / `GetServices`。这层与快照的只读契约配合得很紧：既然响应构造只发生一次，那份响应里的所有拷贝都可以放心交给多个等待者——它们拿到的是同一份结果指针，但不会有第二个 goroutine 去改它。若没有这层合并，同样的拷贝工作会重复 N 次。

## 数据结构长什么样

### 四张表的索引层级

`podsByNode` 的键路径是 `node → namespace → name → []*Info_Pod`，四层索引；`podsByNamespace` 是 `namespace → name → []*Info_Pod`；`podsByName` 是 `name → []*Info_Pod`；`nodeByName` 是 `node → *Info_Node`；`svcsByName` 是 `name → *Info_Service`。前四张里装的是同一批 `*Info_Pod` 指针，第五张装服务。每张表的叶子切片都按内存用量升序排好，所以查询命中后不必再对快照排序。

`GetPods` 里的局部变量 `podsByNamespace` 与 `podsByName` 是"已选中的表"：它们先是 nil，随条件逐步填充。一旦 `podsByNamespace` 从 `podsByNode[node]` 取得，后面就不会再 `Load` 全局 `podsByNamespace`；一旦 `podsByName` 从 `podsByNamespace[namespace]` 取得，后面就不会再 `Load` 全局 `podsByName`。这两个 nil 判断是整条判定链的核心。

### Info_Pod 与 Info_Node 的字段边界

`Info_Pod` 带 `AppName`、`Name`、`Namespace`、`Ip`、`Cpu`、`Memory`、`Node`；`Info_Node` 带 `Name`、`InternalAddr`、`ExternalAddr`、`Cpu`、`Memory`、`Pods`。注意 `Info_Node.Pods` 是一个 `*Info_Pods`——嵌套在节点里的 Pod 列表。快照里的每个节点，`Pods` 被初始化成非 nil 空列表；真正的 Pod 内容由 `GetPods` 在响应阶段填进去。**快照不持有 Pod 聚合**：这让节点快照保持小巧，也避免 Pod 变化时同时更新节点表。

`Info_Memory` 的三个 getter 都是 nil-safe：`GetLimit()`、`GetRequest()`、`GetUsage()` 在接收者为 nil 时返回零。这正是 `byMemoryUsage`、`comparePodMemory`、`compareNodeMemory` 能直接用 `left.GetMemory().GetUsage()` 比较而不写 nil 检查的原因。否则一个没有 metrics 的 Pod 就会让排序比较 panic。

### 共享指针与拷贝的对应关系

| 对象 | 快照里 | 响应里 |
|---|---|---|
| `*Info_Pod` | 四张表共享同一指针 | `responsePod` 造新对象 |
| `*Info_Node` | `nodeByName` 与 Pod 的 `Node` 共享 | `responseNode` 造新对象 |
| `*Info_CPU` / `*Info_Memory` | leaf 消息共享 | 仍指向同一 leaf（只读） |
| `Info_Node.Pods` | 空但非 nil 的聚合占位 | `GetNodes` 填入响应专用拷贝 |
| `[]*Info_Pod` 分组切片 | 按 usage 升序、发布后只读 | 响应切片可再排序 |

### 条件组合与索引选择的对应

把三个条件的八种组合摊开看，索引选择其实只有四条路径。只给 `name` 时走最外层的 `podsByName`，一次 map 索引命中一个应用的全部 Pod；只给 `namespace` 时走 `podsByNamespace[ns]`；只给 `node` 时走 `podsByNode[node]`，拿到的是一个 per-namespace 子表；两个或三个条件同时给定时，前面已经拿到的那张表继续往下索引，绝不回到全局表重查。换句话说，`GetPods` 里的 `podsByNamespace` 与 `podsByName` 两个局部变量就是「当前所处层级」的记录：哪个已经非 nil，就在哪个里面继续收窄。

`*` 与空串在所有条件里都当作「不限定」处理，这个约定让客户端可以用同一个请求结构表达从「全集群」到「某个具体 Pod」的任意粒度。值得注意的是 `node` 条件永远是第一优先级：只要它出现，后续 namespace 与 name 的收窄都发生在 `podsByNode[node]` 这棵子树里。这不是随意的顺序，而是因为节点表是唯一按物理位置组织的索引，先按它收窄能最大幅度削减候选集。理解了这个层级关系，读 `GetPods` 里那些 nil 判断就不会觉得绕——它们本质上是在问「我当前已经站在哪一层」。

这张表是理解"拷贝边界"的钥匙：**复制的是会被写的一层，不复制的是只读的 leaf**。

### 为什么必须先拼 singleflight 键

在进 `GetPods` 之前，handler 先用 `singleflightKey(podPrefix, req)` 把 node、namespace、name 三个条件拼成一个字符串。这一步不只是为了去重：它把「哪些请求会共享同一份响应」提前定死。因为响应构造里包含 `responsePod` 的逐个拷贝与可能的排序，若两个完全相同的请求各跑一遍，这些工作就重复了。singleflight 让同键请求共用一次构造，而共享的前提正是那份响应构造完成后不再被改——又回到「发布后只读」的契约。键分隔符选 `/`（`keyDelim`），因为 Kubernetes 的对象名不允许含 `/`，不会出现两个不同请求拼出同一个键的碰撞。

### 局部请求避免改写调用方

`GetNodes` 在多节点遍历时造一个 `nreq := &payload.Discoverer_Request{Namespace: req.GetNamespace(), Name: req.GetName()}`，循环里只改 `nreq.Node`。为什么不直接改 `req`？因为 `req` 是调用方的对象，别的 goroutine 可能还在读——这与网关写路径"另造转发请求、绝不原地改调用方对象"是同一条纪律。`stripResponsePodNodes` 则只改 `GetPods` 返回的响应拷贝，把每个 Pod 的 `Node` 置 nil，避免 Pod 已经嵌在节点里时又把节点嵌回 Pod，形成双重嵌套甚至环。

<figure class="wiki-viz" data-viz="vald-query-copy-diff" data-kind="state-diff" data-title="共享快照与响应专用拷贝的差异对比"></figure>

## 怎么实现的

### 第一步：GetPods 先处理 node 条件

`GetPods` 一进来 `pods = new(payload.Info_Pods)`，然后判 `req.GetNode() != "" && req.GetNode() != "*"`。命中时 `pbn := *d.podsByNode.Load()`，若为 nil 返回 `ErrInvalidDiscoveryCache`；否则 `podsByNamespace, ok = pbn[req.GetNode()]`，找不到就返回 `ErrNodeNotFound(req.GetNode())`。这一步把查询范围从全集群收窄到一个节点的 per-namespace 分组。注意 `"*"` 被当作通配，与空串等价——这是客户端表达"所有节点"的约定。

### 第二步：namespace 条件在已收窄范围上叠加

接着判 `req.GetNamespace() != "" && req.GetNamespace() != "*"`。若 `podsByNamespace` 仍为 nil（上一步没有 node 条件），才 `Load` 全局 `podsByNamespace` 并校验 nil；然后从它里面 `podsByName, ok = podsByNamespace[req.GetNamespace()]`，找不到返回 `ErrNamespaceNotFound(req.GetNamespace())`。若上一步已经给出 `podsByNamespace`，这一步直接从它取 namespace 子表，**不再碰全局表**。两个条件同时给定时，走的是 `podsByNode[node][namespace]` 这条现成的层级路径，而不是分别查 node 表和 namespace 表再求交。

### 第三步：node + namespace 但无 name 的直出分支

若 `podsByName == nil && podsByNamespace != nil`，说明给了 node 但没给 namespace（或给了 namespace 但没给 name）。这时若 `name` 非空且非通配，遍历 `podsByNamespace` 的每个 per-name 分组：`group, ok := pbn[req.GetName()]`，`ok` 为假就 `continue`，命中则置 `found = true` 并把组内每个 Pod 的 `responsePod` 拷贝 append 进响应；整个遍历完 `found` 仍为假，返回 `ErrPodNameNotFound(req.GetName())`。若 `name` 为空或通配，则三层遍历 namespace → name → pod，全部 append 拷贝。最后若结果多于一条，`slices.SortFunc(pods.Pods, byMemoryUsage)` 对**响应切片**排序。源码注释特别说明：这里不把各 namespace 的分组合并进临时 map，而是直接拷贝出来，靠最终排序修正顺序——省掉一次 map 合并和它的分配。

### 第四步：其余分支落到 podsByName

若上面没命中，`podsByName` 仍为 nil，就 `Load` 全局 `podsByName` 并校验 nil。给了 name 就从 `podsByName[req.GetName()]` 取分组，`pods.Pods` 预分配到 `len(group)`，逐个 `responsePod` 后直接返回——因为快照分组本来就有序，命名查询无需再排。没给 name 则遍历所有 name 分组收集拷贝，最后按 `byMemoryUsage` 排序。这两条路径的差别只在"是否命中单个命名分组"：命中时顺序已由快照保证，未命中时需要把多个分组的拷贝重新排一次。

### 第五步：为什么分支里不再排序是安全的

命名查询直接返回、不调 `SortFunc`，依赖的是快照发布前的排序契约：`refreshSnapshots` 的三个 goroutine 已经对每个分组做过 `slices.SortFunc(p, byMemoryUsage)`。分组切片发布后只读，所以拷贝出来的顺序与快照一致。这是"排序成本前置到写路径"的又一个例子——读路径省下的排序次数在高频查询下很可观。若某天有人去掉快照排序，这里就会静默产生乱序结果，因此两处必须用同一个比较函数 `byMemoryUsage`，不能各写一套。

### 第六步：responsePod 的浅拷贝边界

`responsePod(p)` 先判 `p == nil`，返回新 `Info_Pod`：`AppName`、`Name`、`Namespace`、`Ip` 原样复制，`Cpu`、`Memory` 两个指针直接沿用（leaf 只读），`Node` 字段调 `responseNode(p.GetNode())`。它不复制 `Labels`、`Annotations` 这类领域字段——那些只存在于内部 `Pod` 结构，早已在快照构建阶段被丢弃。这层拷贝的开销是每个 Pod 一个对象分配，但避免了任何对共享图的写。高 QPS 下这是必要的代价：共享快照换来了零锁读路径，拷贝则换来了响应隔离。

### 第七步：responseNode 剥掉递归聚合

`responseNode(n)` 判 nil 后返回新 `Info_Node`，只带 `Name`、`InternalAddr`、`ExternalAddr`、`Cpu`、`Memory`，**不带 `Pods`**。快照里节点带着空 `Pods` 占位是为了让 `GetNodes` 能列出它，但把同一个节点嵌进每个 Pod 的 `Node` 字段再把它的 `Pods` 也带上，就会形成"节点→Pod→节点→Pod"的递归放大，响应体积随集群规模爆炸。源码注释还提到，早期的原地实现甚至让单节点 `GetNodes` 响应变成循环结构。`responseNode` 从源头切断这条递归链。

### 第八步：GetNodes 用局部请求逐节点补 Pod

`GetNodes` 先 `Load` `nodeByName`，nil 则 `ErrInvalidDiscoveryCache`。给了具体 node 时只取那一个，`rn := responseNode(n)`，再调 `d.GetPods(req)`，若成功就 `stripResponsePodNodes(ps)` 并 `rn.Pods = ps`，返回只含一个节点的 `Info_Nodes`。没给 node 时遍历所有节点：造局部请求 `nreq`，逐节点设 `nreq.Node = name`，`rn := responseNode(n)`，若快照节点的 `Pods` 非 nil 就给 `rn.Pods = new(payload.Info_Pods)` 占位，再 `GetPods(nreq)` 并把响应塞进去。最后按 `cmp.Compare(left.GetMemory().GetUsage(), right.GetMemory().GetUsage())` 对节点响应排序。**调用方传进来的 `req` 从头到尾没被改过**。

### 第九步：stripResponsePodNodes 防双重嵌套

`stripResponsePodNodes(ps)` 遍历 `ps.GetPods()`，把每个 Pod 的 `Node` 置 nil。它只在 node-scoped 响应里调用：那些 Pod 已经嵌在 `rn.Pods` 里，再保留 `Pod.Node` 就等于把同一个节点嵌了两次。函数注释强调 `ps` 里装的是来自 `GetPods` 的响应专用拷贝，所以这里的写完全落在响应内，不碰共享快照。这是"拷贝边界"最直观的一处——如果该用拷贝的地方用了共享指针，这个 `p.Node = nil` 就会把快照里所有 Pod 的节点链接抹掉。

### 第十步：GetServices 的直取路径

`GetServices` 最简单：`Load` `svcsByName`，nil 则 `ErrInvalidDiscoveryCache`；给了 name 且非通配就取 `sbn[req.GetName()]`，找不到返回 `ErrSvcNameNotFound`；否则遍历整个 map 收集服务，直接返回。它没有排序、没有拷贝、没有嵌套剥离——因为 `*Info_Service` 是 leaf，没有会被响应改写的可变字段。这条路径反衬出前面两条路径的拷贝都是被具体需求逼出来的，不是无脑防御。

### 第十一步：singleflight 与响应所有权

handler 层 `server.Pods` 用 `key := singleflightKey(podPrefix, req)`，`s.pgroup.Do(ctx, key, func(...) { return s.dsc.GetPods(req) })`。同一键的并发请求共享同一次 `GetPods` 调用和同一份返回值。`Nodes` 与 `Services` 各自有 `ngroup`、`sgroup`，`singleflightKeyForSvcs` 只拼 namespace 与 name（服务没有 node 维度）。`keyDelim = "/"` 特意选了 Kubernetes 名字里不允许的字符，避免不同请求拼出相同键。既然多个等待者拿到同一份响应指针，而响应构造完就不再改写，这层共享是安全的——它再次依赖"发布后只读"的契约。

### 第十二步：错误码到 gRPC 状态的映射

`wrapDiscoverError(req, msg, err, details...)` 用 `errors.IsAny` 匹配四个 NotFound 构造器，命中返回 `codes.NotFound` + `status.WrapWithNotFound`；`errors.Is(err, errors.ErrInvalidDiscoveryCache)` 返回 `codes.Unavailable` + `WrapWithUnavailable`；其余返回 `codes.Internal`。错误详情里带上 `RequestInfo`（`RequestId` 用 singleflight 键）和序列化后的请求，便于排查。注释写明：NotFound 不被客户端重试、也不计入熔断；Unavailable 会像 Internal 一样被重试并计入熔断。这解释了为什么"缓存未就绪"必须和"对象不存在"分家——前者是可恢复的瞬时状态，后者是确定的否定答案。

### 第十三步：客户端侧的二次排序与地址挑选

discoverer 客户端 `discoverNodes` 拿到 `Info_Nodes` 后用 `slices.SortFunc(nodes.Nodes, compareNodeMemory)` 再排一次；`discoverAddrs` 遍历节点，对每个节点的 `GetPods().GetPods()` 用 `slices.SortFunc(..., comparePodMemory)` 排好，然后按"第 i 个 Pod"跨节点轮转取地址——`for i := 0; i < maxPodLen; i++`。排序在这里有了第二个用途：让"每个节点的第 i 个 Pod"对应同一个热点排名，地址轮转因此不会总把最吃紧的节点排在前面。这正好呼应选题里"这个顺序是给运维看热点而不是给负载均衡用"的区分——快照排序保证组内有序，客户端排序决定跨节点合并后的次序。

<figure class="wiki-viz" data-viz="vald-query-flow" data-kind="flow-chart" data-title="node 与 namespace 同时给定时走哪张表的判定分叉"></figure>

## 一次操作里数据怎么变

客户端发来一个请求：`node=node-a`、`namespace=vald`、`name=agent`。快照此刻有 50 个节点、1000 个 Pod，`node-a` 上有 20 个 Pod 分属 3 个 namespace，`agent` 应用在该节点该命名空间下有 4 个 Pod。

1. **拼键与合并**：handler 的 `singleflightKey(podPrefix, req)` 拼出 `pods/node-a/vald/agent`。若此刻有另外两个客户端问同一个组合，`pgroup.Do` 让它们挂起等这一个结果，实际只跑一次 `GetPods`。

2. **node 收窄**：`GetPods` 判 `node` 非空非 `*`，`Load` `podsByNode`，取 `pbn["node-a"]` 得到 `podsByNamespace`（该节点的 per-namespace 分组，3 个键）。没有全表扫，只碰一个节点的子表。

3. **namespace 收窄**：判 `namespace` 非空非 `*`，因为 `podsByNamespace` 已经不是 nil，跳过全局 `Load`，直接从它取 `podsByName = podsByNamespace["vald"]`（该命名空间下的 per-name 分组）。两个条件的收窄在两次 map 索引里完成，没有临时 map。

4. **name 命中**：`podsByName` 已非 nil，判 `name` 非空非 `*`，从 `podsByName["agent"]` 取出 4 个 `*Info_Pod`，`pods.Pods` 预分配到容量 4，逐个 `responsePod`。每个 Pod 造一个新对象，`Cpu`/`Memory` 沿用 leaf 指针，`Node` 走 `responseNode` 造不带 `Pods` 的拷贝。

5. **跳过排序**：因为命中的是单个命名分组，源码直接 `return pods, nil`——分组在快照构建时已按 `byMemoryUsage` 升序排好，拷贝保持了顺序。客户端拿到的第一条就是这 4 个里内存 usage 最小的；若要看「最吃紧的」，得反过来读最后一条，或由客户端用 `comparePodMemory` 重排。这里体现的是一种把排序成本前置到写路径的设计：每个 tick 排一次，换来每次命名查询零排序。

6. **并发安全**：整个过程中，共享快照上的操作只有两次 `Load` 和三次 map 索引，全是读。所有写（造 `Info_Pod`、切 `Node`、填响应切片）都落在新对象上。另一个同时查询的 goroutine 拿到完全相同的快照指针，互不干扰。即便它正好也问 `pods/node-a/vald/agent`，singleflight 会让两者共用这一次构造，进一步减少重复分配。

7. **未命中的差异**：若 `agent` 这个 name 在该 namespace 下不存在，返回 `ErrPodNameNotFound("agent")`，`wrapDiscoverError` 映射成 gRPC `NotFound`，客户端不重试；若是快照指针为 nil（异常），则是 `Unavailable`，客户端会重试。同一个「查不到」因原因不同走了两条完全不同的路——一个是确定的否定答案，一个是可恢复的瞬时状态。

## 关键取舍

**用多级 map 换掉全表扫。** 四张表把同一批指针按不同维度索引，查询按条件逐级收窄。代价是构建快照时要填四份索引、watch 阶段要多维护几张表，但读侧的每次查询都只碰相关分组。在"读远多于写"的服务发现场景，这个交换非常划算。

**不合并临时 map。** node + namespace 同时给定时直接走 `podsByNode[node][namespace]`，而不是把两个条件的查询各做一遍再求交。源码注释明确这是为了避免 throwaway per-request map，省掉一次合并分配与它的 GC 压力。

**只拷贝会改的那一层。** `responsePod` / `responseNode` 是浅拷贝，leaf 消息继续共享。全深拷贝会让每次响应分配成倍增长；只隔离会被写的一层，既安全又便宜。代价是必须严格维护"leaf 发布后只读"的纪律，不能有任何人图省事去改 `GetMemory().Usage`。

**排序前置到写路径。** 快照发布前排序，命名查询直接返回。读侧只在"跨多个分组收集"时才重排。这把排序成本从每次读挪到每个 tick 一次，代价是排序逻辑必须在两处用同一个 `byMemoryUsage`。

**错误语义分家。** NotFound 与 Unavailable 的区分让客户端的重试策略有依据。把"缓存没准备好"错误地报成 NotFound 会让客户端放弃重试，把"对象不存在"报成 Unavailable 会让客户端无谓重试并计入熔断。

## 边界与常见误解

- **以为 node + namespace 会各查一张表再求交，其实走的是 `podsByNode[node][namespace]` 这条现成层级路径**：两个条件的收窄就是两次 map 索引，源码明确不造临时 map。
- **以为 `responsePod` 会深拷贝整个 Pod 图，其实它只造一个新壳，`Cpu`/`Memory` leaf 仍然共享**：安全的前提是 leaf 发布后没人写；`Node` 之所以另拷，是因为它会被 `stripResponsePodNodes` 置 nil。
- **以为快照里的节点带着完整 Pod 列表，其实 `Info_Node.Pods` 只是个非 nil 空占位**：真正的 Pod 内容由 `GetNodes` 在响应阶段通过 `GetPods` 补进去，快照本身不持有 Pod 聚合。
- **以为命名查询也会再排一次序，其实它直接返回**：分组在快照构建阶段已按内存升序排好，读侧重复排是浪费；只有跨多个分组收集时才有 `SortFunc`。
- **以为 `GetNodes` 会直接改调用方的 `req` 来逐节点查询，其实它造了局部 `nreq`**：调用方的对象可能被别的 goroutine 读，原地改会制造数据竞争。
- **以为 `NotFound` 和 `Unavailable` 只是文案不同，其实客户端行为完全相反**：前者不重试、不计熔断，后者重试并计入熔断，这是可恢复瞬时状态与确定否定答案的区别。
- **以为 `GetServices` 也要走拷贝，其实它直接返回共享 `*Info_Service`**：服务是 leaf，没有会被响应改写的可变字段，这条路反衬出拷贝都是被需求逼出来的。

## 源码落点

查询分叉在 `pkg/discoverer/k8s/service/discover.go` 的 `GetPods`、`GetNodes`、`GetServices`；拷贝边界在同文件的 `responsePod`、`responseNode`、`stripResponsePodNodes`；共享排序键在同文件的 `byMemoryUsage`。错误构造器在 `internal/errors/discoverer.go` 的 `ErrInvalidDiscoveryCache`、`ErrNodeNotFound`、`ErrNamespaceNotFound`、`ErrPodNameNotFound`、`ErrSvcNameNotFound`。gRPC 合并与错误映射在 `pkg/discoverer/k8s/handler/grpc/handler.go` 的 `singleflightKey`、`wrapDiscoverError`。消息字段在 `apis/grpc/v1/payload/payload.pb.go` 的 `Info_Pod`、`Info_Node`、`Info_Pods`、`Info_Memory`。客户端二次排序在 `internal/client/v1/client/discoverer/discover.go` 的 `comparePodMemory`、`compareNodeMemory`、`discoverAddrs`。

## 参考

- [Vald 官方文档：Discoverer API](https://vald.vdaas.org/docs/api/)
- [Vald GitHub 源码仓库](https://github.com/vdaas/vald)
- [Go sync/atomic 指针发布语义](https://pkg.go.dev/sync/atomic#Pointer)

## 与主核 / AI 的关系

这一页讲的是"多维度只读索引 + 写时拷贝"的经典组合。对 AI 工程而言，它给出一个可复用的模式：同一份不可变数据按不同查询维度建多张索引，读请求按条件逐级收窄到最窄的那张表；所有会被响应改写的动作（重排、剥离嵌套）都先做一层浅拷贝，只隔离会变的那一层。这与主核在"索引状态可见性"和"副作用原子性"问题上是同构的——主核用目录版本与元数据发布不可变索引状态，读事务看到一致快照；vald 用 `atomic.Pointer` + 响应拷贝做到同样的事，只是粒度更细、代价更低。差别在于主核的隔离靠事务与锁，vald 靠"发布后只读 + 需要时拷贝"的纪律——后者更轻，但也更依赖代码审查守住那条边界。
