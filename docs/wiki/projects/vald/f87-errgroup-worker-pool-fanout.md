---
project: vald
feature: errgroup-worker-pool-fanout
title: "errgroup 工作池与 FanOut：复用空闲槽，按索引分片工作，限定总任务要由组约束"
page_type: feature
schema_version: 2
refs:
  - path: internal/sync/errgroup/worker.go
    symbols: [workerIdleTimeout, reapInterval, directDispatchMax, batchWaveInit, batchWaveMax, idleReapEpochs, directBatch, batchState, workerMsg, workerSlot, workerShard, WorkerPool, takeLowestBits, fanOutDirect, FanOut, fanOutGroup, Close, parkIdle, reap, workerLoop]
  - path: internal/sync/errgroup/group.go
    symbols: [New, NewBoundedFanOut, NewContinueOnError, Init, SetLimit, Go, submit, submitGroup, TryGo, exec, done, Wait]
  - path: internal/sync/errgroup/worker_test.go
    symbols: [TestWorkerPool_FanOut, TestWorkerPool_Synctest, TestWorkerPool_FanOut_FallbackGroups]
---

# errgroup 工作池与 FanOut

## 先讲个场景

同一个检索请求要把工作分成若干索引，调用者想同时运行这些处理项，又不愿为每个请求都新建一批 goroutine 后立刻丢掉。让一组已创建的协程暂存在缓存里，下一轮有相似的小范围工作时复用它们，可以减少反复创建和回收的尝试。另一方面，若任务具有依赖或数量很大，工具必须明确并发上限、取消规则与调用方的参与方式。

vald 的 `internal/sync/errgroup` 分别提供 `Group` 和 `WorkerPool`。Group 是等待一组任务并收集一定结果的协调器，WorkerPool 负责缓存可再利用的协程槽。二者通过 `FanOut(g,n,fn)` 接在一起，但这个入口不总是走池：限制器、是否为默认全局组、大于一的数量都会改变派发路径。而且 n 是索引区间规模，并不代表同时会出现 n 个并发函数；池容量也不限制能够同时运行的总数。这里的 WorkerPool 与另一个包中接收 `JobFunc` 的 worker 是不同机制。

## 一句话职责

`WorkerPool.FanOut` 把 n 个回调的索引 0 到 n−1 分配给池槽或临时协程，末尾索引在调用者执行，然后等待这批完成；`Group` 控制提交、限制、错误和 Wait。只有默认的无限全局组走缓存路径，其他组使用自身的接纳规则。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f87-pool" data-kind="arch-layers" data-title="FanOut 的索引任务与缓存：WorkerPool 提供可复用槽，Group 负责准入和 Wait"></figure>

`WorkerPool` 零值可用，包含 `slots [8][64]workerSlot`，每槽有容量一的 `ch chan workerMsg` 和空闲时间戳。它还有 8 个 shard，每个有 `idleMask`、`runningMask` 两个 uint64 及填充。最多可缓存 512 个空闲槽：八个分片各 64 个，只给已开始并通过 workerLoop 使用的槽。它是池配额的数字，不是任务并发的硬上限。空闲槽已在等待，认领后只需向对应邮箱投递消息，不必每次都新建 worker。

`workerMsg` 描述几种入站消息：direct 非 nil 指向单索引批次及其编号；batch 非 nil 表示从共享波次取索引；两者 nil 是退出。`directBatch` 和 `batchState` 各保存 fn、last、原子 next 与 WaitGroup，靠 `next.Add(1)` 给正在执行的回调发放 index。各批完成函数按 fn(0)..fn(n−1) 的集合说明，而不是按哪个槽取得了消息描述启动顺序。具体的待执行工作数量可以由多个槽共享一个批次，甚至在槽不足时由临时协程参与，并非一槽对应一项固定映射。

Group 则保存任务组 context、等待组、错误列表和 `sem` 可调整的信号量。`New(parent)` 创建可以取消的子 context，`NewContinueOnError` 保留记录但不因任务错误自动取消，`NewBoundedFanOut(ctx,limit)` 为请求内分散任务建立带常驻限额的组，还从 Background 派生而不是随父 ctx 的取消自动结束。这个选择让逐项调用有机会利用自身上下文报告错误，**不等于后台已取得原请求的 deadline，也不是每项都永久豁免外部取消**。最后一类的 limit<=0 不设置 semaphore，调用方需要验证这项数值语义。

## 数据结构长什么样

`directBatch`、`batchState` 在 `sync.Pool` 中可随使用归还，归还时清除 fn 或重置 next；WaitGroup 装着小批次当前未完成的计数。`directBatch` 包含原子 int32 next、last 与 directBatchPool，其中较大的批次用 int64 batchState。这些字段有缓存行填充，目的是将只读材料、共享游标与等待计数分开放，不把正在同一批上抢索引的协程变成一槽一队列；无实测数据也不推定其必然更快。

`WorkerPool` 的 shards 有各自 idle、running 位图，位与具体 slots 的索引对应。位图不是请求队列，也不保存回调。复用发生在成功 CAS 取空闲位后；没有可用槽而 runningMask 仍有空位时，可以启动一个新 loop 的槽；耗尽可选槽或 Closed 后走普通 goroutine。槽里 ch 创建后可保留供新 worker 使用，runningMask 的某位属于仍在运行的 loop，离开会清掉。关闭不是把任务对象取消或覆盖索引。

`fanOutDirect` 可用于较小批次，可用 CAS 选空闲位，也可为新 loop 认领 running 位图的空位；若资源不足仍可发普通 go。较大 batch 的 waveCap 从八开始，每次按二倍增长并封顶十六。uint32 随机起点只是扫描分片的起点，实际能启动的数量仍受资源、竞争、已取工作数影响。这些是源码调度限量的策略，不规定各索引的完成顺序或工作执行的公平性。

### 批次编号与 goroutine 槽不是同一个集合

一个批次可以先后由多个执行者完成，因此不能为每个 slot 保存一个固定任务号。一个小批的 msg.idx 指代它那一项 direct 工作；当这项回退或同批多个槽分担时，仍由该批的原子 next 分配索引。池在 Finished 前保留批次描述符给正在运行者访问，不能单纯在循环调度结束时回收与之共享的结构。每个任务组的 ch 为单缓冲，退出消息、direct 和 batch 复用同一个队列，因 availability 位图保护才不被其他任务盲目取得。这里的在位、空闲、正在运行是三种状态观察，不能用轮询位图替代业务完成的信号。

### 最终等待的是任务，而非全部缓存槽关闭

如果调用者传入已有上下文，调用方要按业务管理其生命周期，读取返回的 Wait/等待处理结果并核对上下文结束的影响。FanOut 直接等这一批任务后才把批次交还。这不意味着 `WorkerPool` 本身具有全局关闭屏障、会以某种顺序取消 fn；也不凭空让每个 fn 得到与调用者相同的取消原因。对外部任务而言，仍要同时管理错误、局部并发和资源期限；执行到哪一步、哪个槽跑、下一个索引编号获取，都在源码允许的交错内变化。

## 怎么实现的

### FanOut 先处理数量，再区分资源池与任务组

<figure class="wiki-viz" data-viz="vald-f87-adapters" data-kind="flow-chart" data-title="FanOut 分支：默认无限制组可能走池，有限或外来组保留自身的接纳语义"></figure>

`FanOut(g,n,fn)` 遇到 n<=0 或 fn==nil 返回 nil，无调用。n==1 直接执行 fn(0) 并返回 nil，即使 g 未传，也不做空 g 的异常处理。n 至少为二时，last=n−1 表示在资源池或组上派发的索引数，最后索引在调用方执行。g 为 nil 会填为全局 Get()；若它不是本包具体 `*group`，或 `sem != nil`，或不是当前的 Get 实例，改走 `fanOutGroup(g,last,fn)`。即使传一个有 SetLimit(1) 的库组，也不直接套用无限制的池化路径；需依其自己的提交语义处理。

池化 `fanOutDirect(last<16)` 先设置批次 fn、last，再抢空闲位。若 closed，则直接用临时 goroutine执行各索引并调用方执行最后一项；不调用已关闭回收器的池。当有空闲位可取时，使用一次 Load 与 CAS。CAS 失败会重新检查，避免两个调用重复拿走位；取到的位要逐位发送 direct 批次和不同 idx。runtime 的随机数在选择分片起点，不是均匀随机的业务顺序。若还有项找不到 idle，可查 running 位里尚未占用的空位启动新 loop，最终仍不够就普通 goroutine 处理余项。执行 fn(last) 和 wg.Wait 时，已交给槽的工作与临时工作的完成都参与。

`fanOutGroup` 用 batchState 逐个尝试派发 last 项，每次先 wg.Add，再调 `submitGroup`；若提交失败就把尚未启动的该项 Done 撤销并继续下一项，保留首个准入错。之后调用方仍执行 fn(last) 并 wg.Wait。若 accepted==0 才返回该准入错，若至少一项成功接纳就返回 nil，即便其它项因组的风控拒绝未执行。源码测试以取消限制组拒绝所有子项后、调用方仍跑最后一个索引为例；这不代表每个索引都会运行。对于外来 Group，接口只承诺普通 Go 的效果，本工具不对其规范之外的误用提供检测。

### Group 的错误、取消与并发额度是分层的

<figure class="wiki-viz" data-viz="vald-f87-groups" data-kind="matrix-grid" data-title="三种组构造：New、ContinueOnError、NewBoundedFanOut 在取消与限额上的区别"></figure>

`New(parent)` 用 context.WithCancelCause 派生，子 context 受父取消影响。`exec` 运行任务时，非 nil 错误如果不是 context.Canceled、DeadlineExceeded，且未开启 continueOnError，会 doCancel(err)；同时继续由 appendErr 记录。取消的错误本身通常不当作普通失败再放到结果列表，仍可由等待及其他结果观察。Wait 等开始的任务完成，随后取消组 context，最后返回没有错误、单独一项或 Join 的组合。并发错误报告有互斥保护，去重按错误字符串，并非按完整错误链的语义相等；两个来源不同但相同文本可能去重。返回的组合不等于按提交顺序枚举每一次失败。

`NewContinueOnError` 的设置使普通任务错误不在该次执行中触发组 context cancel；`NewBoundedFanOut` 还建立 Background 上的 context 和 continueOnError。SetLimit 大于零创建或调整 semaphore；大于一常规 Go 尝试取得额度后启动；limit==1 在调用者内联同步运行，不走 goroutine调度；`limit<0` 清除对应限制。方法注明有活动任务时不得修改额度，修改需要等现有一批结束后进行。调用失败或完成时通过 `done()` 释放额度。TryGo 有额度才启动；没有额度立即 false，但 limit==1 的内联语义在对应方法中，有测试到它非空即运行，与普通 goroutine 模型不同。

`NewBoundedFanOut` 用 Background 是显式的设计取舍：Go 的内置 group 会对已取消的组 context跳过新任务，直接返回上下文错误。这里希望每个已派发的索引仍能有机会执行，由被调用的函数看到自己的上下文失败，再从 Wait 返回。它用了与普通 New 不同的行为。若从池化入口调用这个带 sem 的组，走 fanOutGroup 而非绕过其 sem 用复用槽。这类组的子任务不因第一个错误停派发，但如果业务自身不传播 ctx，背景派生不会把某个请求的截止时间自动强传入回调。上限究竟限制的是谁取得工作、谁运行、几时释放，要与这条实现一起看，不凭函数名把它当成只执行 n 项的自动批处理器。

### 槽领取和批次内取索引

<figure class="wiki-viz" data-viz="vald-f87-claim" data-kind="step-machine" data-title="默认组上的池化路径：认领空闲槽，按索引取工作，完成发布或退出"></figure>

`fanOutDirect` 用 CAS 对 idleMask 消掉已认领位。新槽尚未产生者则认领 runningMask 的空闲位，启动 workerLoop 并投进初始 msg。`batchState` 的长批每 wave 尝试取槽，随后若有未获槽且批次未结束，再试新槽或临时 go。`takeLowestBits(mask,limit)` 只取低位若干已置位项，低位的含义是所选分片内的槽编号，不代表业务索引值。分片起点错开希望避免高负载时都去扫描同一队列，但无协调的充分性承诺。复用槽命中失败仍有临时路径，不能把池配额当任务数量的上限。

`directBatch.work`、`batchState.work` 的 `next` 是批次内原子 cursor，用它算出 i，在 i 小于 last 时运行 fn(i)。所有已取得消息的槽并发读同一个 cursor，并用原子相加竞争，不会因为各取得独立槽而运行相同索引二遍。只有所有等待已做完才归还批次对象，最后拿过的进程调用 Done 后，wg.Wait才可醒。如果 `FanOut` 在回调里留下未完成的工作自行返回，不能依赖池的 Wait 与清理去等待未来它打算做的工作。索引去重是分配机制，不证明业务局部修改是安全的，不代替事务、锁或幂等控制。

workerLoop 任务结束后会验证状态并尝试 parkIdle 发布 idleTick、置 idleMask。之后从私有 ch 等消息；Close 让已开始的槽以退出消息结束，busy槽在执行完欲归位时发现 closed 直接返回而不再次入缓存。parkIdle 不把已关闭槽补回来，也不强杀当前执行者。循环的 defer 清掉 runningMask 位，通知后续寻找只启一个 loop 的逻辑；另有 Close 路径的空闲位被交换清空，防止同一槽同时给两类调用者消费。

### 回收时间按清扫轮次计算

<figure class="wiki-viz" data-viz="vald-f87-reaper" data-kind="timeline-gantt" data-title="park 与清扫：按 epoch 判定空闲时长，Close 清空空闲位图并让新任务改用普通协程"></figure>

时限常量是 `workerIdleTimeout=30s`，`reapInterval` 为其一半，`idleReapEpochs=2`。新空闲 worker 记当前 epoch，并确保定时器活动；timer 每次 `reap` 将 epoch 加一并扫全部分片。有两次清扫间隔，才符合淘汰符号比较的门槛。每次 idle 槽被实际使用后入手会再刷新空闲起点，所以这是按实际归位时刻算的闲置寿命，不是每个 goroutine 固定三十秒必退。巡测和调度可能延后实际消息处理，不把[15,30]秒中的每一毫秒当严格实测保证。timer 暂停一轮重新启动有互斥的握手，防止 park 与清除之间有漏网timer。

`Close` 先置 closed，再在 reaper.mu 下停止定时器及清 armed，清空每个分片的 idleMask 并逐空闲槽送退出 msg。批量从位图删除后就不会被新的认领再次使用；正在运行者之后不能 park。idleMask 清空只取消空闲槽，不影响已运行任务，也没有等待它们全部退出的阻塞。新 FanOut 看到 closed 时改用临时 goroutine，仍完成索引；本页不据 Close 的存在承诺业务安全撤离。零值池 ready to use，函数返回后仍有后台资源时可由池自己回收；但测试和调用流程中，显式收尾仍然有意义。

## 一次操作里数据怎么变

例如 n=5、g 是默认 Get、池内有空闲槽。FanOut 把 last 设为4，创建或取得 directBatch，将下一个指针归零。CAS 取到若干 idle 位，给它们发送包含同一批次和不同 idx 的消息；没有空槽的剩余项再试 running、临时 goroutine 或调用方最后索引。后进入的 worker 从 next 取编号，所以实际回调顺序不一定是槽位顺序或编号顺序。空闲槽执行完 fn 后 Done，工作循环再归位等新消息；最后一项由调用方执行也完成后，wg.Wait 才能返回并归还批次。这是源码覆盖与调度机制的摘要，不提供本页环境的性能测量。

Suppose g 是有 sem 的自建 task，limit=2，则主入口不走池，`fanOutGroup` 逐项 submit。任务本身报错只进入 g 的记录，由 Group 的 continueOnError 或 New 默认策略处理。如果用的是 New 而不是 NewBoundedFanOut，一个普通错能 doCancel 派生context，使已阻塞获取额度的后续提交返回取消；它们并未运行。如果提交已有项被接受，整体返回 nil 不意味着每个索引都跑过，须检查实际 fn 的接收与转向后的结果。若用 NewBoundedFanOut，错误取消的自动策略不同；后续任务仍有机会运行，但每个函数必须正确使用其上下文。上下文失效可能使提交被拒绝，不代表所有相关计算还保持可运行；调用方必须按作用域管理 ctx，不让一次请求的期限限制全部其它任务。

若默认全局组另有并发任务，池中还可能 concurrently占用。批次已经认领和归还、Close与 reaper 的 CAS竞争都影响可用空闲槽，余项由普通 goroutine接管，故参考实验应看实际传入的业务结果和总等待，而非对一个 n 值的启动方法数猜实现。测试含并发饱和和 n>512 的完整索引覆盖，也有默认全部拒绝时仅 inline 项执行的检查。这些是源码设计意图，不是本页运行过的基准或任务正确性的证明。

### 用观察证据判断是否非常规路径

测试中的并发饱和可观察到临时派发继续完成索引，和一个关闭后不重用槽的断言一样，是理解源码的入手点。实际调查中，若看到回调次数少于 n，应该先判断是外组拒绝、因果取消还是回调内部自行返回，而不只看 FanOut 是否报错。若想验证任务总算过完成，需检查各 fn 的实际操作；WaitGroup 与任务内的派发次数不是业务成功数。高频短批的 goroutine 生命周期由池管理和回收，工作本身的依赖、重试、合并与幂等责任并没有因此搬进这套协作代码。

## 关键取舍

- **把 goroutine 缓存与任务限制器分开。** WorkerPool 复用的是等待循环，不是数据库连接、模型会话或某个具体业务函数；Group 决定接纳和结果。共享空闲池可减少反复启动，但要处理好回收、池关闭与用户明确限额；特殊组不使用此缓存，以免把其 sem 语义误解成无限制。
- **末尾索引在调用方执行，批次内索引从 CAS 游标竞争。** 调用方既是任务参与者也是等待者，一般不需要额外调度才能开始。回调运行次序不是保证的提交序。通过原子编号避免迁移到槽造成重复索引，但不替业务幂等或相互依赖。
- **用有限数量的缓存槽加溢出路径，而不是为任一 n 配额创建固定线程。** 池可以超出512任务，空闲回收有延迟，忙碌时由普通 go承接。这样避免资源池成为工作数量硬门，也不是每次完全无分配的承诺。
- **Bounded FanOut 与 ContinueOnError 不把子项错误扩散成取消指令。** 它便于让每项独自报告结果，但如果实际需要及时撤消远端工作，应用必须设计自己的上下文传播。也意味着不能把测试见到的单点仍然执行外推到其它组成员或任何网络对端。Group 的调度、池的回收和每个 RPC 的业务动作都需要各自的收尾次序。

## 边界与常见误解

- **“WorkerPool 最多并发512个任务，n>512必失败”不成立。** 数字是缓存容量，溢出可由新 loop 或普通 goroutine执行。Close 后也仍可临时 go跑；池的回用不提供总数不得超出的保证，真正的限制在提供的组或业务层。
- **“FanOut 传了任何 Group，就沿用其限流且也重用空槽”不成立。** 仅标准默认 Get 且 `sem == nil` 时走池。带 sem、不同实例、外来组均走 group提交；非默认组的内部接纳与错误须单独处理。g=nil会被当成 Get，一个普通 n=1也不依赖该组来放行。
- **“索引自动去重意味着 fn 不会在失败后被再次调用、调用方不参与最后一项”不成立。** 索引领取保证每次由批次编号执行；最后一次是调用方直接调用。业务可能因上层再试、fn内部发起重复工作或另一 FanOut 再次把同编号送来，复用池没有持久识别已完成操作的能力。
- **“Bounded FanOut 或 ContinueOnError 留着每项，所以一定每项都运行”不成立。** 这二者改变一个任务失败会怎样取消，不消除容量、外部取消、组拒绝或业务依赖的错误；初始化使用 Background 不代表每一项自动取得更长调用时限，仍需应用带正确 ctx。
- **“TryGo 始终新启 goroutine，SetLimit 可在负载下热改”不成立。** limit==1 可 inline；并发模式 TryGo 只在 sem 可得时启动；SetLimit 文档禁止任务仍在运行时改，否则其额度和释放对象切换会有冲突风险。不要靠运行中改限额救一个卡住的现有任务。
- **“Close取消正在做的工作，也不让后来FanOut运行”不成立。** Close仅关台账、停回收、释放空闲槽并令后续改普通 goroutine。busy未停、过程任务可能继续；业务取消与等待完成必须有别的原因和观察。idle 淘汰另有按清扫口径，非承诺固定秒数杀协程。
- **“两时间常量就保证每批恰等15或30秒、每个调度路径都比直接go快多少”不成立。** epoch按扫除轮次更新，任务本来可随时被使用；真实内存/运行时间受竞争和负载影响，测试提供的是覆盖逻辑与实验用例，不是这些页面的实测延时或并发值。

## 源码落点

| 路径与符号 | 重点 |
| --- | --- |
| `internal/sync/errgroup/worker.go` 的 `WorkerPool`、`workerMsg`、`directBatch`、`batchState` | 分片槽、批次、索引游标、空闲信息 |
| 同文件 `FanOut`、`fanOutDirect`、`fanOutGroup` | 默认路径、大小批、回退和准入失败 |
| 同文件 `workerLoop`、`parkIdle`、`reap`、`Close` | 发布空闲、清扫、关闭和任务继续 |
| `internal/sync/errgroup/group.go` 的 `New`、`NewBoundedFanOut`、`NewContinueOnError`、`Submit`相关方法 | Go/TryGo、限额、取消策略和 Wait |
| `internal/sync/errgroup/worker_test.go` 的 `TestWorkerPool_FanOut`、`TestWorkerPool_FanOut_FallbackGroups` | 边界、溢出、并发与组拒绝的源码例 |

## 参考

- [WorkerPool、批次和 FanOut 实现](https://github.com/vdaas/vald/blob/master/internal/sync/errgroup/worker.go)
- [组创建、限制与任务提交](https://github.com/vdaas/vald/blob/master/internal/sync/errgroup/group.go)
- [工作池与回退组的测试](https://github.com/vdaas/vald/blob/master/internal/sync/errgroup/worker_test.go)

## 与主核 / AI 的关系

一次大规模检索的多个索引、或模型服务里的多个可并行子调用，可能带来许多短生命周期 goroutine。把闲置执行单元存入池，是一种 locality 与复用层面的实现；它不是把模型串行化，也不是让请求失败后自动重做的机制。若迁移到 AI 平台，可借鉴的是：同时定义哪一层限总并发、哪一层只缓存资源、哪些错误触发取消、是否要等每项结果。尤其是模型调用常有外部配额，把有限任务组当作池空闲数或并发上限，会把资源复用误读成调度保证；这两者要分别配置并验证。