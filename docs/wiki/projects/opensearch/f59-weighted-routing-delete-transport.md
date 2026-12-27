---
project: opensearch
feature: weighted-routing-delete-transport
title: "OpenSearch 的 TransportDeleteWeightedRoutingAction：继承 TransportClusterManagerNodeAction，构造器注入 WeightedRoutingService，executor 返回 SAME，checkBlock 查 METADATA_WRITE，clusterManagerOperation 只有一行 deleteWeightedRoutingMetadata"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/delete/TransportDeleteWeightedRoutingAction.java
    symbols: [SPDX, Apache, ActionFilters, TransportClusterManagerNodeAction, ClusterState, ClusterBlockException, ClusterBlockLevel, IndexNameExpressionResolver, WeightedRoutingService, ClusterService, Inject, ActionListener, StreamInput, ThreadPool, TransportService, IOException, TransportDeleteWeightedRoutingAction, ClusterDeleteWeightedRoutingRequest, ClusterDeleteWeightedRoutingResponse, Logger, LogManager, getLogger, weightedRoutingService, super, NAME, executor, Names, SAME, read, checkBlock, request, state, globalBlockedException, METADATA_WRITE, clusterManagerOperation, listener, deleteWeightedRoutingMetadata]
---

# OpenSearch 的 TransportDeleteWeightedRoutingAction：删除加权路由权重的传输动作

## 先讲个场景

OpenSearch 的「加权轮询分片路由」有一套权重配置。 **要删除权重，就得有一个集群管理器（cluster manager）动作**——**于是**「有 `TransportDeleteWeightedRoutingAction`（75 行）」。 **它在 `action/admin/cluster/shards/routing/weighted/delete/` 包下，是这条删除链路的传输层**。 **这一页看它做了什么：继承谁、构造器注入什么、`executor` 返回哪个线程池、块检查查哪一级、真正干活的那一行是什么**。


OpenSearch 的「加权轮询分片路由」有一套权重配置。

**要删除权重，就得有一个集群管理器（cluster manager）动作**——**于是**「有 `TransportDeleteWeightedRoutingAction`（75 行）」。

**它在 `action/admin/cluster/shards/routing/weighted/delete/` 包下，是这条删除链路的传输层**。

**这一页看它做了什么：继承谁、构造器注入什么、`executor` 返回哪个线程池、块检查查哪一级、真正干活的那一行是什么**。

**下面先说表。**

**它在 `routing/weighted/delete/` 包下**——**于是**「与 `ClusterDeleteWeightedRoutingAction` 同级」。

**下面进入正文。**

**再看「版权头是 Apache-2.0」**——**于是**「OpenSearch Contributors」。



**再看「这个类的 `@opensearch.internal` 标签」**——**于是**「内部实现类」。

**再看「`weighted/delete` 里还有 `ClusterDeleteWeightedRoutingRequestBuilder`」**——**于是**「那是客户端用的 builder」。

**再看「这个类没有 `@PublicApi` 注解」**——**于是**「只标 `@opensearch.internal`」。

**再看「这个类是否有测试文件」**——**于是**「本页没读 IT 测试」

**再看「这个文件里有没有别的类」**——**于是**「没有，只定义这个类」。

**再看「包名里 `shards.routing.weighted.delete`」**——**于是**「层级分明」。

**再看「这个类的 `package` 声明」**——**于是**「`org.opensearch.action.admin.cluster.shards.routing.weighted.delete`」。

**再看「这个文件有没有 `import java.io.IOException`」**——**于是**「有」。

**于是**「`read` 声明抛它」。

**再看「`TransportDeleteWeightedRoutingAction` 的名字里带 `Transport`」**——**于是**「传输层」。
## 一句话职责

- **类**：`public class TransportDeleteWeightedRoutingAction extends TransportClusterManagerNodeAction<ClusterDeleteWeightedRoutingRequest, ClusterDeleteWeightedRoutingResponse>`
- **字段**：`private static final Logger logger`（`LogManager.getLogger(TransportDeleteWeightedRoutingAction.class)`）+ `private final WeightedRoutingService weightedRoutingService`
- **构造器**：`@Inject`，收 `TransportService`、`ClusterService`、`WeightedRoutingService`、`ThreadPool`、`ActionFilters`、`IndexNameExpressionResolver`；`super(ClusterDeleteWeightedRoutingAction.NAME, transportService, clusterService, threadPool, actionFilters, ClusterDeleteWeightedRoutingRequest::new, indexNameExpressionResolver)`；**`this.weightedRoutingService = weightedRoutingService`**
- **`executor()`**：`return ThreadPool.Names.SAME;`
- **`read(StreamInput in)`**：`return new ClusterDeleteWeightedRoutingResponse(in);`
- **`checkBlock(request, state)`**：`return state.blocks().globalBlockedException(ClusterBlockLevel.METADATA_WRITE);`
- **`clusterManagerOperation(request, state, listener)`**：**`weightedRoutingService.deleteWeightedRoutingMetadata(request, listener);`** —— 方法体只有这一行

## 机制是什么

### 类的形状

```
public class TransportDeleteWeightedRoutingAction extends TransportClusterManagerNodeAction<
    ClusterDeleteWeightedRoutingRequest,
    ClusterDeleteWeightedRoutingResponse> {
    private static final Logger logger = LogManager.getLogger(TransportDeleteWeightedRoutingAction.class);
    private final WeightedRoutingService weightedRoutingService;
```

**泛型两个参数**——**于是**「请求是 `ClusterDeleteWeightedRoutingRequest`、响应是 `ClusterDeleteWeightedRoutingResponse`」。 **`private final WeightedRoutingService`**——**于是**「依赖在构造时定死」。 **`Logger` 静态**——**于是**「按类名取 logger」。

### 构造器

```
@Inject
public TransportDeleteWeightedRoutingAction(TransportService transportService, ClusterService clusterService,
    WeightedRoutingService weightedRoutingService, ThreadPool threadPool, ActionFilters actionFilters,
    IndexNameExpressionResolver indexNameExpressionResolver) {
    super(ClusterDeleteWeightedRoutingAction.NAME, transportService, clusterService, threadPool,
        actionFilters, ClusterDeleteWeightedRoutingRequest::new, indexNameExpressionResolver);
    this.weightedRoutingService = weightedRoutingService;
}
```

**六个依赖都 `@Inject` 进来**——**于是**「由容器装配」。 **`super` 第一个实参是 `ClusterDeleteWeightedRoutingAction.NAME`**——**于是**「挂在那个动作名下」。 **`ClusterDeleteWeightedRoutingRequest::new` 是方法引用**——**于是**「把流的构造器交给父类」。 **`this.weightedRoutingService = weightedRoutingService`**。

### 三个 `@Override`

**`executor()` 返回 `ThreadPool.Names.SAME`**——**于是**「不换线程池」。 **`read(in)` 返回 `new ClusterDeleteWeightedRoutingResponse(in)`**——**于是**「从流读响应」。 **`checkBlock` 调 `state.blocks().globalBlockedException(ClusterBlockLevel.METADATA_WRITE)`**——**于是**「查元数据写级别的全局块」。 **`clusterManagerOperation` 只有 `weightedRoutingService.deleteWeightedRoutingMetadata(request, listener);`**——**于是**「真正的活交给 service」。

<figure class="wiki-viz" data-viz="opensearch-f59-weighted-routing-delete-transport" data-kind="flow-chart" data-title="OpenSearch 的 TransportDeleteWeightedRoutingAction：删除加权路由权重的传输动作"></figure>

## 数据结构长什么样

**再看「类字段表三列的表头」**：**名字、形态、说明。**

**于是**「每行都按三列填」。


**再看「相关类型表五行里，`NAME` 那行写得最省」**：**只标了『动作名』与『静态常量』两个词。**


**再看「`@Override` 表里四个方法都是 `protected`」**：**而 `executor()` 还返回 `String`。**

**于是**「表里只写方法名与返回」。


### 类与字段

| 名字 | 形态 | 说明 |
|---|---|---|
| `TransportDeleteWeightedRoutingAction` | 类 | 继承 `TransportClusterManagerNodeAction` |
| `logger` | `private static final Logger` | `LogManager.getLogger(...)` |
| `weightedRoutingService` | `private final` | 构造器注入 |

**于是**「一个 logger、一个 service」。 **于是**「没有别的字段」。

### 四个 `@Override`

| 方法 | 返回 |
|---|---|
| `executor()` | `ThreadPool.Names.SAME` |
| `read(StreamInput in)` | `new ClusterDeleteWeightedRoutingResponse(in)` |
| `checkBlock(request, state)` | `state.blocks().globalBlockedException(ClusterBlockLevel.METADATA_WRITE)` |
| `clusterManagerOperation(request, state, listener)` | `void`（调用 service） |

**于是**「四个覆盖」。 **于是**「两个是父类的抽象要求」。 **于是**「一个查块、一个干活」。

### 相关类型

| 类型 | 角色 |
|---|---|
| `ClusterDeleteWeightedRoutingRequest` | 请求 |
| `ClusterDeleteWeightedRoutingResponse` | 响应 |
| `ClusterDeleteWeightedRoutingAction.NAME` | 动作名 |
| `ClusterBlockLevel.METADATA_WRITE` | 块级别 |
| `WeightedRoutingService` | 实际执行删除 |

**于是**「请求与响应在 `delete` 包里」。 **于是**「`NAME` 由 `ClusterDeleteWeightedRoutingAction` 定义」。


**读完这一节**：**一张类字段表、一张 `@Override` 表、一张相关类型表**——**于是**形状清楚。

**「一个 logger、一个 service」**——**于是**「两个字段」。

**「四个覆盖」**——**于是**「两个是父类抽象要求」。

**再看「类字段表里 `logger` 那一行」**——**于是**「`private static final Logger`、`LogManager.getLogger(...)`」。

**于是**「类名取 logger」。

**再看「类字段表里 `weightedRoutingService` 那一行」**——**于是**「`private final`、构造器注入」。

**于是**「不能换」。

**再看「`@Override` 表里 `executor()`」**——**于是**「返回 `ThreadPool.Names.SAME`」。

**于是**「`executor` 是 `protected String`」。

**再看「`read` 那一行」**——**于是**「返回 `new ClusterDeleteWeightedRoutingResponse(in)`」。

**于是**「`throws IOException`」。

**再看「相关类型表里请求那行」**——**于是**「`ClusterDeleteWeightedRoutingRequest` 是请求」。

**于是**「与响应成对」。

**再看「响应那行」**——**于是**「`ClusterDeleteWeightedRoutingResponse` 是响应」。

**于是**「与请求成对」。

**再看「`@Override` 表里两个 `protected` 方法」**——**于是**「`checkBlock` 与 `clusterManagerOperation` 都列在表里」。

**于是**「`checkBlock` 不带 `throws`、`clusterManagerOperation` 带 `Exception`」。

**再看「表里 `executor` 那行」**——**于是**「返回 `String` 类型」。

**再看「相关类型表里 `WeightedRoutingService`」**——**于是**「实际执行删除」。

**于是**「`deleteWeightedRoutingMetadata` 是它的方法」。

**再看「`ClusterBlockLevel.METADATA_WRITE`」**——**于是**「块级别是元数据写」。

**再看「类字段表三行」**——**于是**「类名、`logger`、`weightedRoutingService`」。

**于是**「三行、三列」。

**再看「`@Override` 表四行」**——**于是**「每个方法一行」。

**于是**「四行」。

**再看「`@Override` 表里 `checkBlock` 的说明」**——**于是**「它写的是 `state.blocks().globalBlockedException(...)`」。

**于是**「返回类型是 `ClusterBlockException`」。

**再看「`@Override` 表里 `clusterManagerOperation` 的说明」**——**于是**「写 `void` 加调 service」。

**于是**「不是返回值而是副作用」。

**再看「类字段表里 `logger` 的说明」**——**于是**「`LogManager.getLogger(...)`」。

**于是**「不是 `LoggerFactory`」。

**于是**「用 Log4j 的 API」。

**再看「`@Override` 表的顺序」**——**于是**「`executor`、`read`、`checkBlock`、`clusterManagerOperation`」。

**于是**「与源码顺序一致」。

**再看「相关类型表里 `NAME` 那行」**——**于是**「动作名、静态常量」。

**于是**「表里写它的角色是动作名」。

**再看「类字段表的行数」**——**于是**「三行」。

**于是**「第一行类名、第二行 logger、第三行 service」。

**再看「相关类型表的行数」**——**于是**「五行」。

**于是**「请求、响应、NAME、块级别、service」。

**再看「`@Override` 表里 `read` 的参数」**——**于是**「一个 `StreamInput in`」。

**于是**「还有 `throws IOException`」。

**于是**「表里写的是返回与一句话」。
## 怎么实现的

### 为什么 `executor()` 返回 `SAME`

**`ThreadPool.Names.SAME`**——**于是**「在调用线程执行」。 **于是**「不另开线程池」。 **于是**「这是集群管理器节点动作常见的做法」。

### 为什么 `checkBlock` 查 `METADATA_WRITE`

**删除权重会改集群元数据**——**于是**「查 `ClusterBlockLevel.METADATA_WRITE`」。 **于是**「`state.blocks().globalBlockedException(...)`」。 **于是**「返回 `ClusterBlockException` 或 `null`」。 **于是**「父类会在执行前调用它」。

### 为什么 `clusterManagerOperation` 只有一行

**真正的删除在 `WeightedRoutingService.deleteWeightedRoutingMetadata(request, listener)`**——**于是**「传输动作只做转发」。 **于是**「`throws Exception` 由父类接住」。 **于是**「结果通过 `listener` 回调」。

### 为什么构造器要传 `ClusterDeleteWeightedRoutingRequest::new`

**父类需要「从 `StreamInput` 构造请求」的方法**——**于是**「传 `ClusterDeleteWeightedRoutingRequest::new` 这个引用」。 **于是**「不用写匿名类」。

### 为什么响应要自己重写 `read`

**`read(StreamInput in)` 由父类调用**——**于是**「这里 `new ClusterDeleteWeightedRoutingResponse(in)`」。 **于是**「每个动作的响应构造方式不同」。

### 本页不展开的

**`TransportClusterManagerNodeAction` 的内部**、**`WeightedRoutingService.deleteWeightedRoutingMetadata` 的实现**、**`ClusterDeleteWeightedRoutingRequest` 的完整字段**、**`ClusterDeleteWeightedRoutingAction` 的 `NAME` 字符串**——**本页没读**。


**再看「类的 javadoc」**——**于是**「Transport action for deleting weights for weighted round-robin search routing policy」。

**于是**「`@opensearch.internal`」。

**于是**「不是 `@PublicApi`」。

**再看「动作名的值」**——**于是**「`cluster:admin/routing/awareness/weights/delete`」。

**于是**「传给 `super` 第一个参数」。

**再看「`clusterManagerOperation` 的签名」**——**于是**「收三个参数：`request`、`state`、`listener`」。

**于是**「`throws Exception`」。

**再看「本类没有 `writeTo` 之类的重写」**——**于是**「请求与响应各自的序列化在它们自己类里」。

**于是**「本页没读它们」。

**再看「`logger` 是 `LogManager.getLogger(TransportDeleteWeightedRoutingAction.class)`」**——**于是**「按类取 logger」。

**于是**「本类里没看到 `logger` 被用」。

**再看「类的两个泛型参数」**——**于是**「第一个是请求类型、第二个是响应类型」。

**于是**「父类的 `clusterManagerOperation` 签名就用它们」。

**再看「`clusterManagerOperation` 的 `state` 形参」**——**于是**「本方法体没有用它」。

**于是**「只是父类签名要求」。

**再看「`class TransportDeleteWeightedRoutingAction` 的 `public` 修饰」**——**于是**「类本身是 `public`」。

**于是**「可被别的包装配」。

**再看「`@Inject` 注解在构造器上」**——**于是**「不在字段上」。

**于是**「不是字段注入」。

**再看「`read` 的返回类型」**——**于是**「`ClusterDeleteWeightedRoutingResponse`」。

**于是**「不是动作类 `ClusterDeleteWeightedRoutingAction`」。

**再看「类注释里那句 `weighted round-robin search routing policy`」**——**于是**「说明它删的是加权轮询搜索路由策略的权重」。

**于是**「不是分片分配的实际路由表」。

**再看「`clusterManagerOperation` 不检查 `request` 是否为空」**——**于是**「本类体里没看到判空」。

**于是**「交给 service」。

**再看「`new ClusterDeleteWeightedRoutingResponse(in)` 里的 `in`」**——**于是**「就是 `read` 的形参」。

**于是**「`StreamInput` 直接传给响应构造器」。
## 一次操作里数据怎么变

**再看「`checkBlock` 返回的是异常对象」**：**调用方判断它是不是 `null`。**

**于是**「非空即被挡下」。

**于是**「本类只负责造它、不负责判它」。


**装配**：容器 `@Inject` 六个依赖 → 构造器调 `super(...)` → `weightedRoutingService` 存字段。

**父类问 `executor()`**：返回 `ThreadPool.Names.SAME`。

**父类调 `checkBlock(request, state)`**：`state.blocks().globalBlockedException(ClusterBlockLevel.METADATA_WRITE)` → 返回异常或 `null`。

**父类在集群管理节点上执行**：调 `clusterManagerOperation(request, state, listener)` → 一行 `weightedRoutingService.deleteWeightedRoutingMetadata(request, listener);`。

**响应经流**：`read(in)` → `new ClusterDeleteWeightedRoutingResponse(in)`。

**动作名**：`ClusterDeleteWeightedRoutingAction.NAME` 传给 `super` 的第一个参数。


**下面按六步各走一遍。**

**先装配** → `@Inject` 六依赖、调 `super`。

**父类问 `executor()`** → `SAME`。

**再 `checkBlock`** → 查 `METADATA_WRITE` 全局块。

**再 `clusterManagerOperation`** → 一行转发给 service。

**响应经 `read(in)`** → `new ClusterDeleteWeightedRoutingResponse(in)`。

**动作名** → `ClusterDeleteWeightedRoutingAction.NAME`。

**再看「装配那步的六个依赖」**——**于是**「`TransportService`、`ClusterService`、`WeightedRoutingService`、`ThreadPool`、`ActionFilters`、`IndexNameExpressionResolver`」。

**于是**「都 `@Inject`」。

**于是**「`super` 传其中五个加动作名与请求构造引用」。

**再看「`checkBlock` 那步」**——**于是**「`state.blocks().globalBlockedException(ClusterBlockLevel.METADATA_WRITE)`」。

**于是**「返回 `ClusterBlockException` 或 `null`」。

**于是**「父类在集群管理器作用域调它」。

**再看「`clusterManagerOperation` 那步」**——**于是**「只会看到一个调用」。

**于是**「`deleteWeightedRoutingMetadata(request, listener)`」。

**于是**「不返回响应」。

**再看「动作名那步」**——**于是**「`ClusterDeleteWeightedRoutingAction.NAME` 是与 `ClusterDeleteWeightedRoutingAction` 同包的静态常量」。

**于是**「值为带斜杠的动作全名」。

**再看「父类问 `executor()` 之后」**——**于是**「拿回 `SAME`」。

**于是**「在调用线程里继续」。

**于是**「没有线程池切换」。

**再看「响应经流那步」**——**于是**「`read(in)` 只在父类读响应时调」。

**于是**「`new ClusterDeleteWeightedRoutingResponse(in)`」。

**于是**「构造器是 `ClusterDeleteWeightedRoutingResponse(StreamInput)`」。

**再看「`clusterManagerOperation` 的 `listener` 形参」**——**于是**「它直接透传给 service」。

**于是**「本类不包装 listener」。

**于是**「响应序列化也在别处」。

**再看「父类怎么拿到请求」**——**于是**「靠的是 `ClusterDeleteWeightedRoutingRequest::new` 方法引用」。

**于是**「父类构造时收了这个引用」。

**于是**「每次读流都新 `new` 一个请求」。

**再看「`checkBlock` 的返回值怎么被用」**——**于是**「本类不调用它的结果」。

**于是**「由父类决定是否继续」。

**于是**「本页不展开父类怎么判」。

**再看「`clusterManagerOperation` 传的 `request`」**——**于是**「就是父类读出来的 `ClusterDeleteWeightedRoutingRequest`」。

**于是**「不是本类自己 `new`」。

**再看「`executor()` 什么时候被调」**——**于是**「父类要挑线程池时」。

**于是**「本类无法控制何时调」。

**于是**「只说返回 `SAME`」。

**再看「那行调用的两个实参」**——**于是**「一个 `request`、一个 `listener`」。

**于是**「没有 `state`」。

**于是**「`state` 只在 `checkBlock` 里用」。

**再看「`checkBlock` 那步用到的 `state`」**——**于是**「`state.blocks()` 是集群块状态」。

**于是**「`globalBlockedException(…)` 返回 `ClusterBlockException` 或 `null`」。

**于是**「父类用它把请求挡下来」。
## 关键取舍

- **继承 `TransportClusterManagerNodeAction`。** 走集群管理器节点路线；代价是「父类做了很多」。
- **`executor()` 返回 `SAME`。** 调用线程执行；代价是「不换池」。
- **`checkBlock` 查 `METADATA_WRITE`。** 会改元数据；代价是「按写级别查」。
- **`clusterManagerOperation` 只转发一行。** 传输层薄；代价是「逻辑全在 service」。
- **用 `ClusterDeleteWeightedRoutingRequest::new` 方法引用。** 简洁；代价是「依赖它的双参构造」。
- **`read` 里 `new ClusterDeleteWeightedRoutingResponse(in)`。** 每动作各自读；代价是「重复样板」。
- **`logger` 是类里唯一静态字段。** 按类名取；代价是「本类里没看到它被用」。
- **`weightedRoutingService` 是 `private final`。** 构造器注入；代价是「不能换」。


**类标 `@opensearch.internal`**——**于是**「内部 API、不承诺稳定」。

**动作名走 public static 常量**——**于是**「别处也能引用」。

**`clusterManagerOperation` 抛 `Exception`**——**于是**「异常交给父类转成 listener 失败」。

**传输动作只管调度、不碰序列化细节**——**于是**「请求与响应用自己的构造器读流」。

**`logger` 保留为字段但本类里未用**——**于是**「可能是为了以后或遗留」。

**本页只说不推断**。

**用泛型把请求与响应类型固定**——**于是**「编译期对上」。

**`state` 形参不用但仍要声明**——**于是**「跟着父类签名走」。

**类声明 `public`**——**于是**「容器能装配」。

**构造器注入而不是字段注入**——**于是**「字段可以 `final`」。

**`read` 返回具体响应类型**——**于是**「可与父类泛型对上」。

**这四个方法覆盖父类四个钩子**——**于是**「其余继承」。

**不在传输层做额外校验**——**于是**「全凭 service」。

**`read` 不做额外转换**——**于是**「构造器读什么就是什么」。
## 边界与常见误解

- **这个动作不自己实现删除逻辑。** 只调 `weightedRoutingService.deleteWeightedRoutingMetadata`。
- **`checkBlock` 查的是 `METADATA_WRITE` 级别的全局块。** 不是别的级别。
- **`executor()` 返回 `ThreadPool.Names.SAME`。** 不是某个有名线程池。
- **动作名在 `ClusterDeleteWeightedRoutingAction.NAME` 里。** 不在本类里定义。
- **`logger` 在本类里只是被声明、本页没看到它被使用。** 不推断是否被父类或别的代码用。
- **响应类是 `ClusterDeleteWeightedRoutingResponse`、请求是 `ClusterDeleteWeightedRoutingRequest`。** 别与 get/put 两套搞混。

- **三张表：类字段表、`@Override` 表、相关类型表。** 形状清楚。
- **它不自己实现删除逻辑。** 只调 `deleteWeightedRoutingMetadata`。
- **动作名在 `ClusterDeleteWeightedRoutingAction.NAME`。** 不在本类定义。
- **`logger` 是 `private static final` 字段。** 类名取 logger。
- **构造器六个依赖都 `@Inject`。** `super` 传其中五个加动作名与请求构造引用。
- **`executor()` 返回 `ThreadPool.Names.SAME`。** 不切池。
- **`checkBlock` 返回 `ClusterBlockException` 或 `null`。** 由父类调用。
- **相关类型表里请求与响应成对。** 一个 request 一个 response。
- **`clusterManagerOperation` 不返回响应。** 结果经 `listener`。
- **`clusterManagerOperation` 带 `throws Exception`、`checkBlock` 不带。** 写法不同。
- **动作名是带斜杠的全名。** 由 `NAME` 常量给。
- **`WeightedRoutingService` 是实际执行删除的地方。** `deleteWeightedRoutingMetadata` 是它的方法。
- **`ClusterBlockLevel.METADATA_WRITE` 是元数据写级别。** 不是别的级别。
- **类字段表三行、`@Override` 表四行。** 每行一列一列写。
- **`read(in)` 只在父类读响应的时候被调。** 调的是响应流的构造器。
- **`listener` 直接透传给 service。** 本类不包装 listener。
- **`checkBlock` 返回类型是 `ClusterBlockException`。** 可为 `null`。
- **父类构造时收 `ClusterDeleteWeightedRoutingRequest::new`。** 读流时 `new` 请求。
- **`clusterManagerOperation` 是 `void` 副作用而不是返回值。** 通过 listener。
- **本类不调用 `checkBlock` 的结果。** 父类决定是否继续。
- **`logger` 用 `LogManager.getLogger` 取来。** 不是 `LoggerFactory`。
- **`clusterManagerOperation` 的 `request` 由父类读流得来。** 本类不 `new`。
- **删的是加权轮询搜索路由策略的权重。** 不是分片分配的实际路由表。
- **本类无法控制父类何时调 `executor()`。** 只说返回 `SAME`。
- **动作名 `NAME` 是静态常量。** 表里标为动作名。
- **类字段表三行、相关类型表五行。** 都没省略。
- **`state` 只在 `checkBlock` 里用到。** 转发时只传 `request` 与 `listener`。
- **`state.blocks()` 是集群块状态对象。** `globalBlockedException` 返回异常或 `null`。
- **`read` 形参只有一个 `StreamInput in` 这一个。** 且 `throws IOException`。
## 源码落点

- [类声明与字段](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/delete/TransportDeleteWeightedRoutingAction.java#L37-L45)：`extends TransportClusterManagerNodeAction<...>`、`logger`、`weightedRoutingService`。
- [构造器](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/delete/TransportDeleteWeightedRoutingAction.java#L48-L61)：`@Inject`、`super(ClusterDeleteWeightedRoutingAction.NAME, …)`、`ClusterDeleteWeightedRoutingRequest::new`。
- [`executor` 与 `read`](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/delete/TransportDeleteWeightedRoutingAction.java#L64-L72)：`ThreadPool.Names.SAME`、`new ClusterDeleteWeightedRoutingResponse(in)`。
- [`checkBlock` 与 `clusterManagerOperation`](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/delete/TransportDeleteWeightedRoutingAction.java#L75-L84)：`globalBlockedException(ClusterBlockLevel.METADATA_WRITE)`、`deleteWeightedRoutingMetadata(request, listener)`。

## 参考

- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)：`server/src/main/java/org/opensearch/action/admin/cluster/shards/routing/weighted/delete/`，本页所有符号的出处。
- [OpenSearch 官方文档](https://opensearch.org/docs/)：本页只用它说明 OpenSearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 OpenSearch 的 `TransportDeleteWeightedRoutingAction`：继承 `TransportClusterManagerNodeAction<ClusterDeleteWeightedRoutingRequest, ClusterDeleteWeightedRoutingResponse>`，构造器 `@Inject` 注入 `WeightedRoutingService`；`executor()` 返回 `ThreadPool.Names.SAME`，`read` 读响应，`checkBlock` 查 `METADATA_WRITE` 的全局块，`clusterManagerOperation` 只有一行 `weightedRoutingService.deleteWeightedRoutingMetadata(request, listener)`。需要记住三条边界——**它自己不实现删除、只转发**、**查的是 `METADATA_WRITE` 级别全局块**、**动作名在 `ClusterDeleteWeightedRoutingAction.NAME`**。