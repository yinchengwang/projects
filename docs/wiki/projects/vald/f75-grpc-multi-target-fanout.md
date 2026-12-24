---
project: vald
feature: grpc-multi-target-fanout
title: "gRPC 多目标客户端与扇形广播：地址快照、并发预算、每目标的回调与分层错误"
page_type: feature
schema_version: 2
refs:
  - path: internal/net/grpc/client.go
    symbols: [Client, gRPCClient, New, StartConnectionMonitor, fanOutBatch, runFanOutBatch, Range, RangeConcurrent, OrderedRange, OrderedRangeConcurrent, RangeSliceConcurrent, Do, RoundRobin, runAt]
  - path: internal/sync/errgroup/worker.go
    symbols: [WorkerPool, FanOut]
  - path: internal/net/grpc/client_fan_out_test.go
    symbols: [Test_gRPCClient_FanOut, Test_gRPCClient_RangeSliceConcurrent_and_FastPolicy]
---

# gRPC 多目标客户端与扇形广播

## 先讲个场景

网关手里不是一条 agent 连接，而是一组地址。有些操作只需对一个地址调用；有些查询或索引操作希望多个目标都收到执行要求；选择其他目标顺序或一次只访问部分地址，又需要由 caller 自己决定。此时很容易直接说成“广播给每个 agent，然后汇总错误”，但这会遮住实际协议：谁选定目标，谁发 RPC，一个 callback 的业务错误是否被返回，多个目标如何并行又怎么等待。

`internal/net/grpc` 给这些用法提供了共享对象。`Do` 对一个地址执行 RPC 回调，`Range` 遍历当前连接目标，`RangeConcurrent` 在这之上加并发预算，`OrderedRange` 按给定的地址表决定次序，切片变体再增加在哪里开始、处理几项。多条业务 RPC 可能在本层专门实现一些第一成功即停的分支；那是各自的协议。不是每个 `RangeConcurrent` 都会自动变成投票，也不是每个目标失败都会聚合到函数返回值里。

## 一句话职责

`gRPCClient` 按地址维护可调用连接池和目标快照，向调用方提供选中单地址、遍历目标、按指定顺序遍历及带并发上限的回调接口。单次回调的 error、覆盖的目标范围和最终函数返回的 error 各由对应方法的条件决定。

<figure class="wiki-viz" data-viz="vald-f75-arch" data-kind="arch-layers" data-title="gRPC 多目标客户端：共享目标池、地址快照与调用回调是不同层"></figure>

## 机制是什么

## 数据结构长什么样

<figure class="wiki-viz" data-viz="vald-f75-unbounded-worker" data-kind="step-machine" data-title="WorkerPool.FanOut：按索引分派不同任务，末项由调用方执行，其余由工作槽处理"></figure>

`gRPCClient` 存有 `name`、`addrs map[string]struct{}`、`conns sync.Map[string,pool.Conn]`，以及 `targetsSnap atomic.Pointer[connSnapshot]` 和 `snapMu`。`addrs` 是配置的地址集合，`conns` 是地址到当前连接池的映射。`connSnapshot` 既有 `byAddr map[string]*connTarget`，又有同一目标集合的有序 `targets []*connTarget` 和 `gen` 编号。`connTarget` 指向 `pool.Conn` 的一个条目、地址和其可能的断路器句柄；快照借用它来选中目标池，不表示每次访问都会重新创建池。

`fanOutBatch` 是并发批次的载体，字段包括 `g`、请求 `ctx`、回调 `f`、绑定到索引的 `runFn`、`snapTargets`、`snapByAddr`、`connGen`、`mode`、偏移与最后索引。`mode` 是 `fanOutModeTargets`、`fanOutModeOrdered` 或 `fanOutModeSlice`，决定索引如何转成目标地址。`fanOutBatchPool` 是复用内存的 `sync.Pool`，发的仍是局部的执行批，不是全局排队。`workerPool.FanOut` 会在准备阶段调用 `putFanOutBatch`，同时先清掉请求引用、切片和当前回调，防止这些引用在池中常驻。这个池是复用载体，不能说成为每个 agent 长期存一份响应。

`Client` 的接口另外声明 `RangeSliceConcurrent(ctx, addrs, offset, count, concurrency, f)`、`Do`、`RoundRobin`、`GetDialOption`、`GetCallOption`、`Close` 等。`range` 系的回调都接收具体 `addr` 和一个 `*ClientConn`；实际从池取得一个可供这次 RPC 使用的响应回调。不是所有方法都接收同一份 `addrs` 输入：Ordered 与 Slice 分别依赖顺序表与原始变量表，No-order Range 则跟随客户端快照。这个接口上的 Shape 说明调用者可决定的目标范围，而不承诺对每个目标分别启动新连接池。

回调的多重签名也定义了桥接方式。单调用 `Do` 的回调返 `(any,error)`；遍历的 `Range` 类返 `error`。后者走 `doVoidPolicyTarget`，允许采用没有返回值的快速实现；前者返回 data。`RoundRobin` 是另一个跨连接选择方法，与 `RangeConcurrent` 遍历后执行各自回调并不相同。本层给遍历方法存每个地址的执行状态，不给自动业务聚合提供独立的响应数组；聚合在其他方法或上层完成。

`getFanOutBatch` 可从同步池取得或分配。`runFanOutBatch` 将 g、请求上下文、回调、快照、代号、偏移、计数与模式绑到批次上，再交给 `g.workers.FanOut(g.eg, count, b.runFn)`。此时使用共享 errgroup 和 workers 设施，最后归还批次记载。这里传递的多个 `count` 与 `len(targets)` 分别约束分派和遍历，非每项手动造一个新的 `fanOutBatch`。

在回调内部，`doVoidPolicyTarget` 用 `g.executeRPC` 之类的底层分支取一个满足此次需要的数据回调。调用方提供的 `ctx` 决定取消和截止，策略根据具体失败另行决定是否重试；遍历已完成派发绝不等于各目标的内部重试也已全部结束。`RoundRobin` 与遍历方法虽然有相似的地址回调形式，但只需选择一个实例并等待成功返回或结束；它自己累计 `rrIdx` 和描述的回退逻辑，与并行覆盖一批目标的并发预算分开。

## 怎么实现的

### 地址是否进入执行：先在前置检查里定下来

`g.snapshot()` 得到本次可用的 `connSnapshot`。`Range`、`OrderedRange` 和并发方法在开头的空检查，如果快照或 targets 为空，就返回 `ErrGRPCClientConnNotFound("*")`。`Range` 沿快照现有 targets 逐个调用，不接收另一份目标次序。`OrderedRange` 的 `orders` 是待遍历地址序列，查 `snap.byAddr[addr]` 得到连接目标；缺的地址或 nil 连接池会记进 `g.crl` 请求重连并跳过。全部缺失或无效时返回连接未找到，不能以为它会给每个 missing 地址额外发起一次默认连接。

`Do` 也先读快照、按确切地址找目标。没有该地址时记录 `crl` 并立即返回 `ErrGRPCClientConnNotFound(addr)`。有目标时进入带连接选择、策略和回调的分支。快照保证的是本次使用哪一个目标集合及后续检查所用的编号；它不代表把 gRPC 远端的所有状态、连接器内部槽位或既有网络流强改成不变。`gen` 会被断路器等缓存检查用到，当前已断开的池更新不应被旧快照当作新对象。具体底层连接健康与真正的 RPC 结果仍由池和远端决定。

### 并发方法按不同区间分派

<figure class="wiki-viz" data-viz="vald-f75-range-concurrent" data-kind="sequence-diagram" data-title="有界 RangeConcurrent：同一快照中的任务用 errgroup 限并发，逐目标独立回调，再 Wait"></figure>

`RangeConcurrent(ctx, concurrency, f)` 先取快照，空集合报错，再判断具体分支。`concurrency == 1` 调到 `Range`，即按快照遍历、依次调用；只有单个目标且不是一的情形也能直接 `runTargetSingle`，用本批次的路径返回 nil。代码当 `concurrency <= 0 || concurrency >= len(targets)` 使用复用的 fanOutBatch，交给共享 worker pool。因此并发参数是几个实际不同的调度决策，非一个简单除数的公式：例如传入零在这样分支仍可并发，并不会遍历零个地址。

处在中间时，它用 `errgroup.New(sctx)` 创建组并 `eg.SetLimit(concurrency)`，然后为 targets 中的每个目标投递 `eg.Go`。任务主体用 `safety.RecoverFunc` 包起来，在独立的子地址 span 下调用 `doVoidPolicyTarget`；回调返回错误则记录到该地址 span。直接回给 errgroup 的条件是收到的错误同时含 `context.Canceled` 或 `context.DeadlineExceeded`，其他普通错误按这一路径转换后不直接累加入 eg。`eg.Wait()` 等已启动任务，错误会再记到外层 span；只有此类组错误包含 `ErrGRPCClientConnNotFound("*")` 时才从当前函数返回，否则路由到返回 nil。

这里的并发上限约束同时执行的回调，不等于每个目标各有一条长期专用的 gRPC 连接。WorkerPool 分支中 `n>1` 索引会分到工作槽，最后索引由调用线程直接执行，空闲槽复用与新开槽、提交等细节由该池实现。`FanOut` 的目标是一次同步返回前排它自己发出的任务；它使用共享执行设施并不把调用线程变成可以忽视的超限请求。也不能只用方法名字证明整个批次的每个 RPC 都一定恰好发一次，调度、取消、缺失目标、实际连接错误都要在各自层次解释。

### OrderedRange 与 RangeSliceConcurrent 的不同执行范围

<figure class="wiki-viz" data-viz="vald-f75-fan-branch" data-kind="flow-chart" data-title="Range / OrderedRange 与并发分支：目标范围、次序和返回值的区别"></figure>

`OrderedRange` 使用指定 `orders` 逐个找目标；当有可执行目标时调用策略回调，即使业务 callback 返回 error，代码通常仍继续后一地址。对 observable 错误，有 span 时记录 nonnil 结果；累计 error 并最终返回的条件很窄，包括连接未找到，不能概括成“所有回调错误都汇总并返回”。没有一个可运行目标则返回连接未找到。方法签名的 err 因而更接近执行覆盖/调用框架错误，不是业务判定的完整列表。`OrderedRangeConcurrent` 的单个顺序项和并发组采用不同的快路径，仍读快照。调用者只有成功了才对照 callback 的额外记录判断某目标是否产生效果。

`RangeSliceConcurrent(ctx, addrs, offset, count, concurrency, f)` 对 `count` 先限制不超过 `len(addrs)`，非正值返回 nil；对 `offset` 取模并补到非负。空地址表报 NotFound，若已有地址但 count 非正则不会再有其他执行。切片从 offset 开始，到长度末尾跨回开头，但**不复制旋转后的地址数组**。`concurrency == 1` 自建循环按每个 idx 查找目标并调回调；缺失或无效的连接池跳过，完全无可用目标报 NotFound。中间并发度用组与额度递交；并发不小于 count 或非正，则用 slice 模式的 fanOutBatch，`runAt` 用 offset+i 并回绕取地址。注意这类参数是节点列表的位置索引，与同一方法处理整个索引文档的另一种 API 不同。

### 快照读取和本轮执行

`connSnapshot` 在逻辑上是目标顺序和地址索引的共同版本。哪些目标可以尝试并作为本次的候选集由它确定；`Do` 并不重新遍历所有目标，Fast Range 依快照顺序启动。底层连接池可能因后台健康检测、并发回调或其他请求动态改变，快照内目标对象被保留并不等于其连接内容不可变。两种现实需区分：不是为了把目标列表冻结，就阻止 gRPC 的连接池健康或重试工作。执行方在合适的策略点和池边界会对可用性做实际判断，而且调用错误还要由上层读取。

## 一次操作里数据怎么变

假设快照已有甲、乙、丙三个目标，操作发给三个地址。单独 `Do` 只选定其中一个，不回退其他。`Range` 按快照逐个执行。如果 `RangeConcurrent` 的 concurrency 为二，即进入 errgroup 分支，最多两个目标回调同时处于活动；子任务的工作和回调返回值进入该目标此次执行，等全部已提交任务的 Wait 出来。某个普通业务错误被记到地址 span，并可能让该次回调没有产生业务变化，但函数并不把它当作要取消整组的通用信号。取消或超时才是这条路径会返给组并可能影响等待的情形。

若一次 `OrderedRange` 传递乙、甲、缺丁，三个候选只有两个落入已有连接目标。缺丁会写入重连请求，但不会进入另一个替换目标的 RPC；乙先收回调，再甲收回调。若乙的 callback 返回普通错，当前方法仍可能处理甲另外观察它，返回层面的策略却可能只保留特定错误种类。`RangeSliceConcurrent` 则在四节点快照节点表上从负偏移归一化后取有界循环段，超过末尾返回开头，最终 Name 序列是位置对应的子集而不是改掉原数组。此处在真正回调期间仍要查该地址池是否可执行。

`RoundRobin` 是另一个跨连接选择方法：它计算递增的 `rrIdx` 作为起点，在一轮里轮询可用实例，遇错可看是否可重试并继续。它不像遍历方法那样对每个候选发出并行回调，所以也不能直接用这里的并发预算图解释它。大批量并发的结果没有落到这里的 response 数组；本层只统一执行目标回调。由网关或上层决定怎样合并索引变更、合并响应或对应槽位数。

### 地址、可调用性和批量数据的目标不同

这些接口不只保存地址，还把按地址的路由交给底层回调。§2 的 `connSnapshot` 与 `connTarget` 让一个调用来得及知道自己使用的是哪个连接池对象；`doVoidPolicyTarget` 在实际接收数据和错误后，以对应池、地址和编号运行。`bo` 与 `cb` 是退避与熔断策略，`cbResolver` 可将断路器的句柄与地址、方法、池编号对齐。批处理的结束并不把小地址 span 取消规则合并到上层业务中。这里的快照与上一页的动态过滤器所用 map、引用计数具有不同结构，不能只因都称为目标池就把一套老化策略搬到 gRPC 多目标客户端。

`New` 把默认选项和传入的选项应用在 gRPCClient，构建默认 dial 选项，注册它的连接退避与最小连接时长，之后复制默认 call options。注入的 policy 对象如果支持缓存接口，就会另外保留解析器。`StartConnectionMonitor` 另外管理首次连接、健康检查和池重平衡，并保存用于停止的 cancel；它不是 `New` 时就已经让全部端点可达。`g.eg` 与后台 workers、按地址回退策略、manager 任务均有自己的作用域，所以若在一个结构性遍历里看到 nil 的 RPC 结果，应先判断调用是否找到了地址和目标池，再判断连接或远端返回。

### 长查流和普通并发回调的边界

`Range`、`RangeConcurrent` 与它们的 Ordered、Slice 对应方法均用于一次发到若干目标。`Stream` 名称的协议通常是另一条 gRPC 流，它不由此泛型遍历自动变成每个节点都在持续打开一条流。另一方面，`Do` 的 callback 返回值在单目标访问上是调用者能用的 `data`，遍历类 `f` 通常只看 err，退而把真实结果保存在外面自己的共享结构。要让批量命令收集每目标返回值，需要在上层准确写入对应位置或取消/完成记录；这是 vald 多个 RPC handler 自己再编排的职责，而不是这里由泛型 `RangeConcurrent` 自动保证。

在一批操作之后，调用者保留哪些数据取决于自己怎么取。`Do` 通过返回值可以取得单个目标回调给出的 data；遍历回调不把每个结果自动装进指定容器。若上层 RPC 需要收集多条结果或计数，会另外在 handler 分配结果位置与错误列表，据此判部分成功。本层的 `Range` 只覆盖实际调用动作，而不是替代其他系统的聚合、去重或业务 commit。

## 关键取舍

- **遍历方法和单地址方法分开。** 单个 Do 语义清晰，业务在它外面做投票、广播或校验。遍历批量通过共享快照统一覆盖，保留可配置并发和复用，不必每处手写错误与恢复逻辑。不同方法的错误政策不完全一致，所以读懂返回值仍然必要。
- **用 WorkerPool 或 errgroup 限并发由代码分支决定。** 中间区间走临时 errgroup 上限；大并发预算走复用的 WorkerPool，保留尾项 inline 与共享空闲槽。可以节省重复创建调度的成本，并发数却不是每条物理连接的配置，总在途仍受远端 RPC 和取消影响。
- **目标快照与连接池、新连接相互区分。** 保证本批次使用一组目标对象，避免并发遍历读到零散 map；池内哪些槽健康、何时替换，由连接与回调处理。不能据快照来源就排除所有网络失败。
- **明确顺序接口与默认无序快照。** 调方可提供 orders 或 offset，随意获取目标仍以 map→snapshot 决定。这个差别支撑进度、偏重或按拓扑等上层策略，不能仅按输入地址数组排列结果。

## 边界与常见误解

- **“一个 RangeConcurrent 错误返回值就是每个目标服务错误的完整并集”不成立。** 循环回调一般错误先写 span；有界组路径明确只给 eg 回传 context 取消/超时，最终仅某些连接未找到情况从方法返回；无法据此说错误都漏了或都聚合了。
- **“OrderedRange 的 callback 一出错就停止后续目标”不成立。** 当前代码对一般回调 err 只记结果和 span，再遍历下一地址；因为该层不立即 return。另一些专门 RPC 可能在聚合器决定足够后停止，它不属于这个通用 loop。
- **“把 concurrency 设为零就是串行化或禁止调用”不成立。** 有界小中间区间才用 SetLimit，零或负值在这里走上限较大的 WorkerPool 分支（若目标数量符合），不是零预算。一才显式调用 Range 的串行路径。
- **“RangeConcurrent 无地址时返回的是普通的 nil 成功”不成立。** 无快照或无 targets 走连接未找到的返回。相反，RangeSliceConcurrent 有地址但 count <=0会直接正常返回，区别于空 addrs 的错误；两个零条件不合并成同一句话。
- **“引用地址切片会造成负偏移 panic”不成立。** count 过总长归到 n，offset 先 `% n` 再对负结果补 n；循环访问的索引会回绕到开头。工具实际不复制旋转数组，所以外界的原数组与后续本地读取要区分。
- **“大并发预算下没有任何线程或资源成本”不成立。** WorkerPool 会有工作槽与直接提交，复用的是批对象与执行设施，不表示共享快照像无锁缓存读到永远最新。任一期间调度失败或取消仍能影响未提交工作；对象放进 sync.Pool 并不保证每次再次访问都得到同一个对象。
- **“广播与 RoundRobin 都循环试着取第一个成功”不成立。** Range 类把一目标回调作为要处理的工作，尚未接到上层选择成功策略；RoundRobin 是另一实现，有自己的水位、重试资格、断路器和起始地址。客户端该处没有把二者写成一个相同的错误汇总器。
- **“单单看 FanOut 调用就等于实测了最大并发”不成立。** 源码有各级 gate 与提交分支，测试中有计数检验的设计，但本页不但没有运行它们，还不把某个测试标题用来替代本地代码的每种分支情况。

## 源码落点

| 源码与符号 | 关注点 |
| --- | --- |
| `internal/net/grpc/client.go` 的 `Client`、`gRPCClient`、`connSnapshot`、`fanOutBatch` | 多目标接口、快照和批次数据布局 |
| 同文件 `Range`、`RangeConcurrent`、`OrderedRange`、`OrderedRangeConcurrent` | 代理、限流、目标选择与实际返回处理 |
| 同文件 `RangeSliceConcurrent`、`runAt` | 偏移回绕、计数边界、各模式按索引取目标 |
| 同文件 `Do`、`RoundRobin` | 单目标与另一些跨连接选择方法 |
| `internal/sync/errgroup/worker.go` 的 `FanOut` | 尾项 inline、辅助 worker 和等待使其自提交工作完成 |
| `internal/net/grpc/client_fan_out_test.go` 的 `Test_gRPCClient_FanOut` | 并发、缺失地址和恢复分支的既有设计例子 |

## 参考

- [多目标 gRPC 客户端](https://github.com/vdaas/vald/blob/master/internal/net/grpc/client.go)
- [WorkerPool 并发派发](https://github.com/vdaas/vald/blob/master/internal/sync/errgroup/worker.go)
- [扇形广播测试](https://github.com/vdaas/vald/blob/master/internal/net/grpc/client_fan_out_test.go)

## 与主核 / AI 的关系

把检索或推理请求发向多副本时，“请求发给了哪些节点”与“业务比较了哪些返回值”是两份证据。此包负责中间那层目标选择和 RPC 回调调度，不替上层选多数、取最佳或确认每个副本都更新完成。多模型并行推理同样需要这种分离：下层限制并发和传播取消，上层才记录结果、容错与决定继续。若把本页的方法当成已完成的语义聚合器，就会漏看最终错误筛选与每目标结果分别保存的要求。