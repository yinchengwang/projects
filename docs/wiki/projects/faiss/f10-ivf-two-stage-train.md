---
project: faiss
feature: ivf-two-stage-train
title: IVF 训练管线：先聚类后编码
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexIVF.cpp
    symbols: [train, train_q1, train_q1_impl, train_encoder, by_residual, quantizer]
  - path: faiss/IndexIVFPQ.cpp
    symbols: [IndexIVFPQ, train_encoder, train_encoder_num_vectors, precompute_table, by_residual]
  - path: faiss/IndexIVFFlat.cpp
    symbols: [IndexIVFFlat, train_encoded, by_residual]
  - path: faiss/impl/ProductQuantizer.cpp
    symbols: [ProductQuantizer, train, compute_codes, dsub, ksub]
  - path: faiss/Clustering.cpp
    symbols: [Clustering, train_impl, centroids]
  - path: faiss/Index.cpp
    symbols: [compute_residual, compute_residual_n, reconstruct]
---

# IVF 训练管线：先聚类后编码

## 先讲个场景

你按工厂字符串 `IVF4096,PQ16` 建好索引，调 `train(n, x)`，看到日志先打印 `Training level-1 quantizer`，接着是几十行 k-means 迭代，然后冒出一句 `Training IVF residual`，最后程序返回，`is_trained` 变成 `true`。你很好奇：这一句 `train` 到底做了几件事？

答案藏在两个细节里。第一，那几十行 k-means 是在学 4096 个**粗中心**，把空间切成 4096 个桶；第二，`Training IVF residual` 阶段学的是**细量化器**——PQ 的 16 个子码本，而且它吃的不是原始向量，是「原向量减去最近粗中心」得到的残差。如果你换成 `IVF4096,Flat`，第二阶段就消失：IVFFlat 的桶里直接存原始向量，没有细码本要学。

于是有三个问题值得回答：为什么两级训练不能合并成一步？为什么细编码器学的是残差而不是原向量？以及，如果粗量化器不是 k-means 型的，或者维度对不上，训练会在哪里被拒绝？这一页沿 `IndexIVF::train` 的真实调用路径，把「先聚类、后编码」这条两级管线逐段拆开。

## 一句话职责

`IndexIVF::train` 把训练分成两个串行阶段：先由 `train_q1` 训练粗量化器（默认跑 k-means 学出 `nlist` 个中心并装进 `quantizer`），再由 `train_encoder` 训练细编码器（PQ 的乘积量化器、SQ 的标量量化器等）；当 `by_residual` 为真时，细编码器吃的是每条训练向量减去其最近粗中心的残差，而不是原向量。两段都完成后才置 `is_trained = true`。

## 机制是什么

### 两级量化的分工

IVF 的名字是 inverted file（倒排文件），它的核心思想是先粗后细两级量化。粗量化器把 d 维空间切成 `nlist` 个 Voronoi 单元，每条向量归属一个单元；细量化器负责在单元内部把向量压成定长码。查询时粗量化器先挑出 `nprobe` 个最可能的单元，细量化器只在被选中的桶里做精确或近似的码匹配。**两级解决两个不同问题**：粗量化解决「去哪儿找」，细量化解决「怎么省内存地存和算」。

### 为什么不能合并成一步

粗中心的训练目标是「让每个中心代表一簇向量」，细码本的训练目标是「让每段的子中心代表残差的一个子空间」。两者的输入空间不同、目标函数不同、输出结构也不同。合并意味着要么放弃残差编码（细码本直接学原向量，桶间差异混进码里），要么在不知道桶归属时学残差（没有中心可减）。faiss 的顺序是：**先有中心，才能算残差；先有残差，才能学细码本**。这是一条硬数据依赖，不是风格选择。

### 残差编码为什么有用

原始向量减去所属粗中心后，残差通常比原向量更集中在零附近、动态范围更小。用同样的码本位数编码残差，量化误差比直接编码原向量低——这是 IVFPQ 比纯 PQ 召回更高的根本原因。`by_residual` 这个布尔就是这个开关：为真时训练与入库都走残差路径，为假时直接编码原向量。`IVFPQ` 默认 `by_residual = true`，`IVFFlat` 默认 `false`（它不编码），`IVFSQFastScan` 也默认 false（快速扫描路径不支持残差表）。

### 训练数据与编码数据的两条路

`train` 接受 fp32 的 `x`；`train_ex` 还接受 fp16；`train_encoded` 接受经 codec 编码的压缩数据。三条路最后都汇入同一个模式：粗量化阶段通过 `train_q1` / `train_q1_ex` / `train_q1_encoded` 把数据形态传给聚类器，细编码阶段通过 `train_encoder_on_encoded_rows` 的 lambda 把编码行解回 fp32 再喂给编码器。也就是说，**不管输入什么形态，细码本学到的都是 fp32 残差**。

### `is_trained` 在两级之间的状态

`IndexIVF` 构造时 `is_trained = false`（粗量化器还没中心）。`train_q1` 结束时，`quantizer->is_trained` 被置 true、`quantizer->ntotal == nlist`，但 IVF 自己的 `is_trained` 仍是 false——细编码器还没训完。`train_encoder` 返回后最后一行 `is_trained = true` 才落下。这个中间态没有第三种布尔值可表达，靠的是语句顺序：任何在 `train_encoder` 之前抢跑的 `add` 都会被 `add_core` 里的 `is_trained` 守卫拦下。

<figure class="wiki-viz" data-viz="faiss-ivf-train-sequence" data-kind="sequence-diagram" data-title="IndexIVF::train 两阶段时序：粗量化训练只学中心，细编码器只学残差"></figure>

## 数据结构长什么样

### 两级量化器的字段归属

```cpp
struct IndexIVF : Index, IndexIVFInterface {
    InvertedLists* invlists;
    DirectMap direct_map;
    bool by_residual;
    // 继承 Level1Quantizer 的 quantizer / nlist / cp / clustering_index
};
```

| 字段 | 归属 | 训练阶段写入者 | 语义 |
|---|---|---|---|
| `quantizer` | `Level1Quantizer` | `train_q1_impl` | 粗量化器，装 `nlist` 个中心 |
| `nlist` | `Level1Quantizer` | 构造参数 | 桶数 = 中心数 |
| `cp` | `Level1Quantizer` | 构造参数 | 聚类参数（`niter`、`nredo` 等） |
| `clustering_index` | `Level1Quantizer` | 构造参数 | 可选的替代分配索引 |
| `by_residual` | `IndexIVF` | 构造参数 | 细编码器是否吃残差 |
| `code_size` | `IndexIVF` | 细编码器 | 每条码的字节数 |
| `is_trained` | `Index` | `train` 末尾 | 两段都完成的标志 |

### `train_encoder_num_vectors`：细编码器的训练样本上限

`IndexIVF::train_encoder_num_vectors()` 默认返回 0，表示「用全部（经粗抽样后的）训练向量」。子类可以覆盖它来限制细编码器看的样本数：`IndexIVFPQ` 重写为 `pq.cp.max_points_per_centroid * pq.ksub`。对 `nbits = 8`、`M = 16` 的 PQ，`ksub = 256`，上限就是 `256 * 256 = 65536` 条——PQ 的每个子码本只需要有限样本就能学稳，没必要看全量。这个上限由 `fvecs_maybe_subsample` 在 `train` 里实际执行抽样。

### `TransformedVectors`：抽样后的数据视图

`train` 里 `TransformedVectors tv(x, fvecs_maybe_subsample(...))` 把抽样结果包成一个 RAII 对象：析构时自动释放抽样缓冲。`tv.x` 是抽样后的数据指针，后续 `quantizer->assign` 和 `compute_residual_n` 都用它。若没触发抽样，`fvecs_maybe_subsample` 返回原指针，`tv` 不额外分配。这一层包装让「抽样或不抽样」对后面的编码训练代码透明。

### 残差的形状：`n * d` 的浮点数组

`by_residual` 分支里 `std::vector<float> residuals(n * d)` 逐条存放「原向量减最近中心」。`quantizer->compute_residual_n(n, tv.x, residuals.data(), assign)` 内部 OpenMP 并行：对第 i 条先 `reconstruct(keys[i], residual)` 把中心解码出来，再做 `residual[j] = x[j] - residual[j]`。注意这里用的是 `reconstruct` 而不是直接查中心表——粗量化器可以是任意 `Index`，只要它能重构第 key 条向量，残差计算就成立。这也意味着粗量化器的重构精度直接决定残差的精度：用 `IndexFlatL2` 当粗量化器时，`reconstruct` 返回精确中心；用一个有损压缩的粗量化器时，返回的是近似中心，残差里会带上这部分误差。

### `precompute_table`：残差语义的查询侧镜像

`IndexIVFPQ::train_encoder` 在 `by_residual` 为真时最后调 `precompute_table()`。它预先算好「查询向量对某个粗中心的残差，对每个子码本每个子中心的距离」，把 PQ 的 ADC 查表从「查询向量对原向量」改成「残差对子中心」。这张表把三项距离分解里的第二项（粗中心与 PQ 子中心之间、与查询无关的那项）提前算好，在扫描长列表时省掉重复计算。它只在 L2 度量 + by_residual 时才有意义：条件不满足时 `initialize_IVFPQ_precomputed_table` 只打印一条提示并把表 resize 成 0，**不会抛异常**——这是「不满足就跳过优化」，不是「拒绝训练」。`use_precomputed_table` 的默认 0 表示「自动选表型」：若粗量化器是 `MultiIndexQuantizer` 且能整除 PQ 子空间数就选紧凑的 type 2，否则估算表大小 `nlist * M * ksub * sizeof(float)`，超过 `precomputed_table_max_bytes` 就放弃，没超就选 type 1；显式设 `-1` 才是彻底关闭。

### 两级训练的输入规模对比

粗量化阶段吃的是全量训练集（或按 Clustering 的 `max_points_per_centroid` 抽样），因为它要学的是覆盖整个空间的 `nlist` 个中心；细编码阶段吃的是 `train_encoder_num_vectors()` 限制后的子集。以 `IVF4096,PQ16` 为例，粗阶段可能看百万条向量学 4096 个中心，细阶段只看 65536 条学 16 个子码本。两个阶段对样本量的需求差了一个数量级——**这不是浪费，而是因为细码本学的是局部残差结构，少量样本就够收敛**。

<figure class="wiki-viz" data-viz="faiss-ivf-residual-steps" data-kind="step-machine" data-title="一条向量从聚类分配到残差编码：找中心、减中心、编码残差，解码时再加回中心"></figure>

## 怎么实现的

### 第一步：train 的顶层骨架

```cpp
void IndexIVF::train(idx_t n, const float* x) {
    train_q1(n, x, verbose, metric_type);     // 阶段一：粗量化器
    idx_t max_nt = train_encoder_num_vectors();
    if (max_nt <= 0) max_nt = (size_t)1 << 35;
    TransformedVectors tv(x, fvecs_maybe_subsample(d, (size_t*)&n, max_nt, x, verbose));
    if (by_residual) {
        std::vector<idx_t> assign(n);
        quantizer->assign(n, tv.x, assign.data());
        std::vector<float> residuals(n * d);
        quantizer->compute_residual_n(n, tv.x, residuals.data(), assign.data());
        train_encoder(n, residuals.data(), assign.data());
    } else {
        train_encoder(n, tv.x, nullptr);
    }
    is_trained = true;
}
```

整段就是两件事：`train_q1` 学中心，然后按 `by_residual` 分叉学细码本。抽样发生在两段之间，只影响第二阶段——粗量化器已经用全量（或它自己的 `max_points_per_centroid` 抽样）训完了。

### 第二步：粗量化阶段的三道前置检查

`train_q1` 转发到 `train_q1_ex`，再进 `train_q1_impl`。`train_q1_impl` 开头先 `FAISS_THROW_IF_NOT_MSG(quantizer, "IVF quantizer must not be null")`——粗量化器为空直接拒绝。接着校验 codec 维度：`!codec || codec->d == d`，否则抛 `Codec dimension ... not the same as quantizer dimension ...`。这是两条最基础的前置条件：量化器要在，维度要一致。

### 第三步：`quantizer_trains_alone` 的三分支

`train_q1_impl` 按 `quantizer_trains_alone` 分三条路。若量化器已经 `is_trained` 且 `ntotal == nlist`，直接打印「does not need training」跳过——这允许用户手动预置中心。若为 1，让量化器自己 `train_ex(n, x)`，但要求训练后 `ntotal == nlist`，否则抛「nlist not consistent with quantizer size」，且这条分支拒绝编码数据。若为 0（默认），量化器被 `reset()` 后跑 `Clustering`（或 `SuperKMeans`）训练，把中心 `add` 进去并置 `quantizer->is_trained = true`。若为 2，用 `IndexFlatL2` 当分配器跑 L2 聚类，要求度量是 L2 或球面内积，训完把中心装进量化器。

### 第四步：SuperKMeans 的条件与拒绝

默认分支里若 `cp.use_super_kmeans` 为真，会先检查三件事：不能同时提供 `clustering_index`（SuperKMeans 用自己的分配器）、不能是编码数据（不支持）、度量必须是 L2 或球面内积。任一不满足都 `FAISS_THROW_IF_MSG` 拒绝，而不是静默降级到普通 Clustering。通过检查则造 `SuperKMeans` 训出中心，直接 `quantizer->add(nlist, clus.centroids)`。这是「聚类器类型不对就报错」这一图所画的分支。

### 第五步：Clustering 作为默认粗聚类器

非 SuperKMeans 分支造 `Clustering(d, nlist, cp)`：若传了 `clustering_index`，用它当分配器、训完再手动把中心 `add` 进量化器；否则用 `quantizer` 自己当分配器（`train_clustering(clus, *quantizer)`），聚类器会把中心直接装进它。两条子路的差别只在「谁持有最终的中心」——前者中心先落在临时索引里再搬，后者直接长在量化器里。

### 第六步：残差路径的逐条计算

`by_residual` 为真时，`quantizer->assign(n, tv.x, assign)` 算出每条训练向量的桶号，`compute_residual_n` 并行算残差。`compute_residual` 的实现是 `reconstruct(key, residual)` 再逐维相减——**粗量化器必须支持 reconstruct**，否则残差路径会失败。对 `IndexFlatL2` 粗量化器，reconstruct 就是取原向量；对 PQ 粗量化器，是解码近似中心。`list_nos[i] < 0` 的向量（分配失败）在 IndexIVFPQ 的 `compute_residuals` 里被填成全零残差，不会崩。

### 第七步：`train_encoder` 的多态分派

`IndexIVF::train_encoder` 基类实现是空的（什么都不做）。具体子类覆盖它：`IndexIVFPQ::train_encoder` 调 `pq.train(n, x)`，若开启 `do_polysemous_training` 再做汉明优化，最后在 `by_residual` 时 `precompute_table()`；`IndexIVFScalarQuantizer`、`IndexIVFAdditiveQuantizer` 等各自训练自己的码本。`IndexIVFFlat` 根本不覆盖细编码器训练——它重写了 `train_encoded` / `train_ex`，直接 `train_q1_*` 后 `is_trained = true`，跳过整个第二阶段。这解释了为什么 IVFFlat 没有 `Training IVF residual` 日志。

### 第八步：细编码器的二次抽样

即便粗阶段已经抽样，细阶段还有自己的上限：`max_nt = train_encoder_num_vectors()`。`IVFPQ` 返回 `pq.cp.max_points_per_centroid * pq.ksub`，远小于全量。若 `max_nt <= 0`（基类默认）就设成 `1 << 35` 当作无穷大，等于不额外抽样。`fvecs_maybe_subsample` 在 `n > max_nt` 时才真正抽样，否则返回原指针。两级抽样互不干扰：粗阶段用 Clustering 的 `max_points_per_centroid`，细阶段用 `train_encoder_num_vectors`。

### 第九步：编码数据形态的统一处理

`train_encoded` 和 `train_ex(Float16)` 不直接调 `train`，而是 `train_q1_encoded` / `train_q1_ex` 加 `train_encoder_on_encoded_rows`。后者在静态命名空间里按 `ivf.by_residual` 分叉：为真时先解出至多 `max_nt` 行，调 `assign` 与 `compute_residual_n` 得到残差，再 `train_encoder(n, residuals, assign)`；为假时直接 `train_encoder(n, decoded, nullptr)`。解宽用的 lambda 按形态分派：codec 走 `codec->sa_decode`，fp16 走 `fp16_to_fp32`。三条入口最终汇成同一套残差语义。

### 第十步：入库阶段复用同一套残差逻辑

训练时学到的残差语义在 `add_core` 里被复用。`IndexIVFPQ::encode_vectors` 在 `by_residual` 时调 `compute_residuals(quantizer, n, x, list_nos)` 再 `pq.compute_codes`，否则直接 `pq.compute_codes(x, codes)`。解码时 `decode_multiple` 先 `pq.decode` 出残差，再对每条 `quantizer->reconstruct(keys[i], centroid)` 把粗中心加回去。**训练与入库共用 `compute_residual` / `reconstruct` 这一对操作**，保证编码空间一致。这也是为什么改粗中心后必须重训细码本：残差分布变了。

### 第十一步：编码数据训练时的二次抽样细节

`train_encoded` 与 fp16 的 `train_ex` 走的 `train_encoder_on_encoded_rows` 还有一层与 `train` 不同的抽样逻辑：它先按 `train_encoder_num_vectors()` 决定 `max_nt`，若 `n` 本来就小于上限就直接解全部行；否则要求 `n <= INT_MAX`（超了抛「Dataset too large ... for standard subsampling」），用 `rand_perm(subset.data(), n, 1234)` 生成排列，只解前 `max_nt` 行。注意这里的种子**硬编码为 1234**，不读 Clustering 的 `cp.seed`——编码数据训练路径的抽样可复现，但与粗量化阶段的抽样种子相互独立。

这份解宽缓冲 `std::vector<float> decoded(max_nt * d)` 只在 `max_nt` 行上分配，而非全部 `n` 行——所以带 codec 的训练即使原始集很大，细编码阶段也只把需要的那部分解成 fp32，省内存。解完后按 `by_residual` 分叉：为真则 `assign` + `compute_residual_n` 得残差再 `train_encoder`，为假直接 `train_encoder(n, decoded, nullptr)`。这条路径与 fp32 `train` 的残差语义完全一致，只是数据入口不同。

### 第十二步：done 之前的最后一道状态写入

`train` 的最后一行是 `is_trained = true`。`train_ex` 与 `train_encoded` 各自在自己的末尾写了同一行。三个入口都把这道写入放在所有训练动作之后，确保「半训练」状态不会对外可见。若中途抛异常（如聚类数据含 NaN、codec 维度不符），`is_trained` 仍是 false，后续 `add` 会被守卫拦下。

<figure class="wiki-viz" data-viz="faiss-ivf-train-reject" data-kind="flow-chart" data-title="IVF 训练的两个前置条件：粗量化器类型不对、维度不符时的拒绝分支"></figure>

## 一次操作里数据怎么变

拿 `IVF256,PQ8`（`d = 64`、`M = 8`、`nbits = 8`、`by_residual = true`）训一批 10000 条向量，看四个数怎么变：`quantizer->ntotal`、`pq.centroids` 的形状、`is_trained`、细编码器实际看到的样本数。

| 步 | 动作 | `quantizer->ntotal` | `pq.centroids` | `is_trained` | 细编码器样本数 |
|---|---|---|---|---|---|
| 0 | 构造完成 | 0 | 未训练 | false | — |
| 1 | `train_q1` 开始，`quantizer.reset()` | 0 | 未训练 | false | — |
| 2 | 聚类跑完，中心入量化器 | **256** | 未训练 | false | — |
| 3 | `train` 抽样到 `max_nt` | 256 | 未训练 | false | ≤65536 |
| 4 | `assign` + `compute_residual_n` | 256 | 未训练 | false | ≤65536 |
| 5 | `pq.train` 学出子码本 | 256 | **8×256×8** | false | ≤65536 |
| 6 | `precompute_table()` | 256 | 8×256×8 | false | — |
| 7 | `is_trained = true` | 256 | 8×256×8 | **true** | — |

第 2 步与第 5 步之间，`quantizer` 已经有 256 个中心，但 `is_trained` 仍是 false——这是「部分训练」窗口。`quantizer->ntotal == nlist` 成立，所以 `train_q1` 若被再次调用会走「does not need training」快路径；但细码本没训好，`add_core` 会把抢跑的 `add` 拦下。

### 残差从哪来，到哪去

第 4 步的残差数组形状是 `n * d = 65536 * 64`，约 16 MB 的临时内存。`compute_residual_n` 并行把每条向量减去它的粗中心，结果喂给第 5 步的 `pq.train`。`pq.train` 内部对 8 个子空间各自跑一次 `Clustering`，每次只吃该子空间的 `dsub = 8` 维切片——所以细编码器其实又跑了 8 次小 k-means。整条 `train` 调用下来，一次 IVFPQ 训练触发的 k-means 次数是 **1（粗）+ M（细）**。

### IVFFlat 为什么没有第二阶段

`IVFFlat` 的 `code_size = sizeof(float) * d`，桶里存的是完整原向量，没有可学的码本。它重写 `train_encoded` / `train_ex` 直接 `train_q1` 后置 `is_trained`，既不调 `train_encoder`，也没有残差计算。所以 `IVFFlat` 的 `train` 只有粗量化一段，`by_residual = false` 是它的固有属性——不是可调选项。

### 训练完再改 `by_residual` 会怎样

`by_residual` 是公开字段，调用方可以在 `train` 后改它。但细码本是按旧语义训出来的：若训练时 `by_residual = true`（码本学残差），改成 false 后 `encode_vectors` 会对原向量直接用残差码本编码，结果完全错误；查询侧的 `precomputed_table` 也按旧语义建好。faiss 不检查这种改动——**训练期与查询期的 `by_residual` 必须一致，靠调用方自律**。

### 维度检查失败时会停在哪

回到开头那个问题：如果粗量化器不是 k-means 型、或维度对不上，训练会停在哪里？`train_q1_impl` 一进来就查 `quantizer` 非空与 codec 维度；Clustering 内部还检查训练集维度与索引维度一致、训练点数不少于簇数。这些检查全在 `train` 的第一阶段，失败时 `is_trained` 仍是 false，`add` 会被 `add_core` 的守卫拦下并报「is_trained failed」或「IVF index is not trained」——排障时若只看这条异常，容易误以为是「忘了 train」，实际是 train 抛在更早的维度校验处。

## 关键取舍

### 取舍一：两级而非单级

两级把「定位」与「压缩」分开，让每级只用适合自己的距离与码本。代价是训练要串行跑两段，且残差路径要求粗量化器支持 `reconstruct`。换成单级量化器虽简单，但失去 `nprobe` 带来的扫描量下降，也失去残差带来的编码精度提升。

### 取舍二：残差编码默认开（IVFPQ）

`IVFPQ` 默认 `by_residual = true`，用一次额外的 `assign` + `compute_residual_n` 换更低的量化误差。`IVFFlat` 与快速扫描变体默认关，因为前者没有码本、后者不支持残差表。faiss 把选择放在具体索引的构造函数里，而不是全局默认。

### 取舍三：粗聚类器可替换，但类型不对就拒绝

`train_q1_impl` 允许用户传 `clustering_index` 替代表配器、用 SuperKMeans 替换普通 Clustering，但两者不能同时用，SuperKMeans 还不接受编码数据与内积度量。拒绝发生在训练入口，错误明确——这比静默降级到另一种聚类器更安全，因为调用方会立刻知道参数组合不成立。

### 取舍四：两段各自抽样

粗阶段按 Clustering 的 `max_points_per_centroid` 抽样，细阶段按 `train_encoder_num_vectors` 再抽一次。好处是各阶段按自己的复杂度决定看多少数据（k-means 看够代表中心的量即可，PQ 子码本不需要全量）。代价是训练结果依赖两次抽样的随机种子，可复现性要固定 `seed`。

### 取舍五：`is_trained` 靠顺序而非状态机

「粗好了、细没好」这个中间态只用语句顺序保证：任何抢跑都在 `add_core` 的 `is_trained` 守卫处被拦。好处是只需一个 bool，坏处是重构 `train` 内部顺序时容易破坏这道隐式保护。

## 边界与常见误解

**误解一：以为 `train` 只做一次聚类。** 它至少做一次粗聚类，细编码器若是 PQ 还会再跑 M 次子空间聚类。IVFFlat 是例外——它只有粗聚类。

**误解二：以为 `Training IVF residual` 是在存残差。** 它是在**学细码本**，残差只是训练样本。入库时每条向量的残差会被编码成码存进桶，而不是存原始残差向量。

**误解三：以为 `by_residual` 可以随时切换。** 训练与入库必须用同一个值：值为 true 时码本学的是残差，改成 false 后原向量直接套残差码本，结果错误且无检查。

**误解四：以为 `train_encoded` 不需要粗量化器。** 它一样走 `train_q1_encoded`，一样要求 `quantizer` 非空、维度一致，只是训练数据以压缩形态传入。

**误解五：以为 SuperKMeans 和 `clustering_index` 可以叠加。** 不行。`cp.use_super_kmeans` 与用户提供的 `clustering_index` 同时出现会抛异常，因为 SuperKMeans 用自己的分配器。

**误解六：以为 `quantizer_trains_alone == 1` 时粗中心可以任意多。** 不行。该分支训练后要求 `quantizer->ntotal == nlist`，否则抛「nlist not consistent with quantizer size」。

**误解七：以为 `train_encoder_num_vectors() == 0` 是不训练。** 恰好相反：0 表示「不额外限制」，基类默认返回 0，于是 `train_encoder` 用全部（粗抽样后的）训练向量。

**误解八：以为 `quantizer->is_trained == true` 就等于整个 IVF 训好了。** 粗量化器训完只满足一半条件；细编码器没训完时 IVF 自己的 `is_trained` 仍是 false。两个布尔各管一层，不能互相替代。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/IndexIVF.cpp` | `train` | 两阶段顶层骨架：粗训练、抽样、残差、细训练、置位 |
| `faiss/IndexIVF.cpp` | `train_q1_impl` | 粗量化训练三分支、SuperKMeans 条件、维度/类型检查 |
| `faiss/IndexIVF.cpp` | `train_encoder` | 基类空实现，由子类覆盖训练细码本 |
| `faiss/IndexIVFPQ.cpp` | `train_encoder` | `pq.train` 加多义训练与预计算表 |
| `faiss/IndexIVFPQ.cpp` | `train_encoder_num_vectors` | 覆盖为 `pq.cp.max_points_per_centroid * pq.ksub` |
| `faiss/IndexIVFFlat.cpp` | `train_encoded` / `train_ex` | 跳过细训练，只跑粗量化 |
| `faiss/impl/ProductQuantizer.cpp` | `train` | 逐子空间跑 Clustering，学出细码本 |
| `faiss/Clustering.cpp` | `Clustering` | 粗量化器的 k-means 内核 |
| `faiss/Index.cpp` | `compute_residual` | 用 `reconstruct` 得中心再逐维相减 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`IndexIVF`、`IndexIVFPQ`、`ProductQuantizer` 的源码出处，本页所有符号均来自此。
- [faiss C++ API: faiss::IndexIVF](https://faiss.ai/cpp_api/struct/structfaiss_1_1IndexIVF.html)：`train`、`by_residual`、`train_q1` 的接口说明。
- [Product Quantization 原始论文（Jégou et al.）](https://hal.inria.fr/inria-00548536)：残差编码与乘积量化的理论基础。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）的向量索引同样面对「分桶与压缩分阶段」的问题，五条工程启示：

1. **分阶段训练要显式表达数据依赖。** 粗中心是细码本的前提，faiss 用语句顺序保证。给 agent 写多阶段训练管线时，应把阶段边界做成命名步骤，而不是藏在函数内部靠顺序维系。

2. **残差编码是一种「先减基线再压缩」。** 减去中心后动态范围变小，同样位数误差更低。这个手法可推广到任何「先找参照点、再编码差值」的场景，但要求参照点可重构。

3. **类型与维度前置检查要在入口。** `train_q1_impl` 一进来就查量化器非空、维度一致、聚类器与数据组合合法。agent 调用链长时，把可判定条件集中在入口能省掉深层难查的崩溃。

4. **可替换组件要标清互斥条件。** SuperKMeans 与 `clustering_index` 互斥、与编码数据互斥，faiss 选择抛异常而非静默降级。给 agent 写插件系统时，互斥配置应当显式报错，让调用方立刻知道组合不成立。

5. **状态位靠顺序保证的地方要写进 contract。** `is_trained` 只在最后一行置位，「半训练」窗口靠顺序而非状态机。凡是这种隐式不变量，都要在注释与测试里写明，否则一次重构就会破坏保护。
