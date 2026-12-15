---
project: milvus
feature: schema-bump-compaction
title: 压缩中的 Schema 升级兼容：按目标 Schema 投影旧段的三种路径
page_type: feature
schema_version: 2
refs:
  - path: internal/datanode/compactor/bump_schema_version_compactor.go
    symbols: [bumpSchemaVersionCompactionTask, schemaBumpPhysicalDiff, Compact, schemaBumpDecision, runSchemaVersionBumpOnly, runFullSchemaRewrite, runAdditivePhysicalReconciliation, absentOrdinarySchemaFields, missingFunctionMaterializations, additiveReadSchema, appendedFields]
  - path: internal/datanode/compactor/compactor_common.go
    symbols: [droppedSchemaFieldIDs, compactionSegmentStorageFields, collectionSchemaFields, validateSchemaBumpIntegrity]
  - path: internal/datanode/compactor/record_materializer.go
    symbols: [RecordMaterializer, WrapWithSelection, cleanupMaterializedRecord, pendingOutputs]
  - path: internal/storage/rw.go
    symbols: [WithTextRefsAsBinary]
  - path: pkg/util/typeutil/schema.go
    symbols: [GetField, GetAllFieldSchemas, GetPrimaryFieldSchema]
---

# 压缩中的 Schema 升级兼容：按目标 Schema 投影旧段的三种路径

## 先讲个场景

你给一个已经存了几百万行的集合加了一个新字段。DDL 返回成功，老的段还在对象存储里安安静静躺着——它们的物理文件是按旧版 Schema 写的，里面根本没有这个新列。现在你发起一次查询，要求返回新字段，查询节点不会去改老段，它靠的是"读时补默认值"：读出旧列，新列按 nullable 填 null。这条路径能工作，但新字段永远以 null 的面貌出现在旧数据上，而且如果新增的是一个函数输出字段（例如全文检索的 BM25 词频），光填 null 是错的——那列必须真的被算出来。

于是系统需要一个把旧段"追平"到当前 Schema 的机制，它挂在压缩任务上，叫 `BumpSchemaVersionCompaction`。它的入口只接一个段，而且必须是 StorageV3 且带 manifest。任务进来后第一件事不是读数据，而是把目标 Schema 和 manifest 里**物理存在的列**做一次差：`schemaBumpDecision` 算出四类缺口——被删掉的字段、物理缺失的普通字段、缺失的函数输出字段、以及需要补算的函数。然后按缺口的类型分三条路走：只有版本变化就改个版本号；缺列就增量补列；有列被删就必须整段重写。

这一页讲的正是这三条路径的判定条件、每一步的数据形态，以及为什么"同名保留、改名映射"这种直觉在真实实现里并不成立——Milvus 的字段身份是 FieldID，不是字段名。

## 一句话职责

`bumpSchemaVersionCompactionTask` 用 manifest 中提取的物理字段集合与目标 Schema 做差，按 `droppedSchemaFieldIDs`、`absentOrdinarySchemaFields`、缺失函数输出三类缺口选择 `runSchemaVersionBumpOnly`（只改版本）、`runAdditivePhysicalReconciliation`（追加新列并用 `RecordMaterializer` 物化函数输出）或 `runFullSchemaRewrite`（删除列时整段重写），使输出段的物理形态与当前 Schema 对齐。

## 机制是什么

### 字段身份是 FieldID，改名不是映射

`droppedSchemaFieldIDs` 的逻辑非常干脆：把目标 Schema 里所有字段的 FieldID 收进 `targetFields`，再遍历 manifest 里的物理字段集合，凡是 FieldID 不在目标集合里的（且不小于 `common.StartOfUserFieldID`，系统字段跳过）就记进 dropped 列表，最后按 FieldID 排序。这里没有任何"按字段名匹配再映射"的步骤。一个字段改了名字但 ID 不变，仍然被认作同一个字段；一个字段名字没变但 ID 换了，会被判成"旧列被删、新列缺失"，走整段重写。

所以"源字段到目标字段的映射矩阵"在真实实现里是一个以 FieldID 为键的存在性表：同名保留、改名保留、ID 变了就丢弃加新增。理解这一点，才能解释为什么 DDL 的加字段/删字段要带 FieldID 语义传播到段层，也才能解释为什么 `validateSchemaBumpIntegrity` 会在差之前先校验持久化 Schema 的完整性。

### 差分的四元组：schemaBumpPhysicalDiff

`schemaBumpDecision` 返回的结构有五个成员：`existingFields`（来自 manifest 的物理字段集合）、`droppedFieldIDs`、`absentOrdinaryFields`、`missingOutputFields`、`missingFunctions`。`appendedFields()` 把后两类里的字段拼成"要补的列"清单。这个结构是整个分发的依据，注释特别强调 `existingFields` 必须来自 manifest，**绝不能用目标 Schema 的成员关系代替**——因为一个字段在 Schema 里声明了，不等于它在段文件里物理存在。这个区分是整页机制的地基。

### 三条路径的判定优先级

`Compact` 里的分叉是一个有序判断：`droppedFieldIDs > 0` 优先，走 `runFullSchemaRewrite`；否则若 `absentOrdinaryFields` 与 `missingOutputFields` 都为空，走 `runSchemaVersionBumpOnly`；否则走 `runAdditivePhysicalReconciliation`。顺序很关键——删除列必须整段重写，因为补列路径只能追加不能移除；零行段即使没有缺口也被路由到补列路径，然后在那里以数据完整性错误被拒绝，而不是写出一条空记录。

### 增量补列为什么能走"快路径"

`runAdditivePhysicalReconciliation` 的注释解释了一个容易忽略的正确性前提：它上报的是 Statistics **增量**，之所以成立，是因为这条路径只追加列、从不删除列。`RecordMaterializer` 的注释进一步说明：缺席的普通字段由 reader 按契约填好默认值/null，物化器只负责函数输出。这两条合起来意味着补列路径不需要重写已有列的字节——它只读原有列、算出新列、把新列写成额外的 binlog，原有 insert log 原样保留。

### 上下游是谁

- **上游**：datacoord 生成 `CompactionPlan`，`preCompact` 校验必须有且仅有一个段且 `StorageVersion >= StorageV3` 且 manifest 非空。
- **本层**：`schemaBumpDecision` 做差；`compactionSegmentStorageFields` 从 manifest 提取物理字段；`RecordMaterializer` 补算函数输出；`setupWriter` / `newV3WriterResult` 准备写入器。
- **下游**：`CompactionPlanResult` 交给接收方，接收方按路径更新 `SchemaVersion` / binlog / manifest，或替换整段。

<figure class="wiki-viz" data-viz="milvus-schemabump-field-matrix" data-kind="matrix-grid" data-title="源字段到目标字段的映射矩阵：以 FieldID 为键的存在性判定"></figure>

## 数据结构长什么样

### schemaBumpPhysicalDiff 的五个成员

前一段已经列出五个成员的作用，这里补它们之间的关系。`existingFields` 是所有判定的基准：`droppedFieldIDs` 是"在 existing 不在目标"，`absentOrdinaryFields` 与 `missingOutputFields` 是"在目标不在 existing"。四类缺口两两不重叠——一个 FieldID 要么物理存在要么不存在，要么属于函数输出要么属于普通字段。`missingFunctions` 与 `missingOutputFields` 成对出现：`missingFunctionMaterializations` 保证两者同时非空或同时为空，避免了"函数存在但输出没算"的中间态进入分派。

### 物理字段集合从哪里来

`compactionSegmentStorageFields` 是提取物理字段的入口。对带 manifest 的 StorageV3 段，它调 manifest 解析拿到物理列 ID 集合；`newCompactionSegmentRecordReaderWithFields` 把这个集合通过 `storage.WithPresentFields(existingFields)` 交给 reader，读者据此知道哪些列要填默认值。V2 的老路径则靠 binlog 元数据。这个设计把"Schema 说有什么"和"文件里真有什么"彻底分开，是跨版本段能安全合并的前提。

### RecordMaterializer：只补函数输出

`RecordMaterializer` 持有 `materializers`（每个待物化函数一个 runner）与 `pendingOutputs`（需要计算的 FieldID 集合）。它不补普通字段——注释明确写"缺席的普通字段已经由 reader 按契约填成 default/null"。`WrapWithSelection` 对输入 record 做可选的行筛选，然后逐个函数 runner 算出输出数组，用 `materializedRecord` 把"借来的基记录 + 自己算出的列"包成一条逻辑记录。所有权边界很严：输入 record 归 reader 所有，调用方只清理派生数组（`cleanupMaterializedRecord`），而且返回的 record 只在 reader 下次 `Next()` 或 `Close()` 前有效。

### 函数物化的完整性校验

`missingFunctionMaterializations` 对每个持久化函数数它的输出字段物理出现了几个：`presentCount == len(outputs)` 就跳过；`presentCount == 0` 且函数类型受支持、输出类型合法、输入字段齐全，才把函数与输出列加进待补清单；**中间态 `0 < presentCount < len(outputs)` 直接报数据完整性错误**——一个函数的输出列只算了一半，说明持久化数据已损坏。空输出列表同样报错，避免被"零个缺失"的早退分支悄悄吞掉。这套校验在每条路径之前执行，不只是补列路径。

### 增量补列与整段重写 writer 的差异

补列路径的 `setupWriter` 只接收 `appendedFields`，用 `outputSchema := &schemapb.CollectionSchema{Fields: outputFields}` 构造写入 schema，逐批读原段、物化新列、写新列 binlog。整段重写路径则用 `compactionReadSchema(schema, existingFields)` 读已存在的列（必要时通过 `NewTextDecodedManifestRecordReader` 先按源 base 解出 TEXT），再用完整 Schema 写出一个新段；对复用 LOB 的字段追加 `WithTextRefsAsBinary`，对需要重写的 TEXT 字段追加 `WithTextColumnConfigs`。两条路径的 writer 配置差异，正是"只追加"与"全量重写"的投影区别。

<figure class="wiki-viz" data-viz="milvus-schemabump-field-diff" data-kind="state-diff" data-title="升级前后新段字段数差异：新增列带默认值、废弃列被丢弃"></figure>

## 怎么实现的

### 第一步：preCompact 卡住三种非法计划

`preCompact` 先查 context，再要求 `len(plan.SegmentBinlogs()) == 1`——schema bump 是单段操作，多段计划是内部协议违规而不是用户输入。然后检查该段的 `StorageVersion < storage.StorageV3` 或 manifest 为空时直接报错。这条检查把老格式段挡在门外：物理字段集合的权威来源是 manifest，没有 manifest 就没法可靠差分。

### 第二步：schemaBumpDecision 做一次差

`schemaBumpDecision` 调 `compactionSegmentStorageFields` 拿到 `existingFields`，再调 `validateSchemaBumpIntegrity` 校验持久化 Schema 与物理字段的一致性并拿到 `functionOutputFields`。然后 `missingFunctionMaterializations` 找缺失的函数与输出列，`droppedSchemaFieldIDs` 找要丢弃的列，`absentOrdinarySchemaFields` 找物理缺失的普通字段（跳过系统字段与函数输出字段）。四类结果装进 `schemaBumpPhysicalDiff` 返回。

### 第三步：按优先级分派三条路径

`Compact` 拿到 diff 后按上一节的顺序判断。分派前先打一条结构化日志，记录 `collectionSchemaVersion`、缺失函数数、缺失普通字段数、缺失输出字段数、被删 FieldID 列表。这条日志是排障入口：看到 `droppedFieldIDs` 非空就知道要整段重写，看到只有 `absentOrdinaryFieldCount` 就知道走增量补列。

### 第四步：只升版本路径不碰数据

`runSchemaVersionBumpOnly` 构造的 `CompactionSegment` 直接沿用原 `SegmentID`、原 `InsertLogs`、原 stats 路径、原 deltalog、原 manifest 与 `BaseManifest`。注释写明接收方只是 `Clones oldSegment` 然后更新 `SchemaVersion` / binlog / `StorageVersion` / manifest 路径，所以这里把 `Stats` 留空——文档化"接收方不读它"。整条路径零 I/O，是"多版本段合并时按目标 Schema 写出"中最轻的一种：物理上什么都没写，只改元数据版本。

### 第五步：增量补列路径逐批投影

`runAdditivePhysicalReconciliation` 先检查 `droppedFieldIDs` 为空（有删除列就不该走这里），再用 `additiveReadSchema(diff)` 拼出"只读已有列 + 函数输入列"的输入 schema，`outputFields := diff.appendedFields()` 是要写出的新列。reader 打开原段，`setupWriter` 准备只含新列的 writer，`NewRecordMaterializer` 用 `diff.missingFunctions` 准备函数物化。主循环一批批 `reader.Next()` → `materializer.Wrap(record)` → 逐输出列取 `wrapped.Column(fieldID)` → 写 binlog；对 BM25 函数输出还要 `appendBM25StatsFromArrowArray` 累积词频统计。循环结束上报的是统计增量而非绝对值。

### 第六步：整段重写路径处理删除列

`runFullSchemaRewrite` 在 `droppedFieldIDs` 非空时启动。它先申请新 `SegmentID`，用 `ComposeDeleteFromDeltalogs` 读删除主键、`NewEntityFilter` 建过滤器，再决定是否预物化过滤。reader 的选择分两路：若 `GetSourceTextColumnConfigs` 返回了源侧 TEXT 解码配置（源分区 base 与输出不同），用 `NewTextDecodedManifestRecordReader` 先按源 base 解出 TEXT 正文；否则用普通 manifest reader。`WithPresentFields(existingFields)` 保证 reader 只补默认值不读不存在的列。

### 第七步：物化器与 writer 的所有权配合

整段重写路径同样用 `NewRecordMaterializer`，但传的是完整 functions 列表。writer opts 分三种情况追加：需要重写 TEXT 时 `WithTextColumnConfigs`（按输出分区 base 生成 LOB 配置），有复用字段时 `WithTextRefsAsBinary`（把读到的二进制 LOB 引用原样写出，不解码），其余字段按完整 Schema 写。这一层把"按目标 Schema 投影"和"LOB 引用是否随行搬迁"合成在同一次写动作里。

### 第八步：写回与版本绑定

两条写路径结束时都构造带新 binlog 的 `CompactionSegment`，接收方按结果更新段的 `SchemaVersion`。增量路径只追加新列的 binlog 与统计；重写路径产出全新的 manifest 与段 ID。无论哪条，输出段的物理字段集合都与目标 Schema 对齐——这就是"多版本段合并成目标形态"的兑现方式：不是把所有源段摊平后逐字段挑，而是按 FieldID 的存在性差集决定保留、补算还是丢弃。

<figure class="wiki-viz" data-viz="milvus-schemabump-write-machine" data-kind="step-machine" data-title="逐批按目标 Schema 写出的推进：读一段、投影、写新列"></figure>

## 一次操作里数据怎么变

看一个最小实例：段 7 的物理字段是 `{1: 主键, 2: 向量, 3: 旧标签}`，目标 Schema 是 `{1: 主键, 2: 向量, 4: 新标量, 5: BM25 函数输出}`，函数为 `BM25(input=2, output=5)`，段有 1000 行。

| 步 | 动作 | 数据形态 | 说明 |
|---|---|---|---|
| 0 | `preCompact` | 单段、StorageV3、有 manifest | 通过 |
| 1 | `compactionSegmentStorageFields` | `existing={1,2,3}` | 物理集合来自 manifest |
| 2 | `droppedSchemaFieldIDs` | `{3}` | 旧标签被删 |
| 3 | `absentOrdinarySchemaFields` | `{4}` | 新标量缺失 |
| 4 | `missingFunctionMaterializations` | `{BM25}`, 输出 `{5}` | 输出全缺，可物化 |
| 5 | `Compact` 分派 | `dropped>0` | 走整段重写 |
| 6 | 读侧投影 | 读 1、2；3 不读 | `compactionReadSchema` 按 existing 过滤 |
| 7 | 物化 | 算出列 5 的 BM25 词频 | `RecordMaterializer` |
| 8 | 写侧投影 | 写 1、2、4、5 | 列 4 由 reader 填默认值 |
| 9 | 接收方更新 | 新段 ID、`SchemaVersion` 提升 | 列 3 不再存在 |

第 2、3 步的对比是整页的关键：列 3 与列 4 都是"目标 Schema 里没有对应物理列"，但处理方式完全相反——列 3 在物理里不在目标里，判为删除，必须整段重写才能从输出里消失；列 4 在目标里不在物理里，判为缺失，可以靠 reader 填默认值加增量列补上。一个字段的命运由它在两个集合里的归属决定，而不是由名字决定。

第 5 步说明优先级：即使有列 4、5 要补，只要有列 3 要删，就必须整段重写。原因很直接——增量路径的 writer 只接新列，没有任何"不写某列"的开关；想丢掉物理列只能重写整段。这也是为什么 `runAdditivePhysicalReconciliation` 开头再次断言 `droppedFieldIDs` 为空。

第 7、8 步揭示了"物化与升级在同一步完成"：reader 返回的 record 里，普通缺失列 4 已经按契约填了默认值，函数输出列 5 还没算；`materializer.Wrap` 补上列 5，writer 在同一次 `Next()` 循环里把两列一起写出去。没有单独的"先升级再补数据"阶段——投影和物化共用一次扫描。

若把例子改成"不删列 3，只加列 4"，第 5 步就走 `runAdditivePhysicalReconciliation`：读 1、2、3，列 4 由 reader 填默认值，只写列 4 的 binlog，上报统计增量。若目标 Schema 只提升 `Version` 而字段集合完全不变，则走 `runSchemaVersionBumpOnly`，连 binlog 都不重写——这是三种路径里最便宜的一种，也是"多版本段合并"最常见的实际情形。

整条链里最容易低估的是**读侧契约**的分量。增量路径能只写新列而不重写旧列，前提是 reader 保证把目标 Schema 里所有物理缺席的普通字段都填成默认值或 null；如果这个契约被破坏，materializer 拿到的 record 就缺列，后续 `wrapped.Column(fieldID)` 会返回 nil 并触发"ordinary output field not found in materialized record"错误。也就是说，Schema 升级兼容的正确性不是由压缩任务单独承担的，而是由"manifest 物理列集合 → reader 补齐 → materializer 算函数列 → writer 只写新增"这条责任链共同保证的，任何一环跳过都会让旧段与新 Schema 之间出现静默错位。

## 关键取舍

**以 FieldID 而不是字段名做身份。** 优点在于改名不触发数据搬迁，且 DDL 层可以用 ID 精确传播；代价是"看起来同名"的字段如果 ID 不同会被判成删加，必须整段重写。这一取舍把一致性放在便利之上——按名字猜映射会在复杂 DDL 历史下产生静默错误。

**增量补列上报统计增量，而非重算全段。** 这条路径只追加列，所以统计可以在旧段基础上累加，省掉一次全段扫描的代价；代价是路径必须严格禁止删列，`runAdditivePhysicalReconciliation` 开头那道断言就是这条约束的守卫。一旦有人绕过它，统计会被错误地当作增量上报。

**函数输出部分存在即报数据完整性错误。** 不尝试"补齐剩下那一半"，因为部分物化意味着持久化数据已经被破坏，补一半会掩盖问题。代价是旧版本若有 bug 写出过半物化的段，升级压缩会直接失败而不是自愈——设计上宁可暴露损坏也不假装修好。

**TEXT LOB 在 schema bump 中一律复用。** `initLOBCompactionContext` 把压缩类型设为 `BumpSchemaVersionCompaction`，`GetForcedStrategy` 强制 `LOBStrategyReuseAll`：1→1 的段只物化新列、不改 TEXT 正文。代价是跨分区时若输出 base 变了，compactor 必须显式覆盖成 `RewriteAll`——默认值的便利以一条额外纪律为代价。

## 边界与常见误解

- **误解："同名保留、改名映射、删除丢弃"按字段名做。** 实际按 FieldID 做存在性比较；改名（ID 不变）不算变化，ID 变了即使同名也是删加。
- **误解：目标 Schema 里声明的列就是段里物理存在的列。** `schemaBumpPhysicalDiff` 的注释明确说 `existingFields` 必须来自 manifest，不能用 Schema 成员关系代替。
- **误解：加字段一律重写整段。** 只有删字段才必须整段重写；纯加字段走增量补列，纯版本变化走 bump-only。
- **误解：普通缺失列由 `RecordMaterializer` 填默认值。** 不是。reader 按契约填 default/null，物化器只补函数输出；`pendingOutputs` 里只有函数输出字段。
- **误解：函数的部分输出缺失可以补齐。** `missingFunctionMaterializations` 对 `0 < presentCount < len(outputs)` 直接报数据完整性错误。
- **误解：零行段会写出一条空记录然后升版本。** 它被路由到增量补列路径，在那里以数据完整性错误被拒绝，避免写出空的物化记录。
- **误解：schema bump 会重写 TEXT LOB。** 默认强制 `LOBStrategyReuseAll`，只合并引用；跨分区时才由 compactor 覆盖为重写。
- **误解：bump-only 路径也需要重算统计。** 它不写数据，`Stats` 留空，接收方克隆旧段只更新版本与路径字段。
- **误解：增量补列路径上报绝对统计。** 只追加列，所以上报的是增量，前提是段里原有行不变——删列场景必须转整段重写。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/datanode/compactor/bump_schema_version_compactor.go` | `Compact` / `schemaBumpDecision` | 三类缺口差分与路径分派 |
| `internal/datanode/compactor/bump_schema_version_compactor.go` | `runSchemaVersionBumpOnly` | 只升版本，零数据 I/O |
| `internal/datanode/compactor/bump_schema_version_compactor.go` | `runAdditivePhysicalReconciliation` | 增量补列与逐批投影 |
| `internal/datanode/compactor/bump_schema_version_compactor.go` | `runFullSchemaRewrite` | 删列时整段重写与 TEXT 解码 |
| `internal/datanode/compactor/compactor_common.go` | `droppedSchemaFieldIDs` / `compactionSegmentStorageFields` | 物理字段集合与被删列判定 |
| `internal/datanode/compactor/record_materializer.go` | `RecordMaterializer` / `WrapWithSelection` | 函数输出物化与所有权边界 |
| `internal/storage/rw.go` | `WithTextRefsAsBinary` | 复用 LOB 引用按二进制写出 |

## 参考

- [Milvus 源码仓库：bump_schema_version_compactor.go](https://github.com/milvus-io/milvus/blob/master/internal/datanode/compactor/bump_schema_version_compactor.go)
- [Milvus 文档：Schema 与字段](https://milvus.io/docs/schema.md)
- [Apache Arrow：RecordBatch 与列式内存布局](https://arrow.apache.org/docs/python/generated/pyarrow.RecordBatch.html)

## 与主核 / AI 的关系

主核 `engine/db/` 的加列是目录层的元数据变更：tuple 里不存在的列由系统列默认值或 NULL 解释，不需要重写堆页。Milvus 因为段是不可变文件，旧段的物理列集合固定，必须靠压缩任务把段"追平"——这正是"不可变文件 + 版本化 Schema"带来的额外成本。

对 agent 工程有三条启示：其一，把"声明存在"与"物理存在"分开记账，跨版本兼容才有可靠的判定基准；其二，用不可变 ID 做字段身份，改名不触发数据搬迁，代价是 ID 变更必须走完整重写；其三，把"补默认值"和"补计算列"分给两个组件（reader 与 materializer），让增量路径只追加、不改旧字节——职责切分直接决定了哪条路径能省掉全段扫描。
