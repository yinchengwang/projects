---
project: vald
feature: starter-multi-server-assembly
title: "starter 多服务器装配：按模式配选项，按名称排启动停止，健康与指标有独立的配置入口"
page_type: feature
schema_version: 2
refs:
  - path: internal/servers/starter/starter.go
    symbols: [srvs, New, setupAPIs, hookOpts, setupHealthCheck, healthServerOpts, setupMetrics]
  - path: internal/servers/starter/option.go
    symbols: [Option, WithConfig, WithGRPC, WithREST, WithGQL, WithPreStartFunc, WithPreStopFunc]
  - path: internal/servers/servers.go
    symbols: [Listener, listener, New, ListenAndServe, Shutdown]
  - path: internal/servers/option.go
    symbols: [WithServer, WithShutdownDuration, WithStartUpStrategy, WithShutdownStrategy]
  - path: internal/servers/server/option.go
    symbols: [HealthServerOpts]
  - path: internal/servers/starter/starter_test.go
    symbols: [TestSetupMetrics, TestHealthServerOpts_emptyConfigKeepsPresets, TestNew_preStartFuncIsWired]
---

# starter 多服务器装配

## 先讲个场景

一个 agent 或网关可能既要提供 gRPC API，也要开 REST 或 GraphQL 入口，还要暴露独立的健康或诊断端口。它们虽然在一个进程里，端口、协议模式、handler 与关闭处理却不是共用的一个配置字段。若只用一份扁平的服务器列表，很容易把 HTTP 超时送给 gRPC、漏掉服务注册，或者误以为填了配置就自然有监听。

vald 的 starter 把这段装配职责集中起来。业务实现注入函数为某个配置生成选项，starter 按模式构造具体 server，再交给 servers.listener 用名字管理启动与停止。配置中的 TLS 是多个服务共享的来源，而各服务的处理器需由相应业务接入。健康检查还有专门的初始预设，指标组则区分少数名称。对象都已装配过并不证明所有监听的端口都已到达，而实际装载、绑定端口与接受请求各有自己的阶段。

## 一句话职责

`starter.New` 根据 `config.Servers` 与各用途的业务选项创建具体 HTTP、gRPC 或 GraphQL server，并汇入 `servers.Listener`；后者按名称表启动、运行和关闭，并提供未列名或缺失项的处理。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f83-assemble" data-kind="arch-layers" data-title="从业务选项到各协议 server，再由 listener 管理运行，装配和运行不同阶段"></figure>

`starter.New` 从空的 config.Servers 开始，应用 `WithConfig`、`WithREST`、`WithGRPC`、`WithGQL`、`WithPreStartFunc`、`WithPreStopFunc` 等选项。这些函数式选项可以填业务的实际配置和处理器。构造的是 `Server` 别名，指向这里的 `servers.Listener`，不是某个已监听的 HTTP 对象或 gRPC Server。错误发生在 TLS、API、健康或指标构造的任一段都会返回；那里没有继续返回一套部分装配成功的 listener 的公开交互。

servers.New 另外接收装配选项：保存一个对象映射、共享 errgroup、启动名字表 sus、关闭名字表 sds 与总停止等待 sddur。`WithServer` 忽略 nil，否则按 `srv.Name()` 写 map，同一个名字的后写入会覆盖原有条目；这是单个名字当前实例的映射，不是保留所有同名历史的列表。各模式可能用相同名字，而服务配置的重复检查与这里的 map 覆盖不是同一操作。

server.Server 是具体协议实现的对象，负责实际启动及停止。它用到的 HTTP handler、gRPC 服务注册处理器或应用选项由业务构造传入。因此 starter 能统一选好服务器产品型号和连接参数，却不能无条件制造每个业务 RPC。业务实现需要先把自己的服务实现与相应注册选项接上；无论其它检查通过与否，已经存在但没有把业务实现注册进去的服务器都不能凭空提供那项 RPC。

## 数据结构长什么样

这里直接传的是已经解析的 `config.Servers` 对象，Binding 与解码阶段并不由 starter.New 代做。`rest`、`gql`、`grpc` 都是可以各自为 nil 的函数，输入是各 Server 配置并产出 []server.Option。`pstartf` 与 `pstopf` 是 map[string]func() error，以名称登记启停钩子，同一个 name 后写会覆盖之前的记录。这里的钩子函数不带请求、值参数；要使用外部依赖应通过闭包已捕获的对象，而不是 expect starter 提供每次调用的业务结果。

配置中`Servers`、`HealthCheckServers`、`MetricsServers` 是三组显式的列表，Servers 还有共同的 TLS、FullShutdownDuration 及启动关闭名字表。每个 Server 的 Mode 是协议模式，Network 是网络形式（例如 TCP）；不是同义词。HTTP 与 GRPC 可以同时出现在配置对象里，但代码按 Mode 选择哪一个分支取对应字段，而不是两边全部生效。TLS 可被至多一组共用，业务选项仍由当前模式的注入函数返回；gRPC 连接参数、注册器和 HTTP handler 是不同产品接口。

`HealthServerOpts` 的初始选项包含名字、host、port、path 与 REST 模式，还有空闲超时三秒、探活等待两秒、读头超时三秒、读超时两秒、写超时三秒、关闭等待四秒，并赋值一个 HTTP mux 其注册路径为对应名称。预设路径由 starter 的 healthServerOpts 以 /加小写 name 传入。这些超时值是健康服务的初始设置；普通 API 服务的参数并不由此继承。最后覆盖顺序由选项处理中 timeutil 解析与赋值决定，空串可能变成零，故 starter 不能简单把配置全部追加在预设后。

`listener` 也存在 `sddur` 的总关闭时间。servers.New 的选项会把字符串解析为 Duration，无法解析或空字符串时用二十秒；如果临时关闭参数传递为 0 或负值，其选项本身与无值分支的条件不同。装配 starter 默认会把 FullShutdownDuration 的原始字符串送给这个选项，而不是已经给所有子服务器保证不少于二十秒。关闭内部每个服务还会拿到外层限时上下文，是否再应用自己的 http ShutdownDuration 等要看服务实现。

### 同名对象、钩子和跨分组配置

服务映射中某个名字只有一个当前条目，覆盖后原先被加入的对象不再由映射代表；这和启动配置在 Bind 时检查重名的做法不同。一个业务服务与一个健康服务即使名称相近，也要区分已在哪个配置组，是否已经进入映射。对于已解析配置的注入回调，它被传入的仍是当前被处理的 `config.Server`，但生成的选项可能有执行时机：构造时使用，也可能延迟到启动或停止。应保证钩子引用的依赖在它被调起时仍然有效。starter 仅把该函数交给构造选项，既不替调用者定义具体初始化，也不追踪它创建的每个外部连接；退出的清理归应用层明确表达。

## 怎么实现的

### 按协议模式和用途构造

<figure class="wiki-viz" data-viz="vald-f83-tls-modes" data-kind="flow-chart" data-title="setupAPIs 按 REST、gRPC 和 GQL 分支组合选项，goroutine 与端口本身不在这一步启动"></figure>

`starter.New` 先收集共同选项：启动和关闭名单及总时长。TLS 配置存在且为 Enabled 时调用 `tls.NewServerConfig`，产生给 gRPC/HTTP 所需的 TLS 配置；失败返回 nil,err，Options 不会一直拼下去。禁用时 cfg 为 nil；被传去 WithTLSConfig，不同服务的启用或行为还要核对具体构造实现，不把 nil 视为没有安全检查需求。之后依次调用 setupAPIs、setupHealthCheck、setupMetrics，每段出错误均返回。

`setupAPIs` 按 `server.Mode(sc.Mode)` 分路。REST 先取 sc.Opts()，再调用 s.rest(sc) 得到应用级选项；GQL 同理，gRPC 则先取基础协议选项和 TLS 配置，再应用 s.grpc(sc)。它们最后追加当前名字的钩子。业务未提供某个函数时，相应选项不追加。若已有只有一个核心的 HTTP server 但业务漏配 handler 或业务服务注册器，后面可能准入失败或没有可服务功能，此分支不会自行构造某种业务查询处理器。

gRPC 分支的 sc.Opts 可设置内容已包括拦截器、连接窗口、stream worker 等，当这些标志成立时，相应注册回调会被加入选项。但注册选项是否被安装仍由具体 server 构造处理。数据库、向量索引、模型服务都不因选项被装配而在 starter 里产生，它们要靠应用层关闭和准备。HTTP/GQL 的写入超时、读超时和 HTTP2 参数在该模式进行选择；GRPC 配置存在不代表故有的 HTTP 设置还会读取。未知模式不会自动按 REST；setupAPIs 不处理此值，它不被加入该组的服务选项。

### 同名钩子和健康默认值的覆盖次序

<figure class="wiki-viz" data-viz="vald-f83-defaults-hooks" data-kind="matrix-grid" data-title="健康服务有专门预设，配置覆盖先后与指标组的名字筛选各有边界"></figure>

`hookOpts(name)` 查找 pstartf 与 pstopf；它把 `WithPreStartFunc` 或 `WithPreStopFunction` 的选项追加在业务选项后面。同名仅能存一个函数，后写可能覆盖先前。系统也为 GQL、指标等先把 pre-start 与 pre-stop 设为返回 nil 的函数，而注册同名的应用钩子最后追加，意味着能与这个空函数区分出优先级；如果设计上有自定义业务启动要求，要结合 server 选项的实际赋值来确认最终一个。如何把应用异常传给框架是业务要准确决定的事情。具体 server 如何调用返回的错误决定会否继续绑定端口或接收调用。

`healthServerOpts(hsc)` 先放 `HealthServerOpts` 预设，追加 `hsc.Opts()`，再重新追加预设；之后恢复来自 hsc 的 Network 与 Mode，再仅对配置确实非空的时长追加覆盖，探活等待和 HTTP 时长依据模式。这里的重要原因是 hsc.Opts() 对空的 Duration 字符串也会下传选项，而 server 选项将空字符串解析和处理为零；若仅在末尾追加一次原配置，空时长会清掉预设。先把预设重施，再只应用非空值，例如读取、写入或空闲的显式值，就把缺省与真的零值区别开。这是针对具体 helper 的优先顺序，不能类推每个 Bind 都会如此保护。

新的 HTTP2、SocketOption 和 Keepalive 在配置方法里可被分配空结构，这也不改变它们的运行参数是否由业务实现或 server 库默认。Health预设创建 HTTP mux 和处理器，但其关闭时长、探活等待与server.Shutdown的入参由相应构造选项用；不是看到两项为不同数字就预示着连接一定会在哪个毫秒结束。

### 健康检查与指标组不一定共享处理器

`setupHealthCheck` 遍历 HealthCheckServers，对每项调用 healthServerOpts 并追加同名钩子，再调用 server.New 生成实际服务对象。没有这些条目则返回空 options，由 listener 只启动其它实例。某个异常的配置项可以让 New 整体带错返回；不是添加了健康检查组就能让启动失败自动转换为业务实例的自动重试。有些内置入门预设会返回路径给设定请求方法；本页不从该名字推断所有 path 都做存活探针或者自动读指标结果。

`setupMetrics` 遍历 MetricsServers，先小写名字，在 prof、pprof、profile、profiler 这几个名字取 WithHTTPHandler(metrics.NewPProfHandler())；其它名称会 continue，不为其创建服务。它再组合 msc.Opts()、处理器、TLS、空启停函数、同名钩子，并交给 server.New。该组名称筛选不等于所有 exporter 都在这里应有注册，看着端口或名字也不能保证所有 HTTP 路径就是正确 handler。若把 gRPC 模式挂在 pprof 名称之下，测试里会收到 invalid API 配置式的构造错误，说明名字接受也不等于 config 中所有模式组合有效。

### listener：名单排队与剩余集合

<figure class="wiki-viz" data-viz="vald-f83-scheduling" data-kind="flow-chart" data-title="启动关闭策略如何收尾：名单先走，随后补充遍历尚未处理的所有服务"></figure>

`servers.New` 在启动策略 sus 非空且关闭策略 sds 为空时，克隆 sus 并反转作为 sds。因而策略可以由一个顺序推得另一顺序，而不是两套方向一致同时开停。如果已写了关闭策略，就保留自己的，不盲目反转或检查两表彼此相等。构造后 listener 的 map 可接受同名新对象，也有选项可覆盖 sddur 等。

`ListenAndServe` 先沿 sus 取实例。名字不在 map，或值为 nil 时，若上下文尚未结束，把 `ErrServerNotFound(name)` 放到错误通道；同名已运行则跳过；否则调用 ListenAndServe(ctx,sch)。完成这个列表后，它又遍历 map，对所有尚未运行的实体尝试启动。独立 listen 的返回错误在当前流程向通道报告并继续，不会在此列举函数里简单因一个失败就丢弃其余实体。两个阶段不是共享快照，也不执行排序栅栏，因此名单的顺序并不意味着每个实际绑定成功或业务就绪的严格顺序。

内部 `sch` 用于运行服务回报的后续错误；通知 goroutine 转送直到 ctx Done，然后关闭调用者收到的通道。返回通道本身按容量预分配，是消费观察端口。如果 consumer 不处理或外部取消过早，错误是否会送到你眼前可能早被另一分支耗尽；这里并不像网络请求那样能无限保留每次事件，内部通道防的是 runtime 写入与通道关闭之间的踩踏，不是把每一个错误都从系统中拯救出来。异常退出或暂时打不开端口属于观察结果，不能因初始化返回便认为服务永远运行。

### Shutdown：不是把 Elapsed Time 线性切给每项

<figure class="wiki-viz" data-viz="vald-f83-start-shutdown" data-kind="sequence-diagram" data-title="服务运行回报与停止接口：先按关闭策略处理可运行实例，再补扫其余仍在运行的实例"></figure>

`Shutdown(ctx)` 用 WithTimeout(ctx,sddur) 设置总等待边界并 defer cancel。先遍历 sds：缺失或 nil 写进错误集合但不返回，继续下一项；IsRunning 为真的对象调自己的 Shutdown(ctx)，并在错误非 `http.ErrServerClosed` 时收集；已停的跳过。随后遍历 map 的所有剩余实例，对仍 IsRunning 者再尝试 Shutdown。因此名字表可以使某个未列服务器先被关，并不排除后来还需关它，若第一次已经不再运行便跳过。排顺序帮的是调用次序，真实监听直到入站业务排空可能依赖该服务内部。

错误汇总通过字符串键集合存储，最后 Wrap 进 err；空的或前缀为 http.ErrServerClosed 的文本不作外层错误。这样缺一个server的名字错误仍可在完成其余停止后返回，测试还有专门的 continues-after-server-not-found 约束。它减少漏清理，但不是保留每个不同层级包装的日志数组。因为一个总的 ctx 在不同顺序中累计消耗，靠前调用较长时可耗尽后续调用的期限；这不是每条均享完整 sddur，也不保证到大小时实际所有子调用都已完全释放。

这里同样要留出一个区别：listener 负责依次请求各个服务停止，并收集返回值；server 自身再负责处理 server.Server 实现的对在途 server 的阻止新连接、等待、任务或钩子、以及关闭等策略。上层核存资源的停止与顺序由应用结构决定。关闭网络入口并不能自动把你已经发出或已经获得成功的一笔向量写入撤销。若某一服务还一直等而不顾 ctx，外层无法用这个循环证明所有线程很快释放；在读取范围中，这不替应用建立一种所有服务都参与的共同提交或回滚协议。

## 一次操作里数据怎么变

例子是同一配置里有 gRPC API 另配置一个健康服务，健康钩子通过 WithGRPC 与健康应用钩子提供选项。starter.New 先配置 TLS，再按 mode 对 API 添加 gRPC 参数与业务注册器，把已构建的 server 放进 listener map。对健康服务，启动器配置网络与名称，并预设探活时长；对用户未填的 HTTP 字段，重复施加预设可防原空值覆盖，而用户显式读超时等值再在最后接上。配置虽然可读，仍未证明端口已经开放，因为 ListenAndServe 是之后调用者才走的步骤。

listen时，策略先查一个名字，如名字在该映射但没有该对象就发错误；再以未运行的筛子遍历所有服务。启动调用按每个自己行为运行，另设 sch 收后续错误，转发任务把结果送向通道。ctx 到期转发任务会收束关闭通道，从启动结果报到通道，与取消时关闭通道的时序是不同的。普通执行者读取清单需要区分该错误确实监听到还是取消时关闭。业务失败若继续运行，系统可能只把错误记作事件，启动其它服务；不意味着那个当时未正常的 API 在被重试或由 starter 替换了一份。

shutdown时按已设置或反转后的名单依次调用；缺失仍令最后返还合并排序 err。后端自己的关闭进程可能集齐已启动的请求而决定何时退出。外层等待边界到了后，后续项目收到的仍是同一个已临近到期的 Context；列表后补扫 map 确保名单没有列到的正在监听服务也得到停止请求。有些服务已经 IsRunning 假便不会再次调 Shutdown，而真实端口及持久资源何时释放要看对应实现。整个流程不写入向量记录。应用可通过钩子释放业务资源，也可选择在关停前处理必要清理，但不能仅从这个装配器的接口推断每种依赖都已调用。

## 关键取舍

- **按用途与名称装配实际服务器。** starter 把重复的选项拼装集中，业务注入具体协议实现，公共 TLS 和总时长能被复用。依赖在构造器时明确；少一个注册回调也不会由配置文本猜出完整服务。构建错误可以早返回，但网络监听与在其他 goroutine 中的后续变化需另看。
- **确有启动策略与关闭策略，但兜底扫所有。** 名字表允许选择性先后执行；不漏项要靠最终 map 遍历。用 map 存名字可以避免 list 重复时实例多份并存，却也使同名字后到覆盖；不能把先后列表当作一份带宽保证。
- **健康预设与只覆盖真实非空配置。** 在空时长被 option 语成零的时，保护预设至关重要；显式零仍可能改变参数，常用默认不是所有服务共享同数。代价是选项顺序本身影响最终值，必须看 source，不只是看 YAML 里没写的。
- **用共享上下文和错误集合报告停止结果。** 不因一个名字缺失或一次停止非正常就停止求清其它对象；但全组有较小等待预算且最后聚合靠文本去或过关一部分。它帮助可靠地发起关闭，不把应用持久化、外部有未完成工作或未完成请求。

## 边界与常见误解

- **“配置里给每类端口填了名字，starter.New 就开了这些端口”不成立。** 它构造并管理对象，真正监听依赖 ListenAndServe。健康/指标有独立组，API 按合法 mode 加入；名字筛选和业务实现缺失仍能影响是否服务，若依赖没有注入、处理器没有正确关联，端口即使存在也不能代表完整业务。
- **“同一个 Server 配制里的 gRPC 与 HTTP 两段都会自动接到一个服务上”不成立。** setupAPIs 按 Mode 分 REST、GQL、gRPC；仅适用于这些方向的 HTTP 选项。未知模式不自动识别为 HTTP，业务注册器要传回来。
- **“启动顺序表中的每个顺序就是已经成功启动的 strict barrier”不成立。** 实现是循环调用、检查运行标志并报错继续，不是等所有先前服务健康再让后一个对外。第一次列举后还遍历所有服务；错误通道存在不能替代业务就绪检查。
- **“只要给了关闭名单，就绝不会再处理其它服务；名字缺失会直接返回”均不成立。** 实现先名单后残余仍在运行的实例，缺项记错继续，最后统一报；所以有默认名或看似开闭对称的办法，不能推断这个库不做额外调用。
- **“总关闭时长会在每个服务那里重新获得一份完整额度”不成立。** 外层只创建一次 WithTimeout；各个调用继承随时消耗的上下文，一个耗时等待会减少后面可用预算。这个总等待与每个 HTTP 服务的关闭时限分别设置和使用。
- **“健康检查的预设会刷掉配置，或所有空字符串都是明确关掉”不成立。** 健康 helper 重施预设，再只应用非空时长；显性的 0s 仍有配置覆盖路径。其它 Bind/选项未必同样处理，所以要看具体 helper 的成功路径。
- **“prof、pprof、profile、profiler 之外的名字也能从 instruments 名单自动起 GUI、其它指标路由”不成立。** setupMetrics 只给这几个名字安装该 HTTP handler，未命中直接继续；不是任意网络诊断名称都自动获得同类功能。只要填入名字并构造成功，就完成了这一组 pprof 处理器选项的装配步骤。
- **“关闭外层 listener 就能回滚已提交写入或保证外部业务过 NoDelay 的限制”不成立。** 它负责协调启停与观察，协议实现和应用仍控制流量、业务操作及数据释放。听众命名的先后不替换这些语义。

## 源码落点

| 路径与符号 | 可核对内容 |
| --- | --- |
| `internal/servers/starter/starter.go` 的 `New`、`setupAPIs`、`hookOpts` | 应用选项、协议分支与钩子优先顺序 |
| 同文件 `healthServerOpts`、`setupHealthCheck`、`setupMetrics` | 健康预设覆盖、指标名字筛选 |
| `internal/servers/starter/option.go` 的 配置注入、预处理及预停止选项 | 业务实现和钩子如何传入 |
| `internal/servers/servers.go` 的 `listener`、`ListenAndServe`、`Shutdown` | map 兜底扫描、错误转发和统一限时 |
| `internal/servers/option.go` 的 `WithShutdownDuration`、策略选项 | 总时长回退、策略字段 |
| `internal/servers/server/option.go` 的 `HealthServerOpts` | 探活预设与默认 HTTP 时间 |
| `internal/servers/starter/starter_test.go` 的 `TestHealthServerOpts_emptyConfigKeepsPresets`、`TestSetupMetrics` | 空配置与错误模式、指标白名单的源码例 |

## 参考

- [starter 的装配、健康与指标选项](https://github.com/vdaas/vald/blob/master/internal/servers/starter/starter.go)
- [starter 的注入与钩子选项](https://github.com/vdaas/vald/blob/master/internal/servers/starter/option.go)
- [多服务器启动关闭与错误通道](https://github.com/vdaas/vald/blob/master/internal/servers/servers.go)
- [健康服务器预设](https://github.com/vdaas/vald/blob/master/internal/servers/server/option.go)

## 与主核 / AI 的关系

一个推理或索引服务往往同时面对真实用户 API、后台服务间调用和运维探针。把不同协议、入口与它们的停止节奏混成一份“服务配置”会掩盖各自的责任。这里的装配方式说明了两层必须同时存在：应用真正挂上模型或索引处理，运行框架负责接到端口并按名字管理生命周期。迁移到 AI 平台时，仍要另外明确推理批次完成、训练资源释放与请求取消的语义；一个成功启动或关闭的进程不替代这些业务保证。