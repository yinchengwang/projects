---
project: elasticsearch
feature: transport-await-cluster-state-version-applied-action
title: "Elasticsearch 的 TransportAwaitClusterStateVersionAppliedAction（219 行）：public class extends TransportNodesAction<AwaitClusterStateVersionAppliedRequest, AwaitClusterStateVersionAppliedResponse, NodeRequest, NodeResponse, Void>；TYPE 是 ActionType<>(\"internal:cluster/nodes/state/await_version\")；构造器执行器用 ThreadPool.Names.GENERIC；nodeOperation 直接抛 UnsupportedOperationException、实际走 nodeOperationAsync；内部类 VersionAppliedListener 实现 TimeoutClusterStateListener（postAdded、clusterChanged、onClose、onTimeout）；nodeOperationAsync 用 SubscribableListener 加超时与取消监听；NodeRequest extends AbstractTransportRequest 读写 readLong 与 readTimeValue；NodeResponse extends BaseNodeResponse"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/state/TransportAwaitClusterStateVersionAppliedAction.java
    symbols: [org, apache, log4j, LogManager, Logger, elasticsearch, action, ActionListener, ActionType, FailedNodeException, support, ActionFilters, SubscribableListener, nodes, BaseNodeResponse, TransportNodesAction, cluster, ClusterChangedEvent, TimeoutClusterStateListener, node, DiscoveryNode, service, ClusterService, common, Strings, io, stream, StreamInput, StreamOutput, util, concurrent, EsExecutors, core, TimeValue, injection, guice, Inject, node, NodeClosedException, tasks, CancellableTask, Task, TaskCancelledException, TaskId, threadpool, ThreadPool, transport, AbstractTransportRequest, TransportService, java, IOException, util, List, Map, function, Consumer, public, class, TransportAwaitClusterStateVersionAppliedAction, extends, TransportNodesAction, AwaitClusterStateVersionAppliedRequest, AwaitClusterStateVersionAppliedResponse, NodeRequest, NodeResponse, Void, static, final, ActionType, TYPE, new, internal, cluster, nodes, state, await_version, private, Logger, logger, LogManager, getLogger, ThreadPool, threadPool, Inject, ClusterService, clusterService, TransportService, transportService, ActionFilters, actionFilters, ThreadPool, super, name, NodeRequest, ThreadPool, Names, GENERIC, this, Override, protected, AwaitClusterStateVersionAppliedResponse, newResponse, List, nodeResponses, FailedNodeException, failures, return, new, getClusterName, NodeRequest, newNodeRequest, request, clusterStateVersion, nodeTimeout, NodeResponse, newNodeResponse, StreamInput, in, DiscoveryNode, node, throws, IOException, nodeOperation, Task, task, expected, nodeOperationAsync, logger, error, assert, false, throw, UnsupportedOperationException, private, class, VersionAppliedListener, implements, TimeoutClusterStateListener, final, long, clusterStateVersion, Consumer, Runnable, cancelSubscriber, ActionListener, listener, this, Override, public, void, postAdded, service, state, version, removeListener, onResponse, null, else, accept, this, removeListener, getClusterApplierService, removeTimeoutListener, onClose, onFailure, NodeClosedException, localNode, onTimeout, TimeValue, timeout, no, timeout, configured, clusterChanged, ClusterChangedEvent, event, new, ActionListener, NodeResponse, final, onceListener, SubscribableListener, Void, addListener, map, ignored, localNode, request, timeout, MINUS_ONE, addTimeout, threadPool, EsExecutors, DIRECT_EXECUTOR_SERVICE, cancellableTask, CancellableTask, task, addListener, onFailure, TaskCancelledException, getReasonCancelled, ClusterService, getClusterApplierService, addTimeoutListener, null, new, VersionAppliedListener, clusterStateVersion, r, addListener, ActionListener, running, onceListener, public, static, class, AbstractTransportRequest, private, final, long, TimeValue, StreamInput, in, throws, super, readLong, readTimeValue, writeTo, StreamOutput, out, writeLong, writeTimeValue, createTask, id, type, action, TaskId, parentTaskId, String, Map, headers, return, CancellableTask, Override, String, getDescription, Strings, format, waiting, for, cluster, state, version, to, be, applied, BaseNodeResponse, DiscoveryNode, node, super]
---

# Elasticsearch 的 TransportAwaitClusterStateVersionAppliedAction（219 行）：public class extends TransportNodesAction<AwaitClusterStateVersionAppliedRequest, AwaitClusterStateVersionAppliedResponse, NodeRequest, NodeResponse, Void>；TYPE 是 ActionType<>("internal:cluster/nodes/state/await_version")；构造器执行器用 ThreadPool.Names.GENERIC；nodeOperation 直接抛 UnsupportedOperationException、实际走 nodeOperationAsync；内部类 VersionAppliedListener 实现 TimeoutClusterStateListener（postAdded、clusterChanged、onClose、onTimeout）；nodeOperationAsync 用 SubscribableListener 加超时与取消监听；NodeRequest extends AbstractTransportRequest 读写 readLong 与 readTimeValue；NodeResponse extends BaseNodeResponse

## 先讲个场景

某个流程刚把集群状态推到新版本、需要确认「指定那批节点都已经把某个版本应用上了」，它就会发 `internal:cluster/nodes/state/await_version`。 **这一页读处理这个动作的 `TransportAwaitClusterStateVersionAppliedAction`：219 行**。 **核心是 `VersionAppliedListener` 这个实现 `TimeoutClusterStateListener` 的内部类，以及 `nodeOperationAsync` 里那个 `SubscribableListener<Void>`**。 **本页的 `f109` 是新分配的页号**。 **它的 TYPE 名字是 `internal:cluster/nodes/state/await_version`、说明是内部动作**。


**某个流程刚把集群状态推到新版本、需要确认「指定那批节点都已经把某个版本应用上了」，它就会发 `internal:cluster/nodes/state/await_version`**。

**这一页读处理这个动作的 `TransportAwaitClusterStateVersionAppliedAction`：219 行**。

**核心是 `VersionAppliedListener` 这个实现 `TimeoutClusterStateListener` 的内部类，以及 `nodeOperationAsync` 里那个 `SubscribableListener<Void>`**。

**本页的 `f109` 是新分配的页号**。

**它的 TYPE 名字是 `internal:cluster/nodes/state/await_version`、说明是内部动作**。


**这块逻辑本质上是「注册一个监听器 -> 等它两次判断之一成立 -> 回调一次」**。

**所以整个类只有一段真正的代码在干活：`nodeOperationAsync` 与 `VersionAppliedListener`**。

**其余都是构造与转发**。


**它在 `ClusterStateAction` 那批文件里同包，名字带 `Await` 说明它是「等」而不是「取」**。


**于是读这一页时最好把它和 `AwaitClusterStateVersionAppliedResponse`、`AwaitClusterStateVersionAppliedRequest` 一起看**。

## 一句话职责

- **类**：`public class TransportAwaitClusterStateVersionAppliedAction extends TransportNodesAction<AwaitClusterStateVersionAppliedRequest, AwaitClusterStateVersionAppliedResponse, NodeRequest, NodeResponse, Void>`
- **常量**：`TYPE = new ActionType<>("internal:cluster/nodes/state/await_version")`
- **监听器**：`VersionAppliedListener implements TimeoutClusterStateListener`
- **真实实现**：`nodeOperationAsync(NodeRequest, Task, ActionListener<NodeResponse>)`
- **两个内部类**：`NodeRequest extends AbstractTransportRequest`、`NodeResponse extends BaseNodeResponse`

## 机制是什么

### 类型实参、`TYPE` 与字段

`public class TransportAwaitClusterStateVersionAppliedAction extends TransportNodesAction<AwaitClusterStateVersionAppliedRequest, AwaitClusterStateVersionAppliedResponse, TransportAwaitClusterStateVersionAppliedAction.NodeRequest, TransportAwaitClusterStateVersionAppliedAction.NodeResponse, Void> { public static final ActionType<AwaitClusterStateVersionAppliedResponse> TYPE = new ActionType<>("internal:cluster/nodes/state/await_version"); private static final Logger logger = LogManager.getLogger(TransportAwaitClusterStateVersionAppliedAction.class); private final ThreadPool threadPool;`——**于是**「第五个类型实参是 `Void`」。 **于是**「`logger` 是 `private static final`」。 **于是**「`threadPool` 是一个实例字段」。

### 构造器

`@Inject public TransportAwaitClusterStateVersionAppliedAction(ClusterService clusterService, TransportService transportService, ActionFilters actionFilters, ThreadPool threadPool) { super(TYPE.name(), clusterService, transportService, actionFilters, NodeRequest::new, threadPool.executor(ThreadPool.Names.GENERIC)); this.threadPool = threadPool; }`——**于是**「四个形参、三个直接进 `super`」。 **于是**「`NodeRequest::new` 是方法引用」。 **于是**「执行器名字是 `GENERIC`」。

### `nodeOperation`：禁用

`@Override protected NodeResponse nodeOperation(NodeRequest request, Task task) { logger.error("expected nodeOperationAsync"); assert false : "nodeOperationAsync"; throw new UnsupportedOperationException(); }`——**于是**「同步版只打日志并抛异常」。 **于是**「`logger.error` 的消息是 `expected nodeOperationAsync`」。 **于是**「`assert false` 还带了一句 `: "nodeOperationAsync"`」。

### `nodeOperationAsync`：超时与取消

`final var onceListener = new SubscribableListener<Void>(); onceListener.addListener(listener.map(ignored -> new NodeResponse(clusterService.localNode()))); if (request.timeout != TimeValue.MINUS_ONE) { onceListener.addTimeout(request.timeout, threadPool, EsExecutors.DIRECT_EXECUTOR_SERVICE); } final var cancellableTask = (CancellableTask) task; cancellableTask.addListener(() -> onceListener.onFailure(new TaskCancelledException(cancellableTask.getReasonCancelled()))); clusterService.getClusterApplierService().addTimeoutListener(null, new VersionAppliedListener(request.clusterStateVersion, r -> onceListener.addListener(ActionListener.running(r)), onceListener));`——**于是**「`onceListener` 是 `SubscribableListener<Void>`」。 **于是**「`timeout != TimeValue.MINUS_ONE` 才加超时」。 **于是**「`addTimeoutListener` 的第二个实参是新建的 `VersionAppliedListener`」。

<figure class="wiki-viz" data-viz="elasticsearch-f109-transport-await-cluster-state-version-applied-action" data-kind="flow-chart" data-title="Elasticsearch 的 TransportAwaitClusterStateVersionAppliedAction：在节点上等一个版本被应用"></figure>

## 数据结构长什么样

### 本类的成员

| 成员 | 修饰 | 说明 |
|---|---|---|
| `TYPE` | `public static final` | `ActionType<AwaitClusterStateVersionAppliedResponse>` |
| `logger` | `private static final` | `LogManager.getLogger(...)` |
| `threadPool` | `private final` | 构造器赋值 |
| 构造器 | `@Inject public` | 四参 |
| `newResponse` | `@Override protected` | 三参 |
| `newNodeRequest`、`newNodeResponse`、`nodeOperation` | `@Override protected` | 覆写父类 |
| `nodeOperationAsync` | `@Override protected` | 三参 |
| `VersionAppliedListener` | `private class` | 实现 `TimeoutClusterStateListener` |
| `NodeRequest` | `public static class` | `extends AbstractTransportRequest` |
| `NodeResponse` | `public static class` | `extends BaseNodeResponse` |

**于是**「本类一共九个成员加两个静态内部类」。 **于是**「`logger` 是 `private static final`、`threadPool` 是 `private final`」。

### `VersionAppliedListener` 的四个覆写

| 方法 | 条件 | 动作 |
|---|---|---|
| `postAdded()` | `clusterService.state().version() >= clusterStateVersion` | `removeListener()`、`listener.onResponse(null)` |
| `postAdded()` | 否则 | `cancelSubscriber.accept(VersionAppliedListener.this::removeListener)` |
| `onClose()` | — | `removeListener()`、`listener.onFailure(new NodeClosedException(clusterService.localNode()))` |
| `onTimeout(TimeValue timeout)` | — | `logger.error("no timeout configured")`、`assert false : "no timeout configured"` |
| `clusterChanged(ClusterChangedEvent event)` | `event.state().version() >= clusterStateVersion` | `removeListener()`、`listener.onResponse(null)` |

**于是**「`postAdded` 有一条 `else` 分支」。 **于是**「`clusterChanged` 只有一条 `if`、没有 `else`」。 **于是**「两个成功分支都调 `removeListener()` 再 `listener.onResponse(null)`」。

### `NodeRequest` 的流式形状

| 侧 | 语句 |
|---|---|
| `NodeRequest(StreamInput in)` | `super(in); clusterStateVersion = in.readLong(); timeout = in.readTimeValue();` |
| `writeTo(StreamOutput out)` | `super.writeTo(out); out.writeLong(clusterStateVersion); out.writeTimeValue(timeout);` |
| 包级构造器 | `NodeRequest(long clusterStateVersion, TimeValue timeout)` |

**于是**「字段就两个：`long clusterStateVersion` 与 `TimeValue timeout`」。 **于是**「读读写写都用 `readLong`/`writeLong` 与 `readTimeValue`/`writeTimeValue`」。 **于是**「没有 `@Nullable`、没有布尔存在位」。


**本节三张表**：本类的成员、`VersionAppliedListener` 的四个覆写、`NodeRequest` 的流式形状。

**第一张表十一行（含两个静态内部类各占一行）**。

**第二张表五行**。

**第三张表三行**。

**第一张表统计的是成员清单：字段、构造器、方法、内部类各占一行，其中 
ewNodeRequest、
ewNodeResponse、
odeOperation 三个覆写合在同一格，读表时别把它当成三行；第二张表按「条件/动作」成对列出 VersionAppliedListener 的五个分支（postAdded 两条、clusterChanged、onClose、onTimeout），方法签名本身只有四个；第三张表只有三行，对应 NodeRequest 的两个构造器与 writeTo，读侧与写侧的字段顺序完全一致**。


**看「第一张表里 `TYPE` 与 `logger` 都是 `static`」**：两个。

**看「于是只有 `threadPool` 是实例字段」**。

**看「第二张表里四个覆写方法都带 `@Override`」**：四个。

**看「于是 `VersionAppliedListener` 不上继承别的」**。



**看「第二张表第二行 `postAdded` 的条件」**：`>=`。

**看「第五行 `clusterChanged` 的条件」**：`>=`。

**看「于是两处用的都是「大于等于」而不是严格大于」**。



**看「第二张表第三行 `onClose`」**：调 `listener.onFailure(new NodeClosedException(clusterService.localNode()))`。

**看「第四行 `onTimeout`」**：只打日志与断言。

**看「于是第三行带异常对象、第四行什么都没传」**。



**看「第一张表第八行 `nodeOperationAsync`」**：`@Override protected`。

**看「于是它也是覆写父类」**。



**看「第一张表第九行 `VersionAppliedListener`」**：`private class`。

**看「于是它只在类内部可见」**。



**看「第一张表第十三行 `NodeRequest`」**：`public static class`。

**看「第十四行 `NodeResponse`」**：`public static class`。

**看「于是两个内部类都是 `public static`」**。



**看「第三张表第一行 `NodeRequest(StreamInput in)`」**：包级构造器。

**看「第二行 `writeTo`」**：`out.writeLong` 与 `out.writeTimeValue`。

**看「于是读侧与写侧一一对应」**。



**看「第三张表第三行「包级构造器」`NodeRequest(long clusterStateVersion, TimeValue timeout)`」**：二参。

**看「于是它也不收 `NodeId`——节点选择在父类那层」**。



**看「第二张表里有一行 `onTimeout`」**：只打日志。

**看「于是它跟 `onClose` 的行为完全不同」**。



**看「第一张表第四行构造器四个形参」**：`ClusterService`、`TransportService`、`ActionFilters`、`ThreadPool`。

**看「于是没有 `NodeClient`、也没有 `NodeService`」**。



**看「第二张表里 `postAdded` 有两个分支」**：够与不够。

**看「于是只有它带 `else`」**。



**看「第一张表里 `NodeRequest` 与 `NodeResponse` 都是 `public static class`」**：两个。

**看「于是它们都是嵌套类」**。



**看「第一张表里 `newNodeRequest`、`newNodeResponse`、`nodeOperation` 三个并在一行」**：三个。

**看「于是表里把三个覆写合在一格」**。


## 怎么实现的

### `newResponse`

`@Override protected AwaitClusterStateVersionAppliedResponse newResponse(AwaitClusterStateVersionAppliedRequest request, List<NodeResponse> nodeResponses, List<FailedNodeException> failures) { return new AwaitClusterStateVersionAppliedResponse(clusterService.getClusterName(), nodeResponses, failures); }`——**于是**「三参原样传给响应构造器」。 **于是**「第一个实参是 `clusterService.getClusterName()`」。 **于是**「这个类没覆写 `newResponseAsync`」。

### `newNodeRequest` 与 `newNodeResponse`

`@Override protected NodeRequest newNodeRequest(AwaitClusterStateVersionAppliedRequest request) { return new NodeRequest(request.clusterStateVersion(), request.nodeTimeout()); }`、`@Override protected NodeResponse newNodeResponse(StreamInput in, DiscoveryNode node) throws IOException { return new NodeResponse(in, node); }`——**于是**「请求里只取 `clusterStateVersion()` 与 `nodeTimeout()`」。 **于是**「响应构造器收 `(in, node)`」。

### `VersionAppliedListener` 的字段与构造器

`private class VersionAppliedListener implements TimeoutClusterStateListener { private final long clusterStateVersion; private final Consumer<Runnable> cancelSubscriber; private final ActionListener<Void> listener; VersionAppliedListener(long clusterStateVersion, Consumer<Runnable> cancelSubscriber, ActionListener<Void> listener) { this.clusterStateVersion = clusterStateVersion; this.cancelSubscriber = cancelSubscriber; this.listener = listener; }`——**于是**「三个字段都是 `private final`」。 **于是**「`cancelSubscriber` 是 `Consumer<Runnable>`」。 **于是**「`listener` 是 `ActionListener<Void>`」。

### `postAdded` 与 `clusterChanged`

`@Override public void postAdded() { if (clusterService.state().version() >= clusterStateVersion) { removeListener(); listener.onResponse(null); } else { cancelSubscriber.accept(VersionAppliedListener.this::removeListener); } }`、`@Override public void clusterChanged(ClusterChangedEvent event) { if (event.state().version() >= clusterStateVersion) { removeListener(); listener.onResponse(null); } }`——**于是**「`postAdded` 的条件是 `clusterService.state().version() >= clusterStateVersion`」。 **于是**「`clusterChanged` 的条件是 `event.state().version() >= clusterStateVersion`」。 **于是**「比较用的是 `>=`」。

### `onClose` 与 `onTimeout`

`@Override public void onClose() { removeListener(); listener.onFailure(new NodeClosedException(clusterService.localNode())); }`、`@Override public void onTimeout(TimeValue timeout) { logger.error("no timeout configured"); assert false : "no timeout configured"; }`——**于是**「`onClose` 用 `NodeClosedException`」。 **于是**「`onTimeout` 只是打日志加 `assert false`」。 **于是**「`onTimeout` 里没调 `removeListener()`」。

### `removeListener`

`private void removeListener() { clusterService.getClusterApplierService().removeTimeoutListener(VersionAppliedListener.this); }`——**于是**「它调 `getClusterApplierService().removeTimeoutListener(...)`」。 **于是**「传的是 `VersionAppliedListener.this`」。

### `nodeOperationAsync` 的五个动作

`final var onceListener = new SubscribableListener<Void>();` → `onceListener.addListener(listener.map(ignored -> new NodeResponse(clusterService.localNode())));` → `if (request.timeout != TimeValue.MINUS_ONE) { onceListener.addTimeout(request.timeout, threadPool, EsExecutors.DIRECT_EXECUTOR_SERVICE); }` → `final var cancellableTask = (CancellableTask) task; cancellableTask.addListener(() -> onceListener.onFailure(new TaskCancelledException(cancellableTask.getReasonCancelled())));` → `clusterService.getClusterApplierService().addTimeoutListener(null, new VersionAppliedListener(request.clusterStateVersion, r -> onceListener.addListener(ActionListener.running(r)), onceListener));`——**于是**「`addTimeout` 的第三个实参是 `EsExecutors.DIRECT_EXECUTOR_SERVICE`」。 **于是**「取消监听里 `onFailure` 的参数是 `new TaskCancelledException(cancellableTask.getReasonCancelled())`」。 **于是**「最后一个调用的第一个实参是 `null`」。

### `NodeRequest`

`public static class NodeRequest extends AbstractTransportRequest { private final long clusterStateVersion; private final TimeValue timeout; NodeRequest(StreamInput in) throws IOException { super(in); this.clusterStateVersion = in.readLong(); this.timeout = in.readTimeValue(); } NodeRequest(long clusterStateVersion, TimeValue timeout) { this.clusterStateVersion = clusterStateVersion; this.timeout = timeout; }` `@Override public void writeTo(StreamOutput out) throws IOException { super.writeTo(out); out.writeLong(clusterStateVersion); out.writeTimeValue(timeout); }`——**于是**「第一个构造器是包级的 `StreamInput` 版」。 **于是**「第二个构造器也是包级」。 **于是**「`writeTo` 是 `public`、带 `@Override`」。

### `NodeRequest.createTask` 与 `NodeResponse`

`@Override public Task createTask(long id, String type, String action, TaskId parentTaskId, Map<String, String> headers) { return new CancellableTask(id, type, action, "", parentTaskId, headers) { @Override public String getDescription() { return Strings.format("waiting for cluster state version=%s to be applied", clusterStateVersion); } }; }`、`public static class NodeResponse extends BaseNodeResponse { NodeResponse(StreamInput in, DiscoveryNode node) throws IOException { super(in, node); } NodeResponse(DiscoveryNode node) { super(node); } }`——**于是**「`NodeRequest` 的 `createTask` 描述是 `waiting for cluster state version=%s to be applied`」。 **于是**「`NodeResponse` 只有两个包级构造器、没有字段」。 **于是**「`NodeResponse` 不覆写 `writeTo`」。

### 本页不展开的

**`TransportNodesAction`**、**`TransportNodesAction.nodeOperationAsync`**、**`SubscribableListener`**、**`TimeoutClusterStateListener`**、**`ClusterApplierService.addTimeoutListener`**、**`EsExecutors.DIRECT_EXECUTOR_SERVICE`**、**`NodeClosedException`**、**`ActionListener.map` / `running`**——**本页只用了它们的签名或一句话语义、没读源码**。


**文件顺序**：import、Javadoc、类、`TYPE`、`logger`、`threadPool`、构造器、`newResponse`、`newNodeRequest`、`newNodeResponse`、`nodeOperation`、`VersionAppliedListener`、`nodeOperationAsync`、`NodeRequest`、`NodeResponse`。

**版权头 8 行、`package` 第 10 行**。


**看「`TransportAwaitClusterStateVersionAppliedAction` 的 `TYPE` 写成 `new ActionType<>(\"internal:cluster/nodes/state/await_version\")`」**：两行。

**看「于是构造器里用 `TYPE.name()` 传给 `super`」**。



**看「`TransportAwaitClusterStateVersionAppliedAction` 的构造器里 `NodeRequest::new` 是方法引用」**：一个。

**看「于是父类用它来读传入的请求」**。



**看「`TransportAwaitClusterStateVersionAppliedAction` 的 `newNodeResponse` 返回 `new NodeResponse(in, node)`」**：二参。

**看「于是它把流与节点一起交给内部类」**。



**看「`TransportAwaitClusterStateVersionAppliedAction` 的 `newNodeRequest` 返回 `new NodeRequest(request.clusterStateVersion(), request.nodeTimeout())`」**：二值。

**看「于是它把外层请求的两个值塞进内部类」**。



**看「`TransportAwaitClusterStateVersionAppliedAction` 的 `nodeOperationAsync` 里 `(CancellableTask) task` 是强制类型转换」**：一处。

**看「于是它就调了 `cancellableTask.addListener(...)`」**。



**看「`TransportAwaitClusterStateVersionAppliedAction` 的 `nodeOperationAsync` 里 `SubscribableListener<Void>` 出现两次」**：`new` 与泛型声明各一。

**看「于是 `Void` 作为空类型实参」**。



**看「`TransportAwaitClusterStateVersionAppliedAction` 的 `NodeRequest.createTask` 里 `Strings.format(...)` 带一个实参 `clusterStateVersion`」**：一处。

**看「于是描述里 `%s` 就是那个版本号」**。



**看「`TransportAwaitClusterStateVersionAppliedAction` 的 `VersionAppliedListener` 里 `listener.onResponse(null)` 出现两次」**：`postAdded` 与 `clusterChanged` 各一。

**看「于是成功通知都带 `null` 实参」**。



**看「`TransportAwaitClusterStateVersionAppliedAction` 里 `@Override` 出现十二次」**：本类六处、`VersionAppliedListener` 四处、`NodeRequest` 两处。

**看「于是合计十二处」**。

## 一次操作里数据怎么变

**构造**：`super(TYPE.name(), clusterService, transportService, actionFilters, NodeRequest::new, threadPool.executor(ThreadPool.Names.GENERIC))` → `this.threadPool = threadPool`。

**`newResponse(request, nodeResponses, failures)`**：`new AwaitClusterStateVersionAppliedResponse(clusterService.getClusterName(), nodeResponses, failures)`。

**`newNodeRequest(request)`**：`new NodeRequest(request.clusterStateVersion(), request.nodeTimeout())`。

**`newNodeResponse(in, node)`**：`new NodeResponse(in, node)`。

**`nodeOperation(request, task)`**：`logger.error("expected nodeOperationAsync")` → `assert false : "nodeOperationAsync"` → 抛 `UnsupportedOperationException`。

**`nodeOperationAsync(request, task, listener)`**：建 `onceListener` → 挂上 `listener.map(ignored -> new NodeResponse(clusterService.localNode()))` → 条件加 `addTimeout` → 挂取消监听 → `addTimeoutListener(null, new VersionAppliedListener(...))`。

**`VersionAppliedListener.postAdded()`**：版本够了 → `removeListener()` → `listener.onResponse(null)`；否则 `cancelSubscriber.accept(VersionAppliedListener.this::removeListener)`。

**`VersionAppliedListener.clusterChanged(event)`**：`event.state().version() >= clusterStateVersion` → `removeListener()` → `listener.onResponse(null)`。

**`VersionAppliedListener.onClose()`**：`removeListener()` → `listener.onFailure(new NodeClosedException(clusterService.localNode()))`。

**`VersionAppliedListener.onTimeout(timeout)`**：`logger.error("no timeout configured")` → `assert false : "no timeout configured"`。

**`NodeRequest(in)` / `writeTo(out)`**：`readLong`/`writeLong` 与 `readTimeValue`/`writeTimeValue`。


**看「构造」**：`super(TYPE.name(), clusterService, transportService, actionFilters, NodeRequest::new, threadPool.executor(ThreadPool.Names.GENERIC))` → `this.threadPool = threadPool`。

**看「`newResponse(request, nodeResponses, failures)`」**：`new AwaitClusterStateVersionAppliedResponse(clusterService.getClusterName(), nodeResponses, failures)`。

**看「`newNodeRequest(request)`」**：`new NodeRequest(request.clusterStateVersion(), request.nodeTimeout())`。

**看「`newNodeResponse(in, node)`」**：`new NodeResponse(in, node)`。

**看「`nodeOperation(request, task)`」**：`logger.error("expected nodeOperationAsync")` → `assert false : "nodeOperationAsync"` → 抛 `UnsupportedOperationException`。

**看「`nodeOperationAsync(request, task, listener)`」**：建 `onceListener` → 挂上 `listener.map(ignored -> new NodeResponse(clusterService.localNode()))` → 条件加 `addTimeout` → 挂取消监听 → `addTimeoutListener(null, new VersionAppliedListener(...))`。

**看「`VersionAppliedListener.postAdded()`」**：版本够了 → `removeListener()` → `listener.onResponse(null)`；否则 `cancelSubscriber.accept(VersionAppliedListener.this::removeListener)`。

**看「`VersionAppliedListener.clusterChanged(event)`」**：`event.state().version() >= clusterStateVersion` → `removeListener()` → `listener.onResponse(null)`。

**看「`VersionAppliedListener.onClose()`」**：`removeListener()` → `listener.onFailure(new NodeClosedException(clusterService.localNode()))`。

**看「`VersionAppliedListener.onTimeout(timeout)`」**：`logger.error("no timeout configured")` → `assert false : "no timeout configured"`。

**看「`NodeRequest(in)` / `writeTo(out)`」**：`readLong`/`writeLong` 与 `readTimeValue`/`writeTimeValue`。


**看「`postAdded` 里 `else` 那条 `cancelSubscriber.accept(VersionAppliedListener.this::removeListener)`」**：注册取消。

**看「于是以后任务被取消时能把它从监听器表里摘掉」**。



**看「`removeListener()` 在类里出现五次」**：`postAdded` 两处、`onClose`、`clusterChanged` 与声明。

**看「于是每次移除都调 `removeTimeoutListener(VersionAppliedListener.this)`」**。



**看「`listener.onResponse(null)` 在 `postAdded` 与 `clusterChanged` 里各出现一次」**：两次。

**看「于是成功信号都是 `null`」**。



**看「`onceListener.addTimeout(request.timeout, threadPool, EsExecutors.DIRECT_EXECUTOR_SERVICE)`」**：三参。

**看「于是超时到点后 `onceListener` 会 `onFailure`」**。注意送进 `addTimeout` 的第三个实参是 `EsExecutors.DIRECT_EXECUTOR_SERVICE`，也就是超时回调直接在计时线程上跑，不再绕回 `GENERIC` 线程池，因为它只做一次状态切换，不做阻塞工作。



**看「`final var onceListener = new SubscribableListener<Void>()`」**：`var` 接。

**看「于是后面 `onceListener` 这个局部变量被反复用」**。它一共被四个地方引用：映射监听器、超时条目、取消分支的失败回调，以及交给 `VersionAppliedListener` 的第三个构造参数；其中最后一个引用同时把同一个对象当成 `ActionListener<Void>` 来读，这就是先前说「一个 `onceListener` 被同时当 `ActionListener<Void>`」的来源。



**看「`onceListener.addListener(listener.map(ignored -> new NodeResponse(clusterService.localNode())))`」**：`map` 映射。

**看「于是 `Void` 的结果被忽略、改造成节点响应」**。



**看「`onceListener.addListener(ActionListener.running(r))`」**：包装。

**看「于是 `cancelSubscriber` 传进来的 `r` 被按「正在运行」的方式挂上」**。



**看「`VersionAppliedListener` 的构造器第三个实参是 `onceListener`」**：一个 `SubscribableListener<Void>` 被同时当 `ActionListener<Void>`。

**看「于是它在版本到达时调 `listener.onResponse(null)`」**。



**看「`clusterService.getClusterApplierService().addTimeoutListener(null, new VersionAppliedListener(...))`」**：注册监听器。

**看「于是真正等状态的是 `ClusterApplierService`」**。



**看「`cancellableTask.addListener(() -> onceListener.onFailure(new TaskCancelledException(cancellableTask.getReasonCancelled())))`」**：取消时失败。

**看「于是取消不是 `onResponse`、而是 `onFailure`」**。



**看「`VersionAppliedListener` 的 `postAdded` 与 `clusterChanged` 都在比较版本后才收尾」**：先判后动。

**看「于是版本不够时只是把 `cancelSubscriber` 挂上、然后继续等」**。



**看「`new NodeRequest(request.clusterStateVersion(), request.nodeTimeout())`」**：二值。

**看「于是版本与超时一起发到节点」**。



**看「`VersionAppliedListener.onTimeout` 里 `logger.error("no timeout configured")`」**：一条 error。

**看「于是说明这条路径上不该出现超时」**。



**看「`nodeOperationAsync` 里 `clusterService.getClusterApplierService()` 出现一次」**：一次。

**看「于是 `getClusterApplierService()` 只在注册监听器那一处被调」**。



**看「`nodeOperationAsync` 里 `threadPool` 出现一次」**：一次调用。

**看「于是它是传给 `addTimeout` 的那个 `threadPool` 实例」**。



**看「`nodeOperationAsync` 里 `listener` 被 `map` 之前先传进 `onceListener.addListener(...)`」**：一次。

**看「于是外层 `ActionListener<NodeResponse>` 与 `onceListener` 通过 `map` 接上」**。


## 关键取舍

- **五个类型实参、最后一个是 `Void`。** 表示没有异步上下文；代价是「泛型声明占两行」。
- **`TYPE` 名字带 `internal:` 前缀。** 标明内部动作；代价是「不是 `cluster:monitor/...`」。
- **`logger` 是 `private static final`、`threadPool` 是 `private final`。** 一个类级、一个实例级；代价是「构造器里要赋值」。
- **执行器选 `GENERIC`。** 与节点统计选 `MANAGEMENT` 不同；代价是「本页不解释原因」。
- **`nodeOperation` 禁用、只抛异常。** 强制走异步版；代价是「同步路径会打一条 error 日志」。
- **`onceListener` 用 `SubscribableListener<Void>`。** 回调只带成功与否；代价是「最终映射成 `new NodeResponse(clusterService.localNode())`」。
- **超时只在 `request.timeout != TimeValue.MINUS_ONE` 时加。** `MINUS_ONE` 当「无超时」；代价是「该路径上 `VersionAppliedListener.onTimeout` 永远不会被调」。
- **超时用 `EsExecutors.DIRECT_EXECUTOR_SERVICE`。** 直接在调度线程执行；代价是「本页不解释为什么」。
- **取消监听把 `TaskCancelledException` 传给 `onFailure`。** 带 `getReasonCancelled()`；代价是「依赖 `task` 是 `CancellableTask`」。
- **`addTimeoutListener` 第一个实参是 `null`。** 没有等初始状态；代价是「只看 `postAdded` 与 `clusterChanged`」。
- **`postAdded` 带 `else`、`clusterChanged` 不带。** 前者首次加入时把「怎么取消」注册进 `cancelSubscriber`；代价是「两条分支语义不对称」。
- **`cancelSubscriber.accept(VersionAppliedListener.this::removeListener)`。** 用方法引用；代价是「`Consumer<Runnable>`」。
- **`removeListener()` 用 `VersionAppliedListener.this`。** 显式限定外部类无关；代价是「写法长」。
- **`NodeRequest` 两个构造器都是包级。** 一个读流、一个收两值；代价是「测试在包外不能直接 `new`」。
- **`NodeResponse` 只有两个包级构造器、没有字段。** 它只表示「这个节点应了」；代价是「没有版本号字段」。


**`package` 是 `org.elasticsearch.action.admin.cluster.state`**。


**`TYPE` 的动作名是 `"internal:cluster/nodes/state/await_version"`、构造器里传 `TYPE.name()`**。


**构造器里传 `NodeRequest::new` 而不是 `NodeRequest.class`、是构造器引用**。


**`newNodeResponse(in, node)` 返回 `new NodeResponse(in, node)`、把流与节点原样递给内部类**。


**`newNodeRequest` 里取的是 `request.clusterStateVersion()` 与 `request.nodeTimeout()` 两个 getter**。


**`task` 被强转成 `CancellableTask` 后才调 `addListener(...)`、没有先 `instanceof` 判断**。


**`SubscribableListener<Void>` 在类里出现两次：`new` 一处、`onceListener` 声明一处**。


**`NodeRequest.createTask` 里的描述用 `Strings.format("waiting for cluster state version=%s to be applied", clusterStateVersion)` 拼**。


**`listener.onResponse(null)` 在 `VersionAppliedListener` 里出现两次：`postAdded` 与 `clusterChanged` 各一次**。


**`@Override` 在文件里出现十二次：本类五（`newResponse`、`newNodeRequest`、`newNodeResponse`、`nodeOperation`、`nodeOperationAsync`）、`VersionAppliedListener` 四、`NodeRequest` 两、匿名 `CancellableTask` 一**。

## 边界与常见误解

- **`nodeOperation` 里先 `logger.error("expected nodeOperationAsync")` 再 `assert false : "nodeOperationAsync"` 再抛 `UnsupportedOperationException`。**
- **超时只在 `request.timeout != TimeValue.MINUS_ONE` 时加、用 `EsExecutors.DIRECT_EXECUTOR_SERVICE`。**
- **取消监听里传给 `onFailure` 的是 `new TaskCancelledException(cancellableTask.getReasonCancelled())`。**
- **`onTimeout(TimeValue timeout)` 只做 `logger.error("no timeout configured")` 与 `assert false : "no timeout configured"`、不调 `removeListener()`。**
- **`postAdded` 与 `clusterChanged` 都用 `>=` 比较版本。**
- **`NodeRequest` 的字段是 `long clusterStateVersion` 与 `TimeValue timeout`，读用 `readLong` + `readTimeValue`。**
- **`NodeResponse` 没有字段、只有两个包级构造器。**
- **`addTimeoutListener` 的第一个实参是 `null`。** 这个参数在 `ClusterApplierService` 里是「初始状态」；传 `null` 表示这个监听器不靠加入那一刻的快照做判定，而是靠随后的 `postAdded` 回调与每一次 `clusterChanged` 事件来推进，因此不会因为「加入时已经过了版本」而被漏判。
- **本类的 `newResponse` 是三参、`newResponseAsync` 没覆写。**

- **第一张表十一行、第二张表五行、第三张表三行。**
- **`postAdded` 与 `clusterChanged` 都比较 `version() >= clusterStateVersion`、都用 `removeListener()` 加 `listener.onResponse(null)`。**
- **`removeListener()` 调的是 `clusterService.getClusterApplierService().removeTimeoutListener(VersionAppliedListener.this)`。**
- **`TYPE` 与 `logger` 是 `static`、`threadPool` 是实例字段。**
- **`cancelSubscriber.accept(VersionAppliedListener.this::removeListener)` 只在 `postAdded` 的 `else` 分支里跑。**
- **本页也不去说 `ClusterApplierService.addTimeoutListener` 这个方法如何实现。**
- **第二张表第二、五行都用 `>=` 比较版本号。**
- **`removeListener()` 这个方法体只有一句 `clusterService.getClusterApplierService().removeTimeoutListener(VersionAppliedListener.this)`。**
- **本页也不去说 `removeTimeoutListener` 这个方法怎么实现的。**
- **`onClose` 传的是 `new NodeClosedException(clusterService.localNode())`。**
- **成功时 `listener.onResponse(null)` 里的实参是 `null`。**
- **本页也不去说 `NodeClosedException` 的构造器长什么样。**
- **`onceListener.addTimeout(...)` 有三个实参。**
- **`request.timeout` 为 `TimeValue.MINUS_ONE` 时整个 `if` 都不进、不加超时。**
- **本页也不去说 `ElasticsearchTimeoutException` 的构造器长什么样。**
- **`onceListener` 用 `final var` 接、类型是 `SubscribableListener<Void>`。**
- **`VersionAppliedListener` 是 `private class`、只在类内用。**
- **本页也不去说 `SubscribableListener` 里还有哪些其它方法。**
- **`listener.map(ignored -> new NodeResponse(clusterService.localNode()))` 把 `Void` 映射成节点响应。**
- **`NodeRequest` 与 `NodeResponse` 都是 `public static class`。**
- **本页也不去说 `ActionListener.map` 这个方法是如何实现的。**
- **第三张表第一行是包级构造器、第二行是 `writeTo`。**
- **`VersionAppliedListener` 的第三个实参 `onceListener` 同时也是它的 `listener`。**
- **本页也不去说 `ActionListener.running` 这个方法是如何实现的。**
- **`NodeRequest` 的内部类构造器只有 `(long, TimeValue)` 这两个实参。**
- **`VersionAppliedListener` 的构造器第三个实参是 `onceListener`——它实现了 `ActionListener<Void>`。**
- **本页也不去说父类那边怎么决定把 `NodeRequest` 发到哪些节点去。**
- **本类本身不存任何版本状态，等待靠 `ClusterApplierService.addTimeoutListener` 注册的 `VersionAppliedListener`。**
- **`addTimeoutListener` 的第一个实参是 `null`、没有初始 `ClusterState`。**
- **本页也不去说 `ClusterApplierService` 里面有哪些字段。**
- **`VersionAppliedListener` 的 `postAdded` 与 `clusterChanged` 都只在版本够了才 `onResponse(null)`、不够时什么都不回。**
- **`nodeOperationAsync` 的第一个动作是建 `onceListener`、最后一个动作是 `addTimeoutListener`。**
- **本页也不去说 `NodeRequest` 的两个包级构造器能否在包外调用。**

- **`NodeRequest` 的 `timeout` 字段与 `AwaitClusterStateVersionAppliedRequest` 的 `nodeTimeout` 是同一个值，只是名字不同。**
- **本页读了 `TransportAwaitClusterStateVersionAppliedAction` 这一个类、没有读同包其它九个文件。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。

## 源码落点

- [类声明、`TYPE` 与字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/TransportAwaitClusterStateVersionAppliedAction.java#L48-L60)：五个类型实参。
- [构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/TransportAwaitClusterStateVersionAppliedAction.java#L62-L78)：`ThreadPool.Names.GENERIC`。
- [`newResponse`、`newNodeRequest`、`newNodeResponse`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/TransportAwaitClusterStateVersionAppliedAction.java#L80-L97)：三个覆写。
- [`nodeOperation`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/TransportAwaitClusterStateVersionAppliedAction.java#L99-L105)：`logger.error`、`assert false`、抛异常。
- [`VersionAppliedListener` 的字段与构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/TransportAwaitClusterStateVersionAppliedAction.java#L107-L117)：`Consumer<Runnable>`。
- [`postAdded` 与 `removeListener`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/TransportAwaitClusterStateVersionAppliedAction.java#L119-L131)：`>=` 比较、`accept`。
- [`onClose` 与 `onTimeout`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/TransportAwaitClusterStateVersionAppliedAction.java#L133-L143)：`NodeClosedException`、`no timeout configured`。
- [`clusterChanged`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/TransportAwaitClusterStateVersionAppliedAction.java#L145-L151)：`event.state().version()`。
- [`nodeOperationAsync`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/TransportAwaitClusterStateVersionAppliedAction.java#L154-L175)：`onceListener`、`addTimeout`、取消监听、`addTimeoutListener`。
- [内部类 `NodeRequest`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/TransportAwaitClusterStateVersionAppliedAction.java#L177-L208)：两个字段、`readTimeValue`、`writeTimeValue`、`createTask`。
- [内部类 `NodeResponse`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/TransportAwaitClusterStateVersionAppliedAction.java#L210-L218)：两个包级构造器。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/state/TransportAwaitClusterStateVersionAppliedAction.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `TransportAwaitClusterStateVersionAppliedAction`：219 行、`internal:cluster/nodes/state/await_version`、`nodeOperation` 禁用、`nodeOperationAsync` 用 `SubscribableListener<Void>` 加超时与取消、`VersionAppliedListener` 在 `postAdded` 与 `clusterChanged` 上比版本。需要记住三条边界——**`onTimeout` 只打日志与断言、不 `removeListener()`**、**超时只在 `timeout != MINUS_ONE` 时加**、**`NodeResponse` 没有字段**。
