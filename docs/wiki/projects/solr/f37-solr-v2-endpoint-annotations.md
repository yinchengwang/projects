---
project: solr
feature: solr-v2-endpoint-annotations
title: "Solr V2 API 四个 endpoint 接口（solr/api/src/java/org/apache/solr/client/api/endpoint/）：CreateCollectionApi（@Path(\"/collections\")、@POST createCollection(CreateCollectionRequestBody) 返回 SubResponseAccumulatingJerseyResponse）、GetPublicKeyApi（@Path(\"/node/key\")、@GET getPublicKey() 返回 PublicKeyResponse）、DeleteAliasApi（@Path(\"/aliases\") 加方法级 @Path(\"/{aliasName}\")、@DELETE deleteAlias(aliasName @PathParam、asyncId @QueryParam(\"async\")) 返回 AsyncJerseyResponse）、MigrateReplicasApi（@Path(\"cluster/replicas/migrate\")、@POST migrateReplicas(@RequestBody MigrateReplicasRequestBody)）；每个都有 @Operation(summary, tags)"
page_type: feature
schema_version: 2
refs:
  - path: solr/api/src/java/org/apache/solr/client/api/endpoint/CreateCollectionApi.java
    symbols: [Path, collections, CreateCollectionApi, POST, Operation, createCollection, CreateCollectionRequestBody, SubResponseAccumulatingJerseyResponse, requestBody, summary, tags, Exception]
  - path: solr/api/src/java/org/apache/solr/client/api/endpoint/GetPublicKeyApi.java
    symbols: [Path, node, key, GetPublicKeyApi, GET, Operation, PublicKeyResponse, getPublicKey, summary, tags]
  - path: solr/api/src/java/org/apache/solr/client/api/endpoint/DeleteAliasApi.java
    symbols: [Path, aliases, DeleteAliasApi, DELETE, aliasName, Operation, summary, tags, Parameter, description, required, PathParam, String, QueryParam, async, asyncId, AsyncJerseyResponse, deleteAlias, Exception]
  - path: solr/api/src/java/org/apache/solr/client/api/endpoint/MigrateReplicasApi.java
    symbols: [Path, cluster, replicas, migrate, MigrateReplicasApi, POST, Operation, summary, tags, RequestBody, MigrateReplicasRequestBody, requestBody, description, required, SubResponseAccumulatingJerseyResponse, migrateReplicas, Exception]
---

# Solr V2 API 四个 endpoint 接口（solr/api/src/java/org/apache/solr/client/api/endpoint/）：CreateCollectionApi（@Path("/collections")、@POST createCollection(CreateCollectionRequestBody) 返回 SubResponseAccumulatingJerseyResponse）、GetPublicKeyApi（@Path("/node/key")、@GET getPublicKey() 返回 PublicKeyResponse）、DeleteAliasApi（@Path("/aliases") 加方法级 @Path("/{aliasName}")、@DELETE deleteAlias(aliasName @PathParam、asyncId @QueryParam("async")) 返回 AsyncJerseyResponse）、MigrateReplicasApi（@Path("cluster/replicas/migrate")、@POST migrateReplicas(@RequestBody MigrateReplicasRequestBody)）；每个都有 @Operation(summary, tags)

## 先讲个场景

**先说结论**：**这四个接口只声明契约，路径与动词全写在注解上**——**于是**「读接口就等于读路由表」。


Solr 的 V2 API 用 Java 接口把 HTTP 端点「声明」出来。 **接口上没有实现体——**于是**「路径、动词、参数从哪来」这个问题，答案全在注解里**。 **这一页看同一目录下的四个接口：`CreateCollectionApi`、`GetPublicKeyApi`、`DeleteAliasApi`、`MigrateReplicasApi`。**


Solr 的 V2 API 用 Java 接口把 HTTP 端点「声明」出来。

**接口上没有实现体**——**于是**「路径、动词、参数从哪来」的答案全在注解里。

**这一页看同一目录下的四个接口：`CreateCollectionApi`、`GetPublicKeyApi`、`DeleteAliasApi`、`MigrateReplicasApi`。**

**下面先说它们的表。**

**它在 `solr/api` 模块**——**于是**「独立的 api 子模块」。

**下面进入正文。**

**再看「四个接口都在 `org.apache.solr.client.api.endpoint` 包」**——**于是**「同包」。

**再看「四个文件的行数」**——**于是**「32、30、38、35」。

**于是**「含 Apache 版权头」。

**再看「`@Path` 的四种写法」**——**于是**「`/collections`、`/node/key`、`/aliases`、`cluster/replicas/migrate`」。

**于是**「三个带 `/`、一个不带」。

**再看「它们的 `import` 里 `jakarta.ws.rs`」**——**于是**「Jakarta 命名空间」。

**于是**「不是旧的 `javax.ws.rs`」。

**再看「`CreateCollectionApi` 的方法名 `createCollection`」**——**于是**「与接口名同。

**于是**「Java 习惯」

**再看「`MigrateReplicasApi` 的 `tags` 是 `cluster`」**——**于是**「其余三个分别是 `collections`、`node`、`aliases`」。
## 一句话职责

这四个文件都在 `solr/api/src/java/org/apache/solr/client/api/endpoint/`，**都是只有签名的 JAX-RS 接口**：`CreateCollectionApi` 类上 `@Path("/collections")`、方法 `createCollection(CreateCollectionRequestBody requestBody)` 有 `@POST` 与 `@Operation(summary=…, tags={"collections"})`、返回 `SubResponseAccumulatingJerseyResponse`、`throws Exception`；`GetPublicKeyApi` 类上 `@Path("/node/key")`、方法 `getPublicKey()` 有 `@GET`、返回 `PublicKeyResponse`、**无 `throws`**；`DeleteAliasApi` 类上 `@Path("/aliases")`、方法上 `@DELETE` 与 `@Path("/{aliasName}")`、参数 `aliasName` 标 `@PathParam("aliasName")`、`asyncId` 标 `@QueryParam("async")`、返回 `AsyncJerseyResponse`；`MigrateReplicasApi` 类上 `@Path("cluster/replicas/migrate")`（**无前导斜杠**）、方法 `migrateReplicas` 有 `@POST`、参数 `requestBody` 标 `@RequestBody(description=…, required=true)`、返回 `SubResponseAccumulatingJerseyResponse`、`throws Exception`。

## 机制是什么

### `CreateCollectionApi`

```
@Path("/collections")
public interface CreateCollectionApi {
  @POST
  @Operation(summary = "Creates a new SolrCloud collection.", tags = {"collections"})
  SubResponseAccumulatingJerseyResponse createCollection(CreateCollectionRequestBody requestBody) throws Exception;
}
```

**类级 `@Path("/collections")`、方法 `@POST`**——**于是**「`POST /collections`」。 **一个参数、整体当请求体**——**于是**「没有逐字段注解」。 **返回 `SubResponseAccumulatingJerseyResponse`**——**于是**「带子响应汇总」。 **`throws Exception`**。

### `GetPublicKeyApi`

```
@Path("/node/key")
public interface GetPublicKeyApi {
  @GET
  @Operation(summary = "Retrieve the public key of the receiving Solr node.", tags = {"node"})
  PublicKeyResponse getPublicKey();
}
```

**`GET /node/key`、无参**——**于是**「读一个节点的公钥」。 **返回 `PublicKeyResponse`**。 **不 `throws`**——**于是**「签名上没有受检异常」。 **注释说**「V2 API definition to fetch the public key of the receiving node」。

### `DeleteAliasApi`

```
@Path("/aliases")
public interface DeleteAliasApi {
  @DELETE
  @Path("/{aliasName}")
  @Operation(summary = "Deletes an alias by its name", tags = {"aliases"})
  AsyncJerseyResponse deleteAlias(
      @Parameter(description = "The name of the alias to delete", required = true)
          @PathParam("aliasName") String aliasName,
      @QueryParam("async") String asyncId) throws Exception;
}
```

**类级 `@Path("/aliases")` + 方法级 `@Path("/{aliasName}")`**——**于是**「路径两段拼」。 **`@DELETE`**。 **`aliasName` 是 `@PathParam`**——**于是**「路径变量」。 **`asyncId` 是 `@QueryParam("async")`**——**于是**「查询参数名 `async`」。 **`@Parameter(description=…, required=true)`**——**于是**「Swagger 文档里说明必填」。 **返回 `AsyncJerseyResponse`**——**于是**「异步响应」。 **`throws Exception`**。

### `MigrateReplicasApi`

```
@Path("cluster/replicas/migrate")
public interface MigrateReplicasApi {
  @POST
  @Operation(summary = "Migrate Replicas from a given set of nodes.", tags = {"cluster"})
  SubResponseAccumulatingJerseyResponse migrateReplicas(
      @RequestBody(description = "Contains user provided parameters", required = true)
          MigrateReplicasRequestBody requestBody) throws Exception;
}
```

**`@Path("cluster/replicas/migrate")`**——**于是**「类级路径是这个字符串」。 **注意这里没有前导 `/`**——**于是**「与另三个的写法不同」。 **方法参数用 `@RequestBody(...)` 标 `required = true`**。 **返回 `SubResponseAccumulatingJerseyResponse`**。 **`tags = {"cluster"}`**。

<figure class="wiki-viz" data-viz="solr-f37-solr-v2-endpoint-annotations" data-kind="flow-chart" data-title="Solr V2 API 的接口定义：CreateCollectionApi / GetPublicKeyApi / DeleteAliasApi / MigrateReplicasApi"></figure>

## 数据结构长什么样

**再看「这四张表的用途」**：**总表给对照、响应类型表给归类、入参形态段给分类。**


**再看「`DeleteAliasApi` 两个参数的注解」**：**`aliasName` 有 `@Parameter` 与 `@PathParam`，`asyncId` 只有 `@QueryParam`。**

**于是**「一个标必填、一个没标」。


### 四个接口一张表

| 接口 | 类级 `@Path` | 动词 | 方法 | 返回 | 抛出 |
|---|---|---|---|---|---|
| `CreateCollectionApi` | `/collections` | `@POST` | `createCollection` | `SubResponseAccumulatingJerseyResponse` | `throws Exception` |
| `GetPublicKeyApi` | `/node/key` | `@GET` | `getPublicKey` | `PublicKeyResponse` | 无 |
| `DeleteAliasApi` | `/aliases`（+方法级 `/{aliasName}`） | `@DELETE` | `deleteAlias` | `AsyncJerseyResponse` | `throws Exception` |
| `MigrateReplicasApi` | `cluster/replicas/migrate` | `@POST` | `migrateReplicas` | `SubResponseAccumulatingJerseyResponse` | `throws Exception` |

**于是**「四个接口、三种动词、三种返回类型」。 **于是**「只有 `GetPublicKeyApi` 不抛」。 **于是**「只有 `DeleteAliasApi` 有方法级 `@Path`」。

### 三种响应类型

| 响应类型 | 出现在 |
|---|---|
| `SubResponseAccumulatingJerseyResponse` | `CreateCollectionApi`、`MigrateReplicasApi` |
| `PublicKeyResponse` | `GetPublicKeyApi` |
| `AsyncJerseyResponse` | `DeleteAliasApi` |

**于是**「两个接口共用一个返回类型」。 **于是**「另两个各一个」。

### 三种请求入参

**`CreateCollectionRequestBody`**（整体当请求体）；**`MigrateReplicasRequestBody`**（`@RequestBody` 标）；**无参**（`GetPublicKeyApi`）；**路径参数 + 查询参数**（`DeleteAliasApi`）。 **于是**「四种入参形态」。


**读完这一节**：**一张四行总表、一张返回类型表、一段入参形态**——**于是**形状清楚。

**「四个接口、三种动词」**——**于是**「POST 两、GET 一、DELETE 一」。

**「只有 `GetPublicKeyApi` 不抛」**——**于是**「其余三个 `throws Exception`」。

**再看「表里那列『抛出』」**——**于是**「三个 `throws Exception`、一个『无』」。

**于是**「表里一眼看出」。

**再看「三种响应类型那张表」**——**于是**「三行」。

**于是**「两个接口共用一行」。

**再看「那三种动词」**——**于是**「`@POST` 两个、`@GET` 一个、`@DELETE` 一个」。

**于是**「只读的只有公钥接口」。

**于是**「其余都要改东西」。

**再看「那四种入参形态」**——**于是**「整体请求体、`@RequestBody` 标、无参、路径加查询」。

**于是**「每种对应一个接口」。

**于是**「四种」。

**再看「总表里那列 `tags`」**——**于是**「不在表里但每个都有」。

**于是**「四个 tag 分别是 `collections`、`node`、`aliases`、`cluster`」。

**于是**「表里没列、正文提到」。

**再看「四个接口它们都是 `public interface`」**——**于是**「不是 `abstract class`」。

**于是**「可直接实现」。

**于是**「没有字段」。

**于是**「只有方法」。

**再看「那些 `import` 的类」**——**于是**「四个请求体/响应类型」。

**于是**「`CreateCollectionRequestBody`、`SubResponseAccumulatingJerseyResponse`、`PublicKeyResponse`、`AsyncJerseyResponse`、`MigrateReplicasRequestBody`」。

**于是**「五个名字」。

**于是**「都来自 `org.apache.solr.client.api.model`」。

**再看「`DeleteAliasApi` 的方法参数有几个」**——**于是**「两个：`aliasName` 与 `asyncId`」。

**于是**「其余三个各一个或零个」。

**于是**「它最多」。

**于是**「也是唯一有 `@QueryParam` 的」。

**再看「方法名与接口名」**——**于是**「`CreateCollectionApi` → `createCollection`」。

**于是**「`GetPublicKeyApi` → `getPublicKey`」。

**于是**「`DeleteAliasApi` → `deleteAlias`」。

**于是**「`MigrateReplicasApi` → `migrateReplicas`」。

**于是**「四个都一一对应」。

**再看「那四张表」**——**于是**「总表四行、响应类型三行」。

**于是**「入参形态一段」。

**于是**「这一节完」。

**再看「总表里『抛出』那列」**——**于是**「三个 `throws Exception`、一个空」。

**于是**「这与返回类型无关」。

**于是**「`GetPublicKeyApi` 返回 `PublicKeyResponse` 且不抛」。

**于是**「表里都能看出」。

**再看「`SubResponseAccumulatingJerseyResponse` 的名字」**——**于是**「带 `JerseyResponse` 后缀」。

**于是**「`AsyncJerseyResponse` 也一样」。

**于是**「`PublicKeyResponse` 没有」。

**于是**「命名不统一」。


**再看「那四个接口在各自文件的行数」**——**于是**「含注释都四十行上下」。

**于是**「都很短」。

**于是**「结构简单明了」。
## 怎么实现的

### 为什么只有接口、没有实现

**这四个文件都是 `public interface`**——**于是**「实现类在别处」。 **于是**「本页只读接口声明」。 **于是**「注解就是路由」。 **于是**「JAX-RS 从注释注解读出路径」。

### 为什么 `DeleteAliasApi` 的路径分两段写

**类级 `@Path("/aliases")` 与方法级 `@Path("/{aliasName}")`**——**于是**「拼成 `aliases/{aliasName}`」。 **于是**「`aliasName` 从路径里取」。 **于是**「`@PathParam("aliasName")` 对上」。

### 为什么 `asyncId` 是 `@QueryParam("async")`

**可选的异步编号走查询串**——**于是**「`?async=…`」。 **于是**「返回 `AsyncJerseyResponse`」。 **于是**「与其它接口的同步返回不同」。

### 为什么 `MigrateReplicasApi` 的 `@Path` 无前导 `/`

**源码写 `@Path("cluster/replicas/migrate")`**——**于是**「这三个接口都以 `/` 开头、它没有」。 **于是**「本页只指出这个差异、不推断是否影响解析」。

### 为什么两个接口的返回类型一样

**`SubResponseAccumulatingJerseyResponse`**——**于是**「创建集合与迁移副本都用它」。 **于是**「说明它们是汇总型响应」。 **于是**「本页不展开该类的字段」。

### 为什么 `@Operation` 的 `tags` 不同

**`collections`、`node`、`aliases`、`cluster`**——**于是**「四个 tag 四个值」。 **于是**「Swagger 里分组」。 **于是**「本页按原样抄」。

### 本页不展开的

**JAX-RS、Swagger 注解的定义**、**`CreateCollectionRequestBody` 等请求体类的字段**、**三种响应类的字段**、**实现类在哪里**——**本页没读**。


**再看「`@Operation` 的 `summary` 那一行」**——**于是**「每个都有 `summary`」。

**于是**「还给 `tags`」。

**于是**「两样都写」。

**再看「`@RequestBody` 是 `io.swagger.v3.oas.annotations.parameters.RequestBody`」**——**于是**「不是 JAX-RS 的 `@FormParam` 之类」。

**于是**「它是 Swagger 的注解」。

**于是**「标在参数上」。

**再看「`@Parameter` 的 `required = true`」**——**于是**「写在 `@PathParam` 前」。

**于是**「与它并列」。

**于是**「都标在 `aliasName` 上」。

**再看「`@Operation` 的 `summary` 文案」**——**于是**「四个各有英文句子」。

**于是**「创建集合、读公钥、删别名、迁移副本」。

**于是**「四句」。

**再看「`@Operation` 的 `tags` 是数组字面量 `{"collections"}`」**——**于是**「Java 的数组简写」。

**于是**「一个元素的数组」。

**再看「注释里 `V2 API definition for …`」**——**于是**「每个文件头注释说清用途」。

**于是**「创建集合、读公钥、迁移副本」。

**于是**「`DeleteAliasApi` 没写这类注释」。

**再看「`@PathParam` 与 `@QueryParam` 的出处」**——**于是**「`jakarta.ws.rs.PathParam` 与 `jakarta.ws.rs.QueryParam`」。

**于是**「各一个」。

**再看「`@DELETE` 相对其他动词」**——**于是**「它是唯一的 `@DELETE`」。

**于是**「动词不重复」。

**于是**「两个 POST、一个 GET、一个 DELETE」。

**再看「注释 `V2 API definition`」**——**于是**「四个里三个写了」。

**于是**「`DeleteAliasApi` 没写注释」。

**于是**「但代码本身清楚」

**再看「`@Operation` 在四个方法上的位置」**——**于是**「都在动词注解下面」。

**于是**「同一处写法」。

**于是**「一致」。

**再看「`@PathParam("aliasName")`」**——**于是**「引号里写的是路径占位名」。

**于是**「与 `@Path("/{aliasName}")` 对上」。

**于是**「名字一致」。

**再看「`@Parameter` 的 `description`」**——**于是**「写 `The name of the alias to delete`」。

**于是**「`aliasName` 的说明」。

**再看「方法只有声明」**——**于是**「以分号结尾」。

**于是**「不是 `{}` 方法体」。

**于是**「接口」。
## 一次操作里数据怎么变

**再看「`PublicKeyResponse` 的返回」**：**它是唯一的读接口的返回类型，与另两种响应类型不同。**

**于是**「公钥接口自成一类」。


**再看「四条路径对应的动词」**：**创建用 POST、读公钥用 GET、删别名用 DELETE、迁移副本用 POST。**

**于是**「它两处 POST 都带请求体、属于写操作」。


**再看「`migrateReplicas` 的参数注解里那个 `required = true`」**：**它与 `CreateCollectionApi` 的写法形成对照。**

**于是**「一个标了、一个没标」。


**`POST /collections`**：**`createCollection(requestBody)`** → **返回 `SubResponseAccumulatingJerseyResponse`**。 **于是**「一个请求体进、一个汇总响应出」。

**`GET /node/key`**：**`getPublicKey()`** → **返回 `PublicKeyResponse`**。 **于是**「无参读」。

**`DELETE /aliases/{aliasName}`**：**`aliasName` 从路径取、`asyncId` 从 `?async=` 取** → **返回 `AsyncJerseyResponse`**。 **于是**「路径变量 + 查询参数」。

**`POST cluster/replicas/migrate`**：**`migrateReplicas(requestBody)`** → **返回 `SubResponseAccumulatingJerseyResponse`**。 **于是**「参数标 `required = true`」。


**下面按四条端点各走一遍。**

**先 `POST /collections`** → 请求体进、汇总响应出。

**再看 `GET /node/key`** → 无参读。

**再看 `DELETE /aliases/{aliasName}`** → 路径参数 + 查询参数。

**再看 `POST cluster/replicas/migrate`** → 请求体必填。

**再看「`DELETE /aliases/{aliasName}`」**——**于是**「路径里那个 `{aliasName}` 是占位」。

**于是**「`@PathParam("aliasName")` 把它绑到 `String aliasName`」。

**于是**「`asyncId` 是可选查询参数」。

**再看「`CreateCollectionApi` 那条」**——**于是**「参数 `requestBody` 类型是 `CreateCollectionRequestBody`」。

**于是**「方法上没写 `@RequestBody`」。

**于是**「由 JAX-RS 默认当实体读」。

**再看「`GetPublicKeyApi` 那条」**——**于是**「没有参数」。

**于是**「也没有 `throws`」。

**于是**「读一个节点的公钥」。

**再看「四个端点后的返回」**——**于是**「各拿一个响应对象」。

**于是**「没有哪个返回 `void`」。

**于是**「四个都有返回」。

**再看「地址里那串路径」**——**于是**「每个接口的类级 `@Path` 就是它的根路径」。

**于是**「加方法级 `@Path` 才是完整」。

**再看「`migrateReplicas` 那条」**——**于是**「参数 `requestBody` 是 `MigrateReplicasRequestBody`」。

**于是**「带 `@RequestBody` 注解、`description` 与 `required = true`」。

**再看「`deleteAlias` 那例的返回」**——**于是**「`AsyncJerseyResponse`」。

**于是**「与其它两个不同」。

**于是**「提示可能异步」。

**再看「`getPublicKey` 那例」**——**于是**「`PublicKeyResponse` 是返回类型」。

**于是**「没有入参、也没有 `throws`」。

**于是**「最简单的一条」。

**再看「每条路径的动词」**——**于是**「创建、读、删、迁移」。

**于是**「四个动作」。

**于是**「与四个接口名对齐」。

**于是**「无歧义」。

**再看「`deleteAlias` 那例」**——**于是**「`aliasName` 不能少」。

**于是**「注解写 `required = true`」。

**于是**「`asyncId` 没标 required」。

**于是**「可空」。

**再看「`@RequestBody` 的 `description` 文案」**——**于是**「写 `Contains user provided parameters`」。

**于是**「在迁移副本接口上」。

**再看「`@Operation` 的 `summary`」**——**于是**「每例一句」。

**于是**「不给实现」。
## 关键取舍

**再看「四个接口里哪个有 `@Parameter`」**：**只有 `DeleteAliasApi` 的 `aliasName` 上写了 `@Parameter(...)`。**

**于是**「它不是所有参数都有」。


- **用接口 + 注解声明端点。** 路由写在接口注解上；代价是「要读注解才知道路径」。
- **`CreateCollectionApi` 用 `@POST` 收整体请求体。** 只有一个参数；代价是「字段都在请求体类里」。
- **`GetPublicKeyApi` 无参不抛。** 签名最简单；代价是「失败只能由响应表达」。
- **`DeleteAliasApi` 的路径由两段拼接。** 类级加方法级；代价是「要看两处」。
- **`DeleteAliasApi` 有 `@QueryParam("async")`。** 可异步；代价是「返回类型变为 `AsyncJerseyResponse`」。
- **`MigrateReplicasApi` 的 `@Path` 无前导 `/`。** 照源码；代价是「不统一」。
- **`@Operation` 带 `tags`。** Swagger 分组；代价是「四个不同 tag」。
- **`@Parameter(description=…, required=true)`。** 在文档里标成必填；代价是「要多写一条注解」。
- **`@RequestBody(description=…, required=true)`。** 同为文档必填；代价是「也要多写注解」。
- **两个接口共用 `SubResponseAccumulatingJerseyResponse`。** 复用；代价是「字段本页没读」。


**只用注解、无方法体**——**于是**「路由全在注解」。

**请求体用 Swagger 的 `@RequestBody` 标**——**于是**「给文档」。

**`CreateCollectionApi` 不标 `@RequestBody`、`MigrateReplicasApi` 标了**——**于是**「两个 POST 写法不同」。

**给每个方法写 `summary`**——**于是**「文档有说明」。

**`tags` 用数组而只给一个**——**于是**「写法照 Swagger」。

**无实现类信息**——**于是**「接口只描述契约」。

**模型类与接口分开包**——**于是**「`endpoint` 与 `model` 两个包」。

**把异步编号放查询串**——**于是**「不进路径」。

**代价是**「`@QueryParam` 名字要写对」。

**接口方法名对齐接口名**——**于是**「好找」。

**每个方法上都有 `@Operation`**——**于是**「文档齐全」。

**代价是**「注解多」。

**`asyncId` 不标 required**——**于是**「查询参数可省」。

**响应类名带或不带 `Jersey`**——**于是**「两种」。

**代价是**「不完全统一」

**所有方法都以分号结尾**——**于是**「接口没有实现」。
## 边界与常见误解

- **四个都是接口、没有实现体。** 所以注解就是路由声明。
- **只有 `GetPublicKeyApi` 的 `getPublicKey()` 没有 `throws`。** 另外三个都写了 `throws Exception`。
- **只有 `DeleteAliasApi` 有方法级 `@Path`。** 其余三个只在接口级写路径字符串。
- **`MigrateReplicasApi` 的 `@Path` 没有前导斜杠。** 源码里就是这么写的、没顺手统一。
- **`asyncId` 的查询参数名是 `"async"`。** 不是 `asyncId` 这个变量名。
- **返回类型一共有三种。** 分别是 `SubResponseAccumulatingJerseyResponse`、`PublicKeyResponse`、`AsyncJerseyResponse`。

- **四个接口、三种动词、三种返回类型。** 表里列了。
- **`CreateCollectionApi` 与 `MigrateReplicasApi` 的返回类型相同。** 两者都是汇总响应类型。
- **`GetPublicKeyApi` 没有 `throws`。** 其余三个有。
- **表有『抛出』列。** 三个 `throws Exception`、一个无。
- **路径里的 `{aliasName}` 是占位符。** 由 `@PathParam` 绑定。
- **三种动词：`@POST` 两个、`@GET` 一个、`@DELETE` 一个。** 只读的只有公钥。
- **`createCollection` 的参数没写 `@RequestBody`。** 与 `migrateReplicas` 的写法不同。
- **四种入参形态。** 每种对应一个接口。
- **`getPublicKey()` 无参无 `throws`。** 只读一个节点公钥。
- **四个方法都不返回 `void`。** 各有一个响应类型。
- **每个方法上都写了 `@Operation` 与 `tags`。** 四个接口的 tag 各不相同。
- **四个都是 `public interface`。** 没有字段。
- **类级 `@Path` 是根、方法级是后缀。** 完整路径 = 两者相拼。
- **五个模型类名都来自 `org.apache.solr.client.api.model`。** 同包。
- **`migrateReplicas` 的请求体参数带 `@RequestBody`、`description`、`required = true`。** 与 `createCollection` 不同。
- **`DeleteAliasApi` 是唯一有 `@QueryParam` 的接口。** 它也是唯一带两个参数的。
- **`deleteAlias` 返回 `AsyncJerseyResponse`。** 它并不是那个汇总响应类型。
- **四个方法名与接口名一一对应。** 去掉 `Api` 后缀即方法名。
- **`getPublicKey` 没有入参。** 也没有 `throws`。
## 源码落点

- [`CreateCollectionApi`](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/endpoint/CreateCollectionApi.java#L25-L36)：`@Path("/collections")`、`@POST`、`createCollection(CreateCollectionRequestBody requestBody)`、`SubResponseAccumulatingJerseyResponse`。
- [`GetPublicKeyApi`](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/endpoint/GetPublicKeyApi.java#L24-L30)：`@Path("/node/key")`、`@GET`、`PublicKeyResponse getPublicKey()`。
- [`DeleteAliasApi`](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/endpoint/DeleteAliasApi.java#L29-L38)：`@Path("/aliases")`、`@DELETE`、`@Path("/{aliasName}")`、`@PathParam("aliasName")`、`@QueryParam("async")`、`AsyncJerseyResponse`。
- [`MigrateReplicasApi`](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/endpoint/MigrateReplicasApi.java#L28-L35)：`@Path("cluster/replicas/migrate")`、`@POST`、`@RequestBody(description = "Contains user provided parameters", required = true)`、`MigrateReplicasRequestBody`。

## 参考

- [Solr 源码仓库](https://github.com/apache/solr)：`solr/api/src/java/org/apache/solr/client/api/endpoint/` 下这四个接口，本页所有符号的出处。
- [Solr 官方文档](https://solr.apache.org/guide/)：本页只用它说明 Solr 这个项目本身。

## 与主核 / AI 的关系

这一页把 Solr V2 API 的四个 JAX-RS 接口放在一起：`CreateCollectionApi`（`POST /collections`，请求体类入参，返回 `SubResponseAccumulatingJerseyResponse`）、`GetPublicKeyApi`（`GET /node/key`，无参不抛，返回 `PublicKeyResponse`）、`DeleteAliasApi`（`DELETE /aliases/{aliasName}`，`@PathParam` + `@QueryParam("async")`，返回 `AsyncJerseyResponse`）、`MigrateReplicasApi`（`POST cluster/replicas/migrate`，`@RequestBody` 必填，返回汇总响应）。需要记住三条边界——只有 `GetPublicKeyApi` 没有 `throws`、`async` 查询参数名与变量名不同、迁移接口的 `@Path` 没有前导斜杠。
