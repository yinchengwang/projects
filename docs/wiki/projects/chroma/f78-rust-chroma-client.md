---
project: chroma
feature: rust-chroma-client
title: Rust chroma 客户端：异步 Collection 与 HttpClient 直连服务端，内置 BM25 与 Ollama 嵌入
page_type: feature
schema_version: 2
refs:
  - path: rust/chroma/src/collection.rs
    symbols: [ChromaCollection, new, from_collection_model, to_collection_model, set_embedding_function, EmbeddingFunction, IntoOptionalEmbeddings, modify, count, count_with_options, get, query, search, search_with_options, add, update, upsert, delete, fork, fork_count, resolve_embeddings, resolve_update_embeddings, embed_documents, embed_query, embed_with, send, send_with_query]
  - path: rust/chroma/src/lib.rs
    symbols: [ChromaCollection, ChromaHttpClient, ChromaHttpClientOptions, ChromaAttachedFunction, ConditionalCollectionTransaction]
  - path: rust/chroma/src/embed/mod.rs
    symbols: [EmbeddingFunction, embed_strs, embed_query_strs, Tokenizer, TokenHasher]
  - path: rust/chroma/src/embed/bm25.rs
    symbols: [BM25SparseEmbeddingFunction, encode, embed_strs, default_murmur3_abs]
  - path: rust/chroma/src/embed/bm25_tokenizer.rs
    symbols: [Bm25Tokenizer]
  - path: rust/chroma/src/embed/ollama.rs
    symbols: [OllamaEmbeddingFunction, EmbedRequest, EmbedResponse]
  - path: rust/chroma/src/embed/chroma_cloud.rs
    symbols: [ChromaCloudQwenEmbeddingFunction]
  - path: rust/chroma/src/client/chroma_http_client.rs
    symbols: [ChromaHttpClient, get_collection]
  - path: rust/chroma/src/client/options.rs
    symbols: [ChromaHttpClientOptions, ChromaAuthMethod, ChromaRetryOptions]
  - path: rust/chroma/Cargo.toml
    symbols: [chroma]
---

# Rust chroma 客户端：异步 Collection 与 HttpClient 直连服务端，内置 BM25 与 Ollama 嵌入

## 先讲个场景

一支用 Rust 写检索服务的团队不想为了调 Chroma 再维护一层 Python 进程：他们在 `Cargo.toml` 里加一个 path 依赖 `chroma`，构造 `ChromaHttpClient`，拿 `ChromaCollection`，然后 `add(ids, embeddings, documents, uris, metadatas).await?` 直接写入、`query(query_embeddings, Some(5), None, None, None).await?` 直接查回。这个 crate `rust/chroma` 与 Python 的 `chromadb` 是**两套独立代码**，不经过 Python 绑定，也不调用 PyO3；它用 `reqwest` 自己发 HTTP 到 Chroma 的 v2 API。它的 `ChromaCollection` 方法全是 `async fn`，错误统一为 `ChromaHttpClientError`；它自带一组 `EmbeddingFunction` 实现——BM25 稀疏编码、Ollama 远程嵌入、Chroma Cloud 的 Qwen 与 SPLADE——以及一条「写时缺向量就用文档自动嵌入」的本地约定。团队于是决定不让服务端承担编码：先构造 `OllamaEmbeddingFunction`，再 `handle.set_embedding_function(Some(ef))` 把嵌入函数挂到句柄上，随后写库时 `embeddings` 一栏传 `None`，由客户端从 `documents` 算出向量再发送。本页要讲清的就是这三件事的边界与配合：`ChromaHttpClient` 如何解析租户与数据库、`ChromaCollection` 的三个字段在每次操作里哪些被读、哪些被改写，以及 `embed` 模块里两个 trait 与三个实现各能承担哪一段工作。还需要预先纠正两处与任务清单字面不同的地方：这个 crate 里没有名为 `Collection` 的公开类型，公开的集合句柄叫 `ChromaCollection`，`Collection` 只是它内部持有的 `chroma_types::Collection` 模型；`ChromaHttpClient` 是对远程服务端的 HTTP 客户端，**不是**进程内直连内核。「Rust 程序不需要绕 Python 层」的真正含义是无需依赖 Python 绑定、直接用 Rust 调 HTTP 接口。

## 一句话职责

`chroma` crate 为 Rust 程序提供一整条客户端侧能力：`ChromaHttpClient` 负责连接、鉴权、重试与租户/数据库解析，`ChromaCollection` 是绑定到某个 `(tenant, database, collection_id)` 的轻量句柄，把每个操作变成一次 HTTP 请求并返回强类型响应；`embed` 模块下的 `EmbeddingFunction` trait 与三个实现让客户端在需要时就地生成向量。

## 机制是什么

### 它是什么，不是什么

`rust/chroma` 的 `Cargo.toml` 描述为「Client for Chroma, the AI-native cloud database」，依赖 `reqwest`（开启 `json`、`http2`、`query` 等特性）、`serde`/`serde_json`、`tokio`、`backon`、`failsafe`、`murmur3`、`rust-stemmers`。这些依赖共同说明它是「HTTP 客户端 + 本地文本编码」，而不是嵌入式数据库：没有存储引擎、没有 WAL、没有本地索引，所有读写都经由 `send_with_query` 发到 `<endpoint>/api/v2/tenants/{tenant}/databases/{database}/collections/{collection_id}/...`。Python 侧 `chromadb/api/rust.py` 的 `RustBindingsAPI` 与它没有代码上的继承或调用关系；那是 Python 调 PyO3 扩展，这个是 Rust 调 HTTP，两条路在服务端汇合。

### `ChromaHttpClient` 里有什么

`ChromaHttpClient` 的字段是 `base_url`、`clients: Vec<Backend>`、`retry_policy: ExponentialBuilder`、`tenant_id` 与 `database_name`（各包一层 `Arc<Mutex<Option<String>>>`）、`resolve_tenant_or_database_lock`、`auth_method`。`Vec<Backend>` 对应 `ChromaHttpClientOptions.endpoints: Vec<reqwest::Url>`，即同一客户端可持有多个端点；`auth_method` 是 `ChromaAuthMethod` 枚举（含 `cloud_api_key` 构造函数）；`ChromaRetryOptions { max_retries, min_delay, max_delay, jitter }` 转成 `ExponentialBuilder` 作为重试策略。`Clone` 实现会克隆 `base_url`、`clients` 与 `retry_policy`、`auth_method`，但租户与数据库两个 `Arc<Mutex<...>>` 是**重新包一层**的：克隆体与原对象各自持有独立的名称状态，而 `resolve_tenant_or_database_lock` 也是新的互斥锁。`ChromaHttpClientOptions` 还提供 `from_env`、`from_cloud_env`、`cloud`、`cloud_admin` 等构造入口。

### `ChromaCollection` 的三字段与克隆语义

```rust
#[derive(Clone)]
pub struct ChromaCollection {
    pub(crate) client: ChromaHttpClient,
    pub(crate) collection: Arc<Collection>,
    pub(crate) embedding_function: Option<Arc<ErasedEmbeddingFunction>>,
}
type ErasedEmbeddingFunction =
    dyn EmbeddingFunction<Embedding = Vec<f32>, Error = BoxedEmbeddingError>;
```

`collection` 用 `Arc` 包住只读模型，`clone()` 时共享同一份 `(id, name, schema, metadata, version)`；`client` 克隆走上面说的独立名称状态。`embedding_function` 是「擦除类型」后的 trait 对象：`set_embedding_function<E>` 把任意 `E: EmbeddingFunction<Embedding = Vec<f32>>` 用 `ErrorErasedEmbeddingFunction` 包装并 `Arc::new`，错误转成 `BoxedEmbeddingError`。这样集合句柄既不泛型也不持有具体模型类型，但仍保留「可替换嵌入函数」的能力。`new` 会尝试用 `default_embedding_function` 从集合的 schema 里推导嵌入函数：只有 `schema.keys[EMBEDDING_KEY].float_list.vector_index.config.embedding_function`（或 `schema.defaults.float_list...`）配置为 `Known` 且名字等于 `ChromaCloudQwenEmbeddingFunction::name()` 时才自动挂上云端 Qwen 函数，其余情况返回 `None`；`from_collection_model` 就是复用 `new`，不发起网络请求就此绑定一个已经拿到的模型。

### `EmbeddingFunction` trait 与实现

trait 定义在 `rust/chroma/src/embed/mod.rs`：`#[async_trait::async_trait] pub trait EmbeddingFunction: Send + Sync + 'static`，关联类型 `Embedding: Debug` 与 `Error: Error + Display`，两个方法 `embed_strs(&self, batches: &[&str])` 与带默认实现的 `embed_query_strs`（默认回落到 `embed_strs`）。同一模块还定义 `Tokenizer { tokenize(&self, text: &str) -> Vec<String> }` 与 `TokenHasher { hash(&self, token: &str) -> u32 }`。实现有三类：`BM25SparseEmbeddingFunction<T, H>`（泛型于分词器与哈希器，`embedding = SparseVector`，只实现 `embed_strs`，默认构造 `default_murmur3_abs()` 配 `Bm25Tokenizer` 与 `Murmur3AbsHasher`）；`OllamaEmbeddingFunction`（`Embedding = Vec<f32>`，`reqwest::Client` 调远端，`new` 时会 `heartbeat()` 调 `embed_strs(&["heartbeat"])` 预检，所以构造是异步的）；`ChromaCloudQwenEmbeddingFunction`（位于 `chroma_cloud.rs`，有 builder，按 API key 构造）。注意：三个实现都不是 `ChromaCollection` 内部泛型，而是通过 `set_embedding_function` 或 `default_embedding_function` 以 `Arc<dyn ...>` 形式挂到句柄上。

## 数据结构长什么样

**句柄层。** `ChromaCollection` 三字段已在上面给出。与之配套的还有两个只通过 `.pyi` 式文档呈现的辅助类型：`BoxedEmbeddingError(Box<dyn Error + Send + Sync>)` 与 `ErrorErasedEmbeddingFunction<E> { inner: E }`，两者都是 `pub(crate)`，`Display`/`Error::source` 透传到内层错误。公有 trait `IntoOptionalEmbeddings` 只有一个方法 `into_optional_embeddings(self) -> Option<Vec<Vec<f32>>>`，只为 `Vec<Vec<f32>>`（返回 `Some`）与 `Option<Vec<Vec<f32>>>`（原样返回）两个类型实现——它让 `add` 与 `upsert` 能用同一个 `embeddings` 参数同时接受「显式给向量」与「传 `None` 让嵌入函数算」两种写法，实现单方法多态的惯用招数。

**请求/响应层。** `add`、`update`、`upsert` 都先构造 `chroma_types` 里对应的 `AddCollectionRecordsRequest` / `UpdateCollectionRecordsRequest` / `UpsertCollectionRecordsRequest`，通过 `try_new(tenant, database, collection_id, ids, embeddings, documents, uris, metadatas)` 得到请求，再 `into_payload()`（`add`/`update`/`upsert` 直接调，`get`/`query`/`delete`/`search` 用 `into_payload()?`）。`get` 与 `query` 接收 `ids: Option<Vec<String>>`、`where: Option<Where>`、`include: Option<IncludeList>`；`query` 的 `query_embeddings: Vec<Vec<f32>>`、`n_results: Option<u32>`；`add` 的 `documents`、`uris`、`metadatas` 都是「`Option<Vec<Option<...>>>`」——外层 `Option` 表示整列可缺省，内层 `Option` 表示单条记录可缺省。`delete` 只有 `ids`、`where`、`limit`，**没有** `where_document`。返回类型：`AddCollectionRecordsResponse`、`GetResponse`、`QueryResponse`、`SearchResponse`、`DeleteCollectionRecordsResponse`，全部来自 `chroma_types` crate。`fork` 返回一个新的 `ChromaCollection`，`fork_count` 返回 `usize`（内部 `ForkCountResponse { count }` 通过 `serde::Deserialize` 解出）。`count` 返回 `u32`，`count_with_options(read_level: ReadLevel) -> Result<u32, ...>`。

**嵌入层。** `BM25SparseEmbeddingFunction<T, H>` 有公开字段 `include_tokens: bool`、`tokenizer: T`、`hasher: H`、`k: f32`、`b: f32`、`avg_len: f32`；产出是 `chroma_types::SparseVector`，由 `SparseVector::from_pairs` 或 `from_triples` 构造。`OllamaEmbeddingFunction` 只有三个私有字段 `client: reqwest::Client`、`host: String`、`model: String`，其请求体 `EmbedRequest { model, input }` 与响应 `EmbedResponse { model, embeddings, total_duration, load_duration, prompt_eval_count }` 都是 `Serialize`/`Deserialize` 的普通结构。`ChromaCloudQwenTaskInstructions { documents: String, query: String }` 是给云端函数的任务指令文本，与 `ChromaCloudQwenEmbeddingModel`、`ChromaCloudSpladeEmbeddingModel` 两个枚举一起用。需要再强调尺寸：`ChromaCollection` 只有三个字段：一个 `client: ChromaHttpClient`、一个 `collection: Arc<Collection>`、一个 `embedding_function: Option<Arc<ErasedEmbeddingFunction>>`。`ChromaHttpClient` 的七个字段里，`clients` 是 `Backend` 向量（承载多个端点），`retry_policy` 是 `ExponentialBuilder`（固定重试参数），`auth_method` 是枚举；租户与数据库这两个 `Option<String>` 是唯一在运行期可变的状态，它们由 `set_tenant_id`/`set_database_name` 写入、由 `get_tenant_id`/`get_database_name` 读取，并在 `get_collection` 拼 URL 前先被解析成字符串。`ChromaHttpClientOptions` 的公开字段则是 `endpoint`、`endpoints`、`auth_method`、`retry_options`、`tenant_id`、`database_name`，其中 `endpoint` 与 `endpoints` 同时存在说明「单端点快捷方式」与「多端点列表」两种构造路径。

再看 `chroma_types` 层的请求对象：它们由 `try_new(...)` 一次性校验并装配，之后 `into_payload()` 变成可序列化的载荷。`GetRequest::try_new` 的八个入参依次是 `tenant`、`database`、`collection_id`、`ids`、`where`、`limit`、`offset`、`include`；`QueryRequest::try_new` 的八个入参是 `tenant`、`database`、`collection_id`、`ids`、`where`、`query_embeddings`、`n_results`、`include`；`AddCollectionRecordsRequest::try_new` 同样八个入参，但第三项之后的顺序是 `ids`、`embeddings`、`documents`、`uris`、`metadatas`。三者的共同前缀（租户、数据库、集合 ID）都由 `self.collection` 克隆而来，因此在一次操作里句柄的模型字段只是被读取复制，不会被改写。`SearchRequest::try_new` 多了一个 `read_level`，`DeleteCollectionRecordsRequest::try_new` 只有六个入参。真正在线上传输的是 `into_payload()` 的产物：`get`、`query`、`delete`、`search` 的调用点写的是 `into_payload()?`（可失败），`add`、`update`、`upsert` 写的是 `into_payload()`（无需 `?`）。`include` 在 `get`/`query` 缺省时分别落到 `IncludeList::default_get()` 与 `IncludeList::default_query()`；它们都是「要哪些返回列」的列表，与 `ReadLevel`（读哪些数据源：是否含 WAL）是两回事，前者决定返回字段的投影，后者决定数据来源的可见范围。

**嵌入层的字段再多一处。** `ErrorErasedEmbeddingFunction<E>` 把用户函数包一层后实现 `EmbeddingFunction`，`embed_strs` 与 `embed_query_strs` 各自 `map_err(|err| BoxedEmbeddingError(Box::new(err)))`；`erase_embedding_function` 把这个包装放进 `Arc` 并向上转型为 trait 对象。`BM25SparseEmbeddingFunction` 的 `encode` 用的是 `chunk_by`（稳定切片上相邻相等的分组），所以前面那句 `sort_unstable()` 是保证「同一 hashCode 的 token 必然相邻」的关键一步；没排序时 `chunk_by` 会把相同哈希分成多块，产生重复的稀疏索引。`include_tokens` 为真时用 `from_triples` 保留原 token 字符串作 label，为假时只用 `from_pairs` 得到纯 `(id, score)`。这几个字段与步骤连起来，就是「分词去重靠哈希排序分组，权重靠词频与文档长度」的完整链路。

## 怎么实现的

### 入口与工厂

`lib.rs` 重新导出 `ChromaHttpClient`、`ChromaHttpClientOptions`、`ChromaCollection`、`IntoOptionalEmbeddings`、`ChromaAttachedFunction`、`ConditionalCollectionTransaction`，并声明 `#![deny(missing_docs)]`——这就是为什么这个 crate 里几乎每个公有项都带 `///` 文档。用户一般先 `ChromaHttpClient::new(options)`（或 `from_env`/`cloud`），再 `client.get_collection(name).await?`。`get_collection` 先 `get_tenant_id().await?` 与 `get_database_name().await?`（名称可能尚未解析，会触发解析请求），然后 `send_read_only::<(), _, chroma_types::Collection>(...)` 发 GET `/api/v2/tenants/{tenant}/databases/{database}/collections/{name}`，得到模型后返回 `ChromaCollection::new(self.clone(), collection)`——构造新句柄时会再尝试推导嵌入函数。`get_or_create_collection`、`create_collection`、`get_collection_by_id` 走同一模式。

### 读路径：count / get / query / search

`count` 委托 `count_with_options(ReadLevel::IndexAndWal)`；后者构造局部结构 `CountQueryParams { read_level }`，调 `send_with_query::<(), CountQueryParams, u32>(true, "count", "count", Method::GET, None, Some(CountQueryParams{...}))`——`true` 是 `read_only`，`GET` 加查询参数。<br>`get` 先 `GetRequest::try_new(self.collection.tenant.clone(), self.collection.database.clone(), self.collection.collection_id, ids, r#where, limit, offset.unwrap_or_default(), include.unwrap_or_else(IncludeList::default_get))?`，再 `into_payload()?`，然后 `send(true, "get", "get", Method::POST, Some(request)).await`。这里两个默认值是明确的：`offset` 缺省为 0，`include` 缺省为 `IncludeList::default_get()`。<br>`query` 形态相同，但 `QueryRequest::try_new` 把 `n_results.unwrap_or(10)` 与 `include.unwrap_or_else(IncludeList::default_query)` 写死在调用处，所以 `Some(0)` 与否由调用方决定。<br>`search` 委托 `search_with_options(searches, ReadLevel::IndexAndWal)`：构造 `SearchRequest::try_new(tenant, database, collection_id, searches, read_level)?` → `into_payload()` → `send(true, "search", "search", Method::POST, Some(request))`。`searches: Vec<SearchPayload>` 允许一次请求跑多种排序表达式（例如把稠密 KNN 与稀疏 KNN 用权重相加的混合排序），文档里把 `SearchPayload` 的 `rank`、`where`、`limit`、`select` 组合方式给了多个示例。<br>`get_indexing_status` 最简：`send::<(), IndexStatusResponse>(true, "indexing_status", "indexing_status", Method::GET, None)`，返回 `IndexStatusResponse`（含 `op_indexing_progress`、`num_indexed_ops`、`total_ops` 字段）。`ReadLevel` 有三个值：`IndexAndWal`（缺省，保证已提交写入可见）、`IndexOnly`（只读已压实索引，更快但可能看不到最近写入）、`IndexAndBoundedWal`（索引加服务端配置上限的 WAL 条目）。

### 写路径：add / update / upsert / delete / modify

`add` 的签名 `add(&self, ids: Vec<String>, embeddings: impl IntoOptionalEmbeddings, documents: Option<Vec<Option<String>>>, uris: Option<Vec<Option<String>>>, metadatas: Option<Vec<Option<Metadata>>>)`；第一步 `self.resolve_embeddings(embeddings.into_optional_embeddings(), &documents).await?`，随后 `AddCollectionRecordsRequest::try_new(...)?` → `into_payload()` → `send(false, "add", "add", Method::POST, Some(request))`。<br>`upsert` 结构相同，调用 `resolve_embeddings` 与 `UpsertCollectionRecordsRequest`，元数据列类型是 `Option<Vec<Option<UpdateMetadata>>>`。<br>`update` 的 `embeddings` 与别处不同：类型是 `Option<Vec<Option<Vec<f32>>>>`（按记录可选），并且它调的是 `resolve_update_embeddings(embeddings, &documents)` 而不是 `resolve_embeddings`。<br>`delete` 直接 `DeleteCollectionRecordsRequest::try_new(tenant, database, collection_id, ids, r#where, limit)?` → `into_payload()?` → `send(false, "delete", "delete", Method::POST, Some(request))`。<br>`modify` 是唯一带 `&mut self` 的方法：先 `send::<_, serde_json::Value>(false, "modify", "", Method::PUT, Some(serde_json::json!({"new_name": new_name.as_ref().map(|s| s.as_ref()), "new_metadata": new_metadata})))`，服务端返回空 map，随后把 `(*self.collection).clone()` 拷一份、按传入值改写 `name` 与 `metadata`，最后 `self.collection = Arc::new(updated_collection)` ——用「写时复制 + 整体替换 `Arc`」使其他持有旧 `Arc` 的克隆不受影响。<br>`fork` 与 `fork_count` 分别发 `ForkCollectionPayload { new_name }` 与 `Method::GET`，`fork` 返回重建的 `ChromaCollection { client: self.client.clone(), collection: Arc::new(collection), embedding_function: self.embedding_function.clone() }`，即新 fork 共享原句柄的嵌入函数。

### 写前嵌入的两条约定：`resolve_embeddings` 与 `resolve_update_embeddings`

`resolve_embeddings(embeddings, documents)`（`pub(crate)`）逻辑三层：若 `embeddings` 是 `Some`，原样返回、不碰文档；否则要求 `documents` 为 `Some`，否则返回 `ChromaHttpClientError::MissingDocumentsForEmbedding`；再把 `documents` 里每个元素用 `as_deref()` 取出并用 `ok_or(MissingDocumentsForEmbedding)` 收集——也就是说**这条路径下每条记录都必须有文档文本**，哪怕有 `None` 都整体失败；最后 `self.embed_documents(&input).await`。<br>`resolve_update_embeddings` 针对部分更新更宽松：若 `embeddings.is_some()`、或 `documents.is_none()`、或 `self.embedding_function.is_none()` 三者任一成立，就原样返回传入的 `embeddings`（即不自动算）；否则用 `filter_map(|d| d.as_deref())` 只收集非空文档，若全空返回 `Ok(None)`；再把这批文本交给 `embed_documents` 得到迭代器，用 `documents.iter().map(...)` 按原位置把向量与原文档的 `Some`/`None` 对齐还原成 `Vec<Option<Vec<f32>>>`，数量不足时返回 `EmbeddingFunctionError("Embedding function returned fewer embeddings than documents")`。两条函数的差异能从源码里直接读出来：`upsert`/`add` 要求全量文档，`update` 允许部分缺失且只在有嵌入函数时自动补。

### `embed_with` 的守卫

`embed_documents(input)` 与 `embed_query(input)` 都落到 `embed_with(input, query: bool)`：先 `self.embedding_function.as_ref().ok_or(ChromaHttpClientError::MissingEmbeddingFunction)?`；再按 `query` 选择 `embed_query_strs` 或 `embed_strs` 并 `map_err` 成 `EmbeddingFunctionError(err.to_string())`；最后核对 `embeddings.len() != input.len()` 否则返回带两个数字的 `EmbeddingFunctionError`。注意 `embed_query_strs` 只有默认实现（回落到 `embed_strs`），所以 BM25 与 Ollama 的查询与文档走同一编码，除非实现覆盖它。

### `send_with_query` 与 URL 拼装

所有操作最终进 `send_with_query`：`let operation_name = format!("collection_{operation}");` 然后拼路径 `format!("/api/v2/tenants/{}/databases/{}/collections/{}/{}", tenant, database, collection_id, path)` 并 `path.trim_end_matches("/")`；`read_only` 为真走 `self.client.send_read_only(&operation_name, method, path, body, query_params)`，否则 走 `self.client.send(...)`。`send` 只是 `send_with_query::<Body, (), Response>(read_only, operation, path, method, body, None::<()>)` 的薄封装。所以 `operation` 这一名字的用途是给客户端生成 `collection_<op>` 这样的操作标签（用于指标/重试判定），`path` 是附加在集合 URL 后面的相对段——`modify` 给空串、`attach_function` 给 `"functions/attach"`。

### `count_with_options` 的查询参数与 `ReadLevel`

`ReadLevel` 通过 `serde::Serialize` 进入 `CountQueryParams` 的 `read_level` 字段，以 query string 发送。这三种读级别在 `count_with_options`、`search_with_options` 的文档里含义一致，`search` 透明委托到 `IndexAndWal`。缺省 `IndexAndWal` 强调「所有已提交写入可见」，`IndexOnly` 则明确以可能漏掉未压实记录为代价换取吞吐——这是显式交给调用方选择的取舍，而不是由客户端偷偷决定。

### BM25 在 Rust 侧是纯本地计算

`BM25SparseEmbeddingFunction::encode(&self, text) -> Result<SparseVector, BM25SparseEmbeddingError>`：先 `tokens = self.tokenizer.tokenize(text)`，`doc_len = tokens.len() as f32`；每个 token 经 `self.hasher.hash(&token)` 得 `u32` 编号，`token_ids.sort_unstable()`；随后 `chunk_by` 把相同哈希值聚成一组，`tf = chunk.len() as f32`，得分用公式 `tf * (k + 1.0) / (tf + k * (1.0 - b + b * doc_len / avg_len))`；`include_tokens` 为真时保留 `(token, id, score)` 三元组交给 `SparseVector::from_triples`，否则交给 `from_pairs`。`BM25SparseEmbeddingError` 是空枚举（无变体），所以本实现实际不会以该错误失败。`Bm25Tokenizer` 持有 `stemmer: Stemmer`（来自 `rust-stemmers`）、`stopwords: HashSet<&'static str>`、`token_max_length: usize`，并有 `impl Tokenizer for Bm25Tokenizer`；`Murmur3AbsHasher` 实现 `TokenHasher`。注意这里的公式**没有** IDF 因子——它是只依赖词频与文档长度的饱和打分，用作稀疏向量权重；`k` 与 `b` 是它的两个饱和参数。

### Ollama 的构造即探活

`OllamaEmbeddingFunction::new(host, model)` 建 `reqwest::Client::new()`、保存 `host` 与 `model`，然后 `this.heartbeat().await?`——而 `heartbeat` 就是 `self.embed_strs(&["heartbeat"]).await?`。即构造一个 Ollama 嵌入函数会真实发一次包含字符串 `"heartbeat"` 的嵌入请求，主机不可达则 `new` 失败。`embed_strs` 的实现是 `EmbedRequest{model, input}.make_request(self).send().await?.error_for_status()?.json::<EmbedResponse>().await?`，返回 `resp.embeddings`。`Ollama` 模块受 Cargo feature `ollama` 门控，而默认 features 是 `["rustls", "ollama"]`，所以默认开启；`native-tls` 与 `rustls` 决定 reqwest 的 TLS 后端。

### 附加函数与 fork 的请求构造

`attach_function(function_id, name, output_collection, params)` 用 `serde_json::json!` 构造 `{"name", "function_id", "output_collection", "params"}`（`params` 缺省 `{}`），`POST "functions/attach"`，返回 `(AttachFunctionResponse, bool)`（第二项来自 `response.created`）；`detach_function(name, delete_output_collection)` 拼路径 `format!("attached_functions/{}/detach", name)`，体为 `{"delete_output": delete_output_collection}`，`POST`，返回 `response.success`。`get_attached_function(name)` 直接委托 `self.client.get_attached_function(self.collection.collection_id, name).await`，得到 `ChromaAttachedFunction` 句柄；它另有一套 client 级方法用于多输入附加函数的 `add_input`。`fork` 与 `fork_count` 之外还有 `conditional()` 返回 `ConditionalCollectionTransaction`（在独立模块里实现，读立即执行并捕获 OCC read token，写缓冲到 `commit`）。

### `from_env` 与配置

`ChromaHttpClientOptions::from_env()` 与 `from_cloud_env()` 从环境变量读端点与鉴权设置；`ChromaAuthMethod` 枚举区分不同认证方式（含 `cloud_api_key(key)` 构造请求头值）。`ChromaHttpClient::with_scope(...)` 可改变租户/数据库作用域；`set_database_name`、`set_tenant_id` 写的是那两个 `Arc<Mutex<Option<String>>>` 槽位，`get_database_name`、`get_tenant_id` 是异步的——名称未解析时它们可能发起网络请求来解析默认值。

### 文档里的「自动嵌入」与实现的分界

`add`、`upsert` 的文档说「若 `embeddings` 为 `None`，集合的嵌入函数从 `documents` 计算嵌入」；`set_embedding_function` 的文档说「设置后 `add`/`update`/`upsert` 可从提供的文档计算稠密嵌入」。这些都要以「已通过 `set_embedding_function` 挂上函数」或「new 推导出了云端 Qwen 函数」为前提；否则 `resolve_embeddings` 会走到 `embed_documents` → `embed_with` → `MissingEmbeddingFunction` 错误。另外 `embed_documents`/`embed_query` 是 `pub`，可以在不写库的情况下主动用集合绑定的函数编码文本；`default_embedding_function` 是私有的，且只认 `ChromaCloudQwenEmbeddingFunction` 一个名字，不会因为 BM25 或 Ollama 在 crate 里存在就自动启用它们。

### 异步与错误模型

所有网络与嵌入方法都是 `async fn`（`self.send(...).await`、`embedding_function.embed_strs(...).await`、`client.get_tenant_id().await?`），因此调用方需要 tokio 等异步运行时，而不能在同步代码里直接 `block_on` 以外的线程里随意调用。错误统一为 `ChromaHttpClientError`：解析层错误有 `From<WhereError>`，嵌入层有 `MissingEmbeddingFunction`、`MissingDocumentsForEmbedding`、`EmbeddingFunctionError(String)`；请求层由 `reqwest`/`failsafe` 与 `BackendFailurePredicate`（`impl FailurePredicate<ChromaHttpClientError>`）驱动重试。`ChromaLib` 不重写服务端校验——参数不合法时 `try_new` 返回错误，维度不符等由服务端拒绝后经 HTTP 状态映射回错误。

## 一次操作里数据怎么变

以「客户端有嵌入函数时 `add` 不带向量、只带文档」为轨迹：`let handle = client.get_collection("notes").await?;` 此时 `ChromaCollection` 里 `collection: Arc<Collection>` 是服务端返回的模型，`embedding_function` 若推导成功是 `Some(Arc<Qwen>)` 否则 `None`（若用户先 `set_embedding_function` 则是该函数的擦除体）。随后 `handle.add(ids, None, Some(documents), None, None).await?`：

1. **解析**：`None`（`Option<Vec<Vec<f32>>>`）经 `IntoOptionalEmbeddings` 仍是 `None`，进 `resolve_embeddings(None, &documents)`。`documents` 为 `Some`，逐条 `as_deref()` 取出 `&str` 收集成 `Vec<&str>`；只要有一条 `None` 即 `MissingDocumentsForEmbedding`。
2. **本地嵌入**：`embed_documents(&input)` → `embed_with(input, false)` → `self.embedding_function.as_ref().ok_or(MissingEmbeddingFunction)?` → `embed_strs(input).await`；在 `ErrorErasedEmbeddingFunction` 里透传到具体实现（`ChromaCloudQwenEmbeddingFunction` 发请求或 `Ollama` 发请求；若是 `BM25SparseEmbeddingFunction`，`Embedding=SparseVector` 不是 `Vec<f32>`，`set_embedding_function` 的约束决定了它不能直接挂上去做 `add` 的稠密补全——它只是实现了 `EmbeddingFunction`，其泛型参数 `Embedding` 与这里要求的 `Vec<f32>` 不同）。返回 `Vec<Vec<f32>>`，`embed_with` 核对长度等于输入条数。
3. **构造请求**：`AddCollectionRecordsRequest::try_new(tenant, database, collection_id, ids, embeddings, documents, uris, metadatas)?` → `into_payload()`。
4. **发送**：`send(false, "add", "add", Method::POST, Some(request)).await` → `send_with_query` 生成 `operation_name = "collection_add"` 与 `/api/v2/tenants/{t}/databases/{d}/collections/{id}/add`，因 `read_only=false` 走 `client.send(...)` → 返回 `AddCollectionRecordsResponse`。句柄的 `collection` 字段**没有**被修改。
5. **对照查询**：`handle.query(vec![vec![...]], Some(5), None, None, None).await?` → `QueryRequest::try_new`（`n_results=5`，`include` 取 `default_query`）→ `send(true, "query", "query", Method::POST, Some(request))` → 返回 `QueryResponse`。查询向量必须由调用方给出，除非先 `handle.embed_query(&["文本"]).await?`；`query` 自身不接受文本。返回值是强类型结构，`results.ids`、`results.distances` 等字段直接用。
6. **对照改名**：`handle.modify(Some("notes2"), Some(metadata)).await?` → 发 `PUT /api/v2/.../notes2`，得到空 map；随后克隆模型为 `updated_collection`，覆写 `name` 与 `metadata` 后 `self.collection = Arc::new(updated_collection)`。由于 `modify` 取 `&mut self`，调用方必须声明 `let mut handle`。

再对照另一条不涉及嵌入的路径 `count`：`handle.count().await?` 调 `count_with_options(ReadLevel::IndexAndWal)`，构造局部 `CountQueryParams { read_level }`，调 `send_with_query::<(), CountQueryParams, u32>(true, "count", "count", Method::GET, None, Some(...))`；`send_with_query` 拼出 `operation_name = "collection_count"` 与 `/api/v2/tenants/{t}/databases/{d}/collections/{id}/count`，查询参数序列化为 query string，因为 `read_only=true` 走 `client.send_read_only`，响应直接反序列化为 `u32` 返回。全程没有构造任何请求体、没有触碰 `embedding_function`、没有改写 `collection`；它只读 `self.collection.tenant`、`database`、`collection_id` 三个字段。另对照 `set_embedding_function(Some(OllamaEmbeddingFunction::new(host, model).await?))`：这一步只改句柄的 `embedding_function` 字段——原来的 `Option<Arc<...>>` 被 `Some(erase_embedding_function(new_fn))` 替换，`client` 与 `collection` 两个字段保持原值；传入 `None` 则把该字段清空，后续再走 `embeddings=None` 时会报 `MissingEmbeddingFunction`。换言之，六个步骤下来句柄状态只有 `modify` 会换 `collection` 的 `Arc`、`set_embedding_function` 会换 `embedding_function`，其余操作对句柄只读。这六步里值得注意的「数据不动」处共三处：`add` 不更新句柄的 `collection` 模型（所以调用后 `handle.version()` 仍是旧值，服务端的新版本要重新 `get_collection` 才能看到）；`query` 只读句柄并返回独立响应；`count` 连请求体都不构造。而 `modify` 不同：它先把服务端修改成功作为前提，随后才克隆模型、改 `name`/`metadata` 并整体替换 `Arc`，所以这是一个「先远端后本地」的两段提交，服务端失败时本地模型保持原样。例如初始 `name()` 是 `"notes"`、`version()` 是服务端给的 `v`；`modify(Some("notes2"), Some(metadata))` 成功后 `name()` 变成 `"notes2"`、`metadata()` 变成 `Some(metadata)`、`version()` 仍是 `v`（因为这里没有改写 `version` 字段），而此前 `clone()` 出去的句柄指向旧的 `Arc`，其 `name()` 仍是 `"notes"`。这段对比可以直接作为测试断言：`modify` 只替换两字段，不替服务端预演版本号。

## 关键取舍

**以 `Arc` 共享模型、以克隆隔离名称状态。** `collection: Arc<Collection>` 让句柄克隆廉价且只读模型共享；`ChromaHttpClient` 的 `Clone` 却复制名称槽位，读者若以为克隆后的句柄共享当前数据库作用域可能会困惑——实际上 `get_collection` 的路径在 `ChromaCollection::send_with_query` 里读的是 `self.collection.tenant`/`database`，它们已在模型里定型，因此名称槽位的独立性主要影响 client 级方法。

**用一个 `embeddings: impl IntoOptionalEmbeddings` 兼任两种输入。** 好处是 `add`/`upsert` 只有一个方法、文档明确写「`None` 表示让嵌入函数算」；代价是「算」的结果只局限在 `Vec<Vec<f32>>`（稠密），BM25 那样的 `SparseVector` 实现虽在同 crate 却不能直接用来填空缺向量。

**`add`/`upsert` 必填文档、`update` 允许部分缺失。** 前者收集时对 `None` 严格报错，后者用 `filter_map` 只编非空文本并按位还原；这反映了语义差异：新增或整条覆盖要求完整，部分更新可以只改一部分字段。

**`ReadLevel` 的两面性。** 缺省 `IndexAndWal` 求正确性（读全），`IndexOnly` 求吞吐但可能漏未压实写入，`IndexAndBoundedWal` 取中间态；`count_with_options`/`search_with_options` 把选择权交回调用方，是比隐式默认更透明的设计。

**BM25 无 IDF、Ollama 构造即探活。** Rust 的 BM25 只算词频饱和与长度归一，没有语料统计项；它的质量是「像 BM25 的稀疏权重」。Ollama 的 `new` 会因探测失败而报错，意味着构造阶段就有网络 I/O，不能放进纯同步初始化路径。

## 边界与常见误解

**误解一：这个 crate 里叫 `Collection` 的公开类型就是集合句柄。** 公开句柄是 `ChromaCollection`；`chroma_types::Collection` 是它所包装的模型（含 `collection_id`、`name`、`tenant`、`database`、`version`、`schema`、`metadata`）。`ChromaHttpClient` 的同名方法 `get_collection` 返回 `ChromaCollection`。

**误解二：它和 Python 绑定一样直调进程内内核。** 不。它依赖 `reqwest` 发 HTTP 到 `/api/v2/...`，没有嵌入式存储。「不绕 Python 层」指 Rust 程序不依赖 Python 扩展，不等于不经过网络。

**误解三：`EmbeddingFunction` 挂上后任何实现都能给 `add` 补向量。** `set_embedding_function` 约束 `EmbeddingFunction<Embedding = Vec<f32>>`，只有稠密实现能挂；BM25 的 `Embedding` 是 `SparseVector`。

**误解四：`update` 和 `add` 自动嵌入的规则一样。** `update` 在 `documents` 缺失或没有嵌入函数时原样返回传入的 `embeddings`；`add`/`upsert` 在 `embeddings=None` 时强制要求每条记录都有文档，否则报 `MissingDocumentsForEmbedding`。

**误解五：构造 Ollama 嵌入函数是廉价操作。** `new` 会 `heartbeat` 即真实编码 `["heartbeat"]`，可能失败。

**误解六：`delete` 支持 `where_document`。** Rust 的 `delete` 签名只有 `ids`、`where`、`limit`。

**误解七：Rust 里的 BM25 与 Python 侧 `fastembed` 的 BM25 公式一致。** Python 侧委托外部 `Qdrant/bm25` 模型；Rust 侧是自己写的 `encode`，只含 `k`、`b`、`avg_len` 的饱和项，没有 IDF 系数。

**误解八：`search` 与 `query` 是同一件事。** `query` 只接收 `query_embeddings`（`Vec<Vec<f32>>`）做近邻查询；`search` 接收 `Vec<SearchPayload>`，每个载荷自带 `rank`、`where`、`limit`、`select`，客户端整组送服务端执行。文件名与清单里把两者并列，读者应把它们当作查询层的两个入口，而不是一个调另一个。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/chroma/src/collection.rs` | `ChromaCollection` / `new` / `from_collection_model` | 句柄三字段、嵌入函数擦除、模型绑定 |
| `rust/chroma/src/collection.rs` | `get` / `query` / `search` / `search_with_options` / `count` / `count_with_options` | 读路径与 `ReadLevel` |
| `rust/chroma/src/collection.rs` | `add` / `update` / `upsert` / `delete` / `modify` / `fork` / `fork_count` | 写路径、局部更新与克隆式重命名 |
| `rust/chroma/src/collection.rs` | `resolve_embeddings` / `resolve_update_embeddings` / `embed_with` | 写前嵌入的两套规则与守卫 |
| `rust/chroma/src/collection.rs` | `send` / `send_with_query` | URL 拼装与只读/读写分支 |
| `rust/chroma/src/embed/mod.rs` | `EmbeddingFunction` / `Tokenizer` / `TokenHasher` | trait 与默认 `embed_query_strs` |
| `rust/chroma/src/embed/bm25.rs` | `BM25SparseEmbeddingFunction` / `encode` | 本地词频饱和打分与 `SparseVector` 产出 |
| `rust/chroma/src/embed/ollama.rs` | `OllamaEmbeddingFunction` / `EmbedRequest` / `EmbedResponse` | 远端嵌入与构造探活 |
| `rust/chroma/src/embed/chroma_cloud.rs` | `ChromaCloudQwenEmbeddingFunction` | 云端稠密嵌入与任务指令 |
| `rust/chroma/src/client/chroma_http_client.rs` | `ChromaHttpClient` / `get_collection` | 连接、克隆语义与句柄创建 |
| `rust/chroma/src/client/options.rs` | `ChromaHttpClientOptions` / `ChromaAuthMethod` / `ChromaRetryOptions` | 端点、鉴权、重试 |

图一（集合方法的状态变化）：<figure class="wiki-viz" data-viz="chroma-rustclient-steps" data-kind="step-machine" data-title="Rust ChromaCollection：add 与 query 每推进一步改了哪个字段"></figure>

图二（请求各阶段重叠）：<figure class="wiki-viz" data-viz="chroma-rustclient-timeline" data-kind="timeline-gantt" data-title="一次 add 的嵌入与 HTTP 往返各阶段的时间线"></figure>

图三（条件分支判定矩阵）：<figure class="wiki-viz" data-viz="chroma-rustclient-matrix" data-kind="matrix-grid" data-title="写前嵌入解析与 modify 的条件组合落在哪个分支"></figure>

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)：`rust/chroma/` crate。
- [reqwest 文档](https://docs.rs/reqwest/)：异步 HTTP 客户端，`send`/`json`/`error_for_status`。
- [rust-stemmers](https://docs.rs/rust-stemmers/)：`Stemmer` 词干还原，BM25 分词器依赖。
- [Chroma 文档](https://docs.trychroma.com/)：v2 API 的租户/数据库/集合路径与 `ReadLevel`。
- [Ollama API](https://github.com/ollama/ollama/blob/main/docs/api.md)：`/api/embed` 请求与响应字段。

## 与主核 / AI 的关系

对主核（`engine/db/`）的启发是「客户端句柄的共享与隔离要分开建模」：只读的集合模型用 `Arc` 共享廉价克隆，可变作用域（当前库名）按值复制并对每个调用方独立；`modify` 用「克隆模型 → 改字段 → 换 `Arc`」使其他持有者不受影响。对 AI 工程而言，这页展示了两条实用规则：客户端应保留 `embed_strs`/`embed_query_strs` 的分离钩子，以便需要时换成非对称编码；稀疏编码（BM25 无 IDF 的本地近似）与稠密编码应通过各自的数据类型与约束区分，而非强行塞进同一个 `embeddings` 参数。
