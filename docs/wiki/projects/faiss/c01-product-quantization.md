---
project: faiss
feature: product-quantization
title: 乘积量化与 ADC 检索
page_type: feature
schema_version: 1
refs:
  - path: faiss/impl/ProductQuantizer.cpp
    symbols: [ProductQuantizer, compute_code, decode, set_derived_values, train]
  - path: faiss/IndexPQ.cpp
    symbols: [IndexPQ, ST_PQ, search_core_polysemous]
---
## 一句话职责

把 d 维向量切成 M 段各自做 k-means 量化，用 1 字节码表示整段，查询时用查表近似距离（ADC）把内存压到 1/32。

## 机制是什么

**PQ（Product Quantization）是 faiss 压缩能力的核心。** 它先把 d 维向量切成 M 个 `dsub = d/M` 维子空间，每个子空间独立训练 `ksub = 2^nbits` 个质心；一个向量被编码成 M 个质心索引，码长 `code_size = ceil(nbits*M/8)` 字节。典型配置 `d=128, M=8, nbits=8`：每个向量 8 字节，压缩比 16×。

`ProductQuantizer` 的构造函数 `ProductQuantizer(d_in, M_in, nbits_in)` 调 `set_derived_values()`，后者做一组关键推导与校验：`M > 0`（否则抛 `"M must be > 0"`）、`d % M == 0`（否则抛「dimension should be a multiple of M」）、`nbits <= 24`（`"nbits larger than 24 is not practical"`），然后算出 `dsub = d/M`、`code_size = (nbits*M+7)/8`、`ksub = 1 << nbits`，把 `centroids` resize 到 `d * ksub`。**「维度必须整除子空间数」是 PQ 的硬约束**，因为每个子向量必须等长。

**训练分两种模式。** `train_type == Train_shared` 时把所有子空间的切片拼成 `n*M` 个 `dsub` 维样本一起聚类；否则对每个 m 切片独立调 `train_slice(m)`：抽取 `xslice`（每个样本的第 m 段），用 `Clustering clus(dsub, ksub, cp)` 训练，把质心写回 `set_params(centroids, m)`。当 `M > 1` 且线程足够时，`#pragma omp parallel for` 并行训练各切片，并用 `omp_capture_exception` / `omp_rethrow_if_exception` 传播异常——**并行训练不能吞异常**。`init_method` 支持 hypercube / hypercube_pca / hot_start 初始化，当 `dsub < nbits` 时 hypercube 会退化回 `Train_default` 并打印提示。

## 怎么实现的

**编码走 `compute_code` / `compute_1_code`。** 对每个子空间 m，取 `xsub = x + m*dsub`，用 `fvec_L2sqr_ny_nearest<SL>`（或转置质心版本 `fvec_L2sqr_ny_nearest_y_transposed<SL>`）找最近质心索引 `idxm`，用 `PQEncoder` 按 nbits 写进码。nbits = 8/16 有专门的 `PQEncoder8/16`，其余走 `PQEncoderGeneric`。源码里有一段少见的坦诚注释：故意分配 `std::vector<float> distances` 缓存中间距离，因为「baseline is faster… because of the vectorization」——**为了向量化收益，牺牲一次看似多余的分配**。

**解码 `decode(code, x)` 是编码的逆**：`PQDecoder decoder(code, nbits)` 逐段 `decode()` 出质心索引，`memcpy(x + m*dsub, get_centroids(m, c), dsub * sizeof(float))` 把质心拷回。批量 `decode(code, x, n)` 用 `#pragma omp parallel for if (n > 100)` 并行。

**`IndexPQ::search` 有四种搜索模式**，由 `search_type` / `SearchParametersPQ::search_type` 决定：

- `ST_PQ`（默认）：L2 用 `pq.search(..., true)` + `float_maxheap_array_t`，IP 用 `pq.search_ip` + `float_minheap_array_t`；这是 ADC——**查询向量与每个质心算距离构成查找表，再对码查表累加**。
- `ST_polysemous` / `ST_polysemous_generalize`：调 `search_core_polysemous`，先用汉明距离粗筛（polysemous codes），只要求 `METRIC_L2`。
- `ST_SDC`：把查询也编码成码，用 `pq.search_sdc` 算 code-to-code 距离。
- 其它：`encode_signs` 模式把查询各维符号位打包成码，用于二值化场景。

`IndexPQ` 构造时 `is_trained = false`、`search_type = ST_PQ`、`polysemous_ht = nbits*M + 1`；`get_FlatCodesDistanceComputer` 用 `with_simd_level` 派发到 `pq_code_distance::get_PQFlatCodesDistanceComputer<SL>`——**把 PQ 距离计算也纳入 SIMD 派发体系**。`train` 里 `do_polysemous_training` 为真时留 `ntrain_perm` 个样本（上限 `n/4`）做 `polysemous_training.optimize_pq_for_hamming`，注释打印「PQ training on N points, remains M points: training polysemous on these」。

## 关键取舍

**源码事实：** `faiss/impl/ProductQuantizer.cpp`（978 行）的 `set_derived_values` 校验 `d % M == 0`、`nbits <= 24`，推导 `dsub = d/M`、`code_size = (nbits*M+7)/8`、`ksub = 1<<nbits`；`train` 用 `omp parallel for` 并行训练 M 个切片；`compute_1_code` 故意分配 `std::vector<float> distances`，注释「the baseline is faster… because of the vectorization」。`faiss/IndexPQ.cpp`（1032 行）的 `search` 有 `ST_PQ` / `ST_polysemous` / `ST_SDC` / `encode_signs` 四模式，`get_FlatCodesDistanceComputer` 用 `with_simd_level` 派发。

**架构推论：** 「d % M == 0」把 PQ 的限制前移到构造期，避免查询时处理不等长子向量的复杂度。

**架构推论：** 「每子空间独立 k-means」让 M 个训练任务天然并行，是 PQ 训练可扩展的根本原因。

**架构推论：** 「为向量化保留冗余分配」说明底层性能调优要尊重编译器/CPU 行为，直觉不一定对。

**架构推论：** 「四种搜索模式共用一个 IndexPQ」提供精度/速度梯度，但调用方要理解每种模式的语义差异（尤其 polysemous 只支持 L2）。

**而有一处主核明显更强：「压缩要有质量度量与可逆性契约」。** faiss 的 PQ 是有损压缩，`reconstruct` 只返回质心近似，没有距离误差上界；主核有 `TOAST` 的压缩阈值与 `pg_column_size`，能回答「压缩省了多少、误差多大」——**压缩的可观测性 faiss 明显不足**。

对 agent 工程最直接的价值有五条。其一，**分段压缩要等长切分**：`d % M == 0` 把约束前移。其二，**子空间独立训练天然并行**：用 OpenMP 加速。其三，**为向量化让步**：别用直觉否定冗余缓冲。其四，**多级搜索模式**：给精度/速度梯度。其五，**压缩要有质量度量**：agent 的向量压缩要能报告误差与收益。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `faiss/impl/ProductQuantizer.cpp` | `ProductQuantizer` | 子空间量化核心（978 行） |
| `faiss/impl/ProductQuantizer.cpp` | `set_derived_values` | dsub/code_size/ksub 推导与校验 |
| `faiss/impl/ProductQuantizer.cpp` | `compute_code` | 量化编码（SIMD 派发） |
| `faiss/impl/ProductQuantizer.cpp` | `decode` | 质心重建 |
| `faiss/IndexPQ.cpp` | `IndexPQ` | PQ 索引与四搜索模式（1032 行） |
| `faiss/IndexPQ.cpp` | `ST_PQ` | 默认 ADC 搜索模式 |

## 参考

- [faiss 源码：ProductQuantizer.cpp](https://github.com/facebookresearch/faiss/blob/main/faiss/impl/ProductQuantizer.cpp)
- [faiss 源码：IndexPQ.cpp](https://github.com/facebookresearch/faiss/blob/main/faiss/IndexPQ.cpp)
- [PQ 原始论文（Jégou et al.）](https://hal.inria.fr/inria-00548536)
- [PostgreSQL TOAST 文档](https://www.postgresql.org/docs/current/storage-toast.html)

## 与主核 / AI 的关系

faiss 的 PQ 压缩与主核（多模态数据库内核 `engine/db/`）的向量存储在「**用紧凑表示换空间，同时保留可接受的访问语义**」上同构——主核的 `vstore` 列式存储与 TOAST 压缩是同一类取舍。

**「code_size = ceil(nbits*M/8)」对应主核的 `vstore` 定长记录**：`vstore.h` 规定每向量 `dim × 4` 字节、页内连续；faiss 用 1 字节码替代 128×4 字节——**都是用固定长度换算术寻址**，区别在主核保留 fp32 精度，faiss 选择有损压缩。

**「dsub = d/M 子空间」对应主核的 TOAST 分块**：大字段被切成 chunk 分别压缩存储，PQ 把向量切成子空间分别量化——**都是「分而治之的压缩」**。

**「polysemous 汉明粗筛」对应主核的 `pg_locks` / 前缀索引式粗过滤**：先用一个便宜的近似判据筛掉大部分候选，再精算；主核用索引键先定位再回表。

**「reconstruct 返回质心近似」对应主核的 TOAST 解压**：都是有损/无损还原路径，但主核的 `pg_column_size` 能查压缩收益，faiss 没有等价指标。

对 agent 工程最直接的价值有五条。其一，**切分约束前移**：`d % M == 0` 在构造期报错。其二，**子空间并行训练**：M 个独立任务天然可并行。其三，**尊重底层优化**：冗余缓冲可能换来向量化收益。其四，**多搜索模式**：给精度/速度梯度。其五，**压缩可度量**：agent 应报告压缩率与误差。
