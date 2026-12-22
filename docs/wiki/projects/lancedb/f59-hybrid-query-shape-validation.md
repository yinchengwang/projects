---
project: lancedb
feature: hybrid-query-shape-validation
title: 混合检索的限制与查询形态校验
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/query.rs
    symbols: [QueryBase, VectorQueryRequest, validate_rerank_batch, validate_search_effort, validate_query_parallelism, add_query_vector, nearest_to, single_search_rerank, candidate_request, execute_with_options, execute_hybrid, run_hybrid]
  - path: rust/lancedb/src/table/query.rs
    symbols: [AnyQuery, canonicalized, allows_namespace_query, can_execute_namespace_query, requires_local_namespace_execution, prepare_hybrid_subquery, validate_scan_in_order, create_plan, test_execute_query_approx_mode_with_namespace_pushdown_runs_locally, test_execute_query_use_rte_with_namespace_pushdown_runs_locally, test_execute_query_order_by_with_namespace_pushdown_runs_locally]
  - path: rust/lancedb/src/table/query/lsm.rs
    symbols: [reject_unsupported]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [apply_query_params, apply_vector_query_params, execute_query]
  - path: python/python/lancedb/query.py
    symbols: [LanceQueryBuilder, create, order_by, LanceHybridQueryBuilder, _validate_query, to_batches]
  - path: python/python/lancedb/_wal_hybrid.py
    symbols: [_check_refusal, with_pk_fallback, with_pk_fallback_async]
---

# 混合检索的限制与查询形态校验

## 先讲个场景

工程师给同一份表的向量搜索加了重排器，再把三个查询向量放进一个列表，希望一次拿到三张候选名单。另一个人把 `nearest_to` 与 `full_text_search` 合在同一构建器内，为结果加上按价格排序，在联表分支上提交。代码都可能顺利编译，但“哪些请求可以让后端生成一份完整、诚实的答案”并不只有一种答案。

有些组合在发起召回之前就明确拒绝；有些是被路由到本地处理，保留本地才有的能力；还有些由某一版客户端或服务端额外决定。把开关、查询类型和能力混为一谈，就会误以为存在一个统一的混合检索白名单。本页按仓内实际入口分别阅读，并检查断言应落在哪一段。

另一个可对照的现场是 CDC 同步到同一张带索引的表。运营问“最近的二十条”时，前端不只传过滤条件，还想把它与原相关度得分一起做最终排序；研究者希望拿一批测试向量重排候选。这两类需求都能在同一应用出现，却走不同入口：前一个需先确认排序键到底定向最终结果还是检索腿的次序，后一个需确认“一批向量”是对每支查询都产出一份独立候选，还是字段包含多向量参与同一次比较。形状不明确，错误门槛和面的结果都不可解释。阅读本页时可用一个操作值出发，沿途标出入口和在哪首次拒绝。

## 一句话职责

LanceDB 在构建、规划、路由和后处理入口，检查请求是否能在当前路径保持原意：错误的选项直接返回；不能下推的排序转为本地语义；不能表达某类查询的服务请求失败而非默默降级。它不提供“任意混合查询是否能跑”的单一布尔函数，也不在客户端预测远端所有索引与数据类型的兼容性。以下区分 RTE 的明确拒绝、批量向量的单路重排限制、下推条件及 Python 混合构建器的接口约束。

## 机制是什么

### 四种在场但不同的检查

`validate_rerank_batch` 在实现 `create_plan` 时用 `is_batch` 和重排器条件判断，返回 `Error::NotSupported`，其消息要求每个向量单独运行一个查询。它没有把所有多向量截图都取走：输入是否被解释成批独立查询，又要看向量列的 `DataType`、二进制元素类型和 `offset`。在远端，不支持多向量的旧服务器还可能把一次多样本请求展开为多个请求，这些细节影响这道门的判断对象。

<figure class="wiki-viz" data-viz="lancedb-hybrid-shape-reject-fork" data-kind="flow-chart" data-title="不同入口如何拒绝不可承载的查询形状"></figure>

### 带排序不是同一个问题

namespace 后端不承载 `order_by` 的请求体，所以 `requires_local_namespace_execution` 会让它回到本地。这与 Python `LanceHybridQueryBuilder.order_by` 对非空排序抛 `NotImplementedError` 是两种处理：一个是路线选择，一个是对特定构建类的结果秩序接口。Rust 普通查询对象还有 `order_by` 字段，远程编码会将它放入请求体；仅看到字段存在不能推出所有后端都能接受它。顶层的 `order_by` 指定最终行序，同每路按相关度返回是两层东西。

<figure class="wiki-viz" data-viz="lancedb-hybrid-pushdown-matrix" data-kind="matrix-grid" data-title="查询形态、路由与提交期的可下推性"></figure>

### 错误为什么早得比扫描早

纯向量批处理独立重排在 `create_plan` 转交扫描器之前校验；其他检查也发生在规划或构造入口。这样错误不需要等第一条向量完成聚类、索引探测或读取业务行后才出现。但并非所有限制都保证早于发送网络请求：`prepare_hybrid_subquery` 查询数据集元数据与准备子查询，`execute_with_options` 还要先选路由、做若干库内状态读取。更准确的话是早期可判定的形状拒绝不会先走完召回；另有服务端版本等原因由远端处理，不能由前端校验替其作证。

<figure class="wiki-viz" data-viz="lancedb-hybrid-shape-trace" data-kind="trace-path" data-title="一次被判定为不合法形状的混合查询在规划中的轨迹"></figure>

## 数据结构长什么样

共享请求在 `QueryRequest` 中保存投影、过滤、排序、上限与偏移、重排器、`normalized` 方案和 RTE 读路由。`VectorQueryRequest` 在 `base` 旁边另放 `query_vector: Vec<ArrayRef>`、向量列名与近似搜索参数。全文查询对象存在 `base.full_text_search`，存在与否本身就是路由依据。`order_by: Option<Vec<ColumnOrdering>>` 与 `query_vector.len()` 是不同维度的形态：一个可有可无的排序键列表，一个是已规范化后的样本数组；同一份值并不会在规划入口自动合成通用的“混合批次”类型。

`AnyQuery` 的 `Query` 或 `VectorQuery` 分别携带普通和向量请求；`canonicalized` 在执行前复制请求，用 `ordered_results`、`standalone_search`、是否存在重排器或有偏移、有非空排序决定是否强制有序输入，同时整理 SQL 过滤。它是后端派发前的规范化，不是证明某查询合法或定义全局形态的校验器。随后 `execute_query` 看 namespace 是否可用，能推则转成 namespace 请求，不能则本地规划。

`QueryExecutionOptions` 内的执行选项控制时间、分片与输出，`normalization` 是分数处理策略，不是针对排序功能的开关。分数归一化模式会触发按名次或分数的转换，但非空 `order_by` 与控制结果呈现的那组键在语义上不能交换。`create_plan` 的 `AnyQuery` 分支可以进入 `AnyQuery::Query` 的普通路径，也可进入向量路径；真正混合两路的派发在 `execute_hybrid` 中。将 `validate_rerank_batch` 直接套到所有混合请求上，会忽略它收的仍是向量查询请求，且批标记要先由所在查询列的布局与执行入口解释。

具体到查询对象，Python 的 `LanceQueryBuilder` 有带排序的普通查询接口，`LanceHybridQueryBuilder` 覆盖自己的同名方法而无非空排序实现；两者能创建出的请求在还没进入 Rust 时就已经不同。命名空间请求的 `QueryTable` 能力标记依附表，不依附这是不是混合请求；异步表句柄的代理层仍使用相同的请求方法与状态。纯过滤条件在这些对象中通常只是可下传字段之一，但它是否保留、是否要求本地、是否会路由进 RTE，取决于后续表与选项，而非某个标量 `is_hybrid` 就能确定。所谓“把门禁放在提交期”也应按类别理解：过滤器编排与重排规则检查并不共有一个在向服务端提交前的调用点。查询是否保留稳定行号、是否保持原读取版本的能力标记，与形状布尔值分离；输出模式、排序键和向量的形状也不能用同一个枚举承载。

## 怎么实现的

### 一、同一种重排器，单路列表与双路融合的条件不同

`QueryBase::rerank` 的文档明确：向量查询必须是一个排名列表，一个请求内独立的多个向量查询不支持重排。单路使用 `ExecutableQuery::execute` 收集候选后运行重排，Rust 的 `VectorQuery::single_search_rerank` 仅在重排器及全文搜索对象同时存在时返回 `SingleSearchRerank`；`candidate_request` 再把全文查询的内部 `reranker` 清掉，交给 SDK 后续处理。这个分支存在，不等同于自动给批量纯向量加一套两路融合。混合执行先由 `full_text_search` 决定是否调用 `execute_hybrid`，再派生向量与全文两路，每条腿有序且清除递归触发条件。只有一条向量查询的混合请求可以使用真实 `rerank_hybrid`，它接收两批代表同一表的候选列表。

为什么单独批处理在道德上是可能的结构，却不能直接配一个重排器？当向量列是固定长度列表，输入里的多个向量通常被展开为多个独立查询；各种所求结果和每份指标可能携带查询序号，与双路融合按文档 `_rowid` 去重是不同分组。若向量字段本身是 `List`，整条向量可能故意由多条向量组成，属于多向量字段查询，实现用 `is_list_vector` 区别，并非“`len>1` 就一定拒绝”。二进制元素的向量与 offset 条件还影响构造函数所选的路径。`validate_rerank_batch(is_batch)` 只用调用方算好的独立批标记；底层列类型差异不因为共享 `Vec<ArrayRef>` 容器就消失。

### 二、批量仅因重排器被拒，过滤条件仍然是软能力

`VectorQueryRequest::add_query_vector` 检查每个向量被转换成零维固定长度表目的 `Float32`，且所有元素有限；零维以外的类型或出现非有限数值会让这一步返回 `InvalidInput`。`nearest_to` 将输入加入该列表，若未指定上限填上默认十。多次添加入口是构造批形态的方式，输入是数组值不等于已经通过执行前校验。`validate_rerank_batch` 的具体条件是独立批为真、`base.reranker.is_some()` 且 `base.full_text_search.is_none()`。第三项让带全文搜索的混合配置不会在这里被当成纯向量批重排出错。

`create_plan` 对首个向量取该列、解析维度及列类型，仅在多维输入时检查独立批与重排。非列表的走向还会看元素是否 `UInt8`，以及有无 offset；构造 Query 时用单个 `offset` 不代表这条路径在执行所有模式下都沿用推到笛卡尔式展开。文档注释说明固定长度列表上的多向量是批独立查询，列表列上的同类向量可以是一个多向量查询。拒绝信息建议每向量发一次查询，但没有保证一次重排能给每个批内查询分出独立的排名。调用者也不能通过传入两个完全相同的向量来绕过校验，因为这里判断的是形状，而不是去重后的语义数量。

### 三、检查顺序并不等同于最后一层错误种类

`table::query::create_plan` 先规范化请求，检查 `scan_in_order(true)` 是否被用在相关度或排名的查询中；在 `AnyQuery::Query` 且 `has_take` 时又有专用 take 规划。随后它验证过滤、`search_effort` 和 `query_parallelism`，搜索难度在 Rust 中要求有限且位于零至一的区间，否则 `InvalidInput`；并行度必须不小于负一，这条本地检查不是远端万能可用证明。远端 `validate_vector_query_options` 另有服务支持约束，比如它直接把设置 `query_parallelism` 拒绝为 `NotSupported`。这些是参数校验，不是混合查询形态限制，却会在同一规划入口与后者相遇。

若 RTE 读路由为真，`create_plan` 在构建一般批次之前就进入 `lsm::create_lsm_plan`，其中 `reject_unsupported` 显式拒绝多个查询向量、带向量又带全文的请求、向量重排、`with_row_id`、排序、后过滤、动态投影以及多项向量选项。它要求设置 `use_rte(false)` 后读基表，查询结果会缺少未压实的新鲜内容，不能作为无损失降级。带 SQL 子查询过滤也在 RTE 分支被另行拒绝；在已经 plan 分发前，`prepare_hybrid_subquery` 遇到强制或默认 RTE 时返回 `None`，让普通规划报告自己的不支持，而非在 SDK 先报另一个错误。对 RTE 的请求形状要沿路由看，不能仅用布尔 `use_rte` 认定会保留每次查询结果。

### 四、namespace 与三层路由

`requires_local_namespace_execution` 是当前 namespace  QueryTable 能力的前端判断。非空 `order_by` 会让它要求本地处理；与 `use_rte` 有值、`scan_in_order(true)`、`has_take`、行地址查询、SQL 子查询过滤，以及部分搜索选项都可能在列表中。`allows_namespace_query` 还要求推送操作已注册、存在 namespace 客户端、当前在主分支、没有固定版本；`can_execute_namespace_query` 再检查 `mem_wal_index_details`，有 RTE 规格时不推。即使请求没有写任何 RTE 选项，表自身的写规格也可能让读走向 LSM。因而“能否推”由查询加上表状态共同决定；namespace 的 query 请求不支持某些字段，不代表调用 API 丢弃那些字段，而是选择另一个执行器。

Rust 中 `order_by` 的可选值用空列表与有键列表是两种结果。`requires_local_namespace_execution` 对字段有值但列表为空的 case 不因它单独要求本地；`prepare_hybrid_subquery` 的排序测试也检查 `Some(order_by)` 的“非空”。另一方面 Python Hybrid 构建器对排序先正常化，非空才挑出异常，空或 `None` 时把 `_order_by` 置为 `None`。所以一条 `order_by([])` 不是请求“按零个键做最终排序”的契约，也不该拿来证明有排序键一定能推下。测试 `test_execute_query_order_by_with_namespace_pushdown_runs_locally` 专门使插入顺序与升序不同，防止误丢排序后错误截到首位；它是本地返回与 namespace 调用计数的证据，不是远端客户端支持或不支持排序的结论。

### 五、Python 的门在方法与最终结果接口

`LanceHybridQueryBuilder.order_by` 只接受可规范化后为 `None` 或空的输入，其它直接抛 `NotImplementedError`，说明两路排序并不决定融合后的顺序，应先重排再安排结果。这里不伪装成下推请求，也不会悄悄换成 RTE 的 base-only 扫描。异常发生在构建器调用期，甚至没有进入 Rust 向量参数校验。`to_batches` 在该构建器上另行抛出“尚无支持”的 `NotImplementedError`，这是最终输出方式未实现，不是批量向量被拒，不能从她推荐的处理半结构化重排列得出批处理支持。

`LanceHybridQueryBuilder._validate_query` 则检查 `query` 与显式 `vector`、`text` 的互斥输入；向量只能被理解成字符串或转成浮点数的已知向量容器，文本应是 `str` 或 `FullTextQuery`。`LanceQueryBuilder.create` 选择 `"hybrid"` 或根据自动推断到混合构建器，普通 `order_by` 属于基类，因此拿错类去试同样代码，固定结果会不同；构建方法先拦截的非法搭配并不需要发远程请求。Rust 的 `Query::new` 与 `VectorQuery` 调用的是另一种构造器；类型、接口和代理路由三者的限制不可交叉代换。调用者应把可构造的请求、可提交的请求及可成功执行的请求分开：构造器帮你填了一些默认上限或保证输入类型还没抛错，不代表目标表能实现该查询的表达力；反过来另一个前端早抛错，也不证明仓库中所有后端都绝对不能运行这种形状。一般 SQL、pyarrow 查询等其它路径另有规则，而不在混合渲染器的控制范围内。

### 六、下推与远端请求并非执行完整性的担保

远端请求体组装在 `apply_query_params`/`apply_vector_query_params` 里做可编码性检查。提交非混合的向量查询时，当服务声明支持多向量，多个向量的 `vector` 可形成一个更大请求体；否则每个向量复制一份基础请求体。只有前一种服务路线结合独立多向量语义、再要求单路重排，才涉及多列表分发，不能把“出现两个向量”作为跨版本通杀规则。远端 `execute_query` 对上述纯向量重排场景也会先验证，命中 `support_multivector` 还要查 schema，判断是否 `DataType::List`，与本地使用查询列类型相近但所处的时机与服务声明不同。

对混合请求，服务还可能不支持结构化全文、某些运算符或指定功能。远端 `prepare_query_bodies` 代码对 `wand_factor` 有明确拒绝，旧版对结构全文回退或拒绝某些 `AND`，具体能力由服务版本与查询树分支决定。HNSW 的 CPU 线程或探测相关参数、SQL 表达可转换性、无限值数组也有入口校验；它们是逐项检查，有些发生在成功建计划前，有些则是服务端才能报错。不要把本地支持.query() 或用集合中的开关数量当成完整枚举；不列出任意远端索引策略、距离函数与数据维度应走的每一步。

### 七、提前拒绝的作用在“不漏行、不绕语义”

`order_by` 的 namespace 路径之所以本地执行，源码解释直白：服务端请求如果不带该能力，丢掉按业务列取值再截断，top-K 选区会变化。排序和跳过条数会改变谁进入结果，远不止输出格式。RTE 分支之所以显式拒绝，是把未压实数据从普通读取必须覆盖的事实保留下来；如果悄悄回基表，不漏报、不选择提交形状的承诺就被破坏。因此不可承载的形状必须使错误路径明确，由调用者决定是自己处理未压实数据，还是改为只在基表查审计材料。

本地 `restore_projection` 会把扫描器内部为去重追加的主键列，按实际用户投影收回。这属于内部结构适配，不是用户误把主键投影变成非法的形态条件。另一方面，Rust `query.canonicalized().ordered_results` 用来决定相关度输入是否保留次序；重排器、非零 offset 或显式非空排序会导致不得不保序。它与混合构建器前端不允许 `order_by` 有交叠，但重排时保序只保证输入排名可用，不能自动产出按价格排好的最终列表；文档明确在被重排之后安排外部自然顺序。

## 一次操作里数据怎么变

设想开发者把一个查询向量换成三个，还想用单个 `RRFReranker` 给每份名次再配后续处理。请求初始两路没有全文，故 `VectorQuery::execute_with_options` 不走两路。规划时首向量解析出定长向量列，`query_vector.len()>1`，分发给 `validate_rerank_batch(is_batch)`；交给规划的是固定批次标志而不是一个在背后自己推断的查询列表类型。回传 `NotSupported` 时，没有已执行 batch 结果可以关掉；调用者可以改为一次发一个向量，或三个都完成后自行组织比较。如果把其中同一请求附加了全文搜索，它此时进入混合分支，纯向量单路重排分支的校验不再适用于这个整批错误形状；仍有混合本身的有效性要求。

另一个操作从带过滤条件的混合请求开始，要求最终按价格排序。走 Python Hybrid 构建器时，过滤器先能被保留，非空 `order_by` 在调用构造器时即返回异常，结果数组从未生成。改为用 Rust `QueryBase` 后，该字段可保留进请求，到达 automatic query 的规划；若可推的 namespace 能力不全能表达排序，则转本地使用 `order_by` 的扫描路径，所以结果应按价格排序且取正确前缀。若表带 RTE 规格进入 LSM 路径，它可以直接拒 `order_by` 的不支持；处理方式是明确接受 `use_rte(false)` 基表边界，而不是要求本模块对所有模式自动换成普通查法。以上都是形状或路线的取舍，业务表期间没有因为这几次操作被重写。再看两个拒绝的时机细节：独立批的 `add_query_vector` 在建请求时先拒绝零维以外的输入类型或不含有限值的数组，调用者当场调整数据；有重排器的三元组则在 `create_plan` 才知道该列走向独立批而非多向量字段，错误中没有返回任何三路命中。这里不能比内层更早的约束替代外层，错误对象可能来自构造、规划、本地执行或服务响应，归因要看发生在哪一段。

对路径回退情形而言，只讨论“更早拒”并不够：`requires_local_namespace_execution` 若理由是显式排序键，响应仍正常返回经过本地排序的有限结果，结果前几行可能跟直接推给服务后丢掉排序所得的前缀不同。更改数据形态为 SQL 过滤加某个 `use_rte` 值时，有些形状会被本地路由接受、也可能被所选择的读取后端再拒。每一步都可能改变对结果的解释，但仅要求本地无错并非“本来支持不应拒”的概括。丢了排序键或用了旧版全文语法，则应通过已观察错误或明确的类型条件单独判断，不靠本页三个例子推断“对任何带过滤的混合都无事”。

## 关键取舍

- **提供明确拒绝，而不是悄悄丢掉不能实现的部分。** 尤其是排序、RTE 新数据，丢掉一部分会让结果看起来正常却答错题，故宁可提前报错或路由到能实现该能力的本地。
- **约束固定在最小参与层。** 纯向量独立批重排只在需要重排的批路径拒绝，单路混合、普通全量扫描、列表型多向量分别处理；统一前置白名单会误杀合法请求，也会漏掉需要由服务应答确定的部分。
- **保留本地输出次序在前，远端按版本协商在后。** `ordered_results` 等系统标志比“我最后要排序”弱；两种要求不能由前者的存在互相先证明后一个被满足。

## 边界与常见误解

- **源码没有一份统一的混合查询校验器。** `validate_rerank_batch` 拒的是独立向量批次与单路重排器；它带 `full_text_search` 时候不拒绝。Python 混合 `order_by` 是被构建器方法挡住，不是远端下发自动查到非法混合错误。
- **带排序、带子句的下推不是同义词。** `requires_local_namespace_execution` 对排序决定走本地；RTE 默认读路由不支持 `order_by`，会明确报错。带 SQL 子查询先级和下推能力也不能混写为普通 `filter` 一律不可用。
- **多向量不全是独立批。** 固定长度列表和 `List` 字段可变参与、二进制元素类型及 offset 有不同分支；远端多向量能力另有声明。用 Python 的“三向量”示例不能作用等价规则去推翻 Rust 列表语义。
- **排序拒绝不能外推为后端完全相异。** Rust 远端 `apply_query_params` 有专门编码 `order_by` 的分支，某些纯向量查询还可能由远端处理；另一方面 Python 混合构建器在前端就拒绝非空键，不能拿使用另一个 Rust 接口的结果作它“只是不提供最终排序”的证明。规划检查、服务支持和取回内容的付费与准确边界并不一致；没有抛出异常不代表跑在离数据最近的执行器，最终结果应当用可复现的过滤、顺序和分页用例验证。

## 源码落点

- [向量请求校验与入口](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/query.rs)：`VectorQueryRequest::validate_rerank_batch`、`VectorQuery::execute_with_options`、`execute_hybrid`。
- [本地规划与路由检查](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/query.rs)：`requires_local_namespace_execution`、`can_execute_namespace_query`、`create_plan`、namespace 下推测试。
- [RTE 的明确拒绝](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/query/lsm.rs)：`reject_unsupported`。
- [Python 的混合排序与结果输出](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/query.py)：`LanceHybridQueryBuilder.order_by`、`LanceHybridQueryBuilder.to_batches`。

## 参考

- [LanceDB 混合检索文档](https://lancedb.github.io/lancedb/hybrid_search/hybrid_search/)：查询与重排器的公开入口背景。
- [LanceDB 批量向量文档](https://lancedb.github.io/lancedb/search/vector_search/#vector-search-basics)：单路多向量的公开用法，与混合两路检索分开阅读。
- [混合检索的执行与融合](f54-execute-hybrid-two-leg-merge.md)：两路如何派生、重排、裁剪。
- [RRF 重排器](f56-rrf-reranker.md)：相关度算法对两路名次的使用。
- [Python 客户端双面接口](f60-connect-and-python-sync-async.md)：同步与异步对象转发和异常传播。

## 与主核 / AI 的关系

在大模型检索应用里，多个召回名单适合分别计分，再融合成给读上下文的一条有序列表。但“批查多向量”“字段本身就是一组向量”“多路融合”是不同任务，丢失形状语义会使评估偏乐观。数据库把不能表达的请求在规划入口或服务端显式报错，让应用选择重试、拆批或读基表，而不是猜哪些结果被截了。开发者最好保留形状、路由与过滤模式三条日志维度；出现不支持的异常时先确认是哪一条规则，不要直接视为索引故障。直接把自然语言需求当过滤谓词也不能取消 SQL 合法性或 RTE 行覆盖要求。
