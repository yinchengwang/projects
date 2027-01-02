---
project: redis
feature: pubsub
page_type: feature
schema_version: 2
refs:
  - path: src/pubsub.c
    symbols: [pubsubPublishMessage]
---

# 发布订阅通道

<figure class="wiki-viz" data-viz="redis-j02-pubsub" data-kind="flow-chart" data-title="# 发布订阅通道"></figure>

## 一句话职责

`pubsubPublishMessage` 是发布侧的唯一入口：它先按 `sharded` 参数在 `pubSubType` 与 `pubSubShardType` 两个类型描述符之间二选一，再在服务端保存的「名字 → 订阅者集合」反向索引里定位目标集合，把消息逐条写进每个订阅者的回复缓冲，返回本次在本节点真正写出消息的接收者数量。通道与订阅关系本身的增删由同文件的 `pubsubSubscribeChannel` / `pubsubUnsubscribeChannel` / `pubsubSubscribePattern` / `pubsubUnsubscribePattern` 负责，`pubsubPublishMessage` 只读这些索引，不改任何订阅状态。

## 先讲个场景

两个客户端订阅同一个频道：A 发 `SUBSCRIBE news`，`subscribeCommand` 循环对每个参数调 `pubsubSubscribeChannel(c, argv[j], pubSubType)`：先在 A 的 `c->pubsub_channels` 里 `dictAddRaw` 占位（返回非 NULL 说明是新订阅，`retval = 1`）；再在 `server.pubsub_channels` 里找 `news`，没有人订阅过就 `dictCreate(&clientDictType)` 建一个订阅者集合、`incrRefCount(channel)` 并把频道对象记进表；然后 `dictAdd(clients, A, NULL)` 把 A 塞进集合，把 A 自己那张表里条目的键换成服务端的规范对象、值写成 `NULL`（表示「归当前用户所有」）；最后 `addReplyPubsubSubscribed(A, channel, type)` 回一个 3 元素数组 `["subscribe", "news", 1]`。`markClientAsPubSub(A)` 给 A 打上 `CLIENT_PUBSUB` 并让 `server.pubsub_clients` 加一。B 随后订阅同一个名字：客户端表里没有就新建条目，服务端表里 `news` 已经有了，于是复用那个订阅者集合（`existing` 非 NULL），把 B 加进去；B 收到的确认帧里计数是 1（B 自己这一条）。

这时 C 发 `PUBLISH news "hello"`。`publishCommand` 调 `pubsubPublishMessageAndPropagateToCluster`：非集群时 `pubsubPublishMessage(channel, message, 0)` 选 `pubSubType`，进 `pubsubPublishMessageInternal`——`kvstoreDictFind(server.pubsub_channels, 0, news)` 命中，遍历集合里的 A 与 B，各调一次 `addReplyPubsubMessage(c, channel, message, shared.messagebulk)`（置 `CLIENT_PUSHING`、按协议版本写数组头、写类型词、频道名、消息体），`receivers++`；随后若有模式表，逐个模式 `stringmatchlen` 匹配，命中又给订阅者发 `pmessage` 帧。返回的 `receivers` 是「本节点发出的帧数」，由 `publishCommand` 作为整数回复给 C。如果此刻还有一个客户端 M 订阅了 `new*` 这个模式，那么 `PUBLISH news` 会给 M 发一条 `pmessage`，而 A、B 只收到 `message`。

## 数据结构长什么样

### 服务端的三张表

`server.pubsub_channels` 是 `kvstore`（`initServer` 以 `slot_count_bits = 0` 创建，所以只有一个 dict）：键是频道名对象，值是订阅者集合 `dict`（`clientDictType`，`no_value = 1`，元素是 `client*`）。`server.pubsubshard_channels` 也是 kvstore，但集群模式下 `slot_count_bits` 取 `CLUSTER_SLOT_MASK_BITS`（14，即 16384 个桶），并带 `KVSTORE_FREE_EMPTY_DICTS`；非集群模式下该值为 0 退化成单个 dict。`server.pubsub_patterns` 是普通 `dict`，键是模式对象，值是同型的订阅者 dict。频道名对象采用「服务端规范对象」：某个名字第一次出现时由 `incrRefCount` 保住，之后所有订阅者在自己表里的键都换成这个对象，发布时用同一哈希值查得到；`server.stat_clients_watch_pubsub_shared_overcount` 记录共享对象的重复计数。

### 客户端的三张表：值不是计数而是归属标记

`c->pubsub_channels`、`c->pubsub_patterns`、`c->pubsubshard_channels` 三张 dict 的**值不是计数**，而是 ACL 归属：`NULL` 表示「归当前 `c->user` 所有」，非 `NULL` 的 `user*` 表示身份切换时冻结下来的归属快照（`pubsubStampCurrentUser` 在 `auth_changed` 时把仍是 `NULL` 的条目写成当前用户；`c->user` 为空则写哨兵 `pubsubNoAuthUser`，因为 `NULL` 另有「当前用户」的语义）。`CLIENT_PUBSUB_REAUTHED`（`1ULL<<55`）标记这个客户端经历过身份切换。订阅计数有三套口径：`clientSubscriptionsCount` = 全局频道 + 模式；`clientShardSubscriptionsCount` = 分片频道；`clientTotalPubSubSubscriptionCount` = 两者相加，用于判断是否还处于订阅态。

### `pubsubtype`：两个实例，一套函数表

`src/pubsub.c` 顶部定义 `pubsubtype`：`shard`、`clientPubSubChannels`、`subscriptionCount`、`serverPubSubChannels`、`subscribeMsg`、`unsubscribeMsg`、`messageBulk`。`pubSubType` 与 `pubSubShardType` 分别指向全局与分片的表、计数与三个共享类型词对象（`subscribebulk`/`unsubscribebulk`/`messagebulk` 对 `ssubscribebulk`/`sunsubscribebulk`/`smessagebulk`）。客户端上另有 `CLIENT_PUBSUB`（在订阅态）、`CLIENT_PUSHING`（正在写推送帧）与 `pubsub_names_mem`（名字对象占用的内存，计入客户端内存统计）。
### `pubsubtype` 用一张函数表抹平两种频道

`src/pubsub.c` 顶部定义的结构体 `pubsubtype` 有七个字段：`shard`（0 或 1）、`clientPubSubChannels(client*)`（返回该客户端的那张表）、`subscriptionCount(client*)`（回复帧里第三个数字的口径）、`serverPubSubChannels`（指向服务端哪张 kvstore）、`subscribeMsg`、`unsubscribeMsg`、`messageBulk`（三个共享类型词对象）。文件里有两个静态实例：`pubSubType`（`shard = 0`，客户端表 `getClientPubSubChannels`，计数 `clientSubscriptionsCount`，服务端表 `server.pubsub_channels`，类型词 `shared.subscribebulk` / `shared.unsubscribebulk` / `shared.messagebulk`）与 `pubSubShardType`（`shard = 1`，客户端表 `getClientPubSubShardChannels`，计数 `clientShardSubscriptionsCount`，服务端表 `server.pubsubshard_channels`，类型词 `shared.ssubscribebulk` / `shared.sunsubscribebulk` / `shared.smessagebulk`）。这些类型词对象在 `createSharedObjects` 里预先造好，字面量写死：`"$7\r\nmessage\r\n"`（13 字节）、`"$8\r\npmessage\r\n"`（14 字节）、`"$9\r\nsubscribe\r\n"`（15 字节）、`"$11\r\nunsubscribe\r\n"`（18 字节）、`"$10\r\nssubscribe\r\n"`（17 字节）、`"$12\r\nsunsubscribe\r\n"`（19 字节）、`"$8\r\nsmessage\r\n"`（14 字节）、`"$10\r\npsubscribe\r\n"`（17 字节）、`"$12\r\npunsubscribe\r\n"`（19 字节）。所有订阅/退订/发布函数都拿 `pubsubtype type` 作参数，按函数指针分派，于是「全局频道」与「分片频道」几乎共用一份代码。

### 名字对象的三份引用与内存记账

同一条订阅会在两处存下频道名对象：客户端表的键与服务端表里那个订阅者集合的键。第一次订阅时调用方传进来的 `channel` 被 `incrRefCount` 留住，成为「规范对象」；之后所有订阅同一名字的客户端，在自己表里的键都被 `dictSetKey` 换成这个规范对象（注释说 `defrag` 依赖服务端 kvstore 与每个订阅者共享同一个 robj，见 `defragPubsubScanCallback`）。因此一个名字被 N 个客户端订阅时，其字符串对象只存一份。对应的内存记账有两处：客户端级的 `c->pubsub_names_mem`（该客户端订阅的名字对象内存之和，随订阅加、退订减），以及全局的 `server.stat_clients_watch_pubsub_shared_overcount`（共享对象被重复计入的估计值）。这套「共享 + 记账」是 `INFO clients` 的 `total_watched_keys` 一类指标与客户端内存统计的来源。

## 机制是什么

Pub/Sub 与键空间完全无关：频道名不进 `server.db[].keys`，发布不受 `SELECT` 的库号影响，也没有持久化。它在 `server` 里维护三套并行的反向索引：

- `server.pubsub_channels`：全局频道表，类型是 `kvstore`，由 `initServer` 以 `slot_count_bits = 0` 创建，因此只有一个 dict。源码注释写明它特意选 `kvstore` 而不是 `dict`，只是为了与 `server.pubsubshard_channels` 同型、让 `pubsubtype.serverPubSubChannels` 能用统一签名。
- `server.pubsubshard_channels`：分片频道表，同样由 `initServer` 创建，但 `slot_count_bits` 在集群模式下取 `CLUSTER_SLOT_MASK_BITS`（`src/cluster.h` 定义为 14，即 16384 个桶），并额外带 `KVSTORE_FREE_EMPTY_DICTS`；非集群模式下该值为 0，退化成单 dict。
- `server.pubsub_patterns`：模式表，是普通 `dict`，按 `objToDictDictType` 建，不做槽分桶。

三张表的 value 都是「订阅者集合」：前两张的值是 `dictCreate(&clientDictType)` 造出的、以 `client*` 为键的 dict（`clientDictType` 带 `no_value = 1`，只存键不存值），模式表的值同型。客户端一侧对称地持有三张表 `c->pubsub_channels` / `c->pubsub_patterns` / `c->pubsubshard_channels`，它们的 value 不是计数而是 **ACL 归属标记**：`NULL` 表示「归当前 `c->user` 所有」，非 `NULL` 的 `user*` 表示身份切换时冻结下来的归属快照。

订阅计数的口径在源码里是分开的两套：

- `clientSubscriptionsCount` = `dictSize(c->pubsub_channels) + dictSize(c->pubsub_patterns)`，全局频道与模式相加，被 `pubSubType.subscriptionCount` 使用。
- `clientShardSubscriptionsCount` = `dictSize(c->pubsubshard_channels)`，只算分片频道，被 `pubSubShardType.subscriptionCount` 使用。
- `clientTotalPubSubSubscriptionCount` = 前两者相加，用于判断「客户端是否还处于订阅态」。

因此 `subscribe` 回复里第三个元素的数字，在全局订阅下是「频道 + 模式」总数，在分片订阅下**只算分片频道**；而「能否退出订阅态」始终按三者之和判断。

投递语义是 at-most-once：发布路径只把消息写进接收方的回复缓冲，不落任何持久队列，写失败的订阅者拿不回这条消息。需要至少一次语义的调用方要改用 Stream（`f07` / `f08`）。

从发布者的角度看，这个机制就是「一次名字查表加一次遍历回复缓冲」：`PUBLISH` 按频道名在 `server.pubsub_channels` 里找到订阅者集合，逐个 `addReplyPubsubMessage`；全局类型还会遍历 `server.pubsub_patterns` 做 `stringmatchlen` 模式匹配。订阅者越多、模式越多，单次发布的成本就越高，而这份成本在发布命令的同步执行里付掉，不排队、不延迟、不重试。分片频道（`SSUBSCRIBE`/`SPUBLISH`）走另一张按槽分桶的表，并且**不做模式匹配**——`pubsubPublishMessageInternal` 在分片分支直接返回。

## 怎么实现的

### 一、`pubsubtype`：把「全局」与「分片」压成一套代码

`src/pubsub.c` 顶部定义的 `pubsubtype` 结构把两类通道的差异收进一张函数表，字段为 `shard`、`clientPubSubChannels`、`subscriptionCount`、`serverPubSubChannels`、`subscribeMsg`、`unsubscribeMsg`、`messageBulk`。两个实例在文件里是静态全局的：

- `pubSubType`：`shard = 0`，客户端表取 `getClientPubSubChannels`，计数取 `clientSubscriptionsCount`，服务端表指向 `server.pubsub_channels`，回复类型词取 `shared.subscribebulk` / `shared.unsubscribebulk` / `shared.messagebulk`。
- `pubSubShardType`：`shard = 1`，客户端表取 `getClientPubSubShardChannels`，计数取 `clientShardSubscriptionsCount`，服务端表指向 `server.pubsubshard_channels`，回复类型词取 `shared.ssubscribebulk` / `shared.sunsubscribebulk` / `shared.smessagebulk`。

这些类型词不是每次现拼字符串，而是 `createSharedObjects` 里预先造好的共享对象，字面量直接写在源码里：`"$7\r\nmessage\r\n"`（13 字节）、`"$8\r\npmessage\r\n"`（14 字节）、`"$9\r\nsubscribe\r\n"`（15 字节）、`"$11\r\nunsubscribe\r\n"`（18 字节）、`"$10\r\nssubscribe\r\n"`（17 字节）、`"$12\r\nsunsubscribe\r\n"`（19 字节）、`"$8\r\nsmessage\r\n"`（14 字节）、`"$10\r\npsubscribe\r\n"`（17 字节）、`"$12\r\npunsubscribe\r\n"`（19 字节）。长度都按源码给出的常量计数。

### 二、订阅：先建客户端索引，再挂到服务端索引

`pubsubSubscribeChannel` 的顺序是固定的：

1. `dictAddRaw(type.clientPubSubChannels(c), channel, NULL)` 先在客户端表里占位。返回非 `NULL` 才说明是**新订阅**（`retval = 1`），否则只是重复订阅。
2. 新订阅时，若 `server.cluster_enabled && type.shard` 为真，用 `getKeySlot(channel->ptr)` 取槽号，否则 `slot` 保持 0。
3. `kvstoreDictAddRaw(*type.serverPubSubChannels, slot, channel, &existing)`。`existing` 非 `NULL` 说明该通道已有人订阅，于是复用已有值：`clients = dictGetVal(existing)`，并把 `channel` 换成 `dictGetKey(existing)` 这个**服务端规范对象**，同时给 `server.stat_clients_watch_pubsub_shared_overcount` 加上该名字的对象内存。没有 `existing` 时新建 `clientDictType` 的 dict 并 `incrRefCount(channel)`。
4. `dictAdd(clients, c, NULL)` 把订阅者塞进集合，随后把客户端条目的键改成规范对象、值显式写成 `NULL`（源码注释强调 `dictAddRaw` 不会初始化 value，必须显式写 `NULL` 来表达「归当前用户所有」），再 `incrRefCount(channel)` 并累加 `c->pubsub_names_mem`。
5. 无论新旧订阅，末尾都调用 `addReplyPubsubSubscribed` 回复一次。

`pubsubSubscribePattern` 走另一套路径：先 `dictFind(server.pubsub_patterns, pattern)` 找已存在的模式并改用其规范键，再 `dictAdd(c->pubsub_patterns, pattern, NULL)`；新订阅时才把该模式登记进服务端表。`subscribeCommand` / `psubscribeCommand` / `ssubscribeCommand` 在循环外各自调 `markClientAsPubSub`，后者以 `CLIENT_PUBSUB` 标志为准做幂等，并维护 `server.pubsub_clients` 计数。

### 三、发布：`pubsubPublishMessage` 的两段式投递

`pubsubPublishMessage(channel, message, sharded)` 只有一行实质逻辑：按 `sharded` 选类型后转调 `pubsubPublishMessageInternal`。后者是真正的投递循环：

1. 若 `server.cluster_enabled && type.shard`，用 `keyHashSlot(channel->ptr, sdslen(channel->ptr))` 算槽，否则 `slot = 0`。
2. `kvstoreDictFind(*type.serverPubSubChannels, slot, channel)` 直接按名字索引到订阅者集合，命中才遍历。这与 `PUBSUB NUMSUB` 走的 `kvstoreDictFetchValue` 是同一张表、同一段键。
3. 对集合里每个 `client*`：先 `addReplyPubsubMessage(c, channel, message, *type.messageBulk)`，再在 `clusterSlotStatsEnabled(CLUSTER_SLOT_STATS_NET)` 为真时调 `clusterSlotStatsAddNetworkBytesOutForShardedPubSubInternalPropagation(c, slot)`，最后 `updateClientMemUsageAndBucket(c)` 刷新该客户端的内存分桶，`receivers++`。
4. 若 `type.shard` 为真，**到此直接返回**——源码注释写明「Shard pubsub ignores patterns」，分片频道永远不匹配模式。
5. 全局类型才继续第二段：先 `getDecodedObject(channel)` 拿到可安全读取的字符串对象，遍历 `server.pubsub_patterns` 全部模式，用 `stringmatchlen(pattern, sdslen(pattern), channel, sdslen(channel), 0)` 判断是否命中（大小写敏感，`nocase = 0`），命中的模式再遍历其订阅者，逐个 `addReplyPubsubPatMessage(c, pattern, channel, message)` 并同样刷新内存分桶。遍历结束后 `decrRefCount` 解码对象。

同一客户端可被投递多次：既订阅了频道又订阅了匹配该频道的模式时，会分别收到一条 `message` 和一条 `pmessage`。

### 四、回复帧：为什么要在 pubsub 里改写 `CLIENT_PUSHING`

`addReplyPubsubMessage` 先备份 `c->flags`，置上 `CLIENT_PUSHING`（`src/server.h` 定义为 `1ULL<<46`），然后按协议版本分叉：`c->resp == 2` 时用共享头 `shared.mbulkhdr[3]` 写出 `*3` 数组头，否则用 `addReplyPushLen(c, 3)`；之后依次追加类型词、频道名、消息体。收尾时只在「进来时本来没有该标志」的前提下清除它，避免把外层已置位的状态清掉。

这个标志有两处实际作用：`_prepareClientToWrite` 里 `CLIENT_REPLY_OFF|CLIENT_REPLY_SKIP` 的静默逻辑遇到 `CLIENT_PUSHING` 会放行，保证客户端关掉回复后仍能收到推送；`_addReplySegmentsToBufferOrList` 里当推送目标是 `server.current_client` 且当前不是 SUBSCRIBE 家族命令时，把字节挂到 `server.pending_push_messages` 而不是 `c->reply`，等命令回复写完再由 `afterCommandEx` 通过 `listJoin(c->reply, server.pending_push_messages)` 追加，避免 MULTI/EXEC 里推送插到回复中间。判断「是不是 SUBSCRIBE 家族」用的是 `cmdHasPushAsReply`，它认的函数正是 `subscribeCommand` / `unsubscribeCommand` / `psubscribeCommand` / `punsubscribeCommand` / `ssubscribeCommand` / `sunsubscribeCommand`。

`addReplyPubsubPatMessage` 同构，只是数组头变成 `mbulkhdr[4]` / `addReplyPushLen(c, 4)`，元素为 `shared.pmessagebulk`、模式、频道、消息体。`addReplyPubsubSubscribed` / `addReplyPubsubUnsubscribed` 都是 3 元素：类型词、频道名、当前订阅计数；频道为空时（`addReplyPubsubUnsubscribed` 收到 `NULL`）用 `addReplyNull` 占位。`addReplyPubsubPatSubscribed` / `addReplyPubsubPatUnsubscribed` 固定用 `clientSubscriptionsCount` 做计数。

### 五、命令层与错误分支

- `subscribeCommand`：先判断 `(c->flags & CLIENT_DENY_BLOCKING) && !(c->flags & CLIENT_MULTI)`，命中就 `addReplyError` 报 `"SUBSCRIBE isn't allowed for a DENY BLOCKING client"` 并返回。源码注释说明 MULTI 例外是为向后兼容。`psubscribeCommand` 逻辑相同，只换错误词。`ssubscribeCommand` 则是**只判 `CLIENT_DENY_BLOCKING`，没有 MULTI 例外**。
- `unsubscribeCommand`：`c->argc == 1` 走 `pubsubUnsubscribeAllChannels(c, 1)`，否则逐个 `pubsubUnsubscribeChannel(c, c->argv[j], 1, pubSubType)`；结束时若 `clientTotalPubSubSubscriptionCount(c) == 0` 就 `unmarkClientAsPubSub`。`punsubscribeCommand` / `sunsubscribeCommand` 同构，分片版走 `pubSubShardType`。
- 批量退订的空回复：`pubsubUnsubscribeAllChannelsInternal` 与 `pubsubUnsubscribeAllPatterns` 在 `notify` 为真但一个都没退掉时，仍会调 `addReplyPubsubUnsubscribed(c, NULL, type)` / `addReplyPubsubPatUnsubscribed(c, NULL)` 回一条计数为 0 的通知。
- `processCommand` 的限制：RESP2 且带 `CLIENT_PUBSUB` 时，只放行 `pingCommand`、六个 SUBSCRIBE 家族命令、`quitCommand`、`resetCommand`，其余走 `rejectCommandFormat` 报 `"Can't execute '%s': only (P|S)SUBSCRIBE / (P|S)UNSUBSCRIBE / PING / QUIT / RESET are allowed in this context"`。RESP3 不受限。`pingCommand` 也据此分叉：订阅态 RESP2 下回 `mbulkhdr[2]` 包的 `pong` 而不是 `+PONG`。
- `publishCommand`：`server.sentinel_mode` 为真时**不投递**，直接交给 `sentinelPublishCommand`，后者只接受 `SENTINEL_HELLO_CHANNEL`（`src/sentinel.c` 定义为 `"__sentinel__:hello"`）频道，否则报错 `"Only HELLO messages are accepted by Sentinel instances."`。正常路径调 `pubsubPublishMessageAndPropagateToCluster(c->argv[1], c->argv[2], 0)`，非集群时再 `forceCommandPropagation(c, PROPAGATE_REPL)`——`PUBLISH` 的命令表带 `MAY_REPLICATE` 而**不**带 `WRITE`，`forceCommandPropagation` 开头的 `serverAssert` 正是靠这两者之一放行。`spublishCommand` 同构，`sharded` 传 1。
- `pubsubCommand` 的子命令：`CHANNELS` / `SHARDCHANNELS` 走 `channelList`（遍历 `kvstoreNumDicts` 个桶，用 `stringmatchlen` 过滤后写 deferred 长度）；`NUMSUB` 固定查 `server.pubsub_channels` 的 0 号 dict（该表只有一个 dict）；`SHARDNUMSUB` 用 `calculateKeySlot` 算槽；`NUMPAT` 直接回 `dictSize(server.pubsub_patterns)`；都不匹配则 `addReplySubcommandSyntaxError`。

### 六、退订、清理与槽迁移

- `pubsubUnsubscribeChannel` 用 `dictUnlink` 摘掉客户端条目后才 `dictFreeUnlinkedEntry`，并从服务端集合 `dictDelete(clients, c)`；集合空了就 `kvstoreDictDelete` 整个通道，源码注释的意图是避免空通道长期累积。`notify` 为 0 时不回包（客户端正在被释放）。这里算槽特意**不用 `getKeySlot`**，而用 `keyHashSlot`，注释写明退订的触发者可以是另一个客户端，`getKeySlot` 会返回那个客户端缓存的槽号。
- `pubsubShardUnsubscribeAllChannelsInSlot` 是分片频道唯一的整槽清理入口，真实调用方是 `src/cluster.c` 的 `removeChannelsInSlot`（它先按 `countChannelsInSlot` 判空直接返回）。`removeChannelsInSlot` 的调用方有两处：`clusterNotifyTopologyChanged`（槽不再归本分片时逐槽调用）与 `src/cluster_legacy.c` 的 `removeAllNotOwnedShardChannelSubscriptions`（后者遍历 `CLUSTER_SLOTS` 逐槽比对 `server.cluster->slots[j] != currmaster`，实际调用点是 `clusterSetMaster`）。
- `src/networking.c` 的 `clearClientPubSubState` 是客户端侧的统一清理：仅当 `CLIENT_PUBSUB` 置位时才依次调 `pubsubUnsubscribeAllChannels(c, 0)`、`pubsubUnsubscribeShardAllChannels(c, 0)`、`pubsubUnsubscribeAllPatterns(c, 0)`、`updateClientWatchPubsubMemoryUsage(c)`、`unmarkClientAsPubSub(c)`（`notify = 0`，不推送）。它的调用方是 `clearClientConnectionState`（`RESET`）、`deauthenticateAndCloseClient`（ACL 杀客户端）和 `freeClient`。
- ACL 归属快照：`clientSetUser` 在 `auth_changed` 为真时调 `pubsubStampCurrentUser`，把仍是 `NULL` 的订阅条目写成当前用户（`c->user` 为空则写哨兵 `pubsubNoAuthUser`）并置 `CLIENT_PUBSUB_REAUTHED`（`1ULL<<55`）；无用户场景靠这个哨兵避免写 `NULL`（`NULL` 有「当前用户」的语义）。`ACLFreeUserAndKillClients` 用 `pubsubClientHasStampedOwner` 找到持有该用户快照的客户端并 `deauthenticateAndCloseClient`；`ACLShouldKillPubsubClient` 用 `pubsubDictHasDeniedSubForOwner` 判定；`ACLLoadFromFile` 用 `pubsubACLLoadReconcileClient` 做「先只读校验、后改写键」两阶段，被杀客户端不会留下半改状态。

## 一次操作里数据怎么变

### 一次 `SUBSCRIBE`：两边各添了一条

客户端 A 发 `SUBSCRIBE news`。`subscribeCommand` 先检查 `(c->flags & CLIENT_DENY_BLOCKING) && !(c->flags & CLIENT_MULTI)`——A 是普通客户端，放行；循环对每个参数调 `pubsubSubscribeChannel(A, "news", pubSubType)`。在 `A->pubsub_channels` 里 `dictAddRaw` 占位成功（之前没订阅过），`retval = 1`；`server.pubsub_channels` 里 `kvstoreDictAddRaw(..., &existing)` 返回的 `existing` 为 NULL，于是新建 `clients = dictCreate(&clientDictType)`，把 `clients` 设为该键的值、给 `channel` 加一次引用；`dictAdd(clients, A, NULL)` 把 A 放进集合；`dictSetKey(A->pubsub_channels, client_de, channel)` 换成服务端规范对象、`dictSetVal(..., NULL)` 表示归属当前用户；再加一次引用、`A->pubsub_names_mem += getStringObjectMemory(channel)`。最后回确认帧 `["subscribe","news",1]`。`markClientAsPubSub(A)` 打 `CLIENT_PUBSUB` 并让 `server.pubsub_clients++`。之后 A 再发一次 `SUBSCRIBE news`：`dictAddRaw` 返回 NULL，`retval = 0`，什么也不改，只再回一条确认（计数仍是 1）。如果 A 已订阅两个频道加一个模式，这一帧里第三项数字是 3。

### 一次 `UNSUBSCRIBE`：摘掉客户端、必要时删频道

A 发 `UNSUBSCRIBE news`：`pubsubUnsubscribeChannel` 先把参数对象 `incrRefCount`（注释说它可能正是指向哈希表里同一个对象，要先保护），`dictUnlink(A->pubsub_channels, news)` 摘下条目并 `dictFreeUnlinkedEntry`，`A->pubsub_names_mem -= ` 该名字的内存；然后按 `keyHashSlot` 算槽（注释说明退订可能由**另一个**客户端触发，不能用 `getKeySlot` 这个按当前客户端缓存的槽号），`kvstoreDictFind` 找到订阅者集合，`dictDelete(clients, A)`；集合空了就 `kvstoreDictDelete` 把整个频道从服务端表里删掉——注释写明了理由：否则可以靠 `PUBSUB` 造出几百万个空频道。有 `notify` 时回 `["unsubscribe","news",剩余计数]`，最后 `decrRefCount(channel)`。退订到 `clientTotalPubSubSubscriptionCount == 0` 时 `unmarkClientAsPubSub` 清掉 `CLIENT_PUBSUB`。
### 一次模式订阅：`PSUBSCRIBE` 与一次带模式的发布

`PSUBSCRIBE news*`（`psubscribeCommand`）走的是另一条路径 `pubsubSubscribePattern(c, "news*")`：先 `dictFind(server.pubsub_patterns, pattern)` 看这个模式是否已有人订阅，有就用它的规范键，没有才在客户端表 `c->pubsub_patterns` 里 `dictAdd(..., NULL)` 并在服务端表里新建条目；确认帧是 `["psubscribe", "news*", 计数]`，计数口径同样是 `clientSubscriptionsCount`（频道 + 模式），所以只订阅模式时这个数字就是模式数。此时对 `news` 的发布，`pubsubPublishMessageInternal` 先走频道集合（没有订阅 `news` 的客户端就跳过），再做模式遍历：`getDecodedObject(channel)` 拿到可安全读取的字符串对象，`dictInitIterator(server.pubsub_patterns)` 逐个取模式，`stringmatchlen(pattern->ptr, sdslen(pattern->ptr), channel->ptr, sdslen(channel->ptr), 0)` 返回 1 就遍历该模式的订阅者逐个 `addReplyPubsubPatMessage(c, pattern, channel, message)`（4 元素 `pmessage` 帧，含匹配的模式名），`updateClientMemUsageAndBucket(c)` 并 `receivers++`；最后 `decrRefCount` 解码对象。模式匹配大小写敏感（末参 0）。注意 `receivers` 把 `message` 与 `pmessage` 帧都算进去，所以同一个客户端如果既订阅 `news` 又订阅 `news*`，一次发布会计 2 个接收者、它自己会收到两帧。

## 边界与常见误解

1. **「PUBLISH 返回的是收到消息的客户端数」——是本节点发出的帧数。** `pubsubPublishMessageInternal` 的 `receivers` 在每写一帧时自增：一个客户端若同时订阅了频道与匹配的模式，会收两帧（`message` 与 `pmessage`）、计两次。集群模式下 `PUBLISH` 还会 `clusterPropagatePublish` 扩散，但返回值仍是本节点这一份。
2. **「分片频道也能被模式订阅命中」——不能。** `pubsubPublishMessageInternal` 在 `type.shard` 分支直接 `return receivers`，注释写明「Shard pubsub ignores patterns」。
3. **「订阅数就是 subscribe 回复里那个数」——有三种口径。** `clientSubscriptionsCount`（频道 + 模式）、`clientShardSubscriptionsCount`（只分片）、`clientTotalPubSubSubscriptionCount`（两者之和）；全局回复用第一种，分片回复用第二种，判断能否退出订阅态用第三种。
4. **「频道表就是 dict」——全局表是只有一个 dict 的 `kvstore`。** 注释说这样选只是为了与分片表同型、让 `pubsubtype` 用统一签名。
5. **「没人订阅的频道名会一直留在表里」——不会。** 最后一个订阅者退订时整个频道条目被 `kvstoreDictDelete` 删掉，所以 `PUBSUB CHANNELS` 看不到历史名字。
6. **「模式订阅是逐个消息实时建的」——不是。** 每次发布都要遍历 `server.pubsub_patterns` 的全部模式做 `stringmatchlen`（大小写敏感）；模式数以千计时这是发布路径上的线性成本。
7. **「推送帧和普通回复一样受 CLIENT REPLY OFF 影响」——不受。** `addReplyPubsubMessage` 置 `CLIENT_PUSHING`，而 `_prepareClientToWrite` 的静默逻辑遇到 `CLIENT_PUSHING` 会放行。
8. **「MULTI 里的 SUBSCRIBE 返回错误」——不返回。** `subscribeCommand`/`psubscribeCommand` 只在 `(CLIENT_DENY_BLOCKING && !CLIENT_MULTI)` 时报错，MULTI 内的例外是向后兼容；但 `ssubscribeCommand` 只判 `CLIENT_DENY_BLOCKING`，没有这个例外。
9. **「RESP2 下订阅态还能跑任意命令」——不能。** RESP2 且带 `CLIENT_PUBSUB` 时 `processCommand` 只放行 `PING`、六个 SUBSCRIBE 家族命令、`QUIT`、`RESET`，其余报 `Can't execute '%s': only (P|S)SUBSCRIBE / (P|S)UNSUBSCRIBE / PING / QUIT / RESET are allowed in this context`；RESP3 不受这条限制。`PING` 在这个状态下回 2 元素的 `pong` 推送。
10. **「Sentinel 模式下 PUBLISH 照常投递」——不投递。** `publishCommand` 见 `server.sentinel_mode` 就转 `sentinelPublishCommand`，只接受 `__sentinel__:hello` 频道，否则报 `Only HELLO messages are accepted by Sentinel instances.`。
11. **「订阅关系属于当前用户名下的就写 NULL」——正是如此，而且有哨兵。** 身份切换后，旧的订阅条目被冻结成 `user*` 快照；`ACLFreeUserAndKillClients` 用 `pubsubClientHasStampedOwner` 找到持有该用户快照的客户端并 `deauthenticateAndCloseClient`。无用户场景写哨兵对象 `pubsubNoAuthUser`，因为 `NULL` 另有语义。
12. **「消息至少一次送达」——at-most-once。** 只在发布时同步写进回复缓冲；订阅断开期间的消息永久丢失（与键空间通知同一语义）。
13. **「`PUBLISH` 是写命令」——命令表里它只带 `MAY_REPLICATE` 而不带 `WRITE`。** 非集群时靠 `forceCommandPropagation(c, PROPAGATE_REPL)` 进复制流（`forceCommandPropagation` 的断言正是靠 `MAY_REPLICATE` 或 `WRITE` 之一放行）。

## 关键取舍

- **源码事实：** 分片频道与模式订阅在结构上互斥——`pubsubPublishMessageInternal` 在 `type.shard` 分支直接返回，`SPUBLISH` 的消息永远不参与模式匹配。
- **源码事实：** 全局频道表故意用「只有一个 dict 的 `kvstore`」而不是 `dict`，注释写明的理由是与分片表同型、让 `pubsubtype` 用统一签名，代价是多一层 kvstore 间接。
- **源码事实：** 通道在最后一个订阅者离开时被整体删除，换来的是「空闲通道不占内存」，代价是 `PUBSUB CHANNELS` 看不到历史通道名。
- **源码事实：** 订阅计数口径分裂：全局回复用「频道 + 模式」，分片回复只算分片频道，但退出订阅态统一用三者之和。这是两套 `subscriptionCount` 函数指针带来的直接结果。
- **源码事实：** 推送帧固定改写 `CLIENT_PUSHING`，使推送绕过 `CLIENT REPLY OFF` / `SKIP`，并把与当前命令同客户端的推送推迟到 `server.pending_push_messages` 之后拼接，避免事务回复被推送打断。
- **源码事实：** 订阅态在 RESP2 下被收窄成一小组命令，RESP3 才解除限制；`PING` 在订阅态下也被改写成 2 元素推送形状。
- **架构推论：** 用「客户端表 + 服务端反向表」双写而不是单向索引，是为了让订阅与退订都是 O(1) 名字查找，而发布只需一次服务端查找；代价是两侧必须严格同步，因此代码里大量出现 `serverAssert` 与 `serverAssertWithInfo` 兜底。
- **架构推论：** 分片频道按 `keyHashSlot` 的 `crc16 & 0x3FFF` 分槽，却不参与键的读写路径，说明它复用的是「槽 → 节点」的路由语义，而不是键空间语义；这也是 `SSUBSCRIBE` 不受跨槽约束的原因。
- **架构推论：** ACL 归属用「NULL 代表当前用户、非 NULL 代表快照」而不是给每条订阅存独立用户字段，是为了让绝大多数客户端（从未在订阅中切换身份）省掉额外字段和遍历；`CLIENT_PUBSUB_REAUTHED` 就是这个优化的快速路径标记。
- **架构推论：** `PUBLISH` 不带 `WRITE` 只带 `MAY_REPLICATE`，说明在命令表语义里它不被当作写命令，但非集群模式仍需要显式 `forceCommandPropagation` 才能进复制流——即「发布要跨节点可见」这件事由集群总线或复制链各自承担，而不是靠命令表自动传播。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/pubsub.c` | `pubsubPublishMessage` | 发布入口，按 `sharded` 选类型后转调内部投递 |
| `src/pubsub.c` | `pubsubPublishMessageInternal` | 频道集合投递 + 全局类型的模式匹配投递，返回接收者数 |
| `src/pubsub.c` | `pubsubSubscribeChannel` / `pubsubUnsubscribeChannel` | 全局与分片频道通用的订阅/退订，维护两侧索引 |
| `src/pubsub.c` | `pubsubSubscribePattern` / `pubsubUnsubscribePattern` | 模式订阅/退订，只动 `server.pubsub_patterns` |
| `src/pubsub.c` | `addReplyPubsubMessage` / `addReplyPubsubPatMessage` | 写 `message` / `pmessage` 推送帧，管理 `CLIENT_PUSHING` |
| `src/pubsub.c` | `pubsubShardUnsubscribeAllChannelsInSlot` | 清空某槽全部分片频道订阅，由 `removeChannelsInSlot` 调用 |
| `src/pubsub.c` | `publishCommand` / `spublishCommand` | 命令实现，含 Sentinel 分支与集群传播 |
| `src/pubsub.c` | `pubsubCommand` | `PUBSUB` 的 `CHANNELS` / `NUMSUB` / `NUMPAT` / 分片子命令 |
| `src/pubsub.c` | `pubsubStampCurrentUser` | 身份切换前冻结订阅归属快照 |
| `src/server.c` | `initServer` | 创建三套服务端索引并定槽桶位数 |
| `src/server.c` | `processCommand` | RESP2 订阅态的命令白名单 |
| `src/networking.c` | `clearClientPubSubState` | 客户端释放/重置时的统一退订 |
| `src/cluster_legacy.c` | `clusterPropagatePublish` | 全局广播或仅本分片扩散 `PUBLISH` / `SPUBLISH` |
| `src/cluster.c` | `removeChannelsInSlot` | 槽迁移后清理分片频道订阅 |
| `src/acl.c` | `clientSetUser` | 身份切换触发订阅归属标记 |

## 与主核 / AI 的关系

对主核（`engine/db/`）而言，Pub/Sub 的价值是一条**与存储解耦的旁路广播**：订阅者收到的是「发生了什么事」，而不是「读到了什么数据」。主核若要把变更通知暴露给上层（缓存失效、索引增量刷新、流式结果分发），可以照搬这套「名字 → 订阅者集合」的反向索引，因为它完全不碰键空间，不需要事务、不需要 WAL，也不会引入额外的持久化路径。

**架构推论：** 对 AI 场景，这套设计最值得借鉴的是「推送帧不进入命令回复流」的隔离手法——`server.pending_push_messages` 保证推送永远附在命令回复之后。LLM 的流式 token 分发如果直接塞进正常响应缓冲，就会在事务或批量请求下错位；主核若要给流式结果加推送通道，这条隔离规则比反向索引本身更关键。

**架构推论：** 反向的另一面是代价：`at-most-once` 意味着主核不能拿它做可靠的变更队列。标记失效丢一条就少一次刷新，这在缓存场景可接受，在索引一致性场景不可接受——那时应改用可回放的事件日志（对应 Redis 的 Stream 而非 Pub/Sub）。

## 参考

- [Redis 文档：Pub/Sub](https://redis.io/docs/latest/develop/pubsub/) —— 频道/模式/分片三类订阅的行为口径与 at-most-once 语义。
- [Redis 文档：PUBLISH 命令](https://redis.io/docs/latest/commands/publish/) —— 返回值的含义与集群下只统计本节点的限制。
- [Redis 源码：src/pubsub.c](https://github.com/redis/redis/blob/unstable/src/pubsub.c) —— 本页所有符号与常量的真实定义位置。
- [Redis 源码：src/commands/subscribe.json](https://github.com/redis/redis/blob/unstable/src/commands/subscribe.json) —— `SUBSCRIBE` 的命令表标志与参数定义。
