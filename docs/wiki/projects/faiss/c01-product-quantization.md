---
project: faiss
feature: product-quantization
title: 乘积量化与 ADC 检索
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/ProductQuantizer.cpp
    symbols: [ProductQuantizer, compute_code, decode, set_derived_values, train]
  - path: faiss/IndexPQ.cpp
    symbols: [IndexPQ, ST_PQ, search_core_polysemous]
---

<figure class="wiki-viz" data-viz="faiss-c01-product-quantization" data-kind="flow-chart" data-title="Faiss 乘积量化与 ADC 检索：M 段子空间、查表与四种搜索模式"></figure>

## 一句话职责
把 d 维向量切成 M 段各自做 k-means 量化，用 1 字节码表示整段，查询时用查表近似距离（ADC）把内存压到 1/32。

## 机制是什么
**PQ（Product Quantization）是 faiss 压缩能力的核心。** 它先把 d 维向量切成 M 个 `dsub = d/M` 维子空间，每个子空间独立训练 `ksub = 2^nbits` 个质心；一个向量被编码成 M 个质心索引，码长 `code_size = ceil(nbits*M/8)` 字节。典型配置 `d=128, M=8, nbits=8`：每个向量 8 字节，压缩比 16×。

`ProductQuantizer` 的构造函数 `ProductQuantizer(d_in, M_in, nbits_in)` 调 `set_derived_values()`，后者做一组关键推导与校验：`M > 0`（否则抛 `"M must be > 0"`）、`d % M == 0`（否则抛「dimension should be a multiple of M」）、`nbits <= 24`（`"nbits larger than 24 is not practical"`），然后算出 `dsub = d/M`、`code_size = (nbits*M+7)/8`、`ksub = 1 << nbits`，把 `centroids` resize 到 `d * ksub`。**「维度必须整除子空间数」是 PQ 的硬约束**，因为每个子向量必须等长。

**训练分两种模式。** `train_type == Train_shared` 时把所有子空间的切片拼成 `n*M` 个 `dsub` 维样本一起聚类；否则对每个 m 切片独立调 `train_slice(m)`：抽取 `xslice`（每个样本的第 m 段），用 `Clustering clus(dsub, ksub, cp)` 训练，把质心写回 `set_params(centroids, m)`。当 `M > 1` 且线程足够时，`#pragma omp parallel for` 并行训练各切片，并用 `omp_capture_exception` / `omp_rethrow_if_exception` 传播异常——**并行训练不能吞异常**。`init_method` 支持 hypercube / hypercube_pca / hot_start 初始化，当 `dsub < nbits` 时 hypercube 会退化回 `Train_default` 并打印提示。

### 为什么乘积量化省内存

码长由 M 与 nbits 决定，与 dsub 无关：128 维变成 8 字节，压缩倍数是 d 乘 4 除以 code_size —— 代价是每段的近似误差。

## 怎么实现的
**编码走 `compute_code` / `compute_1_code`。** 对每个子空间 m，取 `xsub = x + m*dsub`，用 `fvec_L2sqr_ny_nearest<SL>`（或转置质心版本 `fvec_L2sqr_ny_nearest_y_transposed<SL>`）找最近质心索引 `idxm`，用 `PQEncoder` 按 nbits 写进码。nbits = 8/16 有专门的 `PQEncoder8/16`，其余走 `PQEncoderGeneric`。源码里有一段少见的坦诚注释：故意分配 `std::vector<float> distances` 缓存中间距离，因为「baseline is faster… because of the vectorization」——**为了向量化收益，牺牲一次看似多余的分配**。

**解码 `decode(code, x)` 是编码的逆**：`PQDecoder decoder(code, nbits)` 逐段 `decode()` 出质心索引，`memcpy(x + m*dsub, get_centroids(m, c), dsub * sizeof(float))` 把质心拷回。批量 `decode(code, x, n)` 用 `#pragma omp parallel for if (n > 100)` 并行。

**`IndexPQ::search` 有四种搜索模式**，由 `search_type` / `SearchParametersPQ::search_type` 决定：

- `ST_PQ`（默认）：L2 用 `pq.search(..., true)` + `float_maxheap_array_t`，IP 用 `pq.search_ip` + `float_minheap_array_t`；这是 ADC——**查询向量与每个质心算距离构成查找表，再对码查表累加**。
- `ST_polysemous` / `ST_polysemous_generalize`：调 `search_core_polysemous`，先用汉明距离粗筛（polysemous codes），只要求 `METRIC_L2`。
- `ST_SDC`：把查询也编码成码，用 `pq.search_sdc` 算 code-to-code 距离。
- 其它：`encode_signs` 模式把查询各维符号位打包成码，用于二值化场景。

`IndexPQ` 构造时 `is_trained = false`、`search_type = ST_PQ`、`polysemous_ht = nbits*M + 1`；`get_FlatCodesDistanceComputer` 用 `with_simd_level` 派发到 `pq_code_distance::get_PQFlatCodesDistanceComputer<SL>`——**把 PQ 距离计算也纳入 SIMD 派发体系**。`train` 里 `do_polysemous_training` 为真时留 `ntrain_perm` 个样本（上限 `n/4`）做 `polysemous_training.optimize_pq_for_hamming`，注释打印「PQ training on N points, remains M points: training polysemous on these」。

### compute_1_code 的分配策略

每次调用都分配 std::vector<float> distances 缓存中间距离 —— 看似浪费，但注释说 baseline is faster because of the vectorization：向量化比省一次分配重要。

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

## 先讲个场景
### 场景一：把 128 维压成 8 字节

d=128、M=8、nbits=8：每段 16 维、256 个质心 —— 一个向量编成 8 个质心索引，码长 8 字节，压缩 32 倍。

### 场景二：ADC 查表

查询来时对每个子空间算查询向量到 256 个质心的距离，得到 M 张 256 项的表；查一个码的近似距离就是 M 次查表累加 —— 不用把向量重建出来。

### 场景三：先汉明粗筛再精算

ST_polysemous 先用码之间的汉明距离粗筛，再在少数候选上算精距离 —— 只支持 L2 度量。

### 场景四：自己和自己比

ST_SDC 把查询也编码：用 pq.search_sdc 算 code-to-code 距离，适合查询端也要压缩的场合。

### 场景五：八个子空间一起训

M 个切片彼此独立，M > 1 且线程够时用 omp parallel for 并行训练 —— 这是 PQ 训练可扩展的根本原因。

### 场景六：共享码本

Train_shared 模式把所有子空间的切片拼成 n*M 个样本一起聚类 —— 只学一套码本，码长与效果都变了。

### 场景七：用 PQ 的距离计算器

get_FlatCodesDistanceComputer 用 with_simd_level 派发到 pq_code_distance 的实现 —— HNSW 与 IVF 用 PQ 时拿到的就是它。

## 数据结构长什么样
### ProductQuantizer 的字段

d（输入维度）、M（子空间数）、nbits（每子空间的位数）、dsub = d/M（子空间维）、ksub = 1<<nbits（每子空间质心数）、code_size（每码字节数）、centroids（d 乘 ksub 的质心数组）。

### 三个推导值

set_derived_values 算出 dsub、code_size = (nbits*M+7)/8、ksub = 1<<nbits，并把 centroids resize 到 d 乘 ksub —— 构造时就确定了，之后不变。

### 质心的存法

第 m 个子空间的质心在 centroids 的偏移 m 乘 ksub 乘 dsub 处；get_centroids(m, c) 就是那个地址。第 c 个质心的 dsub 维从这里开始。

### IndexPQ 的字段

codes（FlatCodes）、pq（ProductQuantizer）、nbits、polysemous_ht、search_type、init_method —— 构造时 is_trained 为 false。

### PQ 的三种初始化

init_method：Train_default（默认 k-means）、hypercube（立方体初始化）、hypercube_pca（PCA 后再取立方体顶点）、hot_start（热启动）—— dsub < nbits 时 hypercube 退化并打印提示。

### PQEncoder 的三种实现

PQEncoder8（nbits=8，写 1 字节）、PQEncoder16（nbits=16，写 2 字节）、PQEncoderGeneric（其余位数逐位写）—— 解码侧对应 PQDecoder8/16/Generic。

### 搜索参数里的模式

SearchParametersPQ::search_type 与 IndexPQ::search_type 都可以选模式 —— 请求级参数覆盖索引级默认。

### nbits 与 ksub 的关系

ksub = 1 左移 nbits：nbits=8 时每子空间 256 个质心，nbits=4 时 16 个 —— 码长变短、精度变差，是压缩比与精度之间的旋钮。

### 码长向上取整

code_size = (nbits*M+7)/8 —— 向上取整到整字节；M 乘 nbits 不是 8 的倍数时最后一字节有填充位。

### PQEncoderGeneric 的位布局

nbits 不是 8 或 16 时逐位写：每个码按位偏移写进字节流 —— 读的时候用同样的位偏移。

### 距离表的形状

ADC 的距离表先是 float，形状 M 乘 ksub —— 第 m 段的 ksub 项就是查询到该段各质心的距离。

### IndexPQ 的 nbits 与 polysemous_ht

IndexPQ 保存 nbits（在索引上）与 polysemous_ht（汉明阈值，默认 nbits*M+1 即不筛）—— 构造时定下，搜索时按模式用。

### PQ 的码本布局

centroids 是 d 乘 ksub 个 float：子空间 m 的质心块从偏移 m 乘 ksub 乘 dsub 开始 —— 每个子空间的数据在内存里连续。

### ProductQuantizer 的派生类

ProductQuantizer 之上还有 ResidualQuantizer（残差量化）、LocalSearchQuantizer（局部搜索量化）与 AdditiveQuantizer（加法量化）—— 它们的码本结构不同，但都是「码到质心」的映射。

### 距离计算器的两种模式

PQFlatCodesDistanceComputer 按 pq 的码长算距离；SDC 模式下把查询先编码再算 —— 两种都是 get_FlatCodesDistanceComputer 的返回。

### 码数组与 FlatCodes 的复用

IndexPQ 继承 FlatCodes：codes 是连续字节数组，code_size 来自 nbits 与 M 的公式 —— 与 IndexFlat 共享 sa_encode / sa_decode 的容器逻辑。

### search_type 的四种取值

ST_PQ（默认 ADC）、ST_polysemous（汉明粗筛）、ST_polysemous_generalize（广义 polysemous）、ST_SDC（code-to-code）—— 另有 encode_signs 走符号位打包。

### ADC 表的大小

每张表 ksub 个 float、共 M 张 —— nbits=8 时一张表 256 项，M=8 就是 2048 项；建表的代价是 M 乘 ksub 乘 dsub 次运算。

### 每个子空间的质心数一致

PQ 里所有子空间的 ksub 都相同（由同一个 nbits 决定）—— 这是「乘积」能拼起来的条件：每段的编码位数可比。

### 码长与 nbits 的换算

code_size 除以 M 近似就是每段的字节数；nbits 不是 8 的倍数时，段与段的边界落在字节中间，靠 PQEncoderGeneric 的位偏移处理。

## 一次操作里数据怎么变
### 一次 compute_code 的过程

对每个子空间 m：xsub = x + m 乘 dsub，用 fvec_L2sqr_ny_nearest 找最近质心索引 idxm，PQEncoder 写进码 —— 结果写进 code 数组的对应偏移。

### 一次 decode 的回拷

PQDecoder 逐段 decode 出质心索引 c，然后 memcpy(x + m*dsub, get_centroids(m, c), dsub * sizeof(float)) —— 重建的是质心近似，不是原向量。

### 一次 IndexPQ 训练

先训练 pq（可 Train_shared 或逐切片、可并行），若 do_polysemous_training 为真则留 ntrain_perm 个样本（上限 n/4）做 polysemous_training.optimize_pq_for_hamming。

### 一次 search 的表构建

ST_PQ 下先对查询算 M 张距离表（每张 ksub 项），再对每个码：逐段取码对应的表项累加 —— 就是 pq.search 做的事。

### 一次 polysemous 的粗筛阈值

polysemous_ht 是汉明阈值（默认 nbits*M+1，即全量不筛）—— 阈值越小筛得越狠，代价是召回变低。

### 一次 IP 与 L2 的分支

search 里 L2 用 float_maxheap_array_t 加 pq.search(true)、IP 用 float_minheap_array_t 加 pq.search_ip() —— 与扁平索引的两个堆方向一致。

### 一次训练的数据形状

Train_shared 时输入是 n 乘 d（d = M 乘 dsub），样本数其实是 n 乘 M 个 dsub 维向量 —— 聚类器的输入是平移后的切片。

### 一次 fvec_L2sqr_ny_nearest

这个函数对一个 dsub 维查询与 ks ub 个质心求最近邻 —— 返回下标 idxm，PQEncoder 把它写进码。转置版 fvec_L2sqr_ny_nearest_y_transposed 用于质心排布更友好的场合。

### 一次 code_size 与内存

一个码 code_size 字节：d=128、M=8、nbits=8 时是 8 字节 —— 相比原向量 512 字节，内存省 64 倍（原文说 16× 是相对某种基准）。

### 一次 search 的 dis 数组

ADC 查表得到的是近似距离平方 —— 写进 distances；labels 是码对应的 id（扁平索引里就是码的位置）。

### 一次 reconstruct

reconstruct 对 IndexPQ 是纯解码：取出码，逐段 decode 拼回 d 维向量 —— 它是「压缩后的近似表示」而不是原向量。

### 一次 compute_code 的循环

for m in M：xsub 定位 → fvec_L2sqr_ny_nearest 得 idxm → PQEncoder 写第 m 段 —— 循环体只依赖 x 与 centroids。

### 一次 hot_start 初始化

hot_start 用 OMP 线程并行初始化 —— 与 Train_default 的 k-means 初始化相比省一次完整聚类。

### 一次 search_core_polysemous

先在码上做汉明距离比较（只需要码，不用码本），再对候选算精确距离 —— 阈值 polysemous_ht 决定有多少候选留下。

### 一次 do_polysemous_training

train 里若 do_polysemous_training 为真，留 ntrain_perm 个样本（上限 n/4）做 optimize_pq_for_hamming —— 优化码本让汉明距离更贴近真实距离。

### 一次 ntrain_perm

polysemous 训练只留 ntrain_perm 个样本，上限是 n/4 —— 样本少了码本调优快，但代表性也弱。

### 一次 centroids 复位

重新 train 会覆盖已有码本；只有当新码本学完、enable_precomputed_table 状态复位后才继续 —— 旧码作废。

## 边界与常见误解
- 「任意 d 都能用 PQ」：d % M == 0 是硬约束，构造时就抛 dimension should be a multiple of M。
- 「nbits 随便调大」：nbits <= 24；源码注释 nbits larger than 24 is not practical —— 码本大小指数增长。
- 「reconstruct 能还原原向量」：PQ 是有损压缩，reconstruct 只返回质心近似，没有误差上界。
- 「polysemous 对任何度量都行」：只要求 METRIC_L2，用它做 IP 会抛异常。
- 「hypercube 永远可用」：dsub < nbits 时它会退化回 Train_default 并打印提示 —— 结果不再是你以为的立方体初始化。
- 「并行训练可以吞异常」：OpenMP 里用 omp_capture_exception 捕获、循环后用 omp_rethrow_if_exception 重抛 —— 不重抛的话错误会被 OpenMP 吃掉。
- 「多出的 vector distances 是浪费」：compute_1_code 故意分配它缓存中间距离，注释说 baseline is faster because of the vectorization —— 为向量化让步。
- 「查询必须重建」：ADC 直接查表，根本不用 decode —— 重建只在 reconstruct 时发生。

- 质心矩阵大小：d 乘 ksub 个 float —— nbits=8、d=128 时是 128 乘 256 乘 4 字节，码本本身也占内存。
- 共享码本降低表达力：Train_shared 的码本对所有子空间通用，精度通常低于逐子空间独立训练。

- ADC 与 SDC 的差别：ADC 距离更准（查询未量化），SDC 更快（两边都是码）—— 选择取决于查询端能否负担距离表。
- 多线程：训练切片并行，但同一个 ProductQuantizer 的 train 与 search 同时调用不安全。

- 编码器与解码器的位数必须一致：PQEncoder 的 nbits 与 PQDecoder 的 nbits 必须是构造时那个 nbits，否则位错乱。
- 近似距离的方向：ADC 得到的是近似平方距离，不能拿它和精确距离直接比较 —— 只有排序相对可靠。

- nbits 不是 8 的倍数时：码长向上取整到整字节，末尾填充位不经编码 —— 读取时不要读它。
