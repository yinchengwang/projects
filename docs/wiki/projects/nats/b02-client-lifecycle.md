---
project: nats
feature: client-lifecycle
title: 客户端连接生命周期与消息投递
page_type: feature
schema_version: 1
refs:
  - path: server/client.go
    symbols: [client, readLoop, processPub]
  - path: server/server.go
    symbols: [Server, Start, createClient, AcceptLoop]
---
## 一句话职责

`client` 表示一个已建立的连接：它持有读缓冲与解析状态、订阅表、待发队列、权限，并驱动两个 goroutine（读循环与写循环）。`Server` 负责接受连接、创建 `client`、以及整体生命周期的启停。两者不涉及主题匹配与 JetStream 存储。

## 机制是什么

**一个连接两个 goroutine，读写分离。** `readLoop` 从 `net.Conn` 读字节、驱动解析、执行命令；写循环从待发队列取数据写给连接。**分离的好处是「读不被写阻塞」** —— 若写阻塞（客户端不收），读仍可继续（只是待发队列增长）。

**`client` 结构字段分三组，边界清晰。** 第一组是统计（`stats` 内嵌，注释特意写 `Here first because of use of atomics, and memory alignment`）；第二组是身份与配置（`srv` / `acc` / `perms` / `opts` / `cid` / `nc`）；第三组是状态（`subs` 订阅表、`out` 待发队列、`parseState` 解析状态、`ping` 心跳）。

**原子操作字段放在结构最前面，是 Go 的内存对齐要求。** 注释写得很直白：`Fields accessed with atomic operations need to be 64-bit aligned`。**在 32 位平台上，若 64 位字段不对齐，原子操作会 panic**。这是个底层陷阱，很多人不知道。

**`in readCache` 是读缓冲。** 它包含字节缓冲与已消费位置，**解析器需要「跨 read 调用保持状态」**（TCP 是字节流，一条命令可能分多次到达）。**`parseState` 内嵌在 `client` 里而非解析器的局部变量，正是因为要跨调用保持**。

**`out outbound` 是待发队列。** 它含字节缓冲、待发消息数、待发字节数。**`MAX_PENDING_SIZE = 64MB` 就是对它的限制**。超限时服务端断开该客户端（慢消费者策略）。

**`subs map[string]*subscription` 是本客户端的订阅表。** 以「主题 + 队列」的字符串为键。**这张表的作用是「客户端断开时逐个移除订阅」** —— `Sublist` 里的树是全局的，需要用这张表反查。

**`darray` 是「投递时过滤器」的数据源。** 注释写明 `Parsed subscribe deny entries used to build the delivery-time filter` —— **`darray` 装的是「该客户端不该收到的订阅模式」，与 `SublistFilter` 配合在匹配时剪枝**。

**`Server.Start` 是服务启动的总入口。** 它依次启动监听器、route 接受循环、leaf 接受循环、gateway 接受循环、监控端口、JetStream（若启用）。**顺序有意义**：先监听才能接受连接，JetStream 最后因为依赖前面就绪。

**`createClient(conn)` 是连接的构造。** 它分配 `cid`（`gcid` 全局递增）、初始化缓冲、注册到 Server 的连接表。**此时客户端还没认证、没订阅，只是一个「裸连接」**。

**`AcceptLoop` 是接受连接的循环。** 每来一个连接就 `go createClient(conn)` 起新 goroutine。**Go 的「一连接两 goroutine」模型在万级连接时内存压力不小**（每 goroutine 栈约 2-8KB），NATS 通过「小栈 + 池化缓冲」缓解。

**`ping` 字段是心跳状态。** NATS 有服务端主动 `PING` 与客户端 `PONG` 的机制（`ping` / `pong` 配置）。**若客户端在 `max_pings_out` 次 PING 后仍无 PONG，服务端断开** —— 这是「半开连接」的检测手段（TCP 层可能感知不到对端已死）。

**`kind int` 区分连接类型。** 普通客户端、route、leaf、gateway、系统内部客户端都有不同的 `kind`。**同一个 `client` 结构服务全部类型，靠 `kind` 分支** —— 这让「route 也能用同一套读写循环」，代价是分支增多。

## 怎么实现的

**连接建立路径**：`AcceptLoop` 接受 socket → `createClient(conn)` 分配 `client` → 发 `INFO` 帧（告知服务端能力：`max_payload` / `proto` / `headers` / `auth_required` 等）→ 客户端回 `CONNECT {...}` → `processConnect` 校验认证 → 进入正常读写。

**认证在 `CONNECT` 时做，方式由配置决定。** 有 token、user/password、NKey、JWT 四种。**认证失败则发 `-ERR` 并关闭**。**认证成功后 `client.acc` 被设置为对应的 `Account`**，之后的权限判定都以这个账户为作用域。

**`readLoop` 的生命周期是「一次连接一个」。** 它循环 `read` → 解析 → 执行命令，直到读错误或 `client` 被标记关闭。**`readLoop` 退出时触发清理**：从 `Sublist` 移除全部订阅、从账户移除连接、通知相关方（如 JetStream 的 consumer）。

**`processPub` 处理发布命令。** 它从解析器拿到 subject、reply、payload，然后：判权限 → `Sublist.Match` 拿订阅 → 投递（见 a02 篇）→ 若目标 subject 是 JetStream 流则进 stream（见 c01 篇）。**它是「核心 NATS 与 JetStream 的分叉点」**。

**写循环用「条件唤醒」而非轮询。** 待发队列有新数据时，`queueOutbound` 会 signal 写循环；写循环醒来把缓冲写出去。**没有数据时写循环阻塞在条件变量上，不消耗 CPU**。

**客户端关闭有两个方向。** 主动关闭（服务端踢人，如慢消费者超限、认证失败、权限违规）与被动关闭（读错误、写错误、心跳超时）。**两者最终都走同一个清理路径**，保证资源不泄漏。

**`Server` 的启停用 `atomic.Bool`。** `running` 与 `shutdown` 都是 `atomic.Bool`，避免「检查状态 + 修改状态」的竞态。**`Start` 里连续检查这两个标志，防止「启动两次」或「关闭后再启动」**。

**`Server.mu` 与 `optsMu` / `reloadMu` 是三个不同的锁。** `mu` 保护连接表与订阅统计，`optsMu` 保护配置读写，`reloadMu` 在配置重载时写锁。**分开是为了让「配置重载」不阻塞「新连接接入」**。

## 关键取舍

**源码事实：** `client` 的原子字段放最前（注释 `Fields accessed with atomic operations need to be 64-bit aligned`）；`in readCache` 与 `parseState` 支持跨 read 调用保持解析状态；`out outbound` 受 `MAX_PENDING_SIZE = 64MB` 限制，超限断开；`subs map[string]*subscription` 用于断开时反查移除；`darray` 注释 `Parsed subscribe deny entries used to build the delivery-time filter`；`Server` 的 `running` / `shutdown` 是 `atomic.Bool`；`mu` / `optsMu` / `reloadMu` 三个锁分工；`kind int` 让同一个 `client` 结构服务客户端/route/leaf/gateway。

**架构推论：**

- **读写分离的双 goroutine 模型让「慢写」不影响「快读」。** 若单 goroutine 串行处理读写，一个不消费的客户端会阻塞自己的读（进而阻塞服务端的权限检查等）。**分离后写阻塞只影响待发队列增长**，超限才断开。
- **共享 `client` 结构服务所有连接类型，省了代码但让分支散布。** `kind` 字段在很多地方被检查（投递逻辑、权限、统计）。**这是「统一 vs 专用」的老问题**，NATS 选统一是因为「route / leaf / gateway 的读循环本质相同」。
- **原子字段的内存对齐是 32 位平台的硬约束。** 放在结构最前是简单可靠的解法。**主核若有跨平台的结构体定义，同样要注意 64 位字段对齐**（尤其 `atomic` 或 `volatile` 访问时）。
- **心跳（PING/PONG）是检测「半开连接」的唯一手段。** TCP 的 keepalive 默认 2 小时太长，应用层心跳能把检测缩短到秒级。**代价是「每个连接都有定时器」**，万级连接时定时器管理是开销。
- **断开时用 `subs` 反查移除订阅，是「双向索引」的必然。** `Sublist` 是「主题 → 订阅」的全局索引，`client.subs` 是「客户端 → 订阅」的反向索引。**没有反向索引，断开时就要遍历全局树找这个客户端的所有订阅**。
- **三个锁分工是为了避免「配置重载阻塞新连接」。** 若共用一把锁，重载配置（可能要几百毫秒）期间所有新连接都被阻塞。**这个分层是所有「热配置」系统的通用做法**。
- **`darray` 说明「权限过滤」有两条路径：订阅时拒绝 + 投递时过滤。** 前者是「不允许订阅」，后者是「订阅了但不投递」。**后者存在的原因是「权限可能变更」，需要「已有的订阅也受影响」** —— 这与 b01 篇里说的「订阅时判定」看似矛盾，实际是「两层保护」。

**而有一处主核明显更强：** 主核 `engine/db/` 的连接管理是**同步请求-响应**：客户端发查询，服务端执行并返回，一个连接同一时刻只处理一个请求（或由连接池并发）。NATS 的 `client` 要同时处理：读循环（处理命令）、写循环（发出消息）、心跳（检测活性）、待发队列（背压）、订阅表（断开清理）。**同一个「维持一个连接」的需求，在主核里是「一个 socket 读写循环」，在 NATS 里是「两个 goroutine + 五种状态 + 三把锁」。** 主核之所以简单，是因为它是「拉模型」（客户端主动请求，服务端被动响应）；NATS 是「推模型」（服务端主动投递，可能随时向客户端发数据）。**推模型必须处理「客户端不接收」的问题**，这就是待发队列与慢消费者策略的来源。

## 源码落点

- `server/client.go` —— 客户端连接。`client`（结构定义）、`readLoop`（读循环）、`processPub`（发布处理）、`queueOutbound`（入队并唤醒）、`in readCache`（读缓冲）、`out outbound`（待发队列）、`subs`（订阅表）、`darray`（投递过滤器数据源）。
- `server/server.go` —— 服务端。`Server`（结构定义）、`Start`（启动总入口）、`createClient`（连接构造）、`AcceptLoop`（接受循环）、`running` / `shutdown`（`atomic.Bool`）、`mu` / `optsMu` / `reloadMu`（三把锁）。
- 常量：`MAX_PENDING_SIZE = 64 * 1024 * 1024`（见 b01 篇）。

## 参考

- [NATS 官方文档](https://docs.nats.io/)
- [NATS 客户端协议](https://docs.nats.io/reference/reference-protocols/nats-protocol)
- [NATS Server GitHub 仓库](https://github.com/nats-io/nats-server)
- [NATS 慢消费者处理](https://docs.nats.io/running-a-nats-service/configuration)

## 与主核 / AI 的关系

主核 `engine/db/` 与 NATS 的连接管理代表两种「通信模型」。对照两者，给 agent 四条工程启示：

1. **先问「谁主动：客户端拉还是服务端推」。** 主核是拉（请求-响应），NATS 是推（主动投递）。**推模型必须处理「接收方跟不上」**，这就是待发队列与慢消费者策略的来源；拉模型天然有背压。
2. **读写分离的双 goroutine 是推模型的标准结构。** 一个 goroutine 阻塞在写不会影响读，代价是待发队列的内存占用。**主核若有「异步通知」需求（如 LISTEN/NOTIFY），同样需要这个结构**。
3. **反向索引是「断开时清理」的必需品。** `client.subs` 让断开时不必遍历全局树。**主核的「连接级临时资源」（临时表、游标、锁）同样需要「按连接索引」**。
4. **原子字段的内存对齐是跨平台陷阱。** 64 位字段在 32 位平台上必须对齐才能原子访问。**主核若有跨平台的结构体，必须在定义处注意这一点**。
