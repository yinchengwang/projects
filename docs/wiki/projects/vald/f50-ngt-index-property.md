---
project: vald
feature: ngt-index-property
title: IndexProperty 的读取路径：读已建图，不读配置文件
page_type: feature
schema_version: 2
refs:
  - path: internal/core/algorithm/ngt/ngt.go
    symbols: [GetProperty, Property, ngt_get_property_info, errIndexClosed, open]
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [IndexProperty, initNGT, load, IsFlushing]
  - path: pkg/agent/core/ngt/service/option.go
    symbols: [WithDefaultEpsilon]
  - path: pkg/agent/core/ngt/handler/grpc/index.go
    symbols: [IndexProperty]
  - path: pkg/gateway/lb/handler/grpc/index.go
    symbols: [IndexProperty]
  - path: internal/config/ngt.go
    symbols: [NGT]
  - path: internal/core/algorithm/ngt/option.go
    symbols: [WithCreationEdgeSize, WithSearchEdgeSize, WithEpsilonForCreation]
---
# IndexProperty 的读取路径：读已建图，不读配置文件

## 先讲个场景

同一个 agent 的配置里写着搜索边数，但实际查询的结果却出乎预料。运维准备查一次索引属性，把进程理解的建图参数和磁盘里保存的图对照起来。此时最危险的不是返回报错，而是程序把未命中、尚未加载或已经关闭的状态填成一组看起来完全合理的数字。那会让人拿着默认值去解释图，把证据误当作配置。预期会热改配置的运维，甚至可能还没发查询，就先假设程序已经重新加载了文件；排障若建立在这个前提上，会把本来无关的边数或距离解释错。网络里的客户端也可能看到多个副本混在一起，误以为整批机器都采用了同一个建图参数，没有检查回包里具体的目标。读取链把这几层边界暴露出来：服务先检查是否正在换盘刷新，再向当前 NGT 实例读已加载图的属性；它保留一份真实的 C 属性视图，但也明确留下两处无法读取的字符串。另一些配置项根本不经过图属性，必须分开追踪。

## 一句话职责

`IndexProperty` 把当前已加载 NGT 图的 `Property` 转成返回给 RPC 的 `Info_Index_Property`，并按 agent 名称归集；它不负责重载配置、修改图参数或检查每条配置是否已应用。

## 机制是什么

### 图属性不是整个进程的配置

agent 的 `initNGT` 交出一组 `core.Option`，由它们修改候选 C 属性并构建或打开底层实例。`GetProperty` 读取的是构造后的 `n.index`，并非返回 `config.NGT` 这个设置对象的序列化结果。因而，C 常量、默认选项、加载入口与请求时覆盖值必须逐个追踪。比如 RPC 中 `LinearSearch` 不传 epsilon，而默认搜索可以带请求级 epsilon；这两个数字都不应被认作图构建参数。

### 可读字段与不可读字段一起交付

NGT 层用 CAPI 取得属性；成功时才构造 Go `Property`，失败时返回错误，没有为缺失字段制造一组默认值。已确认的一处明确的例外是 `AccuracyTable` 与 `SearchType`：注释记录它们指向 NGT 临时对象的悬空字符串，所以 Go 侧故意不读，落回空值。服务转发时仍给这两个字段赋空字符串。因此，这里的空并不等同于“这张图不采用准确率表”，也不能补出 NGT 默认字符串的值。

### 查看不会刷新图，也不具有保存操作

本路径没有写属性再应用的操作，也没有持久化回执。它读取的是底层现存对象在那个时刻的字段。普通增量入图、重建、重开文件等行为是否改变某属性，要查各自的 C 实现；单凭 Go 的 `GetProperty` 不能得出“所有设置都热更新”或“只能重启生效”。

## 数据结构长什么样

`internal/core/algorithm/ngt` 的 `Property` 是一份内存快照，不是指向 C 结构的视图。数值字段已经转换——`Dimension` 与各种容量和边数字段是 `int32`，`EpsilonForCreation` 是 `float32`，`InsertionRadiusCoefficient` 是 `float64`；对象类型、距离类型等通过各自类型的 `String()` 变为 RPC 字符串。另有 `BuildTimeLimit` 等字段转给两个包装结构，并不意味着它们可在 Go 层调参。

构建 `Property` 时，C 的若干字段已经保存着 NGT 实例里的值。Go 转换不重新计算图距离，也不从维度推一个建议的边数，更不会拿查询默认值覆盖取回的建图属性。读字段时，先追溯对应选项把它放进了候选属性还是 Go 默认值；对于没有看到选项映射的字段，再把它当作底层当前值，而不是自己补一个输入来源。字段类型与单位以 CAPI 声明为准，未查到 C 声明时，不借用另一版本的数值单位。

| 关注点 | 源码字段例 | 归属与读法 |
| --- | --- | --- |
| 向量与距离 | `Dimension`、`ObjectType`、`DistanceType` | 底层属性转换；对象类型也用来选择 NGT 插入/读取的 C 调用 |
| 建图与查询 | `EdgeSizeForCreation`、`EdgeSizeForSearch`、`EdgeSizeLimitForCreation` | `WithCreationEdgeSize`、`WithSearchEdgeSize` 设置部分候选值；另一些值来自 C 属性或常量，不能都视为 vald 的同名配置 |
| 建图 epsilon 与默认航线 | `EpsilonForCreation`、`NOfNeighborsForInsertionOrder`、`EpsilonForInsertionOrder` | 前一项有核心 option；服务 `WithDefaultEpsilon` 只改 `n.epsilon`，不等于设置这一字段 |
| 属性外存储参数 | `ThreadPoolSize`、`Algorithm`、`DatabaseType`、`SeedType` | 没有看到 vald 的专门设置路径；返回的是 core 实际对象里的值，应读其含义，不将搜索并发或 goroutine 数当线程池大小 |
| 底层资源字段 | `GraphSharedMemorySize`、`TreeSharedMemorySize`、`ObjectSharedMemorySize` | 属于属性，但对内存中的 Go/agent 生命周期有不同的意义，不能把它们全解释为 vald 主机配额 |
| 明确未读取 | `AccuracyTable`、`SearchType` | Go `GetProperty` 留下空字符串；有安全原因，不是拿不到属性就改填默认值 |

服务层先产出 `payload.Info_Index_Property`，所有本页关心的属性是在同一个返回值里；agent gRPC 改成 `Info_Index_PropertyDetail.Details`，键为 `s.name`。网关则接收多个 agent 的回包，把键组合成 `target + "-" + key`，每个值仍属于一个实例。它不是跨机器求平均或保留一份汇总属性；多个响应的空值也不会被后到的值覆盖。因此若用网关查看某台机器，请按目标标识取对应行，不能看任意一条就代表全集群。

协议与内存布局的职责也不同。核心结构里是独立的 Go 字段，切片和指针不是这张表的成员，所以复制后不持有 C 图的引用；协议包装组装新值，保留原数字和已转出的字符串。枚举的语义有帮助但不可替代数值证据：距离类型是什么，图里怎样生长，确认边和种子字段的实际数字后才能解释。当两台机器的响应都展示同类字段，先比较目标标识以及该字段的值，再说它们是不是同一个类型。进程之外拿到的 RPC 对象不提供改变 `n.index` 的方法；若要变更运行设置，不能给返回的 map 写一个新字段就认为生效。

## 怎么实现的

<figure class="wiki-viz" data-viz="vald-property-source-matrix" data-kind="matrix-grid" data-title="索引属性逐项追踪：配置候选值、C 值和回包字段"></figure>

### 从服务选项到候选属性

`internal/core/algorithm/ngt` 的默认选项中，创建边 `WithCreationEdgeSize(10)`、搜索边 `WithSearchEdgeSize(40)`、创建 epsilon `WithEpsilonForCreation(DefaultEpsilon)` 会操作候选属性；`WithDefaultPoolSize`、`WithDefaultRadius` 与 `WithDefaultEpsilon` 则是 Go 对象上的查询默认值。`WithCreationEdgeSize` 在正数时还额外把值写入 `n.ces` 供图统计路径使用。它并没有因“没收到正数”而把之前的候选值清零；它会把收到的数字交给 `ngt_set_property_edge_size_for_creation`，以该 CAPI 的判定结果决定是否成功。

服务对 `DefaultPoolSize` 有自己的一组选项，并在初始化时调用 `core.WithDefaultPoolSize(n.poolSize)`；这是查询默认容量，不是 `C.ngt_create_index` 的线程数。随后 `core.New` 使用候选属性创建或打开底层图。要解释属性项是否由 vald 选项产生，先沿着这组 option 找下去；找不到时不要拿搜索配额或 GOMAXPROCS 去补全。

### 在已加载实例上读，而不是重走选项

`pkg/agent/core/ngt/service` 中的 `initNGT` 在内存模式选择 `core.New(opts...)`，磁盘模式则走 `load`，让加载逻辑处理已有索引和恢复。若成功加载已有索引，核心通过 `open` 打开并读取对象，运行属性未必等于本次启动传入的每个候选选项；因此不能把“服务初始化成功”当成“启动配置已覆写图”。

服务方法 `IndexProperty` 位于查询封装中。它先检查 `IsFlushing`，若正在刷新则直接报 `ErrFlushingIsInProgress`，此时尚未借用底层 C 属性。随后才调用 `n.core.GetProperty()`，有错直接上返，成功则把核心结构字段逐个转成协议字段。`IsIndexing` 在这里没有被拿来先拦截；不能把所有用图操作都描述成同一种拒绝条件。

### C 边界：锁住实例，调用一次，再复制

核心 `GetProperty` 在 `n.mu.RLock()` 下检查 `n.index == nil`，此处用 `errIndexClosed` 兜底，然后从错误缓冲池取 `ne`，调用 `ngt_get_property_info(n.index, ne.err)`。读锁释放后检查 C 是否报错；有错误时把错误处理结果返回，不给半张属性表。成功时复制的是数值和值类型枚举，而不是保存 `cprop` 指针。调用期间有读锁保护它，不代表返回的 Go 值会随图自动变化。

这意味着一次构建期间的属性读取和数据读取可以并存于 C 属性页的约束下；服务若处于自身明确的 index 门禁中，则可能先拒绝搜索。更广的并发保护由具体接口实施，不能把本页读属性时的读锁扩张为整个写入交换过程都使用的锁。

### 明确放弃那两个字符串的原因

源码紧贴转换处写明：`ngt_get_property_info` 对 `accuracy_table` 和 `search_type` 使用局部 `NGT::Property` 的 `std::string::c_str()`，临时字符串对象已经销毁，返回的指针不可再读。vald 不设置这两项，且 CAPI 没有其他读取入口；于是 Go 构建返回结构时跳过它们，随后普通字符串零值被传入 payload。此处不是构造“默认准确率表”，也不是检测到空串再填，而是为了不追悬空地址而保留空值。诊断时这两格标为未提供，而非和控制台中的默认值合并。

### RPC 保留实例归属

agent gRPC 的 `IndexProperty` 接收空请求，调用服务并仅在成功时创建 `Info_Index_PropertyDetail`，把回包放到名称为 `s.name` 的一项里。这里没有把请求名、索引类型名或进程启动时间混入该值。服务端口要正确处理错误映射，客户端应把非成功等同于没拿到属性，不能把缺省 map 条目当成有效参数。

网关 RPC 先用广播遍历目标；它在本回调中调用目标 agent 的 `IndexProperty`，每个成功响应把自身 `Details` 的条目转写为带目标前缀的键。此举表明查询分散读取各实例，随后是汇总响应而非单机回执。键命名由网关这次组合而成，不是 NGT `Property` 的固有身份字段。广播的错误处理和没有回包的实例应沿着错误路径处理，不应从其他机器的属性推导它们。

### 配置快照不等于整张属性表

`internal/config/ngt.go` 的 `NGT` 还有自动建图间隔、自动保存间隔、vqueue 缓冲容量、只读副本（read replica）及数据持久化目录等进程字段。它们不经过 `GetProperty` 的字段映射。`get_property_info` 也不返回 `BulkInsertChunkSize`，不能用本 RPC 验证批量分块是否被设置。对已加载图，先辨认是 NGT 原生参数还是 vald 编排参数，再看应查什么：后者经常需要进程配置、行为日志或相应的状态查询。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="vald-property-read-error-fork" data-kind="flow-chart" data-title="属性回包路上的三个分岔：刷新、核心读取与网关归集"></figure>

把一次读取从外到内走一遍：客户端发出空请求，agent 带当前实例名称进入服务；正在刷新时，服务停在门口返回，C 属性仍然留在原处。未刷新时，核心读锁检查对象并初始化一次错误借用；C 填属性候选和错误消息，读锁释放。C API 返回失败则 `GetProperty` 返回 nil 与错误，服务不构造协议值。C 成功且缓冲无错时，构造 Go 字段；两个危险字符串不复制，数值字段此刻有独立副本。服务逐字段赋给协议对象，随后 gRPC 用实例名把对象包装成 map，第一台机器的属性到这里仍独立，未混入别的机器。

网关收到多台响应后才扩充 map：`target` 加连字符加原 key 是集合的外观变化，属性值本身不再向 C 取值。单台 agent 返回错误时，广播接口的回调上抛；而单个空值并非整体错误，显式成功的空串字段仍会随 map 传到调用者。整个流程都没有写索引文件，因此即使属性看起来和刚改过的配置文件不同，也不存在“观测时顺手修复”的步骤。

注意两个“空”的出处不同：底层返回数值，Go 对象对这些属性有小整数零值，但成功的 `GetProperty` 不是零初始化的空结构；每个能读的字段都被依次赋入。服务创建协议响应时也逐一赋值，不拿旧响应复制。唯独两个危险字符串被在源头跳过，因此它们在数值成功读取的前提下仍为空。调用者若检查整个响应非空，不能顺带证明两个字符串已成功提取；反过来，其中一个字符串为空，也不应让其他已成功取回的数值整批被丢弃。读失败时协议响应本来就没有返回，不存在把这些机器默认值合并进来的步骤。观测时应把这两个方向分开。

<figure class="wiki-viz" data-viz="vald-property-config-diff" data-kind="state-diff" data-title="配置热改不自动送达属性：只读与重启假设的分界"></figure>

上图只用可回指源码的两类字段作对照：`n.epsilon` 用于请求不指定 epsilon 的普通查询，而 `EpsilonForCreation` 是另一条建图路径的 C 属性；配置里边的数字即使换了来源，也不会令正在读属性的一方自动重读配置文件。大纲中“有的字段要重建索引才变”的七点提问，是针对具体参数变更效果的诊断方向。本页 Go 与 gRPC 代码没有按字段标注可热更集合，也没有 reload 与重建后属性差的测试，所以不把某个具体值写死成“重建一定变”的保证。

## 关键取舍

一份同时读坏字段与不出响应的属性没有价值。只读已创建的实例，使“没见过图”的情况不会伪装为默认配置；把 C 字符串风险留在封装边界内，使上层得到合法的 Go 字符串，代价是两个远端字段只剩空值。这并非通用的完整性校验——正常返回仍要自己理解空值、字段单位和镜像差异。读取一次属性也不获取长期租约：调用返回后，另一个重建操作可以继续，之后可能读到新的状态，因此单次排障记录要带时间，不能当成这个图的永久配置证明。

单实例读取不做聚合，网关只保留每台机器一份事实。这样能确定差异在哪，却需要客户端正确选择目标或保存结果标签。对整批排障，应该记录目标、回包、请求时间和读取阶段，而不是把某个节点的属性称为整个服务的属性。

## 边界与常见误解

- 配置的字段数量、图属性的字段数量并不构成一一映射。文件名中含有 `ngt`，不意味着自动调度和分块参数也来自底层图；RPC 名称里有 `Property`，也不表示响应能帮我们改这些底层属性。
- 错误分支、成功但两个字符串为空、以及成功且那些数值字段已赋入是不同结果。它们必须用不同证据报告；客户端把失败变成默认值，会让后续关于热更和 rebuild 的判断全部建立在假前提上。
- 源码没有在这条链上提供动态重载或重建的开关，本页也因此不宣称每个参数如何热改。要证明具体属性在重建后变化，应选择相关选项创建新对象或走明确的构建路径，再比较前后读数，并核实后台操作是否正在发生。
- 对属性成功读取不表示有新的索引完成；没有重载入口不表示任何改变都要重启进程。两者之间应按具体生命周期操作分辨，不能从这张值表外推全部运维结论。
- 题目方向称它“拿到 NGT 侧真实的建图参数”，更准确是“读取当前 NGT 对象里可安全复制的属性”。配置不是图，图属性也不是全部进程运行时设置。
- `IsFlushing` 拒绝与 `errIndexClosed` 是两类边界；前者由服务在调用前判断，后者由核心在对象指针检查处判断。`GetProperty` 本身没有替所有生命周期操作统一加门。
- `AccuracyTable`、`SearchType` 的空白是源码主动放弃不安全读取，不是默认词典、没完成构建或属性功能整体失败。不能用默认值把他补满。
- 没有热更入口、没有明确的 C 重建效应证据，就不把“重建会改变”当作每条字段的事实；同时不把构建期小参数或单次查询覆盖值误读为持久属性。
- 网关的键前缀说明属性归属于一个目标；它既不平均参数，也不保证每个节点都有反应。回包可能只文档化部分实例，务必沿广播结果校验覆盖范围。

## 源码落点

| 路径与符号 | 本页对应的动作 |
| --- | --- |
| `internal/core/algorithm/ngt/ngt.go`：`GetProperty`、`Property`、`open` | 对属性取 C 快照、转换字段；已有索引的打开入口 |
| `internal/core/algorithm/ngt/option.go`：`WithEpsilonForCreation`、`WithCreationEdgeSize`、`WithSearchEdgeSize` | 从候选属性设置原生字段，和查询默认值区别 |
| `internal/config/ngt.go`：`NGT` | vald 服务安排与核心参数共用配置文件，但不是属性表 |
| `pkg/agent/core/ngt/service/ngt.go`：`initNGT`、`load`、`IndexProperty` | 实例初始化，刷新门禁及面向协议的字段搬运 |
| `pkg/agent/core/ngt/handler/grpc/index.go`：`IndexProperty` | 将这次读回包放进实例名称键 |
| `pkg/gateway/lb/handler/grpc/index.go`：`IndexProperty` | 分布式查询，按目标保留条目 |

先读服务选项，就能看出 `WithCreationEdgeSize`、`WithSearchEdgeSize` 和 `WithEpsilonForCreation` 的差异：前两项分别写候选图属性，后一项不是编辑搜索请求默认 epsilon。读 `option.go` 里的常量能区分查询默认值与建图参数，再读 `ngt.go` 的 `New`、`Load`、`open` 才知道这些候选进入的是哪一类实例。继续读 `GetProperty` 不必跨到 C 源码才能看懂空字符串的原因——此仓库的 Go 文件把安全原因直接写在转换行上方。网关的 `broadcastIndex` 是目标选择与失败传播的背景，属性值只在这个回调中被搬进目标标识对应的 key。

## 参考

- [vald 仓库](https://github.com/vdaas/vald)，[核心属性读取](https://github.com/vdaas/vald/blob/master/internal/core/algorithm/ngt/ngt.go)：`GetProperty` 的锁、错误判断和空字符串注释。
- [核心选项](https://github.com/vdaas/vald/blob/master/internal/core/algorithm/ngt/option.go)：构造候选属性时实际调用什么，和哪些只存储在 `ngt` 结构里。
- [agent 服务实现](https://github.com/vdaas/vald/blob/master/pkg/agent/core/ngt/service/ngt.go)：初始化及属性回包；旁边还有用于区分实时索引数的查询，不与本接口混用。
- [agent RPC](https://github.com/vdaas/vald/blob/master/pkg/agent/core/ngt/handler/grpc/index.go) 与 [网关 RPC](https://github.com/vdaas/vald/blob/master/pkg/gateway/lb/handler/grpc/index.go)：单实例回包名称与多目标归集。版本说明见本页 front-matter；以下行为均以工作区源码为准。

## 与主核 / AI 的关系

作为 Agent 的观测面，它适合放到一次问题复现的前后：用索引明细看积压、建图与保存状态，用属性看当前实例报告的参数，用具体的检索结果检验该参数是否产生了预期效果。本文只核实属性读回的路径；不同调参对质量或效率的影响仍需分别测量。像 RAG 或工具调用那样需要返回证据的 AI 系统，也能把实例标识与查询时间绑定到一次追溯记录，但这份映射不参与距离计算，不构成召回答案的一部分。不要把启动控制台里的一个建议值投进去顶替缺失的属性值：那将让下游很难分辨是核心的表现异常，还是观测数据被提前覆写。
