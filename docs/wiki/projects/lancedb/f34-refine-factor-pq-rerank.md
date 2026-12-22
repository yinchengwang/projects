---
project: lancedb
feature: refine-factor-pq-rerank
title: refine_factor 与 ef：PQ 候选放大和 HNSW 重排宽度的交界
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/query.rs
    symbols: [VectorQueryRequest, VectorQuery, refine_factor, ef, postfilter, distance_type]
  - path: rust/lancedb/src/table/query.rs
    symbols: [create_plan, configure_scanner, convert_to_namespace_query]
  - path: rust/lancedb/src/table/query/lsm.rs
    symbols: [create_lsm_plan, LSM_OVERFETCH_FACTOR]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [apply_vector_query_params]
---

# refine_factor 与 ef：PQ 候选放大和 HNSW 重排宽度的交界

## 先讲个场景

想找一个与查询语义最接近的答案，系统却总把真正合适的第 8 条排在第 11 位。索引里为了装得快，把向量压成了短码，粗检索拿短码算距离：差一点排在前面，好的被挤在边界外。如果想再多看一些，是不是只要把返回条数改大？这确实能扩大视野，却让调用者最后还要自己丢弃多余的十条正文，而且改变了对外承诺的返回数量。另一种做法是在不改变返回上限的前提下，告诉检索阶段先把候选池扩大，再基于原始向量重新看一次顺序。这样，用户需要区分「我要十条」与「我愿意为十条检查四十条」两件事。两个旋钮彼此相邻，却各有归属：PQ 的候选倍数让同一个搜索请求变宽；图索引还有自己的重排候选宽度。返回值、索引输出、过滤剩余条数与被放弃的候选，在四个地方有不同的名字和含义。

<figure class="wiki-viz" data-viz="lancedb-refine-factor-pq-rerank-steps" data-kind="step-machine" data-title="从粗检索多取候选到真实距离截断的推进"></figure>

## 一句话职责

`refine_factor` 让 IVF PQ 检索以返回上限的倍数提出候选，再以真实未压缩向量改进排序；`ef` 是另一个针对 HNSW 重排候选宽度的参数，二者都只交接到构建器，不把宿主写成执行量化、重算距离的内核。

## 机制是什么

### 它解决什么

第一，量化压缩使距离有误差，只按估计距离截断可能错丢应进前列的行。宿主文档把 `refine_factor` 定义为让 ANN 先取 `limit * refine_factor` 的行，取回未压缩值并按真实距离重排，保留最近的 `limit` 行。第二，后过滤在已有近邻上套用条件，可能把合格行全部筛掉，剩余不足 `limit`；文档在 `postfilter` 下特别说明更大的倍数有机会找回被取消的行。第三，它允许在保持最终窗口大小的前提下调探查的宽度，而不是让调用者自己改 limit 再做二次筛选。

### 它不解决什么

它不保证全局精确，候选池已错就直接失去机会；不负责召回率定义或默认值调优，文档仅给行为与经验方向；也不把 `ef` 当 PQ 的倍数，`ef` 的文档明确针对 HNSW；它不保证所有索引都执行相同的重排算法；额外候选不会把粗排名次自动当成真实距离，最后是否多返回由基础 limit 与扫描器分页边界共同决定。对于过滤后剩余多少、候选读哪些列，本页只落在参数交接处，不推演内核的内部实现。

### 上下游是谁

上游是 `VectorQuery` 的 setter，把值写进 `VectorQueryRequest`，上限为本查询的 `limit` 而非 `add_query_vector` 的条数。中间是 `create_plan` 划分执行路径、`configure_scanner` 交接值；`scanner.refine` 与 `scanner.ef` 属于 Lance 接口。外部路径有命名空间翻译与 HTTP 查体。`search_effort` 的文档明确不改变 refinement 与 HNSW 的 `ef`；`fast_search`、`use_index` 则是扫描策略，不是同一类调参。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="lancedb-refine-factor-pq-rerank-pool" data-kind="collection-state" data-title="重排阶段候选集合的入池、入选与截断"></figure>

`VectorQueryRequest` 的通用部分放在 `base: QueryRequest`：`base.limit: Option<usize>` 与 `base.offset: Option<usize>` 是结果窗口；`base.prefilter: bool` 问的是过滤时序。它们不表示候选行的容器。真正的调参字段与 `nprobes`、`distance_type`、`approx_mode`、`use_index` 并列。`refine_factor: Option<u32>` 存倍数，`None` 表示宿主没有请求过调参；`ef: Option<usize>` 存图检索重排宽度，同样默认 `None`。二者带各自文档和约束，是可独立设置的值，不是共享的 alias。

`ef` 的存在尤其容易误认：查询字段原文写着 HNSW refine step 要返回多少候选，默认是 `1.5 * limit`。这是工厂文档的说法，不是宿主用整数上限自动算出的 `request.ef`。默认构造仍然把 `ef` 与 `refine_factor` 分别赋 `None`，没有事先算一个数塞进去。`VectorQueryRequest` 是 Rust 请求描述而非磁盘格式，本页不把 Rust 字段布局与存储字节混为一谈；这里的集合模型只是解释参数如何改变语义，不含内核候选池的数据结构、内存布局或内存占用。

外加候选池宽度之外，`QueryRequest` 里还保留 offset 与 prefilter 两个字段。前者用于跳过靠前那一段，后者决定过滤相对于检索的时序。过滤不是按距离另开一个小窗口，锁定上下界的职责由后面的 `distance_range` 承担；选哪列则另有 `column`。这些参数共同作用于同一次读，但语义和存放位置不应混同。

命名空间翻译 `NsQueryTableRequest` 保留 `refine_factor: vq.refine_factor.map(|r| r as i32)` 与 `ef: vq.ef.map(|e| e as i32)`；同时还有上下界、度量和兜底布尔。远端 HTTP 的 JSON 查体也单独写 `refine_factor` 与 `ef`，即使它们是 `None` 也落成 null。因此线上看的是字段名及其序列化形态，不能由 `Option` 直接换算出最终深度的上限，也不能把不同后端的请求形状混成一个类型。

这里还要区分三种「多少」。第一是请求里的上限，例如 `limit(5)`，答复条数不应超过窗口要求；第二是内部考虑多少候选，由候选倍数、取数策略及过滤器等共同决定；第三是过滤之后真正合格多少行，可能比前两者都少。三者不是可以互相替代的容量数字。实际内核也可能被表大小、过滤与分页等条件限制，候选数不是承诺的记账结果。示意集合只把这些不同角色分开，不宣称某个索引先将全部候选在内存中存满，再进行下一步。

`QueryRequest` 的 `postfilter` 文档对 `refine_factor` 作了运行阶段说明：后过滤发生在 refine 阶段。这是与过滤剩余条数的直接关联。它是文档所给时机，宿主自己在参数转发前后不执行精确重排，也不持有跨引擎行集合；路径以外的主体只写源码能证明的边界。

## 怎么实现的

### setter 只写字段，不提前替内核选值

`VectorQuery::refine_factor` 接受 `u32`，把 `self.request.refine_factor` 赋为 `Some(refine_factor)`；不检查索引类型，不把零拦在 setter，也没有把倍数乘进 `limit`。`ef` 接受 `usize`，同样只写 `Some(ef)`，不检查该列是不是 HNSW。测试 `test_vector_query_approx_mode_builder` 等以 `request` 字段断言写入结果。这意味着你可以先配置参数再选向量列，最后也不一定有相应的 IVF PQ 或 HNSW 索引。

### 基本扫描和独立行选择

`create_plan` 先把 `AnyQuery` 统一适配为向量请求形态，普通查询的通用字段会变成带默认缺失向量参数的描述。然后查 RTE 开关：若有写规格且读路选中 LSM，会在宿主向量扫描器之前转到 `lsm::create_lsm_plan`。它不会经过下面共同的 `configure_scanner` 尾部，不能只根据字段存在就假定每条执行路径同等地行为。

基表基本扫描里，选列后 `create_plan` 用 `top_k = limit.unwrap_or(DEFAULT_TOP_K).saturating_add(offset.unwrap_or(0)).min(count_rows.max(1))` 设置 `scanner.nearest`；`DEFAULT_TOP_K` 为十。`top_k` 是调用侧定位数量，`limit` 是返回窗口，`offset` 是待跳过前缀。当批量向量进入共享的批量扫描路径时，`is_batch_query` 可能为真，`configure_scanner` 会跳过读全局 `scanner.limit`，因为每个向量已由 `nearest` 应用 k；全局限制可能误截合并的结果。就参数发送而言，不能把普通单向量公式机械扩展到所有批量行选择。

### 公共扫描器的尾部转发

`configure_scanner` 先处理 ordered results、分页、`ef`、并行度、距离区间、索引开关、过滤、投影、批大小等配置；随后在后半部执行清晰的独立分支：若 `query.refine_factor` 存在，调用 `scanner.refine(refine_factor)`；若 `query.distance_type` 存在，随后调用 `scanner.distance_metric(distance_type.into())`。这证明两个字段不是同一个参数的两个名称。前者是候选/重排指示，后者是度量。二者的实际几何计算与扫描器执行留给依赖的 Lance 内核。不能从宿主这里编出 PQ 码表步长、各候选的距离单位，或声称已知 HNSW 重排实现的文件路径。

### line 1 与缺省的一毫米之差

`refine_factor(1)` 写的是 `Some(1)`，而从未调用是 `None`。文档强调，设为一仍可能要取回完整未压缩向量，重新排序这 k 条，这与省略参数不同，也可能增加时延；未调用时返回的 `_distance` 文档描述为基于量化向量的估计距离值，可能和真实距离相差很大。不能把 `1` 解释成「关闭精排」。这只说明宿主发出的请求值不同；未设参数时内核究竟如何选路，本页不从内核源码推断。

### HNSW 的宽度由另一条转发路径承担

`configure_scanner` 比较靠前处若 `query.ef` 存在则 `scanner.ef(ef)`。它不经过 `refine_factor` 分支，也不被 `refine_factor` 选择性覆盖。`ef` 文档说只用于 HNSW 列，无索引时忽略，增大宽度可能改善召回并增时延，默认值话术为 `1.5*limit`。因此看到两者写在一起，不要用一个数去计算另一个量：一个有 PQ 候选倍数的文档，一个有图导航重排宽度的文档。`search_effort` 的文档又特别说明它不会改这两个字段；调高探查努力度不等于调高真实距离精排范围。

### 后过滤与更大候选的关联

`QueryBase::postfilter` 的文档明确：因过滤发生在向量检索之后，合格行可能不到目标数或为空。它在 `refine stage` 执行，所以倍数有机会恢复部分被丢弃的行。`VectorQueryRequest` 的 `base.prefilter` 与 `base.filter` 是上游先交给扫描器，真正的后过滤策略由 Lance 解释。`QueryFilter` 有三种表示，条件不一定能放到标量索引上；文档给出后过滤适合这类情况。但增加倍数只拓宽可尝试空间，过滤仍然必要、可能返回空，尤其过滤条件与局部近邻不相关。宿主不通过把请求补齐伪造 k 条合格结果。

### 上界、类型与多组开关并存的边界

`refine_factor` 的类型为 `u32`，远端和命名空间转换为有符号度量字段，另一套转换、打包或内核执行约束没有在本宿主的 setter 中重新验证。序列化见 `apply_vector_query_params`：先写公共查询参数，再独立写两个调参字段，所有数字、空值都带进请求，最后由服务端解释。`use_index(false)` 对应的是另一类读路径，不能拿它来证明 `refine_factor` 在无索引时仍起同样作用；`approx_mode` 也是独立的 approximate 搜索偏好。

### 无论索引是否存在都会保存参数

参数文档反复提示，这些方法只在相应索引上使用，无索引忽略。这是运行效果的条件，而不是 setter 自动清空请求或直接报错。因此若要验证某次调参有效，查看请求字段只能回答「已经发出去」；还要看该表该列实际索引和扫描计划。`analyze_query_plan` 暴露计划与分析诊断，可据实际执行路线确认，不可在没查表时便假定 `refine_factor` 是暴力计算的触发器。真正的召回比较必须按相同数据、查询和过滤做实测。

### 远端、命名空间与内存写路径是不同接线点

基本路径的 `scanner.refine(refine_factor)` 与外部翻译是不同层级。`convert_to_namespace_query` 把 `Option` 保持原样，不重新推演扫描器策略；远端走 JSON 也按字段单独发送。RTE 的 `create_lsm_plan` 自己包装基础扫描器并开启 `LSM_OVERFETCH_FACTOR`，它给向量臂设置了 `with_overfetch_factor(LSM_OVERFETCH_FACTOR)`，而常量是 `2.0`。这与用户是否显式设 `refine_factor` 无关；其中若用户设了值，还需单独调用 `scanner.refine`。不应把 2.0 也讲成要求的倍数或两个本来不存在的默认值。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="lancedb-refine-factor-pq-rerank-curve" data-kind="curve-plot" data-title="放大倍数增加时重排成本同步增长的教学曲线"></figure>

起点是一次 `table.query().nearest_to(query_vector)`，未设置额外参数。`VectorQueryRequest::default()` 中 `limit` 是嵌套 base 的缺省，向量扫描通常给默认上限十；`refine_factor` 与 `ef` 都是 `None`。此时 `configure_scanner` 两处 `if let Some` 都不进入，没有根据这两字段的调用。持久化数据、表版本、原始向量本身都不被这次读改动。

调用者选择 `.limit(10).refine_factor(4)` 后，仅请求字段被改为 `Some(4)`，limit 仍为十。如果是普通内嵌基表扫描，数字沿 `create_plan` 到 `configure_scanner` 转给扫描器。向量查询文档给的工作含义是取向上限乘四的粗候选，再进行未压缩值的精度重排，然后保留十。要看清扩充是扫描行为，不是客户端把片重新拼一遍：调用方收到的是基础请求对应的结果流，并未获得把四十行全传回来再手工排序的合同。

对同样的表，如果改设 `.ef(24)` 而没有调 `refine_factor`，宿主给图检索重排的候选宽度是另一个标量。如果有过滤，`postfilter()` 的时机在文档中仍归 refine 阶段；排出多少剩余行取决于过滤命中，扩大倍数只可能改变试着考虑的行。再换成带 offset 的分页，调用侧需要能产出后面的窗口；`create_plan` 把 offset 加到普通 nearest 的 k，而基础 limit 和 offset 最终也交给统一扫描器。不能把请求传给 `nearest` 的数字当成回传给调用方的最终最大长度。

如果在配置后启用了 RTE 写规格，计划的路由点先转到 LSM，不能脱离这条分支只看 `configure_scanner` 的文档。LSM 的维护重排有自己的常量与规则；若用户另外不指定索引开关，则某些只能从基表索引读的路可能与所需的重排条件不匹配。这里保留「由各条路径各自验证」观点，不把内嵌宿主字段的存储当成对内核的保证。

最后把坐标轴认清楚：查询前的调用参数决定把什么交给扫描器，不等于已经执行完 ANN 或返回了批次。`search_effort` 的手册说明它不改 refine 和 `ef`，它也不是另一种精确距离算法。多向量请求可走共享的平面扫描，未来还可能按索引或分页形状选择其他计划；这些分支让字段在边界处的语义保持一致，但实际执行与读到的正文由内核计划负责。

用一个具体数量比对更容易看清接线：`.limit(3)` 发出时，`refine_factor` 缺省，结果请求给 `scanner.refine` 的路径尚未打开。再设置 `.refine_factor(4)`，base.limit 仍是三，扫描器的 refine 调用收到四；而命名空间翻译代码不乘出十二，只在两个字段里分别送三与四。换成 `.ef(8)`，又是独立的图重排宽度。一次查询设了 postfilter，却只有三行通过且粗排早期报回的行还不多，内核可能仍需扩大搜索；这只是文档给出的限制失效情形，不等于调大数值必然补齐三条。一次读也可能因为 offset 非零把待跳过的前缀算到 nearest 的 k 中，因此把「窗口位置」与「主请求参数」一起看，才不会把每个乘出来的数都解释为返回行数。

## 关键取舍

第一个取舍是计算量能灵活放到候选的哪一段。粗排选出来的行多，就可能包含更多真实近邻，真实距离检查的成本也随集合更宽变化；仅把最终返回从十改到二十，不能等价替换为对同一十个窗口的更好排序。教学曲线表达趋向饱和的召回与增长的开销，拐点依赖数据和查询分布，源代码不提供两条通用曲线或保证的百分点。

第二个取舍是复杂度：少调一个默认参数，与为了更诚实的顺序显式把倍数设成一，可能是不同的执行路线与成本。调参不是无副作用的展示选项。

第三个取舍是不同索引族用各自的调参方式。护住 HNSW 图的导航和护住 PQ 量化误差不适合用一个魔法数替代。真实模型需要实测当前索引、过滤器、表规模与分页行为后选择，不凭示例十倍推断。

## 边界与常见误解

- **选题里的「ef 默认 1.5 倍」有真实出处，但不是单个通用精排字段。** `VectorQueryRequest.ef` 的注释提 HNSW，方法注释又说默认 `1.5*limit`；`refine_factor` 是 IVF PQ 的倍数。不把两个含义合成「一套图索引参数」。
- **精确重排不是全表暴力。** 文档只在给出的候选集合上重排，召回还有粗放取候选的漏斗。`bypass_vector_index` 的文档才明确谈全表向量比较。
- **f=1 和没有设参数不同。** 前者仍请求 refine，后者 `scanner.refine` 分支不调用；是否重排的精确内核策略仍以依赖的实现与索引为条件，文档另外警告缺省时 `_distance` 的近似性。
- **RTE 的筛选与过度取数是另一层。** LM 用固定常量，不能视为用户配置没有作用，也不能把固定常量证明为每种索引的精确默认。
- **倍数不保证召回曲线或耗时。** 图例示教学模型，本页不把任何数字当实测基准；比较时固定索引、筛选、k 和硬件。
- **不把 LSM 的自动开关当作手动调参结果。** 未指定 RTE 时，读路可能随写规格自动进入 LSM；它不保证暴力精确检索、用户候选参数和基本宿主扫描器完全相同。需要判断这一路是否适合，应先核对读路由和索引，特别要注意回退基表时可能读到不同的可见行集。
- **参数发送成功不等于这次读的执行路径已经合规。** 若索引列缺失、过滤器不由后端支持，或 LSM 实现拒绝某一选项，表现受具体计划约束。不能以 `VectorQuery` 可链式调用推定每种后端、每种查询形状均支持。

## 源码落点

- [query.rs](<file:///D:/opensource-repos/vector/lancedb/rust/lancedb/src/query.rs>)：`VectorQueryRequest` 字段与默认构造、`QueryBase::postfilter`、`VectorQuery::ef`、`refine_factor`、`distance_type`、`bypass_vector_index`。
- [table/query.rs](<file:///D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/query.rs>)：`create_plan` 的 default k、offset 与分流；`configure_scanner` 的两条交接；`convert_to_namespace_query`。
- [table/query/lsm.rs](<file:///D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/query/lsm.rs>)：`LSM_OVERFETCH_FACTOR` 和 `create_lsm_plan`，它显式调 `scanner.refine`。
- [remote/table.rs](<file:///D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table.rs>)：`apply_vector_query_params` 发送两个独立字段。

## 参考

- [VectorQueryRequest 与 refine_factor 文档](<file:///D:/opensource-repos/vector/lancedb/rust/lancedb/src/query.rs#L1406-L1453>)，包含 `ef` 的 HNSW 语义、量化误差与后过滤关联。
- [table/query.rs 规划与回流配置](<file:///D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/query.rs#L417-L599>)，核对数量、过滤与索引参数。
- [LanceDB 源码中的 refine_factor 定义](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/query.rs)，核对原始文档措辞与本机依赖版本的关系；[官方向量检索示例](https://lancedb.github.io/lancedb/python/basic_search/) 可对照公开检索入口与参数用法。

## 与主核 / AI 的关系

AI 检索应用的生成链路常把取回的文本和距离交给提示词。这里的选择位于检索与下游生成之间：宿主决定交出多少条、哪些文本有资格进入上下文，重排候选是为改进邻域排序，不是模型语义理解重排器。向量空间的数据和基础版本没有因为这次查询而更新；具体内核的工作留给 Lance，LanceDB 只把请求、选项及结果接口接好。理解这条交接边界，比从公开方法名猜内核算法更接近这份源码能支持的结论。
