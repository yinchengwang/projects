---
project: milvus
feature: ddl-callbacks
title: DDL 回调注册
page_type: feature
schema_version: 1
refs:
  - path: ./internal/rootcoord/ddl_callbacks.go
    symbols: [DDLCallback, RegisterDDLCallbacks, startBroadcastWithRBACLock, startBroadcastWithDatabaseLock, waitUntilSchemaDropReady, CacheExpirationsGetter]
---
## 一句话职责

`ddl_callbacks.go` 把 rootcoord 的 DDL ack 回调按资源族注册进 broadcaster，并提供“按 RBAC/数据库/集合加锁广播”“等待 schema drop 就绪”“按缓存失效描述批量过期”三组协调原语。

## 机制是什么

Milvus 的 DDL 不再是“协调者直接改元数据后通知”，而是“把消息广播到 WAL，等各通道 ack 后执行本地副作用”。因此同一类 DDL 需要一个统一入口把回调函数挂到 registry 上。`RegisterDDLCallbacks(core *Core)` 构造 `DDLCallback{Core: core}`，然后顺序调用 `registerCollectionCallbacks`、`registerPartitionCallbacks`、`registerRBACCallbacks`、`registerDatabaseCallbacks`、`registerAliasCallbacks`，另外注册 add/remove file resource 的 ack 回调。

`registerRBACCallbacks` 注册 11 个：alter/drop user、alter/drop role、alter/drop user role、alter/drop privilege、alter/drop privilege group、restore RBAC。`registerDatabaseCallbacks` 注册 create/alter/drop database，`registerAliasCallbacks` 注册 alter/drop alias，`registerCollectionCallbacks` 注册 create/alter/drop collection 以及 truncate 的两种回调（`RegisterTruncateCollectionV2AckCallback` 与 `RegisterTruncateCollectionV2AckOnceCallback`），`registerPartitionCallbacks` 注册 create/drop partition。命名里的 `V1`/`V2`/`AckOnce` 直接对应消息版本与幂等语义。

锁的层次由三个 helper 表达：`startBroadcastWithRBACLock` 用 `message.NewExclusivePrivilegeResourceKey()`，`startBroadcastWithDatabaseLock` 用 `message.NewExclusiveDBNameResourceKey(dbName)`，`Core.startBroadcastWithCollectionLock` 同时取 `NewSharedDBNameResourceKey(dbName)` 与 `NewExclusiveCollectionNameResourceKey(dbName, collectionName)`。别名入口 `startBroadcastWithAliasOrCollectionLock` 先 `GetCollectionByName` 解析真实名字再加锁。

`CacheExpirationsGetter` 是接口：任何能把过期描述转换出来的对象都满足它，`expireCaches` 还额外接受 `*message.CacheExpirations` 与 `*ce.CacheExpirationsBuilder`（调用 `Build()`），否则 `panic(fmt.Sprintf("invalid getter type: %T", expirations))`。

## 怎么实现的

`expireCaches` 遍历 `cacheExpirations.CacheExpirations`，逐条调用 `expireCache`。`expireCache` 在 `ts == 0` 时先 `tsoAllocator.GenerateTSO(1)`，失败返回 `failed to generate timestamp`；随后按类型分支：目前只处理 `*messagespb.CacheExpiration_LegacyProxyCollectionMetaCache`，调用 `ExpireMetaCache(ctx, dbName, []string{collectionName}, collectionId, partitionName, ts, proxyutil.SetMsgType(msgType))`，其余类型忽略。

`startBroadcastWithRBACLock` 与 `startBroadcastWithDatabaseLock` 都是“一行资源键 + 错误包装”。注释说明 collection 级 DDL “can only be called with collection name itself, not alias. So it's safe to use collection name directly”。`waitUntilSchemaDropReady` 从 `balance.GetWithContext(ctx)` 拿 balancer，再 `WaitUntilSchemaDropReady`，用 cockroachdb errors 包装为 `failed to wait until schema drop ready`。

回调的实际工作是分文件的。以 `ddl_callbacks_drop_collection.go` 为例：`broadcastDropCollectionV1` 先 `startBroadcastWithCollectionLock`，`defer broadcaster.Close()`，`dropCollectionTask.Prepare` 后构造消息并 `MustBuildBroadcast()`，最后 `broadcaster.Broadcast`。ack 回调 `dropCollectionV1AckCallback` 按 `result.Results` 里的 vchannel 分流：控制通道上依次执行 drop load config、drop index、best-effort drop snapshots、写 `CollectionMeta` tombstone、删 DataView 版本；普通 vchannel 上 `DropVirtualChannel`；最后给 sweeper 加 tombstone、刷新各 proxy 的 RBAC 缓存（失败只 warn）、并以 `ExpireCaches` 过期 proxy 集合元数据缓存。

这段顺序本身就是设计：注释写明“persist the CollectionMeta tombstone before deleting its DataViews. Recovery uses this state to distinguish stale DataViews from live ones.”；“best-effort drop collection snapshots failed, will be cleaned up by GC”；“DropCollection already deleted grants ... Refresh the RBAC policy cache on all proxies so they stop using stale grant entries”。这些原话把“先落墓碑、再删数据视图、最后过期缓存”的因果讲清楚了。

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
