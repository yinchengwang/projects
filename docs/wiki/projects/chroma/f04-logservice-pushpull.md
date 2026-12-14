---
project: chroma
feature: logservice-pushpull
title: LogService PushLogs 与 PullLogs 接口
page_type: feature
schema_version: 2
refs:
  - path: rust/log-service/src/lib.rs
    symbols: [LogServer, push_logs, pull_logs, read_fragments, create_conditional_write_request, ensure_write_mode, check_for_backpressure]
  - path: idl/chromadb/proto/logservice.proto
    symbols: [PushLogsRequest, PullLogsRequest, PushLogsCondition, LogRecord, LogService]
  - path: rust/wal3/src/lib.rs
    symbols: [AppendOptions, with_admission_predicate, with_required_fragment_start]
  - path: rust/log/src/grpc_log.rs
    symbols: [push_logs, backoff_reason_from_status, GrpcLog]
  - path: rust/log/src/log.rs
    symbols: [Log, push_logs, read]
---

# LogService PushLogs 与 PullLogs 接口

## 先讲个场景

你在一台机器上跑 chroma 的 frontend，在另一台机器上跑 LogService。前端调 `add` 时并不写本地磁盘，而是把一批 `OperationRecord` 通过 gRPC 发给 LogService 的 `PushLogs`；compactor 或查询 worker 再把记录通过 `PullLogs` 拉回来。写入进程和读取进程是两个完全独立的进程，它们之间唯一的约定就是 `idl/chromadb/proto/logservice.proto` 里的那几个消息和位点字段。

于是有三个问题必须回答清楚。

**第一，写入方怎么知道写成功了。** `PushLogsResponse` 里有一个 `record_count`、一个 `log_is_sealed`，以及一个可选的 `first_inserted_record_offset`。最后一个字段在源码里有个诚实的注释：如果追加成功但争用让服务无法确定确切起始位点，这个字段就是空的。也就是说"写成功"和"知道写到了第几条"是两件事。

**第二，读取方怎么保证不漏、不重、不读到被清理的记录。** `PullLogsRequest` 带 `start_from_offset`、`batch_size`、`end_timestamp`。服务端扫描 fragment 之后会逐个比对偏移：小于 start 或大于等于 `start + batch_size` 的跳过；最后还要检查"记录数恰好等于 batch_size，且第一条的 offset 恰好等于 start"，否则返回 `purged_logs_status()`——一个带 `PULL_LOGS_REASON_PURGED` 元数据、消息为 "Some entries have been purged" 的 NotFound。

**第三，两个进程并发写同一集合时靠什么不互相覆盖。** 答案在 `PushLogsCondition`：`observed_log_offset` 与 `read_ids`。条件写会在服务端重新校验从观测位点起的日志尾部，用 `AppendOptions` 的 `admission_predicate` 拒绝与 read_ids/write_ids 冲突的在途写入。冲突返回 `Aborted`，并带固定的冲突消息。

这一页把这两条 gRPC 接口的字段、校验、位点对齐与缓存下沉一次讲清楚。

## 一句话职责

`LogService` 的 `PushLogs` / `PullLogs` 把"追加一批记录"与"从某个位点拉一批记录"定义成跨进程的 gRPC 契约：写入方只交出 `collection_id`、`database_name`、`records` 和可选的加密键与条件，读取方只交出起点与批大小，位点（`log_offset`）是双方唯一的对齐坐标。

## 机制是什么

### 它解决什么

**一、把存储位置从调用方手里拿走。** `PushLogsRequest` 只有逻辑字段，没有对象存储路径。LogService 收到后用 `collection_id.storage_prefix_for_log()` 算出前缀，用 `open_logs.get_or_create_state(key)` 拿到该集合的日志状态，再由 `get_log_from_handle` 决定用 S3 后端还是 Spanner 复制后端。调用方甚至不需要知道底层是 wal3 的哪个 fragment。

**二、把位点做成可对齐的整数。** `LogRecord` 只有一个 `log_offset: int64` 和一个 `OperationRecord record`。每条记录都带自己的绝对偏移，`PullLogsResponse.records[0].log_offset` 就是下一次请求的 `start_from_offset` 应该匹配的值。proto 注释明确写着这个约定。compactor 把日志位点写回集合的 `log_position`，frontend 侦察位点、worker 从 `log_position + 1` 开始拉，整条链路都靠这个整数串起来。

**三、把"条件写"放进契约而不是调用方约定。** `PushLogsCondition` 是 `PushLogsRequest` 的一个 optional 字段，注释写得很清楚："当它存在时，服务只在提交时条件仍成立时才追加记录"。`observed_log_offset` 是调用方读快照看到的位点上界，`read_ids` 是那次读看到的 id；服务检查从该位点起的记录是否冲突。这个设计让 frontend 侧铸造的 `OccReadToken` 能一路翻译成写侧的条件，而不需要两阶段锁。

### 它不解决什么

**不负责前端鉴权与配额。** proto 里没有 token 字段，LogService 也不做租户级准入；`database_name` 只用来解析 topology 与存储前缀，不是鉴权凭据。

**不保证"写入即能对端立刻读到"。** 追加写进 wal3 fragment 后有一个发布与缓存刷新的过程；`PushLogs` 成功后会把 `manifest_and_witness` 写进缓存（如果配了 cache），但这是加速而非强同步保证。

**不做压缩。** `PullLogs` 读到的是尚未 compaction 的日志；压缩由 `GetAllCollectionInfoToCompact` / `GarbageCollectPhase2` 等另一组 rpc 负责。日志被清理后，`PullLogs` 会用 purged 错误明确告诉调用方，而不是静默返回空。

### 上下游是谁

- **写入方**：frontend 的 `Log::Grpc` 分支把 `PushLogsRequest` 发给 LogService；`GrpcLog::push_logs` 会按 `backoff_reason_from_status` 把 tonic 状态的 metadata 解析成 compaction / contention 等 backoff reason。
- **读取方**：worker 的 `FetchLogOperator` 通过 `Log::read` → `GrpcLog::read` 发 `PullLogsRequest`；compactor 也用同一接口。
- **存储**：`wal3` 的 `LogWriter`/`LogReader`、`AppendOptions`、`ManifestAndWitness`，以及对象存储上的 parquet fragment。
- **proto 定义**：`idl/chromadb/proto/logservice.proto` 里的 `service LogService`，除这两个接口外还定义了 ScoutLogs、ForkLogs、PurgeDirty 等一组维护接口。

## 数据结构长什么样

### PushLogsRequest 的五个字段

```proto
message PushLogsRequest {
  string collection_id = 1;
  string database_name = 5;
  repeated OperationRecord records = 2;
  optional Cmek cmek = 3;
  optional PushLogsCondition condition = 4;
}
```

`collection_id` 与 `database_name` 是定位信息，`records` 是载荷，`cmek` 是客户自管密钥（当前只有一个 `gcp` 字段），`condition` 是可选的乐观并发保护。字段编号不连续（1、5、2、3、4），说明 `database_name` 是后加的字段——这在 proto 演进里是正常做法，旧客户端不填也能兼容。

`PushLogsCondition` 只有两个字段：`int64 observed_log_offset = 1` 与 `repeated string read_ids = 2`。服务端 `create_conditional_write_request` 会校验 offset 非负、read_ids 与每条 record 的 id 都不能为空，然后把 read_ids 与 write_ids 合并成 `conflict_ids`。

### PullLogsRequest 与 LogRecord

```proto
message PullLogsRequest {
  string collection_id = 1;
  string database_name = 5;
  int64 start_from_offset = 2;
  int32 batch_size = 3;
  int64 end_timestamp = 4;
}
message LogRecord {
  int64 log_offset = 1;
  OperationRecord record = 2;
}
```

`PullLogsRequest` 里真正决定读哪段的是 `start_from_offset` 与 `batch_size`；`end_timestamp` 在当前实现里不参与 `read_fragments` 的窗口计算。响应的 `PullLogsResponse` 只有一个 `repeated LogRecord records`。注意请求和响应都不带 next token——位点就藏在每条 `LogRecord` 的 `log_offset` 里。

<figure class="wiki-viz" data-viz="chroma-lsp-matrix-grid" data-kind="matrix-grid" data-title="PushLogsRequest、PullLogsRequest 与 PushLogsCondition 各字段的判定格子：哪些输入被接受，哪些触发 invalid_argument"></figure>

### PushLogsResponse 的三个字段

`record_count` 是本批写入的记录数，直接来自编码后的 `messages.len()`。`log_is_sealed` 在当前实现里恒为 `false`——服务端构造响应时写死，而不是从日志状态读； sealing 是另一条 rpc 的事。`first_inserted_record_offset` 是可选的，条件写时从 append 返回的 `offset.offset()` 转 i64，超范围报 internal；非条件写时若遭遇 `LogContentionDurable` 则为 `None`。

### Cmek 与 LogService 的其他消息

proto 里还定义了 `ScoutLogsRequest/Response`（返回 `first_uninserted_record_offset` 与 `first_uncompacted_record_offset`）、`ForkLogsRequest/Response`、`LogFragmentPointer`、`PurgeFromCacheRequest` 等一整套维护消息。`LogFragmentPointer` 尤其关键：它带 `path`、`start_offset`、`limit_offset`、`num_bytes`、`storage_prefix`、`absolute_offsets` 六个字段，是查询节点直读对象存储 fragment 的凭证——这条路径由 `ScoutLogFragments` rpc 提供。

### 三个辅助结构与两个元数据键

服务端的条件写判定围绕一个私有结构展开：

```rust
struct ConditionalWriteRequest {
    observed_log_offset: u64,
    read_ids: HashSet<Arc<str>>,
    write_ids: HashSet<Arc<str>>,
    conflict_ids: HashSet<Arc<str>>,
}
```

`observed_log_offset` 是 u64（proto 里是 int64，负值在入口被拒），`read_ids` 来自 condition，`write_ids` 来自本批记录，`conflict_ids` 是前两者的并集。这个结构不出现在 proto 里，只在 LogService 进程内部流转。

读 fragment 时的窗口由 `Limits { max_files, max_bytes, max_records }` 描述。`read_fragments_via_cache` 与 `read_fragments_via_log_reader` 都用同一组值：`max_files = batch_size + 1`、`max_bytes = None`、`max_records = batch_size`。`max_files` 比 `max_records` 多一是为了容纳"记录刚好跨在两个 fragment 边界上"的情况。位点本身用 `LogPosition::from_offset(u64)` 构造，是 wal3 里的新类型包装，避免裸整数被误用。

状态码之外的信息靠两个 gRPC metadata 键传递：`backoff-reason`（值有 `batching` / `contention` / `compaction`）与 `pull-logs-reason`（当前值只有 `purged`）。默认值常量 `DEFAULT_CONDITIONAL_PUSH_MAX_RETRIES = 3` 是条件写重试循环的上限兜底。这三个常量都不在 proto 里——客户端必须与服务约定好这些字符串，否则只能看到裸的 ResourceExhausted 与 NotFound。

`backoff-reason` 由 `status_with_backoff_reason` 写入，代码用 `expect("valid ascii metadata value")` 保证 reason 是合法 ASCII；客户端 `backoff_reason_from_status` 反过来读它。`pull-logs-reason` 只在 purged 错误里出现，测试 `purged_logs_status_has_reason_metadata` 专门守着这两个常量。把细粒度原因放在 metadata 而不是新错误码里，让 gRPC 状态码保持粗粒度。

### 枚举式消息全景

proto 的 `LogService` 一共声明了 16 个 rpc。除 PushLogs/PullLogs 外，大致分三类：位点类（`ScoutLogs`、`UpdateCollectionLogOffset`、`RollbackCollectionLogOffset`）、复制与分叉类（`ForkLogs`、`MigrateLog`、`SealLog`）、维护类（`PurgeDirtyForCollection`、`InspectDirtyLog`、`InspectLogState`、`ScrubLog`、`GarbageCollectPhase2`、`PurgeFromCache`、`ScoutLogFragments`、`GetAllCollectionInfoToCompact`）。注释还标了路由约束：`InspectDirtyLog`、`MigrateLog`、`ScrubLog`、`GarbageCollectPhase2` 必须路由到 rust 日志服务，`SealLog` 必须路由到 go 日志服务。PushLogs/PullLogs 是这套接口面里最基础的一对，其余接口都围绕它们产出的位点工作。

## 怎么实现的

### PushLogs：入口校验

`LogServer::push_logs` 的第一步是 `ensure_write_mode()`：如果 `dirty_log` 不存在（"read-only because no dirty log"）或配置标记只读，返回 `PermissionDenied`，注释强调生产环境不该发生，但"拒绝写入好于静默写入一笔不会被计费或压缩的数据"。随后解析 `collection_id`（非法 UUID → invalid_argument）、`database_name`（不足长度 → invalid_argument）、topology（非法 → invalid_argument）。批大小有两道校验：记录数超过 `i32::MAX` 报 "Too many records"，为零报 "Too few records"。

接着是 `create_conditional_write_request`：没有 condition 时返回 `None`；有时校验 `observed_log_offset >= 0` 与所有 id 非空，构造 `ConditionalWriteRequest { observed_log_offset, read_ids, write_ids, conflict_ids }`。如果带条件，`conditional_write_requests` 计数器加一，并打一条 debug 日志。

### 背压与 CMEK

在真正写之前调 `check_for_backpressure(collection_id)`：它从 `backpressure` 集合里取快照，若该集合在内则 `revalidate_backpressure` 复查，仍需要压缩就返回带 `compaction` backoff reason 的 `ResourceExhausted`，消息是 "log needs compaction; too full"。这个 reason 会被 frontend 的 `GrpcLog` 解析成重试信号——写路径的背压与重试就是这样跨进程对齐的。

CMEK 从 `push_logs.cmek.map(Cmek::try_from).transpose()` 得来，转换失败报 invalid_argument。随后算出存储前缀、拿 `LogKey { collection_id }` 对应的 handle、构造 `MarkDirty` 与 snapshot cache，调 `get_log_from_handle` 生成实际的 `LogWriter`。若返回 `UninitializedLog`，映射成 NotFound（"collection not found"）；其他错误经 `status_from_chroma_error` 转成 gRPC 状态。

### 条件写的串行校验—追加循环

`push_logs` 把每条 `OperationRecord` 用 `record.encode(&mut buf)` 编码成字节，算出 `record_count` 与 `message_bytes`。条件写分支里有一个重试循环，上限是 `config.conditional_push_retry_attempts()`：

1. 对非 topology（纯 S3）日志，先 `acquire_fragment_pin(message_bytes)` 占住一个 fragment 槽位，并记录等待与持有时长到 OTel 指标；争用且未到上限时重试。
2. `validate_committed_log_for_conditional_write` 从 `validation_start`（初值是 `LogPosition::from_offset(observed_log_offset)`）开始校验已提交日志尾部，返回 `validated_tail`。
3. 构造 `AppendOptions`，挂上 `admission_predicate` 与 `with_required_fragment_start(validated_tail)`；前者用 `conflict_ids` 的字节集检查在途 append 的 metadata，命中就返回 false；后者要求 fragment 必须从这个位置开始。
4. `append_many_with_options(messages.clone(), Some(append_options), fragment_pin)`。成功记录 offset 并跳出；`LogContentionDurable` 记为"成功但无位点"并跳出；`AdmissionRejected` 返回 `Aborted(CONDITIONAL_WRITE_CONFLICT_MESSAGE)`；`LogContentionRetry` 且未到上限时把 `validation_start` 更新为 `validated_tail` 再试；其他错误经 `push_append_error_to_status` 转换。

非条件写分支简单得多：只构造带 `write_id_metadata` 的 `AppendOptions`，一次 `append_many_with_options`，`LogContentionDurable` 同样视为成功但无位点。

### backoff reason 如何跨越进程

`push_append_error_to_status` 把 wal3 的 `Backoff` 映射成带 `"batching"` reason 的 `ResourceExhausted`，把 `LogContentionRetry` 映射成带 `"contention"` reason 的 `ResourceExhausted`，其余按 error code 转。加上前面的 `"compaction"` reason，一共三种 backoff。客户端 `backoff_reason_from_status` 从 status metadata 里读出 reason：匹配到 compaction 时是 `BackoffCompaction`，其他 reason 是 `Backoff`，没有 reason 则原样成错误。frontend 的 `add` 只对 `PushLogsError::Backoff` 重试——注意 `BackoffCompaction` 不在其中，这是源码里的实际分支。

### PullLogs：先找 fragment，再读记录

`LogServer::pull_logs` 解析 collection_id、database_name、topology 后打一条 info 日志（含 start_from_offset 与 batch_size）。`read_fragments` 有两条路径：先试 `read_fragments_via_cache`，拿不到就走 `read_fragments_via_log_reader`。前者用 `cache_key_for_manifest_and_etag(collection_id)` 从持久缓存里取 `ManifestAndWitness`，用 `scan_from_manifest(manifest, LogPosition::from_offset(start), Limits { max_files: batch_size+1, max_bytes: None, max_records: batch_size })` 扫出 fragment 列表。后者构造 `LogReader`，对 topology 日志先试 `scan_partial`，失败再读 manifest 走 `scan_from_manifest`，并把结果写回缓存。两条路径用同一个 `Limits`，说明"最多读 batch_size 条、最多 batch_size+1 个文件"是统一约束。

拿到 fragment 列表后，每个 fragment 起一个 future：`make_log_reader(...)` → `read_fragment_record_bytes(...)`，用 `try_join_all` 并发读取。随后按 offset 窗口过滤（`offset < start` 或 `offset >= start + batch_size` 都跳过），凑够 `batch_size` 就停，把每条字节用 `OperationRecord::decode` 解成 proto。`decode` 失败报 `Status::data_loss`。

### 位点的严格校验

读完后的检查是这套接口最关键的一段：如果 `records.len() != batch_size`，或者（非空且）第一条的 `log_offset != start_from_offset`，就返回 `purged_logs_status()`。这条规则意味着 PullLogs 不是"能读多少读多少"，而是"要么给满一整批且从起点开始，要么明确报 purged"。调用方因此不会拿到一个看似正常、实则中间缺了一段的结果。`UninitializedLog` 错误在 fragment 读取阶段被当成空列表处理，不报错。

### 响应与 manifest 缓存刷新

`push_logs` 成功后如果配了 cache，会把 `log.manifest_and_witness()` 序列化后写入 `cache_key_for_manifest_and_etag` 对应的键。这样下一次 `read_fragments_via_cache` 能直接命中，省掉一次 manifest 读取。这是一种"写路径顺手更新读缓存"的设计，但不提供跨进程一致性保证——另一个进程的 PullLogs 可能仍走 log reader 路径。

## 一次操作里数据怎么变

一次条件写加一次拉取的完整轨迹：

1. frontend 的 `add` 调 `Log::push_logs` → `GrpcLog::push_logs`，构造 `PushLogsRequest`，其中 `condition` 来自 OCC 读令牌翻译出的 `PushLogsCondition`。
2. LogService 的 `push_logs` 过 `ensure_write_mode`、解析 id、校验批大小、调 `create_conditional_write_request` 构造 `conflict_ids`。
3. `check_for_backpressure` 确认集合不需要压缩；CMEK 转换；`get_log_from_handle` 拿到 writer。
4. 记录编码成字节，进入条件写循环：`acquire_fragment_pin` → `validate_committed_log_for_conditional_write` → `AppendOptions.with_admission_predicate(...).with_required_fragment_start(validated_tail)` → `append_many_with_options`。
5. 成功拿到 `offset`，转成 `first_inserted_record_offset`；manifest 与 witness 写进缓存；返回 `PushLogsResponse`。
6. 稍后 worker 的 `FetchLogOperator` 发 `PullLogsRequest { start_from_offset: 42, batch_size: 100, ... }`。
7. `read_fragments` 先查缓存的 manifest，`scan_from_manifest` 圈出覆盖 [42, 142) 的 fragment，用 `Limits { max_files: 101, max_records: 100 }` 限制。
8. 每个 fragment 的字节并发读出，按 offset 窗口过滤、解码；得到恰好 100 条且首条 offset 为 42，返回 `PullLogsResponse { records }`。
9. 若中间有记录被 GC 清掉，校验失败，返回带 purged reason 的 NotFound；worker 侧据此判定读快照已不可重放。

跨进程对齐靠的就是第 5 步的 offset 与第 7 步的 start：前者是写方的终点，后者是读方的起点。

如果同一批写被并发重试两次，第二次的 `condition.observed_log_offset` 还是旧值。`validate_committed_log_for_conditional_write` 会从该位点重扫已提交日志，`AdmissionPredicate` 又会检查在途 append 的 metadata 是否含相同的 id；两者任一命中就把这次写判为冲突，返回 `Aborted(CONDITIONAL_WRITE_CONFLICT_MESSAGE)`。调用方拿到这个错误后应该重新读、重新铸造令牌，而不是简单重推原请求——frontend 侧的条件事务入口正是按这个语义设计的。

读取侧的另一条支路是直接拿 fragment 指针：查询节点调 `ScoutLogFragments` 得到 `first_uninserted_record_offset` 与一组 `LogFragmentPointer`，自己按 `path`/`storage_prefix` 去对象存储读 parquet，不必经过 PullLogs 的逐条解码。两条支路并存——PullLogs 提供"给我解码好的记录"，ScoutLogFragments 提供"给我文件位置，我自己读"。这点在 f03 的 worker 查询里也有体现：`FragmentFetcher` 就是后一条支路的客户端实现。

值得注意的是位点在这两条支路上的语义差别。PullLogs 的起点是 `start_from_offset: int64`，服务端用它构造 `LogPosition::from_offset` 扫 manifest；ScoutLogFragments 的起点是 `start_from_offset: uint64`，返回一个 `first_uninserted_record_offset: uint64` 和指针列表。前者面向"给我解码好的记录"，后者面向"给我文件位置，我自己读"。compactor 与 worker 可以按数据规模选路：小批量用 PullLogs 省去自己解析 parquet 的开销，大批量用 fragment 指针绕过服务端逐条解码与严格批次校验，代价是要自己处理位点与偏移换算。

<figure class="wiki-viz" data-viz="chroma-lsp-cache-hierarchy" data-kind="cache-hierarchy" data-title="从内存 manifest 缓存到对象存储 parquet fragment 的逐级下沉：PullLogs 如何选读路径"></figure>

<figure class="wiki-viz" data-viz="chroma-lsp-timeline-gantt" data-kind="timeline-gantt" data-title="条件写内部的 pin 占有、日志校验与 append 在时间轴上的重叠，以及它与 PullLogs 的先后"></figure>

## 关键取舍

**PullLogs 宁可报 purged 也不返回部分结果。** 严格的"满批且起点匹配"校验牺牲了可用性——少一条记录就整批失败，但换来了"读到的每一批都连续"的强保证，让位点可以安全地串成分页游标。

**条件写用 fragment pin 串行化，而不是全局锁。** S3 日志在校验前 `acquire_fragment_pin`，把在途 append 固定到同一个 fragment；topology 日志靠 Spanner 串行化，不需要 pin。两套机制共用一个重试循环。

**缓存是加速而非一致性层。** 写路径顺手刷新 manifest 缓存，读路径优先查缓存，但缓存 miss 或过期都会回落到 log reader 重新读 manifest。这是典型的读穿缓存形态。

**backoff reason 用 metadata 传递。** gRPC 状态码只有 `ResourceExhausted`，细分的 compaction / contention / batching 放在 metadata 里。客户端必须主动解析 metadata 才能区分原因，否则只知道"被限流了"。

## 边界与常见误解

- **`log_is_sealed` 恒为 false。** 源码里响应构造时写死 false，它不是从日志状态读出来的；判断日志是否封存要看 `ScoutLogsResponse.is_sealed`。
- **`first_inserted_record_offset` 可以为空。** 条件写遭遇 `LogContentionDurable`、或非条件写争用时，追加成功但服务无法确定起始位点，该字段是 `None`；调用方不能假设它总在。
- **`PullLogs` 的 `end_timestamp` 当前不参与读窗口。** 真正决定范围的是 `start_from_offset` 与 `batch_size`；源码里 `read_fragments` 只按位点与 limits 计算。
- **`UninitializedLog` 在 PullLogs 里是空列表，在 PushLogs 里是 NotFound。** 两种接口对同一个错误的映射不同，别按一种推断另一种。
- **三种 backoff reason 只有一种触发 frontend 重试。** `add` 的 `.when` 只认 `PushLogsError::Backoff`；`BackoffCompaction` 与 `Grpc(status)` 的普通错误都不重试。
- **条件写重试上限默认是 3。** `DEFAULT_CONDITIONAL_PUSH_MAX_RETRIES = 3` 是兜底值，实际用 `config.conditional_push_retry_attempts()`；重试时 `validation_start` 会被更新成上一次的 `validated_tail`，不是简单重复同一段校验。
- **S3 与 topology 日志走两套串行化。** 纯 S3 日志在校验前 `acquire_fragment_pin`，topology（Spanner）日志跳过 pin（`topology_name.is_none()` 为假），靠 Spanner 串行化条件写。
- **`PullLogs` 不提供 next token。** 分页游标藏在 `LogRecord.log_offset` 里，调用方要自己取最后一条的 offset 加一作为下一次起点。
- **`LogService` 里不是所有 rpc 都能落在任意服务上。** proto 注释明确写了 `SealLog` 必须路由到 go 日志服务，`MigrateLog` / `ScrubLog` / `GarbageCollectPhase2` 必须路由到 rust 日志服务；部署时配错路由会得到错误的结果。

## 源码落点

| 文件 | 符号 | 作用 |
|---|---|---|
| `idl/chromadb/proto/logservice.proto` | `PushLogsRequest`、`PullLogsRequest`、`PushLogsCondition`、`LogService` | gRPC 契约定义 |
| `rust/log-service/src/lib.rs` | `LogServer`、`push_logs`、`pull_logs` | 服务端实现 |
| `rust/wal3/src/lib.rs` | `AppendOptions` | 条件写的准入谓词与 fragment 起点约束 |
| `rust/log/src/grpc_log.rs` | `GrpcLog`、`backoff_reason_from_status` | 客户端封装与 backoff 解析 |

## 参考

- [Chroma 官方仓库（LogService proto）](https://github.com/chroma-core/chroma/blob/main/idl/chromadb/proto/logservice.proto)
- [Chroma 官方文档：架构总览](https://docs.trychroma.com/docs/overview/introduction)

## 与主核 / AI 的关系

**位点即游标的设计值得借鉴。** PushLogs 返回起始位点、PullLogs 用位点作起点，双方不需要共享会话状态就能对齐。agent 在跨进程传递流式结果时，同样应该把"续读坐标"放进数据本身，而不是靠调用方记忆会话。

**严格校验换强保证的取舍。** PullLogs 宁可报 purged 也不给半批数据，这与主核里"校验失败就整批拒绝"的条件写哲学一致。对 agent 来说，一个"要么完整要么明确失败"的接口，比一个"总是返回点什么但可能缺数据"的接口更好编排——后者会让错误在下游静默累积。
