---
project: nats
feature: stream-store
title: Stream 与消息存储抽象
page_type: feature
schema_version: 1
refs:
  - path: server/stream.go
    symbols: [stream, processInboundJetStreamMsg, checkMsgId, storeUpdates]
  - path: server/jetstream.go
    symbols: [jetStream, EnableJetStream, jetStreamConfigured]
---
## 一句话职责

`stream` 是 JetStream 的持久化单元：它捕获匹配主题的消息、按序号存入 `StreamStore`、维护去重窗口与限额淘汰，并向消费者提供读取。它不负责消费者的位点推进，也不负责跨节点复制。

## 机制是什么

**`stream` 有六把锁，每把管不同的事。** 这是全篇最值得注意的结构特征：`mu`（读写锁，保护主体状态）、`isolateMu`（隔离「直接读」与「写入/批量提交/purge/删除」）、`writeMu`（写入决定「本地存还是走 raft 提议」时持有）、`cfgMu`（配置）、以及 `ipQueue` 内部队列的同步。

**`isolateMu` 的注释把语义讲得很精确。** 原文是 `Isolates direct get and msg get reads from writes (ingest, atomic batch commits, purges and deletes), so those reads never observe a partially applied atomic batch or rollup`。**它的目的是让「直接读」永远看不到「半应用的批量提交」** —— 这是一致性保证，不是性能优化。

**注释还点明「其它读路径只能看到前缀」。** 紧接着写 `Other read paths (consumer delivery, mirrors/sources, mset.mu-based info) are sequentially consistent and may observe a prefix of an inflight batch`。**意思是「消费者投递这类路径可能读到只应用了一半的批」** —— 这是显式接受的不一致窗口。

**`writeMu` 与 `local` 字段配合处理副本迁移。** 注释是 `Held for reading while a write decides between storing locally and proposing, the migration holds it to switch`。**意思是「写入在「存本地」与「发提议」之间做决定时持读锁，迁移持写锁来切换」** —— 迁移时必须保证「没有写入正在做决定」。

**`lseq uint64` 是最后存储的消息序号，`lmsgId string` 是最后一条的去重 ID。** 两者都是「stream 层的最后位置」标记。**`lseq` 单调递增，是消费者位点的基准**。

**`leader atomic.Bool` 与 `isLeader()` 是两个不同的问题。** 注释写得很清楚：`Whether the stream layer has completed leader setup via setLeader. Unlike isLeader(), which reads the raft node's current state, this tracks our own processed leadership`。**前者是「我已经处理完上任」，后者是「raft 说我是 leader」** —— 两者之间有窗口。

**`tier string` 是副本数（如 `R1` / `R3`）。** 注释说明 `Both are set on creation, and again when a replicas change moves the stream to another tier`。**副本数变更会改变 tier，进而影响配额计量**。

**去重状态由四个字段组成。** `ddwin`（去重窗口时长）、`ddmap`（去重 ID → 条目的哈希表）、`ddarr`（按时间排序的条目数组）、`ddindex`（当前清理索引）。**四者配合实现「滑动窗口去重」**：新消息进来先查 `ddmap`，命中则在窗口内视为重复；窗口推进时按 `ddarr` 的顺序清理过期条目。

**`ddmap` 与 `ddarr` 同时存在是「查得快 + 删得准」的组合。** 哈希表查「这个 ID 是否见过」是 O(1)；数组维护「按时间顺序」用于「找到最老的条目并删除」。**单用哈希表无法知道「哪个最老」，单用数组查找是 O(n)**。

**`pubAck []byte` 是预生成的响应模板。** 注释 `The template (prefix) to generate the pubAck responses for this stream quickly` —— **发布确认的响应有固定前缀，预先构造好，每次只填序号部分**。这是去掉「每条消息一次 JSON 序列化」的优化。

**`ipQueue` 是「进程内队列」，用于异步化。** `msgs`（入口消息）、`gets`（直接读请求）、`ackq`（确认）三个队列。**把「收消息」与「处理消息」解耦**，让入口路径尽快返回（得到 pubAck），实际存储在后台 goroutine 里做。

## 怎么实现的

**消息进来**：客户端 `PUB` 到某个 subject → `processPub` 判断「这个 subject 是否被某个 stream 捕获」→ 是则构造 `inMsg` 放进 `stream.msgs` 队列 → 后台 goroutine 取出处理 → `checkMsgId` 查去重 → 未重复则调 `store.StoreMsg` → 更新 `lseq` / `lmsgId` → 若集群模式则通过 raft 复制 → `storeUpdates` 通知消费者。

**`checkMsgId` 是去重的入口。** 它用 `Nats-Msg-Id` header（或自动生成）查 `ddmap`，命中且时间在窗口内则返回既有条目（视为重复，不再存储）。**去重窗口由 `cfg.Duplicates` 决定**，默认 2 分钟。

**去重清理靠定时器。** `ddtmr` 定时器按 `ddarr[ddindex]` 的时间戳 + `ddwin` 算出「下一个条目何时过期」，到点清理并推进 `ddindex`。**这个设计让清理是 O(过期条目数) 而非 O(全部条目)**。

**限额淘汰有三个维度。** `MaxMsgs`（条数）、`MaxBytes`（字节数）、`MaxAge`（时长）、`MaxMsgsPer`（每主题条数）。**任一超限都触发淘汰最旧的**，直到回到限额内。**`MaxMsgsPer` 单独存在是因为「按主题限流」是常见需求**（避免某主题刷爆整个 stream）。

**`storeUpdates` 是「存储完成后通知消费者」的钩子。** 它更新 `state`（消息数、字节数、首末序号），并唤醒等待的消费者。**消费者（`consumer`）被动等待这个通知而非轮询**。

**`EnableJetStream` 是启用的总入口。** 它校验配置（存储目录、内存上限）、初始化 `jetStream` 对象、恢复已有 stream、启动监控。**`jetStreamConfigured()` 是「是否已启用」的判断**，很多路径要先查这个。

**`jetStream` 结构管全局配额。** `memMax` / `memReserved` / `memUsed` 与 `storeMax` / `storeReserved` / `storeUsed` 六个字段，**分别跟踪内存与磁盘的「上限/已预留/已使用」**。**「预留」与「已使用」分开，是为了「先占额度再实际写」**，避免多个 stream 同时写时超出总额。

**`apiInflight` / `apiTotal` / `apiErrors` 是 API 层的计数器。** 放在结构最前，注释写 `These are here first because of atomics on 32bit systems` —— **与 `client` 结构同样的内存对齐考虑**。

## 关键取舍

**源码事实：** `stream` 有 `mu` / `isolateMu` / `writeMu` / `cfgMu` 四把显式锁；`isolateMu` 注释明写「隔离直接读与写入，使读永不观察到半应用的批量提交」，同时承认「其它读路径只能看到前缀」；`lseq` 是最后序号、`lmsgId` 是最后去重 ID；`leader atomic.Bool` 与 `isLeader()` 语义不同（注释明确）；`tier` 是副本数（R1/R3）；去重由 `ddwin` / `ddmap` / `ddarr` / `ddindex` 四字段配合；`pubAck` 是预生成模板；三个 `ipQueue`（`msgs` / `gets` / `ackq`）异步化；`jetStream` 管六项配额（mem/store 各有 max/reserved/used）。

**架构推论：**

- **四把锁是「不同一致性需求」的必然结果。** `isolateMu` 保证「直接读不见半批」，`writeMu` 保证「迁移时没有写入在做决定」，`cfgMu` 让配置变更不阻塞主路径。**若合成一把锁，会把「低频的严格一致」与「高频的普通读写」绑在一起**，性能崩溃。
- **「显式承认不一致窗口」比「假装强一致」诚实。** 注释说「消费者投递可能读到半批」，这告诉使用方「不要依赖批量提交的原子可见性」。**这种诚实的文档比隐式行为好得多** —— 主核的 READ COMMITTED 也是显式承认「不可重复读」。
- **`lseq` 与 `lmsgId` 是「最后位置」的双重标记。** 序号用于位点，ID 用于去重续接。**两者都需要持久化**，否则重启后无法判断「这条消息是不是最后一条」。
- **`leader` 与 `isLeader()` 分离，暴露了「raft 状态」与「本地处理状态」的差异。** raft 选我为 leader 不等于「我已经准备好服务」—— 还要等 `setLeader` 完成初始化。**这个区分在所有「选主后需要重建状态」的系统里都存在**。
- **去重四字段的设计是「查询快 + 清理准」的必要组合。** 哈希表 O(1) 查询，数组按时间序清理。**代价是两处状态要同步**（插入时要同时更新两者），并发下需要锁保护。
- **`pubAck` 预生成模板是「热点路径零序列化」的典型优化。** 发布确认是最高频的响应之一，预生成前缀能省掉每条一次的 JSON 构造。**主核的 `CommandComplete` 标签（如 `INSERT 0 1`）也是预定义字符串**，同一个思路。
- **六个配额字段的「预留/已用」分离，避免了「并发写入超额」。** 若只有 `used`，两个 stream 同时检查「还有空间」然后都写，会超出。**先 `reserve` 再 `use` 是分布式配额的通用模式**。
- **`ipQueue` 异步化让「入口路径」与「存储路径」解耦。** 入口只需「入队」就返回 pubAck，存储的耗时（fsync、raft 复制）不阻塞发送方。**代价是「pubAck 不代表已持久化」**（取决于配置）。

**而有一处主核明显更强：** 主核 `engine/db/` 的写入是**同步、单事务、有明确可见性**：`db_insert` 返回时数据已落 WAL、已对当前事务可见，`mvcc_visible` 精确判定「谁能看到」。NATS 的 stream 写入要经过：入口入队 → 后台取出 → 去重检查 → 存储 → 若集群则 raft 复制 → `storeUpdates` 通知消费者。**同一个「写入是否成功、何时可见」的问题，在主核里是一次返回，在 NATS 里是一串异步阶段**。主核之所以简单，是因为它「一次写入一个事务」；NATS 之所以复杂，是因为它要同时满足「高吞吐（异步批）」「去重（窗口）」「限额（多种维度）」「集群复制」四个需求。**这也是为什么 NATS 有 `isolateMu` 这种精细的锁** —— 它在「快」与「一致」之间做了显式的、逐路径的取舍。

## 源码落点

- `server/stream.go` —— stream 主体。`stream`（结构定义，含四把锁与全部状态字段）、`processInboundJetStreamMsg`（入站消息处理）、`checkMsgId`（去重检查）、`storeUpdates`（存储后通知）、`lseq` / `lmsgId`（最后位置）、`ddwin` / `ddmap` / `ddarr` / `ddindex`（去重状态）、`pubAck`（响应模板）、`msgs` / `gets` / `ackq`（三个 `ipQueue`）。
- `server/jetstream.go` —— JetStream 全局。`jetStream`（结构定义，含六项配额字段）、`EnableJetStream`（启用入口）、`jetStreamConfigured`（启用判断）、`apiInflight` / `apiTotal` / `apiErrors`（API 计数）。
- 存储后端见 c02 篇（`filestore.go` / `memstore.go`）。

## 参考

- [NATS 官方文档](https://docs.nats.io/)
- [JetStream 概念](https://docs.nats.io/nats-concepts/jetstream)
- [NATS Server GitHub 仓库](https://github.com/nats-io/nats-server)
- [JetStream 去重与限额](https://docs.nats.io/nats-concepts/jetstream/streams)

## 与主核 / AI 的关系

主核 `engine/db/` 与 NATS 的 stream 代表两种「持久化写入」模型。对照两者，给 agent 五条工程启示：

1. **先问「写是同步可见还是异步多阶段」。** 主核同步，NATS 异步（入队/去重/存储/复制/通知）。**异步意味着「pubAck 的语义」需要明确定义**（已入队？已存盘？已复制？）。
2. **多把锁是「不同一致性需求」的必然结果，不是设计缺陷。** `isolateMu` 保严格一致，`mu` 保普通读写。**主核若有「严格一致读」与「普通读」并存的需求，同样应分锁**。
3. **显式承认不一致窗口比假装强一致好。** NATS 注释直接说「其它路径可能读到半批」。**主核的隔离级别文档也是同一性质** —— 告诉使用者「你能依赖什么」。
4. **「预留 + 已用」是并发配额的正确模式。** 只有「已用」会超额。**主核的内存配额（如 `work_mem`）同样应先预留**。
5. **热路径的预生成模板能省掉序列化开销。** `pubAck` 前缀预生成。**主核的命令完成标签、错误消息模板同理**。
