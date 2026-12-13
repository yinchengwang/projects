---
project: artemis
feature: create-shared-queue
title: createSharedQueue 与共享队列的查找复用
page_type: feature
schema_version: 2
refs:
  - path: artemis-server/src/main/java/org/apache/activemq/artemis/core/server/impl/ActiveMQServerImpl.java
    symbols: [createSharedQueue, checkQueueCreationLimit]
  - path: artemis-server/src/main/java/org/apache/activemq/artemis/core/server/impl/ServerSessionImpl.java
    symbols: [createSharedQueue, removePrefix]
  - path: artemis-server/src/main/java/org/apache/activemq/artemis/core/protocol/core/ServerSessionPacketHandler.java
    symbols: [executeQueueQuery, CreateSharedQueueMessage_V2]
  - path: artemis-commons/src/main/java/org/apache/activemq/artemis/api/core/QueueConfiguration.java
    symbols: [getFilterString, isDurable, setAutoCreated]
  - path: artemis-server/src/main/java/org/apache/activemq/artemis/core/postoffice/impl/BindingsImpl.java
    symbols: [addBinding, exclusiveBindings, routeToExclusiveBindings]
  - path: artemis-server/src/main/java/org/apache/activemq/artemis/core/server/impl/QueueImpl.java
    symbols: [addConsumer, getMaxConsumers]
---

# createSharedQueue 与共享队列的查找复用

## 先讲个场景

两个服务要消费同一个地址 `orders` 上的一类事件。服务 A 先启动，执行 `createSharedQueue` 建了队列 `orders.audit`，带选择器 `region='eu'`，`maxConsumers` 配的是 5。服务 B 后启动，也执行同一条 `createSharedQueue`，同样是 `orders.audit`、同样选择器，但 B 这边把 `maxConsumers` 写成了 20，还把路由类型改成了另一种。它跑起来之后，运维发现两个怪事：第一，队列里实际能挂的消费者还是 5 个，B 以为自己改成 20 的配置没生效；第二，没有任何报错，B 的日志干干净净，以为这些都已按自己传的值建好。

再过几天，服务 C 启动，它对同一个队列名传的选择器写成了 `region='us'`。这次它收到了明确的异常，启动失败。A 和 B 都觉得莫名其妙：凭什么 B 改参数时静默接受，我改个选择器就直接炸在脸上？

原因在于 `createSharedQueue` 不是"建一个队列"，而是"**确保这个队列存在，并且确保它就是你说的那个队列**"。它本质上是一次查找加校验：先按队列名找绑定，找不到才新建，找到则复用并核对地址与选择器是否一致。核对的字段只有地址和选择器两项，`maxConsumers`、路由类型这些不在核对范围里，所以 B 的改动被悄无声息地吞掉（复用已有队列时它们根本不会被读），而 C 的选择器不一致触发了校验，抛异常。理解了"查找复用"这个定位，这个页面后面所有看似奇怪的行为——重复调用不报错、参数被忽略、失败后队列原地不动——就都有了统一的解释。

## 一句话职责

`ActiveMQServerImpl.createSharedQueue(QueueConfiguration)` 是普通 `createQueue` 的一个"确保存在"（ensure-exists）外壳：它先把 `temporary` 与 `transient` 按 `!isDurable()` 归一、`autoCreated` 压成 `false`、`autoCreateAddress` 压成 `true`，再以 `ignoreIfExists=true` 调终端 `createQueue` 拿到队列（新建或已有的同一实例），然后只核对两件事——队列地址必须等于请求地址、队列选择器必须与请求的 `filterString` 文本相等——不一致就抛 `queueSubscriptionBelongsToDifferentAddress` 或 `queueSubscriptionBelongsToDifferentFilter`；它返回 `void`，不把队列实例交给调用方，需要实例时调用方得自己 `locateQueue` 再查一次。

## 机制是什么

### 它解决什么

一句话：**多个互不认识的客户端对同一个队列名各自调用"创建"，系统保证它们最终共享同一个队列实例，而不是第二个调用者撞上 `queueAlreadyExists` 异常**。这对应一类真实部署形态——集群里每个节点、或者每个客户端实例在启动时都会无条件地"确保队列存在"，谁先到谁建，后到者复用。如果没有这层外壳，这些启动代码必须自己先查再建，查与建之间还有竞态窗口。

具体落到代码上，它处理三件事：

1. **把"会不会重复建"从调用方手里接走**。终端 `createQueue(QueueConfiguration, boolean)` 本来就有 `ignoreIfExists` 开关：绑定已存在且为本地队列时，为真就返回已有队列且不抛异常。`createSharedQueue` 把这个开关写死为 `true`，调用方不需要（也不能）改变它。
2. **把一类队列的生命周期形状钉死**。入参的 `temporary`、`transient`、`autoCreated`、`autoCreateAddress` 四个字段会被无条件覆盖，调用方传什么都没用。理由是共享队列的语义要求它"不是随连接漂移的临时物、地址必须能自建"，这些形状不允许每个客户端自己选。
3. **复用时做最小一致性核对**。地址与选择器是"这个队列到底是不是你要的那个"的两个身份字段。`createSharedQueue` 只查这两项，其余字段一概不查——这是刻意的取舍，后面单独讲。

### 它不解决什么

四条边界，误判率很高：

- **不保证后到者的配置生效**。队列已存在时，终端方法在查重命中那一刻就直接返回，新增的 `maxConsumers`、路由类型、`exclusive`、`lastValue` 等字段连读都不会被读。后到者传的参数里只有地址与选择器被真正使用（用于事后核对），其余全是摆设。这就是场景里 B 的 `maxConsumers=20` 无声消失的原因。
- **不校验路由类型是否一致**。规划时容易以为"路由类型参与匹配"，实际代码里没有这一项：协议包处理层的预查只比地址与选择器，服务器层的事后核对也只比地址与选择器。已存在的队列路由类型与新请求不同时，请求被当作复用接受，消息仍按已有队列的路由类型走。
- **校验失败不回滚新建的队列**。事后核对是站在 `createQueue` 成功之后执行的：如果这次调用是第一次把队列建出来、然后核对发现地址对不上（例如请求地址为 null 时回退到队列名建了队列，而核对拿请求地址比对），异常会抛出，但队列已经落进绑定表，不会被自动销毁。调用方看到的是异常，系统里却多了一个它以为没建成的队列。
- **不返回队列实例**。所有重载的返回值都是 `void`。与 `createQueue` 返回 `Queue` 不同，`createSharedQueue` 的调用方拿不到实例，想用队列（比如挂消费者之前的检查）必须换 `locateQueue` 按名再查一次。这意味着"确保存在"与"拿到它"是两个动作。

### 上下游是谁

- **最上游**：客户端协议包 `CreateSharedQueueMessage` 与 `CreateSharedQueueMessage_V2`，在包处理层先做一次预查（见"怎么实现的"第一步），命中就整段跳过。
- **会话层**：`ServerSessionImpl.createSharedQueue(QueueConfiguration)` 做三件外层的事——`removePrefix` 去掉地址前缀、安全检查、队列创建数量限额检查——然后委托服务器。
- **服务器层**：`ActiveMQServerImpl.createSharedQueue(QueueConfiguration)` 做四字段归一化、调终端 `createQueue`、做两项事后核对。
- **下游**：终端 `createQueue` 的查重路径是这个特性的地基——命中已有本地队列绑定时返回同一实例并顺带清掉自动删除标记；`QueueImpl.addConsumer` 上的 `maxConsumers` 门禁决定共享队列到底能挂几个消费者。
- **邻居**：`BindingsImpl` 的三张索引表按队列名定位绑定；`locateQueue` 是调用方拿到实例的唯一正道。

<figure class="wiki-viz" data-viz="artemis-shared-queue-lookup" data-kind="flow-chart" data-title="createSharedQueue 先查后建：预查与强制复用的两段查找"></figure>

## 数据结构长什么样

### 身份字段只有两个：地址与选择器

`createSharedQueue` 的核对逻辑只认两个字段。请求侧是 `QueueConfiguration.getAddress()` 与 `QueueConfiguration.getFilterString()`；已有队列侧是 `queue.getAddress()` 与 `queue.getFilter().getFilterString()`。表达式原文（`ActiveMQServerImpl.createSharedQueue(QueueConfiguration)`）是：

```java
if (!queue.getAddress().equals(queueConfiguration.getAddress())) {
   throw ActiveMQMessageBundle.BUNDLE.queueSubscriptionBelongsToDifferentAddress(queueConfiguration.getName());
}
if (queueConfiguration.getFilterString() != null && (queue.getFilter() == null || !queue.getFilter().getFilterString().equals(queueConfiguration.getFilterString())) || queueConfiguration.getFilterString() == null && queue.getFilter() != null) {
   throw ActiveMQMessageBundle.BUNDLE.queueSubscriptionBelongsToDifferentFilter(queueConfiguration.getName());
}
```

注意第二个 `if` 的结构：`&&` 优先级高于 `||`，所以它是 `(请求有选择器 && (队列无选择器 || 文本不等)) || (请求无选择器 && 队列有选择器)`。两种情形都判定为不一致，唯有"两边都有且文本逐字相等"或"两边都没有"才算一致。这里比较的是选择器的**文本**（`getFilterString()` 返回的字符串做 `equals`），不是选择器的语义等价：`region='eu' AND prio=1` 与 `prio=1 AND region='eu'` 在属性匹配上完全等价，文本却不同，会被判定为不一致。一个运维视角的后果是：选择器写法哪怕只多了个空格、换个顺序，复用都可能被拒，尽管它们对消息的匹配结果毫无差别。

地址侧则有个隐含前提：请求地址是在会话层先经 `removePrefix` 处理过的最终地址（见实现第一步），而 `queue.getAddress()` 是建队时落定的地址。两者比对走 `SimpleString.equals`，按字符串值比。

### 四个被强制覆盖的字段

`createSharedQueue(QueueConfiguration)` 在调终端方法之前无条件写入四个字段，这是共享队列的"形状定义"：

| 字段 | 强制值 | 含义 |
|---|---|---|
| `temporary` | `!queueConfiguration.isDurable()` | 非持久共享队列是临时的；持久共享队列不是 |
| `transient` | `!queueConfiguration.isDurable()` | 与 `temporary` 同步：非持久即瞬态 |
| `autoCreated` | `false` | 共享队列视为手工创建，走 `auto-delete-created-queues` 那组回收开关 |
| `autoCreateAddress` | `true` | 地址不存在时顺手建，不抛地址不存在 |

这四个字段与 `durable` 构成一组不可分割的约束：共享队列要么"持久、非临时、非瞬态"，要么"非持久、临时、瞬态"，不存在"持久但临时"这种组合。调用方在配置对象里预置这四个字段中的任意值都会被覆盖，所以把一个被普通 `createQueue` 用过的 `QueueConfiguration` 复用给 `createSharedQueue` 时，要意识到前四项会被重写，只有其余字段原样带过去。

接口层的 javadoc 把这组强制写得很直白：`durable` 为真时 `transient` 与 `temporary` 强制为假，为假时两者强制为真，且 `autoCreated` 恒为假、`autoCreateAddress`（接口文档写作 `autoCreatedAddress`，是文档笔误，实现里的方法名是 `setAutoCreateAddress`）恒为真。实现里的链式调用与文档一一对应，没有额外分支。

注意 `isDurable()` 的 getter 在字段为 null 时回退为 `true`（上一页讲过这个三态细节，这里只用其结论）：不写 `durable` 的请求会被当作持久队列处理，`temporary` 与 `transient` 都被压成 `false`。这意味着"没声明持久性"的共享队列默认是持久的，想建临时共享队列必须显式把 `durable` 设为 `false`。

### 绑定在三张索引表里的位置

队列建好后落进 `BindingsImpl`，它维护三张以不同键索引同一批绑定的表：按绑定内部 id 的 `bindingsIdMap`、按唯一名的 `bindingsNameMap`、按路由名的 `routingNameBindingMap`。`createSharedQueue` 的"按名查找"走的就是按唯一名的这一张：终端方法的查重先用 `postOffice.getBinding(queueName)` 按队列名取绑定，取到本地队列绑定就返回其队列。

共享队列的绑定有一个值得澄清的归属问题。规划图里说"共享 binding 挂在 `exclusiveBindings` 之外"，字面是对的，但容易引出误解：它不是因为"共享"才被特殊安排，而是因为 `LocalQueueBinding.isExclusive()` **恒返回 `false`**。`BindingsImpl.addBinding` 按 `binding.isExclusive()` 分流：真进 `exclusiveBindings` 集合（`CopyOnWriteArraySet`），假进 `routingNameBindingMap`。本地队列绑定永远走假分支，所以共享队列与普通队列在这件事上没有区别，都挂在路由名索引里，走正常的轮转路由。

另一个容易混淆的是两个同名概念：**绑定层面的 exclusive**（`Binding.isExclusive()`，决定绑定进哪个集合、路由时是否走 `routeToExclusiveBindings` 的独占通道）与**队列配置层面的 `exclusive`**（`QueueConfiguration.isExclusive()`，是队列自身的配置项）。共享队列复用时后者属于"不被核对的字段"，而前者对本地队列绑定恒为假。把两者混为一谈，就会以为"共享队列是独占绑定所以多消费者特殊"，实际多消费者能同时挂在一个普通绑定后面，靠的是队列实例本身被复用、消费者各自由 `addConsumer` 挂上去。

<figure class="wiki-viz" data-viz="artemis-shared-queue-bindings" data-kind="collection-state" data-title="共享队列绑定在三张索引表中的位置与消费者挂接"></figure>

### `void` 返回值与 `locateQueue`

`createSharedQueue` 的全部重载（包括五个已废弃的散装参数版本）都返回 `void`。这与 `createQueue` 家族返回 `Queue` 形成刻意对照：共享语义的重点是"确保存在"，不是"交付实例"。需要实例的调用方走 `locateQueue(SimpleString)`——它先按名从邮局取绑定，取不到返回 null，取到但绑定内容不是队列就抛异常。也就是说复用之后想确认队列、想挂消费者，都要再走一次按名查找。这个两步式设计是为什么客户端代码里 `createSharedQueue` 之后紧跟着 `locateQueue` 或直接开消费者会话——消费者挂接路径自己会按名找队列，不需要先把实例摸到手。

## 怎么实现的

### 第一步：包处理层的预查短路

对 Core 协议客户端来说，`createSharedQueue` 的第一站不在服务器里，而在 `ServerSessionPacketHandler` 的 `CREATE_SHARED_QUEUE` 与 `CREATE_SHARED_QUEUE_V2` 两个分支。处理逻辑是先查后建的"查"被提前到了协议层：

```java
QueueQueryResult result = session.executeQueueQuery(request.getQueueName());
if (!(result.isExists() && Objects.equals(result.getAddress(), request.getAddress()) && Objects.equals(result.getFilterString(), request.getFilterString()))) {
   session.createSharedQueue(...);
}
```

三项都相等（存在、地址相等、选择器相等）才跳过会话层调用；任一项不满足，就照常往下走 `session.createSharedQueue`。这里的字段语义与服务器层事后核对一致：只认地址与选择器文本，连路由类型都不看。

这个预查有两个实际效果。其一，命中时跳过了整个会话层与服务器层——连安全检查与创建限额都不跑，重复 `CREATE_SHARED_QUEUE_V2` 包是纯只读的。其二，它只比较了三项中的地址与选择器，没有任何"配置是否一致"的承诺；客户端改了 `maxConsumers` 再发包，预查依然命中，改动被吞，与服务器层复用的行为完全一致。预查存在纯粹是省一次往返与一次锁，并没有改变语义——这正是它敢存在的原因。

但注意预查用的是 `Objects.equals` 比字符串，而选择器字段在 V2 包里来自 `request.toQueueConfiguration()` 之后再经会话层时可能被 `removePrefix` 改写地址。预查阶段的地址是包里的原始地址，会话层的 `removePrefix` 还没跑。带前缀部署时预查比对的是带前缀的地址与查询结果的地址（查询结果来自绑定表，是已落定的真地址）——如果前缀恰好使两种形态不一致，预查会判不命中而往下走，最终由服务器层完成真正的复用判断。这类情形下预查只是多走一趟，不会出错判成功，因为判命中的条件是三项全等。

### 第二步：会话层的三道门

预查未命中（或调用方非协议包路径直调会话）时，`ServerSessionImpl.createSharedQueue(QueueConfiguration)` 依次做三件事：

1. **去前缀**：`queueConfiguration.setAddress(removePrefix(queueConfiguration.getAddress()))`。`removePrefix` 在会话开启前缀时用 `PrefixUtil` 把地址还原成无前缀形态，前缀没开就原样返回。这一行决定了后面所有地址比对用的都是规范化后的地址。
2. **安全检查**：按队列是否持久分两种检查类型 `CheckType.CREATE_DURABLE_QUEUE` 与 `CheckType.CREATE_NON_DURABLE_QUEUE`，以当前会话身份执行。注意这一步在服务器层复用判断**之前**——也就是说，哪怕队列已经存在、这次只是复用，会话层依然要求调用者有建队列权限。权限语义上合理（你声称要建它，就得有建它的权限），但意味着"只读复用"在会话层不成立；纯只读的短路只存在于第一步的包处理层预查里。
3. **创建限额**：`server.checkQueueCreationLimit(getValidatedUser())` 按用户查已建队列数，达到 `ResourceLimitSettings` 的 `maxQueues` 上限就抛 `queueLimitReached`。这一关同样在复用判断之前：一个已经卡在上限的用户，再对已有共享队列调用 `createSharedQueue`，会在会话层被拒绝，尽管这次调用本不会新建任何队列。配合第一步预查，可以看到两种路径的限额语义完全不同——走包预查命中时限额根本不查，走会话直调时限额拦在复用之前。

三关都过后，会话层把 `user` 写成经校验的会话用户（`getValidatedUser()`），再委托服务器层。调用方自己在配置里设的 `user` 会被覆盖成会话身份——共享队列的属主永远是会话校验过的那个用户，不接受客户端自报。

### 第三步：服务器层的四字段归一化与强制复用

`ActiveMQServerImpl.createSharedQueue(QueueConfiguration)` 的方法体只有三步：归一化、调终端、核对。

归一化是一条链式调用：

```java
final Queue queue = createQueue(queueConfiguration
                                   .setTemporary(!queueConfiguration.isDurable())
                                   .setTransient(!queueConfiguration.isDurable())
                                   .setAutoCreated(false)
                                   .setAutoCreateAddress(true), true);
```

四个 `set` 在链上直接改写传入的配置对象（这与上一页的结论一致：`createQueue` 家族会改写入参）。最后一个实参 `true` 是终端方法的 `ignoreIfExists`，写死不可变。同一份配置对象重复调用 `createSharedQueue` 时，归一化会再跑一遍，结果幂等——四字段每次都被压成同样的值。

终端方法命中已有队列的那条路做三件小事：取到类型为本地队列的绑定、`setSwept(false)` 清掉自动删除的待回收标记、返回绑定里的队列实例。它不读请求配置的任何其余字段（查重在补动态默认值之前，所以连"补默认值"的副作用都不会在复用路径上发生）。这就是场景中 B 的 `maxConsumers` 无声消失的精确位置：不是被谁覆盖了，而是根本没走到读它的机会。

### 第四步：两项事后核对与操作符优先级

拿到队列（新建或复用）之后，两项核对按地址、选择器的顺序执行。地址核对简单：不等即抛 `queueSubscriptionBelongsToDifferentAddress(队列名)`。选择器核对是那个带括号的复合表达式：

```java
if (queueConfiguration.getFilterString() != null && (queue.getFilter() == null || !queue.getFilter().getFilterString().equals(queueConfiguration.getFilterString())) || queueConfiguration.getFilterString() == null && queue.getFilter() != null) {
   throw ...queueSubscriptionBelongsToDifferentFilter(queueConfiguration.getName());
}
```

拆开读是两组条件：请求有选择器时，要求队列有选择器且文本相等；请求无选择器时，要求队列也无选择器。组合成一句话就是"双方选择器必须同为有无、且同时有的时候文本逐字相同"。没有命中这条拒绝时，方法只打一条 debug 日志（文案写作 "Transient Queue ... created"，是历史命名，与持久与否无关）后正常返回。

因为 `&&` 先于 `||` 结合，求值的细节是：第一项 `getFilterString() != null` 为假时，整组左半边短路跳过，只剩"请求无选择器且队列有选择器"决定是否抛。短路顺序保证了不会对着 null 的请求选择器调 `equals`。同样的，队列选择器为 null 时靠 `queue.getFilter() == null ||` 的先行判空避免空指针——这组写法是为"双方都可能为 null"这个四象限准备的。

### 第五步：新建路径与复用路径的分野点

同一条调用，在终端方法里分成两条路，分野点只有一个：`postOffice.getBinding(queueName)` 取到绑定没有。

- **取不到**：走完整新建流程。补齐动态默认值、必要时自建地址（此处 `autoCreateAddress` 已被强制为真，地址缺失时必定自动新建）、生成 id、造队列、落绑定。之后回到共享层，两项核对拿请求与刚建出来的队列比，地址可能因请求地址为 null 时的回退（用队列名当地址）等原因对不齐——核对失败会抛异常，但队列已建成，留下第"它不解决什么"里说的那个副作用。
- **取得到且是本地队列**：清待回收标记，返回同一个实例，共享层核对复用队列与请求。
- **取得到但不是本地队列**（例如同名绑定是别的类型）：终端方法抛 `bindingAlreadyExists`，带着已有绑定的管理字符串，与地址、选择器核对无关。这是复用路径上唯一一条与"实例身份"无关的失败。

需要特别说明的是新建与复用在`maxConsumers` 这类字段上的分野是数据结构层面的：复用路径下队列的 `QueueConfiguration` 是第一次创建时落定的那一份，请求里新写的字段值无处可去，连"合并更新"都没有；新建路径下才轮到动态默认值填充。这也意味着共享队列的实际参数永远等于**第一次成功创建者**那一次调用生效后的配置，后来者哪怕换了地址策略也不会影响已有队列。

### 第六步：共享的另一半——消费者如何真正共用

"多消费者共享同一份消息"这半句规划话术，对应的真实机制不在 `createSharedQueue` 里，在消费者挂接时。队列实例被复用意味着消息池只有一个，任一消费者挂上来都从同一份 `QueueImpl` 里取消息——这就是共享本身。但共享有上限，门禁写在 `QueueImpl.addConsumer`：

```java
if (queueConfiguration.getMaxConsumers() != MAX_CONSUMERS_UNLIMITED && getConsumerCount() >= queueConfiguration.getMaxConsumers()) {
   throw ActiveMQMessageBundle.BUNDLE.maxConsumerLimitReachedForQueue(...);
}
```

三点值得注意。第一，这个门禁读的是**队列自己那份** `QueueConfiguration`（建队时落定的），所以场景里 B 的 20 写不进来、改不了天花板；想调上限只能改第一次的配置或用管理操作改已建队列。第二，哨兵值：`getMaxConsumers()` 等于 `MAX_CONSUMERS_UNLIMITED` 时整条跳过，即不限量；上限只有在有限值时才拦。第三，计数用 `getConsumerCount()` 取当下数，与这次挂接构成 check-then-add 的串行判定（方法在 `synchronized (this)` 块内执行），所以满员时第 N+1 个消费者会收到明确异常 `maxConsumerLimitReachedForQueue`，而不是被静默排队。

这就是为什么场景里 A 写 5、B 写 20 的托管结果是"5"：第一个创建者把天花板焊死在自己的配置上，后来者复用时只带了核对用的地址与选择器，真正的挂接上限由先来者决定。运维上想要 20，正确做法是让第一个创建者写 20，或者直接用管理接口改队列的 `maxConsumers`，而不是指望每个客户端在自己的 `createSharedQueue` 里各写一份。

### 第七步：已废弃散装重载的收敛与一处参数丢失

`ActiveMQServer` 在接口层为共享队列保留了四个 `@Deprecated` 散装签名，在实现层对应四个重载，其中第一级（六参数版）先从地址策略补 `maxConsumers`、`purgeOnNoConsumers`、`exclusive`、`lastValue` 再往下调，链上某一级还用 `isAutoDelete(false, as)` 把 `autoDelete` 按"非自动创建"算好，最终最长的一级把二十个参数折成 `QueueConfiguration` 委托给非废弃入口。这些链条的做法与上一页 `createQueue` 家族的注水同构，这里不展开，只说与共享语义相关的部分：整条废弃链最终都收敛到"归一化加强制复用加两项核对"这一段，没有第二套共享逻辑。

但会话层的废弃链多了一处值得单独点名的参数丢失。`ServerSessionImpl` 的二十二参数废弃重载签名里同时收了 `routingType` 与 `groupFirstKey`，可它组装 `QueueConfiguration` 的链式调用里既没有 `setRoutingType(...)` 也没有 `setGroupFirstKey(...)`——这两个参数在会话层被静默丢弃。之后委托到服务器层时重载入口的 `routingType` 参数已经无处可去，最终路由类型只能靠终端方法的动态默认值按地址策略补。相比之下实现层与接口层同名的废弃重载是正确传递 `routingType` 的。也就是说，同一组参数走不同的废弃入口会得到不同路由类型来源——纯客户端经会话层废弃签名的调用，路由类型与调用方声称的无关；而上一段场景里"路由类型不参与匹配、不被校验"又叠加在它上面，使得这个问题几乎不会以报错形式暴露，只会以"队列建成某种路由类型"的面目留下。把会话层废弃链当成可信传递层使用，是这段代码最隐蔽的一个坑。

<figure class="wiki-viz" data-viz="artemis-shared-queue-reuse-diff" data-kind="state-diff" data-title="首次创建与再次创建：哪些字段被沿用、哪些被无视"></figure>

## 一次操作里数据怎么变

用场景里的三方把两条路径走一遍。`orders.audit` 不存在，地址 `orders` 已存在。

| 调用 | 路径 | 结果 | `maxConsumers` 实际值 | 选择器核对 |
|---|---|---|---|---|
| A：`maxConsumers=5`，选择器 `region='eu'`，持久 | 预查未命中 → 会话三门 → 新建 | 建成 | 5 | 自查自建，两边相等 |
| B：`maxConsumers=20`，选择器 `region='eu'`，持久 | 预查命中跳过或走会话 → 复用 | 返回同一个队列实例 | 仍是 5 | 两边相等，不抛 |
| C：选择器 `region='us'` | 不命中 → 复用 → 核对 | 抛 `queueSubscriptionBelongsToDifferentFilter` | 不变 | 文本不等，抛异常 |

B 那一行其实分两种子情形：若走协议包预查，`executeQueueQuery` 查得队列存在且地址、选择器都相等，包处理层整段跳过会话与服务器；若走别的入口直调会话层，则会再过一遍安全与限额、进终端方法撞上已有绑定、回来核对。两种子情形结束状态相同（同一个队列，B 的 `maxConsumers=20` 哪儿都没去），差别只在消耗的路径长度。

### 归一化前后的字段变化

A 的配置对象在调用前后变化如下（只列被触碰的字段）：

| 阶段 | `durable` | `temporary` | `transient` | `autoCreated` | `autoCreateAddress` | 其余字段 |
|---|---|---|---|---|---|---|
| 入口（A 设） | true | null | null | null | null | `maxConsumers=5`，选择器 `region='eu'` |
| 归一化后 | true | false | false | false | true | 不变 |
| 新建后 | true | false | false | false | true | 补动态默认、生成 id |

B 复用时配置对象的归一化同样发生（四字段被重写），但终端方法在查重命中后就返回了，B 的配置对象不会被补动态默认值，也不会生成 id——复用路径上入参对象基本原样（仅归一化的四下改写）。

### 一个地址不匹配的边角例子

请求地址为 null、队列名为 `audit.regional`、且 `audit.regional` 这个地址策略不存在同名地址条目时：新建路径上配置的地址经回退成为队列名本身，成员地址是新建的 `audit.regional`；随后地址核对拿 `queue.getAddress()`（真值）与请求 `queueConfiguration.getAddress()`（回退后的真值）比对，相等——因为两者实际同源。所以在新建路径上地址核对通常能过，真正会在该核对上失败的是复用路径：已有队列的地址与请求地址不同，尽管队列名相同。这种"同名不同址"的队列在地址与队列名解耦的部署形态下自然出现，核对就是为它们准备的。

## 关键取舍

### 取舍一：复用只核对地址与选择器，不核对完整配置

代价是后到者的多数配置修改被静默吞掉，没有任何信号提示"B 的 20 没生效"。运维排查这类问题时才发现配置不是"谁后写谁赢"，而是"谁先建谁赢"。更隐蔽的是废弃会话链上路由参数被丢弃一事与之叠加，走不同入口得到的队列形态都可能与调用方声称的不符，且没有任何一处抛错。

收紧到"全部字段一致才允许复用"会怎样：语义无可挑剔，任何分歧都大声失败。但那意味着共享队列从此不能被多个配置不完全相同的客户端共用——集群每个节点客户端若带一点本地差异就会互相报错，启动顺序变成隐性依赖。而字段有一多半在建队时会被动态默认值填成具体的值，完整一致的判据还得先定义"相等"的口径（原始请求相等还是填满后相等），复杂度是成倍的。**用"只有身份字段参与一致性"的宽松复用，换掉了集群启动的零摩擦与配置完整比较的等价定义成本。**

### 取舍二：一致性核对放在创建之后，不预检回滚

代价是核对失败的调用可能已经把队列建进绑定表并留在那：抛异常的是这次调用，存活的却是一个调用方以为失败了的队列。更麻烦的是它已可被别人复用，下次同名同址同选择器的调用会命中它——从"应该不存在"变成了"正好能用"，行为高度依赖调用顺序。

把核对提前到调终端方法之前（先按名查到绑定再决定建或核对）会怎样：干净得多——不存在"建完才发现不对"的半成品。但那要把绑定查找与复用判断提前到共享层另外写一套，与终端方法里已有的查重逻辑重叠，且真实的竞态（两个调用同时查、都说不存在）仍需终端那层兜底，会多一层需要同步维护的一致性逻辑。**用"先建后对、失败留痕"换掉了共享层自己的查找与竞态处理。**

### 取舍三：`void` 返回，实例靠二次查找

代价是每次共享创建都要多一次按名查找才能摸到队列，多一跳还多一个"查的时候队列刚被删"的窗口。用了 `locateQueue` 的调用方会发现这窗口真实存在——返回了 null 或抛了非队列异常都是复用语义之外的失败面。

直接返回 `Queue` 有何不可？那并入 `createQueue` 的形状即可，共享语义的"确保存在"就不言自明地退化成 `createQueue(..., true)`。单独存在这层外壳的价值恰在于它表达的是"订阅关系"的意图而非"造队列"的动作——名字里的 shared queue 指的是"多个订阅者共享一个队列"的部署语义，一次 `void` 的确保动作配一次按名取用，与该部署模型是贴合的。**用多一跳查找，换掉了"'确保'与'使用'两个动作的概念分离"这点表达清晰。**

### 取舍四：包预查与服务器复用的双层判断

代价是两处逻辑必须永远保持语义一致：包层先比一次三项，服务器层建完或复用完再比两项。今后若要修"路由类型参与不一致判定"一类语义，两层都得改，漏一层就会出现"包层短路放行但服务器层本应拒绝"或者反过来的情形。

只留服务器层一处判断会怎样：语义单一，但每次重复包都会完整走一遍会话层的安全检查、限额检查与终端查重。共享队列在客户端重连风暴下是高频重复调用，省掉这三关是包预查存在的真实收益。**用两层重复判断，换掉了高频重复调用的路径成本，代价是两层必须同步演进。**

## 边界与常见误解

**误解一：以为重复调用 `createSharedQueue` 会像 `createQueue` 那样报 `queueAlreadyExists`。** 实际不会。它把 `ignoreIfExists` 写死为真，撞上已有本地队列绑定就返回同一个实例。真正会报同名已存在的是不带这个开关的普通 `createQueue(QueueConfiguration)`（单参版等价于 `ignoreIfExists=false`）。把两种 API 在重试代码里混用，共享版与普通版的重试行为完全不同。

**误解二：以为后调用者传的 `maxConsumers`、路由类型会更新已有共享队列。** 实际复用路径在读到请求其余字段之前就返回了。队列参数永远是首建者生效后那份；场景里 B 的 20 进不来。这条与"地址策略热更新不影响已有队列"是同一种失效模式，只不过在这里的触发点是另一个客户端的重复创建。

**误解三：以为路由类型不同也会触发一致性异常，规划里的"路由类型参与匹配"。** 实际两层核对都不看路由类型：包层预查比地址与选择器，服务器层事后核对比地址与选择器。已存在队列与请求路由类型不一致时，复用照常成功，消息按已有队列的路由类型路由，请求声称的路由类型被忽略。路由类型只在**新建**时起作用（决定新队列路由类型或补进地址的路由类型集合）。

**误解四：以为核对失败后队列不会被建出来。** 实际新建路径上核对在建成之后：地址不一致或选择器不一致抛异常，队列已在绑定表里，不自动销毁。下次同名调用会命中这个"失败的产物"。在复用路径上核对失败则不会动已有队列本身。两种情形下系统终局不同：一个留下新队列，一个什么都不改，日志里都是一条异常，排查时必须分清。

**误解五：以为 `createSharedQueue` 会返回队列，方便后面直接用。** 实际全部重载返回 `void`。想拿实例走 `locateQueue(队列名)`；而它在队列不存在时返回 null、绑定内容不是队列时抛异常。所以"确保存在"之后"取用"仍可能失败——别的线程在两步之间删掉队列完全可能，窗口虽小但存在。

**误解六：以为调用方在配置里设的 `temporary`、`transient`、`autoCreated` 会被尊重。** 实际四字段在进入终端方法前被无条件覆盖，只有 `durable` 作为入参保留、并决定另两个。复用一个为普通建队准备的配置对象到共享调用时，这四个字段的值不要指望与预置一致；对象再被拿回去喂普通 `createQueue` 也会带着被改过的字段。

**误解七：以为会话层的废弃散装重载能透传 `routingType`。** 实际 `ServerSessionImpl` 二十二参数废弃重载组装配置时漏写了路由类型与分组首键两个 `set`，调用方声称的路由类型在这一层被丢。真要经会话层建共享队列并控制路由类型，得走非废弃的 `QueueConfiguration` 入口自己拼配置；走实现层的同名废弃重载又是另一条传递路径。同名 API 的参数保真度因入口层不同而不同，这类问题只读接口签名是看不出来的。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `artemis-server/.../core/server/impl/ActiveMQServerImpl.java` | `createSharedQueue` | 核心外壳：四字段归一化、强制 `ignoreIfExists=true` 调终端 `createQueue`、地址与选择器两项事后核对；四条已废弃散装重载收敛到这里 |
| `artemis-server/.../core/server/impl/ServerSessionImpl.java` | `createSharedQueue` | 会话层委托：去前缀、安全检查、创建限额三门后写入校验过的用户再委托服务器；废弃链在该层丢失路由类型与分组首键 |
| `artemis-server/.../core/server/impl/ServerSessionImpl.java` | `removePrefix` | 地址规范化：开前缀时用 `PrefixUtil` 去前缀，是预查与真正比对之间的一个关键修正点 |
| `artemis-server/.../core/server/impl/ServerSessionImpl.java` | `checkQueueCreationLimit` | 按用户的建队列上限检查，在复用判断之前执行，卡线时复用也会被拒 |
| `artemis-server/.../core/protocol/core/ServerSessionPacketHandler.java` | `executeQueueQuery` | 包层预查按队列名查三项，三项全等就跳过会话层与服务器层 |
| `artemis-server/.../core/protocol/core/ServerSessionPacketHandler.java` | `CreateSharedQueueMessage_V2` | V2 共享队列包形态，携带完整队列配置进入预查与会话层 |
| `artemis-commons/.../api/core/QueueConfiguration.java` | `getFilterString` | 选择器文本字段，复用核对按文本逐字比对而非语义等价 |
| `artemis-commons/.../api/core/QueueConfiguration.java` | `isDurable` | 归一化依据：`temporary` 与 `transient` 都取其非；null 时回退持久 |
| `artemis-commons/.../api/core/QueueConfiguration.java` | `setAutoCreated` | 四字段归一化里的手工建标记，决定共享队列走 `auto-delete-created-queues` 回收开关 |
| `artemis-server/.../core/postoffice/impl/BindingsImpl.java` | `addBinding` | 按绑定 `isExclusive()` 分流进独占集合或路由名索引，本地队列绑定恒走后者 |
| `artemis-server/.../core/postoffice/impl/BindingsImpl.java` | `exclusiveBindings` | 独占绑定集合，共享队列的本地绑定不进此集合 |
| `artemis-server/.../core/postoffice/impl/BindingsImpl.java` | `routeToExclusiveBindings` | 独占通道的路由实现，与共享队列无关，用于区分两个同名 exclusive 概念 |
| `artemis-server/.../core/server/impl/QueueImpl.java` | `addConsumer` | 消费者挂接入口，含 `maxConsumers` 门禁，是"共享有上限"的执行点 |
| `artemis-server/.../core/server/impl/QueueImpl.java` | `getMaxConsumers` | 队列实际生效的消费者上限，等于首建者落定的配置而非后到者请求值 |

## 参考

- [Apache Artemis 官方仓库](https://github.com/apache/artemis)：`ActiveMQServerImpl.createSharedQueue` 与 `ServerSessionImpl` 的委托链是本文全部结论的源码出处，`autoCreatedAddress` 与实现方法名的文档笔误亦可在此交叉确认。
- [Apache ActiveMQ Artemis 文档](https://activemq.apache.org/components/artemis/documentation/)：共享队列与订阅共享的运维语义，本文只展开其在代码里的查找复用与核对范围。
- [ActiveMQServer 接口源码](https://github.com/apache/artemis/blob/main/artemis-server/src/main/java/org/apache/activemq/artemis/core/server/ActiveMQServer.java)：`createSharedQueue(QueueConfiguration)` 的 javadoc 把 `transient`、`temporary`、`autoCreated` 三项强制规则与"强制忽略已存在"的契约写在接口上，是判断实现行为是否合规的参照。
- [Artemis 地址模型章节](https://activemq.apache.org/components/artemis/documentation/latest/address-model.html)：地址与队列的归属关系及 `auto-create-addresses` 对新建路径的影响，本页的强制自建地址在该模型下成立。

## 与主核 / AI 的关系

主核没有这层"确保存在"的共享队列概念，但这一页的机制给 agent 写建表与建索引代码的规格时有三条可直接迁移的教训：

1. **"确保存在"必须声明哪些字段参与一致性核对。** 这里只核对地址与选择器而其余静默忽略，是一份隐含契约，只能从实现反推。给 agent 写 `ensure_table` 类接口时，应显式列出参与核对的字段清单，并明确其余字段在复用时是忽略、更新还是报错，三选一写死，不能留给实现者默选。
2. **先查后建的两层判断必须保持语义同步。** 包层预查与服务器层复用各判一遍，任何一层语义漂移都会制造"一层放行、另一层拒绝"的隐形分叉。主核若有快路径缓存判断与慢路径权威判断并存的形态，两条路径的判据要能由同一份规格生成或被同一组测试覆盖，而不是各写一份近似逻辑。
3. **校验失败发生在副作用之后时，失败语义要写全。** 这里新建后核对失败会 leave 队列存活，下一次调用命中它。任何"先做再查"的流程都应事先答完：失败时会留下什么状态、谁负责清理、何时可被后续调用复用。这类问题在 agent 生成的流程代码里极易被默认成"抛异常即无副作用"，而与真实实现不符。
