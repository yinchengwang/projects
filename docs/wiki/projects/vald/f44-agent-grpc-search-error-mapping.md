---
project: vald
feature: agent-grpc-search-error-mapping
title: agent 搜索错误分类：Aborted 是索引状态，Internal 不限于 NGT 核心
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/core/ngt/handler/grpc/search.go
    symbols: [handleSearchError, wrapSearchContextError, Search, SearchByID, MultiSearch, multiSearch]
  - path: pkg/agent/core/ngt/handler/grpc/validate.go
    symbols: [validateVectorDimension, validateVectorValue, validateUUID]
  - path: pkg/agent/core/ngt/handler/grpc/index.go
    symbols: [CreateIndex, SaveIndex, CreateAndSaveIndex]
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [searchWithCore, handleCoreSearchErr, toSearchResponse, SearchValidated, Search, SearchByID]
  - path: pkg/agent/core/ngt/handler/grpc/search_test.go
    symbols: [Test_server_search_contextErrorPrecedence, Test_server_search_concurrentCoreError]
  - path: internal/core/algorithm/ngt/ngt.go
    symbols: [errIndexClosed]
  - path: internal/errors/ngt.go
    symbols: [NGTError, NewNGTError]
  - path: internal/errors/agent.go
    symbols: [ErrNaNOrInfVector, ErrSearchResultEmptyButNoDataStored]
  - path: internal/net/grpc/status/status.go
    symbols: [WrapWithInvalidArgument, WrapWithAborted, WrapWithFailedPrecondition, WrapWithInternal, newStatus]
  - path: internal/net/grpc/errhandler/errhandler.go
    symbols: [HandleError, RecordSpanAttrs]
---
# agent 搜索错误分类：Aborted 是索引状态，Internal 不限于 NGT 核心

## 先讲个场景

客户端调用搜索，返回 `Aborted`，第一反应可能是“服务端崩了，等会儿再试”。返回 `InvalidArgument`，第一反应可能是“查询向量长度写错了”。但在 NGT 的 agent 里，这两句判断都要看具体消息。`handleSearchError` 把正在建索引、正在切索引清场映射为 `Aborted`；把不兼容维度、请求向量含非有限数映射为 `InvalidArgument`。还有一种同一错误码、按调用入口分叉的情形：`ErrNaNOrInfVector` 在普通 `Search` 里是 `InvalidArgument`，在 `SearchByID` 取到已存储向量后却可能是 `FailedPrecondition`，因为此时要修的是存储状态而非请求字段。调用前还有一层前置检查，它直接返回自己的状态，根本不进入 `handleSearchError`。这张页沿着 NGT gRPC handler 的错误分类和 span 记录读：先分清错误落在哪一层，再决定重试、修改请求还是检查索引，不漏掉服务状态与调用方式的差异。对排查者来说，先保留原始消息与入口名称，再读取状态码，比按错误码的名字猜服务状态更可靠。

## 一句话职责

`handleSearchError` 把 NGT 服务返回值归一成带状态与详情信息的 gRPC 错误，并给已开启的搜索 span 记录对应状态属性；维度、向量值、空 UUID 另在多数入口前验；控制 RPC 有自己的 `switch`，不能把这张表横推给全 agent。

## 机制是什么

### 分类方法有两层：入口前验和核心后判

普通 `Search` 的顺序是 `validateVectorDimension`、`validateVectorValue`、`s.SearchValidated`，失败再进入 `handleSearchError`。`SearchByID` 先验 UUID，再由 `SearchByID` 读取向量，再搜索；取向量后准备交给搜索的那份向量长度，最后会传给错误分类函数做维度诊断。而 handler 前验读的是 `s.ngt.GetDimensionSize()`，不是信任请求自带配置。引号里的 open、closed 是方法边界而非服务状态机：前置错误已经包装，后续分类不重写它。

服务层的 `searchWithCore` 先检查清场，再检查建索引，然后才进 core。它报出的 `ErrFlushingIsInProgress` 与 `ErrCreateIndexingIsInProgress` 都是分类器的 `Aborted` 素材；而 `FailedPrecondition` 在搜索分类器里只对应按 ID 取到存储向量但该向量含 NaN 或 Inf 的分支。若普通 `Search` 请求直接带那种值，正常路径已在前验挡住；核心若仍返回它，分类器按 `byID=false` 的分支仍会归 `InvalidArgument`。不要把“核心返回 NaN 错误”和“客户端发送不合法向量”写成同一个触发位置。

### 先判上下文和状态，再判数据

`handleSearchError` 的 `switch` 从上到下：`context.Canceled`/`context.DeadlineExceeded`，建索引、清场，`ErrEmptySearchResult`，按 ID 的 `ErrObjectIDNotFound` 或包含特定文本的错误，`errors.As` 命中 `NGTError`，维度，NaN/Inf，最后 default。上下文特判优先于状态冲突；Bidi 取 ID 时，非有限值的 `byID` 特判出现在 `NGTError` 分支之后，且这几条是带 `errors.Is`/`errors.As` 的分类，不是直接比对消息即可。

### 错误非有限向量为何不能只重试

`validateVectorValue` 调 `algorithm.HasNaNOrInf(vec)`，命中时以 `ErrNaNOrInfVector` 包装 `InvalidArgument`，附加 `BadRequest.FieldViolations`，字段名来自 `vectorField`，值为 `"vector"`。维度不符的字段是 `"vector dimension size"`，空 UUID 的字段是 `"uuid"`。公共前置校验还会写 `RequestInfo`、把错误记到当前 span，再返回，不再交给核心。这与存储里的坏向量是两个不同位置的责任：前者应改请求，后者则通过 `FailedPrecondition` 暴露已存状态的先决条件。

<figure class="wiki-viz" data-viz="vald-searcherr-matrix" data-kind="matrix-grid" data-title="NGT 搜索错误分类矩阵：看 RPC 与消息，不只看错误码"></figure>

## 数据结构长什么样

### 各类状态各自的构造点

这里的“错”不是一个字符串也不是统一结构。`internal/errors/agent.go` 中的 `ErrNaNOrInfVector` 是 `New("vector contains NaN or Inf value")`，`ErrSearchResultEmptyButNoDataStored` 是另一个哨兵。`ErrObjectIDNotFound(uuid)` 是按 id 构造的错误，用于 byID 分类；`ErrIncompatibleDimensionSize` 同样由实际和期望维度构造。`internal/errors/ngt.go` 的 `NGTError` 是带 `Msg string` 的结构体，`Error()` 返回消息，`NewNGTError(msg)` 返回该值。搜索分类里 `var errNGT errors.NGTError` 是每次调用栈内的局部变量，`errors.As(err, &errNGT)` 只抽出类型而不拿单个项的文本替代类型判断。测试覆盖了并发调用核验这个目标的局部性，不应改成共享目标。业务错误的类型只帮助识别它属于哪类机制，不直接决定网络状态；状态直到 `WrapWith...` 或 `status.New` 生成状态壳时才明确。因此同一核心错误可以经过 handler 翻译，而核心层本身不需要知道 gRPC 的全部语义。

```text
搜索入口与核心边界的错误路径（按源码分支摘要）
  Search: 维度 → NaN/Inf → SearchValidated
  SearchByID: uuid → getPooledVecForSearch → Search → 失败携带取到的 vec
  handleSearchError(err, byID, span, ...):
    context.Canceled / DeadlineExceeded  → Canceled / DeadlineExceeded
    建索引 / 清场                        → Aborted
    ErrEmptySearchResult                 → NotFound
    byID + object-not-found 模式         → NotFound
    errors.As(&NGTError)                 → Internal
    ErrIncompatibleDimensionSize(got,want)→ InvalidArgument (vector dimension size)
    ErrNaNOrInfVector: byID ? FailedPrecondition : InvalidArgument
    default                              → Internal
```

包装的“状态外壳”由 `newStatus(code,msg,err,details...)` 构造，再转回 error；并不是给了状态就自动记 span。`wrapSearchContextError` 拼 RequestInfo 的 RequestId 与序列化请求，ResInfo 取 `resourceInfo(resType)`；它没有创出新的资源记录对象，只把查询上下文中的字段放入回应。维度、NaN、核心错误等再利用 `resType` 标搜索资源，核心 Internal 的资源类型末尾多 `/core.ngt`，用来区别搜索调用与核心处理。`handleSearchError` 使用内部错误包：哨兵用识别逻辑 `errors.Is`，结构化类型用 `errors.As`，判断之后再用状态包装器。维度或向量检查得到的 `InvalidArgument` 在进核心前就是有 gRPC 语义的 error；而 Go 的错误值本身只携带码、消息与详情，网络层还负责它们的传输形式。原始哨兵、有类型的错误对象、已包装的 gRPC error 是三个可分别检查的层次。排查时先看到 gRPC 状态，再沿 `Unwrap` 或日志核对原始因由；分类中的 `byID` 或资源类型也属于记录和包装的上下文，不只是状态的颜色名。服务路径通过 `SearchValidated` 进入搜索，C 包装的 `NGT` 接口也提供对应方法，两处承担的职责不同。默认分支的 `info.Get()` 与某条业务分支附加的详情各自属于其状态壳，并不要求所有错误携带同一组字段。该分组表对应 handler 赋值，而不是把状态码字段当作 gRPC 的自动约定。最后 `RecordSpanAttrs` 把本次算出的状态属性写入 span，并标记错误。每个分支只负责构造自己的状态壳和观测信息；`RecordSpanAttrs` 只记账，不改返回状态，也不调用总线、不安排重试。

<figure class="wiki-viz" data-viz="vald-searcherr-trace" data-kind="trace-path" data-title="一条维度不符的跟踪轨迹：核心一返错，最先改变的是状态属性"></figure>

## 怎么实现的

### 先在前验挡住请求字段错误

`Search` 与 `SearchByID` 都有两层 span：外层从 `trace.StartSpan` 开始；普通搜索在维度校验前就拿到此 span。`validateVectorDimension` 检查 `got == want`，不等就生成 `ErrIncompatibleDimensionSize` 并包装成 `InvalidArgument`。详情带序列化请求、违例字段以及 `ResourceInfo{ResourceType: resType}`，`log.Warn` 后 `RecordSpanError`。`validateVectorValue` 直接看浮点向量是否 `HasNaNOrInf`，`validateUUID` 则仅把 `len(uuid) != 0` 当作“非空”；其错误文本是 `invalid argument for uuid`，不带格式正则、也不查是否存在，这个空值检查与实际索引属于两阶段。`Upsert` 先维度、再 UUID、再 NaN/Inf；`SearchByID` 不会在已经读过向量后重新进行同样的全套前验。

### 分类器不靠查 codes 反推

上下文分支先判断 `errors.Is`，`DeadlineExceeded` 用 `WrapWithDeadlineExceeded`，不是在本函数 fallback 到 Internal；非 deadline 的上下文走 `WrapWithCanceled`。处理后的 err 再传 `trace.StatusCodeDeadlineExceeded(err.Error())` 或 `trace.StatusCodeCancelled(err.Error())`。这里 attrs 是 `[]attribute.KeyValue`，最后放到本次 span。外层没有设 `span` 时，像 `Search` 正常开启前验失败的已包装错误会直接返回，不进入这段二次记录；而 inner core 的错误在分类器内仅在 guard 条件为真时写 Attrs。

### 两个状态冲突共享同一种响应状态

`ErrCreateIndexingIsInProgress` 的消息说明搜索因建索引在进行而中止；`ErrFlushingIsInProgress` 的消息说明因清场在进行而中止。两者都 `WrapWithAborted`，附 RequestInfo、ResourceInfo，Debug 日志，若 `span != nil`，设 `StatusCodeAborted`。它们不是 RetryInfo 重试计划，也不是服务关闭错误；不同文本用来辨别哪件事占用索引。控制面 `CreateIndex` 同样将清场错误转 `Aborted`，但从服务成功后到保存或其它校验的失败，并不自动沿用搜索码。搜索路径上状态检查在 `searchWithCore` 开头，清场检查在 `IsIndexing` 前，因而两层同时成立时通常先返回清场错误。

### 空结果把“没对象”与“请求 ID 异常”分开

`ErrEmptySearchResult` 转 `NotFound`，`byID` 是真时消息使用 `SearchByID` 的 `uuid`，否则用请求的 `requestID`。普通 Search 即使没有结果，也不把它包装成服务内部崩溃；错误只到外层返回时提交给调用方。`Search`/`SearchByID` 的 `err == nil && res == nil` 是另一个专门保留的 nil 响应约定，不能按 `status.FromError(nil)` 改写。byID 查找对象的失败另由 `ErrObjectIDNotFound(uuid)` 或核心文本 `ngt uuid <id>'s object not found` 命名，`NotFound` 的消息是 `object not found`。消息检测是现状，它不是任意错误都匹配的规则。

### NGTError 分支与默认分支

`errors.As(err, &errNGT)` 进入核心错误分支：先 Errorf，再用 `WrapWithInternal` 包装为 `failed to process search request due to ngt core process returned error`；`RequestInfo`、末尾带 `/core.ngt` 的 `ResourceInfo` 以及 `info.Get()` 一起形成详情，写 span 状态为 Internal。注意 `default` 也返回 Internal，消息是 `failed to process search request`，有同样类型的基础详情，却不必把该错误实体认作 NGTError。ngt 包装层有代表已关闭句柄的 `errIndexClosed`，但并非每个调用都先判 `n.index == nil`；不同方法对关闭句柄的返回不尽一致。读错误位时先看具体方法与状态壳，勿从一条核心内部故障推出每张 RPC 必然给同一个细节集合。

### 维度按调用入口的向量回答

搜索分类维度消息为 `Incompatible Dimension Size detected`，详情带 `vector dimension size` 和 `err.Error()`；核心 `GetDimensionSize()` 是前验的目标。`SearchByID` 的 `s.SearchByID` 返回 vec 与 err，handler 在调用分类时传的是 `len(vec)`：所以如果对象缺失，具体 NotFound 分支先接住；若读取向量成功、搜索阶段却发现维度不兼容，被标出的 got 是这个取出的向量长度，不是客户端没有提交的查询向量。外层前验的内部调用也用资源类型 `SearchByID`，别忽略内外两处不同用途。

### NaN 的错误归属取决于输入来源

普通查询的坏值可改字段；按 id 查询若从已存对象取出 `ErrNaNOrInfVector`，分类器写 `stored vector of <uuid> contains NaN or Inf`，给出 `FailedPrecondition`、请求与资源名及被记录的 id。服务 `SearchByID` 的注释特别区分成功时返回 nil 向量、错误时在查找成功后才返回非 nil 拷贝；所以 handler 能知道调用形状并给分类器 `byID=true`。`ngt_fastpath_test.go` 有经服务入口查找缺 id、已存 NaN 向量以及快速路径方法的验证用例，不能仅凭 C 包装的 `Search` 拒绝 NaN 就认为 NaN 查询永远只由前置检查拦下。

### 中间层保留错误，再分层包装

服务 `searchWithCore` 和 `linearSearchWithCore` 有相同的状态门：先 Flushing，再 Indexing. `handleCoreSearchErr` 在 `n.IsIndexing()` 时直接报建索引并发错误；对 `ErrSearchResultEmptyButNoDataStored` 且 `n.Len()==0` 返回 nil；`ErrNaNOrInfVector` 原样返回；其他记录 `cgo error detected during ...` 再交回。`SearchValidated`/`SearchValidatedInto` 跳过搜索入口第二次非有限值检查，但核心有没有实现转入接口决定它走池化结果还是普通结果；接口适配属于下一层缓存和结果复用，不改变 `handleSearchError` 对错误状态定义。

### 结果复筛也会报空

`toSearchResponse` 在 `len(sr)==0` 判断：若 `n.Len()==0` 返回 nil 结果、nil 错误；否则返回 `ErrEmptySearchResult`。若 sr 非空但所有项被筛掉，非空结果集合最后为长度零时相同区分：索引没数据可返回 nil，索引有数据但无可返回记录则错误。若返回的 sr 中某个条目的 ID 为零且自身携带 Error，会被跳过；保留条目中若有 NaN 距离也不纳入响应。按 `ID` 调用 `n.kvs.GetInverse` 反查 UUID，只有反查成功才把对应距离写入结果。当 `toSearchResponse` 得到的距离无法纳入有效结果时，它会过滤对应项；这不能把过滤掉的距离重新填回客户端。`handleCoreSearchErr` 对 core 返回的 `ErrSearchResultEmptyButNoDataStored` 有专门处理，只在 `n.Len() == 0` 时把它改为 nil；`toSearchResponse` 对空的结果集另有判断，不能把所有空路径当作同一种返回。调用方若排查 NotFound，比较 `res == nil && err == nil` 与 err 非空的两个现象，并不把同一码套到所有“空”情况。

### 流式与 Multi 序列化的外层

`StreamSearch` 和 `StreamSearchByID` 把对应搜索方法传给 `grpc.HandleBidirectionalStream`，错误状态的 proto 作为 `Search_StreamResponse_Status` 发回。`StreamUpsert` 则复用 `streamLocation` 把错误写进每项位置结果。单条失败不意味着会话必拆，传输层决定封包方式，但根本分类来自单条 Search。`MultiSearch`/`MultiSearchByID` 经 `multiSearch` 有界并发调用各自单项，用互斥保护 `errList` 追加；`errs = errors.Join(errList...)`，`errs != nil` 时外层 span 还调 `RecordSpanFromError`。这个 join 可以保留多个不同状态错误，不是“只有第一项的状态生效”；单个 joined error 无法无损代表每一项的码，调用方须保留项序与项级观测。批量操作外层没有因为一个子调用就跳过整个结果数组的预分配位置。

<figure class="wiki-viz" data-viz="vald-searcherr-context-fork" data-kind="flow-chart" data-title="搜索失败分支：检查前验、分类顺序、最后封壳"></figure>

## 一次操作里数据怎么变

设想配置维度为 3，客户端向 `Search` 发长度 4 的普通有限向量。handler 先读 `s.ngt.GetDimensionSize()` 与 `len(req.GetVector())`，后端拿到实际长度和索引配置长度，新构造 `ErrIncompatibleDimensionSize(4,3)`，用状态包装器写 `InvalidArgument`。详情在请求中指明 `BadRequest.FieldViolations` 的 `"vector dimension size"` 一项，并携带 `RequestInfo{RequestId: ..., ServingData: 序列化请求}` 与 `ResourceInfo{ResourceType: "vald.v1.Search"}`（资源类型由常量决定，这里是排版示意，实际值见源码）。服务路径若正常到达搜索与结果转换，返回的外形由入口决定；若在前验已被挡住，就直接返回自身的 nil 结果与错误。随后只读校验写日志与错误级 span，返回 nil 结果和这个错误。没有分配搜索缓冲区，没有请求进入 `searchWithCore`，没有新增向量或索引计数。`validateVectorDimension` 的注释说明各一元 handler 共用；这里原样进入状态外壳的要点是这个入口有自己的早退。

换一个同样长度的合法维度，但向量某一元素为 NaN，`validateVectorValue` 会以 `ErrNaNOrInfVector` 包成 `InvalidArgument`，字段名 `"vector"`，记录同一层的 span 属性。此刻还没有生成 `payload.Search_Response`，也没有搜索发生。若把相同值放进已存储对象再调用 `SearchByID`：模型先用注入口中的 `kvs`、`vq` 找对象 id，如果对象存在且向量可读取，再搜索；core 或服务返回该被存储的 NaN 标记后，`byID=true` 触发 `WrapWithFailedPrecondition`，资源名带 uuid，attrs 原由 `trace.StatusCodeFailedPrecondition(err.Error())` 生成，最后写一次错误状态。该存储向量本身不会因这两条读路径被更换；修正需要后续写流程或运维处置。

再设想清场中，搜索已通过前验进入 `searchWithCore`：状态标志为 flushing 时返回 `ErrFlushingIsInProgress`，此时无索引搜索调用；分类把原始错包成 `Aborted`，append 请求详情与资源，并记录 `StatusCodeAborted`。若索引正在建立而尚未到清场门，返回 `ErrCreateIndexingIsInProgress`，同样 `Aborted`，但消息不同。若筛选后没有任何保留项且服务已有索引条目，通常以 `ErrEmptySearchResult` 进入同一条 `NotFound` 分支，无须将它当索引在忙；若 data 尚无对象则服务两条判断会返回 nil，不再是状态码分支。总线的编排或网关可以进一步忽略 reconcile 的错误，那是另一个组件，不属于这些 handler 层的具体返回。

<figure class="wiki-viz" data-viz="vald-searcherr-status-diff" data-kind="state-diff" data-title="同一次搜索路由中的状态、结果与 span 变化"></figure>

## 关键取舍

- 状态与分类在 handler 里完成，service 保留业务哨兵。好处是搜索、插入、索引控制能按语义各自选状态，代价是共享时序与同错不同码，需测试逐入口覆盖。空列表前验完全阻挡的请求不承担 C 调用开销。
- 写入时先验值与维度，解决入队后才被判坏、错误迟到的可定位问题。代价是入口检查与核心算法重复实现防护，风险是绕过 handler 的直接算法调用仍须靠自己保护。`SearchValidated` 的契约明确预期已验值，不适合当无条件更快的替代品。
- `NGTError` 的 `errors.As` 为 NGT 专有错误保留 Internal 壳和核心资源附属信息；普通错误落 default 同样 Internal，层次容易在日志中辨清。不能只靠状态码推断 `NGTError` 必然发生。
- 带 ID 的失效存储 `FailedPrecondition` 相比直接 Internal 更指向已有状态先决条件；但本地错误并没有恢复动作，是否迁移坏数据仍需调用方设计。重试同一个 ID 读取不保证改变这一先决条件。

## 边界与常见误解

1. **“搜索错误分类器覆盖整个 agent 的 RPC”不成立。** `handleSearchError` 是 `search.go` 的搜索工具，`CreateIndex`/`SaveIndex` 等有各文件自己的分支。比如 `CreateIndex` 的空未提交队列是 `FailedPrecondition`，SaveIndex 的非 nil 错误一律 `Internal`。不能把 `Stored NaN → FailedPrecondition` 说成同样的原因。
2. **“含 NaN 的查询永远是 InvalidArgument”只对直接查询成立。** `SearchByID` 从存储读到坏向量后会打 `FailedPrecondition`，分类分叉由 `byID` 控制，不按错误种类单独命名。前验维度/非有限值已使用专用 `InvalidArgument` 包装，不会再次进入此分类器内被包装成新状态。
3. **“Aborted 就是可以马上重试”没有保证。** 两个 `Aborted` 指明清场或建索引在忙，可能需等待状态；handler 不附 RetryInfo，也不生成退避计划。搜索的 `Canceled`/`DeadlineExceeded` 是另一类，应按上下文判断，不按 `Aborted` 统计成同一计数。
4. **“外层包装两次必定是两次 Internal”或“结果轨迹只在返回时改”都不准确。** 前验在分类之前被包装一次；分类或服务路径在不同位置可能先后处理同一错。`handleSearchError` 每条分支的 span 属性写一次后，最后 `RecordSpanAttrs` 记录错误；只经过前验的错误在外层会直接返回，不绕一次分类。
5. **“context、维度、空列表都会自动优先级一样”是错读。** `Search` 的前验先做，搜索分类器中的 context 排序晚于入口验证；进入 core 后的建索引/清场的检查又早于 core 调用。不同落点会有不同第一优先条件。
6. **“Internal 的非空记录只是日志，无网络意义”不成立。** `status.ParseError` 的 Upsert 等路径还会读取已被底层包装的错误状态，写回 span。搜索 default/NGTError 分支使用 `WrapWithInternal`，网络响应免不了转换；它不是简单直返 Go `fmt.Errorf`。

## 源码落点

- `pkg/agent/core/ngt/handler/grpc/search.go`：`wrapSearchContextError`、`handleSearchError`、`Search`、`SearchByID`、`streamSearch`、`multiSearch`。分类逻辑集中在 57–201 行附近，单项的 nil 约定在 `Search`、`SearchByID`。
- `pkg/agent/core/ngt/handler/grpc/validate.go`：`validateVectorDimension`、`validateVectorValue`、`validateUUID` 的前验、详情和记录。
- `pkg/agent/core/ngt/handler/grpc/index.go`：`CreateIndex` 与 `CreateAndSaveIndex` 的 precondition/flushing/context switch，`SaveIndex` 的直接 Internal。
- `pkg/agent/core/ngt/service/ngt.go`：`searchWithCore`、`linearSearchWithCore`、`handleCoreSearchErr`、`toSearchResponse`、`SearchByID`。
- `internal/errors/ngt.go`：`NGTError`。`internal/net/grpc/errhandler/errhandler.go`：`RecordSpanAttrs` 与 `HandleError`。`internal/core/algorithm/ngt/ngt.go`：`errIndexClosed` 及核心搜索错误返回。

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)的搜索 handler、公共前后置校验、NGT 服务与错误定义。
- [gRPC 状态码](https://github.com/grpc/grpc/blob/master/doc/statuscodes.md)：理解 `Aborted`、`InvalidArgument`、`FailedPrecondition` 与 `Internal` 的基本语义，以及本实现为何不能把通用语义直接当业务分类。
- 同项目：[read replica 只读拒绝](f43-read-replica-rejects-write.md) 比较控制与搜索的包装规则，[Flush 与索引重建](f42-flush-and-regenerate.md) 看忙碌状态的成因。

## 与主核 / AI 的关系

这些分类在 NGT agent 的 gRPC 边界：NGT 内部图索引返回结构化结果或核心错误，服务层把忙碌、空结果、缺失 ID 等升成 Go 错误，handler 才赋对外 gRPC 状态并写观测。对外状态分类不参与近邻计算，也不代替主核索引的一致性保证。面向 AI 的检索服务可先用状态区分请求质量与重试，但对带上下文的批处理、向量的存储损坏或配置阈值前的告警，应保留原始错误与 RequestId 做关联；别只把多条状态折叠成一个“服务不可用”计数。`SearchByID` 的双义性是这里最值得固化的规则：传入的 ID 是参数，原来读出的向量是存储事实。
