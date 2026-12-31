---
project: faiss
feature: scalar-quantization
title: 标量量化与 Lloyd-Max 码本
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/ScalarQuantizer.cpp
    symbols: [ScalarQuantizer, kLloydMaxCentroids1, QT_8bit]
  - path: faiss/IndexScalarQuantizer.cpp
    symbols: [IndexScalarQuantizer, sa_encode, select_InvertedListScanner]
---

<figure class="wiki-viz" data-viz="faiss-c02-scalar-quantization" data-kind="flow-chart" data-title="Faiss 标量量化与 Lloyd-Max 码本：8bit、4bit、fp16 与逐维量化"></figure>

## 一句话职责
把每个维度独立量化成 8bit/4bit/fp16/bf16 等紧凑类型，用 Lloyd-Max 最优码本或启发式码本换 4× 以上压缩。

## 机制是什么
**标量量化（SQ）与 PQ 的区别是「量化粒度」：SQ 逐维度独立量化，PQ 把若干维度当整体量化。** SQ 的优势是码本小、训练快、解码简单；劣势是压缩比不如 PQ。`faiss/impl/ScalarQuantizer.cpp` 一开头就是一大段常量表：`kLloydMaxCentroids1` / `kLloydMaxBoundaries1`（1 bit，2 个质心 `-0.7978845608`、`0.7978845608`，阈值 `0`）、`kLloydMaxCentroids2`（2 bit，4 质心）、`kLloydMaxCentroids3`（3 bit，8 质心）、`kLloydMaxCentroids4`（4 bit，16 质心）、`kLloydMaxCentroids8`（8 bit，256 质心）。注释写「Gaussian Lloyd-Max optimal quantizer centroids and boundaries for N(0,1)」——**这些是按标准正态分布预先算好的最优码本**，所以相应 qtype 不需要训练。

`IndexScalarQuantizer` 构造函数把这个事实写进代码：`is_trained = qtype == QT_fp16 || QT_8bit_direct || QT_bf16 || QT_8bit_direct_signed`——**四种 qtype 开箱即训练**，其余（如 `QT_8bit`、`QT_4bit`）需要 `sq.train(n, x)` 从数据学出范围/码本。`code_size = sq.code_size` 表明它是 `IndexFlatCodes` 的子类，复用定长码数组容器。

**SQ 的可插拔点是 `select_InvertedListScanner` 与 `get_distance_computer`。** `IndexScalarQuantizer::search` 不自己算距离：在 `#pragma omp parallel` 里每个线程拿一个 `sq.select_InvertedListScanner(metric_type, nullptr, true, sel)`，设 `list_no = 0`（「directly the list number」），然后对每个查询 `maxheap_heapify` / `minheap_heapify` 初始化堆、`set_query`、`scan_codes(ntotal, codes.data(), ...)`、最后 `maxheap_reorder` / `minheap_reorder`。**平坦 SQ 搜索复用了 IVF 的桶扫描器抽象**——这是 faiss 里一个不显眼但重要的复用。

### 为什么要预计算码本

Lloyd-Max 的最优量化点与阈值可以从分布解析算出来：正态分布下 1 bit 就是 ±0.7978845608 两个点 —— 预先算好放进表里，省了训练。

## 怎么实现的
**Lloyd-Max 码本常量是「训练结果前置」的典型。** 1-bit 的质心 ±0.7978845608 正是标准正态分布按 MSE 最优的两级量化点；2-bit 的四个质心 ±0.4527800、±1.5104176，阈值 ±0.9815988、0。源码用 `// clang-format off` 保护这些手写表格——**精度敏感常量不交给格式化器**。

`ScalarQuantizer::train` 对于非预定义 qtype 走 `faiss/impl/scalar_quantizer/training.h`，按数据类型计算边界与质心；训练后 `is_trained = true`。`compute_codes(x, bytes, n)` 把 fp32 逐维映射到最近的量化区间，`decode(bytes, x, n)` 反向还原。`IndexScalarQuantizer::sa_encode` / `sa_decode` 只是薄转发，注释标为 `/* Codec interface */`——**让 SQ 索引可以作为其它索引的 codec 使用**（例如 `Clustering::train_encoded` 接受 codec）。

**距离计算通过 sq-dispatch 派发。** `ScalarQuantizer.cpp` 里 `#define THE_LEVEL_TO_DISPATCH SIMDLevel::NONE` 然后 `#include <faiss/impl/scalar_quantizer/sq-dispatch.h>`，为 NONE 级别生成标量回退实现；运行时由 `with_simd_level` 选择 AVX2/AVX512 变体。`get_distance_computer(metric_type)` 返回 `SQDistanceComputer`，`get_FlatCodesDistanceComputer()` 把 `code_size` 与 `codes.data()` 填进去，让上层（如 `IndexRefine`）能通过统一接口算距离。

**`IndexIVFScalarQuantizer` 展示 SQ 与 IVF 的组合。** 构造函数把 `code_size` 设为 0 交给 SQ 决定，`by_residual` 默认可配；`add_core` 把残差向量送进 `sq.compute_codes` 后写入 `invlists`。**「IVF 管分区、SQ 管码」的分工在两处代码里完全一致**。

### 扫哪个 qtype 在构造时定

IndexScalarQuantizer(d, qtype, metric) 里 is_trained 直接按 qtype 算好 —— 四种开箱即训、其余等 train；code_size 也从 sq 拿。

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

## 先讲个场景
### 场景一：不训练也能用

QT_fp16、QT_bf16、QT_8bit_direct、QT_8bit_direct_signed 四种 qtype 在构造时 is_trained 就是 true —— 直接 add。

### 场景二：逐维量化对比乘积量化

SQ 每个维度独立量化：码本小、训练快、解码只是查表；PQ 把若干维度当整体，压缩比更高但训练慢。

### 场景三：正态分布的最优码本

位宽 1 到 8 的 Lloyd-Max 质心与阈值是预先按标准正态算好的常量表 —— 所以相应 qtype 不需要在数据上学。

### 场景四：拿 SQ 当别的索引的 codec

sa_encode / sa_decode 是薄转发，注释标为 Codec interface —— Clustering::train_encoded 这类接口就能直接吃它。

### 场景五：拿 SQ 当 Clustering 的 codec

sa_encode 与 sa_decode 是 Codec interface 薄转发 —— Clustering::train_encoded 这类接口能直接吃它：输入先编码再训练，省内存。

### 场景六：和 IVF 组合

IndexIVFScalarQuantizer：构造函数把 code_size 设为 0 交给 SQ 决定，add_core 把残差送进 sq.compute_codes 再写 invlists —— IVF 管分区、SQ 管码。

### 场景七：用 SQ 做粗量化器

把 SQ 当分配器塞进 Clustering：训练点用近似分配找最近质心，训练更快、精度的代价是分配误差。

### 场景八：select_InvertedListScanner 的参数

(metric_type, nullptr, true, sel) —— metric 选距离语义、sel 可空表示不过滤 —— 返回的扫描器拿码直接算距离。

## 数据结构长什么样
### ScalarQuantizer 的字段

qtype（QT_8bit、QT_4bit、QT_fp16、QT_bf16、QT_8bit_direct…）、rangestat（min/max 两个向量：每维的最小最大与方差）、trained（是否已训练）、d（维度）、code_size（每码字节数）。

### qtype 枚举

QT_8bit、QT_4bit、QT_fp16、QT_bf16、QT_8bit_direct、QT_8bit_direct_signed —— 前两者要按数据训练范围，其余是开箱即用。

### Lloyd-Max 常量表

kLloydMaxCentroids1（2 个质心 ±0.7978845608，阈值 0）、Centroids2（4 个 ±0.4527800、±1.5104176）、Centroids3（8 个）、Centroids4（16 个）、Centroids8（256 个）—— 按标准正态分布预先算好。

### 码的布局

每维占 nbits 位：QT_8bit 每维 1 字节、QT_4bit 每维半个字节 —— 一个向量的码长就是 d 乘 nbits 再向上取整到字节。

### SQDistanceComputer

get_distance_computer(metric_type) 返回一个 SQDistanceComputer：distance_to_code 与 symmetric_dis 两个方法，前者算查询到码的距离。

### Rangestat 与边界

rangestat 里存每维的 min 与 max，训练算出的边界与质心都写进它 —— 解码与编码都以它为尺子。

### 各 qtype 的位宽

QT_8bit：每维 8 位、QT_4bit：每维 4 位、QT_fp16 / QT_bf16：每维 16 位浮点 —— 码长与压缩比直接由位宽决定。

### trained 标志与 is_trained

ScalarQuantizer 自己有个 trained 标志；Index 上的 is_trained 在构造时对预定义 qtype 已为 true，否则要等 train 后置位。

### SQDistanceComputer 的两个方法

distance_to_code 与 symmetric_dis —— 直接与码地址算距离，不经过解码。

### 预定义码本与自定义码本

Lloyd-Max 的 kLloydMaxCentroids 表是静态常量（只在头里）；自定义码本要等 train 时算出来并写进 rangestat 的边界。

### 码数组

IndexScalarQuantizer 继承 FlatCodes：codes 是连续字节数组、code_size 来自 sq 的位宽 —— search 里 scan_codes 直接读 codes.data()。

### 逆量化的查表

解码时每维按码值查回质心值 —— 对 QT_8bit 是 rangestat 的边界与质心，对 QT_fp16 是直接读 2 字节。

### rangestat 的两个向量

min 与 max 两个 float 向量、长度都是 d —— 训练时从数据里统计每维的最小最大值；量化边界与质心就是这对范围的线性缩放。

### 8bit_direct 与 8bit 的差别

QT_8bit_direct 直接把值截断成 8 位（不用训练），QT_8bit 要按数据范围缩放 —— 前者省事、后者更准。

### bf16 与 fp16 的舍入

QT_fp16 与 QT_bf16 是浮点截断：fp16 减少尾数位、bf16 减少精度位 —— 不用码本，直接截取高位位。

### code_size 的来源

ScalarQuantizer::code_size 由 qtype 的位宽乘 d 再向上取整到字节给出 —— IndexScalarQuantizer 直接用它作 code_size。

### 码本表的预计算

kLloydMaxCentroids 表是静态常量，表里的 centroid 与 boundary 是成对出现 —— 解码取质心、编码用边界。

### trained 与 is_trained 的关系

ScalarQuantizer::train 成功后把 trained 置真；Index 的构造按 qtype 决定 is_trained —— 两者各记各的，不要混。

### 边界表与质心表成对

kLloydMaxBoundaries1/2 给出阈值（分界点），kLloydMaxCentroids1/2 给出对应的质心 —— 编码用边界、解码用质心。

### 每个 qtype 的码长

QT_4bit 每维半字节（4 位），d=128 时码长 64 字节；QT_8bit 每维 1 字节，码长 128 字节 —— 位宽决定一切。

### IndexScalarQuantizer 的构造

IndexScalarQuantizer(d, qtype, metric) 里 code_size 取 sq.code_size、is_trained 按 qtype 决定 —— 构造完就能判断要不要 train。

### 码数组与扫描器的接口

scan_codes(ntotal, codes.data(), ...) 接收码数组指针 —— 扫描器不知道码数组是什么类型，只按位宽读。


### 解码时的位提取

QT_4bit 的码每维只占半字节：解码要先取字节再按奇偶取高四位或低四位 —— 位操作比 QT_8bit 多一步。

### 训练数据的形状

sq.train(n, x) 的 x 是 n 乘 d 的 float 数组 —— 训练需要完整样本，不是只给边界。


### SQ 的代价

逐维量化的误差互不相关，所以没有乘积量化那种「整段失真」的放大效应 —— 但也因此压缩比受位宽限制。

## 一次操作里数据怎么变
### 一次 search 的流程

omp parallel 里每个线程拿 sq.select_InvertedListScanner(metric_type, nullptr, true, sel)，设 list_no = 0 —— 直接就是这个码数组的桶；再 maxheap_heapify（L2）或 minheap_heapify（IP）初始化堆，set_query，scan_codes(ntotal, codes.data(), ...)，最后 reorder。

### 一次 train

ScalarQuantizer::train 对非预定义 qtype 走 scalar_quantizer/training.h，按数据类型算边界与质心，训练完 is_trained = true。

### 一次 compute_codes

把 fp32 逐维映射到最近的量化区间 —— 对每一维找到落在哪个边界之间、取对应的质心索引。decode 反向还原：查回质心的值。

### 一次取证用的重训

对预定义 qtype（如 QT_8bit）再调 train：若数据分布偏离标准正态，重新学边界得到的码本更贴合 —— 代价是多一次训练。

### 一次 heap 的初始化与收尾

maxheap_heapify 初始化 L2 堆（堆顶最远）、minheap_heapify 初始化 IP 堆；scan_codes 之后 maxheap_reorder / minheap_reorder 整理输出 —— 与扁平索引的堆序一致。

### 一次 set_query

select_InvertedListScanner 返回扫描器后 set_query 设定查询 —— 距离计算时它只和码打交道，不碰查询编码。

### 一次 train 的输入形状

sq.train(n, x)：x 是 n 乘 d 的 float —— 训练只看每维的最大最小（或直方图），与样本数线性。

### 一次 add_core 的残差

IndexIVFScalarQuantizer 的 add_core：by_residual 为真时先算残差（向量减质心），再 sq.compute_codes 写进 invlists —— 误差被残差吸收一部分。

### 一次编码的逐维循环

对每一维：找它落在哪个边界区间、取对应质心的索引（或位模式）—— 逐维独立，所以可以 SIMD 并行。

### 一次解码的查表

decode(bytes, x, n) 逐维按码值查回质心值写进 x —— 逆量化没有「猜」的成分，是确定查表。

### 一次 search 的线程分配

omp parallel 下每个线程拿自己的扫描器（select_InvertedListScanner 每次新构造）—— 扫描器不是线程共享的。

### 一次 ntotal 推进

add 写完码后 ntotal 增 n —— 标签与扁平索引一致：ntotal 到 ntotal+n-1。

### 一次贪心求最近码

逐维计算距离时直接比较码值：距离 = 查询该维与量化后该维之差的平方 —— 逐维独立，所以可以一次 SIMD 算几十维。

### 一次 get_FlatCodesDistanceComputer

它把 code_size 与 codes.data() 填进 SQDistanceComputer —— 上层（如 IndexRefine）通过统一接口拿距离。

### 一次 select_InvertedListScanner 的选择

metric_type 决定返回 L2 还是 IP 的扫描器 —— 调用方传什么度量就得到什么语义。

## 边界与常见误解
- 「所有 qtype 都不用训练」：只有 QT_fp16、QT_bf16、QT_8bit_direct、QT_8bit_direct_signed 开箱即才训练；QT_8bit、QT_4bit 需要 train。
- 「SQ 压缩比和 PQ 一样」：SQ 逐维独立量化，压缩比取决于位宽（8bit 是 float32 的 1/4）；PQ 靠 M 段可以把压缩比做得更高。
- 「码本常量适合任何数据」：Lloyd-Max 表是按 N(0,1) 算的；真实数据先归一化，或者训一次学出边界才合适。
- 「索引自己算距离」：IndexScalarQuantizer::search 完全不自己算 —— 借用 IVF 的桶扫描器，list_no = 0 就是「整个数组是一个桶」。
- 「调试看码长就够了」：nbits 不是 8 的倍数时每维的位落在字节中间，运算是「每维占 nbits 位」的离散量 —— 不是按字节对齐的。
- 「LP 解码无损」：SQ 有损压缩，decode 返回的是量化后的质心值而不是原向量。
- 「SIMD 派发对每个架构都一样」：NONE 级别是标量回退，运行时 with_simd_level 才选 AVX2 / AVX512 变体 —— 结果可能有浮点舍入差。

- 压缩的代价：8bit 每维损失约半位的有效精度，做召回评估时 SQ 的结果不能当真值。
- 训练数据要先归一化：Lloyd-Max 表假设 N(0,1)，数据分布偏离时要么训一次、要么先归一再量化。

- 点积语义：SQ 的距离计算按 metric_type 派发（L2 与 IP 各一套），不要拿 L2 训的码本去答 IP 查询。
- 空数据：n=0 时 train 什么都不做，trained 保持原状。
