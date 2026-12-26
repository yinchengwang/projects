---
project: elasticsearch
feature: feature-service-and-version-features
title: "特性服务与它的两个版本特性：当前版本那个是公开常量、上一个版本那个是私有字段并标成「可假定」；以及特性服务对三个静态查询的转调与一条测试开关"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/features/FeatureService.java
    symbols: [FeatureService, TEST_FEATURES_ENABLED, NodeFeature, nodeFeatures, getNodeFeatures, featuresCanBeAssumedForNode, featuresCanBeAssumedForNodes, clusterHasFeature, ClusterFeatures, DiscoveryNodes, ClusterState, SuppressForbidden]
  - path: server/src/main/java/org/elasticsearch/features/InfrastructureFeatures.java
    symbols: [InfrastructureFeatures, CURRENT_VERSION, PREVIOUS_VERSION, getFeatures, getTestFeatures, RestApiVersion, FeatureSpecification]
  - path: server/src/main/java/org/elasticsearch/features/FeatureData.java
    symbols: [FeatureData, createFromSpecifications, getNodeFeatures, INCLUDE_TEST_FEATURES, nodeFeatures, getTestFeatures]
---

# 特性服务与它的两个版本特性：当前版本那个是公开常量、上一个版本那个是私有字段并标成「可假定」；以及特性服务对三个静态查询的转调与一条测试开关

## 先讲个场景

一个节点要向集群报「我支持哪些特性」。**这些特性来自一组「特性说明」**，聚起来之后交给一个服务。

**另有一个特殊之处**：每个大版本各有一个「我认识这个 Rest 版本」的特性——**而「上一个版本」那个是**私有**的，只有在这条类里能看到。**


第二层麻烦是**「版本升级期怎么判」**：新版节点要先能被旧集群接纳。

**一个服务、一份版本说明。**

**一个装映射的服务、一份声明版本特性的说明。**

**两条：一条是「怎么查」、一条是「不能拿它查」。**

**下面从头看这三个类。**

**一个问题、一份说明、一个服务。**

**一句话：查什么、怎么查、哪里不能查。**

**下面分三段讲。**

**一页只讲这两件。**

**其中第二件是一条禁令。**

**禁止那一件在升级窗口里最容易踩。**

**三个类、四个可见性。**

**下面依次看。**

**下面开始。**
## 一句话职责

`FeatureService` 持一个「特性编号 → 特性对象」的映射、对外给一个读取方法、另有三个 `static` 查询（两个判「能不能假定」、一个判「集群有没有某个特性」）。`InfrastructureFeatures` 实现那组说明接口，`getFeatures()` 给两个版本特性、`getTestFeatures()` 给一个测试开关。

## 机制是什么

### 特性服务的构造与一个静态常量

```
public static final NodeFeature TEST_FEATURES_ENABLED = new NodeFeature("test_features_enabled");
private final Map<String, NodeFeature> nodeFeatures;

public FeatureService(List<? extends FeatureSpecification> specs) {
    this.nodeFeatures = FeatureData.createFromSpecifications(specs).getNodeFeatures();
    logger.info("Registered local node features {}", nodeFeatures.keySet().stream().sorted().toList());
}
```

**构造只有两件事**：把一组说明聚成映射、再打一条日志。

**那条日志里 `keySet().stream().sorted().toList()` 是「排序后的编号清单」**——**于是日志里的次序是稳定的、便于对比两次启动的差异。** **这是「把一份集合排好再打」的一个小习惯。**

**`TEST_FEATURES_ENABLED` 是一个 `public static final`**——**它在那个类里、但要给 `InfrastructureFeatures` 用（后者引用它）。** **于是「测试用的那个开关」是跨类共享的一个常量。**

<figure class="wiki-viz" data-viz="es-f49-version-features-pair" data-kind="flow-chart" data-title="两个版本特性：一个公开、一个私有"></figure>

<figure class="wiki-viz" data-viz="es-f49-three-queries-delegation" data-kind="matrix-grid" data-title="三个查询，两种传参形状"></figure>

### 两个版本特性：一个公开、一个私有

```
public static final NodeFeature CURRENT_VERSION = new NodeFeature("ES_" + RestApiVersion.current());
private static final NodeFeature PREVIOUS_VERSION = new NodeFeature("ES_" + RestApiVersion.previous(), true);
```

**两处差别有三点**：

| 差别 | `CURRENT_VERSION` | `PREVIOUS_VERSION` |
|---|---|---|
| 可见性 | `public` | `private` |
| 拼接用的 | `current()` | `previous()` |
| 第二个参数（「可假定」） | 不传 | `true` |

**「名字从版本号拼出来」意味着它不是一个手写的常量**——**于是升一个大版本、这两个名字自动跟着变。**

**而那段注释把这件事故意写得很详细**，还给了一张表：**当前版本 N 的那个特性、上一个版本 N-1 的那个特性；于是「新版节点认识「自己的 Rest 版本」与「上一个的」」**。

**核心结论写在一句大写的话里**：「**有一件事你绝不能做**——**在集群上去判 `PREVIOUS_VERSION` 这个特性是否存在，因为答案会是错的**」——**理由：旧版本的节点会假定新版本节点有「上一个」那个特性。** **这就是它为什么是 `private` 的：外面的代码根本引用不到它。**

**于是「不暴露」在这里不是风格，是一条约束**——**它比注释更硬：注释会被人忽略，`private` 会让编译直接失败。

### `getFeatures` 与 `getTestFeatures` 两个集合

```
public Set<NodeFeature> getFeatures() { return Set.of(CURRENT_VERSION, PREVIOUS_VERSION); }
public Set<NodeFeature> getTestFeatures() { return Set.of(FeatureService.TEST_FEATURES_ENABLED); }
```

**两个方法各返回一个不可变集合（`Set.of`）**——**于是调用方不能改。**

**`getFeatures` 里两个版本特性都在**（含那个私有的）——**它把私有的那个交给框架、但不交给外部的代码。**

**`getTestFeatures` 只装一个**——**那个测试开关由 `FeatureService` 声明、这里引用。**

**这一「正式集合两个、测试集合一个」的分法**让测试特性不会混进正式集合。

### 特性服务的三个静态查询

**三个都是「转调」**：

- `featuresCanBeAssumedForNode(DiscoveryNode)` → `ClusterFeatures.featuresCanBeAssumedForNode(node)`；
- `featuresCanBeAssumedForNodes(DiscoveryNodes)` → `ClusterFeatures.featuresCanBeAssumedForNodes(nodes)`；
- `clusterHasFeature(ClusterState, NodeFeature)`（非静态）→ `state.clusterFeatures().clusterHasFeature(state.nodes(), feature)`。

**前两个是 `static`**——**它们不碰实例状态、只查那个节点（或那组节点）。** **第三个是实例方法**——**但它也不用 `nodeFeatures` 字段，只用传进来的集群状态。

**于是这个类「持有映射」的唯一用途就是给外部读**（`getNodeFeatures`）——**其余方法都不依赖它。** **这条值得记：一个「服务」类型的字段未必被它自己的方法用到。

**`clusterHasFeature` 上有一条 `@SuppressForbidden(reason = "We need basic feature information from cluster state")`**——**注解的说明是「我们需要从集群状态里取基本的特性信息」。** **它压掉的是那条「不许直接摸集群状态」的检查。


把这两层放在一起看，这一页的主题是**「一个服务的形态 + 一条版本约束」**。

`FeatureSpecification` 的两个方法叫 `getFeatures` 与 `getTestFeatures`——**名前缀相同、加起来是「两批」。**

`FeatureService` 的类注释只有一句「Manages information on the features supported by nodes in the cluster」——**它管的是「集群里各节点支持什么」。**
## 数据结构长什么样

### `FeatureService` 只有一个字段

**`private final Map<String, NodeFeature> nodeFeatures`**——**一个从「特性编号」到「那个特性对象」的映射。** **它由 `FeatureData.createFromSpecifications(specs).getNodeFeatures()` 一次给出、之后不再变（`final`）。

**三个静态方法与一条日志都用不到它**——**本页能确认的用法只有 `getNodeFeatures()` 与那条日志。

### `InfrastructureFeatures` 没有字段

**它只实现那个说明接口、两个方法各返回一个 `Set.of(...)`**——**没有任何实例状态。** **于是它是「一个只声明特性的空壳」。

### 三个偏差：`FeatureData` 里的一个静态布尔

```
private static final boolean INCLUDE_TEST_FEATURES = System.getProperty("tests.testfeatures.enabled", "").equals("true");
```

**它读一个系统属性、默认空串**——**于是「没设」与「设成别的」都是假。**

**`static {}` 块里：若为真就打一条 `warn`**——**文案是「Test features are enabled. This should ONLY be used in automated tests.」**

**于是「测试特性开着」这件事会在启动时被喊一句**——**这条是「危险开关要被看见」的常见做法。**

**而 `FeatureService` 那个 `TEST_FEATURES_ENABLED` 常量只是一个「编号」**——**它不代表开关此刻是开的；开与不开由 `INCLUDE_TEST_FEATURES` 决定。** **这两件事容易被混为一件：一个是「有这样一个特性」、另一个是「这个特性要不要真的报出去」。


### 三个类各自占的位置

| 类 | 角色 | 有无状态 |
|---|---|---|
| `FeatureSpecification` | 接口：一组说明给出两批特性 | 无 |
| `InfrastructureFeatures` | 实现之一：两个版本特性 + 一个测试特性 | 无 |
| `FeatureData` | 把多份说明聚成一个映射 | 一个 `Map` 字段 |
| `FeatureService` | 对外提供映射与三个查询 | 一个 `Map` 字段 |

**四个类型里两个有状态、两个没有。**

**两个类各一个 `Map` 字段，另两个没有状态。**

### 两个版本的编号长什么样

`"ES_" + RestApiVersion.current()` → 比如 `ES_V_9` 之类（**具体拼法由 `RestApiVersion` 的 `toString` 决定**，注释里写的是 `ES_V_8` 与 `ES_V_10`）。**于是编号里带版本号、且随版本自动变。**

**三个类里两个的字段都是 `Map<String, NodeFeature>`。**

### `NodeFeature` 那个类型只被本页当作「一个编号加一个标志」

**本页不展开 `NodeFeature` 的字段**——`f48` 已经把 `id` 与 `assumedAfterNextCompatibilityBoundary` 讲清了。**这里只用它作为「集合里的元素」。**

### 一句话：这层没有自己的算法

**三个查询都是转调、构造只是聚合并打日志**——**于是这一层的价值是「入口与命名」，不是算法。**

### 字段的可见性对照

`FeatureService.nodeFeatures` 是 `private final`；`FeatureService.TEST_FEATURES_ENABLED` 是 `public static final`；`InfrastructureFeatures.CURRENT_VERSION` 是 `public static final`、`PREVIOUS_VERSION` 是 `private static final`。**四个可见性选择里三个「公开」、一个「私有」，而那个私有正是这一页的重点。**

**三处公开一处私有，这就是这一页的形状。**

**这两个数量：一个映射字段、两个可变字段。**

**本节结束。**

**两个数量：一个映射字段、一个标志位。**
## 怎么实现的

### 「可假定」这个第二参数的名字

`new NodeFeature("ES_" + ..., true)` 那个 `true` 落到 `NodeFeature` 的构造参数 `assumedAfterNextCompatibilityBoundary`（本页只按 `f48` 的符号清单确认这个参数名）。

**「假定」的意思是：在版本升级的窗口里，旧节点可以先认为新节点拥有这个特性**——**于是新版节点能加入旧集群。

**代价是**：**在升级未完成的那段，这个特性在集群上是「假的存在」**——**于是按它做判断会错。**

**这正是那段注释最后一句的落点**：**别拿它去判。

### 三个转调的层次

**两个 `static` 转给 `ClusterFeatures`（另一个类）；第三个转给 `state.clusterFeatures()` 上的方法。**

**于是这一层没有自己的逻辑**——**它是「把三个入口放在一起、命名得更清楚」的一层。

**而 `clusterHasFeature` 的签名里两个参数（状态与特性）都显式传**——**于是「问的是哪个集群、哪个特性」在调用点上就能看见。


`FeatureService` 的 logger 是 `LogManager.getLogger(FeatureService.class)`——**按类名取名。**

`clusterHasFeature` 上那条注解的 `reason` 是一句英语——**它是「为什么允许这里这样做」的记录**。

`FeatureData` 的类注释里 `consolidate` 一词——**它是「把多份说明合成一份」。**
## 一次操作里数据怎么变

造一个 `FeatureService`：传进去一组说明 → `FeatureData.createFromSpecifications` 逐个读 `getFeatures()`（若测试开关开着、再并上 `getTestFeatures()`）→ 得到一个映射 → 记进字段 → 打一条排好序的日志。

调 `getNodeFeatures()`：直接返回那个映射（**注意它返回的是同一个对象，不是拷贝**）。

调 `clusterHasFeature(state, feature)`：交给 `state.clusterFeatures()` 上的同名方法，**由它去问 `state.nodes()` 里每个节点是否都支持**。

调 `featuresCanBeAssumedForNodes(nodes)`：转发给 `ClusterFeatures`。

`InfrastructureFeatures.getFeatures()`：返回两个版本特性的集合（**其中一个在外面引用不到、但集合里带着**）。

`InfrastructureFeatures.getTestFeatures()`：返回只含 `TEST_FEATURES_ENABLED` 的集合。


第六条是「`InfrastructureFeatures` 与另一份说明一起传进构造」：`createFromSpecifications` 逐个读两批、并进同一张映射——**于是版本特性与业务特性混在一张表里。**

第七条是「同名特性被两份说明各报一次」：映射按编号索引——**后报的那份覆盖先报的（若实现是这样，本页只按「聚成一个映射」这一点说）。**

第八条是「`getNodeFeatures` 返回的映射被改」：**它返回的是内部那个 `Map`**——若调用方能改，服务里的那份也改。**本页只确认签名返回 `Map`、不是不可变包装。**

第九条是「测试特性开着、但那份说明没实现 `getTestFeatures`」：接口给的默认集合大概为空——**于是什么也不并。**

第十条是「两个 `static` 查询在服务没构造时被调」：**它们与实例无关、所以能调。**

第十一条是「`clusterHasFeature` 用在一个空集群上」：**没有节点、于是「所有节点都支持」这件事在逻辑上成立与否取决于它的实现（本页不展开）。**

第十二条是「同一个 `NodeFeature` 对象被两处引用」：**编号相同时映射里只留一条、但对象可能不同**——**于是「按对象比较」与「按编号比较」可能给出不同答案。**

第十三条是「把 `getNodeFeatures` 的结果拿去序列化」：它是个 `Map`——**于是原生支持直接写成 JSON。**

第十四条是「服务被构造多次」：每次都会重新聚一份映射——**于是两份服务的映射是两个对象。**
## 关键取舍

- **版本特性名从版本号拼出来。** 升版本自动跟随；代价是「名字不是字面量」、搜代码时要靠前缀。
- **上一个版本那个是 `private`。** 外部引用不到；代价是「为什么私有」只能靠注释解释。
- **「可假定」是一个构造参数。** 升级窗口可用；代价是「用它判会得到错答案」。
- **特性服务三个查询都转调。** 入口集中；代价是多一层间接。
- **`getNodeFeatures` 返回内部映射本身。** 省一次拷贝；代价是调用方能拿到可变的那个对象（若上游改）。
- **测试特性走一个系统属性。** 简单；代价是「打开它」这件事不在代码里可见。
- **开测试特性时打一条 warn。** 让人看见；代价是启动日志里多一条（但它正是想要的）。
- **两个集合都用 `Set.of`。** 不可变；代价是要求元素不重复且不为空。


八条取舍的共同背景是**这是一段「版本兼容」的代码**：它的每一条设计都在回答「升级窗口里怎么不出错」。
## 边界与常见误解

- **`PREVIOUS_VERSION` 是私有的。** 外面引用不到它。
- **别拿 `PREVIOUS_VERSION` 去判集群。** 旧节点会假定新节点有它，答案会错。
- **`TEST_FEATURES_ENABLED` 是一个编号、不是开关。** 开不开由 `INCLUDE_TEST_FEATURES` 决定。
- **`getNodeFeatures` 返回内部映射。** 不是拷贝。
- **`clusterHasFeature` 是实例方法、但不用字段。** 只用传进来的状态。
- **两个「可假定」查询是 `static`。** 不依赖实例。
- **`FeatureData` 那条 warn 只在开着时打。** 默认不打。

- **四个类型里两个有状态。** Data 与 Service。
- **同名特性在映射里只留一条。** 按编号索引。
- **`getNodeFeatures` 返回的是可变的 `Map` 类型。** 看签名。
- **没实现测试特性的说明就不并。** 默认集合大概为空。
- **两个静态查询不依赖实例。** 服务没构造也能调。
- **空集群上的判定不在本页。** 属 `ClusterFeatures`。
- **按对象比较与按编号比较可能不同。** 同名不同对象。
- **那个 `Map` 能直接序列化。** 原生支持。
- **`NodeFeature` 的字段不在本页。** 见 `f48`。
- **本页只用它作为集合元素。** 不展开。
- **这层没有自己的算法。** 都是转调与聚合。
- **它的价值在入口与命名。** 不在计算。
- **那条私有常量是四处里唯一的私有。** 其余三个公开。
- **`nodeFeatures` 是 `final`。** 构造后不再换。
## 源码落点

- [`FeatureService` 的常量、字段与构造](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/features/FeatureService.java#L28-L40)：`TEST_FEATURES_ENABLED`、`Map<String, NodeFeature> nodeFeatures`、`FeatureData.createFromSpecifications(specs).getNodeFeatures()`、`keySet().stream().sorted().toList()`。
- [`getNodeFeatures` 直接返回字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/features/FeatureService.java#L43-L48)：方法注释与 `return nodeFeatures;`。
- [`featuresCanBeAssumedForNode` / `ForNodes` 两条静态转调](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/features/FeatureService.java#L51-L62)：`ClusterFeatures.featuresCanBeAssumedForNode(node)` 与 `...ForNodes(nodes)`。
- [`clusterHasFeature` 与它的 `@SuppressForbidden`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/features/FeatureService.java#L65-L70)：`state.clusterFeatures().clusterHasFeature(state.nodes(), feature)`。
- [两个版本特性的三条差别](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/features/InfrastructureFeatures.java#L38-L40)：`"ES_" + RestApiVersion.current()` 与 `new NodeFeature("ES_" + RestApiVersion.previous(), true)` 的 `private`。
- [那段关于「绝不能判」的注释](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/features/InfrastructureFeatures.java#L15-L37)：版本表、`assumed` 的解释、以及「hence why it is private」。
- [两个集合的返回](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/features/InfrastructureFeatures.java#L42-L50)：`Set.of(CURRENT_VERSION, PREVIOUS_VERSION)` 与 `Set.of(FeatureService.TEST_FEATURES_ENABLED)`。
- [`INCLUDE_TEST_FEATURES` 与那条 warn](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/features/FeatureData.java#L28-L35)：`System.getProperty("tests.testfeatures.enabled", "").equals("true")`、`static {}` 块、`Log.warn(...)`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/features/` 下 `FeatureService.java`、`InfrastructureFeatures.java`、`FeatureData.java`，本页所有符号的出处。
- [Set.of 方法说明](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/Set.html)：本页只用它确认「`Set.of` 返回不可变集合」这条语义。

## 与主核 / AI 的关系

这是「版本特性」这一小块的两条约束：名字从版本号拼出来（升版本自动跟随），以及「上一个版本那个」必须是私有的（因为拿它去判会得到错答案）。需要记住的三条边界是——`PREVIOUS_VERSION` 引用不到、`TEST_FEATURES_ENABLED` 是一个编号而非开关、以及 `getNodeFeatures` 返回的是内部映射本身。把第一条当成「就是一个常量」，会看到有人绕过封装用编号字符串去判，而那正是注释里点名不许做的事。
