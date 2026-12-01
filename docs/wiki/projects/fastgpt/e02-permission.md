---
project: fastgpt
feature: permission
title: 资源 ACL 与继承传播
page_type: feature
schema_version: 1
refs:
  - path: packages/service/support/permission/resourcePermissionService.ts
    symbols: [syncResourceTreePermissions, createResourcePermissions]
  - path: packages/service/support/permission/resourcePermissionPolicy.ts
    symbols: [calculateInheritedResourceCollaborators, mergeResourceCollaborators]
---
## 一句话职责

在团队内统一管理资源协作者 ACL，按父级快照创建权限，并在资源树上按继承开关向子孙传播。

## 机制是什么

FastGPT 的权限模型是「协作者（collaborator）+ 权限位（permission number）+ 资源类型/ID」三元组。`resourcePermissionService.ts` 是统一服务层：`getResourcePermissionsByTeam`、`getResourcePermissionsByResourceIds`、`findResourceKeysByCollaboratorsPermission` 直接转发仓储查询；写操作（`replaceTeamCollaborators`、`updateTeamCollaborator`、`grantCollaboratorOnResources`、`deleteCollaboratorPermissions`、`transferTmbPermissions`、`migrateOrgPermissions`）统一用 `mongoSessionRun(fn)` 包事务——若调用方已传 session 则直接复用。

**权限继承是核心。** `createResourcePermissions` 的 docstring：「创建资源的完整 ACL：父级快照作为继承部分，创建者作为子级 owner」。它先判断父级：仅当父 ID 存在且 `shouldInheritResourcePermission(resource.inheritPermission)` 为真时，从仓储读父级 collaborators；然后 `mergeResourceCollaborators({ parentCollaborators, childCollaborators: [{ tmbId, permission: OwnerRoleVal }] })`，最后 `replaceResource` 写入。注释指出跨类型父级覆盖场景：「根 collection → dataset」——缺省父级 = `resource.parentId`（同类型），可用 `parentResourceType`/`parentResourceId` 显式覆盖。

`syncResourceTreePermissions` 的 docstring 解释传播纪律：「按资源树传播父级 ACL。只处理启用继承的分支，这样取消继承的节点及其独立子树都不会被父级更新覆盖。`stopResourceIds` 用于批量移动：停止节点已有按自身新父级算出的 ACL，不能沿用祖先的传播结果覆盖它。」这是典型的「继承开关 + 边界停止集」设计。

`resourcePermissionPolicy` 提供纯函数策略：`calculateInheritedResourceCollaborators`、`mergeResourceCollaborators`、`shouldInheritResourcePermission`、`toInheritedCollaborators`、`createInheritedResourceCollaboratorCalculator`。把「权限计算」与「仓储写入」分离，便于单测与复用。

## 怎么实现的

`createResourcePermissions` 的父级读取用 `resourcePermissionRepo.findByResource({ teamId, resourceType: parentResourceType ?? resourceType, resourceId: String(parentResourceId ?? resource.parentId), session })`；若未继承则 `parentCollaborators = []`。`mergeResourceCollaborators` 把父级快照与创建者 owner 合并，保证创建者始终是资源 owner，同时继承父级协作者。

写操作的事务模式高度一致：`const fn = (activeSession) => repo.xxx({ ..., session: activeSession }); return session ? fn(session) : mongoSessionRun(fn);`。例如 `transferTmbPermissions` 转移成员 ACL（同一资源已有目标成员时按位合并权限位），`migrateOrgPermissions` 按组织同步结果迁移（目标组织冲突时按位合并）——**权限位是 bitmask，所以「合并」是按位 OR 而非覆盖**。

`syncResourceTreePermissions` 接收 `resource`、`resourceModel`、`findCollectionDatasetId`、`findDirectChildren`、`resourceType`、`oldParentCollaborators`、`newParentCollaborators`、`stopResourceIds`、`session` 等参数，由调用方提供「如何找子节点」的领域知识，服务层只负责传播算法。这样同一服务可用于 collection、dataset 等不同资源树。`checkRoleUpdateConflict` 来自 global 工具，用于检测并发角色更新冲突——**乐观并发而非锁**。

`OwnerRoleVal` 是 owner 的权限位常量；`PerResourceTypeEnum` 枚举资源类型（team/app/dataset/collection 等）。仓储层 `resourcePermissionRepo` 统一收口 Mongo 操作与 Read Schema 归一化，避免裸 Model 访问散落。

## 关键取舍

**源码事实：** `packages/service/support/permission/resourcePermissionService.ts`（617 行）`createResourcePermissions` docstring「父级快照作为继承部分，创建者作为子级 owner」；`syncResourceTreePermissions` docstring「只处理启用继承的分支……`stopResourceIds` 用于批量移动：停止节点已有按自身新父级算出的 ACL，不能沿用祖先的传播结果覆盖它」。所有写操作用 `session ? fn(session) : mongoSessionRun(fn)` 模式；`transferTmbPermissions`/`migrateOrgPermissions` 注释「按位合并权限位」。`packages/service/support/permission/resourcePermissionPolicy.ts` 导出 `calculateInheritedResourceCollaborators`、`mergeResourceCollaborators`、`shouldInheritResourcePermission` 等纯函数。

**架构推论：** 「父级快照 + 创建者 owner」让新建资源立刻可用，又继承组织级授权，避免逐个配置。

**架构推论：** 「继承开关 + stopResourceIds」让批量移动不覆盖目标位置已有的 ACL——边界由调用方显式声明。

**架构推论：** 「权限位按位合并」支持多来源授权叠加（用户 + 组织 + 用户组），代价是撤销时要精确清位。

**架构推论：** 「策略纯函数 + 仓储服务分离」让权限计算可单测、可复用，写入侧统一事务。

而有一处主核明显更强：**权限的持久强制与审计**。FastGPT 的 ACL 查询与合并发生在应用层，资源数据本身不强制；PG 的 `GRANT`/`ROW LEVEL SECURITY` 在存储层强制，`pg_authid`/`information_schema.role_table_grants` 可查询授权状态。**「访问控制要在数据层强制且可审计」是主核更强的纪律。**

对 agent 工程最直接的价值有五条。其一，**「继承 + 边界停止集」**：agent 权限可继承但移动时要显式隔离。其二，**「权限位按位合并」**：多来源授权叠加。其三，**「策略纯函数化」**：权限计算与存储解耦。其四，**「事务包裹写操作」**：ACL 变更原子化。其五，**「应用层过滤不等于安全边界」**：关键资源要在存储层强制访问。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `packages/service/support/permission/resourcePermissionService.ts` | `createResourcePermissions` | 创建资源 ACL（父级快照 + owner） |
| `packages/service/support/permission/resourcePermissionService.ts` | `syncResourceTreePermissions` | 按继承开关向子树传播 |
| `packages/service/support/permission/resourcePermissionPolicy.ts` | `calculateInheritedResourceCollaborators` | 继承协作者计算纯函数 |
| `packages/service/support/permission/resourcePermissionPolicy.ts` | `mergeResourceCollaborators` | 父子协作者合并 |

## 参考

- [FastGPT 资源权限服务](https://github.com/labring/FastGPT/blob/main/packages/service/support/permission/resourcePermissionService.ts)
- [FastGPT 权限策略纯函数](https://github.com/labring/FastGPT/blob/main/packages/service/support/permission/resourcePermissionPolicy.ts)
- [PostgreSQL 行级安全文档](https://www.postgresql.org/docs/current/ddl-rowsecurity.html)
- [PostgreSQL GRANT 文档](https://www.postgresql.org/docs/current/sql-grant.html)

## 与主核 / AI 的关系

FastGPT 的 ACL 与主核（多模态数据库内核）在「**授权如何从父对象传播到子对象**」这个问题上同构——PG 的默认权限与角色继承就是答案。

**「父级快照继承」在主核里有精确对应：PG 的 `ALTER DEFAULT PRIVILEGES`。** 新建对象自动继承 schema/角色级别的默认授权；FastGPT 新建资源继承父级 collaborators 并附加创建者 owner。

**「继承开关」在主核里有对照：PG 的 `pg_namespace` 权限与 `search_path`。** 子对象是否「可见」取决于 schema 级授权，但 PG 没有 FastGPT 这样显式的 per-resource `inheritPermission` 开关。

**「按位合并权限」在主核里有对应：PG 的角色成员关系叠加。** 用户通过多个角色获得的权限是并集，与 bitmask OR 同构。

**「stopResourceIds 边界」在主核里有对照：PG 的 `SET ROLE` 与权限边界。** 权限的传播在特定边界停止，不会无限穿透。

**「事务包裹 ACL 写入」在主核里有对应：PG 的 `GRANT`/`REVOKE` 的 MVCC 与 WAL。** 授权变更是事务性的，并发读写看到一致视图。

而有一处成熟度差距值得警惕：**FastGPT 的 ACL 在应用层计算与执行，数据本身没有 RLS 强制；PG 的 `ROW LEVEL SECURITY` 在存储层拦截，且授权状态可通过 `information_schema.role_table_grants` 审计**。**「访问控制必须在最靠近数据处强制」是主核更强的纪律。**

对 agent 工程最直接的价值有五条。其一，**「继承 + 停止集」**：agent 权限可继承但边界显式。其二，**「按位合并」**：多来源授权叠加。其三，**「策略纯函数化」**：权限计算可测试。其四，**「ACL 变更事务化」**：避免中间态。其五，**「展示过滤不等于访问控制」**：关键资源在存储层强制。
