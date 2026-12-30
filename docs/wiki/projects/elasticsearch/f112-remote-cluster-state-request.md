---
project: elasticsearch
feature: remote-cluster-state-request
title: "Elasticsearch 的 RemoteClusterStateRequest（232 行）与 TransportRemoteClusterStateAction（62 行）：跨集群取集群状态的远端请求与转发动作；五个布尔、九个流步骤；doExecute 逐项抄成本地 ClusterStateRequest"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/state/RemoteClusterStateRequest.java
    symbols: [RemoteClusterStateRequest, routingTable, nodes, metadata, blocks, customs, waitForMetadataVersion, waitForTimeout, indices, indicesOptions, includeDataStreams, validate, all, clear, writeTo, createTask, getDescription, readStringArray, writeStringArray, DEFAULT_WAIT_FOR_NODE_TIMEOUT, CancellableTask, MasterNodeReadRequest]
  - path: server/src/main/java/org/elasticsearch/action/admin/cluster/state/TransportRemoteClusterStateAction.java
    symbols: [TransportRemoteClusterStateAction, HandledTransportAction, client, doExecute, masterNodeTimeout, MANAGEMENT, ClusterStateAction, ClusterStateRequest, RemoteClusterStateRequest]
---

# Elasticsearch 的 RemoteClusterStateRequest 与 TransportRemoteClusterStateAction

## 先讲个场景

跨集群取一份远端集群状态时，请求要在网络上走一程。这条路上有两个类：`RemoteClusterStateRequest` 是**发给远端的那份请求**，它必须自己能被序列化、带着足够的信息穿过传输层；`TransportRemoteClusterStateAction` 是**远端收到它之后的入口**，它不做任何计算，只是把这份远端请求逐项抄进一个普通的 `ClusterStateRequest`，再让本地那条路去处理。

为什么要分成两份？因为本地那份请求继承的是 `LocalClusterStateRequest`，它是为「本节点」设计的；远端那份继承的却是 `MasterNodeReadRequest`，语义是「一份普通的、要发出去的读请求」。两个类在字段上几乎一一对应，差别藏在继承与几个开关上。


设想一个外部调用：用户在本地集群上发一个跨集群请求，想看另一个集群的节点与元数据。请求被打包成这份远端请求发过去；远端集群收到后，跨集群的缓存它按「这是一份普通的状态请求」来走。
## 一句话职责

- 远端请求：五个布尔开关缺省全 `true`、一个 `Long` 版本、一个超时、两个索引相关字段；流式读写九步对称；`validate()` 返回 `null`，把校验留给本地。
- 转发动作：`doExecute` 里构造本地请求、把远端请求的字段逐项抄过去、再 `client.execute` 调本地动作，handler 直接交给传入的 listener。

## 机制是什么

### 两个类的分工

远端请求类注释写得很直白：它是「a remote-only version of `ClusterStateRequest` that should be used for cross-cluster requests」；`TransportRemoteClusterStateAction` 的注释则是「a remote-only version of `TransportClusterStateAction` … simply exists to handle incoming remote requests and forward them to the local transport action」。**一方负责带着参数过来，一方负责把参数交出去。**

### 远端请求的字段

| 字段 | 类型 | 缺省 |
|---|---|---|
| `routingTable`、`nodes`、`metadata`、`blocks`、`customs` | `boolean` | 全 `true` |
| `waitForMetadataVersion` | `Long` | `null` |
| `waitForTimeout` | `TimeValue` | `ClusterStateRequest.DEFAULT_WAIT_FOR_NODE_TIMEOUT` |
| `indices` | `String[]` | `Strings.EMPTY_ARRAY` |
| `indicesOptions` | `IndicesOptions` | `IndicesOptions.lenientExpandOpen()` |

与本地那份相比，它**没有 `multiproject`**，父类也不同；五个布尔、版本、超时、两个索引字段则一致。

### 流里的九步

`writeTo` 与流式构造器是对称的九步：`super`、五个 `writeBoolean`/`readBoolean`、`writeStringArray`/`readStringArray`、`writeIndicesOptions`/`IndicesOptions.readIndicesOptions`、`writeTimeValue`/`readTimeValue`、`writeOptionalLong`/`readOptionalLong`。读顺序必须与写顺序逐字对应。

### 两个类的拼装动作

`TransportRemoteClusterStateAction` 继承 `HandledTransportAction<RemoteClusterStateRequest, ClusterStateResponse>`，线程池用 `MANAGEMENT` 的 `threadPool.executor`，动作名取 `ClusterStateAction.NAME`。它的 `doExecute` 把 `request` 的十个字段一项项交给 `localRequest`，然后 `client.execute(ClusterStateAction.INSTANCE, localRequest, listener)`。

<figure class="wiki-viz" data-viz="elasticsearch-f112-remote-cluster-state-request" data-kind="flow-chart" data-title="Elasticsearch 的 RemoteClusterStateRequest 与 TransportRemoteClusterStateAction：远端请求的翻译层"></figure>

### 两个类字段的对照

| 远端请求字段 | 本地对应 | 备注 |
|---|---|---|
| `routingTable` | `routingTable` | 同名、同缺省真 |
| `nodes` | `nodes` | 同 |
| `metadata` | `metadata` | 同 |
| `blocks` | `blocks` | 同 |
| `customs` | `customs` | 同 |
| 无 | `multiproject` | 远端没有这个开关 |
| `waitForMetadataVersion` | 同名 | 同为 `Long` |
| `waitForTimeout` | 同名 | 两边缺省引用同一常量 |
| `indices` | 同名 | 空数组为缺省 |
| `indicesOptions` | 同名 | `lenientExpandOpen()` |

### 动作只持有一个字段

`TransportRemoteClusterStateAction` 的实例字段只有 `client` 一个，且是 `private final`；构造器把第四个形参 `Client` 存进去。于是动作实例在多次 `doExecute` 之间没有可变状态，每次都做同一件事：读字段、新建本地请求、再发出去。

## 数据结构长什么样

### 远端请求与本地请求的字段对照

| 远端请求字段 | 本地对应 | 类型 | 缺省 |
|---|---|---|---|
| `routingTable` | `routingTable` | `boolean` | `true` |
| `nodes` | `nodes` | `boolean` | `true` |
| `metadata` | `metadata` | `boolean` | `true` |
| `blocks` | `blocks` | `boolean` | `true` |
| `customs` | `customs` | `boolean` | `true` |
| 无 | `multiproject` | `boolean` | `false` |
| `waitForMetadataVersion` | 同名 | `Long` | `null` |
| `waitForTimeout` | 同名 | `TimeValue` | 一分钟 |
| `indices` | 同名 | `String[]` | 空数组 |
| `indicesOptions` | 同名 | `IndicesOptions` | `lenientExpandOpen()` |

### 两个类各自继承的东西

| 类 | 父类 | 影响 |
|---|---|---|
| `RemoteClusterStateRequest` | `MasterNodeReadRequest` | 带 `masterNodeTimeout`、可直接作跨集群读请求 |
| `ClusterStateRequest` | `LocalClusterStateRequest` | 只在本节点用，带本地专用语义 |

### 动作只持有 client

`TransportRemoteClusterStateAction` 的实例字段只有 `client` 一个，`private final`，在构造器里从形参存进来；其余三个形参（传输服务、线程池、动作过滤器）都交给父类。

### 为什么要把两侧的字段名对照着看

对照表里每一行的两端名字都一样，只有默认值与两侧的类型名不同。这种“同名对照”让 `doExecute` 里的拄写看起来像一个个空转：`localRequest.metadata(request.metadata())` 两边同名，但它们是两个对象上的两个字段。若把两侧的字段修改成不同名，就会在这张表里出现“对不上”的行。

另外，运远端请求的类型部分（`MasterNodeReadRequest`）与本地郣一䮻 不同；两个类的 `validate` 也不同，后者把校验推给前者。因此既不能直接调用一个受传输层使用的类，也不能把本地郣当作可达的类型。

因此真正「为什么”要用两份」的要点是：远端份必须能过一趟传输与反序列化，本地份则要拥有本地才有的语义。两份对上时，就由这张表与 `doExecute` 把名字接起来。

还有一层需要说明：列里“类型”一栏写的是两侧共有的字段类型，但这张表不包含类本身的继承层。`RemoteClusterStateRequest` 没有自己的“项目”字段，也不携带 `multiproject`；好处是字段留尽可能少，坏处是两边字段集合不等，读者需要自己注意那一行“无”。

最后一层：两个类对象生命周期也不同。远端请求仅在“往远端发出”且“远端入口读取”时存在，反序列化完就被 `doExecute` 抄完丢弃；本地请求则进入后续的动作与匷闭官咛狂。因此读代码时把两个类当成“一个在路上、一个在地上”来看，就不会把它们当成两套互相替代的实现了。


### 这两份类不能互相替代

它们字段名相同，但继承链不同：远端那份继承 MasterNodeReadRequest、本地那份继承 LocalClusterStateRequest。所以哪怕字段一模一样，类型上也不兼容，互相传入会编译不过。这也是为什么需要一个 doExecute 专门做搬运：字段对得上不等于类型对得上。

## 怎么实现的

### `validate()` 返回 `null`

代码只写了一句 `return null`，注释是「We defer validation to `ClusterStateRequest`, which will run on the local node」。这解释了为什么远端的 `waitForMetadataVersion(long)` 自己仍要做 `< 1` 检查——它是在 setter 里挡，而不是在 `validate()` 里。

### 流式构造器

`super(in)` → `routingTable = in.readBoolean()` → `nodes` → `metadata` → `blocks` → `customs` → `indices = in.readStringArray()` → `indicesOptions = IndicesOptions.readIndicesOptions(in)` → `waitForTimeout = in.readTimeValue()` → `waitForMetadataVersion = in.readOptionalLong()`。九个赋值都直接指向字段，没有中间对象。

### `writeTo`

先 `super.writeTo(out)`，再按同一顺序写出。两个「可选」的地方是版本号用 `writeOptionalLong`、索引选项用 `writeIndicesOptions`；其余都是直接布尔或时间值。

### `createTask` 与 `getDescription`

`createTask` 造一个 `CancellableTask`，描述取 `getDescription()`。`getDescription` 先拼 `remote cluster state [`，再按字段顺序拼五个布尔段（各自以逗号结尾）、可选的等版本段、非空的索引段，最后恒拼 `master timeout [T]` 与 `]`。

### `doExecute` 的抄写顺序

`new ClusterStateRequest(request.masterNodeTimeout())` 起头，然后按 `routingTable`、`nodes`、`metadata`、`blocks`、`customs` 五个布尔逐个 setter；版本号先判 `!= null`；`waitForTimeout`、`indices`、`indicesOptions` 三个直接抄。最后 `client.execute(...)`。

### 没有被抄的东西

远端请求的 `indicesOptions` 与 `includeDataStreams()` 是原样抄的；`multiproject` 不存在于远端请求，所以本地请求里那个缺省 `false` 的值不会被人改。`masterNodeTimeout` 通过构造器传入，而不是 setter。

### `getDescription` 纯拼字符串

它没有读任何外部状态，只把字段值按固定顺序拼进 `StringBuilder`：五个布尔各自的英文段、可选的等版本段、可选的索引段、最后恒有的 `master timeout` 段。只要字段值相同，拼出的描述就相同。五个布尔各自有一个独立的 `if`，不是靠一个函数逐项处理；因此开关的顺序与追加的顺序是固定的。

### 两类类的方法范围

远端请求的方法只有：两个构造器、`validate`、`all`、`clear`、五个布尔的 getter/setter、`indices`、`indicesOptions`、`includeDataStreams`、`customs`、`waitForTimeout`、`waitForMetadataVersion`、`writeTo`、`createTask`、`getDescription`。没有任何与「项目」「多项目」有关的方法，也没有 `getState`。

### 两个类的字段一一对上

远端请求的字段与本地请求字段在名字上完全一致（`multiproject` 除外），类型也一致。这意味着在读 `doExecute` 时，可以按字母把它看成「十行赋值」；对照表已经把每一行的两端列出来。两个类的访问器形状也一致：布尔用同名 getter/setter，`indices` 用数组，`indicesOptions` 标了 `final`。

### 远端请求与本地请求各自继承的是什么

| 类 | 父类 | 关键影响 |
|---|---|---|
| `RemoteClusterStateRequest` | `MasterNodeReadRequest` | 带 `masterNodeTimeout`，能直接作为跨集群读请求 |
| `ClusterStateRequest` | `LocalClusterStateRequest` | 只有本地使用，带 `checkedWaitForMetadataVersion` 之类本地才关心的东西 |

父类的差别才是这两个类不能互相替代的原因：它们虽然字段相同，继承链不同，类型也不同。`TransportRemoteClusterStateAction` 的 `doExecute` 正是这条链上唯一的「桥」。

## 一次操作里数据怎么变

先看远端这一侧：

1. 调用方构造 `new RemoteClusterStateRequest(masterTimeout)`，此时五个布尔全真、版本 `null`。
2. 若调用 `clear()`，五个布尔变假、`indices` 回到空数组；`waitForTimeout` 与 `indicesOptions` 不动。
3. 若再调 `metadata(true)`，只有 `metadata` 回到真。
4. 写出去时九个字段按固定顺序写出；读侧按同样顺序读回，对象重新成形。

再看转发这一侧：

1. `doExecute` 被调用，`request` 是远端那份，`listener` 是调用方交来的。
2. 构造 `localRequest`，`masterNodeTimeout` 作为构造参数。
3. 五个布尔逐个抄；版本非空时抄，空时跳过（避免本地 setter 收到 `null`）。
4. `waitForTimeout`、`indices`、`indicesOptions` 按引用抄过去。
5. `client.execute(ClusterStateAction.INSTANCE, localRequest, listener)`：之后的一切都由本地动作负责。

若不经这一层而直接构造本地请求，就会缺少「远端请求流式反序列化」那一步；两个类是两条入口，不互相替代。

一个更具体的例子：假设调用方在远端请求上设置了 `nodes(true)`、`metadata(true)`、其余三个布尔为假、`indices("logs-*")` 与五秒的 `waitForTimeout`。

1. 远端请求流化时五个布尔以两真三假的形状写出；`waitForMetadataVersion` 为空时写的是「无」。
2. 远端收到后反序列化，这五个布尔与两个索引字段回到同样的值。
3. `doExecute` 把它们抄给 `localRequest`；版本为空时那段跳过；`indices` 非空所以不用缺省的空数组。
4. 之后读哪些块、怎么过滤，全都是 `TransportClusterStateAction` 的事。

一句话：这两个类只是翻译层，不参与真正的内容加工。

再看「落到本地之后」这一边：本地请求被构造出来后，它自己就是一个普通的 `ClusterStateRequest`。它的 `getDescription()` 以 `cluster state [` 开头，并且五项布尔之后恒有 `local` 这一段——这些是本地那份类的特点，远端请求没有。也就是说，从远端请求到本地请求的「翻译」不只是字段值的搬运，还顺带换了一种任务描述：在任务列表里，远端那一半看起来是 `remote cluster state [...]`，到达本地之后会变成 `cluster state [..., local, ...]`。

反方向也能对照：如果把一个本地请求交给远端转发动作，类型对不上，`doExecute` 的第一句就是 `request.masterNodeTimeout()`，而它手里只有远端那个类型。因此两个请求类、两个动作类的配对关系是固定的：两个「远端」一起用，两个「本地」一起用，中间那一步由 `TransportRemoteClusterStateAction.doExecute` 完成。

### 两个类的流式读写一览

| 步骤 | 读 | 写 |
|---|---|---|
| 1 | `super(in)` | `super.writeTo(out)` |
| 2 | `routingTable = in.readBoolean()` | `out.writeBoolean(routingTable)` |
| 3 | `nodes = in.readBoolean()` | `out.writeBoolean(nodes)` |
| 4 | `metadata = in.readBoolean()` | `out.writeBoolean(metadata)` |
| 5 | `blocks = in.readBoolean()` | `out.writeBoolean(blocks)` |
| 6 | `customs = in.readBoolean()` | `out.writeBoolean(customs)` |
| 7 | `indices = in.readStringArray()` | `out.writeStringArray(indices)` |
| 8 | `IndicesOptions.readIndicesOptions(in)` | `indicesOptions.writeIndicesOptions(out)` |
| 9 | `waitForTimeout = in.readTimeValue()` | `out.writeTimeValue(waitForTimeout)` |
| 10 | `waitForMetadataVersion = in.readOptionalLong()` | `out.writeOptionalLong(waitForMetadataVersion)` |

这十行里真正只有九个字段（`super` 那一步是父类自己的东西）。两个「可选」的地方是版本号与索引选项，其余全是固定写法。

### 哪些开关会落进 `localRequest`

`doExecute` 的抄写覆盖了九个字段中的九个：五个布尔、等版本、超时、索引数组、索引选项。远端请求没有 `multiproject`，所以本地请求的那一项保持它的缺省 `false`；这一点在图里「两个类的小差别」一屏里有对应说明。

## 关键取舍

- **两端各写一份请求类，而不是共用一份。** 好处是本地那份可以带本地专用语义、远端那份保持可传输的最小形态；代价是两个类要手工保持字面同步，不然会出现“远端有、本地无”的字段。
- **转发而非合并。** TransportRemoteClusterStateAction 不做任何过滤，只把请求交给本地动作；代价是这一层多了一次对象构造与逐项赋值，换来的是没有第二套逻辑需要维护。


- **远端请求单独一个类。** 继承 `MasterNodeReadRequest` 而不是 `LocalClusterStateRequest`，让它可以被传输层直接使用；代价是「抄字段」这件事要手写一遍。
- **`validate()` 返回 `null`。** 把校验放在本地节点，远端这一层不做重复判断；代价是远端有 `waitForMetadataVersion` 时仍要在 setter 里自己查 `< 1`。
- **版本号用 `Long`、在 `doExecute` 里先判非空。** 本地 setter 收的是 `long` 且会抛异常，所以必须先判空再抄。
- **远端请求没有 `multiproject`。** 少一个开关，少一处翻译；代价是本地那份的这个开关在远端请求里无处设置。
- **handler 原样传给 `client.execute`。** 不转换、不额外包装，使远端走的与本地那条路完全一致。

- **以为远端请求的 `validate()` 会抛出异常：** 它直接返回 `null`，把校验推给本地那份请求。
- **以为 `doExecute` 会修改传进来的远端请求：** 它只读字段，写入一个新构造的本地请求对象。
- **以为远端请求里也有 `multiproject`：** 没有，这是与本地那份最明显的字段差异。
- **以为两边的 `getDescription` 完全一样：** 远端以 `remote cluster state [` 开头且没有 `local` 段，本地以 `cluster state [` 开头并在五项之后恒拼 `local`。
- **以为两个类会自己做过滤或裁剪：** 过滤与裁剪都在本地动作里，这两个类只负责请求的形状与转发。
- **以为 `clear()` 也会清掉等版本参数：** 它只改五个布尔与 `indices`。

## 边界与常见误解

- **以为远端动作会重新判断远端请求合法不合法：** 它的 validate() 返回 null，动作层也不做额外检查。
- **以为请求在两个集群之间被改了名字：** 两边的字段名完全一样，只是类型不同；描述文本才有 remote 与本地之分。
- **以为它带的都是“状态内容”：** 它带的是“取哪些块”的参数，不是状态本身。


- **以为远端请求上的 validate() 会报坐错误：** 它直接返回 null，把校验推给本地。
- **以为 doExecute 会修改传进来的远端请求：** 它只读字段，写入一个新构造的本地请求对象。
- **以为远端请求里也有 multiproject：** 没有，这是与本地那份最明显的字段差异。
- **以为两个类会做过滤或裁剪：** 那些都在本地动作里，这两个类只负责请求的形状与转发。
- **以为远端请求会自己去取集群状态：** 它只是一份请求数据，取状态的是动作层。


- **以为远端请求可以直接交给本地动作：** 类型不同，必须先由 `TransportRemoteClusterStateAction` 抄成本地那个类。
- **以为 `validate()` 会做检查：** 它直接返回 `null`，校验被推迟到本地节点。
- **以为 `clear()` 会清掉等版本参数：** 它只清五个布尔与 `indices`。
- **以为 `getDescription` 两边一样：** 远端以 `remote cluster state [` 开头、没有 `local` 段。
- **以为版本没设时也会抄过去：** `doExecute` 里先判 `!= null`，没设就整段跳过。
- **以为流里的顺序无所谓：** 九个字段的读写顺序必须逐项对应，错一位就取错值。

## 源码落点

- [远端请求的类声明与字段](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/RemoteClusterStateRequest.java#L28-L54)：五个布尔与三个等待/索引字段。
- [流式构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/RemoteClusterStateRequest.java#L44-L61)：九个读取步骤。
- [`validate()`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/RemoteClusterStateRequest.java#L63-L70)：把校验交给本地。
- [`all()` 与 `clear()`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/RemoteClusterStateRequest.java#L72-L96)：五个布尔与 `indices`。
- [`writeTo`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/RemoteClusterStateRequest.java#L186-L206)：与读侧对称的九个写出步骤。
- [`getDescription`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/RemoteClusterStateRequest.java#L208-L244)：`remote cluster state [` 开头。
- [`TransportRemoteClusterStateAction` 的类声明与构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/TransportRemoteClusterStateAction.java#L20-L42)：`client` 字段与 `MANAGEMENT` 执行器。
- [`doExecute`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/admin/cluster/state/TransportRemoteClusterStateAction.java#L44-L65)：逐项抄成本地请求。

- **以为两个类会完成整个取状态的流程：** 它们只约定远端请求的字段与转发方式，真正的加工在本地动作里。
- **以为远端请求上的 `validate()` 会报错：** 它返回 `null`，把校验推给本地。
- **以为 `doExecute` 会改远端请求：** 它只读字段，写进一个新构造的本地请求。
- **以为远端请求里也有 `multiproject`：** 没有，这是与本地那份最明显的字段差异。
- **以为描述里会出现 `local`：** 那段只出现在本地那份的描述里；远端以 `remote cluster state [` 开头。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/admin/cluster/state/RemoteClusterStateRequest.java` 与本页所列的 `TransportRemoteClusterStateAction.java`。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明这个项目本身，没有用它作行为断言。

## 与主核 / AI 的关系

这一组类对「主核」的启示很直接：如果一个请求要在两种执行环境之间搬运，最好拆成两份各自的请求类型，再加一个只做字段搬运的转发层，而不是让一份请求既当本地用又当远端用。这样任何一处的字段变化都会在编译期暴露在搬运那一层，而不是在运行期悄悄丢掉。