---
project: lancedb
feature: ivf-builder-parameters
title: IVF 构建器参数面：距离、分区、采样、迭代与目标大小的交接
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/index/vector.rs
    symbols: [IvfFlatIndexBuilder, IvfSqIndexBuilder, IvfPqIndexBuilder, IvfRqIndexBuilder, IvfHnswPqIndexBuilder, IvfHnswSqIndexBuilder, IvfHnswFlatIndexBuilder, distance_type, num_partitions, sample_rate, max_iterations, target_partition_size]
  - path: rust/lancedb/src/table/create_index.rs
    symbols: [make_index_params, build_ivf_params, test_ivf_pq_uses_default_partition_size_for_num_partitions]
  - path: rust/lancedb/src/index.rs
    symbols: [Index, AutoIndex]
  - path: rust/lancedb/src/table/query.rs
    symbols: [configure_scanner]
---

# IVF 构建器参数面：距离、分区、采样、迭代与目标大小的交接

## 先讲个场景

检索感人音乐片段时，工程师从十余万条向量中准备按相似度回收候选。他先拿一条流量最大的 IVF Flat 索引开始，再加压缩减少磁盘占用，又考虑改用 IVF-HNSW-PQ。可以选择更改算法名称，却不想每次都重新学习采样率和迭代次数如何配置。IVF 参数面确实在几个 builder 中复用，但“能用同一种方法设置”不代表构建后的索引会完全相同。选 `IvfPqIndexBuilder::default().distance_type(DistanceType::Cosine).sample_rate(512)`，是在构造一份要送往 Lance 的计划，不是本仓开始 k-means 的那一秒。若同时希望以每分区目标大小来控制模型，需要知道它与显式分区数的先后。

<figure class="wiki-viz" data-viz="lancedb-ivf-builder-layout" data-kind="struct-layout" data-title="IVF 代码构建器的参数槽位：必填元数据、默认值与成对开关"></figure>

## 一句话职责

`IvfFlatIndexBuilder` 与几种复合向量索引构建器共用一组 IVF 设置：距离、`num_partitions`、`sample_rate`、`max_iterations` 和 `target_partition_size`。本地 `build_ivf_params` 将显式分区数或目标分区大小之一交给 Lance 的 `IvfBuildParams`，并把采样和迭代参数写进去；聚类、分配和索引文件的细节留在 Lance。

## 机制是什么

### “参数面”是各族共有的交集，不是只有 IVF 才有的保证

`IvfFlatIndexBuilder` 用一个分区层保存原始向量，查询时先比较质心再检索选中的分区。`IvfPqIndexBuilder`、`IvfSqIndexBuilder`、`IvfRqIndexBuilder` 也有 IVF 分区，但加上了不同量化器。三个 IVF-HNSW 族的构建器源码在 IVF 之外还持图参数和相应量化信息，其文档说每个 IVF 分区中再建一张 HNSW 图。因而同样增加分区，可能先改变粗分配，再改变某族每分区图的组织；算法参数和查询参数不能被分成两套完全独立的优化题。

### 这里能改变训练策略，不拥有训练实现

`num_partitions` 的文档给出默认随行数取平方根的依据，并说明过少会拖慢分区内搜索、过多使选区分阶段变慢。`sample_rate` 是多用于拿随机训练子集的比率，文档写总训练数为 `sample_rate * num_partitions`，默认 256。这是说明的训练量规则，并非本仓从整个表复制这批行的实现。`max_iterations` 是 k-means 的迭代上限，默认 50，文档强调多数训练较早收敛、非收敛时也不是无限增大就好。实际采样边界、容量不足时的处理、浮点数值稳定性及分区是否恰好达到请求大小，须由训练代码提供，不可从这些 u32 字段推出。

## 数据结构长什么样

### 构建器里有什么、没什么

以 `IvfFlatIndexBuilder` 为例，`distance_type` 序列化成 `metric_type` 字段，默认 L2；`num_partitions: Option<u32>` 和 `target_partition_size: Option<u32>` 默认为 `None`，序列化有省略空值标记；`sample_rate: u32`、`max_iterations: u32` 是直接值，默认 256 与 50。`IvfSq`、`IvfPq`、`IvfRq` 的默认构造函数都保留这套基础值与两个空槽，再给相应压缩能力单独加参数。`IvfPqIndexBuilder` 持有 `num_sub_vectors`、`num_bits` 两个自定义压缩槽，`IvfRqIndexBuilder` 各处传的是 `num_bits`，不是共用同名意义的 PQ 位分配方式，父层只负责分别交给对应构造函数。

HNSW 三族同样保留 IVF 设置，默认 `m=20`、`ef_construction=300`；它们选用 `num_edges` 与 `ef_construction` 设置图。Flat 和 SQ 族不额外暴露 IVF 的 PQ 压缩槽，PowetCode 的参数不应跨族照抄。`IvfHHnswSq` 的源码还留有尚未加 SQ 位数种的 TODO，实际接口以它为限。`sample_rate` 被传递进 IVF，也被部分量化构建器使用，因此一个数字出现在参数面，未必只有一种下游用途。`Auto` 不暴露这些旋钮；自动的向量路径在 `make_index_params` 构造默认 IVF 参数，并额外构造 IQ 参数，而非拿一个任意 builder setter 去最后补救用户默认值。

### 空值不是数值，两个空槽不能看作已算出的分区数

`num_partitions` 为空用于“没有指定这个入口”，目标分区大小为空同样如此。常规构造只调用 setter 写入位，不在这里把 20 万行和 256 等条件带入公式。只有 prepare 把数据集的字段送到本仓 `build_ivf_params` 时，才决定交给 Lance 哪个构造函数。`IvfHnswPqIndexBuilder::default()` 和用 `.num_partitions(64)` 创建出的是不同的结构值，第二个会在 `IvfBuildParams` 中用明确分区数初始化；未填两者需要后端默认路线。读取索引数值也走依赖的概率模型接口，不能假定内存里是 `u32::MAX` 或 `Option` 被压平后变成零。

### 分区数与“目标大小”经 `Option` 对交接

`build_ivf_params` 收到 `num_partitions`、`target_partition_size`、`sample_rate`、`max_iterations`。它用四分支中的前三支工作：`(Some(n), _)` → `new(n as usize)`；`(None, Some(t))` → `with_target_partition_size(t as usize)`；`(None, None)` → `default()`。注意第一个模式的下划线：即使同时调用 `.num_partitions(64).target_partition_size(128)`，当前 build 也优先保留 explicit n，不拒绝、不把这两个数字一起交给内核，更不按 64×128 算数据量。另一条边界是只指定目标大小，本仓不一律写成“先查输入行数再除 t 取整”；调用的是 `with_target_partition_size`，具体如何从输入规模和目标推导最终分区由 Lance 控制。

<figure class="wiki-viz" data-viz="lancedb-ivf-target-state" data-kind="state-diff" data-title="同一条 20480 行输入：显式分区与目标大小的交接差异"></figure>

## 怎么实现的

### 从公共构造方法写入各个具体族

`impl_ivf_params_setter!` 给一列 builder 提供同名的 `num_partitions`、`sample_rate`、`max_iterations`、`target_partition_size` 链式方法。每个方法返回 `Self`，只对 builder 相应字段赋值。使用宏是为了在几个参数槽位相同或相似的字段上复用写法；每个族的实际字段构造和 `Default` 仍是分别定义的。`IvfHnswSq` 的样本率不仅写到 IVF，本地在构建 SQ 参数时还将其交给 `SQBuildParams`，其他族按各自路径解释这个字段。公共 setter 的存在不等于将图半径、PQ 位数或 IVF 设置混进一个所有族共用的 struct。

### `distance_type` 是显式请求，也是不匹配的边界

默认 L2；`distance_type` 可在每个这些向量 builder 上改值。`make_index_params` 把距离送入 `VectorIndexParams::with_ivf_flat_params`、`with_ivf_sq_params`、`with_ivf_pq_params`、`with_ivf_rq_params`、`with_ivf_hnsw_*` 的对应路径。距离类型的方法说明强调同用于训练和检索时必须匹配，错误匹配可能导致不准确的检索结果。原因是质心按指定相似性组织，若编码学习或查询排序换了意义，候选可能未按检索目标集合选出；但具体误差幅度未知，也非调用任何距离都会返回一样召回概率。改回训练时距离或重建索引是保留该匹配关系的方法，不能仅改查询端距离字段、便承诺 ANN 结果正确。

<figure class="wiki-viz" data-viz="lancedb-ivf-partition-curve" data-kind="curve-plot" data-title="固定行数时分区数与单分区规模的示意关系，内嵌参数选择"></figure>

### 七个构建器的 IVF 参数都汇入同一个适配帮手

`make_index_params` 对 Flat、SQ、PQ、RQ 三个 IVF 基型以及 PQ/SQ/Flat 三个 HNSW 族，在各自字段类型校验后读取它们的 IVF 槽位，再交给 `build_ivf_params`。例如 Flat 使用同一个 IVF 参数对象来拼出带 raw 的 `VectorIndexParams`；SQ 另构造量化参数；PQ 和 HQ（此为口述）并不会被略去 IVF 参数。对 IVF-HNSW 三族，适配层多做图构建器，并且只有在有需要时再构建其他层次。读数配对要数实际调用，不能把不同家族共用的 helper 当上限仅支持的族数。

这不是 one-time 训练发生在 Lancedb 的 builder 里：builder 已准备了一份具体参数，`dataset.create_index_builder(...).train(...)` 才让 Lance 执行构建；这里的 `.execute_async` 后台任务已经拥有准备好的输入，而不是让用户在后台继续改父对象的字段。成功结果由 Lance 的 `ivf_model` 等元数据能读回；测试 `test_ivf_pq_uses_default_partition_size_for_num_partitions` 通过打开已构建模型读取 `num_partitions()`，印证其是可观察的训练产物性质，不是代码中的 equals on builder。

### 迭代次数用于什么，在哪里出现

宏的文档描述 `max_iterations` 是 k-means 最大次数。适配 Flat、SQ、RQ、HNSW 的 IVF 参数时按同一字段传入；PQ 族另将该值赋给 `PQBuildParams.max_iters`（是量化拟合的另一次交接）。不能简单概括成“这个字段只影响 IVF”或“永远都跑满 50 次”。在测试与本仓接口之外，不估计该次运行的迭代次数，需看内核的报告或模型训练情况。对最终数据分区数的关系，也不能把某次未收敛当 Hypothesis 自动验证，此页未打开 Lance 训练内部。

### 一个明确值优先，目标大小仍留在请求对象

四分支中的第一分支优先读 `Some(n)`，因此 Flat 或 PQ 可以同时记住 `num_partitions(64)` 和 `target_partition_size(256)`，但传给 Lance 的主要分区选择仍是固定 n。验证两种输入互为替代，应给 builder 加 `debug()` 或在适配结果比较 Lance params，别只读取 `Debug` 格式化结果宣称底层相同。仅填 `num_partitions`，对象 `target_partition_size` 是 None，只填目标大小则两者形成相反填值，均空走 default。文档中的“目标大小控制搜索与精度的权衡”要保留为设计说明，不能执为“每个最终分区务必等于该值”的数学定理。

## 一次操作里数据怎么变

开始时，行数据是一个向量列和若干伴随列，builder 保存参数，既不造出分区也不计算质心。准备阶段根据字段和 `Index` 变体构造 Lance 的 IVF 参数，然后交给后端 `train`。在训练阶段，参数成为后端建模输入；完成后，描述中可能出现分区模型的统计信息和索引文件。新的 `dataset.update` 只记录这次构建发布，构造器槽位不随每一行复制，也不写入一次持久化的“用户曾把自动设为目标大小”的开关。

用具体数字理解：只在默认 Flat builder 上调用 `.target_partition_size(1024)`，当前 build 会构造 `with_target_partition_size(1024)`。如果该后端路线把 20480 行按目标余度组织为最终 20 个分区，这是该固定例子的后验模型，不是任何样数或分布下都有的保证。另将 `.num_partitions(20)` 用在相同规模，直接下达的是目标二十个分区，最终质心数量由后端训练契约兑现。两种策略可用相同结果数作说明，但内存布局、样本、分区规模及总检索代价仍受数据分布与训练路线影响。“由大变小”和“先由小区到大”来自不同方向输入；只有知道哪个构建器方法被读时才可解释。

实际查询经历 `configure_scanner` 在租 `Scanner` 上设置近邻检索、候选上限等字段，与 build-time 参数不是同一个生命周期。若之前在训练参数上调大样本率，不会直接改变未来 queries 的 nprobes；如果查询的 candidate 上限过大可能截去额外召回，这属于另一个旋钮。一次正常 ANN 操作需要核对 `index_stats` 的 `num_indexed_rows` 与覆盖范围；索引最终存在，不等于这次准备写入的所有向量都即时涵盖，后续写可能需要调用维护。本页随附场景从训练表上的参数解释，不暗示调整采样率会让已发布索引自动重训。

## 关键取舍

分区设计是在粗召回与本地计算之间交换：小规模分区内扫描较短，但需要管理较多质心并在同一探查预算下比较较多分区，广覆盖与否取决于探查数、距离结构和数据。k-means 采样提高可增加训练代表性，同时可能增加使用的训练向量和算量；降低可能省训练，但不能只凭参数推定质量。迭代上限是针对可能慢收敛情形的护栏，收敛较早时并非值得人为追求更大的数字。目标大小的好处是把“期望的每区行数”带入参数面，不过按当前适配规则，有显式分区数时目标槽不参与选择。先写出两个合理的假设可能比只看见其中一个参数更稳妥。

## 边界与常见误解

- 仅看 Python / Rust 的 `num_partitions()` 参数，不能证明本仓已做 `sqrt(行数)` 或 `ceil(行数/size)`；平方根来自 builder 的文档约定。本地 helper 见到的 final default 由 Lance 决定。单页公式示例不是实现的精确算法，相关行为以本仓已准备参数与可回读统计为准。
- `target_partition_size(1024)` 不是承诺所有真实分区都恰好容纳 1024 行，也不承诺自动缩减一切稀疏或不均匀分区；后端聚类受向量相似性与训练方式限制，不应按行号固定切片模拟。
- `num_partitions` 可大于可承载模型的数量，本仓传递多少不意味着 Lance 总会产出多于数据量的不同质心；这里也没有声称负数或零必定在哪一层报错。不要编造本仓对零大小、零分区或位宽越界的完备检查表。
- `sample_rate` 是相对 n 的采样率文档定义，不是固定总采样数，大表下 `256 × num_partitions` 未必可用，具体饱和规则不在这一层。`max_iterations` 是上限，不是最小迭代数或可重复固定耗时。
- 该参数面是构建时的设置；查询的 `nprobes`、`ef`、`search_effort` 等是执行时设置。把它们写入 builder 会编译失败或属于误用，不能用“训练/搜索共用一个数字”解释。用法示例中的已演展索引也不代表 L2 以外距离都自动相同。
- 一键切换算法枚举不等于现有索引被参数修改：普通创建按本次参数重建，`exist_ok` 与已有记录名相碰时可能直接保持旧索引。未训练向量索引是否适合管路是独立场景，不能因文档的 `train(false)` 示例适用于标量就把它推广给向量。

## 源码落点

- [IVF 参数设置与构建器类型](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/index/vector.rs)：`impl_ivf_params_setter`、`IvfFlatIndexBuilder`、`IvfSqIndexBuilder`、`IvfPqIndexBuilder`、`IvfRqIndexBuilder`、`IvfHnswPqIndexBuilder`、`IvfHnswSqIndexBuilder`、`IvfHnswFlatIndexBuilder`。
- [适配与实测回归](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/create_index.rs)：`build_ivf_params`、`make_index_params`、`test_ivf_pq_uses_default_partition_size_for_num_partitions`。
- [查询阶段准确定位](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/query.rs)：`configure_scanner` 中与构建参数分开的近邻检索设置。

## 参考

- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)
- [Lance 源码仓库](https://github.com/lance-format/lance)：`IvfBuildParams` 及其默认、分区估计与训练细节，超越前述调用点后不在本仓可见。

## 与主核 / AI 的关系

向量搜索在 AI 工程中既是召回工具也是资源消耗点。给收益与成本设旋钮时，要区分表规模、每列维度、真实数据分布、硬件和查询负载；参数选项只部分支撑这些测量，不能脱离一个基准用某张推荐参数表替代本系统的测量。让工程师改分区、再初始化候选或小步调整迭代，同时保留原始请求和发布版本的可比条件，才便于分析召回损失发生在训练、候选选择或覆盖不足哪一层。主核的索引适配也应以显式等价的“选择策略、编排请求、交给训练”为界，不让外层假装解决内核的稀疏分区、并行建模和故障恢复。AI 应用处理文档嵌入时不要以分团大小代表内容质量；相似度训练某一列，并不能消除另一列索引模型缺失、文本检索分词或向量维度不匹配这些不同的问题。
