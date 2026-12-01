---
project: faiss
feature: scalar-quantization
title: 标量量化与 Lloyd-Max 码本
page_type: feature
schema_version: 1
refs:
  - path: faiss/impl/ScalarQuantizer.cpp
    symbols: [ScalarQuantizer, kLloydMaxCentroids1, QT_8bit]
  - path: faiss/IndexScalarQuantizer.cpp
    symbols: [IndexScalarQuantizer, sa_encode, select_InvertedListScanner]
---
## 一句话职责

把每个维度独立量化成 8bit/4bit/fp16/bf16 等紧凑类型，用 Lloyd-Max 最优码本或启发式码本换 4× 以上压缩。

## 机制是什么

**标量量化（SQ）与 PQ 的区别是「量化粒度」：SQ 逐维度独立量化，PQ 把若干维度当整体量化。** SQ 的优势是码本小、训练快、解码简单；劣势是压缩比不如 PQ。`faiss/impl/ScalarQuantizer.cpp` 一开头就是一大段常量表：`kLloydMaxCentroids1` / `kLloydMaxBoundaries1`（1 bit，2 个质心 `-0.7978845608`、`0.7978845608`，阈值 `0`）、`kLloydMaxCentroids2`（2 bit，4 质心）、`kLloydMaxCentroids3`（3 bit，8 质心）、`kLloydMaxCentroids4`（4 bit，16 质心）、`kLloydMaxCentroids8`（8 bit，256 质心）。注释写「Gaussian Lloyd-Max optimal quantizer centroids and boundaries for N(0,1)」——**这些是按标准正态分布预先算好的最优码本**，所以相应 qtype 不需要训练。

`IndexScalarQuantizer` 构造函数把这个事实写进代码：`is_trained = qtype == QT_fp16 || QT_8bit_direct || QT_bf16 || QT_8bit_direct_signed`——**四种 qtype 开箱即训练**，其余（如 `QT_8bit`、`QT_4bit`）需要 `sq.train(n, x)` 从数据学出范围/码本。`code_size = sq.code_size` 表明它是 `IndexFlatCodes` 的子类，复用定长码数组容器。

**SQ 的可插拔点是 `select_InvertedListScanner` 与 `get_distance_computer`。** `IndexScalarQuantizer::search` 不自己算距离：在 `#pragma omp parallel` 里每个线程拿一个 `sq.select_InvertedListScanner(metric_type, nullptr, true, sel)`，设 `list_no = 0`（「directly the list number」），然后对每个查询 `maxheap_heapify` / `minheap_heapify` 初始化堆、`set_query`、`scan_codes(ntotal, codes.data(), ...)`、最后 `maxheap_reorder` / `minheap_reorder`。**平坦 SQ 搜索复用了 IVF 的桶扫描器抽象**——这是 faiss 里一个不显眼但重要的复用。

## 怎么实现的

**Lloyd-Max 码本常量是「训练结果前置」的典型。** 1-bit 的质心 ±0.7978845608 正是标准正态分布按 MSE 最优的两级量化点；2-bit 的四个质心 ±0.4527800、±1.5104176，阈值 ±0.9815988、0。源码用 `// clang-format off` 保护这些手写表格——**精度敏感常量不交给格式化器**。

`ScalarQuantizer::train` 对于非预定义 qtype 走 `faiss/impl/scalar_quantizer/training.h`，按数据类型计算边界与质心；训练后 `is_trained = true`。`compute_codes(x, bytes, n)` 把 fp32 逐维映射到最近的量化区间，`decode(bytes, x, n)` 反向还原。`IndexScalarQuantizer::sa_encode` / `sa_decode` 只是薄转发，注释标为 `/* Codec interface */`——**让 SQ 索引可以作为其它索引的 codec 使用**（例如 `Clustering::train_encoded` 接受 codec）。

**距离计算通过 sq-dispatch 派发。** `ScalarQuantizer.cpp` 里 `#define THE_LEVEL_TO_DISPATCH SIMDLevel::NONE` 然后 `#include <faiss/impl/scalar_quantizer/sq-dispatch.h>`，为 NONE 级别生成标量回退实现；运行时由 `with_simd_level` 选择 AVX2/AVX512 变体。`get_distance_computer(metric_type)` 返回 `SQDistanceComputer`，`get_FlatCodesDistanceComputer()` 把 `code_size` 与 `codes.data()` 填进去，让上层（如 `IndexRefine`）能通过统一接口算距离。

**`IndexIVFScalarQuantizer` 展示 SQ 与 IVF 的组合。** 构造函数把 `code_size` 设为 0 交给 SQ 决定，`by_residual` 默认可配；`add_core` 把残差向量送进 `sq.compute_codes` 后写入 `invlists`。**「IVF 管分区、SQ 管码」的分工在两处代码里完全一致**。

## 关键取舍

**源码事实：** `faiss/impl/ScalarQuantizer.cpp`（743 行）开头定义 `kLloydMaxCentroids1/2/3/4/8` 与对应 boundaries，注释「Gaussian Lloyd-Max optimal quantizer centroids and boundaries for N(0,1)」，用 `// clang-format off` 保护；`faiss/IndexScalarQuantizer.cpp`（425 行）的构造函数把 `QT_fp16` / `QT_8bit_direct` / `QT_bf16` / `QT_8bit_direct_signed` 标为 `is_trained = true`，`search` 用 `select_InvertedListScanner` + `maxheap_heapify/reorder`，`sa_encode` / `sa_decode` 标注 `/* Codec interface */`。

**架构推论：** 「预置最优码本」让常用 bit 宽度零训练成本，但假设数据近似标准正态——**分布不匹配时精度下降**。

**架构推论：** 「平坦搜索复用 IVF scanner」减少重复代码，但让平坦索引依赖 IVF 抽象——**抽象复用带来的隐性耦合**。

**架构推论：** 「码本常量用 clang-format off 保护」说明数值精度比格式统一更重要。

**架构推论：** 「Codec interface 让 SQ 可作为其它索引的编码器」使量化器可组合（IVF-SQ、聚类编码训练）——**接口设计决定可组合性**。

**而有一处主核明显更强：「类型与精度要能被查询与约束」。** faiss 的 qtype 是构造参数，构建后没有系统视图能查「这个向量列用的是 8bit 还是 fp16、误差多大」；主核有 `pg_attribute.atttypid`、`pg_type` 与 `CHECK` 约束，**类型即元数据**，DDL 层就能约束精度。

对 agent 工程最直接的价值有五条。其一，**预置码本换零训练成本**：常见分布直接用最优常量。其二，**复用扫描器抽象**：平坦与分区索引共享搜索逻辑。其三，**精度常量不受格式化影响**：用 clang-format off 保护。其四，**量化器实现 Codec 接口**：让压缩可组合。其五，**类型即元数据**：agent 的向量精度要可查询、可约束。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `faiss/impl/ScalarQuantizer.cpp` | `ScalarQuantizer` | 标量量化核心（743 行） |
| `faiss/impl/ScalarQuantizer.cpp` | `kLloydMaxCentroids1` | 1-bit 高斯最优码本 |
| `faiss/impl/ScalarQuantizer.cpp` | `QT_8bit` | 8bit 量化类型 |
| `faiss/IndexScalarQuantizer.cpp` | `IndexScalarQuantizer` | SQ 平坦索引（425 行） |
| `faiss/IndexScalarQuantizer.cpp` | `sa_encode` | Codec 编码接口 |
| `faiss/IndexScalarQuantizer.cpp` | `select_InvertedListScanner` | 扫描器选择 |

## 参考

- [faiss 源码：ScalarQuantizer.cpp](https://github.com/facebookresearch/faiss/blob/main/faiss/impl/ScalarQuantizer.cpp)
- [faiss 源码：IndexScalarQuantizer.cpp](https://github.com/facebookresearch/faiss/blob/main/faiss/IndexScalarQuantizer.cpp)
- [Lloyd-Max 量化器与信号量化](https://en.wikipedia.org/wiki/Quantization)
- [PostgreSQL 数据类型文档](https://www.postgresql.org/docs/current/datatype.html)

## 与主核 / AI 的关系

faiss 的标量量化与主核（多模态数据库内核 `engine/db/`）在「**用类型系统表达存储精度**」这个问题上同构——主核的列类型系统（`common/types.h`）与 `pg_type` 是同一思路。

**「qtype 决定 is_trained」对应主核的类型定义决定存储布局**：`QT_fp16` 开箱即用类似 `REAL` 类型，`QT_8bit` 需训练类似定长枚举类型需要码本——**类型参数在构造期固化行为**。

**「Lloyd-Max 预置码本」对应主核的 `pg_cast` / 类型转换函数**：把 fp32 映射到有限码字，等同把一个类型的值域映射到另一个类型——**都是有损/无损转换的契约**。

**「平坦搜索复用 InvertedListScanner」对应主核的 `spi/index_am.h` 抽象**：同一套访问方法接口服务不同模态——**复用抽象减少实现分叉**。

**「Codec 接口」对应主核的 TOAST 压缩接口**：量化器作为 codec 给聚类/IVF 用，压缩器作为存储策略给堆表用——**都是把压缩做成可插拔策略**。

对 agent 工程最直接的价值有五条。其一，**预置码本**：常见分布零训练。其二，**扫描器复用**：平坦与分区共享搜索。其三，**常量保护**：精度敏感数值别被格式化。其四，**Codec 可组合**：压缩做成接口。其五，**类型可查询**：agent 的数据精度要有元数据。
