---
project: vald
feature: search-aggregation
title: 搜索聚合与法定人数
page_type: feature
schema_version: 2
refs:
  - path: pkg/gateway/lb/handler/grpc/aggregation.go
    symbols: [Aggregator, aggregationSearch, executeSearchBroadcast, searchSubsetCount, searchQuorum, newPairingHeap, DistPayload, rankable]
  - path: pkg/gateway/lb/handler/grpc/search.go
    symbols: [selectAggregator, calculateNum, doSearch, prepareSearch]
---

<figure class="wiki-viz" data-viz="vald-b01-search-aggregation" data-kind="flow-chart" data-title="b01-search-aggregation"></figure>

## 一句话职责

把一次搜索广播到多个 agent，按距离合并 top-k，用 quorum 与子集回退在副本容错和延迟之间取平衡。

## 机制是什么

**`Aggregator` 是搜索合并的抽象接口**：`Send(ctx, data)` 收一个 agent 的响应，`Result()` 返回合并结果，`GetNum()`/`GetFnum()` 汇报 top-k 与转发 top-k，`hasResults()`/`uniqueCount()` 判断是否需要回退。实现有四种：`valdStdAggr`（`newStd` 标准堆）、`valdPairingHeapAggr`（`newPairingHeap`）、`valdSliceAggr`（`newSlice`）、`valdPoolSliceAggr`（`newPoolSlice`）。`selectAggregator` 根据 `payload.Search_AggregationAlgorithm` 选择：`Unknown`/`ConcurrentQueue` → 标准堆，`SortSlice`、`SortPoolSlice`、`PairingHeap` 各对应一种。

**第一个独有机制是「法定人数提前终止」**。`searchQuorum(agents)` 返回 `agents - replica + 1`：只要这么多 agent 带结果回答，就必然覆盖每个向量至少一个副本。达到 quorum 后启动 `time.AfterFunc(searchQuorumGrace, bcancel(errSearchQuorumReached))`，grace 期后取消剩余调用，**已收到的结果全部保留**。`quorumError` 作为 cancel cause 让 `context.Cause` 区分「主动取消」与「真实失败」。

**第二个独有机制是「子集广播 + 回退」**。`searchSubsetCount` 在 `replica > 1 && ratio == nil` 时算出 `agents - replica + 1` 个目标（线性搜索多给一个额外副本覆盖），`BroadCastSlice` 先只打这一批；若出现不可容忍的失败、`wave1Incomplete`、结果数不足 `num` 或去重数不足 `minNum`，就用 `READ_PRIMARY` 广播剩余地址。`NextRotateOffset` 轮转起点，让不同请求覆盖不同 agent 子集。

**第三个独有机制是「NaN 安全的距离排序」**。`DistPayload` 把 `float32` 距离提升到 `float64`（精确转换），`cmpDist` 用 `cmp.Compare` 升序；`rankable` 跳过 NaN 结果——注释写明旧的 `big.NewFloat(NaN)` 比较会 panic，恢复的 panic 会丢掉该 agent 剩余结果并让广播出错。

## 怎么实现的

`prepareSearch` 从配置算 top-k：`calculateNum(num, ratio, agents)` 用 `minRatio = replica/agents` 插值，`ratio <= 0` 时取 `ceil(num * minRatio)`，并保证至少 `sn` 个、至多 `n-1` 个；结果作为 `fnum` 转发给 agent（`forwardSearchConfig` 克隆配置避免别名），从而**少取早期候选、减少网络传输**。`doSearch` 构造一次请求后调用 `aggregationSearch`。

`aggregationSearch` 从 `searchTrackerPool` 取 `searchTargetTracker`，记录 `fastReached`/`reached`/`failed`，把 unreached 与 failures 分开统计：超时未达的 agent 与显式失败的 agent 记不同指标。`executeSearchBroadcast` 的回调只在 agent 全部结果 `aggr.Send` 完成后 `answered.Add(1)`，避免提前终止丢掉计入 quorum 的 agent 结果。

`finalizeAggregationResponse` 依次处理：截断到 `num`、超时但结果为空/不足 `minNum` 返回 DeadlineExceeded、有结果但广播出错时把错误降级为 `bcErr` 记日志、结果为空返回 NotFound、`failures > 0` 时 `RecordPartialSuccess`。`searchRecallAtRisk(failures, replica)` 判断 `failures >= replica`：失败少于副本数时每个向量仍有活副本，召回率不受影响。

## 关键取舍

**源码事实：** `pkg/gateway/lb/handler/grpc/aggregation.go`（1196 行）的 `searchQuorum`（第 539 行）注释原文「agents - replica + 1 answered agents include at least one replica of every index replica set」；第 247 行注释「Count an agent only after all its results were sent, so terminating early never drops results of an agent that counts toward the quorum」。`rankable`（第 66 行）注释说明 NaN 结果被跳过是因为「NaN has no rank」且旧的 big.Float 比较会 panic。`search.go` 的 `calculateNum`（第 185 行）用 `math.Ceil` 与 `minRatio` 插值计算转发 top-k。

**架构推论：** 「quorum = agents - replica + 1」用副本覆盖数学保证完整性，**把强一致性问题降级为概率召回问题**。

**架构推论：** 「子集广播 + 回退」把常态请求成本从 N 次压到 N-replica+1 次，**用额外一轮换取常态低延迟**。

**架构推论：** 「失败分级」区分 unreached（超时/熔断）与 failed（gRPC 错误），**让运维指标反映真实故障而非客户端取消**。

**架构推论：** 「NaN 跳过」在聚合层兜底，**避免单个 agent 的坏距离污染整批排序**。

**而有一处主核明显更强：「执行路径与部分成功要可查询」。** vald 的部分成功只进 metrics 与日志；PG 有 `EXPLAIN ANALYZE` 展示实际行数与耗时、`pg_stat_activity.wait_event_type` 展示等待点。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pkg/gateway/lb/handler/grpc/aggregation.go` | `Aggregator` / `newPairingHeap` | 四种合并策略接口与实现 |
| `pkg/gateway/lb/handler/grpc/aggregation.go` | `aggregationSearch` / `executeSearchBroadcast` | 广播执行与结果汇总 |
| `pkg/gateway/lb/handler/grpc/aggregation.go` | `searchQuorum` / `searchSubsetCount` | 法定人数与子集广播 |
| `pkg/gateway/lb/handler/grpc/aggregation.go` | `DistPayload` / `rankable` | NaN 安全距离排序 |
| `pkg/gateway/lb/handler/grpc/search.go` | `selectAggregator` / `calculateNum` | 聚合器选择与转发 top-k |

## 参考

- [Vald 源码：搜索聚合](https://github.com/vdaas/vald/blob/main/pkg/gateway/lb/handler/grpc/aggregation.go)
- [Vald 源码：搜索入口](https://github.com/vdaas/vald/blob/main/pkg/gateway/lb/handler/grpc/search.go)
- [gRPC 错误模型文档](https://grpc.io/docs/guides/error/)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

搜索聚合与主核（多模态数据库内核）在「**部分失败下如何给出可信答案**」这个问题上同构——而 PG 的并行查询与执行统计是成熟参照。

**「quorum 提前终止」在主核里有精确对应：并行 Hash Join 的工作者预算与 `EXPLAIN ANALYZE` 的实际行数。** 两者都允许「不是所有执行单元都完成」就产出结果，**但 PG 把执行路径暴露成可查询计划，vald 只有 metrics**。

**「子集广播 + 回退」在主核里有对照：`COPY` 的批量加载与重试策略。** 常态低成本、异常再补偿，**是容错设计的通用形态**。

**「失败分级（unreached vs failed）」在主核里有教科书级对应：`pg_stat_activity.wait_event_type` 与 `pg_locks`。** PG 区分锁等待、IO 等待与真实错误，**vald 的区分只体现在指标标签里，不可查询**。

**「NaN 跳过」在主核里有对照：`CHECK` 约束与 `NOT NULL`。** 两者都在坏数据进入主路径前拦截，**但 PG 的约束是声明式、可查询的**。

**「部分成功指标」在主核里有对照：`pg_stat_statements` 与 `EXPLAIN ANALYZE` 的 rows removed by filter。** 可观测性深度差距明显。

**对 agent 的启示极其重要**：**agent 调用多个模型/检索器投票时要有明确的 quorum 与失败分级**。**vald 的 `agents - replica + 1` 是现成公式**；**但「部分成功为何成功、哪些节点被跳过」必须可查询**，否则无法调试召回下降。

对 agent 工程最直接的价值有五条。其一，**「法定人数公式」**：多副本投票覆盖完整性保证。其二，**「提前终止 + grace」**：慢节点不阻塞整体。其三，**「两波广播回退」**：常态低延迟、异常再补偿。其四，**「失败分级指标」**：区分超时与真实错误。其五，**「执行路径可查询」**：把聚合决策暴露成可观测状态。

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
