---
project: vald
feature: ngt-linear-search
title: LinearSearch 的精确对照：复用返回缓冲，不把空库当作零命中
page_type: feature
schema_version: 2
refs:
  - path: internal/core/algorithm/ngt/ngt.go
    symbols: [vald_ngt_search_float, searchInto, searchSlow, toSearchResultsInto, LinearSearch, LinearSearchValidated, LinearSearchValidatedInto]
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [linearSearchWithCore, LinearSearchValidatedInto, LinearSearchByID, getPooledVecForSearch, toSearchResponse, handleCoreSearchErr, searchResPool]
  - path: pkg/agent/core/ngt/handler/grpc/linear_search.go
    symbols: [LinearSearch, LinearSearchByID, MultiLinearSearch]
  - path: pkg/agent/core/ngt/handler/grpc/search.go
    symbols: [handleSearchError, multiSearch]
  - path: pkg/gateway/lb/handler/grpc/aggregation.go
    symbols: [searchSubsetCount]
  - path: internal/core/algorithm/ngt/ngt_test.go
    symbols: [TestNGT_SearchLargeRequestedSizeUsesSearchSlow, TestNGT_SearchValidated_And_LinearSearchValidated]
  - path: pkg/agent/core/ngt/service/ngt_fastpath_test.go
    symbols: [Test_ngt_ValidatedAndPooledSearchByID]
---
# LinearSearch 的精确对照：复用返回缓冲，不把空库当作零命中

## 先讲个场景

线上只有一条答案能解释查询，图搜索却偶尔把它排在较后，甚至没有返回。团队想确认原因，是把真实候选漏在有限的图上，还是同一个距离单位下本来就存在更近的另一条记录。一个实用的对照方法是取同一份查询向量、同一个已建图对象，分别调用普通搜索和 LinearSearch。`LinearSearch` 接受查询向量与所需条数，不回显 epsilon、radius 或搜索边数。但是低延迟并不等于精确，精确也不等于不报错：空库、维度不对、结果条目标识无法还原等情况需要区别。在容量不够时，它还可能先取得一次超容结果再走慢路，延迟也不是仅由数据集规模决定。比较动作必须落在同一批可搜索对象上，不能把刚写入待建队列、尚未图可见的记录误算成线性搜索漏召回。开发者想量化图遗漏而不只是换一句“应该是精确的”，既要识别正确入口，也要区分返回中的空状态、取消与真正有效的候选。这样看到的差别才能归因到候选获取，而不是把接口边界问题混进召回评估。

## 一句话职责

`LinearSearch` 经共同的 `searchInto` 和 C 包装，调用 NGT 的线性搜索入口，最后把对象 ID 与距离变成 vald 可返回的形式；它是独立检索入口，不建辅助索引，也不是检查索引中每次改动是否可见的通用 oracle。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-linear-dispatch-fork" data-kind="flow-chart" data-title="从 Go 核心到同一个 C 包装：linear 标志决定搜索分支"></figure>

### 在 C 包装处分派，不是按名调用两套算法

`vald_ngt_search_float` 接收 `bool linear`。值为真时，它把临时结果容器交给 `ngt_linear_search_index_as_float(index, vec, dim, size, results, err)`；值假时调用普通 `ngt_search_index_as_float`，后者才接 epsilon、radius、edge size。两条分支共用结果容器准备、失败销毁、结果大小读取、写回 ID 和距离的实现。这里是 C 包装在一次调用内按标志发派，不构造第二张索引，也不通过输入向量预先探测神奇参数。

第二条路径把 `linear` 静态设为真，并把 epsilon、radius、edge size 以零传给 Go 的共用调用层；真正 C 线性入口的签名未接这些字段。Go 线性核心入口同样直接走辅助标志分支，不是先执行图搜索再按结果精排。该分支供 Request 与 ByID 等标量入口复用，批量仍调用同一标量函数。

### 标准 RPC 没有 epsilon 给线性搜索调节

agent gRPC 的 `LinearSearch` 先检查维度与向量数值，然后调用 `s.ngt.LinearSearchValidated`，只传查询向量和请求 `Num`。即便客户端携带其他搜索配置，入口里也没有把它们交给 epsilon、radius 或边数的分支。网关 `LinearSearch` 调用这条 RPC；网关的 ByID 版本则可以在查得参考向量后，转交给对应通路。带来对照的是同一份向量及其生存的数据版本，不是给线性搜索调出一个可逐渐缩小的图召回误差。

## 数据结构长什么样

输入是 `[]float32` 查询和所需条数；核心 `size` 在有符号检查附近处理负数，送往 C 时作为参数由声明负责转成无符号大小类型。服务转换请求的 `uint32` 条数给 `int`，线性路径用零填掉 `epsilon`、`radius`、`edgeSize` 这三个槽位，真正转到 C 的线性入口只携带查询、维度、所需数量和结果集合。零是这套内部调用约定，不表示“自动采用默认 epsilon 后从图上搜”。普通与线性共用数值类型的结果列表，而算法所用的输入参数数不同。

| 交给 C 的数值形态 | 在线性路径上的位置 | 应如何解释 |
| --- | --- | --- |
| `vec`、`n.dimension`、`size` | C wrapper 的线性调用 | 查询、存储维度、申请返回条数；不等于返回对象总数 |
| `epsilon`、`radius`、`edge_size` | 传给外层函数的参数，但不交给线性 CAPI | 不会替你调节精确性；该路径不使用图搜索的这些遍历选项 |
| 输出结果容器中的一个元素 | 可写出的对象 ID 和距离 | C 候选结果与 Go 的 `algorithm.SearchResult` 之间要转换；数值并不等同于用户 UUID |
| `out_ids`、`out_dists` 两个栈数组 | 默认最多 64 个槽位的快路 | 只是缓冲；超过上限或 C 报告更大总数时进入容器慢路 |
| `Search_Response.Results` | 服务层制造的距离对象切片 | 过滤不能转为 UUID、明显坏标记或 NaN 距离后返回；条数不保证等于请求 `Num` |
| `RequestId` | gRPC 成功响应填充 | 用于随访而加在回包上，不是距离、ID 或算法参数 |

`algorithm.SearchResult` 中还有 `Error` 字段。快路由包装返回的唯一坏索引赋 Go 错误，慢路在逐条 `ngt_get_result` 时，若条目 ID 和距离都为零就把对应项记为错误；普通有效数据输出与特别失败标记不应混为一谈。服务 `toSearchResponse` 转给外部时，会跳过带错误的 ID 零项、NaN 距离和无逆映射的条目。转换是如实筛选可见条目，不替它从图外补候选。例如服务端配置对象为整数类型时，结果 ID 到 UUID 的逆映射存在另一个表单，必须看实际服务采用的类型；不能照抄 float32 快路的调用假设。

服务返回内部先把结果放进一个连续的 `Object_Distance` 数组，再以指针切片承载可见的 UUID 与距离。这样做复用一段内存存各条目，每一条仍可被上层读取。这个连续数组不是 C 的预留令牌接口，也不是快路 64 个槽位那种本身就为栈准备的布局。两处容量预算服务目的不同，都要与实际可返回的对象和过滤规则区分。

## 怎么实现的

### 校验在前，状态门在后

核心 `LinearSearch` 函数先检查查询长度和内嵌 NaN 或 Inf，之后才转入 `searchInto`。`LinearSearchValidated` 不再重复数值扫描，但 `LinearSearchValidatedInto` 仍校验维度。服务 `linearSearchWithCore` 先检查 `IsFlushing` 与 `IsIndexing`，通过以后按参数是否已校验选择缓冲快路或普通返回切片路径。gRPC 核对原始请求就调用 Validated，故“Validated”表示对调用约定信任，不表示真实核心已经忽略构建中或刷新中的索引。Vector 输入被拒绝的时机可以发生在这个服务门之前，是入口分工。能进状态门并不等于该入口在等待所有后台工作结束；它直接拒绝自己的已观测状态，避免把正在重新组织的图当成稳定读集。

快路实现是可选的 `coreFastPath`，若 `n.core` 满足对应能力，服务池借出一段结果切片；不支持这组 Into 方法的实现仍可走普通线性接口。服务不把精确搜索做成一张单独的表，也没有为它启动一条后台索引。ByID 复用 `getPooledVecForSearch`：优先取同 UUID 最新的队列向量，其次查已建映射，并尽量直接读入向量缓冲；之后调用线性搜索，最后归还合适的临时缓冲。这只说明它与图查询共用一套参考向量查找，不把该向量声明为未提交时就已经作为图节点可搜。

### 快路不是把 C 结果装出两份

快路先比较 `size > stackSearchResultCap`，整数 64 是预判阈值。小请求先备好最多 64 个条目对应的 ID 与距离槽，通过 `vald_ngt_search_float` 在 `n.mu.RLock` 下取结果。C 回包大小完全在容量内，Go 才按两列数组打包成 `[]algorithm.SearchResult`；若 `rsize > 64`，C 已经算出当前总数并写入快路数组，Go 不再使用这批不完整的结果，改走 `searchSlow` 再调一次线性或图搜索并读出每个明细。它并非在快路里再申请 100 个槽位，也不能说 C 自动把要 100 条改成只给 64；更不能保证每次超量都靠一次转换完成。

<figure class="wiki-viz" data-viz="vald-linear-empty-size-matrix" data-kind="matrix-grid" data-title="size 的观察矩阵：快路的容量边界与空库诊断分开"></figure>

C 包装在结果为空时还询问 `ngt_get_number_of_objects` 并带回 `out_nobj`。成功返回空结果不是立刻构造出零个候选的成功响应：如果没有对象，`searchInto` 返回 `ErrSearchResultEmptyButNoDataStored`；有对象却没有可用结果，则返回 `ErrEmptySearchResult`。慢路读无对象的结果时会走 `toSearchResultsInto`，其中不依赖当前进程的 `cnt`（重启恢复后可能为零），而是读取当前索引对象数后作同样分类。测试 `TestNGT_SearchLargeRequestedSizeUsesSearchSlow` 在没有对象时传入 1<<20 条，检查两路都报无数据存储；插入两条建图后再请求，两种都只返回两条。它与“只要请求条数小于库大小”无关：空和短结果是各自状态，而不是靠把 size 压到神奇值绕过。

### 更大返回量的缓冲与回收

`searchSlow` 用 `ngt_create_empty_results` 生成 C 结果容器，再在辅助调用后检查线性标志。C 包装会在成功时销毁临时容器，核心慢路也使用空容器释放路径；Go 成功输出的切片才会保留。其大小由实际返回决定，可以借 `dst` 容量，容量不足就分配；只有当从 C 抄出的 `rsize` 非零时才检查 `ctx.Err()`。所以上下文已取消不保证底层绝未被触发，也不保证每个错误会排在取消之前。快路抓取错误信息、判断空收集等发生在转换前后，但这些顺序不应被当成对两个不同搜索结果的语义解释。

服务 `coreFastPath.LinearSearchValidatedInto` 的缓冲可归还到 `searchResPool`；`putSearchResBuf` 对超过 1024 容量的结果不缓存。`Test_ngt_ValidatedAndPooledSearchByID` 同时校验普通和验证入口的返回稳定性、ByID 错误与池化向量缓冲；另有测试将分配计数作为约束。这些测试的实际重点包括向量读取路径、缓冲复用与错误归因，不能据此将任意并发、过滤或维度下的表现视为可复用的保证。固定样本的一致性测试比“两边都没有返回错误”更有力，但也不是部署质量的统计估计。

### 输出由服务组装，空集在门口的约定不同

输出含有请求标识、真实可映射的分值与 UUID。比较时还必须确认两边的应答和错误口径，例如空索引在服务层可能变为没有应答的成功路径而非零条列表。若要拿它与线性基线对照，应该先确认两边都面对已建图的数据集合，再决定无应答时怎么统计，不要补造一条近邻当成精确答案。对错误原因不清楚的查询，先保留观察到的状态才能反驳“精度不好”的单一猜测。有成功应答也不表示每一个空结果都是精确算出的零条，过滤、错误标记和可用对象的门槛分别参与这个判断。

`toSearchResponse` 在服务层对结果逐个投影，ID 逆映射查得就填 UUID，距离保留；没有逆映射只警告并跳过。异常阶段查不到逆映射也可能发生，因此返回条数要回看有效项，不能默认“请求多少得到多少”。返回过滤是进入回包前的严格筛选，不能在结果之外暗中补上一条。服务入口遇到 `IsIndexing` 时会携带相关出错信号供映射；`handleCoreSearchErr` 把原本空结果但 KVS 计数为空的情形折为成功空答复。若已经由 gRPC 把维度与非有限值检查放在前面，这层不是替代前置检查。单独调用较低层的普通返回接口仍做数值检查，因此希望预检用法正确时，要检查所调入口与返回值约定，而不是看到函数名有 Validated 就省去查询向量本身的验证。

### 取消与错误错位不会被重试掩盖

细节路径读每个 C 结果，若遇到 ID 和距离都为零，将这一条目配以读取错误缓冲的结果；成功条目正常传递。错位并不把一个条目变成整批失败，上层可能因要返回零条目而给出空结果错误。`handleSearchError` 把线性 RPC 和普通 RPC 一起交给相同分类：建图与刷新可以是 Aborted，stored vector 的非法值是 FailedPrecondition，直接请求向量含非法值则 InvalidArgument，解析不到结果可为 NotFound。不过空库的专用底层错误在处理函数中返回空响应，需要结合 ByID 与直接查询区分，避免把“没有东西可供检索”误诊成图漏召回。该函数没有因方法名是 Linear 而跳过这些检查。

### 结果精度对照的基准

核心测试用 L2、数据对象为 float 与受控的小维样本，验证普通 Validated 与普通接口、线性 Validated 与普通接口的对应输出；大结果数测试验证空库和两条有效结果的路径。仓库的筛选性基准构造多组查询，在 `LinearSearch` 与 `LinearSearchValidated` 下跑，不给出本页不同 epsilon 的 Top-k 召回。要合理量化图索引的召回损失，需要固定同一数据集版本、查询向量、距离类型、候选过滤与目标 k，对图枚举结果和精确结果作集合比较。测试使用相同数据版本很重要：服务写入可能尚在队列里，新写入对象不会在这张既有图上自动出现，拿它们充当图漏掉的成员会把数据可见性误计成近似误差。一个可复核的流程是先对可见对象集合做记录，再使用相同的向量和 k 取得两个结果集，报告交集、漏掉识别的成员以及如果可定时的查询延迟。不能只比较两个结果的首项，也不能把未满 k 条直接认作节省了工作量。

<figure class="wiki-viz" data-viz="vald-linear-epsilon-tradeoff" data-kind="curve-plot" data-title="epsilon 对照的示意曲线：准确性需由实际积分计算，不能代替实测"></figure>

上图仅用形状说明参数方向。普通搜索的 epsilon、radius 以及边数可以改变候选取样；来源约束的是同一 C 包装的 `linear` 标志决定 C 调用，不能据此推出某个 epsilon 数值必然达到特定召回或耗时。该仓库内没有随本文给出的数据、实时耗时或召回目标，图中没有“更准确但更便宜”的未验证承诺。

## 一次操作里数据怎么变

客户端递来 query 和 Num；gRPC 先检验维度及数值，服务检查刷新期或构图期状态后，正常时借临时结果缓冲，按查询和 size 调用 C 包装。C 使用线性入口，将候选直接写入结果容器；栈缓冲能容纳时，核心把 ID、距离组成 Go 结果并释放 C 表。服务归还结果池，换算成 UUID 与距离，过滤空项，gRPC 在成功响应填 RequestId。图本身没被修改，不因精确查看新建图边，也不需要把查询副本变成索引写入。中途失败时，错误走线性接口共用的分类入口；已构建的临时对象在能够归还或释放的阶段分别处理，不能因为请求最终失败就把上游返回成功列表的中间事实当作持久写入。

如果 size 大，先进入慢路，同一个线性 C 查询可能再发生一次；读出原结果到 Go 后再释放 C 表。这里没有强制跨所有阶段的原子快照声明。有写者并发或建图门状态变化时，具体执行状态由各入口的锁与检查决定；不要凭某一次结果数量不齐断言图漏了或者精确搜索不准确。对返回请求条数大于存储对象数时，能拿到的有 ID、可逆映射且非 NaN 的条目至多对应于当时的可用候选。测试证明两种搜索在两对象数据上大 size 均返回两条，它不是对任何并发场景精确返回数的保证。请求若在读完 C 结果后被取消，核心检查到取消可能返回错误；这发生在 C 实际执行之后，取消不能视为成功空集，也不能保证底层调用被及时中断。精确检索的结果到服务层还会受缓存和并发计划的池化复用影响，但正常返回的条目是本次转换出的结果，不是为了凑满配额从其他请求借来补足。

## 关键取舍

精确模式用不依赖图近邻搜索的候选获取换可验证的基准，但仍沿 Cgo 和数据复制、UUID 换算、池复用等路径。快路为 64 以内的结果数节省临时配置开销，规模较大时重复检索的代价不能省略。服务复用返回缓冲节省的是 Go 包装临时对象成本，返还数据容量有限制；这与 C 表内存是否直接释放是两件事。

把读取到的对象存在、可构建、可搜索分开看，使空库不会与召回为零混淆。作为产品指标，0/1、版本或特定距离不提供全局误差证书。用图搜索与线性搜索做对照时应先规定基线和怎样处理无返回项，而不是把恰好更接近查询向量的 ID 当作普遍正确性证明。在多副本上比较时还要先固定目标、数据可见性和服务返回筛选，避免外层的 Top-k 选择把对错算进单机 NGT 调用。

## 边界与常见误解

- LinearSearch 使用专门的线性 C 入口，不是普通 Search 加一个 epsilon 取值就叫 Linear。标准 RPC 不给这条路径传 epsilon/edge size；服务内部填零只占参数位置，未被线性 CAPI 接收。
- 该路径没有单次执行的绝对完整数据版本保证，也不自动汇入 agent 未提交队列；若对象尚未建图，对其做线性对照的真实问题先是数据是否在同一次可见集合里。
- “库空返回空”可描述服务层的响应约定，但核心与 gRPC 边界还有错误信号。空库核心会返回专用错误、服务折成无负载成功，而既有对象却筛成零条会报空结果错误；不能直接按所有边界都 nil 来写调用程序。
- 请求超过 64 条或 C 返回超过 64 条都可能触发慢路另一次搜索；64 不是对调用者承诺的截断长度。它也不是对本页 size 矩阵的运行时配置。
- 图搜索与线性搜索的候选结果同受距离驱动，但在多副本或不同索引中的数据宿主上，kNN 并列距离、应用筛选与转换排序会引入更多选择规则。距离数值和候选集须按同一规则解释。
- CAPI 负责其线性执行，vald 这层负责把结果安全读回。本文没有 C++ 算法内部实验；“精确”应理解为对照取候选的标称模式，而不是仓库测试把任意数据、任意溢出值与所有过滤条件下召回率都证明为恒等。

## 源码落点

| 路径与符号 | 本页对应动作 |
| --- | --- |
| `internal/core/algorithm/ngt/ngt.go`：`vald_ngt_search_float` | C 侧根据 bool 选择线性或图入口；结果大小、错误和销毁延迟返回路径 |
| `internal/core/algorithm/ngt/ngt.go`：`searchInto`、`searchSlow`、`toSearchResultsInto` | 快路结果栈、慢路容器、空结果对象数区分及 Go 转换 |
| `internal/core/algorithm/ngt/ngt.go`：`LinearSearch`、`LinearSearchValidatedInto` | 普通/验证输入与填零参数，调用共用内核而非新索引 |
| `pkg/agent/core/ngt/service/ngt.go`：`linearSearchWithCore`、`LinearSearchByID`、`toSearchResponse` | 服务状态、池化缓冲与结果向 UUID 映射 |
| `pkg/agent/core/ngt/handler/grpc/linear_search.go`：`LinearSearch`、`MultiLinearSearch` | RPC 参数与共享批量框架；错误路径的映射入口 |
| `pkg/agent/core/ngt/handler/grpc/search.go`：`handleSearchError`、`multiSearch` | 线性搜索共用错误分类、批量有界执行及错误聚合 |

## 参考

- [核心检索实现](https://github.com/vdaas/vald/blob/master/internal/core/algorithm/ngt/ngt.go)：C 包装、`searchInto` 与慢路分派。
- [服务线性检索](https://github.com/vdaas/vald/blob/master/pkg/agent/core/ngt/service/ngt.go)：`linearSearchWithCore` 与 `toSearchResponse`。
- [gRPC 线性检索入口](https://github.com/vdaas/vald/blob/master/pkg/agent/core/ngt/handler/grpc/linear_search.go)：具体请求字段、ByID 与批量入口。
- [核心搜索测试](https://github.com/vdaas/vald/blob/master/internal/core/algorithm/ngt/ngt_test.go)：`TestNGT_SearchLargeRequestedSizeUsesSearchSlow`；同文件验证普通接口与 Validated 变体，不代替真实数据集基准。
- [网关子集选择](https://github.com/vdaas/vald/blob/master/pkg/gateway/lb/handler/grpc/aggregation.go)：`searchSubsetCount` 对 Linear RPC 的适用条件。

## 与主核 / AI 的关系

对 RAG 或其他向量召回应用，线性查询可以作为评估小数据集召回误差的参照，也可以按明确预算用于较低规模索引的对照查询。它不自动生成答案；检索得分即使和精确基线不同，也不能由此断定模型输出的真伪。实际工程常用受控样本测量：先让图与无队列的记录集合对应，再用相同距离函数对同一批查询结果比较。召回差值要配合尾延迟、CPU 和规模看，因为每次忠实对照都需消耗检索预算。若要做在线回复，应把“此结果来自近似图”与“此结果来自精确对照”标清，不把后者误用到规模无限增长的免费承诺上。Agent 应用有证据展示要求时，还可以保留查询时间、实测 RPC 返回和被跳过的候选原因，减少把不同副本或未建图数据混为同一个误差统计。
