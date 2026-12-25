---
project: vald
feature: benchmark-recall-ledger-independent
title: "Vald Benchmark Job 的逐查询召回率"
page_type: feature
schema_version: 2
refs:
  - path: pkg/tools/benchmark/job/service/search.go
    symbols: [search, annSearchResult]
  - path: pkg/tools/benchmark/job/service/job.go
    symbols: [meanRecall, calcRecall]
  - path: internal/algorithm/recall/recall.go
    symbols: [Calc]
  - path: pkg/tools/benchmark/job/service/job_recall_test.go
    symbols: [Test_calcRecall, Test_meanRecall, Test_annSearchResult]
  - path: pkg/tools/benchmark/job/service/job_test.go
    symbols: [Test_New_rangeCoversExactlyIndexes]
---

# Vald Benchmark Job 的逐查询召回率

## 先讲个场景

假设 ANN 返回 `[A,X,A,B]`，同一查询的线性参照返回 `[A,B,C,A]`。这一槽应当记多少分？如果 ANN 给出空回答，或者没有留下任何响应，它还能作为零分查询进入平均吗？在启动两个召回阶段之前，如果启用了限速器又恰好没有拿到一次性许可，是否一定会跳过本次服务调用？这三件事分别影响返回对象的保留、可测查询的数量与一次实际发出的请求，必须按各自的执行路径解释。

Vald 的 Benchmark Job 在同一个样本区间上安排 ANN 调用与可选的线性搜索。它把响应存进按区间的位置，再决定哪些同时留有两份响应的槽位进入召回率均值。这里的“有效”首先指这个本地统计是否留下对象；它不等于服务确认了结果的正确性，也不证明报告包含了所有发出的请求或测得延迟。召回计算与远端服务采集是不同层次。

<figure class="wiki-viz" data-viz="vald-f92-rec-search" data-kind="sequence-diagram" data-title="Benchmark 搜索：先完成 ANN 槽位，再开始可选的线性查询与召回汇总"></figure>

## 一句话职责

`job.search` 为每次区间作业构造查询、调用搜索并填入响应槽；`annSearchResult` 决定不存在的 ANN 结果何时转成空对象，`meanRecall` 以双侧非空对象组成有效样本，并将求分委托给 `recall.Calc`。这些函数处理单次 benchmark 运行的记账，不定义搜索服务的事务或全系统召回率。

## 机制是什么

### 区间循环、唯一调用位置与前缀分母

`job.New` 在 SEARCH 分支把配置的超时字符串解析成 `time.Duration`，之后 `search` 转成请求的纳秒数；空搜索配置返回选项错误。`Timeout` 是随请求发送的字段，不是作业组到点后必然自动中断的计时器。区间两端都纳入循环，短于 `Indexes` 时由 `New` 将终点延至 `Start + Indexes - 1`。区间可以大于配置的 sample 数，也可以从零或任意位置开始。

组里限速器在服务调用前等待，`concurrencyLimit` 限制组接纳多少个同时执行任务。等待会改变服务调用开始的时间。`eg.Wait` 第一段用于确定 ANN 组结束，再构建线性阶段的新组；它不等于网络服务在每个世界时钟上都完成了请求。两阶段都可能因任务返回错误而取消组上下文。限速器错误和远端服务错误因此必须放在各自分支中查，不能从一次失败消息反推每次调用的结果。

<figure class="wiki-viz" data-viz="vald-f92-rec-ledger" data-kind="matrix-grid" data-title="每槽回执：成功结果、未找到的 ANN、普通失败与缺失对照如何影响记账"></figure>

## 数据结构长什么样

### 两份响应槽是带位置的结果，不是原始回包日志

`search` 的 ANN 槽为 `sres`，按区间长度分配，每个位置放 `*payload.Search_Response`。迭代位置的槽号用 `iter - Range.Start`，是闭区间里的相对位置，因此只在这一段范围结束前有效。分配数组不产生响应对象；空指针表示未留下结果，空结构体指针表示留下了一个可能没有 ID 的结果。在开启线性阶段之前，ANN 若没开对照，只是执行调用，并不往这个本地槽位里写结果。

`got` 的 ID 要取 ANN 的 `Results`，`truth` 来自线性回包。`annSearchResult` 原本接收返回值与错误，最终写进 ANN 槽。线性阶段则先查 `res != nil` 再写完 `lres[iter-Range.Start]`，不会写入 `Search_Response{}`。`Calc` 中的 `truthIDs` 是只在需要计算时才构建的 `map[T]struct{}`，键是 ID；命中时删除已用 ID，分子和分母都独立于字段 `Distance`。测试侧使用 `calcRecall(linear, search)`，调用公共函数 `Calc(sids, lids, len(lids))`；参数顺序是候选先、参照后，不能照各层名称混换。统计层只从 `Results` 的 ID 字段取值，不读取服务评分或请求对象的超时。服务给什么 Distance 排序不会改写这个集合交集的逻辑；结果尚未按 ID 去重时，也仍先照原序列截取。

`annSearchResult` 的两种实际返回和生成数组的方式，把已经在场的对象与尚未保留的槽位分开。例中 `[A,X,A,B]` 与 `[A,B,C,A]` 各自是下一次求分的输入，不能因为同一个 ID 出现在多次查询或多次响应中，就只算一次总体命中。同一对里两个 A 的重复仅由删除集合中的一个成员限制；不同槽仍由自己的分母、各自给出的 ID 和 reference 组成。响应对象的 `Distance`、`Results` 顺序和给向量选择具体算法的超时字段，都不是这个函数的计分键。对于其他 Go 类型参数，公共函数允许比较的键不限于字串，但该工具实际把 IDs 转成字符串数组。

| 预设的同一查询位置 | ANN 调用实际返回 / 错误 | 最终参与记账的值 |
|---|---|---|
| 搜索成功 | 非 nil 响应，错误为空 | ANN 保留原对象；有线性非 nil 对象时进入均值的候选 |
| ANN 返回空集 | 没有响应，错误为 NotFound | `annSearchResult` 转成一份没有结果的非 nil 对象，不作为未保存字段 |
| 普通失败 | 返回 nil，错误非 NotFound | ANN 槽仍 nil；即使线性有一条成功响应也计 failed |
| ANN 已保存 | 非 nil，同时有错误 | 条件不满足特殊转换，函数仍返回原对象；召回计算只取它的 ID |
| 线性阶段有对象但无 ID | 非 nil 空响应 | 参照前缀为零，得分零；非零有效样本数存在时均值逻辑纳入这一份零分 |
| 任一侧无对象 | 普通失败或未得到保存 | 该槽计入 failed，不能当作召回零与其他均值相加 |

ANN 槽和线性槽一起决定有效样本。度量位于一次给定运行的本地结果中，所以某个槽位即使有可用的参照而没有相应候选，也不能让 `Calc` 为它虚构一个查询结果。相反，只要两侧对象都已经保留，`Calc` 就可以直接对两个 ID 列表工作；并发排队与结束回执不再是这一层重新读取的字段。

## 怎么实现的

### 先让 ANN 调用落槽，再开始单独的线性阶段

<figure class="wiki-viz" data-viz="vald-f92-rec-math" data-kind="step-machine" data-title="Calc 按有效前缀计算集合命中：分母是线性侧有效数量，重复命中只计一次"></figure>

`search` 构造 `Search_Config`，数值字段来自作业配置并转为 gRPC 载荷的对应类型，超时传时长纳秒值。ANN 任务先等 `limiter.Wait(egctx)`。限速器错误若是 `context.Canceled`，函数直接返回 nil；其余限速错误放进 `select`，如果组上下文已经结束则返回它的错误，否则尝试向 `ech` 报出。这个错误分支没有直接终止该作业函数：限速器报错后仍会算出向量下标并调用 `client.Search`。只有组上下文被取消等条件使其早返回，才不会走到调用；不能把“曾报告过限速错误”直接等同为“该次未发起 ANN 请求”。

搜索调用的结果通过局部 `res, err` 交给逻辑。若该处 err 非 nil，组上下文已结束时日志记两条错误并返回 nil；否则普通错误分支只记日志，函数的后续返回仍是 nil。返回是否有意义不由此处日志决定。两个分支中只要作业函数实际走到 `if j.searchConfig.EnableLinearSearch`，ANN 返回的响应和错误就一起交给 `annSearchResult`，其返回值先写 ANN 对应槽；未启用对照时不写召回数组，来完成 Search 阶段也不表示产出了召回报告。组内的问题与动作、每个响应槽是否已经实际保存，是两个不同级别；记录错误已经传出本身并不替另一个数组写出对象。

### 把握行和保留作为两个结果步骤

`annSearchResult` 只处理一种特殊无响应：`res == nil && err != nil`，且 `status.FromError(err)` 成功并给出 `codes.NotFound`。满足时才返回非 nil 空响应；其他错误仍返回 nil。由服务直接返回了空响应时，本函数保留它；服务返回对象与另一个错误并存时，也保留对象。这里只检查实际传入的 `err`；外部包装后 `status.FromError` 无匹配，不自动等同抓到任意错误文本中的“not found”。专用规则旨在把一次空回答变为有效零分，而不是把每个失败或取消都转换为服务空集。

ANN 的 `errgroup.Wait` 成功后，启用线性搜索的代码用 `errgroup.New(ctx)` 另建组，重新设并发限制。每任务按同一个迭代区间调用 `LinearSearch`，使用相同样本位置 `(iter-1) % len(vecs)`。这个下标是原始采样向量位置，不是保存结果的相对槽号；并非每个槽号都对 `vecs[槽号]`。例如两个样本、下标从三开始的四次 ANN 或线性调用，仍按模复用样本，却写入四个不同的响应槽；需要保留原始样本顺序时，不要把它当偏移本身。

线性任务也等待限速器。`context.Canceled` 在该限速分支直接返回 nil；其他限速错误在组已结束时返回上下文错误，否则经 `ech` 报出并继续调用。线性服务错误走另一个分支：组上下文已有结束信号时返回 `errors.Join(err, egctx.Err())`；否则只记录服务错误，之后在 `res != nil` 时继续保留响应，最终返回 nil。两组的错误处理不是同一个模板，尤其不能把 ANN 的控制条件搬到线性搜索。线性组的代理错误和实际服务错误到达时点不同，且是否留下对象由函数执行到的分支决定。

### 同时保留两个结果，才进入比例与均值

`meanRecall` 在双指针数组中逐个遍历 `sres` 的下标：若 `i >= len(lres)` 或 `lres[i] == nil` 或 `sres[i] == nil`，就增加 failed 并跳过；否则把 `calcRecall(lres[i], sres[i])` 加到累加值并增加 measured。唯一的均值返回是 measured 大于零时总和除它。它不会按哪个数组更长去截短本地槽数组，也不会等到线性结果全部存在才计算，而是对有双侧对象的槽取分。两侧指针都非空但 ID 不足的配对仍可计入 measured，此时得到的是某个合法数值零，不是把这槽删掉。没有可测对时也返回零，因此看返回的零分必须连同 measured 与 failed 一并读。

### 参照端点沉到共同前缀，先得单对得分

`calcRecall` 从两条 `Search_Response` 读取 `Results` 的 ID 列表，调用 `recall.Calc(sids, lids, len(lids))`。`Calc` 截取 `effectiveK := min(len(truth), k)`，在 benchmark 中 `k=len(lids)`，所以双方只读共有有效前缀 `min(len(sids), len(lids))`。分母是这个截取后线性真值的条目数，包含重复条目。计算没有读取响应距离；距离高低或 ID 在已保留前缀中的先后都不改写细分计数。`got` 超过共有前缀的命中会被屏蔽，这一上限不代表网络或算法本来只会返回多少项。传入 k 小于参照长度是公共函数另一种参数组合，当前 benchmark 没把我们传给它的 k 设成配置的请求 Num。

例一：ANN 的 ID 为 `[A,X,A,B]`，线性为 `[A,B,C,A]`。前缀长为四，ANN 的 A、B 各命中一次，第二个 A 不重复得分，结果是 `2/4 = 0.5`。例二：ANN 传 `[A,B,C,D]`，线性只给 `[A,B]`，实际比较两项而非四项，ANN 的 C、D 不计入，结果为 `2/2 = 1`。例三：ANN 的 ID 为 `[A,B]`，线性为 `[A,B,C,D,E,F]`，线性仍占分母六项，结果为 `2/6`。单元测试还固定了 `got=[x,y,a,b]`、`truth=[a,b]`、`k=2` 时，更靠后出现的真值 ID 得零分。

### 先给每条可测查询求分，再求均值

`meanRecall(lres, sres)` 检查同一位置的 `lres[i]` 与 `sres[i]`；长度依次比较，错位数组也会按索引读。若 `i >= len(lres)` 或任一侧为 nil，就增加 failed；否则用 `calcRecall(lres[i],sres[i])`，并把结果相加、measured 加一。之后仅当 measured 大于零，才返回总和除以 measured。所有对均无有效结果时返回值零，但 `measured` 同样为零。

例如两条有效查询：第一条线性 `[A,B]`，ANN `[A,X]` 得 0.5；第二条线性与 ANN 都有 `[A,B,C,D]`，得 1。平均是 `(0.5+1)/2=0.75`，不按两侧的八条总真值ID统一求分母。若同样两条中第二条线性未能保存，只剩第一条 0.5 被计分，failed 为 1；两条的有效分数不会为凑齐数量而填零。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="vald-f92-rec-case" data-kind="matrix-grid" data-title="两条结果的槽位变化：对比两侧被保留的数据，或记录为那一侧没结果"></figure>

先看两个真正进入同一份报表的槽位，它们来自两次不同下标但各自连同线性参考一起保存的查询。第一条 ANN 响应保留 `[A,X,A,B]`，线性响应保留 `[A,B,C,A]`：候选的 X 不匹配，A 命中后已被消费，B 匹配一次，记为 0.5，measured 是 1。第二条 ANN 与线性均返回 `[A,B,C,D]`，四个 ID 各计一次，记 1，measured 总数变 2。这两份结果分别占一个均值权重，总和 1.5 除以 2 得到 0.75。第二条的四项不会成为比第一条更高的权重，不能把其他四条响应拼成一个十项集合后套用另外的分母。两组调用写入响应数组时的位置固定，读取时关联同号的 ANN 与线性槽，并不因谁先完成而重新配对。

换到 ANN 真的未返回结果且错误为 NotFound，线性留下 `[A]`：ANN 生成空对象后两侧非空，参照前缀为一个，候选零命中得零，measured 仍增加一。对照若是两边留下的 ID 都为空，参照前缀长度为零，`Calc` 会返回零，仍可由 `meanRecall` 纳入 measured；不要因零分把两个情形混并。反过来，普通 ANN 错误没留下对象，或有线性对象但 ANN nil，则 failed 计一次，两种分数都未进入有效均值。若 ANN 保留原响应、线性没有留下结果，仍跳过这一槽，原对象不因第二阶段缺失被清空。保留对象不等于已获得可测对照，对照缺失也没有把这槽当作数值零。当第一组等待带出错误，`search` 在启动线性阶段前就已经返回，后来的队列来不及补旧行；错误送出或写入日志，也不会把已经留下的原对象改成空响应。若 `EnableLinearSearch` 为假，ANN 阶段从不写 `sres`，实际调用数会多于交付给召回统计的槽数。用这些数字作服务调用统计时，应检查实际回执、上下文和配置，不能仅凭响应列表长度还原。

## 关键取舍

- **把返回对象的在场与最后的召回数值分开。** 单独的 nil 会使缺少对照的查询被排除，空响应对象则是已留下一个可比较的零分结果。服务没有返回空对象时，本作业只对有具体状态的 NotFound 额外处理。此规则把这槽计零，并非将无结果暂不计分；它也让统计与日志、传输异常码的解释不完全等同。这是客户端的口径选择，不能据它重写服务端的错误处理或所有网关对该状态的映射。
- **对每份有效参考使用一份查询权重。** `meanRecall` 先对每条查询计算比例，后排除了失败槽再平均，所以参照长度的变化可改变单条分数，却不会自动把长参照的查询加权。这个口径适合报告基准的 valid/not measured 两项，不宜把它们冒充每秒请求、压缩率或端到端延迟。
- **靠本地收集结束，不等同于收集远端全部事实。** 客户端可以保留非 nil 响应，同时拥有一个未执行或未记入槽的调用；一个空指针也可能是某个完成分支留下的本地状态。组上下文与限速在启动和收尾各自起作用，尤其限速失败不保证服务从未收到请求。若确需比较网络成功率、错误归因或不同 ANN 配置的可比性，应记录实际请求、响应与配置；这里的均值只描述其收到的和留下的对象。

## 边界与常见误解

- **无对象不是零分。** 无对象使配对计 failed；对象存在但没有 ID 则通常仍可测。ANN 的特殊 NotFound 补空也会让一槽变得可测，但这是作业显式处理的规则，不是所有服务的返回约定。
- **召回的分母是参照前缀的条目数。** 这并非两个唯一 ID 集合的 Jaccard 相似度，也不是只除候选返回长度。参照有多余 ID 仍占位置，候选多出的命中在截取后不进入；范围外的其余查询、模型耗时或完整搜索队列不由这一步观察。
- **第一组结束、并发被填满或日志有错误，只代表局部控制信号。** 启动与取得响应分开；即使一次完成回报到达，也不能由它单独推断每条远端回执或资源释放。限速失败后 ANN 仍有执行分支，关闭线性对照时，只在没有报告的含义上更强，不能从没有报告反推未调用 ANN。并发限额限定任务同时执行的数量，不会直接把槽位数或可见命中数量一起设成同一上限。先核对 `measured` 是否大于零，再解释返回的均值；否则一个没有可用响应的集合和一个有效但全部得零分的集合，也都可能显示一样的数值。

## 源码落点

- [服务侧的搜索、槽位与对照调用](/D:/opensource-repos/vector/vald/pkg/tools/benchmark/job/service/search.go#L29-L176)：一组先结束时，可选的新组与两个阶段各自的响应处理。
- [区间构造、并发和运行](/D:/opensource-repos/vector/vald/pkg/tools/benchmark/job/service/job.go#L135-L198)、[一侧有效、失败数及均值](/D:/opensource-repos/vector/vald/pkg/tools/benchmark/job/service/job.go#L353-L397)：区间扩大和短区间设置，以及失败的槽位如何计入。
- [集合命中的召回计算](/D:/opensource-repos/vector/vald/internal/algorithm/recall/recall.go#L22-L73)，核对初值、截取与集合匹配。
- [回执及均值测试](/D:/opensource-repos/vector/vald/pkg/tools/benchmark/job/service/job_recall_test.go#L43-L160)、[区间扩展测试](/D:/opensource-repos/vector/vald/pkg/tools/benchmark/job/service/job_test.go#L104-L133)：用于核对边界例与实现所在的参数次序。

## 参考

- [Vald Benchmark Job 服务的查询实现](https://github.com/vdaas/vald/blob/master/pkg/tools/benchmark/job/service/search.go)。
- [Vald 共享的集合召回率计算](https://github.com/vdaas/vald/blob/master/internal/algorithm/recall/recall.go)。
- [Vald 的 Benchmark Job 配置](https://github.com/vdaas/vald/blob/master/pkg/tools/benchmark/job/service/job.go) 和 [召回率回归测试](https://github.com/vdaas/vald/blob/master/pkg/tools/benchmark/job/service/job_recall_test.go)。

## 与主核 / AI 的关系

检测 RAG 检索阶段时，模型看到的那份上下文可能与基准读到的 ANN 响应不是同一份；检索组有超时、限速和错误之后，并不自动知道模型后来如何作答。若以服务结果连到推理，应保存采样 ID 和实际提供的上下文，把工具目标中的参考结果与生成端质量控制分开。报告中的 measured、failed 与召回均值是客户端对这个基准受限的一组观察，主要适用于约定输入、同一统计口径下比较，不保证模型语义或者多租户查询的真实业务覆盖。未测也可能来自限速或未启用对照，不能一概归为模型答错；只从响应中拿到某些 ID，也不足以证明生成答案或完整检索流程已经正确。
