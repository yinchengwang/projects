---
project: diskann
feature: tracing-instrumentation
title: "追踪、计数器与计时：用现成的穷举证据和库内返回统计，而不是假想一个统一埋点层"
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/tracing.rs
    symbols: [tracked_error, tracked_warn, tracked_debug, tracked_trace, used]
  - path: diskann/src/graph/index.rs
    symbols: [tracked_trace]
  - path: diskann-tools/src/utils/tracing.rs
    symbols: [init_subscriber, init_test_subscriber, EnvFilter]
  - path: diskann-benchmark-core/src/search/graph/knn.rs
    symbols: [Metrics, Summary, Aggregator, comparisons, hops]
  - path: diskann-benchmark-core/src/search/api.rs
    symbols: [search_all]
  - path: diskann-benchmark-simd/src/lib.rs
    symbols: [LOOPS_PER_MEASUREMENT, NUM_MEASUREMENTS]
---
## 先讲个场景

一次查询结果没有被召回，未必是距离函数算错。也可能只是展开的邻居少、候选距离比较次数不足，或者某阶段进线程队列后等了很久。需要把“图走过的路线”“计时从哪里开始到哪里结束”“日志有没有开启”分开观察。DiskANN 有多条证据通路：核心宏把位置与等级交给 tracing，搜索的返回结构有比较数与跳数，benchmark runner 在调用外围取时间，而极快的 SIMD 微基准会用更多轮次测同一项算子。它们不是一个统一的总耗时明细，也也不是一套自动为每个阶段计时的虚构剖析层。想判断一次慢在哪里，先辨明看到的是从哪条路径收回的数值或记录；同时发出多种记录并不保证它们共享同一个时钟或批次边界。各种来源也不能按数量简单相加。


## 一句话职责

`diskann` 的 `tracked_*` 宏把明确调用者的错误、警告、调试与 trace 事件交给可选 `tracing` 依赖；具体图函数和数值内核另外暴露比较数、跳数、计时或重复测量结果，供测试与基准分析。

## 机制是什么

`diskann/src/tracing.rs` 的宏名是 `tracked_error!`、`tracked_warn!`、`tracked_debug!`、`tracked_trace!`。有 `tracing` feature 时，每个宏先调用 `std::panic::Location::caller()`，再把位置写入字段 `diskann.file` 和 `diskann.line`，将内容通过 tracing 的同等级事件发出。宏注释说，其内置位置在 `#[track_caller]` 场景未必是想要的业务调用者，所以另加这些可直接找到的位置。这是配置路径上的事实，不意味着把 `tracing::instrument` 包在每个搜索函数上就已经是在把全部阶段计时。

关闭该 feature 时，宏把实参借给 `used!` 中的 `format_args!`，让格式参数仍经编译检查、值通常未求值；这不是静默继续发送日志，也不把它等同默认打印零成本。此处代码只保证在未编译的路径不会再绑定真实 tracing subscriber。探测日志是否真能输出，要看 `EnvFilter`、调用点等级和安装方式。

**为什么三路数据不相等。** `KNN` 调用 `search_with` 取 `SearchStats`，取出 `cmps` 与 `hops` 形成 `Metrics`；重复查询时 `Aggregator` 汇总这些返回值，计算平均比较数、跳数、召回与延迟。外层则用 `Instant::now` 直接包围一段函数调用并读运行结果。搜索计数由被返回的结构定义，不等于某个异步任务的 wall clock，也不是面向所有并发查询的全局计数器。每个 `Metrics` 跟具体返回配对；另有查询包装器把比较数、跳数和重复运行的时间聚合成 `Summary`，它不会把日志变成计时。


**分清日志、局部统计与汇总输出。**

### 比较两个容易混淆的测量对象

日志内容是事件发生时的消息，其目标名与时间戳不是函数执行起止，也不等于查询命中条数。日志事件并不等于这三个字段的读数。比较次数的数值取决于搜索返回数据结构，候选变动、量化、重排、失败重试是否计入，要看具体实现；跳数可能由不同算法以自己的展开定义填写。不能单凭名字断言它等于最短路径、全局最大节点深度或一次外部系统调用。

每个批结果可带执行时长，顶层总计从运行开始一直等到各处理任务返回。它们可以有重叠，因为若干批在一段时间并行。多个批的延迟直接相加可能大过墙钟时间，而该总时间代表整段作业，不是单一请求的首字延迟。`Summary` 分别保存召回和延迟：其 KNN 召回只看首轮结果，延迟则保存每一轮；数值偶尔相似，含义不能互换。该摘要中的计量并不依赖把事件打印到终端。源码分别记录这些值和调用方式，未合成统一耗时。

## 数据结构长什么样

`KNN` 的 `Metrics { comparisons: u32, hops: u32 }` 是单个查询的返回值，调用 `index.search_with` 后读 `stats.cmps`、`stats.hops`。`RecallMetrics` 有 `recall_k`、`recall_n`、`num_queries` 和 `average`；它们说明本次召回的计算口径，而非时钟读数。`Summary` 则包含 `setup`、`parameters`、`end_to_end_latencies`、`mean_latencies`、`p90_latencies`、`p99_latencies`、`recall`、`mean_cmps`、`mean_hops`。它记录每次重复运行的延迟列表，但对仓库明确假设确定性的 KNN，召回只拿第一次结果计算。连这个 `Summary` 的 recall 都不能理解为每一次重复都单独比较后再平均。

工具侧的 `init_subscriber` 用 `fmt::layer().with_target(true)` 与 `EnvFilter::builder()`，默认 directive 为 `LevelFilter::INFO`，在 `RUST_LOG` 环境里能找到额外过滤指令时采用它们；最后在 registry 安装。`init_test_subscriber` 构造选项相近的另一个容器，但用 `set_default()` 返回 `DefaultGuard` 限定有效范围。两者不是一类全局状态：一个一旦初始化就作用于进程，另一个在测试作用域释放即结束。没有安装 subscriber 时宏本身不保存消息，因此“调用过 trace”不等于某处可恢复这些事件。

`diskann-tools/src/utils/tracing.rs` 是 CLI 的日志初始化入口，文件名并不是统一计时器。`diskann-benchmark-simd` 的测量设置另有 `loops_per_measurement`、`num_measurements`，用于微基准，而不是在 DiskANN 核心搜索里分配阶段耗时数组。普通查询 `Aggregator` 的百分位、SIMD 的重复测量和顶层构建报告代表不同量表；字段名称不能混用。


### 测试订阅者给的是作用域

测试用订阅者只在当前作用域内作为默认生效，guard 释放便撤销。它不替业务代码持有查询互斥锁，也不自动把跨线程的全部事件接入同一份日志；生产环境的全局安装器与这种本地作用域安装器不是同一生命周期。测试可以证明无初始化冲突，但不能据此断定另一个运行器的输出目标或全局格式相同。

日志的用途与这份结构化结果确实不同：日志负责事件，返回值保存一次查询的具体数据。 默认日志层把目标名字也格式化成可见字段，还有筛选订阅者、可为事件提供上下文的作用域。它们处理的是一个事件和当前观测环境，并不把这些事件重新组织成可多列查询的表格。观察者需要一个汇总查询时，应读结构化返回的 `Metrics` 和汇总对象；若要原材料，订阅者决定抓取、筛选、聚合和存储方式，本页不假定本地 `fmt` 就是唯一的长期采集器。

## 怎么实现的

### 1. 显式调用者位置不是动态调用栈

`Location::caller()` 在允许跨栈查询调用点的位置返回调用者，随后作为普通键值字段绑定给 tracing 事件。它比源码里 `file!()`、`line!()` 更接近业务调用位置，但只在 `tracked_*` 的展开位置采纳调用者值，不是一张全程序准确动态调用栈。外围包装、宏从另一个转发宏调用也会改变所得位置。诊断时要看使用的包装链，而不是假定每条日志的行号必是函数内部。

### 3. 等级过滤与读日志的代价

`tracked_*` 等级由 subscriber 过滤决定，debug 或 trace 默认可能被 INFO 默认配置屏蔽；`RUST_LOG` 覆盖允许增加过滤目标、等级或改变输出方向。配置错名或初始化失败不能从宏调用成功推断。过滤关闭可避免实际事件输出，但外层传实参的执行方式仍受实际代码绑定规则影响。不能只按 `format_args!` 的字面存在般就推断每次调用完全成本为零。日志也不是多线程统一的逐查询标签；跨线程关联需其他上下文。

### 2. 作用域订阅者与全局订阅者

`init_subscriber()` 对当前进程安装全局 subscriber，通常在独立 CLI 入口调用。`init_test_subscriber()` 用作用域局部 guard，测试中并行线程不会共享同一个直接打印的格式化订阅者；guard 丢弃后恢复。把它们当同一所有权机制，或期望全局/局部掺合时都符合预期，是接入日志前需要检查的。其他使用原生 `tracing::warn!` 的调用点应分别判断，不能假定它们也带有 `tracked_*` 的两个位置字段。

### 4. 查询内的计数随搜索返回值而非全局账

对 KNN 的 `Search::search`，`search_with` 返回 `SearchStats`，实现用手取 `comparisons: stats.cmps` 与 `hops: stats.hops`。具体哪些展开和比较计入 `stats`，由搜索返回结构及调用算法定义。本页从这些返回字段看每个查询，并未证明其已包含每次磁盘 IO、全部重排或扇区读取。比较数与实际召回率也是不同统计，增加一点跳数不一定产生新结果，提升召回也不保证一定更慢。

### 5. 统计外围以 Instant 测窗口

在搜索与构建 API 中，`std::time::Instant::now()` 设在查询调用或批循环之前，并在结束时取 elapsed 运算。对多批基准，除了每项计时，还记录整段从调用开始到等待完成结束的时长。这个 span 包含同步或 await 上下文却能观察到墙上时间和等待，而不提供细到“哪一阶段花了多少微秒”的断点表。对外层代码发起的请求包装与否，决定测量边界重叠和包含哪些准备步骤；分别看时不可简单相加。

### 6. Rayon 同步与 Tokio 异步的计时不共享停止线

KNN的聚合 `Summary` 可保存重复运行的每组端到端延迟，同时 `SearchStats` 的均值是查询之间的平均比较与跳数。扩展到整个构建时，外层批的范围、同批执行时长与等待其他任务的总时间，也在不同类型中。若未来想区分邻近搜索和存储开销，要把计时从图返回统计里分出关键边界并核对图实现，目前不能把某个通用地反映全部分解的一列当成事实。`Summary` 的召回只比首轮，而延时列表可多轮，正是数据含义不同的证据。

### 7. 同一算子极短时要放大测量工作量

`diskann-benchmark-simd` 的函数以 `loops_per_measurement` 设每次要重复多少内循环，再用 `num_measurements` 记录多少个样本。这样可以减少计时分辨率不足和运行过短的影响；也意味着直接读数可能只是循环累计的一部分，不能当一次向量查询的延迟。这个工具中的常量是可供检查的，但机器、核心与实现各有差别，本页不给出该机器的测量输出。计算计数和实际调用次数亦不能相互替代，除了 SIMD 多路计算、流尾处理。

### 8. 输出在哪里，怎样判断实现改了观测行为

搜索等功能返回值会走 `Summary` 或 `SearchStats`，CLI 及开发日志常走 tracing subscriber，有些 benchmark 再在终端打印构建结果并把机器结构写 JSON。用户除非是修改应用的控制流，否则应优先读可用返回数据；只有确实有这些数据才能绘制分布或时间线。结构字段与日志文案是两种证据，解释性能时须回到对应调用。性能出问题时应先拿同一数据集的单次查询返回验证候选与跳数，再对比采样延迟。发布一个更详细的日志事件可能改变调度和缓存，不能把“开启某些昂贵调用的日志”视作与未开启完全同价的测量。

## 一次操作里数据怎么变

查询调用前基准先读时间，图搜索随之以后台或同步工作遍历若干邻居；每个查询若成功返回，附带自身比较和跳数。它返回到外层后，外层的结束时间计算出一组延迟，汇总器保存比较均值、跳数均值与首次结果召回。返回的统计属于这次调用，下一查询或下一轮不应凭共享计数器读出旧结果；若计数器是别的构建/优化报告的一部分，必须核对是不是同一类返回值。

观察本身既面对结果，也面对运行条件。例如只比较 `Summary` 里的 mean 或百分位而不看具体 n、重复次数、查询与并发设置，难以说明变化来自哪一项。需要先看导入的数据和 build 是否一致，再对照参数与实际返回。若返回字段不足以诊断，就应明确扩大哪一类记录或另外测哪个边界，而不是因为一个均值不同就编造性能转折点。

计时也需要一个可核查的观察对象：取时间点、调用、取结束值，先后次序要和返回值绑定。比如一些短内核执行时间很短，测一次会有分辨率限制，另一套微基准才用重复循环及多次测量把这段工作放大。重复测的是累计操作而非免费的同一个耗时，不能把它除以循环数后直接替代端到端单查询。

而只写一个含时长的结果并未自动完成关联：整个运行的等待可能包含多批重叠，批延迟的加总并不等于总墙钟。对 Python 或远程服务的外层记录，如果不见 DiskANN 返回结构中的计数，就只能当作另一次外部测量，而不是同一结构的一列。

同时，`tracked_trace!` 可能在展开、插入或维护邻居的选定位置触发。过滤使低于门槛的事件不输出；若启用并装有 subscriber，FORMAT层接收字段及内容。日志是否回收、保存在哪个文件或面板取决于订阅者，源码当前的这个 macro 不帮用户定义长期储备。因此两种证据在时间上相关，但日志数量或时间戳并非与 `cmps` 一一映射。

## 关键取舍

显式 `Metrics` 和 `Summary` 的计算流容易查证，不是把每次操作都强行当成一次计量事件；tracing 事件有自定义调用者位置和等级控制，适合出错时查看所走过的代码区域，却不承担整套性能剖析。通过直接 Instant 包围代码不改变被计时函数就可记下长短，但高开销阶段与异步等待不能从一笔总时长拆解。微基准以很多轮次换取可观察，代价是测量了更多工作量。本文不拿代表性日志、实测吞吐或阶段百分比编造一条经验规律。

## 边界与常见误解

- **不是一段真正的 instrument 层自动把所有搜索计时。** 可查代码中有 tracked 事件宏，没有一套被本页确证的、可无条件插入/停止的标准 profiling回调SPI；返回指标与基准外包围计时是另外两条明确路径。
- **不是日志依赖关闭表示原查询被改变。** 本页核对的是历史消息不发出与宏参数上的编译提示；不能说关闭事件使搜索计数或函数调用重新排序，零开销仍需按构建验证。
- **不是比较次数与跳数能替代阶段耗时。** `SearchStats` 的归约纳入哪个返回定义要看算法，不能从名字推出它包含了可选后处理、重排时间或每一块取指算数。
- **不是每次重复都单独算召回。** 聚合假设确定性，召回用第一个严格成功结果；延迟列表包含每次运行。要审计有随机性或多次种子的召回，得新增或反复调用能单独保存的结果路径。
- **不是默认 INFO 下调用过 trace 就能看到踪迹。** 过滤规则、真实 subscriber，与日志中“diskann.file”包装的位置决定实际披露哪些内容，输出不等于可回放全部程序状态。

## 源码落点

| 位置 | 符号 | 实际用途 |
|---|---|---|
| `diskann/src/tracing.rs` | `tracked_error!`、`tracked_trace!`、`used!` | 调用者的显式位置字段和关闭 feature 的路径 |
| `diskann-tools/src/utils/tracing.rs` | `init_subscriber`、`init_test_subscriber` | 全局日志和测试作用域安装 |
| `diskann-benchmark-core/src/search/graph/knn.rs` | `Metrics`、`Aggregator`、`Summary` | 返回比较/跳数、计时、聚合与首轮召回 |
| `diskann-benchmark-core/src/search/api.rs` | `search_all` | 从同一观察入口看到真实调用结果 |
| `diskann-benchmark-simd/src/lib.rs` | 重复测量用循环次数与样本数 | 短算子的重复计时，不是图查询 |

## 参考

- [DiskANN 源码](https://github.com/microsoft/DiskANN)：`diskann` 核心、日志封装与 benchmarks 的实现。
- [tracing 指南](https://docs.rs/tracing/latest/tracing/)：事件与字段的概念背景；本文不把外部通用功能误写为 DiskANN 已实现。

## 与主核 / AI 的关系

想优化检索链路，应该先分清调用的耗时、比较了多少候选、结果来自哪一套代表。主核引入可观察性时，计时窗与业务结果必须可对齐，但不必用追踪日志替代核心指标。对于 AI 任务，包在模型前端的检索可以使用外部计时将网络、编码、搜索和重排分段；本页的 DiskANN 源码只证明它自己提供的可核验部分，不能把缺少立即可用分段接口写成这些耗时从未存在。





<figure class="wiki-viz" data-viz="diskann-f76-trace-layers" data-kind="arch-layers" data-title="证据分层：调用位置的日志、库内搜索计数、外围基准计时，各自报告不同的事件"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f76-trace-layers.html" title="证据分层：调用位置的日志、库内搜索计数、外围基准计时，各自报告不同的事件" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f76-time-sequence" data-kind="sequence-diagram" data-title="计时在调用外围开始和结束；内部计数随返回结果而来，日志则另行触发"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f76-time-sequence.html" title="计时在调用外围开始和结束；内部计数随返回结果而来，日志则另行触发" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f76-gate-branch" data-kind="flow-chart" data-title="观察路径分叉：等级关掉时事件不发，检索完成后才在外层取到时差与统计"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f76-gate-branch.html" title="观察路径分叉：等级关掉时事件不发，检索完成后才在外层取到时差与统计" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>
