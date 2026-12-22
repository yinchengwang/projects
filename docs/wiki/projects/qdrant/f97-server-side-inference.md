---
project: qdrant
feature: server-side-inference
title: 服务端推理：文本在转换阶段变成向量，再交给同一套查询与写入路径
page_type: feature
schema_version: 2
refs:
  - path: src/actix/api/query_api.rs
    symbols: [query_points, query_points_batch]
  - path: src/common/inference/service.rs
    symbols: [InferenceService, InferenceData, InferenceResponse, storage_error]
  - path: src/common/inference/infer_processing.rs
    symbols: [BatchAccumInferred, from_objects]
  - path: src/common/inference/batch_processing.rs
    symbols: [BatchAccum, collect_query_request, collect_query]
  - path: src/common/inference/update_requests.rs
    symbols: [convert_point_struct, convert_batch, convert_point_vectors, convert_vectors]
  - path: src/common/inference/query_requests_rest.rs
    symbols: [convert_query_request_from_rest, CollectionQueryRequestWithUsage]
  - path: src/common/inference/inference_input.rs
    symbols: [InferenceInput]
  - path: lib/inference/src/client.rs
    symbols: [InferenceClient]
  - path: lib/inference/src/local_model.rs
    symbols: [is_local_model, LocalModelName]
  - path: lib/api/src/rest/schema.rs
    symbols: [Document, Image, InferenceObject]
  - path: src/common/inference/api_keys.rs
    symbols: [InferenceApiKeys]
---

# 服务端推理：客户端只给文本，向量在服务里算

## 先讲个场景

一个知识库团队不想让每个业务服务都装一遍 embedding SDK：上线时要把两句相同的话写进两个点，结账时又要把一句用户问题换成向量去查。如果推理在客户端做，他们得自己存模型密钥、自己批处理、自己保证查询与写入用的是同一个模型；如果推理在服务端起，客户端只发 `{"text": "…", "model": "…"}`，服务端在把请求转换成内部向量之前把文本算成向量，再走早已存在的写入或查询路径。

这听上去像是“加了个模型调用”，实际牵涉四个问题：文本在什么位置被换成向量、同一请求里重复的文本会不会多次调用模型、推理失败时点会不会落一半、模型地址与密钥从哪来。本节沿着 qdrant 的 `src/common/inference/` 目录回答这四个问题，并纠正一个容易误解的印象：内嵌推理不等于把模型跑在 qdrant 进程里——真正的模型多数在另一个推理服务上，qdrant 进程内只有 BM25 这类本地模型。

## 一句话职责

服务端推理是请求进入存储核心之前的**转换阶段**：把 REST / gRPC 请求中 `Document`、`Image`、`InferenceObject` 这三种延迟计算输入，经 `InferenceService`（远程推理服务或进程内 BM25）算成真正的向量，再替换回原来的 `Vector` 槽并原样带入原本的写入、查询、搜索流程。它不改变任何集合结构，也不让核心知道“向量是算出来的”。

## 机制是什么

### 推理发生在“转换”而不是“存储”

`src/common/inference/update_requests.rs` 的 `convert_point_struct` 把 `Vec<PointStruct>`（API 层输入，向量字段是 `VectorStruct`）转成 `Vec<PointStructPersisted>`（核心层输入，向量字段是 `VectorStructPersisted`）。这个转换是写入路径本来就有的：以前只把数值向量原样搬运，现在多了一步——遇到 `Vector::Document/Image/Object` 就登记去算，算完填入。查询侧同理，`convert_query_request_from_rest` 把 `rest::QueryRequestInternal` 转成 `CollectionQueryRequest`，文本 query 变成 `Dense` 向量。核心（`TableOfContent` 与各 shard）只看见 `VectorPersisted`，并不知道它从哪里来。

### 批量攒在 HashSet 里

`BatchAccum` 是一个 `HashSet<InferenceData>`。`InferenceData` 只有 `Document(Document)`、`Image(Image)`、`Object(InferenceObject)` 三种，派生 `PartialEq + Eq + Hash`，所以文本相同、模型相同、options 相同的两个点会被去重，一条文本只算一次。收集的逻辑在 `collect_query` 里递归：`Nearest` 取 `nearest`，`Recommend` 取正例与负例，`Discover` 取 target 与 context 对，`Context` 取每一对，`RelevanceFeedback` 取 target 与反馈样例，`Prefetch` 递归展开；已经是 `DenseVector`、`SparseVector`、`MultiDenseVector` 或 `Id` 的输入不登记，保持原样。

### 一次调用，一条边界

`BatchAccumInferred::from_objects` 把集合转成 `Vec<InferenceInput>` 调 `service.infer` 一次，拿到 `InferenceResponse { embeddings, usage }`，并用 `zip` 把向量按对象配回去。响应向量个数必须与输入个数一致，否则 `InvalidResponse`。之后每个文本槽按对象查表得到自己的向量并在多个点间 clone 复用。

### 本地 BM25 与远程模型分流

`InferenceClient::infer` 用 `is_local_model` 判断模型名：`qdrant/bm25` 与 `bm25`（大小写不敏感）是本地模型，在 `spawn_blocking` 里进程内算，不访问网络，因此也不需要配置地址；其余模型走 `infer_remote`，把整批 `inputs` 序列化后 POST 到 `address`，在一个 HTTP 请求里处理。本地与远程都有时各自算完，再按输入位置 `merge_position_items` 合并。用量只统计远程部分。

### 服务是启动时定的，不在集合上

`InferenceService` 存在 `static INFERENCE_SERVICE: RwLock<Option<Arc<InferenceService>>>` 里，由 `main` 在启动时根据 `settings.inference` 调 `InferenceService::init_global` 设置一次；地址、超时、token 都在 `InferenceConfig`。集合配置里没有“推理服务”这一项——集合只记录向量维度、距离等自己的属性，与推理方是谁无关。客户端可在请求头携带推理提供方的 key（`InferenceApiKeys`），随请求传给远程，不写进集合。

### 失败在转换阶段就返回

`storage_error(err, request_timeout)` 把 `InferenceError` 映射为 `StorageError`：超时为 `timeout`，`Rejected(400)` 为 `bad_request`，`429` 为 `rate_limit_exceeded`（带 `retry_after`），`401/403` 与 `5xx` 为 `service_error`，`InvalidInput` 为 `bad_input`。因为转换发生在调用核心之前，任何推理失败都会在核心被调用前冒泡，不存在“点写了一半、向量还没算”的状态。

### 没配推理时哪些请求仍可用

没有推理需求时（请求里全是数值向量），`batch_accum` 为空，`convert_point_struct` 不会调用 `service.infer`，也就不会要求 `InferenceService` 存在。只有含 `Document/Image/Object` 的请求才会走到 `get_global()` 并可能报 “InferenceService is not initialized”。所以纯向量用法完全不受影响。

### 写入侧的三种入口各有自己的转换

`convert_point_struct`（upsert 点）、`convert_batch`（批量）、`convert_point_vectors`（只更新某点的向量，如 `update_vectors`）、`convert_vectors`（向量列表）分别处理 `PointStruct`、`Batch`、`PointVectors`、`Vec<Vector>`；它们共享 `BatchAccum` 与 `BatchAccumInferred`，但在“顶层直接是 Document”这类情况上行为不同：`convert_batch` 与 `convert_point_vectors` 明确拒绝顶层 `BatchVectorStruct::Document`，要求放进命名向量里；点级转换是 `VectorStruct::Document → Single`。

## 数据结构长什么样

`InferenceData` 是推理输入的统一表达：`Document(Document)`、`Image(Image)`、`Object(InferenceObject)`。`Document { text, model, options }` 里 `model` 长度至少为 1；`Image { image, model, options }` 接受 base64 或 URL 形式（`JsonValue`）；`InferenceObject { object, model, options }` 承载自定义对象。三者都派生 `Hash`，所以能放进 `HashSet` 去重——注意这意味着相同的文本换了模型或 options 就是不同对象，会分别推理。

`InferenceInput`（由 `impl From<InferenceData>` 构造）把内容变成 `data`（文本是字符串，其他是 JSON）、`data_type`（`Text / Image / Object`）、`model`、`options`。`BatchAccum { objects: HashSet<InferenceData> }` 是攒批容器。`BatchAccumInferred { objects: HashMap<InferenceData, VectorPersisted> }` 是结果表，`get_vector(&data)` 供回填。`InferenceResponse { embeddings: Vec<VectorPersisted>, usage: Option<InferenceUsage> }` 是推理方返回值，`InferenceUsage` 内含 `models: HashMap<String, ModelUsage>`（`tokens`）。输入侧还有 `InferenceParams { api_keys: InferenceApiKeys, timeout: Option<Duration> }`。

`InferenceConfig` 决定远程推理的连接：`address: Option<String>`（推理服务 URL）、`timeout: Option<u64>`（秒）、`token: Option<String>`。它由 qdrant 启动时传入的设置决定，构造出的 `InferenceService` 再展开成 `InferenceClient`，后者内部保存 reqwest 的 HTTP 客户端与默认超时。`InferenceApiKeys` 则是每个请求携带的密钥包：`keys` 是调用方给外部提供方的 key，`token` 是给推理服务自身的令牌；两者都与集合无关。

`InferenceRequest`（请求体一侧）与 `InferenceResponse` 是对称的：前者含 `inputs: Vec<InferenceInput>` 与 `inference: Option<InferenceType>`，后者含 `embeddings` 与 `usage`。`InferenceDataType` 有三种：`Text`、`Image`、`Object`。`InferenceError` 的变体也值得记住：`NotConfigured`、`InvalidInput(String)`、`Transport { stage, timeout, message }`、`Rejected { status, body, error, retry_after }`、`InvalidResponse(String)`、`Internal(String)`。

向量这一侧，`VectorPersisted` 是核心落盘与查询真正使用的类型：`Dense(Vector)`、`Sparse(SparseVector)`、`MultiDense(MultiDenseVector)`；`Document`、`Image`、`Object` 只存在于 API 转换前的 `Vector` 与 `VectorInput` 里。这组结构决定了整条边界是“把 API 的多种向量表达收敛成核心的三种持久化向量”。

把这些结构按生命周期排一遍会更清楚：`InferenceParams` 与 `InferenceApiKeys` 只在一次请求的处理函数里存活，随请求头解析、随请求结束丢弃；`BatchAccum` 与 `BatchAccumInferred` 也只在一次转换调用内存在，前者是去重后的输入集合，后者是算好的结果表；`InferenceInput`、`InferenceRequest`、`InferenceResponse` 是跨进程边界上的一次性报文；只有 `VectorPersisted` 会变成 `PointStructPersisted` 留在核心，而 `CollectionQueryRequest` 里的向量则只在这次查询期间有效。没有哪一种结构被写进集合配置，也没有哪一种被持久化成缓存——这解释了为什么重启后不需要“预热推理”，也解释了为什么跨请求的重复文本一定会重新计算。所有与推理有关的字段都带着所属对象走：`model` 与 `options` 在 `Document` 里，`timeout` 在 `InferenceParams` 里，`address` 在 `InferenceConfig` 里，展开时各归各位，没有一张全局的“推理任务表”。

另一个值得留意的结构细节是 `InferenceData` 的相等性：它用派生实现逐个比较字段，`Document` 比较 `text`、`model`、`options`，`Image` 比较 `image`、`model`、`options`，所以去重是精确相等而不是某种近似；`options` 的类型是 `Option<DocumentOptions>` 或 `Options`，对 `JsonValue` 的比较是结构式的，键的顺序不影响相等。向量类型枚举 `VectorPersisted` 是 `Dense`、`Sparse`、`MultiDense` 三者之一：稠密向量是一个 `Vec<f32>`，稀疏向量是下标与数值成对，多稠密是一组矩阵式的向量；推理服务返回的 `embeddings` 正是这种类型，所以本地与远程结果可以混在同一张 `HashMap` 里，再按输入的位置合并。

## 怎么实现的

### 查询路径的完整调用顺序

`query_points` 处理器在 `src/actix/api/query_api.rs` 里先取 `query` 与 `shard_key`，用 `InferenceParams::new(api_keys, params.timeout())` 组装上下文，再调 `convert_query_request_from_rest(query_request, &inference_params)`。转换函数先 `collect_query_request` 收集所有文本，`BatchAccumInferred::from_objects(...InferenceType::Search...)` 算向量，再把每个文本节点换成 `Dense`。之后才 `check_strict_mode`，再 `query_batch`，最后把 `usage` 并用 `process_response_with_inference_usage` 写进响应。

### 为什么用 HashSet 而不是 Vec

去重是目的：一句固定的查询文本常在同一次请求的多个 `prefetch` 或批量点里反复出现，HashSet 让它们只算一次。代价是无序——`InferenceClient` 只保证“一条输入对应一个，相同输入得到相同输出”，回填不靠位置，而是用对象查表，所以乱序没有影响。反过来说，若模型有随机性，同一文本在一次请求内也只会得到一个副本，所有使用该文本的点共享这个向量。

### 响应校验与错误翻译

`infer_remote` 在非 200 时尝试把响应体解析成 `ErrorBody { error }`，转成 `Rejected { status, body, error, retry_after }`；成功时检查 `response.embeddings.len() == input_count`，不等就报 `InvalidResponse`。`storage_error` 再翻译成 `StorageError`：其中 `TransportError { timeout: true }` 直接变成 `StorageError::timeout(request_timeout, "inference request")`，`400` 走 `bad_request`，`429` 保留 `retry_after` 供上层做退避，其余客户端错误归 `bad_request`，服务端错误与鉴权失败归 `service_error`。

### 转换函数与缓存无关

`convert_vector_with_inferred` 只是按类型查表；如果同一请求内某个文本没有被收集到（例如只出现在某条分支里被漏收集），就报 `Missing inferred vector for document`。推理结果不落地、不进缓存，每次请求都重新算。这意味着它在一次请求内省了重复调用，但跨请求不省。

### 密钥的两条来源

`InferenceApiKeys` 从 HTTP 请求头 `from_http_request` 或 gRPC 元数据 `from_grpc_request` 解析（`token` 与带前缀的 external keys），也可以由 gRPC 显式 `extract_inference_auth` 取出。另有服务级 `InferenceConfig.token` 作为默认。`convert_to_reqwest_headers` 把外部 key 转成 HTTP 头。

### 服务端不做 embedding 数目的校验之外的事

它不检查向量维度是否与集合的 `size` 匹配——那是集合查询或写入自己的校验（维度不符会报 bad input 或维度检查失败）。推理服务返回了向量，qdrant 就把它当作该文本的向量。

### 与 embedding 模型名有关的约定

模型名只是字符串，qdrant 不认识任何远程模型的具体参数；`options` 原样透传给提供方。唯一的特例是本地模型名 `qdrant/bm25` / `bm25` 被 `is_local_model` 识别，其余一律视为远程。

### 与写入流程的对接

`src/common/update.rs` 在 upsert / batch / update vectors 路径上分别调用 `convert_batch`、`convert_point_struct`、`convert_point_vectors`；`src/tonic/api/update_common.rs` 的 `convert_point_struct` 用于 gRPC upsert。三处都先做转换，转换成功后才把 `PointStructPersisted` 交给集合。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="qdrant-inference-query-sequence" data-kind="sequence-diagram" data-title="文本经 Inference 现算向量再入查询的往返时序"></figure>

图 1 把一次文本查询的往返画出来：客户端发出的 `QueryRequestInternal` 里 `query` 是一个 `VectorInput::Document`，处理器 `query_points` 先把它交给 `convert_query_request_from_rest`；转换里 `BatchAccum` 收集文本，`BatchAccumInferred::from_objects` 把文本列表一次性交给 `InferenceService::infer`，后者按模型名分流到本地 BM25 或远程推理服务，返回 `embeddings` 与 `usage`。`embeddings` 被 `zip` 回对象，文本节点换成 `Dense`，其余字段原样，随后才进 `check_strict_mode` 与 `query_batch`。到这一步，集合看到的请求和客户端直接传向量毫无区别；响应里多出的 `usage` 是这条透明链路上唯一的可观察痕迹。

写入方向上，数据的变化分三步叠加。第一步，客户端提交的 `PointStruct` 里某个向量槽是 `Vector::Document { text, model, options }`，点本身只有 id、待算的文本与负载；这一步数据还是“未成形”的，进不了核心。第二步，`convert_point_struct` 把这些文本登记进 `BatchAccum`，去重后一次性算出向量，再按对象查表把每个文本槽替换成 `VectorPersisted::Dense` 或 `Sparse` 或 `MultiDense`；原本就是数值的槽保持不变。第三步，转换后的 `PointStructPersisted` 才进入 `Dispatcher` 与 `TableOfContent` 的 upsert，之后写 WAL、分片、索引，与客户端直接传向量的写入完全同一路径。若第二步失败，第三步从未开始，不会有半个点进入存储。

批量写入时同样的三步在 `convert_batch` 里重演，但规则更严：`BatchVectorStruct::Document` 作为顶层直接报错，要求文本放进命名向量。修改已有点的向量走 `convert_point_vectors`；它只对命名向量里的文本收集，顶层 `Document` 同样被拒绝。查询侧的 `usage` 与写入侧一样会被合并进响应，标识这次请求消耗了多少远程推理 tokens；本地 BM25 不产生用量。由于转换是无状态的，同一个请求重试会重新触发推理，调用方要自己承担重复计费。还有一点在于错误的发生位置：查询或写入核心自己的校验（例如向量维度不符合集合配置）发生在推理之后，因此一个既含文本又维度错误的请求会先把文本算成向量，再在后面的校验中被拒绝——推理的代价已经付出，但数据没有落库。

## 关键取舍

<figure class="wiki-viz" data-viz="qdrant-inference-batch-collection-state" data-kind="collection-state" data-title="一次请求内的推理批次集合状态"></figure>

把推理放在 API 转换层而不是某个集合的存储层，使“文本算向量”对写入、查询、推荐都通用，核心不必知道 `Document` 是什么类型。代价是每种写入或查询形态都要各写一份收集与回填逻辑，缺一处就会出现“核心收到的仍是文本”或“部分点没向量”的错误；而顶层 `BatchVectorStruct::Document` 在批量路径被拒绝，也说明收集与顶层类型并不总是一一对应。

用 HashSet 攒批去重是一次请求内最省调用的做法，把 N 条重复文本压成一条；代价是保留一份请求级状态的额外开销，以及无序性要求回填必须按对象查表而不是按位置。

推理失败时返回错误而不是降级为“只写数值向量”，让调用方明确知道请求未生效；代价是推理服务的可用性直接影响含文本的请求，而推理超时（默认 10 分钟）会占用一个请求生命周期。

## 边界与常见误解

<figure class="wiki-viz" data-viz="qdrant-inference-failure-flow" data-kind="flow-chart" data-title="推理不可用或超时时的失败分叉"></figure>

- “内嵌 Inference 把模型跑在 qdrant 进程里”不准确：只有 BM25 等本地模型在进程内算，其余模型经 HTTP 交给外部推理服务；所需的是 `InferenceService` 全局实例（启动时 `InferenceConfig`），不是整个模型权重随 qdrant 发布。
- 推理服务配置在启动时由 `InferenceService::init_global` 一次性设定，集合上没有“推理”字段。清单中“配置在 Collection 外统一管理”应理解为服务级全局配置，而不是每个集合可各指定一个推理地址。
- 推理失败不会落半截点：转换在核心之前完成，失败直接返回 `StorageError`；但这只保证“未写入”，不保证“之前发过的推理调用没有产生计费”。
- 去重只在一次请求内部生效，跨请求不缓存；重复文本只有在同一次 `BatchAccum` 里才只算一次。模型或 options 不同则不视为同一对象。
- 把推理服务不可用当成“只写入其余字段”的降级是错的：只要请求里含延迟计算的文本输入，转换阶段失败就让整个请求返回错误，负载与点都不会进入核心。
- `VectorStruct::Document` 作为顶层批量向量会被 `convert_batch` 明确拒绝，必须放进命名向量；而 `convert_point_struct` 的顶层 `Document` 是允许的。不要把两者规则混淆。
- 没有配置推理服务时，纯数值向量请求不受影响：只有含 `Document/Image/Object` 的请求才会触发 `get_global()` 并可能报未初始化。

## 源码落点

推理服务封装在 `src/common/inference/service.rs`（`InferenceService`、`InferenceData`、`storage_error`）；攒批与回填在 `batch_processing.rs`（`BatchAccum`、`collect_query`、`collect_query_request`）与 `infer_processing.rs`（`BatchAccumInferred`）；写入侧转换在 `update_requests.rs`（`convert_point_struct`、`convert_batch`、`convert_point_vectors`、`convert_vectors`）；查询侧在 `query_requests_rest.rs`（`convert_query_request_from_rest`）并由 `src/actix/api/query_api.rs` 的 `query_points` 调用；客户端与实际分流在 `lib/inference/src/client.rs` 的 `InferenceClient` 与 `local_model.rs` 的 `is_local_model`；请求头里的密钥解析在 `api_keys.rs`。

## 参考

- [Qdrant 推断（Inference）文档](https://qdrant.tech/documentation/concepts/inference/)：公开的 `Document` / `Image` / `Object` 用法与模型名约定。
- [Qdrant 嵌入式推理服务说明](https://qdrant.tech/documentation/cloud/inference/)：独立的推理服务部署方式，对应本页所述远程 provider。
- [Qdrant 混合检索](https://qdrant.tech/documentation/concepts/hybrid-queries/)：稀疏文本查询与本地 BM25 的使用场景。

## 与主核 / AI 的关系

对检索主核而言，“把模型调用放在请求转换层、让核心只处理数值向量”是一条清晰的分工：模型变了、SDK 换了，影响的只是转换那一段，不污染存储契约。对 AI 应用来说，这条链路的有用推论是：模型名只是字符串，不代表 qdrant 内置了对应模型；服务端只认本地 BM25，其余要自己配外部推理服务；去重只发生在单次请求内，因此上游批量询问时把重复文本放进同一批才能省调用；含文本的请求会继承推理服务的延迟与超时，不要让它们与纯数值热点查询共享同一条同步等待路径。
