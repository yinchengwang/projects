---
project: milvus
feature: schema-evolution
title: Schema 变更：加字段、改属性与删字段的兼容
page_type: feature
schema_version: 2
refs:
  - path: internal/proxy/ddl/task.go
    symbols: [AlterCollectionSchemaTask, validateAddFieldRequest, validateDropField, preExecuteAdd, preExecuteDrop]
  - path: internal/util/schemautil/schema_evolution.go
    symbols: [ValidateSchemaEvolution, buildEvolutionFieldMaps, validateKeptEvolutionField, validateAddedEvolutionFields, validateDroppedEvolutionFields]
  - path: internal/rootcoord/ddl_callbacks_alter_collection_schema.go
    symbols: [broadcastAlterCollectionSchema, broadcastAlterCollectionSchemaAdd, buildAlterSchemaAddSchema, validateSchemaEvolution]
  - path: internal/rootcoord/ddl_callbacks.go
    symbols: [startBroadcastWithCollectionLock, waitUntilSchemaDropReady]
  - path: internal/core/src/segcore/segment_c.cpp
    symbols: [ParseReopenSchema]
  - path: internal/core/src/segcore/SegmentGrowingImpl.cpp
    symbols: [fill_empty_field]
---

# Schema 变更：加字段、改属性与删字段的兼容

## 先讲个场景

你有一张已经跑了两周的向量集合：一个向量列、一个标题列、一个主键列，几百万行数据分散在多个段里。产品突然要求给每行加一个"标签"字段，按时间倒序展示时顺便过滤。你不能删表重建——那意味着重新导入几百万行、重建索引、停服窗口。你希望通过一次 DDL 把新字段加进去，让旧段"看起来也有这一列"，同时不碰那些已经落盘的 binlog。

这正是 Schema 演进（schema evolution）要解决的问题。加一列看似简单，但在一个写入、压缩、加载、检索各自独立的分布式系统里，它会牵出一串问题：谁决定新 schema 合法？旧段没有这一列的数据时读出来是什么？新写入按哪份 schema 编码？变更广播出去之后，某个节点还没收到消息时能继续读写吗？删字段又为什么比加字段危险得多？

这一页沿"Proxy 校验 → RootCoord 落元数据并广播 → 节点按版本选布局 → 旧段用默认值补齐"这条链走完，把加字段、改属性、删字段三条路径的差异讲清楚。

## 一句话职责

Schema 变更由 Proxy 的 `AlterCollectionSchemaTask` 做入口校验（加字段要求可空、删字段要过引用检查），RootCoord 的 `broadcastAlterCollectionSchema` 用集合锁串行化变更、把新 schema 的 `Version` 加一后广播到所有虚拟通道，各节点重开段时通过 `ParseReopenSchema` 把版本号写进 C++ schema，读路径对旧段缺失的列调用 `fill_empty_field` 填默认值。整个机制的核心是"保留字段不可原地改语义、新增字段可空、删除字段先断引用"，靠版本号让新旧布局共存而不是重写旧数据。

把这四步展开看：入口层负责把用户的请求拆成"加、删、改属性"三类动作，加字段必须声明可空，因为旧段无法为一个从未写过的列提供非空值；删字段则要先确认没有函数、TTL 属性、主键或聚类键在引用它，否则新 schema 会留下指向空处的依赖。准入层在 RootCoord，它按集合加锁，让同一集合上的多次 DDL 串行，避免两个变更基于同一个旧版本算出相同的新版本号；构建出的新 schema 带完整的字段清单、属性与版本号，随广播消息发给所有虚拟通道，节点消费后更新本地元数据并让相关缓存过期。执行层是各个段：加载时用 `ParseReopenSchema` 把版本号固化进 C++ schema 对象，于是同一份段数据可以按不同版本的解释规则被读取；遇到新 schema 里有、段文件里没有的列，`fill_empty_field` 按当前行数把它填成空值。这样 DDL 本身只是元数据事件，旧段无需重写；真正让物理布局追上新 schema 的是后台的 bump-schema-version 压缩。版本号贯穿准入、广播、加载、回填四个环节，是跨节点最终一致得以成立的锚点。

需要强调，这一页讲的是"字段集合的结构变更"，不是改集合属性，也不是改单个字段的某个数值参数；后两者分别走 `AlterCollection` 与 `AlterCollectionFieldTask`，是另外两条 DDL 路径。把三类变更分开，是因为结构变更会改变一行数据的解释方式，影响面远大于改一个 TTL 或长度上限，所以它有一套独立的校验、广播与版本机制。

## 机制是什么

### 它解决什么

**第一，让"加列"成为元数据事件而不是数据重写事件。** RootCoord 在 `buildAlterSchemaAddSchema` 里克隆旧 schema，把新字段追加进 `Fields`，把 `Version` 设为 `coll.SchemaVersion + 1`，然后构造带 `AlterCollectionMessageHeader` 的广播消息发到集合的所有虚拟通道。旧段文件一个字节都不用改；它们仍按自己写入时的 schema 布局存在，读取时由加载层按新 schema 解释。

**第二，把"保留字段不可变"变成一条集中校验。** `ValidateSchemaEvolution` 把新旧 schema 都拆成按 field id 索引的映射，然后分三类检查：保留字段 `validateKeptEvolutionField`、新增字段 `validateAddedEvolutionFields`、删除字段 `validateDroppedEvolutionFields`。保留字段的名字、数据类型、元素类型、可空性、主键/分区键/聚类键/自增/动态这些结构角色，以及类型参数里的数值边界，全都不许原地改变。换句话说，你要"改一个字段的属性"，绝大多数情况等于"拒绝"，而不是"应用"。

**第三，让删字段先过引用检查。** `validateDropField` 在 Proxy 侧挡掉一串不能删的情况：系统字段、主键、分区键、聚类键、动态字段、TTL 属性引用的字段、最后一个向量列、被任何函数的输入或输出引用的字段。函数引用那条尤其关键——删掉一个仍被 BM25 或文本 embedding 函数引用的列，会让新 schema 里的函数图指向空字段。

### 它不解决什么

- **不支持原地改类型。** `validateKeptEvolutionField` 明确拒绝 `DataType`、`ElementType`、`Nullable`、结构角色的变更；想"改类型"只能删列再加列，且有引用限制。
- **不支持字段改名。** 同一个 field id 在新旧 schema 里名字不同就直接拒绝，字段身份以 id 为准。
- **不支持放宽/收紧可空性。** 旧字段的 `Nullable` 必须原样保留，新增字段则强制可空。
- **删外部集合字段不支持。** `broadcastAlterCollectionSchemaDrop` 开头就拒绝外部集合的删字段/删函数请求。
- **删除仍需等水位。** 删请求要先过 `waitUntilSchemaDropReady`，避免与仍在途的写入或加载交叉。
- **不是所有"属性修改"都走这一页。** 改集合属性（如 TTL、副本数）走 `AlterCollection`；改字段上的单个属性（如 max_length）走 `AlterCollectionFieldTask`，与加删字段是两条 DDL。

### 上下游是谁

- **上游**：客户端的 `AlterCollectionSchemaRequest`（`AddRequest` 或 `DropRequest`），经 Proxy 的 `AlterCollectionSchemaTask` 解析成 schemautil 的变更计划。
- **下游**：RootCoord 的广播消息经消息流到 DataCoord / QueryCoord / StreamingNode，各节点消费后更新本地元数据；段加载时用 `ParseReopenSchema` 把版本号交给 C++ schema。
- **邻居**：压缩路径的 bump-schema-version 任务会用旧 schema 重写段，让段真正获得新列布局；这是一条独立后台路径，不在 DDL 的同步链路里。

<figure class="wiki-viz" data-viz="milvus-evo-sequence" data-kind="sequence-diagram" data-title="AddField 从 Proxy 校验到 RootCoord 广播的节点往返时序"></figure>

## 数据结构长什么样

### 变更计划与版本号

`AlterCollectionSchemaTask` 根据请求的 action 分派：加请求走 `preExecuteAdd`，删请求走 `preExecuteDrop`。加请求先由 `ParseAlterSchemaAddRequest` 解析成 `AlterSchemaAddPlan`，计划里带 `Kind`（`AlterSchemaAddField`、`AlterSchemaAddStructSubField`、`AlterSchemaAddFunction`、`AlterSchemaAddFunctionField` 等）。普通加字段要求 `plan.Field.GetNullable()` 为真，否则直接报"added field must be nullable"。

RootCoord 侧 `buildAlterSchemaAddSchema` 把新字段挂进克隆的 schema 后写 `schema.Version = coll.SchemaVersion + 1`。这个版本号随 schema 一起进广播消息的 body，也随段一起被 `ParseReopenSchema` 固化进 C++ schema：

```cpp
milvus::SchemaPtr ParseReopenSchema(const void* schema_blob,
                                    const int64_t schema_length,
                                    const uint64_t schema_version) {
    milvus::proto::schema::CollectionSchema collection_schema;
    collection_schema.ParseFromArray(schema_blob, schema_length);
    auto schema = milvus::Schema::ParseFrom(collection_schema);
    schema->set_schema_version(schema_version);
    return schema;
}
```

### 演进校验的三张表

`ValidateSchemaEvolution` 先把新旧 schema 转成 `evolutionFieldMaps`：按 field id 索引的 `fields`、结构体数组字段 `structFields`、子字段集合 `structSubFields`，以及一个 `allIDs` 用来捕获"同一个 id 被两种东西占用"的冲突。然后分三类判定：

| 类别 | 函数 | 核心规则 |
|---|---|---|
| 保留字段 | `validateKeptEvolutionField` | 名字、类型、元素类型、可空性、结构角色、数值边界全不可变 |
| 新增字段 | `validateAddedEvolutionFields` | 不允许带主键/自增/分区键/聚类键/函数输出/动态等受保护角色，新增顶层字段必须可空 |
| 删除字段 | `validateDroppedEvolutionFields` | 不允许删主键/分区键/聚类键/最后一个向量列/仍被函数引用的字段 |

这张表解释了"改属性"为什么经常失败：属性不在允许的变更维度里。你可以加一个可空字段，也可以删一个没有引用的普通字段，但"把这个字段从 Int64 改成 VarChar"或"从可空改成非空"都不在允许集合里。

### 加字段与删字段的不对称

| 维度 | 加字段 | 删字段 |
|---|---|---|
| 前置等待 | 无特殊等待 | `waitUntilSchemaDropReady` 先等水位 |
| 可空性 | 新字段必须可空 | 不适用 |
| 结构角色 | 禁止主键/自增/分区键等 | 禁止删主键/分区键/聚类键/动态 |
| 向量列 | 可以新增 | 最后一个向量列不能删 |
| 函数图 | 新增函数另做校验 | 被函数引用时先删函数 |
| 外部集合 | 部分加字段可行 | 全部拒绝 |

### 默认值与空列补齐

新字段对旧段不可见，读路径靠"填默认值"而不是"重写旧段"。C++ 侧的 `SegmentGrowingImpl` 在加载完数据后遍历 schema 里的每个用户字段：若某列的 `insert_record_` 为空且 `HasFieldData` 为假，就调 `fill_empty_field` 把这一列按当前行数填成空。注释写得很明确：新增的可空向量列在 binlog 写入之后才出现，查询应当看到空行而不是未初始化的列。

`GrowingOffsetMapping` 里还有一条与演进直接相关的注释：schema 演进回填把新增可空向量列的全部旧行当成一批追加，一千万行时若按全有效预留会白占约 64 MiB 的块，于是实现改成只按本批有效行数预留。

<figure class="wiki-viz" data-viz="milvus-evo-field-diff" data-kind="state-diff" data-title="同一段在加字段前后对外可见的字段布局差异"></figure>

## 怎么实现的

### 第一步：Proxy 解析动作并做入口校验

`AlterCollectionSchemaTask.PreExecute` 先看 `oldSchema` 与 `action` 是否为空，再按 action 的 op 类型分派。加字段路径调 `ParseAlterSchemaAddRequest` 得到计划，依次做 `validateAddFieldRequest`、`ValidateField`，并对普通加字段强制 `Nullable` 为真。删字段路径支持三种定位方式：函数名、字段 id、字段名；按 id 时会在普通字段和结构体数组字段（含子字段）里查找，找到后转成名字再走 `validateDropField`。

### 第二步：删字段的引用检查逐条过

`validateDropField` 的判定顺序值得记住：先查空名与字段是否存在，再查 TTL 属性是否引用它，然后是系统字段、主键、分区键、聚类键、动态字段、最后一个向量列，最后遍历 `schema.Functions` 的输入与输出名。任何一条命中就返回具体错误，比如"字段被函数 xxx 引用，先删函数"。结构体数组子字段有单独的 `validateDropStructSubField`，还会检查"不能删最后一个子字段"和"保留原始子字段"。

### 第三步：RootCoord 用集合锁串行化

`broadcastAlterCollectionSchema` 先取集合，删请求还要过 `waitUntilSchemaDropReady`。接着 `startBroadcastWithCollectionLock` 以集合为粒度加锁，锁内重新取一次集合（防并发变更），再按加/删分派。锁的作用是让同一集合上的 DDL 串行，避免两个并发变更各自基于旧版本算出同一个新版本号。

### 第四步：加字段先构建新 schema 再广播

`broadcastAlterCollectionSchemaAdd` 走 `ParseAlterSchemaAddRequest` → `prepareAlterSchemaAddField`（或结构体子字段路径）→ 查重 → `buildAlterSchemaAddSchema`。构建阶段写 `schema.Version = coll.SchemaVersion + 1`，追加字段，更新 `max_field_id` 属性，然后 `validateSchemaEvolution` 做最终的结构校验。函数相关变更还会在此校验函数图、准备绑定索引元数据。这一步是"Coordinator 作为权威准入边界"——即便调用方绕过 Proxy 直接打 RootCoord，不可能的 schema 也提交不进去。

### 第五步：广播消息携带完整新 schema

广播消息用 `AlterCollectionMessageBuilderV2` 构造，header 里带 `DbId`、`CollectionId`、`UpdateMask`（`CollectionSchema` 与 `CollectionProperties`）、`CacheExpirations`，body 里带完整的 `Schema`、`Properties` 与绑定索引元数据，并挂 `OptBuildBroadcastAckSyncUp` 保证 ack 前同步。收到消息的节点按 `UpdateMask` 更新本地元数据，并让缓存过期。

### 第六步：节点按版本重开段

段加载路径把 schema blob 与版本号交给 `ParseReopenSchema`，C++ schema 对象因此知道自己属于哪个版本。加载数据时，新 schema 里存在但 binlog 里没有的列不会被当作错误——`SegmentGrowingImpl` 遍历字段、发现空列就 `fill_empty_field`。这样旧段按新 schema 被读取时，新增的可空列对外表现为默认值，而不是缺列崩溃。

### 第七步：删字段广播同样走版本加一

`broadcastAlterCollectionSchemaDrop` 先拒绝外部集合的删除，再按 drop 请求构建新 schema：删除目标字段或函数，把版本加一，更新属性，最后同样广播。删字段之所以比加字段危险，在于它改变了解释规则——旧段里那列的数据还在文件里，但新 schema 已经不认识它，所以必须先确保没有函数、TTL、主键等引用它。

### 第八步：后台压缩让段真正换布局

新增字段后，旧段在读取时靠默认值补齐；若希望段文件真正包含新列，需要后台的 bump-schema-version 压缩用新 schema 重写段。这是一条独立于 DDL 的后台路径，由 DataCoord 调度，因此 DDL 本身的同步链路可以很快返回——加列不是"重写全部数据"，而是"先改解释规则，再按需重写"。

<figure class="wiki-viz" data-viz="milvus-evo-gate" data-kind="flow-chart" data-title="加字段与删字段的安全检查分叉：引用检查如何先挡住危险变更"></figure>

## 一次操作里数据怎么变

一张集合有三个用户字段：`id`（Int64 主键）、`title`（VarChar）、`vec`（FloatVector 128 维），另有系统列 `RowID` 与 `Timestamp`，集合版本是 3。现在要加一个可空字段 `tag`（VarChar）。

1. **入口**：`AlterCollectionSchemaTask.PreExecute` 解析出 `AlterSchemaAddField` 计划，`validateAddFieldRequest` 查字段定义合法，`ValidateField` 查名字与类型，最后确认 `tag.Nullable = true`。
2. **RootCoord 准入**：`broadcastAlterCollectionSchema` 加集合锁，重新取集合；`buildAlterSchemaAddSchema` 克隆 schema、追加 `tag`、写 `Version = 4`，`validateSchemaEvolution` 检查保留字段没被改动、新增字段没带受保护角色。
3. **广播**：消息带完整的新 schema 与 `UpdateMask` 发到所有虚拟通道，各节点消费后把本地 schema 更新到版本 4，缓存过期。
4. **新写入**：按版本 4 编码，`tag` 列出现在 `InsertMsg.FieldsData` 里，没填的行存空值。
5. **旧段读取**：一个版本 3 写入的段被加载，`ParseReopenSchema` 把 4 传进 C++ schema；加载器发现 `tag` 在 binlog 里没有对应列，`SegmentGrowingImpl` 遍历到它时调 `fill_empty_field`，按行数补成空。查询 `tag = 'x'` 时这些行自然不匹配。
6. **后台压缩**：bump-schema-version 任务用版本 4 的 schema 重写这个段，`tag` 列真正写进新的 binlog；之后它就是一个物理上也有该列的段了。

反过来，若试图删 `vec`，`validateDropField` 会发现它是最后一个向量列（且可能被函数引用），直接拒绝——版本不变、广播不发生、所有节点仍按版本 4 工作。这次失败是一次纯校验失败，没有任何副作用。

这条演进链里还藏着两个容易忽略的细节。其一，加进来的 `tag` 列在旧段里并不是"立刻有值"：DDL 返回时它只在逻辑上存在，物理上仍由 `fill_empty_field` 每次读取时补空；只有后台压缩真正重写了段文件，`tag` 才会成为列式文件里的一个真实列。因此"加列成功"与"旧段物理换布局"是两件时间上错开的事，排障时要分清查询看到的是哪一段、它有没有被压缩过。其二，版本号不是给客户端看的业务字段，而是协调者、DataCoord、QueryCoord 与 C++ 段之间的一份内部契约：`ParseReopenSchema` 把它固化进 schema 对象后，段的加载、批量读取、过滤表达式都会按这个版本解释列的偏移和类型。若某个节点拿到的是过期的版本，它会按旧的列清单去找数据——多出来的新列对它不可见，但也不至于把旧列读错，这正是"新旧布局能共存"的底层保证。

把这次变更与下一次变更连起来看，还能解释为什么集合锁必不可少。假如在版本 4 广播还没 ack 完时又来一个加字段请求，第二次变更若基于旧的版本 3 计算，就会算出同样等于 4 的新版本；`startBroadcastWithCollectionLock` 让第二个请求在锁外等待，等它拿到锁时重新取集合已经读到版本 4，于是算出版本 5。锁内重新取集合这一步与锁本身同样重要——少了它，锁只串行了广播、却仍可能用过期的版本号构建新 schema。

## 关键取舍

**先改解释规则 vs 先重写数据。** DDL 只改元数据并广播，旧段靠 `fill_empty_field` 补齐，代价是"新列在旧段里只是逻辑存在"，好处是加列不需要停服重写几百万行。物理布局的追赶交给后台压缩，同步与后台解耦。

**新增可空 vs 允许非空。** 强制新字段可空，让"旧段没有这列"有明确语义（空值）；若允许非空，就必须为每一行旧数据定义一个非默认值，等于隐式重写。这是用"返回空"换"零重写"。

**保留字段严格不可变 vs 允许宽放。** 名字、类型、可空性、结构角色全锁死，代价是很多看起来合理的"属性微调"被拒，好处是任何组件读到同一个 field id 都能假定它的语义从建集那刻起没变过，跨版本兼容才有可靠基础。

**删字段先断引用 vs 先删后清。** 引用检查放在最前面，代价是用户要先删函数/TTL 属性才能删字段，多步操作；好处是任何时刻 schema 里的函数图都是自洽的，不会出现指向不存在字段的函数。

## 边界与常见误解

**误解一：以为 Schema 变更会重写所有旧段。** DDL 只改元数据并广播；旧段靠默认值补齐，物理重写是后台 bump-schema-version 压缩的事。DDL 返回时旧段文件没变。

**误解二：以为可以原地改字段类型或可空性。** `validateKeptEvolutionField` 逐项拒绝 `DataType`、`ElementType`、`Nullable` 和结构角色的变化；字段身份以 id 为准，同一个 id 改名也算变更被拒。

**误解三：以为新增字段可以非空。** 普通加字段强制 `Nullable = true`，否则 `preExecuteAdd` 直接报错。非空新字段无语义，因为旧段没法提供值。

**误解四：以为删字段只删 schema 里一行。** 它要先过 TTL 属性、系统字段、主键/分区键/聚类键、动态字段、最后一个向量列、函数输入/输出引用这一串检查；外部集合的删除请求一律拒绝。

**误解五：以为变更广播后所有节点立即看到新 schema。** 广播走集合锁与 ack 同步，但各节点消费消息、更新本地元数据与缓存过期各有先后；版本号正是为了让不同步窗口里的新旧布局都能被正确解释。

**误解六：以为 `AlterCollectionFieldTask` 与 `AlterCollectionSchemaTask` 是同一条路径。** 前者改单个字段的属性（如长度上限），后者加/删字段与函数；两者在 Proxy 是两个独立的 DDL task。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/proxy/ddl/task.go` | `AlterCollectionSchemaTask` | 加删字段的入口校验与分派 |
| `internal/proxy/ddl/task.go` | `validateDropField` | 删字段的引用与保护角色检查 |
| `internal/util/schemautil/schema_evolution.go` | `ValidateSchemaEvolution` | 保留/新增/删除三类的结构校验 |
| `internal/util/schemautil/schema_evolution.go` | `validateKeptEvolutionField` | 保留字段不可原地改语义 |
| `internal/rootcoord/ddl_callbacks_alter_collection_schema.go` | `broadcastAlterCollectionSchema` | 集合锁串行化与加删分派 |
| `internal/rootcoord/ddl_callbacks_alter_collection_schema.go` | `buildAlterSchemaAddSchema` | 追加字段并把版本加一 |
| `internal/rootcoord/ddl_callbacks.go` | `startBroadcastWithCollectionLock` | 按集合粒度加锁广播 |
| `internal/rootcoord/ddl_callbacks.go` | `waitUntilSchemaDropReady` | 删字段前的水位等待 |
| `internal/core/src/segcore/segment_c.cpp` | `ParseReopenSchema` | 把版本号写进 C++ schema |
| `internal/core/src/segcore/SegmentGrowingImpl.cpp` | `fill_empty_field` | 旧段缺失列的空值补齐 |

## 参考

- [Milvus 源码仓库](https://github.com/milvus-io/milvus)：Schema 演进、DDL 广播与段加载的全部符号出处。
- [Milvus Schema 文档](https://milvus.io/docs/schema.md)：字段定义与 Schema 约束的官方说明。
- [Milvus 动态字段与 Schema 演进](https://milvus.io/docs/dynamic_schema.md)：新字段可空与默认值填充的使用场景。

## 与主核 / AI 的关系

主核的 catalog 变更通常靠事务与锁原地改元数据，AI 应用侧也常把"加列"当成一次简单的 DDL。对照这一页，五条工程启示：其一，**字段身份用不可变 id 而非名字**，改名的代价应明确拒绝而不是静默跟随；其二，**结构角色一旦声明就锁死**，主键、分区键、可空性这类语义不应在版本演进里漂移；其三，**加列先改解释规则、物理重写交给后台**，让同步 DDL 与重数据任务解耦；其四，**删引用前先断依赖**，函数图与字段图要始终自洽；其五，**版本号是跨节点最终一致的锚**，只要每个组件都能按版本解释布局，短暂的不同步窗口就不会破坏正确性。
