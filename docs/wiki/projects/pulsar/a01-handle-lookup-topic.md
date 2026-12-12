---
project: pulsar
feature: handle-lookup-topic
title: handleLookup 的 topic 查找响应
page_type: feature
schema_version: 2
refs:
  - path: pulsar-broker/src/main/java/org/apache/pulsar/broker/service/ServerCnx.java
    symbols: [handleLookup, authorizeTopicLookup, validateTopicName, isTopicOperationAllowed]
  - path: pulsar-broker/src/main/java/org/apache/pulsar/broker/lookup/TopicLookupBase.java
    symbols: [lookupTopicWithoutAuthorizationAsync, validateAndLookupTopicAsync, lookupErrorResponse, shouldRedirectThroughServiceUrl]
  - path: pulsar-broker/src/main/java/org/apache/pulsar/broker/lookup/LookupResult.java
    symbols: [LookupResult, isRedirect, isAuthoritativeRedirect, toLookupRedirectUri]
  - path: pulsar-broker/src/main/java/org/apache/pulsar/broker/namespace/NamespaceService.java
    symbols: [getBrokerServiceUrlAsync, findBrokerServiceUrl, resolveBrokerServiceLookupResult]
  - path: pulsar-common/src/main/java/org/apache/pulsar/common/protocol/Commands.java
    symbols: [newLookupResponse, newLookupErrorResponse]
  - path: pulsar-common/src/main/proto/PulsarApi.proto
    symbols: [CommandLookupTopic, CommandLookupTopicResponse, LookupType]
---

# handleLookup 的 topic 查找响应

## 先讲个场景

你写了一个 Pulsar 客户端，连接串只有 `pulsar://broker-a:6650`。生产者创建成功、消息也能发出去，某天集群从三台扩到五台，你什么都没改，客户端却仍然只连 `broker-a`。你换个角度看日志，才发现客户端背后有一轮你从没写过的往返：它先问 `broker-a`「`persistent://public/default/orders` 这个 topic 归谁」，`broker-a` 回了一个**别的地址** `broker-c:6650`，客户端于是把这条连接收起来，另开一条连到 `broker-c`，再问一次，这次拿到「就是我」，才开始建 producer。

这就是 lookup。它是 Pulsar 客户端做的**第一次**网络往返，也是唯一一次「你给的地址」和「真正干活的地址」可以不一样的往返。想看清它，脑子里自然冒出一串问题：`broker-a` 凭什么知道 topic 归 `broker-c`？它为什么不直接把请求转给 `broker-c`，而要让客户端自己重连？如果 `broker-a` 自己就是 owner，它回的那个「是我」长什么样，客户端凭什么相信？如果这个 topic 不存在、或者你压根没有读它的权限，`broker-a` 会回什么——是「查不到」还是「不告诉你」？再有，为什么回包里除了地址还有一个 `authoritative` 布尔值，客户端拿它干什么？

这些问题的答案集中在两个函数里：`ServerCnx.handleLookup` 负责**协议层**的三件事（校验、限流、鉴权），`TopicLookupBase` 里的 `lookupTopicWithoutAuthorizationAsync` 与 `validateAndLookupTopicAsync` 负责**拓扑层**的那一件事（这个 topic 的 bundle 现在归谁）。两者串起来，产出的是一个 `CommandLookupTopicResponse`：要么是 `Connect` 加一个 broker 地址，要么是 `Redirect` 加一个**另一个 broker** 的地址，要么是 `Failed` 加一个错误码。看懂这三种回包各自的触发条件，你就看懂了 Pulsar 的「客户端驱动的重定向」这套设计为什么能撑住 broker 的任意扩缩容。

## 一句话职责

`handleLookup` 是二进制协议里 `CommandLookupTopic` 的唯一入口：它先 `checkArgument(state == State.Connected)` 确认连接已握手，解析 topic 名（非法则回 `InvalidTopicName`），检查 broker 是否在运行（否则 `ServiceNotReady`），从 `BrokerService` 的 `lookupRequestSemaphore` 抢一个许可（抢不到回 `TooManyRequests`），再按 `TopicOperation.LOOKUP` 做鉴权（拒绝回 `AuthorizationError`，且**先鉴权再查拓扑**），通过后调 `validateAndLookupTopicAsync` 解析 bundle 归属，把结果序列化成 `LookupType.Connect` 或 `LookupType.Redirect` 的 `CommandLookupTopicResponse` 写回连接，最后在 `whenComplete` 里归还许可。

## 机制是什么

### 它解决什么

一，**把「客户端连谁」和「topic 归谁」解耦**。客户端只被配置了一个（或一组）入口地址，而 topic 的归属会随扩缩容迁移。如果客户端必须预先知道归属，那每次迁移都要改客户端配置。lookup 把这件事变成一次运行时查询：入口地址只负责回答，不负责转发，所以入口可以是任意一台 broker、也可以是 proxy。

二，**让归属判断集中在一个有权威的地方**。topic 被切进 namespace bundle，bundle 的归属记录在元数据里（老路径是 ownership cache，新路径是 extensible load manager 的 service unit state channel）。`NamespaceService.getBrokerServiceUrlAsync` 是这段逻辑的唯一出口，`handleLookup` 只消费它的 `Optional<LookupResult>`，自己不碰元数据。所以「谁是 owner」这个不变量的维护点只有一个。

三，**用限流保护元数据存储**。lookup 是客户端最先打过来的一批请求，一个刚重启的客户端池可能在几百毫秒里发上千次 lookup。`lookupRequestSemaphore` 的许可数来自 `maxConcurrentLookupRequest`，抢不到就直接回 `TooManyRequests`，让客户端退避重试——而不是让这些请求灌进元数据存储。

### 它不解决什么

- **不做转发**。`handleLookup` 从不把请求代发给真正的 owner。它只回一个地址，由客户端重连。这一点决定了 broker 之间在数据面不需要 lookup 相关的 RPC。
- **不保证返回的地址立刻可用**。归属可能在你收到响应后的一瞬间被重新分配（owner 挂了、bundle 被 unload）。`authoritative` 标志只是「我这个回答有多可信」的提示，不是租约。
- **不做 topic 的加载**。二进制路径把 `loadTopicsInBundle(true)` 传给 `LookupOptions`，但那只在**本机成为 owner** 时触发 `loadNamespaceTopics`；redirect 到别的 broker 时本机什么都不加载。
- **不缓存结论给客户端**。响应里没有 TTL。客户端把地址记在内存里，一旦连接失败才回头再查。

### 上下游是谁

- **上游**：`PulsarDecoder` 在 `messageReceived` 里按 `BaseCommand.Type` 分派，`case LOOKUP` 先 `checkArgument(cmd.hasLookupTopic())` 再调 `handleLookup(cmd.getLookupTopic())`；基类里这个方法只是 `throw new UnsupportedOperationException()`，真正实现由 `ServerCnx` 的 `@Override` 提供。请求里可能带着 proxy 注入的 `original_principal` / `original_auth_data`，所以鉴权时 `isTopicOperationAllowed` 同时用 `originalPrincipal` 与 `authRole` 两个身份字段。
- **下游**：`TopicLookupBase.validateAndLookupTopicAsync` → `PulsarWebResource.checkLocalOrGetPeerReplicationCluster`（跨集群复制时的重定向）→ `NamespaceService.getBrokerServiceUrlAsync` → `findBrokerServiceUrl` 或 extensible load manager 的 `findBrokerServiceUrl` → 最终落到 `resolveBrokerServiceLookupResult`（已归属）或 `acquireOwnershipOrRedirect`（未归属，需要选一个 broker）。
- **邻居**：HTTP 的 `/lookup/v2/topic/...` 走的是同一个 `TopicLookupBase`，但入口是 `internalLookupTopicAsync`，重定向用 HTTP 307；二进制路径用 `LookupType.Redirect`。两条入口共享「解析归属」的代码，不共享「怎么把重定向告诉客户端」的代码。

<figure class="wiki-viz" data-viz="pulsar-lookup-roundtrip" data-kind="sequence-diagram" data-title="CommandLookupTopic 到 LookupResponse 的一次往返：先鉴权、再解析 bundle 归属、最后才回地址"></figure>

## 数据结构长什么样

### 请求：CommandLookupTopic 的八个字段

请求体在 `PulsarApi.proto` 里定义，字段号就是协议兼容性的全部：

| 字段 | 号 | 类型 | 语义 |
|---|---|---|---|
| `topic` | 1 | 必填 string | 完整 topic 名，如 `persistent://public/default/orders` |
| `request_id` | 2 | 必填 uint64 | 客户端生成，响应必须原样带回 |
| `authoritative` | 3 | 可选 bool，默认 `false` | 「我这次请求是否已经由权威方指路」 |
| `original_principal` | 4 | 可选 string | proxy 代转时保存的原始身份 |
| `original_auth_data` | 5 | 可选 string | 原始认证数据 |
| `original_auth_method` | 6 | 可选 string | 原始认证方式 |
| `advertised_listener_name` | 7 | 可选 string | 客户端想要的 listener 名（多网卡/多协议场景） |
| `properties` | 8 | repeated KeyValue | 透传给 lookup 的键值对 |

`authoritative` 是这里面最容易被误读的一个。它不是「请给我权威答案」的请求，而是**客户端在重定向链上的接力棒**：客户端收到 `Redirect` 之后，会把响应里的 `authoritative` 原样塞进下一次请求。所以服务端读到的这个值，描述的是「上一跳为什么让我来找你」，而不是「我这次想要什么」。

`advertised_listener_name` 为空时，`handleLookup` 用连接自己的 `listenerName`。这个字段不是从 `CommandConnect` 里读的，而是 `ServerCnx` 构造时就由 `PulsarService` 按「这条 Channel 绑在哪个 listener 上」传进来的（构造函数第二个参数）。所以一条连接天然知道自己在服务哪个 listener，请求里那个字段只是给「客户端想换 listener」留的口子。

### 响应：三态与十个字段

响应是 `CommandLookupTopicResponse`，`LookupType` 只有三个值，枚举的**数字**比名字更重要（`Redirect = 0`、`Connect = 1`、`Failed = 2`，其中 `Redirect` 是默认值）：

| 字段 | 号 | 什么时候有值 |
|---|---|---|
| `brokerServiceUrl` | 1 | Connect 与 Redirect 都有；Failed 时没有 |
| `brokerServiceUrlTls` | 2 | 同上，TLS 地址 |
| `response` | 3 | 必填，三态之一 |
| `request_id` | 4 | 必填，回显请求里的值 |
| `authoritative` | 5 | Connect 恒为 `true`；Redirect 取 `LookupResult.isAuthoritativeRedirect()` |
| `error` | 6 | 只有 Failed 有 |
| `message` | 7 | 只有 Failed 有，人读的字符串 |
| `proxy_through_service_url` | 8 | 只有 Connect 可能为 `true` |

`Commands.newLookupResponse` 的签名把这些字段的**必填/可选**编码进了参数顺序：`(brokerServiceUrl, brokerServiceUrlTls, authoritative, lookupType, requestId, proxyThroughServiceUrl)`。两个 URL 为 `null` 时**不写字段**（protobuf 的 optional），所以 Failed 包里的 URL 是「字段不存在」而不是「空字符串」——客户端解析时 `hasBrokerServiceUrl()` 为 false。

`error` 是 `ServerError` 枚举，这条链上会出现的只有六个：`InvalidTopicName`（topic 名非法，或 scalable topic 被禁用时由 `isScalableTopicDisabled` 复用同一个码）、`ServiceNotReady`、`TooManyRequests`、`AuthorizationError`、`TopicNotFound`、`MetadataError`。写错一个枚举值，客户端的行为就完全不同：`TopicNotFound` 会被某些客户端当成「可以自动建 topic」，`ServiceNotReady` 则一定触发重新 lookup。顺带一句：`NotAllowedError` 不在二进制 lookup 这条路上——它属于 `handleCommandScalableTopicLookup` 那个独立命令。

### LookupResult：地址之外的三个布尔/字符串

`LookupResult` 是 broker 内部对象，不进协议，但它是「响应怎么填」的唯一依据：

| 成员 | 类型 | 作用 |
|---|---|---|
| `type` | `Type`（`BrokerUrl` / `RedirectUrl` / `LoadManagerMigrationUrl`） | 决定回 `Connect` 还是 `Redirect` |
| `authoritativeRedirect` | boolean | 填进响应的 `authoritative` |
| `brokerServiceListenerName` | String | 命中 advertised listener 时记下名字 |
| `webServiceListenerName` | String | HTTP 重定向用的 listener 名 |
| `lookupData` | `LookupData` | 真正进包的四个 URL 加 `brokerId` |

`LookupData` 里 `brokerId`、`brokerUrl`、`brokerUrlTls`、`httpUrl`、`httpUrlTls` 五个字段，构造器还会把 `brokerUrl` 复制进 `nativeUrl`（老客户端仍在读这个字段名）。`isRedirect()` 的实现是 `type == RedirectUrl || type == LoadManagerMigrationUrl`——注意 `LoadManagerMigrationUrl` 也算 redirect，所以「因为 load manager 正在升级所以要换一台」和「这台不是 owner」在协议层是同一个回包形态，区别只在 `authoritativeRedirect`。

<figure class="wiki-viz" data-viz="pulsar-lookup-response-layout" data-kind="struct-layout" data-title="LookupResponse 的字段与三态：哪些字段在 Connect 里有值、哪些只在 Failed 里出现"></figure>

## 怎么实现的

### 第一步：入口先做三件与拓扑无关的事

```java
checkArgument(state == State.Connected);
final long requestId = lookup.getRequestId();
final boolean authoritative = lookup.isAuthoritative();
final String advertisedListenerName =
        lookup.hasAdvertisedListenerName() && StringUtils.isNotBlank(lookup.getAdvertisedListenerName())
                ? lookup.getAdvertisedListenerName() : this.listenerName;
```

`checkArgument` 抛 `IllegalArgumentException`，由 `exceptionCaught` 把连接打成 `State.Failed` 并关闭。也就是说「没握手就发 lookup」不是一个可回复的业务错误，而是协议违规，连接直接废掉。

接着 `validateTopicName` 用 `TopicName.get(topic)` 解析，并在 scalable topic 被禁用时把 `isScalable()` / `isSegment()` 的域名当成非法名。解析失败时它区分命令类型，给 lookup 回的是 `newLookupErrorResponse(ServerError.InvalidTopicName, ...)`；其他命令各有各的错误包。这条分支的返回值是 `null`，`handleLookup` 见到 `null` 直接 `return`，因为**响应已经在 `validateTopicName` 里写出去了**。

### 第二步：活着吗，扛得住吗

```java
if (!this.service.getPulsar().isRunning()) {
    writeAndFlush(newLookupErrorResponse(ServerError.ServiceNotReady,
            "Failed due to pulsar service is not ready", requestId));
    return;
}
final Semaphore lookupSemaphore = service.getLookupRequestSemaphore();
if (!lookupSemaphore.tryAcquire()) {
    writeAndFlush(newLookupErrorResponse(ServerError.TooManyRequests,
            "Failed due to too many pending lookup requests", requestId));
    return;
}
```

`tryAcquire()` 而不是 `acquire()`：宁可立刻拒绝也不要让 Netty 的事件循环线程阻塞。许可在 `whenComplete` 的 `finally` 里归还，所以无论后续是成功、失败还是抛异常，许可都不会泄漏。这个 semaphore 由 `BrokerService` 持有，`maxConcurrentLookupRequest` 变更时整个 `Semaphore` 被替换（`lookupRequestSemaphore.set(...)`），正在跑的请求归还的是旧对象上的许可——不会错，因为每个请求捕获的是自己那一份引用。

### 第三步：先鉴权，再查拓扑

```java
authorizeTopicLookup(topicName, requestId)
        .thenCompose(failureResponse -> failureResponse != null
                ? CompletableFuture.completedFuture(failureResponse)
                : lookupTopicWithoutAuthorizationAsync(service.pulsar(), topicName, authoritative, requestId,
                        advertisedListenerName, properties))
```

`authorizeTopicLookup` 的三条出口很明确：`supplySafely` 捕获异常 → `AuthorizationError` 加 "Exception occurred while trying to authorize lookup"；`allowed == false` → `AuthorizationError` 加 "Client is not authorized to Lookup"；否则返回 `null` 表示放行。`isTopicOperationAllowed` 在 `service.isAuthorizationEnabled()` 为 false 时直接 `completedFuture(true)`，所以未开鉴权的集群这一跳是零成本的。

顺序在这里是语义，不是风格：**鉴权在解析 bundle 归属之前**。如果反过来，一个无权限的角色只要观察「回的是 `Redirect` 还是 `TopicNotFound`」就能推断出这个 topic 存不存在、归谁管——那是一处信息泄漏。

### 第四步：跨集群复制先短路

`validateAndLookupTopicAsync` 第一步不是查归属，而是查这个 namespace 是否归本集群管：

```java
return FutureUtil.supplySafely(() -> checkLocalOrGetPeerReplicationCluster(pulsarService,
                topicName.getNamespaceObject(), SystemTopicNames.isSystemTopic(topicName))
        .thenApply(peerClusterData -> {
            if (peerClusterData == null) { return null; }
            if (StringUtils.isBlank(peerClusterData.getBrokerServiceUrl())
                    && StringUtils.isBlank(peerClusterData.getBrokerServiceUrlTls())) {
                return newLookupErrorResponse(ServerError.MetadataError,
                        "Redirected cluster's brokerService url is not configured", requestId);
            }
            return newLookupResponse(peerClusterData.getBrokerServiceUrl(),
                    peerClusterData.getBrokerServiceUrlTls(), true, LookupType.Redirect, requestId, false);
        })
```

返回非 `null` 就立刻回包，`authoritative` 硬编码为 `true`——跨集群的指路被认为是权威的，客户端拿到的地址是**对端集群的 broker**。这里的 `exceptionally` 把 `RestException` 的 404 映射成 `TopicNotFound`，其余映射成 `MetadataError`，所以「namespace 被删了」和「元数据读失败」在客户端看来是不同的错误码。

### 第五步：查归属，然后二分

```java
LookupOptions options = LookupOptions.builder()
        .authoritative(authoritative)
        .advertisedListenerName(advertisedListenerName)
        .loadTopicsInBundle(true)
        .properties(properties)
        .build();
return pulsarService.getNamespaceService().getBrokerServiceUrlAsync(topicName, options)
        .thenApply(optLookupResult -> {
            if (optLookupResult.isEmpty()) {
                return newLookupErrorResponse(ServerError.ServiceNotReady,
                        "No broker was available to own " + topicName, requestId);
            }
            LookupResult lookupResult = optLookupResult.get();
            LookupData lookupData = lookupResult.getLookupData();
            printWarnLogIfLookupResUnexpected(topicName, lookupData, options, pulsarService);
            if (lookupResult.isRedirect()) {
                return newLookupResponse(lookupData.getBrokerUrl(), lookupData.getBrokerUrlTls(),
                        lookupResult.isAuthoritativeRedirect(), LookupType.Redirect, requestId, false);
            }
            return newLookupResponse(lookupData.getBrokerUrl(), lookupData.getBrokerUrlTls(),
                    true, LookupType.Connect, requestId,
                    shouldRedirectThroughServiceUrl(pulsarService.getConfiguration(), lookupData));
        })
```

三条细节：`Optional.empty()` 不等于异常，它表示「load manager 找不到任何可用 broker」，回 `ServiceNotReady` 让客户端稍后重试；`Connect` 分支的 `authoritative` 恒为 `true`，因为「我就是 owner」这件事本身就是权威结论；`proxy_through_service_url` 只在 standalone 模式下、且广告地址是回环地址时才为真（`shouldRedirectThroughServiceUrl` 逐字段解析 host 后调 `isLoopbackAddress()`），目的是让单机部署的客户端始终经 service URL 走，而不是拿到 `127.0.0.1`。

### 第六步：异常怎么落到错误码

`lookupErrorResponse` 是一张映射表，四种情况四种码：

| 异常（按顺序判） | 回的 `ServerError` | 理由 |
|---|---|---|
| `IllegalStateException` | `MetadataError` | bundle 正在 unload，本 broker 还持有锁但已不可服务 |
| `MetadataSessionLostException` | `ServiceNotReady` | 客户端的标准动作是重新 lookup |
| `MetadataStoreException` | `MetadataError` | 读归属或抢锁失败，属于元数据层问题 |
| 其余 | `ServiceNotReady` | 统一兜底，逼客户端重查 |

注意两件事。**一是先剥壳再判类**：`PulsarServerException` 的外壳被 `unwrapCompletionException(ex.getCause())` 剥掉一层，因为 `acquireOwnershipOrRedirect` 那条路径会把真正的失败原因包进 `PulsarServerException("Failed to acquire ownership for namespace bundle …")` 再抛。**二是 `errorMsg` 在剥壳之前就取好了**，所以响应里的 `message` 是**外壳**的文案，不是根因的文案——排查时看日志里的 `exception` 字段比看响应里的 `message` 更有用。另外 `MetadataSessionLostException` 继承的是 `ServiceUnitNotReadyException`（`BrokerServiceException` 的子类），与 `MetadataStoreException`（`IOException` 的子类）没有继承关系，所以这两个分支的顺序不影响判定结果，先判它只是为了代码上先表达「这个可以重试」的意图。

而 `handleLookup` 的 `whenComplete` 里还有一层兜底：如果 future 抛出了未被 `TopicLookupBase` 消化的异常，回 `ServiceNotReady` 加 `ex.getMessage()`。

### 第七步：谁来选出「下一个 broker」

`NamespaceService.findBrokerServiceUrl` 用两张 map 做同请求合并，键是 `LookupRequestKey(bundle, readOnly, loadTopicsInBundle, advertisedListenerName, webServiceAdvertisedListenerName)`：

```java
if (options.isAuthoritative()) { targetMap = findingBundlesAuthoritative; }
else { targetMap = findingBundlesNotAuthoritative; }
```

两个 map 分开是因为同一个 bundle 的权威查询与非权威查询会走出不同分支（非权威的那条可能去问 leader）。`computeIfAbsent` 让并发的同键请求共享一个 future，注释明确写了 `properties` 故意不进键——这条路径不消费它。若归属已存在，走 `resolveBrokerServiceLookupResult`：`LookupResult.create(nsData, options)` 造出 `BrokerUrl` 类型；如果客户端点名了 advertised listener 而对端没配，这里抛 `PulsarServerException`（文案是 "does not have '…' listener configured"），最终落到 `ServiceNotReady`。若归属为空且非只读，走 `searchForCandidateBroker` → `selectCandidateBroker`，后者的 `authoritativeRedirect` 初值是 `les.isLeader()`，选完之后走 `acquireOwnershipOrRedirect`：候选是本机就 `tryAcquiringOwnership` 并（因为 `loadTopicsInBundle` 为真）`loadNamespaceTopics`，候选是别人就用 `LookupResult.create(..., Type.RedirectUrl, ...)` 造一个指向对方的 redirect。

<figure class="wiki-viz" data-viz="pulsar-lookup-branches" data-kind="flow-chart" data-title="一次 lookup 的分支地图：从握手状态到 Connect / Redirect / Failed 三条出口"></figure>

## 一次操作里数据怎么变

设集群三台 broker（A、B、C），客户端只配了 A，topic 的 bundle 当前归 C，鉴权已开启，客户端有权限。

| 步 | 谁 | 动作 | 此刻的状态 |
|---|---|---|---|
| 0 | 客户端 | 与 A 建 TCP 并 `CommandConnect` 握手 | A 上这条 `ServerCnx` 的 `state = Connected` |
| 1 | 客户端 | 发 `CommandLookupTopic`：`topic=persistent://public/default/orders`、`request_id=17`、`authoritative=false` | — |
| 2 | A | `checkArgument(state == Connected)` 通过，取出 `requestId=17` 与 `advertisedListenerName`（回落到连接的 listenerName） | — |
| 3 | A | `validateTopicName` 解析成功 | `TopicName` 对象 |
| 4 | A | `isRunning()` 为真；`tryAcquire()` 拿到许可 | 许可数减一 |
| 5 | A | `isTopicOperationAllowed(LOOKUP)` → true | 无失败响应 |
| 6 | A | `checkLocalOrGetPeerReplicationCluster` 返回 `null` | 本集群就是归属集群，不短路 |
| 7 | A | `getBrokerServiceUrlAsync` → `findBrokerServiceUrl`：bundle 已归属 C | `resolveBrokerServiceLookupResult` 造出 `BrokerUrl` 型 `LookupResult` |
| 8 | A | `isRedirect()` 为 false → 回 `Connect` | 但**这是 C 的地址**，不是 A 的 |

第 8 步是读代码最容易卡住的地方：`BrokerUrl` 型结果意味着「这个 bundle 已经有 owner 了」，而 owner 可能是**别的 broker**。`validateAndLookupTopicAsync` 只在 `isRedirect()` 时回 `Redirect`，于是「owner 是 C、但我在 A 上查」这种情况回的是 `Connect`，地址指向 C。客户端拿到 `Connect` 就不再重查，直接连 C——而 C 也确实就是 owner，所以这次不重查是正确的。

继续走「客户端配了 A、bundle 当前无 owner」这条：

| 步 | 谁 | 动作 | 此刻的状态 |
|---|---|---|---|
| 9 | A | `getOwnerAsync` 返回空，`readOnly=false` → `searchForCandidateBroker` | — |
| 10 | A | `selectCandidateBroker`：A 是 leader，`loadManager.isCentralized()` 为真 → `selectLeastLoadedBroker` | 选中 B，`authoritativeRedirect=true` |
| 11 | A | `acquireOwnershipOrRedirect`：候选 B 不是本机 → `createLookupResult("B", true, options)` → `LookupResult.create(..., Type.RedirectUrl, true)` | `authoritativeRedirect=true` |
| 12 | A | `isRedirect()` 为 true → 回 `Redirect`，`brokerServiceUrl=B`，`authoritative=true` | 许可在 `finally` 里归还 |
| 13 | 客户端 | `r.redirect` 为真 → 对 B 重发，`authoritative=true`，`redirectCount` 加一 | 若超过 `maxLookupRedirects` 抛 `LookupException` |
| 14 | B | 收到 `authoritative=true`：`selectCandidateBroker` 里 `options.isAuthoritative()` 直接返回「本机」 | B `tryAcquiringOwnership` 成为 owner |
| 15 | B | 因 `loadTopicsInBundle=true` 触发 `loadNamespaceTopics(bundle)` | bundle 内的 topic 开始加载 |
| 16 | B | 回 `Connect`，`brokerServiceUrl=B`，`authoritative=true` | 客户端连 B，开始建 producer |

三点值得留意。

**第一，重定向是客户端的行为，不是服务端的转发。** A 在第 12 步之后就与这次查找无关了，它没有替客户端向 B 发任何东西。这也是为什么 `maxLookupRedirects` 这个客户端侧的上限必须存在——没有它，一轮配置错误的重定向可以在集群里打出无限环。

**第二，`authoritative` 在第 14 步改变了 B 的判断路径。** 同样一个 `selectCandidateBroker`，`authoritative=true` 时跳过 load manager 直接认领本机，`false` 时才去问 leader。这就是为什么这个字段必须由上一跳填：它携带的是「权威方已经认定你是 owner」这个信息，而不是客户端的偏好。

**第三，失败时许可一定被归还。** 第 12 步的 `writeAndFlush` 在 `whenComplete` 里，`lookupSemaphore.release()` 在 `finally` 里。`TooManyRequests` 那条分支则根本没拿到许可，也就不需要归还。

### 换一条路径：topic 不存在时这张表怎么变

把第 6 步换成「namespace 的 `replication_clusters` 里没有本集群」，前五行不变，第 6 步变成 `checkLocalOrGetPeerReplicationCluster` 去问对端集群的 owner，若对端返回了带 URL 的 `ClusterDataImpl`，A 直接回 `Redirect` 加对端地址、`authoritative=true`，客户端连过去之后所有步骤都在对端集群重演一遍；若对端这个名字存在但没配 broker URL，回的是 `MetadataError` 加 "Redirected cluster's brokerService url is not configured"，客户端不该重试，因为它重试多少次都是同一个配置问题。

再换成「namespace 被删除了」：`checkLocalOrGetPeerReplicationCluster` 抛 `RestException(Status.NOT_FOUND, "Namespace is deleted")`，`validateAndLookupTopicAsync` 的 `exceptionally` 把 404 映射成 `TopicNotFound`。同样是 404，"Namespace not found" 与 "Namespace is deleted" 走的是同一个错误码，客户端看到的行为也一样——都不会自动建 namespace。

## 关键取舍

### 取舍一：回地址让客户端重连，而不是 broker 之间转发

放弃的是「一次往返就拿到数据面连接」。客户端至少要两次 TCP 建连（一次问 A、一次连 C），在冷启动路径上多出一个 RTT 加一次握手，高延迟网络里这是实打实的成本。

换来的是 broker 之间在 lookup 上零 RPC：任何一台 broker 都能回答任何 topic 的归属，只要它能读元数据；proxy 只需要代转协议，不需要理解拓扑。如果改成「A 转发给 C、C 直接把结果回给客户端」，A 就必须持有到 C 的数据面连接并参与转发，一台入口 broker 的故障会波及所有经过它的客户端。

### 取舍二：鉴权放在查归属之前

放弃的是「错误信息更具体」。一个没有权限的客户端得到的只有 `AuthorizationError` 加一句 "Client is not authorized to Lookup"，它无法区分「topic 不存在」与「topic 存在但你没权限」。

换来的是不泄漏拓扑。若先查归属，`TopicNotFound`、`Redirect`、`Connect` 三种回包的差异本身就是一张 topic 清单：攻击者可以靠遍历 topic 名，用错误码区分出哪些存在、哪些归哪台机器。把鉴权提到前面，这三种回包对无权限者退化成同一个。

### 取舍三：两种查询分成两张 map 合并

放弃的是「合并率最大化」。同一个 bundle 的权威查询与非权威查询不能共享 future，因为它们会走不同分支（非权威可能去问 leader），并发量高时相当于少了一半的合并机会。

换来的是正确性上的简单：`authoritative` 直接决定走哪条路，不需要在共享的 future 上做「这次结果对权威查询是否有效」的二次判断。代价是一张 map 的容量与清理时机要各管一份（`whenComplete` 里 `targetMap.remove(lookupRequestKey, future)`，带值比较，防止误删后来者）。

### 取舍四：Connect 的 authoritative 恒为 true

放弃的是「如实反映入口 broker 的权威程度」。如果客户端直接连了一台非 owner 的 broker，而这台恰好知道 owner 是谁，它回的 `Connect` 里 `authoritative` 依然是 `true`——这在语义上有点勉强。

换来的是客户端可以无条件相信 `Connect`。客户端只需要判两件事：`redirect` 为真就重连，否则就用这个地址。如果 `Connect` 里的 `authoritative` 也可能是 `false`，客户端就要多一条「拿到地址但仍不权威，是否再查一次」的分支，而那件事在实践中没有收益。

## 边界与常见误解

**误解一：以为 `Redirect` 意味着「这台 broker 不负责这个 topic，所以查不到」。** 实际是「这台 broker 知道该由谁来负责，所以给你地址」。真正的「查不到」是 `TopicNotFound`（跨集群检查里 `RestException` 404 映射而来）或 `ServiceNotReady`（load manager 找不到任何可用 broker）。把 `Redirect` 当成失败去重试，会让客户端在正确路径上白跑一圈。

**误解二：以为 `Connect` 回的地址一定是当前这台 broker。** 实际是「当前 owner 的地址」。`validateAndLookupTopicAsync` 只在 `lookupResult.isRedirect()` 时回 `Redirect`，而「bundle 已归属 C、请求打到 A」造出的是 `BrokerUrl` 型结果，于是回的是 `Connect` 加 C 的地址。A 在这条路径上只是中间人。

**误解三：以为 `authoritative` 是客户端表达「我要权威答案」。** 实际是重定向链的接力棒：客户端把上一跳响应里的值原样带进下一跳请求。服务端据此判断「上一跳是否已授权我认领」，`selectCandidateBroker` 里 `options.isAuthoritative()` 为真时直接返回本机、跳过 load manager。

**误解四：以为鉴权失败和 topic 不存在能从错误码区分。** 对无权限的客户端不能。`authorizeTopicLookup` 在解析归属之前就跑完，无权限者只会拿到 `AuthorizationError`。只有通过鉴权的请求才可能看到 `TopicNotFound`、`MetadataError`、`NotAllowedError` 这些更细的码。

**误解五：以为 HTTP 的 `/lookup/v2/topic/...` 和二进制 lookup 是同一条路径。** 它们共享 `TopicLookupBase` 的解析逻辑，但入口和重定向手段不同：二进制走 `LookupType.Redirect` 回包，HTTP 走 `WebApplicationException(Response.temporaryRedirect(...))` 即 307，且 `toLookupRedirectUri` 会把 `listenerName` 强制塞进查询参数——因为 HTTP 头在重定向后不保留。

**误解六：以为 `proxy_through_service_url` 是「服务端决定代理」。** 它只在 `shouldRedirectThroughServiceUrl` 判定成立时为真：`isRunningStandalone()` 为真且广告地址解析出回环地址。它是给单机部署准备的补丁，让客户端继续经 service URL 走，而不是拿到 `127.0.0.1` 之后连不上。

**误解七：以为 `lookupRequestSemaphore` 只有一把、只在一个地方抢。** 二进制路径在 `handleLookup` 里抢，HTTP v2 路径在 `internalLookupTopicAsync` 里抢，抢的是 `BrokerService` 持有的同一个 `Semaphore`。但二进制路径的后续 `lookupTopicWithoutAuthorizationAsync` 不会再抢第二次，所以一次二进制 lookup 只消耗一个许可。

**误解八：以为 `Optional.empty()` 是异常。** 它不是。它表示 load manager 明确回答「当前没有可用 broker」，`validateAndLookupTopicAsync` 把它翻成 `ServiceNotReady` 的 `LookupResponse`，客户端稍后重试即可。真正走 `exceptionally` 的是元数据读失败、session 丢失这类。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `pulsar-broker/.../service/ServerCnx.java` | `handleLookup` | 协议入口：状态断言、解析、限流、鉴权编排、回包与归还许可 |
| `pulsar-broker/.../service/ServerCnx.java` | `authorizeTopicLookup` | `LOOKUP` 权限检查，三种出口（异常/拒绝/放行） |
| `pulsar-broker/.../service/ServerCnx.java` | `validateTopicName` | `TopicName` 解析与 scalable 主题禁用检查，失败即回包并返回 `null` |
| `pulsar-broker/.../service/ServerCnx.java` | `isTopicOperationAllowed` | 鉴权关闭时短路为 `true`，开启时带上原始身份 |
| `pulsar-broker/.../lookup/TopicLookupBase.java` | `lookupTopicWithoutAuthorizationAsync` | 已鉴权后的入口，只做 scalable 检查再进解析 |
| `pulsar-broker/.../lookup/TopicLookupBase.java` | `validateAndLookupTopicAsync` | 跨集群短路、查归属、二分回 `Connect` 或 `Redirect` |
| `pulsar-broker/.../lookup/TopicLookupBase.java` | `lookupErrorResponse` | 四类异常到 `ServerError` 的映射表 |
| `pulsar-broker/.../lookup/TopicLookupBase.java` | `shouldRedirectThroughServiceUrl` | standalone 加回环地址时置 `proxy_through_service_url` |
| `pulsar-broker/.../lookup/LookupResult.java` | `isRedirect` | `RedirectUrl` 与 `LoadManagerMigrationUrl` 都算 redirect |
| `pulsar-broker/.../lookup/LookupResult.java` | `isAuthoritativeRedirect` | 填进响应的 `authoritative` |
| `pulsar-broker/.../lookup/LookupResult.java` | `toLookupRedirectUri` | HTTP 路径的 307 目标，强制带 `listenerName` 参数 |
| `pulsar-broker/.../lookup/LookupResult.java` | `getLookupData` | 进包的 `brokerId` 与四个 URL |
| `pulsar-broker/.../namespace/NamespaceService.java` | `getBrokerServiceUrlAsync` | 归属解析的总出口，附带 redirect/answer/failure 指标 |
| `pulsar-broker/.../namespace/NamespaceService.java` | `findBrokerServiceUrl` | 两张 map 做同请求合并，按 `authoritative` 分流 |
| `pulsar-broker/.../namespace/NamespaceService.java` | `resolveBrokerServiceLookupResult` | 已归属时造 `BrokerUrl` 结果，并校验 advertised listener |
| `pulsar-common/.../protocol/Commands.java` | `newLookupResponse` | 序列化三态响应，URL 为 `null` 时不写字段 |
| `pulsar-common/.../protocol/Commands.java` | `newLookupErrorResponse` | 序列化 `Failed` 响应，只带 `error` 与 `message` |
| `pulsar-common/.../proto/PulsarApi.proto` | `CommandLookupTopic` | 请求的八个字段与字段号 |
| `pulsar-common/.../proto/PulsarApi.proto` | `CommandLookupTopicResponse` | 响应的十个字段与三态枚举 |
| `pulsar-common/.../proto/PulsarApi.proto` | `LookupType` | `Redirect` / `Connect` / `Failed` 的线上取值 |

## 参考

- [Apache Pulsar 官方仓库](https://github.com/apache/pulsar)：本文所有符号的出处，`ServerCnx` 的 `handleLookup` 与 `TopicLookupBase` 的 `validateAndLookupTopicAsync` 覆盖整条查找链。
- [Pulsar 架构文档](https://pulsar.apache.org/docs/concepts-architecture-overview/)：broker、bundle、load manager 的分层关系，解释了 lookup 为什么需要「客户端驱动的重定向」。
- [Pulsar 多集群复制](https://pulsar.apache.org/docs/administration-geo/)：`checkLocalOrGetPeerReplicationCluster` 那一段短路的业务背景，namespace 的 `replication_clusters` 如何决定哪台 broker 回答。
- [Pulsar 认证与授权](https://pulsar.apache.org/docs/security-authorization/)：`TopicOperation.LOOKUP` 的语义，以及为什么鉴权要放在解析归属之前。

## 与主核 / AI 的关系

主核的元数据服务也有「客户端问地址，服务端回地址」这一步，但没有 `authoritative` 这种接力棒，也没有 redirect 与 connect 的形态区分。对照这一页，四条工程启示：

1. **把「入口」和「归属」拆成两个问题，是水平扩展的前提。** 入口地址稳定、归属随时可变，两者的生命周期完全不同，混成一个「注册中心地址」会把扩缩容变成一次全量配置变更。
2. **错误码是语义契约，不是调试信息。** 七个 `ServerError` 值各自对应客户端的一种动作（重试、放弃、重建 topic）。给一个错误新分配一个枚举值之前，先写清楚客户端该做什么——否则它就是一个没人消费的字符串。
3. **安全边界要放在信息边界之前。** 先鉴权再查归属，让「存在」这件事本身也受权限保护。任何先算结果再过滤输出的设计，都会在错误码或耗时上留下侧信道。
4. **重定向链要有客户端侧的刹车。** `maxLookupRedirects` 与 `redirectCount` 是这套设计的必要部分，不是防御性编程。分布式系统里「服务端只回地址」这个模式一旦出现，环的唯一出口只能在客户端。
