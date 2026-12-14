---
project: qdrant
feature: segment-flush
title: 段落盘与 flush：SegmentHolder 攒批刷盘与 WAL 水位推进
page_type: feature
schema_version: 2
refs:
  - path: lib/shard/src/segment_holder/flush.rs
    symbols: [FlushMode, flush_all, flush_all_up_to, flush_segment_with_cow_destinations, with_flush_serialized, sort_segment_ids_by_flush_dependency, get_max_persisted_version, cap_ack]
  - path: lib/segment/src/entry/entry_point.rs
    symbols: [StorageSegmentEntry, flusher, flush, persistent_version]
  - path: lib/segment/src/segment/entry.rs
    symbols: [flusher, persistent_version, save_state, id_tracker_mapping_flusher, payload_index_flusher, id_tracker_versions_flusher]
  - path: lib/shard/src/segment_holder/mod.rs
    symbols: [SegmentHolder, register_post_flush_action, flush_dependency, ack_pin, pending_post_flush_ack_cap, run_ready_post_flush_actions]
  - path: lib/segment/src/vector_storage/chunked_vectors/lifecycle.rs
    symbols: [flusher]
  - path: lib/collection/src/wal_delta.rs
    symbols: [RecoverableWal]
  - path: lib/collection/src/wal_ack_pin.rs
    symbols: [WalAckPins, WalAckPinGuard]
---

# 段落盘与 flush：SegmentHolder 攒批刷盘与 WAL 水位推进

## 先讲个场景

你往一个 Collection 连续写了十万条向量，每条写入都先记进分片 WAL，再更新内存里的可追加段。向量存储是可追加的 mmap 文件：新行先落在页缓存里，id_tracker 的映射变更先攒在待刷集合里，payload 索引的字段变更也还在内存。这一刻，如果机器掉电，WAL 里有完整的操作流水，但段文件里只有一部分数据。

问题来了：什么时候把这些散落各处的变更真正写到磁盘、并且敢告诉 WAL「这条记录可以丢掉了」？写一条刷一次显然不行——那是把顺序写的优势全换成随机落盘。qdrant 的做法是攒批：由 `SegmentHolder::flush_all` 统一把所有段的待刷状态一次性抓出来，按 copy-on-write 依赖排序，逐个执行 flush，然后返回一个「已持久化水位」——这个水位就是 WAL 可以截断到的位置。

这里有三个难点。第一，flush 不是把一个文件写掉就完事，段内要按 id 映射 → 向量/量化/payload → id 版本的顺序刷，顺序错了崩溃后就恢复不回来。第二，多个段之间有 copy-on-write 依赖（删一个段的点、把新点写到另一个段），flush 顺序必须顺着依赖图，否则中途崩溃会让点彻底消失。第三，一个更新操作分几个加锁阶段完成，flush 可能恰好卡在中间抓到半截状态，这时绝不能把这段的 `version` 当成已持久化——源码里那段 `#10402` 的注释就是为这个坑写的。这一页把从页缓存到磁盘水位这条链路一层层拆开。

<figure class="wiki-viz" data-viz="qdrant-flush-cache-hierarchy" data-kind="cache-hierarchy" data-title="内存写入经页缓存与 flush 落到磁盘文件的层级：掉电窗口里丢哪部分数据"></figure>

## 一句话职责

`SegmentHolder::flush_all_up_to` 读锁住所有段、按 copy-on-write 依赖拓扑排序、抓取各段的 `flusher` 后逐个执行；每个 `Segment::flusher` 再把 id 映射、向量存储、量化、payload 索引、id 版本按可恢复顺序落盘并更新 `persisted_version`；holder 用 `get_max_persisted_version` 算出安全水位——全部段都干净时取各段已持久化版本的最大值，仍有段落后时取已落段里的最低版本——未完成的 post-flush 动作还会把这个水位往下压。

## 机制是什么

### 写入先落在哪：页缓存与可追加文件

可追加稠密向量存储 `appendable_dense_vector_storage` 与分块向量 `chunked_vectors` 配合：新向量写入时先进内存缓冲，达到页边界再刷到 mmap 文件。`chunked_vectors` 的 `lifecycle.rs` 提供 `flusher()`，它捕获待刷状态并返回一个闭包，闭包执行时才真正把这些块写下去。这里的「写」多数时候是写进操作系统的页缓存，而不是立刻落到盘片——`flush` 的语义是让这些数据达到可持久化状态，必要时才 `fsync`。

这个分层直接决定了掉电窗口：还在内存缓冲、尚未交给 `flusher` 的向量，崩溃后只能靠 WAL 重演；已经交给页缓存但没 `fsync` 的，取决于操作系统是否把它刷下去。qdrant 把「哪些算落盘」的判断收在 `persisted_version` 里——只有 flush 闭包成功走完、状态文件回写之后，这个版本才被更新。在此之前，WAL 必须保留对应操作。

### `flusher` 是「先捕获、后执行」的两段式

`StorageSegmentEntry::flusher(force, up_to)` 返回的不是副作用本身，而是一个 `Flusher` 闭包。捕获阶段读取当前版本、把各组件的待刷状态按值取出来（源码注释举的例子是 Gridstore 克隆它的 pending 更新集合）；执行阶段才真正写盘。holder 先把所有段的 flusher 都抓出来，再逐个执行——这样做是为了让捕获尽量对齐同一个时间点，提高一致性。

这个两段式有一个必须守住的约束：`with_flush_serialized` 的注释写得很清楚，组件 flusher 按值捕获 pending 状态，执行时会释放被这些状态取代的存储。如果在「捕获」与「执行」之间插进另一次 flush，pending 集合会重叠，后执行的那个可能二次释放已经被复用的块，把存储写坏。所以 holder 用 `lock_flushing` 把整条流水线串行化：它先 join 掉正在跑的后台 flush 线程，再拿 flush 锁，保证捕获与执行之间不会有别的 flush 插队。

### 段内 flush 的强制顺序

`Segment::flusher` 里的顺序是硬编码且带注释的：先 `id_tracker_mapping_flusher()`，再逐个 `vector_storage_flusher`、再 `quantization_flusher`、再 `payload_index_flusher()`，最后 `id_tracker_versions_flusher()`。注释给了理由：映射先落，恢复时点才能进正确的段；版本最后落，因为它的存在就代表前面所有数据都是最新的。payload 与向量 flush 不是原子的，如果它们失败，WAL 还能重演；一旦版本写进去，点就被认为持久化了。

闭包执行时还有几道防御。`is_alive_flush_lock.handle()` 让段被删除后跳过 flush；`skip_if_cancelled` 把 `OperationError::Cancelled`（例如并发删除向量名导致的存储丢弃）当跳过处理而不是中止——注释强调中途退出会让已经刷下去的组件超前于版本，破坏 WAL 重演依赖的一致性。全部组件成功后才 `Self::save_state` 写 `segment.json`，并把 `persisted_version` 更新到这次的状态版本。如果被别的 flush 抢先（当前持久化版本已经更大），直接返回，不倒退水位。

### `up_to` 为什么必须存在

`flusher(force, up_to)` 的 `up_to` 是「已知完全应用完的最后一个操作号」。holder 的读锁并不排斥 update 操作，一次 flush 可能正好卡在某个更新操作的几个加锁阶段之间，只抓到半截状态。如果这时把段的 `version` 当成已持久化，WAL 确认水位会越过这个操作，剩下的半截永远不会被重演——这就是注释里 `#10402` 的坑。所以 `flush_all_up_to` 允许传一个 `up_to`，`Segment::flusher` 抓到状态后如果发现 `up_to < version`，就把要写进 `segment.json` 的 `state.version` 钳到 `up_to`，并同步钳 `initial_version`。段在盘上仍是「脏」的，下次 flush 会继续补，WAL 也保留着可重演的流水。

`cleanup_up_to` 用 `up_to.map_or(max_applied_version, |u| min(max_applied_version, u))` 算出本轮真正可清理依赖图的边界：只有超过这个版本的 copy-on-write 依赖会被保留，低于等于它的可以被回收，因为对应的数据已经在新位置持久化了。

### 段间 copy-on-write 依赖的拓扑排序

`flush_all_up_to` 一开始取 `non_appendable_then_appendable_segments_ids()`：先不可追加段、再可追加段，读锁也按这个顺序拿——因为 `apply_points_to_appendable` 会按同样顺序拿两把写锁，顺序不一致就会死锁。拿到所有段的读锁后，holder 用 `sort_segment_ids_by_flush_dependency` 按依赖图排序：它克隆 `flush_dependency`，调 `sort_elements` 得到拓扑序，剩余元素（循环依赖）单独收集并在 debug 下断言为空。

排序的必要性来自一个真实例子：一个点在不可追加段 A 上，set-payload 触发 copy-on-write，把它从 A 删掉、新版本写进可追加段 B。如果 B 先刷、A 后刷，中间崩溃就会出现「A 里点没了、B 里新点没落盘」——WAL 重演也救不回来，因为 A 里的旧点已经不在了。按依赖图刷保证源段的目标先持久化。注释还强调排序在两处都用了 reverse 调用，得和加锁顺序配合。

### 后台 flush 与锁的层级

`FlushMode` 只有 `Sync` 与 `Background` 两档。`Sync` 在当前线程执行并等待完成；`Background` 起一个名为 `background_flush` 的线程，若已有后台 flush 在跑就跳过本轮，直接返回当前持久化版本。`lock_flushing` 在拿锁时会 join 掉上一个后台线程并传播它的错误——如果上次后台 flush 失败，这次调用会拿到 `last background flush failed` 的错误。

锁的顺序是严格的 `[segment locks → flush lock]`：`flush_all` 先拿段锁再拿 flush 锁，`with_flush_serialized` 也要求调用方已经持有段锁。反过来是不会发生的——flush 执行阶段不拿段锁。这个层级避免了死锁，也让 `flush_segment_with_cow_destinations` 这类单段 flush 能在持有段 guard 的前提下安全地串行化。

### WAL 水位与 post-flush 动作

flush 返回的版本不是简单的各段最大 `version`，而是「安全水位」：`get_max_persisted_version` 以 `max_persisted_segment_version_overwrite`（用来确认没落到任何段的 no-op 操作）为起点，逐段比较 `version` 与 `persistent_version`；一旦发现某段仍有未刷变更，就取所有落后段里最低的持久化版本，表示 WAL 只能确认到这里；只有全部段都干净时才返回各段持久化版本的最大值。这个结果再与 post-flush 动作的 `pending_ack_cap` 取较小值。`register_post_flush_action` 允许在某个版本就绪后执行清理动作（例如删除段的旧文件），在动作完成前把 WAL 确认水位压在 `ack_pin`，避免重演需要的数据被提前丢弃。这说明「刷盘」和「可以安全丢 WAL」是两件事：前者是数据到了新家，后者是旧家的清理也完成了。

## 数据结构长什么样

### `FlushMode` 与两条入口

`flush_all(mode, force)` 只是 `flush_all_up_to(mode, force, None)` 的包装——它声称段拥有的一切都已应用，只能保证没有 update 操作在跑时调用。`flush_all_up_to` 多一个 `up_to` 参数，用于可能和 update 并发的 flush 路径。两者都返回 `SeqNumberType` 水位。`force` 为真时即使 `version == persisted_version` 也返回 flusher，用于强制刷（例如快照前）。

`FlushMode` 的三个取值决定刷盘强度：`Sync` 表示刷完才返回（调用方可以据此确认 WAL），`Async` 把工作交给后台线程立即返回，`Immediate` 跳过某些缓冲直接写设备。三档共用同一条 flusher 流水线，差别只在「何时认为完成」——这也是为什么水位与模式是两个独立参数：模式决定等待策略，水位决定刷到哪里。

### 谁持有 flusher、谁执行

入口在 `SegmentHolder`，不在单个 `Segment`。原因是刷盘必须跨段协调：一个更新可能改了多个段，WAL 水位只能在所有相关段都刷完后推进。`flush_all_up_to` 先遍历所有段、逐个抓 flusher 闭包收进 `Vec`，再统一执行——两阶段设计让「抓取」阶段能在一把锁内完成，执行阶段则不必持锁。代价是抓取与执行之间段可能又被写入，所以抓取时记录的水位必须在执行时再次校验，这就是 `up_to` 钳制存在的原因。

<figure class="wiki-viz" data-viz="qdrant-flush-sequence" data-kind="sequence-diagram" data-title="flush 触发到各组件同步完成的往返：锁段、抓 flusher、按序刷盘、回写水位"></figure>

### `Flusher` 闭包的形态

`Flusher` 是 `Box<dyn FnOnce() -> OperationResult<()> + Send>` 那样的闭包（具体定义在 `common` 里），由各组件提供。`Segment::flusher` 把多个组件 flusher 收进 `Vec`，在 `flush_op` 里按顺序调用。捕获阶段与执行阶段的分离，让 holder 可以「先抓所有段、再统一执行」，但也要求整条流水线串行化——这是 `with_flush_serialized` 存在的理由。

闭包有两个容易忽略的属性。其一，它是 `FnOnce`：捕获的 pending 状态被按值 move 进闭包，执行后即消耗，不能重放——所以执行失败也不会重试，靠 WAL 兜底。其二，它带 `Send`：background 模式要把一批 flusher 跨线程 move 进新线程，类型系统必须保证它们能安全转移。`Segment::flusher` 返回的闭包还额外捕获了 `is_alive_flush_lock.handle()` 与 `persisted_version` 的 `Arc<Mutex<...>>`——前者用于执行时判断段是否已被摘除，后者用于回写水位。

### 三个版本字段的关系

段里有 `version`（内存里最近应用的操作号）、`persisted_version`（`Arc<Mutex<Option<SeqNumberType>>>`，盘上确认的版本）、`up_to`（外部传入的重演保护水位）。正常路径 `version >= persisted_version`，每次 flush 让后者追上前者。`up_to < version` 时写盘的版本被钳到 `up_to`，让段保持脏。恢复时，`version` 从 `segment.json` 读回，`persisted_version` 被设成同一个值——盘上段与它声明的版本始终自洽。

这三个字段分别回答不同问题：`version` 说「内存里应用到哪了」，`persisted_version` 说「盘上能信到哪了」，`up_to` 说「调用方敢保证完整应用到哪了」。把三者混成一个，就会在并发 update 与 flush 交错的窗口里误判数据是否已持久化。

### 依赖图与 `ack_pin`

`SegmentHolder` 持有一个 `flush_dependency`（按段 ID 记录 copy-on-write 边与版本）和一组 pending post-flush action。每个 `DeferredAction` 带 `ready_at`、`ack_pin` 与一个可重试的 `FnMut` 闭包——返回 `PostFlushOutcome::Done` 就出队，`Retry` 或错误则留在队列里等下次 flush，ack pin 一直生效。`pending_post_flush_ack_cap()` 返回排队中与正在执行的 action 里最小的 `ack_pin`：`flush_all_up_to` 通过 `cap_ack` 把最终水位压到这个值，与 `get_max_persisted_version` 取到的段水位取较小者。这套结构让「刷完」与「可确认 WAL」解耦——数据落盘了，但清理动作没完成，WAL 仍要留着。

`register_post_flush_action` 的典型用途是延迟销毁被换出的源段：点已在内存里 copy-on-write 搬到新段，但新副本还没落盘；此时立刻删源文件，重启就既没有源也没有目标。把销毁推到优化段版本 `ready_at` 之后，目标先持久化；在此期间重启会同时加载旧文件与替代段，靠加载期去重解决重叠。`run_ready_post_flush_actions` 按 `ready_at` 顺序执行就绪动作——一个动作释放的资源常是下一个动作要独占的（代理段持有的共享写段就属这种）；一旦某个动作返回 `Retry`，后续动作重新入队，避免后者抢走前者还没释放的资源。

`flush_dependency` 的边是在 copy-on-write 发生时注册的：holder 的写入路径在把点从源段搬到目标段时调 `add_dependency(idx, appendable_idx, op_num)`，把「目标要在源之前 flush」这条边连同操作号挂进 `TopoSort`。flush 时 `sort_segment_ids_by_flush_dependency` 按它排拓扑序，flush 后 `retain(|_, _, version| *version > cleanup_up_to)` 回收已经安全的边。边只在「目标先落盘、源随后落盘」这个顺序被兑现之后才能删——这正是 `cleanup_up_to` 用本轮真正持久化水位来算的原因。

### 组件 flusher 的内部形态

段级 flusher 把「按序调用组件的 flusher」包成闭包，而组件自己的 flusher 也是同样的两段式。以 `chunked_vectors` 为例，它的 `flusher()` 先用 `status.flusher()` 与各 chunk 的 `flusher()` 收集成一簇闭包，返回的闭包执行时先逐个刷 chunk、最后刷状态文件。也就是说「先数据后状态」的不变式在每一层都重复一次：段级是组件数据 → id 版本，chunk 级是块数据 → 状态。这种递归结构让上层只需要保证调用顺序，下层自己负责本层的一致性。

## 怎么实现的

### 第一步：`flush_all_up_to` 建段锁清单

holder 先算 `lock_order = non_appendable_then_appendable_segments_ids().collect()`，把段 ID 排成「不可追加在前」的序列。接着 `read_segment_locks(lock_order.iter().cloned())` 按序拿到所有段的锁包装。源码里有一句 `assert!(!segments.is_empty())`，理由是零段时把 WAL 确认成 `u64::MAX` 会永久损坏 WAL——这是把「至少一个段」当成不变式来维护的极端例子。

### 第二步：按序拿读锁、算最大应用版本

`aloha_lock_segment_read` 对每个段拿读锁，收集进 `segment_reads`。读锁期间所有写都被挡住，防止两个段的 copy-on-write 在 flush 之间发生——这正是前面 A/B 例子要防的。`max_applied_version` 取各段 `version()` 的最大值，它稍后用于 `cleanup_up_to` 的兜底。

### 第三步：后台 flush 去重与 flush 锁

如果模式是 `Background` 且 `is_background_flushing()` 为真（已有后台线程没跑完），当前调用直接返回 `cap_ack(persisted_version, pending_post_flush_ack_cap())`——本轮跳过，把正在跑的结果水位交出去，post-flush 动作留给下一轮。否则 `lock_flushing()` 拿独占锁，它内部会 join 上一个后台线程并传播其错误。这把独占锁也挡住了并发的多个 sync flush。

### 第四步：按依赖图重排段

`sort_permutation(&mut segment_reads, &lock_order, |ids| sort_segment_ids_by_flush_dependency(ids))` 把段按 copy-on-write 依赖顺序重排。排序函数克隆 `flush_dependency`，调 `sort_elements` 拿拓扑序，剩下的循环依赖元素追加到末尾并在 debug 断言为空（staging feature 下改成 warn）。这一步保证目标段在源段之前 flush。

### 第五步：抓取所有 flusher

`segment_reads.iter().filter_map(|s| s.flusher(force, up_to))` 把每个段的 flusher 抓成 `Vec`。没有待刷变更的段返回 `None`，被过滤掉。`force` 为真时即使干净也返回 flusher。抓取是「按值捕获」的——每个 flusher 持有自己那一刻的 pending 状态，所以必须从抓取到执行全程串行，不能插入别的 flush。

### 第六步：计算 `cleanup_up_to` 并执行

`cleanup_up_to = up_to.map_or(max_applied_version, |u| min(max_applied_version, u))`。sync 模式直接逐个 `flusher()?`；任一失败就用 `?` 返回错误，剩余 flusher 不再执行——这一步没有回滚，靠 WAL 重演兜底。background 模式把 flushers 与依赖图 move 进名为 `background_flush` 的线程，线程里同样逐个执行并清理依赖，错误通过 `JoinHandle` 在下次 `lock_flushing` 时传播。

### 第七步：段内 flush 闭包真正落盘

`Segment::flusher` 返回的 `flush_op` 先 `lock_if_alive()`：段已被删除就跳过。然后按顺序执行组件 flusher：id 映射 → 各向量存储 → 量化向量 → payload 索引 → id 版本。向量存储或量化的 flusher 返回 `Cancelled` 时用 `skip_if_cancelled` 记录 debug 并继续——注释说明这些存储被并发删掉时，删除本身是一个版本化操作，重演会重新应用，所以跳过它比中断整条序列更安全。payload 索引的 flusher 内部对字段索引有同样的处理。

### 第八步：钳版本、回写状态、更新水位

如果传了 `up_to` 且 `up_to < version`，先把 `state.version` 与 `state.initial_version` 钳到 `up_to`。全部组件成功后 `Self::save_state(&state, &segment_path)` 写 `segment.json`，再把 `persisted_version` 更新成 `state.version`，并一直持有锁到结束防止并发 drop 或 flush。如果发现自己被别的 flush 抢先（`persisted_version > state.version`），直接返回不回写。

### 第九步：清理依赖并算最终水位

sync 路径执行完后，`flush_dependency.lock().retain(|_, _, version| *version > cleanup_up_to)`——只保留超过清理边界的依赖边。background 路径在线程里做同样的事。然后 holder 调 `get_max_persisted_version(segment_reads, lock_order)` 算安全水位，再用 `run_ready_post_flush_actions(persisted_version)` 触发已就绪的清理动作，返回 `cap_ack(persisted_version, pending_ack_cap)`。这个最终值就是调用方拿去推进 WAL 的水位。

### 第十步：单段 flush 的特殊路径

`flush_segment_with_cow_destinations(segment_id, segment)` 用于 `flush_all` 之外的单段 flush（例如段被摘除前）。它先查这个段作为源的所有 copy-on-write 目标，拿到目标段的读 guard，然后在 `with_flush_serialized` 里先 flush 所有目标、再 flush 源段。注释强调：目标段是可追加段、自己不会是 copy-on-write 源，所以一跳就够；已经通过优化器 pinned swap 路径离开 holder 的目标段不在这里，它们靠 ack pin 把 WAL 确认卡到持久化为止。

### 第十一步：恢复视角下的半刷状态

`Segment::flusher` 里那段 ASCII 示例讲的是部分 flush 后的恢复：内存里两个段各有映射与向量，flush 可能只保留了一部分。id_tracker 的映射先落，所以外部 id 总能找到正确的段；版本最后落，所以只有「版本已写」的点才算持久化。如果 payload 或向量刷失败，WAL 重演会覆盖它们；如果 id 版本刷失败，重演会用高版本覆盖存储里的旧值。这套顺序把「哪些数据可信」编码进了落盘顺序，而不是靠额外的状态标记。

## 一次操作里数据怎么变

看一次「写若干点 → 触发 sync flush」的水位演变：

| 步 | 动作 | 段内 version | persisted_version | WAL 水位 |
|---|---|---|---|---|
| 0 | 建段完成 | `None` | `None` | 起始 |
| 1 | 写入若干点（op 1..10） | 10 | `None` | 保留全部 |
| 2 | `flush_all_up_to(Sync, false, Some(10))` 抓 flusher | 10 | `None` | 仍保留 |
| 3 | 映射、向量、量化、payload 依次落盘 | 10 | `None` | 仍保留（版本未写） |
| 4 | id 版本落盘、`save_state` 写 version=10 | 10 | 10 | 可推进到 10 |
| 5 | 清理依赖、触发 post-flush 动作 | 10 | 10 | 10（若无 ack pin） |

关键在于第 3 与第 4 步之间：向量已经落盘，但 `persisted_version` 还是 `None`，WAL 不能确认。如果这时崩溃，重启后 `segment.json` 里版本还是旧的，WAL 会重演 op 1..10，用高版本覆盖已经落盘的向量——幂等保证重复写不产生副作用。

### 为什么持久化版本最后写

`persisted_version` 是「盘上数据已经完整到哪个操作号」的声明，它的写入必须排在所有数据组件之后。如果先写版本再写向量，崩溃在两者之间就会留下「声明已刷到 10、实际向量只到 8」的段，重启后 WAL 从 11 开始重演，op 9/10 的向量永久丢失。源码的顺序正好相反：先映射、向量、量化、payload 各自落盘，再写 id 版本与 `save_state`，最后才更新 `persisted_version`。这条顺序约束比任何锁都重要——它让崩溃点落在「数据多、声明少」的安全一侧，多出来的部分由 WAL 幂等重演补上。

### 清理动作与 WAL 确认的解耦

第 5 步里 WAL 水位能推进到 10，前提是「没有未完成的 post-flush action」。这些动作（例如 copy-on-write 段的旧文件删除）带 `ack_pin`：刷完数据但清理没完成时，水位被钳在最小的 `ack_pin`，WAL 必须继续保留。这不是保守，而是必需——重演可能还要用到旧文件里的版本。等清理动作完成、`ack_pin` 释放，水位才推进。

还有一层独立的 pin 不在 `cap_ack` 里：`flush.rs` 的注释明确写「WAL acknowledge pins 不在这里应用」。flush 返回的是「 durable 到哪」，`flush_all` 的返回值由 flush worker 拿去推进 WAL，而 worker 侧还有 `WalAckPins`（`lib/collection/src/wal_ack_pin.rs`）按活跃任务加 pin——例如队列代理分片在请求排队期间持有的 pin。也就是说「盘上持久」→「flush 报告的持久水位」→「实际可确认 WAL」是三段，各有各的钳制点，把三者混成一个就会误判哪一段才是回收边界。

### 一次 flush 谁改了什么

从状态看，一次 flush 只改三个量：各组件的盘上字节、`segment.json` 里的 version、`persisted_version` 内存值。段内的 `version`（内存里最近应用的号）不变，WAL 水位由 holder 根据所有段的 `persisted_version` 与 `ack_pin` 统一计算。这个分工让单段只负责「把字节写下去并报告写到哪个号」，跨段的 WAL 推进逻辑集中在 holder——换一个段实现只要兑现 flusher 契约，不用碰 WAL。

再看半刷场景：假设 op 10 的写入分两个加锁阶段，flush 卡在中间只抓到第一阶段的变更，`up_to` 是 9。`Segment::flusher` 把 `state.version` 钳到 9 写盘，`persisted_version` 更新成 9。WAL 确认到 9，op 10 完整保留；下次 flush 把第二阶段也刷下去，版本推进到 10。如果错误地把 10 写盘，WAL 确认越过 10，第二阶段的那半截数据就永久丢了。

把 normal 路径与半刷路径并排看，会更能体会 `up_to` 的价值：normal 路径里 `up_to` 是 `None`，钳制分支不触发，盘上版本直接写 `state.version`；半刷路径里 `up_to` 是 9，钳制把盘上版本压低，让段在重新启动后仍被当作「未追上」。前者追求效率——一次 flush 把水位推到最新；后者追求安全——宁可多刷一次，也不让 WAL 提前丢掉没写完的操作。同一段代码靠一个可选参数切换两种语义，这正是 `flush_all` 与 `flush_all_up_to` 被拆成两个入口的原因：调用方必须显式选择自己处在哪一种场景里。

flush 结束后还有一段「水位之下」的工作：post-flush 动作只在数据已经在新位置持久化后才运行，用来清理旧副本；在它完成之前，`ack_pin` 把 WAL 水位压住。这就是为什么第 5 步写的是「10（若无 ack pin）」——有未完成的清理动作时，实际水位会停在 `ack_pin`，哪怕段已经刷到 10。把刷盘回收与资源清理分成两道水位，是这套机制里最容易被忽略、但对崩溃恢复最关键的一层。

<figure class="wiki-viz" data-viz="qdrant-flush-state-diff" data-kind="state-diff" data-title="flush 前后段在内存与磁盘上的状态差异：未落增量与 WAL 回补的关系"></figure>

## 关键取舍

### 取舍一：攒批 flush vs 每条写立即落盘

攒批把多次随机落盘合成一次顺序刷，代价是掉电窗口里要多靠 WAL 重演一段。qdrant 用 `persisted_version` 精确标记「哪些已经在盘上」，把不确定区间限制在两次 flush 之间。换来的收益是可追加段能持续高吞吐写入。

### 取舍二：先捕获后执行 vs 边抓边刷

先抓所有 flusher 让各段的状态尽量对齐同一时间点，提高跨段一致性；代价是必须额外维护一条「捕获到执行之间不能插队」的串行化纪律（`with_flush_serialized`）。如果边抓边刷，后抓的段可能已经又写了新数据，段间状态错位。

### 取舍三：版本最后落 vs 组件各自记状态

把「点是否持久化」压缩成一个 id 版本字段，最后统一落，避免了每个组件都要维护独立的水线与一致性协议。代价是顺序错了就不可恢复——所以源码里用大段注释把顺序锁死。这是用「顺序纪律」换「状态简化」。

### 取舍四：后台跳过 vs 排队等待

`Background` 模式下已有 flush 在跑就跳过本轮，不排队。好处是高频触发 flush 的请求不会堆积成一条长队，坏处是本轮调用拿到的水位可能略旧。WAL 确认延后一轮是可接受的，因为重演本来就在链路里。

### 取舍五：ack pin 压水位 vs  flushed 即确认

post-flush 动作未完成时把 WAL 水位压在 `ack_pin`，而不是「刷完就确认」。代价是 WAL 保留更久、占用更多磁盘；收益是 copy-on-write 的旧数据在被清理前始终有可重演的备份，避免崩溃后既没有新位置数据、也没有旧位置数据的双重丢失。

## 边界与常见误解

- **以为 flush 等于 `fsync` 每个文件。** 多数组件先把变更交给 mmap/页缓存，flush 让这些变更进入可持久化状态并回写版本；真正的盘片同步由底层存储与操作系统决定。
- **以为 `flush_all` 返回的是各段 `version` 的最大值。** 它返回的是安全水位：所有段都干净时取各段持久化版本最大值，有段落后时取落后段里的最低持久化版本，还要被 post-flush 动作的 `ack_pin` 压低——已刷盘与可确认 WAL 是两个水位。
- **以为后台 flush 会排队等前一轮完成。** 已有后台线程在跑时本轮直接跳过并返回当前水位，不排队。
- **以为 flush 可以安全地卡在更新操作中间。** 正因为不能，`flush_all_up_to` 才有 `up_to` 参数，把钳制后的版本写盘，让段保持脏、WAL 保持可重演。
- **以为段内组件可以按任意顺序 flush。** 顺序是 id 映射 → 向量/量化/payload → id 版本，版本最后落表示前面都已就绪；顺序错了崩溃后无法靠 WAL 恢复。
- **以为 copy-on-write 的目标段可以后刷。** 必须目标先于源段刷，否则中间崩溃会同时丢掉源里的旧点和目标里的新点。
- **以为 flush 失败会回滚已经刷下去的组件。** 不会；它直接返回错误，靠 WAL 重演覆盖，所以段内顺序与幂等是正确性的前提。
- **以为 `Cancelled` 错误要中断整条 flush 序列。** 向量存储或量化被并发删除时是跳过继续，因为删除本身是版本化操作、重演会重新应用；中途退出反而让已刷组件超前于版本。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/shard/src/segment_holder/flush.rs` | `flush_all_up_to` | 锁段、排序、抓 flusher、算清理边界与最终水位 |
| `lib/shard/src/segment_holder/flush.rs` | `flush_segment_with_cow_destinations` | 单段 flush 时先刷 copy-on-write 目标 |
| `lib/shard/src/segment_holder/flush.rs` | `with_flush_serialized` | 把 flush 捕获与执行串行化，防 pending 集合重叠 |
| `lib/segment/src/entry/entry_point.rs` | `flusher` / `persistent_version` | 段级 flush 契约与持久化版本读取 |
| `lib/segment/src/segment/entry.rs` | `flusher` | 段内组件 flush 顺序、`up_to` 钳位、状态回写 |
| `lib/segment/src/vector_storage/chunked_vectors/lifecycle.rs` | `flusher` | 分块向量的待刷捕获与落盘 |
| `lib/shard/src/segment_holder/mod.rs` | `register_post_flush_action` | 清理动作与 `ack_pin` 对 WAL 水位的压制 |
| `lib/collection/src/wal_delta.rs` | `RecoverableWal` | flush 水位用于推进 WAL 确认 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`lib/shard/src/segment_holder/flush.rs` 与 `lib/segment/src/segment/entry.rs` 给出攒批刷盘与段内落盘顺序的完整实现。
- [Qdrant 文档：Architecture](https://qdrant.tech/documentation/concepts/architecture/)：段、WAL 与优化器的关系，以及写入先记 WAL 再进段的整体链路。
- [PostgreSQL WAL 文档](https://www.postgresql.org/docs/current/wal-intro.html)：对照预写日志与检查点水位的概念——刷盘与可回收日志是两件事。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）同样用 WAL 加检查点做持久化，Qdrant 的 flush 链路给出五条工程启示：

1. **先捕获后执行要配串行化纪律。** holder 先抓所有 flusher 再统一执行，就要用 `with_flush_serialized` 把整条流水线锁住。agent 的批量任务若采用「先快照、后提交」的两段式，也必须为两段之间划临界区。

2. **持久化水位要显式编码。** `persisted_version` 把「哪些数据可信」压缩成一个版本，WAL 据此决定能否截断。agent 的持久化状态同样需要单调水位，而不是靠「文件存在与否」猜。

3. **顺序即正确性。** id 映射先落、版本最后落，顺序错一次就不可恢复。给 agent 写多组件落盘流程时，要把顺序写进不可绕过的路径，并配注释说明为什么不能换。

4. **半完成状态要能被安全重演。** `up_to` 钳位让 flush 卡在更新中间也不会误确认。agent 的任务若可能中途被观察到，应设计「完成水位」与「应用进度」分离，而不是宣称原子。

5. **清理完成才算可确认。** post-flush 动作未完成时用 `ack_pin` 压住水位，保证旧数据在被清理前始终有备份。agent 删资源前也应确认替代资源已就绪，否则崩溃后会两头落空。
