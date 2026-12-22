---
project: lancedb
feature: pq-subvector-defaults
title: PQ 参数与子向量数建议：缺省的段数与位宽怎样进入构建请求
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/index/vector.rs
    symbols: [IvfPqIndexBuilder, IvfHnswPqIndexBuilder, impl_pq_params_setter, suggested_num_sub_vectors, IvfRqIndexBuilder]
  - path: rust/lancedb/src/table/create_index.rs
    symbols: [get_num_sub_vectors, get_vector_dimension, make_index_params]
  - path: rust/lancedb/src/utils/mod.rs
    symbols: [supported_vector_data_type]
---

# PQ 参数与子向量数建议：缺省的段数与位宽怎样进入构建请求

## 先讲个场景

工程师为一份带固定默认路径的训练请求设置 IVF-PQ，只想改变编码的位数，便写 `IvfPqIndexBuilder::default().num_bits(4)`。这份请求在 Rust 里可以正常构造，也的确带着两个完全不同的空槽：`num_sub_vectors` 和 `num_bits`。编码段数没有在调用 setter 的那一行算出，等子向量到达 `make_index_params`，才会取字段维度并调用 `get_num_sub_vectors`，然后与位宽一起交给 `PQBuildParams::new`。同一件事在 `Index::Auto` 路线也会发生，但 Auto 不先实例化一个带用户槽位的 `IvfPqIndexBuilder`，而是自己构造默认 IVF 与 PQ 两份参数。想由环境自动推断，需要先确认选择的路线；如果是在代码中显式指定，必须核对下面这份请求对象。

<div>场景需要的是一份交接图，不是一次压缩比保证：64 维可以走到 4 个段，24 维走到 3 个段；若把后者的位宽声明确设为 4，适配器会把自动段数提高到 4。工程师应当知道哪个数由源码决定、哪个数由用户在显式槽位给定，以及后续量化的实际损失还要另行实测。</div>

<figure class="wiki-viz" data-viz="lancedb-pq-request-slots" data-kind="struct-layout" data-title="PQ 请求对象：空槽与后填充的模型输入"></figure>

## 一句话职责

`impl_pq_params_setter!` 给 PQ 构建器设置 `num_sub_vectors` 与 `num_bits`；`suggested_num_sub_vectors` 按维度给初值，`get_num_sub_vectors` 处理显式值与 4 位时的偶数约束；本地适配合成 Lance 参数对象，训练与码本的实现由依赖交付。

## 机制是什么

### 两条路线汇到同一种后端输入

`IvfPqIndexBuilder` 与 `IvfHnswPqIndexBuilder` 都通过 `impl_pq_params_setter!` 获得同名方法。它们在 `make_index_params` 里分别走 `with_ivf_pq_params` 和 `with_ivf_hnsw_pq_params`，计算段数后创建 `PQBuildParams`。前者还把 `max_iterations` 写入 `pq_params.max_iters`。后者在量化参数之外先构造 `HnswBuildParams`，不是把更多段数图邻居或把更多位当作图邻居。`Index::Auto` 的向量分支直接取一个默认 IVF、默认段计算和 8 位，不走这些用户 builder 参数。因而“自动建索引会自动选 PQ”不等于所有索引都使用它。

### 维度是 Arrow 语义的结构信息

`get_vector_dimension` 优先读取 `FixedSizeList(_, n)` 的长度，其它形状尝试 `infer_vector_dim`。前一步不是数出每行非空元素的数量，而是读类型的定长维度。固定维度很小、数值里有零或有重复列值，都不意味着要缩小所述维度。在支持检查中，`supported_vector_data_type` 允许固定长度的浮点和 UInt8 内层，也允许递归检查 List。判断段建议与判断最终能够构建是不同检查，本页不把类型接受扩展成所有后端配置都可以训练。对用户能确定的是读取列字段、决定维度；常见嵌入向量通常按模型的维度对齐。

### 建议不是量化后的码长

`suggested_num_sub_vectors` 是确定的整数步骤，先想十六能不能整除，再想八能不能整除。文档用 8 或 16 个数一段说明对 SIMD 的取向；这里返回的数字是每段维数对应的份数。取 128 维作为说明例子，它返回 8，每份对应 16 个维度。它是建议的子向量份数，不表示某种量化确实输出 16 份；也不等于提供 16 个 PQ 字段。函数只返回数字，不计算训练字典、码表或大量向量的重构误差。返回 1 是建议算法在两种整除条件均未满足时的兜底，并由该函数发出警告；调用者仍可显式设置其他份数。

<figure class="wiki-viz" data-viz="lancedb-pq-code-tradeoff" data-kind="curve-plot" data-title="PQ 码长与重构误差示意图：控拖看模型与源码边界"></figure>

### 八位才是普通缺省，四位有单独的偶数规则

`get_num_sub_vectors` 首先短路到 `provided`，因此显式传入的值不被 16、8、位宽或偶数条件更改；这条路径甚至不负责先调用建议函数。未填段数时，先得 suggested，再测试“位宽是否 Some 且等于 4”以及建议的 `is_multiple_of(2)`。只有两个同时成立才加一。对于 24 维，建议 3，采用 Some(4) 后升成 4；64 维 unchanged，其建议是偶数。对于 96 维，建议 6，也不加一。位宽 None、Some(8)、Some(5)都不是这个条件和 4 相等的分支，按代码原样传建议。None 位宽是因为随后常规调用使用 unwrap_or(8)，不是在本函数统一默认成 8。

### 精确定义“实际发给后端”的两份输入

普通 IVF-PQ 明确有维度、用户提供的两个槽和随后构造的位宽；`Index::Auto` 给定 default IVF、自己计算段数与 8。普通路径用 `PQBuildParams::new(num_sub_vectors as usize, num_bits)` 生成对象，HNSW-PQ 同样走 new，然后拼进各自参数对象。把 24 写成半段、或把总码长替代每段位数，都不是本仓的构造行为。位数错填的后果在本仓可见的是请求值不同；后端是否因特定组合拒绝、如何排布码字和学习字典、某些矩阵形状怎样实现偶数约束，不从这里推断。尤其“有偶数需求”与“所有情形都能直接保证偶数”是两句话。

## 数据结构长什么样

### 请求对象一次存下两类旋钮

以 `IvfPqIndexBuilder` 为例，源码的字段顺序是 `distance_type`、`num_partitions`、`sample_rate`、`max_iterations`、`target_partition_size`，随后才是 `num_sub_vectors: Option<u32>` 与被 serde 命名为 `num_bits` 的可选字段。段和位的槽位带 `skip_serializing_if = "Option::is_none"`，所以默认对象的序列化表达不要求留下两个“0”值。`Default` 中两者确实都是 `None`，而距离默认 L2、样本率 256、迭代上限 50；距离尽管是结构体字段，其 JSON 名称改为 `metric_type`。这它是构造请求的参数对象，此时没有模型权重、分区码字或表行数据。

`IvfHnswPqIndexBuilder` 同样保留上述 IVF 字段及两个 PQ 槽，中间另有直接值 `m`、`ef_construction`，默认 20、300。它持有的是图构建参数，和两个量化槽相邻却没有共用同一个类型含义。邻接表要由创建索引时交付给 Lance 构造，不由此 setter 在内存中逐步加入链接。这里不给出实际索引文件格式的字节偏移，因为这段字段声明是 Rust 内存布局，没有在此基础上声明紧凑的二进制 ABI。图中把字段分成控制轴、缺省槽和后端输入，是帮助阅读的示意分类。

### 只有四个有效结果要区分

| 用户槽位 | 适配后的构造输入 | 理由 |
| --- | --- | --- |
| num_sub_vectors 未填，bits 未填 | 建议值，8 | 建议运算 → suggested，None 不触发 4 位加一；new 用八 |
| num_sub_vectors 未填，bits 为 4 | 建议值或建议加一，4 | suggested 奇则加一，偶则不增；保留显式四位 |
| num_sub_vectors 已填，bits 未填 | 显式 given，8 | provided 提前返回，后续默认位宽取 8 |
| num_sub_vectors 已填，bits 已填 | 显式 given，用户值 | provided 提前返回，用户数字保持原样 |

这一段关注的是 builder 的配置，并非创建后的模型副本。如果给请求加上图参数，`IvfHnswPqIndexBuilder` 仍会保留段数、位宽和 IVF 数据，另存 `m` 与 `ef_construction`；批训练之后保存的图结构不在这两对象里。

这些是正常 make_index_params 本地读取的字段；此时还不能根据其中的数字就断言最终有一个具有该段数、该编码格式的索引文件。表中保留了显式槽的优先级，也保留了自动整数约束只在一个位宽条件下发生的边界。`IvfRqIndexBuilder` 的 `num_bits` 含义不同，文档写其默认由 Lance 决定，当前说明为 5，1 可作最大压缩。不能将 RQ 的位数转换成 PQ 每段码字，或按上述 helper 处理 None 的 8 来解读 RQ 默认。`num_sub_vectors`、`num_bits` 命名能与 Lance 结构对上，但构造出的 codebook 存储结构在本仓可见部分并没有被展开。

<figure class="wiki-viz" data-viz="lancedb-pq-selection-grid" data-kind="matrix-grid" data-title="段数与位宽的两步选择矩阵：点格看显式值短路"></figure>

## 怎么实现的

### 宏负责链式接口，实际字段独立保存

`impl_pq_params_setter!` 将每个方法写成接收 mut self、替换对应 Option、返回 Self。向量列尚未和 builder 发生接触，因此设置段的时刻不能触发维度推测或校验。`IvfPqIndexBuilder::default()` 只是 Native 行值，从源代码就能确认全是 None。即便用户先把 builder 存成变量，下一次 prepare 拿到当前那份值，没有顶层全局默认段数。同一个宏用于 HNSW-PQ 既能减少重复，又不强迫普通 PQ 构建器出现图方法；方法之后仍分别走不同 route。

### Auto 也复用同一个建议函数

`make_index_params` 先用 `validate_index_type` 检查向量列，再调 `get_vector_dimension(field)`；HNSW-PQ 同样先检查后计算，用两个用户槽传入 `get_num_sub_vectors`，最后取默认 8 并把图参数写进 `HnswBuildParams`。维度来自字段类型，不是扫描行值；若 Arrow 类型中维度信息不可读，推断可能报错。因此建议公式只适用于能取得维度的路径。

### Auto 询问相同 helper，而非使用用户缺省槽的值

打开 `Index::Auto` 的 `match` 分支，向量列先得到 `get_vector_dimension`，再调用 `get_num_sub_vectors(None, dim, None)`，用结果与 8 新建 PQ，并附带 `IvfBuildParams::default()`。160 维按 16 得 10，与手动 builder 使用同一个 helper；但 Auto 没有读取用户的位宽槽。分支之后才构造索引准备对象，不因这个计算就在调用前发布文件或修改 metadata。

### 没有报错不代表精度或后端布局对

代码中有一个错误消息能让数字形状进不来，即字段不被判断为向量；数字或字符串列为向量索引报的是 Schema 类错误。通过后，provided 值原封交出去；没有另一段条件在这些 setter/make_index_params 中检查 0、过大、不能整除或者把泛用的 num_bits 验证成有限集合。不能从本页代码推演一个未展示的拒绝清单。内核可能 checks 训练请求或读取字典时拒绝，是否检查在依赖里不在本页证据里。尤其 20 维、bits=4 的未填段结果会从 suggested one 升二；它仍不能证明两段均匀可分或 SIMD 会用某条指令。

### max_iterations 在交界处不仅仅是 IVF 数字

在 `Index::IvfPq(index)` 分支，helper 先构建 IVF，随后 new PQ，并显式赋值 `pq_params.max_iters = index.max_iterations as usize`。这发生在量化请求对象上，未在 Auto 的这段参数构造中看到同名赋值。若用 12 维到 24 维的观察比较收敛情况未获依据，不能说 PQ 训练一定会多一次或少一次。它是请求上限，后端可能早停；拟合是否收敛、前一次带不带 HNSW 图等，都要到 Lance 的索引实现和观测信息。对调用者而言，关键是实际送入了哪些字段；同一字段在两个族里的意义与写入点不能互相替代。

## 一次操作里数据怎么变

最开始，原始表是 Arrow 列，列有合法固定维度，但还没有 PQ 码本。用 builder 写 `.num_bits(4)` 只把 Some(4) 加入一份 Rust 结构值；`num_sub_vectors` 可以仍为 None。prepare 读取 schema 并把具体压缩请求准备出来。以 24 维为例：建议给 3，get_num_sub_vectors 因四位而返回 4，必须先把两个数字与距离、分区参数一同装入 `VectorIndexParams`。此时记录的是请求，不是已建出的 4 份可复用码字。PQBuildParams::new 若不持训练状态，不能用这几个数字说起训练已完成。

再由 `build_index` 把 prepared 接到 `dataset.create_index_builder`，调用 `.train(opts.train)`。本页的证据到这一项请求交接为止；依赖训练器的实现如何采样、分配每个子向量的聚类、决定最终实际段数与支持的位宽，不在仓内 Lance 内核代码中复核。成功归还后 Native 的 dataset 更新，查询方能够读取索引信息和已保存版本的索引资产。用户下一次设置多一个子向量、另一种位数或者距离参数，若没有替换与重建动作，原来的记录并不因为这个 builder 参数对象改变。若表此前已有同名索引且使用 `exist_ok`，外面还会跳过准备；想比较两种段数方案，应使用可区分名称或明确替换并确认新索引真实建立。

可以用三个简单观察核对这个变化流程。24 维未提供两个槽，预期请求段 3、位 8；24 维 bits 4，预期段 4、位 4；24 维段 5 且 bits 4，预期段 5，因为 provided 提前返回。这里的“预期请求”可用单元测试和结构字段核算，不必启动训练器。一旦真正训练完成，索引中的模型响应、索引字节数和搜索候选效果是另一个观测层，不可据该表理论值或示意图断言。若 optimizer 做搬迁和保养，某些索引数据或引用会变，本页从其参数所有权推导不出任何段数自动重算的结果，须看维护组件具体代码与报告。



## 关键取舍

段数不是越大越好。文档说得直接：更多子向量意味着更少的压缩，默认依据维度除以 16 或 8 给建议，无法被它们整除就退为一段并警告性能可能下降。读者应分开“编码有多少字、每段有多少分量”和“检索要计算多少表项”，单看段数上升就拿线性的内存下降或上升结论，会把码本与索引结构的成本混在一起。本页示意图用固定 D、B、M 表示每个码字 B·M 位，以及每条编码随 M 增大；这是算术和模型，不声称这些曲线是 Lance 的实测。

一套较细的编码通常保留更多子空间结构，但具体误差受各段数据、量化器的映射和每段码本大小影响，不能直接把一个峰谷图当默认配置的比较。建议函数只求一个 SIMD 较友好的分母。如果工程师认为默认不足，可用显式值，但必须了解显式槽会短路偶数调整，即位宽的限制是否在后续被补做仍须验证后续实现。保存一位或四位也不是字面上把每条向量截到一位；此处只能读到的请求值如此，训练和编码的具体行为不在本仓内核。

权衡还涉及选择：更多段在服务相同查询时可能有更长的编码或计算压力，但最终的延迟也受 IVF 探测数、HNSW 构造参数、查询候选与硬件影响。改善量化不会自动提升分区召回，减少编码也不会让本该被过滤除外的候选变得正确。只对量化层调参时，在基准中固定数据、查询集、距离、检索预算和分区设置，一次记录召回与存储再决定是否继续；不要宣称一次跑完所有工况。

## 边界与常见误解

- **“24 维不能整除 16 就取 1”不准确。** 这里 else-if 只要求能被 8 整除，24、40 等可走 dim/8。当位数显式为 4 时，再把奇建议加一，所以 24 维的默认段是 4 而不是 3。
- **“设置四位的自定义段数也自动取偶”不准确。** `get_num_sub_vectors` 在 provided 非空时先返回；偶数调整只对自动建议的局部变体发生。不能把注释迁移成对任意显式输入的无条件保证。
- **“位宽缺省都在这里变成 8”不准确。** 段数 helper 保留 None，普通调用之后 unwrap_or；Auto 直接 8。RQ 的独立位语义是另一条代码路径。
- **“多一段一定少一半字节”不准确。** 每段的码本和元数据也占空间，段数与位数不等于实测索引大小；位宽的收益或代价必须实测。
- **“通过类型检查了，所以任一值和硬件路径都可构建”不准确。** 本页检查并不能替代训练器对配置的最终检查，也不能证明某 SIMD 实现一定被触发。实际后端与硬件行为须另做验证，不能只凭这段数值分支下结论，也不能仅凭用户所填位宽就认定准确度、时延与空间大小。

## 源码落点

- [PQ setter、Builder 与建议函数](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/index/vector.rs)：`impl_pq_params_setter`、`IvfPqIndexBuilder`、`IvfHnswPqIndexBuilder`、`suggested_num_sub_vectors`、`IvfRqIndexBuilder`。
- [维度读取与参数组装](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/create_index.rs)：`get_num_sub_vectors`、`get_vector_dimension`、`make_index_params`。
- [向量列类型支持检查](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/utils/mod.rs)：`supported_vector_data_type`。

## 参考

- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)，本页标识符按工作区源码核实。
- [Lance 源码仓库](https://github.com/lance-format/lance)：`PQBuildParams::new` 与 `PQBuildParams.max_iters` 是交接的依赖对象；本页不虚构其训练算法、查表或误差数值。
- [IVF 构建器参数](f42-ivf-builder-parameters.md)：另一个 IVF 参数面的分区、采样与最大迭代交接，不由本页重复定义。

## 与主核 / AI 的关系

AI 应用中常见的 64、128、256 维嵌入会进入这里；向量数与文本语义是不同事实。可以把建议当作面向硬件的缺省而不是精度测量，把索引成本与检索效果分别测量。对于需要反复生成嵌入的智能应用，稳定的维度能让同一份索引请求重复计算，但保存子向量份数并不能替代原始向量列或新数据写后维护。该机制的用途在于把配置值准确表达出来，不是凭公式承诺长期查询延迟。
