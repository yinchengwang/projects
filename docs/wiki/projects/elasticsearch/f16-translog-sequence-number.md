---
project: elasticsearch
feature: translog-sequence-number
title: Translog 与 sequence number：每条操作带序号，恢复时去重并保序
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/translog/TranslogHeaderWriter.java
    symbols: [TranslogHeaderWriter, FIXED_INDEX_HEADER_SIZE, SEQ_NO_OFFSET, PRIMARY_TERM_OFFSET, OPERATION_TYPE_OFFSET, writeIndexHeader]
  - path: server/src/main/java/org/elasticsearch/index/translog/Translog.java
    symbols: [Translog, Operation, seqNo, primaryTerm, add, Location, Durability]
  - path: server/src/main/java/org/elasticsearch/index/translog/MultiSnapshot.java
    symbols: [MultiSnapshot, SeqNoSet, getAndSet, overriddenOperations, skippedOperations]
  - path: server/src/main/java/org/elasticsearch/index/seqno/LocalCheckpointTracker.java
    symbols: [LocalCheckpointTracker, hasProcessed, markSeqNoAsProcessed, advanceMaxSeqNo, getProcessedCheckpoint]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [hasBeenProcessedBefore, compareOpToVersionMapOnSeqNo, compareOpToLuceneDocBasedOnSeqNo, innerNoOp, applyNoOpToLucene]
  - path: server/src/main/java/org/elasticsearch/index/seqno/ReplicationTracker.java
    symbols: [ReplicationTracker, updateGlobalCheckpointForShard, updateGlobalCheckpointOnPrimary, getGlobalCheckpoint, CheckpointState]
---

# Translog 与 sequence number：每条操作带序号，恢复时去重并保序

## 先讲个场景

主分片接到一篇文档的写请求，给它分配一个序号 42，把操作写进 translog，然后复制给两个副本。主分片在把 42 发给副本 1 之后、发给副本 2 之前宕机了。副本 1 已经收到 42，副本 2 没有。集群提升副本 1 为新主，它本地已有 42；后续恢复流程可能又从旧主的 translog 里读到一条 42——如果照单全收，同一个操作就被应用了两次。更糟的是，写操作不是严格按序到达的：bulk 里的操作可能乱序，重试的请求可能重复投递，主副切换时更会出现"同一个序号在两个分片上状态不同"。

sequence number（简称 seqno）就是为了解决这类问题而引入的：给每一个写操作分配一个全分片递增、全局唯一的序号，让"这条操作我处理过没有"变成一个可以用数字比较的问题。恢复时看到 seqno 42，只要本地检查点已经处理过 42，就跳过——不管它来自 translog 重放、peer recovery 还是主副 resync。理解这套机制，就理解了 ES 为什么能在乱序、重试、主副切换的混乱中仍然保证每个操作恰好生效一次。

难点在于"处理过没有"不是查一次就能定论：序号空间里有空洞（未分配的高序号）、有被裁剪失效的老操作、有主副 term 不同的同号操作。ES 把这些复杂性拆到几个各司其职的组件里——translog 记录携带 seqno 与 primary term、检查点记录已持久化位置、`LocalCheckpointTracker` 追踪已处理序号、`MultiSnapshot` 在恢复时按 seqno 去重。这一页把这些组件串成一条完整链路。

## 一句话职责

Translog 的每条操作记录都携带 `seqNo` 与 `primaryTerm`，让恢复与复制能据此识别重复、判断新旧、保证按序处理，从而在主副切换与乱序投递下实现"每条操作恰好生效一次"。

## 机制是什么

### seqno 是操作的全局身份

在 translog 里，每个操作（Index、Delete、NoOp）都继承 `Translog.Operation` 基类，基类有 `seqNo` 与 `primaryTerm` 两个 `final long` 字段，通过 `seqNo()` 与 `primaryTerm()` 暴露。`seqNo` 是分片内单调递增的操作序号，由主分片分配；`primaryTerm` 是主分片任期号，每次主分片切换递增。两者合起来构成操作的身份：seqno 决定顺序与去重，term 决定这条操作来自哪个任期——旧任期发来的同号操作必须被拒绝，否则脑裂期间的老主会覆盖新主的数据。序号空间里还有两个特殊值：`UNASSIGNED_SEQ_NO = -2L` 表示尚未分配，`NO_OPS_PERFORMED = -1L` 表示还没有任何操作。

### 头部布局把序号写在固定偏移

`TranslogHeaderWriter` 为不同操作类型写固定长度的头部。以 Index 为例，`FIXED_INDEX_HEADER_SIZE = 39` 字节，其中 `OPERATION_TYPE_OFFSET = 4`、`VERSION_OFFSET = 6`、`SEQ_NO_OFFSET = 14`、`PRIMARY_TERM_OFFSET = 22`。`writeIndexHeader` 用 `ByteUtils.writeLongBE` 把 `index.seqNo()` 与 `index.primaryTerm()` 以大端序写进对应偏移。Delete 用同样的 `SEQ_NO_OFFSET = 14` 与 `PRIMARY_TERM_OFFSET = 22`，只是头更短（`FIXED_DELETE_HEADER_SIZE = 30`）；NoOp 的头最短（21 字节），seqno 写在偏移 5、term 写在偏移 13。这种"固定偏移写长整型"的设计让读取方可以不解析整个操作就定位序号，恢复时能快速跳过已处理记录。

### 写入时 term 单调性校验

`Translog.add(Operation)` 在写入前做一道校验：若 `operation.primaryTerm() > current.getPrimaryTerm()`，说明操作来自比当前更新的任期，这是不可能的（分片应当先切换 term 才能接收该任期操作），于是断言失败并抛 `IllegalArgumentException`。这道检查防止旧 translog 文件混入更高 term 的记录。校验通过后，`current.add(serialized, operation.seqNo())` 把序号交给 writer，writer 记录到 `nonFsyncedSequenceNumbers` 与检查点里。

### 恢复时按 seqno 去重

恢复读取由 `MultiSnapshot` 负责。它组合多个 `TranslogSnapshot`，从最新代往最老代遍历（`index = translogs.length - 1`，循环 `index >= 0`）。`next()` 每取一条操作就判断：`op.seqNo() == UNASSIGNED_SEQ_NO || seenSeqNo.getAndSet(op.seqNo()) == false` 才返回，否则计入 `overriddenOperations` 并跳过。`SeqNoSet` 用 `HashMap<Long, CountedBitSet>` 按 1024 一组分桶，`getAndSet` 返回该序号之前是否出现过——本质是位图版的"已见集合"。因为遍历顺序是从新到老，同一个 seqno 总能先看到最新那次写入，老版本自然被判定为重复而跳过。这正是主副切换后"新任期的操作优先"的实现方式。

### 本地检查点追踪处理进度

`LocalCheckpointTracker` 维护两个独立进度：`maxSeqNo`（已分配的最大序号）与 `processedCheckpoint`（已处理的最大连续前缀）。`hasProcessed(seqNo)` 判断某个序号是否已被处理——这正是 `InternalEngine.hasBeenProcessedBefore(op)` 的实现，在应用操作前查一遍就能跳过重复。`markSeqNoAsProcessed(seqNo)` 把序号标记为已处理并推进连续前缀。两个进度独立是因为"分配了"不等于"处理了"：主分片可能已分配序号 45，但 43 还在处理中，此时 max=45、processed=42，中间是空洞。

### 主副传递与 global checkpoint

主分片把带 seqno 的操作发给副本，副本各自写 translog 并应用，随后把本地检查点回报给主。`ReplicationTracker` 维护每个分片副本的 `CheckpointState`（含 localCheckpoint 与 globalCheckpoint），主分片用 `computeGlobalCheckpoint` 取所有 in-sync 副本检查点的最小值——这保证 global checkpoint 之前的操作在所有副本都持久化了。`updateGlobalCheckpointForShard` 在副本回报时更新对应分片的检查点，`updateGlobalCheckpointOnPrimary` 重算全局值。global checkpoint 会被写进 translog 检查点（`Checkpoint.globalCheckpoint` 字段），从而持久化为恢复起点。

<figure class="wiki-viz" data-viz="es-seqno-record-layout" data-kind="struct-layout" data-title="操作记录里 seqno 与 primary term 的字段"></figure>

<figure class="wiki-viz" data-viz="es-seqno-primary-replica" data-kind="sequence-diagram" data-title="主副分片传递 seqno 的时序"></figure>

## 数据结构长什么样

### Translog.Operation 的继承体系

`Operation` 是一个 sealed 抽象类，允许 `Index`、`Delete`、`NoOp` 三个实现。基类字段 `seqNo` 与 `primaryTerm` 是被所有子类共享的，通过构造器一次性赋值。`Index` 在基类之上还有 `uid`、`version`、`source`、`routing`、`autoGeneratedIdTimestamp`；`Delete` 有 `uid` 与 `version`；`NoOp` 只有 `reason`。`compareOpToVersionMapOnSeqNo` 在做新旧判断时，若 `seqNo > versionValue.seqNo` 返回 OP_NEWER，相等时还会断言 `versionValue.term == primaryTerm`——序号相同但 term 不同说明数据错乱，断言直接失败。

### 固定偏移的头部字节

Index 的 39 字节头部布局像一张小表：偏移 0–3 是操作总长度，4 是类型字节，5 是序列化格式，6–13 是 version（8 字节长整型），14–21 是 seqno，22–29 是 primaryTerm，30–37 是 autoGeneratedIdTimestamp，38 起是 uid 长度的 VInt 与 uid 字节。seqno 与 term 都被放在 8 字节对齐的偏移上，用 `writeLongBE` 大端写入。这种布局让读取端能用固定偏移直接读到序号，不必先解析变长字段。

### SeqNoSet 的分桶位图

`MultiSnapshot.SeqNoSet` 把序号按 `value / 1024` 分成 key，`Map<Long, CountedBitSet>` 每个 key 对应一个 1024 位的位图；`getAndSet(value)` 取 `value % 1024` 的位，返回旧值并置位。相比一个巨大的 `Set<Long>`，位图把连续序号的去重压到极小的内存——一万个连续序号只占约 10 个位图（每个 1024 位）。代价是无法高效处理稀疏且跨度极大的序号，但 translog 里的序号基本连续，这个取舍非常划算。

### 检查点里的序号锚点

`Checkpoint` 有 `minSeqNo` 与 `maxSeqNo` 两个字段，描述该代 translog 覆盖的序号范围；`trimmedAboveSeqNo` 标记被裁剪的序号上界，`maxEffectiveSeqNo()` 把上界收敛到有效值。`minGenerationForSeqNo(seqNo, writer, readers)` 遍历 reader，找第一个 `seqNo <= reader.getCheckpoint().maxEffectiveSeqNo()` 的代——这就是"某个序号落在哪个日志文件"的映射，删除策略与恢复都靠它定位。

### 版本表与 Lucene 文档里的 seqno

除了 translog，序号还被写进 Lucene 文档本身（`_seq_no` doc values）与内存中的 `LiveVersionMap`。`compareOpToLuceneDocBasedOnSeqNo` 在版本表未命中时，用 `VersionsAndSeqNoResolver.loadDocIdAndSeqNo` 从索引里读出文档序号再比较。这意味着"这条操作是否比现有文档新"可以在内存与磁盘两条路径上判断——内存表命中时快，未命中时回 Lucene 读。序号成为横跨 translog 与索引的统一版本号。源码注释还点明一个细节：在关闭了 sequence number 的索引上，`PruningMergePolicy` 会把已完全复制的文档的 `_seq_no` 剪掉，读取时允许缺失并当作 `UNASSIGNED_SEQ_NO`，因为被剪掉的文档一定比任何还能走到这条路径的操作都老，判为 OP_NEWER 是正确的。

### 复制跟踪器的检查点表

`ReplicationTracker` 为 replication group 里每个分片维护一份 `CheckpointState`，字段有 `localCheckpoint`、`globalCheckpoint`、`inSync` 与 `tracked`。主分片用 `computeGlobalCheckpoint` 在所有 in-sync 状态里取本地检查点的最小值，这就是"所有副本都确认持久化"的边界。这份表是内存态——每次副本回报时更新，每次集群状态变化时重建——只把结果（global checkpoint）写进 translog 检查点做持久化。于是序号的去重状态分成两级：本机"处理过没有"由位图追踪，全组"持久化到哪"由检查点表汇聚，各管一层。

<figure class="wiki-viz" data-viz="es-seqno-dup-skip-flow" data-kind="flow-chart" data-title="重复 seqno 被跳过的判定"></figure>

## 怎么实现的

### 写入路径：分配、记录、传递

主分片收到操作时，seqno 由复制子系统分配（分配逻辑在 `InternalEngine` 之外，通过 `assertIncomingSequenceNumber` 断言主分片操作进来时序号未分配，分配后写入）。操作被包装成 `Translog.Index` / `Delete` / `NoOp`，`Translog.add` 校验 term 不超前后调 `current.add(serialized, operation.seqNo())`，把序号与序列化记录一起交给 writer。writer 把序号加入 `nonFsyncedSequenceNumbers`，同步成功后通过 `persistedSequenceNumbersConsumer` 告知复制层哪些序号已持久化。随后主分片把同样的操作（带 seqno 与 term）发给每个副本，副本以 `Operation.Origin.REPLICA` 在自己的 engine 上应用。

### 应用前去重：hasBeenProcessedBefore

这是去重的核心判定。`InternalEngine.hasBeenProcessedBefore(op)` 直接返回 `localCheckpointTracker.hasProcessed(op.seqNo())`。在 `planIndexingAsNonPrimary`（副本与恢复路径）里，若 `hasBeenProcessedBefore(index)` 为真，操作被规划为跳过（`processButSkipLucene`），不再改 Lucene 文档。删除路径同理（`planDeletionAsNonPrimary`）。因为处理过的序号会被 `markSeqNoAsProcessed` 记进 tracker，重复投递的同一 seqno 走到这里就会被挡住。断言还要求调用方持有对应序号的 keyed lock（NoOp 用 `noOpKeyedLock`，其他操作用 versionMap 的 keyed lock），保证同一序号不会被并发处理两次。

### 恢复时去重：MultiSnapshot 的逆序遍历

恢复读取的快照是 `MultiSnapshot`，它把多个 translog reader 的快照组合起来，从最新代往最老代读。`next()` 里的 `seenSeqNo.getAndSet` 是关键：第一次见到某 seqno 返回 false（未见过），操作被返回；之后在任何更老代里再见到同序号，返回 true（见过），`overriddenOperations++` 并继续循环跳过。因为新代优先，最终保留的是每个序号的最新版本。`skippedOperations()` 把各快照跳过数加上 overriddenOperations 统计出来，供恢复日志报告。

### 空洞与 NoOp：填平序号间隙

序号可能不连续：主分片分配了 45，但 43 因某种原因没有实际文档操作。为了让 local checkpoint 能连续推进，`InternalEngine` 在 `recoverFromTranslogInternal` 之前会用 `innerNoOp(new NoOp(seqNo, primaryTerm, PRIMARY, ...reason="filling gaps"))` 为缺失的序号写 NoOp 记录。NoOp 同样进 translog（`translog.add(new Translog.NoOp(...))`），并 `markSeqNoAsProcessed`。于是检查点可以从 42 连续推到 45，不会被一个空洞卡住——NoOp 是序号连续性的"填充物"。

### 新旧判定：seqno 与 term 的双键比较

除了"处理过没有"，还要判断"这条操作是否比现有文档新"。`compareOpToVersionMapOnSeqNo` 与 `compareOpToLuceneDocBasedOnSeqNo` 用 seqno 做主判据：`op.seqNo() > versionValue.seqNo` 才是 OP_NEWER，否则 OP_STALE_OR_EQUAL。相等时断言 term 一致。这种"seqno 定序、term 定身份"的双键设计，让乱序到达的旧操作不会覆盖新文档——比如序号 40 的重试请求晚于 42 到达，比较结果是 OP_STALE_OR_EQUAL，被当作 stale 跳过。

### 主副 resync：补齐差异

主副切换后，新主与存活副本之间可能有序号差异。`PrimaryReplicaSyncer` 启动 resync 任务，`IndexShard` 在 `primaryReplicaResyncInProgress` 标志下协调：把本分片的 translog 快照发给副本，副本按 seqno 判断哪些已处理、哪些需要补。`relocated()` 与 `activatePrimaryMode` 保证 resync 完成前不允许主分片重定位。resync 结束后日志报告 `resyncedOperations` 数量。 seqno 在这里既是"补哪些"的依据，也是"补完了没"的判据。

### global checkpoint 的持久化闭环

副本处理完操作后把 local checkpoint 回报主分片，`ReplicationTracker.updateGlobalCheckpointForShard` 更新该副本状态，`updateGlobalCheckpointOnPrimary` 用 `computeGlobalCheckpoint` 重算全局最小值。主分片把新的 global checkpoint 通过 `asyncEnsureGlobalCheckpointSynced` 写进 translog 检查点。恢复时，`Translog.recoverFromFiles` 读到的检查点里带 globalCheckpoint，`IndexShard` 用它调用 `updateGlobalCheckpointOnReplica(globalCheckpoint, "read from translog checkpoint")`。于是"哪些操作在所有副本持久化"这个信息跨重启得以保留，成为删除与恢复的安全边界。

## 一次操作里数据怎么变

跟踪序号 42 从写入到恢复的完整旅程。

| 步 | 位置 | seqno 状态 | 关键不变量 |
|---|---|---|---|
| 1 | 主分片分配 | `UNASSIGNED_SEQ_NO` → 42 | 分片内单调递增 |
| 2 | 写 translog | 头部偏移 14 写入 42，偏移 22 写 term | term 不超前 |
| 3 | 复制到副本 | 副本以 REPLICA origin 应用 42 | 同序号同 term |
| 4 | 副本标记处理 | `markSeqNoAsProcessed(42)` | 连续前缀推进 |
| 5 | 主分片宕机恢复 | `MultiSnapshot.next()` 见 42 | 新代优先 |
| 6 | 重复投递的 42 | `hasProcessed(42)` 为真 → 跳过 | 恰好生效一次 |

### 为什么逆序遍历能保证"最新胜出"

`MultiSnapshot` 从最新代往最老代读，是为了让重复 seqno 的第一次出现总是最新版本。假如顺序反过来（从老到新），一个老代的 seqno 42 会先被返回，新代的 42 被判重复跳过——结果恢复到的是旧值，数据倒退。逆序遍历加上 `getAndSet` 的"首次见即采纳"语义，把"哪个版本最新"变成一个由遍历顺序保证的不变量，不需要比较 term 或时间戳。

### 去重发生在哪几层

seqno 去重不止一处：恢复时 `MultiSnapshot` 按序号跳过老版本；引擎应用前 `hasBeenProcessedBefore` 跳过已处理序号；新旧比较 `compareOpToVersionMapOnSeqNo` 把 stale 操作挡在 Lucene 之外；NoOp 填充空洞让检查点连续推进。这四层分别对应"恢复读"、"引擎写"、"版本比较"、"序号连续性"四个不同问题，共用同一个 seqno 语义但落在不同组件，避免任何单点承担全部逻辑。

### 主副 term 如何防止脑裂

设想老主在 term 5 分配了 seqno 42，还没复制完就失联；新主在 term 6 也分配了 seqno 42（不同操作）。当老主的操作迟到达副本，副本的 `Translog.add` 会校验 `operation.primaryTerm() > current.getPrimaryTerm()`？这里是 5 < 6，不会触发；但引擎层的 `compareOpToVersionMapOnSeqNo` 在 seqno 相等时会断言 term 一致——不一致说明冲突，由更高层的复制协议（primary term 校验在 `IndexShard` 的请求处理入口）拒绝老 term 请求。seqno 提供顺序，term 提供任期身份，两者缺一不可。

### seqno 与 translog 删除的联动

`minGenerationForSeqNo` 把序号映射到代，删除策略据此决定"安全提交点之后的操作不再需要日志"。而 global checkpoint 正是"所有副本都持久化的最大序号"，它被写进检查点，成为恢复与删除的共同基准。这形成闭环：写入分配 seqno → 持久化 → 副本确认 → global checkpoint 前进 → 检查点记录 → 删除老日志 → 恢复时从检查点开始只读需要重放的部分。

## 关键取舍

### 固定偏移 vs 变长编码

seqno 与 term 被写在固定偏移、以 8 字节大端存储，而不是变长编码。代价是头部稍大（Index 头 39 字节），换来的是读取端能直接定位序号、无需解析整个记录。恢复要扫描海量记录时，这个"跳着读"的能力非常关键。变长编码省空间但要求顺序解析，不适合恢复场景。

### 位图去重 vs 全量 Set

`SeqNoSet` 用分桶位图而非 `Set<Long>`。连续序号下位图内存效率极高，代价是对稀疏超大序号不友好。translog 的序号天然连续（由主分片单调分配），这个假设让位图成为正确选择。

### 逆序遍历 vs 比较 term 取最新

恢复选择"从新到老遍历 + 首次见即采纳"，而不是"遍历所有版本再按 term 比大小"。前者把决策编码进遍历顺序，简单且只需一个位图；后者要为每个序号保存候选并比较。前者依赖"新代文件总是后写"这一文件生命周期不变量，后者更通用但更复杂。ES 选了更简单的一侧。

### 四层去重 vs 单点去重

去重分散在恢复读、引擎写、版本比较、NoOp 填充四处，而不是一个"全局去重器"。好处是每层只需判断自己关心的一个维度，逻辑简单可测；代价是必须保证各层对 seqno 语义理解一致——这正是 `SequenceNumbers` 常量与断言在守护的东西。

## 边界与常见误解

**误解一：以为 seqno 是全局跨索引递增。** 它只在单个分片内单调分配，不同分片的 seqno 各自独立；primary term 也是分片级的任期号。

**误解二：以为同一个 seqno 一定对应同一操作。** 主副切换后不同 term 可能分配相同 seqno 给不同操作，所以判断新旧必须 seqno 与 term 一起看，相等 seqno 时 term 必须一致。

**误解三：以为恢复去重靠比较 term 大小。** 实际靠 `MultiSnapshot` 从新到老逆序遍历，同 seqno 只保留第一次（最新代）出现的版本，`getAndSet` 返回旧值即跳过。

**误解四：以为 `UNASSIGNED_SEQ_NO` 是 0。** 它是 `-2L`，`NO_OPS_PERFORMED` 是 `-1L`；主分片操作进来时 seqno 必须是未分配状态，分配发生在引擎之外。

**误解五：以为检查点只有一个进度。** `LocalCheckpointTracker` 同时维护 maxSeqNo（已分配上界）与 processedCheckpoint（已处理连续前缀），两者独立；空洞靠 NoOp 填平才能推进前缀。

**误解六：以为 NoOp 是空操作不落盘。** `innerNoOp` 为填洞创建的 NoOp 会写进 translog（`translog.add(new Translog.NoOp(...))`）并标记处理，是序号连续性的实体。

**误解七：以为 seqno 只存在 translog 里。** 它还写进 Lucene 文档的 `_seq_no` 与内存版本表，读写两侧的序号比较共用同一语义；`VersionsAndSeqNoResolver` 负责从索引读回。

**误解八：以为 global checkpoint 是某副本的本地检查点。** 它是所有 in-sync 副本 local checkpoint 的最小值，由 `computeGlobalCheckpoint` 计算，代表"所有副本都持久化的边界"，并写进 translog 检查点持久化。

**误解九：以为散列优先级高于序号。** translog 头里 seqno 写在固定偏移 14（Index/Delete），`noOp` 写作偏移 5；读取端靠固定偏移直接取，不靠变长解析。

**误解十：以为 `hasProcessed` 查的是 translog。** 它查的是内存里的 `LocalCheckpointTracker`（位图前缀），translog 只负责持久化记录与检查点；二者在恢复时通过重放对齐。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/translog/TranslogHeaderWriter.java` | `SEQ_NO_OFFSET` / `PRIMARY_TERM_OFFSET` / `writeIndexHeader` | 序号与 term 的固定偏移写入 |
| `server/src/main/java/org/elasticsearch/index/translog/Translog.java` | `Operation` / `seqNo` / `add` | 记录携带序号与 term 及校验 |
| `server/src/main/java/org/elasticsearch/index/translog/MultiSnapshot.java` | `SeqNoSet` / `getAndSet` / `overriddenOperations` | 恢复逆序去重 |
| `server/src/main/java/org/elasticsearch/index/seqno/LocalCheckpointTracker.java` | `hasProcessed` / `markSeqNoAsProcessed` | 已处理序号追踪 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `hasBeenProcessedBefore` / `compareOpToVersionMapOnSeqNo` / `innerNoOp` | 应用前去重、新旧比较、填洞 |
| `server/src/main/java/org/elasticsearch/index/seqno/ReplicationTracker.java` | `updateGlobalCheckpointForShard` / `computeGlobalCheckpoint` | 主副检查点汇聚 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`Translog.Operation`、`MultiSnapshot`、`LocalCheckpointTracker` 的源码出处。
- [Elasticsearch translog 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-translog.html)：translog 与 sequence number 的官方说明。
- [Elasticsearch 分片复制文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/replication.html)：主副分片如何通过序号与 term 保持一致。

## 与主核 / AI 的关系

主核的 WAL 用事务号做顺序标识，ES 把同样的思想做成"seqno + term + 检查点 + 位图去重"的组合。五条可迁移经验：

1. **给每条操作一个单调序号。** 让"处理过没有"变成数字比较，去重与保序都变得可判定。
2. **序号定序、任期定身份。** 主副切换下只有 seqno 不够，必须用 term 区分不同任期的同号操作。
3. **把决策编码进遍历顺序。** 逆序遍历 + 首次见即采纳，用顺序替代复杂的候选比较。
4. **位图表达连续集合。** 序号天然连续时，分桶位图比 Set 省几个数量级的内存。
5. **填洞保证连续性。** NoOp 把序号空洞变成实体记录，让检查点能连续推进，避免被单个缺口卡死。
