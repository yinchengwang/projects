---
project: m3
feature: repair
title: 副本元数据比对与 repair 两种策略
page_type: feature
schema_version: 1
refs:
  - path: src/dbnode/storage/repair.go
    symbols: [dbRepairer, shardRepairer, repairNamespaceWithTimeRange, repairNamespaceBlockstart]
  - path: src/dbnode/storage/repair/types.go
    symbols: [DefaultRepair, OnlyCompareRepair, DefaultStrategy, FullSweepStrategy, ReplicaMetadataComparer]
  - path: src/dbnode/storage/repair/metadata.go
    symbols: [NewReplicaMetadataComparer, AddLocalMetadata, AddPeerMetadata, Compare]
---
## 一句话职责

repair 是 M3DB 的**副本事后对齐机制**：它按时间块**倒序**扫描，把本地与对端各副本的「块元数据」（大小 + 校验和）逐条比对，找出缺失、多余、不一致的块，再从对端把数据拉回来覆盖本地。它回答「三个副本里谁的这份块是对的」这个问题。它不负责首次装载数据（那是 bootstrap），不负责检测磁盘损坏（那是 `CleanupCorruptedFileSets`），也不负责决定块属于谁（那是 placement）。

## 机制是什么

**两种 Type 决定「做不做修复」，两种 Strategy 决定「扫描顺序」。** `Type` 只有两个值：`DefaultRepair`（比对 + 修复）与 `OnlyCompareRepair`（只比对不修，注释：`this is useful for looking at the metrics emitted by the comparison`）。`Strategy` 也只有两个值：`DefaultStrategy` 与 `FullSweepStrategy`，差异在一句注释里就很清楚——默认策略「比对后一旦修了某个块，就重新从最新的块开始倒序」，因此**最近的数据先被修好**，代价是历史数据可能长期轮不到；全扫策略「一直倒序到保留期尽头才回头」，适合「集群刚从没开过 repair 的状态打开」。

**比对是「以本地为基准」的三态分类。** `replicaMetadataComparer` 只做三件事：`AddLocalMetadata` 把本地元数据以 `Host: m.origin` 塞进 `metadata` 树的 `(seriesID → blockStart → []ReplicaMetadata)` 三层结构；`AddPeerMetadata` 从对端迭代器读同样结构并**顺手维护 `m.peers`**（只有 ID 不在 map 里才加，因为同一 peer 会有成千上万条元数据）；`Compare` 做真正的比对。

**`Compare` 的核心分类逻辑是四个互斥分支。** 对每个 series 的每个 blockStart，先单独扫一遍 `bm` 找 origin 自己的条目（同时记下 `originSizeVal` / `originChecksumVal`，二者分别以 `math.MaxInt64` / `math.MaxUint32` 作为「未找到」的哨兵）；再扫一遍做 peer 判断，最后对每个 peer 走四路分支：`!exists(origin) && !exists(peer)` → 跳过（两边都没有，不算比较）；`!exists(origin) && exists(peer)` → `comparedExtraBlocks++`；`exists(origin) && !exists(peer)` → `comparedMissingBlocks++`；两边都有则只看 `sizeDiffersVsOriginValue || checksumDiffersVsOriginValue` 是否为真，真才 `comparedMismatchBlocks++`。**这段代码把四种组合各自写成一段带注释 `// CHECK:` 的分支**，是这类三态比对最清晰的可审查形态。

**没有校验和的元数据被刻意跳过。** `Compare` 里有一段长注释：`if hm.Metadata.Checksum == nil { continue }`，理由是「这通常意味着数据还未合并或还在 pending，现在修会导致同一份数据在多个修复节点之间来回乒乓」。**「暂时不修」被写成一个明确的策略而不是疏漏**，代价是最近修改的数据修得慢。

**两种差异记录分开保存。** `Compare` 同时产出 `SizeDifferences` 与 `ChecksumDifferences` 两个 `ReplicaSeriesMetadata`，判据分别是「origin 没有这个块，或所有副本的大小不全相同」与「origin 没有这个块，或所有副本的校验和不全相同」。**大小与校验和分开，是因为它们指向不同的问题**：大小不同通常是「少了一个数据点」，校验和不同通常是「内容坏了或版本不同」。

## 怎么实现的

**一次 `Repair()` 每个 namespace 只修一个 blockStart。** `dbRepairer.Repair` 先用 `atomic.CompareAndSwapInt32(&r.running, 0, 1)` 占锁（失败返回 `errRepairInProgress`），再按 `strategy` 设 `repairBlockStartShortCircuitRepair`（`DefaultStrategy` → true，`FullSweepStrategy` → false，未知策略直接报错）。然后对每个 namespace 算 `repairRange = r.namespaceRepairTimeRange(n)`，把 `repairRange.Start` 减去一个 `blockSize`（注释：`Iterating backwards will be exclusive on the start, but we want to be inclusive on the start`），再 `repairRange.IterateBackward(blockSize, fn)`。

**短路逻辑写在循环体内。** 每遇到一个块：先更新 `timestamp-current-block-repair` 这个 gauge；再查 `r.repairStatesByNs.repairStates(n.ID(), blockStart)`，若上次已 `repairSuccess` 就 `return true` 继续下个块；否则 `numUnrepairedBlocks++`，并判断 `if hasRepairedABlockStart && repairBlockStartShortCircuitRepair { return true }`——**「已修好一个就只继续统计、不再实际修」**，这正是默认策略的物理形态。循环结束后 `namespaceScope.Gauge("num-unrepaired-blocks")` 与 `max-seconds-since-last-block-repair` 两个 gauge 被更新。

**「一个都没修」时补修最久未修的块。** 若整个倒序循环没有修任何块（`hasRepairedABlockStart == false`），代码走 `leastRecentlyRepairedBlockStart` 分支：这个值在循环里被持续跟踪（取 `repairState.LastAttempt` 最早的那个块），只要它非零就再修一次。**这是默认策略的兜底**，保证「已经全修好了」之后仍有轮转，不会永远只盯着最新的块。

**差异块通过 shard 的 `Repair` 接口装载。** `repairNamespaceBlockstart` 算出一个 `xtime.Range{Start: blockStart, End: blockStart.Add(blockSize)}` 后调 namespace 的修复路径，最终落到 `shardRepairer.Repair`：它先取对端元数据（`sessionAndTopo` 里带着 session 与 topology），用 comparer 比对，拿到差异后再 `loadDataIntoShard(shard, data)` 把 `result.ShardResult` 写进本地 shard，并 `recordDifferences` 记账。`shardRepairer` 还有 `shadowCompare` 与 `computeMaximumBlockSizeDifference` 两个方法，后者用于判断「大小差异是否超过阈值」，从而避免为了几个字节触发整块重传。

**只有 bootstrap 完成的库才修。** `Repair()` 第一行就是 `if !r.database.IsBootstrapped() { return nil }`——未完成 bootstrap 的库连比对都没有意义（它还没拿到自己的数据）。

**元数据结构是池化的三层树。** `replicaSeriesMetadata` 包着一个 `*Map`（`metadata.GenericMap` 系生成代码），`GetOrAdd(id)` 拿到 `ReplicaBlocksMetadata`，再 `GetOrAdd(start, m.replicaMetadataSlicePool)` 拿到 `ReplicaMetadataSlice`；`ReplicaMetadataSlice` 是带池的实现（`newReplicaMetadataSlice` 与 `newPooledReplicaMetadataSlice` 两个构造函数），`Reset()` / `Close()` 成对。**整棵树的每一层都能回收**，因为一次 repair 会创建几百万个节点。

**`Finalize()` 只有一行：`m.metadata.Close()`。** 用完必须显式回收，没有依赖 GC——这是 Go 里做高吞吐对象管理时的常见选择。

## 关键取舍

**源码事实：** `OnlyCompareRepair` 的注释直接说它「useful for looking at the metrics」；`DefaultStrategy` 的注释承认「when turning on repair for the first time in a cluster you may want to run repairs in full sweep for a while first」；`Compare` 对 `Checksum == nil` 跳过并解释「preventing nodes from repairing from each other unnecessarily even when they have identical data」，其中还有一行 `TODO(rartoul): Consider skipping series with duplicate metadata as well?`；`originSizeVal` 初值 `math.MaxInt64`、`originChecksumVal` 初值 `math.MaxUint32`；`peerBlockMetadataComparison.Reset()` 用 `*m = peerBlockMetadataComparison{}` 整体清零；`dbRepairer.Repair` 的 CAS 失败返回 `errRepairInProgress`；`Repair` 第一行是 `IsBootstrapped()` 检查。

**架构推论：**
- **「一次只修一个块」是为了让 repair 可被随时打断。** 短路的收益不只是「省工作量」，更是「把 repair 切成很多个小的、可中断的单元」——每个 tick 只推进一点。代价是「全量修复一个保留期需要很多轮」。
- **「没有校验和就跳过」是一个防止震荡的必要条件。** 如果不跳过，两个节点会因为「各自都有未合并的数据」而互相认为对方缺，来回重传形成乒乓。**「宁可不修」在这一刻比「尽力修」正确**，这条判断需要写进注释才不会被后人当成 bug 修掉。
- **大小与校验和分离是两类故障的分离。** 大小不同 → 缺数据点；校验和不同 → 内容不一致。合并成一个「不一样」的布尔会丢掉诊断信息，也会丢掉 `computeMaximumBlockSizeDifference` 这种「小差异可以忍」的优化空间。
- **比对以本地为基准，所以 repair 是「拉」而不是「推」。** 每个节点都独立判断「我比谁少了什么」，然后去拉。这让 repair 天然可并行，不需要全局协调；代价是若两个节点同时判断「对方缺」，就会重复拉同一份数据。

**而有一处主核明显更强：** 主核 `engine/db/` 里没有 repair，因为它没有副本——但它有一个**更强的不变式机制**：`txn/mvcc.c` 的版本链 + `txn/vacuum.c` 的清理，让「某个版本的数据是否存在」由 xid 唯一决定，不存在「两个副本对同一块给出不同答案」的情形。M3DB 的 repair 本质上是在**事后推断「谁对」**：它拿大小与校验和当代理指标，无法回答「这个块里第 137 个数据点值不对，谁的是对的」。**主核的 `wal/recovery.c` 能在崩溃后用日志精确重放到某个 LSN，M3DB 的 repair 只能在副本之间投票（且没有真正的投票，只是「以本地为基准判断缺什么」）**。这是有副本 vs 无副本的根本差别：有副本就必须有一个对账机制，而这个机制注定只能做到「大致对齐」。

## 源码落点

- `src/dbnode/storage/repair.go` —— `dbRepairer` 结构（`database` / `ropts` / `repairStatesByNs` / `running` / `status`）、`Repair()` 的 CAS 占锁 + 按 strategy 设短路标志 + 逐 namespace `IterateBackward`、循环内的「已成功就跳过」「已修一块就只统计」两处短路、`leastRecentlyRepairedBlockStart` 的兜底补修、`namespaceRepairTimeRange`、`repairNamespaceBlockstart`、`repairNamespaceWithTimeRange`、`markRepairAttempt`、四个 gauge（`timestamp-current-block-repair` / `num-unrepaired-blocks` / `max-seconds-since-last-block-repair` / `status`）、`shardRepairer` 的 `Repair` / `loadDataIntoShard` / `recordDifferences` / `computeMaximumBlockSizeDifference` / `shadowCompare`、`repairerNoOp` 空实现。
- `src/dbnode/storage/repair/types.go` —— `Type`（`DefaultRepair` / `OnlyCompareRepair`）与 `Strategy`（`DefaultStrategy` / `FullSweepStrategy`）两组枚举及各自的长注释、`validTypes` / `validStrategies`、`MarshalYAML` / `UnmarshalYAML` 的「空字符串取默认值」、`ReplicaMetadataSlice` / `ReplicaBlocksMetadata` / `ReplicaSeriesMetadata` / `ReplicaMetadataComparer` 四个接口、`MetadataComparisonResult` 与 `PeerMetadataComparisonResult` 的字段、`PeerMetadataComparisonResults.Aggregate`。
- `src/dbnode/storage/repair/metadata.go` —— `replicaMetadataSlice` 与池化版本、`replicaBlockMetadata`、`replicaBlocksMetadata`（`map[xtime.UnixNano]ReplicaBlockMetadata`）、`replicaSeriesMetadata`、`NewReplicaMetadataComparer`、`AddLocalMetadata` / `AddPeerMetadata` 的三层 `GetOrAdd`、`Compare` 的四路 `// CHECK:` 分支与 `Checksum == nil` 跳过注释、`peerBlockMetadataComparison.Reset` 的整体清零、`Finalize` 的 `m.metadata.Close()`。

## 参考

- [M3DB 官方文档：repair 机制](https://m3db.io/docs/operational_guide/repair/)
- [M3DB 官方文档：bootstrap 与数据修复](https://m3db.io/docs/operational_guide/bootstrap/)
- [m3db/m3 GitHub 仓库](https://github.com/m3db/m3)
- [反熵修复与 Merkle 树比较](https://en.wikipedia.org/wiki/Anti-entropy)

## 与主核 / AI 的关系

主核 `engine/db/` 用「MVCC 版本链 + WAL 精确重放」保证单一副本内的确定性；M3DB 用「元数据比对 + 拉取覆盖」在副本之间达成大致一致。对照两者，给 agent 五条工程启示：

1. **三态比对要把四种组合各写一段，并加 `// CHECK:` 注释。** `Compare` 里 `!origin && !peer` / `!origin && peer` / `origin && !peer` / `origin && peer` 四段各自独立，让「哪个分支漏了」可以靠肉眼核对。主核若实现任何「两份状态对比」的逻辑（如索引重建校验），也应当用这种穷举写法而不是嵌套 if。
2. **「暂时不处理」必须写成显式分支并给理由。** `Checksum == nil` 就 `continue` 的那段注释解释了「修了会导致乒乓」。主核的 `txn/vacuum.c` 里若遇到「版本链不完整」这类情况，也应当区分「现在修」与「等它稳定再修」。
3. **两类差异要分开记录，不要合成一个布尔。** `SizeDifferences` 与 `ChecksumDifferences` 各自独立，才能驱动不同的后续策略（大小差异可容忍阈值、校验和差异必须重传）。主核的 `common/crc.c` 若同时校验长度与内容，也应当把两类失败分开上报。
4. **长任务要能被切成可中断的小单元。** 「每次只修一个 blockStart + 短路只统计」让 repair 可以随 tick 推进而不阻塞。主核若实现大表重建，同样应当把工作切成「每次一小片 + 记录进度」的形式。
5. **对象池要覆盖比对过程的每一层结构。** `replicaMetadataSlicePool` 与三层 `GetOrAdd` 说明他们预期一次比对会分配海量小对象。主核若在 `query/` 里做大规模中间结果累积，也应当有对应的池化策略，而不是依赖分配器。
