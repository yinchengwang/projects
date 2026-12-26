---
project: solr
feature: marker-interfaces-and-metric-tiers
title: "空接口承载语义：字段类型的两层标记、指标的三层泛型，以及插件接口如何只靠签名约束实现者"
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/schema/NumericValueFieldType.java
    symbols: [NumericValueFieldType]
  - path: solr/core/src/java/org/apache/solr/schema/IntValueFieldType.java
    symbols: [IntValueFieldType]
  - path: solr/core/src/java/org/apache/solr/schema/DoubleValueFieldType.java
    symbols: [DoubleValueFieldType]
  - path: solr/core/src/java/org/apache/solr/cluster/placement/Metric.java
    symbols: [Metric, getName, getInternalName, convert, getLabelKey, getLabelValue, hasLabels]
  - path: solr/core/src/java/org/apache/solr/cluster/placement/NodeMetric.java
    symbols: [NodeMetric]
  - path: solr/core/src/java/org/apache/solr/cluster/placement/ReplicaMetric.java
    symbols: [ReplicaMetric]
  - path: solr/core/src/java/org/apache/solr/cluster/placement/ModificationRequest.java
    symbols: [ModificationRequest, getCollection]
  - path: solr/core/src/java/org/apache/solr/cluster/placement/DeleteShardsRequest.java
    symbols: [DeleteShardsRequest, getShardNames]
  - path: solr/core/src/java/org/apache/solr/cluster/placement/BalancePlanFactory.java
    symbols: [BalancePlanFactory, createBalancePlan]
  - path: solr/core/src/java/org/apache/solr/cluster/placement/Metric.java
    symbols: [Metric]
---

# 空接口承载语义：字段类型的两层标记、指标的三层泛型，以及插件接口如何只靠签名约束实现者

## 先讲个场景

插件化的系统里有一类需求：**某些类型本身不提供任何能力，只用来表明「它属于某个集合」。** 比如「这个字段类型是数值型的」——调用方需要能一问，然后分流到数值处理路径；而这个「是数值型」不需要任何方法来实现。

另一种需求正好相反：**指标接口必须携带一个类型参数**，因为「换算成什么类型」是它的一部分定义。

Solr 的这两个包分别展示了这两类接口的典型形态，而它们加起来的代码量几乎为零。


第三种需求是「插件只提方案、框架来校验」。平衡副本的插件不适合直接下发迁移指令——因为一次迁移会牵动集合的分片分布、副本数与节点容量。于是接口给的是「一张副本到节点的映射」，而框架保留是否采纳的权力。

这三类需求分别对应本页的三组文件：纯标记、带泛型的协议、以及提案式工厂。它们的共同点是**接口本身很小，含义大多写在注释里**。
## 一句话职责

`schema` 包里的 `NumericValueFieldType` 是一个**完全空的接口**，`IntValueFieldType` 与 `DoubleValueFieldType` 各自只继承它、什么都不声明——三层标记表达「大类」与「小类」。`cluster.placement` 包里的 `Metric<T>` 带泛型与三个抽象方法、两个默认方法，而 `NodeMetric<T>` 与 `ReplicaMetric<T>` 只继承它、什么都不声明——用**同一种「空子接口」手法**区分「节点级」与「副本级」。

## 机制是什么

### 空接口的全部价值在「可判断」

`NumericValueFieldType` 的源码只有一行声明与一句注释：

```
/** Marker interface for numeric-valued field types. */
public interface NumericValueFieldType {}
```

它没有任何方法。于是实现方「实现它」的成本为零，而使用方获得了一个**可在运行期或编译期判断的分组**。这是 Java 里做「我们这一组类型」的标准做法，之所以需要它，是因为 Java 的类型系统没有「作为集合的接口」这种表达——只能靠 `interface` 承载。

`IntValueFieldType extends NumericValueFieldType` 与 `DoubleValueFieldType extends NumericValueFieldType` 同样只有一行。**两层标记的意义是：判断可以粗也可以细。** 「是不是数值型」问第一层，「是不是双精度型」问第二层；实现方只写 `implements DoubleValueFieldType`，就自动同时满足两条。

对比替代方案：用一个 `enum` 字段区分。那样每个类型要记得填这个字段，而且**编译期无法检查**——写错时不报错，只在运行期走错分支。标记接口的层次则把这条关系交给 `extends` 表达，编译器保证它成立。

<figure class="wiki-viz" data-viz="solr-f30-marker-interface-tiers" data-kind="layer-graph" data-title="标记接口的两层继承"></figure>

### `Metric<T>`：泛型 + 三个抽象 + 三个默认

与空接口相反，`Metric<T>` 的内容很实：

| 成员 | 形态 | 作用 |
|---|---|---|
| `getName()` | 抽象，返回 `String` | 短名，插件侧使用 |
| `getInternalName()` | 抽象，返回 `String` | 对应的内部指标名 |
| `convert(Object)` | 抽象，返回 `T` | 把原始值换算成 `T` |
| `getLabelKey()` | **默认返回 `null`** | 标签键，可选 |
| `getLabelValue()` | **默认返回 `null`** | 标签值，可选 |
| `hasLabels()` | **默认**判断两者都非空 | 是否有标签过滤 |

**三个抽象方法是「每个指标都必须回答的问题」，三个默认方法是「可以不管的可选项」。** 这条划分让实现方不必为「我没有标签」这件事写空实现。

`hasLabels()` 的实现是 `getLabelKey() != null && getLabelValue() != null`——它**不调用者传入任何东西**，只读另外两个默认方法。于是子类若覆写了 key 或 value，`hasLabels` 自动跟着变；这条「派生默认值」的写法避免了在两个方法里各写一遍判断。

`convert(Object value)` 的参数类型是 `Object` 而不是泛型参数——**因为原始值的类型本来就由实现方决定**（有的指标是计数、有的是毫秒、有的是字符串）。返回 `T` 则是统一的。

注意注释里有一句「This may involve changing raw value type or units.」——**换算同时承担了「换类型」与「换单位」两件事**。把两者合一是有意的：对指标来说，「把毫秒换成秒」与「把整数换成浮点」在下游是同一个动作。

<figure class="wiki-viz" data-viz="solr-f30-metric-convert-labels" data-kind="matrix-grid" data-title="三个抽象、三个默认与一次派生判断"></figure>

### 两个层级的空子接口

```
public interface NodeMetric<T> extends Metric<T> {}
public interface ReplicaMetric<T> extends Metric<T> {}
```

这两个接口的源码加起来不到十行，且都只有一句 Javadoc 与一行声明。**它们与 `schema` 包里那两个空子接口是同一个手法**：用继承关系表达「这个指标属于哪个层级」。

区别在于这里保留了泛型参数。**空子接口不一定要丢掉类型参数**——`NodeMetric<T>` 转发 `<T>` 给 `Metric<T>`，于是「节点级指标」这件事与「换算出什么类型」这两条信息都被保住。


把三类需求并排放，可以看到同一个权衡：**接口越小，语义越多落在注释里**。纯标记接口的语义完全在注释里；`Metric` 的语义一半在签名、一半在注释（比如「框架会校验」那条根本不在签名上）；提案式工厂则几乎全靠注释。

还有一条值得记的：这几个接口都没有提供任何工厂或默认实现类。**构建成本被完全交给实现方**。对标记接口这无所谓（本来就无需构建），但对 `Metric` 就意味着一份样板代码要重复写。这是一个有意的取舍：不给默认实现，就不必为默认实现的行为负责。
## 数据结构长什么样

### 三个包各自的接口族

| 包 | 接口 | 是否有成员 | 用途 |
|---|---|---|---|
| `schema` | `NumericValueFieldType` | 无 | 数值型字段类型的大类标记 |
| `schema` | `IntValueFieldType` | 无 | 整数型字段类型的细类标记 |
| `schema` | `DoubleValueFieldType` | 无 | 双精度型字段类型的细类标记 |
| `cluster.placement` | `Metric<T>` | 3 抽象 + 3 默认 | 指标的定义 |
| `cluster.placement` | `NodeMetric<T>` | 无 | 节点级指标的标记 |
| `cluster.placement` | `ReplicaMetric<T>` | 无 | 副本级指标的标记 |

**六个接口没有一个带实现代码**（`Metric` 的三个默认方法除外，它们各只有一行）。这正是这批文件的共同特征：**它们定义的是协议，不是行为**。

### 请求族的层层加码

`ModificationRequest` 只有一个 `getCollection()`。`DeleteShardsRequest extends ModificationRequest` 在此之上加 `getShardNames(): Set<String>`。同目录还有 `DeleteReplicasRequest`、`DeleteCollectionRequest` 等同类。

**这个族的形状是「一个必须有的字段在最上层，具体请求各自加自己的参数」。** 于是「所有修改请求都要说明改哪个集合」这条约束写在根部，子接口不必重复。

<figure class="wiki-viz" data-viz="solr-f30-request-family-narrowing" data-kind="flow-chart" data-title="请求族的层层加码与工厂的单一出口"></figure>


### 为什么把「短名」与「内部名」分成两个方法

`getName()` 给的是**插件侧使用的符号名**，`getInternalName()` 给的是**该指标在 Solr 内部注册表里的名字**。两者必须分开，因为一个内部指标可能被多个插件以不同符号名引用。

若只留一个名字，改名就要动插件配置；两者分开后，内部改名不影响外部契约。代价是每个实现方都要维护一对名字。

### 标签两个方法为什么不做成一个

`getLabelKey()` 与 `getLabelValue()` 分别返回两个字符串，而不是返回一个键值对。这条形态让「没有标签」可以用两个 `null` 表达，也让 `hasLabels()` 能写成两个非空判断。

若返回一个 `Map` 或一个键值对对象，就需要为「无标签」再造一个空值形态，并且每个实现方都要记得返回它。**拆成两个可空字符串，是让默认值 `null` 自然承担「没有」这件事。**

`PlacementPluginConfig` 与 `AttributeValues` 是这族接口的另外两块拼图：前者承载插件配置、后者承载属性值类型，但两者都比 `Metric` 薄得多。**一层薄于一层，是这类「由配置驱动」的插件族的常见形状**。

`DeleteShardsRequest` 与 `DeleteReplicasRequest` 的差别只在于「按分片名」还是「按副本本身」——**同一个删除动作有两种寻址方式**，于是父接口只声明「改哪个集合」，子接口各自补上寻址参数。

这一族的层级深度都不超过三层：根接口加一到两个子接口，没有更细的分支——**再往下就该用组合而不是继承了**，因为「既是节点级又是副本级」这种情形不存在，而更深的分层会让实现方无从判断该挑哪一支。
## 怎么实现的

### `BalancePlanFactory` 只有一条方法，却带着三句约束

`BalancePlanFactory` 的 Javadoc 写得比代码重要得多：

- 「允许插件创建 `BalancePlan` 告诉 Solr 层在读完 `BalanceRequest` 之后怎么平衡副本」；
- 「**Solr 层可以（并且会）检查 `BalancePlan` 是否符合 `BalanceRequest`**（若不符合，请求的操作会失败）」；
- 唯一方法 `createBalancePlan(BalanceRequest request, Map<Replica, Node> replicaMovements)`。

**「Solr 层会检查」这一句是关键。** 它说明这个接口不是一个「你说什么就执行什么」的命令通道，而是一个**提案通道**：插件提出方案，框架有权拒绝。这条语义只写在注释里，**类型系统完全表达不出来**——一个 `BalancePlan` 是否合法，只有比较它与其对应的 `BalanceRequest` 才知道。

方法参数里的 `Map<Replica, Node>` 把「哪份副本要挪到哪个节点」直接写成映射，**而不是让插件自己拼一串迁移指令**。这降低了插件表达意图的成本，也让框架更容易校验。

<figure class="wiki-viz" data-viz="solr-f30-signature-and-codec-hooks" data-kind="state-diff" data-title="另外两个抽象钩子：签名与编码工厂"></figure>

### 另外两个抽象基类也是「只留钩子」

同仓还有 `update.processor.Signature` 与 `core.CodecFactory`，都是抽象类但几乎不含代码：

`Signature` 有一个**空体的 `init(SolrParams)`** 与两个抽象方法 `add(String content)` 与 `getSignature()`。空体 `init` 与 `Metric` 的默认方法是同一思路——**提供可选覆写点**，不覆写就什么都不做。

`CodecFactory` 继承 `NamedListInitializedPlugin` 并声明 `getCodec(): Codec`。**它的 `init` 不是自己声明的，而是从父接口继承的**——于是初始化参数的解析由框架统一处理，工厂只负责交出 codec。

这两个与 `Metric` 放在一起看，可以看出这个仓在插件接口上的一致取向：**能不给方法就不给，能给默认实现就给它一行**。


这一页引用的九个文件里，最长的是 `Metric`（含 Javadoc 五十余行），其余都在二十行上下。**代码量与语义量在这里是脱钩的**——把「框架会校验」「换算可能失败时行为未约定」这些事说清楚，需要的字比写出接口多得多。
## 一次操作里数据怎么变

设某个字段类型实现 `DoubleValueFieldType`。判断「它是不是数值型」：`instanceof NumericValueFieldType` 为真。判断「它是不是双精度型」：`instanceof DoubleValueFieldType` 为真。**两条判断共享同一次继承关系**，实现方只写了一次 `implements`。

再设某个指标实现 `NodeMetric<Long>` 并覆写 `getName()`、`getInternalName()`、`convert(...)` 三个方法、不覆写标签相关的三个。此时 `hasLabels()` 走默认实现，`getLabelKey()` 与 `getLabelValue()` 都返回 `null`，于是 `null != null && null != null` 为假——**「没有标签」这个状态不需要实现方声明**。

若这个指标覆写了 `getLabelKey()` 返回 `"core"` 却没有覆写 `getLabelValue()`，`hasLabels()` 返回假。**「一半有标签」被当作「没有标签」处理**，这是一条明确的容错约定：只有 key 与 value 都给了才算带标签。

再看副本级：某指标实现 `ReplicaMetric<Double>`。它满足 `Metric<Double>`，但与 `NodeMetric<Double>` **没有关系**——两条继承链平行。于是「这个指标能不能用在节点上」是一条可在编译期检查的约束，而不是运行期的字符串判断。

最后看 `BalancePlanFactory` 的一次调用：插件返回一个 `BalancePlan`，Solr 层拿它与其对应的 `BalanceRequest` 比对。若插件把某副本挪到了一个并未在请求中出现的节点，比对失败、操作失败。**这条失败不是异常类型或返回值能表达的**——它是两个对象之间的语义不一致。


第六个场景是「换算失败」：`convert(Object value)` 的参数是 `Object`，若实现方收到一个它不认识的类型，唯一能做的就是抛异常或返回兜底值。**接口没有约定这两种做法中的哪一种**，注释也没写。于是「换算失败」这件事在各实现之间可能不一致，调用方只能按着具体实现来判断。

这是一条真实存在的空白：`Metric` 把「原始值是什么类型」完全交给了实现方，接口层面无从校验。

第七个场景是「插件返回的映射为空」：`createBalancePlan(request, replicaMovements)` 收到一个空映射，于是产出的计划不挪动任何副本。**这在语义上是合法的**——「已平衡、无需动作」就是空计划。接口不禁止它，框架校验也不会因此拒绝。
## 关键取舍

- **空接口表达分组。** 编译期可检查；代价是语法上没有内容，只能靠注释说明用途。
- **两层标记而非一层。** 粗判与细判都能问；代价是多一层继承关系要维护。
- **`Metric` 的六个方法分三类。** 必答与可选分开；代价是接口看起来比实际需要「厚」。
- **`hasLabels` 由另外两个默认方法派生。** 覆写即生效；代价是「只给一半标签」被当作无标签。
- **插件接口只声明签名，语义靠注释。** 类型系统不表达「框架会校验」；代价是这条约束只能靠文档传递。


这五条取舍的共同背景是**插件接口的稳定性要求**：一旦发布，改动会破坏第三方实现。于是「少给方法、多给注释」反而成了更稳妥的策略——注释改了不算破坏契约，方法签名改了算。
## 边界与常见误解

- **空接口的价值是「可以被判断」，不是「可以做点什么」。** 它没有任何方法。
- **`hasLabels` 要求 key 与 value 都非空。** 只覆写其中一个视为没有标签。
- **`convert` 同时换类型与换单位。** 参数是 `Object`，返回是 `T`。
- **`NodeMetric` 与 `ReplicaMetric` 是平行的两条链。** 一个是实现关系而非包含关系。
- **`BalancePlanFactory` 的产物会被框架校验。** 这条语义只在注释里，类型系统不表达。
- **`Signature` 的 `init` 是空体。** 不覆写就什么都不做，与 `Metric` 的默认方法同一思路。

- **`convert` 失败时的行为未被约定。** 抛异常还是返回兜底值由实现方决定。
- **短名与内部名必须分开维护。** 内部指标改名不影响外部契约，但实现方要记住一对名字。
- **两个标签方法拆开是为了让 `null` 表达「没有」。** 合成一个对象就要另造空值形态。
- **空迁移映射是合法提案。** 「无需动作」也是一种平衡方案。
- **`Metric` 不提供任何默认实现类。** 每个实现方要自己写三个抽象方法。
- **这族接口整体极薄。** 最长的一份也只在五十行上下。
- **删除请求有两种寻址方式。** 按分片名与按副本本身各一个子接口，父接口只管集合。
## 源码落点

- [数值型标记](</D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/schema/NumericValueFieldType.java#L18-L21>)：`public interface NumericValueFieldType {}` 与那句「Marker interface for numeric-valued field types」。
- [两个细类标记](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/schema/DoubleValueFieldType.java#L18-L21)：`extends NumericValueFieldType` 且不声明任何方法。
- [指标接口的六个方法](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/cluster/placement/Metric.java#L13-L57)：三个抽象方法、三个默认方法、`hasLabels` 的派生判断与 `convert` 的 `Object` 参数。
- [两个层级的空子接口](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/cluster/placement/NodeMetric.java#L18-L21)：`NodeMetric<T> extends Metric<T> {}` 与副本级同理的那一行。
- [请求族的最上层](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/cluster/placement/ModificationRequest.java#L18-L24)：`getCollection()` 与子接口 `DeleteShardsRequest` 加的 `getShardNames()`。
- [提案式工厂的三句约束](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/cluster/placement/BalancePlanFactory.java#L15-L35)：注释里「Solr 层会检查 `BalancePlan` 是否符合 `BalanceRequest`」与唯一的 `createBalancePlan`。
- [签名基类的空体 init](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/update/processor/Signature.java#L19-L25)：`public void init(SolrParams nl) {}` 与两个抽象方法。
- [编码工厂的单一出口](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/core/CodecFactory.java#L21-L23)：`implements NamedListInitializedPlugin` 与 `abstract Codec getCodec()`。

## 参考

- [Apache Solr 源码仓库](https://github.com/apache/solr)：`solr/core/src/java/org/apache/solr/schema/` 与 `solr/core/src/java/org/apache/solr/cluster/placement/` 下本页引用的各接口，以及 `update/processor/Signature.java`、`core/CodecFactory.java`。
- [Java 语言规范：接口与继承](https://docs.oracle.com/javase/specs/jls/se17/html/jls-9.html)：本页只用它确认「空接口可以存在且可被 `instanceof` 判断、接口可以带默认方法」这两条语法事实。

## 与主核 / AI 的关系

这是「用类型系统表达分组、用注释表达语义」的一个具体做法：能交给继承关系说的（属于哪个集合）就不写成字段，只能在文档里说的（框架会校验你的提案）就写在 Javadoc。需要记住的三条边界是——空接口本身不提供能力、`hasLabels` 要求 key 与 value 都非空、以及提案式工厂的产物一定会被校验。把第三条忽略而把 `BalancePlan` 当作「已批准的操作」，会把一个被拒的提案当成执行成功的迁移。
