---
project: solr
feature: managed-schema-runtime-evolution
title: 托管 schema 的运行时演进
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/handler/SchemaHandler.java
    symbols: [SchemaHandler, handleRequestBody, registerV2]
  - path: solr/core/src/java/org/apache/solr/schema/SchemaManager.java
    symbols: [SchemaManager, performOperations, doOperations, canApplyWithoutReload, OpType, ADD_FIELD, getFreshManagedSchema, openSearcherWithLatestSchema]
  - path: solr/core/src/java/org/apache/solr/schema/ManagedIndexSchema.java
    symbols: [ManagedIndexSchema, addFields, newField, shallowCopy, refreshAnalyzers, persistManagedSchema, persistManagedSchemaToZooKeeper, getSchemaZkVersion, SchemaChangedInZkException, FieldExistsException, waitForSchemaZkVersionAgreement]
  - path: solr/core/src/java/org/apache/solr/schema/ManagedIndexSchemaFactory.java
    symbols: [ManagedIndexSchemaFactory, DEFAULT_MANAGED_SCHEMA_RESOURCE_NAME, create, upgradeToManagedSchema]
  - path: solr/core/src/java/org/apache/solr/core/SolrCore.java
    symbols: [SolrCore, getLatestSchema, setLatestSchema, getSearcher]
  - path: solr/core/src/java/org/apache/solr/schema/IndexSchema.java
    symbols: [IndexSchema, getSchemaUpdateLock, isMutable]
---

# 托管 schema 的运行时演进

## 先讲个场景

一个在线搜索服务上线后，业务方要求给文档新增一个 `brand` 字段，用于按品牌筛选。传统做法要改 `schema.xml`、重启每个节点、重建配置集，服务在这段时间里要么停机要么查询报错。Solr 的托管 schema（managed schema）提供了另一条路：应用在运行中向 `/schema` 发一条 `add-field` 命令，几秒后新字段就能写入和查询，旧字段与已有查询一字不用改。这个能力看起来只是"加个字段"，实际上把三件难事绑在了一起——**改的对象必须能被替换而不是就地修改、改的结果必须能持久化到配置覆盖层、多节点并发改必须靠版本号仲裁**。这一页沿着 `SchemaHandler` → `SchemaManager` → `ManagedIndexSchema` 的调用链，讲清一次 `add-field` 到底如何走完这三关，为什么纯增量字段可以免 reload，以及当两个节点同时改 schema 时谁让谁。运维最直观的收益是变更窗口从"一次停机维护"压缩成"一次 HTTP 调用"，但代价是调用方必须理解这套"快照换代 + 版本号 CAS + 异步生效"的组合，否则会在"字段已加却查不到"这类问题上卡住。本文把每个中间对象的状态都摊开来讲，目标是让读者读完能自己判断：某次 schema 变更到底走了快路还是慢路、当前版本停在哪一步、出问题该看哪个异常。

<figure class="wiki-viz" data-viz="solr-runtime-schema-add-seq" data-kind="sequence-diagram" data-title="添加字段请求从 API 到 schema 对象与配置层的时序"></figure>

## 一句话职责

`SchemaHandler` 接收运行时 schema 变更请求，`SchemaManager` 在 schema 更新锁内重读最新 schema 并执行一批 `SchemaChange`，`ManagedIndexSchema` 通过浅拷贝造出新 schema、把它持久化到配置资源，再经 `SolrCore.setLatestSchema` 换上内存指针，使运行中新增字段不必停机重建。

## 机制是什么

### 托管模式是一个 boolean，不是一套新类

`IndexSchema.isMutable()` 在基类里直接返回 false，可写能力全部来自 `ManagedIndexSchema`：它用一个 `final boolean isMutable` 字段记住自己是否可改，构造时由 `ManagedIndexSchemaFactory` 的 `mutable` 参数（默认 true）决定。`SchemaManager.performOperations` 的第一件事就是 `schema instanceof ManagedIndexSchema && schema.isMutable()`，不满足就返回 "schema is not editable"。所以"开启托管模式"并非部署两套系统，而是把 schema 工厂换成 `ManagedIndexSchemaFactory`、让 core 持有一个 `isMutable = true` 的 `ManagedIndexSchema` 实例。`DEFAULT_MANAGED_SCHEMA_RESOURCE_NAME` 是 `managed-schema.xml`，`upgradeToManagedSchema` 会在首次加载时把旧的 `schema.xml` 转成托管文件并用 `persistManagedSchema(true)` 落盘。

### 一次变更在锁内完成，而且会重读最新 schema

`SchemaManager.doOperations` 用 `synchronized (req.getSchema().getSchemaUpdateLock())` 把整批操作包起来。`schemaUpdateLock` 是工厂创建的一个对象，被所有代次的 `ManagedIndexSchema` 共享——**它不属于某一个 schema 快照，而是属于这条更新通道**。锁内每一轮先调 `getFreshManagedSchema(core)`：在 ZooKeeper 模式下从配置集 znode 重新读一遍 schema 文件，把读到的 znode version 作为新 schema 的 `schemaZkVersion`；读不到就退回当前内存 schema。这个"每轮重读"是乐观并发的前半段——先看到最新版，再尝试写入。锁的粒度是"整批操作 + 一次持久化"，所以同一时刻只有一个节点或一个请求能推进这条更新通道，但等待锁的调用方拿到锁后一定会重读，不会基于陈旧快照做判断。`updateTimeOut` 只约束这个循环的时间预算，不约束锁等待本身。

### 变更先写配置层，再换内存指针

`doOperations` 把请求映射成 `OpType` 枚举。`ADD_FIELD` 的执行体先用 `managedIndexSchema.newField(name, type, props)` 造 `SchemaField`，再调 `managedIndexSchema.addFields(List.of(field), Map.of(), false)`。`addFields` 内部 `shallowCopy(true)` 造新 schema，把新字段放进 `newSchema.fields`，依次跑 `postReadInform()` 与 `refreshAnalyzers()`，但传进来的 `persist = false` 表示**这里不落盘**——持久化由 `doOperations` 在整批成功后统一做。之后分两条路：纯增量批次走 `persistManagedSchema(false)` + `core.setLatestSchema(managedIndexSchema)`；需要 reload 的批次把新 schema 序列化成字符串，通过 `ZkController.persistConfigResourceToZooKeeper` 写到配置层，再调 `CoreContainer.reload`。**变更总是先落到配置资源，再让内存看到新对象**，顺序反了就会出现"内存改了但重启后丢失"。

### 纯增量字段可以免 reload

`canApplyWithoutReload(operations, schema)` 遍历整批操作，只允许 `ADD_FIELD`、`ADD_DYNAMIC_FIELD`、`ADD_COPY_FIELD` 三种；v2 单字段端点用的 `UPSERT_FIELD` 会先看目标字段在本轮起始 schema 里是否已经显式存在：不存在按 `ADD_FIELD` 算，存在按 `REPLACE_FIELD` 算（后者不在允许列表里，必须 reload）。判定用的是**本轮起始的 schema**，不是批次执行中的中间状态——代码注释明确说 reload 决策看的是请求前 core 持有的 schema 净效果。判定为 true 时走快路：持久化 + `setLatestSchema` + `openSearcherWithLatestSchema(core)`，后者通过 `core.getSearcher(true, false, waitSearcher)` 重开 searcher 让查询立刻看到新 schema，不重建整个 core。

<figure class="wiki-viz" data-viz="solr-runtime-schema-reload-branch" data-kind="flow-chart" data-title="canApplyWithoutReload 把批次分为免 reload 快路与重建 core 慢路"></figure>

### 版本号 CAS 让并发变更可回滚

`persistManagedSchemaToZooKeeper` 是乐观并发的后半段：它把 schema 序列化成字节，用 `zkClient.setData(managedSchemaPath, data, schemaZkVersion)` 带期望版本写入，成功后用返回的 `stat.getVersion()` 更新本地版本。若期间别的节点改过 znode，抛 `KeeperException.BadVersionException`，代码转成 `SchemaChangedInZkException(ErrorCode.CONFLICT, "...retry.")`。`doOperations` 捕获这个异常后 `continue` 重跑整个 while 循环——重新 `getFreshManagedSchema`、重放操作、再 CAS。超时用 `updateTimeOut`（秒）控制，`new TimeOut(updateTimeOut, TimeUnit.SECONDS, TimeSource.NANO_TIME)`；超时仍未成功就报 "Timed out"。因为每轮都是重读后重放，**同一批操作不会被应用两次**：上一轮 CAS 失败意味着 znode 没被改，新字段没有落盘。值得注意的是，重试单位是一整批 `SchemaChange` 而不是单个操作——批次里前面的 add-field 与后面的 add-copy-field 会一起重放，所以每个 `OpType.perform` 都必须是幂等的。单机模式没有 CAS：本地 `persistManagedSchema` 直接写文件并 `IOUtils.fsync`，单机也没有第二个写者需要仲裁。

### 集群里还要等副本追上

ZooKeeper 模式持久化成功后，`doOperations` 调 `waitForOtherReplicasToUpdate`，后者转给 `ManagedIndexSchema.waitForSchemaZkVersionAgreement`：它列出集合里的活跃副本（跳过本节点），用线程池并发请求每个副本的 `/schema/zkversion`，比对返回版本是否等于 `latestVersion`，最多等 `timeOut` 剩余秒数。代码注释解释了为什么不拿着 schema 更新锁等：**避免并发 schema 更新时出现有时间上限的分布式死锁**。单机模式下没有这个等待，走 `openSearcherWithLatestSchema` 让查询侧看到新 schema。副本侧的版本检查走 `GetZkSchemaVersionCallable`，它向副本的 base URL 发 `/schema/zkversion` 请求；超时后会打日志列出哪些副本没追上，并把失败汇总成一条 SolrException。值得注意的是，这段等待只保证"看到一致的版本号"，不保证所有副本的 searcher 都已重开——`ZkIndexSchemaReader` 在收到 znode 变更事件后才更新本地 schema，查询侧最终一致。

<figure class="wiki-viz" data-viz="solr-runtime-schema-version-state" data-kind="state-diff" data-title="字段添加前后 schema 字段列表与版本号的变化"></figure>

## 数据结构长什么样

### ManagedIndexSchema 的可变状态

`ManagedIndexSchema` 持有 `final boolean isMutable`、`int schemaZkVersion`、`String managedSchemaResourceName`、`Object schemaUpdateLock` 四个字段，以及从 `IndexSchema` 继承的 `fields`（`Map<String, SchemaField>`）、`fieldsWithDefaultValue`、`requiredFields`、`dynamicFields`、`copyFieldsMap`、`copyFieldTargetCounts` 等容器。其中 `schemaZkVersion` 不是 final——每次成功持久化后用 znode 的新版本刷新它。`schemaUpdateLock` 是 final 且跨代次共享，保证同一条更新通道上的所有 schema 对象都用同一把锁。`isMutable` 为 true 时，`addFields` / `deleteFields` / `replaceField` 等方法才允许执行，否则直接抛 "This ManagedIndexSchema is not mutable."。

### 一次 add-fields 造出的新对象长什么样

`addFields` 先 `shallowCopy(true)`。这个浅拷贝把 `fields`、`fieldsWithDefaultValue`、`requiredFields` 三个容器复制成新的可变集合（注释写 "These need new collections, since addFields() can add members to them"），而 `copyFieldsMap`、`copyFieldTargetCounts`、`dynamicFields` 等不会新增成员的容器直接共享引用。构造新对象时把 `isMutable`、`schemaZkVersion`、`schemaUpdateLock` 原样传过去，再调 `postReadInform()` 重建字段间引用、`refreshAnalyzers()` 重建分析器缓存。返回的 `newSchema` 是一个与旧 schema 共享大部分只读结构、只在字段容器上分叉的新快照。

### 三个异常把失败分成三类

`addFields` 遇到同名字段抛 `FieldExistsException(ErrorCode.BAD_REQUEST, "Field '…' already exists.")`；`persistManagedSchemaToZooKeeper` 遇到版本冲突抛 `SchemaChangedInZkException(ErrorCode.CONFLICT, …)`；不可变 schema 上的写操作抛 `SolrException(ErrorCode.SERVER_ERROR, …)`。三者分别对应"用户配置错"、"并发冲突"、"环境配置错"，`SchemaManager` 只对第二类重试，对第一类收集到 errors 列表后终止整批。这三个异常的层次也提示排障顺序：先看配置是否写错，再看是否有人并发改过，最后才怀疑部署形态不对。

### SchemaChange 与 OpType 的映射

请求体经 `req.getCommands(false)` 解析成 `CommandOperation` 列表，再由 `SchemaManagerUtils.convertToSchemaChangeOperations` 转成 `SchemaChange`（`UpsertFieldOperation`、`AddCopyFieldOperation`、`DeleteFieldOperation` 等具体子类）。`OpType.get(op.operationType)` 把字符串操作名映射成枚举：`add-field` → `ADD_FIELD`、`upsert-field` → `UPSERT_FIELD`、`add-copy-field` → `ADD_COPY_FIELD` 等等。每个枚举常量覆写 `perform(SchemaChange, SchemaManager)`，把"操作类型"与"怎么改 schema"绑在一起——这是新增操作类型时唯一需要扩展的地方。`SchemaChange` 本身只是数据的载体，不带行为；行为全在 `OpType` 枚举里，所以 `doOperations` 的循环体不必写 `if (op instanceof ...)` 的类型判断，新增操作也不该往主循环里塞分支。

### 配置层里的 schema 与覆盖层

`SchemaHandler.handleRequestBody` 的 POST 分支先检查 `isImmutableConfigSet`，不可变配置集直接拒绝。持久化路径里 schema 被序列化后写到配置集 znode（文件名 `managed-schema.xml`），与 `ConfigOverlay` 分开存放。`SolrCore` 的 config update listener 同时监听 solrconfig、overlay 与 managed schema 三者的版本（代码里分别读 `getZnodeVersion()`、`getOverlay().getVersion()`、`getSchemaZkVersion()`），任何一个变了都触发 core 重载判定。**"配置覆盖层"在源码里是 `ConfigOverlay`，schema 变更则是独立 znode**——这是理解"变更先写配置层"时最容易混淆的一点。三者分开存放也解释了为什么 `SchemaManager` 在持久化 schema 之后还要调 `CoreContainer.reload`：znode 变了不等于 core 已经重新装配，reload 才是把三份配置重新读进一个新 core 的那一步。

## 怎么实现的

### 第一步：请求进入 SchemaHandler

`SchemaHandler.handleRequestBody` 根据 HTTP 方法分派：POST 走变更、GET 走查询。POST 分支先拒绝不可变配置集与空 content stream，然后把流解析成 `CommandOperation` 列表，用 `CommandOperation.captureErrors(ops)` 收集解析错误，再经 `SchemaManagerUtils.convertToSchemaChangeOperations` 转成 `SchemaChange` 列表，交给 `new SchemaManager(req).performOperations(operationList)`。任何一步有错误都抛 `SolrErrorWrappingException` 并带 `BAD_REQUEST`。`registerV2()` 返回 true 表示这个 handler 也挂在 v2 API 路径上——v2 单字段端点产生的就是 `UPSERT_FIELD` 操作。

### 第二步：performOperations 检查可变性

`performOperations` 拿 `req.getCore().getLatestSchema()` 判类型与 `isMutable()`，不可编辑直接返回 `List.of(Map.of(ERR_MSGS, "schema is not editable"))`。这一步把"能不能改"的判定放在唯一入口，后面的 `doOperations` 只处理可写 schema。

### 第三步：进入更新锁与时间预算

`doOperations` 对空操作列表直接返回空。否则创建 `TimeOut(updateTimeOut, TimeUnit.SECONDS, TimeSource.NANO_TIME)`，`updateTimeOut` 来自 solrconfig（小于 1 时取默认值）。整个 while 循环包在 `synchronized (req.getSchema().getSchemaUpdateLock())` 里，锁对象来自工厂，跨 schema 代次共享。时间预算同时约束 CAS 重试次数和副本等待。

### 第四步：重读最新 schema 并判定批次性质

循环内先 `managedIndexSchema = getFreshManagedSchema(req.getCore())`，在 ZK 模式下从 znode 重建 `ManagedIndexSchema`，并把 znode version 塞进新对象的 `schemaZkVersion`。接着 `canApplyWithoutReload(operations, managedIndexSchema)` 判定整批是否纯增量：`UPSERT_FIELD` 按本轮 schema 里是否存在显式字段转成 `ADD_FIELD` 或 `REPLACE_FIELD`，只有三种 add 操作全满足才返回 true。

### 第五步：逐个执行 SchemaChange

对 `operations` 里每个 `op`，`OpType.get(op.operationType).perform(op, this)` 执行。`ADD_FIELD` 的执行体确保 `name` 与 `type` 非空，用 `newField(name, type, convertToMapExcluding(...))` 造 `SchemaField`，再 `addFields(List.of(field), Map.of(), false)` 得到一个新 schema 并赋回 `mgr.managedIndexSchema`。任何 `SchemaOperationException` 都被收集进 errors 列表（带操作名与错误体），不立即终止——这样一批里多个错误能一次返回给调用方。收集完若 errors 非空就 break 出循环。

### 第六步：走快路——纯增量免 reload

`additiveOnly == true` 时，先 `managedIndexSchema.persistManagedSchema(false)`。单机模式下它写本地 `managed-schema.xml` 并 fsync；ZK 模式下转 `persistManagedSchemaToZooKeeper(false)` 做版本化 CAS。成功后记下 `latestVersion = getSchemaZkVersion()`，调 `core.setLatestSchema(managedIndexSchema)` 换内存指针，置 `appliedWithoutReload = true`。若抛 `SchemaChangedInZkException`，打日志 "Schema was modified by another node. Retrying.." 并 `continue` 重跑整个循环。

### 第七步：走慢路——需要 reload 的变更

非纯增量批次在 ZK 模式下先把 schema 序列化到 `StringWriter`，拿 `/config` handler 的 `getReloadLock().tryLock()`：拿到锁才调 `ZkController.persistConfigResourceToZooKeeper(zkLoader, getSchemaZkVersion(), getResourceName(), bytes, true)` 写配置层，然后 `CoreContainer.reload(coreName, uniqueId)` 重建 core；拿不到锁就打日志 "Another reload is in progress. Not doing anything." 并等下一轮（时间预算内）。`ResourceModifiedInZkException` 同样触发重试。非 ZK 模式下先本地持久化再 `setLatestSchema` + reload。

### 第八步：锁外等待副本或重开 searcher

循环结束后，ZK 模式下调 `waitForOtherReplicasToUpdate(timeOut, latestVersion)`，用 `/schema/zkversion` 确认所有活跃副本都追上版本；单机且走了快路时调 `openSearcherWithLatestSchema(core)`，通过 `core.getSearcher(true, false, waitSearcher)` 与 `waitSearcher[0].get()` 同步等待新 searcher 上线。两者都放在 `schemaUpdateLock` 之外——注释明确说 autowarming 可能很慢，不能占着更新锁。最后若 errors 为空但已超时，补一条 "Timed out" 错误返回。

## 一次操作里数据怎么变

跟踪一次 `add-field {name:brand, type:string}`，看六个量：schema 对象、字段容器、版本、配置层、内存指针、searcher。这张表把"改了什么"与"什么时候对外可见"分开——每一步只动一个位置，是整页最该对照着读的一张表。表的左列是观察的位置，右列是该位置在这一时刻的值；同一行里两列不同就说明这一步发生了换代或新增。请沿着"请求前 → 重读后 → addFields 后 → persist 后 → setLatestSchema 后 → searcher 重开后"六行自上而下读，就能看出每一步只改一个位置。

| 时点 | schema 对象 | fields 容器 | schemaZkVersion | 配置层 | core.schema 指针 | searcher |
|---|---|---|---|---|---|---|
| 请求前 | S0（不可变快照） | 无 brand | v=7 | znode 版本 7 | S0 | 旧 searcher(S0) |
| getFreshManagedSchema 后 | S0'（从 znode 重建） | 无 brand | v=7 | znode 版本 7 | 仍是 S0 | 旧 searcher(S0) |
| addFields 后 | S1 = S0'.shallowCopy | 新增 brand | v=7（未变，未持久化） | znode 版本 7 未变 | 仍是 S0 | 旧 searcher(S0) |
| persist 成功后 | S1 | brand 保持 | v=8（stat 新版本） | znode 版本 8 | 仍是 S0 | 旧 searcher(S0) |
| setLatestSchema 后 | S1 | brand 保持 | v=8 | znode 版本 8 | S1 | 旧 searcher(S0) |
| openSearcher 后 | S1 | brand 保持 | v=8 | znode 版本 8 | S1 | 新 searcher(S1) |

四个观察点：**第一，addFields 只改内存对象，不碰配置层**——`persist` 传 false，版本号从 7 到 8 发生在 persist 那一刻。**第二，setLatestSchema 之前 core 仍指向 S0**——旧请求拿到的 schema 始终是它开始时的快照。`SolrCore.getLatestSchema` 的注释说 "schema remains stable for the lifetime of a request"，`SolrIndexSearcher.getSchema()` 才是与 searcher 匹配的那份。**第三，searcher 换代晚于 schema 换代**——`openSearcherWithLatestSchema` 在锁外执行，新字段在 searcher 重开后才对查询可见。**第四，若另一节点在 persist 前把 znode 改到 v=8，本轮 CAS 用期望 v=7 失败，S1 被丢弃，下一轮从 v=8 重建再重放 add-field**，最终字段出现一次而不是两次。把四个观察点连起来得到一条时间线：内存造对象 → 配置层持久化 → core 换指针 → searcher 换代，四步之间都有短暂的时间窗，任意时刻去问"字段加好了吗"都必须先说明问的是哪一层。如果调用方在 persist 成功后、setLatestSchema 之前立刻发查询，查询仍走旧 searcher(S0)，自然看不到 brand——这不是 bug，而是"可见性与生效时点分开"的直接后果。运维排查时可以先从 `/schema` 接口读字段列表确认配置层已包含 brand，再从 `/schema/zkversion` 确认版本号已推进，最后才怀疑 searcher 尚未重开；三个入口对应三个时间点，逐一排除即可定位卡在哪一步。

## 关键取舍

**源码事实：** `canApplyWithoutReload` 的判定针对"本轮起始 schema"而非批次中间态；`addFields` 传 `persist = false`，持久化集中在 `doOperations`；`persistManagedSchemaToZooKeeper` 用 `zkClient.setData(path, data, schemaZkVersion)` 做 CAS，冲突抛 `SchemaChangedInZkException(CONFLICT, …retry.)`；`waitForOtherReplicasToUpdate` 在 `schemaUpdateLock` 外执行。

**架构推论：** 用"浅拷贝 + 指针替换"而不是就地改字段表，换来了读路径完全无锁——正在服务的请求持有的 S0 永远不会被并发更新改写。代价是每个变更都造一个新 schema 对象，且调用方必须主动去 `getLatestSchema()` 拿最新指针。

**架构推论：** reload 决策与持久化被拆成两步且都基于"本轮起始状态"，这避免了批次内部顺序影响结果——先加字段再删同名字段与反过来，reload 判定一致。代价是 `canApplyWithoutReload` 需要额外查一次 `hasExplicitField`。

**架构推论：** ZK 模式用 CAS + 重试而不是分布式锁，把并发控制压缩到一个整数版本号上；但重试意味着操作必须幂等——`addFields` 对同名字段抛 `FieldExistsException`，正是为了在重放时能明确区分"字段已存在"与"重放成功"。

**取舍点：** 集群模式下 `waitForOtherReplicasToUpdate` 宁可超时报错也不无限等待，且特意在锁外等，牺牲了"更新返回时所有节点必定一致"的强保证，换取不死锁。这与主核用单一事务管理器裁决一致性的思路不同——Solr 把一致性责任分散到 znode 版本、core reload、searcher 换代三个环节。

## 边界与常见误解

- **以为"托管模式"会自动把所有变更都不停机**：其实只有 `ADD_FIELD` / `ADD_DYNAMIC_FIELD` / `ADD_COPY_FIELD` 三类纯增量操作走快路；替换字段类型、删字段等会触发 `CoreContainer.reload`，只是不必手工改文件重启，并非不重建 core。
- **以为 `addFields(persist=false)` 已经把变更写盘**：其实它只造新 schema 对象并 `refreshAnalyzers()`，`persistManagedSchema`/`persistManagedSchemaToZooKeeper` 由 `doOperations` 在整批成功后统一调用；只看 `addFields` 会误判字段已经生效。
- **以为版本冲突时字段会加两次**：其实 CAS 失败意味着 znode 未被改，`SchemaChangedInZkException` 让整批重读重放；`addFields` 的 `FieldExistsException` 只在同名字段确实已存在时抛，两者不会同时发生。
- **以为 `setLatestSchema` 一调用查询立刻看见新字段**：其实它只换 core 的 schema 指针；查询走的是 searcher 持有的 schema，必须等 `openSearcherWithLatestSchema` 重开 searcher 后才可见（ZK 模式则由副本下次 reopen 拿到）。
- **以为 schema 变更写在 ConfigOverlay 里**：其实 managed schema 是独立 znode，`ConfigOverlay` 只存 solrconfig 覆盖项；`SolrCore` 的 config update listener 同时监听三者，容易混为一谈。
- **以为版本冲突会无限重试下去**：其实重试受 `updateTimeOut` 约束，超时后返回 "Timed out" 错误；而且这时 schema 可能已经持久化成功，只是没能及时通知其他副本——调用方看到超时不能简单当成"变更没发生"，必须回查 `/schema/zkversion` 确认实际版本。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/handler/SchemaHandler.java` | `handleRequestBody` | schema 变更与查询的 HTTP 入口 |
| `solr/core/src/java/org/apache/solr/schema/SchemaManager.java` | `doOperations` / `canApplyWithoutReload` | 锁内重读、批次执行与 reload 决策 |
| `solr/core/src/java/org/apache/solr/schema/ManagedIndexSchema.java` | `addFields` / `shallowCopy` | 造新 schema 快照并写字段容器 |
| `solr/core/src/java/org/apache/solr/schema/ManagedIndexSchema.java` | `persistManagedSchemaToZooKeeper` | 带版本号的 CAS 持久化 |
| `solr/core/src/java/org/apache/solr/core/SolrCore.java` | `setLatestSchema` / `getSearcher` | 换 schema 指针与重开 searcher |
| `solr/core/src/java/org/apache/solr/schema/ManagedIndexSchemaFactory.java` | `DEFAULT_MANAGED_SCHEMA_RESOURCE_NAME` | 托管 schema 文件名与可变性开关 |

## 参考

- [Apache Solr 源码仓库](https://github.com/apache/solr)
- [Solr 官方参考指南：Schema API](https://solr.apache.org/guide/solr/latest/indexing-guide/schema-api.html)
- [SolrCloud 配置集与托管 schema](https://solr.apache.org/guide/solr/latest/configuration-guide/config-sets.html)
- [ZooKeeper 版本化更新与 CAS](https://zookeeper.apache.org/doc/current/zookeeperProgrammers.html)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 catalog：主核把 schema 元数据当可查询的系统表，DDL 在单一事务里改元数据与数据；Solr 把 schema 当一份版本化的配置资源，变更走"造新快照 + CAS + 指针替换"。两者都回避了就地修改共享元数据，但主核的一致性裁决点唯一，Solr 的裁决点分散在 znode 版本、core reload 与 searcher 换代三处。

**其一，热更新优先造新对象而不是就地改。** `shallowCopy(true)` 让正在服务的请求不感知变更，这与主核 MVCC 的思路同构。agent 系统里维护共享配置或规则表时，也应优先整体替换而非原地改字段。

**其二，把并发控制压缩成一个可验证的整数。** `schemaZkVersion` 就是"谁说了算"的判据，比分布式锁更容易推理。agent 多实例写同一份状态时应优先版本号 CAS，而非互抢锁。

**其三，操作必须幂等才能安全重试。** `addFields` 对同名字段抛 `FieldExistsException`，让 CAS 重放时能明确判定"已存在"与"新加"；agent 的工具调用重试同样需要幂等键。

**其四，可见性与生效时点要分开讲。** `setLatestSchema` 与 `openSearcherWithLatestSchema` 是两步；把"配置已改"和"查询已看见"混为一谈是线上排障的常见坑。agent 更新提示词或规则后，也要明确"何时对新会话生效"。
