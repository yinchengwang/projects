---
project: chroma
feature: quota-metering
title: Quota 与 Metering：准入闸门与事后账本
page_type: feature
schema_version: 2
refs:
  - path: rust/frontend/src/quota/mod.rs
    symbols: [Action, UsageType, QuotaPayload, QuotaEnforcer, QuotaOverrides, QuotaExceededError, QuotaEnforcerError, DEFAULT_QUOTAS]
  - path: rust/frontend/src/server.rs
    symbols: [quota_enforcer, scorecard_request, enforce_conditional_write_quota]
  - path: rust/metering/src/core.rs
    symbols: [ReadAction, WriteAction, CollectionReadContext, CollectionWriteContext, ExternalCollectionReadContext, MeterEvent, StartRequest, FinishRequest]
  - path: rust/metering/src/lib.rs
    symbols: [MeteredFutureExt, with_current, create, close, MeterEvent]
  - path: rust/metering-macros/src/lib.rs
    symbols: [initialize_metering, ACTIVE_METERING_CONTEXT_CONTAINER, with_current, close, SubmitExt]
  - path: rust/frontend/src/impls/service_based_frontend.rs
    symbols: [add_log_size_bytes, into_events]
---

# Quota 与 Metering：准入闸门与事后账本

## 先讲个场景

一个租户忽然开始用脚本批量灌数据：每次 `add` 带 5000 条记录、每条向量 4096 维、文档 5000 字节。前端如果是"先接住请求、开始写日志、事后统计一下超没超"，那么等统计发现超限时，worker 已经为这批请求分配过内存、解析过 embedding、占住了执行槽位——配额成了马后炮。

Chroma 把这件事拆成两套互补的机制。`Quota` 是**事前闸门**：handler 在鉴权之后、创建任何计量上下文之前调 `QuotaEnforcer::enforce`，超限直接返回错误，请求根本进不到 `frontend.add`/`frontend.get` 那条执行路径。`Metering` 是**事后账本**：请求被接住后，handler 创建一个 `CollectionReadContext` 或 `CollectionWriteContext`，把它塞进线程本地的当前上下文，用 `MeteredFutureExt::meter` 包住执行 future，执行过程中各能力点往原子计数器里写数，结束时 `close` + `submit` 把一份结构化事件发给 receiver。

于是有三个问题值得拆开看。第一，quota 到底"检查什么"——是数请求的字节、条数，还是别的。第二，`enforce` 返回的 `Option<QuotaOverrides>` 为什么不是简单的 `Result<(), Error>`，它怎么改变后续执行。第三，metering 的"上下文"为什么要用线程本地存储加 future 包装，而不是直接把账本对象一层层传下去。这一页就沿 `QuotaPayload` → `QuotaEnforcer` → `QuotaOverrides` → `CollectionWriteContext` → `MeterEvent` 这条链讲清楚。

## 一句话职责

`Quota` 用 `QuotaPayload`（动作 + 租户 + 请求各字段的借用视图）在执行前做资源上限判定，超限返回 `QuotaEnforcerError::QuotaExceeded`；`Metering` 用线程本地上下文在执行期间累计读写字节、查询长度、执行耗时等，结束时封装成 `MeterEvent` 提交。一个挡在门外，一个记在账上。

## 机制是什么

### 两套机制的时序位置

一次典型的 `add` handler 顺序是这样的：解析路径参数 → `authenticate_and_authorize` → `scorecard_request` → 组装 `QuotaPayload` → `quota_enforcer.enforce(&payload).await?` → `chroma_metering::create::<CollectionWriteContext>(...)` → `context.enter()` → `with_current(|c| c.start_request(Instant::now()))` → `frontend.add(request).meter(container).await` → 返回。

关键在箭头之间的位置：`enforce` 在 `create` **之前**。如果配额超限，`?` 直接短路，计量上下文从未创建，future 从未被 `.meter` 包装，下游 `frontend.add` 根本没被调用。这就是"超限租户的请求不会占用 worker 执行资源"的源码依据——不是 worker 有一个"配额检查"环节，而是请求在 frontend handler 这一层就没往 worker 走。`get`、`list_collections`、`query`、`search`、条件提交里的每个缓冲写，都遵循同一顺序。

`scorecard_request` 是第三道更粗的闸门：它按 `op:add`、`tenant:<id>` 这类 tag 向 scorecard 要一张票，拿不到票返回 `RateLimitError`。它和 quota 的分工是——scorecard 管请求速率与全局健康度，quota 管具体资源维度的上限；两者都在执行之前。

### Quota 检查什么：动作 × 资源维度

`rust/frontend/src/quota/mod.rs` 定义了两个正交的枚举。`Action` 有 13 个值：`CreateDatabase`、`CreateCollection`、`ListCollections`、`UpdateCollection`、`Add`、`Get`、`Delete`、`Update`、`Upsert`、`Query`、`Search`、`ForkCollection`、`AttachFunction`。`TryFrom<&str>` 把它们和 `"add"`、`"get"` 这类字符串对上，`Display` 给出 `"Add"`、`"Create Database"` 这样的文案。

`UsageType` 有 29 个值，覆盖三类资源：**计数类**（`NumRecords`、`NumMetadataKeys`、`NumQueryEmbeddings`、`NumCollections`、`NumDatabases`、`NumFunctions` 等）、**尺寸类**（`MetadataKeySizeBytes`、`EmbeddingDimensions`、`DocumentSizeBytes`、`IdSizeBytes`、`NameSizeBytes`、`RegexPatternLength` 等）、**结构复杂度类**（`NumWherePredicates`、`NumWhereDocumentPredicates`、`NumGroupByKeys`、`NumAggregateKeys`、`NumRankKnn`、`NumForks` 等）。每个值都有 `DefaultQuota::default_quota()` 给出的兜底上限，比如 `NumRecords = 100`、`EmbeddingDimensions = 4096`、`DocumentSizeBytes = 5000`、`NumCollections = 1_000_000`、`NumDatabases = 10`、`NumQueryEmbeddings = 20`。`DEFAULT_QUOTAS` 是一个 `lazy_static` 的 `HashMap<UsageType, usize>`，启动后一次性把整张表建好。

所以"检查什么"的准确回答是：**动作决定用哪些维度，维度决定各自的数值上限**。具体怎么从请求里抽出每个维度的值、怎么和上限比，配额 crate 本身不实现——它只定义契约与数据结构，真正的判定逻辑由上层注入的 `Arc<dyn QuotaEnforcer>` 提供。这一点很重要：仓内唯一的实现是 `impl QuotaEnforcer for ()`，它直接返回 `Ok(None)`，用于不需要配额的部署形态。把"默认放行"误读成"默认检查"是最常见的误判。

### QuotaPayload 是一个借用视图，不是副本

`QuotaPayload<'other>` 的二十多个字段几乎全是 `Option<&'other T>`：`ids`、`add_embeddings`、`update_embeddings`、`documents`、`uris`、`metadatas`、`update_metadatas`、`r#where`、`collection_name`、`collection_new_name`、`query_embeddings`、`query_ids`、`search_payloads`、`schema` 等；另有两个标量 `limit: Option<u32>`、`offset: Option<u32>`、`n_results: Option<u32>` 与 `collection_uuid: Option<CollectionUuid>`。前三个字段 `action`、`tenant`、`api_token` 标了 `#[allow(dead_code)]`——它们由构造器保证存在，但具体的 enforcer 实现不一定读它们。

构造器 `QuotaPayload::new(action, tenant, api_token)` 把其余字段全置为 `None`/空切片，之后每个字段有一个 `with_*` builder 方法。handler 按需链式调用：add path 里接 `with_ids(&payload.ids)`、`with_add_embeddings(&decoded)`、`with_metadatas`、`with_documents`、`with_uris`、`with_collection_uuid`、`with_schema`；get path 里接 `with_ids`、`with_where`、`with_limit`。

这种设计有两个直接后果。其一，配额检查不复制请求体——向量数组可能很大，借用视图让检查接近零拷贝。其二，payload 的生命周期被 `'other` 钉在请求数据上，enforcer 只能在 `enforce` 调用期间借用它，不能把引用存起来异步再用——trait 签名里的 `&'other self` + `&'other QuotaPayload<'other>` + 返回 `Pin<Box<dyn Future + Send + 'other>>` 把这件事表达得很清楚。

### 超限怎么报错，错误码怎么映射

`QuotaExceededError` 有五个字段：`usage_type`、`action`、`usage`、`limit`、`message: Option<String>`，其中 `message` 带 `#[validate(length(min = 1))]`——空字符串会让校验失败，这是给"自定义提示"留的口子。`Display` 给出固定句式："'Number of records' exceeded quota limit for action 'Add': current usage of 150 exceeds limit of 100"，有 message 时再追加一句。

`QuotaEnforcerError` 是最终对外类型，五个变体：`QuotaExceeded(QuotaExceededError)`、`ApiKeyMissing`、`Unauthorized`、`InitializationFailed`、`GenericQuotaError(String)`。它实现 `ChromaError::code()`，映射关系值得记：`QuotaExceeded` → `ErrorCodes::UnprocessableEntity`（422，不是 429），`ApiKeyMissing` → `InvalidArgument`，`Unauthorized` → `PermissionDenied`，`InitializationFailed` → `Internal`，`GenericQuotaError` → `UnprocessableEntity`。所以客户端看到的是 422 而不是限流语义的 429——它把配额当成"请求内容不被接受"，而不是"稍后再试"。

<figure class="wiki-viz" data-viz="chroma-quota-flow" data-kind="flow-chart" data-title="未超限与超限两条路：Quota 闸门在 metering 上下文创建之前分叉"></figure>

## 数据结构长什么样

### QuotaOverrides：enforce 不只看"过不过"

`enforce` 的成功类型是 `Result<Option<QuotaOverrides>, QuotaEnforcerError>`，不是 `Result<(), _>`。`QuotaOverrides` 只有一个字段 `limit: u32`，含义是"enforcer 可以改写本次请求的 limit"。handler 拿到它之后这样做的：

```rust
let quota_overrides = server.quota_enforcer.enforce(&quota_payload).await?;
let validated_limit = match quota_overrides {
    Some(overrides) => Some(overrides.limit),
    None => payload.limit,
};
```

`list_collections`、`get` 等 handler 把 `validated_limit` 传给下游请求构造器。这意味着 quota 不只是"守门"，还是"配置下沉点"：一个租户级的中台可以把自己的 limit 策略通过 overrides 压到具体请求上，而不需要改每个 handler 的参数解析。空实现 `()` 返回 `Ok(None)`，所以默认路径完全保留调用方给的 limit。

### ReadAction 与 WriteAction：账本的动作维度

`rust/metering/src/core.rs` 顶部定义了两个小枚举。`ReadAction` 五个值：`Count`、`Get`、`GetForDelete`、`Query`、`Search`；`WriteAction` 四个值：`Add`、`Delete`、`Update`、`Upsert`。两者都用 `#[serde(tag = "read_action"/"write_action", rename_all = "snake_case")]`，序列化后是 `{"read_action":"get"}` 这样的带标签结构，便于下游按动作聚合。

一组 capability trait 定义了可记录的维度：`StartRequest`/`FinishRequest`（时间戳 → 执行毫秒数）、`LogSizeBytes`（写入日志的字节）、`PulledLogSizeBytes`（get 时从日志拉的字节）、`FtsQueryLength`（全文检索查询的 trigram token 数）、`MetadataPredicateCount`（where 谓词数）、`QueryEmbeddingCount`（查询向量长度）、`LatestCollectionLogicalSizeBytes`（集合最新逻辑大小）、`ReturnBytes`（返回给客户端的字节）。每个 capability 是一个只有单参数方法的 trait，由 `initialize_metering!` 宏展开出对 `dyn MeteringContext` 的转发实现。

### 三种上下文与一个事件枚举

`CollectionReadContext` 拥有租户、数据库、集合、region、`action: ReadAction`，以及 `request_received_at` 与七个 `MeteringAtomicU64` 字段；它声明了上面八个 capability（含 StartRequest/FinishRequest）。`CollectionWriteContext` 字段少得多——`log_size_bytes` 与 `request_execution_time_ms`，因为写路径只记日志字节和耗时。`ExternalCollectionReadContext` 用于"请求方租户与被读集合所属租户不同"的跨租户读——`get` handler 里有一段 `if requester_identity.tenant == tenant` 的分叉，不同就创建外部读上下文。

`MeterEvent` 是最终提交的结构，五个变体：`CollectionFork`、`CollectionRead`、`CollectionWrite`、`ExternalCollectionRead`、`SearchAgentUsage`。最后一个带 `model`、`input_tokens`、`output_tokens`、`cache_read_tokens`、`cache_write_tokens`，说明 metered 的不止集合读写，还有搜索代理的 token 用量。`MeterEvent` 用 `#[serde(tag = "event_name", rename_all = "snake_case")]`，序列化后每个变体都带一个显式事件名，receiver 可以不看 Rust 类型就按字符串路由。

`MeteringAtomicU64` 是对 `Arc<AtomicU64>` 的新类型包装，实现了 `Deref`、手写 `PartialEq/Eq` 与 `Serialize/Deserialize`，序列化和反序列化都读写里面的整数值。`MeteringInstant` 包装 `Arc<RwLock<Instant>>`，提供 `load`/`store` 两个方法——`std::time::Instant` 不能原生 serde，所以它在 `request_received_at` 字段上标了 `#[serde(skip, default = "MeteringInstant::now")]`，反序列化时直接取当前时刻。测试 `test_event_serialization` 特意在反序列化后把 `request_received_at` 覆盖回原值再比较，就是为了绕过这个设计带来的偏差。

### 线程本地上下文与 MeteredFutureExt

`initialize_metering!` 宏展开出一个 `thread_local!` 的 `ACTIVE_METERING_CONTEXT_CONTAINER: RefCell<MeteringContextContainer>`，初始值是 `BlankMeteringContext`。`create::<C>(ctx)` 把上下文装进 `Arc<dyn MeteringContext>` 返回容器；`container.enter()` 把它写进线程本地；`with_current(|c| ...)` 借用当前上下文调用能力方法；`close::<C>()` 取出并向下转型成本地上下文，同时把槽位恢复成空白。

`MeteredFutureExt::meter(self, container)` 返回一个 `MeteredFuture` 包装器：它在 `poll` 时先 `enter()`，轮询结束后 `exit()`。这样即使 future 在不同线程上被轮询，计量也能跟着走——这是为什么要用"线程本地 + future 包装"而不是把账本对象当参数传下去：传参要改每一个下游函数的签名，而包装只改 handler 里一次调用。

<figure class="wiki-viz" data-viz="chroma-quota-state" data-kind="state-diff" data-title="enforce 前后的字段槽位差异：借用视图被填满、计量上下文从无到有、limit 可能被覆盖"></figure>

## 怎么实现的

### 第一步：handler 里 quota 永远先于 metering

`add` handler 在解析 `payload.ids`、解码 embedding 后构造 `QuotaPayload`，把 ids/embeddings/metadatas/documents/uris/collection_uuid/schema 逐个塞进去，然后 `let _ = server.quota_enforcer.enforce(&quota_payload).await?;`。只有这一行通过，才执行 `chroma_metering::create::<CollectionWriteContext>(CollectionWriteContext::new(...))`，接着 `enter()`、`with_current(|context| context.start_request(Instant::now()))`，最后 `frontend.add(request).meter(metering_context_container).await`。

`get` handler 更长一些：先解析 where、算 quota payload、enforce 拿 overrides、确定 validated_limit，再按请求方租户是否等于目标租户选择 `CollectionReadContext` 或 `ExternalCollectionReadContext`，然后同样的 enter/start/meter 三步。这条顺序在所有数据面 handler 里保持一致，是"配额不占执行资源"这一承诺的唯一实现点。

### 第二步：条件提交里的每个缓冲写单独过配额

条件写并没有绕过配额。`conditional_commit` handler 在把 operation 转成 `ConditionalBufferedWrite` 后，逐个调 `enforce_conditional_write_quota(&server, &tenant, api_token.clone(), collection_id, collection.schema.as_ref(), &write)`。这个 helper 按写类型构造不同的 `QuotaPayload`：Add 用 `with_add_embeddings`，Update 用 `with_update_embeddings`，Upsert 同时带 add embeddings 与 update metadatas，Delete 带 ids 与 where。任一写超限，整个条件提交在构造阶段就被拒，不会走到 `PushLogsCondition`。

### 第三步：metering 能力点埋在下游实现里

账本字段不是 handler 填的，而是执行路径里的各个点通过 `with_current` 写的。以 `ServiceBasedFrontend` 为例：`ConditionalCommitWriteMetering` 用四个累加器分别记 Add/Update/Upsert/Delete 的日志字节，`add_log_size_bytes(action, bytes)` 用 `saturating_add` 累加，`into_events()` 把非零的项转成 `(WriteAction, bytes)` 事件；随后创建 `CollectionWriteContext` 并逐项 `context.log_size_bytes(bytes)`。读路径则在 `get` 的实现里把 `where_clause.fts_query_length()`、`metadata_predicate_count()`、`get_result.size_bytes()`、`get_result.pulled_log_bytes` 分别写进对应能力。

`FinishRequest` 由 handler 的 `.meter` 包装触发还是显式调用？源码注释里有一条明确的 TODO（c-gamble）："See comments in service_based_frontend.rs about modifying the server's implementation to only mark a request as finished once it has been sent to the client"。也就是说当前实现里完成时刻的标记位置仍在演进，不能把"请求已发出即完成"当成稳定契约。

### 第四步：close 与 submit 把账本送出去

执行 future 结束后，调用 `close::<C>()` 从线程本地取出上下文（同时恢复空白），再 `MeterEvent::XxxContext(ctx).submit().await` 通过全局 receiver 发出。`init_receiver` 只能调用一次，重复初始化返回 `ReceiverAlreadyInitializedError`；`submit` 底层是 `chroma_system` 的 `Handler<MeterEvent>` 通道，发送失败只打一条 `tracing::error!`，不影响请求结果——账本丢失不会让已经成功的请求变失败。

这个设计把"计费"和"请求正确性"解耦：metering 在关键路径之外，receiver 挂了只会丢数据，不会阻塞写入。代价是账本最终一致，不能在请求返回时保证已经落账。

### 第五步：三个数字决定一次配额判定

把上面几段合起来，一次 `add` 的配额判定可以压缩成三个数：`usage`（从 payload 里抽出的实际值，比如 ids 长度、embedding 维度总和、文档字节）、`limit`（`DEFAULT_QUOTAS[usage_type]` 或租户定制值）、`action`（决定用哪个维度）。`QuotaExceededError` 把三者都带上，所以错误文案能直接说出"Add 动作的 Number of records 用了 150，上限 100"。`QuotaEnforcerError::code()` 再把它映射到 422，让网关层不必解析文案就能分类。

### 第六步：默认实现为什么是 `()`

`impl QuotaEnforcer for ()` 只有一个 `Box::pin(ready(Ok(None)))`：不检查任何维度、不返回 overrides。这不是占位 bug，而是部署形态的表达——本地开发、单机嵌入式、或者由外部网关统一做配额时，frontend 需要一个零成本的 no-op。`FrontendServer` 持有的是 `Arc<dyn QuotaEnforcer>`，由 `frontend_service_entrypoint_with_config` 从上层注入，所以换实现不需要改 handler。

<figure class="wiki-viz" data-viz="chroma-quota-curve" data-kind="curve-plot" data-title="limit 放宽时通过率与单请求资源上限的取舍：横轴用 DEFAULT_QUOTAS 的真实刻度"></figure>

## 一次操作里数据怎么变

一次超限的 `add` 与一次正常的 `add`，只看七个量：`quota_payload` 字段数、`usage`、`limit`、`enforce` 结果、`metering_context`、`log_size_bytes`、`下游调用`。

| 步 | 正常请求 | 超限请求 |
|---|---|---|
| 1 | 构造 payload，7 个 with_* 把字段填满 | 同样填满，usage=5000 |
| 2 | enforce 按 NumRecords 抽取 usage=150，默认上限 100 | 同样抽取，usage=5000 |
| 3 | enforcer 实现返回 `Ok(None)`（或 `Ok(Some(overrides))`） | enforcer 返回 `Err(QuotaExceeded(usage=5000, limit=5000...))` |
| 4 | `?` 继续 | `?` 短路，handler 返回 422 |
| 5 | create 写上下文，enter，start_request | 上下文**从未创建** |
| 6 | `frontend.add(...).meter(ctx).await` 执行，下游写 log_size_bytes | 无下游调用 |
| 7 | close + submit 发出 `MeterEvent::CollectionWrite` | 无事件 |

### 关键点：超限那一列的空白

第 5–7 行全空，这正是"不占 worker 执行资源"的具体含义。不是 worker 里有个 if 判断然后拒绝，而是请求根本没被包装成执行 future、没进 dispatcher、没碰 blockfile。唯一发生的成本是鉴权、scorecard 与 quota payload 的构造——这些都是 frontend 进程里、基于借用的轻量操作。

### capability 的覆盖语义在源码里的凭据

`__handler_collection_read_fts_query_length`、`__handler_collection_read_metadata_predicate_count`、`__handler_collection_read_pulled_log_size_bytes` 等 handler 的实现都只有一句 `context.<field>.store(value, Ordering::SeqCst)`。`store` 不是 `fetch_add`，所以同一个 `CollectionReadContext` 里同一个能力被触发两次，第二次的值直接盖掉第一次。写路径的 `__handler_collection_write_log_size_bytes` 也一样。`ConditionalCommitWriteMetering` 是例外：它在创建上下文之前就把多次写的日志字节用 `saturating_add` 合成一个数，再交给 `context.log_size_bytes(...)` 一次写入——注意这里用的是 `saturating_add` 而不是普通 `+`，溢出时钳在 `u64::MAX`，避免超大批量把计数器绕回 0。

这解释了为什么"读上下文记七个字段、写上下文只记两个"：读操作的资源消耗是多维的（查询多长、where 多复杂、拉了多少日志、返回多少字节），写操作的消耗几乎全在日志字节上。字段数量本身就是"What we bill"的一种表达。

### QuotaOverrides 改写的时机

第 3 步若返回 `Ok(Some(QuotaOverrides { limit: 50 }))`，`validated_limit` 就变成 50，后续 `ListCollectionsRequest::try_new(..., validated_limit, offset)` 用的是 50。注意 overrides 只影响那些把 limit 传给下游的 handler（list_collections/get），并不改变 quota 判定本身——判定已经结束了。它是"顺带把策略压下去"，不是"重新判一次"。

### 文案里的比较语义要留给 enforcer 实现

`QuotaExceededError` 的文案是 "current usage of X exceeds limit of Y"，措辞是"超过"而非"达到"。但 crate 本身不写比较逻辑——它只提供带 `usage`/`limit` 数值的错误结构，真正的判定在外部注入的 enforcer 里。因此"恰好等于上限算过还是算超"这一边界无法从仓内代码确定，不能照文案推断。能确定的是：错误结构把两个数值都带上了，调用方拿到后可以自己判断是否要区别处理。读能力字段同理——`DocumentSizeBytes = 5000` 这类值只是默认上限表里的数字，具体怎么比由实现决定。

### Metering 字段的写入是覆盖而非累加

能力 handler 对 `fts_query_length`、`metadata_predicate_count`、`query_embedding_count` 等字段用的是 `MeteringAtomicU64::store(v, Ordering::SeqCst)`——**后写覆盖前写**。只有 `ConditionalCommitWriteMetering` 自己用 `saturating_add` 在提交前把多次写的日志字节累加成一次事件。所以同一个上下文里同一能力被调用多次，最后只留最后一次的值。要记多个值必须拆成多个上下文或多个事件，这是一条容易踩的语义边界。

## 关键取舍

### 事前闸门 + 事后账本，而不是一个组件包办

把 quota 和 metering 分开的好处是失败语义清晰：quota 在关键路径上、失败即拒绝；metering 在旁路、失败只丢账。代价是同一个"资源维度"（比如日志字节）要在两处各表达一次——quota 的 `UsageType` 与 metering 的 capability 并不一一对应，`LogSizeBytes` 在 quota 里没有同名维度。想让两者共享一套维度定义，得自己改 crate。

### 借用视图换零拷贝，代价是生命周期复杂

`QuotaPayload<'other>` 让几百 MB 的 embedding 数组不被复制，但把 `enforce` 的签名拉成了三重 `'other`。任何想缓存 payload 的实现都会被借用检查器挡住——这是有意的约束，不是麻烦。

### 上限表是静态的，不是自适应的

`DEFAULT_QUOTAS` 是 `lazy_static` 的固定表，`UsageType` 29 个值在编译期定死。新增一个资源维度要改枚举、`Display`、`TryFrom`、`default_quota()` 四处。好处是零运行时配置解析，坏处是租户级定制完全依赖外部 `QuotaEnforcer` 实现，crate 内没有动态调整机制。

### 线程本地 + future 包装，而不是参数透传

`enter`/`exit` 让下游代码只需 `with_current` 就能记账，不必把账本对象加进每个函数签名。代价是异步边界上的隐蔽性：一个忘了 `.meter` 的 future 会让上下文不 enter，能力写入落到 `BlankMeteringContext`，静默丢账且没有编译期提示。

## 边界与常见误解

- **`()` 的 enforcer 不是"默认检查"。** 它直接 `Ok(None)`，是全放行；真正的配额逻辑来自注入的 `Arc<dyn QuotaEnforcer>`，仓内没有具体实现。
- **超限时是 422 不是 429。** `QuotaExceeded` 映射到 `ErrorCodes::UnprocessableEntity`，网关不能按限流语义做退避重试。
- **quota 检查在 metering 创建之前。** 超限请求不会创建上下文、不会调用下游，这是"不占 worker 资源"的实际机制。
- **`QuotaOverrides` 不是重新判定。** 它只改传给下游的 limit，判定本身已经结束；空实现永远返回 `None`。
- **`QuotaPayload` 的字段全是借用。** enforcer 不能把 `&'other` 引用存下来异步使用，生命周期签名挡住了这件事。
- **`UsageType` 与 metering capability 不对齐。** `EmbeddingDimensions` 在 quota 里有、metering 里没有；`QueryEmbeddingCount` 反过来。不要假设一一对应。
- **能力字段是覆盖写。** 同一上下文里同一能力被写两次，只有最后一次留下；累加要自己在上下文外做（如 `ConditionalCommitWriteMetering`）。
- **跨租户读用 `ExternalCollectionReadContext`。** `requester_identity.tenant != tenant` 时走这个分支，账本记的是请求方租户，不是被读集合的租户。
- **metering 失败不影响请求。** `submit` 发送失败只打日志；账本最终一致，请求成功不保证已落账。
- **`FinishRequest` 的时机仍在演进。** 源码 TODO 明确说要改成"发给客户端之后才标记完成"，当前实现不能当作稳定契约。
- **scorecard 与 quota 是两道不同的闸门。** scorecard 按 tag 限速、失败是 `RateLimitError`；quota 按资源维度限量、失败是 `QuotaExceeded`。两者位置相邻但语义不同。

## 源码落点

| 文件 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/frontend/src/quota/mod.rs` | `Action`、`UsageType`、`DEFAULT_QUOTAS` | 13 动作 × 29 资源维度与静态上限表 |
| `rust/frontend/src/quota/mod.rs` | `QuotaPayload`、`QuotaEnforcer`、`QuotaOverrides` | 借用视图、enforce 契约与 limit 改写 |
| `rust/frontend/src/quota/mod.rs` | `QuotaExceededError`、`QuotaEnforcerError` | 错误文案与 422/401/403/500 映射 |
| `rust/frontend/src/server.rs` | `quota_enforcer`、`scorecard_request` | handler 里的闸门顺序与失败短路 |
| `rust/frontend/src/server.rs` | `enforce_conditional_write_quota` | 条件提交里逐缓冲写检查配额 |
| `rust/metering/src/core.rs` | `ReadAction`、`WriteAction`、`MeterEvent` | 账本的动作维度与提交事件 |
| `rust/metering/src/lib.rs` | `MeteredFutureExt`、`with_current` | future 包装与能力调用入口 |
| `rust/metering-macros/src/lib.rs` | `initialize_metering`、`SubmitExt` | 线程本地上下文生成与事件提交 |

## 参考

- [Chroma 官方仓库：frontend quota 模块](https://github.com/chroma-core/chroma/tree/main/rust/frontend/src/quota)：`Action`、`UsageType`、上限表与 enforcer 契约。
- [Chroma 官方仓库：metering 模块](https://github.com/chroma-core/chroma/tree/main/rust/metering)：上下文定义、能力 trait 与 `MeterEvent` 序列化形态。
- [Chroma 官方文档：API 与租户模型](https://docs.trychroma.com/docs/overview/introduction)：tenant/database/collection 层级与 API key 的使用方式。
- [Rust `thread_local!` 文档](https://doc.rust-lang.org/std/macro.thread_local.html)：metering 上下文所用线程本地存储的语义。

## 与主核 / AI 的关系

**其一，闸门要在资源分配之前。** 主核在 executor 入口做权限与资源检查，Chroma 在 frontend handler 里做。对 agent 来说，任何"限流/限额"逻辑都应该放在工具调用真正执行之前，而不是执行后计数——否则限额只是统计，不是约束。

**其二，准入与计费解耦。** quota 失败即拒、metering 失败只丢账，两者用不同的失败语义。给 agent 设计可观测性时也应如此：计费通道挂了不该让已经成功的动作回滚，但准入通道挂了必须 fail closed。

**其三，借用视图避免大对象复制。** 向量和文档可能很大，quota 用 `Option<&T>` 视图零拷贝检查。agent 处理大 payload 时，"检查"这一层应只读不搬数据。

**其四，线程本地上下文的隐性成本。** `.meter` 忘写就静默丢账，没有编译期保护。凡是依赖"隐式上下文"的机制，都要配一个显式断言或测试守卫，否则遗漏无法被发现。

**其五，静态上限表 + 外部注入策略是可扩展的折中。** crate 内置兜底上限、租户定制交给注入实现。agent 系统的配额也应默认有一套保守值，同时留出策略注入点，而不是把上限硬编码在每条执行路径里。
