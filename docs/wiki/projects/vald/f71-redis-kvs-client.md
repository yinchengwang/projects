---
project: vald
feature: redis-kvs-client
title: "Redis 键值客户端：按地址和主节点名选驱动，Connect 构造后反复 Ping，失败清掉新客户端"
page_type: feature
schema_version: 2
refs:
  - path: internal/db/kvs/redis/redis.go
    symbols: [Connector, Client, redisClient, New, setClient, newClient, newClusterClient, Connect, ping, Nil]
  - path: internal/db/kvs/redis/option.go
    symbols: [Option, defaultOptions, WithAddrs, WithHooks, WithNetwork, WithDialerFunc, WithReadTimeout, WithRetryLimit]
  - path: internal/db/kvs/redis/hook.go
    symbols: [Hook, Cmder]
  - path: internal/db/kvs/redis/get.go
    symbols: [Getter, Get, MGet]
  - path: internal/db/kvs/redis/delete.go
    symbols: [Deleter, Del]
  - path: internal/db/kvs/redis/redis_test.go
    symbols: [TestNew, Test_redisClient_newClient, Test_redisClient_Connect]
---

# Redis 键值客户端

## 先讲个场景

一项向量服务想把元数据放在 Redis。配置里可能是一个地址，也可能是多个地址，还可能填写主节点名。这个选择不该散落在每个调用方：客户端包把选项存进 `redisClient`，通过 `Connect` 生成普通、集群或带 Failover 的驱动实例，再用反复发送的 Ping 检查它。

这里要区分“已经创建客户端对象”和“已经能执行一次业务命令”。工厂按地址数量和主节点名分派后，会依次等待每次 Ping；如果检查失败，本次 Connect 会关闭刚生成的实例并再返回错误。下次连接重新构造，而不是复用正在失败的字段。另一个容易混淆的是接口名字：Get、MGet、Del 等是提供给上层的结果命令，不等于本包逐条手写了 Redis 协议；实际由外部驱动完成。配置也存在分层，连接数、重试和读写等待分别定义超时，不把连接阶段某个数值笼统称为全局超时。

## 一句话职责

`redis.New` 把配置转换为 `Connector`；`Connect(ctx)` 选中 `redis.Client` 或 `redis.ClusterClient`（必要时使用 Failover SDK 工厂），按初始间隔 Ping 直到成功或总时限结束，并返回供业务调用命令的 `Client`。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f71-topology" data-kind="flow-chart" data-title="Redis 拓扑分派：地址数量先决定单客户端还是集群，再看主节点名"></figure>

`New(opts...)` 先 `defaultOptions` 后调用方选项，任何 option 返回错误就通过 `ErrOptionFailed` 带出，不让调用者从仅有的实例看到一个成功。默认的 `WithInitialPingDuration("30ms")`、`WithInitialPingTimeLimit("5m")` 和 `WithNetwork(net.TCP.String())` 属于这个包常量里的配置。New 不立即给地址缺失报错；它会返回未连接的客户包装。

真正连向 Redis 发生在 Connect。`setClient` 以 `len(rc.addrs)` 分派：零拒绝，一个调 `newClient`，多于一个调 `newClusterClient`。两个工厂里都有 `rc.sentinelMasterName` 的判断：非空时用 Failover 工厂，否则普通工厂。因此不能只看包名或 `Addrs` 有多少来判断是不是哨兵；这个分支判断名字。

普通的单地址分支生成 go-redis v8 的 `NewClient`；主节点名非空则 `NewFailoverClient`。多地址普通分支生成 `NewClusterClient`；主节点名非空则 `NewFailoverClusterClient`。这些工厂给到各自 Options，配置值按支持路径传入。一个集群配置含多个地址代表由驱动选择并管理集群，而不是由本包在每一条 Get 上轮询地址。具有哨兵主名的集群分支同样调用 Failover，不能误认成仅单地址才可 Failover。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="vald-f71-struct-layout" data-kind="struct-layout" data-title="redisClient 的核心字段：地址、钩子、驱动句柄和连接池参数"></figure>

`redisClient` 保存 `addrs []string`、`network string`、`username`、`password`、`sentinelMasterName` 和 `sentinelPassword`。`dialer net.Dialer` 与 `dialerFunc` 是两条不同的底层选择：带 Dialer 对象的路径在 Connect 前需要启动并取出函数，直接提供的拨号函数则被相关 Options 使用。它还各自存有 `clusterSlots`、`onConnect`、`tlsConfig`、`hooks []Hook`，以及 `client Client` 字段。这个 `Client` 是包内接口，实际指向外部驱动或 fake，不是注册到网关的 gRPC 客户端。

连接池与请求参数单独存放：`poolSize`、`minIdleConns`、`minRetryBackoff`、`maxRetryBackoff`、`maxRetries`、`poolTimeout`、`idleTimeout`、`idleCheckFrequency`、`maxConnAge` 以及 dial、read、write timeout。`initialPingDuration`、`initialPingTimeLimit` 只属于外层的连接探测循环，不能把它们与 SDK 的 retry/backoff 或读超时相互等同。`db`、`maxRedirects`、`routeByLatency`、`routeRandomly`、`readOnly` 也各有对应路径；`limiter` 是单客户端路径传给 SDK 的字段，而 `keyPref` 仅由选项写入，当前源码中没有一次强制把调用键套上它。

接口也有需要按实际代码阅读的部分。`Client` 内嵌 `Lister`、`Getter`、`Setter`、`Deleter`；`Getter` 声明 `Get` 与 `MGet`，删除接口声明 `Del`，`Setter` 与 `Lister` 在这个快照里是 `any`。这不等于 Redis 没有写或列举操作：其他包可以直接用 `Client` 暴露的 `TxPipeline` 或驱动接口，但本层的 `Setter`/`Lister` 名字不是自己的强类型函数集合。`Connector` 只有 `Connect(ctx) (Client, error)`，便于持有构造材料后又从中接入结果。

结果对象也是这一层接口的组成部分。`Get` 与 `Ping` 返回 `*redis.StringCmd`、`*StatusCmd` 这样的命令对象，`MGet` 返回 `*redis.SliceCmd`，`Del` 返回 `*redis.IntCmd`。本包把这些 SDK 类型导出别名，让调用者把命令交出去后再观察结果，而不是本地改成 direct value。连接函数在 `Ping` 的 `.Err()` 调用返回后才判断连通与否。命令对象能保存执行结果，也会保留错误；它们不是另一个独立连接池。

`Client` 的装配并不通过 `redisClient` 的某个异名字段。包装自己持有的驱动接口名就叫 `client`，它可以被单测从远端替身注入。`setClient` 分支在赋 `newClient` / `newClusterClient` 的结果时覆盖它；测试可通过假 Ping 与构造场景研究 connection 状态，而不是只用 call count 判断所有生产网络行为。与前面 filter 的 gRPC 动态目标无关，本包的 `redisClient` 没有那个 `dyn`、`refs` 或 `evict` 结构。

### 字段可见与字段生效

源码把若干参数分成可配置字段、驱动选项和实际调用。`db` 被普通和 failover 单客户端工厂传给 Options，但集群 Options 的构造没有直接设置它。`readOnly` 被普通集群框架读取，单客户端的 Options 和 failover 集群分支没有同样的直接赋值。对路由布尔而言，普通集群结构会传入两种路由；单客户端 Failover 先拒绝两者都开的情形，并不默认把实际集群的路由策略套到这条分支。`dialTimeout`、`readTimeout`、`writeTimeout` 与 `poolTimeout` 各自是 node 上不同参数；`initialPingTimeLimit` 只包住外层就绪探测，两者边界不能混写为“每条业务命令同用某一个超时”。

因此看这一结构时，需要把参数被保存、被传给哪个 Options、在哪个 SDK 构造分支被读取三步分开。结构字段的并列是便于配置，而不是对每个协议的同等保证。`network` 也是例子：普通单客户端会用已归一化的网络字符串，单 Failover 构造里没有这个同样的专项网络字段；这不意味着集群可以共用其选项，而是接口的统一性不等于实现机制全部相同。

一个 `Getter` 声明 Get 与 MGet，删除接口声明 Del；Setter 与 Lister 在这里写的是 any 类型。名称存在不意味着这些操作由本包内部实现。

<figure class="wiki-viz" data-viz="vald-f71-layers" data-kind="arch-layers" data-title="Redis 包装的分层：New 返回 Connector，Connect 选定驱动，再由 Client 发出命令"></figure>

## 怎么实现的

### 选驱动与把参数传下去

<figure class="wiki-viz" data-viz="vald-f71-connect-machine" data-kind="step-machine" data-title="Connect 状态推进：构造驱动、按间隔检查，失败关闭对象或按工厂错误返回"></figure>

`newClient` 先验证有首地址且不为空。普通单地址 Options 包含 Addr、network、鉴权、拨号函数、OnConnect、DB、重试、连接池及 TLS 等，调用 `WithContext(ctx)` 得到 SDK 客户端。网络字段在工厂内再归一化：从 `net.NetworkTypeFromString` 取的类型为 0、Unknown 或大小写等价的 unknown 时，传入 `net.TCP.String()`；其他网络保留为字符串。这能覆盖例如 unix 分支，并不只是 New 的默认值。

主节点名非空时，sdk 调 `NewFailoverClient`，把 `MasterName` 与 `SentinelAddrs: rc.addrs`、sentinel 密码等传入。此分支会先拒绝同时开启路由；不要把集群里允许路由的布尔设置简单当作单 failover 也允许。代码给它的 Options 未显式传 `Limiter`，且这里没有普通路径的 network 归一化选项。配置存在不是只按名字收集，字段映射与共享的 Options 结构有关。

集群路径 `newClusterClient` 的主节点名非空则 `NewFailoverClusterClient`，否则 `NewClusterClient`。普通集群 Options 含 `Addrs`、`Dialer`、`MaxRedirects`、`ReadOnly`、两种路由、槽函数、重试、连接池、TLS 等；FailoverCluster 分支取主节点名、哨兵地址，以及部分另外给出的参数。都会对生成对象调用 `AddHook`，普通客户端也如此。背景是同一个包装可切换路径，但并非同一个 options 的每个字段都会在每条路径对等生效。

### 钩子挂在驱动上

<figure class="wiki-viz" data-viz="vald-f71-hook-choice" data-kind="trace-path" data-title="Hook 的装配位置：选项记录 → 驱动工厂 → AddHook，实际回调由驱动调用"></figure>

`WithHooks` 的签名接收 `...Hook`，这个 `Hook` 来自驱动 `redis.Hook` 的别名。nil 参数直接忽略；已有切片则追加，首次也可以保留传入的切片。在 New 的阶段它只是设置副本指针或切片字段。成功构造普通或集群驱动之后，工厂循环调用 `c.AddHook`，每个注册项进入驱动机制。`redis.Cmder` 也在本包别名，但源码的 RPC 轨迹不是某个固定 middleware 针对 Get 的手写拦截器。

`WithOnConnectFunction` 是另一类回调，它上交 `func(context.Context, *redis.Conn) error`，配置成 SDK 的 OnConnect。`usecase/config` 的转换代码还给其中一项日志连接成功的函数；这是来自配置模块的设置，不是本包的 New 默认值。因此 Hook 能观察的业务命令、OnConnect 回调与连接设置/探活，不能画成同一个时间点或同一种返回错误。可观测性究竟在何命令周期触发由驱动执行。

### Connect 的 Ping 循环

<figure class="wiki-viz" data-viz="vald-f71-ready-ping" data-kind="sequence-diagram" data-title="Connect 的 ready 检查：pctx 总时限加周期 ticker，出错不立即返回，改在下一轮或超时结束"></figure>

`Connect` 在提交给 setClient 前，若 `rc.dialer != nil`，会 `StartDialerCache(ctx)` 然后 `GetDialer()` 更新 `dialerFunc`。这是自定义 dialer 的接线地方。`setClient` 的失败直接返回。之后 `ping(ctx)` 使用 `context.WithTimeout(ctx, rc.initialPingTimeLimit)`，并 `time.NewTicker(rc.initialPingDuration)`。两层 defer 分别 cancel 和 Stop，不将停止留到外部调用者手动处理。

循环 `select` 只等待 `pctx.Done()` 或 `tick.C`。tick 到时调用 `rc.client.Ping(pctx).Err()`；nil 时返回 `rc.client`，非 nil 时记警告并继续。轮次不是一次错误即立刻 Connect 完成失败，也不是重试间隔另由 SDK 内部的 backoff 决定。到 `pctx.Done()` 就合并 `ErrRedisConnectionPingFailed` 与 `pctx.Err()`，并最终向调用方返回。默认总等待为五分钟，首次检查周期三十毫秒；这是源码选项，不是实测吞吐或 SLA。

命令可读取 `Ping` 的返回为 `*StatusCmd`，不是在本地把业务值再包装。外层直到 `.Err()` 才决定这个检查是否实际上失败，这类延迟求值的命令结果也是组件边界。包装循环不调用 Setter 或 Get 去替业务做数据初始化，只检查连接；它的成功意味着该次 Ping 返回 nil，不保证未来每个请求或网络保持稳定。

### 失败清理与测试覆盖

Connect 的 ping 分支返回错误后，若 `rc.client != nil`，会调用 `rc.client.Close()` 并合并关闭错误，再把字段置 nil，最后返回原检查失败与关闭组合。下一次 Connect 要从 setClient 重新建立实例，不是仅将先前代理状态变回 ready。如果 ping 成功，返回该 client；包装方法未显式关闭它。至于调用者什么时候 uses 或关闭，得看另一个业务生命周期，不应把 Connect 当作一针即结束的短调用。

`redis_test.go` 的 `Test_redisClient_Connect` 中，有对无效本地地址和短期限的断连断言，期望包含 `ErrRedisConnectionPingFailed` 与 `context.DeadlineExceeded`；另有 `TestNew` 检查缺地址时模板选项不会导致构造错误，错误 option 则经 ErrOptionFailed 报出。那些是源码中的前例与断言，不是本页运行测试的证据。依赖可替换的地方在新驱动、可注入 dialer，以及包内 Client 接口；只靠定义空 `WithAddrs` 或通过读取普通配置，不会把集群地址变成单客户端连接。

### 配置层的选项翻译

`internal/config/redis.go` 的 `Redis.Opts` 先把配置中的 network 归一化后填入若干 `redis.Option`，例如地址、读写超时、池大小、路由、重试的上下退避。Opts 还将 `OnConnect` 接线为一条记录连接成功的日志；该回调只记录一条连接成功日志，返回固定 nil，不检查向量数据。TLS 启用时才从配置生成 ClientConfig，再以选项传入。它不同于包内 New 的默认选项：配置层可以根据各配置组合选择传入哪些值，而包内默认把初始等待和 tcp 网络设好。

解决的是配置来源如何映射到本层的选项，不是 Redis 键如何存储。`KVPrefix`、`VKPrefix` 与 `PrefixDelimiter` 也出现在配置结构中，但当前 `Opts` 未把它们转换为 `keyPref` 或命令改写。只因 YAML 有前缀字段就描述本包会在每次键查询上自动增加字符串，超出了源码证据。

### 失败与调用方的生命周期

`Client.Close` 的签名在接口中呈现，实际连接由 SDK 关闭，仓库中的测试也通过 leak 检查关注驱动 goroutine 的退出。外部旧对象关闭的时机应由调用者安排；这是一个包装客户端的结果，不是本页承诺 `redisClient.Connect` 在同一错误就永远不再可调。诊断应先识别 New、自动 Ping 或 SDK 命令三个阶段之一，然后才定位到对应的错误层次。

## 一次操作里数据怎么变

调用方先执行 `redis.New(...)` 得到一个 Connector。此时 redisClient 字段填上默认和调用者选项，`addrs` 可能有多个值；`client` 还没有连接对象。默认块给的只是超时和网络字符串。地址为空情况不在选项阶段作网络校验，所以返回的接口值可能非 nil，而 `Connect` 立即因 `ErrRedisAddrsNotFound` 拒绝分配驱动。

然后发起 Connect。state 依次从“选项包装”走到“按分支选定的客户端”，真正是否成功在 ping 后可知。假设有两个地址且没有主节点名，则选择普通集群工厂，多地址留在 ClusterOptions 中；假设只有一个地址且有主节点名，则选普通 failover 工厂，不把它变成集群。这一阶段不把任何业务键写进 Redis，也不替调用者预先写入表。如果分支在 SDK 工厂参数阶段先校验失败，比如单 failover 开了路由，就会以该错误返回，不进入 Ping。若构造出的驱动一直无法收到成功 Ping，历史临时错误不断被后一轮更新；逻辑状态里没有就绪对象，到 `pctx.Done` 才向上层给出汇总失败。这里只说新建对象要清掉，不把同一包装反复调用 Connect 与其他并发操作自动变成线程安全。

原始传入的 `ctx` 可能在子期限内先被取消，也会使 `pctx.Done` 可读。无需等整个外层初始化 aborted 再为每条命令判断，探测分支按期限结束并且关闭清理所建对象。

此时真正可用状态只有两种：返回 Client 且检查成功，或返回错误且当前失败对象已做清理。`rc.dialer` 存在时，前一轮已启动的拨号缓存还会成为下一条 Connect 的准备材料；它不是一个名为 Client 的 ready 标记。若上层再次调用 Connect，这个包装的对象可以重新进入构造、探测状态；该代码片段没有为同一包装并发 Connect 提供额外的互斥或串行化；并行调用与普通生命周期使用不能混为一谈。

如果探测成功，`rc.client` 保持非 nil，`Connect` 同时给出该 Client 与 nil，调用者才把它当成可用返回。Redis.Command 的状态不会因包装层获得一个通用副本而自动回退；上层应据各自的 `Cmd` 结果判断一次读取是否成功。此距离把连接准备与单次业务操作分开，避免把初始化错误和查不到一项数据混在同一个状态里。

## 关键取舍

- **让构造器只做装配，Connect 才检查可连通。** New 只返回记录好选项的包装，因此测试可检查缺地址和错误选项而不用实际启动 Redis。代价是类型正确的 Connector 不代表已经联网，必须调用 Connect 并检查 error。
- **把拓扑判断留在本地一个函数。** 地址数、主节点名两维选择不同选项形态。调用方无需在各处写工厂 else-if；代价是其余配置项的语义在不同 SDK 分支不完全一致，不能只看统一 redisClient 结构就认为某个字段处处生效。
- **外置反复 Ping。** 提供包自己的初始探测重复周期和总期限，不依赖 SDK 重试规则；遇到失败先等待下一轮。好处是连接就绪判断集中，代价是启动和 Connect 调用可能拖到总期限，不能把它当立即健康检查。
- **失败销毁本次新建驱动并交给下次重建。** 避免留下连接池或旧对象误用。失败清理与下次重连需要匹配客户端的所有权，测试也在检查 goroutine 泄漏（以本包声明为依据，未声称本轮已执行）。

## 边界与常见误解

- **“单地址或多地址可以直接确定是不是哨兵”不成立。** 两套工厂都按 `sentinelMasterName` 是否非空选择 Failover；单地址可走 `NewFailoverClient` 也可走普通 `NewClient`，多地址可走普通或 Failover 集群工厂。不是根据地址数量猜哨兵。
- **“New 失败检查地址或者已连上 Redis”不成立。** New 只套选项，有错误 option 才失败；漏传地址直到 setClient 返回 `ErrRedisAddrsNotFound`，Ping 失败与成功也都属于 Connect。
- **“Ping 失败一次 Connect 就立即返回”不成立。** 循环记录警告，等下一次 ticker 或总期限截止；在总期限到期后返回包含 ErrRedisConnectionPingFailed 的组合错误，同时清理 client。
- **“集群路由的布尔字段能在所有部署分支都生效”不成立。** 普通集群构造传 RouteByLatency、RouteRandomly，但单地址 failover 先以 `ErrRedisInvalidOption` 拒绝这两种；不同路径还有未直接转给 SDK 的选项，如普通客户端的 ReadOnly。单看 redisClient 在全分支是否赋了值，不足以推定生效。
- **“WithHooks 外还有一个每次 Get 的重试/事务层”不成立。** 钩子是 SDK 类型的别名，工厂构造结束后注册给驱动。Retry、重定向、TxPipeline 和命令结果的处理主要来自外部驱动及上层调用代码；没有本机的假重试表来替代实际 SDK 语义。
- **“`Setter` 和 `Lister` 定义完成就说明本层具备所有写与列举方法”不成立。** 在这个源码中这两个接口名是 `any`，而 Getter 与 Deleter 明确有方法。`Client` 另有来自驱动的 `TxPipeline`。应看具体接口或上层绑定的类型，不把名字当作已实现协议。
- **“`keyPref` 会覆盖所有 Get/Del 的键”不成立。** 本包设置字段，但在本次查看的 Connect/Ping 与未在本包中单独实现的命令调用上，没有统一增加前缀的代码；前缀不能由参数存在推断已生效。
- **“`redis.Nil` 就是 Connect 失败的同类条件”不成立。** Connect 的 Ping、驱动初始化和连接错误有自己的返回路径；业务读取出不存在键的缺失信号由命令层语义决定。`Nil` 从驱动包导出，用于上层识别，并不说明初始建连也把它当通用没数据。

## 源码落点

| 源码与符号 | 阅读重点 |
| --- | --- |
| `internal/db/kvs/redis/redis.go` 的 `Connector`、`Client`、`redisClient` | 构造与命令接口、配置和选定驱动 |
| 同文件 `New`、`setClient` | 延迟校验、地址数和主节点名分派 |
| 同文件 `newClient`、`newClusterClient` | 四路 SDK 工厂、配置映射和差异 |
| 同文件 `Connect`、`ping` | 重置字段、上下文总期限、周期检查和清理 |
| `internal/db/kvs/redis/option.go` 的 `Option`、`WithAddrs`、`WithHooks`、`WithNetwork` | 默认项与选项职责 |
| `internal/db/kvs/redis/hook.go` 的 `Hook`、`Cmder`，以及 `get.go`、`delete.go` | 外部接口别名和命令返回 |

## 参考

- [Redis 客户端实现](https://github.com/vdaas/vald/blob/master/internal/db/kvs/redis/redis.go)
- [Redis 选项](https://github.com/vdaas/vald/blob/master/internal/db/kvs/redis/option.go)
- [Redis Hook 类型](https://github.com/vdaas/vald/blob/master/internal/db/kvs/redis/hook.go)
- [Redis 客户端测试](https://github.com/vdaas/vald/blob/master/internal/db/kvs/redis/redis_test.go)

## 与主核 / AI 的关系

在向量库或模型实验服务中，Redis 往往放的是索引元数据、服务状态或结果表，向量本体可能另放其他存储。包装层只选择外部驱动并验证连接，上层仍按结果命令感知业务错误。这样的分层可换后端实现而保持服务级调用边界；借到自己的系统时，应保留 Connect 之前的样例选项是否已经联网、接入后哪个配置真被特定工厂接受，以及失败时谁负责关闭所建对象这些判断，不要用主检索语义代替一个通用 KV 包装层的保证。