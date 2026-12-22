---
project: usearch
feature: scan-scorer-quads-tiles
title: 扫描评分器：quads 与 tiles 的二分
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_index.hpp
    symbols: [scan_scorer, quads_scorer, tiles_scorer, scan_block, score_step_loop, quads_kit_t, tiles_kit_t, scan_scorer_t, scan_rows_]
  - path: include/usearch/dense/ram_indexes.hpp
    symbols: [ram_indexes, search, traversal_t, traversal_t::scan_k, executor]
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [tiles_ladder, no_tiles_kit_t, convert_to_distances, invoke_scores_, finalized_vec_t]
  - path: include/usearch/dense/types.hpp
    symbols: [search_config_t, default_expansion_factor]
  - path: src/dense_kits.hpp
    symbols: [tiles_kit_of, quads_kit_of]
---
# 扫描评分器：quads 与 tiles 的二分

## 先讲个场景

同一个数据库服务可能有两类请求：单条向量传来，就要精确遍历全部公开向量；或者助手一次送来成批查询，想在每批内复用数据。若为前一种写一个循环，再为后一种改一套返回逻辑，以及改第三套打印汇总，分叉很快就会蔓延到整个检索流程。USearch 把这部分收在一个评分器中：它在构造索引模板时选好四路或矩阵实现，上层扫描只问「当前任务能算多少行、要预留哪些空间、怎样打分」。

这两种实现并不赋予差异化的匹配结果。一个决定哪条查询用哪条路径，一个决定怎样从原始点积得到距离、怎样把距离还给列。读这一页可以把「二分」拆成三个问题：**谁选择、谁执行、谁保证分数口径**。看清它，也就理解为什么共享 `config` 不必然共享批层效率，以及在同一个进程、同一台机器上什么情况下会突然回到四路。

<figure class="wiki-viz" data-viz="usearch-scan-scorer-layers" data-kind="arch-layers" data-title="扫描评分器的接口分层：同一组动词下的两种实现"></figure>

## 一句话职责

`scan_scorer<tiles_kit_type_,quads_kit_type_>` 把有矩阵能力的索引实例化为 `tiles_scorer`，把 `tiles_kit_type_` 为 `no_tiles_kit_t` 的实例化为 `quads_scorer`；两者给 `scan_block` 暴露同样的 `score`、`step_rows_k`、`step_columns_k`、`dots_columns_k`、`block_columns` 等接口，并共享度量换算；它不决定是否使用精确扫描，这是配置中 `traversal` 的职责。

## 机制是什么

### 二分主键是 kit 类型，不是一次运行标志

`ram_index` 用 `scan_scorer_t = typename scan_scorer<tiles_kit_t, quads_kit_t>::scorer_t` 固定评分类型。`scan_scorer` 一般版本 `using scorer_t = tiles_scorer<tiles_kit_type_, quads_kit_type_>`；`scan_scorer<no_tiles_kit_t, quads_kit_type_>` 特化给 `quads_scorer`。也就是说，先有编译期类型，才有运行时选择后的空洞：两种操作都接收任务行视图，但如何实现 `score` 不同。

矩阵能力由 `tiles_ladder` 判明，要真实平台支持与编译配置共同满足。不能把编译产物里包含对某种内核的封装当作能调用它的证据；`has_tiles_k` 与 kit 的可用性结果才是被 `src/dense_kits.hpp` 中 `tiles_kit_of` 送入 index 的类型。四路 kit 同样通过 `quads_kit_of` 选，二者来自同一能力掩码但候选表不同，允许一个存在另一个缺失。

### 二分的两操：选择能力与决定批

主模板二分不是说每个查询都一定走非此即彼的两个唯一例程。tiles 形还可能接收窄查询，于是 `tiles_scorer` 最后调用四路级换算；而 `quads_scorer` 本身正是调四路 `invoke_scores_` 做任务评分。若读者只看 `tiles_scorer` 中出现 `quads_kit_type_`，可能会误解它是 quads 回退；准确含义是矩阵只产生点积，**度量收尾仍用配对的四路形式**。矩阵能力不足时整套任务进入不从 pack 取数的四路任务核。

### 只用同一套查询入口

`ram_indexes::search` 先看配置和输入形状，随后根据 `config.traversal` 选路径。正常的游走分支继续扩展图，带着广度因子等参数并调用真正的图遍历。在 `scan_k` 分支则直接找精确扫描入口，不使用图邻接表选候选。`+search_config_t` 默认的广度因子不改变精确扫描是否读取所有可见行；不能把默认近似检索的调用和真正全量扫描的结果集合画等号。

线程组宽 `scan_width` 把查询总数按可用线程数均摊，并以 `step_columns_k` 向上取整，再以总数封顶。tiles kit 以 tile 宽作为粒级，quads kit 以四路视宽作为粒级。由上层按组要求的宽度决定包打不打包、或不额外打包。保持一个组内的所有行共享 pack 的查询块，是并行度和列分块共同处理的任务。

## 数据结构长什么样

两种 scorer 都是普通结构体，重建一份只拷贝小头部：内核种类、查询 `nk::matrix_view`、查询范数 span、packed 地址（quads 不使用也可为空）、可写 dots 矩阵（quads 不填充）。区别在被实例化的模板常量：quads 的 `step_rows_k`／`step_columns_k` 为四，每行暂存点积列为零，packs 不占字节；tiles 的 `step_rows_k` 为 `stream_rows_k`，列步长为 `tile_columns_k`，每行的原始点积暂存宽度为 `pack_columns_k`。

| 编译字段 | `quads_scorer` 的实际取值/行为 | `tiles_scorer` 的实际取值/行为 |
|---|---|---|
| `step_rows_k` | `quad_lanes_k` | kit 的 `stream_rows_k` |
| `step_columns_k` | `quad_lanes_k` | kit 的 `tile_columns_k`，不同 kit 可异 |
| `dots_columns_k` | 0，点积不进矩阵暂存 | `pack_columns_k`，pack 上限 |
| `packs_bytes` / `pack` | 0 / 无动作，查询留在原处 | 查询布局上行对齐的 pack；执行 kit 打包 |
| `block_columns` | 用 `cache_bytes` 的一半扣给查询行，再至少截四 | 一定不超过 `pack_columns_k`，不随缓存而任意细分 |
| `score` | 取一行任务，经 `score_step_loop` 算分数 | 先输出原生点积，然后四路归一定型 |

这些字段的行为会在上层被直接用来排缓冲：`scan_staged_bytes` 把 packs 算入上下文大小，`scan_width` 用 `step_columns_k` 决定粒级，`reserve_scan` 用 `step_rows_k` 与 `dots_columns_k` 预留 dots 矩阵。把它们看成静态容量约定，比把所有字段看成运维参数更准确。实际查询列数、运行缓存压力和逐点长度仍由输入决定。`norms_t` 的类型随配对的存储标量而变，整数点积要保存补偿时使用的统计量；但最终传到 `scan_block` 的阈值与 `step_distances` 的对外输出都是同一个 `f32_t`。对外分数使用统一的 `f32_t` 来源，读取方不在比较时另选一套字节宽度。

两种 scorer 的区别不限于对象成员能不能读：quads 的 `packs_bytes`、`pack` 保持空操作，可以仍存在 `packed` 成员却不把它作为可读数据；tiles 的 `dots` 则确实进入引擎调用。以结构体初始化时传入的 `packed`、`dots` 为准决定指针对该 scorer 有没有作用，不能把另一个版本构造时的字段硬套进当前版本。实现中的断言检查 `finalized_vec_t` 与四条原始点积的宽度关系，是在编译时保证换算读取的布局一致，无关多大批量。行任务由 `nk::matrix_view` 表达，不只表示向量长度，保留每个分量所在的实际地址与字节间距；查询也有自己的矩阵视图和范数 span。两种 scorer 均不拥有用户输入的查询，它们只构造可读视图用于评分；真正的输出缓冲区由上下文和调用结果保存。哪种实现具有原始点积容量的差异，从静态字段名就能读到，未把两种路径都预留同等尺寸的矩阵作为折中。

<figure class="wiki-viz" data-viz="usearch-scan-scorer-routing" data-kind="flow-chart" data-title="精确扫描：先判引擎再判查询宽度"></figure>

## 怎么实现的

### 四路版本的查询留在原处

`quads_scorer::score` 对当前任务调用 `invoke_under_target_<score_step_loop,quads_kit_type_>`，传内核、行视图及其范数、查询矩阵及范数、输出距离块。`score_step_loop` 对每一条任务行取一个 `vector_view`，沿查询列按四列一组，把每一列变成 `quad` 里的查询视图和范数；不足四条时重复最后一条有效查询。调用 `invoke_scores_<quad_lanes_k, kit_>`，只把有效通道 memcpy 到输出。查询矩阵不用先变成另一套布局，所以包函数原地空操作。

`quads_scorer` 可处理矩阵能力的缺失，也可处理矩阵批过窄；两者最终到同一实现，不额外构造一个运行时四路变体。一个 scorer 上的 `kernel` 在任务调用期间固定，查询范数、点积缓冲和任务行由上层每次传入，评分器不会替调用方播发下一行。`invoke_under_target_` 选对的 ISA 目标后，同一个模板也由该目标生成的向量计算体消费。

`invoke_under_target_` 在这里让具体内核按 kit 的 ISA 目标执行。`score_step_loop` 是中间一层薄适配，没有复制每个标量和 CPU 的评分算法。使用四行的部分任务时，它对短输入补足查询变量而不补算多余分数，也不会返回假候选；输出实际列数由真实 `columns` 决定。四路 scorer 可处理矩阵能力的缺失，也可处理矩阵批过窄；两者最终到同一实现，不额外构造一个运行时四路变体。

### 矩阵版的查询先打包，点积后换算

`tiles_scorer::pack` 调用 kit 的 `pack`，输入包括实际查询列数、维数与步距，打包区间在调用前由 `packs_bytes` 和 `pack_queries_` 预留。`score` 将任务的行、packed 和输出 dots 交给 `dots_packed`，只得到原始点积。随后逐行、逐四列将原始点积与行、查询范数送进 `convert_to_distances`；它是 `quads_kit_type_` 提供的度量逻辑，输出转换成 `step_distances` 的宽度。矩阵与四路可共享原始点积之后的方式，不必各自实现一套角距和欧氏公式。

tiles 每任务只输出本任务，不把 dots 留成单独公开结果给调用者；`step_distances` 因而是共同契约。具体 kit 决定 `packed` 的几何、对齐、暂存字节和哪些硬件监视器；但 `scan_scorer` 并不识别这些细节，也不通过分支猜某个缓存容量。它只按同一种函数调用方式让 kit 自己写结果。

### 块循环不认实现，只认限额

`scan_block` 的分段条件是当前 `offset` 加 `step_rows_k` 不超过 `rows_count`，每次最大读 `step_rows` 行。调用 `scorer.score` 后，通过 `distances_of(row)` 取该行的 f32 列，再检查各列阈值并调用 `keep`。四路内部可能多次加载查询范数，矩阵内部可能多次打包/读取点积；对 `scan_block` 而言都是从同一种二维输出读列，不直接依赖其布局。

`scan_rows_` 在外层把行 chunk、缓存行块和查询 pack 块组织起来，检查填入该任务的 `scorer` 是否是模板确定的类型；它对所有 `scorer` 有效的那组函数保持一致。比如在 `tiles_scorer` 的 `dots_columns_k` 非零时 dots 大小要匹配，在 `quads_scorer` 里为 0 就不会保留无用矩阵。`scan_gathered_` 的起点处理还说明两者区别：矩阵 pack 要从块头开始，不能从组中截到某个列再拼一份不完整 pack；四路查看原处查询，起点可以晚于块头。这差别也包在 scorer 元数据里，而不在阈值循环里再写条件。

### 列阈值与节点接收不随 kit 改变

`scan_block` 拿 `first + row` 作为当前存储行编号，该 id 对应 `step_distances[row - offset, column]`。距离低于阈值可以让该列被 `keep` 接受，返回值成为 `thresholds[column]`。`keep` 可以是不同 sink 的适配器；实际存 key、排榜、处理聚合的回调不同，评分器不因此复制。任务返回后阈值仍是可用的 f32 规格；四路算到的整数型原始点积和矩阵算到的整型点积，都先由 `convert_to_distances` 定型后，再进入这个阈值接口。

`admits` 在需要节点过滤时先决定候选有没有资格。代码区分 base quad 和聚合谓词，后一类会待一批中满足条件的节点聚齐再交入，所收集的数是 scorer 的 `step_rows_k`。这说明行块的「分值容量」与收集进入条件的队列有不同用途：不改变评分器的两个类型，而是在接口回调粒度和任务尺寸间协调序号，不把 scores 当成节点列表。

### `scan_scorer<no_tiles_kit_t>` 不存在隐式错误

没有矩阵 kit 的索引也能构造、构造组宽和预留上下文；`quads_scorer::packs_bytes` 返零，`pack` 无动作，查询不打包。其 block 宽度计算仍参考 `cache_bytes`，但返回的是整数查询块列数，要与可实际执行的四列评分换算；若查询列数本身少于四，保留真实列数并不会启动四条假查询的最终输出。无矩阵 kit 代表计算路径改变，不意味着所有分配或断点都不存在，也不应期盼它拒绝扫描。

`tiles_ladder` 的占位类型使“无引擎”可持有空值而不使用裸空指针/switch 尾部分支；选择本身源于编译期模板，所以无须核对每个函数入口自己有没有矩阵，那条不变式只靠一个类型别名维持。在标准库和自定义执行器的调用边界，上层只消费 `scorer_t`。

<figure class="wiki-viz" data-viz="usearch-scan-scorer-finalize" data-kind="state-diff" data-title="两条评分路径的原始点积与度量换算对照"></figure>

## 一次操作里数据怎么变

以同一个手工构造的精确扫描请求为例：三条查询、每查询要保留五个结果。前提是该平台对索引存储标量有矩阵 kit。下面按 broad `ram_indexes::search` 路径说明，单模型 thread count 为示例。

1. `search` 确认 `traversal_t::scan_k`。按照精确量化输出的配置，读取当前每个分片的公开水位；这些水位是扫描边界，系统不因走矩阵就读取尚不可见的写入行。输入查询仍然在用户内存里，未写索引。
2. 由 `scan_width` 得到一组查询所需的完整列数。**三条通常凑不满十几列的一 tile**，因此评分器即使实例化为 tiles 类型，此组仍可能落到四路回退，不执行有效打包；下面几步说明它的评分行为。
3. 对每个块和行任务，`quads_scorer::score` 直接读原查询与存储行，按四列调 `invoke_scores_`；每行有结果后转换为面向查询的 f32 距离，写入任务缓冲。手工的第三列重复前一个有效视图，但输出只保留三列真实值。
4. `scan_block` 对各个结果用对应阈值检查，回调返回的阈值留在此列；此时候选已有距离，比较后才能决定新增何处。回调到 sink 时带着原列号和节点编号；图游走路径在这个层之外处理候选顺序的细粒度维护，上层搜索接口不必依赖二分的具体类型。
5. 如果批量有几百条查询，且某组列宽达到 kit 的边界，同一 `search` 可以生成 tiles 类型的组：准备时调用 `pack`；评分时引擎产原始点积，再调用同 kit 的 `convert_to_distances`。这一步写出的 f32 布局与上一组一致；阈值和回调行为相同，区别是矩阵对多个查询做一次组织评分。
6. 跨分片和组，将候选排名关闭并合并。若不满足全量精确所需，例如 `traversal` 是近似图路径，走的是另一个分支；它不是宽批就自动切换到矩阵扫描。

同一个进程中可以只包含一组模板实例，也可以因为 cols 较小执行四路回退，再对较大组走矩阵；这里不是运行时把 scorer 对象变成另一个类型，而是在两条分块条件中读同一组公开结果与规范。硬件支持相同的情况下，只改 `expansion_factor` 也不会让精确扫描核自动变成近似搜索。

## 关键取舍

**调配逻辑留在一处，性能逻辑留在配合的 kit 里。** 上层无需给每条具体 CPU 写分支，增加 kit 时只须扩展对应的阶梯和数值能力；矩阵与四路都通过统一输出约定回传距离。代价是理解成本：一个名字 `scan_scorer_t` 在不同模板实例里可能是两种对象，应查看索引类型才知道该代码被编译成哪种，而不是读 `search` 的函数体就假设永远一个实现。

**把二进制选择前移，以类型和内存参数换热路径清晰。** `if` 在任何循环开始前由类型磨平，`static constexpr` 引导步数、点数、缓冲大小；热循环不会为每一行再检查 CPU 支持。这不等于分散到每个别名的所有地方都零分支：组宽判定、输出列数、上下文配额和各行缓存大小仍存在运行时边界。小心不要把常见动态 dispatch 的直觉误套到这组只针对内部能力的模板。

**共享收尾让语义一致，不保证相同浮点末位。** 使用公共 `convert_to_distances`，度量的数学规则与范数来源一致，精确扫描仍对每个可见行评分。但内积累加的指令宽度、顺序、舍入、不同 SIMD 实现可能差异，测试要容差。源码文档的「像 walk 一样」不承诺所有输入在各自指令集下都逐位一致，也没有为不同核开放不同的距离 API。

**可预测的复用粒度，而非把线程越多看作路径越好。** 一组查询宽由查询量与线程数计算；线程拆得太多导致更小组可能回退。通常应在并发、数据行大小、缓存和批大小之间调，使总吞吐和单查延迟一致；出人意料地窄并不意味着查结果打折。实际库发行时各平台可用 kit 不同，参数试验应以该平台实际编译和运行时行为为准。

## 边界与常见误解

- **二分不是在近似召回与精确召回之间二选一。** `scan_scorer` 的 tiles/quads 都是精确扫描的评分实现，没有根据矩阵能力把候选减少。选 ANN 是上层 `traversal` 与候选策略，不是换了核数据就丢近邻。
- **矩阵能力不是 quads 二分的独占条件。** `quads_scorer` 也用于 `tiles_scorer` 的成对度量收尾。看代码中 quads 的名字不代表当前组没打包；看 tiles 的名字也不代表窄查询一定已经创建 pack。
- **没有矩阵 kit 不报错。** 无矩阵能力预留零 pack、直接四路核是预期回退。只看到 `no_tiles_kit_t` 就诊断成缺少编译功能可能掩盖实际问题；精确扫描支持并不受这个矩阵能力前提限制。
- **分叉不改变快照隔离。** 水位和核对逻辑决定哪些已发布行可见；本页的范围是评分的实现选择，快照水位、出版顺序和扫描策略不由选择 tiles/quads 更改。
- **默认广度因子与批量打包不是同一类变量。** 单查和批查走同一个入口不意味着单查也会打包，项目也不承诺所有批大小采用相同路径。可通过各组实际宽、最终尾组和线程分配判断。

## 源码落点

1. `include/usearch/dense/ram_index.hpp`：`scan_scorer` 及偏特化、`quads_scorer`、`tiles_scorer`；`scan_block` 的步进与逐列阈值；`scan_rows_` 中 scorer 的构建和任务缓冲。
2. `include/usearch/dense/ram_indexes.hpp`：`search` 对 scan 的选择；`scan_ranked_`、`scan_rows_` 的分组与交付；`executor.cache_bytes_per_core` 的默认配额。
3. `include/usearch/dense/ram_metric.hpp`：`tiles_ladder` 与 `no_tiles_kit_t`、`invoke_scores_` 和 `convert_to_distances` 的共用换算。
4. `include/usearch/dense/types.hpp`：`search_config_t`、`default_expansion_factor`；`src/dense_kits.hpp` 令 kit 与 instance 匹配。

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：精确扫描的 `scan_scorer`、两套实现、线程分组和度量归一。
- [NumKong 张量库](https://github.com/ashvardanian/NumKong)：四路累加与归约、矩阵打包与点积原始内核。
- [Usearch README](https://github.com/unum-cloud/usearch/blob/main/README.md)：配置检索目标、向量标量与性能相关用法总览。

## 与主核 / AI 的关系

AI 检索服务常同时收线上实时单查与离线批量评估。规则看起来是同一查询 API，却可能在同一台机器上得到不同吞吐特性：单查偏四路，成组的精确扫描在有矩阵引擎时能摊薄准备。它们应采用同一套距离与可见性语义，性能测试同时报告批大小和线程数。对本仓的更广意义是可从数据与配置选算子，不需要把检索对象换成另一套抽象；而真正安全保证仍需持久存储、事务水位和调用方的结果含义配合。
