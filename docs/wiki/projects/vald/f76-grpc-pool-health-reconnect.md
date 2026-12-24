---
project: vald
feature: grpc-pool-health-reconnect
title: "gRPC 连接池槽位与健康重连：状态观察、CAS 换槽与等待关闭"
page_type: feature
schema_version: 2
refs:
  - path: internal/net/grpc/pool/pool.go
    symbols: [Conn, poolConn, newPoolConn, watch, getState, Close, pool, init, grow, slotAt, loadFrom, casStore, refreshConn, Connect, Reconnect, Disconnect, dial, getHealthyConn, Do, Get, IsHealthy, Len, Size]
  - path: internal/net/grpc/pool/option.go
    symbols: [Option, defaultOptions, WithSize, WithOldConnCloseDelay, WithDialTimeout, WithBackoff]
  - path: internal/net/grpc/pool/pool_test.go
    symbols: [TestPool_refreshConn_dialFailure, Test_pool_healthChecksDoNotStoreState, Test_newPoolConn_watch]
---

# gRPC 连接池槽位与健康重连

## 先讲个场景

一个目标 host 上打开多个 gRPC 连接，其中某个成员断开并不等于整池失效。若每次取连接都使用相同的槽，那么即使其他成员还健康，请求也可能继续交给坏的它。vald 在这个小池中用数组槽位分别保存连接，并用轮转起点寻找可用的成员。发现成员为 Shutdown，或发现需要的槽尚未填上时，可以刷新相应位置；如果还有一个处于 TransientFailure 的成员，它也能作为后备。

这不是一个含有任意并发数的抽象信号量。它包含真实的 gRPC ClientConn、连接状态观察者、替换连接时的比较操作，以及旧对象退场的等待窗口。有些调用只看已发布的连接状态，有些会真正拨号，有些只提交一个异步刷新然后立即返回。把“取上一条连接”“池当前健康”“远端某条查询成功”混为一谈，会让故障定位发生偏差。

## 一句话职责

`grpc/pool` 的 `Conn` 按目标地址提供连接池操作：`Get` 选择一条可交给 RPC 的连接，`refreshConn` 针对当前槽用原子 CAS 安装新连接，`IsHealthy` 判断整体健康策略；连接观察、重连与关闭分别由其状态、拨号逻辑和等待策略实现。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f76-layout" data-kind="struct-layout" data-title="池的槽数组、poolConn、gRPC ClientConn 与单独发布的连接状态"></figure>

`Conn` 接口暴露 `Connect`、`Disconnect`、`Do`、`Get`、`IsHealthy`、`IsIPConn`、`Len`、`Size`、`Reconnect` 与 `String`。`Get` 在有合格成员时返回 `*ClientConn` 和 true；`Do` 的文档和实际入口先从 `getHealthyConn` 选择，再直接执行传入的 `f(pc.conn)`。这个包的 `Do` 本身没有像上层多地址客户端那样重试或重选另一条连接，回调有错误直接向上给调用方。实际 RPC 重试、是否切换或等待后续槽应在调用层另看，不能只看这个函数名。

池的默认大小由 `defaultPoolSize` 给出，是四，`WithSize` 拒绝小于一的替换。默认 dial timeout 一秒，oldConnCloseDelay 两分钟，还有端口扫描范围、可选 DNS、拨号 backoff、池自己的 errgroup 和 metrics。`New` 先保存默认和指定选项，地址为空报错；随后初始化槽并解析地址，在需要时找端口或模型地址等。它还会执行一个初始 dial 检查来验证可达性；这次检查失败与后续的异步补充槽错误并非同一个返回通道。能够从 `Get` 得到可用指针，仍不等于库能担保远端所有服务。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="vald-f76-conn-observation" data-kind="sequence-diagram" data-title="连接状态 watcher 和 Close：初值、状态改变、读取者与终结发布"></figure>

`pool.connSlots` 的类型是 `atomic.Pointer[[]atomic.Pointer[poolConn]]`。一层是数组的引用，便于同时进行增长或清空等替换；每格是指向某个池成员的原子指针。一个成对的值是数组指针和其内部每个槽的指针：把外层整体换走不会替你在没有同步的情况下重写所有旧读取者，而槽的 CAS 可判断自己替换的是不是读到的旧 pc。`poolSize` 是原子数量，`Len` 用槽数组的长度采样，不代表此刻健康数量；`currentIndex` 是独立缓存行的轮转索引，另一处 `Size` 与增长的读取必须配合边界保护。

`poolConn` 只是三项字段：`conn *ClientConn`、`addr string` 与 `state atomic.Int32`。`state` 存的是外部 `connectivity.State` 加一，零用于没被 watcher 更新的情况，这时 `getState` 会读真实连接。Shutdown 由 watcher 或 Close 写入，`newPoolConn` 会在非关闭初始值上启动后台 `wait`。健康采集不是本地不断尝试所有标志，读取者主要消费这份发布状态；槽里仍保留实际连接指针，给 RPC 层取用。

池还持有 `slotsMu`、`closing` 以及可替换的配置组。`grow`、安装新成员与 `Disconnect` 的关闭清理需要有序，这样增长不会用先前快照里的老新成员填回已经清过的池，刷新也不能在清理后把对象留回槽中。`dialOpts`、目标地址、backoff 与 errgroup 等更多是建连机制输入；`dnsHash` 在相应连接路径中记录摘要，不能替换为一条一直都有的健康证明。数组指针原子化不是一个全局互斥锁，也不是无需考虑观察滞后的版本快照。

### 连接池状态、指标与字符串表示

`IsHealthy` 的每轮遍历负责检查池成员，但“健康统计”与 `getHealthyConn` 的找到即返回是不同过程。前者把每个可看到的槽纳入计数，并能在启用指标时把普通池地址和成员地址各自的当前计数写到全局映射中；后者的目的只是尽快找到一条可交出的连接。`Metrics` 的键可以是池地址或成员地址，值不是调用次数，也不在计数随重试累计。比较跨时刻的故障要看探视时的覆盖与它实际统计了哪些槽，不可把指标值的减少直接说成某个具体 TCP 连接一定已关闭。

`String` 也说明池记录哪些身份与运行量：`addr`、`host`、`port`、是否直 IP、DNS 是否启用、摘要、槽数、配置大小、当前轮转索引，以及超时、旧连接关闭窗口和 closing。`String` 会打印当前记录的字段，并不检查每个连接或充当当前状态快照。若需核验健康，使用健康检查与具体调用结果；若要了解配置，区别纯记录值与当前已发布或已装置的对象。`port`、`startPort`/`endPort` 与扫描逻辑处理解析失败的本地地址；扫描同样每次受当前上下文约束，不等同于客户端总会扫端口。

### 跨越多个成员的故障与释放

`dial` 在内部用拨号函数调用 `grpc.NewClient`，检查返回的 ClientConn 状态；不是只在构造时查一次就不管。正常返回前若健康条件不满足，要看是否为 TransientFailure 来保留重试对象或关掉并返回包装错误。带 backoff 时由真正的拨号策略控制可能尝试。这个层面的成功后仍只代表连接构造和当时检查，不代表一次查询的自然语言结果正确。另外，`Reconnect` 的强制参数和整体健康条件为重建增加了接口，而一个超时、并发增长或关闭状态会让程序先结束当前路径，不会忠实地把每次重试列表都直接送给调用方。本页把它与仅替换某槽的辅助动作区分。

## 怎么实现的

### 交换的胜者谁来清理

### watcher：只让状态的变化发布

`newPoolConn` 创建时先读取连接，初始值以 `st+1` 存，不把 `Shutdown` 启动另一个循环。`watch` 用 `WaitForStateChange(context.Background(), st)` 来等待下一次变化，再读取新状态并写发布值，到 Shutdown 自己结束。健康检查不需要每次取锁调 `GetState`，取原子号即可，且这个状态可能滞后 watcher 的唤醒调度，滞后不等于连接不可继续工作。代码注释和测试强调，`IsHealthy`、`getHealthyConn` 的世界观是读取，不能把刚刚读到的旧状态写回原子，覆盖 watcher 已经发布的新值。测试里有保持 Ready 连接、塞进人工状态标记来验证读者不覆盖的用例。

`poolConn.Close(ctx, delay)` 则先写 Shutdown 的编号，再读取真实 `ClientConn.GetState`。如果已在 Shutdown 直接返回；若处于 Idle、Connecting、Ready 或 TransientFailure，会尝试 `conn.Close()`。若此后真实状态已经 Shutdown 就成功返回，否则进入有限的等待循环。循环 interval 是 `delay/10` 后夹到至少五毫秒、至多五秒；等待以 `context.WithTimeout(ctx, delay)` 为边界，定时检查实际状态并再尝试关闭。ctx 到期时它返回 nil，底层关闭错误只被日志记录，不能把 nil 当作已完全关停的证书。具体模式名称的可用性、Close 下线的顺序，应由 grpc 与已有状态解释；这里的代码没有重新实现底层连接协议。

### Get：选择路径与补槽不是同一个预算

<figure class="wiki-viz" data-viz="vald-f76-health-selection" data-kind="step-machine" data-title="getHealthyConn 的三轮方式：候选状态、缺口补建和 TransientFailure 后备"></figure>

`Get` 与 `Do` 都经 `getHealthyConn`。nil、closing 及实际无法得到槽都会使它为 false；返回后 `Do` 转成 `ErrGRPCClientConnNotFound(p.addr)`，`Get` 则直接交回二元值。池大小未必等于可用连接数，`Len` 或 `Size` 也不能当作当前健康数。`IsHealthy` 是不同的批量诊断：它遍历可读到的槽，普通地址只要至少一个健康成员为 true，而该池地址为直 IP 时，再要求健康数量等于槽的数量。其 `enableMetrics` 另能按地址发布当次健康计数，更新是覆盖本次观察，不是随时间累加。有个健康的池不保证此次轮转交出的每个成员都健康。

`getHealthyConn` 一开始决定是否取用和从哪里开始。当前索引以 `Add(1)-1` 对槽数取模，形成轮转起点；大小为一则不递增。第一遍依次读取，看到 Ready 或 Connecting 返回该成员。看到 Idle 会发 `Connect()` 并返回这个成员，不会接着挑另一个更靠后的连接；看到 TransientFailure 此时跳过，Shutdown 也跳过。这能利用底层 grpc 异步进入连接状态的机会，并未保证这次回调的 RPC 已在就绪连接上收到响应。

第二遍若无返回候选，就按原轮转顺序收集尚未填上的或 Shutdown 的槽，形容成需要刷新的空缺。若遇到 TransientFailure，不妨把它当空缺：记下 tf 并停扫。若它出现，剩下的空槽先经共享 `p.errGroup` 提交，之后返回 tf；第二遍在这个 tf 上中断，不把后面未查槽当负责对象。此时补建可继续异步，当前选择并没有为刷新等待；如果空槽多于可用槽或有历史对象被清掉，仍可能看到 tf 先返回。它也不是重连失败的化合物；刷新队列的异步错误不是这一条 Get 的返回值。

若不存在 tf，只有可用的 rc 才会开始同步等待刷新：为它们建局部 errgroup，按配置调用 refresh、随后 Wait。Wait 本身把刷新组的错误上返，getHealthyConn 在错误时返回 false。如果成功，必须重新读当前槽数组，再作第三遍：返回仍是一个非 nil、非 Shutdown 的真实连接，否则返回 nil。第三遍防止增长与并发刷新后只看已经过时的入口数组。整条路径把“需要拨号”与“需要等当前刷新完成”分开；不是每一次重连都立刻阻塞原调用者，也不是每一次都忽略拨号失败。

### refreshConn：拨通与安全占据槽是两个成败条件

<figure class="wiki-viz" data-viz="vald-f76-dial-refresh" data-kind="flow-chart" data-title="refreshConn：依据旧 pc 的状态，拨号后以 CAS 决定新成员是否替换旧槽"></figure>

`refreshConn(ctx,eg,idx,pc,addr)` 先看 `p.closing`，关闭中的池不做新拨。已有 pc 与目标 addr 相同时，如果实际 GetState 是 Ready 或 Connecting，不重新拨；Idle 触发 `Connect()`；TransientFailure 保留给驱动重试；只有 Shutdown 才进入新拨号。这个判断读取真实连接状态，而非直接仅信 watcher 的旧发布；地址不相等亦要拨新目标。池的变化、客户端传递过来的状态及下一动作有不同的来源，以为“用状态原子一个字段即可涵盖条件”会出错。eg 为空时用池自身 errgroup。回调里 `p.dial` 先经 `grpc.NewClient(addr,p.dialOpts...)`，若设置池 backoff，会从该驱动尝试中返回错误和重试意图。健康检查未通过时，TransientFailure 可以保留给驱动，其他非健康状态则关闭。New 自身在这个函数的生命周期外还有初始可达性检查，不能把后续异步刷新错误吞掉当代码没失败。

成功的连接封为 `newPC := newPoolConn(newConn, addr)`。随后在 `slotsMu` 内读 `closing`，并用 `casStore(p.getSlots(),idx,pc,newPC)` 把原先读到的 pc 作为预期旧值。只当当前槽仍是那个指针、数组仍允许该索引、池未关闭，才会指向新成员；否则交给该次异步刷新处理自己的新对象。安装转动后，旧 pc 才通过 `Close(ctx, oldConnCloseDelay)` 获得退场时间。不能写成两个成功检查就可直接覆盖槽，否则可能把并发者已拨好的对象丢掉，或把关闭后的新连接留在池里。CAS 失败或 detected closing 时，替换失败的是本次拨的 newPC，应关闭它而不是无条件关旧的。该调用通常立即返回，刷新组等待完成依赖分派用的 errgroup；它返回 nil 也不足以证明某个槽已成功安装。

### 连接、注销与最后边界

`Connect` 可以在直 IP 或 DNS 关闭时走单目标分支；DNS 查找为多个 IP 时调用 `connect`，初步把新地址映射到槽并可能扩大池大小，再刷新各槽。这是建连路线，不像 `refreshConn` 只理解单个槽编号；结果可以伴随某个地址的成员，而不是所有成员永远同 IP。`Reconnect` 另外支持强制或按健康状态重建，`Disconnect` 会标记 closing、执行池的清理并与增长、刷新有序；不能只说最后把指针放 nil 就覆盖了取消和并发尝试。`flush`、`grow` 与异步刷新之间还会碰到对方换过数组，因而第三遍重新取与槽 CAS 承担了关键作用。新连接的初始化追踪、pool metrics 与拨号 cache 同这些逻辑交织，但不等价于每一槽有一条自主不间断的健康探活线程。

### 用多长时间有时比次数更直观

`oldConnCloseDelay` 表示替换后等待旧连接的窗口，不是池在服务不可达时放弃尝试的整个上限。`dialTimeout` 是拨号配置，`WithBackoff` 或池的 errgroup 是另一机制。由于 timers、goroutine 与 wait 组可以让刷新跨越原调用返回，读图不能把它折成几次固定 RPC。关闭时驱动使状态过渡并调用底层 Close，若等待窗口内仍不能确认，返回仍可能为 nil；这切断的是本包装的继续等待，不告诉你远端已回滚。

<figure class="wiki-viz" data-viz="vald-f76-wait-close" data-kind="step-machine" data-title="Close 的退场流程：先发终结标记；如未立即结束，按间隔查看再试，有限窗口到期可返回 nil"></figure>

## 一次操作里数据怎么变

设池有四个槽，请求用轮转起点找到候选。若其中一个槽真正是 Ready，本次 Get 就返回它，旧的 Shutdown 槽可以留着；不是每次取连接都会顺带完成所有修复。若看到一个 Idle 成员，先让它进入连接流程便交出。若看到 TransientFailure，其余空槽可以先提交异步 dial，但当前返回的仍可能是那个 tf 连接，真正的业务 RPC 可报出自己的失败。数据库、远端业务和连接状态各有自己层次。

若第一遍没有可返回的成员，且不存在 tf，则选中的空槽或 Shutdown 成员交由刷新组拨号，Get 会等这个局部组的 Wait。拨成功后会有新 poolConn 及 watcher；然而只有 CAS 成功才能在之后的 Get 中作为新对象出现。若这次新拨完成前另一个刷新已安装连接，此拨号失败方会关闭自己的新成员；不应用最后一个完成者一定获胜来推演结果。如果新成员装进槽，该次调用才进一步接手旧对象退场，旧成员的 watcher 和等待循环按自身状态结束；在途调用并不因此被自动回滚。

`IsHealthy` 每次重新遍历，普通地址会接受至少一个可工作成员，直 IP 地址还看槽数是否都在健康集合中。所以四条槽中只有一条好时，普通 health 可以为真，但 getHealthyConn 从轮转优先选到那条未必，RPC 仍由调用者最终判断。指标按地址覆盖，并且本次没有成功访问到的连接不在这条解析循环里被当成健康对象补入。池的数个布尔/计数/句柄并非业务向量的副本；这里流转的是 gRPC 传输资源和状态，并非图索引向量。

假设较早的一轮读到了三号槽的旧指针，另一个刷新把它换成新连接。较早一轮也拨出一份新成员，持锁后发现槽已并非它读到的旧值，CAS 就不能把更晚的冠军覆盖掉。它没有拿到归属，就关闭自己多拨出的对象；不等于拿赢家的新连接去退场，也不用等待某条 Get 来触发它的清理。增长把槽数组加宽时，旧数组的操作按操作代码的读取规则处理；若只看原长度的旧切片，可能漏看新增槽。外层 `connSlots` 的指针转换、内层 atomics 和 `slotsMu` 把对象归属说清楚，不能靠某些数组恰好循环覆盖来承担并发安全。

## 关键取舍

- **按槽持有连接并用原子供读。** 一次只选成员，不需要让所有 RPC 串行过全局锁。连接有独立指针，便于把一个 Shutdown 槽替换，而不清空其它；代价是发布状态可能滞后，调用时仍有独立的网络失败。
- **不在每次 Get 都同步拨号。** 有 idle、connecting、现成 tf 后备和多 lane 异步补建，避免一个坏 slot 导致所有取连接一直等待。不缺成员的调用可以立即继续，但得到一个非 Ready 对象的错误仍需上层读；诊断 sweep 看健康数而不是猜某个对象一定可用。
- **用 CAS 和增长/关闭协调胜者。** 不要看到新连接健康就覆盖所有对象，因为另一个刷新可能也正在更换同一槽。避免漏关拨出的连接，避免往已经清理的池回写。优点有正确的资源责任，代价是路线多，需要看 closing 与旧 pc 真的原样匹配。
- **换槽后继续保留旧窗口，而不是用粗暴终止承诺。** 旧引用可能被业务暂时持有，限时关和基于真实状态再尝试提供退场；oldConnCloseDelay 是等待与关闭动作的参数，不是所有请求的一个全局超时。

## 边界与常见误解

- **“Get 为 true 就保证紧接着 RPC 成功”不成立。** Connecting、Idle（会触发连接）或 tf 后备也可能被选中；状态观察本身有异步滞后。健康检查 bool 描述的是所选对象/池状态，不替代对远端业务返回错误的处理。
- **“池里有一个健康连接等于整个池健康”不成立。** 普通地址的 IsHealthy 的确可能只要一个；直接 IP 地址则要看健康数等于槽数。getHealthyConn 使用轮转不能推断普通池每次保证选到健康的那条。
- **“Get 发现所有槽为空就会一次建满或全等”不成立。** 存在 tf 时，补空槽提交给共享组后先返回 tf；当前 Get 不等异步完成。非 tf 时它等自己的局部组并在成功后重新取槽引用。不能把这两种路径拼成一个统一承诺。
- **“Shutdown 会立刻被拨号替换，Watcher 写什么就是全部依据”不成立。** refreshConn 读真实 GetState，Idle 也先 Connect 而不是一律拨新对象；poolConn 的发布状态用于快速读取。新旧对象的 addr、状态、索引同时制约安装。
- **“拨号成功就能直接覆盖原子指针”不成立。** 先要在锁定的 slotsMu 与 closing 条件下，对旧 pc 做 CAS。CAS 失败或池已关闭时必须关闭本次新拨结果；只看到所属组返回 nil 不能宣称它已被安装。
- **“Close 返回错误就能保证远端全停，Close 返回 nil 就肯定实际全关”都不成立。** 该 helper 记录底层 Close 的错误，等待到时间边界仍返 nil；等待窗口只约束此函数的探测。关闭这个池成员与停止上层服务或回滚已提交操作也不同。
- **“默认槽数越大，就一定线性提高吞吐而只多内存”不成立。** 这里确认默认值是四，选项还允许增长与按 IP 映射多个地址；绝不能仅用名义槽数推断在不同网络、队列、CPU 与协议下的比例收益。较真实的情形是更多池成员增加在途槽位、拨号、watcher 或较晚退场的资源，收益受实际 RPC 并发与链路约束，本页不提供未测吞吐曲线。

## 源码落点

| 源码与符号 | 可核对内容 |
| --- | --- |
| `internal/net/grpc/pool/pool.go` 的 `Conn`、`pool`、`poolConn` | 接口、数组与原子槽、轮转和关闭控符 |
| 同文件 `newPoolConn`、`watch`、`getState`、`Close` | 状态发布、读者的滞后和等待策略 |
| 同文件 `getHealthyConn`、`Get`、`Do` | 选择、后备、刷新等待与第三遍 |
| 同文件 `refreshConn`、`dial`、`casStore`、`slotsMu` | 拨号条件、CAS 胜负、旧成员退场与组 |
| 同文件 `Connect`、`Reconnect`、`Disconnect`、`IsHealthy` | 其它入口的范围、健康聚合和资源清理 |
| `internal/net/grpc/pool/option.go` 的 `WithSize`、`WithOldConnCloseDelay` | 池默认与覆盖条件 |
| `internal/net/grpc/pool/pool_test.go` 的 `TestPool_refreshConn_dialFailure`、`Test_pool_healthChecksDoNotStoreState` | 失败槽保持为空和读者不覆写状态的源码测试例子 |

## 参考

- [gRPC 连接池实现](https://github.com/vdaas/vald/blob/master/internal/net/grpc/pool/pool.go)
- [连接池选项](https://github.com/vdaas/vald/blob/master/internal/net/grpc/pool/option.go)
- [池的专项测试](https://github.com/vdaas/vald/blob/master/internal/net/grpc/pool/pool_test.go)

## 与主核 / AI 的关系

模型服务和向量服务都需要把网络抖动限制在可观察范围内。这里的连接池中没有学习模型或检索算子，但它展示了基础设施的一个设计选择：把状态读取、真实拨号、原子替换和旧对象清理分开，让调用方能把一次请求失败和一批连接的更新关联起来。你可以移植这样的职责分界到服务端模型代理；应用层仍要负责索引语义、请求幂等或结果质量。连接池健康标记有效，本身不意味着给定向量查询已经正确或任意次重试都安全。