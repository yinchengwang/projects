---
project: chroma
feature: fork-collection
title: ForkCollection 集合分叉：从 ForkLogsRequest 到新集合的日志起点
page_type: feature
schema_version: 2
refs:
  - path: rust/frontend/src/server.rs
    symbols: [fork_collection, reject_topology_database_operation]
  - path: rust/api-types/src/fork.rs
    symbols: [ForkCollectionPayload]
  - path: rust/types/src/api_types.rs
    symbols: [ForkCollectionRequest, ForkCollectionResponse, ForkLogsResponse, ForkCollectionError]
  - path: rust/frontend/src/impls/service_based_frontend.rs
    symbols: [fork_collection, retryable_fork, reconcile_schema_for_read]
  - path: rust/log/src/log.rs
    symbols: [fork_logs]
  - path: rust/log-service/src/lib.rs
    symbols: [fork_logs, FactoryCreationContext, fork_to_target]
  - path: rust/wal3/src/copy.rs
    symbols: [copy]
  - path: rust/sysdb/src/sysdb.rs
    symbols: [fork_collection]
  - path: idl/chromadb/proto/logservice.proto
    symbols: [ForkLogsRequest, ForkLogsResponse]
---

# ForkCollection 集合分叉：从 ForkLogsRequest 到新集合的日志起点

## 先讲个场景

你有一个已经跑了几个月的集合，里面既有被压缩进索引的历史数据，也有刚写进来还没索引的新记录。现在想做一次实验：在新集合上换个索引参数跑同样的查询，但不想把历史数据重新灌一遍——重新灌意味着重新算 embedding、重新写日志、重新等 compaction 追上，代价可能是几个小时。

Chroma 提供的办法是 `fork_collection`：给出一个源集合 ID 和新集合名，系统返回一个新的 `Collection`。新集合不是空壳，它从源集合那里继承了一个「日志起点」：已经压缩过的部分不重新搬运，未压缩的日志尾部被复制到新集合的日志前缀下，随后由 sysdb 用两个位点把新集合的段记录建起来。从调用方看，一次调用就拿到了一份可独立写入、与原集合互不影响的新集合。

这里有三个容易看错的地方。第一，选题清单说「把原集合日志复制为新集合的起点而不是重灌数据」，这句话方向对，但容易让人以为是完全零拷贝——实际上 `wal3::copy` 会把从压缩位点开始的每个 fragment 读出来再 `upload_parquet` 到目标前缀；真正的「零拷贝」只在没有 fragment 可复制的那条分支里。第二，「瞬间得到一份独立副本」也要打引号：复制的是从压缩游标开始的那段未压缩日志，已经 compaction 的部分靠位点继承而不是文件搬运，所以比全量重灌快得多，但不是零成本。第三，新集合 ID 不是服务端生成的，而是前端在 `retryable_fork` 里用 `CollectionUuid::new()` 当场造出来的——这直接决定了重试是幂等的还是会产生多个新集合。

这一页沿 `ForkCollectionPayload` → handler → 前端门面 → `ForkLogsRequest` gRPC → log service → `wal3::copy` → sysdb 这条线，讲清楚分叉动作每一步改了哪个字段、哪几条工作线在时间上重叠、以及哪些条件下会走到真格或假格。

## 一句话职责

`fork_collection` 把「新集合名」包装成 `ForkCollectionRequest`，生成一个目标集合 UUID，先让 log service 把源集合压缩位点之后的日志复制到目标前缀并返回 compaction/enumeration 两个位点，再让 sysdb 用这两个位点建立新集合与段，最后把新集合写回缓存。

## 机制是什么

### 请求体只有一个字段

`ForkCollectionPayload` 定义在 `rust/api-types/src/fork.rs`，结构体只有 `new_name: String`。源集合身份来自 URL 路径，租户与数据库也在路径里，所以请求体不需要携带它们。这个极简 DTO 传递了一个重要信号：分叉不是「从一个集合复制到另一个任意集合」的通用操作，而是「以当前集合为源、生成一个新名字的目标」的固定动作。目标 UUID 不在这份请求体里，它由服务端在重试单元内部生成。

`ForkCollectionRequest` 才是内部请求：`tenant_id`、`database_name`、`source_collection_id`、`target_collection_name` 四个字段，`try_new` 构造后跑 `validate`。响应 `ForkCollectionResponse` 是 `Collection` 的类型别名，所以调用方拿回的是一个完整的集合对象，而不是某种「分叉结果」包装。

### 日志起点由两个位点表达

`ForkLogsResponse` 只有两个 `u64`：`compaction_offset` 是最后一条已压缩记录的偏移，`enumeration_offset` 是最后一条已插入记录的偏移。proto 里的注释写得很清楚，log service 的返回处又重复了一次：「上游服务期望最后一个已压缩偏移作为 compaction offset」「期望最后一个未压缩偏移作为 enumeration offset」。

这一对位点是分叉的核心数据。compaction 位点告诉 sysdb「新集合的段应该从哪条记录起算已索引」，enumeration 位点告诉它「日志已经写到哪里」。两者之间的差就是被复制进目标前缀、等待后续 compaction 的未压缩尾部。若两者相等，说明源集合在分叉时刻没有未压缩记录——这正是 `wal3::copy` 走「零拷贝」空分支的条件。

### 分叉是两步外部调用，不是一个事务

前端门面的 `retryable_fork` 先调 `log_client.fork_logs(...)` 拿到位点，再调 `sysdb_client.fork_collection(...)` 建集合。这两个调用跨两个服务，没有分布式事务包裹。源码用一个技巧降低不一致风险：目标 UUID 在调用前就生成，两步都用同一个 UUID。因此若第二步失败后重试，第一步的 `fork_logs` 会在同一个目标前缀上再跑一次 `init_manifest`——这是一条需要幂等语义的路径，而不是简单重放。

### 复制的是日志片段，不是段文件

`wal3::copy` 先用 `scan_with_cache(reference, offset, Limits::UNLIMITED, &mut short_read)` 从源 manifest 的游标位置扫出片段列表，然后对每个片段并发执行：按 `seq_no` 与 `start` 造出目标指针，`read_parquet` 读出消息，`upload_parquet` 把消息写到目标前缀。所有片段完成后把它们各自的 setsum 累加、字节数求和、取最小 `start` 与最小 `seq_no` 作为新 manifest 的 `initial_offset` 与 `initial_seq_no`，最后 `init_manifest`。

这段代码纠正了「零拷贝分叉」的直觉：片段内容被重新上传了一遍，只有片段的组织形式（位点、编号、setsum）被沿用。真正的空分支发生在扫描结果为空时——此时新 manifest 带上 `writer: "zero-copy task"`、空的 fragments、`initial_offset = reference.next_write_timestamp()` 与 `initial_seq_no = reference.next_fragment_seq_no()`，不上传任何文件。

### 上游约束反向决定入口可用性

`fork_collection` handler 在建库名后立刻调 `reject_topology_database_operation(&database_name, "forking")`。该函数只做一件事：若数据库名解析出 topology（多区域数据库），返回 `InvalidArgument("multi-region databases do not support forking")`。这是一个入口层的硬门槛——请求根本到不了门面，也不会产生目标 UUID。它是「上游约束反向决定入口参数」的又一个例子：既然 log service 的复制路径对多区域拓扑没有定义，入口就先把这类请求挡住。

### 它不解决什么

前端不决定目标 UUID 的生成策略之外的命名空间规则——集合名是否已存在由 sysdb 的 `AlreadyExists` 判定。前端不执行 compaction——复制过去的未压缩尾部要等后台 compaction 才会变成索引。它也不保证两个外部调用原子：重试窗口里第一步可能已经写过目标 manifest。日志后端是 SQLite 或内存实现时，`Log::fork_logs` 直接返回 `ForkCollectionError::Local`，分叉在本地 chroma 上不可用。

### 上下游是谁

上游是 `POST /api/v2/tenants/{tenant}/databases/{database}/collections/{collection_id}/fork` 的调用方。下游依次是 `Log`（按实现分派到 gRPC 或本地错误）、log service 的 `fork_logs`、`wal3::copy`、`SysDb::fork_collection`。横向邻居是 quota（`Action::ForkCollection`）、metering（`CollectionForkContext` / `MeterEvent::CollectionFork`）、scorecard（`op:fork_collection`）与集合缓存 `collections_with_segments_provider`。

<figure class="wiki-viz" data-viz="chroma-fc-timeline-gantt" data-kind="timeline-gantt" data-title="ForkCollection 的四条工作线：UUID 生成、日志复制、sysdb 建集合与缓存回写在时间轴上的重叠"></figure>

## 数据结构长什么样

### ForkCollectionPayload 与 ForkCollectionRequest

```rust
pub struct ForkCollectionPayload {
    pub new_name: String,
}

pub struct ForkCollectionRequest {
    pub tenant_id: String,
    pub database_name: String,
    pub source_collection_id: CollectionUuid,
    pub target_collection_name: String,
}
pub type ForkCollectionResponse = Collection;
```

请求体只有新名字；内部请求补上租户、库与源集合 ID。两者之间隔着一个 handler，负责把路径参数与 payload 拼起来。`try_new` 的校验是结构性的，不查集合是否存在——存在性在 sysdb 那一步才判定。

### ForkLogsRequest：跨服务的复制命令

```protobuf
message ForkLogsRequest {
  string source_collection_id = 1;
  string target_collection_id = 2;
  string database_name = 5;
  optional Cmek cmek = 6;
}
message ForkLogsResponse {
  uint64 compaction_offset = 1;
  uint64 enumeration_offset = 2;
}
```

注意 proto 字段编号从 2 跳到 5：这是演进留下的空洞，说明 `database_name` 与 `cmek` 是后加的。CMEK 是可选的加密密钥——log service 会把请求里的 `cmek` 透传给 `upload_parquet`，让目标前缀的片段沿用源集合的加密配置。前端从源集合 `schema.cmek` 里取出它，意味着加密配置是集合 schema 的一部分，而不是分叉调用方需要知道的参数。

### 两个位点辅助量与一次减一

log service 从目标 manifest 读出 `first_copied_offset = new_manifest.oldest_timestamp()` 与 `max_offset = new_manifest.next_write_timestamp()`。源码注释强调 `next_write_timestamp` 是「下一条要插入的记录，所以要往下调整」，因此返回时两个位点都减一：

```rust
let compaction_offset = (cursor - 1u64).offset();
let enumeration_offset = (max_offset - 1u64).offset();
```

游标 `cursor` 是源集合的 intrinsic cursor，代表已压缩位置；`max_offset` 是复制后目标日志的写入前沿。两者各自减一才变成「最后一条已压缩记录」与「最后一条已插入记录」。这里若少减一，新集合的段就会把下一条还没写入的记录当成已处理，是典型的差一错误高发点。

### 目标 manifest 的两条构造分支

`wal3::copy` 里有两条互斥的 manifest 构造路径：

| 分支 | 条件 | writer | fragments | 位点来源 |
|---|---|---|---|---|
| 有片段 | `scan_with_cache` 返回非空 | `"copy task"` | 复制后的片段列表 | 片段最小 `start` / 最小 `seq_no` |
| 空片段 | 扫描结果为空 | `"zero-copy task"` | 空 | 源 manifest 的 `next_write_timestamp` / `next_fragment_seq_no` |

空分支还有一个不变量检查：若 `initial_offset` 有值而 `initial_seq_no` 为 `None`，返回内部错误。这说明空 manifest 也必须是自洽的——即使没有片段，写入位点与编号起点也要成对存在，否则后续 append 无法确定从哪个序号开始。

### ForkCollectionError 的错误分类

`ForkCollectionError` 的变体直接映射到 gRPC 错误码：`NotFound` → `NotFound`，`AlreadyExists` → `AlreadyExists`，`Field(_)` → `FailedPrecondition`，`InvalidArgument` → `InvalidArgument`，`Local` → `Unimplemented`，`DuplicateSegment` 与 `Internal` → `Internal`。`DuplicateSegment` 是 sysdb 返回的段集合里出现重复 scope 时的本地判定——按 scope 收进 HashMap 后若数量减少，就说明有重复段。

这套分类决定了前端重试策略：`fork_collection` 的 `.when(...)` 只重试 `FailedPrecondition` 与 `Unknown`。所以 `Field` 缺失触发重试，`AlreadyExists`、`NotFound`、`Local` 不重试——后者重试也不会改变结果。

### 段与集合的装配结果

`SysDb::fork_collection` 的返回值是一个 `CollectionAndSegments`，由 `collection` 加 metadata、record、vector 三个段构成。三个段都按 scope 从响应里取出，缺一个就报 `Field("<scope>")`。这段逻辑把「新集合已经拥有完整的段三件套」变成了一个可校验的不变量，而不是相信下游一定返回齐全。

<figure class="wiki-viz" data-viz="chroma-fc-matrix-grid" data-kind="matrix-grid" data-title="分叉判定矩阵：拓扑、游标与片段组合落在哪条路径、返回哪个错误码"></figure>

## 怎么实现的

### 第一步：handler 计数、鉴权并拒绝多区域库

`fork_collection` handler 先给 `server.metrics.fork_collection` 加一，记一条 tracing，再用 `AuthzAction::ForkCollection` 与包含 tenant/database/collection 的 `AuthzResource` 调 `authenticate_and_authorize`。随后 `DatabaseName::new(&database)` 校验库名至少三个字符，`reject_topology_database_operation` 拒绝多区域库。scorecard 用 `op:fork_collection` 标签。

这一步的顺序值得注意：鉴权在库名校验之前，库名校验在拓扑拒绝之前。所以一个多区域库上的非法请求会先过鉴权，再被库名规则或拓扑规则拦下；拓扑拒绝发生在任何配额与 metering 之前，不产生副作用。

### 第二步：配额与 metering 上下文

handler 从 `x-chroma-token` 取 API token，构造 `QuotaPayload::new(Action::ForkCollection, tenant, api_token)`，再 `with_collection_uuid(collection_id)` 与 `with_collection_name(&payload.new_name)` 补齐源集合与目标名字后 `enforce`。注意它用 `let _ = ...` 接住返回值——分叉的配额覆盖值没有被使用，enforce 在这里只作为准入闸门。

metering 上下文用 `CollectionForkContext::new(tenant, database, source_collection_id, region)`，即以**源集合**身份记账，因为分叉成本来自源集合的日志规模。这与读路径用 `CollectionReadContext`、附加函数用 `CollectionForkContext` 之外的其他上下文形成对照。

### 第三步：构造请求并交给门面

`ForkCollectionRequest::try_new(tenant, database, collection_id, payload.new_name)` 把路径与 payload 合并，然后 `frontend.fork_collection(request).meter(metering_context_container).await`。门面方法本身很薄：造一个重试计数器，把 `retryable_fork` 包装成闭包，用集合缓存提供的退避策略重试，只在 `FailedPrecondition` 或 `Unknown` 上重试，并记下重试次数。

### 第四步：生成目标 UUID 并取源集合

`retryable_fork` 的第一行是 `let target_collection_id = CollectionUuid::new();`。因为这一行在重试闭包**之外**（每次 `fork_collection` 调用只生成一次，闭包克隆同一个 request），重试不会换 UUID。随后 `DatabaseName::new(database_name)` 把字符串升级成强类型，失败报 `InvalidArgument("database_name cannot be empty")`——注意这条文案与 handler 的「至少三个字符」不同，是两层各自的校验。

接着用 `get_cached_collection_for_tenant` 取源集合。这一步同时完成租户归属校验与缓存命中；取不到时包成 `ForkCollectionError::Internal`。

### 第五步：从 schema 提取 CMEK

```rust
let cmek = source_collection
    .schema
    .as_ref()
    .and_then(|schema| schema.cmek.clone());
```

源集合可能没有 schema，schema 也可能没有 CMEK，所以是两层 `Option`。CMEK 随后作为 `fork_logs` 的参数进入目标片段的加密配置。把它放在门面而不是让调用方传，是因为分叉的加密配置应当跟随源集合，而不是跟随操作者。

### 第六步：调用 ForkLogsRequest gRPC

`Log::fork_logs` 按后端分派：`Sqlite` 与 `InMemory` 直接返回 `ForkCollectionError::Local`，只有 `Grpc` 会转到 `GrpcLog::fork_logs`，后者构造 `chroma_proto::ForkLogsRequest { source_collection_id, target_collection_id, database_name, cmek }` 发出 gRPC。这解释了为什么本地 chroma 不支持分叉——不是策略开关，而是日志后端没有实现这条 RPC。

### 第七步：log service 校验并定位源游标

log service 的 `fork_logs` 先 `ensure_write_mode`，再解析源与目标集合 ID、检查源集合背压 `check_for_backpressure(source_collection_id)`、解析数据库名与拓扑、把可选的 proto CMEK 转成内部 `Cmek`。然后用 `make_log_reader(topology_name, source_collection_id)` 建源日志读器，调 `load_intrinsic_cursor()` 取出 `Option<LogPosition>`——这就是源集合的压缩游标。游标可能是 `None`，表示还没有压缩位点。

### 第八步：FactoryCreationContext 屏蔽后端差异

`FactoryCreationContext` 把存储配置、拓扑、目标集合 ID、日志前缀、快照缓存与故障注入器收在一个结构里。`new` 用 `collection_id.storage_prefix_for_log()` 算出目标前缀。`fork_to_target` 按拓扑分叉：有 topology 走 `fork_to_repl_target`（Spanner 后端），否则走 `fork_to_s3_target`。两条分支最终都调用同一个 `wal3::copy(reader, cursor, &fragment_publisher, manifest_factory, cmek)`——差异只在工厂的构造方式。

这个结构还有一个细节：目标前缀的快照缓存来自 `snapshot_cache_for_collection(target_collection_id)`，而不是复用源集合的缓存。分叉后两个集合的快照缓存互不干扰，这是「独立副本」在缓存层的落点。

### 第九步：wal3::copy 逐片段搬运

`copy` 从源 manifest 开始（缺失时用 `Manifest::new_empty("zero-copy task")`），`scan_with_cache` 以 `Limits::UNLIMITED` 从游标处扫描；若 `short_read` 为真则返回内部错误——无限扫描上出现短读说明源 manifest 不一致。对每个片段，`P::try_create(fragment.seq_no, fragment.start)` 造目标指针，`read_parquet` 读消息，`upload_parquet(&pointer, messages, cmek, ts)` 写目标。所有片段用 `try_join_all` 并发完成后，按 setsum 累加、按 num_bytes 求和、取最小位点与最小序号构造新 manifest 并 `init_manifest`。

### 第十步：回读目标 manifest 并校验游标

复制完成后 log service 用目标集合重新建读器、读 manifest，取 `first_copied_offset` 与 `max_offset`。若源游标存在，则要求 `cursor >= first_copied_offset` 且 `max_offset >= cursor`，否则分别返回「Compaction cursor ... behind start of manifest」与「... after end of manifest」内部错误。这两道校验把「游标必须落在复制结果的位点区间内」变成了硬约束，防止目标集合的段从一个不存在的位置起算。

### 第十一步：把目标游标钉在源压缩点

`update_intrinsic_cursor(cursor, epoch_us, member_id, false)` 把目标的 intrinsic cursor 设成源压缩游标。源码注释点明目的：防止「空集合或被完全压缩的分叉在副本重放时被报告为 dirty」。随后若 `cursor != max_offset` 且拓扑为空，用 `MarkDirty.mark_dirty(cursor, (max_offset - cursor) as usize)` 把未压缩尾部标脏，触发后续处理。最后返回两个位点，各自减一。

### 第十二步：sysdb 建集合与段

`SysDb::fork_collection` 把源集合 ID、两个位点、目标 UUID 与目标名字装进 protobuf 请求。错误码映射在客户端完成：`AlreadyExists` 用目标名字、`NotFound` 用源集合 ID。响应里的段按 scope 收进 HashMap，重复 scope 报 `DuplicateSegment`，缺 collection/metadata/record/vector 任一报 `Field`。成功后返回 `CollectionAndSegments`。

### 第十三步：schema 和解与缓存回写

门面拿到结果后调 `collection.reconcile_schema_for_read()`，失败映射为 `InvalidSchema`。然后把整个 `CollectionAndSegments` 写进 `collections_with_segments_provider` 缓存——下一次读该集合就能直接命中，不必回 sysdb。metering 侧用 `size_bytes_post_compaction` 记 logical size，提交 `MeterEvent::CollectionFork`，最后返回 `Collection`。

<figure class="wiki-viz" data-viz="chroma-fc-step-machine" data-kind="step-machine" data-title="ForkCollection 的逐步状态变化：从生成目标 UUID 到缓存回写，每步改了哪个字段"></figure>

## 一次操作里数据怎么变

以「源集合 compaction 位点 = 1000、日志写入到 1200、未压缩尾部 200 条」为例，只看六个量：目标 UUID、源游标、目标 manifest 片段、compaction_offset、enumeration_offset、缓存状态。

| 步 | 动作 | 目标 UUID | 源游标 | 复制片段 | 两个位点 | 缓存 |
|---|---|---|---|---|---|---|
| 1 | handler 准入 | 未生成 | — | — | — | 未变 |
| 2 | `retryable_fork` 生成 UUID | 新建 | — | — | — | 未变 |
| 3 | `load_intrinsic_cursor` | 已定 | 1000 | — | — | 未变 |
| 4 | `wal3::copy` 从 1000 扫 | 已定 | 1000 | 尾部片段 | — | 未变 |
| 5 | `init_manifest` | 已定 | 1000 | 已上传 | — | 未变 |
| 6 | 回读目标 manifest | 已定 | 1000 | 已上传 | 1000 / 1200 | 未变 |
| 7 | 更新目标 intrinsic cursor | 已定 | 1000 | 已上传 | 1000 / 1200 | 未变 |
| 8 | sysdb 建集合与三段 | 已定 | 1000 | 已上传 | 999 / 1199 | 未变 |
| 9 | 缓存回写 | 已定 | 1000 | 已上传 | 999 / 1199 | 新集合已缓存 |

### 为什么位点要减一

第 6 步的 `cursor` 与 `max_offset` 是「下一个位置」语义：前者是已压缩游标的下一个偏移，后者是下一条要插入的偏移。sysdb 需要的是「最后一条已处理记录」语义，所以第 8 步传入的是 999 与 1199。若直接传 1000 与 1200，新集合会认为自己已经处理了一条实际上还没入库的记录，后续 append 会跳过它。

### 已压缩的 1000 条没有被复制

`copy` 从游标 1000 开始扫描，而不是从 0。源集合里已经 compaction 的部分不产生片段搬运，它的存在由目标集合的 intrinsic cursor 与 sysdb 记录的两个位点表达。这正是「比全量重灌快」的真正原因：复制代价正比于未压缩尾部，而不是集合总记录数。

### 重试时会发生什么

若第 8 步 sysdb 返回 `FailedPrecondition`，前端会用同一个 UUID 重跑 `retryable_fork`。第 3 步重新读源游标，第 4–5 步在同一目标前缀上重新 `init_manifest`。源码把 `FailedPrecondition` 与 `Unknown` 列为可重试，说明作者预期这两类错误是瞬时的；而 `AlreadyExists`、`NotFound`、`Local` 不重试，因为重放不会改变结果。`retryable_fork` 里 `CollectionUuid::new()` 在闭包外这一行，是整段重试语义的关键。

### 空尾部的零拷贝分支

若源游标已经追上写入前沿，`scan_with_cache` 返回空，`copy` 构造 `writer: "zero-copy task"` 的 manifest，不上传任何片段。此时 `cursor == max_offset`，`mark_dirty` 的条件不成立，两个返回位点相等。sysdb 建出的集合从一开始就处于「已压缩到当前位点」状态，后续写入走正常 append 路径。

## 关键取舍

### 取舍一：复制日志而不是克隆段文件

分叉走的是「复制未压缩日志 + 用位点声明已压缩部分」这条路，而不是把源集合的段与索引文件整体克隆。好处是复制代价只与未压缩尾部成正比，且目标集合立刻拥有独立的日志前缀。代价是实现复杂：`wal3::copy` 要重建 manifest 的 setsum、位点与编号，还要处理空分支与短读。

### 取舍二：目标 UUID 在重试单元外生成

把 `CollectionUuid::new()` 放在 `retryable_fork` 调用之前，换来重试不会创建多个目标集合。代价是若 `fork_logs` 已经成功但 `fork_collection` 永久失败，目标前缀会留下一个没有对应 sysdb 记录的孤立 manifest——源码没有清理它的逻辑，重试只会覆盖同一个前缀。

### 取舍三：拒绝多区域库

`reject_topology_database_operation` 在入口就挡住多区域库，避免进入一条 log service 未必能正确复制的路径。代价是功能覆盖不完整——多区域用户无法分叉。这个取舍用「明确不支持」换掉了「在不同后端上行为不一致」。

### 取舍四：CMEK 从源 schema 继承

加密密钥由门面从源集合 schema 里取出并透传，调用方不参与。好处是分叉不会因忘记传密钥而产生一个加密配置不一致的副本。代价是 `ForkLogsRequest` 的 CMEK 字段变成可选，log service 要处理 `None` 与非法 CMEK 两种输入。

### 取舍五：只重试 FailedPrecondition 与 Unknown

`AlreadyExists` 与 `NotFound` 是确定性失败，重试没有意义；`Local` 是后端能力缺失，同样不会因重试改变。把重试范围收窄到瞬时错误，避免了重试放大副作用。代价是某些被错误分类的瞬时错误（比如被映射成 Internal 的段转换失败）不会被重试。

## 边界与常见误解

- **分叉不是完全零拷贝。** 有未压缩片段时 `wal3::copy` 会 `read_parquet` 后再 `upload_parquet`，只有空片段分支才是真正的零拷贝。
- **已压缩部分不参与复制。** `copy` 从 intrinsic cursor 开始扫描，历史压缩结果靠位点继承，不搬运段文件。
- **目标 UUID 由前端生成。** `CollectionUuid::new()` 在 `retryable_fork` 之前调用，不在请求体里。
- **请求体只有 `new_name`。** 源集合 ID、租户、库都来自 URL 路径；目标名字由 payload 提供。
- **`ForkLogsResponse` 的位点已经减一。** `compaction_offset = cursor - 1`，`enumeration_offset = max_offset - 1`，都是「最后一条」语义。
- **多区域库不能分叉。** `reject_topology_database_operation` 返回 `InvalidArgument`，请求到不了门面。
- **本地 chroma 不支持分叉。** `Log::fork_logs` 对 `Sqlite` 与 `InMemory` 都返回 `ForkCollectionError::Local`（`Unimplemented`）。
- **CMEK 来自源集合 schema。** 不在请求体里，由门面从 `schema.cmek` 提取并透传。
- **重试不换 UUID。** 闭包克隆同一个 request，目标前缀在重试间保持一致。
- **`AlreadyExists` 不重试。** 它是确定性失败，`.when(...)` 只覆盖 `FailedPrecondition` 与 `Unknown`。
- **`DuplicateSegment` 是本地判定。** sysdb 响应按 scope 收进 HashMap 后数量减少即报，不是下游返回的错误码。
- **schema 和解是最后一道。** `reconcile_schema_for_read()` 失败会把整个分叉标成 `InvalidSchema`，即使日志与段都已建立。
- **缓存回写发生在 metering 之前。** `set_collection_with_segments` 先执行，随后才提交 `MeterEvent::CollectionFork`。
- **空 manifest 也要自洽。** `initial_offset` 有值而 `initial_seq_no` 为 `None` 会被当成内部错误。即使一个片段都没有，写入位点与编号起点也必须成对存在，否则下一次 append 无法确定该从哪个序号开始。
- **`short_read` 在无限扫描里是错误。** `copy` 用 `Limits::UNLIMITED` 扫描时若 `short_read` 为真，说明源 manifest 不一致，直接返回内部错误而不是悄悄做部分复制。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/frontend/src/server.rs` | `fork_collection`、`reject_topology_database_operation` | 三条 HTTP 准入步骤与多区域库拒绝 |
| `rust/api-types/src/fork.rs` | `ForkCollectionPayload` | 只有 `new_name` 的请求体 |
| `rust/types/src/api_types.rs` | `ForkCollectionRequest`、`ForkLogsResponse`、`ForkCollectionError` | 内部请求、双位点响应与错误码映射 |
| `rust/frontend/src/impls/service_based_frontend.rs` | `retryable_fork`、`fork_collection` | UUID 生成、两步外部调用与重试策略 |
| `rust/log/src/log.rs` | `fork_logs` | 按日志后端分派，本地实现返回 Local |
| `rust/log-service/src/lib.rs` | `fork_logs`、`FactoryCreationContext`、`fork_to_target` | 游标读取、后端屏蔽与位点校验 |
| `rust/wal3/src/copy.rs` | `copy` | 逐片段复制与两条 manifest 构造分支 |
| `rust/sysdb/src/sysdb.rs` | `fork_collection` | 用两个位点建立集合与三段 |
| `idl/chromadb/proto/logservice.proto` | `ForkLogsRequest`、`ForkLogsResponse` | 跨服务复制的线协议 |

## 参考

- [Chroma 官方仓库：frontend fork 实现](https://github.com/chroma-core/chroma/tree/main/rust/frontend/src)：fork handler、重试包装与缓存回写的出处。
- [Chroma 官方仓库：log service fork_logs](https://github.com/chroma-core/chroma/tree/main/rust/log-service/src)：游标读取、复制编排与位点校验。
- [Chroma 官方仓库：wal3 日志复制](https://github.com/chroma-core/chroma/tree/main/rust/wal3/src)：`copy` 的片段搬运与 manifest 初始化。
- [Chroma 官方文档：集合分叉](https://docs.trychroma.com/)：面向用户的 fork_collection 使用说明。

## 与主核 / AI 的关系

**其一，复制未压缩日志而非克隆存储文件。** 主核的分支通常复制页文件或用写时复制快照；Chroma 选择复制日志尾部加位点继承，把代价绑定到「离最近压缩点有多远」。对 agent 系统而言，分叉长跑任务时应复制增量事件流，而不是整体状态快照。

**其二，跨服务操作要靠固定标识符换取幂等。** 目标 UUID 在重试单元外生成，让 `fork_logs` 与 `fork_collection` 两步共享同一身份。agent 的多工具编排同样需要预先生成关联 ID，否则重试会创建重复资源。

**其三，位点要表达「最后一条」而不是「下一条」。** 两个响应位点都减一，是因为下游消费的是「已处理到哪」语义。把「下一条位置」直接外泄是典型的差一错误来源，agent 工具返回的游标应明确属于哪一种。

**其四，能力边界要在入口就拒绝。** 多区域库与本地后端都在进入昂贵路径前返回明确错误码，而不是跑到一半失败。给 agent 的工具接口应把「不支持」前置到参数校验阶段。

**其五，零拷贝要诚实标注。** 源码把真正空片段的分支叫 `"zero-copy task"`，有片段的叫 `"copy task"`。这种命名诚实性值得 agent 系统借鉴：对外宣称「瞬间分叉」时，应当同时说明代价来自哪段未压缩日志，否则调用方无法预估成本。
