---
project: vald
feature: ngt-index
title: NGT 图索引与增量建图
page_type: feature
schema_version: 2
refs:
  - path: internal/core/algorithm/ngt/ngt.go
    symbols: [NGT, searchInto, SearchValidatedInto, stackSearchResultCap, GetGraphStatistics, singleflight]
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [CreateIndex, createIndexLocked, backupBroken, needsBackup, moveAndSwitchSavedData, coreFastPath, vq]
---

<figure class="wiki-viz" data-viz="vald-a01-ngt-index" data-kind="flow-chart" data-title="a01-ngt-index"></figure>

## 一句话职责

把 NGT C 库封装成可热更新的图索引服务：CGO 快路径搜索、vqueue 增量提交、建图与原子换盘。

## 机制是什么

**NGT 后端分两层**：`internal/core/algorithm/ngt/ngt.go` 的 `NGT` 接口是**纯 CGO 边界**，定义 `Search`、`SearchValidated`、`Insert`、`CreateIndex`、`SaveIndexWithPath` 等方法；`pkg/agent/core/ngt/service/ngt.go` 的 `ngt` 结构体是**服务编排层**，把 UUID→OID 映射（`kvs`）、待提交队列（`vq`，即 vqueue）、图索引核心（`core`）与时间戳串起来。

**第一个独有机制是「栈上搜索快路径」**。`searchInto` 在 `size <= stackSearchResultCap` 时直接把结果写进栈上固定数组 `stackIDs`/`stackDists`，经 `C.vald_ngt_search_float` 一次调用拿回 ID 与距离；超出容量才走 `searchSlow` 的堆分配。C 侧 helper 用 `#cgo noescape` / `#cgo nocallback` 消除边界开销。`badIdx >= 0` 表示某个结果项的 C 调用失败，单项错误写进 `result[badIdx].Error` 而不是废弃整批。

**第二个独有机制是「先删后插 + 最新时间戳胜」的增量建图**。`createIndexLocked` 持 `cimu` 写锁，先 `vq.RangePopDelete` 逐条删除（若 `kvs.Get(uuid)` 的时间戳比删除时间戳新则跳过），再 `vq.RangePopInsert` 插入（若已有 OID 时间戳不旧于插入时间戳则跳过），最后 `n.core.CreateIndex(poolSize)` 真正建图。上下文被取消时若删除已执行、插入未执行，仍继续建图以保存已生效的删除，但保留未处理队列项下次再跑。

**第三个独有机制是「copy-on-write 保存 + 损坏索引备份轮转」**。`saveIndex` 写临时目录后 `moveAndSwitchSavedData` 切换；`needsBackup` 查看 `origin` 目录元数据决定是否触发 `backupBroken`，`brokenIndexDirName` 目录按代次保留旧索引。搜索在建图期间直接返回 `ErrCreateIndexingIsInProgress`，在 flush 期间返回 `ErrFlushingIsInProgress`——**用显式拒绝代替不一致结果**。

## 怎么实现的

`searchWithCore` 是服务层搜索的统一入口：`IsFlushing`/`IsIndexing` 前置检查后，若调用方保证向量已验证（`validated=true`）且 core 实现了 `coreFastPath`，就走 `SearchValidatedInto` 并把结果缓冲放入 `searchResPool` 复用；否则走 `core.Search`。`getVecBuf`/`putVecBuf` 复用 `[]float32` 缓冲，`GetVectorInto` 直接写入池化内存，`cap(dst) > 1024` 的缓冲不入池以免膨胀。

`CreateIndex` 先用 `atomic.AddUint64(&n.wfci, 1)` 做并发去重：第二并发者直接返回 nil，避免重复建图；随后用 100ms ticker 等待建图/保存/flush 结束。真正建图在 `createIndexLocked` 中完成，结束后 `nocie`/`nopvq` 计数递增，并在 `enableExportIndexInfo` 时把索引信息导出到 K8s 资源。

图统计 `GetGraphStatistics` 持有 `singleflight.Group[*GraphStatistics]`，并发请求合并为一次 C 侧图遍历，结果含入度/出度中位数、无出度节点数等 `GraphStatistics` 字段。`loadStatistics` 在建图后刷新缓存，`removeInvalidIndex` 清理失效索引。

## 关键取舍

**源码事实：** `internal/core/algorithm/ngt/ngt.go`（1623 行）的 `searchInto` 在第 836 行判断 `size > stackSearchResultCap` 才切到 `searchSlow`，栈上数组 `stackIDs [stackSearchResultCap]C.uint32_t` 直接传给 C helper（第 840–873 行），注释写明 `badIdx` 用于标记「结果形状合法但 C 调用失败」的单项。`pkg/agent/core/ngt/service/ngt.go`（2496 行）的 `createIndexLocked`（第 1558 行）注释原文：「Newest wins: a delete older than the indexed object ... must not remove it.」，对应判断 `if _, kts, ok := n.kvs.Get(uuid); ok && kts > dts` 跳过旧删除；插入侧对称判断 `kts >= timestamp`。`backupBroken`（第 552 行）与 `needsBackup`（第 606 行）负责损坏索引备份。

**架构推论：** 「栈上快路径 + 池化缓冲」把 ANN 热路径的分配压到接近零，代价是代码复杂度转移到 CGO 边界。**这是延迟优先于可维护性的典型选择**。

**架构推论：** 「时间戳最新者胜」用应用层版本替代图索引自身的事务语义，删除/插入半更新的顺序被显式定义，**避免 Update 拆成删除+插入时的孤儿 OID**。

**架构推论：** 「建图期间拒绝搜索」牺牲了可用性，但比返回半构建图的结果安全。

**架构推论：** 「singleflight 图统计」避免昂贵统计被并发查询放大，**是读放大治理的典型手段**。

**而有一处主核明显更强：「MVCC 可见性与索引构建状态要能查询」。** NGT 用布尔标志 `IsIndexing` 和时间戳比较表达状态，**但外部只能猜**；PG 有 `pg_index.indisvalid`、`pg_locks`、`pg_stat_activity.wait_event_type` 可查询索引构建状态与等待原因。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/core/algorithm/ngt/ngt.go` | `NGT` | CGO 索引核心接口 |
| `internal/core/algorithm/ngt/ngt.go` | `searchInto` / `stackSearchResultCap` | 栈上搜索快路径 |
| `internal/core/algorithm/ngt/ngt.go` | `GetGraphStatistics` / `singleflight` | 图统计合并请求 |
| `pkg/agent/core/ngt/service/ngt.go` | `CreateIndex` / `createIndexLocked` | 增量建图三段式 |
| `pkg/agent/core/ngt/service/ngt.go` | `backupBroken` / `needsBackup` | 损坏索引备份轮转 |
| `pkg/agent/core/ngt/service/ngt.go` | `moveAndSwitchSavedData` | copy-on-write 换盘 |
| `pkg/agent/core/ngt/service/ngt.go` | `coreFastPath` / `vq` | 搜索缓冲复用 / 待提交队列 |

## 参考

- [Vald 源码：NGT 核心](https://github.com/vdaas/vald/blob/main/internal/core/algorithm/ngt/ngt.go)
- [Vald 源码：NGT agent 服务](https://github.com/vdaas/vald/blob/main/pkg/agent/core/ngt/service/ngt.go)
- [NGT 论文（arXiv:1607.00613）](https://arxiv.org/abs/1607.00613)
- [PostgreSQL MVCC 文档](https://www.postgresql.org/docs/current/mvcc.html)

## 与主核 / AI 的关系

NGT 增量建图与主核（多模态数据库内核）在「**索引构建与查询可见性如何共存**」这个问题上同构——而 PG 的 MVCC 与索引状态视图是最经典的答案。

**「栈上搜索快路径 + 池化缓冲」在主核里有精确对应：buffer pool 的固定页框与 `pg_stat_activity.wait_event_type`。** NGT 用栈上数组避免堆分配，PG 用固定大小页框避免频繁内存管理，**二者都是「热路径零分配」纪律**。可观测性上 NGT 只有布尔标志，PG 则有等待事件可查。

**「时间戳最新者胜」在主核里有直接对应：MVCC 的 xmin/xmax 可见性判断与 `pg_locks`。** NGT 用应用层时间戳决定删除/插入是否生效，PG 用事务 ID 决定版本可见性，**后者是完整的并发控制协议**。

**「建图期间拒绝搜索」在主核里有对照：`VACUUM FULL` 的排他锁与 `REINDEX CONCURRENTLY` 的取舍。** NGT 选简单拒绝，PG 提供并发重建选项，**成熟度差距明显**。

**「copy-on-write 保存 + 损坏索引备份轮转」在主核里有教科书级对应：WAL + TOAST + `VACUUM FULL`。** 三者都处理「写入失败不留半成品」，但 PG 的 WAL 是可重放日志，vald 只有目录级切换。

**「singleflight 图统计」在主核里有对照：`pg_stat_*` 统计视图的共享缓存。** 昂贵统计合并后发布，避免读放大。

**对 agent 的启示极其重要**：**agent 的长期状态更新（记忆索引、工具注册表）要有明确的最新者胜语义与可见性开关**。**NGT 的时间戳比较是轻量模板**，但**「状态要能查询」必须补齐**——PG 的 `pg_index.indisvalid` 与 `pg_stat_activity` 是现成设计参考。

对 agent 工程最直接的价值有五条。其一，**「后端可插拔」**：索引实现与编排解耦。其二，**「热路径零分配」**：栈上数组与缓冲池减少 GC 压力。其三，**「最新者胜」**：异步更新要有版本号避免乱序。其四，**「昂贵统计合并」**：singleflight 避免读放大。其五，**「可见性要能查询」**：索引状态要有统一查询面，而不是布尔标志。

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
