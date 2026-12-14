---
project: vald
feature: search-by-id-fallback
title: SearchByID 回退到向量检索：先取向量走普通 Search，取不到才退回 agent 侧 SearchByID
page_type: feature
schema_version: 2
refs:
  - path: pkg/gateway/lb/handler/grpc/search.go
    symbols: [SearchByID, searchByID, searchVector, doSearch, skipSearchByIDFallback, getObject, calculateNum, prepareSearch]
  - path: pkg/gateway/lb/handler/grpc/object.go
    symbols: [getObjectWithReq, broadcastFirst, spanErrorCode, wrapObjectReadError]
  - path: pkg/gateway/lb/service/gateway.go
    symbols: [BroadCast, BroadCastSlice, DoMulti, BroadCastKind]
  - path: pkg/gateway/lb/handler/grpc/aggregation.go
    symbols: [aggregationSearch, Aggregator, finalizeAggregationResponse]
  - path: pkg/gateway/lb/handler/grpc/handler.go
    symbols: [errGRPCClientConnNotFoundStar]
---

# SearchByID 回退到向量检索：先取向量走普通 Search，取不到才退回 agent 侧 SearchByID

## 先讲个场景

你在做一个"相似图片推荐"接口，客户端手上只有一个素材 ID，想知道"和这个素材最像的十张图"。vald 有两种查询入口：一种是 `Search`，客户端自己把向量算好传上来；一种是 `SearchByID`，客户端只给一个 uuid，让服务端去找这个 ID 对应的向量再来搜。后者对客户端友好——它不必知道向量是怎么算的，也不用在本地缓存向量。

网关这边其实不持有任何向量。它收到 `SearchByID` 后，第一件事是拿这个 uuid 去 agent 集群里把向量取回来，也就是调 `getObject`。取到向量之后，就把它当成一次普通的向量 `Search`：广播给所有 agent，每个 agent 用自己的局部索引算距离，网关把结果聚合成全局 Top-k 返回。这条是主路径，语义和客户端直接传向量的 `Search` 完全一样。

麻烦在于"取不到向量"这件事时有发生：uuid 刚写进去还没提交、agent 正在重建索引、某个副本恰好熔断、或者请求已经快超时了。**这时候网关手里的查询向量是空的，普通 `Search` 无从发起**。vald 的做法是退化到 agent 侧的 `SearchByID`：让每个 agent 按这个 uuid 在自己索引里找到存着的那份向量、用它当查询向量再搜。源码把这条路径的注释写得很直白——这是 emergency fallback，搜索质量和通常的 `SearchByID` 不一样。这一页就把"取向量、判跳过、走回退、为什么质量不等价"这四段讲清楚，让读者明白回退只在什么错误上生效、它换来的是什么、又付出了什么代价。

## 一句话职责

`searchByID` 先用 `getObject` 按 uuid 取向量：取到就走 `doSearch` 广播普通向量 `Search`；取不到时先由 `skipSearchByIDFallback` 判定请求是否已取消或已耗尽超时——是就直接返回错误，否则退化成 `doSearch` 广播 agent 侧 `SearchByID`；向量 `Search` 本身失败时也再判一次，能回退才回退，全程由 `errors.IsAny` 与 gRPC 状态码共同把关。

## 机制是什么

### 两条查询路径共用一次扇出

`SearchByID` 这一层几乎不做事，它把参数摊开转给 `searchByID`，并把两个 RPC 函数一并传下去：按 ID 查用 `vald.Client.SearchByID`，按向量查用 `vald.Client.Search`。`searchByID` 内部无论走哪条路径，真正把请求发给 agent 的都是同一个泛型函数 `doSearch`——它先把配置准备好、只构造一次转发请求，再交给 `aggregationSearch` 广播。所以"回退"不是另一套实现，而是**同一个扇出框架换了一个 RPC 函数和一种请求体**：主路径构造 `payload.Search_Request` 装上向量，回退路径构造 `payload.Search_IDRequest` 只装 uuid。聚合器、超时、失败记账这些在 `aggregation.go` 里的机制两条路径完全共用，回退没有另起炉灶。

<figure class="wiki-viz" data-viz="vald-sbyid-fallback-flow" data-kind="flow-chart" data-title="getObject 失败后回退 SearchByID 的流程分叉"></figure>

### 回退是应急，不是等价切换

源码在走回退的地方留了一条注释：用 agent 的 `SearchByID` 做应急回退，搜索质量和通常的 `SearchByID` 不一样。差别来自查询向量的来源。主路径里，网关用 `getObject` 从某一个副本拿到向量，再把**同一份向量**广播给所有 agent，大家用同一个查询向量算距离，结果聚合起来是一致的。回退路径里网关没有向量，只能让每个 agent 自己按 uuid 找出它存的那份向量来查：不同 agent 若恰好处于更新的不同代次，拿到的查询向量可能不同；某些 agent 根本没有这个 uuid，就无从查起。于是回退的结果既不保证用了客户端想要的那份向量，也不保证所有 agent 用的是同一份——它只保证"还能返回一个大致相关的结果"。这正是"写明降级"的原因：把它当作和主路径等价的查询会误导调用方。

### 它不解决什么

- **不重试同一个慢副本**。`skipSearchByIDFallback` 遇到 `context.Canceled`、`context.DeadlineExceeded` 或对应的 gRPC 状态码时直接判定跳过回退——请求的时间已经花在取向量上了，再广播一次只会把同样的超时等第二遍。
- **不保证回退结果覆盖全部副本**。回退仍走 `aggregationSearch` 的广播，缺结果时按既有的两波子集或法定人数规则处理；这层与向量 `Search` 一致，但源向量是各 agent 自己的，覆盖不等于一致。
- **不替调用方决定要不要接受降级结果**。`searchByID` 只管返回 `Search_Response`，不附加"这是回退来的"标记；是否把精度下降暴露给业务，是上层的事。
- **不绕过维度校验**。即便取到向量，若长度小于 `algorithm.MinimumVectorDimensionSize`，主路径也会被判成 `InvalidArgument`，而不是悄悄回退。

### 上下游是谁

- **上游**：gRPC handler 的 `SearchByID`、`MultiSearchByID` 与双向流 `StreamSearchByID`，最终都汇到 `searchByID`。
- **下游**：`getObject` 经 `broadcastFirst` 走首个命中即取消的读路径；两条查询路径经 `doSearch`、`aggregationSearch` 走到 `BroadCast`/`DoMulti`，由 `Aggregator` 合并、`finalizeAggregationResponse` 定型。
- **邻居**：`calculateNum`、`prepareSearch` 决定转发候选数与聚合器，这与普通 `Search` 共用；错误码整形由 `wrapObjectReadError`、`spanErrorCode` 负责。

## 数据结构长什么样

### 三个请求体各管一段

这条链路上有三种 protobuf 请求体在流转。`payload.Search_IDRequest` 只带 `Id` 与 `Config`，是回退路径和入口的形态；`buildIDReq` 闭包用它构造回退请求。`payload.Object_Vector` 是 `getObject` 的返回，里面装着 ID、向量和向量自带的时间戳；`searchByID` 只取它的 `Vector` 字段。`payload.Search_Request` 带上向量与配置，是主路径广播给 agent 的形态。三者共享同一个 `payload.Search_Config`——`num`、`minNum`、`ratio`、`timeout` 都在这里，`doSearch` 会通过 `prepareSearch` 读它。

### 两个函数闭包撑起泛型扇出

`doSearch` 是泛型函数，接收一个 `buildReq` 闭包和一个 RPC 函数 `f`。`buildReq` 把转发配置变成具体请求体：主路径是 `func(fcfg) *payload.Search_Request`，回退路径是前面构造好的 `buildIDReq`。`f` 则是 `vald.Client.Search` 或 `vald.Client.SearchByID`。`doSearch` 内部先 `prepareSearch` 选聚合器，再用 `forwardSearchConfig` 克隆一份配置填进 `buildReq`，把得到的 `sreq` 只构造一次，包进回调交给 `aggregationSearch`。闭包让"换请求体 + 换 RPC"变得廉价，两条查询路径因此能共用同一套广播与聚合。

### 跳过回退的判定表

`skipSearchByIDFallback` 是这段逻辑的守门人，只有十来行，却决定了三条路。它先看 `ctx.Err()`：非 nil 就跳过；再用 `errors.IsAny` 看错误链里有没有 `context.Canceled` 或 `context.DeadlineExceeded`，有就跳过；最后用 `status.FromError` 解析出 gRPC 状态码，若是 `codes.DeadlineExceeded` 或 `codes.Canceled` 也跳过；其余情况返回 false，允许回退。也就是说，**只有"请求已经结束"这一类错误会挡住回退**，诸如 `NotFound`、`ResourceExhausted`、`Unavailable` 都不挡——它们恰恰是"取向量失败但请求还活着"的典型场景，正是回退要救的。

<figure class="wiki-viz" data-viz="vald-sbyid-quality-diff" data-kind="state-diff" data-title="主路径与回退路径返回结果的召回与精度差异"></figure>

### 错误码的两层整形

读向量失败会经过 `wrapObjectReadError`：它把 `ErrObjectNotFound`、`errGRPCClientConnNotFoundStar`、`context.Canceled`、`context.DeadlineExceeded` 分别包成 `NotFound`、`Internal`、`Canceled`、`DeadlineExceeded`，其余交给默认分支。而 `spanErrorCode` 负责给 trace span 打码：取消、超时、连接找不到分别映射成 `codes.Canceled`、`codes.DeadlineExceeded`、`codes.Internal`，否则用调用方给的兜底码（这里通常是 `codes.NotFound`）。两者一起保证：回退判定看的是"原始错误"，而对外的状态码是整形后的结果——判定用未包装的语义，展示用包装后的语义。这一步很关键：若拿包装后的状态去判 `skipSearchByIDFallback`，`wrapObjectReadError` 已经把超时包成 `DeadlineExceeded` 状态，判定虽然仍能识别，但错误链里原本的 `context.DeadlineExceeded` 语义已经埋进包装层；先判原始错误再整形，顺序反而更稳。

### 配置为什么原样透传

`doSearch` 传给 `prepareSearch` 的是调用方给的 `req.GetConfig()`，回退路径与向量路径都用这同一份配置。也就是说 `num`、`minNum`、`ratio`、`timeout` 与聚合算法在两条路径上完全一致——差异只在"查询向量从哪来"。`prepareSearch` 内部会按副本数算转发候选数 `fnum`，再由 `calculateNum` 按 `ratio` 插值；回退请求体虽然只装了 uuid，但它的 `Config` 已经带着这些算好的转发语义。把配置放在请求体之外共用，正是两条路径能共享聚合器与回退判定的结构基础。

## 怎么实现的

### 第一步：入口摊开参数

`SearchByID` 把 `req`、`vald.Client.SearchByID`、`vald.Client.Search` 三个参数交给 `searchByID`，并把 RPC 名分别记成 `SearchByID`（按 ID）与 `Search`（按向量）——后者用于主路径的 trace 命名，让"按 ID 查最终转成向量查"这件事在链路里看得见。

### 第二步：校验 uuid 非空

`searchByID` 先检查 `req.GetId()` 的长度。空 ID 直接经 `errhandler.HandleError` 返回 `InvalidArgument`，连 `getObject` 都不调。这一步和 `searchVector` 校验维度是对称的：一个挡住"没给查什么"，一个挡住"给的向量不能用"。

### 第三步：先取向量

`vec, err := s.getObject(ctx, uuid)` 是主路径的入口。`getObject` 转调 `getObjectWithReq`，后者用 `broadcastFirst` 打覆盖子集、首个命中即取消，拿回一个 `payload.Object_Vector`。取到之后 `searchByID` 检查向量长度：小于 `algorithm.MinimumVectorDimensionSize` 就包成 `InvalidArgument` 直接返回——这里不回退，因为"取到了但太短"是数据问题，不是"取不到"。

### 第四步：取不到时先判跳过

`err != nil` 时进入第一个分叉：`skipSearchByIDFallback(ctx, err)` 为真，说明请求已经取消或超时耗尽，此时调 `wrapObjectReadError` 把错误整形后返回，不再回退；为假才走应急回退。源码在这里记录 trace：若错误不是 `codes.NotFound` 才 `RecordSpanStatus`，因为"对象不存在"在回退场景里是常态，不必把 span 标成异常。

### 第五步：走应急回退

允许回退时，`doSearch(ctx, s, idRPCName, req.GetConfig(), buildIDReq, idFn)` 把 `buildIDReq` 和 `vald.Client.SearchByID` 交下去。`buildIDReq` 构造 `payload.Search_IDRequest{Id: uuid, Config: fcfg}`，广播时每个 agent 用它自己的 `SearchByID` 实现按 ID 找向量再查。回退成功就直接返回结果；失败则把聚合器属性记进 span 后返回错误——这里不再二次回退，避免无限套娃。

### 第六步：主路径的向量 Search 失败后再判一次

取到向量的情况下，`doSearch` 用向量 `Search` 广播。若它返回错误，`searchByID` 再调一次 `skipSearchByIDFallback`：判定跳过就直接返回，否则做**第二次回退**——把 `buildIDReq` 和 `vald.Client.SearchByID` 交给 `doSearch` 再广播一遍。这一处常被忽略：回退不只发生在"取不到向量"，也发生在"取到了向量但向量检索本身没成功"的时候，只是后者仍要先看请求是否还活着。

### 第七步：为什么两次回退都要先判跳过

两次回退前都调 `skipSearchByIDFallback`，不是冗余。取向量本身可能已经吃掉大半超时预算；若此时再广播一轮 `SearchByID`，`aggregationSearch` 又会用剩余的截止时间派生广播 context，结果往往是第二次超时，白白多打一轮 RPC。跳过判定把这类"回退注定来不及"的请求挡在门外，让它们第一时间带着准确错误返回。这也是源码注释强调的语义：fallback 只在请求还活着的错误上生效。

### 第八步：定型与可观测

无论走哪条路径，最终返回都是 `payload.Search_Response`。成功路径不标记"来自回退"，失败路径经 `spanErrorCode` 与 `wrapObjectReadError` 整形。`MultiSearchByID` 与 `StreamSearchByID` 复用同一个 `searchByID`，因此回退行为对批量和流式入口同样成立，不需要为每个入口单独实现降级。

<figure class="wiki-viz" data-viz="vald-sbyid-roundtrip-seq" data-kind="sequence-diagram" data-title="SearchByID 在客户端、网关与 agent 之间的两次往返"></figure>

## 一次操作里数据怎么变

一次 `SearchByID`，uuid 为 X，`num = 10`，集群五个 agent、三副本：

1. **入口**：`SearchByID` 收到 `payload.Search_IDRequest{Id: X, Config: {num:10}}`，`searchByID` 验 ID 非空，构造 `buildIDReq` 备用。
2. **取向量**：`getObject(X)` 用 `broadcastFirst` 打覆盖子集，某个副本回包里带着 X 的向量（768 维）和向量时间戳。若 X 存在，进入主路径；下面的步骤假设取向量失败，展示回退。
3. **失败分叉**：`getObject` 返回 `ErrObjectNotFound`。`skipSearchByIDFallback` 看 `ctx.Err()` 为 nil，错误链里没有取消或超时，`status.FromError` 给出 `NotFound`——不在跳过名单里，允许回退。
4. **回退广播**：`doSearch` 用 `buildIDReq` 造出一份 `payload.Search_IDRequest{Id: X, Config: fcfg}`，`aggregationSearch` 把它广播给 agent。持有 X 的 agent 用自己存的 X 向量当查询向量，回局部 Top-fnum；没有 X 的 agent 回 `NotFound`，被聚合器当作局部缺失。
5. **聚合**：`valdStdAggr`（或选中的其他聚合器）按 ID 去重、按距离排序，收尾截到十条。`finalizeAggregationResponse` 若有结果就返回成功；若失败数达到副本数，记一条召回受损的指标。
6. **返回**：客户端拿到十条结果，和直接调 `Search` 的形状完全一样——但查询向量来自 agent 各自的副本，可能不是客户端以为的那份。这正是注释里"质量不同"的实际含义。

对比主路径：第 2 步若成功，第 3–4 步换成"把取到的向量装进 `payload.Search_Request` 广播"，所有 agent 用同一份查询向量，结果一致性更好；第 5–6 步不变。两条路径唯一的分水岭就是"网关手里有没有向量"。

### 若取向量成功：主路径的一次完整回包

把主路径也走一遍才能看清回退省掉了什么。假设 X 存在，`getObject` 从 a7 拿回向量和向量时间戳；`prepareSearch` 算出 `num=10`、五 agent 三副本下未配 ratio 时 `fnum=ceil(10×3/5)=6`；`forwardSearchConfig` 克隆配置、把 `Num` 改六、`MinNum` 清零；主路径的内联闭包把向量塞进 `payload.Search_Request`。`aggregationSearch` 用 `searchSubsetCount` 算首波 `5-3+1=3`，`BroadCastSlice` 从轮转起点打三个 agent，`aggr.Send` 边收边按 ID 去重、按距离插入有序数组。若首波候选够 `minNum` 就不补波，收尾截到十条返回。与回退相比，主路径多花了"取向量"这一跳，但换来了"所有 agent 用同一个查询向量"的一致性。回退路径省掉这一跳的前提是取不到向量——它不是优化，而是可用性兜底。

### 两次判定分别挡住什么

把整条链上的两次 `skipSearchByIDFallback` 合起来看：第一次挡在"取向量失败后"，第二次挡在"向量 Search 失败后"。它们用的是同一个函数、同一套判据，却守着不同的入口。第一次若误放行，会在请求已快超时时再广播一轮 ID 搜索，把用户等到彻底的 `DeadlineExceeded`；第二次若误拦，本可用 agent 侧向量补救的请求会直接把局部失败抛给调用方。源码在两处都调用它，正是为了让"回退只在请求还活着的错误上生效"这条规则对两个入口同时成立。

## 关键取舍

**客户端便利 vs 查询一致性。** `SearchByID` 让客户端只给 ID，省掉算向量和缓存向量的麻烦；代价是网关必须先取一次向量，多一跳，并且取不到时要接受精度不等价的应急回退。这是拿"一次额外的读 + 降级语义"换接口简洁。

**回退 vs 快速失败。** 遇到取向量失败就回退，能提高可用性——某个副本读不到不代表全库没有；但回退会再广播一轮，拖长尾延迟。`skipSearchByIDFallback` 用"请求是否已结束"当闸门：还活着就值得救，已经取消或超时就快速失败。这个判定比"错误是否可重试"更简单，也更贴合搜索请求的截止时间语义。

**共用扇出 vs 另写降级路径。** 回退复用 `doSearch`，好处是聚合、超时、失败记账都和主路径一致，不需要维护两套；代价是回退请求体与主路径不同，得靠泛型和闭包把差异藏起来，读代码时要跟着 `buildReq` 才能看清到底发的是哪种请求。

**不标记降级 vs 暴露质量信息。** 回退结果不带"这是降级来的"标记，调用方拿到的是普通 `Search_Response`。好处是接口统一；代价是上层无法据此调整展示或告警。源码选择把这件事写进注释而不是协议，属于"知道的人知道"的弱约定。

## 边界与常见误解

- **以为 `SearchByID` 会让网关按 ID 直接查索引，其实网关不持有向量**：它先 `getObject` 取向量，取到才走普通向量 `Search`；只有取不到才让 agent 用各自的 `SearchByID`。
- **以为任何取向量失败都会回退，其实取消和超时不会**：`skipSearchByIDFallback` 遇到 `context.Canceled`、`context.DeadlineExceeded` 或对应 gRPC 码就直接返回错误，避免把超时的请求再等一遍。
- **以为回退结果和主路径等价，其实源码明说是 emergency fallback**：查询向量来源从"网关统一拿到的那一份"变成"每个 agent 按 ID 自己找的那一份"，副本代次不一致或缺少该 ID 都会让结果偏离。
- **以为回退只发生在取向量失败时，其实向量 `Search` 失败也会回退**：`searchByID` 在主路径 `doSearch` 报错后，只要 `skipSearchByIDFallback` 不拦，就再用 `idFn` 广播一次。
- **以为取到向量后维度不够会回退，其实直接报 `InvalidArgument`**：长度小于 `algorithm.MinimumVectorDimensionSize` 是数据错误，不触发降级。
- **以为 `SearchByID` 的输入是 `payload.Search_Request`，其实入口是 `payload.Search_IDRequest`**：只有主路径广播时才换成带向量的 `payload.Search_Request`，回退广播仍用 ID 请求体。
- **以为回退会用一份统一的查询向量，其实没有**：网关此时没有向量，每个 agent 各自按 ID 找回本地那份再查——这正是"搜索质量不同"的技术根因。

## 源码落点

主逻辑在 `pkg/gateway/lb/handler/grpc/search.go` 的 `SearchByID`、`searchByID`、`skipSearchByIDFallback`，泛型扇出在同文件的 `doSearch`、`prepareSearch`、`calculateNum`。取向量在 `pkg/gateway/lb/handler/grpc/object.go` 的 `getObject`、`getObjectWithReq`、`broadcastFirst`，错误整形在同文件的 `spanErrorCode`、`wrapObjectReadError`。广播原语在 `pkg/gateway/lb/service/gateway.go` 的 `BroadCast`、`BroadCastSlice`、`DoMulti`；聚合与定型在 `pkg/gateway/lb/handler/grpc/aggregation.go` 的 `aggregationSearch`、`Aggregator`、`finalizeAggregationResponse`。内部取消原因常量在 `pkg/gateway/lb/handler/grpc/handler.go` 的 `errGRPCClientConnNotFoundStar`。

## 参考

- [Vald 官方文档：Search API](https://vald.vdaas.org/docs/)
- [Vald GitHub 源码仓库](https://github.com/vdaas/vald)
- [gRPC Go 错误处理规范](https://grpc.io/docs/guides/error/)

## 与主核 / AI 的关系

这一页讲的是"当查询所需的输入拿不到时，系统该快速失败还是降级"。对主核而言，同构问题是"计划依赖的统计或索引不可用时要不要退回保守执行"——答案是先把"请求是否还活着"当作闸门，活着才值得降级，否则快速失败。对 AI 应用，`SearchByID` 是"以素材 ID 做相似召回"的常见入口：业务只给 ID、不给向量时，网关多一跳取向量换来接口简洁；但取不到时的应急回退精度不等价，RAG 或推荐场景若要保证召回质量，最好让客户端自己算向量走 `Search`，把降级留在"可用性优先、精度可让步"的路径上。可迁移的三条经验是：把"什么错误能降级"判成"请求是否还活着"、让降级复用主路径的框架而非另写一套、并在注释里诚实写明降级不等价——接口统一不等于语义等价，这一点必须让维护者看见。
