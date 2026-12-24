---
project: vald
feature: grpc-bidirectional-stream-concurrency
title: "双向流处理与并发上限：有界预读、并发业务回调、按实际 Send 次序输出"
page_type: feature
schema_version: 2
refs:
  - path: internal/net/grpc/stream.go
    symbols: [TypedClientStream, TypedServerStream, BidirectionalStream, processOne, finalize, BidirectionalStreamClient, HandleBidirectionalStream]
  - path: internal/net/grpc/stream_test.go
    symbols: [TestBidirectionalStream_sendFailureDrain, TestHandleBidirectionalStream, TestBidirectionalStream_ConcurrencyOne]
---

# 双向流处理与并发上限

## 先讲个场景

普通一元 RPC 一次请求对应一次响应，批量方法经常先准备一列请求，再按槽返回结果。流式接口面向另一类使用：客户端边发边收，不需要每次都重新建立请求。服务端可以让多条消息同时进入业务处理，但只有一条 gRPC 流，不能由多个工作者同时不加协调地调用发送操作。因而并发处理与有序写回是两件不同的事。

vald 的 `BidirectionalStream` 用一个接收者把消息从流中取出，放入有界通道，再交给内联函数或无上限组，或固定数量的 worker。计算可以重叠，最后一次发送仍通过互斥量串行执行。这个组件没有按请求编号重新排列回包。它还区分“某条业务消息返回了错误”和“流级接收、发送失败”，前者可由 RPC 层写成错误响应内容，后者可能使整个流结束。理解这几个责任后，才能正确评估取消与背压。

## 一句话职责

`grpc.BidirectionalStream` 对有界 gRPC 流做收包、按并发配置调度业务处理、以共享锁逐次发送响应、排空已收数据并归并组错误。`BidirectionalStreamClient` 是另一套按提供者与回调运行的客户端驱动器，不把两个方向强行配成同一个 worker 调度器。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f78-concurrency" data-kind="matrix-grid" data-title="服务端三档并发：1 内联，正数大于一用固定工作者，非正不设这个上限"></figure>

`TypedServerStream[Q,R]` 同时包含 `Send(R)`、`Recv()(Q,error)` 与 `ServerStream`；客户端相应类型在发送 Q、接收 R 的方向上。vald 的 `BidirectionalStream[Q,R,S]` 要求 stream 提供 ServerStream 的行为，但 handler 返回 (R,error)，发送结果由本包负责。传 nil stream 返回 `ErrGRPCServerStreamNotFound`；对客户端 nil 流则返回 `ErrGRPCClientStreamNotFound`，两种检查都在工作启动前。

此函数开始时的 `errgroup.New(ctx)` 没有 SetLimit。它另有 `dispatch` 判断：一才内联，大于一才用 worker 通道，零或负不额外限并发。这里的 errgroup 与 f75 带并发预算的 eg 用法不同。另外，这个函数使用 `ctx` 与重要的 `wctx` 两个取消源；后者在一项真实 Send 失败时调用 `wcancel`。取消服务于观察与退出，并不会取消已经发出的业务操作或撤销它的持久化效果。

## 数据结构长什么样

流函数内部的几个局部结构共同承担职责。`dc chan Q` 是接收缓冲区，容量是 `max(concurrency*2,16)`，无论一还是零都至少十六。它是从 Recv 到调度处的有界小队列，可以预读多条从而让收到的数据等 worker；这不是交付给客户端的响应数组。`ec chan error` 只有一个容量槽，用来报告 Recv 返回的错误。`done` 由 defer 关闭，告知接收者不要再等满的 dc。

`cnt atomic.Uint64` 给处理项编号，生成可选的每项 trace 名；它不是业务对象的 ID。`mu` 只围住一次 `stream.Send(res)`；`emu` 围住共享 `errs []error` 的添加和汇合。`wctx` 由 WithCancel 从原始上下文派生，末了 wcancel。`workCh chan Q` 只在 concurrency > 1 时建立，容量同样用 `max(concurrency*2,16)` 的下限规则；`workersStarted` 只在调度线程中增长，首次来消息才启动 worker。每次 worker 任务只是从 workCh 取一条，执行 `processOne`，读到关通道就 return nil，因此不是给每条消息分配一个永久 goroutine 的编码方式。

返回类型随外层有区别。`BidirectionalStream` 固定为 Q → R；流式 RPC 中 R 可以是带成功分支或错误状态的 StreamResponse/StreamLocation。单独的 `HandleBidirectionalStream` 接受 `wrapOK`、`wrapErr` 与 `itemSpanSuffix`，把业务结果与 status 转换为最终 W 后发给流。它允许同一个函数服务多种 RPC，而由此形成的具体响应格式与 span 命名由调用方设计。不能说这一个底层函数自行知道每个 RPC 对应哪个 proto 字段。

### 互相约束的生命周期字段

数据帧和调度器是两层，结构上也没有为每条请求附加一个单独的 Done 通道。共用 ctx 决定大多数工作接受取消，wctx 是接收 Send 失败后的附加取消源；已在内联或 worker 的业务函数不会因捕获到新错误而自行丢弃旧返回，回收仍需要 Wait。可选的 span 因此按条创建并结束，但如果一项失败已经取消流，它可以将错误记到某个 span，而实际最终状态又由相对于其他错误的 ParseError 再表达一次；这不是每种追踪都重复计费，也不能假定所有取消情形恰好只记录每次。

`HandleBidirectionalStream` 另收 `itemSpanSuffix` 用来得到每项的标识，可搭配资源 ID 或业务生成的 span 后缀。它只负责为 span 提供后缀，不用该字符串替代编号或校验请求唯一性。真正的状态类型也取决于 wrapper：在其回调返回成功与失败时，`wrapOK`、`wrapErr` 分别给出不同 payload。重复标识是否会造成观测困难、成功后是否发给客户端，取决于真实业务的生成与序列化，不从此函数签名自动断定。

### 结束时的饥饿与等待问题

dc 的 max(concurrency*2,16) 以及 workCh 的有界性意味着生产接收者不是无限超前。主循环在内联执行时本来也不能立即再派下一项；工作很多但依赖外部的慢回调也会占固定 worker。大并发分支走的是另一条 eg 提交路。上述选择不是把任一参数传近无限就能让每个上游都得到及时回执：即使并发预算很大，Send、输入预取、gRPC 流背压和真实远端仍可能成为制约。观察这三类等待时，应区分“业务执行中的等待”“提交至通道时的等待”“结果在外层流上的等待”，不能用总的 goroutine 数量推测它们分别怎样受限。

### 什么叫做“有序回写”

这里可以给出的准确说法，是 Send 的物理调用被共享互斥量串起来，避免一条流上的多个 goroutine 并发地调同一个 Send 方法。如果“保序”实现还要保证输入 id 对应输出按 id 排序，就需要缓冲、等待前项、延迟完成后项、处理晚到的失败和取消等协议，这些不在这段通用流调度器中。当前综述图标记的是各自角色，而不是在时间轴上把 result i+1 放到 result i 之后。上层如果需要这种输出语义，可由业务 id 或 sequence 自行完成，并且应为阻塞前序时的资源量设限。

### 流结束分类与具体 RPC 约定

每个 handler 的失败对象能否转为 `*status.Status`，影响 processOne 中间的处理：能识别就直接使用，否则解析为 status/error，目的在记录与映射。之后 send 的载荷才决定接收方如何理解它，而不保证服务端把业务 Record 的所有部分都登记在 errs。最终的流级状态和每条错误的内嵌 Status 可能同时存在，先回应一些条目，某次响应写入失败后又取消尾流。读客户端时这三层结果应各自解析，不以某次 Send 失败推断业务已全部回答；也不能因普通条目含状态就推断传输中断。

## 怎么实现的

### 接收与调度：单一读取、多个业务工作者

<figure class="wiki-viz" data-viz="vald-f78-lifecycle" data-kind="timeline-gantt" data-title="流生命周期分量：接收、dc队列、任务worker、锁内Send、Wait收尾"></figure>

接收 goroutine 反复 `stream.Recv()`，将成功数据投到 dc，否则把错误写到 ec。它在投送时还 select done，以离开已经结束或阻塞的流程。dc 满会阻止这次投送继续接数据，但其缓冲也允许后续消息先被读入。接收结束不会等于其他工作立刻结束，主循环也只在之后才选择退出。

主调度循环每次 select `ctx.Done`、`wctx.Done`、`ec` 与 `dc`。正常收到数据就 `dispatch`；一执行 processOne。大于一的分支在需要时启动 workerFn 后把数据送 workCh，workCh 满时这里要等，不会无限制积累输入。非正参数走 `eg.Go(safety.RecoverWithoutPanicFunc(...))`：每项一个组内执行，恢复 panic 后，执行体返回 nil。这条分支没有被两组通道限住数量，尽管 dc 仍有其固定缓冲；已读消息多时可形成高并发活动项。配置为零是取消这个 worker 上限，不是请求数自动为零。

这几种“有序”应分辨：编号是按递增序号分配；生命周期由读、worker 调度、Send 和 Wait 决定；Send 由锁顺序单次调用；输出顺序不由输入序号排序。并发到达完成点的任务竞争 mu，某条 worker 手里还没有拿到锁，下一项成功者可以先发。如果你使用带 StreamResponse 的单条业务错对象，它在流里是一条可定位的响应，不会自动作为一个并发异常结束整个流。

### processOne：业务错误与传输错误分开处理

<figure class="wiki-viz" data-viz="vald-f78-frame-sequence" data-kind="sequence-diagram" data-title="服务端的处理流：Recv筛选错误，processOne与Send的互斥，末尾按组汇合"></figure>

`processOne` 先 defer 捕获其自身 panic 并记录；这不会替整个传输错误提供一个给调用者的成功结果。它取 id，依 trace 是否启用可建该条的 span，再执行 `handle(sctx,data)`，得到 `res,herr`。`herr` 非 nil 时若可作为 status 取出，取该状态；否则调用 `status.ParseError` 以 Internal 为默认并记录描述。有记录需要的 span 时记错误和状态。一些常见的客户端误解类状态（如 InvalidArgument、NotFound）不逐条高喊 Error，其他状态才 log.Error；这并不在返回值分类上删除业务结果。

无论普通业务 error 是什么，代码仍走到 `mu.Lock(); serr := stream.Send(res); mu.Unlock()`。因此一条消息的查无结果可被包装成带 Status 的 R 并交给客户端，而同一个流可继续给后面任务返回 Response。这里不把普通的业务 Error 自动加入全局 errs，也不把它当取消所有工作的原因。反向的限制同样真实：如果业务错误导致没有可安全发送的结果，仍需要外层按类型约定构造响应；底层不替调用者修复 nil 等协议错误，后续实际 Send 错误会按其规则记录并取消。

Send 必须在共享锁里发生：它可能不只是写一个局部字节数组，会进入 gRPC 流对象，不能被多个 worker 同时调。其错误发生时会用 `errors.Wrapf` 增加 stream 序号，然后先在 emu 下把该 err 和一次 ParseError 结果加入 errs；再调用 wcancel。后者不使其他 worker 中途从活动回调被强制打断，只通知主调度和子 ctx 可结束。函数仍等流和组收束。不把一次 Send 错后的每条未发结果都画成成功收到，也不把已发送成功或已经返回的某条业务结果当作撤销成功。

### 关闭通道之前要排空队列

<figure class="wiki-viz" data-viz="vald-f78-send-drain" data-kind="flow-chart" data-title="Send 错或取消后先排空已收项；关闭工作通道再等组汇合"></figure>

在 `ctx.Done`、`wctx.Done` 或 ec 收到错误的分支，代码先用内层非阻塞 select 把 dc 当时仍存在的条目逐项 dispatch，直到空再进 finalize。这不是重新接收已经失败的 gRPC 流，也不保证把后续无限多的输入全部处理完；它处理的是已有队列条目。取消可能使相关业务回调返回错误，但分发动作本身仍尝试交出去，不应因“流挂了”就替当前缓存丢队列。

`finalize(workCh)` 关闭 workCh 如该通道存在，让固定工作者取尽后返回；再 `eg.Wait`，如果组 err 非空便加到共享 errs。关闭 workCh 只对固定 worker 有关系；一内联或不限组的已开启工作不通过该通道，只由组等待处理。最后把 errs 去重、合成为可以转成 gRPC 错误的结果。只有错误有记录或存在启用的 span 时才做那部分返回处理，不能从中猜测已经取消每个通过的响应。

Recv 错误有特判：EOF 不直接记为一条失败，其他会被包装成“BidirectionalStream Recv returned error”并以 log.Error 报告，再扮演流级错误返回。ctx 取消是另一路径；被取消的子任务记录的错误可能并不需要独立重复成外层的每一项，因为最终函数要返回的是流收束状态。这个边界决定了为什么云端能收到几条成功的 StreamLocation 后仍然因为发送或接收失败看到整体错误。

### HandleBidirectionalStream：多类 RPC 的适配器

<figure class="wiki-viz" data-viz="vald-f78-client-side" data-kind="step-machine" data-title="客户端由sendDataProvider与callback驱动；大于一预读保槽，否则逐条交错的控制"></figure>

`HandleBidirectionalStream` 读取 stream.Context()，以相对方提供的方法名/前缀添加顶层 span，然后构造回调传入 `BidirectionalStream`。该回调再次创建可选的条目 span，执行实际 handler。`serr != nil` 时通过错误处理器提取 *status.Status，返回 `wrapErr(st),serr`；成功则返回 `wrapOK(res),nil`。这使底层的每条普通业务 err 被通知到上层，但仍能发送调用者指定的错误响应。若内部 err 无法自然得到，记录层会使用该错误的解析结果；包装器按具体接口定义错误载荷。

分发顺序值/错误值由具体流式 RPC 的生成 API 决定。无需把每个 RPC 都描述成同一个 `HandleBidirectionalStream` 调用，一些直接给 `BidirectionalStream`；本页展示的是它如何复用，如 `StreamInsert` 的例子通过 `wrapOK` 包 Location、`wrapErr` 包 Status。需要知道恰哪个字段成功、哪个是严重报错时，看对应方法和传入的类型，不用一个抽象泛型名替代各方法的协议。

### 客户端驱动器有自己的节奏

`BidirectionalStreamClient` 仍有一个发送执行循环和一个接收 goroutine。它额外区分 `pipelined := concurrency > 1`：大于一给 `resCh` 容量 `max(concurrency*2,16)`，不建 `next`；否则用容量一，并为接收后发送同步信号 next。它构造 `ctx,cancel := context.WithCancel(stream.Context())`，末了 defer cancel；其 returned closure 执行最终收尾。

发送方反复调用 `sendDataProvider()`：若提供者不指示还有数据，关闭发送并等接收者结束；若 stream.Send 失败，也进 finalize 而不是继续无条件投递。接收者在 `safety.RecoverFunc` 中运行并且 Resc/err 分开：正常收到就调用 `callback(res,nil)`，返回 false 会取消；非流水线发送需等 next 放行，保证本轮既有接收又有下一步，而不是持续推进。接收端报错时先清 resCh 中已收响应并逐条 callback，之后按 EOF、Canceled、DeadlineExceeded 归为空成功类或给回调零值与真实错误。这样，最后一个错误记录不会替代真实被收到的结果。

客户端 `finalize` 调用 `CloseSend` 后等 recvDone，从发送错误、关闭错误、接收者结果中选择并 join 非正常结束原因。某些取消环境中读取已返回取消，回调仍可能见过已成功的响应；而取消与 EOF 类归空，业务需要自己按协议语义判断不是简单把正常关闭当做全量业务成功。半关闭 CloseSend 与被取消不同：前者通知不再发送，后者还能影响等待与接收。对于客户端的错误，发送者调用 stream.Context 与 cancel 借来的上下文决定多快退出；服务端则如上另用 wctx 的 Send 失败路径。

## 一次操作里数据怎么变

假设服务端并发为四，客户端先发送四条消息。它们仍可先进 dc，再分给已经或逐步启动的 worker，最多四个业务回调同时运行。第五、第六条可被接收者预取进缓冲，但工作队列很忙时会阻塞在提交处。每条任务拥有序号、可选 span、处理结果与业务错误状态；序号是记账，不拿来对各 worker 的结果排序。工作相互重叠，不代表同一条 gRPC 流有四个 Send 同时在执行。

若中间一条业务回调返回 InvalidArgument，processOne 会将该错误变作流内状态或将普通错误交包装器组织为带错误 status 的输出，并且该条仍参与 Send。一些合法响应在另一条发送成功时到达客户端，普通业务错则根据协议发成状态对象。如果一次真实 Send 出错，errs 记下传输错误和解析状态并调用 wcancel。已经创建的任务仍可收尾，收到但还没派发的条目会被 drain 后派发；工作队列最终关闭，最后返回者按已汇总错误得到结果。已返回的前几条响应不会因最终非 nil 被本页当成被回滚。

若一边输入一边 active count 已达上限，所有固定 worker 都有任务，队列与网络缓存可能满。主循环在 workCh<-data 处等，缓存满时 Recv 的投递也会等待；这就是可观察背压。反过来，把并发参数给零则不再靠这些固定执行槽来限制数量；虽然 dc 仍有缓冲，后台运行任务数可超过其参数对应设想。把“1”不仅仅解释为只接一条消息，它是让处理每项的过程中就不接着执行下一项；缓存仍可以预取。

若前面已有 Send 成功，并发另一条恰好报错，客户端既可能已接到前者也可能尚未消费完，通信结束时错误和响应并非互斥。同一策略还约束读和写的角色：每条业务结果由接收方回送，流对象自身由框架负责不并发写。接收者本身也有取消和 EOF 成类，另一个视角是发送只影响能送出的条目，不保证所有请求最终被接收端处理到哪一步。

## 关键取舍

- **处理并发但发送串行。** 共享流不能同时多次写响应，一个互斥量使调用完整；后台处理能提高重叠，代价是 Send 是 竞争点，顺序是争夺它的结果而非输入序号。不要期待这项设计自动做有序应答协议。
- **每条业务错误可以流内回复，但流级 Send/Recv 失败可以整体终止。** 隔离常规失败使客户端拿到逐条诊断；恢复传输写或收的问题时，最终错误不能全被伪造成成功。实际 RPC 的状态映射由调用方和包装器约定。
- **有界缓冲与固定工作者承载背压。** 三种参数用不同形式，不是固定槽始终存在。并发给零可提升无需此上限的并行度，但预读缓冲仍有限；应用需要明确它发来的独立消息量和是否应当被限，再决定参数。
- **排空已收再做收尾。** 直接在错误的瞬间放弃队列会丢失已经收到的工作；先派后关、等组使结果与取消可解释。代价是终止需等待这些工作收尾，有传输或下游极慢时必须依赖上游的上下文与驱动端配合。

## 边界与常见误解

- **“并发度等于连接数/一次全收到的响应数组”不成立。** 这里控制的是业务处理执行器的并发，参数大于一时启动最多这么多 worker；消息缓存更大。网络连接、backpressure、单次Send由别的层决定，也不保证返回序号连续。
- **“多个 worker 的响应按输入编号递增”不成立。** 只有 cnt 编号和可选 span名递增。Send都在 mu 下发生，但获得锁先后是竞争结果，没有按 id 重排的代码。
- **“processOne 有 err 就向 errs 追加并中断”不成立。** 普通 handler err 被提取或解析为 status用于记录，然后仍执行 Send。Send 错误才直接加 errs 并 wcancel；最终出错与否、以及谁负责包装普通业务错误，是独立合同。
- **“传 concurrency 零会不再处理消息”不成立。** `concurrency <= 0` 用 eg.Go 分支处理每项，不设这个并发上限；一才保证处理路径不重叠，但预读不是同步逐条等待用户确认才接收下一条。
- **“Send 错或 ctx 取消会立刻丢掉 dc 剩余消息”不成立。** 这些退路进入 drain，把已收到但尚未调度者先 dispatch；关的是以后工作的提交入口，不是试图取消已发出的远端操作。
- **“CloseSend 等同 cancel 或等同业务全部成功”不成立。** 客户端 CloseSend 后还要等接收收敛；正常关闭、EOF、取消或 deadline 有自己的归并条件，并且非正常接收错误还可能在之前的回调里被解释出来。收到结束不等于每条预期业务都已回答。
- **“接收者的错误和 Sent 的错误必然各自成为不同外层错误”不成立。** 函数最终会去重、Join、Parse；一个状态可能覆盖或反映合成结果。也不要声称各分项一律保留完整层次，能证实的是普通业务状态处理与流级发送、接收失败有不同分支。
- **“取消或处理中保护会撤销部分业务写入、保证零丢数据”不成立。** 底层只按流接收、回调执行、响应发送及等待组管理；已到远端或有副作用的操作是否回滚、消息是否恰好处理一次，由业务协议与下游能力决定。

## 源码落点

| 路径与符号 | 重点 |
| --- | --- |
| `internal/net/grpc/stream.go` 的 `TypedServerStream`、`TypedClientStream` | 双向收发接口与客户端/服务端泛型回调契约 |
| 同文件 `BidirectionalStream`、`dispatch`、`processOne` | 参数分流、有界接收、锁内 Send、普通错误处理 |
| 同文件 `finalize`、`ec`、`done`、`dc` | 排空、关工作通道、组等待与错误归并 |
| 同文件 `BidirectionalStreamClient` | 发送提供者、回调、pipelined与next节奏及 CloseSend |
| 同文件 `HandleBidirectionalStream` | 复用底层流处理，并通过 wrapOK/wrapErr 映射具体 RPC |
| `internal/net/grpc/stream_test.go` 的 `TestBidirectionalStream_sendFailureDrain`、`TestHandleBidirectionalStream`、`TestBidirectionalStream_ConcurrencyOne` | 发送错误不挂起、含业务错误的流响应、1 并发例子的源码记录 |

## 参考

- [双向流处理实现](https://github.com/vdaas/vald/blob/master/internal/net/grpc/stream.go)
- [流处理、并发及关闭的测试](https://github.com/vdaas/vald/blob/master/internal/net/grpc/stream_test.go)

## 与主核 / AI 的关系

面对边生成边消费的模型服务，吞吐不只来自更多同时运行的推理，还取决于输入被怎样预读、结果怎样串行写出、迟到和取消如何处理。此组件没有让 AI 请求自己更会排错；它给出了一种明确的责任分界：业务回调并行、发送顺序靠锁、单个错误可以是响应载荷，传输层错误需要收流并汇报。若将它用于批量嵌入或异步生成结果的编排，仍应由上层给请求分配业务 ID、遵守输出协议并确认哪些操作允许重复或需要撤销。