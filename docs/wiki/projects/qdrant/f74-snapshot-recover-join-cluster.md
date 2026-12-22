---
project: qdrant
feature: snapshot-recover-join-cluster
title: 快照恢复入集群：Snapshot 整片重加入
page_type: feature
schema_version: 2
refs:
  - path: lib/collection/src/shards/shard_holder/snapshots.rs
    symbols: [prepare_shard_snapshot, restore_shard_snapshot, recover_local_shard_from, ShardHolder]
  - path: lib/collection/src/shards/replica_set/snapshots.rs
    symbols: [restore_snapshot, restore_local_replica_from, clear_local_for_snapshot_recovery, ShardReplicaSet]
  - path: lib/collection/src/collection/snapshots.rs
    symbols: [restore_shard_snapshot, restore_snapshot, recover_local_shard_from, start_shard_recovery]
  - path: src/common/snapshots.rs
    symbols: [recover_shard_snapshot, recover_shard_snapshot_impl]
  - path: lib/storage/src/content_manager/snapshots/recover.rs
    symbols: [activate_shard, do_recover_from_snapshot]
  - path: lib/collection/src/operations/snapshot_ops.rs
    symbols: [SnapshotPriority, ShardSnapshotRecover, SnapshotRecover]
  - path: lib/collection/src/shards/local_shard/snapshot.rs
    symbols: [restore_snapshot, snapshot_manifest, get_snapshot_creator]
  - path: lib/shard/src/snapshots/snapshot_utils.rs
    symbols: [restore_unpacked_snapshot]
  - path: lib/collection/src/shards/replica_set/replica_set_state.rs
    symbols: [ReplicaState, is_readable, is_updatable]
---

# 快照恢复入集群：Snapshot 整片重加入

## 先讲个场景

凌晨两点，一个三副本分片跑在 A、B、C 三台机器上；某次机器掉电后，C 上的那份分片数据被标记为 `Dead`，节点 C 重启后认得这个分片但数据已经不权威了。运维手里有一个几小时前从 A 上打出来的 shard snapshot。现在要让这份快照"变成一个活的副本"，并重新加入分片组。

这件事在 Qdrant 里不是"把文件拷回去"这么简单：拷贝只是一种手段，真正要完成的是一个状态迁移——把 C 上的本地分片从 `Dead`（或空）推进到 `Recovery`、加载完成后再进入 `Active`，而此刻 A、B 仍在正常接受写入。因此 C 必须一边恢复自己的文件，一边接受"落后于 A、B"这个事实：恢复完成后它不是立刻权威，而是要追齐 A、B 之后才真正并入。`SnapshotPriority` 的三个选项（`NoSync`、`Snapshot`、`Replica`）就是用来回答"如果快照和现有副本数据不一致，该听谁的"。

这一页讲的是：一个 shard snapshot 从文件到"活副本"要经过哪些步骤，哪一步是硬校验，以及为什么"从快照恢复"在集群里等价于"多补一份可能要追数据的副本"。

## 一句话职责

把一个整片快照解包、校验、装入某个节点上的本地分片目录并重新加载，然后用优先级决定它与其余副本谁为准，最后通过共识把它标记为可用。

## 机制是什么

### 恢复的本质：装文件 → 载入 → 决定权威

一次整片恢复可以拆成三个动作。**装文件**：把快照（打包的 tar 或已解开的目录）解到一个临时目录，逐段校验，再把数据文件移入真正的 shard 目录。**载入**：以恢复模式打开 `LocalShard`，段、WAL、时钟全部从刚装进去的文件里加载。**决定权威**：如果集群里还有别的活跃副本，就按 `SnapshotPriority` 决定是"我（快照）新"还是"它们新"——`Snapshot` 让其余副本被降为 `Dead`（以快照为准），`Replica` 把自己降为 `Dead` 随后从其他副本追（以现有副本为准），`NoSync` 不裁决，两边都留着。

### 谁在按顺序保护这次恢复

跨节点可见的入口是 REST 的 `PUT /collections/{name}/shards/{shard}/snapshots/recover`，落到 `common::snapshots::recover_shard_snapshot`。它做三件先决的事：校验权限并确认分片存在；调用 `collection.start_shard_recovery(shard_id)` 拿一个"该分片恢复互斥"的守卫（注释说等了前一次恢复再独占，避免两次恢复互相覆盖）；按 `SnapshotPriority::ShardTransfer` 的特殊分支决定是否先清掉本地数据。之后才是下载、校验、恢复的正式流程。

### 恢复期状态

在恢复开始之前，节点的副本状态会被推到一个"不可服务用户请求"的状态。整库恢复时，`recover.rs` 把本节点分片的旧状态记下来，然后通过共识或本地把本地状态切到 `ManualRecovery`（支持该状态时）或 `Partial`，再执行本地恢复。整片恢复走的是 `prepare_shard_snapshot` → `restore_shard_snapshot`，完成后由 `activate_shard` 发共识提议把本节点从当前状态改成 `Active`。分片传输（transfer）期间也复用同一套恢复代码，区别是那一路不会在恢复中途让旧数据继续服务。

## 数据结构长什么样

### SnapshotPriority：三选一的权威裁决

`snapshot_ops.rs` 里的枚举只有五个成员：`NoSync`、`Snapshot`（默认）、`Replica`、`ShardTransfer`（内部用，序列化时跳过）。含义写在文档注释里：`Snapshot` 表示快照即真相、当前状态被覆盖；`Replica` 表示当前（其他副本的）状态是真相，恢复后要与其他副本同步；`NoSync` 是"不协商"。`ShardTransfer` 只给分片传输用。

分片恢复请求的载荷是 `ShardSnapshotRecover`：`location`（`ShardSnapshotLocation`，可以是 URL 或 `Path`）、可选的 `priority`、可选的 `checksum`（SHA256）、可选的 `api_key`。`location` 支持 `http`/`https` 的 URL 与本地路径两种来源，代码里对 URL 的 scheme 做了白名单校验。

### 快照目录里的东西

解包后，临时目录里需要有：集合级或分片级的配置文件、每个段的子目录、段的状态（id tracker、版本、WAL 等），以及一个 replica 状态文件（`REPLICA_STATE_FILE`）。`restore_local_replica_from` 的第一道门是 `LocalShard::check_data(replica_path)`——它检查 `wal` 与 `segments` 两个目录是否存在；同时 `ShardReplicaSet::restore_snapshot` 会从快照里读 replica 状态，改写成"以本节点 peer_id 为准"并在非分布式模式下强制 `Active`。这两件事做完，快照才算"装好了"。

### RecoveryType：整片还是部分

`SnapshotManifest` 携带恢复类型 `RecoveryType::Full` 或 `Partial`。整片恢复会清掉本地旧数据、整体搬入新数据；部分恢复走另一条路径——先把本地路径与快照 manifest 做一份 `SnapshotMergePlan`（要删的文件、要替换的目录、要合并的目录），按计划增删改。恢复时还会持有部分快照的写锁（`partial_snapshot_meta.take_search_write_lock()`），让读取在合并期间被拒。

### 临时目录、分片目录与标记文件

恢复过程中同时存在三样东西，位置各不相同。第一是临时目录：`prepare_shard_snapshot` 在 `temp_dir` 下建一个 `tempdir`，解包、逐段校验、`bulk_sync_dir` 都在这里完成，它是"候选数据"。第二是正式的分片目录：`LocalShard::clear` 清理后由 `move_data` 把候选数据搬进来，`LocalShard::load` 从这个目录真正打开分片；该目录里还有配置文件与副本状态文件，清理时会保留它们，而不是整个目录删掉。第三是初始化标记：恢复开始前会创建 `shard_initializing_flag_path`，它让节点在恢复中途崩溃后重启时知道这个分片尚未就绪，应加载为 `Dummy` 而不是当作完好分片继续服务；恢复成功、`LocalShard::load` 返回之后才删除它。三者合在一起定义了"什么时候数据算被接受了"：不是解包完，也不是搬完，而是 `LocalShard` 成功加载且标记被移除。

### 副本状态：恢复期间节点是什么

恢复不是本地文件事务，它同时改变集群对 C 的看法。整库恢复时，`recover.rs` 先把本节点这些分片的旧状态记录下来，再经共识把本节点推到 `ManualRecovery`（若该状态支持）或 `Partial`——这两者都不可服务查询，避免恢复中途被用户请求读到半成品。整片分片恢复同理，最终由 `activate_shard` 提 `ReplicaState::Active` 把本节点标成可用；`Snapshot` 优先级还会把其他活跃副本提成 `Dead`。因此同一时刻集群里的副本状态比文件多一个层次：文件说的是"这台机器上有没有数据"，状态说的是"集群允不允许用这份数据"。恢复失败时 `add_locally_disabled` 会把本节点局部禁用来阻断继续投递请求，等待下一轮。

## 怎么实现的

### 第一步：准备快照目录（prepare_shard_snapshot）

`ShardHolder::prepare_shard_snapshot` 在临时路径下建一个 `tempdir` 前缀目录，把恢复进度标为 `RecoveryStage::Unpacking`，然后在线程里跑解包：`SnapshotData::Packed(path)` 走 `tar_unpack_file`，`SnapshotData::Unpacked(dir)` 走 `move_all`。解包之后、把文件搬进正式目录之前，它调用 `ShardReplicaSet::restore_snapshot(temp_dir, this_peer_id, is_distributed)`——也就是说校验发生在临时目录里，正式目录还没被动过。最后 `common::fs::bulk_sync_dir` 把临时目录刷到磁盘，返回这个临时目录。`SnapshotData` 在那里负责"打包 vs 解包"两种形态的统一。

### 第二步：校验什么

`ShardReplicaSet::restore_snapshot` 是静态方法：从快照读本地副本状态；如果系统不是分布式而快照里又没有本地数据，直接报错"不能在本地模式下恢复一个缺少分片数据的快照"；否则把副本状态里的 peer 改成当前节点，并在非分布式时把它强制为 `Active`；若快照含本地数据，就调 `LocalShard::restore_snapshot`，后者调用 `SnapshotUtils::restore_unpacked_snapshot`——遍历 `segments/` 下每个段目录，逐个 `Segment::restore_snapshot_in_place`，让段级实现去校验并修复自己。真正把这些数据搬进正式目录、真正启动服务，是后面 `restore_shard_snapshot` 的事。校验失败会在这一步抛错，临时目录被丢弃，正式目录保持原样。

### 第三步：整片换入（restore_local_replica_from）

`ShardReplicaSet::restore_local_replica_from` 先把本地 `local` 分片换成 `Dummy` 占位（`replace_local_with_dummy`），同时写一个 `shard_initializing_flag_path` 标记文件，保证恢复中途节点崩溃后重启能识别为"这个分片还在初始化"。随后进入 restore 闭包：整片时先 `LocalShard::clear`（清掉旧数据，保留配置文件）再 `LocalShard::move_data(replica_path, &self.shard_path)`，把临时目录里的 WAL/段/时钟文件搬进正式分片目录；再 `LocalShard::load` 真正打开它。加载成功后先删初始化标记、再用 `local.replace(Shard::Local(new_local))` 把占位切成活的本地分片。若失败：把本地换成一个"还原失败"的 `Dummy`，`add_locally_disabled` 标记本节点不可用，并清掉分片目录里的数据（保留配置与状态文件），等人工处理。

### 第四步：决定权威（优先级分支）

加载完成后回到 `common::snapshots::recover_shard_snapshot_impl`。它先看除本节点外还有没有活跃副本（`Active` 或 `ReshardingScaleDown`）。没有，或恢复类型是部分：直接 `activate_shard` 把自己改成 `Active`。有活跃副本时按优先级分支：`NoSync` 也直接激活自己；`Snapshot` 先激活自己，再对其他每个活跃副本 `send_set_replica_state_proposal(..., ReplicaState::Dead, ...)`，把它们降级；`Replica` 则提议把自己改回 `Dead`，让后续从其他副本同步；`ShardTransfer` 什么都不做，因为传输流程后续自己会改状态。`activate_shard` 在分布式模式下通过 `toc.send_set_replica_state_proposal` 发共识提议，非分布式则直接 `set_shard_replica_state`。

### 第五步：从临时目录到正式目录的边界

`restore_local_replica_from` 里有一个分支值得单独看：只有当 `local_manifest` 不为空（即本地已经有数据）且快照非空时才走 `partial_snapshot_merge_plan` 与按计划搬移；否则走 `LocalShard::clear` + `move_data`。`move_data` 只是把恢复好的数据文件从 `replica_path` 搬到 `self.shard_path`，不改内容——所以在它之前之后读到的数据是一样的，变的只是"文件在哪个目录被服务"。这也是为什么校验必须在临时目录完成：`prepare_shard_snapshot` 的注释说得很直白，这一步也验证了不可信的快照数据，必须在搬进分片目录之前做完。

## 一次操作里数据怎么变

假设三副本分片在 A、B 上活着、C 已经 `Dead`；运维把从 A 导出的快照交给 C 的恢复接口。

1. **请求到达**：C 收到分片恢复请求，权限检查通过后 `start_shard_recovery` 拿到该分片的互斥守卫，防止与正在进行的恢复或传输相互覆盖。
2. **解包校验**：快照下载/定位到临时目录，`prepare_shard_snapshot` 解包并调用 `restore_snapshot` 校验每个段；校验不过就直接报错，C 的分片目录保持不变，结果仍是一个需要人工处理的 `Dead` 副本。校验通过但此时 C 上的本地状态还是旧的——文件只在临时目录里。
3. **换入本地**：`restore_shard_snapshot` 把本地分片替换成 `Dummy` 并写初始化标记；随后清旧数据、把临时目录的文件搬进分片目录、`LocalShard::load` 启动。成功则移除标记、换回真正的 `LocalShard`；失败则保留 `Dummy`、清数据、把本节点记为局部禁用。
4. **判定权威并通告**：加载成功回到 `recover_shard_snapshot_impl`。C 看到 A、B 仍是活跃副本，于是按优先级执行——若为 `Snapshot`，C 先被激活，然后 A、B 各被提议置为 `Dead`；若为 `Replica`，C 自己回到 `Dead`，等待从 A 或 B 追同步。
5. **追增量**：C 现在是可读可写的 `Active` 吗？这取决于 4 的结果。`NoSync`/`Snapshot` 下 C 被激活；`Replica` 下 C 继续沉睡，直到有副本把它拉回去。无论哪种，A、B 在此期间照常接写，C 的快照只是"某一时刻的切片"——这正是"恢复后可能还要追"的来源。
6. **回到稳态**：C 追平后重新成为三副本中的一员。整轮过程中 A、B 没有重启、没有改数据；变的只有 C 的副本状态和它在集群视图里的那张选票。数据日志里没有"整库重写"的动作，只有文件被换入与状态被提议这两类变化。

还要留意"旧副本仍在"的具体含义：A、B 在 C 恢复的整个过程中继续接写入，所以它们的时钟与 WAL 尾部已经比快照的新。若 C 拿到的是 `Replica` 优先级，它会先被降为 `Dead`，随后某次恢复协调把它重新拉回 `Active`——这段时间里对 C 的写不会生效；若拿到的是 `Snapshot`，被降级的是 A、B，C 以"最新的权威"身份上线，而 A、B 沦为需要重新追赶的副本。两种路径的数据量、可用性窗口和风险面都不同，选哪一个取决于运维对"快照是不是最新"的判断。

## 关键取舍

1. **优先级的三个值是在延迟与权威之间选边。** `Snapshot` 把恢复后的节点当新的权威、把其他副本降级，适合"这份快照比现网新"的灾难恢复；`Replica` 反其道而行，宁可本节点先当 `Dead` 再从别的副本追，适合"快照旧了、现网数据更可信"；`NoSync` 不选边，靠后续同步收敛。选错会让一部分已有的新写入被当作旧状态清掉。
2. **校验放在临时目录。** 这样不可信快照永远不碰正式目录；代价是多一次 `move_data`。
3. **失败保留痕迹而不是静默回滚。** 失败时放 `Dummy`、写初始化标记、清数据但保留配置——节点重启后知道自己有脏分片，不会把它当正常副本拉起来。
4. **完成后的激活仍走共识。** `activate_shard` 不在本地直接改状态，而是提议；这保证恢复出来的副本在集群看来是"共同决定"的，而不是单方面宣称自己好了。
5. **分片传输复用同一套恢复。** 只是把 `SnapshotPriority` 设为 `ShardTransfer` 并且不在中途做状态分支，好坏都交给传输流程后续处理。

## 边界与常见误解

- **不是"恢复完就自动变成第三个健康副本"。** 是否激活取决于优先级与当前活跃副本；`Replica` 下恢复到的只是"一份数据"，它自己仍可能被标为 `Dead`，要等从别的副本同步。
- **校验发生在解包之后、搬入之前；搬入失败另有一套兜底。** 前者的失败是拒绝入组；后者的失败是保留 `Dummy` 并把本节点标记不可用。
- **"整片重加入"不是把旧副本加回来。** C 上原本那份数据会被清掉（`LocalShard::clear`），加入的是快照里的那份。旧的数据文件不再参与。
- **`SnapshotPriority` 的默认值是 `Snapshot`。** 不显式传优先级时，恢复会被当作新的权威来源，可能把其他活跃副本降级——这是 API 默认行为，不是笔误。
- **部分恢复不是整片恢复。** 部分快照走的是 merge plan，只动差异文件，而且恢复结束后要 `update_payload_index_schema`；整片恢复则是整体换入。
- **`start_shard_recovery` 是串行化的。** 一个分片同一时刻只允许一个恢复流程持有守卫；被取代的那次恢复不会因为调用方放弃而停止，新的恢复必须等它把守卫释放。

## 源码落点

- `lib/collection/src/shards/shard_holder/snapshots.rs` — `prepare_shard_snapshot`（解包与校验）、`restore_shard_snapshot`、`recover_local_shard_from`。
- `lib/collection/src/shards/replica_set/snapshots.rs` — `restore_snapshot`（校验入口）、`restore_local_replica_from`（换入与失败兜底）、`clear_local_for_snapshot_recovery`。
- `lib/collection/src/collection/snapshots.rs` — `Collection::restore_shard_snapshot` 与 `start_shard_recovery` 的互斥守卫。
- `src/common/snapshots.rs` — `recover_shard_snapshot`（下载、校验和、调用 impl）与 `recover_shard_snapshot_impl`（优先级分支）。
- `lib/storage/src/content_manager/snapshots/recover.rs` — `activate_shard`（发共识提议）与整库恢复入口。
- `lib/collection/src/operations/snapshot_ops.rs` — `SnapshotPriority`、`ShardSnapshotRecover`、`SnapshotRecover` 的定义与校验。
- `lib/shard/src/snapshots/snapshot_utils.rs` — `restore_unpacked_snapshot`（逐段 `restore_snapshot_in_place`）。

<figure class="wiki-viz" data-viz="qdrant-snapshot-recover-steps" data-kind="step-machine" data-title="快照整片解入集群成新副本的推进过程"></figure>

<figure class="wiki-viz" data-viz="qdrant-snapshot-recover-diff" data-kind="state-diff" data-title="恢复前缺副本与恢复后追齐两态差异"></figure>

<figure class="wiki-viz" data-viz="qdrant-snapshot-recover-fork" data-kind="flow-chart" data-title="恢复装载校验失败拒绝入组的分叉流程"></figure>

## 参考

- [Qdrant 官方文档：快照与备份恢复](https://qdrant.tech/documentation/guides/snapshots/)
- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：本页引用的 `shard_holder/snapshots.rs`、`replica_set/snapshots.rs`、`content_manager/snapshots/recover.rs` 等文件。
- [SnapshotPriority 在 API 中的语义](https://qdrant.tech/documentation/concepts/snapshots/)：`NoSync` / `Snapshot` / `Replica` 三种优先级的用户视角说明。

## 与主核 / AI 的关系

对做 RAG 的团队来说，这一页回答的是"备份能不能救回一个已经掉线的副本"。理解 `SnapshotPriority` 能避免灾难恢复时误把旧快照当新权威：如果集群里其他副本已经接受过新写入，`Snapshot` 会把它们降级，最高优先级的东西反而可能是最旧的；而 `Replica` 则让恢复出来的节点先闭嘴再从别人那边追。恢复期间读取会被挡住或返回部分状态，这解释了"恢复一个分片时为何搜索会短暂缺片"。与第 69 页的分片传输对照看，可以明白两者复用同一套恢复代码，差别只在谁来决定权威、以及传输流程之后是否接管状态。

