---
project: elasticsearch
feature: node-features-consolidation-and-ratchet
title: "节点特性和一个「棘轮」：每个来源报一组特性名、汇总时同名异源就抛，然后只能加不能减；以及一个布尔标志说「下一代起就算所有节点都有」"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/features/FeatureData.java
    symbols: [FeatureData, createFromSpecifications, getNodeFeatures, INCLUDE_TEST_FEATURES, nodeFeatures, putIfAbsent]
  - path: server/src/main/java/org/elasticsearch/features/NodeFeature.java
    symbols: [NodeFeature, id, assumedAfterNextCompatibilityBoundary, requireNonNull]
  - path: server/src/main/java/org/elasticsearch/features/FeatureSpecification.java
    symbols: [FeatureSpecification, getFeatures, getTestFeatures]
  - path: server/src/main/java/org/elasticsearch/env/ShardLock.java
    symbols: [ShardLock, close, closeInternal, compareAndSet, setDetails, getShardId, shardId]
---

# 节点特性和一个「棘轮」：每个来源报一组特性名、汇总时同名异源就抛，然后只能加不能减；以及一个布尔标志说「下一代起就算所有节点都有」

## 先讲个场景

集群里有的节点支持某个能力（比如某种查询语法）、有的不支持。要让客户端知道「现在能不能用」，节点得**公布自己支持哪些特性**——**一个字符串名字的集合**。

**问题一**：这些名字由很多模块各自报——**两个模块报了同一个名字怎么办**？
**问题二**：一个特性若「所有节点都支持了」，以后怎么才能把它从公布列表里删掉？


第三层是「一个特性的名字不该被两个模块同时声称」——**于是合并时要有冲突检测**。

两条要求合起来解释了为什么合并要判重：**名字必须只属于一个来源**。

以及一个「以后不能删」的约定——**它的名字叫棘轮**。

一份清单、一次合并、一道「只能向前」的约定。

**一个「节点特性」的清单要解决两件事**：名字冲突、以及「以后不能删」的约定。
## 一句话职责

`FeatureSpecification` 是一个接口：`getFeatures()` 给一组 `NodeFeature`、`getTestFeatures()` 给一组测试专用的。`FeatureData.createFromSpecifications` 把多个来源的集合合并成 `Map<String, NodeFeature>`，**同名而来源类不同时抛 `IllegalArgumentException`**。`NodeFeature` 是一个 `record(String id, boolean assumedAfterNextCompatibilityBoundary)`。

## 机制是什么

### 合并：一个名字只能有一个「声明方」

```
FeatureSpecification existing = allFeatures.putIfAbsent(f.id(), spec);
if (existing != null && existing.getClass() != spec.getClass()) {
    throw new IllegalArgumentException(
        Strings.format("Duplicate feature - [%s] is declared by both [%s] and [%s]", f.id(), existing, spec));
}
```

**`putIfAbsent` 是关键**：第一次见到这个 id 时它放进映射、返回 `null`；之后每次返回**最先放进去的那个来源**。

**于是「重复」有两种**：

- **同一个来源报了两遍**——`existing.getClass() == spec.getClass()`，**不报**；
- **不同类的来源报了同一个名字**——抛异常，**消息里带名字与两个来源的 `toString`**。

**这条判据是「按来源的类判是否重复」，不是按对象是否相同。** 于是同一个类、不同实例、报了同一个名字——不报。

### 测试特性只在开关打开时并入

```
if (INCLUDE_TEST_FEATURES) {
    specFeatures = new HashSet<>(specFeatures);
    specFeatures.addAll(spec.getTestFeatures());
}
```

**`INCLUDE_TEST_FEATURES` 是一个静态常量**，取自系统属性 `tests.testfeatures.enabled` 是否等于 `"true"`。

**注意 `new HashSet<>(specFeatures)`**：它把那个集合拷一份——**因为 `addAll` 会改集合，而 `specFeatures` 可能是不可变集合（`getFeatures` 默认返回 `Set.of()`）**。这条「先拷再改」是给「上游可能返回不可变集合」留的安全。

**而那个静态块**：开关开着时打一条警告「Test features are enabled. This should ONLY be used in automated tests.」——**在类加载时打一次**。

<figure class="wiki-viz" data-viz="elasticsearch-f48-feature-consolidation" data-kind="flow-chart" data-title="特性清单：从多个来源合并成一个表"></figure>

<figure class="wiki-viz" data-viz="elasticsearch-f48-assumed-boundary-flag" data-kind="matrix-grid" data-title="一个布尔标志说「下一代起假定有」"></figure>

### 棘轮：只能加、不能减

`FeatureSpecification` 的文档把「棘轮」讲得很清楚（本页转述）：

1. 特性作为节点信息的一部分在集群状态里公布；
2. 代码可以检查「集群里所有节点是否都支持某个特性」；
3. **一旦都支持了，之后想加入的节点必须也支持**——这就是那个「棘轮」；
4. **唯一能移除特性的时机是某个兼容性边界**（通常是一次新的大版本）；
5. 在大版本之前的最后一个次版本里，用 `assumedAfterNextCompatibilityBoundary()` 这个标志标上它；然后在新大版本里把它与相关条件删掉。

**这条约束的前提**（文档里那句）：「a new major version can only form a cluster with the highest minor of the previous major」——**新大版本只能与上一大版本的最高次版本组集群**。于是「上一大版本最高次版本里已有的特性」在新大版本里可以假定「总在」。

### `NodeFeature` 是一个带默认构造的 record

```
public record NodeFeature(String id, boolean assumedAfterNextCompatibilityBoundary) {
    public NodeFeature {
        Objects.requireNonNull(id);
    }
    public NodeFeature(String id) {
        this(id, false);
    }
}
```

**紧凑构造器里的 `requireNonNull(id)`** 保证 id 不为空；**第二个构造器**给「不写那个标志」的调用方一个默认 `false`。

**「紧凑构造器」是 record 的一个语法**：它不写参数列表，参数从 record 的声明里取。


### 为什么是「按类」判重、不是按对象

`existing.getClass() != spec.getClass()` 这句拿的是两个对象的**类**——**不是 `equals`、不是 `==`**。

**于是「同一个来源类被实例化两次」不会触发报错**：两次出现的那个 `foo` 由同一个类声明，视为同一件事。**而「两个不同的类都声明了 `foo`」才是真正的冲突**——因为一个特性只能属于一个声明方。

### 那张 `allFeatures` 表只在循环里活着

`allFeatures` 这个名字说明它是「全部声明过的特性」——**循环结束后只有 `nodeFeatures` 被带走**。`allFeatures` 的用途只是**让 `putIfAbsent` 有地方查**、同时让冲突消息里能拿到 `existing` 那个来源。

**这条「用完就丢」意味着这张表不是数据、只是一个查重用的草稿。**

`FeatureSpecification` 的测试特性方法叫 `getTestFeatures`——**两个方法成对，只有开关打开才用第二个**。

`FeatureData` 的文档一句「grouping them together for the consumption of FeatureService」——**说明这个汇总是给那个服务用的**。
## 数据结构长什么样

### 一个大表与一个只读包装

```
private final Map<String, NodeFeature> nodeFeatures;
...
return new FeatureData(Map.copyOf(nodeFeatures));
```

**`FeatureData` 持一个 `Map<String, NodeFeature>`**，构造器是 `private`——**只能经 `createFromSpecifications` 造**。

**`Map.copyOf` 返回一个不可变副本**——于是**返回之后没人能改这张表**。`getNodeFeatures()` 给的就是它。

**这条「只有工厂能造、造出来的表不可变」是这个类的全部形状。**

### `FeatureData` 里那个 `allFeatures` 与 `nodeFeatures` 两张表

```
Map<String, FeatureSpecification> allFeatures = new HashMap<>();
Map<String, NodeFeature> nodeFeatures = new HashMap<>();
```

**一张记「名字到来源」、一张记「名字到特性」**。**前者只用于判重、后者才是输出。** 于是「同一个名字重复检」停下来时用的那张表与输出的那张表是两张。

**这张 `allFeatures` 循环结束后被丢掉**——只有 `nodeFeatures` 被 `Map.copyOf` 包了出去。

### 默认方法让接口的子类只需写「我有什么」

`FeatureSpecification` 两个方法都有默认实现、各返回 `Set.of()`。**于是「一个模块有不有特性」都可以只写它关心的那一个方法**。

**文档里那条注记**：这些 `FeatureSpecification` 是经 service provider 加载的，**而测试还没完全模块化**——所以新加的规格也要注册到 `META-INF/services/org.elasticsearch.features.FeatureSpecification` 里，**测试里才看得到它**。


`FeatureData` 这个类的名字里「Data」——**它是一份数据、不是服务**（服务在 `FeatureService`）。

`FeatureData` 里只有**一个实例字段**（那张表）与两个静态的东西——**它本身很轻**。

`NodeFeature` 是两个组件的 record——**`id` 与那个布尔标志**。

`FeatureSpecification` 是一个接口、没有字段——**两个默认方法就是它的全部**。

而 `FeatureData` 的字段那张 `nodeFeatures` 是 `final`——**构造后就不再换**。

`ShardLock` 里还有 `getShardId`——**一个 `final` 的访问器**。

### 这个类与那三个类型的角色分工

`FeatureSpecification` 是「一个来源能说什么」的接口；`NodeFeature` 是「一个特性是什么」的值；`FeatureData` 是「一张整理好的表」。**三个类型各有各的角色、互不重叠。**

**而那张表之外还有两个不在这几个文件里的类型**——`FeatureService`（用它做事）与 `NodeFeature` 的集合。**本页只写前三者。**

以及 `ShardLock` 的 `AtomicBoolean` 初值为 `false`——**第一次 `close` 才翻成真**。

这三个类型的名字就可以看出分工。

而那个记录里的那句「Must be unique in the node」写进了 javadoc 的参数说明里。

**`FeatureData` 那张表就是这些记录按名字索引的结果**；而 `NodeFeature` 自己只有两个组件——名字与那个标志。

**`FeatureSpecification` 有「两种特性」：常规的与测试的**；后者默认不在表里。

**两个集合都是 `Set<NodeFeature>`**——集合的去重按 `equals`：对 record、两条：`id` 与那个标志相同才算同一元素。

### 那个 `record` 的比较与哈希是自动的

`NodeFeature` 是 `record`——**它的 `equals`/`hashCode`/`toString` 由编译器生成、按两个组件来算**。**这条与「用 `Set` 去重」配合：同一个 id、同一个标志 → 视作同一个元素。**
## 怎么实现的

### `ShardLock` 的 `close` 是幂等的

`ShardLock`（`env` 包里）那个抽象类用到了另一套「只能一次」的做法：

```
public final void close() {
    if (this.closed.compareAndSet(false, true)) { closeInternal(); }
}
```

**`compareAndSet(false, true)`**——只有从「没关过」变成「关过」的那一次才调 `closeInternal()`。**于是重复 `close()` 不会重复释放。**

**两个 `final`**（`close` 与 `getShardId`）——于是子类不能改这两个方法的行为。**而 `closeInternal` 是 `protected abstract`**，子类只填它。

**那个 `AtomicBoolean closed`** 初值 `false`（`new AtomicBoolean(false)`），由构造器之外的逻辑修改。

### 一个可覆写的 `setDetails`

```
public void setDetails(String details) {}
```

**它有一个空实现**——子类可以覆写它来「更新持有者的描述」，而默认什么也不做。**这条「空默认」让大多数子类不必操心它**。


`ShardLock` 那个空实现的 `setDetails` 还有一个用处：**`toString` 只打 `shardId`**——`setDetails` 给的描述不在这里打。

`ShardLock` 的 `toString` 只给 `ShardLock{shardId=...}`——**一个给诊断用的字符串**。

`ShardLock` 里 `getShardId` 与 `close` 都带 `final`——**子类不能改它们**。
## 一次操作里数据怎么变

设三个来源：A 报 `{foo, bar}`，B 报 `{baz}`，C 报 `{foo}`（与 A 的 `foo` 同名，但 C 是另一个类）。

循环 A：`foo` 与 `bar` 各 `putIfAbsent` 成功、表 A 为来源。循环 B：`baz` 成功。循环 C：`foo` 的 `putIfAbsent` 返回 A → `existing.getClass() != C.getClass()` → **抛异常**，消息是「Duplicate feature - [foo] is declared by both [A 的 toString] and [C 的 toString]」。

若 C 与 A 是同一个类（不同实例）：返回 A、`existing.getClass() == C.getClass()` → **不报**。

一个特性若设了那个标志为 `true`：它的 `NodeFeature` 的 `assumedAfterNextCompatibilityBoundary()` 返回真——**于是「下一代起假定所有节点都有它」**。

若测试开关开着：`specFeatures` 先被拷成 `HashSet`、再并入 `getTestFeatures()`。**于是测试特性也进了那张表。** 类加载时还打了一条警告。


第八条是「一个来源的 `getFeatures()` 返回不可变集合」：`INCLUDE_TEST_FEATURES` 为假时**不拷贝、不 `addAll`**，直接遍历它 —— **遍历不可变集合没问题**。**只有开关为真才拷**。

第九条是「`getTestFeatures()` 返回空集」：并入后集合不变——**默认实现就是 `Set.of()`**。

第十条是「特性的 id 是空串」：`NodeFeature` 的紧凑构造器 `requireNonNull(id)` 只挡 `null`、不挡空串——**空串是合法 id**。

第十一条是「`specs` 是空列表」：循环一次不进、`nodeFeatures` 空 → 返回一张空表。**一个什么特性都没有的节点也是合法的。**

第十二条是「同一个来源对象被列了两次」：两次的 `spec.getClass()` 相同 → 不报，`nodeFeatures.put` 覆盖同一个值。**去了重、结果是同一个。**

第十三条是「两个特性名字相同、标志一个真一个假」：它们各来自不同类 → 抛异常。**标志不同并不能让它们算两个特性。**

第十四条是「`spec` 是 `null`」：`spec.getFeatures()` 会抛 `NullPointerException`——**这里没有判空**。

第十五条是「一个来源里同名两次、同一个对象两次」：`getFeatures()` 是集合 → 同名在集合里不可能存两次。**集合本身就去重。**

第十六条是「同一个特性名、同一个来源、又被列了一次」：两次都是那个类 → 不报。**这里「列一次」与「列两次」结果一样。**

第十七条是「`FeatureData` 被 `new` 了两次」：两张表各自独立——**因为它们各自 `Map.copyOf` 出来的。**

第十八条是「`nodeFeatures.put(f.id(), f)` 覆盖了之前那一条」：**若同名同源、后一个 `NodeFeature` 的标志不同，后一个生效**。
## 关键取舍

- **合并时只按「来源的类」判重。** 同源多报不报；代价是同名明明来自两个不同对象也不报。
- **错误消息带两个来源的 `toString`。** 好定位；代价是 `toString` 若冗长、消息也长。
- **`Map.copyOf` 包成不可变。** 返回之后没人能改；代价是每次造表要拷一次。
- **构造器 `private`。** 只能经工厂造；代价是测试里想手造一张表要另开路径。
- **测试特性靠系统属性开关。** 不必改代码；代价是「开了它」只有一条警告提示。
- **`addAll` 前先拷贝集合。** 兼容不可变集合；代价是多一次拷贝。
- **`NodeFeature` 用 record 并带第二个构造器。** 短名调用方便；代价是两个构造路径。
- **`ShardLock.close` 用 CAS 幂等。** 重复关安全；代价是一个原子布尔的开销。


八条取舍的共同背景是**这是一份「节点能力清单」**：它要被合并、被同步、还要跨版本演进。于是「不可变」「按类判重」「一个代表未来版本的标志」都围绕这个用途。

还有一个值得说的取舍：**`FeatureData` 没有 `equals`/`hashCode`**——它是一张表的包装、不是值对象。

再看那个静态警告：只在开关打开时打——**它只在类加载那一刻出现一次**。
## 边界与常见误解

- **同名但同源不报错。** 只有来源的类不同才抛。
- **`getNodeFeatures()` 给的是不可变映射。** 试图改它会抛。
- **`FeatureData` 的构造器是私有的。** 只能经 `createFromSpecifications`。
- **测试特性默认不在表里。** 要把系统属性设成 `"true"`。
- **`assumedAfterNextCompatibilityBoundary` 是「下一代起假定有」。** 不是「没有」。
- **`ShardLock.close` 幂等。** 重复调用不会重复释放。
- **`setDetails` 默认是空的。** 子类不覆写就没有效果。

- **`id` 只查 `null`、不查空串。** 空串合法。
- **开关为假时不拷贝集合。** 直接遍历原集合。
- **空列表合法。** 返回空表。
- **同一来源列两次不报。** 按类判。
- **名字相同、标志不同仍算重复。** 判据只看名字与来源类。
- **`spec` 为 `null` 会 NPE。** 没有判空。
- **来源内部去重靠集合。** 一个集合放不出同名的两个同对象。
- **同名同源列两次结果一样。** `nodeFeatures.put` 覆盖同一个值。
- **`FeatureData` 没有 `equals`。** 它是包装不是值对象。
- **静态警告只在类加载时打一次。** 开关打开后不会再打。
- **同名同源的后一个覆盖前一个。** 若标志不同、以后一个为准。
- **`FeatureData`、`NodeFeature`、`FeatureSpecification` 三者角色不同。** 值、规格、表。
- **`FeatureSpecification` 的两个方法都有默认实现。** 都返回空集。
- **`NodeFeature` 的第二个构造器把标志设成 `false`。** 不写就是假。
## 源码落点

- [`FeatureData` 的静态开关与静态块](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/features/FeatureData.java#L30-L39)：`INCLUDE_TEST_FEATURES` 取自系统属性、`static { if (...) Log.warn(...) }`。
- [`createFromSpecifications` 的合并与判重](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/features/FeatureData.java#L44-L62)：`new HashSet<>(specFeatures)` 加 `addAll`、`putIfAbsent` 的返回值、`existing.getClass() != spec.getClass()` 抛异常的那段消息。
- [返回不可变的 `Map.copyOf`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/features/FeatureData.java#L64-L70)：`return new FeatureData(Map.copyOf(nodeFeatures));` 与 `getNodeFeatures()`。
- [`NodeFeature` 的 record 与两个构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/features/NodeFeature.java#L22-L31)：`record NodeFeature(String id, boolean assumedAfterNextCompatibilityBoundary)`、紧凑构造器的 `requireNonNull(id)`、`this(id, false)`。
- [`FeatureSpecification` 的接口与棘轮文档](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/features/FeatureSpecification.java#L19-L51)：五段「feature ratchet」说明、两个默认方法与 `Set.of()`、那条 `META-INF/services/...` 注记。
- [`ShardLock` 的幂等 `close`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/env/ShardLock.java#L36-L45)：`AtomicBoolean closed`、`compareAndSet(false, true)`、`protected abstract void closeInternal()`、`setDetails` 空实现。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/features/` 与 `env/ShardLock.java`，本页所有符号的出处。
- [Java API 文档（Map）](https://docs.oracle.com/en/java/javase/17/docs/api/java.base/java/util/Map.html)：本页只用它确认「`copyOf` 返回一个不可修改的副本」这条语义。

## 与主核 / AI 的关系

这是「一个节点公布自己会什么」的一组做法：多来源合并、同名异源就抛、表不可变、带一个「下一代起算有」的标志，以及那种叫「棘轮」的版本约定。需要记住的三条边界是——同名但同源不报错、不可变映射不能再改、以及那个标志的含义是「假定有」而不是「没有」。把第一条当成「重复就报错」，会在同一个来源反复声明时得到一个不该有的异常。
