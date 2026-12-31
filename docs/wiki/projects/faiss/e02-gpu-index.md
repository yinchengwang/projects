---
project: faiss
feature: gpu-index
title: GPU IVFPQ 与预计算表
page_type: feature
schema_version: 2
refs:
  - path: faiss/gpu/GpuIndexIVFPQ.cu
    symbols: [GpuIndexIVFPQ, verifyPQSettings_, setPrecomputedCodes, copyFrom]
  - path: faiss/gpu/impl/IVFPQ.cu
    symbols: [IVFPQ, precomputedCodes_, searchImpl_]
---

<figure class="wiki-viz" data-viz="faiss-e02-gpu-index" data-kind="flow-chart" data-title="Faiss GPU IVFPQ 与预计算表：共享内存预算、copyFrom 与查表扫描"></figure>

## 一句话职责

把 IVFPQ 搬到 GPU：用设备张量存倒排码与质心，用预计算距离表把 PQ 扫描化成查表累加，并在构造期校验显存与位宽约束。

## 机制是什么

**GPU 版 IVFPQ 不是简单移植，而是重新约束了可用配置。** `GpuIndexIVFPQ` 有三个构造函数：从 CPU `IndexIVFPQ` 拷贝（`copyFrom`）、从维度/nlist/M/nbits 新建、从外部粗量化器新建。每个都把 `pq(dims, subQuantizers, bitsPerCode)`、`ivfpqConfig_`、`usePrecomputedTables_` 存好，然后调 `verifyPQSettings_()`。**「约束前置」是 GPU 路径的第一原则**——因为设备资源有限且错误代价高。

`verifyPQSettings_()`（544 行）列出一长串限制：`nlist > 0`；cuVS 路径要求 `bitsPerCode_ ∈ [4,8]` 且 `bitsPerCode_ * subQuantizers_ % 8 == 0`；非 cuVS 路径按 `interleavedLayout` 分别要求 nbits ∈ {4,5,6,8} 或 nbits == 8；`IVFPQ::isSupportedPQCodeLength(subQuantizers_)` 校验码长；`d % subQuantizers_ == 0` 校验整除；最关键是共享内存预算：`requiredSmemSize = lookupTableSize * subQuantizers_ * pow2(bitsPerCode_)`（`lookupTableSize` 是 float 或 half），必须 `<= getMaxSharedMemPerBlock(device)`，否则抛带设备号、可用/需要字节数与建议（「Consider useFloat16LookupTables and/or reduce parameters」）的错误。**错误信息本身就是调参指南**。

`copyFrom` 展示 CPU→GPU 的完整搬运：先 `GpuIndexIVF::copyFrom(index)` 拷粗量化器，`index_.reset()` 清旧数据，`pq = index->pq`，把 `subQuantizers_` / `bitsPerCode_` 同步；随后 `FAISS_THROW_IF_NOT_MSG(index->pq.nbits == 8 || interleavedLayout, "GPU: only pq.nbits == 8 is supported")`、`by_residual == true`、`polysemous_ht == 0` 三道断言。再 `setIndex_(...)` 用质心指针创建设备侧索引，`index_->setPrecomputedCodes(quantizer, usePrecomputedTables_)` 建预计算表，最后 `copyInvertedListsFrom(index->invlists)` 把倒排表搬上设备。

### 为什么预计算表在 GPU 上划算

PQ 扫描的每个码要查 M 张长度为 ksub 的表再累加 —— 放共享内存里，查表是一句 load 而不是全局内存访问。

### 为什么 IP 不需要预计算表

内积下查询到质心的距离不需要提前算（或算来算去等价），注释 Precomputed codes are not needed for IP。

### 为什么 GPU 版要断言 by_residual

残差模式下 PQ 编码的是「向量减去最近质心」；非残差模式下 GPU 侧没实现 —— 断言把限制说清楚。

## 怎么实现的

**预计算表是 GPU PQ 加速的核心。** `IVFPQ::setPrecomputedCodes(Index* quantizer, bool enable)` 在 `METRIC_INNER_PRODUCT` 时直接打日志返回（「Precomputed codes are not needed…」），L2 时置 `precomputedCodes_ = true` 并调 `precomputeCodes_(quantizer)`；关闭时把 `precomputedCode_` / `precomputedCodeHalf_` 两个 `DeviceTensor` 重置为空。`searchImpl_` 里 `if (precomputedCodes_)` 走查表路径，否则算距离。**「用显存换计算」在 GPU 上尤其划算**，因为预计算表能放进共享内存。

`appendVectors_` 展示 GPU 编码流水线：先把残差 reshape 成 `(vec, M, dsub)` 再 `runTransposeAny` 转成 `(M, vec, dsub)`，对每个 subQ 用 `runL2Distance` 在 `pqCentroidsMiddleCode_[subQ]` 与 `residualsTranspose[subQ]` 间找 top-1，把 `idx_t` 索引转成 `uint8_t`（注释「restricted to <= 8 bits per code」）——**批量子空间最近质心搜索在 GPU 上是并行的，转置是为了让每个 subQ 成为独立 batch**。

`setPrecomputedCodes(bool enable)` 是 `GpuIndexIVFPQ` 的公开旋钮：改 `usePrecomputedTables_`，若 `index_` 已存在则 `index_->setPrecomputedCodes(quantizer, enable)`，然后 `verifyPQSettings_()` 重新校验——**运行期切模式也必须重新过约束检查**。`copyTo` 反向搬回 CPU 时重建 `ArrayInvertedLists`、回填 `pq.centroids`、若 `usePrecomputedTables_` 则 `index->precompute_table()`——**双向转换都保持语义一致**。

### appendVectors_ 的批量

GPU 上的编码是对一批向量并行做的：转置后的每个 subQ 独立跑 runL2Distance 找 top-1 —— M 次并行搜索完成一个码的生成。

### cuVS 分支

cuVS 是另一个 GPU 后端：它的约束是 bitsPerCode 属于 [4,8] 且码长对齐 —— verifyPQSettings_ 按是否走 cuVS 分别检查。

### 错误信息里的建议文案

Consider useFloat16LookupTables and/or reduce parameters —— 把「该怎么改」写进异常信息，减少查文档的时间。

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

## 先讲个场景

### 场景一：把 CPU 索引搬上 GPU

从 IndexIVFPQ 拷贝：copyFrom(index) 先拷粗量化器，再把质心与倒排表搬上设备 —— 一次搬完。

### 场景二：共享内存装不下

预计算表要装进共享内存：requiredSmemSize 超过 getMaxSharedMemPerBlock(device) 就抛错，错误里带设备号与建议（改 Float16 查找表或减小参数）。

### 场景三：内积不需要预计算表

METRIC_INNER_PRODUCT 时 setPrecomputedCodes 直接打日志返回 —— Precomputed codes are not needed for IP。

### 场景四：运行期开关预计算

setPrecomputedCodes(true) 改 usePrecomputedTables_，若 index_ 已存在则调设备侧同名方法，再 verifyPQSettings_ 重新校验。

### 场景五：用 Float16 查找表省共享内存

错误信息里建议 Consider useFloat16LookupTables —— 查找表从 float 换成 half 等于把 requiredSmemSize 砍一半。

### 场景六：cuVS 路径与非 cuVS 路径

verifyPQSettings_ 按是否走 cuVS 分别校验：cuVS 要求 bitsPerCode 在 4 到 8 且码长对齐 8 位边界；非 cuVS 按 interleavedLayout 分两种位宽集合。

### 场景七：拷贝反方向

copyTo 把设备数据搬回 CPU：重建 ArrayInvertedLists、回填 pq.centroids —— 与 copyFrom 对称。

### 场景八：一个 GPU 索引能同时拼多个卡

GpuIndex 也支持分片：多个 GpuIndexIVFPQ 组成分片索引 —— 分片逻辑在上层，与 CPU 版的 IndexShards 一致。

## 数据结构长什么样

### GpuIndexIVFPQ 的字段

pq（ProductQuantizer）、ivfpqConfig_（配置）、usePrecomputedTables_（是否预计算）、subQuantizers_、bitsPerCode_、nlist_ —— 构造时就定下。

### verifyPQSettings_ 的约束

nlist > 0；cuVS 路径：bitsPerCode_ 属于 [4,8] 且 bitsPerCode_ 乘 subQuantizers_ 模 8 为 0；非 cuVS：按 interleavedLayout 要求 nbits 属于 {4,5,6,8} 或 nbits == 8。

### 共享内存预算

requiredSmemSize = lookupTableSize 乘 subQuantizers_ 乘 pow2(bitsPerCode_)（lookupTableSize 是 float 或 half），必须不超过 getMaxSharedMemPerBlock(device)。

### 设备侧索引

index_（设备索引对象）、precomputedCode_ 与 precomputedCodeHalf_ 两个 DeviceTensor —— 预计算表就住在它们里面。

### IVFPQ 的设备成员

precomputedCodes_ 标志、precomputedCode_、precomputedCodeHalf_、centroids 与倒排表设备视图 —— searchImpl_ 按 precomputedCodes_ 选路径。

### pqCentroidsMiddleCode_

appendVectors_ 里用到的子空间质心视图：每个 subQ 一个 —— 转置后的残差与它对位搜索。

### 位宽与码长

bitsPerCode_ 是每码位数，subQuantizers_ 是 M —— 码长受 isSupportedPQCodeLength 校验，特把索引转成 uint8_t 因 <= 8 bits 每码。

### GpuIndexIVF 与 GpuIndex 的继承链

GpuIndexIVFPQ 继承 GpuIndexIVFFlat 风格的类型？实为 GpuIndexIVF：它继承 GpuIndex，GpuIndex 继承 Index —— GPU 索引也是 Index，可以当普通索引用。

### DeviceTensor 的类型

DeviceTensor 有两个变体：float 与 half —— 正好对应 precomputedCode_ 与 precomputedCodeHalf_。

### 倒排表的设备视图

copyInvertedListsFrom 把 CPU 的 invlists 搬到设备 —— 设备侧持有码与 id 的设备视图，searchImpl_ 从它读。

### ivfpqConfig_ 的内容

IVFPQConfig 含 interleavedLayout、useFloat16LookupTables、useMMap 等开关 —— 这些开关同时影响校验与买算仓库。

### nlist 与 nprobe

nlist 是桶数（verifyPQSettings_ 要求大于 0），nprobe 是探桶数 —— 与 CPU 版索引同义。

### verifyPQSettings_ 的检查项顺序

nlist > 0 → 位宽约束 → 码长 → 整除 → 共享内存预算 —— 从便宜检查到贵检查，先挡明显错误。

### GpuIndex 的字段

GpuResources（设备资源）、config（gpuConfig）、device 号 —— GpuIndexIVFPQ 的构造把它们传给基类。

### 设备侧索引的接口

IVFPQ 这个设备侧类有 setPrecomputedCodes、addCode、searchImpl_ 等方法 —— CPU 侧 GpuIndexIVFPQ 通过 index_ 调它们。

### 卷积与转置的张量形状

(vec, M, dsub) 是残差在 CPU 侧的布局，转置后变成 (M, vec, dsub) —— 让每个子空间成为一段连续的 batch。

### 共享内存的单位

requiredSmemSize 的单位是字节：lookupTableSize 是元素大小（4 或 2 字节），乘 subQuantizers_ 乘 pow2(bitsPerCode_) 得到总字节数。

### verifyPQSettings_ 的三个触发器

构造时、setPrecomputedCodes 时、以及 copyFrom 之后各跑一次 —— 配置一变就重检，不信任缓存。

### 设备张量的 dtype

precomputedCode_ 是 float 类型，precomputedCodeHalf_ 是 half 类型 —— 两个并存，按 useFloat16LookupTables 选了用哪个。

### 子空间质心的设备布局

pqCentroidsMiddleCode_ 按 subQ 切成 M 份 —— 每份是 (ksub, dsub) 形状的设备张量。

### interleavedLayout 的含义

交错布局：把多个向量交错存放在一起以便向量化——GPU 核函数读取。它同时影响位宽约束与编码的分块方式。

### 码的位宽与码长

code_size 等于 ceil(M 乘 nbits 除以 8) 字节 —— isSupportedPQCodeLength 校验的就是这个长度能被 GPU 核函数处理。


### GpuResources 与 config 分开传

构造参数里 GpuResources 是共享设备资源，GpuIndexConfig 是设备号与内存分配 —— 前者可多索引共享，后者是每个索引自己的。

### 三个构造的公共部分

无论从 CPU 拷贝还是新建，构造完都调 verifyPQSettings_ —— 三种入口汇到同一处校验。

## 一次操作里数据怎么变

### 一次 setPrecomputedCodes

METRIC_INNER_PRODUCT：打日志直接返回；L2：置 precomputedCodes_ = true 并调 precomputeCodes_(quantizer)；关闭时把两个 DeviceTensor 重置为空。

### 一次 searchImpl_

if (precomputedCodes_) 走查表路径，否则算距离 —— 这个分支是 GPU PQ 加速的核心：用显存换计算。

### 一次 appendVectors_

残差 reshape 成 (vec, M, dsub) → runTransposeAny 转置成 (M, vec, dsub) → 对每个 subQ 用 runL2Distance 找 top-1 → idx_t 转 uint8_t。

### 一次 copyFrom 的断言

FAISS_THROW_IF_NOT_MSG(index->pq.nbits == 8 || interleavedLayout, GPU: only pq.nbits == 8 is supported)；by_residual == true；polysemous_ht == 0。

### 一次 copyTo 反向

重建 ArrayInvertedLists、回填 pq.centroids —— 若 usePrecomputedTables_ 为真，则把 CPU 索引的 precompute_table 填上。

### 一次 setIndex_

把质心指针交给设备索引构造 —— 之后 setPrecomputedCodes(quantizer, usePrecomputedTables_) 建预计算表。

### 一次 verifyPQSettings_ 的开销

它在构造时跑一次、setPrecomputedCodes 时再跑一次 —— 检查不需要 GPU 计算，只是读配置与设备属性。

### 一次 idx_t 到 uint8_t 的转换

appendVectors_ 把最近质心的 idx_t 索引转成 uint8_t —— 注释 restricted to <= 8 bits per code，因为码里每段就这么多位。

### 一次 runL2Distance 的输入

对每个 subQ：pqCentroidsMiddleCode_[subQ] 与 residualsTranspose[subQ] 之间找 top-1 —— 两个张量的维度要配平。

### 一次 setPrecomputedCodes 的日志

METRIC_INNER_PRODUCT 时打日志后直接返回 —— 不算错误，只是说明预计算表对 IP 没意义。

### 一次拷贝粗量化器

GpuIndexIVF::copyFrom(index) 把 Level1Quantizer 的字段与质心搬上设备 —— 之后 GpuIndexIVFPQ 的 copyFrom 再处理 PQ 特有的部分。

### 一次 index_.reset()

reset 清掉设备侧旧数据再建新的 —— 保证 copyFrom 不会和旧状态混在一起。

### 一次 setIndex_ 的指针

用质心指针创建设备侧索引：centroids 在 CPU 内存，setIndex_ 会把它上传到设备。

### 一次 nbits 断言失败的表现

抛 GPU: only pq.nbits == 8 is supported —— 一句话告诉你是位宽不对，不是别的。

### 一次 precomputeCodes_ 的产物

precomputedCode_ 是 float 与 half 的两个 DeviceTensor —— 查找表就在这里面，searchImpl_ 按开关选哪个。

### 一次 GpuIndex 的分配

GpuResources 由调用方持有并传给索引构造 —— 它管着流、缓冲、设备内存池，多个 GPU 索引可以共享。

### 一次 search 的设备结果

searchImpl_ 把结果写回设备缓冲，最后由上层拷回 CPU —— 返回的距离与标签与 CPU 版同一个形状。

### 一次 runTransposeAny 的目的

把 (vec, M, dsub) 转成 (M, vec, dsub) —— 让每个子空间成为一段连续的 batch，GPU 可以按 M 路并行编码。

### 一次 nlist 的校验

nlist > 0 是 verifyPQSettings_ 的第一条 —— 桶数为 0 的 IVF 没有意义。

### 一次 addCode 的路径

addCode 把码写到设备侧的倒排表里 —— 与 CPU 版 add_entries 对应。

## 边界与常见误解

- 「GPU 版支持所有 CPU 配置」：verifyPQSettings_ 里有一长串限制（nlist > 0、位宽、码长、整除），不满足直接抛 —— 不是简单移植。
- 「共享内存不够可以自动降级」：不会自动降级，抛错并给建议（useFloat16LookupTables 或减小参数）—— 错误信息就是调参指南。
- 「IP 也能用预计算表」：setPrecomputedCodes 在 METRIC_INNER_PRODUCT 时直接打日志返回 —— IP 不需要预计算。
- 「by_residual 可以关」：copyFrom 断言 by_residual == true —— GPU 只支持残差模式。
- 「polysemous 也能上 GPU」：断言 polysemous_ht == 0 —— GPU 路径不支持汉明粗筛。
- 「nbits 任意」：非 cuVS 下只支持 {4,5,6,8} 或 nbits == 8，cuVS 下要求位宽在 [4,8] 且码长整除 8 位边界。
- 「运行期改预计算不用校验」：setPrecomputedCodes(enable) 之后还要 verifyPQSettings_ 重新过一遍约束。
- 「设备索引与原索引独立」：copyTo 会把设备数据搬回 CPU —— 两边要保持同步，否则数据不一致。

- copyFrom 的顺序：先 GpuIndexIVF::copyFrom 拷粗量化器，再 index_.reset() 清旧数据 —— 顺序反了会和旧数据纠缠。
- 设备内存：倒排表搬上设备后占用显存；nlist 与子量化器都大时显存会吃紧。

- float16 版本的校验：useFloat16LookupTables 改变 lookupTableSize（half 代替 float），requiredSmemSize 随之减半 —— 检查同步跟着变。
- 开 / 关预计算表的语义：关掉后 searchImpl_ 走算距离路径，与 CPU 版的 ST_PQ 语义一致。

- gpu 配置的拷贝：ivfpqConfig_ 里的开关从构造参数来，不能运行期改（改了要新建索引）。
- 设备号：错误信息里带设备号 —— 多卡机器上要看清是哪个设备不够共享内存。

- 索引搬上设备之后与 CPU 的关系：copyFrom 之后两边是独立的数据集；要用 copyTo 搬回来才同步。
