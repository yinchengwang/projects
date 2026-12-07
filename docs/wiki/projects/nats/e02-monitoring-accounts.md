---
project: nats
feature: monitoring-accounts
title: 账户隔离与可观测接口
page_type: feature
schema_version: 1
refs:
  - path: server/accounts.go
    symbols: [Account, AddServiceExport, IsExportService, AddServiceImport]
  - path: server/monitor.go
    symbols: [Connz, ConnzOptions, ConnState, ConnInfo, newSubsList]
---
## 一句话职责

`Account` 是 NATS 的隔离单元：每个账户有自己的主题空间、自己的连接、自己的配额。账户之间默认完全隔离，只能通过「服务导入/导出」显式打通。`Connz` 是运维查询接口，返回「当前有哪些连接、它们的状态与统计」。两者不参与消息路由。

## 机制是什么

**账户是「软隔离」而非「硬隔离」。** 所有账户跑在同一个进程里，共享同一个 `Sublist`（主题树）。**隔离靠「主题前缀映射 + 权限」实现** —— 账户 A 订阅 `foo` 与账户 B 订阅 `foo` 是两个不同的订阅（`Sublist` 的 key 里含账户维度）。

**账户间通信必须显式声明「导入/导出」。** `AddServiceExport(subject, accounts)` 声明「本账户的某个 subject 可以被这些账户调用」；`AddServiceImport` 从对端视角声明「我要调用对端的某个 subject」。**两侧都要配置才能打通** —— 这是「双重同意」的设计，防止「单方面窃取」。

**导出有「带响应」与「不带响应」两种。** `AddServiceExport(subject, accounts)` 是基础版；`AddServiceExportWithResponse(subject, respType, accounts)` 支持 `ServiceRespType`（单/多/流式响应）。**这对应「请求-响应」与「发布-订阅」两种调用模式**。

**`IsExportService(service)` 是「这个 subject 是否被导出」的查询。** 它在「权限判定」路径上被调用 —— 若某账户向另一账户的 subject 发布，需先确认该 subject 已被导出。**这是「隔离」的守门函数**。

**`IsExportServiceTracking(service)` 是「是否在追踪该导出的响应时间」。** 这是 `TrackServiceExport` 的配套 —— 有些用户想知道「跨账户调用的延迟」，需要额外采样。

**`AddServiceImportWithClaim(destination, from, to, imClaim)` 带 JWT claim。** 说明「导入关系可以来自 JWT 声明」—— 这是「去中心化账户管理」的基础：账户的导入导出权限写在 JWT 里，服务端只验证签名。**这比「服务端配置文件」更灵活**（运营方无法伪造）。

**`Connz` 是「连接列表」的响应结构。** 字段：`ID`（服务器 id）、`Now`（当前时间）、`NumConns`（当前连接数）、`Total`（总数）、`Offset` / `Limit`（分页）、`Conns []*ConnInfo`（连接详情数组）。**分页（`Offset` / `Limit`）是必要的** —— 万级连接不可能一次返回。

**`ConnzOptions.Sort` 的注释说明了排序语义。** 原文：`Only the sort by connection ID (ByCid) is ascending, all others are descending`。**这个「反直觉」的细节必须写进文档** —— 用户按「uptime 排序」拿到的是「最久的在前」而不是「最新的在前」。

**`ConnInfo` 是单个连接的完整信息。** 含 `start`（连接建立时间）、`last`（最后活动）、`rtt`（往返延迟）、`in/out msgs/bytes`（收发统计）、`subscriptions`（订阅列表）、`name` / `lang` / `version`（客户端标识）。**这些是排障的核心数据**。

**`ConnState` 是连接状态枚举。** 区分「打开」「关闭」「认证中」等。**与 `client` 的实际状态不完全对应** —— 它是「对外报告用的简化状态」。

**`newSubsList(client)` 与 `newSubsDetailList(client)` 是两个订阅列举函数。** 前者只返回主题名（省带宽），后者返回完整 `SubDetail`（含队列名、sid、投递计数）。**两个粒度服务不同场景**：`connz` 用简版、`subsz` 用详版。

**`redactBearerJWT(userJWT)` 是脱敏函数。** 它把 JWT 的中间部分遮蔽，只留头尾。**注释级别的安全意识** —— 监控接口不能泄露凭证。

**监控走独立的 HTTP 端口，不走 NATS 协议。** `StartMonitoring` 起一个 HTTP server，提供 `/varz` / `/connz` / `/subsz` / `/routez` / `/gatewayz` / `/leafz` / `/jsz` 等端点。**独立端口的好处是「监控不占用消息通道」**，且可以用标准 HTTP 工具（curl、Prometheus）采集。

## 怎么实现的

**账户建立**：客户端 `CONNECT` 时带凭证（token / user-pass / NKey / JWT）→ 服务端验证 → 解析出「属于哪个账户」→ `client.acc = account` → 之后的订阅与发布都在该账户作用域内。

**订阅的主题 key 含账户维度。** `Sublist` 的 key 是「账户 + 主题」，不是裸主题。**这意味着「账户 A 订阅 foo」与「账户 B 订阅 foo」在树里是两个不同节点** —— 物理上共享树，逻辑上隔离。

**权限判定分三层**：账户级（这个账户能订阅/发布什么）、用户级（`permissions` 字段）、subject 级（`msgDeny`）。**`client.darray`（b02 篇提到）就是 subject 级拒绝列表的落地**。

**跨账户调用的路径**：账户 A 的客户端发 `req.to.service` → 服务端检查「该 subject 是否被 A 导入、被 B 导出」→ 若是，把消息投给 B 的订阅者，并把响应投回 A 的 reply subject。**这个「中转」由服务端完成，客户端无感**。

**导出/导入关系可以来自配置文件或 JWT。** 配置文件适合「静态部署」，JWT 适合「动态运营」。**`AddServiceImportWithClaim` 就是 JWT 路径的入口**。

**`Connz` 的实现要遍历全部连接并填 `ConnInfo`。** 万级连接时这是重操作，所以有分页（`Offset` / `Limit`）与 `Sort` 选项。**没有分页的监控接口在规模上会拖垮服务端**。

**`newSubsList` 返回的是「主题字符串数组」，不含队列名。** 队列名在 `SubDetail` 里。**这个区分很重要**：普通订阅与队列组订阅在监控里应能区分，但简版接口不体现。

**监控端点的输出是 JSON，字段名用 snake_case。** 如 `num_connections`、`server_id`。**这让「用 jq 处理」与「Prometheus exporter 采集」都很方便**。

**`ConnInfo` 里的 `rtt` 是「最近一次往返延迟」。** 它由心跳（PING/PONG，见 b02 篇）测得。**这是判断「连接是否健康」的关键指标** —— 比「是否断开」更早发现问题。

## 关键取舍

**源码事实：** `AddServiceExport` / `AddServiceExportWithResponse`（带 `ServiceRespType`）区分两种导出模式；`IsExportService` / `IsExportServiceTracking` 是查询接口；`AddServiceImportWithClaim` 支持 JWT 来源；`Connz` 含 `ID` / `Now` / `NumConns` / `Total` / `Offset` / `Limit` / `Conns`；`ConnzOptions.Sort` 注释明确 `Only the sort by connection ID (ByCid) is ascending, all others are descending`；`ConnInfo` 含 `rtt` / `in msgs` / `out bytes` / `subscriptions`；`newSubsList` 与 `newSubsDetailList` 两个粒度；`redactBearerJWT` 脱敏；监控走独立 HTTP 端口。

**架构推论：**

- **账户是「逻辑隔离」而非「进程隔离」，所以单进程可以服务多租户。** 隔离靠「主题 key 含账户维度 + 权限判定」实现。**代价是「隔离强度依赖实现正确性」** —— 一个 bug 可能让账户 A 读到 B 的数据。**硬隔离（独立进程）更安全但更贵**。
- **「双重同意」（导出 + 导入都要配置）是安全默认值。** 若只需单侧配置，任何账户都能「自己声明要读某账户的数据」。**双重同意把「授权」变成「双方共同决定」**。
- **JWT 承载导入导出关系，让「运营方无法伪造授权」。** 服务端只验签，不存储关系。**这是「去中心化身份」的核心价值** —— 但代价是「撤销授权需要等 JWT 过期或重新签发」。
- **`Connz` 的分页是规模化的必要条件。** 万级连接一次返回会「序列化几百 MB」。**所有「列表型监控接口」都必须分页**，否则会在故障时（连接数暴涨）拖垮服务端。
- **排序语义的「反直觉」必须文档化。** 「按 cid 升序、其它降序」是「列连接列表时最想看的排序不同」的实用选择，但不说清楚就会误用。**这类细节是最容易被忽略的文档债**。
- **监控走独立端口，让「消息通道」与「运维通道」分离。** 好处是「监控流量不占消息带宽」且「可用标准工具采集」。**代价是多一个端口要管理（防火墙、TLS）**。
- **`rtt` 是新督指标，比「连接是否活着」更早发现问题。** 网络劣化时连接还活着但 rtt 上升。**主核的客户端也有类似指标（`pg_stat_activity` 的 `state_change`），但 NATS 用心跳直接测 rtt 更精确**。

**而有一处主核明显更强：** 主核 `engine/db/` 的隔离是**数据库级 + 表级 + 行级**的三层权限，且有「超级用户」可跨库查询（`GRANT ... ON ALL DATABASES`）。NATS 的账户隔离是「全有或全无」—— 账户之间只能通过显式的服务导入/导出打通，**没有「跨账户查询」的概念**（那是「跨账户调用」）。**同一个「多租户隔离」的需求，主核靠「SQL 层的 GRANT/REVOKE」实现细粒度，NATS 靠「主题空间 + 服务边界」实现粗粒度。** 主核的细粒度更灵活（`GRANT SELECT (col1) ON t`），但也更复杂（权限检查在每个查询路径上）；NATS 的粗粒度更简单（一个 `IsExportService` 判定），但表达力有限。**这是「表达力」与「实现复杂度」的直接交换**。

## 源码落点

- `server/accounts.go` —— 账户与服务边界。`Account`（结构定义）、`AddServiceExport` / `AddServiceExportWithResponse`（导出，两种响应模式）、`addServiceExportWithAccountPos`（带账户位置的内部实现）、`IsExportService` / `IsExportServiceTracking`（查询）、`AddServiceImportWithClaim`（JWT 来源的导入）。
- `server/monitor.go` —— 监控接口。`Connz`（连接列表响应）、`ConnzOptions`（含 `Sort SortOpt` 与注释）、`ConnState`（连接状态枚举）、`ConnInfo`（单连接详情）、`newSubsList` / `newSubsDetailList`（两个订阅列举粒度）、`redactBearerJWT`（脱敏）、`(s *Server) Connz`（实现）。

## 参考

- [NATS 官方文档](https://docs.nats.io/)
- [NATS 账户与服务导入导出](https://docs.nats.io/running-a-nats-service/configuration/securing_nats/auth_intro/jwt)
- [NATS 监控端点](https://docs.nats.io/running-a-nats-service/nats_admin/monitoring)
- [NATS Server GitHub 仓库](https://github.com/nats-io/nats-server)

## 与主核 / AI 的关系

主核 `engine/db/` 与 NATS 的账户/监控代表两种「隔离与可观测」实现。对照两者，给 agent 五条工程启示：

1. **先问「隔离是逻辑还是物理」。** NATS 是逻辑隔离（同进程，靠账户维度），主核是「逻辑隔离 + 可选物理隔离（数据库实例）」。**逻辑隔离的强度完全依赖实现正确性**，任何越权 bug 都是数据泄露。
2. **「双重同意」是跨边界访问的正确默认。** 导出与导入都要配置。**主核的「跨库访问」若也要显式授权（而非默认允许），安全性会显著提高**。
3. **JWT 承载授权关系，让「运营方无法伪造」。** 这个模式在「服务端不信任配置管理员」的场景下特别有价值。**主核若做「外部授权」，同样可以考虑「签名凭证」而非「配置文件」**。
4. **列表型监控接口必须分页。** `Connz` 的 `Offset` / `Limit` 是必需而非优化。**故障时（连接暴涨）没有分页的监控会先崩**。
5. **脱敏要出现在监控路径上。** `redactBearerJWT` 只留头尾。**主核的 `pg_stat_activity.query` 同样会暴露敏感 SQL** —— 生产环境应有脱敏配置（如 `pg_stat_statements` 的 normalize）。
