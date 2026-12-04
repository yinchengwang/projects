---
project: solr
feature: managed-schema-zk-versioning
title: 托管 Schema 的版本协商
page_type: feature
schema_version: 1
refs:
  - path: solr/core/src/java/org/apache/solr/schema/IndexSchema.java
    symbols: [IndexSchema, getUniqueKeyField, getFieldOrNull, isMutable, getCopyFieldsList, loadFields]
  - path: solr/core/src/java/org/apache/solr/schema/ManagedIndexSchema.java
    symbols: [ManagedIndexSchema, persistManagedSchema, persistManagedSchemaToZooKeeper, addFields, getSchemaZkVersion, SchemaChangedInZkException]
  - path: solr/core/src/java/org/apache/solr/schema/ManagedIndexSchemaFactory.java
    symbols: [ManagedIndexSchemaFactory, DEFAULT_MANAGED_SCHEMA_RESOURCE_NAME, upgradeToManagedSchema, create]
  - path: solr/core/src/java/org/apache/solr/schema/SchemaManager.java
    symbols: [SchemaManager, performOperations]
  - path: solr/core/src/java/org/apache/solr/handler/SchemaHandler.java
    symbols: [SchemaHandler, handleRequestBody, registerV2]
  - path: solr/core/src/java/org/apache/solr/schema/FieldType.java
    symbols: [FieldType, isPointField]
---
## 一句话职责

`ManagedIndexSchema` 把 schema 变成「一个不可变对象 + 一个 ZooKeeper 版本号」，任何加字段 / 改字段都靠「浅拷贝出新对象 → 用版本号 CAS 写回 → 冲突就重试」来保证多副本下只有一份赢家。

## 机制是什么

`IndexSchema` 的注释写明它「contains information about the valid fields in an index and the types of those fields」。它的字段是一组散列表与数组：`fields`（显式字段名 → SchemaField）、`dynamicFields`（排序后的 `DynamicField[]`）、`copyFieldsMap` 与 `dynamicCopyFields`、`fieldsWithDefaultValue`、`requiredFields`。排序是为了让 `getFieldOrNull` 里 `for (DynamicField df : dynamicFields)` 的最长前缀匹配可以提前结束。

关键一点是 `IndexSchema.isMutable()` 直接 `return false;`。基类是不可变的；可写能力由 `ManagedIndexSchema`（`final class`）覆写提供。

`ManagedIndexSchemaFactory` 负责「托管」这件事本身。它的常量组划出了文件名迁移史：`DEFAULT_MANAGED_SCHEMA_RESOURCE_NAME = "managed-schema.xml"`、`LEGACY_MANAGED_SCHEMA_RESOURCE_NAME = "managed-schema"`（无扩展名）、`UPGRADED_SCHEMA_EXTENSION = ".bak"`、配置键 `MANAGED_SCHEMA_RESOURCE_NAME = "managedSchemaResourceName"`。`init` 里两处硬校验：`mutable` 与 `managedSchemaResourceName` 两个参数被 `args.remove(...)` 吃掉，剩下的参数只要非空就抛 "Unexpected arg(s): "；且 `managedSchemaResourceName` 不允许等于 `schema.xml`（抛 "managedSchemaResourceName can't be 'schema.xml'"）——**托管文件名不能占用非托管文件名**，避免加载时无法区分两者。`lookupZKManagedSchemaPath` 里还有一条兼容逻辑：若 ZooKeeper 上存在旧的 `managed-schema` 节点就优先用它，注释写 "dealing with falling back to the legacy managed-schema file"。

`create()` 先看 loader 是不是 `ZkSolrResourceLoader`：是则从 ZooKeeper 读 `managedSchemaPath` 并用返回的 `stat.getVersion()` 记下 `schemaZkVersion`；否则读本地文件。两个分支都有一个「托管文件不存在就退回读原始 schema 文件」的回退，回退时把 `shouldUpgrade` 置真，最后在 `schema.getSchemaUpdateLock()` 上同步执行 `upgradeToManagedSchema()`。升级动作本身也分两路：ZooKeeper 走 `zkUgradeToManagedSchema()`；本地则 `schema.persistManagedSchema(true)`（注释强调 "Only create it - don't update it if it already exists"），然后把原 schema 文件 `Files.move` 成带 `.bak` 后缀的名字。改名失败只 `log.warn("... PLEASE REMOVE THIS FILE.")` 而不抛异常——**升级的可选步骤失败不阻断主流程**。

第三个要件是 `FieldType.isPointField()`。它标记数值 / 日期这类以 BKD 点树存储的类型：这类字段不支持老的 `enum` 分面法（`SimpleFacets` 里注释写 "Point Fields don't support enum method"），schema 变更时也要按类型重建对应的字段对象。

## 怎么实现的

写入路径第一跳在 `SchemaHandler.handleRequestBody`。它把请求体解析成一串 schema 命令，再 `new SchemaManager(req).performOperations(operationList)`。它的 `getPermissionName` 区分读（`SCHEMA_READ_PERM`）与写（`SCHEMA_EDIT_PERM`），`registerV2()` 为真表示同一套逻辑还挂在 v2 API 上。

第二跳在 `SchemaManager.performOperations`。它先看 `schema instanceof ManagedIndexSchema && schema.isMutable()`，否则直接回 "schema is not editable"。真正干活的是 `doOperations`：进 `synchronized (req.getSchema().getSchemaUpdateLock())`，然后 `while (!timeOut.hasTimedOut())` 循环——每轮都 `getFreshManagedSchema` 重新取服务端最新版本（**不是拿本地缓存的那份去改**），逐条执行操作，最后看 `canApplyWithoutReload(operations, managedIndexSchema)`：纯增量就走「persist + `core.setLatestSchema`」这条不需要 reload 的快路，否则走 configset 重新上传 + reload 的重路。

第三跳在 `ManagedIndexSchema.addFields`。它先 `shallowCopy(true)` 拷一份新对象，在新对象上 `fields.put`、维护 `fieldsWithDefaultValue` 与 `requiredFields`、通过 `registerCopyField` 补 copyField，再 `postReadInform()` 与 `refreshAnalyzers()`，最后若 `persist` 为真则 `persistManagedSchema(false)`。注意它抛的两类异常：字段已存在抛 `FieldExistsException`（400），版本冲突抛 `SchemaChangedInZkException`（409）。

第四跳是 CAS 落盘。`persistManagedSchemaToZooKeeper(createOnly)` 里 `createOnly` 时用 `zkClient.create(path, data, CreateMode.PERSISTENT)` 并容忍 `NodeExistsException`；非 createOnly 时 `zkClient.setData(managedSchemaPath, data, schemaZkVersion)`，成功则把返回 `stat.getVersion()` 记回 `schemaZkVersion`，遇 `BadVersionException` 就置 `schemaChangedInZk = true` 并抛 `SchemaChangedInZkException`。`SchemaManager` 捕获它、`log.info("Schema was modified by another node. Retrying..")`、`continue` 重来一轮——**重试用的是重新读到的版本，不是同一份旧版本的反复尝试**。

## 关键取舍

**源码事实：** `IndexSchema.isMutable()` 是 `return false;`；`ManagedIndexSchema` 声明为 `final class`；`DEFAULT_MANAGED_SCHEMA_RESOURCE_NAME` 字面量是 `"managed-schema.xml"`；`persistManagedSchemaToZooKeeper` 的注释写 "using optimistic concurrency" 且 "If createOnly is false, success is when the schema is persisted - this will only happen if schemaZkVersion matches the version in ZooKeeper"；冲突时抛 `SchemaChangedInZkException(ErrorCode.CONFLICT, msg + ", retry.")`；`SchemaManager.doOperations` 每轮都 `getFreshManagedSchema` 并区分 `additiveOnly` 快路与重路。

**架构推论：** 不可变对象 + 版本号 CAS，是把并发控制从锁挪到数据本身；代价是每次变更都要深拷一份 schema，字段极多时内存与 GC 压力可观。

**架构推论：** 把「纯增量」识别出来单独走快路，等于承认 reload 是最贵的一步，能省则省；这条优化只在 `canApplyWithoutReload` 判为真时成立，说明正确性优先于性能。

**架构推论：** 失败返回 409 而不是自动重试，把重试责任留在客户端/调用层（`SchemaManager` 是 Solr 内部的调用层）；这样 HTTP 语义干净，但要求所有调用点都得处理冲突。

**架构推论：** 文件名迁移用「旧的优先」而不是「新的优先」（`lookupZKManagedSchemaPath` 先查 `managed-schema`），意味着兼容性优先于整洁性——老集群不会因为升级而读错文件，代价是两套文件名要长期并存，且注释里那句 "This method is duplicated in ManagedIndexSchema" 说明这份重复逻辑已经被复制到了另一个类。

**架构推论：** 升级时把原 schema 改名成 `.bak` 但失败只警告，等于承认「改名只是卫生措施」而不是正确性的一部分；真正的不变量是「托管文件存在且版本号单调」，其余都是可选的整洁度。

**架构推论：** `persistManagedSchema` 先判 `loader instanceof ZkSolrResourceLoader` 再决定落 ZooKeeper 还是本地文件，等于用「加载器类型」充当运行模式标志；这让同一份代码天然支持单机与云两种部署，代价是「云模式」这件事被隐式表达，读代码时必须先看 loader 是谁。

**架构推论：** `createOnly` 参数把「首次创建」与「后续更新」的语义压进同一个方法：前者容忍 `NodeExistsException` 并忽略版本号，后者检查 `BadVersionException`。两种语义共用一条代码路径，靠一个布尔切换，减少了重复但增加了阅读负担。

**而有一处主核明显更强：** 主核 `engine/db/` 的 catalog 变更有事务与 WAL 兜底（`src/wal/wal.c` 前滚 + `src/catalog/catalog_lock.c` 加锁），失败可以回滚到变更前；Solr 的 schema 只有「版本号不许倒退」这一条不变量，**没有「变更中途崩了能回到旧 schema」的回滚路径**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/schema/IndexSchema.java` | `IndexSchema` | 字段 / 动态字段 / copyField 的只读容器 |
| `solr/core/src/java/org/apache/solr/schema/IndexSchema.java` | `isMutable` | 基类恒 false，是「不可变」的声明点 |
| `solr/core/src/java/org/apache/solr/schema/IndexSchema.java` | `loadFields` | 解析 `<fields>` 与动态字段并建索引 |
| `solr/core/src/java/org/apache/solr/schema/IndexSchema.java` | `getUniqueKeyField` | 唯一键，写入与 RTG 的定位依据 |
| `solr/core/src/java/org/apache/solr/schema/IndexSchema.java` | `getFieldOrNull` | 先查显式表再按动态字段前缀匹配 |
| `solr/core/src/java/org/apache/solr/schema/ManagedIndexSchema.java` | `addFields` | 浅拷贝 → 改新对象 → 可选持久化 |
| `solr/core/src/java/org/apache/solr/schema/ManagedIndexSchema.java` | `persistManagedSchemaToZooKeeper` | 用 schemaZkVersion 做 CAS 写 |
| `solr/core/src/java/org/apache/solr/schema/ManagedIndexSchema.java` | `SchemaChangedInZkException` | 版本冲突信号，映射到 409 |
| `solr/core/src/java/org/apache/solr/schema/ManagedIndexSchemaFactory.java` | `create` | 读 ZK 或本地 schema 并记录版本号 |
| `solr/core/src/java/org/apache/solr/schema/ManagedIndexSchemaFactory.java` | `upgradeToManagedSchema` | 首次托管时把原 schema 落成托管文件 |
| `solr/core/src/java/org/apache/solr/schema/SchemaManager.java` | `performOperations` | 批量命令 + 超时窗口内重试的入口 |
| `solr/core/src/java/org/apache/solr/handler/SchemaHandler.java` | `handleRequestBody` | `/schema` 的 HTTP 落到 SchemaManager |
| `solr/core/src/java/org/apache/solr/schema/FieldType.java` | `isPointField` | 区分点树类型，影响分面法选择 |

## 参考

- [Solr 托管 Schema 参考](https://solr.apache.org/guide/solr/latest/indexing-guide/schema-elements.html)
- [Solr Schema API 参考](https://solr.apache.org/guide/solr/latest/configuration-guide/schema-api.html)
- [ZooKeeper 版本与 setData 语义](https://zookeeper.apache.org/doc/current/zookeeperProgrammers.html)
- [Apache Solr 源码仓库](https://github.com/apache/solr)

## 与主核 / AI 的关系

对照主核 `engine/db/`：那边 schema 是 catalog 系统表的行，变更走事务与 WAL；这边 schema 是一个不可变 Java 对象，变更靠版本号 CAS。两者都在回答「多副本/多事务下谁的定义算数」，但一边靠事务原子性，一边靠乐观并发。

**其一，把并发控制放进数据本身。** `schemaZkVersion` 不是锁，是一个随数据走的整数。agent 的多进程共享状态（共享记忆、共享提示词）也该带这样的版本号，写入时校验版本，冲突就重读重算。

**其二，重试要重读，不能重放。** `SchemaManager` 每轮 `getFreshManagedSchema`，否则重试等于把旧版本再提交一次。agent 的乐观重试逻辑必须把「读取最新」和「应用变更」绑在一轮里。

**其三，把昂贵路径识别出来单独优化。** `canApplyWithoutReload` 把纯增量操作挑出来走不 reload 的快路。agent 的配置更新也应先判断「这次改动是否需要重建索引/重载模型」，能局部更新就别整体重启。

**其四，冲突就该显式报错。** 抛 `SchemaChangedInZkException` 映射 409，而不是悄悄覆盖。agent 的多写者场景同样应把「有人抢先改了」暴露成可重试的明确信号，而不是最后写者胜。

**其五，不可变对象是最省事的并发模型。** 每次变更都造新对象，读侧永远无需加锁。agent 的对话状态、工具定义这类被广泛读取的数据，用「换新对象」比「就地修改 + 读写锁」更不容易出错。

**而有一处主核明显更强：** 主核的 catalog 变更写在 WAL 里（`src/wal/wal.c` 负责前滚、`recovery.c` 负责重放），崩了能重放到一致状态；Solr 的 schema 写入只有一次 `setData`，写成功就是成功，**中间态不可回滚、也无法验证「写到一半」的情况**。
