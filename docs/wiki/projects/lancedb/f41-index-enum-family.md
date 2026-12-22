---
project: lancedb
feature: index-enum-family
title: Index 请求枚举与 IndexType 描述枚举：共用入口下的索引家族
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/index.rs
    symbols: [Index, IndexType, IndexBuilder, IndexConfig, AutoIndex, from_description, Display, FromStr]
  - path: rust/lancedb/src/table.rs
    symbols: [create_index, create_index_with_timeout, prepare_index, build_index, list_indices, index_stats]
  - path: rust/lancedb/src/table/create_index.rs
    symbols: [make_index_params, get_index_type_for_field, build_ivf_params, test_create_plugin_index_without_lancedb_type_is_listed_as_custom]
  - path: rust/lancedb/src/index/vector.rs
    symbols: [IvfFlatIndexBuilder, IvfSqIndexBuilder, IvfPqIndexBuilder, IvfRqIndexBuilder, IvfHnswPqIndexBuilder, IvfHnswSqIndexBuilder, IvfHnswFlatIndexBuilder]
  - path: rust/lancedb/src/index/scalar.rs
    symbols: [BTreeIndexBuilder, BitmapIndexBuilder, LabelListIndexBuilder, FmIndexBuilder, ZoneMapIndexBuilder, NGramIndexBuilder, BloomFilterIndexBuilder, RTreeIndexBuilder, FtsIndexBuilder, PluginIndexBuilder]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [create_index_async]
---

# Index 请求枚举与 IndexType 描述枚举：共用入口下的索引家族

## 先讲个场景

同一个建索引任务既要为评分的向量列寻找近似近邻，也要为状态列生成筛选用的结构，还要让备注支持全文查询。如果分别学习三套建表协议，很多创建前检查与发布逻辑就会重复。LanceDB 用 `table.create_index(&["col"], Index::IvfPq(...))` 一类的调用接住这些需求，再由 `IndexBuilder` 取出通用选项和所选变体。它并不意味着每个索引都遵循同一种算法；请求枚举中的变体把构建参数送进适配层，后续各用不同的底层参数结构。表格中的“索引族”讲的是这一层的分类。

<figure class="wiki-viz" data-viz="lancedb-index-family-matrix" data-kind="matrix-grid" data-title="一个请求入口，三族构建器与独立描述类型"></figure>

有一次真实的工作流很能暴露这层拆分：业务收件箱先按不同格式读入文档，模型把每个文档的标题和向量放入同样的 Arrow 批次，同时再有团队把标签或审核状态写进标量列。建索引的人若只写了一个 `Index::BTree`，上面两列都不会自动带向量索引或标签索引；每列要对应自己的 Index 变体。运维在查询说明里看到多个 `ScalarIndexQuery` 或向量节点，仍要从操作者选择的列和类型，才能理解这些节点为何出现。若旧的搜索任务已经能找出全部匹配行，切到另一套索引代理可能会改变检索路径；它未必改善你关心的任务，也不能仅凭“索引已建成”就判定搜索代价统一下降。因此在 AI 数据的教学和接入说明里，请求对象是设计意图，发布后的描述证据才是系统的已知状态。为两者都留下名字、列和参数映射，才可复核“这个索引究竟想做什么”。

## 一句话职责

`Index` 是传入单个索引构建请求的枚举，携带相应具体构建器；`IndexBuilder` 负责列、名称、训练与替换等公共选项的交接。`IndexType` 则是带序列化与展示语义的索引类型标签，除内建类型，还能表示插件名与无法识别的类型。两个枚举不能因为它们都有 `IvfPq` 或 `FTS` 就当作同一套对象。

## 机制是什么

### 从同一个交叉点分流

`Table::create_index` 把列的引用转换成一个 `Vec<String>`，连同完整的 `Index` 交给 `IndexBuilder::new`。三个类别在这一层是数据分支：向量协议的不同距离与量化方案、标量协议的过滤或空间结构、带词的全文协议。通用 builder 可在索引选定后设置 `.train(false)`、`.replace(false)` 或 `.exist_ok(true)`，并不一路写满所有参数。异步调用也在交给后台任务之前完成准备，能这么做的原因是先产出可校验的具体参数。读完这个结构，可以理解为什么新增向量算法的用户主要在构造变体上作选择，而不是新写一遍索引发布过程。

### 有一个“自动”不是第四种索引

`Index::Auto` 没有 `Schema` 作为请求参数，却会从 schema 取到列类型。`AutoIndex::resolve` 是较窄的枚举：向量类型匹配 `IvfPq`，可走 BTree 的标量字段匹配 `BTree`，其余没有建议。实际本地适配既选 Lance 的 `IndexType::Vector` 或 `IndexType::BTree`，也选相应的参数种类。自动是决定机制，不是独立保存在 manifest 中的算法标签，更没有替有特殊格式要求的列自动兜底。例如 JSON 的适合索引方式和不在 `AutoIndex` 中的特殊标量族，都不能从名字猜出来。

## 数据结构长什么样

### `Index`：参数对象由变体携带

向量共有七个变体。`IvfFlat`、`IvfPq`、`IvfSq`、`IvfRq` 装四种 IVF 构建器；其中 Flat 明名近邻使用原始向量，后三种分别是乘积量化、标量量化、`RabitQ`。`IvfHnswPq`、`IvfHnswSq`、`IvfHnswFlat` 装另三种构建器，引入图参数，同时已经包含 IVF。这组结构是三种量化方式各自与 IVF-HNSW 组合，并没有额外再给用户一个 `IvfHnswRq` 变体。讨论 HNSW 时，不能遗漏它在这些内建变体中是 IVF-HNSW，不是脱离分区与量化选择的通用图。

标量固定族为 `BTree`、`Bitmap`、`LabelList`、`Fm`、`ZoneMap`、`NGram`、`BloomFilter`、`RTree`。它们的字段类型和作用分别是：BTree 面向数值、时间、字符串与可支持二进制值；Bitmap 对许多重复值给每值位图，LabelList 在列表列上用位图支持集合谓词；Fm 支持字符串或二进制子串；ZoneMap 用每区的范围摘要跳块；NGram 是文本子串与模式的索引；BloomFilter 跳过肯定不匹配的组；RTree 面向 GeoArrow 的几何求交。这些定位来自类型上的公开文档，不意味着同一 family 的不同列有统一适用性。

`FTS` 单独携带 `FtsIndexBuilder`，在 `scalar.rs` 里从 Lance 的参数类型重导出；它服务 BM25 与分词后的全文匹配，并非对每个字符串无条件接受或用 Fm 相同的子串语义代替。`Plugin(PluginIndexBuilder)` 则把某个插件类型的名字和 JSON 对象作为请求；`PluginIndexBuilder::new` 去掉首尾空白并小写化，不加载也不再注册插件，实际可解析性要由 Lance 认识该名字决定。`Index` 本身不是决定“查询结果在哪个字段”的声明，它只是建索引的选项对象。

### `IndexType`：一个描述侧标签，含别名与未知态

描述侧对向量用 `IvfFlat` 等七个标签，对 BTree、Bitmap、LabelList、Fm、ZoneMap、NGram、BloomFilter、RTree 用八个标量标签，再加 `FTS`，所以本文前面共区分十六个内建标签，另问“自动请求”与插件。它还有 `Custom(String)` 与 `Unknown`。`FromStr` 对识别名先转大写，接受 `IVF_PQ`、`BTREE` 的常规名称和如 `INVERTED`、`LABELLIST`、`FMINDEX`、`ZONE_MAP`、`BLOOMFILTER`、`R_TREE` 等兼容写法；不认识的字符串返回 `Ok(Self::Unknown)`，而不是解析错误。`Display` 输出的是规范大写字样，比如 `BLOOM_FILTER`；`Custom` 原样返回插件报告的名字。

序列化与解析又不完全相同。使用 serde 读取时，已有 `IVF_PQ`、`IVF_HNSW_PQ` 等别名，但 `FromStr` 也覆盖以前的非引号名称，不能把两个入口的别名列表想成可互相替代的，更不宣称任意大小写都可由 serde 接受。`Unknown` 没有这样的 `IVF_PQ` 别名：那只属于 `IvfPq`。`Custom("MinHashLsh")` 与 `Unknown` 的差别是一个已有插件被识别但不在本仓内建列表中，另一个没有足够可识别的插件标签。

<figure class="wiki-viz" data-viz="lancedb-index-family-layers" data-kind="arch-layers" data-title="从 Index 变体到公共选项与具体构建器，再到 Lance"></figure>

### 需求枚举与数据库的粗粒度类型不是一张表

`create_index.rs` 将 Lance 自己的 `IndexType` 从 `lance_index` 引入，与本仓 `crate::index::IndexType` 不是同名事实。这个类型供 `PreparedIndex` 记录给构建器的粗族，向量七族均标 `IndexType::Vector`，BTree 等八个标量按对应枚举名分类，插件是 `IndexType::Scalar`，FTS 则是 `IndexType::Inverted`。真正区分 IVF-HNSW-PQ 与简单 IVF 的，不只那一个 `Vector` 字符串，还有 `IndexParams` 的具体类型和值。这个分层可解释为何“在同一个 create_index 入口”与“每个算法都相同”是两回事。

## 怎么实现的

### 入口不是算法本身，公共选项是另一个壳

同步构造器 `Table::create_index` 与可选超时入口都形成 `IndexBuilder`，传的是原样 `Index` 和列列表。它保存 `replace`、`exist_ok`、`wait_timeout`、`train`、`name`、`progress`。`train` 默认 `true`；表 `default` 的 `replace` 默认为 `true`，与 `exist_ok` 相互牵制，当存在被守卫的名字时，构建不会采用普通的覆盖语义。文档中的未训练示例说明该开关主要给标量场景用，不能把向量结果说成未训练也能直接投入 ANN 检索。`execute` 调用具体表的 `create_index`，`execute_async` 返回 `Job`，完成的是否已可见须等待和核验。

### 先解列与策略，再决定实际交给底层什么

`prepare_index` 取句柄，检查当前数据集可写、列数只能为一、解析目标路径。普通索引走 `resolve_index_field`，FTS 走 `resolve_lance_fts_field_path`；后一条分支还能发现 FTS 列表元素粒度缺少 List 层的错误。字段解析之后，`get_index_type_for_field` 先按 `Index` 变体选择粗类型，`make_index_params` 再取该族的参数。这是相关但分开的两个动作：前者选准备投递给 Lance 的类别，后者包含字段适配、距离映射、采样、PQ 码本位数或 HNSW 图边数等映射。方法的声明顺序不等同于执行顺序；真正调用可在准备阶段中看到先类型、后参数。

### 族的专有参数不会全塞进公共壳

`make_index_params` 接收 `&Field`、`Index` 和粗类型。`Auto` 分支根据向量粗类型做具体选择：向量维度用于取默认子向量量，构造具 `num_sub_vectors` 与八位的 PQ 参数、默认 IVF 参数，并用 L2 组合；标量则构造 `ScalarIndexParams::for_builtin` 的 BTree。内存分配在这里还没被执行。这也不代表自动请求的每个字段都能通过：向量与支持 BTree 的字段外部分支已经在类型判定时返回不支持。

各标量变体以各自的结构构造输出。BTree 查字段支持性；Bitmap 先拒绝整文档 JSON，再验证字段；LabelList 与 Fm 在特定字段支持规则下构造；ZoneMap 采用支持检查，NGram 直接建对应的内置参数对象；BloomFilter 和 RTree 把构建器序列化成 JSON，再 `with_params` 交给 Lance。后者的 `number_of_items` 或 `probability` 并不是 RTree 的参数，别用一个通用 JSON 容器错配索引族。`validate_index_type` 做的是本仓显式支持检查，也太早不能把该层说成全部参数和全部查询能力的预校验。

### 七个向量变体走七种真实组合

`IvfFlat` 用距离类型与 `build_ivf_params` 拼出 `VectorIndexParams::with_ivf_flat_params`。`IvfSq` 传 IVF 参数及按 `sample_rate` 构造的 `SQBuildParams`，再组合为 IVF-SQ。`IvfPq` 额外计算子向量数并构造 `PQBuildParams`，其 `max_iters` 也接收 `max_iterations`；这个映射与 IVF 的 `max_iters` 不是随意合成一个单一数字。`IvfRq` 另用 `RQBuildParams::new` 或默认值，并传距离。它们都经过向量字段类型检查，因此请求枚举的“调用签名统一”并不是每个字段都可以尝试的保证。

三种 IVF-HNSW 变体将 `m` 映射到 `HnswBuildParams::num_edges`，将 `ef_construction` 映射到图构建参数。PQ 版再拼 PQ，SQ 版再拼 SQ，Flat 版调用 `VectorIndexParams::ivf_hnsw`，沿平面向量路线而不加压缩器。参数变化由相应构建器处理；实现的具体图搜索、构建顺序、索引文件布局和训练并行度属于 Lance 依赖，不把参数名扩展成本仓已实现的内核。

### 插件：把“选名字”与“类别的确定性”分开

`Index::Plugin` 在准备阶段只交给 Lance 标量粗类型，并保留插件名与可选参数。测试中的 `NoSuchPlugin` 说明会报找不到对应插件，`ngram` 放在不正确字段上错误来自字段适配，BloomFilter 被传错类型参数也会失败；这些不是 builder 预先执行了所有插件逻辑。额外测试对 `MinHashLSH` 这样的索引建好后，列表给 `IndexType::Custom("MinHashLsh")`，展示保那个由 Lance 给出的名字。字面创建时输入小写规范化和这个读取时的展示不要混同：底层必须真的很懂这个插件，不能自己把 `Unknown` 改成 `Custom` 来假装成功。

<figure class="wiki-viz" data-viz="lancedb-index-family-dispatch" data-kind="flow-chart" data-title="怎样区分已知内建、Custom 与 Unknown，而不是一概拒绝"></figure>

### 从创建参数到 manifest 里的描述

`build_index` 将单列、粗类型和参数交给 `dataset.create_index_builder`，带上训练、名称与进度；发布成功后有维护索引刷新及 `dataset.update`。描述侧则走不同方向：`IndexType::from_description` 先解析 Lance 描述中的类型字符串，解析成功且不是 `Unknown` 即返回。若未知，不是马上把字符串当插件：无 segment、属于系统索引、无 `index_details` 均给 `Unknown`；否则读取插件信息，取到名字才是 `Custom`。这是实际检查的次序。此前曾把这里简记为“已知就解析，未知一律报错”，代码做的却是记录未知态，并让上层选择如何使用。

### 列表读的是描述，不一定复述请求或把所有都展示

原生 `list_indices` 调用 `describe_indices`，把每个描述转成 `IndexType`；返回 `Unknown` 的记录跳过并记调试日志，所以 `list_indices` 成功不代表 Lance 中“仅剩这些索引”，也不代表不认识就是数据库损坏。它可能包含未来新建的类型或框架内部索引。另一方面 `index_stats` 取得某名称的描述，同样做类型推断，另据七个向量描述标签设置向量判断。`IndexConfig` 提供名称、索引类型、列及可选统计；这些可选字段存在缺失态，历史索引或服务端不公开信息与没建过索引并非一回事。

## 一次操作里数据怎么变

开始时输入是 `Index::IvfPq` 或 `Index::Fts` 这样的数据对象：有列名、构建器数值和公共意图，尚无新索引发布。`prepare_index` 将字段与参数变成目标、粗类型和 Lance 所需的参数对象；异步路径先执行这一准备，把错误留在 caller 可观察的阶段。随后 `build_index` 交给 Lance 构建，训练样本、压缩或图的实现由内核完成。成功返回之前，本仓刷新维护关系并更新数据集句柄。不让“已调度任务”直接等价于“新查询没有额外代价”。

发布完成后，同一名称的索引可以从描述再被列出来。内建描述回到内建标签；插件被认作插件时可能回到 `Custom`；未被识别的系统对象在原生列表被过滤，查询记录则需明确查时处理。这说明没有把创建时的 `Index::Auto` 写为一个 Auto 类型：读侧看到的是已选算法，比如自动向量为 `IvfPq`。同名索引替换、更新、版本切换是另外的状态，本页不把一次成功的原子性承诺推广到多个索引同时完成。

要用一个具体流程检验这些队列，可以从自动建索引开始。程序还没有把算法标签当作可持久化的请求名；表已经能列出向量列和状态列，不过没有专门要求时它只增长版本。开发者调用一次带列的 `Index::Auto`，准备阶段就按该列类型选择路线，并在提给后端的参数对象里固化结果。如果是状态列，看到的是 BTree 对应的内置标量参数，不是留给计算阶段再问“用户当时想用什么算法”。这是选择已经完成的状态，查询人也就不需要知道构造时用的是自动请求还是直接选 BTree，除非这个过程另有日志记录。

接下来要更换策略。一个工作流需要把同样的列重新构建成 Bitmap，构造 `Index::Bitmap(...)` 走专用变体。在名称分类的守卫完成后，构建器在正常情形下用新策略覆盖旧结构；如果设置 `exist_ok`，已有同名条目会让准备提前返回而保留它。两种情况下不能只盯传递的变体名：`exist_ok` 与已有名称相碰时，当前一次操作可能根本没有新建新的索引内容，结果可能属于另一族。替换/幂等只针对索引记录的身份，表中原有的版本与已索引行仍须以可见事实为准。索引家族转换是一次重建动作，不是对旧索引的读取权限升级。

另一个分支是从外部引入一个类型。用户只提供 `Plugin("Sketch")` 时，准备阶段不必在本地认识全部插件；真正的名字和参数检查由当前 Lance 依赖完成。新的描述写回以后，一个能识别它的读取方可能列成 `Custom("Sketch")`，不熟悉它的版本则可能看不到用户列表里的条目。如果以前只是读到了一个索引名字，昨天能显示 Unknown，今天在另一个环境只显示 Custom，并不意味着表里某行数据被改动。需要能改变的，是描述盘的元数据、客户端可解代码与依赖注册状态。剩余步骤与建内建索引相同：只有成功发布与刷新维护索引，才能期待依赖这张索引的读取方继续看见完整结果。

## 关键取舍

一个枚举容纳三种需求，可以使 `name`、列、训练、替换与异步调用共用入口；代价是各族参数面的类型与支持矩阵完全不均匀。“更统一”应落实在准备与发布流程，而非全部抽象成几个万能数字。`IndexType` 的 `Unknown` 规避让版本较旧的人读取时把新数据直接判坏的问题；代价是显示信息有损，调用方不能据它决定使用哪个底层检索接口。

插件用名字和通用 JSON 提供扩展，省掉在请求枚举上为每一种新名字新增类型，却把名字存在性、值类型及语义交给依赖所识别模块。内建族还有专用变体和字段构建器，优先利用各自的构建参数与错误类型。分离 `Custom` 与 `Unknown` 可区别“存在可报告插件却不在内置清单”和“缺失描述或未被识别”，但二者都不是一句 `match` 后可自动执行的完整算法清单。对外序列化的策略也需要区分，能显示不等于这个版本可为它构建、更新或用于特定过滤。

## 边界与常见误解

- 清单里的“IVF 四族、HNSW 三族、标量八族、FTS”只是请求侧数学盘点。表里不能给每个向量族配上某个唯一压缩实现，因为 IVF 名称会被 Flat、SQ、PQ、RQ 共享；自动优先条件也不表示标量需求能靠向量类型分派。
- `Index::BTree`、`IndexType::BTree` 和 Lance 的 `BuiltinIndexType::BTree` 三者分属请求、开放索引描述和底层适配。前两者同名不等于同一个对象，也不是可以直接互相转换的无条件映射。
- `ZoneMap` 是一个带 `BuiltinIndexType::ZoneMap` 的专用变体；虽然有基准测试通过 `Index::Plugin` 创建同名插件，不能因此抹掉专门枚举。原生 enum 没列出的 RQ-HNSW 组合也不可以编造。RTree 的可用性还受 `geo` 特性影响，启用编译依赖并不代替列验证。
- BTree 分类是按粗类型解析，可读类型标签不代表适用于所有精度、空值、复合键或语言规则。FTS 可以索引字符串、字符串列表及所支持的 JSON 逻辑字段，对公开清单文档里的 `LargeBinary` 也需结合 JSON 元数据，不是看到二进制就能分词。
- `list_indices` 返回空向量不必然说明没有无效底层元数据，它可能主动漏掉 Unknown；`index_stats` 的缺项也可能来自服务端版本或未实现的读取能力。列表中的 `num_unindexed_rows` 尚有服务端不报告和历史缺失，不应该把它当成一次立即查询的实测延迟。
- 企业版与本地适配不是相同的分支。可见请求结构里两路都把 Auto 解析到向量或标量；远端有明确对 `Index::IvfHnswPq` 返回 `NotSupported`，插件会变成专用 wire 类型并把嵌套参数放进 `params` 防止覆盖请求字段。不能把本地可建就推成企业版也支持全部枚举；也不能把这里的日志和枚举约定解释为服务端全量实现保证。

## 源码落点

- [请求与描述](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/index.rs)：`Index`、`IndexBuilder`、`IndexType`、`AutoIndex`、`from_description`、`Display` 与 `FromStr`。
- [本地准备与参数分派](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/create_index.rs)：`prepare_index`、`get_index_type_for_field`、`make_index_params`、`build_index`，以及插件描述的测试。
- [向量构建器](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/index/vector.rs)与[标量/全文/插件构建器](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/index/scalar.rs)：各自持有的字段才是请求侧参数面。
- [表的创建、枚举与统计入口](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table.rs)：`create_index`、`create_index_with_timeout`；描述列表、索引统计的读取位置。
- [远端索引请求](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/remote/table.rs)：`create_index_async` 的请求编码与独立能力界限。

## 参考

- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)（当前工作源码快照）
- [Lance 仓库](https://github.com/lance-format/lance)：`ScalarIndexParams`、`VectorIndexParams` 与插件解析机制的依赖边界。

## 与主核 / AI 的关系

主核在查询之外也可建辅助访问结构，但决策记录与请求对象的边界很重要。对 AI 检索，这段设计的启发不是“只保留一个 Index 枚举就有人替你选算法”，而是让上层看到需求面和真正建出来的索引名、类型、列与覆盖信息。调用方要从具体参数与写入政策理解后果：向量距离影响相似性，文本分析方式影响短语或子串，覆盖范围与底层版本影响可用查询。若某个索引只在服务端能被认识，本地枚举可显示但未必执行，不能拿一份成功元数据替代客户端运行条件。运维是独立的责任，构建成功只是一个可观察状态；对未知索引避免推断删除、误记为未建，以及用不熟悉的能力处理新版本，是继续增量开发时要保持的边界。
