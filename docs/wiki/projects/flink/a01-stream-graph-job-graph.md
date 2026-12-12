---
project: flink
feature: stream-graph-job-graph
title: StreamGraph 到 JobGraph 的编译
page_type: feature
schema_version: 2
refs:
  - path: flink-runtime/src/main/java/org/apache/flink/streaming/api/graph/StreamingJobGraphGenerator.java
    symbols: [createJobGraph, setChaining, createChain, createJobVertex, connect, isChainable]
  - path: flink-runtime/src/main/java/org/apache/flink/streaming/api/graph/StreamGraph.java
    symbols: [addSource, addOperator, addEdge, getSourceIDs, getJobGraph]
  - path: flink-runtime/src/main/java/org/apache/flink/streaming/api/graph/StreamConfig.java
    symbols: [setChainStart, setChainEnd, setChainIndex, setTransitiveChainedTaskConfigs]
  - path: flink-runtime/src/main/java/org/apache/flink/streaming/api/graph/util/OperatorChainInfo.java
    symbols: [addNodeToChain, getStartNodeId, newChain]
  - path: flink-runtime/src/main/java/org/apache/flink/runtime/jobgraph/JobGraph.java
    symbols: [addVertex, getVertices, isDynamic]
  - path: flink-runtime/src/main/java/org/apache/flink/runtime/jobgraph/JobVertex.java
    symbols: [connectNewDataSetAsInput, getOrCreateResultDataSet, getProducedDataSets]
---

# StreamGraph 到 JobGraph 的编译

## 先讲个场景

你写了一段再普通不过的 Flink 程序：`env.addSource(...)` 拿一个 Kafka 源，`.map(...)` 转一下，`.keyBy(...)` 之后 `.window(...).aggregate(...)`，最后 `.addSink(...)` 写出去。`env.execute()` 一调，作业就跑起来了。整个过程里你只关心三件事：数据长什么样、我该怎么算、结果写哪去。

现在把这行 `execute()` 拦住，问几个它必须替你回答、但你从没想过的问题。

第一，你写下的是一串 Java 方法调用，每个方法返回一个新的 `DataStream`。这个对象图是**你的程序**，不是**调度器能读的东西**——它里面握着 lambda、闭包、你未序列化的类型信息，还有可能在客户端 JVM 里根本没有对应类的自定义函数。JobManager 收到的东西必须是一份能被序列化、能被画成拓扑、能让它算出「哪些任务可以同机同槽跑」的描述。中间那次翻译发生在哪里？

第二，`.map()` 和 `.keyBy()` 之间那条线，运行时到底走不走网络？如果每个算子一个任务、每个任务之间一次网络传输，那么一条十算子的管道会有九次序列化加九次跨线程投递，`map` 里那个只做加一的函数会有一半时间花在把自己写进 ByteBuffer 上。Flink 显然不这么干——它把能合并的算子**焊进同一个 Java 线程**里。那么「能合并」这件事是谁判的、判据是什么、判完的结果又落在哪个数据结构上？

第三，`keyBy` 之后是 `window`，窗口算子和上游之间必须做一次真正的重分区；而 `map` 之后是 `sink`，如果并行度一致那就还是一对一。这两条边在编译产物里长得一样吗？如果不一样，差在哪个字段上？

第四，为什么 Flink 要维护**三张图**而不是一张？你在 Web UI 上看到的那个带并发度、带反压颜色的 DAG，跟你能通过 `getStreamingPlanAsJSON()` 打印出来的 JSON，跟 `JobGraph` 里那几个 `JobVertex`，是同一张图的三个副本，还是三张不同的图？如果不同，各自的职责边界在哪？

这一页讲的就是中间那次翻译：`StreamGraph`（你的程序的结构化快照）如何被 `StreamingJobGraphGenerator` 压成 `JobGraph`（调度器眼里的作业）。压缩的核心动作只有两个——**把一串算子链合并成一个 `JobVertex`**，**把跨链的边变成一个 `IntermediateDataSet` 加若干 `JobEdge`**。看懂这两件事，上面四个问题会一起有答案。

## 一句话职责

`StreamingJobGraphGenerator.createJobGraph` 接收一个已经由 `StreamGraphGenerator.generate()` 建好的 `StreamGraph`，按 `StreamNode` 的拓扑从每个源点出发做一次深度优先的 `createChain` 递归：沿 `StreamEdge` 用 `isChainable` 判定哪些下游能并进当前链、哪些必须断开成新链，把每条链折成一个 `JobVertex`（顶点 ID 取自 `StreamGraphHasherV2` 算出的确定性哈希），把跨链的边折成一个 `IntermediateDataSet` 加一个 `JobEdge`（分配到 `POINTWISE` 还是 `ALL_TO_ALL` 由 `partitioner.isPointwise()` 决定，分区类型由 `edge.getExchangeMode()` 映射成 `ResultPartitionType`），再把每个算子的运行参数写进 `StreamConfig` 挂到对应 `JobVertex` 的 `Configuration` 上，最终返回一个只含顶点、边、序列化配置和作业级设置的 `JobGraph`。

## 机制是什么

### 它解决什么

三个问题，一个比一个具体。

**第一，把「用户的对象图」变成「可序列化的调度单元」。** `StreamGraph` 里存的是 `StreamNode`，每个节点握着 `StreamOperatorFactory`、`TypeSerializer` 数组、`ResourceSpec`、槽共享组名。这些东西挂在客户端 JVM 的堆上，还带着用户类的 `ClassLoader`。`JobGraph` 必须能跨进程走 RPC、能进 Blob、能被 JobManager 反序列化。所以编译要做的第一件事是把「行为」压成「字节」：算子工厂序列化进 `Configuration`，闭包序列化进 `StreamConfig`，顶点标识压成一个 16 字节的 `JobVertexID`。

**第二，把「图的形状」压成「任务的形状」。** 一个 10 个 `StreamNode` 的管道可能只需要 3 个 `JobVertex`。合并的依据不是「相邻就能合」，而是一组可以被逐条写出来的条件：下游只有一个输入、上下游槽共享组相同、上游的 `ChainingStrategy` 不是 `NEVER`、下游的不是 `NEVER` 或 `HEAD`、两边并行度相等、`maxParallelism` 相等、边的分区器是 `ForwardPartitioner` 且交换模式不是 `BATCH`。这些条件全部满足才合并。合并的直接收益是**跨算子调用退化成方法调用**——`map` 的输出直接交给 `keyBy` 的 `StreamOperator`，一次序列化都不做。

**第三，把「一条边」压成「一份产物 + 若干消费者」。** `StreamGraph` 里每条 `StreamEdge` 是一条独立的边。`JobGraph` 里没有「边」这个一等对象，它有的是 `IntermediateDataSet`（生产者视角的产物）和 `JobEdge`（消费者视角的输入）。一条上游边可以有多个下游 `JobEdge` 消费同一个 `IntermediateDataSet`——这正是 `broadcast` 和「同一次 shuffle 被两个算子读」能共享一份数据的原因。

### 它不解决什么

四条边界，都是读代码时最容易高估它的地方。

- **不做任何优化决策**。它不重排算子、不合并窗口、不推断并行度（除了动态图那条 `setVertexParallelismsForDynamicGraphIfNecessary` 的窄分支）。`StreamGraph` 长什么样，`JobGraph` 就是它的一个「折叠」，折叠规则是固定的、不看数据分布的。真正的优化（算子融合之外的）在 Table 层的优化器里，不在这里。
- **不决定并发度**。`createJobVertex` 里那段 `if (parallelism > 0)` 只是**搬运**：`StreamNode` 有明确并行度就写进去，没有就把 `JobVertex` 的默认值 `ExecutionConfig.PARALLELISM_DEFAULT` 读回来当作日志里的值。真正的默认并行度解析发生在更下游的 `ExecutionGraph` 构建阶段。
- **不生成 `ExecutionGraph`**。`JobGraph` 是一个顶点数、边数都不变的静态图；`ExecutionGraph` 才把每个顶点按并行度展开成 N 个 `ExecutionVertex`、把每条边展开成 N×M 条 `IntermediateResultPartition`。这一页只走到 `JobGraph` 为止。
- **不做槽位分配**。`setSlotSharingAndCoLocation` 只写「谁和谁共享一个槽共享组」这个约束，具体哪个 TaskManager 的哪个槽接哪个任务，是 `SlotPool` 和调度器的事。

### 上下游是谁

- **上游**：`StreamGraphGenerator.generate()` 遍历用户注册的 `Transformation`，调 `transform(transformation)` 把每个变换翻译成 `StreamNode` 加 `StreamEdge`，写进 `StreamGraph.streamNodes` 与 `sources` 集合。`StreamGraph` 自己实现 `Pipeline` 接口，所以 `StreamGraph.getJobGraph(...)` 就是这一页的入口，它只有一行：`StreamingJobGraphGenerator.createJobGraph(userClassLoader, this, jobId, applicationId)`。
- **下游**：`JobGraph` 被 `PackagedProgramUtils.createJobGraph` 补上 jar、classpath、savepoint 设置，然后交给 `ClusterClient` 提交。JobManager 拿到后由 `DefaultExecutionGraphBuilder` 展开成 `ExecutionGraph`。
- **邻居**：`StreamGraphHasherV2` 是编译期的**第二个关键角色**。它沿 `StreamGraph` 做一次遍历，为每个 `StreamNode` 算一个确定性哈希；这个哈希同时是 `JobVertexID` 和每个算子的 `OperatorID` 的来源。没有它，同一个作业重启两次会得到两套 ID，savepoint 就对不上了。

<figure class="wiki-viz" data-viz="flink-stream-graph-layers" data-kind="arch-layers" data-title="同一份程序在三层图里逐步具体化：StreamGraph 的节点与边、JobGraph 的顶点与产物、ExecutionGraph 的并发实例"></figure>

## 数据结构长什么样

### StreamNode：编译的输入单元

`StreamNode` 是 `StreamGraph` 的顶点。它同时扮演三个角色：拓扑节点（`inEdges`/`outEdges`）、算子描述的载体（`operatorFactory`、序列化器）、以及编译期要读取的资源声明。

| 字段 | 类型 | 编译期被谁读 | 用途 |
|---|---|---|---|
| `id` | `int` | `createChain` 的 `currentNodeId` | 图内唯一编号，`StreamGraph.streamNodes` 的键 |
| `parallelism` | `int` | `createJobVertex` | 大于 0 才写进 `JobVertex` |
| `maxParallelism` | `int` | `areOperatorsChainable` | 与并行度一起作为合并条件 |
| `operatorName` | `String` | `createChainedName` | 链名的第一段 |
| `operatorFactory` | `StreamOperatorFactory<?>` | `areOperatorsChainable`、`setOperatorConfig` | 取 `ChainingStrategy`，并最终序列化 |
| `slotSharingGroup` | `String`（可空） | `isSameSlotSharingGroup` | 合并的硬条件之一 |
| `inEdges` / `outEdges` | `List<StreamEdge>` | `createChain` | 递归的方向 |
| `jobVertexClass` | `Class<? extends TaskInvokable>` | `createJobVertex` | 决定 Task 类型（`SourceStreamTask` 还是 `OneInputStreamTask`） |
| `minResources` / `preferredResources` | `ResourceSpec` | `createChainedMinResources` | 沿链合并成顶点的资源声明 |

`jobVertexClass` 这个字段的名字有点误导：它不是 `JobVertex` 的类，而是**运行这个算子的 `TaskInvokable` 实现类**。`StreamGraph.addOperator` 里接收 `StreamOperatorFactory` 的那个公开重载会根据 `operatorFactory.isStreamSource()` 二选一：是源就给 `SourceStreamTask`，否则给 `OneInputStreamTask`。这个类最终通过 `jobVertex.setInvokableClass(...)` 落到 `JobVertex` 上，JobManager 靠它反射出真正要跑的 Task。

`StreamNode` 里还有两个容易看漏的编译期字段：`transformationUID` 和 `userHash`。它们不参与链合并，但当用户调过 `.uid(...)` 时，`StreamGraphUserHashHasher` 会把 `userHash` 里那段十六进制串直接反序列化成 `byte[]` 填进 `hashes`，跟 `StreamGraphHasherV2` 的主哈希一起塞进 `OperatorIDPair`。这就是「改了作业拓扑但没改 uid，savepoint 还能恢复」的技术底子。

### StreamEdge：一条有方向的、带交换语义的线

`StreamEdge` 比 `StreamNode` 信息密度更高，因为它要同时表达「连谁」和「怎么传」。

| 字段 | 类型 | 谁在用 |
|---|---|---|
| `edgeId` | `String` | `IntermediateDataSetID` 的哈希输入 |
| `sourceId` / `targetId` | `int` | 递归与 `connect` 的两端 |
| `typeNumber` | `int` | 输入序号；`0` 表示单输入算子，否则是 `typeNumber - 1` |
| `outputPartitioner` | `StreamPartitioner<?>` | 合并判据 + `POINTWISE`/`ALL_TO_ALL` 判据 |
| `exchangeMode` | `StreamExchangeMode` | 映射成 `ResultPartitionType` |
| `outputTag` | `OutputTag` | 侧输出；决定 `IntermediateDataSet` 能否复用 |
| `bufferTimeout` | `long` | 写进 `NonChainedOutput`，阻塞分区会校验它必须是 `-1` |
| `intermediateDatasetIdToProduce` | `IntermediateDataSetID` | 非空时说明这是「可持久化产物」，分区类型强制成 `BLOCKING_PERSISTENT` |
| `interInputsKeysCorrelated` / `intraInputKeyCorrelated` | `boolean` | 直接透传给 `JobEdge` |

`typeNumber` 的语义最容易读错：它**不是**边的全局编号，而是「这条边喂给下游的第几个输入」。`setOperatorConfig` 里那句 `inEdge.getTypeNumber() == 0 ? 0 : inEdge.getTypeNumber() - 1` 把 `0` 当成单输入算子的特例，其余减一后当数组下标——所以一个 `TwoInputStreamTask` 的两条输入边，`typeNumber` 是 `1` 和 `2`，落到 `inputConfigs` 的 `0` 和 `1`。`isChainableInput` 里那个「同一个 `typeNumber` 出现两次就是 union」的判断，也是靠这个语义成立的。

### JobVertex：一条链折叠后的产物

`JobVertex` 是 `JobGraph` 的顶点，一个 `JobVertex` 对应**一条算子链**，不是单个算子。

| 字段 | 类型 | 含义 |
|---|---|---|
| `id` | `JobVertexID` | 16 字节，来自链头 `StreamNode` 的哈希 |
| `name` | `String` | 链名，形如 `Map -> (Filter, Sink)` |
| `results` | `Map<IntermediateDataSetID, IntermediateDataSet>` | 这个顶点产出的所有数据集，`LinkedHashMap` 保序 |
| `inputs` | `List<JobEdge>` | 这个顶点消费的所有边 |
| `parallelism` | `int` | 默认 `ExecutionConfig.PARALLELISM_DEFAULT` |
| `maxParallelism` | `int` | 默认 `MAX_PARALLELISM_DEFAULT` |
| `operatorIDs` | `List<OperatorIDPair>` | 链上每个算子的「生成 ID + 用户 ID」对 |

`results` 用 `LinkedHashMap` 而不是 `HashMap` 不是风格问题：`connect` 是**消费者视角**调用的，`downStreamVertex.connectNewDataSetAsInput(headVertex, ...)` 里 `input.getOrCreateResultDataSet(id, ...)` 是在**生产者**身上创建数据集。同一个生产者被两个下游消费时，第二次调用必须命中已有条目而不是新建一个——`computeIfAbsent` 加 `LinkedHashMap` 保证「同 ID 只建一份，且顺序稳定」。

`JobVertex.resultType` 不存在，分区类型挂在 `IntermediateDataSet` 上：`private final ResultPartitionType resultType`。这个分工很关键——分区类型是**产物**的属性，不是生产者的属性。一个顶点可以同时产出 `BLOCKING` 和 `PIPELINED` 两种数据集，取决于每条下游边的交换模式。

### IntermediateDataSet 与 JobEdge：一条边的两半

```java
public class IntermediateDataSet {
    private final IntermediateDataSetID id;
    private final JobVertex producer;
    private final List<JobEdge> consumers = new ArrayList<>();
    private final ResultPartitionType resultType;
    private DistributionPattern distributionPattern;
    private int numJobEdgesToCreate;
}
```

四个字段值得逐个说。`producer` 是**反向指针**：数据集知道自己是谁产的，这让 `JobGraph.getVerticesSortedTopologicallyFromSources` 能从产物反查到生产者。`consumers` 是消费者列表，`addConsumer` 里有一句 `checkState(id.equals(edge.getSourceId()))`，保证挂上来的边确实指向自己。`distributionPattern` 在第一个消费者挂上来时被定死（`if (consumers.isEmpty() && distributionPattern == null)`），后续消费者**必须**与它一致，这是「同一个数据集的所有消费者分区方式相同」这条约束的落点。`numJobEdgesToCreate` 是编译期用来对账的计数器：消费者每被 `connect` 一次就 `increaseNumJobEdgesToCreate()`，最后 `areAllConsumerVerticesCreated()` 检查它是否等于 `consumers.size()`。

`JobEdge` 是另一半，它有三个字段构成三角关系：`source`（那个 `IntermediateDataSet`）、`target`（消费的 `JobVertex`）、`distributionPattern`。此外它还带着 `typeNumber`、`isBroadcast`、`isForward`，以及一个纯展示用的 `shipStrategyName`——后者由 `connect` 里 `jobEdge.setShipStrategyName(partitioner.toString())` 写入，只为了让 Web UI 能显示「这是 hash 还是 forward」。

<figure class="wiki-viz" data-viz="flink-chain-merge" data-kind="graph-relate" data-title="七个 StreamNode 与六条 StreamEdge 如何折成三个 JobVertex：链内边消失，跨链边变成 IntermediateDataSet 加 JobEdge"></figure>

## 怎么实现的

### 第一步：入口是静态方法，真正干活的是构造函数

`StreamGraph.getJobGraph` 调的那个静态 `createJobGraph(StreamGraph)` 只有一行有效代码——`new StreamingJobGraphGenerator(...).createJobGraph()`。而构造函数里已经做完了两件重活：

```java
jobGraph = createAndInitializeJobGraph(streamGraph, jobId, applicationId);
final Map<Integer, byte[]> hashes =
        defaultStreamGraphHasher.traverseStreamGraphAndGenerateHashes(streamGraph);
this.jobVertexBuildContext = new JobVertexBuildContext(jobGraph, streamGraph, ...);
```

`createAndInitializeJobGraph` 先把 `JobGraph` 的「作业级外壳」填好：作业名、`JobType`、`isDynamic`、近似本地恢复开关、`JobCheckpointingSettings`、savepoint 恢复设置、用户 artifact、用户 jar blob key、classpath、序列化的 `ExecutionConfig`、`jobConfiguration`、`JobStatusHook` 列表。这些字段全部是**从 `StreamGraph` 平移到 `JobGraph`**，一个都不改语义。

然后算哈希。`StreamGraphHasherV2.traverseStreamGraphAndGenerateHashes` 返回 `Map<Integer, byte[]>`，键是 `StreamNode.id`、值是 16 字节。这个映射之后被 `JobVertexBuildContext.getHash(streamNodeId)` 反复取用：`createJobVertex` 拿它造 `JobVertexID`，`OperatorChainInfo.addNodeToChain` 拿它造 `OperatorID`。**一个哈希，两处消费**——这是顶点 ID 与算子 ID 天然对齐的原因。

最后造 `JobVertexBuildContext`。这个类是整个编译过程的「黑板」：`jobGraph`、`streamGraph`、`chainInfosInOrder`、`chainedConfigs`、`jobVerticesInOrder`、`physicalEdgesInOrder`、`hashes`、`legacyHashes`、`defaultSlotSharingGroup` 全挂它身上，然后作为参数一路往下传。用黑板而不是成员变量，是为了让 `createChain` 这类静态方法也能参与——`StreamingJobGraphGenerator` 里有一半关键方法是 `static` 的，就是为了让 `AdaptiveGraphGenerator` 能复用同一套链构建逻辑。

### 第二步：createJobGraph 的十三步是有依赖顺序的

实例方法 `createJobGraph()` 从头到尾就是一个调用序列：

1. `preValidate(streamGraph, userClassloader)` — 编译前体检；
2. `setChaining()` — **唯一会创建 `JobVertex` 的一步**；
3. `setVertexParallelismsForDynamicGraphIfNecessary()` — 只在动态图走；
4. `setAllOperatorNonChainedOutputsConfigs(...)` — 给每个算子填非链输出配置；
5. `setAllVertexNonChainedOutputsConfigs(...)` — 给每个顶点填非链输出配置，**并在这里 `connect`**；
6. `setPhysicalEdges(...)` — 把落到每个顶点上的物理入边写进 `StreamConfig`；
7. `markSupportingConcurrentExecutionAttempts(...)`；
8. `validateHybridShuffleExecuteInBatchMode(...)`；
9. `setSlotSharingAndCoLocation(...)`；
10. `setManagedMemoryFraction(...)`；
11. `addVertexIndexPrefixInVertexName(...)`；
12. `setVertexDescription(...)`；
13. `serializeOperatorCoordinatorsAndStreamConfig(...)` — 异步序列化，然后等全部完成。

这个顺序不能随意调。第 4、5 步必须排在 `setChaining` 之后，因为非链输出是挂在「已经存在的链」上的；第 5 步又必须排在第 6 步之前，因为 `setAllVertexNonChainedOutputsConfigs` 里的 `connect` 才会调用 `addPhysicalEdgesInOrder`，而 `setPhysicalEdges` 读的正是这个列表；`setPhysicalEdges` 必须在第 12 步之前，因为顶点描述里的「入边」信息要靠它。代码里那句注释说得很直白：非链输出配置必须在 `setVertexParallelismsForDynamicGraphIfNecessary` 之后设，因为动态图那一步会改顶点并行度、进而影响 `partition-reuse` 的判定。

### 第三步：setChaining 从源点出发，源点本身可能被链进去

`setChaining` 的第一句是 `buildChainedInputsAndGetHeadInputs()`，它遍历 `streamGraph.getSourceIDs()`，对每个源点问 `isChainableSource(sourceNode, streamGraph)`：

```java
public static boolean isChainableSource(StreamNode streamNode, StreamGraph streamGraph) {
    if (streamNode.getOperatorFactory() == null
            || !(streamNode.getOperatorFactory() instanceof SourceOperatorFactory)
            || streamNode.getOutEdges().size() != 1) {
        return false;
    }
    final StreamEdge sourceOutEdge = streamNode.getOutEdges().get(0);
    final StreamNode target = streamGraph.getStreamNode(sourceOutEdge.getTargetId());
    final ChainingStrategy targetChainingStrategy =
            Preconditions.checkNotNull(target.getOperatorFactory()).getChainingStrategy();
    return targetChainingStrategy == ChainingStrategy.HEAD_WITH_SOURCES
            && isChainableInput(sourceOutEdge, streamGraph, false);
}
```

三个必要条件：源点的工厂是 `SourceOperatorFactory`、源点只有一条出边、**下游的链策略是 `HEAD_WITH_SOURCES`**。第三条是关键——`ALWAYS` 不够，必须是 `HEAD_WITH_SOURCES`。这个枚举值的语义是「我这个算子要站在链头，但我要把源也拉进来」，`ChainingStrategy` 的注释写得很清楚：它让多输入算子能把多个源链进同一个 task。

判定通过就走 `createSourceChainInfo`：在 `chainEntryPoints` 里以**源点的下游**为键建（或取）一个 `OperatorChainInfo`，给源点造一个独立的 `StreamConfig`，`setChainIndex(0)`——注释写着 `sources are always first`——然后 `chainInfo.addChainedSource(sourceNode, new ChainedSourceInfo(operatorConfig, inputConfig))`。注意此时源点**没有被放进** `jobVerticesInOrder`，它只是链里的一格，`chainIndex` 为 0。

判定不通过就简单：`chainEntryPoints.put(sourceNodeId, new OperatorChainInfo(sourceNodeId))`，源点自己当链头。

拿到入口点集合后，代码做了一件容易被忽略的事：**按 `StreamNode.id` 排序**（`sorted(Comparator.comparing(Map.Entry::getKey))`）再遍历。排序不是为了正确性，是为了**确定性**——`chainEntryPoints` 是 `HashMap`，不排序的话顶点创建顺序会随 JVM 而变，`JobGraph.taskVertices` 的 `LinkedHashMap` 顺序跟着变，Web UI 上顶点的排列顺序就不可复现了。

### 第四步：createChain 的递归有两条腿，一条往下钻、一条开新链

`createChain` 是整页最核心的一段。它的第一句是去重：

```java
Integer startNodeId = chainInfo.getStartNodeId();
if (!jobVertexBuildContext.getJobVerticesInOrder().containsKey(startNodeId)) {
    ...
} else {
    return new ArrayList<>();
}
```

判据是**链头**是否已经建过顶点，不是当前节点。因为一条链只会被建一次顶点，任何一个节点再次进入时它的链头必然已经在 `jobVerticesInOrder` 里了。这个 `else` 分支返回空列表而不是 `null`，是为了让上层的 `transitiveOutEdges.addAll(...)` 不用做空判断。

进入正文后，先把当前节点的出边按 `isChainable(outEdge, streamGraph)` 分成两堆：`chainableOutputs` 与 `nonChainableOutputs`。然后两条腿：

**第一条腿（chainable）** 对每条可链出边递归调用 `createChain(chainable.getTargetId(), chainIndex + 1, chainInfo, ...)`——注意它传的是**同一个** `chainInfo`、`chainIndex` 加一，这是「往同一条链里再塞一个算子」。递归返回值是该子树收集到的所有跨链边，`addAll` 进当前的 `transitiveOutEdges`。

**第二条腿（nonChainable）** 把这条边本身加进 `transitiveOutEdges`，然后**只有当 `canCreateNewChain` 为真时**才递归：

```java
createChain(
        nonChainable.getTargetId(),
        1,
        chainEntryPoints.computeIfAbsent(
                nonChainable.getTargetId(),
                (k) -> chainInfo.newChain(nonChainable.getTargetId())),
        ...);
```

`chainIndex` 回到 `1`（`1` 是「运算符的第一个位置」，`0` 预留给链入的源），`OperatorChainInfo` 换成 `chainInfo.newChain(目标)`——一个全新的链，`startNodeId` 是目标节点。`computeIfAbsent` 保证同一个目标节点不会被重复开链：如果它前面已经被别的链入口登记过，就复用那个。

`canCreateNewChain` 这个参数在两处取不同的值：`setChaining` 里传 `true`（全图生成），`AdaptiveGraphGenerator` 里传 `false`（渐进式生成，只生成被请求的那部分）。这就是为什么它被写成参数而不是常量——同一套递归要服务两种生成模式。

### 第五步：两条腿跑完才建顶点，顺序保证了自底向上

递归返回后，代码依次做六件事：

```java
chainInfo.addChainedName(currentNodeId, createChainedName(...));
chainInfo.addChainedMinResources(currentNodeId, createChainedMinResources(...));
chainInfo.addChainedPreferredResources(currentNodeId, createChainedPreferredResources(...));
OperatorID currentOperatorId = chainInfo.addNodeToChain(currentNodeId, ..., jobVertexBuildContext);
OperatorInfo operatorInfo = chainInfo.createAndGetOperatorInfo(currentNodeId, currentOperatorId);
```

`createChainedName` 用链上所有下游的名字拼出 `算子名 -> (下游A, 下游B)` 这种形式。`createChainedMinResources` 把当前节点的 `ResourceSpec` 与所有可链下游的合并（`minResources.merge(...)`）——**资源是沿链自底向上累加的**，所以链头的 `ResourceSpec` 已经是整条链的总和。

然后取 `StreamConfig`：

```java
if (currentNodeId.equals(startNodeId)) {
    JobVertex jobVertex = jobVertexBuildContext.getJobVertex(startNodeId);
    if (jobVertex == null) {
        jobVertex = createJobVertex(chainInfo, serializationExecutor, jobVertexBuildContext);
    }
    config = new StreamConfig(jobVertex.getConfiguration());
} else {
    config = new StreamConfig(new Configuration());
}
```

只有链头才 `createJobVertex`，而且是在**所有下游都已递归返回之后**——这是自底向上的必然结果，因为 `createJobVertex` 要读 `chainInfo.getChainedName(streamNodeId)` 与 `getChainedMinResources(streamNodeId)`，这两个值都得等下游算完。链上非头节点只造一个裸 `StreamConfig`，等 `setTransitiveChainedTaskConfigs` 把它挂到链头的配置里。

最后两个 `if` 决定了链的形状如何写进配置：

```java
if (currentNodeId.equals(startNodeId)) {
    config.setChainStart();
    config.setChainIndex(chainIndex);
    config.setTransitiveChainedTaskConfigs(
            jobVertexBuildContext.getChainedConfigs().get(startNodeId));
} else {
    config.setChainIndex(chainIndex);
    jobVertexBuildContext.getOrCreateChainedConfig(startNodeId).put(currentNodeId, config);
}
...
if (chainableOutputs.isEmpty()) {
    config.setChainEnd();
}
```

`setChainStart()` 写的是 `IS_CHAINED_VERTEX = true`；`setChainEnd()` 写的是 `CHAIN_END = true`。**链尾的判据是「没有可链出边」，不是「没有出边」**——一个节点可以有五条出边，但如果那五条全是 `nonChainable`，它照样是链尾。这个细节解释了为什么链尾判断要放在 `chainableOutputs.isEmpty()` 而不是 `currentNode.getOutEdges().isEmpty()`。

### 第六步：createJobVertex 里 ID 与 hash 的两处消费

`createJobVertex` 的第一件事是取哈希并核对：

```java
byte[] hash = jobVertexBuildContext.getHash(streamNodeId);
if (hash == null) {
    throw new IllegalStateException("Cannot find node hash. ...");
}
JobVertexID jobVertexId = new JobVertexID(hash);
```

哈希为 `null` 直接抛，因为 `JobVertexID` 是 savepoint 恢复的唯一锚点，猜一个随机的会让恢复彻底失效。然后从 `chainInfo.getChainedOperatorHashes(streamNodeId)` 拿链上每个算子的哈希对，逐个构造成 `OperatorIDPair.of(生成的 ID, 用户定义的 ID, 算子名, transformationUID)`。

接下来一个有分叉的选择：

```java
if (chainInfo.hasFormatContainer()) {
    jobVertex = new InputOutputFormatVertex(chainInfo.getChainedName(streamNodeId), jobVertexId, operatorIDPairs);
    chainInfo.getOrCreateFormatContainer().write(new TaskConfig(jobVertex.getConfiguration()));
} else {
    jobVertex = new JobVertex(chainInfo.getChainedName(streamNodeId), jobVertexId, operatorIDPairs);
}
```

「有没有 format 容器」取决于链上是否有算子带 `InputFormat` 或 `OutputFormat`（`createChain` 里那两个 `if (currentNode.getInputFormat() != null)`）。带的话顶点类型要升成 `InputOutputFormatVertex`，因为老式 Source/Sink 的 format 需要一套独立的序列化路径。

然后填资源、Task 类、并行度：

```java
jobVertex.setResources(chainInfo.getChainedMinResources(streamNodeId), chainInfo.getChainedPreferredResources(streamNodeId));
jobVertex.setInvokableClass(streamNode.getJobVertexClass());

int parallelism = streamNode.getParallelism();
if (parallelism > 0) {
    jobVertex.setParallelism(parallelism);
} else {
    parallelism = jobVertex.getParallelism();
}
jobVertex.setMaxParallelism(streamNode.getMaxParallelism());
```

`parallelism > 0` 这个判断的 `else` 分支看起来什么都没做（把刚读出来的默认值又读了一遍），实际是给下面那行 `LOG.debug` 提供正确的日志值。真正「未配置并行度」这件事，是通过 `jobVertex.setParallelismConfigured(...)` 表达的——它检查链上是否有任何一个 `StreamNode.isParallelismConfigured()` 为真。

最后两步是登记：`jobVertexBuildContext.addJobVertex(streamNodeId, jobVertex)` 加 `jobVertexBuildContext.getJobGraph().addVertex(jobVertex)`。后者是 `JobGraph` 的入口守卫：

```java
public void addVertex(JobVertex vertex) {
    final JobVertexID id = vertex.getID();
    JobVertex previous = taskVertices.put(id, vertex);
    if (previous != null) {
        taskVertices.put(id, previous);
        throw new IllegalArgumentException("The JobGraph already contains a vertex with that id.");
    }
}
```

`put` 之前先看返回值，有旧值就**放回去再抛**——这保证了「抛异常时图不被污染」。同一个 `JobVertexID` 出现两次意味着两个不同的链算出了同一个哈希，那是哈希碰撞或 `StreamNode` 复用，必须炸出来。

### 第七步：非链输出先做去重，才轮到 connect

`setChaining` 只把非链出边**缓存**在 `operatorInfo.addNonChainableOutputs(nonChainableOutputs)` 里，真正落到 `JobGraph` 上是后面两步。第一步是 `setAllOperatorNonChainedOutputsConfigs` → `setOperatorNonChainedOutputsConfig` → `mayReuseNonChainedOutputs`。

`mayReuseNonChainedOutputs` 对每条消费边算一个 `IntermediateDataSetID`：

```java
IntermediateDataSetID dataSetId =
        new IntermediateDataSetID(jobVertexId, consumerEdge.getEdgeId().hashCode());
```

**数据集 ID 由「生产者的 JobVertexID + 这条边的 edgeId 哈希」两部分拼出来**，不带随机量。这是整个编译过程里最值得记住的一个决定：它意味着同一个 `StreamGraph` 编译两次，得到的 `IntermediateDataSetID` 完全相同。可复现性从这里开始，而不是从哈希器开始。

接着处理持久化：

```java
boolean isPersistentDataSet = isPersistentIntermediateDataset(partitionType, consumerEdge);
if (isPersistentDataSet) {
    partitionType = ResultPartitionType.BLOCKING_PERSISTENT;
    dataSetId = consumerEdge.getIntermediateDatasetIdToProduce();
}
```

「可持久化」的判据是两件事同时成立：分区类型是阻塞型（`isBlockingOrBlockingPersistentResultPartition()`），且边自己声明了一个要产出的数据集 ID。命中时分区类型被强制升级成 `BLOCKING_PERSISTENT`，数据集 ID 改用边声明的那一个——这就是「中间结果落盘、下游作业重新读」的入口。

然后才是复用判定 `createOrReuseOutput`。复用要同时满足六个条件：分区类型可复用（`isReconsumable()` 或 `isHybridResultPartition()`）、两个候选的分区类型「都是 hybrid 或完全相同」、消费者并行度相同、消费者 `maxParallelism` 相同、持久化数据集 ID 相同、`outputTag` 相同、分区器 `equals`。全部命中就复用已有 `NonChainedOutput`，并把混合分区降级成 `HYBRID_FULL`（`checkAndReplaceReusableHybridPartitionType` 里那句注释说得很清楚：全量溢写能显著降低 shuffle 写代价）。

### 第八步：connect 一次调用同时改三处

`setAllVertexNonChainedOutputsConfigs` 遍历每个顶点的 `transitiveOutEdges`，对每条边调 `connect`，然后 `.increaseNumJobEdgesToCreate()`。`connect` 是唯一同时动三个对象的函数：

```java
jobVertexBuildContext.addPhysicalEdgesInOrder(edge);
...
downStreamConfig.setNumberOfNetworkInputs(downStreamConfig.getNumberOfNetworkInputs() + 1);
...
if (partitioner.isPointwise()) {
    jobEdge = downStreamVertex.connectNewDataSetAsInput(headVertex, DistributionPattern.POINTWISE, ...);
} else {
    jobEdge = downStreamVertex.connectNewDataSetAsInput(headVertex, DistributionPattern.ALL_TO_ALL, ...);
}
jobEdge.setShipStrategyName(partitioner.toString());
return jobEdge.getSource();
```

三处分别是：黑板（物理边列表，供 `setPhysicalEdges` 用）、下游顶点的配置（网络输入计数加一）、以及 `JobGraph` 的边结构本身。返回值不是 `JobEdge` 而是 `jobEdge.getSource()`——那个 `IntermediateDataSet`，因为调用方要拿它来 `increaseNumJobEdgesToCreate()`。

`connect` 开头还有一句 `checkBufferTimeout(resultPartitionType, edge)`：如果分区类型不能被流水线消费（阻塞型），而边的 `bufferTimeout` 又不是 `DISABLED_NETWORK_BUFFER_TIMEOUT`，直接抛。理由是阻塞分区根本不发缓冲，设了超时等于设了个永远不会生效的值。

### 第九步：边落在 JobGraph 上的真实形态

`connect` 最后调的是 `JobVertex.connectNewDataSetAsInput`，它把「一条边」变成「一份产物 + 一条消费记录」：

```java
IntermediateDataSet dataSet =
        input.getOrCreateResultDataSet(intermediateDataSetId, partitionType);

JobEdge edge = new JobEdge(dataSet, this, distPattern, isBroadcast, isForward, typeNumber, ...);
this.inputs.add(edge);
dataSet.addConsumer(edge);
return edge;
```

注意 `input` 是**上游生产者**的那个 `JobVertex`，`this` 是下游。所以 `getOrCreateResultDataSet` 的 `results.computeIfAbsent(id, key -> new IntermediateDataSet(id, partitionType, this))` 在生产者身上建数据集，随后 `dataSet.addConsumer(edge)` 把下游的边挂进产物的消费者列表。**一条边在内存里存在两份引用**：下游的 `inputs` 里有它，上游产物的 `consumers` 里也有它。这是双向可达，代价是两个列表必须同步维护。

`getOrCreateResultDataSet` 还有一行副作用：`anyOutputBlocking |= partitionType.isBlockingOrBlockingPersistentResultPartition()`。这个布尔量让 `JobVertex.isAnyOutputBlocking()` 能 O(1) 回答「这个顶点有没有阻塞产出」，调度器用它判断是否要等数据落盘。

### 第十步：分区类型由一个 switch 决定，而这个 switch 就是流批分叉点

`getResultPartitionType` 只有五行有效逻辑：

```java
switch (edge.getExchangeMode()) {
    case PIPELINED:    return ResultPartitionType.PIPELINED_BOUNDED;
    case BATCH:        return ResultPartitionType.BLOCKING;
    case HYBRID_FULL:  return ResultPartitionType.HYBRID_FULL;
    case HYBRID_SELECTIVE: return ResultPartitionType.HYBRID_SELECTIVE;
    case UNDEFINED:    return determineUndefinedResultPartitionType(edge, jobVertexBuildContext);
}
```

前四支是显式的：边自己声明了交换模式，照搬。第五支才是真正需要判断的地方，它先看一个属性：

```java
if (sourceNodeAttribute.isNoOutputUntilEndOfInput()) {
    edge.setBufferTimeout(ExecutionOptions.DISABLED_NETWORK_BUFFER_TIMEOUT);
    return ResultPartitionType.BLOCKING;
}
```

「输入结束前不产出」这个属性一旦置位，分区必然是阻塞的，而且**顺手把 `bufferTimeout` 改成 -1**——这是一个有副作用的判定函数，不只是查表。属性没置位才去看全局交换模式：`ALL_EDGES_BLOCKING` 全阻塞、`FORWARD_EDGES_PIPELINED` 只让 `ForwardPartitioner` 走流水线、`POINTWISE_EDGES_PIPELINED` 只让点对点走、`ALL_EDGES_PIPELINED` 全流水线、`ALL_EDGES_PIPELINED_APPROXIMATE` 走 `PIPELINED_APPROXIMATE`、两个 `ALL_EDGES_HYBRID_*` 分支走混合。

这就是「批与流共享同一条编译链」的落点：`StreamGraph` 上带着 `JobType`（`STREAMING` 或 `BATCH`），它影响的是 `GlobalStreamExchangeMode` 的值，而后者只在这一个 switch 里被读。整条递归、整个 `createChain`、整个 `createJobVertex` 都不看 `JobType`。

<figure class="wiki-viz" data-viz="flink-exchange-branch" data-kind="flow-chart" data-title="一条边如何落到 ResultPartitionType：交换模式先分四支，UNDEFINED 再看属性与全局模式"></figure>

## 一次操作里数据怎么变

拿一条最典型的三段管道走完：`Source(并行 2)` → `Map(并行 2)` → `KeyBy` → `Window(并行 4)` → `Sink(并行 4)`。总共五个 `StreamNode`、四条 `StreamEdge`。

| 步 | 动作 | 结构变化 | 关键字段 |
|---|---|---|---|
| 0 | 起点：`StreamGraph` 已就绪 | 5 个 `StreamNode`、4 条 `StreamEdge`、`sources = {源点}` | `streamNodes.size() == 5` |
| 1 | 构造函数：`createAndInitializeJobGraph` | 造出空 `JobGraph`，作业名与 `JobType` 平移到过去 | `taskVertices` 为空 |
| 2 | 构造函数：`traverseStreamGraphAndGenerateHashes` | 得到 5 条 `byte[16]` | `hashes` 有 5 项 |
| 3 | 构造 `JobVertexBuildContext` | 黑板就绪，`chainInfosInOrder` 为空 | — |
| 4 | `preValidate` | 只读，无变化 | — |
| 5 | `buildChainedInputsAndGetHeadInputs` | `isChainableSource(源点)` 为假（下游是 `Map`，策略 `ALWAYS` 而非 `HEAD_WITH_SOURCES`）→ 源点自成一链 | `chainEntryPoints = {源点: chainInfo}` |
| 6 | `createChain(源点, 1, ...)` | 源点出边 `源→Map` 可链 → 递归 `createChain(Map, 2, ...)` | 同一条 `chainInfo` |
| 7 | `createChain(Map, 2, ...)` | `Map` 出边 `Map→Window` 不可链（`keyBy` 后分区器是 `HashPartitioner`）→ 进 `transitiveOutEdges`，并 `newChain(Window)` 递归 | 出现第二个 `chainInfo` |
| 8 | `createChain(Window, 1, ...)` | `Window→Sink` 可链（`ForwardPartitioner`，并行度都是 4）→ 递归 `createChain(Sink, 2, ...)` | — |
| 9 | `createChain(Sink, 2, ...)` | `Sink` 无出边 → `chainableOutputs` 空 → `config.setChainEnd()` | `CHAIN_END = true` |
| 10 | 回到步 6 的 `else` 分支 | 为 `Map` 建 `StreamConfig`（裸 `Configuration`），放进 `chainedConfigs[源点]` | `chainIndex = 2` |
| 11 | 回到步 6 的 `if` 分支 | 建 `JobVertex`（ID 来自源点哈希），`setChainStart()`、`setChainIndex(1)`、`setTransitiveChainedTaskConfigs` | `taskVertices.size() == 1` |
| 12 | 回填 `transitiveOutEdges` | 链 `源+Map` 的跨链边是 `Map→Window`；链 `Window+Sink` 无跨链边 | — |
| 13 | 步 7 的链走完 | 建第二个 `JobVertex`（ID 来自 `Window` 哈希），`taskVertices.size() == 2` | 链名形如 `Window -> Sink` |
| 14 | `setOperatorNonChainedOutputsConfigs` | `Map` 的非链输出算出 `dataSetId = hash(源点ID, Map→Window 的 edgeId)` | 一个 `NonChainedOutput` |
| 15 | `setAllVertexNonChainedOutputsConfigs` | `connect`：`downStreamConfig.setNumberOfNetworkInputs(1)`、`POINTWISE` 还是 `ALL_TO_ALL` 按 `HashPartitioner.isPointwise()` 判（`false` → `ALL_TO_ALL`） | 出现 1 个 `IntermediateDataSet`、1 个 `JobEdge` |
| 16 | `setPhysicalEdges` | 把 `Map→Window` 这条 `StreamEdge` 写进 `Window` 的 `StreamConfig`（`setInPhysicalEdges`） | — |
| 17 | `setSlotSharingAndCoLocation` | 给两个 `JobVertex` 设槽共享组 | 默认同一组 |
| 18 | `setVertexDescription` | 顶点描述字符串（`TREE` 模式） | — |
| 19 | `serializeOperatorCoordinatorsAndStreamConfig` | 每个算子的 `StreamConfig` 触发异步序列化并写入 `Configuration` | 全部 future 完成 |
| 20 | 返回 | `JobGraph`：2 个顶点、1 个数据集、1 条边 | 5 个节点折成 2 个 |

四点值得留意。

**第一，步 5 到步 7 之间链的数量从 1 变成 2，但第二个链的 `createChain` 是被第一个链的递归调用起来的。** 这不是两个独立的遍历，是**一次深度优先遍历里的分叉**：`nonChainable` 那条腿负责「换链继续钻」，`chainable` 那条腿负责「同链继续钻」。所以最终 `jobVerticesInOrder` 的插入顺序是「先建完第一条链的顶点，再建第二条」，这个顺序由递归的自然顺序决定，不需要额外排序。

**第二，步 10 与步 11 的执行顺序是「先下游后上游」。** `createChain(Map)` 在返回前会先递归进 `createChain(Window)`，所以 `Window` 的链哈希、链名、链资源都已经算好，`源点` 那个 `JobVertex` 才被创建。链头 `JobVertex` 的名字里能包含整条链的名字，靠的就是这个顺序。

**第三，`Window+Sink` 这条链只有一条跨链边进、零条跨链边出，所以它是「消费方」。** `Window` 的 `StreamConfig` 里 `numberOfNetworkInputs` 是 1，`Map` 的 `StreamConfig` 里 `numberOfOutputs` 是 1。这两个数字在 `connect` 与 `setOperatorNonChainedOutputsConfig` 里分别被写，一处加、一处设，必须对得上——`connect` 是「按边加」，`setNumberOfOutputs(deduplicatedOutputs.size())` 是「按去重后的输出集合设」。

**第四，步 15 的去重有可能让输出数小于边数。** 如果 `Map→Window` 与 `Map→另一个算子` 两条边的分区器、消费者并行度、消费者 `maxParallelism`、`outputTag` 全都相同，`createOrReuseOutput` 会让它们共用一个 `NonChainedOutput`，于是 `setNumberOfOutputs` 得到 1 而边有 2 条。这是真的复用，不是 bug——两条 `JobEdge` 指向同一个 `IntermediateDataSet`。

## 关键取舍

### 取舍一：链合并放在编译期一次算完，而不是运行时动态合并

代价是**拓扑固定**。一旦 `JobGraph` 生成，链的划分就钉死了：如果运行中发现某条链内部出现了反压，`map` 拖慢了 `keyBy`，Flink 不能把这条链拆开单独调度，只能整链一起重启或者扩并发度。调优的粒度被锁在「链」这一级。

换成运行时动态合并会怎样：Task 启动时再决定要和哪个上游合到一个线程里。这样反压时可以精细拆链，但代价是**两次启动的连接协议要复杂得多**——两个 Task 得先协商「我们合不合」，合了还得协商谁做链头、状态怎么摆。更致命的是 savepoint：链的划分一变，`OperatorID` 到 Task 的映射就变了，恢复逻辑要额外记录「上次的链划分」。**用拓扑的静态性换掉运行时的协商成本**，这笔交易在流处理场景里划算，因为拓扑变动本来就是异常的。

### 取舍二：顶点 ID 用内容哈希，不用自增序号

代价是**哈希必须确定**。`StreamGraphHasherV2` 要保证「同一个拓扑每次算出的 16 字节完全一样」，这要求它遍历 `StreamNode` 的顺序、拼接字段的顺序、甚至字符串编码都不能变。任何一处改动（比如把 `HashMap` 换成 `LinkedHashMap` 的遍历顺序）都会让所有历史 savepoint 失效。

换成自增序号会怎样：实现简单，但**拓扑一改 ID 全变**。用户在 `map` 前面插一个 `filter`，后面所有节点的序号都往后挪一位，savepoint 里的状态就全部对错了位置。**用「哈希必须稳定」这个苛刻约束换掉「拓扑可演进」这个能力**，这是所有支持 savepoint 的系统都躲不掉的一笔账——区别只在于哈希输入选什么。

### 取舍三：一条边在内存里存两份引用，不做单一真相源

代价是**同步维护**。`JobVertex.inputs` 里有 `JobEdge`，`IntermediateDataSet.consumers` 里也有同一个 `JobEdge`；`connectNewDataSetAsInput` 里连着两句 `this.inputs.add(edge)` 和 `dataSet.addConsumer(edge)`，中间任何一处漏掉都会让拓扑查询出现两个不同的答案。

换成单一方向（只存下游的 `inputs`，产物不存 `consumers`）会怎样：`JobGraph.getVerticesSortedTopologicallyFromSources` 就得每次遍历全部边来反查谁消费了谁，拓扑排序从 O(V+E) 变成 O(V·E)。**用一次写两处的维护成本换掉拓扑查询的全表扫描**，在顶点数上千的作业上这个选择几乎是必然的。

### 取舍四：编译期就把 `StreamConfig` 序列化，不做惰性

代价是**编译耗时与内存**。`createJobGraph(userClassLoader, ...)` 那个重载专门造了一个线程池（核数与并行度取小，最少 1 个），名字叫 `flink-operator-serialization-io`，把所有算子的 `StreamConfig` 序列化并行走，然后 `FutureUtils.combineAll(...).get()` 阻塞等全部完成。一个几百算子的作业，这一步会吃掉可观的 CPU 与堆。

换成惰性（等提交时再序列化）会怎样：编译快一点，但**失败点后移**。序列化失败（用户函数不可序列化、序列化器注册错）本来可以在客户端就报出来，惰性之后会变成「提交成功、运行到一半 Task 部署失败」。**用编译期的一次阻塞换掉运行期的部署失败**，这是所有分布式系统都该做的取舍：能在提交前发现的错误，绝不留到提交后。

## 边界与常见误解

**误解一：以为 `StreamingJobGraphGenerator` 在 `flink-streaming-java` 模块里。** 它在 `flink-runtime` 模块的 `org.apache.flink.streaming.api.graph` 包下。`flink-streaming-java` 里放的是 `DataStream` API 与算子实现（`StreamMap`、`StreamFilter` 那些），编译成 `JobGraph` 的代码在运行时模块。这个位置差异有含义：编译是**运行时侧**的能力，不是 API 侧的能力，所以 `AdaptiveGraphGenerator` 这类运行时组件才能直接复用 `createChain`。

**误解二：以为一条链的顶点 ID 来自「链上所有节点哈希的合并」。** 它只来自**链头节点**的哈希：`createJobVertex` 里 `byte[] hash = jobVertexBuildContext.getHash(streamNodeId)`，而 `streamNodeId` 是 `chainInfo.getStartNodeId()`。链上其余节点的哈希进的是 `OperatorIDPair`，不是 `JobVertexID`。所以「链中间插一个算子」会让 `JobVertexID` 不变（如果链头没变）而 `OperatorID` 全变——这两个 ID 的稳定性语义完全不同。

**误解三：以为 `setChainEnd()` 是在「最后一个算子」上调的。** 判据是 `chainableOutputs.isEmpty()`，也就是「没有可链出边」。一个有五条出边、五条全不可链的算子，它照样是链尾。反过来，一个零出边的算子必然是链尾（空集的 `isEmpty()` 为真），但链尾不必然是零出边。

**误解四：以为 `chainIndex` 从 0 开始。** 运算符从 `1` 开始，`0` 预留给链入的源。`createSourceChainInfo` 里明确写着 `operatorConfig.setChainIndex(0)` 并注释 `sources are always first`；`setChaining` 与 `createChain` 的非链腿都传 `1` 并注释 `operators start at position 1 because 0 is for chained source inputs`。一个没有被链入源的链，它的链头 `chainIndex` 就是 `1`，不是 `0`。

**误解五：以为 `isChainable` 只看分区器。** 它先看 `downStreamVertex.getInEdges().size() == 1`——下游只有一个输入才可能合并。一个有两条输入的 `TwoInputStreamTask`（比如 `connect` 出来的双流算子）的主输入边永远不可链，因为合并之后两个上游得跑在同一个线程里，而 `StreamConfig` 的输入模型没法表达「这个输入来自同线程的另一个算子」。这个前置条件在 `isChainableInput` 之前，读代码时很容易漏掉。

**误解六：以为 `StreamGraph` 和 `JobGraph` 的顶点是一一对应的。** 只有在「每个算子都不可链」时才一一对应。默认 `ChainingStrategy.ALWAYS` 下，一条直线管道会被折成一个顶点。`JobGraph.getNumberOfVertices()` 与 `StreamGraph.getStreamNodes().size()` 之间没有固定关系，前者可以远小于后者。

**误解七：以为 `IntermediateDataSet` 的 ID 是随机生成的。** 它由 `new IntermediateDataSetID(jobVertexId, consumerEdge.getEdgeId().hashCode())` 拼成，两个输入都是确定性的，所以同一个 `StreamGraph` 编译两次得到完全相同的 ID。持久化数据集例外：那种情况下 ID 来自 `consumerEdge.getIntermediateDatasetIdToProduce()`，是用户在 API 层指定的。

**误解八：以为 `connect` 返回的是 `JobEdge`。** 它返回 `jobEdge.getSource()`，也就是 `IntermediateDataSet`。原因是调用方 `setVertexNonChainedOutputsConfig` 紧接着要 `.increaseNumJobEdgesToCreate()`——这个计数器在数据集上，不在边上。返回值类型是 `IntermediateDataSet`，这行类型签名值得单独记一下。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `flink-runtime/.../streaming/api/graph/StreamingJobGraphGenerator.java` | `createJobGraph` | 两个重载：静态入口与实例主流程（十二步调用序列） |
| 同上 | `setChaining` | 从源点出发、按 ID 排序后逐个开链 |
| 同上 | `createChain` | 核心递归：chainable 往下钻、nonChainable 开新链 |
| 同上 | `createJobVertex` | 链折成顶点：哈希到 `JobVertexID`、资源合并、并行度搬运 |
| 同上 | `connect` | 边折成数据集加边：改黑板、改下游输入计数、调 `connectNewDataSetAsInput` |
| 同上 | `isChainable` | 合并判据的入口：下游单输入 + `isChainableInput` |
| `flink-runtime/.../streaming/api/graph/StreamGraph.java` | `addSource` | 源点登记：`sources.add(vertexID)` |
| 同上 | `addOperator` | 按 `isStreamSource()` 选 `SourceStreamTask` 或 `OneInputStreamTask` |
| 同上 | `addEdge` | 边双向挂到两端节点的 `outEdges` / `inEdges` |
| 同上 | `getSourceIDs` | 编译的起点集合 |
| 同上 | `getJobGraph` | 本页入口，一行转调 `StreamingJobGraphGenerator.createJobGraph` |
| `flink-runtime/.../streaming/api/graph/StreamConfig.java` | `setChainStart` | 写 `IS_CHAINED_VERTEX = true` |
| 同上 | `setChainEnd` | 写 `CHAIN_END = true`，判据是无可用链出边 |
| 同上 | `setChainIndex` | 链内位置；运算符从 1 起，源占 0 |
| 同上 | `setTransitiveChainedTaskConfigs` | 把整条链上非头节点的配置挂到链头 |
| `flink-runtime/.../streaming/api/graph/util/OperatorChainInfo.java` | `addNodeToChain` | 把节点登记进链，返回 `OperatorID` |
| 同上 | `getStartNodeId` | 链头，决定顶点身份与去重键 |
| 同上 | `newChain` | 非链腿开新链时造的 `OperatorChainInfo` |
| `flink-runtime/.../runtime/jobgraph/JobGraph.java` | `addVertex` | 按 `JobVertexID` 去重登记，重复即抛 |
| 同上 | `getVertices` | `taskVertices` 的只读视图（`LinkedHashMap` 保序） |
| 同上 | `isDynamic` | 动态图开关，决定是否走并行度重设分支 |
| `flink-runtime/.../runtime/jobgraph/JobVertex.java` | `connectNewDataSetAsInput` | 一条边变两份引用：`inputs.add` 与 `dataSet.addConsumer` |
| 同上 | `getOrCreateResultDataSet` | 生产者侧按 ID 造或取数据集，顺带维护 `anyOutputBlocking` |
| 同上 | `getProducedDataSets` | 生产者视角的产物列表 |

## 参考

- [Apache Flink 官方仓库](https://github.com/apache/flink)：本文所有符号的出处。`StreamingJobGraphGenerator` 在 `flink-runtime` 模块的 `org.apache.flink.streaming.api.graph` 包下，与 `StreamGraph`、`StreamConfig`、`StreamNode`、`StreamEdge` 同包。
- [Flink 官方文档：Operators / Chaining](https://nightlies.apache.org/flink/flink-docs-stable/docs/dev/datastream/operators/overview/)：`ChainingStrategy` 的 `ALWAYS`/`NEVER`/`HEAD`/`HEAD_WITH_SOURCES` 四档语义，以及「算子链能减少序列化与线程切换」这条动机的官方表述。
- [Flink 官方文档：Execution Configuration](https://nightlies.apache.org/flink/flink-docs-stable/docs/deployment/config/)：`ExecutionConfig.PARALLELISM_DEFAULT`、`bufferTimeout`、`GlobalStreamExchangeMode` 相关的配置项，本文第九步那个 switch 的输入来源。
- [Flink 官方文档：Savepoints](https://nightlies.apache.org/flink/flink-docs-stable/docs/ops/state/savepoints/)：savepoint 靠稳定的算子 ID 定位状态，这正是本文「顶点 ID 用内容哈希」那条取舍的现实依据——哈希一变，历史 savepoint 就全部对不上位置。

## 与主核 / AI 的关系

主核里也有「把用户写的逻辑编译成可调度单元」这件事，但没有一层显式的中间图。对照这一页，五条工程启示：

1. **编译的产物要能被「只读地反查」。** `IntermediateDataSet` 存 `producer`、`JobVertex` 存 `results`、`JobEdge` 存 `source` 和 `target`——三个方向全通，所以拓扑排序、去重、UI 渲染都不需要全表扫描。给 agent 设计任何「编译产物」时，先问「下游要反查什么」，把反查指针提前放进结构里，比事后加索引便宜。
2. **合并规则要写成可逐条核对的布尔表达式，不要写成「看起来相邻就合」。** `isChainableInput` 里那四个条件每一条都对应一个具体的失败场景。规则一旦变成「启发式」，调试就从「看哪个条件不满足」退化成「猜」。
3. **ID 的可复现性要在最上游就锁死。** `IntermediateDataSetID` 由「生产者 ID + 边 ID 哈希」拼成，`JobVertexID` 由内容哈希得到，两者都不含随机量。任何一处引入 `UUID.randomUUID()`，整条恢复链就废了。让 agent 生成这类代码时，要显式要求「所有 ID 必须由确定性输入派生」。
4. **排序是为了可复现，不是为了正确。** `setChaining` 里那句 `sorted(Comparator.comparing(Map.Entry::getKey))` 对结果正确性毫无影响，但少了它，顶点顺序会随 JVM 变。凡是遍历 `HashMap` 之后要把结果写进有序结构的地方，都该显式排序——这不是洁癖，是让两次运行可比。
5. **副作用的判定函数要标出来。** `determineUndefinedResultPartitionType` 一边返回分区类型、一边改 `edge.setBufferTimeout(...)`，名字里完全看不出它会写。这类函数是后来者的陷阱。写代码时要么把副作用拆出去，要么在名字里带上动词，别让一个看起来纯的函数偷偷改状态。
