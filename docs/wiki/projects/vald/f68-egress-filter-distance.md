---
project: vald
feature: egress-filter-distance
title: "Egress 距离改写：逐槽替换搜索距离，先持引用再遍历，失败不撤销已写结果"
page_type: feature
schema_version: 2
refs:
  - path: pkg/gateway/filter/handler/grpc/handler.go
    symbols: [filterSearchDistances, filterAddrs, Search, SearchByID, LinearSearch, LinearSearchByID, GetObject]
  - path: internal/client/v1/client/filter/egress/client.go
    symbols: [New, Target, Release, FilterDistance, FilterVector, specificAddrClient, multipleAddrsClient]
  - path: internal/client/v1/client/filter/internal/dyntarget/pool.go
    symbols: [Acquire, Release, release, disconnectIdle, Pool]
  - path: pkg/gateway/filter/handler/grpc/option.go
    symbols: [WithDistanceFilterTargets, WithObjectFilterTargets]
  - path: internal/client/v1/client/filter/egress/client_test.go
    symbols: [Test_multipleAddrsClient_Chain, fakeFilter]
---

# Egress 距离改写

## 先讲个场景

搜索已经得到五个候选，每个有一份 ID 和距离。业务侧希望以另一种标度展示结果，例如把外部模型给出的概率作为距离送回调用方。filter 网关读取默认目标与本次请求目标，建立 egress 调用客户端，然后依次把候选交给 `FilterDistance`，将每个返回值替换到原位置。它不在这一段重新搜索、重新排序，也不根据返回值决定丢弃候选。

实现中最容易被简图省略的是资源时间：**目标取得后马上登记归还，循环在之后才开始**。写回也是逐槽完成，后面的调用失败不会回滚前面的成功值。源码里的不同 RPC 还会对不同对象使用出口过滤器：搜索结果走距离，`GetObject` 得到向量后走向量过滤。因此距离改写、对象后处理和连接复用需要分开阅读。调用方关心的是外部业务结果，接收端也可以是一次可用的连接复用后的响应；理解这条路径要把同步退出时的归还和后续的低频维护分开。

## 一句话职责

`filterSearchDistances` 将服务级 `DistanceFilters` 和请求的 `EgressFilters.Targets` 合成调用计划，按结果索引逐条执行 `c.FilterDistance`；成功用返回的 `Object_Distance` 替换该槽，错误让本次辅助调用返回。引用归还挂在它已成功获取 egress 客户端的延时语句上，不依赖所有条目成功。

<figure class="wiki-viz" data-viz="vald-f68-zero-targets" data-kind="flow-chart" data-title="搜索出口的三个检查：空目标直通、Target 不可用、逐条过滤返回错误"></figure>

## 机制是什么

## 数据结构长什么样

距离被保存为结果数组中的 `Object_Distance`，不是独立在请求里追加一堆数值。一个 `payload.Search_Response` 的 `Results` 有顺序，每项有 ID 与距离字段。遍历使用索引值 `i` 和 `dist`，下游返回 `d` 后直接赋给 `res.Results[i]`。因此成功时数组的槽位不移动，替换对象中的数值或标识由业务过滤器的返回决定；中间项失败之前写进数组的值仍保持着。

目标来自两个独立的表。`server.DistanceFilters` 为 `[]string`，`WithDistanceFilterTargets` 接受字符串变长参数：空参数不修改旧值，头一次非空赋值采用该切片，已经非空则 `append(s.DistanceFilters, addrs...)`。请求中的 `Filter_Target` 由 `filterAddrs` 格式化为字符串，先取默认地址再附请求地址。这两个地址来源与 egress 的 `ObjectFilters` 是不同字段；`WithObjectFilterTargets` 同样维护一份对象过滤地址列表，供取回向量的路径使用。配置存在代表调用可能触发，不代表该路径一定会向每个列表项同时发请求。

`egress.client` 保存 `c grpc.Client`、`addrs []string`、`idle time.Duration` 与 `targets *dyntarget.Pool`。它通过 `Target` 返回一个实现 `FilterClient` 方法集的地址包装。`specificAddrClient` 的地址只有一个，使用 `s.c.Do(ctx, s.addr, ...)`；`multipleAddrsClient` 保存 `slices.Clone(targets)`，方法用循环走该复数地址。包装对象与底层 gRPC 连接分开：没有为每条结果重建一个新池。返回在客户端自己的 `in` 变量与 `r` 中流动，不依赖调用方旧的距离数组来传送中间站结果。

两个客户端包都各有 `FilterDistance` 和 `FilterVector`；它们的入参分别遵循距离返回与向量返回的消息内容。egress 通用客户端的这两种 RPC 可走 `RoundRobin`，地址包装的复数目标则展开成逐站 `Do`。因此必须分清通用客户端方法、地址包装选择与 handler 的串联次序，不能仅凭方法名相同就说它们都直接复用同一个函数。

每次计算的资源不只是过滤服务本身。入口和出口共用一套动态目标协议，`Pool` 中保存配置地址、动态地址映射、空闲时长和关闭标记；请求目标交给 `Acquire`，返回的 `c` 由调用者在使用过程中保留。handler 不在每个候选槽持一个新的客户端，也不为一次成功响应关闭底层连接。结果数组、目标地址和连接引用计数各有自己生命周期，不能因为都取名为 Result 或 Target 就混在同一份可变状态中。

## 怎么实现的

### 先决定是否需要改写

`filterSearchDistances` 接收 `cfg *payload.Search_Config`、原请求 `req any` 和可写的 `res *payload.Search_Response`。它先取 `cfg.GetEgressFilters().GetTargets()`，并为 `len(targets) == 0 && len(s.DistanceFilters) == 0` 设置直通返回。辅助函数没有检查 `res.GetResults()` 是否为空来决定是否取资源，零结果也不等于零目标。原 `req` 此处作为错误详情中的 `ServingData` 保留，实际距离从 `res` 的条目出发，而不是再调用一次向量搜索。

非空时 `filterAddrs` 复制默认列表并追加请求地址。`Target` 底层可能成功连接地址或复用已有连接，失败则本辅助函数用 `status.WrapWithUnavailable` 包装；包装有请求 ID、序列化请求、目标字段违规与 `ResourceInfo`，同时把 Unavailable 记进 span。它发生在业务条目的过滤之前。空地址核心接口自己也有 `ErrTargetNotFound` 分支，而这里的业务辅助函数先按两个来源的长度判断，正常空配置不会调用核心 `Target` 来冒出一条失败。测试辅助路径时不应把这一层也省略后直接宣布对外行为完全相同。

### 逐槽写回与失败边界

<figure class="wiki-viz" data-viz="vald-f68-result-segments" data-kind="array-segments" data-title="数组改写状态：成功项保留新值，失败后的槽位和资源分别处理"></figure>

取得 `c` 后，函数记 `defer s.egress.Release(ctx, addrs...)`，接着 `for i, dist := range res.GetResults()`。每条执行 `c.FilterDistance(ctx, dist)`。如果返回非空错误，就在当前的 span 旁记录，包装 `status.WrapWithInternal`，填充请求信息和服务资源信息，记录失败 ID，然后直接返回。此错误位于结果过滤阶段，调用方得到错误，不把它当成普通过滤成功；但已经替换的 `res.Results[前索引]` 在内存中仍保持被改过的状态，源码没有回滚循环，也没有将数组复制后整套原子提交。

返回值与错误要同时读。正常成功时用 `res.Results[i] = d` 写回，随后处理下一个索引；只有循环所有条目成功才返回 nil。过滤器服务接受的是距离，可以改变距离标度或返回其他字段，handler 没有在这里校验距离大小是否递增、是否都大于零，也没有按新距离重排。原本按照上游排序留下的顺序可以保留，而 ID 是否仍与距离对应也取决于过滤器返回什么。这是分开的数据消息与调用端责任，不能把 egress 想成自动重排或保证结果语义不变的一段黑盒。

### 引用在循环之前登记

这里的顺序不是“收集全部每条结果，等函数结束统一释放刚借用的连接”。取得 c 后延时语句已经挂上，随后每次调用都发生在同一段逻辑持有之内。正常走完、提前出错返回，都会在离开辅助函数时执行一次 `s.egress.Release(ctx, addrs...)`；释放的是目标列表的一次 Acquire 使用。若 Target 直接失败，没有成功取得的 c 需要该调用使用记录结算；客户端内部的 `Acquire` 有失败时回滚已取得部分的约定，这不能混同为本页 defer 的作用。

egress client 的 `New` 把底层客户端、地址与池连接起来。`Target` 先 `c.targets.Acquire`，再选择地址包装。`Release` 转发到 `c.targets.Release`。在动态池里，配置地址命中 `p.addrs` 时 Release 直接返回，不作为需要空闲断开的请求地址；动态地址则减少引用，仍有使用者或已关闭池时不安排新定时器。只有零引用且未关闭才创建断开任务。该方案允许借用在长住资源和实际 RPC 调用之间分离，不表示单次写回成功后立刻释放底层的物理连接。

### 多目标用串行 `Do`，不是单个普通调用

`multipleAddrsClient.FilterDistance` 遍历 `m.addrs`，初始化传入的 `in`，再 `m.c.Do` 送入地址。回调中创建远端客户端调用，若错误非 nil 立即返回；成功才将 `r` 写回 `in`，用作下一个地址的输入。它没有调用时主动并发 fan-out、首次成功就取消或失败换另一个地址。源码注释明确选择 `Do` 而不是 `OrderedRange`，因为后者会吞逐地址错误，可能悄悄跳过失败站。客户端测试构造两个 bufconn 假服务，也验证了首选站失败便不调用后续站，最后站失败则整次返回 nil 结果与错误，不返回类似 `(nil, nil)` 的静默成功。

`specificAddrClient.FilterDistance` 只有一次 `s.c.Do`。客户端另有通用的 `c.FilterDistance` 在 `grpc.RoundRobin` 上选择连接，多个候选连接并不等于请求列出的过滤目标地址列表。什么连接由上层包装或通用客户端选定，应看方法被哪里调；本页的 handler 交给 `Target`。复用连接意味着不必为每个结果重建底层客户端对象，但它没有消除每条距离的一次 RPC 和等待，也不能据此说所有结果被一条批量过滤请求处理。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="vald-f68-distance-sequence" data-kind="sequence-diagram" data-title="搜索结果的同步调用：先准备入口与引用，逐条 RPC 改写，末尾归还用法"></figure>

假设搜索返回两项，ID 为甲、乙，距离是二和四；请求级的 egress 目标只有一个地址，服务默认无地址。调用开始，列表处于未经改写的检索状态。先取一次目标使用，随后第一项发 FilterDistance；返回的距离，例如五，被写回第一槽。第二项再发一次，返回的距离，例如一，被写回第二槽。输出现在按原顺序是甲的五、乙的一，不是这个层自行重排为乙、甲。若已经达到改写条件，Target 取得的是入口；若取得入口本身失败，不产生改写动作。

如果第一站完成、第二站报错，错误会从包装函数传回。第一槽仍为已经写回的五，第二槽保留检索原值或过滤另一候选的旧状态，没有伪造成部分成功数组。函数退出归还那一次目标用法。如果两个过滤目标皆配置，多地址客户端又会把第一站的五发送到第二站，第二站回一体，再交 handler 写回；每一过滤结果在到达 handler 之前都可能已被后一站修改，不能误以为函数只调用了第一个目标。

对于 `GetObject`，流程不同。它先 `s.gateway.GetObject(ctx, req)`，然后从 `req.GetFilters().GetTargets()` 与 `s.ObjectFilters` 确定出口目标；成功后调用的是 `c.FilterVector(ctx, vec)`，将向量作为 `Object_Vector` 传递。返回后作为这次取回的结果，不是搜索的 `Results` 里改距离。读本页时应能根据传入的消息与读回的字段一眼区分这两种出口。这两种操作都可以使用同一个 `egress.Client` 和共享连接，却没有相同的数据变化或配置字段。

### 客户端怎样复用、到期归属谁

<figure class="wiki-viz" data-viz="vald-f68-connection-reuse" data-kind="cache-hierarchy" data-title="所有调用共用客户端与连接；逐次归还只更新资源使用，断连是下一阶段"></figure>

共同使用的 gRPC 客户端与临时目标的所有权不是一个问题。工厂先应用客户端选项，再在未注入客户端时为配置地址创建它，然后把客户端放进 `dyntarget.Pool`。`Start` 用根上下文监听取消并停止空闲断开，返回连接监控通道；`Stop` 先停止池，再关闭客户端。此时客户端的所有者负责现存物理连接，动态池的 Stop 是取消即将执行的空闲断连，不冒充可以帮别人逐个释放全部连接。

在一个 FilterDistance 内，共同的 gRPC 客户端服务多个地址与响应，`c.FilterDistance` 通过 `Do` 使用既有连接来执行消息往返。多地址实现拷贝共享客户端的地址列表只用于这次选择，不是每增加一个地址就增建一个新连接池。路径的并发能力与执行证据也应分开：一个处理函数中多条结果是串行的，而不同请求可以共用同一客户端；连接复用是资源设计，不是每个结果另起一套调用器。

### 检索路径的落点

<figure class="wiki-viz" data-viz="vald-f68-alternative-calls" data-kind="matrix-grid" data-title="实际入口对照：搜索改距离，GetObject 改向量，ObjectFilters 不是 DistanceFilters"></figure>

`Search` 入口改写完成后调用 gateway，成功才调用 `filterSearchDistances`，于是结果改写依赖前一步有响应。`SearchByID` 不先做入口向量过滤辅助，直接由 gateway 取得结果，再调用这个出口。`LinearSearch` 和 `LinearSearchByID` 也复用同一个距离辅助，搜索算法不同不等价于 egress 实现不同。`SearchObject` 先做对象向量化，再转发 `Search`，能同时经过入口向量改写与出口距离改写。

默认配置由 `WithDistanceFilterTargets` 装配，而请求字段由 `cfg.GetEgressFilters()` 读取。客户端选项自身只检查是否有目标，空参数不覆盖已有列表。调用时不要误写另一个 `ObjectFilters` 作为 `filterSearchDistances` 的默认来源，取回对象的 handler 才用后者。这种分离让同一种业务后处理可以只挂在一种操作上。

## 关键取舍

- **逐条调用任务放在一层，底层 Do 管理连接。** 目标引用与连接持续性不会被每条命中分别重建，handler 只处理结果数组以及过滤器调用错误。代价是每条至少经过 RPC 边界，有额外延迟和失败点；并没有天然对应一个客户端连接池的特殊分配公式。
- **非空配置走失败返回，不做静默回退。** Target 错误和 FilterDistance 错误显式包装，客户端多目标用链式 `Do` 保留失败，不让 `OrderedRange` 吞错后冒充成功。代价是已经改写的前槽没有原子回滚；本层也不替业务判断是否接受旧距离。
- **Output 依输入索引而不涉及重排。** 下游可将其返回作为外部 Score，接口并不强加归一化或范围；本层忠实地逐槽赋值。若业务后续需要按分数重新排序，那应由其算法或另外编排完成，不能声称这里已经做了。
- **连引用和实际断连各有时间。** defer 是调用者的一次归还，动态池还要等引用归零、空闲窗口与未被新借用取代。笨拙的立即 Disconnect 会打断别人或损失热连接复用；宽松会保留短暂空闲的热连接，这也是本机制的取舍。

## 边界与常见误解

- **“没有配置 egress 就必有一次开销”不成立。** 两个目标来源都空时辅助函数直接返回；请求处理里仍可能有检查本身，但没有本层 Target 和逐条 FilterDistance。已配置的目标存在时也不能因为没有 Results 便断言从未调用 Target。
- **“Target 返回错误和 FilterDistance 返回错误都变成同一种代码”不成立。** 本 helper 分别用 Unavailable 与 Internal 包装。远端过滤器本身的 gRPC 码可能先经过多层，应看具体返回包装，不以 handler 的概括去反推原码。
- **“归还发生在每条改写成功以后”不成立。** defer 在循环之前登记，同一次 Acquire 使用为这次辅助调用持有，正常退出与错误退出均能走到归还。按结果条数执行 Release 会错配 Acquire/Release 的配对。
- **“egress 服务端改写之后必然由这个层自动重排”不成立。** 写回只使用 `Results[i] = d`，不调用排序、候选过滤或单调性检查。返回的数据与顺序取决于过滤器实现，也取决于调用方怎样消费。
- **“`GetObject` 也走 `filterSearchDistances`”不成立。** 它从 `gateway.GetObject` 得到向量，配置读 `GetFilters` 与 `ObjectFilters`，调用 `FilterVector`。两边虽然都是 egress client，传递的消息一个是 `Object_Distance`，另一个是 `Object_Vector`。
- **“多个标准地址就是并发请求再选最好的一条结果”不成立。** `multipleAddrsClient.FilterDistance` 用顺序 `Do`，把上一站返回赋给下一站输入，后一站还承担前站输出。底层方式不是广播聚合，也不是失败后自动去别处补打。
- **“引用归还就是立刻断网”不成立。** 固定地址不进入动态 timer ；动态地址也是先减引用，剩余使用者为零才决定定时，而断连 handler 仍要检查是否已被新 Acquire 取代。RPC 返回并不能代表连接已关闭。

## 源码落点

| 源码路径与符号 | 关注点 |
| --- | --- |
| `pkg/gateway/filter/handler/grpc/handler.go` 的 `filterSearchDistances` | 目标并集、空判定、逐槽赋值、错误和 defer |
| 同文件 `Search`、`SearchByID`、`LinearSearch`、`LinearSearchByID` | 在该层改写的确实是从 gateway 得到的结果 |
| 同文件 `GetObject` | 另一个出口目标组，消费向量而不是距离 |
| `internal/client/v1/client/filter/egress/client.go` 的 `Target`、`Release`、`FilterDistance` | 准备地址包装，多目标按序 Do 及实际 RPC 连接途径 |
| `internal/client/v1/client/filter/internal/dyntarget/pool.go` 的 `Release`、`release`、`disconnectIdle` | 引用减一、保留固定地址与延迟断开条件 |
| `pkg/gateway/filter/handler/grpc/option.go` 的 `WithDistanceFilterTargets`、`WithObjectFilterTargets` | 默认配置与对象后处理的独立字段 |
| `internal/client/v1/client/filter/egress/client_test.go` 的 `Test_multipleAddrsClient_Chain` | 假服务验证链式增值与失败停止；源码读取，不把标记测试当作实际执行记录 |

## 参考

- [filter gRPC 出口辅助与调用入口](https://github.com/vdaas/vald/blob/master/pkg/gateway/filter/handler/grpc/handler.go)
- [egress client](https://github.com/vdaas/vald/blob/master/internal/client/v1/client/filter/egress/client.go)
- [egress client_test](https://github.com/vdaas/vald/blob/master/internal/client/v1/client/filter/egress/client_test.go)
- [dyntarget 动态目标池](https://github.com/vdaas/vald/blob/master/internal/client/v1/client/filter/internal/dyntarget/pool.go)

## 与主核 / AI 的关系

如果主检索器负责召回，接入层可在一次返回上做分数变换，或者只让部分请求借助外部重排模型处理结果。这段代码的边界很窄：把既定条目作为输入发到指定外部过滤器，取回同形态结果，替换回原位置。接入方不能把这个职责扩展为自动重排、候选删除、归一化保证或批处理一致提交。对 AI 系统设计有参考价值的是将业务标度与基础设施生命周期分开；每个调用既可经外部服务改变，底层的连接借用与归还仍由显式协议管理。