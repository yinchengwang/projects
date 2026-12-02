---
project: vald
feature: faiss-index
title: Faiss 量化索引与向量压缩
page_type: feature
schema_version: 1
refs:
  - path: internal/core/algorithm/faiss/faiss.go
    symbols: [Faiss, Train, Add, Search, toSearchResult, IVFPQ, InnerProduct, HasNaNOrInf]
  - path: pkg/agent/core/faiss/service/faiss.go
    symbols: [CreateIndex, resetTrainState, saveIndex, moveAndSwitchSavedData]
  - path: internal/compress/zstd.go
    symbols: [Compressor, CompressVector, DecompressVector, NewZstd]
---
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
