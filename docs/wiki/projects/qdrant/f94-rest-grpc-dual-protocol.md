---
project: qdrant
feature: rest-grpc-dual-protocol
title: REST 与 gRPC 双协议：不同的传输外壳，共用一条查询执行路径
page_type: feature
schema_version: 2
refs:
  - path: src/actix/mod.rs
    symbols: [validation_error_handler]
  - path: src/actix/api/search_api.rs
    symbols: [search_points, batch_search_points]
  - path: src/common/query.rs
    symbols: [do_core_search_points, do_search_batch_points]
  - path: src/tonic/mod.rs
    symbols: [init]
  - path: src/tonic/api/points_api.rs
    symbols: [PointsService, search_batch]
  - path: src/tonic/api/mod.rs
    symbols: [validate]
  - path: src/tonic/api/query_common.rs
    symbols: [search, core_search_batch]
  - path: lib/api/src/grpc/conversions.rs
    symbols: [SearchPoints, SearchRequestInternal]
  - path: src/tonic/api/indexing_task_api.rs
    symbols: [IndexingTaskService, read_vectors, upload_graph]
  - path: lib/api/src/rest/schema.rs
    symbols: [Mmr]
---

# REST 与 gRPC 双协议：入口不同，执行不能各写一套

## 先讲个场景

浏览器里的运维面板想列出任务状态、把筛选条件写进查询测试表，通常偏好容易抓包理解的 JSON；一个高并发的向量检索服务会把请求塞进已有 gRPC 连接，使用强类型消息与连接复用。两种调用最后都可能是在同一个集合里找相似的记录。如果服务端分别编写两套搜索、过滤、分片归并和结果排序，就会出现 HTTP 已修好边界、gRPC 还在返回旧结果的问题。Qdrant 把自己拆成多种入口，再交给统一的核心层。本页沿着一次搜索和一次远程建图传输看它们的连接，也看参数模型不能任意互换的边界。协议兼容不是每个接口逐字段镜像，而是大多数业务动作有相同执行核心，差异由入口显式表达。

同时，这条直通路线也让初学者容易以为两种网络接口只要业务核共用一个函数，保存、鉴权或流式读写也会自动对齐。实际需要逐个核实用例：字段在某种协议模型里是否还存在、被拒绝时由哪一层给出错误、取回的一批点要不要补齐向量或负载。理解这些边界，才能让客户端选择协议时依据真实的接口契约，而非仅比较名称或传输速度的印象。

## 一句话职责

REST 用 Actix Web 将 HTTP 路由、JSON 或参数体、中间件接入 `Dispatcher`，通常回报 HTTP 状态与 JSON。gRPC 用 Tonic 接 protobuf 的 RPC，将请求变成共享的操作参数，用 `tonic::Status` 表达错误，另按服务配置 gRPC 传输与压缩。两个协议适配层各有路由、验证与响应拼装，却复用 `TableOfContent`、`Collection` 与下方的分段检索与更新逻辑。内部服务 RPC、索引服务流式接口也属于服务端具体接地的方式，并不都是供普通用户选择的第二种 REST 路径。

## 机制是什么

### 同样是搜索，先走两种 Connector 风格

REST 的 `search_points` 声明 HTTP 路径、CollectionPath、JSON 请求、查询串与提取的身份。处理器取出来自 JSON 的 `search_request` 和 `shard_key`，检查 StrictMode，构造 shard 选择，再进入 `do_core_search_points`，拿到的是核心 `ScoredPoint`，最后映射为 REST 输出对象并用 `process_response` 封装。gRPC 的 `Points::search` 例如查询批次，则先用 `validate`，取 auth 与 routing token，取出请求后构造 `CoreSearchRequest`，使用公共循环或 helper 进入相同的查询。在叫 `search` 的两侧，应用语义与进入核心前的结构都可以对上；不同在于连接是否关闭、出错怎么传回调用者、有哪些网关头被读取。

### 双协议不等于两套库

搜索在 Rest handler 里已做本地池选择、电量与计数或请求配置的准备，但真正的检索与结果归并由集合层负责。Tonic 侧也有 `StrictModeCheckedTocProvider`、使用查询参数与读取一致性等准备；两边拿到的点来自同一类 `TableOfContent` 入口。批量时 REST 这边做请求收集并集中调用，gRPC 侧也可以先选择批次再由公共函数调用同一路径。核心不必检查此前来自 HTTP、gRPC 或内部路由的哪一种，因为它收到的是已经定型的请求、身份和约束。这个分离也给新增入口留空间；若连接层的限制写进核心，再增加入口时就会继承错误前提。

### 同名批处理与更少 RPC 是两回事

普通 REST 批量搜索路径是收集数组 `searches`，原始 gRPC 也有 `SearchBatch` 一次发送 `SearchBatchPoints`；它们不是把搜索变成客户端与服务端双向流。旧 `Search`、统一 `Query`、分组查询与矩阵接口有相应公开入口，但每个远端 API 的字段不一定同时可用。例如在 `grpc::conversions` 中，`SearchPoints` 转 `rest::SearchRequestInternal` 的路径显式对 `MultiDense` 返回 `Status::invalid_argument`，而 REST 内部输入中向量类型有自己的多向量承载方式。这是旧 RPC 类型的一个转换边界，不应由此推断统一 Query 的全部多向量功能都没有 gRPC。

### 流式接口要看具体方法签名

在公开的 gRPC 点服务例子中，`SearchBatch` 和 `QueryBatch` 都返回单次响应消息，区别是请求字段与返回结果的组织，而非大数组本身全部属于响应流。作为对照，`IndexingTaskService::upload_graph` 接收 `Request<Streaming<UploadIndexingGraphRequest>>`，逐消息拼装图；`read_vectors` 返回 `Response<Self::ReadVectorsStream>`，其中关联类型指向 `Pin<Box<dyn Stream<Item = Result<IndexingVectorsChunk, Status>> + Send>>`。这些是远程索引的任务接口，它确实以流式发送分块，不代表 `Upsert` 是点流的统一形式。实际评估连接复用、背压和取消时，要区分普通 unary 批量与这些长传输接口。

## 数据结构长什么样

共享执行层常见的搜索对象是 `CoreSearchRequest`：查询 `QueryEnum`（例如 `Nearest` 的命名向量）、可选 `Filter`、`SearchParams`、取数 `limit` 与 `offset`、拿回的负载或向量选择、可选阈值。它位于底层的统一操作结构已被整理成可否执行的类型，而不是仍保留 HTTP 路由字符串或原始映射。点集的片段则常以 `ScoredPoint` 在核心与证出层流转；发 REST 前再作 `api::rest` 的展示模型转换，gRPC 的响应把 `result`、`time`、`usage` 放进 `SearchResponse`。这与入口传来的 `SearchPoints`（带集合名、命名向量、原始分数阈、读取一致性等）不是同一个类型。

入口能读入许多类型，但边界层存的是它的专属请求：REST 的 `SearchRequest` 使用 Actix 路径和查询参数，`Json<SearchRequest>` 是提取器，Actix 的泛用输出可以包含 API 套壳、时间和用量；批量 `SearchRequestBatch` 有列表、查询级别的错误处理选项等语义只对应的当前接口。gRPC 经 Prost 生成的 `SearchPoints` 与 `SearchBatchPoints` 是内存中的结构体，额外的 `SearchBatchPoints` 用 `search_points: Vec<SearchPoints>`；`read_consistency`、`timeout` 是外层取出，不能混作集合内部的同名字段。关于未知 protobuf 字段、默认数值与 JSON 可选字段，其有效性要回到 `Option` 和转换代码。

路径把定位参数放在 HTTP 路由上，操作目标与认证在请求接入时确定。gRPC 服务上的读请求还有 RoutingToken、读取一致性与 shard key 选择等可以单独抽出来。REST 中 `ReadParams` 是 URL 查询侧的读取设置，而不是塞在核搜索对象里的一套网络配置。身份经 `ActixAuth(auth)` 或 `extract_auth(&mut request)` 得到，之后由委托提供受检 ToC，剔掉入口无权访问的内容。路由不该重复写所有业务校验，序列化的持久化模型也不该长出只有 HTTP 才知道的字段。

这个边界也说明返回的点不会作为一条“共享记录对象”直接被两个调用者同时改写。REST 转换通常产生自己的返回模型；gRPC 组装出自己的响应。它们引用的是本次读取所得数据的副本或消耗后的结果，不共享下一次请求的可变工作区。

请求状态的网络包装不是存储。调用一个搜索会带入读操作约束、分片选择与调查 ToC 的权限；内部 `CoreSearchRequest` 可以继续变形成查询计划，它们并不写回数据库记录。入口还有单独的凭据来源和协议输出格式。两名用户走不同协议读取同一集合，仍受同样的访问规则和数据可见性影响；变化主要发生在连接生命周期、请求装载与响应表达，而不是因为换了网络层就新建一份独立的 Collection。

## 怎么实现的

### 启动时就分成两套能力，不靠公共执行核心认识协议

`src/actix/mod.rs` 构建 HTTP server。应用数据里有 dispatcher、遥测收集器、健康检查器、服务配置和其他共享状态，再配置 CORS、路径规范、鉴权、JSON 等中间件及路由。Validator 有 `validate_path_config`、`validate_query_config`、`validate_json_config`，最后一种限制 JSON 体的大小。路由主体由各类 `config_*_api` 装配，`search_api` 的路径按 Collection 名称决定操作地址。`Dispatcher` 作为 `web::Data<Dispatcher>` 传入处理器，由 actix 的工作线程拿到这个共享引用，不读 grpc 的服务方法来猜该怎么做查询。

`src/tonic/mod.rs` 给每个 Tonic 实例装的是另一种服务集合。`PointsServer::new(PointsTelemetryWrapper::new(points_service))` 等登记注册服务，另有反射与健康服务。消息压缩是构建具体 server 时可设置的能力，比如 Points 和 Collections server 接受 gRPC Gzip 编码并有解码限制，Health、快速反射等不同注册也不一定使用相同上限。它还会根据设置附加 TLS；HTTP 监听配备自己的绑定与协议处理。同一进程有共用的配置核心，并不意味着两个端口与 TLS 不设边界。在这个调用图中，双协议的可观察差异从启动装配就开始了。

### 一次典型 REST 搜索要先过网闸，再把它变成核心请求

`Actix` 的提取器按声明顺序取得路径、JSON 和查询参数。解析前，handler 的参数类型与框架就告知校验器预期什么格式；解成 `Json<SearchRequest>` 后，嵌套和范围标注可在到达函数之前作验证。该路由然后将 `SearchRequest` 拆成 `search_request` 和 `shard_key`，用 `check_strict_mode` 查请求是否被服务级约束允许，返回有权查的 ToC 提供者。接着算 `shard_selection`，装配硬件计数与计时器，调 `do_core_search_points`。这是 REST 业务执行请求的唯一明确调用链，回忆响应体可抓住 `process_response` 与 `api::rest::ScoredPoint::from` 两个落点。

批量路径并非逐个走同样走过验证的处理器。`batch_search_points` 先检查批量包装的字段，再把 `SearchRequestBatch` 支解为 `(CoreSearchRequest, ShardSelectorInternal)` 的数组传入 `do_search_batch_points`。输入时代码将原来的向量等请求转成规定的核心请求模型，完成后把各列表的原始分数点再映射，返回批量响应。此路径的净变化是一份批量包装、shard 选择列表与对应的结果列表；不因为每个搜索都有 Collection 名又重新走一遍 HTTP 路由。

### gRPC 的接载同样有项目特定的模型与包装

Tonic 的搜索请求到 `PointsService` 之后，通常先 `validate(request.get_ref())?`，不通过就立刻返回，不会进入 auth 提取和 ToC 工作。放行的请求用 `extract_auth(&mut request)` 和 `extract_routing_token` 读取连接元数据及其他已校验身份；`request.into_inner()` 解开的是 tonic 的包装。Tonic `Request<SearchPoints>` 本身不是共享查询对象，它就是类型检查好的输入载体。`search_batch` 取出的外层字段含 collection、搜索点、读取一致性与 timeout，后一项按秒转成 `Duration`；会话内部各点先提取 shard selector，再作转换并组装请求。

搜索结果回去时的响应变了，可共享算法结果没有第二次计算。`query_common::search` 的 `do_core_search_points` 返回原生 `ScoredPoint` 向量后，放到 gRPC 的 `SearchResponse.result`，填 `time` 和用量。可用的使用方法由 proto 生成服务 trait 固定签名，例如 `SearchBatch` 返回 `Result<Response<SearchBatchResponse>, Status>`。在批量返回中，`SearchBatchResponse` 逐请求成列的得分与它们各自的来源对应，不同于把各搜索位置合成一张总结果表。这里的明确 list 不是隐含说所有搜索并发执行；只有真正交给下层异步调度的事情能够复用异步等待，不能把任意包装当并行证据。

### Validator 同名，但不同协议不是一张状态码表

Actix 的提取器出错进入 `validation_error_handler`，按 `Error::Validate`、`Error::Deserialize`、`JsonPayloadError` 等分类生成错误提示和状态码。代码显示校验失败映射 `HttpResponse::UnprocessableEntity()`，而反序列化及相关体错误一般映射 `BadRequest`，JSON 响应里包着 `ApiStatus::Error(msg)` 等字段。写成 JSON 里有一个错误文本就以为 gRPC 也读取它，是协议混淆；gRPC 根本不会拿一份 HTTP JSON 错误作为自己的调用结果。

Tonic 对已拥有的请求体用 `validate` helper 调用 `request.validate()`，把范围内或嵌套的值错误用验证工具标记文字组织成 `Status::invalid_argument(...)`；这使调用方看到 gRPC 状态代码与 message。对不需要提前拒绝的内部 RPC，源码也有 `validate_and_log`，只记警告。把这一 helper 泛化成整个服务器都只靠校验日志就会过度宣读：公开点搜索路线显式调用可提前返回的版本，而内部任务又可能自己检查分片或图的内容，后再用手写校验返回不同类别的状态。验证模块中有业务约束不全部来自可嵌套的字段范围。

### 转换是第二道带结果的工序，不是可以略过的管道

REST 的搜索处理会把请求解包成业务单独类型，再转核心模型。这种方式使格式错误、值域错误与数据类型不支持不完全一样。gRPC 的 `SearchPoints` 转换的 `type Error = Status` 可以处理这种偏差，它排好内部命名向量并检查嵌套 `Filter`、`SearchParams`、`WithPayloadSelector` 等；嵌套中任意一个无法支持都有失败分支。`MultiDense` 在搜索转换中得到明确的 `invalid_argument`，而标量向量与稀疏 indices 的组装有各自处理。类型转换并非只替换“输入模型为 protobuf”，还要按其域保证后续可按图搜索、过滤和统计。

作为通用的对比，转换模块大量 `TryFrom<…>` 涵盖搜索参数、过滤条件、量化和解码选项。返回 `Result` 并不自动意味着框架会给所有调用方同一状态码；只能确定这里存在值域或形状差异，或者需要把序列化信道里的字段装入核心表达。普通 REST 路径也会用带错误类型的转换与嵌套检核，所以两边可有相同的业务拒绝，只是位置、返回类型与索引用词有区别。解释状态码时以实际入口和给出反例的字段为准，不用“JSON 更严、gRPC 更松”代替查源码。

### 批量入口的读取准备并不表示业务记录一并更新

`do_core_search_points` 把单请求暂时包成 `CoreSearchRequestBatch`，经共用的 `do_core_search_batch_points` 指向 ToC。`do_search_batch_points` 会按 shard selector 将请求分批，再调用 `toc.core_search_batch` 并收集各结果。这解释了接口中批量的来源与顺序约束，与是否立即给每项单独一个状态是不同的承诺。REST 某次查询失败可能让整个批次响应报错，统一 Query 可以有按请求返回错误的错误模式；不宜仅因更多查询合入一个 RPC，就推断语义更可部分成功。某些失败会由外层整体返回，`BatchErrorMode` 的界限得沿实际模型读到每个请求的错误列。

请求路由还用 `routing_token` 和 `read_consistency` 管请求要看到哪些读取结果，选中的 `ShardSelectorInternal` 约束本次针对哪些逻辑片。它们已在入口定型再交给核心，不是给集合增加永久配置。`ShardKeySelector` 转成内部标识、`ReadConsistencyGrpc` 转换等都可能不成功；这些也是应在执行前暴露的协议问题。把请求用的选片信息说成改动集合数据，就会把一次过滤查询误当成集合重分片。

### 共用层之下，适配层仍负责传输边限与资源

gRPC 的 `PointsTelemetryWrapper` 包住点数服务来记录请求，网络中间件还可加鉴权与日志。Tonic 注册时 Gzip 编解码和解码体限额是连接服务的承诺，与 REST 的 JSON 体大小限制处在不同实现中。出现超大消息时不一定先到业务操作；字段在应用层都没错，也可能被传输设置拒绝。若大数组只需要取消多余字段、关掉返回向量，或在应用层分页，那仍是不同的解法。评估双协议带宽时不能假定两者都使用一样压缩和相同消息包络。

查询程序内部还有其他监听的服务，例如内部点服务、Raft 或存储读取。能不能让客户端从公网或应用侧用某一种协议调用，是服务是否注册、绑定何指向、权限以及何种入口暴露的问题；`PointsService` 这类公开点接口之间可以共用共享逻辑，却不应追一条内部 rpc 名字就认定为普通 API 的镜像。内部服务往往用非公开格式、不同对象标识和特殊鉴权。它恰好说明协议分层没有把每个传输都当同样的低谷。

### 流式方法不把批量变成自动馈送，区别用接收和返回类型讲

`upload_graph` 的 `request.into_inner()` 得到可继续读的 Tonic 接收流，循环用 `stream.message()` 取下一个上传块。它先校验一次任务 token，等待时受空闲超时约束，还让 GraphAssembler 检验块内容。拥有持续通道只说明可以在同一调用分多块传，不代表后台有长期业务表“流化”；拼装与收尾要让之前问题变为可检查结果。如果在循环中途发现拒绝，它会结束当前任务，现有接收结束。用响应返回证明它在一次调用里收到很多 fragment，不误当成已持久化了多个 RPC 的集合状态。

`IndexingTaskService::read_vectors` 返回的是响应流，由任务取出首段与后继切片 token。函数先检查认证后取首个区间，再经由容量有限的 `channel(4)` 与阻塞任务发送 `IndexingVectorsChunk`；生产者检查接收是否还存在，结束条件为下一端越界或为空。调用者读完流才会让发送侧有空间继续。它很像把一场大拷贝切小分送，而不是一次大响应多切几条 JSON 返回；这里的背压、接收退出、错误 relay 和普通批量响应不是一个生命周期。这个区分直接决定客户端什么时候能开始消费，以及整批失败是否已经传出了先前数据。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="qdrant-rest-grpc-shared-core" data-kind="arch-layers" data-title="双协议入口：各自解析，汇入同一 CoreSearchRequest"></figure>

从数据流转看，一条检索需求先由客户端变成 HTTP 实体或 protobuf 消息。Actix 提取器把 JSON 解析成应用对象，校验通过后又形成共享的 `CoreSearchRequest`；Tonic 的 `SearchPoints` 可以经转换来得到同种语义。这个改变发生在内存：选用的查询向量与距离标识会传给集合查询，参数、过滤器与分片选择挂在对应的请求上，并非写进点负载。例如查询带着过滤条件和一个长度为若干数的向量进入核心时，过滤器决定哪些点能参与，向量决定怎样比较这些点；它不会替点增加字段。到 ToC 与集合的读操作后，数据顺序是下层返回的候选、用于页面的分片归并、指定片段传出。HTTP 包装是回包呈现，不会再触发第二趟召回。一次低分或越界的短请求、一次刚好通过校验的请求，在数据变化上的区别只是后者继续前进；失败时可能留下请求计时或遥测等观测记录，但没有把不合法约束变成检索结果。

批量拆分为多个请求时，得到的是与原始顺序相呼应的多组结果。如果先被入口整批拒绝，就没有新的业务操作结果，只能见到错误；如果处理成功，组内仍按该查询自己的结果排序。把单条查询改走 gRPC 后，它不会自行变成流式更新，也不会把另一次请求的命中当作自己的候选。这个过程中的持久化变更不属于一次只读查询：并不因为经过 REST 或 HTTP/2 就新增向量或写一个 gRPC 集合。写入口使用相同分流原则，但幂等、等待刷盘和版本条件另依赖具体操作类型。例如某个载体中等待应答完成，调用者是否就看到了最新操作结果、其他副本是否已经应用，仍要沿具体的等待与一致性选择验证，不能从 HTTP 返回码作出全副本结论。

## 关键取舍

把核心请求作为边界，使查询能力只实现一次，新增一个真正的过滤条件或查询算法不用在两边复制；代价是至少维护请求和响应两套模型与转换。这个代价不能靠一个“无所不含”的动态 JSON 解决：prost 类型、枚举和可选值生成服务固定合同，传输协议本身需要它；REST 也由 JSON 模型、提取器、校验与请求路径组织。现有同义点未必自动一起扩展，off-by-one 或某个新类型在各入口允许与拒绝时，可能仍需要改转换代码。

共用错误语义而保留不同错误外壳是另一个取舍。HTTP 客户端天然用状态码、内容类型和正文解决问题；gRPC 调用方用状态码和同样遵守其传输的 trailers、错误文字来决定重试、改请求还是呈现问题。若把 HTTP 错误文本塞入 gRPC 码点并不能让它变成结构化的 gRPC 响应；强行让所有校验只在一个地方报也难覆盖分制与内容转换。代价是服务维护多套入口逻辑，必须通过用例核对两种协议，尤其是新增字段只有一侧接受这类错误。

让索引传输选择流式而对普通搜索保留 unary，反映信息量和用途不同。一次搜索的小结果要整体排序后才容易理解，普通批量 upsert 的一次请求通常仍逐点检查；索引器从磁盘为代表的大批图消息传输，接收和发送两个方向都可持续，单次回包有点不现实。代价是流有生命周期，取消与断连可能部分传到另一端，需要检查结束状态；并不是用流就能自动提供一次原子提交。普通批量也并非无上限快照，除非业务条款专门承诺。

### 请求校验和后续转换：该拒绝时各有明确的出口

<figure class="wiki-viz" data-viz="qdrant-rest-grpc-validation-forks" data-kind="flow-chart" data-title="请求校验与转换：两条边界，两类拒绝"></figure>

## 边界与常见误解

<figure class="wiki-viz" data-viz="qdrant-rest-grpc-capability-matrix" data-kind="matrix-grid" data-title="协议能力对照：搜索、索引流和数据模型分开"></figure>

- 两种协议各有入口，并不是每对端点上都是参数料对等、全部功能镜像。列表说“gRPC 支持 Search”，不等于任意 REST 模型字段都在 gRPC 同名转换中支持。查看具体方法的输入类型、转换和报错约定，尤其新字段或旧 RPC 与统一 Query 并存时。
- Tonic 可写流相关方法不代表普通点查询是流。`upload_graph` 做上传拼装，`read_vectors` 做后继读取；普通批量方法和内部索引流是不同作用。别用报文在展示层有多少字节来猜它是否使用响应流。
- “共享执行 core”并无可支撑的说法让它 = 只有一份管理代码。HTTP 有自己路由/中间件与参数体报错、gRPC 有自己的服务注册、序列化与 compression；ToC 等内部还可能有单独入口。对普通读操作来说共用检索路径，对整个系统来说是多层适配，不宜否认边界。
- 验证失败来自校验器可能是 HTTP 422 或 gRPC InvalidArgument；反序列化等 HTTP 解析级错误可能 400，而具体类型转换会有不同的 gRPC code 和消息。不要把其中一条验证从一句话说成另一协议的原生 HTTP 答语，也别以为校验成功就证明转换后每个子模型都支持。
- 索引器流跟把单次 REST 批量请求的数据拆开读取不是同一种变动。请求离开 TCP 连接并收到 Types 接收退出，可能在一条 stream 中产生若干片段；最终图是否接纳取决于后续检查。真正能否从客户端收到完整结果，要看流是否结束正确，不能说响应流接收到一些片段就证明全部已持久化。
- 此图未将 Raft、共识、内部服务或非公开存储读 API 当成另一个普通用户 REST 入口。它们并非核心之外无关的内容，反而说明服务把不同职责拆成需要分别接入和授权的通道。服务进程内同时存在两套入口，也不意味着每个入口都直达同一条无差别路径；可按注册方法、绑定地址和鉴权确认。

## 源码落点

从 HTTP 的 `src/actix/api/search_api.rs` 的 `search_points`、`batch_search_points` 与 `src/actix/mod.rs` 的 `validation_error_handler` 看解析和答语；从 `src/tonic/api/points_api.rs` 的服务方法到 `src/tonic/api/query_common.rs` 看 gRPC 搜索共用去向，再看 `src/common/query.rs` 的 `do_core_search_points` 和 `do_search_batch_points` 的封装。公开模型转向在 `lib/api/src/grpc/conversions.rs`，例如 `SearchPoints` 目标的 `SearchRequestInternal`；服务注册与传输在 `src/tonic/mod.rs`。流式例子不要漏读 `src/tonic/api/indexing_task_api.rs` 的 `read_vectors`、`upload_graph`，它比 `points_service.proto` 的批量方法更能解释各自的返回形态。

## 参考

- [Qdrant 快速开始](https://qdrant.tech/documentation/quickstart/)：公开的 REST 与 gRPC 客户端接入说明，用于理解 RPC 对应服务与用途。
- [gRPC 官方指南](https://grpc.io/docs/what-is-grpc/introduction/)：unary、流式与 protobuf 定义的通用背景，本页具体服务是否采用这些方法仍按本地源码。
- 本页三个图均为自洽的实现示意图表。协议名称、接口签名与报错类型从列出的本地源码核实；没有实际双端口压测或吞吐排名，不能据图的层数算出连接速度。

## 与主核 / AI 的关系

对模型应用与检索主核，最应借鉴的是稳定核心请求和分离传输适配器。一个 HTTP 入口收 JSON，另一入口接 gRPC 或其他协议，都应该先规范化为一份可执行查询与被允许将对哪些连接发请求；不把解析错误、身份或片选择编码偷偷混作存储数据类型。Model 工具层同样可以只在适配层做输出节选、错误解释与重试策略，真正的搜索跟带过滤召回仍只有一份实现。对不熟悉的函数流，要提前区分只读搜索、流化数据拉取和副作用写入，不能因为 RPC 更紧凑就赋予它更高写入保证。多协议检查应成表单检查涵盖极限字段、返回向量开关、错误模式与选择哪一种查询结构；这样模型拿到的能力描述才不会把服务端的部分等价当成所有情况。
