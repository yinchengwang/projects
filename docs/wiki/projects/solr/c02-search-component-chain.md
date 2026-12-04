---
project: solr
feature: search-component-chain
title: 搜索组件链与分片两阶段执行
page_type: feature
schema_version: 1
refs:
  - path: solr/core/src/java/org/apache/solr/handler/component/SearchComponent.java
    symbols: [SearchComponent, prepare, process, distributedProcess, finishStage, standard_components]
  - path: solr/core/src/java/org/apache/solr/handler/component/SearchHandler.java
    symbols: [SearchHandler, handleRequestBody, processComponents, processComponentsDistrib]
  - path: solr/core/src/java/org/apache/solr/handler/component/ResponseBuilder.java
    symbols: [ResponseBuilder, STAGE_EXECUTE_QUERY, addRequest, getResults]
  - path: solr/core/src/java/org/apache/solr/handler/component/QueryComponent.java
    symbols: [QueryComponent, prepare, process, createMainQuery, mergeIds]
  - path: solr/core/src/java/org/apache/solr/handler/component/HttpShardHandler.java
    symbols: [HttpShardHandler, submit, takeCompletedIncludingErrors, prepDistributed]
---
## 一句话职责

`SearchHandler` 用一个 `ResponseBuilder` 把若干 `SearchComponent` 按 stage 值逐轮推进，每轮让组件把 `ShardRequest` 挂到 `rb.outgoing`、发出去、收回来，再让下一轮组件基于已合并的结果继续加工 —— 分布式搜索因此变成「组件 × 阶段」的二维网格。

## 机制是什么

`SearchComponent` 的抽象面只有两个方法：`prepare(ResponseBuilder)` 与 `process(ResponseBuilder)`，注释分别写「Guaranteed to be called before any SearchComponent process method」与「Process the request for this component」。另外四个是带默认空实现的钩子：`distributedProcess(rb)` 默认返回 `ResponseBuilder.STAGE_DONE`、`modifyRequest(rb, who, sreq)`、`handleResponses(rb, sreq)`、`finishStage(rb)`。所以一个组件最省事的形态就是「只管本地 process」，要参与分布式就覆写 `distributedProcess` 返回下一个 stage。

`SearchComponent` 末尾还有一个 `standard_components` 静态 Map，把组件名映射到类：`HighlightComponent`、`QueryComponent`、`FacetComponent`、`FacetModule`、`MoreLikeThisComponent`、`StatsComponent`、`DebugComponent`、`RealTimeGetComponent`、`ExpandComponent`、`TermsComponent`。这张表就是「默认组件集」的来源。

`ResponseBuilder` 是共享黑板。它的 stage 常量是 `STAGE_START = 0`、`STAGE_PARSE_QUERY = 1000`、`STAGE_TOP_GROUPS = 1500`、`STAGE_EXECUTE_QUERY = 2000`、`STAGE_GET_FIELDS = 3000`、`STAGE_DONE = Integer.MAX_VALUE`——留出千位间隔，方便自定义组件插在任意两档之间。它还有 `outgoing`（待发的 `List<ShardRequest>`）与 `finished`（已收齐响应的请求）。`addRequest(me, sreq)` 会把新请求广播给其它组件调 `modifyRequest`，但注释说「if this isn't a private request」——私有请求不广播，避免别的组件乱改。它还定义合并所依赖的参数名，例如 `FIELD_SORT_VALUES = "fsv"` 就是「分片回传排序值」的开关。

`ShardRequest` 的用途用位掩码表达，常量序列可以逐条读出这套协议的边界：`PURPOSE_PRIVATE = 0x01`、`PURPOSE_GET_TERM_DFS = 0x02`、`PURPOSE_GET_TOP_IDS = 0x04`、`PURPOSE_REFINE_TOP_IDS = 0x08`、`PURPOSE_GET_FACETS = 0x10`、`PURPOSE_REFINE_FACETS = 0x20`、`PURPOSE_GET_FIELDS = 0x40`、`PURPOSE_GET_HIGHLIGHTS = 0x80`、`PURPOSE_GET_DEBUG = 0x100`、`PURPOSE_GET_STATS = 0x200`、`PURPOSE_GET_TERMS = 0x400`、`PURPOSE_GET_TOP_GROUPS = 0x800`。同一个请求对象因此能同时承担多种任务，分片侧按掩码决定返回什么，「能不能一趟取完」变成纯算术判断而不是一条新协议。

## 怎么实现的

组件装配在 `SearchHandler.initComponents`。三种声明方式互斥：`components` 显式全列，或 `first-components` + `last-components` 两段（此时 `DebugComponent` 恒排最后，注释明确提醒）；若都没声明就用 `getDefaultComponents()`。名字查不到时抛 "Missing SearchComponents named : " + missing，而不是静默跳过。

本地路径 `processComponentsLocal`：先对所有组件调 `prepare(rb)`（注释说这是请求相关初始化的地方），再 `postPrepareComponents(rb)`（处理 CursorMark 这类必须等全部 prepare 完才能定的状态），然后对所有组件调 `process(rb)`。每个调用点都包了 `checkLimitsBefore`，超限就提前退出。

分布式路径 `processComponentsDistrib` 是本页的核心。骨架是一个 `do { ... } while` 循环：`rb.setStage(nextStage)`，`nextStage` 初始化为 `STAGE_DONE`，然后对每个组件 `nextStage = Math.min(nextStage, c.distributedProcess(rb))` —— **stage 取所有组件回报的最小值，谁想更早进入下一阶段就听谁的**。随后进 `while (rb.outgoing.size() > 0)` 把待发请求全部 `sreq.responses = new ArrayList<>(sreq.actualShards.length)` 后逐个 `shardHandler.submit(...)`，再等下一条。

发请求的细节在 `HttpShardHandler.submit`。它先 `canceled.set(false)`（有新请求就不算取消），`getURLs(shard)` 拿副本地址，空则记一条 `SERVICE_UNAVAILABLE "no servers hosting shard: " + shard` 的假响应。`makeShardRequest` 里 `lbClient.requestAsync(lbReq)` 拿 `CompletableFuture`，然后**在 `cancellationLock` 内**判断：已取消且 future 未完成就 `future.cancel(true)` 直接返回，否则 `responseFutureMap.put(srsp, future)`。回调 `whenComplete` 里设置响应体、耗时，再 `enqueueIfTracked` —— 后者也在同一把锁里检查 key 还在不在 map 里，保证「取消」与「入队」不会交错。注释解释了为什么要这么做：「either we register this future for later cancellation, or (if cancelAll already ran) we cancel it now and never track it」。

`QueryComponent` 是其中最重的一个。`prepare` 里 `if (rb.isDistrib)` 时准备分片信息；`process` 里按 `ShardParams.SHARDS_PURPOSE` 区分「取 top ids」与「取字段」两种用途。`createMainQuery` 造主请求：`sreq.purpose = ShardRequest.PURPOSE_GET_TOP_IDS`，然后判断能否一趟走完——若 `distrib.singlePass=true`，或请求的字段只有 id/score，就追加 `PURPOSE_GET_FIELDS` 并置 `rb.onePassDistributedQuery = true`。它还强制 `sreq.params.set(CommonParams.START, "0")`（各分片都从 0 开始，合并才正确）与 `rows = count + offset`，并设 `ResponseBuilder.FIELD_SORT_VALUES = "true"` 让分片回传排序值，协调节点才能跨分片合并。最后 `mergeIds` 把各分片的 `DocList` 拼成全局结果。

收响应的细节在 `HttpShardHandler.take(bailOnError)`。它 `while (responsesPending())` 循环 `awaitNextResponse()`，取到响应后 `responseFutureMap.remove(rsp)`，然后把响应加进 `rsp.getShardRequest().responses`——注释说明为什么在这里加而不是在完成回调里加：「so we know when the last response for a request was received. Otherwise, we might return the same request more than once」。还有一条特殊哨兵 `CANCELLATION_NOTIFICATION`：它只由 `cancelAll()` 入队，收到它就 `responses.clear()`，并在「有历史响应」时优先返回带异常的那个——因为方法契约要求「取消也要返回一条异常响应」。`takeCompletedIncludingErrors` 与 `takeCompletedOrError` 的区别只是 `bailOnError` 参数，前者不因单分片报错而中断。

分布式循环的终止条件是 `} while (nextStage != Integer.MAX_VALUE);` —— 只有当所有组件都回报 `STAGE_DONE` 时才退出。中途任何组件超限则由 `distribLimitsExceeded` 判真、`shortCircuitedResults(req, rb)` 直接把已有结果收口返回，同时 `addShardCpuTimeIfAnyResponses` 把已花的分片 CPU 时间补记进响应头。注释还留了一条 SOLR-5550 的提醒：短路时若请求了 `shards.info` 仍要填上，「still provide shards.info if requested even for a short-circuited distrib request」。

## 关键取舍

**源码事实：** `SearchComponent` 只有 `prepare` / `process` 两个抽象方法，`distributedProcess` 默认 `return ResponseBuilder.STAGE_DONE;`；`ResponseBuilder` 的 stage 常量是 0 / 1000 / 1500 / 2000 / 3000 / `Integer.MAX_VALUE`；`processComponentsDistrib` 里 `nextStage = Math.min(nextStage, c.distributedProcess(rb));`；`HttpShardHandler.submit` 头一行是 `canceled.set(false)`，`makeShardRequest` 在 `cancellationLock` 内 `responseFutureMap.put`；`createMainQuery` 里 `sreq.params.set(CommonParams.START, "0")` 与 `sreq.params.set(ResponseBuilder.FIELD_SORT_VALUES, "true")`；`SearchHandler` 的报错原文 "Missing SearchComponents named : "。

**架构推论：** 「stage 取最小值」让组件之间不需要协商顺序，只需报出「我还想在哪一档之前被调」，新增组件不会打乱既有组件——这是一种自组织的调度约定。

**架构推论：** 把 `outgoing` 与 `finished` 放在共享的 `ResponseBuilder` 里，组件之间靠黑板而不是直接调用通信，代价是组件能看到彼此的请求（`modifyRequest` 就是为此存在），耦合从调用图变成了数据流。

**架构推论：** `HttpShardHandler` 用一把 `cancellationLock` 同时保护「注册 future」与「入队响应」，把超时取消这类竞态压成一个原子的登记动作；代价是这把锁在高并发下会成为一点热点。

**架构推论：** 用途用位掩码而不是枚举，让一个 `ShardRequest` 能同时是「取 id + 取字段 + 取分面」的复合请求；这种表达力换来的是「哪些掩码组合是合法的」只能靠约定，不合法组合要靠分片侧自行忽略。

**架构推论：** 短路（`shortCircuitedResults`）是正式路径而不是异常路径——代码里有七八处调用点，并且短路后还要补填 `shards.info` 与 CPU 时间。说明「部分结果」在这套系统里是一等公民，客户端必须能理解「结果可能不全」。

**架构推论：** 组件的 `prepare` 被调两遍（非调试一次、调试一次），且 `DebugComponent` 恒定排在最后，是为了让调试信息能看到其它组件的完整状态；这条设计让 debug 输出可信，代价是调试模式下 prepare 的副作用执行两次，组件必须写成幂等。

**架构推论：** `HttpShardHandler` 的 `recordShardSubmitError` 把「拿不到副本地址」也变成一条带 `SERVICE_UNAVAILABLE` 的 `ShardResponse` 入队，于是「分片不存在」与「分片返回错误」在协调节点是同一形状。这让合并逻辑只需一套，代价是错误分类信息被压平进一条 `SolrException` 里，排查时要看 `responseCode` 而不是流程分支。

**而有一处主核明显更强：** 主核 `engine/db/` 的查询执行是一条显式的算子流水线（`src/query/` 下按算子拆分，配合 `src/index/` 的索引访问），阶段边界由执行计划定义；Solr 的阶段由组件自报最小值拼出来，**没有全局的执行计划视图，也就无法对整条链路做代价评估**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/handler/component/SearchComponent.java` | `SearchComponent` | 组件契约：prepare + process 两抽象 |
| `solr/core/src/java/org/apache/solr/handler/component/SearchComponent.java` | `distributedProcess` | 返回下一个 stage，默认 DONE |
| `solr/core/src/java/org/apache/solr/handler/component/SearchComponent.java` | `finishStage` | 某档全部响应收齐后的收尾钩子 |
| `solr/core/src/java/org/apache/solr/handler/component/SearchComponent.java` | `standard_components` | 默认组件名到类的映射表 |
| `solr/core/src/java/org/apache/solr/handler/component/SearchHandler.java` | `handleRequestBody` | 造 ResponseBuilder 并启动流程 |
| `solr/core/src/java/org/apache/solr/handler/component/SearchHandler.java` | `processComponents` | 本地与分布式两条路径的分岔点 |
| `solr/core/src/java/org/apache/solr/handler/component/SearchHandler.java` | `processComponentsDistrib` | stage 循环 + 发请求 + 收响应 |
| `solr/core/src/java/org/apache/solr/handler/component/ResponseBuilder.java` | `ResponseBuilder` | 组件共享黑板 |
| `solr/core/src/java/org/apache/solr/handler/component/ResponseBuilder.java` | `STAGE_EXECUTE_QUERY` | 执行查询那一档的 stage 值 |
| `solr/core/src/java/org/apache/solr/handler/component/ResponseBuilder.java` | `addRequest` | 挂请求并通知非私有请求给其它组件 |
| `solr/core/src/java/org/apache/solr/handler/component/QueryComponent.java` | `createMainQuery` | 造取 top ids 的主请求 |
| `solr/core/src/java/org/apache/solr/handler/component/QueryComponent.java` | `mergeIds` | 跨分片合并 DocList |
| `solr/core/src/java/org/apache/solr/handler/component/HttpShardHandler.java` | `submit` | 取副本地址并异步发出 |
| `solr/core/src/java/org/apache/solr/handler/component/HttpShardHandler.java` | `takeCompletedIncludingErrors` | 取已完成响应，错误也算一条 |
| `solr/core/src/java/org/apache/solr/handler/component/HttpShardHandler.java` | `prepDistributed` | 分片列表与参数的预处理 |

## 参考

- [Solr 分布式搜索与分片](https://solr.apache.org/guide/solr/latest/query-guide/distributed-search.html)
- [Solr 查询管道与组件配置](https://solr.apache.org/guide/solr/latest/configuration-guide/requesthandlers-searchcomponents.html)
- [Solr ShardHandler 与并行请求](https://solr.apache.org/guide/solr/latest/configuration-guide/requesthandlers-searchcomponents.html)
- [Apache Solr 源码仓库](https://github.com/apache/solr)

## 与主核 / AI 的关系

对照主核 `engine/db/`：那边的执行是显式算子流水线，阶段由计划定义；这边阶段由组件自报最小值拼出。两者都在做「多段加工 + 中途要取外部数据」，主核的外部数据是页，Solr 的外部数据是分片。

**其一，让扩展点自报位置。** `distributedProcess` 返回 stage 值，调度器取最小值，新组件不用改调度器。agent 的工具编排同样可以「工具自报优先级 / 依赖阶段」，而不是在主编排器里硬写 if。

**其二，共享黑板优于互相调用。** 组件只碰 `ResponseBuilder`，不直接调别的组件。agent 的多步任务也应把中间结果放在一个明确的状态对象里，让后一步读到前一步的产物，而不是链式传参。

**其三，超时取消要设计成原子操作。** `cancellationLock` 把「登记 future」与「响应入队」压成互斥，取消与完成不会双写。agent 的并发任务取消同样需要一个这样的登记表，否则迟到的结果会污染已完成的状态。

**其四，错误也要变成一条正常响应。** `takeCompletedIncludingErrors` 让失败分片以 `ShardResponse` 的形式返回，协调节点一条合并逻辑搞定。agent 的多路调用也该把失败包成同构结果，而不是让异常打断整体。

**其五，一趟能走完就别走两趟。** `createMainQuery` 判断字段只要 id/score 就追加 `PURPOSE_GET_FIELDS` 走单趟。agent 的取数流程同样应先判「摘要够不够用」，够用就不要第二轮取详情。

**而有一处主核明显更强：** 主核的执行计划能对算子做代价评估并选择访问路径（`src/index/` 的 B-tree、`src/index/` 的向量索引各有适配），Solr 这边「怎么执行」被 Lucene 的 `Query` 对象锁死，**组件链只能决定「发到哪些分片、取哪些字段」，不能决定用哪种索引访问路径**。
