---
project: kafka
feature: consumer-fetch
title: 消费者拉取与位点管理
page_type: feature
schema_version: 1
refs:
  - path: clients/src/main/java/org/apache/kafka/clients/consumer/internals/Fetcher.java
    symbols: [Fetcher, collectFetch, sendFetches]
  - path: clients/src/main/java/org/apache/kafka/clients/consumer/internals/ConsumerSubscriptionState.java
    symbols: [ConsumerSubscriptionState, subscribe, assignFromSubscribed]
---
## 一句话职责

`Fetcher` 负责「按已分配的分区向 broker 发 fetch 请求、把返回的字节解析成可迭代的记录」；`ConsumerSubscriptionState` 负责「我订阅了哪些 topic、被分配了哪些分区、每个分区的消费位点在哪」。两者不涉及组内分配决策（那是 group coordinator），也不涉及 rebalance 协议本身。

## 机制是什么

**拉取分三层：请求、缓冲、解析。** `sendFetches` 发请求、`FetchBuffer` 缓存已返回但未解析的响应、`FetchCollector.collectFetch` 按需解析。**三层的价值在于「网络往返」与「记录消费」解耦** —— 应用调 `poll()` 时可以一次解析多条已缓存的记录，不必每次等网络。

**`FetchBuffer` 是一个「按分区排队」的缓冲。** 它持有 `private CompletedFetch nextInLineFetch`（当前正在解析的那个）与一个队列（未解析的响应）。**`nextInLineFetch` 单独提出来，是因为「一条响应可能包含多条记录，要跨多次 poll 才消费完」** —— 解析到一半的批要能续上。

**`retainAll(partitions)` 处理 rebalance 后的缓冲清理。** rebalance 后可能有些分区不再属于本消费者，`clearBufferedDataForUnassignedPartitions` 调 `fetchBuffer.retainAll(new HashSet<>(assignedPartitions))` 把不属于自己的缓冲丢掉。**若不清理，会消费到不属于自己的数据** —— 这是正确性问题，不是性能优化。

**`initialize(completedFetch)` 是「解析一个响应」的入口。** 它把原始字节按协议解析成 `CompletedFetch`（含分区的完整信息），`fetchBuffer.setNextInLineFetch(...)` 存回去。**「初始化」这个命名表达的是「从字节到可迭代记录的转换」**。

**位点管理在 `ConsumerSubscriptionState`，是三个状态机。** `subscribe(Set<String> topics)` 是「订阅一组 topic」（topic 级）；`assignFromSubscribed(assignments)` 是「把订阅结果转成具体分区分配」（分区级）；`position(tp, position)` 是「记录某个分区读到哪了」（位点级）。**三级分离对应「我要什么 / 我分到什么 / 我读到哪」三个不同的问题**。

**`assignFromSubscribed` 的注释特意区分了它与另一个方法。** 原文是 `note this is different from {@link #assignFromSubscribed(Collection)}`，说明存在命名相近但语义不同的另一个方法。**这种「名字像但语义不同」的方法最容易误用**，注释在这里是必要的。

**位点的更新要经 `seekValidated` 校验。** `position(TopicPartition tp, FetchPosition position)` 内部走 `seekValidated(tp, new FetchPosition(offset))`。**校验的内容是「这个位点是否合法」（不能小于 logStartOffset、不能是负数）**，非法位点会在这一步被拦下。

**`FetchPosition` 不只是一个偏移，还带 epoch。** 这是 KIP-320 的落地 —— 位点要记「这个偏移属于哪个 leader epoch」，用于判断「follower 切换后位点是否还有效」。**只记偏移无法区分「同一个偏移在不同 epoch 下是不同数据」**。

## 怎么实现的

**拉取路径**：应用调 `poll()` → `sendFetches()` 对每个有分配分区的 broker 构造 `FetchRequest`（带各分区的位点与 `maxBytes`）→ 请求发往网络层 → 响应到达后进 `FetchBuffer` → `collectFetch()` 从缓冲取一条响应 → 若未初始化则 `initialize` → 逐条解析并把记录返回给应用 → 位点随消费推进更新。

**`sendFetches` 是「按 broker 聚合」的。** 同一个 broker 上的多个分区只在一次请求里问。**这与生产者的「按 broker 聚合批」是对称的** —— 读写两侧都在减少网络往返。

**`collectFetch` 处理「解析异常」有明确策略。** 代码注释提到 `Remove a completedFetch upon a parse with exception if (1) it contains no completedFetch` —— 意思是「解析失败且整个响应都没解析出记录时才移除它」。**若部分解析成功，保留剩余部分继续试**，避免因一条坏记录丢掉整批。

**位点的推进有两套：`position` 与 `committed`。** 前者是「本地读到哪」（每消费一条就更新，只在内存）；后者是「提交到协调者的位点」（周期性或手动提交）。**两者分离让「重复消费」成为可控行为** —— 崩溃后从未提交的位点重读，就是「至少一次」语义。

**`pausedCompletedFetches` 是「暂停分区」的处理。** `collectFetch` 里 `final Queue<CompletedFetch> pausedCompletedFetches = new ArrayDeque<>()` 收集「属于暂停分区的响应」，稍后放回。**这保证了「暂停某个分区后不会消费它的数据，但响应不会丢」**。

**`nextInLineFetch` 的续接是「跨 poll」的。** 一个 `CompletedFetch` 可能包含上千条记录，而 `poll()` 一次只返回若干；剩余部分留在 `nextInLineFetch` 里，下次 `poll` 继续。**这让「一次拉大批」与「小步消费」不矛盾** —— 网络层面拉得多提高吞吐，应用层面消费得少避免内存压力。

**位点越界会触发 reset。** 若请求的位点已被删除（小于 `logStartOffset`）或超出 LEO，broker 返回 `OFFSET_OUT_OF_RANGE`，客户端按 `auto.offset.reset` 策略重置到最早或最新。**这是「消费者跟不上日志保留」时的兜底**。

## 关键取舍

**源码事实：** 拉取分三层（`sendFetches` / `FetchBuffer` / `FetchCollector.collectFetch`）；`FetchBuffer` 有 `nextInLineFetch` 单独字段支持跨 poll 续接；`retainAll` 在 rebalance 后清理不属于自己的缓冲；`ConsumerSubscriptionState` 分三级（`subscribe` 主题级、`assignFromSubscribed` 分区级、`position` 位点级）；`position` 内部走 `seekValidated` 校验；`FetchPosition` 带 epoch（KIP-320）；`collectFetch` 只在「整个响应都没解析出记录」时才移除。

**架构推论：**

- **三层分离（请求/缓冲/解析）让网络与消费解耦。** 没有缓冲层的话，每次 `poll` 都要等一次网络往返，延迟直接叠加。**有了缓冲，网络可以在后台预取，应用按自己的节奏消费**。这是所有高性能消费者的通用结构。
- **`nextInLineFetch` 单独字段是「跨调用状态」的显式表达。** 如果一个响应必须一次性消费完，就不能「拉大批、小步吃」。**主核的游标（cursor）也是同一个概念** —— 查询结果集分批返回，游标记住位置。
- **rebalance 后必须清理缓冲，这是正确性而非优化。** 消费到不属于自己的分区会导致「重复消费 + 位点错乱」。**主核若做分片迁移，同样要清理「已预取但不属于新分片」的缓存**。
- **`position` 与 `committed` 分离是「至少一次」语义的基础。** 本地位点每消费一条就变，提交位点是周期性落盘。**崩溃后从提交位点重读，代价是重复消费**。要「恰好一次」就必须把提交与处理做成原子（事务），代价大得多。
- **`FetchPosition` 带 epoch 解决了「位点跨 epoch 失效」的问题。** 只记偏移时，若 leader 切换导致日志截断，同一偏移可能指向不同数据。**带 epoch 能检测这种失效并要求重新定位**。
- **`collectFetch` 的「部分成功保留」策略容忍单条坏记录。** 若一条坏记录让整个响应被丢弃，一次网络往返就白费了。**代价是「坏记录不会导致整体失败」，需要额外的可观测性才能发现**。

**而有一处主核明显更强：** 主核 `engine/db/` 的查询游标是**服务端持有、语义明确**的：`db_query` 打开游标，`db_fetch` 逐批取，`db_close` 释放。位点就在服务端的游标对象里，客户端不需要管理「我读到哪」。Kafka 消费者必须自己维护位点（内存的 `position` + 提交的 `committed`），并且要处理「rebalance 后位点归属变化」「epoch 变化导致位点失效」「reset 策略」三类边界。**同一个「接着上次读到的地方继续」的需求，在主核里是一个游标对象，在 Kafka 里是一套位点状态机。** 这是「无状态客户端 + 分区可迁移」的必然代价 —— Kafka 的消费者可能在任何时刻失去某个分区的所有权，所以位点必须能被外化和转移；主核的游标绑定在连接上，连接断了游标就没了，重来即可。

## 源码落点

- `clients/src/main/java/org/apache/kafka/clients/consumer/internals/Fetcher.java` —— 拉取门面。`sendFetches`（按 broker 聚合发请求）、`collectFetch`（委托 `fetchCollector.collectFetch`）、`clearBufferedDataForUnassignedPartitions`（rebalance 后清理）。
- `clients/src/main/java/org/apache/kafka/clients/consumer/internals/ConsumerSubscriptionState.java` —— 订阅与位点。`ConsumerSubscriptionState`（类本身）、`subscribe`（主题级订阅）、`assignFromSubscribed`（分区级分配）、`position`（位点记录，内部走 `seekValidated`）。
- 缓冲与解析：`FetchBuffer`（`nextInLineFetch` 字段、`retainAll`）、`FetchCollector`（`collectFetch`、`initialize`）、`CompletedFetch`（一条已初始化响应）。
- 位点类型：`FetchPosition`（含 offset 与 epoch，KIP-320）。

## 参考

- [Apache Kafka 官方文档](https://kafka.apache.org/documentation/)
- [Kafka 消费者配置与位点管理](https://kafka.apache.org/documentation/#consumerconfigs)
- [Apache Kafka GitHub 仓库](https://github.com/apache/kafka)
- [KIP-320：允许检测并处理日志截断](https://cwiki.apache.org/confluence/display/KAFKA/KIP-320%3A+Allow+fetchers+to+detect+and+handle+log+truncation)

## 与主核 / AI 的关系

主核 `engine/db/` 与 Kafka 消费者代表两种「续读」机制。对照两者，给 agent 五条工程启示：

1. **先问「游标是服务端对象还是客户端状态」。** 主核的游标在服务端，连接断开即失效；Kafka 的位点是客户端状态，必须可持久化、可转移。**后者要求「位点能被外化」，因此必须定义「位点在什么情况下失效」**（epoch 变化、日志截断）。
2. **请求/缓冲/解析三层是高性能读的通用结构。** 没有缓冲就无法预取，延迟直接叠加。**主核若做流式查询，同样应在服务端预取、客户端小步消费**。
3. **rebalance 后的缓冲清理是正确性问题。** 主核若做分片迁移，同样要清理「已预取但不属于新分片」的数据，否则会读到不该读的。
4. **本地位点与提交位点分离，是「至少一次」的实现基础。** 追求「恰好一次」需要把提交与处理原子化（事务或幂等）。**主核若做「断点续传」，同样要区分「处理到哪」与「确认到哪」**。
5. **版本号（epoch）要跟着位点一起走。** 只记偏移无法区分「同一偏移在不同 epoch 下是不同数据」。**主核的 WAL 位置若也用于续读，同样应带「时间线 id」或「段 id」**。
