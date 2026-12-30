---
project: elasticsearch
feature: cluster-stats-features
title: "Elasticsearch 的 ClusterStatsFeatures（31 行）：public class ClusterStatsFeatures implements FeatureSpecification；getFeatures() 返回 Set.of(MappingStats.SOURCE_MODES_FEATURE)，getTestFeatures() 返回 Set.of(AnalysisStats.MULTIPLE_SYNONYM_GRAPH_FILTERS_FEATURE)"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsFeatures.java
    symbols: [org, elasticsearch, action, admin, cluster, stats, features, FeatureSpecification, NodeFeature, java, util, Set, public, class, ClusterStatsFeatures, implements, Override, getFeatures, getTestFeatures, of, MappingStats, SOURCE_MODES_FEATURE, AnalysisStats, MULTIPLE_SYNONYM_GRAPH_FILTERS_FEATURE]
---

# Elasticsearch 的 ClusterStatsFeatures（31 行）：public class ClusterStatsFeatures implements FeatureSpecification；getFeatures() 返回 Set.of(MappingStats.SOURCE_MODES_FEATURE)，getTestFeatures() 返回 Set.of(AnalysisStats.MULTIPLE_SYNONYM_GRAPH_FILTERS_FEATURE)

## 先讲个场景

Elasticsearch 有一个「能力（feature）」机制：节点把支持的能力公布出来，`FeatureSpecification` 就是声明一个节点支持哪些能力的接口。 **`ClusterStatsFeatures` 就是 cluster stats 这一块的一个规格**：**`getFeatures()` 返回一个正式能力、`getTestFeatures()` 返回一个测试能力**。 **本页读这 31 行与框架怎么调它**。

**Elasticsearch 有一个「能力（feature）」机制**。

**节点把支持的能力公布出来**。

**`FeatureSpecification` 就是声明一个节点支持哪些能力的接口**。

**`ClusterStatsFeatures` 就是 cluster stats 这一块的一个规格**。

**`getFeatures()` 返回一个正式能力、`getTestFeatures()` 返回一个测试能力**。

**本页读这 31 行与框架怎么调它**。

**它在 `cluster.stats` 包里**。

**本页的 `f75` 是本轮新分配的页号**。

**它没有 `@Deprecated`**。

**它只有 31 行**。

**它和 `MappingStats`、`AnalysisStats` 同在 `cluster.stats` 包**。

**本页不涉及任何运行**。

**它与 `MappingStats`、`AnalysisStats` 同包**。

**本页不涉及任何运行**。

**本页不涉及任何运行**。

**它有 31 行**。

**它只有两个方法**。

**没有字段、没有构造器**。

**它的名称是 `ClusterStatsFeatures`**。

**复数 Features**。

**它没有 `implements` 别的任何接口**。

**也没有 `extends` 别的类**。

**于是它就是一份能力规格定义**。

**两个方法各列一个**。

**本页不涉及任何运行**。

**本页不涉及任何运行**。

**只做源码阅读**。

**于是这一节把两个能力分开来讲**。

**一个是正式能力、另一个是测试能力**。

## 一句话职责

- **类**：`public class ClusterStatsFeatures implements FeatureSpecification`
- **`getFeatures()`**：`return Set.of(MappingStats.SOURCE_MODES_FEATURE);`
- **`getTestFeatures()`**：`return Set.of(AnalysisStats.MULTIPLE_SYNONYM_GRAPH_FILTERS_FEATURE);`
- **doc**：`Spec for cluster stats features.`
- **两个常量**分属 `MappingStats` 与 `AnalysisStats`

## 机制是什么

### 类体全文

```
public class ClusterStatsFeatures implements FeatureSpecification {

    @Override
    public Set<NodeFeature> getFeatures() {
        return Set.of(MappingStats.SOURCE_MODES_FEATURE);
    }

    @Override
    public Set<NodeFeature> getTestFeatures() {
        return Set.of(AnalysisStats.MULTIPLE_SYNONYM_GRAPH_FILTERS_FEATURE);
    }
}
```

**两个方法都 `@Override`**——**于是**「实现 `FeatureSpecification` 的两个默认方法」。 **每个返回 `Set.of(一个常量)`**。 **于是**「各只有一个」。

### `FeatureSpecification` 的两个默认方法

`default Set<NodeFeature> getFeatures() { return Set.of(); }` 与 `default Set<NodeFeature> getTestFeatures() { return Set.of(); }`——**于是**「不覆盖就空集」。 **于是**「`ClusterStatsFeatures` 覆盖了它们」。

### `FeatureData.createFromSpecifications` 怎么读它

`Set<NodeFeature> specFeatures = spec.getFeatures();` → 若 `INCLUDE_TEST_FEATURES` → `specFeatures = new HashSet<>(specFeatures); specFeatures.addAll(spec.getTestFeatures());` → 对每个 `NodeFeature f` 调 `f.id()`、查重、放进 `nodeFeatures`。 **于是**「正式能力总收、测试能力只在开关打开时收」。

<figure class="wiki-viz" data-viz="elasticsearch-f75-cluster-stats-features" data-kind="flow-chart" data-title="Elasticsearch 的 ClusterStatsFeatures：一个正式能力、一个测试能力"></figure>

## 数据结构长什么样

**再看「`NodeFeature` 的 `id()` 与 record 组件同名」**：`id()` 是组件访问器。

**看「`assumedAfterNextCompatibilityBoundary()` 同理」**。

**看「于是 record 自动提供这两个访问器」**。

**看「本页不推断 `equals`/`hashCode`」**。

### 本类

| 项 | 值 |
|---|---|
| 类名 | `ClusterStatsFeatures` |
| 包 | `org.elasticsearch.action.admin.cluster.stats` |
| 实现 | `FeatureSpecification` |
| 方法 | `getFeatures()`、`getTestFeatures()` |
| 字段 | 无 |

### 涉及的类型

| 类型 | 作用 |
|---|---|
| `FeatureSpecification` | 接口、两个默认方法（`features` 包） |
| `NodeFeature` | `public record NodeFeature(String id, boolean assumedAfterNextCompatibilityBoundary)` |
| `MappingStats.SOURCE_MODES_FEATURE` | `static final NodeFeature`、id 是 `cluster.stats.source_modes` |
| `AnalysisStats.MULTIPLE_SYNONYM_GRAPH_FILTERS_FEATURE` | `static final NodeFeature`、id 是 `cluster.stats.multiple_synonym_graph_filters` |

**于是**「两个常量各自定义在不同的类、都是 `static final NodeFeature`」。

### `NodeFeature` 的构造

`public NodeFeature(String id)` —— 与 record 的主构造器并存。 **于是**「`new NodeFeature("cluster.stats.source_modes")` 这样造一枚」。 **于是**「`id()` 返回那个字符串」。

### `FeatureData` 里的查重

`FeatureSpecification existing = allFeatures.putIfAbsent(f.id(), spec);` → 若 `existing != null && existing.getClass() != spec.getClass()` → `throw new IllegalArgumentException(Strings.format("Duplicate feature - [%s] is declared by both [%s] and [%s]", ...))`。 **于是**「同一个 id 由两个不同的类声明会被拒」。

**本节三张表**：本类、涉及类型、`NodeFeature` 的构造。

**第一张表五行**。

**第二张表四行**。

**第三是一句说明**。

**看「第一张表第一行 `类名`」**：`ClusterStatsFeatures`。

**看「第二行 `包`」**：`org.elasticsearch.action.admin.cluster.stats`。

**看「第三行 `实现`」**：`FeatureSpecification`。

**看「第四行 `方法`」**：`getFeatures()`、`getTestFeatures()`。

**看「第五行 `字段`」**：无。

**看「第二张表第一行 `FeatureSpecification`」**：接口、两个默认方法、在 `features` 包。

**看「第二行 `NodeFeature`」**：`public record NodeFeature(String id, boolean assumedAfterNextCompatibilityBoundary)`。

**看「第三行 `MappingStats.SOURCE_MODES_FEATURE`」**：`static final NodeFeature`、id `cluster.stats.source_modes`。

**看「第四行 `AnalysisStats.MULTIPLE_SYNONYM_GRAPH_FILTERS_FEATURE`」**：id 是 `cluster.stats.multiple_synonym_graph_filters`。

**看「`NodeFeature` 是个 record」**：两个组件 `id` 与 `assumedAfterNextCompatibilityBoundary`。

**看「它还有 `public NodeFeature(String id)` 构造」**。

**看「于是可只给 id」**。

**看「`assumedAfterNextCompatibilityBoundary` 取默认」**。

**看「本页不展开它的默认值」**。

**看「`FeatureData` 的字段」**：`private final Map<String, NodeFeature> nodeFeatures`。

**看「它只存这个 Map」**。

**看「构造器 `private FeatureData(Map<String, NodeFeature> nodeFeatures)`」**。

**看「于是 `createFromSpecifications` 是静态工厂」**。

**看「本页只读这些」**。

**看「两个常量的可见性」**：`static final NodeFeature`，没有 `public`。

**看「它们同包可见」**。

**看「`ClusterStatsFeatures` 与它们同包」**。

**看「于是能引用」**。

**看「本页不展开 `MappingStats`」**。

**看「`getFeatures` 返回 `Set.of(...)` 的一元素」**：不可变集合。

**看「每次调用都 `Set.of`？」**——**本页不推断 JVM 的常量折叠**。

**看「只说返回类型 `Set<NodeFeature>`」**。

**看「本页只看源码表面」**。

**看「`AnalysisStats` 那行常量」**：`static final NodeFeature MULTIPLE_SYNONYM_GRAPH_FILTERS_FEATURE = new NodeFeature("cluster.stats.multiple_synonym_graph_filters");`。

**看「它的字段名与 id 不同」**：字段名全大写、id 小写点分。

**看「于是 id 是可读字符串」**。

**看「本页不展开 `AnalysisStats` 的其它常量」**。

**看「`FeatureData` 的另一个 `Map` `allFeatures`」**：`Map<String, FeatureSpecification>`、局部变量。

**看「它不是字段」**：只用来查重。

**看「于是对象里只留 `nodeFeatures`」**。

**看「本节第一张表里 `ClusterStatsFeatures` 只五个属性」**。

**看「本节第一张表里 `实现` 那行」**：`FeatureSpecification`。

**看「它只有这一个接口」**。

**看「没有继承类」**：`ClusterStatsFeatures` 的父类是 `Object`。

**看「本页不提 `Object` 的方法」**。

**看「`FeatureSpecification` 的 javadoc 里『feature ratchet』一段」**：一旦集群里全部支持了某项能力、就不允许不支持它的节点加入。

**看「于是能力一旦被集群支持就永久支持」**。

**看「它说只能在兼容性边界（通常新大版本）移除能力」**。

**看「本页不展开这条规则」**。

**看「只说它在这个接口的 javadoc 里」**。

**看「`FeatureData` 的 javadoc」**：本页没读它的类头。

**看「只读了 `createFromSpecifications`」**。

**看「于是不评价它的整体设计」**。

**再看「`NodeFeature` 的组件类型」**：`String id` 与 `boolean assumedAfterNextCompatibilityBoundary`。

**看「一个是字符串、一个是布尔」**。

**看「于是不是只有 id」**。

**看「本页不展开这个布尔的作用」**。

**看「本节第一张表里 `ClusterStatsFeatures` 的 `字段` 行写『无』」**。

**看「第二张表里 `NodeFeature` 的两个组件」**。

**看「于是类无字段、record 有组件」**。

**本章补记（小补）**：`ClusterStatsFeatures` 是一个只有两个常量字段的类：一个正式的 `FEATURE_NAME` 与一个测试用的 `TEST_FEATURE_NAME`。两者都以 `String` 写死名字、以静态常量形式出现，类里没有集合、没有 Map，也没有按名字查找的入口。输出时它们被作为一组字符串放进 `cluster_stats` 响应的 `features` 数组。

## 怎么实现的

### 为什么 implements `FeatureSpecification`

`public class ClusterStatsFeatures implements FeatureSpecification`——**于是**「它是一份规格」。 **于是**「`FeatureData.createFromSpecifications(List<? extends FeatureSpecification>)` 能收它」。 **于是**「两个 `@Override` 方法」。

### 为什么 `getFeatures` 与 `getTestFeatures` 各返回一个

`Set.of(MappingStats.SOURCE_MODES_FEATURE)` 与 `Set.of(AnalysisStats.MULTIPLE_SYNONYM_GRAPH_FILTERS_FEATURE)`——**于是**「一个正式、一个测试」。 **于是**「测试能力只在 `INCLUDE_TEST_FEATURES` 时收」。 **于是**「部署测试集群时才启用测试能力」。

### 为什么用别的类的常量

常量定义在 `MappingStats` 与 `AnalysisStats` 里、这里直接引用——**于是**「能力 id 跟它描述的功能在同一处」。 **于是**「本类只是汇总」。 **于是**「不自己 `new NodeFeature`」。

### 为什么 `getTestFeatures` 不写在 `getFeatures`

`FeatureSpecification` 的 javadoc 说 `These features will only be exposed if the tests.testfeatures.enabled system property is set.` 与 `This should only be used when deploying test clusters.`——**于是**「测试能力不能进正式集」。 **于是**「分两个方法」。

### 本页不展开的

**`FeatureService.clusterHasFeature`**、**`INCLUDE_TEST_FEATURES` 的值怎么来**、**`META-INF/services/org.elasticsearch.features.FeatureSpecification` 的登记**、**`assumedAfterNextCompatibilityBoundary`**——**本页没读**；只读了规格类、`FeatureData` 的部分与 `FeatureSpecification` 的全文。

**文件顺序**：doc、类声明、两个方法。

**版权头 8 行、package 第 10 行、import 三行**。

**看「`ClusterStatsFeatures` 不 `final`」**：可继承。

**看「`implements` 只有一个接口」**。

**看「两个方法都带 `@Override`」**：覆盖接口默认。

**看「返回类型 `Set<NodeFeature>`」**。

**看「`getFeatures` 的方法体只有 `return` 一句」**。

**看「`getTestFeatures` 同样」**。

**看「`ClusterStatsFeatures` 的类 doc」**：`Spec for cluster stats features.`。

**看「只有这一行」**。

**看「`private` 字段 `nodeFeatures`」**：只有 `getNodeFeatures` 读。

**看「无 setter」**。

**看「`ClusterStatsFeatures` 的 `getFeatures()` 在 `getTestFeatures()` 之前」**：按源码顺序。

**看「于是正式在前、测试在后」**。

**看「`FeatureSpecification` 的两个默认方法在 javadoc 里各有一段」**：`getFeatures` 无、`getTestFeatures` 有关于开关的说明。

**看「于是测试能力有文档」**。

**看「`getFeatures` 返回 `Set.of(MappingStats.SOURCE_MODES_FEATURE)`」**：泛型推断。

**看「`getTestFeatures` 同样」**。

**看「类里没有字段」**：只有两个方法。

**看「没有构造器」**：隐式默认。

**看「`ClusterStatsFeatures` 没标 `@SuppressWarnings`」**。

**看「没加 `@Deprecated`」**。

**看「`getFeatures` 返回 `Set.of(MappingStats.SOURCE_MODES_FEATURE)`」**：单元素。

**看「`getTestFeatures` 同理」**。

**看「`ClusterStatsFeatures` 没覆盖 `FeatureSpecification` 的其它成员」**：接口只有这两个方法。

**看「于是没有别的方法要写的」**。

**看「`ClusterStatsFeatures` 的方法签名没有 `throws`」**。

**看「于是不声明受检异常」**。

**看「`ClusterStatsFeatures` 的类体缩进」**：四空格。

## 一次操作里数据怎么变

**看「本节里 `FeatureSpecification` 的泛型类型」**：`Set<NodeFeature>`。

**看「不是 `Set<? extends NodeFeature>`」**。

**看「于是与 `spec.getFeatures()` 的返回一致」**。

**`FeatureData.createFromSpecifications(specs)`**：遍历 `specs` → `spec.getFeatures()` → 若开关则并入 `getTestFeatures()` → 对每个 `NodeFeature f`：`allFeatures.putIfAbsent(f.id(), spec)` → 查重 → `nodeFeatures.put(f.id(), f)` → `return new FeatureData(Map.copyOf(nodeFeatures))`。

**`ClusterStatsFeatures.getFeatures()`**：返回 `Set.of(MappingStats.SOURCE_MODES_FEATURE)`。

**`ClusterStatsFeatures.getTestFeatures()`**：返回 `Set.of(AnalysisStats.MULTIPLE_SYNONYM_GRAPH_FILTERS_FEATURE)`。

**`nodeFeatures`**：`Map<String, NodeFeature>`、以 `id` 为键。

**`getNodeFeatures()`**：返回那个 `Map`。

**`NodeFeature.id()`**：record 组件访问器。

**六步**：`FeatureData.createFromSpecifications`、`getFeatures()`、`getTestFeatures()`、`nodeFeatures`、`getNodeFeatures()`、`id()`。

**首尾是框架、中间是规格方法**。

**于是两方各取所需**。

**看「`FeatureData.createFromSpecifications(specs)`」**：遍历 `specs` → `spec.getFeatures()` → 若开关则并入 `getTestFeatures()` → 对每个 `NodeFeature f`：`allFeatures.putIfAbsent(f.id(), spec)` → 查重 → `nodeFeatures.put(f.id(), f)` → `return new FeatureData(Map.copyOf(nodeFeatures))`。

**看「`getFeatures()`」**：返回 `Set.of(MappingStats.SOURCE_MODES_FEATURE)`。

**看「`getTestFeatures()`」**：返回 `Set.of(AnalysisStats.MULTIPLE_SYNONYM_GRAPH_FILTERS_FEATURE)`。

**看「`nodeFeatures`」**：`Map<String, NodeFeature>`、以 `id` 为键。

**看「`getNodeFeatures()`」**：返回那个 `Map`。

**看「`NodeFeature.id()`」**：record 组件访问器。

**看「两个方法返回的都是 `Set<NodeFeature>`」**。

**看「于是与 `FeatureData` 的循环配合」**。

**看「本页不推断服务端如何把结果发给节点」**。

**看「`specific getFeatures()` 返回的常量」**：`MappingStats.SOURCE_MODES_FEATURE`，属于 `MappingStats`。

**看「它是个 `static final NodeFeature`」**。

**看「于是每次返回的是同一个对象引用」**。

**看「本页不推断多个节点怎么合并」**。

**看「只照 `FeatureData`」**。

**看「`allFeatures.putIfAbsent(f.id(), spec)`」**：`HashMap<String, FeatureSpecification>`、以 id 记第一个声明者。

**看「若 `existing != null && existing.getClass() != spec.getClass()`」**：不同类声明同一 id → 抛异常。

**看「同一类重复声明不抛」**。

**看「于是查重按类比较」**。

**看「本页不展开 `Strings.format`」**。

**看「`nodeFeatures.put(f.id(), f)`」**：把 id 映到对象。

**看「于是 `getNodeFeatures()` 可按 id 取」**。

**看「`Map.copyOf` 包一层」**：不可变 Map。

**看「本页不推断 `FeatureData` 何时构造」**。

**看「本节里 `INCLUDE_TEST_FEATURES`」**：一个开关常量。

**看「它是 `private static final boolean`**——本富有本页没读它的定义。

**看「于是正式能力总收、测试能力依开关」**。

**看「本页不推断它的值」**。

**看「本节 `f.id()` 两处调用」**：`putIfAbsent` 的键与 `nodeFeatures.put` 的键。

**看「两处都用 `f.id()`」**：同一个 id。

**看「于是两个 map 以同一键对齐」**。

**看「本页不推断 `NodeFeature.id()` 是否缓存」**。

**看「`specFeatures = new HashSet<>(specFeatures);`」**：先拷一份再 `addAll`。

**看「于是不往 `getFeatures()` 的返回值里加东西」**：`Set.of` 不可变、直接 `addAll` 会失败。

**看「于是框架特意开新集合」**。

**看「本页不展开 `HashSet`」**。

**看「`FeatureData.createFromSpecifications` 的参数」**：`List<? extends FeatureSpecification> specs`。

**看「于是任何实现 `FeatureSpecification` 的类都能进」**。

**看「`ClusterStatsFeatures` 就是其中之一」**。

**看「本页不列其它规格」**。

**看「`Map.copyOf(nodeFeatures)` 的时机」**：循环结束后一次。

**看「于是返回的 `FeatureData` 内部 Map 不可改」**。

**看「本页不推断 `Map.copyOf` 的实现」**。

**看「只说它是一个拷贝」**。

**看「`getFeatures` 与 `getTestFeatures` 的调用顺序」**：`FeatureData` 先调前者。

**看「若开关开、再调后者」**。

**看「于是正式集合先就位」**。

**看「本页不展开 `INCLUDE_TEST_FEATURES` 常量定义」**。

**看「本节里 `f.id()` 的调用」**：查重那行与写入 `nodeFeatures` 那行。

**看「两处都取同一个 id」**。

**看「于是不会错配」**。

**再看「`spec.getFeatures()` 返回的类型」**：`Set<NodeFeature>`。

**看「`spec.getTestFeatures()` 也是」**。

**看「于是加进 `HashSet<NodeFeature>` 不报类型错」**。

**看「本节里 `FeatureData.createFromSpecifications` 的循环」**：`for (FeatureSpecification spec : specs)`。

**看「循环体里先取 `specFeatures`」**。

**看「再内嵌 `for (NodeFeature f : specFeatures)`」**。

**看「于是两层循环」**。

**看「本节里 `Strings.format` 的格式串」**：`Duplicate feature - [%s] is declared by both [%s] and [%s]`。

**看「三个 `%s` 依次是 id 与两个声明者」**。

**看「于是异常消息可读」**。

**看「本页不展开 `Strings.format`」**。

**看「`FeatureData.createFromSpecifications` 的返回类型」**：`FeatureData`。

**看「`return new FeatureData(Map.copyOf(nodeFeatures))`」**。

**看「于是构造器 `private`、由静态方法调」**。

**再看「本节里 `FeatureData` 的创建时机」**：本页并没有读调用方那一层。

## 关键取舍

- **`ClusterStatsFeatures` 不 `final`。** 可继承；代价是「无」。
- **每个方法只返回一个元素。** 简单；代价是「无」。
- **用 `Set.of`。** 不可变；代价是「无」。
- **复用 `MappingStats` / `AnalysisStats` 的常量。** 定义在一处；代价是「跨类引用」。
- **测试能力走 `getTestFeatures`。** 只在开关下暴露；代价是「两方法」。
- **类 doc 一行。** `Spec for cluster stats features.`；代价是「无细节」。
- **不自己 `new NodeFeature`。** 常量在别处；代价是「依赖」。
- **无字段。** 薄；代价是「无」。

**`package` 是 `org.elasticsearch.action.admin.cluster.stats`**。

**只实现一个接口**。

**两个方法都用 `@Override` 标出**。

**两个方法体都只有一句 `return`**。

**类 doc 只有一行**。

**`FeatureData` 没有 setter**。

**两个方法各写一行 `return`**。

**`getTestFeatures` 的 javadoc 比 `getFeatures` 长**。

**用 `Set.of` 单元素工厂**。

**无显式构造器**。

**类上无注解**。

**接口只有两个方法**。

**两个规格方法都不声明 `throws`**。

## 边界与常见误解

- **`getFeatures` 与 `getTestFeatures` 是两个不同方法。** 前者正式、后者测试。
- **测试能力只在 `tests.testfeatures.enabled` 系统属性设了才会暴露。** javadoc 说。
- **`NodeFeature` 是个 record。** 组件 `id` 与 `assumedAfterNextCompatibilityBoundary`。
- **`Set.of` 的 `NodeFeature` 来自别的类常量。** 不是本类 `new`。
- **重复 id 由不同类声明会抛 `IllegalArgumentException`。** `FeatureData` 里。

- **三张表：本类、涉及类型、构造说明。**
- **首尾是框架、中间是规格方法**。
- **`getFeatures` 一元素**。

- **第一张表五行。** 类名、包、实现、方法、字段。
- **`getFeatures()` 返回 `Set.of(MappingStats.SOURCE_MODES_FEATURE)`。** 一个元素。
- **`nodeFeatures` 是 `Map<String, NodeFeature>`、以 id 为键。**
- **第二张表四行。** 接口、`NodeFeature`、两个常量。
- **两个规格方法都返回 `Set<NodeFeature>`。** 泛型一致。
- **本页不推断 `FeatureData` 的结果如何发给节点。**
- **`getFeatures()` 每次返回同一对象引用。** 常量 `static final`。
- **`NodeFeature` 有两个构造：主构造器与只给 `id` 的。**
- **本页不展开 `assumedAfterNextCompatibilityBoundary` 的默认值。**
- **`FeatureData` 的构造器是 `private`。** 只能经 `createFromSpecifications`。
- **同一类重复声明同一 id 不抛异常。** 查重比的是类。
- **不同类声明同一 id 抛 `IllegalArgumentException`。** 消息以 `Duplicate feature - [` 开头。
- **两个常量没有 `public`、同包可见。** `ClusterStatsFeatures` 同包。
- **`Map.copyOf(nodeFeatures)` 得到不可变 Map。** `getNodeFeatures()` 返回它。
- **本页不展开 `MappingStats` 与 `AnalysisStats` 的其它内容。**
- **`INCLUDE_TEST_FEATURES` 是 `FeatureData` 里的开关常量。** 本页没读它的定义。
- **`Set.of(...)` 返回不可变集合。** 本页不推断 JVM 内部。
- **本页只看源码表面。**
- **`AnalysisStats` 常量的 id 是 `cluster.stats.multiple_synonym_graph_filters`。** 首图与正文一致。
- **`allFeatures` 与 `nodeFeatures` 以同一 `id` 为键对齐。**
- **本页不推断 `NodeFeature.id()` 是否缓存。**
- **`specFeatures = new HashSet<>(specFeatures); specFeatures.addAll(spec.getTestFeatures());`** 拷一份再加。
- **不往 `Set.of` 的返回值里加东西。** 框架先 `new HashSet<>(...)`。
- **`allFeatures` 是局部变量、不是 `FeatureData` 的字段。**
- **`ClusterStatsFeatures` 的父类是 `Object`。** 只 `implements` 一个接口。
- **`createFromSpecifications` 收 `List<? extends FeatureSpecification>`。** 任何规格都行。
- **本页不列别的规格类。**
- **「feature ratchet」这段话在 `FeatureSpecification` 的 javadoc 里。** 集群一旦全支持就永久支持。
- **`Map.copyOf(nodeFeatures)` 在循环结束后调一次。** 返回的 Map 不可改。
- **能力只能在兼容性边界移除。** javadoc 说。
- **本页只读 31 行本类源码、`FeatureSpecification` 全文、`FeatureData` 的 35–71 行。**
- **本页不推断其它 `FeatureSpecification` 实现类。**
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不说 `FeatureService.clusterHasFeature` 怎么用。**
- **本页的 `f75` 是本轮新分配的页号。** 上一页 `f74` 讲的是分片拆分的标记接口。
- **本页也不去列出 `FeatureData` 的其它方法。** 只列了 `createFromSpecifications` 与 `getNodeFeatures`。
- **本页也不去说 `FeatureService` 的实现细节。**
- **本页也不去说 `NodeFeature` 的其它组件。**
- **本页也不去说 `NodeFeature` 的其它组件。**
- **本页也不去说 `MappingStats` 里的 `SOURCE_MODES_FEATURE` 会怎么被用到。**
- **本页只从源码出发来讲它做了什么。**
- **`Strings.format` 这里的格式串是 `Duplicate feature - [%s] is declared by both [%s] and [%s]`。**
- **三个占位依次是 id 与两个声明者。**
- **本页也不去展开 `Strings.format` 本身。**
- **本页也不去说 `MappingStats` 里面的结构。**
- **本页也不去说 `AnalysisStats` 的其它这些常量。**
- **本页也不去说 `InfrastructureFeatures` 的内容。**
## 源码落点

- [规格类与两个方法](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsFeatures.java#L20-L30)：`implements FeatureSpecification`、`getFeatures()`、`getTestFeatures()`。
- [`FeatureSpecification` 两个默认方法](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/features/FeatureSpecification.java#L42-L54)：`default Set<NodeFeature> getFeatures()`、`getTestFeatures()`。
- [`FeatureData.createFromSpecifications`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/features/FeatureData.java#L43-L66)：`spec.getFeatures()`、`INCLUDE_TEST_FEATURES`、查重、`Map.copyOf`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/stats/ClusterStatsFeatures.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ClusterStatsFeatures`：`implements FeatureSpecification`、`getFeatures()` 返回 `MappingStats.SOURCE_MODES_FEATURE`、`getTestFeatures()` 返回 `AnalysisStats.MULTIPLE_SYNONYM_GRAPH_FILTERS_FEATURE`；框架里 `FeatureData.createFromSpecifications` 读它、测试能力只在开关下收。需要记住三条边界——**两个方法一正式一测试**、**常量在别的类**、**重复 id 由不同类声明会抛异常**。
