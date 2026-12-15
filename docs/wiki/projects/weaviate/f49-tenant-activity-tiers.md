---
project: weaviate
feature: tenant-activity-tiers
title: 多租户 Tenant：活动状态与冷热分层
page_type: feature
schema_version: 2
refs:
  - path: entities/models/tenant.go
    symbols: [TenantActivityStatusACTIVE, TenantActivityStatusHOT, TenantActivityStatusCOLD, TenantActivityStatusFROZEN]
  - path: entities/schema/multi_tenancy.go
    symbols: [MultiTenancyEnabled, AutoTenantActivationEnabled, ActivityStatus, TenantIsFrozenOrFreezing]
  - path: usecases/schema/tenant.go
    symbols: [convertNewTenantNames]
  - path: usecases/schema/manager.go
    symbols: [OptimisticTenantStatus, activateTenantIfInactive, ActivateTenants, DeactivateTenants]
  - path: cluster/router/router.go
    symbols: [tenantExistsAndIsActive]
  - path: adapters/repos/db/multitenancy/validator.go
    symbols: [multiTenantValidator, ValidateTenants, validateTenantStatus]
  - path: adapters/repos/db/migrator_shard_status_ops.go
    symbols: [frozen, freeze, unfreeze]
  - path: adapters/repos/db/index.go
    symbols: [readLocalShards, inactiveTenant, shardForStatusRead]
---

# 多租户 Tenant：活动状态与冷热分层

## 先讲个场景

你运营一个多租户 SaaS，同一个 Collection 里存着上万个租户的数据。绝大多数租户一个月才被访问一次，但每个租户在磁盘上都有自己的一组 LSMKV 桶、倒排段和向量索引——如果全部常驻内存，光是打开文件、加载索引就要耗尽节点资源。Weaviate 的做法是把租户做成"逻辑隔离的一组分片"，再给每个租户一个活动状态：正在用的标成 HOT（新 API 叫 ACTIVE），分片常驻内存可直接查；闲置的降为 COLD（INACTIVE），本地分片关闭、数据留在磁盘；更冷的可以 FROZEN（OFFLOADED），分片文件整个卸载到远端对象存储，本地只留元数据。当你再去查一个 COLD 租户，查询不会直接命中——路由层先做租户状态校验，发现不是 HOT 就报 `tenant not active`；若集合开了自动激活，则先发一次租户状态更新把 COLD 拉回 HOT，分片重新加载，查询才继续。这一页要讲清的正是这条冷热分层链路：状态有哪些、状态存在哪、分片在每层实际处于什么形态、访问冷租户为什么要多绕一步，以及自动激活在什么时候替你补上这一步。

## 一句话职责

多租户活动状态把每个租户当成一组逻辑分片，用 `HOT/COLD/FROZEN`（新名 `ACTIVE/INACTIVE/OFFLOADED`）三档加 `FREEZING/UNFREEZING` 等过渡态描述分片驻留层级；状态存在分片物理信息里，查询经 `tenantExistsAndIsActive` / `multiTenantValidator` 校验只放行 HOT，`Migrator.freeze/unfreeze` 负责分片关闭、上传云端与重新加载，自动激活可把非 HOT 租户在访问时拉回 HOT。

## 机制是什么

### 它解决什么

**第一，用状态换资源占用。** 每个租户的数据落在一组物理分片上，分片的 `Status` 字段直接对应驻留层级：HOT 分片由 `readLocalShards` 放进 `open` 列表常驻，COLD 分片放进 `cold` 列表不加载，FROZEN 分片连本地目录都没有——`readLocalShards` 的注释明说 "a frozen tenant has no dir, it is prepared when it loads after unfreezing"。于是"冷租户省的是什么"有了具体答案：HOT 占的是内存（分片对象、向量索引、memtable），COLD 释放内存但保留磁盘文件，FROZEN 连磁盘也交给远端存储，本地只剩 RAFT schema 中的一条物理分片记录。

**第二，用一道校验挡住冷数据访问。** 多租户请求必须带 tenant 参数，`multiTenantValidator.ValidateTenants` 从 schema 批量取租户状态，逐个走 `validateTenantStatus`：状态为空报租户不存在，非 HOT 报 `ErrTenantNotActive`。路由层 `tenantExistsAndIsActive` 做同样的判定——状态不等于 `TenantActivityStatusHOT` 就返回 `tenant not active`。两处校验一前一后，保证 COLD/FROZEN/FREEZING 租户不会被当成在线分片直接查，避免访问一个已经关闭或根本不在本地的数据结构。

**第三，用过渡态管住迁移中的竞态。** 从 HOT 到 FROZEN 不是瞬间完成：先置 `FREEZING`，`Migrator.freeze` 对分片做 `HaltForTransfer`、上传云端，成功后由 RAFT 提交把状态推到 FROZEN；任何一步失败则提交 `OP_ABORT` 把状态恢复成 freeze 前记录的样子。反向的 `unfreeze` 先置 `UNFREEZING`，下载云端数据、采纳迁移记录，成功后从云端删除副本。`metaClass.UpdateTenants` 明确禁止在 FREEZING/UNFREEZING 期间乱改状态（"cannot change status to ..."），并阻止有副本迁移中的租户变更状态——这些过渡态是"分片正在搬家，别动它"的门闩。

### 它不解决什么

**不把租户数据混在一起。** 活动状态只管驻留层级，不管隔离：每个租户仍是一组独立物理分片，靠 tenant 名路由。状态变化不改变数据归属，只改变这份数据在内存/磁盘/云端的落点。

**不保证冷租户查询必然成功。** 默认行为是拒绝（not active）；只有集合开了 `AutoTenantActivation`，`OptimisticTenantStatus` 才走 `activateTenantIfInactive` 把非 HOT 租户隐式拉回 HOT。关闭这个开关时，应用必须自己先显式激活，否则一直拿到 `tenant not active`。

**不把 FROZEN 数据留在本地。** 与 COLD 不同，FROZEN 的本地分片会被 `frozen()` 真正 `LoadAndDelete` 并 `shard.drop()`，目录也被 `os.RemoveAll` 清掉；云端模块没启用时 `freeze` 直接报 "offload to cloud module is not enabled"。想用冷热分层中的"卸载"档，必须配 offload 模块。

### 上下游是谁

- **API/模型层**：`entities/models/tenant.go` 定义 10 个状态常量与枚举校验，新名 `ACTIVE/INACTIVE/OFFLOADED` 与旧名 `HOT/COLD/FROZEN` 并存，`convertNewTenantNames` 把新名映射成代码内部沿用的旧名。
- **Schema 层**：`usecases/schema/manager.go` 的 `OptimisticTenantStatus` / `activateTenantIfInactive` / `ActivateTenants` / `DeactivateTenants` 提供读写状态的入口；`cluster/schema/meta_class.go` 的 `UpdateTenants` 在 RAFT 状态机上执行跃迁并守住过渡态。
- **路由层**：`cluster/router/router.go` 的 `tenantExistsAndIsActive` 在选址前校验 HOT；`adapters/repos/db/multitenancy/validator.go` 在 DB 操作前再校验一次。
- **存储层**：`adapters/repos/db/migrator_shard_status_ops.go` 的 `freeze/frozen/unfreeze` 真正关分片、传云端、重加载；`index.go` 的 `readLocalShards` / `inactiveTenant` / `shardForStatusRead` 按状态决定分片是否打开、是否延迟加载。

<figure class="wiki-viz" data-viz="weaviate-tenant-activity-layers" data-kind="layer-graph" data-title="租户从热到冷的活动状态冷热分层图"></figure>

## 数据结构长什么样

### 十档状态与新旧名映射

`entities/models/tenant.go` 的 `Tenant` 枚举有十档：`ACTIVE`、`INACTIVE`、`OFFLOADED`、`OFFLOADING`、`ONLOADING` 是新命名，`HOT`、`COLD`、`FROZEN`、`FREEZING`、`UNFREEZING` 是兼容旧名。`convertNewTenantNames`（`usecases/schema/tenant.go`）把 ACTIVE→HOT、INACTIVE→COLD、OFFLOADED→FROZEN，其余原样返回——所以往代码深处走，看到的仍是 HOT/COLD/FROZEN 这套老名字。`ActivityStatus(status)` 还有个归一化：空字符串当作 HOT，这让非多租户集合（分片没有 tenant status）天然被视为在线。这张分层图要把三档驻留层级画清楚：HOT=内存、COLD=磁盘、FROZEN=云端，过渡态作为层间箭头。

### 状态存在哪：分片物理信息

状态不是独立表，而是存在分片物理结构里：`usecases/schema/manager.go` 读 `ss.Physical[tenant]` 拿 `t.Status`；`cluster/schema/meta_class.go` 的 `UpdateTenants` 拿 `m.Sharding.Physical[requestTenant.Name]` 做对照和更新。`sharding.State` 的 `Physical` 映射以租户名为键，每条 `Physical` 带 `Status`、`BelongsToNodes` 等字段。`Physical.ActivityStatus()` 内部调 `schema.ActivityStatus(p.Status)` 做空值归一化——这就是 `IsLocalOpenPhysical` 判定"分片是否保持打开"的依据：本节点是副本且状态为 HOT 才打开。

### 过渡态的登记结构

FREEZING/UNFREEZING 期间，RAFT schema 要记住"在途操作的目标状态"，否则半路来的状态变更无法判断该放行还是拒绝。`metaClass.UpdateTenants` 用 `ShardProcesses[shardProcessID(name, ACTION_UNFREEZING)]` 查在途 unfreeze 进程的目标状态，只放行与之相符的请求；FREEZING 则只接受 FROZEN 作为终态。`Migrator.freeze` 每租户记录 `PreFreezeStatus`（freeze 前状态），ABORT 时恢复它，注释明确"schema 在记录前已归一化，这里永不为空"，万一为空则记 error 并回退 HOT。这些结构让冷热迁移可回滚、可查在途。

### 冷分片的形态与卸载标记

`Index.readLocalShards` 把本地物理分片分两路：`ForEachLocalOpenPhysical` 收集 HOT 的 `open`，状态为 COLD 的收集到 `cold`。COLD 分片目录仍在本地，只是不加载。`LazyLoadShard` 是另一种"HOT 但未驻留"的形态：`shardForStatusRead` 发现 shard 是 `*LazyLoadShard` 且 `currentShard() == nil` 时返回 `cold=true`，表示"状态 HOT、分片还没物化"，需要时再懒加载。`Index.inactiveTenant` 则直接读物理状态 `!= HOT` 判为 inactive。三张图要区分：COLD 是状态冷、目录在本地；FROZEN 是状态冷、目录已卸载；LazyUnloaded 是状态热但暂时未加载——三者别混为一谈。

### 在途凭证与迁移映射

FREEZING/UNFREEZING 期间多出来的不是租户数据，而是两张内存映射：`ShardProcesses` 以 `shardProcessID(name, action)` 为键存每个副本节点的 `TenantsProcess`（含操作码 OP_START/OP_DONE/OP_ABORT 与目标状态），`preFreezeStatuses` 记下 freeze 前状态供 ABORT 恢复。unfreeze 还要一张 `newToOld` 节点映射，把重算后的新节点对上原来的旧节点——数据要从哪个节点下载全靠它。这些结构都不落盘，是 RAFT apply 期间的内存凭证，进程重启后靠 schema 里已经推进的状态和重新下发的 process 对齐。看 `metaClass.freeze/unfreeze` 时记住这点：它们改的是"状态 + 凭证"，不碰实际分片文件，真正的数据搬运由 DB 层的 `Migrator` 完成。

### 状态判定在四层的复用

同一个 `Physical.Status` 被四层反复读取：RAFT schema 层用它决定跃迁分支，路由层 `tenantExistsAndIsActive` 用它放行 HOT，DB 校验层 `validateTenantStatus` 用它挡非 HOT，`Index.inactiveTenant` / `readLocalShards` 用它决定分片是否打开。正因为判定源单一，冷热分层才不会出现"路由以为在线、分片其实已关"的不一致。`ActivityStatus("")` 把空值归一成 HOT 则让单租户分片无差别地走同一套判定——这是理解"为什么非多租户集合不需要 tenant 状态"的关键。

<figure class="wiki-viz" data-viz="weaviate-tenant-unload-state-diff" data-kind="state-diff" data-title="租户激活与卸载时分片状态的差异对照图"></figure>

## 怎么实现的

### 第 1 步：解析新旧状态名

用户 REST/gRPC 传入的 tenant status 先经 `convertNewTenantNames`：ACTIVE→HOT、INACTIVE→COLD、OFFLOADED→FROZEN，其余原样返回。这样内部一切判定都以 HOT/COLD/FROZEN 为准，过渡态 FREEZING/UNFREEZING 也一样直通。`entities/models/tenant.go` 里 `init()` 把十个状态名装进 `tenantTypeActivityStatusPropEnum`，`validateActivityStatusEnum` 用 `validate.EnumCase` 做大小写匹配的枚举校验，非法值在模型解码期就被拦下，不会流到 RAFT 层。值得注意的是 `ActivityStatus(status)` 对空串的归一化：非多租户集合的物理分片没有 tenant status，读出来是空串，这个函数把它当 HOT，于是单租户分片天然被视为在线，`IsLocalOpenPhysical` 才能统一判定"本节点是副本且状态 HOT 就打开分片"，不必为单租户另开一条分支。

### 第 2 步：RAFT 状态机执行跃迁

`metaClass.UpdateTenants` 是状态变更的真正入口。它遍历请求的每个 tenant，拿 `m.Sharding.Physical[name]` 取旧状态做分支：状态相同就 `continue`；旧状态是 FREEZING 时只接受 FROZEN 作为终态，其余变更报 `ErrTenantTransitionalState`，注释写明这是为了防止 UNFREEZE 在 freeze goroutine 完成前被触发、导致永久数据丢失；旧状态是 UNFREEZING 时，从 `ShardProcesses[shardProcessID(name, ACTION_UNFREEZING)]` 查在途进程的目标状态，只放行与之相符的请求。接着用 `TenantIsFrozenOrFreezing(old)` 与 `requestedToFrozen` 组合出迁移方向：已 FROZEN 且目标非 FROZEN 走 `unfreeze`，目标 FROZEN 且之前非 FROZEN 走 `freeze` 并把旧状态记进 `preFreezeStatuses`。最后还有一道副本迁移门闩：若 `replicationFSM.HasActiveReplicationForShard` 为真，TO_COLD/TO_FROZEN/FROM_FROZEN 三类变更都被 `ErrReplicaMovementInProgress` 拦下，要求调用方等搬家结束再重试。

### 第 3 步：FREEZE 的登记——先置 FREEZING 并留下在途凭证

`metaClass.freeze` 本身不碰数据，它只做两件事。其一，按 `shard.BelongsToNodes` 为每个副本节点建一条 `TenantsProcess`，操作码是 `OP_START`， tenant 状态填请求的目标值；其二，把请求里的状态改写成 `types.TenantActivityStatusFREEZING`，并把这份 process 映射存进 `ShardProcesses`，键是 `shardProcessID(name, ACTION_FREEZING)`。于是 RAFT schema 里租户先停在 FREEZING，DB 层稍后上传完成再回来把状态推到 FROZEN。`metaClass.unfreeze` 是镜像流程：它不仅登记在途凭证，还重新算分片落点——`GetPartitions(req.ClusterNodes, []string{name}, ReplicationConfig.Factor)` 给出新节点集合，把 `p.Status` 置为 UNFREEZING、`p.BelongsToNodes` 换成新节点，并构造 `newToOld` 映射记录"新节点从哪个旧节点下载"。副本数增加时新节点超过旧节点的部分不建下载任务，交给复制客户端在数据落地后补副本。

### 第 4 步：DB 层 freeze——关分片并上传云端

`Migrator.freeze` 起手检查 cloud 与 cluster 都存在，缺一个就往 `ErrorCompounder` 里加错并返回——这就是为什么没配 offload-s3 模块时 FROZEN 根本用不了。每个租户在 `enterrors.NewErrorGroupWrapper` 的并发组里执行：先拿 `idx.backupLock.RLock(name)` 与 `idx.shardCreateLocks.Lock(name)`，再用 `idx.GetShard(ctx, name)` 取本地分片；若错误是 `errAlreadyShutdown` 说明分片已经关了，允许继续（常见于原本就是 COLD 的租户），其他错误则算失败。拿到分片后调 `shard.HaltForTransfer(ctx, true)` 冻结写入，随后 `m.cloud.Upload(ctx, class, name, m.nodeId)` 把数据传到远端对象存储。每一步出错都会走同一套失败路径，成功则以 `TenantActivityStatusFROZEN` + `OP_DONE` 提交回 RAFT。

### 第 5 步：freeze 的失败回滚不能省

`Migrator.freeze` 的回滚设计是这页最值得学的一段。每个租户进来第一件事是取 `PreFreezeStatus` 作为"要恢复成什么"——schema 在记录前已归一化，所以它理论上是 HOT/COLD/FROZEN 之一；万一为空，代码打一条 error 日志并回退成 HOT。闭包 `restoreAfterAbort` 负责撤销已经发生的副作用：若本地分片存在且已经 `HaltForTransfer`，就调 `idx.resumeAfterAbortedOffload(ctx, name)` 把分片从传输冻结状态恢复。GetShard 出错、HaltForTransfer 出错、Upload 出错三条路径都构造 `OP_ABORT` 的 `TenantsProcess`（状态填 originalStatus）并提交 `UpdateTenantsProcess`，让 RAFT 把租户状态还原。这样"冻结中"不是一个不可返回的黑洞：要么成功变成 FROZEN 且云端有副本，要么原样退回可继续读写的状态。

### 第 6 步：FROZEN 的本地清理——从内存和磁盘同时撤走

状态推到 FROZEN 之后，`Migrator.frozen` 做真正的本地清理。它在并发组里对每个租户先拿备份读锁与分片创建锁，然后 `idx.shards.LoadAndDelete(name)`：如果本地还有分片对象，调 `shard.drop()` 关闭并释放它；如果已经没有（典型情况是租户此前就是 COLD，目录还在但分片没打开），就 `os.RemoveAll(idx.path()+"/"+name)` 直接删掉本地目录，再调 `lsmkv.GlobalBucketRegistry.RemoveByPrefixes(shardPathLSM(...))` 把对应桶从全局注册表注销。这就是"冷租户卸载到底省了什么"的源码答案：FROZEN 既没有驻留的分片对象，也没有本地 LSMKV 目录，只剩 RAFT schema 中 `Physical` 里那条带 FROZEN 状态的记录。`index.go` 的 `readLocalShards` 也印证了这点：它只把 HOT 分片收进 `open`、把 COLD 分片收进 `cold`，注释明确 frozen 租户没有目录，要等 unfreeze 时才准备。

### 第 7 步：UNFREEZE 的落点重算与凭证发布

反向的 `metaClass.unfreeze` 比 freeze 复杂，因为数据要回到哪组节点可能已经变了。它先用 `GetPartitions` 按当前成员表的 `StorageCandidates` 与复制因子重算分区，拿不到新节点就把该租户的请求置 nil 并报错；拿到后把 `p.Status` 设为 UNFREEZING、`p.BelongsToNodes` 改成新节点集合，并构建 `newToOld` 映射——新节点按排序后的下标对应旧节点，多出来的新节点不安排下载。每个新节点得到一条 `OP_START` 的 `TenantsProcess`，其中状态填用户原本请求的 HOT 或 COLD（注释明确"keeps the requested state ACTIVE/INACTIVE in memory"）。也就是说 UNFREEZING 只是一个过渡态，真正要回到 HOT 还是 COLD 早已记在凭证里，DB 层完成后按它提交终态。

### 第 8 步：DB 层 unfreeze——下载、采纳迁移记录、删云端副本

`Migrator.unfreeze` 从请求名里按 `#` 拆出 `name#nodeID`——`#` 是 RAFT 传进来的分隔符，用来告诉下载方"数据原本在哪个节点"，注释说明节点 ID 可能在重分配后变化，所以不能直接信本地记录。拿不到两段就构造 ABORT 报 "can't detect the old node name"。下载前先 `discardHashtree()` 用 `os.RemoveAll(idx.shardPathHashTree(name))` 删掉可能残留的 hashtree 快照，注释指出快照会被加载时原样信任，因此两腿都不能留。随后 `m.cloud.Download(ctx, class, name, nodeID)` 拉数据，成功再调 `AdoptArrivedMigrationRecords(idx.path(), name, m.nodeId, nodeID)` 采纳迁移记录；若返回 refusal 字符串，说明这份数据带有节点迁移痕迹不能直接用，代码把它记进 `setAside` 计数并打一条包含样例的 Warn，但不妨碍其余租户成功。全部成功后，成功的进程写成 `OP_DONE`，另起 goroutine 提交 `UpdateTenantsProcess`，最后遍历成功集合逐个 `m.cloud.Delete` 删掉云端副本——本地回迁完成才删远端，顺序不能反。

### 第 9 步：访问时的两道状态校验

请求进来先过两道校验。路由层的 `tenantExistsAndIsActive(tenantStatus, tenant)` 查状态 map：租户不在 map 里返回 `ErrTenantNotFound`，状态不等于 `TenantActivityStatusHOT` 返回 `ErrTenantNotActive`，两者都包成 `objects.NewErrMultiTenancy`。DB 层的 `multiTenantValidator.ValidateTenants` 再做一次：先要求所有 tenant 参数非空，接着 `deduplicateTenants` 去重，再一次 `TenantsShardsStatus` 批量取回状态，逐个走 `validateTenantStatus`——状态为空且类不存在报类未找到，状态为空但类存在报租户不存在，非 HOT 报 not active。两道校验位置不同：一个在选副本前，一个在 DB 操作前；结论一致：只有 HOT 可查。对应用来说这意味着 COLD/FROZEN 租户的查询不是"返回空"，而是明确报错。

### 第 10 步：自动激活的快路径与慢路径

集合开了 `AutoTenantActivation` 后，访问冷租户可以少写一次显式激活。`OptimisticTenantStatus` 先走快路径：从 `schemaReader.Read` 里读 `ss.Physical[tenant]`，若状态正好是 HOT 就直接返回，连 leader 查询都不发。若状态非 HOT 且 `allowImplicitActivation` 为真，才落到慢路径 `TenantsShardsStatus`；随后 `activateTenantIfInactive` 把所有非 HOT 租户填进一个 `UpdateTenantsRequest`，打上 `ImplicitUpdateRequest: true`，`ClusterNodes` 用 `membership.StorageCandidates()`，经 `schemaManager.UpdateTenants` 提交；成功后把本地 status map 里这些租户改成 HOT 再返回。`AllowImplicitTenantActivation` 读 `AutoTenantActivationEnabled` 决定是否走这条路。注意快慢路径的分界：HOT 请求零额外开销，冷请求才付一次 RAFT 写入与后续分片加载的代价——这正是"访问冷租户慢一拍"在代码里的位置。

### 第 11 步：自动创建与自动激活是两个独立开关

`entities/schema/multi_tenancy.go` 里 `MultiTenancyConfig` 有三个布尔开关，容易混：`Enabled` 决定集合是否多租户；`AutoTenantCreation` 决定是否允许写入时自动建不存在的租户；`AutoTenantActivation` 决定是否允许访问时把非 HOT 租户隐式拉回 HOT。`singleTenantValidator.ValidateTenants` 对未开多租户的集合要求 tenant 参数必须为空，否则报 "multi-tenancy disabled, but request was with tenant"；`multiTenantValidator` 则反过来要求必须带 tenant。三个开关的组合决定了"租户不存在/不活跃时"是报错、代建还是代激活，排查线上行为时先把这三个值看清楚，比猜引擎行为快得多。

### 第 12 步：退出活跃态的租户与重建索引

状态变更还会牵动维护任务。`cluster/schema/manager.go` 的 `tenantsTransitioningAwayFromActive` 扫描一批租户，把 INACTIVE/OFFLOADED/OFFLOADING/FROZEN/FREEZING/COLD 都列为"正在离开活跃态"，重建索引时据此跳过那些数据即将不可在本地访问的租户，避免在 bucket 与 schema 倒置的窗口里出错。`SchemaManager.HasFrozenTenants` 用 `TenantIsFrozenOrFreezing` 判断集合是否有云端租户，删除集合时 `DeleteClassFromDB(class, hasFrozen)` 把这个标志带下去，好让删除路径知道要不要清云端副本。最后 `Index.inactiveTenant` 在每次按名取分片时读一次物理状态，`!= HOT` 就视为 inactive——状态机、路由、维护任务、分片访问四层都读同一个 `Physical.Status`，这是整个冷热分层能保持一致的根本原因。

### 第 13 步：租户名如何变成分片名

前面反复说"每个租户是一组分片"，落到路由代码里其实是一次很朴素的改名。`cluster/router/router.go` 的 `tenantShard(shard, tenant)` 在多租户模式下把租户名直接当分片名：若调用方没显式给 shard，就用 tenant 覆盖它。读、写两条建计划路径都在最开头调 `params.Shard = tenantShard(params.Shard, params.Tenant)`，之后所有副本选址、一致性级别校验都只看这个派生出来的 shard 名。这意味着租户隔离不是靠一张额外的"租户→分片"映射表，而是约定"分片名 == 租户名"——一个租户对应一组物理分片，分片键就是它的名字。这个约定解释了为什么 schema 里 `Physical` 映射以租户名为键：路由层算出的分片名与 schema 里的键天然是同一个字符串，`tenantExistsAndIsActive` 拿 tenant 去查 status map 才能一次命中。理解了这层改名，"多租户 = 逻辑隔离的一组分片"就不再是抽象描述，而是 `tenantShard` 一行赋值加上 `Physical[tenant]` 一次查表的结果。冷租户激活前后，分片名始终是租户名，变的只是这个名对应的分片是打开、关闭还是已从本地卸载——名称稳定而驻留可变，正是分层能对上层查询透明的前提。

<figure class="wiki-viz" data-viz="weaviate-tenant-activation-flow" data-kind="flow-chart" data-title="访问租户时按活动状态决定是否先激活的分叉图"></figure>

## 一次操作里数据怎么变

一次带 `tenant: "acme"` 的多租户查询：

| 阶段 | 数据结构 / 调用 | 关键点 |
|---|---|---|
| 状态解析 | `convertNewTenantNames(ACTIVE) → HOT` | 内部统一用旧名 |
| 乐观检查 | `OptimisticTenantStatus` 读 `Physical[acme].Status` | HOT 直接放行 |
| 冷租户校验 | `validateTenantStatus` / `tenantExistsAndIsActive` | 非 HOT 报 tenant not active |
| 自动激活 | `activateTenantIfInactive` → `UpdateTenants(HOT)` | 仅在开关打开时发生 |
| 分片装载 | `readLocalShards` 把 acme 放进 open | COLD 不加载，FROZEN 无本地目录 |
| 查询缓存 | `LazyLoadShard.currentShard()==nil` → cold=true | 热状态也可能尚未物化 |

### 为什么访问冷租户"慢一拍"

冷租户的额外成本有两层。第一层是状态跃迁：COLD→HOT 要经 RAFT 提交 `UpdateTenants`，FROZEN→HOT 还要先从云端 `Download` 数据、`AdoptArrivedMigrationRecords`、删云端副本，这些是网络与共识开销。第二层是分片装载：状态变 HOT 后，`readLocalShards` 才会把分片列入 open，`shardForStatusRead` 才允许 `preventShutdown` 拿住它；若是 `LazyLoadShard`，第一次读还要等懒加载把 `currentShard()` 从 nil 变成真实分片。所以"慢一拍"不是查询引擎变慢，而是前面多了状态同步与数据回迁。

### 冷租户变成 HOT 后，谁负责重新打开分片

状态提交成功只是第一步：RAFT 把 `Physical.Status` 改成 HOT 后，本地 DB 需要一次"按新状态重建分片列表"的动作才会真正打开分片。启动时 `readLocalShards` 遍历物理分片，HOT 进 open、COLD 进 cold；运行中 `Index` 收到租户状态变更通知后走对应的加载路径。这里有个细节值得注意：`shardForStatusRead` 用 `shardCreateLocks.TryRLock` 与 `LazyLoadShard` 配合，若一个暖身或激活正持有写锁，它会返回 `errShardBusy`（一个 422，让调用方去问别的副本），而不是阻塞等待。也就是说"激活完成"与"分片可读"之间可能存在极短的窗口，这段窗口里请求会被 422 推给其他副本，而不是卡死。理解这一点，排查"刚激活就偶尔报 422"时才不会误判成激活失败。

### HOT/COLD/FROZEN 与 ACTIVE/INACTIVE/OFFLOADED 的关系

这不是六档状态，而是三档的两个名字。`convertNewTenantNames` 把新名映射到旧名，代码内部只认 HOT/COLD/FROZEN；API 文档里用新名是为了语义清晰（ACTIVE 比 HOT 更像"可查询"）。FREEZING/UNFREEZING 是过渡态，新名对应 OFFLOADING/ONLOADING。读源码时看到一个枚举值，先过一遍这张映射表，否则会把 ACTIVE 与 HOT 当成两种状态。

### 过渡态为什么不能乱改

`metaClass.UpdateTenants` 的 FREEZING 分支只允许改到 FROZEN，注释写明防止"UNFREEZE 在 freeze goroutine 完成前被触发"导致永久数据丢失；UNFREEZING 分支查在途进程目标状态，只放行相符变更。再加上 `replicationFSM` 的检查，规则可以概括为：分片正在上传/下载或正在迁移副本时，任何会打断它的状态变更都被拒绝，要求调用方稍后重试。这把冷热分层的"移动中"与"稳定驻留"清楚分开。

## 关键取舍

**分层换资源。** HOT 常驻内存换查询零激活延迟；COLD 释放内存但保留磁盘，回热只需本地加载；FROZEN 连磁盘也省，回热要云端下载——越冷越省资源，回热越慢。

**默认拒绝换安全。** 非 HOT 租户默认报 `tenant not active`，避免误查已关闭或未回迁的分片；代价是应用要自己显式激活，或打开 AutoTenantActivation。

**过渡态换可回滚。** FREEZING/UNFREEZING 加 ABORT/OP_DONE 提交让上传失败可回退；代价是一堆状态组合与并发约束，代码里要守住"移动中不可改状态"。

**新名兼容旧名。** API 用 ACTIVE/INACTIVE/OFFLOADED 语义清楚，内部沿用的 HOT/COLD/FROZEN 少改代码；代价是读代码要先过映射表。

## 边界与常见误解

**误解一：以为 ACTIVE 与 HOT 是两种状态。** 不是。`convertNewTenantNames` 把 ACTIVE 映射成 HOT，内部只有 HOT/COLD/FROZEN 三档真状态加过渡态。

**误解二：以为 COLD 租户的数据不在本地。** 在。`readLocalShards` 把 COLD 分片收进 `cold` 列表，只是不加载；目录与文件仍在本地磁盘。

**误解三：以为 FROZEN 只是"更冷的 COLD"。** 不是。`Migrator.frozen` 会把本地分片 `drop()` 并 `os.RemoveAll` 目录，数据已上传云端，本地只剩元数据。

**误解四：以为查 COLD 租户会自动成功。** 默认报错。只有开了 `AutoTenantActivation`，`OptimisticTenantStatus` 才会隐式激活；否则必须显式 `ActivateTenants`。

**误解五：以为 HOT 分片一定已加载进内存。** 不一定。`LazyLoadShard.currentShard() == nil` 时 `shardForStatusRead` 返回 cold=true——状态是 HOT，分片还没物化，属于懒加载情形。

**误解六：以为空状态的分片也不是 HOT。** 反过来。`ActivityStatus("")` 返回 HOT，`IsLocalOpenPhysical` 因此把没有 tenant status 的非多租户分片视为在线。

**误解七：以为 FREEZING 期间可以改成任意状态。** 不行。`metaClass.UpdateTenants` 只接受 FROZEN 作为终态，其他变更报 `ErrTenantTransitionalState`，防止 freeze 未完成就 unfreeze 导致数据丢失。

**误解八：以为 freeze 上传失败后租户就卡在 FREEZING。** 不会。失败时提交 `OP_ABORT` 恢复 `PreFreezeStatus`，并 `resumeAfterAbortedOffload` 撤销 HaltForTransfer，本地分片继续可用。

**误解九：以为副本迁移中也能切 COLD/FROZEN。** 不行。`HasActiveReplicationForShard` 为真时状态变更被 `ErrReplicaMovementInProgress` 拦下，要求迁移完成后重试。

**误解十：以为 offload 模块不配也能用 FROZEN。** 不能。`Migrator.freeze` 起手就检查 `m.cloud == nil`，报 "offload to cloud module is not enabled"。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `entities/models/tenant.go` | `TenantActivityStatusACTIVE` / `HOT` / `FROZEN` | 状态常量与枚举校验 |
| `entities/schema/multi_tenancy.go` | `ActivityStatus` / `AutoTenantActivationEnabled` | 空值归一化与自动激活开关 |
| `usecases/schema/tenant.go` | `convertNewTenantNames` | 新名到内部旧名的映射 |
| `usecases/schema/manager.go` | `OptimisticTenantStatus` / `activateTenantIfInactive` | 读状态与隐式激活 |
| `cluster/router/router.go` | `tenantExistsAndIsActive` | 路由前 HOT 校验 |
| `adapters/repos/db/multitenancy/validator.go` | `multiTenantValidator` / `validateTenantStatus` | DB 操作前租户校验 |
| `adapters/repos/db/migrator_shard_status_ops.go` | `freeze` / `frozen` / `unfreeze` | 关分片、上传云端、回迁 |
| `adapters/repos/db/index.go` | `readLocalShards` / `shardForStatusRead` | 按状态打开/延迟加载分片 |

## 参考

- [Weaviate 文档：多租户](https://docs.weaviate.io/weaviate/manage-data/multi-tenancy)：用户视角的租户创建与状态说明。
- [Weaviate 文档：租户状态与卸载](https://docs.weaviate.io/weaviate/concepts/data#tenant-states)：ACTIVE/INACTIVE/OFFLOADED 的语义。
- [Weaviate 源码：multi_tenancy.go](https://github.com/weaviate/weaviate/blob/main/entities/schema/multi_tenancy.go)：状态归一化的权威实现。

## 与主核 / AI 的关系

多租户冷热分层是"按热度分层驻留"这一经典思想的数据库实现：状态存在分片元数据里，访问路径统一做状态校验，迁移用过渡态加回滚保证安全。对 AI 工程有三条可迁移经验。其一，**隔离与驻留是两个维度**——租户的逻辑隔离靠独立分片，冷热只改变数据落点；agent 系统给每个用户/会话建独立索引时，也该把"隔离边界"与"驻留层级"分开设计。其二，**冷路径要显式化**——默认拒绝 + 可选自动激活，让"访问冷数据要多花一拍"这件事在 API 语义里可见；LLM 工具链调用冷租户时，要么先触发激活，要么把 not active 当作可重试信号，而不是当成空结果。其三，**迁移中的状态要上锁**——FREEZING/UNFREEZING 与副本迁移互斥，避免半迁移状态下改配置导致数据丢失；主核做任何在线迁移、缩容、分层下沉时，都需要这样一组"移动中不可变更"的门闩与可回滚的 ABORT 路径。
