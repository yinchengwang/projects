---
project: elasticsearch
feature: cluster-state-request
title: "Elasticsearch 的 ClusterStateRequest（180 行）：extends LocalClusterStateRequest implements IndicesRequest.Replaceable；五个布尔 routingTable / nodes / metadata / blocks / customs 缺省全 true，还有一个缺省 false 的 multiproject；waitForMetadataVersion 是 Long、setter 拒绝小于 1；all() 与 clear() 都只改这五个布尔与 indices；validate() 恒返回 null；createTask 返回 CancellableTask"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/state/ClusterStateRequest.java
    symbols: [DEFAULT_WAIT_FOR_NODE_TIMEOUT, all, clear, routingTable, nodes, metadata, blocks, indices, IndicesOptions, includeDataStreams, customs, multiproject, waitForTimeout, waitForMetadataVersion, createTask, getDescription, CancellableTask, LocalClusterStateRequest, validate]
---

# Elasticsearch 的 ClusterStateRequest（180 行）

## 先讲个场景

在监控页上点一下「看看集群状态」，或者客户端调 `GET /_cluster/state`，最终落到服务端的是一个 `ClusterStateRequest`。它不问「状态是什么」，而是回答另一个问题：**「这次要看哪几块」**。

默认状态下它什么都不排除：路由表、节点、元数据、块、自定义都取。想省带宽时，调用方可以逐个关掉，也可以直接 `clear()` 全关。`all()` 与 `clear()` 都不碰等待参数——那是另一组与「等多久」有关的字段。

本页读的正是这个请求对象本身：它继承 `LocalClusterStateRequest`（父类里放 `masterNodeTimeout`），实现 `IndicesRequest.Replaceable`，所以也参与索引表达式的展开与改写。

一个实际的例子能说明这个对象在链路里的位置：ClusterStateRequestBuilder 在客户端侧持有它，`all()`、clear()、setNodes(...) 这些方法都只是转调；cluster.state 动作把请求送到处理侧，最终由 TransportClusterStateAction 在本地节点上过滤 ClusterState 后再写回。也就是说，**这个类只负责把「要哪几块、等到哪一版、限定哪些索引」记下来**，真正把过滤做出来的是别处。

还有两个容易记错的点。其一是 indices 的缺省值：它是空数组，语义是「不过滤索引」而不是「一个索引都不取」；想清空索引过滤也是赋回空数组，所以 clear() 里那句 indices = Strings.EMPTY_ARRAY 是在「撤掉过滤」而不是「取零个」。其二是 waitForMetadataVersion 用 Long 而不是 long：
ull 表示「不等」，只要调用过 setter 就一定是至少为 1 的值。

所以读这个类时可以先抓两组东西：五个布尔管「取哪几块」，waitForMetadataVersion 与 waitForTimeout 管「等到什么时候」。至于 indices 与 indicesOptions、includeDataStreams()，它们与索引表达式的展开走在一起，与上面两组不交叉。

## 一句话职责

- 五个布尔开关决定集群状态的哪几块进响应，缺省全 `true`。
- `waitForMetadataVersion`（`Long`）与 `waitForTimeout`（默认一分钟）组成「等到某个元数据版本」的条件参数。
- `indices` 与 `indicesOptions` 限定只取哪些索引；`multiproject` 单独一个缺省 `false` 的开关。
- `all()` / `clear()` 两个批量操作只对五个布尔与 `indices` 生效，其他字段原样不动。

## 机制是什么

### 字段与初值

| 字段 | 类型 | 初值 | 备注 |
|---|---|---|---|
| `routingTable` | `boolean` | `true` | 路由表 |
| `nodes` | `boolean` | `true` | 节点清单 |
| `metadata` | `boolean` | `true` | 元数据 |
| `blocks` | `boolean` | `true` | 块 |
| `customs` | `boolean` | `true` | 自定义部分 |
| `waitForMetadataVersion` | `Long` | `null` | 设了才等 |
| `waitForTimeout` | `TimeValue` | `DEFAULT_WAIT_FOR_NODE_TIMEOUT` | 一分钟 |
| `indices` | `String[]` | `Strings.EMPTY_ARRAY` | 空数组表示不过滤 |
| `indicesOptions` | `IndicesOptions` | `lenientExpandOpen()` | |
| `multiproject` | `boolean` | `false` | 唯一缺省为 false 的布尔 |

这十个字段里只有 `waitForTimeout` 指向常量 `DEFAULT_WAIT_FOR_NODE_TIMEOUT`，其余都是就地字面量或工厂调用。`indices` 与 `indicesOptions` 上带 `@Override`，因为它们是 `IndicesRequest` 接口要求的访问器。

### 五个开关的访问器

每个布尔都有「同名 getter + 同名链式 setter」一对：getter 直接返回字段，setter 赋值后 `return this`。五个 setter 的写法完全相同，没有哪个带校验。

### `all()` 与 `clear()`

两者都返回 `this`，都是六句赋值：`routingTable`、`nodes`、`metadata`、`blocks`、`customs` 五个布尔各自置 `true` 或 `false`，再把 `indices` 置回 `Strings.EMPTY_ARRAY`。它们不改 `waitForMetadataVersion`、`waitForTimeout`、`indicesOptions`、`multiproject`。

### 索引表达式的入口

`ClusterStateRequestBuilder` 提供的入口，对象里实现为三个方法：包级访问器 `indices(...)` 返回 `this`，同一个接口方法重复实现是 `IndicesRequest.Replaceable` 的要求；`indicesOptions(IndicesOptions)` 标了 `final`。`includeDataStreams()` 恒返回 `true`，与 `indicesOptions` 展开数据流的口径一致。

<figure class="wiki-viz" data-viz="elasticsearch-f110-cluster-state-request" data-kind="flow-chart" data-title="Elasticsearch 的 ClusterStateRequest：本地取回（部分）集群状态的请求对象"></figure>

## 数据结构长什么样

### 类型与接口

```java
public class ClusterStateRequest extends LocalClusterStateRequest
        implements IndicesRequest.Replaceable
```

父类 `LocalClusterStateRequest` 提供 `masterNodeTimeout`（以及 `masterTimeout()` 访问器），所以构造器只收一个 `TimeValue masterNodeTimeout` 并交给 `super`。

### 状态字段的三种来源

| 来源 | 字段 |
|---|---|
| 就地字面量或工厂 | 五个布尔、`indices`、`indicesOptions`、`multiproject` |
| 常量引用 | `waitForTimeout`（指向 `DEFAULT_WAIT_FOR_NODE_TIMEOUT`） |
| 父类 | `masterNodeTimeout` |

### 唯一的入口校验

`waitForMetadataVersion(long)` 里有一段判断：值小于 1 就抛 `IllegalArgumentException`，消息是 `provided waitForMetadataVersion should be >= 1, but instead is [...]`。这是整个类唯一一处对入参的拒绝。

### `getDescription` 的拼法

它先写 `cluster state [`，再按字段顺序把处于 `true` 的五项各拼一段（「routing table, 」「nodes, 」…），然后恒拼 `local, `。若设过版本，再拼 `wait for metadata version [N] with timeout [T]`；若 `indices` 非空，拼 `indices [...]`；最后恒拼 `master timeout [T]` 并以 `]` 收尾。

### 字段声明处就地拿到的初值

五个布尔的初值写在同一处：每个都以 `true` 结尾，因为 ClusterStateRequest 默认认为「这次请求想要全部」。相比之下，multiproject 以 `false` 结尾：它表示「按老的多项目结构输出」这个**新行为**，所以必须显式打开；新开一个字段、把旧行为保留为缺省，是 Elasticsearch 给请求类加开关时常见的一种做法。

waitForMetadataVersion 声明为 Long，没有初值语句，因此缺省为 
ull。这个 
ull 与「0」在语义上不同：前者是「不等」，后者是「等到地图为空的版本」——而后者在 setter 里根本到不了赋值这一步。这个区别能解释为什么 getter 返回的是 Long：调用方要先判断 != null 才能读，读写之间没有隐藏的默认版本号。

indices 与 indicesOptions 都标了 @Override。前者返回 Strings.EMPTY_ARRAY 这个共享的零长度数组，后者返回 IndicesOptions.lenientExpandOpen() 这个工厂调用的结果；两者都属于「默认不过滤」。

### 三种访问器的形态

| 形态 | 例子 | 返回 |
|---|---|---|
| 布尔 getter | 
outingTable() | `boolean` |
| 布尔链式 setter | 
outingTable(boolean) | `this` |
| 接口实现 | indices()、indices(String...)、indicesOptions() | 字段或 `this` |
| 只读 getter | includeDataStreams() | 恒 `true` |

### getDescription() 的拼接顺序

描述里五个布尔按字段声明顺序出现：
outing table、`nodes、metadata、`blocks、customs；接着是恒有的 local。之后才是两个条件段：设过 waitForMetadataVersion 时拼 {@code wait for metadata version [N] with timeout [T]}，indices 非空时拼 {@code indices [...]}。最后恒拼 {@code master timeout [T]} 与右方括号。

这个顺序是可以断言的：五个布尔段出现在 local 之前，而两个条件段出现在 local 之后。顺序固定，说明描述字符串只取决于字段取值，没有其他输入。

最后看一眼 multiproject 的声明：它是唯一没有 @Override、也没有在任何批量操作里被碰过的布尔。围绕它只有两个方法：一个返回 `boolean` 的 multiproject() 与一个收 `boolean` 的 multiproject(boolean multiproject)。若把它当成「第六个普通开关」，就会误以为 `all()` 会把它置为 `true`——它不会。

### 这些字段之间没有耦合


`routingTable` 与 `nodes` 互相不做检查；metadata 关掉时 indices 仍可以设；waitForMetadataVersion 与 waitForTimeout 也不互相要求。换句话说，这十个字段是十个独立格子，除了 `all()` 与 clear() 会同时改六个之外，没有哪一处会去读另一个字段来决定自己的值。这个「彼此不耦合」的性质让调用方可以按任意顺序调 setter。

## 怎么实现的

### 构造器与 `validate()`

构造器只有一行 `super(masterNodeTimeout)`；`validate()` 直接 `return null`——默认实现就是「没发现问题」。真正会拒绝的只有 `waitForMetadataVersion` 的 setter。

### 五个布尔开关

五个开关的写法逐字相同：getter 是 `return 字段;`，setter 是 `this.字段 = 参数; return this;`。因为 setter 返回 `this`，调用链可以连着写。

### 两个批量开关

`all()` 把五个布尔都置 `true`；`clear()` 把五个都置 `false`。两者都把 `indices` 设回 `Strings.EMPTY_ARRAY`——`clear()` 里这行的含义是「连索引过滤也撤掉」，不是「取所有索引」。

### 等待参数

`waitForTimeout()` 是简单 getter，`waitForTimeout(TimeValue)` 是链式 setter，都没有校验。`waitForMetadataVersion()` 返回 `Long`，设过就非 `null`；setter 收 `long`，于是「显式设成 0」在进入赋值语句前就被抛掉了。

### `indices`、`indicesOptions`、`includeDataStreams`

`indices()` 返回数组引用本身，`indices(String... indices)` 直接替换 `this.indices`；`indicesOptions()` 返回字段，`indicesOptions(IndicesOptions)` 直接赋新值。`includeDataStreams()` 恒 `true`。

### `createTask`

`createTask` 直接 `return new CancellableTask(id, type, action, getDescription(), parentTaskId, headers)`。描述文本来自 `getDescription()`，所以任务的可见描述就是请求自己的那一句。

### `getDescription`

方法内部先拼开头，五个 `if` 各自追加一段以逗号结尾的文本，再拼 `local`、可选的等待段、可选的索引段、`master timeout` 段。拼接全程用 `StringBuilder.append`，没有中间字符串对象。

### `multiproject`

它只有 getter 与一个收 `boolean` 的 setter，不进 `all()` / `clear()`，也不出现在 `getDescription()` 里。

## 一次操作里数据怎么变

看一次「先清默认值再挑两块」的调用：

1. `new ClusterStateRequest(TimeValue.timeValueSeconds(30))`：五个布尔全是 `true`，`indices` 是空数组。
2. `clear()`：五个布尔变 `false`，`indices` 仍是空数组；`waitForTimeout` 仍是一分钟、`waitForMetadataVersion` 仍 `null`。
3. `metadata(true)`：只有 `metadata` 回到 `true`，其他四个仍 `false`。
4. `indices("logs-*")`：`indices` 换成新数组；`indicesOptions` 仍是 `lenientExpandOpen()`。
5. `validate()` 返回 `null`：这个对象不会因为「一个都没开」而被拒绝。
6. `createTask(...)` 生成的 `CancellableTask`，其 `getDescription()` 会得到 `cluster state [metadata, local, indices [logs-*], master timeout [...] ]` 这一段。

再换一次带等待的调用：先 `waitForMetadataVersion(7)`，再把 `waitForTimeout(TimeValue.timeValueSeconds(10))`，描述里就多出 `wait for metadata version [7] with timeout [10s]`，而其余字段的默认值不受影响。


### 有关联但不在本类的部分

waitForMetadataVersion 最终怎么被消费不在本类里：本类只负责记下这个值并拒绝非法值。DEFAULT_WAIT_FOR_NODE_TIMEOUT 是「等到元数据版本」这条路径的默认超时，它被 waitForTimeout 以常量引用的方式拿到；因此在读代码时，看到 waitForTimeout 的初值是一分钟，就知道不显式设置时调用方最多等多久。

另一个相关点是任务描述。createTask 里 getDescription() 被用来填 CancellableTask 的描述字段，于是「这个请求看哪些块」也能在任务列表里被看见。任务的中止并不等同于请求失效：这个请求对象本身没有取消状态，取消是任务层面的事。

再看一次描述字符串怎么随调用变化。出发点是 `new ClusterStateRequest(TimeValue.timeValueSeconds(30))`：此时 getDescription() 是 cluster state [routing table, nodes, metadata, blocks, customs, local, master timeout [30s]]。调用 clear() 之后，五个布尔段全部消失，只剩 cluster state [local, master timeout [30s]]。再调 metadata(true) 与 indices("logs-*", "metrics-*")，描述变成 cluster state [metadata, local, indices [logs-*, metrics-*], master timeout [30s]]。

把这条序列与字段对照：第 1 步之后五个布尔与 indices 都回到「什么都不取」的状态，但 waitForTimeout 仍是一分钟、indicesOptions 仍是 lenientExpandOpen()、multiproject 仍是`false`；第 2 步只让 metadata 一项复活；第 3 步把 indices 从空数组换成两项的新数组。整条序列只调用了四个方法，其余字段一个都没动。

再看「等到某一版」的调用：waitForMetadataVersion(7) 先被调用，此时 waitForTimeout 仍是一分钟；随后 waitForTimeout(TimeValue.timeValueSeconds(10)) 把它改掉。这两步不改变任何布尔，所以描述里前面的五个段原封不动，只在 local 之后多出 {@code wait for metadata version [7] with timeout [10s]}。若反过来先设超时再设版本，最终描述相同——两者谁先谁后不影响结果，因为 getDescription() 读的是合并后的字段值。

## 关键取舍

- **用五个彼此独立的布尔表达取舍，而不是一个枚举集合。** 好处是每个都能单独开与关；代价是描述字段要先拿到五个布尔才能拼。
- **`multiproject` 缺省为 `false`、五个开关缺省为 `true`。** 前者表示「按老格式输出」，要显式打开；后两者里的 `true` 是「默认都取」的约定。
- **等待参数与 getter/setter 不在 `all()` / `clear()` 的控制面里。** 它们表达的是「等到哪一版」，与「取哪几块」是两层关注点。
- **`validate()` 恒返回 `null`。** 所有拒绝逻辑都收进了 `waitForMetadataVersion` 的 setter，因此 `validate()` 不需要读它。
- **`indices` 的替换语义是直接赋值。** `indices(String...)` 不复制数组；调用方若在构造后继续改这个数组，请求对象看到的是同一个引用。
- **`createTask` 用 `CancellableTask`。** 这种请求被设计成可以被取消，而不是必须等到超时。

## 边界与常见误解

- **以为 `clear()` 会放进所有索引：** 它把 `indices` 也置回 `Strings.EMPTY_ARRAY`，那是「不过滤」的取值；它的作用是让五个布尔全为 `false`。
- **以为 `waitForMetadataVersion` 可以传 0：** setter 在比较时就把 `0` 与负数一起拒掉，只有第一次调用之前的 `null` 表示「不等待」。
- **以为 `validate()` 会检查「五个开关至少开一个」：** 它直接返回 `null`。
- **以为 `includeDataStreams()` 受某个字段控制：** 它恒 `true`。
- **以为 `DEFAULT_WAIT_FOR_NODE_TIMEOUT` 是零：** 它是一分钟。
- **以为 `all()` 会把等待参数也重置：** 它只改六个字段。
- **以为 `waitForTimeout` 的名字是方法参数名：** 字段叫 `waitTimeout`，getter 也按它来。

- **以为 multiproject 和另外五个开关同属一组：** 它不在 `all()` / clear() 里，缺省也是`false`；要打开只能单独调 multiproject(boolean)。
- **以为 indices() 会返回拷贝：** 它把数组引用原样交出去，indices(String...) 也只是把这个引用换成新数组，没有逐元素复制。
- **以为 getDescription() 的结果不随 setter 变化：** 它每次调用都现拼，clear() 之后五个布尔段就全没了；只有在 createTask 里它才会被取一次并交给 CancellableTask。
- **以为给 indices 传空数组等于「什么都不取」：** 空数组在描述里根本不出现（indices.length > 0 才拼那一段），在过滤那边也表示不过滤。
- **以为该类有取消逻辑：** 它没有取消字段；createTask 返回的 CancellableTask 是任务层面的对象，请求对象本身不保存取消状态。
- **以为 waitForTimeout 的缺省是 0：** 它指向 DEFAULT_WAIT_FOR_NODE_TIMEOUT，等于一分钟；显式设一个超时才会改变描述里 with timeout [...] 的值。
- **以为 indicesOptions 的缺省是严格模式：** 初值是 IndicesOptions.lenientExpandOpen()，它的特点是宽松展开与打开语义。
- **以为这几个条件各要一类方法：** 本类的方法只有 getter、setter 与两个批量开关三类，`all()` 与 clear() 是唯一的批量入口。createTask 会真正读一次 getDescription()，而描述字符串是即拼即用的。另一个容易被忽略的细节是 masterTimeout() 来自父类 LocalClusterStateRequest，本类没有它自己的字段，因此修改 master 超时只能走父类的入口。至于 ClusterStateRequest 与 RemoteClusterStateRequest 的分工，本类注释写明自己是「local-only」；远端那份请求是另一个类，不在本页范围内。
- **以为 `validate()` 失败会返回消息字符串：** 它要么返回 
ull，要么在这个类里根本不返回非空——这与其它请求类可能返回消息的做法不同，读调用处时不要按老印象假设。

## 源码落点

- [类声明与字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/ClusterStateRequest.java#L26-L60)：五个布尔与 `waitForMetadataVersion`。
- [`all()` 与 `clear()`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/ClusterStateRequest.java#L61-L85)：对五个布尔与 `indices` 的赋值。
- [`validate()`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/ClusterStateRequest.java#L42-L46)：恒 `null`。
- [`waitForMetadataVersion(long)` 的入口校验](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/ClusterStateRequest.java#L169-L179)：`< 1` 抛异常。
- [`createTask` 与 `getDescription`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/ClusterStateRequest.java#L186-L214)：`CancellableTask` 与逐项拼接。
- [`indicesOptions` 与 `includeDataStreams`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/ClusterStateRequest.java#L125-L150)：`lenientExpandOpen()` 与恒 `true`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/state/ClusterStateRequest.java`，本页全部符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明这个项目本身；没有用它作行为断言。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ClusterStateRequest`：180 行、五个默认全 `true` 的布尔、一个默认 `false` 的 `multiproject`、一个只有 setter 会拒绝的 `waitForMetadataVersion`。需要记住四条边界——**`clear()` 不改等待参数**、**`validate()` 恒 `null`**、**等待参数不在 `all()` 控制面内**、**`indices` 是引用赋值而不是拷贝**。
