---
project: faiss
feature: gpu-index
title: GPU IVFPQ 与预计算表
page_type: feature
schema_version: 1
refs:
  - path: faiss/gpu/GpuIndexIVFPQ.cu
    symbols: [GpuIndexIVFPQ, verifyPQSettings_, setPrecomputedCodes, copyFrom]
  - path: faiss/gpu/impl/IVFPQ.cu
    symbols: [IVFPQ, precomputedCodes_, searchImpl_]
---
## 一句话职责

把 IVFPQ 搬到 GPU：用设备张量存倒排码与质心，用预计算距离表把 PQ 扫描化成查表累加，并在构造期校验显存与位宽约束。

## 机制是什么

**GPU 版 IVFPQ 不是简单移植，而是重新约束了可用配置。** `GpuIndexIVFPQ` 有三个构造函数：从 CPU `IndexIVFPQ` 拷贝（`copyFrom`）、从维度/nlist/M/nbits 新建、从外部粗量化器新建。每个都把 `pq(dims, subQuantizers, bitsPerCode)`、`ivfpqConfig_`、`usePrecomputedTables_` 存好，然后调 `verifyPQSettings_()`。**「约束前置」是 GPU 路径的第一原则**——因为设备资源有限且错误代价高。

`verifyPQSettings_()`（544 行）列出一长串限制：`nlist > 0`；cuVS 路径要求 `bitsPerCode_ ∈ [4,8]` 且 `bitsPerCode_ * subQuantizers_ % 8 == 0`；非 cuVS 路径按 `interleavedLayout` 分别要求 nbits ∈ {4,5,6,8} 或 nbits == 8；`IVFPQ::isSupportedPQCodeLength(subQuantizers_)` 校验码长；`d % subQuantizers_ == 0` 校验整除；最关键是共享内存预算：`requiredSmemSize = lookupTableSize * subQuantizers_ * pow2(bitsPerCode_)`（`lookupTableSize` 是 float 或 half），必须 `<= getMaxSharedMemPerBlock(device)`，否则抛带设备号、可用/需要字节数与建议（「Consider useFloat16LookupTables and/or reduce parameters」）的错误。**错误信息本身就是调参指南**。

`copyFrom` 展示 CPU→GPU 的完整搬运：先 `GpuIndexIVF::copyFrom(index)` 拷粗量化器，`index_.reset()` 清旧数据，`pq = index->pq`，把 `subQuantizers_` / `bitsPerCode_` 同步；随后 `FAISS_THROW_IF_NOT_MSG(index->pq.nbits == 8 || interleavedLayout, "GPU: only pq.nbits == 8 is supported")`、`by_residual == true`、`polysemous_ht == 0` 三道断言。再 `setIndex_(...)` 用质心指针创建设备侧索引，`index_->setPrecomputedCodes(quantizer, usePrecomputedTables_)` 建预计算表，最后 `copyInvertedListsFrom(index->invlists)` 把倒排表搬上设备。

## 怎么实现的

**预计算表是 GPU PQ 加速的核心。** `IVFPQ::setPrecomputedCodes(Index* quantizer, bool enable)` 在 `METRIC_INNER_PRODUCT` 时直接打日志返回（「Precomputed codes are not needed…」），L2 时置 `precomputedCodes_ = true` 并调 `precomputeCodes_(quantizer)`；关闭时把 `precomputedCode_` / `precomputedCodeHalf_` 两个 `DeviceTensor` 重置为空。`searchImpl_` 里 `if (precomputedCodes_)` 走查表路径，否则算距离。**「用显存换计算」在 GPU 上尤其划算**，因为预计算表能放进共享内存。

`appendVectors_` 展示 GPU 编码流水线：先把残差 reshape 成 `(vec, M, dsub)` 再 `runTransposeAny` 转成 `(M, vec, dsub)`，对每个 subQ 用 `runL2Distance` 在 `pqCentroidsMiddleCode_[subQ]` 与 `residualsTranspose[subQ]` 间找 top-1，把 `idx_t` 索引转成 `uint8_t`（注释「restricted to <= 8 bits per code」）——**批量子空间最近质心搜索在 GPU 上是并行的，转置是为了让每个 subQ 成为独立 batch**。

`setPrecomputedCodes(bool enable)` 是 `GpuIndexIVFPQ` 的公开旋钮：改 `usePrecomputedTables_`，若 `index_` 已存在则 `index_->setPrecomputedCodes(quantizer, enable)`，然后 `verifyPQSettings_()` 重新校验——**运行期切模式也必须重新过约束检查**。`copyTo` 反向搬回 CPU 时重建 `ArrayInvertedLists`、回填 `pq.centroids`、若 `usePrecomputedTables_` 则 `index->precompute_table()`——**双向转换都保持语义一致**。

## 关键取舍

**源码事实：** `faiss/gpu/GpuIndexIVFPQ.cu`（623 行）的 `verifyPQSettings_` 校验 `nlist > 0`、nbits 集合、`d % subQuantizers_ == 0`、`requiredSmemSize = lookupTableSize * subQuantizers_ * pow2(bitsPerCode_) <= getMaxSharedMemPerBlock`，错误信息建议「useFloat16LookupTables and/or reduce parameters」；`copyFrom` 要求 `by_residual == true`、`polysemous_ht == 0`、`nbits == 8 或 interleavedLayout`，依次 `setIndex_` / `setPrecomputedCodes` / `copyInvertedListsFrom`；`faiss/gpu/impl/IVFPQ.cu`（740 行）的 `setPrecomputedCodes` 在 IP metric 下直接返回，`appendVectors_` 用 `runTransposeAny` 把残差转成 `(M, vec, dsub)` 后逐 subQ `runL2Distance`。

**架构推论：** 「构造期全量校验」把 GPU 的不可恢复错误变成可读的异常——**资源约束必须前置**。

**架构推论：** 「用共享内存预算反推可用配置」让预计算表成为可调旋钮，但把调参负担部分转给用户。

**架构推论：** 「copyFrom 只支持有限配置」说明 GPU 路径是 CPU 语义的子集——**跨后端能力不对称是常态**。

**架构推论：** 「双向 copy 保持预计算表一致」让 CPU/GPU 可互操作，`copyTo` 重新 `precompute_table()`——**转换函数必须双向验证**。

**而有一处主核明显更强：「资源预算与执行路径要能被查询」。** faiss 的显存预算在构造期检查一次，运行期看不到当前占用；主核有 `pg_settings` 的 `work_mem` / `shared_buffers`、`pg_stat_activity.wait_event_type` 与 `EXPLAIN ANALYZE` 的实际内存/耗时——**「用了多少资源、卡在哪」在主核是可观测的**。

对 agent 工程最直接的价值有五条。其一，**约束前置**：构造期校验资源，别等到运行期崩。其二，**错误信息当指南**：告诉用户怎么调参数。其三，**能力不对称要显式**：GPU 是 CPU 的子集就明说。其四，**双向转换保持语义**：copy 回去也要重建派生结构。其五，**资源可观测**：agent 的加速路径要能报告预算与实际占用。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `faiss/gpu/GpuIndexIVFPQ.cu` | `GpuIndexIVFPQ` | GPU IVFPQ 包装（623 行） |
| `faiss/gpu/GpuIndexIVFPQ.cu` | `verifyPQSettings_` | 构造期资源/位宽校验 |
| `faiss/gpu/GpuIndexIVFPQ.cu` | `copyFrom` / `setPrecomputedCodes` | CPU↔GPU 搬运与旋钮 |
| `faiss/gpu/impl/IVFPQ.cu` | `IVFPQ` | 设备侧 IVFPQ（740 行） |
| `faiss/gpu/impl/IVFPQ.cu` | `precomputedCodes_` | 预计算表开关 |
| `faiss/gpu/impl/IVFPQ.cu` | `appendVectors_` | 批量子空间编码 |

## 参考

- [faiss 源码：GpuIndexIVFPQ.cu](https://github.com/facebookresearch/faiss/blob/main/faiss/gpu/GpuIndexIVFPQ.cu)
- [faiss 源码：IVFPQ.cu](https://github.com/facebookresearch/faiss/blob/main/faiss/gpu/impl/IVFPQ.cu)
- [faiss GPU 文档](https://github.com/facebookresearch/faiss/wiki/Faiss-on-the-GPU)
- [PostgreSQL 资源消耗参数文档](https://www.postgresql.org/docs/current/runtime-config-resource.html)

## 与主核 / AI 的关系

faiss 的 GPU 路径与主核（多模态数据库内核 `engine/db/`）在「**加速后端必须受资源预算约束，且能力是主路径的子集**」这个问题上同构——主核有 `vec_bench` / `graph_bench` 对照基准与分层门禁。

**「verifyPQSettings_ 构造期校验」对应主核的 -Werror 编译门禁**：主核用 `-Wall -Wextra -Werror` 把问题挡在编译期，faiss 用构造期异常把 GPU 配置错误挡在运行期——**都是「早失败、给可读错误」**。

**「共享内存预算反推配置」对应主核的 `work_mem` / `maintenance_work_mem`**：都是给执行引擎的资源上限。主核通过 `pg_settings` 可查询当前值与来源，faiss 只在构造时算一次——**可观测性主核更强**。

**「GPU 是 CPU 子集（by_residual/polysemous 限制）」对应主核的模态隔离纪律**：`engine/db/src/modalities/` 各模态能力不同、禁止互相 include；faiss 的 `copyFrom` 只接受有限配置，把差异显式化。

**「预计算表用显存换计算」对应主核的 buffer pool**：都是用内存换 IO/计算，主核有 `pg_stat_io` 与命中率统计，faiss 没有等价指标。

对 agent 工程最直接的价值有五条。其一，**约束前置**：构造期校验资源。其二，**错误信息给调参建议**。其三，**能力不对称显式化**。其四，**双向转换保持派生结构一致**。其五，**资源占用可观测**：agent 的加速路径要能报告预算与实际使用。
