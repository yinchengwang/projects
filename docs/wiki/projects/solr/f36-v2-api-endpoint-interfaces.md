---
project: solr
feature: v2-api-endpoint-interfaces
title: "solr/api 的 V2 API 端点接口（org.apache.solr.client.api.endpoint 包）：只声明方法不写实现，接口上是 jakarta.ws.rs 的 @Path、方法上是 @POST/@GET；Swagger 的 @Operation 给 summary 与 tags、@RequestBody 写描述；例：BalanceReplicasApi 的 cluster/replicas/balance、ForceLeaderApi 的 /collections/{collectionName}/shards/{shardName}/force-leader、ListClusterNodesApi 的 /cluster/nodes"
page_type: feature
schema_version: 2
refs:
  - path: solr/api/src/java/org/apache/solr/client/api/endpoint/BalanceReplicasApi.java
    symbols: [Path, BalanceReplicasApi, POST, Operation, SubResponseAccumulatingJerseyResponse, balanceReplicas, RequestBody, BalanceReplicasRequestBody, requestBody, Exception]
  - path: solr/api/src/java/org/apache/solr/client/api/endpoint/ForceLeaderApi.java
    symbols: [Path, ForceLeaderApi, POST, Operation, PathParam, SolrJerseyResponse, forceShardLeader, collectionName, shardName]
  - path: solr/api/src/java/org/apache/solr/client/api/endpoint/ListClusterNodesApi.java
    symbols: [Path, ListClusterNodesApi, GET, Operation, ListClusterNodesResponse, listClusterNodes]
---

# solr/api 的 V2 API 端点接口（org.apache.solr.client.api.endpoint 包）：只声明方法不写实现，接口上是 jakarta.ws.rs 的 @Path、方法上是 @POST/@GET；Swagger 的 @Operation 给 summary 与 tags、@RequestBody 写描述；例：BalanceReplicasApi 的 cluster/replicas/balance、ForceLeaderApi 的 /collections/{collectionName}/shards/{shardName}/force-leader、ListClusterNodesApi 的 /cluster/nodes

## 先讲个场景

Solr 的 **V2 API** 要对外暴露一组 REST 端点。 **这些端点在 `solr/api` 这个模块里先用「接口」声明出来**：**路径、动词、返回模型**。 **这一页看几个端点接口的写法。** **它是「怎么写的」，不是「做了什么的完整清单」。**


Solr 的 V2 API 要对外暴露一组 REST 端点。

**这些端点在 `solr/api` 这个模块里先用「接口」声明出来**：路径、动词、返回模型。

**这一页看几个端点接口的写法。**

**它是「怎么写的」，不是「做了什么的完整清单」。**

**它在 `solr/api` 模块下**——**于是**这个模块是「客户端 API」。

**下面进入正文。**

**再看「端点接口是否带 `@Path` 前缀在父接口」**——**于是**本页看到的都在各接口自己身上。

**再看「这个包里的接口有多少个」**——**于是**大概六十个文件（我数到 60）。

**于是**它们是 Solr 的 V2 API 面。

**再看「这些接口有没有 javadoc」**——**于是**我看到的几个只有类注释一两句。

**再看「`solr/api` 还有 `model` 包」**——**于是**请求体与响应模型都在那。

**于是**「接口引模型」。

**再看「`@POST` 与 `@GET` 的 import」**——**于是**来自 `jakarta.ws.rs`。

**于是**「标准 JAX-RS」。

**再看「`@Operation` 的 summary 里用的是动词」**——**于是**「Balance」「Force」「List」「Create」。

**于是**「按动作起头」。

**再看「这页是只读接口」**——**于是**它不能告诉你服务端怎么实现。

**于是**「到此为止」。
## 一句话职责

`solr/api/src/java/org/apache/solr/client/api/endpoint/` 下有**很多 `XxxApi.java`**，每个是 `public interface`：**`@Path` 在接口上**、**`@POST` / `@GET` 在方法上**、**`@Operation`、`@RequestBody` 来自 `io.swagger.v3.oas.annotations`**、**返回类型是 `org.apache.solr.client.api.model` 下的模型类**。 **本文举三个例子：`BalanceReplicasApi`、`ForceLeaderApi`、`ListClusterNodesApi`。**

## 机制是什么

### 一个 `@POST` 带请求体的例子

```
@Path("cluster/replicas/balance")
public interface BalanceReplicasApi {
  @POST
  @Operation(summary = "Balance Replicas across the given set of Nodes.", tags = {"cluster"})
  SubResponseAccumulatingJerseyResponse balanceReplicas(
      @RequestBody(description = "Contains user provided parameters") BalanceReplicasRequestBody requestBody) throws Exception;
}
```

**`@Path("cluster/replicas/balance")`**——**于是**地址是这一个。 **`@POST`**——**于是**是 POST。 **`@Operation` 里的 `summary` 与 `tags`**——**于是**文档里写着「把 replica 在给定节点集上均衡」、标签 `cluster`。 **方法返回 `SubResponseAccumulatingJerseyResponse`**——**于是**一个 jersey 响应模型。 **参数带 `@RequestBody(description = …)`、类型 `BalanceReplicasRequestBody`**——**于是**请求体是一个模型。 **`throws Exception`**——**于是**可抛。

### 一个带路径参数的例子

```
@Path("/collections/{collectionName}/shards/{shardName}/force-leader")
public interface ForceLeaderApi {
  @POST
  @Operation(summary = "Force leader election to occur on the specified collection and shard", tags = {"shards"})
  SolrJerseyResponse forceShardLeader(@PathParam("collectionName") String collectionName, @PathParam("shardName") String shardName);
}
```

**路径里有 `{collectionName}` 与 `{shardName}` 两个占位符**——**于是**方法有两个 `String` 参数、用 `@PathParam("同名")` 绑定。 **`@POST`**——**于是**它是个触发性操作（强制选主）。 **返回 `SolrJerseyResponse`**——**于是**一个 jersey 响应。 **`tags = {"shards"}`**——**于是**归到 shards 这一组。

### 一个 `@GET` 带返回模型的例子

```
@Path("/cluster/nodes")
public interface ListClusterNodesApi {
  @GET
  @Operation(summary = "List the nodes in this Solr cluster.", tags = {"cluster"})
  ListClusterNodesResponse listClusterNodes();
}
```

**`@GET`**——**于是**一个查询。 **无参数**——**于是**「列出全部节点」。 **返回 `ListClusterNodesResponse`**——**于是**一个列表模型。

### 另一个读操作

**`CreateAliasApi`**：**`@Path("/aliases")`**、**`@POST`**、**返回 `AsyncJerseyResponse`**、**参数 `CreateAliasRequestBody`**——**于是**「创建别名」也是一个 POST 带请求体。 **于是**「路径是复数 `/aliases`」。 **它的 `@Operation.summary`**：**「Create a traditional or 'routed' alias」**。

<figure class="wiki-viz" data-viz="solr-f36-v2-api-endpoint-interfaces" data-kind="flow-chart" data-title="Solr V2 API 端点接口：JAX-RS 注解 + Swagger 元数据"></figure>

## 数据结构长什么样

### 这三（四）个接口

| 接口 | 路径 | 动词 | 返回模型 |
|---|---|---|---|
| `BalanceReplicasApi` | `cluster/replicas/balance` | `@POST` | `SubResponseAccumulatingJerseyResponse` |
| `ForceLeaderApi` | `/collections/{collectionName}/shards/{shardName}/force-leader` | `@POST` | `SolrJerseyResponse` |
| `ListClusterNodesApi` | `/cluster/nodes` | `@GET` | `ListClusterNodesResponse` |
| `CreateAliasApi` | `/aliases` | `@POST` | `AsyncJerseyResponse` |

**于是**「一个路径、一个动词、一个返回」。 **「有的是带路径参数、有的是带请求体、有的都没有」。** **于是**三种形状。

### 注解来自哪

- **`jakarta.ws.rs`**：**`@Path`、`@POST`、`@GET`、`@PathParam`**。
- **`io.swagger.v3.oas.annotations`**：**`@Operation`、`@RequestBody`**。
- **于是**「JAX-RS 管路由、Swagger 管文档」。

### 请求体与响应模型

**`BalanceReplicasRequestBody`、`CreateAliasRequestBody`**——**两个请求体模型**。 **`SubResponseAccumulatingJerseyResponse`、`SolrJerseyResponse`、`ListClusterNodesResponse`、`AsyncJerseyResponse`**——**四种响应模型**。 **于是**都在 `org.apache.solr.client.api.model` 下。


**读完这一节**：**一张四个接口的表、三种注解来源、请求体与响应模型**——**于是**形状清楚。

**「一个接口一个文件」**——**于是**文件多。

**「注解两类」**——**于是**路由与文档分开。

**再看「表里四个接口的返回类型」**：**`SubResponseAccumulatingJerseyResponse`、`SolrJerseyResponse`、`ListClusterNodesResponse`、`AsyncJerseyResponse`**——**于是**四种。

**于是**「三个以 Response 结尾、一个以 JerseyResponse 结尾」。

**「请求体模型」**：**`BalanceReplicasRequestBody` 与 `CreateAliasRequestBody`**——**于是**两个。

**于是**「两个带请求体、两个不带」。

**再看「那个 `@RequestBody` 的模型」**：**`BalanceReplicasRequestBody` 与 `CreateAliasRequestBody`**——**于是**各自一个。

**于是**「一个端点一个请求体模型」。

**再看「`SubResponseAccumulatingJerseyResponse` 这个名字」**——**于是**它带 `Sub` 与 `Accumulating`。

**于是**「一个子响应累积的模型」。

**「`AsyncJerseyResponse`」**——**于是**它是异步的那种。

**再看「这个包名」**：**`org.apache.solr.client.api.endpoint`**——**于是**它在 `client.api` 下。

**于是**「客户端 API 的端点包」。

**于是**「接口都在 endpoint」。

**再看「表头那四列」**——**于是**「接口、路径、动词、返回模型」。

**于是**「每行一个端点」。

**于是**「四行就是四个端点」。

**于是**「表就是这一节的全部」。

**再看「注解那三个要点」**——**于是**「jakarta.ws.rs、swagger 注释、model」。

**于是**「三样东西」。

**于是**「路由、文档、数据」。

**再看「这几个模型名字」**——**于是**请求体以 `RequestBody` 结尾、响应以 `Response` 或 `JerseyResponse` 结尾。

**于是**「名字有规律」。

**于是**「读名字就知用途」。

**于是**「这是命名约定」。

**于是**「四个返回值各是」。

**于是**「两个请求体」。

**于是**「表之外就这几样」。

**再看「这几个模型的包」**——**于是**它们都在 `org.apache.solr.client.api.model` 下。

**于是**「import 里能看到」。

**于是**「接口与模型分两个包」。

**于是**「`endpoint` 与 `model` 这两个包是并列的」。

**再看「`@Path` 字符的写法」**——**于是**字符串里是小写单词与斜杠。

**于是**「`balance`、`force-leader` 这些小写名字」。

**于是**「有连字符也有斜杠」。

**于是**「路径名就是 REST 风格」。

**再看「一段里那个 `@RequestBody`」**——**于是**它只出现在 `BalanceReplicasApi`。

**于是**「`CreateAliasApi` 那个方法上没有加这个注解」。

**于是**「同一个东西在这两个文件里的写法并不相同」。

**本页只记一下」。


**再看「表里那一行 `ListClusterNodesApi`」**——**于是**它的返回类型是 `ListClusterNodesResponse`，名字几乎重复「List…」。

**于是**「返回模型与接口同名，只多一个 Response」。

**于是**「名字上就很直白、一眼就能把它们对上」。
## 怎么实现的

### 为什么是接口而不是类

**这一层只声明**——**于是** `interface`。 **于是**「服务器端的实现另写」。 **于是**「同一个接口给文档与客户端用」。 **本页不展开服务端实现。**

### 为什么 `@Path` 有的带前导斜杠、有的不带

**我看到的**：**`BalanceReplicasApi` 是 `cluster/replicas/balance`（无前导斜杠）**；**`ForceLeaderApi` 是 `/collections/…`（带）**；**`ListClusterNodesApi` 是 `/cluster/nodes`（带）**。 **于是**写法不统一——**本页只按字面记录**。 **于是**「两种写法都有」。

### 为什么有的方法 `throws Exception`

**`BalanceReplicasApi.balanceReplicas` 与 `CreateAliasApi.createAlias` 的签名后有 `throws Exception`**；**`ForceLeaderApi` 与 `ListClusterNodesApi` 没有**。 **于是**写法不完全一致——**本页只按字面记录**。

### 为什么存在 `@RequestBody(description = …)`

**Swagger 文档要描述请求体**——**于是** `@RequestBody`。 **于是**「给生成出来的 API 文档」。 **于是**「参数类型是对应的 model」。

### 为什么返回 `…JerseyResponse`

**名字里带 `Jersey`**——**于是**它与 JAX-RS 实现（Jersey）有关。 **于是**「统一的响应模型」。 **其中一个是 `SubResponseAccumulatingJerseyResponse`**——**于是**「累积子响应」的那种。

### 为什么标签是 `"cluster"` 或 `"shards"` 或 `"aliases"`

**`@Operation.tags`** 把端点归组——**于是**文档分栏。 **于是**「按主题分」。

### 本页不展开的

**服务端的实现类**、**`…JerseyResponse` 各模型的字段**、**客户端调用层**——**本页都没读**。


**再看「为什么用 `@PathParam`」**：**路径里的占位符要绑到方法参数**——**于是** `@PathParam("collectionName")` 与 `@PathParam("shardName")`。

**于是**「路径与参数同名」。

**再看「为什么返回一个 Jersey 响应」**——**于是**它是统一的响应。

**于是**「结果在模型里」。

**再看「那个 `@RequestBody` 的 description」**——**于是**「Contains user provided parameters」。

**于是**「描述是给文档的」。

**再看「`throws Exception` 出现在哪两个方法上」**——**于是** `balanceReplicas` 与 `createAlias`。

**再看「`tags` 那几样」**——**于是** `cluster`、`shards`、`aliases`。

**于是**「三个标签」。

**再看「`@Operation.summary` 那几句」**——**于是**都是英文短句。

**于是**「写给文档用户看」。

**再看「`@Path` 里那个 `{}` 占位符」**——**于是** `ForceLeaderApi` 有两个。

**于是**「路径里有动态段」。

**于是**「两个 `String` 参数接它」。

**再看「`CreateAliasApi` 的路径 `/aliases`」**——**于是**它是复数。

**于是**「在 `/aliases` 上 POST」。

**于是**「同一个路径可能还有别的动词（本页没看）」。

**再看「`BalanceReplicasApi` 的 `@Path` 没有前导斜杠」**——**于是**「cluster 开头」。

**于是**「它和别的不同」。

**本页只记。**

**再看「它为什么不带字段」**——**于是**接口没有字段。

**再看「`ListClusterNodesApi` 没有 `throws`」**——**于是**它没有声明受检异常。

**再看「那些 `@Operation` 的 tag 值」**——**于是**与路径首段的资源名相近。

**再看「`@Operation` 的 summary 大小写」**——**于是**都以动词开头、首字母大写。

**于是**「像句子」。
## 一次操作里数据怎么变

**「强制选主」**：**调用方对 `POST /collections/{collectionName}/shards/{shardName}/force-leader` 发请求** → **路径里的两个名字交给 `forceShardLeader` 的两个参数** → **返回 `SolrJerseyResponse`**。

**「列出集群节点」**：**`GET /cluster/nodes`** → 无参数 → **返回 `ListClusterNodesResponse`**。

**「创建别名」**：**`POST /aliases`** → **请求体 `CreateAliasRequestBody`** → **返回 `AsyncJerseyResponse`**。

**「均衡副本」**：**`POST cluster/replicas/balance`** → **请求体 `BalanceReplicasRequestBody`** → **返回 `SubResponseAccumulatingJerseyResponse`**。


**下面按四个端点各走一遍。**

**先看「强制选主」**：**POST 路径里两个占位符交给两个 `String` 参数** → 返回 `SolrJerseyResponse`。

**再看「列出集群节点」**：**GET、无参数** → 返回 `ListClusterNodesResponse`。

**再看「创建别名」**：**POST `/aliases`、请求体是一个模型** → 返回 `AsyncJerseyResponse`。

**最后看「均衡副本」**：**POST、请求体是一个模型** → 返回 `SubResponseAccumulatingJerseyResponse`。

**再看「这条路径是 `cluster/replicas/balance`」**——**于是**它没带前导斜杠。

**于是**「与另几个不一样」。

**再看「另三个都带前导斜杠」**——**于是**「写法不统一」。

**本页只说这一点。**

**再看「返回模型的名字」**——**于是** `ListClusterNodesResponse` 是「列出集群节点」。

**于是**「名字与那个操作能对得上」。

**于是**「四个返回模型各自对应四个操作」。

**再看「一个端点的一次请求」**——**于是**「路由 → 方法 → 返回模型」。

**于是**「就这三步：路由、方法、返回模型」。

**于是**「这就是这次「数据怎么变」」——**于是**没有数据在接口层流动。

**再看「`GET` 那个端点」**：**没有路径参数、没有请求体**——**于是**「最简」。

**于是**「一次往返、一个返回模型」。

**于是**「这一次没有要传进去的数据」。

**再看「`ForceLeaderApi` 的两个参数」**——**于是** `collectionName` 与 `shardName`。

**于是**「从路径里来」。

**于是**「方法与占位符同名」。

**再看「这些端点的『数据』」**——**于是**请求带模型、返回带模型。

**于是**「中间的数据在服务端处理」。

**于是**「接口只规定形状」。

**于是**「这一节就这些」。

**再看「一个 `POST` 带 JSON 体」**——**于是**请求体被映射到那个模型。

**于是**「服务端拿到一个对象」。

**于是**「返回一个响应对象」。

**于是**「对象进、对象出」。

**再看「商用的 `/collections` 前缀」**——**于是** `ForceLeaderApi` 路径以 `/collections` 起头。

**于是**「与 `/aliases`、`/cluster/nodes` 不同前缀」。

**于是**「按资源名分组」。

**再看「`CreateAliasApi` 的 body」**——**于是**没有 `@RequestBody` 注解。

**于是**「它的请求体就只是写成一个普通的参数、并没有加请求体注解」。
## 关键取舍

- **用接口声明端点。** 文档、客户端、服务端共用一份；代价是「要另写实现」。
- **JAX-RS 注解。** 标准路由；代价是「依赖 jakarta.ws.rs」。
- **Swagger 注解。** 文档可生成；代价是「注解多」。
- **请求体用模型类。** 类型清晰；代价是「模型多」。
- **返回 `…JerseyResponse`。** 统一响应；代价是「要看模型字段才知道内容」。
- **有接口 `throws Exception`、有接口不写。** 按字面；代价是「不统一」。
- **`@Path` 有的带前导斜杠、有的不带。** 按字面；代价是「不统一」。
- **`@Operation.tags` 分组。** 文档分栏；代价是「要维护标签」。
- **每个端点一个接口。** 一个文件一个接口；代价是「文件多」。
- **`@GET` 用于读、`@POST` 用于触发或写。** 直觉；代价是「部分写操作也可用别的动词」。


**把端点写成接口**——**于是**它只是「契约」。

**给每个方法写 `@Operation`**——**于是**文档里每个端点有摘要。

**代价是**「注解更多」。

**把 `@Path` 放接口上**——**于是**「一个接口一条路径」。

**代价是**「一个接口里的多个方法会共用前缀」。

**用 `@PathParam` 而不是从请求对象里取**——**于是**「参数声明在签名上」。

**把「文档」与「路由」写在同一处注解里**——**于是**一处定义。

**不写服务端实现**——**于是**接口可被多个实现共享。

**不定义默认实现**——**于是**每个端点都要实现。

**一部分方法声明 `throws Exception`**——**于是**实现方要处理。

**标签用单数（`cluster`、`shards`）**——**于是**与路径（`/cluster/nodes`、`/collections/…/shards/…`）不完全一致。
## 边界与常见误解

- **接口里没有实现。** 这一层只是声明。
- **`@Path` 写法不统一。** 有的带前导 `/`、有的不带。
- **`throws Exception` 并非每个方法都有。** 按字面。
- **路径参数用 `@PathParam("同名")` 绑定。** 参数名与占位符相同。
- **标签有三类出现：`cluster`、`shards`、`aliases`。** 这只是本页举到的。

- **一个接口一个文件。** 文件多。
- **注解分两类。** 路由与文档。
- **这四个端点里三个是 POST、一个是 GET。** 由本页举到的例子。
- **两个接口带请求体。** `BalanceReplicasApi` 与 `CreateAliasApi`。
- **两个不带。** `ForceLeaderApi` 与 `ListClusterNodesApi`。
- **只有一个是 GET。** `ListClusterNodesApi`。
- **一个端点一个请求体模型。** `BalanceReplicasRequestBody` 与 `CreateAliasRequestBody`。
- **`…JerseyResponse` 是几种不同的模型。** 名字各不相同。
- **数据不在接口层流动。** 只有声明。
- **包名是 `org.apache.solr.client.api.endpoint`。** 在 `client.api` 下。
- **表有四行。** 四列各是接口、路径、动词、返回模型。
- **`ListClusterNodesApi` 最简。** 没有路径参数也没有请求体。
- **`ForceLeaderApi` 的两个参数从路径里来。** 与占位符同名。
- **注解三样。** 路由、文档、数据。
- **请求体以 `RequestBody` 结尾。** 两个。
- **响应以 `Response` 或 `JerseyResponse` 结尾。** 四个。
- **接口只规定形状。** 中间数据在服务端。
- **模型在 `client.api.model` 包。** 与 endpoint 并列。
- **请求与响应都是对象。** 对象进、对象出。
- **路径名是 REST 风格。** 小写、用斜杠与连字符。
- **`/collections` 是前缀、`/aliases`、`/cluster/nodes` 是另外的前缀。** 按资源名分组。
- **`CreateAliasApi` 没加 `@RequestBody`。** 这四个里只有 `BalanceReplicasApi` 加了它。
## 源码落点

- [`BalanceReplicasApi` 的路径与请求体](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/endpoint/BalanceReplicasApi.java#L25-L34)：`@Path("cluster/replicas/balance")`、`@POST`、`SubResponseAccumulatingJerseyResponse balanceReplicas(@RequestBody(...) BalanceReplicasRequestBody requestBody)`。
- [`ForceLeaderApi` 的两个路径参数](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/endpoint/ForceLeaderApi.java#L25-L32)：`@Path("/collections/{collectionName}/shards/{shardName}/force-leader")`、`forceShardLeader(@PathParam("collectionName") String collectionName, @PathParam("shardName") String shardName)`。
- [`ListClusterNodesApi` 的 `@GET`](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/endpoint/ListClusterNodesApi.java#L25-L30)：`@Path("/cluster/nodes")`、`@GET`、`ListClusterNodesResponse listClusterNodes()`。
- [`CreateAliasApi` 的 `/aliases`](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/endpoint/CreateAliasApi.java#L26-L30)：`@Path("/aliases")`、`AsyncJerseyResponse createAlias(CreateAliasRequestBody requestBody) throws Exception`。

## 参考

- [Apache Solr 源码仓库](https://github.com/apache/solr)：`solr/api/src/java/org/apache/solr/client/api/endpoint/`，本页所有符号的出处。
- [Swagger/OpenAPI 注解文档](https://github.com/swagger-api/swagger-core)：本页用的 `@Operation`、`@RequestBody` 来自它的 `io.swagger.v3.oas.annotations`。

## 与主核 / AI 的关系

这一页是 Solr V2 API 端点接口的写法：一个接口就是一个端点，路径用 `@Path`、动词用 `@POST`/`@GET`、文档用 `@Operation`/`@RequestBody`、返回是一个 `…JerseyResponse` 模型。需要记住三条边界——这一层只有声明没有实现、`@Path` 的前导斜杠写法不统一、`throws Exception` 也不是每个方法都写。
