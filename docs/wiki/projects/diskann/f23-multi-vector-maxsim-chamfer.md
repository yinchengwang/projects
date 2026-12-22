---
project: diskann
feature: multi-vector-maxsim-chamfer
title: 多向量 MaxSim 与 Chamfer 距离：每个查询分量只取文档中最好的匹配，再跨分量求和
page_type: feature
schema_version: 2
refs:
  - path: diskann-quantization/src/multi_vector/distance/max_sim.rs
    symbols: [MaxSim, Chamfer, MaxSimError, new, size, get, set, scores_mut]
  - path: diskann-quantization/src/multi_vector/distance/mod.rs
    symbols: [MaxSim, Chamfer, MaxSimIsa, QueryMatRef, build_max_sim, MaxSimKernel]
  - path: diskann-quantization/src/multi_vector/distance/fallback.rs
    symbols: [FallbackKernel, max_sim_kernel, max_sim_kernel_i8, dot_i32, QueryMatRef, evaluate]
  - path: diskann-quantization/src/multi_vector/distance/factory.rs
    symbols: [build_max_sim, MaxSimElement, MaxSimKernel, ReferenceKernel, BuildMaxSimError, MAX_I8_DIM, Prepared, compute_max_sim]
  - path: diskann-quantization/src/matrix_kernels/maxsim/mod.rs
    symbols: [packed_f32_x_unpacked_f16, packed_f32_x_unpacked_f32, packed_i8_x_unpacked_i8, packed_minmax_x_unpacked_minmax]
  - path: diskann-quantization/src/minmax/multi/max_sim.rs
    symbols: [MinMaxKernel, max_sim_kernel, MinMaxIP]
  - path: diskann-quantization/src/multi_vector/matrix.rs
    symbols: [Standard, MatRef, Mat, new, num_vectors, vector_dim, rows]
---

# 多向量 MaxSim 与 Chamfer 距离：每个查询分量只取文档中最好的匹配，再跨分量求和

## 先讲个场景

把一个文档切成若干小段分别嵌入，每条向量只覆盖文档的一小块——ColBERT 式后期交互检索就采用这种形态。一条 40 片的文档存成 40 行 × d 维的矩阵，一条 32 个词的查询存成 32 行 × d 维的矩阵。问题来了：两份矩阵的行数不相等，怎么给这条文档打一个可比较的分数？

最朴素的两种做法都不合适。一是把两份矩阵各自对所有行求平均，塌缩成一条文档级向量——那样就丢掉了细粒度匹配，查询里每个词和文档里最好那一片的逐点对应全被抹平。二是把两侧拍平成一条 1280 维的大向量算一个内积——拍平后第 i 个查询分量只会和文档同一位置的分量相乘，位置错开一点点分数就大幅变化。而多向量检索要的恰恰是「任意位置都能对齐」：查询第 2 个词应该能和文档第 17 片对上号。

MaxSim 的答案是把比较拆成两层。内层是**两两内积的矩阵** `S[i, j] = q_i · d_j`（32 × 40 个数），外层对每一行查询**只保留最大的那个**（该查询词在文档里最好的一个匹配），于是留下 32 个分数，每个对应一个查询分量。这 32 个数就是 `MaxSim` 的输出。把它们加起来得到**单个标量** `Chamfer` 距离。注意这里的命名：仓库的 `Chamfer` 是**不对称**的，只沿查询方向取最大再求和；如果把两侧互换，文档多出来的那 8 片没有发言权。这一页把这两个类型、它们的负号约定、两套实现路径（浮点标准表示与整数/量化表示）、以及工厂如何为每条查询一次性预处理都讲清楚。

<figure class="wiki-viz" data-viz="diskann-maxsim-similarity-grid" data-kind="matrix-grid" data-title="查询分量与文档分量两两内积的矩阵：每行取一个最大再纵向求和"></figure>

## 一句话职责

`MaxSim::evaluate` 沿查询矩阵的每一行求它与文档矩阵所有行的内积，取最小否定值（等价于原始内积的最大值）写入一个长度为「查询向量条数」的缓冲区；`Chamfer::evaluate` 走同一个核但不落盘中间结果，只把这 `n_q` 个值累加成一个 `f32` 距离。两者都要求两侧的**单向量维度**相同，但**向量条数**各自独立：查询 3 条、文档 100 条是合法输入。`build_max_sim` 把查询矩阵提前打包、选定指令集，产出一个 `MaxSimKernel` 对象，此后对同一查询反复评估不同文档。

## 机制是什么

### 方向很关键：只沿查询取最大

先看契约文档：`scores[i] = min_j -IP(q_i, d_j)`，`Chamfer(Q, D) = Σ_i min_j -IP(q_i, d_j)`。因为内积越大越相似、距离越小越近，`min of negated IP` 就是「最大的内积再取负」。当所有内积为 0 时分数是 0；内积为正时分数为负——这与 DiskANN 里欧氏距离非负不同，它是「相似度的否定」，排序是升序（小的在前）。

这个方向不对称是有意的。回退核 `FallbackKernel::max_sim_kernel` 的注释写着「for each `query` vector … to any document vector」：外层循环是 `query.rows()`，内层是 `doc.rows()`。所以文档多出来的向量不会让分数变差，也不会被惩罚——只是没被任何查询分量选中。反过来把长文档当查询、短查询当文档，分数一般会变。类型系统在这里帮了忙：`QueryMatRef` 是 `MatRef` 的新类型包装，只接受 `Into`，目的就是编译期区分「查询矩阵」与「文档矩阵」，防止有人把两个参数写反。

### 空集与边界值的约定

- **文档 0 条向量**：每个查询分量的候选集合为空，取最小值的初始值 `f32::MAX` 原样留下，Chamfer 求和得正无穷。`FallbackKernel` 注释明说 `If there are no vectors in the doc, the score is f32::MAX`；`factory.rs` 在零维度与「文档视图不合法」两条分支里都执行 `scores.fill(f32::MAX)`。测试 `chamfer_with_zero_queries_returns_zero` 也验证了反过来的情形：查询 0 条 → Chamfer 为 0，把文档当查询（2 条）时是正无穷。
- **查询缓冲区长度不符**：`MaxSim::evaluate` 返回 `MaxSimError::InvalidBufferLength(size, n_queries)`，枚举的 Display 文本是 `Invalid buffer length {0} for query size {1}`。注意 `MaxSim::new` 本身不检查长度，只把切片包起来；检查发生在 `evaluate`。
- **单向量维度不符**：返回 `MaxSimError::UnequalDim(doc.vector_dim(), query.vector_dim())`，两侧行数可以不等，但列数必须相等。
- **`get` / `set` 越界**：返回 `IndexOutOfBounds(i, size)`。

### 两套实现：浮点标准表示与分数类型

`MaxSim` 的评估逻辑在 `fallback.rs` 里针对 `Standard<T>` 有一份泛型实现：凡是 `InnerProduct` 能把 `&[T]` 对映射成 `f32` 距离的 `T`（`f32`、`f16` 等）都走它；`i8` 另有一条 `max_sim_kernel_i8`，用 `dot_i32` 精确累加 `i32`（源码注释给出上限：维度不超过 131071 时内积精确落在 `i32` 里）。`MaxSimElement` 关联类型 `Score` 把这条差异写进类型：`f32` 与 `f16` 的 `Score = f32`，`i8` 的 `Score = i32`，各自的 `NO_MATCH` 是 `f32::MAX` 或 `i32::MAX`。

`MaxSimKernel<T>` 是对象安全接口，`compute_max_sim(doc, scores)` 返回 `Result<(), MaxSimError>`。`build_max_sim::<T, _>(isa, query, erase)` 是创建入口，第三个参数是 `Erase<T>`：`BoxErase` 把它擦成 `Box<dyn MaxSimKernel<T>>`，也可以传一个闭包接收裸对象。`MaxSimElement` 是 sealed trait（`sealed::Sealed`），外部 crate 不能加实现；文档明说 PQ、SQ、亚字节量化被有意排除，因为它们的码字需要码本或缩放因子，裸 `MatRef<Standard<Self>>` 带不动。另一方面，MinMax 量化有自己的工厂 `build_minmax_max_sim` 与实现 `MinMaxMaxSim`，那是另一个入口，不走 `MaxSimElement`。

### 标准表示向量数的自由与维度上限

`Standard<T>` 只存 `nrows, ncols` 加 `PhantomData`，`Standard::new` 用 `Overflow::check::<T>(nrows, ncols)` 检查乘积不溢出且字节数不超过 `isize::MAX`。`MatRef` 是带生命周期的借用视图，`num_vectors()` 与 `vector_dim()` 暴露行列。因为 `MaxSim` 只要求 `query.vector_dim() == doc.vector_dim()`，行数零约束，所以「文档有 40 片、查询有 3 个词」这样的矩阵对直接可算。

对 `i8` 还有额外上限：`MAX_I8_DIM = (i32::MAX / (128 * 128)) as usize`，即 131071。`MaxSimElement for i8` 在构建时若 `query.vector_dim() > MAX_I8_DIM` 直接返回 `BuildMaxSimError::DimTooLarge`，而不是让内积静默溢出。理由是每维乘积最大 128 × 128 = 16384，超过这个维度 `i32` 累加器就可能溢出。

<figure class="wiki-viz" data-viz="diskann-maxsim-query-steps" data-kind="step-machine" data-title="逐查询分量取最大再累加的推进"></figure>

## 数据结构长什么样

### 输入：两份 `MatRef<Standard<T>>`

`MatRef<'a, T>`（`matrix.rs`）是行主序矩阵视图：`nrows = 向量条数`，`ncols = 单向量维度`，`rows()` 返回逐行的切片迭代器。`QueryMatRef<'a, T>(pub MatRef<'a, T>)` 在 `fallback.rs` 里只是一个新类型，`Deref` 到内部 `MatRef`，`From<MatRef>` 让它能直接由普通矩阵视图转换。两侧关系只钉在 `ncols` 上。

### 输出一：`MaxSim<'a> { scores: &'a mut [f32] }`

`MaxSim` 本身只借着一个可变分数切片（`pub(crate)` 字段）。`new(scores)` 包装；`size()` 返回槽位数；`get(i)` / `set(i, x)` 带边界检查地读写；`scores_mut()` 交出整段。缓冲区由调用方预分配、长度为查询向量条数，内核逐个写入，调用方事后读结果。这个「借用外部缓冲区」的设计让一次分配可以服务多次评估，也避免了返回 `Vec` 的分配。

### 输出二：`Chamfer` 单元结构

`Chamfer` 没有字段，只作为 `PureDistanceFunction<QueryMatRef<Standard<T>>, MatRef<Standard<T>>, f32>` 的类型标签。它的 `evaluate` 是静态调用，没有内部状态；不需要可被多次写入的缓冲区，所以更轻。

### 错位时会发生什么

拿一个能心算的小例子走一遍：查询有 2 个分量 `q0=(1,0)`、`q1=(0,1)`，文档有 3 片 `d0=(0,1)`、`d1=(1,0)`、`d2=(0,0)`。两两内积矩阵三行两列是：`q0` 对三片得 `0, 1, 0`；`q1` 对三片得 `1, 0, 0`。每行取最大得 `1` 与 `1`，取负后 `scores = [-1, -1]`，Chamfer 为 `-2`。文档第三片 `d2` 内积全为 0，它没有影响任何一行的最优值——这正是 MaxSim 对无关分片不敏感的来源。反过来若把中间的 `d1` 换成 `(−1, 0)`，`q0` 那行得分变成 `0`（与 `d0`、`d2` 并列），Oracle 掉到 0，Chamfer 由 `-2` 变成 `-1`，分数变差；但仍不会把 `q1` 拖累，因为 `q1` 与 `d0` 的匹配独立取最大。矩阵里有 `n_q × n_d` 个内积，最终输出只有 `n_q` 个值：这个从二维到一维的压缩正是「先取最大、再跨行求和」两步的产物。

### 内核内部：打包查询 `BlockTransposed<f32, GROUP>`

走 SIMD 路径时，查询不再是 `Standard` 视图：`BuildAndErase` 用 `pack_mapped`（或直接 `BlockTransposed::<f32, 8>::try_from_matrix_view`）把查询矩阵转成 `BlockTransposed<T, GROUP[, PACK]>`，即每 `GROUP` 行一组的转置排布，内部用 `Pack<NR>` 标记文档分块宽度。`Prepared<A, Q, NR>` 持有 `arch: A`（具体指令集）、`prepared: Q`（打包后的查询）和 `_packing`。每次 `compute_max_sim` 用这个预打包视图和未打包的文档矩阵构造一个 `Driver` 并 `Drive::drive`。文档仍是 `Standard` 行主序，即「打包查询 × 未打包文档」，与 `matrix_kernels/maxsim` 的命名 `packed_f32_x_unpacked_f32` 对应。

### 内核输出：分数缓冲的语义差异

`Prepared::compute_max_sim` 中 `Driver` 先把内积写进 `scores`，驱动结束后统一 `scores.iter_mut().for_each(|s| *s = -*s)` 取负；零维度分支则根据 `doc.num_vectors() == 0` 填 `f32::MAX` 或 0，`b` 视图不合法时一律填 `f32::MAX`。`ReferenceKernel` 则用 `reference_scores` 走 `FallbackKernel::max_sim_kernel` 直接得到否定后的最小值。两条路径最终都把否定值写入分数槽，调用方无须知道背后是 SIMD 还是标量。

<figure class="wiki-viz" data-viz="diskann-maxsim-length-growth" data-kind="curve-plot" data-title="文档条数增长时 MaxSim 与平均相似度的走势"></figure>

## 怎么实现的

### 第一步：用 `build_max_sim` 或直接构造 `MaxSim`

两条使用路径。**直接用类型**：`let mut scores = vec![0.0; nq]; MaxSim::new(&mut scores).evaluate(query, doc)?;`——内核不必预打包，`fallback.rs` 为 `Std<T>` 对实现 `DistanceFunctionMut`，空依赖即可运行，适合测试与正确性基线。源码文档注释也明说 fallback 是「double-loop over the rows」的直接实现。

**用工厂预打包查询**：`let kernel = build_max_sim::<f32, _>(MaxSimIsa::Auto, query, BoxErase)?;`，之后每次 `kernel.compute_max_sim(doc, &mut scores)?`。查询被复制进打包结构（`ReferenceKernel::new` 里 `query.to_owned()`；`Prepared` 由 `BlockTransposed` 复制转置），所以多次评估不同文档只付一次打包成本。基准测试 `diskann-benchmark/src/multi_vector/kernels.rs` 的 `run_standard` 正是这个模式：一次 `build_max_sim`，多次计算。

### 第二步：`MaxSimIsa` 选指令集

`build_max_sim` 把指令集选择丢给 `MaxSimElement::build(isa, query, erase)`：`MaxSimIsa::Auto` 经 `diskann_wide::arch::dispatch1_no_features(BuildAndErase(erase), query)` 在运行时探 CPU；`Scalar` 强制标量；`X86_64_V3`、`X86_64_V4`、`Neon` 在目标架构允许的 `cfg` 下检查指令集是否可用，不可用返回 `NotSupported { isa, reason }`；`Reference` 一律构造 `ReferenceKernel`。`BuildMaxSimError` 把这些失败（`NotSupported`、`DimTooLarge`、`Overflow`）统一成工厂错误类型。选错架构的请求不会退化成标量悄悄跑，而是明确报错，调用方可以换一个 ISA 重试。

### 第三步：`BlockTransposed` 打包查询矩阵

`BlockTransposed<Q, GROUP, PACK>` 把相邻 `GROUP` 条查询向量组织成一个块、块内按维度转置：同一维度上连续 `GROUP` 个查询值排在一起。这样在 `packed_x_unpacked` 驱动里，对文档某一个向量的第 k 个维度的广播乘加可以一次覆盖 `GROUP` 条查询——正是 MaxSim 中「一条文档向量同时与多条查询向量做内积」的天然并行维度。打包时 `try_from_matrix_view` 对奇数余行补零，所以 `GROUP` 不必整除 `n_q`。内存上限仍受 `Overflow` 保护，超限即 `BuildMaxSimError::Overflow`。

### 第四步：驱动内的分块矩阵乘

`diskann-quantization/src/matrix_kernels/maxsim` 下有四个驱动：`packed_f32_x_unpacked_f32`、`packed_f32_x_unpacked_f16`、`packed_i8_x_unpacked_i8`，以及给 MinMax 用的 `packed_minmax_x_unpacked_minmax`。`mod.rs` 文档把形状写成 `C[i] = max_j dot(A[i,:], B[:,j])`，其中 A 为 `M × K`、B 为 `K × N`。实际驱动接收的值更细：A 是已经打包的查询，B 是文档，`Driver::new(arch, a, b, scores, k, mk::Cache::detect())` 还传入被乘维度 `k` 与探测到的缓存参数，以便分块尺寸贴合 L1/L2。`Drive::drive(&mut driver)` 推进整块计算。这些驱动都需 `Drive` trait 约束，`Prepared` 的 impl 只在对应驾驶器存在的类型组合上成立——这就是 `NR`、`GROUP`、`PACK` 这些常量参数出现在类型里的原因。

### 第五步：把内积翻成距离

三个 `Prepared::compute_max_sim` 实现（`f32`、`f16`、`i8`）在驱动返回后都执行 `scores.iter_mut().for_each(|s| *s = -*s)`。驱动的输出按 `matrix_kernels` 的约定是 `max_j dot`（最大相似度），而 `MaxSim` 的公开契约是「否定后的最小距离」，所以工厂层补上取负。`ReferenceKernel` 则不同：`FallbackKernel::max_sim_kernel` 里直接维护 `min_dist = min_dist.min(dist)`，而 `InnerProduct::evaluate` 本身就返回否定内积，所以两条路径结果一致。

### 第六步：`FallbackKernel` 的循环与单调性

`max_sim_kernel` 对每条查询向量初始化 `min_dist = f32::MAX`，遍历全部文档行做 `InnerProduct::evaluate(q_vec, d_vec)` 并取最小，然后 `f(i, min_dist)`。它是严格顺序的，一次评估完全由两侧内容决定，没有随机性，结果与文档行顺序无关（最小值对顺序不敏感）。`i8` 版本用 `dot_i32`：`a.iter().zip(b).map(|(&x, &y)| i32::from(x) * i32::from(y)).sum()` 后取负，再取最小，返回 `i32` 分数，规避了 `f32` 对 24 位尾数的舍入。

### 第七步：`MaxSim` 与 `Chamfer` 如何共用内核

`MaxSim::evaluate` 在长度校验与维度校验之后，用 `FallbackKernel::max_sim_kernel(query, doc, |i, score| unsafe { *self.scores.get_unchecked_mut(i) = score })` 把每行的最小距离写入对应槽位。注释说明了安全性依据：已断言 `size == n_queries`，且回调索引 `i < n_queries`。`Chamfer::evaluate` 则把回调写成 `sum += score`，初始 `sum = 0.0`，最后一次返回。两者用的是同一个回调式内核，只是「谁消费每个查询分量的结果」不同——这解释了为什么 Chamfer 可以通过 `MaxSim` 先存分数再求和来验证：测试 `matches_naive_implementation` 就是这么做的。

### 第八步：`ReferenceKernel` 与量化世界的接口

`ReferenceKernel<T>` 存 `query: Mat<Standard<T>>`（拥有副本）与函数指针 `run: ReferenceFn<T>`；`compute_max_sim` 校验长度与维度后调 `(self.run)(query, doc, scores)`。它存在的意义是给 `MaxSimIsa::Reference` 一个确定性的「正确性基准」，测试里会拿所有可用架构的 SIMD 实现与它为对照。对于量化表示，`minmax/multi/max_sim.rs` 的 `MinMaxKernel::max_sim_kernel` 结构相同：外层查询行、内层文档行，用 `MinMaxIP` 求否定内积再取最小；它不返回 `Result`，而 `MaxSim` 对 `MinMaxMeta` 的实现是另一组 trait impl，分数类型与维度检查方式也不同（长度不符是 `assert!`）。

### 第九步：什么时候选哪条路

- **正确性实验或仅少量评估**：直接 `MaxSim::new`，零准备成本。
- **同一查询对多个文档或多次评估**：`build_max_sim` 一次，之后反复 `compute_max_sim`；选 `MaxSimIsa::Auto` 让运行时挑 AVX2/AVX-512/Neon，或按部署环境固定指令集。
- **需要可移植的确定性结果**：`MaxSimIsa::Reference`，走 `FallbackKernel`，测试对照用。
- **整型量化输入**：`i8` 路径需注意 131071 维上限；MinMax 量化多向量走 `build_minmax_max_sim` 与 `MinMaxMaxSim`，这是另一个工厂与内核族。

## 一次操作里数据怎么变

下面以一次 `let kernel = build_max_sim(...)` 后再评估两条文档 `doc_a`、`doc_b` 的流程，看数据在各结构之间的迁移。

| 时刻 | 调用 | 变化的数据 | 不变 / 关键观察 |
|---|---|---|---|
| 0 | 调用方准备 | `query: MatRef<Standard<f32>>`（`n_q × d`），`doc_a`、`doc_b`（`n_d × d`） | 两侧行数可不同；列数必须相等 |
| 1 | `build_max_sim::<f32, _>(isa, query, BoxErase)` | 工厂把 `query` 映射/复制进 `BlockTransposed`（或 `ReferenceKernel` 存 `Mat<Standard>` 副本） | `query` 本身不被修改；结果的 `nrows() == n_q` |
| 2 | `kernel.compute_max_sim(doc_a, &mut scores)` | 驱动在 `scores` 里写 `max_j dot(q_i, d_j)`，随后逐项取负 | `doc_a` 只读；`scores.len()` 必须等于 `n_q` |
| 3 | 调用方读 `scores` | `scores[i] = min_j -IP(q_i, d_j)` | 每个槽位对应一个查询分量；可传给 `MaxSim::get(i)` 读取 |
| 4 | `kernel.compute_max_sim(doc_b, &mut scores)` | 同一打包查询再次使用，`scores` 被覆盖为 `doc_b` 的分数 | 无需重新打包；两次评估互不污染 |
| 5 | `Chamfer::evaluate(query, doc_a)` | 内部 `sum` 从 0 累加每行的最小值，返回 `f32` | 不写外部缓冲区；结果等于 `scores.iter().sum()`（忽略浮点顺序误差） |

再看两条不同性质的写入。`scores` 是评估的输出缓冲，每次 `compute_max_sim` 会把它覆盖成本次文档的结果；若 `scores.len()` 与查询条数不符，函数在校验处即返回错误，缓冲保持原样不动。而打包后的查询是只读的：`Prepared` 持有它的所有权，驱动通过 `as_view()` 借只读视图给它，文档矩阵则以未打包视图进入驱动并被逐块读取。也就是说一次评估里，真正被改写的数据只有 `scores` 这一段内存以及驱动内部的小块临时变量；输入矩阵、打包结构与指令集选择都不变。这种「输入不可变、输出覆盖写」的形态使得同一个内核可以被多条线程同时查询，只要每条线程用各自的 `scores` 缓冲——`MaxSimKernel` 的 trait 约束里要求 `Send + Sync + Debug`，正是为此。

还有一条容易混淆的流：量化路径不经过 `build_max_sim`。把 `MinMaxMeta<NBITS>` 的行矩阵放进 `MaxSim::new(&mut scores).evaluate(query_mv.into(), doc_mv)`，会匹配到 `minmax/multi/max_sim.rs` 里的 blanket 式 impl：它调用 `MinMaxKernel::max_sim_kernel`，逐对调用 `MinMaxIP::evaluate`，而后者用码与元数据算内积的同时做补偿。对调用方而言缓冲区的语义一样（每查询分量一个否定内积），但实现不读 `Standard` 视图、不经过 `Prepared`，所以也不要指望它接受 `MaxSimIsa` 或 `build_max_sim`——那是独立的内核族与工厂 `build_minmax_max_sim`。

两点值得强调。其一是**打分状态完全在缓冲区里**：`MaxSim` 只借用切片，评估后缓冲区内容是最后一次的结果；要比较两个文档，就保存一次分数或对两份缓冲分别评估，而不能指望 `MaxSim` 记住历史。其二是**预处理的持久性**：打包后的查询属于 `kernel`，`kernel` 生命周期内不变；所以对同一查询的 N 个候选文档，预处理成本摊薄为 1/N。这也是为什么工厂 API 的名字叫 `build_max_sim`——先建好查询侧，再对文档反复计算。

## 关键取舍

**取舍一：每行取最大 vs 全矩阵平均。** MaxSim 每行只让一个文档分量「中选」。均值对失配的文档向量也计分，会稀释最强匹配；取最大后分数只由每个查询分量各自的最佳候选贡献，对其他文档向量不敏感——这是它抗无关分片干扰的根源，代价是放弃了对「整体相似趋势」的利用，单个极端良匹配就能把某行拉满。

**取舍二：不对称 vs 对称。** 仓库的 `Chamfer` 只沿查询求和（`Σ_i min_j`），是对称 Chamfer 的一半；这符合「查询有意图、文档有内容」的检索语义，但若把文档当查询会得到不同分数。仓库没有提供对称版本；选 `QueryMatRef` 作为参数类型正是为了让这种不对称在编译期显式。

**取舍三：预打包查询 vs 临时计算。** 工厂路径把查询打包成 `BlockTransposed` 以换 SIMD 并行，代价是构建时复制一份、写代码要知道 `isa` 与 `erase`；回退路径零准备、更易读，但每条文档都从头循环。这属于「同一查询多条文档」模式下的划算投资。

**取舍四：sealed 元素类型 vs 任意表示。** `MaxSimElement` 只允许 `f32`、`f16`、`i8`，量化编码（PQ/SQ）被挡在标准接口外，因为内核需要码本/缩放状态。代价是使用者要学多个入口（标准 `build_max_sim`、MinMax `build_minmax_max_sim`）；收益是每个内核接口都自洽，无需把不匹配的元数据硬塞进 `MatRef`。

**取舍五：精确整数 vs 浮点。** `i8` 用 `i32` 累加而非 `f32`，保证分数精确，但必须以 131071 维上限挡住溢出；浮点 `f32` 对任意维度都可评估，却有 24 位精度与舍入误差。

## 边界与常见误解

**误解一：以为 Chamfer 是对称距离。** 不是。契约是 `Σ_i min_j -IP(q_i, d_j)`，文档多了向量不扣分、少了向量可能让某些查询分量失配变差；交换 Q 与 D 一般得到不同值。

**误解二：以为多向量可以拍平成一个长向量再算一次内积。** 不对。`MaxSim` 要求的是每个查询分量对文档「任意」分量的最大值；拍平后的内积只对齐相同位置，语义完全不同，也不是仓库的实现。

**误解三：以为两侧向量条数必须相等。** 不需要；只要求 `vector_dim()` 相等。缓冲区长度则必须等于**查询侧**条数，否则 `InvalidBufferLength`。

**误解四：以为分数是余弦相似度或永远非负。** `MaxSim` 存的是否定内积，内积为正时分数为负；代码不做归一化或取绝对值。要比较相似度就取反或升序排距离。

**误解五：以为文档为空返回 0。** 空文档使每个查询分量的最小值跳过所有候选、保持初值 `f32::MAX`，Chamfer 求和即 `+∞`。MinMax 量化内核同样以 `f32::MAX` 为初值，但其 `evaluate` 丢弃了 `Err`，文档视图畸形时也返回该初值而非报错；而标准表示的 `MaxSim::get` / `set` 会带边界检查存取。

**误解六：以为 `MaxSim` 所有路径都有 `Result`。** 标准表示（`Standard<T>`）的 `FallbackKernel` 实现返回 `Result<(), MaxSimError>` 校验长度与维度；但 MinMax 量化对 `MaxSim` 的 impl 返回 `()`，长度不符是 `assert!`（panic），维度问题只以 `UnequalLengths` 返回后被 `let _` 忽略。两种路径错误风格不同。

**误解七：以为 `BuildMaxSimError::NotSupported` 会自动回退到标量。** 不会，工厂直接返回错误；要回退请显式选 `Scalar` 或 `Reference`（`Auto` 在无更快指令集时的行为由 `dispatch1_no_features` 决定）。

**误解八：以为 PQ/SQ 表示能传给 `build_max_sim`。** 不能，`MaxSimElement` 是 sealed trait，只对 `f32`、`f16`、`i8` 实现；带码本的量化表示需通过专门的多向量内核或先解码为受支持类型。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann-quantization/src/multi_vector/distance/max_sim.rs` | `MaxSim` / `Chamfer` / `MaxSimError` | 公开分数类型、距离语义与错误枚举 |
| `diskann-quantization/src/multi_vector/distance/fallback.rs` | `FallbackKernel` / `max_sim_kernel` / `max_sim_kernel_i8` / `dot_i32` | 双循环标量实现与精确 i32 内积 |
| `diskann-quantization/src/multi_vector/distance/factory.rs` | `build_max_sim` / `MaxSimElement` / `Prepared` / `ReferenceKernel` / `MAX_I8_DIM` | 工厂、指令集分派、打包查询与上限 |
| `diskann-quantization/src/multi_vector/distance/mod.rs` | `MaxSimIsa` / `QueryMatRef` / `MaxSimKernel` | 模块导出与 ISA 入口 |
| `diskann-quantization/src/matrix_kernels/maxsim/mod.rs` | 各 `packed_*_x_unpacked_*` 驱动 | SIMD 分块内核 |
| `diskann-quantization/src/minmax/multi/max_sim.rs` | `MinMaxKernel` / `MinMaxIP` | 量化多向量的 MaxSim/Chamfer 实现 |
| `diskann-quantization/src/multi_vector/matrix.rs` | `Standard` / `MatRef` / `Mat` | 行主序矩阵视图与维度元数据 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：DiskANN3 Rust workspace，多向量距离模块出处。
- [ColBERT: Efficient and Effective Passage Search via Contextualized Late Interaction over BERT（Khattab & Zaharia, SIGIR 2020）](https://arxiv.org/abs/2004.12832)：MaxSim 式后期交互检索的背景。
- [ColBERTv2: Effective and Efficient Retrieval via Lightweight Late Interaction（Santhanam et al., 2021）](https://arxiv.org/abs/2112.01488)：多向量检索的压缩与工程化。
- [FlatBuffers 文档](https://flatbuffers.dev/)：本仓库量化器序列化所用格式（相邻特性页涉及）。

## 与主核 / AI 的关系

主核向量索引（`engine/db/` 及其索引层）目前按 GLM-4v 这类单向量模型设计：一条记录对应一条向量、一个距离。多模态 agent 若要检索图文混合内容——例如按页检索文档扫描件、按段落检索代码片段——就需要多向量表示。`diskann-quantization` 给出的思路对主核和 agent 检索有五点参照价值：

1. **把匹配粒度下沉到分量级。** 单向量模型必须先把一整篇文档压成一条向量，信息损失发生在压缩时；多向量让每个查询词直接与文档最相关的分片对齐。agent 的长期记忆中，记忆条目可以按事件分段存储，查询按问题子点匹配，避免「一条摘要向量代表全部记忆」。

2. **用不对称的评分契约表达方向。** 查询是意图、文档是内容，仓库用 `QueryMatRef` 和只沿查询取最大的公式把这一点写进类型与算法。主核若要支持多向量，也应在 schema 里区分查询侧与文档侧，而不是两端共用一个对称距离。

3. **把预处理成本提前。** 打包查询一次、评估多条文档，等价于 agent 检索里把问题嵌入缓存并复用。主核连接层可缓存「查询侧预处理结果」，只对文档侧做增量。

4. **不确定性要显式。** `NotSupported`、`DimTooLarge` 不会静默回退，空文档返回 `+∞` 而不是 0。agent 平台在召回失败或近似失准时，应把可解释的错误交给上层，而不是让调用方误以为分数正常。

5. **元素类型决定可精确到什么程度。** `i8` 用 `i32` 累加保精确，`f32` 牺牲尾数换通用；主核若引入量化检索，应把缩放因子与码本随量化表示一起传递，而不是硬塞进同质接口。这一页的核心不是「又一个距离」，而是如何用类型与约定把「分量级匹配」做成可复用、可对照、可并行加速的内核。
