---
project: milvus
feature: ddl-callbacks
title: DDL 回调注册
page_type: feature
schema_version: 2
refs:
  - path: ./internal/rootcoord/ddl_callbacks.go
    symbols: [DDLCallback, RegisterDDLCallbacks, startBroadcastWithRBACLock, startBroadcastWithDatabaseLock, waitUntilSchemaDropReady, CacheExpirationsGetter]
---

<figure class="wiki-viz" data-viz="milvus-d02-ddl-callbacks" data-kind="flow-chart" data-title="Milvus DDL 回调注册：广播 WAL 的 ack 回调、三组锁与缓存失效"></figure>

## 一句话职责

`ddl_callbacks.go` 把 rootcoord 的 DDL ack 回调按资源族注册进 broadcaster，并提供“按 RBAC/数据库/集合加锁广播”“等待 schema drop 就绪”“按缓存失效描述批量过期”三组协调原语。

## 机制是什么

Milvus 的 DDL 不再是“协调者直接改元数据后通知”，而是“把消息广播到 WAL，等各通道 ack 后执行本地副作用”。因此同一类 DDL 需要一个统一入口把回调函数挂到 registry 上。`RegisterDDLCallbacks(core *Core)` 构造 `DDLCallback{Core: core}`，然后顺序调用 `registerCollectionCallbacks`、`registerPartitionCallbacks`、`registerRBACCallbacks`、`registerDatabaseCallbacks`、`registerAliasCallbacks`，另外注册 add/remove file resource 的 ack 回调。

`registerRBACCallbacks` 注册 11 个：alter/drop user、alter/drop role、alter/drop user role、alter/drop privilege、alter/drop privilege group、restore RBAC。`registerDatabaseCallbacks` 注册 create/alter/drop database，`registerAliasCallbacks` 注册 alter/drop alias，`registerCollectionCallbacks` 注册 create/alter/drop collection 以及 truncate 的两种回调（`RegisterTruncateCollectionV2AckCallback` 与 `RegisterTruncateCollectionV2AckOnceCallback`），`registerPartitionCallbacks` 注册 create/drop partition。命名里的 `V1`/`V2`/`AckOnce` 直接对应消息版本与幂等语义。

锁的层次由三个 helper 表达：`startBroadcastWithRBACLock` 用 `message.NewExclusivePrivilegeResourceKey()`，`startBroadcastWithDatabaseLock` 用 `message.NewExclusiveDBNameResourceKey(dbName)`，`Core.startBroadcastWithCollectionLock` 同时取 `NewSharedDBNameResourceKey(dbName)` 与 `NewExclusiveCollectionNameResourceKey(dbName, collectionName)`。别名入口 `startBroadcastWithAliasOrCollectionLock` 先 `GetCollectionByName` 解析真实名字再加锁。

`CacheExpirationsGetter` 是接口：任何能把过期描述转换出来的对象都满足它，`expireCaches` 还额外接受 `*message.CacheExpirations` 与 `*ce.CacheExpirationsBuilder`（调用 `Build()`），否则 `panic(fmt.Sprintf("invalid getter type: %T", expirations))`。

### 为什么回调注册在 rootcoord

DDL 的权威在 rootcoord：它发广播、收 ack、执行本地副作用 —— 回调挂在它这儿，逻辑就近。

### 为什么用 ack 才执行本地副作用

广播写到 WAL 是持久生效点：ack 回来说明各通道已经收到消息，此时改本地状态才安全。

### 为什么要有 WaitUntilSchemaDropReady

schema drop 是异步完成的：等待它就绪再继续，避免接着的操作看到还没 drop 的 schema。

### 为什么用 Registry 而不是 switch

DDL 种类多、分散在多个文件：注册表让每种 DDL 只需在注册函数里出现一次，新增 DDL 只加一条注册。

### 为什么 DDL 要等 ack

各数据通道收到消息才知道该失效什么：不 ack 就改本地状态，通道可能仍拿着旧 schema 读数据。

## 怎么实现的

`expireCaches` 遍历 `cacheExpirations.CacheExpirations`，逐条调用 `expireCache`。`expireCache` 在 `ts == 0` 时先 `tsoAllocator.GenerateTSO(1)`，失败返回 `failed to generate timestamp`；随后按类型分支：目前只处理 `*messagespb.CacheExpiration_LegacyProxyCollectionMetaCache`，调用 `ExpireMetaCache(ctx, dbName, []string{collectionName}, collectionId, partitionName, ts, proxyutil.SetMsgType(msgType))`，其余类型忽略。

`startBroadcastWithRBACLock` 与 `startBroadcastWithDatabaseLock` 都是“一行资源键 + 错误包装”。注释说明 collection 级 DDL “can only be called with collection name itself, not alias. So it's safe to use collection name directly”。`waitUntilSchemaDropReady` 从 `balance.GetWithContext(ctx)` 拿 balancer，再 `WaitUntilSchemaDropReady`，用 cockroachdb errors 包装为 `failed to wait until schema drop ready`。

回调的实际工作是分文件的。以 `ddl_callbacks_drop_collection.go` 为例：`broadcastDropCollectionV1` 先 `startBroadcastWithCollectionLock`，`defer broadcaster.Close()`，`dropCollectionTask.Prepare` 后构造消息并 `MustBuildBroadcast()`，最后 `broadcaster.Broadcast`。ack 回调 `dropCollectionV1AckCallback` 按 `result.Results` 里的 vchannel 分流：控制通道上依次执行 drop load config、drop index、best-effort drop snapshots、写 `CollectionMeta` tombstone、删 DataView 版本；普通 vchannel 上 `DropVirtualChannel`；最后给 sweeper 加 tombstone、刷新各 proxy 的 RBAC 缓存（失败只 warn）、并以 `ExpireCaches` 过期 proxy 集合元数据缓存。

这段顺序本身就是设计：注释写明“persist the CollectionMeta tombstone before deleting its DataViews. Recovery uses this state to distinguish stale DataViews from live ones.”；“best-effort drop collection snapshots failed, will be cleaned up by GC”；“DropCollection already deleted grants ... Refresh the RBAC policy cache on all proxies so they stop using stale grant entries”。这些原话把“先落墓碑、再删数据视图、最后过期缓存”的因果讲清楚了。

### 为什么用资源键而不是 mutex

锁粒度按资源（权限、数据库、集合）划分而不是全局一把锁 —— 不同资源的 DDL 可以并发。

### expireCache 的类型 switch

按 CacheExpiration 的具体类型分支：LegacyProxyCollectionMetaCache 调 ExpireMetaCache，default 忽略 —— 只处理已知的。

### 三组原语各自独立

加锁广播、等待 schema drop、缓存批量过期 —— 三个关注点分别函数化，互不依赖。

### 加锁广播为何是一行

startBroadcastWith*Lock 把「取资源键 → 加锁 → 包装错误」三步写成一个函数 —— 调用方只写一行。

## 关键取舍

**源码事实：** `internal/rootcoord/ddl_callbacks.go`（205 行）中 `RegisterDDLCallbacks` 调用五个 register 函数并额外注册 file resource 回调；`expireCaches` 对未知 getter 类型 `panic(fmt.Sprintf("invalid getter type: %T", expirations))`；`startBroadcastWithRBACLock`/`startBroadcastWithDatabaseLock` 分别用 exclusive privilege/db 资源键；`startBroadcastWithCollectionLock` 的注释明确“CreateCollection and DropCollection can only be called with collection name itself, not alias”；`waitUntilSchemaDropReady` 走 `balance.GetWithContext` 后等待。

**架构推论：**

- 按资源族注册回调让新增 DDL 只需一处 register，代价是 registry 成为隐式全局耦合点。
- 资源键分层（RBAC 独占、DB 独占/共享、集合独占）让并发 DDL 可安全重叠，代价是锁序需要人工保证。
- 用 broadcast + ack 而不是直接 RPC，使 DDL 可回放、可跨集群复制，代价是必须处理部分 ack 与幂等。
- 缓存过期以描述对象传递，能把“要过期什么”与“何时过期”分离，代价是类型集合窄且未命中要 panic。

而有一处主核明显更强：`engine/db/` 的 DDL 由 catalog 事务与 lock manager 保证，可用 `pg_locks` 观察等待关系；这里的资源键锁只在 streamingcoord 内部生效，外部无法查询谁持有。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/rootcoord/ddl_callbacks.go` | `DDLCallback` | 回调集合，内嵌 `*Core` |
| `internal/rootcoord/ddl_callbacks.go` | `RegisterDDLCallbacks` | 注册五个资源族回调 |
| `internal/rootcoord/ddl_callbacks.go` | `startBroadcastWithRBACLock` / `startBroadcastWithDatabaseLock` | 独占资源键广播 |
| `internal/rootcoord/ddl_callbacks.go` | `waitUntilSchemaDropReady` | 等待 schema drop 就绪 |
| `internal/rootcoord/ddl_callbacks.go` | `CacheExpirationsGetter` | 缓存过期描述的接口 |

## 参考

- [Milvus DDL callbacks 源码](https://github.com/milvus-io/milvus/blob/master/internal/rootcoord/ddl_callbacks.go)
- [Milvus streaming system 文档](https://github.com/milvus-io/milvus/blob/master/docs/agent_guides/streaming-system/streaming-system.md)
- [Milvus 复制与 CDC 说明](https://github.com/milvus-io/milvus/blob/master/docs/agent_guides/streaming-system/replication/replicate.md)

## 与主核 / AI 的关系

DDL 回调与 `engine/db/` 的 catalog 事务 + WAL 回放同构：先生成可重放的状态变更消息，再在各副本执行副作用。主核靠 `pg_locks` 与 MVCC 快照解释并发，DDL 回调靠资源键与 ack 顺序解释并发；主核的 `DROP` 有事务回滚，这里的 ack 只能靠幂等与恢复扫描。

`waitUntilSchemaDropReady` 类似主核等待旧快照释放后才能回收存储；`CacheExpirations` 类似 `pg_notify`/invalidation，都是把“元数据变了”传播给缓存层。drop collection 的“先墓碑后删视图”对应主核先提交 catalog 再删 relfilenode。

给 agent 的启示：

1. 状态变更走可重放消息，副作用按 ack 执行，保证崩溃后可恢复。
2. 资源锁要按粒度分层，并对别名先解析成真实名字再加锁。
3. 破坏性步骤前的 tombstone 是恢复判断的唯一依据，必须先落。
4. best-effort 步骤要显式标注并由 GC 兜底，不要静默成功。
5. 缓存失效以描述对象传播，未识别类型要显式失败而不是猜测。

## 先讲个场景

### 场景一：DDL 不再是「改完再通知」

Milvus 把消息广播到 WAL、等各通道 ack 后再执行本地副作用 —— 同一类 DDL 需要一个统一入口把回调挂到 registry 上。

### 场景二：一个入口注册五组回调

RegisterDDLCallbacks(core) 构造 DDLCallback{Core: core} 后顺序调 registerCollectionCallbacks、registerPartitionCallbacks、registerRBACCallbacks、registerDatabaseCallbacks、registerAliasCallbacks。

### 场景三：加锁广播

startBroadcastWithRBACLock 用 NewExclusivePrivilegeResourceKey()；startBroadcastWithDatabaseLock 用 NewExclusiveDBNameResourceKey(dbName)。

### 场景四：缓存过期

expireCaches 遍历 CacheExpirations 逐条 expireCache；ts 为 0 时先生成 TSO，再调 ExpireMetaCache 让缓存失效。

### 场景五：RBAC 的 11 个回调

alter 与 drop 的 user、role、user role、privilege、privilege group，加上 restore RBAC —— registerRBACCallbacks 一次注册 11 个。

### 场景六：schema drop 就绪才继续

waitUntilSchemaDropReady 从 balance.GetWithContext(ctx) 拿 balancer，再 WaitUntilSchemaDropReady —— 等 schema drop 就绪。

### 场景七：truncate 有两种 ack 语义

RegisterTruncateCollectionV2AckCallback 与 RegisterTruncateCollectionV2AckOnceCallback —— 对应「每次 ack」与「ack 只处理一次」的幂等语义。

### 场景八：从 create 到 drop 都有回调

collection 的回调有 create / alter / drop 三种，再加 truncate 两种 —— 五类覆盖了集合级 DDL 的常见动作。

### 场景九：数据库级与别名级

database 有 create / alter / drop 三个，alias 有 alter / drop 两个 —— registerDatabaseCallbacks 与 registerAliasCallbacks 各管一摊。

### 场景十：广播前先加锁

集合级 DDL 广播前先 startBroadcastWithCollectionLock 拿锁 —— 加锁广播保证同一集合上的 DDL 不会交错。


### 场景十一：为什么是回调而不是直接调用

广播是异步的：把回调挂在 ack 上，替代了旧的「协调者直接改元数据后通知」。


### 场景十二：过期批量而不是逐条

expireCaches 一次收一批 CacheExpirations —— 同类失效合并在一次调用里，谁都省一次 RPC。


### 场景十三：广播失败会怎样

Broadcast 返回错误时加锁函数返回错误并退出 —— 不会带着半状态继续，锁由 broadcaster.Close 释放。


### 场景十四：回调在哪个进程跑

回调注册在 rootcoord 的 registry 上，广播与 ack 处理都在 rootcoord —— 它不是数据面的事。


### 场景十五：调用顺序小结

整个文件的三件事：注册回调、加锁广播、失效缓存与等待就绪 —— 顺序与 DDL 生命周期一致。

## 数据结构长什么样

### DDLCallback 结构

只有 Core 一个字段：注册时构造它，各 register* 函数把方法挂到 registry —— 回调执行时通过它拿 Core 的 broadcaster 与别名。

### 缓存失效描述

*message.CacheExpirations 与 *ce.CacheExpirationsBuilder 是两种来源；CacheExpirationsGetter 是接口，任何能转换出过期描述的对象都满足它。

### CacheExpiration 的类型

目前只处理 *messagespb.CacheExpiration_LegacyProxyCollectionMetaCache —— 带 dbName、collectionName、collectionId、partitionName、ts 等字段。

### 资源键（locks）

NewExclusivePrivilegeResourceKey、NewExclusiveDBNameResourceKey、NewSharedDBNameResourceKey、NewExclusiveCollectionNameResourceKey —— 四种资源键表达四层锁。

### 广播器与任务

broadcaster（由 startBroadcast*Lock 返回）、broadcastTask（Prepare 后 MustBuildBroadcast）—— broadcastDropCollectionV1 里用它。

### 回调的分文件组织

ddl_callbacks_drop_collection.go 之类按操作分文件；每个文件里是 broadcastXxxV1 加 xxxV1AckCallback 一对 —— 广播与 ack 处理成对出现。

### 注册表的组织

按资源族分函数注册：collection、partition、RBAC、database、alias 五组，还有 add/remove file resource 的 ack 回调 —— 一一对应各类 DDL。

### DDL 任务对象

dropCollectionTask（Prepare / MustBuildBroadcast）—— 每个广播操作对应一个任务对象。

### 资源键的含义

资源键把「锁哪一类资源」写成一条键：权限资源、数据库名、集合名（与数据库名组合）。

### CacheExpirations 的字段

CacheExpirations 是一组 CacheExpiration 的列表 —— 每个过期描述指明哪些缓存该失效。

### 集合名与数据库名的组合

NewExclusiveCollectionNameResourceKey(dbName, collectionName) 的组合 —— 集合名在全数据库范围内仍要带 dbName 才能唯一定位。

### 广播器的接口

broadcaster 由 startBroadcast*Lock 返回，方法包括 Broadcast（发消息）与 Close（还资源）—— 两组操作成对。

### 锁 key 的类型

资源键都是字符串；用不同的构造函数产生不同命名空间，避免不同资源类的键冲突。

### 回调函数的签名

DDL ack 回调接 message 与 result，返回 error —— 与注册时回调类型一致。

### 多 vchannel 的结果

result.Results 是每 vchannel 一条的列表 —— 回调按它遍历。

### 时间戳的单调性

ts 是 TSO 生成的时间戳，单调递增 —— 缓存失效必须按时间顺序，否则会漏掉后来的更新。

### 请求上下文 ctx

ctx 贯穿 GetWithContext、ExpireMetaCache、GenerateTSO —— 取消信号随它传递。

### 错误包装链

cockroachdb errors 与 merr 两种包装：前者带上下文栈，后者归错误类别。

### 资源键与数据库层

NewSharedDBNameResourceKey(dbName) 让数据库层锁是共享的：多个集合的 DDL 可以同时进行。

### 消息版本字段

广播消息里带 version 字段（V1 / V2）—— 回调注册时按版本区分，新旧结构上线期间可以共存。

### 回调注册表

registry 是一个按 DDL 类型索引的表：每个类型对应一个或几个回调函数 —— RegisterDDLCallbacks 往它里面填。

### Core 的作用

Core 提供 broadcaster、balance（balancer 存取）与 TSO 分配器 —— DDLCallback 只存一个 Core 指针，其余从这里拿。

### 锁 key 的命名空间

四类资源键用前缀区分；数据库层的共享锁与集合层的独占锁是两种不同资源键。

### ack 里 vchannel 的信息

每个 vchannel 的结果里带它自己的错误——循环里逐条判断。

## 一次操作里数据怎么变

### 一次 broadcastDropCollectionV1

startBroadcastWithCollectionLock → defer broadcaster.Close() → dropCollectionTask.Prepare → 构造消息并 MustBuildBroadcast() → broadcaster.Broadcast。

### 一次 dropCollectionV1AckCallback

按 result.Results 里各 vchannel 的 ack 结果处理 —— 回调里做的是本地副作用。

### 一次 expireCache 的 ts

ts == 0 时先 tsoAllocator.GenerateTSO(1)，失败返回 failed to generate timestamp；随后按类型调 ExpireMetaCache(...)，传入 SetMsgType(msgType)。

### 一次 expireCaches 的分派

expireCaches 按类型分派：*message.CacheExpirations 直接迭代；*ce.CacheExpirationsBuilder 调 Build() 再迭代；其他类型 panic({
 invalid getter type: %T })—— 类型写错会直接崩。

### 一次 waitUntilSchemaDropReady

从 balance.GetWithContext(ctx) 拿 balancer，再调 WaitUntilSchemaDropReady；失败用 cockroachdb errors 包装为 failed to wait until schema drop ready。

### 一次别名入口

startBroadcastWithAliasOrCollectionLock 先 GetCollectionByName 解析真实名字再加锁 —— 别名不能直接当锁键。

### 一次注册的顺序

RegisterDDLCallbacks 先构造 DDLCallback{Core: core}，再按顺序调五个 register* —— 顺序无关紧要，但全在一个入口里。

### 一次 broadcaster 的关闭

broadcastDropCollectionV1 在拿到 broadcaster 后 defer broadcaster.Close() —— 广播结束必须归还资源。

### 一次 ack 里的 vchannel 循环

dropCollectionV1AckCallback 按 result.Results 里的 vchannel 逐个处理 ack —— 多 vchannel 各自回报。

### 一次 SetMsgType

ExpireMetaCache 调用时带 proxyutil.SetMsgType(msgType) —— 告诉缓存这一条失效属于哪种消息类型。

### 一次 GetCollectionByName

别名入口先调它把别名换成真实集合名 —— 之后锁键里用的是真实名。

### 一次 Prepare 与 MustBuildBroadcast

dropCollectionTask.Prepare 准备任务，MustBuildBroadcast 构造广播消息 —— 两步之后才能 Broadcast。

### 一次 ExpireMetaCache 的参数

(ctx, dbName, []string{collectionName}, collectionId, partitionName, ts, msgType) —— 定位、时间与消息类型都传进去。

### 一次 DB 级 DDL 的广播

startBroadcastWithDatabaseLock 一行资源键加错误包装 —— 与 RBAC 锁同构。

### 一次 RBAC 广播

startBroadcastWithRBACLock 用 NewExclusivePrivilegeResourceKey —— 权限资源的独占锁。

### 一次等待失败

waitUntilSchemaDropReady 失败时用 cockroachdb errors 包装 —— 上层拿到的是带栈的错误。

### 一次 ack 回调的返回

回调返回 error：失败时由调用方决定是否重试 —— ack 的幂等语义（AckOnce）正是为重复投递准备的。

### 一次 LegacyProxyCollectionMetaCache 的字段

消息里带 dbName、collectionName、collectionId、partitionName 与 ts —— 定位到 proxy 的集合元数据缓存。

### 一次忽略的类型

未实现的 CacheExpiration 类型被 switch 的 default 忽略 —— 静默跳过而非报错。

### 一次 GenerateTSO 的调用

tsoAllocator.GenerateTSO(1) 要一个时间戳，拿到后填进 ExpireMetaCache 的参数 —— 让过期有统一的时序。

### 一次 Open 与 Close 的配对

broadcaster 的 Close 交给 defer —— 函数退出时必定归还，即使中途失败。

### 一次 alias 广播

startBroadcastWithAliasOrCollectionLock 解析别名后再加锁 —— 别名只是入口，锁落在真实集合上。

### 一次 Broadcast 的返回

Broadcast 返回错误；成功只说明消息已发，不代表本地副作用已执行。

## 边界与常见误解

- 「collection 级 DDL 可以用别名锁」：注释明说 can only be called with collection name itself, not alias —— 别名入口会先解析成真实名字再加锁。
- 「所有锁都是独占」：不是，集合锁里数据库层用 NewSharedDBNameResourceKey（共享）而集合层用 NewExclusiveCollectionNameResourceKey（独占）。
- 「缓存失效的类型都能处理」：目前只有 LegacyProxyCollectionMetaCache 一种，其余类型被忽略。
- 「expireCaches 什么都能传」：只接受三种形态（接口、*message.CacheExpirations、*ce.CacheExpirationsBuilder），其他类型直接 panic。
- 「ts 可以随便给」：ts == 0 会触发生成 TSO；失败返回 failed to generate timestamp —— 时间戳必须单调。
- 「回调注册了就会执行」：注册只是挂到 registry；真正的执行发生在广播消息的 ack 回来之后。
- 「ack 回调里可以发 RPC」：回调执行的是本地副作用 —— 不该在里面做慢操作。
- 「V1 与 V2 同名同义」：V1 与 V2 对应消息版本，AckOnce 表示幂等（ack 只处理一次）。

- 日志里的失败：失败用 cockroachdb errors 包装，message 是 failed to wait until schema drop ready —— 原始错误会附在里面。
- 回调是异步的：广播后回调在 ack 回来时才执行，调用方不能假设广播返回时副作用已经生效。

- Multiple callbacks：同一类 DDL 可以挂多个回调（V1、V2、AckOnce）—— 版本升级时新旧共存。
- 幂等与重复 ack：AckOnce 的语义是 ack 只处理一次；普通 ack 每次收到都会执行。

- 锁的粒度：集合级的锁同时取数据库的共享锁与集合的独占锁 —— 两层同时持有。
- DB 级 DDL 只取独占数据库锁 —— 不需要集合锁。
