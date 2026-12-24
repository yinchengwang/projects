---
project: vald
feature: otlp-observability-export
title: "OTLP 可观测导出：度量注册和追踪批处理交由 SDK，业务只记录，不直接向 collector 发 RPC"
page_type: feature
schema_version: 2
refs:
  - path: internal/observability/exporter/otlp/otlp.go
    symbols: [exp, New, initTracer, initMeter, Start, Stop, TargetPodNameKey, TargetNodeNameKey, NamespaceKey, AppNameKey, ServiceNameKey]
  - path: internal/observability/exporter/otlp/option.go
    symbols: [defaultOpts, WithAttributes, WithCollectorEndpoint, WithTraceBatchTimeout, WithTraceExportTimeout, WithTraceMaxExportBatchSize, WithTraceMaxQueueSize, WithMetricsExportInterval, WithMetricsExportTimeout]
  - path: internal/observability/observability.go
    symbols: [Observability, observability, NewWithConfig, New, PreStart, Start, Stop]
  - path: internal/observability/metrics/metrics.go
    symbols: [Metric, GetMeter]
  - path: internal/observability/trace/trace.go
    symbols: [Enable, Enabled, StartSpan, End]
---

# OTLP 可观测导出

## 先讲个场景

请求穿过多个组件时，业务指标、运行延迟和追踪信息并不只在最终响应里出现。比如网关或 agent 想记一次查询耗时、索引队列长度或某批任务状态，运维另需从 collector 聚合各进程的数据。若每条记录都直接调用远端采集器，就得在每个业务位置承担网络、批处理和失败的处理职责。

vald 在上层和导出器之间拆了两层：各个 Metric 注册观测仪器，业务代码使用 trace 起止标记；OTLP exporter 负责创建 TracerProvider、MeterProvider、处理器和协议通道，然后把它们发布到进程的全局注册处。这里有两类信号、两种后台策略以及退出时的清理。把「能导到 collector」说成「每次请求同步发一份 telemetry」，或把 exporter 停止后的返回 nil 说成所有数据都已送出，本地采集开关、异步批处理和远端是否保留记录，需要分别核验。

## 一句话职责

`otlp.New` 根据 collector、批处理及属性配置准备内嵌的追踪和指标 exporter；`Start` 创建并发布两类 Provider，配置好的 Metric 与业务 span 通过 SDK 产生观测。`observability.NewWithConfig` 组合可启用仪器及 exporter，`PreStart`、`Stop` 负责相应注册和清理衔接。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f84-layers" data-kind="arch-layers" data-title="应用的度量与 span、SDK 对记录的处理、OTLP gRPC 导出和 collector 的职责层次"></figure>

`metrics.Metric` 接口提供 `View() ([]View,error)` 与 `Register(Meter) error`，业务观察器的登记由各组件负责；真正的测量使用 OTel 仪器或可观察回调。`GetMeter()` 从全局 MeterProvider 取得名字为 `vald.vdaas.org` 的 Meter。它与 Vald 的向量索引、图或 RPC 是不同对象。`trace.StartSpan` 和 `End` 同样是包装器：开始一个 span 后把上下文继续传下去，结束时调用其 End，供对应处理器看到区间。

OTLP 导出器里的 MetricProvider 使用 `PeriodicReader` 和 `metricsViews`；TraceProvider 使用带批处理器的 span processor，并配置队列上限、最大批和超时。两者分别附加 `Resource`，表达进程靠什么被识别。Attributes 通过配置生成的 key/value 放入这些 Resource。在该包中 `ServiceNameKey` 和 `opentelemetry` 的 service.name 一致，AppNameKey 的 `kubernetes_name` 及 TargetPodNameKey、TargetNodeNameKey、NamespaceKey 是另外的键；读取采集侧标签时注意分清名字。

本页的「可替换」意思是可以给上层 `WithExporters` 或 `WithMetrics` 注入别的实现，不意味着这个具体 OTLP exporter 能自动切换任意后端。OTLP 是协议，collector 是由它连接的服务；Vald 不会创建 collector 进程，不配置退出后的存储、告警、看板或长期保留。OTLP 里的 tracing、metrics 也与日志分别由自己的链路管理；打印到日志不能自动当成一条 metric。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="vald-f84-assembly" data-kind="flow-chart" data-title="NewWithConfig 的分支：自定义度量、基础度量开关；有 OTLP 配置才构建 exporter"></figure>

`observability` 的两个核心字段是两个接口切片：`exporters []exporter.Exporter` 与 `metrics []metrics.Metric`。Exporter 只要求 Start、Stop；这里的 Metric 接口是上面的注册与视图形状，不是即时可调用的请求对象。`WithExporters`、`WithMetrics` 把实参追加到已有切片，nil 空集合忽略。重复注入如何影响注册无法只凭接口推净，但至少它不会在装配时自动去重成一份。

OTLP 的 `exp` 是更具体的导出配置：保存 collectorEndpoint、attributes、metricsViews 和两个 exporter、两个 provider。Trace 方面有 `tBatchTimeout`、`tExportTimeout`、`tMaxExportBatchSize`、`tMaxQueueSize`；Metrics 方面有 `mExportInterval`、`mExportTimeout`。两个 `Context` 入口初始化相应的网络 exporter 与 SDK。对象还保留配置和 provider 引用，因此 Start 调用后可以有供后面的 Stop 使用的资源，而不只有一条发请求的临时中间件。

选项先应用 `defaultOpts`，随后追加：trace batch timeout 一秒、export timeout 一分钟、max export batch 一千零二十四、max queue 二百五十六；metric export interval 一秒、export timeout 一分钟。同名 duration 是按 Go duration 文本解析的，不经过这个文件的长短静音规则。endpoint 为空或 duration 字符串非法会形成带参数的无效 option；trace 批量尺寸和队列为负数同样无效。`traceMaxExportBatchSize` 校验为小于零拒绝，但并不把零说成缺省替换；更大的 queue 对活跃 span 是否足够，还要与真实背压及 SDK 结合实际测量。Provider 用一个 View 切片控制指标的视图聚合与属性保留，View不会用于创建或重新 batches trace。

### span 保存和属性如何到达导出器

Trace Span 包含本包传用的 trace、span 标识、父关系、时长、事件、状态和属性，这些由打开的 Span 接口记录，并在上下文传递。追踪根不能仅靠组件名字恢复；服务身份通过 Resource 传递给 TracerProvider，单条业务字段则作为 span Attribute，二者在导出侧的归属不同。Metrics 的 Resource 与各测量属性描述来源和数据点，多个记录可以同名，通过属性区分；Metric 注册并不等同每次调用都在自行添加一个未协调的采样器。

代码中的 `trace.StartSpan` 只返回 context 和 Span；没有要求把它当普通请求结果传回业务并放入 Response。追踪上下文的传播由 header 包裹等信息沿 RPC 携带，而是否需要接收其父关系交给外部检测库的协议处理。目标 Collector 可能补充或删除属性、选存哪些类型的数据，Vald 的 exporter 不会在出站前自动对每一次调用验证对方的持久性或最终服务身份。围绕观测层，这里索引与 RPC 核心仍保存业务数据，不因加入 trace 上下文或 attributes 而改变向量 ID。

## 怎么实现的

### 新建和 Start：先有对象，才有挂在全局上的资源

`otlp.New` 只应用选项、处理致命和非致命 option 错误并返回 exp。缺 endpoint 或传入非法的禁止性参数，会表现为可区分的 option 错误；非关键的有些配置会日志警告后保留先前赋值，并不等于所有非法值都强返错。它没有到 Start 就把两类 provider 都定为成功；真正调用 OTel 构造器初始化 exporter 和组成各 provider 发生在 Start。

`initTracer` 用 `otlptracegrpc.New`，配端点、WithInsecure，再建一个 TracerProvider 和 Batch processor，写入配置的时长、大小、队列与 Resource。`initMeter` 类似地用 `otlpmetricgrpc.New` 和 `metric.NewMeterProvider` 装配 PeriodicReader、views 和 Resource。这里创建的是进程内导出和聚合资源，不证明不安全的链路一定允许到达 collector，也不证明 Collector 已接受数据。

`Start` 顺序初始 trace，再初始化 meter；任一 init 错误就返回，不继续设全局 provider。两者成功以后才调用 `otel.SetTracerProvider`、`SetTextMapPropagator`、`SetMeterProvider`。传播器组合 W3C TraceContext 和 Baggage，前者为请求间追踪上下文提供传播规则，后者独立携带 baggage；不是把整个 HTTP 报头变成某种向量指标。最后调用 `vtrace.Enable()`。它会从当前全局 TracerProvider 取 tracer，存到本进程缓存并置启用。之后 `StartSpan` 才进入正常追踪，而导出之前这里可能有已经运行的业务代码。本函数没有设置在此过程中发生失败时的完整回滚，尤其要考虑 meter 初始化在 trace 初始化之后失败的情况，不能盲写成两个都构建成功。

### 新建上层观测对象与 PreStart：错误不都从同一条路返回

`NewWithConfig` 先根据配置在传入 Metric 后追加内置对象。若 `cfg.Metrics` 非 nil，gRPC Metric 总会作为一项添加；CGO、Goroutine、Memory、VersionInfo 由各自 bool 控制。此外，group.NewWithConfig 对每个开关的检查方式与默认值分开。若没有 metrics 配置，那组不添加，而调用者传入的其他 Metric 仍随 New 传入。

`cfg.OTLP` 非 nil 时构建 OTel exporter，参数是 collector endpoint、四项 trace 批参数、两项 metric 周期参数以及 ServiceName、Namespace、PodName、NodeName、AppName 五种 Attributes。即使字段空，这里也只是按构造传值；会不会因空 endpoint 而失败，在 otlp.New 的选项层另看。若 otp.New 报错，上层返回 nil,err，不保留一个正要对外传播的错误拼装。最后把收集到的两个切片通过 WithExporters、WithMetrics 交给 New。`New` 应用不定量的选项，只有识别为 critical 的错误直接返回，非关键 Option 错误记警告继续；所以不能假设每个坏 option 都能凭其错误字符串一概叫致命。

`observability.PreStart` 逐个调 exporter.Start。一个 exporter 返回错误时，会调用它之前的那些 exporter 的 Stop，用原 ctx 清理并各自处理清理错误，最后返回这次启动错误。注意这次失败的就是当前 exporter，不把它加入应在前面启动的清理循环；部分资源是否在它自身内部初始化时已经保有，要看那个 exporter 的实现，不能假定会自动回滚。这个 PreStart 用自己的 Start 循环而不是调用 obs.Start。接着从全局取 Meter，依次向每个 Metric 调 Register；若其中某个失败，直接返回那个错误，代码未在它之前逐个撤销已注册仪器。具体 SDK 对重复注册/同名仪器失败的规则不在本层统合。

`observability.Start(context.Context) <-chan error` 直接返回 nil。它是当前接口下的实现事实；不能把调用 Start 说成会另起一个轮询 goroutine、等待 PreStart 或开始接收错误流。实际输出由 provider 内部的读/处理器和 exporter 承载，生命周期入口从 Start 与 PreStart 两方法读，不能混淆。若 exporter.Stop 报错，外层会继续下一项；若多个清理错误存在，最后可能收到非 nil 的联合错误。若没有 exporter、则它本身没有额外可清资源；而使用 OTLP 时，内部 Stop 的部分错误主要进日志，在一般成功到达尾部时仍返回 nil。

### 批处理、队列、采样和周期采样：各自负责不同的问题

<figure class="wiki-viz" data-viz="vald-f84-period" data-kind="timeline-gantt" data-title="业务记录与后台收集并不在同一线程：周期 Reader 与 trace 批处理器有独立批次"></figure>

Tracer 的 BatchSpanProcessor 接受已经结束、被采样并转给它的 span。它不会把全部请求都逐条发往 collector，也不保证保住任何开启它的 trace；最大提交批次、队列容量与等待都影响调度。这个文件以 SDK 的默认采样流程为配置基础，不代表服务必定按某个策略采样或保留；若理解为「启用后每个请求完整保留」，就把 SDK 的 sampling 与 trace Enable 两个概念混了。`TraceMaxQueueSize` 是队列大小，不是一次 RPC 能有多少并发；`TraceMaxExportBatchSize` 是提交批次上限，它与向量维度无关。

Metrics 又不同：`PeriodicReader` 的 `ExportInterval` 驱动按时间收集并导出，测量不在业务记录语句里等一次 exporter RPC。由各个组件注册的收集回调在采集时读数，具体样本与聚合受当前视图约束。<figure class="wiki-viz" data-viz="vald-f84-inactive" data-kind="flow-chart" data-title="vald trace.Enable 的快速关道：StartSpan 未启用时返回 nil，End 先判空"></figure>

`trace.Enable` 的启用 bool 与 OTLP Start 设置 TracerProvider 不相等：Start 最后才 Enable。未启用时 `trace.StartSpan` 直接返回原 ctx 和 nil，不需要另执行 `startSpan` 再扔一个报告对象；`trace.End` 检查非 nil 后才调用底层 End。很多包调用 `trace.Enabled()` 决定是否构造每项的 span 名或包围一些调试数据，这是避免开销的本地查门。这个 bool 不控制所有可能的观测：其他组件可能直接使用 OTel API、logging、gRPC metrics 或非 trace 数据。其他独立 Metrics 同样可能继续记录。中止读取可能令部分观测记录没有送出；

### Stop：先 flush，再发布清理顺序

<figure class="wiki-viz" data-viz="vald-f84-shutdown" data-kind="step-machine" data-title="OTLP Stop：trace flush 与 shut down、显式 exporter shutdown；metrics flush 与 provider shutdown"></figure>

本包 `exp.Stop` 先对 traceProvider 调用 ForceFlush，出错就记 Error 日志，然后继续 traceProvider.Shutdown 并从日志记错误；还会显式 traceExporter.Shutdown。依赖 SDK 中 provider Shutdown 可能已经涉及 exporter，此处又显式关一次是源码执行的事实，不应把这个包套成严格只调用每对象一次。若 provider 或 exporter 恰好为 nil，清理会受影响或报不足；不要将它理解成创建失败后调用仍有完全保证。

之后 meterProvider.ForceFlush，接着 meterProvider.Shutdown，错误均记日志；这里的注释明确说 provider 关停也会关闭 Periodic metric exporter，所以 metric exporter 不再次显式 Shutdown，以免输出额外的已关闭错误。该顺序停掉了周期 reader 和相应导出资源。使用调用方 ctx，因此超出截止的超时可能使数据来不及 flush。若出现 flush 错误，本包已写日志；这个方法继续其余清理动作，直到末尾才返回 nil。flush/收敛的准确性受 SDK 的准时与缓冲机制，不是被这个函数在最后改写了一致性。

上层 `observability.Stop` 对各 exporter 再次调用 Stop，并把错误加入本层返回值；这与 exp 内部先 flush 等的日志策略不同。如果只拿最后一层清理实现读，并没有保存全部各层错误的内容。另一方面，停止后的数据是否新 span 还上报、其它组件中是否仍独立抓指标、是否有全局 provider 已被后来的 Start 覆盖，都不先在源码里猜成同一开关；这里只给出实际构造和执行的每一步。

`observability.PreStart` 也可用于调试组合器与导出器对接；这不是直接启动网络模拟器或端到端测试。`trace.Enabled` 在各种业务中选择性构造 span 名，而 Start 才负责启动 Provider。若没有这个 exporter，别处仍可配置另类 observability 对象；此文件中的具体 gRPC exporter 并不照顾所有信号形式。

## 一次操作里数据怎么变

假设某进程的配置开启 Metrics，包含 OTLP 配置及服务身份标签。NewWithConfig 将业务传入的 Metric 加内置项，并创建 exp；此时 exporter 尚未 Start。PreStart 先启动 exporter，之后才在 Meter 注册 Metric。部署检查点应区分「对象成功生成」「两种 provider 初始化并发布」「度量登记成功」，不能把其中一个成功都说成全流程已经就绪。若有另一个 exporter，此前已成功启动的那几个可能被调 Stop 而后面的压库注册错误不走相同回退。

追踪启用后，业务把带上下文的关系继续传给子调用；有被采样的 Span 进入 SDK，完成时才由批处理器排入导出。该业务函数无需直接对 endpoint 发 OTLP 调用。Metric 测量在 SDK 按 View 观察和聚合，PeriodicReader 随配置的间隔收集，可能消耗 backlog；实际何时有成批数据抵达是采集过程的观测属性。一个导出错误可能表现为日志、丢失或重试行为，发送行为每次回执和错误分类都由实际 SDK 与 exporter 实现决定，不能声称所有失败都会重试或补回。

收到 shutdown 后，它用给的 ctx 试 flush trace，再转去关 tracer；度量也是 flush 后关 reader provider。若截止很小，SDK返回某失败，实际运行时，可能已有失败在日志或其他结构里记录。上层可另外记录某 exporter 的错误。如果预先选定的 processor 或 Reader 已丢弃它们，仅执行 ForceFlush 不能弥补。跟踪与度量独立，不能把两种信号的所有历史都从同一个缓冲里补出；指标也按对象对应的当前视图解释测量结果。本地查看只能证实某个阶段返回，不会覆盖 Collector 的保留策略和容量条件。

### Collector 的地址不是业务函数的另一个返回路径

`WithCollectorEndpoint` 记录的是主机地址，本文件的 grpc exporter 初始化并不会自己从业务层改码或包装一次搜索。在观测系统暂不可达时，具体的 SDK 导出器决定记录重试、丢弃或日志的细节；只有这个配置对象和 `Start` 成功，不等于其中每一颗数据已经能穿过网络。原始请求的 RPC code 与 OTLP 的导出结果各有来源，所以监控面板没看到一条 trace，不能仅据此定为搜索失败。反过来，查询已经成功返回，仍可能在后台丢失了部分未送出观测。这个边界关乎如何把业务错误和遥测可靠性分开诊断。

## 关键取舍

- ** instrumentation 与导出后端解耦。** 应用的 Metric、Span 只需按 OTel API 使用对象，导出到 collector 时不必逐处修改业务埋点。这个具体 exp 初始固定用 OTLP gRPC，并带 insecure 选项；如果目标策略要求 TLS，不在这里以该组选项宣称具备对应安全功能，而需更换或进一步配置可用的 exporter。
- **Trace 批队列与 Metric 周期收集策略分别配置。** 批大小和队列影响请求级别的 span 导出，周期 interval 影响对计量器采样；两者独立超时。分开能按负载设置，但也不能只调一个 interval 就以为减少了每个 RPC 的等待或覆盖所有信号。
- **Start、PreStart 的职责以及 shutdown 分工。** 启动在失败时要考虑此前可用资源，上层 Stop 聚合 exporter 错误；内层更详细地顺序清理并记录日志。这个责任分布不等于所有返回总是 nil，也不会替上层等待异步后台终态。读错误要在具体层读。

## 边界与常见误解

- **“OTLP exporter.Start 必须拿一个 context，就能包住全部异步发送”不成立。** Start 用 ctx 初始 exporter 和 provider，之后 Span 和 metric 是否发送由 processor、Reader 及其 timeout 管理；不能用 Init 的 deadline 代替 shutdown 或长期导出治理。
- **“打开 trace.Enable 就等于每个请求必留一份 Span 给下游”不成立。** 它是本包装器的送检门；底层采样、批量缓冲、成功结束与收集时间仍影响实际导出。Stop 只显示这几步清理，不把全局 enabled 复位，也不把其他 components 的 metrics 和日志都关了。
- **“OTLP 只可导出 Metrics；业务用普通日志就能代替 Tracing”不成立。** 本 exp 同时 initTracer、initMeter，Start 设置 TracerProvider和MeterProvider，并安装 TraceContext/Baggage。各自的记录类型、周期和导出状态不同，不因为都出自一个 exporter 就混为一份数据。
- **“OTLP 配置存在，上层 NewWithConfig 已成功一次，就全进程必然有了采样数据”不成立。** 指针判定决定是否加 exporter，构造成功只是预组；PreStart 做实际初始化和注册。外层的某个 metric register 可返回错误，失败也不自动逐个抹去已注册仪器。
- **“构造函数能捕获所有 option 错误并自动回退到默认”不成立。** New 对关键选项返回错误，其余只警告并沿用当前字段；endpoint/duration 等对不同无效选项的报错行为并不相同。零 queue/batch 的校验也不能由最小值推断为必定选默认。
- **“exporter Stop 返回 nil 即两种数据的全部样本都成功被 Collector 存入”不成立。** 内层失败可能写日志仍到 return nil；外层聚合也有自己的范围。队列丢样、采样与超时可令未完成记录不出现，一个新 exporter shutdown 不能证明历史 collector 持续可用。
- **“周期 Reader 与 trace Batch 在同一时刻一起发，且间隔就是请求延迟”不成立。** Reader 收集的是度量，批处理器处理 trace；调度不同。业务通常不直接等一个 export 完成，上调周期与更大缓冲可能影响留存和内存，不能只按一个 duration 调优。
- **“这个 OTLP 导出组会配置 TLS、collector 采集转换以及报警规则”不成立。** 此文件显式用了 WithInsecure 和一个 endpoint 地址承诺连接协议和传输类型；运营层面的认证加固、collector 部署、采样方案、保留、告警仍要另有配置，源码未把这些一概固化在此。

## 源码落点

| 路径与符号 | 重点 |
| --- | --- |
| `internal/observability/exporter/otlp/otlp.go` 的 `exp`、`initTracer`、`initMeter` | Provider、Resource、批处理器与周期 Reader、view |
| 同文件 `Start`、`Stop` | 初始化发布次序、清理与日志边界 |
| `internal/observability/exporter/otlp/option.go` 的 `defaultOpts` 与各 With 选项 | 默认时长、批量、队列、必填 endpoint 及校验 |
| `internal/observability/observability.go` 的 `NewWithConfig`、`PreStart`、`Start`、`Stop` | 组装范围、启动失败回退、外层聚合 |
| `internal/observability/metrics/metrics.go` 的 `Metric`、`GetMeter` | 注册接口与全局仪表入口 |
| `internal/observability/trace/trace.go` 的 `Enable`、`StartSpan`、`End` | 本地启用判断、缓存和 nil 安全 |

## 参考

- [OTLP exporter 初始化、发布与清理](https://github.com/vdaas/vald/blob/master/internal/observability/exporter/otlp/otlp.go)
- [OTLP exporter 的选项与默认值](https://github.com/vdaas/vald/blob/master/internal/observability/exporter/otlp/option.go)
- [可观测组合器和启停](https://github.com/vdaas/vald/blob/master/internal/observability/observability.go)
- [本地追踪包装器](https://github.com/vdaas/vald/blob/master/internal/observability/trace/trace.go)

## 与主核 / AI 的关系

RAG 或模型服务经常同时看索引查询延迟、生成一段 token 的等待与一次跨服务调用的追踪。如果把每个模型 token 或向量数都拼成日志字符串，再用停机时所有输出必然完整的假设做计量，就会误判成本和瓶颈。可迁移的是两类不同的观测数据及其采集方式：模型推理层和检索层产生什么记录，SDK 选择采样或聚合，再通向 Collector；后端发生变化不需让每段业务代码了解线上协议。涉及隐私、配额或评测时，如何选择记录属性和时间、对何种指标采样仍需上层仔细设计，本导出器本身不替它们决定。