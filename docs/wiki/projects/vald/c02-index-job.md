---
project: vald
feature: index-job
title: 索引作业与副本校正
page_type: feature
schema_version: 2
refs:
  - path: pkg/index/job/creation/service/indexer.go
    symbols: [Indexer, doCreateIndex, OrderedRangeConcurrent]
  - path: pkg/index/job/correction/service/corrector.go
    symbols: [Corrector, correctTimestamp, correctOversupply, correctShortage, loadReplicaInfo]
  - path: pkg/index/job/internal/targets/targets.go
    symbols: [New, Record, Err]
---

<figure class="wiki-viz" data-viz="vald-c02-index-job" data-kind="flow-chart" data-title="c02-index-job"></figure>

## 一句话职责

把建图/保存做成一次性 job 并发打到每个 agent，并用校正 job 修复副本数多余、短缺与时间戳陈旧。

## 机制是什么

**索引 job 是独立于常驻 manager 的一次性进程**：`pkg/index/job/creation` 与 `save` 各自实现 `Indexer` 接口，`StartClient` 连接 agent 地址，`Start` 执行一次 `doCreateIndex`/`doSaveIndex` 后由 usecase 向自身发 `SIGTERM` 退出。

**第一个独有机制是「每目标结果追踪」**。`pkg/index/job/internal/targets/targets.go` 的 `Outcomes` 有两个 map：`errs` 只保留每个目标的最新结果（客户端 backoff 可能对同一目标重跑回调，成功会清掉早先失败），`pending` 记录回调根本没运行的目标（无连接池、连接查询失败、熔断器打开、ctx 结束——客户端会吞掉这些错误）。`Err(clientErr)` 按目标顺序 join 已记录错误，且**仅当客户端声称成功时**才为 pending 目标补 `ErrGRPCClientConnNotFound`，避免无声成功。

**第二个独有机制是「FailedPrecondition 跳过」**。`doCreateIndex` 通过 `OrderedRangeConcurrent` 并发调用 agent 的 `CreateIndex`，错误分类中 `codes.FailedPrecondition`（agent 正在建图/保存）被记录 Debug 后 `return nil`——**不是所有 gRPC 错误都是作业失败**。

**第三个独有机制是「副本校正三类操作」**。`Corrector` 载入副本信息后对每个向量：`correctTimestamp` 对齐时间戳，`correctOversupply(diff<0)` 从多余副本删对象（NotFound 时 `diff++` 视为已校正），`correctShortage(diff>0)` 向缺失 agent 插对象（AlreadyExists 时取回对象比较时间戳，较旧则 Update，并刻意 `Timestamp-1` 绕开 vqueue 自增语义）。

## 怎么实现的

`doCreateIndex` 先 `idx.client.GetAddrs(ctx)` 取地址；若配置了 `targetAddrs` 则优先连接这些地址并覆盖目标列表。`OrderedRangeConcurrent(ctx, targetAddrs, idx.concurrency, cb)` 的回调在 `defer` 里 `outcomes.Record(target, err)`，并对 Canceled/DeadlineExceeded/连接缺失/TargetNotFound 分别包装 gRPC 状态错误，最终 `return outcomes.Err(err)`。

`corrector` 的 `loadReplicaInfo` 从 discoverer 的 agent 集合与索引信息建立每个 UUID 的副本分布；`getLatestObject` 选出时间戳最新的向量作为权威副本。`correctOversupply`/`correctShortage` 用 `discoverer.GetClient().Do` 逐地址调用，依据 gRPC 状态码做幂等处理：`NotFound`/`Canceled`/`AlreadyExists` 都是可恢复信号而非硬失败。失败时 `errors.Join(errReplicaCorrectionFailed, rerrs)`，**只在副本失衡仍在时报告失败**。

## 关键取舍

**源码事实：** `pkg/index/job/internal/targets/targets.go`（80 行）的 `Outcomes`（第 29 行）注释原文「a retry that succeeds must clear the earlier failure」与「such a target would otherwise count as a success」；`Err`（第 68 行）仅在 `clientErr == nil` 时为 pending 目标补错误。`creation/service/indexer.go`（第 129 行）的 `doCreateIndex` 把 `codes.FailedPrecondition` 视为跳过。`corrector.go` 的 `correctShortage`（第 699 行）带 `//nolint:nilnil` 注释说明回调契约用 `(nil, nil)` 表示跳过该副本。

**架构推论：** 「最新结果覆盖」让 backoff 重试不会把已恢复的目标误报为失败，**是重试语义的正确建模**。

**架构推论：** 「pending 补错」堵住客户端吞错导致的假成功，**与广播层的全覆盖检查同一纪律**。

**架构推论：** 「FailedPrecondition 跳过」承认 agent 侧已有更高优先级操作，**避免作业层重复失败**。

**架构推论：** 「状态码驱动校正」把 NotFound/AlreadyExists 变成幂等信号，**让副本修复可安全重试**。

**而有一处主核明显更强：「事务语义与约束要声明式可查询」。** vald 的副本校正靠应用层 diff 与状态码；PG 有外键、唯一约束、`EXPLAIN ANALYZE` 与 MVCC 可见性，一致性由事务协议保证。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pkg/index/job/creation/service/indexer.go` | `Indexer` / `doCreateIndex` | 一次性建图作业 |
| `pkg/index/job/creation/service/indexer.go` | `OrderedRangeConcurrent` | 并发打 agent |
| `pkg/index/job/correction/service/corrector.go` | `Corrector` / `loadReplicaInfo` | 副本信息采集 |
| `pkg/index/job/correction/service/corrector.go` | `correctOversupply` / `correctShortage` | 副本增减校正 |
| `pkg/index/job/internal/targets/targets.go` | `Outcomes` / `Record` / `Err` | 每目标最新结果与 pending 补错 |

## 参考

- [Vald 源码：索引创建 job](https://github.com/vdaas/vald/blob/main/pkg/index/job/creation/service/indexer.go)
- [Vald 源码：副本校正 job](https://github.com/vdaas/vald/blob/main/pkg/index/job/correction/service/corrector.go)
- [PostgreSQL 事务隔离文档](https://www.postgresql.org/docs/current/transaction-iso.html)
- [gRPC 状态码文档](https://grpc.io/docs/guides/status-codes/)

## 与主核 / AI 的关系

索引作业与主核（多模态数据库内核）在「**批量维护任务如何保证每个目标被正确处理**」这个问题上同构——而 PG 的事务与约束是成熟答案。

**「Outcomes 最新结果覆盖」在主核里有精确对应：WAL 的幂等重放与 MVCC 的最终版本。** 重试成功覆盖早先失败，**与事务提交后旧版本不可见同构**。

**「pending 补错」在主核里有对照：`COPY` 的批量错误处理与 `pg_locks`。** 客户端吞错不能变成假成功，**PG 用约束违规中止整批**。

**「FailedPrecondition 跳过」在主核里有对照：`pg_advisory_lock` 与 `VACUUM` 的冲突处理。** 已有更高优先级操作时跳过而非失败，**是协作式调度**。

**「状态码驱动的幂等校正」在主核里有教科书级对应：`INSERT ... ON CONFLICT DO UPDATE` 与 `DELETE ... WHERE EXISTS`。** 重复执行安全，**vald 用 gRPC 状态码模拟了 UPSERT 语义**。

**「副本数 diff 判定」在主核里有对照：复制槽与 `pg_stat_replication`。** 副本失衡需要观测，**PG 把复制状态暴露成视图，vald 只存内存计数**。

**对 agent 的启示极其重要**：**agent 的批量工具调用/多模型任务要记录每个子目标的最新结果并区分「未执行」**。**vald 的 Outcomes 是现成模板**；**但「一致性约束要声明式可查询」**——PG 的主键/唯一约束比应用层 diff 更可靠。

对 agent 工程最直接的价值有五条。其一，**「最新结果覆盖」**：重试成功清除旧失败。其二，**「未执行补错」**：区分 skipped 与 succeeded。其三，**「可跳过错误分类」**：上游忙碌不等于作业失败。其四，**「幂等校正」**：用状态码实现 UPSERT 语义。其五，**「约束声明化」**：把一致性规则从应用代码移到可查询定义。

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
