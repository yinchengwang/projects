---
project: chroma
feature: wal3-garbage-collector
title: WAL3 Garbage 与 GarbageCollector：游标下界如何圈定可删片段
page_type: feature
schema_version: 2
refs:
  - path: rust/wal3/src/gc.rs
    symbols: [GarbageCollectionState, Garbage, GarbageCollector, GARBAGE_PATH, from_manifest_and_garbage, prefixed_paths_to_delete, drop_fragment, drop_snapshot, replace_snapshot, collected_uuids]
  - path: rust/wal3/src/writer.rs
    symbols: [garbage_collection_cutoff, garbage_collect_phase0_reset_garbage, garbage_collect_phase1_compute_garbage, garbage_collect_phase2_update_manifest, garbage_collect_phase3_delete_garbage, garbage_collect, delete_paths_in_batches]
  - path: rust/wal3/src/lib.rs
    symbols: [GarbageCollectionOptions, uuid_grace_period_secs, ThrottleOptions]
  - path: rust/wal3/src/cursors.rs
    symbols: [CursorStore, INTRINSIC_CURSOR]
  - path: rust/wal3/src/interfaces/mod.rs
    symbols: [ManifestPublisher, ManifestConsumer]
---

# WAL3 Garbage 与 GarbageCollector：游标下界如何圈定可删片段

## 先讲个场景

一个长期运行的集合，日志片段不断追加到对象存储上。写入方用 `LogWriter` 一批批上传 parquet，读方用 `LogReader` 从清单里按位点扫。运行一个月后，storage 前缀下躺着几万个片段文件，绝大多数的最右端点位早已被所有消费者读过。这些旧片段既不能由读方访问（没有任何游标还指向它们），又持续占用存储与清单体积——清单要列出所有片段与快照指针，读取清单的请求每次都要把这份越来越大的 JSON 拉下来。

问题来了：删除旧片段看似简单，实则危险。第一，删除必须有一个"所有人都已越过"的下界，否则某个落后的消费者正要读的片段被删掉，日志就出现空洞。第二，删除计划一旦算出来，执行删除时清单可能已被另一次写入更新，计划引用的片段编号可能不再对应同一批文件。第三，复制模式下片段用 UUID 标识，可能存在"已经上传到存储、但还没写进清单"的孤儿片段，它们看起来可删，其实可能是正在写入的在途数据。

`GarbageCollector` 就是把这三件事拆开处理的机制：先在 phase 0 复位旧的删除计划，再在 phase 1 由一个游标下界算出 `Garbage` 并把它作为文件落到对象存储、返回一个 `GarbageCollectionState` 令牌，接着 phase 2 更新清单让删除生效，最后 phase 3 拿着令牌校验世代一致后才真正删文件。这一页讲的正是这份令牌如何把"算计划"和"删数据"两段隔开，以及 `GarbageCollectionState` 里的 `collected_uuids` 集合为什么是安全删除在途片段的关键。

<figure class="wiki-viz" data-viz="chroma-gc3-relate" data-kind="graph-relate" data-title="GarbageCollectionState 的指向关系：generation 令牌、collected_uuids 与 Garbage 各字段指向谁"></figure>

## 一句话职责

`GarbageCollector` 是 WAL3 里以四阶段协议回收旧片段的编排器：phase 0 复位残留的 `gc/GARBAGE` 文件，phase 1 用所有游标与内建游标的最小位点做下界算出 `Garbage` 并落盘，返回一个携带 ETag 的 `GarbageCollectionState` 令牌，phase 2 把删除应用到清单，phase 3 校验令牌世代未变后按批删对象、再复位垃圾文件——整套设计让"位点下界"成为唯一的可删判据，并用令牌把计划与执行绑定，避免并发运行互相顶替。

## 机制是什么

### 回收判据：所有游标位点的最小值加内建游标

`garbage_collection_cutoff` 是整个回收的起点。它新建一个以 `"garbage_collection_cutoff"` 命名的 `CursorStore`，遍历 `cursors.list()` 返回的每一个游标名，逐个 `load` 出 `CursorWitness`，从中取出 `cursor.position`，然后取所有位置的最小值。注释写得很直白：如果没有任何游标，函数必须报错返回——它不可能替不存在的消费者决定"大家都读到了哪里"。取完普通游标后，它还会读清单后端里的内建游标（intrinsic cursor），同样用最小值合并进来。这个内建游标由 `INTRINSIC_CURSOR` 命名，是 compaction 这条内部流水线自己的位点，即使没有外部消费者，系统也有一条下界可用。

得到 `collect_up_to` 后，phase 1 还会把它和调用方传入的 `keep_at_least` 再取一次最小：`let cutoff = keep_at_least.min(cutoff)`（未提供时直接用 cutoff）。这是第二道保险：即便游标已经很靠后，调用方仍可以额外要求"至少保留到这个位点"，比如在调试或回滚窗口里临时抬高下界。两道 min 合起来的语义是：**可删上界永远不超过任何一个还在使用的位点**。

### Garbage 是一份可被检查的删除计划，不是一次性的内存决定

`Garbage` 结构体有九个字段。核心是 `fragments_to_drop_start` 与 `fragments_to_drop_limit` 这一对连续编号区间，`setsum_to_discard` 是要丢弃的内容摘要和，`first_to_keep` 是删除后的新起点。快照侧有 `snapshots_to_drop`（要整个删掉的快照指针）、`snapshots_to_make`（删掉部分片段后要重建的快照）、`snapshot_for_root`（重建后挂回根的指针）。复制模式另有 `fragments_to_drop_uuid_limit`、`fragments_are_uuids` 两个字段，专门处理 UUID 标识片段的删除边界。

`Garbage::new` 从清单、快照缓存、清单发布者和 `first_to_keep` 算出这份计划。它先把清单里 `limit <= first_to_keep` 的快照与片段筛出来，再找出 `(start..limit)` 横跨这个位点的快照——最多只能有一个横跨，否则报 `CorruptGarbage`。随后对每个要删的快照调用 `drop_snapshot`，对每个要删的片段调用 `drop_fragment`，对横跨的快照调用 `replace_snapshot` 做拆分。三个函数都把各自的 `setsum` 累加进 `drop_acc`，末尾做一个关键校验：`drop_acc != ret.setsum_to_discard` 就报 `ScrubError::CorruptGarbage("setsums don't balance")`。这一步把"计划漏掉了某段数据"变成可检测的错误，而不是静默地删多或删少。

### 快照递归删除与拆分：为什么 GC 要重建快照树

快照在 WAL3 里是一棵指向子快照和片段的树。`drop_snapshot` 先从 `SnapshotCache` 取快照，缓存未命中就回退到 `manifest_publisher.snapshot_load`，两者都没有就报 `MissingSnapshot`。拿到后递归处理它引用的每个子快照，再处理它持有的每个片段，全部累加后比对快照自己的 `setsum`：相等才把该指针压进 `snapshots_to_drop`，否则报 `CorruptSnapshotDrop`。递归保证了删除一个高位快照时会把它整棵子树持有的所有片段都纳入计划。

`replace_snapshot` 处理横跨下界的那一个快照：把片段分成 `limit <= first_to_keep` 的丢弃组和其余保留组，把子快照分成整段丢弃、横跨待拆、整段保留三组，并断言"丢弃片段"与"拆分快照"不能同时出现。拆分后生成一个新快照放进 `snapshots_to_make`，返回新的根指针。这就是为什么 GC 不只是"删文件"——为了让剩余数据仍能从清单根节点可达，它必须在删除前先构造并写入一棵裁剪过的快照树。

### 三段编号片段的连续性约束

`drop_fragment` 对顺序编号片段（`FragmentIdentifier::SeqNo`）有严格的连续性要求：第一个被删的片段编号写入 `fragments_to_drop_start`，同时把 `fragments_to_drop_limit` 设为它的后继；之后每个片段的编号必须等于当前 `limit`，否则报 `NonContiguousFragments`（带 `expected` 与 `got` 字段）。这个约束让 `prefixed_paths_to_delete` 可以直接用 `(start..limit)` 的范围展开成一段连续的文件路径，不必逐个存路径，也让"跳号"这种清单被篡改或片段丢失的情况当场暴露。UUID 编号片段走另一条分支：只维护 `fragments_to_drop_uuid_limit` 为已见 UUID 的最大值，不要求连续。

### 四阶段协议：计划落盘、令牌绑定、清单应用、对象删除

`GarbageCollector` 对外只暴露 `open`、`garbage_collect_phase0_reset_garbage`、`garbage_collect_phase1_compute_garbage`、`garbage_collect_phase3_delete_garbage` 四个方法；phase 2 在 `OnceLogWriter` 上执行。phase 0 加载已有的 `GARBAGE` 文件，若非空则用它的 ETag 调 `reset_garbage` 清空，为新一轮让路。phase 1 先加载现有垃圾：如果它是空的，或者 `garbage_applies_cleanly` 判定仍能干净地应用（说明上一轮已算好且未被并发快照写破坏），就直接用它构造令牌；否则带 ETag 复位后重试，最多三次，超过报 `LogContentionFailure`。若没有现成计划，就调 `compute_garbage` 现算、安装到 `gc/GARBAGE`，再构造令牌返回。

phase 3 是唯一碰对象存储删除的阶段，它做四道检查：令牌的 `generation` 必须存在（否则报"phase 3 requires the state returned by phase 1"）；当前 `GARBAGE` 文件内容与 ETag 必须和令牌里的完全一致，否则报"garbage generation changed; restart from phase 1"；`garbage_is_applied` 必须确认清单已经不再引用这份计划；最后才按 100 个一批调 `storage.delete_many`，并用退避重试，总时长超过 600 秒就放弃报错。删除结束后用令牌里的世代 ETag 复位 `gc/GARBAGE`。这四道检查把"另一个 GC 运行替换了计划"这种情况彻底堵死。

### collected_uuids：在途孤儿片段的宽限期守卫

`GarbageCollectionState` 的第二个字段 `collected_uuids` 在 phase 1 由 `from_manifest_and_garbage` 计算：它遍历清单里的所有片段，筛出 `limit <= garbage.first_to_keep` 的，取它们的 UUID 组成 `HashSet`。注意此刻清单还保留着这些片段（phase 2 尚未运行），所以这个集合精确记录了"phase 1 时确实在清单里、被判定可删"的 UUID。

phase 3 处理 UUID 片段时，先列出前缀下的所有候选路径，解析出每个片段的 UUID，然后分两类删除：集合中存在的（phase 1 确认过的）无条件删；集合中不存在但比宽限截止更老的（`FragmentUuid::cutoff_for_grace_period(grace_period)`）当作孤儿删。宽限期来自 `GarbageCollectionOptions::uuid_grace_period_secs`，默认 3600 秒。它保护的是"已上传但尚未写入清单"的在途片段——UUID v7 内嵌创建时间，截止时间保证刚上传的片段不会因为清单延迟而误删。两类的共同前提都是 `uuid < fragments_to_drop_uuid_limit`。这套机制把"确认可删"和"推测孤儿"分开对待，前者立即删，后者只删足够老的。

### 清单更新的位置在 phase 2，不在 phase 3

`garbage_collect_phase2_update_manifest` 是把删除应用到清单的一步，由 `OnceLogWriter` 执行，通常在拥有者进程里跑。phase 3 不信任调用方"我已经跑过 phase 2"的口头声明，而是读持久化元数据 `garbage_is_applied` 自行确认。这个设计承认了一个分布式事实：phase 2 可能发生在另一个进程，它的成功返回并不能证明它应用的正是本轮令牌指向的世代。把"应用确认"放在删除之前，防止了"清单还在引用、文件却已被删"的灾难性顺序。

### 失败模式与重试边界

整个协议有几类明确的失败：没有游标时报 `NoSuchCursor("there is no cursor for this log")`；三次争用后报 `LogContentionFailure`；setsum 不平衡报 `CorruptGarbage`；快照重复替换报"More than one snapshot needs replacing"；删除超时报 `StorageError`。重试只发生在两个地方：phase 1 对并发快照写导致的计划失效重试三次；phase 3 对存储瞬时错误用 `ExponentialBackoff` 退避重试，且设置 600 秒硬上界。其余错误一律直接返回，由上层决定是否重启整轮 GC。这种"有限重试、失败重启整轮"的策略，配合令牌世代校验，保证任何一次成功删除都对应一个完整、未被打断的四阶段序列。

<figure class="wiki-viz" data-viz="chroma-gc3-curve" data-kind="curve-plot" data-title="回收下界 cutoff 增大时，可删片段覆盖率与保留窗口两条曲线的互相让步"></figure>

## 数据结构长什么样

### GarbageCollectionState：两字段的令牌

```rust
#[derive(Clone, Debug, Default)]
pub struct GarbageCollectionState {
    pub(crate) generation: Option<Arc<(Garbage, ETag)>>,
    collected_uuids: HashSet<FragmentUuid>,
}
```

`generation` 是 `Arc<(Garbage, ETag)>` 的可选项：把删除计划和它的 ETag 绑成一个不可变整体，用 `Arc` 让多个阶段共享而不复制。`empty()` 返回默认值——`generation` 为 `None`，phase 3 拿到它会直接拒绝。`collected_uuids()` 暴露只读引用，供 phase 3 判断某个 UUID 片段是否是被 phase 1 确认过的。

| 字段 | 类型 | 谁写它 | 谁读它 |
|---|---|---|---|
| `generation` | `Option<Arc<(Garbage, ETag)>>` | phase 1 安装成功后 | phase 3 的世代校验与 ETag 复位 |
| `collected_uuids` | `HashSet<FragmentUuid>` | `from_manifest_and_garbage` | phase 3 的 UUID 片段分类 |

### Garbage 的九个字段

| 字段 | 类型 | 语义 |
|---|---|---|
| `snapshots_to_drop` | `Vec<SnapshotPointer>` | 整棵要删的快照指针 |
| `snapshots_to_make` | `Vec<Snapshot>` | 拆分后要新建的快照 |
| `snapshot_for_root` | `Option<SnapshotPointer>` | 新快照挂回根的指针 |
| `fragments_to_drop_start` | `FragmentSeqNo` | 顺序编号可删区间的起点（含） |
| `fragments_to_drop_limit` | `FragmentSeqNo` | 顺序编号可删区间的终点（不含） |
| `fragments_to_drop_uuid_limit` | `Option<FragmentUuid>` | UUID 编号可删区间的上界（不含） |
| `fragments_are_uuids` | `bool` | 清单里的片段是否全是 UUID 编号 |
| `setsum_to_discard` | `Setsum` | 待丢弃内容摘要的总和 |
| `first_to_keep` | `LogPosition` | 删除后日志的新起点 |

`empty()` 把两个编号区间设为 `ZERO`、`setsum` 设默认、`first_to_keep` 设为 offset 1，`fragments_are_uuids` 为 false。`is_empty()` 就是与 `empty()` 做相等比较——所以"空垃圾"是一个具体的规范值，而不是任一字段为零。

### GarbageCollectionOptions 的两个旋钮

```rust
pub struct GarbageCollectionOptions {
    pub throttle: ThrottleOptions,
    pub uuid_grace_period_secs: u64,
}
```

`throttle` 控制删除请求的对象存储准入（默认吞吐 2000、预留 1500），`uuid_grace_period_secs` 默认 3600。默认值由 `default_uuid_grace_period_secs()` 提供，序列化时带 `#[serde(default = ...)]`，旧配置缺这个字段也能反序列化。注释明确说宽限期应大于 `assign_timestamp`（生成 UUID）到 `publish_fragment`（写入清单）之间的最大预期延迟，并计入跨机器时钟偏差——这是宽限期取 3600 秒而非几十秒的依据。

### GARBAGE 文件的路径与内容

常量 `GARBAGE_PATH` 是 `"gc/GARBAGE"`，`Garbage::path(prefix)` 把它拼成 `{prefix}/gc/GARBAGE`。phase 1 把计划以 JSON 写入这个路径，`Garbage::load` 用退避重试读回并反序列化；`NotFound` 表示没有待处理垃圾，返回 `Ok(None)`。测试 `deserialize_garbage_from_json` 用一份固定 JSON 锁住了这个格式的稳定性——字段改名会让生产环境里落盘的旧计划无法读取。

### 与 Cursor 的关系

`CursorStore` 把每个消费方的位点存成 `cursor/{name}.json`，phase 1 用 `CursorStore::list` 与 `load` 枚举它们。`INTRINSIC_CURSOR` 是内建的那条，路径为 `cursor/compaction.json`。回收下界是普通游标与内建游标位点的共同最小值——所以一个长期不推进的游标会卡住整条日志的回收，这是设计上的取舍，而不是缺陷。

### GC 相关的接口边界

`ManifestPublisher` 与 `ManifestConsumer` 两个 trait 把"对清单能做什么"收口。`Garbage::new` 与 `drop_snapshot` 需要的 `snapshot_load`、`snapshot_install`、`manifest_and_witness`、`compute_garbage`、`garbage_applies_cleanly`、`garbage_is_applied` 都定义在这两个 trait 上；S3 实现与复制实现各自提供后端，而 GC 逻辑本身只面向 trait 编程。这意味着同一套四阶段协议既能在单机对象存储上跑，也能在复制模式下跑——差别只在后端如何把清单与垃圾文件落到不同的存储系统。反过来，GC 从未直接触碰 `Storage`：删除只通过 `FragmentPublisher` 暴露的 `delete_many` 之类的能力进行，而准入参数由 `ThrottleOptions` 提供。

### 快照树的物理含义

快照不是索引以外的附属品，而是清单压缩历史的手段。一个深度很大的快照把数千个片段聚合成一个 JSON 指针，读方沿 `SnapshotPointer` 展开就能得到完整片段列表。`Garbage` 里同时出现 `snapshots_to_drop`、`snapshots_to_make`、`snapshot_for_root` 三组字段，正对应"删掉整棵旧树、构造裁剪过的子树、挂回清单根"这三个动作。只有理解快照是树而不是平铺数组，才能明白为什么删除片段时必须重建快照——若只从清单里摘掉片段引用，快照内部仍持有它们，删除后读方展开快照就会撞到空文件。

### 位点、编号与摘要的三种坐标

这份数据结构里并存三套坐标，不能混用。`LogPosition` 是逻辑位点，决定"哪些数据被读过"，是回收下界的单位；`FragmentSeqNo` 与 `FragmentUuid` 是片段的物理编号，决定"哪些文件要删"，顺序编号要求连续、UUID 编号允许稀疏；`Setsum` 是内容摘要，决定"删得对不对"，是用来校验计划平衡的账本。phase 1 把逻辑位点下界翻译成物理编号区间，同时累加摘要；phase 3 按物理编号删文件，并用摘要校验结果。三套坐标分别对应"能不能删、删哪些、删得对不对"三个问题。

<figure class="wiki-viz" data-viz="chroma-gc3-diff" data-kind="state-diff" data-title="phase 0 到 phase 3 四步前后，gc/GARBAGE 文件与清单字段的逐项差异"></figure>

## 怎么实现的

### 第一步：open 以只读陈旧操作模式打开日志

`GarbageCollector::open` 先让片段工厂与清单工厂各建一个发布者，再用 `OnceLogWriter::open_for_read_only_and_stale_ops` 打开日志。这个模式名说明 GC 不参与正常的追加写，只做"陈旧操作"——读清单、写垃圾文件、删对象。它意味着 GC 与写入方可以并发运行，靠清单的 ETag 与垃圾文件的 ETag 做乐观并发控制，而不是靠独占锁。

### 第二步：phase 0 把残留计划复位为空

`garbage_collect_phase0_reset_garbage` 加载 `GARBAGE_PATH`，若不存在或已经为空就直接返回成功；若非空但缺 ETag，则报 `GarbageCollection("loaded garbage without e_tag")`。ETag 存在时调 `reset_garbage(options, e_tag)`，用 ETag 做条件写——只有文件仍是读到的那个版本才被清空。这一步保证新一轮 GC 从一个确定的空状态起步，不会把上一轮未完成的计划误当成自己的。

### 第三步：算下界时同时枚举普通游标与内建游标

`garbage_collection_cutoff` 的实现里，`collect_up_to` 初始为 `None`，循环里用 `if cursor.position <= collect_up_to.unwrap_or(cursor.position)` 取最小；内建游标同样处理。注意一个微妙点：若某个游标 `load` 出来没有 `cursor`（`witness.map(|w| w.cursor)` 为 `None`），函数立刻报 `LogContentionFailure`，而不是跳过——任何游标读不出来都会让整轮 GC 停下，因为无法证明"所有消费者都越过了下界"。最后 `collect_up_to` 仍为 `None` 时报 `NoSuchCursor`。

### 第四步：keep_at_least 再与游标下界取最小

phase 1 收到 `keep_at_least` 参数后做 `keep_at_least.min(cutoff)`。这个参数是"至少保留到这里"的下界，与游标下界叠加后只会更保守。上层可以用它表达"即使没有消费者在读，也要为回滚保留最近 N 条日志"这类需求，而不必去改游标。

### 第五步：phase 1 先看能否复用现成计划

进入循环后先 `Garbage::load`。若加载到非空垃圾：调用 `manifest_manager.garbage_applies_cleanly(&garbage)`，如果为真，说明这份计划仍然干净可用，直接用它构造令牌返回——这是断点续跑的关键，进程重启后不必重算。如果为假且带 ETag，记录一条日志说明"并发快照写使先前垃圾失效"，复位后 `continue` 重试。若加载到空或不存在，则跳过复用直接进入计算。三次循环都未能拿到可用计划就报 `LogContentionFailure`。

### 第六步：compute_garbage 现算并 install

`manifest_manager.compute_garbage(options, cutoff)` 是实际调用 `Garbage::new` 的地方，它返回 `Option<Garbage>`——没有可删片段时返回 `None`，phase 1 也随之返回 `Ok(None)`。算出垃圾后，先取一次 `manifest_and_witness()` 拿到当前清单，用它调 `from_manifest_and_garbage` 构造 `GarbageCollectionState`，再调 `garbage.install(manifest_publisher, fragment_publisher, throttle, e_tag.as_ref())`。`install` 先把 `snapshots_to_make` 里的新快照装进清单后端，再把垃圾 JSON 写到 `gc/GARBAGE`，返回新的 ETag。这个顺序保证"先有新快照、后有删除计划"，任何时刻清单的根节点都是可读的。

### 第七步：令牌封装修复

拿到安装返回的 ETag 后，phase 1 把 `state.generation = Some(Arc::new((garbage, e_tag)))` 填上并返回 `Some(state)`。注意如果 `compute_garbage` 返回 `None`，则不会构造令牌——没有垃圾可删时 phase 2、3 都不该跑。这个 `Option` 的多态返回值让上层 `garbage_collect` 可以一行短路：`let Some(gc_state) = phase1(...) else { return Ok(()) }`。

### 第八步：phase 2 把删除应用到清单

`OnceLogWriter::garbage_collect_phase2_update_manifest` 在不同实现里把垃圾计划反映到清单上：移除被删的片段与快照指针，装入新快照，更新 `first_to_keep`。这一步只动清单元数据，不删对象文件。它的成功是 phase 3 的前置条件，但 phase 3 不依赖它的返回值，而是读持久化状态 `garbage_is_applied` 自行确认——这是为避免跨进程成功响应的歧义。

### 第九步：phase 3 的三道世代校验

删除前先取 `gc_state.generation.as_deref()`，缺失就报"phase 3 requires the state returned by phase 1"。再加载当前垃圾文件，若不存在直接返回成功（说明另一轮已经收尾）；若内容与令牌中的垃圾不等、或当前 ETag 与令牌里的不等，报"garbage generation changed; restart from phase 1"。最后 `garbage_is_applied(garbage)` 为假时报"garbage is still referenced by the manifest; retry phase 2"。三道校验分别防住：空令牌、并发 GC 顶替、清单未更新就删文件。

### 第十步：按批删除与退避重试

`delete_paths_in_batches` 把路径按 100 个一批切分，每批调一次 `delete_batch`。`delete_batch` 里循环 `storage.delete_many(&paths)`：成功时检查返回的 `deleted_objects.errors`，有错误就记日志并返回最后一个错误；遇到 `NotFound` 当作成功退出（幂等）；其他存储错误用 `exp_backoff.next()` 退避睡眠后重试，并把单次退避截断到 600 秒，总耗时超过 600 秒就报 `StorageError`。批大小 100 是一个折中：太大容易触发对象存储的批量限流，太小则请求数膨胀。

### 第十一步：UUID 片段的双轨删除

顺序编号片段用 `prefixed_paths_to_delete` 展开 `(start..limit)` 的路径直接删；UUID 片段走另一条线：列出 `prefix/log/` 下全部候选路径，逐个解析成 UUID，判断 `uuid < fragments_to_drop_uuid_limit`，再按 `collected_uuids.contains(&uuid)` 与 `uuid < grace_cutoff` 分成两类——确认删与孤儿删。两条轨道的候选合并后统一按 100 一批删除。这里没有对孤儿做 setsum 校验，因为孤儿本就不在清单里、无从校验；它靠 UUID v7 的时间编码与宽限期保证安全。

### 第十二步：收尾复位与幂等

所有删除完成后，phase 3 用令牌里的世代 ETag 调 `reset_garbage`，把 `gc/GARBAGE` 清空。即使删除过程中垃圾文件被另一个进程改动，本轮仍用自己的 ETag 复位——注释明确说保留本轮计划直到删除结束。若复位时 ETag 不匹配，条件写会失败，上层可以重跑而不会对已删文件造成二次伤害。整个协议因此是幂等的：重复跑 phase 0–3，第二轮会因没有垃圾而快速返回成功。

## 一次操作里数据怎么变

假设一个日志有片段 F1（位点 1–100）、F2（101–200）、F3（201–300），快照 S1 覆盖 1–200，游标 `compaction` 在 150，另一个游标 `worker-a` 在 120，没有更新的外部游标。

| 步 | 动作 | GARBAGE 文件 | 清单片段 | 令牌 |
|---|---|---|---|---|
| 0 | phase 0 复位 | 不存在 | F1,F2,F3 | 无 |
| 1 | 算下界 | — | — | — |
| 2 | phase 1 算垃圾 | 写入计划：删 F1，拆 S1 | F1,F2,F3 | generation + collected_uuids{F1} |
| 3 | phase 2 应用 | 不变 | F2,F3 + 新快照 | 同上 |
| 4 | phase 3 校验 | 与令牌一致 | 不再引用 F1 | 同上 |
| 5 | phase 3 删对象 | 复位为空 | F2,F3 | 已消费 |

第 1 步的下界是 `min(150, 120) = 120`（两个普通游标的最小），再与内建游标（也是 compaction 那条，150）取最小仍是 120。所以 `first_to_keep` 是位点 120，F1 的 `limit=100 <= 120` 被判可删，F2 的 `limit=200 > 120` 保留。S1 横跨 120（`start=1 < 120 < limit=200`），触发 `replace_snapshot`：把 F1 拆掉、保留 F2 的引用，生成新快照。若调用方额外传了 `keep_at_least = 90`，cutoff 变成 `min(90, 120) = 90`，结果不变；若传 `250`，cutoff 变成 120 与 250 的较小者仍是 120——`keep_at_least.min(cutoff)` 只会更保守，不会把下界推后。

集合语义在 UUID 模式下更有意思。假设 F1 是 UUID 编号且已被 phase 1 确认，`collected_uuids` 含它，phase 3 无条件删。另有孤儿 F0（已上传但未入清单），其 UUID 编码的创建时间只有 10 分钟，小于 3600 秒宽限期，被保留；若它是 5 小时前创建的，则作为老孤儿删除。这个区分让"上传与发布清单之间的短暂窗口"受到保护，同时不会让真正的孤儿永久堆积。

再看一个失败分支。假设 phase 1 算出计划、写入 `gc/GARBAGE`、返回令牌后，另一个写入方并发追加了 F4（位点 301–400），把清单更新到新版本。此时旧计划会不会误删 F4？不会——计划的 `fragments_to_drop_limit` 只覆盖到 F1 的末尾，F4 的位点与编号都在区间之外，`prefixed_paths_to_delete` 展开出的路径里没有它。更关键的是并发写可能让这份计划"不再干净"：phase 1 安装垃圾时会把计划与当时 `gc/GARBAGE` 的 ETag 绑定，并生成新快照；若清单随后变化到计划无法干净应用，下一轮 phase 1 加载垃圾时 `garbage_applies_cleanly` 会判定为假，复位后重算。phase 3 又在删除前用 `garbage_is_applied` 确认清单不再引用这份计划、并比对 ETag，任一不符就要求"restart from phase 1"。三处合起来保证并发写入不会让旧计划删到新数据。

另一个容易忽略的状态是"删到一半崩掉"。phase 3 按 100 个一批删除，若在第 5 批时进程退出，`gc/GARBAGE` 文件仍然存在（复位是最后一步）。重启后 phase 0 不会盲目清空它——phase 0 只复位一次，随后 phase 1 加载这份计划、发现 `garbage_applies_cleanly` 为真就复用它，phase 3 重新跑到删除步骤。前面已删的批次因为 `NotFound` 被当作成功，所以重跑是安全的。这份"计划留在盘上直到收尾"的持久性，是四阶段协议能跨进程崩溃恢复的根本原因——若计划只活在内存里，重启后既不知道删到哪，也无法证明剩余文件属于同一份计划。

## 关键取舍

### 用四阶段而不是一步删除

一步删除简单，但无法处理并发写入与跨进程失败。四阶段把"算计划、落计划、应用清单、删对象"解耦，代价是四次对象存储往返和一份额外的 `gc/GARBAGE` 文件，换来的是可断点续跑与世代可校验。对于日志这种"删错一条就破坏历史"的数据，这个代价是值得的。

### 用游标最小值做下界，而不是最新位点

取最小值意味着一个卡住的游标会拖住全库回收，存储成本上升。反过来，若取最大值或平均值，就会删掉落后消费者还要读的片段。正确性优先于存储效率——这是 WAL 类系统的标准取舍，也解释了为什么 GC 失败时会明确报 `NoSuchCursor` 而不是猜一个下界。

### 用 ETag 绑定计划与执行

`GarbageCollectionState.generation` 把计划与 ETag 绑成不可变对，phase 3 三道校验都围绕它。代价是并发 GC 运行时其中一轮会失败重试，而不是"两轮合并"。好处是任何一次成功删除都能证明它应用的是自己算出的那份计划，不会错删。

### UUID 宽限期：立即删已确认，延迟删推测孤儿

`collected_uuids` 让已确认片段立即删；未确认的孤儿要等超过 3600 秒。这个划分牺牲了一点回收速度，换来在途数据不被误删。若没有宽限期，写入方刚上传还没写清单的片段会被下一轮 GC 当成孤儿删掉——那等于破坏正在进行的写入。

### 保留 setsum 平衡校验

`drop_acc != setsum_to_discard` 直接报错，宁可整轮 GC 失败也不删"账不平"的数据。这让计划的错误在删除前就暴露，代价是一旦清单或快照本身损坏，GC 会持续失败直到人工介入——这是有意选择，因为自动"修复"很可能变成掩盖数据丢失。

## 边界与常见误解

**误解一：以为 GC 下界就是内建游标的位置。** 它是所有游标与内建游标的最小值，还要再与 `keep_at_least` 取最小。任何一个落后游标都会成为下界，内建游标只是参与比较的一员，不是最终结果。

**误解二：以为 phase 1 算完就能删文件。** 不能。phase 1 只算计划、写 `gc/GARBAGE`、返回令牌；删除发生在 phase 3，且必须经 phase 2 把计划应用到清单、phase 3 三道校验通过。跳过任何一步都被显式错误拦下。

**误解三：以为 `collected_uuids` 是整个历史的可删 UUID 集合。** 它只记录在 phase 1 那一刻清单里 `limit <= first_to_keep` 的片段 UUID。孤儿片段不在其中，靠宽限期规则单独处理。

**误解四：以为 UUID 片段必须连续编号才能删。** 不必须。`drop_fragment` 对 `SeqNo` 编号有严格连续性要求，对 UUID 编号只维护最大上界，允许稀疏和乱序。

**误解五：以为 phase 3 信任调用方说"phase 2 已跑"。** 不信任。它读持久化的 `garbage_is_applied` 自行确认，因为 phase 2 可能在另一个进程，成功响应不能证明应用的是本轮世代。

**误解六：以为删除失败会无限重试。** 存储错误用退避重试但有 600 秒硬上界；并发失效只重试三次（`LogContentionFailure`）。无限重试会挂住 GC 任务，有限重试让失败可观测、可重启。

**误解七：以为宽限期固定 3600 秒不可改。** 它是 `GarbageCollectionOptions::uuid_grace_period_secs` 的默认值，可通过配置覆盖。注释要求它大于"生成 UUID 到写入清单"的最大延迟并计入时钟偏差——改值时必须按这个约束评估。

**误解八：以为空 `GarbageCollectionState` 能安全通过 phase 3。** 不能。`generation` 为 `None` 时 phase 3 立刻报"phase 3 requires the state returned by phase 1"；空令牌是显式拒绝，不是静默成功。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/wal3/src/gc.rs` | `GarbageCollectionState` | 两字段令牌，`generation` 绑计划与 ETag，`collected_uuids` 记确认可删 UUID |
| `rust/wal3/src/gc.rs` | `Garbage` | 九字段删除计划与 `GARBAGE_PATH` 落盘格式 |
| `rust/wal3/src/gc.rs` | `Garbage::new` | 从清单与下界算计划，setsum 平衡校验 |
| `rust/wal3/src/gc.rs` | `drop_snapshot` / `replace_snapshot` / `drop_fragment` | 快照递归删除、拆分与片段连续性约束 |
| `rust/wal3/src/gc.rs` | `GarbageCollector` | 对外四方法：open 与 phase 0/1/3 |
| `rust/wal3/src/writer.rs` | `garbage_collection_cutoff` | 枚举普通游标与内建游标取最小位点 |
| `rust/wal3/src/writer.rs` | `garbage_collect_phase1_compute_garbage` | 复用或重算计划、构造并返回令牌 |
| `rust/wal3/src/writer.rs` | `garbage_collect_phase3_delete_garbage` | 三道校验、按批删除、UUID 双轨、收尾复位 |
| `rust/wal3/src/lib.rs` | `GarbageCollectionOptions` | 删除准入与 UUID 宽限期配置 |
| `rust/wal3/src/cursors.rs` | `CursorStore` / `INTRINSIC_CURSOR` | 游标来源与内建 compaction 位点 |
| `rust/wal3/src/interfaces/mod.rs` | `ManifestPublisher` / `ManifestConsumer` | 计划安装与快照加载的抽象接口 |

## 参考

- [Chroma 官方源码仓库](https://github.com/chroma-core/chroma)：`rust/wal3/src/gc.rs` 与 `rust/wal3/src/writer.rs` 中本页所有符号的出处。
- [Chroma 官方文档](https://docs.trychroma.com/)：集合、日志与 compaction 的整体架构说明。
- [WAL 与日志压缩背景](https://en.wikipedia.org/wiki/Write-ahead_logging)：预写日志与回收窗口的一般原理。
- [Amazon S3 批量删除 API](https://docs.aws.amazon.com/AmazonS3/latest/API/API_DeleteObjects.html)：phase 3 按 100 个一批删除对象所依赖的接口。

## 与主核 / AI 的关系

主核的 WAL 回收靠检查点与 LSN：所有活跃事务都越过某个 LSN 后，旧 WAL 段可被截断，状态存在共享内存与 control file 里。Chroma 的下界来自分布式游标、计划落盘在对象存储，并用 ETag 令牌绑定计划与执行。对照这一页，五条工程启示：

1. **下界取所有消费者的最小值，而不是最新的。** 给 agent 设计"安全清理"任务时，先把"谁还在用"枚举全，再取交集作为删除边界；宁可少删，不可误删。

2. **把"算计划"与"执行计划"用令牌隔开。** `GarbageCollectionState` 携带计划与 ETag，执行前校验世代未变。agent 在多步任务里也应把决策与副作用分离，执行前重新确认决策仍然有效。

3. **跨进程的成功响应不是证据。** phase 3 读持久化状态确认清单已更新，而不是信任 phase 2 的返回值。agent 协调多个子任务时，用共享的可查询状态作为交接点，比传递"我完成了"更可靠。

4. **确认删除与推测删除要分轨。** `collected_uuids` 让确认过的片段立即删，孤儿片段靠 UUID 时间与宽限期保护。agent 清理不确定对象时，把"确定无用"与"看起来无用"分成两类，后者加时间缓冲。

5. **账不平就停下。** setsum 平衡校验让计划错误在删除前暴露。agent 做破坏性操作前应有一个廉价的完整性断言，宁可整批失败也不要静默地删多或删少。
