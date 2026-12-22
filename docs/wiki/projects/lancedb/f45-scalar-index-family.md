---
project: lancedb
feature: scalar-index-family
title: 标量索引家族：八种索引变体、谓词加速面与参数交接
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/index/scalar.rs
    symbols: [BTreeIndexBuilder, BitmapIndexBuilder, LabelListIndexBuilder, FmIndexBuilder, ZoneMapIndexBuilder, NGramIndexBuilder, BloomFilterIndexBuilder, RTreeIndexBuilder, PluginIndexBuilder, scalar_index_parameters]
  - path: rust/lancedb/src/index.rs
    symbols: [Index, IndexType]
  - path: rust/lancedb/src/table/create_index.rs
    symbols: [make_index_params, scalar_index_params, validate_index_type, get_index_type_for_field, test_create_builtin_scalar_index, test_create_label_list_index]
  - path: rust/lancedb/src/utils/mod.rs
    symbols: [supports_scalar_index, supports_btree_field, supports_zonemap_field, supported_fm_data_type]
---

# 标量索引家族：八种索引变体、谓词加速面与参数交接

## 先讲个场景

业务群里有人用编号找订单，有人按价格筛选，有人检查标签数组是否含有某个值，还有人检索原始字节里的片段、查地理坐标与一个区域的交集。这些条件都写在筛选表达式中，但它们不是在同一个有序索引上换一个比较符号。`Index` 有八个专用标量变体，每个都有独立名称、字段要求和参数面；筛选结果还受具体谓词和查询计划影响。有人把 `Index::NGram` 放到地理列，又有人把 `Index::Bitmap` 加到数组列，在相近的时间收到不同层的错误。先分清族、先核对列的类型，再决定谓词走哪一个索引，不仅更准确，也能及时发现执行计划没有使用预期索引。索引可以更省筛选工作，但不是每一列、每一个条件都值得建索引；数据大小、值的分布和查询频率都属于决定因素。

<figure class="wiki-viz" data-viz="lancedb-scalar-request-layout" data-kind="struct-layout" data-title="八种标量构建器与请求 JSON 中出现的字段"></figure>

## 一句话职责

八个专用 `Index` 变体各自将列类型检查或参数适配转换成 Lance 的 `ScalarIndexParams`；六族没有专用参数字段，BloomFilter、RTree 有本地参数检查。包装层还决定索引是否进入构建，不实现标量块、位图或空间树。

## 机制是什么

### 八个变体不是一个通用标量构建器的八种别名

按照 `Index` 枚举注释，`BTree` 给适合大多数不同值且强选择条件的标量列；`Bitmap` 为低基数列保存每个不同值的行位图；`LabelList` 面向数组，文档写的是用 bitmap 支持 `array_has_all`、`array_has_any`。`Fm` 的注释说它通过 Ferragina–Manzini 索引对字符串或字节做任意子串，不同于先分词再匹配完整的检索词。`ZoneMap` 用一行区间的 min/max 以跳过不匹配区域；`NGram` 的闭包说明它是 UTF-8、trigram、模式匹配的入口，而 FTS 另有它自己的索引类型。`BloomFilter` 用较小的概率性结构跳过一些组，再验证假阳性，只承诺等值；`RTree` 处理 GeoArrow 几何的边界框相交，不是几何数据的专用等值过滤。每个专用枚举有对应的 `IndexType` 描述值。

### 箭头的起点是查询条件，箭头外才是结果过滤

某条件能使用一个索引，不等于结果可以原样交付。Bloom 的组可能有假阳性，文档明确说需检验候选；空间交集测试也检查几何条件返回匹配行，而不能只凭矩形重叠就输出。区间的 min/max 可以证明一组不含匹配，但如果可能匹配仍要加载行或做进一步覆盖验证。FM 是对字节序列找子串，不是全文检索排名，也不能解释文本语义；NGram 是三元组的模式筛子，其匹配类型由内核决定。八族中的 bitmap、树、空间等表内组织主要在 Lance，本仓只能确认哪些名称、字段检查与参数被送下去，以及哪些查询测试观察到计划节点。将表上写着“可加速”的格子，当作每个 SQL 都被走索引，就是越读了一层。

<figure class="wiki-viz" data-viz="lancedb-scalar-predicate-grid" data-kind="matrix-grid" data-title="各标量族与谓词的已知覆盖，点格看证据"></figure>

### 两条被默认命令藏起来的路线：核验、假阳性、剪枝

三族的讲法最容易混淆。`BTree` 的注释描述了排序副本、块头和单独可缓存的 B-tree；它的适用点在强选择、大量不同值的标量列。`Bitmap` 给每个不同值留位图，低基数是为什么选它，不是本仓证明过“低于 1000 才可用”的引擎硬门槛。Bool 在 Bloom 的拒绝示例里说明列类型不对；数值、布尔布尔和字符串不是可随意互换列。ZoneMap 的文档强调的是对范围的剪枝，不能从它读成精确的有序索引，也不能认为所有多点范围一定比 BTree 快。要判断某实际过滤计划走了哪一个，要求在相同数据、连接方式和表版本下查看计划并解释结果。

## 数据结构长什么样

### 六个空结构体不等于“没有用途”

`BTreeIndexBuilder`、`BitmapIndexBuilder`、`LabelListIndexBuilder`、`FmIndexBuilder`、`ZoneMapIndexBuilder`、`NGramIndexBuilder` 在本仓均通过派生提供 `Default`、`Clone`、`Serialize`，主体是空的构建器。它们不像 IVF 构建器那样存公共可调数字；默认请求里的信息主要是 `Index` 变体所选的族。`NGram` 注释写使用 Lance 默认 trigram 参数，没有在这里提供一个 `n` 字段。`Bitmap` 的注释提到少于 1000 个不同值，但并没有存在一个必须以 1000 为上限的字段。它们承载方法调用后所选类型名，不保存从数据扫描得到的真实基数、树的块大小或为每值生成的位图。

### Bloom、RTree 的局部参数字段是另一类结构

`BloomFilterIndexBuilder` 的 `number_of_items: Option<u64>` 指每个 Bloom filter 覆盖的条目数，期望值默认文档写 8192；`probability: Option<f64>` 是假阳性目标，默认写 0.00057。两项文档还说明会被对应 Lance 环境变量覆盖。两个空 Option 序列化时省略，所以默认请求 JSON 是空的；设了参数后只出现填过的字段。单元测试 `scalar_index_parameters` 直接确认 `{}`、`{"number_of_items": 1}`、`{"probability": 0.01}` 的序列化形态，并拒绝列出的一组非法值。这里读的是**期望参数**，概率低占空间多不代表本仓已经分配该 Bloom filter 或证明实际比例。环境默认值只在文档与此处的参数语义层面讨论，实际读取也由依赖完成。

### RTree 页大小与空间类型的组合

`RTreeIndexBuilder` 只有 `page_size: Option<u32>`，默认文档写 4096，setter 禁止小于 2；`2` 成功。这个请求字段只规定构建页的期望上限，没有页面偏移、坐标范围、父节点索引或提取出的 GeoArrow 类型。索引说明另明确 native 需要 `geo` feature，remote 需要服务端支持；出现可编译的 enum 与参数类型不能作为运行时必然可构建。`Index::RTree` 的适配会序列化这份参数，`create_index.rs` 的 `test_create_rtree_index` 用带 `geoarrow.point` 标记的坐标列，在 feature 条件下建出索引，查询读取统计中 `page_size` 为 2。没有该语义扩展的 Struct 和更大 iterator 就未必是同一个入口，不应把列碰巧称为坐标映射到空间索引。

### 不止这八种的请求面上还有 Plugin

`PluginIndexBuilder` 是通用字典入口：`index_type: String` 在 `new` 时 trim、lowercase，空名报错；`params: Option<Map>` 只接收 JSON object，`params_json` 也要求解析为 object。它并非第八个的内置变体或 Bloom 的别名，但传给内建插件名字时可返回对应 `IndexType`；通用路径用于无专用 builder 的插件，测试 `test_create_plugin_index` 举出 `ZoneMap`、`bloomfilter`、`BTREE` 的映射。本页不展开插件安装、名字大小写以外的安全边界和未知插件如何处理；“专用 JSON object”不说明值都合法，也不说明其它插件类型在本层能直接创建。

## 怎么实现的

### 同一条请求先找到具体族，再选择检查

`get_index_type_for_field` 对八个显式变体按枚举返回对应的 `IndexType`，Auto 才看 `AutoIndex::resolve` 的结果。NativeTable 的 `make_index_params` 在匹配中注意区分调用：BTree、Bitmap、LabelList、Fm 经由 `scalar_index_params` 检查事先算出的 `supports`；ZoneMap 先 `supports_zonemap_field`；NGram 直接选择内置 `ScalarIndexParams::for_builtin(BuiltinIndexType::NGram)`。它们是不完全对称的代码路径。不能认为每个标量族都走一个包罗万象的类型表，或所有无效列都在同一函数抛出同一个错误。`NGram` 这种未经本地支持探查而直接组装参数的路线，也不等于不会报错；若后端拒绝排除了不合格字段，外层仍可能接收依赖返回的错误。另一条路径是用插件名称创建内建索引，它没有专用的构建器方法，也不因此跳过内建的训练规则。`scalar_index_params` 检查失败时包装成带索引名和字段 Arrow 类型信息的 `Error::Schema`，无误后才构造一索引对象。

### 检查逻辑在哪里：条件接受的证明来自插件

`supports_scalar_index(plugin, field)` 不读各行数据，而调用 `plugin.new_training_request("{}", field).is_ok()`，询问给定字段能否建立该插件的训练请求。Bitmap 和 LabelList 用各自插件，FM 使用 `FMIndexPlugin`，BTree、ZoneMap 则还需要不为 Arrow Null，因为注释说明 Lance 在训练时接受过 Null，但这些索引会失去 `IS NULL` 的命中的能力。故 `supports_min_max_index` 加的是外层防护，不仅是把字符串判为是标量。`supports_btree_field` 和 `supports_zonemap_field` 是两个入口，分别是 BTree 和 ZoneMap 的插件；调用成功到构建流程，同一字段仍可能被更后的参数或训练规则拒绝。本仓不能据此枚举 Lance 的每个接受类型或错误码。

### 类型和参数拒绝可以在进内核前明确发生

`validate_index_type` 只有布尔分支：一个 `supported_fn` 返回 false 时，产生 `Schema` 错误，错误文案用索引类别名、字段名与数据类型的格式化。Bitmap 路径另有 `is_json_field` 特殊检查：整文档 `lance.json` 不能直接建 BITMAP，错误建议对结构化子路径建标量索引，或对文档检索用 FTS。这不是“Bitmap 完全不能碰 JSON”的判断；它明确针对整文档形式，并提示具体子路径可用。标签数组测试显示 Bitmap、BTree 对 List 报错，而 LabelList 通过。前者用于发现问题，后者用于看真正面向该值形状的一路如何工作。

<figure class="wiki-viz" data-viz="lancedb-scalar-rejection-route" data-kind="flow-chart" data-title="不同类型和参数问题，走列检查、插件或待训练时的分叉"></figure>

### 两种带参数的建器在制造请求时就检查若

`BloomFilterIndexBuilder::number_of_items` 在零值时立刻返回 `InvalidInput`，不把这个零塞进去等后端；`probability` 要求有限、严格位于 0 和 1 之间，NaN、无穷、零、一或越界均被反射。`RTreeIndexBuilder::page_size` 要求至少 2。`make_index_params` 序列化这两份结构再 `with_params` 交给 Lance，不会在本地补写环境变量或填入 8192、4096 这些文档默认值。测试 `test_create_builtin_scalar_index` 还从数据集统计中检查 Bloom 的 `number_of_items=2`、`probability=0.01` 被带过训练并在按索引名保存的统计上出现，证明适配并非只做形状序列化而消失。该数不是从行数推出来的最优值，也不是实际假阳性率测值。

### 参数载体能保存，表也能并存多个索引

八个索引请求的结构并不共享一个统一的持久化字节布局。来源提供的是不同 builder、各自转成 Lance 参数，以及 `Index` 里一列标量可以并存互不替代的索引。此仓在不强制所有族出现在同一个表的前提下仍提供一致的多索引台账：在创建流程中先明确当前列，后创建可由独立名称指定，这个通用机制已在索引族页描述。此处能说的是八个入口向同一类发布流程提交请求，证据包括列表中不同类型的返回、FM 的统计、RTree 指定空间名称以及 LabelList 的单独统计。并不因此把八个族的时间复杂度或磁盘布局视成同一个结构。

### 不是所有索引都会让同一个谓词走 ScalarIndexQuery

内置标量测试对同一个 Bloom 表，用 text 等于 abc、IS NULL 和等于空串分别查询，且只在 `text = 'abc'` 的谓词上断言执行计划含有 `ScalarIndexQuery`；三种查询的结果数量都认为应保留。这是过滤正确性、有无索引走某计划的两类观测。不能只看结果数量一致，便断言 IS NULL 由 Bloom 提供；也不能把某个例子看到 ScalarIndexQuery 当成另一族或另一谓词必然命中。空间测试中两类被列举的是相交和 IS NULL，包层只检查计划字面就能证明后者也是由 RTree 走出的路径吗？本仓的测试文字并不能把该相关性提升为类型定理。正因存在 planner 能选扫描、选专门索引、或依包层不同路径执行，应用要关心执行的是哪些节点以及是否覆盖，而不仅是创建返回无错。

## 一次操作里数据怎么变

请求开始时，列表存有序候选，文本和空间字段还都是原始行。调用 `create_index(&["tags"], Index::LabelList(Default::default()))`，先构造带族的请求，此时只是选中标签列表而不是创建一条位图。`prepare_index` 确认为单个列并从 schema 解析字段，接着确定参数种类并对列表调用 `LabelListIndexPlugin` 支持判定；它是 LargeList 字符串的已知可通案例。回答为可训练后，另外产生 `ScalarIndexParams::for_builtin(BuiltinIndexType::LabelList)`。到此交接的仍然是训练器输入；标签的倒排值、位图或具体模型不在本仓内存预先制造。

`build_index` 将 prepared 传入后端 `create_index_builder`，`.train(opts.train)` 决定训练调用，方法名与参数形式允许标量训练。对 Bloom，前面的相同流程还带上有 `number_of_items` 与 `probability` 的 JSON，训练成功后将类型和配置统计反馈出来；普通公共测试使用同一数据追加后再建索引，读回 `num_indexed_rows` 为 8 且未索引为 0。这里还观察到一个容易遗漏的变化：用 `train(false)` 创建一次确实存在空索引，后来再用同列（无 `replace(false)` 限制）创建时配置训练，改成完整的持有覆盖行统计。不能将一次空索引的统计当成数据已经训练，也不能说这个行为适用于已不兼容参数或不同列的覆盖。这些测试说明本仓对显式创建/替换选项的传递以及 Lance 构建结果，不是八个族共用的新写入语义。

实际筛选时，位置、标签、缓存、文本或空间的行 ID 由依赖的组织方式提供，然后包装采行、应用对应的剩余条件。以 FM 为例，仅在字符串数据建好后通过 `only_if` 查找包含固定子串的 world，读回一条，并看到 FM 的索引统计。这一步证明例子执行和命中的统计，原列没有变成只说“包含 world”的摘要；变 schema、删索引、写新行后，还要按具体操作看覆盖与可读状态。查询计划使用哪一路和准确精度、是否有假阳性二次验证，都应在观测中判断。页面不提传闻中的 ZoneMap 实际多少使用率，不把 Bloom 的缺页率当测量。

## 关键取舍

先按条件选索引，再看带来什么成本。BTree 的文档说适合强选择性、多数不同的值，因为排序铺开能较快定位；Bitmap 为每个值配位图，更容易服务低基数条件，但不同值多时，固定内容和查找面可能变得不经济。对`价格 > 10` 与“标签包含 blue”两种语义，选择节点、读取布局和可省略的行不同；标签列表还要考虑数组形状和谓词是任一项还是全体项。条件变化时，最好让计划说明与统计一起参与决定，而非用一张低端硬性的阈值表。

Bloom 以空间换速度，但文档明确有望存在假阳性；候选后还有验证意味着不能把过滤器只输出的组直接当最终行。假阳性建得少不一定意味着整个查询更快，期望条目数设得过小或概率选得过低也会增加构造/检查压力；文档的环境覆盖也意味着要运行前后环境一致，否则默认值和占用比较可能不同。ZoneMap 的 min/max 很适于排除范围较偏的块，但分布接近、范围较宽或常被扫描的块收益不同；也不否认一个低选择性等值可以先被范围摘要略过部分块，这要在实际计划中证实。BTree 的论文级成本估算、Bloom 的期望条目与空间估计、NGram 的角标数都只作为设计量，不能作为本仓的实测结果或把派生为写入约束。

FM 与 NGram 一个以原始字节为搜索面、一个以字符串的短模式为搜索面，不要因它们都说 substring 就默认可替换。简单说，FM 不解释 Unicode 字符边界，NGram 对不同模式和 pattern 有具体支持面，FTS 又对词语编排、打分有独立参数和反转匹配语义。引擎依赖或版本也会影响哪些块可裁，远端需要它所支持的功能；仓库注释里 RTree 写明需要功能标记和远端服务能力，不能用改动客户端 enum 绕过。

## 边界与常见误解

- **“八种在每列上都可乱建”。** Null 列使 BTree、ZoneMap、Auto 失败，List 标签不能由通用 Bitmap/BTree 索引入口直接承担，整文档 JSON 建 Bitmap 有本地拒绝；类型通过只证明某类例和插件被接受，不是任意数据可构。
- **“Bloom 和范围都能加速”。** 源码说明等值及成员，并再次强调假阳性需复核；`=` 不是范围，Bloom 的空串例不能扩为范围例子，也不能把 ZoneMap 的范围能力写成 Bloom 的能力。
- **“NGram 与 FTS 同是倒排的别名”。** NGram 是默认 trigram 的标量模式索引，FM 对原始字节任意子串，FTS 在独立变体；本页不把 FTS 算在八个标量内。
- **“看到索引类型名就证明 Like 走索引”。** 测试只在特定谓词上断言 `ScalarIndexQuery`，尽管同一表还有 IS NULL 或空串过滤结果；需要看具体计划，不能把两者混成索引覆盖的保证。
- **“RTree 只要两个数值字段”。** 源码文档和集成例要求 GeoArrow 语义，native 另需 `geo` feature；普通的同名字段不是坐标就空间索引。
- **“`PluginIndexBuilder::new` 里的未知名字保证被服务端理解”。** 原型对象只做空名及 trim / lowercase 校验，文档说未知插件创建失败、每个插件约束自己的参数；名字大小写等价并非所有语义参数的保证。

## 源码落点

- [八种标量构建器与局部参数校验](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/index/scalar.rs)：`BTreeIndexBuilder`、`BitmapIndexBuilder`、`LabelListIndexBuilder`、`FmIndexBuilder`、`ZoneMapIndexBuilder`、`NGramIndexBuilder`、`BloomFilterIndexBuilder`、`RTreeIndexBuilder`、`PluginIndexBuilder`、`scalar_index_parameters`。
- [索引枚举与适用面说明](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/index.rs)：`Index`、`IndexType`。
- [类型检查、参数组装与集成例](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/create_index.rs)：`make_index_params`、`scalar_index_params`、`validate_index_type`、`get_index_type_for_field`、`test_create_builtin_scalar_index`、`test_create_label_list_index`。
- [面对象检查与 ST 支持测试](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/utils/mod.rs)：`supports_scalar_index`、`supports_btree_field`、`supports_zonemap_field`、`supported_fm_data_type`。

## 参考

- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)，本页核心为工作区 Rust 构建器、适配层、类型支持与集成例；未开 `geo` 时空间分支受 feature 约束。
- [Lance 源码仓库](https://github.com/lance-format/lance)：标量索引训练、块结构、位图和空间索引实现不在仓内，适用环境变量和默认值主要依源码文档。
- [Index 请求枚举与 IndexType](f41-index-enum-family.md)：通用枚举与插件路径的更大上下文，本页只讲标量八族。

## 与主核 / AI 的关系

AI 应用在粗召回前按时间、标签、权限或空间区域筛选时，标量索引往往决定能否减少候选行。这里把索引名和条件适配分开：应用明确谓词意义，适配者记录哪些族能接、哪些参数受限，后端提取行并验证、验证结果也可经实际计划反馈。对构建自查有启发的是，本地能做的结构检查和参数检查应尽早拒绝，但是否由引擎加速、是否接受某项训练则另外观察。不要将某个过滤索引当成对模型信息的证明，更不应以未核实的 Bloom 假阳性目标替代业务结果校验；召回精度的量测由检索链路负责。
