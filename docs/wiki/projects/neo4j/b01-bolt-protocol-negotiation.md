---
project: neo4j
feature: bolt-protocol-negotiation
title: Bolt 协议版本协商与处理器注册
page_type: feature
schema_version: 1
refs:
  - path: community/bolt/src/main/java/org/neo4j/bolt/protocol/BoltProtocolRegistry.java
    symbols: [BoltProtocolRegistry, ProtocolVersion, versionsAvailable, getLatest]
  - path: community/bolt/src/main/java/org/neo4j/bolt/protocol/DefaultBoltProtocolRegistry.java
    symbols: [DefaultBoltProtocolRegistry, register, builder]
  - path: community/bolt/src/main/java/org/neo4j/bolt/protocol/v43/BoltProtocolV43.java
    symbols: [BoltProtocolV43, VERSION, getInstance, features]
  - path: community/bolt/src/main/java/org/neo4j/bolt/protocol/common/connector/netty/SocketNettyConnector.java
    symbols: [SocketNettyConnector, channelType, configureServer, ConnectorOption]
---
## 一句话职责

在客户端握手时把协商出的 Bolt 版本映射到服务器上已注册的 `BoltProtocol` 处理器，并在 Netty 连接器上完成端口绑定与 TCP 选项配置。

## 机制是什么

Bolt 是 Neo4j 的二进制客户端协议，按版本演进。`BoltProtocolRegistry` 是一个接口，Javadoc 写明它 `Represents a component that instantiates Bolt protocol handlers`。核心方法是 `Optional<BoltProtocol> get(ProtocolVersion protocolVersion)`——注释说 `When no protocol definition for the desired version is registered, null is returned instead`，也就是说，**版本未命中不是异常，而是返回空 Optional，让调用方决定降级还是拒绝**。

除此之外接口还暴露 `List<ProtocolVersion> versionsAvailable()` 与 `Optional<BoltProtocol> getLatest()`。前者给路由层报告服务器能力，后者给新客户端默认选择最新协议。接口内嵌 `Builder`，提供 `register(BoltProtocol)` 与 `build()`；`builder()` 静态方法委托给 `DefaultBoltProtocolRegistry.builder()`——**接口持有工厂入口，但实现细节藏在默认实现里**。

`DefaultBoltProtocolRegistry` 用 `List<BoltProtocol>` 保存所有已注册协议，构造时流处理算出 `latest = protocols.stream().max(Comparator.comparing(BoltProtocol::version)).orElse(null)`。`get(ProtocolVersion)` 的匹配逻辑是 `filter(protocol -> protocolVersion.matches(protocol.version())).max(Comparator.comparing(BoltProtocol::version))`——**如果对端给出的版本能匹配多个注册项，取最高的那个**。这里的 `matches` 而不是 `equals`，意味着版本匹配支持范围语义（例如 4.x 系列可以匹配 4.3 与 4.4）。

`Builder.register` 有一行关键注释：`remove any clashing definitions in order to permit overriding of protocol specifications`。它先 `this.protocols.removeIf(registered -> registered.version().matches(protocol.version()))`，再 `add(protocol)`。**同版本重复注册是覆盖而非报错**，这让测试与插件可以替换协议实现。

`BoltProtocolV43` 是具体版本处理器：`extends BoltProtocolV42`，持有静态单例 `INSTANCE`，`public static final ProtocolVersion VERSION = new ProtocolVersion(4, 3)`。`version()` 返回 VERSION，`features()` 返回 `Collections.emptySet()`。它重写 `createRequestMessageRegistry()` 注册 `LegacyRouteMessageDecoder`，重写 `createResponseMessageRegistry()` 把 `FailureMessageEncoder` 换成 `FailureMessageEncoderV40`。**协议差异被表达为「注册表的增量修改」，而不是复制整个处理器**。

`SocketNettyConnector` 是承载这些协议的传输层：构造参数里包含 `BoltProtocolRegistry`、`ConnectorTransport`、`EventLoopGroup bossGroup/workerGroup`。`channelType()` 返回 `transport.serverSocketChannelType()`，`configureServer(bootstrap)` 设置 `ChannelOption.SO_KEEPALIVE`，并在平台支持时设置 TCP_FAST_OPEN。**协议栈与传输栈在这里交汇：连接器持有协议注册表，但只负责字节通道，不解释消息语义**。

## 怎么实现的

握手到会话建立有四个阶段。第一，`SocketNettyConnector` 启动时通过 `channelType()` 决定使用哪种 `ServerChannel`，`configureServer()` 配置 TCP 选项。`onChannelBound(channel)` 调用 `registerChannel()`，把 `(connectorType, InetSocketAddress)` 注册进 `ConnectorPortRegister`，关闭时 `deregister()`——**端口注册与连接器生命周期绑定**，便于路由层发现。

第二，客户端发起 Bolt 握手，携带版本协商信息。`BoltProtocolRegistry.get(ProtocolVersion)` 按 `matches` 过滤并取最高版本；未命中返回空 Optional。若客户端声明支持 4.x，而服务器注册了 4.2 与 4.3，`get` 会选出 4.3。

第三，选中的 `BoltProtocolV43` 由 `getInstance()` 返回——它是无状态单例，具体消息处理逻辑在 `createRequestMessageRegistry()` 与 `createResponseMessageRegistry()` 构造的 `StructRegistry` 中。V4.3 相对 V4.2 只增加 `LegacyRouteMessageDecoder` 并替换失败消息编码器。**继承 + 注册表增量修改让版本演进成本降到最低**。

第四，协议处理器挂到 Netty channel pipeline 上，后续 PackStream 编解码、分块帧、消息流都在这个 pipeline 中完成。

`DefaultBoltProtocolRegistry` 的构造用 `List.copyOf(this.protocols)` 生成不可变列表，`builderOf()` 返回以现有协议为初值的 Builder。**注册表一旦 build 就不可变，变更只能通过派生 Builder 完成**——这与 `LogicalPlanningContext` 的不可变策略一致。

## 关键取舍

**源码事实：** `BoltProtocolRegistry.get` 返回 `Optional<BoltProtocol>`，注释说明未注册时返回空；`DefaultBoltProtocolRegistry` 构造时用 `max(Comparator.comparing(BoltProtocol::version))` 计算 latest，`register` 先 `removeIf(...matches...)` 再 `add`。`BoltProtocolV43 extends BoltProtocolV42`，`VERSION = new ProtocolVersion(4, 3)`，通过重写两个 `create...Registry()` 实现增量差异。`SocketNettyConnector.configureServer` 设置 `SO_KEEPALIVE` 与可选的 `TCP_FAST_OPEN`。

**架构推论：** 「版本未命中返回空而非抛异常」让客户端能自行决定降级策略——**协商失败是正常控制流，不是错误**。

**架构推论：** 「matches 范围匹配 + 取最高版本」兼容了一组协议版本共存的场景——**版本协商是集合查找，不是单点比较**。

**架构推论：** 「注册覆盖而非报错」让测试与插件可替换实现——**可扩展性来自容忍重复注册**。

**架构推论：** 「协议版本用继承 + 注册表增量表达」把版本差异压缩到最小表面积——**新增版本不应复制旧版本代码**。

**而有一处主核明显更强：** 主核 `engine/db/` 的 `sdk/` 用单一版本化协议头与显式能力位，协议解析与执行在同进程内直连；Neo4j 的 Bolt 版本协商跨 Netty pipeline、协议注册表、消息编解码三层，状态分散。**对 agent 工程而言，「协议能力位与执行入口同源」比「版本匹配后再拼装处理器」更不易错配**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `community/bolt/.../protocol/BoltProtocolRegistry.java` | `BoltProtocolRegistry` | 协议注册表接口与版本查找 |
| `community/bolt/.../protocol/DefaultBoltProtocolRegistry.java` | `DefaultBoltProtocolRegistry` | 默认实现，覆盖式注册与最高版本选择 |
| `community/bolt/.../protocol/v43/BoltProtocolV43.java` | `BoltProtocolV43` | V4.3 处理器，继承 V4.2 增量修改 |
| `community/bolt/.../connector/netty/SocketNettyConnector.java` | `SocketNettyConnector` | Netty 传输层与端口注册 |

## 参考

- [Neo4j Bolt 协议文档](https://neo4j.com/docs/bolt/current/bolt/)
- [Neo4j 源码：bolt 模块](https://github.com/neo4j/neo4j/tree/2026.10/community/bolt)
- [Netty 官方文档：ChannelPipeline](https://netty.io/wiki/user-guide-for-4.x.html)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 `spi/` 与 `sdk/`，Bolt 协议协商给 agent 工程五条启示。

**「版本未命中返回空」对应主核的公开错误码映射。** 主核把内部 `E_*` 映射成 `DB_E_*`，让调用方决定如何处理；Neo4j 的 `get()` 返回空 Optional 而非抛异常。**agent 调用外部工具时，也应把「能力不支持」作为可恢复结果返回，而不是硬失败。**

**「范围匹配取最高版本」对应主核的模态能力注册。** 主核 `spi/` 用能力位表达数据库支持的操作；Neo4j 的 `ProtocolVersion.matches()` 允许一组版本共存。**agent 的工具描述也要支持「能力范围」而非精确版本字符串。**

**「注册覆盖而非报错」对应主核的 SPI 实现替换。** 主核在 `storage_am.h` / `index_am.h` 上允许同一接口的不同实现；Neo4j 的 `Builder.register` 移除同版本旧定义。**agent 的工具注册表也应允许后注册覆盖先注册，便于热更新。**

**「继承 + 增量注册表」对应主核的分层纪律。** 主核 L4 模态层不互相 include，靠 SPI 薄接口；Neo4j 的 V4.3 只改两处注册表。**agent 新增工具版本时，应只描述差异，而非复制整套定义。**

**主核更强的一点：** 主核的协议解析与执行在同进程直连，能力位与执行入口同源；Neo4j 的 Bolt 版本选好后还需跨 Netty pipeline 拼装消息处理器。**agent 应让「能力声明」与「实际可执行入口」绑定在同一对象上，避免声明支持但执行时找不到实现。**
