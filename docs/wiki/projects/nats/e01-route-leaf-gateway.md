---
project: nats
feature: route-leaf-gateway
title: 集群路由、叶子节点与网关拓扑
page_type: feature
schema_version: 1
refs:
  - path: server/route.go
    symbols: [route, startRouteAcceptLoop, sendSubsToRoute]
  - path: server/leafnode.go
    symbols: [leaf, startLeafNodeAcceptLoop, processLeafNodeConnect]
  - path: server/gateway.go
    symbols: [gateway, startGateways, startGatewayAcceptLoop]
---
## 一句话职责

三层拓扑解决三种不同的互联需求：`route` 让同一集群的服务器全互联（共享订阅，任一台都能收到全部消息）；`leaf` 让边缘节点以「只有一个上行连接」的方式接入（单向订阅传播）；`gateway` 让多个独立集群之间互联（按需传播兴趣，不共享全部订阅）。它们都不负责单机消息路由。

## 机制是什么

**三层不是「新旧替代」而是「三种拓扑语义」。** route 是「集群内全互联」，leaf 是「边缘-中心树形」，gateway 是「集群-集群联邦」。**选哪层取决于「谁需要看到谁的消息」**，而不是性能。

**route 层是「全互联网状」。** 每个服务器与集群内其它所有服务器建立 route 连接。**订阅信息通过 `sendSubsToRoute` 全量传播** —— 每台服务器都知道「哪些主题在集群里有人订阅」。**这让「发布者连任意节点都能投递到正确的订阅者」**，代价是订阅信息的内存与同步开销随节点数平方增长。

**`route` 结构里的布尔字段全是「能力标志」。** `didSolicit`（本端主动发起还是被动接受）、`retry`（是否在重连）、`lnoc` / `lnocu` / `ln`（leafnode 相关标志）、`authRequired`、`tlsRequired`、`jetstream`。**`routeType` 字段（`RouteType` 枚举）进一步区分 route 的子类型** —— 说明「route」内部还有分层。

**`connectURLs` / `wsConnURLs` / `gatewayURL` / `leafnodeURL` 是「这个节点对外通告的地址」。** 通过 route 连接交换这些信息，**让集群内所有节点都知道彼此的各类入口**。**这是「服务发现」的实现** —— 不需要外部注册中心。

**`hash` 与 `idHash` 是「节点身份的两个哈希」。** 用于「避免重复连接」（两个节点可能同时向对方发起）。

**leaf 层是「树形」，靠 `isSpoke` 区分角色。** 注释：`isSpoke tells us what role we are playing. Used when we receive a connection but otherside tells us they are a hub`。**同一份代码，靠这个布尔区分「我是边缘」还是「我是中心」**。

**leaf 的订阅传播是「单向」的（默认）。** 边缘节点把「本地订阅」上传给 hub，hub 把「远端订阅」下发给边缘。**注释里 `isolated` 字段说明「是否要传播东西向兴趣」** —— 默认不传播，避免「边缘节点之间的消息绕行中心」。

**`remoteCluster` / `remoteServer` / `remoteDomain` / `remoteAccName` 是「对端身份的四要素」。** 注释逐个说明：对端集群名、对端服务器名、对端域名、对端账户名。**这四个字段让 leaf 连接能「理解对端的拓扑位置」**，从而做出正确的订阅传播决策。

**gateway 层是「按需兴趣传播」。** `outsim *sync.Map` 的注释是 `Per-account subject interest (or no-interest) (outbound conn)`；`insim map[string]*insie` 的注释是 `Per-account subject no-interest sent or modeInterestOnly mode (inbound conn)`。**关键在「no-interest」与「interest-only mode」** —— gateway 默认**不传播全部订阅**，只传播「我关心什么」，甚至传播「我不关心什么」以减少无效流量。

**`interestOnlyMode` 的注释解释了「乐观模式」的失效条件。** 原文：`If true, it indicates that the inbound side will switch any account to interest-only mode "immediately", so the outbound should disregard the optimistic mode when checking for interest`。**「乐观模式」是指「假设对端关心全部主题」**，一旦对端声明 interest-only，就必须改用精确模式。

**`outbound bool` 区分连接的发起方向。** 注释 `This is an outbound GW connection`。**同一份代码服务两个方向，靠这个布尔分支**。

**`connected bool` 的注释说明了「协议顺序」。** 原文：`Set/check in readLoop without lock. This is to know that an inbound has sent the CONNECT protocol first`。**入站连接必须先收到 CONNECT 才算「已连接」** —— 这是「协议握手顺序」的显式记录。

## 怎么实现的

**route 启动**：`startRouteAcceptLoop` 起监听 → 同时按配置主动连其它节点 → 连接建立后交换 `INFO`（含 `connectURLs` 等）→ `sendSubsToRoute` 全量同步订阅 → 之后增量同步（新订阅/退订）。

**订阅传播是「全量 + 增量」。** 初次连接时全量发；之后每次订阅变化发增量。**全量同步的必要性在于「连接建立前的变化无从知道」**，增量用于降低稳态开销。

**leaf 启动**：`startLeafNodeAcceptLoop` 起监听 → 或按配置主动连 hub → `processLeafNodeConnect` 处理握手（交换 `remoteCluster` / `remoteDomain` 等信息）→ 按 `isSpoke` 决定「上传本地订阅」还是「下发远端订阅」。

**leaf 的 `isolated` 让「边缘间不互通」成为默认。** 默认情况下 A 边缘的消息不会流向 B 边缘（即使它们连同一个 hub）。**这是「隔离租户/站点」的语义**，需要互通时显式配置。

**gateway 启动**：`startGateways` 为每个配置的远端集群建 `gateway` 对象 → `startGatewayAcceptLoop` 起监听 → 双向都可发起连接 → 交换 `INFO` → 按账户维度交换「兴趣」。

**gateway 的兴趣传播是「按账户 + 按主题」的二维。** 这意味着「账户 A 的 `foo.*` 兴趣」与「账户 B 的 `foo.*` 兴趣」是分开的。**这是「超级集群」场景的必要设计** —— 不同账户的数据不能混淆。

**三层的消息转发路径不同。** route：直接转给「订阅了该主题的节点」；leaf：向上（spoke→hub）或向下（hub→spoke）；gateway：按「对端是否表达了兴趣」决定转不转。

**`gatewayURL` 在 route 层交换，让「同一集群内的节点知道彼此的 gateway 入口」。** 这样「新增一个节点」不必手工配置所有对端地址 —— **拓扑信息在集群内自动扩散**。

**`retry bool` 标记「这条连接是否在重连」。** 重连与新建的路径不同（重连要恢复订阅状态）。**这个标志影响 `processRouteConnect` 的行为**。

## 关键取舍

**源码事实：** `route` 有 `didSolicit` / `retry` / `lnoc` / `lnocu` / `ln` / `routeType` / `authRequired` / `tlsRequired` / `jetstream` 等能力标志字段，以及 `connectURLs` / `wsConnURLs` / `gatewayURL` / `leafnodeURL` 四类通告地址；`leaf` 有 `isSpoke`（注释 `tells us what role we are playing`）、`remoteCluster` / `remoteServer` / `remoteDomain` / `remoteAccName` 四要素、`isolated`（是否传播东西向兴趣）；`gateway` 有 `outsim *sync.Map`（注释 `Per-account subject interest (or no-interest)`）、`insim map[string]*insie`（注释 `Per-account subject no-interest sent or modeInterestOnly mode`）、`interestOnlyMode`（注释解释「乐观模式失效条件」）、`connected`（注释 `inbound has sent the CONNECT protocol first`）。

**架构推论：**

- **三层拓扑对应三种信息传播策略，不是性能层次。** route 全量传播（「谁订阅了什么」全集群可见）、leaf 单向传播（边缘→中心）、gateway 按需传播（只传播兴趣）。**「传播多少」直接决定「内存与带宽开销」** —— 全量最精确但最贵，按需最省但可能「以为对方不关心而漏转」。
- **route 层的「全互联」让订阅信息的内存开销是 O(节点数 × 订阅数)。** 10 个节点、10 万订阅就是 100 万条记录。**这是「集群规模不能无限扩大」的根本原因**，所以 NATS 引入 gateway 做「集群联邦」，让「数十个集群各几十个节点」成为可能。
- **`interestOnlyMode` 的存在暴露了「乐观假设」的风险。** 默认假设「对端关心全部主题」，这对小集群高效；但对大集群会产生大量无效流量。**一旦对端声明 interest-only，必须立即切换** —— 否则「以为对方关心」的判断会持续产生垃圾。
- **leaf 的 `isolated` 默认 true（不传播东西向）是「安全默认值」。** 若默认传播，一个边缘的消息会流向其它所有边缘，可能违反「数据不出站点」的合规要求。**默认隔离、显式开放是正确选择**。
- **「拓扑信息在集群内自动扩散」省掉了外部服务发现。** `connectURLs` / `gatewayURL` 通过 route 连接传播，新节点自动知道全部入口。**代价是「拓扑信息必须一致」** —— 若某节点的信息过期，会引导其它节点连到错地址。
- **`connected bool` 在 `readLoop` 无锁读写，是「协议顺序依赖」的体现。** 入站连接必须先 CONNECT。**用无锁布尔而非原子类型，说明「这个标志只在单 goroutine 内读写」** —— 这是对「锁的必要性」的精确判断。
- **`hash` 与 `idHash` 防重复连接，是「双向发起」的必然。** 两个节点可能同时向对方发起连接，靠哈希比较「谁该保留连接、谁该断开」。**这个「连接去重」在 mesh 拓扑里是必需的基础设施**。

**而有一处主核明显更强：** 主核 `engine/db/` 没有「拓扑」概念：数据只在本地，查询也在本地执行。NATS 的三层拓扑要处理：订阅信息在节点间传播（三种策略）、节点身份与地址发现、重复连接去重、跨集群的兴趣协商、账户维度的隔离。**同一个「把消息送到订阅者」的需求，在主核里是「查本地索引 + 返回」，在 NATS 里是「查本地索引 + 判断订阅者在哪个拓扑层 + 转发」。** 主核之所以简单，是因为它不需要「跨节点路由」；NATS 之所以需要三层，是因为它要同时支持「小集群高性能（route）」「边缘低延迟（leaf）」「多集群联邦（gateway）」三种部署形态，而这三者的信息传播策略根本不同。

## 源码落点

- `server/route.go` —— 集群内全互联。`route`（结构定义，含各类能力标志与通告地址）、`startRouteAcceptLoop`（接受与发起连接）、`sendSubsToRoute`（订阅全量/增量同步）。
- `server/leafnode.go` —— 边缘接入。`leaf`（结构定义，含 `isSpoke` / `remote*` 四要素 / `isolated`）、`startLeafNodeAcceptLoop`（监听）、`processLeafNodeConnect`（握手处理）。
- `server/gateway.go` —— 集群联邦。`gateway`（结构定义，含 `outsim` / `insim` / `interestOnlyMode` / `connected`）、`startGateways`（按配置建对象）、`startGatewayAcceptLoop`（监听）。

## 参考

- [NATS 官方文档](https://docs.nats.io/)
- [NATS 集群（routes）](https://docs.nats.io/running-a-nats-service/configuration/clustering)
- [NATS 叶子节点](https://docs.nats.io/running-a-nats-service/configuration/leafnodes)
- [NATS 网关（超级集群）](https://docs.nats.io/running-a-nats-service/configuration/gateways)
- [NATS Server GitHub 仓库](https://github.com/nats-io/nats-server)

## 与主核 / AI 的关系

主核 `engine/db/` 与 NATS 的三层拓扑代表两种「系统边界」。对照两者，给 agent 四条工程启示：

1. **先问「数据/消息要跨几个边界」。** 主核不跨（单机），NATS 跨三层（集群内、边缘、集群间）。**每跨一层就多一套「信息传播 + 身份发现 + 去重」的机制**。
2. **信息传播策略要与集群规模匹配。** route 全量传播在小集群高效，大集群会因 O(n²) 而不可行 —— 所以需要 gateway 做联邦。**主核若做「分布式扩展」，同样要评估「元数据全量同步」的可扩展性**。
3. **默认隔离、显式开放，是安全的默认值。** `isolated` 默认不传播东西向兴趣。**主核若有「跨租户/跨库」的可见性，默认也应隔离**。
4. **拓扑信息自动扩散省掉外部注册中心，但要求一致性。** NATS 靠 route 连接传播 `connectURLs`。**主核若做集群，同样可以让节点间交换地址而非依赖外部配置**。
