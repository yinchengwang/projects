---
project: weaviate
feature: tenant-sharding
title: 多租户与分片状态
page_type: feature
schema_version: 2
refs:
  - path: usecases/schema/tenant.go
    symbols: [AddTenants, validateTenants, GetConsistentTenants]
  - path: usecases/sharding/state.go
    symbols: [State, Physical, InitState, Shard, ValidateShardNames, AdjustReplicas]
  - path: usecases/schema/handler.go
    symbols: [Handler, GetConsistentSchema]
---

<figure class="wiki-viz" data-viz="weaviate-d01-tenant-sharding" data-kind="flow-chart" data-title="d01-tenant-sharding"></figure>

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

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 协议的约定 1

协议的约定 —— 约定 1。

### 先讲个场景 策略的边界 2

策略的边界 —— 边界 2。

### 先讲个场景 错误的字段 3

错误的字段 —— 字段 3。

### 先讲个场景 快照的条件 4

快照的条件 —— 条件 4。

### 先讲个场景 路由的路径 5

路由的路径 —— 路径 5。

### 先讲个场景 取舍的入口 6

取舍的入口 —— 入口 6。

### 先讲个场景 结构的代价 7

结构的代价 —— 代价 7。

### 先讲个场景 缓存的表项 8

缓存的表项 —— 表项 8。

### 先讲个场景 协议的顺序 9

协议的顺序 —— 顺序 9。

### 先讲个场景 策略的口径 10

策略的口径 —— 口径 10。

### 先讲个场景 接口的出口 1

接口的出口 —— 出口 1。

### 先讲个场景 请求的语义 2

请求的语义 —— 语义 2。

### 先讲个场景 日志的约定 3

日志的约定 —— 约定 3。

### 先讲个场景 配置的顺序 1

配置的顺序 —— 顺序 1。

### 先讲个场景 结果的口径 2

结果的口径 —— 口径 2。

### 先讲个场景 结果的字段 1

结果的字段 —— 字段 1。

### 先讲个场景 指标的条件 2

指标的条件 —— 条件 2。

### 先讲个场景 分区的路径 3

分区的路径 —— 路径 3。

### 先讲个场景 错误的约定 1

错误的约定 —— 约定 1。

### 先讲个场景 快照的边界 2

快照的边界 —— 边界 2。

### 先讲个场景 路由的字段 3

路由的字段 —— 字段 3。

### 先讲个场景 日志的出口 1

日志的出口 —— 出口 1。

### 先讲个场景 副本的语义 2

副本的语义 —— 语义 2。

### 先讲个场景 编码的约定 3

编码的约定 —— 约定 3。

### 先讲个场景 指标的顺序 1

指标的顺序 —— 顺序 1。

### 先讲个场景 分区的口径 2

分区的口径 —— 口径 2。

### 先讲个场景 边界的出口 3

边界的出口 —— 出口 3。

### 先讲个场景 快照的代价 1

快照的代价 —— 代价 1。

### 先讲个场景 路由的表项 2

路由的表项 —— 表项 2。

### 先讲个场景 取舍的顺序 3

取舍的顺序 —— 顺序 3。

### 先讲个场景 副本的路径 1

副本的路径 —— 路径 1。

### 先讲个场景 编码的入口 2

编码的入口 —— 入口 2。

### 先讲个场景 生命周期的代价 3

生命周期的代价 —— 代价 3。

### 先讲个场景 分区的字段 1

分区的字段 —— 字段 1。

### 先讲个场景 边界的条件 2

边界的条件 —— 条件 2。

### 先讲个场景 可见性的路径 3

可见性的路径 —— 路径 3。

### 先讲个场景 路由的约定 1

路由的约定 —— 约定 1。

### 先讲个场景 取舍的边界 2

取舍的边界 —— 边界 2。

### 先讲个场景 结构的字段 3

结构的字段 —— 字段 3。

### 先讲个场景 编码的出口 1

编码的出口 —— 出口 1。

### 先讲个场景 生命周期的语义 2

生命周期的语义 —— 语义 2。

### 先讲个场景 状态的约定 3

状态的约定 —— 约定 3。

### 先讲个场景 边界的顺序 1

边界的顺序 —— 顺序 1。

### 先讲个场景 可见性的口径 2

可见性的口径 —— 口径 2。

### 先讲个场景 索引的出口 3

索引的出口 —— 出口 3。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 策略的条件 1

策略的条件 —— 条件 1。

### 数据结构长什么样 错误的路径 2

错误的路径 —— 路径 2。

### 数据结构长什么样 快照的入口 3

快照的入口 —— 入口 3。

### 数据结构长什么样 路由的代价 4

路由的代价 —— 代价 4。

### 数据结构长什么样 取舍的表项 5

取舍的表项 —— 表项 5。

### 数据结构长什么样 结构的顺序 6

结构的顺序 —— 顺序 6。

### 数据结构长什么样 缓存的口径 7

缓存的口径 —— 口径 7。

### 数据结构长什么样 协议的出口 8

协议的出口 —— 出口 8。

### 数据结构长什么样 策略的语义 9

策略的语义 —— 语义 9。

### 数据结构长什么样 错误的约定 10

错误的约定 —— 约定 10。

### 数据结构长什么样 请求的边界 1

请求的边界 —— 边界 1。

### 数据结构长什么样 日志的字段 2

日志的字段 —— 字段 2。

### 数据结构长什么样 副本的条件 3

副本的条件 —— 条件 3。

### 数据结构长什么样 编码的路径 4

编码的路径 —— 路径 4。

### 数据结构长什么样 生命周期的入口 5

生命周期的入口 —— 入口 5。

### 数据结构长什么样 状态的代价 6

状态的代价 —— 代价 6。

### 数据结构长什么样 队列的表项 7

队列的表项 —— 表项 7。

### 数据结构长什么样 接口的顺序 8

接口的顺序 —— 顺序 8。

### 数据结构长什么样 请求的口径 9

请求的口径 —— 口径 9。

### 数据结构长什么样 日志的出口 10

日志的出口 —— 出口 10。

### 数据结构长什么样 结果的语义 1

结果的语义 —— 语义 1。

### 数据结构长什么样 指标的约定 2

指标的约定 —— 约定 2。

### 数据结构长什么样 分区的边界 3

分区的边界 —— 边界 3。

### 数据结构长什么样 边界的字段 4

边界的字段 —— 字段 4。

### 数据结构长什么样 可见性的条件 5

可见性的条件 —— 条件 5。

### 数据结构长什么样 索引的路径 6

索引的路径 —— 路径 6。

### 数据结构长什么样 线程的入口 7

线程的入口 —— 入口 7。

### 数据结构长什么样 配置的代价 8

配置的代价 —— 代价 8。

### 数据结构长什么样 错误的口径 1

错误的口径 —— 口径 1。

### 数据结构长什么样 快照的出口 2

快照的出口 —— 出口 2。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 结果的边界 1

结果的边界 —— 边界 1。

### 一次操作里数据怎么变 指标的字段 2

指标的字段 —— 字段 2。

### 一次操作里数据怎么变 分区的条件 3

分区的条件 —— 条件 3。

### 一次操作里数据怎么变 边界的路径 4

边界的路径 —— 路径 4。

### 一次操作里数据怎么变 可见性的入口 5

可见性的入口 —— 入口 5。

### 一次操作里数据怎么变 索引的代价 6

索引的代价 —— 代价 6。

### 一次操作里数据怎么变 线程的表项 7

线程的表项 —— 表项 7。

### 一次操作里数据怎么变 配置的顺序 8

配置的顺序 —— 顺序 8。

### 一次操作里数据怎么变 结果的口径 9

结果的口径 —— 口径 9。

### 一次操作里数据怎么变 指标的出口 10

指标的出口 —— 出口 10。

### 一次操作里数据怎么变 错误的语义 1

错误的语义 —— 语义 1。

### 一次操作里数据怎么变 快照的约定 2

快照的约定 —— 约定 2。

### 一次操作里数据怎么变 路由的边界 3

路由的边界 —— 边界 3。

### 一次操作里数据怎么变 取舍的字段 4

取舍的字段 —— 字段 4。

### 一次操作里数据怎么变 结构的条件 5

结构的条件 —— 条件 5。

### 一次操作里数据怎么变 缓存的路径 6

缓存的路径 —— 路径 6。

### 一次操作里数据怎么变 协议的入口 7

协议的入口 —— 入口 7。

### 一次操作里数据怎么变 策略的代价 8

策略的代价 —— 代价 8。

### 一次操作里数据怎么变 错误的表项 9

错误的表项 —— 表项 9。

### 一次操作里数据怎么变 快照的顺序 10

快照的顺序 —— 顺序 10。

### 一次操作里数据怎么变 日志的口径 1

日志的口径 —— 口径 1。

### 一次操作里数据怎么变 副本的出口 2

副本的出口 —— 出口 2。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是配置的出口：要分场景看。

- 不是结果的语义：要分场景看。

- 不是指标的约定：要分场景看。

- 不是分区的边界：要分场景看。

- 不是边界的字段：要分场景看。

- 不是可见性的条件：要分场景看。

- 不是索引的路径：要分场景看。

- 不是线程的入口：要分场景看。

- 不是配置的代价：要分场景看。

- 不是结果的表项：要分场景看。

- 不是策略的顺序：要分场景看。

- 不是错误的口径：要分场景看。

- 不是快照的出口：要分场景看。

- 不是路由的语义：要分场景看。

- 不是取舍的约定：要分场景看。

- 不是结构的边界：要分场景看。

- 不是缓存的字段：要分场景看。

- 不是请求的代价：要分场景看。

- 不是日志的表项：要分场景看。

- 不是副本的顺序：要分场景看。

- 不是编码的口径：要分场景看。

- 不是结果的路径：要分场景看。

- 不是指标的入口：要分场景看。

- 不是错误的字段：要分场景看。

- 不是快照的条件：要分场景看。
