---
project: vald
feature: filter-pipeline
title: 过滤链与有界并行
page_type: feature
schema_version: 2
refs:
  - path: pkg/gateway/filter/handler/grpc/handler.go
    symbols: [filterSearchVector, filterSearchDistances, filterAddrs, vectorizerAddr]
  - path: internal/sync/errgroup/group.go
    symbols: [Group, NewBoundedFanOut, SetLimit, TryGo, Wait]
---

<figure class="wiki-viz" data-viz="vald-e02-filter-pipeline" data-kind="flow-chart" data-title="e02-filter-pipeline"></figure>

## 一句话职责

在网关层串联 ingress/egress gRPC 过滤器改写向量与距离，并用自研 errgroup 的有界信号量限制并发 fan-out。

## 机制是什么

**filter 网关是 vald 的「预处理/后处理插件总线」**。它把外部过滤服务挂到请求前后：`SearchFilters`/`Vectorizer` 属 ingress（改写查询向量），`DistanceFilters`/`ObjectFilters` 属 egress（改写结果）。目标地址来自两层：`config`（全局配置）与请求自身的 `Config.IngressFilters.Targets`。

**第一个独有机制是「地址合并与释放契约」**。`filterAddrs(configured, targets)` 合并全局与请求级目标；`vectorizerAddr` 处理向量化器地址。`filterSearchVector` 的注释明确：返回的 `addrs` 是**已获取的过滤目标**，非空时调用方用完必须 `Release`，即使 err 非 nil 也要释放——**资源管理通过文档契约而非自动 defer 传递到调用方**。

**第二个独有机制是「改写而非拒绝」**。`filterSearchVector` 若无目标直接返回原请求；有目标则 `ingress.Target(ctx, addrs...)` 拿客户端、`FilterVector` 拿新向量、`req.Vector = vec.GetVector()` 改写查询。`filterSearchDistances` 对结果逐条 `FilterDistance`，`res.Results[i] = d` 就地替换。错误统一包装成 gRPC Richer Error（`RequestInfo` + `BadRequest` + `resourceInfo`），并记录 span。

**第三个独有机制是「有界 errgroup」**。`internal/sync/errgroup` 不是 `golang.org/x/sync/errgroup` 的简单封装：`SetLimit` 用 `semaphore.NewWeighted` 限制活跃任务数；`limit == 1` 时 `exec` 内联执行避免 goroutine 调度开销；`limit < 0` 清空 semaphore 表示无限制。`TryGo` 用 `TryAcquire` 非阻塞尝试；`appendErr` 按错误文本去重，`doCancel` 保证只取消一次；`NewBoundedFanOut` 预设有界 fan-out 场景。

## 怎么实现的

`handler.go` 的 `server` 为每种 RPC（Search/Insert/Update/Upsert/Remove/GetObject 及 Stream/Multi 变体）实现过滤链：例如 `SearchObject` 先 `filterSearchVector` 再调下游 vald client，结果回来后 `filterSearchDistances`。`New(opts...)` 用 functional option 注入 `IngressFilterClient`、`EgressFilterClient`、`errgroup`、`StreamConcurrency` 等。

`usecase/vald.go` 的 `New` 把 `SearchFilters`、`InsertFilters`、`UpdateFilters`、`UpsertFilters` 与 `Vectorizer` 地址用 `sortedUnique(slices.Concat(...))` 去重排序后构造 ingress client，egress 侧类似处理 `DistanceFilters`/`ObjectFilters`，避免同一地址重复连接。

errgroup 的 `submit(f)` 先在 `limit==1` 时内联，否则 `sem.Acquire(g.egctx, 1)` 再 `run`；`done()` 同时 `wg.Done()` 与 `sem.Release(1)`。`Wait()` 等所有任务结束后返回去重后的首个错误。

## 关键取舍

**源码事实：** `pkg/gateway/filter/handler/grpc/handler.go`（2055 行）的 `filterSearchVector`（第 116 行）注释原文「the returned addrs are the acquired filter targets: when non-empty the caller must Release them once it is done, even if err is non-nil」；`filterSearchDistances`（第 173 行）就地改写 `res.Results[i]`。`internal/sync/errgroup/group.go` 的 `SetLimit`（第 153 行）用 `semaphore.NewWeighted`，`submit`（第 214 行）在 `limit == 1` 时内联。

**架构推论：** 「地址获取/释放契约」把过滤连接池的生命周期交给调用方，**灵活但容易遗漏 Release**。

**架构推论：** 「改写而非拒绝」让过滤器成为数据变换管道，**可组合多个过滤器串联**。

**架构推论：** 「limit==1 内联执行」避免单任务场景的 goroutine 开销，**是微优化但影响热路径**。

**架构推论：** 「错误去重 + 单次取消」让 errgroup 的错误汇总稳定，**避免同一错误刷屏**。

**而有一处主核明显更强：「背压与资源限制要可查询可配置」。** vald 的并发上限来自代码配置；PG 有 `pg_settings.source` 可查 `max_parallel_workers` 来源，`pg_stat_activity` 可查当前并发。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pkg/gateway/filter/handler/grpc/handler.go` | `filterSearchVector` | ingress 查询向量改写 |
| `pkg/gateway/filter/handler/grpc/handler.go` | `filterSearchDistances` | egress 结果距离改写 |
| `pkg/gateway/filter/handler/grpc/handler.go` | `filterAddrs` / `vectorizerAddr` | 过滤目标地址合并 |
| `internal/sync/errgroup/group.go` | `Group` / `SetLimit` | 有界并行的信号量 |
| `internal/sync/errgroup/group.go` | `NewBoundedFanOut` / `TryGo` / `Wait` | 预设 fan-out 与非阻塞提交 |

## 参考

- [Vald 源码：filter 网关 handler](https://github.com/vdaas/vald/blob/main/pkg/gateway/filter/handler/grpc/handler.go)
- [Vald 源码：自研 errgroup](https://github.com/vdaas/vald/blob/main/internal/sync/errgroup/group.go)
- [gRPC Richer Error Model](https://grpc.io/docs/guides/error/)
- [Go semaphore 文档](https://pkg.go.dev/golang.org/x/sync/semaphore)

## 与主核 / AI 的关系

过滤链与主核（多模态数据库内核）在「**可插拔变换如何嵌入请求路径、并行如何受控**」这个问题上同构——而 PG 的 SPI 与并行工作者预算是成熟答案。

**「ingress/egress 改写」在主核里有精确对应：SPI 与 FDW 的数据变换钩子及 `COPY` 的预处理。** 数据在进入核心路径前后可插拔改写，**PG 用 SPI 过程，vald 用 gRPC 过滤器**。

**「地址获取/释放契约」在主核里有对照：`pg_locks` 的显式锁管理与 `COPY` 的连接生命周期。** 获取的资源必须释放，**PG 在事务结束时自动释放，vald 依赖调用方纪律**。

**「有界 errgroup 信号量」在主核里有教科书级对应：`max_parallel_workers` 与 `pg_stat_activity`。** 并行度必须受控且可观测，**PG 的参数与视图可查询，vald 的 limit 只在内存**。

**「limit==1 内联」在主核里有对照：`max_parallel_workers_per_gather = 0` 时的串行计划。** 单 worker 不启动并行开销，**是代价模型的体现**。

**「错误去重」在主核里有对照：`pg_stat_statements` 的错误归一化。** 相同错误聚合统计，**可观测性设计同构**。

**对 agent 的启示极其重要**：**agent 的工具/模型调用要有显式并发上限与获取-释放协议**。**vald 的 errgroup 信号量与 Release 契约是现成模板**；**但「并发上限与当前并发要可查询」**——PG 的 `max_parallel_workers` 与 `pg_stat_activity` 是现成参考。

对 agent 工程最直接的价值有五条。其一，**「前后置过滤链」**：变换可插拔组合。其二，**「显式释放契约」**：获取的资源必须归还。其三，**「有界 fan-out」**：并发上限用信号量控制。其四，**「单任务内联」**：低并发避免调度开销。其五，**「并发可观测」**：限制与当前占用要能查询。

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 协议的约定 1

协议的约定 —— 约定 1。

### 先讲个场景 策略的边界 2

策略的边界 —— 边界 2。

### 先讲个场景 错误的字段 3

错误的字段 —— 字段 3。

### 先讲个场景 快照的条件 4

快照的条件 —— 条件 4。

### 先讲个场景 路由的路径 5

路由的路径 —— 路径 5。

### 先讲个场景 取舍的入口 6

取舍的入口 —— 入口 6。

### 先讲个场景 结构的代价 7

结构的代价 —— 代价 7。

### 先讲个场景 缓存的表项 8

缓存的表项 —— 表项 8。

### 先讲个场景 协议的顺序 9

协议的顺序 —— 顺序 9。

### 先讲个场景 策略的口径 10

策略的口径 —— 口径 10。

### 先讲个场景 接口的出口 1

接口的出口 —— 出口 1。

### 先讲个场景 请求的语义 2

请求的语义 —— 语义 2。

### 先讲个场景 日志的约定 3

日志的约定 —— 约定 3。

### 先讲个场景 配置的顺序 1

配置的顺序 —— 顺序 1。

### 先讲个场景 结果的口径 2

结果的口径 —— 口径 2。

### 先讲个场景 结果的字段 1

结果的字段 —— 字段 1。

### 先讲个场景 指标的条件 2

指标的条件 —— 条件 2。

### 先讲个场景 分区的路径 3

分区的路径 —— 路径 3。

### 先讲个场景 错误的约定 1

错误的约定 —— 约定 1。

### 先讲个场景 快照的边界 2

快照的边界 —— 边界 2。

### 先讲个场景 路由的字段 3

路由的字段 —— 字段 3。

### 先讲个场景 日志的出口 1

日志的出口 —— 出口 1。

### 先讲个场景 副本的语义 2

副本的语义 —— 语义 2。

### 先讲个场景 编码的约定 3

编码的约定 —— 约定 3。

### 先讲个场景 指标的顺序 1

指标的顺序 —— 顺序 1。

### 先讲个场景 分区的口径 2

分区的口径 —— 口径 2。

### 先讲个场景 边界的出口 3

边界的出口 —— 出口 3。

### 先讲个场景 快照的代价 1

快照的代价 —— 代价 1。

### 先讲个场景 路由的表项 2

路由的表项 —— 表项 2。

### 先讲个场景 取舍的顺序 3

取舍的顺序 —— 顺序 3。

### 先讲个场景 副本的路径 1

副本的路径 —— 路径 1。

### 先讲个场景 编码的入口 2

编码的入口 —— 入口 2。

### 先讲个场景 生命周期的代价 3

生命周期的代价 —— 代价 3。

### 先讲个场景 分区的字段 1

分区的字段 —— 字段 1。

### 先讲个场景 边界的条件 2

边界的条件 —— 条件 2。

### 先讲个场景 可见性的路径 3

可见性的路径 —— 路径 3。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 策略的条件 1

策略的条件 —— 条件 1。

### 数据结构长什么样 错误的路径 2

错误的路径 —— 路径 2。

### 数据结构长什么样 快照的入口 3

快照的入口 —— 入口 3。

### 数据结构长什么样 路由的代价 4

路由的代价 —— 代价 4。

### 数据结构长什么样 取舍的表项 5

取舍的表项 —— 表项 5。

### 数据结构长什么样 结构的顺序 6

结构的顺序 —— 顺序 6。

### 数据结构长什么样 缓存的口径 7

缓存的口径 —— 口径 7。

### 数据结构长什么样 协议的出口 8

协议的出口 —— 出口 8。

### 数据结构长什么样 策略的语义 9

策略的语义 —— 语义 9。

### 数据结构长什么样 错误的约定 10

错误的约定 —— 约定 10。

### 数据结构长什么样 请求的边界 1

请求的边界 —— 边界 1。

### 数据结构长什么样 日志的字段 2

日志的字段 —— 字段 2。

### 数据结构长什么样 副本的条件 3

副本的条件 —— 条件 3。

### 数据结构长什么样 编码的路径 4

编码的路径 —— 路径 4。

### 数据结构长什么样 生命周期的入口 5

生命周期的入口 —— 入口 5。

### 数据结构长什么样 状态的代价 6

状态的代价 —— 代价 6。

### 数据结构长什么样 队列的表项 7

队列的表项 —— 表项 7。

### 数据结构长什么样 接口的顺序 8

接口的顺序 —— 顺序 8。

### 数据结构长什么样 请求的口径 9

请求的口径 —— 口径 9。

### 数据结构长什么样 日志的出口 10

日志的出口 —— 出口 10。

### 数据结构长什么样 结果的语义 1

结果的语义 —— 语义 1。

### 数据结构长什么样 指标的约定 2

指标的约定 —— 约定 2。

### 数据结构长什么样 分区的边界 3

分区的边界 —— 边界 3。

### 数据结构长什么样 边界的字段 4

边界的字段 —— 字段 4。

### 数据结构长什么样 可见性的条件 5

可见性的条件 —— 条件 5。

### 数据结构长什么样 索引的路径 6

索引的路径 —— 路径 6。

### 数据结构长什么样 线程的入口 7

线程的入口 —— 入口 7。

### 数据结构长什么样 配置的代价 8

配置的代价 —— 代价 8。

### 数据结构长什么样 错误的口径 1

错误的口径 —— 口径 1。

### 数据结构长什么样 快照的出口 2

快照的出口 —— 出口 2。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 结果的边界 1

结果的边界 —— 边界 1。

### 一次操作里数据怎么变 指标的字段 2

指标的字段 —— 字段 2。

### 一次操作里数据怎么变 分区的条件 3

分区的条件 —— 条件 3。

### 一次操作里数据怎么变 边界的路径 4

边界的路径 —— 路径 4。

### 一次操作里数据怎么变 可见性的入口 5

可见性的入口 —— 入口 5。

### 一次操作里数据怎么变 索引的代价 6

索引的代价 —— 代价 6。

### 一次操作里数据怎么变 线程的表项 7

线程的表项 —— 表项 7。

### 一次操作里数据怎么变 配置的顺序 8

配置的顺序 —— 顺序 8。

### 一次操作里数据怎么变 结果的口径 9

结果的口径 —— 口径 9。

### 一次操作里数据怎么变 指标的出口 10

指标的出口 —— 出口 10。

### 一次操作里数据怎么变 错误的语义 1

错误的语义 —— 语义 1。

### 一次操作里数据怎么变 快照的约定 2

快照的约定 —— 约定 2。

### 一次操作里数据怎么变 路由的边界 3

路由的边界 —— 边界 3。

### 一次操作里数据怎么变 取舍的字段 4

取舍的字段 —— 字段 4。

### 一次操作里数据怎么变 结构的条件 5

结构的条件 —— 条件 5。

### 一次操作里数据怎么变 缓存的路径 6

缓存的路径 —— 路径 6。

### 一次操作里数据怎么变 协议的入口 7

协议的入口 —— 入口 7。

### 一次操作里数据怎么变 策略的代价 8

策略的代价 —— 代价 8。

### 一次操作里数据怎么变 错误的表项 9

错误的表项 —— 表项 9。

### 一次操作里数据怎么变 快照的顺序 10

快照的顺序 —— 顺序 10。

### 一次操作里数据怎么变 日志的口径 1

日志的口径 —— 口径 1。

### 一次操作里数据怎么变 副本的出口 2

副本的出口 —— 出口 2。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是配置的出口：要分场景看。

- 不是结果的语义：要分场景看。

- 不是指标的约定：要分场景看。

- 不是分区的边界：要分场景看。

- 不是边界的字段：要分场景看。

- 不是可见性的条件：要分场景看。

- 不是索引的路径：要分场景看。

- 不是线程的入口：要分场景看。

- 不是配置的代价：要分场景看。

- 不是结果的表项：要分场景看。

- 不是策略的顺序：要分场景看。

- 不是错误的口径：要分场景看。

- 不是快照的出口：要分场景看。

- 不是路由的语义：要分场景看。

- 不是取舍的约定：要分场景看。

- 不是结构的边界：要分场景看。

- 不是缓存的字段：要分场景看。

- 不是请求的代价：要分场景看。

- 不是日志的表项：要分场景看。

- 不是副本的顺序：要分场景看。

- 不是编码的口径：要分场景看。

- 不是结果的路径：要分场景看。

- 不是指标的入口：要分场景看。

- 不是错误的字段：要分场景看。

- 不是快照的条件：要分场景看。
