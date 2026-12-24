---
project: vald
feature: worker-task-loop-and-limits
title: "worker 任务循环与并发上限：Dispatch 入队、缓冲与预算分别在什么位置发生"
page_type: feature
schema_version: 2
refs:
  - path: internal/worker/worker.go
    symbols: [JobFunc, Worker, worker, New, Start, startJobLoop, Pause, Resume, IsRunning, Len, TotalRequested, TotalCompleted, Dispatch]
  - path: internal/worker/worker_option.go
    symbols: [Option, defaultWorkerOpts, WithName, WithLimitation, WithErrGroup, WithQueueOption]
  - path: internal/worker/queue.go
    symbols: [Queue, queue, NewQueue, Start, isRunning, Push, Pop, Len]
  - path: internal/worker/queue_option.go
    symbols: [QueueOption, defaultQueueOpts, WithQueueBuffer, WithQueueErrGroup, WithQueueCheckDuration]
  - path: internal/worker/worker_test.go
    symbols: [Test_worker_Pause, Test_worker_Resume, Test_worker_IsRunning, Test_worker_TotalCompleted]
  - path: internal/worker/queue_test.go
    symbols: [TestNewQueue, TestQueue_Start_notRunningAfterStop, TestQueue_Push_afterStop, TestQueue_Push_concurrentStop]
---

# worker 任务循环与并发上限

## 先讲个场景

后台队列收到一条要稍后执行的作业。提交者很在意调用何时返回、队列满时会不会堵住、是否真的启动了一个 goroutine，以及暂停后该条工作会被丢还是会留下。任务运行后，提交时的函数可能失败，读者要能从另外一条错误通道收到，而不要误读为提交失败。另有一个名字同样是 Worker 的缓存池，它在另一套机制中复用 goroutine，并没有沿用这里的任务接口。

在本包中，`worker.Worker` 面对的是 `Dispatch(ctx,JobFunc)`。队列缓冲决定输入接纳，`startJobLoop` 决定从队列取出后取得多少个并发名额，Worker 的运行状态和内部 goroutine 是否真的退出则不是同一个事实。下面从对象结构到提交、取槽、失败和停止依次展开，区别被允许运行、已经取得工作与真正完成的时刻，以免将后台执行误解为同步调用。

## 一句话职责

`worker.Worker` 把提交的 `JobFunc` 放入自己的 `Queue`，再由 `startJobLoop` 按 limitation 取得运行名额、弹出作业并放到受限 errgroup 中运行。队列缓冲区控制输入占位，Worker 的 Pause 和 Resume 仅改变 Dispatch 的放行判断，运行上下文结束负责停止循环。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f86-objects" data-kind="struct-layout" data-title="Worker 有队列与状态，WorkerPool 是空闲槽缓存"></figure>

`jobfunc(context.Context) error` 是作业体的接口形式，任务结果可包含错误，但没有结果值的返回字段。`Dispatch` 中因未运行或入队失败返回的错误是调用层是否被接受的反馈；进入循环后的函数错误随后从运行侧错误通道报告，不能用同一次 Dispatch 返回值替代这种异步反馈。需要最终结果或数据时，业务函数自己安排保存位置和完成交流，不能指望这个接口传递一个通用返回值。

`worker` 有名为 running 的原子布尔状态、共享 errgroup、Queue、名称、qopts、限额和两项计数。`New` 先应用用于定义 Worker 的选项，然后设置初始状态为 false，用共享 errgroup 创建 Queue，把 limitation 作为 Queue 的 buffer，再追加 `WithQueueOption` 传入的项。`WithLimitation(limit)` 只有值正时才设定，默认是十；非正选项不会变成无限，也不会清除先前的合法选择。`WithQueueBuffer` 的规则相似：大于零才覆盖默认十。所以二者虽然初始值一样，并非同一个配置，调用者可以设一个而保持另一个的默认生效。

`qopts` 是创建队列时追加的选项；队列另外记住缓冲、运行布尔、inCh/outCh、自己内部的 qLen 与 qcdur，没有公开的 Worker 暂停字段进入 Queue 的七参数内部状态。启动时 worker.Start 先启动 queue，再启动 job loop，然后才在 worker.running 写 true。因此在这几步的具体时序里，正在队列有运行活动、Dispatch 尚未被允许这一状态正常存在。尝试启动一个已运行的 worker 会返回已运行错误；但 Pause 写 false 的现象不等于 Queue 被停止，不应仅凭布尔值判断另一端是否仍有并发活动。

## 数据结构长什么样

### 队列输入、进程内积存与输出

<figure class="wiki-viz" data-viz="vald-f86-queue" data-kind="step-machine" data-title="Queue 三段与停止：inCh 接收入队，队列协程中转，outCh 供给调用者"></figure>

公开 `Queue` 接口含 Start、Push、Pop、Len。实现 `queue` 创建 `inCh chan JobFunc`，容量是可指定的 buffer，另建容量一的 `outCh` 与控制协程。inCh 接收 Push 的投递，outCh 是 Pop 能即时接收的一枚运行候选。中间还有 `s []JobFunc`，为控制协程自己暂存的待输出切片，初始容量为 buffer；这是生产者与消费者之间的中转，不是说 `len(s)` 总是同时代表整个队列的所有存储，也不能加上 inCh 的长度和 s 就随意得到永远一致的持久任务账本。

控制端 select 尝试一段时间传送下一项或接收新的、或收到 ticker，然后更新原子 qLen 为 `len(s)`。向 outCh 派发的分支设有前置条件：s 非空、outCh 此时没有值，inCh 尚未满。若 outCh 已有容量一的值，不能在这里用阻塞发送拖延从中转接受新工作；若 inCh 已满，可走其他分支收新项，排空输入。即使整个系统见起来很空闲，具体可用的调度分支还取决于那时刻接收计数和通道状态。ticker 默认每二百毫秒一次，选项需大于零、非法会报错，它也是唤醒受影响流程的一种时机，不承诺每个传播动作都等满周期。

`Push(ctx,job)` 对 nil 函数报作业空；队列没有运行时返回未运行。真正发送只 select 上下文 Done 和向 inCh 写函数：通道满时可以等待，直到有空位或调用方 ctx 结束。`Pop(ctx)` 在 running 时每次读取 outCh 或关注 ctx；读到 nil 只跳过这轮，不直接据 nil 返回可执行 job。方法先记 `tryCnt=int(q.Len())+1`，包含第一次尝试，循环可能在这里等待 outCh 接收；如果每次返回 nil 且次数结束才报 ErrJobFuncNotFound；实际的等待或并发操作仍可 prolong。它有 `+1` 的无任务余次，不是只有一个 nil 足以返回；有 controller 并发改变后，也不保证这个数量作为未来队列规模的永久下界。`Len` 返回中转切片的最后一次已发布长度，是观察读数，不等于此调用前后所有物理缓冲条目的严格共同快照。

### Worker 的共享组与执行统计

<figure class="wiki-viz" data-viz="vald-f86-bound" data-kind="matrix-grid" data-title="startJobLoop：先取并发名额，再 Pop；正常任务错误只报告，不取消 errgroup"></figure>

`startJobLoop(parent)` 在新协程中用 `errgroup.New(parent)` 产生自己的派生 ctx，再设 eg.SetLimit(limitation)。同时又维护容量 limitation 的 `limitation chan struct{}`，它先获取 `struct{}{}` 令牌，然后调 queue.Pop。eg.Go 前还有令牌但不一定已实际开始函数，因此不能严格说任一观测瞬间运行中的业务函数必然等于 limitation；可确认的是循环不会无限制地预先 Pop 任务。Pop错或 nil 时，对应分支从 limitation 收回已占令牌，必要时要关注 ctx.Done，避免该空白名额一直阻塞。令牌释放与包装返回的成功或失败分开处理，不能仅从它们的数量相加推断实际启动了哪些业务。

Pop 到非 nil job，则把它交给 eg.Go 一个包装函数。综合包装有 `safety.RecoverFunc`；恢复发生的错误机制也需看 safety，但核心运行返回不能成为继续循环的取消信号。业务返回非 nil err 时记录 Debug，尝试把 err 发到本 loop 的错误通道，但该发送同时 select parent.Done。随后无论任务成功或函数报错，都从限额 channel 释放缓存槽并让包装最终返回 nil。为什么返回 nil？源码注释指出，错误已经报告过，若直接由这个包再返给 errgroup，会把组 context 取消，从而停止循环。不停止是一项控制循环的取舍，不表示业务错误被忽略为成功，也不意味着任意调用者都已能读到报告。

示例以默认限制十读取：Dispatch 成功只说明推入了 Queue，任务可能仍在中转或等待 startJobLoop 的令牌、Pop 和调度。开始 fn 后若函数返回 error，发到 loop 的 wech；如果第四个任务仍在等一个已阻塞任务的令牌，它还没有执行，故不能凭错误见与否推断开始次数或全部完成。业务耗时、队列等待与取错空轮转都是不同量。`TotalRequested` 与 `TotalCompleted` 可帮助看提交和执行历史，但不等于已成功完成，也不包含持久重试结果。

### 队列对象的范围

队列实现只记录自己的缓冲与运行状态，不含 Worker 的暂停或名称。这里的任务保存在本进程对象的内存结构里，不包含磁盘提交或跨节点认领协议。即便把一个 JobFunc 放进去，函数体后来可能调用的索引、数据库或 RPC 也仍各自具有独立的原子性、持久性与失败处理。缓冲里的抽象任务不是某种已经对外发布、无需再查是否完成的状态。

### A nil job 与暂停是不同入口

在 Dispatch 这样一层入口下，nil 作业只经过运行标志检查，它不会成为已接收的一项，也没有参数错误返回；直接调用 Queue 的 Push 则把 nil 作为 ErrJobFuncIsNil 拒绝。这个差异提醒读者要按入口读前置条件。暂停的目的是暂时停止接受通过 Worker 发来的新工作；尚未 Dispatch 的作业不是 buffer 中的对象。如果应用需要某个请求处理链必须等所有工作都执行完才能报告关机，应该观察实际业务结果与相应 Context，而非误用这里没有公开 Wait 的 Dispatch 返回。

## 怎么实现的

### Dispatch：它是入队行为，不是等待执行完成

<figure class="wiki-viz" data-viz="vald-f86-dispatch" data-kind="flow-chart" data-title="Dispatch 的入口和 Queue.Push：成功入队返 nil，暂停与非 nil 函数先分流"></figure>

`Dispatch` 可选开启 trace Span。先 `IsRunning()`，非真返回带 Worker 名的未运行错误，可能记录在这个 span；这一步在 Queue push 之前。若 `f` 为 nil，running 为真时它仍直接返还 nil，没有调 queue.Push、没有增请求数；它不自动当作入队失败。非 nil 才 `w.queue.Push(ctx,f)`，Push的err原样返回，Push成功后以原子方式给 requestedCount 加一。函数不会在这里被执行：没有对 JobFunc 的调用，只有稍后 Pop 后交给 eg.Go。

因此常见的满队列调用会阻塞在 Push 的 select，具体失败是 Buffer满且ctx先结束、或队列退出后状态未为 running。另外 running=false 的 Pause 分支会较快拒绝新 Dispatch，但先前 Accept 的作业仍然保留在队列中，并可能被当前循环执行；返回值不包含一个终止或取消的未来任务的保证。同一 Worker 的 Dispatch 可以并发，多把 Push 返回与另一把 Pause 交错，所以即使本次先读到 true，也不代表已经入队的内容在后续状态变化后全部会跑。

### 从 Pop 到错误通道：失败分支不取消兄弟

<figure class="wiki-viz" data-viz="vald-f86-stop" data-kind="flow-chart" data-title="Worker 的错误监听：qech 关闭后忽略该源，wech 关闭或 ctx 结束退出"></figure>

启动时先调 `queue.Start(ctx)`。若已运行则 Queue.Start 返回专用错误；worker 将新建的外部 ech 关闭并在返回时给 nil、err。没出现错误就调用 startJobLoop得到 wech，接着 store running=true，然后 eg.Go 监视器。监视器循环 select：parent ctx Done 返回 ctx.Err；qech 关闭则将局部变量设 nil，避免总是收到已关闭值；wech 关闭返回 nil 结束；从两源取到的非 nil err尝试送到外部 ech，同时关注 ctx Done。监视器 defer 关外层 ech、同时将 worker.running 设 false。它开始前先 set true，防止监视协程过早结束把安装的 true 再写回运行状态。

qech 是 Queue 错误；它和 q 输出通道不同。目前 Queue 的控制端遇 ctx.Done 返回 ctx.Err并以defer关闭错误通道与 outCh，不会在停止时关闭 inCh，以防并发 Push 往已经关闭的通道发送而panic。worker 的旧 qech 已关时，将变量置 nil后继续监视 job loop错误，不因此结束整个 Worker。若 loop结束并关闭 wech，监视器退出；收父取消也结束其他本地机制，而任务包装的释放路径可等待 ctx 分支。若执行者一直不读错误，内部通道满也可能挡住错误发送方，不过这里常有多条 select 分支关注父 ctx，取消后仍可退回退出，源码测试正是针对不读错误时不能泄漏。

`Pause` 和 `Resume` 只分别原子地写 running 的 false、true，不向 Queue 传暂停，不取消 eg，也不移除已接收的作业。因此 IsRunning 不能完全替代健康、队列停止或全部任务已退出的判断。它还可能被外部调用到与 Start 的初始写、监视器的 defer写发生竞态；可见值只表明该瞬间读到的布尔，不应从盲目越权调用它推断出所有后台的生命周期已经停止。`Start` 对已经运行者拒绝，但已暂停的 Worker 如果有别处在运行的循环，仍应等对应的上下文结束，不是自动重跑另一个独立消费循环。

### Queue 停止、空轮次与有界尝试

服务正常运行，Push 能进缓冲；Pop 的无活情况则通过循环次数作为一次判停依据，返回 `ErrJobFuncNotFound` 时 `startJobLoop` 把 err报告并继续。它先收掉这次已取得的名额，避免一次空读成为永不归还的名额。Queue 自己的 outCh 在控制器退出时关闭；Pop 在原先已检查 running 的并发窗口里仍可能收到关闭通道的 nil，所以不能假定关闭通道只在循环退出后发生，也不以一次 nil当成功执行。此时读取 `Len()+1` 有限次数；如果在循环里一直用nil根本未出现，或 `q.Len` 少于所需要的能取得任务数，都不保证在某次调用必有有限条工作返回。它是尽力而有限轮询，不是按队列空事件精准唤醒。

若把暂停用作限流，正在进行的 loop 不会因 running false 自动中止，已经 Pop 出的 job 也仍按原流程运行。实际要停止后台工作时，应由启动上下文传递结束，队列和任务循环再分别处理停止。把 Pause 当作取消接口不会暂停已经运行的网络请求或 CPU 计算。作业体应观察传入的上下文，但任务报错也不会自动让写入幂等或回滚。业务错误从运行错误通道报告，不写回 Dispatch；要收集异常，须同时监视返回的错误通道与对应的生命周期。

## 一次操作里数据怎么变

假设 Worker 已 Start 且 running=true。一次 Dispatch 把 f 送去 inCh：入队缓冲或队列控制端可能先接住它，未必此刻进入执行协程，也未必在 Dispatch 返回前轮到 Pop。Push nil err 后 requested+1，调度器仍需在 outCh 得到候选、取得 limitation、真正执行这个 f。运行异常错误非 nil 时，先从执行包装发出，经startJobLoop的wech送往Worker监视器，再进入外部ech；假设取消在发送等待中先发生，则 sender及monitor都能按context分支退出。总完成数在这个函数实际返回时加一，即使函数有业务错也会计数，所以它不是成功总数，亦不含仅入队未跑的提交。

如果提交者随后 Pause，尚未Dispatch的工作会遇WorkerIsNotRunning；此前已完成 Push 的 f还在队列或开始符里。这时再读 Queue 是否仍运行与 Worker 的布尔值，两种控制可能得到不同观察，调用者应看清返回的是工作已被接纳、任务已开始运行，还是业务已经成功完成。即使内部队列 goroutine一度退出，running原子值可能已被监控defer置false，而其错误通道正在关闭或相关等待步骤会继续收敛；一个简单布尔值不等于已经回收了全部后台资源。实际取消须有原ctx失效、Push遇上下文或任务自己退出，此处不会由单次读取状态帮你撤销此前的用电、磁盘IO、网络包或索引修改。

一个非 nil 作业应当有它可接受和取消的上下文。若处理者刚运行到一个可被观察的提交点就返错，还可能留下部分外部状态；在工作 Error 经由异步通道到达时，任务已完成计数也可能已经增加，却与存储中该写入是否成功不是同一观察。需要重试无法由这个接口自动重新入队，尤其涉及要原子修改多个目标时，应该记录结果、判断幂等并控制请求重发。

## 关键取舍

- **队列缓冲与作业运行上限分开。** 缓冲减小高负载下 Push 的等待，但 Worker 使用多少并发由执行端限制。默认缓冲和默认限额都是十，却不可用一个选项名替另一个，也不因一次入队成功便称后台作业已完成。过小的缓冲会增加提交阻塞，过大的缓冲会增加堆积和内存；两者需与实际负载匹配。
- **单一运行循环，限制名额再取任务。** 以 channel令牌加 errgroup管理活跃执行，任务业务错误进报告通道而不让组取消其它待做任务。能避免一个批次错误导致整个后台停摆，但调用者要看两路错误，并且不能指望失败自动触发上线后重启或去重。
- **暂停是提交侧的小状态，不想要的任务要经营其完整生命周期。** 这不强制你同时对队列停取、只做记录，不丢已接纳项。这样能保留工作中项而拒绝新项，但必须说明 Pause 后仍可能有另一次已经开始的任务；对于需要零折扣一致性的禁止，还得管理外群众入队边界、上下文和业务副作用。
- **使用有界轮询并显式传停止条件。** Pop 给出有上限的尝试，缺项会返回具名错误，由循环记录后退还名额，而非忙等无限。仍存在空轮询和错误解读成本，错误与 context禁止同等成功，不能以没有正向回报当作队列已彻底清空。消费方与错误通道不被持续读取时，整个生命周期仍依赖 context 收线。

## 边界与常见误解

- **“Dispatch 返回 nil，就表示提交的作业让索引写入了，也代表它马上运行”不成立。** 它只在 Worker 运行、非 nil 推送成功等路径回报成功，增请求计数；返回值只说明这次调用是否使一项工作进入调度，后者需从运行错误处观察；实际耗时与最终完成依函数、限额和队列情况。
- **“每项只要知道成功或失败，调用者就能拿回结果”从此 API 不成立。** JobFunc 不返回数据，提交也不等完成，没有保证性处理结果对象。错误虽然异步向外发，任务的业务输出与后续确认必须由业务另行落实。尤其失败可能伴随某些业务库已经做了部分动作，错误不等于所有副作用都取消。
- **“limitation 默认并发数，同时决定队列到底能排多少”不成立。** Worker 先用于设置 queue buffer，也用于 eg.SetLimit 和额度 channel；参数虽同名被传入不同对象，实际配置可通过 QueueOption 改变缓冲。它们影响接纳、排队与执行等不同位置，不是同一个实际在途计数。
- **“只有一次 Pop 收到 nil 就必然报错”不成立。** 读 nil 会被过滤并尝试有限多次，上限依赖 Len()+1，不保证等于只有一个nil或永久不返回。关闭后从已空通道读到 nil 不是一项新任务；有效工作和调度公平性不能由这段次数上限证明。
- **“业务错误一出现，所有并发任务立刻取消”不成立。** 包装先报告并返回 nil给 errgroup，防止取消其派生ctx。若某作业包装内自行恢复的异常如何算，须看 safety机制；此处也不提供任意高并发保证。
- **“Pause 会立即撤队列/取消任务；Start 返回已运行则一定是所有东西还在忙”均不成立。** running原子值是可变化的提交侧状态，暂停不停止 Queue，Resume只允许再次Dispatch；已签收的任务未必瞬间停，running 为 false 时也可能还有收尾工作。
- **“计数 completed 增加代表业务一定成功，requested 等于实际执行数”不成立。** requested 在成功Push之后记，completed在包装退出时计入，失败的执行也含在完成里。写成功或写几次这种业务事实必须看 RPC与存储返回，不由Worker计数自证。
- **“worker 包就全是同一个执行池，Close等操作都应套用”不成立。** `internal/sync/errgroup.WorkerPool` 另有按索引派发、空闲回收和普通协程边界，不实现本对象的 Job 队列。读取源码定位类名后才能比较其并发、暂停、错误语义和等待义务。

## 源码落点

| 路径与符号 | 重点 |
| --- | --- |
| `internal/worker/worker.go` 的 `Worker`、`New`、`Dispatch` | 入队本身、请求计数与暂停检查 |
| 同文件 `Start`、`startJobLoop` | 队列启动、限额取得、作业包装、错误通道与完成 |
| 同文件 `Pause`、`Resume`、`IsRunning`、`TotalCompleted` | 原子 bool、运行历史和实际生命周期的区别 |
| `internal/worker/queue.go` 的 `queue`、`NewQueue`、`Start`、`Push`、`Pop` | 输入、中转、输出、容量与空轮次数 |
| `internal/worker/worker_option.go`、`internal/worker/queue_option.go` | 两套默认值、配置约束与共享 errgroup |
| `internal/worker/queue_test.go` 的 `TestQueue_Push_concurrentStop`、`TestQueue_Push_afterStop` | 并发Push和停止、通道生命周期 |

## 参考

- [Worker 的提交、循环与预算](https://github.com/vdaas/vald/blob/master/internal/worker/worker.go)
- [队列封装与停止规则](https://github.com/vdaas/vald/blob/master/internal/worker/queue.go)
- [Worker 的选项默认值](https://github.com/vdaas/vald/blob/master/internal/worker/worker_option.go)
- [Queue 的选项默认值](https://github.com/vdaas/vald/blob/master/internal/worker/queue_option.go)

## 与主核 / AI 的关系

AI 平台的标签、模型评测或索引维护有时可入后台队列执行。是否立即返回，与推理或检索结果是否已持久保存，必须分开：接收一条工作不证明模型已跑完，完成计数也不证明答案正确、费用已结或数据可回滚。本页可迁用的边界是资源先后：接收、内存积存、取运行名额、业务完成各有内部状态；错误能从另一个出口被观察。实际使用要先核对具体接口是否提供限额、取消与关闭语义。不应把另一个并发工具的接口关系照搬到旧任务队列。