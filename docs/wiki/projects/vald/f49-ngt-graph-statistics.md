---
project: vald
feature: ngt-graph-statistics
title: 图统计不是配置回显：NGT 分布的采样、拷贝与观测入口
page_type: feature
schema_version: 2
refs:
  - path: internal/core/algorithm/ngt/ngt.go
    symbols: [GraphStatistics, NormalStatistics, AdditionalStatistics, ngt, group, GetGraphStatistics, getGraphStatistics, fromCGraphStatistics, GetErrorBuffer, newGoError]
  - path: internal/core/algorithm/ngt/option.go
    symbols: [WithCreationEdgeSize]
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [loadStatistics, IndexStatistics, statisticsCache, enableStatistics]
  - path: pkg/agent/core/ngt/handler/grpc/index.go
    symbols: [IndexStatistics, IndexStatisticsDetail]
  - path: pkg/gateway/lb/handler/grpc/index.go
    symbols: [IndexStatistics, mergeInfoIndexStatistics, sumHistograms]
  - path: internal/core/algorithm/ngt/ngt_test.go
    symbols: [TestNGT_GraphStatisticsWaitsForWriter, TestNGT_CloseWaitsForInFlightReader]
  - path: internal/sync/singleflight/singleflight.go
    symbols: [Do, doCall]
---
# 图统计不是配置回显：NGT 分布的采样、拷贝与观测入口

## 先讲个场景

运维打开图统计，想判断图是否出了问题。他想查的是某些节点有没有出去的边、删除后对象区是否仍占空间、度数有没有聚集，再结合节点数量、对象数量以及边数量判断。`GraphStatistics` 把这些结果统一返回。有一次生成的数据，也有分布数组和摘要标量；但它没有从前的版本，不是趋势图，也不是一个保证永远健康的声明。一次索引完成后，服务可能已经调用它；若有关变量尚未配置，则服务只能回报未启用或未就绪。运维要分辨这些不同的回答。底层要占用时间来读图，服务又可能只给上层预先保存的结果，多台机器也有各自的快照。运维使用一项指标前，应先弄清数字从何处生成，是否经过网关加工，以及它代表哪一次观察，而不是直接把它当成写入完成后的实时反馈。

## 一句话职责

封装 `GetGraphStatistics` 在索引读锁下调用 NGT，把 C 图统计复制到 Go，再释放 C 统计对象；它合并的只是同一实例、同一键上的并发取数请求。agent 在启用统计时预取并缓存响应；网关合并多 agent 的结果，是另一层计算，与单实例防抖无关。

## 机制是什么

### 谁生成、谁保存、谁能看见

底层 CAPI 对图做统计计算并返回结构体和变长数组。Go 的 `GraphStatistics` 留出相同字段的 Go 值，复制后 C 结构立即释放。封装不附带来历史版本，也没有提供按查询条件筛选节点；读到的是一次计算结果。`NormalStatistics` 与 `AdditionalStatistics` 在统计模式中分别传 `'-'` 与 `'a'`。默认封装入口是 `NormalStatistics`，agent 的 `loadStatistics` 要的是 `AdditionalStatistics`；不要把两个模式的返回等同，更不能把字段名表中每一项都默认为两种模式下均填充。该代码层不定义 `a` 模式中每项扩展代价，不能把缺少的 C 库证据补成精确耗时。

### singleflight 在计算前合并，不是加一层 TTL 缓存

`n.group.Do(ctx, "GetGraphStatistics", fn)` 的键固定，`m` 统计模式并不是键的组成部分。同时到达的同键调用共用一份结果；首个调用负责执行，其他人等它。工作完成后，`singleflight` 删除登记，后续新调用未赶上这次可能重新遍历，哪怕设备刚算完。因此这里节省的是重叠请求的重复工作，而非把所有请求数量各自算一遍。多个独立 `ngt` 对象又有各自的 `group`，不能跨实例消重，图仍按各实例的数据独立统计。

<figure class="wiki-viz" data-viz="vald-graphstat-sampling-fork" data-kind="flow-chart" data-title="从同键并发到一次图遍历：shared、取消与有限重试"></figure>

在上面这张图有一部分只针对内部重试：即使处在一个 shared 返回，若上层拿到可重试的失败，并且 `cnt` 仍大于零，封装会对“同一次逻辑获取”减少计数，再递归调用 `getGraphStatistics`。退避以调用栈递归表达；没保留一份睡眠时间，也没把 `shared` 直接更名为成功。失败与统计未就绪的处理不同，不能把它说成 indefinitely retry，或说任何取消都会导致重算。

### 附加统计有独立驱动开关

`ngt` 的 `group` 是 `singleflight.Group[*GraphStatistics]`，在此保证同键合并；agent 的 `enableStatistics` 与 `statisticsCache` 则负责是否预取、何时读取。`graphStatistics` 的 C 调用还收到 `size_t(n.ces)`；`WithCreationEdgeSize` 会保存正数到 `n.ces`，供该处的底层遍历使用。配置开关控制上层是否取数，并发合并控制取数是否重叠；二者都不说明统计已经生成。上层可以启动 agent 正常搜索而不开启统计加载，也可以启用后等到缓存可读才观测；运维不能把配置值看作实测度数。

## 数据结构长什么样

`GraphStatistics` 有二十四个标量字段与三个切片字段。它并非几十个都同型的数值：`Valid bool`；中位数用 `int32`；最小、最大、众数、对象与节点等计数用 `uint64`；方差、均值、分位数用 `float64`。原点库返回 C 的类型，按字段类型转换成 Go 值。

| 关注问题 | Go 字段 | 在这个 Go 结构中的形态 |
| --- | --- | --- |
| 表的统计是否有效 | `Valid` | bool，不表示每个度分布都有某种阈值判断 |
| 通常节点有多少入边和出边 | `MedianIndegree`、`MedianOutdegree`，辅以 `MeanNumberOfEdgesPerNode` | 中位数是 int32；均边数是 float64 |
| 最少／最多／常见度数，离群多远 | 对应的 `MinNumberOf*`、`MaxNumberOf*`、`Mode*`、`VarianceOf*` | 最小、最大、众数是 uint64；方差为 float64 |
| 低端异常是否集中 | `C1Indegree`、`C5Indegree`、`C95Outdegree`、`C99Outdegree` | 四个有各自命名的 float64；不能只把四者当作一个总体平均 |
| 原生分布是什么形状 | `IndegreeCount []int64`、`IndegreeHistogram []uint64`、`OutdegreeHistogram []uint64` | 三条按 C 返回大小创建的 Go 切片；入度的数组并不叫 Histogram |
| 索引里还有哪些对象与规模值 | `NumberOfObjects`、`NumberOfRemovedObjects`、`NumberOfNodes`、`NumberOfIndexedObjects`、`NumberOfEdges` | uint64，各有语义，特别是删除对象可能与总对象并存 |
| 无连接的点及对象区占用 | `NumberOfNodesWithoutEdges`、`NumberOfNodesWithoutIndegree`、`SizeOfObjectRepository`、`SizeOfRefinementObjectRepository` | 前者是本类统计描述的关系，后者是大小字段，不宜凭名字当成 Go 每秒实时值 |

标量是独立字段，切片则是指向元素数组的描述。`fromCGraphStatistics` 为每个数组各分配一次 Go 切片，从三组各自不同的 C 长度与指针复制。其余统计标量并不依赖其中哪一条分布数组；归档或只读取标量的响应时可以忽略数组内容，但不能把它解释为底层没有算数组，也不该修改共享数组以改变标量。`IndegreeCount` 的每项从 C `size_t` 转为 `int64`；两个直方图的每项转为 `uint64`。这里只说明已转换的元素类型，不将数组长度、桶宽、边界的 C++ 定义冒充本页事实。`OutdegreeHistogram` 与 `IndegreeHistogram` 是两个独立切片，摘要中的百分位也不能在没有底层定义时从一个桶数值算出另一个绝对值。先查命名与单位，再解释统计。

<figure class="wiki-viz" data-viz="vald-graphstat-field-layout" data-kind="struct-layout" data-title="GraphStatistics：摘要标量，加三个来源不同的可变分布"></figure>

中位数是分布的中心位置，众数是出现次数最多的度值；两者不是同一个“最常见”概念。`C1Indegree` 之类的名字含百分位，不能把其报价理解为计数，也不能一概加百分号。字段表示度或链路相关的量，并不意味着每个字段都仅由节点的某一行计算。变动的原因是底层遍历整张图，而不是这里独自计算所有统计量，因此不能把封装代码看作一套新定义的图异常检测算法。

## 怎么实现的

### 加锁计算，对无效结果不强行拷字段

`getGraphStatistics` 先在 singleflight 的执行函数里拿 `n.smu.Lock()`，然后进入 `safety.RecoverFunc`。借用错误容器后，`n.mu.RLock()` 覆盖 `C.ngt_get_graph_statistics` 的调用与返回；释放 `mu` 后，先由 `newGoError` 判断错误。`smu` 保护建索引、保存等改变整套索引生命周期的操作，`mu` 的读锁防止这次遍历与写者同时改变图。`TestNGT_GraphStatisticsWaitsForWriter` 持写锁时观察统计是否等待，拿锁后才得到错误或返回；它验证的是等待与完成，不是对本函数测出了具体图统计结果。

注释指出 NULL 索引或异常路径下，C 错误未必把统计结构初始化完整。因此先通过 Go error 判断，出错时不能读取也不能释放那个不确定的 C 结构；`newGoError` 已承担错误壳的归还。对正常成功路径，注释说明即使 `valid` 假也可能已分配数组，这时要调用 `ngt_free_graph_statistics`。实现把释放放在后续 `defer` 中，然后若 `!cstats.valid` 直接 `return nil`。外层回复 nil 且未报错，调用者不能用“valid 值出现了”替它制造一个全零统计表。

这条控制顺序也提醒我们：统计返回空并不一定等于 CAPI 失败，也不一定等于图已经关闭。关闭后由 CAPI 提供的错误或自测观察另看实际分支，不能从上面的 nil 推导为对失效索引的健康结论。

### 把 C 的统计结果复制成 Go 结果

Go 在 checks 后执行 `stats = fromCGraphStatistics(&cstats)`。函数内部按对应字段编号赋值：`valid`、中位数、最大、最小、众数、稀疏节点计数、三个粗略 repository 计数、方差与均值、百分位等一一写入 Go 结构。种类不一就使用不同转换类型；这并不是按 JSON 字符串反序列化，也不是整块 C 内存共享给 Go。`nil` 传入则返回 nil。

随后对三个数组用各自的 `indegreeCountSize`、`outdegreeHistogramSize`、`indegreeHistogramSize` 分配 Go 切片，依次循环转换。数组转换用的 `unsafe.Pointer` 是封装的取址方式，并不是把所有权交到上层；原指针随 C 统计释放。底部 `defer` 在统计复制结束时调用 `C.ngt_free_graph_statistics(&cstats)`。这块释放不只是标量字段的回收，也包括 C 统计池里的动态数组，不能用“Go 已复制了切片就免除清理”来避免。

### 一次互斥如何穿过统计和索引

看 `TestNGT_GraphStatisticsWaitsForWriter` 与 `TestNGT_CloseWaitsForInFlightReader` 可区分两种等锁：写者持 `mu` 时，统计不能穿越到 `mu.RLock()`；读者正在查时，`Close` 的锁排空必须先等读权释放。统计在锁里用 CAPI 走一遍图，`mu` 释放只是 Go 索引锁结束，不等于 Go 已经完成转换，也不代表能马上取消正在执行的那一次 C 调用。虽然错误诊断在锁释放之后才读，已读结果不会因为这一两步顺序误当并发写入产生的结果。

一个比“切多个 goroutine”更清楚的代价顺序是：每个独立的统计任务需要 `smu` 排他窗口，之后取得 `mu` 回读整图；`singleflight` 把键相同的任务合并到一个任务。所以正在计算的多个请求不会因排队各自重算。单个读邻居的普通查询也要读锁，一个长时间遍历的统计任务会与写操作争用索引锁，这不是只发生在监控页面的免费读。

### agent 用开关与缓存承载观测

`CreateIndex` 的结尾会在无 `skipped` 的正常完成分支调用 `loadStatistics(ctx)`；另有一个创建流程分支在 `CreateIndex` 返回后也调用同名函数。`loadStatistics` 看 `n.IsStatisticsEnabled()`：关闭则不产生统计响应。开启后，在新 goroutine 里调 `n.core.GetGraphStatistics(ctx, core.AdditionalStatistics)`，用 channel `done` 把状况送回。

等待不要和观察中的新建遍历混淆：goroutine 负责取一次结果，主逻辑等通知或上下文结束。`statisticsCache.Store` 存的是 `payload.Info_Index_Statistics`，填入批次量、节点量、分位数、均值以及额外的分布数组。`IndexStatistics` 读 `statisticsCache.Load()`，未启用返回 `ErrNGTIndexStatisticsDisabled`，启用但没有缓存则 `ErrNGTIndexStatisticsNotReady`。这些状态是观测可见性，不是搜索是否加载过数据。`Statistics` 名字很像配置，但相关结果是建索引后实际查询并缓存，不等同把配置写在响应里。

历史缓存读取与其后新索引完成并不是一个原子快照协议。一次查询公布的缓存对象由其存入时构造，不能由上层一个 RPC 返回就推断它永远对应此刻图；要确认时效，需要核对触发建索引和刷新的流程。本页也不把 `singleflight` 的合并外延到很晚才到达的读缓存调用：那个调用不一定再触达内核。

### 网关合并：有效条目的合成而非再算出一张图

agent 的 `IndexStatistics` 和 `IndexStatisticsDetail` 将服务缓存的统计返回给网关。网关的 `mergeInfoIndexStatistics` 遍历收到的 `map[string]*payload.Info_Index_Statistics`，只接纳 `Valid` 为真的条目；先以显式的 `first` 识别首个有效样本，而不是拿零作哨兵，因为最小度数零本来就是合法值。全部无效时返回空结构，不把一个空的合并结果直接标成有效。

多个有效实例之间，节点、边、删除对象、无连接节点，以及两套大小字段用求和表达；总最大度数取最大值，总最小度数取最小值。中位数很难从单台机器的中位数申报整体真实中位数，所以这里把各台的中位数组成列表，对列表再求中位数：这是对独立索引统计的合成，而非重新遍历融合后的邻居图。别把这一结果解读为所有节点混合后的精确总体中位数。

三个数组和若干均值也不是逐字段朴素合并。空的一台 `IndegreeCount`：最终按最长输入分配；在每个桶位只平均有该位数据的实例，缺位的短数组跳过。两个直方图对有效项按桶求和。百分之几低度、均值、方差也将有效项相加后按有效数求均数，众数取其均值，**这里不是重新做众数估计**。零个有效条目就提前返回，避免除以零。API 保留多个字段，却不能保证按正态混合分布应做的全部加权。

<figure class="wiki-viz" data-viz="vald-graphstat-merge-matrix" data-kind="matrix-grid" data-title="度数与节点规模：在一台图上怎么看，在多台汇总里怎么得"></figure>

这套网关合成也不等于能自动得到全集群真实的独立度分布。一个索引中入度描述指向该节点的边，出度描述从该节点出发的边；节点数和边数还须看到无效项、删除和索引映射。不同 agent 的副本可以复制相同对象，所以简单相加也不是去重后的文档总量。这些可审计的差别决定每列能不能拿来做比较或告警。

### 从一次 Upward Return 到后续统计调用的留痕

`group.Do` 在任务收尾时从登记表删除该键，接着唤醒等待者。某个等待方按自己的上下文退出，不会撤销其他调用方执行的任务；任务回调收到的 context 参数也未用于驱动 C 调用，底层统计调用没有可中断的 context 入参。所以取消 Go 等待，不能称作已中断 C 对图的遍历。

释放逻辑上也要保持一种边界：`newGoError` 会清文字并归还错误对象，成功取得 C 统计对象后通过另一个独立入口清理；毁灭统计数组不是还错误容器，不能用同一个 `defer` 逻辑混为一谈。而且成功自上而下返回给等待者后，没有额外的写操作修改这份 Go 摘要。对同一份共享结果只读可被多个返回接收，缓存与网关仍构造下一层的响应或汇总。

### 怎样读一次异常和一次历史端口变更

两层门并非同一关。底层 API 的默认 `NormalStatistics` 不等于 agent 默认调用的是 native 模式。服务开关由 `WithEnableStatistics` 默认关闭，可由配置 `EnableStatistics` 开启；上层拿到调用里的统计不一定实时。若以某 agent 的 `IndexStatistics` 返回 nil 推断没有对象，会忽略可能未启用、未准备好或仅在索引创建后才刷新。入口先识别错误再读分布，业务端不要拿错数字继续算统计。

`Valid` 要先筛，再看是否排除了全部样本。全部无效时网关返回空合并值；仍有有效样本时，用它可比较的摘要和计数。要判断连通程度，可以同时看无入边节点数量和分布低端；要看对象区是否因删除而仍占空间，应看全对象、删除对象与 repository 大小，而不是把模式众数当作逻辑对象总数。异常到底应由什么阈值触发不由源码这里的表示规定。

## 一次操作里数据怎么变

考虑启用统计且服务已有缓存。客户端第一波来三个统计 API 调用，第一波不在图重建中，那么一般直接读同一个 `atomic.Pointer[payload.Info_Index_Statistics]` 指向的缓存对象，不重新计算邻居。假如流量不值得等待一个图遍历，也不会凭空制造新的统计答案：缓存 nil 时会返回未准备好，别把它认为成功空列表。图建完后若有刷新，新的缓存由本次内核结果构造，历史调用仍可能已经用完自己的旧回值。

直接调用 core 时，一个三调用例子更能展示 singleflight：A 先进入内核，B、C 用同一键等待，同一时刻只有 A 的任务穿过索引锁调 CAPI。A 查到 `valid=true`；A 完成复制，C 的统计对象释放，Go 摘要成为这一次共用返回。B、C 拿到同一摘要和各自的 `shared` 观测；B 若先后取消，最多从自己的等待返回，不会单方面清掉 C 的重建任务。第一轮完成后键已删除，稍后到达的 D 可能再读一遍图；它不是持续存在的共享缓存。若 A 报统计未就绪，shared 等待者遇到该特定错误不在重试条件内；若遇到其他可重试错误，重试又有上限，结束会增加一次查询尝试。

| 阶段 | 计算方与被读数据 | 产物与归还 | 调用方看到什么 |
| --- | --- | --- | --- |
| 同键第一波 | 一个任务持索引读权，CAPI 算图 | C 数组复制为 Go 切分；C 集在复制后销毁 | 结果与 shared 标记；只看到这一次量 |
| 上层启用后的常规查询 | 服务读取预先存下的 payload | 已有响应对象仍在自己的缓存 | 无新遍历；可能有历史状态 |
| 模式错误的 direct 调用 | 回调报错而非有效结果 | 错误容器归还；未初始化或不应读的 C 统计不得当结果 | nil 或 error；不能把零值当真 |
| 网关再多副本 | 只计入 valid 样本 | 总数求和、极值取界、均值再平均、分布合桶 | 汇总的观测，不等于全局真实图的单一遍历 |

## 关键取舍

**一次合并换来避免重叠昂贵的遍历，但不提供长期结果缓存。** 同一轮的 concurrent reader 是 singleflight 的典型用户，duration 长的服务会连续请求，新到达者常在下一次重新计算。反过来在底层加个 TTL 会让运维长时间看旧图而不知，并非本段实现。封装的重试与取消只作用于有限场合，一致性依于其内具体错误以及请求生命期。

**保留原数组并复制，换来生命周期清晰但有额外内存成本。** C 对象由 CAPI 一次生成，Go 摘要独立保留后不再抓着 C 统计指针。返回大数组和几十个标量会把一次底层响应的内存留在上层缓存，而功能开关意味着不应默认无痛常开。未实现专门流式统计，不表示可以无界附加任意图周期。

**网关把一列列数值汇总成一份，不等于对跨机器全图做了一次统计。** 可相加的总数求和；中位数与均值可以按样本记录加工；百分位、众数的算法只在统计字段层面应用，可能不等全局顺序统计量。若运维要求严格真实总量与频数，应从这些字段抵达到网关的具体位置读回，不要把结果命名当精确性的根据。

## 边界与常见误解

1. **“图统计只是属性接口的别名”。** `GetProperty` 是读取已建立索引的属性，例如维度、线程池大小、边设置；统计则是 C 对图遍历所得的结构。属性不随一些阈值切换自行演变成健康度。不要从配置里看到某个最大邻边数，就宣称观察到了实际入出度的分布。
2. **“并发只算一次，因此值可以永远缓存”。** singleflight 仅覆盖同键执行时不重叠的部分。完成后登记删除，下个请求可能再算。`group` 键又不合入 `NormalStatistics`、`AdditionalStatistics`，不能据此称两个模式相互缓存隔离。
3. **“入度、出度，是两个一样要相加的邻居数”。** 一台索引里方向相反，各有自己的极值、众数、中位数及桶；汇总取极值或把数组合桶时也不能改为直接相加中位数。最小或众数可以是真实零值，必须由 `Valid` 和已出现样本识别，而不是用零作缺省标记。
4. **“agent 返回的就是此刻图，如果没有数据就是空图”。** 分别是开关禁用、缓存未就绪、无有效统计或错误，含义不同。C 在无效图上仍可能已经分配统计数组，因此要先读 C 错误、在适当成功路径清理 C 结构，再由 Valid 控制生成摘要。代码并不在先生成一个假的正常表来替代 nil。
5. **“统计绕开写锁；只要等不到就还在跑”。** 它需要同步等 `mu`，取消的 Go 等待不能保证中断已经进入 C 的计算。测试只证明允许的锁约束和行为，不意味着同一个 mock 统计能证明统计值永远新鲜。

## 源码落点

- [GraphStatistics 类型及字段](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/ngt.go#L195-L264>)；[统计模式常量](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/ngt.go#L494-L495>)；[创建边尺寸选项](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/option.go#L267-L281>)。
- [fromCGraphStatistics 的标量与切片复制](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/ngt.go#L1449-L1511>)；[GetGraphStatistics、singleflight、锁与释放](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/ngt.go#L1513-L1568>)。
- [agent 启用开关与预取](</D:/opensource-repos/vector/vald/pkg/agent/core/ngt/service/ngt.go#L1697-L1746>)、[读取缓存与两种未就绪](</D:/opensource-repos/vector/vald/pkg/agent/core/ngt/service/ngt.go#L2335-L2348>)、[agent RPC](</D:/opensource-repos/vector/vald/pkg/agent/core/ngt/handler/grpc/index.go#L190-L216>)。
- [网关 IndexStatistics 的入口](</D:/opensource-repos/vector/vald/pkg/gateway/lb/handler/grpc/index.go#L231-L243>)、[mergeInfoIndexStatistics：有效项、数组、均值和极值](</D:/opensource-repos/vector/vald/pkg/gateway/lb/handler/grpc/index.go#L293-L425>)；[singleflight 的 Do 与 doCall](</D:/opensource-repos/vector/vald/internal/sync/singleflight/singleflight.go#L111-L242>)。
- [统计等写锁测试](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/ngt_test.go#L5177-L5205>)、[Close 等读锁测试](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/ngt_test.go#L5149-L5174>)。

## 参考

- [vdaas/vald 代码源](<https://github.com/vdaas/vald>)：Cgo 统计封装、agent 缓存与网关汇总。
- [NGT CAPI 源码](<https://github.com/yahoojapan/NGT/tree/main/c_api>)：核对 `ngt_get_graph_statistics` 及相关数组、池的底层定义。
- [Go `sync/atomic` 的 Pointer](<https://pkg.go.dev/sync/atomic#Pointer>)：agent 缓存所存指针的原子读写。
- [Go `sync.Pool`](<https://pkg.go.dev/sync#Pool>)：与统计数组和错误对象的所有权区分。

## 与主核 / AI 的关系

主核判断“检索引擎答应过什么参数”与“图现在出现什么结构”往往需要分开。属性回显定义边界，统计图检查实际度数，向量召回率又要靠查询测试验证；三者不能互相代替。AI 应用可把统计作为索引操作后的健康信号，页面应给出是否启用、缓存属于哪一轮等背景；只凭一次偏高百分位推断退化了哪台机器，仍可能受到分片或副本合并方式的影响。缓读为上层提供稳定入口，不能让所有检索自动变成额外的图扫描。
