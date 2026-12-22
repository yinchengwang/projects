---
project: lancedb
feature: ivf-hnsw-combinations
title: HNSW 组合索引：分区内图导航与三种向量表示的叠加
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/index/vector.rs
    symbols: [IvfHnswPqIndexBuilder, IvfHnswSqIndexBuilder, IvfHnswFlatIndexBuilder, impl_hnsw_params_setter]
  - path: rust/lancedb/src/table/create_index.rs
    symbols: [make_index_params, test_create_index_ivf_hnsw_flat]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [create_index_async]
  - path: rust/lancedb/src/table/query.rs
    symbols: [normalized_l2_ann_indices]
---

# HNSW 组合索引：分区内图导航与三种向量表示的叠加

## 先讲个场景

团队想从 IVF Flat 改用图导航，又要限制字节占用。调用 `IvfHnswFlatIndexBuilder::default()`、`IvfHnswSqIndexBuilder::default()` 或 `IvfHnswPqIndexBuilder::default()` 都能构造出一份索引请求，但若把三者叫作“独立 HNSW 的三个版本”，就会理解错：本仓的文档描述先按 IVF 分区，再在每个分区内建图。相同的数据也不承诺三条路线占用、召回或延迟一样。开发阶段可能希望先选择能保留原始向量的组合，再试用压缩；上线须核对目标产品是否接受这族索引。尤其 remote 路径直接拒绝 `IvfHnswPq`，而 native 的 `make_index_params` 有这个分支。先区分产品与后端，再选组合，才不会把本地能编译理解成远程一定可建。三族都在同一个创建请求入口出现，但入口能表达它，只说明编程接口有这个选项；是否适合当前的数据，需要读回索引信息并在相同查询条件下对比。若准备从一种编码迁移到另一种，旧的索引不会因为改了默认值或增加压缩参数就自动换成新方案，应明确用新索引配置创建并检查结果。

<figure class="wiki-viz" data-viz="lancedb-hnsw-two-axes" data-kind="arch-layers" data-title="IVF 分区、HNSW 图和三种量化层的职责"></figure>

## 一句话职责

三个 `Index::IvfHnsw*` 变体把 IVF、分区内图的导航参数，以及 Flat、SQ 或 PQ 向量表示拼起来，交给 Lance 构建器；图搜索和量化映射由依赖完成。

三份构建器彼此没有通过一个有约束的公共基类继承，它们各自有字段和 Default，但参数的组织相似。Flat 的原始向量、SQ 的八位整数表示和 PQ 的子向量编码分别占不同的参数面，约束与问题也不能混为一谈。三个构建器还共享迭代上限字段，但量化层的读取并不相等：Flat 和 SQ 的量化参数主体是默认值加部分覆盖，PQ 才对段数和位宽另加必要的处理。把这些声明连起来读，可以核对一个配置选项是否真的被这个族消费，也能避免把其他族的字段当成本族能力。下面用三者都有的配置引出实现，而非把三个不同后端实现压成同一篇算法说明。

## 机制是什么

### 组合名里有两层，不是“HNSW 或 PQ 二选一”

图上在分区内，并不代表查第一遍就能找到最近向量。`IvfHnswPqIndexBuilder` 的文档写，分区质心先用 IVF 选出来，再在每一分区用 HNSW 图快速找最接近的向量，PQ 用于压缩向量。`IvfHnswSqIndexBuilder` 保留这份图的接口，SQ 文档描述每条分量映射到一个八位整数、相对 `float32` 四倍压缩；`IvfHnswFlatIndexBuilder` 的文档强调 raw 向量，没有量化编码这一层。三族的方法名是 `IvfHnsw*`，不提供名为 `Index::Hnsw` 的第四变体。前两个名字的构建器仍保留 IVF 字段与分区默认槽，并没有改成按整表统一构图。

### Flat、SQ 接收同一批标量与图参数，剩余交给内核

在 `make_index_params` 中，Flat 与 SQ 走同形的 `build_ivf_params` 和 `HnswBuildParams::default().num_edges(...).ef_construction(...)`。区别是 Flat 使用 `VectorIndexParams::ivf_hnsw`，SQ 先构造 `SQBuildParams { sample_rate: index.sample_rate as usize, ..Default::default() }` 再送进 `with_ivf_hnsw_sq_params`。SQ 结构上还有针对位宽选项的 TODO；因此不能用上面的 PQ helper 思路，向此 SQ 文档化只取 8 位的族传别的位宽。SQ 对 `sample_rate` 确有一份量化参数字段，既送 IVF 又送 SQ；在 Flat 此名字只在 IVF 参数上可见。

### 编码层不同，进入构建的路径也不同

PQ 支路先取维度、调用段数推荐和位宽默认，使用 `PQBuildParams::new`，然后把图、IVF、PQ 三个对象送到 `with_ivf_hnsw_pq_params`。SQ 支路没有这段格子划分；Flat 更没有创建量化参数。把三者都看成相同图加“换个压缩”的函数题时，要留意后端收到的参数字段类型不一样，不应宣称同样的 `m` 或 `ef_construction` 会恰好对应相同的图或同等召回。`m` 与 `ef_construction` 的源码文档分别讲邻接数量与构造候选的预算；对图效果和构建速度的说明是设计方向，并不等于本仓有一个图探索实现可直接用来计步。

<figure class="wiki-viz" data-viz="lancedb-hnsw-payload-diff" data-kind="state-diff" data-title="三种 IVF-HNSW 请求的相同槽位与编码变化"></figure>

## 数据结构长什么样

### 三个结构体都存构建请求，不存图的实现

`IvfHnswFlatIndexBuilder` 只保留 IVF 和 HNSW 两段。它的 `distance_type` 序列化名为 `metric_type`，默认 L2；`num_partitions` 和 `target_partition_size` 为可空的槽，`sample_rate`、`max_iterations` 默认 256 和 50；`m`、`ef_construction` 是带默认 20 和 300 的直接整数。`IvfHnswSqIndexBuilder` 在这两段上没有再增加一个 SQ 位宽字段，结构体的注释位置指出了将来若要增加才留的 TODO。实际传入 SQ 的参数多为默认加样本率的局部覆盖。`IvfHnswPqIndexBuilder` 则在两段参数后另加 `num_sub_vectors` 和 `num_bits` 两个 `Option<u32>`，缺省都不是已经计算的段数。

### 图层和图参数是两个时刻

`HnswBuildParams` 是后端创建者能读取的参数对象，其中 m 与建图期候选上限通过 setter 设置。LanceDB 没有在 Rust 构建器里读取数据行来填充邻接表；创建索引时递交的是边数量、候选预算及分区、编码等配置。从 `HnswBuildParams::default()`、`num_edges`、`ef_construction` 调用可以核对参数适配，但不能在这里看到节点分层或随机决定。PQ 的码本训练、SQ 的量化范围与八位表示、分区内索引文件排布，都由仓外依赖负责。该图把它们放在三层解释，并不表示本地 builder 持有一份内存图对象再调用加边方法。若要查哪份图被查询时选中，接口是 `list_indices`、索引信息和 `index_stats`，而非读取构建器作为持久模型。

### 远程包装只发它接受的组合

`remote/table.rs` 的 `create_index_async` 收到一个 `Index::IvfHnswSq` 或 `IvfHnswFlat` 时分别取 `IVF_HNSW_SQ` 或 `IVF_HNSW_FLAT`，把序列化参数复制到 JSON 请求中，再 `post` 到 `/v1/table/{identifier}/create_index/`。PQ 分支直接返回 `Error::NotSupported`，提示改用 SQ；这不是网络失败后才被远端拒绝。即使本地是同一种 `create_index` API，也必须区分 transport 分支。这里只确认客户端发送或拒绝及 native 的构造路线，不推断 enterprise 服务端存储图、量化器或索引发布的细节。用户如果从远端请求转为本机执行，将遇到不同接受范围，甚至同类操作会走不同请求体；诊断时优先确认连接类型，免把已明确的客户端拒绝误读成服务端容量故障。在本地使用 Flat 时，`prepare_index` 会把它识别为向量索引，适配后同样走版本发布的原生构建流程，并非绕过向量索引规则的标量兜底。代码中的名字与请求体承载不同的层，查询误删或错选时，要从类型、编码、距离和连接这些层次逐步排除。

<figure class="wiki-viz" data-viz="lancedb-hnsw-native-remote-route" data-kind="flow-chart" data-title="本地构建与服务端请求分派；不虚构小数据阈值"></figure>

## 怎么实现的

### 一个 NativeTable 入口接住三份具体请求

`make_index_params` 一一处理三个 `Index` 变体内层 builder：Flat、SQ、PQ 都先做向量类型校验；Flat、SQ 调用公共 IVF 和 HNSW 构造帮手，PQ 另外计算 PQ 参数。实际分支顺序让每份数据以明确的 `Box<dyn lance::index::IndexParams>` 出仓，但原生构建终归交给 `build_index` 中的 `dataset.create_index_builder`，由 `.train(opts.train)` 决定这次是否走训练路线。构建调用前外层准备的是请求和目标列；索引文件、邻接表、模型字典由依赖处理，原生入口承担传参和版本发布交接。

### 网络端要有显式映射，不证明服务端支持

源码中的 wire 类型名 `IVF_HNSW_SQ` 与 `IVF_HNSW_FLAT` 的确会被发送；`serde_json::to_value` 成功也不代表被目标服务实现。因此可以用客户端证据确认发送的是哪种族。对于 `IvfHnswPq`，这里的错误文案包含 “not supported in LanceDB Enterprise”，已明确到这一客户端的 enterprise 接口。若换用嵌入的 NativeTable，按上面的适配器路线 `with_ivf_hnsw_pq_params` 存在并交予依赖；没有理由把默认的嵌入能力说成只有两种。部署配置上若会经由远端连接，应在应用层先固定可支持的族，避免同一查询模型在某些部署因指标路线变化而报错。

### 查询端仍有自己的设置，不复制构建器字段

查询包装中 `normalized_l2_ann_indices` 枚举 ANN 执行计划，按索引类型设一个集合：这里包含 `IvfHnswPq` 与 `IvfHnswSq`，同时还包括 IVF 的 PQ/SQ/RQ，而 Flat 不在此集合。上方注释给出原因：余弦的 PQ/SQ/RQ 索引把向量归一化，在内核里用平方 L2；它保留排序但平方 L2 与余弦距离之间有两倍关系，Flat 的余弦索引直接计算。结果经 `normalize_ann_branches` 换回公开的余弦尺度，处理普通扫描和范围边界。这个集合并非原生支持矩阵：NativeTable 的 `make_index_params` 仍有 Flat 分支。这个条件并不表示本仓查询在逐点计算余弦，也不是每次查询选择图算法的证据；指针只负责包装控制流，实际计算由依赖承担。

### 图像导航和向量表示要通过读回结果区分

建图族创建完后，测试 `test_create_index_ivf_hnsw_flat` 在 16 维、512 条固定列表输入的表上构建默认 Flat 图索引，检查 `list_indices` 返回 `IndexType::IvfHnswFlat`、列是 `embeddings`，同时验证 `num_indexed_rows=512`、未索引 0 与 L2。它说明本仓将这个构建请求具体提交并发布，而且该例中索引报告覆盖全表；它不是 PQ 或 SQ 的通用召回精度基准。另有 SQ 与 PQ 的 `test_create_index_*` 分支走对应构造，揭示本地 builder 与训练器能协同把模型登记。但这些检查最多证明拥有这种能力与这个已知样例，不证明任意数据量下图会被建成多层的完整连接。

### 拒绝、过小数据与“退化”是三件事

远端 client 对 PQ 明确在请求前拒绝；Native 的 `make_index_params` 没有 HNSW 特有的最少行数分支。选错一个标量数据列通常会先在字段支持检查被拒；HNSW 内层部分参数长度或大小的训练固定约束在 Lance，不会从本地 builder 默认值推导。小表也可能训练出稀疏或浅图，或在依赖中有专门行为，但不能由“节点数量不足”的常识写出一个源码不存在的阈值和自动回退。只观察到“可以创建”时，仍须验证查询结果、候选覆盖与耗时；平坦索引可能更适合小规模精确基线，这是实验决策，不是此处强制的降级分支。

## 一次操作里数据怎么变

一开始，数据表保存原始向量列以及附属列。选好索引族并写入参数，只是把请求对象从桌面挂件变为一份提交；接下来 `prepare_index` 校验列和配置，`make_index_params` 从类型补全字段维度与默认值，再转为 Lance 的参数封装。若是 PQ，额外准备编码段与位；若是 SQ，另给量化参数留样本率；若是 Flat，后端拿到的是未经量化的表示指定。这里的差别只解释请求结构，并不代表它已经建好了每分区的邻接图或循环更新的模型资产。

Native 的 `build_index` 随后创建 Lance index builder 并等待训练和发布。数据行不复制进本层结构体；训练过程由内核分配输入、拟合分区和编码、组织图并写入依存资产。成功之后外层更新 dataset 对象并刷新可维护索引，`list_indices` 可以看到具体的索引类型，`index_stats` 可检验覆盖。以 Flat 的已有测试为例，准备 512 条之后读回是索引覆盖 512 条；换为 PQ 也是读回已训练设施，但没有证据把本例的 512 映射为所有约束。修改原表之后，统计也许会显示新增未索引行；索引对象并不因为用户再次构造一个不同的 builder 就自动被更新或 relocated。

查询方面，Rust `configure_scanner` 设好的候选数和查询参数之后交给原生计划；包装在 ANN 子树周围读取的是检索计划与结果。对 SQ 或 PQ 的 cosine 分支，当计划参数为 Cosine 且索引类型在集合中，其距离输出经过归一化转换。Flat 的 cosine 在图里仍可以走向量索引，只是没有经过上述归一化的分支；不能用这条差异给整族贴上统一距离定义。查询结果出来之后做精度验证，同时旁听调用返回的索引候选和最终完整排序；仅看 `index_stats` 的零行未覆盖并不能替代召回测量。所有这些变化描述的是配置、请求、请求交接和查询结果解释，非属于本仓的图训练运行流程。

## 关键取舍

图像导航和量化负责不同的事：常用的图出路径可在局部快速逼近相似邻居，但图边的保留并不替代向量本身；量化降低存储同时有信息损失。Flat 的文档自称是在该族中召回最高、占用图这一侧的更多内存和磁盘，SQ 与 PQ 在编码中做压缩。它没有提供同等数据上固定的精度顺序、存储比例或延迟表；PQ 的子向量数、位数和码本，SQ 的八位表示，图的边数与构建候选，还会影响各自边界。三族共有一个名词只能帮助分层，不能帮工程师免去实验。

本仓不自动替你安排全部参数。要在内存预算下比较组合，应固定距离、同一数据/查询、相似检索预算和同类衡量口径，读回最终索引类型，分别量磁盘、内存、召回和 P95；再决定是不是用压缩而非原始向量。SQ 和 PQ 的 cosine 节点可能返回平方 L2 的尺度，如果业务把返回值阈值固定为普通余弦距离，还得核对外部公开归一化后的语义，不要直接拿内层值比较。这样的算法尺度处理是 `normalized_l2_ann_indices` 在查询包装的职责，不是必须由应用每次手写，但它也不说明所有远程或不同版本都能照搬。

成本也不止在创建时。建图需要足够规模让近邻导航有结构，小数据可能只是短图，搜索得出正确结果也更容易靠扫描；换族、换图邻接数意味着新索引请求。称谓可读、可编译、有索引覆盖统计都只是不同层次的保证。需要可靠时，应同时验证配对的产品路线、构建回执、查询语义和实测指标。

## 边界与常见误解

- 不是全局 HNSW 加 LVF 分区。文档明确每分区建 HNSW，不能把 HNSW 向所有表行直接建完再分区视作同一算法。
- 不是三种后端都自动退化。本仓只有参数校验和调用路线，Lance 的节点阈值、图分层和搜索策略不在仓内，不能编造少于若干条时怎样。
- 不是三组合在所有部署都可用。remote `create_index_async` 对 `IvfHnswPq` 明确拒绝、建议 SQ；Native 的适配实现支持该分支，仍需后端的训练和参数规则允许。
  - 不是每族都能直接设任意量化位宽。SQ 没有在 Rust 构建器给出独立位数字段，PQ 的两个 Option 可填值但要遵守后端规则；Flat 不给这两个压缩槽，并不表示它的原始路径不需要根据数据类型选择距离。
- 不是 SQ 和 PQ 的召回或压缩都确定。默认值与文档给出取向，不是精确内存、压缩倍率、每次访问距离的实测代数值；查表和重建等实现不在本页核实。它们也没有暴露与 Flat 同等的原始精度证据，必须用真实数据与目标查询测。
- 不是 HNSW Flat 或 SQ 必进 `normalized_l2_ann_indices` 集合。该集合中列有 HNSW-PQ、HNSW-SQ、PQ、SQ、RQ；Flat 不列入。要连同计划 metric 正好为 Cosine 一起读，不能扩张成所有距离的通用处理。

## 源码落点

- [三族的构建器、参数与设计说明](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/index/vector.rs)：`IvfHnswPqIndexBuilder`、`IvfHnswSqIndexBuilder`、`IvfHnswFlatIndexBuilder`、`impl_hnsw_params_setter`。
- [原生请求组装与 Flat 回归](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/create_index.rs)：`make_index_params`、`test_create_index_ivf_hnsw_flat`。
- [远程请求分派与拒绝](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/remote/table.rs)：`create_index_async`。
- [余弦 ANN 输出的包装语义](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/query.rs)：`normalized_l2_ann_indices`。

## 参考

- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)，本页只据工作区可读源码描述本仓构建器、请求分派和结果包装。
- [Lance 源码仓库](https://github.com/lance-format/lance)：分区训练与 HNSW 图、量化实现的依赖边界，本页不代其作出内存与误差承诺。
- [IVF 构建器参数](f42-ivf-builder-parameters.md)与 [PQ 参数与子向量数建议](f43-pq-subvector-defaults.md)：分区和压缩参数的详细交接。

## 与主核 / AI 的关系

AI 检索常用的嵌入存储既要快应答也要控制规模。此组合让我们把“访问结构”和“向量表示”分开测，而不是用一个向量索引名遮住误差来源。对主核式检索架构，可从它得到一种分工：外层描述哪类候选、预计预算与指标，内核承担训练和遍历；包装层只做自己确知的事，例如归一化转换和产品拒绝。智能体的记忆也不该凭一个索引名就决定永久存留：召回下限、空间预算和重建成本，都要在具体任务里练习小样本基线后再扩展。
