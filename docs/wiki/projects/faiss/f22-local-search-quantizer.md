---
project: faiss
feature: local-search-quantizer
title: LocalSearchQuantizer 局部搜索量化：扰动试改码字、ICM 优化与接受回退
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/LocalSearchQuantizer.h
    symbols: [LocalSearchQuantizer, train_iters, encode_ils_iters, train_ils_iters, icm_iters, nperts, lambd, p, update_codebooks_with_double, IcmEncoder, IcmEncoderFactory, set_binary_term]
  - path: faiss/impl/LocalSearchQuantizer.cpp
    symbols: [train, perturb_codebooks, compute_codes_add_centroids, update_codebooks, icm_encode, icm_encode_impl, icm_encode_step, perturb_codes, compute_binary_terms, compute_unary_terms, evaluate, random_seed, chunk_size]
  - path: faiss/impl/AdditiveQuantizer.h
    symbols: [AdditiveQuantizer, codebooks, nbits, decode, pack_codes]
---

# LocalSearchQuantizer 局部搜索量化：扰动试改码字、ICM 优化与接受回退

## 先讲个场景

你已经知道加性量化把一条向量表示成 M 个码本向量之和，也知道残差量化走的是「逐层减残差 + 束搜索」这条路。现在换个思路：既然解码只是把 M 个码本向量相加，那编码本质上就是在每一层的码本里挑一个编号，让这 M 个向量之和尽量贴近原向量。残差量化按层顺序决策，第二层依赖第一层的结果；如果你不想让这种顺序束缚，可以把 M 层看成 M 个可独立调整的坐标，反复地「固定其他层，只优化这一层」，一轮一轮轮转，直到误差不再下降。

这就是 ICM（迭代条件模式，iterative conditional mode）的思路。但光靠坐标下降会卡在局部最优——第一层挑错了，后面轮转也跳不出来。faiss 的 `LocalSearchQuantizer` 于是再加一层：每轮先给当前码字组合随机扰动几个位置，把解踢出局部最优，再跑 ICM 收敛，若新解比历史最优更好就接受、否则回退到旧解。反复这个过程，就是局部搜索。代价也很直白：训练要跑 `train_iters` 轮，每轮都编码、更新码本、扰动码本，比残差量化的逐层推进慢得多。

这一页讲清四件事：ICM 在固定其他层时怎么为单层选最优码字、扰动与接受回退怎么让搜索逃出局部最优、训练时码本怎么由码字反解出来，以及这一整套状态在内存里长什么样。

<figure class="wiki-viz" data-viz="faiss-lsq-perturb-steps" data-kind="step-machine" data-title="局部搜索一轮推进：扰动码字、ICM 优化、比较误差、接受或回退"></figure>

## 一句话职责

`LocalSearchQuantizer` 是 `AdditiveQuantizer` 的子类：它用 ICM 迭代优化 M 层码字组合——固定其他层、为单层选使重构误差最小的码字，逐层轮转；每轮先随机扰动 `nperts` 个码字跳出局部最优，用 `best_codes` / `best_objs` 保存历史最优，试改后误差更小才接受。训练时交替调用 `update_codebooks` 反解码本与 `icm_encode` 重编码，靠 `LSQTimer` 记录各阶段耗时。

## 机制是什么

### ICM：固定其他层，逐层求最优

加性量化的重构误差是 `L = (X − Σ cj)²`。把这一项对第 m 层的码字单独拿出来看，X² 对所有候选一样，可以忽略；剩下一项是 `-2X·cm`（只依赖 cm 的一元项），另一项是 `(Σ cj)²`（依赖 cm 与其他层的叉积，二元项）。两项都能预计算成查找表：一元项 `unaries` 的形状是 `[M, n, K]`，二元项 `binaries` 的形状是 `[M, M, K, K]`。有了这两张表，为第 m 层选码字就是一次 K 个候选的查表取最小值，不必每次重新算 d 维向量内积。

`icm_encode_step` 对每条向量、每个 ICM 迭代、每一层 m，把该层 K 个候选的一元项拷进 `objs`，再把其他层当前的码字对应的二元项累加进去，最后用 `HeapWithBucketsCMaxFloat<16, 1, SL>::addn` 找出最小的那个，写回 `codes[i*M + m]`。这步用 SIMD 与预取优化——源码里对 `other_m + 1` 那一层做 `prefetch_L1`，因为循环顺序固定，可以提前把下一组二元项拉进缓存。

### 局部搜索：扰动跳出局部最优

只做 ICM 会停在局部最优。`icm_encode_impl` 的做法是：先编码一次得到初始码字，用 `evaluate` 算出每条向量的误差存进 `best_objs`，同时把码字拷进 `best_codes`。然后跑 `ils_iters` 轮：每轮先用 `perturb_codes` 随机改 `nperts` 个位置的码字（每层等概率、新码字在 0..K-1 间均匀采样），再用 `icm_encode_step` 从扰动后的解重新收敛，用 `evaluate` 算新误差 `icm_objs`，逐条比较——只有当 `icm_objs[i] < best_objs[i]` 才更新 `best_codes[i]` 与 `best_objs[i]`，并记下 `n_betters`。每轮结束把 `best_codes` 拷回 `codes`，所以下一轮是在历史最优上继续扰动，而不是在刚被拒的差解上打转。这保证了搜索不会越改越差。

### 训练：码字与码本交替优化

`LocalSearchQuantizer::train` 的循环写在 `train_iters` 层里，每轮三步：调 `update_codebooks(x, codes, n)` 用当前码字反解码本；调 `perturb_codebooks` 给码本加高斯扰动（SR-D）；调 `icm_encode(codes, x, n, train_ils_iters, gen)` 重编码。反解码本步把码字矩阵 B 当成稀疏指示矩阵，最小化 `L = (X − BC)²` 得正规方程 `C = (B'B + lambd·I)⁻¹ B'X`——`lambd` 是加在 `B'B` 对角线上的正则项，让矩阵可逆。`update_codebooks_with_double` 决定用 `dmat_inverse`/`dgemm_` 的双精度路径，还是 `fmat_inverse`/`sgemm_` 的单精度路径；前者更稳，后者更快。

码本扰动的温度 `T = pow(1 − (i+1)/train_iters, p)` 随训练轮数衰减，`p` 默认 0.5。扰动幅度是 `T × N(0, stddev[i]) / M`，`stddev` 是训练数据各维的标准差，按维度缩放让各维的扰动量与数据尺度相称；除以 M 是把总扰动均摊到各层。这本质是模拟退火：早期温度高、扰动大，敢于跳出；后期温度低、扰动小，逐步收敛。

### 编码：与训练共用 ICM

`compute_codes_add_centroids` 先查 `is_trained`（失败抛「LSQ is not trained yet.」），随机初始化码字，再调 `icm_encode` 并传入 `encode_ils_iters`（默认 16），最后 `pack_codes` 按 `nbits` 把码字写成紧凑字节串。注意训练用 `train_ils_iters`（默认 8）、编码用 `encode_ils_iters`（默认 16）——编码时预算更宽，因为查询期码本已固定，值得多搜几轮。

### 快慢与质量的交换

ICM 每一步的成本是 O(n × M² × K)（每条向量每层要累加其他 M-1 层的二元项），局部搜索再乘上 `ils_iters`，训练再乘上 `train_iters`。`encode_ils_iters = 16`、`train_ils_iters = 8`、`train_iters = 25` 三个默认值相乘，训练期的编码工作量相当可观。换来的是「各层独立调整、不受顺序束缚」的搜索自由度——同等码长下重构质量通常优于逐层贪心。

### 它不解决什么

LSQ 不保证全局最优——局部搜索只是在多个局部最优间跳，扰动次数有限。它不管最近邻搜索结构，只是量化器。它也不自动决定 M 与 K，构造时定死。它和残差量化共享 `AdditiveQuantizer` 的码本布局与解码公式，差异只在编码策略——所以它不能替代 IVF 的粗分区，也不提供 ADC 距离表；搜索要套进别的索引。

<figure class="wiki-viz" data-viz="faiss-lsq-accept-flow" data-kind="flow-chart" data-title="试改后比较误差：更小才接受并更新最优，否则回退保留历史最优"></figure>

## 数据结构长什么样

### 参数字段一览

| 字段 | 默认值 | 作用 |
|---|---|---|
| `K` | 构造给定 | 每层码本大小，`1 << nbits[0]` |
| `train_iters` | 25 | 训练轮数 |
| `encode_ils_iters` | 16 | 编码时局部搜索轮数 |
| `train_ils_iters` | 8 | 训练时局部搜索轮数 |
| `icm_iters` | 4 | 每次 ICM 在层间轮转的次数 |
| `nperts` | 4 | 每轮扰动的码字位置数 |
| `p` | 0.5 | 码本扰动温度衰减指数 |
| `lambd` | 1e-2 | 码本反解的正则系数 |
| `chunk_size` | 10000 | 编码时分批的向量数 |
| `random_seed` | 0x12345 | 随机种子 |
| `update_codebooks_with_double` | true | 反解码本是否走双精度 |
| `icm_encoder_factory` | nullptr | 自定义 ICM 编码器工厂 |

`nperts` 在 `train` 开头被 `std::min(nperts, M)` 夹到不超过 M——层数少于 4 时不会扰动超过层数的位置。`train` 还断言 `K == (1 << nbits[0])`，要求各层码本大小一致（LSQ 不支持逐层不同位宽）。

### 码字的三份状态

`icm_encode_impl` 里同时存在三份 `n × M` 的码字矩阵：`codes`（当前试探解，会被扰动和 ICM 改写）、`best_codes`（历史最优，只在误差变小时更新）、以及每轮临时计算的 `icm_objs`（每条向量试探解的误差）。`best_objs` 保存历史最优误差。每轮结束 `memcpy(codes, best_codes, n*M*sizeof(int32_t))` 把当前解重置回历史最优——这是「回退」的落点，下一轮从这个基线再扰动。

### 两张预计算查找表

`unaries` 形状 `[n, M, K]`，由 `compute_unary_terms` 用 `sgemm_` 算 `-2 · x · codebook^T` 得到（源码里 `alpha = -2.0`）。`binaries` 形状 `[M, M, K, K]`，由 `compute_binary_terms` 算每对码本向量的 `2 · <c1, c2>`（`ip * 2`）。两者合起来是重构误差展开式里与候选码字有关的两项；X² 被丢掉，因为它对所有候选相同。这两张表让单层选码从 d 维内积降到 K 次查表。

### 码本的存储布局

`codebooks` 继承 `AdditiveQuantizer`，但 LSQ 自己按 `[M, K, d]` 布局填写：`codebooks.resize(M * K * d)`，第 m 层第 k 个中心在 `codebooks[m*K*d + k*d]`。这与基类 `decode` 期待的 `codebook_offsets[m] + idx` 一致——因为各层 K 相同，`codebook_offsets[m] = m*K`。`update_codebooks` 的双精度分支里 `bx`、`bb`、`d_codebooks` 分别对应 B'X、B'B 与解出的 C，最后逐个转成 float 写回 `codebooks`。

### 计时器与编码器抽象

`LSQTimer` 是一个 `unordered_map<string, double>`，配合 `LSQTimerScope` 用 RAII 记录 `train`、`update_codebooks`、`perturb_codebooks`、`icm_encode`、`encode` 等阶段的累计耗时。`icm_encoder_factory` 允许注入自定义 `IcmEncoder`——默认走 `lsq::IcmEncoderFactory().get(this)`，自定义工厂可以替换 `encode` 实现（比如多线程或专用 SIMD）。`set_binary_term` 在编码前一次性算好二元表，所有 chunk 复用。

### IcmEncoder 的开销布局

`IcmEncoder` 自己持有一份 `binaries` 向量与一个指向 `LocalSearchQuantizer` 的指针，析构时什么都不做。`set_binary_term` 先 `compute_binary_terms` 算出 `[M,M,K,K]` 的全量叉积表，存进这份成员——M=8、K=256 时它就有约 4 亿个 float，超过 1.5 GB，是 LSQ 内存占用的大头。这也是 `K` 不宜过大的实际原因：参数表本身爆炸，不只是计算慢。编码按 `chunk_size=10000` 切块，是因为 `unaries` 按 `[n,M,K]` 分配，n 太大时这块也会显著占内存；切块让一元表在每块上重新算、用完即弃。

### 参数之间的相互约束

`K == 1 << nbits[0]` 这条断言把 nbits 与 K 绑死，各层位宽必须一致；不像 RQ 那样可以逐层配 `nbits`。`nperts` 被夹到不超过 M，层数少时扰动位置数自动收缩。温度衰减指数 `p` 与 `train_iters` 共同决定每轮扰动幅度：`T = (1 − (i+1)/train_iters)^p`，`p` 越大早期衰减越慢。`lambd` 作用在 `[M*K, M*K]` 的对角线上，M*K 越大、码字矩阵越稀疏，正则越重要——这些参数不是彼此独立的，调一个要连带看其他几个。

<figure class="wiki-viz" data-viz="faiss-lsq-code-state" data-kind="collection-state" data-title="当前试探码字与历史最优码字的集合状态：谁在被试探、谁被保留"></figure>

## 怎么实现的

### 第一步：训练准备与随机初始化

`train` 先断言 `K == 1 << nbits[0]`，再把 `nperts` 夹到不超过 M，重置计时器。接着 `codebooks.resize(M * K * d)` 分配码本，用 `random_int32(codes, 0, K-1, gen)` 把 `n × M` 的码字随机初始化。`stddev` 按维度算：对每一维先求均值，再算各样本与均值之差的平方和开根，得到该维标准差，供后面码本扰动按尺度缩放。`verbose` 模式下会先 `evaluate` 一次，打印 "Before training" 的目标值。

### 第二步：反解码本——正规方程与正则项

`update_codebooks` 把码字矩阵 B 视为 `[n, M*K]` 的稀疏指示矩阵（每行 M 个 1，位置由码字决定）。目标 `L = (X − BC)²` 对 C 求导并令零，得 `C = (B'B)⁻¹ B'X`。实现里先累加 `bb = B'B`：对角线 `bb[idx1][idx1] += 1`，非对角 `bb[idx1][idx2] += 1`，注意 `m2` 从 `m+1` 起并对称填两侧。然后给对角线加 `lambd`——注释写明这是为了让 `B'B` 可逆。接着 `dmat_inverse`/`fmat_inverse` 求逆，`bx` 累加各向量对自己所选码本的贡献（`dfvec_add`/`fvec_add`），最后 `dgemm_`/`sgemm_` 算出 C 写回 `codebooks`。

### 第三步：码本扰动——模拟退火的 SR-D

`perturb_codebooks` 先按各维 stddev 造 `normal_distribution<float>(0, stddev[i])`，再对每层、每码字、每维执行 `codebooks[...] += T * distribs[i](gen) / M`。温度 `T = pow((1 − (i+1)/train_iters), p)` 在当前轮 i 上计算：i=0 时接近 1，最后一轮接近 0。除以 M 把扰动均摊到各层，避免多层叠加时总幅度失控。扰动让码本跳出当前码字组合对应的局部最优，给下一轮 ICM 一个新的起点。

### 第四步：ICM 编码——一元项与二元项的组装

`icm_encode` 先取编码器（自定义工厂或默认 `IcmEncoderFactory`），调 `set_binary_term` 一次算好 `binaries`，然后按 `chunk_size` 把 n 条向量切块，逐块调 `icm_encoder->encode`。`icm_encode_impl` 是默认编码器的核心：先 `compute_unary_terms` 算 `unaries`，用 `evaluate(codes, x, n, best_objs)` 得到初始误差，把码字存进 `best_codes`，然后进入 `ils_iters` 轮局部搜索。

### 第五步：局部搜索一轮——扰动、收敛、比较、回退

每轮开头 `perturb_codes` 随机改每条向量的 `nperts` 个位置（`m_distrib(0, M-1)` 选层，`k_distrib(0, K-1)` 选新码字）。接着 `icm_encode_step(codes, unaries, binaries, n, icm_iters)` 从扰动解重新收敛。然后用 `evaluate` 算新误差 `icm_objs`，在 OpenMP 并行循环里逐条比较：若 `icm_objs[i] < best_objs[i]`，更新 `best_objs[i]` 与 `best_codes[i*M .. i*M+M]`，`n_betters` 加一；否则什么都不做——这就是「拒绝」。循环末尾 `memcpy(codes, best_codes, ...)` 把试探解重置回历史最优。`mean_obj` 累加的是 `best_objs`，打印时反映当前基线质量，不是试探解的质量。

### 第六步：单层选码——HeapWithBucketsCMaxFloat 取最小

`icm_encode_step` 是最内层循环，用 `with_simd_level_256bit` 固定 SIMD 级别一次，避免在内层反复分派。对每条向量、每个 ICM 迭代、每层 m：先把 `unaries[m][i][code]` 拷进 `objs[code]`；再遍历其他层 other_m，按 `binaries[other_m, m, code2, code]` 累加二元项（注释解释对称性：用 `binaries[other_m, m, code2, code]` 代替 `[m, other_m, code, code2]`）；最后 `HeapWithBucketsCMaxFloat<16, 1, SL>::addn(K, objs, 1, &best_obj, &best_code)` 取最小。它用最大堆结构的「取 top-1 最小值」技巧——把候选取负或反向比较——避免全量排序。

### 第七步：训练收尾

`train_iters` 轮结束后置 `is_trained = true`。随后用 `decode_unpacked` 把训练码字解回向量，算每条的范数交给 `train_norm`——范数位追加到码尾并计入 `code_size`，与 RQ 的收尾一致。`verbose` 模式下 `scope.finish()` 并逐项打印 `lsq_timer.t` 里各阶段的耗时，方便判断瓶颈在 `update_codebooks` 还是 `icm_encode`。

### 第八步：编码入口与分批

`compute_codes_add_centroids` 查训练状态后，随机初始化码字，调 `icm_encode(codes, x, n, encode_ils_iters, gen)`——注意这里用的是编码专用轮数而非训练轮数。最后 `pack_codes(n, codes, codes_out, -1, nullptr, centroids)` 把未打包的 int32 码字按 `nbits` 写成紧凑字节；`centroids` 非空时在打包阶段加到向量上，服务于 IVF 残差场景。

### 第九步：evaluate 的双角色

`evaluate` 既用于训练中每轮打印目标值，也用于局部搜索里算 `best_objs` / `icm_objs`。它调 `decode_unpacked` 把码字解回向量，再算与原向量的平方距离，若 `objs != nullptr` 则逐条写入。局部搜索的接受判据完全依赖它——误差的定义在这里统一，训练与编码不会各算各的。

### 第十步：一元项里其实还藏着范数项

前面把一元项简化成 `-2x·c`，但源码里 `compute_unary_terms` 的完整式子多了半截。`sgemm_` 那一支用 `alpha = -2.0` 算出 `-2x·c`；紧接着它又算了一份 `norms(M*K)`——对每层每码字调 `fvec_norms_L2sqr` 得到 `||c||²`；然后用一个 OpenMP 循环把 `norms[m*K + k]` 加回 `u = unaries + m*n*K + i*K` 的每一位。重构误差展开式 `||x − Σc||² = x² − 2x·Σc + ||Σc||²`，而 `||Σc||² = Σ||c||² + Σ_{m<o} 2c_m·c_o`——前者就是补进一元项的范数，后者正是二元项 `compute_binary_terms` 里那个 `ip * 2`。两处合起来才是完整误差，缺任何一处，ICM 选出来的码字就不是真正的最小误差解。这个细节说明「看注释里的公式」不够，得看实际写进 `unaries` 的每一项。

### 第十一步：stddev 为什么按维算且用 OpenMP

`train` 开头算 `stddev` 时按维度并行：外层 `#pragma omp parallel for` 遍历 d，每维独立扫全部 n 条样本，先求均值再求平方差。之所以逐维而不是整体算一个标准差，是因为 `perturb_codebooks` 要按 `normal_distribution<float>(0, stddev[i])` 为每个维度构造分布——各维数据尺度不同，统一扰动会让大量纲维度被过度扰动、小量纲维度几乎不动。除以 M 再乘温度，则把总扰动幅度按层数均摊，避免 M 大时叠加超界。

### 第十二步：evaluate 的 SIMD 分派与并行归约

`evaluate` 用 `with_simd_level` 固定一次 SIMD 级别，内部 `#pragma omp parallel for reduction(+ : local_obj)` 并行扫向量。每条向量先清零 `decoded_i`，按层取 `codebooks + m*K*d + code[m]*d` 用 `fvec_add` 累加，再 `fvec_L2sqr<SL>` 算平方误差。归约变量是线程局部的 `local_obj`，循环结束累加成总误差，最后除以 n 得到平均目标值。注意 `objs[i] = err` 写的是**单条**误差（未除 n），而返回值是**平均**误差——局部搜索比较的是前者，训练 `verbose` 打印的是后者，两者量纲不同但都被叫作 obj，读日志时容易混淆。

### 第十三步：IcmEncoder 的间接层与 chunk

`icm_encode` 不直接调 `icm_encode_impl`，而是先取 `icm_encoder_factory`：为 `nullptr` 时 `new` 一个默认 `lsq::IcmEncoderFactory().get(this)`，否则用注入的工厂。这个间接层让调用方能替换整个 `encode` 实现（例如多线程分块或专用 SIMD），而不改量化器本体。`IcmEncoder::set_binary_term` 只做两件事：`binaries.resize(M*M*K*K)` 再 `lsq->compute_binary_terms(binaries.data())`；`encode` 则一行转调 `lsq->icm_encode_impl(codes, x, binaries.data(), gen, n, ils_iters, verbose)`。返回前 `icm_encode` 按 `chunk_size` 切块，逐个调用并把 `verbose` 只开在首块——否则每块都打印进度会刷屏。`unique_ptr` 在作用域结束时自动释放编码器，不需要手动 `delete`。

### 第十四步：计时器的 RAII 语义

`LSQTimerScope` 构造时记 `t0 = getmillisecs()`，`finish()` 里算 `delta = now − t0` 并 `timer->add(name, delta)`，析构时若 `finished == false` 会补一次 `finish()`。这个 RAII 设计保证早退路径也记账——即使中途抛异常，计时器也会在栈展开时累加。`train` 用最外层的 `scope(&lsq_timer, "train")` 包住全流程，内部各阶段各自开一个 scope；`verbose` 时最后遍历 `lsq_timer.t` 打印每项耗时。由于 `LSQTimer` 的注释明确写着「NOT thread-safe」，这些 scope 都在单线程主线程上用，OpenMP 并行循环里不会出现计时器写入。

### 第十五步：扰动码字的分布与约束

`perturb_codes` 用两个均匀分布：`uniform_int_distribution<size_t> m_distrib(0, M-1)` 选要改哪一层，`uniform_int_distribution<int32_t> k_distrib(0, K-1)` 选该层的新码字。对每条向量循环 `nperts` 次，每次独立采样并写 `codes[i*M + m] = k_distrib(gen)`。注意这里没有去重——同一个层可能被选中多次，最后一次覆盖前面；也没有「不能等于原值」的约束，扰动可能什么都没改。这与码本扰动不同：码本扰动是高斯连续偏移，码字扰动是离散重采样。两者配合——码本扰动让连续参数跳出，码字扰动让离散组合跳出。

### 第十六步：单层选码的 SIMD 分派与预取

`icm_encode_step` 用 `with_simd_level_256bit` 在循环外固定一次 256 位 SIMD 级别，避免在内层反复分派。循环内部用 `#pragma omp parallel for schedule(FAISS_OMP_DYNAMIC)` 并行扫向量，每条向量开一个 `std::vector<float> objs(K)`。累加二元项时有一个预取细节：对 `other_m + 1 < M` 的下一层，先算好 `binary_idx = (other_m+1)*M*K*K + m*K*K + code2*K` 并 `prefetch_L1(binaries + binary_idx)`——因为 other_m 是递增遍历的，提前把下一组拉进 L1 能掩盖内存延迟。最终用 `HeapWithBucketsCMaxFloat<16, 1, SL>::addn(K, objs.data(), 1, &best_obj, &best_code)` 取最小：这是一个桶式堆结构，用 16 个桶加速 top-1 选取，比逐元素比较或全排序都快。

### 第十七步：二元项的对称性改写

`compute_binary_terms` 对每对层 `(m1, m2)`、每对码字 `(code1, code2)`，取两层码本向量算 `fvec_inner_product`，把结果乘以 2 存进 `binaries[m1*M*K*K + m2*K*K + code1*K + code2]`。为什么是 `ip * 2`？因为误差展开式里交叉项是 `2·c_m·c_o`，而这个 2 被提前乘进了表里。表关于 `(m1,m2)` 与 `(code1,code2)` 对称——源码注释明确说「It is symmetric over (m <-> other_m) and (code <-> code2)」，所以在 `icm_encode_step` 里可以用 `binaries[other_m, m, code2, code]` 代替 `[m, other_m, code, code2]`，只要索引时对上即可。这个对称性让表只需算上三角，但实现里仍是全量填充——用空间换了索引逻辑的简单。

### 第十八步：从码字到最终字节

`compute_codes_add_centroids` 最后一步 `pack_codes(n, codes.data(), codes_out, -1, nullptr, centroids)` 把 `n×M` 的 int32 码字压成 `n×code_size` 的紧凑字节。按 `AdditiveQuantizer.h` 的签名，四个可选参数依次是 `ld_codes`（输入码字矩阵的行跨距，-1 表示按 n 连续）、`norms`（外部提供的范数，nullptr 表示按需自己算）、`centroids`（打包前要加到向量上的中心，IVF 残差场景用）。所以 `-1` 不是「覆盖位宽」，`nullptr` 也不是「不改码本」——分别是跨距与范数的缺省值。打包复用基类 `AdditiveQuantizer::pack_codes`，用 `BitstringWriter` 按各层 nbits 逐位写。解码则复用 `decode`：这些共享代码保证 LSQ 与 RQ 的码在网络传输、磁盘序列化上是同一套格式。

### 第十九步：训练里的双精度门控

`update_codebooks` 里 `update_codebooks_with_double` 这个布尔把实现劈成两半。true 分支用 `std::vector<double>` 存 `bb`、`bx`，`dmat_inverse` 求逆、`dfvec_add` 累加、`dgemm_` 相乘，最后逐个强转回 float 写进 `codebooks`；false 分支用 `std::vector<float>` 与 `fmat_inverse`/`fvec_add`/`sgemm_`。两段的计算结构完全一样，只是精度不同。默认 true 不是随便选的：`B'B` 是 `[M*K, M*K]` 的方阵，M*K 常在 2048 以上，求逆对数值误差敏感；单精度在病态矩阵上可能得到负对角或发散的解。双精度把矩阵求逆的误差压下来，代价是内存翻倍、BLAS 走 d 系列 kernel 慢一截。这个开关让调用方按问题规模选——小规模、条件数好就关掉换速度。

### 第二十步：lambd 对角加载的数值意义

正规方程 `C = (B'B + lambd·I)⁻¹ B'X` 里，`lambd = 1e-2` 加在 `bb[i*(M*K) + i]`（对角线上）。源码注释直言 "Add a regularization term to make B'B inversible"。为什么 `B'B` 可能奇异？码字矩阵 B 是稀疏指示矩阵，每行只有 M 个 1。当某个码字组合在训练集里没出现（对应列全零），`B'B` 的那一列/行就是 0，矩阵奇异。加对角加载保证正定可逆。`lambd` 越大，解越偏向零向量、越稳定但拟合能力越弱——这是典型的偏差/方差旋钮。它与双精度门控一起，构成这道反解步骤的数值防线。

### 第二十一步：随机种子的双处使用

`random_seed = 0x12345` 在训练与编码里各用一次：训练开头 `std::mt19937 gen(random_seed)` 驱动随机初始化、码本扰动、码字扰动；`compute_codes_add_centroids` 里又造一个新的 `std::mt19937 gen(random_seed)` 驱动编码的随机初始化与扰动。两者用同一个种子但彼此独立——这意味着重建同一个 LSQ 对象、用同样数据编码，会得到完全相同的码字，结果可复现。给 agent 写带随机性的算法时，这种「固定种子 + 独立发生器」是让实验可重现的关键；把种子写死在默认值也方便调试，但要暴露成字段让调用方能换。

### 第二十二步：verbose 的四次 evaluate 开销

把前面几步串起来看一次训练轮的全部动作：更新码本 → 算 `evaluate`（若 verbose）→ 扰动码本 → 算 `evaluate`（若 verbose）→ ICM 编码 → 算 `evaluate`（若 verbose）。也就是 `verbose=true` 时每轮额外做三次全量解码与距离计算。在 n=100 万、M=8、d=128 的规模上，一次 evaluate 要解一百万条向量再算平方距离——三次就是三倍额外开销。`verbose` 默认 false 是刻意的：诊断时打开看 obj 曲线，训练完必须关掉。这也是「可观测性有成本」的一个具体例子——日志不是免费的。

<figure class="wiki-viz" data-viz="faiss-lsq-search-curve" data-kind="curve-plot" data-title="局部搜索轮数增加时训练误差下降并趋于平台"></figure>

## 一次操作里数据怎么变

拿 `d = 8`、`M = 4`、`K = 16`、`train_iters = 2`、`train_ils_iters = 2`、`nperts = 2`、一条向量走一轮训练。

| 步 | 动作 | `codes`（试探） | `best_codes`（最优） | `best_objs` |
|---|---|---|---|---|
| 0 | 随机初始化 | `[3,7,2,11]` | 同左 | 12.4 |
| 1 | `update_codebooks` 反解码本 | 不变 | 不变 | 不变 |
| 2 | `perturb_codebooks` 加噪 | 不变 | 不变 | 不变 |
| 3 | `perturb_codes` 改 2 个位置 | `[9,7,2,3]` | `[3,7,2,11]` | 12.4 |
| 4 | `icm_encode_step` 收敛 | `[8,6,2,4]` | `[3,7,2,11]` | 12.4 |
| 5 | `evaluate` 比较 | 误差 10.1 < 12.4 | 接受 → `[8,6,2,4]` | 10.1 |
| 6 | 第二轮…… | 从 `[8,6,2,4]` 再扰动 | 保留更优者 | 只降不升 |

第 5 步是关键：试探解误差 10.1 比历史最优 12.4 小，于是 `best_codes` 更新，`best_objs` 降到 10.1。若试探解误差是 14.0，则两个 best 都不动，`codes` 在轮末拷贝回 `[3,7,2,11]`——搜索不会越改越差。

### 接受与拒绝两条路径

接受路径上，`n_betters` 加一，`best_objs[i]` 与 `best_codes[i]` 同时更新；拒绝路径上，这两者都保持原值。两条路径最后都要 `memcpy(codes, best_codes, ...)`——所以试探解总被重置回历史最优，下一轮从这个基线出发。这个设计把「搜索历史」压缩进了 `best_codes` 一份数组，不需要维护候选池。

### 一元项与二元项的分工

`unaries` 只依赖 x 与码本，一轮 ILS 内不变，可以复用；`binaries` 只依赖码本，整个编码过程不变，`set_binary_term` 算一次。每轮变的只有 `codes`。所以局部搜索的每次试探成本主要是查表与累加，不需要重算 d 维内积——这是 ICM 比朴素枚举快得多的主要原因。

### 训练轮与编码轮的预算差

训练 `train_iters = 25` 轮、每轮 `train_ils_iters = 8` 次局部搜索；编码 `encode_ils_iters = 16` 次但只跑一次（不在训练循环里）。训练的总搜索量约 25×8 = 200 次局部搜索，编码 16 次。训练贵在「码字和码本都要反复更新」，编码贵在「码本已固定、值得多搜几轮」。

### 一次 evaluate 到底算了什么

`evaluate` 内部先 `decode_unpacked(codes, x_recons, n)` 按各层码本向量之和重建每条向量，再算 `fvec_L2sqr(x, x_recons, n*d)` 的平方距离。若 `objs` 非空，则逐条写入。训练里它被调用的时机有四类：初始化后打 "Before training"、每轮更新码本后、扰动码本后、重编码后——开着 `verbose` 时每轮要额外做三次全量解码与距离计算。局部搜索里它每轮被调用一次，结果直接决定接受还是回退。所以 `evaluate` 的代价不算小，`verbose` 在大规模训练集上会明显拖慢训练——这也是它默认关闭的原因。

### 为什么一元项可以整轮复用

`compute_unary_terms` 用 `sgemm_("Transposed","Not transposed", ..., alpha=-2.0, ...)` 算出每层每个码字对目标向量的 `-2·x·c` 贡献，形状 `[n,M,K]`。它只依赖 x 与码本，而一轮 ILS 内这两者都不变——变的只有 `codes`。所以 `icm_encode_impl` 在进入 `ils_iters` 循环前算一次 `unaries`，循环里只反复查表与累加二元项。把不变量提到循环外，是 ICM 内循环能跑到 SIMD 速度的前提。

## 关键取舍

### 取舍一：ICM 换搜索自由度，换来了顺序依赖的解除

RQ 的逐层决策让第二层依赖第一层；LSQ 把各层当独立坐标反复轮转，不受顺序束缚。代价是每步要累加其他所有层的二元项，成本 O(M²K)，层数多时明显贵于 RQ 的束搜索。faiss 把两种策略都实现出来，让用户按精度/速度选。

### 取舍二：扰动是逃出局部最优的门票，也是训练慢的根源

`nperts = 4` 每轮随机改 4 个码字，配合 `ils_iters` 轮，把解从局部最优里踢出来。但每踢一次就要重新 ICM 收敛并 `evaluate`，`train_iters × train_ils_iters` 相乘后成本很高。调小这两个值能加速训练，但会退化成普通 ICM，容易卡在局部最优。

### 取舍三：双精度反解换数值稳定

`update_codebooks_with_double = true` 让 `B'B` 求逆走 `dmat_inverse`/`dgemm_` 双精度路径。码字矩阵在样本少、层数多时容易秩亏，`lambd` 正则让矩阵可逆，双精度进一步减少求逆误差。关掉它用单精度更快，但在病态问题上可能得到失真码本。

### 取舍四：训练与编码用不同的搜索预算

`train_ils_iters = 8`、`encode_ils_iters = 16` 是刻意分开的：训练时码本还在变，搜太深意义不大；编码时码本固定，多搜几轮直接换质量。把两者合并成一个参数会要么浪费训练时间、要么牺牲编码质量。

## 边界与常见误解

**误解一：以为 LSQ 走逐层残差推进。** 不。它用 ICM 把 M 层当独立坐标反复优化，只有 `AdditiveQuantizer` 的解码累加与 RQ 共享。训练里没有「残差逐层减小」这条主线。

**误解二：以为 `icm_encode_step` 每次改所有层。** 它一次只条件优化一层 m，固定其他层；外层循环在层间轮转 `n_iters = icm_iters` 次。「每次只改一层码字」正是它能用查表快速求最优的原因。

**误解三：以为扰动后的解一定被保留。** 不。只有 `icm_objs[i] < best_objs[i]` 才更新最优，否则回退到 `best_codes`。搜索保证不会越改越差，但不保证每轮都有改进。

**误解四：以为 `nperts` 能超过 M。** `train` 开头就 `nperts = std::min(nperts, M)`，层数少于 4 时实际扰动数被夹到 M。构造时给它更大值不会生效。

**误解五：以为各层位宽可以不同。** LSQ 断言 `K == 1 << nbits[0]`，各层共享同一个 K。要逐层不同位宽得用 RQ，不是 LSQ。

**误解六：以为 `verbose` 只影响打印。** 它还触发 `evaluate` 在每个阶段多算一遍目标值（更新码本后、扰动后、重编码后），开着会显著拖慢训练。诊断完应关掉。

**误解七：以为 LSQ 能直接用 RQ 的 `Train_top_beam` 只训束首。** 那是 RQ 的参数，不属于 LSQ；LSQ 的训练温度由 `p` 与 `train_iters` 决定，没有「只看束首」这个开关。

**误解八：以为编码与训练用同一套局部搜索轮数。** 不。训练用 `train_ils_iters`（默认 8），编码用 `encode_ils_iters`（默认 16）。两个参数语义不同，别混。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/impl/LocalSearchQuantizer.h` | `LocalSearchQuantizer` | 子类声明与全部可调参数 |
| `faiss/impl/LocalSearchQuantizer.cpp` | `train` | 反解码本、扰动码本、重编码的交替循环 |
| `faiss/impl/LocalSearchQuantizer.cpp` | `update_codebooks` | 正规方程反解码本，带 `lambd` 正则 |
| `faiss/impl/LocalSearchQuantizer.cpp` | `perturb_codebooks` | 模拟退火式码本扰动（SR-D） |
| `faiss/impl/LocalSearchQuantizer.cpp` | `icm_encode_impl` | 局部搜索主循环：扰动、收敛、比较、回退 |
| `faiss/impl/LocalSearchQuantizer.cpp` | `icm_encode_step` | 单层选码的最小化内循环 |
| `faiss/impl/LocalSearchQuantizer.cpp` | `compute_binary_terms` | 预计算层间叉积表 `[M,M,K,K]` |
| `faiss/impl/LocalSearchQuantizer.h` | `IcmEncoder` | 可替换的编码器抽象 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`LocalSearchQuantizer` 的定义与实现出处。
- [LSQ++: Lower running time and higher recall in multi-codebook quantization](https://arxiv.org/abs/1802.00101)：局部搜索量化的加速方法与召回实验。
- [Revisiting Additive Quantization 论文](https://arxiv.org/abs/1608.04214)：ICM 与加性量化框架的理论背景。

## 与主核 / AI 的关系

主核的向量索引追求确定性写入与可复现查询，局部搜索量化则用随机扰动与迭代优化换压缩质量——两者在「用多少随机性换多少精度」上形成对照。五条工程启示：

1. **局部搜索要有明确的回退基线。** `best_codes`/`best_objs` 让每轮试探都从历史最优出发，保证不解退。给 agent 设计迭代优化时，要显式维护「已确认的最优」与「正在试探的解」两份状态，不能只改一份。
2. **预计算能把昂贵步骤搬到循环外。** `unaries` 与 `binaries` 在一轮 ILS 内不变，`set_binary_term` 算一次。识别循环里的不变量并提前算好，是让内层循环跑得快的关键。
3. **随机性要可控可复现。** `random_seed`、`nperts`、温度衰减 `p` 让搜索可重现。给 agent 写带随机性的算法时，种子与扰动预算要暴露成参数，否则结果无法复现与调参。
4. **正则项是数值稳定的一部分。** `lambd` 让 `B'B` 可逆，双精度路径减少求逆误差。给 agent 写数值算法时，不能把「矩阵可能奇异」当成边缘情况，要在公式里就处理。
5. **训练预算与推理预算该分开。** `train_ils_iters` 与 `encode_ils_iters` 分离，反映两个阶段的不同成本结构。给 agent 设计训练/推理两段式系统时，别用一个参数覆盖两处——它们优化的目标不同。
