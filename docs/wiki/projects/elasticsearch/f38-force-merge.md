---
project: elasticsearch
feature: force-merge
title: Force Merge：请求校验、广播执行与段数目标收敛
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/indices/forcemerge/ForceMergeRequest.java
    symbols: [ForceMergeRequest, Defaults, MAX_NUM_SEGMENTS, onlyExpungeDeletes, forceMergeUUID, validate]
  - path: server/src/main/java/org/elasticsearch/action/admin/indices/forcemerge/TransportForceMergeAction.java
    symbols: [TransportForceMergeAction, shardOperation, shards, checkGlobalBlock, checkRequestBlock, FORCE_MERGE]
  - path: server/src/main/java/org/elasticsearch/index/shard/IndexShard.java
    symbols: [forceMerge, ensureMutable, IndexShardState]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [forceMerge, optimizeLock, forceMergeUUID, FORCE_MERGE_UUID_KEY, ShuffleForcedMergePolicy]
  - path: server/src/main/java/org/elasticsearch/index/engine/ShuffleForcedMergePolicy.java
    symbols: [ShuffleForcedMergePolicy, findForcedMerges, interleaveList, isInterleavedSegment, SHUFFLE_MERGE_KEY]
  - path: server/src/main/java/org/elasticsearch/index/engine/ReadOnlyEngine.java
    symbols: [forceMerge, UnsupportedOperationException]
---

# Force Merge：请求校验、广播执行与段数目标收敛

## 先讲个场景

一个日志索引写完不再追加，接下来只被查询。写入期积累了上百个小段，每个段都有自己的词典、倒排表与 doc values 文件，查询时要打开所有段、合并各自的 Top-k，段越多开销越大。这时运维会调用 `_forcemerge?max_num_segments=1`，要求把这个索引的段强制合并到一个。与普通后台合并不同，这是一次由用户显式发起、会阻塞等待合并完成、且专门面向只读索引的优化动作。它从 REST 层进入，经过集群级广播到每个相关分片，每个分片在自己独立的线程池上把合并交给引擎执行，完成后还能从提交数据里读到这次操作的身份。理解这一页的关键是看清三件事：请求参数在哪些地方被校验、广播框架如何把一次请求散到所有分片、以及引擎拿到段数目标后到底做了什么——后台策略选段、阻塞写新段、可选 flush 与 UUID 落盘，一环扣一环。

<figure class="wiki-viz" data-viz="es-forcemerge-trigger-flow" data-kind="flow-chart" data-title="强制合并的触发与执行"></figure>

## 一句话职责

Force Merge 的职责是：把运维指定的段数目标从请求校验一路传递到每个分片的引擎，在独立线程池上阻塞执行到目标段数，并可选地在完成后 flush 与 refresh，让只读索引以最少段数服务查询。

## 机制是什么

### 一个广播型管理操作

`ForceMergeRequest` 继承 `BroadcastRequest`，`TransportForceMergeAction` 继承 `TransportBroadcastByNodeAction`。广播意味着请求面向"一个或多个索引"，空数组或 null 表示所有索引——类注释明确写了这一点。每个索引的每个分片都会收到一次 `shardOperation`，各自做一次 force merge；协调节点最后把成功/失败聚合成一个 `BroadcastResponse`。它不是集群级单一操作，而是"一次请求、N 个分片各自执行"。

### 三段参数与一个身份

`ForceMergeRequest` 带三个业务参数：`maxNumSegments`（目标段数，默认 `Defaults.MAX_NUM_SEGMENTS = -1`）、`onlyExpungeDeletes`（是否只清理删除，默认 false）、`flush`（合并后是否 flush，默认 true）。另有一个构造期生成的 `forceMergeUUID = UUIDs.randomBase64UUID()`，随请求序列化传输，供引擎写入提交数据、供 `_cat/segments` 等接口识别这次合并的产物。第四段 `shouldStoreResult` 是任务框架的通用字段，不属于合并语义。

### 目标段数的三种语义

`maxNumSegments` 的取值决定引擎走哪条路：等于 `-1`（默认）时只调 `indexWriter.maybeMerge()`，即"检查是否需要合并，需要就执行"，不设段数目标；大于 0 时调 `indexWriter.forceMerge(maxNumSegments, true)`，真正合并到指定段数以内；配合 `onlyExpungeDeletes=true` 时调 `forceMergeDeletes(true)`，只清理被删除文档。三条路径互斥，且 `onlyExpungeDeletes` 与 `maxNumSegments >= 0` 不能同时给——否则抛 `IllegalArgumentException`。

### 校验发生在两个地方

`ForceMergeRequest.validate()` 在请求层检查互斥：`onlyExpungeDeletes && maxNumSegments != Defaults.MAX_NUM_SEGMENTS` 时用 `addValidationError` 挂一条错误，理由是"cannot set only_expunge_deletes and max_num_segments at the same time"。引擎层 `InternalEngine.forceMerge` 还有一道断言式检查：若 `onlyExpungeDeletes && maxNumSegments >= 0` 同样抛异常。两层校验分别守住"网络入口"与"直接调用引擎"两个路径——后者可能来自测试或其他内部调用，不经过请求层。

### 全局块与索引块

`TransportForceMergeAction.checkGlobalBlock` 检查 `ClusterBlockLevel.METADATA_WRITE`，`checkRequestBlock` 对目标索引检查同一级别。force merge 被当作元数据写操作来阻塞：集群只读或索引只读（如 `index.blocks.read_only`）时请求会在广播前被拒。这与"面向只读索引的优化"看似矛盾——只读索引通常设置了 `read_only` 块，需要先解除或改用 `read_only_allow_delete` 才能 force merge，这是运维时常见的踩坑点。

### 分片选择是"所有分片"

`shards(ClusterState, request, concreteIndices)` 返回 `clusterState.routingTable(projectId).allShards(concreteIndices)`——注意是 allShards，包括主分片与所有副本，而不是只选主分片。每个分片各自执行 force merge，所以一个请求会在整个集群上产生大量并发合并。这也是为什么该操作昂贵、只应在低峰期对只读索引执行。

### 执行落在专用线程池

`shardOperation` 先 `indexServiceSafe(...).getShard(...)` 取分片，再 `indexShard.ensureMutable(l.map(...), false, DIRECT_EXECUTOR_SERVICE)` 确认分片状态可变，最后 `threadPool.executor(ThreadPool.Names.FORCE_MERGE).execute(...)` 在 `FORCE_MERGE` 线程池上调用 `indexShard.forceMerge(request)`。注释写明构造传输动作时用的是 `MANAGEMENT` 线程池"just for coordination work"——协调工作与真正的合并执行分属两个线程池，避免合并占用管理线程。

<figure class="wiki-viz" data-viz="es-forcemerge-tree-ops" data-kind="tree-ops" data-title="多段合并到目标段数的过程"></figure>

## 数据结构长什么样

### ForceMergeRequest 的字段布局

`ForceMergeRequest` 的字段是四个标量：`int maxNumSegments`、`boolean onlyExpungeDeletes`、`boolean flush`、`boolean shouldStoreResult`，加一个 `final String forceMergeUUID`。`Defaults` 内部类给出四个默认值：`MAX_NUM_SEGMENTS = -1`、`ONLY_EXPUNGE_DELETES = false`、`FLUSH = true`。`writeTo` 按序写出 maxNumSegments、onlyExpungeDeletes、flush、forceMergeUUID 四个字段，`ForceMergeRequest(StreamInput)` 构造器按同样顺序读回——顺序必须严格对称，否则跨节点传参会错位。`getDescription()` 把四个业务参数拼成一句可读描述，用于任务列表展示。

### 引擎侧的 UUID 状态

`InternalEngine` 持有 `private volatile String forceMergeUUID`。构造引擎时从提交数据的 `FORCE_MERGE_UUID_KEY` 读回：`forceMergeUUID = commitData.get(FORCE_MERGE_UUID_KEY)`——这意味着一次 force merge 的身份会跨重启保留在提交点里。执行 force merge 时把请求的 UUID 写入这个字段；后续 `getCommitData()` 里若该字段非 null，就 `commitData.put(FORCE_MERGE_UUID_KEY, currentForceMergeUUID)` 写进新的提交数据。这样查询端能识别"这个段是某次 force merge 产出的"。

### 请求到引擎的调用链字段

`IndexShard.forceMerge(ForceMergeRequest)` 只做两件事：读一次 volatile `state`，若不是 `STARTED` 就抛 `IllegalIndexShardStateException("operation only allowed when shard is active")`；否则 `getEngine().forceMerge(forceMerge.flush(), forceMerge.maxNumSegments(), forceMerge.onlyExpungeDeletes(), forceMerge.forceMergeUUID())`——四个参数逐一展开传给引擎。这就是请求对象与引擎方法之间的适配层，不携带额外逻辑。

### ShuffleForcedMergePolicy 的诊断键

`ShuffleForcedMergePolicy` 是包住真实策略的 `FilterMergePolicy`，持有一个常量 `SHUFFLE_MERGE_KEY = "es.shuffle_merge"`。它覆写 `findForcedMerges` 与 `findForcedDeletesMerges`，把底层返回的 `MergeSpecification` 用 `wrap` 重排；重排后的每个 `OneMerge` 在 `setMergeInfo` 里给自己写一条诊断 `info.info.addDiagnostics(Map.of(SHUFFLE_MERGE_KEY, ""))`。`isInterleavedSegment(reader)` 通过检查段信息诊断里是否含这个键，判断一个段是否由交错合并产出。诊断键是写入段文件的持久标记，不占请求字段。

### interleaveList 的双端队列

`interleaveList(List<SegmentCommitInfo>)` 先把列表按段名排序（老段在前），再用 `left`/`right` 两个下标从两端往中间收拢：每次取最老与最新两段，按 `sizeInBytes()` 比较，小的先加进结果（注释说"smaller segment first"），直到 `left > right`。结果是"最老与最新交错相邻"的段列表。这是为时间序列索引设计的：这类索引老文档在前、新文档在后，交错合并让新文档也分散到多个段，查询最近文档时不必全扫老段。

### 广播动作的泛型结构

`TransportForceMergeAction` 的泛型参数是 `<ForceMergeRequest, BroadcastResponse, EmptyResult, Void>`：请求类型、响应类型、每分片结果类型、节点上下文类型。每分片结果用 `EmptyResult.INSTANCE`——force merge 不返回每分片的额外数据，只有成功/失败计数。响应工厂把 `totalShards / successfulShards / failedShards / responses / shardFailures` 组装成 `BroadcastResponse`。这个结构说明广播框架承担了并发与聚合，动作本身只提供"在分片上做什么"。

### 默认值与哨兵值的分工

`Defaults` 里 `MAX_NUM_SEGMENTS = -1` 是一个哨兵：它不是"目标段数"，而是"不设目标、只调 maybeMerge"的标记。把"没指定"与"指定为 1"区分开，是这一组参数最重要的设计——若默认值用 1，任何不带参数的 force merge 都会意外把索引压成单段。把"没指定"与"指定为 1"区分开，是这一组参数最重要的设计——若默认值用 1，任何不带参数的 force merge 都会意外把索引压成单段。与之相应，`onlyExpungeDeletes=false` 与 `flush=true` 是常规默认：前者让默认行为是完整合并，后者让合并后的提交与刷新自动完成，运维不必再手动触发。`getDescription()` 把四个参数连成一句，任务列表里一眼能看出这次请求要做什么。

## 怎么实现的

### 第一步：请求进入与校验

`ForceMergeRequest` 在构造期生成 UUID；`validate()` 检查 onlyExpungeDeletes 与 maxNumSegments 的互斥。传输动作在广播前先过 `checkGlobalBlock` 与 `checkRequestBlock`，两者都检查 `METADATA_WRITE` 级别——集群或索引被元数据写块挡住时直接返回 `ClusterBlockException`，不会有任何分片收到请求。这一步把"不该执行的 force merge"挡在最外层。

### 第二步：确定目标分片集

`shards()` 用 `routingTable(projectId).allShards(concreteIndices)` 取所有分片。与搜索路由不同，这里没有 preference、没有只选主分片——force merge 是运维动作，必须作用到每个分片副本，使它们的段结构一致。`TransportBroadcastByNodeAction` 基类按节点分组这些分片，把请求发到分片所在节点。

### 第三步：分片侧状态检查

`shardOperation` 在 `FORCE_MERGE` 线程池外先做 `indexServiceSafe` 与 `ensureMutable(..., false, DIRECT_EXECUTOR_SERVICE)`。`ensureMutable` 确认分片处于可变状态；传入 `false` 表示不允许某些条件等待，直接执行器避免在这里再切线程。状态不对时通过 listener 返回失败，协调节点把它计入 `shardFailures`。

### 第四步：线程池执行

`threadPool.executor(ThreadPool.Names.FORCE_MERGE).execute(ActionRunnable.supply(l, () -> { indexShard.forceMerge(request); return EmptyResult.INSTANCE; }))`。合并实际占用的是 `FORCE_MERGE` 线程池——一个独立于普通 `MERGE` 的池。这样长时间阻塞的 force merge 不会挤占后台合并线程。构造动作时协调工作用的 `MANAGEMENT` 线程池也已在前文说明，两者分离。

### 第五步：分片到引擎的适配

`IndexShard.forceMerge` 读一次 volatile state，非 STARTED 抛 `IllegalIndexShardStateException`；STARTED 则展开四个参数调 `engine.forceMerge(...)`。这里没有别的判断——段数目标的解释完全交给引擎。同一文件里的 `triggerPendingMerges()` 也调引擎 force merge，但传 `flush=false`、`maxNumSegments=Defaults.MAX_NUM_SEGMENTS(-1)`、`onlyExpungeDeletes=false`、`UUID=null`，注释说明它只是想触发 `IndexWriter.maybeMerge()`、不做段数限制也不记录 UUID。同一个引擎入口服务两种意图。

### 第六步：引擎的三路分流

`InternalEngine.forceMerge` 先做互斥校验，然后 `optimizeLock.lock()`——注释明确不拿读锁，因为要等合并完成，而 `IndexWriter.rollback` 会通过 IOException 让等待失败。持锁期间先 `ensureOpen()`、`store.incRef()`（防止合并期间 store 被关闭），再按参数分流：`onlyExpungeDeletes` 走 `indexWriter.forceMergeDeletes(true)`；`maxNumSegments <= 0` 走 `indexWriter.maybeMerge()`；否则走 `indexWriter.forceMerge(maxNumSegments, true)`。两个 `true` 都是"blocks and waits for merges"——force merge 会阻塞等待合并真正完成，这正是它与后台合并最大的区别。

### 第七步：UUID 写入与可选 flush

`forceMergeDeletes` 或 `forceMerge(maxNumSegments)` 成功后把请求的 `forceMergeUUID` 写进引擎字段。若请求 `flush=true`（默认），引擎调 `flush(false, true)`，然后 `refresh("force-merge")`。注释解释为什么立即 refresh：force merge 后旧输入段需要被释放，周期 refresh 迟早会做，但用户关闭了 refresh 或很少查这个分片时就不会及时发生；既然用户已经发起昂贵的 force merge、预期不再有写入，干脆立刻做一次最终 refresh 把这事了结。

### 第八步：失败处理与锁释放

`AlreadyClosedException` 分支先 `ensureOpen(ex)` 再 `failOnTragicEvent(ex)`：若引擎其实还开着，这个异常只是正常的并发关闭，交给 tragic event 处理；其他异常走 `maybeFailEngine("force merge", e)`，把引擎标记为失败后重新抛出。`finally` 里 `store.decRef()` 与 `optimizeLock.unlock()` 无论成败都执行。注释再次强调不持读锁等待是为了不阻塞引擎关闭。

### 第九步：强制合并的策略包装

`InternalEngine.getIndexWriterConfig` 里有一行 `mergePolicy = new ShuffleForcedMergePolicy(mergePolicy)`——所有强制合并都经过这层包装。`findForcedMerges` / `findForcedDeletesMerges` 把底层策略选出的 `MergeSpecification` 交给 `wrap`：对每个 `OneMerge`，用 `interleaveList` 重排段顺序，构造新的 `OneMerge` 并转发 `wrapForMerge`（保留底层包装，如软删除保留策略），在 `setMergeInfo` 里写入 `SHUFFLE_MERGE_KEY` 诊断。普通后台合并走底层的 `findMerges`，不经过这个包装——交错只对强制合并生效。

### 第十步：只读引擎的特殊处理

`ReadOnlyEngine.forceMerge` 是另一条路径。若 `maxNumSegments == Defaults.MAX_NUM_SEGMENTS(-1)`，直接 noop；若目标段数小于当前 `lastCommittedSegmentInfos.size()`，抛 `UnsupportedOperationException`，信息里同时给出目标与当前段数；否则只打一条 debug 日志说"当前段数不大于目标"。只读引擎不真正合并——它的段集合固定，只是对"目标已经满足"的请求放行。这与"force merge 面向只读索引"的场景看似矛盾：真正能执行合并的仍是 `InternalEngine`，只读引擎只能接受无需合并的请求。

### 第十一步：UUID 的持久化与识别

force merge 写的 UUID 会进入提交数据，`InternalEngine` 构造时从 `commitData` 读回。这意味着重启后仍能知道这个分片最近一次 force merge 的身份。配合 `shouldStoreResult`，运维可在任务结果里查到这次操作；配合段的 `SHUFFLE_MERGE_KEY` 诊断，可判断某个段是否来自交错强制合并——两者一个记"哪次操作"、一个记"哪种策略"，都是持久在元数据里的可查询事实。

<figure class="wiki-viz" data-viz="es-forcemerge-segments-curve" data-kind="curve-plot" data-title="段数与查询延迟的关系"></figure>

## 一次操作里数据怎么变

跟踪一次 `POST /logs-2024/_forcemerge?max_num_segments=1` 从请求到段集合收敛的过程。

| 步 | 对象 | 状态变化 |
|---|---|---|
| 0 | `ForceMergeRequest` | 生成 forceMergeUUID，maxNumSegments=1，flush=true |
| 1 | `validate()` | 互斥检查通过 |
| 2 | 传输动作 | 全局块与索引块检查通过后广播 |
| 3 | `shards()` | allShards 取所有分片（主+副本） |
| 4 | 每个分片 | `FORCE_MERGE` 线程池执行 `indexShard.forceMerge` |
| 5 | `InternalEngine` | `optimizeLock` 加锁，`store.incRef()` |
| 6 | `ShuffleForcedMergePolicy` | 强制合并规格被交错重排 |
| 7 | `IndexWriter.forceMerge(1, true)` | 阻塞合并到 ≤1 段 |
| 8 | 引擎字段 | `forceMergeUUID` 更新 |
| 9 | flush + refresh | 提交并立即刷新，释放旧段 |
| 10 | 提交数据 | `FORCE_MERGE_UUID_KEY` 写入，随重启保留 |

### 一次请求产生 N 次合并

广播到 allShards 意味着每个主副分片各做一次 force merge。它们互不协调、各自收敛到目标段数。协调节点只收集成功/失败计数，不参与合并本身。这是"运维动作"而不是"分布式协议"——每个分片独立把局部段集合整理好，集群层面就一致了。

### 阻塞等待是刻意的

`IndexWriter.forceMerge(maxNumSegments, true)` 的第二个 `true` 让调用阻塞到合并完成。普通后台合并是异步的；force merge 是用户显式请求的同步操作，完成后才能返回结果。这也是它必须放在独立 `FORCE_MERGE` 线程池的原因——阻塞线程不会挤占后台合并资源。

### 交错只对强制合并生效

`ShuffleForcedMergePolicy` 只覆写 `findForcedMerges` / `findForcedDeletesMerges`，不碰普通 `findMerges`。所以日常后台合并按策略原样选段，只有 force merge 把最老与最新段交错到一起。这是针对时间序列索引的优化：让"最近文档"分散到多个段，避免查询最近时间范围时全扫老段。

### 只读引擎只能接受无需合并

`ReadOnlyEngine.forceMerge` 在目标段数小于当前段数时抛 `UnsupportedOperationException`——它不能重写固定段集合。因此"对只读索引做 force merge"要先在索引仍可写时执行，或确保目标段数不小于当前段数。这条边界直接来自只读引擎的实现，不是文档里的泛泛建议。

### UUID 两处持久化

force merge 的UUID 写入提交数据的 `FORCE_MERGE_UUID_KEY`，重启后可读；交错策略的诊断键 `SHUFFLE_MERGE_KEY` 写入段文件诊断。两者分别标识"操作"与"策略"，都不是请求级的临时字段。

### refresh 为什么立即做

`InternalEngine.forceMerge` 的注释说得很直白：force merge 后旧输入段需要释放，周期 refresh 会做但可能不及时；用户既然发起昂贵操作就预期不再写入，立即 refresh 把这事做完最省事。`refresh("force-merge")` 用固定来源名标记这次刷新，便于诊断。

## 关键取舍

### 同步阻塞 vs 异步后台

force merge 阻塞等待完成，换取"返回即收敛到目标段数"的确定性；代价是占用一个线程且耗时可能很长。普通后台合并异步、不保证何时完成，但完全不打扰调用方。两种模式服务不同场景。

### 独立线程池 vs 复用合并池

`FORCE_MERGE` 池与后台 `MERGE` 池分离，避免长时间阻塞的 force merge 饿死日常合并。`MANAGEMENT` 池只做协调。三池分工让"协调—执行—后台"互不抢占。

### 交错 vs 原序合并

`ShuffleForcedMergePolicy` 把最老与最新段交错，优化时间序列索引的最近文档查询；代价是段内文档顺序不再按时间聚集，对按老时间范围的扫描略有不利。包装只作用于强制合并，把影响范围限制在运维主动触发的路径。

### 立即 refresh vs 等周期

force merge 后立即 refresh 释放旧段，代价是多一次刷新操作；收益是磁盘空间及时回收、不依赖用户是否继续查询。注释明确"不做 should-we-actually-refresh 判断"——既然操作昂贵，这点额外开销可以接受。

## 边界与常见误解

**误解一：以为 force merge 只作用主分片。** 不是。`shards()` 用 `allShards`，每个主副分片都各自执行。

**误解二：以为 `max_num_segments=-1` 表示合并到 1 段。** 恰恰相反。`-1` 是默认值，只调 `maybeMerge()` 检查是否需要合并，不设段数目标；要合并到 1 段必须显式传 `max_num_segments=1`。

**误解三：以为 `only_expunge_deletes` 能和 `max_num_segments` 一起用。** 不行。两者互斥，`validate()` 与引擎 `forceMerge` 都会抛异常。

**误解四：以为只读索引可以直接 force merge。** 通常不行：只读索引常有 `METADATA_WRITE` 块被 `checkRequestBlock` 拦下；即使绕过块，`ReadOnlyEngine.forceMerge` 在目标段数小于当前段数时抛 `UnsupportedOperationException`。应在索引仍可写时执行。

**误解五：以为 force merge 走后台合并线程池。** 不。它在 `ThreadPool.Names.FORCE_MERGE` 上执行，协调在 `MANAGEMENT`，与后台 `MERGE` 分离。

**误解六：以为交错策略作用于所有合并。** 不。`ShuffleForcedMergePolicy` 只覆写 `findForcedMerges` / `findForcedDeletesMerges`，普通后台合并不受影响。

**误解七：以为 force merge 不进提交数据。** 会进。`forceMergeUUID` 写入 `FORCE_MERGE_UUID_KEY`，重启后从 commitData 读回。

**误解八：以为 `max_num_segments=0` 会合并到 0 段。** 不会。`maxNumSegments <= 0` 走 `maybeMerge()` 分支，与 `-1` 同义——不设目标。

**误解九：以为 force merge 失败后引擎照常服务。** 不一定。其他异常走 `maybeFailEngine("force merge", e)`，可能把引擎标记为失败；`AlreadyClosedException` 则交给 `failOnTragicEvent` 处理。

**误解十：以为广播请求会在某一节点上汇总所有段后统一合并。** 不会。广播只是把请求送到每个分片节点，`shardOperation` 里每个分片独立调用自己的 `indexShard.forceMerge(request)`，合并发生在各分片本地、彼此不协调；协调节点只聚合成功与失败计数，不接触任何段文件。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/action/admin/indices/forcemerge/ForceMergeRequest.java` | `Defaults` / `validate` / `forceMergeUUID` | 参数默认值、互斥校验与操作身份 |
| `server/src/main/java/org/elasticsearch/action/admin/indices/forcemerge/TransportForceMergeAction.java` | `shardOperation` / `shards` / `checkGlobalBlock` | 广播执行与块检查 |
| `server/src/main/java/org/elasticsearch/index/shard/IndexShard.java` | `forceMerge` / `IndexShardState` | 分片状态检查与参数适配 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `forceMerge` / `optimizeLock` / `ShuffleForcedMergePolicy` | 三路分流、加锁执行与 UUID 持久化 |
| `server/src/main/java/org/elasticsearch/index/engine/ShuffleForcedMergePolicy.java` | `interleaveList` / `SHUFFLE_MERGE_KEY` | 强制合并段的交错重排 |
| `server/src/main/java/org/elasticsearch/index/engine/ReadOnlyEngine.java` | `forceMerge` | 只读引擎的拒绝与放行边界 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`ForceMergeRequest`、`TransportForceMergeAction`、`InternalEngine.forceMerge` 的源码出处。
- [Elasticsearch Force Merge API 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/indices-forcemerge.html)：`max_num_segments` 与 `only_expunge_deletes` 的官方说明。
- [Lucene IndexWriter.forceMerge 文档](https://lucene.apache.org/core/10_0_0/core/org/apache/lucene/index/IndexWriter.html)：`forceMerge(int)` 阻塞合并的原始契约（本仓未包含实现源码）。

## 与主核 / AI 的关系

这一页给出的核心经验是：**显式运维动作要与后台机制走不同通道——独立线程池、同步语义、持久化身份，三者缺一不可。** 五点具体经验：

1. **同步操作用独立资源池。** `FORCE_MERGE` 池让阻塞等待不挤占后台 `MERGE`；协调再用 `MANAGEMENT`，三层分离。
2. **默认值要能表达"不做"。** `max_num_segments=-1` 表示只检查不设目标，用哨兵值区分"没指定"与"指定为 1"。
3. **互斥在两层校验。** 请求层挡网络入口，引擎层挡直接调用，避免绕过入口的调用者构造非法组合。
4. **策略影响要限制范围。** `ShuffleForcedMergePolicy` 只包强制合并，把交错优化的影响锁在运维主动路径，日常合并不受牵连。
5. **身份写进持久元数据。** UUID 进提交数据、策略诊断进段文件，重启后仍能回答"这次段是谁、被哪次操作合并出来的"。
