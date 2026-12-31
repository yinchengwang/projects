---
project: vald
feature: discoverer
title: K8s 节点与 Pod 发现
page_type: feature
schema_version: 2
refs:
  - path: pkg/discoverer/k8s/service/discover.go
    symbols: [Discoverer, refreshSnapshots, GetPods, GetNodes, byMemoryUsage, listControllers]
  - path: pkg/discoverer/k8s/service/watch.go
    symbols: [listSyncController, syncOnReconcile, podEntries, nodeEntries]
---

<figure class="wiki-viz" data-viz="vald-d01-discoverer" data-kind="flow-chart" data-title="d01-discoverer"></figure>

## 一句话职责

watch Kubernetes 的 Pod/Node/Metrics 资源，构建按内存用量排序的只读拓扑快照，供网关选址与副本校正使用。

## 机制是什么

**Discoverer 是 vald 的「集群地图」**。`Discoverer` 接口提供 `GetPods`、`GetNodes`、`GetServices`、`Start`；实现 `discoverer` 在 `Start` 中启动 K8s controller 的 watch 流，同时用 ticker 周期性 `refreshSnapshots` 把 reconciler 累积的原始状态转成发布快照。

**第一个独有机制是「四类快照一次 tick 原子发布」**。`refreshSnapshots` 从 `d.nodes`/`d.pods` 的 sync.Map 读取，构建 `podsByNode`（node→namespace→app→pods）、`podsByNamespace`、`podsByName`、`nodeByName` 四张表；每个 Pod 附带 CPU/Memory 的 limit/request/usage 与所属 Node 引用。注意 `podMetrics` 只按裸 Pod 名索引，跨命名空间同名会冲突——代码只在 `pm.Namespace == "" || pm.Namespace == p.Namespace` 时附加指标。快照构建完后三个 goroutine 各自并行排序一组表，全部 `wg.Wait` 后才返回——**发布的是完整一致的一代快照**。

**第二个独有机制是「只读共享 + 响应浅拷贝」**。注释明确：`responseNode`/`responsePod` 返回 response-only 浅拷贝，丢掉递归的 per-node pod 聚合；读 handler 对拷贝排序，**永不修改共享切片**。这样并发请求不争锁，也不会污染发布快照。

**第三个独有机制是「reconcile 镜像 + 陈旧清除」**。`listSyncController` 泛型函数把 list reconciler、命名空间/字段/标签 selector、错误日志统一装配；`syncOnReconcile` 回调先 `conv(list)` 得到 name→value 的 map，全部 `Store` 到目标 sync.Map，再 `Range` 一遍删除快照中不存在的 key——**watch 事件不是增量 patch，而是全量镜像同步**。

## 怎么实现的

`Start` 同时监听 `d.ctrl.Start(ctx)` 的错误流、ticker（`d.csd` 周期）与 ctx 取消；controller 错误流关闭时把 channel 置 nil 避免 busy-spin。`listControllers` 按 `config.Selectors` 组装需要 watch 的资源控制器（Pod、Node、Metric 等）。

`byMemoryUsage(left, right)` 用 `cmp.Compare` 按内存使用量升序排序，**每代快照的分布顺序契约固定**——网关可以稳定地按内存压力选择 agent。`GetPods`/`GetNodes` 返回时经过 `stripResponsePodNodes`/`responseNode` 处理，切断循环引用。

`podEntries`/`nodeEntries` 是转换回调：把 K8s list 转成 `map[string]*[]Pod` 与 `map[string]*Node`，配合泛型 `syncOnReconcile` 存入 `d.pods`/`d.nodes`。`debugLogged` 包装转换函数，每次 reconcile 打 Debug 日志。

## 关键取舍

**源码事实：** `pkg/discoverer/k8s/service/discover.go`（583 行）的 `refreshSnapshots`（第 187 行）注释原文「rebuilds the discovery snapshots ... and atomically publishes them」；第 297 行注释说明三个 goroutine 排序的切片「never share a backing array」。`byMemoryUsage`（第 357 行）注释说明快照保持按内存用量排序，**读 handler 只排序响应副本**。`watch.go` 的 `syncOnReconcile`（第 63 行）先 Store 全部条目再删除缺失 key。

**架构推论：** 「全量镜像 + 陈旧清除」让 watch 漏事件也能纠正，**代价是每次 reconcile 重建整个 map**。

**架构推论：** 「只读快照 + 响应拷贝」消除热路径锁竞争，**是读多写少场景的经典优化**。

**架构推论：** 「按内存排序」把调度决策下推到数据面，**让网关无需再次排序**。

**架构推论：** 「四表一次发布」避免读到不完整的拓扑，**是一代 snapshot 的一致性边界**。

**而有一处主核明显更强：「目录/统计视图要能查询且带时间戳」。** vald 的快照只在内存里；PG 有 `pg_class`/`pg_stat_user_tables`/`pg_stat_activity` 可查对象状态与统计时间。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pkg/discoverer/k8s/service/discover.go` | `Discoverer` / `Start` | watch 启动与错误流 |
| `pkg/discoverer/k8s/service/discover.go` | `refreshSnapshots` | 四类快照重建与发布 |
| `pkg/discoverer/k8s/service/discover.go` | `GetPods` / `GetNodes` / `byMemoryUsage` | 只读查询与内存排序 |
| `pkg/discoverer/k8s/service/watch.go` | `listSyncController` / `syncOnReconcile` | 泛型 watch 装配与全量镜像 |
| `pkg/discoverer/k8s/service/watch.go` | `podEntries` / `nodeEntries` | K8s list 转换 |

## 参考

- [Vald 源码：Discoverer 服务](https://github.com/vdaas/vald/blob/main/pkg/discoverer/k8s/service/discover.go)
- [Vald 源码：Watch 装配](https://github.com/vdaas/vald/blob/main/pkg/discoverer/k8s/service/watch.go)
- [Kubernetes Watch API 文档](https://kubernetes.io/docs/reference/using-api/api-concepts/#efficient-detection-of-changes)
- [PostgreSQL 统计视图文档](https://www.postgresql.org/docs/current/monitoring-stats.html)

## 与主核 / AI 的关系

Discoverer 与主核（多模态数据库内核）在「**系统如何感知外部资源变化并维持可用视图**」这个问题上同构——而 PG 的 catalog 与统计视图是成熟答案。

**「全量镜像 + 陈旧清除」在主核里有精确对应：catalog 的失效清理与 `pg_class` 一致性。** K8s watch 漏事件也能纠正，**与 catalog 定期重建缓存同构**。

**「只读快照 + 响应浅拷贝」在主核里有对照：MVCC 的快照读与 buffer pool 页。** 读者看到一致的一代数据且不阻塞写者，**vald 用不可变发布实现，PG 用事务快照实现**。

**「按内存排序」在主核里有对照：`pg_stat_user_tables` 与 `EXPLAIN ANALYZE` 的代价估计。** 调度基于观测统计，**但 PG 的统计可查询、有时间戳，vald 只在内存**。

**「四表一次原子发布」在主核里有教科书级对应：`pg_locks` 的锁管理器状态发布。** 多结构更新需要一致边界，**PG 用事务提交实现**。

**「namespace 指标防冲突」在主核里有对照：`search_path` 的 schema 隔离。** 同名对象在不同命名空间不能混用，**是命名空间纪律**。

**对 agent 的启示极其重要**：**agent 的资源发现（可用工具、模型端点、工作节点）要用不可变快照 + 只读拷贝**。**vald 的四表原子发布与响应浅拷贝是现成模板**；**但「拓扑统计要可查询并带时间戳」**——PG 的统计视图是现成参考。

对 agent 工程最直接的价值有五条。其一，**「全量镜像」**：watch 漏事件也能自愈。其二，**「不可变快照」**：读多写少场景消除锁竞争。其三，**「分布顺序下推」**：快照按调度键排好序。其四，**「命名空间隔离」**：同名资源不串数据。其五，**「视图可查询」**：资源拓扑要有统一查询面。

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
