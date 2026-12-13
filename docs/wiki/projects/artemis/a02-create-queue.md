---
project: artemis
feature: create-queue
title: createQueue 重载链的默认值注入
page_type: feature
schema_version: 2
refs:
  - path: artemis-server/src/main/java/org/apache/activemq/artemis/core/server/impl/ActiveMQServerImpl.java
    symbols: [createQueue, isAutoDelete]
  - path: artemis-server/src/main/java/org/apache/activemq/artemis/core/server/impl/QueueConfigurationUtils.java
    symbols: [applyDynamicDefaults, applyStaticDefaults]
  - path: artemis-commons/src/main/java/org/apache/activemq/artemis/api/core/QueueConfiguration.java
    symbols: [QueueConfiguration, setAddress, isDurable]
  - path: artemis-server/src/main/java/org/apache/activemq/artemis/core/server/impl/QueueFactoryImpl.java
    symbols: [createQueueWith, lastValueKey]
  - path: artemis-server/src/main/java/org/apache/activemq/artemis/core/settings/impl/HierarchicalObjectRepository.java
    symbols: [getMatch, merge]
  - path: artemis-server/src/main/java/org/apache/activemq/artemis/core/settings/impl/AddressSettings.java
    symbols: [getDefaultMaxConsumers, isAutoDeleteCreatedQueues, getDefaultRingSize]
---

# createQueue 重载链的默认值注入

## 先讲个场景

你接手一个老项目，代码里有这么一行：`server.createQueue(addr, RoutingType.ANYCAST, name, null, true, false)`。六个参数，意思大概是"建一个持久队列"。跑起来一切正常，直到某天运维要求给这个地址加一条 `max-consumers=20` 的地址策略，限制消费者数量。你改了 `broker.xml`，重启，然后发现——**限制没生效**。队列照旧可以被三十个消费者同时连上。

你去翻文档，文档说 `max-consumers` 是队列属性；你去翻配置，配置里明明白白写了 `address-setting match="orders.#"` 下有 `max-consumers`。两边都对，但那个六参数的重载压根没打算读地址策略——它只把 `durable` 和 `temporary` 传了下去，`maxConsumers` 走的是另一条硬编码路径。你以为"配置了就会生效"，实际是"这个 API 版本没有为 `maxConsumers` 留注入口"。

这就是 Artemis 的 `createQueue` 面临的问题：它有两套完全不同的调用者。一套是十几年前就写死的旧客户端与旧内部代码，调用点用的是六个参数、九个参数、二十一个参数的短签名；另一套是新的管理接口与 `broker.xml` 部署路径，用一个 `QueueConfiguration` 对象把二十多个字段一次说完。短签名不可能有地方放 `groupBuckets`、`lastValueKey`、`nonDestructive` 这些后来才发明的字段，可这些字段又必须有值——否则队列行为就取决于类字段是不是 null。

Artemis 的解法是**在重载链上注水**：每一个旧重载在委托给"参数更多一点"的那个重载之前，先从 `AddressSettings` 里按地址匹配一次，把这次调用没提到的字段用配置值补上，再往下传。一路补下去，参数表越来越长，直到最后一个把所有字段都变成显式参数的方法；它再把这一长串打包成一个 `QueueConfiguration`，交给真正的终端方法。终端方法只做两件事：检查能不能建（重名、地址、路由类型），然后把还是 null 的字段补成静态默认值，最后落盘、注册、回调。

看懂这条链之后，那个"配置不生效"的困惑就有了确切答案：不生效不是配置错了，而是你调的那个重载**本来就不经过注水**。同理，`createQueue(QueueConfiguration)` 和短签名重载对同一个队列算出来的 `autoDelete` 可能不同——因为一个在重载层就把值定死了，另一个留到终端层按"字段是否为 null"才补。这一页讲的就是这条链的每一环：谁补哪个字段、补的顺序为什么不能反、以及三层默认值各自回答什么问题。

## 一句话职责

`ActiveMQServerImpl` 用一个 21 个方法的 `createQueue` 家族，把"调用者只说了六个参数"和"队列有二十多个可配置字段"这两件事接起来：18 个旧重载里 11 个从 `AddressSettings` 直读一批字段并向下补参数、7 个只做参数搬移，1 个 26 参桥接重载把参数表折成 `QueueConfiguration`，2 个入口方法接收现成的 `QueueConfiguration`；终端方法 `createQueue(QueueConfiguration, boolean)` 负责查重、补动态默认、必要时建地址、生成 ID、造队列、落绑定、注册管理、触发插件与回调——**默认值按"来源"分三层注入（重载层直读、动态默认按地址匹配、静态默认按常量），每层只填空值，越靠后越兜底**。

## 机制是什么

### 它解决什么

三个具体问题，每个都对应一类真实故障：

1. **旧 API 没有存放新字段的位置**。`createQueue(address, routingType, queueName, filter, durable, temporary)` 这个签名在 `maxConsumers` 被发明之前就存在了，改签名等于破坏二进制兼容。Artemis 的选择是不改签名、在方法体里补：这一层先从 `getAddressSettingsRepository().getMatch(...)` 拿到该地址的 `AddressSettings`，再调"多三个参数"的那个重载。于是老调用方不用改一行代码，只要在 `broker.xml` 里配了地址策略，`maxConsumers` 就自动跟上。
2. **同一个字段有四个可能的来源，必须定义优先级**。一个队列的 `maxConsumers` 可能来自：调用方显式传的、`address-setting` 里配的、`QueueConfiguration` 里预置的、编译期常量兜底的。四个来源必须有序，否则"我明明传了 5，结果生效 20"。Artemis 用的规则极简：**显式传的永远赢；地址策略只填空；常量只填还是 null 的**。这条规则在 `QueueConfigurationUtils` 的两个方法名里就写着——`applyDynamicDefaults` 与 `applyStaticDefaults`，两个方法里每一个 `if` 都是 `if (config.getX() == null)`。
3. **`broker.xml` 里部署的队列与客户端动态创建的队列，回收策略必须不同**。前者是管理员写进配置的，机器重启它还得在；后者是消费端临时建的，没人用了就该消失。这个差别不能靠调用方自觉传对，得由"这个队列是不是自动创建的"这一个布尔推导出来，代码里就是 `isAutoDelete(autoCreated, addressSettings)` 那三行。

### 它不解决什么

四条边界，误判率很高：

- **不保证旧重载与 `QueueConfiguration` 入口算出同样的值**。旧重载在**重载层**就把 `autoDelete`、`autoDeleteDelay`、`groupFirstKey`、`ringSize` 等从 `AddressSettings` 读出来并写进参数表，这些值往下传时已经是"非 null"，终端层的 `applyDynamicDefaults` 看到非 null 就跳过。而 `createQueue(QueueConfiguration)` 入口把这些字段留成 null，交给终端层按同样规则补。两条路的**规则相同、时机不同**，因此在 `AddressSettings` 于两次调用之间被热更新时，两条路会拿到不同结果。
- **不校验参数的语义合理性**。`maxConsumers = -1` 表示不限，`groupBuckets = -1` 表示按消费者数量自动分组，`ringSize = -1` 表示不启用环形队列——负数在这里是合法的哨兵值，不是错误。终端方法只检查名字非空、重名、地址是否存在、路由类型是否兼容，其余一概不判。传 `autoDeleteDelay` 为 0 与传 -1 的区别，代码不会告诉你。
- **不保证 `QueueConfiguration` 对象在调用后不被改动**。终端方法会 `setId(...)`、必要时 `setAddress(...)`（通过 `AddressInfo` 那条路），`applyDynamicDefaults` 会往里写十几个字段。如果你把同一个 `QueueConfiguration` 实例复用到第二次 `createQueue`，第二次看到的是一个**已经被填满**的配置对象——`applyDynamicDefaults` 全部跳过，等于沿用第一次的地址策略快照。想要干净复用必须先 `QueueConfiguration.of(config)` 复制。
- **不负责地址本身的完整生命周期**。终端方法在 `autoCreateAddress` 为真时会建地址，但它只做"没有就建、路由类型缺就补"这两件事；地址的删除、地址上的统计、`configDeleteAddresses` 这类策略全在 `removeAddressInfo` 那一侧，与 `createQueue` 无关。

### 上下游是谁

- **上游**：`ActiveMQServer` 接口声明了 21 个 `createQueue` 签名，其中 18 个标注 `@Deprecated`；`broker.xml` 的部署路径从 `deployQueuesFromListQueueConfiguration` 进来，先自己调一次 `applyDynamicDefaults`，再走 `createQueue(QueueConfiguration, boolean)`；管理接口从 `createQueue(QueueConfiguration)` 进来。
- **下游**：终端方法依次触碰 `PostOffice`（`getBinding` / `addBinding` / `getAddressInfo`）、`StorageManager`（`generateID` / `addQueueBinding` / `commitBindings` / `rollbackBindings`）、`QueueFactory`（`createQueueWith`）、`ManagementService`（`registerQueue`）、`MirrorController`（`createQueue`）。
- **邻居**：`AddressSettings` 是默认值的仓库，`HierarchicalObjectRepository.getMatch` 是它的查询实现，`ActiveMQDefaultConfiguration` 是最后一层常量。

<figure class="wiki-viz" data-viz="artemis-create-queue-overloads" data-kind="flow-chart" data-title="18 个旧重载怎么一路补参数汇到终端方法"></figure>

## 数据结构长什么样

### 一个字段一格：可空的三态

`QueueConfiguration` 有 32 个可空字段（`Long id`、`SimpleString name`、`SimpleString address`、`RoutingType routingType`、`SimpleString filterString`、`Boolean durable`、`SimpleString user`、`Integer maxConsumers`、`Boolean exclusive`、`Boolean groupRebalance`、`Boolean groupRebalancePauseDispatch`、`Integer groupBuckets`、`SimpleString groupFirstKey`、`Boolean lastValue`、`SimpleString lastValueKey`、`Boolean nonDestructive`、`Boolean purgeOnNoConsumers`、`Boolean enabled`、`Integer consumersBeforeDispatch`、`Long delayBeforeDispatch`、`Integer consumerPriority`、`Boolean autoDelete`、`Long autoDeleteDelay`、`Long autoDeleteMessageCount`、`Long ringSize`、`Boolean configurationManaged`、`Boolean temporary`、`Boolean autoCreateAddress`、`Boolean internal`、`Boolean _transient`、`Boolean autoCreated`、`Boolean fqqn`），全部用包装类型而不是基本类型。这不是风格问题，是这套机制的地基：**`null` 表示"调用方没说"，`false`/`0` 表示"调用方说了，就是不要"**。

`QueueConfigurationUtils.applyStaticDefaults` 的 javadoc 把理由写得很直白：静态默认值不直接写在 `QueueConfiguration` 的字段初始化里，因为 `null` 是"判断字段有没有被显式设置过"的唯一手段，管理操作序列化 JSON 时靠它决定哪些字段要省略。

但有五个字段在 getter 上偷了懒，直接给了默认值，绕过了这套三态：`isDurable()` 是 `Objects.requireNonNullElse(durable, true)`；`isTemporary()`、`isConfigurationManaged()`、`isInternal()`、`isTransient()`、`isAutoCreated()` 都是 `requireNonNullElse(x, false)`；`isAddressNull()` 则是直接判字段。对比之下 `isAutoCreateAddress()` 与 `isExclusive()` 返回的是**裸字段**，可以是 null。这个不对称是有后果的：`createQueue` 终端方法里有一行 `if (queueConfiguration.isAutoCreateAddress() || queueConfiguration.isTemporary())`，如果 `isAutoCreateAddress()` 还是 null，自动拆箱会抛空指针——它能安全，全靠上一行 `applyDynamicDefaults` 把 `autoCreateAddress` 填满了。这就是"默认值注入"不是锦上添花而是**前置条件**的地方。

### 三层默认值的来源

| 层 | 方法 | 值从哪来 | 何时生效 | 覆盖范围 |
|---|---|---|---|---|
| 重载层 | 18 个旧 `createQueue` | `AddressSettings` 直读 | 进参数表之前 | 17 个字段（见下） |
| 动态层 | `applyDynamicDefaults` | `getMatch(地址)` 的 `AddressSettings` | 终端方法查重之后 | 18 个字段，只填 null |
| 静态层 | `applyStaticDefaults` | `ActiveMQDefaultConfiguration` 常量 | `QueueImpl` 构造与日志解码 | 19 个字段，只填 null |

重载层补的 17 个字段是：`maxConsumers`、`purgeOnNoConsumers`、`autoCreateAddress`、`routingType`、`exclusive`、`groupRebalance`、`groupBuckets`、`groupFirstKey`、`lastValue`、`lastValueKey`、`nonDestructive`、`consumersBeforeDispatch`、`delayBeforeDispatch`、`ringSize`、`autoDelete`、`autoDeleteDelay`、`autoDeleteMessageCount`。

动态层补的 18 个字段多一个 `groupRebalancePauseDispatch`（重载层从不补它，所以短签名重载建出来的队列，`groupRebalancePauseDispatch` 永远走动态层），并且 `autoDelete` 那条判断比重载层复杂——它多了 `!config.isConfigurationManaged()` 这一项短路条件。

静态层补的 19 个字段与动态层那 18 个大面积重叠，两处不对称值得记：`enabled` 与 `internal` 只有静态层补，`AddressSettings` 里没有"默认启用"这种配置项；反过来 `autoCreateAddress` 只有动态层补，`ActiveMQDefaultConfiguration` 里没有对应的常量，所以它一旦遗漏就会在终端方法的自动拆箱处炸掉。

### 落到常量上的具体数值

静态层的兜底值不是随手写的，它们决定了"什么都不配"时的行为：

| 常量 | 值 | 含义 |
|---|---|---|
| `DEFAULT_MAX_QUEUE_CONSUMERS` | -1 | 消费者数量不限 |
| `DEFAULT_GROUP_BUCKETS` | -1 | 分组桶按消费者数量自动取 |
| `DEFAULT_RING_SIZE` | -1 | 不启用环形队列 |
| `DEFAULT_EXCLUSIVE` | false | 非独占队列 |
| `DEFAULT_LAST_VALUE` | false | 不是 last-value 队列 |
| `DEFAULT_LAST_VALUE_KEY` | null | 没有 last-value 键 |
| `DEFAULT_NON_DESTRUCTIVE` | false | 消费即删（非破坏性关闭） |
| `DEFAULT_PURGE_ON_NO_CONSUMERS` | false | 无消费者时不清空 |
| `DEFAULT_ENABLED` | true | 启用 |
| `DEFAULT_INTERNAL` | false | 不是内部队列 |
| `DEFAULT_QUEUE_AUTO_DELETE` | true | 自动创建的队列可回收 |
| `DEFAULT_CREATED_QUEUE_AUTO_DELETE` | false | 手工创建的队列不回收 |
| `DEFAULT_QUEUE_AUTO_DELETE_DELAY` | 0 | 无延迟 |
| `DEFAULT_QUEUE_AUTO_DELETE_MESSAGE_COUNT` | 0 | 无消息数门槛 |
| `DEFAULT_CONSUMERS_BEFORE_DISPATCH` | 0 | 立即分发 |
| `DEFAULT_DELAY_BEFORE_DISPATCH` | -1 | 不延迟分发 |
| `DEFAULT_GROUP_REBALANCE` | false | 不重平衡 |
| `DEFAULT_GROUP_FIRST_KEY` | null | 没有分组首键 |
| `DEFAULT_ROUTING_TYPE` | MULTICAST | 默认组播 |

注意 `AddressSettings` 自己的 getter 也是这层兜底的一部分：`getDefaultMaxConsumers()` 返回 `requireNonNullElse(defaultMaxConsumers, ActiveMQDefaultConfiguration.getDefaultMaxQueueConsumers())`。也就是说动态层读到的永远不是 null，而是一个具体值——"配置里没写"与"配置里写了 -1"在动态层结束之后无法区分。这是三层注水最实质的代价：**可追溯性在第二层就丢了**。

## 怎么实现的

### 第一步：18 个旧重载里，11 个补值、7 个只搬参数

重载链不是自动生成的，是手写出来的 18 个方法体。其中 11 个的共同骨架是两句：

```java
AddressSettings as = getAddressSettingsRepository().getMatch(address == null ? queueName.toString() : address.toString());
return createQueue(/* 原参数 + 从 as 读出来的一串 */);
```

另 7 个（九参、二十参、二十一/二十二参的 `SimpleString` 版、十一参、二十三参的 `AddressInfo` 版、26 参 `SimpleString` 版）没有 `getMatch` 调用，是纯适配器：补 `null`、补 `false`、补 `user`，或者把散装参数按顺序重排后往下传。所以"18 个重载"听起来像 18 处注水，实际注水点只有 11 处。按每个注水点读了几项排序，可以分成四档，实测 11 个注水点读的项数是 **1 / 1 / 1 / 2 / 2 / 3 / 3 / 8 / 10 / 10 / 12**：

- **只补 3 项**：最老的两个（六参数与七参数版本）只读 `as.getDefaultMaxConsumers()`、`as.isDefaultPurgeOnNoConsumers()`、`as.isAutoCreateAddresses()`。六参版本往下调九参版本；七参版本把 `user` 一起带上、调十一参版本（第 8 个参数 `autoCreated` 传 `false`）。注意这两个方法**不补 `routingType`**——它们的 `routingType` 是调用方传进来的，所以旧代码里那个 `RoutingType.ANYCAST` 就是最终值，地址策略里的 `default-queue-routing-type` 对它们无效。
- **只补 1 项**：`createQueue(address, queueName, filter, durable, temporary)` 这个五参数版本只读 `as.getDefaultQueueRoutingType()`（链式调在 `getMatch(...)` 的返回值上，没有先赋给局部变量 `as`），用来填 `routingType`，然后调回上面那个六参数版本。也就是说这条路上 `routingType` 来自地址策略，`maxConsumers` 等三项来自第二次 `getMatch`——**同一个地址被匹配了两次**。这是链式注水的直接痕迹：每一环只负责自己那一批字段，不试图一次补全。
- **补 8 到 12 项**：中段的四个重载（十三参、十五参、十参与十二参的 `AddressInfo` 版）把 `exclusive`、`groupRebalance`、`groupBuckets`、`lastValue`、`lastValueKey`、`nonDestructive`、`consumersBeforeDispatch`、`delayBeforeDispatch`、`autoDelete`、`autoDeleteDelay`、`autoDeleteMessageCount` 逐步加进来。每加一个字段就多一个重载版本，这是 Java 没有命名参数与默认参数的代价。
- **补 1 到 2 项但参数表已经接近最长**：二十一到二十五参的四个重载只补 `groupFirstKey` 与 `ringSize` 这两项里的一到两项，其余字段全靠调用方。这是整个链上最反直觉的一点——**参数表长度与注水项数没有关系**：26 参的 `SimpleString` 版一项都不补，24 参的反倒补两项。所以"参数最多 = 默认值最全"这个直觉在这里是错的。

把 11 个注水点读过的字段去重，一共 17 个，正好覆盖 `applyDynamicDefaults` 那 18 项里除 `groupRebalancePauseDispatch` 之外的全部——`groupRebalancePauseDispatch` 是后来加的字段，重载层没有对应的旧签名，只能靠动态层补。

这里有个容易读漏的分叉：`SimpleString address` 的全参数重载不是直接调另一个全参数重载，它先 `new AddressInfo(address).addRoutingType(routingType)`，再调 `AddressInfo` 版本。所以"地址对象"是在这一层被造出来的，而 `AddressInfo` 版本又会把 `addrInfo.getName()` 与 `addrInfo.getRoutingType()` 拆回两个字段交给桥接重载。绕这一圈的原因写在桥接重载的签名里——它收的是 `AddressInfo`，因为它要同时覆盖"地址已存在（带 id 与路由类型集合）"与"地址待创建（只有一个名字）"两种情形。

### 第二步：地址为 null 时用队列名去匹配

18 个重载里几乎每一个都写了同一句三元表达式：`address == null ? queueName.toString() : address.toString()`。这不是防御性编程，是**唯一让 `createQueue(name, ...)` 这种单参形态能工作**的地方。

`QueueConfiguration.getAddress()` 本身已经做了这个兜底：`Objects.requireNonNullElse(address, getName())`。所以理论上重载层可以直接写 `queueConfiguration.getAddress()`，但它写的是三元表达式——因为重载层的参数是散装的，还没有 `QueueConfiguration` 对象，`queueName` 是唯一可用的身份信息。

这条兜底带来一个可观察的后果：`createQueue(null, routingType, "orders.europe", ...)` 会用 `"orders.europe"` 去匹配地址策略。如果 `broker.xml` 里配的是 `address-setting match="orders.#"`，这次匹配能命中；如果配的是 `match="orders.europe"` 的精确项，也能命中。但如果地址其实叫 `orders`、队列叫 `orders.europe`（地址与队列同名但不同层），这条匹配就会取到 `orders.europe` 的策略而不是 `orders` 的——**调用方以为自己在给 `orders` 地址建队列，实际拿到的是 `orders.europe` 的默认值**。唯一的规避方式是显式传 `address`，别依赖 null。

另外注意 `getMatch` 的入参是 `String`，重载层从 `SimpleString` 转一次、桥接层又从 `AddressInfo` 转一次，中间没有任何规范化。`HierarchicalObjectRepository.getMatch` 内部会先跑 `matchModifier.modify(match)` 再查缓存，地址策略的 modifier 负责把匹配键规范化——这一层是地址通配匹配的地盘，不是默认值注入的。

### 第三步：桥接重载把 26 个参数折成 QueueConfiguration

`createQueue(AddressInfo addrInfo, SimpleString queueName, ..., boolean configurationManaged, long ringSize)` 这个 26 参方法是全链唯一的"参数表 → 对象"转换点。它的方法体是一条 25 个 `set` 的链式调用 `QueueConfiguration.of(queueName).setAddress(...).setRoutingType(...)...`，最后以 `setRingSize(ringSize), ignoreIfExists);` 收尾，把对象交给 `createQueue(QueueConfiguration, boolean)`。26 个入参对应 25 个 `set`，差的那一个是 `ignoreIfExists`——它不是队列属性，而是终端方法的第二个参数。

三个细节值得单独看：

1. `setAddress(addrInfo == null ? null : addrInfo.getName())` —— 传 `null` 而不是跳过。`setAddress` 内部会判 `CompositeAddress.isFullyQualified(address)`，如果传的是 `"orders::europe"` 这种全限定名，它会**顺手把 `name` 也改掉**并把 `fqqn` 置真。所以桥接层这里传 null 是安全的：`getAddress()` 稍后会回退到 `name`。
2. `setRoutingType(addrInfo == null ? null : addrInfo.getRoutingType())` —— 又传 null。这意味着即使调用方在 `AddressInfo` 上挂了路由类型集合，桥接层只取"单一路由类型"这一个字段；地址的多路由类型由终端层的 `updateAddressInfo` 单独处理。
3. `setTransient(transientQueue)` 而不是 `setTemporary`。这两个字段在 `QueueConfiguration` 里是分开的：`temporary` 决定队列是否随连接关闭而删除，`transient` 决定它的消费者引用计数用哪个管理器（`QueueImpl` 构造里 `isTransient()` 为真就 new `TransientQueueManagerImpl`）。重载链把 `temporary` 传下去、把 `transientQueue` 单独传，两者互不推导。

桥接层**不做任何默认值注入**，所有字段原样搬。它甚至没有 `getAddressSettingsRepository()` 调用——这是有意的：注水是重载层的职责，桥接层的职责只是"换一种数据结构表达同一组参数"。

### 第四步：终端方法的六道前置检查

`createQueue(QueueConfiguration, boolean)` 是唯一真正动状态的 `createQueue`。它的开头是六道检查，顺序不可换：

1. `final PostOffice postOfficeInUse = postOffice;` 先取局部快照，`if (postOfficeInUse == null) return null;` ——**返回 null，不抛异常**。这一句是上一页（两段初始化）与本页的交界：服务器还没过 `initialisePart1` 时，`createQueue` 静默失败。
2. `synchronized (postOfficeInUse)` ——锁的是邮局对象，不是服务器。所以 `createQueue` 与 `createSharedQueue`、`deployQueuesFromConfiguration` 之间是串行的，但与 `stop()` 不互斥。
3. `if (name == null || name.isEmpty()) throw invalidQueueName(...)` ——名字是唯一强制的字段。
4. `final Binding rawBinding = postOfficeInUse.getBinding(name);` ——查重。非空且类型不是 `LOCAL_QUEUE`（比如是 diverts 或 bridge 的绑定）时抛 `bindingAlreadyExists`，把已有绑定的管理字符串带出来。是队列绑定时，`ignoreIfExists` 为真则**先 `setSwept(false)` 再返回已有队列**，为假则抛 `queueAlreadyExists`。
5. **只有通过查重，才轮到 `QueueConfigurationUtils.applyDynamicDefaults(queueConfiguration, addressSettingsRepository.getMatch(queueConfiguration.getAddress().toString()))`**。这个位置很关键：命中"已存在且忽略"的那条路**完全不会改写入参对象**，所以把一个配置对象重复传给 `createQueue(config, true)` 不会累积副作用。
6. 地址与路由类型的判定（下一小节展开），之后才是插件与落盘。

第 4 步那个 `setSwept(false)` 值得单独说：它是"重复创建被忽略"时唯一的状态变更。自动删除的扫描器会给长期无消费者的队列置 `swept` 标记，重复 `createQueue` 相当于宣告"这个队列还有人要"，所以要清掉标记——否则队列可能在你刚"确保它存在"之后被回收掉。

### 第五步：applyDynamicDefaults 只补 null

这个方法是整条链的核心，18 个 `if (config.getX() == null)` 排成一列。它做的事可以用一句话概括：**按字段声明顺序，把每个仍是 null 的字段从 `AddressSettings` 取一个具体值填进去**。

字段清单与取值来源：`maxConsumers` 取 `as.getDefaultMaxConsumers()`；`exclusive` 取 `as.isDefaultExclusiveQueue()`；`groupRebalance` 取 `as.isDefaultGroupRebalance()`；`groupRebalancePauseDispatch` 取 `as.isDefaultGroupRebalancePauseDispatch()`；`groupBuckets` 取 `as.getDefaultGroupBuckets()`；`groupFirstKey` 取 `as.getDefaultGroupFirstKey()`；`lastValue` 取 `as.isDefaultLastValueQueue()`；`lastValueKey` 取 `as.getDefaultLastValueKey()`；`nonDestructive` 取 `as.isDefaultNonDestructive()`；`consumersBeforeDispatch` 取 `as.getDefaultConsumersBeforeDispatch()`；`delayBeforeDispatch` 取 `as.getDefaultDelayBeforeDispatch()`；`ringSize` 取 `as.getDefaultRingSize()`；`routingType` 取 `as.getDefaultQueueRoutingType()`；`purgeOnNoConsumers` 取 `as.isDefaultPurgeOnNoConsumers()`；`autoCreateAddress` 取 `as.isAutoCreateAddresses()`；`autoDeleteDelay` 取 `as.getAutoDeleteQueuesDelay()`；`autoDeleteMessageCount` 取 `as.getAutoDeleteQueuesMessageCount()`。

剩下那一个是 `autoDelete`，它的表达式最长：

```java
if (config.isAutoDelete() == null) {
   config.setAutoDelete(!config.isConfigurationManaged() && ((config.isAutoCreated() && as.isAutoDeleteQueues()) || (!config.isAutoCreated() && as.isAutoDeleteCreatedQueues())));
}
```

拆开看是三层：`configurationManaged` 为真则整条为假（配置管理的队列不许自动删）；否则看 `autoCreated`——自动创建的读 `as.isAutoDeleteQueues()`，手工创建的读 `as.isAutoDeleteCreatedQueues()`。这两个配置项的常量默认值正好相反：`DEFAULT_AUTO_DELETE_QUEUES` 是 `true`，`DEFAULT_AUTO_DELETE_CREATED_QUEUES` 是 `false`。所以"什么都不配"时，自动建的队列会被回收、手工建的不动，符合直觉。

重载层有一个等价的简化版，就是那个 `static boolean isAutoDelete(boolean autoCreated, AddressSettings addressSettings)`：

```java
return autoCreated ? addressSettings.isAutoDeleteQueues() : addressSettings.isAutoDeleteCreatedQueues();
```

两者**不等价**：重载版没有 `!isConfigurationManaged()` 这一项。因为短签名重载根本不接受 `configurationManaged` 参数，它建出来的队列 `configurationManaged` 永远是 null（getter 回退成 false），这一项恒真，写不写一样。这个"看起来冗余"的差异恰好说明了为什么两个方法要分开写，而不是重载层直接调 `applyDynamicDefaults`——重载层拿到的是散装参数，没有对象可补。

<figure class="wiki-viz" data-viz="artemis-queueconfig-param-groups" data-kind="struct-layout" data-title="全参数 createQueue 的二十六个参数怎么分组"></figure>

### 第六步：地址与路由类型的自动创建

补完默认值，`routingType` 一定非 null 了（动态层最后一手是 `as.getDefaultQueueRoutingType()`，它自己又有 `DEFAULT_ROUTING_TYPE = MULTICAST` 兜底）。接下来是四分支的地址判定：

- `autoCreateAddress || temporary` 为真且地址不存在：`addAddressInfo(new AddressInfo(address, routingType).setAutoCreated(true).setTemporary(temporary).setInternal(internal))`。注意这里把 `temporary` 与 `internal` 一起灌进 `AddressInfo`——所以一个 `internal` 队列会连带建出一个 `internal` 地址，管理接口里查不到它。
- `autoCreateAddress || temporary` 为真且地址存在、但路由类型集合里没有本次的 `routingType`：先 `EnumSet.copyOf(info.getRoutingTypes())` 复制一份（`getRoutingTypes()` 返回的集合可能是不可变的），加进新类型，再 `updateAddressInfo(name, routingTypes)`。**只有这一条路会往已有地址上加路由类型**。
- 两者都不为真且地址不存在：抛 `addressDoesNotExist`。这是"严格模式"——`auto-create-addresses=false` 时，不先建地址就别想建队列。
- 地址存在但路由类型不兼容：抛 `invalidRoutingTypeForAddress`，把请求的类型、地址名、已有类型集合都带出来。

这四条分支的顺序解释了为什么 `autoCreateAddress` 必须在第五步被补上：它的值直接决定这里是"抛异常"还是"顺手建地址"。如果它留在 null，`isAutoCreateAddress() || isTemporary()` 会拆箱失败。

### 第七步：插件、镜像、ID 与 filter

地址判定之后是四件事，全都有开关：

1. `if (hasBrokerQueuePlugins()) callBrokerQueuePlugins(plugin -> plugin.beforeCreateQueue(queueConfiguration));` ——此时配置对象已经补满默认值，插件看到的是最终值而不是调用方传的原始值。
2. `if (mirrorControllerService != null && !queueConfiguration.isInternal()) mirrorControllerService.createQueue(queueConfiguration);` ——内部队列不镜像，否则镜像会镜像自己。
3. `queueConfiguration.setId(storageManager.generateID());` ——队列 ID 由存储管理器发号，因为它是日志里绑定记录的键。
4. `Filter filter = FilterImpl.createFilter(queueConfiguration.getFilterString());` ——注释写着"preemptive check to ensure the filterString is good"。**先建 filter 再建队列**：如果过滤表达式写错，这一步就抛，此时还没有产生任何 ID 或绑定，失败是干净的。这个顺序是刻意的，反过来的话就得回滚已落盘的东西。

### 第八步：队列实例化时再补一层静态默认

`queueFactory.createQueueWith(queueConfiguration, pagingManager, filter)` 是个静态分派点，它做三件事：

- `validateState(config)` 再查一遍名字与地址非空（`QueueFactoryImpl` 不信任调用方）。
- `getPageSubscription(...)`：`pagingManager.getPageStore(address)` 拿到分页存储，非 null 就 `createSubscription(id, filter, durable)`。**这里用的是第 7 步生成的队列 ID**，所以 ID 必须在此之前就位。
- 按 `lastValueKey(config)` 的返回值二选一造实现类：非 null 就 `new LastValueQueue(...)`，否则 `new QueueImpl(...)`。`lastValueKey` 这个私有方法的逻辑是：`lastValueKey` 字段非空且非空串就用它；否则看 `isLastValue()`，为真就用 `Message.HDR_LAST_VALUE_NAME`；都为假返回 null。**也就是说 `lastValue=true` 但没给 key 时，会自动用默认消息头作为 key**——这是重载层与动态层都看不出来的第三处默认。

`QueueImpl` 构造函数第一件事是 `this.queueConfiguration = QueueConfiguration.of(queueConfiguration)`——**复制一份**，然后在新副本上 `QueueConfigurationUtils.applyStaticDefaults(this.queueConfiguration)`。复制这一步很重要：终端方法手里的对象、插件拿到的对象、队列内部持有的对象是三个不同的实例，队列内部的静态填充不会污染调用方的配置。这也解释了为什么 `applyStaticDefaults` 能安全地在 `QueueImpl` 里调——它只动自己的副本。

静态填充覆盖 19 个字段，其中 `enabled` 与 `internal` 是动态层不管的；`maxConsumers`、`routingType`、`exclusive` 等在动态层已经填过的字段，到这里全是非 null，`applyStaticDefaults` 全部跳过——**两层方法可以叠加调用而不冲突，因为它们用同一套"只补 null"规则**。

还有第四个调用点：`PersistentQueueBindingEncoding.decode` 在从日志里读回一条绑定记录之后也调 `applyStaticDefaults(config)`。原因是日志编码是按版本演进的，老版本写下的记录缺少后加的字段，读回来是 null。这里是"向后兼容的填空"——注意它补的是**静态**默认值，不是动态的：重启之后地址策略可能已经改了，但一条已经落盘的队列不应该因为配置变更而改变行为。

### 第九步：绑定落盘与失败回滚

队列对象造好之后：

```java
final QueueBinding localQueueBinding = new LocalQueueBinding(queue.getAddress(), queue, nodeManager.getNodeId());
```

`nodeManager.getNodeId()` 在这里被读——上一页强调过它必须非 null，这里就是消费点。一个 null 节点 ID 会被原样写进绑定记录，日志回放时那条绑定就不知道属于哪个节点。

然后是"先写日志再进内存"的顺序：`durable` 为真时 `txID = storageManager.generateID()`，`storageManager.addQueueBinding(txID, localQueueBinding)` 写日志；接着 `postOfficeInUse.addBinding(localQueueBinding)` 把绑定挂进内存表；成功则 `commitBindings(txID)`。

顺序反过来（先进内存再写日志）会在写日志失败时留下一个只在内存里存在的绑定——`addBinding` 里面会往集群发通知，别的节点已经开始往这个队列路由消息了，而日志里没有它，重启即丢。所以这里选了"日志先行"。

失败分支的清理三步都写在 `catch` 里：`rollbackBindings(txID)`（仅 durable）、`queue.close()`、`finally` 里 `queue.getPageSubscription().destroy()`。最后那个 `finally` 套在 `queue.close()` 外层而不是内层，是保证**即使 close 抛异常，分页订阅也会被销毁**——分页订阅持有游标与文件句柄，漏掉就是磁盘句柄泄漏。整个清理块自己也被 `try/catch (Throwable ignored)` 包着并只打 debug 日志，因为此时正在往外抛原始异常，清理失败不该掩盖它。

### 第十步：管理注册与事后回调

绑定成功之后是三件"外面看得见"的事：

1. `managementService.registerQueue(queue, queue.getAddress(), storageManager)` ——注册 MBean。**在绑定之后**，因为管理接口上的队列列表就是绑定表。
2. `copyRetroactiveMessages(queue)` ——读 `getMatch(address).getRetroactiveMessageCount()`，大于 0 才动作：定位 `ResourceNames.getRetroactiveResourceQueueName(...)` 那个内部队列，`rerouteMessages(targetQueue.getName(), targetQueue.getFilter())` 把历史消息搬过来。这是"队列后建也能收到之前的消息"的实现，它依赖地址策略里的 `retroactive-message-count`，是**唯一在创建之后还会读取一次地址策略**的步骤。
3. `if (hasBrokerQueuePlugins()) callBrokerQueuePlugins(plugin -> plugin.afterCreateQueue(queue));` 然后 `callPostQueueCreationCallbacks(queue.getName());` ——插件拿到队列对象，回调只拿到队列名。

注意事后回调拿的是**名字**而不是队列对象，而 `postQueueCreationCallbacks` 是个 `ConcurrentHashMap.newKeySet()`。用名字做入参意味着回调必须自己再查一次队列，也意味着如果回调里把队列删了，后面注册的其他回调会查不到——这个风险由回调自己承担。

### 第十一步：部署路径为什么要自己先调一次

`deployQueuesFromListQueueConfiguration` 是 `broker.xml` 的回放路径，它对每条配置做四件事：

1. 若传入了默认地址且 `config.isAddressNull()`，`config.setAddress(address)` 先补地址。
2. `QueueConfigurationUtils.applyDynamicDefaults(config, getMatch(config.getAddress().toString()))` 先补一轮动态默认。
3. `config.setAutoCreateAddress(true)` 强制打开地址自动创建——配置文件里声明的队列，它所属的地址理应存在。
4. 用 `locateQueue(name) != null && 地址相同` 判重：命中就 `setConfigurationManaged(true)`、`applyStaticDefaults(config)`、`updateQueue(config, true)`；没命中才 `createQueue(config.setTemporary(false).setTransient(false).setAutoCreated(false).setConfigurationManaged(true).setAutoCreateAddress(true), false)`。

第 2 步和第 4 步里那次 `setConfigurationManaged(true)` 的先后顺序造成一个真实的不对称：`applyDynamicDefaults` 是在第 2 步跑的，那时 `configurationManaged` 还是 null（getter 回退 false），所以 `!isConfigurationManaged()` 这一项没有起到"配置管理的队列不许自动删"的作用；等第 4 步把它置真时，`autoDelete` 已经在第 2 步定型了（`autoCreated` 为 null，回退 false，于是取 `isAutoDeleteCreatedQueues()`，常量默认 false）。结果是"配置里声明的队列默认不自动删"——**结论正确，但成立的理由与那句 `!configurationManaged` 无关**。如果有人把 `auto-delete-created-queues` 配成 true，`broker.xml` 里的队列就会变成可自动回收，尽管它们 `configurationManaged` 是 true。这是读这段代码最容易得出错误因果的地方。

第 4 步里那四个 `setXxx(false/true)` 也是有意为之：配置文件声明的地址队列是静态的，不该继承调用方可能带进来的 `temporary`/`transient`/`autoCreated`——它们是 `broker.xml` 解析出来的默认 null，但显式置为 `false` 比依赖 null 更抗未来改动。

### 第十二步：为什么静态默认不写进 QueueConfiguration

`QueueConfiguration` 的字段初始化全是空白，一个默认值都不给（除了 `MIRROR_ADDRESS` 这种常量）。`applyStaticDefaults` 的 javadoc 给了原因：如果字段一构造就有值，就再也分不清"用户传了这个值"与"这是默认值"，管理操作回传 JSON 时会把所有字段都写上，前端与运维脚本看到的是二十多个看起来被显式配置过的字段。

这个取舍的代价写在类型上：每个使用点都必须假设字段可能是 null。`createQueue` 终端方法靠 `applyDynamicDefaults` 保证；`QueueImpl` 靠构造里的 `applyStaticDefaults` 保证；`PersistentQueueBindingEncoding` 靠解码后的 `applyStaticDefaults` 保证。**三处调用点各自负责自己那一侧的"补满"**，没有一个统一入口保证"任何进入业务代码的 `QueueConfiguration` 都非空"。这就是为什么 `applyDefaults`（动态+静态一起调）这个组合方法在 `artemis-server` 模块里查不到调用点——服务器路径从来不需要"一次补满"，它需要的是**在正确的时刻补正确的那一层**。

顺带一个反例：`queueQuery(name)` 在队列不存在时会 `QueueConfiguration.of(realName).setAddress(addressName)` 造一个空配置，然后 `applyDynamicDefaults(config, addressSettings)`，用补满后的配置回答"如果这个队列存在，它会长什么样"。这里只补动态层、不补静态层，因为管理查询关心的是"地址策略会给什么值"，而 `enabled`/`internal` 这类静态字段对一个假想队列没有意义。

## 一次操作里数据怎么变

拿三个真实调用对比，地址 `orders.*` 上配了 `default-max-consumers=20`、`default-exclusive-queue=false`、`auto-delete-created-queues=false`、`default-ring-size=-1`，其余不配。

| 调用 | 补值发生的位置 | `maxConsumers` | `exclusive` | `autoDelete` | `routingType` |
|---|---|---|---|---|---|
| 六参重载 | 重载层补 3 项，动态层补余下 | 20 | false | false | 调用方传入 |
| 五参重载 | 先用 `default-queue-routing-type` 补 `routingType`，再落到六参重载 | 20 | false | false | 地址策略值 |
| `createQueue(QueueConfiguration.of("q").setAddress("orders.1"))` | 只有动态层 + 静态层 | 20 | false | false | 地址策略值 |
| 同上但 `.setMaxConsumers(5)` | 动态层跳过该项 | 5 | false | false | 地址策略值 |

两处值得盯住：

**`autoDelete` 在三条路上都是 false，但理由不同**。短签名重载在重载层就用 `isAutoDelete(autoCreated, as)` 算出来了，其中 `autoCreated` 是参数表里的 false，所以取 `isAutoDeleteCreatedQueues()`；`QueueConfiguration` 入口在动态层用完整表达式算，`configurationManaged` 回退 false，`autoCreated` 回退 false，同样取 `isAutoDeleteCreatedQueues()`。两条路数值相同是因为 `configurationManaged` 恰好是 false——如果有一个调用方先 `setConfigurationManaged(true)` 再建队列，两条路就分叉了：重载层根本没有这个参数，动态层会因 `!true` 而为假。

**`routingType` 是唯一可能被三段不同机制决定的字段**：五参重载用 `getDefaultQueueRoutingType()` 把地址策略值写进参数表；`AddressInfo` 桥接层从 `addrInfo.getRoutingType()` 取；动态层只在它仍为 null 时补。同一次 `broker.xml` 部署里，`routingType` 往往在解析阶段就已设好，所以动态层那次补值根本不会执行——**"注水"这个词描述的是可能性，不是实际发生的次数**。

### 从 null 到非 null 的时序

一个只设了名字的配置对象，字段变化顺序是：

| 阶段 | 变化 |
|---|---|
| `QueueConfiguration.of("q")` | 全部 32 个字段为 null |
| 查重通过 | 无变化 |
| `applyDynamicDefaults` | 18 个字段从 null 变成 `AddressSettings` 的值 |
| 地址判定 | `AddressInfo` 可能新建或更新，配置对象不变 |
| `setId` | `id` 从 null 变成存储发号 |
| 桥接（若走旧重载） | 无变化（上游已填满） |
| `QueueImpl` 构造内部副本 | `enabled`、`internal`、`groupRebalancePauseDispatch` 等静态字段补齐 |
| 落盘绑定 | 配置对象不再变化 |

注意 `autoCreateAddress` 与 `temporary` 在动态层之后的组合决定了地址分支，而 `temporary` 不在动态层的 18 个字段里——它只能来自调用方或重载，永远不会被地址策略补。`isTemporary()` 的 getter 回退 false，所以"没传"等价于"false"。

还有一处时序细节容易看漏：`setId` 发生在 `applyDynamicDefaults` **之后**、`createQueueWith` **之前**。这个位置不是随意的——分页订阅在 `getPageSubscription` 里用 `queueConfiguration.getId()` 作为游标标识，如果 ID 还没生成就去取订阅，会拿一个 null 去建游标。而 ID 又必须在查重之后才发，否则每次"命中已存在"的调用都会白烧一个存储 ID。两个约束夹出来的窗口只有一行宽，写法上却没有任何注释提醒。

<figure class="wiki-viz" data-viz="artemis-autodelete-branch" data-kind="state-diff" data-title="autoDelete 的三项输入：自动建与手工建走不同分支"></figure>

## 关键取舍

### 取舍一：用 18 个手写重载换二进制兼容

代价非常具体：每新增一个队列字段，理想情况下要加一个新的重载版本（或者至少改一个已有的），否则老重载建出来的队列拿不到这个字段的注水。字段从十几个涨到二十几个，重载数量就从十几个涨到 18 个加两个入口。更麻烦的是**这些重载全都标了 `@Deprecated` 但一个都不能删**——删掉任何一个都是对外部客户端的破坏性变更，而它们的默认值行为必须永久保持，这意味着任何默认值策略的修正都不能"顺便"改重载层。

换成"只保留 `QueueConfiguration` 一个入口"会怎样：API 面干净得多，默认值只有一套规则、一个时机。但所有存量客户端与内部调用点（`deployQueue`、`createSharedQueue`、协议处理器里的自动建队列）都得改写成 builder 风格。**用 18 个几乎重复的方法体，换掉了对二进制接口的破坏**，这个代价换来的是 Artemis 能让 2010 年的客户端代码在今天的 broker 上跑出今天的行为。

### 取舍二：默认值分三层，可追溯性在第二层就丢了

代价是"这个队列的 `maxConsumers` 为什么是 20"这个问题在运行期几乎无法回答。`applyDynamicDefaults` 把 null 填成具体值之后，配置对象里已经看不出"这是调用方传的 20"还是"地址策略给的 20"。`QueueConfiguration` 的 `toString` 会把 32 个字段全打出来，但没有任何字段标注来源。

换成"每个字段记一个来源枚举"会怎样：可诊断性大幅提升，管理接口能直接告诉运维"这一项来自 address-setting orders.#"。但 32 个字段 × 来源枚举 = 32 个额外字段，`QueueConfiguration` 要进 journal 编码、要序列化进管理响应、要做 `equals`/`hashCode`，全是成本。而且来源只在创建那一刻有意义——重启后从日志读回的配置已经没有"来源"这个概念了。**用一个不可追溯的平坦结构，换掉了 26 个伴随字段与它们的编码兼容问题。**

### 取舍三：动态默认在创建时快照，不跟随地址策略热更新

代价是地址策略改动对已存在的队列无效。`applyDynamicDefaults` 只在 `createQueue` 里跑一次，之后队列持有的是一份**快照**。给 `orders.#` 加上 `default-max-consumers=20` 之后，已经建出来的 `orders.1` 队列仍是 -1，只有新建的队列才拿到 20。运维必须显式 `updateQueue` 或重建队列。

换成"每次读属性时现查地址策略"会怎样：热更新立刻生效，但每次 `getMaxConsumers()` 都要走一次 `HierarchicalObjectRepository.getMatch`，那是个带锁与缓存的 map 查找，而 `maxConsumers` 在消费者注册路径上被高频读。而且"队列的属性会随配置漂移"会让审计变得不可能——同一个队列在两次采样里可能给出不同配置。**用"配置改动需要重建队列"这个运维负担，换掉了读路径上的锁与配置漂移。**

### 取舍四：静态默认不在 `QueueConfiguration` 里做，三处调用点各自补

代价是"补满"这件事没有单一保证。终端方法依赖 `applyDynamicDefaults` 先跑过；`QueueImpl` 构造自己补一层；日志解码自己补一层。任何新的入口如果忘了补，就会在某个 `Boolean` 自动拆箱处炸掉（`isAutoCreateAddress()` 返回裸 `Boolean` 就是这种设计下的必然产物）。

换成"构造时就填满所有默认值"会怎样：调用点绝对安全，但 `null` 的语义就没了——管理接口无法区分"用户设了 false"与"默认就是 false"，JSON 序列化会把所有字段都吐出来，`QueueConfiguration` 的 `equals` 也会从"只比较显式设置过的字段"退化成"比较全部字段"。**用三处调用点各自负责，换掉了 `null` 这个信息位**——而 `null` 正是这套分层默认值机制能成立的前提。

## 边界与常见误解

**误解一：以为只要在 `broker.xml` 里配了地址策略，所有 `createQueue` 调用都会用上。** 实际取决于调的是哪个重载。最老的两个重载只从地址策略里读 3 项（`maxConsumers`、`purgeOnNoConsumers`、`autoCreateAddress`），`routingType` 由调用方传入，`groupBuckets`、`ringSize`、`lastValue` 等一概不读——它们往下调的那个重载也只补 12 项，剩下的靠动态层补，而动态层只在字段为 null 时才动手。所以"配置了却没生效"最常见的两个原因是：调的重载压根不读那一项，或者调用方自己传了一个非 null 的值把地址策略挡住了。

**误解二：以为 `createQueue` 一定会建出队列，失败会抛异常。** 实际 `postOffice` 为 null 时它**返回 null**，不抛、不打日志。这是上一页讲的"两段初始化之间"的后果：服务器还在 `initialisePart1` 之前，邮局字段还是 null。调用方如果只判异常不判返回值，会在很远的地方看到一个空指针。

**误解三：以为 `autoDelete` 只由 `auto-created` 一个布尔决定。** 实际表达式是 `!configurationManaged && ((autoCreated && autoDeleteQueues) || (!autoCreated && autoDeleteCreatedQueues))`——三个输入。`configurationManaged` 这一项的存在意味着：即使 `autoCreated` 为真、`auto-delete-queues` 也配了 true，一个配置管理的队列仍然不会被自动删除。而 `broker.xml` 部署路径里 `configurationManaged` 是在 `applyDynamicDefaults` **之后**才置真的，所以那条 `!configurationManaged` 的短路在创建路径上从未生效——这条队列之所以不被删，是因为 `autoCreated` 是 false 且 `auto-delete-created-queues` 默认 false，不是因为 `configurationManaged`。因果对不上但结论对得上，这是这段代码最容易读错的地方。

**误解四：以为 `lastValue=true` 就一定要配 `lastValueKey`。** 实际 `QueueFactoryImpl.lastValueKey(config)` 会在 key 为空时回退到 `Message.HDR_LAST_VALUE_NAME` 这个固定消息头。所以只设 `lastValue` 也能得到可用行为，用的是默认头而不是"没有 key 就退化成普通队列"。反过来：`lastValueKey` 非空但 `lastValue` 为 false 时，仍然会造 `LastValueQueue`——判据是 `lastValueKey(config) != null`，而它在 `lastValueKey` 有值时无条件返回该值。

**误解五：以为 `applyDynamicDefaults` 与重载层补的值一样多。** 实际重载层补 17 个字段，动态层补 18 个（多 `groupRebalancePauseDispatch`），且 `autoDelete` 的算法不同（重载层少了 `!configurationManaged` 这一项）。两个方法分开写的真正原因不是"一个给重载用一个给终端用"，而是**它们面对的数据结构不同**：重载层手上有散装参数，只能逐项往参数表里塞；动态层手上有对象，可以按"是否为 null"统一处理。

**误解六：以为 `createQueue(config)` 会修改传进来的对象。** 实际会——`applyDynamicDefaults` 往里写十几个字段，`setId` 写一个，地址自动创建时还可能 `setAddress`。真正不修改入参的是"已存在且 `ignoreIfExists`"那条路：它在 `applyDynamicDefaults` 之前就 return 了。所以把同一个配置对象复用给两次创建，第二次拿到的是"已经被上一次补满"的对象，地址策略的再次匹配全部跳过。

**误解七：以为地址不存在时 `createQueue` 一定会自动建。** 实际只在 `autoCreateAddress` 为真或 `temporary` 为真时才建。`autoCreateAddress` 来自调用方参数或地址策略的 `auto-create-addresses`（默认值在 `AddressSettings` 里）；`temporary` 则只可能来自调用方，永远不会被地址策略补。两者都假且地址不存在，抛 `addressDoesNotExist`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `artemis-server/.../core/server/impl/ActiveMQServerImpl.java` | `createQueue` | 21 个方法体：18 个旧重载（11 个注水、7 个搬参数）、1 个 26 参桥接折对象、2 个 `QueueConfiguration` 入口，以及终端方法的查重与落盘 |
| `artemis-server/.../core/server/impl/ActiveMQServerImpl.java` | `isAutoDelete` | 重载层专用的 `autoDelete` 推导，比重载动态层少 `configurationManaged` 一项 |
| `artemis-server/.../core/server/impl/QueueConfigurationUtils.java` | `applyDynamicDefaults` | 18 个 `if (null)`，按地址策略补值；`autoDelete` 的三输入表达式在此 |
| `artemis-server/.../core/server/impl/QueueConfigurationUtils.java` | `applyStaticDefaults` | 18 个 `if (null)`，用 `ActiveMQDefaultConfiguration` 常量兜底 |
| `artemis-commons/.../api/core/QueueConfiguration.java` | `QueueConfiguration` | 26 个包装类型字段与 `of` 工厂，`null` 即"未设置" |
| `artemis-commons/.../api/core/QueueConfiguration.java` | `setAddress` | 全限定名 `address::queue` 会被拆成两个字段并置 `fqqn` |
| `artemis-commons/.../api/core/QueueConfiguration.java` | `isDurable` | getter 级默认值的样本：`requireNonNullElse(durable, true)` |
| `artemis-server/.../core/server/impl/QueueFactoryImpl.java` | `createQueueWith` | 再造一层校验，取分页订阅，按 last-value 分派实现类 |
| `artemis-server/.../core/server/impl/QueueFactoryImpl.java` | `lastValueKey` | `lastValue` 无 key 时回退到 `Message.HDR_LAST_VALUE_NAME` |
| `artemis-server/.../core/settings/impl/HierarchicalObjectRepository.java` | `getMatch` | 精确 → 字面 → 通配排序，命中后缓存 |
| `artemis-server/.../core/settings/impl/HierarchicalObjectRepository.java` | `merge` | 多条匹配按 `Mergeable.mergeCopy` 逐字段合并，前者优先 |
| `artemis-server/.../core/settings/impl/AddressSettings.java` | `getDefaultMaxConsumers` | 动态层的取值点，自身再兜底到 -1 |
| `artemis-server/.../core/settings/impl/AddressSettings.java` | `isAutoDeleteCreatedQueues` | 手工队列的回收开关，常量默认 false |
| `artemis-server/.../core/settings/impl/AddressSettings.java` | `getDefaultRingSize` | 环形队列默认 -1，即不启用 |

## 参考

- [Apache Artemis 官方仓库](https://github.com/apache/artemis)：`artemis-commons` 的 `QueueConfiguration`、`artemis-server` 的 `QueueConfigurationUtils` 与 `ActiveMQServerImpl` 三处构成本文全部符号。
- [Apache ActiveMQ Artemis 文档](https://activemq.apache.org/components/artemis/documentation/)：地址与地址策略（address-setting）的配置语义，本文只展开它们在代码里的注水时机。
- [QueueConfiguration 源码](https://github.com/apache/artemis/blob/main/artemis-commons/src/main/java/org/apache/activemq/artemis/api/core/QueueConfiguration.java)：26 个可空字段与 getter 级默认值的原文，读 `isDurable` 与 `isAutoCreateAddress` 的对比最省力。
- [Artemis 地址与队列配置章节](https://activemq.apache.org/components/artemis/documentation/latest/address-model.html)：`auto-create-addresses`、`auto-delete-queues`、`auto-delete-created-queues` 三项策略的运维视角说明。

## 与主核 / AI 的关系

主核的建表没有"重载链"问题——它只有一个 `create_table` 入口，字段全在一条 DDL 里。对照这一页，五条工程启示：

1. **默认值必须声明"来源优先级"，否则就是隐式行为。** 这里的三层（显式 > 地址策略 > 常量）写在了代码结构里而不是文档里，代价是每条新路径都要重新推理一遍。给 agent 设计配置填充时，应把优先级变成可查询的元数据，而不是让它从 `if (null)` 的排列顺序里猜。
2. **"只填 null"是最省事也最危险的一条规则。** 省事在于它可以安全地叠加调用多层；危险在于运行时无法再区分"用户设的"与"默认填的"。主核的 `DEFAULT` 语义如果也要支持"显式设为默认值"，就必须有独立的 `is_set` 位，不能拿 null 兼职。
3. **入口数量与默认值时机成正比。** 21 个 `createQueue` 意味着 18 种不同的注水时机组合。合并入口不只是 API 美化，它直接把"默认值在何时生效"从 18 种可能性降成 1 种。agent 生成代码时倾向于为每种便利签名加一个重载，这条经验的成本要提前说清。
4. **默认值的填充顺序会改变语义，不只是改变数值。** `configurationManaged` 早一步或晚一步置真，`autoDelete` 的因果链就完全不同——而两种顺序给出的默认结果恰好相同，这类缺陷不会被测试抓到。给 agent 写规格时，"哪一步填哪个字段"必须与"字段值"一起写。
5. **落盘顺序是失败语义的一部分。** 先写日志再进内存，失败时能干净回滚；反过来会留下只在内存里的绑定，还会被集群通知广播出去。任何"创建持久对象"的流程都该按这个顺序推导，而不是按直觉先改内存视图。
