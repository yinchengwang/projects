---
project: faiss
feature: polysemous-training
title: PolysemousTraining 多义性训练：码本重排、汉明阈值过滤与召回上限
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/PolysemousTraining.h
    symbols: [PolysemousTraining, SimulatedAnnealingParameters, SimulatedAnnealingOptimizer, PermutationObjective, ReproduceDistancesObjective, Optimization_type_t]
  - path: faiss/impl/PolysemousTraining.cpp
    symbols: [optimize_pq_for_hamming, optimize_reproduce_distances, optimize_ranking, optimize, run_optimization, memory_usage_per_thread]
  - path: faiss/IndexPQ.h
    symbols: [IndexPQ, do_polysemous_training, polysemous_ht, polysemous_training, SearchParametersPQ, ST_polysemous]
  - path: faiss/IndexPQ.cpp
    symbols: [train, search, search_core_polysemous, indexPQ_stats, compute_code_from_distance_table]
  - path: faiss/impl/binary_hamming/IndexPQ_impl.h
    symbols: [polysemous_inner_loop, HammingComputer, hamming]
---

# PolysemousTraining 多义性训练：码本重排、汉明阈值过滤与召回上限

## 先讲个场景

PQ 把向量压成 M 个字节，查询时用 ADC 查表算近似距离，每个候选要做 M 次查表加法。全库一亿条向量，每次查询就是一亿次 M 项累加——即便 SIMD 化也很贵。你希望先用一个极便宜的判据把明显不可能的候选筛掉，只对留下来的少数候选做完整的 ADC。汉明距离正好便宜：码是每个子量化器的 8 位编号拼成的字节串，两条码的汉明距离就是逐字节异或后数 1 的个数，一条 SIMD 指令能比好几个字节。

但有个前提：PQ 训练出来的码本是按 k-means 顺序编号的，相邻编号的中心未必在空间里相近。于是「码的汉明距离小」与「向量真实距离小」之间没有对应关系——用汉明阈值筛，会把真邻居一起筛掉。多义性训练解决的就是这件事：它不改码本向量本身，只重排每个子码本里中心的**编号顺序**，让编号的二进制差异尽量反映真实距离差异。查询时再设一个汉明阈值 `polysemous_ht`，只让 `hd < ht` 的候选进入 ADC 精算。

这一页讲清四件事：码碰撞与真邻居为什么需要重排、模拟退火怎么找到那个排列、汉明阈值在搜索里怎么把候选分成两路、以及阈值调大调小各自付出什么代价。

<figure class="wiki-viz" data-viz="faiss-poly-collision-grid" data-kind="matrix-grid" data-title="码字碰撞与真邻居的多义性对照：编号相近不等于空间相近"></figure>

## 一句话职责

`PolysemousTraining` 不训练新的码本向量，而是用模拟退火重排 `ProductQuantizer` 每个子码本的中心编号，使汉明距离成为 SDC 距离的良好近似；`IndexPQ` 训练时先按常规 PQ 训练、再用它重排编号，搜索时在 `ST_polysemous` 模式下用 `polysemous_ht` 先做汉明过滤、对通过的候选再算 PQ 距离并维护 TopK。

## 机制是什么

### 多义性的含义：一个码对应多个真实邻居

PQ 编码把 d 维向量压成 M 字节，每段 8 位指向本段码本的一个中心。码相同意味着每一段都落到同一个中心——但同一段中心覆盖范围不小，两个真实距离很远的向量完全可能被编成同一个码，这叫码碰撞。反过来，两个真实很近的向量如果某一段跨了中心边界，码的汉明距离会突然跳大。所以「码相近」既非真邻居的充分条件，也非必要条件。

多义性训练的目标不是消除碰撞——码长固定时碰撞不可避免——而是让碰撞**结构化**：编号接近的中心在空间里也接近。这样汉明距离就成了真实距离的廉价代理，阈值过滤才不会把真邻居误杀。faiss 的做法是重排编号（`perm`），因为不动中心向量，量化误差完全不变，变的只是「哪个编号指向哪个中心」。

### 默认目标：让汉明距离复刻 L2 距离

`optimization_type` 默认是 `OT_ReproduceDistances_affine`。它先算某一段码本中心两两之间的 L2 距离表 `dis_table`，再把这张表仿射变换成目标汉明距离表 `target_dis`：用均值与标准差把距离标准化，乘 `sqrt(nbits/4)`、加 `nbits/2`，把值域搬到 0..nbits 附近。权重 `weights[i] = exp(-dis_weight_factor * target_dis[i])`，`dis_weight_factor` 默认 `log(2)`——小距离权重大，因为近邻排序更重要。代价函数是 `Σ w · (target − actual)²`，`actual` 是排列后编号的汉明距离。

另一条路 `OT_Ranking_weighted_diff` 不拟合绝对距离，而是拟合排序：把训练样本切成查询集与库集，算真实距离矩阵，用 `RankingScore2` 按「真邻居在汉明排序里排第几」加权计代价。`OT_None` 什么都不做。三条路都在 `optimize_pq_for_hamming` 里分派，末尾统一 `pq.compute_sdc_table()` 重算码间距离表。

### 模拟退火：交换两个编号，差一点也接受

`SimulatedAnnealingOptimizer::optimize` 从一个恒等排列开始，每轮随机挑两个位置 `iw`、`jw` 交换。`delta_cost = obj->cost_update(perm, iw, jw)` 用增量公式在 O(n) 时间内算出代价变化，不必重算 O(n²) 的全表。接受判据是 `delta_cost < 0 || rand_float() < temperature`——变好必接受，变差按温度概率接受，这正是模拟退火跳出局部最优的方式。温度初值 0.7，每轮乘 `temperature_decay = 0.9^(1/500)`，一共 `n_iter = 500000` 轮；`n_redo = 2` 表示跑两遍取代价更低的那份排列。

`only_bit_flips` 为 true 时交换被限制在「差一个比特」的位置对（`jw = iw ^ (1 << rand_int(log2n))`），让排列更贴近二进制位翻转结构。`init_random` 决定是否用随机排列起步。代价更新快是这套算法能跑 50 万轮的关键——`cost_update` 只重算受影响的行与列。

### 阈值不是训练出来的，是查询预算

一个必须澄清的点：`polysemous_ht` 不在训练里更新。`IndexPQ` 构造时把它设成 `nbits * M + 1`（比最大可能汉明距离还大 1），等于默认不过滤。训练阶段只做码本编号重排。阈值是搜索期参数，可以通过 `SearchParametersPQ.polysemous_ht` 每次调用单独传，也可以用索引成员默认值。把「多义性训练」理解成「码本与阈值交替更新」是错的——阈值是精度/成本旋钮，不是学习出来的量。

### 搜索时的两道关卡

`IndexPQ::search` 在 `ST_polysemous` 或 `ST_polysemous_generalize` 模式下要求 `metric_type == METRIC_L2`，并转调 `search_core_polysemous`。后者先断言 `pq.nbits == 8`（多义编码固定每子量化器 8 位），阈值为 0 时回落到 `nbits*M+1` 即全通过。接着算 ADC 距离表，并把查询向量按距离表压成查询码 `q_codes`（`compute_code_from_distance_table`，等价于 `pq.compute_codes` 但复用已算好的表）。然后每个查询并行扫全库码：算汉明距离 `hd`，只有 `hd < ht` 才进入 ADC 累加 `dis += dis_table[b_code[m]]`，并用 `maxheap_replace_top` 维护 TopK。`indexPQ_stats.n_hamming_pass` 统计通过过滤的次数——它是调阈值的直接观测指标。

<figure class="wiki-viz" data-viz="faiss-poly-anneal-steps" data-kind="step-machine" data-title="多义性训练推进：常规 PQ 训练、重排编号、比较代价、降温收敛"></figure>

## 数据结构长什么样

### SimulatedAnnealingParameters 的字段

| 字段 | 默认值 | 作用 |
|---|---|---|
| `init_temperature` | 0.7 | 初始接受差解的概率 |
| `temperature_decay` | 0.9^(1/500) | 每轮温度乘数 |
| `n_iter` | 500000 | 退火轮数 |
| `n_redo` | 2 | 独立重复次数，取代价最低者 |
| `seed` | 123 | 随机种子 |
| `only_bit_flips` | false | 是否只交换差一比特的位置 |
| `init_random` | false | 是否随机初始化排列 |

### PolysemousTraining 自己加的字段

`optimization_type` 默认 `OT_ReproduceDistances_affine`；`ntrain_permutation` 默认 0，表示用码本中心本身做排列优化（不额外采样训练点）；`dis_weight_factor` 默认 `log(2)`；`max_memory` 默认 20 GB，超过就拒绝训练或减线程；`log_pattern` 可指定日志文件模板，按子量化器编号写每轮代价。

`memory_usage_per_thread` 按目标函数返回每线程内存：`OT_None` 为 0，`OT_ReproduceDistances_affine` 为 `n*n*sizeof(double)*3`，`OT_Ranking_weighted_diff` 为 `n*n*n*sizeof(float)`。`optimize_reproduce_distances` 开头检查单线程内存不超过 `max_memory`，超了抛异常；总线程内存超了就把线程数降到 `max_memory / mem1` 并打印警告。

### 两个目标函数各自的状态

`ReproduceWithHammingObjective` 持有 `nbits`、`target_dis`、`weights`，`n = 1 << nbits`（对 8 位段就是 256）。构造函数先校验距离表大小是 `n*n`，再 `set_affine_target_dis` 算目标距离与权重。`RankingScore2` 继承 `Score3Computer<float,double>`，持有查询码、库码与真实距离矩阵 `gt_distances`，`n = nc = 1 << nbits`，并预分配 `n_gt` 数组做排序统计。`RankingScore2::rank_weight(r) = 1/(r+1)`——排得越靠前权重越高。

### IndexPQ 侧的参数

`do_polysemous_training` 默认 false；`polysemous_training` 内嵌一个 `PolysemousTraining` 对象；`polysemous_ht` 默认 `nbits*M+1`。`SearchParametersPQ` 也有自己的 `polysemous_ht`，调用时优先用它，否则回落索引成员——参数对象不进索引存储，与 f01 讲的 `SearchParameters` 纪律一致。`index_factory` 解析描述串时，`"PQ16x8np"` 这类带 `np` 的会把 `do_polysemous_training` 置 false，不带则置 true；`IndexIVFPQ` 的工厂串也有对应开关。所以是否启用多义训练是构造期决定、写进索引状态的，不是查询期可以临时打开的能力——查询期只能调阈值与 `search_type`。

### 训练分段的内存账

`ntrain_permutation` 默认为 0，意味着排列优化不额外采样，直接在码本中心的表上做。若设为正数，`IndexPQ::train` 会把训练集切成两段：前 `n - ntrain_perm` 条训 PQ 码本，后 `ntrain_perm` 条训排列。切分上限是 `n/4`，避免排列训练挤占码本训练样本。排列目标的内存按 `memory_usage_per_thread` 算：距离拟合路径每线程 `n²×3×8` 字节（n=256 时约 1.5 MB），排序路径每线程 `n³×4` 字节（n=256 时约 64 MB）——后者必须靠 `ntrain_permutation` 控制采样规模或调小 `max_memory`。`max_memory` 默认 20 GB，单线程超了直接抛异常，总线程超了则减线程数并打印警告。

### 一条码的字节布局

PQ 码是 M 个字节，每字节是某段的中心编号（0..255）。汉明距离按字节逐位异或统计，等价于把整个码当作 `code_size` 字节的位串。`code_size` 必须是 8、16、32 或 8 的倍数——`search_core_polysemous` 的广义汉明分支按这些尺寸分派到 `GenHammingComputer8/16/32` 或 `GenHammingComputerM8`。不满足就累加 `bad_code_size`，最后抛「code size %zd not supported for polysemous」。

### 训练时训练集怎么切

`IndexPQ::train` 若开了多义训练，取 `ntrain_perm = min(polysemous_training.ntrain_permutation, n/4)`：前 `n - ntrain_perm` 条做常规 PQ 训练，末尾 `ntrain_perm` 条留给排列优化。`ntrain_permutation == 0` 时不额外采样，`optimize_ranking` 走 `pq.compute_sdc_table()` 用中心两两距离代替真实样本。这个切分保证训练排列用的数据与训练码本用的数据不重叠。

## 怎么实现的

### 第一步：决定要不要多义训练

`IndexPQ::train` 先看 `do_polysemous_training`。false 时只调 `pq.train(n, x)`，与 f18 讲的普通 PQ 完全一致。true 时进入多义分支：算 `ntrain_perm`、打印一段说明、用 `x` 的前半段做常规 PQ 训练，再用 `x + (n - ntrain_perm)*d` 的后半段调 `polysemous_training.optimize_pq_for_hamming`。收尾统一置 `is_trained = true`。所以多义训练是「常规 PQ 训练 + 编号重排」两步，不是替代 PQ 训练。

### 第二步：选择优化目标

`optimize_pq_for_hamming` 按 `optimization_type` 分派：`OT_None` 什么都不做；`OT_ReproduceDistances_affine` 调 `optimize_reproduce_distances(pq)`；其他值（即 `OT_Ranking_weighted_diff`）调 `optimize_ranking(pq, n, x)`。分派结束后无条件 `pq.compute_sdc_table()`——因为编号变了，预先算好的码间距离表失效，必须重算。这一步容易被忽略：只重排编号不重算 SDC 表，搜索用的距离就对不上了。

### 第三步：逐子量化器算距离表

`optimize_reproduce_distances` 按 `pq.M` 并行，每个线程处理一个子量化器。取该段的 `ksub` 个中心（`pq.get_centroids(m, 0)`），用 `fvec_L2sqr<SL>` 算 `ksub × ksub` 的两两距离，压进 `dis_table`。SIMD 分派走 `with_simd_level`。每个子量化器独立优化——因为 PQ 的码本按段独立，编号重排也按段独立，互不干扰。

### 第四步：构造目标分布与权重

`ReproduceWithHammingObjective` 的构造函数把距离表仿射变换成目标汉明距离：`td = (d - mean)/stddev * sqrt(nbits/4) + nbits/2`。均值与标准差由 `compute_mean_stdev` 算出。这一步的直觉是：L2 距离原本是任意实数，汉明距离必须在 0..nbits 之间，所以要线性映射过去。权重 `dis_weight(td) = exp(-log(2)*td)` 让小距离贡献更大——近似最近邻搜索关心的是近处的排序，远处差一点无所谓。

### 第五步：模拟退火重排编号

对每个子量化器造一个 `SimulatedAnnealingOptimizer`，传入目标函数与参数，调 `run_optimization(perm)`。后者跑 `n_redo` 遍 `optimize`，每遍用恒等排列起步（或 `init_random` 时随机起步），取代价最低的排列。`optimize` 里温度每轮乘衰减系数，随机选 `iw`、`jw` 交换，用 `cost_update` 算增量代价，按判据接受或拒绝，并累计 `n_swap` 与 `n_hot`（被接受的坏交换数）。`log_pattern` 非空时每轮把迭代号、代价、温度、交换数写进日志，方便观察收敛。

### 第六步：按排列重排中心

拿到 `perm` 后，先把原中心拷进 `centroids_copy`，再对每个 i 执行 `memcpy(centroids + perm[i]*dsub, centroids_copy + i*dsub, ...)`。注意语义：`perm[i]` 是原来第 i 个中心的新编号。排列是按子量化器独立做的，每个段的中心都被重新编号。由于只动编号、不动向量，量化误差与重构结果完全不变——变的只是「给定码字解出哪个向量」的映射。

### 第七步：排序目标路径

`optimize_ranking` 走另一套：先 `pq.compute_codes` 把所有训练样本编码，按 `nq = n/4`、`nb = n - nq` 切成查询集与库集，用 `pairwise_L2sqr` 算真实距离矩阵 `gt_distances`；每段造一个 `RankingScore2`，它把「真距离排序」与「汉明距离排序」的秩差按 `1/(rank+1)` 加权。同样用模拟退火求排列，最后按 `perm` 重排中心。这条路径更贴近召回目标，但内存是 `n³` 量级，`ntrain_permutation` 通常要设小。

### 第八步：搜索前的准备

`IndexPQ::search` 在 `ST_polysemous` 分支先断言 `METRIC_L2` 与 `pq.nbits == 8`，再把阈值为 0 的情况回落到 `nbits*M+1`。`search_core_polysemous` 算 ADC 表 `dis_tables`（形状 `n × ksub × M`），再对每个查询用 `compute_code_from_distance_table` 得到查询码——这一步等价于 `pq.compute_codes(x)`，但直接复用已算好的表，省一次距离计算。

### 第九步：汉明过滤与 ADC 精算

`polysemous_inner_loop` 是核心扫描。它造一个 `HammingComputer hc(q_code, code_size)`，逐条库码算 `hd = hc.hamming(b_code)`。只有 `hd < ht` 才计入 `n_pass_i`，然后按层累加 ADC 距离：`dis += dis_table[b_code[m]]`，`dis_table += ksub`。若 `dis < heap_dis[0]` 就 `maxheap_replace_top` 更新 TopK。扫完整库后 `maxheap_reorder` 把堆整理成有序结果。`ST_polysemous_generalize` 分支换用广义汉明计算机，按 `code_size` 分派到 `GenHammingComputer8/16/32/M8`。

### 第十步：统计与阈值调优

`indexPQ_stats` 累加 `nq`、`ncode = n*ntotal`、`n_hamming_pass`。`n_hamming_pass / ncode` 就是过滤通过率——调阈值时盯着这个比值：阈值太小通过率低、召回上限被压住；阈值太大通过率接近 1、退化为纯 ADC 扫描，失去加速意义。阈值的最优值取决于数据分布与码长，没有通用常数，必须实测这条比值与召回的关系。

### 第十一步：与 IVF 残差场景的衔接

`IndexIVFPQ` 也有 `do_polysemous_training` 与 `polysemous_ht`，训练路径与 `IndexPQ` 同构；搜索时 `IVFPQScanner` 在 `polysemous_ht > 0` 时走 `scan_list_polysemous_hc`，在倒排链内做同样的汉明过滤。所以多义性不是独立索引，而是挂在 PQ 编码上的一层过滤——既能用于平铺 PQ，也能用于 IVFPQ 的链内扫描。

### 第十二步：退火构造期的规模断言

`SimulatedAnnealingOptimizer` 的构造函数接 `PermutationObjective*` 与参数，用 `n = obj_in->n` 定排列长度，`rnd = new RandomGenerator(p.seed)`，并断言 `n < 100000 && n >= 0`。这个断言把排列规模卡在十万以内——因为目标表是 n² 量级，n=10 万时单表就是 10^10 个元素，不可能装进内存。构造期就拒绝，而不是等 `optimize` 分配到一半才崩，这与 f21 里 `set_derived_values` 提前挡溢出的纪律一致。析构时 `delete rnd`，随机数发生器随优化器一起释放。

### 第十三步：log2n 与 only_bit_flips 的位运算

`optimize` 开头算 `log2n`：用 `while (!(n <= (1 << log2n))) log2n++` 得到覆盖 n 的最小位数。只有 `only_bit_flips` 为真时才用到它——此时 `jw = iw ^ (1 << rnd->rand_int(log2n))`，保证 jw 与 iw 恰好差一个二进制位。默认 false 时走普通交换：先 `jw = rnd->rand_int(n-1)`，若 `jw == iw` 就 `jw++`，保证是不同位置。位翻转模式让排列更接近「翻转中心编号的某一位」这个多义编码的自然操作，代价是可选交换对从 n² 降到 n·log2n，探索面变窄。

### 第十四步：接受判据与两个计数器

每轮算完 `delta_cost` 后，`if (delta_cost < 0 || rnd->rand_float() < temperature)` 才 `std::swap(perm[iw], perm[jw])`，同时 `cost += delta_cost`、`n_swap++`；若 `delta_cost >= 0` 还额外 `n_hot++`。所以 `n_hot` 统计的是「被接受的坏交换」——高温时它很高，降温后趋近 0，是观察退火是否收敛的好指标。`verbose > 1` 时每轮打印 `it, cost, temperature, n_swap, n_hot`，`logfile` 非空时同样五个字段写文件。这套统计让「退火到底在做什么」可观测，而不是一个黑盒。

### 第十五步：n_redo 多起点取最优

`run_optimization` 不只跑一遍：`for (int it = 0; it < n_redo; it++)`，每遍重新造恒等排列（`init_random` 时随机打乱），调 `optimize`，若 `cost < min_cost` 就 `memcpy(best_perm, perm.data(), ...)`。默认 `n_redo = 2` 跑两遍取更优者。`verbose > 1` 时还会对每遍打印 `cost` 与是否 `keep`。这是对抗随机算法不稳定性的常规手段——单次退火可能卡在坏局部最优，多起点取最小显著降低风险，代价是训练时间翻倍。

### 第十六步：距离仿射变换为什么选这个系数

`set_affine_target_dis` 先把 dis_table 的 n² 个值累加求 `sum`、`sum2`，`mean = sum/n²`、`stddev = sqrt(sum2/n² − mean²)`。每个距离映射成 `td = (d − mean)/stddev × sqrt(nbits/4) + nbits/2`。nbits=8 时 `sqrt(2)≈1.41`、`nbits/2 = 4`，td 大致落在 0..8——正好是 8 位编号的汉明距离范围。权重 `weights.push_back(dis_weight(td))`，`dis_weight(x) = exp(-dis_weight_factor·x)`；`dis_weight_factor = log(2)` 意味着 `exp(-log(2)·x) = 2^(-x)`（即 `pow(2, -x)`）——汉明距离每加 1，权重减半。这个指数衰减让目标函数高度聚焦近邻，与「近似最近邻只在乎近处排序」的目标一致。

### 第十七步：代价更新的 O(n) 与 SIMD 分派

`compute_cost` 与 `cost_update` 都通过 `with_selected_simd_levels<polysemous_training::SIMD_LEVELS>` 分派到各 SIMD 级别：标量特化 `hamming_compute_cost<SIMDLevel::NONE>`、`hamming_cost_update<SIMDLevel::NONE>` 在 cpp 里，AVX-512 特化在 `polysemous_training/avx512.cpp`。`cost_update` 对交换 iw、jw 只重算受影响的 O(n) 项（头文件注释明说 "computed in O(n) instead of O(n²)"），这是 50 万轮能跑完的关键——否则每轮 O(n²)=65536 次、50 万轮就是 327 亿次。代价更新与代价计算两套 kernel 必须算同一个目标函数，否则增量会与全量对不上——这是改这类优化器时最容易踩的坑。

### 第十八步：搜索侧的错误累加与后置拒绝

`search_core_polysemous` 里 `bad_code_size` 在 OpenMP 并行循环里以 `reduction(+ : n_pass, bad_code_size)` 累加。广义汉明分支按 code_size 分派 `DISPATCH(8/16/32)`，其余若 `code_size % 8 == 0` 用 `GenHammingComputerM8_tpl`，否则 `bad_code_size++`。循环结束后若它非零，抛 `FAISS_THROW_FMT("code size %zd not supported for polysemous", pq.code_size)`。把错误检查挪到并行区外、用 reduction 累加错误数，避免了在并行区里抛异常——这是 OpenMP 代码里的标准做法，也解释了为什么错误要在扫完之后才报。

### 第十九步：从训练到查询的完整闭环

把前面串起来：`IndexPQ::train` 决定要不要多义训练 → 常规 PQ 训练得到码本 → `optimize_pq_for_hamming` 按目标分派 → 每个子量化器算距离表、构造目标 → 模拟退火求 `perm` → 按 `perm` 重排中心 → `pq.compute_sdc_table()` 重算码间距离。查询侧：`IndexPQ::search` 看到 `ST_polysemous` → 断言 L2 与 8 位 → 算 ADC 表与查询码 → `polysemous_inner_loop` 逐码算 hamming → `hd < ht` 者进 ADC 并维护 TopK → 统计 `n_hamming_pass`。训练改的是「编号到向量的映射」，查询用的是「编号的位差异」——两者通过重排后的编号对齐，这就是多义性从训练传到搜索的唯一通道。

### 第二十步：广义汉明的分派细节

`ST_polysemous` 用标准 `HammingComputer`，对 `code_size` 字节码逐字节异或计数；`ST_polysemous_generalize` 换用 `GenHammingComputer` 系列，按 `pq.code_size` 做 `DISPATCH(8)`、`DISPATCH(16)`、`DISPATCH(32)` 三个固定尺寸特化，其余 `code_size % 8 == 0` 的落 `GenHammingComputerM8_tpl`，都不满足就累加 `bad_code_size`。两条路径都在 `with_simd_level` 下选具体 SIMD 实现。广义汉明放松了「每字节恰好 8 位编号」的假设，让位差异不必对应字节边界——但当 nbits 固定 8 时，标准汉明已经够用，广义分支更多是给变体留的扩展点。读搜索代码时要先确认 `search_type` 走的是哪一支，否则会误以为分派表里的尺寸都能命中。

### 第二十一步：查询码为什么用 compute_code_from_distance_table

`search_core_polysemous` 里有一段 `if (false) { pq.compute_codes(x, q_codes, n); } else { ... compute_code_from_distance_table(dis_tables + qi*M*ksub, q_codes + qi*code_size); }`。那个恒假的分支是历史遗留——现在一律走 else。后者直接复用已经算好的 ADC 距离表：对每个子量化器，在 `dis_table` 里找距离最小的那个中心编号，拼成查询码。它与 `pq.compute_codes(x)` 的结果等价（都选每段最近中心），但省掉了重新算一遍查询到中心的距离——那张表本来就要为 ADC 精算而算，这里顺手复用。这是「一次计算、多处复用」的优化，也提醒我们：查询码不是拿原始向量和码本重新比出来的，而是查表查出来的。

### 第二十二步：polysemous_ht 的回退值为什么是 nbits*M+1

`IndexPQ` 构造时把 `polysemous_ht` 设成 `nbits*M + 1`，`search_core_polysemous` 里 `param_polysemous_ht == 0` 也回落到同一个值。为什么是 `+1` 而不是 `nbits*M`？因为判据是 `hd < ht`（严格小于），`nbits*M` 是 M 字节码的最大汉明距离，若 `ht = nbits*M`，最远那种码的 hd = nbits*M < ht 不成立——会被漏掉。加 1 后 `ht = nbits*M+1`，最大 hd = nbits*M < ht 成立，全通过。这个 `+1` 是「默认不开启过滤」的精确表达：阈值设成比理论最大距离还大 1，等于让所有候选都进 ADC。要加速就必须手动把它调到最大值以下。

### 第二十三步：多义编码与 ADC 的距离一致性

一个容易忽略的正确性问题：`hd < ht` 筛出来的候选，最终排序用的仍是 ADC 距离 `dis += dis_table[b_code[m]]`，而不是汉明距离。汉明只做「要不要算 ADC」的门票，不参与最终排序。所以即便重排不完美、某些真邻居的 hd 偏大，只要它没被筛掉，它的排序仍由精确的 ADC 距离决定——多义性影响的是「召回上限」（谁有机会进候选集），不影响「排序质量」（进了候选集之后谁排前面）。这正是它能作为加速手段的理由：用近似判据缩小候选，用精确判据定序。阈值调小的代价是召回上限下降（真邻居被筛掉），不是排序错乱——排障时要把这两类错误分开看。

### 第二十四步：与 f01 三步契约的呼应

回看 f01 讲的 train/add/search 三步：多义训练把「train」这一步拆成了「常规 PQ 训练 + 编号重排」两个子阶段，但都收在 `IndexPQ::train` 一次调用里，收尾置 `is_trained = true`——调用方看不到中间态，三步契约不变。搜索侧的 `search_type` 与 `polysemous_ht` 挂在 `SearchParametersPQ` 上，复用 f01 讲的「参数对象不进索引、调用方持有生命周期」纪律。`is_trained` 在这里同样只表示「码本（含重排后的编号）就绪」，不校验阈值是否合理——阈值设成 0 会让索引宣称已训练却退化为全扫描。这再次说明 `is_trained` 是「码本在位」的布尔摘要，不是「配置最优」的保证。

<figure class="wiki-viz" data-viz="faiss-poly-search-fork" data-kind="flow-chart" data-title="搜索后按汉明阈值决定是否进入 ADC 精算的分叉"></figure>

## 一次操作里数据怎么变

拿 `d = 128`、`M = 8`、`nbits = 8`、`code_size = 8`、训练集 4000 条、`ntrain_permutation = 1000`、`polysemous_ht = 24`、一条查询走完整流程。

| 步 | 动作 | 码字 | 关键状态 |
|---|---|---|---|
| 0 | 构造 `IndexPQ` | — | `do_polysemous_training=true`，`polysemous_ht=65` |
| 1 | `pq.train(3000, x)` | 8 字节 | 码本中心按 k-means 顺序编号 |
| 2 | `optimize_pq_for_hamming(1000)` | 不变 | 每段中心编号被重排，SDC 表重算 |
| 3 | 搜索传 `polysemous_ht=24` | — | 阈值从搜索参数取，覆盖成员默认 65 |
| 4 | 算查询码与 ADC 表 | 8 字节 | 查询码按重排后的编号生成 |
| 5 | 扫库码，`hd < 24` 才精算 | 8 字节 | `n_hamming_pass` 累加通过数 |
| 6 | TopK 输出 | — | 通过者按 ADC 距离排序 |

第 0 步默认阈值是 `nbits*M+1 = 65`，比最大汉明距离 64 还大 1，所以不传参时全通过。第 2 步只改编号不改中心向量——这是整个机制最关键的不变式。第 5 步的阈值 24 意味着「最多 24 位不同」的候选才进入精算；真邻居若因编号重排不理想而差异超过 24 位，就会被漏掉——这是召回上限的来源。

### 阈值变化的两条曲线

把阈值从 8 加到 64：通过率从很低升到接近 1，召回上限单调升，但 ADC 精算次数也单调升。阈值 64 时等价于关闭过滤（码最多 64 位不同，`hd < 65` 全通过），速度回到纯 ADC 扫描。阈值太小则相反：过滤很快，但真邻居被误筛，召回塌掉。最优阈值在两者之间，且随数据分布变化。

### 重排前后的对照

重排前，编号相邻的中心在空间中可能很远，`hd` 小不意味着距离近——阈值过滤会误杀真邻居。重排后，编号按空间距离排布，`hd` 成为距离的代理，同一个阈值能保住更多真邻居。量化误差不变，重构质量不变，只有「哪些候选能通过过滤」变了。这正是多义性训练的价值：免费改善过滤效果，代价是训练期的退火时间。

### 通过率是可观测的调参信号

`indexPQ_stats.n_hamming_pass` 除以 `ncode` 得到通过率。若通过率接近 1，说明阈值太宽、过滤没起作用；若极低且召回掉，说明太窄。把它与离线算的 recall 曲线一起看，就能选出「召回够用且通过率最低」的阈值。这是这套机制唯一的运行期反馈——阈值没有自动学习，只能人调。

## 关键取舍

### 取舍一：重排编号换过滤有效性，付出退火训练时间

`n_iter = 500000`、`n_redo = 2`、按子量化器并行，训练开销远超普通 PQ。换来的是「不改量化误差却让汉明成为距离代理」。数据量大、码长长时值得；小数据集上退火时间可能超过节省的查询时间。

### 取舍二：阈值决定召回上限与成本

阈值越大，通过率越高、召回上限越高，但 ADC 次数越多。`polysemous_ht = 0` 的回退值 `nbits*M+1` 是「全通过」——所以默认值本质是关闭过滤，要获得加速必须显式调小。

### 取舍三：拟合距离 vs 拟合排序

`OT_ReproduceDistances_affine` 用 `n²` 的距离表与指数权重，内存 `n²`、速度快；`OT_Ranking_weighted_diff` 拟合秩差，更贴召回但内存 `n³`。默认选前者是折中——多数场景下距离拟合已足够让汉明-ordering 合理。

### 取舍四：只支持 METRIC_L2 与 8 位子量化器

`ST_polysemous` 要求 `metric_type == METRIC_L2`，`search_core_polysemous` 断言 `pq.nbits == 8`。内积场景不能直接套；子量化器位宽也不是 8 的码用不了。这是实现约束，不是理论限制——但写调用方时必须在构造期就满足。

## 边界与常见误解

**误解一：以为多义训练会改动码本向量。** 不。它只重排每个子码本里中心编号的 `perm`，向量本身不动。量化误差与重构结果与重排前完全一致。

**误解二：以为 `polysemous_ht` 是训练出来的。** 不。它默认 `nbits*M+1`（全通过），是搜索期预算旋钮，可由 `SearchParametersPQ` 每次覆盖。训练里没有「更新阈值」这一步。

**误解三：以为阈值筛完还要用原始向量重排。** 不。`polysemous_inner_loop` 对通过 `hd < ht` 的候选直接累加 ADC 距离并维护 TopK——是「汉明粗筛 + ADC 精算」，不是「取 TopK 再用精确距离重排」。精确原始向量不存在于索引里。

**误解四：以为阈值越大越好。** 阈值接近 `nbits*M` 时通过率接近 1，过滤退化、失去加速意义。它要调到「召回够用且通过率最低」的位置。

**误解五：以为内积索引能用多义搜索。** `ST_polysemous` 要求 `METRIC_L2`，别的内积度量会抛错。要用得先确认度量类型。

**误解六：以为任意 nbits 都行。** `search_core_polysemous` 断言 `pq.nbits == 8`；广义分支还要求 `code_size` 是 8/16/32 或 8 的倍数。构造时就得按 8 位约定配。

**误解七：以为 `OT_None` 会训练出多义性。** `OT_None` 下 `optimize_pq_for_hamming` 只重算 SDC 表，不改编号。此时汉明与距离无对应关系，阈值过滤会误杀真邻居。

**误解八：以为重排后不用重算 SDC 表。** 必须重算。`optimize_pq_for_hamming` 末尾无条件 `pq.compute_sdc_table()`——编号变了，码间距离表就失效了。

**误解九：以为 `ntrain_permutation = 0` 表示不做排列训练。** 它的意思是「不额外采样训练点」，此时 `optimize_ranking` 用 `pq.compute_sdc_table()` 的中心两两距离当真实距离。`IndexPQ::train` 里 `ntrain_perm = min(ntrain_permutation, n/4)`，为 0 时全部训练点都用于常规 PQ 训练，排列优化走中心表路径——多义重排本身仍然发生。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/impl/PolysemousTraining.h` | `PolysemousTraining` | 目标类型、内存上限、训练参数 |
| `faiss/impl/PolysemousTraining.h` | `SimulatedAnnealingParameters` | 退火温度、轮数、种子 |
| `faiss/impl/PolysemousTraining.cpp` | `optimize_pq_for_hamming` | 目标分派与 SDC 表重算 |
| `faiss/impl/PolysemousTraining.cpp` | `optimize_reproduce_distances` | 距离拟合路径：算表、退火、重排 |
| `faiss/impl/PolysemousTraining.cpp` | `optimize` | 模拟退火主循环与接受判据 |
| `faiss/impl/PolysemousTraining.h` | `ReproduceDistancesObjective` | 加权二次代价函数 |
| `faiss/IndexPQ.cpp` | `train` | 常规训练与多义重排的两段式 |
| `faiss/impl/binary_hamming/IndexPQ_impl.h` | `polysemous_inner_loop` | 汉明过滤 + ADC 精算 + TopK |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`PolysemousTraining` 与 `IndexPQ` 多义搜索的定义与实现出处。
- [Polysemous Codes 论文](https://arxiv.org/abs/1607.03116)：用汉明距离近似 PQ 距离、多义编码的理论与实验。
- [LSQ++/Additive Quantization 相关讨论](https://github.com/facebookresearch/faiss/wiki)：PQ 压缩与召回权衡的工程背景。

## 与主核 / AI 的关系

主核的向量检索走精确距离与可复现排序，多义性搜索则用「廉价代理 + 阈值过滤」换速度——两者在「近似到什么程度才够」上形成对照。五条工程启示：

1. **代理指标必须校准。** 汉明距离要先靠编号重排才能代理 L2 距离。给 agent 设计任何「先便宜筛、再精算」的两级系统时，都要验证第一级指标与第二级目标的相关性，否则过滤会误杀真结果。
2. **改表示不改数据是好策略。** 重排编号不动向量，量化误差零变化却改善了过滤。给 agent 优化系统时，优先找「只改索引/编号/顺序就能提升」的旋钮，比改底层数据风险小得多。
3. **阈值是预算不是学习目标。** `polysemous_ht` 训练里不更新，靠运行期通过率与召回调。给 agent 暴露阈值参数时，要说清它是成本/召回旋钮，别让它误以为训练会自动学出来。
4. **近似要有可观测反馈。** `n_hamming_pass` 让阈值效果可量化。给 agent 写近似算法时，要把「近似筛掉了多少」做成统计指标，否则调参只能靠猜。
5. **约束要在构造期拒绝。** 非 L2 度量、非 8 位 nbits 都在搜索入口抛错。给 agent 写库时，把不支持的配置前置拒绝，比跑到一半得到错误结果更安全。
