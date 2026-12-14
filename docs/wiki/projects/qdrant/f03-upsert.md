---
project: qdrant
feature: upsert
title: Upsert 点写入：整点替换、WAL 落盘与段内三份结构
page_type: feature
schema_version: 2
refs:
  - path: lib/collection/src/shards/local_shard/shard_ops.rs
    symbols: [SubmitOutcome, submit_update, append_and_dispatch]
  - path: lib/collection/src/shards/local_shard/mod.rs
    symbols: [CollectionUpdater, read_range]
  - path: lib/collection/src/collection_manager/collection_updater.rs
    symbols: [CollectionUpdater, update, replay, apply, handle_update_result]
  - path: lib/shard/src/update/points/upsert.rs
    symbols: [upsert_points, upsert_points_impl, PointToUpsert, PointParts, UPDATE_OP_CHUNK_SIZE]
  - path: lib/shard/src/segment_holder/mod.rs
    symbols: [apply_points, apply_points_with_conditional_replace, find_points_to_update_and_delete]
  - path: lib/segment/src/segment/segment_ops.rs
    symbols: [write_point_parts, replace_all_vectors, clone_and_mutate_point]
  - path: lib/segment/src/segment/entry.rs
    symbols: [upsert_point, upsert_moved_point, handle_point_mutate]
  - path: lib/segment/src/common/mod.rs
    symbols: [check_named_vectors, check_vector_against_config]
---

# Upsert 点写入：整点替换、WAL 落盘与段内三份结构

## 先讲个场景

你调一次 REST 的 `PUT /collections/docs/points?wait=true`，body 里是一个点：`id = 42`，两路向量 `text` 与 `image`，一份 payload 带 `title`、`year`、`tags`。这个 id 之前已经写过一次——那次的 payload 里还有 `author` 字段，向量也还是旧模型的输出。你这次没写 `author`，也没打算保留它。

你期待的行为是「这个点整体变成我这次给的样子」：旧 `author` 消失，两路向量被新值顶替，payload 索引里属于这个点的旧词条被撤掉、新词条被登记。但你心里有几个没底的问题。第一，这次写入到底先落到哪里——是先改段内的数据，还是先写一份日志？如果写入进行到一半进程崩了，重启后这个点是新的、旧的，还是两截混合？第二，段的内部行号（external id 到 internal id 的映射）在覆盖时会变吗？如果变了，旧的 payload 索引条目会不会还挂在老行号上、被谁清掉？第三，如果你传的向量维度不对，这个点是完全不进库，还是先写进 WAL 再在段里报错——后者会留下一条永远回放失败的日志。

这三个问题分别落在三条链上：**WAL 先于段**、**整点替换的三份结构**、**校验失败不进日志**。这一页就沿着一次 Upsert 从 API 入口走到段内的顺序，把每一步的状态变化和一个崩溃恢复的反例讲清楚。

## 一句话职责

Upsert 是 qdrant 的整点写入原语：一次调用带 `id`、一组向量和一份 payload；重复 id 时旧点的向量、payload、索引全部被新值替换，不留新旧混杂。写入先在 `LocalShard::append_and_dispatch` 里拿到一个 WAL 序号并落盘，再由 update worker 把同一条操作应用到段；段内通过 `upsert_moved_point` 一次写三份结构（向量槽、payload、id 映射），最后把点版本戳抬到该操作序号，低于它的重放操作会被版本检查跳过。

## 机制是什么

### Upsert 与 SetPayload / UpdateVectors 的分工

qdrant 的点更新分成几个正交的原语，Upsert 只是其中之一。`PointOperations` 枚举里有 `UpsertPoints`、`UpsertPointsConditional`、`UpsertPointsRaw`、`DeletePoints`、`DeletePointsByFilter`、`SyncPoints` 等变体，它们都汇入 `process_point_operation` 这一个分派函数。此外还有独立的 `VectorOperations`（`update_vectors`）与 `PayloadOps`（`set_payload`、`overwrite_payload`）族。

分工的关键在「整点」两个字。Upsert 写的是**整个点**：向量、payload 一起给，未提及的向量名被删除，旧 payload 整体被换掉（`PointToUpsert` 的文档注释明写 `nothing of a previously stored point (vectors or payload) survives an upsert`）。而 `set_payload` 只改指定字段、`update_vectors` 只改指定向量名，未提及的部分原样保留。三者的语义差异不是接口风格，而是落到段内是否走同一条「一次写三份结构」的路径。

整点替换在追加型段上尤其讲究。`upsert_moved_point` 的注释解释：它等价于 `upsert_point_raw` + `update_vectors` + `set_full_payload` 三步之和，但必须**一次写完**——因为在 append-only 段上每一步都会把整点克隆到一个新的内部行号，分三次调用会产生一串立刻死掉的槽位。这是「整点替换」与「三次局部更新」在物理层面的根本区别。

### WAL 先于段：序号是崩溃恢复的锚

`LocalShard::submit_update` 先检查磁盘空间、拿 `update_lock` 读锁，然后进入 `append_and_dispatch`。这里的关键顺序是：**先 `self.wal.lock_and_write(&mut operation).await` 拿到 `operation_id`，再把 `UpdateSignal::Operation(OperationData{op_num: operation_id, ...})` 发给 update worker 的通道**。源码注释把这件事标成 `critical`：必须持有 `_wal_lock` 直到操作被送进通道，否则别的写入可能插队，导致 WAL 顺序与段内应用顺序错位。

写进 WAL 的操作在队列积压时可能**不再留在内存里**：`keep_operation_in_ram = pending_operations_count < DEFAULT_UPDATE_QUEUE_RAM_BUFFER`，超过阈值时 `operation_in_ram` 是 `None`，worker 处理时要按 `op_num` 回 WAL 读回操作内容。也就是说 WAL 不只是「崩溃后的备份」，它在高负载时就是操作的实际载体。

序号 `op_num` 是贯穿全流程的版本号。它同时是：WAL 条目的索引、发给 worker 的 `OperationData.op_num`、段内 `handle_point_version` 比较的版本、以及点映射表里 `set_internal_version` 记下的版本。崩溃恢复时 `LocalShard` 用 `wal.read_range(from..to)` 逐条读回，调 `CollectionUpdater::replay(..., op_num, operation, ...)` 重新应用——同一个操作重放两次会因为版本比较而跳过，这就是幂等性的来源。

### 段内三份结构与一次写

`write_point_parts` 是整点写入在段内的落点。它接收内部行号、操作序号、raw 向量、解码向量和 payload，做三件事：

1. 遍历 `self.vector_data` 的**每一个**具名槽：`updated_vectors.get(name)` 命中就写解码值，否则从 `raw_vectors` 找字节写，都没有就传 `None`（槽被标记删除）；每槽写完 `version_tracker.set_vector(name, op_num)`。
2. `payload_index.overwrite_payload(internal_id, payload)`——整份 payload 被换掉，字段索引随之更新。
3. `version_tracker.set_payload(op_num)`——给 payload 存储盖版本戳，保证部分快照会重新上传改动的文件。

id 映射的更新取决于写入路径。新点走 `insert_new_vectors`，它分配 `new_index = total_point_count()` 然后 `set_link(point_id, new_index)`；已存在点在普通可追加段走 `replace_all_vectors`，在原行号上就地覆盖；在追加型段（append-only）走 `clone_and_mutate_point` 系列，把整点写到新行号再 `set_link`，旧行号被自动 tombstone。**顺序上 `set_link` 永远最后**：中途失败时 id 映射还指向完好的旧点，读者不会看到一个半写的点。

### 版本戳是幂等与「最新生效」的判据

`handle_point_version` 是段内所有点级操作的统一包装。它先做版本检查：如果 `op_point_offset` 对应的点当前版本 `current_version > op_num`，直接返回 `Ok(false)` 跳过——这条分支让 WAL 重放已经应用过的操作成为空操作。检查通过后执行操作，然后 `bump_segment_version(op_num)` 把段版本抬到 `max(op_num, current)`，并对受影响的内部行号 `set_internal_version(internal_id, op_num)`。

段级操作另走 `handle_segment_version`，比较的是 `self.version` 而不是逐点版本。两条路径共用同一套「版本高者胜」的不变式：先判旧、再执行、最后抬版本。这也是 f04 里「删后重写同 id 靠高版本生效」的同一套机制——删除、重写、重放全靠这个比较来定序。

### 校验失败停在哪：不进 WAL 的那一类与进 WAL 的那一类

维度校验分两处。`lib/api/src/rest/schema.rs` 的 `validate_non_empty_dense` 拒绝长度为零的稠密向量——这类请求在 API 层就被拒，根本不会走到 WAL。非空但维度不符的向量则不同：请求可以过 API 层、写进 WAL、发给 worker，直到 `SegmentEntry::upsert_point` / `upsert_moved_point` 里的 `check_named_vectors` 才被拒，报 `WrongVectorDimension`。

这两类失败的处理后果完全不同。API 层拒绝的请求不产生 WAL 条目、不占操作序号、不留任何段内痕迹。而进入 WAL 后才在段里失败的更新，会被 `CollectionUpdater::handle_update_result` 判定：`CollectionError::is_transient()` 为真时把 `op_num` 记进 `failed_operation`，等后续成功操作修复；非 transient 的错误（例如维度错被映射成 BadInput）只记日志、不重试、也不污染段。恢复时 `LocalShard` 对 `ServiceError` / `OutOfMemory` 会直接中止，对 `is_missing_point()` 类的错误只统计跳过——这些是重放起点早于某些段持久化状态时的预期缺失。

<figure class="wiki-viz" data-viz="qdrant-upsert-wal-roundtrip" data-kind="sequence-diagram" data-title="一次 Upsert 从请求经 WAL 到 update worker 再进段的往返：序号在哪产生、三段结构在哪更新"></figure>

## 数据结构长什么样

### 操作的数据形态：从 API 到 WAL

一条 Upsert 在链路上换过几次形态。API 层的 `UpsertPoints` 请求携带 `Vec<PointStruct>`；进入 collection 后被转成 `PointOperations::UpsertPoints(PointInsertOperationsInternal)`；写进 WAL 的是持久化的 `PointStructPersisted` 或 `PointStructRawPersisted`。后者把向量存成「按名字组织的字节/值」——`PointToUpsert::parts()` 给出的 `PointParts` 有三块：

| 字段 | 类型 | 来源 |
|---|---|---|
| `raw_vectors` | `&[(VectorNameBuf, Vec<u8>)]` | 存储原生字节，raw 路径从发送方一路带进 WAL |
| `updated_vectors` | `NamedVectors` | 解码后的向量，按名字覆盖 raw |
| `payload` | `Option<&Payload>` | 整份 payload，`None` 表示不存 |

`raw_vectors` 存在的理由在 `lib/shard/src/operations/point_ops.rs` 的注释里：JSON blob 从发送方原样保留到 WAL，解析一次，跳过 TurboQuant 这类重编码存储的有损解码/再编码往返。`ensure_payloads_decoded` 则守住另一条纪律：raw 点到达应用路径时 payload 必须已解析，否则服务错误——因为 payload 索引需要解析后的形态。

### 更新队列与批次

`UPDATE_OP_CHUNK_SIZE = 32`：一次 Upsert 里的点按 32 个一组分块应用，避免长时间锁住段、饿死并发读。`upsert_points_impl` 先把点收进 `AHashMap<PointIdType, &P>` 去重（同一个 id 只保留最后一个），取出 id 列表，逐块调 `apply_points_with_conditional_replace`。所以一次批量写入里 id 重复时，最终生效的是该批里最后出现的那个点。

### 段的写句柄与版本追踪

`SegmentEntry` trait 把点级可变操作收在一处：`upsert_point`、`upsert_point_raw`、`upsert_moved_point`、`update_vectors`、`set_payload` 等。trait 的文档注释声明「所有操作都应幂等」。段内 `version_tracker` 单独追踪每份存储文件（向量、payload、字段索引 schema）的版本，用于部分快照时判断哪些文件要重新上传；`self.version` 是段级版本，`id_tracker.internal_version(internal_id)` 是逐点版本——三者别混。

### 幂等的三层判定

| 层 | 判据 | 作用 |
|---|---|---|
| 段级 | `self.version > op_num` → 跳过 | 整段已应用过更晚的操作 |
| 点级 | `internal_version(offset) > op_num` → 跳过 | 该点已应用过更晚的操作 |
| 恢复期 | `is_missing_point()` → 统计跳过 | 重放起点早于段持久化状态时的预期缺失 |

三层都建立在同一个 `op_num` 上，这也是为什么 WAL 序号必须单调、必须先在 WAL 里定下来再发给 worker。

`SeqNumberType` 本身只是 `u64` 的别名，但它在三层里扮演的角色并不同。在 WAL 里它是**条目下标**：`lock_and_write` 返回的新序号就是这条记录的物理位置，恢复时 `read_range(from..to)` 按这个下标区间读回。在 worker 层它是**消息标签**：`OperationData.op_num` 把 WAL 条目与通道里的处理任务对上，回调里的 `InternalUpdateResult.op_num` 还要和提交时拿到的序号做断言相等。在段层它是**可见性判据**：点版本大于它的操作被跳过，等于它的操作可重试。一个数值同时承担索引、标签与判据，省掉了层间的映射表，但也意味着任何一层擅自改写序号都会让整个链路失序——所以序号只在 WAL 写入那一次产生，后面全是只读传递。

段的 `version_tracker` 还有一组独立的文件级版本，粒度与点版本不同：`set_vector(name, op_num)` 按具名槽记录、`set_payload(op_num)` 按 payload 存储记录、`set_payload_index_schema(key, op_num)` 按字段索引 schema 记录。这些版本号不参与读路径的可见性判断，只服务于部分快照——快照时按它们决定哪些文件需要重新上传，未落后的文件直接复用。所以「版本」在这份代码里其实有两套用途：点版本决定「谁能被看见」，文件版本决定「谁要被搬运」，两者都用同一个 `op_num` 赋值，但消费者完全不同。

<figure class="wiki-viz" data-viz="qdrant-upsert-overwrite-steps" data-kind="step-machine" data-title="同 id 重复 Upsert 覆盖旧点的推进：向量槽、payload、id 映射依次被新值顶替"></figure>

## 怎么实现的

### 第一步：入口接受请求，先做能力判定与磁盘检查

REST 与 gRPC 两条入口最终都构造成 `CollectionUpdateOperations::PointOperation(PointOperations::UpsertPoints(...))` 交给 shard。`LocalShard::submit_update` 进来先看操作是不是「过滤解析型」（`shard::resolve::is_filter_resolving`）——带条件的 Upsert 必须先在各副本上按自己的状态把过滤器解析成具体 id，否则 WAL 里记录的条件在不同副本上可能解析出不同结果。解析型走 `submit_update_filter_resolving`，普通型继续往下。随后 `check_wal_disk_space()` 检查磁盘是否写满，满了直接报 `No space left on device: WAL buffer size exceeds available disk space`。这一步保证 WAL 不会因为空间不足写到一半失败。

### 第二步：`append_and_dispatch` 先写 WAL，拿操作序号

这是整条写路径最关键的函数。它先按 `wait` 参数决定要不要建 oneshot 回调通道（`wait.needs_callback()`），再用 `update_sender.reserve().await` 占一个 worker 通道名额。然后调用 `self.wal.lock_and_write(&mut operation).await`，拿到 `(operation_id, _wal_lock)`。如果返回 `WalError::ClockRejected`（分布式时钟太旧），就不入队、直接回 `SubmitOutcome::ClockRejected`；其他错误直接上抛。

拿到序号后，根据积压量决定操作是否留在内存：`keep_operation_in_ram = pending_operations_count < DEFAULT_UPDATE_QUEUE_RAM_BUFFER`。积压少时把 `operation.operation` 装箱进 `OperationData.operation`，积压多时留 `None`、让 worker 回 WAL 读。最后 `channel_permit.send(UpdateSignal::Operation(OperationData{op_num: operation_id, operation, sender, wait_for_deferred, handoff}))`，返回 `SubmitOutcome::Submitted{operation_id, receiver, ...}`。**注意 `_wal_lock` 从写 WAL 一直持有到 send 完成**——它保证 WAL 顺序与通道投递顺序严格一致。

### 第三步：worker 按序号应用，改的是段不是 WAL

`await_update_result` 等待回调；worker 侧则由 `CollectionUpdater::update` 接手。`update` 调 `apply`，后者用 `block_in_place` 避免阻塞异步执行器，依次拿 `update_operation_lock` 写锁、`update_tracker.update()` 守卫、`segments.acquire_updates_lock()`，然后读锁住 segment holder，按操作类型分派到 `process_point_operation`。`handle_update_result` 在应用结束后统一处理错误：transient 错误记进 `failed_operation`，重放期的 missing point 被容忍，其余记日志。

`process_point_operation` 的 `UpsertPoints` 分支先把 `PointInsertOperationsInternal` 转成点向量；空 upsert 不碰段，但要 `bump_max_segment_version_overwrite(op_num)` 让 WAL 能确认这条操作（否则恢复时空操作会反复拖慢启动）。非空则调 `upsert_points`。

### 第四步：`upsert_points_impl` 去重、分块、定位段

`upsert_points_impl` 先把点收进 `AHashMap<PointIdType, &P>`——同 id 去重，后者覆盖前者——取出 id 列表，按 32 个一块调 `apply_points_with_conditional_replace`。这个 `SegmentHolder` 方法会先 `find_points_to_update_and_delete(ids)` 找出每个 id 该写到哪些段、哪些旧版本要先删；删除旧版本是因为「更新旧版本会抬高它的版本，反而让它看起来比最新版本还新」。随后把删除先应用（`delete_points_from_segments`），再在选定段上逐点调 `upsert_into`。

`PointToUpsert::upsert_into` 做一件很关键的事：它不走「upsert 再 set_payload 两步」，而是调一次 `segment.upsert_moved_point(op_num, id, raw_vectors, updated_vectors, payload)`，把一个整点的三部分作为一次段操作写进去。理由前面说过——append-only 段上分步会制造一串死槽位。

### 第五步：段内 `upsert_moved_point` 一次写三份结构

`Segment::upsert_moved_point` 进来先校验：raw 向量逐个 `check_vector_name`，解码向量 `check_named_vectors`，再对解码 overlay 做 `preprocess`（raw 字节已是存好的形态，不再预处理）。然后从 id tracker 按 `DeferredBehavior::WithDeferred` 找内部行号，分两支：

- **已存在**：若是 append-only 段，分配 `new_id = total_point_count()`，把三部分写到新行号，最后 `set_link(point_id, new_id)`；否则在原行号就地写。两种都包在 `handle_point_version_and_failure` 里。
- **不存在**：分配新行号写三部分并 `set_link`。

`write_point_parts` 是实际写入者。它遍历所有配置槽写向量（含缺名的 `None`）、`overwrite_payload` 换整份 payload、最后给两份存储盖版本戳。**payload 永远写，即使为空**——注释说明这是为了让每个字段索引都覆盖这个行号，保证 `total_point_count` 的正确性。

### 第六步：版本比较让重放幂等

`handle_point_version` 在写之前先看该行号当前版本是否大于 `op_num`，大于则跳过。写完后 `bump_segment_version(op_num)` 并对该行号 `set_internal_version(op_num)`。所以一次崩溃恢复重放同一条 Upsert 时：如果段已经应用过这条或更晚的操作，版本检查直接跳过；如果没应用过，就正常写一遍。这就是「同一操作重放两次结果一致」的全部机制——不需要额外的去重表。

`handle_point_version_and_failure` 还在外层加了错误状态管理：如果段之前因某条操作进入 `SegmentFailedState`，更晚的操作会报「Not recovered from previous error」拒绝执行，直到该错误被修复（同一 point id 的成功操作会清掉错误状态）。这避免了带病继续写导致状态越错越远。

### 第七步：崩溃恢复时按 WAL 顺序重放

`LocalShard` 恢复时 `for entry in wal.read_range(from..to)` 逐条读回 `(op_num, update)`，先推进时钟、跟踪有效向量名、剥离无效名字，再调 `CollectionUpdater::replay(..., op_num, update.operation, ...)`。`replay` 与 `update` 走同一个 `apply`，只是传了 `replay = true` 标志。错误处理有讲究：ServiceError 与 OutOfMemory 直接中止恢复（这是真故障），`is_missing_point()` 的错误只统计跳过（重放起点早于段状态的预期现象），NotFound 记 warn，其余记 error 但继续。全部重放完才回收旧 WAL 段。

这里可以回答开头那个崩溃问题：如果 Upsert 写到一半崩了，WAL 里已经有这条完整操作，重启后按序号重放，版本比较保证它要么补写成功、要么发现已经写过而跳过。**不会出现新旧混杂的半截点**——因为段内三份结构是一次 `write_point_parts` 写完再抬版本的，抬版本是最后一步，崩在抬版本之前则重放会重做，崩在之后则版本已挡住重放。

### 第八步：维度失败的两种收尾

回头看校验失败的问题。长度为零的稠密向量在 `validate_non_empty_dense` 就拒了，注释写明否则 `wait=false` 的空向量会进队列、后被段检查丢弃、甚至触发断言 panic。非空但维度不符的向量会写进 WAL、进队列、到段里被 `check_named_vectors` → `check_vector_against_config` 拒，报 `WrongVectorDimension`，映射成 `BadInput`。这类错误是非 transient 的：`handle_update_result` 只记日志，不重试、不进 `failed_operation`。所以这条 WAL 记录不会被反复重放——它在恢复时同样会被 `check_named_vectors` 拒、同样只记日志，不会让恢复陷入死循环。这正是 f01 里「坏数据 replay 时应被跳过而不是让恢复崩溃」那条映射的目的。

<figure class="wiki-viz" data-viz="qdrant-upsert-validation-fork" data-kind="flow-chart" data-title="写入校验通过与维度失败两种收尾分叉：空向量在 API 层被拒，维度错在段层被拒且不会污染 WAL 回放"></figure>

### 第九步：payload 索引随整点替换一起更新

整点替换最容易被低估的一半是 payload 索引。写入不止是把 JSON 换掉：`write_point_parts` 调的 `overwrite_payload(internal_id, payload)` 来自 `payload_index`，它在换 payload 的同时维护字段索引——旧的 keyword 词条被撤掉，新的数值被登记进直方图，全文索引的分词条目按新文本重建。这也是为什么 `write_point_parts` 在 payload 写完后一定要 `version_tracker.set_payload(op_num)`：注释写明「The overwrite mutated payload storage: stamp it so partial snapshots re-upload it」，即部分快照要靠这个版本戳判断哪些 payload 文件需要重新上传。

`upsert_points_raw` 路径上还有一道专门的守卫 `ensure_payloads_decoded`：如果 raw 点到达应用路径时 `payload_raw` 还带着未解析的 blob，直接报服务错误「Raw point reached the apply path with an undecoded payload blob」。原因很直接——payload 索引需要解析后的 `Payload` 结构才能建条目，blob 形态无法索引。解析发生在 `process_point_operation` 的 `decode_raw_payloads` 里，也就是操作从 WAL 读回、刚要分派的那一刻；blob 本身从发送方一路原样带进 WAL，只在应用前解析一次。这是一条明确的边界：WAL 里存的是「用户给的形态」，段里索引的是「引擎需要的形态」，两者之间只有一处转换。

`version_tracker` 的三个 setter——`set_vector`、`set_payload`、`set_payload_index_schema`——各管一类文件。整点 Upsert 至少会触碰前两个：每写一个具名槽就 `set_vector(name, op_num)`，整份 payload 换完再 `set_payload(op_num)`。快照系统据此判断「这个点与这个 op_num 相关的文件是否已落盘」，部分快照只重传版本戳落后的文件。换句话说，点版本戳服务于「读路径取最新」，文件版本戳服务于「快照只传增量」，同一个 `op_num` 被两种机制以不同粒度使用——这是理解为什么一次 Upsert 要盖这么多戳的关键。

### 第十步：`failed_operation` 与段内错误状态怎么收口

`handle_update_result` 是应用结果统一的收口点，它对错误分三类处理。第一类是 transient 错误：记进 `segments.failed_operation`，日志打 error，等后续操作重试修复。第二类是重放期的 missing point：前面说过它被 `replay` 标志识别后静默跳过，因为重放起点可能早于段的持久化状态，某个 upsert 指向的点已经被更晚的操作删掉了。第三类是其余错误：只打 warn，记为「declined」，不做任何状态变更。成功应用时若 `failed_operation` 里存在该 `op_num`，还会把它移除——这表示之前失败的操作被补上了。

段内还有一套平行的错误状态 `SegmentFailedState`。`handle_point_version_and_failure` 在每次点操作前先看 `self.error_status`：如果段之前因某个错误进入失败态，而新操作的 `op_num` 比失败版本更大，就报「Not recovered from previous error」拒绝执行——避免带病继续写；如果新操作版本号不大于失败版本，则允许重试。操作成功后，若失败状态记录的 `point_id` 与本次相同，错误被清掉、日志记「Recovered from error」。两层错误状态（holder 的 `failed_operation` 与段的 `error_status`）配合，让「暂时失败」与「永久拒绝」分道扬镳：前者等重试，后者挡住后续写入直到被针对同一 id 的成功操作修复。

### 第十一步：条件 Upsert 为什么在提交期就解析过滤器

`submit_update` 最先做的判定是 `shard::resolve::is_filter_resolving(&operation.operation)`。所谓过滤解析型操作，指的是带条件、需要先按当前段状态把过滤器解析成具体 id 列表的 Upsert。它不能在 WAL 里只记一个条件表达式，因为每个副本持有的数据可能在不同时间点略有差异，同一个过滤器在不同副本上可能解析出不同的点集——那样会导致副本间写入分歧。qdrant 的做法是让**每个副本各自按自己的状态解析**，把条件 Upsert 改写成普通的、带具体 id 的 Upsert 后再写 WAL、再复制给其他副本。

`retain_conditional_upsert_points` 展示了三种 `UpdateMode` 的判定：`Upsert`（默认，插入新点、只更新命中条件的已存在点）、`InsertOnly`（只插新点，跳过所有已存在点）、`UpdateOnly`（只更新命中条件的已存在点，不插新点）。它先算出要排除的 id，再用 `points_op.retain_point_ids` 保留符合模式的点。改写后的操作进入普通 upsert 路径；如果解析后点集为空，`conditional_upsert` 会调 `bump_max_segment_version_overwrite(op_num)`，让 WAL 能确认这条空操作——否则恢复时这条空操作会反复被当作未完成，拖慢启动。这一整套「提交期解析、复制具体点」的设计，是把不确定性挡在 WAL 之外的又一个例子，与「先写 WAL 拿序号」的顺序共同构成了 qdrant 写入的确定性基础。

### 第十二步：从 wait=true 返回到多少次落盘

最后把一次 `wait=true` 的写入按时间轴收束。客户端发请求后，`submit_update` 里发生三件事：磁盘检查、WAL 顺序写（拿 `operation_id`）、通道投递；这三件都在持 `update_lock` 读锁、并在 `_wal_lock` 临界区内完成，耗时与段内数据量无关，只与 WAL 顺序写有关。请求随后 await `oneshot::Receiver`，等的是 worker 把操作应用到段并回传 `InternalUpdateResult`。所以 `wait=true` 的确认意味着「WAL 已落盘 + 段内已应用」，而不只是其中之一。

`await_update_result` 还有一条容易忽略的分支：超时后返回的 `UpdateResult` 里 `status` 是 `Timeout`，但 `operation_id` 仍然带着 WAL 序号。也就是说客户端看到超时不等于写入没发生——操作可能已经在 WAL 里、稍后由 worker 应用。给客户端做幂等重试时，应携带同一个操作标识，而不是假设「超时 = 未写入」。这条语义来自 WAL 先于段、且 wait 只控制等待的事实。

把这条时间轴与开头的崩溃问题对上：WAL 顺序写发生在第一步，段内三份结构发生在 worker 阶段，点版本戳在段内写完后才抬。任何时刻崩溃，恢复都从 WAL 重放未完成的操作，靠版本比较决定补写还是跳过。这就是为什么 qdrant 能把一次多结构写入做到「要么全旧、要么全新、重放幂等」——不是靠事务，而是靠一个单调序号贯穿日志、队列与存储三层。

## 一次操作里数据怎么变

拿 id=42 的两次写入走一遍。第一次新建：给 `text=[1,1,1,1]`、`image=[3,4]`、payload `{"title":"A","author":"X"}`；第二次重复 id：给 `text=[2,0,0,0]`、`image=[5,6]`、payload `{"title":"B","year":2026}`，没给 `author`。

| 步 | 动作 | WAL 序号 | 段内行号 | text 槽 | payload | 点版本 |
|---|---|---|---|---|---|---|
| 0 | 第一次 submit | 100 | — | — | — | — |
| 1 | WAL 写入完成 | 100 | — | （日志里有完整点） | — | — |
| 2 | worker 应用第一次 | 100 | 行 7 | `[1,1,1,1]` 归一化值 | `title=A, author=X` | 100 |
| 3 | 第二次 submit | 101 | — | — | — | — |
| 4 | worker 应用第二次 | 101 | 行 7（普通段）或行 9（追加段） | `[2,0,0,0]` 归一化值 | `title=B, year=2026` | 101 |
| 5 | `author` 字段 | — | — | — | 已消失（整点替换） | — |
| 6 | 崩溃后重放 100、101 | — | — | 100 被版本跳过，101 已是最新 | 最新值 | 101 |

第 5 步是「整点替换」最直观的证据：第二次没给 `author`，它就从 payload 里消失了。`overwrite_payload` 是整份换，不是合并——这与 `set_payload` 的字段级更新形成对照。向量也一样：第二次没给某个具名向量时，`write_point_parts` 会传 `None` 把它标记删除。

把 payload 索引也算进来，这一步实际改了四处：text 槽、image 槽、payload 文档、以及 payload 索引里属于行 7 的 keyword / 数值 / 全文条目。`overwrite_payload` 在换文档的同时把旧索引条目撤掉、新条目登记好，否则查询 `title=="B"` 还会命中已不存在的旧值。四处改动被包在同一次 `write_point_parts` 里，最后才抬点版本——所以读者在任何时刻看到的都是「四处全旧」或「四处全新」，不存在只换了向量没换索引的中间态。

### 版本列的两种语义别混

表里「点版本」一列记的是 id tracker 对内部行号的版本戳，它决定读路径取哪一份；而 `version_tracker` 里的文件版本按具名槽和 payload 分别记录，它只决定部分快照搬运哪些文件。第二次 Upsert 把两者都推到 101，但消费者不同：前者服务于可见性与幂等，后者服务于快照增量。把两者当成一个东西，就会误以为「快照版本没变说明点没更新」。

### 追加型段上的行号变化

第 4 步在追加型段上走的是另一条路：`clone_and_replace_point_raw` 系列会分配新行号 9，把三部分写到 9，再 `set_link(42, 9)`，旧行号 7 被自动 tombstone。旧行号 7 的向量字节、payload 行、字段索引条目都留在原地，靠 id tracker 的删除位挡住读者——这正是 f04 要展开的「删除标记 + 后台清理」。普通可追加段则在行 7 就地覆盖，行号不变。

### 如果重放顺序反过来

假设恢复时先重放 101 再重放 100（版本号决定点的新旧，而不是重放顺序）。重放 101 时该行版本已是 101；再重放 100，`handle_point_version` 看到 `current_version=101 > 100`，直接跳过。所以「最后生效的是高版本」不依赖 WAL 顺序，只依赖版本号比较——这是点级幂等最关键的一条性质。

## 关键取舍

### 先写 WAL 换 durability，代价是一次落盘往返

先 WAL 后段意味着客户端 `wait=true` 拿到确认时，操作至少已经在 WAL 里落盘，崩溃可恢复。代价是每次写入多一次顺序写。qdrant 把 WAL 写与通道发送绑在同一个 `_wal_lock` 临界区里，牺牲了一点并发吞吐换顺序一致——如果允许插队，段内应用顺序与 WAL 顺序错位会让版本比较失去意义。

### 整点一次写换一致性，代价是「未提及即删除」

`upsert_moved_point` 一次写三份结构，避免追加段上分步产生的死槽位，也保证崩溃时不会出现半截点。代价是语义刚性：调用方必须传完整的点，漏写一个字段或一路向量就会静默丢失。这是 `upsert` 与 `set_payload` / `update_vectors` 分开存在的原因——需要局部更新时走专门的原语。

### 批次去重换吞吐，代价是同 id 只留最后一个

`UPDATE_OP_CHUNK_SIZE = 32` 与按 id 建 HashMap 去重，让大批量写入不会长时间锁段。代价是语义上「一批里同 id 多次出现」等价于最后一次——这通常正是调用方想要的，但依赖它的调用方需要知道前几次不会单独生效。

### 维度错在段层拒而非入口拒，换分层清晰

非空维度错写进 WAL 后到段里才拒，看似浪费，实则让「维度是否合法」这个需要集合配置的判断留在唯一持有配置的段层，入口只拦与配置无关的绝对非法（空向量）。代价是一条注定失败的操作会占一个 WAL 序号、走一遍队列；但因为非 transient 错误不重试，它不会拖垮恢复。

## 边界与常见误解

**误解一：以为 Upsert 会合并 payload。** 不会。`upsert_moved_point` 调 `overwrite_payload` 整份替换，旧 payload 里没在新 payload 出现的字段（如 `author`）会消失。要保留旧字段得用 `set_payload` 或先把旧 payload 带上。

**误解二：以为 Upsert 之后内部行号一定不变。** 普通可追加段是就地覆盖，行号不变；追加型段（append-only）会把整点写到新行号再 `set_link`，旧行号被 tombstone。二者都比「先删后插」少一次中间态。

**误解三：以为校验失败的点会先写进 WAL 再在段里报错、污染回放。** 分两类：空向量在 `validate_non_empty_dense` 就被 API 层拒，不进 WAL；非空维度错会进 WAL、在段里报 `WrongVectorDimension` 并映射成 `BadInput`，但它是非 transient 错误，不重试、恢复时同样被拒后跳过，不会形成崩溃循环。

**误解四：以为崩溃恢复靠重放顺序定新旧。** 靠的是版本号。`handle_point_version` 比较 `current_version > op_num` 来跳过旧操作，所以哪怕重放顺序颠倒，高版本操作总是最后生效。

**误解五：以为 `set_link` 可以提前做。** 不行。`clone_and_mutate_point` / `upsert_moved_point` 的顺序都是向量 → payload → `set_link` 最后。中途失败时 id 映射仍指向完好的旧点，读者不会看到半写的点。

**误解六：以为一次批量 Upsert 里的点逐条各自落盘。** 不是。整批 Upsert 在 WAL 里是一条记录，按 32 个一块应用到段；版本最后统一由每个点的 `set_internal_version` 记录。省掉的是一次次 WAL 往返，不是一次次版本写入。

**误解七：以为 `wait=false` 就不写 WAL。** `wait` 只决定要不要建回调通道、要不要等 worker 完成；WAL 写入对所有写入都一样发生。`wait=false` 的差异是客户端不等确认，不是服务端跳过持久化。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/collection/src/shards/local_shard/shard_ops.rs` | `submit_update` / `append_and_dispatch` | 先写 WAL 拿序号、再投递 worker 的临界区 |
| `lib/collection/src/shards/local_shard/mod.rs` | `read_range` | 恢复时按序读回 WAL 条目重放 |
| `lib/collection/src/collection_manager/collection_updater.rs` | `update` / `replay` / `handle_update_result` | 操作应用与错误归类，重走同一条 apply |
| `lib/shard/src/update/points/upsert.rs` | `upsert_points` / `PointToUpsert` | 整点一次写、去重分块、32 点一块 |
| `lib/shard/src/segment_holder/mod.rs` | `apply_points` / `find_points_to_update_and_delete` | 定位目标段、先删旧版本再写 |
| `lib/segment/src/segment/segment_ops.rs` | `write_point_parts` | 向量、payload、版本戳三份结构一次写 |
| `lib/segment/src/segment/entry.rs` | `upsert_moved_point` | 段内整点替换入口，append-only 走新行号 |
| `lib/segment/src/common/mod.rs` | `check_named_vectors` | 维度校验的实际关卡，映射到 BadInput |

## 参考

- [qdrant 官方仓库](https://github.com/qdrant/qdrant)：WAL 写入、CollectionUpdater、upsert 与段内写入路径的源码出处。
- [qdrant 文档：Points - Upsert](https://qdrant.tech/documentation/points/)：整点写入的请求格式与 `wait` 参数的语义。
- [qdrant 文档：Distributed deployment](https://qdrant.tech/documentation/guides/distributed_deployment/)：WAL 与副本写入、时钟 reject 的关系。

## 与主核 / AI 的关系

主核的写入同样要处理「先日志后数据」与整行覆盖，对照这一页有五条启示：

1. **先日志后数据，序号即版本。** qdrant 用一个单调 `op_num` 同时表达 WAL 位置、操作顺序和点的可见版本，幂等性因此免费。给 agent 设计可重试的写接口时，把序号和版本合并成一个字段能省掉一整套去重逻辑。
2. **锁的临界区要覆盖「定序 + 投递」。** `_wal_lock` 一直持有到 send 完成，换的是段内顺序与 WAL 顺序严格一致。异步写栈里，任何「先记日志、后发消息」的间隙都是顺序错位的温床。
3. **整点写一次，不留半截状态。** `upsert_moved_point` 把多份结构收成一次操作，崩溃前后只有「全旧」或「全新」。agent 写多表/多索引记录时，最稳的做法是找一个原子原语，而不是在应用层串三次调用。
4. **错误分 transient 与非 transient。** 前者记入失败集合等修复，后者拒后跳过不重试——这决定了恢复是否会卡死。给 agent 的写入管线分类错误时，不能一律重试。
5. **重放正确性靠比较而非顺序。** 版本比较让「先重放新、后重放旧」也得到正确结果。凡是有异步重放/补偿的场景，让每条记录自带可比较的新旧标记，比依赖到达顺序可靠得多。
