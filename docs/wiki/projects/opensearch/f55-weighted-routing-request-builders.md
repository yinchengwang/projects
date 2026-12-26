---
project: opensearch
feature: weighted-routing-request-builders
title: "加权路由的两个请求构造器：删除那个继承 ClusterManagerNodeOperationRequestBuilder、带 setVersion 与 setAwarenessAttribute；查询那个继承只读基类、带 setRequestLocal 与 setAwarenessAttribute；两者都是 since 2.4.0 的 @PublicApi"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/delete/ClusterDeleteWeightedRoutingRequestBuilder.java
    symbols: [ClusterDeleteWeightedRoutingRequestBuilder, ClusterManagerNodeOperationRequestBuilder, OpenSearchClient, ClusterDeleteWeightedRoutingAction, ClusterDeleteWeightedRoutingRequest, ClusterDeleteWeightedRoutingResponse, PublicApi, setVersion, setAwarenessAttribute, request, long, String]
  - path: server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/get/ClusterGetWeightedRoutingRequestBuilder.java
    symbols: [ClusterGetWeightedRoutingRequestBuilder, ClusterManagerNodeReadOperationRequestBuilder, OpenSearchClient, ClusterGetWeightedRoutingAction, ClusterGetWeightedRoutingRequest, ClusterGetWeightedRoutingResponse, PublicApi, setRequestLocal, setAwarenessAttribute, request, boolean, String]
  - path: server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/get/ClusterGetWeightedRoutingAction.java
    symbols: [ClusterGetWeightedRoutingAction, INSTANCE, NAME, ActionType, ClusterGetWeightedRoutingResponse]
  - path: server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/delete/ClusterDeleteWeightedRoutingAction.java
    symbols: [ClusterDeleteWeightedRoutingAction, INSTANCE, NAME, ActionType, ClusterDeleteWeightedRoutingResponse]
---

# 加权路由的两个请求构造器：删除那个继承 ClusterManagerNodeOperationRequestBuilder、带 setVersion 与 setAwarenessAttribute；查询那个继承只读基类、带 setRequestLocal 与 setAwarenessAttribute；两者都是 since 2.4.0 的 @PublicApi

## 先讲个场景

集群开了**加权路由**（按「感知属性」把权重分配给各可用区）。**用户要查那些权重、或者删掉它们。** **Java 客户端要一个顺手的构造器：设条件、然后发起请求。**


第二层麻烦是**「客户端要顺手的调法」**：设条件、发请求。**


这两件事都在集群管理节点上办理，但一个是写、一个是读。


这两个操作在 Java 客户端里各有一个请求构造器，下面逐个看它们的 setter。


这两个构造器就是给这条路径准备的，各带一组与自身请求相配的 setter。


下面先看它们的形状，再看设置时发生了什么。


一句话：这两个类都被放在 weighted 包下，紧挨各自的请求与响应类。


一开始就要分清两条不一样的动作：一条删除、一条查询。


删除完成后，集群里就不再按权重挑选节点了，这一点是那类操作共有的目的。

第二层是**「两个操作的条件不完全一样」**：删除对版本有要求，查询对是否本地有要求。**
## 一句话职责

两个类都只做一件事：继承一个操作基类、构造时传「一个新建的请求」、然后暴露几个 `setXxx(...)` 并 `return this`。

- **`ClusterDeleteWeightedRoutingRequestBuilder`** 继承 `ClusterManagerNodeOperationRequestBuilder<…>`——有 `setVersion(long)` 与 `setAwarenessAttribute(String)`。
- **`ClusterGetWeightedRoutingRequestBuilder`** 继承 `ClusterManagerNodeReadOperationRequestBuilder<…>`——有 `setRequestLocal(boolean)` 与 `setAwarenessAttribute(String)`。

两者都标 `@PublicApi(since = "2.4.0")`。

## 机制是什么

### 删除构造器：两个 setter

```
public ClusterDeleteWeightedRoutingRequestBuilder setVersion(long version) {
    request.setVersion(version);
    return this;
}
public ClusterDeleteWeightedRoutingRequestBuilder setAwarenessAttribute(String attribute) {
    request.setAwarenessAttribute(attribute);
    return this;
}
```

**每个 setter 做两件事**：把参数转交给那个 `request` 的相应方法、然后 `return this`（链式）。

**「`request` 是基类里的字段」**——**于是在 `super(client, action, new ClusterDeleteWeightedRoutingRequest())` 里给它一个新建的请求对象**。

**`setVersion` 收 `long`**——**一个版本号**。 **为什么删除要版本号**——**并发控制**（本页只按「有这个方法、收 long」说）。

### 查询构造器：local 而非版本

```
public ClusterGetWeightedRoutingRequestBuilder setRequestLocal(boolean local) {
    request.local(local);
    return this;
}
public ClusterGetWeightedRoutingRequestBuilder setAwarenessAttribute(String attribute) {
    request.setAwarenessAttribute(attribute);
    return this;
}
```

**查到的是「请求可以本地执行」的开关**——**`boolean local`**。 **注意它调的 `request.local(local)`，方法名不是 `setRequestLocal`**——**构造器的方法名与请求上的方法名不同。**

### 两个 setter 的公共那个

**两个构造器都有 `setAwarenessAttribute(String attribute)`**——**都调 `request.setAwarenessAttribute(attribute)`**。 **于是**「感知属性」是两边都要设的条件。

### 两个基类

**删除：`ClusterManagerNodeOperationRequestBuilder`**——**「集群管理器节点上的操作」类基类**。
**查询：`ClusterManagerNodeReadOperationRequestBuilder`**——**「读」的那个**。

**于是**一个属于「写操作」那一条、一个属于「读操作」那一条——**两者是平行类**、不是一个继承另一个。

### 那个构造器

```
public ClusterDeleteWeightedRoutingRequestBuilder(OpenSearchClient client, ClusterDeleteWeightedRoutingAction action) {
    super(client, action, new ClusterDeleteWeightedRoutingRequest());
}
```

**收一个客户端与一个动作**——**然后把一个新建的请求交给基类**。 **于是**「构造器里已经有一个 request」、后面 setter 只是改它。

<figure class="wiki-viz" data-viz="opensearch-f55-weight-routing-builders" data-kind="flow-chart" data-title="两个请求构造器：删除要版本号，查询要 local"></figure>

<figure class="wiki-viz" data-viz="opensearch-f55-weight-routing-actions" data-kind="matrix-grid" data-title="两个 Action 类：名字、INSTANCE、私有构造"></figure>

### 那两个 Action 类

**`ClusterGetWeightedRoutingAction`**：`extends ActionType<ClusterGetWeightedRoutingResponse>`，有 `public static final … INSTANCE` 与 `NAME = "cluster:admin/routing/awareness/weights/get"`；私有构造、调 `super(NAME, ClusterGetWeightedRoutingResponse::new)`。

**`ClusterDeleteWeightedRoutingAction`**：同理、`NAME = "…/weights/delete"`、响应类型 `ClusterDeleteWeightedRoutingResponse`。

**「`Response::new`」是一个构造器引用**——**于是**「反序列化时如何建那个响应」是交给 `ActionType` 的。 **两个 `Action` 都是私有构造、只通过 `INSTANCE` 暴露。**


把这两层放在一起看，这一页是**两个很薄的构建器**。**


下面按「删除」「查询」「共同点」三小块来看这两棵平行树上的构造器。


这两个文件加起来也不到七十行，读起来很容易，下面顺着它们的结构继续往下看，不用铺垫背景。


细看删除构造器，它只在构造时接住客户端与动作，剩下的全部工作都是把入参转交给请求。


看完这两方法，若还有疑问，可以接着看查询那个构造器，它们几乎是对称的。

把这两层放在一起看，这一页是**一组加权路由的客户端构建器**。**
## 数据结构长什么样

### 两个构造器都是泛型基类的特化

**三个类型参数**：**请求类型、响应类型、构造器自己**。 **于是**链式返回 `this` 是那个第三个类型。

### 构造器没有自己的字段

**它们只靠基类的 `request` 字段。** **于是**「设一个值」= 改请求的字段。

### 那两 `@PublicApi(since = "2.4.0")` 标注

**两个类上都标了**——**于是**这是 2.4.0 起对外承诺的 API。 **而那个 Action 类里没有这个标注**——**本页只按「构造器有、Action 没有」说**。

### `setVersion` 收 `long`

**而 `setRequestLocal` 收 `boolean`**——**于是**两类条件各用不同类型。


### 那个泛型里的「第三个参数」

**`…RequestBuilder` 自己**——**于是**父子的链式方法返回的类型仍然是它。**

### 构造器参数多一个都不多

**收一个 `OpenSearchClient` 和一个具体 Action**——**于是**调用时把那个 `INSTANCE` 传进来。**

### `@opensearch.api` 那个 Javadoc 标签

**两个类上都写了**——**于是**它们被文档工具归到 API 类。**

### 那个 `request` 字段的类型

**是各自的 Request**——**于是** `setVersion` 调的 `request.setVersion` 是那个请求类的方法。**

### 那个 `OpenSearchClient`

**是构造器的第一个参数**——**于是**「用哪个客户端」由调用方给。**

### 那个 `ClusterDeleteWeightedRoutingRequest`


这类构造器的形状很简单：一个父类、一个字段（来自父类）、几个 return this 的方法。


那一组泛型参数里，请求类型与响应类型都在各自包名里，构造器自己排第三。


父类的那个 request 字段是 protected 之类的外部看不到的，构造器子类可访问即可。


这两个构造器不存任何业务状态，只借父类那个请求对象来改字段。


那个 `ClusterGetWeightedRoutingAction` 的响应类型是它自己包里的一个类，而不是通用响应。


总结一下这一节：两个字段（版本号与本地开关）各自出现在不同的构造器里，而感知属性两边都有。


其余的就只有那个带版本的继承关系与那个标明公开契约的注解了。


读完这一节，再看下面一次构造与设置里各个值怎么变。


之所以要靠基类的 request 字段，是因为构造器本身不保存任何可变的成员，全部状态都在那个请求里。


还有那个注解里的版本号，同样写在两个类上，它们应当是一起引入的一组接口。


它不藏额外的工具方法，只有构造器与那两个设值方法，写完这段再看行为。

**是空构造出来的**——**于是**它带着默认字段。**
## 怎么实现的

### 为什么每个 setter 都 `return this`

**链式**——**于是**能 `builder.setVersion(v).setAwarenessAttribute(a)` 一口气写完。 **于是**每个 setter 的返回类型必须是「自己那一类」的。

### 为什么构造器要 `new` 一个请求

**`request` 是基类里的可修改字段**——**于是**不能为 `null`。 **构造时给一个**——**保证 setter 一进来就有东西可改。**

### 为什么删除与查询的 setter 不同

**两个请求类本身方法不同**——**构造器只是转发。** **于是**一个有 `setVersion`、一个有 `local`。

### 本页不展开的

**基类如何处理 `setVersion` / `local`**、**`ClusterManagerNodeReadOperationRequestBuilder` 与另一个基类的共同祖先是谁**、**谁调用这两个构造器**——**本页都没读。**


**两个构造器各三十几行**——**是「转发」型的代码。**


这段代码没有分支、没有循环，只把每个参数原样搬进请求对象里。


如果基类的 `execute()` 被调用，就是拿这个已经填好的请求去发。


这样看来，这两个类的实现几乎就是基类与请求类的粘合层。

**每个 setter 只两行**——**于是整个文件很浅。**
## 一次操作里数据怎么变

**删除**：`new ClusterDeleteWeightedRoutingRequestBuilder(client, action)` → 基类里放着 `new ClusterDeleteWeightedRoutingRequest()` → `.setVersion(5)` → 请求的版本设成 5 → 返回 `this` → `.setAwarenessAttribute("zone")` → 返回 `this` → 交给执行器。

**查询**：`new ClusterGetWeightedRoutingRequestBuilder(client, action)` → `setRequestLocal(true)` → 调 `request.local(true)` → 返回 `this` → `setAwarenessAttribute("zone")` → 返回 `this`。

**`ClusterGetWeightedRoutingAction.INSTANCE`**：那个表达式里 `new` 一次、`super(NAME, Response::new)`。


**再看「一个新构造出的请求」**：**它里面的默认值**本页不展开——**只看构造器给了一个新对象。**

**一个细节是「最后交给执行器」**：**`execute()` 是基类的方法**——**于是**构造器本身不用写。**

**再看「`ClusterGetWeightedRoutingAction.INSTANCE` 被传给构造器」**：**那个实例是唯一的**——**于是** `action` 不是新对象。**


下面把「删除」与「查询」各走一遍：从构造到设置，再到交给执行器。


删除与查询走的步骤一样：new 一个构造器、链式设置、再把它交给客户端。


如果调用方从不设版本号，删除请求里的版本就保持它自己的初值。


查询那一侧同理：先设是否本地、再设感知属性，两个都在同一个请求对象里。


那些 setter 之间没有依赖，设了一个不影响另一个的取值。


两个动作各有一个 `Action` 类与之配对，名称里带 get 与 delete，正是操作的方向。


对于「删除」那一路来说，版本号是一个「乐观并发」用的对照值；本页不展开服务端如何核对它。


对于「查询」那一路来说，那个 local 开关只是把请求交给本地的集群状态话，具体效果本页不展开。


把两路放在一起看，新构造的请求都是空的、等待调用方来填，填完交给基类发。


如果要随时改这些值，可以在同一个构造器上反复 set，最后一次设的值才生效。


这就是一次完整的设置流程：每个值都被写在同一个请求对象上，最后发出去的就是它。


以上都只是按代码字面推的，这两个构造器本身并没有编译验证过。


例如先设版本、再设感知属性的顺序无关紧要，两者存的是不同的字段。


这类转发代码不改变入参与返回值以外的东西，调用后请求里只多了那几个字段。

**一个细节是 `NAME` 的字符串**：**里面有 `awareness` 那段**——**于是**它挂在「感知」这一组下。**
## 关键取舍

- **每个构造器继承操作基类。** 获得客户端与动作的接线；代价是「两个平行基类」。
- **构造时就带一个请求。** setter 可直接改；代价是「不能换一个请求」。
- **每个 setter 返回 `this`。** 链式；代价是「每个返回类型要写全」。
- **构造器是 `@PublicApi` since 2.4.0。** 承诺兼容；代价是「以后不能随便改签名」。
- **删除带 `setVersion(long)`。** 并发控制；代价是「删要对齐版本」。
- **查询带 `setRequestLocal(boolean)`。** 可在本地取；代价是「名字和请求上的 `local` 不一样」。
- **两边共有 `setAwarenessAttribute`。** 条件一致；代价是「每个构造器各写一份」。
- **Action 用私有构造 + `INSTANCE`。** 单例；代价是「只能用那个实例」。
- **Action 用 `Response::new`。** 建响应不必另写工厂；代价是「依赖构造器存在」。


九条取舍的共同背景是**两个只转发 setter 的 Java 构建器**。**


读完这些取舍，可以理解为什么它们看起来如此相似却又不得不分成两个文件。


写到这里应当能看出来：它们的设计目标只是给 Java 客户端提供一个连贯、可读、不容易写错的设置入口。

九条取舍共同说明一件事：**这两个类几乎没有自己的逻辑**。**
## 边界与常见误解

- **`setRequestLocal` 调的是 `request.local(...)`。** 名字不同。
- **两个构造器的 setter 不完全相同。** 一个版本、一个 local。
- **两个基类是平行类。** 一个「操作」、一个「读操作」。
- **Action 类私有构造。** 用 `INSTANCE`。
- **`setAwarenessAttribute` 两边都有。** 参数是 `String`。

- **返回 `this` 是为了链式。** 每个 setter 都返回。**
- **构造器没写 `execute`。** 那是基类的。**
- **两个动作名都以 weights 结尾。** 一个是 get、一个是 delete。**

- **构造器里没有版本号的默认值。** 要不要设由调用方定。


- **两个构造器各自独立。** 没有互相继承。


- **一个 setter 只设一个字段。** 没有复合设置的方法。


- **链式的顺序不是固定的。** 先设哪个都行。


- **两个 setter 互不影响。** 各自改自己的字段。


- **两个动作各配对自己的响应类型。** 不共用。


- **本地取与不本地取由调用方选。** 构造器只转发。


- **新请求的初始状态本页不展开。** 只看构造器给了一个新对象。


- **同一个 setter 调两次，后一次覆盖前一次。** 请求里只留最后的值。


- **同一个请求对象贯穿整个链。** 不是每步新建。


- **本页的推论未经编译验证。** 只是静态看代码。


- **两个类都只是粘合层。** 真正的逻辑在基类与请求类里。

- **`action` 可以是那个 `INSTANCE`。** 唯一实例。**
## 源码落点

- [删除构造器的继承与构造](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/delete/ClusterDeleteWeightedRoutingRequestBuilder.java#L15-L24)：`extends ClusterManagerNodeOperationRequestBuilder<…>`、`super(client, action, new ClusterDeleteWeightedRoutingRequest())`。
- [删除的 `setVersion` 与 `setAwarenessAttribute`](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/delete/ClusterDeleteWeightedRoutingRequestBuilder.java#L26-L34)：`request.setVersion(version); return this;`、`request.setAwarenessAttribute(attribute); return this;`。
- [查询构造器的继承与构造](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/get/ClusterGetWeightedRoutingRequestBuilder.java#L15-L24)：`extends ClusterManagerNodeReadOperationRequestBuilder<…>`、`new ClusterGetWeightedRoutingRequest()`。
- [查询的 `setRequestLocal` 调 `request.local`](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/get/ClusterGetWeightedRoutingRequestBuilder.java#L26-L29)：`request.local(local); return this;`。
- [查询的 `setAwarenessAttribute`](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/get/ClusterGetWeightedRoutingRequestBuilder.java#L31-L34)：`request.setAwarenessAttribute(attribute); return this;`。
- [`ClusterGetWeightedRoutingAction` 的 NAME、INSTANCE 与私有构造](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/get/ClusterGetWeightedRoutingAction.java#L17-L22)：`NAME = "cluster:admin/routing/awareness/weights/get"`、`super(NAME, ClusterGetWeightedRoutingResponse::new)`。
- [`ClusterDeleteWeightedRoutingAction` 的 NAME](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/delete/ClusterDeleteWeightedRoutingAction.java#L17-L22)：`NAME = "cluster:admin/routing/awareness/weights/delete"`。

## 参考

- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)：`server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/…`，本页所有符号的出处。
- [OpenSearch 加权路由文档](https://docs.opensearch.org/latest/im-plugin/shard-routing/weighted-routing/)：本页只用它确认「加权路由按感知属性分配权重」这条背景。

## 与主核 / AI 的关系

这一页是两个 Java 请求构造器：都是泛型的操作基类特化、构造时带一个新请求、每个 setter 转发给 `request` 并返回 `this`。需要记住的三条边界是——删除那条有 `setVersion(long)`、查询那条有 `setRequestLocal(boolean)` 而它调的是 `request.local`、两边共有的只有 `setAwarenessAttribute(String)`。把构造器的方法名当成请求上的方法名，会在转发时写错。
