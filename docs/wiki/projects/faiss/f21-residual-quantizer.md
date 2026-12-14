---
project: faiss
feature: residual-quantizer
title: ResidualQuantizer 残差量化：逐层拟合误差、束搜索编码与码长兑换
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/ResidualQuantizer.h
    symbols: [ResidualQuantizer, max_beam_size, train_type, Train_progressive_dim, Train_top_beam, use_beam_LUT]
  - path: faiss/impl/ResidualQuantizer.cpp
    symbols: [train, compute_codes_add_centroids, refine_beam, beam_search_encode_step, memory_per_point, is_trained]
  - path: faiss/impl/AdditiveQuantizer.h
    symbols: [AdditiveQuantizer, codebooks, nbits, codebook_offsets, tot_bits, decode]
  - path: faiss/impl/AdditiveQuantizer.cpp
    symbols: [set_derived_values, decode, pack_codes, code_size]
  - path: faiss/impl/residual_quantizer_encode_steps.h
    symbols: [beam_search_encode_step, compute_codes_add_centroids_mp_lut0, compute_codes_add_centroids_mp_lut1, RefineBeamMemoryPool]
  - path: faiss/Clustering.h
    symbols: [ProgressiveDimClustering, ProgressiveDimClusteringParameters, ProgressiveDimIndexFactory, iteration_stats]
---

# ResidualQuantizer 残差量化：逐层拟合误差、束搜索编码与码长兑换

## 先讲个场景

假设你要把一百万条 128 维的浮点向量塞进有限的服务器内存。原始浮点向量每条要 512 字节，一百万条就是 512 MB；如果只存 8 字节的压缩码，内存降到 8 MB，但查询时要靠解码出的近似向量排近邻，召回会掉。你希望有一个旋钮：把码长从 8 字节加到 12 字节、16 字节，看重构误差掉多少，再决定停在哪个档位。乘积量化（PQ）给你的是「切 M 段、每段一个字节」这种均匀刻度，调 M 就得重新设计子空间划分。残差量化给的是另一种刻度：**层数即精度档位**——第一层用码本粗粗近似原向量，第二层专门拟合第一层剩下的误差，第三层再拟合第二层剩下的误差，每一层贡献一个码字，层数增加就直接加码长。

问题是「选码字」这件事不像 PQ 那样各段独立。第一层选错，后面所有层都在为一个错误的残差打补丁。faiss 的 `ResidualQuantizer` 面对这个耦合，默认不是逐层贪心，而是用束搜索同时保留多个候选分支，走完全部层再挑总体误差最小的那条。训练时也一样：逐层聚类得到本层码本，再用 `beam_search_encode_step` 把残差推进到下一层，`cur_beam_size` 逐层放大直到 `max_beam_size` 封顶。这一页讲清三件事：残差是怎么一层层被减小的、每层码字在存储里怎么分段、以及为什么误差曲线前几层降得最猛后面趋于平缓。

<figure class="wiki-viz" data-viz="faiss-rq-residual-steps" data-kind="step-machine" data-title="逐层拟合残差并累加近似值：每层只处理上一层剩下的误差"></figure>

## 一句话职责

`ResidualQuantizer` 是 `AdditiveQuantizer` 的一个子类：它把 M 层码本塞进同一张 `codebooks` 大表，用 `codebook_offsets` 划界，训练时逐层对当前残差聚类并用 `beam_search_encode_step` 推进残差，编码时用 `compute_codes_add_centroids` 走束搜索挑码字，解码则复用基类的 `decode`——按 `nbits` 逐层取码本向量累加。层数 M 就是精度档位，每层多 `nbits[m]` 位码长。

## 机制是什么

### 残差递推：每层只拟合上一层剩下的误差

训练从原始训练向量开始，把它当作初始残差集合 `residuals`。第 m 层对当前残差跑聚类，得到本层的 `K = 1 << nbits[m]` 个中心，拷进 `codebooks` 的第 m 段；然后用这些中心对残差编码，算出「本层选了哪个码字」与「减去本层近似后的新残差」，把新残差交给下一层。解码时反过来：把各层码字对应的码本向量加起来，得到对原向量的近似。

这个递推的关键在于**每层的输入是误差而不是原向量**。原向量能量大、结构复杂，第一层用少量中心只能粗拟合；残差能量小、结构更简单，第二层用同样数量的中心就能拟合得更细。所以层数不是简单的重复，而是逐层聚焦越来越小的误差尾巴。这也是误差曲线必然前几层陡、后面平的原因：每一层能吃掉的误差余额在递减。

### 默认不是贪心，而是束搜索

`ResidualQuantizer.h` 里 `max_beam_size` 默认是 5。训练循环里 `cur_beam_size` 从 1 起，每层结束后算 `new_beam_size = min(cur_beam_size * K, max_beam_size)`。这意味着第一层保 1 个分支，第二层展开成 `min(1*K, 5)` 个，之后被 5 封顶。`beam_search_encode_step` 每步把每个在束里的候选展开 K 个分支，按累计距离取最小的 `new_beam_size` 个继续，同时输出对应的 `new_residuals` 与 `new_codes`。

把 `max_beam_size` 设成 1 才是逐层贪心：每层只留当前残差最近的那一个码字，选完就往下走，成本 O(M×K)，但局部最优会逐层累积。默认的 5 是束搜索：用约 5 倍的编码成本换取更低的总体重构误差。这个旋钮直接决定「精度换速度」的档位，不能把它理解成普通的并发参数。

### 聚类器：渐进维度而不是朴素 k-means

每层怎么得到码本？`train_type` 默认是 `Train_progressive_dim`，走 `ProgressiveDimClustering`——先在一维上聚类，再按指数增长的维度逐步升到完整 d 维，对应论文「Improved Residual Vector Quantization」。另一条路是不带这个标志的普通 `Clustering` k-means，用 `IndexFlatL2` 做分配。`Train_refine_codebook` 是可选位，置上后在首轮之后跑 `niter_codebook_refine` 次 `retrain_AQ_codebook`，用最小二乘重估码本，把固定码字下的码本再优化一遍。

`Train_top_beam` 是另一个标志位：置上后训练只看束的第一个元素（`residuals1` 只拷 `residuals` 里每个点的第一条残差），更快但更不准。`Skip_codebook_tables` 则让 `train` 收尾时跳过 `compute_codebook_tables`，省掉预计算时间与内存。这些开关都是 `train_type` 这个 int 的位标志，用按位与判断——不是枚举分支，可以组合。

### 码字编码的两条 LUT 路径

编码入口 `compute_codes_add_centroids` 先查 `is_trained`，再按 `memory_per_point()` 估每条向量要占的临时内存，用 `max_mem_distances` 算出批大小 `bs`，保证束搜索的距离表不爆内存。然后按 `use_beam_LUT` 分两路：0 走 `compute_codes_add_centroids_mp_lut0`，1 走 `compute_codes_add_centroids_mp_lut1`。两条都借 `refine_beam` / `refine_beam_LUT` 把束一层层往下推，只是距离计算方式不同。最后 `pack_codes` 按各层 `nbits` 把码字编号写进位紧凑的字节串。

### 它不解决什么

`ResidualQuantizer` 不负责搜索索引结构——它是量化器，不是索引；要全库搜索得套进 `IndexPQ`、`IndexIVF` 之类的 storage。它也不保证全局最优：束宽有限，层数多、码本大时仍会漏掉更好的组合。它不管量化后的距离表怎么建，那是 `compute_LUT` 与 `compute_codebook_tables` 在基类里做的事。它还不自动决定层数 M 与每层位宽——那是构造参数，得由调用方按内存预算试出来。

<figure class="wiki-viz" data-viz="faiss-rq-codebook-segments" data-kind="array-segments" data-title="每层码字在 codebooks 大表里的分段布局：层数直接决定码长"></figure>

## 数据结构长什么样

### 继承来的字段与派生量

`ResidualQuantizer` 继承 `AdditiveQuantizer`，因此拥有 `M`（层数）、`nbits`（每层位宽向量）、`codebooks`（全部码本拼成的大表）、`codebook_offsets`（每层边界）、`tot_bits`（位数总和）、`code_size`（码字节数）。构造函数把传入的 `nbits` 存下来，调基类的 `set_derived_values` 算出偏移与码长，再按 `train_type` 等默认值初始化自己的字段。`set_derived_values` 里每层 `codebook_offsets[m+1] = codebook_offsets[m] + (1 << nbits[m])`，总码本行数 `total_codebook_size = codebook_offsets[M]`。

### 一张码本大表的具体布局

设 `d = 8`、`M = 3`、`nbits = [8, 4, 4]`，那么每层码本大小分别是 256、16、16，`codebook_offsets = [0, 256, 272, 288]`，`tot_bits = 16`，`code_size = 2` 字节。`codebooks` 是一块 `288 × 8` 个 float 的连续缓冲：

| 层 m | 行区间 | 行数 | 拟合对象 |
|---|---|---|---|
| 0 | `[0, 256)` | 256 | 原始向量，粗拟合 |
| 1 | `[256, 272)` | 16 | 第 0 层剩下的残差 |
| 2 | `[272, 288)` | 16 | 第 1 层剩下的残差 |

第 m 层的中心存在 `codebooks.data() + d * codebook_offsets[m]` 起的位置。训练里那句 `memcpy(this->codebooks.data() + codebook_offsets[m] * d, cur_codebooks.data(), ...)` 就是把这个聚类结果写进对应段。

### 一条码的位打包

`pack_codes` 用 `BitstringWriter` 按层顺序写：第 0 层 8 位、第 1 层 4 位、第 2 层 4 位，拼成 16 位即 2 字节。解码时 `decode` 用 `BitstringReader` 按同样的 `nbits` 反读，第一层 `memcpy` 到输出缓冲，后续层用 `fvec_add` 累加。编解码对称，靠的是同一张 `codebook_offsets` 表——这段代码在基类 `AdditiveQuantizer.cpp` 里，三个子类共享。

### 残差与束的中间缓冲

训练时维护三个向量：`codes`（`n × cur_beam_size × m` 的已选码字）、`residuals`（`n × cur_beam_size × d` 的当前残差）、`distances`（`n × cur_beam_size` 的累计距离）。每推进一层，分配新的 `new_codes`、`new_residuals`、`new_distances`，由 `beam_search_encode_step` 填充，然后三者 `swap`。编码时改用 `ComputeCodesAddCentroidsLUT0MemoryPool` 或 `ComputeCodesAddCentroidsLUT1MemoryPool` 这样的预分配内存池——它们内部带 `RefineBeamMemoryPool` 或 `RefineBeamLUTMemoryPool`，按批复用，避免每条向量都重新分配。

### 参数字段一览

| 字段 | 默认值 | 作用 |
|---|---|---|
| `max_beam_size` | 5 | 束宽上限，1 即贪心 |
| `train_type` | `Train_progressive_dim` | 聚类方式位标志 |
| `niter_codebook_refine` | 5 | 码本精修迭代数 |
| `use_beam_LUT` | 0 | 编码走哪条 LUT 路径 |
| `approx_topk_mode` | `EXACT_TOPK` | 束搜索里取 top-k 的模式 |
| `cp` | `ProgressiveDimClusteringParameters` | 聚类超参 |
| `assign_index_factory` | `nullptr` | 非空时用它生成分配索引 |

### 初始化与训练后的收尾

`initialize_from` 允许从另一条 RQ 拷贝前面若干层（`skip_M` 控制从哪层开始），调整派生量后只拷对应段的码本——这是层级复用与增量加深的基础。`train` 收尾依次是：置 `is_trained = true`、按 `Train_refine_codebook` 精修码本、算每条训练向量的最终残差范数交给 `train_norm`、按 `Skip_codebook_tables` 决定是否 `compute_codebook_tables`。范数位会追加到码尾并计入 `code_size`。

### 码本表为什么只分配一次

`train` 的第一行就把 `codebooks` 整块 resize 到 `d * codebook_offsets.back()`，之后每层用 `memcpy` 写进对应偏移，而不是逐层追加。这样做有两个好处：一是地址稳定，`refine_beam` 与查表函数可以直接按 `codebook_offsets[m]` 取某层的中心，不必维护指针数组；二是 mmap 与序列化友好——整块码本是一段连续内存，读盘时可以直接映射。代价是训练开始前就按最终大小占住内存，层数与每层位宽必须在构造时定死，不能训练中途加层。

这也解释了 `initialize_from` 为什么要重新调 `set_derived_values`：拷贝来的码本布局属于另一套 `nbits`，只有重算偏移，才能把旧码本的正确段搬到新对象里。跳过这一步，浅层复制会读到错误的偏移并抛「codebooks.size() == other.total_codebook_size * d」的自洽检查。

<figure class="wiki-viz" data-viz="faiss-rq-error-curve" data-kind="curve-plot" data-title="层数增加时重构误差下降：前几层降幅最大、后面趋平的边际判据"></figure>

## 怎么实现的

### 第一步：构造与派生量

两个构造函数重载分别接受 `nbits` 向量或统一的 `nbits` 加 `M`，最终都委托到默认构造再 `set_derived_values`。这一步不碰训练数据，只把 `M`、`nbits`、`search_type`、`d` 定下来，算出 `codebook_offsets` 与 `code_size`。码本此时是空的，`is_trained` 还是基类给的初值——真正的训练状态由 `train` 收尾置位。

### 第二步：逐层聚类得到码本

`train` 先把 `codebooks` 整块 resize 到 `d * codebook_offsets.back()`。循环每层时：`K = 1 << nbits[m]`；根据 `Train_top_beam` 决定训练残差是全部束还是只取第一条；根据 `Train_progressive_dim` 选 `ProgressiveDimClustering` 或普通 `Clustering`，跑训练拿到 `cur_codebooks`；再 `memcpy` 进大表的第 m 段。聚类器默认用 `ProgressiveDimIndexFactory`，调用方可通过 `assign_index_factory` 换成自己的分配索引。

### 第三步：用束搜索把残差推进到下一层

`new_beam_size = min(cur_beam_size * K, max_beam_size)` 定下这一层的输出束宽。按 `memory_per_point()` 与 `max_mem_distances` 决定批大小 `bs`，然后分块调 `beam_search_encode_step`：它拿当前残差与本层中心的分配结果（`assign_index` 非空则复用，省掉重复算距离），展开分支、取最近若干个，输出新码字、新残差、新距离。循环末尾把 `cur_beam_size` 更新为 `new_beam_size`，`codes`、`residuals`、`distances` 三者同步 `swap`。

### 第四步：编码时的分块与两条 LUT 路径

`compute_codes_add_centroids` 先查 `is_trained`（失败抛「RQ is not trained yet.」），再按 `memory_per_point()` 算 `bs = max_mem_distances / mem`，为 0 就兜底成 1。批内根据 `use_beam_LUT` 选 `compute_codes_add_centroids_mp_lut0` 或 `..._lut1`，两者分别借 `ComputeCodesAddCentroidsLUT0MemoryPool` 与 `...LUT1MemoryPool` 复用临时缓冲。若调用方传了 `centroids`（IVF 残差场景），按批偏移取对应的中心加到输入上再编码。

### 第五步：收尾步骤

层循环结束后置 `is_trained = true`。可选地按 `Train_refine_codebook` 跑 `niter_codebook_refine` 轮 `retrain_AQ_codebook`：它先编码再解码，构造码字指示矩阵，用 `sgelsd_` 解最小二乘更新码本。随后算最终残差的范数交给 `train_norm`，把范数量化进码尾。最后若未置 `Skip_codebook_tables`，调 `compute_codebook_tables` 预计算范数与层间内积表，供搜索时的 LUT 使用。

### 第六步：解码的单一公式

`decode` 是基类实现的：按 `nbits` 逐层读码字编号，取 `codebooks` 对应行的 d 维向量，第一层复制、后续层 `fvec_add` 累加。三个子类（RQ、LSQ、PAQ）共享这段——换编码策略不换解码公式，这是加性框架最核心的复用点。

## 一次操作里数据怎么变

拿 `d = 8`、`M = 3`、`nbits = [8,4,4]`、`max_beam_size = 4`、训练 1024 条向量，跟踪一条向量的码字与误差。

| 步 | 动作 | `cur_beam_size` | 残差 | 已定码字 |
|---|---|---|---|---|
| 0 | 构造完成 | 1 | 原向量 | 无 |
| 1 | 第 0 层聚类 + 束搜索 | 1 → 4 | 原向量 − C0[i0] | i0 |
| 2 | 第 1 层聚类 + 束搜索 | 4 → 4 | 上一步残差 − C1[i1] | i0, i1 |
| 3 | 第 2 层聚类 + 束搜索 | 4 → 4 | 上一步残差 − C2[i2] | i0, i1, i2 |
| 4 | `train_norm` + `compute_codebook_tables` | — | 不再变 | — |
| 5 | `pack_codes` | — | — | 2 字节紧凑码 |
| 6 | `decode` | — | 重建 C0[i0]+C1[i1]+C2[i2] | — |

第 0 层束宽从 1 扩到 4（`min(1*256, 4)`），第 1、2 层保持 4（`min(4*16, 4)` 仍是 4）。`max_beam_size` 在这里封顶了候选数。第 4 步的范数位追加在码尾，`code_size` 从 2 字节可能增加到更多，取决于 `search_type`。

### 误差曲线的形状

第 0 层从 256 个中心里挑一个拟合原向量，误差降幅最大；第 1、2 层只有 16 个中心，且拟合对象已经是小残差，绝对降幅明显变小。把层数从 3 加到 4，多付 `nbits[3]` 位码长，换来的误差下降通常远小于第 1 层——这就是层数选择的边际判据：看曲线趋平的位置，而不是盲目加层。下面的图把这条示意曲线画出来，帮助建立直觉。

### 与贪心路径的对照

把 `max_beam_size` 改成 1，`cur_beam_size` 永远停在 1，每层只留一个候选。第 0 层两者差别不大（第一层残差就是原向量，最近中心通常相似）；分歧从第 1 层开始——贪心锁死在第 0 层那个唯一选择上，束搜索则从 4 个分支里挑总体更优的。层数越多、每层码本越大，束搜索的优势越明显，代价是编码时多倍的距离计算。

### 训练与编码的束宽是同一个旋钮

`max_beam_size` 同时控制训练里 `new_beam_size` 的上限与编码里 `refine_beam` 的束宽。调大它，训练时学到的码本会更贴合束搜索的路径，编码时也会保留更多候选——两者一致，不会出现「训练用贪心、查询用束搜索」的错配。这也是为什么它不拆成两个参数。

### 残差推进中的内存与批次

`beam_search_encode_step` 每层要为每个输入点保存 `cur_beam_size` 条残差、距离与码字，三者都是按 `n × beam × d` 量级增长的临时数组。训练循环里用 `memory_per_point()` 估算单条向量的开销，超过 `max_mem_distances` 就把 `n` 切成 `bs = max(max_mem_distances / mem, 1)` 的批次，避免一次性分配过大。编码路径同理，只是改用预分配的内存池复用缓冲。批大小不会写进任何字段，它是每次调用时按当前束宽与内存上限算出来的——同一个量化器，束宽越大、向量维度越高，批就越小。

### 近似 top-k 的开关

`beam_search_encode_step` 的最后一个参数是 `approx_topk_mode`，默认 `EXACT_TOPK`——在展开的候选里精确取距离最小的若干个。当码本很大、束宽也大时，精确 top-k 是主要开销，可以切到近似模式换速度。这个决定只在推进残差的选优那一步生效，不改变码本或码长，所以是纯运行期旋钮。

## 关键取舍

### 取舍一：束搜索换精度，贪心换速度

`max_beam_size` 从 1 加到 5，编码成本约线性上升，重构误差下降。faiss 默认 5 是折中——超过一定束宽后精度增益趋平，但成本还在涨。调用方若做在线编码且 QPS 敏感，可以降到 1 或 2；离线建库追求召回则保持默认或调高。

### 取舍二：层数即码长，精度与体积直接兑换

每多一层就多 `nbits[m]` 位，`code_size = (tot_bits + 7)/8`。这让内存预算变得可解释：想要 12 字节的码，就把各层 `nbits` 配成总和 96 位。代价是层数多了编码路径变长、束搜索的展开次数增加；同时后层码本虽然小，但聚类与残差推进的开销仍要付。

### 取舍三：渐进维度聚类换训练质量

默认 `Train_progressive_dim` 比普通 k-means 慢，但在高维残差上通常更稳。关掉它走普通 `Clustering` 更快，适合维度低或训练数据少的场景。`Train_refine_codebook` 再追加最小二乘精修，用训练时间换码本质量——这些开关都靠位标志组合，调用方要理解每个位对应哪条路径。

### 取舍四：内存上限内建在算法里

`max_mem_distances` 让束搜索在 `memory_per_point()` 估算超限时自动切批，`ComputeCodesAddCentroidsLUT0MemoryPool` 等内存池按批复用缓冲。这换来了可控的内存峰值，代价是批变小后并行度下降。把内存预算做成一等参数，而不是寄希望于调用方估算，是这个实现值得借鉴的地方。

## 边界与常见误解

**误解一：以为残差量化默认逐层贪心。** 不是。`max_beam_size` 默认 5，训练时 `cur_beam_size` 会扩到 5——默认就是束搜索。要贪心得显式把 `max_beam_size` 设成 1。

**误解二：以为每层码本都在拟合原始向量。** 不。除第 0 层外，每层拟合的是上一层剩下的残差。这正是误差逐层变小、曲线前陡后平的原因。

**误解三：以为 `nbits` 必须各层相同。** 不。`nbits` 是 `std::vector<size_t>`，每层独立；`codebook_offsets` 与 `tot_bits` 都逐层推导。残差逐层变小，后层本就可以用更少位。

**误解四：以为 `train_type` 是互斥枚举。** 它是 `int` 位标志，可以组合。`Train_top_beam`、`Train_refine_codebook`、`Skip_codebook_tables` 都是可与 `Train_progressive_dim` 叠加的位，用按位与判断。

**误解五：以为 `ResidualQuantizer` 自己能搜全库。** 它是量化器，只负责码本与编解码。全库搜索要套进 `IndexPQ` 或 `IndexIVF` 这类索引，靠 LUT 或扫描码来做近邻。

**误解六：以为束宽越大越好。** 束宽超过某个值后精度增益趋平，`max_mem_distances` 还会把批切小导致并行度下降。它是精度/成本旋钮，不是越大越好的质量开关。

**误解七：以为 `decode` 由子类实现。** 不。`decode` 在 `AdditiveQuantizer` 基类里统一实现，RQ 只重写 `compute_codes_add_centroids` 与 `train`。换算法不换解码公式。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/impl/ResidualQuantizer.h` | `ResidualQuantizer` | 子类声明与全部可调参数 |
| `faiss/impl/ResidualQuantizer.h` | `max_beam_size` | 束宽上限，贪心/束搜索切换旋钮 |
| `faiss/impl/ResidualQuantizer.h` | `train_type` | 聚类方式与训练开关的位标志 |
| `faiss/impl/ResidualQuantizer.cpp` | `train` | 逐层聚类 + 束搜索推进残差 |
| `faiss/impl/ResidualQuantizer.cpp` | `compute_codes_add_centroids` | 编码入口，分块与 LUT 分派 |
| `faiss/impl/ResidualQuantizer.cpp` | `beam_search_encode_step` | 单步束搜索展开与残差推进 |
| `faiss/impl/AdditiveQuantizer.cpp` | `decode` | 逐层取码本向量累加的统一解码 |
| `faiss/impl/residual_quantizer_encode_steps.h` | `compute_codes_add_centroids_mp_lut0` | `use_beam_LUT == 0` 的编码路径 |
| `faiss/Clustering.h` | `ProgressiveDimClustering` | 默认渐进维度聚类器 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`ResidualQuantizer` 与 `AdditiveQuantizer` 的定义与实现出处。
- [Improved Residual Vector Quantization 论文](https://arxiv.org/abs/1509.05195)：渐进维度聚类与残差量化的理论背景。
- [Revisiting Additive Quantization 论文](https://arxiv.org/abs/1608.04214)：加性量化框架与束搜索编码的理论基础。

## 与主核 / AI 的关系

主核用定长 `vstore` 保留 fp32 精度，残差量化用多层码本叠加换空间——两者在「定长记录换寻址方式」上同构，但一个有损一个无损。五条工程启示：

1. **层数要成为可解释的旋钮。** `M` 与 `nbits` 直接决定码长和误差，调用方能按预算推算。给 agent 设计量化或分层抽象时，也要让「加一层换多少精度/体积」可计算，而不是一个黑盒深度参数。
2. **默认参数要按真实场景选。** `max_beam_size = 5` 是束搜索而非贪心，文档若写「逐层贪心」就会误导。让 agent 生成代码前必须回源码核默认值，不能照抄概述。
3. **把内存预算内建进算法。** `max_mem_distances` 与 `memory_per_point()` 让束搜索自动分块，避免爆内存。给 agent 写搜索类算法时，内存预算应当是一等参数。
4. **一个解码公式配多种编码策略。** RQ 与 LSQ 共享 `decode`，只换 `compute_codes_add_centroids`。这种「存储与算法解耦」让系统能平滑替换实现。
5. **训练与查询要用同一个搜索策略。** `max_beam_size` 同时约束训练与编码，避免「训练用贪心、查询用束搜索」的错配。给 agent 设计双阶段系统时，要保证两阶段的参数语义一致。
