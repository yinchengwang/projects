---
project: zookeeper
feature: acl-auth
title: ACL 校验与认证提供者
page_type: feature
schema_version: 1
refs:
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/ZooKeeperServer.java
    symbols: [checkACL, skipACL, processPacket]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/auth/ProviderRegistry.java
    symbols: [ProviderRegistry, getProvider, getServerProvider, initialize]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/auth/DigestAuthenticationProvider.java
    symbols: [generateDigest, handleAuthentication, getScheme, isValid]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/PrepRequestProcessor.java
    symbols: [fixupACL, getRecordForPath]
---
## 一句话职责

认证与授权是两条独立的链：认证（authentication）负责在连接建立时把客户端声明的身份转成一个或多个 `Id`（如 `digest:user:hash`），授权（authorization）负责在每次读写时拿这些 `Id` 去比对节点的 ACL 列表。这条链只回答「这个请求能不能做」，不管 watch 触发，也不管路径配额。

## 机制是什么

**ACL 是「scheme + id + perms」三元组的列表。** 一个 znode 的 ACL 是一个 `List<ACL>`，每个 `ACL` 含 `Id`（`scheme` 字符串加 `id` 字符串）与 `perms` 位掩码（`READ=1`、`WRITE=2`、`CREATE=4`、`DELETE=8`、`ADMIN=16`、`ALL=31`）。判定规则是**任一 ACL 条目匹配且包含所需权限位即通过**（逻辑或，不是与）。

**认证提供者是可插拔的，靠 `ProviderRegistry` 注册。** `ProviderRegistry.initialize()` 在服务启动时把 `AuthenticationProvider` 的实现按 scheme 名字注册进 map：内置的有 `digest`（`DigestAuthenticationProvider`，用户名密码哈希）、`ip`（`IPAuthenticationProvider`，按 IP 段匹配）、`world`（`WorldAuthenticationProvider`，对应 `world:anyone`）、`sasl`（`SASLAuthenticationProvider`，Kerberos）。`getProvider(scheme)` 返回客户端侧实现，`getServerProvider(scheme)` 返回服务端侧实现 —— **这两者可能不同**，因为握手流程不一样。

**`digest` 是默认也是最常用的 scheme。** `DigestAuthenticationProvider.generateDigest(idPassword)` 的算法是 `id:base64(sha1(id + ":" + password))`，`handleAuthentication` 校验客户端发来的 digest 是否与重算结果一致，`isValid` 检查 id 格式是否合法。**这个算法本身不加密传输** —— 安全性依赖 TLS 或 SASL，digest 只解决"服务端不存明文密码"。

**`ip` scheme 是按 CIDR 前缀匹配的。** 它把客户端 IP 与服务端注册的 `ip:<addr>/<bits>` 条目比对，支持 IPv4 与 IPv6。这是最弱的一种认证（IP 可伪造），但在内网隔离场景下够用。

**`world:anyone` 是"所有人"的通配。** 任何连接，包括未认证的，都自动拥有 `world:anyone` 这个 `Id`。它常被用于"公开可读"的节点。

**`super` 是绕过检查的后门。** 配置 `zookeeper.DigestAuthenticationProvider.superDigest` 后，用该 digest 认证的连接可以通过 `checkACL` 的所有检查（`ZooKeeperServer.checkACL` 里 `authInfo` 含 super 身份时直接返回 `true`）。这是运维应急通道，**不能当作普通权限使用**。

## 怎么实现的

**认证发生在连接建立或 `addAuthInfo` 请求时。** 客户端连上后可以发 `addAuthInfo(scheme, auth)`，服务端调对应 `AuthenticationProvider.handleAuthentication`，把生成的 `Id` 塞进该连接的 `authInfo: List<Id>`。**这一步失败不影响连接**，只是该 `Id` 不会被加入 —— 后续需要它的 ACL 检查就会失败。`ServerCnxn.getAuthInfo()` 返回这份列表，是后续所有 ACL 检查的输入。

**ACL 检查在 `PrepRequestProcessor` 里做，不在 `FinalRequestProcessor`。** 这是个重要设计：**ACL 在提案生成阶段就检查**，而不是等事务提交后再检查。原因是若在提交后才检查，一个未授权的事务已经进了日志、已经被复制到 follower，回滚代价极高；在 `PrepRequestProcessor` 里检查则连提案都不会生成。

**`ZooKeeperServer.checkACL(request, acl, perm, ...)` 是统一的判定入口。** 它先看 `skipACL`（`zookeeper.skipACL` 配置项，测试与非生产环境常用）；然后遍历节点的 ACL 列表，对每个 `ACL` 条目调对应 scheme 的 `matches` 判断；若命中且 `perms` 包含所需位则通过。**特殊路径**：节点的 ACL 为空时，用父节点的 ACL 或默认 ACL（`zookeeper.DEFAULT_ACL`）；`/zookeeper` 子树有硬编码的 ACL。

**`fixupACL` 处理"创建节点时 ACL 里的未认证 id"。** 客户端在 `create` 时可以带 `auth` scheme 的 ACL 条目（表示"用当前连接的认证身份"），`PrepRequestProcessor.fixupACL` 会把它展开成连接 `authInfo` 里的具体 `Id` 列表。**若展开后为空**（即客户端带了 `auth` 但没有任何已认证身份），直接抛 `InvalidACLException`。这个设计让客户端不必预先知道自己的 digest 字符串。

**`getRecordForPath` 是权限检查的前置查询。** 检查某个节点的 ACL 前必须先拿到它的 `ACL` 列表，`PrepRequestProcessor.getRecordForPath` 就是干这个的 —— 它从 `DataTree` 里取节点，若不存在则抛 `KeeperException.NoNodeException`。**注意它同时会检查该节点是否可读**（对于 `getACL` 这类操作），所以权限检查本身也是分层的。

**`processPacket` 是入口，但它只做粗筛。** `ZooKeeperServer.processPacket` 在拿到请求后先做一些基本检查（会话是否有效、是否正在关闭），然后把请求交给 `RequestProcessor` 链。**真正的 ACL 判定在链上的 `PrepRequestProcessor`** —— 这个分工让 `processPacket` 可以被不同服务端类型（单机 / 集群 leader / follower）复用。

**四字命令 `dump` 与 `srvr` 会输出 ACL 相关计数。** 但它们不输出具体 ACL 内容（安全考虑），要看具体 ACL 必须用 `getACL` API 或 `zkCli.sh` 的 `getAcl` 命令。

## 关键取舍

**源码事实：** `ACL` 是 `Id` 加 `perms` 位掩码（`READ`/`WRITE`/`CREATE`/`DELETE`/`ADMIN`，`ALL=31`），判定为"任一匹配且含所需位"即通过；`ProviderRegistry.initialize` 按 scheme 注册 `digest` / `ip` / `world` / `sasl` 四种内置 provider，`getProvider` 与 `getServerProvider` 分别返回客户端侧与服务端侧实现；`DigestAuthenticationProvider.generateDigest` 用 `id:base64(sha1(id + ":" + password))`；`checkACL` 先看 `skipACL`，再逐条比对；`fixupACL` 把 `auth` scheme 展开成连接 `authInfo`；ACL 检查在 `PrepRequestProcessor` 而非 `FinalRequestProcessor`；`super` digest 可绕过全部检查。

**架构推论：**

- **"任一匹配即通过"是可用性优先于最小权限的选择。** 若改为"全部匹配"，则给一个节点加一条新 ACL 就会收窄访问，加多条 ACL 的语义变成交集 —— 这与大多数用户直觉相反。选择"或"语义的代价是：**ACL 列表越长，权限越宽**，与"权限列表越长越严"的常见直觉相反，容易误配。
- **ACL 检查放在提案生成阶段是正确性的必要条件，也是性能的必要条件。** 若放到提交后，未授权事务已经进日志、已复制到 follower，回滚要写补偿事务；放在提案前，连日志都不写。代价是 `PrepRequestProcessor` 必须能读到当前节点的 ACL —— 这要求它在内存里有完整的 `DataTree` 视图，因此 `PrepRequestProcessor` 只能跑在 leader 上（follower 上的 `PrepRequestProcessor` 是空实现）。
- **`digest` 方案把"不存明文"与"不泄密"分开了。** `sha1` 哈希保证服务端存储安全，但**传输仍是明文**（除非开 TLS 或 SASL）。这个分层是合理的：认证机制解决"服务端信任什么"，传输加密解决"链路上谁能看见"。混在一起谈会导致"用了 digest 就安全"的误解。
- **`super` digest 是必要的，也是危险的。** 任何分布式系统都需要应急通道（否则 ACL 配错就永久锁死），但 `super` 一旦泄漏就等于全库权限。实践中必须：不写进配置文件模板、不通过环境变量传递、只在应急时临时启用。**这个取舍在代码里没有任何保护机制** —— 它完全依赖运维纪律。
- **`fixupACL` 的存在说明"客户端不该知道自己的身份表示"。** 客户端带 `auth` scheme 让服务端来展开，本质是把 id 格式（`digest:user:base64hash`）的知识封装在服务端。这让客户端可以在认证方式变更时不用改代码，代价是服务端必须维护"连接 → 已认证 id 列表"的映射。
- **`ip` scheme 的安全性完全依赖网络层。** 它在应用层做"这个 IP 是不是在网段内"的判断，但 IP 本身可伪造（除非网络层有反欺骗）。把它当作"认证"而非"粗筛"是常见的误用。

**而有一处主核明显更强：** 主核 `engine/db/` 的权限模型（若存在）与 catalog 在同一套结构里：`pg_proc.procost`、`pg_class.relacl` 这类元数据就是数据页的一部分，权限判定与 catalog 查询走同一套缓冲池与同一套 MVCC 可见性 —— **不存在"权限元数据与实际数据不一致"的窗口**，因为它们在同一个事务里改。ZooKeeper 的 ACL 存在 `DataNode.stat` 里、认证身份存在 `ServerCnxn.authInfo` 里、provider 注册在 `ProviderRegistry` 的静态 map 里、super 走配置项 —— **四处来源，任一处变更都需要重启或特殊流程才能生效**（改 `skipACL` 要重启、换 provider 要重新 `initialize`）。主核的 ACL 因为在 catalog 里，`GRANT` / `REVOKE` 是普通事务，立即对后续查询生效且自动复制到备机。这是"把权限当数据"与"把权限当配置"的根本差异。

## 源码落点

- `zookeeper-server/src/main/java/org/apache/zookeeper/server/ZooKeeperServer.java` —— `checkACL`（统一判定入口，先看 `skipACL`）、`skipACL`（配置开关字段）、`processPacket`（请求粗筛与分发）。
- `zookeeper-server/src/main/java/org/apache/zookeeper/server/auth/ProviderRegistry.java` —— `initialize`（注册内置 provider）、`getProvider`（客户端侧）、`getServerProvider`（服务端侧）。
- `zookeeper-server/src/main/java/org/apache/zookeeper/server/auth/DigestAuthenticationProvider.java` —— `generateDigest`（`id:base64(sha1(id:password))`）、`handleAuthentication`（服务端校验收到的 digest）、`getScheme`（返回 `digest`）、`isValid`（id 格式校验）。
- `zookeeper-server/src/main/java/org/apache/zookeeper/server/PrepRequestProcessor.java` —— `fixupACL`（展开 `auth` scheme）、`getRecordForPath`（取节点并做前置校验）。ACL 检查发生在这一层，因为它在提案生成之前。
- 相关但未单列的类：`zookeeper-server/src/main/java/org/apache/zookeeper/server/auth/` 下的 `IPAuthenticationProvider.java`（`ip` scheme）、`WorldAuthenticationProvider.java`（`world:anyone`）、`SASLAuthenticationProvider.java`（Kerberos）；`zookeeper-jute/src/main/java/org/apache/zookeeper/data/ACL.java`（`ACL` 与 `Id` 的数据结构定义）。

## 参考

- [Apache ZooKeeper 官方文档](https://zookeeper.apache.org/doc/current/)
- [ZooKeeper Programmer's Guide（ACL 与认证）](https://zookeeper.apache.org/doc/current/zookeeperProgrammers.html)
- [Apache ZooKeeper GitHub 仓库](https://github.com/apache/zookeeper)
- [ZooKeeper 权限模型：scheme 与 perms](https://zookeeper.apache.org/doc/current/zookeeperProgrammers.html#sc_ZooKeeperAccessControl)

## 与主核 / AI 的关系

主核 `engine/db/` 与 ZooKeeper 的 ACL 系统代表两种「权限元数据放在哪」的实现哲学。对照两者，给 agent 四条工程启示：

1. **先问「权限元数据是数据还是配置」，再谈其它。** ZooKeeper 的 ACL 在 `DataNode.stat` 里（是数据），但认证 provider 与 `skipACL` 是配置（要重启生效）；主核的权限在 catalog 里（是数据，可事务化）。**混合模型最危险** —— 用户以为改了立即生效，实际有一半要重启。设计时要么全做成数据，要么明确文档化哪些是配置。
2. **检查时机决定回滚成本。** ACL 检查放在提案生成前，未授权请求连日志都不写；放在提交后，回滚要写补偿事务且已复制到 follower。**任何"先执行后校验"的设计都要能回答"错了怎么回滚"**。
3. **"任一匹配即通过"这类语义必须写进文档显著位置。** ACL 列表越长权限越宽，这与大多数人的直觉相反，是最容易误配的地方。主核若有类似的"或"语义（如 `pg_hba.conf` 的匹配规则），同样需要在文档与报错信息里反复强调。
4. **应急后门（`super`）必须默认关闭且不留痕。** `superDigest` 一旦写入配置文件就是长期风险。主核若有类似的 break-glass 机制（如 `single_user_mode`），应设计成"必须显式参数 + 启动即告警"，而不是"配了就一直有效"。
