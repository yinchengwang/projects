---
project: vald
feature: ingress-filter-vectorization
title: "Ingress 过滤器与向量改写：过滤目标从哪来，哪个调用真的改写向量"
page_type: feature
schema_version: 2
refs:
  - path: pkg/gateway/filter/handler/grpc/handler.go
    symbols: [server, filterAddrs, filterSearchVector, filterSearchDistances, hostPort, vectorizerAddr, SearchObject, Search]
  - path: internal/client/v1/client/filter/ingress/client.go
    symbols: [New, Target, Release, GenVector, FilterVector, specificAddrClient, multipleAddrsClient]
  - path: internal/client/v1/client/filter/ingress/option.go
    symbols: [WithAddrs, WithClient, WithIdleTimeout]
  - path: internal/client/v1/client/filter/egress/client.go
    symbols: [FilterDistance, FilterVector, specificAddrClient, multipleAddrsClient]
  - path: internal/client/v1/client/filter/internal/dyntarget/pool.go
    symbols: [New, Acquire, Release, Pool]
  - path: internal/client/v1/client/filter/ingress/client_test.go
    symbols: [Test_multipleAddrsClient_FilterVector_Chain]
---

# Ingress 过滤器与向量改写

## 先讲个场景

业务侧已经有一条查询向量，想在送入检索之前统一做单位化或投影。调用方把对象交给 filter 网关，由它找对目标、调用改写接口，再把新的向量交给负载均衡网关。这里真正要分清的是三个动作：**从对象生成向量**、**把已有的向量改写**、**对返回的距离做改写**。对象入口可以调用向量化服务，但普通 `Search` 不会自动去理解一个对象。接入层要决定的是把调用接到谁、传哪种消息，以及失败后本次请求是否继续。

本页把 `pkg/gateway/filter/handler/grpc` 的几条路径并排看。配置型和请求内目标会合成地址集合；地址不构成一个投票组，多个过滤目标的向量改写是顺序链，第二个收到第一个的返回。按清单中“先向量化，再转发”的单句描述容易错过的正是这些接口差别。错误、反向引用和配置保留都按当前实现描述。

<figure class="wiki-viz" data-viz="vald-f67-rewrite-flow" data-kind="flow-chart" data-title="入口与出口在代码里怎么分工，Target、执行、下游各挡哪类错误"></figure>

## 一句话职责

`ingress.Client.Target` 准备并持有请求所需连接，返回可以按地址发送消息的 `FilterClient`；`Search` 经 `filterSearchVector` 调用 `FilterVector` 取得新向量，再赋给请求并交给下游 LB，最后按需经过 egress。入口可以调用向量化，但不能把每次过滤都等同于调用向量化器。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f67-rewrite-sequence" data-kind="sequence-diagram" data-title="Search 的同步调用：filter 先取得 ingress、改写向量，再转交 lb"></figure>

`server.Search` 先建立带方法名的上下文，然后调用 `filterSearchVector`。后者先读取 `req.GetConfig().GetIngressFilters().GetTargets()`，并以 `s.SearchFilters` 为服务级配置。`filterAddrs` 的容量按两个来源的长度和分配，依次复制配置地址，再把 `hostPort(target.GetHost(), target.GetPort())` 加在后面。得到的是供 `Acquire` 使用的新地址切片，不写回过滤配置。两个来源都为空时，辅助函数返回原始请求指针，空地址切片和 nil 错误，既不连接也不发 `FilterVector`。

有目标时，handler 先调用 `s.ingress.Target(ctx, addrs...)`，随后 `c.FilterVector(ctx, &payload.Object_Vector{Vector: req.GetVector()})`。`Object_Vector` 这里只用 `Vector` 承载值，并没有传入整个查询结构。成功后，辅助函数在 `req == nil` 时 `new(payload.Search_Request)`，然后写 `req.Vector = vec.GetVector()`。正常 `Search` 入口已经在前面读取了 `req.GetConfig()`，所以不能仅凭辅助函数的新建分支推出 `Search(nil)` 可用。普通非空请求返回的是同一个请求对象，其他字段没有在这一行被复制或恢复。

拿到结果后 `Search` 调 `s.gateway.Search(ctx, req)`，网关返回后才调 `filterSearchDistances`。后者处理 `Search_Response.Results`，而入口处理的是请求中的 `Vector`；它们是两方向的分工，不能把 egress 的返回位置画成生成查询向量的位置。

## 数据结构长什么样

`server` 持有一个入口客户端、一个出口客户端和一个 `gateway`，它们分属不同接口。地址配置在两个地方保存：服务结构中的 `SearchFilters`、`InsertFilters`、`UpdateFilters`、`UpsertFilters`、`DistanceFilters` 等，以及调用方每次提供的 `Search_Config` 里的目标组。服务还有 `defaultFilters`、`ObjectFilters` 等字段，但字段存在不等于所有 RPC 无条件使用它；每个方法需要自己读取对应的那一组。

向量请求与非对象请求依赖同一套 `Filter_Target` 结构。`filterAddrs` 检查目标并生成 `host + ":" + port`，它会保留调用中输入的主机拼写；不能把向量化地址的缺省规则移植到所有滤镜。返回值既有地址列表，也有地址所选中的客户端，两者位置不同：列表放在本次调用的临时变量里，连接客户端放在服务持有的 `ingress` 或 `egress` 上。

底层 `c` 保存共享 gRPC 客户端、配置地址、空闲时长与动态目标池。`Target` 使用的 `specificAddrClient` 只有一个地址和底层客户端；`multipleAddrsClient` 保存一份地址切片拷贝和底层客户端。两种包装对象不各持一个新建物理连接。它们的地址数组属于这次调用的地址选择，连接池和回调运行后的引用仍由动态目标对象维护。

请求和响应在不同 RPC 上各有自己的外壳。搜索入口读写 `Search_Request` 的 `Vector` 与 `Config`；搜索响应是 `Search_Response`，其中 `Results` 每项是 `Object_Distance`，拥有身份和距离等字段。向量化对象入口读取 `Search_ObjectRequest` 的 `Object` 与 `Vectorizer`，再构建 `Search_Request`。插入一类入口把向量及 ID 放到对象或向量消息中，写回的是 `Object_Location`；不应把这些响应当成同一份结果表，也不能靠一个局部字段名为空就推断整层没有身份。

配置选项填充同样的 `client` 结构而不另设一套连接表示。`WithClient` 仅在参数非空时替换底层客户端；`WithIdleTimeout` 用解析出的正时长更新空闲窗口，非法或非正值不会覆盖原来的值。工厂在未提供客户端时，以 `c.addrs` 创建 `grpc.New`，动态目标池由客户端对象和配置地址一起构建。因此注入客户端和配置地址两条构造路线最终都能提供 `Target`；包装客户端内的地址子切片只在借用时创建，不与客户端常驻配置表混为一物。

错误数据与实际结果一起流出。`status.WrapWithUnavailable` 或 `status.WrapWithInternal` 包装的是返回给上层调用的错误，错误详情中的 `RequestInfo` 可以附请求标识和序列化请求体，`ResourceInfo` 可定位服务名与资源类型。它们是诊断附载，不是原 `Search_Response` 中的结果字段，也不是备份存储或索引流中的状态数据。
<figure class="wiki-viz" data-viz="vald-f67-interface-matrix" data-kind="matrix-grid" data-title="Ingress 的方法前缀与地址策略：Object 入口、FilterVector 批量形态和搜索主链分开"></figure>

## 怎么实现的

### 查询入口：地址合并、远端改写和返回

`SearchFilters` 和请求里的 `IngressFilters.Targets` 组合后通过 `Target` 取得 `c`。执行之后，handler 用延时语句归还 ingress；即使前半段返回 err，只要 `addrs` 非空也进入该 defer。`filterSearchVector` 的注释把释放义务写在调用者一侧，因此它返回值改变后不能只检查 error 再决定释放。检索网关若持有 req，也在返回后才走下一阶段，defer 押在这个同步 RPC 的末尾，而不是执行完过滤立即归还。引用主要保护长住的进行中用途，不会阻止正在运行的其他 RPC 正常读取它已经拿到的输入。

入口辅助函数通过不同的错误包装暴露阶段。`Target` 失败用 `status.WrapWithUnavailable`，详情有 `RequestInfo`、针对 `filterTargetsField` 的 `BadRequestFieldViolation` 和服务器 `resourceInfo`；记录 span 后返回。`FilterVector` 失败用 `status.WrapWithInternal`，也附请求信息和资源信息。正常 LB 失败由 `Search` 记录错误后返回，不会把搜索失败改成过滤失败再试另一个地址。`filterTargetsField` 是服务器定义的字符串值，用来标记目标定位或改写调用相关的字段详情。

### 两种客户端形态：不是广播，也不是简单的备用调用

`specificAddrClient` 的方法经 `s.c.Do(ctx, s.addr, ...)` 绑定地址。`GenVector` 把内部的 `Object_Blob` 交给远端，`FilterVector` 则把 `Object_Vector` 交给远端，二者使用的入参不同。结果由调用返回，底层 `Do` 的 `any` 值不是这里填充结果的通道。这样 handler 可以拿同一个客户端接口做两种动作，不必另找连接。

`multipleAddrsClient.GenVector` 向 `m.c.Do` 传的是 `m.addrs[0]`，不是每个地址都跑一次。该多地址类型中的 `FilterVector` 则从 `m.addrs` 第一项开始，逐站调用 `Do`；成功时读取返回结果、更新本地 `in = r`，下一轮把上一轮结果作为输入。源码注释明确说明不用 `OrderedRange` 是因为它吞掉逐地址错误，可能静默跳过失败的过滤器或返回空结果。所以这条链既改变向量，也让前一站的处理成为后一站的输入依据；在不同地址上顺序处理不同于同一地址多发几条 RPC。新切片是对地址列表的拷贝，不是对入参向量或返回对象的深拷贝。

普通地址客户端 `c` 的 `FilterVector` 和 `GenVector` 走 `grpc.RoundRobin`，回调从传入的连接创建 `FilterClient`。`c.GRPCClient()` 的装配可以让 handler 直接共享这一层；`Target` 返回的是带地址选择的客户端，并非另外新建一条与配置地址无关的物理连接。上面几个入口共用一个客户端对象，调用地址与用途由方法决定。

### 对象入口：向量化后创建下游消息

`SearchObject` 的 `req` 是 `payload.Search_ObjectRequest`，先 `s.vectorizerAddr(req.GetVectorizer())`。返回地址为空时在当前实现返回 InvalidArgument；拿到 `ingress.Target` 后置 `Release`，调用 `c.GenVector` 的输入是 `{Object: req.GetObject()}`。得到 `vec` 后新构造 `payload.Search_Request{Vector: vec.GetVector(), Config: req.GetConfig()}` 再调用 `s.Search`。新的 Search 请求还会重新查 `Config.IngressFilters`；所以对象向量化之后，如果配置恰有入口向量改写，仍可再进改写路径，这并不说明向量化结果一定免于处理。

`InsertObject` 同样先做对象到向量，然后构造 `payload.Insert_Request`：输入的向量对象里 `Vector` 来自向量化结果，`Id` 来自对象 `req.GetObject().GetId()`，`Config` 来自原请求。该路径将 `GenVector` 的错误包装成 Internal。`SearchObject` 的结果交给 `Search`，`InsertObject` 的结果交给 `Insert`，两者都按 handler 当前代码直接调用，不共用一套“按字段自动选方法”的分派。`UpdateObject`、`UpsertObject` 也各自经 `Target`、`GenVector` 与 `Release`。要区分当前返回码时，读对应方法自己的 `status.WrapWith*`，而不是把 `filterSearchVector` 的包装推广到所有入口。

### Update/Upsert 的普通入口保留业务字段

`Insert` 和 `Upsert` 也支持对已有向量调用 `FilterVector`，不是只有查询能改写。两者先从请求配置的 `Filters.Targets` 与服务级配置列表拼接地址，没有目标就转交 gateway。取得返回 `vec` 后，若 `vec.GetId()` 为空，会把请求中原有的 ID 写进返回对象；随后才 `req.Vector = vec`。搜索的辅助函数只赋 `Vector` 字段，这两种保障对象元数据的逻辑是不同的代码路径。把搜索的空白 ID 行为、插入后才补 ID 的规则混在同一张断言表里，会出错。

`Insert` 在配置过滤前还可进入严格存在性检查：若 `SkipStrictExistCheck` 为假，检查错误的 NotFound 表示可插入，其余错误不能静默绕过；不存在则随后把该开关设为 true，才继续向 gateway 写。这个前置检查不是对 `FilterVector` 输出向量的质量校验。`Update` 与 `Upsert` 同样先检查原始传入向量长度是否低于 `MinimumVectorDimensionSize`。过滤函数自身返回的结果没有在 `filterSearchVector` 中执行业务维度检查，因此“已过滤”不等于“一定满足下游维度”。

### 过滤后的错误、响应与资源

`filterSearchDistances` 与入口同样从配置加请求目标，取得 `egress.Target`，成功就立即安排 `defer s.egress.Release(ctx, addrs...)`。它随后循环结果，每条调用 `c.FilterDistance(ctx, dist)`，成功后写 `res.Results[i] = d`。如果中途中途失败，前面的槽已改、后面的仍为原值；返回错误，不承诺事务化回滚，也不会把前面的值重算回原始距离。egress 的多地址客户端使用顺序 `Do`，每站输出成为下一站输入，这与 ingress 的向量链相似，但消费的是距离数据。

egress 另有 `FilterVector`，`GetObject` 获得向量后也可以调用它。这些路径和方法名要分开：不能因 egress client 存在 `FilterVector` 就把 `filterSearchDistances` 的 `FilterDistance` 写成调用 `FilterVector`。同样，`StreamSearch`、`MultiSearch` 等已实现的组合通常复用这些单条处理入口；批量模式有自己的并发与错误汇总，不保证与单项的返回码形式一致。这里仅以当前同步 Search 主链说明 ingress 改写。

### 单独过滤目标的测试入口

入口客户端自己的测试还直接构造 `multipleAddrsClient`，以假服务验证向量改写结果，不经过整个 filter handler。`Test_multipleAddrsClient_FilterVector_Chain` 覆盖逐步改写、失败时不返回半截值，以及只配置一个地址时的结果。它辅证链式处理与返回赋值，不能代替完整 handler 或真实远端的验收。读测试时仍要看用的输入和目标函数，不能由单测名称推出所有对象入口都有相同的重试协议。

## 一次操作里数据怎么变

合并地址确定发送计划，改写向量处理数据，注销使用归还持有。
<figure class="wiki-viz" data-viz="vald-f67-request-diff" data-kind="state-diff" data-title="Search 的改写状态：请求向量换值，地址列表另存，配置和引用各管各的"></figure>

假设服务配置一个归一化地址，请求又带一个投影地址，LB 返回两条结果。调用开始时，`req.Vector` 是查询向量，两个地址还没被本次 `Target` 引用。`filterAddrs` 先建新切片、拼接两个地址；`Acquire` 成功之后，`Target` 根据数量选择客户端。`FilterVector` 的处理次序沿地址列表，第一站返回的值不立即出现在调用方 `req` 上，要等 `multipleAddrsClient` 一次调用返回；第二站收到的是传递的 `in`。整个调用结束后，辅助函数才把 `vec.GetVector()` 写到 `req.Vector`，再进入 gateway。

在成功路径上，请求目标与 `Config` 留在这份请求对象里。向量结果是一个 `[]float32`，替换的是原 `Vector` 的值，而非往查询字符串上追加对象标签。若第二个过滤站失败，客户端返回空结果与错误，handler 不会把第一站结果写入 `req`，也不会自动跳回第一站或选备选。已成功借出的目标靠 handler 的延时语句归还。若辅助函数入参是 nil 而其内部成功新建了请求，返回的请求根本没有原配置；这与普通现有请求修改共享对象的行为不同。

LB 成功后得到的 `res` 含有 `Results`。egress 按索引逐项取旧值，执行 `FilterDistance`，用返回的 `d` 写同一个槽位。后面的成功项继续替换，调用方最终看到混合状态只有在处理报错或未走该阶段时才可能出现；每项返回都有替代该位置的资格，却没有任何代码在这里重新计算排名的相对大小。一个对调结果可能来自下游算法规则，不能从字段名假定改写了距离还维持原来的大小序。

资源状态也在变化。成功获得一组目标后，参考计数支撑正在进行的调用；方法返回时归还的是本次的一次使用。egress 的延时归还也在这个阶段结束，而不是等待客户端进程退出。任意 RPC 已失败时，应依据 handler 中是否已经安排归还判断本次引用是否释放，不把一次失败视为必然没有取得资源。

## 关键取舍

- **对象入口与已有向量的入口分开。** 建模服务只需要接 `Object_Blob`，下游改写服务接 `Object_Vector`，类型的边界让对象解码不必穿过所有 filter。缺点是客户端要选对方法，且向量化后仍可能再次经过已有向量滤镜。
- **请求级目标叠加配置目标。** 配置可给默认滤镜，单个请求还可补目标，不必复写配置。代码将合成结果用于本次 Acquire，同时保留原始请求字段；没有反推或重归一化 address 的机制。
- **多目标串行链以错误显式失败。** 后一站消费前一站结果，因此顺序决定输出，客户端在失败时返回 error。代价是会增加依赖前站的耗时；不能把每个成功调用画成一次投票或 canary。空目标跳过属于配置语义，不是失败备用。
- **目标引用与网络动作拆开。** `Target` 可以拿可发送对象，真正 `Do` 才到远端。引用让异步断连能推迟，却不替代逐条 RPC 的错误处理；这些取舍是客户端显式提出的协议。

## 边界与常见误解

- **Ingress 不只处理对象。** `Search`、`LinearSearch`、`Insert`、`Update`、`Upsert` 都有已有向量经 `FilterVector` 的路径；`SearchObject` 等才先调 `GenVector`。把向量的来源推成“必然来自模型”与源码不符。
- **多个过滤目标不是广播取首个结果。** `multipleAddrsClient.FilterVector` 按列表运行 `m.c.Do`，成功时 `in = r`。而 `GenVector` 的多地址分支源码只对 `m.addrs[0]` 调 `Do`，不能把两个方法的地址覆盖范围互换。
- **`Target` 成功不代表网络调用成功。** `Target` 返回 error 的 handler 路径用 Unavailable；之后实际 `FilterVector`/`GenVector` 的错误由各自调用点包装。底层错误码可能有不同语义，不能把 handler 的 Internal 当远端返回的原始码。
- **配置错误不会因空目标而自动跳过。** 只有 `len(targets) == 0 && len(...Filters) == 0` 的明示条件才跳过。普通搜索必须能够读 `req.GetConfig()`，Filter 辅助函数对 nil 的新建分支不是对空查询对象的公开保证。
- **保留配置不等于保护整个对象不受修改。** `req.Vector` 被赋新值，同一个指针的其他字段随共享可能被看到；`req == nil` 新建的请求又不能恢复旧 Config。应把它理解为有限字段的改写，不是通用深拷贝或事务。
- **过滤后的距离不会再被 LB 重排。** egress 在 gateway 返回之后逐项替换结果。即使业务过滤把数值改为另一种含义，也没有代码在这里重算排名或验证分数单调，排序属于调用方算法契约。
- **清单栏的失败场景要限定层次。** 缺失的向量化地址属于这些入口的特定 InvalidArgument 分支；过滤 RPC 不存在或目标构建失败可出现 Unavailable，实际改写返回失败可包装 Internal。不能据这个概括给所有对象入口统一贴同一个错误码，更不能由指错误推断已自动回退到非过滤搜索。
- **独立 helper 与资源调用次序。** `filterSearchVector` 有非空 addrs 时，即使 err 非 nil 也要求释放；egress 的 defer 在循环之前安排。只按实证成功代码写清理，会漏失败路径。

## 源码落点

| 源码与符号 | 阅读重点 |
| --- | --- |
| `pkg/gateway/filter/handler/grpc/handler.go` `filterSearchVector`、`Search` | 地址来源、实际 `FilterVector` 调用、向量回填与转发 |
| 同文件 `SearchObject`、`InsertObject`、`Insert`、`Upsert` | 对象到向量的请求构造；普通已有向量的配置与 ID 分支 |
| 同文件 `filterSearchDistances`、`filterAddrs`、`vectorizerAddr` | 结果改写、配置地址合成和缺省地址逻辑 |
| `internal/client/v1/client/filter/ingress/client.go` `Target`、`multipleAddrsClient` | 引用、借用目标到实际 RPC、逐站改写与错误处理 |
| `internal/client/v1/client/filter/egress/client.go` `FilterDistance`、`FilterVector` | 结果距离链和对象返回后的向量过滤不是同一方法 |
| `internal/client/v1/client/filter/internal/dyntarget/pool.go` `Acquire`、`Release` | 与动态目标的延迟断开如何配合 |

## 参考

- [filter gRPC handler](https://github.com/vdaas/vald/blob/master/pkg/gateway/filter/handler/grpc/handler.go)
- [ingress client](https://github.com/vdaas/vald/blob/master/internal/client/v1/client/filter/ingress/client.go)
- [egress client](https://github.com/vdaas/vald/blob/master/internal/client/v1/client/filter/egress/client.go)
- [dyntarget pool](https://github.com/vdaas/vald/blob/master/internal/client/v1/client/filter/internal/dyntarget/pool.go)

## 与主核 / AI 的关系

作为向量库的接入前置处理层，这里把“如何得到向量”和“如何保存向量”留给不同组件，网关接收的是有明确结构的消息。对 AI 应用而言，嵌入模型、文本规范化、向量投影和外部重排都能表达成可替换的 RPC，而不必固化到检索图中。可借鉴的设计是明确输入输出形态、保留业务配置、把请求错误和清理责任写到处理函数所在层；不能把业务后处理传播成基础设施层通用承诺。特别是在定义新的自定义方法时，要另查客户端的多目标策略和 handler 的返回包装，而非因为这页的配置参数相似就直接推断行为。