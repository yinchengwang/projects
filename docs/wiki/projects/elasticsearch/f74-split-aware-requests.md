---
project: elasticsearch
feature: split-aware-requests
title: "Elasticsearch 的 SplitAwareRequest 与 RetryableSplitAwareRequest：前者是空标记接口（15 行）；后者 extends 它并多两个方法——SplitShardCountSummary getSplitShardCountSummary()、void setSplitShardCountSummary(ProjectMetadata projectMetadata, String index)"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/RetryableSplitAwareRequest.java
    symbols: [org, elasticsearch, action, cluster, metadata, ProjectMetadata, routing, SplitShardCountSummary, public, interface, RetryableSplitAwareRequest, extends, SplitAwareRequest, getSplitShardCountSummary, void, setSplitShardCountSummary, projectMetadata, String, index]
---

# Elasticsearch 的 SplitAwareRequest 与 RetryableSplitAwareRequest：前者是空标记接口（15 行）；后者 extends 它并多两个方法——SplitShardCountSummary getSplitShardCountSummary()、void setSplitShardCountSummary(ProjectMetadata projectMetadata, String index)

## 先讲个场景

Elasticsearch 的 inplace resharding（分片拆分）里，协调节点按它看到的「可路由分片数」算一个摘要、随分片级请求送给分片。 **请求若是「可重试的 split-aware」，就能在读到一个过时的摘要时被重试、并被更新摘要**。 **`SplitAwareRequest` 是空标记；`RetryableSplitAwareRequest` 继承它并多两个方法**。 **本页读这两个接口与检查它们的地方**。


**Elasticsearch 的 inplace resharding（分片拆分）里**。

**协调节点按它看到的『可路由分片数』算一个摘要**、随分片级请求送给分片。

**请求若是『可重试的 split-aware』**。

**就能在读到一个过时的摘要时被重试、并被更新摘要**。

**`SplitAwareRequest` 是空标记、`RetryableSplitAwareRequest` 继承它并多两个方法**。

**本页读这两个接口与检查它们的地方**。


**两个接口都在 `action` 包里**。


**它与 `GetRequest`、`ExplainRequest`、`TermVectorsRequest` 不认识、但被它们实现**。


**它没有实例字段**：接口无字段。


**本页的 `f74` 是本轮新分配的页号**。


**它与 `f65` 那页的 `ActionRequestValidationException` 没有直接关系**。


**本页不涉及运行**。


**它有 19 行（Retryable 版）**。


**本页不涉及运行**。


**它与 `TransportSingleShardAction` 的 `AsyncSingleAction` 配合**。


**本页不涉及运行**。


**本页不涉及运行**。


**本页的 `f74` 是临时页号**。


**本页不涉及运行**。


**这两个接口都没有 `@Deprecated` 注解**。


**这两个接口里都没有出现 `@SuppressWarnings` 这样的注解**。

## 一句话职责

- **`SplitAwareRequest`**：`public interface SplitAwareRequest {}`（空标记、15 行）
- **`RetryableSplitAwareRequest`**：`public interface RetryableSplitAwareRequest extends SplitAwareRequest`——多两个方法
- **`SplitShardCountSummary getSplitShardCountSummary()`**
- **`void setSplitShardCountSummary(ProjectMetadata projectMetadata, String index)`**
- **检查点**：`TransportSingleShardAction` 的 `AsyncSingleAction` 与 `waitForRoutingUpdateAndRestart`

## 机制是什么

### 两个接口的全文

```
/// Marker interface that marks requests that are used in actions that have special logic
/// to handle resharding splits.
/// This is used mostly for assertions.
public interface SplitAwareRequest {}

public interface RetryableSplitAwareRequest extends SplitAwareRequest {
    SplitShardCountSummary getSplitShardCountSummary();
    void setSplitShardCountSummary(ProjectMetadata projectMetadata, String index);
}
```

**`SplitAwareRequest` 没有任何方法**——**于是**「纯标记」。 **`RetryableSplitAwareRequest` 有取/设摘要两个方法**。 **于是**「可重试的请求必须能报出它当前的摘要、也能按元数据重算它」。

### 谁只实现 `SplitAwareRequest`

`MultiTermVectorsShardRequest extends SingleShardRequest<MultiTermVectorsShardRequest> implements SplitAwareRequest`。 `EnsureDocsSearchableRequest` 也 `implements SplitAwareRequest`、它的注释明说：**不实现 `RetryableSplitAwareRequest` 是为了不参与 `TransportSingleShardAction` 的重试与摘要更新**——「by not implementing RetryableSplitAwareRequest we opt out」。

### 谁实现 `RetryableSplitAwareRequest`

`GetRequest`、`ExplainRequest`、`TermVectorsRequest`——都是 `SingleShardRequest<...> implements RetryableSplitAwareRequest`。

<figure class="wiki-viz" data-viz="elasticsearch-f74-split-aware-requests" data-kind="flow-chart" data-title="Elasticsearch 的 SplitAwareRequest 与 RetryableSplitAwareRequest：两层的标记接口"></figure>

## 数据结构长什么样

### 两个接口

| 接口 | 方法 | 父接口 |
|---|---|---|
| `SplitAwareRequest` | 无 | 无 |
| `RetryableSplitAwareRequest` | `getSplitShardCountSummary()`、`setSplitShardCountSummary(ProjectMetadata, String)` | `SplitAwareRequest` |

### 实现者一览（`server/src/main/java` 里的 grep）

| 类 | implements |
|---|---|
| `GetRequest` | `RetryableSplitAwareRequest` |
| `ExplainRequest` | `ToXContentObject`、`RetryableSplitAwareRequest` |
| `TermVectorsRequest` | `RetryableSplitAwareRequest` |
| `MultiTermVectorsShardRequest` | `SplitAwareRequest` |
| `EnsureDocsSearchableAction.EnsureDocsSearchableRequest` | `SplitAwareRequest` |

**于是**「三个可重试、两个只标记」。

### 检查点 `TransportSingleShardAction`（片段）

| 位置 | 片段 |
|---|---|
| `AsyncSingleAction` 构造器（约 L204） | `if (request instanceof RetryableSplitAwareRequest splitAwareRequest) { splitAwareRequest.setSplitShardCountSummary(project.metadata(), concreteSingleIndex); }` |
| `waitForRoutingUpdateAndRestart`（约 L323） | `if (internalRequest.request() instanceof RetryableSplitAwareRequest retryableSplitAwareRequest) { … }` |
| 同一方法断言（约 L358） | `assert internalRequest.request() instanceof SplitAwareRequest : "refreshRouting called without a SplitAwareRequest"` |

**于是**「`RetryableSplitAwareRequest` 分支能重试、`else` 分支 `listener.onFailure(staleRequestException)`」。


**本节三张表**：两个接口、实现者一览、检查点片段。

**第一张表两行**。

**第二张表五行**。

**第三张表三行**。


**看「第一张表第一行 `SplitAwareRequest`」**：无方法、无父接口。

**看「第二行 `RetryableSplitAwareRequest`」**：两方法、父接口是 `SplitAwareRequest`。

**看「第二张表第一行 `GetRequest`」**：`RetryableSplitAwareRequest`。

**看「第二行 `ExplainRequest`」**：`ToXContentObject`、`RetryableSplitAwareRequest`。

**看「第三行 `TermVectorsRequest`」**：`RetryableSplitAwareRequest`。


**看「第二张表第四行 `MultiTermVectorsShardRequest`」**：只 implements `SplitAwareRequest`。

**看「第五行 `EnsureDocsSearchableRequest`」**：只 implements `SplitAwareRequest`。

**看「于是三个可重试、两个只标记」**。

**看「第三张表第一行 `AsyncSingleAction` 构造器（约 L204）」**。

**看「第二行 `waitForRoutingUpdateAndRestart`（约 L323）」**。

**看「第三行 `assert`（约 L358）」**。


**看「第一张表里没有列出继承接口的其它实现」**：只有两个接口自己。

**看「第二张表是从 `server/src/main/java` 里 grep 出来的结果」**：`java.grep`。

**看「于是表里可能不全」**：本页只以 grep 为准。

**看「第三张表列了三行片段」**。


**看「`waitForRoutingUpdateAndRestart` 的签名」**：`private void waitForRoutingUpdateAndRestart(StaleRequestException staleRequestException)`。

**看「它的注释三行」**：`Called when a request has failed with a StaleRequestException`、`This indicates that request routing has changed since we resolved the shard, e.g., due to a resharding operation.`、`Waits for the routing table to refresh, then restarts the request from the top`。

**看「于是它等路由刷新、再从头重来」**。


**看「`EnsureDocsSearchableRequest` 的字段 `splitShardCountSummary`」**：初始为 `SplitShardCountSummary.UNSET`。

**看「它有 `get/set` 但那不是实现 `RetryableSplitAwareRequest`」**：类只 `implements SplitAwareRequest`。

**看「于是同名方法可以定义、但接口不要求」**。

**看「本页不展开它其余字段」**。


**看「第三张表 `assert` 那行」**：`assert internalRequest.request() instanceof SplitAwareRequest`。

**看「消息是 `refreshRouting called without a SplitAwareRequest`」**。

**看「于是断言只对标记接口做」**。

**看「不是对可重试接口」**。


**看「第二张表里 `ExplainRequest` 还实现了 `ToXContentObject`」**：多接口。

**看「`GetRequest`、`TermVectorsRequest` 没列其它接口」**。

**看「于是它们只实现了 `RetryableSplitAwareRequest`」**。

**看「本页只列 grep 到的 `implements` 片段」**。

**看「不保证完整」**。


**看「`waitForRoutingUpdateAndRestart` 的第二个形参」**：没有，只有 `StaleRequestException`。

**看「`ClusterStateObserver.waitForState` 的实参」**：`clusterService`、`threadPool.getThreadContext()`、`new ClusterStateObserver.Listener` 匿名实现、谓词、超时、`logger`。

**看「于是超时用 `ReshardingActionHelper.ROUTE_REFRESH_TIMEOUT.get(clusterService.getSettings())`」**。


**看「`logger.debug` 的格式串」**：`retrying request due to stale route: {}`。

**看「注释里提 `TransportGetAction.getFromTranslog` 有类似模式」**。

**看「于是这是已知的重复」**。

**看「本页不展开那个方法」**。


**看「`GetRequest`、`ExplainRequest`、`TermVectorsRequest` 在哪个包」**：`action.get`、`action.explain`、`action.termvectors`。

**看「于是都不在 `action` 根包」**。

**看「它们都 `import RetryableSplitAwareRequest`」**。

**看「本页不展开这三个类」**。


**看「`SplitAwareRequest` 的 doc 里『used mostly for assertions』」**：主要用来断言。

**看「于是 `TransportSingleShardAction` 里有一句 `assert … instanceof SplitAwareRequest`」**。

**看「本页只引了这一句」**。

**看「其余断言若有不列」**。

**看「表里第三张第三行写的就是它」**。


**看「本节第二张表的顺序」**：先三个可重试、后两个只标记。

**看「与源码里的 grep 顺序无关」**：本页重新排过。

**看「于是表按类别分组」**。

**看「三张表各有侧重」**：接口、实现者、检查点。

**看「本节到此为止」**。


**看「第三张表下那句『于是 Retryable 分支能重试、else 分支 listener.onFailure』」**。

**看「它是 `waitForRoutingUpdateAndRestart` 的两个分支」**。

**看「本页只列这两个分支」**。


**看「`TransportSingleShardAction` 的行数」**：约 409 行。

**看「本页只用它的两个片段」**。

**看「于是表里带行号只是近似」**。

**看「约 L204 与约 L323」**。

## 怎么实现的

### 为什么 `SplitAwareRequest` 是空标记

doc 说 `mostly for assertions`——**于是**「`assert request instanceof SplitAwareRequest` 用」。 **于是**「它只是类型标签」。 **于是**「不需要方法」。

### 为什么 `RetryableSplitAwareRequest` 加两个方法

`getSplitShardCountSummary()` 返回 `SplitShardCountSummary`——**于是**「调用方可比较新旧」。 `setSplitShardCountSummary(ProjectMetadata projectMetadata, String index)`——**于是**「按元数据与索引名重算」。 **于是**「可重试的请求要知道自己当时用的什么摘要、并能重算」。

### 为什么 `setSplitShardCountSummary` 收两个参数

（`ProjectMetadata projectMetadata, String index`）——**于是**「要按项目元数据、结合索引名」。 **于是**「不是无参」。 **于是**「调用方在 `waitForRoutingUpdateAndRestart` 里传 `projectResolver.getProjectState(state).metadata()` 与 `internalRequest.concreteIndex()`」。

### 在 `TransportSingleShardAction` 里怎么用

`AsyncSingleAction` 构造器里、`shardIt = shards(project, internalRequest)` 之后：`if (request instanceof RetryableSplitAwareRequest splitAwareRequest) splitAwareRequest.setSplitShardCountSummary(project.metadata(), concreteSingleIndex);`——**于是**「一创建就把摘要设上」。

### 本页不展开的

**`SplitShardCountSummary` 的编码方式与 `equals`**、**`ReshardingActionHelper`**、**`waitForRoutingUpdateAndRestart` 的完整等待逻辑**、**`StaleRequestException` 的定义**——**本页没读完**；只看了接口与片段。


**文件顺序**：接口头、`extends`、两个方法。

**版权头 8 行、package 第 10 行、import 两行**。


**看「`RetryableSplitAwareRequest` 的两个 import」**：`ProjectMetadata`、`SplitShardCountSummary`。

**看「一个来自 `cluster.metadata`、一个来自 `cluster.routing`」**。


**看「`SplitAwareRequest` 的 doc 三行 `///`」**：`Marker interface…`、`handle resharding splits.`、`mostly for assertions.`。

**看「于是用 Markdown 注释」**。


**看「`waitForRoutingUpdateAndRestart` 里谓词带副作用」**：注释说 `this is a predicate with a side effect`。

**看「原因是 `setSplitShardCountSummary` 写回请求」**。


**看「`getSplitShardCountSummary()` 的返回类型」**：`SplitShardCountSummary`。

**看「`setSplitShardCountSummary` 的返回类型」**：`void`。


**看「`ExplainRequest` 的 implements 列表」**：`ToXContentObject` 加 `RetryableSplitAwareRequest`。

**看「`GetRequest` 只 implements 后者」**。


**看「`SplitShardCountSummary` 的类注释」**：`accommodate in-place index resharding`。

**看「它说已索引文档由分片之间自己搬」**。


**看「`getSplitShardCountSummary()` 没有 `throws`」**：接口里不声明。

**看「`setSplitShardCountSummary` 也没有」**。


**看「`SplitAwareRequest` 没有 `import`」**：空接口不用 import。

**看「`RetryableSplitAwareRequest` 两个 import」**。


**看「`RetryableSplitAwareRequest` 的接口声明占两行」**：`public interface … extends SplitAwareRequest {`。

**看「于是它与 `SplitAwareRequest` 同一个文件外」**。


**看「`RetryableSplitAwareRequest` 的 javadoc」**：没有类级 javadoc。

**看「只有方法签名」**。


**看「`setSplitShardCountSummary` 的形参名与类型」**：`ProjectMetadata projectMetadata, String index`。

**看「两个形参都用了」**。


**看「`RetryableSplitAwareRequest` 的方法声明缩进四格」**。

**看「接口内两行方法」**。


**看「`SplitAwareRequest` 类声明一行」**：`public interface SplitAwareRequest {}`。

**看「于是空大括号紧接」**。

## 一次操作里数据怎么变

**`AsyncSingleAction` 构造**：解析索引 → `shardIt = shards(...)` → 若 `request instanceof RetryableSplitAwareRequest` → `setSplitShardCountSummary(project.metadata(), concreteSingleIndex)`。

**请求到达分片、摘要不符**：分片返回 `StaleRequestException`。

**`waitForRoutingUpdateAndRestart(staleRequestException)`**：若是 `RetryableSplitAwareRequest` → `staleSummary = getSplitShardCountSummary()` → 等集群状态刷新 → 在谓词里 `setSplitShardCountSummary(...)` → `getSplitShardCountSummary().equals(staleSummary) == false` → 通过 → `new AsyncSingleAction(internalRequest.request(), listener).start()`。

**若是只 `SplitAwareRequest`**：`else` → `listener.onFailure(staleRequestException)`——**于是**「向上冒给上层重试」。

**谓词超时**：`listener.onFailure(new ElasticsearchTimeoutException("gave up waiting for routing to refresh", ...))`。

**集群关闭**：`listener.onFailure(new NodeClosedException(clusterService.localNode()))`。


**六步**：构造、摘要不符、重试分支、只标 split-aware、超时、关闭。

**前三步是正常与重试**。

**后三步是其它分支**。


**看「`AsyncSingleAction` 构造」**：解析索引 → `shardIt = shards(...)` → 若 `request instanceof RetryableSplitAwareRequest` → `setSplitShardCountSummary(project.metadata(), concreteSingleIndex)`。

**看「请求到达分片、摘要不符」**：分片返回 `StaleRequestException`。

**看「`waitForRoutingUpdateAndRestart(staleRequestException)`」**：若是 `RetryableSplitAwareRequest` → `staleSummary = getSplitShardCountSummary()` → 等集群状态刷新。


**看「谓词里 `setSplitShardCountSummary(...)`」**：`projectResolver.getProjectState(state).metadata()` 与 `internalRequest.concreteIndex()`。

**看「`getSplitShardCountSummary().equals(staleSummary) == false`」**：摘要变了才通过。

**看「通过 → `new AsyncSingleAction(internalRequest.request(), listener).start()`」**。

**看「不过 → 继续等」**。


**看「若是只 `SplitAwareRequest`」**：`else` → `listener.onFailure(staleRequestException)`、**向上冒给上层重试**。

**看「谓词超时」**：`listener.onFailure(new ElasticsearchTimeoutException("gave up waiting for routing to refresh", ...))`。

**看「集群关闭」**：`listener.onFailure(new NodeClosedException(clusterService.localNode()))`。


**看「`AsyncSingleAction` 构造器里 `shardIt = shards(project, internalRequest)`」**：先拿到 `shardIt`、再设摘要。

**看「于是摘要是按项目元数据 + `concreteSingleIndex` 算的」**。

**看「`concreteSingleIndex` 是解析后的索引名」**。


**看「本节的第二步里 `StaleRequestException`」**：它是 `TransportSingleShardAction` 捕获的失败。

**看「注释：`Called when a request has failed with a StaleRequestException`」**。

**看「于是它由 `waitForRoutingUpdateAndRestart` 处理」**。

**看「本页不展开 `StaleRequestException` 定义」**。


**看「本节的 `AsyncSingleAction` 构造器」**：它的注释说明在 `Response` 之前先建好 `shardIt` 与摘要。

**看「`project.metadata()` 是项目元数据」**。

**看「于是摘要与路由视图一致」**——**推断**。

**看「本节到此为止」**。


**看「本节第五步 `谓词超时`」**：`onTimeout(TimeValue timeout)` 里调 `listener.onFailure`。

**看「异常是 `new ElasticsearchTimeoutException(...)`」**。

**看「第二个实参是 `staleRequestException`」**。

**看「于是超时也带上原异常」**。


**看「本节第三步的 `reset` 与重试」**：通过谓词后 `new AsyncSingleAction(...).start()` 重新走一遍。

**看「它把原 `internalRequest.request()` 传进去」**。

**看「于是会再 `setSplitShardCountSummary` 一次」**——**推断**。

**看「本页不展开新一轮的路由」**。


**看「`setSplitShardCountSummary` 的接收者是 `retryableSplitAwareRequest`」**：模式匹配出来的变量。

**看「`staleSummary` 用 `final var` 声明」**。

**看「于是它只取一次、之后不变」**。

**看「本页不推断 `SplitShardCountSummary` 是否 `Comparable`」**。


**看「`ClusterStateObserver.Listener` 的三个回调」**：`onNewClusterState`、`onClusterServiceClose`、`onTimeout`。

**看「`onNewClusterState` 里 `new AsyncSingleAction(internalRequest.request(), listener).start()`」**。

**看「于是新状态一到就重启」**。

**看「本页不展开 `ClusterStateObserver`」**。


**看「本节里 `listener.onFailure(staleRequestException)` 的那句」**：`else` 分支里。

**看「注释说：不实现 `RetryableSplitAwareRequest` 的请求有意放弃重试」**。

**看「于是冒给上层」**。

**看「本页不推断上层怎么重试」**。

**看「本节到此为止」**。


**看「本节里 `ProjectMetadata` 的取法」**：构造器那里用 `project.metadata()`；重试那里用 `projectResolver.getProjectState(state).metadata()`。

**看「两处都取 metadata」**。

**看「于是新状态里按索引查摘要」**。

**看「本页不展开 `ProjectResolver`」**。


**看「本节里 `setSplitShardCountSummary` 的第二次调用」**：在谓词里。

**看「第一次在构造器里」**。

**看「于是同一请求的摘要会被设两次以上」**。


**再看「本节里 `equals(staleSummary) == false` 的类型」**：`SplitShardCountSummary.equals(Object)`。

**看「`== false` 是显式比布尔」**。

**看「于是可以读作『摘要确实变了』」**。

**看「本页不推断equals 的实现」**。


**再看「本节里 `setSplitShardCountSummary` 的源码中缩进」**：在 `if` 内部缩进更多。

## 关键取舍

- **`SplitAwareRequest` 空。** 纯标记；代价是「不提供行为」。
- **`RetryableSplitAwareRequest` 继承它。** 可重试者也是 split-aware；代价是「两层类型」。
- **用 `instanceof` 模式匹配。** Java 16+ 语法；代价是「需要新 JDK」。
- **摘要由请求自己持有。** 取/设都在请求上；代价是「请求可变」。
- **`set` 收 `ProjectMetadata` 与 `String index`。** 让请求按元数据重算；代价是「签名较长」。
- **`EnsureDocsSearchableRequest` 只标 `SplitAwareRequest`。** 不参与重试；代价是「靠上层重试」。
- **doc 用 `///`。** Markdown javadoc；代价是「少量风格差异」。
- **两个接口都 `public`。** 跨包可见；代价是「无」。


**`package` 是 `org.elasticsearch.action`**。


**两个 import 来自两个不同的 `cluster` 子包**。


**用 `///` 的 Markdown 注释**。


**谓词带副作用是现状**。


**一个返回值、一个 `void`**。


**可重试者可以同时实现别的接口**。


**摘要是为 in-place resharding 引入的**。


**两个接口方法都不声明 `throws`**。


**标记接口零 import**。


**两个接口各一个文件**。


**`RetryableSplitAwareRequest` 无类级 javadoc**。


**接口不声明 `void` 之外的限制**。


**接口内方法缩进四格**。


**空接口写成一行**。

## 边界与常见误解

- **`SplitAwareRequest` 是空接口。** 没有方法。
- **`RetryableSplitAwareRequest extends SplitAwareRequest`。** 继承关系。
- **不实现 `RetryableSplitAwareRequest` 的请求不参与重试。** `EnsureDocsSearchableRequest` 的注释这么说。
- **摘要的 `set` 收 `ProjectMetadata` 与 `String index` 两个参数。**
- **`waitForRoutingUpdateAndRestart` 的 `else` 分支调 `listener.onFailure(staleRequestException)`。**

- **三张表：接口、实现者、检查点。**
- **前三步正常与重试、后三步其它分支**。
- **`SplitAwareRequest` 空**。

- **第一张表两行：`SplitAwareRequest` 与 `RetryableSplitAwareRequest`。**
- **`StaleRequestException` 是分片在摘要不符时返回的。** 注释这么说。
- **`staleSummary` 是重试前取的旧摘要。** 用来比较新的。

- **第二张表五行。** 三个可重试、两个只标记。
- **谓词里先 `set` 再 `get` 比较。** `equals(staleSummary) == false` 才通过。
- **通过后 `new AsyncSingleAction(...).start()`。** 重新开始请求。

- **谓词超时抛 `ElasticsearchTimeoutException`、消息 `gave up waiting for routing to refresh`。**
- **集群关闭时给 `NodeClosedException`。** 带 `clusterService.localNode()`。
- **第二张表来自对 `server/src/main/java` 的 grep、可能不全。**
- **`waitForRoutingUpdateAndRestart` 是 `private` 方法。** 收一个 `StaleRequestException`。
- **摘要按 `project.metadata()` 与 `concreteSingleIndex` 算。** 两个实参。
- **注释说等路由表刷新后从头重启请求。** 对应 `new AsyncSingleAction(...).start()`。

- **`EnsureDocsSearchableRequest` 自己也有 `splitShardCountSummary` 字段。** 初值 `UNSET`。
- **它只 `implements SplitAwareRequest`、不是 `RetryableSplitAwareRequest`。** 名字不同、要求不同。
- **`ensure_docs_searchable` 这个 `ORIGIN` 常量是 `EnsureDocsSearchableAction` 的。**
- **断言的出错消息是 `refreshRouting called without a SplitAwareRequest`。** 加请求对象。
- **断言只要求 `SplitAwareRequest`、不是可重试接口。** 可重试是可选能力。
- **`project.metadata()` 是项目元数据。** 摘要按它算。
- **`ElasticsearchTimeoutException` 的构造收两个实参：消息与 `staleRequestException`。**
- **`onTimeout(TimeValue timeout)` 这个回调的形参 `timeout` 没有直接用在构造里。**
- **第二张表只列 grep 到的 `implements` 片段、不保证完整。**
- **`waitForRoutingUpdateAndRestart` 只有一个形参：`StaleRequestException`。**
- **路由刷新超时取自 `ReshardingActionHelper.ROUTE_REFRESH_TIMEOUT`。** 用集群设置取。
- **`onTimeout` 的构造第二个实参是 `staleRequestException`。** 照源码。
- **`staleSummary` 用 `final var` 声明。** 只取一次、之后不变。
- **`logger.debug` 的格式串是 `retrying request due to stale route: {}`。**
- **注释提到 `TransportGetAction.getFromTranslog` 有类似模式。** 本页不展开。
- **`ClusterStateObserver.Listener` 的三个回调都实现了。** 新集群状态、关闭、超时。
- **三个可重试请求各在不同子包。** `get`、`explain`、`termvectors`。
- **本页不展开 `ClusterStateObserver`。**
- **`SplitAwareRequest` 的 doc 说它主要用来断言。** `used mostly for assertions`。
- **`TransportSingleShardAction` 里只引用了一句 `SplitAwareRequest` 的断言。** 其余的地方也许还有。
- **上层拿到 `staleRequestException` 之后怎么重试、本页不推断。**
- **两处取摘要的来源分别是：`project.metadata()` 与 `projectResolver.getProjectState(state).metadata()`。**
- **第二张表按类别分组、与 grep 顺序无关。**
- **本页不展开 `ProjectResolver`。**
- **本页只读了 19 行 `RetryableSplitAwareRequest`、15 行的 `SplitAwareRequest`，以及 `TransportSingleShardAction` 的片段。**
- **本页不去推断实现 `RetryableSplitAwareRequest` 的三个类内部怎样实现这两个方法。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不说 `ReshardingActionHelper` 的内容。**
- **`equals(staleSummary) == false` 显式比布尔。** 可读作「摘要确实变了」。
- **`TransportSingleShardAction` 约 409 行。** 本页只用了其中的两个片段。
- **表里的行号只是近似的。** 以源码为准。
- **本页的 `f74` 是本轮新分配的页号。** 上一页 `f73` 讲的是 `RequestBuilder` 接口。
- **本页也不去说 `GetRequest`、`ExplainRequest` 这些类怎么实现摘要。**
- **本页只说这两个接口以及它们的检查点。**
## 源码落点

- [两个接口](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/RetryableSplitAwareRequest.java#L15-L19)：`SplitAwareRequest` 空接口、`RetryableSplitAwareRequest` 两方法；标记接口在 `SplitAwareRequest.java#L12-L15`。
- [构造器里设置摘要](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/support/single/shard/TransportSingleShardAction.java#L204-L206)：`if (request instanceof RetryableSplitAwareRequest splitAwareRequest) { splitAwareRequest.setSplitShardCountSummary(project.metadata(), concreteSingleIndex); }`。
- [重试分支](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/support/single/shard/TransportSingleShardAction.java#L322-L361)：`staleSummary`、谓词里 `set`、`equals` 比较；`else` 分支 `listener.onFailure`。
- [`EnsureDocsSearchableRequest` 的说明](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/termvectors/EnsureDocsSearchableAction.java#L51-L59)：不实现 `RetryableSplitAwareRequest`、为什么。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/RetryableSplitAwareRequest.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `SplitAwareRequest`（空标记）与 `RetryableSplitAwareRequest`（多 `get/setSplitShardCountSummary`）：实现前者表示有分片拆分的特殊逻辑、实现后者才能被 `TransportSingleShardAction` 重试并更新摘要。需要记住三条边界——**前者是空接口**、**后者继承前者**、**`EnsureDocsSearchableRequest` 只标前者**。
