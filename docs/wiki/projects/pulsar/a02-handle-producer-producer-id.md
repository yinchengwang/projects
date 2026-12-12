---
project: pulsar
feature: handle-producer-producer-id
title: handleProducer 的 producerId 预占与异步建连
page_type: feature
schema_version: 2
refs:
  - path: pulsar-broker/src/main/java/org/apache/pulsar/broker/service/ServerCnx.java
    symbols: [handleProducer, buildProducerAndAddTopic, sendProducerErrorResponse, handleCloseProducer, getErrorCode]
  - path: pulsar-broker/src/main/java/org/apache/pulsar/broker/service/Topic.java
    symbols: [addProducer]
  - path: pulsar-broker/src/main/java/org/apache/pulsar/broker/service/AbstractTopic.java
    symbols: [addProducer, incrementTopicEpochIfNeeded, internalAddProducer, tryOverwriteOldProducer, isProducersExceeded, isSameAddressProducersExceeded]
  - path: pulsar-broker/src/main/java/org/apache/pulsar/broker/service/Producer.java
    symbols: [Producer, isSuccessorTo, closeNow]
  - path: pulsar-broker/src/main/java/org/apache/pulsar/broker/service/PulsarCommandSenderImpl.java
    symbols: [sendProducerSuccessResponse]
  - path: pulsar-common/src/main/proto/PulsarApi.proto
    symbols: [CommandProducer, CommandProducerSuccess]
---

# handleProducer 的 producerId 预占与异步建连

## 先讲个场景

一个 Spring 服务在启动时建了 40 个 Pulsar producer，跑在一台机器上，共用一条到 broker 的连接。某天这条连接的网络抖了一下，客户端超时重连：40 个 producer 在几百毫秒里各自发出一条 `CommandProducer`，全都挤在同一条新连接上。你盯着 broker 日志看，会发现一件奇怪的事——明明有 40 条创建命令，broker 却没建 40 次 topic 加载、没做 40 次 schema 校验，甚至有几条命令的响应里 `producer_name` 是对的、`last_sequence_id` 却是 `-1`。

再往下看还有更怪的地方。某一条创建命令发出去之后，客户端等不及了，先发了 `CommandCloseProducer` 把 `producerId=7` 关掉，然后又发了一条新的 `CommandProducer` 用同样的 `producerId=7`。broker 这边，第一条命令的连锁 `CompletableFuture` 还在跑——topic 正在从元数据里读、backlog 配额正在查、schema 正在校验。那么第二条命令该不该等第一条跑完？第一条跑完之后发现没人要这个 producer 了，它自己会不会把已经建好的 producer 泄漏在 topic 上？

这些问题的答案不在 `handleProducer` 那两百行里，而在于它**什么时候**把 `producerId` 这个键塞进连接级的表、又**什么时候**才真正构造 `Producer` 对象。前者叫预占，后者叫异步建连，两者之间的时间窗口里，一切坏事都可能发生：客户端超时、连接断开、同 id 重发、topic 加载失败、配额超限、topic 迁移。Pulsar 把整个窗口用一条 `CompletableFuture<Producer>` 链兜住，`handleProducer` 里出现的每一次 `producers.putIfAbsent` / `producers.remove` / `completeExceptionally` 都是在给这个窗口划边界。看懂这些边界，你就能解释为什么重复请求不会建出两个 producer、为什么超时之后不会泄漏、为什么一条 `handleSend` 打到一个还没建完的 `producerId` 上会把整条连接掐掉。

## 一句话职责

`handleProducer` 是二进制协议里 `CommandProducer` 的唯一入口：它先断言连接已握手、解析 topic 名、等 `TopicOperation.PRODUCE`（有初始订阅时再加一条 `SUBSCRIBE`）鉴权通过，然后才用 `producers.putIfAbsent(producerId, producerFuture)` 在**连接级**表里占下一个 `CompletableFuture<Producer>` 坑位；占坑成功后异步加载 topic、查配额、注册 schema、建初始订阅，最后在 `buildProducerAndAddTopic` 里构造 `Producer`、调 `Topic.addProducer` 在**主题级**表里占第二个坑（键是 `producerName`），成功就回 `CommandProducerSuccess`，任何一步失败就把同一个 future `completeExceptionally` 并回 `CommandError`，同时按值比较把自己那个坑位从表里删掉。

## 机制是什么

### 它解决什么

一，**把「一个连接上的第几个 producer」变成一个可以并发争抢的编号**。二进制协议里凡是带 `producer_id` 字段的命令只有五条：`CommandProducer`、`CommandSend`、`CommandSendReceipt`、`CommandSendError`、`CommandCloseProducer`，全都只带这一个数字，不带 topic 名、不带 producer 名（`CommandProducerSuccess` 走 `request_id` 配对，也不带 `producer_id`）。所以 `producerId` 的作用域是**连接**，不是主题全局。`ServerCnx` 因此为每条连接各建一张 `ConcurrentLongHashMap<CompletableFuture<Producer>>`，键是 `long` 型的 `producerId`，值是「这个编号背后那个 producer 的 future」。同一连接上两个不同 topic 的 producer 也不能共用一个 `producerId`——这是协议决定的，不是实现选择。

二，**让「建 producer」这件事可以被重复请求合并**。建一个 producer 要读元数据、可能要加载 topic、查 backlog 配额、注册 schema、建初始订阅，每一步都是异步 IO，加起来可能是毫秒级也可能是秒级。客户端超时时间往往比 broker 的建连超时短，于是同一个 `producerId` 会来第二次甚至第三次。表里存的是 **future 而不是 producer**，所以后到的请求不需要等待、不需要加锁、也不需要自己去建——它只要看一眼那个 future 的状态就知道该干什么。

三，**给「还没建完就出事」留出可回收的锚点**。客户端发 `CommandCloseProducer` 时 producer 可能还不存在；连接 `channelInactive` 时可能有一堆 future 挂在半路上；topic 加载失败时可能已经占过坑。所有这些场景都需要一个「先记下来、事后能精确摘掉」的对象，`CompletableFuture` 正好是这个对象：它既是一个可以 `completeExceptionally` 的开关，又是一个可以 `remove(key, value)` 按值比对的句柄。

### 它不解决什么

- **不做 producer 名的唯一性仲裁**。那是 `AbstractTopic.internalAddProducer` 的活：主题级表键是 `producerName`，同名冲突由 `tryOverwriteOldProducer` 判 `isSuccessorTo` 决定「顶掉」还是「报 `ProducerBusy`」。连接级表完全不管名字，两个连接可以同时建同名的 producer，第二个会在主题级被拦下。
- **不保证 `producerId` 在全集群唯一**。它只在本连接内有意义。数字本身由客户端侧的 `AtomicLong producerIdGenerator` 递增分配（`PulsarClientImpl.newProducerId`），`ProducerImpl` 构造时取一次就固定下来；重连时同一个 producer 会带着**同一个** `producerId` 连到新连接上重新占坑——但 broker 侧那张新连接表是空的，所以这次占坑与上一次毫无关系。新旧两条连接之间真正的联系只靠 `producerName` + `epoch` 在主题级表里建立。
- **不做鉴权缓存**。鉴权在占坑之前跑，所以鉴权失败的请求根本不在表里留下痕迹；反过来，已经占坑的请求如果鉴权通过、后续失败了，也不会因为鉴权原因被重试——它得由客户端重新发一条全新的 `CommandProducer`。
- **不重试**。整条链上没有任何「失败后再试一次」的逻辑。`ServiceNotReady`、`ProducerBusy`、`TopicNotFound` 全都直接回给客户端，由客户端自己决定退避还是放弃。

### 上下游是谁

- **上游**：`PulsarDecoder.messageReceived` 按 `BaseCommand.Type` 分派，`case PRODUCER` 先 `checkArgument(cmd.hasProducer())` 再调 `handleProducer(cmd.getProducer())`；基类里这个方法只是 `throw new UnsupportedOperationException()`，实现由 `ServerCnx` 的 `@Override` 提供。命令里的 `epoch`、`user_provided_producer_name`、`topic_epoch`、`producer_access_mode` 都会原样进 `Producer` 的构造函数，`topic_epoch` 还会进 `AbstractTopic` 的 fencing 判定。
- **下游**：`getTopic(topicName, true)` → `BrokerService.getTopicCreatingIfAllowed`（不存在且允许自动创建时才创建，非持久 topic 则只取已加载的引用，从不主动加载）→ `Topic.addProducer(producer, producerQueuedFuture)` → `AbstractTopic.addProducer`（先 `BrokerService.checkTopicNsOwnership`，再 `incrementTopicEpochIfNeeded`，再 `internalAddProducer`）→ 最终落在主题级 `producers.putIfAbsent(producerName, producer)`。
- **邻居**：`handleCloseProducer`、`handleSend`、`handleAck` 共用同一张连接级表；`Producer.closeNow` 会回调 `ServerCnx.removedProducer` → `safelyRemoveProducer`，从另一个方向摘同一个坑位。HTTP 的 `/producer` 建 producer 走的是 `BrokerService` 那一层，不经过 `handleProducer`，但最后同样落到 `Topic.addProducer`。

<figure class="wiki-viz" data-viz="pulsar-producer-id-map" data-kind="collection-state" data-title="连接级 producers 表的快照：四个 producerId 各自的 future 处于哪种终态"></figure>

## 数据结构长什么样

### 连接级：producers 是一张 producerId 到 future 的表

`ServerCnx` 的字段声明是 `ConcurrentLongHashMap<CompletableFuture<Producer>> producers`，构造时用 `.expectedItems(8).concurrencyLevel(1).build()`。三个参数各有含义：

| 项 | 值 | 为什么 |
|---|---|---|
| 键类型 | `long` | 协议里 `producer_id` 是 `uint64`，用装箱的 `Long` 做键会在每条 `CommandSend` 上多一次装箱 |
| 值类型 | `CompletableFuture<Producer>` | 存 future 而不是 `Producer`，才能在 producer 造出来之前就占位 |
| `expectedItems` | 8 | 大多数连接上 producer 不超过个位数，扩容比预分配便宜 |
| `concurrencyLevel` | 1 | 注释写明「大多数访问都在连接线程内」，只留一个分段 |

跟 `ConcurrentHashMap` 一样，它提供 `putIfAbsent`、`get`、`remove(key, value)`（按值比较的删除）。`remove` 带值参数是这套代码里最重要的一条纪律：**永远不要用一个可能已经过期的 key 去删表**，否则后到的同 id 请求会被前一个请求的清理逻辑误删。

### 主题级：AbstractTopic.producers 是 producerName 到 Producer

主题侧的表是 `ConcurrentHashMap<String, Producer> producers`，键是 `producerName`，值是已经构造好的 `Producer`。它跟连接级表是两张完全不同的表，有三处区别值得记住：

| 维度 | 连接级（`ServerCnx.producers`） | 主题级（`AbstractTopic.producers`） |
|---|---|---|
| 键 | `long producerId` | `String producerName` |
| 值 | future（可能是 pending） | 一定是活的 `Producer` 实例 |
| 作用域 | 一条连接 | 一个 topic |
| 谁清理 | 请求自己的 `remove(producerId, producerFuture)` | `Producer.closeNow` → `topic.removeProducer` |
| 冲突语义 | 同 id 三条分支（pending / 已失败 / 已完成） | 同名 `tryOverwriteOldProducer`（顶掉或 `ProducerBusy`） |

此外还有三个围绕它的计数器/集合：`exclusiveProducer`（当前独占生产者引用）、`waitingExclusiveProducers`（`WaitForExclusive` 排队队列，元素是 `Pair<Producer, CompletableFuture<Optional<Long>>>`）、以及两个 `AtomicIntegerFieldUpdater` 型计数器 `USER_CREATED_PRODUCER_COUNTER_UPDATER`（只数非 remote 的）与 `USAGE_COUNT_UPDATER`（数所有加进去的）。`isProducersExceeded` 读的是前者，`isSameAddressProducersExceeded` 读的是按 `clientAddress` 遍历 `producers` 数出来的同 IP 数量。

### 请求：CommandProducer 的十四个字段

字段号就是协议兼容性的全部，其中前三个是必填：

| 字段 | 号 | 类型 | 语义 |
|---|---|---|---|
| `topic` | 1 | 必填 string | 完整 topic 名 |
| `producer_id` | 2 | 必填 uint64 | 连接内编号，后续 `CommandSend` 全靠它 |
| `request_id` | 3 | 必填 uint64 | 客户端生成，响应原样带回 |
| `producer_name` | 4 | 可选 string | 不给就由 broker 调 `generateUniqueProducerName` 生成 |
| `encrypted` | 5 | 可选 bool | 与 topic 的加密策略对账 |
| `metadata` | 6 | repeated KeyValue | 透传进 `Producer.metadata` 与 stats |
| `schema` | 7 | 可选 Schema | 非空才走 `tryAddSchema` |
| `epoch` | 8 | 可选 uint64 | 重连时自增，用于同名顶替判定 |
| `user_provided_producer_name` | 9 | 可选 bool，默认 `true` | 默认 `true` 是为了向前兼容 |
| `producer_access_mode` | 10 | 可选枚举，默认 `Shared` | 决定 `AbstractTopic` 走哪条 epoch 分支 |
| `topic_epoch` | 11 | 可选 uint64 | 客户端上次拿到的 fencing 版本，重连时回带 |
| `txn_enabled` | 12 | 可选 bool | 事务生产者标记 |
| `initial_subscription_name` | 13 | 可选 string | 非空时多查一条 `SUBSCRIBE` 权限，并尝试建订阅 |
| `auto_produce_bytes` | 14 | 可选 bool | 每条消息自带 schema 的模式 |

### 响应：CommandProducerSuccess 的六个字段

| 字段 | 号 | 默认 | 什么时候有值 |
|---|---|---|---|
| `request_id` | 1 | 必填 | 回显 |
| `producer_name` | 2 | 必填 | 客户端没给名字时，这里有 broker 生成的名字 |
| `last_sequence_id` | 3 | `-1` | 只有「真正新建」和「排队中」两条路径会填真实值 |
| `schema_version` | 4 | 空 | schema 校验通过后的版本 |
| `topic_epoch` | 5 | 不写 | 独占模式下 broker 分配的 fencing 版本 |
| `producer_ready` | 6 | `true` | `WaitForExclusive` 排队中先回 `false` |

这六个字段与代码里 `sendProducerSuccessResponse` 的**两个重载**一一对应。三参数版本 `(requestId, producerName, schemaVersion)` 内部转调六参数版本并写死 `lastSequenceId = -1`、`topicEpoch = Optional.empty()`、`isProducerReady = true`——它服务的正是「同 id 命中一个已完成的 future」那条路径。

### future 的三种终态

连接级表里的 future 只有三种可观察的状态，`handleProducer` 的三条分支就是按它切的：

| 状态 | 判据 | 含义 |
|---|---|---|
| pending | `!isDone()` | 前一次同 id 请求还在链上跑 |
| 完成但异常 | `isCompletedExceptionally()` | 前一次失败了，`getNow` 会抛 |
| 完成且正常 | `isDone() && !isCompletedExceptionally()` | `getNow(null)` 能拿到 `Producer` |

`getErrorCode` 就是专门用来从第二种状态里把 `BrokerServiceException` 翻译成 `ServerError` 的：它 `try { future.getNow(null) } catch (Exception e)`，只有 `e.getCause() instanceof BrokerServiceException` 时才调 `getClientErrorCode`，否则一律 `UnknownError`。

<figure class="wiki-viz" data-viz="pulsar-producer-existing-future" data-kind="flow-chart" data-title="同 producerId 再次到达时的三条分支：pending、已完成异常、已完成正常"></figure>

## 怎么实现的

### 第一步：先把命令解成局部变量，再做 topic 名解析

`handleProducer` 开头先 `checkArgument(state == State.Connected)`，然后一次性把命令里的十几个字段全读进 `final` 局部变量：`producerId`、`requestId`、`producerName`（`hasProducerName()` 为假时调 `service.generateUniqueProducerName()`）、`epoch`、`userProvidedProducerName`、`isEncrypted`、`metadata`（`CommandUtils.metadataFromCommand`）、`schema`（`hasSchema()` 为真才调 `getSchema`）、`isAutoProduceBytes`、`producerAccessMode`、`topicEpoch`、`isTxnEnabled`、`initialSubscriptionName`、`supportsPartialProducer`。

先全部读出来的原因是后面有**多层嵌套的异步回调**，回调运行在 `ctx.executor()` 上，那时命令对象可能已经被回收（Pulsar 的协议对象是池化的）。`supportsPartialProducer` 读的是 `features.isSupportsPartialProducer()`，也就是客户端在 `CommandConnect` 里声明的能力位——它只影响分区 topic 的 stats 聚合方式，不影响建连本身。

然后是 `validateTopicName`。它的实现是 `TopicName.get(topic)` 加一条 scalable topic 禁用检查，失败时按 `requestCommand` 的类型选错误包：`CommandLookupTopic` 回 `newLookupErrorResponse`，`CommandPartitionedTopicMetadata` 回 `newPartitionMetadataResponse`，其余（包括 producer）回 `newError`，错误码统一 `InvalidTopicName`。返回 `null` 表示**响应已经写出去了**，`handleProducer` 见到 `null` 除了记一笔 `recordProducerCreateFailure` 之外直接 `return`。

### 第二步：PRODUCE 权限，以及初始订阅带来的第二条权限

```java
CompletableFuture<Boolean> isAuthorizedFuture = isTopicOperationAllowed(
        topicName, TopicOperation.PRODUCE, authenticationData, originalAuthData);
if (!Strings.isNullOrEmpty(initialSubscriptionName)) {
    isAuthorizedFuture = isAuthorizedFuture.thenCombine(
            isTopicOperationAllowed(topicName, initialSubscriptionName, TopicOperation.SUBSCRIBE),
            (canProduce, canSubscribe) -> canProduce && canSubscribe);
}
```

`isTopicOperationAllowed` 在鉴权关闭时直接返回 `completedFuture(true)`，所以未开鉴权的集群上这一跳是零成本的、也就意味着它是**同步完成**的。开了鉴权时它是一次可能跨线程的异步判定，这也是为什么后面所有逻辑都被包在 `thenApplyAsync` 里而不是顺序执行——占坑动作必须等鉴权结果。

初始订阅那条 `SUBSCRIBE` 权限是 `thenCombine` 出来的：两个 future 都完成才算出最终布尔值。注意它用的是**订阅名**而不是 topic 名做授权对象，所以「能生产但不能往这个订阅名上建初始订阅」是可能的，这时整条创建会以一个 `AuthorizationError` 结束——但错误文案来自 `handleProducer` 的拒绝分支，看不出是哪一半被拒。

拒绝分支做三件事：记 `recordProducerCreateFailure(ServerError.AuthorizationError)`、`writeAndFlush(Commands.newError(requestId, ServerError.AuthorizationError, "Client is not authorized to Produce"))`、`return null`。`null` 在这里意味着「到此为止，没有 future 要往下传」。最外层的 `.exceptionallyAsync` 兜住鉴权 future 本身抛异常的情况，同样回 `AuthorizationError`，只是文案换成 `ex.getMessage()`。

### 第三步：占坑发生在鉴权之后，不在收到命令时

这是整页最容易被写错的一处顺序。真实顺序是：**解析 topic 名 → 等鉴权 → 占坑**，而不是「收到命令就占坑，然后慢慢鉴权」。占坑那两行位于 `isAuthorizedFuture.thenApplyAsync(isAuthorized -> { ... })` 的回调体内部：

```java
CompletableFuture<Producer> producerFuture = new CompletableFuture<>();
CompletableFuture<Producer> existingProducerFuture = producers.putIfAbsent(producerId, producerFuture);
```

这个顺序有一个直接后果：**鉴权失败的请求永远不在表里**，所以它既不占坑也不需要清理，`handleSend`、`handleCloseProducer` 也永远看不到它。反过来说，一旦请求进到这一步，它那个 `producerFuture` 就成了这张表里唯一的句柄——后面所有成功、失败、清理都必须以它为中心。

`thenApplyAsync` 的第二个参数是 `ctx.executor()`，即这条连接所在的 Netty 事件循环线程。所以在**同一连接内**，这些回调是串行执行的，`putIfAbsent` 更接近于一个「状态断言」而不是真正的并发争抢；但表本身仍然是并发结构，因为 `Producer.closeNow` → `removedProducer` → `safelyRemoveProducer` 可能在别的时机进来读它。

### 第四步：同 id 到达时的三条分支

`putIfAbsent` 返回非 `null` 说明这个 id 已经被占了，此时按已有 future 的状态分三路：

**一，`!existingProducerFuture.isDone()`**——前一次还在跑。回 `ServiceNotReady` 加 "Producer is already present on the connection"，并且**不动那个 future、不动表**。代码注释把这种情形的成因写得很明确：「client timeout 比 broker 超时短」。注意返回的是 `ServiceNotReady` 而不是 `ProducerBusy`，因为这不是名字冲突，是「请稍后用同一个 id 再试」——而客户端拿到 `ServiceNotReady` 的标准动作正是重新 lookup 重连、重发创建命令。

**二，`isCompletedExceptionally()`**——前一次失败了。这里先用 `getErrorCode(existingProducerFuture)` 把异常翻成 `ServerError`（`getNow` 会把 `CompletionException` 抛出，`getErrorCodeWithErrorLog` 再看 `getCause()` 是不是 `BrokerServiceException`），然后 `producers.remove(producerId, existingProducerFuture)` 把**失败的旧坑**摘掉，最后回一条 "Producer is already failed to register present on the connection"。摘坑这一步很关键：不摘的话，这个 `producerId` 在这条连接上就永久卡死了，客户端无论重试多少次都只会拿到同一个失败结论。

**三，已完成且正常**——前一次成功了。`existingProducerFuture.getNow(null)` 拿到 `Producer`，然后调**三参数**的 `sendProducerSuccessResponse(requestId, producer.getProducerName(), producer.getSchemaVersion())`。这就是那个 `last_sequence_id = -1` 的来源：三参数重载写死了 `-1`、空 `topicEpoch`、`producer_ready = true`。所以一条「重复请求」拿到的响应，与它在第一次请求里本该拿到的响应的差别是：`last_sequence_id` 退化成 `-1`、`topic_epoch` 不写。对客户端而言这不影响功能（`last_sequence_id` 只在去重开启时有意义，而那时客户端本来就会以第一次响应为准），但排查时如果只看第二条响应就会以为去重没生效。

三条分支走完之后都 `return null`——它们不再往下走建连流程。

### 第五步：异步加载 topic，`Optional::get` 是个有意的坑

新坑位落定之后，链条的第一段是：

```java
getTopic(topicName, true).thenApply(Optional::get).thenComposeAsync((Topic topic) -> {
```

`getTopic(topicName, true)` 转调 `BrokerService.getTopicCreatingIfAllowed(topicName, newTopicCheck(topicName))`。它的语义是「已存在就返回，不存在且自动创建被允许才创建」。对**非持久** topic 它更严格：`CompletableFuture.completedFuture(getTopicReference(topicName.toString()))`——只取内存里已加载的引用，从不主动去加载，因为非持久 topic 的「加载」在语义上等于「创建」。

`Optional::get` 在这里不是随便写的。topic 不存在又没被创建时 `Optional` 是空的，`get` 抛 `NoSuchElementException`，这个异常会一路漂到最外层的 `exceptionallyAsync`，在那里被显式改写成 `TopicNotFoundException("Topic not found " + topicName)`。用异常而不是 `if/else` 传这个信息，是为了让「topic 不存在」和「配额超限」「schema 不兼容」共用同一条失败收尾逻辑——它们都只需要「把 future 打成异常 + 回错误包 + 摘坑」这三步。

`thenComposeAsync` 而不是 `thenCompose`：链上每一段都显式指定 `ctx.executor()`，避免某一段在别的线程池里跑完、把后续的 topic 状态操作带到错误的线程上。

### 第六步：配额与 schema 的串联

拿到 `Topic` 之后的第一件事是 `((AbstractTopic) topic).isProducersExceeded(producerName)`。这个判断在 topic 加载之后、schema 校验之前，注释写明了理由：「先查上限，免得 schema 校验白做一轮 CPU」。判定条件是 `maxProducers != null && maxProducers > 0 && maxProducers <= USER_CREATED_PRODUCER_COUNTER`，也就是「已用数已达上限」，系统 topic 与 remote（复制）producer 直接豁免。

超过的话返回 `CompletableFuture.failedFuture(new BrokerServiceException.ProducerBusyException(...))`，异常会落到最外层 `exceptionallyAsync`，被 `getClientErrorCode` 翻成 `ServerError.ProducerBusy`。

接着是 backlog 配额，两个维度一起查：

```java
CompletableFuture<Void> backlogQuotaCheckFuture = CompletableFuture.allOf(
        topic.checkBacklogQuotaExceeded(producerName, BacklogQuotaType.destination_storage),
        topic.checkBacklogQuotaExceeded(producerName, BacklogQuotaType.message_age));
```

`allOf` 意味着两个都过才算过。任一个抛 `TopicBacklogQuotaExceededException`（注意是 `allOf` 包过的，所以外层拿到的 `exception.getCause()` 才是它），外层 `exceptionallyAsync` 里按 `retentionPolicy` 二选一映射错误码：`producer_request_hold` → `ProducerBlockedQuotaExceededError`，`producer_exception` → `ProducerBlockedQuotaExceededException`。这两个枚举名字只差一个词，语义却是「客户端可以先等着」与「客户端必须放弃」——写错一个，客户端的行为就完全相反。

然后在 `backlogQuotaCheckFuture.thenRunAsync` 里做三件小事：加密对账（topic 要求加密但命令没标 `encrypted`，且不是系统 topic，就 `completeExceptionally(new ServerMetadataException(...))` 并回 `MetadataError`）、`disableTcpNoDelayIfNeeded`（producer 名以 `replicatorPrefix` 开头时关掉这条连接的 `TCP_NODELAY`，即重新打开 Nagle 算法——复制流量是持续的大批量写，攒包比低延迟更值）、算出 `isReplicatorProducer`。

### 第七步：schema 注册，以及它为什么单独挂一个 `exceptionallyAsync`

```java
CompletableFuture<SchemaRegistrationResult> schemaRegistrationFuture =
        tryAddSchema(topic, schema, isReplicatorProducer, isAutoProduceBytes);
```

`tryAddSchema` 有两条分支，都值得看清。命令带了 `schema` 时它调 `topic.addSchema(schema, isReplicatorProducer)` 并把结果包成 `SchemaRegistrationResult(schemaVersion, true)`。命令**没带** schema 时它不直接放行，而是先 `topic.hasSchema()`：如果 topic 上已有 schema、且客户端不支持 `auto_produce_bytes`、且（连接级 `schemaValidationEnforced` 或 topic 级 `getSchemaValidationEnforced()`）开着强制校验，就 `completeExceptionally(new IncompatibleSchemaException("Producers cannot connect or send message without a schema to topics with a schema ..."))`；否则放行但 `schemaVersion` 是 `SchemaVersion.Empty`、`topicHasSchema` 是 topic 的真实值——这个布尔值一路传到 `buildProducerAndAddTopic` 的 `requiresSchemaVersion` 参数。

这条 future 上挂了一个**局部的** `exceptionallyAsync`，跟整条链外层的那个是不同的。它在失败时做四件事：`producerFuture.completeExceptionally(exception)`（返回值决定要不要回包，保证只回一次）、把 `getMessage` 与 `getCause` 拼成文案、按 `getClientErrorCode` 选错误码、最后 `producers.remove(producerId, producerFuture)`。之后还按异常类型分了三档日志：`IncompatibleSchemaException` 静默忽略（这是常见业务结果，客户端自己会用别的 schema 重试）、`InvalidSchemaDataException` 打 warn、其余打 error 带堆栈。

分开处理的原因是：schema 失败是**最常发生**的失败，如果让它漂到最外层统一处理，日志里会混进「Failed to create topic」这种误导性文案。就地处理既省一次异常穿透，也让日志更准。

### 第八步：初始订阅

`schemaRegistrationFuture.thenAcceptAsync` 里处理 `initial_subscription_name`。三个条件同时成立才真去建：`initialSubscriptionName` 非空、`topic.isPersistent()`、`topic.getSubscriptions()` 里还没有这个订阅。然后还要问一次策略 `service.isAllowAutoSubscriptionCreationAsync(topicName)`——不允许就 `failedFuture(new BrokerServiceException.NotAllowedException(...))`。

订阅创建失败的回调把 `NotAllowedException` 单独拎出来映射成 `ServerError.NotAllowedError`，其余映射成 `getClientErrorCode(ex)`。注意这里用的是 `producerFuture.completeExceptionally(...)` 的返回值做守卫：只有真的由这一处完成了 future 才回包，避免与「客户端已经超时、`handleCloseProducer` 已经把 future 打掉」撞车时回两个响应。

### 第九步：buildProducerAndAddTopic 的第一件事是复查 future

所有准备就绪后调 `buildProducerAndAddTopic`，它做的第一件事不是建 producer，而是复查：

```java
if (producerFuture.isCompletedExceptionally()) {
    producers.remove(producerId, producerFuture);
    return;
}
```

这一处是整条链的**收敛点**。`handleCloseProducer`（客户端提前关）、`channelInactive`（连接断了）、超时清理都可能在这个窗口里把 future 打成异常。既然 future 已经异常，那 topic 已经加载了、配额已经查了、schema 已经注册了，全都白做——但**不能建 producer**，因为建出来也没人认领，只会在主题级表里留一个孤儿。日志文案是 "Skipped producer creation after timeout on client side"。

复查通过之后才 `new Producer(...)`。构造器里做的是纯数据整理：拷字段、按 `producerName` 前缀算 `isRemote` / `isRemoteOrShadow` / `remoteCluster`、按 topic 类型选 stats 实现、从 `cnx` 取 `clientAddress`。它不碰任何 IO、不会失败，所以放在这一步之后的动作才是「真的开始改状态」。

### 第十步：Topic.addProducer 里的第二次占坑与 epoch 推进

`topic.addProducer(producer, producerQueuedFuture)` 是接口方法，实现有三段：

```java
return brokerService.checkTopicNsOwnership(getName())
        .thenCompose(__ -> incrementTopicEpochIfNeeded(producer, producerQueuedFuture))
        .thenCompose(producerEpoch -> internalAddProducer(producer)
                .whenComplete((ignore, ex) -> { if (ex != null) handleExclusiveProducerAddFailed(producer); })
                .thenApply(ignore -> { USAGE_COUNT_UPDATER.incrementAndGet(this); return producerEpoch; }));
```

第一段 `checkTopicNsOwnership` 调 `NamespaceService.getBundleAsync` 再 `checkBundleOwnership`，不属于本机就 `failedFuture(new ServiceUnitNotReadyException("Namespace bundle ... not served by this instance. Please redo the lookup."))`。它是**第二次**校验归属——`getTopic` 已经校验过一次，但中间隔了配额与 schema 两段异步，期间 bundle 可能已经被 unload 走了。

第二段 `incrementTopicEpochIfNeeded` 在 `lock.writeLock()` 下按 `producerAccessMode` 分四路：`Shared` 只在有独占者或有等待者时失败，否则原样返回当前 epoch；`Exclusive` 还要求 `producers` 为空；`ExclusiveWithFencing` 会先清空等待队列（逐个 `completeExceptionally(ProducerFencedException("Fenced out"))` 并 `close(true)`）再把现有 producer 全部 `close(true)` 顶掉；`WaitForExclusive` 在有 producer 时把 `(producer, future)` 塞进 `waitingExclusiveProducers`、`producerQueuedFuture.complete(null)`、返回一个**还没完成**的 future——这就是「排队」的实现方式。

第三段 `internalAddProducer` 才是主题级占坑：

```java
Producer existProducer = producers.putIfAbsent(producer.getProducerName(), producer);
if (existProducer != null) {
    return tryOverwriteOldProducer(existProducer, producer);
} else if (!producer.isRemote()) {
    USER_CREATED_PRODUCER_COUNTER_UPDATER.incrementAndGet(this);
}
```

进这个方法前先过四道闸：`checkTopicFenced()`（`isFenced` 为真抛 `TopicFencedException`）、`isMigrated()`（抛 `TopicMigratedException`）、`isTerminated()`（抛 `TopicTerminatedException`）、`producer.getAccessMode() != Shared && exclusiveProducer != producer`（抛 `ProducerFencedException("Fenced out")`）。占坑前还有一道 `isSameAddressProducersExceeded(producer)`，超了返回 `ProducerBusyException("... reached max same address producers limit")`。五道全在写锁内，所以「检查」与「占坑」之间不会有别的线程插进来。

`tryOverwriteOldProducer` 分两种：`newProducer.isSuccessorTo(oldProducer)` 为真（同名、同 topic、同 `producerId`、**同一条连接**、且 `old.getEpoch() < new.getEpoch()`）就 `oldProducer.close(false)` 再 `producers.replace(name, old, new)`——`replace` 是三参数 CAS，失败说明有并发更新，回 `NamingException("... replace concurrency error")`。为假时如果连接不同，先 `oldProducer.getCnx().checkConnectionLiveness()` 探测老连接；探测结果是「还活着」就回 `NamingException("Producer with name '...' is already connected to topic '...'")`，探测结果是「已经死了」就递归调一次 `internalAddProducer`（注释明确说这个递归只会有两层，因为要么这次成功了、要么同名 producer 已经被别人注册了）。`NamingException` 与 `ProducerBusyException` 都映射到 `ServerError.ProducerBusy`。

### 第十一步：成功回包与 producer_ready 的两面

`addProducer` 成功之后回到 `buildProducerAndAddTopic` 的 `thenAcceptAsync(newTopicEpoch -> ...)`：

```java
if (isActive()) {
    if (producerFuture.complete(producer)) {
        commandSender.sendProducerSuccessResponse(requestId, producerName,
                producer.getLastSequenceId(), producer.getSchemaVersion(), newTopicEpoch, true);
        ...
    } else {
        producer.closeNow(true);   // future 已被 close 命令打掉
    }
} else {
    producer.closeNow(true);
    producerFuture.completeExceptionally(new IllegalStateException("Producer created after connection was closed"));
}
```

`isActive()` 是连接级的存活标记（`channelInactive` 里置 `false`）。两层判断的顺序有讲究：先看连接活不活，再看 future 有没有被抢占。两个都通过才回包——`producer_ready = true` 那一位就是这么来的。

另一面是 `producerQueuedFuture.thenRunAsync`：如果这个 producer 其实在排队，那么 `incrementTopicEpochIfNeeded` 会**立刻**完成 `producerQueuedFuture`（而不是等 addProducer 整条链完成），于是客户端立刻收到一条 `producer_ready = false` 的 `CommandProducerSuccess`。协议注释对这件事的解释是「客户端看到 `false` 就不要给创建请求设超时，而是一直等到下一条 `producer_ready == true`」。等这个 producer 被 `promoteNextWaitingProducerIfIdle` 提升为独占者时，`addProducer` 的链才真正完成，那时才发第二条 `ready = true` 的响应。

`promoteNextWaitingProducerIfIdle` 在每次 `removeProducer` 之后被 `releaseExclusiveProducer` 调用，条件是 `exclusiveProducer == null && producers.isEmpty()`；它从队列头 `poll` 一个，设成 `exclusiveProducer`，按 `topic_epoch` 走 `setTopicEpoch` 或 `incrementTopicEpoch`，成功后 `producerFuture.complete(topicEpoch)`。

### 第十二步：谁在什么时候把 future 从表里摘掉

摘坑有五个入口，全部用 `remove(producerId, 期望值)` 的按值比较形式：

| 触发点 | 期望值 | 场景 |
|---|---|---|
| 三条冲突分支的失败分支 | `existingProducerFuture` | 前一次失败，摘掉旧坑让 id 可复用 |
| 各失败回调（配额、schema、初始订阅、迁移） | `producerFuture` | 本次请求失败，失败路径自己清 |
| `buildProducerAndAddTopic` 的复查与收尾 | `producerFuture` | 超时/断连导致的空转，或成功后的收尾 |
| `handleCloseProducer` | `producerFuture` | 客户端主动关，含「建到一半就关」 |
| `safelyRemoveProducer` | `future` | `Producer.closeNow` 触发的反向清理 |

最后一条最绕：`Producer.closeNow` → `cnx.removedProducer(this)` → `safelyRemoveProducer`，后者先 `producers.get(producerId)` 拿回 future，再 `future.whenCompleteAsync((producer2, exception) -> { if (exception != null || producer2 == producer) producers.remove(producerId, future); })`。这一层 `whenComplete` 是必须的：`closeNow` 可能在一个 future 还没完成的时刻被调用（比如连接断开时把 pending future 打异常之后又去关已经建好的 producer），此时直接删表会删错键。

### 第十三步：fencing 与 topic 迁移这两条旁路

主链路上有两个「不是失败、而是让别人接管」的异常，它们各自走自己的出口，不落进通用错误映射。

第一个是 `ProducerFencedException`。它由 `incrementTopicEpochIfNeeded` 在三种情形抛出：`Shared` 遇到已有独占者或等待者、`Exclusive` 遇到已有共享 producer、`ExclusiveWithFencing` 清场时给等待者的 future 打的那一个「Fenced out」。它映射到 `ServerError.ProducerFenced`，语义是「这个 `producerName` 已经被更新一代的 producer 占了，你这个 epoch 太老」。客户端拿到它应该放弃而不是重试——重试只会再被 fenced 一次，因为 `topicEpoch` 已经在服务端前进了。

第二个是 `TopicMigratedException`，来自 `internalAddProducer` 的 `isMigrated()` 检查。它有三处出口，分别对应链上三个不同的位置：`getTopic` 那一段的 `exceptionallyAsync`、`buildProducerAndAddTopic` 里 `addProducer` 的 `exceptionallyAsync`，以及 producer 建好之后数据面撞上迁移时 `Producer.topicMigrated` 那一条。前两处都会先 `getMigratedClusterUrlAsync(service.getPulsar(), topicName)` 去查迁移目标集群的 URL，然后分两路：拿到 URL 就 `commandSender.sendTopicMigrated(ResourceType.Producer, producerId, url, urlTls)`，这只在客户端协议版本 `>= v20` 时才真发（否则返回 `false` 并记一条 "client doesn't support topic migration handling"），发完 `producers.remove` 加 `closeProducer(producerId, -1L, Optional.empty())`；拿不到 URL 就退回普通失败路径，`completeExceptionally` 加 `sendProducerErrorResponse`，错误码由 `getClientErrorCode(exception.getCause())` 决定。

`redirectOrFailMigratedProducerInQueue` 是给「已经在主题表里」的那个 producer 用的：它比前一个多判一次 `topic.shouldProducerMigrate()`。这个条件不成立（比如复制 backlog 还有堆积）时不会引导客户端走，而是 `producer.closeNow(true)` 加回普通错误——因为迁移会让在途复制消息丢失，宁可让客户端失败重试。

### 为什么每一段都显式指定 `ctx.executor()`

整条链上所有 `thenApplyAsync` / `thenComposeAsync` / `thenRunAsync` / `whenCompleteAsync` / `exceptionallyAsync` 都带了第二个参数 `ctx.executor()`。这不是风格，是正确性要求。

理由有三层。第一，`ServerCnx` 的状态字段（`isActive`、`state`）不是全部 `volatile` 的语义安全的，把回调钉在连接自己的事件循环线程上，就天然获得了「同一条连接的所有回调串行执行」这个性质——第 4 步的 `putIfAbsent` 正是在这个前提下才接近一次状态断言。第二，`writeAndFlush` 与 `commandSender` 的一系列方法都假定调用发生在连接线程上，跨线程写会让 Netty 的写顺序与 flush 时机变得不可预测。第三，`producers` 表虽然是并发结构，但它的清理路径 `safelyRemoveProducer` 也用了 `whenCompleteAsync(..., ctx.executor())`——两边钉在同一个线程上，按值删除才有意义；若一边在别的线程池跑，`remove(key, value)` 的比较窗口会拉长，虽然仍然安全但会出现「删了又没删」的观测抖动。

反过来说是：这条链**依赖** `ctx.executor()` 是单线程的。如果哪天有人把某一段改回默认的 `ForkJoinPool`，编译不会报错、测试大概率也不会立刻红，但「同一 producerId 的两个请求不会同时进回调」这个隐含前提就没了。

<figure class="wiki-viz" data-viz="pulsar-producer-connect-pipeline" data-kind="step-machine" data-title="建连链的推进：哪一步在连接级表里占坑、哪一步在主题级表里占坑、哪一步开始失败就回不了头"></figure>

## 一次操作里数据怎么变

设一条客户端连接已经 `CommandConnect` 握手完成，客户端要建一个 `producerId = 7`、`producerName = "order-writer"`、`accessMode = Shared` 的 producer，`encrypted = false`，不带 schema。

| 步 | 谁 | 动作 | 此刻的状态 |
|---|---|---|---|
| 0 | 客户端 | 发 `CommandProducer`：`topic`、`producer_id=7`、`request_id=41`、`producer_name=order-writer` | `producers` 表空 |
| 1 | broker | `checkArgument(state == Connected)` 通过，读到 14 个字段 | — |
| 2 | broker | `validateTopicName` 解析成功 | `TopicName` 对象 |
| 3 | broker | `isTopicOperationAllowed(PRODUCE)` 返回 `true`（鉴权关闭时同步） | 表仍空 |
| 4 | broker | `new CompletableFuture<Producer>()`，`putIfAbsent(7, future)` 返回 `null` | 表里出现 `7 → pending future` |
| 5 | broker | `getTopic(name, true)` → 已加载，`Optional::get` 拿到 `Topic` | — |
| 6 | broker | `isProducersExceeded` false，两个 backlog 检查都过 | — |
| 7 | broker | 加密对账通过（`isEncrypted=false` 且 topic 不要求加密） | — |
| 8 | broker | `tryAddSchema` 走「无 schema」分支：`topic.hasSchema()` 为假，返回 `SchemaVersion.Empty` 且 `topicHasSchema=false` | `schemaVersion` 为空 |
| 9 | broker | 没有 `initial_subscription_name`，跳过订阅创建 | — |
| 10 | broker | `buildProducerAndAddTopic`：future 未异常，`new Producer(...)` | 对象已存在但未入主题表 |
| 11 | broker | `Topic.addProducer` → `checkTopicNsOwnership` 通过 | — |
| 12 | broker | `incrementTopicEpochIfNeeded`：`Shared` 且无独占者，返回当前 epoch（空） | `producerQueuedFuture` 未完成 |
| 13 | broker | `internalAddProducer`：四道闸全过，`producers.putIfAbsent("order-writer", producer)` 返回 `null` | 主题表里出现该 producer；用户计数器 +1 |
| 14 | broker | `USAGE_COUNT_UPDATER` +1，链返回空 epoch | — |
| 15 | broker | `isActive()` 真、`producerFuture.complete(producer)` 返回 `true` | future 变成「已完成且正常」 |
| 16 | broker | 回 `CommandProducerSuccess`：`request_id=41`、`producer_name=order-writer`、`last_sequence_id`、`schema_version`、无 `topic_epoch`、`producer_ready=true` | 表里 `7 → 已完成 future` |
| 17 | 客户端 | 开始发 `CommandSend(producer_id=7, sequence_id=...)` | `handleSend` 里 `producers.get(7)` 命中 |

第 16 步之后 future **留在表里**，这是关键：`handleSend` 每次都要 `producers.get(send.getProducerId())` 才能拿到 `Producer`。所以这张表在 producer 存活期间是「id → producer 的索引」，不是「建连过程的临时登记表」。只有 producer 关闭时它才被摘掉。

### 换成「客户端超时，先关再重发同一个 producerId」

把第 8 步之后的 topic 加载拖慢（元数据慢、topic 很大要加载一堆 ledger），客户端在 t=3s 超时，于是：

| 步 | 谁 | 动作 | 此刻的状态 |
|---|---|---|---|
| 8′ | 客户端 | 发 `CommandCloseProducer(producer_id=7, request_id=42)` | 表里 `7 → pending` |
| 9′ | broker | `handleCloseProducer`：`producers.get(7)` 拿到 pending future，`!isDone()` 成立，`completeExceptionally(new IllegalStateException("Closed producer before creation was complete"))` 返回 `true` | future 变成「已完成异常」 |
| 10′ | broker | `sendSuccessResponse(42)`，`producers.remove(7, future)` | 表空 |
| 11′ | broker | 原来那条链走到 `buildProducerAndAddTopic`，`producerFuture.isCompletedExceptionally()` 为真 → `remove(7, future)`（已经删过，无害）→ `return` | 没建出 producer，主题表干净 |
| 12′ | 客户端 | 发新的 `CommandProducer(producer_id=7, request_id=43)` | 表空，`putIfAbsent(7, ...)` 成功 |

第 11′ 步是这套设计存在的理由：如果 `buildProducerAndAddTopic` 不复查 future，topic 已经被加载、schema 已经注册，producer 会被建出来并且入到主题表里——但它对应的客户端请求早就失败了，没有任何人会去关它，它会一直占着 `maxProducers` 的配额直到连接断开。**复查那一行省下的是一整类资源泄漏。**

### 换成「同一个 producerId 打到第二个 topic」

客户端如果拿 `producerId=7` 再建一个 `persistent://public/default/inventory` 的 producer：表里 `7` 已经是一个「已完成且正常」的 future，于是走的是第三条分支——broker 拿到的是 `order-writer` 那个 `Producer`，回包里的 `producer_name` 是 `order-writer`（不是客户端这次想要的 `inventory`），`last_sequence_id` 是 `-1`，`topic_epoch` 不写。

**这条请求实际上什么也没建。** 客户端如果按 `request_id` 正确匹配响应，会发现 `producer_name` 与预期不符；如果它不校验而直接用这个 `producerId` 发消息，`handleSend` 会把消息投到 `order-writer` 所在的 topic 上——也就是投错主题。所以 `producerId` 在连接内必须唯一，这不是 broker 的偏好，而是协议把「消息投给谁」完全交给这一个数字决定的必然结果。

## 关键取舍

### 取舍一：连接级表用 producerId 做键，不带 topic

放弃的是「一个连接上可以用同一个 producerId 建多个 topic 的 producer」。协议里 `CommandSend` 只有 `producer_id` 一个标识字段，没有 topic 名，所以这个限制无法在服务端绕过——除非改协议给 `CommandSend` 加一个 topic 字段，那是破坏性变更。

换来的是每条消息的解析路径上零字符串比较。`handleSend` 是所有命令里最热的路径，它要做的第一件事就是 `producers.get(send.getProducerId())`——一个 `long` 键的哈希查表，比对一个 `topic + name` 的复合字符串键便宜一个量级。Pulsar 用 `ConcurrentLongHashMap` 而不是 `ConcurrentHashMap<Long, ...>` 也是为了省掉这次装箱。

### 取舍二：先鉴权再占坑，而不是先占坑再鉴权

放弃的是「重复请求的去重发生在鉴权之前」。如果先占坑，一条鉴权失败的请求也会短暂占住 `producerId`，同 id 的后续请求会看到 pending 状态、拿到 `ServiceNotReady`，得等前一条失败之后才能重试——多一次往返。

换来的是「授权检查在资源分配之前」。鉴权是安全边界，占坑是资源分配；把安全边界放在前面，意味着未授权客户端根本无法在 broker 的连接级表里留下任何条目。这既是安全上的最小特权原则，也让「鉴权失败」这条路径不需要任何清理逻辑——它压根没有可清理的东西。对一个可能被扫描器打满连接的 broker 来说，不分配比分配后回收便宜得多。

### 取舍三：重复请求回短格式响应，不复用第一次的完整响应

放弃的是「重复请求得到与第一次完全一致的响应」。复用路径调的是三参数重载，`last_sequence_id` 被写死成 `-1`、`topic_epoch` 不写。如果客户端把第二条响应当成权威来源，它会以为这个 producer 在服务端没有历史序列号、也不在独占模式下。

换来的是不需要在 future 里额外保存一份「上次回包的所有参数」。要把 `last_sequence_id` 与 `topic_epoch` 原样重放，就得把 `requestId`、`newTopicEpoch`、`lastSequenceId` 全都挂到 future 上，或者干脆缓存一条序列化好的响应包——那是一个只为极少数重复请求服务的额外状态。而 `-1` 在语义上是安全的：去重未开启时它本来就没有意义；去重开启时，客户端会用第一次请求的响应校准序列号，第二条响应不会覆盖它。

### 取舍四：future 留在表里当索引用，而不是建完就换成 Producer

放弃的是「表里存的东西类型统一」。表声明成 `CompletableFuture<Producer>`，于是每一次热路径取用都要多一层 `getNow(null)`，而且每次都得先判 `isDone()` 与 `isCompletedExceptionally()`——`handleSend` 开头的那个三连判断就是这么来的。

换来的是「pending 状态可以被别的命令看见」。`handleCloseProducer` 需要知道「这个 id 还在建」，`channelInactive` 需要把 pending 的 future 统一打成异常，`safelyRemoveProducer` 需要按值比较删除。如果建完就把 future 换成裸 `Producer`，这三处都得改成两套分支（一套处理 pending、一套处理已建），而「pending」这个状态在类型上就消失了。用一个统一的容器承载「可能是 future、可能就是值」的语义，代价是读路径上多一次解引用，收益是写路径与清理路径只有一套逻辑。

## 边界与常见误解

**误解一：以为 `producers.putIfAbsent` 在收到 `CommandProducer` 的第一时间就执行。** 实际是在 `isAuthorizedFuture.thenApplyAsync` 的回调体内部，也就是**鉴权通过之后**。鉴权失败（或鉴权 future 本身抛异常）的请求完全不会在连接级表里留下条目，因此也谈不上清理。

**误解二：以为同一个 `producerId` 到达时，broker 会等前一次建完再回包。** 实际是立刻回一条 `ServiceNotReady` 加 "Producer is already present on the connection"，既不等待也不动那个 future。这条响应在客户端的语义是「重连后重发」，而不是「稍后重试同一个请求」。

**误解三：以为重复请求拿到的响应和第一次一模一样。** 实际走的是三参数重载，`last_sequence_id` 恒为 `-1`、`topic_epoch` 字段不写。只有「真正新建」与「排队中」两条路径才会带上真实的 `last_sequence_id` 与 `topic_epoch`。

**误解四：以为 `producer_ready = false` 是一个错误。** 它是 `WaitForExclusive` 排队中的正常响应：客户端收到 `false` 后不应该给创建请求设超时，而是一直等到同一个 `request_id` 上再来一条 `producer_ready = true`。这个字段存在的全部目的就是「别让客户端把排队当成超时」。

**误解五：以为 `producers` 这张表只是建连期的临时登记。** 它在 producer 的整个生命周期里都留着，`handleSend`、`handleCloseProducer`、`increasePublishLimitedTimesForTopics` 都靠它按 `producerId` 找 `Producer`。真正的删除只发生在 producer 关闭或请求失败时。

**误解六：以为连接级表和主题级表的键是同一个东西。** 连接级键是 `long producerId`（协议字段，连接内唯一），主题级键是 `String producerName`（业务标识，主题内唯一）。两者都 `putIfAbsent`，但冲突语义完全不同：前者回 `ServiceNotReady` 或复用，后者走 `tryOverwriteOldProducer` 顶替或回 `ProducerBusy`。

**误解七：以为 `Producer.isSuccessorTo` 只看名字和 epoch。** 它要求 `producerName`、`topic`、`producerId`、`cnx` 四项都相等、且 `other.getEpoch() < epoch`。「同一条连接」这一条把顶替限定在「同一个客户端在同一条连接上重发」的场景；跨连接的同名 producer 不走顶替，走连接存活探测，探测到老连接还活着就回 `ProducerBusy`。

**误解八：以为 `handleSend` 打到一个未完成的 `producerId` 上会被忽略。** 实际是 `close()` 整条连接（`producerFuture == null || !isDone() || isCompletedExceptionally()` 三者之一成立就关）。唯一被容忍的例外是 `recentlyClosedProducers` 里的 id——那是 broker 自己刚发过 `CommandCloseProducer` 的 producer，客户端的在途消息是预期的，忽略即可。

**误解九：以为 topic 加载失败会立刻回包。** 实际是 `Optional::get` 抛 `NoSuchElementException`，一路漂到最外层 `exceptionallyAsync` 才被改写成 `TopicNotFoundException`，然后才 `completeExceptionally` 加回包。中间那条链上的局部 `exceptionallyAsync`（schema 那个）不会截住它。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `pulsar-broker/.../service/ServerCnx.java` | `handleProducer` | 协议入口：解包、鉴权、占坑、三路分发、异步建连编排 |
| `pulsar-broker/.../service/ServerCnx.java` | `buildProducerAndAddTopic` | 复查 future、构造 `Producer`、调 `addProducer`、回 `ready=true` 或排队 `ready=false` |
| `pulsar-broker/.../service/ServerCnx.java` | `sendProducerErrorResponse` | 失败回包并记 `recordProducerCreateFailure` |
| `pulsar-broker/.../service/ServerCnx.java` | `handleCloseProducer` | 提前关闭：把 pending future 打异常并摘坑 |
| `pulsar-broker/.../service/ServerCnx.java` | `getErrorCode` | 从「已完成异常」的 future 里把 `BrokerServiceException` 翻成 `ServerError` |
| `pulsar-broker/.../service/Topic.java` | `addProducer` | 主题侧接口：返回 `CompletableFuture<Optional<Long>>`（epoch）并接受排队回调 |
| `pulsar-broker/.../service/AbstractTopic.java` | `addProducer` | 归属复查 → epoch 推进 → 主题级占坑的三段链 |
| `pulsar-broker/.../service/AbstractTopic.java` | `incrementTopicEpochIfNeeded` | 按 `ProducerAccessMode` 四路分叉，`WaitForExclusive` 在此排队 |
| `pulsar-broker/.../service/AbstractTopic.java` | `internalAddProducer` | 写锁内四道闸加 `producers.putIfAbsent(producerName, producer)` |
| `pulsar-broker/.../service/AbstractTopic.java` | `tryOverwriteOldProducer` | 同名冲突：`isSuccessorTo` 顶替，否则存活探测后回 `ProducerBusy` |
| `pulsar-broker/.../service/AbstractTopic.java` | `isProducersExceeded` | `maxProducers` 上限判定，系统 topic 与 remote 豁免 |
| `pulsar-broker/.../service/AbstractTopic.java` | `isSameAddressProducersExceeded` | 同 `clientAddress` producer 数上限 |
| `pulsar-broker/.../service/Producer.java` | `Producer` | 构造函数消化 14 个字段，算 `isRemote` 与 stats 聚合方式 |
| `pulsar-broker/.../service/Producer.java` | `isSuccessorTo` | 同名顶替的五项判据 |
| `pulsar-broker/.../service/Producer.java` | `closeNow` | 从主题表摘除并回调 `cnx.removedProducer` |
| `pulsar-broker/.../service/PulsarCommandSenderImpl.java` | `sendProducerSuccessResponse` | 两个重载：三参数复用路径，六参数新建/排队路径 |
| `pulsar-common/.../proto/PulsarApi.proto` | `CommandProducer` | 请求的十四个字段与字段号 |
| `pulsar-common/.../proto/PulsarApi.proto` | `CommandProducerSuccess` | 响应的六个字段，`producer_ready` 默认 `true` |

## 参考

- [Apache Pulsar 官方仓库](https://github.com/apache/pulsar)：本文所有符号的出处，`ServerCnx.handleProducer` 与 `AbstractTopic.addProducer` 覆盖整条建连链。
- [Pulsar 架构文档](https://pulsar.apache.org/docs/concepts-architecture-overview/)：broker 与 topic 的分层，解释了为什么建 producer 要先校验 bundle 归属。
- [Pulsar 生产者概念](https://pulsar.apache.org/docs/concepts-messaging/#producers)：`producerName`、`accessMode`、`topicEpoch` 在客户端侧的语义，与本文的服务端视角互为补充。
- [Pulsar 多集群复制](https://pulsar.apache.org/docs/administration-geo/)：`TopicMigratedException` 与 `redirectOrFailMigratedProducer` 触发时的业务背景，topic 迁移期间 producer 会被引导到新集群。

## 与主核 / AI 的关系

主核的会话管理里也有「连接级句柄 + 异步准备资源」这一步，但没有把状态机放在一张 future 表里，也没有 `producerId` 这种纯数字索引。对照这一页，四条工程启示：

1. **占坑要在「校验通过之后」，不要在下单时。** 先鉴权再分配，让失败路径没有可清理的东西；反过来，若先占坑，每一条失败分支都必须记得摘坑，漏一处就是一个永久卡死的键。
2. **存 future 而不是存结果，是把「还没建好」变成一等状态的最省办法。** 一旦表里存的是值，`close`、`disconnect`、超时这三条路径就得各自处理「还没值」的情况；存 future 则让这三条路径共用同一个 `completeExceptionally` 加同一个按值删除。
3. **任何异步链的收敛点都要复查一次目标状态。** `buildProducerAndAddTopic` 开头那三行复查，是整条链上唯一能拦住「主题已加载、schema 已注册，但客户端早已放弃」的地方。这类空转在异步系统里是常态，不是异常。
4. **按值删除是并发表的唯一安全删法。** 全篇五处删除入口都用 `remove(key, 期望值)`，因为同一个键可能在删除动作执行前已经被后来的请求换过。按值比较让「删错了」变成一个可判定的否命题，而不是靠调用顺序的巧合。
