---
project: lancedb
feature: search-effort-probe-bounds
title: 向量查询参数面板：nprobes、探查上下界与 search_effort 的覆盖关系
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/query.rs
    symbols: [VectorQueryRequest, nprobes, search_effort, minimum_nprobes, maximum_nprobes, validate_search_effort, VectorQuery, ApproxMode]
  - path: rust/lancedb/src/table/query.rs
    symbols: [create_plan, requires_local_namespace_execution, convert_to_namespace_query]
  - path: rust/lancedb/src/table/query/lsm.rs
    symbols: [reject_unsupported]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [apply_vector_query_params]
---

# 向量查询参数面板：nprobes、探查上下界与 search_effort 的覆盖关系

## 先讲个场景

用 IVF 系列索引做向量检索，精度常常不够。最古老的做法是 `.nprobes(20)`：多探几个分区，希望更好的近邻藏在里面。后来面板上多了三组旋钮：`minimum_nprobes(5)` 要求至少探五个分区，`maximum_nprobes(Some(40))` 给自动探查封顶，`search_effort(0.75)` 用一个 0 到 1 的努力度让引擎自己按校准点决定探多少。问题随之而来：几个旋钮能一起拧吗？如果我同时写了 `nprobes(20)` 和 `search_effort(0.25)`，到底听谁的？如果我把 `maximum_nprobes` 显式清成 `None`，它和从未设置是一回事吗？这一页把 `VectorQueryRequest` 上这组字段放在一张面板上，逐条看 setter 的校验、`create_plan` 的下推顺序，以及服务端与 RTE 写层各自的态度。先把面板的层级说清楚：固定值、上下界、努力度是三个年代叠加的机制，不是同一个概念的不同名字。固定值只回答「探多少个分区」，自动探查边界回答「最少允许多少、最多允许多少」，努力度回答「为了目标召回愿意花多少搜索预算」，由内核换算成探查量。因此调参时先把三个问题各自想清楚，再决定用哪一个或几个字段表达，而不是在它们之间随意混填。

<figure class="wiki-viz" data-viz="lancedb-search-effort-probe-bounds-fields" data-kind="struct-layout" data-title="向量请求里探查与努力度字段的布局"></figure>

## 一句话职责

`VectorQueryRequest` 用四个并列的 `Option` 字段表达 IVF 分区探查策略：`nprobes` 是 legacy 固定值，`minimum_nprobes` 与 `maximum_nprobes` 是自动探查的上下界，`search_effort` 是按目标召回定位的校准旋钮；setter 负责做非零、区间与有序校验，`create_plan` 负责在努力度缺席时才下推 `nprobes`，并始终独立下推显式上下界与努力度。

## 机制是什么

### 四个字段并排在同一个请求里

`VectorQueryRequest` 在 `rust/lancedb/src/query.rs` 中声明。紧邻的四个字段是 `nprobes: Option<usize>`、`minimum_nprobes: Option<usize>`、`maximum_nprobes: Option<usize>`、`search_effort: Option<f64>`。默认构造把四个全设成 `None`。字段文档说 `nprobes` 是「legacy number of partitions to search」，Lance 会把两个 bound 设成这个值，但显式 bounds 可以覆盖它；`minimum_nprobes` 未设时用 Lance 默认；`maximum_nprobes` 未设时用 Lance 默认，**零表示请求显式无界的最大值，且在请求与线上表示中都如此**；`search_effort` 是区间 `[0, 1]` 里的初始 IVF 搜索努力度，`None` 保留 Auto 与固定 `nprobes`，任何显式值覆盖 `nprobes` 并保留显式的最小、最大值边界。

### legacy nprobes：固定值，只能被努力度停用

`VectorQuery::nprobes(usize)` 在 `nprobes == 0` 时返回 `Error::InvalidInput`，消息是 "nprobes must be greater than 0"；否则写入 `Some(nprobes)`。它不触碰上下界：测试 `test_nprobes_validation` 连续写 `30`、`1`、`50`，每次都断言 `minimum_nprobes` 与 `maximum_nprobes` 仍为 `None`，注释写 "Legacy probe counts remain independent until Lance resolves them."。文档说若未调用此方法则使用 Lance 的自适应探查默认，并建议对实际数据做基准测试找出能得到目标召回的最小值。远端 HTTP 与命名空间下推都保留这个字段。

### 上下界：最小值必须大于零且有上限约束

`minimum_nprobes(usize)` 拒绝零值，消息 "minimum_nprobes must be greater than 0"；随后如果请求里已有非零的 `maximum_nprobes`，且新最小值大于它，则报 "minimum_nprobes must be less than or equal to maximum_nprobes"。校验通过才写入。文档的道歉式细节在两处：它只在 IVF PQ 索引上被使用，没有索引时被忽略；设为每个已索引向量查询都会搜索的分区数——这是调用方给的下界承诺。

`maximum_nprobes(Option<usize>)` 则把参数解释为三种语义：`None` 时结果是 `Some(0)`，即显式重置为无界；`Some(0)` 被拒绝，消息 "maximum_nprobes must be greater than 0"；非零值若小于已有的 `minimum_nprobes`，报 "maximum_nprobes must be greater than or equal to minimum_nprobes"。源码注释解释：保留显式重置与从未设置的差别，因为请求协议已经用零表示无界最大值。测试 `test_setters_getters` 断言 `.maximum_nprobes(None)` 后 `request.maximum_nprobes == Some(0)`，而另一个只调了 `maximum_nprobes(Some(20))` 的查询其 `minimum_nprobes` 仍是 `None`。最大值的文档说它涨到超过最小值的那部分只会在初始搜索不够结果时才被搜，边界在每个 index segment 上同时作用于初始与后续探查，并不会关闭 Auto probing，窄过滤时能多花时间避免假阴性。

### search_effort：显式值压住 legacy，但不动上下界

`search_effort(impl Into<Option<f64>>)` 把值经 `Into` 转成 `Option<f64>` 写入请求，再调 `validate_search_effort`。校验只有一条：`Some(effort)` 必须 `is_finite()` 且在 `0.0..=1.0` 内，否则 `InvalidInput`，消息 "search_effort must be finite and in [0, 1], got {effort}"。因此 `NaN`、正负无穷、负数、超过 1 的值都被拒。传入 `None` 把它复位成 `None`。docstring 的覆盖规则要逐字读："Any explicit value, including 0.5, overrides [`Self::nprobes`] regardless of setter order. Explicit minimum and maximum bounds still apply."——不管先写谁，只要 effort 是 `Some`，`nprobes` 就不起作用；而最小、最大两个 bound 依旧生效。测试 `test_setters_getters` 用 `nprobes(20)` 后接 `search_effort(0.5)`，断言两个字段都在请求里存着（`search_effort: Some(0.5)` 与 `nprobes: Some(20)`），因此覆盖不是 setter 清空字段，而是留给 `create_plan` 裁决。

### 校准点的含义

docstring 说 `None` 的默认解析为 0.5，即保留 Auto probing；努力度 0 表示从调用方的最小值起步，1 表示在调用方最大值内搜索全部分区。0.1 和 0.25 针对 L2、余弦、点积三种度量在 k 至多 100000 的场景，分别瞄准经验平均分区路由召回 80% 与 90%；这是校准边界，不是对 k 的限制。Hamming 与更大的 k 保持未校准行为，其他值在各档位之间插值。候选太少时后续探查可能继续。最后一句重要：它不改变 refine 与 HNSW 的 `ef`，也不是召回保证。`create_plan` 只是把原值交给 `scanner.search_effort`，这些档位行为都在 Lance 内核。

### 不是面板成员但容易混淆的邻居

同一请求结构里还有 `ef: Option<usize>`（refine 阶段给 HNSW 的候选数，默认 `1.5 * limit`）、`refine_factor`（后过滤候选放大倍数）、`query_parallelism`（IVF 分区搜索并发，支持 `-1`、`0`、`1`、正数，`<-1` 报错）、`lower_bound`/`upper_bound`（返回距离的区间过滤）、`approx_mode: Option<ApproxMode>`。`ApproxMode` 在 `rust/lancedb/src/lib.rs` 定义，有 `Fast`、`Normal`（默认）、`Accurate` 三档，字段文档与 `approx_mode` 方法文档都说它目前只被 RQ 量化索引（如 IVF_RQ）和 HNSW 子索引的预过滤搜索使用（`Fast` 启用 ACORN 遍历），其余索引忽略。它与 `search_effort` 是两个不同维度的速度/精度旋钮。`ef` 与 `refine_factor` 在 `configure_scanner` 里下推，而四个探查字段在 `create_plan` 的 `nearest` 之后立即下推。

<figure class="wiki-viz" data-viz="lancedb-search-effort-probe-bounds-matrix" data-kind="matrix-grid" data-title="参数组合与实际下推的探查调用矩阵"></figure>

## 数据结构长什么样

### 四个 Option 并排的类型

`VectorQueryRequest` 的四个字段都是独立 `Option`，同处一个结构体且由 `#[derive(Debug, Clone)]` 支持克隆。`nprobes: Option<usize>`、`minimum_nprobes: Option<usize>`、`maximum_nprobes: Option<usize>` 用无符号整数，零在 setter 层被拦截，但 `maximum_nprobes` 的零在请求里合法且专指无界。`search_effort: Option<f64>` 是浮点，任意显式值要过有限性与闭区间校验。`None` 的含义各字段不同：对 `nprobes` 和 `search_effort` 是未设，对两个 bound 也是未设而用 Lance 默认，但对 `maximum_nprobes` 来说，经 setter 调用得到的 `Some(0)` 才表示调用方明确要求无界。

### 请求在 Builder 之间怎么流动

`table.query().nearest_to(...)` 产生 `VectorQuery`，构造时 `VectorQueryRequest::from_plain_query` 用 `base` 加上 `..Default::default()`，四个字段是 `None`。setter 都按值消费 `self` 并返回 `Self` 或 `Result<Self>`；`nprobes`、`search_effort`、`minimum_nprobes`、`maximum_nprobes` 四个返回 `crate::Result<Self>`，链式调用要用 `?`，而 `approx_mode`、`ef` 返回普通 `Self`。每次成功调用的效果都是改一个字段，不改其他三个。`VectorQuery::into_request()` 与 `current_request()` 可把字段结构取出；`into_plain()` 则丢弃向量部分只留基请求。

### 校验错误的枚举形态

校验失败统一是 `Error::InvalidInput { message: String }`。四条消息连同错误码在测试里被逐字比对：`nprobes must be greater than 0`、`minimum_nprobes must be greater than 0`、`minimum_nprobes must be less than or equal to maximum_nprobes`、`maximum_nprobes must be greater than 0`、`maximum_nprobes must be greater than or equal to minimum_nprobes`、`search_effort must be finite and in [0, 1], got {…}`。校验顺序有先后：先判零再判交叉，所以 `minimum_nprobes(0)` 收到的是大于零的消息而不是序关系消息。错误在构造查询时返回，不会发送任何请求——远端测试用会 panic 的 handler 确认非法努力度不触发 HTTP。`validate_search_effort` 的签名是请求对象上的 `pub(crate)` 方法，返回 `crate::Result<()>`；它只读 `self.search_effort`，不修改字段，因此同一个请求在 `create_plan`、命名空间翻译和远端校验里都可以重复调用，结论一致。`minimum_nprobes` 与 `maximum_nprobes` 的交叉检查却在不同方法里分别写一遍：前者的方法检查已有最大值，方向是「最小值不大于非零最大值」；后者的方法检查已有最小值，方向是「最大值不小于最小值」。两者处理零值的方式刻意不对称——最小值拒绝零，最大值则把零视为调用方要求的无界。

### 线上与命名空间形态的保真

`VectorQueryRequest` 序列化没有统一结构体；它经两条宿主路径翻译。命名空间 `QueryTableRequest` 的向量字段在 `convert_to_namespace_query` 里映射，测试显示它分别保留 `nprobes: Some(20)`、`minimum_nprobes: Some(5)` 与 `maximum_nprobes: None`、`maximum_nprobes: Some(10)` 与 `minimum_nprobes: None`，以及带 `nprobes: Some(8), minimum_nprobes: Some(20), maximum_nprobes: Some(20)` 的组合和 `maximum_nprobes: Some(0)` 的无界值，逐字段相同。远端 HTTP 的 JSON 体由 `apply_vector_query_params` 写：只有字段为 `Some` 时才写对应键，`search_effort` 不发时键缺席。`search_effort` 与 `minimum_nprobes` 在请求上是并列存在的，然而 Rust 的 `Option<f64>` 与 `Option<usize>` 本身并不记录「调用方先写了哪个」；setter 也不把 effort 转换为对 nprobes 的改写。因此同一个 `VectorQueryRequest` 可以在 `nprobes` 装着一个旧值的同时把 `search_effort` 设成 `Some`，这个「双轨」状态是合法的数据类型，只有到 `create_plan` 才按规则决定谁进入 `scanner`。两个 bounds 则是独立的 `Option<usize>`，它们的含义与 effort 是否有值无关，因此 `VectorQueryRequest` 上的探查面板可以准确描述为「一个 legacy 固定值、两个独立的自动探查边界、一个目标导向的努力度」。这个「零有含义、未设不写」的约定是现代面板里最容易忽略的数据形态。

<figure class="wiki-viz" data-viz="lancedb-search-effort-probe-bounds-curve" data-kind="curve-plot" data-title="努力度的档位与探查数增加时召回与耗时的两条曲线"></figure>

## 怎么实现的

### setter 层：先写再验，失败不留半成品

四个方法都以 `mut self` 接收并返回 `Result<Self>`。`search_effort` 先赋值 `self.request.search_effort = search_effort.into()`，再 `self.request.validate_search_effort()?;`；如果校验失败，这个临时 `self` 被丢弃。由于 Builder 按值消费，调用方的原变量不受影响，链式 `?` 直接向上传播 `InvalidInput`。`nprobes` 直接判零。`minimum_nprobes` 在写入前查已有的 `maximum_nprobes` 是否为非零且更小。`maximum_nprobes` 先校验非零，再查是否小于已有 `minimum_nprobes`，通过后写 `Some(maximum_nprobes.unwrap_or(0))`——这一行把 `None` 折叠为 `Some(0)`。

### 本地路径：create_plan 里的四个独立 if

真正的推演在 `table/query.rs` 的 `create_plan` 里。当请求是向量查询且向量列已解析时，先用 `scanner.nearest(&column, query_vector, top_k)` 注册近邻搜索与 k，其中 top_k 是 `limit.unwrap_or(DEFAULT_TOP_K)` 加 offset 并上限到行数（至少 1）。随后 `if let Some(approx_mode) = query.approx_mode` 下推近似模式。探查面板的代码紧随其后：

1. `if query.search_effort.is_none()` 且 `let Some(nprobes) = query.nprobes`：如果 `query.maximum_nprobes == Some(0)`，调用 `scanner.minimum_nprobes(nprobes)`；否则 `scanner.nprobes(nprobes)`。这是整段中唯一依赖 effort 的判定。
2. `if let Some(minimum_nprobes) = query.minimum_nprobes { scanner.minimum_nprobes(minimum_nprobes); }`——无论 effort 是否为 None 都会执行。
3. `if let Some(maximum_nprobes) = query.maximum_nprobes.filter(|nprobes| *nprobes != 0) { scanner.maximum_nprobes(maximum_nprobes); }`——零在这里被过滤掉，因为零的含义是无界而不是真的设上界为零。
4. `if let Some(search_effort) = query.search_effort { scanner.search_effort(search_effort)?; }`——`scanner.search_effort` 返回 `lance::Result`，用 `?` 向 `crate::Result` 传播。

读这段代码能得到三条确定的宿主行为：effort 是 Some 时 legacy `nprobes` 的有效性被取消，且与调用顺序无关；minimum 与 maximum 不受 effort 影响；靠近 legacy 的某些特定组合（如 `nprobes=8` 加 `maximum_nprobes(Some(0))`）会让 `nprobes` 被翻译成最小值的设置，而不是传零给 maximum。这三条正是测试 `test_namespace_query_probe_pushdown_compatibility` 与远端测试系列覆盖的语义。

### 多向量批次与单向量路径

`create_plan` 先处理多查询向量：若 `query.query_vector.len() > 1`，会做维度一致性检查，并依据向量列是列表类型还是定长列表类型决定走单个 flat scan 的 batch 路径，还是为每个向量构造一个把 `query_vector` 缩成单个的子查询、递归 `create_plan` 后合成多向量计划。如果是后者，每个子查询克隆了原来的 `VectorQueryRequest`，四个探查字段与 `search_effort` 随之复制，所以 effort 覆盖、上下界校验对每一路一致。batch 路径则把整组向量拼成一个 FixedSizeList 供 Lance 批量消费，参数面板仍是一组字段对应整批。`approximate` 下推的 `scanner.approx_mode` 在分叉前设置，确保两条路径看到相同模式。

### 下推判定：requires_local_namespace_execution 对努力度说不

当前已看的地方是命名空间能力协商。`requires_local_namespace_execution` 在匹配 `AnyQuery::VectorQuery` 时，如果 `approx_mode.is_some()`、`search_effort.is_some()` 或 `query_parallelism.is_some()` 就返回 `true`，迫使查询留在本地执行。`convert_to_namespace_query` 里对 `search_effort` 有 `Some` 就直接返回 `NotSupported`，消息为 "namespace QueryTable does not support search_effort; execute the query locally"；`query_parallelism` 同样被拒。注释解释 QueryTable 协议无法表达 `approx_mode`、`search_effort`、`query_parallelism` 等。与 effort 不同，`nprobes`、`minimum_nprobes`、`maximum_nprobes` 被允许下推，并原值转发为 `NsQueryTableRequest` 的对应字段。`can_execute_namespace_query` 还先检查连接是否支持 `QueryTable` 且数据集没有自动路由的 RTE 写规格；任一不满足就本地执行。

### 远端 HTTP：原样写体，不支持并发参数

`apply_vector_query_params` 在写入前调用 `validate_vector_query_options`：它复核 `validate_search_effort()` 与 `validate_query_parallelism()`，并对任何 `query_parallelism.is_some()` 返回 `NotSupported`，消息是 "Enterprise vector search does not support query_parallelism"。随后把 `nprobes`、`minimum_nprobes`、`maximum_nprobes`、`search_effort` 中为 `Some` 的写为同名 JSON 键。测试 `test_query_vector_search_effort_wire` 用参数化用例验证 `None`、0、0.1、0.25、0.5、0.75、1 都能随 `nprobes(7), minimum_nprobes(2), maximum_nprobes(Some(8))` 出现在请求体里，而未设 `search_effort` 时该键不存在；非法用例 `-0.1, 1.1, NaN, INFINITY, NEG_INFINITY` 在构造阶段就被拒，不触发 HTTP handler。`test_query_vector_nprobes_zero` 确认 `nprobes(0)` 在发送之前被拦截。

### RTE 写层的 LSM 路径：接受 bounds，拒绝 effort

表带 RTE 写规格且请求没设 `use_rte(false)` 时，`create_plan` 把查询交给 `lsm::create_lsm_plan`，后者一开始就调 `reject_unsupported`/类似校验。代码注释与错误条件包括：`query_parallelism.is_some()` 报 "query_parallelism on vector search"；`search_effort.is_some()` 报 "search_effort on vector search"，`lower_bound` 或 `upper_bound` 存在报 "distance_range on vector search"，`!query.use_index` 报 index-only。测试 `search_effort_is_not_silently_ignored` 用带 `search_effort: Some(0.5)` 的向量查询断言错误消息同时含 `search_effort` 与 `un-compacted RTE`。LSM 的向量构建器里：`if let Some(nprobes)` 分支保持同样的「`maximum_nprobes == Some(0)` 则设最小值、否则 `scanner.nprobes(nprobes)`」；`minimum_nprobes` 与去零后的 `maximum_nprobes` 仍分别调用；`search_effort` 根本没被写入 scanner，因为被提前拒绝。这是 RTE 未收敛层上的兼容边界。

### 两实例环境与远端返回形态

读取嵌入 Index 与远端返回在宿主是两条实现，但参数面板的构造共用 `VectorQuery` 的 setter。某些带 `fast_search` 与 `max_batch_length` 的执行路径还会依据 `query.lower_bound/upper_bound` 做余弦 ANN 上下界的内外比例换算（见 `create_scanner_plan`），这属于距离过滤字段，不影响四个探查字段。向量请求的投影与距离别名也不影响探查字段。

## 一次操作里数据怎么变

### 起点

`table.query().nearest_to(vec)?.limit(10)` 返回 `VectorQuery`，`current_request()` 可观察到 `nprobes`、`minimum_nprobes`、`maximum_nprobes`、`search_effort` 全为 `None`，其余字段用默认值。执行时 `create_plan` 的四个分支都不进入，`scanner` 可观察的计划取决于 Lance 的默认自适应探查。

### 只设 nprobes(20)

调用成功后 `nprobes = Some(20)`，两个 bound 与 effort 仍是 `None`。本地 `create_plan` 走 `search_effort.is_none()` 成立、`maximum_nprobes != Some(0)`，于是 `scanner.nprobes(20)` 被调用。远端 HTTP 请求体得到 `nprobes: 20`；命名空间下推的 `nprobes: Some(20)`。如果随后对同一个已消费的 `VectorQuery` 再设 `search_effort(0.25)?`，字段变为 `search_effort: Some(0.25)`，`nprobes` 依然 `Some(20)`；执行时第一步的分支因 effort 非空而跳过，调用序列只剩 `search_effort(0.25)?`。若再把 effort 设回 `None`，请求字段回到 `None`，覆盖解除，下次执行又会走 `scanner.nprobes(20)`。

### 设 minimum_nprobes(20) 后设 maximum_nprobes(Some(10))

第一次调用成功，字段 `minimum_nprobes = Some(20)`。第二次尝试因为 `10 < 20` 返回 `InvalidInput`，原 Builder 不变；但先写 10 再写 20 会在 `minimum_nprobes(20)` 处失败，消息要求 min 小于等于 max。改为 `maximum_nprobes(Some(20))` 则成功，两者都存于请求。执行时两个 bound 独立下推，调用 `scanner.minimum_nprobes(20)` 与 `scanner.maximum_nprobes(20)`。若合法情况下还带 `search_effort(1.0)`，调用完两个 bound 后再执行 `scanner.search_effort(1.0)?`；三者在同一个 `nearest` 之后顺序发出。

### 显式无界

`.nprobes(20)?.maximum_nprobes(None)?`：字段变成 `nprobes = Some(20)`、`maximum_nprobes = Some(0)`。本地 `create_plan` 在 effort 为 None 时进入 `maximum_nprobes == Some(0)` 分支，改为调用 `scanner.minimum_nprobes(20)`，不再调用 `scanner.nprobes`，也不调用 `scanner.maximum_nprobes`。远端 JSON 发出 `nprobes: 20` 与 `maximum_nprobes: 0`；命名空间翻译保留 `maximum_nprobes: Some(0)`。

### 从起点到创建计划

`table` 上先构造普通查询，再由 `nearest_to` 升级为向量查询，此时 `VectorQueryRequest` 的四个探查字段还是 `None`，而 `base.limit` 可能已经是 `Some(10)`。`create_plan` 收到的是 `AnyQuery::VectorQuery`，先用 `resolve_vector_column` 确定向量列，再算 `top_k` 进入 `scanner.nearest`，随后才轮到探查面板。若调用中途出错，例如向量维度不对或努力度非法，`create_plan` 不会被调用，数据从「请求字段待填」直接结束，不进入计划阶段。

### 远端与命名空间服务端各自的结果

带 `search_effort(Some(0.75))` 的请求在命名空间连接上会被 `requires_local_namespace_execution` 判为需要本地执行，不会进入 `convert_to_namespace_query` 的错误分支；若代码直接调用转换而绕过判定，则收到含 "search_effort" 的 `NotSupported`。在 `RemoteTable` HTTP 路径上，使其通过设置者校验后，请求体含 `search_effort: 0.75` 与任何显式 bounds/nprobes，实体按服务端方式返回，客户端只写字段不改写值。

### 出错的瞬间

`search_effort(2.0)` 或 `f64::NAN`、`minimum_nprobes(0)`、`maximum_nprobes(Some(0))` 各在 setter 里返回 `InvalidInput`，结构没有任何变化，执行流不启动，HTTP 不发送；`nprobes(0)` 同样。构建成功后在 RTE 写层执行带 `search_effort` 的查询，则会在 `create_plan` 更早的 LSM 路由处返回 `NotSupported`，并提示改 `use_rte(false)` 或去掉该选项——这一错误发生在任何 scanner 方法调用前。

## 关键取舍

### 为什么既保留 legacy nprobes 又加 bounds 与 effort

`nprobes` 是历史 API，简单直接：设一个固定值，让 Lance 在它附近自适应。可它显示不了「至少探五个、至多四十个」这种两侧约束，也没有表达「80% 召回」这类目标。于是增加 `minimum_nprobes`/`maximum_nprobes` 给细粒度控制，重点是为窄过滤兜底多给候补空间；`search_effort` 则是更高层的目标导向旋钮，用户给 0.1 或 0.25 表达目标召回档位，由引擎按度量与 k 插值。三者并存的历史包袱就是需要明确覆盖关系，源码选择让 effort 压住 legacy、bounds 保持独立，新旧 API 可以渐进迁移。

### 为什么覆盖在 create_plan 而不是 setter

如果 `search_effort(0.5)` 的 setter 顺手把 `nprobes` 字段清成 `None`，那么把 effort 再设回 `None` 时就无法恢复先前想要的固定值，测试中断言字段并列保存也正是这个意图。让 setter 仅记录意图、在执行计划处裁决，使参数的最终解释集中于 `create_plan`，相同请求交给不同后端或 RTE 路径时，宿主侧只声明各参数在场与否，覆盖判定规则对本地与远端实现的字段转发保持简单。

### 为什么 effort 不允许下推命名空间

`requires_local_namespace_execution` 的注释给出理由：命名空间 QueryTable 协议无法表达 `search_effort`、`approx_mode`、`query_parallelism` 等。若强行转发后静默丢弃，用户调了 0.9 以为高召回，实际跑的是默认档；若悄悄本地执行，则混合部署里有的查询去了服务端有的留在客户端，性能与一致性难以预测。显式返回 `NotSupported` 并提示本地执行是更诚实的失败。相对地，`nprobes` 与 bounds 的协议表示存在并被按原值转发，所以支持下推。

### 为什么 RTE 写层拒绝 effort

LSM 扫描器读取未收敛的 memtable 与 SSTable 并需与基准索引合并，其向量臂只实现了固定 nprobes 与 bounds 的翻译，未实现 effort。源码宁可返回「不支持」也不静默忽略努力度，正如测试名 `search_effort_is_not_silently_ignored`。不想受此限，可用 `use_rte(false)` 显式只读基准表，或等 RTE 数据收敛后通过 `optimize` 改写，但后者属于表维护流程。

### 曲线的不对称

努力度从 0 到 1 的五个校准点不是线性等距的召回目标：0.1 已经指向约 80%，0.25 约 90%，1 是上界内全扫。文档提醒这是经验平均的量，针对特定度量与 k 范围校准；Hamming、超大 k、refine、HNSW ef 均不在此校准内，也不是召回保证。使用时不要把它理解为 SLA；需要精确结果仍然只有穷举或足够大的索引搜索加验证。

### 参数面板的直觉与源码实际

很多第一次接触这组 API 的人会把「探查数」当成唯一的旋钮：调大它总能多找到一些邻居，调小它就更快。这种直觉只对一半：固定 `nprobes` 只在没有努力度时算数，自动探查还受两个边界约束。另一些开发者则会误以为把 `search_effort` 设上就等于「自动决定一切」，可文档明确说显式的最小和最大探查数边界仍然生效，努力的插值、起始位置与合格上限都围着调用方给的边界展开。还有人把 `maximum_nprobes` 当作硬编码的上限；文档说它只在初始搜索未返回足够结果时才允许向最大值方向继续探查，并不会禁止引擎为了足额返回而使用上限内的全部预算。把这三层（固定、边界、努力度）分开理解，面板上的每个字段才不再是同义词。

### 与 `approx_mode`、`ef` 的协作

`search_effort` 与 `approx_mode` 在 `create_plan` 里相邻下推：`approx_mode` 先，探查面板后。它们互不覆盖，一个作用于 IVF 分区选择的数量，一个作用于 RQ/HNSW 等索引的图遍历或量化近似策略。`ef` 与 `refine_factor` 则在 `configure_scanner` 里下推，作用于候选精排阶段。因此在一条查询上同时设置多个旋钮完全合法，只是它们作用于检索流水线的不同阶段，不能简单互相替代。调优时要先确定瓶颈在分区选择、近似遍历还是精排，再选择对应的一组参数。

## 边界与常见误解

- **`maximum_nprobes(None)` 不是「清回未设置」**：它写 `Some(0)`，表示显式无界。真正未设置的状态只有从未调用过（或手动构造结构体时留 `None`）能产生。
- **`Some(0)` 在 `maximum_nprobes` 字段里表示无界，但 setter 的 `Some(0)` 是非法**：公开方法只接受 `None` 或正整数；请求字段上的零是内部/线上的无界哨兵，`create_plan` 会过滤它不下推 `scanner.maximum_nprobes`。
- **`search_effort(0.5)` 同样压住 `nprobes`**：文档说的是 "an explicit value, including 0.5, overrides nprobes regardless of setter order"，不要误以为 0.5 等价于「没设 effort」而仍使用固定探查数。
- **effort 不改变 bounds**：`minimum_nprobes`/`maximum_nprobes` 在 `search_effort` 设了之后仍分别下推；effort=0 从已知最小值起步、effort=1 在上界内全扫是文档说法，具体分区路由在内核。
- **effort 不改变 refine 与 HNSW `ef`**：两者是后过滤候选数与精排参数，另有下推位置（`configure_scanner`）。`approx_mode` 是第三套速度/精度旋钮，只影响特定索引。
- **`minimum_nprobes`/`maximum_nprobes` 只在 IVF PQ 索引上有意义**：文档说没有索引时被忽略；它们不是过滤行的谓词，也不是控制 HNSW 图遍历深度的 `ef`。
- **校验失败一律返回 `InvalidInput`**：零值、交叉约束、努力度范围失败都发生在 Builder 方法里，不会发出请求；与 RTE 上 effort 被拒返回的 `NotSupported` 不是同类错误，前者是参数写错，后者是当前执行路径不支持。
- **命名空间下推不支持 effort、approx_mode、query_parallelism**；支持 nprobes 与两个 bound。以 `requires_local_namespace_execution` 为准，不要假设「能构造就能下推」。
- **远端 Enterprise 不接受 `query_parallelism`**：`validate_vector_query_options` 返回 `NotSupported`。`search_effort` 的合法值则进请求体。
- **本页只到调用交接处**：`scanner.search_effort`、`scanner.nprobes`、`scanner.minimum_nprobes`、`scanner.maximum_nprobes` 在 Lance 内核里如何组合、插值或自适应探查，宿主不做承诺。页面中两条曲线是示意，不是实测数据。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/query.rs` | `VectorQueryRequest` / `nprobes` / `search_effort` / `minimum_nprobes` / `maximum_nprobes` / `validate_search_effort` | 四个字段、四个 setter 与校验 |
| `rust/lancedb/src/lib.rs` | `ApproxMode` | 另一组速度/精度枚举及其适用索引说明 |
| `rust/lancedb/src/table/query.rs` | `create_plan` / `requires_local_namespace_execution` / `convert_to_namespace_query` | 本地下推顺序、覆盖关系与命名空间可表示性 |
| `rust/lancedb/src/table/query/lsm.rs` | `reject_unsupported` | RTE 写层对 effort、similarity 等选项的拒绝 |
| `rust/lancedb/src/remote/table.rs` | `apply_vector_query_params` | 远端 JSON 的参数写入与 effort 合法性复核 |

## 参考

- [LanceDB 官方文档](https://docs.lancedb.com/)
- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)
- [Lance 索引文档](https://lancedb.github.io/lance/)

## 与主核 / AI 的关系

主核 `engine/db/` 的 ANN 搜索参数一般直接打包成搜索选项交给索引实现；LanceDB 这一面板的有趣之处在于它把三代参数并存与覆盖规则放在请求字段里，用 `create_plan` 的顺序 if 形成优先级，并把不同后端的可表达性差异显式暴露（本地支持 effort、命名空间不支持、RTE 写层不支持）。对 RAG 或推荐服务，如果你的查询落在嵌入式或允许本地的路径上，用 `search_effort` 依照 0.1/0.25 的 80%/90% 校准点起点调优，比猜一个 `nprobes` 更有依据，但记住它不是召回保证；窄过滤时同时设 `minimum_nprobes` 与较大的 `maximum_nprobes` 让自动探查有兜底空间。若使用命名空间下推服务端或 RTE 表，则改用 `nprobes` 与两个 bound，并清楚 `maximum_nprobes(None)` 会把 nprobes 翻译成最小值语义（在 effort 缺席时）。把「我写了哪些参数、请求实际带了哪些字节、哪一层会拒绝」三张清单对齐，才能避免以为调了高召回却仍走默认档。
