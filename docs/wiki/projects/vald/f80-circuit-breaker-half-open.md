---
project: vald
feature: circuit-breaker-half-open
title: "熔断三态与半开探测：不是失败一千次，而是超过样本门槛后按两套阈值和编号准入"
page_type: feature
schema_version: 2
refs:
  - path: internal/circuitbreaker/breaker.go
    symbols: [breaker, newBreaker, do, isReady, fastState, success, fail, currentState, reset, trip, isTripped, recordCount]
  - path: internal/circuitbreaker/manager.go
    symbols: [CircuitBreaker, breakerManager, New, breakerStateError, Handle, Resolve, IsEvicted, FinishSuccess, RecordError, FinishError, Do, EvictAddr, Metrics]
  - path: internal/circuitbreaker/tripper.go
    symbols: [Tripper, NewRateTripper]
  - path: internal/circuitbreaker/counter.go
    symbols: [Counter, count, Total, reset]
  - path: internal/circuitbreaker/state.go
    symbols: [State, StateUnknown, StateClosed, StateOpen, StateHalfOpen]
  - path: internal/circuitbreaker/options.go
    symbols: [defaultBreakerOpts, WithClosedErrorRate, WithHalfOpenErrorRate, WithMinSamples, WithOpenTimeout, WithClosedRefreshTimeout]
---

# 熔断三态与半开探测

## 先讲个场景

某个远端地址偶尔失败。每次调用都等完整次超时再失败，会拖住调用方并继续给远端压力。vald 的本地熔断器按一个键记录每次调用属于成功、失败或忽略，在失败比例达到对应条件时停止放行；打开一段时间后再允许部分调用试探，依据新的样本选择恢复或重开。

最大的误区是把所谓“半开”理解为到期后所有请求都放行，再随机抽一半。当前实现按 `Total()%2` 决定哪些访问遇到流控拒绝，而 `Total` 包括被拒绝的忽略。也就是说，这个准入会随着一连串拒绝而变化。失败比例还须达到对应阈值。样本数本身是独立条件，半开时亦需通过准入检查；因此应把失败比例、样本量和准入检查分别核对，不能只凭一两个成功或错误判断它已经恢复。

## 一句话职责

`internal/circuitbreaker` 为每个键保存一个本地熔断器，以计数、两个可替换的触发器和时间界控制 Closed、Open、HalfOpen；`CircuitBreaker.Do` 和 `Handle` 把准入及最终结果分类接入调用，但不改变业务本身。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f80-state" data-kind="step-machine" data-title="关闭的失败触发、打开等待与半开恢复：当前状态由标志与时间读出"></figure>

`State` 是 `uint32` 枚举：Unknown、Closed、Open、HalfOpen，分别有字符串表示。Unknown 在下标中占一个位置，但正常创建后的实例在没被熔断时是 Closed。由 `isTripped` 判定是否熔断；已熔断时比较当前时间与 openExp，未过期返回 Open，过期或无有效未来时间返回 HalfOpen。它不在读取时改标志，所以 HalfOpen 的真正计数恢复要看执行成功后的反馈。

`trip` 写新 `openExp`、重置样本计数、置 tripped=1。成功后判恢复会 `reset`，清 openExp、设定 closedRefreshExp、最后清掉 tripped；这也使 Closed 的计数窗口重新开始。`closedRefreshTimeout` 默认十秒，但在 Closed 读状态时惰性判断，并不跑一个十秒定时将打开的断路器关掉。若 CAS 抢刷新成功，才清当前 Closed 样本。`openTimeout` 默认一秒；Open 到期只是状态判断发生变化，它不自动清除计数，也不会直接让回调可用。两边时间都由读取路径触发，不是凭每隔这些秒数恰有一次操作。

管理器可以用键区分目标，例如地址或按方法分配的候选。`Resolve` 返回指向某个 breaker 的 Handle，`Do` 按 key 找到已有实例或创建它。**本地**熔断不为远端设置防火墙，也不跨副本共享计数；同一个地址可能因不同键存在多个实例。`EvictAddr` 清理时会把旧实例标注 evicted，未来访问可建新实例，和它是否仍被某些调用者持有 Handle 是两种观察。

## 数据结构长什么样

`breaker` 的字段分为计数和决策材料。`count *count` 是当前统计窗里的样本，`counts *stateCounts` 是另一套按状态累计供 Metrics 观察的量；前者 reset 后归零，后者继续累计。`closedErrShouldTrip` 与 `halfOpenErrShouldTrip` 都接口为 `Tripper`，默认由 `NewRateTripper(rate,minSamples)` 建立；若某路径注入自己的 Tripper，用该对象而不再只看默认 rate 字段。`closedErrRate`、`halfOpenErrRate`、`minSamples` 保存相应选项；阈值可以不同，半开不是把全系统最后成功次数当作恢复依据。

`tripped int32`、`openExp int64` 与 `closedRefreshExp int64` 保存状态和时间点，源码用同步原子操作读写。`key`、`handle Handle` 提供键和反向绑定，`evicted atomic.Bool` 表示资源已被管理者逐出。`counts` 的每个 State 是单独的原子计数，并设有填充；它计量的是 breaker 操作返回的状态，而非这一段成功函数内部细节的时序图。`Handle` 只是一个 `*breaker`，不是复制计数器或创建另一个状态机。

`count` 分开保存 successes、failures 和 ignores，各自取出是原子读取，`Total()` 三个原子读值相加。，不依赖生成一个一致的全局快照。计数器类型没有暴露写操作，底层计数则各字段分别增加。Reset 把三者写成零，所以并发在途操作最后回报时，可以让新窗口看到部分更新；该统计不等于一次所有并发请求共享的串行时间窗。`Counter` 只暴露读数，Tripper 无需拥有整个 breaker。源码对原子的散布有 cache padding，减少不同实例之间的缓存行争用。，并不减少每个逻辑操作可能遇到的调度。

`breakerManager.m` 是 `sync.Map[string,*breaker]`，`opts []BreakerOption` 是建档器时的参数。包级 `metrics` 按键保存 `stateCounts`，另用互斥量协调冷创建和逐出，避免把每个状态读取都变成加锁。它便于保留热路径标签，而非表示进程之间共用状态。`stateCounts` 按次连接后的记录分类实际已有；对长期失联的键清理还要 EvictAddr。

### 函数回调的错误类型与返回的选择

普通错误并非一进入 breaker 就会增加 failures。`finishError` 以 retryable 判断业务层允许的重试资格，且区分 `errors.Join`、直接 `%w` 包装与自定义 As 暴露的标记，特殊标记的优先级由源码规则决定；例如测试记录联合错误中同时存在 Ignorable 与 MarkWithSuccess 时，后者优先。处理后的错误仍可 Unwrap 到原根因，但最外层状态包装一定标明这不是熔断器引致的新业务错。使用者调用 `RecordError` 可只更新状态计量而不取包装后的错误；`FinishError` 返回值包含状态，是否真的拿来替换原结果要看接入者。

### 状态何时能成为返回值

`fastState` 在未熔断就快速返回 Closed；其余通过 currentState，所以过期并不一定要当场返回 Closed。对 Open 到期后的试探，成功的回调最终可返回 Closed，但失败又触发则可能是 Open；一些非可重试或可忽略的失败也可能观察到一个正在打开的状态，却继续返回原错误。这不是所有 isReady 成功都能取得同一个状态证据。调用者若要把状态提示写到信息面，应使用当次实际返回值，不以调用前做的一次全局状态查询替代。

### 集群层面的熔断适用范围

这里不宣称每个 Vika 或整个服务部署共享把握器；本次源码说明的是每个 breakerManager 按 key 保存对象，包装在调用上才有参与机会。多节点彼此独立，所以同样的 RPC 可能在一个节点受拦截，而其他节点仍发请求；多个并发 key 也可能代表不同目标，以地址或地址与方法的分组为准。若一个调用发生熔断判定，只取消本地抢先的回调也不会自动重新安排另一个副本，更不会在这种情况下“回退总核”。故障传播、哪个层有替代路径和如何汇总是个业务系统的问题。

## 怎么实现的

### 建立淘汰有限的计数与判断边界

<figure class="wiki-viz" data-viz="vald-f80-gates" data-kind="matrix-grid" data-title="RateTripper、半开准入与错误分类：满足比例前先满足严格样本量"></figure>

默认的 `RateTripper` 先读 success 与 fails，`fails+successes <= min` 时返回 false，之后才比较 `float32(fails)/float32(successes+fails) >= rate`。门槛是大于 min，不是等于；默认 `WithMinSamples(1000)`，因此样本正好一千，即使全失败也还不能借此比例跳闸。忽略次数不进入这个比率分母，但 `Total()` 包括它，所以在半开准入中两者明显不同。安装自定义 Tripper 时可以不用这套比例，但当前管理器和 Handle 没把半开流量控制变成可替换的接口。

默认 breaker 选项把 Closed 的 rate 设为 0.7、HalfOpen 设 0.5、minSamples 一千，Open 到期一秒，Closed 刷新十秒。选项可设置在零到一之间的值，min 至少为一，时间字符串须可解析；遇到普通选项失败时记警告继续，只有关键选项错才让建档 New 返回错误。一个 `breaker` 仍可能持有部分默认和部分覆盖值，不能只说“配置错了会全部退回默认”。创建时若没有自定义 Tripper，才按调整后的阈值构造；注入与位置顺序、是否 nil 都会影响结果。

<figure class="wiki-viz" data-viz="vald-f80-curve" data-kind="curve-plot" data-title="最小样本门槛的对照：达到等值并不触发，需超过门槛再比较失败率"></figure>

为了直观，取自定义 min=3、Closed 阈值0.7为例。三个样本全部失败，n=3仍未过“严格大于”，所以不能仅仅因为比率1.0就说一定已跳。再出现一个失败，n=4、失败4，比率1.0 >=0.7，Closed 可以跳；若三条失败后面四条成功，n=7、比约0.4286，就不会按0.7跳，尽管失败条数绝对值已较多。该例子只是条件计算，不代表实际阈值、观察窗口或总延迟的分位数。半开默认0.5可能需要超过样本门槛且比例够高才继续阻断；成功反馈也要有足够总样本、比例足以称低才可恢复。固定失败条数不能取代这些条件。错误率中用实测样本，若前次计数被 reset 或 CAS 刷新，就不能跨窗口简单累积。

### Do 先看准入，再运行真实回调

<figure class="wiki-viz" data-viz="vald-f80-door" data-kind="flow-chart" data-title="一次调用在准入、回调与分类之间的路径：打开拒绝、半开流控与其他结果分别计数"></figure>

`breaker.do` 先调用 `isReady`。Closed 返回准行；Open 给出 `ErrCircuitBreakerOpenState`，`do` 对这一拒绝做 onIgnore，立即返回 nil 值和状态 err，不调用 fn。HalfOpen 当 `count.Total()%2 == 0` 时给出 `ErrCircuitBreakerHalfOpenFlowLimitation`，也记 Ignore。Odd Total 才继续。因为 Ignore 重复加进 Total，连续被拒绝的调用间隔会改变准入结果；它不需要每两次调用重新掷硬币，也不赊欠或延迟，也没有一个可以覆盖所有正常 Profile 的概率配置项。失败 trip 或成功 reset 的计数归零，也会让这个奇偶序列重新起算。

准入通过后才真正调用 `fn(ctx)`。`fn` 返回 nil error，控制走 `success()`：先 onSuccess，再判断是否可恢复。只有 isTripped 且当前状态仍为 HalfOpen，同时 successes+fails 严格大于 minSamples，并由 halfOpenErrShouldTrip 判定不触发时，才调用 reset 并返回 Closed。处于 Open 时不会先因成功恢复；半开下普通成功即使样本还少，计数器仍增加。函数返回行为与状态需要分别查看：成功回调的 data 在非 nil 的 err 路径可能消失，准确看 do 的返回。

`fn` 返回非 nil 的错误则进入 `finishError`。`retryable` 是一层筛子，它先识别特化成功标记的包装；即便原 err 非 nil，也按成功记账并把底层 error 解出来继续返回。这里不是把业务错误隐藏为 nil，也不是转成成功的 vector。Ignorable 会失败跳过正常统计，继续返回可解包错误。Context.Canceled、DeadlineExceeded 的 sentinel 及包装形式也划出普通可计失败。普通业务错误受调用者给的 retryable 条件影响。`do` 的内部使用 true，`Handle.FinishError(err,retryable)` 与 `RecordError` 则可以直接接收对应的值；不同入口不要把可重试资格和历史总数混为一谈。

对普通失败先 onFail，再取当时状态：Closed 用 Closed 的 Tripper，HalfOpen 用半开 Tripper，满足即 `trip`。例如半开收到计入的失败会更新比率并可重开；Open 分支本身不会再走这层 fail。如果没有停止，就保留原值返回。最后 Do 或部分 Handle 方法会以 `breakerStateError` 附加状态信息，该错误可 Unwrap 原来的 err，不意味着码或消息改写成另一个业务故障。

### 两套计数不可拿来互相替代

状态层的一个小细节很好说明：Closed 下 future expiry 内的 `currentState` 不必刷新样本。原来的计数从最近建立、reset 或 CAS 选中的过期点开始。多个调用者即使同时读到 Closed，也只有拿到 CAS 的那个负责 reset；刷新时间未到不做刷新。此处的竞争与正常计数增量是并发的，所以不能把源码一行的 reset 或检查解释为“有一个原子批处理暂停所有 RPC”。`currentState` 也不改 tripped/openExp 来干扰已发生的 trip，避免旧状态观察抵消新熔断。普通读写 atomics 能避免许多数据竞争，但它们的取值本来不是同一个锁里的完整事务。

`Metrics(ctx)` 按键返回已出现过的状态次数，返回内容只包含计数非零的项。它在每个 Do 或返回计数的调用里记状态，包括被拒绝为 Ignore 的调用，不是直接用 successes/failures 去比。状态统计的累计可能大于当前样本数，因为这些窗口会刷新、trip 和 reset；不能拿观察表之和推断当前比例。`EvictAddr` 在对象上设 evicted 并移除 map 及共享指标项，延迟执行的反馈检查这个标志不再更新旧槽；以后用一个键访问如果重新创建，地址不再保留此前的打开状态。

### Handle、管理器与回收

`manager.resolveBreaker` 先无锁快查，冷未命中时进入锁并重查后创建。创建成功以后给 breaker 挂同一键对应的共享 `stateCounts`，然后写 map。`Resolve` 直接返回该 breaker 的内部 Handle；`Allow` 走准入，不承担后续完成记录；调用方必须走相应的 `FinishSuccess`、`FinishError`、`RecordError` 等反馈接口，并根据自己的逻辑控制流程。`RecordError(nil)` 或 `FinishError(nil,...)` 按成功，未准入的 RPC 仍由调用者决定是否报给 Handle，不为此多一层自动远程调用的假象。

直接使用 Handle 可以减少 gRPC 热路径重复查 manager 的开销，但要留意它持有旧对象的事实。`IsEvicted` 返回是否为 nil 或 evicted；逐出并不自动取消已经持有该 Handle 的调用，所以晚结束的记录可能被丢弃为观察数据，依然会返回给真正调用者。新的 Do 会查找新对象。该处的舍弃跟熔断业务结果不能画等号；远端真正会做什么、写有没有发生还为各调用所决定。EvictAddr 支持精确键或以 `/addr` 结尾，找到多个键分开处理；是因为不同方法的存在分别统计资源和指标，并不是清理其他无关地址。

<figure class="wiki-viz" data-viz="vald-f80-manager" data-kind="arch-layers" data-title="键定位、直接句柄和指标资源清理：管理与记录分别负责"></figure>

## 一次操作里数据怎么变

例如新建一个 breaker，从 Closed 开始。随着回调返回，成功、普通可重试失败或其他被标注为 Ignorable/取消的错误分别改变计数或只走例外分支。普通可计数失败在小于或等于最小样本时绝不因比例跳过，而忽略类既不增加 failures 也不增加 RateTripper 的总样本，却会把 `Total` 变高。如果半开触发拒绝，那个 Ignore 也会改变后续奇偶机会。档案统计之一被 reset 后，原窗口的比率就没有了，但观察状态表仍是累计，不随它一起逆退。

假设样本量已过门槛、少部分失败且比率达到 Closed 的阈值。一次普通失败会调用对应 Tripper 并得到 trip：此刻 tripped 置一、Open 截止时间设好、样本归零。之后在原定窗口里 Access 未获准。若未到 expiration，函数就交给调用者 Open 错误并把这次拒绝反映为 Ignore；而没有一次记录外部机器状态切换的操作。到点后读取可得到 HalfOpen；偶数 Total 访问先被流控，奇数可进入试探，可能掠过一条 RPC 错误或成功。一旦计入成功总数到相应恢复门限进而检查 halfOpenErrShouldTrip 是否为假时，就成功后 reset 成 Closed。这是状态选择的最终依据，不是远端实际成功率在时间上准确的一半。

`Metrics` 还可以告诉开发者调用实际进入了哪些返回分类，而不会把 fn 成功误算为在此刻 Closed 的所有统计。直到 `EvictAddr` 清掉某些地址的键，旧 Handle 上赶上来的回调因 evicted 可被忽略过 metrics，这不应借以承诺远端在途请求都被撤回。新访问可能得到另一实例，不会直接继承旧地址刚在那个时刻的 Open 截止。本地在途的请求也可能在另一实例或别的主机上，因此请求可能在进入 Open 之前就已经离开发送端，后续的另一次请求需要由调用者决定是否重试。

## 关键取舍

- **失败比率与最小样本并存。** 少量失败率看起来达到阈值，仍不应让一个低样本导致马上开路；足够多的样本后才比较失败比例。代价是低于门槛时保护不即时，持续失败的请求也可能走完这段时间。
- **Closed 与 HalfOpen 各阈值，而不是恢复时使用相同规则。** 两种阶段的风险判断独立，半开可以用更敏感或不敏感的比例由部署决定。两个 Tripper 可替换；但未注入时仅是最终选项配好 rate 和 minSamples，并不会用全局默认替换明确的配置。
- **半开用访问奇偶限制试探并记忽略。** 实现简单且以计数顺序区分交替访问，但拒绝本身也改变计数，不能描述成严格独立的百分比或每次随机抽样。要评价可用性时应按代码轨迹检查其准入节奏。
- **本地计数和清理胜过集群状态同步。** 每个键一份决策对象使正常调用不必协调远端。代价是各进程可能分别闭环，EvictAddr 只是本管理器清理，不是把此状态广播到所有使用者；已取得 Handle 与在途结果的竞争仍需读调用上下文。

## 边界与常见误解

- **“连续失败一千次就会熔断”不成立。** 默认 minSamples 是一千，RateTripper 要求 successes+failures 严格大于它；刚好一千即使全部失败也不触发。忽略数不是 RateTripper 的分母，但用于某些其他准入判断。
- **“半开固定随机放一半或只放一个请求”不成立。** 代码按 `Total()%2 == 0` 控制，Total 包括 Ignores。被拒本身能改变后面的奇偶，恢复/trip 又会归零。成功后的样本数不足时亦不会贸然 Close。
- **“isReady 返回 HalfOpen 就所有请求恢复发送”不成立。** 状态为 HalfOpen 还要过偶/奇准入，闸门返回流控错误时不调用 fn。Open 到期的判定只依钟，不是计划任务逐个唤醒后全部放量。
- **“任意失败都会累加 fail，任何成功一定恢复”不成立。** MarkWithSuccess 是错误却按成功记账并保留底层 err；Ignorable、包装的取消/deadline 与 retryable=false 有排除路径。半开成功也须总样本达标且半开 Tripper 不出真才 reset。
- **“读到同一个 breaker State 的两个调用有一次同步快照”不成立。** Count 的多项独立读取相加，状态判定与 callback 结果之间存在并发窗口。代码使用原子和特定 CAS 保护几项转换，但不是整个外部系统有顺序一致事务，也不替重试的 RPC 做幂等。
- **“metric 的分类数量是当前成功/失败分母”不成立。** 观察表按状态分类即累计历史；被拒绝为 Ignore 也是一类。breaker.count 的 reset 与此表的累加是不同资源。Metrics 一开始也可无条项，不代表失联或自动可用。
- **“EvictAddr 之后所有旧 Handle 立即停用，新调用会继承旧 Open 状态”均不成立。** 清理会标 evicted，并删除映射，新 key 查找实际可能是新 Closed 对象；另一些已持有的 Handle 仍在途，不能被这次删除抹掉其动作。
- **“熔断会取消请求/制定永久的标签”不成立。** 熔断状态是各本地调用控制；真正的 fn 是否被调用由准入控制，执行后结果是否重试、是否改码、是否记录到某处不是这个 breaker 替调用方决定的全部策略。

## 源码落点

| 源码与摘要 | 重点 |
| --- | --- |
| `internal/circuitbreaker/breaker.go` 的 `breaker`、`currentState`、`trip`、`reset` | 三态推导、到期、清除和刷新时点 |
| 同文件 `do`、`isReady`、`success`、`fail` | 准入、奇偶限制、两套样本与反馈 |
| `internal/circuitbreaker/tripper.go` 的 `NewRateTripper` | 失败率比较和窄样本门限 |
| `internal/circuitbreaker/counter.go` 的 `count`、`Total`、`reset` | 三项独立计数与归零 |
| `internal/circuitbreaker/manager.go` 的 `Do`、`FinishError`、`Resolve`、`EvictAddr` | 取证入口、包装、Handle 与回收 |
| `internal/circuitbreaker/options.go` 的 `defaultBreakerOpts`、`WithMinSamples` | 默认值与阈值配置约束 |

## 参考

- [熔断状态、换算与反馈](https://github.com/vdaas/vald/blob/master/internal/circuitbreaker/breaker.go)
- [管理器、Handle 与统计](https://github.com/vdaas/vald/blob/master/internal/circuitbreaker/manager.go)
- [比例触发器](https://github.com/vdaas/vald/blob/master/internal/circuitbreaker/tripper.go)
- [熔断选项](https://github.com/vdaas/vald/blob/master/internal/circuitbreaker/options.go)

## 与主核 / AI 的关系

模型推理或向量检索依赖的远端同时承压时，频繁等待失败会占住调用者和后续请求。熔断用本地样本阻止对已知高失败状态的持续准入，保护的是调用链而不是模型本身的准确率。迁移到 AI 服务时，不能只设一个“失败多少次”的计数器：还要确认哪些回应应统计为失败、什么样本量足以支持判断以及恢复对象可能还容忍多少错误。这里允许失败率、最小样本、两套判定和有限的半开流量各自有清晰语义，同时提醒不要将本地状态当成模型质量或全局集群确已康复的证明。