---
project: flink
feature: stream-node
title: StreamNode 的算子链合并条件
page_type: feature
schema_version: 2
refs:
  - path: flink-runtime/src/main/java/org/apache/flink/streaming/api/graph/StreamingJobGraphGenerator.java
    symbols: [isChainable, isChainableInput, areOperatorsChainable, arePartitionerAndExchangeModeChainable, isChainableSource]
  - path: flink-runtime/src/main/java/org/apache/flink/streaming/api/graph/StreamNode.java
    symbols: [isSameSlotSharingGroup, getInEdges, getOutEdges, getOperatorFactory]
  - path: flink-runtime/src/main/java/org/apache/flink/streaming/api/graph/StreamGraph.java
    symbols: [isChainingEnabled, isChainingOfOperatorsWithDifferentMaxParallelismEnabled, isDynamic]
  - path: flink-runtime/src/main/java/org/apache/flink/streaming/api/operators/ChainingStrategy.java
    symbols: [ALWAYS, NEVER, HEAD, HEAD_WITH_SOURCES]
  - path: flink-runtime/src/main/java/org/apache/flink/streaming/api/graph/StreamConfig.java
    symbols: [setChainedOutputs, setChainStart, setChainEnd, setTransitiveChainedTaskConfigs]
  - path: flink-runtime/src/main/java/org/apache/flink/streaming/runtime/tasks/OperatorChain.java
    symbols: [createOutputCollector, createOperatorChain, broadcastEvent]
---

# StreamNode 的算子链合并条件

## 先讲个场景

你写了这样一段作业：一个 Kafka 源，接一个 `map` 做字段清洗，再 `filter` 掉脏数据，然后 `keyBy` 分组、`window` 开窗、`aggregate` 求和，最后写进一个数据库。

上线之后你在 Web UI 上看拓扑图，心里冒出一个疑问：源码里明明写了六个算子，为什么拓扑图上只有三个方块？更奇怪的是，中间那个方块的名字长得像一句话，写着 `Map -> Filter`，好像两个算子被粘在一起了。

再往下想，问题会变得具体：

第一，`map` 和 `filter` 粘在一起，那数据从 `map` 出来到 `filter` 进去，中间发生过什么？有没有被序列化成字节？有没有走网络？有没有进队列？如果都没有，那是不是意味着这两段用户代码其实跑在同一个 Java 线程里，一个 for 循环里连着调了两个方法？

第二，`filter` 和 `keyBy` 之间为什么没粘上？你也没做什么特别的配置，它自己就断开了。断开的判据到底是什么？是「`keyBy` 特殊」这种一句话解释，还是一串可以逐条核对的布尔条件？

第三，为什么 `keyBy` 之后一直到 `aggregate` 又能粘回去？窗口算子明明很重，它凭什么和下游的聚合放在一个线程里？

第四，你想显式控制这件事：`disableChaining()` 和 `startNewChain()` 这两个 API 到底改了什么？它们是改了图的结构，还是只改了一个标志位，等到编译期才被读取？

这一页只回答一件事：`StreamingJobGraphGenerator` 里的 `isChainable` 与它的三个下游判定函数，凭哪些条件决定「这两个相邻的 `StreamNode` 能不能合成一个 `OperatorChain`」。这串条件一共十来条，分布在四个函数里，每一条都对应一个具体的失败场景。把它们逐条摊开之后，上面四个问题会一起有答案。

## 一句话职责

`StreamingJobGraphGenerator.isChainable` 接收一条 `StreamEdge` 和一个 `StreamGraph`，返回一个布尔值，回答「这条边的两端能不能跑在同一个 `OperatorChain` 里」；它先要求下游节点只有一个输入（`getInEdges().size() == 1`），再把判定委托给 `isChainableInput`，后者用四个与门串起全局开关（`streamGraph.isChainingEnabled()`）、槽共享组相同（`StreamNode.isSameSlotSharingGroup`）、算子层面的可链性（`areOperatorsChainable`，含链策略、并行度、`maxParallelism` 三条子判据）、以及分区器与交换模式的可链性（`arePartitionerAndExchangeModeChainable`，只放行 `ForwardPartitioner` 与动态图专用的 `ForwardForConsecutiveHashPartitioner`），最后排除同一输入位被复用的 union 场景；判定结果在 `createChain` 里被用来把出边分成 `chainableOutputs` 与 `nonChainableOutputs` 两堆，前者写进 `StreamConfig.setChainedOutputs`（运行期变成 `ChainingOutput` 直调），后者留给跨链的 `IntermediateDataSet`。

## 机制是什么

### 它解决什么

一个问题：**两个相邻的算子，能不能省掉中间那次序列化与线程切换。**

不合并的代价是具体的。`map` 产出的每条记录都要经过 `TypeSerializer` 序列化进 `MemorySegment`、进 `ResultPartition` 的缓冲、被下游 `InputGate` 读出、再反序列化回对象。对于一个只做加一的函数，这条路径上的开销可能比计算本身高一个数量级。

合并的收益同样具体：`map` 的 `Output` 实现变成 `ChainingOutput`，它的 `collect` 方法直接把 `StreamRecord` 交给下游算子的 `Input`（`pushToOperator` 里调 `recordProcessor.accept`），中间既没有序列化，也没有队列，更没有线程切换——两个算子在同一个 `StreamTask` 的 `processInput` 调用栈里依次执行。

但合并不是无条件的。有三类东西会因为合并而出错：

- **并行度不同的两个算子**。合并意味着同一个 task 里两段代码的输入输出是一对一的，如果上游并行度是 2、下游并行度是 4，合并之后那 2 个 task 没法覆盖 4 个下游实例的位置映射，语义直接崩。
- **会重分区的两个算子**。`keyBy` 之后必须按 key 的哈希把数据发到不同下游实例，这是一次真正的 shuffle，不可能在同线程里完成。合并的前提是「数据不换实例」，也就是 forward。
- **链策略声明了不能合的两个算子**。有些算子自己知道自己不能和邻居共享线程——比如 sink 的实现可能阻塞、可能做长事务，和上游挤一个线程会把整条链拖住。`ChainingStrategy` 就是给算子作者留的否决权。

所以 `isChainable` 的本质是一组**否决条件**：默认偏向合并，任何一条否决条件命中就断开，全部通过才合并。

### 它不解决什么

四条边界，都是读这段代码时最容易高估它的地方。

- **不决定链的编号与顶点身份**。`isChainable` 只回答「这条边连不连」，链从哪个节点起头、`chainIndex` 是几、顶点用哪个哈希，都是 `createChain` 与 `createJobVertex` 的事。同一个 `isChainable` 还被 `StreamGraphHasherV2` 用来算哈希（`generateDeterministicHash` 里对每条可链出边多喂一个 `generateNodeLocalHash`），所以它影响的不只是拓扑形状，还有 `JobVertexID` 的取值。
- **不做「三个以上算子」的整体判定**。它只看一条边、两个端点。一条链能不能拉长到五个算子，是递归调用一层层叠出来的结果，不是某处有个「链长度上限」的判断。
- **不看数据分布、不看负载**。判据全是静态属性：策略枚举、并行度整数、分区器类型、槽共享组字符串。没有一处读运行时指标。这意味着链的划分在作业提交前就钉死了，运行期反压不能靠拆链缓解。
- **不负责把结果写进配置**。`isChainable` 是纯函数（除了 `getHeadOperator` 会往 `StreamGraph` 的 head operator 缓存里写），写配置发生在 `createChain` 里：`setOperatorChainedOutputsConfig` 调 `config.setChainedOutputs(chainableOutputs)`，`setChainStart` / `setChainEnd` / `setChainIndex` 各自写一个 `ConfigOption`。

### 上下游是谁

- **上游**：`createChain` 遍历当前节点的 `getOutEdges()`，对每条边调 `isChainable(outEdge, streamGraph)`，按返回值分堆。同一次编译里 `buildChainedInputsAndGetHeadInputs` 还会对每个源点调 `isChainableSource`。
- **下游**：`isChainable` 的结论落到两个地方。可链的出边进 `StreamConfig` 的 `chainedOutputs`，运行期被 `OperatorChain.createOutputCollector` 读出来，递归造 `ChainingOutput`（或开了对象重用时造 `CopyingChainingOutput`）；不可链的出边走 `mayReuseNonChainedOutputs` 与 `connect`，变成跨顶点的 `IntermediateDataSet` 加 `JobEdge`。
- **邻居**：`ChainingStrategy` 枚举是这套判定的输入契约。`StreamOperatorFactory.getChainingStrategy()` 返回它，`SingleOutputStreamOperator.disableChaining()` 把它设成 `NEVER`、`startNewChain()` 设成 `HEAD`，`DataStreamSink.disableChaining()` 也在 transformation 上设 `NEVER`。

<figure class="wiki-viz" data-viz="flink-chain-gate" data-kind="flow-chart" data-title="六道判定闸门：从一条 StreamEdge 到 chainable 或 nonChainable，每一道都对应一个具体的断开理由"></figure>

## 数据结构长什么样

### 判定用到的字段：StreamNode 一侧

`isChainable` 读的字段不多，但每一个都决定一条判据。

| 字段或方法 | 类型 | 被哪个判定读 | 语义 |
|---|---|---|---|
| `inEdges` | `List<StreamEdge>` | `isChainable` | 长度必须为 1；两条入边意味着多输入算子，链内表达不了 |
| `outEdges` | `List<StreamEdge>` | `isChainableSource`、`createChain` | 源点必须恰好一条出边才可能被链入下游 |
| `operatorFactory` | `StreamOperatorFactory<?>` | `areOperatorsChainable` | 为 `null` 直接判不可链；否则取 `getChainingStrategy()` |
| `parallelism` | `int` | `areOperatorsChainable` | 默认值 `ExecutionConfig.PARALLELISM_DEFAULT`，即 `-1` |
| `maxParallelism` | `int` | `areOperatorsChainable` | 默认受全局开关豁免，见后文 |
| `slotSharingGroup` | `String`（可空） | `isSameSlotSharingGroup` | 两个都为 `null` 也算相同 |

`isSameSlotSharingGroup` 的实现值得单独看一眼，它把「都没设置」也算成相同：

```java
public boolean isSameSlotSharingGroup(StreamNode downstreamVertex) {
    return (slotSharingGroup == null && downstreamVertex.slotSharingGroup == null)
            || (slotSharingGroup != null
                    && slotSharingGroup.equals(downstreamVertex.slotSharingGroup));
}
```

这个写法把「未指定」当成一个隐式的同名组。所以默认情况下槽共享组这一条永远通过，只有用户显式给上下游指定了不同的组名时才会断开。

### 判定用到的字段：StreamEdge 一侧

| 字段或方法 | 类型 | 用途 |
|---|---|---|
| `partitioner` | `StreamPartitioner<?>` | `arePartitionerAndExchangeModeChainable` 的主判据，只认两种具体子类 |
| `exchangeMode` | `StreamExchangeMode` | 与分区器联合判定；`BATCH` 会把 `ForwardPartitioner` 也否决 |
| `typeNumber` | `int` | union 检测：同一输入位出现两次即断开 |
| `outputTag` | `OutputTag` | 不参与合并判定，但决定链内输出是否需要按 tag 过滤 |
| `bufferTimeout` | `long` | 不参与合并判定；合并之后这条边根本不产生缓冲 |

`exchangeMode` 的取值来自 `StreamExchangeMode`：`PIPELINED`、`BATCH`、`HYBRID_FULL`、`HYBRID_SELECTIVE`、`UNDEFINED`。注意判定里只显式比较了 `BATCH` 一个值——`arePartitionerAndExchangeModeChainable` 写的是 `exchangeMode != StreamExchangeMode.BATCH`，也就是说 `HYBRID_*` 与 `UNDEFINED` 在这一条上都是放行的。这是有意的：混合交换模式与流水线一样允许下游在线消费，只有批模式要求上游先写完。

### 判定结论落到哪里：StreamConfig 的几个键

`isChainable` 本身不写任何东西，结论经由 `createChain` 落进 `StreamConfig`。这几个键是理解「合并之后运行时凭什么能直调」的关键。

| `StreamConfig` 方法 | 底层键 | 运行期谁读 |
|---|---|---|
| `setChainedOutputs` | `chainedOutputs` | `OperatorChain.createOutputCollector` |
| `setChainStart` | `isChainedSubtask` | `StreamTask` 判断这是链头 |
| `setChainEnd` | `chainEnd` | 标记链尾，判据是「没有可链出边」 |
| `setChainIndex` | `chainIndex` | 链内位置，运算符从 1 起、源占 0 |
| `setTransitiveChainedTaskConfigs` | `chainedTaskConfig_` 前缀 | `getTransitiveChainedTaskConfigsWithSelf` |

`setTransitiveChainedTaskConfigs` 的实现很轻：它没有立刻序列化，只是把每个链内配置的 `getSerializationFuture()` 登记进 `chainedTaskFutures`，真正的序列化在 `triggerSerializationAndReturnFuture` 里等所有 future 齐了再一次性写进 `chainedTaskConfig_` 键。所以「合并」这件事在内存里是一棵 `Map<Integer, StreamConfig>`，在配置里是一段序列化字节。

还有两个「看起来该参与判定、实际没参与」的字段值得单独点出来，因为它们经常被当成合并条件写进二手资料。

第一个是 `bufferTimeout`。它挂在 `StreamEdge` 上，也在 `StreamNode` 上有一份（`StreamEdge` 的构造会从源点 `getBufferTimeout()` 取默认值），但 `isChainable` 的整条判定路径一次都没读它。原因是合并之后这条边根本不产生 `ResultPartition`、也就不存在「攒多久再发」的问题——记录直接进下游算子的 `processElement`。`bufferTimeout` 只在跨链边上有意义，写入 `NonChainedOutput` 之后交给 `RecordWriterOutput`。

第二个是 `outputTag`。它同样在 `isChainable` 里不被读，但在两个地方起作用：`setOperatorChainedOutputsConfig` 会为每条带 tag 的可链出边单独写一份侧输出序列化器（`config.setTypeSerializerSideOut`），运行期 `ChainingOutput.collect(outputTag, record)` 用 `OutputTag.isResponsibleFor` 过滤掉不属于自己这一路的记录。也就是说侧输出在链内是靠「每个 tag 一条 `ChainingOutput`、各自过滤」来实现的，不是靠一条边传多个 tag。

`chainIndex` 的 0 与 1 之分容易读错：`createSourceChainInfo` 里明写 `operatorConfig.setChainIndex(0)` 并注释 `sources are always first`，而 `setChaining` 与 `createChain` 的非链腿都传 `1` 并注释「operators start at position 1 because 0 is for chained source inputs」。一个没有被链入源的链，链头 `chainIndex` 就是 1。

<figure class="wiki-viz" data-viz="flink-chain-struct" data-kind="struct-layout" data-title="OperatorChain 的字段布局：链头链尾两种 wrapper、流输出数组、以及 chainedConfigs 与 recordWriter 的归属关系"></figure>

## 怎么实现的

### 第一道：入口只问一件事——下游有几个输入

`isChainable` 有两个重载，两参数版本只是给 `false` 补一个默认值：

```java
public static boolean isChainable(StreamEdge edge, StreamGraph streamGraph) {
    return isChainable(edge, streamGraph, false);
}

public static boolean isChainable(
        StreamEdge edge, StreamGraph streamGraph, boolean allowChainWithDefaultParallelism) {
    StreamNode downStreamVertex = streamGraph.getTargetVertex(edge);

    return downStreamVertex.getInEdges().size() == 1
            && isChainableInput(edge, streamGraph, allowChainWithDefaultParallelism);
}
```

`getInEdges().size() == 1` 这一个条件排在所有条件之前，含义是「下游只能是单输入算子」。一个 `TwoInputStreamTask`（`connect` 出来的双流算子、`union` 出来的多流算子）永远过不了这一关，哪怕它的某一条输入边分区器是 forward、并行度也一致。

理由是结构性的：合并之后两个上游必须跑在同一个线程里，而 `StreamConfig` 的输入模型是按 `SourceInputConfig` 与网络输入编号描述的，表达不了「这个输入来自同线程的另一个算子」。所以这一条不是保守，而是当前链内输入模型的硬边界。

`allowChainWithDefaultParallelism` 这个参数值得单独说。它在 `createChain` 的调用链里永远是 `false`，唯一传 `true` 的地方是 `DefaultStreamGraphContext.canConvertToForwardPartitioner`：

```java
if (targetEdge.getPartitioner() instanceof ForwardForUnspecifiedPartitioner) {
    return !frozenNodeToStartNodeMap.containsKey(sourceNodeId)
            && StreamingJobGraphGenerator.isChainable(targetEdge, streamGraph, true)
            && canTargetMergeIntoSourceForwardGroup(...);
}
```

也就是说，这个宽松模式是**动态图在生成阶段做 forward 组归并时的预判**，不是常规编译路径。常规编译必须并行度严格相等。

### 第二道：全局开关与槽共享组

进入 `isChainableInput` 之后，第一个 if 把四件事串成一个与门：

```java
if (!(streamGraph.isChainingEnabled()
        && upStreamVertex.isSameSlotSharingGroup(downStreamVertex)
        && areOperatorsChainable(
                upStreamVertex, downStreamVertex, streamGraph, allowChainWithDefaultParallelism)
        && arePartitionerAndExchangeModeChainable(
                edge.getPartitioner(), edge.getExchangeMode(), streamGraph.isDynamic()))) {
    return false;
}
```

`isChainingEnabled` 读的是 `jobConfiguration.get(PipelineOptions.OPERATOR_CHAINING)`，对应配置键 `pipeline.operator-chaining.enabled`，默认 `true`。关掉它就是全局禁止合并——所有边都变成跨链边，图退化成「一个算子一个顶点」。

注意这个开关读的是 `StreamGraph.jobConfiguration`，不是 `ExecutionConfig`，也不是环境变量。所以它能在提交时通过作业配置覆盖，不需要改代码。

`isSameSlotSharingGroup` 是硬条件，但它几乎总为真：默认两个节点的 `slotSharingGroup` 都是 `null`，`null == null` 判为相同。只有用户对某个算子单独调了 `.slotSharingGroup("x")` 而上游没调（或调了别的名字）时，这一条才会拦下合并。这条判据的存在理由是资源语义：同一个 `OperatorChain` 必须整体部署在同一个 slot 里，如果两个算子声明了不同的槽共享组，它们本来就不保证同槽，谈何同线程。

### 第三道：算子工厂与链策略的四档语义

`areOperatorsChainable` 是这一页最长的一个函数，它把算子层面的否决条件全部收在一起。开头两句是空值防护：

```java
StreamOperatorFactory<?> upStreamOperator = upStreamVertex.getOperatorFactory();
StreamOperatorFactory<?> downStreamOperator = downStreamVertex.getOperatorFactory();
if (downStreamOperator == null || upStreamOperator == null) {
    return false;
}
```

`operatorFactory` 为 `null` 的节点在正常路径里不该出现（`StreamGraph.addOperator` 一定带一个工厂），但迭代头尾那种反馈边上的节点确实可以没有算子，所以这里老老实实兜住。

紧接着是一条很容易漏掉的特殊规则：

```java
if (downStreamOperator instanceof YieldingOperatorFactory
        && getHeadOperator(upStreamVertex, streamGraph).isLegacySource()) {
    return false;
}
```

`YieldingOperatorFactory` 是「会让出线程」的算子（异步 I/O、异步等待这类），它需要在记录之间把线程交还给 mailbox 去处理回调。老式 source（`isLegacySource()` 为真的工厂）在同一个线程里跑一个不停产的循环，它不会给下游让出机会，于是让出语义失效。所以这一对组合被显式禁止。

`getHeadOperator` 本身是一次回溯：它沿 `inEdges` 往上走，只要「上游只有一个输入且那条边可链」就继续往上，直到遇到链头，然后把链头的工厂缓存进 `StreamGraph` 的 head operator 缓存（`cacheHeadOperatorForNode`）。这里出现了一个有意思的递归依赖——`getHeadOperator` 内部调 `isChainable`，而 `isChainable` 又可能调 `areOperatorsChainable` 再调 `getHeadOperator`。之所以不会无限递归，是因为回溯只在上游可链时继续，链长有限。

然后是两段 `switch`，它们把四档 `ChainingStrategy` 的语义摊开：

```java
switch (upStreamOperator.getChainingStrategy()) {
    case NEVER: isChainable = false; break;
    case ALWAYS:
    case HEAD:
    case HEAD_WITH_SOURCES: isChainable = true; break;
    default: throw new RuntimeException(...);
}

switch (downStreamOperator.getChainingStrategy()) {
    case NEVER:
    case HEAD: isChainable = false; break;
    case ALWAYS: break;
    case HEAD_WITH_SOURCES:
        isChainable &= (upStreamOperator instanceof SourceOperatorFactory);
        break;
    default: throw new RuntimeException(...);
}
```

四档的语义可以被完整地读成两句话：

- **上游**：只有 `NEVER` 否决「被下游接上」，其余三档都允许。上游的 `HEAD` 与 `HEAD_WITH_SOURCES` 说的是「我不接上游」，不影响我接下游。
- **下游**：`NEVER` 与 `HEAD` 都否决（`HEAD` 说的是「我要站在链头」，那自然不能有上游），`ALWAYS` 完全不管，`HEAD_WITH_SOURCES` 只在「上游恰好是源算子工厂」时放行。

`HEAD_WITH_SOURCES` 这一档是为多输入算子准备的。`ChainingStrategy` 的注释写得很直白：它让多输入算子能把多个源链进同一个 task。真实用到它的地方在 Table 层——`BatchExecMultipleInput` 把 multiple input transform 的策略设成 `HEAD_WITH_SOURCES`，`StreamExecProcessTableFunction` 也这么设，配合 `isChainableSource` 把多个源塞进同一个算子。

两个 `switch` 都带 `default: throw`，这不是防御性编程的洁癖：枚举加值时如果忘了在这里处理，编译期不会报错，运行期会静默地少判一条。用 `switch` 而不是 `if` 是为了让「不写 default 就编译不过」这条约束生效。

### 第四道：并行度与 maxParallelism

策略判完，接着是并行度：

```java
if (allowChainWithDefaultParallelism) {
    isChainable &=
            (upStreamVertex.getParallelism() == downStreamVertex.getParallelism()
                    || upStreamVertex.getParallelism() == ExecutionConfig.PARALLELISM_DEFAULT
                    || downStreamVertex.getParallelism() == ExecutionConfig.PARALLELISM_DEFAULT);
} else {
    isChainable &= upStreamVertex.getParallelism() == downStreamVertex.getParallelism();
}
```

`ExecutionConfig.PARALLELISM_DEFAULT` 是 `-1`。常规路径（`false` 分支）要求整数相等；宽松路径允许任意一侧是 `-1`，因为动态图此时还不知道最终并行度，先合上、等 `setVertexParallelismsForDynamicGraphIfNecessary` 再统一。

再往下是 `maxParallelism`，这一条藏了个反直觉的默认值：

```java
if (!streamGraph.isChainingOfOperatorsWithDifferentMaxParallelismEnabled()) {
    isChainable &=
            upStreamVertex.getMaxParallelism() == downStreamVertex.getMaxParallelism();
}
```

`isChainingOfOperatorsWithDifferentMaxParallelismEnabled` 读配置键 `pipeline.operator-chaining.chain-operators-with-different-max-parallelism`，**默认值是 `true`**。也就是说默认情况下这条判据**完全不生效**——`maxParallelism` 不同的算子照样可以合并。配置项的描述解释了为什么默认放开：卡住这一条会妨碍使用 `AdaptiveScheduler` 时的 rescale。

这一点值得反复强调，因为它和很多二手资料的描述相反。`maxParallelism` 相等不是默认的合并条件，它只在把那个配置显式关成 `false` 之后才成为条件。默认条件下真正卡并行度的只有 `parallelism` 这一条。

### 第五道：分区器与交换模式的联合判定

`arePartitionerAndExchangeModeChainable` 只有三个分支：

```java
if (partitioner instanceof ForwardForConsecutiveHashPartitioner) {
    checkState(isDynamicGraph);
    return true;
} else if ((partitioner instanceof ForwardPartitioner)
        && exchangeMode != StreamExchangeMode.BATCH) {
    return true;
} else {
    return false;
}
```

三件事要分开读。

**第一，判据是「具体子类」而不是 `isPointwise()`。** 这里用的是 `instanceof ForwardPartitioner`，`ForwardPartitioner.isPointwise()` 确实返回 `true`，但 `RescalePartitioner` 这类点对点分区器不会被放行。合并的语义要求是一对一，而 `RescalePartitioner` 是「上游第 i 个给下游第 i mod n 个」的重新映射，并行度不同时才用，本来也过不了并行度那条。

**第二，`BATCH` 交换模式会把 `ForwardPartitioner` 也否决。** 批模式下即使分区器是 forward，上下游也被要求按阶段分离执行，合并等于把两个阶段塞进一个 task，破坏了批的调度语义。这也解释了为什么同一个图在流模式和批模式下链的划分可能不同。

**第三，`ForwardForConsecutiveHashPartitioner` 是动态图的专用产物。** 它继承自 `ForwardPartitioner`，语义是「连续两个 hash 分区之间的 forward 中转」，只在动态图里出现，所以带一句 `checkState(isDynamicGraph)`。静态图里如果遇到它，那是用法错误，直接抛。

值得对照的是 `tryConvertPartitionerForDynamicGraph`：`createChain` 在写完算子配置之前会调它，把可链边上的 `ForwardForConsecutiveHashPartitioner` 与 `ForwardForUnspecifiedPartitioner` 都换成真正的 `ForwardPartitioner`，把不可链边上的这两种换成各自的哈希分区器或 `RescalePartitioner`。换句话说，这两种「过渡态分区器」在 `JobGraph` 里不会留下痕迹，它们只在判定阶段有意义。

### 第六道：union 检测

四道与门都过了，还有最后一个循环：

```java
for (StreamEdge inEdge : downStreamVertex.getInEdges()) {
    if (inEdge != edge && inEdge.getTypeNumber() == edge.getTypeNumber()) {
        return false;
    }
}
```

注释写的是「check that we do not have a union operation, because unions currently only work through the network/byte-channel stack」。判据不是「有几条入边」（那条已经在 `isChainable` 里查过 `size() == 1` 了），而是「有没有另一条边占了同一个输入位」。

这里的 `typeNumber` 不是边的全局编号，而是「这条边喂给下游的第几个输入」。同一个输入位被两条边占，就是 `union` 的形态，而 union 目前只能走字节通道，链内表达不了。注意这个循环是**冗余但必要**的：`size() == 1` 已经能挡住绝大多数情况，但 `isChainableSource` 走的是 `isChainableInput` 而非 `isChainable`，不经过那个 `size()` 检查，所以 union 检测必须放在 `isChainableInput` 里才对两条入口都生效。

### 第七道：源点能不能被链进去

源点有一条自己的判定路径，因为源不是在「上游边」上被判断的，而是在「它作为链头还是链内一格」上被判断：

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

三个前置条件：工厂非空、工厂是 `SourceOperatorFactory`、源点恰好一条出边。然后是关键的一条——**下游的链策略必须严格等于 `HEAD_WITH_SOURCES`**，`ALWAYS` 不算。

这一点常被读错。`ALWAYS` 的下游确实愿意接上游，但它没声明「我要把源拉进来」；把源塞进链内需要下游算子自己支持多输入源的模型，只有声明了 `HEAD_WITH_SOURCES` 的算子才有这套模型。源码里那句 `targetChainingStrategy == ChainingStrategy.HEAD_WITH_SOURCES` 用的是 `==` 而不是「至少能链头」这类宽松比较，就是要强调「精确匹配」。

通过之后走 `createSourceChainInfo`：以**源点的下游**为键建（或取）`OperatorChainInfo`，给源点单独造一个 `StreamConfig`、`setChainIndex(0)`、`addChainedSource(sourceNode, new ChainedSourceInfo(operatorConfig, inputConfig))`，并把源算子的 coordinator provider 挂到链上。此时源点没有被登记成 `JobVertex`，它只是链里编号为 0 的一格。

### 第八道：结论怎么变成运行期的直调

判定为可链的边进了 `chainableOutputs`，`createChain` 随后做两件事。第一件是把它们写进配置：

```java
setOperatorChainedOutputsConfig(config, chainableOutputs, jobVertexBuildContext);
```

这个函数先给带 `outputTag` 的边写侧输出序列化器，最后一句是 `config.setChainedOutputs(chainableOutputs)`。第二件是 `if (chainableOutputs.isEmpty()) { config.setChainEnd(); }`——链尾的判据是「没有可链出边」，不是「没有出边」。一个有五条出边、五条全不可链的算子照样是链尾。

运行期由 `OperatorChain` 的构造反过来还原这棵树。它先取全部链内配置：

```java
Map<Integer, StreamConfig> chainedConfigs =
        configuration.getTransitiveChainedTaskConfigsWithSelf(userCodeClassloader);
```

`getTransitiveChainedTaskConfigsWithSelf` 是 `getTransitiveChainedTaskConfigs` 加一句 `chainedTaskConfigs.put(getVertexID(), this)`——把自己也塞进 map，于是链头与链内所有节点在同一个 map 里。然后 `createOutputCollector` 为当前算子造输出：

```java
for (NonChainedOutput streamOutput : operatorConfig.getOperatorNonChainedOutputs(userCodeClassloader)) {
    RecordWriterOutput<T> recordWriterOutput =
            (RecordWriterOutput<T>) recordWriterOutputs.get(streamOutput.getDataSetId());
    allOutputs.add(recordWriterOutput);
}

for (StreamEdge outputEdge : operatorConfig.getChainedOutputs(userCodeClassloader)) {
    int outputId = outputEdge.getTargetId();
    StreamConfig chainedOpConfig = chainedConfigs.get(outputId);
    WatermarkGaugeExposingOutput<StreamRecord<T>> output =
            createOperatorChain(containingTask, operatorConfig, chainedOpConfig, ...);
    allOutputs.add((OutputWithChainingCheck) output);
}
```

两个循环的分工就是「跨链」与「链内」的分工：前者按 `NonChainedOutput` 的 `dataSetId` 从 `recordWriterOutputs` 里取现成的 `RecordWriterOutput`（真正碰网络的那一个），后者按 `StreamEdge.getTargetId()` 从 `chainedConfigs` 里取下游配置，递归造一条链内的 `ChainingOutput`。

`ChainingOutput` 的 `pushToOperator` 就是这个机制的全部收益所在：

```java
protected <X> void pushToOperator(StreamRecord<X> record) {
    StreamRecord<T> castRecord = (StreamRecord<T>) record;
    numRecordsOut.inc();
    numRecordsIn.inc();
    recordProcessor.accept(castRecord);
}
```

没有序列化，没有缓冲，没有队列。计量靠两个 `Counter`，转发靠一个 `ThrowingConsumer`（由 `RecordProcessorUtils.getRecordProcessor(input)` 造出来，对单输入算子是 `input.processElement`，对多输入是 `processElement1` / `processElement2`）。

开了对象重用时换成 `CopyingChainingOutput`，`pushToOperator` 多一次拷贝：

```java
StreamRecord<T> copy = castRecord.copy(serializer.copy(castRecord.getValue()));
recordProcessor.accept(copy);
```

这里的 `serializer` 是上游的**输出**序列化器（`sourceInputConfig.getTypeSerializerOut`）。它被用来做一次深拷贝，而不是写进字节缓冲——这是「对象重用」与「链内直调」两个优化之间的必要妥协：直调会把同一个对象引用传给下游，下游若缓存了这个引用，上游复用它就会串数据。

当一个算子的输出目的地多于一个时（多条可链出边 + 若干跨链边），`createOutputCollector` 会造 `BroadcastingOutputCollector` 或 `CopyingBroadcastingOutputCollector` 把多个 `allOutputs` 打包。这里有一句注释值得读：链式输出不拷贝时，广播输出必须拷贝，否则多路直调会互相污染。

### 第九道：这套判定对哈希与 savepoint 的连带影响

`isChainable` 不只被 `createChain` 用。`StreamGraphHasherV2.generateDeterministicHash` 里也调它：

```java
for (StreamEdge outEdge : node.getOutEdges()) {
    if (isChainable(outEdge, isChainingEnabled, streamGraph)) {
        generateNodeLocalHash(hasher, hashes.size());
    }
}
```

每有一条可链出边，就多喂一个 `hashes.size()` 进哈希。含义是：链的形状进哈希输入。于是「把 `filter` 改成 `disableChaining()`」这种改动会改变下游所有节点的 `JobVertexID`，历史 savepoint 全部对不上。

这一条把「合并条件」这件事的代价说清楚了：它不是一个纯性能开关，而是一个会改变顶点身份的结构性决定。改链策略等于改拓扑身份，和改拓扑本身一样有恢复风险。

<figure class="wiki-viz" data-viz="flink-chain-wiring" data-kind="graph-relate" data-title="链内每个算子持有什么：只有链尾的输出连到 RecordWriterOutput，中间算子只持有指向下一个算子的 ChainingOutput"></figure>

## 一次操作里数据怎么变

拿一条四节点链走一遍：`Source`(并行 2) → `Map`(并行 2) → 经 `keyBy` 后的 `WindowOperator`(并行 4) → `Sink`(并行 4)。假设 sink 没调 `disableChaining()`。

| 步 | 判定对象 | 读到的值 | 结论 |
|---|---|---|---|
| 0 | `源 → Map` 这条边 | 下游 `inEdges.size() == 1` | 过第一道 |
| 1 | 同上 | `isChainingEnabled()` 为 `true` | 过全局开关 |
| 2 | 同上 | 两者 `slotSharingGroup` 都是 `null` | 过槽共享组 |
| 3 | 同上 | 上游策略 `HEAD`、下游 `ALWAYS` | 过链策略 |
| 4 | 同上 | 并行度都是 2 | 过并行度 |
| 5 | 同上 | `maxParallelism` 都相同（且开关默认放行） | 过 |
| 6 | 同上 | 分区器 `ForwardPartitioner`、交换模式 `UNDEFINED` | 过分区器判定 |
| 7 | 同上 | `typeNumber` 唯一 | 过 union 检测，判为可链 |
| 8 | `isChainableSource(源)` | 下游 `Map` 策略是 `ALWAYS` 而非 `HEAD_WITH_SOURCES` | 假，源自成链头 |
| 9 | `Map` → `WindowOperator` 这条边 | 分区器是 `HashPartitioner` | 分区器判定失败，判为不可链 |
| 10 | `WindowOperator` → `Sink` 这条边 | 并行度都是 4、`ForwardPartitioner` | 判为可链 |
| 11 | 写配置 | `Map` 的 `StreamConfig` 得到 `chainedOutputs` 空、`chainEnd` 为真 | `Map` 是链尾 |
| 12 | 写配置 | `WindowOperator` 的 `StreamConfig` 得到 `chainedOutputs` 含一条边 | 链内还有一格 |
| 13 | 写配置 | `Sink` 的 `StreamConfig` 得到 `chainEnd` 为真 | `Sink` 是链尾 |
| 14 | 运行期 | `Map` 的 `getOperatorNonChainedOutputs` 有一条 | 造一个 `RecordWriterOutput` |
| 15 | 运行期 | `WindowOperator` 的 `getChainedOutputs` 有一条 | 造一个 `ChainingOutput` 指向 `Sink` |

四点值得留意。

**第一，源点在这一轮里没被判成可链，但链并没有因此断在上游。** `Map` 的入边是 `源 → Map`，这条边可链，于是 `Map` 被递归进 `源` 的那条链。`isChainableSource` 判的是完全不同的一件事：源能不能被塞进**下游**那条链里当第 0 格。两者互不替代。

**第二，`Map → Window` 断开的原因只有一条——分区器。** 并行度也不同（2 与 4），但在 `areOperatorsChainable` 里并行度那一关根本轮不到判，因为 `arePartitionerAndExchangeModeChainable` 在同一个与门里，任一条为假整个表达式就短路。调试时按「哪一条先失败」的顺序看会更省时间：入边数、全局开关、槽共享组、算子链策略、并行度、maxParallelism、分区器、union。

**第三，链尾与「没有出边」是两件不同的事。** `Map` 有一条出边且被判为不可链，`chainableOutputs.isEmpty()` 为真，于是它是链尾。`Sink` 是真的没有出边，也是链尾。同一个标志位覆盖了两种形态。

**第四，运行时还原靠的是 `targetId`，不是边对象本身。** `createOperatorChain` 里 `chainedConfigs.get(outputId)` 用的是 `outputEdge.getTargetId()`（int），因为序列化之后的 `StreamEdge` 与 `StreamConfig` 之间只剩这个整数关联。这也是为什么 `StreamNode.id` 必须在整个编译过程里保持不变——它同时是链内索引与哈希输入的一部分。

## 关键取舍

### 取舍一：合并判据全是静态属性，不看运行期状态

代价是**链的划分不可撤销**。`isChainable` 只看链策略、并行度、分区器类型、槽共享组这四类编译期信息，一条运行期指标都不读。于是作业跑起来之后，如果某条链里 `map` 拖慢了 `keyBy`，Flink 没法把这条链拆开单独调度——链已经在 `JobGraph` 里焊死，只能整链重启或整体调并行度。

换成运行期动态合并会怎样：task 启动时再协商「和哪个上游合一个线程」。好处是反压时能精细拆链，代价是两点。一是启动协议复杂化：两个 task 要先协商合不合、谁做链头、状态怎么摆、barrier 从谁发。二是 savepoint 语义被破坏：链划分一变，`JobVertexID` 与 `OperatorID` 到链内位置的映射就变了，恢复时要额外记录「上次的链划分」。**用拓扑的静态性换掉运行期的协商成本**，在流处理场景里这笔交易划算，因为稳定拓扑本来就是常态。

### 取舍二：`maxParallelism` 默认不参与判定

代价是**链内可能混入上限不同的算子**。默认 `pipeline.operator-chaining.chain-operators-with-different-max-parallelism` 为 `true`，那条 `isChainable &= upStreamVertex.getMaxParallelism() == downStreamVertex.getMaxParallelism()` 根本不执行。于是一个 `maxParallelism` 为 128 的算子可以和 `maxParallelism` 为 32768 的算子同链。

为什么值得？因为这条判据会妨碍 `AdaptiveScheduler` 的 rescale。`maxParallelism` 决定 key group 数量，两个上限不同的算子合并之后，整条链的扩容上界被较小的那个压住；但如果因此拒绝合并，默认场景下几乎所有跨算子的 `maxParallelism` 都会不同（很多算子不显式设），链会被切得极碎，直调收益全部丢掉。**用「放宽扩容上界」换掉「保住默认合并率」**，然后在需要严格约束时给一个配置开关退回旧行为。这是典型的「默认值服务于常见路径」的取舍。

### 取舍三：并行度必须严格相等，只在动态图归并时例外

代价是**调整并行度会切断链**。常规路径里 `upStreamVertex.getParallelism() == downStreamVertex.getParallelism()` 是精确相等，`-1` 也不放过（只在 `allowChainWithDefaultParallelism` 为真时才放行 `-1`）。这意味着「给 `map` 单独设成并行度 4、其余保持 2」这种调优会立刻把 `map` 从链里踢出去，而且不会给出任何提示。

为什么不放宽？因为链内直调是一对一的位置映射：第 i 个上游 task 的输出直接给第 i 个下游算子实例。并行度不同就没有这个映射，硬合只能引入一次隐式的 rescale，那就等于在链内偷偷做网络传输，收益为零而语义复杂化。**用「并行度必须一致」这条硬约束换掉「链内隐式重分区」的复杂度**。真正的例外留给动态图：那里并行度还没定，先合上、等 `setVertexParallelismsForDynamicGraphIfNecessary` 统一，所以专门开了一个 `allowChainWithDefaultParallelism` 参数。

### 取舍四：链策略是算子作者的单方面否决权

代价是**下游无从得知自己会被谁接上**。`ChainingStrategy` 的四档语义是单向的：`NEVER` 等于「我谁都不接」，`HEAD` 等于「我不接上游但下游可以接我」，`ALWAYS` 等于随便，`HEAD_WITH_SOURCES` 等于「我要链头，但源可以进来」。上游或下游的任何一方声明 `NEVER`，合并就失败，另一方没有申诉渠道。

这套单向否决的好处是简单：判定只看两个端点的策略，不需要「链」这个对象参与协商。代价是有些本该能合的组合合不上——比如一个 `NEVER` 的算子两侧都无法合并，即使它的实际行为完全允许。**用「局部否决、无全局协商」换掉「链级最优划分」**，这是所有静态判定方案的共同代价。

## 边界与常见误解

**误解一：以为 `maxParallelism` 相等是默认的合并条件。** 默认不是。`isChainingOfOperatorsWithDifferentMaxParallelismEnabled` 读的配置项默认值为 `true`，那一条 `isChainable &=` 只在配置被显式关成 `false` 时才执行。默认条件下真正卡并行度的只有 `parallelism` 严格相等这一条。

**误解二：以为判据是 `partitioner.isPointwise()`。** 不是。`arePartitionerAndExchangeModeChainable` 用的是 `instanceof ForwardPartitioner`，`RescalePartitioner` 的 `isPointwise()` 也为真但不会被放行。原因是合并要求一对一，而 `RescalePartitioner` 是取模重映射，并行度不同时才用，本来就过不了并行度那一关。

**误解三：以为 `HEAD_WITH_SOURCES` 只是 `HEAD` 的别名。** 两者的差别在 `isChainableSource` 里是硬性的：`targetChainingStrategy == ChainingStrategy.HEAD_WITH_SOURCES` 用的是精确相等，下游声明 `ALWAYS` 或 `HEAD` 都不会把源拉进链内。`HEAD_WITH_SOURCES` 的存在意义是给多输入算子一个声明「我支持把多个源塞进我的 task」的方式。

**误解四：以为 `isChainable` 只看一条边。** 它还看下游节点的入边数量与入边上的 `typeNumber`。前一个检查在 `isChainable` 里，后一个在 `isChainableInput` 里，两个都必须过。后者是为 union 准备的——同一个输入位被两条边占用，必然要走字节通道。

**误解五：以为链尾就是「没有出边的算子」。** 判据是 `chainableOutputs.isEmpty()`。一个有五条出边的算子，只要五条全被判为不可链，它照样是链尾，`config.setChainEnd()` 照样会被调用。反过来，零出边的算子必然是链尾，但链尾不必然是零出边。

**误解六：以为合并之后链内每个算子都持有一个 `RecordWriterOutput`。** 不是。`createOutputCollector` 里 `RecordWriterOutput` 只按 `NonChainedOutput` 的 `dataSetId` 取，属于跨链输出；链内输出是 `ChainingOutput`，它的 `close()` 是空的，注释写着 `nothing is owned by ChainingOutput and should be closed`。整个链只有一个 task 持有真正的 `recordWriter`，链尾算子把记录交给它才算碰到网络。

**误解七：以为 `disableChaining()` 会改图的结构。** 它只改一个标志位：`SingleOutputStreamOperator.disableChaining()` 调 `setChainingStrategy(ChainingStrategy.NEVER)`，`DataStreamSink.disableChaining()` 在 transformation 上做同样的事，`startNewChain()` 则设成 `HEAD`。图的结构完全没动，`StreamNode` 与 `StreamEdge` 一个不少；只是等到编译期 `isChainable` 读这个标志位时才产生分支。

**误解八：以为改链策略不影响 savepoint。** 会影响。`StreamGraphHasherV2.generateDeterministicHash` 对每条可链出边多喂一个 `generateNodeLocalHash(hasher, hashes.size())`，所以链的形状是哈希输入的一部分。给某个算子加 `disableChaining()` 会改变它下游节点的 `JobVertexID`，历史 savepoint 对不上位置。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `flink-runtime/.../streaming/api/graph/StreamingJobGraphGenerator.java` | `isChainable` | 第一道判据：下游入边数为一，再委托 `isChainableInput` |
| 同上 | `isChainableInput` | 四道与门 + union 检测 |
| 同上 | `areOperatorsChainable` | 链策略四档语义、并行度、`maxParallelism`、让出型算子特例 |
| 同上 | `arePartitionerAndExchangeModeChainable` | 只放行 `ForwardPartitioner` 与动态图专用的连续哈希分区器 |
| 同上 | `isChainableSource` | 源点被链入下游的额外条件：下游策略须精确为 `HEAD_WITH_SOURCES` |
| `flink-runtime/.../streaming/api/graph/StreamNode.java` | `isSameSlotSharingGroup` | 槽共享组判据，两个 `null` 也算相同 |
| 同上 | `getInEdges` | 入边数与 `typeNumber` 的唯一性来源 |
| `flink-runtime/.../streaming/api/graph/StreamGraph.java` | `isChainingEnabled` | 全局开关，读 `pipeline.operator-chaining.enabled` |
| 同上 | `isChainingOfOperatorsWithDifferentMaxParallelismEnabled` | `maxParallelism` 判据的开关，默认放行 |
| 同上 | `isDynamic` | 动态图标志，参与分区器过渡态的判定 |
| `flink-runtime/.../streaming/api/operators/ChainingStrategy.java` | `ALWAYS` / `NEVER` / `HEAD` / `HEAD_WITH_SOURCES` | 四档链策略枚举 |
| `flink-runtime/.../streaming/api/graph/StreamConfig.java` | `setChainedOutputs` | 可链出边写进 `chainedOutputs` 键 |
| 同上 | `setChainStart` / `setChainEnd` | 链头与链尾标记 |
| 同上 | `setTransitiveChainedTaskConfigs` | 链内配置登记为序列化 future |
| `flink-runtime/.../streaming/runtime/tasks/OperatorChain.java` | `createOutputCollector` | 还原链内输出与跨链输出 |
| 同上 | `createOperatorChain` | 按 `StreamEdge.getTargetId()` 递归造下一格 |
| 同上 | `broadcastEvent` | 事件只经 `streamOutputs` 广播，链内算子不参与 |

## 参考

- [Apache Flink 官方仓库](https://github.com/apache/flink)：本文所有符号的出处。`StreamingJobGraphGenerator`、`StreamNode`、`StreamEdge`、`StreamConfig` 同在 `flink-runtime` 的 `org.apache.flink.streaming.api.graph` 包下，`ChainingStrategy` 在 `org.apache.flink.streaming.api.operators`。
- [Flink 官方文档：Operators / Chaining](https://nightlies.apache.org/flink/flink-docs-stable/docs/dev/datastream/operators/overview/)：`disableChaining()` 与 `startNewChain()` 的用法，以及「算子链减少序列化与线程切换」这条动机的官方表述。
- [Flink 官方文档：Execution Configuration](https://nightlies.apache.org/flink/flink-docs-stable/docs/deployment/config/)：`pipeline.operator-chaining.enabled` 与 `pipeline.operator-chaining.chain-operators-with-different-max-parallelism` 两个配置项的默认值与描述，本文「`maxParallelism` 默认不参与判定」那条的出处。
- [Flink 官方文档：Savepoints](https://nightlies.apache.org/flink/flink-docs-stable/docs/ops/state/savepoints/)：savepoint 靠稳定的算子 ID 定位状态，这正是本文第九步「链形状进哈希输入」那条取舍的现实依据。

## 与主核 / AI 的关系

主核里也有「把相邻步骤合并成一个执行单元」的需求（流水线里的算子融合、批量写入的攒批），但没有一层显式的合并判据。对照这一页，五条工程启示：

1. **否决条件要写成可逐条核对的布尔表达式，而不是「看起来相邻就合」。** `isChainableInput` 里那四道与门每一条都对应一个具体的失败场景：并行度不同合了会错位、分区器不是 forward 合了等于在链内偷偷做 shuffle、链策略 `NEVER` 合了会把阻塞算子塞进别人的线程。判据一旦退化成启发式，调试就从「看哪个条件不满足」变成「猜」。给 agent 生成这类代码时，要显式要求「每条否决条件附一个失败场景」。
2. **默认值要服务于常见路径，例外用开关退回去。** `maxParallelism` 相等这条判据默认被关掉（配置项默认 `true` 表示「允许不同」），因为卡住它会妨碍 `AdaptiveScheduler` 的 rescale。如果反过来默认严格、需要时再放开，绝大多数作业的链会被切碎。改一个默认值之前先问「哪种配置在真实作业里更常见」。
3. **单向否决比全局协商便宜得多。** `ChainingStrategy` 让算子作者单方面声明「我谁都不接」，判定只看两个端点，不需要「链」这个对象参与。代价是有些本该能合的组合合不上，收益是判定函数是纯静态的、可以在哈希阶段复用。任何「局部决策 + 全局最优」的选择题，先算一下全局协商的实现成本。
4. **判定的副作用会渗透到 ID 与恢复语义。** `isChainable` 看起来只是个性能判据，但 `StreamGraphHasherV2` 也调它，于是链形状进了哈希输入，改链策略等于改 `JobVertexID`。凡是「看起来只影响性能」的判定，都要检查一遍它有没有被别处当作身份来源。
5. **链内直调的代价由链尾统一承担。** 只有链尾持有 `RecordWriterOutput`，中间算子只持有一个 `ChainingOutput`，它的 `close()` 是空的、注释写明不拥有任何资源。把「谁负责碰外部世界」收敛到唯一一个位置，是让整条链的资源生命周期可推理的前提——否则每个算子都要自己管 writer，关闭顺序会变成一场噩梦。
