---
project: lancedb
feature: sql-query-arrow-flight
title: SQL 查询与 Arrow Flight 通道
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/remote/sql.rs
    symbols: [SqlClient, SqlClientInner, StreamingQuery, RemoteQuery, open_result_endpoint, poll_continuation, prepare_result, cancel_inner, QueryLifecycle, RegisteredQuery, QueryRegistry]
  - path: rust/lancedb/src/remote/sql/stream.rs
    symbols: [StreamingQuery, QueryResponse, Submission, Lifecycle, describe, prepare]
  - path: rust/lancedb/src/sql.rs
    symbols: [Query, QueryOptions, QueryDescription, QueryStatus]
---

# SQL 查询与 Arrow Flight 通道

## 先讲个场景

业务已经知道怎样写结构化查询，却不想把结果先拉成一大块 JSON，再转回列式数组。它希望 SQL 直接交给远端服务，收到的每一批数据都保留 Arrow 的类型。提交时服务也可能先回一个待取结果的状态，之后才给可读取的端点。开发者的代码因此不能假定第一次调用就等于拿到了全部结果。

`SqlClient::execute` 把这两条路线接纳到同一个 `Query`。同一份公开接口提供描述、打开读取器和取消；下面的实现说明哪条路会发什么请求，以及结果只是部分到达时，客户端如何继续工作。

这里有三样容易混在一起的事务需要分开看：一是客户端与远端之间的这一次执行请求，它可能马上给出数据流，也可能只给出一张续票；二是本地句柄登记的那条记录，它只在当前连接的一份注册表里有效，过期或被移走之后同一编号就不再被认得；三是服务端可能落盘的一条作业记录，它有自己的持久编号，能在进程重启后用作业接口重新打开。三者都可能被称为“查询”或“结果”，却分别由不同的代码路径管理。忘记这层区分，最容易写出的错误代码就是把本地句柄的存活时间当成服务端作业的存活时间，或者把第一次调用里读到的头几批数据当成已经取全。

<figure class="wiki-viz" data-viz="lancedb-sql-submit-flight-sequence" data-kind="sequence-diagram" data-title="提交 SQL 到取得结果流"></figure>

## 一句话职责

把结构化查询转换成 Flight SQL 执行请求，按服务端返回的决策在直接流与延迟取结果之间接续，并让同一查询句柄能报告状态或请求取消。

## 机制是什么

SQL 通道是远端客户端的一层执行协议，不是本地 SQL 解析器。`StreamingQuery::open` 选路：没有参数时向 `do_get` 发带编码命令的票据，有参数时用 `do_exchange` 发送参数批次和命令描述符。服务端可以返回行流，也可以回传 `QueryResponse` 里的 `PollInfo`。后面 `RemoteQuery` 在描述信息或续票中寻找结果端点，用 `do_get` 打开端点，再以 `FlightRecordBatchStream` 解码为批次。

一次连接并不代表一次查询，也不代表每个结果批次都要重新提交。`SqlClient` 里的查询注册表用连接范围内的句柄编号索引对象，`job_id` 则是与服务端持久作业相关的另一编号，两者不可互换。

## 数据结构长什么样

`Query` 持有 `Arc<dyn QueryHandle>`，所以它的 `describe`、`reader`、`cancel` 与 `id`、`job_id` 五个方法都不依赖背后是哪套实现。真正的差别藏在两个句柄里。`StreamingQueryHandle` 包住 `StreamingQuery`，后者用一个 `StdMutex<Option<ResultEndpointStream>>` 存着初始调用交回来的那条流，直到有读者接管或者取消把连接取走；另有一个 `lifecycle` 记录 `Running`、`Finished`、`Cancelled`、`Failed(String)` 四种结局，失败文本是把 `Error::Runtime` 剥壳之后存的，于是 `describe` 再包一次时不会叠出两层“Runtime error”。`RemoteQueryHandle` 包住 `RemoteQuery`，它不存流，存的是最新一份 `PollInfo`、连续查询用的 `poll_gate`、取消用的 `cancel_gate`、两个 `Notify`、终止时间、最后访问时间以及一枚 `cancel_request_uncertain` 原子标志。

`RemoteQuery` 的内部生命周期比公开枚举多一个阶段：`Running`、`Ready`、`Cancelling`、`Completed`、`Cancelled`。公开的 `QueryStatus` 只有 `Running`、`Finished`、`Cancelling`、`Cancelled` 四个值，所以 `Ready` 与 `Completed` 对外都报成“已完成”，而内部仍要靠这两个状态判断当前能不能去打开端点、能不能把取消请求变成既成事实。`query_description` 就是做这层翻译的地方：描述里带的是内部状态、当前续票给出的进度数值，以及从到期时间换算出的 `expires_at`，不含别的网络往返。

类型上能把三层分得很干净。`PollInfo` 是服务端给的一张“以后这样来问”的凭据，带可选的 `flight_descriptor` 与可选的已有结果信息；`FlightEndpoint` 是公布的取结果入口，含一张 `ticket`；`ResultEndpointStream` 则是客户端真正打开之后的对象，里面同时握住 `FlightRecordBatchStream`、打开它时新生成的请求编号、单次读取超时，以及服务端在这些元数据里可能顺带回传的作业编号。`PreparedSqlResult` 只保存准备阶段认定的结果：已经确定的 `schema`、下一个要打开的端点下标、当前仍打开的端点流，以及从首批里留下的一条批次。`SqlClientInner` 里的连接用 `OnceCell` 推迟建立，命名空间、总时限、`cancel_on_drop` 与一份连接配置都随每次克隆附在请求上；`SqlConnection` 只放 gRPC 通道与服务客户端，注释写明取消还要靠通道上的拦截器判断请求有没有真正派发。`QueryOptions` 只有 `timeout`、`read_timeout`、`cancel_on_drop` 三个字段，总时限管提交与消费合在一起的过程，单次读取时限只管等一条回复或下一批数据，两者不是同一个计时器。`Submission` 只有 `Stream` 与 `Deferred` 两臂，说明一次提交在客户端只可能落到这两条路之一。

| 对象 | 持有内容 | 与邻近对象的区别 |
|---|---|---|
| `SqlClientInner` | 数据库、命名空间、`OnceCell<SqlConnection>`、请求期限 | 惰性连接；同一次查询的不同请求仍会生成新的请求标识 |
| `StreamingQuery` | `response`、`lifecycle`、取消通知以及登记存活时间 | 初始调用直接提供数据，不能把缓存项误当任务日志 |
| `RemoteQuery` | `PollInfo`、`poll_gate`、`cancel_gate`、`lifecycle` 与失败信息 | 回包存在本地，取结果需要继续轮询或打开端点 |
| `PreparedSqlResult` | `schema`、`next_endpoint`、一个活动的端点流和首批缓存 | 用于跨端点切换及校验每批模式 |

分配一个查询编号并未完成提交；关闭句柄和断流也不是同一个动作，直接流由持有连接的 `StreamingQuery` 管，延迟流由能保存续票的 `RemoteQuery` 管。

<figure class="wiki-viz" data-viz="lancedb-sql-query-fields-layout" data-kind="struct-layout" data-title="延迟查询的结果准备：轮询、端点与收尾"></figure>

## 怎么实现的

### 一是先校验参数行数与命名空间

`execute_with_submission` 先校验查询总时限，超过实行上限的本地输入会被拒绝；`StreamingQuery::open` 检查可选参数必须是恰好一行，多行和零行都不会被偷偷截成一条。空命名空间表示为字符串 `public`，非空路径以美元符号拼接后交给请求头。命名空间是默认查询上下文，真正的 SQL 文本仍由语句决定访问哪张表。

### 二是通过带参数与否选择 Flight 调用

查询文本编码进 `CommandStatementQuery` 的 `query`；该命令没有设置事务编号。无参数时，把包装后的命令塞进票据，用 `do_get` 让结果流直接出现。有参数时通过 `FlightDataEncoderBuilder` 编码参数与 `FlightDescriptor`，交给 `do_exchange`。两条路都构建请求元数据并应用剩余期限，首次等待受读取超时限制。`Cancellation` 是这层看到执行请求之后的选择，不代表执行会在任何路径上同步开始。

### 三是从带外决策读出轮询信息

`open` 发出 `lancedb-sql-protocol` 的 `adaptive-v1` 协商标记。响应回同样的值时，客户端先从流上读第一条 Flight 消息，不直接把它交给普通批次解码器。若这条消息已经带数据头或数据体，就拒绝；接着解外层 `Any`，要求类型为 `lancedb.sql.QueryResponse`，再解码其中的 `poll_info`。

有有效的 `info` 或 `flight_descriptor` 时，说明服务把工作留作延迟执行。`SubmittedQuery` 保留的实际结果是 `Deferred(PollInfo)`，同时保留从响应取得的作业编号。没有这条协商决策时，沿用 Flight 行流解码。协议头、类型名与错误文本都是类型化校验，而非以是否出现某列猜测服务端意思。

### 四是一次 reader 调用只交出消费权

两条句柄都使用 `result_started` 原子标志，以 `compare_exchange` 防止并发第二次开流。已经失败的延迟查询在开流前直接报告保存的错误。直接读取的流在等待首批时临时借出，未来被取消而尚未断掉查询时，会把未消费的流归还，让下一次读取能够重提；但已经读到错误不自动回滚，取消也已经发生时不归还。`ResultStartGuard` 只负责失败开流时复位标志，成功后批数据才经容量为二的通道前往消费者。

### 五是为延迟结果寻找可取的端点

`RemoteQuery::prepare_result` 先检查是否有已发布结果，优先取得首个端点并打开它；拿到第一批后就带着该批的 `RecordBatch::schema` 返回。若首批为空，可以改从端点流的模式取模式，避免把尚未观察到数据误解为没有结果结构。已结束且没有端点、但带模式的查询也能生成空结果读取器。若既没有可用结果又还有 `flight_descriptor`，它继续状态推进，直到满足其一。描述已结束却连结果信息也没有，则会显式报错。

`prepare_result` 不是一次把所有端点下载完。其后续 `run_result_stream` 沿片段依次使用并释放端点流；每个批次的模式必须与准备时保存的模式相同，否则报错。当前公布端点都已读完而仍有续票，就先轮询再打开新公布的结果。若此前公布的端点消失且连对应已有流的位置都无法继续，它用“SQL service removed a previously advertised result endpoint”表达流程被破坏，而不会假装正常结束。

<figure class="wiki-viz" data-viz="lancedb-sql-endpoint-route" data-kind="flow-chart" data-title="直接流、延迟结果，以及取消时的选择"></figure>

### 六是状态、进度与取消各有权限边界

`describe` 会触达状态；直接流的 `Lifecycle::Finished` 来自流已经到达结尾，即使不读批次，服务端也可能仍报告执行中；延迟流的关闭续票对应服务端准备出结果的阶段。读取并消费完结果，与状态进入就绪或结束，也不是同一个宣告。取消请求对延迟查询使用 `CancelFlightInfo` 动作，会话收到不同状态后分别处理：已取消确立本地终态，取消中仍有过渡，服务拒绝取消时恢复此前等待的状态。`CancelStatus::Unspecified` 是语意未定的返回，不能算服务承认取消。句柄保留 `Running` 与 `Ready` 的内部阶段；它们不等于可以无条件把取消交换当作已执行的服务端确认。

直接流取消则立即将正在执行的流落到取消态，并丢弃未读连接。`cancel_on_drop` 只给延迟句柄未开结果或读者的丢弃加自动尝试取消，默认不这样做；这个开关不是让所有权与服务端持久作业共享一个销毁时间。取得 `job_id` 后，要取消服务端作业本身，公开注释指向连接上按作业编号取消的接口。

## 一次操作里数据怎么变

假设服务先接受 SQL，接着发布一个待取端点和一条续票。**登记**：`RegisteredQuery::Polled` 放进注册表，公开句柄拿到连接内编号，此时登记的只有一份 `PollInfo`，没有数据流。**首次描述**：对方若仍返回续票，句柄保存的是最新 `PollInfo`，进度只是此时数值；若这一轮已经给出结果信息，内部生命周期从 `Running` 转到 `Ready`，`terminal_at` 记下终止时刻。**调用 reader**：原子标志转为已占用；准备阶段如已有信息就打开端点，否则轮询取得信息。**交付结果**：首批已解码保存于准备结构，后面的批次由后台消费者送入通道，调用方收到流后继续取。**收尾**：消费者见 `None` 后 `mark_result_completed` 把生命周期改成 `Completed` 并停掉截止任务；若中途取消，消费者收到的是取消错误而不是空成功流，取消通知会先唤醒正在等待的描述与准备步骤。

这条线里没有哪一步是后台悄悄重提。续票推进只发生在 `prepare_result` 或 `run_result_stream` 遇到“当前端点读完、但续票还在”的时候：先通过 `poll_continuation` 拿到新一份 `PollInfo`，再决定打开哪个端点。同一份续票在 `poll_gate` 内只发一次请求，两个读者同时到达时，后到者看到描述符已经更新，直接复用新状态。端点编号、请求编号也都在打开时另生成，不与环境里的作业编号混用。

还有两个容易忽略的写点。一是准备阶段拿到空的首批时不能就断言没有结果，代码会改从端点流的模式取模式，让空结果也保持列结构；如果查询已经结束、没有端点却带了模式，也能造出一个不读数据的空读取器。二是收尾时机也要看住：`mark_ready` 只在当前还是 `Running` 时才落笔，`Completed` 则要求此刻既没有保存的失败、也不在取消中，否则返回取消错误而不会悄悄覆盖终态。注册表这边也同步变化：句柄被取用会刷新 `last_accessed`；登记过期按两条规则判断，已终止的自终止时刻起满 300 秒即可回收，未终止的只有在注册表是最后一个持有者时满 24 小时才回收。于是拿同一个查询编号再描述，可能得到“未知或已过期”的输入错误，而不是一份旧快照。

## 关键取舍

- 结果以 Arrow 批次直接交付，不把每批包进独立的作业事件记录。代价是取结果流时仍要会轮询端点。
- reader 只允许一次，返回的是单消费者流；不能用两个 reader 从同一句柄各自读取半截结果。描述可以重复，代价是它不承担数据投递。
- 直接式取消靠关闭流表达，延迟式要跟踪明确的取消交换；默认丢弃延迟句柄仍允许任务运行，帮助解耦调用者的生命周期。
- 元数据解码和模式变更都会拒绝，优先避免类型在调用者眼中悄悄变化，而不以容错丢掉字段。

## 边界与常见误解

- **“能写 SQL”不等于所有客户端入口都会走 SQL。** 普通表的查询描述与其他执行请求有独立路由；本页范围是 `SqlClient`、两个远端查询句柄和对应的 `Query` 包装。[远程 SQL 模块](<D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/sql.rs>) 里还包含函数、视图、密钥等内容，它们不是只有查询一条调用路径。源码里 `StreamingQuery` 的注释说明它处理初始 `DoGet` 或 `DoExchange` 流，随后延迟查询使用结果端点；带不带参数都不保证服务端一定延迟。
- **“拿到批次”不保证查询已完成，“描述里进度为一”也不承诺数据已被消费。** 前者是服务端回报的完成进度；直接流的 `describe` 在没有服务端状态时自己给出一，并且只在流收尾后才把 `Finished` 交给调用方。`Query::reader` 的注释明确建议直接开读取器，不要先等 `Finished`。
- **“写一次 `execute` 就等于在服务端取消”不成立。** 取消请求在 `cancel_inner` 里按对方回复区别处理：对方确认则本地落到 `Cancelled`，对方仍在处理则保持 `Cancelling`，对方拒绝则恢复到原来的 `Running` 或 `Ready`。`CancelStatus::Unspecified` 的歧义结果不推进本地终态，`NotFound` 也被单独当作一条出口；取消接口不能用“调过了”当成“已经取消”。
- **“有作业编号就能用它操作查询句柄”不对。** `Query::id` 是提交时分配的连接内编号，注册表只认它；`job_id` 是服务端在响应头或描述符里报出来的持久作业编号，`Query::cancel` 的注释写明对持久作业可能返回不支持，要用 `Connection::cancel_job` 并带上这个编号。两者都随响应元数据流转，却不能互相替换。
- **“错误分类由客户端解析响应消息得出”不对。** Flight 通道的错误保留 gRPC 状态与结构化元数据，`sql_status_error` 把它们收进专门的 `Error::Sql` 变体；HTTP 通道另有自己的状态码与结构化资源错误，两者的排障字段不同。
- **不要从 Lance 内核推断 SQL 执行。** 服务端如何处理 SQL、计划代价与持久作业恢复，不在本仓这份 SQL 模块里；本页只讲客户端怎样选路、轮询、打开端点与收尾。`SqlClientInner::connection` 里拿到的只有通道与服务客户端，读结果的解码器是 Arrow 提供的 `FlightRecordBatchStream`，也没有任何本地查询计划参与。

## 源码落点

- [远端 SQL 通道](<D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/sql.rs>)：`SqlClient::execute_with_submission`、`SqlClientInner::open_result_endpoint`、`RemoteQuery::prepare_result`、`run_result_stream`。
- [两种提交策略](<D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/sql/stream.rs>)：`StreamingQuery::open`、`prepare`、`StreamingQueryHandle::reader`，以及 `QueryResponse`。
- [句柄公开契约](<D:/opensource-repos/vector/lancedb/rust/lancedb/src/sql.rs>)：`Query`、`QueryOptions`、`QueryStatus` 与 `QueryDescription`。

## 参考

- [Arrow Flight SQL 的查询命令与执行响应](<https://arrow.apache.org/docs/format/FlightSql.html>)。本页只解释客户端源码中已经出现的命令、决策信封与端点，不把外部文档的其他行为当作实现保证。
- [Apache Arrow Flight](<https://arrow.apache.org/docs/format/Flight.html>)：`FlightInfo`、`Ticket` 与流帧承载关系。

## 与主核 / AI 的关系

SQL 是面向远端计算的一种入口，Arrow 让批次保持模式而无需回退到逐行的 Python 对象。与本地向量检索、嵌入生成之间若要组合，仍要查对应入口的协议；本页没有承诺把任意 SQL 都翻译成扫表，也没有把向量索引功能归入 Flight SQL 客户端。理解这个薄层的关键是分清查询句柄、服务端结果和表示数据的批次，三者不会因为同叫“结果”就自动同步。
