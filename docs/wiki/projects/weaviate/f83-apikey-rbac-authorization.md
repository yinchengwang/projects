---
project: weaviate
feature: apikey-rbac-authorization
page_type: feature
schema_version: 2
refs:
  - path: usecases/auth/authentication/apikey/client.go
    symbols: [StaticApiKey, NewStatic, parseKeys, validateConfig, ValidateAndExtract, isTokenAllowed, getUser]
  - path: usecases/auth/authentication/apikey/wrapper.go
    symbols: [ApiKey, New, ValidateAndExtract]
  - path: usecases/auth/authentication/anonymous/middleware.go
    symbols: [Client, Middleware, hasBearerAuth]
  - path: adapters/handlers/rest/configure_server.go
    symbols: [configureAnonymousAccess, configureAuthorizer]
  - path: usecases/auth/authorization/rbac/manager.go
    symbols: [Manager, New, checkPermissions, RemovePermissions, DeleteRoles, AddRolesForUser, RevokeRolesForUser, upsertRolesPermissions]
  - path: usecases/auth/authorization/rbac/authorizer.go
    symbols: [authorize, Authorize, AuthorizeSilent, FilterAuthorizedResources]
  - path: usecases/auth/authorization/rbac/model.go
    symbols: [MODEL, Init, applyPredefinedRoles, AdminViewerGrants]
  - path: usecases/auth/authorization/rbac/rbacconf/config.go
    symbols: [Config, Validate, IsRootUser]
  - path: usecases/auth/authorization/types.go
    symbols: [BuiltInPermissionsFor, viewerPermissions, adminPermissions, metadataReaderPermissions, tenantSafeViewerPermissions, tenantSafeAdminPermissions]
  - path: usecases/auth/authorization/errors/errors.go
    symbols: [Forbidden, Unauthenticated, NewForbidden, NewUnauthenticated]
  - path: usecases/objects/add.go
    symbols: [AddObject]
  - path: usecases/objects/batch_add.go
    symbols: [AddObjects]
  - path: adapters/handlers/graphql/local/get/class_builder_fields.go
    symbols: [resolveGet]
---

# 认证与授权：APIKey 身份、角色策略与读写判定

## 先讲个场景

一组 API Key 分别供给入库任务、查询服务和运维管理。入库任务提交一条检修记录，查询服务读同一集合，临时的只读账号本意只看报表。若给所有任务配同一把万能密钥，服务发错端点时，查询程序也可能写数据；如果因为“请求有密钥”就认定资源可读，又无法区别未知 Key 与一个有身份但未获授权的账号。团队于是需要看两件事：这次请求究竟属于谁，以及该身份在动作和资源约束下究竟被允许做什么。

在此代码中，Key 的验证与 RBAC 的策略求解是两个职责。静态 Key 由配置提供，成为具备特定类型和目标的数据主体；Casbin 保存角色拥有的权限及主体到角色的关联，RBAC 管理器在每个需要授权的位置使两者相遇。本页把资源为某个集合的数据读、写、删，以及调用对象的管理边界串起来。这里不假定仅由 API Key 一种认证方式构成全部部署；也不把连接时的认证看成之后所有通道自动拥有同样的许可。

## 一句话职责

`apikey.ApiKey.ValidateAndExtract` 将有效密钥对到 `models.Principal`，`anonymous.Client` 在未开放的路径上用访问策略拒绝匿名；`rbac.Manager` 持有基于角色与权限的 enforcer，`Authorize` 根据主体、动作与资源返回允许或拒绝。`configureAuthorizer` 决定请求是否使用 RBAC、`adminlist` 或 `DummyAuthorizer` 作为授权器。角色、权限和主体只是访问判定依据；真正取出数据、核验对象状态、修改索引由用户业务用例完成，两者可以各自成功或失败。

## 机制是什么

### 两种拒绝不能混为同一结论

认证关心请求有没有可接受的身份，授权关心已知主体有没有权对目标执行动作。前一关不会返回对象，更不读取角色的 collection 数据列表；后一关不应把密钥字符串当作权限规则，而是使用解析出来的用户名、认证来源和组。身份还需要被正确保留到用例中，REST 和 GraphQL 的调用路径都可能通过上下文和显式参数接收 Principal。看到未认证错误时先检查访问策略、认证模式和凭据接收方式；看到禁止错误时才沿资源、动作和角色关联排查。

认证失败与授权拒绝也不是所有协议统一的一张状态码表。`authorization/errors` 里的 `Unauthenticated` 和 `Forbidden` 有不同意义，REST 各操作可以映射为 401 或 403，GraphQL 可能把错误放在返回内容中，由 GraphQL 传输层表达。命名、状态码和错误中关键的“拒绝资源视图”共同服务于诊断，不能只凭某个布尔 `allowed` 的外形判定归属。RBAC 的 `Authorize` 需要非空主体，否则返回未认证；但正常请求中是否存在未到达 Admin/Use Cases 的一层拒绝，要看具体挂载点。

### 静态密钥配置与 RBAC 配置各管一段

API Key 的 `AllowedKeys` 和 `Users` 用于凭据匹配；有多个用户时，长度须与多个 Key 对齐，也可以用单个用户承接所有 Key。`validateConfig` 在启用时要求至少一个非空 Key、Key 不重复，还要有用户。Key 被解析时转为 SHA-256 摘要；`isTokenAllowed` 使用恒定时间比较来寻找位置，随后 `getUser` 返回对应名字。若配置了多个 Key，身份由哪个位置匹配得到；这不是让每个 Key 自身携带一组访问权限。

`NewStatic` 只读取静态配置的认证方案；`apikey.New` 还组合可启用的动态数据库用户路径，并最终把凭据验证结果统一整理为 `Principal`。动态路径启用时还可能先用 Key 形式识别用户信息或处理导入/轮换，命中阻断则不应被旧静态 Key 接管。于是读本页的例子、配置静态 Key 和看此代码中静态分支时，应知道该分支的 `IsGlobalOperator`、`UserType` 与迭代身份名称如何产生，而不是把每种 APIKey 都理解为同一结构。动态用户的身份随用户存储和 Key 状态变化，静态用户的可用性则由静态 Key 配置决定。

### RBAC 模型用角色关联连接主体和权限

Casbin 的 `MODEL` 规定请求以主体、资源、动作和命名空间请求字段表达；策略有主体、资源、动作和域字段。`g(r.sub, p.sub)` 允许用户经角色继承角色策略，`namespaceAwareMatcher` 处理命名空间限定，`regexMatch` 处理动作匹配。空动作模式在 Casbin 中可能过度匹配，因此内置角色登记使用显式通配动词，而不是留空字符串。这个模型有允许效果，没有通用的 deny 规则；谨慎使用找不到权限时的拒绝，不把“未允许”写成“已被某条 deny 规则命中”。

`Manager.authorize` 先处理主体和资源必须有值的边界。多个资源会去重再逐一检查，避免同一资源多次询问；`AuthorizeSilent` 使用同样的求解但跳过审计，并不意味着跳过权限。`Authorize` 记录允许和拒绝的审计信息，`FilterAuthorizedResources` 则作为列表的 best-effort 过滤另有入口。返回 No 时 RBAC 的 `errors.NewForbidden` 携带动作和资源；筛查资源列表时，隐藏或过滤本就没有权限的条目，与一次调用被拒绝的可见性处理不可混同。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="p41-authz-role-matrix" data-kind="matrix-grid" data-title="内置角色与权限边界对照"></figure>

把几种核心对象放在同一张表理解，比只记 HTTP 路径更容易核对语义：

| 结构 | 主要字段或方法 | 在访问路径中的作用 |
| --- | --- | --- |
| 身份主体 | `models.Principal`，包含 `Username`、`UserType`、`Groups`、`Namespace`、`IsGlobalOperator`、动态身份等标志 | 由凭据解析产生，给权限判定指定用户和组，也限制身份归属；不是每项权限的列表 |
| 静态 Key 验证器 | `StaticApiKey.config`、`weakKeyStorage [][sha256.Size]byte` | 保存静态配置与摘要，比对有效 Key 后按位置映射用户名；不负责读取对象属性 |
| 角色配置 | `rbacconf.Config` 的 `Enabled`、`RootUsers`、`AdminUsers`、`ViewerUsers`、`RootGroups`、`ReadOnlyGroups`、`MetadataGroups` | 决定是否启用 RBAC 及环境配置的受权名单；与对象内容、每个 Key 全部权限不是一张表 |
| 权限策略 | `authorization.Policy` 中的 `Resource`、`Verb`、`Domain` | 用于角色规则存储；例如某角色对集合数据 path 持有动作。它可比单个资源和单个动作更宽 |
| 主体角色关联 | Casbin 的 grouping policy 与 `PrefixRoleName`、`UserNameWithTypeFromId`、`PrefixGroupName` 等 | 把用户或组接到角色；与权限行分开管理。删除权限不等于撤销该主体与角色的关联 |
| 权限管理器 | `Manager.casbin *casbin.SyncedCachedEnforcer`、`restoreLock`、配置、复制与缓存 | `checkPermissions` 先按组求解，再按用户求解；角色关系及策略变更需注意缓存无效化与快照恢复的互斥 |

内置角色的精度尤其重要。`viewerPermissions` 从可见动作中挑出以读为主的项，并覆盖数据、集合、角色、用户等资源范围；`adminPermissions` 可覆盖多个动作和域。`metadataReaderPermissions` 另外只给出集合、租户、节点、集群、别名、副本状态、用户、角色等读取项，明确不包含 `read_data` 或 `read_mcp`。`tenantSafeAdminPermissions` 与 `tenantSafeViewerPermissions` 在命名空间集群中收缩范围，不能把非命名空间集群的 admin 权限外推成所有集群环境都一样宽。

角色表之外还要看约束组合。请求端可能是数据集合、schema、角色或备份等不同域；一个角色可以跨多个域持有权限，也可以仅持有某个集合、租户、节点参数或外层的读写子集。集合级资源路径帮助定位权限，却不直接等于每个对象都有同样的读写结果。尤其涉及删除数据、管理备份和改权限这类调用，不能从一次查询返回值的权限集合推知全部写权限。员工入职、项目隔离和临时诊断应看最终有效主体、组与直接角色，而不是只看一把有效 Key 是否存在。

## 怎么实现的

### 从 HTTP 入口到可用的 Principal

`configureAnonymousAccess` 即使没启用匿名服务也会建立 `anonymous.Client`。`Middleware` 在匿名允许时直接交给下一个处理器；不允许时，若没有 Bearer 形式的认证前提，则写回 401 JSON，提示通过可用方法认证。源码的 `hasBearerAuth` 还识别查询参数或表单中的 `access_token`，并需要理解前后认证中间件次序；本页不把不严格的请求头检查描述成鉴权通过。某些专用端点有独立的放行规则，例如健康、发现类路由，所以不能将其响应当作任意集合访问许可。

启用了 APIKey 的接受路径最终可以进入 `ApiKey.ValidateAndExtract`。它通过动态用户登录、导入 Key 或静态 Key 分支产生 `Principal`；动态 Key 的编码或无效、阻断都会在进入静态分支前有明确规定。静态有效凭据产生的 Principal 名和连接身份来自 `getUser`，主体名不是索引的 collection 名。它在入口验证之后与现代 RBAC 的资源决策仍分两套；即便角色表中没有该用户的手动分配，再看是否通过静态配置的环境角色来源获得入口，两者并非互相取代。

### 基于请求的权限求解顺序

`Manager.checkPermissions` 接受 Principal、资源、动作。它先取主体受限的命名空间值 `ConfinedNamespace`，然后按 `principal.Groups` 依次调用 `casbin.Enforce`；返回允许就立即成功。若没有任何组直接允许，再按类型与用户名计算的 user ID 调用。这样组与用户的角色是替代候选关系，不要求两者同时命中；没有猜动态 Key 原文，也没有遍历所有角色以证明“权限不够”。

组角色的循环仅在组输入顺序上求值，遇到成功便返回。业务中需要精确的组授权时，应在账户的认证来源上核对身份为真正的 OIDC 组或相应角色绑定；不是把任意 Key 属性字符串当组织成员。企业在升级或连接身份模式时也要为 `principal.Groups` 选择适当边界。`PrefixGroupName` 和 `UserNameWithTypeFromPrincipal` 用于构造不同主体的标识，静态环境名单与用户管理的关联，要各自确认前置认证状态。

### 同步方法、策略缓存和动态变更

`Manager` 持有 `SyncedCachedEnforcer`；`New` 根据启用配置初始化。管理变更如 `AddRolesForUser`、`RevokeRolesForUser`、或移除权限可先检查结构化可与存储格式（例如输入中不允许的组合），并在成功更改后 `InvalidateCache`。授权读路径持恢复锁的读锁，策略恢复写锁与之协调。缓存并不使权限永久固定；这是本仓库既有复杂变更路径，不应该把本页策略矩阵说成某类 Role 在创建之后永远不可修改。

`Init` 的源码说明内存 enforcer 不再挂持续写回的普通文件适配器；历史目录下的 `policy.csv` 在迁移时读取，读入后分离，之后的更改由运行时策略路径维护，并经集群日志与快照达成副本间一致。`applyPredefinedRoles` 每次登记内置策略、清理旧内置列，再补上配置给的关联。`AdminViewerGrants` 和 `rbac_env_grants.go` 针对启动配置把 admin、viewer 等绑定送入 Raft，内存初始化和集群入口按各自时序保证可用；故"每次重启都覆盖所有你通过 API 创建的组关联"不准确。内置 role 策略重装、特定环境角色关联重装、API 管理的分配以及自定义角色各自有恢复约定。

### 一组集合动作怎样映射成不同数据权限

`authorization` 提供 `CollectionsMetadata`、`DataDomain` 的组织方式与 `ShardsData` 等资源视图。管理 schema 和维护集合的权限可以和读取集合中某对象的权限分开，不能因为读取对象成功就认为可以改 schema。`viewerPermissions` 这样基于读动作的资源列表不等价于同一批内部操作全部被授予；本页以业务对象举例，流转的授权还要看具体调用方是 `add`、`delete`、`merge` 或 `resolveGet` 或另一个模块。它们不会因为 API 表面都叫“读写”就发送同一资源字符串。

例如单条 `AddObject` 对集合数据走 `AuthorizeAndRequireActiveNamespace`，其动作是 `CREATE`。批量 `AddObjects` 在一处源码同时检查 `UPDATE` 和 `CREATE`，前者不调用要求活跃命名空间的联合入口，但后面仍检查后者；所以只有新增数据权而没有全体处理所需的更新权，不应假定能通过批量封装。两者都基于用户端到达用例后的权限检查；以上不意味着已验证所有外部操作，例如给批量重新赋权或过滤的每条内部步骤，不可直接由表面动作推演。

### 授权通过后，为什么仍能看查询错误

`resolveGet` 的授权发生在构建并检查参数前：它先调用 `authorizer.Authorize` 检查集合 shard 中的读取请求，后有属性与过滤路径的授权、分页和对象检索。`AuthorizeAndRequireActiveNamespace` 先把主体、动作和 resource 的 RBAC 判定做完，再在命名空间启用时查没有活跃状态的资源；源码中后者可能追加一条日志，因为先前可能已记录该调用通过授权。这种拆分让“允许资源操作”和“当前是否可对它写”成为不同原因。

对象写入和读取真正进入存储时还要经过解析类、检查租户、获取索引或过滤等步骤。授权器不会替模型推断一个任意不存在的字段、失效对象或不合规范 Key；这些可在之后失败。错误码 401 与 RBAC 的拒绝 403 是 UI 和调用方诊断线索，若响应在协议中被包装，应同时保留操作阶段，不能据单个数字推断任何存储端状态。

### 旧式名单、角色与额外界限

`configureAuthorizer` 首先构造并保存 RBAC Manager，随后按 `Authorization.Rbac.Enabled` 决定是否用它作为请求授权器；否则检查 AdminList，再否则用 `DummyAuthorizer`。这意味着 RBAC 未启用时，静态 Key 有效并不必然执行相同 `Authorize` 约束；API 路由的访问策略和具体 Authorizer 也可能不同。只有明确核对配置与实际开关，才能决定业务部署中的拒绝来自哪个层级。`roleAPIController` 在关闭 RBAC 时返回不可变控制器，提前建立的授权配置不会在那个瞬间自动变成有效 RBAC 规则。

`adminlist.Authorizer` 的另一条实际路径通过配置的 admin/read-only 名单识别用户和组，而有不同的允许规则；不是所有非 RBAC 模式都为不限制访问。`DummyAuthorizer` 的实现允许其方法返回 nil，但只代表它在所接入的应用授权边界不拦请求，不能覆盖匿名策略、HTTP 路由或运行模式拒绝。`rbacconf.Config.IsRootUser` 查的是给定用户与静态 RootUsers/RootGroups 绑定，可用于需要识别名单的环境判断，不应直接代替通用 `Authorize` 的真实矩阵。

### 自定义角色与组合权限并非“身份自带万能”

用户与组可以关联角色；如果策略由多条资源、动作组合提供，则一次请求可能依赖某条或若干相关许可。内置表供核对通用类型，自定义角色有限资源列表、租户集合或更细粒度动作，也可能根本没有数据权限。`validateConfig` 会通过 `validateGrants` 检查可存储的环境授权项，`upsertRolesPermissions` 等写入前也会验证，尽量避免坏的规则行留存或复制到灾难恢复。不过这是语法和能力的防护，不自动证明所有已存图的组合都最少授权；能否维持最小权限仍需要按实际应用用途审计。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="p41-authz-deny-state-diff" data-kind="state-diff" data-title="算不出主体与不能访问资源不由同一关卡拒绝"></figure>

以注册一个检修集合为例。用户查阅的任务只处理测试环境数据，另一个运维调用既可能准备迁移又会实际写业务数据。先不假定所有有效 Key 都是管理员，观察一个写请求在访问链中的变化：

1. **收到请求，保留凭据使用边界。** 客户端发出带认证信息的调用。若匿名访问关闭，请求须形成可接收的身份；无效 Key 被认证器拒绝，不应当作匿名请求凭角色继续。在网络与日志处置时避免把完整密钥散播到调试字段。这里不展示实际密钥结构，也不假定每个端点只有一张固定许可表。
2. **认证生成 Principal，再在资源处授权。** 有效但未获集合写权限的账号仍可能得到普通用户名，因为身份解析完成后还需 `checkPermissions`。`Authorize` 对当前动作与集合资源验证；失败返回带主体信息语义的无权错误。有效凭据成功登录不是把每个角色都赋予它。
3. **执行用例前再次确认动作与操作范围。** 假设计划创建单条数据，用例收到 Principal、活跃状态和权限完成后才继续。若把它改为批量导入，批量操作还检查集合的 `UPDATE` 和 `CREATE`，一处能写的单条程序并不证明批量入口同路权限；没有充分权限时在操作被发现前被拒绝更合理。
4. **完成后汇报结果，而非把授意当写回执。** 先得到允许才可能到达对象处理和存储。对确实可写的用户，写入失败仍可能来自资源或输入问题；对无写权限用户，观察的是拒绝，不应宣称数据已改变。另一次更新角色策略时，管理器在相应操作结束时让缓存失效，后续查询新一轮授权会读取合理的新状态，不能保证一次过去获准的请求在所有副本或契约边界永久有效。

## 关键取舍

- **身份凭据与权限资源解耦。** Key 简化持证认证任务，RBAC 根据角色与资源解释授权。代价是两者都要配置且需定位层，不能看见 401 就给角色提权、也不能把角色列表在本地打印出来就认为真实读写已开放。
- **采用角色组合而非把每个 Key 源串写成一份手工 ACL。** 角色策略能复用，权限变更不必换 Key 表达，也能先拒绝再按合法角色重试。管理时更要注意的是谁可分配/撤销权限，以及初始化配置文件与角色修改接口的持久化语义。
- **允许规则简单，但更需正确细化权限。** 模型主要采用允许判定且动作支持规则匹配，坏的通配或空白会带来越宽的作用域。源码使用显式通配、命名空间匹配和规则校验控制问题；业务还需对通配授权和组继承逐项审查。
- **启动与运行、认证与执行均分别处理。** 静态名单给出布置方式，可经集群入口写进角色关系，应用配置则决定启用哪一套执行路径。没有一种 Key 来源应该豁免全部范围；即使身份和权限都通过，仍需另行检查对象的真实生命周期与数据状态。

## 边界与常见误解

**题面中的“启动期固化”只适用于部分角色和绑定。** `applyPredefinedRoles` 启动重新登记内置策略，root、read-only、元数据等环境绑定重置；admin/viewer 可通过 API 管理并保留相应分配。部分动态键、组、命名空间也可影响认证和角色；因此不能说每个角色在进程启动时固定不可编辑。RBAC 对象常驻也不意味着未启用授权器时会去执行它。以 [New](<../../../D:/opensource-repos/vector/weaviate/usecases/auth/authorization/rbac/manager.go>) 和 [configureAuthorizer](<../../../D:/opensource-repos/vector/weaviate/adapters/handlers/rest/configure_server.go>) 为准。

**“APIKey 一验证就按角色判断”常省略开关和类型。** 静态 Key 返回的是具有全局操作者标记的 Principal，动态 Key 身份和角色是后续路径；`IsGlobalOperator` 不能用来代表“已授权访问每个集合”。RBAC 有独立的启用开关，未启用的部署也不自动得到与本页相同的拒绝结果。应把静态/动态身份、匿名策略、Authorize 选择分开看。

**角色名和权限资源不是 HTTP 动词的逐项映射表。** 内置角色不同模式有收缩，数据路径比集合名称更长；批量、引用、过滤、聚合与写调用会各取所需动作与资源。`read-only` 的读权限范围也不等同于 `operator_metadata_reader`，后者有意的排除对象和向量是真实边界。遇到“是 viewer 却不能批量写”或“metadata reader 不能读对象”，是规则范围而不是额外的随机拦截。

**授权器和身份名字都不是完整的数据权限证明。** `AuthorizeSilent` 不省权限，只省审计；`DummyAuthorizer` 不阻断该层但仍可能被上层的匿名或运行模式拒绝。管理员有了读取集合的权限也不意味着每一条查询能找到、每个集合可写；静态名单匹配和环境校验不能替代字段、资源状态、过滤和索引检查。另一方面，认证未通过前不要用错误信息去透露某资源存在，生产会话应保留拒绝发生的层级。

## 源码落点

- [静态 APIKey](<../../../D:/opensource-repos/vector/weaviate/usecases/auth/authentication/apikey/client.go>)的 `validateConfig`、`parseKeys`、`ValidateAndExtract`、`isTokenAllowed`；[组合验签入口](<../../../D:/opensource-repos/vector/weaviate/usecases/auth/authentication/apikey/wrapper.go>)的 `ApiKey.ValidateAndExtract`；[匿名中间件](<../../../D:/opensource-repos/vector/weaviate/usecases/auth/authentication/anonymous/middleware.go>)的 `Middleware`。
- [授权器初始化](<../../../D:/opensource-repos/vector/weaviate/adapters/handlers/rest/configure_server.go>)的 `configureAuthorizer`；[角色模型与环境绑定](<../../../D:/opensource-repos/vector/weaviate/usecases/auth/authorization/rbac/model.go>)的 `MODEL`、`Init`、`applyPredefinedRoles`、`AdminViewerGrants`；[配置](<../../../D:/opensource-repos/vector/weaviate/usecases/auth/authorization/rbac/rbacconf/config.go>)的 `Validate`、`IsRootUser`。
- [管理器](<../../../D:/opensource-repos/vector/weaviate/usecases/auth/authorization/rbac/manager.go>)的 `New`、`checkPermissions`、`upsertRolesPermissions`、`RemovePermissions`、`RevokeRolesForUser`、`DeleteRoles`；[单次授权与过滤](<../../../D:/opensource-repos/vector/weaviate/usecases/auth/authorization/rbac/authorizer.go>)的 `authorize`、`Authorize`、`FilterAuthorizedResources`；[内置角色形状](<../../../D:/opensource-repos/vector/weaviate/usecases/auth/authorization/types.go>)的 `BuiltInPermissionsFor`。
- [单条对象写入检查](<../../../D:/opensource-repos/vector/weaviate/usecases/objects/add.go>)的 `AddObject`；[对象批量写入检查](<../../../D:/opensource-repos/vector/weaviate/usecases/objects/batch_add.go>)的 `AddObjects`；[GraphQL READ](<../../../D:/opensource-repos/vector/weaviate/adapters/handlers/graphql/local/get/class_builder_fields.go>)的 `resolveGet`；[错误分类](<../../../D:/opensource-repos/vector/weaviate/usecases/auth/authorization/errors/errors.go>)的 `Forbidden`、`Unauthenticated`。

## 参考

<figure class="wiki-viz" data-viz="p41-authz-gates" data-kind="flow-chart" data-title="虚线边界：身份、资源授权和真正的数据操作"></figure>

- [匿名认证测试](https://github.com/weaviate/weaviate/blob/main/usecases/auth/authentication/anonymous/middleware_test.go)、[RBAC 授权器测试](https://github.com/weaviate/weaviate/blob/main/usecases/auth/authorization/rbac/authorizer_test.go)与[角色授权验收示例](https://github.com/weaviate/weaviate/blob/main/test/acceptance/authz/rbac_viewer_test.go)提供按规则验证的参考；本页不复述测试运行结果。
- [副本 Finder](f61-replica-finder-consistency.md)解释读写请求在授权之后如何面对一致性选择；[REST 对象接口](f75-rest-object-crud-batch.md)和 [GraphQL 查询](f73-graphql-get-field-selection.md)是不同的授权与操作挂接点。

## 与主核 / AI 的关系

主核使用对象 ID、集合和租户来定位真正的读写范围，访问入口把一个请求主体一并送到相应用例。RBAC 的授权解决谁可对哪个管理或数据路径执行什么动作，既不负责训练向量也不从自然语言推断意图。使用模型写查询、生成答案或调用工具时，应用应保留来自真实用户身份的策略边界，不把一个互通的模型 API 服务 Key 当作用户可执行任意数据库操作的凭证。授权允许的对象数据可能包含隐私，给模型做上下文时需要另见应用的数据最小化、凭据隔离和输出校验；身份正确、角色正确和模型回答正确是三件不同的事。
