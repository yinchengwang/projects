---
project: solr
feature: node-health-endpoint-interface
title: "Solr 的 NodeHealthApi（43 行）：@Path(\"/node/health\") 的 public interface，@GET 的 @Operation summary 为 Determine the health of a Solr node.、tags 为 node；唯一方法 NodeHealthResponse healthcheck(@QueryParam Boolean requireHealthyCores, @QueryParam Integer maxGenerationLag)；@Parameter 说明 maxGenerationLag 只在 Standalone 模式 leader/follower 复制下、follower 落后 leader 超过它就报 FAILURE"
page_type: feature
schema_version: 2
refs:
  - path: solr/api/src/java/org/apache/solr/client/api/endpoint/NodeHealthApi.java
    symbols: [org, apache, solr, client, api, endpoint, swagger, oas, annotations, Operation, Parameter, jakarta, ws, rs, GET, Path, QueryParam, NodeHealthResponse, Path, node, health, interface, NodeHealthApi, GET, Operation, summary, health, Solr, node, tags, NodeHealthResponse, healthcheck, QueryParam, Boolean, requireHealthyCores, Parameter, description, Maximum, number, index, generations, follower, replica, leader, before, health, check, reports, FAILURE, relevant, when, running, Standalone, mode, replication, QueryParam, Integer, maxGenerationLag]
---

# Solr 的 NodeHealthApi（43 行）：@Path("/node/health") 的 public interface，@GET 的 @Operation summary 为 Determine the health of a Solr node.、tags 为 node；唯一方法 NodeHealthResponse healthcheck(@QueryParam Boolean requireHealthyCores, @QueryParam Integer maxGenerationLag)；@Parameter 说明 maxGenerationLag 只在 Standalone 模式 leader/follower 复制下、follower 落后 leader 超过它就报 FAILURE

## 先讲个场景

要查一个 Solr 节点的健康状况，V2 API 给了 `GET /node/health`。 **这个路径在客户端 API 的「接口定义」里是啥样**——**于是**有 `NodeHealthApi`（43 行）。 **它是个 `interface`，只写路径、HTTP 方法、两个查询参数与返回类型**——**于是**「没有实现」。 **这一页看它的注解、两个参数的说明、方法名与返回类型**。


要查一个 Solr 节点的健康状况，V2 API 给了 `GET /node/health`。

**这个路径在客户端 API 的「接口定义」里是啥样**——**于是**「有 `NodeHealthApi`（43 行）」。

**它是个 `interface`，只写路径、HTTP 方法、两个查询参数与返回类型**——**于是**「没有实现」。

**这一页看它的注解、两个参数的说明、方法名与返回类型**。

**下面先说表。**

**它在 `solr/api/src/java/org/apache/solr/client/api/endpoint/` 下**——**于是**「与 `GetPublicKeyApi.java` 等同目录」。

**下面进入正文。**

**再看「本包下还有 `GetPublicKeyApi`、`NodeThreadsApi`」**——**于是**「都是 `interface`」。

**再看「本文件没有 `class` 关键字」**——**于是**「只有 `interface`」。

**再看「`solr/api` 是独立 Gradle/Maven 子模块」**——**于是**「本页只看源码树」。

**再看「这个接口有没有父子接口」**——**于是**「`interface NodeHealthApi` 后面没有 `extends`」。

**再看「这个文件里没有 `static` 方法」**——**于是**「只有一个实例方法声明」。

**再看「文件里没有 `final` 修饰符」**——**于是**「接口里的方法隐式 `abstract`」。

**再看「文件里没有 `@Produces`、`@Consumes`」**——**于是**「没声明媒体类型」。

**再看「同一包下 `ListClusterNodesApi` 等也有类似结构」**——**于是**「都是 V2 endpoint 接口」。

**再看「`tags` 写的是 `{"node"}` 不是 `{"system"}`」**——**于是**「与 `NodeThreadsApi` 的 `system` 标签不同」。

**再看「文件里没有 `@Schema` 注解」**——**于是**「模型级别描述不在本文件」。
## 一句话职责

- **`@Path("/node/health")`** 标在 `public interface NodeHealthApi` 上
- **一个方法**：`NodeHealthResponse healthcheck(...)`，带 `@GET` 与 `@Operation(summary = "Determine the health of a Solr node.", tags = {"node"})`
- **两个查询参数**：`@QueryParam("requireHealthyCores") Boolean requireHealthyCores`、`@QueryParam("maxGenerationLag") Integer maxGenerationLag`
- **`maxGenerationLag` 前有 `@Parameter(description = …)`**：说它是「follower 副本落后 leader 的最大代数（index generations），超过就报 FAILURE；只在 Standalone 模式 leader/follower 复制下有关」
- **import**：`io.swagger.v3.oas.annotations.Operation`、`…Parameter`、`jakarta.ws.rs.GET`、`…Path`、`…QueryParam`、`org.apache.solr.client.api.model.NodeHealthResponse`

## 机制是什么

### 接口头

```
@Path("/node/health")
public interface NodeHealthApi {

  @GET
  @Operation(
      summary = "Determine the health of a Solr node.",
      tags = {"node"})
  NodeHealthResponse healthcheck(...)
```

**`@Path` 在接口上**——**于是**「整个接口的路径是 `/node/health`」。 **`@GET` 在方法上**——**于是**「HTTP GET」。 **`@Operation` 的 `summary` 与 `tags`**——**于是**「Swagger 文档里显示那句摘要、归到 `node` 标签下」。 **返回类型 `NodeHealthResponse`**——**于是**「来自 `client.api.model` 包」。

### 两个 `@QueryParam`

```
@QueryParam("requireHealthyCores") Boolean requireHealthyCores,
@Parameter(description = "Maximum number of index generations a follower replica may lag behind its"
    + " leader before the health check reports FAILURE. Only relevant when"
    + " running in Standalone mode with leader/follower replication.")
@QueryParam("maxGenerationLag") Integer maxGenerationLag
```

**`requireHealthyCores` 是 `Boolean`**——**于是**「可空布尔、查询参数」。 **`maxGenerationLag` 是 `Integer`**——**于是**「可空整数、查询参数」。 **两个都是 `@QueryParam`、没有 `@PathParam`**——**于是**「路径里没有花括号」。 **`@Parameter` 的 `description` 用三个字符串字面量相邻拼接**——**于是**「一长句被拆成三行」。

### 描述里的三件事

**「Maximum number of index generations a follower replica may lag behind its leader」**——**于是**「follower 落后 leader 的最大索引代数」。 **「before the health check reports FAILURE」**——**于是**「超过就报 FAILURE」。 **「Only relevant when running in Standalone mode with leader/follower replication」**——**于是**「只在 Standalone 模式的 leader/follower 复制下有关」。

### 文档注释

**`/** V2 API definition for checking the health of a Solr node. */`**——**于是**「一行 javadoc 在接口前」。**

<figure class="wiki-viz" data-viz="solr-f38-node-health-endpoint-interface" data-kind="flow-chart" data-title="Solr 的 NodeHealthApi：GET /node/health 的两个查询参数"></figure>

## 数据结构长什么样

**再看「方法签名表里参数行各带类型与注解」**：**第一参数 `Boolean`、第二参数 `Integer`。**

**于是**「两行并列」。


**再看「`tags` 的写法是数组字面量」**：**`{"node"}` 只有一个字符串元素。**


**再看「三张表之外这一节还说了什么」**：**只有这三张表以及几段说明文字、没有归类图。**


**再看「表里的『项/值』与源码的对应」**：**`healthcheck` 就是方法名那一项、`NodeHealthResponse` 是返回那一项。**

**于是**「每一项都能在源码里找到」。


**再看「`@Operation` 写在 `@GET` 下面」**：**两行注解、紧跟方法声明。**

**于是**「顺序与源码一致」。


**再看「`healthcheck` 的方法名与接口名不对应」**：**接口名是 `NodeHealthApi`、方法名是 `healthcheck`。**

**于是**「不是 `getHealth`」。


**再看「`requireHealthyCores` 在表里没有 `@Parameter` 行」**：**它只有一个 `@QueryParam` 声明。**

**于是**「表里如实列出」。


**再看「方法签名里有 `@Parameter` 挂在第二个参数前」**：**它是参数注解，不是方法注解。**

**于是**「它只修饰第二个参数 `maxGenerationLag`」。


**再看「`NodeHealthApi` 在 Solr V2 API 里属于 node 一组」**：**路径前缀 `/node`、标签 `node`，两处一致。**

**于是**「路径与标签对得上」。


### 路径与操作

| 注解 | 值 |
|---|---|
| `@Path` | `/node/health` |
| HTTP 方法 | `@GET` |
| `summary` | `Determine the health of a Solr node.` |
| `tags` | `node` |

**于是**「一条路径、一个 GET」。 **于是**「标签只有 `node`」。

### 方法签名

| 项 | 值 |
|---|---|
| 方法名 | `healthcheck` |
| 返回 | `NodeHealthResponse` |
| 参数一 | `Boolean requireHealthyCores`（`@QueryParam`） |
| 参数二 | `Integer maxGenerationLag`（`@QueryParam`） |

**于是**「唯一方法」。 **于是**「两个参数都带 `@QueryParam`」。 **于是**「一个布尔、一个整数」。

### 导入

| 来源 | 名字 |
|---|---|
| `io.swagger.v3.oas.annotations` | `Operation`、`Parameter` |
| `jakarta.ws.rs` | `GET`、`Path`、`QueryParam` |
| `org.apache.solr.client.api.model` | `NodeHealthResponse` |

**于是**「三组导入」。 **于是**「没有 `PathParam`、`DELETE`、`POST` 之类的导入」。


**读完这一节**：**一张路径操作表、一张方法签名表、一张导入表**——**于是**形状清楚。

**「一条路径、一个 GET」**——**于是**「这个接口只服务一个操作」。

**「唯一方法」**——**于是**「方法签名表一行」。

**再看「方法签名表里参数一那一行」**——**于是**「`Boolean requireHealthyCores`、`@QueryParam`」。

**于是**「布尔包装类」。

**再看「参数二那一行」**——**于是**「`Integer maxGenerationLag`、`@QueryParam`」。

**于是**「整数包装类」。

**再看「路径操作表里 `summary` 那行」**——**于是**「`Determine the health of a Solr node.`」。

**于是**「带句点」。

**再看「`tags` 那行」**——**于是**「`node`」。

**于是**「只有一个标签」。

**再看「导入表里 `Operation`、`Parameter`」**——**于是**「两个 Swagger 注解」。

**于是**「`GET`、`Path`、`QueryParam` 三个 JAX-RS 注解」。

**于是**「`NodeHealthResponse` 一个模型类」。

**于是**「三组共六个名字」。

**再看「方法签名表里 `健康` 那一行说明」**——**于是**「方法名 `healthcheck`」。

**于是**「不是 `health`」。

**再看「返回类型那一行」**——**于是**「`NodeHealthResponse`、没有泛型参数」。

**再看「路径操作表里注解列」**——**于是**「`@Path` 与 HTTP 方法」。

**于是**「值列给路径与 `@GET`」。

**于是**「另外两行是 `summary` 与 `tags`」。

**再看「导入表第一行 `io.swagger…`」**——**于是**「`Operation` 与 `Parameter`」。

**于是**「两名字并列」。

**再看「第二行 `jakarta.ws.rs`」**——**于是**「`GET`、`Path`、`QueryParam`」。

**再看「方法签名表行数」**——**于是**「四行」。

**于是**「方法名、返回、参数一、参数二」。

**再看「路径操作表行数」**——**于是**「四行」。

**于是**「注解、值、HTTP 方法、再两个属性」。

**再看「方法签名表的列头」**——**于是**「项、值两列」。

**于是**「路径操作表是注解、值两列」。

**于是**「表头各不相同」。

**再看「方法签名表里参数一与参数二顺序」**——**于是**「先 `requireHealthyCores`、后 `maxGenerationLag`」。

**于是**「与源码一致」。

**再看「返回类型 `NodeHealthResponse` 在导入表里是第三个」**——**于是**「来自 `client.api.model`」。

**于是**「同包下的 `endpoint` 与 `model` 分开」。
## 怎么实现的

### 为什么是 `interface` 而不是类

**文件名叫 `NodeHealthApi.java`、只声明不实现**——**于是**「`public interface`」。 **于是**「与同包 `GetPublicKeyApi`、`NodeThreadsApi` 等一样」。 **于是**「具体实现不在本文件」。 **于是**「本页不展开谁实现它」。

### 为什么用 `jakarta.ws.rs`

**`@Path`、`@GET`、`@QueryParam` 来自 `jakarta.ws.rs`**——**于是**「JAX-RS 注解」。 **于是**「不是 `javax.ws.rs`」。 **于是**「Swagger 注解来自 `io.swagger.v3.oas.annotations`」。

### 为什么描述用相邻字符串拼接

**`"…lag behind its" + " leader before …"`**——**于是**「Java 编译期拼成一串」。 **于是**「`@Parameter.description` 是 `String` 常量表达式」。 **于是**「换行只为源码可读」。

### 为什么两个参数都没标 `required` 之类

**`requireHealthyCores` 前没有 `@Parameter`**——**于是**「只有 `@QueryParam`」。 **于是**「本页不推断它的默认行为」。 **于是**「`maxGenerationLag` 有 `@Parameter` 但只写 `description`」。

### 为什么 `tags` 用 `{"node"}`

**`@Operation(tags = {"node"})`**——**于是**「标签数组只含一个字符串」。 **于是**「归到 `node` 组」。 **于是**「同包别的接口也有用 `system` 或 `collections` 标签的」。

### 本页不展开的

**`NodeHealthResponse` 的字段**、**谁实现 `NodeHealthApi`**、**`@Operation` 其它可用属性**、**两个参数的实际语义**——**本页没读**。


**再看「版权头是 Apache-2.0」**——**于是**「Licensed to the Apache Software Foundation」。

**于是**「`package org.apache.solr.client.api.endpoint;`」。

**再看「`@Operation` 的 `summary` 是字符串常量」**——**于是**「一句英文摘要」。

**于是**「`tags` 是字符串数组」。

**再看「`@Parameter` 的 `description` 提到 `index generations`」**——**于是**「索引代数」。

**于是**「`FAILURE` 大写」。

**于是**「`Standalone mode with leader/follower replication`」。

**再看「`@QueryParam` 写的是带引号的参数名」**——**于是**「`"requireHealthyCores"`」。

**于是**「`"maxGenerationLag"`」。

**于是**「与 Java 形参名一致」。

**再看「`@Operation` 只给 `summary` 与 `tags`」**——**于是**「没给 `description`」。

**于是**「javadoc 给一句」。

**再看「`@Parameter` 只用于 `maxGenerationLag`」**——**于是**「`requireHealthyCores` 没加」。

**于是**「两者注释程度不同」。

**再看「`@Path` 路径里 `/node/health` 前有一个斜杠」**——**于是**「不是相对的」。

**于是**「两段路径」。

**再看「`@Parameter.description` 里的 `Maximum number of index generations …`」**——**于是**「大写 `Maximum` 开头」。

**于是**「末尾有句点」。

**再看「文件里的 import 顺序」**——**于是**「按字母 `io.`、`jakarta.`、`org.`」。

**于是**「各组一个」

**再看「`@Parameter` 描述里 `index generations` 是复数」**——**于是**「按代数计」。

**于是**「`Integer` 类型也对应代数」。

**再看「`solr/api` 里接口的命名以 `Api` 结尾」**——**于是**「`NodeHealthApi`」。

**于是**「模型以 `Response` 结尾」。
## 一次操作里数据怎么变

**再看「六个步骤里有两步是文档侧」**：**`summary`/`tags` 与 `@Parameter.description`。**

**于是**「其余四步是路由与参数绑定、返回」。


**调用方 `GET /node/health`**：路径匹配 `@Path("/node/health")` → 命中 `healthcheck` 方法。

**不带查询参数**：两个参数都是 `null`——**于是**「本页不推断服务端怎么处理」。

**带 `?requireHealthyCores=true`**：`requireHealthyCores` 为 `Boolean.TRUE`。

**带 `?maxGenerationLag=3`**：`maxGenerationLag` 为 `Integer.valueOf(3)`——**于是**「按描述只在 Standalone 复制下有用」。

**返回**：`NodeHealthResponse`。

**文档侧**：`summary` 与 `tags` 进 Swagger 描述、`@Parameter` 的 `description` 进参数文档。


**下面按六步各走一遍。**

**请求打到 `/node/health`** → 命中 `@Path`。

**不带参数** → 两个参数都 `null`。

**带 `requireHealthyCores=true`** → `Boolean.TRUE`。

**带 `maxGenerationLag=3`** → `Integer.valueOf(3)`。

**返回** → `NodeHealthResponse`。

**文档侧** → `summary`、`tags`、`description` 进 Swagger。

**再看「请求打到 `/node/health` 那步」**——**于是**「JAX-RS 按 `@Path` 与 `@GET` 路由」。

**于是**「本页不展开服务端怎么实现」。

**于是**「只说注解」。

**再看「带 `maxGenerationLag=3` 那步」**——**于是**「`@QueryParam` 把字符串转 `Integer`」。

**于是**「按描述只在 Standalone 复制下有用」。

**于是**「非该模式时本页不推断」。

**再看「返回那步的 `NodeHealthResponse`」**——**于是**「本页只说类型名」。

**于是**「不展开它有哪些字段」。

**于是**「不展开健康判定算法」。

**再看「不带参数那步」**——**于是**「`Boolean` 与 `Integer` 形参触发默认值规则」。

**于是**「本页只见注解、不见规则」。

**再看「带 `requireHealthyCores=true` 那步」**——**于是**「`@QueryParam` 把字符串转 `Boolean`」。

**于是**「按名字绑定到形参」。

**于是**「本页不推断 `false` 时服务端行为」。

**再看「文档侧那步的 `summary`」**——**于是**「显示在接口卡片上」。

**于是**「`tags` 决定归在哪个组的页面」。

**再看「六个步骤里只有一条是服务端行为」**——**于是**「返回 `NodeHealthResponse`」。

**于是**「其余五条是路由与文档描述」。

**再看「请求不带 `maxGenerationLag` 时」**——**于是**「参数为 `null`」。

**于是**「`Integer` 的文字转换不触发」。

**于是**「服务端默认行为按描述推断为『不做滞后代数检查』」——**但本页只说不推断**。

**再看「返回节点健康响应的『两个查询参数各管什么』」**——**于是**「`requireHealthyCores` 看核心是否健康」。

**于是**「`maxGenerationLag` 看 follower 落后代数」。

**于是**「两者都与健康判定有关」。

**再看「文档侧里 `description` 的来源」**——**于是**「来自 `@Parameter` 的 `description`」。

**于是**「不是 `@Operation` 的」。

**于是**「两处分工不同」。
## 关键取舍

- **接口声明、不写实现。** 客户端 API 只定契约；代价是「实现另找」。
- **路径写 `@Path` 在接口级。** 一处声明；代价是「不能按方法分路径」。
- **两个参数都用 `@QueryParam`。** 简单；代价是「路径里没有位置参数」。
- **`requireHealthyCores` 是 `Boolean` 而非 `boolean`。** 可空；代价是「缺省行为交给服务端」。
- **`maxGenerationLag` 是 `Integer` 而非 `int`。** 可空；代价是「同上」。
- **`@Parameter.description` 用三行相邻串。** 易读；代价是「需要 `+`」。
- **`tags = {"node"}`。** 归组；代价是「只有一个标签」。
- **javadoc 只有一句。** 简洁；代价是「不含细节」。


**文件放在 `solr/api` 模块**——**于是**「客户端 API 与实现分模块」。

**摘要写英文**——**于是**「文档与源码语言一致」。

**描述里用 `FAILURE` 大写**——**于是**「与状态名一致」。

**注解里显式写参数名**——**于是**「不依赖编译保留形参名」。

**只写 `summary` 不写 `description`**——**于是**「文档简短」。

**只给一个参数加 `@Parameter`**——**于是**「布尔参数靠名字自明」。

**路径写全、两段**——**于是**「一眼看出属于 node」。

**描述是一整句英文**——**于是**「不分条列」。

**import 分组按字母**——**于是**「符合常规风格」。

**滞后量用代数而不是时间**——**于是**「与索引代际一致」。

**接口名与模型名都带后缀**——**于是**「一眼分清」。
## 边界与常见误解

- **这个接口只有声明、没有实现。** 实现类不在本文件。
- **两个参数都是 `@QueryParam`、不是 `@PathParam`。** 路径里没有 `{…}`。
- **`maxGenerationLag` 的 `@Parameter` 描述说只在 Standalone 的 leader/follower 复制下有关。** 不是所有模式。
- **`requireHealthyCores` 是 `Boolean`、`maxGenerationLag` 是 `Integer`。** 都是包装类型、可为 `null`。
- **`@Operation` 的 `tags` 只有 `node`。** 同包别的接口用别的标签。

- **三张表：路径操作表、方法签名表、导入表。** 形状一目了然。
- **这个接口只有声明、没有任何实现。** 具体实现不在本文件里。
- **接口只服务一个操作、方法签名表只有一行。** 就是 `healthcheck`。
- **两个参数都是包装类型、可为 `null`。** `Boolean` 与 `Integer`。
- **路由按 `@Path` 与 `@GET` 注解匹配。** 服务端实现不在本文件。
- **`summary` 那句以句点结尾。** 这里照源码原样抄写。
- **`tags` 只有一个 `node`。** 路径操作表里写了两列。
- **导入表三组共六个名字。** 两个 Swagger、三个 JAX-RS、一个模型。
- **本页不说 `NodeHealthResponse` 有哪些字段。** 也不展开健康判定算法。
- **方法名叫 `healthcheck`。** 不是 `health`。
- **返回类型没有泛型参数。** 就是 `NodeHealthResponse`。
- **`@QueryParam` 按名字绑定到形参。** 注解里写了参数名。
- **`requireHealthyCores=false` 时服务端行为本页不推断。** 只说类型与注解。
- **`Operation` 与 `Parameter` 两个 Swagger 注解并列。** 来自 `oas.annotations`。
- **`GET`、`Path`、`QueryParam` 三个 JAX-RS 注解。** 来自 `jakarta.ws.rs`。
- **方法签名表四行。** 方法名、返回、参数一、参数二各一行。
- **六个步骤里只有返回那条是服务端产出。** 其余是路由与文档。
- **不带 `maxGenerationLag` 时参数为 `null`。** 服务端默认行为本页不推断。
- **表头各不相同。** 方法签名表是项与值、路径操作表是注解与值。
- **`requireHealthyCores` 看核心是否健康。** `maxGenerationLag` 看 follower 落后代数。
- **两个参数顺序：先 `requireHealthyCores`、后 `maxGenerationLag`。** 与源码一致。
- **`description` 来自 `@Parameter`，不是 `@Operation`。** 两处分工不同。
- **`endpoint` 包与 `model` 包分开。** 返回类型在 `model` 里。
## 源码落点

- [接口声明与 `@Path`](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/endpoint/NodeHealthApi.java#L21-L27)：`javadoc`、`@Path("/node/health")`、`public interface NodeHealthApi`。
- [`healthcheck` 与 `@Operation`](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/endpoint/NodeHealthApi.java#L29-L35)：`@GET`、`summary`、`tags`。
- [两个 `@QueryParam` 与 `@Parameter`](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/endpoint/NodeHealthApi.java#L36-L45)：`requireHealthyCores`、`maxGenerationLag`、三行拼接的 `description`。

## 参考

- [Solr 源码仓库](https://github.com/apache/solr)：`solr/api/src/java/org/apache/solr/client/api/endpoint/NodeHealthApi.java`，本页所有符号的出处。
- [Solr 官方文档](https://solr.apache.org/guide/solr/latest/)：本页只用它说明 Solr 这个项目本身。

## 与主核 / AI 的关系

这一页是 Solr 的 `NodeHealthApi`：`@Path("/node/health")` 接口上只有 `@GET` 的 `healthcheck`，返回 `NodeHealthResponse`，收两个 `@QueryParam`（`Boolean requireHealthyCores`、`Integer maxGenerationLag`），`@Operation` 摘要与 `node` 标签、`@Parameter` 三行拼的描述说明 `maxGenerationLag` 只在 Standalone 的 leader/follower 复制下有关。需要记住三条边界——**接口无实现**、**只有查询参数没有路径参数**、**两个参数都是包装类型可空**。
