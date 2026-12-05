---
project: m3
feature: placement-allocation
title: placement 版本化存储与 shard 搬迁算法
page_type: feature
schema_version: 1
refs:
  - path: src/cluster/placement/placement.go
    symbols: [Placement, NewPlacement, InstancesForShard, Validate]
  - path: src/cluster/placement/storage/storage.go
    symbols: [NewPlacementStorage, CheckAndSet, Placement, Watch]
  - path: src/cluster/placement/algo/sharded.go
    symbols: [shardedPlacementAlgorithm, InitialPlacement, BalanceShards, MarkAllShardsAvailable]
  - path: src/cluster/kv/etcd/store.go
    symbols: [NewStore, CheckAndSet, Watch, Commit]
---
## 一句话职责

placement 是 M3DB 集群里**「哪个 shard 归哪些 instance」的唯一事实来源**。它是**不可变快照**：每次变更产出新的 `Placement` 对象与递增的 version，写进 etcd 的单个 key（走 `CheckAndSet` 乐观并发），节点通过 `Watch` 拿到新版本后各自调整。算法层 `shardedPlacementAlgorithm` 决定加节点、减节点、换节点时 shard 怎么搬、搬多少、按什么顺序搬。它不负责节点本地执行搬迁（那是 bootstrap 与 shard 状态机），也不负责副本数据对齐（那是 repair）。

## 机制是什么

**Placement 是一个「不可变 + 可校验」的模型对象。** 它持三类状态：拓扑参数（`ReplicaFactor` / `InstancesPerSubCluster` / `MaxShardSetID` / `CutoverNanos` / `Version`）、模式开关（`IsSharded` / `IsMirrored` / `IsSubclustered`）、以及实例集合。构造时序贯性来自 `SetInstances`：它同时建 `instances`（按 ID 的 map）与 `instancesByShard`（shard → `[]Instance` 的倒排），所以 `InstancesForShard(shard)` 是一次 map 查表；`Instances()` 则**每次返回前 `sort.Sort(ByIDAscending(result))`**——顺序稳定但不缓存。

`Validate` 是这套模型的守门人，它把「不合法的 placement」变成开库级错误：`validate` 里逐条查「mirrored 必须 sharded」「subclustered 必须 sharded」「shard 列表不能有重复（`errDuplicatedShards`）」「instance 必须有 endpoint」「sharded 模式下每个 instance 至少一个 shard、非 sharded 模式下一个都不能有」「subclustered 与 instance 的 subcluster id 必须一致」「每个 shard 的 replica 数必须等于 `ReplicaFactor`」。`Validate` 的返回被包成 `xerrors.NewInvalidParamsError`——**校验失败是「参数错」而不是「内部错」**，调用方可以据此区分重试与否。

`shardedPlacementAlgorithm` 有五个对外动作：`InitialPlacement`（建初始布局）、`AddReplica`（加一个副本）、`RemoveInstances`（摘节点）、`AddInstances`（加节点）、`ReplaceInstances`（换节点），另有 `MarkShardsAvailable` / `MarkAllShardsAvailable` / `BalanceShards`。**每个动作都以 `IsCompatibleWith` 前置检查开始**：只接受 `p.IsSharded()` 为真的 placement，否则返回 `errIncompatibleWithShardedAlgo`。

**搬迁的最小单位是 shard，优先级由 shard 状态决定。** `moveOneShard` 的注释写得很清楚：先搬 `shard.Unknown`（刚搬来、没有状态负担），再搬 `shard.Initializing`（正在初始化，搬走比 Available 便宜），最后才动 `shard.Available`。这三档顺序就是「搬迁成本从低到高」的排序。

**隔离组是硬约束。** `CanMoveShard(shard, from, toIsolationGroup)` 的逻辑是：若来源与目标是同一隔离组则允许；否则检查 `shardToInstanceMap[shard]` 里是否已有该隔离组的实例，有就拒绝。`placeShards` 在无可用目标时返回 `errNotEnoughIsolationGroups`，注释说明这只会在「RF > 隔离组数」时发生。

## 怎么实现的

**一次变更 = clone → 用 helper 重排 → `tryCleanupShardState` → 写回。** 每个动作开头都 `p = p.Clone()`，然后用 `placementHelper`（`newInitHelper` / `newAddReplicaHelper` / `newAddInstanceHelper` / `newRemoveInstanceHelper` / `newReplaceInstanceHelper` 五种构造）在副本上重排，最后 `tryCleanupShardState(...)` 把「已经 Available 且不再处于迁移中」的 shard 状态收敛。**没有任何原地修改**——这是「不可变快照 + 版本号」能成立的前提。

**初始布局靠「首次不设 RF，再逐个加副本」。** `InitialPlacement` 先用 `newInitHelper(...)` + `placeShards(newShards(shards), nil, ph.Instances())` 铺第一份，然后 `for i := 1; i < rf; i++ { p, err = a.AddReplica(p) }`——**RF 是迭加出来的，不是一次算完**。这样同一份代码既能建 RF=1 也能建 RF=5，且每次 `AddReplica` 都会走一遍隔离组检查。

**分配用「最小堆 + 逐个试」。** `placeShards` 先 `buildInstanceHeap(nonLeavingInstances(candidates), true)`（`availableCapacityAscending = true`，即容量最空的先出堆），然后对每个待分配 shard 循环 `heap.Pop` 试放：`moveShard` 成功就 break，失败则把试过的实例先记进 `triedInstances`、循环结束后再全部 `heap.Push` 回去。**这个「弹出 → 试 → 放回」是处理「某些实例因隔离组被拒」的标准手法**，代价是每分配一个 shard 都要重排一次堆。

**均衡靠「找出最欠载的实例，把它的目标负载补上」。** `mostUnderLoadedInstance` 遍历所有实例算 `loadGap = targetLoad[id] - loadOnInstance(instance)`，取最大者；若并列则取 ID 较小的（`res.ID() > id` 就换）。它还顺手统计 `totalLoadSurplus`（所有负 gap 之和），最后**只有 `maxLoadGap > 0 && totalLoadSurplus != 0` 才返回**——即「有人缺、且有人多」才值得搬。`optimize` 则以一个 `uniq` map 记录已处理实例，重复遇到就停——**防止在两个实例之间来回搬形成死循环**。

**安全模式与不安全模式的区别是「能搬什么状态」。** `assignLoadToInstanceSafe` 只搬 `shard.Unknown`（`moveOneShardInState(from, to, shard.Unknown)`），`assignLoadToInstanceUnsafe` 才用完整的三档 `moveOneShard`。**默认路径全走 safe**，unsafe 只在 `BalanceShards` 这类显式均衡动作里用——因为搬 Available shard 意味着要中断服务。

**摘节点会先试着「把初始化中的 shard 还给来源」。** `placeShards` 在 `from != nil` 时先调 `returnInitializingShardsToSource`：对每个 `shard.Initializing` 且 `SourceID()` 非空的 shard，若来源实例还在候选集里且不在 Leaving，就搬回去（注释：`to reduce some bootstrapping work in the cluster`）。搬成功才 `delete(shardSet, s.ID())`，剩下的才走正常分配。

**落盘是单 key 的 CAS。** `storage.CheckAndSet(p, version)` 先 `placement.Validate(p)`，再 `helper.GenerateProto(p)`，然后 `s.store.CheckAndSet(s.key, version, placementProto)`，成功后返回 `p.Clone().SetVersion(v)`。**版本号由存储层返回，不由调用方猜**。`SetIfNotExist` 用于首次创建；`Dryrun()` 选项让所有写操作只打日志不落盘。`Watch()` 把 etcd 的 watch 包成 `placement.Watch`，节点侧 `dynamicTopology` 用 `xwatch.Watchable` 缓存最新 map。

**历史版本单独存。** `placements.go` 的 `Placements` 持有按 `cutoverNanos` 升序的多个快照（`placementsByCutoverAsc`），`Latest()` 返回最后一个；序列化成 `placementpb.PlacementSnapshots` 时可用 `ProtoCompressed()`。

## 关键取舍

**源码事实：** `Validate` 把内部错误包成 `xerrors.NewInvalidParamsError`；`Instances()` 每次排序而不缓存；`moveOneShard` 的注释明确给出「Unknown → Initializing → Available」的成本顺序；`CanMoveShard` 在 `from.IsolationGroup() == toIsolationGroup` 时直接放行；`optimize` 用 `uniq` map 防死循环，重复遇到同一个实例就 `return nil`；`InitialPlacement` 用循环调 `AddReplica` 迭加 RF；`placeShards` 的失败错误是 `errNotEnoughIsolationGroups` 且注释说「This should only happen when RF > number of isolation groups」；`CheckAndSet` 成功后 `p.Clone().SetVersion(v)`；`storage` 里每个写方法都有 `if s.opts.Dryrun()` 分支。

**架构推论：**
- **不可变快照 + 单 key CAS 把「并发改 placement」变成显式的版本冲突。** 没有分布式锁，只有「谁先 CAS 成功」。代价是调用方必须处理「版本已变」（通常是重读再算一遍），收益是任何时刻 etcd 里的那一份都是自洽且已校验的。
- **「先低状态再高状态」的搬迁顺序是一条纯经济学规则。** `Unknown` 没有数据负担、`Initializing` 有部分数据、`Available` 有全量且正在服务。按这个顺序搬，等于「先搬最便宜的」，让集群在搬迁过程中尽量保持可用。
- **隔离组检查放在「试放」这一步而不是「规划」这一步。** 因为规划期不知道哪个实例会因隔离组被拒，只能边试边退。这解释了为什么 `placeShards` 需要 `triedInstances` 这个看似多余的中间数组。
- **RF 迭加让「加副本」与「建初始布局」共用同一条代码路径。** 好处是只有一种分配逻辑要维护；代价是建 RF=3 的初始布局要跑三遍完整的分配 + 均衡，初始化耗时随 RF 线性增长。

**而有一处主核明显更强：** 主核 `engine/db/` 的「谁拥有什么」只有一个层次：`catalog/catalog.c` 里的表 → `catalog` 记录的根页号 → `storage/pager.c` 里的页。**没有「副本」这个概念，因此没有 placement，也没有版本协商**。任何「归属」问题都是一次 `catalog_lock.c` 保护下的查表，且与数据写在同一个事务里原子生效。M3DB 把归属外置成 etcd 里的一个 key，好处是节点可以独立扩缩容，代价是**归属与数据分成两个系统、两种一致性**：etcd 里的 placement 已经是 v42，而某个节点的 shard 可能还停在 v41 的 `Initializing` 状态，中间那段不一致完全靠 `Watch` 的延迟与 `MarkShardsAvailable` 的推进来收敛。主核若要支持多节点，必须显式回答「元数据与数据的一致性边界在哪」——M3DB 的答案是「允许短暂不一致，用 shard 状态机表达」，这个答案必须写进代码而不是文档。

## 源码落点

- `src/cluster/placement/placement.go` —— `Placement` 接口（`InstancesForShard` / `Instances` / `SetInstances` / `ReplicaFactor` / `Shards` / `IsSharded` / `IsMirrored` / `IsSubclustered` / `MaxShardSetID` / `CutoverNanos` / `Version` / `Proto` / `Clone`）、`NewPlacement`、`SetInstances` 同时建 `instances` 与 `instancesByShard` 两个索引、`Instances()` 的 `sort.Sort(ByIDAscending(...))`、`Validate` 与 `validate` / `validateSubclusteredPlacement`、`Instance` 接口与 `IsLeaving` / `IsInitializing` / `IsAvailable`、`ByIDAscending` / `BySubClusterIDThenInstanceID` 两个排序类型。
- `src/cluster/placement/storage/storage.go` —— `NewPlacementStorage`、`CheckAndSet` 的「先 Validate 再 GenerateProto 再 store.CheckAndSet 再 Clone().SetVersion(v)」四步、`SetIfNotExist`、`Placement()`、`Watch()` 包成 `placement.Watch`、`PlacementForVersion`、每个写方法里的 `Dryrun()` 分支。
- `src/cluster/placement/algo/sharded.go` —— `shardedPlacementAlgorithm`、`IsCompatibleWith` 与 `errIncompatibleWithShardedAlgo`、`InitialPlacement` 的「先铺一份再循环 AddReplica」、`AddReplica` / `RemoveInstances` / `AddInstances` / `ReplaceInstances` 五个动作的 clone-then-helper-then-cleanup 形状、`MarkShardsAvailable` / `MarkAllShardsAvailable` / `BalanceShards`。
- `src/cluster/placement/algo/sharded_helper.go` —— `placeShards` 的堆 + `triedInstances` 试放、`returnInitializingShardsToSource` 的「还给来源」优化、`CanMoveShard` 的隔离组检查、`moveOneShard` 的三档顺序注释、`mostUnderLoadedInstance` 的 `totalLoadSurplus` 判据与 ID 兜底、`optimize` 的 `uniq` 防死循环、`assignLoadToInstanceSafe` 只搬 Unknown、`newHeap` 与 `instanceHeap`。
- `src/cluster/kv/etcd/store.go` —— `NewStore`、泛型 `client[ValueType, ValueWatchType]`、`CheckAndSet` / `SetIfNotExists` / `Commit` / `Watch` / `History`、`processCondition` 与 `processOp` 把 kv 条件翻译成 `clientv3.Cmp` 与 `clientv3.Op`、`value` 的 `IsNewer` 与 `Version`。
- `src/cluster/placement/placements.go` —— `Placements` 的历史快照、`NewPlacementsFromLatest`、`ProtoCompressed`、`placementsByCutoverAsc`。

## 参考

- [M3DB 官方文档：集群操作与 placement](https://m3db.io/docs/operational_guide/placement/)
- [M3DB 官方文档：隔离组与副本](https://m3db.io/docs/operational_guide/isolation_groups/)
- [etcd 事务与乐观并发](https://etcd.io/docs/latest/learning/api/#transaction)
- [m3db/m3 GitHub 仓库](https://github.com/m3db/m3)

## 与主核 / AI 的关系

主核 `engine/db/` 把「谁拥有什么」收在 catalog 与 pager 两层里、无副本概念、归属与数据同事务；M3DB 把归属外置成 etcd 里的版本化 key，用 shard 状态机表达不一致。对照两者，给 agent 五条工程启示：

1. **不可变快照 + 单 key CAS 是「无锁协调」的最简形态。** 每次变更 clone 出新对象、校验、CAS 写回、版本号由存储层给。主核若要做「表定义变更」，也应当采用「新版本对象 + 原子替换」，而不是逐字段原地改。
2. **校验失败要归成「参数错」而不是「内部错」。** `Validate` 把错误包成 `xerrors.NewInvalidParamsError`，让上层能区分重试与报错。主核的 `common/error.h` 里 `E_INVAL` 与 `E_UNKNOWN` 的分工正是同一件事，值得在 catalog 变更入口处贯彻。
3. **搬迁/迁移的优先级要按「成本」排，并把这个排序写成注释。** `moveOneShard` 的 Unknown → Initializing → Available 是三行代码加一段注释，但它是整个搬迁策略的核心。主核若实现表迁移，也应当明确「先搬什么状态的页」。
4. **「试放 + 回退」是处理复杂约束的标准手法。** `triedInstances` 这个中间数组就是为了在「因隔离组被拒」时回滚堆状态。主核在 `storage/freelist.c` 里找可用页时若遇到约束（如「不能与上一页跨 extent」），同样需要这种「记下试过的候选再放回」的模式。
5. **防死循环要有一个显式的「已处理集合」。** `optimize` 的 `uniq` map 让算法在「两个实例互相搬」时终止。主核任何迭代收敛的优化循环（如合并、回收、重平衡）都应当有等价的终止保证，而不是靠「遍历次数上限」硬截。
