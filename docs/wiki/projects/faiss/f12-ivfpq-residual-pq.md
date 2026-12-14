---
project: faiss
feature: ivfpq-residual-pq
title: IVFPQ 残差乘积量化编码：减中心、切段编码、查表估距
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexIVFPQ.cpp
    symbols: [IndexIVFPQ, train_encoder, compute_residuals, encode_vectors, decode_multiple, reconstruct_from_offset, precompute_table, by_residual]
  - path: faiss/IndexIVFPQ.h
    symbols: [IndexIVFPQ, use_precomputed_table, scan_table_threshold, precomputed_table]
  - path: faiss/impl/ProductQuantizer.cpp
    symbols: [ProductQuantizer, set_derived_values, compute_code, decode, compute_codes, dsub, ksub, code_size]
  - path: faiss/impl/ProductQuantizer.h
    symbols: [ProductQuantizer, centroids, dsub, ksub, M, nbits]
  - path: faiss/IndexIVF.cpp
    symbols: [train, train_q1, train_encoder, compute_residual_n, by_residual]
  - path: faiss/impl/index_write.cpp
    symbols: [write_index, write_ivf_header]
  - path: faiss/impl/index_read.cpp
    symbols: [read_index, read_index_up]
---

# IVFPQ 残差乘积量化编码：减中心、切段编码、查表估距

## 先讲个场景

你写 `IVF1024,PQ16` 建索引，`d = 128`、`nbits = 8`。灌库之后你做三件事：把一条向量 `reconstruct` 出来，发现它和原向量不完全一样；调 `search` 拿到的距离，和拿解码向量手算的 L2 也对不上；最后你把 `index_factory` 里的 `PQ16` 换成 `Flat`，内存从每向量 16 字节涨到 512 字节，召回却只高了几个点。

这三个现象都指向同一条路径。`IVFPQ` 入库时不是把向量原样写进桶，而是先减去所属粗中心得到**残差**，再把残差切成 `M = 16` 段、每段 8 维，对每段在一个有 256 个子中心的码本里找最近的一个，记下它的编号——一条向量最后只剩 16 个字节的编号串。查询时它没有把向量解码回来再算，而是先把查询向量对 256 个子中心的距离算成一张表，再用桶里的字节码逐段查表累加，得到近似距离。

于是有三个必须回答的问题：残差为什么比原向量好编码？一个字节的编号怎么还原出 8 维浮点？以及查询时那张距离表到底省了什么？这一页沿 `IndexIVFPQ` 的真实实现，把「减中心 → 切段编码 → 查表估距」三步逐段拆开，并交代有损究竟发生在哪一步。

## 一句话职责

`IndexIVFPQ` 在 IVF 粗分桶之上叠加乘积量化：训练时先学粗中心，再对每条训练向量的**残差**学 `M × 2^nbits` 个子中心；入库时把残差切成 `M` 段各找一个最近子中心、只存编号（`code_size = (nbits*M+7)/8`）；查询时预先算好查询对各子中心的距离表，扫桶时按字节码查表累加得到近似距离。它是 IVF 家族里「内存换精度」这条轴上最典型的编码型倒排。

## 机制是什么

### 两级量化的第二级：残差 PQ

IVF 的第一级把空间切成 `nlist` 个 Voronoi 单元，第二级在每个单元内部把残差压成定长码。`IndexIVFPQ` 的构造函数把 `by_residual` 设成 `true`、`code_size` 设成 `pq.code_size`、`is_trained` 设成 `false`——与 `IndexIVFFlat` 的「不压缩」形成镜像。残差编码的动机是：减去粗中心后，向量集中在零附近、动态范围变小，用同样的 `nbits` 量化，误差比直接编码原向量低。

### 乘积量化的切段原理

`ProductQuantizer::set_derived_values` 把三个关键量一次算出来：

```cpp
FAISS_THROW_IF_NOT_MSG(d % M == 0, "The dimension of the vector ... multiple of M");
dsub = d / M;
FAISS_THROW_IF_MSG(nbits > 24, "nbits larger than 24 is not practical.");
code_size = (nbits * M + 7) / 8;
ksub = 1 << nbits;
centroids.resize(mul_no_overflow(d, (size_t)ksub, "PQ centroids"));
```

`dsub` 是每段维数，`ksub` 是每段的子中心数，`code_size` 是一条码的字节数。对 `d=128, M=16, nbits=8`：`dsub=8`、`ksub=256`、`code_size=16`。子中心表 `centroids` 的形状是 `d × ksub`，按段组织：第 `m` 段的 256 个子中心各 8 维，存在 `get_centroids(m, j)` 指向的连续区。**编码一条向量就是为 16 个 8 维切片各选一个子中心编号**。

### 编码究竟丢了什么

PQ 是有损的：每段用 `nbits` 位在 `ksub` 个离散子中心里挑一个，段内 8 个浮标的真实取值被替换成那个子中心。误差 = 原残差与所选子中心之差，逐段累加成整体量化误差。加残差之前还减了粗中心，粗中心若用有损量化器（不是 `IndexFlatL2`），`reconstruct` 出来的中心本身带误差，会一并带进残差。**有损发生在两处**：粗中心的重构精度、以及每段的子中心近似。

### 查询侧的距离表（ADC）

查询不解码桶内码。它先算查询向量每个 8 维切片到该段 256 个子中心的距离，得到 `M × ksub` 张表；扫一条码时，第 `m` 个字节 `c_m` 直接索引第 `m` 行的第 `c_m` 个值，把 `M` 个值加起来就是近似距离。这就是 ADC（asymmetric distance computation）——查询用真向量、库用码，两边不对称。表的大小与码长无关：`M × ksub = 16 × 256 = 4096` 个 float，一次查询算一次，桶里所有候选共用。

### 残差的三项距离分解

`IndexIVFPQ.cpp` 的注释把带残差的 L2 距离写成三项：

```
d = || x - y_C - y_R ||^2
  = || x - y_C ||^2 + || y_R ||^2 + 2*(y_C|y_R) - 2*(x|y_R)
```

第一项是查询到粗中心的距离，粗搜索阶段已经算好（`coarse_dis`）；第二项只依赖 PQ 子中心，与查询无关，可以预計算；第三项是经典的查询对子中心的距离表。`use_precomputed_table` 为 0（默认）时自动选择是否把第二项提前算好——这是「用内存换扫描时间」的开关，与量化误差无关。

### 上下游位置

`IndexIVFPQ` 继承 `IndexIVF`，训练走基类 `train` 的两阶段骨架：基类 `train_q1` 学粗中心，残差分支算出残差后调 `IndexIVFPQ::train_encoder`（内部 `pq.train`）。入库走基类 `add` → `add_core` → `encode_vectors`；查询走基类 `search_preassigned` → `get_InvertedListScanner` 造出 PQ scanner。IVFPQ 自己的贡献集中在「编码器」与「scanner」两端。

<figure class="wiki-viz" data-viz="faiss-ivfpq-residual-segments" data-kind="array-segments" data-title="残差切段后逐段编码：每段八维一个字节码，编码长度等于段数"></figure>

## 数据结构长什么样

### `IndexIVFPQ` 的字段

```cpp
struct IndexIVFPQ : IndexIVF {
    ProductQuantizer pq;              // d, M, nbits, centroids, dsub, ksub, code_size
    bool use_precomputed_table;       // 0 自动 / -1 关闭 / 1 紧凑 / 2 MultiIndexQuantizer
    AlignedTable<float> precomputed_table;
    size_t scan_table_threshold;      // 小表直接算、大表查表的阈值
    // 继承：by_residual=true, code_size=pq.code_size, quantizer, invlists, direct_map
};
```

构造函数的顺序值得注意：`IndexIVF(..., code_size_in=0, ...)` 先用 0 建桶后端，再 `code_size = pq.code_size`，若 `own_invlists_in` 为真则回填 `invlists->code_size = code_size`。这样桶后端观察到的步长与 PQ 编码器一致。`is_trained` 显式置 false，`by_residual` 置 true，`use_precomputed_table` 与 `scan_table_threshold` 都置 0——默认不预计算、每次按距离表扫描。

### PQ 子中心表的布局

`centroids` 是长度 `d * ksub` 的 float 数组，但逻辑上按段切块：第 `m` 段的子中心起点是 `get_centroids(m, 0)`，第 `j` 个子中心占 `dsub` 个 float。编码时第 `m` 段只在本段的 `ksub` 个子中心里找最近者，**不能跨段选**——这是「乘积」的含义：`M` 个子空间独立的码本，组合空间是 `ksub^M`，但存储只需 `M × ksub × dsub` 个中心。

### 一条码的字节布局

`nbits = 8` 时 `code_size = M`，第 `m` 个字节就是第 `m` 段的子中心编号（0..255）。`nbits = 16` 时 `code_size = 2M`，每两段各占 2 字节；其他 `nbits` 走 `PQEncoderGeneric` 按位打包。`sa_decode` 在带桶号前缀时按 `codes + i*(code_size + coarse_size)` 寻址，先 `decode_listno` 取桶号，再 `pq.decode(code + coarse_size, xi)`，最后加回粗中心。

### 三个派生量如何互相约束

`d`、`M`、`nbits` 三个构造参数一旦给定，`dsub`、`ksub`、`code_size` 就被唯一确定，调用方不能直接改后三者。这组约束解释了选型时的连锁反应：增大 `M` 会让 `dsub` 变小（每段更细、误差更低）但 `code_size` 变大；增大 `nbits` 会让 `ksub` 指数增长（每段更精细）同时把码长按 `(nbits*M+7)/8` 抬高。`centroids` 表占 `d * ksub` 个 float，与 `M` 无关——因为无论切几段，`d` 个维度上每段都有 `ksub` 个中心，总数都是 `d × ksub`。真正随 `M` 增长的是「段数」而不是「中心总数」：子空间越多，同样的中心预算被分摊到更窄的维度上，逼近能力越强。把这三个公式记牢，就能在训练前估算一条码几字节、码本占多少内存、距离表多大，而不用先建索引试错。

### 残差数组的形状

`compute_residuals` 分配 `new float[n * d]`，用 OpenMP（`n > 1000` 时并行）逐条算：`list_nos[i] < 0` 的填全零残差，否则 `quantizer->compute_residual(x + i*d, residuals + i*d, list_nos[i])`。训练侧的 `compute_residual_n` 是同一语义的批量版。残差数组是临时的——训练完或入库完即释放，桶里只留字节码。

分配失败（`list_no < 0`）的向量没有粗中心可减，代码用 `memset` 把它的残差整段填成零再照常编码。这样它仍占一条码、仍能进直接映射，但解码时 `reconstruct` 会拿一个无效桶号去取中心——所以这类条目本就不该被期望能精确重构。这个处理与 `IndexIVFFlat` 把失败向量记成 `(-1, 0)` 映射是同一种「不丢弃、但不保证可还原」的防御策略。残差数组的临时性也意味着：批量入库时它是 `n * d` 个 float 的峰值内存，n 很大时这笔开销需要先算进去，否则容易在 `add` 阶段 OOM。

### 预计算表的两种形态

`initialize_IVFPQ_precomputed_table` 在 `use_precomputed_table == 0` 时自动选：若度量不是 L2 或 `by_residual` 为假，打印提示并把表 resize 为 0（不抛异常）；若粗量化器是 `MultiIndexQuantizer` 且 `pq.M % miq->pq.M == 0`，选 type 2（紧凑表，大小 `cpq.ksub × M × ksub`）；否则估算 type 1 大小 `nlist × M × ksub × sizeof(float)`，超过 `precomputed_table_max_bytes`（默认 2GB）就放弃，没超选 type 1。`use_precomputed_table == -1` 显式关闭。

<figure class="wiki-viz" data-viz="faiss-ivfpq-encode-machine" data-kind="step-machine" data-title="编码器把残差映射成字节码：逐段找最近子中心写码，解码再拼回近似残差"></figure>

## 怎么实现的

### 第一步：训练入口与两级分工

`IndexIVFPQ` 不重写 `train`，继承 `IndexIVF::train`。后者先 `train_q1` 学粗中心（把 `nlist` 个中心装进 `quantizer`），再抽样、按 `by_residual` 分叉：为真时 `quantizer->assign` 算每条训练向量的桶号、`compute_residual_n` 算残差，然后 `train_encoder(n, residuals, assign)`；为假时直接 `train_encoder(n, tv.x, nullptr)`。最后一行 `is_trained = true`。两段训练之间的「粗好了、细没好」状态靠 `is_trained` 的写入顺序保证，抢跑的 `add` 会被 `add_core` 拦下。

### 第二步：`train_encoder` 的三件事

`IndexIVFPQ::train_encoder` 的函数体只有十几行，按顺序做三件事：其一，`pq.train(n, x)`——把残差喂给乘积量化器，对 `M` 个子空间各跑一次 k-means 学出 `ksub` 个子中心；其二，若 `do_polysemous_training` 为真，用 `PolysemousTraining::optimize_pq_for_hamming` 对码本做汉明距离优化（多义性重排的前置，不改变 `code_size`）；其三，若 `by_residual` 为真，调 `precompute_table()` 准备查询侧的预计算表。注意第三件事在训练末尾就做，因为粗中心此时已经就位。

### 第三步：`ProductQuantizer::train` 的切片

`pq.train` 的主体是一个按段并行的循环：对第 `m` 段，分配 `n * dsub` 的 `xslice`，把第 j 条向量的第 m 段 `x[j*d + m*dsub .. +dsub]` memcpy 进去，造一个 `Clustering(dsub, ksub, cp)`，用 `IndexFlatL2(dsub)` 当分配器跑 k-means，训完把子中心 `set_params` 写回 `centroids` 的第 m 块。若 `dsub < nbits` 会退回默认训练（超立方条件不成立），并打印提示。M 段彼此独立，所以整个循环可按段并行——`M = 16` 就是 16 次小 k-means，每次只吃 8 维切片。

### 第四步：训练样本上限

`train_encoder_num_vectors()` 被覆盖成 `pq.cp.max_points_per_centroid * pq.ksub`。对 `nbits=8`、`ksub=256`、`max_points_per_centroid=256`（默认量级），上限是 65536 条——PQ 的子码本不需要看全量训练集就能收敛。基类 `train` 用 `fvecs_maybe_subsample` 在粗量化阶段之后对这个上限抽样，只影响细编码阶段；粗量化器仍按它自己的 `max_points_per_centroid` 抽样。两级抽样互不干扰。

### 第五步：入库的残差计算

`add_core` 转发到 `add_core_o`，后者在写桶前调 `encode_vectors`。`encode_vectors` 按 `by_residual` 分叉：为真时先 `compute_residuals(quantizer, n, x, list_nos)` 得到 `n*d` 的残差数组，再 `pq.compute_codes(to_encode.get(), codes, n)`；为假时直接 `pq.compute_codes(x, codes, n)`。`include_listnos = true` 时还要在每条码前插一段桶号：它从后往前遍历（`for i = n-1; i >= 0; i--`），先 `memmove(code + coarse_size, codes + i*code_size, code_size)` 给前缀腾位置，再 `encode_listno(list_nos[i], code)` 写桶号——倒序遍历正是为了避免前移时覆盖尚未处理的码。

### 第六步：`compute_codes` 的两条路径

`ProductQuantizer::compute_codes` 按 `dsub` 分路：`dsub >= 16` 时用距离表路径——先算每条对每段 `ksub` 个子中心的距离（`dis_tables` 形状 `n * ksub * M`），再 `compute_code_from_distance_table` 从表里挑每段的极小值编号；`dsub < 16` 时逐条直接 `compute_code`，按 `nbits` 分派到 `PQEncoder8/16/Generic`。前者用 BLAS 批量算距离、适合常见的 8 维以上切片；后者省掉整块距离表、适合小 dsub。样本量大于 `product_quantizer_compute_codes_bs`（默认 256K）时按块递归处理，控制临时内存。

### 第七步：`compute_code` 的编码细节

`compute_code` 按 `nbits` 用 `with_simd_level_with_sve` 分派：`nbits=8` 走 `compute_1_code<PQEncoder8, SL>`，把每段的子中心编号写成一个字节；`nbits=16` 走 `PQEncoder16` 写两个字节；其余走 `PQEncoderGeneric` 按位打包。编码动作本身是「对第 m 段，在 `get_centroids(m, ·)` 的 `ksub` 个 8 维向量里找与切片距离最小者，把它的一进制编号写进 `code[m]`」。这一步就是**有损发生的时刻**：真实切片被它的最近子中心代表。

### 第八步：查询时的 ADC 距离表

查询侧 `get_InvertedListScanner` 最终调用 `pq_code_distance::make_IVFPQInvertedListScanner<SL>(*this, store_pairs, sel, mode)`，其中 mode 默认 `Precomputed`。scanner 在 `set_query` 时算好查询对子中心的距离表；扫桶时对每条码逐段查表累加。表只在查询开始时算一次，桶内所有候选共用——这正是 ADC 的省算之处：**距离计算次数从「候选数 × d」降为「ksub × M + 候选数 × M」**，后者与维数无关。

### 第九步：预计算表省掉哪一项

`initialize_IVFPQ_precomputed_table` 先算每个 PQ 子中心的平方范数 `r_norms[m*ksub+j] = fvec_norm_L2sqr_dispatch(get_centroids(m,j), dsub)`。type 1 对每个粗中心 i：`quantizer->reconstruct(i, centroid)` 取回中心，算 `pq.compute_inner_prod_table(centroid, tab)` 得到 `2*(y_C|y_R)` 那一项，再用 `fvec_madd_dispatch(m_ksub, r_norms, 2.0, tab, tab)` 把 `||y_R||^2` 加进去。扫描时把这张表与查询距离表相加，就凑齐三项中的第二、三项，第一项由粗搜索给出。表只在 L2 + by_residual 时有意义，其他条件不满足就跳过——**跳过是优化降级，不是错误**。

### 第十步：重构把中心加回来

`reconstruct_from_offset(list_no, offset, recons)` 用 `InvertedLists::ScopedCodes` 取单条码，`pq.decode(sc.get(), recons)` 把 16 个字节还原成 16 段子中心拼成的近似残差；若 `by_residual` 为真，再 `quantizer->reconstruct(list_no, centroid)` 取回粗中心，逐维 `recons[i] += centroid[i]`。`decode_multiple` 是批量版：先 `pq.decode(xcodes, x, n)`，再对每条 `reconstruct(keys[i], centroid)` 加回。**「存中心编号不可缺少」在这里体现得最直接**——少了 list_no，解码出来的只是残差，不是原向量。

### 第十一步：`by_residual` 的训练/入库一致性

`by_residual` 是公开字段，但训练与入库必须用同一个值。训练时它为 true，PQ 码本学的是残差；若入库前改成 false，`encode_vectors` 会对原向量直接用残差码本编码，而查询侧的预计算表也按旧的残差语义建好——结果完全错误且无任何检查。faiss 不验证这种改动，靠调用方自律。这与 `IndexIVFFlat` 把 `by_residual` 写死并显式拒绝形成对比：IVFPQ 把它当作可配置旋钮，代价是把一致性责任交给用户。

### 第十二步：从字节到近似的完整回程

把一条 128 维向量的回程写全：桶里 16 字节 `code[0..15]` → `pq.decode` 对每段用 `PQDecoder8` 读一个编号 `c_m`，memcpy `get_centroids(m, c_m)` 的 8 个 float 到 `x[m*8 ..]` → 拼成 128 维近似残差 → 加回粗中心 128 维 → 得到近似原向量。整条回程没有查表、没有算术反变换，只有「按编号取子中心 + 逐维相加」。**码本就是解码器**，这是 PQ 存储紧凑的根本原因。

### 第十三步：查询距离与重构距离为何对不上

开头第二个现象到这里有了答案：`search` 返回的距离是 ADC 近似值（查表累加），而拿 `reconstruct` 出来的向量手算 L2 是「近似向量 vs 查询」的真实距离。两者基于不同的近似：前者用子中心代表库向量但查询用真值，后者两边都是近似向量。它们通常接近但不相等——这不是 bug，而是有损编码的两个不同观测角度。`scan_table_threshold` 控制「小表直接算、大表查表」的切换，进一步说明距离计算存在多条等价实现路径。

### 第十四步：子码本的四种训练类型

`ProductQuantizer::train_type` 有四种取值，决定子中心怎么初始化。`Train_default` 是常规路径：每段独立造一个 `Clustering(dsub, ksub, cp)` 从头跑 k-means。`Train_shared` 把所有段的数据拼成 `n * M` 条、只跑一次聚类，再把结果共享给各段——当各段分布相似时能省 M 倍训练量。`Train_hypercube` 与 `Train_hypercube_pca` 用 nbits 维超立方结构初始化子中心：每个子中心的每一位取 ±某个方向的偏移，让码本在初始化时就均匀铺满空间，再迭代精修。这两者要求 `dsub >= nbits`，否则超立方放不下——`pq.train` 一进来就检查这个条件，不满足时打印 `cannot train hypercube` 并退回 `Train_default`。所以「PQ16 一定跑 16 次 k-means」只在默认训练类型下成立，换类型会改变训练次数与初始化质量。

### 第十五步：`compute_codes` 的分块与窄段特化

批量编码时 `product_quantizer_compute_codes_bs`（默认 `256 * 1024`）控制分块：样本数超过它就把输入切成块递归处理，让 `dis_tables` 这块 `n * ksub * M` 的临时缓冲不至于随全量数据膨胀。`dsub >= 16` 的距离表路径走 BLAS 批量算距离；`dsub < 16` 时逐条 `compute_code`。另有一条窄段特化：`dsub == 2` 且 `nbits` 在 3 到 7 之间时调用 `compute_PQ_dis_tables_dsub2`，因为 ksub 是 8 的倍数，可以用打包指令一次算多个子中心距离。这三条路径算出的码完全等价，只是速度与内存不同——`set_derived_values` 算出的 `dsub` 直接决定走哪条路。

### 第十六步：多义训练与扫描模式的两个开关

`train_encoder` 里 `do_polysemous_training` 为真时调 `PolysemousTraining::optimize_pq_for_hamming(pq, n, x)`：它在 PQ 码本之上优化一个汉明码，让「PQ 编号的汉明距离」与「真实向量距离」更相关，搜索期就能先用汉明距离做廉价重排，`polysemous_ht` 是那道重排阈值。它不改变 `code_size`，只是给同一批码赋予第二种可比性。查询侧 `get_InvertedListScanner` 默认以 `ScannerMode::Precomputed` 造 scanner，但重载版本接受显式 `mode`，另有 `scan_table_threshold` 决定「距离表小就直接算、大才查表」。这两个开关都不改量化语义，只改「怎么算近似距离最快」——**它们是执行策略，不是编码策略**，排障时要与 `by_residual` 这类语义开关分开看。

### 第十七步：从训练到查询的完整数据流回顾

把整条链串起来看，一次 IVFPQ 的生命周期经过四个截然不同的数据形态。训练期，粗量化器先学出 `nlist` 个中心，`pq.train` 再对残差的 M 个 8 维切片各学 256 个子中心，训练末尾顺手建好预计算表——此时桶还是空的。入库期，每条向量先 `assign` 出桶号、`compute_residual` 减中心、`compute_codes` 切成 M 段各写 1 字节，桶里最终只留这 M 个字节加一个 id，残差数组丢弃。查询期，粗量化器返回 nprobe 个最近中心，`prefetch_lists` 预取这些桶，scanner 在 `set_query` 时算好查询距离表，扫每条码时把预计算表行与查询表相加、按字节查表累加成近似距离。重构期，`pq.decode` 把 M 个字节还原成 M 段子中心拼起的近似残差，再用桶号 `reconstruct` 出粗中心加回去。四个形态——浮点向量、残差、字节码、近似还原——各自出现在明确的阶段，中间没有一步是「秘密」的。

### 第十八步：为什么 PQ 的误差可以提前预算

IVFFlat 的误差完全来自粗分桶漏检，无法在入库前量化；IVFPQ 多了一层可预算的量化误差。因为每段是独立的 k-means，可以用「残差切片到最近子中心的平均平方距离」估计单段误差，M 段相加就是一条码的期望误差——这个量只依赖码本与残差分布，与具体查询无关。这解释了为什么调 `M` 与 `nbits` 的效果可以预测：`M` 加倍让每段维数减半、子中心更贴合局部，单段误差下降；`nbits` 加一让子中心数翻倍，量化间隔减半。**误差可预算是 PQ 相对其他压缩方式的一个隐含优势**——调用方能在训练后、全库评估前就估计出精度上限，而这正是 `AutoTune` 与各种选型指南能给出建议的基础。需要强调这个估计只覆盖量化误差：粗量化器选桶时的漏检、预计算表因超阈值被跳过的执行差异、以及多义训练对码本的重排，都不在这个预算里。所以这个数字应当被当作「量化部分的期望下界」而不是整索引召回的承诺——真正决定端到端召回的，仍是分桶质量与扫描预算这两道更外部的开关。

<figure class="wiki-viz" data-viz="faiss-ivfpq-centroid-relation" data-kind="graph-relate" data-title="粗中心加近似残差等于近似原向量：解码必须先加回所属列表中心"></figure>

## 一次操作里数据怎么变

拿 `IVF4,PQ4`（`d = 8`、`M = 4`、`nbits = 8`、`dsub = 2`、`ksub = 256`、`by_residual = true`）训练并入库一条向量，看数据怎么变。为便于观察把 `ksub` 缩到 4（示意），实际是 256。

| 步 | 动作 | 残差 | 字节码 | `code_size` | 说明 |
|---|---|---|---|---|---|
| 0 | 构造完成 | — | — | 4 | `pq.code_size = ceil(8*4/8) = 4` |
| 1 | `train_q1` 学出 4 个粗中心 | — | — | 4 | 粗中心进 `quantizer` |
| 2 | `pq.train` 学 4 段子码本 | — | — | 4 | 每段 4 个 2 维子中心 |
| 3 | `precompute_table()` | — | — | 4 | 预计算表按 `nlist × M × ksub` 建 |
| 4 | `assign` + `compute_residual` | 8 维浮点 | — | 4 | 原向量减最近粗中心 |
| 5 | `pq.compute_codes` | — | 4 字节 | 4 | 每段选一个子中心编号 |
| 6 | `add_entry` 入桶 | 丢弃 | 4 字节 | 4 | 桶里只剩编号 |
| 7 | `reconstruct_from_offset` | 8 维近似残差 | — | 4 | `pq.decode` 后加回中心 |

### 残差去哪了

第 4 步的残差是临时数组，第 5 步用完即弃。桶里存的是第 5 步的 4 个字节——每段的子中心编号。所以「IVFPQ 存残差」这个说法要精确：**它存的是残差的 PQ 编码，不是残差本身**。原始残差向量只在训练与入库的短暂窗口里存在。

### 编码长度为什么等于段数

`nbits=8` 时每段正好一个字节，`code_size = M`。改成 `nbits=16`、`M=4`，`code_size = (16*4+7)/8 = 8`，仍是「每段两字节」。所以「编码长度 = 段数 × 每段字节数」，`nbits=8` 那段特例才让它看起来等于段数。切段的意义在于把 128 维的联合量化拆成 16 个 8 维独立量化，子中心表从 `2^(8*128)` 个降到 `16 × 256` 个——**用可存储的码本换可接受的误差**。

### 预计算表占多少内存

对 `IVF1024,PQ16,nbits=8`：type 1 表大小 `1024 × 16 × 256 × 4B = 16 MB`。这笔内存在训练末尾就分配，不随库大小增长。默认 `use_precomputed_table = 0` 时若表超过 2GB（`precomputed_table_max_bytes`）会放弃预计算，退回每次查询算距离表——**大 nlist 时这条开关直接决定内存与延迟的取舍**。

### 一次查询的距离表从哪来

查询侧不读桶里的码算距离，而是先备好两张表。第一张是查询向量对 256 个子中心的距离（`M × ksub` 个 float），由 `pq_code_distance::make_IVFPQInvertedListScanner` 在 `set_query` 时算好。第二张是训练末尾建的预计算表（`nlist × M × ksub`），它只依赖粗中心与 PQ 子中心、与查询无关，可以长期驻留。扫某桶的一条码时，scanner 把「该桶对应的预计算表行」与「查询距离表」相加，得到这一桶的最终距离表，再按字节码逐段取值累加。所以扫一百条码与扫一条码，建表成本是一样的——**这正是短列表不划算、长列表才回本的原因**：列表短时，一次性的建表开销盖过了逐条省下的算术。

### 误差从哪里累积

回到开头那三个现象。召回只掉几个点，是因为粗分桶基本把近邻聚在了同一个桶里，PQ 的量化误差对排序影响有限；`reconstruct` 与原向量不等，是因为每段被最近子中心替代、又加回了可能有误差的粗中心；ADC 距离与手算距离对不上，是因为一个是「真查询 vs 近似库向量」、另一个是「近似查询 vs 近似库向量」。三个现象对应三处独立的近似，互不矛盾——**把它们分开记，才能定位到底是分桶丢了召回，还是量化丢了精度**。

## 关键取舍

### 取舍一：残差编码而非原向量编码

多一次 `assign` + `compute_residual` 的开销，换更低的量化误差。对分布集中的桶，残差动态范围远小于原向量，同样 `nbits` 下误差更低。代价是要求粗量化器支持 `reconstruct`，且训练/入库/查询三处的 `by_residual` 必须一致。

### 取舍二：`M` 与 `nbits` 的权衡

`M` 越大每段维数 `dsub` 越小、子中心越能贴合局部结构，误差下降，但 `code_size` 线性增长；`nbits` 越大每段子中心越密、误差下降，但 `ksub = 2^nbits` 指数增长，子中心表与距离表同步膨胀。faiss 把两个旋钮都暴露给调用方，工厂字符串 `PQ16` 的 16 就是 `M`。

### 取舍三：预计算表的内存换时间

type 1 表随 `nlist` 线性增长，换来扫描时少算一项距离。列表短时表不划算（算表的时间盖过省的），注释明说「列表长度 > ksub*M 时更快」。`use_precomputed_table = -1` 关闭、0 自动、1/2 强制——默认自动是折中。

### 取舍四：`is_trained` 仍是两态

「粗中心好了、PQ 码本没好」的中间态仍靠 `train` 内的语句顺序保护，没有第三种布尔。任何在 `train_encoder` 前抢跑的 `add` 被 `add_core` 的 `is_trained` 守卫拦下。这是从 `IndexIVF` 继承来的设计，IVFPQ 没有改变它。

## 边界与常见误解

**误解一：以为桶里存的是残差浮点向量。** 存的是残差的 PQ 字节码（每维不足一字节），残差数组只在训练/入库时短暂存在。

**误解二：以为 `search` 返回的距离是精确 L2。** 它是 ADC 近似距离（查表累加），与拿 `reconstruct` 向量手算的距离基于不同近似，二者不相等是正常的。

**误解三：以为 `reconstruct` 不需要粗中心。** 必须先 `quantizer->reconstruct(list_no, centroid)` 取回中心再加回——少了桶号，解码结果只是残差，不是原向量。

**误解四：以为 `use_precomputed_table` 为 0 是关闭。** 恰好相反，0 是「自动选表型」；显式关闭要设 -1。条件不满足时降级为「不建表」，不抛异常。

**误解五：以为 `nbits=8` 时编码长度恒等于段数。** 它等于 `ceil(nbits*M/8)`，`nbits=8` 才恰好是 `M`；`nbits=16` 时是 `2M`。

**误解六：以为 `by_residual` 可以随时切换。** 训练、入库、查询三处必须一致；训练后改它，码本语义与预计算表全部失配，且无检查。

**误解七：以为 `d` 不必被 `M` 整除。** `set_derived_values` 用 `FAISS_THROW_IF_NOT_MSG(d % M == 0, ...)` 硬拒绝，构造期就抛，`nbits > 24` 同样被拒。

**误解八：以为预计算表随库大小增长。** 它随 `nlist`（中心数）与 `M × ksub` 增长，与 `ntotal` 无关；百万库与十万库若 `nlist` 相同，表一样大。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/IndexIVFPQ.cpp` | `IndexIVFPQ` | 构造：`code_size=pq.code_size`、`by_residual=true`、表开关默认 0 |
| `faiss/IndexIVFPQ.cpp` | `train_encoder` | `pq.train` + 多义训练 + `precompute_table()` |
| `faiss/IndexIVFPQ.cpp` | `compute_residuals` | 逐条减粗中心，`list_nos<0` 填零，OpenMP 并行 |
| `faiss/IndexIVFPQ.cpp` | `encode_vectors` | 残差→`pq.compute_codes`，倒序插桶号前缀 |
| `faiss/IndexIVFPQ.cpp` | `reconstruct_from_offset` | `pq.decode` 后加回粗中心 |
| `faiss/IndexIVFPQ.cpp` | `initialize_IVFPQ_precomputed_table` | 三项分解、两种表型、超限放弃 |
| `faiss/impl/ProductQuantizer.cpp` | `set_derived_values` | `dsub`/`ksub`/`code_size` 推导与维度校验 |
| `faiss/impl/ProductQuantizer.cpp` | `compute_code` / `decode` | 按 `nbits` 编码子中心编号、按编号拼回子中心 |
| `faiss/impl/ProductQuantizer.cpp` | `compute_codes` | 距离表路径与直接路径、`dsub<16` 分路 |
| `faiss/IndexIVF.cpp` | `train` | 两阶段骨架、残差分支、`is_trained` 置位 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`IndexIVFPQ`、`ProductQuantizer`、预计算表的源码出处，本页所有符号均来自此。
- [faiss C++ API: faiss::IndexIVFPQ](https://faiss.ai/cpp_api/struct/structfaiss_1_1IndexIVFPQ.html)：残差乘积量化索引的接口与参数说明。
- [Product Quantization 原始论文（Jégou et al.）](https://hal.inria.fr/inria-00548536)：ADC 距离表与子空间量化的理论基础。
- [faiss wiki: Lower memory footprint](https://github.com/facebookresearch/faiss/wiki/Lower-memory-footprint)：PQ/IVFPQ 的码长、压缩率与召回取舍。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）同样面对「先找参照、再压缩差值」的问题，五条工程启示：

1. **残差编码是通用的「减基线再压缩」手法。** 先减粗中心让动态范围收窄，同样位数误差更低。这个手法可推广到任何有参照点的压缩场景，但要求参照点可重构——`reconstruct` 是残差路径的隐含契约。

2. **有损要能定位到具体步骤。** IVFPQ 的误差来自粗中心重构与子中心近似两处，ADC 距离与重构距离又是两种不同观测。给 agent 设计压缩管线时，应把「误差在哪一步引入」写进 contract，而不是笼统说「有损」。

3. **旋钮的默认值决定行为分支。** `use_precomputed_table=0` 是自动选择而非关闭，`by_residual=true` 是默认开启。默认值语义必须与文档一致，否则调用方会按字面误读。

4. **组合不成立时要显式拒绝，能降级时要明确降级。** 维度不被 M 整除直接抛，预计算表条件不满足只打印提示并跳过——两种处理对应两类不同性质的约束。agent 配置系统应区分「硬约束」与「可降级优化」。

5. **表大小要能按参数预估。** `nlist × M × ksub × 4B` 这个公式让调用方在训练前就能判断内存是否够。给 agent 的压缩组件应暴露这类可计算的资源公式，而不是让使用者事后 OOM。
