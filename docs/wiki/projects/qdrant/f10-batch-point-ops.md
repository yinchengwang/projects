---
project: qdrant
feature: batch-point-ops
title: 批量点操作：一次请求一条 WAL 记录、按操作而非按点回放
page_type: feature
schema_version: 2
refs:
  - path: lib/shard/src/operations/mod.rs
    symbols: [CollectionUpdateOperations, point_ids, consumes_quota]
  - path: lib/shard/src/operations/point_ops.rs
    symbols: [PointOperations, PointInsertOperationsInternal]
  - path: lib/collection/src/shards/local_shard/shard_ops.rs
    symbols: [submit_update, append_and_dispatch, SubmitOutcome]
  - path: lib/collection/src/wal_delta.rs
    symbols: [RecoverableWal, lock_and_write]
  - path: lib/collection/src/collection_manager/collection_updater.rs
    symbols: [CollectionUpdater, update, replay, apply]
  - path: lib/shard/src/update/points/upsert.rs
    symbols: [upsert_points, upsert_points_impl, UPDATE_OP_CHUNK_SIZE]
---

# 批量点操作：一次请求一条 WAL 记录、按操作而非按点回放

## 先讲个场景

你要往集合里灌 5000 个点。最直觉的写法是循环 5000 次 upsert，每次提交一个点——但那意味着 5000 次 API 往返、5000 条 WAL 记录、5000 次限流计费。qdrant 的 `UpsertPoints` 接口让你把这 5000 个点装进一次请求：一个 `PointOperations::UpsertPoints` 变体，里面是 `PointsList(Vec<PointStructPersisted>)` 或 `PointsBatch(BatchPersisted)`，整包作为一个操作提交。

关键问题来了：这 5000 个点在 WAL 里是 5000 条记录，还是 1 条？答案是 1 条。`submit_update` 把整个 `OperationWithClockTag`（里面装着这份操作）交给 `RecoverableWal::lock_and_write`，后者用 `WalRawRecord::new` 把**整个操作**序列化成一条记录写进去，拿到一个操作号。崩溃恢复时，`CollectionUpdater::replay` 读回这条记录、把整包点重新 Apply 一遍——回放的粒度是「一次操作」，不是「一个点」。

但「一条 WAL 记录」不等于「一把锁锁到底」。真正把点写进段时，`upsert_points_impl` 按 `UPDATE_OP_CHUNK_SIZE=32` 切块，每块之间释放段锁，让读操作有机会插进来。这一页就沿「一次请求 → 一条 WAL → 分块 Apply → 整条回放」这条线，讲清批处理的原子性边界、崩溃恢复粒度，以及单点校验失败时整条操作如何被拒。

<figure class="wiki-viz" data-viz="qdrant-batch-wal-record-layout" data-kind="array-segments" data-title="一批点在 WAL 里占一条记录、不同操作各占一条的段落布局"></figure>

## 一句话职责

一次 `UpsertPoints` 提交被包成 `CollectionUpdateOperations::PointOperation(PointOperations::UpsertPoints(...))`，`LocalShard::submit_update` 经 `append_and_dispatch` 把整个操作用 `RecoverableWal::lock_and_write` 写成一条 WAL 记录（拿到 op_num）并分发给更新线程；更新线程用 `CollectionUpdater::apply` 按 32 点分块落段，崩溃后 `replay` 把整条记录重演一遍——回放与失败记账都以操作号为单位。

## 机制是什么

### 操作的枚举骨架：一个变体就是一条 WAL 记录

`CollectionUpdateOperations` 是顶层枚举，六个变体分别是 `PointOperation`、`VectorOperation`、`PayloadOperation`、`FieldIndexOperation`、`VectorNameOperation`，以及 staging 专用的 `StagingOperation`。每个变体代表一类写操作。其中 `PointOperation` 里装的是 `PointOperations` 枚举：`UpsertPoints`、`UpsertPointsConditional`、`DeletePoints { ids }`、`DeletePointsByFilter`、`SyncPoints`、`UpsertPointsRaw`、`SyncPointsRaw`。

这套枚举设计直接决定了 WAL 粒度。`submit_update` 接到的是一个 `OperationWithClockTag`，里面包着一个完整的 `CollectionUpdateOperations`。`lock_and_write` 把它整体序列化成一条 `WalRawRecord`——批里的 5000 个点都在这条记录的 payload 里，不拆。换句话说，WAL 记录与「操作」一一对应，与「点」无关。这正是「一个操作一条 WAL 记录」的字面意思。

### 提交路径：先序列化、再加锁、最后分发

`RecoverableWal::lock_and_write` 的顺序很有讲究：

1. `WalRawRecord::new(operation)` 先在锁外把操作序列化——这样耗时的序列化不占锁。
2. 拿 `newest_clocks` 锁与 `wal` 锁，顺序与 `load_from_wal` 一致，避免死锁。
3. 若有 clock tag，先 `advance_clock_and_correct_tag` 推进时钟；时钟落后就直接返回 `ClockRejected`，什么都不写。
4. `wal_lock.write(&record)` 写入记录，返回操作号 `op_num`。
5. 写失败时回滚时钟推进（`restore_clock`），保证 WAL 里没有、时钟也不认这条操作——否则 WAL delta 恢复会以为对端已经收到，永远不再重发。

`LocalShard::append_and_dispatch` 在拿到 `op_num` 与 WAL 锁守卫后，把操作塞进 `UpdateSignal::Operation(OperationData { op_num, ... })` 发给更新线程。源码注释强调「发送操作时必须持有 `_wal_lock`」——这是 WAL 顺序与执行顺序一致的保证：记录在 WAL 里的序号，就是分发给工作线程执行的序号。

### 应用路径：整条操作一次 Apply，内部按块切

更新线程取出 `OperationData`，调 `CollectionUpdater::apply`。`apply` 用 `update_operation_lock.blocking_write()` 保证同一时刻只有一个更新操作在跑——不让不同操作交错改写同一段。然后按 `CollectionUpdateOperations` 的变体分派：`PointOperation` 走 `process_point_operation`，`PayloadOperation` 走 `process_payload_operation`，等等。

`process_point_operation` 最终调 `upsert_points(segments, op_num, points, ...)`。`upsert_points_impl` 把点按 `UPDATE_OP_CHUNK_SIZE=32` 切块：`for ids_chunk in ids.chunks(UPDATE_OP_CHUNK_SIZE)`——每块定位行号、写向量与 payload、打版本戳，块与块之间释放锁。注释写明切块目的是「避免锁定段太久，让并行读操作不被饿死」。所以批处理的物理写入是分块的，但 WAL 记录仍是一条，版本号 `op_num` 对整批相同。

### 回放路径：重演整条记录，失败按操作号记账

`CollectionUpdater::replay` 与 `update` 共用 `apply`，只差一个 `replay: bool` 参数。回放时若遇到 `missing_point` 错误（点已被后续操作删除），不记日志——这是恢复期正常现象，由调用方处理。`handle_update_result` 用 `failed_operation: HashSet<SeqNumberType>` 记账： transient 错误把 `op_num` 放进失败集合，等该操作被重新修复后再移除。粒度同样是操作号——一条 WAL 记录对应一个失败条目，不是批里的每个点各记一笔。

### 校验前置：单点不合法，整条操作被拒

批量提交的原子性边界在于「校验发生在写 WAL 之前还是之后」。API 层的 `#[validate(nested)]`、`JsonPath` 深度校验等在 `submit_update` 之前跑——嵌套过深的 payload 或非法向量维度在入口就被拒，根本不进 WAL。进入 Apply 阶段后，`ensure_payloads_decoded` 检查 raw 点是否还有未解码的 payload blob，有的话直接返回 `service_error`——这也是整条操作层面的拒绝。

这里有个重要的语义：WAL 记录一旦写入，就是「操作已受理」的凭据；Apply 失败不会擦掉 WAL 记录，而是记入 `failed_operation` 等重试。所以批处理的原子性不是数据库事务式的「全成功或全不留痕」，而是「整条操作作为一个单位被受理、回放、记账」。

<figure class="wiki-viz" data-viz="qdrant-batch-apply-timeline" data-kind="timeline-gantt" data-title="批内逐点应用与统一版本戳的时间轴"></figure>

## 数据结构长什么样

### CollectionUpdateOperations 与 PointOperations

`CollectionUpdateOperations` 用 `#[serde(untagged, rename_all = "snake_case")]`——序列化时不带标签，靠内部结构区分变体。这让它能被直接序列化成一条 WAL 载荷。`PointOperation` 变体包一个 `PointOperations`，后者的七个变体各有明确分工：

| 变体 | 载荷 | 作用 |
|---|---|---|
| `UpsertPoints` | `PointInsertOperationsInternal` | 插入或更新点 |
| `UpsertPointsConditional` | `ConditionalInsertOperationInternal` | 满足条件才写 |
| `DeletePoints` | `{ ids: Vec<PointIdType> }` | 按 id 删 |
| `DeletePointsByFilter` | `Filter` | 按过滤条件删 |
| `SyncPoints` | `PointSyncOperation` | 分片同步 |
| `UpsertPointsRaw` | `Vec<PointStructRawPersisted>` | 带原生字节向量的写入 |
| `SyncPointsRaw` | `PointSyncRawOperation` | 原生字节同步 |

upsert 与 delete 是**独立变体**，各自占自己的 WAL 记录，按序逐条落盘。同一批里先 upsert 再 delete，就是两条记录、两个操作号——恢复时严格按这个顺序重演。

### PointInsertOperationsInternal 的两种载荷

`PointInsertOperationsInternal` 有两个变体：`PointsBatch(BatchPersisted)` 与 `PointsList(Vec<PointStructPersisted>)`。前者是列式批次——ids、vectors、payloads 分开存；后者是行式列表——每点一个完整结构体。两者都承载一批点，序列化时分别标记为 `"batch"` 与 `"points"`。`point_ids()` 方法统一从两种载荷里抽出 id 列表，供 `affected_points` 等上层逻辑使用。

### OperationWithClockTag 与 WalRawRecord

`submit_update` 的参数是 `OperationWithClockTag`——操作本体加一个可选的 `ClockTag`。时钟标签用于分布式 WAL delta 恢复：每个 peer 每个时钟 ID 有一个序号，`advance_clock_and_correct_tag` 保证单调递增，落后的标签被拒。`WalRawRecord::new` 把整个 `OperationWithClockTag` 序列化成一条记录，连同 CRC 与长度信息写进 WAL 段文件。恢复时 `load_from_wal` 按相同顺序读时钟与记录，保证重演顺序与写入顺序一致。

### OperationData 与 32 点分块

更新线程收到的 `OperationData` 含 `op_num`、`operation: Option<Box<...>>`、`sender`、`wait_for_deferred` 等字段。当待处理操作数超过 `DEFAULT_UPDATE_QUEUE_RAM_BUFFER` 时，`operation_in_ram` 是 `None`，工作线程改为从 WAL 按 op_num 回读操作——这避免队列积压时把操作体一直留在内存。真正 Apply 时 `upsert_points_impl` 才按 32 点切块，块内定位行号、写三份结构，块间释放锁。

### failed_operation：按操作号记账

`SegmentHolder` 里的 `failed_operation: HashSet<SeqNumberType>` 是失败记账的唯一结构。`handle_update_result` 对 transient 错误插入 `op_num`，对成功的结果移除它。注意它不记「哪个点失败」——因为整条操作是一个单位，失败也按操作号整体记录。下次 WAL 重放同一条记录时若成功，就从集合里移除该操作号，表示已恢复。

### 六种顶层操作共享一条提交路径

把 `CollectionUpdateOperations` 的六个变体并排看，会更清楚「一条记录 = 一个操作」的边界落在哪：

| 顶层变体 | 典型载荷 | 是否带具体点 id | 回放粒度 |
|---|---|---|---|
| `PointOperation` | `UpsertPoints` / `DeletePoints` 等 | 大多是（按 filter 删除除外） | 整条操作 |
| `VectorOperation` | `UpdateVectors` / `DeleteVectors` | 是或按 filter | 整条操作 |
| `PayloadOperation` | `SetPayload` / `OverwritePayload` | 按 id 或按 filter | 整条操作 |
| `FieldIndexOperation` | `CreateIndex` / `DeleteIndex` | 无 | 整条操作 |
| `VectorNameOperation` | `CreateVectorName` 等 | 无 | 整条操作 |
| `StagingOperation` | 测试/调试专用 | 视具体变体 | 整条操作 |

`is_upsert_points` / `is_delete_points` / `point_ids` 这些辅助方法让上层能不看内部变体就问出「这条操作涉及哪些点」「它是不是一次 upsert」。`affected_points` 模块据此决定分片迁移时要同步哪些点——`UpsertPoints` 能给出确切 id 列表，`DeletePointsByFilter` 只能返回 `Unknown`（因为 filter 在不同副本上可能解析出不同点集）。这也是为什么带 filter 的写操作要走 `submit_update_filter_resolving` 先解析成具体 id：WAL 记录里存的必须是确定的点集，而不是会在恢复时漂变的过滤条件。

`consumes_quota` 还揭示了一个有意思的边界：大部分写操作都「消耗配额」，唯独整点删除不消耗——因为删除是节点触及上限时唯一的「出路」。而删向量或删 payload 键反而消耗配额，因为在写时复制语义下它们先把点重写一遍、存储先增大，然后才回收。这条规则被 WAL 记录原样带到恢复期——重演时同样按操作变体判定配额，不会因为「这是回放」就走另一套逻辑。

<figure class="wiki-viz" data-viz="qdrant-batch-validation-fork" data-kind="flow-chart" data-title="批中单点校验失败时整条操作收尾的分叉"></figure>

## 怎么实现的

### 第一步：请求解析成 PointOperations 变体

gRPC/REST 的 `UpsertPoints` / `DeletePoints` 请求经转换层变成内部的 `CollectionUpdateOperations::PointOperation(PointOperations::UpsertPoints(...))` 或 `DeletePoints`。`#[validate(nested)]` 在解析时校验每个点——非法 payload 深度、未知向量名等在这时被拒，请求不会进入提交路径。

### 第二步：提交前检查磁盘与过滤解析

`submit_update` 先 `check_wal_disk_space`——磁盘满时直接拒绝，避免 WAL 无法追加。若操作含 filter（`is_filter_resolving` 为真），走 `submit_update_filter_resolving` 分支：每个副本先把 filter 解析成具体点 id 再提交——因为不同副本若各自解析同一 filter，状态一致时会得到同一集合，但 WAL 里存的必须是解析后的确定点集，而不是会在不同时间点给出不同结果的过滤条件。

### 第三步：序列化并写一条 WAL 记录

`append_and_dispatch` 先 `reserve()` 一个工作通道槽位，再调 `wal.lock_and_write`。后者在锁外 `WalRawRecord::new` 序列化整个操作，拿两把锁、推进时钟、`wal.write(&record)` 得到 `op_num`。返回时持有 WAL 锁守卫——这个守卫一直保持到 `channel_permit.send(...)` 完成，确保 WAL 顺序与分发顺序一致。

### 第四步：分发给更新线程

`OperationData` 被送进工作通道。若队列不长，`operation` 字段直接带操作体的 `Box`；若队列积压，只带 `op_num`，工作线程从 WAL 回读。`SubmitOutcome::Submitted` 返回操作号与可选的 oneshot receiver——调用方若要求 `wait`，就等这个 receiver 拿到 Apply 结果。

### 第五步：Apply 整条操作

工作线程调 `CollectionUpdater::apply`。它拿 `update_operation_lock.blocking_write()` 保证串行，按操作变体分派到 `process_point_operation` 等函数。点写入最终进 `upsert_points_impl`，按 32 点切块：每块把点分布到各段，按 id 决定是更新还是插入，写向量、payload、id 映射并盖上 `op_num` 版本戳。

### 第六步：失败记账与结果回传

`handle_update_result` 按结果更新 `failed_operation`：成功移除操作号，transient 错误插入操作号。`OperationData` 的 `sender` 把结果回给等待的调用方。若 `wait` 不要求回调，则 `sender` 为 `None`，结果只记在遥测里。

### 第七步：崩溃恢复重演

重启后 `load_from_wal` 按序读回记录。`CollectionUpdater::replay` 用同样的 `apply` 重演每条操作；`replay=true` 时对 `missing_point` 错误格外宽容——回放可能从某个段的旧状态开始，重演的操作目标是已被后续操作删除的点，这是正常的。`handle_update_result` 同样按操作号记账，让恢复期的失败也能被追踪。

## 一次操作里数据怎么变

看一次具体的批量提交：请求包含 100 个点，其中 3 个维度不对的坏点；随后另一次请求删掉其中 2 个点。

| 步 | 动作 | WAL 内容 | 段状态 | 说明 |
|---|---|---|---|---|
| 0 | API 校验 100 点 | 无 | 无变化 | 3 个坏点维度不符，若被校验拦下则整条请求在此被拒 |
| 1 | lock_and_write | 记录 #1：UpsertPoints(100 点) | 无变化 | 整批序列化成一条记录，拿到 op_num=1 |
| 2 | 分发 OperationData | 同上 | 无变化 | op_num=1 与操作体一起进工作通道 |
| 3 | Apply 分块 1（32 点） | 不变 | 32 点写入，版本戳=1 | 块内持锁，块间释放 |
| 4 | Apply 分块 2、3、4 | 不变 | 剩余 68 点写入，版本戳同为 1 | 整批用同一个版本号 |
| 5 | 删除请求 | 追加记录 #2 | 不变 | DeletePoints 是独立变体，op_num=2 |
| 6 | Apply 删除 | 不变 | 2 点置删除标记，版本戳=2 | 记录 #1 与 #2 按序重演 |

关键点在第 1 步与第 3–4 步的对比：WAL 里是一条记录，段写入是四块（32+32+32+4），但四块共用同一个版本号 `op_num=1`。这带来两个直接后果：崩溃恢复时要么整批重演，要么整批都没重演（因为记录只有一条）；读路径按版本去重时，批里所有点都是同一版本——不会看到「半个批次」的状态。

再看「整条操作被拒」的两种时机。如果 3 个坏点在 API 校验阶段就被拦下，整条请求 100 个点一个都不写、WAL 里也没有记录——这是最干净的拒绝。如果坏点是在 Apply 阶段才暴露（比如 raw payload 未解码，`ensure_payloads_decoded` 返回错误），WAL 记录已经存在，操作号会被记进 `failed_operation`，等待修复后重放。两种时机都不产生「批里 97 个点写进去、3 个没写」的中间状态——原子性边界是整条操作，这正是批量接口值得用的原因。

分块写还有一个容易忽略的收益。若不分块、整批持锁写 100 个点，期间的读请求全部阻塞；切块后每 32 点之间释放锁，读请求能插进来。代价是「批内点不是同一瞬间可见」——但因为版本戳相同，读路径看到的是「某点已写/未写」的二态，不会出现版本错乱。

从时钟的角度看，整条操作还有一个不易察觉的保证。`lock_and_write` 里的 `advance_clock_and_correct_tag` 与 `wal.write` 被包在同一段无 await 的临界区里——拿完两把锁之后到下一条 await 之前，时钟推进与 WAL 写入要么都做、要么都不做。源码注释明确说这是为了防止「调用方在等待锁时被取消」造成时钟推进与 WAL 记录脱节：如果先推进时钟再等锁、而调用方恰在等锁时取消，WAL 里没有记录但时钟已经认了这条操作，WAL delta 恢复就永远不会把它重发给对端。把「序列化（可取消、慢）」放在拿锁之前、把「推进时钟 + 写 WAL（不可取消）」绑在一起，是这个临界区设计的全部用意。

## 关键取舍

### 一条 WAL 记录换恢复粒度

整批序列化成一条记录，让崩溃恢复以操作为单位重演——要么整批都在，要么整批都不在。代价是单条记录可能很大（上千点），写 WAL 时一次性落盘。qdrant 选择把「批的边界」固定在操作这一层，而不是让每个点各自成为一条记录。

### 分块 Apply 换读不饿死

`UPDATE_OP_CHUNK_SIZE=32` 在 Apply 阶段切块，块间释放段锁。这让大批写入期间的读请求有机会执行。代价是批内点不是原子瞬间可见——但用相同版本号保证了「同批点状态一致」的语义，读路径的版本去重不会看到半批状态。

### 时钟推进与 WAL 写入绑在同一临界区

`lock_and_write` 先序列化、再拿锁、写失败回滚时钟。这保证「时钟认为收到的操作」与「WAL 里存在的记录」始终一致——WAL delta 恢复不会漏发或错认操作。代价是两把锁的获取顺序必须与 `load_from_wal` 严格一致，写错顺序就死锁。

### 失败按操作号记账

`failed_operation` 以 `SeqNumberType` 为键，不记点级失败。这让失败追踪与 WAL 记录一一对应，重放修复时只要按操作号移除条目。代价是无法表达「批里只有某点失败」——但批量语义本来就不允许部分成功，这个代价与语义一致。

## 边界与常见误解

**误解一：以为每个点在 WAL 里各占一条记录。** 不是。一次 `UpsertPoints` 请求包成一个 `PointOperations` 变体，`WalRawRecord::new` 把整包序列化成一条记录，批里所有点共用同一个 `op_num`。

**误解二：以为 upsert 与 delete 混在一条记录里。** 不会。它们是 `PointOperations` 的不同变体，各自占一条 WAL 记录、各有操作号，按提交顺序逐条落盘和回放。

**误解三：以为一条 WAL 记录意味着 Apply 时一把锁锁到底。** 恰恰相反。`upsert_points_impl` 按 32 点切块，块间释放段锁，让读请求能插进来。

**误解四：以为批里点会带不同版本号。** 不会。整批用同一个 `op_num` 版本戳——读路径按版本去重时看到的是一致的批状态。

**误解五：以为 Apply 失败会擦掉 WAL 记录。** 不会。记录已写入就留在 WAL 里，失败只记进 `failed_operation`，等待后续重放修复。

**误解六：以为带 filter 的操作直接进 WAL。** 不是。`is_filter_resolving` 为真时走 `submit_update_filter_resolving`，每个副本先把 filter 解析成具体点 id——WAL 里存的是确定的点集，不是会在不同时间给出不同结果的过滤条件。

**误解七：以为时钟落后只是警告。** 不是。`advance_clock_and_correct_tag` 返回 false 就直接 `ClockRejected`，操作不进 WAL；写失败时 `restore_clock` 回滚推进，保证 WAL delta 恢复的正确性。

**误解八：以为 `PointsList` 与 `PointsBatch` 是两种写法、两种 WAL 记录。** 它们是同一个 `PointInsertOperationsInternal` 枚举的两个载荷形态（行式列表与列式批次），都包在一条 `UpsertPoints` 记录里。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/shard/src/operations/mod.rs` | `CollectionUpdateOperations` / `point_ids` / `consumes_quota` | 顶层操作枚举与 id 抽取、配额判定 |
| `lib/shard/src/operations/point_ops.rs` | `PointOperations` / `PointInsertOperationsInternal` | 点操作变体与两种批次载荷 |
| `lib/collection/src/shards/local_shard/shard_ops.rs` | `submit_update` / `append_and_dispatch` / `SubmitOutcome` | 提交、WAL 写入与分发 |
| `lib/collection/src/wal_delta.rs` | `RecoverableWal` / `lock_and_write` | 整条操作序列化成一条 WAL 记录 |
| `lib/collection/src/collection_manager/collection_updater.rs` | `CollectionUpdater` / `update` / `replay` / `apply` | Apply 与回放共用骨架、失败记账 |
| `lib/shard/src/update/points/upsert.rs` | `upsert_points` / `upsert_points_impl` / `UPDATE_OP_CHUNK_SIZE` | 32 点分块写入与版本号统一 |

## 参考

- [Qdrant 官方文档：Points API](https://qdrant.tech/documentation/concepts/points/)：批量 upsert 与 delete 的接口说明。
- [Qdrant 官方仓库](https://github.com/qdrant/qdrant)：`lib/collection/src/wal_delta.rs`、`lib/shard/src/operations/point_ops.rs` 与 `lib/collection/src/collection_manager/collection_updater.rs` 的源码出处。
- [Qdrant 官方文档：WAL 与存储](https://qdrant.tech/documentation/concepts/storage/)：写前日志与崩溃恢复的用户级说明。

## 与主核 / AI 的关系

主核同样要支持批量写入与崩溃恢复，这里给出三点可借鉴的经验。

1. **把批的边界固定在操作层，而不是记录层。** 一次请求一条 WAL 记录，让回放与失败记账都以操作为单位。agent 的批量任务若要求原子性，也要把「原子单位」显式定义为整个任务，而不是让子项各自成为独立的恢复单元。
2. **持久化与执行解耦，分块执行不破坏版本语义。** WAL 整条写、Apply 分块做、版本号统一——读路径看到的是一致的批状态。agent 处理大批量任务时，可以在执行层分块让出资源，但要用统一的版本标识让外部观察者看到一致的结果。
3. **校验前置到写 WAL 之前。** 能在入口拒掉的不合法点，绝不带进持久化层；带进去的失败也要按操作号记账等待重放。agent 生成的数据写入路径应当把「入口即拒」与「持久化后重试」两条失败路径分得清清楚楚。
