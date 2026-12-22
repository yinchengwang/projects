---
project: lancedb
feature: distance-range-metric-scale
title: distance_range 与距离类型：标量窗口、度量语义和余弦计划重写
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/lib.rs
    symbols: [DistanceType]
  - path: rust/lancedb/src/query.rs
    symbols: [VectorQueryRequest, distance_range, distance_type, test_distance_range]
  - path: rust/lancedb/src/table/query.rs
    symbols: [create_plan, configure_scanner, create_scanner_plan, normalized_l2_ann_indices, normalize_ann_branches, replace_ann_branches, scale_distance_column, COSINE_ANN_SCALE]
  - path: rust/lancedb/src/table/query/lsm.rs
    symbols: [reject_unsupported, normalize_cosine_ann_branches]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [apply_vector_query_params]
---

# distance_range 与距离类型：标量窗口、度量语义和余弦计划重写

## 先讲个场景

假设你在做以图找相似款的推荐：一周年纪念款那张照片就很好看，可用户嫌结果里总是一件做旧同款，想要看得过去但不那么接近的反向选择。或者，一个知识库已经有了一系列完全相同的副本，用户想绕开它们，只要相近但还可比较的段落。把结果数加大不是答案，因为系统不知道你想排除哪个距离区间。你需要告诉检索器：太像和太不像都可以不看，只检查舒服的那一段。与此同时，你手上的相似度报告可能用「越大越像」的分数，这并不是数据库距离越大越差；总量很小的内积值大于负值，而余弦距离反向接近二。给同一段范围设置门槛前，必须先问它按哪一种尺度计量，再问实际后端把它放在哪条计划上执行。

<figure class="wiki-viz" data-viz="lancedb-distance-range-metric-scale-matrix" data-kind="matrix-grid" data-title="三种度量的值域与排序方向对照"></figure>

## 一句话职责

`distance_range` 在向量检索上保存包含下界、不包含上界的数值窗口，`distance_type` 选择度量并交接到扫描器；宿主还专门为特定余弦量化索引重写内部纯因子与公开距离数值，这不是只改一段 SQL 过滤表达式。

## 机制是什么

### 它解决什么

它解决「范围与邻域数量不同」：近邻 K 告诉引擎最想要多少行，距离窗口约束可以接受的候选；二者同行时可能空返也可能收得比 K 少。它还允许用户选适合嵌入空间的比较方式；更精巧的是，对不同后端使用余弦时仍保证公开结果按照公共标度，而不因内部平方欧氏是两倍就把标准窗口筛错。

### 它不解决什么

它不确保范围为空一定无结果：近似索引只覆盖选出的候选，窗口借 ANN 打分时和真实未压缩度量也不一定相等；它不替你归一化原始向量，也不自动把小距离变成更高相似度标签；它不把带窗口的查询变成全表精确搜索，更不保证所有执行路径支持距离窗口；它不是全文相关性分数筛选，也不是任意 SQL 列值区间。

### 上下游是谁

`DistanceType` 在 lib 定义，作为 `VectorQueryRequest.distance_type` 让 `configure_scanner` 调 `scanner.distance_metric`。范围通过 `lower_bound`、`upper_bound` 到 `scanner.distance_range`。基表之后有 `create_scanner_plan` 的余弦重写。远端把上下界序列化到 JSON；命名空间转换为 `NsQueryTableRequest` 的数值字段。LM 会拒绝该范围，取路不同，不能借用官方注释假定任意分支都成功。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="lancedb-distance-range-metric-scale-trace" data-kind="trace-path" data-title="带上下界的数值窗口与三条丢弃分支"></figure>

请求上有三个独立描述：`distance_type: Option<DistanceType>` 决定怎么算，`lower_bound: Option<f32>` 与 `upper_bound: Option<f32>` 决定怎样裁窗。后者从手册签名到内嵌转发都是 `f32`，没引用一个可为空的无界哨兵值；用 `Some` 提供有界的一侧，用 `None` 保留缺省，再通过扫描器传原值。类型选择默认未写，文档说调用搜索时默认 L2；扫描器的概念默认不等于请求字段已经填入 `Some(L2)`。

`DistanceType` 枚举比三种度量多一个中文标题没提到的 `Hamming`。源码还定义 L2、Cosine、Dot、Hamming 四个变体，并可序列化成小写，复用外部 `LanceDistanceType` 的转换；这个页面讨论最常用的三种语义，不把汉明当成 dot 别名。L2 描述 Euclidean distance，值域 [0, ∞)，按大小和方向一起算；Cosine 值域 [0, 2]，不受向量长度影响，零向量无方向、文档称其无效不可保证作为搜索返回；Dot 是内积，值域 (−∞, ∞)，向量归一化时才与余弦有量纲对应。这里的「distance」包含相似度积分，不等于它反向修订排序含义。

范围端点不是长度，也不是行列偏移量。标准转发单独调用 `scanner.distance_range(query.lower_bound, query.upper_bound)`，与 `filter` SQL、`offset`、`limit`、`refine_factor` 分开。余弦的内部计划有另一对 `candidate_bounds`，存换算后的下上界；它们来自公共请求的边界除以常数，但只替换 ANN 节点，不能用来再次处理已经公开标度的其它分支。它们也没有作为用户请求字段被改写。

`lower_bound` 与 `upper_bound` 的下限是距离的数值约束，而非匹配行的明细。边界在传输中保留 None 的语义，与用户将某个实际阈值设零不同；例如 L2 距离可以因查询和某行完全相同而恰为零，对余弦则零距离对应同方向，两个定义里都不是「未设」。而 Dot 值可正、可负、可为零，过滤时也不要用负值作哨兵来替代缺席。扫描器返回批次的字段封装另有 `DIST_COL` 表示距离列名称；这只是列标识，真实值由行计算和输出计划决定，不作为可过滤请求的下界或上界。

命名空间请求 `convert_to_namespace_query` 以 `lower_bound: vq.lower_bound`、`upper_bound: vq.upper_bound` 和 `distance_type: vq.distance_type.map(|dt| dt.to_string())` 送出。远端 `apply_vector_query_params` 用 `distance_type` 的 JSON 值以及两个界序列化为字段，即便 None 也写 null。这只是边界交接；服务端是否具备慢查询、过滤或老客户端兼容性不能从收到的数值猜测。LM 有自己的约束，不能把标准字段的无损组合当作整体支持矩阵。

另要注意 `DistanceType` 是库根模块的枚举，而 `vector::ApproxMode` 是近似精度偏好的枚举，两者名称相近但无继承关系。图里比较的是公开距离的约定，不包含 LSM 的计划形状或另一种内生向量查询的内部类型。用户正在表达的距离窗口由这组独立字段携带，不是改变了模型维度、索引键或表结构。

## 怎么实现的

### 先设语义，再设数字

`VectorQuery::distance_type(distance_type)` 直接把 `distance_type` 写进请求。较小的距离是 L2 和余弦常用方向；内积要较大；检索 API 的返回对应这种字段语义，文档还特别提醒索引度量必须匹配训练时的类型，不匹配的结果无效。这里没有由宿主读取两侧值、替用户反转比较符或者把一个负内积转换成正距离。若用户想使用 `1 − dot` 那种旧系统习惯，应明确选择与模型协调的度量约定，而不是把目标的数值照搬。

### 范围 setter 是一对普通 Option

`distance_range` 依次将 lower 与 upper 赋到请求，然后返回 `Self`，不在这里判断 L2 的最大值、也不验证两边大小、扫描器列或索引类型。相等边界时标准语义是 `[lower, upper)`：零宽区间没有任何普通实数等于两端而能满足。只有一侧时分别保留另一侧的 None。`test_distance_range` 使用下界零、上界一，读取每批 `_distance`，断言 0 到 1 间更小的半边范围。这个测试不是所有索引上对精确边界取等概率的保障，但验证了采样输出角色。

### 配置在哪一行交接

`configure_scanner` 按照通用设置配置扫描器，之后才到过滤、投影与尾部字段。`scanner.distance_range` 与 `scanner.use_index` 紧邻，而 `scanner.distance_metric` 紧随 `scanner.refine`。源码证实三个概念在调用处各有归属：类型告诉比较方式，index开关管是否走索引，范围控制距离窗口。`VectorQuery` setter 与扫描器是两层，`scanner.distance_range` 不是公开字段的名称，也不要求读者自行实现边界。LM 有完全不同的物理计划入口，不能绕过其校验。

### 精确分支的归属

`create_scanner_plan` 从 `scanner.create_plan()` 拿到首个计划；错误的字段诊断由主机补充此步，不是范围翻译。余弦重写探测应用在该计划里；若存在内部使用平方欧氏排分的候选索引，主机构建第二个计划，只把需要变换的 ANN 节点换回去。注释反复说：外层的 sibling flat 或 exact nodes 没有同样内部比例尺，它们仍按原公共余弦 bounds 过滤，精确回退不应因为 ANN 特殊打分就使用错误截窗。这解释为什么不把全局扫描器一改了事。

### 哪些余弦索引会被识别

`normalized_l2_ann_indices` 不是凭查询中 metric 字符串一概全换。它取 `AnnExecRef` 的 single 或 batch 变体，先确认 MetricType 为 Cosine，遍历该 ANN 所涉及的 index UUID 集合，查 `vector_index_types`，只收 `IvfPq`、`IvfSq`、`IvfRq`、`IvfHnswPq`、`IvfHnswSq`。注释说明这些压缩索引先把向量归一化，公平排名来自内部平方 L2，而 unit 向量的平方 L2 是余弦距离的两倍。Flat cosine 索引做余弦计算，明确不加入该集合；别的度量不受这组换算。

### 两个计划，两套边界

`create_scanner_plan` 看到 `normalized_l2_indices` 非空，构造 `candidate_bounds`，对上下界分别除以 `COSINE_ANN_SCALE`，常量是 `0.5`。有任一界时复制扫描器，再调用 `scanner.distance_range` 设内部界限、重建 `internal_plan`；两边都 None 就 clone 原计划，无需范围平移。主机随后 `normalize_ann_branches(plan, internal_plan, &normalized_l2_indices, candidate_bounds)` 替换。普通 `configure_scanner` 传来的原始界没有因此被丢，脚本按谁需要它选择正确计划。

### normalize_ann_branches 的节点配对

`collect_ann_plans` 从内部计划有序收集普通 ANN 节点，`replace_ann_branches` 则先按公开计划节点决定是否替换。每次从内部队列取一个 ANN 节点，验证 kind、query_count、column、metric_type 和 index UUID 序列一致；若队列用尽或不匹配会返回运行时错误。一个给定 ANN 分支要么全是需重写 UUID，要么不是，若混杂不同标度也拒绝。不是 ANN 的节点会递归处理子节点；`replace_children_if_necessary` 与重建会维持原计划形制，只有受影响的分支改变。

### 何时取内版，何时取外版

`replace_ann_branches` 中比较公开 ANN 查询的 lower、upper 位模式是否等于 `candidate_bounds`；若相同，当前公开节点已经具备可接受的界限，就保留 public plan；否则从 internal plan 取重写界限节点。源码的注释说 Lance 可以已经翻译某些精确回退原边界，所以选择候选节点必须独立，不可只看是否全部是 ANN 就通换。返回所选节点前统一 `scale_distance_column(candidates, COSINE_ANN_SCALE)`，把 `_distance` 从内部尺度换算回来。

### 换算只投影距离列

`scale_distance_column` 如果 schema 没有 `DIST_COL` 就返回原树；有距离列时，遍历所有字段，仅当字段名称等于这个距离列，乘上 f32 的 `Literal` 0.5，其他列原样引用；封装 `ProjectionExec` 替换。到了父计划消费时，距离已是公共余弦标度，不应被重复翻译。真实实现里测得近似和 refine 距离应同公共尺度，外侧范围也按公共值，参见主机测试与注释；不把速率或精度由乘数本身推断出来。

### 公开范围与内部打分不需要同一个假设

用户读到的区间是实际查询度量的 [lo, hi)，不等于拿去粗分估值的区间本身。余弦量化索引内部在 ANN 层用平方 L2 筛选，主机通过转换后的 boundaries 让候选排序条件指向内部尺度；等最终给精确分支或父节点时，又回到公开值域。此换算依赖索引类型、归一化、未压缩分支独立这些条件，不能推广为「任何距离乘零点五都对」。

### LSM 和精确、近似路径的边界

`create_lsm_plan` 里见非空 query vector 就复查选项。有 lower 或 upper 时直接 `unsupported("distance_range on vector search")`，不悄悄丢掉范围继续运行。注释区分 checks 不同用途：范围会改变是否满足，不是调召回，不可以忽略。LM 的不同入口还能用 `normalize_cosine_ann_branches` 给计划归一化输出，但它不会因为提供该函数就支持范围。两路径区别在于谁能维持外部距离承诺。

### 多个查询向量是共享筛选还是回退多计划

`create_plan` 检验多条 query_vector 与列类型；固定宽度列表可进入共享 batch 路径，offset 非零或二进制等会另建并合各子计划。余弦的批量测试对每个 query_index 的距离分别核对公共标度，并检验窄窗口与 refine_factor 组合。此处说明：宿主对范围的内在翻译必须顾及多分支类型。本页未展开还没从依赖得到的算子算法，边界之外不做内核推断。

### 带 `refine_factor` 时的范围仍是公共语义

测试中有 ranging 与 `.refine_factor(1)` 的组合，源码明确 `refinement must not apply public cosine bounds to internal ANN scores`。说明主机的范围算子并非看到精排就换成已经缩小的 ANN 值。范围是用户的条件；精排可以改变哪些最终行保留或排序，但不能只在正确候选上约束而让其它精确部分丢条件。结论限于列出的测试与规划逻辑，所有自定义插件的内部量纲要另行确认。

### 计划归一是否免除了约定陷阱

如果范围不配对应度量，`distance_type` 文档干脆声明结果无效。索引不是检索类型唯一来源；索引型 L2、用户明知自己点积分开算、但随后仅对粗候选改类型，可能尺度错乱而工具难帮你修复。额外索引属性如 `normalized_l2_ann_indices` 查看的是具体索引实例，不是猜用户 embedding 常见配置。零向量问题也在上游说明。规范化解码和替换不能弥补数学定义、查询或索引的错误匹配。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="lancedb-distance-range-metric-scale-curve" data-kind="curve-plot" data-title="区间收窄时返回条数与召回的变化"></figure>

第一步是配请求。在普通近邻的 `limit(8)` 上加 `distance_range(Some(0.10), Some(0.40))`，下上界成为两个 `Some(f32)`，limit 没有被改成别的东西；如果改接 `distance_type(DistanceType::Dot)`，则是写度量变量，不是写归类向量新值。返回结果依然读相同列，请求本身不增添距离列字段，它改的是检索行为。最小请求可只给一项边界，空 requests 会由类型缺省交接到 Lance 的策略里。

第二步是各循环与分支决定。普通扫描器先用 `scanner.distance_range` 填窗口，查路由到查询的普通计划则可能通过 LSM 选项校验拒绝。再看空间搜索计划是否生成在当前度量的内部平方欧氏索引上；若是匹配的压缩 Cosine ANN，则主机拿公开界换一份只对应内部度量的计划。一般 L2、点积或 Flat cosine 不进入这条特定换算查找。对允许的外部接口，后间隔的 bounds、type 也在转换时原样保留。

第三步看行集。假设粗取到六个候选的距离是 .06、.10、.24、.39、.40、.57。窗口取半开，合格的是 .10、.24、.39 三个。limit 若为五，可以少于五；增至十不能把 .06 或 .40 改造成合格。若只存在范围窗口附近真有 T、而索引的候选只选到了 P，不可见 T 仍不会因三行符合就凭空返回；相反粗估计距离与真实距离有误差时，答案是否真落在窗口内还依赖所查路径与原数据。

第四个变化是输出距离的观察标度，应和源文件区别开。若是普通未归一化经 NaN 防护接受的向量，原始数值没被改写；不同索引的分数经主机投影后可成为一致的公共 `_distance`。若实际读到了 RTE LM plan，额外 normalize 的输出可影响最终距离范围呈现，但不会有公开范围支持。一个过滤后只剩 .24 的记录不需要为补 k 而扩大窗口；若要继续第一个窗口外行，那是变更请求语义的新查询。

## 关键取舍

半开区间是筛选的语言。下界允许精确包含，上界排除匹配把相邻区间组织成不重叠分割，这是常见的数轴约定；没读到源实现前，不要凭直觉把 .40 当入选的近似边界。单侧无界则能表达排除极小值、或限制极大值的简单业务；一旦有边界换算，计划的复杂度可见：主机宁可多生成一份计划，也不把公开余弦范围交给内部分数误筛。

同一模型可以兼顾 L2 的标准尺度与压缩索引的平方欧氏内部尺度：代价是规划期需要遍历计划、检查具体索引与配对、做投影归一，不是零成本；但比消费者在多个脚本中手换数字可靠。缓存、数值舍入、用户对无效零向量或模型不匹配的暴露则需要独立认识，别把所有错误统一看成是过滤把行丢了。

## 边界与常见误解

- **范围不是 top-k 的大小条件。** `.limit(5)` 至多五，范围会把数从五往下砍；只有满足至少一行，不能保证凑到 limit。图内按距离分布教学，不拿曲线代替召回率实测。
- **宿主没有为了减法机一律差一点点的数字。** `.06` 不在下界，.40 不在上界，长度或维度不代表范围；实际 f32 舍入由边界真实值影响。
- **余弦归一化并非所有距离都乘同一数。** 主机只为检出的内部平方 L2 ANN 分支归一化，精确 sibling 仍用公共区间；不能把常量塞进自动对所有后端转换的通用帮助方法再假设成功。
- **selector Metric Option None 不等于你匹配的索引是用 L2 训练。** 源码的说明要求明确度量时与训练一致；不同后端默认继承逻辑也不同，不应凭「我忘了写」就换度量。
- **LM 拒绝与正常 RTE 采分是两回事。** 源码专门说范围改变结果，不是可忽略的 recall knob；要读基表另派路径而不是假设某个开关永远可回退。
- **`Hamming` 也是枚举成员。** 其存在不说明图表列得完整，三种常用类型表只用于理解源代码接口约定。

## 源码落点

- [lib.rs](<file:///D:/opensource-repos/vector/lancedb/rust/lancedb/src/lib.rs>)：`DistanceType` 与各度量文档、汉明分支和类型转换。
- [query.rs](<file:///D:/opensource-repos/vector/lancedb/rust/lancedb/src/query.rs>)：`VectorQuery::distance_range`、`distance_type`、请求边界和半开测试。
- [table/query.rs](<file:///D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/query.rs>)：`configure_scanner`、`create_scanner_plan`、`normalized_l2_ann_indices`、计划替换与投影。
- [table/query/lsm.rs](<file:///D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/query/lsm.rs>)：`reject_unsupported` 与基表读边界。
- [remote/table.rs](<file:///D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table.rs>)：`apply_vector_query_params`。

## 参考

- [LanceDB 距离度量类型定义](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/lib.rs)，对照原注释与本地枚举。
- [LanceDB 向量查询实现](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/query.rs)，对照范围与余弦分支。
- 本地 `test_cosine_pq_distance_uses_public_cosine_scale`、`test_distance_range` 是读源码所得测试名，本次不声称运行了这些 Rust 测试。

## 与主核 / AI 的关系

AI 应用常把召回分数用于重排器或提示词。LLM 真正生成依据的是取回文本，距离字段可能被应用做阈值过滤、解释或对照检索结果。在进入这层前，数据库存入箭头批次里的公开距离已经归一化，但向量检索仍随后受索引和采样影响。余弦零点五的读法、内积方向反直觉，都是接检索下游时重要的解释规则；图为主线，详细资源以本机源码为准。
