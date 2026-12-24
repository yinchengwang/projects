---
project: vald
feature: backoff-retry-jitter
title: "退避重试与抖动：按因子增长每次等待，随机偏移受限，次数与重试截止各有限制"
page_type: feature
schema_version: 2
refs:
  - path: internal/backoff/backoff.go
    symbols: [Backoff, backoff, New, nextDuration, retry, RetryVoid, Do, doRetry, addJitter, recordRetryFailure, Metrics, Close, backoffContextErr, resolveBackoffName]
  - path: internal/backoff/option.go
    symbols: [defaultOptions, WithInitialDuration, WithMaximumDuration, WithJitterLimit, WithBackOffFactor, WithRetryCount, WithBackOffTimeLimit, WithEnableErrorLog, WithDisableErrorLog]
  - path: internal/backoff/context.go
    symbols: [WithBackoffName, FromBackoffName, isRunning, WithQuietErrorLog, IsQuietErrorLog]
  - path: internal/backoff/backoff_test.go
    symbols: [Test_backoff_addJitter, Test_backoff_RetryVoid, Test_backoff_Do, Test_backoff_Close]
---

# 退避重试与抖动

## 先讲个场景

一条向量请求失败后，如果立即再发，服务可能还在处理同一类队列压力；十个调用方同时收到失败、同时再来，也会把原本分散的恢复机会挤到一起。退避把两次可重试尝试之间留出等待，后续等待通常变大，再在名义等待周围加一定范围的随机偏移。它不是保证服务一定恢复，也没有减少失败时已发生的真实工作量。

阅读 vald 的 `internal/backoff`，关键在第一轮由谁执行、有多少次重试、每次什么时候开始计时、上下文怎样结束等待。只会说指数退避，会漏掉首次 RPC、最后一次不等待、嵌套调用不再开第二次重试、以及时间界限和最大等待是两个不同参数。下面的公式与各退出分支，说明实际等待的上下界和重试最终以何种结果不再继续。

## 一句话职责

`backoff` 通过调用者提供的 `(值, retryable, err)` 或 `(retryable, err)` 回调执行首次和后续尝试，在普通可重试失败后计时等待；增长因子、名义值与抖动的上限、重试次数和重试时间预算分别控制不同边界。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f81-growth" data-kind="step-machine" data-title="名义值与抖动分别增长和限幅，等待前使用抖动后的时长"></figure>

`Do` 是一般值的入口。它先直接调一次 f(ctx)，若 err 为 nil 或回调给了 retryable=false，则返回当前值或错误。只有当失败同时可重试，才进入重试循环。`RetryVoid` 则是首次已经执行完、带有 firstErr 时接到 `retry` 的入口，没有再次执行初始 f。这两条接口的 initial attempt 属于不同的代码位置；次数参数对后续循环生效，首次不能偷算在此后固定数量之中。

`maxRetryCount` 默认五十。这是一个**循环尝试预算**，不是每轮都可能有两次调用的承诺。retry 从 0 到小于该值；可在上下文中看到的降级日志、失败解析和 f 自身语义让每次是否符合继续条件不同。对“最多总共尝试多少次”的调用方描述通常是首次加后续，不要在多个重试层都使用同一预算后仍按单层总次数理解。

`backoffTimeLimit` 是另设的截止时间，默认五分钟。`maxDuration` 默认一小时是名义值的封顶，不是对每次调用总时长的限制。重试循环在进入后续调用前和等待中均检查 dctx；即使实际还允许做很多次，到 deadline 也直接返回。rc 入参的取消不转成普通可重试失败，直接归入特别错误分支。这些维度在图中分开画出，才能说明“失败次数没到上限但请求仍在 deadline 结束”。

## 数据结构长什么样

一个 `backoff` 值是配置加上一个同步 `wg`。字段 `initialDuration`、`maxDuration`、`jitterLimit`、`factor`、`durationLimit`、初始已抖动值 `jittedInitialDuration`、`maxRetryCount`、`backoffTimeLimit` 和错误日志开关。它没有为每个并发调用存一个随次数改变的共享名义时间，局部变量 `dur` 与 `jdur` 属于某次循环。所以一个可共享的 Backoff 对象不会因两个重试在不同轮次、不同结果而自动串行排序；二者使用的是同一组配置。

`initialDuration` 与 `maxDuration` 等以浮点保存时长，因配值或 nS 换为等待时的 Duration 可能丢部分精度。New 在选项执行后处理因子小于一的配置：改为 1.1；并计算 `durationLimit = maxDuration/factor`。它还在构造时给初始值加一次随机抖动，因此这次随机已经抽定，并非每轮第一次等待重新抽。若之后要解释随机结果的差值，不能把这个字段当作恒定输入值。

默认初始十毫秒、因子1.5、最大一小时、抖动限一分钟、重试五十次、时限五分钟。因子的1.5让名义值变成前十毫秒、十五毫秒、二十二点五毫秒等（以源码浮点经过转 Duration 为准），不是整数乘数。选项为空时忽略；解析失败或非法正数有时不回退成空、而是内部预设值，例如 initial 的解析错为五百毫秒、maxDuration 非正为五小时、单次时间预算非正为二十秒；这些与 New 默认不同。每次重试数字由实际选项生效；配置值非法时的回退也要分清。

`isRunning` 用一个特定类型的 context value 判断是否已在此体系的重试中。新的重试入口先 `context.WithValue` 标记；RETRY 内部传给 f 的 dctx 从已标记的 sctx 派生。如果 f 又调用同一或另一个 Backoff.Do，内层 `retry` 看到运行标记就返回原错误，不新开循环。注意，包装后的 context key 故意用私有的自定义类型，不能拿普通字符串 “backoff_running” 当等价标记。

### 两个重试入口怎样接收不同的数据

一般值接口的 `Do` 把 f 的 `(any,bool,error)` 分成值、重试资格和错误；它负责第一次和后续尝试。另一个 `RetryVoid` 接收已经执行后所得的 `firstErr`（可为 nil）与回调，若真正要重试，再利用闭包仅保留后续的 retryable 和 error。二者和 `doRetry` 不是三份等待代码，主要由 Do 与 RetryVoid 决定由谁先承担初始执行，再汇入 retry 处理状态。接入方使用哪一种不应取决 API 的名称，而取决于首次调用已经发生在包内还是包外；如果抢占/熔断等资格检查已经由下层评价，f 每次需重新给出能否再试。

### 阶梯约束不意味着每个执行节点都有相同等待

本结构只以浮点时长记录公式选出的边界；实际 Duration 调度、尝试自身耗时、dctx取消都能改变观测到的间隔。一个网络的成功可能需要超过候选等待的增长，也可能在下一次间隔远未结束时已经恢复。最大重试次数、MinSamples 的熔断判断和这里的退避不是互斥：上层可以在某次还返回可重试错误时由熔断器许可结束，或者把一次拒绝标记成不可重试，wait 是否能获得另一次执行并不由本类承诺。反过来，若上层不断重开新的Do而不是利用同一上下文，就没有统一的次数和期限共享。

### 错误包装、退出后留下的值是可选契约

`doRetry` 的结果值是闭包最后一次成功的返回，但 retry 返回的第一个 bool 名称是 cleared。它 true 时 doRetry 向调用者返回 `nil,rerr`，因此不要把每一个错误响应都当有可用值。其他分支，例如重试自行停止时，仍按照局部最后赋值返回未清空结果；从外部按 err 判断是否可信通常比猜测一个 previous res 是否保存可靠。调用者可以用最终 err 确定失败，按回调返回值定业务数据，不要假设这里保留上一次尝试的全部日志或堆栈细节。

## 怎么实现的

### 首次执行、后续循环与次数边界

<figure class="wiki-viz" data-viz="vald-f81-loop" data-kind="flow-chart" data-title="Do 与 RetryVoid 进入后切分分支：普通失败、取消、截止时间和最后一次尝试"></figure>

`Do` 执行初始回调并检查 retryable，只有普通可重试错误才调 `doRetry`。`doRetry` 的闭包每次把 f 返回的 res 写入当前结果，并给 retry 提取 `retryable,err`。`retry` 入口对 nil firstErr、nil f、maxRetryCount<=0 或在运行中上下文的几项检查会直接返回原错误。有些返回的第一 bool 语义是 cleared：例如上下文相关错误返回 true 时，`doRetry` 以 nil 值回报；看起来只是内部命名，但调用者要分清一个成功时的值和一个错误时清空的数据。

在循环里先查 dctx。尝试 f 后，若它明确 retryable=false 就停止，即使仍返回非 nil err；返回 nil err则直接成功。如果 err 是可包装的取消、DeadlineExceeded 或 backoff timeout，则将它带回，不再按普通失败做下一轮。虽然后几个条件都涉及 err 文本，但实际先用 errors.Is，因此包装后的情况也被看到；它不是按错误字符串包含关键词，也不因普通 “deadline” 文本就必命中。

其余可重试 err 记录失败，再判断还有没有尝试剩余。最后一轮直接 `continue`：不白白等待一个不会有下一条的执行间隔，也不在最后把可返回错误换成赶上的 dctx 超时。循环结束后还会在退出前观察 dctx，如果此时它已结束，才返回上下文相关错误；否则返回最后 err。这个先后次序说明了为什么最后一次后不应该画一个等待阶段，以及为什么次数没变、定时器却不必为最后多余的一次等待。

`RetryVoid` 与有返回值的 Do 在重试主体上共享 `retry`。RetryVoid 不会先自己执行 f，否则会把“首次已经失败”变成重复；测试中有初次调用已被记录为一次的错误，然后回调单次即成功。另一种错误会被传递；若 RetryVoid 的 firstErr 本就是 nil，快速返回不会处理后续函数。消费真实 f 返回值、数值、取消分类与计数路径须由接入层核对，不能仅改函数签名就假定这层补做了一次初始调用。

### 时间预算和次数预算分开算

<figure class="wiki-viz" data-viz="vald-f81-timeline" data-kind="timeline-gantt" data-title="Do 的首次尝试、可重试循环内尝试与等待：等待会由 dctx 截断或选择另一出口"></figure>

循环使用 `context.WithDeadline`，计算期限时以进入 retry 处的当前时间加时限。首次 Do 的 f(ctx) 不被这个新建的 deadline 包住；此后循环中的调用、等待以及两个分支看到的 dctx 用同一个期限。它派生于可能已经带有取消或期限的 ctx 与 trace span，所以外部更早的取消或 deadline 也可使尝试上下文结束。原始 f 耗时也会消耗已经设好的时间，既不是纯粹只给 sleep 计时，也不是每次都拥有完整的五分钟。

`timer` 在循环前用 `time.Minute` 创建，随后依据配置 Reset，退出时 Stop。对于普通一次计时，等待的是已经算出的 jdur，而非等待后下一条的 jdur。timer.C 触发时才 `dur,jdur=nextDuration(dur)`，用于下一次非最后一次的等待。图把计时器、f 和截止条件画为不同段，并不由等待策略保证 RPC 启动到达在某个毫秒。到 deadline 的观察在循环前、尝试后的等待和最后退出处都可有不同后果，错误分类依赖这些路径。

`backoffContextErr` 把结束准备转成错误：若 dctx.Err() 是 DeadlineExceeded，则用 `ErrBackoffTimeout(err)`，同时保留原错误包装关系；若上下文是被 Canceled，则返回当前 `err`，上游自己的取消会是这一类的来源之一。还有一些可能的上下文 Err，一条 errors.Join 把 dctx 和当前 err 组合起来。调用方应当用 errors.Is 查 cancellation/deadline/特定 sentinel，不只靠错误消息有没有标出 Backoff。这里的 Errorf 包装与 Retry 返回 Timeout 并不是数字次数满足就能推出的结果。

### 因子、名义上限和抖动怎样组合

<figure class="wiki-viz" data-viz="vald-f81-shuffle" data-kind="timeline-gantt" data-title="相邻等待在名义距离两侧的抵消：抖动范围随名义值而变化"></figure>

`nextDuration` 若 dur 已经达到 `durationLimit`，返回 maxDuration 给名义值、抖动值，即等待此处不再加偏移。否则先 `nextDur=dur*factor`，再给下一次加 jitter。分数值是下一次使用，不影响当前 `timer.Reset` 已选的 jdur。初始 jdur 由 New 计算；这使初次等待也已经抖动，而不是标准的确定性初始值。

`addJitter(dur)` 的公式是 `hd=min(dur/10,jitterLimit)`。当 hd < 1（浮点保存单位的长度尺度）时返回 dur；否则返回 `dur + rand.Float64()*hd*2 - hd`。所以在抽到零附近时会接近 dur-hd，抽到接近一时会接近 dur+hd，而不会精确取到上端点。它围绕当前数值做加法，一旦已经设置了 factor 增长，便把原先值加上原值的部分抖动，不上浮到另一个下一次的 factor。单位上，若把 dur 存作 Duration 的纳秒计数值，则小于一的半宽不抖动；这不等价于任意极小真实毫秒配置一定都有偏移。若 dur 太小，偏移可能使实际 Duration 为负，定时器在负值上会立即满足而非等待；因此不能把有符号差值当成一个始终正数的真实时钟区间。

举例，初始 100 毫秒、因子2、抖动上限1分钟，下一轮名义二百毫秒，可抽到约180至220毫秒的等待；下一条名义400毫秒，可抽到约360至440毫秒。半宽不是固定±10%的全上界，还受到jitterLimit裁剪，并会随增长变大。配置文件允许多个非常短的时间测试，但不意味着生产中的实际等待精确地按浮点理想值；还要经过 Duration 转换、运行时调度以及 dctx 的截断。本例是公式示意，不是实测结果。

在随机性上，源码调用 stdrand.Float64，没有按实例种子保留一组持久随机状态，也没有要求同一对象各次重试的不同调用使用者共享线性序列。不同调用方同一毫秒收到同类错误时，抖动只提供取值范围，不阻止随机值靠近或相撞，更不保证网络队列中请求到达均匀摊开。若应用同时希望限并发、按结果分流、对不可重试业务错误直接放弃，属于调用方和上层；它提供内存对象、循环和计时器等执行手段，不展开定义另一套业务消息协议。

### 名称、静默日志与并发协调

`resolveBackoffName(ctx)` 优先读 `WithBackoffName`；空白或等于 "Value" 会回落到当前 stack trace 中第一个非该 backoff 的函数名，否则用最后一个或 unknown backoff。日志和失败计量带这个名字。`WithQuietErrorLog` 标记只把每次错误输出降为 Debug，而计数并不停止；是否真的打印还由启用 errLog 和 err 文本非空等条件决定。编写故障诊断时，安静不代表成功，Error与Warning也可能只是调用层的日志分级。

普通失败记录还按名字增加 `metrics[name]`，总计已在运行中发生的失败；冷入口已拒做的次数和成功次不会自动补计，retryable=false 的非失败错误，也不走普通计数。Metrics 返回克隆的 map，避免调用者读取时与并发增量混在同一张 map；它不改变历史累计指标。`Close` 是 `wg.Wait()`，并不主动发取消信号、清空统计或立即打断计时器与重试。因此一个等待时间长的心跳需要上下文结束或退出，Close 才能相应返回；有多个在途重试时它也会等它们结束，不可当无阻塞清场按钮。

## 一次操作里数据怎么变

设想 Do 的首次尝试返回一个可重试普通错误。retry 建好未启动的等待状态和 dctx，再开始下一次尝试。如果这个后续尝试返回非重试的 InvalidArgument，调用立即结束，返回那个错误，不再继续等待。若它成功，返回相应的值；后续不会有凭空更改该结果的重试。如果普通失败还多，记失败指标，只有尚有用例次数时才会调用 timer。它到期后，名义值乘因子并重新抽 jitter，供下轮可重试失败之后的等待；不能把这件事写成每次启动 timer 就马上增加名义值。实际 RPC 的值若失败则保留最后一次的结果或错误，与内部 cleared 标记消去值的行为区分。

截止时间可落在尝试之间或等待途中。当 f 返回普通错误后要等待，dctx 可能先结束，此时以重试上下文的错误而非强制先完成 timer 或调用下一次。外部取消的清单检查也属此问题，Cancelled 的 err 等仍可返回给上层，不会简单地走 maxRetryCount 的最后 `ErrBackoffTimeout` 路径。当所有次数用尽且 dctx 还活，最后尝试的普通错误保留下来。这能解释“最后一次失败明明可以重试，却未再等一轮”的返回值：很可能是预算真的用尽，也可能最后被 deadline 屏蔽；源码有对应次序。

嵌套一层会带来另一个约束：内层尝试看到正在运行的标记后不重新开一道重试。内层返回后，外层仍按自己的 deadline 与次数决定是否继续。如果回调将同样的 err 再标可重试，就会消耗外层的一轮，不会变成“每层各自十次”的乘积。并发共享同一 Backoff 对象时，局部计时器和计数不相互改动，但 Metrics 的失败增量和日志观察会累积；WaitGroup 的结果范围是对象上由该实现追踪的在途执行。没有自动幂等性：一次已发到远端的插入究竟插入了几次，取决于具体 RPC 与重试策略，而非单靠本包名保证一次。

## 关键取舍

- **把随机偏移放在已有增长之上，并为偏移设置档位上限。** 等待组可以错开而不是机器周期同步，避免固定增长给同一重试波次的集中再撞。代价是单次等待不一定严格递增，必须看 jitter 范围；真正的无限增长也不再承诺，到达范围后为固定的上限。
- **次数预算与截止时间两个约束并列。** 重试次数可保护调用成本，时间限制照顾用户等待与资源时长；遇到外部取消则尽早结束。参数只描述各自上限，不会把失败服务的恢复概率或延迟一并设定为已知。
- **在调用体系入口分流，结合特殊错误和运行标记。** 正常错误能被转成是否重试的选择，成功和明确不可重试可提前退出；不盲目重试所有错误。这一层允许业务和上层再次包装、可被组合，但多层注入要有意识，不指望它拆掉所有正被包装的重复尝试。
- **测量与诊断与等待分开。** 日志通过 name 便于按调用名排查，Metrics 反映已发生的普通重试失败；支持关闭噪声但保留周期行为。查询与运营不能把 debug 降级、调用次数或到点标记误认作可恢复性或这次读成功。

## 边界与常见误解

- **“最大等待一定既是名义值又是实际值，而且实际严格单调增长”不成立。** 抖动使实际值可以比前一个值小。达到 durationLimit 的那次会直接取 maxDuration 和同样实际等待；负的半宽及单位边界又防止任意情况套用百分比。不要把它写成精确指数函数。
- **“每次失败都等上倍数，包括首次和最后一次”不成立。** Do 先直接试一次，retry 只在普通失败且之后还有尝试时 Reset；最后轮直接 continue，不再等。初始 jitter 在构造时算，计时来自当前保存的 jdur，非免费事后追加。
- **“错误为 nil 就一定能进一次重试，RetryVoid 可以给任意回调开重试”不成立。** 它要已有非 nil firstErr，且回调、预算等复核，f=nil也会直接还。首次返回值或错误非 nil 才进入 RetryVoid 的有效重试。
- **“收到取消之类的错误一般还是会走到预算结束，返回 backoff timeout 即可”不成立。** 取消、deadline 及 BackoffTimeout 类可被提前识别，带包装的错误也按错误链判断；上下文分支与次数用尽时的错误保留不同。不能只看调用者自己的不带包装 err，或者简单比字符串。
- **“每层都再次 Do 可以各自消耗一套普通失败次数”不成立。** 副本理应避免；此处以 context 标记阻止重新开启多次重试。嵌套入口快速退出，外层一个回调仍需要被外层的运行预算管理。可组合性不是重复加倍的固定优势，更不是无界递归保护所有 goroutine。
- **“抖动是一个固定半宽，所有客户端独立且不会发生同步”不成立。** hd 随 dur/10 与 jitterLimit 而变，均匀浮点抽样也不等于任意到达过程都均匀。恰巧重合或相关性不受这个局部算法排除；没有全集群时钟或队列协调。
- **“Close 会停止重试或清空其metrics/取消所有等待”不成立。** 它只等待当前被追踪的工作组结束；中止需要上游上下文与退出机制。Metrics 也不清零；不要据此判断服务端已无在途任务或错误已恢复。

## 源码落点

| 路径与符号 | 核对内容 |
| --- | --- |
| `internal/backoff/backoff.go` 的 `Backoff`、`Do`、`doRetry`、`RetryVoid` | 初试、后续循环和返回值 |
| 同文件 `nextDuration`、`addJitter`、`backoffContextErr` | 名义增长、抖动、到期与取消 |
| 同文件 `recordRetryFailure`、`Metrics`、`Close` | 指标、日志及等待组边界 |
| `internal/backoff/option.go` 的 `defaultOptions`、`WithBackOffFactor`、对应各参数选项。 | 默认数字、解析出错时的不同预设 |
| `internal/backoff/context.go` 的 `WithBackoffName`、`isRunning`、`WithQuietErrorLog` | 命名、嵌套过滤与日志级别 |
| `internal/backoff/backoff_test.go` 的 `Test_backoff_addJitter`、`Test_backoff_RetryVoid` | 零值边界、RetryVoid 的有限次数、不可重试和嵌套设计样例 |

## 参考

- [退避算法、循环和计量](https://github.com/vdaas/vald/blob/master/internal/backoff/backoff.go)
- [选项及各类默认值](https://github.com/vdaas/vald/blob/master/internal/backoff/option.go)
- [重试上下文与日志覆盖](https://github.com/vdaas/vald/blob/master/internal/backoff/context.go)

## 与主核 / AI 的关系

模型推理请求受到限流或短暂不可用时，重试间隔能减轻同时涌入，却不能提升模型准确率或保证不重复计费。可以把本页的层次迁移到模型网关：底层给明确的失败资格，退避决定何时再问；上层仍要对有副作用的处理判断能否安全重复、整体等待是否值得。抖动与有限预算把“坚持请求”变可配置，而不是把无限重试包装成可靠性的同义词。