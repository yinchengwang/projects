---
project: weaviate
feature: hnsw-delete-reconnect
title: HNSW 删除：逻辑删除与图修复与重连
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/vector/hnsw/delete.go
    symbols: [Delete, addTombstone, cleanUpTombstonedNodes, copyTombstonesToAllowList, removeTombstonesAndNodes]
  - path: adapters/repos/db/vector/hnsw/delete.go
    symbols: [reassignNeighborsOf, reassignNeighbor, connectionsPointTo, reconnectNeighboursOf, replaceDeletedEntrypoint]
  - path: adapters/repos/db/vector/hnsw/neighbor_connections.go
    symbols: [neighborFinderConnector, doAtLevel, selectNeighborsHeuristic, writeLayer, processRecursively]
  - path: adapters/repos/db/vector/hnsw/commit_logger.go
    symbols: [AddTombstone, RemoveTombstone, DeleteNode, AddLinkAtLevel, ReplaceLinksAtLevel]
  - path: adapters/repos/db/vector/hnsw/index.go
    symbols: [tombstones, tombstoneCleanupRunning, tombstoneCleanupCallbackCtrl, entryPointID, hasTombstone]
---

# HNSW 删除：逻辑删除与图修复与重连

## 先讲个场景

一个 collection 里删掉一条向量。如果直接把它从邻接表里抹掉，所有指向它的邻居会突然断边——图可能出现「洞」，查询走到这附近就走不下去，本来能搜到的点被漏检。但如果同步修完所有邻边再返回，删除请求就得等一轮全图扫描，延迟不可接受。

Weaviate 把删除拆成两拍：**同步打墓碑，异步修图**。`Delete` 只在 `h.tombstones` 里记一笔并写 `AddTombstone` 日志，查询立刻不再返回这个点；真正的边修复交给后台周期任务 `cleanUpTombstonedNodes`：它把被删点从邻居的邻接表里摘掉，用 `neighborFinderConnector` 的递归路径把邻居重新互连，换掉被删的入口点，最后才把墓碑和节点物理清除。删除即时生效与图结构修复因此彻底分离。

这一页盯住四件事：逻辑删除到底标记了什么；后台清理按什么顺序修复图；邻居之间怎么补边保证子图仍连通；以及哪些边界（入口点、只剩一个节点、内存压力）会让修复暂停或走特殊分支。

<figure class="wiki-viz" data-viz="weaviate-delete-relink-machine" data-kind="step-machine" data-title="删除后邻居退出与补边重连的推进过程"></figure>

## 一句话职责

`Delete` 先 `addTombstone` 在 `h.tombstones` 与提交日志里标记不可见，若删的是入口点就 `resetIfOnlyNode` / `deleteEntrypoint`  Immediate 处理；后台 `cleanUpTombstonedNodes` 把墓碑拷成 `deleteList`，`reassignNeighborsOf` 并发扫描节点、对仍指向删除集的邻居调 `reassignNeighbor` → `reconnectNeighboursOf`（复用插入的 `neighborFinderConnector` 递归补边与 `selectNeighborsHeuristic` 剪枝），随后 `replaceDeletedEntrypoint`、`removeTombstonesAndNodes` 完成物理清除，全程以墓碑与链接事件落盘。

## 机制是什么

### 删除的第一拍只是打墓碑

`Delete` 加三把锁（`compressActionLock.RLock`、`deleteVsInsertLock.Lock`、`deleteLock.Lock`）后调 `addTombstone(ids...)`：在 `h.tombstones` 这个 `map[uint64]struct{}` 里记 ID 并写 `AddTombstone` 日志，新增墓碑时累加 `vector_index_tombstones` 指标。此时节点还在 `h.nodes` 里、邻居表也没动，但查询侧已经能感知：`insertViableEntrypointsAsCandidatesAndResults`、`connectNeighborAtLevel`、`tryEpCandidate` 都会跳过墓碑节点，`hasTombstone` 是统一的判断入口。删除因此「即时不可见」，但图结构暂时带洞。

### 入口点被删要特殊处理

墓碑打完后，`Delete` 对每个被删 ID 检查 `h.getEntrypoint() == id`。若入口点被删，且 `resetIfOnlyNode` 发现它是图里唯一节点，就重置整个索引让它回到空图状态；否则 `deleteEntrypoint` 借 `repairGlobalEntrypoint` 在锁内换一个新入口并写日志。源码注释解释原因：近空图上入口点是唯一可连的节点，若它带墓碑，后续插入会连不上任何点、变成孤立节点。所以入口点不能等到后台周期再修——它牵涉后续插入的正确性，必须在删除路径里即时处理。

### 第二拍：后台周期清理

`cleanUpTombstonedNodes` 由周期任务触发（通过 `tombstoneCleanupCallbackCtrl` 注册的清理回调，周期来自配置的 `CleanupIntervalSeconds`），开头用 `tombstoneCleanupRunning.CompareAndSwap(false, true)` 保证同一时刻只有一轮清理在跑。它加 `compressActionLock.RLock`，设 `recover` 把 panic 转成错误（避免吞掉 panic 让周期误报成功），用 `resetCtx` 与 `shouldAbort` 组合成 `breakCleanUpTombstonedNodes` 回调——重置、关闭、外部中止都能让清理优雅退出。

清理还带内存闸门：`tombstoneCleanupMemoryNeeded` 是 100MB 的估算值，`allocChecker.CheckAlloc` 在开始前同步检查、通过后起一个 ticker 周期检查，压力一来 `memCancel` 让清理中止。这是大规模图墓碑清理必须有的保护——修复过程本身会分配大量临时结构。

### 墓碑数量决定清理是否值得跑

`copyTombstonesToAllowList` 在拷快照前先算 `numberOfTombstones := len(h.tombstones)`：为 0 直接返回，小于 `minTombstonesPerCycle()` 也跳过并记 `tombstone_cleanup_skipped` 日志。注释解释原因：清理要遍历图里每一个可能的 node ID、还要锁住部分图，墓碑太少时不值得付这轮成本。反过来墓碑太多也有问题——注释明确说「拷贝列表这类简单操作都要大量内存分配，且周期太长会拖慢反馈」，因此用 `maxTombstonesPerCycle()` 硬上限截断，哪怕这会导致本轮建的连接下轮还得再动。这是一组为「清理性价比」设的软硬阈值：`min` 让空转不跑，`max` 让单轮可控。

### 入口点状态与墓碑的两种读法

删除路径里有两个看起来像、用途却不同的删除集快照：`tombstonesAsDenyList()` 用于 `Delete` 同步处置入口点时，直接把 `h.tombstones` 全量拷成 denyList；`copyTombstonesToAllowList()` 用于后台清理，带 min/max 截断与中断检查。前者要「立刻排除所有已删节点」所以全量，后者要「本轮的量可控」所以截断。两者都通过 `tombstoneLock` 读 map，保证快照一致性——清理过程中新来的墓碑不进本轮 deleteList，留给下一轮。

### 清理的五步顺序

`cleanUpTombstonedNodes` 的主线是五步，每步都检查 `breakCleanUpTombstonedNodes`：① `copyTombstonesToAllowList` 把当前墓碑拷成 `deleteList`（`helpers.AllowList`）；② `reassignNeighborsOf` 并发扫描所有节点，把指向 deleteList 的邻居重连；③ `reassignNeighbor(h.getEntrypoint(), ...)` 单独处理入口点的连接；④ `replaceDeletedEntrypoint` 换掉仍在 deleteList 里的入口点；⑤ `removeTombstonesAndNodes` 物理清除墓碑、置空节点、删向量、写 `DeleteNode` / `RemoveTombstone` 日志。最后 `resetIfEmpty` 处理「删空了」的情况。顺序是「先改边，再换入口，最后清节点」——保证任何时刻图里都还有可用的连通结构。

### 并发扫描与去重

`reassignNeighborsOf` 用 `tombstoneDeletionConcurrency()` 起多个 worker（默认 `GOMAXPROCS/2`，可用 `TOMBSTONE_DELETION_CONCURRENCY` 覆盖），用 `workCounter.Add(1)-1` 原子领取 `[0, size)` 的 node ID，省掉 channel。`processedIDs *sync.Map` 跨 worker 去重——递归处理可能让同一节点被多条路径碰到。`shardedNodeLocks.RLock(id)` 保护节点数组访问，入口点被 `resetLock.RLock` 护住，避免清理过程中被重置。每 1000 个节点更新一次进度指标，每百万打个 debug 日志。单 worker 出错只记日志不中断整体；`breakCleanUpTombstonedNodes` 触发时置 `cancelled` 并返回，外层据此判断清理未完成、下次周期重试。

### 邻居重连的判定与递归

`reassignNeighbor` 先查 `neighborNode == nil || deleteList.Contains(neighbor)`（已删或已在删除集就跳过），再用 `connectionsPointTo(&neighborNode.connections, deleteList)` 检查这个邻居是否真的有边指向删除集——没有就跳过，避免无谓修复。有的话取它的向量（压缩走 `NewDistancerFromID`，否则从 cache 取），标 `markAsMaintenance` 后调 `reconnectNeighboursOf`。

`reconnectNeighboursOf` 构造 `tombstoneCleanupNodes=true` 的 `neighborFinderConnector` 并执行 `Do`。`doAtLevel` 在墓碑清理分支不走全局入口搜索，而是把节点自己的现存邻居拷成 `connections`、`extraIDs` 保留，把其中在 deleteList 的放进 `pendingBuf`，用 `processRecursively(id, results, visited, level, top)` 从这些被删邻居继续向外递归，找仍在图里的活节点补位。`visited.CheckAndVisit` 防重复，`denyList` 排除整批被删点，`processedIDs` 跨 worker 去重。最后同样经过 `selectNeighborsHeuristic` → `writeLayer`，复用插入时的多样性剪枝与写层代码。

<figure class="wiki-viz" data-viz="weaviate-delete-tombstone-flow" data-kind="flow-chart" data-title="逻辑删除与后台物理清理的分叉判定流程"></figure>

### 补边保证子图连通

关键在 `doAtLevel` 的两段处理：`extraIDs` 是节点原本就有的、不在删除集里的邻居，它们直接被保留（`total++`、`top--`）；`pendingBuf` 里的被删邻居通过 `processRecursively` 递归找到「被删点的邻居中还活着的那些」，这些活节点成为补位候选。于是原本「A — X(删) — B」的两跳路径，被替换成「A — B」的直接连接（若 A、B 原本不相连），或经启发式挑选的别的活邻居。整个邻居子图在删点前后都保持连通，查询从任一活节点进入仍能走到其他活节点——这就是「不漏检」的图论基础。

### 入口点替换的锁内二次检查

`replaceDeletedEntrypoint` 遍历 deleteList，若当前入口在其中就 `deleteEntrypoint`。`deleteEntrypoint` 先 `isOnlyNode(id, denyList)` 判断是否是唯一节点（是则无需换），再调 `repairGlobalEntrypoint(id, denyList)`；后者在 `h.Lock` 内二次确认入口仍是待换的那个，并用 denyList 排除同样带墓碑的候选，换好后写日志。注释解释：「删除路径不排除并发插入，插入的高层晋升不能被这里的无条件写入覆盖」——这与 f26 插入页里入口晋升的纪律是同一套：入口点是全局共享状态，任何修改都要在锁内验证前提并持久化。

### 物理清除才真正释放

`removeTombstonesAndNodes` 对每个 ID：若入口仍是它且换不了（`isOnlyNode` 为假但上一轮没换成），跳过、留墓碑等下轮——注释强调不能留下「无墓碑的悬空入口」，否则后续周期不会再来看它。否则删墓碑、`h.nodes[id] = nil`、从 cache/compressor 删向量、`commitLog.DeleteNode(id)` 与 `RemoveTombstone(id)`。至此节点与向量才真正消失。

## 数据结构长什么样

### 墓碑与删除集

`h.tombstones` 是 `map[uint64]struct{}`，由 `tombstoneLock` 保护，记录「已删但仍占图位置」的 ID。`copyTombstonesToAllowList` 把它拷成 `helpers.AllowList`（`deleteList`），后者支持 `Contains` 与 `Iterator`，供 `reassignNeighbor`、`selectNeighborsHeuristic`、`removeTombstonesAndNodes` 共用。`denyList` 是 deleteList 的包装，在入口点修复时逐轮加入被排除的候选，避免死循环。

### 清理运行态字段

`hnsw` 有一组删除专用字段：`tombstones map[uint64]struct{}`（墓碑集合，源码注释明确「清理是移除所有指向墓碑的出边并删除墓碑本身，应周期执行」）、`tombstoneCleanupRunning`（atomic bool，防并发清理）、`tombstoneCleanupCallbackCtrl`（周期回调控制器）、`tombstoneCleanupMemoryNeeded`（100MB 门槛）、`tombstoneMemCheckInterval`（内存检查周期）、`resetCtx / resetLock`（重置信号）、`deleteVsInsertLock` / `deleteLock`（删除与插入、删除之间的互斥）。它们一起决定清理何时能跑、跑到哪一步要退。

### 清理任务里的向量与距离

`reassignNeighbor` 取邻居向量后，`reconnectNeighboursOf` 把它包装成 `neighborFinderConnector`：压缩索引用 `NewDistancerFromID(neighbor)`（从压缩器按 ID 取距离器），未压缩直接传 `neighborVec`。`processNode` / `processRecursively` 用这个距离器或 `distToNode` 算待补位候选到「被重连节点」的距离，`results` 最大堆保留最近的 `efConstruction` 个，`selectNeighborsHeuristic` 再按多样性挑出最终邻居。这与插入路径完全同构，只是「查询向量」换成了「正在修复的邻居向量」。

### 提交日志里的删除事件

`commit_logger.go` 提供 `AddTombstone`、`RemoveTombstone`、`DeleteNode` 三类删除事件，加上链接变更的 `ReplaceLinksAtLevel` / `AddLinkAtLevel` / `ClearLinksAtLevel`。一次完整的删除会写：`AddTombstone(id)`（即时）、每轮重连写若干 `ReplaceLinksAtLevel` / `AddLinkAtLevel`（异步）、最后 `DeleteNode(id)` 与 `RemoveTombstone(id)`。崩溃恢复时按序重放，能把「标记 → 改边 → 清除」的中间状态重建出来。

### 删除路径上的锁家族

`hnsw` 为删除维护了一组专用锁，各自守住不同不变量：`deleteVsInsertLock`（写锁互斥、读锁共享）让删除与插入不能同时进行——否则删除正在摘边、插入正在补边，两边会互相覆盖；`deleteLock` 串行化多个删除请求，避免两个 `Delete` 同时改墓碑表与入口点；`tombstoneLock` 保护 `h.tombstones` map 的读写与快照；`resetLock` 在重置、入口点替换、清理快照之间协调，源码注释明确「重置信号用单独的锁，避免和常规删除锁搅在一起」；`shardedNodeLocks` 按 ID 分片保护节点数组访问。理解删除的并发安全，关键是看清每条路径按什么顺序拿哪几把锁——`Delete` 是「compress → deleteVsInsert → delete」，清理是「compress → reset → tombstone」，插入是「compress → deleteVsInsert → 节点锁」，冲突点正好被这几把锁错开。

### 中断信号的三条来源

`breakCleanUpTombstonedNodes` 回调把三种中断合并成一个判定：`resetCtx.Err() != nil`（索引被重置或关闭）、`memCtx.Err() != nil`（内存压力）、`shouldAbort()`（周期任务外部中止）。清理的五步——快照、扫描、重连、换入口、清除——每一步开头都检查它，返回 `false` 时外层立即收尾。这个设计让清理可以停在任何粒度，不需要事务：墓碑保留意味着「未完成的工作」被持久化，下次周期自然续上。`recover` 把 panic 转成错误返回也是同一思路——任何异常都不能让周期误报成功而丢掉重试机会。

<figure class="wiki-viz" data-viz="weaviate-delete-subgraph-relate" data-kind="graph-relate" data-title="删除前后邻居子图仍连通的关系图"></figure>

## 怎么实现的

### 第一步：同步删除的锁与墓碑

`Delete` 依次拿 `compressActionLock.RLock`（防压缩切换）、`deleteVsInsertLock.Lock`（与插入互斥）、`deleteLock.Lock`（删除之间互斥），调 `addTombstone`。墓碑先写日志再改内存 map？源码是先写 map 再写 `AddTombstone` 日志（`h.tombstones[id] = struct{}{}` 在前，`commitLog.AddTombstone(id)` 在后）——这与入口晋升「先日志后内存」相反，因为墓碑的语义是「查询立即不可见」，内存先生效更重要；日志用于恢复重建墓碑状态。重复删除同一 ID 不会重复计数。

### 第二步：入口点的即时处置

`Delete` 在墓碑后检查入口点。若 `resetIfOnlyNode(id, denyList)` 判定唯一节点，调 `resetUnlocked` 把图重置为空——注释解释崩溃恢复里可能出现 `DeleteNode` 日志存活而 `RemoveTombstone` 日志丢失的撕裂状态，入口点槽位已经是 nil，重置要能处理这种状态。否则 `deleteEntrypoint` 换入口：先 `isOnlyNode` 再 `repairGlobalEntrypoint`，后者在写锁内换并写日志。`errNoUsableEntrypoint` 被映射成 no-op（所有候选都带墓碑），留待下轮清理。

### 第三步：清理周期的门卫

`cleanUpTombstonedNodes` 开头 CAS `tombstoneCleanupRunning`，失败直接返回「已在运行」。加 `compressActionLock.RLock`，设 panic 转错误的 defer，取 `resetCtx` 构造中断回调。若有 `allocChecker`，同步检查 100MB 预算，通过后启后台 ticker 周期检查；内存压力触发 `memCancel`，`breakCleanUpTombstonedNodes` 因 `memCtx.Err()` 为真而让各步退出。这套门卫让清理在资源紧张或关闭时能停在任何一步，下次从墓碑继续。

### 第四步：墓碑快照

`copyTombstonesToAllowList` 在 `tombstoneLock` 下把 `h.tombstones` 拷成 `deleteList`，同时限制每轮数量（`maxTombstonesPerCycle` / `minTombstonesPerCycle`，可由环境变量覆盖）。取快照而非直接遍历 map，是为了让本轮清理有一份稳定的删除集——清理期间新来的墓碑留给下一轮，不会让本轮的目标不断移动。快照大小写入 `h.metrics.SetTombstoneDeleteListSize`。

### 第五步：并发扫描活节点

`reassignNeighborsOf` 起 N 个 worker 原子领取 node ID。对每个 ID：先查 `processedIDs` 去重、`shardedNodeLocks.RLock` 确认节点非 nil，再在 `resetLock.RLock` 内跳过入口点（入口点单独由第 7 步处理），调 `reassignNeighbor(ctx, id, deleteList, ...)`。出错只记日志继续；被中断则 `cancelled.Store(true)` 全组退出。并发度默认 `GOMAXPROCS/2`，避免清理占满 CPU 影响在线查询。

### 第六步：单个邻居的重连

`reassignNeighbor` 取 `neighborNode` 与其 `level`，`connectionsPointTo` 检查是否指向删除集——不指向就跳过。`neighborNode.markAsMaintenance()` 让查询跳过修复中的节点，取向量后 `reconnectNeighboursOf(...)`。构造 connector 时传 `dummyEntrypoint=0`，因为墓碑清理分支的 `doAtLevel` 不用全局入口，而是从节点自己的邻居出发递归。修复完 `unmarkAsMaintenance()`。

### 第七步：递归补边与启发式筛选

`doAtLevel` 在墓碑分支把节点自身邻居拷出：`extraIDs` 收集不在删除集的活邻居，`pendingBuf` 收集指向删除集的 ID，对后者 `processRecursively` 向外展开。`processRecursively` 检查 `processedIDs`、`visited.CheckAndVisit`、节点层号，读该层连接，对每个邻居算距离：若 `results.Len() >= top && dist < results.Top().Dist` 就替换队尾，否则未满时直接插入；在 deleteList 里的邻居先放 `pending` 再递归。最终 `selectNeighborsHeuristic(results, maxConnections-total, deleteList)` 按多样性剪枝，`writeLayer` 写回并记日志。递归与启发式与插入页完全一致，证明两套路径共享同一个连边内核。

### 第八步：入口点替换

`replaceDeletedEntrypoint` 遍历 deleteList 找仍在删除集里的入口点，调 `deleteEntrypoint`。后者用 `repairGlobalEntrypoint(id, denyList)` 在 `h.Lock` 内二次确认，从最高层往下找一个未删、可用的节点，换好后写日志。若 `isOnlyNode` 为真（剩下的候选全被删），不动入口——这时图只剩这一个节点，物理清除阶段会跳过它并留墓碑，等下次有活节点时再清。

### 第九步：物理清除与收尾

`removeTombstonesAndNodes` 逐 ID 清墓碑、置 `h.nodes[id]=nil`、从 cache/compressor 删向量、写 `DeleteNode` 与 `RemoveTombstone` 日志。任何一步遇到 `breakCleanUpTombstonedNodes` 就返回 false，外层停止本轮。清完调 `resetIfEmpty`：若图空了就 `resetUnlocked`，但源码专门检查 `hasLiveNodesUnlocked()`——「绝不因为悬空入口点清掉活节点」，下一轮查询或插入会反应式修复它。最后记 `tombstone_cleanup_complete` 日志与指标。

### 第十步：从删除到恢复一致的完整链条

把十步连起来：`Delete` 打墓碑（即时不可见）→ 入口点即时处置 → 后台周期拿墓碑快照 → 并发扫描指向删除集的邻居 → 递归展开被删点的邻居、启发式挑活节点补边 → 换掉被删入口 → 物理清除节点与墓碑 → 空图重置。任何一步被中断都能从残留墓碑继续，因为墓碑直到最后才移除。这条链条是「删除即时生效、图修复最终一致」的落地方式。

### 第十一步：与插入的对称关系

`reconnectNeighboursOf` 用的就是插入时的 `neighborFinderConnector`，只是 `tombstoneCleanupNodes=true`、`denyList=deleteList`、起点是新点自己的邻居而非全局入口。插入是「给新点找邻居并连双向边」，删除修复是「给被掏空的活节点找新邻居并连双向边」。两者共享 `selectNeighborsHeuristic`、`writeLayer`、`connectNeighborAtLevel`（修复时 `!tombstoneCleanupNodes` 为假，跳过反向边——因为对端也是活节点、会由自己的重连补边）。这种对称性是 Weaviate 图维护的关键设计：一套连边内核服务两种场景，减少不一致风险。

### 第十二步：可观测性与可调参数

`TOMBSTONE_DELETION_MAX_PER_CYCLE` / `MIN_PER_CYCLE` 控制每轮墓碑数量，`TOMBSTONE_DELETION_CONCURRENCY` 控制并发度；`tombstoneCleanupMemoryNeeded` 是硬编码的 100MB 内存门槛。日志里 `tombstone_cleanup_begin` / `complete` 带 `tombstones_in_cycle`、`tombstones_total`、`duration`，进度指标 `TombstoneCycleProgress` 按节点比例更新。这些旋钮让运维能在「清理快」与「不影响在线查询」之间调平衡——墓碑堆积太多会拖慢查询（要跳过更多节点），但清理太猛又会抢 CPU 和内存。

## 一次操作里数据怎么变

拿一个小图：A—X—B，X 是要删的节点，A 与 B 不直接相连。观察墓碑、邻接表与日志的变化。

| 步 | `h.tombstones` | A 的邻居 | B 的邻居 | 日志事件 |
|---|---|---|---|---|
| 0 | 空 | {X} | {X} | — |
| 1（同步 Delete） | {X} | {X} | {X} | `AddTombstone(X)` |
| 2（查询侧） | {X} | {X} | {X} | X 已不可见，但 A/B 仍指向 X |
| 3（后台快照） | {X} | {X} | {X} | deleteList={X} |
| 4（重连 A） | {X} | {B}（X 被递归找到并替换） | {X} | `ReplaceLinksAtLevel(A,...)` |
| 5（重连 B） | {X} | {B} | {A} | `ReplaceLinksAtLevel(B,...)` |
| 6（物理清除） | 空 | {B} | {A} | `DeleteNode(X)` / `RemoveTombstone(X)` |

关键观察：第 1 步后 X 立即不可见，但邻接表还没改；第 4、5 步把「A—X—B」重连成「A—B」，子图仍连通；第 6 步才真正释放 X。墓碑从第 1 步活到第 6 步，是「可中断后重试」的锚点——任何时刻崩了，重启后看到墓碑就知道还要继续修。

### 一轮清理的状态推进（多个墓碑）

当一轮 deleteList 里有 X、Y 两个被删点，扫描 worker 按 node ID 顺序领取节点。假设节点 A 同时指向 X 与 Y：

| 子步 | 动作 | A 的邻居变化 |
|---|---|---|
| 领取 A | `connectionsPointTo` 发现指向 X、Y | {X, Y} 待处理 |
| `doAtLevel(0)` | X、Y 进 pendingBuf，递归展开它们的邻居 | 候选堆收进 C、D、E |
| `selectNeighborsHeuristic` | 按距离 + 多样性剪到 `maxConnections-total` | 选 C、D |
| `writeLayer(0)` | 替换 A 的层 0 连接并记日志 | {C, D} |

`processedIDs` 记下 A 已处理，后续 worker 若递归碰到 A 就跳过；但若 C、D 自己也指向 X/Y，它们会在被领取时各自重连。每轮 `maxTombstonesPerCycle()` 限制 deleteList 大小，所以一轮跑完可能只修了部分墓碑——剩下的墓碑还在，下轮继续。

### 清理中断后的恢复状态

假设第 5 步「换入口」时 `breakCleanUpTombstonedNodes` 因内存压力返回真：外层 `cleanUpTombstonedNodes` 返回 `executed=true, err=nil`，但第 6 步物理清除没跑。此时状态是：部分邻居已重连（日志里有对应的 `ReplaceLinksAtLevel`）、墓碑仍在、节点仍在。下一轮周期重新从墓碑快照开始，已重连的邻居 `connectionsPointTo` 返回假直接跳过，只处理剩下的工作——这就是「幂等重试」的具体表现，也是为什么源码说「中断时墓碑保留是刻意的」。

### 子图连通性的前后对比

| 关系 | 删除前 | 删除后（未修复） | 修复后 |
|---|---|---|---|
| A 可达 B | 是（经 X） | 否（X 带墓碑被跳过） | 是（直接边） |
| A 的出边 | {X} | {X}（悬空） | {B} |
| 图中活节点连通分量 | 1 | 2（A、B 分离） | 1 |

未修复时图被切成两个连通分量，查询从 A 出发永远到不了 B——这就是「洞导致漏检」的具体形态。重连必须覆盖原邻居两两组合（或经启发式选出的等价活邻居），才能让分量重新合一。

### 入口点被删的特殊路径

若上例里 X 恰是入口点：第 1 步 `Delete` 就发现 `getEntrypoint()==X`，`deleteEntrypoint` 在锁内 `repairGlobalEntrypoint` 把入口换成 A 并写日志，不必等后台。若 X 是唯一节点，`resetIfOnlyNode` 直接把图重置为空。这两条分支保证「入口点永远指向活节点」，否则后续插入会挂到墓碑上变成孤立点。

## 关键取舍

### 取舍一：即时墓碑 vs 同步修图

同步修图能让删除返回时图就一致，但要扫全图邻边、延迟不可控。Weaviate 选择即时墓碑 + 后台修复，把删除请求压到「记一笔」，代价是删除后有一段图带洞的窗口——查询会跳过墓碑节点、召回暂时受影响。对最终一致性场景可接受，且墓碑直到最后才移除，保证修复可重试。

### 取舍二：全量扫描 vs 递归补边

每轮清理扫所有节点 ID（`[0, size)`），看似浪费，但配合 `connectionsPointTo` 快速跳过不指向删除集的节点，实际重连的只是被删点的直接邻居及其递归邻域。全量扫描的好处是简单、可断点续跑、不依赖额外的反向索引；代价是大规模图上每轮扫描本身有成本——并发 worker 与进度指标缓解了这一点。

### 取舍三：复用插入内核 vs 专用修复逻辑

修复直接复用 `neighborFinderConnector` 的递归、启发式与写层代码，只切换候选来源与 denyList。好处是两套路径的连边语义永远一致；代价是修复分支塞进同一个结构里，`doAtLevel` 有两套逻辑、理解成本高。源码用 `tombstoneCleanupNodes` 布尔开关分隔，注释也说明反向边在修复时由对端自己补——这是可读性换一致性的选择。

### 取舍四：清理强度与在线干扰

墓碑堆积会拖慢查询，但清理太猛会抢 CPU、内存，还会与插入争 `deleteVsInsertLock`。`TOMBSTONE_DELETION_*` 环境变量与 100MB 内存门槛让运维按负载调平衡。这是后台维护任务的典型两难：不及时清理会累积债务，清理太激进会伤在线流量。

## 边界与常见误解

**误解一：以为 `Delete` 会立刻从图里摘掉节点。** 不会。它只在 `h.tombstones` 与日志里打墓碑，节点还在 `h.nodes`、邻接表也没改；查询靠 `hasTombstone` 跳过它。真正的摘除在后台 `cleanUpTombstonedNodes`。

**误解二：以为墓碑节点还能被搜到。** 不能。查询的入口选择、结果插入、连接建立都检查墓碑状态，`connectNeighborAtLevel` 也跳过墓碑节点——给它补边只会增加后续清理负担，甚至踩到已置 nil 的指针。

**误解三：以为删点只要摘掉指向它的边就够了。** 不够。摘边会让原邻居之间断开连通分量，查询漏检。`reassignNeighbor` 用递归 `processRecursively` 找被删邻居的活邻居补位，配合 `selectNeighborsHeuristic` 保留分散方向，恢复子图连通。

**误解四：以为入口点可以等后台再修。** 不行。`Delete` 同步检查入口点，被删时立即 `deleteEntrypoint` 或 `resetIfOnlyNode`——否则后续插入会挂到墓碑入口上、变成孤立节点。后台的 `replaceDeletedEntrypoint` 只是兜底那些在清理时才发现带墓碑的入口。

**误解五：以为清理一旦中断就要从头再来。** 不是。墓碑直到 `removeTombstonesAndNodes` 才移除，中断时残留墓碑成为下轮输入；`processedIDs` 只在本轮有效，下轮重新扫描但幂等——已经修好的邻居 `connectionsPointTo` 返回假，直接跳过。

**误解六：以为删除修复和插入建图是两套算法。** 不是。两者共用 `neighborFinderConnector`、`selectNeighborsHeuristic` 与 `writeLayer`，区别只在候选来源（全局入口搜索 vs 邻居递归）与 `denyList`（新点自己 vs 整批删除集）。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/vector/hnsw/delete.go` | `Delete` / `addTombstone` | 同步打墓碑、入口点即时处置 |
| `adapters/repos/db/vector/hnsw/delete.go` | `cleanUpTombstonedNodes` | 后台清理的主流程与门卫 |
| `adapters/repos/db/vector/hnsw/delete.go` | `copyTombstonesToAllowList` | 墓碑快照成删除集 |
| `adapters/repos/db/vector/hnsw/delete.go` | `reassignNeighborsOf` / `reassignNeighbor` | 并发扫描与单邻居重连 |
| `adapters/repos/db/vector/hnsw/delete.go` | `connectionsPointTo` | 快速判断邻居是否指向删除集 |
| `adapters/repos/db/vector/hnsw/delete.go` | `replaceDeletedEntrypoint` / `deleteEntrypoint` | 入口点替换与锁内二次检查 |
| `adapters/repos/db/vector/hnsw/delete.go` | `removeTombstonesAndNodes` | 物理清除节点与墓碑 |
| `adapters/repos/db/vector/hnsw/neighbor_connections.go` | `doAtLevel` / `processRecursively` | 墓碑分支的递归补边 |
| `adapters/repos/db/vector/hnsw/heuristic.go` | `selectNeighborsHeuristic` | 补位候选的多样性剪枝（与插入共用） |
| `adapters/repos/db/vector/hnsw/commit_logger.go` | `AddTombstone` / `RemoveTombstone` / `DeleteNode` | 删除的持久化事件 |

## 参考

- [Weaviate 源码仓库](https://github.com/weaviate/weaviate)：`adapters/repos/db/vector/hnsw/delete.go` 中墓碑与图修复的出处。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：删除、墓碑与邻居重连的原始讨论。
- [Weaviate 文档：向量索引与删除](https://docs.weaviate.io/weaviate/manage-data/delete)：删除语义与最终一致性说明。
- [HNSW 图维护实践](https://www.pinecone.io/learn/series/faiss/hnsw/)：删除后连通性与重连策略的直观示例。

## 与主核 / AI 的关系

主核 `engine/db/` 的向量索引也面对删除后的图维护，对照这一页有五条工程启示：

1. **删除拆成「即时标记 + 异步修复」两拍。** 把用户可见的删除压到「记一笔」，重活留给后台。agent 的长期记忆若用图结构，删除时先让记忆不可见、后台再修关联，比同步重建更适合在线场景。

2. **墓碑是可恢复性的锚点。** 直到最后一步才移除墓碑，中断后能从头继续且幂等。agent 的长任务要做「最终清理」时，保留标记直到确认收尾，比提前删标记更安全。

3. **删点要恢复连通性，不是只摘边。** 重连把断开的连通分量重新合一，避免查询漏检。agent 删除记忆节点时，也要检查它的邻居是否因此失联，把断裂的关联补上。

4. **共享内核优于双份实现。** 插入与修复共用连边逻辑，只换候选来源。agent 若做多种图更新（新增、删除、合并），把「连边/剪枝/写回」做成单一内核，能显著减少不一致。

5. **后台维护要有资源闸门与可观测性。** 并发度、每轮上限、内存门槛、进度指标让清理不伤在线流量。agent 的后台整理任务也该有类似的限流与度量，而不是无节制地跑。
