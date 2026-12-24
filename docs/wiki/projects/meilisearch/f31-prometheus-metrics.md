---
project: meilisearch
feature: prometheus-metrics
title: "Prometheus 指标与监控：采样式 gauge、HTTP 直方图、任务队列读数与搜索许可"
page_type: feature
schema_version: 2
refs:
  - path: crates/meilisearch/src/metrics.rs
    symbols: [MEILISEARCH_HTTP_REQUESTS_TOTAL, MEILISEARCH_HTTP_RESPONSE_TIME_SECONDS, MEILISEARCH_NB_TASKS, MEILISEARCH_SEARCH_QUEUE_SIZE, MEILISEARCH_SEARCHES_RUNNING, MEILISEARCH_TASK_QUEUE_MAX_SIZE, MEILISEARCH_DEGRADED_SEARCH_REQUESTS]
  - path: crates/meilisearch/src/routes/metrics.rs
    symbols: [MetricApi, get_metrics]
  - path: crates/meilisearch/src/middleware.rs
    symbols: [RouteMetrics, RouteMetricsMiddleware]
  - path: crates/meilisearch/src/search_queue.rs
    symbols: [SearchQueue, Permit, run, try_get_search_permit, health]
  - path: crates/meilisearch/src/routes/mod.rs
    symbols: [create_all_stats]
  - path: crates/meilisearch/src/lib.rs
    symbols: [create_app]
  - path: crates/meilisearch/src/routes/chats/chat_completions.rs
    symbols: [MEILISEARCH_CHAT_SEARCHES_TOTAL]
---

# Prometheus 指标与监控

## 先讲个场景

运维要在几十台实例上观察搜索流量和索引进度。同一时刻，请求进入 HTTP 中间件，搜索还在等待执行许可，后台批可能正在更新一批文档，有的上一批早已写完而新批还没收尾。监控面板上看到的是不同对象的读数：请求次数累计增加、某条成功索引批的编号变化、队列里有多少正在申请表、有多少仍在等待。把某条为零看作所有操作都没执行，或直接用最后一个批次编号推测当前总量，会把服务行为看错。

这页不是一套应用指标阈值。它解释 Meilisearch 在拿到 `/metrics` 请求时怎样更新 `gauge`，哪些量是调用观测点逐步自增的计数器、哪些是每次从库中重新取样、哪些会被 reset。同时把支撑这些数的 `SearchQueue` 与统计收集放回请求流程，避免把 Prometheus 指标和持久数据库里的任务行混成同一事实。图里的示例数是解释用的小场景，不是读到的实际生产数据。

## 一句话职责

`metrics.rs` 注册 Prometheus 的计数器和即时量，`RouteMetrics` 记录已处理 HTTP 响应的次数与时间；`get_metrics` 读取调度器、搜索许可与统计数据，刷新可更新的 gauge 后通过 `prometheus::gather` 和 `TextEncoder` 返回文本。`SearchQueue` 单独管理运行中的搜索与等待中的一个有界许可队列，指标只报告其中选定的值。

## 机制是什么

### 一条 `/metrics` 请求既看登记表，也造成一次观测

<figure class="wiki-viz" data-viz="meilisearch-g06-metrics-read-path" data-kind="flow-chart" data-title="指标获取先鉴权再刷新样本，最后编码当前弹性的指标族"></figure>

`get_metrics` 接收 `MetricApi` 的 GET 请求，提取器首先是 `ActionPolicy<{ actions::METRICS_GET }>`。随后还要检查实验 features 的 `metrics` 分支，而且 `AuthFilter.all_indexes_authorized()` 不成立就拒绝。这里并不将索引统计按 Key 名单筛选后继续输出：一部分指标是全局大小、任务类型和队列计数，并非自动按租户分片。被拒请求本身也会经过外层中间件，但它的请求计数不等于读取成功。

通过检查后调用 `create_all_stats` 取当前索引统计，填数据库大小、使用量、索引数和每索引文档数。此处虽然共用公开统计的收集结构，访问边界并不一样：`create_all_stats` 汇总全部索引的占用，再按授权范围产出索引名称表。随后从调度器读任务状态分布、处理中批、上次完成批和最后更新时间，再取搜索队列人数和任务队列剩余容量。最后的 `prometheus::gather` 会编码本次采样没有更新、但已注册的其他对象，因此响应还包括这些额外指标。

### 观测类型的计算范围不同

<figure class="wiki-viz" data-viz="meilisearch-g06-histogram-gauges" data-kind="matrix-grid" data-title="请求计数、HTTP 直方图与取样 gauge 的读法"></figure>

`MEILISEARCH_HTTP_REQUESTS_TOTAL` 是带 method、path、status 的 `IntCounterVec`，增加它的是 HTTP 的 `RouteMetricsMiddleware`。请求执行回来并得到 Response 后按状态码和路径计数，然后若有 timer 就观察处理耗时。中间件把 `req.match_pattern()` 优先于实际 path，找不到该模式时才用真实 path，用于约束动态路由的归一化标签。指标被观察时不一定代表业务成功，若结果是 4xx、5xx，status 区分它。响应时间是在 metrics 已开启且资源已经登记时创建计时器，否则没有这个直方图样本；请求计数这一行却位于 open feature 检查之外，可能仍增长。

`MEILISEARCH_HTTP_RESPONSE_TIME_SECONDS` 是 `HistogramVec`，单位秒，注册了一组累积上界：0.005、0.01、0.025、0.05、0.075、0.1、0.25、0.5、0.75、1、2.5、5、7.5、10，还有 Prometheus 输出的无穷上界。每个 method/path 分类有独立桶计数与 sum、count。相邻边界的桶样本数相减，可得到该区间的样本数；桶的值是累计值，并非该时间段内的平均延迟。中位数和 P95 通常要从直方图与采集窗口推算，只能按桶边界近似。计时从路由处理开始，到响应准备返回时观察，并非客户端所见总耗时，也不保证单独测出某个模型或检索调用。

`MEILISEARCH_NB_TASKS` 带 kind 和 value，读出 `index_scheduler.get_stats()` 的任务计数；`MEILISEARCH_LAST_UPDATE` 是最近更新时间，得到后设置 epoch 秒值。`MEILISEARCH_IS_INDEXING` 写 `is_task_processing` 的标志，因此只能说明这个调度器是否正处理，不能当作最近任务成功凭据。等待时长样本由调度器按索引授权查任务，`limit`、`reverse` 与状态约束一起决定所选的是全部待办里最晚的入队任务，过滤状态包含已入队和处理中。样本值是当前时刻减去该任务的 `enqueued_at`，无任务时为 0；这个样本不是到期最早任务，更不直接等于所有请求的平均等待。任务库的容量、已用及距离停止登记的余量另作 gauge，与进程内搜索许可池是不同的系统。

### 进程内样本与固定 window 的展示

上面两行说明两类时间序列不能混淆：HTTP requests/chat tokens 计数器为累计量，有些 gauge 每次通过读取被赋新值，某些族在采样前被清掉旧标签。例如 `LAST_FINISHED_BATCHES_PROGRESS_TRACE_MS` 是上次成功或失败批中 `batch.stats.progress_trace` 的步骤耗时，逐项解析 `humantime` 字符串并转为毫秒；没有找不到值时就保留新清空的集合。`BATCH_RUNNING_PROGRESS_TRACE` 的值为可见步骤的 `finished/total`，每次只选一个处理中的批。它是当前步的进度比值，不是剩余时间。批次刚完成，不代表仍挂在运行中指标下；它可选择进最后完成批，但最后完成又可能允许 failed，因此不能把某个 last 名字解释为一律成功。

`LAST_INDEXED_DOCUMENTS_COUNT` 与 `LAST_INDEXED_DOCUMENTS_DURATION_MS` 位于最后成功文档批族。查询限定成功，类型包含文档增改、编辑、删除；由 `DetailsView` 的 indexed、edited、deleted 合计修改数量，耗时取 `finished_at - started_at`。必须在完成到当前不超过这段耗时再加五分钟时，才会设置这两个样本，否则完成 reset 后可能不出现。代码只取结果首项，它的索引标签取 `stats.index_uids.first_key_value`。一个多索引批在这个标签里可能只显示一个索引名，因此该标签不能作为完整的分索引明细；仍需逐索引核对时，请回到任务与批视图。

### 搜索许可计数与实际带宽

<figure class="wiki-viz" data-viz="meilisearch-g06-search-queue-limits" data-kind="state-diff" data-title="SearchQueue 容量、随机接纳、返回许可与获取过期"></figure>

`SearchQueue` 保存 `capacity`、`parallelism`、`searches_running` 和 `searches_waiting_to_be_processed`。`capacity()` 配给监控中名字为 `meilisearch_search_queue_size` 的 gauge；它是上限而不是当前等待数，`searches_waiting_to_be_processed` 才是已入等待队列的计数。默认构造中另设 `time_to_abort`；`main` 以启动配置构造并调用 `with_time_to_abort`。短队列的内部 mpsc 资源通道不等同于公开 `capacity` 个入场名额：其中保存已获准运行的资源回执，等待列表是独立 `Vec`。

申请搜索时先发送等待回执；运行数小于并发数且队列空时立即给回执发 `Permit`。收到新请求时若并行已满或前面有等待者，就会进入排队；队列已满则按随机位置 `swap_remove` 淘汰一条旧等待者并丢弃其接收端，让该 future 得到拒绝。归还分支先处理完成信号，再对剩余等待者随机选一个发许可。因此它不保证 FIFO，也不按租户加权。等待的 future 被取消时，`Permit::drop` 也发送归还，经另一 task 投递至循环才能释放容量。等待计数随循环事件更新，读 gauge 时不能要求它与后台数组是同一个原子快照。

请求端等 oneshot 返回后才比较等待总时长。超时就把刚得到的许可还回并返回 TooManySearchRequests，不再执行搜索。若等待期间已在队列满时被另一候选替换，它也可能提前收到拒收。获得许可不保证底层检索成功，租户过滤和索引读写还各有条件。持有者应在相应处理结束时归还，以免某个错误出口使其它搜索一直少一个可用名额。此错误再由 HTTP 响应映射，不能把排队和实际执行都视同成功。

### 多来源监测的顶部之间

<figure class="wiki-viz" data-viz="meilisearch-g06-observation-boundaries" data-kind="graph-relate" data-title="HTTP 中间件、查询业务、调度器和 Prometheus 注册对象的关系"></figure>

`create_app` 加上 RouteMetrics，HTTP 的 method 与 route 模板记录属于网关式表面；后端任务数、文档数、队列指标则来自具体内部组件。HTTP 中间件不分它触及的是搜索还是管理操作。搜索申请器为 accept 流量或部分 chat 路径加 permit，搜索任务自身之后可能生成嵌入、读文档、走远端，未必在还许可时当前操作的所有外部影响都结束。请求半成功也可能计入 4xx，不能用 HTTP 成功数反推批处理入队或任务收尾。聊天内 increment 的 `MEILISEARCH_CHAT_SEARCHES_TOTAL` 与 `MEILISEARCH_DEGRADED_SEARCH_REQUESTS` 等属于聊天分支自己的可观测点，不能只以名字猜所有聊天搜索均计入。代码存在某指标并不表示所有分支、进程或外部系统都已被覆盖。

Prometheus 是抓取与存储系统，本文只到库生成的一次文本响应的边界。它可能需要由部署决定开启功能、配置采集地址、访问认证、保留警告与重试。若运维用面板对外展示，过滤凭据、将路径标签与租户索引名限制在允许查看的范围，也属于硬件外部的部署管理。偶有超时、键入错误、数据源被抓到间歇断点，都可能留下空系列，不能把外部监控系统的最后值冒充引擎本次本地数据完整性证明。

## 数据结构长什么样

注册在 `metrics.rs` 的 `lazy_static` 中，大部分名字以 `MEILISEARCH_` 为大写 Rust 标识符，实际暴露文本用 `meilisearch_` 前缀的小写名。`IntCounterVec` 是带标签的整型累计次数，如 HTTP requests；`HistogramVec` 记录观察样本并产生桶与 sum/count，如响应时间；`IntGaugeVec` 与 `GaugeVec` 为可按标签更新的即时值。`IntGauge` 单值放入进程的 Prometheus 默认 registry，没有独立数据库表来存储这些解释结果。注册发生在 lazy 持有对象第一次初始化时，某个 gauge 被注册并不等于它已调用过 set。

请求方法、模板路径、状态、批号和索引名等分别在形成 label 时字符串化。相同批号但步骤名不同是不同标签组，同一组再次 set 则替换旧读数。聊天 prompt、completion 和总 token 是在对应业务位置添加的局部计数；降级搜索及个性化搜索另有专用 gauge。这些数字不应直接换算为供应商账单或模型精度证明，它们不能覆盖所有上游计费、失败和缓存分支。

`SearchQueue` 用 mpsc 异步通道接收每个请求的 oneshot 回执，并发出持有归还发送端的 `Permit`。`capacity` 与运行时并行数都保存在结构或循环变量，指标读取者不修改它们。对内的 `searches_running` 是 `Arc<AtomicUsize>`，与等待计数分开，故两者不覆盖同一批申请。读取时可能有人已获许可却尚未进入检索，也可能已被取消而尚未归还，因此这个计数反映许可流程的占用，不是每个底层函数正在计算的数量。超时和队列淘汰可通过信道关闭表示，不要求被拒者先获得 Permit 再自行释放。`Run` 中的原子更新与后台容器状态也不处在同一个事务里。

`get_metrics` 调用 `create_all_stats` 后得到 `Stats`，它有字节大小、索引文档数、last_update 等；不是指标表本身。`get_batches_from_authorized_indexes` 返回已过滤的批视图，查询带状态、数量限制和任务类型。由批的 progress 或其统计中的步骤耗时再转成标签和数值；非字符串的 duration 会被跳过。独立采样只保留能表达的标量，因此不能只读 gauge 重建每个任务的完整 JSON。

`SearchQueue.health` 只检查 mpsc 发送端是否关闭，不以唤醒次数、满员或某次超时作为失败。`Permit` 保存可向完成通道提交信号的发送端，代表获准资格，并非原始查询或某篇文档的拷贝。若通过普通析构提前归还，循环会接收新槽位；若 future 被取消，也会触发这个所有权清理。

最后，`get_metrics` 每个批族只选一个结果，不会把全部批的数值累加。它们在各自的查询里带状态、数量限制或任务类型约束，不能用一个「最近」概念替代。这里的观察对象是已注册的 Prometheus 数据族，需要区分浮点秒、计数的整数、毫秒的耗时和 Unix 时间戳，再用外部系统实际收到样本的时刻对照具体批次。

## 怎么实现的

### 观测动作发生于请求生命周期之间

`create_app` 通过 `.wrap(middleware::RouteMetrics)` 将 RouteMetrics 包装在内层路由，再叠 CORS、TracingLogger、Compress、NormalizePath 等。当 `call` 进来，它先根据索引调度器当前 feature 检查能否启动 timer，然后只在已登记 resource 上尝试以 method 和 pattern 开计时。随后调用 downstream 取得 future；待它的响应成功返回后增加请求计数，再观察耗时。若 downstream 返回服务错误而不是形成响应，中间件这一条递增不会按正常完成执行，不能把每个连接问题都算成一个可见的 HTTP request 计数器增量，也不能根据错误报告推测其实际仪表统计。

`get_metrics` 中 `metrics` 实验开关由调度器 features 判断；并非只查一次启动结构缓存后不回读。运行可切换 feature 端点或相关实验状态，观测的采样方式与这次调用所处实例有关。Key 范围是否覆盖全部索引由策略授权后的 AuthFilter 判定，因为 `all_indexes_authorized` 同时处理 Key 和租户层。当检查返回错误，middleware 仍可能把这次 401/403等响应计入请求计数：用户可见失败和“没有访问到海量指标”是两个问题。开发者要量它必须把监控调用作为一条独立访问事件处理，避免为获取监控就在不可信的网络随意填主密钥。

### 从内部结构到 gauge 应当有限、分叉明确

`get_metrics` 将 `database_size` 与 `used_database_size` 取为 Sizes 的 Rawbyte 值并 set；采集传入的统计参数使用 raw 大小。循环所有可用 `indexes` 更新文档数标签，即使多个索引没有样本的说法不能强加到所得 map，因为每个存在项都有值。`get_stats` 返回以 kind 为外层的统计字典，逐一设置 `MEILISEARCH_NB_TASKS{kind,value}`，没有构造一个不分类型的总任务常量。后面每个批次族先 reset 再按选择结果写入，因此同一次采样能把这批空出处理中、保留最后完成或仅留窗口内结果，不存在先显示所有历史批而新批次同时覆盖的情况。

运行批次读取 Query 带 `Status::Processing`；遍历 `BatchView.progress` 展开的 `ProgressStepView` 得 current_step、finished 和 total。它先清 reset，再只处理第一项整批；对该批写已存在的阶段比例。完成批次用 Succeeded、Failed，limit 1；解析 duration 的字符串并换算毫秒。最后文档批只限 Succeeded 和相应文档类型，求出数量与用时；`finished_at - started_at` 不是 wall timeguarantee 内全部 thread 的利用率，也不是该批文档某个单人原子更新时长。它在合理窗口没有结束时保 reset；state 可以变成过期无样本，不能从 last set 推刚才是否仍有并发提交。`MEILISEARCH_LAST_UPDATE` 只在 response.last_update 有值时 set，不能假定之前删掉的索引时间会随之清零。

任务库容量、已用与注册剩余都由调度器当前状态计算。`remaining_size_until_task_queue_stop` 给的是距离停止登记的余量，可与最大任务库字节及已用大小交叉核对。`get_metrics` 等待样本所用的查询明确设 `reverse` 和 `limit`，又只看 Enqueued、Processing，结果不是所有历史入队任务的最小年龄。它以一个抽样任务计算当前值，不能作为线程开启后的全部等待分布，也不能证明调度器总是按到期先服务。

### 搜索许可的计数和公平选择

`SearchQueue::run` 实际控制同时运行的捕获对象和等待 Vec。每个 `Permit` 构建时带一个向 finished 通道发送的 sender；当这一请求结束就归还，循环里的计数器减一；若 queue 还剩请求，随机选择并对其 oneshot 发送新 Permit。上界的一部分代码减少重复计数，但 `saturating_sub` 不等于调度中可能有多余门能永久保证不漏计数，所以要遵循每获许可必在完成范围归还的约定。循环每次从 finished 分支和最外 mpsc 取得请求后还会 store 当前 metric gauge.每次读原子时用 Relaxed，它总能看到某个合法已写入值；它不承诺与另一次读相同，也不等同业务数据读写使用的 MVCC txn。

反复接纳时，归还分支处理一次完成信号就最多给一名等待者发许可；新请求在并行已满或队列非空时进入等待，超过等待上限可替换某条旧请求。容量为 0 且没有空位时，新请求直接丢掉等待回执。请求端发送信道后等待回执，再核对 `elapsed()`；曾收到的许可若已超时，仍要归还以免永久消耗名额。这里的许可计数不是后台索引器的线程预算，也不涵盖模型服务的排队；检索上账与写入磁盘是不同可观察对象。

### 观测设计中的尺度取舍

用集中 registry 和可直接得到的计数/度量，运维可很容易将客户端访问量与超过固定门槛的调用连起来。大部分数据是配置独立可读的明示标签，使用 Ansible、Prometheus 的常用查询即可读取。代价是它只大致反映进程内明显的对象；批号、索引标签增加 label 的系列数量，外部系统还要做时序存储和过期管理。在本仓库中 reset 的几组可以清理上一批标签，但 HTTP route labels 不保证记得每个临时动的值，不能从代码这一个 get_metrics 响应预测所有内存成本。

按需采样比仅保留启动时的数字更接近当前状态，但读取监控自身会查询数据库与任务空间，部分值只在处理分支时计算。若根据这些数自动调并发或重做索引，应采用有上下文的阈值与缺失判定，而非把一次输出当作实时时钟。磁盘使用、文档成功数和模型费用也不能仅用一个 `is_indexing=0` 或请求总数推定。

## 一次操作里数据怎么变

假设两个搜索已获许可，第三个仍在等待。抓取请求先确认获取资格，再读索引统计与任务、搜索许可的当前样本。期间队列可能满员并把旧等待者换出；某个处理归还后，又有申请取得许可。下一个样本的等待人数与运行人数可能变化。步骤进度可从较小比例变高，也可能因 reset 与批号更换而消失。抓取过程包括数据库查询，不是所有对象同时冻结的快照。

假设第 7 号文档批成功，第 8 号正在处理。第一次抓取可能显示运行批 8、最后成功批 7。若 7 已超出它的展示窗口，下次抓取前会清掉旧的两个 gauge；8 成功后也可能成为新样本，同时改变任务计数和文档总数。HTTP 中间件则在响应产生后再记录，所以这次文本里通常尚未含当前请求刚完成的增量，下一次才可读到。外部 Prometheus 是否保存、告警是否发出，又与这些步骤分开。

若用户查询需要许可，业务可能在队列里等，等得过久，HTTP 仍可能返回失败，许可未被用来执行搜索便被归还。这个失败也可能计入请求量；队列实际处理的数和运行中的步骤另有字段。若要对账某次导入，应同时追踪其任务号和批结果。比如先记录一个文档新增任务，文档量 gauge 可能因窗口失去旧批而消失，之后又出现新批的数值。某次常规查询成功并不证明后台批在同一个事务里提交。若需要确认导入，应以该任务号查询终态，再读样本文档与统计，不在两个不同时间点的样本之间推算一个批次。这里的进程内指标只帮助定位，任务终态与持久数据仍需各自确认。

## 关键取舍

- **从活跃对象读取关键运营数，再由 Prometheus 统一文本编码，便于接入。** 代价是标签值代表某个时点的样本，有些旧批值在 reset 后消失；文档计数也可能看似下降，实际只是采样时未取到已过窗口的批。即时样本本身不保留全部历史，要查历史需外部时序保存并核对抓取间隔。
- **为 HTTP 时间保留一组固定桶，并提供累计总和与次数。** 它能在恒定存储量下估均值和尾部分位，并适合外部按窗口汇总；代价是离桶边界距离不精确，自定义任意窗口需图表公式处理。对建模自旋等待的磁盘、模型调用、canonical reranker 响应或网络延迟，他处的观测可能才是源。
- **搜索有显式上限、随机淘汰与归还，避免无限增长直接占满资源。** 常规运行定时刷新允许用量约束，但也使 rare latency 等待者被拒，监控可先在 gate 前看到它。等待不受个别的 FIFO promise，容量增大并不等于吞吐无条件提高；超时只从请求侧终止自己的候位，不替索引数据库或外部模型改变原任务。

## 边界与常见误解

- **“查看一批指标只凭 `metrics.get`，或看索引权限仍能读到相应子集；未开启 feedback 也会返回同样页面。”** 当前 get_metrics 还要求特定 practice metrics 已启用且 Key 全部索引授权。不是看到公共搜索权限就能查监控指标。开启时下降代码中含运行 features，而不是仅读启动布尔；功能开关与范围过滤不可凭面板假装置替代。
- **“HTTP请求总数等于后台索引完成数，时间桶扣相邻两个能得精确 P95，gauge 值都能相加减。”** HTTP 计数包含各种路由与结果；直方图是观测请求处理用时，分桶有粗粒度和累计语义，计数还会受观测是否原来开启影响。任务数、当前文档、最后完成批与队列容量是不同模型和标签，不能相加当作总失败、可回收线程或磁盘文件大小。
- **“旧批过期后就不是成功批；进度百分比就代表剩余秒数；滞后等待为零就是无负载。”** 最后完成批可从成功或失败状态中选，其耗时另转各阶段毫秒；文档批辅助 gauge 只保留成功批并受五分钟宽限约束。运行中的数字是一个批的步骤完成比例。任务等待样本无匹配项时置零，按一个较晚入队任务计年龄；缺少一个样本并不证明对应资源空闲。
- **“可以拿 Query counters 反向猜所有采集方式，开启 Prometheus 就当然加载到所有指标且不泄漏。”** 起步可能需要注册、权限和运行开关组合，抓取、丢弃、模型生成无关的失败都在外部。部分 label 含实际索引和 task uid，还有 provider 数据与日志不属于 dashboard 统一过滤范围；凭 key 全索引可能即可读整台实例的运营信息。关掉甲体的开关不能自动移除别处已保存的时序。

## 源码落点

- `crates/meilisearch/src/metrics.rs`：所有静态登记对象的名称、类型与标签。
- `crates/meilisearch/src/routes/metrics.rs`：`get_metrics` 的两项准入检查、读取索引统计、批次采样窗口与 reset，以及 TextEncoder 输出。`crates/meilisearch/src/middleware.rs` 的 `RouteMetricsMiddleware` 说明请求计数和时延。
- `crates/meilisearch/src/search_queue.rs`：`SearchQueue::run`、Permit、获取等待超时与健康判断；`crates/meilisearch/src/routes/chats/chat_completions.rs` 的 counters 记录聊天中的搜索。
- `crates/meilisearch/src/routes/mod.rs`：`create_all_stats` 共用统计汇总；`crates/meilisearch/src/lib.rs` 的 `create_app` 将其中的中间件挂到应用。

## 参考

- [Meilisearch Prometheus 指标登记表](https://github.com/meilisearch/meilisearch/blob/main/crates/meilisearch/src/metrics.rs)：计数器、直方图、gauge 及其标签。
- [Meilisearch 指标接口和采样分支](https://github.com/meilisearch/meilisearch/blob/main/crates/meilisearch/src/routes/metrics.rs)：获取、刷新与编码。
- [Meilisearch 路由计量的中间件](https://github.com/meilisearch/meilisearch/blob/main/crates/meilisearch/src/middleware.rs)：计时与请求计数的位置。
- [Meilisearch 搜索许可调度器](https://github.com/meilisearch/meilisearch/blob/main/crates/meilisearch/src/search_queue.rs)：容量、等待、超时、归还。

## 与主核 / AI 的关系

当一个本地知识助手或检索代理需要运行监控，可以借鉴取样的语义分层：HTTP 入口值、后台工作的剩余时间和当前队列占用不能用同一标签或恒等式描述。AI 请求的耗时还包含模型的连接、排队与生成，库的响应时间或 token 计数都不能直接代表训练、缓存和最终输出的质量。若 agent 根据监控自动调搜索并发或重建索引，应设独立验证及可回滚条件，避免一次读数为零便宣称资源已释放。把数据范围、过期批号与缺失值当作可解释状态，才能让排查与权限管理不误销现有凭据或在多人租户中泄露运维数据。
