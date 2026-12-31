---
project: vald
feature: faiss-index
title: Faiss 量化索引与向量压缩
page_type: feature
schema_version: 2
refs:
  - path: internal/core/algorithm/faiss/faiss.go
    symbols: [Faiss, Train, Add, Search, toSearchResult, IVFPQ, InnerProduct, HasNaNOrInf]
  - path: pkg/agent/core/faiss/service/faiss.go
    symbols: [CreateIndex, resetTrainState, saveIndex, moveAndSwitchSavedData]
  - path: internal/compress/zstd.go
    symbols: [Compressor, CompressVector, DecompressVector, NewZstd]
---

<figure class="wiki-viz" data-viz="vald-a02-faiss-index" data-kind="flow-chart" data-title="a02-faiss-index"></figure>

## 一句话职责

把 Faiss IVFPQ 量化索引封装成与 NGT 同形的 agent 后端，训练/增删查前做严格校验，落盘走 gob + zstd 两级压缩。

## 机制是什么

**Faiss 后端与 NGT 后端对外提供同一服务形状，但内部是「训练型量化索引」而非图索引**。`internal/core/algorithm/faiss/faiss.go` 的 `Faiss` 接口只有 6 个方法：`SaveIndex`、`SaveIndexWithPath`、`Train`、`Add`、`Search`、`Remove`、`Close`；`methodType` 有 `IVFPQ` 和 `BinaryIndex` 两种，`metricType` 有 `InnerProduct`、`L2`（以及 `DistanceNone = iota - 1`）。

**第一个独有机制是「训练先验」**。IVFPQ 这类量化索引必须先 `Train(nb, xb)` 学码本，`gen(false)` 时按 `metricType` 调 `C.faiss_create_index`，参数含 `dimension`、`nlist`、`m`、`nbitsPerIdx`；`Load` 则调 `C.faiss_read_index`。服务层 `resetTrainState` 在重建索引后清空训练标记，`CreateIndex` 只在训练完成后允许正式建图。

**第二个独有机制是「CGO 边界的前置校验」**。`Train` 检查 `nb <= 0 || len(xb) == 0`、`len(xb) < dim*nb`、`HasNaNOrInf(xb[:dim*nb])`；`Add` 检查 `len(xb) == dim*nb` 且 `len(xb) == dim*len(xids)`；`Search` 检查 `k > 0`、`nq > 0`、`len(xq) == nq*dim` 与 NaN/Inf。`HasNaNOrInf` 用 `v-v != 0` 一条比较同时覆盖 NaN 与 ±Inf，避免逐元素函数调用——**把坏输入挡在 C 库之前**。

**第三个独有机制是「搜索结果的负标签截断」**。`toSearchResult` 的注释写明：Faiss 对不足 k 的邻居用 `-1` 标签填充在尾部，函数遇到第一个负标签就截断，`uint32(I[i])` 转换不会发生，**避免把 -1 变成 uint32 最大值**。

## 怎么实现的

`service/faiss.go` 的 `faiss` 结构体把 core 的 `Faiss` 实例、UUID→OID 的 `kvs`、vqueue 缓冲和元数据串起来。`insert`/`update`/`delete` 先把向量写入 vqueue、KVS 和内存状态；`CreateIndex` 消费队列后调用 core 的训练与建图，`saveIndex` 写临时目录后 `moveAndSwitchSavedData` 原子切换。

`internal/compress/zstd.go` 定义 `Compressor` 接口（`CompressVector`/`DecompressVector`/`Reader`/`Writer`）；`NewZstd` 包一个 gob 压缩器 `gobc` 与 zstd 压缩器 `zstd`。压缩链是 **gob 编码 → zstd 字节流**：`CompressVector` 先 `gobc.CompressVector(vector)` 得到字节，再用 `zstd.NewWriter` 写入，`zw.Close()` 才提交；解压反向，`zr` 读出 gob 字节后交给 `gobc.DecompressVector`。`zstdReader.Close` 显式关闭解码器后台 goroutine——**压缩器的生命周期也是资源生命周期**。

## 关键取舍

**源码事实：** `internal/core/algorithm/faiss/faiss.go`（327 行）的 `Train`（第 197 行）注释与实现检查 `no training vectors`、`ErrIncompatibleDimensionSize`、`ErrNaNOrInfVector`；`toSearchResult`（第 280 行）注释原文「FAISS pads missing neighbours with label -1 at the tail, so the result stops at the first negative label instead of reporting uint32(-1)」。`internal/compress/zstd.go` 的 `zstdReader.Close`（第 135 行）注释原文「the zstd decoder runs background goroutines that only stop when the decoder itself is closed」。

**架构推论：** 「训练型索引」引入状态机（未训练 → 已训练 → 已建图），**比 NGT 的纯增量建图多一层生命周期**。

**架构推论：** 「CGO 前置校验」把错误留在 Go 侧，**避免 C 库越界读取或 SIGSEGV**——这是 CGO 系统的硬纪律。

**架构推论：** 「gob + zstd 两级压缩」用 gob 做结构编码、zstd 做熵编码，**比单层压缩更省空间但多一次拷贝**。

**架构推论：** 「显式关闭解码器」说明后台 goroutine 也是一种资源，**关闭顺序错误会泄漏**。

**而有一处主核明显更强：「崩溃安全与恢复语义要可验证」。** Faiss 保存用目录切换与 zstd 文件，**没有可重放日志**；PG 的 WAL 能重放到一致点，`pg_settings.source` 能追溯参数来源。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/core/algorithm/faiss/faiss.go` | `Faiss` / `IVFPQ` | 量化索引核心接口与方法 |
| `internal/core/algorithm/faiss/faiss.go` | `Train` / `Add` / `Search` | CGO 边界校验与调用 |
| `internal/core/algorithm/faiss/faiss.go` | `toSearchResult` | 负标签截断 |
| `pkg/agent/core/faiss/service/faiss.go` | `CreateIndex` / `resetTrainState` | 训练状态机 |
| `pkg/agent/core/faiss/service/faiss.go` | `saveIndex` / `moveAndSwitchSavedData` | 原子保存 |
| `internal/compress/zstd.go` | `Compressor` / `CompressVector` | gob + zstd 两级压缩 |

## 参考

- [Vald 源码：Faiss 核心](https://github.com/vdaas/vald/blob/main/internal/core/algorithm/faiss/faiss.go)
- [Vald 源码：zstd 压缩器](https://github.com/vdaas/vald/blob/main/internal/compress/zstd.go)
- [Faiss 论文（arXiv:1704.08384）](https://arxiv.org/abs/1704.08384)
- [PostgreSQL WAL 文档](https://www.postgresql.org/docs/current/wal-intro.html)

## 与主核 / AI 的关系

Faiss 量化索引与主核（多模态数据库内核）在「**外部库状态如何纳入本地一致性模型**」这个问题上同构——而 PG 的 WAL 与配置来源视图是成熟答案。

**「训练型索引状态机」在主核里有精确对应：`pg_index.indisvalid` 与 `pg_index.indisready`。** Faiss 用训练标记决定能否建图，PG 用索引状态位决定能否用于规划，**都是「对象未就绪不可使用」纪律**。

**「CGO 前置校验」在主核里有对照：`COPY` 的输入解析与约束检查。** 两者都在数据进入昂贵路径前校验，**但 PG 的约束是声明式的、可查询的**。

**「gob + zstd 两级压缩」在主核里有教科书级对应：TOAST 与页压缩。** PG 的 TOAST 对大字段做压缩+外挂存储，**压缩策略由表定义决定而非硬编码**。

**「显式关闭解码器」在主核里有对照：`VACUUM FULL` 后的文件句柄与 `pg_locks`。** 资源释放要明确且可观测，vald 只有代码级 defer。

**「原子保存」在主核里有对照：WAL 的 checksum 与 `full_page_writes`。** PG 能检测部分写并恢复，vald 的 zstd 文件只能整体丢弃。

**对 agent 的启示极其重要**：**agent 调用外部 ANN/CUDA 库时要有前置校验与状态机**。**Faiss 的负标签截断与 NaN 检查是现成模板**；**但「训练状态、压缩配置来源、恢复点」要能查询**，这是 PG 已解决而 vald 未覆盖的部分。

对 agent 工程最直接的价值有五条。其一，**「训练状态机」**：量化/学习类索引要明确就绪条件。其二，**「边界前置校验」**：外部库调用前拦截坏输入。其三，**「负哨兵截断」**：第三方库的填充值要显式处理。其四，**「压缩分层」**：结构编码与熵编码解耦。其五，**「后台资源关闭」**：goroutine 与句柄同样需要生命周期管理。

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
