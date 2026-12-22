---
project: lancedb
feature: create-plan-scanner-ann-normalize
title: create_plan：把查询装进扫描器，并在交接处统一距离尺度
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/query.rs
    symbols: [create_plan, configure_scanner, create_scanner_plan, normalized_l2_ann_indices, normalize_ann_branches, replace_ann_branches, scale_distance_column, COSINE_ANN_SCALE, create_multi_vector_plan]
  - path: rust/lancedb/src/query.rs
    symbols: [QueryRequest, VectorQueryRequest, QueryFilter, preserve_order, take_offsets, take_row_ids]
  - path: rust/lancedb/src/table/query/lsm.rs
    symbols: [create_lsm_plan, reject_unsupported]
  - path: rust/lancedb/src/table/query/subquery_filter.rs
    symbols: [SubqueryPrefilterExec, PreparedSubquery, row_mask]
---

# create_plan：把查询装进扫描器，并在交接处统一距离尺度

## 先讲个场景

用户查一个余弦向量索引，加了过滤条件，只取十条记录，还想显式指定距离窗口。构建器里看得到的只有向量、条件、列名和几个参数；真正执行时却可能同时遇到分片平扫、近似候选、精确重排与过滤节点。这里有两个不同的问题：查询到底要内核做哪几件事，以及树叶上算出来的距离能否被父节点按统一含义消费。LanceDB 的 `create_plan` 恰好站在请求与物理执行计划之间。它不负责从零实现 IVF 或 HNSW，而是整理请求、配置 Lance 的 `Scanner`、检查返回的计划，再把宿主能识别的问题改在正确的位置。理解这条线，才能知道一项参数在哪一层被消费，以及什么操作会把你带到另一条读取路径。例如加入过滤以后看到两个检索位置，并不等于做了两次同样的全量搜索；其中一个可能在求可复用的资格掩码，也可能是在为精确结果计算候选。先分辨各节点要求的输入与输出，再判断是否值得调索引参数，诊断才不会偏离真正的工作量。

<figure class="wiki-viz" data-viz="lancedb-create-plan-request-sequence" data-kind="sequence-diagram" data-title="查询请求怎样一路变成扫描计划"></figure>

## 一句话职责

`create_plan` 把普通或向量查询整理为可交给 Lance 规划的扫描请求，区分 RTE 写层、子查询与多向量路径，对生成的计划树仅做必要的诊断、节点识别和等价改写。返回的是 DataFusion 类型的 `Arc<dyn ExecutionPlan>`，不是已经取回的一组记录。

## 机制是什么

### 先定边界，再配置扫描器

在 `rust/lancedb/src/table/query.rs`，`create_plan` 先调用 `canonicalized`；普通查询与向量查询可以分别携带全文本检索、过滤、排序、投影或显式取行信息。`NativeTable::create_plan` 转交到这里，实际有实现的 `RemoteTable` 则有自己的计划与取回入口。这里讲的是本地 Tuple 表路径，不把远端请求包装、设备执行器或 Lance 内核一并当作函数体内的代码。

### 扫描器上的配置是请求，不是节点的施工图

单向量使用 `scanner.nearest`。一般查询经 `VectorQueryRequest::from_plain_query` 也能得到带基础请求的对象，但它不等于一次 ANN 搜索；是否请求向量、是否走索引最终取决于原始请求。`configure_scanner` 把投影、范围、过滤、行标识、批大小等交给 `Scanner`。过滤的 `QueryFilter` 有 SQL、Substrait、Datafusion 三种入口，分别接 `filter`、`filter_substrait`、`filter_expr` 或更早的物化准备。`prepared_subquery` 已存在时 SQL 条件不会再装为普通 `scanner.filter`，这避免了双重约束和潜在的重复资格嵌套。

### 树的成形交给内核，节点替换由宿主负责

`create_scanner_plan` 调 `scanner.create_plan`，之后用 `normalized_l2_ann_indices` 检查树，必要时用 `normalize_ann_branches` 重建。替换不靠字符串匹配计划名，而是通过 `AnnExecRef::from_plan` 识别真正的 ANN 执行节点。保持 Lance 生成普通节点的方式，只在输出尺度和部分边界需要修正处接线，能够隔离内核演进：宿主只依赖它读懂的节点接口。

## 数据结构长什么样

### 三张表：输入、工具、产物

输入是 `AnyQuery` 或 `VectorQueryRequest`，其中 `QueryRequest` 的 `limit`、`offset`、`filter`、`select` 等既有读语义也有执行提示。`rust/lancedb/src/table/query.rs` 里的 `scanner` 是 `lance::dataset::scanner::Scanner`，`configure_scanner` 按可变引用接收并完成配置；它不持有最终结果。产物是 `Arc<dyn ExecutionPlan>`；在 `create_take_plan`、`ProjectionExec`、`UnionExec` 等宿主代码处可见 DataFusion 的对象形态。因此“创建计划成功”名下的数据主要是可执行对象、表格模式与节点关系，实体数据仍是尚未消费的流。

### 两张配置表，以及一份真正取回的请求

对一次普通扫描来说，最外层是记录过滤、取多少行、读哪些列、如何排序的请求。`Select` 可以是全列、指定列、动态表达式或表达式子句；过滤标识原意的 `QueryFilter` 带类型，不能只当作一字符串。向量请求另含查询数组、候选尺度参数与索引偏好，基础扫描选项仍保存在它内部。而一次按行取回在 `from_offsets` 和 `from_row_ids` 中会把需要的列构建为 DataFusion 过滤，同时保留原来的取回数组和出现次数要求。`prepare_take_lookup` 剥去真正的取回字段后发出的仍是普通内层扫描请求，外层再补恢复与分页，这就是为什么同一个表中有的行读取叫子集取数，有的其实承担着过滤输入。内部状态有快照、资格准备与暂存的排序信息，这些都先于输出数据成为访问上下文。

### take 提示不是普通用户排序

`QueryRequest` 的 `take_offsets`、`take_row_ids` 是取回提示，`preserve_order` 只控制出现的次序恢复。`has_take` 由二者是否至少一个为 `Some` 判断；`canonicalized` 对内层 SQL 做规范化，并在未请求有序结果时，根据独立搜索、reranker、offset 与 order_by 重新标记 `ordered_results`。这表示“结果的顺序是否会受到最终优化影响”，与另一个行为“强制按物理 manifest 顺序返回行”的 `scan_in_order` 不可互换。不要把它们混成同一个排序参数。

### 一个计划可以含不同尺度的节点

代码中的 `normalized_l2_ann_indices` 返回 `HashSet<uuid::Uuid>`，按实际索引版本标记相似度等价改写范围。索引节点可能携带多个索引；查询所用指标为 `Cosine`，索引类型还得属于压缩候选类型。这是按分支实际属性记名，不是按表上“有向量索引”记名。`replace_ann_branches` 使用 `VecDeque<Arc<dyn ExecutionPlan>>` 对照两份树中的 ANN 节点，再检查种类、查询数量和向量列。`scale_distance_column` 用 `ProjectionExec` 接收一层计划，给 `DIST_COL` 套 `BinaryExpr` 的乘法，其他列成为恒等映射。这个投影保留了列名布局，只改距离的数值尺度。

## 怎么实现的

### 入口的规范化：不先把请求当作执行完成

`create_plan` 先调用 `query.canonicalized()`。这一步给查询形态补上宿主所需标记：独立向量搜索原本不强制有序结果，但收到 reranker、非零 offset 或非空 order_by 时，就不能擅自接受无序输出。对 SQL 条件则尝试走 `canonicalize_sql_predicate`。随后 `validate_scan_in_order` 处理一类特定的存储顺序要求，`canonicalized` 的标记不会绕过它。紧接着，普通请求如果 `has_take`，就直接进入 `crate::query::create_take_plan`，并返回其结果。这里不是某些优化器偶尔启用的旁路，而是早于 RTE 与向量配置的分叉；取回计划会进一步恢复重复记录、执行截取，详见按行取回页面。对于非 take 请求，`with_row_address` 根据原始 `AnyQuery` 算一次，随后才把普通 `AnyQuery::Query` 映射为 `VectorQueryRequest::from_plain_query`。映射保留 base，方便复用扫描参数配置，但它不代表凭空添加了 query_vector。

### 验证与路由：RTE 是一种结果语义选择

接着调 `check_filter`、`validate_search_effort` 和 `validate_query_parallelism`。校验覆盖的是可在计划前识别的请求级问题，不能替代内核对索引的验证。例如向量列维度在下面解析，LSM 不支持形状在路由之后才检查。取 dataset 快照时优先使用 `prepared_subquery.dataset`，否则拿表当前快照；这是有意让资格准备与后续扫描共享同一上下文。之后查 `mem_wal_index_details`，由它确定 write spec 是否存在。`use_rte: Some(true)` 且无 spec 会报 `InvalidInput`；`Some(false)` 固定留基表；`None` 时有 spec 就路由到 LSM。`use_rte(true)` 不可读取行地址，`with_row_address` 和跨表 SQL subquery 在这里均报告不能用于 RTE 扫描。最后给 `lsm::create_lsm_plan` 一份带写规格的 dataset 和请求，它先调用 `reject_unsupported`，并非进入后半段扫描器配置再决定是否支持。LSM 混合式地组合 memtable、SSTable 与基准指标，仅靠宿主不知道所有支持项；宿主此处的拒绝主要围绕会影响结果或已明确不支持的形状。

### 向量列：自动解析有前提，解析失败就停在规划期

单一向量或批次的第一条向量由 `resolve_vector_column(schema, vector.len())` 解析列。它负责找到合适的向量列并返回列名、列类型和元素类型，不负责加载向量索引文件。只有列解析出类型，且请求包含多条向量，才进入多向量分支。对 `DataType::List(_)` 不当作彼此独立查询的批次；注释以 Lance 的列类型来区分 a multivector query 与 independent queries。`UInt8` 能标识二进制向量元素。`validate_rerank_batch(!is_list_vector)` 在这个位置决定某些重排与批次格式能否兼容。随后分成批量共享扫描与递归逐向量规划，这些决定发生在单扫描器 `nearest` 之前。

### 多向量：共用还是递归取决于形状

一种路径把请求里的多组 Float32 元素插入同一个 `FixedSizeListBuilder`，形成额外的维度为查询条数的数组，并记 `is_batch_query`。它要求各条向量维度一致，若第几条不符合，会报 “query vector at index … has dimension …, expected …”。对 `List` 列或非二进制固定向量且 offset 为零的批次，可走共享单平扫；对二进制查询或带逐查询 offset 的固定向量，则走回退路径。回退路径逐个克隆 `VectorQueryRequest`，把 query_vector 改为只包含当前一条，递归调用 `create_plan`。失败时用 `try_join_all` 把错误冒出来。成功时 `create_multi_vector_plan` 给每条计划加 `query_index`，用 `UnionExec` 合并，再用一个 `RepartitionExec` 分区为 1。`configure_scanner` 对共享批次不设置全局 limit；邻居的每向量递归计划仍然保留各自的 limit 与 offset。一个看似普通的参数切换了树，不只是改了一个数字。

### 为最近邻准备 top_k 与探查设置

取第一支向量和解析后的列，配一个 `ds_ref.scan()`。单扫描分支计算 top_k：取请求 limit，缺省是 `DEFAULT_TOP_K`，`saturating_add` 所需 offset，再 `min` 到 `count_rows(None).await?.max(1)`。注释解释要防大 k 造成过度候选分配；这里的 `.max(1)` 也不是把空表变成有一行数据。二进制向量要转成供内核的 `UInt8` 切片；非二进制送入对应数组。调用 `scanner.nearest` 以后依次处理近似路径偏好、legacy nprobes、上下界与 effort。legacy `nprobes` 在 effort 缺省时进入，minimum 与 maximum 独立下推，显式零最大值的转换规则由它自己表达。`configure_scanner` 再设置 `ordered_results` 与通常的 `limit` 和 `offset`，以及 `ef` 和 `query_parallelism`。`distance_range` 才拿到 lower/upper，别把向量 top_k 的 offset 与距离窗口混同。

### configure_scanner：大段并列接线但要识别例外

`configure_scanner` 的主要顺序是：排序提示、普通总 limit 与 offset、ef/并发、距离范围、索引开关、prefilter、投影、行元数据、批大小、fast_search、过滤、FTS、refine、distance metric、自动附评分列的设置，再到 order_by 和 scan_in_order。`Select::Columns` 对应 scanner.project；Dynamic 以及 Expr 用项目变换形式；表达式转成 SQL 对进入相应入口。`Select::All` 不调投影，因此不会把缺省变成写死的列名。有 with_row_id 才显式追加行标识，行地址则受先前 RTE 判断保护。过滤不是简单送一个字符串：已准备资格跳过普通 SQL filter，未准备且正则是可物化跨表谓词时就在此处准备；`QueryFilter::Substrait` 在普通配置中直接交给内核。

还有一个看似旁支却重要的条件：`scan_in_order == Some(true)` 时 `use_scalar_index(false)` 被显式设置，注释指出旧标量索引计划可能先把索引命中的行物化再和未索引分片合并，无法保证 manifest 的存储次序。关闭这条索引通道与此处分叉的后果，是从计划选择角度保证顺序，不是为结果新加一个 ORDER BY。`refine_factor` 存在而 `ef` 存在时分别写不同接口，后者更早下推。舍入和索引如何处理这些值是 Lance 的决定，LanceDB 在该函数里不调用距离计算。

### 子查询：一次配置，两份树，真正扫描在稍后

`configure_scanner` 返回 `Option<Arc<PreparedSubquery>>`。非空时 `create_plan` 先 `let mut preview_scanner = scanner.clone()` 再 `create_scanner_plan`，然后把原 scanner、请求和资格描述交给 `SubqueryPrefilterExec::new`。克隆使资格物化或内部界限重写不能污染后面精确回退的 scanner。注释特别写明延迟扫描器从原 bounds 开始；候选计划的预览并非真正执行资格计划的子节点，执行器 `children` 明确返回空列表。外层用户在 `explain` 上看到的是 `SubqueryPrefilterExec: eligibility before …`，不代表资格扫描已经执行。真的开始流时，算子取 `row_mask`，调用 `with_row_id_prefilter` 后再次规划并交给内核执行。这是延迟物化与改写的交界，不是重复做一次普通预过滤。多种过滤的合成与跨表资格规则由另一层负责，这里只说明返回非空后主计划如何保持两套输入。

### create_scanner_plan：出错要能看见，边界不被误装

调用 Lance 的 `create_plan` 出现错误时，宿主 `enrich_lance_field_not_found` 能识别单例的字段缺失错误，把顶层 schema 与可用的合格叶路径补进 `FieldNotFound` 诊断。它不会把一般执行错误都改写成字段缺失。随后，若显式请求并发，遍历 `ANNIvfBatchExec` 存在性，命中则返回批次 IVF 计划不支持 `query_parallelism`，不在用户不知情时引一条不同 ANN 计划。下一阶段识别 normalize 范围。若 `scanner.distance_range` 的公开边界不能用于内部平方距离比较，代码先把两个 `Option<f32>` 分别除 `COSINE_ANN_SCALE` 再重规划，否则复用原始计划。这里的条件比较两个候选边界元组，二者都是 None 时不额外创建计划；并不等于只要有余弦 ANN 就一定触发第二次规划。

### 距离尺度的精确接线

`normalized_l2_ann_indices` 先收集计划里的 ANN 节点，跳过非 Cosine，把同 UUID 只检查一次，再按该向量列对应的索引类型查 `vector_index_types`。命中压缩类型的 UUID 进集合；flat 别的类型或其输出已用其他尺度则不能整棵树统一换算。注释说明对单位向量，平方 L2 是余弦距离的两倍，归一化会保序但改变数值尺度。宿主把原公共尺度的精确分支留住，需要替换的部分用 `internal_plan` 对应节点；若索引类型混合、原和重建分支的列/指标/索引身份有出入，报 `Runtime`。有连续父节点时不把整个原父计划重写，而是小心替换孩子到真正 ANN 子树为止。`scale_distance_column` 检查当前 schema 有 `_distance` 才构造投影，否则原样返回。这是距离列输出边界的换算，不是再次改向量值，更不是自动对全部距离结果做某种归一化。

### 把树交付给执行器之前还发生了什么

`create_plan` 末尾无论是否有预览，都走 `create_scanner_plan`；只有提前命中 take、RTE、错误或递归多向量者直接返回。当用户选了 `Expr` 投影、过滤与融合，宿主可能补充评分列或重排等后续步骤；执行流在 `execute_generic_query` 侧才调用 `execute_plan`，再加批长和超时适配。因此不能只看 `create_plan` 返回树的名字，就断言所有后续结果一定和终端查到的结构逐字相同。

### 为什么这里做了这么多次“本可以交给内核”

宿主在本地持久化了 `Scanner` 配置、资格和可选边界，而 Lance 负责把配置兑现成逐步读取的计划。两条读取轮廓要在同一数据快照上组合，这次推迟资格读取、重规划用于候选的窗口，以及只为特定子树补投影就比整树再复制更便于集中维护。代价是异常的形状必须显式拒绝，否则同一条请求可能借“回退”绕过严格的 RTE 或距离约束。判断路径时应追踪节点来源而不是猜索引命中。

## 一次操作里数据怎么变

### 单请求从构建到收到计划

假设表没有 RTE write spec、没有排序，使用一个固定长度向量列，查询 limit=10，offset=0，没有显式距离范围和跨表过滤。构建器里请求中仍只有 query_vector 与 base。`canonicalized` 生成一个标记过的副本，take 分支不进入；VectorQueryRequest 仍引用查询数组。列解析得到向量列和类型，top_k 为 min(10, max(行数,1))。引入扫描器时，它本身还没有结果。随后 nearest 与用户设置的广度、上下界等参数成为扫描请求；configure_scanner 写入投影、过滤等描述。`scanner.create_plan` 输出一棵树；若没有待归一化的 ANN 分支，函数返回这棵树。数据在此时并未改成表的新版本，也没有产生向存储提交的修改，只是获得了如何读出数据的计划。

### 多向量：参数复制或是合并成一个数组

两个同维度固定向量且 offset 为零，走批量路径。构造的 FixedSizeListArray 从每一原向量各得到一个元素，前一条作为第一个列表条目。此时 k 交付给内核的是一组向量，不允许再设 scanner 全局 limit 截断总和。若请求带一个偏移才改用递归路径：每个子请求只含一条，树的根是通过 Union 合并后的 RepartitionExec，并多出 `query_index`。若列表列承载多向量语义，即使 query_vector 有很多条也不被误标为独立查询批量。所有这些改变发生在执行流建立之前。

### 带可物化子查询时：先有预览，后有资格扫描

`configure_scanner` 准备资格并返回它，主函数复制 scanner 求预览计划。这个预览属于扫描构造过程，并不是执行时已输出的资格掩码。执行器开始后先取 `row_mask` 资源，把可控的掩码送进非预览 scanner，再产生真正的结果流。预览树用于表达输出 schema 与规划结构，不能把它当作“同一查询所有操作已恰好运行一次”的证明。性能和 flops 观测也不能把预览当实际采样。

`create_scanner_plan` 的两份来源先按索引 UUID 匹配，仅被识别分支需改用内部边界。若只有余弦查询但没有命中压缩类型，或该查询指标是 L2，`normalized_l2_indices` 为空，直接返回未修改计划。若命中，替换前核对对应索引是否全属于标记集合，预测的 ANN 分支与内部生成数量一致；替换后选中的输出节点生成投影，父节点 consume 单位化的数值。精确节点和过滤兄弟流向不变。错误在替换时用 `Runtime` 重新交出，不会把未知分支当成安全输出。

### RTE 与 take 是两种更早的结果

`use_rte: None` 遇到启用 RTE 的写规格时，返回 LSM 计划而不推进普通基表分支；如果带 `search_effort`，在构造该分支前就可能因不支持而失败。`use_rte: false` 则跳过 RTE，接受不包含未收敛数据的结果。take 情形进入 `create_take_plan` 前连 `configure_scanner` 都没跑；它自行准备行标识、投影和次序恢复。因此诊断一个 take 查询却没有看到“普通过滤已下推”的构图，不能直接断言未应用条件，需要进入真正的取回路径。

## 关键取舍

### 保留可组合的请求，把能力差异集中在边界

`configure_scanner` 有大量 if 看起来可以拆成多个查询子类，但各字段的保留语义有利于生成计划、解释计划、预过滤与页切片复用。真正产生不同结果的形状才在入口分叉：take、RTE、子查询与多向量中不共用一种扫描的形态。代价是新增参数必须明确宿主下推、预约或拒绝三者之一，不能静默遗漏。

### 距离在父节点前归一化，不在用户层反复补偿

公共尺度等待让一个父节点可以处理精确与压缩分支而不带索引类型分支。等价的投影比修改所有父操作更内聚；代价是重建成本、树核验和精确/内部边界不得混用。图里的公式是单位向量情形的教学例子，不是浮点容差或无损变换的承诺。

### 图谱不是越短越好

查询若产生不同物理尺度，拼接是必要的；盲删节点就丢失 ANN 与精确的差异。本页不替 Lance 决定索引遍历顺序、并行分配、何时停止或具体使用哪种 `Exec`。即使计划明确显示索引节点，也只可断言宿主交付了一段索引检索子树，不能从单张图推出召回率或全部结果都来自该索引。

## 边界与常见误解

第一，**“有索引就会执行 ANN”不成立**。判断索引是否生效，要看实际使用的索引类型与计划结构，不是建索引时的成功提示。显式非有序输出、严格的 `scan_in_order(true)`、其他过滤等都可能改变实际执行形状；能否绕开则依选项与支持路径，不能从“建过索引”直接推断。

- **“带 `use_index(false)` 就保证整个计划只平扫”并不成立。** `configure_scanner` 确实传 `scanner.use_index`，但该函数不验证计划树只有平扫；RTE 等不支持形状可能拒绝该选项。宿主请求了一个偏好，不等于已经走完内核的计划选择，更不能替代逐子树的实测证据。

- **`order_by` 的兼容判定并非全在宿主 `create_plan`。** 该函数保留排序，交给 scanner；若 LSM 写层启用则可能被其 `reject_unsupported` 拒绝。take 与 preserve_order 也有更窄的冲突校验，以及针对按行标识取回的隐含输入顺序规则，不能把任意 take 与 order_by 一律判定为拒绝。

- **“缩放距离只是乘系数”要限于具体分支。** 规范化后余弦的两个单位向量输出为平方 L2，与 1 − cos 相差因子 2，但索引类型、边界规则和精确节点须分别处理；不能把公式套在所有分支或全体低效精确搜索上。

## 源码落点

请求与构建器、SQL 过滤规范化、行类型见 `rust/lancedb/src/query.rs` 的 `QueryRequest`、`canonicalized`、`QueryFilter`；native 委托位于 `rust/lancedb/src/table.rs`。核心在 `rust/lancedb/src/table/query.rs`：`create_plan` 负责形成请求，`configure_scanner` 负责逐项配置，`create_scanner_plan` 负责内核计划回来后的边界处理。`normalized_l2_ann_indices`、`normalize_ann_branches`、`replace_ann_branches`、`scale_distance_column` 解释树改写；`create_multi_vector_plan` 解释批量汇合。写入层约束移步 `rust/lancedb/src/table/query/lsm.rs` 的 `reject_unsupported`，跨表资格要读 `rust/lancedb/src/table/query/subquery_filter.rs` 的 `SubqueryPrefilterExec`。具体索引文件布局、距离公式与查询算法不在本仓，若要看实现应到相应的 Lance 版本核对；不要拼接当前仓中并不存在的内核文件路径。

## 参考

- [LanceDB 查询规划源码](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/query.rs)：比较 `create_plan`、`configure_scanner`、`create_scanner_plan` 的调用关系，并读距离尺度注释。
- [LanceDB LSM 扫描与跨表过滤实现](https://github.com/lancedb/lancedb/tree/main/rust/lancedb/src/table/query)：查看相邻模块何时在规划前改道与拒绝不支持形状。
- 选题的扫描器配置、过滤与正常化方向可对读；不能由此推出任意 `order_by` 都通用回退，实际代码还存在其他扫描形态、显式拒绝与内核自主规划。

## 与主核 / AI 的关系

相似机制在 `projects/engine/db` 是查询请求转扫描接口、下推谓词与查询计划描述；可以对照其 `engine/db/src/spi/index_am.h` 与 `engine/db/src/storage/heap_scan.c`，但这里不假定两边接口的命名或功能完全等同。对检索 Agent，最实用的纪律是保留两个观察量：实际收到的执行树，以及结果列的单位。先读懂树的索引分支与过滤分支，再评价召回；诊断距离阈值、融合与 rerank 时，确切区分公开尺度和内核内部尺度，能避免把一个算法误差误诊成数据缺失。知识可运行，前提是把可验证的规划行为、参数语义和仍未核实的运行时性能分开陈述。

<figure class="wiki-viz" data-viz="lancedb-create-plan-ann-tree" data-kind="tree-ops" data-title="检索分支与过滤分支怎样汇合"></figure>

<figure class="wiki-viz" data-viz="lancedb-create-plan-fallback-structure" data-kind="flow-chart" data-title="何时在规划器交接处失败或走回退"></figure>

<figure class="wiki-viz" data-viz="lancedb-create-plan-distance-trace" data-kind="trace-path" data-title="余弦计划改写：把候选的距离带回公共尺度"></figure>
