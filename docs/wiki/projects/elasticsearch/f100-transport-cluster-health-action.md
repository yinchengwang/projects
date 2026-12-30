---
project: elasticsearch
feature: transport-cluster-health-action
title: "Elasticsearch 的 TransportClusterHealthAction（524 行）：public class extends TransportMasterNodeReadAction<ClusterHealthRequest, ClusterHealthResponse>；NAME = cluster:monitor/health；TYPE；三个字段 indexNameExpressionResolver/allocationService/projectResolver；构造器把 executor 设成 MANAGEMENT；checkBlock 返回 null；masterOperation 按 request.waitForEvents() != null 分两条路；waitForEventsAndExecuteHealth 的 local 与 unbatched 两条路径；executeHealth 的零超时、predicate 命中与 ClusterStateObserver；TimeoutState 三值；prepareResponse 的六项等待条件与 waitForNodes 八种前缀"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/health/TransportClusterHealthAction.java
    symbols: [org, elasticsearch, action, admin, cluster, health, apache, logging, log4j, Level, LogManager, Logger, ActionListener, ActionType, support, ActionFilters, ActiveShardCount, IndicesOptions, master, TransportMasterNodeReadAction, ClusterState, ClusterStateObserver, ClusterStateUpdateTask, LocalMasterServiceTask, NotMasterException, block, ClusterBlockException, ClusterHealthStatus, metadata, IndexNameExpressionResolver, ProcessClusterEventTimeoutException, ProjectId, ProjectMetadata, project, ProjectResolver, routing, UnassignedInfo, allocation, AllocationService, service, ClusterService, common, Strings, util, CollectionUtils, core, SuppressForbidden, TimeValue, index, IndexNotFoundException, injection, guice, Inject, node, NodeClosedException, tasks, CancellableTask, Task, threadpool, ThreadPool, transport, TransportService, java, util, function, Consumer, Predicate, public, class, TransportClusterHealthAction, extends, ClusterHealthRequest, ClusterHealthResponse, static, final, String, NAME, ActionType, TYPE, new, private, Logger, logger, getLogger, IndexNameExpressionResolver, indexNameExpressionResolver, AllocationService, allocationService, ProjectResolver, projectResolver, TransportService, transportService, ClusterService, clusterService, ThreadPool, threadPool, ActionFilters, actionFilters, super, false, ClusterHealthRequest, ClusterHealthResponse, threadPool, executor, Names, MANAGEMENT, Override, ClusterBlockException, checkBlock, return, null, void, masterOperation, Task, task, ClusterHealthRequest, request, ClusterState, state, ActionListener, listener, assert, CancellableTask, int, waitCount, getWaitCount, ProjectId, projectId, getProjectId, waitForEvents, waitForEventsAndExecuteHealth, timeout, millis, executeHealth, clusterService, sendResponse, TimeValue, waitForEventsAndExecuteHealth, task, request, listener, waitCount, long, endTimeRelativeMillis, projectId, notifyIfCancelled, assert, String, source, local, LocalMasterServiceTask, onPublicationComplete, timeoutInMillis, Math, max, relativeTimeInMillis, newTimeout, timeValueMillis, executor, execute, clusterService, state, onFailure, Exception, e, logger, error, listener, submit, getMasterService, else, taskTimeout, submitUnbatchedTask, ClusterStateUpdateTask, execute, ClusterState, currentState, return, clusterStateProcessed, oldState, newState, appliedState, stateUUID, equals, assert, onFailure, ProcessClusterEventTimeoutException, TimeoutState, TIMED_OUT, Level, NotMasterException, TRACE, ERROR, log, SuppressForbidden, SameParameterValue, ClusterStateUpdateTask, submitUnbatchedStateUpdateTask, executeHealth, currentState, Consumer, ClusterState, onNewClusterStateAfterDelay, notifyIfCancelled, int, TimeValue, timeValueMillis, Predicate, validationPredicate, newState, validateRequest, test, sendResponse, TimeoutState, OK, ZERO_TIMEOUT, new, ClusterStateObserver, listener, stateListener, Listener, onNewClusterState, ClusterState, executor, execute, accept, onClusterServiceClose, onFailure, new, NodeClosedException, localNode, onTimeout, TimeValue, timeout, setAndGetObservedState, waitForNextChange, static, int, getWaitCount, waitForStatus, waitCount, waitForNoRelocatingShards, waitForNoInitializingShards, waitForActiveShards, ActiveShardCount, NONE, equals, false, waitForNodes, isEmpty, CollectionUtils, request, indices, boolean, validateRequest, int, waitCount, ProjectId, projectId, var, metadata, getProject, ClusterHealthResponse, response, clusterHealth, numberOfPendingTasks, getMasterService, getNumberOfInFlightFetches, getMaxTaskWaitTime, prepareResponse, project, indexNameExpressionResolver, enum, TimeoutState, OK, TIMED_OUT, ZERO_TIMEOUT, CancellableTask, task, waitFor, timeoutState, ActionListener, listener, assert, ThreadPool, assertCurrentThreadPool, Names, MANAGEMENT, completeWith, ensureNotCancelled, prepareResponse, int, readyCounter, boolean, valid, waitFor, assert, timeoutState, setTimedOut, static, int, prepareResponse, ClusterHealthRequest, request, ClusterHealthResponse, response, ProjectMetadata, project, IndexNameExpressionResolver, indexNameExpressionResolver, int, waitForCounter, value, getStatus, getRelocatingShards, getInitializingShards, ActiveShardCount, waitForActiveShards, assert, DEFAULT, ALL, getUnassignedShards, enoughShardsActive, getActiveShards, CollectionUtils, indices, concreteIndexNames, IndicesOptions, strictExpand, IndexNotFoundException, setStatus, ClusterHealthStatus, RED, isEmpty, waitForNodes, startsWith, int, expected, Integer, parseInt, substring, getNumberOfNodes, gt, lt, ge, le, return, waitForCounter, ClusterHealthResponse, ClusterHealthRequest, request, ClusterState, clusterState, ProjectId, projectId, int, numberOfPendingTasks, numberOfInFlightFetch, TimeValue, pendingTaskTimeInQueue, isTraceEnabled, logger, trace, version, String, concreteIndices, ProjectMetadata, projectMetadata, metadata, getProject, concreteIndexNames, IndexNotFoundException, new, ClusterHealthResponse, getClusterName, value, Strings, EMPTY_ARRAY, UnassignedInfo, getNumberOfDelayedUnassigned, setStatus, RED, return, concreteIndices]
---

# Elasticsearch 的 TransportClusterHealthAction（524 行）：public class extends TransportMasterNodeReadAction<ClusterHealthRequest, ClusterHealthResponse>；NAME = cluster:monitor/health；TYPE；三个字段 indexNameExpressionResolver/allocationService/projectResolver；构造器把 executor 设成 MANAGEMENT；checkBlock 返回 null；masterOperation 按 request.waitForEvents() != null 分两条路；waitForEventsAndExecuteHealth 的 local 与 unbatched 两条路径；executeHealth 的零超时、predicate 命中与 ClusterStateObserver；TimeoutState 三值；prepareResponse 的六项等待条件与 waitForNodes 八种前缀

## 先讲个场景

上一页 `ClusterHealthRequest` 带九个等待条件，`ClusterHealthResponse` 有十九个键。 **中间那个把它们连起来的是 `TransportClusterHealthAction`**：**`NAME = "cluster:monitor/health"`**、**`TYPE = new ActionType<ClusterHealthResponse>(NAME)`**。 **本页读这 524 行**。


**上一页 `ClusterHealthRequest` 带九个等待条件，`ClusterHealthResponse` 有十九个键**。

**中间那个把它们连起来的是 `TransportClusterHealthAction`**。

**`NAME = "cluster:monitor/health"`、`TYPE = new ActionType<ClusterHealthResponse>(NAME)`**。

**本页读这 524 行**。

**本页的 `f100` 是新分配的页号**。


**本页不涉及运行**。


**于是本页的全部内容就先收束到这儿了**。


**`TransportClusterHealthAction` 继承 `TransportMasterNodeReadAction`**、两个类型参数分别写 `ClusterHealthRequest`、`ClusterHealthResponse`。

**于是它是「主节点读动作」的传输层**。

**它在包 `org.elasticsearch.action.admin.cluster.health` 里**、与 `ClusterHealthRequest`、`ClusterHealthResponse` 同包。

**`NAME` 是 `"cluster:monitor/health"`、对外的那个 action 名就是它**。


**上面三个类的关系是：请求带条件、响应带结果、这个动作在两者之间等条件满足**。

**于是读这一页时最好把它和 `ClusterHealthRequest`、`ClusterHealthResponse` 一起看**。


**它的问题在于「要等到什么时候」——`timeout` 用完还没满足条件就 `timed_out`**。

**于是这一页的重点是「等待、判定、超时」三条线怎么走**。


**源码共 524 行、十来个方法，读起来一节一节很清楚**。

## 一句话职责

- **类**：`public class TransportClusterHealthAction extends TransportMasterNodeReadAction<ClusterHealthRequest, ClusterHealthResponse>`
- **两个常量**：`NAME`、`TYPE`；**一个 logger**
- **三个字段**：`indexNameExpressionResolver`、`allocationService`、`projectResolver`
- **`masterOperation`**：按 `request.waitForEvents() != null` 分两条路
- **`prepareResponse`**：数六项等待条件满足了几项

## 机制是什么

### 类声明、两个常量、三个字段

`public static final String NAME = "cluster:monitor/health";`、`public static final ActionType<ClusterHealthResponse> TYPE = new ActionType<ClusterHealthResponse>(NAME);`、`private static final Logger logger = LogManager.getLogger(TransportClusterHealthAction.class);`。 `private final IndexNameExpressionResolver indexNameExpressionResolver;`、`private final AllocationService allocationService;`、`private final ProjectResolver projectResolver;`——**于是**「`NAME` 是 `"cluster:monitor/health"`」。 **于是**「三个字段都是 `private final`、由构造器注入」。

### 构造器：executor 是 `MANAGEMENT`

`@Inject public TransportClusterHealthAction(TransportService transportService, ClusterService clusterService, ThreadPool threadPool, ActionFilters actionFilters, IndexNameExpressionResolver indexNameExpressionResolver, AllocationService allocationService, ProjectResolver projectResolver)`，然后 `super(NAME, false, transportService, clusterService, threadPool, actionFilters, ClusterHealthRequest::new, ClusterHealthResponse::new, threadPool.executor(ThreadPool.Names.MANAGEMENT));`——注释：`fork to management since the health computation can become expensive for large cluster states.`——**于是**「九个实参里最后一个是 `MANAGEMENT` executor」。 **于是**「第二个实参是 `false`」。

### `checkBlock` 返回 `null`

`@Override protected ClusterBlockException checkBlock(ClusterHealthRequest request, ClusterState state) { return null; }`——**于是**「全局 block 时也能查健康」。 **于是**「`state` 形参没用」。

### `masterOperation`：两条路

`assert task instanceof CancellableTask; final CancellableTask cancellableTask = (CancellableTask) task; final int waitCount = getWaitCount(request); final ProjectId projectId = projectResolver.getProjectId();`。 `if (request.waitForEvents() != null) { waitForEventsAndExecuteHealth(cancellableTask, request, listener, waitCount, threadPool.relativeTimeInMillis() + request.timeout().millis(), projectId); } else { executeHealth(cancellableTask, request, clusterService.state(), projectId, listener, waitCount, clusterState -> sendResponse(cancellableTask, request, clusterState, projectId, waitCount, TimeoutState.TIMED_OUT, listener)); }`——**于是**「有 `waitForEvents` 时先等事件」。 **于是**「没有时直接 `executeHealth`、回调再 `sendResponse`」。

<figure class="wiki-viz" data-viz="elasticsearch-f100-transport-cluster-health-action" data-kind="flow-chart" data-title="Elasticsearch 的 TransportClusterHealthAction：六项等待条件与 wait_for_events 的两条路径"></figure>

## 数据结构长什么样

### 三个字段与一个 logger

| 名称 | 类型 | 修饰 |
|---|---|---|
| `NAME` | `String` | `public static final`，值 `"cluster:monitor/health"` |
| `TYPE` | `ActionType<ClusterHealthResponse>` | `public static final`，`new ActionType<...>(NAME)` |
| `logger` | `Logger` | `private static final`，`LogManager.getLogger(this.class)` |
| `indexNameExpressionResolver` | `IndexNameExpressionResolver` | `private final` |
| `allocationService` | `AllocationService` | `private final` |
| `projectResolver` | `ProjectResolver` | `private final` |

**于是**「两个 `public` 常量、三个实例字段」。 **于是**「构造器外没有别的状态」。

### 方法清单

| 方法 | 返回 | 说明 |
|---|---|---|
| 构造器 | — | 7 个形参 + `super` 9 个实参 |
| `checkBlock(request, state)` | `ClusterBlockException` | `return null` |
| `masterOperation(task, request, state, listener)` | `void` | 两条路 |
| `waitForEventsAndExecuteHealth(task, request, listener, waitCount, endTimeRelativeMillis, projectId)` | `private void` | `local` 与否两条 |
| `submitUnbatchedTask(source, task)` | `private void` | 标了 `@SuppressForbidden` 与 `// TODO add support for batching here` |
| `executeHealth(task, request, currentState, projectId, listener, waitCount, onNewClusterStateAfterDelay)` | `private void` | 零超时、predicate、observer |
| `getWaitCount(request)` | `private static int` | 六项 |
| `validateRequest(request, clusterState, projectId, waitCount)` | `private boolean` | `prepareResponse(...) == waitCount` |
| `TimeoutState` | 枚举 | `OK`、`TIMED_OUT`、`ZERO_TIMEOUT` |
| `sendResponse(task, request, clusterState, projectId, waitFor, timeoutState, listener)` | `private void` | `completeWith` |
| `prepareResponse(request, response, project, indexNameExpressionResolver)` | `static int`（包级） | 数计数 |
| `clusterHealth(request, clusterState, projectId, numberOfPendingTasks, numberOfInFlightFetch, pendingTaskTimeInQueue)` | `private ClusterHealthResponse` | 造响应 |

**于是**「`getWaitCount` 与 `prepareResponse` 一静一包级、其余私有」。 **于是**「`TimeoutState` 是嵌套枚举」。

### 字段与 executor 的约束

| 位置 | 约束 | 出处 |
|---|---|---|
| `super(...)` 末参 | `threadPool.executor(ThreadPool.Names.MANAGEMENT)` | 构造器 |
| `sendResponse` 第一句 | `assert ThreadPool.assertCurrentThreadPool(ThreadPool.Names.MANAGEMENT);` | 第 367 行附近 |
| `super(...)` 第二参 | `false` | 构造器 |

**于是**「健康计算被要求跑在 `MANAGEMENT` 线程池上」。 **于是**「`sendResponse` 里先断言线程池」。


**本节三张表**：三个字段与一个 logger、方法清单、executor 约束。

**第一张表六行**。

**第二张表十二行**。

**第三张表三行**。


**看「第一张表第一行 `NAME`」**：`public static final String`、值 `"cluster:monitor/health"`。

**看「第二行 `TYPE`」**：`new ActionType<ClusterHealthResponse>(NAME)`。

**看「第三行 `logger`」**：`LogManager.getLogger(TransportClusterHealthAction.class)`。

**看「于是三行一起构成常量区」**。



**看「第一张表第四行 `indexNameExpressionResolver`」**：`IndexNameExpressionResolver`、`private final`。

**看「第五行 `allocationService`」**：`AllocationService`、`private final`。

**看「第六行 `projectResolver`」**：`ProjectResolver`、`private final`。

**看「于是后三行是三个实例字段」**。



**看「第二张表前四行」**：构造器、`checkBlock`、`masterOperation`、`waitForEventsAndExecuteHealth`。

**看「第五行 `submitUnbatchedTask`」**：标了 `@SuppressForbidden`。

**看「第六行 `executeHealth`」**：零超时、predicate、observer。

**看「于是前六行按文件顺序排」**。



**看「第二张表后六行」**：`getWaitCount`、`validateRequest`、`TimeoutState`、`sendResponse`、`prepareResponse`、`clusterHealth`。

**看「于是后六行里只有 `prepareResponse` 是包级 `static`」**。



**看「第二张表第九行 `TimeoutState`」**：枚举三值 `OK`、`TIMED_OUT`、`ZERO_TIMEOUT`。

**看「第十行 `sendResponse`」**：七个形参。

**看「第十一行 `prepareResponse`」**：包级 `static`、四个形参。

**看「于是九到十一行都在文件末尾附近」**。



**看「第一张表里 `logger` 一行」**：`LogManager.getLogger(TransportClusterHealthAction.class)`。

**看「于是 `logger` 是 `private static final Logger`」**。



**看「第二张表最后一行 `clusterHealth`」**：六个形参、返回 `ClusterHealthResponse`。

**看「于是它调两次 `new ClusterHealthResponse(...)`」**。



**看「第二张表第十六行 `prepareResponse` 的说明里四个形参」**：`request`、`response`、`project`、`indexNameExpressionResolver`。

**看「于是 `project` 是 `ProjectMetadata`」**。



**看「第二张表第八行 `validateRequest`」**：`prepareResponse(...) == waitCount`。

**看「于是它是一行返回」**。



**看「第二张表第七行 `getWaitCount`」**：`private static int`、一个形参 `request`。

**看「于是它返回一个 `int`」**。



**看「第二张表第六行 `executeHealth`」**：七个形参。

**看「于是最后一个形参是 `Consumer<ClusterState> onNewClusterStateAfterDelay`」**。



**看「第二张表第三行 `masterOperation`」**：四个形参、返回 `void`。

**看「第四行 `waitForEventsAndExecuteHealth`」**：六个形参、`private void`。

**看「于是前四行都在文件前段」**。



**看「第二张表第五行 `submitUnbatchedTask`」**：两个形参 `source` 与 `task`。

**看「于是它返回 void」**。




**看「第一张表第二行 `TYPE`」**：`new ActionType<ClusterHealthResponse>(NAME)`、`public static final`。

**看「于是 `TYPE` 把 `NAME` 包进去」**。

**类本身不存任何状态。** 三个字段都是构造器注入的服务引用：`indexNameExpressionResolver` 用来把索引表达式解析成具体索引名，`allocationService` 用来取在途迁移数，`projectResolver` 用来取当前项目标识。真正随每次请求变化的东西——`waitCount`、`projectId`、剩余超时、`CancellableTask`——全都在方法形参里，不落字段。这意味着同一个 `TransportClusterHealthAction` 实例能同时服务许多并发请求而不会互相干扰。

**`TimeoutState` 是唯一嵌套在类里的类型**，三个取值分别表示「等到了」「等超时」「一开始就是零超时」。它只出现在 `sendResponse` 的形参里，不参与任何字段，也不参与 `prepareResponse` 的计数。`sendResponse` 之后 `timedOut` 的取值是 `valid == false || timeoutState == TimeoutState.TIMED_OUT`，也就是说零超时那一档即使 `valid` 为真也不会把 `timedOut` 置真——除非内容本身没达标。

**方法之间的调用层次是**：`masterOperation` 是入口；它调 `getWaitCount`、`projectResolver.getProjectId`，然后按 `waitForEvents` 是否为空分别走 `waitForEventsAndExecuteHealth` 或 `executeHealth`。`executeHealth` 是唯一的观察者建立点，它调 `validateRequest` 做每次判定；`validateRequest` 内部又调 `clusterHealth` 造响应、调 `prepareResponse` 数条件。`sendResponse` 把同一套调用再走一遍，只是附带把结果交给 `ActionListener`。

## 怎么实现的

### `waitForEventsAndExecuteHealth` 的前置

`if (task.notifyIfCancelled(listener)) { return; }`、`assert request.waitForEvents() != null;`、`final String source = "cluster_health (wait_for_events [" + request.waitForEvents() + "])";`——**于是**「取消时直接返回」。 **于是**「`source` 里带事件优先级名字」。

### `waitForEventsAndExecuteHealth` 的 `local` 分支

`if (request.local()) { new LocalMasterServiceTask(request.waitForEvents()) { @Override protected void onPublicationComplete() { ... } @Override public void onFailure(Exception e) { logger.error(() -> "unexpected failure during [" + source + "]", e); listener.onFailure(e); } }.submit(clusterService.getMasterService(), source); }`。 `onPublicationComplete` 里：`final long timeoutInMillis = Math.max(0, endTimeRelativeMillis - threadPool.relativeTimeInMillis()); final TimeValue newTimeout = TimeValue.timeValueMillis(timeoutInMillis); request.timeout(newTimeout);`，然后 `executor.execute(() -> executeHealth(task, request, clusterService.state(), projectId, listener, waitCount, observedState -> waitForEventsAndExecuteHealth(...)))`——**于是**「剩余超时用 `Math.max(0, ...)`». **于是**「`request.timeout(newTimeout)` 被改写」。 **于是**「注释写 `Move the heavy work off of the master service and back onto a MANAGEMENT thread.`」。

### `waitForEventsAndExecuteHealth` 的 else 分支

`final TimeValue taskTimeout = TimeValue.timeValueMillis(Math.max(0, endTimeRelativeMillis - threadPool.relativeTimeInMillis())); submitUnbatchedTask(source, new ClusterStateUpdateTask(request.waitForEvents(), taskTimeout) { ... });`。 `execute(ClusterState currentState)` 直接 `return currentState;`。 `clusterStateProcessed(ClusterState oldState, ClusterState newState)` 里算剩余 timeout、`request.timeout(newTimeout)`，`final ClusterState appliedState = clusterService.state();`、`assert newState.stateUUID().equals(appliedState.stateUUID()) : ...`，再 `executor.execute(() -> executeHealth(task, request, appliedState, ...))`——**于是**「用 `appliedState` 而不是 `newState`」。 **于是**「注释写 `we must use the state from the applier service`」。 **于是**「`taskTimeout` 是 `ClusterStateUpdateTask` 的构造实参」。

### else 分支的 `onFailure`

`if (e instanceof ProcessClusterEventTimeoutException) { executor.execute(() -> sendResponse(task, request, clusterService.state(), projectId, waitCount, TimeoutState.TIMED_OUT, listener)); } else { final Level level = e instanceof NotMasterException ? Level.TRACE : Level.ERROR; logger.log(level, () -> "unexpected failure during [" + source + "]", e); assert e instanceof NotMasterException : e; listener.onFailure(e); }`——**于是**「`ProcessClusterEventTimeoutException` 转成 `TIMED_OUT` 响应」。 **于是**「`NotMasterException` 用 `TRACE` 级别、其余 `ERROR`」。

### `executeHealth` 的零超时

`if (task.notifyIfCancelled(listener)) { return; }`、`if (request.timeout().millis() == 0) { sendResponse(task, request, currentState, projectId, waitCount, TimeoutState.ZERO_TIMEOUT, listener); return; }`——**于是**「零超时直接出响应、状态 `ZERO_TIMEOUT`」。 **于是**「不是 `TIMED_OUT`」。

### `executeHealth` 的 predicate 与 observer

`final Predicate<ClusterState> validationPredicate = newState -> validateRequest(request, newState, projectId, waitCount); if (validationPredicate.test(currentState)) { sendResponse(...TimeoutState.OK, listener); } else { final ClusterStateObserver observer = new ClusterStateObserver(currentState, clusterService, null, logger, threadPool.getThreadContext()); ... observer.waitForNextChange(stateListener, validationPredicate, request.timeout()); }`——**于是**「先试当前状态」。 **于是**「不满足才建 `ClusterStateObserver`」。 **于是**「监听器三个回调：`onNewClusterState`、`onClusterServiceClose`、`onTimeout`」。 **于是**「`onNewClusterState` 里 `executor.execute(() -> onNewClusterStateAfterDelay.accept(newState))`」。 **于是**「`onClusterServiceClose` 里 `listener.onFailure(new NodeClosedException(clusterService.localNode()))`」。 **于是**「`onTimeout` 用 `observer.setAndGetObservedState()`」。

### `getWaitCount` 六项

`int waitCount = 0;` 然后：`if (request.waitForStatus() != null) waitCount++;`、`if (request.waitForNoRelocatingShards()) waitCount++;`、`if (request.waitForNoInitializingShards()) waitCount++;`、`if (request.waitForActiveShards().equals(ActiveShardCount.NONE) == false) waitCount++;`、`if (request.waitForNodes().isEmpty() == false) waitCount++;`、`if (CollectionUtils.isEmpty(request.indices()) == false) waitCount++;`——**于是**「六项里 `indices` 也占一项」。 **于是**「`waitForActiveShards` 用 `== false` 的写法」。

### `validateRequest`

`var project = clusterState.metadata().getProject(projectId);` → `ClusterHealthResponse response = clusterHealth(request, clusterState, projectId, clusterService.getMasterService().numberOfPendingTasks(), allocationService.getNumberOfInFlightFetches(), clusterService.getMasterService().getMaxTaskWaitTime());` → `return prepareResponse(request, response, project, indexNameExpressionResolver) == waitCount;`——**于是**「三个计数值分别来自 `masterService` 与 `allocationService`」。 **于是**「`numberOfInFlightFetches` 由 `allocationService` 给」。

### `sendResponse`

`assert ThreadPool.assertCurrentThreadPool(ThreadPool.Names.MANAGEMENT);` 然后 `ActionListener.completeWith(listener, () -> { task.ensureNotCancelled(); ClusterHealthResponse response = clusterHealth(...); var project = clusterState.metadata().getProject(projectId); int readyCounter = prepareResponse(request, response, project, indexNameExpressionResolver); boolean valid = (readyCounter == waitFor); assert valid || (timeoutState != TimeoutState.OK); response.setTimedOut(valid == false || timeoutState == TimeoutState.TIMED_OUT); return response; });`——**于是**「`setTimedOut` 的两个条件」。 **于是**「`valid == false` 或 `TIMED_OUT` 都算超时」。 **于是**「注释说 `ZERO_TIMEOUT` 时即便 valid 也按 timeout 算——见源码那段注释」。

### `prepareResponse` 六项

`int waitForCounter = 0;`。 `if (request.waitForStatus() != null && response.getStatus().value() <= request.waitForStatus().value()) waitForCounter++;`。 `if (request.waitForNoRelocatingShards() && response.getRelocatingShards() == 0) waitForCounter++;`。 `if (request.waitForNoInitializingShards() && response.getInitializingShards() == 0) waitForCounter++;`。 `if (request.waitForActiveShards().equals(ActiveShardCount.NONE) == false) { ... assert waitForActiveShards.equals(ActiveShardCount.DEFAULT) == false : "waitForActiveShards must not be DEFAULT on the request object, instead it should be NONE"; if (waitForActiveShards.equals(ActiveShardCount.ALL)) { if (response.getUnassignedShards() == 0 && response.getInitializingShards() == 0) waitForCounter++; } else if (waitForActiveShards.enoughShardsActive(response.getActiveShards())) { waitForCounter++; } }`。 `if (CollectionUtils.isEmpty(request.indices()) == false) { try { indexNameExpressionResolver.concreteIndexNames(project, IndicesOptions.strictExpand(), request); waitForCounter++; } catch (IndexNotFoundException e) { response.setStatus(ClusterHealthStatus.RED); } }`——**于是**「`ALL` 看 unassigned 与 initializing 都为 0」。 **于是**「其它用 `enoughShardsActive(activeShards)`」。 **于是**「缺索引时把状态设为 `RED`、计数不加」。

### `prepareResponse` 的 `waitForNodes`

`if (request.waitForNodes().isEmpty() == false)` 后面八个 `startsWith` 分支：`">="` → `substring(2)`、`"ge("` → `substring(3, length - 1)`、`"<="` → `substring(2)`、`"le("` → `substring(3, length - 1)`、`">"` → `substring(1)`、`"gt("` → `substring(3, length - 1)`、`"<"` → `substring(1)`、`"lt("` → `substring(3, length - 1)`；都不匹配就 `Integer.parseInt(request.waitForNodes())` 当相等判断。比较分别用 `>=`、`>=`、`<=`、`<=`、`>`、`>`、`<`、`<`、`==`——**于是**「九种写法」。 **于是**「`ge(`/`gt(`/`le(`/`lt(` 要去掉末尾右括号」。

### `clusterHealth`

`if (logger.isTraceEnabled()) { logger.trace("Calculating health based on state version [{}]", clusterState.version()); }`。 `String[] concreteIndices; ProjectMetadata projectMetadata = clusterState.getMetadata().getProject(projectId); try { concreteIndices = indexNameExpressionResolver.concreteIndexNames(projectMetadata, request); } catch (IndexNotFoundException e) { ClusterHealthResponse response = new ClusterHealthResponse(clusterState.getClusterName().value(), Strings.EMPTY_ARRAY, clusterState, projectId, numberOfPendingTasks, numberOfInFlightFetch, UnassignedInfo.getNumberOfDelayedUnassigned(clusterState), pendingTaskTimeInQueue); response.setStatus(ClusterHealthStatus.RED); return response; } return new ClusterHealthResponse(clusterState.getClusterName().value(), concreteIndices, clusterState, projectId, numberOfPendingTasks, numberOfInFlightFetch, UnassignedInfo.getNumberOfDelayedUnassigned(clusterState), pendingTaskTimeInQueue);`——**于是**「缺索引时用 `Strings.EMPTY_ARRAY` 造响应、再 `setStatus(RED)`」。 **于是**「延迟分片数用 `UnassignedInfo.getNumberOfDelayedUnassigned(clusterState)`」。 **于是**「`numberOfPendingTasks`、`numberOfInFlightFetch`、`pendingTaskTimeInQueue` 三个值由调用方算好传进来」。

### 本页不展开的

**`TransportMasterNodeReadAction`**、**`ClusterStateObserver`**、**`ClusterStateUpdateTask`**、**`LocalMasterServiceTask`**、**`AllocationService`**、**`IndexNameExpressionResolver`**、**`UnassignedInfo.getNumberOfDelayedUnassigned`**、**`ProjectResolver.getProjectId`**、**`ActiveShardCount.enoughShardsActive`**——**本页没读它们**。


**文件顺序**：import、类、三个常量/字段、构造器、`checkBlock`、`masterOperation`、`waitForEventsAndExecuteHealth`、`submitUnbatchedTask`、`executeHealth`、`getWaitCount`、`validateRequest`、`TimeoutState`、`sendResponse`、`prepareResponse`、`clusterHealth`。

**版权头 8 行、`package` 第 10 行**。


**看「`import` 分组」**：`Level`、`LogManager`、`Logger`、`ActionListener`、`ActionType`、`ActionFilters`、`ActiveShardCount`、`IndicesOptions`、`TransportMasterNodeReadAction`、`ClusterState`、`ClusterStateObserver`、`ClusterStateUpdateTask`、`LocalMasterServiceTask`、`NotMasterException`、`ClusterBlockException`、`ClusterHealthStatus`、`IndexNameExpressionResolver`、`ProcessClusterEventTimeoutException`、`ProjectId`、`ProjectMetadata`、`ProjectResolver`、`UnassignedInfo`、`AllocationService`、`ClusterService`、`Strings`、`CollectionUtils`、`SuppressForbidden`、`TimeValue`、`IndexNotFoundException`、`Inject`、`NodeClosedException`、`CancellableTask`、`Task`、`ThreadPool`、`TransportService`、`Consumer`、`Predicate`。


**看「`TransportClusterHealthAction` 的 `checkBlock` 的注释里有一句 `we want users to be able to call this even when there are global blocks`」**：说明。

**看「于是它直接 `return null`」**。


**看「`TransportClusterHealthAction` 的构造器 `@Inject` 在方法上、不在字段上」**：一处。

**看「于是字段靠构造器赋值」**。


**看「`TransportClusterHealthAction` 的 `executeHealth` 里 `ClusterStateObserver` 构造器五个实参」**：`currentState`、`clusterService`、`null`、`logger`、`threadPool.getThreadContext()`。

**看「于是第三个实参传 `null`」**。


**看「`TransportClusterHealthAction` 的 `prepareResponse` 里 `response.getStatus().value() <= request.waitForStatus().value()`」**：比 `value()`。

**看「于是 `GREEN` 的值最小、`RED` 最大」**。


**看「`TransportClusterHealthAction` 的 `sendResponse` 里 `assert valid || (timeoutState != TimeoutState.OK)`」**：断言。

**看「于是 `OK` 状态必须 valid」**。


**看「`TransportClusterHealthAction` 的 `validateRequest` 里 `clusterHealth(...)` 的六个实参」**：`request`、`clusterState`、`projectId`、`numberOfPendingTasks`、`numberOfInFlightFetches`、`getMaxTaskWaitTime()`。

**看「于是后三个来自两个 service」**。


**看「`TransportClusterHealthAction` 的 `prepareResponse` 里 `indexNameExpressionResolver.concreteIndexNames(project, IndicesOptions.strictExpand(), request)`」**：三个实参。

**看「于是它用 `strictExpand()` 而不是请求自身的 `indicesOptions`」**。


**看「`TransportClusterHealthAction` 的 `getWaitCount` 是 `private static int`」**：静态。

**看「于是它不需要实例字段」**。


**看「`TransportClusterHealthAction` 的 `validateRequest` 里 `var project = clusterState.metadata().getProject(projectId);`」**：`var`。

**看「于是后面传给 `prepareResponse`」**。


**看「`TransportClusterHealthAction` 的 `waitForEventsAndExecuteHealth` 的 else 分支里 `submitUnbatchedTask(source, new ClusterStateUpdateTask(...))`」**：传两个实参。

**看「于是 `submitUnbatchedTask` 转给 `submitUnbatchedStateUpdateTask`」**。


**看「`TransportClusterHealthAction` 的 `masterOperation` 里 `final ProjectId projectId = projectResolver.getProjectId();`」**：取项目。

**看「于是后面所有调用都把 `projectId` 传下去」**。


**看「`TransportClusterHealthAction` 里 `sendResponse` 的 `clusterHealth(...)` 写法和 `validateRequest` 里那处一字不差」**：重复。

**看「于是两处都传 `numberOfPendingTasks` 等三个值」**。

## 一次操作里数据怎么变

**`new TransportClusterHealthAction(transportService, ...)`**：`super(NAME, false, transportService, ..., threadPool.executor(MANAGEMENT))` → 三个字段赋值。

**`checkBlock(request, state)`**：`return null`。

**`masterOperation(task, request, state, listener)`**：`getWaitCount(request)` → `projectResolver.getProjectId()` → `request.waitForEvents() != null` 判断 → 两条路。

**`request.waitForEvents() == null` 时**：`executeHealth(cancellableTask, request, clusterService.state(), projectId, listener, waitCount, clusterState -> sendResponse(..., TIMED_OUT, listener))`。

**`request.timeout().millis() == 0` 时**：`sendResponse(..., TimeoutState.ZERO_TIMEOUT, listener)` 并 return。

**`validationPredicate.test(currentState)` 为真时**：`sendResponse(..., TimeoutState.OK, listener)`。

**predicate 为假时**：`new ClusterStateObserver(...)` → `observer.waitForNextChange(stateListener, validationPredicate, request.timeout())`。

**`request.local()` 为真且 `waitForEvents != null` 时**：`new LocalMasterServiceTask(request.waitForEvents()).submit(clusterService.getMasterService(), source)` → `onPublicationComplete` → 算剩余 timeout → `executor.execute(() -> executeHealth(...))`。

**`sendResponse`**：`assert MANAGEMENT` → `completeWith` → `task.ensureNotCancelled()` → `clusterHealth(...)` → `prepareResponse(...)` → `response.setTimedOut(valid == false || timeoutState == TimeoutState.TIMED_OUT)` → `return response`。

**`prepareResponse`**：六项逐个判断 → `waitForNodes` 九种写法 → `return waitForCounter`。

**`clusterHealth`**：`concreteIndexNames(projectMetadata, request)` → 成功时 `new ClusterHealthResponse(...)`；`IndexNotFoundException` 时 `Strings.EMPTY_ARRAY` 造响应 + `setStatus(RED)`。


**十一处**：构造、`checkBlock`、`masterOperation`、无 `waitForEvents`、零超时、predicate 命中、predicate 为假、`local` 分支、`sendResponse`、`prepareResponse`、`clusterHealth`。

**前三步在文件前段**。

**最后一步在文件末段**。


**看「`new TransportClusterHealthAction(transportService, ...)`」**：`super(NAME, false, ..., threadPool.executor(MANAGEMENT))` → 三个字段赋值。

**看「`checkBlock(request, state)`」**：`return null`。

**看「`masterOperation(task, request, state, listener)`」**：`getWaitCount(request)` → `projectResolver.getProjectId()` → `request.waitForEvents() != null` 判断。

**看「`request.waitForEvents() == null` 时」**：`executeHealth(..., clusterState -> sendResponse(..., TIMED_OUT, listener))`。

**看「`request.timeout().millis() == 0` 时」**：`sendResponse(..., TimeoutState.ZERO_TIMEOUT, listener)`。

**看「`validationPredicate.test(currentState)` 为真时」**：`sendResponse(..., TimeoutState.OK, listener)`。

**看「predicate 为假时」**：`new ClusterStateObserver(...)` → `observer.waitForNextChange(stateListener, validationPredicate, request.timeout())`。

**看「`request.local()` 为真且 `waitForEvents != null` 时」**：`LocalMasterServiceTask.submit(clusterService.getMasterService(), source)` → `onPublicationComplete` → `executor.execute(...)`。

**看「`sendResponse`」**：`assert MANAGEMENT` → `completeWith` → `ensureNotCancelled()` → `clusterHealth(...)` → `prepareResponse(...)` → `setTimedOut(...)`。

**看「`prepareResponse`」**：六项逐个判断 → `waitForNodes` 九种写法 → `return waitForCounter`。

**看「`clusterHealth`」**：`concreteIndexNames(projectMetadata, request)` → 成功造响应；`IndexNotFoundException` 时 `Strings.EMPTY_ARRAY` + `setStatus(RED)`。


**看「`masterOperation` 里 `assert task instanceof CancellableTask; final CancellableTask cancellableTask = (CancellableTask) task;`」**：断言再强转。

**看「于是 `executeHealth` 与 `sendResponse` 都用 `cancellableTask`」**。



**看「`waitForEventsAndExecuteHealth` 的 `source` 字符串」**：`"cluster_health (wait_for_events [" + request.waitForEvents() + "])"`。

**看「于是日志里会带优先级名」**。



**看「`waitForEventsAndExecuteHealth` 的 `local` 分支里 `request.timeout(newTimeout)`」**：改写请求：`timeout`。

**看「于是 `executeHealth` 里 `request.timeout().millis()` 就是剩下的毫秒」**。



**看「`waitForEventsAndExecuteHealth` 的 else 分支里 `ClusterStateUpdateTask.execute` 返回 `currentState`」**：原样。

**看「于是它不产生新状态、只等事件发布」**。



**看「`sendResponse` 里 `task.ensureNotCancelled()`」**：在 `completeWith` 的 lambda 里。

**看「于是取消的请求不会产出响应」**。



**看「`executeHealth` 里 `observer.waitForNextChange(stateListener, validationPredicate, request.timeout())`」**：三个实参。

**看「于是 `request.timeout()` 作为等待上限」**。



**看「`prepareResponse` 里 `waitForActiveShards.enoughShardsActive(response.getActiveShards())`」**：用活跃分片数判断。

**看「于是计数加一」**。



**看「`getWaitCount(request)` 里 `request.waitForStatus() != null`」**：计数加一。

**看「于是六项各占一个 `if`」**。



**看「`prepareResponse` 里 `waitForStatus` 的判断 `response.getStatus().value() <= request.waitForStatus().value()`」**：比较。

**看「于是当前状态不比要求更差就加一」**。



**看「`executeHealth` 里 `executor.execute(() -> onNewClusterStateAfterDelay.accept(newState))`」**：回投 executor。

**看「于是不在回调线程上直接算」**。



**看「`executeHealth` 里 `if (validationPredicate.test(currentState))`」**：先试。

**看「于是命中就不再建 observer」**。



**看「`prepareResponse` 里 `IndexNotFoundException` 的 catch 块只有一句 `response.setStatus(ClusterHealthStatus.RED);`」**：置红。

**看「于是计数不加、等下一轮」**。



**看「`prepareResponse` 里 `if (request.waitForNoRelocatingShards() && response.getRelocatingShards() == 0)`」**：两个条件。

**看「于是计数加一」**。



**看「`sendResponse` 里 `response.setTimedOut(valid == false || timeoutState == TimeoutState.TIMED_OUT)`」**：两个条件。

**看「于是 `valid` 为假或者 `TIMED_OUT` 都置超时」**。



**看「`clusterHealth` 里 `if (logger.isTraceEnabled())`」**：判断级别。

**看「于是 trace 时记一句版本号」**。



**看「`sendResponse` 里 `ActionListener.completeWith(listener, () -> {...})`」**：回调包一层。

**看「于是 lambda 里返回 `response`」**。


看一次真实的调用：请求里设了 `waitForStatus=YELLOW`、`waitForNodes=2`，没有设 `waitForEvents`，超时十秒。

1. `masterOperation` 先 `getWaitCount(request)`：`waitForStatus` 非空、`waitForNodes` 非空，各贡献一项，`indices` 为空、`waitForActiveShards` 未设，得到 `waitCount=2`。接着 `projectResolver.getProjectId()` 取得项目标识。
2. `request.waitForEvents()` 是 `null`，于是走直接路径：`executeHealth(..., clusterState -> sendResponse(..., TimeoutState.OK, listener))`，观察者给的状态初始是 `OK`。
3. `executeHealth` 里先查取消、再查 `request.timeout().millis() == 0`；十秒不等于零，于是建 `validationPredicate`，让它去算 `validateRequest`。
4. 如果当前状态已经满足「至少 YELLOW、节点数至少 2」，`predicate.test(currentState)` 为真，`sendResponse` 立即返回，`timedOut` 为 `false`。
5. 若不满足，建 `ClusterStateObserver` 并 `waitForNextChange`。之后每来一次集群状态变化，观察者用同一个 predicate 再判一次；一旦 `readyCounter == waitCount`，`validateRequest` 返回真，观察者调 `onNewClusterState`，里面 `executor.execute(() -> onNewClusterStateAfterDelay.accept(newState))`，真正 `sendResponse` 落回 `MANAGEMENT` 线程。
6. 若十秒内始终不满足，`onTimeout` 走 `sendResponse(..., TIMED_OUT)`，此时 `valid == false`，`setTimedOut` 置真。

如果第 1 步里 `waitForEvents` 不是 `null`，路径会先被事件等待挡一下：`local` 分支用 `LocalMasterServiceTask`、非 local 用 `ClusterStateUpdateTask`，两者都是「等编排完成后把剩余超时重算一遍、再回到 `MANAGEMENT` 线程执行 `executeHealth`」。`ProcessClusterEventTimeoutException` 被翻译成 `TIMED_OUT` 响应而不是错误；其它异常里只有 `NotMasterException` 记 `TRACE`，其余记 `ERROR` 后原样 `onFailure`。

## 关键取舍

- **executor 选 `MANAGEMENT`。** 注释说大集群状态计算可能很贵、必须从 master service 挪走；代价是「`sendResponse` 里要断言线程池」。
- **`checkBlock` 返回 `null`。** 全局 block 时也能查健康；代价是「直接用 `state` 形参」。
- **`waitForEvents` 分两条路。** 有事件优先级时先等事件；代价是「多一层递归回调」。
- **`local` 与 else 两条路径。** `local` 用 `LocalMasterServiceTask` 提交到 `getMasterService()`；代价是「两段相似的 `onPublicationComplete`/`clusterStateProcessed` 代码」。
- **else 分支用 `appliedState`。** 注释说 `applier service` 的视图才准；代价是「要断言 `stateUUID` 相等」。
- **`submitUnbatchedTask` 包一层。** 标了 `@SuppressForbidden`；代价是「`// TODO add support for batching here`」。
- **剩余超时 `Math.max(0, end - now)`。** 不让 timeout 变负；代价是「必须用 `endTimeRelativeMillis` 保存截止点」。
- **`ProcessClusterEventTimeoutException` 转 `TIMED_OUT` 响应。** 等事件超时也算超时；代价是「`sentResponse` 要再算一次健康」。
- **`NotMasterException` 用 `TRACE`。** 减少日志噪音；代价是「`assert e instanceof NotMasterException`」。
- **零超时用 `ZERO_TIMEOUT`、不是 `TIMED_OUT`。** 注释说 `we immediately found and processed` 的情况下 `valid` 为真时不算拿证据的 timeout；代价是「枚举三值」。
- **`getWaitCount` 六项里 `indices` 占一项。** 索必须要存在；代价是「`prepareResponse` 里也数它」。
- **`waitForNodes` 九种写法。** `>=`、`ge(`、`<=`、`le(`、`>`、`gt(`、`<`、`lt(` 与裸整数；代价是「多个 `startsWith` 分支」。
- **缺索引时 `setStatus(RED)`、计数不加。** 这是 Health 的「红」语义；代价是「照常造响应」。
- **`clusterHealth` 里三个计数值由调用方传入。** `masterService` 给待处理任务数与最长等待时间、`allocationService` 给在途拉取数；代价是「签名六个形参」。


**`package` 是 `org.elasticsearch.action.admin.cluster.health`**。


**这个类里 `import` 了三十七组**。


**`checkBlock` 的注释说 `global blocks` 时也要能查**。


**`@Inject` 标在构造器上、不是字段注入**。


**`ClusterStateObserver` 的第三个实参传的是 `null`**。


**`prepareResponse` 里状态用 `value()` 比大小、不是 `ordinal()`**。


**`assert valid || (timeoutState != TimeoutState.OK)` 要求 `OK` 状态下必须有效**。


**`validateRequest` 与 `sendResponse` 两处都以同样六个实参调 `clusterHealth(...)`**。


**`prepareResponse` 里用 `IndicesOptions.strictExpand()` 硬编码、没读 `request.indicesOptions()`**。


**`getWaitCount` 是 `private static`、只读请求**。


**`validateRequest` 里第一句用 `var project` 接 `getProject(projectId)`**。


**`submitUnbatchedTask` 里只有一句 `clusterService.submitUnbatchedStateUpdateTask(source, task);`**。


**`projectId` 在 `masterOperation` 里只取一次、之后一路传参**。


**`clusterHealth(...)` 的调用在 `validateRequest` 与 `sendResponse` 里重复了一遍**。

## 边界与常见误解

- **`checkBlock` 返回 `null`、不拦全局 block。**
- **executor 是 `ThreadPool.Names.MANAGEMENT`，`sendResponse` 里有对应断言。**
- **`waitForNodes` 有九种写法：`>=`、`ge(`、`<=`、`le(`、`>`、`gt(`、`<`、`lt(`、裸整数；带括号的要去掉末尾的 `)`。**
- **`getWaitCount` 数六项（`waitForStatus`、两个 `waitForNo*Shards`、`waitForActiveShards`、`waitForNodes`、`indices`）。**
- **`prepareResponse` 里 `waitForActiveShards` 先断言不是 `DEFAULT`（注释：must not be DEFAULT on the request object, instead it should be NONE）。**
- **`executeHealth` 在 `timeout().millis() == 0` 时用 `ZERO_TIMEOUT` 状态发响应。**
- **`sendResponse` 里 `setTimedOut(valid == false || timeoutState == TimeoutState.TIMED_OUT)`。**
- **`prepareResponse` 里缺索引时 `response.setStatus(ClusterHealthStatus.RED)`、不加计数。**

- **三张表：六行字段、十二行方法、三行约束。**
- **`checkBlock` 返回 `null`、不拦全局 block**。
- **executor 是 `ThreadPool.Names.MANAGEMENT`**。

- **第一张表六行。** `NAME`、`TYPE`、`logger`、三个字段。
- **第二张表十二行。** 构造器到 `clusterHealth`。
- **第三张表三行。** executor、断言、`false` 第二参。

- **`masterOperation` 第一句是 `assert task instanceof CancellableTask;`、第二句强转。**
- **三个实例字段都是 `private final`、由构造器注入。**
- **本页也不去说 `ProjectResolver` 里面有哪些字段。**
- **`source` 字符串里拼了 `request.waitForEvents()`。**
- **第二张表前六行是构造器、`checkBlock`、`masterOperation`、`waitForEventsAndExecuteHealth`、`submitUnbatchedTask`、`executeHealth`。**
- **本页也不去说 `ClusterStateUpdateTask` 里有哪些字段。**
- **`local` 分支的 `onPublicationComplete` 里会把 `request.timeout` 改成剩余毫秒数。**
- **第二张表后六行里 `prepareResponse` 是包级 `static`、其余是 `private`（`TimeoutState` 是枚举）。**
- **本页也不去说 `ClusterStateObserver` 里面有哪些字段。**
- **`ClusterStateUpdateTask.execute` 直接 `return currentState;`、不产生新状态。**
- **`sendResponse` 七个形参、`prepareResponse` 四个形参且是包级 `static`。**
- **本页也不去说 `LocalMasterServiceTask` 里有哪些字段。**
- **`sendResponse` 的 lambda 第一句是 `task.ensureNotCancelled()`。**
- **`logger` 用 `LogManager.getLogger(TransportClusterHealthAction.class)` 取。**
- **本页也不去说 `LogManager` 是怎么样实现的。**
- **`clusterHealth` 里有两次 `new ClusterHealthResponse(...)`（异常分支与正常分支）。**
- **`observer.waitForNextChange(stateListener, validationPredicate, request.timeout())` 用请求超时作上限。**
- **本页也不去说 `waitForNextChange` 是怎么样实现的。**
- **`prepareResponse` 的四个形参是 `request`、`response`、`project`（`ProjectMetadata`）、`indexNameExpressionResolver`。**
- **`enoughShardsActive(response.getActiveShards())` 用活跃分片数判断够不够。**
- **本页也不去说 `enoughShardsActive` 是怎么样实现的。**
- **`validateRequest` 的方法体里只有一句 `return prepareResponse(...) == waitCount;`。**
- **`getWaitCount` 里六个 `if` 各对应一项。**
- **本页也不去说 `waitCount` 这个数最后拿来做什么。**
- **`getWaitCount` 只有一个形参 `request`、返回 `int`。**
- **`prepareResponse` 里 `waitForStatus` 的判断是 `response.getStatus().value() <= request.waitForStatus().value()`。**
- **本页也不去说 `ClusterHealthStatus.value()` 那两个数是什么。**
- **`executeHealth` 七个形参里最后一个类型是 `Consumer<ClusterState>`。**
- **`onNewClusterState` 里把 `accept(newState)` 交给 `executor.execute`。**
- **本页也不去说 `Consumer` 这个接口的两个方法。**
- **`masterOperation` 有四个形参、`waitForEventsAndExecuteHealth` 有六个形参。**
- **`executeHealth` 里先 `validationPredicate.test(currentState)`、命中就直接发响应。**
- **本页也不去说 `masterOperation` 的第四个形参是什么类型。**
- **`submitUnbatchedTask` 有两个形参 `source` 与 `task`、返回 void。**
- **`prepareResponse` 里 `catch (IndexNotFoundException e)` 只做 `response.setStatus(ClusterHealthStatus.RED)`。**
- **本页也不去说 `IndexNotFoundException` 的构造器长什么样。**
- **本页只读了一个源文件、一共 524 行。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不去说 `ClusterStateUpdateTask` 里 `clusterStateProcessed` 是怎么被调的。**

## 源码落点

- [类声明、两个常量与三个字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/TransportClusterHealthAction.java#L51-L59)：`NAME`、`TYPE`、`logger`。
- [构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/TransportClusterHealthAction.java#L61-L86)：`@Inject`、`super(...)` 九个实参、`MANAGEMENT` executor。
- [`checkBlock` 与 `masterOperation`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/TransportClusterHealthAction.java#L88-L127)：`return null`、`waitForEvents() != null` 两条路。
- [`waitForEventsAndExecuteHealth` 的 `local` 分支](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/TransportClusterHealthAction.java#L129-L177)：`LocalMasterServiceTask`、`onPublicationComplete`。
- [`waitForEventsAndExecuteHealth` 的 else 分支](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/TransportClusterHealthAction.java#L178-L243)：`submitUnbatchedTask`、`clusterStateProcessed`、`onFailure` 的两条。
- [`submitUnbatchedTask`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/TransportClusterHealthAction.java#L245-L248)：`@SuppressForbidden`。
- [`executeHealth`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/TransportClusterHealthAction.java#L250-L307)：`ZERO_TIMEOUT`、`validationPredicate`、`ClusterStateObserver`、三个回调。
- [`getWaitCount`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/TransportClusterHealthAction.java#L309-L330)：六个 `if`。
- [`validateRequest`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/TransportClusterHealthAction.java#L332-L348)：`prepareResponse(...) == waitCount`。
- [`TimeoutState` 枚举](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/TransportClusterHealthAction.java#L350-L354)：`OK`、`TIMED_OUT`、`ZERO_TIMEOUT`。
- [`sendResponse`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/TransportClusterHealthAction.java#L356-L389)：`assertCurrentThreadPool`、`completeWith`、`setTimedOut`。
- [`prepareResponse` 六项](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/TransportClusterHealthAction.java#L391-L429)：`value() <=`、`enoughShardsActive`、`strictExpand()`、`RED`。
- [`prepareResponse` 的 `waitForNodes`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/TransportClusterHealthAction.java#L430-L479)：九个分支。
- [`clusterHealth`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/health/TransportClusterHealthAction.java#L481-L523)：`Strings.EMPTY_ARRAY`、`UnassignedInfo.getNumberOfDelayedUnassigned`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/health/TransportClusterHealthAction.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `TransportClusterHealthAction`：`NAME = "cluster:monitor/health"`、`MANAGEMENT` executor、`checkBlock` 返回 `null`、`masterOperation` 按 `waitForEvents()` 分两条路、`local` 与 `unbatched` 两条路径用 `appliedState`、`executeHealth` 的零超时与 `ClusterStateObserver`、`sendResponse` 的 `setTimedOut(valid == false || timeoutState == TIMED_OUT)`、`prepareResponse` 数六项条件与 `waitForNodes` 九种写法、`clusterHealth` 缺索引时 `setStatus(RED)`。需要记住三条边界——**`waitForNodes` 的九种写法**、**`ZERO_TIMEOUT` 与 `TIMED_OUT` 是两个不同枚举值**、**`prepareResponse` 里 `waitForActiveShards` 断言不是 `DEFAULT`**。
