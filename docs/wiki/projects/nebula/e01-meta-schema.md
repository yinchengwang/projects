---
project: nebula
feature: meta-schema
title: 元服务中的空间与 Schema 管理
page_type: feature
schema_version: 1
refs:
  - path: src/meta/MetaServiceHandler.cpp
    symbols: [MetaServiceHandler, future_createSpace, future_createTag, future_createEdge, future_createUser, future_heartBeat]
  - path: src/common/meta/SchemaManager.h
    symbols: [SchemaManager, getTagSchema, getSpaceVidLen, getPartsNum, NebulaSchemaProvider]
  - path: src/common/meta/NebulaSchemaProvider.cpp
    symbols: [NebulaSchemaProvider, getNumFields, getFieldName, getFieldType, getTTLInfo]
  - path: src/common/utils/MetaKeyUtils.h
    symbols: [MetaKeyUtils, kDefaultPartId, kDefaultSpaceId, EntryType]
---

## 一句话职责

在 metad 上注册 space、tag、edge、index 与用户，存储 schema 版本并向 graphd/storaged 下发，让图数据有类型与权限依据。

## 机制是什么

**metad 是 NebulaGraph 的元数据大脑**。`src/meta/` 下 `MetaServiceHandler` 实现 thrift 服务，几乎所有 DDL 都在这里入口：`future_createSpace` / `future_alterSpace` / `future_dropSpace` / `future_createTag` / `future_alterTag` / `future_createEdge` / `future_createTagIndex` / `future_createEdgeIndex` / `future_createUser` / `future_grantRole` / `future_createSnapshot` / `future_heartBeat` 等。**每个 DDL 对应一个 processor 类**（`CreateSpaceProcessor`、`CreateTagProcessor` 等），handler 只做 `instance(kvstore_)` 与调度——**handler 薄、processor 厚的分层让元数据操作可独立测试**。

**元数据也存在 KV 里**。`MetaServiceHandler` 通过 `kvstore_` 访问元数据存储，`src/common/utils/MetaKeyUtils.h` 定义 `kDefaultSpaceId = 0`、`kDefaultPartId = 0` 与 `EntryType` 枚举，把 space、tag、edge、index、user、config 等不同实体编码成不同前缀的键。**metad 自己是 Raft 复制的**，元数据变更同样经过共识，避免单点故障导致整个集群不可用。

**Schema 以版本化 provider 表达**。`src/common/meta/SchemaManager.h` 定义 `SchemaManager` 抽象：`getSpaceVidLen(space)`、`getSpaceVidType`、`getPartsNum(space)`、`getTagSchema(space, tagId, version)`、`getEdgeSchema(...)` 等；`TagSchemas` / `EdgeSchemas` 是按 ID 索引 schema provider 的映射。`src/common/meta/NebulaSchemaProvider.cpp` 实现 `getVersion`、`getNumFields`、`getNumNullableFields`、`getFieldName`、`getFieldType`、`getTTLInfo`、`addField`、`getProp` 等。**schema 有版本号，历史版本仍可读，使旧数据能被正确解码**。

**schema 消费端有两个**：graphd 用 `ServerBasedSchemaManager` 从 metad 拉取并缓存，供 validator 做属性与类型校验；storaged 用 `SchemaManager` 解码 `RowReaderV2` / `RowWriterV2` 的属性值。`ServerBasedIndexManager` 同理提供索引定义。**「一份 schema、两处缓存」是存算分离架构的必然形态**。

**用户与权限也在 metad**。`future_createUser` / `future_dropUser` / `future_alterUser` / `future_grantRole` / `future_revokeRole` / `future_changePassword` 管理账号；graphd 侧 `PasswordAuthenticator::auth` 与 `PermissionCheck` / `PermissionManager` 做认证鉴权。`src/interface/graph.thrift` 的 `AuthResponse` 承载登录结果。

## 怎么实现的

**DDL 处理流程**： thrift 请求进入 `MetaServiceHandler::future_createTag` → `CreateTagProcessor::instance(kvstore_)` → 校验 space 存在、字段类型合法 → 用 `MetaKeyUtils` 编码 schema 键 → 写入 metad 的 KV（经 Raft）→ 通知 graphd/storaged 更新缓存。`future_heartBeat` 接收各节点心跳，`ActiveHostsMan` 维护存活主机列表，`future_listParts` / `future_getPartsAlloc` 返回分区分配。

**schema 缓存刷新**：graphd 的 `ServerBasedSchemaManager` 在 `QueryEngine::init` 时创建，按需从 metad 拉取 schema 并缓存；storaged 的 schema 同样来自 metad。schema 变更时依赖缓存失效或版本检查。`NebulaSchemaProvider::getVersion` 让 provider 可区分版本。

**TTL 与可空字段**：`getTTLInfo` 返回列的 TTL 配置，`NebulaSchemaProvider` 记录 `getNumNullableFields` 与字段偏移。`RowWriterV2::setNullBit` 在值编码中标记 NULL，`RowReaderV2::isNull` 读取。**schema 层把「哪些列可空、哪些列有 TTL」告诉 codec 层**。

**默认键空间**：`kDefaultSpaceId = 0` / `kDefaultPartId = 0` 用于集群级配置与系统数据；`EntryType` 区分不同元数据条目。这样元数据与图数据虽然都走 KV，但用前缀隔离。**「系统空间」是元服务的自举机制**。

## 关键取舍

**源码事实：** `src/meta/MetaServiceHandler.cpp` 有 `future_createSpace`、`future_createTag`、`future_createEdge`、`future_createUser`、`future_heartBeat` 等大量 future_ 前缀方法；`src/common/meta/SchemaManager.h` 定义 `getTagSchema`、`getSpaceVidLen`、`getPartsNum`、`NebulaSchemaProvider`；`NebulaSchemaProvider.cpp` 有 `getNumFields`、`getFieldName`、`getFieldType`、`getTTLInfo`；`MetaKeyUtils.h` 定义 `kDefaultPartId`、`kDefaultSpaceId`、`EntryType`。

**架构推论：** 「handler 薄、processor 厚」让每个 DDL 可单测，且 handler 不承载业务逻辑——**元数据服务的可维护性来自操作对象的拆分**。

**架构推论：** 「schema 版本化」让历史数据在新 schema 下仍可读，是在线变更的基础；代价是 reader 要处理多版本分支。

**架构推论：** 「schema 两处缓存」提升访问速度，但引入缓存不一致窗口——DDL 后要等缓存刷新才全局生效。

**架构推论：** 「权限与 schema 同在 metad」让认证与类型校验共享同一元数据源，避免用户定义分散。

**而有一处主核明显更强：** 主核 `engine/db/` 的 catalog 与数据在同一进程、同一事务边界内，DDL 与 DML 的一致性由 catalog 版本与锁保证；NebulaGraph 的 schema 变更经 metad Raft 后再异步刷新 graphd/storaged 缓存，存在「schema 已变但某节点仍用旧版」的窗口。对 agent 工程而言，**「定义变更何时对所有执行者可见」是分布式系统的核心问题**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/meta/MetaServiceHandler.cpp` | `MetaServiceHandler` / `future_createSpace` | DDL 与心跳入口 |
| `src/common/meta/SchemaManager.h` | `SchemaManager` / `getTagSchema` | schema 读取抽象 |
| `src/common/meta/NebulaSchemaProvider.cpp` | `NebulaSchemaProvider` / `getTTLInfo` | 版本化字段定义 |
| `src/common/utils/MetaKeyUtils.h` | `MetaKeyUtils` / `EntryType` | 元数据键前缀 |

## 参考

- [NebulaGraph 官方仓库](https://github.com/vesoft-inc/nebula)
- [NebulaGraph 元数据服务文档](https://docs.nebula-graph.io/master/1.introduction/3.nebula-graph-architecture/3.meta-service/)
- [NebulaGraph 权限管理文档](https://docs.nebula-graph.io/master/7.data-security/1.authentication/)

## 与主核 / AI 的关系

主核 `engine/db/` 用 catalog 统一管理 DDL 与类型；NebulaGraph 用 metad 服务集中管理 schema 与权限，再下发到各节点。

**第一，集中定义 + 本地缓存是可扩展路径。** `ServerBasedSchemaManager` 让 graphd 不必每查询都访问 metad；agent 的工具 schema 也应集中定义、本地缓存，并记录版本。

**第二，版本化 schema 支撑在线演进。** `getVersion` 让旧数据可读；agent 的记忆格式与工具输出格式也应版本化，避免升级后历史数据失效。

**第三，定义变更的可见性要显式。** 主核 catalog 同进程即时可见，NebulaGraph 靠缓存刷新；agent 更新工具描述后，要确认所有执行者都已加载新版本。

**第四，权限与类型同源更省心。** metad 同时管用户与 schema；agent 的工具权限与参数校验若来自同一份定义，可减少不一致。

**第五，主核的一致性窗口更小。** 主核 DDL 与 DML 在同一事务边界，NebulaGraph 的异步缓存提醒我们：跨组件定义变更必须设计失效与回滚策略。
