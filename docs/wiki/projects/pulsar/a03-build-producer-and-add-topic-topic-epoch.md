---
project: pulsar
feature: build-producer-and-add-topic-topic-epoch
title: buildProducerAndAddTopic 的 topicEpoch 协商
page_type: feature
schema_version: 2
refs:
  - path: pulsar-broker/src/main/java/org/apache/pulsar/broker/service/ServerCnx.java
    symbols: [buildProducerAndAddTopic, sendProducerErrorResponse, redirectOrFailMigratedProducerInQueue]
  - path: pulsar-broker/src/main/java/org/apache/pulsar/broker/service/AbstractTopic.java
    symbols: [addProducer, incrementTopicEpochIfNeeded, handleTopicEpochForExclusiveProducer, promoteNextWaitingProducerIfIdle, internalAddProducer]
  - path: pulsar-broker/src/main/java/org/apache/pulsar/broker/service/persistent/PersistentTopic.java
    symbols: [addProducer, incrementTopicEpoch, setTopicEpoch, TOPIC_EPOCH_PROPERTY_NAME]
  - path: pulsar-broker/src/main/java/org/apache/pulsar/broker/service/Producer.java
    symbols: [Producer, getTopicEpoch, getAccessMode, closeNow]
  - path: pulsar-broker/src/main/java/org/apache/pulsar/broker/service/PulsarCommandSenderImpl.java
    symbols: [sendProducerSuccessResponse]
  - path: pulsar-common/src/main/proto/PulsarApi.proto
    symbols: [ProducerAccessMode, CommandProducer, CommandProducerSuccess]
---

# buildProducerAndAddTopic 的 topicEpoch 协商

## 先讲个场景

设想一个只允许一个写入者的 topic：订单系统选主，选中的那台机器用独占 producer 往 `persistent://public/default/orders` 写流水，其他机器只能排队等它下线。某天选主机器的网络闪断，客户端在另一台 broker 上重连，看着像是「同一个 producerName 又回来了」，服务端却立刻回了一个 `ProducerFenced`。同一个应用进程里，旧的 producer 对象还活着、还在往里塞消息；新的 producer 对象拿着一个更小的版本号赶到，被判定为过期，直接出局。如果新一代选主接着也断了，第三代 producer 带着更大的版本号进来，才终于接管成功。

这时候你会冒出一串问题。服务端凭什么说第一个回来的人「过期」了？它手里攥着的那个版本号存在哪里，broker 重启之后还认不认？为什么有时候排队的 producer 会先收到一条「还没准备好」的成功响应——客户端明明还没等到真正上线，凭什么先回成功？共享模式的 producer 满天飞，为什么它们的建连从来不抬这个版本号？独占模式明明只是「不接受第二个」，为什么代码里还要专门造一个和主请求 future 并行的排队 future？

答案集中在 `buildProducerAndAddTopic` 之后的那一小段链上：`ServerCnx` 把 topic、配额、schema 都备好之后，最后只做两件事——构造 `Producer`，然后把准入决定权交给 `Topic.addProducer`。准入决定分三步：先在写锁里按访问模式判生死并算出 `topicEpoch`，再把算出来的 epoch 落盘（持久 topic 写 ledger 属性，非持久 topic 只改内存），最后才真的把 producer 放进主题表。`topicEpoch` 就是这套协商的货币：它住在 topic 上、不住在 producer 上，只在独占接管时前进，老客户端重连时把自己上次拿到的那枚硬币带回来对账，对不上账就被 fence。这一页就把这枚硬币的铸造、保存、回带和作废规则从头讲清。

## 一句话职责

`buildProducerAndAddTopic` 在 topic 已加载、配额与 schema 已通过之后构造 `Producer` 并调 `Topic.addProducer(producer, producerQueuedFuture)`：主题侧先复查命名空间归属，再在写锁内由 `incrementTopicEpochIfNeeded` 按 `ProducerAccessMode` 四路分叉——`Shared` 原样返回当前 `topicEpoch`，`Exclusive` 有人就以 `ProducerFencedException` 拒绝，`ExclusiveWithFencing` 先关掉现任与全部等待者，`WaitForExclusive` 则入队等待；独占类路径统一进 `handleTopicEpochForExclusiveProducer`，拿客户端回带的 epoch 与主题现值比大小，小了直接 fence，没带就递增一个新值，带了就按原值重写，持久 topic 把结果写进 ledger 属性 `pulsar.topic.epoch`；最后 `internalAddProducer` 在同一把写锁下做第二道闸并把 producer 放进表，成功后由 `ServerCnx` 回带 `topic_epoch` 的 `CommandProducerSuccess`，排队中的 producer 则提前回一条 `producer_ready` 为假的响应。

## 机制是什么

### 它解决什么

一，**给独占写入提供一条可判定的新旧秩序**。独占 producer 的问题不在于「不许第二个进来」，那用一个布尔标志就够了；问题在于断线重连的乱序。老一代的连接可能在新一代已经接管之后才恢复，老一代的客户端还拿着旧版本号发建连请求。服务端需要一个只增不减的版本号来回答「你是不是已经过期」，这就是 `topicEpoch`。它不追求全局唯一，只要求同一 topic 内单调前进。

二，**让接管不必等老连接先死透**。`ExclusiveWithFencing` 与 `WaitForExclusive` 是两种截然不同的接管姿势：前者不等，现任直接被关、自己立刻上线，代价是现任在途的消息被掐断；后者等，现任正常退出才轮到自己，代价是自己要在队列里睡着。没有 epoch，这两种姿势分不清「现任是被我顶下来的」还是「现任自己走了」；有了 epoch，接管完成的那一刻版本号前进，老一代再回来必然对不上账。

三，**把「排队中」和「已上线」拆成两次回包**。等待型 producer 的建连请求如果只等到真正上线才回包，客户端那边的建连超时会先把请求掐掉，误判成失败。Pulsar 用独立的 `producerQueuedFuture` 把「已入队」提前通知客户端，先回一条不可用的成功响应把客户端的超时解除，再在真正接棒时回第二条。协议里 `producer_ready` 这个字段存在的唯一目的就是这件事。

### 它不解决什么

- **不解决同名 producer 的顶替**。同名冲突（同一 `producerName` 两次建连）走的是主题表 `putIfAbsent` 加替换判定，那是另一套以名字为键的仲裁。本页的 epoch 只管「这个 topic 的独占权换没换代」，不管「这个名字是不是被占了」。两个不同名字的独占 producer 争夺同一个 topic，靠 epoch 分胜负；同一个名字在两条连接上重发，靠名字仲裁。
- **不给共享 producer 发 epoch**。`Shared` 路径不调递增、也不调重写，直接返回主题现值。共享 topic 如果从没有过独占者，这个值就是空的，响应里干脆不写 `topic_epoch` 字段。epoch 不是每个 producer 的身份证，是独占权的代际号。
- **不保证排队顺序的公平性轮转**。等待队列是先入先出的 `ConcurrentLinkedQueue`，但接棒只发生在主题空闲的那一刻；中间如果来了一个 `ExclusiveWithFencing`，整个等待队列会被一次性清空并逐个 fence。排队靠的是「没人插队时我排第一」，不是靠强保证。
- **不做跨 broker 的共识**。epoch 的推进发生在当前 owner broker 的内存与 ledger 属性里，broker 切换靠的是 bundle 归属转移时 topic 重新加载、把属性读回来。它不是 Raft 序号，不跨分区收敛；同一 topic 在同一时刻只归一个 broker 写，这条前提由归属层保证。

### 上下游是谁

- **上游**：`handleProducer` 在 topic 加载、配额、schema、初始订阅全部通过后调 `buildProducerAndAddTopic`，把客户端带回来的 `topic_epoch`（协议字段 11）、`producer_access_mode`（协议字段 10）、`epoch` 三个值原样透传。页面范围从这里开始，连接级的占坑细节不在本页重复。
- **下游**：`Topic.addProducer` → `AbstractTopic.addProducer`（归属复查 → epoch 协商 → 入表）→ 持久 topic 时先落 ledger 属性再记去重状态。非持久 topic 的 epoch 只活在内存里，`incrementTopicEpoch`、`setTopicEpoch` 都是同步返回。
- **响应侧**：成功回包走 `PulsarCommandSenderImpl.sendProducerSuccessResponse` 的六参数重载，epoch 非空才写、为空不写；失败走 `sendProducerErrorResponse`，错误码由 `BrokerServiceException.getClientErrorCode` 按异常类型翻译，其中 `ProducerFencedException` 对应 `ServerError.ProducerFenced`，`ProducerBusyException` 对应 `ServerError.ProducerBusy`。
- **客户端闭环**：客户端把响应里的 epoch 存进 `ProducerImpl` 的字段，下一次建连时通过 `Commands.newProducer` 的参数带回来。服务端从不假设客户端记住了什么——客户端没带，服务端就当作全新独占者递增，这正是老客户端与新客户端共存时的兼容姿势。

<figure class="wiki-viz" data-viz="pulsar-topic-epoch-handshake" data-kind="sequence-diagram" data-title="addProducer 到 sendProducerSuccessResponse 的协商往返：先算 epoch、再落盘、最后入表回包"></figure>

## 数据结构长什么样

### 主题级：epoch 住在 topic 上，独占者与等待队列围着它转

`AbstractTopic` 上与本页相关的字段只有四个，但分工完全不同：

| 字段 | 类型 | 谁写 | 含义 |
|---|---|---|---|
| `topicEpoch` | `volatile Optional<Long>` | epoch 协商成功后（写锁外回填） | 本 topic 当前的独占代际，空表示从未有过独占者 |
| `exclusiveProducer` | `volatile Producer` | 写锁内，在落盘之前就先赋值 | 当前认定的独占者引用，先占位后落盘 |
| `waitingExclusiveProducers` | `ConcurrentLinkedQueue<Pair<Producer, CompletableFuture<Optional<Long>>>>` | 写锁内入队 | 等待接棒的独占候选，元素自带其上线通知 future |
| `producers` | `ConcurrentHashMap<String, Producer>` | 入表时写入 | 已真正上线的 producer 集合，键是 `producerName` |

注意第一个字段的声明位置：`topicEpoch` 标注了可见性却没有单独的锁保护，靠的是所有写操作都在 `lock` 的写锁段内完成、读操作要么也在锁内要么只是拿当前快照比大小。注释对 `exclusiveProducer` 写得最直白——「只在持写锁时写入」。这意味着「认谁当独占者」这个决定是临界区内的原子动作，没有两条建连链能同时把它写成两个人。

还有一个容易被忽略的点：`topicEpoch` 从来没有被清回空的代码。独占者退出时只清 `exclusiveProducer`、只递减计数，epoch 字段原样留着。所以一个经历过独占时代的 topic，之后再来共享 producer，算出来的「当前值」是一个实打实的数字——共享模式不推进它，但会把它原样带进响应。

<figure class="wiki-viz" data-viz="pulsar-topic-epoch-state-diff" data-kind="state-diff" data-title="topic 空与非空两种局面下 epoch 的变化：共享不动、独占递增、回带原值重写"></figure>

### Producer 级：客户端带回来的 epoch 住在 Producer 的一个字段里

`Producer` 构造时把两个值原样收下：`accessMode`（`final` 的枚举）与 `topicEpoch`（一个 `Optional<Long>`，可变但只在构造时被赋值）。客户端第一次建连不带 epoch，字段就是空；重连时把上次响应里拿到的数字带回来，字段就是那个数字。服务端全程只读它两个用途：一是与主题现值比大小判 fence，二是决定这次走「重写原值」还是「递增新值」。它不存自己的实际 epoch——实际 epoch 在协商完成后以回包形式发回客户端，服务端自己只在 topic 的字段里留一份。

把两个层次对照起来看，epoch 的一生是这样的：客户端字段里躺着「我上次的代号」→ `buildProducerAndAddTopic` 把它塞进 `Producer` → `handleTopicEpochForExclusiveProducer` 拿它和 topic 字段对账 → 对账通过后 topic 字段被刷新成新值（或原值）→ 回包把新值发回客户端 → 客户端存进自己的字段。服务端 topic 字段是唯一权威，客户端字段只是缓存。

### 协议级：三个字段构成这场协商的全部台词

`CommandProducer` 里与本页相关的字段只有两个：`producer_access_mode`（字段 10，缺省 `Shared`）决定走哪条分支，`topic_epoch`（字段 11，可选）是客户端上次拿到的代号。协议注释把后者的语义写死了：第一次留空，之后每次重连都带同一个数，直到被新一代取代。

`CommandProducerSuccess` 里与本页相关的也有两个：`topic_epoch`（字段 5）只在需要独占时才写，`producer_ready`（字段 6，缺省真）区分「已入队」与「已上线」。写包的那一方是 `Commands.newProducerSuccessCommand` 的六参数重载：`topicEpoch.ifPresent(ps::setTopicEpoch)` 决定字段 5 写不写，`setProducerReady` 把就绪标志原样写回去。三参数的短重载写死空 epoch 与就绪真，那是同连接重复请求复用路径的事，本页不展开。

<figure class="wiki-viz" data-viz="pulsar-topic-epoch-trace-path" data-kind="trace-path" data-title="topicEpoch 从客户端字段出发、经 Producer 与 topic 对账、落 ledger 属性、再随响应回客户端的完整轨迹"></figure>

### 枚举级：四种访问模式是四种姿势，不是四个等级

`ProducerAccessMode` 的枚举值值得逐字看：`Shared` 是「跟大家共存」，`Exclusive` 是「我来时必须没人，有人立刻走」，`WaitForExclusive` 是「有我先等着，没人时我再上」，`ExclusiveWithFencing` 是「有人我也上，先把人全关了」。它们不是权限递增关系——`Exclusive` 与 `WaitForExclusive` 争的是同一把独占椅子，区别只在抢不到时是立即失败还是排队；`Shared` 与独占者天然互斥，谁先占下 topic，另一方就进不来，Shared 撞见独占者回的是 `ProducerBusy`，独占者撞见共享者回的是 `ProducerFenced`，错误码都不一样，这一点在机制层先记住。

## 怎么实现的

### 第一步：buildProducerAndAddTopic 只留一道闸，然后直接建 Producer

进到本方法是整条建连链的最后一段，前面已经备齐了 topic 对象、schema 版本、初始订阅。方法开头的三行是整页最值得背的一处复查：如果连接级的 `producerFuture` 已经被打成异常（客户端先关了、连接断了），就打一条「Skipped producer creation after timeout on client side」的日志，按值把坑摘掉，直接返回。它不建 `Producer`、不碰 topic——topic 已经加载、schema 已经注册全都作废，但无所谓，因为留一个没人认领的 producer 在主题表里，比这点空转浪费贵得多。

复查通过后，这个方法做三件小事：新建一个 `producerQueuedFuture`（类型是 `CompletableFuture<Void>`，只表「已入队」这一次事件，跟主 future 不是一回事）；用前面备齐的参数构造 `Producer` 对象（把 `producerAccessMode`、`topicEpoch`、`epoch`、`schemaVersion`、`requiresSchemaVersion` 一并收下，构造器只做纯数据整理，不碰 IO、不失败）；然后调 `topic.addProducer(producer, producerQueuedFuture)` 并在其结果上挂两个回调——一个是最终的成败收尾，一个是排队通知。整条链的异步编排只在这一处：主回调走 `thenAcceptAsync`，排队回调走 `producerQueuedFuture.thenRunAsync`，都钉在 `ctx.executor()` 上。

这里要特别分清两个 future 的分工。主 future（连接级的那个）表「这个 producerId 最终建没建好」，是消息投递的索引；排队 future 表「这个 producer 是否已经在主题侧入队等待」，是给客户端解除超时的信号灯。两个 future 解耦，正是为了「入队」这个中间态可以先于「上线」被通知到：如果只用一个 future，排队这件事在类型上根本表达不出来。

### 第二步：Topic.addProducer 是三段式，epoch 在第二段、入表在第三段

`AbstractTopic.addProducer` 的实现只有短短几行，但三段顺序是全页的主心骨。第一段调 `brokerService.checkTopicNsOwnership(getName())` 复查 bundle 归属——topic 是在本连接上加载的，中间隔了配额、schema、初始订阅好几段异步，bundle 可能已经被卸走，这段复查等于是用一次元数据往返把「我还认不认这个 topic」重新钉死，不属于本机就以 `ServiceUnitNotReadyException` 失败，客户端重新 lookup。

第二段才进 `incrementTopicEpochIfNeeded(producer, producerQueuedFuture)`，它返回的不是布尔值而是一个 `CompletableFuture<Optional<Long>>`，值就是本 producer 应当拿到的那枚 epoch——共享模式原样返回现值，独占模式返回新算的值，排队模式返回一个现在还没人填的空 future。第三段 `thenCompose` 到 `internalAddProducer`，这里才真的把 producer 放进主题表，并在这一步上挂了一个 `whenComplete` 守卫：入表一旦失败，立刻调 `handleExclusiveProducerAddFailed` 把第二段可能已经占下的 `exclusiveProducer` 占位回滚。最后 `thenApply` 把使用计数加一，并把 epoch 原样透传给上层。

三段式的好处是每一段的失败语义都不一样：第一段失败是「topic 换了主人」，第二段失败是「独占权没抢到」或「排队被 fence」，第三段失败是「名字冲突或上限到了」。外层 `ServerCnx` 的异常分支只需要看 `getCause()` 的类型就知道往哪条消息映射，不需要再猜。

### 第三步：incrementTopicEpochIfNeeded 全程在写锁里，Shared 是唯一不碰 epoch 的分支

这个方法进来先拿 `lock.writeLock()`，整个 `switch` 都在锁内跑完才释放。这不是小题大做——「有没有独占者」「有没有人在排队」「主题表空不空」这三个谓词必须在同一个临界区里一起看，否则两条建连链可能同时读到「当前没人」而双双获胜。

`Shared` 分支的判定只有一句：如果已有独占者或等待队列非空，回 `ProducerBusyException`（文案点名现任独占者）；否则直接返回 `completedFuture(topicEpoch)`。注意它返回的是主题的现值本身，可能是空（从未有过独占者）、也可能是一个老数字（经历过独占时代）。它不递增、不重写、不落盘——共享 producer 加入多少个，epoch 都纹丝不动。这正是「共享模式不无谓抬高 fencing 版本」的字面实现：fencing 版本只在独占权易手时前进，不在普通写入时前进。

`Shared` 撞见独占者为什么回 `ProducerBusy` 而不是 fence？因为共享者没有「夺权」的意图，它只是想加入一个已经被独占者占满的 topic——回 busy 让客户端按名冲突处理、退避或放弃，比回 fence（语义是「你已被永久取代，请关掉自己」）诚实得多。错误码的选择在这里直接决定了客户端是重试还是自杀。

### 第四步：Exclusive 与 ExclusiveWithFencing，两种「独占」的差别在抢不到椅子时才显形

`Exclusive` 分支有两道拒绝线。第一道：已有独占者或等待队列非空，直接 `ProducerFencedException`——注意错误类型变了，从 busy 变成 fenced，语义是「这个 topic 的独占权已经有主了，你连排队的资格都没有，因为你声明的是立即独占」。第二道：主题表非空（已有共享 producer 在写），同样 `ProducerFencedException`，文案是「Topic has existing shared producers」。两道线全过（topic 彻底空、没人排队），才进 `handleTopicEpochForExclusiveProducer` 算 epoch。`Exclusive` 的姿势一句话：椅子空着我才坐，有人我立刻走人，绝不排队、绝不赶人。

`ExclusiveWithFencing` 恰好相反，它的第一动作是清场。条件是「已有独占者或主题表非空」：先把等待队列拷一份出来、原队列立刻清空，然后逐个把等待者的 future 打成 `ProducerFencedException("Fenced out")` 并把等待者本人关掉；再遍历主题表把每一个现存 producer 逐个关掉。清场做完才走进同一条 `handleTopicEpochForExclusiveProducer`。代码注释写得很明白：不清等待队列的话，关掉现任的任意一个动作都会触发等待者的提升，于是「我正要接管」会和「排队第一个接管」撞车。所以清场必须在关人之前完成，这是整个方法里最细的一处顺序。

还有一个隐藏细节：循环关人用的是 `close(true)`（从主题表摘除），而等待者的 future 是先打异常再关人。被 fence 的等待者拿到的是 `ProducerFenced` 错误码（外层翻译），它在客户端的语义是「永久出局、请关掉自己重建」，而不是「再等等」。`ExclusiveWithFencing` 的新任者拿到 epoch 上线后，等待队列是空的——排队资格这个东西，在有人强行夺权时会被一把清零。

### 第五步：WaitForExclusive 把自己挂进队列，先领一张「已排队」的回执再睡

`WaitForExclusive` 分支的判定和 `Exclusive` 共享前半句：`hasExclusiveProducer()` 或主题表非空，就判定为「现在抢不到」。此时的动作有三件，按顺序一件不能错：往 `waitingExclusiveProducers` 里加一对（producer 本人、一个新建的待填 future）；把本 producer 的 `producerQueuedFuture.complete(null)` 完成（就是第一步里新建的那盏信号灯）；返回那个新建的 future 本身——它现在是挂起状态，整条 `addProducer` 链就此停在这里，直到有人来填它。

`producerQueuedFuture.complete(null)` 这一下会立刻触发 `ServerCnx` 那边挂的 `thenRunAsync` 回调，于是客户端马上收到 `topic_epoch` 为空、`producer_ready` 为假的成功响应：它的建连请求被标记为已响应、超时解除，但真正的 future 还挂着。客户端在这一刻唯一能做的就是继续等第二条同 `request_id` 的响应——协议注释原话是「客户端会避免给创建请求设超时，一直等到 `producer_ready` 为真的后续响应」。注意这一条排队响应里 epoch 是空的（六参数重载写的是 `Optional.empty()`），所以排队中的 producer 还不知道自己最终会拿到几号 epoch，这正是它不能先发消息的原因。

反过来，如果 topic 现在是空的（没独占者、没人在写），`WaitForExclusive` 不排队，直接走 `handleTopicEpochForExclusiveProducer` 立刻上线——排队是给「有人」准备的，「没人」就别走弯路。

### 第六步：handleTopicEpochForExclusiveProducer 用一道大小比较判 fence，再决定递增还是重写

所有独占类路径（`Exclusive`、`ExclusiveWithFencing`、`WaitForExclusive` 直接上线）最后都汇到这个私有方法。它做的第一件事是拿账：producer 带来的 epoch 如果存在且严格小于 topic 现值（空现值按 -1 算），直接以 `ProducerFencedException` 失败，文案里同时点出当前值与 producer 的旧值。「严格小于」这三个字体现在比较符号上——等于不算过期，大于也不算过期。为什么等于放行？因为同一个 producer 断线重连时带的正是上次的现值，相等就是「我还是上次那个人」。为什么大于也放行？因为主题现值还比客户端小，说明客户端手里的代号比服务端新，最常见的成因是 topic 刚从旧 ledger 快照里恢复、账还没追上；直接按客户端的数字重写，等于把账拉平。

比对通过后，它先在锁内把 `exclusiveProducer = producer` 占位——注意此刻落盘还没开始、producer 还没进主题表，独占占位已经生效了，于是任何并发进来的建连都会在 `hasExclusiveProducer()` 这一谓词上撞墙。这是一个「先认人、后落户」的窗口：认人由内存完成，落户由落盘加进表完成，中间如果落盘失败，下面的 `exceptionally` 守卫会把占位释放掉。

然后是二选一：producer 带了 epoch 就 `setTopicEpoch(producer 的值)`（原样重写，值不变，落盘动作照样发生，因为服务端无法断言 ledger 里的属性与自己内存里的现值一致）；没带就 `incrementTopicEpoch(topicEpoch)`（在现值上加一，空按 -1 起步所以首个 epoch 是 0）。这条 future 失败时仅做一件事——`releaseExclusiveProducer(producer)` 把占位释放并尝试提升下一个等待者。成功时在 `thenApply` 里把 topic 字段刷新为新值并把整条 epoch 透传出去。刷新发生在落盘完成之后，所以「内存现值」永远不会领先于「已落盘值」——除非落盘本身是同步完成的内存版（非持久 topic），那种情况两者本来就是同一份内存。

### 第七步：落盘分两种实现，持久 topic 写 ledger 属性、非持久 topic 只改内存

`incrementTopicEpoch` 与 `setTopicEpoch` 是 `AbstractTopic` 上的抽象方法，两种 topic 实现给出了截然不同的语义。

持久 topic 的 `incrementTopicEpoch` 定义只有一行：`currentEpoch.orElse(-1L) + 1`，然后转调 `setTopicEpoch`。真正的落盘在 `setTopicEpoch` 里：它拿着 epoch 的字符串形式调 `ledger.asyncSetProperty(TOPIC_EPOCH_PROPERTY_NAME, ...)`，属性名常量就是 `pulsar.topic.epoch`，回调成功才把 future 完成、失败才把异常塞进 future。与之对称的是 topic 构造时的读取：重建 `PersistentTopic` 时检查 ledger 属性里有没有这个键，有就解析成数字填回 `topicEpoch` 字段。这条读写回路保证的是 broker 重启、bundle 迁移之后 epoch 不归零——老客户端带回来的 5 号代币，在新 broker 上依然要跟 5 号现值对账，对不上就被 fence，不会因为换了台机器就复活。

非持久 topic 的两个实现都是同步返回：`incrementTopicEpoch` 直接 `completedFuture(currentEpoch.orElse(-1L) + 1)`，`setTopicEpoch` 直接 `completedFuture(newEpoch)`。没有 ledger 可以写，epoch 就只活在 `AbstractTopic` 的字段里，broker 重启即清零。它的正确性靠的是非持久 topic 本来就没有「重启后恢复」的承诺——数据都不留了，代际号留不留无所谓。两个实现的共同契约只有一个：传入什么、返回什么，递增的那条路永远是「现值加一」，首个 epoch 永远是 0。

### 第八步：internalAddProducer 的第二道闸，专治「epoch 算完了却没资格入表」的人

epoch 协商成功不等于能上桌。第三段 `internalAddProducer` 在写锁内先复查四件事：topic 是否被 fence（`checkTopicFenced`）、是否已迁移、是否已终止，然后是本页最关键的第二道闸——producer 不是 `Shared` 且 `exclusiveProducer != producer`，就以 `ProducerFencedException("Fenced out")` 失败。这一句是在回答一个微妙的问题：一个独占类 producer 在 epoch 阶段占了位、排了队，受了一路绿灯，终于轮到它入表时，凭什么再验一次身份？因为中间隔着落盘那段异步，期间 `exclusiveProducer` 可能已经易手（比如一把 `ExclusiveWithFencing` 插进来清了场），或者自己在排队期间被上层关掉了。第二道闸把「我是不是现在这个 topic 的认定的独占者」重问一遍，问的不是账本而是占位引用本身。

对 `WaitForExclusive` 的排队者而言，第二道闸的通过条件正好解释了接棒的时序：它先在 `promoteNextWaitingProducerIfIdle` 里被设成 `exclusiveProducer`，再走落盘、再填自己的 waiting future；主链恢复执行后进 `internalAddProducer`，此时 `exclusiveProducer == producer` 成立，才放行进表。排队者从来没有「跳过 epoch 直接入表」的捷径，每一步都要等前一步的占位落地。

通过所有闸后，才是 `producers.putIfAbsent(producerName, producer)`：返回空表示新名字登记成功，非空表示同名冲突，转 `tryOverwriteOldProducer`。这一段的名字仲裁不在本页范围，但要点是它的失败会触发 `addProducer` 第三段那个 `whenComplete` 守卫——`handleExclusiveProducerAddFailed` 检查「我是不是占位者、且我没能进表」，是的话把 `exclusiveProducer` 红包让给表里现存的任意一个 producer（如果有），再尝试提升下一个等待者。这一手避免了「独占占位指向一个永远进不了表、也永远不会被关的幽灵 producer」——幽灵不关，占位永远不释放，等待队列永远接棒不了。

### 第九步：成功回包有两次，producerFuture.complete 的返回值是唯一防重闸

`addProducer` 整条链完成（epoch 已定、已入表）后，回到 `buildProducerAndAddTopic` 的成功回调。它先看 `isActive()`——连接还在不在。不在就 `producer.closeNow(true)` 把刚入表的 producer 从主题里摘掉，再把主 future 打成 `IllegalStateException("Producer created after connection was closed")`，最后按值摘坑。

连接还在，再看 `producerFuture.complete(producer)` 的返回值：返回真是「我第一个完成了这个 future」，于是回六参数成功响应（`lastSequenceId`、`schemaVersion`、`newTopicEpoch`、`producer_ready=true`），并调一次 `brokerInterceptor.producerCreated`。返回值是假，说明主 future 已被更早的关闭命令完成——producer 虽然建出来也入了表，但已经没人认领，回调里走 `producer.closeNow(true)` 把它摘掉，日志写「Cleared producer created after timeout on client side」。注意这两条分支共用同一句「建了也要回收」的处理，只是触发原因不同：一条是业务上的超时放弃，一条是连接直接死了。防重闸必须是 `complete` 的返回值而非事前判空，因为判空与完成之间隔着别的线程可能插入的关闭动作——先抢完成权、再回包，是这条链上唯一不漏的顺序。

排队那条 `producerQueuedFuture.thenRunAsync` 回调在此时已经跑过一次（若是排队者）：它在更早的时刻就回了 `producer_ready=false` 的响应，还顺带调了一次 `producerCreated`。所以一个排队上线的 producer，拦截器在它的生命周期里会收到两次 `producerCreated`——一次是「已入队」、一次是「已上线」——看代码的人若只数次数会困惑，知道这条双通道就明白：判定「真正上线」的正确信号是 `producer_ready=true` 的那条响应，而不是拦截器的调用次数。

### 第十步：失败出口分四类，fence 与 busy 的日志等级都不一样

`addProducer` 链的失败统一落进 `buildProducerAndAddTopic` 的 `exceptionallyAsync`。它先取 `ex.getCause()`，按类型分流：`TopicMigratedException` 走迁移专用出口（查目标集群地址，够格就发 `sendTopicMigrated` 引导客户端去新集群重建，不够格退回普通失败）；不是迁移异常时再细看——是 `ProducerFencedException` 只打 debug 日志，其余异常打 warn 日志带堆栈。日志等级的差别不是随手写的：fence 是预期内的业务拒绝（老一代回来被拦），天天打 warn 会把真正的异常淹没；其余失败（归属丢失、名字冲突、落盘失败）才是值得值班人半夜起来看的那种。

分流之后（迁移够格的路径除外），收尾只有两句：`producer.closeNow(true)` 把这个半成品 producer 从主题表摘干净；若 `producerFuture.completeExceptionally(ex)` 返回真，就用 `BrokerServiceException.getClientErrorCode(ex)` 翻出错误码回一条 `CommandError`。`completeExceptionally` 的返回值同样是防重闸——若这条链失败的速度比客户端的关闭命令慢，future 已经异常完成，就不回第二条错误响应，避免一条 `request_id` 收到两个答复。错误码翻译表里与本页直接相关的有两行：`ProducerBusyException`（以及同名冲突的 `NamingException`）翻成 `ServerError.ProducerBusy`，`ProducerFencedException` 翻成 `ServerError.ProducerFenced`。前者是「现在不行、退避重试」，后者按协议注释是「永久出局、应用层应关掉这个 producer 重建一个」，客户端拿到 fence 还去重试只会被 fence 第二次。

还要留意迁移出口里那个二次判定：`redirectOrFailMigratedProducerInQueue` 在有目标地址的前提下还要求 `topic.shouldProducerMigrate()` 成立才引导迁移；不成立（比如复制 backlog 还堆着）就退回普通失败并 `closeNow` 摘掉半成品。宁可让客户端失败重试，也不让在途复制消息因为迁移丢失——epoch 协商在这里只是被借用了迁移的出口，本质仍是「先抢占位、抢不到就体面退场」。

### 第十一步：接棒只在 removeProducer 之后发生，promote 有三重前置条件

独占者退出走 `removeProducer` → `handleProducerRemoved`。后者先递减使用计数，再看一个优化条件：只有「当前有独占者」或「主题表已空且等待队列非空」时，才进 `releaseExclusiveProducer`。这个条件挡住的是无意义的锁竞争——共享 producer 的增删根本不碰等待队列，没必要每次都拿写锁。

`releaseExclusiveProducer` 在写锁内做的事也只有两件：若退场者就是当前占位者，把 `exclusiveProducer` 清空；然后调 `promoteNextWaitingProducerIfIdle`。后者自己还有三重前置：占位必须为空、主题表必须为空、`poll()` 必须能取到等待者。三条全过，才把取到的那个设成新占位，按它自带的 epoch 走 `setTopicEpoch`（带了）或 `incrementTopicEpoch`（没带），成功后把 topic 字段刷新、把等待者那个一直挂着的 future 完成——主链在这一刻恢复，继续走进 `internalAddProducer` 入表。失败时则把等待者 future 打异常、调 `releaseExclusiveProducer` 递归释放，试下一个。之所以完成的是那个等待者自带的 future 而非新造一个，是因为入队时它就被 `Pair` 包着存进队列里，插入与唤醒用的是同一个对象，中途不需要任何映射表查找。

失败的 `exceptionally` 手写也要留意：`incrementTopicEpoch` 那条落盘 future 的失败分支调 `releaseExclusiveProducer(producer)`——但守卫是「占位还指向我才清」，若期间占位已经易手，释放也无害。所以落盘失败不会把别人的占位误清，这是「先占位、后落盘」这个顺序能成立的兜底。

### 第十二步：客户端侧的回带是无条件存储，服务端侧的对账只认独占模式

服务端这一页讲完，还剩半圈要闭合：客户端怎么记住、何时回带。`ProducerImpl` 有一个字段专门存 epoch，初次建连为空。每次成功响应回来，在 synchronized 块里无条件地写一句 `topicEpoch = response.getTopicEpoch()`——注意这句没有看 `accessMode`，共享 producer 也会把响应里的值存下来（响应里大概率是空，除非 topic 经历过独占时代、现值非空被共享路径原样带回）。下一次建连时，`Commands.newProducer` 把它原样塞进字段 11 发出去。

服务端侧的对账却只发生在独占类路径：`Shared` 分支根本不读 `producer.getTopicEpoch()`，客户端带回来的旧值在共享路径上是被无视的。这意味着一个先独占、后改共享的客户端，带着旧 epoch 来建共享 producer，不会因为 epoch 过期被拒——共享路径没有「过期」这个概念，它只有「现在有没有独占者挡路」。反过来，先共享、后改独占的客户端第一次带了空 epoch 进独占路径，服务端当作新独占者递增一个新号——共享时代存下的那个空值（或老值）在这里只有「有」和「没有」的意义。

还有一个响应侧的细节值得点出：排队响应的 epoch 为空，客户端在 `ClientCnx.handleProducerSuccess` 里遇到 `producer_ready` 为假直接 `markAsResponded()` 返回、根本不走组装 `ProducerResponse` 的分支，所以排队响应不会覆盖客户端字段里已存的 epoch（它本来也还没拿到新值）。只有 `ready=true` 那条响应才把新 epoch 写进 `ProducerResponse` 并完成客户端的建连 future。至此闭环完整：服务端算一次、客户端存一次、下次重连再对一次账，整个 topicEpoch 的生命周期就是这一圈。

<figure class="wiki-viz" data-viz="pulsar-topic-epoch-queued-flow" data-kind="flow-chart" data-title="四种访问模式在 incrementTopicEpochIfNeeded 内的分叉：谁放行、谁 fence、谁清场、谁排队"></figure>

## 一次操作里数据怎么变

设想 topic `persistent://public/default/orders` 刚起步：ledger 属性里没有 `pulsar.topic.epoch`，`topicEpoch` 为空，主题表空，等待队列空。来看三代独占者轮换时这几个值怎么变。

### 第一代：无 epoch 的 Exclusive 上线，epoch 从空变 0 并落盘

| 步 | 谁 | 动作 | 此刻状态 |
|---|---|---|---|
| 0 | 客户端 | 发 `CommandProducer`：`access_mode=Exclusive`、`topic_epoch` 不带 | 服务端 topicEpoch 空 |
| 1 | 服务端 | `buildProducerAndAddTopic` 复查主 future 未异常，构造 Producer（其 epoch 字段空）、新建排队 future | 对象已存，未入表 |
| 2 | 服务端 | `checkTopicNsOwnership` 通过 | — |
| 3 | 服务端 | `incrementTopicEpochIfNeeded`：Exclusive 分支，主题表空、无占位无队列，过 | — |
| 4 | 服务端 | `handleTopicEpochForExclusiveProducer`：无回带值，跳过 fence 比对；先 `exclusiveProducer = 第一代` 占位 | 占位已指向第一代，表仍空 |
| 5 | 服务端 | `incrementTopicEpoch(empty)` → `setTopicEpoch(0)` → `asyncSetProperty("pulsar.topic.epoch", "0")` 落盘成功 | ledger 属性 = 0 |
| 6 | 服务端 | `thenApply` 回填：`topicEpoch = Optional[0]`，透传 0 | topic 现值 = 0 |
| 7 | 服务端 | `internalAddProducer`：非 Shared 且占位是我，过闸；`putIfAbsent` 登记成功 | 表里有第一代 |
| 8 | 服务端 | 主 future `complete` 返回真，回 `topic_epoch=0, producer_ready=true` | 客户端存下 0 |
| 9 | 客户端 | `topicEpoch = 0`，开始写消息 | — |

第 4 步与第 5 步之间的窗口是这套设计最脆弱也最精妙的地方：占位已经生效、落盘还没完成。此时第二个独占请求进来，会在 `hasExclusiveProducer()` 上撞墙被 fence——它甚至不需要等落盘，因为占位是同步的。如果第 5 步落盘失败，`exceptionally` 守卫把占位释放（且主题表里根本没有第一代，无任何残留），等待者若有则顺势接棒。

### 第二代：第一代断线未归，ExclusiveWithFencing 强行接管，epoch 变 1

| 步 | 谁 | 动作 | 此刻状态 |
|---|---|---|---|
| 0 | 网络 | 第一代连接闪断，broker 还没把它的 producer 从表里摘干净（或已摘） | epoch=0，第一代可能还在表里 |
| 1 | 客户端 | 第二代发 `ExclusiveWithFencing`，不带 epoch | 表视情况非空 |
| 2 | 服务端 | 清场：等待队列整体清空（为空则无事），主题表逐个 `close(true)` | 第一代被关并摘表，占位经关闭路径释放 |
| 3 | 服务端 | `handleTopicEpochForExclusiveProducer`：第二代无回带值，占位=第二代，`incrementTopicEpoch(0)` → `setTopicEpoch(1)` 落盘 | 属性=1，现值=1 |
| 4 | 服务端 | 入表成功，回 `topic_epoch=1` | 客户端存下 1 |

注意第 2 步与第 3 步之间没有等待队列的提升窗口：清场时队列已空，关掉第一代触发的 `releaseExclusiveProducer` 里 `poll()` 取到空，无事发生。这正是第四步代码注释担心的竞态被提前拆掉的样子——清场必须先于关人，否则第一个被关的现任会把队列第一个人提升上来，第二代的 fence 动作就变成了给别人做嫁衣。

### 老一代回归：带着 0 号来对账，被 fence 出局

第一代的连接在这时恢复，客户端用同一进程里的旧 `ProducerImpl` 带着 `topic_epoch=0` 重连（假设它用 `Exclusive` 重建）：

| 步 | 谁 | 动作 | 此刻状态 |
|---|---|---|---|
| 0 | 客户端 | 发 `CommandProducer`：`access_mode=Exclusive`、`topic_epoch=0` | — |
| 1 | 服务端 | `incrementTopicEpochIfNeeded`：Exclusive 分支，`hasExclusiveProducer()` 为真（第二代在位） | 直接 fence |
| 2 | 服务端 | 回 `ProducerFenced` 错误（异常在 `handleTopicEpochForExclusiveProducer` 之前就已产生） | 客户端应关掉自己重建 |

注意这一步的 fence 发生得比想象中更早：它甚至没走到大小比较那一步，因为 `Exclusive` 分支的第一道拒绝线（已有独占者）就足够了。大小比较那道账是在「题面空着、但你带来的号太小」时才用的——典型的场景是：第二代用完正常退出，topic 空了，第一代才回来。此时没有占位、主题表空，`Exclusive` 的两道线全过，进入 `handleTopicEpochForExclusiveProducer`，这时才拿 0 与现值 1 比大小，判定过期。两种死法回的都是同一个 `ProducerFenced`，但触发点不同：一个是「位子有人」，一个是「你的号太小」。排障时看日志文案就能分辨是哪一条——文案里带现值与旧值的必是大小比较那条。

### 排队者接棒：WaitForExclusive 的两次回包

换一个局面：第二代在位时，第三代以 `WaitForExclusive` 建连：

| 步 | 谁 | 动作 | 此刻状态 |
|---|---|---|---|
| 0 | 客户端 | 发 `WaitForExclusive`，不带 epoch | 第二代在位，epoch=1 |
| 1 | 服务端 | 入队 `(第三代, pending future)`，完成排队 future | 队列 = [第三代] |
| 2 | 服务端 | 排队回调触发，回 `producer_ready=false`、epoch 为空 | 客户端解除建连超时，继续等 |
| 3 | — | 第二代正常退出，`removeProducer` → `releaseExclusiveProducer` → `promoteNextWaitingProducerIfIdle` | 占位先清空 |
| 4 | 服务端 | `poll()` 取到第三代，设为占位；第三代无回带值，`incrementTopicEpoch(1)` → `setTopicEpoch(2)` | 属性=2，现值=2 |
| 5 | 服务端 | 完成第三代那个 pending future，`addProducer` 链恢复 | — |
| 6 | 服务端 | `internalAddProducer` 第二道闸：占位是我，过；入表 | 表里有第三代 |
| 7 | 服务端 | 主回调回 `topic_epoch=2, producer_ready=true` | 客户端存下 2，开始写 |

整条链的精妙之处在第 2 与第 7 步之间：客户端名义上「建连成功」过一次（第 2 步），实际上要等到第 7 步才真的能写。中间那个 pending future 就是这段等待期在服务端类型系统里的表示——它不是没有，而是还没填。对照第一代的直达路径（9 步变完即写），排队路径的额外步数全花在「先领回执、再慢慢等位子」上。

## 关键取舍

### 取舍一：epoch 存在 topic 上并落 ledger 属性，而不是记在 producer 自己身上

放弃的是「每个 producer 拿自己的本地计数自证身份」的轻量方案。那样的话服务端要对每个 producer 各自维护一个期望值，任何人报上来的数字都可以自说自话，fence 判定退化成「你报的号够不够大」，而「够大」这件事无法被第三方约束，等于没有判定。

换回来的是一个全 topic 唯一的账本：`topicEpoch` 字段一直在服务端、且持久 topic 还要把它写进 ledger 属性。代价是每次独占接管多一次 `asyncSetProperty` 的元数据往返——但这个代价只在接管时付出（低频），不在每条消息上付出（高频）。把低频的正确性成本换高频路径的零成本，是这类设计最常见的划算买卖。重启或迁移后属性被读回，账本不因机器更换而归零，fence 语义才跨机器成立。

### 取舍二：Shared 模式完全不推进 epoch

放弃的是「让每个 producer 都领一个号、统一管理」的整齐模型。那种模型下共享 producer 每次建连都要落一次属性，topic 上有几十个共享 producer 时 epoch 账本会被写爆，而且 epoch 推进得毫无意义——共享者之间根本不存在「新旧」关系。

换来的是 epoch 只在独占权易手时才变，数值长时间停在同一个数字上，任何偏离都醒目可见。共享路径直接返回现值不落盘，建连成本回到纯内存操作。代价是共享 producer 的响应里可能带着一个它从没申请过的 epoch（历史独占留下的现值），客户端无条件存下、重连时在共享路径上被无视——这是一笔小小的协议噪音，但不影响正确性：对账只在独占路径发生。

### 取舍三：Exclusive 失败是立即 fence，WaitForExclusive 排队，ExclusiveWithFencing 是清场夺位

放弃的是「所有独占请求用同一种失败方式」的统一模型。用统一模型的话，要么排队（强行夺位的请求被迫等现任自然退出，夺位就名存实亡），要么立即失败（正常交接场景里接班者无谓地失败一次、白白多一轮 lookup）。

换来的是三种姿势各就其位：`Exclusive` 表示「我要独占，没有就滚」；`WaitForExclusive` 表示「我要独占，先排着」；`ExclusiveWithFencing` 表示「我就是新主，老主立刻滚」。代价是协议面上有三种错误语义的碰撞——同一个 topic 上，一个 busy（共享撞独占）、一个 fenced（独占撞车）、一个被清场 fence（等待者被夺位波及），客户端写重试逻辑时必须能区分这三者，否则「被 fence 了还重试」会陷入死循环，被 busy 吓住直接放弃又会误杀本可退避成功的请求。

### 取舍四：排队通知与上线通知拆成两个 future、两次回包

放弃的是「建连请求只回一次、回的时候要么成功要么失败」的简单契约。单次回包模型下，排队中的 producer 只能在两头落座：要么假装成功（客户端误以为能写、消息石沉大海），要么假装失败（客户端误判超时、关掉一个其实在正常排队的 producer 再重建，队列状态全乱）。

换来的是排队 future 独立完成、`producer_ready` 先假后真两次回包，客户端在 ClientCnx 侧用 `markAsResponded` 把假成功当作「已收到响应、解除超时、继续等」处理，真正的完成信号只认 `ready=true` 那条。代价是同一次建连在拦截器侧会触发两次 `producerCreated`、协议上多一轮同 `request_id` 的往返、客户端的状态机多一种「已入队未上线」的中间态——但这些代价全部集中在建连这一条低频路径上，消息热路径不受任何影响。

## 边界与常见误解

**误解一：以为 `topicEpoch` 记在 `Producer` 自己身上，所以 producer 重启就重新计数。** 实际恰恰相反：权威值在 `AbstractTopic.topicEpoch` 字段（持久 topic 还落 ledger 属性），producer 字段里那个只是客户端回带的上次代号。producer 连着换三代，topic 上的账只认最新值，老代号回来就被 fence。第一代的代号之所以「过期」，不是因为它老了，而是因为账本上已经写了更大的数。

**误解二：以为 `Exclusive` 抢不到椅子只是排队失败、回个 busy 就完了。** 实际回的是 `ProducerFenced`，语义是「你已被永久取代」：客户端收到 fence 的标准动作是关掉自己重建成新 producer，而不是退避重试同一个请求。把这两种错误码混为一谈，客户端会在同一个旧代号上无限重试，每次都被大小比较那一道账挡回来。

**误解三：以为 `WaitForExclusive` 排入队列后什么响应都不会收到，要等到接棒才有消息。** 实际是入队的瞬间就通过排队 future 回了一条 `producer_ready=false` 的成功响应，客户端据此解除建连超时、把真正的等待无限延长。若客户端只认「收到成功响应就开始发消息」，这一条假成功会让它往一个还没上线的 producer 上塞消息——判断能不能写的正确信号永远是 `ready=true` 的那一次回包。

**误解四：以为共享 producer 也会领一个 epoch、也会让版本号前进。** 实际 `Shared` 分支直接返回现值、不递增、不落盘，几十个共享 producer 建连一万次，epoch 数字都不动。响应里如果出现非空 epoch，那是 topic 历史上经历过独占时代留下的现值被原样带回，不是这一次申请来的。把数值变化当成「有 producer 加进来」的计数器读，会在共享 topic 上完全读错。

**误解五：以为独占接管的顺序是先落盘成功再宣布占位。** 实际是反的：`handleTopicEpochForExclusiveProducer` 先在锁内把 `exclusiveProducer` 指向新任，再去落盘；落盘失败才由守卫释放占位。这个先占后落的窗口里，并发建连在谓词层面已被挡住——这不是疏忽，是为了让「认新主」这个决定在临界区内原子生效，落盘只是事后补账。若反过来先落盘再认主，窗口里两个请求都可能读到「暂无占位」而双双以为自己接管成功。

**误解六：以为同一个 producer 断线重连带回的 epoch 只要不相等就会被 fence。** 实际判定是严格小于才 fence：相等放行（还是同一个人）、大于也放行（按其代号重写账本）。恰恰是「大于放行」这一条让 topic 从旧快照恢复、服务端账落后于客户端时能自动拉平，而不是把所有带新号的客户端都误杀掉。

**误解七：以为 `ExclusiveWithFencing` 只是把现任关掉自己上台，排队的人不受影响。** 实际它先整体清空等待队列、逐个把等待者 future 打成 `ProducerFenced("Fenced out")` 再关人——排队者在这场夺位里跟现任一样出局。等待资格在强夺位面前不保底，这是 `WaitForExclusive` 排队者必须在应用层考虑的最坏情况：排队不等于锁定，只是没人插队时的先来后到。

**误解八：以为非持久 topic 没有 ledger 就没有 epoch 这回事。** 实际非持久 topic 在 `AbstractTopic` 层有完整的同一套字段与协商逻辑，只是 `incrementTopicEpoch`、`setTopicEpoch` 的实现改成同步内存版、不落任何属性。broker 重启后 epoch 清零，但非持久 topic 的数据本来也不留，fence 语义在单次进程生命周期内依然完整成立。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `pulsar-broker/.../service/ServerCnx.java` | `buildProducerAndAddTopic` | 本页起点：复查主 future、建排队 future、构造 `Producer`、挂成功与排队两个回调 |
| `pulsar-broker/.../service/ServerCnx.java` | `sendProducerErrorResponse` | 失败回包：翻错误码并回 `CommandError`，防重靠 `completeExceptionally` 返回值 |
| `pulsar-broker/.../service/ServerCnx.java` | `redirectOrFailMigratedProducerInQueue` | 迁移出口：有目标且 topic 该迁移才引导，否则退回普通失败 |
| `pulsar-broker/.../service/AbstractTopic.java` | `addProducer` | 三段式：归属复查 → epoch 协商 → 入表，第三段失败触发占位回滚 |
| `pulsar-broker/.../service/AbstractTopic.java` | `incrementTopicEpochIfNeeded` | 写锁内按四种访问模式分叉，决定放行、fence、清场还是排队 |
| `pulsar-broker/.../service/AbstractTopic.java` | `handleTopicEpochForExclusiveProducer` | 大小比较判 fence、占位先行、二选一递增或重写、落盘失败释放占位 |
| `pulsar-broker/.../service/AbstractTopic.java` | `promoteNextWaitingProducerIfIdle` | 接棒：三重前置全过才提升下一个等待者并完成其挂起 future |
| `pulsar-broker/.../service/AbstractTopic.java` | `internalAddProducer` | 第二道闸（占位是我）加主题表入表，失败由上层回滚占位 |
| `pulsar-broker/.../service/persistent/PersistentTopic.java` | `addProducer` | 持久 topic 在 super 成功后记去重状态，epoch 原样透传 |
| `pulsar-broker/.../service/persistent/PersistentTopic.java` | `incrementTopicEpoch` | 现值加一（空从 0 起）后转落盘 |
| `pulsar-broker/.../service/persistent/PersistentTopic.java` | `setTopicEpoch` | `asyncSetProperty` 写 `pulsar.topic.epoch` 属性，回调决定 future 成败 |
| `pulsar-broker/.../service/persistent/PersistentTopic.java` | `TOPIC_EPOCH_PROPERTY_NAME` | 属性名常量，构造时反向读回 topicEpoch 字段 |
| `pulsar-broker/.../service/Producer.java` | `Producer` | 构造收下访问模式与回带 epoch、只做纯数据整理 |
| `pulsar-broker/.../service/Producer.java` | `getTopicEpoch` | 协商时读取客户端代号做大小比较 |
| `pulsar-broker/.../service/Producer.java` | `getAccessMode` | 四路分叉与第二道闸的判定输入 |
| `pulsar-broker/.../service/Producer.java` | `closeNow` | 清场关人与失败收尾时把半成品从主题表摘除 |
| `pulsar-broker/.../service/PulsarCommandSenderImpl.java` | `sendProducerSuccessResponse` | 六参数重载发就绪真假两态的成功响应 |
| `pulsar-common/.../proto/PulsarApi.proto` | `ProducerAccessMode` | 四种访问模式枚举及各自语义注释 |
| `pulsar-common/.../proto/PulsarApi.proto` | `CommandProducer` | 请求字段 10、11 的定义与 epoch 语义 |
| `pulsar-common/.../proto/PulsarApi.proto` | `CommandProducerSuccess` | 响应字段 5、6 的填写条件与就绪语义 |

## 参考

- [Apache Pulsar 官方仓库](https://github.com/apache/pulsar)：本文全部符号的出处，`ServerCnx.buildProducerAndAddTopic` 与 `AbstractTopic.incrementTopicEpochIfNeeded` 覆盖整条协商链。
- [Pulsar 多主题与生产者概念](https://pulsar.apache.org/docs/concepts-messaging/#producers)：客户端侧 `accessMode` 与重连语义，与本文的服务端视角互为补充。
- [Pulsar 架构总览](https://pulsar.apache.org/docs/concepts-architecture-overview/)：broker 与 BookKeeper 的分层，解释了为什么 epoch 要落在 ledger 属性里而不是 broker 内存中随重启蒸发。
- [Pulsar 事务文档](https://developer.yahoo.com/pulsar/docs/concepts-transactions)：事务与独占 producer 的关系背景，`txn_enabled` 在本页只是透传字段。

## 与主核 / AI 的关系

主核里没有「topic 代际号」这个概念，会话续接靠的是会话标识加连接状态。但对照这一页，有四条可迁移的工程判断：

1. **版本号要长在权威方身上，请求方只带回上次的副本对账。** 服务端账本（topic 字段加 ledger 属性）是唯一的事实来源，客户端字段只是缓存。凡是「我上次是第几号、我现在过没过期」的问题，都不该靠请求方自证。
2. **先占位、后落盘不是错序，是临界区原子的必然。** 占位是内存里的同步决定，落盘是慢速的持久化；先落盘再占位会留一个双双获胜的空窗。占位失败的回滚条件要写得足够窄——只清「还指向我」的那一份，避免误清接替者的占位。
3. **「还没轮到」是一个必须能表达的中间态，不能压扁成失败或假装成功。** 用独立的信号 future 加一次提前回包把中间态显式化，等待方可解除超时却不误写。凡是存在排队、预热、预加载的系统，这条双通道都值得先想到。
4. **错误码的区分就是重试策略的区分。** busy 与 fenced 回给客户端之后走的是完全不同的命运线（退避 vs 自杀重建），服务端选错一个码，客户端就会做出恰好相反的动作。设计码表时先问「收到的人接下来该干什么」，再起名字。
