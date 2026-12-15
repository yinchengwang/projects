---
project: vald
feature: discoverer-singleflight
title: discoverer gRPC 与 singleflight 合并：同键并发只构造一次响应，shared 才深拷贝
page_type: feature
schema_version: 2
refs:
  - path: pkg/discoverer/k8s/handler/grpc/handler.go
    symbols: [Pods, Nodes, Services, singleflightKey, singleflightKeyForSvcs, wrapDiscoverError, pgroup, ngroup, sgroup, CloneVT]
  - path: internal/sync/singleflight/singleflight.go
    symbols: [Group, Do, DoChan, call, dups, shared, doCall, Forget]
  - path: internal/errors/discoverer.go
    symbols: [ErrInvalidDiscoveryCache, ErrNodeNotFound, ErrNamespaceNotFound, ErrPodNameNotFound, ErrSvcNameNotFound]
  - path: pkg/discoverer/k8s/service/discover.go
    symbols: [GetPods, GetNodes, GetServices, responsePod]
---

# discoverer gRPC 与 singleflight 合并：同键并发只构造一次响应，shared 才深拷贝

## 先讲个场景

一批网关同时向 discoverer 询问同一个问题：命名空间 `vald` 下应用名 `agent` 的 Pod 现在都在哪。K8s 集群里有上百个 agent 节点，每个网关每隔一个发现周期就刷新一次拓扑，请求几乎同时到达。如果每个请求都独立跑一遍 `GetPods`，同一个查询就会在几百毫秒内重复执行几十次：每次都要遍历索引分组、逐 Pod 造响应拷贝、按内存排序，最后 gRPC 再序列化一遍。这些工作产生的结果完全相同，却把 discoverer 的 CPU 与分配器按并发倍数浪费掉。

vald 的回答是在 gRPC handler 层挂一层 `singleflight.Group`：请求进来先按条件拼键，同键的并发请求只有第一个真正调用 service，其余挂在等待组上等同一份结果。更细的一点是，合并后的结果会被多个调用方共享，而 gRPC 序列化器会读它——为了让等待者拿到的对象互不影响，handler 在检测到 `shared` 为真时再 `CloneVT` 深拷贝一份。这一页就把"按什么键合并""合并怎么发生""什么时候拷贝""错误怎么分类"四件事串起来。

## 一句话职责

`Pods` / `Nodes` / `Services` 三个 gRPC 方法各自持有一个 `singleflight.Group`，用 `singleflightKey` 或 `singleflightKeyForSvcs` 把请求条件拼成键，同键请求经 `Do` 只执行一次 service 查询；返回的 `shared` 标记决定是否 `CloneVT` 深拷贝，错误经 `wrapDiscoverError` 分类成 NotFound / Unavailable / Internal。

## 机制是什么

### singleflight 解决的是重复工作而不是缓存

`singleflight.Group` 的注释写得很清楚：它是"零时间缓存"（zero time cache），只合并在途的调用，不保留已经结束的结果。一旦首个调用完成，它的 `call` 就会从 map 里删除，下一次同键请求会重新执行。这与带 TTL 的查询缓存有本质区别：后者会让第二个请求读到旧值，前者只让"同一瞬间问同一件事"的请求共用一次计算。服务发现场景正需要这种语义——拓扑每隔一个 tick 就重建，缓存旧快照比重复计算更有害。

### 键必须覆盖请求的所有查询维度

`singleflightKey(pref, req)` 用 `keyDelim = "/"` 把前缀、node、namespace、name 四段拼起来；`singleflightKeyForSvcs` 只拼前缀、namespace、name 三段，因为服务没有 node 维度。源码注释特别说明 `keyDelim` 必须选一个 Kubernetes 对象名不允许的字符——节点名、命名空间、对象名都可以含 `-`，所以不能用 `-` 做分隔符，否则两个不同请求可能拼出同一个键。三个 RPC 各有自己的 `pgroup`、`ngroup`、`sgroup`，不共用一把锁：Pod 与 Node 即使是同一组查询条件，也是不同的 service 调用，结果类型不同，强行共用会让键空间混乱。

### shared 标记决定要不要深拷贝

`Do` 返回 `(v, shared, err)`：首个调用者拿到 `shared = dups.Load() > 0`，也就是"在我执行期间有没有别人来搭车"；后来的等待者固定拿到 `shared = true`。handler 据此处理：`Pods` 与 `Nodes` 若 `!shared` 直接返回原结果，若 `shared` 则 `CloneVT` 复制一份返回；`Services` 无条件 `CloneVT`。原因在响应所有权：多个 gRPC 调用各自序列化自己的消息对象，若共享同一个指针，虽然序列化器只读，但 protobuf 消息内部有 `state`/`sizeCache` 等可变状态，并发访问并不安全。深拷贝把"合并计算"与"隔离调用方"分成两件事。

### 错误也要分类

`wrapDiscoverError` 用 `errors.IsAny` 匹配四类"对象不存在"错误，映射成 gRPC `NotFound`；快照未就绪的 `ErrInvalidDiscoveryCache` 映射成 `Unavailable`；其余落到 `Internal`。注释写得很明确：NotFound 不被客户端重试、不计入熔断，Unavailable 则像 Internal 一样被重试并计入熔断。这个区分直接决定客户端行为——"查不到"是确定答案，"缓存还没准备好"是可恢复的瞬时状态。

<figure class="wiki-viz" data-viz="vald-sf-merge-seq" data-kind="sequence-diagram" data-title="并发请求经 singleflight 合并的时序：同键只跑一次 service 查询"></figure>

## 数据结构长什么样

### Group 与 call：一个键对应一次在途调用

`Group[V]` 接口有三个方法：`Do`、`DoChan`、`Forget`。内部 `group[V]` 持有 `m map[string]*call[V]`、`mu sync.Mutex`、`eg errgroup.Group`。`call[V]` 装 `val V`、`err error`、`chans []chan<- Result[V]`、`wg sync.WaitGroup`、`dups atomic.Uint64`。`wg` 是等待组：后来的同键调用 `c.wg.Wait()` 阻塞直到首个调用完成；`dups` 记录有多少搭车者，决定首个调用者拿到的 `shared` 是否为真。

### Do 的命中与未命中两条路

`Do` 先加锁查 `g.m[key]`。命中时给 `c.dups.Add(1)`、解锁、`c.wg.Wait()`，然后检查是否有 panic 记录，最后返回 `c.val, true, c.err`。未命中时新建 `call`，`c.wg.Add(1)`，写入 map，解锁，调用 `doCall(ctx, c, key, fn)`，返回 `c.val, c.dups.Load() > 0, c.err`。`doCall` 的 defer 里 `c.wg.Done()` 并从 map 删除该键——删除发生在锁内、发 channel 之前，注释解释这是为了避免慢接收者阻塞其他 `Do`/`Forget`。

### 三个 RPC 与键的对应

| RPC | Group 字段 | 键构造器 | 键的段数 | 结果类型 | shared 时 |
|---|---|---|---|---|---|
| `Pods` | `pgroup` | `singleflightKey(podPrefix, req)` | 前缀 + node + namespace + name（4） | `*Info_Pods` | `CloneVT` |
| `Nodes` | `ngroup` | `singleflightKey(nodePrefix, req)` | 前缀 + node + namespace + name（4） | `*Info_Nodes` | `CloneVT` |
| `Services` | `sgroup` | `singleflightKeyForSvcs(svcPrefix, req)` | 前缀 + namespace + name（3） | `*Info_Services` | 无条件 `CloneVT` |
| 底层 service | 无 | `GetPods` / `GetNodes` / `GetServices` | 不拼键，按条件逐级收窄索引 | 同上 | 不适用 |

三个前缀常量是 `podPrefix = "pods"`、`nodePrefix = "nodes"`、`svcPrefix = "svcs"`，都在 handler.go 的同一组 const 里。

### DoChan 与 Result：异步等待的另一条路

`DoChan` 是 `Do` 的异步版本：命中时 `dups.Add(1)` 并把调用方的 channel 追加到 `c.chans`，返回 channel；未命中时新建 `call` 并用 `g.eg.Go` 异步跑 `doCall`。`doCall` 的 defer 在释放锁之后才逐个给 `c.chans` 发 `Result{Val, Err, Shared}`，注释明确解释了这个顺序——发 channel 是无缓冲的，慢接收者若持锁阻塞，会让其他 `Do` / `Forget` 全部卡住。discoverer handler 用的是阻塞式 `Do`，没有走 `DoChan`，但理解这条路径有助于看清 `shared` 的来源：`Result.Shared` 与 `Do` 的第二个返回值出自同一个 `c.dups.Load() > 0`。

### wait group 与 channel 两套唤醒机制并存

`Do` 的搭车者靠 `c.wg.Wait()` 唤醒，`DoChan` 的搭车者靠 channel 接收唤醒。`doCall` 的 defer 同时处理两者：先 `g.mu.Lock()`、`wg.Done()`、删 map、解锁，再给 channels 发结果。两套机制共用一个 `call` 对象，所以同一个键可以既有同步等待者又有异步等待者。panicError 的处理也分两路：有 channel 时用 `g.eg.Go` 重新 panic 并把当前 goroutine 留在崩溃转储里，没有 channel 时直接 panic。

### 结果包装与错误详情

每个方法的错误处理都带 `errdetails.RequestInfo`（`RequestId` 就是 singleflight 键，便于把一个键的重复请求关联起来）、`errdetails.ResourceInfo`（资源类型前缀加 RPC 名，资源名是 handler 的 name 与 ip）与 `info.Get()`。`errhandler.RecordSpanError` 把错误码记进 trace span，`log.Warnf` 打一条日志。`res == nil` 时单独映射成 NotFound——service 返回 nil 但无错误，意味着"确实没找到"，而不是"查询失败"。

这套错误包装在每个方法里重复了四遍（错误、nil 结果、CloneVT 后的 nil、成功），读起来冗长，但它换来两件事：一是 trace 里能用 singleflight 键把搭车的多个调用关联起来，二是客户端能从 gRPC 状态直接判断该不该重试。对发现服务来说，后者比代码简洁更重要——客户端的重试决策如果只能靠解析错误文案，滚动发布期间的行为会变得不可预测。

<figure class="wiki-viz" data-viz="vald-sf-key-matrix" data-kind="matrix-grid" data-title="Pods/Nodes/Services 三个 RPC 与 singleflight 键及 Group 的对应矩阵"></figure>

## 怎么实现的

### 第一步：New 初始化三个 Group

`New(opts...)` 先 `new(server)`，依次应用默认选项与传入选项，然后 `s.pgroup = singleflight.New[*payload.Info_Pods]()`、`s.ngroup = singleflight.New[*payload.Info_Nodes]()`、`s.sgroup = singleflight.New[*payload.Info_Services]()`。三个 Group 的泛型参数不同，因此即使键字符串相同也不会混用结果。这一步只建 map，不启动 goroutine；真正的并发协调靠 `Do` 里的 `wg`。

### 第二步：Pods 先开 trace 再拼键

`Pods(ctx, req)` 若 `trace.Enabled()` 就 `StartSpan(ctx, apiName+".Pods")`，`defer trace.End(span)`。然后 `key := singleflightKey(podPrefix, req)`，调 `s.pgroup.Do(ctx, key, func(context.Context) (*payload.Info_Pods, error) { return s.dsc.GetPods(req) })`。注意闭包忽略 `Do` 传进来的 context，直接用外层 `req`——service 的查询只依赖请求结构，不依赖 Do 的上下文取消。

### 第三步：处理错误分支

`Do` 返回 `err != nil` 时，`wrapDiscoverError` 先算出 `code`，再包成带详情的 gRPC 错误；`errhandler.RecordSpanError(span, code, err)` 记码；`log.Warnf("GetPods returned error: %v", err)`；返回 nil 与包装后的错误。这里有意的顺序是"先分类再包装"：同一个底层错误在不同 `req` 下会拼出不同的构造器参数，因此 `IsAny` 必须用当前 `req` 来构造比较目标。

### 第四步：处理 nil 结果

`err == nil` 但 `res == nil` 时，handler 用 `status.WrapWithNotFound` 包一条"pods not found"错误，带上同样的详情，记 `codes.NotFound`，打日志后返回。这一步保证 gRPC 调用方永远不会收到 `(nil, nil)`——要么有结果，要么有错误。`Nodes` 与 `Services` 有完全对称的分支。

### 第五步：shared 决定拷贝路径

`if !shared { return res, nil }`——首个调用者若没有搭车者，直接把 service 造的响应返回，省一次深拷贝。若有搭车者，`cp := res.CloneVT()`；`cp == nil` 时同样包 NotFound 错误并返回。这条 nil 检查不是形式主义：`CloneVT` 对 nil 接收者返回 nil，若不去检查就会把 `(nil, nil)` 漏给调用方。

### 第六步：Nodes 与 Services 的细微差别

`Nodes` 与 `Pods` 结构一致，只是 Group 与键前缀不同。`Services` 有两处不同：一是 `res, _, err := s.sgroup.Do(...)` 直接用下划线丢掉 `shared`，因为 `GetServices` 直接返回共享 `*Info_Service` leaf、没有响应专用拷贝，handler 必须无条件 `CloneVT` 才能隔离调用方；二是键构造器用 `singleflightKeyForSvcs`，不含 node。错误详情里的 API 名也从 `Pods` 换成 `Svcs`，日志文案却是 "Nodes not found"——这是源码里的一个小笔误，不影响功能，写页时按源码原样记录，不替它圆场。

### 第七步：Do 内部怎么合并

`group.Do` 的加锁查表在第一步完成。若已有 `call`，`dups.Add(1)` 后阻塞在 `c.wg.Wait()`；首个调用走 `doCall`，它在 defer 里先 `g.mu.Lock()`、`c.wg.Done()`、`delete(g.m, key)`、解锁，再给 `DoChan` 的等待 channel 发 `Result`。`Result` 里的 `Shared: c.dups.Load() > 0` 与 `Do` 的返回语义一致。换句话说，`shared` 不是"这个结果被缓存过"，而是"这次计算被多个调用者共享过"。

### 第八步：panic 与 Goexit 的处理

`doCall` 用双 defer 区分 panic 与 `runtime.Goexit`：若函数既没正常返回也没 recover，就记 `errGoexit`；panic 被 recover 后包成 `panicError`（带 `info.Get()` 的栈信息）。等待者拿到 `c.err` 时若发现是 `panicError` 就重新 panic，发现是 `errGoexit` 就 `runtime.Goexit()`。这让单个发现请求的异常不会静默变成"空结果"，而是以与原始调用相同的方式传播给所有搭车者。

### 第九步：Forget 与 ForgetUnshared

`Forget(key)` 直接加锁删 map 中的键，让下一次 `Do` 重新执行；`ForgetUnshared(key)` 只在 `dups.Load() == 0` 时删除，返回是否真的删掉。discoverer handler 没有调用这两个方法——发现结果没有"主动失效"的需求，每个 tick 的拓扑重建会自然产生新查询。它们存在的意义是给上层一个逃生口：若某个键的结果被外部状态改变影响，可以显式清除。

### 第十步：错误码到客户端行为的映射

`wrapDiscoverError` 的四个 NotFound 构造器分别对应 node、namespace、pod、svc 四种"对象不存在"，`ErrInvalidDiscoveryCache` 对应"缓存快照还没发布"。客户端对 NotFound 不重试、不计熔断，对 Unavailable 与 Internal 重试并计入熔断。把这两类错误拼在同一个 handler 里却走不同 gRPC 状态，是为了让客户端的重试策略有可靠依据——这正是发现服务在 K8s 滚动发布期间不会因为短暂缓存空窗而雪崩的原因。

<figure class="wiki-viz" data-viz="vald-sf-error-flow" data-kind="flow-chart" data-title="请求错误与缓存未就绪经 wrapDiscoverError 分叉成三种 gRPC 状态"></figure>

## 一次操作里数据怎么变

同一瞬间三个网关客户端发来完全相同的 `Discoverer_Request`：`node=node-a`、`namespace=vald`、`name=agent`。

1. **第一到达**：客户端甲的 `Pods` 先到，`singleflightKey` 拼出 `pods/node-a/vald/agent`。`pgroup.m` 里没有这个键，新建 `call`，`wg.Add(1)`，写入 map，进入 `doCall`。

2. **搭车**：客户端乙、丙几乎同时到达，拼出同一个键。`Do` 加锁发现已有 `call`，各做 `dups.Add(1)`（现在 `dups = 2`），解锁后阻塞在 `c.wg.Wait()`。两次 `GetPods` 调用被消掉。

3. **唯一一次查询**：`doCall` 执行闭包 `s.dsc.GetPods(req)`。service 按 node → namespace → name 逐级收窄索引，每个命中经 `responsePod` 造响应拷贝，最后得到四个 Pod 的 `*Info_Pods`。共享快照全程只读。

4. **收尾与唤醒**：`doCall` 的 defer 里 `wg.Done()` 唤醒两个等待者，同时从 map 删除键。甲的 `Do` 返回 `shared = (dups==2) > 0 = true`，乙丙各返回 `shared = true`。此刻 map 已空，后续再来的同键请求会重新执行。

5. **三次拷贝**：甲、乙、丙各自 `CloneVT` 得到独立的 `*Info_Pods`。虽然三份内容相同，但 protobuf 消息的 `state` / `sizeCache` 不再共享，三个 gRPC 调用可以并行序列化而互不干扰。

6. **若查询失败**：假设快照尚未发布，`GetPods` 返回 `ErrInvalidDiscoveryCache`。三个调用者都拿到同一个错误，`wrapDiscoverError` 映射成 `Unavailable`，客户端重试并计入熔断。若查不到 Pod 名，则映射成 `NotFound`，客户端放弃重试——同一个"失败"因原因不同走了两条路。

7. **若无人搭车**：只有一个请求时 `dups = 0`，`shared = false`，handler 直接返回 service 造的响应，不做 `CloneVT`。深拷贝的成本只在真正需要共享时才付。

整个过程里，`singleflight` 消掉的是重复计算，不是重复网络传输——三个客户端仍然各发一次 gRPC、各收一次响应；被合并的是 discoverer 内部的索引查询与响应构造。

把七步连起来看，变化只发生在三个位置：**键**（四个条件拼成一个字符串，决定谁和谁合并）、**等待组**（`dups` 与 `wg` 让搭车者共用一次计算）、**所有权**（`shared` 决定是否深拷贝）。service 层的查询逻辑一行都没变——singleflight 是包在 gRPC handler 外的一层薄壳，不侵入业务逻辑。这也是它容易被复用到的原因：任何"多个请求问同一件事"的入口都可以照这个形状加一层，只要结果是可共享的、且调用方能接受"只合并同时在途"的语义。

## 关键取舍

**合并计算 vs 缓存结果。** singleflight 只合并在途调用，键对应的 `call` 一旦结束就删除。好处是永远不返回旧拓扑，代价是错开到达的请求无法合并。服务发现的周期性刷新让请求天然对齐，正好落在这个机制的有效区间里。

**三 Group 分立 vs 一把锁。** 三个 RPC 各持一个 Group，键空间独立、锁竞争互不干扰。`Pods` 与 `Nodes` 即使条件相同也各跑一次 service——结果类型不同、查询语义不同，共用键没有意义。

**shared 才拷贝 vs 无条件拷贝。** `Pods`/`Nodes` 在无搭车者时省掉 `CloneVT`，`Services` 因直接返回共享 leaf 而必须无条件拷贝。这个差别不是疏漏，而是由 service 层是否已经做过响应专用拷贝决定的。

**NotFound 与 Unavailable 分家。** 前者让客户端停止重试，后者让客户端重试并计入熔断。把"缓存没准备好"误报成 NotFound 会让客户端在滚动发布期间 permanently 拿不到地址，反过来则会让客户端对不存在的对象无谓重试。

## 边界与常见误解

- **以为 singleflight 是带 TTL 的缓存，其实它是零时间缓存**：`call` 在 `doCall` 的 defer 里就从 map 删除，只合并同时在途的调用，第二次请求会重新执行。
- **以为三个 RPC 共用一个 Group，其实各有 `pgroup`、`ngroup`、`sgroup`**：结果泛型不同、键空间不同，共用会让 `Pods` 拿到 `Nodes` 的结果。
- **以为 `shared=true` 表示结果被缓存过，其实它只表示这次计算有搭车者**：首个调用者的 `shared = dups.Load() > 0`，后来者恒为 true。
- **以为 `Services` 也会先看 `shared` 再拷贝，其实它无条件 `CloneVT`**：`GetServices` 直接返回共享 leaf，没有 service 层的响应拷贝兜底。
- **以为分隔符可以用 `-`，其实源码特意选 `keyDelim = "/"`**：Kubernetes 对象名允许 `-`，用它做分隔符会让不同请求拼出相同键。
- **以为 panic 会被吞成空结果，其实 `doCall` 把 panic 包成 `panicError`，等待者会重新 panic**：错误以与原始调用相同的方式传播给所有搭车者。
- **以为 `NotFound` 与 `Unavailable` 只是文案不同，其实客户端行为完全相反**：前者不重试、不计熔断，后者重试并计入熔断，这决定了滚动发布期间客户端会不会雪崩。
- **以为 `res == nil` 会被当成成功返回，其实三个方法都单独把它包成 NotFound**：gRPC 调用方不会收到 `(nil, nil)`。

## 源码落点

gRPC 层在 `pkg/discoverer/k8s/handler/grpc/handler.go`：`server` 结构体的 `pgroup` / `ngroup` / `sgroup`，常量 `podPrefix` / `nodePrefix` / `svcPrefix` / `keyDelim`，方法 `Pods` / `Nodes` / `Services`，键构造器 `singleflightKey` / `singleflightKeyForSvcs`，错误映射 `wrapDiscoverError`，以及结果隔离用的 `CloneVT`。singleflight 实现在 `internal/sync/singleflight/singleflight.go` 的 `Group`、`Do`、`DoChan`、`call`、`doCall`、`Forget`。错误构造器在 `internal/errors/discoverer.go` 的 `ErrInvalidDiscoveryCache`、`ErrNodeNotFound`、`ErrNamespaceNotFound`、`ErrPodNameNotFound`、`ErrSvcNameNotFound`。被合并的 service 查询在 `pkg/discoverer/k8s/service/discover.go` 的 `GetPods`、`GetNodes`、`GetServices`。

## 参考

- [Vald 官方文档：Discoverer API](https://vald.vdaas.org/docs/api/)
- [Vald GitHub 源码仓库](https://github.com/vdaas/vald)
- [Go gRPC 错误处理规范](https://grpc.io/docs/guides/error/)

## 与主核 / AI 的关系

这一页讲的是"在途请求合并 + 结果所有权隔离"的组合。对 AI 工程而言，它是一个可直接复用的模式：多个并发请求问同一个昂贵问题时，只让一个真正执行，其余等同一份结果；但共享计算不等于共享对象，返回给独立调用方前还要按可变状态决定是否需要深拷贝。这与主核在"副作用原子性"上的取舍同构——一次昂贵的redo日志写入或索引构建只做一次，多个读事务看到一致快照，但各自持有的结果对象互不干扰。差别在于主核靠 WAL 与事务隔离，vald 靠 singleflight 的等待组加 `shared` 标记，粒度更轻，也更依赖 handler 层正确判断何时拷贝。
