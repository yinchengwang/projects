---
project: vald
feature: grpc-range-concurrent-scope
title: "RangeConcurrent 与 RangeSliceConcurrent：先选调用范围，再核对并发、等待和取消"
page_type: feature
schema_version: 2
refs:
  - path: internal/net/grpc/client.go
    symbols: [gRPCClient, connSnapshot, fanOutBatch, Range, RangeConcurrent, OrderedRange, OrderedRangeConcurrent, RangeSliceConcurrent, execOrderedTarget, runTargetSingle, runFanOutBatch, doVoidPolicyTarget, execCallVoid, callVoid, handleExecuteErr]
  - path: internal/net/grpc/client_fan_out_test.go
    symbols: [Test_gRPCClient_FanOut, Test_gRPCClient_RangeSliceConcurrent_and_FastPolicy]
---

# RangeConcurrent 与 RangeSliceConcurrent：先选调用范围，再核对并发、等待和取消

## 先讲个场景

客户端要把一批工作交给多个目标。它首先要确认这次要处理哪些目标和位置，再决定允许多少项同时获得执行额度，最后等已运行的工作结束。若把目标数、请求数量和并发参数看成同一件事，就可能误以为返回 nil 说明每个目标都成功，或者误以为取消一定让远端已经写好的结果消失。

vald 的两个方法都提供并发调用，但读取目标的方式不同。`RangeConcurrent` 从客户端自己的目标快照取值；`RangeSliceConcurrent` 从调用者给的地址表取循环窗口，再在快照里找到相应连接池。同一个并发值在这两个方法里还会走进不同路径。下面把“哪些目标有机会被调用”“哪些结果能返回给上层”“什么时候算结束”分开说明。以下数值示例只用于解释边界，不代表测试测得的工作耗时或系统吞吐。

## 一句话职责

两个方法从目标快照或调用表取出范围，通过最多并发限制控制执行，并在返回前等待已经跟踪的工作结束。前者从客户端目标快照选取范围，后者取地址表的一段并对目标进行存在性筛选。它们不替回调定义远端成功，也不把整个范围变成事务。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f90-launch" data-kind="flow-chart" data-title="入口先选范围与执行策略：目标快照、参数边界和同步调用的末项"></figure>

两个入口都在回调前检查此调用有没有目标。`RangeConcurrent` 取 `snapshot()`，无目标时返回 `ErrGRPCClientConnNotFound("*")`。Slice先看调用者给出的地址表：空表也返回这个错误；若表非空但 `count<=0`，它直接返回 nil，还没进入后面的切片执行。正数量窗口还要在快照中查连接池，因此“窗口非空”不足以说明每项都会调用回调。

即使同一地址出现在快照中，实际连接仍要由连接池取得；找到对象、获准调用、回调返回是不同阶段。两个入口的比较只针对是否有可考虑的目标；是否成功取得连接还要看后续的实际执行。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="vald-f90-bands" data-kind="matrix-grid" data-title="并发度、范围和等待：不同入口的参数不是总任务上限的同义词"></figure>

### 变量、范围与共享连接

`connTarget` 连接地址、连接池 `p` 和熔断句柄入口。快照可以共享连接池对象；目标失效不等于每个调用都新建一条连接。查看 `byAddr` 是否存在只决定 Slice 中该位置是否还有执行机会，后面的 `Get(ctx)` 仍可能失败或阻塞。`fanOutBatch` 则为一次工作池调用保存上下文、回调、目标视图、目标位置 `offset` 和模式；这些字段在 FanOut 返回后才归还清理。

Slice的 `offset` 和 `count` 规定地址表上的位置。以 `[A,B,C,D,E]` 为例，`offset=3,count=3` 对应 D、E、A，`count=6` 被限到五，负偏移先归一。偏低或偏大不是静默改变成功数，也不去除用户表中的重复名字。输入有两个 A，便会按两个位置处理。`concurrency` 单独决定调度路径，不等于窗口宽度，更不是 RPC 已提交的次数。

一次批处理的 `fanOutBatch` 还有独立的连接代次 `connGen`；规模范围中的 `RangeConcurrent` 中间分支也把这值传下去。快照里的目标和池内正在用于请求的连接不是多份可任意替换的副本，对同一目标的并发实际请求、熔断与重试仍可能在策略层重新判断。代码把相关值存进工作对象，是为了用本批发出的上下文和范围处理任务，不是为了锁住共享连接池的全部操作。

池内载体的归还，不代表远端已完成确认。调用者核对一个目标有没有跑过，要看收到有效目标后回调有没有保存结果，不能只看快照含该键、窗口多于零项或者线程复用。这个客户端把目标视图和一次请求关联起来，结果如何使用由每一处回调决定。保存的 `orders` 仅是本次要看的地址序列；填 `snapByAddr` 是为了找池，并没有创建另一份名为连接的图索引。这张表一次只处理一个客户端地址键。快照里存在该键是定位池的条件，并非 Get 已返回可用连接；找到后还有准入、回调确认和操作返回。共享并发参数也不使本方法承诺快照刷新周期或其一致性；连接的使用与具体业务选择独立。本页仅讨论执行前“是否匹配”的检查，不把它叫作索引持久化、结果过滤或完成确认。相同地址可有多项候选，同址调用并不彼此占位隔离；窗口也不规定回调的完成时间或响应顺序。

## 怎么实现的

### 并发为一时，如何调用和筛选

`connSnapshot` 有顺序目标表 `targets`、按地址查池的 `byAddr`，以及随调用传入策略层的 `gen`。`RangeConcurrent` 保存本次取到的目标列表或代次；Slice的窗口来自入参地址表加偏移，地址是否有效则另查快照。

<figure class="wiki-viz" data-viz="vald-f90-scope" data-kind="step-machine" data-title="同一窗口中的候选：有连接的目标进入执行，缺项在串行、限额和池化路径上不同"></figure>

`RangeConcurrent` 在无目标检查之后，并发一直接调用 `Range`。Range 按目标快照顺序调用，其返回通常为 nil，并不把每个目标回调的普通失败都交给调用者。Slice并发一则保留自己的窗口：逐位置查池，缺失项跳过并记录，只有找到池才进入调用；一个可入口目标都没有时，才把连接缺失作为整体返回，不能据此把任何一次成功的回调视为已有保证。有可用候选后，普通回调错误只记入观察，不覆盖返回值。这是两个独立的过滤规则，而非同一串行循环。

### 目标存在性与回调状态

`lookupOrderedTarget` 与 `execOrderedTarget` 都把“是否找到可用池”和“回调的返回是什么”分开。前者找不到池返回 nil，后者便没有目标可调，也返回 nil。Slice并发一另外统计实际进入执行的候选；那次计数不能外推到限额组或工作池，它们没有为调用者带回相同的整体缺失判定。

### 并发限额与取消

`RangeConcurrent` 在并发不为一时，先处理只有一个目标的情况，再处理 `concurrency<=0 || concurrency>=len(targets)`：这是使用工作池的范围。剩余的非一中间值才创建 `errgroup.New(sctx)`，`SetLimit(concurrency)` 后逐目标 `Go`。提交有待使用的额度，等待额度时不代表已运行；`eg.Wait` 等的是已接纳的工作。目标函数拿到的是 `doVoidPolicyTarget` 的返回，不直接拿回调的返回。无附加策略时，这条链经 `execCallVoid`、`callVoid`、`handleExecuteErr`，把普通回调错误作为包装后的 `rpcCallFailedError` 返回，连接获取与策略也可能报错。限额组把取消和超时类返回保留给任务组，其余错误在线程包装处变成 nil；因此普通错误可能在这次包装前就已触发组取消，不能读成“普通失败一律不会改变其他任务”。即使回调没有运行，组也可能收到错误。

<figure class="wiki-viz" data-viz="vald-f90-await" data-kind="sequence-diagram" data-title="默认批处理：runFanOutBatch 同步派发整批，WorkPool 等待后归还载体"></figure>

Slice的中间限额用同样构造的组，每个目标先经 `execOrderedTarget`：先调用 `lookupOrderedTarget`，找不到可用池便返回 nil；找到后执行策略并返回其错误。`execOrderedTarget` 记录该错误到地址 span，随后仍返回 nil，因此这个分支此时的普通策略或回调错误不递交给组，组不因它进入取消；此前准入取消导致的 `Go` 未接纳则是另一回事。

### 工作池分配索引与末项

工作池分支在目标数或窗口宽度已经大于并发参数时启用。**不足一项与占满窗口也使用这个调度路径，不能读为“开无限新线程”。** `runFanOutBatch` 从对象池取 `fanOutBatch`，向 `g.workers.FanOut` 提交一组长度的索引，再同步等待；引擎可能让一个索引由调用路径直接处理。`runAt` 按模式取目标：RangeConc用 `targets[i]`，Slice用环切后的地址再查 `byAddr`。存在性缺失时，`runAt` 记录池无效提示并跳过。策略或回调的错误在该路径通常记录到 span；工作池本身返回的准入错误才由外层记录并返回。

### 完成与返回码不是一项证据

<figure class="wiki-viz" data-viz="vald-f90-stop" data-kind="flow-chart" data-title="取消与返回码的层次：任务经包装到组、等待与最终错误筛选各有边界"></figure>

不是所有普通业务错误都被过滤。`RangeConcurrent` 的中间分支中，无策略回调失败可以经 `doVoidPolicyTarget` 返回并触发组取消；Slice的 `execOrderedTarget` 则在返回任务前丢掉策略错误，普通回调错误不以此路径递交。有熔断、退避或解析器等选项时，还要沿具体分支看实际返回值，不把无策略简化路径的结果外推到全部配置。

业务通过上下文控制的取消，会传到实际执行的目标函数。组在请求内部又派生上下文，组需要等已接纳的任务，普通错误进入组后有可触发取消的路径。若回调忽略 ctx，或另起未等待的后台任务，`Wait` 只能等自己已跟踪的调用返回，不能强迫它们退出。处理完请求、得到错误和撤回了远端写入是不同事实。把等待理解为结束的依据，还需分清范围里哪些索引真的提交给执行函数，哪些因参数边界或组取消没有接纳；两者的接触面不同。

Slice只有一项并发时若存在可用目标，直接 `execOrderedTarget`；只查到一个池并不能证明单目标回调成功。它的中间限额也用 `SetLimit` 与 Go 等待，但全未查到池未必让 `Wait` 返回错误；同一把限额组也会在并发已到达宽度时改用 `runOrderedSingle` 或 `runFanOutBatch`。工作池使用 locals 的索引，并不创建另一套用户目标表；没有给 fanOutBatch 设置 `snapTargets` 的 Slice从调用者地址序列和 `offset` 取位置。这里要区分调度失败、RPC 策略失败和业务响应失败，不能把三项算作同一层。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="vald-f90-boundaries" data-kind="curve-plot" data-title="地址环中的偏移与窗口：候选位置、缺口以及去重成败不由 count 保证"></figure>

假设地址表为 C、D、E、A，E 在快照里没有有效连接池，窗口覆盖四项、并发为二。客户端先算回归一后的偏移和数量，根据并发选择组执行；E 查不到池时不调用它的回调，C、D、A 可以成为候选。若回调返回普通业务错，RangeConcurrent的中间组可能先因它取消，同伴已在等待额度的 Go 可以不再运行；Slice中间分支由 `execOrderedTarget` 屏蔽普通策略错误，不会仅因这个返回触发组取消。即使前者最终包装只交出某个特定类型的错误，也不能把已有取消当作没发生。这次范围最终返回与否，不能代替逐目标结果检查。

若一个目标没有执行，不能把其上当作成功写入的样本：先查自己回调是否有开始、退出或结果记录，再查任务是否因连接获取、上下文取消或调度没结束而被跳过。若业务要统计所有成功份数，就应为每一份成功约定可生成的唯一记录，再把它们聚合；客户端只给回本次调用返回的状态，不会从你收集的成功数和副本参数一路推算出写入是否持久。调用不可回放的单次写请求时，最好检查这项是否允许重发、怎样识别重复，并保存足够的结果记录；本页的范围接口不替你做这些策略。

如果数量为零，则直接返回；若表本身为空，则先返回连接缺失。若并发为一，Slice进入自己的候选循环而不转Range；若并发参数大于等于窗口宽度，则使用池化分支。各分支先后和范围筛选不同，所以即使输入地址表相同，也不能把nil等同于“没有调用过任何目标”。业务要确认没有重复写入，须处理回调重试、同址多位置以及多个客户端同时触达同一远端的情形。对错误来源也要保留现场：回调已返回的失败、组取消后没有继续运行的用户代码、未取得目标的任务和没有发 RPC 的情况，应由业务日志或观测分别记录。

## 关键取舍

- **范围与并发分别决定。** `count` 限制环切宽度，`concurrency` 控制如何分配和执行。传入地址表是 Slice的候选序列，不保证是快照里的有效目标；RangeConc则直接取快照值。调度范围不等于可发请求的数量。
- **保留特定错误与同步等待，不膨胀成一个全业务回执。** 本地调用可筛掉回调错误；策略、连接池和异常恢复能避开大部分批量失败。需要阅读每项的观察或业务保存结果。客户端仅协调派发与返回，不替用户维护跨节点事务和幂等。
- **源里分别处理缺失目标。** Slice的并发一与组分支、工作池的筛选方式不同。业务对“没成功”“没执行”“没找到池”须有不同的观测，不能强行把本页几个分支合为一条统一错误保证。

## 边界与常见误解

- **“并发一总是走Range，count非正或目标很多就每项必定调用”不成立。** Slice单并发保留自身循环，并在没有可用候选时返回 NotFound；工作池分支不新造等于范围宽度的 goroutine。即使有该数量的候选，也会因连接、取消和调度而未执行到回调。
- **“nil表示全部成功，error表示所有目标都失败”不成立。** 普通业务或策略错误可能被交给组，也可能在包装点过滤或在返回前屏蔽。无额外策略时，`RangeConcurrent` 的普通失败可能先取消同伴，却因包装只保留某类错误而最终返回 nil；Slice中间分支会屏蔽策略错误，但调用前仍可能因已有取消而没有接纳任务。整体 NotFound 还需核对入口、空/无候选等情形，不能直接等同某个目标的结果。
- **“返回时全部远端写入均已完成，取消将使所作修改撤销”不成立。** Wait收束已接纳的任务；已离开本地调用栈或独立提交的远端写入、没有等待的后台任务不由本层保证撤销。函数参数 concurrency 也不承诺独立的上下文传播策略。
- **“工作池按地址去重，count多于地址表就重复调度整轮”不成立。** count先 capped；地址表重复也可按多个位置处理。引擎的索引去重只服务一次批次索引，不能替用户表去重。
- **“Slice一定保留循环顺序完成，普通业务失败不会影响范围”不成立。** 窗口给位置，不等于结果顺序。并发一本身是串行，但上下文早已取消也可使调用失败，限额组会在接纳前观察取消。中间分支的策略普通错误不递交给组；RangeConcurrent的中间分支则可能按普通错误取消同伴，是否返回还要核对包装层。这类结论限本页源码分支，不把独立工作池也当成同一种调度。

## 源码落点

| 路径与符号 | 关联 |
| --- | --- |
| `internal/net/grpc/client.go` 的 `Range`、`RangeConcurrent`、`RangeSliceConcurrent` | 快照与窗口、并发路径、返回 |
| 同文件 `execOrderedTarget`、`runTargetSingle`、`runFanOutBatch` | 缺项检查、目标执行与批处理 |
| 同文件 `lookupOrderedTarget`、`doVoidPolicyTarget`、`execCallVoid`、`handleExecuteErr` | 缺项筛选、下层策略和错误的包装点 |
| `internal/net/grpc/client_fan_out_test.go` 的 `Test_gRPCClient_RangeSliceConcurrent_and_FastPolicy` | 环切、并发一和限额的源码测试 |

## 参考

- [gRPC客户端范围、并发与批处理实现](https://github.com/vdaas/vald/blob/master/internal/net/grpc/client.go)
- [RangeSliceConcurrent 环切和并发测试](https://github.com/vdaas/vald/blob/master/internal/net/grpc/client_fan_out_test.go)

## 与主核 / AI 的关系

把批量检索或模型请求发给多个服务时，可以借鉴的是：将目标窗口、并发预算和结果确认分开，人为取消与等待结束都不能当成整个业务的回滚。一个节点失败、工作未执行或某次写入结果不确定，需要不同证据。同步结束也可让用户决定何时继续下一次更新；客户端范围管理本身并不保证模型结果更准、向量召回更高，跨服务写入的幂等和一致性仍需另行设计。
