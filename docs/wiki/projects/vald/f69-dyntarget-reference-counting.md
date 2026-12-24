---
project: vald
feature: dyntarget-reference-counting
title: "dyntarget 请求派生目标：引用归零先排空闲断连，重借用代号与引用挡掉旧回调"
page_type: feature
schema_version: 2
refs:
  - path: internal/client/v1/client/filter/internal/dyntarget/pool.go
    symbols: [New, Start, Stop, Acquire, Release, acquire, release, disconnectIdle, dynamicTarget]
  - path: internal/client/v1/client/filter/internal/dyntarget/pool_test.go
    symbols: [TestPool_Release, TestPool_Release_idleTimer, TestPool_acquire_failedReconnectKeepsIdleDisconnect, TestPool_Release_concurrent]
  - path: internal/client/v1/client/filter/ingress/client.go
    symbols: [New, Target, Release]
  - path: internal/client/v1/client/filter/egress/client.go
    symbols: [New, Target, Release]
  - path: internal/client/v1/client/filter/ingress/option.go
    symbols: [defaultIdleTimeout, WithIdleTimeout]
---

# dyntarget 请求派生目标：引用、空闲窗口与断连

## 先讲个场景

filter 网关既能接固定的过滤器地址，也能接请求里临时指定的地址。访问一次就断开，可能刚连上又拆掉，增加重连成本；一直保留，临时地址则会累积连接资源。`dyntarget.Pool` 为这类地址保存一个引用计数：每次实际使用记一次，归还时只减一；没有使用者后等待空闲窗口，仍然无人使用才触发断连。若窗口内又来了请求，旧计时器被取消，迟到的回调也只能在再次核对引用和代号后决定。

那个池不是过滤器实现，也不是“每次 RPC 结束立即断开连接”的包装。它给入口与出口客户端共用，但只接管不在配置地址集合中的请求地址。真正的 RPC 失败、多目标串行处理和这个池的资源决策各有出处。最关键的细节是：工具使用和归还把一个地址当成可共享资源；有些状态看起来应一起改变，实际上分别由两个锁、不同的事件和迟到的回调管理。

## 一句话职责

`dyntarget.Pool` 将配置地址与请求派生地址分开：对后者，`Acquire` 在建立或复用调用前增加一次使用引用并取消待断开任务，`Release` 归还引用；只有未关闭、无其他使用者且空闲计时仍有效时的回调才会调用 `Disconnect`，并可能移除映射记录。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f69-acquire-release" data-kind="step-machine" data-title="动态目标的 Acquire / Release：检查、计数、排空闲任务，再在到期时验证条件"></figure>

入口和出口的客户端都创建一个 `dyntarget.Pool`。客户端持有共享的 `grpc.Client` 和配置地址，由 `Target` 通过 `Acquire` 选用一个地址包装；调用结束调用 `Release`。Pool 的 `New` 保存客户端、配置地址和空闲时长，不直接管理对该客户端关闭所有连接；`Stop` 取消挂起的空闲断连，注释明确现存连接由其客户端所有者关闭。

每次 acquire 先用 `slices.Contains(p.addrs, addr)` 看地址是不是配置集合的一员。固定的配置地址不建立动态记录、不增减引用，其连接不交给本池释放。请求派生的地址才进入 `p.dyn`：记录首次见到时分配，之后的多次借入共享同一 `dynamicTarget`，把 `refs` 加一。挂在该记录中的 `evict` 定时器同时会被停止并清空，该指针空不表示连接不存在，表示当前没有受保护的挂起 Timer。

真正开始连接是另一个阶段。动态记录的 `mu` 串行该地址的 `Connect` 和 `Disconnect`；若已经连接就不重连，否则尝试 `p.c.Connect`。动态地址的连接失败会马上把本次使用退回，经过 `p.release` 决定是否需要挂空闲任务，尤其防止一个先前取消的定时器遗留下不再归还旧池的地址。整批失败则由 `Acquire` 的循环另外回滚已处理的前几个目标。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="vald-f69-pool-layout" data-kind="struct-layout" data-title="Pool 与 dynamicTarget：配置和关闭状态由池管理，同一地址的借用和等待断连由记录管理"></figure>

`Pool` 的 `c grpc.Client` 是可调用连接服务，`addrs []string` 是配置集合。`dyn` 的类型是 `map[string]*dynamicTarget`，不保证是在 `New` 里就分配，而是第一次要记录动态地址时按需创建。`idle time.Duration` 是等待时长，`closed bool` 由 `Stop` 或启动上下文取消波及，且受 `Pool.mu` 保护。该 `mu` 与外面客户端的锁无关。

一个 `dynamicTarget` 有三个字段：`refs`、`gen`、`evict`。`refs` 是未完成归还的 `Target` 使用数，不直接是某层 TCP 连接数，也不按 RPC 消息条数记。`gen` 是代号，用于区分先后安排的断开。零引用归还安排新 Timer 时会增加它，新任务带着当次代号。`evict` 是该记录受保护的 `time.Timer`，无待执行任务时为 nil。字段注释将它们归 `Pool.mu` 管理；`dt.mu` 则保护该地址真正的连接、断开动作，使两个商定的操作不能在本池中并行处理同址。

空闲时间由客户端决定。客户端配置选项 `WithIdleTimeout` 用 `timeutil.ParseWithDefault(dur, 0)`，只有值大于零才保存；构造时 `c.idle <= 0` 还会落回 `defaultIdleTimeout`。其值上注明与 gRPC 的默认空闲窗口对齐，为三十分钟。池的 `New` 注释要求 `idle` 为正，因此两个入口需要区分：客户端工厂给自己造一个合法默认值，直接构造池时应传正时长，不能靠这个池替非法零值补默认窗口。

源码逐项核对后，各字段对应各自的所有者。映射只保存运行期记录，没有在构造时提前为所有配置地址创建节点。`Pool.mu` 为读写 `dyn`、各项 `refs/gen/evict` 与 `closed` 提供临界区，真正每地址的网络操作另需串行化。两个独立的锁定范围意味着 `Pool.mu` 不能作为读取实际连接状态的锁，也不能用 `dt.mu` 代替保护整个 map 的锁。客户端 `c` 是共享依赖且由上层存活控制，不由表中的 refs 归零就自动释放。

数据结构里还有一个地址集合与运行记录集合不相等的事实。`Pool.addrs` 是固定的配置集合，`dyn` 是经由借用累计时才出现、在断开符合条件后删除的临时映射。后一次 Acquire 可能为原先存在的地址再次创建新记录，而不是找回旧定时器。记录有自己的指针身份，晚到的旧回调不能靠地址字符串相同就随便认领新记录；所以匹配会同时检查指针、引用和代号。没有动态记录不代表该地址从未被客户端用过，只代表本池当前没有保留它作为动态目标的状态。

## 怎么实现的

### 加引用先于连接，失败再退还本次

`Acquire` 逐项调用 `acquire`，如果第 i 项失败，就 `p.Release(ctx, targets[:i]...)`。这处理的是本轮此前已经取得的用法。`acquire` 内的失败除外：它已经增加了当前动态地址引用，所以在调用 `p.c.Connect` 失败后就自己调用 `p.release` 归还本次，然后返回错误，不交给外层把当前错误项重复释放。外层仅负责错误位置之前的列表。这个区别使同一实现不会因错误分两处交回当前资源，也不会漏回滚前面的借用。

动态记录创建和加计数先于 `IsConnected` / `Connect`。加了引用后如果存在 `evict`，即先 `dt.evict.Stop()` 并写为 nil，再释放 `Pool.mu`。旧 callback 可能停止得太晚，已在另一起 goroutine 启动；停止请求不会撤回已启动回调。因此不能认为清掉 `evict` 指针就让连接永远安全，真实回调仍有引用与新代号的检查。取得记录后进入 `dt.mu`，调用 `IsConnected` 或 `Connect` 时该地址的另一个池操作在串行队列中，但长时间进行的业务 RPC 并不靠它长期占用。

失败重连的情形有对应测试：地址曾用过并归还、有了挂起断开；模拟它断开之后，再由新请求尝试连接并失败。断言要求旧池对象：仍被记录，已有新的空闲任务和零引用。这里不是“失败就失败，不用再管这个地址”。源码的重复释放在 Pool 层被人为的零/负引用检查挡住，不会对别的使用方盲目减一；正常 handler 应按 Target 返回的地址归还。

### Release 是引用减少，不等于调用 Stop

`Release` 逐项转发 `release`，配置地址直接返回。对动态地址，在 `Pool.mu` 下查 `p.dyn[addr]`，如果不存在或 `refs <= 0` 就不处理；否则减一。剩余引用大于零时仅返回。引用到了零且池没有关闭，`dt.gen++` 并把当时代号局部保存。在安排回调前使用 `context.WithoutCancel(ctx)`：原始 RPC 的取消不应传播成断连任务一启动就失效，但该上下文仍可保留值等属性。然后：

`dt.evict = time.AfterFunc(p.idle, func() { p.disconnectIdle(ctx, addr, dt, gen) })`

没有在这个调用点立即往客户端发 `Disconnect`。若已经 `closed`，零引用也不会新安排任务；关闭之后复用地址计数仍会按 acquire 规则变化，但不会自动为它生成新 Timer。客户端 `Stop` 是 `c.targets.Stop()` 再 `c.c.Close(ctx)`；前者取消尚未到点的任务并禁止新的空闲安排，后者才按底层客户端关闭资源。上游客户端 `Start` 用 `context.AfterFunc(ctx, p.Stop)`，并在自己的接口返回连接监控通道。它不会通过转调 Unknown 地址来让断连重复执行。

### 到期回调：两把锁、四项不变量、一个窄临界区

回调进 `disconnectIdle` 先 `dt.mu.Lock()`，再 `p.mu.Lock()`；检查 `p.closed || dt.refs > 0 || dt.gen != gen || p.dyn[addr] != dt`，任一项成立立即解锁并返回。`refs > 0` 挡着又一次借入仍在使用；`gen` 不同说明同一记录已有更新的计时安排；映射里的对象换了则说明那一池已经被替换；`closed` 表明池已禁止空闲断连。验证通过后，先将 `dt.evict = nil`，然后释放 `Pool.mu`，**仍持有 `dt.mu`**，在锁外调用 `p.c.Disconnect(ctx, addr)`。这避免整个网络操作期间还占着全局映射锁，也避免该地址同时被本池的另一个连接操作交错处理。

若 `Disconnect` 返回的错不是 `errors.ErrGRPCClientConnNotFound(addr)`，就日志警告。之后重新获 `Pool.mu`，仅当 `dt.refs == 0 && dt.gen == gen && p.dyn[addr] == dt` 时删除该 map 项，最后释放。如果断开过程中恰好出现新借用，引用会是正数，字段也不再符合清理条件，不能顺手删除重新使用的记录。这里从不删除 `Pool.addrs` 固定配置：它只删除动态映射的过期记录。源码没有再安排失败重试；一次断开错误会被记录，清理仍受上面的条件约束。

### 配置地址为什么也不复制引用

配置地址的跳过分支处于 Acquire 和 Release 两边。它们是否已连仍通过 gRPC 客户端判断，但不会因为一次业务调用结束就挂 Timer。这样可以减少每次对配置集合查 Timer 等资源状态操作，底层的服务和其它所有者也参与连接管理。Pool 也保留了“Tx pool 已停止”与“gRPC client 被关闭”的区别：前者由测试 `TestPool_Start_stopsIdleDisconnects` 用取消 context 验证取消 Timer 并禁止随后再安排；那项测试只检查释放计划被取消，不把它当作底层连接已被 Dismiss 的断言。

原池停止后如果后续使用仍调 Acquire，函数并不读取 `p.closed` 拒绝加引用；它会照常查连接、加动态计数。`closed` 让 Release 不安排新的空闲断连，已启动回调看到它则跳过，所以不能用“Pool 停止就是所有调用都为 Unavailable”解释这段。资源中原有连接由客户端所有者负责关闭，这里没有新增全局锁死所有 Acquire。

### 暴露给客户端的是使用权而非裸指针

两种方向都经 `Target(ctx, targets...)` 取得返回客户端：`Acquire` 成功后，地址数为一返回 `specificAddrClient`，多个则返回保存 `slices.Clone(targets)` 的 `multipleAddrsClient`。它们持有 `c.c` 作为共享 gRPC 客户端，方法通过 `Do` 使用对应地址，不是把 `dynamicTarget` 对象交给业务代码。Handler 能取得的是调用句柄以及稍后调用的 `Release` 入口，无法通过 `Target` 的返回值直接修改计数、Timer 或映射。这使请求执行代码和管理连接的清理责任分开。

配置地址与用过的请求地址会经过同样的引用入口，但只有一个集合里的条目能增加动态计数。调用方应把借入视作获取一个以后还需交回的许可，而不是临时拿走地址对象的独占所有权。

### 单独停止与整批借用

`Start(ctx)` 只登记 `context.AfterFunc(ctx, p.Stop)`，不常驻一个为每条地址轮询的 goroutine。`Stop` 取得 `Pool.mu`，把 `closed` 设真并取消 `evict != nil` 的任务，然后把定时器置空。被取消的任务是否已经开始过、是否已拿到 dt.mu，都不改变这一点：它之后检查 `closed`，所以不继续空闲断连。断开保存的地址在客户端完成清理时由所有者统一负责，本池的 Stop 并不遍历映射逐个调 Disconnect。

`Acquire` 的多地址循环则专门管理一次借用包。第 0 项不需要归还已经成功的自己；第 i 项失败时，`targets[:i]` 才是本轮已经完成借用的前项，不仅要回退动态计数与安排 Timer，也同样通知前面的配置项客户端。对于在 `Connect` 内失败的那一个，内层已负责本项回退；实际走这条分支时，按字面给地址，不是给名字可以通过 `slices.Contains(p.addrs, addr)` 的原有检查直接分类。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="vald-f69-idle-gantt" data-kind="timeline-gantt" data-title="空闲窗口内重新借用取消待处理断连；借用失败需要归还本次，而不是永远保留被取消的计时器"></figure>

假设甲借用一个动态地址并已完成使用，距离空闲计时还有一段。另一次使用已经归零，不再有新使用者，回调才会在窗口后触发并核实是否仍能断开；它不会修改其它配置地址或别的动态记录。再次借入时，`Acquire` 先改变引用和排列，再发现连接仍存在而直接完成；随后归还，`Release` 按本次计数再减并决定后续计时。借入已经失败时，当前地址的引用也由 `acquire` 自身归还，调用者只好处理错误而不是在同一次里再次归还相同项。

下面把状态变化按入参和动作拆开，避免只有槽位相同便错过了更新。

<figure class="wiki-viz" data-viz="vald-f69-state-view" data-kind="state-diff" data-title="字段观察：refs、gen 与 evict 按事件变化；Pool.Stop 和 Disconnect 不是同一个状态切换"></figure>

以一个已单独连通的动态地址和空闲时长三百秒为例。甲 Acquire 后 `refs=1`，完成本轮回调后调用 Release，计数零，`gen` 增至一代，记录 `evict=T1`。甲离开后五十秒，乙 Acquire 同一地址，先加计数为一并取消 T1。即使 T1 的线程已被调度且看到原计划，它检查到正引用也会返回；不应把连接断掉。乙结束再 Release，计数零、代号增一代，挂上新的 T2，旧 T1 的代号也不满足新一轮。乙若同址借用了两次，则只分配一次使用计数、各次分别减，计零才排一组 Timer。

接着如果已过空闲窗口，T2 仍满足引用零、代号未变、池未关闭、映射仍指向同一记录，执行停止后它真的要调用 `Disconnect`。若返回 NotFound 之外错误，源码会标识某种断连失败；它没有把别处被独立关闭的 NotFound 当应用故障无限重打。若调用方在窗体还有一位长期持有者，只减当前预计次数，不会提前到看到零。并发下的测试就是多工作者借入、检查当下仍连通、归还，再等最后的使用者释放后最终才断开。

另有一条失败路径：T1 被停止后，新的地址重连返回连接错误。此时 `p.release` 又要归这一次使用；零引用把它从“已登记但连接不成立”转回到待空闲断连的条件。池中旧对象可能仍然存在，前一轮 Timer 不应已取消却消失。观察字段可发现 `refs=0` 且有新 Timer；它们没有向你承诺调用已经成功返回给客户端，失败仍返回给外层。

### 从引用到真实断连的观察顺序

引用归零、Timer 被安排、Timer 到点、底层的连接断开这四个时刻不是同一个时刻。对象表里的记录保存待处理工作，新的请求或 Stop 可能让本应断开的操作失去执行资格。读图时应先看 `refs` 与 `gen` 是否还能保持调用前的计划，再看连接动作；不能反过来只假设 Timer 存在就一定执行。记录在回调检查通过、真正断开之后还按原四条件回收，这也解释了为什么协议要在字段和网络效果之间安排时间。

## 关键取舍

- **引用先增加后建连，最后通过回调清资源。** 这样不会在狭窄空闲期内把同一个连接拆掉后又以为它仍能用，也保留了热地址在一段时间内的复用窗口。代价是断连事件落地不直接等于最后一次 Release 时刻，还要经过窗口和调度，因此无固定毫秒级保证。
- **请求动态目标与配置目标走不同清理策略。** 固定目标享长期使用权，请求目标由收集的用法决定空闲退出。避免每个配置连接都反复重建，也避免每个请求地址在池中永久常驻。这不是按域名、子网或客户端类型分类的自动拓扑推断，判据就是 `slices.Contains(p.addrs, addr)`。
- **gen、引用、映射对象一起核对。** 只用 Stop 一个标志或只看 Timer 会留下竞争：新一次借入、同记录再排一个计时器、池重建都可能发生。条件冗余换来迟到任务失效，而不是在提交给回调时以为调用就绝对执行。
- **短锁内检查、按地址串行。** 全局 map 不跨越网络断开，但每条动态地址的 Connect、Disconnect 有自己的锁。锁层次是 dt.mu 再 Pool.mu，释放全局锁才发起 Disconnect。这把锁让资源状态可用，不改变 gRPC RPC 本身延时。

## 边界与常见误解

- **引用不是路线规划数或追踪中的连接总数。** 它记录尚未 Release 的 Target 使用；一轮 Acquire 同一地址计一次，同一个业务请求多个结果不一定会续记引用。无配对的重复 Release 不保证安全：正常代码按 Acquire 成功与返回的 targets 配对，否则会把别人的持有从正数减有误。
- **空闲计时不一定创建新 Timer 对象或固定执行。** 每次零引用归还安排一个受控任务，`gen` 标识最新一次；旧回调若活着也未必断开，如果重借、池停止、记录替换或已到新代号，都可能使旧回调返回。不要把“Stop 取消所有任务”强化为“已经开始的任意底层断连都能被取消”。
- **Pool 不亲自启动连接监控也不统一关底层客户端。** Start 用 `context.AfterFunc`，Stop 取消本池任务。客户端包装另调 `StartConnectionMonitor` 与 `Close`。空闲任务断一个请求地址，与关闭整个服务客户端是不同动作。
- **请求地址被拒绝、获取失败或业务未通过也不意味着旧任务无风险。** Acquire 失败后会执行归还以满足正确配对；这不是把所有 refs 一次清空的回滚语义。对于多目标失败只归还是本次 Acquire 包裹的部分使用，client 原本已持有的独立引用不能动。
- **Pool.Stop 并不让 Acquire 新调用被拒绝。** 它只禁止空闲断连安排，取消已挂 Timer；代码没有在 acquire 检查 `closed` 而返回错误。不要据此声称停止阶段可以发出新调用，客户端自己的生命周期决定是否还可调用；但此处资源池的保证明确没有这个错误分支。
- **地址复用、热连接与泄漏是不同概念。** 请求取消也不意味着被取消 RPC 内的 Acquire 会由 context 自动减引用，完成独立 Target/Release 是调用者协议。测试的 `fakeFilter` 失败不会替代 Pool 的归还证据；本池没有在 RPC 层为每项错误自动取消一个独立 Acquire。

## 源码落点

| 源码与符号 | 关注点 |
| --- | --- |
| `internal/client/v1/client/filter/internal/dyntarget/pool.go` 的 `Pool`、`dynamicTarget` | 活动地址映射、引用、代数和 Timer 以及两把锁的分工 |
| 同文件 `acquire`、`Acquire` | 保重连回滚、全列表失败已借资源回退与关闭检查位置 |
| 同文件 `release`、`disconnectIdle` | 零才排 Timer、`WithoutCancel`、两锁验证与映射清理 |
| `internal/client/v1/client/filter/ingress/client.go`、`egress/client.go` 的 `New`、`Target`、`Release` | 实际池的创建、目标借用和回调位置 |
| `internal/client/v1/client/filter/ingress/option.go` 的 `defaultIdleTimeout`、`WithIdleTimeout` | 正值才更新，默认空闲窗口以及直接构造池的区别 |
| `internal/client/v1/client/filter/internal/dyntarget/pool_test.go` 的 `TestPool_Release_idleTimer`、`TestPool_acquire_failedReconnectKeepsIdleDisconnect` | 计时实际触发、失败重连后保留空闲清理 |

## 参考

- [dyntarget pool 实现](https://github.com/vdaas/vald/blob/master/internal/client/v1/client/filter/internal/dyntarget/pool.go)
- [dyntarget pool_test](https://github.com/vdaas/vald/blob/master/internal/client/v1/client/filter/internal/dyntarget/pool_test.go)
- [ingress client](https://github.com/vdaas/vald/blob/master/internal/client/v1/client/filter/ingress/client.go)
- [egress client](https://github.com/vdaas/vald/blob/master/internal/client/v1/client/filter/egress/client.go)

## 与主核 / AI 的关系

对主检索系统或以外部模型为推理服务的网关，临时计算端点比固定后端多变。这里的思路是把“请求还需要的连接”与“底层整体生命周期”分开：短期计数只保护在用，空闲窗口换取复用，上层的关闭才处理全资源。对 AI 系统设计，重点不是照抄三十分钟窗口，而是从最终确认的并发事件识别出必须重查的条件。只凭一次计时请求或对象引用计数略缩，不能证明后来的异步任务与当前请求共享同一用途；若能证明，也要明确取消、重建和失败回滚的作用边界。