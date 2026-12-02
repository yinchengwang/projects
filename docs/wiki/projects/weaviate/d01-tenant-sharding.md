---
project: weaviate
feature: tenant-sharding
title: 多租户与分片状态
page_type: feature
schema_version: 1
refs:
  - path: usecases/schema/tenant.go
    symbols: [AddTenants, validateTenants, GetConsistentTenants]
  - path: usecases/sharding/state.go
    symbols: [State, Physical, InitState, Shard, ValidateShardNames, AdjustReplicas]
  - path: usecases/schema/handler.go
    symbols: [Handler, GetConsistentSchema]
---
## 一句话职责

把租户映射到物理分片并维护副本集合：租户生命周期走一致性控制面，非分区 class 用 murmur3 虚拟桶哈希路由。

## 机制是什么

多租户在 Weaviate 里等价于**分区分片**：`usecases/sharding/state.go` 的 `State` 含 `PartitioningEnabled bool`、`Physical map[string]Physical`、`Virtual []Virtual`、`ReplicationFactor int64`。`Physical.BelongsToNode()` / `IsLocalShard(nodeName)` 决定本地归属。

**路由分两条（`Shard(partitionKey, objectID)`，335 行）**：

- 分区开启时，`partitionKey` 就是租户名，若 `Physical` 里存在直接返回（注释「will change in the future」），否则空串——**租户即 shard**；
- 非分区时，`PhysicalShard(objectID)` 用 `murmur3.New64()` 对 objectID 求哈希，经 `virtualByToken` 找到虚拟桶，返回 `virtual.AssignedToPhysical`。`shardNameLength = 12`，物理 shard 名是目录名。

`ValidateShardNames()` 在加载备份时校验 map key 与 `Physical.Name` 都是合法租户名——注释说「A shard's name is its directory under the index, so a state read from a backup must pass this before any of it is applied」。这是**恢复路径的安全门禁**。

租户 API 在 `usecases/schema/tenant.go`（564 行）：`AddTenants` 先 `namespacing.QualifyClass`，再对 `authorization.ShardsMetadata(class, tenantNames...)` 鉴权；`validateTenants(tenants, true)` 校验；`validateActivityStatuses` 校验状态迁移。

## 怎么实现的

`AddTenants` 的配额逻辑（69 行起）很细：`UsageLimits.MaxTenantsPerCollection` 动态值，先算 `len(existing)+len(validated) > cap` 上界，再用 set 去重只数真正新租户（「re-asserting an existing name (e.g. auto-tenant creation on object ingest) doesn't trip it」），超限返回 `usagelimits.NewLimitExceededError`。常量 `ErrMsgMaxAllowedTenants` 限制单次最多更新 100 个租户。

随后 `tenantClusterNodes(class)` 找节点，构造 `api.AddTenantsRequest` 走 RAFT/控制面。读侧 `GetConsistentTenants` / `GetConsistentTenant` 带 `consistency bool`，`ConsistentTenantExists` 用于写入前校验；`maskUnauthorizedTenantsErr` 防止通过错误信息枚举未授权租户。

`Handler.GetConsistentSchema`（`schema/handler.go`）提供一致的 schema 读。副本侧 `Physical.AdjustReplicas(count, candidates)` / `AddReplica` / `DeleteReplica` 维护副本集合，`ErrNotEnoughStorageReplicas` 阻止把副本数调到超过候选节点数。

## 关键取舍

**源码事实：** `usecases/sharding/state.go`（780 行）`Shard` 注释「will change in the future」，`PhysicalShard` 用 `murmur3.New64()` + `virtualByToken`，`ValidateShardNames` 注释「a state read from a backup must pass this before any of it is applied」。`usecases/schema/tenant.go`（564 行）`ErrMsgMaxAllowedTenants` 上限 100，配额逻辑注释「Only truly-new tenants count toward the cap」，超限返回 `usagelimits.LimitExceededError`。

**架构推论：** 「租户即 shard」简化隔离（每租户独立目录/索引），代价是租户数多时 shard 元数据膨胀——这也是配额存在的原因。

**架构推论：** 「虚拟桶 → 物理」两层映射让扩缩容只搬虚拟桶，代价是路由多一次查表。

**架构推论：** 「恢复时校验 shard 名」把目录名当安全边界，防止恶意备份写任意路径。

**架构推论：** 「错误信息脱敏」避免租户枚举，是安全设计而非功能设计。

**而有一处主核明显更强：分区与快照的系统视图。** PG 有 `pg_inherits`/`pg_partitioned_table`、`pg_locks` 与 `pg_stat_activity` 展示分区布局与会话状态；Weaviate 的 shard 映射只在内存 state 与 disk 目录，缺少统一查询入口。

对 agent 的五条启示：其一，租户隔离可映射为物理分片；其二，两层映射便于扩缩容；其三，恢复路径要校验路径安全；其四，配额只数新增实体；其五，错误信息不能泄露存在性。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `usecases/schema/tenant.go` | `AddTenants` | 租户创建与配额校验 |
| `usecases/schema/tenant.go` | `validateTenants` | 租户名与数量校验 |
| `usecases/schema/tenant.go` | `GetConsistentTenants` | 一致性租户读 |
| `usecases/sharding/state.go` | `State` | 分区/虚拟/物理分片状态 |
| `usecases/sharding/state.go` | `Physical` | 物理分片与副本集合 |
| `usecases/sharding/state.go` | `InitState` | 初始分片状态构造 |
| `usecases/sharding/state.go` | `Shard` | 按租户或 objectID 路由 |
| `usecases/sharding/state.go` | `ValidateShardNames` | 恢复时路径安全校验 |
| `usecases/sharding/state.go` | `AdjustReplicas` | 副本数调整 |
| `usecases/schema/handler.go` | `Handler` | schema 控制面处理器 |
| `usecases/schema/handler.go` | `GetConsistentSchema` | 一致性 schema 读 |

## 参考

- [Weaviate 源码：usecases/sharding/state.go](https://github.com/weaviate/weaviate/blob/main/usecases/sharding/state.go)
- [Weaviate 文档：Multi-tenancy](https://docs.weaviate.io/weaviate/manage-data/multi-tenancy)
- [PostgreSQL 分区文档](https://www.postgresql.org/docs/current/ddl-partitioning.html)
- [Consistent Hashing 论文](https://dl.acm.org/doi/10.1145/3448016.3457551)

## 与主核 / AI 的关系

多租户与分片状态与主核（多模态数据库内核 `engine/db/`）在「**数据归属如何映射到物理位置**」这个问题上同构。

**其一，租户即 shard vs LIST 分区。** `PartitioningEnabled` 时按租户名直接定位 physical shard，对应 PG 的 `PARTITION BY LIST` 按租户键分区。

**其二，虚拟桶 vs 一致性哈希路由。** `murmur3` + `virtualByToken` 对应分布式 PG 分片的 hash 桶映射。

**其三，恢复校验 vs `pg_locks`/路径安全。** `ValidateShardNames` 防止备份里的非法 shard 名落盘，对应 PG 对 relations 文件名的严格校验。

**其四，配额 vs `pg_database` 与 resource group。** `MaxTenantsPerCollection` 对应 PG 对数据库/角色数的资源限制。

**其五，一致性读 vs `pg_settings` 的同步提交。** `GetConsistentTenants(consistency bool)` 对应 PG 的 `synchronous_commit` 与 standby 一致性查询。

**而有一处主核明显更强：分区与快照可查询。** PG 的 `pg_partitioned_table`/`pg_inherits`、`pg_locks`、`pg_stat_activity` 提供系统级视图；Weaviate 的 shard 映射只在内存 state 与目录。

对 agent 的五条启示：其一，租户隔离映射为物理分片；其二，两层映射便于扩缩容；其三，恢复路径校验路径安全；其四，配额只数新增；其五，错误信息不泄露存在性。
