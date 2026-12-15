---
project: lancedb
feature: scan-pagination-projection
title: 普通扫描查询与分页：不检索只翻数据时怎么取行
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/query.rs
    symbols: [QueryRequest, Select, QueryBase, limit, offset, select, DEFAULT_TOP_K]
  - path: rust/lancedb/src/table/query.rs
    symbols: [execute_generic_query, create_plan, configure_scanner, execute_query]
  - path: rust/lancedb/src/utils/mod.rs
    symbols: [MaxBatchLengthStream, new_boxed]
---

# 普通扫描查询与分页：不检索只翻数据时怎么取行

## 先讲个场景

并不是每次访问数据库都要算相似度。管理后台要列出最近入库的文档，导出任务要把整张表按每批一万行拉出来处理，调试时想看某一列的前一百个值——这些场景里没有查询向量，也没有全文关键词，只有「按存储顺序把行翻出来」这一个诉求。如果把这类请求硬塞进向量查询，就得凭空造一个查询向量、接受默认 top-k 的截断、还要背上距离计算的开销，显然不对。LanceDB 为此留了一条独立的普通扫描查询路径：`table.query()` 不带任何 `nearest_to` 或 `full_text_search`，执行时就是一次可能带过滤的扫描。开发者在这条路径上只需回答三个问题——跳过多少行、返回多少行、返回哪几列——分别对应 `offset`、`limit` 与 `select`。结果不是一次性拼成一张大表返回，而是以 Arrow `RecordBatch` 流的形式一批批吐出来，调用方可以边收边处理，不必把整张表读进内存。这一页讲清这条最朴素的查询路径：请求里分页与投影字段怎么摆、构建到取批次的推进顺序怎样、以及为什么 offset 越大越慢。

<figure class="wiki-viz" data-viz="lancedb-scan-pagination-projection-steps" data-kind="step-machine" data-title="先定投影、再定过滤、再定分页的推进顺序"></figure>

## 一句话职责

把「跳过前 offset 行、取 limit 行、只返回 select 指定的列」编码进一个 `QueryRequest`，经 `create_plan` 变成扫描计划，由 `configure_scanner` 把分页与投影下推给扫描器，最后以受 `MaxBatchLengthStream` 切分的 Arrow 批次流返回。

## 机制是什么

### 普通查询与向量查询的分界

`table.query()` 造出来的是 `Query`，内部持有一个 `QueryRequest`。只要不调用 `nearest_to` 或 `full_text_search`，这个请求就代表一次普通扫描：源码注释写得很直接，"This will result in a (potentially filtered) scan if executed"。向量查询则一定要有 `limit`，默认 `DEFAULT_TOP_K`（值为 10）；普通扫描默认没有 `limit`，不设就返回所有有效行。这个差别是理解分页语义的前提——同一个 `offset`/`limit` 字段，在普通扫描里是「翻页」，在向量查询里是「top-k 之后截一段」。

### QueryBase 是共用的参数面

`limit`、`offset`、`only_if`、`select`、`fast_search`、`postfilter` 等方法定义在 `QueryBase` trait 上，扫描查询与向量查询都能用。`Query` 的实现里 `limit` 只是把 `self.mut_query().limit = Some(limit)`，`offset` 同理写 `Some(offset)`；`select` 把整个 `Select` 枚举塞进 `self.mut_query().select`。也就是说构建器阶段只做字段赋值，不做校验、不做计划——所有决定都推迟到 `execute` 或 `create_plan`。这种「先攒请求、后统一解释」的分层让同一套参数能同时服务本地扫描、向量检索、全文检索与服务端下推。

### offset 与 limit 的默认与边界

`QueryRequest::default()` 里 `limit: None`、`offset: None`。普通扫描遇到 `None` 就是不截断、从头开始；向量查询在 `nearest_to` 里若发现 `limit` 仍为 `None`，会补上 `DEFAULT_TOP_K`。`offset` 在计划期被转成 `i64`：`scanner.limit` 接收一个 `i64` 上限与一个 `i64` 偏移，超过 `i64::MAX` 的 `usize` 用 `unwrap_or(i64::MAX)` 饱和处理，limit 还额外做 `min(i64::MAX - offset)` 防止相加溢出。这些细节说明分页字段虽是普通整数，落到 Lance 扫描器时已经被规范化成有界值。

### Select 的四种投影形态

`Select` 是枚举，四个变体：`All` 选所有非系统列（注释明确警告它总是比只选需要的列慢）；`Columns(Vec<String>)` 选指定列；`Dynamic(Vec<(String, String)>)` 每项给输出列名与一段 SQL 表达式，等价于 `SELECT a+b AS combined`；`Expr(Vec<(String, Expr)>)` 是类型安全版本，用 DataFusion 表达式代替 SQL 字符串。`columns`、`dynamic`、`expr_projection` 三个构造函数只是把切片收集成拥有所有权的向量。投影顺序按调用方给出的顺序保留，与写入时的列顺序无关。列式存储让投影成为真正的 I/O 优化——只把需要的列读出来，而不是读全行再丢列。

### 结果以 Arrow 批次流返回

`execute` 返回的是 `DatasetRecordBatchStream`，一个异步流，元素是一个个 `RecordBatch`。`execute_generic_query` 先把计划交给 `execute_plan` 得到内层流，再套一层 `MaxBatchLengthStream` 按 `max_batch_length` 把过大的批次切片，最后可选地再套 `TimeoutStream` 做超时控制。切批逻辑在 `poll_next` 里维护 `buffered_batch` 与 `buffered_offset`，每次吐不超过上限的一段。这意味着调用方拿到的批次边界不一定等于扫描器的物理批次边界——一批一万行可能被切成十批一千行，但总行数与顺序不变。

### 普通查询在计划期被统一成向量视图

`create_plan` 里有一句关键转换：`AnyQuery::Query(request) => VectorQueryRequest::from_plain_query(query)`。普通查询在计划阶段被包成向量查询请求的形状，这样后面的路由、`check_filter`、扫描器配置都能共用一条代码路径；只是没有 `nearest`，所以扫描器不会走最近邻搜索，只做过滤与顺序扫描。这也是为什么普通扫描能自然继承过滤下推、RTE 读路由等能力——它不是另一套执行引擎，而是同一执行引擎里「没有搜索目标」的那种形态。

<figure class="wiki-viz" data-viz="lancedb-scan-pagination-projection-fields" data-kind="struct-layout" data-title="扫描请求里 limit、offset、select 与 take 元数据的字段布局"></figure>

## 数据结构长什么样

### QueryRequest 里的分页三元组

`QueryRequest` 里与分页直接相关的是 `limit: Option<usize>`、`offset: Option<usize>` 以及 `take_offsets: Option<Vec<u64>>`。前两个是用户可见的分页旋钮；第三个带着 `#[doc(hidden)]`，是 `TakeQuery` 转换出来的客户端执行元数据，注释写明它不会发给远端服务。`limit` 与 `offset` 用 `Option` 而不是裸整数，是为了区分「没设」与「设为零」——普通扫描没设 `limit` 意味着不截断，而 `limit(0)` 意味着明确要零行，两者语义不同。

### 客户端元数据不参与远程协议

`take_offsets`、`take_row_ids`、`preserve_order` 三个字段都用 `#[doc(hidden)]` 标注，注释一致强调"not sent to remote services"。它们服务于按数据集偏移或行 id 取行的 `TakeQuery`：查询执行完后，用这份元数据把命中行的出现次数与顺序恢复成请求里的样子。分清楚这层很重要——`offset` 是服务端扫描要跳过的行数，而 `take_offsets` 是客户端重组顺序用的偏移列表，两者名字相近但作用域完全不同。普通分页查询里这几个字段始终是 `None`，不参与计划。

### Select 的内存布局

`Select::All` 不携带数据，零开销；`Columns` 持一个字符串向量；`Dynamic` 持一个「输出名—SQL 串」对向量；`Expr` 持一个「输出名—DataFusion 表达式」对向量。构建器里的 `select` 方法整体替换这个枚举，不逐个合并——连续调两次 `select`，后一次覆盖前一次。这与过滤条件恰好相反，过滤会 AND 合成，投影是置换语义，理解这一点能避免「以为两次 select 会叠加列」的误解。

### QueryExecutionOptions 与批次上限

`QueryExecutionOptions` 带 `max_batch_length`、`timeout` 等执行期选项，`without_output_batch_length_limit` 返回去掉批次上限的副本，供需要拿到完整批次的路径（如 rerank、take 内部）使用。批次上限只在 `execute_generic_query` 的最外层用 `MaxBatchLengthStream::new_boxed` 施加：`new_boxed` 在 `max_batch_length == 0` 时直接返回内层流，不套包装；否则包一层切片流。于是「要不要切批」是执行选项，不是请求字段——同一个 `QueryRequest` 可以用不同批次策略执行多次。

### Query = 父表句柄 + 请求

`Query` 结构体只有两个字段：`parent: Arc<dyn BaseTable>` 与 `request: QueryRequest`。父表句柄决定从哪张表读、走本地还是远端；请求携带全部查询参数。这种拆分让同一个请求可以钉住不同快照重复执行——`Query` 可克隆，注释说"can be reused to issue the same query multiple times"。分页查询做「上一页/下一页」时，只改 request 里的 `offset` 再执行一次，不必重建句柄。

### 默认值一览

`Default for QueryRequest` 给出全部基线：`select: Select::All`、`fast_search: false`、`prefilter: true`、`with_row_id: false`、`ordered_results: true`、`scan_in_order: None`、`use_rte: None`，以及前面提到的 `limit`/`offset` 均为 `None`。普通扫描的「朴素默认」就是：按存储顺序、读所有列、不过滤、不截断、不返回行 id。分页与投影都是在这个基线上逐字段覆盖出来的。

<figure class="wiki-viz" data-viz="lancedb-scan-pagination-projection-curve" data-kind="curve-plot" data-title="offset 增大时扫描行数与返回行数的交叉曲线"></figure>

## 怎么实现的

### 从 table.query 到 QueryRequest

调用 `table.query()` 得到一个 `Query`，其内部 `QueryRequest` 走 `Default`。开发者链式调用 `offset(100).limit(20).select(Select::columns(&["id", "text"]))`，每个方法都通过 `self.mut_query()` 拿到可变请求引用并只改一个字段。此时没有任何 I/O，也没有校验——构建器永远返回 `Self`，这使得链式写法顺畅，但也意味着非法组合（例如后文会讲的过滤合成失败）必须留到执行期报错。

### 执行入口做路由与选项归一化

`execute` 最终进到 `execute_query`（`table/query.rs`）。它先判断能否下推到 namespace 服务端：若表带写规格、或请求里出现 `query_parallelism`、`use_rte`、`order_by`、`scan_in_order` 等本地专有语义，就不下推，走 `execute_generic_query`。普通分页查询若只有 `limit`/`offset`/`select`，在支持下推的服务端可以把这些字段翻译成服务端查询参数（源码里 `offset: q.offset.map(|o| o as i32)`），减少回传数据量；否则一律走本地 DataFusion 执行。

### create_plan 的规范化与去重

`create_plan` 第一件事是 `query.canonicalized()?`，把请求规范成统一形态——包括把 SQL 谓词里的双引号标识符改成反引号、把隐式 top-k 补成默认值等；这样后面各条执行路径看到的都是同一套规范化请求。接着 `validate_scan_in_order` 校验顺序扫描约束：普通扫描可以开 `scan_in_order(true)` 按 manifest 顺序翻页，但一旦同时带了 `order_by` 排序或走向量/全文路径就会报错，因为存储顺序与排序结果是两个不同口径。若 `request.has_take()` 为真则走 `create_take_plan` 分支。普通分页请求的 `take_*` 都是 `None`，所以跳过这个分支。随后普通查询被 `VectorQueryRequest::from_plain_query` 包成向量视图，依次跑 `check_filter`、`validate_search_effort`、`validate_query_parallelism`——这些校验在计划期集中完成，保证后面配置扫描器时拿到的是合法请求，而不是让某个非法组合一路跑到执行引擎里才炸。

### 拿数据集句柄与 RTE 路由

计划器通过 `table.dataset.get().await?` 拿到当前数据集快照（若请求带准备好的子查询，则用子查询里钉住的数据集）。接着看表有没有 RTE 写规格：有就把读路由到 LSM 扫描器，以便看到尚未收敛进基准表的实时写；没有就走基准表扫描。`use_rte` 显式设为 `true` 但表没有写规格时会直接报 `InvalidInput`。普通分页查询在带 RTE 的表上会读到实时层，这点翻页时必须留意——两页之间若发生实时写，同一 offset 可能指向不同行。

### configure_scanner 把分页下推

`configure_scanner` 是分页真正落地的地方。对非批量查询，它先算 `offset`，再调 `scanner.limit(...)`，把 limit 与 offset 一起交给扫描器；批量查询因为 `nearest` 已经对每个向量应用了 k，跳过全局 limit，避免把合并结果截短。这里 limit 被 `i64::try_from(...).unwrap_or(i64::MAX)` 规范，再与 `i64::MAX - offset` 取最小，防止溢出。分页不是取回全部行后在客户端切片，而是在扫描器层就限制读取量——这是深分页性能的根源：offset 越大，扫描器要跳过的行越多，但返回行数恒定。

### 投影在扫描器层生效

`Select::All` 走默认，不调 project；`Columns` 调 `scanner.project(columns)`；`Dynamic` 与 `Expr` 都调 `scanner.project_with_transform`，后者接收列名—表达式对。数据以列式存储，投影直接决定读哪些列文件，跳过未选中列的 I/O。投影还有一个副作用：当查询带 `_score` / `_distance` 之类的评分列时，`disable_scoring_autoprojection` 决定是否自动带上它们——默认是自动带，投影里没写也会出现评分列。

### 从计划到 Arrow 批次流

`create_scanner_plan` 调扫描器的 `try_into_stream` 得到物理计划，`execute_plan` 执行它。`execute_generic_query` 把内层流包进 `MaxBatchLengthStream`，它按 `buffered_offset` 逐段切分批次，每段不超过 `max_batch_length`；`max_batch_length == 0` 时不切。再往外可选包 `TimeoutStream` 做超时。最终 `DatasetRecordBatchStream::new(inner)` 把流封成公开类型。调用方用 `try_collect::<Vec<RecordBatch>>()` 收集，或逐批迭代——分页查询通常逐批处理，避免一次性占用与 limit 相当的内存。

### 元数据查询是另一条并行路径

`execute_with_metadata` 在扫描配置前先校验 `total_hits` 之类的元数据请求：它要求行级扫描或词法谓词，RTE 扫描不支持。配置好扫描器后走 `try_into_stream_with_metadata`，把命中总数与批次流一起返回。这条路径与分页正交——`total_hits` 告诉你总共有多少行匹配，配合 `offset`/`limit` 才能算出总页数，但它本身不参与翻页。

### 带 take 的查询走独立计划

当 `has_take()` 为真（按偏移或行 id 取行），`create_plan` 转去 `create_take_plan`：它把取行请求转成 `_rowoffset IN (...)` 之类的过滤，执行时恢复顺序与重复次数，并在最后套 `GlobalLimitExec` 施加 `output_offset` 与 `output_limit`。普通分页查询不会走到这里，但读懂这条分支能明白为什么 `take_offsets` 被标成客户端元数据——它是取行专用的重组信息，与服务端扫描分页分属两套机制。

## 一次操作里数据怎么变

### 起点：空请求

`table.query()` 造出的请求里 `limit`、`offset` 都是 `None`，`select` 是 `All`。此时执行会读全表所有列——源码注释明确说这样"always be slower"。翻页场景的第一步就是给这个空请求填分页与投影。

### 设置偏移与上限

调 `offset(200).limit(50)` 后，请求变成 `limit: Some(50)`、`offset: Some(200)`。构建器只改这两个格子，不动 `select`、不动过滤。如果先调 `limit` 再调 `limit`，后值覆盖前值；`offset` 同理。这一步没有 I/O，可以随意重排调用顺序——直到执行期才由 `configure_scanner` 统一解释。

### 设置投影

调 `select(Select::columns(&["id", "text"]))` 把 `All` 换成 `Columns(["id","text"])`。这一步整体替换投影枚举，若之前设过其他投影会被丢掉。扫描器随后只打开 `id` 与 `text` 两列的文件，其他列不读——这是分页查询里性价比最高的一步优化。

### 计划期规范化

`execute` 触发 `create_plan`：请求被 `canonicalized`，普通查询包成 `VectorQueryRequest`，跑完三个校验，拿到数据集句柄，再进 `configure_scanner`。`offset(200)` 被转成 `i64(200)`，`limit(50)` 被转成 `i64(50)`，一起交给 `scanner.limit`。投影被翻译成 `scanner.project(&["id","text"])`。至此请求字段已经变成扫描器上的配置。

### 取第一批

`execute_plan` 产出内层批次流，`MaxBatchLengthStream` 按上限切片。调用方拿到第一批 `RecordBatch`，里面只有 `id`、`text` 两列、最多 50 行。若是首屏请求，`offset` 通常为 0，扫描器从头读；若是「下一页」，`offset` 为 200，扫描器要先跳过前 200 行再开始返回。

### 翻到下一页

「下一页」不必重建查询，只把 `offset` 改成 250 再执行一次。每一次执行都重新做计划、重新拿数据集快照——这意味着两页之间若有写入，行集可能变化，offset 分页不保证快照一致。要稳定翻页，得让句柄钉住版本，或改用基于行 id / 游标的方案。这就是 offset 分页在大表上的根本局限：它按位置取行，而位置会随写入漂移。若服务端下推开启，`offset` 会被翻译成服务端请求里的 `i32`，语义不变但省掉回传全量数据；若请求里出现 `order_by`、`scan_in_order` 等专有语义，就会回退本地执行，一致性口径也要跟着本地快照走。

调用方逐批收到 `RecordBatch`，对每批做业务处理；`MaxBatchLengthStream` 已按 `max_batch_length` 切好段，不必自己管批次大小。收集完 limit 行之后这一页就结束了。`execute` 返回的流可以被提前 drop 掉结束——扫描器只读取到实际消费的位置，不会因为设了很大的 limit 就读完整张表。流式返回让「取 100 行看看」和「取一百万行慢慢处理」走同一条路径，区别只在调用方消费多少批。

## 关键取舍

### offset/limit vs 游标

offset 分页实现简单、任意跳页，但代价随 offset 线性增长——扫描器必须数过前面所有行才能开始返回。游标方案（按上一页最后一行 id 继续）避免了重复扫描，但只能顺序前进、不能跳到任意页。LanceDB 同时提供 `take_offsets`/`take_row_ids` 的取行路径，可在已知行位置时精确取回，适合"跳到这一行"而非"跳到第 N 页"。分页场景应按交互形态选：后台管理跳页用 offset，数据管道全量扫描用游标或逐批流。

### 投影下推 vs 客户端过滤

把投影交给扫描器，列式存储只读选中列，I/O 最省；代价是动态列（`Dynamic`/`Expr`）要在扫描时求值，复杂表达式会占 CPU。客户端取回全列再丢列则永远多读数据。源码注释把"always limit queries to the columns that you need"写成最佳实践，凡事能投影就投影。

### 流式批次 vs 一次收集

流式返回让内存占用与 limit 脱钩——可以把 limit 设成很大、边收边处理，不必一次开一块大内存。代价是调用方要处理异步流与批次边界。Rerank、take 等需要看完整结果集的路径会用 `without_output_batch_length_limit` 拿到不切分的批次，这说明批次上限是可调的取舍，不是固定规则。

### 深分页的代价

offset 增大时，返回行数恒定（等于 limit），但扫描器要跳过的行数线性上升，耗时也随之上升。对 limit 固定的曲线，一条线是平的（返回行），另一条线随 offset 上翘（扫描代价），两条线在某个深度交叉——越过这个深度，分页就比全量扫描还贵。游标或快照分区能把这条上翘的曲线压平，是深分页的正确解法。

## 边界与常见误解

- **普通扫描没有默认 limit**：不调 `limit` 会返回所有有效行；只有向量查询默认补 `DEFAULT_TOP_K`（10）。
- **两次 select 不是叠加**：投影是整体置换，第二次 `select` 覆盖第一次；只有过滤条件才会 AND 合成。
- **offset 是行偏移不是字节偏移**：它是"跳过多少行"，由扫描器在行级计数，与数据文件大小无关。
- **take_offsets 不是 offset**：前者是客户端重组顺序用的隐藏元数据、不发远端；后者是服务端扫描要跳过的行数。
- **批次边界不等于物理边界**：`MaxBatchLengthStream` 会把大批次切成小段，看到的批次数不代表扫描器读了多少批。
- **offset 分页不保证跨页快照一致**：每次执行重取数据集句柄，两页之间若有写入，同一 offset 指向的行可能不同。
- **limit 超过 i64::MAX 会饱和**：计划期用 `unwrap_or(i64::MAX)` 处理，limit 还会与 `i64::MAX - offset` 取最小防溢出。
- **带 RTE 写规格的表读实时层**：普通扫描也会路由到 LSM 扫描器，分页时可能看到未收敛的写。
- **投影影响评分列**：默认会自动带上 `_score` / `_distance`，要关闭得用 `disable_scoring_autoprojection`。
- **元数据查询与分页正交**：`total_hits` 只告诉你匹配总数，不参与翻页，而且不支持 RTE 扫描。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/query.rs` | `QueryRequest` / `QueryBase` / `Query` | 请求结构、共用参数 trait 与查询句柄 |
| `rust/lancedb/src/query.rs` | `limit` / `offset` / `select` / `DEFAULT_TOP_K` | 分页与投影的构建器入口及默认 top-k |
| `rust/lancedb/src/query.rs` | `Select` | 投影的四种形态与构造函数 |
| `rust/lancedb/src/table/query.rs` | `execute_query` / `execute_generic_query` | 执行路由与本地批次流封装 |
| `rust/lancedb/src/table/query.rs` | `create_plan` / `configure_scanner` | 计划规范化、分页下推与投影配置 |
| `rust/lancedb/src/utils/mod.rs` | `MaxBatchLengthStream` / `new_boxed` | 批次上限切分流的封装 |

## 参考

- [LanceDB 官方文档](https://docs.lancedb.com/)
- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)
- [Apache Arrow RecordBatch 说明](https://arrow.apache.org/docs/python/generated/pyarrow.RecordBatch.html)

## 与主核 / AI 的关系

普通扫描分页对应主核 `engine/db/` 的顺序扫描与 LIMIT/OFFSET 执行器：都把「跳过多少、返回多少、投影哪几列」下推到扫描层，而不是取回全部行再裁。差别在于 LanceDB 把结果做成 Arrow 批次流，列式投影直接省 I/O，而主核按行页扫描，投影更多是 CPU 层的裁剪。

对 AI 工程而言有三点要记住：其一，翻数据不要误用向量查询，普通 `query()` 就没有搜索目标；其二，把投影当默认优化，只读需要的列，动态列要评估求值成本；其三，深分页要警惕——offset 越大扫描越贵，且跨页不保证快照一致，全量数据处理应选逐批流或游标，而不是反复加深 offset。把「分页字段是扫描器配置，不是客户端切片」这一点讲清，agent 才能预测一次翻页的真实代价。
