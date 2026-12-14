---
project: milvus
feature: upsert-partial-update
title: 部分更新 Upsert 与 PartialUpdate 路径
page_type: feature
schema_version: 2
refs:
  - path: internal/proxy/dml/task_upsert.go
    symbols: [UpsertTask, prepareUpsert, queryPreExecute, insertPreExecute, PreExecute, retrieveByPKs]
  - path: internal/proxy/dml/task_upsert_partial_op.go
    symbols: [fieldPartialUpdatePlan, resolveFieldPartialUpdateOps, isPathReplace]
  - path: internal/proxy/dml/task_upsert_condition.go
    symbols: [initPartialState, partialUpsertState]
  - path: internal/proxy/dml/util_dml.go
    symbols: [checkUpsertPrimaryFieldData, genFunctionFields]
  - path: pkg/util/typeutil/schema.go
    symbols: [PrepareResultFieldData, UpdateArrayFieldByColumnWithOp, AppendFieldDataByColumn]
  - path: internal/core/src/segcore/DeletedRecordTest.cpp
    symbols: [DeleteMVCC]
---

# 部分更新 Upsert 与 PartialUpdate 路径

## 先讲个场景

一个集合有五个字段：主键、标题、价格、标签数组、768 维向量。用户只想把主键 42 的价格从 9.9 改成 19.9，其它四个字段一个字都不动。在行式数据库里，这就是一条 UPDATE，引擎定位到那一行、改一个列、写回整个行页。Milvus 的列式存储里没有"整行"这个物理单位——五个字段分五份文件，改价格列只需要动那一份。但问题来了：查询语句要同时返回五个字段的最新值，引擎怎么知道价格列要去新文件取、其它四列还去旧文件取？

Upsert 给出的答案是"旧行标记 + 新值列"的组合：proxy 先按主键把旧行的全部字段查回来，把用户改的列替换进去，拼出一份"完整的新行"，然后给旧行写一条删除标记（时间戳为本次写入），把拼好的完整行作为一条插入写下去。查询时，删除标记让旧版本在本次写入时间之后不可见，新插入的完整行接替它——于是用户看到的是价格已改、其它字段原样的那一行。磁盘上，旧行和它引用的旧段字节仍在（删除是标记式的，见 f17），新行是一份独立写入；"部分更新省在窄写"指的是用户只上传了价格这一列，proxy 内部虽然拼了整行，但网络传输和客户端构造成本大幅降低。

这条链路横跨多个组件：proxy 的 `UpsertTask` 负责查旧行、分类存在与缺失、合并字段；`fieldPartialUpdatePlan` 描述每个字段怎么改（整列替换 REPLACE、数组追加 APPEND、按路径替换 PATH_REPLACE）；C++ 段用带时间戳的删除记录让旧版本按时序失效。这一页把它们串成一条可追踪的路径。

## 一句话职责

`UpsertTask.PreExecute` 把一次带主键的写入拆成三段：先 `retrieveByPKs` 按主键读回旧行的全部字段，再把用户提交的窄字段与旧字段按 `fieldPartialUpdatePlan` 合并成完整行（`PrepareResultFieldData`/`UpdateArrayFieldByColumnWithOp`），最后生成一条删除消息删旧行、一条插入消息写新行，两者共享同一个时间戳，让 segcore 按 MVCC 时序在查询时只露出新版本。全量 Upsert 跳过合并这一步，直接用请求里的完整字段；partial update 则必须读全字段再逐列合并。无论哪条路径，删除侧与插入侧都被打进同一个 `UpsertMsg`，沿普通 delete 与 insert 的消息流落盘，不需要为更新单独设计物理格式。

## 机制是什么

### Upsert 不是原地改，而是"删旧 + 插新"

Milvus 的段数据不可变（见 f13/f16/f17），没有原地修改的物理操作。Upsert 的表达方式因此是两条消息：`UpsertTask` 内部持有一个 `UpsertMsg`，里面同时 pack 了 `InsertMsg` 与 `DeleteMsg`。删除消息记录旧行的主键、时间戳为本次 `BeginTs`；插入消息记录合并后的完整行、时间戳同样为本次 `BeginTs`。两条消息走各自的写入路径落盘。查询时旧行被删除标记过滤（时间戳条件为"删除时间 < 查询时间"才不可见，同时间戳靠插入/删除顺序细节处理），新行在同一时间戳可见，于是版本平滑接替。

### 全量 Upsert 与 PartialUpdate 的区别

用户不带 `partial_update` 标志时，请求本身已是完整行，proxy 只需按主键查一下哪些主键已存在（给它们写删除标记），然后把用户给的完整字段原样写入——`queryPreExecute` 里 `!partialUpdate` 分支直接 `it.insertFieldData = it.upsertMsg.InsertMsg.GetFieldsData()`，不继承旧字段。带 `PartialUpdate` 时，用户只给主键 + 要改的少数列，proxy 必须查回旧行的全部列（`outputFields = []string{"*"}`），才能拼出完整行。这是两条路径最本质的差异：一个跳过合并，一个必须读全字段再合并。

### FieldOp 把部分更新从"整列替换"扩展到路径级

`resolveFieldPartialUpdateOps` 解析请求里的 `FieldOps`，为每个字段生成一个 `fieldPartialUpdatePlan`。`op` 有三种：`REPLACE`（整列/整字段替换，默认值）、`APPEND`（往数组字段尾部追加）、`REMOVE`（从数组移除元素）、`PATH_REPLACE`（按路径替换数组/JSON/结构字段里的一个元素）。非 REPLACE 的操作会把请求隐式提升成 `partial_update=true`（`nonReplaceSeen && !it.req.GetPartialUpdate()` 时自动置位），用户不必两个标志都设。`plan` 还记录 `arrayParent`/`structParent`/`jsonPath`/`index`，供合并阶段定位要改的具体位置。

### 读后写的时序：读时间戳被绑定到 CAS 组

部分更新要先读旧行再写新行，中间若有人并发写，就会覆盖掉别人的修改。`bindPartialUpdateReadTimestamps` 在 `retrieveByPKs` 返回后把每个 vchannel 的读取时间戳记进 `partialUpdateCASGroups`，`preparePartialUpdateCASGroups`/`buildPartialUpdateCASGroups` 在写入前校验读快照仍然有效。仓里还有 `WriteCondition`（GT/GTE 比较某个整型字段）与 `ConditionalWriteState`，让调用方声明"只有当前值满足某个条件才写"。这一层是并发写保护，与"怎么拼行"正交，但共用同一个 `partialState`。

### 缺失主键的处理

`queryPreExecute` 按主键查询结果把请求行分成"已存在"和"缺失"两组。已存在的行进 `deletePKs`（写删除标记）并参与字段合并；缺失的行若走 partial update，必须能拼出完整行——代码用 `LackOfFieldsDataBySchema(..., false, true)` 检查，缺字段就报"primary key %v does not exist in the query scope; cannot insert a new entity"。也就是说：部分更新只能更新已存在的行；撞上一个不存在的主键，除非用户给了完整字段，否则拒绝，不会凭空造一个只有部分列的残缺行。

### 合并发生在列上而非行上

`PrepareResultFieldData(existFieldData, upsertIDSize)` 先按旧行结果准备一组目标列容器，然后逐字段遍历 `existFieldData`：若用户提供了该字段（`upsertFieldMap[existField.FieldId]`），按 op 决定怎么合并；若没提供，用 `AppendFieldDataByColumn(dstField, existField, existIndices)` 把旧值原样追加进目标列。合并的单位始终是"某字段的若干行值"，通过 `existSrcIndices`（旧结果里的位置）与 `upsertRows`（请求里的位置）做下标映射。对 nullable 向量还有专门的紧凑布局处理：`IsCompactNullableVectorFieldData` 为真时 ValidData 记逻辑行、vector data 只存有效行，合并时只拷贝非 null 行的数据。

### 删除与插入共用一个时间戳保证版本连续

`insertPreExecute` 给每条插入行分配新的 RowID（内部 ID，与业务主键无关）和 `Timestamps[index] = it.BeginTs()`；`deletePreExecute` 给每条删除行 `Timestamps[index] = it.BeginTs()`，两者同值。segcore 的 `DeletedRecord::InternalPush` 会跳过 `delete_ts <= insert_ts` 的删除——但这里删除的是旧版本（其 insert_ts 是上一次写入的时间戳，早于本次），插入的是新版本（同时间戳），所以旧版本被过滤、新版本保留。仓里的 `DeleteMVCC.UpsertHistoryInOneBatchKeepsEarliestDeletePerVersion` 测试正是验证"一个主键的多次 upsert 版本，每个版本保留自己的最早删除时间"这一 MVCC 语义。

### 为什么"窄写"仍然拼整行

磁盘上列是分开的文件，拼成完整行是为了写入路径能复用同一套插入编码（每字段一份 binlog）。省的地方在客户端与网络：用户只构造并上传变化的列，proxy 读旧列补齐。代价是 proxy 必须做一次按主键查询（远端读取）和一次列合并——这是"窄写"换来的额外读开销。当用户改的列很少而行的字段很多、向量很大时，这笔交换划算；当几乎改了所有列时，干脆用全量 Upsert 跳过合并。

<figure class="wiki-viz" data-viz="milvus-upsert-roundtrip" data-kind="sequence-diagram" data-title="部分更新从写入到读时拼行的跨组件时序：proxy 查旧行、合并、删旧插新、查询只见新版本"></figure>

## 数据结构长什么样

### UpsertTask：把状态收敛在一个任务对象里

`UpsertTask` 持有 `upsertMsg`（插入+删除两条消息）、`req`、`schema`、`deletePKs`、`insertFieldData`，以及一组 partial 专用字段：`partialState`、`partialUpdateOriginalFields`（合并前的原始用户字段，重试时复用）、`partialUpdateAllocatedIDs`（按原始请求行索引的 AutoID）、`partialUpdateResultIDs`、`partialUpdateCASGroups`、`fieldPartialUpdatePlans`。这些字段把"一次 upsert 可能在 CAS 冲突后重试多次"这个事实显式建模：每次重试都从原始字段重建，已分配的 ID 保持不变，避免重复分配导致主键漂移。

### partialUpsertState：重试友好行集合

`initPartialState` 建一个 `partialUpsertState`，`rows` 初始是 `[0,1,...,NumRows-1]`，`originalCount` 记原始行数，`written` 是已成功写入行的集合，`retryRows` 是待重试行。`originalPartialRow(row)` 把当前行号映射回原始请求行——这是重试时保持身份稳定的关键：即使某些行因条件写失败被剔除，剩下的行仍能找回自己的原始字段和 AutoID。`prepareUpsert` 在重试时用 `selectPartialFields(fields, partialState.rows)` 重建输入字段切片。

### fieldPartialUpdatePlan：一个字段的修改指令

`fieldPartialUpdatePlan` 的字段是 `op`（操作类型）、`arrayParent`/`structParent`（定位父字段）、`index`（数组下标）、`explicitChild`（结构子字段）、`jsonPath`（JSON 路径段）。`isPathReplace()` 判断是否为 PATH_REPLACE。`resolveFieldPartialUpdateOps` 校验：主键字段不能带 op、结构子字段不能作为 op 目标（要用整个 struct 字段）、PATH_REPLACE 必须带 path 且目标字段在请求里、嵌套 Array 不支持 PATH_REPLACE（TODO 注释写明）。这张计划表是"哪个字段怎么改"的唯一来源。

### UpsertMsg：一条逻辑写拆成两条物理消息

`UpsertMsg` 内的 `InsertMsg` 是 `ColumnBased` 版本（`msgpb.InsertDataVersion_ColumnBased`），`FieldsData` 指向请求字段（partial 时先指向原始窄字段，合并后指向 `insertFieldData`）；`DeleteMsg` 的 `PrimaryKeys` 指向 `deletePKs`、`NumRows` 按其大小设置。两条消息的 `Base` 都带 `WithMsgType(Insert/Delete)` 与 source ID。这个结构让下游 msgstream 能像处理普通插入/删除一样处理 upsert，无须为 upsert 单独开一条消费路径。

### PrepareResultFieldData：按旧行结果开目标列

`typeutil.PrepareResultFieldData(existFieldData, upsertIDSize)` 用旧查询结果里每个字段的类型、Dim、nullable 属性作模板，开出一个能容纳 `upsertIDSize` 行的目标列容器。之所以不用请求字段作模板，是因为请求只有窄字段，缺的列必须按旧结果的类型开——比如旧的价格是 Float 列、向量是 768 维 FloatVector 列，目标列必须保持这些属性，否则后续插入校验会失败。这个函数是"以旧行模式为准、以新值为内容"的具体落地。

### DeleteMVCC 测试揭示的版本模型

`DeletedRecordTest.cpp` 的 `DeleteMVCC` 测试构造一个主键的多版本历史：版本 i 在 `ts=10*(i+1)` 插入，下一个版本的 upsert 在同一个 ts 删除所有更早版本。`LoadPush` 一次性回放这批删除后，`QueryDeletedRows` 在多个查询时间戳下验证"版本 i 仅在其后继版本的删除时间 ≤ 查询时间时才不可见"。这印证了前面的模型：upsert 的每个版本都是一次"删旧+插新"，删除标记带着 successor 的时间戳，查询按时间戳决定看到哪个版本。

<figure class="wiki-viz" data-viz="milvus-upsert-path-choice" data-kind="flow-chart" data-title="全行写入与部分更新的路径选择：有无主键、是否带 FieldOp、主键是否已存在决定走哪条分支"></figure>

## 怎么实现的

### 第一步：PreExecute 做入口校验与计划解析

`UpsertTask.PreExecute` 先 `validateAndNormalizeFieldDataValidData`，取集合 ID 与 schema，核对 `schemaTimestamp` 是否匹配（不匹配报 `ErrCollectionSchemaMisMatch`），再 `resolveFieldPartialUpdateOps` 解析字段操作计划——非 REPLACE 操作会把请求隐式提升为 partial update。接着 `validateWriteCondition`（条件写的字段必须是普通整型、不能是主键/分区键/动态字段）、`CheckDuplicatePkExist`（同一批里不允许重复主键）。这一步把"这单能不能做、按什么规则做"全部定下来。

### 第二步：构造 UpsertMsg 并初始化 partial 状态

校验通过后构造 `UpsertMsg`：InsertMsg 用请求的字段与时间信息初始化，DeleteMsg 留好主键容器待填。如果 `GetPartialUpdate()` 为真，先取主键字段数据核对 `GetPKSize(primaryData) == NumRows`（主键数必须与行数一致，否则报 "upsert num_rows does not match primary key count"），然后 `cloneFieldDataList` 保存原始字段、`initPartialState` 建行状态。保存原始字段是为了重试时能不受函数生成与合并的破坏性修改影响。

### 第三步：prepareUpsert 分派到 partial 或全量准备

`prepareUpsert` 按 `partialUpdate` 开关分叉。partial 分支：从 `partialUpdateOriginalFields` 克隆字段，若有 `partialState` 则用 `selectPartialFields` 按当前行集合重建，校验已分配 AutoID 与字段对齐，把字段写回请求与 InsertMsg；然后 `preparePartialUpdateCASGroups` 准备读快照元数据。全量分支：若主键是 AutoID 则走 `allocateMissingAutoIDs` 路径，否则 `genFunctionFields` 生成函数输出字段（BM25、文本 embedding 等）。两支最终都进 `queryPreExecute`。

### 第四步：queryPreExecute 按主键读回旧行

`queryPreExecute` 先取主键字段 schema，从请求字段里解析出主键并 `parsePrimaryFieldData2IDs` 转成 ID 列表。partial 分支的输出字段是 `["*"]`（要全部旧列才能拼整行），全量分支只取主键名。`retrieveByPKs(ctx, it, upsertIDs, outputFields)` 发起按主键查询，返回旧行字段与存储成本统计；partial 分支还要 `bindPartialUpdateReadTimestamps` 把读时间戳绑到 CAS 组。若一个主键都没查到，partial 直接报"retrieve by primary key failed, no data found"，全量则把所有行当缺失、生成函数字段后当纯插入写。

### 第五步：按查询结果把请求行分成两组

查到旧行后，`NewIDsChecker(existIDs)` 建主键存在性检查器。对请求里每个主键调用 `Contains`：存在则 `AppendIDs(it.deletePKs, upsertIDs, upsertIdx)`——给旧行登记删除标记；partial 模式同时把这个行号记进 `updateIdxInUpsert`。不存在则 `missingCount++`，在需要缺失行的模式（partial 或 AutoID）记进 `insertIdxInUpsert`。日志 `retrieveByPKs cost` 记录 resultNum、existingCount、notFoundCount 与耗时，是这条路径的主要观测点。

### 第六步：字段规范化与对齐校验

合并前，partial 分支遍历用户提供的每个字段：动态字段字段名归一成 `$meta`；结构子字段直接拒绝（要用整个 struct 字段）；结构字段补齐省略的子字段（`fillOmittedStructSubFields`）、校验整字段数据；普通字段查 schema 拿 FieldID/FieldName；nullable 或默认值字段补齐 ValidData（空值位图），nullable 向量用 `lo.RepeatBy` 造全 true 位图。最后 `ValidateUtil.CheckAligned` 确认所有字段的条目数与主键数一致——这一步防止后续按下标合并时越界 panic。

### 第七步：条件行筛选与缺失行检查

若 `partialState != nil`，`selectConditionalRows` 按 `WriteCondition`  further 筛出真正要写的行（条件不满足的行被排除）。若 `writeRows` 为空，整单无写入，`insertFieldData = nil`、`NumRows = 0` 返回。若 `fieldPartialUpdatePlans` 含 PATH_REPLACE 而存在缺失主键，直接报"PATH_REPLACE requires every primary key in the request to exist"——路径替换只能作用于已存在的行，不能无中生有。若缺失行需要插入但字段不全，`LackOfFieldsDataBySchema` 报错，提示该主键不在查询范围、无法插入新实体。

### 第八步：AutoID 与 CAS 组收口

若主键是 AutoID，`allocateMissingAutoIDs(insertIdxInUpsert)` 为缺失行分配新业务 ID，`rewrittenIDs` 回来后只替换主键字段、保留其它已规范化字段与函数输出。随后 `buildPartialUpdateCASGroups` 按最终写入 channel 收敛 CAS 元数据，校验每个 channel 都有非零读快照，否则报"read snapshot is missing for destination channel"——这是并发写保护的最后一道门。至此"哪些行删、哪些行插、主键是什么、读快照是哪个"全部确定。

### 第九步：逐字段合并新旧值

`PrepareResultFieldData` 开出目标列后进入核心合并循环。对每个旧字段 `existField`，先找到用户提供的 `upsertField` 与该字段的 `plan`（默认 op 为 REPLACE）。没提供该字段：`AppendFieldDataByColumn(dstField, existField, existIndices)` 把旧值按旧结果下标原样追加——这正是"未改列仍指旧值"的落地。提供了该字段：构造 `existPKToIndex` 把主键映射到旧结果位置，再按字段类型分派。结构字段走 `compactRetrievedStructField` 保留未替换的子字段，再 `applyStructPathReplace`；JSON 路径走 `materializeJSONPathReplace`；nullable 向量只拷贝非 null 行；其余走 `UpdateArrayFieldByColumnWithOp` 或 `AppendFieldDataByColumn`。

### 第十步：数组与路径操作的语义边界

`UpdateArrayFieldByColumnWithOp` 把 REPLACE 委托给 `UpdateFieldDataByColumn`（含字段级 null 语义）；APPEND/REMOVE 跳过 null 操作数行、成功后把目标行标记为有效；PATH_REPLACE 要求基行与操作数都非 null，只替换一个元素，不新建父节点、不扩数组、不允许 null 操作数。`maxCapacity` 只约束 APPEND 的结果大小；PATH_REPLACE 要求一个零基 `pathIndex`。这些语义写在函数注释里，也由 `schema_partial_op_test.go` 的用例守住——写页时不能把 APPEND 误描述成"任意位置插入"。

### 第十一步：insertPreExecute 完成写入前收口

合并后的 `insertFieldData` 回到 InsertMsg，进入 `insertPreExecute`：先滤掉旧 BM25/MinHash 函数输出字段（它们会在下游重新生成），分配 RowID（内部 ID）与时间戳（全部为 `it.BeginTs()`），处理动态字段、命名空间、结构字段摊平，再用 `checkFieldsDataBySchema` 做完整字段校验——此时字段已是完整的，所以能按完整 schema 验。`checkUpsertPrimaryFieldData` 核对业务主键、`checkInputUtf8Compatiable` 核对文本编码、`validateFieldDataColumns` 与 `fillFieldPropertiesOnly` 设置字段 ID 与属性，最后 `NormalizeFP32ToFP16BF16VectorFieldData` 处理向量精度转换。

### 第十二步：deletePreExecute 生成删除侧

`deletePreExecute` 按分区整理 `deletePKs`，给每条删除行的时间戳写入 `it.BeginTs()`——与插入侧同值。这一步之后，`UpsertMsg` 里同时有一条带完整新行的 InsertMsg 与一条带旧主键的 DeleteMsg，两者被交给下游 msgstream，走与普通 insert/delete 完全相同的写入与压缩路径。Upsert 没有专属的持久化格式，它复用删除标记文件（f17）与列式插入 binlog（f16）。

### 第十三步：PostExecute 发布结果

`PostExecute` 在 partial 分支调 `publishPartialResult` 发布条件写结果（哪些行真正写入、哪些被条件拒绝），全量分支若 `partialUpdateResultIDs != nil` 按请求顺序发布 ID。`refreshMutationResultCounts` 统计 DeleteCnt 与 InsertCnt，代码里明确记录"两者可能不等"——缺失主键的纯插入、条件写跳过的行都会让计数不一致，这是正常现象而非错误。

### 第十四步：查询侧按时间戳看到新版本

下游 segcore 加载删除标记后，`DeletedRecord::LoadPush`/`StreamPush` 把 `(delete_ts, offset)` 按时间戳插入排序列表；查询时 `Query(query_timestamp)` 只过滤 `delete_ts <= query_timestamp` 的项。旧行的删除时间是本次 `BeginTs`，新行的插入时间也是 `BeginTs`：查询时间戳在写入提交之前，旧行仍可见、新行因插入时间晚于查询时间不可见；提交之后，旧行被过滤、新行可见。这就是 Upsert 在 MVCC 下的版本切换，测试 `DeleteSnapshotOptimizationFastPath` 与 `DeleteMVCC` 分别覆盖了快路径与多版本场景。

### 第十五步：并发写的保护与代价

partial update 的读-改-写不是原子的：两次并发的部分更新读同一旧行、各改一列，后写者可能覆盖先写者的列。CAS 组与 `WriteCondition` 把读快照与条件绑进写入，让冲突可被检测；代价是一次远端按主键查询（可能跨节点）与额外的条件判断。用户改的列越少，省下的网络与构造成本越能抵消这次读——这正是"部分更新省在窄写而非全行重写"的完整含义：省的是客户端到 proxy 的那一段，proxy 内部依然做了一次读全行与一次列合并。

<figure class="wiki-viz" data-viz="milvus-upsert-version-diff" data-kind="state-diff" data-title="更新前后一行各列的版本来源：未改列仍取旧段字节，改动列取新段"></figure>

## 一次操作里数据怎么变

看一个最小实例：集合有主键、价格、向量三列，主键 42 原来 `(price=9.9, vec=V0)`，用户用 partial update 只提交 `(pk=42, price=19.9)`。

| 步 | 动作 | 主键 | 价格列 | 向量列 |
|---|---|---|---|---|
| 0 | 旧行在段 A | 42 | 9.9（旧段） | V0（旧段） |
| 1 | 请求只带 pk+price | 42 | 19.9 | — |
| 2 | retrieveByPKs("*") | 42 | 9.9, V0 读回 | V0 读回 |
| 3 | 分类：42 已存在 | → deletePKs | → updateIdx | — |
| 4 | PrepareResultFieldData | 目标列开 1 行 | Float 目标列 | 768 维目标列 |
| 5 | 价格列有 upsertField | — | Append 19.9 | — |
| 6 | 向量列无 upsertField | — | — | Append V0 旧值 |
| 7 | 删旧 + 插新，同 ts=T | 删除标记(42,T) | 19.9 写新段 | V0 写新段 |
| 8 | 查询 ts>T | 旧行被过滤 | 读新段 19.9 | 读新段 V0 |

三个观察点。第一，用户只上传了主键和价格两列，但写入的新行包含向量列的旧值 V0——proxy 从旧行读回并原样写进新段，这就是"拼整行"。第二，磁盘上旧段里 `(9.9, V0)` 的字节仍在，只是被时间戳 T 的删除标记遮蔽；新段里是 `(19.9, V0)`。第三，若用户同时提交 `FieldOp{field:"tags", op:APPEND}`，向量与价格仍可缺席，标签列会把旧数组读回后在尾部追加新元素——合并的粒度是字段级，不同字段可以走不同 op。

把这个例子再推一步：假设主键 42 原来还有 `tags=[a,b]` 一列，用户本次提交 `tags` 的 APPEND 操作追加 `c`。proxy 读回旧行时拿到完整的 `[a,b]`，`UpdateArrayFieldByColumnWithOp` 在目标列上把新数组 `[a,b,c]` 写进去，价格列仍写 19.9，向量列仍回填 V0。最终新行是 `(price=19.9, vec=V0, tags=[a,b,c])`——三列分别经历了"改值""回填""按 op 合并"三种不同的处理，但对外表现为一次原子的 upsert。这也说明为什么合并逻辑必须逐字段分派：一种 op 无法覆盖所有列的语义。

再看并发与缺失。若两个请求同时改主键 42 的价格与标签，各自读到 `(9.9, [a])`，分别拼出 `(19.9, [a])` 与 `(9.9, [a,b])`，后提交者会让先提交者的修改消失——除非用 CAS/WriteCondition 让第二个请求检测到读快照已过期。若主键 42 根本不存在，partial update 在 `LackOfFieldsDataBySchema` 处被拒，除非用户把向量等必需列一并给出，此时它退化成一次带删除标记为空的纯插入。

最后看 AutoID 场景。用户提交的主键是占位值（如 0），`allocateMissingAutoIDs` 为缺失行分配真实业务 ID；若主键已存在则保留原 ID。partial update 的重试安全性来自 `partialUpdateAllocatedIDs` 按"原始请求行号"索引：第一次尝试分配了 ID 但 CAS 失败，重试时 `attemptAllocatedIDs()` 把原始行的 ID 映射回当前行，不会重复分配——这是长事务式读-改-写里容易被忽略的一环。

## 关键取舍

### 窄写省网络 vs proxy 读全行的额外成本

partial update 把"上传整行"变成"上传变化列"，省客户端构造与网络传输；代价是 proxy 必须按主键查回旧行全部字段并做列合并。改的列越少、行越宽（尤其向量很大），收益越明显；改了大部分列时，全量 Upsert 更直接。

### 删旧插新 vs 原地修改列文件

列式段不可变，Upsert 复用删除标记与插入 binlog，无需为"改列"设计新的物理格式；代价是旧版本字节要等压缩才回收，且每个版本都写一份完整行。这套取舍让 upsert 与 insert/delete 共享整套存储与压缩路径。

### 字段级 op 的灵活性 vs 合并复杂度

REPLACE/APPEND/REMOVE/PATH_REPLACE 让用户可以精确改数组一个元素，但合并代码要处理 null、validity、nullable 向量的紧凑布局、结构字段的子字段保留等大量边界。代码把这些复杂度集中在 `UpdateArrayFieldByColumnWithOp` 与几个专用 helper 里，而不是散落在调用点。

### 读后写的一致性 vs 重试开销

CAS 组与 WriteCondition 让并发 partial update 可检测冲突，代价是冲突时要重试整段准备逻辑。`partialState`/`partialUpdateOriginalFields`/`partialUpdateAllocatedIDs` 这套状态就是为"重试不漂移"而设的。

## 边界与常见误解

**误解一：以为 Upsert 原地修改数据文件。** 不是。它是"删除标记旧行 + 插入完整新行"，两条消息复用普通 delete/insert 路径。

**误解二：以为 partial update 只写变化列到磁盘。** 不是。用户只上传变化列，proxy 读回旧字段拼成完整行后写入；省的是客户端到 proxy 的上行，不是段里的字节。

**误解三：以为带 FieldOp 就必须显式设 partial_update。** 不需要。`resolveFieldPartialUpdateOps` 见到非 REPLACE op 会自动把请求提升为 partial update。

**误解四：以为 partial update 能给不存在的主键插入残缺行。** 不行。缺失主键且字段不全时 `LackOfFieldsDataBySchema` 报错；PATH_REPLACE 更是要求所有主键都存在。

**误解五：以为结构子字段能单独做部分更新。** 不行。`resolveFieldPartialUpdateOps` 与 `queryPreExecute` 都拒绝结构子字段作 op 目标，要更新整个 struct 字段。

**误解六：以为 APPEND 可以在任意位置插入数组元素。** 不行。APPEND 只在尾部追加，受 `maxCapacity` 限制；按位置改元素是 PATH_REPLACE 的职责，且它不扩容、不建父节点。

**误解七：以为 DeleteCnt 必须等于 InsertCnt。** 不。缺失主键的纯插入、条件写跳过的行都会让两者不等，代码只记日志不当错误。

**误解八：以为 `DeleteMVCC` 测试里的多版本是不可变行内多版本链。** 不是。每个版本是一次独立的"删旧+插新"，删除标记带后继版本的插入时间戳，靠时序过滤实现多版本可见性。

**误解九：以为 CAS 冲突重试会重新分配 AutoID。** 不会。`partialUpdateAllocatedIDs` 按原始请求行号保存已分配 ID，重试复用，避免主键漂移。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/proxy/dml/task_upsert.go` | `UpsertTask.PreExecute` / `queryPreExecute` | 查旧行、分类存在缺失、合并字段、生成删旧插新 |
| `internal/proxy/dml/task_upsert_partial_op.go` | `fieldPartialUpdatePlan` / `resolveFieldPartialUpdateOps` | 字段操作计划的解析与校验 |
| `internal/proxy/dml/task_upsert_condition.go` | `initPartialState` / `partialUpsertState` | 重试友好的行状态与 AutoID 复用 |
| `internal/proxy/dml/util_dml.go` | `checkUpsertPrimaryFieldData` / `genFunctionFields` | 主键核对与函数输出字段生成 |
| `pkg/util/typeutil/schema.go` | `PrepareResultFieldData` / `UpdateArrayFieldByColumnWithOp` | 目标列开容器与按 op 合并 |
| `internal/core/src/segcore/DeletedRecordTest.cpp` | `DeleteMVCC` | 多版本 upsert 的时序可见性验证 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：`task_upsert.go`、`task_upsert_partial_op.go`、`DeletedRecordTest.cpp` 的出处。
- [Milvus Upsert 文档](https://milvus.io/docs/upsert-entities.md)：按主键更新实体的用户语义背景。
- [Apache Arrow Go 文档](https://pkg.go.dev/github.com/apache/arrow/go/v17/arrow)：合并后列式字段写入的编码基础。

## 与主核 / AI 的关系

主核 `engine/db/` 的 UPDATE 在堆页里改行的 xmax、用 MVCC 快照判断可见性，属于原地元数据修改；Milvus 把更新做成"删旧 + 插新"两条带时间戳的消息，靠列合并与读时过滤。对照这一页，六条工程启示：

1. **不可变存储下的更新 = 标记旧版本 + 写新版本。** 让 agent 设计更新时，先看底层是否可变；不可变就走版本追加，而不是模拟原地改。

2. **窄写收益在上行，成本在服务端读。** 让 agent 评估 API 设计时，把"客户端少传"与"服务端多读"一起算，别只看一边。

3. **字段级操作要有显式计划对象。** `fieldPartialUpdatePlan` 把 op 与定位信息收在一处，避免合并代码散落 if-else。让 agent 设计多模式更新时，用计划对象而非隐式约定。

4. **读-改-写必须考虑并发。** CAS 组与条件写把读快照绑进写入。让 agent 实现 RMW 时，默认假设有并发，不要指望串行执行。

5. **重试状态要绑原始身份。** 已分配 ID 按原始行号索引，重试不漂移。让 agent 写可重试流程时，用稳定的原始下标而非当前下标做身份。

6. **合并的边界条件集中在少数 helper 里。** null、validity、紧凑向量都收在合并函数中。让 agent 处理多类型数据时，把类型边界收敛到统一入口，调用点只管编排。
