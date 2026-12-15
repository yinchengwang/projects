---
project: weaviate
feature: namespaces-isolation-quota
title: 命名空间 Namespaces：逻辑隔离、授权边界与配额
page_type: feature
schema_version: 2
refs:
  - path: usecases/namespaces/controller.go
    symbols: [Controller, Create, Update, ChangeState, RemoveEntity, StateChange, ValidateName, ValidateHomeNodes, stateTransitions, reservedNames]
  - path: usecases/namespaces/require.go
    symbols: [RequireActive, AdmitDestructiveApply, RequireExisting, RequireAllExisting, stateError]
  - path: usecases/namespaces/shard_decisions.go
    symbols: [ShardsShouldBeOpen, AppliedChangeMayOpenShard, RequireShardLoadable, AdmitReplicationTarget]
  - path: usecases/schema/namespacing/resolver.go
    symbols: [QualifiedName, NamespaceFromQualified, StripQualification, ConfinedNamespace, QualifyRefTarget]
  - path: wl/namespaces/qualifier.go
    symbols: [Prefixing, Qualify, QualifyForCreate, QualifyRefTarget]
  - path: cluster/namespaces/namespaces.go
    symbols: [Manager, Add, Update, ChangeState, RemoveEntity, Snapshot, Restore]
  - path: cluster/schema/manager.go
    symbols: [PreApplyFilter, CollectionLimitEnforced, collectionLimit]
  - path: cluster/store_apply.go
    symbols: [admitPropose, collectionAddLocks]
---

# 命名空间 Namespaces：逻辑隔离、授权边界与配额

## 先讲个场景

一个 Weaviate 集群同时服务两个客户：A 公司把数据放在自己的命名空间 `acme:Products`，B 公司放在 `globex:Products`。两边都有一张叫 Products 的 Collection、都用同一个属性模式、都跑在同样的分片上，但彼此看不见对方的数据，也用不了对方的配额。当 A 公司把自己名下的 Collection 数用满时，它新建集合的请求收到一个限额错误，而 B 公司继续建集合完全不受影响；当 A 公司的命名空间被置为 suspended，A 的查询被挡在准入层，B 的读写照常；A 里的对象想引用 B 里的对象也会被拒绝，因为引用不能跨命名空间。运维还能单独把 A 域暂停、卸载它的分片，等维护完再 resuming 恢复，整个过程 B 域毫无感知。这一页讲清这层隔离是怎么落地的：名字怎么打上命名空间前缀、状态机怎么决定一个域是否服务、授权校验在哪一层拦下越权、以及配额为什么按域单独算而不互相牵连。

## 一句话职责

把集合、别名、用户与 RBAC 角色都按 `<namespace>:<entity>` 限定名归到各自的逻辑域，用 `Controller` 维护 active/suspended/resuming/deleting 四态状态机，用 `RequireActive` / `RequireShardLoadable` 等准入函数在各操作边界拦下非活跃或缺失域的请求，用 `Prefixing` 把调用者约束在自己的域内且禁止跨域引用，用按 namespace 计数的 `collectionLimit` 让一域超限只拒本域。

## 机制是什么

### 它解决什么

**第一，把"同名不同主"变成可寻址的模型。** `namespacing.QualifiedName(namespace, name)` 把命名空间与名字用分隔符拼成 `acme:Products`；`NamespaceFromQualified` 反解出域，`StripQualification` 取出实体短名。一个集合的完整身份是限定名，所以两个客户可以有同名 Collection 而互不冲突。这个限定形式同时用于类、别名、DB 用户与 OIDC 用户名——任何需要按域隔离的实体都走同一套命名。

**第二，让一个域可以被整体暂停而不影响其他域。** `Controller` 维护一张 `namespaces` 表，每个域有 `State` 与 `StateChangeIndex`。`stateTransitions` 表规定合法跃迁：active 可到 suspended 或 deleting；suspended 可到 resuming、active 或 deleting；deleting 是终态。状态翻转通过 Raft 提交，`cluster/namespaces.Manager.ChangeState` 把命令的日志索引记为新的 `StateChangeIndex`，并支持 `ExpectedIndex` 条件防止重放的命令撤销后来的翻转。暂停一个域时，只有该域的分片会被 `suspendsweep` 卸载，其他域不受影响。

**第三，把授权边界做在名字解析层。** `Prefixing.Qualify` 用 `ConfinedNamespace(principal)` 取调用者被约束的域，把裸名字补成限定名；全局 operator 返回空域（不受约束）。`QualifyForCreate` 拒绝没有域的调用者创建资源，`QualifyRefTarget` 拒绝目标指向其他域或没有实体部分的引用。这样越权在"解析名字"这一步就被挡住，不必等到真正读分片时才发现。

### 它不解决什么

**不是物理隔离。** 同一集群的分片文件、LSMKV 桶与向量索引仍共用进程与磁盘；命名空间是逻辑域，靠名字限定与准入校验实现隔离，不是独立的存储实例。

**不是加密或多租户计费系统。** 它提供命名、状态、授权与配额的原语；计费与加密在别的层。集合配额的限制值由 `collectionLimit` 配置提供，命名空间本身不定义具体数字。

**不把 GraphQL 暴露给命名空间集群。** `parse_filters_into_ast.go` 里注释明确：GraphQL 在启用命名空间的集群上被禁用，`ExtractFilters` 传 `namespacing.Disabled` 解析过滤——所以"通过 GraphQL 跨域查询"这条路根本不存在。

### 上下游是谁

- **命名层**：`usecases/schema/namespacing/resolver.go` 提供限定名工具；`wl/namespaces/qualifier.go` 的 `Prefixing` 把它们接到调用者主体上。
- **控制面**：`usecases/namespaces.Controller` 持有状态；`cluster/namespaces.Manager` 是 Raft FSM 适配器，把 `ApplyRequest` 翻成 typed 调用。
- **准入层**：`usecases/namespaces/require.go` 的 `RequireActive` / `AdmitDestructiveApply` 与 `shard_decisions.go` 的分片判定函数在各操作边界查状态。
- **配额层**：`cluster/schema/manager.go` 的 `PreApplyFilter` 在提交前按域计数；`cluster/store_apply.go` 的 `collectionAddLocks` 按域串行化 AddClass，保证计数不会在检查与 apply 之间过期。

<figure class="wiki-viz" data-viz="weaviate-namespaces-isolation-layers" data-kind="arch-layers" data-title="命名空间到集合再到分片的三级隔离分层图"></figure>

## 数据结构长什么样

### 变更请求与四类命令

`cluster/proto/api` 里的四类命令对应命名空间生命周期的四个操作：`AddNamespaceRequest` 带 `Namespace`（名字与 HomeNodes），`UpdateNamespaceRequest` 只改 HomeNodes，`ChangeNamespaceStateRequest` 带目标状态与 `ExpectedStateChangeIndex`，`RemoveNamespaceEntityRequest` 只带名字。`Manager` 对每个命令做 unmarshal 后转调 Controller，错误分类清楚：畸形载荷报 `ErrBadRequest`、未知状态报 `ErrInvalidStateTransition`、域不存在报 `ErrNotFound`。这种 typed 适配让 FSM 层不用理解字节细节，也让 REST 层能把 sentinel 错误映射成 409/404 等状态码——比如重名映射成 409 Conflict，删除中的域重名会带一条区分性的消息。

### Namespace 命令与状态枚举

`cluster/proto/api` 里的 `Namespace` 带 `Name`、`State`、`StateChangeIndex`、`HomeNodes` 等字段；`NamespaceState` 有 active、suspended、resuming、deleting 四态。`AddNamespaceRequest` / `UpdateNamespaceRequest` / `ChangeNamespaceStateRequest` / `RemoveNamespaceEntityRequest` 分别对应创建、改 HomeNodes、翻转状态与删除。`ChangeNamespaceStateRequest.ExpectedStateChangeIndex` 携带条件值，非零时要求当前索引匹配才允许翻转——这是防止延迟重放的命令撤销更晚状态的关键字段。

### Controller 与 Raft FSM 适配器

`Controller` 用 `sync.RWMutex` 保护 `namespaces map[string]*cmd.Namespace`。注释强调并发契约：hashicorp Raft 会从可能与 Apply 并发的 goroutine 调用 Snapshot，所以 Snapshot 里的 RLock 是载荷性的，不能删。`cluster/namespaces.Manager` 自己不持有状态，它把命令 unmarshal 后转调 Controller，并借用 schema、dynusers、rbac 三个 lister 在删除前确认域已空。`Manager.Snapshot` 序列化整张表，`Restore` 装回；装回时对比前后名字，把快照里已删掉的域的指标序列也清掉——follower 若落后到日志被压缩，INSTALL 快照后不会收到那些 RemoveEntity 命令，这一步保证指标不残留。

### 保留名与合法跃迁

`reservedNames` 列出 admin、system、default、internal、weaviate、global、public，创建时被拒绝；名字的语法校验交给 `entschema.ValidateNamespaceNameSyntax`，避免在包之间形成导入环。`stateTransitions` 是一张 exhaustive 表，`IsKnownState` 用它判断状态是否本二进制认识——认识不了就拒绝，而不是当成 active 读。`ShardsShouldBeOpen` 等分片判定函数对每个状态都有显式 case 且没有 default 分支，新增状态时穷举 lint 会失败，逼迫开发者显式决定新状态的分片行为。

### 准入函数的语义分工

`RequireActive` 只对 active 放行，其余状态返回各自的状态错误；`AdmitDestructiveApply` 额外放行 deleting，好让清理级联能继续清空域；`RequireExisting` 放行 active/suspended/resuming，但不放行 deleting，因为 Restore 需要保留挂起域的行；`RequireShardLoadable` 拒绝 resuming，因为恢复中的域只有恢复流程自己能加载分片。四个函数覆盖"读、写、恢复、加载"四类操作边界，彼此不能互换。

### 配额字段与计数

`SchemaManager` 的 `collectionLimit func() int` 返回每个命名空间的集合上限，负值表示不限；`CollectionLimitEnforced()` 判断它是否生效。`PreApplyFilter` 对 `TYPE_ADD_CLASS` 用 `s.schema.CollectionsCount(namespacing.NamespaceFromQualified(req.Class))` 取该域的计数，达到上限就返回 `usagelimits.NewLimitExceededError`；`TYPE_ADD_TENANT` 则按集合计租户。`RESTORE_CLASS` 不受限。`classCountByNamespace` 在 addClass 与删除时同步增减，是配额判断的数据来源。计数分档的设计很直接：每个域名一把计数、每把计数对一个上限，A 域的计数增减不会碰到 B 域的那把——这正是"一域超限不牵连另一域"在数据层的落点。配额模板 `collectionLimitErrTemplate` 还能定制超限消息，方便不同部署（如免费档与付费档）给出各自的提示。

## 怎么实现的

### 第 1 步：命名解析把调用者约束到自己的域

`Prefixing.Qualify(principal, name)` 返回 `namespacing.QualifiedName(namespacing.ConfinedNamespace(principal), name)`；`ConfinedNamespace` 对 nil、全局 operator 或没有命名空间的主体返回空串，空域时限定名退化为原名。`QualifyForCreate` 在无域时返回 `ErrCreateRequiresNamespace`，并限制未限定名长度不超过 `ShortNameMaxLength`（等于类最大长度减命名空间最大长度减分隔符长度，保证所有域的短名上限一致）。`QualifyRefTarget` 以源集合的域为准：目标若带了别的域前缀或只有前缀没有实体就拒绝，返回的 qualified 用于授权与路由，short 用于持久化 beacon，保证导出导入时可移植。

### 第 2 步：创建与状态翻转经 Raft 提交

REST 层把请求编码成 `ApplyRequest`，经 Raft 提交后各节点 `Store.Apply` 分派到 `cluster/namespaces.Manager.Add` / `ChangeState`。`Add` unmarshal `AddNamespaceRequest` 后调 `Controller.Create(req.Namespace, c.Version)`，日志索引记作 `StateChangeIndex`；`Create` 校验索引非零、名字合法、HomeNodes 合法，把状态强制设为 active——调用者不能自己指定状态。`ChangeState` 把 `c.Version` 作为 `AppliedIndex`、`req.ExpectedStateChangeIndex` 作为 `ExpectedIndex` 传给 `Controller.ChangeState`，后者在同态时幂等返回、条件不匹配时报 `ErrStateChangedConcurrently`、跃迁不在表里时报 `ErrInvalidStateTransition`。

### 第 3 步：提交前准入先看命名空间状态

`Store.Execute` 调 `admitPropose` 在提交前检查命名空间状态，位置在模式形状过滤之前——源码注释说这样被暂停的域能返回自己的状态，而不是抱怨请求里的实体不合法。`RequireActive` 等函数查 `GetNamespace(name)`：域不存在报 `ErrNamespaceGone`，状态非 active 报对应 sentinel。这个检查在 leader 侧、编码之前完成，不改变集群状态，却是越权请求遇到的第一道门。

### 第 4 步：分片判定让暂停域的片被卸载

`ShardsShouldBeOpen(state)` 在 active 与 resuming 返回 true，suspended 与 deleting 返回 false——恢复中的域要 reopen 分片才能完成恢复。`AppliedChangeMayOpenShard` 对 suspended 也返回 true，因为 schema 已经提名了本节点拥有的分片，读不到时先答"分片未找到"，清理交给 sweep。`RequireShardLoadable` 拒绝 resuming：域还没服务，只有恢复流程能加载。`wl/namespaces/suspendsweep.Sweep` 周期性扫描，对 suspended 域的本地分片执行卸载；读取 `NamespaceStateForClass` 失败时留到下一轮，不贸然卸载。

### 第 5 步：配额按域单独计，且提交前串行

`PreApplyFilter` 对 AddClass 先做重名与相似名检查，再看 `collectionLimit`：达到上限返回 `LimitExceededError`，其中限的是 `NamespaceFromQualified(req.Class)` 这一域的计数。为了让"读计数"与"apply 加计数"不竞争，`Store.Execute` 在 `collectionLimit` 生效时按 namespace 拿 `collectionAddLocks`，锁跨住整个 apply；注释明确说"one AddClass per namespace at a time, so this count cannot go stale before the apply adds to it"。未限定名按全局总计数，RESTORE_CLASS 不受限。A 域满只拒 A 域，因为别的域根本不读这个计数。

### 第 6 步：删除前确认域已空并清指标

`Manager.RemoveEntity` 在删除前用 schema 的 `ClassesInNamespace` / `AliasesInNamespace`、dynusers 的 `UsersInNamespace`、rbac 的 `CountNamespaceLocalRBAC` 确认域里没有残留资源，有则报 `ErrNamespaceNotEmpty`；`Controller.RemoveEntity` 还要求域处于 deleting 状态，否则报 `ErrInvalidState`。成功后 `deleteMetrics` 清本节点的指标序列。删除是"先翻转到 deleting（触发资源清理），再 RemoveEntity 移除条目"的两步流程，deleting 是终态，要重新启用只能删掉再 Create。

### 第 7 步：快照恢复处理跨节点差异

`Manager.Snapshot` 序列化整张表，随 `fsm.Snapshot` 一起落盘；`Manager.Restore` 装回前后对比名字集合，对快照里已不存在的域清指标。这个细节解决的是日志压缩后的追赶问题：一个落后到需要装快照的 follower 不会重放那些 RemoveEntity 命令，若不主动清理，它的指标会永远留着已删域的序列。`Controller.Restore` 还把空 State 规范化为 active，把未知 State 当错误处理——future binary 写的快照不会被当前版本误读。装回过程在锁外完成解码与校验、在锁内只做一次 map 替换，注释解释这样是为了不阻塞等待读锁的读者；这与快照必须在 Apply 线程捕获并不矛盾——一个是"何时取样"，一个是"取样后如何装回"。

<figure class="wiki-viz" data-viz="weaviate-namespaces-quota-matrix" data-kind="matrix-grid" data-title="各命名空间授权状态与集合配额的对照矩阵格"></figure>

## 一次操作里数据怎么变

一次"acme 域建满集合后 B 域继续建"的链条：

| 阶段 | 数据结构 / 调用 | 关键点 |
|---|---|---|
| 限定名 | `QualifyForCreate` | 裸名补成 `acme:Products` |
| 准入 | `admitPropose` → `RequireActive` | 域非 active 直接返回状态错误 |
| 串行 | `collectionAddLocks.Lock("acme")` | 按域串行，计数不过期 |
| 计数 | `classCountByNamespace["acme"]` | 只统计该域的集合 |
| 拒绝 | `NewLimitExceededError` | acme 满只拒 acme，globex 不受影响 |
| 落地 | `schema.addClass` | 限定名写入 schema，计数加一 |

### 隔离发生在解析与准入，不在分片

越权请求在 `QualifyRefTarget` 或 `admitPropose` 就被挡下，根本到不了分片。分片层看到的是已经限定好的名字与已经放行的状态；`suspendsweep` 管的是"该域的分片该不该开着"，而不是"这个请求能不能进"。把隔离层与存储层分开看，才能解释为什么一个 suspended 域的查询不会读到残片——它在准入层就停了。

### 状态翻转带索引，防止旧命令复活

`StateChangeIndex` 记录每次翻转的日志索引，`ExpectedIndex` 让调用者声明"我读到的版本"。如果一条延迟提交的命令携带旧索引，重放时发现当前索引已变，就报 `ErrStateChangedConcurrently` 而不是把状态改回去。同态翻转幂等返回、不更新索引，保证重放已提交命令仍然成功。

### 配额与授权是两套独立机制

授权决定"你能不能碰这个域"，配额决定"这个域还能装多少"。前者来自 principal 的 namespace 与 `RequireActive` 的状态判定，后者来自 `classCountByNamespace` 与 `collectionLimit`。一个全局 operator 可以不受域约束，但他在某域建集合仍受该域配额限制——两套机制叠加而非互相替代。反过来，一个普通用户受域约束，但若他所在域配额充足且状态 active，请求就会一路放行。把两者分开还带来一个排障上的好处：授权失败与配额失败返回的是不同 sentinel 与不同状态码，调用方不用猜是哪一层挡下的。

### 暂停一个域时数据怎么变

一次 `ChangeNamespaceState(acme, suspended)` 提交后，各节点 FSM 把 acme 的 `State` 改为 suspended、`StateChangeIndex` 写成该命令的日志索引。随后 acme 的所有新请求在 `RequireActive` 处收到 `ErrNamespaceSuspended`，`ShardsShouldBeOpen` 转为 false 让 `suspendsweep` 逐片卸载本地分片并释放文件句柄；但 acme 的集合定义、对象桶与向量索引都还在磁盘上，没有删除。恢复时把状态翻到 resuming，分片重新打开、准入放行，数据原样可见。globex 的计数、状态与分片自始至终没被触碰——这就是"一域操作不牵连另一域"在数据层的完整表现。

<figure class="wiki-viz" data-viz="weaviate-namespaces-gate-diff" data-kind="state-diff" data-title="有命名空间闸与无闸时越权请求的差异图"></figure>

## 关键取舍

**逻辑隔离换轻量，代价是不等于物理隔离。** 同一进程与磁盘上用限定名与准入校验隔开客户，部署成本低；代价是没有文件级隔离，必须在每个操作边界都记得查状态——这正是 `require.go` 与 `shard_decisions.go` 用穷举函数把边界写死的原因。

**提交前配额换准确性，代价是按域加锁。** `collectionAddLocks` 让计数检查与 apply 串行，避免并发超卖；代价是同一域的 AddClass 被串行化，不同域之间仍并行——这正好匹配"一域限流不影响另一域"的目标。

**条件索引换重放安全，代价是调用者要读版本。** `ExpectedIndex` 防止旧命令撤销新状态，但要求调用者先读当前索引再提交；同态幂等让重放安全，减少回调重复触发的复杂度。

**禁用 GraphQL 换命名一致性，代价是少一种查询入口。** 注释明说 GraphQL 在命名空间集群上禁用，过滤解析用 `Disabled`，避免引用路径上的类没被限定造成跨域歧义；代价是这类集群只能用 REST 入口查询。

## 边界与常见误解

**误解一：以为命名空间是独立的存储实例。** 不。它是逻辑域，靠 `<ns>:<entity>` 限定名与准入校验隔离，分片与桶仍共用进程与磁盘。

**误解二：以为 suspended 域的分片立刻物理删除。** 不。`ShardsShouldBeOpen` 返回 false 让 sweep 卸载分片，但数据仍在；恢复时 resuming 允许 reopen。

**误解三：以为 resuming 域可以接受普通查询加载分片。** 不。`RequireShardLoadable` 拒绝 resuming，只有恢复流程自己能加载；`ShardsShouldBeOpen` 为 true 只是让恢复能 reopen。

**误解四：以为 `RequireActive` 与 `RequireExisting` 一样。** 不。前者只放行 active，后者放行 active/suspended/resuming 且用于 Restore，因为挂起域的行要保留。

**误解五：以为配额是全局的。** 不。`PreApplyFilter` 按 `NamespaceFromQualified(req.Class)` 取该域计数，未限定名才按全局计；RESTORE_CLASS 不受限。

**误解六：以为删除命名空间一步到位。** 不。先翻转到 deleting（终态），清理完资源再 `RemoveEntity`；对 active 域直接 RemoveEntity 会报 `ErrInvalidState`。

**误解七：以为全局 operator 能绕过配额。** 不。`ConfinedNamespace` 让 operator 不受域约束，但配额判断仍按目标类的域计数，两套机制独立叠加。

**误解八：以为 GraphQL 过滤在命名空间集群会自动限定类名。** 不。`ExtractFilters` 传 `namespacing.Disabled`，因为 GraphQL 在这类集群上被禁用；不存在自动限定这回事。

**误解九：以为 follower 装快照后已删域的指标会被自然清掉。** 不。`Manager.Restore` 特意对比前后名字，主动删掉快照里已不存在的域的指标——因为日志压缩后那些 RemoveEntity 命令不会再被重放。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `usecases/namespaces/controller.go` | `Controller` / `Create` / `ChangeState` / `stateTransitions` | 状态机与四态跃迁 |
| `usecases/namespaces/require.go` | `RequireActive` / `AdmitDestructiveApply` / `RequireExisting` | 各操作边界的准入判定 |
| `usecases/namespaces/shard_decisions.go` | `ShardsShouldBeOpen` / `RequireShardLoadable` | 分片开关与加载判定 |
| `usecases/schema/namespacing/resolver.go` | `QualifiedName` / `NamespaceFromQualified` / `ConfinedNamespace` | 限定名解析 |
| `wl/namespaces/qualifier.go` | `Prefixing` / `QualifyForCreate` / `QualifyRefTarget` | 主体绑定与跨域引用拒绝 |
| `cluster/namespaces/namespaces.go` | `Manager` / `ChangeState` / `Restore` | Raft FSM 适配与快照清理 |
| `cluster/schema/manager.go` | `PreApplyFilter` / `CollectionLimitEnforced` | 按域配额检查 |
| `cluster/store_apply.go` | `admitPropose` / `collectionAddLocks` | 提交前准入与按域串行 |

## 参考

- [Weaviate 文档：多租户与命名空间](https://docs.weaviate.io/weaviate/concepts/namespaces)：命名空间的隔离模型与生命周期说明。
- [Weaviate 源码：usecases/namespaces/controller.go](https://github.com/weaviate/weaviate/blob/main/usecases/namespaces/controller.go)：状态机与条件索引的权威实现。
- [Weaviate 源码：usecases/schema/namespacing/resolver.go](https://github.com/weaviate/weaviate/blob/main/usecases/schema/namespacing/resolver.go)：限定名解析与跨域引用规则。

## 与主核 / AI 的关系

命名空间给出一条重要的工程经验：**逻辑隔离要靠"命名 + 准入 + 配额"三件事同时成立，缺一不可**。只做限定名而不在各操作边界查状态，会出现"看得见但碰不得"的半成品隔离；只查状态而配额全局共享，会让一个租户耗尽公共资源影响其他人。Weaviate 把准入写成一组穷举、没有 default 分支的函数，让新增状态时编译与 lint 逼迫开发者显式决定每种操作的行为——这个手法对 AI 多租户服务尤其值得借鉴：模型、会话、记忆体都可能被标成"active / suspending / deleting"等状态，每种操作该不该放行应该有像 `RequireActive` 这样集中且穷举的判定，而不是散落在各处的 if。另一个可迁移点是**状态翻转带条件索引**：让延迟提交的命令无法撤销更新的状态，是任何有异步任务与状态机的系统（包括 agent 的任务编排）都需要的护栏。代价是隔离完全依赖边界纪律——任何新增操作路径若忘了走准入函数，就会成为隔离漏洞，因此把边界收敛到少数几个函数是这套设计的命门。
