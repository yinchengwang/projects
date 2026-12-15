---
project: qdrant
feature: product-quantization
title: 乘积量化 ProductQuantization：子空间切分与码本训练
page_type: feature
schema_version: 2
refs:
  - path: lib/quantization/src/encoded_vectors_pq.rs
    symbols: [EncodedVectorsPQ, EncodedQueryPQ, Metadata, validate, encode, get_vector_division, encode_vector, find_centroids, gather_sample, chunk_subset, score_point_simple, score_point_sse, score_point_neon, encode_query, score_internal, quantized_vector_size, KMEANS_SAMPLE_SIZE, KMEANS_MAX_ITERATIONS, CENTROIDS_COUNT]
  - path: lib/quantization/src/kmeans.rs
    symbols: [kmeans, update_indexes, update_centroids]
  - path: lib/segment/src/types.rs
    symbols: [ProductQuantization, ProductQuantizationConfig, CompressionRatio, mismatch_requires_rebuild, memory_placement]
  - path: lib/segment/src/vector_storage/quantized/quantized_vectors.rs
    symbols: [get_bucket_size, quantized_vector_size]
  - path: lib/segment/src/vector_storage/quantized/quantized_vectors/pq/create.rs
    symbols: [create_pq, create_pq_multi]
---

# 乘积量化 ProductQuantization：子空间切分与码本训练

## 先讲个场景

你有一个上千万条、1536 维的向量集合。原始 f32 存储是 1536×4 = 6144 字节一条，一千万条就是 61 GB 裸向量，图结构和 payload 索引还没算进去。你想把它压到原来的十六分之一甚至六十四分之一，让热查询可以整库装进内存，同时还能接受"先粗排、再用原始向量精排"的两级检索。qdrant 的乘积量化把一条向量切成若干连续子段，每一段独立跑 k-means 训出一本码本，码本大小固定 256 个中心；每条向量最终只剩一串"每段一个中心编号"的字节——段数就是码长。X16 压缩时 1536 维被切成 8 段，每条向量只存 8 字节，体积降到原来的约 1/768（相对 f32），这正是超大库愿意付出的代价。

这里有一个最容易被记错的事实：**每段码本的中心数永远是 256，与压缩比无关**。压缩比只决定切多少段（X4 切 4 段、X64 切 64 段），不决定每段多少中心。源码里 `CENTROIDS_COUNT` 是一个常量 256，`Metadata::validate` 会在加载时强制这一点，因为热路径打分把每个存储字节直接当 LUT 行下标用、不做边界检查——只有中心数恰好是 256，任意一个 `u8` 码字才必然落在合法范围内。把"256"说成"压缩比档位"或者"可调参数"都与源码不符。

第二个关键点是查询的**非对称性**：库内向量被压成码，但查询向量不压。查询时按子段遍历 256 个中心，算出查询子段到每个中心的距离，拼成一张查找表（LUT）；然后拿库内向量的码字节当表下标，逐段取值累加得到近似分。所以"训练"和"打分"用的是两种不同形态的向量：训练看的是原始向量切片，打分看的是查询 LUT 加库内码字。这一页从切段、采样、k-means、编码讲到 LUT 打分与加载校验，把这条链路逐段拆开。

<figure class="wiki-viz" data-viz="qdrant-pq-centroid-code-layout" data-kind="struct-layout" data-title="PQ 码本与码字的分块存储布局：每段一本 256 中心码本"></figure>

## 一句话职责

`EncodedVectorsPQ` 把向量切成连续子段，为每段用 k-means 训出固定 256 个中心的码本，把每段的原始浮点替换成最近中心的 `u8` 下标；查询期 `encode_query` 为每段构建一个 256 项距离表，`score_bytes` 用码字节查表累加得到近似距离，体积按压缩比降到原来的 1/4 到 1/64（相对维度数）。

## 机制是什么

### 它解决什么

**第一，用子段换压缩比。** `get_bucket_size` 把 `CompressionRatio` 映射为子段宽度：X4→1、X8→2、X16→4、X32→8、X64→16。`get_vector_division` 按这个宽度用 `step_by` 把 `0..dim` 切成连续的非空区间。每一段被一个字节替换，于是码长等于段数：1536 维在 X16 下切成 384 段，每条向量 384 字节；X64 下切成 96 段，每条 96 字节。压缩比是配置里唯一决定码长的旋钮。

**第二，用 k-means 给每段找代表性中心。** `find_centroids` 在每个子段的样本切片上调用 `kmeans`，中心数固定 256，迭代上限 100 轮，收敛阈值 1e-5。256 个中心用 `u8` 恰好一一对应，既不留空码也不越界，这是"固定 256"的直接原因。

**第三，用非对称 LUT 把打分变查表。** 查询保留全精度，`encode_query` 逐段算查询子段到 256 个中心的距离，按"每段 256 项"平铺成一张 `lut`。打分时每读一个码字节，就按 `centroids_count` 步长跳到下一段的表首，取回那一项累加。原本要算 1536 次浮点距离，现在变成 384 次查表加法——而且 SSE/NEON 内核一次矢量加 4 项。

### 它不解决什么

- **不是无损压缩。** 每段被最近中心替代，误差是子段向量到中心的距离；子段越宽（压缩比越大）误差越大。
- **不保留原始向量。** 量化副本是独立文件，重打分必须回取原始向量；关掉量化段后原向量仍在。
- **不可变。** `create_pq` 开头就拒绝非不可变存储：`Mutable product quantization is not supported`。码只在段优化期一次性构建，写入期不增量维护。
- **不能从码反造查询。** `encode_internal_vector` 直接返回 `None`——源码注释写明，用量化向量再造查询会丢 LUT 精度。需要两条库内向量比距离时走 `score_internal`，把两边的码都还原成中心再算距离。
- **训练度量不等于查询度量。** `encode_vector` 找最近中心用的是平方欧氏距离，源码注释明确"by product quantization algorithm use euclid metric for any similarity function"；而 LUT 用的是配置的 `distance_type`。两者是两套距离，别混为一谈。
- **不是每维一个码。** 一段可以含多个维度，只有 X4 时一段恰好一维；其余档位一段含 2 到 16 维。

### 上下游是谁

- **上游**：集合配置的 `QuantizationConfig::Product(ProductQuantization { product })` 提供 `compression`、`memory` 与废弃的 `always_ram`；段优化器把原始向量迭代器、`keep` 标志（真实点为 true、删除占位为 false）、`VectorParameters` 交给 `create_pq`。
- **下游**：`QuantizedVectorStorage::PQRam`、`PQMmap`、`PQChunkedMmap` 三支存放码；`QuantizedQueryScorer` 持有 `EncodedQueryPQ`，打分时调 `score_bytes`；过采样与重打分沿用与标量量化共用的公共路径。
- **邻居**：GPU 建图路径复用同一份 `Metadata`（中心数组、切段范围），按第一段中心长度取步长；多向量走 `create_pq_multi`，保留一点多条向量的变长布局。

## 数据结构长什么样

### 配置：ProductQuantizationConfig 与 CompressionRatio

`ProductQuantizationConfig` 只有三个字段：`compression: CompressionRatio`、`memory: Option<Memory>`、废弃的 `always_ram`。`CompressionRatio` 是五档枚举 X4/X8/X16/X32/X64。`memory_placement()` 用 `Memory::resolve(self.memory, legacy_always_ram_placement(self.always_ram))` 把新参数与旧开关合并：老的 `always_ram=true` 映射到 `Memory::Pinned`，未设则跟随原始向量存储的冷热属性。`mismatch_requires_rebuild` 当前就是 `self != other`——改压缩比或放置策略都要重建码。

### 元数据：Metadata 的三件套

```rust
pub struct Metadata {
    pub centroids: Vec<Vec<f32>>,
    pub vector_division: Vec<Range<usize>>,
    pub vector_parameters: VectorParameters,
}
```

`centroids` 外层长度固定 256，每个内层向量长度等于原向量维度 `dim`——注意不是子段长度。`vector_division` 是切段区间列表。两者搭配的读法是：第 i 段的中心集合，是 256 条中心各自在 `vector_division[i]` 区间上的切片。这种"中心按子段拼接、整体存满维"的布局让 GPU shader 只需取第一条中心的长度作步长，所有段等长寻址。

### 切段：vector_division 怎么来

`get_vector_division(dim, chunk_size)` 从 0 开始按 `chunk_size` 跨步，每段是 `i..min(i+chunk_size, dim)`。最后一段可能短于前面（维度不能整除时），但不会为空。加载校验明确要求这些区间首尾相接、从 0 覆盖到 `dim`——任何空洞或重叠都会让查询切段与库内编码不一致，属于必须拒绝的坏元数据。

### 码布局：一段一个字节

`quantized_vector_size()` 返回 `metadata.vector_division.len()`，也就是段数。每条编码向量就是一段一串 `u8` 中心编号，没有额外头部——这与标量量化每条要带一个 f32 偏移常数头不同。PQ 的"还原"靠 LUT 直接给出距离，不需要在码里存展开式的补偿项。`layout()` 用这个长度构造 `Layout::from_size_align`，存储后端按它预留每条字节数。

### 查询表：EncodedQueryPQ

`EncodedQueryPQ` 只有一个字段 `lut: Vec<f32>`，容量是段数×256，`encode_query` 按"段优先"顺序平铺：先遍历段，再遍历 256 个中心。打分时第 k 段的表首偏移是 `k * centroids_count`，表内第 c 项就是该段中心 c 到查询子段的距离。这个布局是 SSE/NEON 内核能一次加 4 段的前提。

### 常量与校验

`KMEANS_SAMPLE_SIZE = 10_000`、`KMEANS_MAX_ITERATIONS = 100`、`KMEANS_ACCURACY = 1e-5`、`CENTROIDS_COUNT = 256` 四个常量集中在量化库文件头部。`Metadata::validate` 在 `load` 时检查三件事：中心数恰为 256、每条中心长度等于 `dim`、切段首尾相接覆盖 `0..dim`；随后 `validate_storage_vector_size` 再校验码文件每条长度等于 `quantized_vector_size()`。这两次校验让热路径的 `score_bytes` 在 release 构建里也不用做逐字节边界判断。

### 三支存储后端与落盘文件组

`QuantizedVectorStorage` 为 PQ 准备了 `PQRam`、`PQMmap`、`PQChunkedMmap` 三支：前者把码读进内存便于高速随机访问，后两者走 mmap 让操作系统按需调页，其中分块 mmap 又把大码文件切成块分别映射。`create_pq` 用 `is_ram(pq_config.memory_placement(), cold_vector_storage)` 决定走哪支：`Memory::Pinned` 强制内存，冷存储走 mmap，未设时跟随原始向量的冷热属性。无论哪支，落盘都是"码数据文件 + 元数据 JSON"两组：后者由 `atomic_save_json` 写入，记录 `centroids`、`vector_division`、`vector_parameters` 三件套。`files()` 与 `immutable_files()` 把元数据路径也纳入列表，保证段快照与迁移不会漏掉码本——只拷码文件而不拷元数据，加载时 `Metadata::validate` 无从校验，量化副本就打不开。

<figure class="wiki-viz" data-viz="qdrant-pq-train-encode-steps" data-kind="step-machine" data-title="PQ 训练与编码推进：先逐段训码本，再逐段查中心写码"></figure>

## 怎么实现的

### 第一步：建段时接住量化配置

`create_pq` 是段侧的入口。它接收原始向量迭代器、`keep` 迭代器、`VectorParameters`、`vectors_count`、`ProductQuantizationConfig`、存储类型、路径、冷热标志、线程上限与停止标志。开头检查 `storage_type.is_immutable()`，不可变才继续，否则报 `Mutable product quantization is not supported`。`keep` 决定哪些向量参与训练：`calibration_vectors` 只保留真实点作校准集，删除占位的垃圾值不会污染中心。但编码阶段会遍历全部向量，包括占位——它们照样被写成码，只是不参与定标。

### 第二步：把压缩比换成子段宽度

`get_bucket_size(compression)` 用一个 match 把五档压缩比映射成子段宽度 1/2/4/8/16。这个宽度就是 `chunk_size`：X4 时每个子段 1 维，X64 时每个子段 16 维。注意与数据计量模块的换算一致——`update_metering` 里 X4 对应 `dim*8` 位、X64 对应 `dim/2` 字节，都是"压缩比越大、码越短"的同一件事。随后 `get_quantized_vector_size(vector_parameters, bucket_size)` 用维度除以宽度向上取整得到码长，存储后端按这个长度预留每条记录的字节数。

### 第三步：切出连续子段

`encode` 的第一步就是 `get_vector_division(vector_parameters.dim, chunk_size)`。它用 `(0..dim).step_by(chunk_size)` 生成起点，每段取 `i..min(i+chunk_size, dim)`。这些区间按地址连续、互不重叠，最后一个可能较短。后续所有环节——采样切片、k-means 训练、逐段编码、查询 LUT、打分步长——都只用这份 `vector_division`，因此没有任何一处会自己重新切段，从结构上避免了训练与查询切法不一致。

### 第四步：取校准集并决定样本数

`calibration_vectors(data.clone(), keep)` 把真实点的向量收集成校准数据，返回 `(calibration_data, calibration_count)`。`find_centroids` 里 `sample_size = KMEANS_SAMPLE_SIZE.min(count)`：库里不足一万条时就用全部，超过一万条时只抽一万条。这不是为了省内存，而是为了省训练时间——k-means 每轮要遍历样本，256 个中心 × 100 轮在全量千万条上是不现实的。源码在采样前后都检查 `stopped`，让后台优化器可以在超时或关闭时中断训练。

### 第五步：一次扫描取齐采样向量

16k 维级别的老实现会对每个子段重新遍历数据取样本；当前实现用 `gather_sample(data, &selected_vectors, vector_parameters.dim)` **一次遍历**就把所有采样向量取齐。源码注释举了例子：1536 维、X16 压缩时，老做法要扫 384 遍存储，新做法只扫一遍。采样下标先 `rand::seq::index::sample` 得到互不重复的索引集合，再 `sort_unstable` 排序，让后续单次顺序扫描能按升序命中。这一步是"读源码才看得见"的性能关键点，光看算法描述会以为是逐段采样。

### 第六步：逐子段跑 k-means

主循环 `for range in vector_division.iter()`，先用 `chunk_subset(&sample, vector_parameters.dim, range.clone())` 把采样向量切成该段的子向量集合，再调 `kmeans(&data_subset, 256, range.len(), 100, max_threads, 1e-5, stopped)`。`kmeans` 的初始中心直接取 `data[0..centroids_count*dim]`——也就是样本里前 256 条向量，不做 k-means++ 之类的花哨初始化。随后最多 100 轮：先 `update_indexes` 给每条样本找最近中心，`update_centroids` 按归属求均值更新中心；若本轮中心总位移小于 `accuracy` 就提前跳出，跳出后还会再跑一次 `update_indexes` 保证归属与最终中心一致。空簇（没有任何样本归属）会被随机选一条样本向量填充，避免留下永远命不中的死中心。

### 第七步：把中心按子段拼回去

`kmeans` 返回的是扁平的 `Vec<f32>`，每 `range.len()` 个浮点是一个中心。`find_centroids` 用 `centroids.chunks_exact(range.len()).enumerate()` 遍历，`result[centroid_index].extend_from_slice(centroid_data)` 把该段的中心数据追加到第 `centroid_index` 条全局中心的尾部。所有段跑完后，`result` 就是 256 条、每条长度等于 `dim` 的中心向量：第 c 条中心由"它在每一段的那一小段"拼成。这也解释了为什么 `Metadata::validate` 要求每条中心长度等于 `dim` 而不是子段长度。

### 第八步：逐向量编码成码字

`encode_vector` 对一条原始向量，按 `vector_division` 逐段处理：取子段切片，对 256 条中心各自取同一区间的切片，算平方欧氏距离和，取最小者下标，push 成一个 `u8`。每段产生一个字节，全部段拼成这条向量的码。距离公式是 `(a-b).powi(2)` 求和，源码注释明确这是 PQ 算法约定，与配置的相似度函数无关。整个循环没有归一化、没有分位截断——那是标量量化的手段，PQ 把全部近似误差交给"子段内用中心替代"这一步。

### 第九步：并行编码与顺序令牌环

`encode_storage` 用 rayon 建线程池，在 `scope` 内跑 `encode_storage_rayon`。线程数取 `max(1, max_threads)`，第 N 个线程处理下标满足 `(N + thread_index) % max_threads == 0` 的向量。难点是多个并发写者要往同一个 `storage_builder` 追加数据且必须保持顺序：源码用 `mpsc` 造了一个环形令牌通道，把 sender 旋转一位，线程 N 写完后通知线程 N+1；线程 N 写入前先 `turn.recv()` 等前驱放行。某线程提前退出（停止、报错或 panic）时它的 sender 被 drop，后继的 `recv` 会失败而不是永久阻塞。第一个写入错误记进 `Mutex<Option<EncodingError>>`，但错误要等 `scope` 返回、所有 worker 被 join 之后才读——源码注释专门解释了这一点。

### 第十步：查询编码成查找表

`encode_query` 对每个段、每个中心算一次距离：取查询的子段与中心的子段，调用 `vector_parameters.distance_type.distance(subquery, subcentroid)`；若 `vector_parameters.invert` 为真则取反，把"越小越近"统一成"越大越近"。结果按段优先平铺进 `lut`。这里用的是配置里的度量（Dot/Cosine/L2/L1），与第八步训练用的平方欧氏不是一回事：中心是按欧氏聚出来的，但查询打分可以用任意度量——这种错配是 PQ 的固有近似，也是它在大库上仍好用的原因。

### 第十一步：打分时查表累加

`score_bytes` 先给 `HwMetric::Cpu` 记账，再按 CPU 特性分派：x86 上检测到 `sse4.1` 走 `score_point_sse`，aarch64 检测到 `neon` 走 `score_point_neon`，否则 `score_point_simple`。三者算法相同：遍历码字节，`lut.add(*centroids as usize)` 取当前段表项，随后 `lut = lut.add(centroids_count)` 跳到下一段表首，累加取值。SSE 版一次把 4 个码字节对应的 4 个表项组成 `__m128` 用 `_mm_add_ps` 相加，尾部不足 4 个再标量补。`quantized_vector_size()` 保证码长等于段数，热路径不需要检查下标越界——这正是加载期 `validate` 与 `validate_storage_vector_size` 存在的意义。

### 第十二步：库内两点比较走中心还原

`score_internal(i, j)` 用两条库内向量的码分别索引中心表，把每段两边中心的子段切片取出，按配置度量算距离再求和；`invert` 同样取反。它还会给 `HwMetric::VectorIoRead` 记账（冷存储才计 IO）和 `HwMetric::Cpu` 记账。建 HNSW 图时点间距离就靠这个内部打分，因此图结构是按 PQ 近似分建的——不是按原始向量建的。这是理解"量化段建图、原向量重排"两层结构的关键一环。

### 第十三步：加载时两次校验

`load` 先 `read_json_via` 读元数据，再 `metadata.validate()` 检查中心数、中心长度、切段连续性三项；构造出 `EncodedVectorsPQ` 后调 `validate_storage_vector_size(&self.encoded_vectors, self.quantized_vector_size())`，校验码文件每条记录长度与段数一致。注释写明这两次校验让"每读一个字节就跳一段 LUT"这个不变式在 release 构建里也成立，省掉热路径逐次边界判断。任何一项不满足就拒绝加载，而不是等到查询时静默给出错误分数。

### 第十四步：多向量与不可反造查询

`create_pq_multi` 处理一点多条向量的场景：每条内层向量都按同一套码本编码，再配一份 `MultivectorOffset` 偏移表，产出 `PQRamMulti` / `PQMmapMulti` 等变体。与之相对，`encode_internal_vector` 明确返回 `None`：PQ 码是中心编号，用它构造查询会丢掉 LUT 精度，所以宁可让需要查询对象的地方失败，也不给一个"看起来能用"的近似查询。这条边界提醒我们：PQ 的非对称设计是有方向性的——查询永远从原始向量出发。

### 第十五步：采样为何排序后一次扫描

`find_centroids` 拿到 `rand::seq::index::sample` 的采样下标后先 `sort_unstable`，再把有序下标交给 `gather_sample`。这不是风格选择：随机 SampleIterator 产出的下标是乱序的，若按乱序下标逐个去 `data` 里取，等于对存储做随机访问，缓存命中极差。排序后一次顺序扫描就能在递增位置依次命中所有采样向量。源码注释给出了量级对比：老实现对每个子段都重走一遍采样索引，1536 维、X16 压缩时要扫 384 遍存储；`gather_sample` 把这件事压成 1 遍。对一个需要在线训练的后台优化器，这决定了 PQ 在千万级库上是否可行。

### 第十六步：停止标志散布的三个检查点

`stopped: &AtomicBool` 贯穿整条编码链，共三处检查。`find_centroids` 在采样前后各查一次——采样本身在大库上要扫一遍数据，训练前查一次让关闭请求能快速中止。`kmeans` 的每一轮迭代开头查一次，长训练可以被打断；`update_indexes` / `update_centroids` 的 rayon 循环里不查，保证一轮内线程步调一致。`encode_storage_rayon` 的每个 worker 在编码每条向量前查一次，配合令牌环让提前退出不会卡死后继。三处检查的粒度不同：训练阶段按轮、编码阶段按条，既保证可取消，又不让原子读取成为热路径瓶颈。任何一处漏查，后台优化器关停时都会等到当前大阶段跑完。

### 第十七步：元数据三件套的一致性

`Metadata` 的 `centroids`、`vector_division`、`vector_parameters` 必须作为整体落盘：打分用 `centroids_count` 跳 LUT、用 `vector_division.len()` 定码长、用 `vector_parameters.distance_type` 算查询距离，三者任缺其一码就无从解读。源码用 `atomic_save_json(meta_path, &metadata)` 一次原子写入，避免读到写了一半的元数据。`load` 再 `metadata.validate()` 与 `validate_storage_vector_size` 双重校验，把不一致挡在加载阶段。`files()` 与 `immutable_files()` 都把 `metadata_path` 放进清单，段快照、迁移、远程重建因此不会只搬码文件而漏掉码本——这正是 PQ 与标量量化共享的工程骨架。

### 第十八步：三支存储后端与堆内存记账

`QuantizedVectorStorage` 为 PQ 准备了 `PQRam`、`PQMmap`、`PQChunkedMmap` 三支。`PQRam` 把码读进连续内存，随机访问最快；`PQMmap` 交给操作系统按需调页，冷库省内存；`PQChunkedMmap` 把大码文件切成块分别映射，兼顾增量写入与冷热分层。`create_pq` 用 `is_ram(pq_config.memory_placement(), cold_vector_storage)` 选支：`Memory::Pinned` 强制内存，冷存储走 mmap，未设时跟随原始向量。`heap_size_bytes` 把三份开销加起来——码存储的堆占用、256 条中心的 `Vec<Vec<f32>>` 容量（`centroids.capacity() × size_of::<Vec<f32>>()` 加各内层 `capacity × size_of::<f32>()`）、以及 `vector_division` 的 `Range<usize>` 容量。对千万级库，中心表本身很小，这份记账让运维能分清"码占多少、码本占多少"。

### 第十九步：GPU 建图如何复用同一份元数据

GPU 路径的 `gpu_quantization.rs` 与 `gpu_vector_storage/mod.rs` 直接接收 `EncodedVectorsPQ` 与它的 `Metadata`。着色器按 `vector_division` 的区间切分查询与中心，把第一段中心长度当作步长——这正是 `Metadata::validate` 要求"每条中心长度等于 `dim`、每段等长"的原因：GPU 不像 CPU 内核那样逐段带范围信息，它只认一个固定 stride。换句话说，加载期的严格校验不仅服务 CPU 热路径，也是 GPU 侧零错误寻址的前提。同一份码本在 CPU 用 `score_point_sse` 查表、在 GPU 用着色器按 stride 取中心，两边共享元数据却走完全不同的执行单元——这是"元数据格式稳定"这条不变式的最大回报。

<figure class="wiki-viz" data-viz="qdrant-pq-chunk-centroid-matrix" data-kind="matrix-grid" data-title="压缩比与码长、中心数、训练成本的取舍矩阵"></figure>

## 一次操作里数据怎么变

拿一条 4 维向量走一遍 X4 压缩（`chunk_size = 1`，切成 4 段，每段 1 维），假设第一段的 256 个中心里，编号 37 的中心值最接近该段值 1.2。

| 步 | 动作 | 数据状态 | 结果 |
|---|---|---|---|
| 0 | 切段 | `0..1, 1..2, 2..3, 3..4` | 4 段 |
| 1 | 采样 | 从校准集取至多 10000 条 | 一次扫描取齐 |
| 2 | 训码本 | 每段 k-means，256 中心，最多 100 轮 | 4×256 个中心 |
| 3 | 拼中心 | 256 条长度 4 的中心向量 | `Metadata.centroids` |
| 4 | 编码一条向量 | 每段找最近中心，取下标 | 4 个 `u8`，如 `[37, 91, 12, 200]` |
| 5 | 落盘 | 按 `quantized_vector_size()` 预留每条 4 字节 | 码文件 |
| 6 | 查询编码 | 每段×256 中心算距离 | `lut` 长 1024 |
| 7 | 打分 | 每码字节查表一项并累加 | 4 次查表加法 |
| 8 | 重打分 | 过采样候选回原向量精排 | 最终 TopK |

第 4 步能看到码的本质：一个字节就是一个中心编号，不是这一维的值本身。第 6 步的 LUT 长度是 4×256=1024 个 f32（约 4 KB），这是每条查询的固定开销，与库内向量数无关；库越大，这笔固定开销越划算。第 7 步查表时，码 `[37, 91, 12, 200]` 依次取 `lut[37]`、`lut[256+91]`、`lut[512+12]`、`lut[768+200]`，步长 256 让四段的表互不串台。

### 子段宽度变化的影响

换成 X16（4 维时 `chunk_size = 4` 只切一段）就只有 1 个字节，但这一段的中心要代表全部 4 维，近似误差显著增大。真实高维场景下 X64 把 1536 维切成 96 段，每段 16 维；比 X4 的 1536 段省 16 倍码长，代价是每段中心要覆盖更宽的子空间。压缩比不是"免费的省内存旋钮"，它和召回精度之间的权衡由 k-means 的聚类质量决定。

### 为什么要非对称查询

如果查询也压成码，就只能用两个中心之间的距离近似查询到库内向量的距离——`score_internal` 正是这么做的，但它服务于建图而非用户查询。`encode_query` 让查询保持全精度，逐段算到所有中心的距离，等于把"查询点到中心"这一侧算准，只把"库内点到中心"这一侧近似掉。`encode_internal_vector` 返回 `None` 则从接口层面杜绝了把非对称查询误用成对称查询的可能。

### 重打分补回误差

PQ 粗排的近似分与精确分不完全同序，真正的最优候选可能落在粗排第 K+1 名。公共搜索路径先按 `get_oversampled_top` 放大候选数，再用原始向量重打分截断回 TopK——这条路径与标量量化共用，PQ 页不重复展开。关键结论是：PQ 的误差被关在候选召回阶段，最终结果仍由原始向量矫正。

## 关键取舍

**中心数固定 256，压缩比只切段。** 这让任意 `u8` 码字天然是合法下标，热路径零边界检查，加载期一次校验即可。代价是不能通过增加中心数来降低单段误差——想提精度只能缩小子段（降低压缩比），或者靠重打分补。

**一次采样扫描替代逐段扫描。** `gather_sample` 把 1536 维、X16 时从 384 遍存储扫描压到 1 遍，这是能在线训练大库的前提；代价是实现复杂度转移到索引排序与令牌环同步上。

**训练用欧氏、查询用配置度量。** 找最近中心固定平方欧氏，LUT 可按 Dot/Cosine/L2/L1 计算。好处是一套码本可服务于不同度量；代价是聚类目标与打分目标不一致，某些度量下近似误差偏大。

**查询 LUT 用空间换时间。** 每查询 4 KB（1536 维、256 中心、96 段时约 96 KB）的 LUT 常驻，换来查表累加替代全维距离计算。库越大摊销越好；单条查询的低延迟场景反而不划算。

**码不可变、靠换段重建。** `create_pq` 拒绝可变存储，码在段优化期一次性构建。热路径布局紧凑、可 mmap、可 SIMD；代价是新增向量或改配置要等后台优化器产出新段。

## 边界与常见误解

- **以为 256 是压缩比档位。** 错。`CENTROIDS_COUNT` 固定 256，是每段码本的中心数；压缩比由 `CompressionRatio` 决定段数，两者正交。
- **以为 X4 是"每条向量 4 字节"。** 错。X4 时 `get_bucket_size` 返回 1，子段宽度 1，段数等于维度——1536 维要存 1536 字节；真正压到 96 字节的是 X64。
- **以为查询也压成码。** 错。查询走 `encode_query` 保留全精度构造 LUT；`encode_internal_vector` 明确返回 `None`，不存在对称的"查询码"。
- **以为训练和打分用同一种距离。** 错。`encode_vector` 用平方欧氏找中心，`encode_query` 用配置的 `distance_type` 算表，源码注释点明这是算法约定。
- **以为中心向量长度等于子段长度。** 错。`Metadata.centroids` 每条长度等于完整 `dim`，第 i 段只用各中心的 `vector_division[i]` 切片。
- **以为码文件每条带偏移头。** 错。PQ 码长就是段数，没有 f32 头——补偿项由 LUT 直接给出，这是与标量量化布局最大的差别。
- **以为改 `memory` 不用重建。** 当前 `mismatch_requires_rebuild` 是 `self != other`，改放置策略同样要求重建量化副本。
- **以为加载时能容忍中心数不满足 256。** 不能。`Metadata::validate` 直接拒绝，因为热路径把码字节当 LUT 下标、不做边界检查。
- **以为 PQ 码可以直接当查询用。** 不能。`encode_internal_vector` 返回 `None`，两条库内向量比距离要走 `score_internal` 的中心还原路径。
- **以为删除占位向量不占码空间。** 它们照样被编码落盘，只是不参与 `keep` 过滤的训练；物理清理靠段优化器重建。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/quantization/src/encoded_vectors_pq.rs` | `EncodedVectorsPQ::encode` | 切段、训练、编码、落盘的总入口 |
| `lib/quantization/src/encoded_vectors_pq.rs` | `get_vector_division` | 按子段宽度切连续区间 |
| `lib/quantization/src/encoded_vectors_pq.rs` | `find_centroids` | 采样并逐段跑 k-means，拼回中心 |
| `lib/quantization/src/encoded_vectors_pq.rs` | `encode_vector` | 逐段找最近中心写 `u8` 下标 |
| `lib/quantization/src/encoded_vectors_pq.rs` | `encode_query` / `score_bytes` | 构造 LUT、查表累加打分 |
| `lib/quantization/src/encoded_vectors_pq.rs` | `Metadata::validate` | 加载时校验中心数与切段连续性 |
| `lib/quantization/src/kmeans.rs` | `kmeans` | 初始化中心、迭代归簇与求均值 |
| `lib/segment/src/types.rs` | `ProductQuantizationConfig` | 压缩比、内存放置与重建判定 |
| `lib/segment/src/vector_storage/quantized/quantized_vectors.rs` | `get_bucket_size` | 压缩比到子段宽度的唯一映射 |
| `lib/segment/src/vector_storage/quantized/quantized_vectors/pq/create.rs` | `create_pq` | 段优化期构建不可变量化副本 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`encoded_vectors_pq.rs`、`kmeans.rs`、`pq/create.rs` 的直接出处。
- [Product Quantization 原始论文（Jégou et al.）](https://hal.inria.fr/inria-00514462)：子空间量化与码本的算法的经典出处。
- [Qdrant 量化文档](https://qdrant.tech/documentation/guides/quantization/)：产品侧 `compression` 与重打分配置说明。

## 与主核 / AI 的关系

主核（`engine/db/`）若要实现乘积量化，这一页提供四条可迁移的经验。

1. **不变量要常量化并在加载期校验。** `CENTROIDS_COUNT=256` 不是风格选择，而是热路径零边界检查的前提；`Metadata::validate` 把不变式挡在加载阶段，而不是散落在每次打分里。给 agent 写存储格式时，先问"哪条不变式能让热路径省掉一次判断"。
2. **训练数据要排除占位点。** `keep` 让删除占位不污染码本，编码时才处理全部点。给 agent 写训练管线时，先分清"哪些数据算真实样本"。
3. **非对称是有方向的设计。** 查询保精度、库内压码，接口用 `encode_internal_vector -> None` 明确拒绝反向使用。给 agent 设计近似检索 API 时，要用类型与返回值把"不能这么用"表达出来，而不是写在注释里。
4. **一次扫描胜过重复 IO。** `gather_sample` 把按段采样从 384 遍扫描压到 1 遍。给 agent 写批量数据准备时，先算"同一份数据被扫了几遍"，再谈算法复杂度。
