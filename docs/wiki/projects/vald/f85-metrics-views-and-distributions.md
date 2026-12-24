---
project: vald
feature: metrics-views-and-distributions
title: "metrics view 与内存分布：按组件定义观察什么，用聚合和分桶决定一个值能回答什么"
page_type: feature
schema_version: 2
refs:
  - path: internal/observability/metrics/metrics.go
    symbols: [Metric, View, Meter, RoughMillisecondsDistribution, DefaultMillisecondsDistribution, GetMeter]
  - path: internal/observability/metrics/agent/core/ngt/ngt.go
    symbols: [New, ngtMetrics, View, Register]
  - path: internal/observability/metrics/gateway/lb/lb.go
    symbols: [SearchMetrics, New, failureKey, partialKey, RecordAgentFailure, RecordPartialSuccess, RecordWriteAgentFailure, RecordWritePartialSuccess, View, Register]
  - path: internal/observability/metrics/grpc/grpc.go
    symbols: [grpcServerMetrics, New, View, Register]
  - path: internal/observability/metrics/index/job/correction/correction.go
    symbols: [correctionMetrics, New, View, Register]
  - path: internal/observability/metrics/collect.go
    symbols: [CollectInt64Sums]
  - path: internal/observability/metrics/collect_test.go
    symbols: [TestCollectInt64Sums]
---

# metrics view 与内存分布

## 先讲个场景

索引入库的人想知道当前图有多大，网关想知道一次查询中是否有部分失败，运维想找出通常快但偶尔很慢的请求。三件事都可以写成数字，却不是同一个统计：图大小是一份会变化的即时量，部分失败可积累成累计次数，延迟分布需要保留多条样本进入多个区间。监控里都叫 counters 或 totals 时，用错一次统计口径就会把结束状态当总量或把快请求误读成慢请求。

vald 的指标目录把观察动作放在各组件附近，而 OTel SDK 用 View 定义仪器如何聚合。每个 Metric 可以声明多项仪器、描述和视图；同一个命名空间会服务多种组件。本页以网关部分成功、gRPC 延迟直方图和 NGT 图状态为例，解释它们的结构与内存差别。另有一个 `CollectInt64Sums` 工具把适合的累计计数读进嵌套映射，这是一项单独的受限读取，不是所有监控最终的显示函数。

## 一句话职责

`metrics.Metric` 负责注册和描述观测仪器，SDK View 指定其聚合方式；业务在回调或记录点提供当前值或样本。组件按各自目录声明指标，`CollectInt64Sums` 仅对能够表示为累计、单调的 int64 Sum 的结果收集到属性分键的映射。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f85-owners" data-kind="matrix-grid" data-title="观察者和指标目录按用途归属：索引、修复作业、网关、传输和运行时各有定义"></figure>

所有 Metric 采用同一对接口：`Register(Meter) error` 通过一个 Meter 注册仪器并挂载回调，返回 error，`View()` 返回 []View 与 err。这个接口没有一个通用的 CurrentValue 或历史查询方法；值的类型由实际注册的回调、仪器和 SDK 聚合产生。上层组合器知道怎样把业务注入的 Metric 注册，logger 或告警后端则通常看导出的结果，而不是直接调用这些对象。

目录按目录路径体现用途，而非每个进程只有某一种数据。`observability/metrics/agent/core/ngt` 的名字与值带 NGT 索引、删除和插入队列等语义，它的图统计读取清晰与细粒度指标并列。`gateway/lb` 是网关查询和写操作的部分成功诊断，事件可在其指标对象中用 map 计数。`grpc` 目录是 RPC 服务延迟和健康连接，不决定实际拥有多少连接。`index/job/correction` 的三个量属于修正作业。此外还有 sidecar、backoff、熔断、内存、运行时、版本和各类管理器等目录；名字中的服务角色不是指标共享的权限。

<p></p>

<figure class="wiki-viz" data-viz="vald-f85-schema" data-kind="struct-layout" data-title="Metric 与 View 的静态描述、SDK 仪器和采集时产生的数据点分开"></figure>

Metrics 导出的计量接口使用 `GetMeter()` 取进程当前全局 Meter 的 Vald 名字。注册者可声明单位如 1、By、ms 和描述。View 中的 Instrument 可按名字与描述选择，Stream 有聚合器，必要时指定边界、过滤或只保留部分标签。不要把 View 当作时间序列、RPC context 或一个已经装好值的 map，静态定义和记录实例是两种对象。SDK 在采集期处理相应仪器与回调，数据按属性反之构成不同点。不同 Metric 可以分别定义同一仪表名的 View 吗？此处不能只看查表方便，实际 SDK 会处理同仪表投影与视图定义关系，若有两个非冲突 Stream，组合可产出不同聚合。当前这些组件通常按目录各自声明一个所需结果，这并不是由一个人把所有组件同步到同一统计窗口。要报告额外视角应显式加 View 或定义新的仪器，不要以为加一个百分比标签就自动重算了原值。

## 数据结构长什么样

### 计数表的键就是指标对象的观测维度

`gateway/lb` 的 SearchMetrics 保存四个带互斥量的映射。search failures 和 write failures 的键是 rpc 名称加 gRPC 状态码，search partials 键是 rpc 与 recallRisk，writePartials 键只有 rpc。值记录截至目前的累计事件数目。它特意不把每个 agent 地址作为标签，以免维度随部署节点数扩大；RPC 方法、错误秩和风险 bool 仍是多维组合。一个写入请求在多个目标尝试不同结果；记录失败与部分成功的范围如何，从各个 Record 方法的职责理解才合理。

可观测计数器与通过 Record 方法自己维护的累计量属于适配：服务把已有 map 增量增长，SDK 回调在采集时 `ObserveInt64`。它不是直接在每次查询回调中瞬时给远端发一条统计请求。`New()` 初始化映射，nil SearchMetrics 的 Record 是空做操作；不能因 nil 没 panic 就认为计数已成功，`Register` 仍在另一个指针对象上调用。

与它并列的 gRPC `server_latency` 是数值样本，应交给直方图而不是覆盖并只 Keep 最后一个数。View 的 `AggregationExplicitBucketHistogram` 使用 `metrics.DefaultMillisecondsDistribution`，这是一串毫秒尺度边界：低端约从百分之一毫秒开始，经1、10、100，再到1000、10000、100000，较大值还有二阶、五阶的选择。另一份 `RoughMillisecondsDistribution` 从一至数千万数值更粗，存在于包级。两数组本身只是边界列表，不保证所有当前代码对它同作一种聚合；选择较细或较粗要看具体延迟目标和采样量。

NGT 的目录把两类读数摆在一起：IndexCount、队列长度、BrokenIndexStoreCount、创建成功与主动 GC 次数，以及可选的度统计、边数、节点数和浮点平均数。它们并不统一塞进一个 map 或一个总和。可观察仪表可以是当前总量，也能是历史累计次数；"index_count" 与 "completed_create_index_total" 的含义不可只凭末尾 count 或 total 代替各自描述。图的大小、待提交量、保存进度和检索命中数是不同层的事实，采样没有在 vector 数量相同就证明一次查询成功。

### 图状态的聚合不是把图本身逐一测量

NGT 若干 `IndexCount` 和节点数相关指标使用 LastValue，即在读取时报告最近一次观测的数值；浮点的图盘统计也有自己的 View。某些目录则把可观察值的原始数据类型设成 Float64；无论量纲是图大小、整数比例还是队列长度，实际类型和 SDK 聚合先要与业务读数对应。不要因模型向量是浮点数，就把所有统计量都理解成嵌入值或允许任意相加。关于节点指标的名称有 Node、Object、RemovedObject 及 Edges，它们说明的是图或对象存储的规模；不是在线请求返回的召回数。

### 从定义到数据面还要看什么

一个组件目录中的指标名与描述是用户读图的依据，但具体数据点只有在对应 Meter 注册后才存在。索引和请求状态会变化，而最后值聚合只是报告最近观察；采集失败也可能让读数缺失，不能将缺少数据补成此前值。Scope 名字、属性和时间是另一些来自 SDK 的上下文。此处返回的 CollectInt64Sums 使用自己的 scope，不代表全系统已对外导出。理解这一点可把代码口径的缺陷与采集器、面板、数值时间之间的差异分清。

## 怎么实现的

### 自定义累计计数：统计了哪些事件，保留了哪些维度

<figure class="wiki-viz" data-viz="vald-f85-select" data-kind="matrix-grid" data-title="不同数据形态的比较：LB 用键保留部分成功计数，服务延迟用样本进入直方图"></figure>

SearchMetrics.Register 创建四个 Int64ObservableCounter 仪器并注册一个回调。回调锁住 sm.mu，遍历每个 map，对每对 key/value 调用 ObserveInt64，附上 rpc、grpc_code、recall_risk 等相应属性。它报的是累计到当时的数量，不是只报自上次采集以来新增数；一个已存在的 key 值调大，导出端看到应累计总数。若 handler 调用 `RecordAgentFailure` 失败情况增多，累计值往上走，而进程重启、指标对象被换掉，本次新对象的计数从零起也不等于全集群历史不变。

属性所表达的是范围与风险。Search `RecordPartialSuccess(rpc, recallRisk)` 的布尔值由调用方在部分失败时计算，源码注释指出它可以是失败节点数达到/超过索引副本数，可能使部分向量不可检索。指标只是承载这个已定 bool；不自己读图或求副本。写入侧 `RecordWritePartialSuccess` 没有这个参数，判断是否影响召回要看写场景语义。比较两个指标时也不能把 search partials 的 bool 套给 write。

### 图统计：最后状态、分布和可选成本

NGT Metric 在回调中调用 `Len()`、`InsertVQueueBufferLen()`、`DeleteVQueueBufferLen()` 等接口，上报的计数常用于当前概览。完整图统计路径还调用 `IsStatisticsEnabled()`；仅开启时尝试 `IndexStatistics()`，成功才上报大量分位数、均值、节点数等。返回 err 的分支没有把每一个值重新制造成正确猜值；这次读取不能把缺项当零值，也不能假定每一套读数是绝对同时的。它们来自一份统计结果对象还是分别观察量，要看上层该回调具体怎样调用。

在其中，度分布有已有计数数组与直方图字段。代码为可观察回调 `ObserveFloat64(outdegreeHistogram, float64(count), WithAttributes(Int64("outdegree", i)))`，对每条度值索引的 count 上报相应浮点测量；indegree 同理。这不是直接把每个顶点的度当成直方图样本，而是一个带度属性、聚合后取最后值的统计值；其描述与另一个 RPC 的延迟直方图不能混淆。另有一个 `indegreeCount` 指标：代码把 GetIndegreeCount() 中各数组项相加，再除以 len，观察所得平均数。原字段名包含计数和直方图等词，因此必须先看这个适配回调怎样取值。不能把它的数值误称顶点和节点索引。

### RPC 延迟：桶是观察工具，不是时间数组

<figure class="wiki-viz" data-viz="vald-f85-buckets" data-kind="curve-plot" data-title="分桶的直观例子：低端细边界、中间段及高尾；受限边界无法恢复任意分位的真值"></figure>

grpc 的 `View()` 为 `server_latency` 选择显式边界直方图。默认数组单位与描述都是 milliseconds；实际观察端要按描述中的毫秒单位提供时长数值；传入 `time.Duration` 时应先转换，不能直接按其纳秒计数值上报。该 View 描述中强调 by method，方法或状态属性是读取分组的基础；如果错误地只取整个服务总计，就只能说总延迟分布而不能推断某方法、某错误类别的延迟。

直方图内存用有限桶保存累计计数，外加你得考虑的 sum/count。给定大小的 bucket boundaries，数据存储在桶中的占用不会随所有原始样本条数线性增长，但边界越密、属性组合越多，聚合序列数量和开销也会增加。低端几个小边界使快请求差别能被见；高端跨度大的边界则覆盖尾延迟。若绝大多数真实样本落在某个很宽的桶内，只能知道大致区间，不能由显示的几个桶恢复这些隐藏值。从这些累计桶估算 percentile 的方式由监控系统实现约定，通常不是简单地把选定桶的边界直接当真实分位值。

DefaultMillisecondsDistribution 可以在快服务与极长尾之间提供较多分界，但高端是千、万级的步增，不是每个毫秒一个桶。要评估特定的低分位或某一微秒阈值，需求会影响应否换另一个边界或选择更有针对性的统计。这里的两份边界数组没有为各服务逐一经验校准，应由设计与后续观测判断适合哪种视图。

### CollectInt64Sums：适用范围的验证和数据结果

<figure class="wiki-viz" data-viz="vald-f85-collect" data-kind="flow-chart" data-title="CollectInt64Sums：独立 MeterProvider 调到 ManualReader，筛选 int64 cumulative monotonic Sum"></figure>

此工具先调用目标 Metric 的 `View`，查看是否出错。然后创建独立 `sdkmetric.NewManualReader` 和 MeterProvider，将当前 Metric 的 views 装入，用 `mp.Meter("test")` 的局部 Meter 调 Register。这不要求调用者先设置全局 provider，也不把指标直接接到 exporter；读取由 `reader.Collect(ctx,&rm)` 发起一次。为了释放资源，函数有 defer `mp.Shutdown(context.WithoutCancel(ctx))`，错误加入返回 err；故前面读取失败也可能让结果 err 带有清理错，不能只按最初结果表象分类。

随后检查每个 ScopeMetrics 中的每项指标数据，要求类型是 `metricdata.Sum[int64]`，IsMonotonic 为 true，Temporality 为 `CumulativeTemporality`。不满足就带名字和实际形态返回错误。不会把 Gauge 或 Float Histogram 私自当作整和，也不会在增量 Sum 上逐次相加。对通过检查的 Sum，它把每个数据点放进以 `dp.Attributes.Equivalent()` 为键的小 map，再以度量名为外层键。重复等价属性点留在同一个返回位置，代码是赋值而非 +，所以结果不是对所有数据点的和；输入为合法等价集合并列时有覆盖。相同的逻辑标签如果注册时得到不同字符串表示，要遵循SDK的属性等价和归并方式，不凭原数组顺序冒险。

返回值是读取时的快照结构，不是对后续持续更新的引用，也不携带各个历史时间序列。TestCollectInt64Sums 的桩例以 k=v、值四十二演示累计可观察计数的读取，无效 View 与注册错也返回错误。这个工具能成功，只能说明所注册的该 Metric、该次收集符合前述结构约束，不能保证 Metrics 的值有完整业务含义。Meter 名在 helper 里固定为 test；不要从它推断真实进程的全部 Meter scope，或者把 bundle 中有记录当作例如 NGT 统计开关已启用。

## 一次操作里数据怎么变

例如网关查询里有两个目标失败，仍返回了一个响应。上层可以分别记录各失败及此次查询自己是否只部分成功；SearchMetrics 的失败 map 以 RPC/码为键增加，partial map 以 rpc/风险状态为键增加。随后某次采集的回调持锁读这些键并报当前值。一个结果已返回，不会自动为它增加 metric 数；需要调用点调用相应记录方法。它也不会自动比较失败数同副本数，recallRisk 的判断发生在业务侧。若写成功但目标不足，写 map 与 writePartials 表示另一类请求，不应把 search 方法的部分成功计数混成同一个总数。

收到许多毫秒延迟值时，SDK 按显式边界累积直方图的桶计数。某一采集时点只看到代表段内 aggregate 与 sample count，看不到这些样本的每条原始数值。某版本请求长了，可能只让处于新的某桶中的累计计数增加，而前面的桶总计数没改，不能把多个桶的 count 当互斥的最新请求量。在直方图的重启或换对象后桶状态不同；跨进程统计是采集系统组合问题，不是由这层指标对象保证。

NGT 的一次采集读取图大小和缓冲长度；若统计开关开启、读取成功，再生产更多分布相关值。在 `GetIndegreeCount()` 返回空数组时，代码不观察这个算术平均数，而非以一除以零或造零点。收集工具若只有方法注册了非累计仪表，则不会从中得到声称可加的总数，而是返回数据类型错误。所以对数据类型断言，比直接相加不同度量的结果更有依据。

例如某个高尾直方图 view 直接设置了一个最大值阈值，而实际延迟样本大于它，SDK 仍要有溢出处可放，不能只因没看到同样命名的边界就推断请求不会记录。属性选择也可能把特定标签隐藏，所以总计看起来和某标签分组的和不同时，应查看实际 View、显式边界的数量和属性规则。Metrics 导出的期望及其使用范围与原具体服务监控的视图要分别验收；本页不把一项记录在 GUI 上看不到直接认定为代码不计数。

## 关键取舍

- **把观测定义归属于产生事件的组件。** 在业务名、单位、描述和属性组合旁可以读到为何埋这点；网关局部状态、NGT 图统计与传输延迟不依赖同一服务实现。代价是读取必要数据要先了解目录与特定 Metric，而非有一个字段全覆盖的静态总数。
- **对率、直方图与部分成败采用不同状态。** 可观察累计计数器保留各键的累计值，显式直方图让许多样本共享有限桶；这不把实现成本等同于只保留一个当前数。合适的桶边界与维度能支持诊断；过细或过多标签又会使聚合数扩大、精度用来区分无关差别。
- **用明确属性来分可解释的组。** LB 保留 rpc/status/risk 而非全部 agent 地址，使读取者可定位是哪类失败而非单凭总数判断。做出取舍后就要按有属性的组合观察，不能把按 rpc 分类的 partial 计数与 total 再次求和重复计算同一个请求。
- **独立手动采集器是有验证的专用工具。** 它能确定性读出某些 Sum 的累计状态，但局限数据类型、时间性、单调性，以及重复键覆盖。验证失败比悄悄把非整和、非累计代理成可加指标更诚实；若需要分布或浮动 gauge，应使用对应读取方式。

## 边界与常见误解

- **“每个组件一条指标，叫total就是累计次数，叫count就是同一回事”不成立。** 接口能注册多个不同仪器；index_count 是即时规模，completed_create_index_total 是累计执行数，队列长度、部分失败次数和延迟直方图各自有不同含义与数据形态。同一 package 中也可能混有 Float Gauge 和 Histogram。
- **“SearchMetrics.RecordAgentFailure 立即发出一条指标，没发就是没记录”不成立。** 方法先修改自有 map 并加锁，回调在 SDK 采集时观察当前累计；并非在 Record 中直接调用远端 exporter。也不因返回没有 error 就保证这个对象已经注册到全局 provider。
- **“partial_success 带 recallRisk 必然意味着数据已经丢”“by method 延迟是总延迟的一个自动加权平均”这些简化都不成立。** 风险标记由调用者依据例如副本数设置；它是风险，不是实际召回率。by method 是需要按属性读取的分组分布，不是各方法的平均值。
- **“显式直方图每桶一个当前值，粗边界也能精确算任何百分位”不成立。** 桶内存是累计计数，宽桶隐藏了桶内样本，估算误差由实际分位位置和桶边界决定。优化边界必须在准确性、尾覆盖及标签数量之间取舍，名字中的 Default 也不直接保证合适你的负载。
- **“NGT 回调没看到图统计值，所以所有索引或对象数都是零”不成立。** 回调先检查统计开关并尝试 IndexStatistics；失败时跳过更多统计观察项。基础图大小和度分布读取也不是同一件事；degree histogram 值是按度的计数后观察，和把各节点的度逐项给直方图不同。
- **“CollectInt64Sums 返回映射就意味着所有 Metric 的和可加、调用点已经全部被采集”不成立。** 它只检查 int64 单调累计 Sum，不支持任意其它聚合类型；同一属性点的重复赋值还会被 map 的覆盖取代。固定局部 Meter 名 test 与非严格快照也限制了可以从中读出的运行事实。
- **“比值、桶平均值和总和可任意互推”不成立。** 成功/总请求可能需要事件总数；已有 cumulative total 不应把每个周期采集出的总数直接相加。桶的平均落到哪个边界不代表每个请求都在那，哪条属性组合是哪些样本也需要业务定义和统计说明。这里只描述值、聚合与读法，没有给出未经实测的查询质量数字。

## 源码落点

| 路径或符号 | 关注点 |
| --- | --- |
| `internal/observability/metrics/metrics.go` 的 `Metric`、`DefaultMillisecondsDistribution`、`GetMeter` | 接口、导出接口和明桶边界列表 |
| `internal/observability/metrics/gateway/lb/lb.go` 的 `SearchMetrics`、`Register`、`View` | 有界标签、部分成功与失败计数、观测回调 |
| `internal/observability/metrics/agent/core/ngt/ngt.go` 的 `View`、`Register` | 图总体、缓冲队列统计及度分布、可选统计的成功与错误 |
| `internal/observability/metrics/grpc/grpc.go` 的 `View`、`Register` | 延迟直方图与连接计数等不同仪器 |
| `internal/observability/metrics/index/job/correction/correction.go` 的 `View`、`Register` | 作业最后状态、按用途的目录示例 |
| `internal/observability/metrics/collect.go` 的 `CollectInt64Sums`、`collect_test.go` 的 `TestCollectInt64Sums` | 分隔采集器与受限数据资格检查 |

## 参考

- [Metric 接口、计量单位与直方图边界](https://github.com/vdaas/vald/blob/master/internal/observability/metrics/metrics.go)
- [网关负载均衡观察值及视图](https://github.com/vdaas/vald/blob/master/internal/observability/metrics/gateway/lb/lb.go)
- [NGT 组件指标](https://github.com/vdaas/vald/blob/master/internal/observability/metrics/agent/core/ngt/ngt.go)
- [gRPC 延迟直方图与连接读数](https://github.com/vdaas/vald/blob/master/internal/observability/metrics/grpc/grpc.go)
- [受限的手动累计和采集](https://github.com/vdaas/vald/blob/master/internal/observability/metrics/collect.go)

## 与主核 / AI 的关系

评估模型服务，经常同时需要队列积压、响应分布、部分失败和版本信息；一个数无法替代这些不同量。迁移本结构时，模型效果评测要区分离线一次推理的分数与在线采样，不要把高分桶或局部样本误当完整评测集。gRPC 延迟、NGT 状态、网关部分成功只是服务运行的可观察面，既不能代替语义质量，也不能用某个平均值概括尾风险。可继续遵循的原则是：指明事件属于哪类范围，采用合适的聚合，保留可用的资源约束，并让读图的人知道数字没有表述的部分。