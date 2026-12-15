---
project: milvus
feature: record-materializer
title: 记录物化 RecordMaterializer：合并时补齐函数输出列
page_type: feature
schema_version: 2
refs:
  - path: internal/datanode/compactor/record_materializer.go
    symbols: [RecordMaterializer, NewRecordMaterializer, Wrap, WrapWithSelection, hasMaterialization, FunctionMaterializer, materializedRecord, selectedRecord, newSelectedRecord, recordSelection, rowRange, materializedRecordReader, newMaterializedRecordReader, cleanupMaterializedRecord, functionOutputIndexesToMaterialize, newFunctionMaterializer, bm25FunctionMaterializer, minHashFunctionMaterializer, stringInputsFromRecord, buildSparseFloatVectorArrowArray, buildArrowArrayFromFieldData, releaseArrowArrays]
  - path: internal/datanode/compactor/compactor_common.go
    symbols: [newCompactionSegmentRecordReaderWithFields, compactionReadSchema, compactionFieldReadable, WithPresentFields]
  - path: internal/datanode/compactor/merge_sort.go
    symbols: [mergeSortMultipleSegments, existingFields]
  - path: internal/storage/record_reader.go
    symbols: [RecordReader, Next, Close]
  - path: pkg/util/typeutil/schema.go
    symbols: [GetAllFieldSchemas, GetField]
---

# 记录物化 RecordMaterializer：合并时补齐函数输出列

## 先讲个场景

压缩要把几个旧段的行读出来、写进一个新段。新旧段的 Schema 未必完全一致：旧段写于加字段之前，物理上并没有那一列；Schema 里还可能声明了"函数输出字段"——比如全文检索的 BM25 稀疏向量列、MinHash 的二值向量列——这些列在旧段里根本没有落盘，因为它们是写数据时由函数从文本列算出来的。如果压缩只做"照着旧列抄到新列"，新段就会缺列，后续查询按新 Schema 读时会取不到值。

`RecordMaterializer` 就是补这个缺口的一层。它包在 `RecordReader` 外面：reader 读出一个 `Record`，它检查 Schema 里哪些字段在旧段里不存在且属于函数输出，用 `FunctionRunner.BatchRun` 从输入列现算出来，再把算出的 arrow 列挂到一个派生 Record 上交给下游。这样 `MergeSort` / `mergeSplit` 看到的每一行都有完整的列集合，写出的新段自然列对齐。

这里必须纠正清单的两处措辞，否则会把机制讲反。第一，"按主键把分散在各旧段的列拼成整行"不符合源码：`RecordMaterializer` 不做按主键的跨段列拼接，也不查主键；它做的是**按 FieldID 在同一个 Record 上补齐缺失的函数输出列**。第二，"新加字段旧段无值用中间值"也不准确：普通的缺失字段（非函数输出）由 reader 层按 reader 契约填默认值/null，走 `WithPresentFields`；只有**函数输出列**缺失时才由物化器计算，而且"部分存在、部分缺失"会直接报数据完整性错误，不是填中间值。这一页按源码的真实分工讲。

## 一句话职责

`RecordMaterializer` 在压缩读取路径上包住 `RecordReader`：构造时按 `existingFields` 判断哪些函数输出列需要计算并建好 `FunctionRunner`，`Wrap` 时从输入列批量运行函数、把结果列挂到派生的 `materializedRecord` 上；普通缺失字段由 reader 填默认值，函数输出部分缺失则报数据完整性错误。

## 机制是什么

### 它解决什么

**第一，把"Schema 列"与"物理列"的差补平。** `compactionReadSchema` 只保留可读字段：物理存在的，或 reader 能合成的（非函数输出字段）；唯一被排除的是"函数输出且物理缺失"的字段。`RecordMaterializer` 负责把这些被排除的列算回来。`compactionFieldReadable` 的注释写得很清楚：普通缺失字段由 reader 填 default/null，存储层不能合成函数输出，所以才交给物化器。

**第二，用函数运行器批量计算，而不是逐行调用。** `bm25FunctionMaterializer.Materialize` 先把输入列（VarChar 文本）抽成 `[]string`，一次 `runner.BatchRun(inputs...)` 拿到整批输出，再把输出转成 arrow 列。这既能复用函数实现，又避免每行一次 RPC 式的调用开销。

**第三，把列所有权与生命周期绑紧。** 派生 Record 只"借用"底层 reader 的 Record，自己拥有计算出的函数输出列；`cleanupMaterializedRecord` 只释放派生列，绝不释放 base record。`Retain` / `Release` 对 base 与 computed 一并操作，`derivedRecord.cleanupDerived` 用 `sync.Once` 保证清理幂等。这套约束让派生 Record 能安全跨越 reader 的推进，只要调用方显式 Retain/Release。

### 它不解决什么

- **不按主键对齐跨段列。** 它作用于单个 Record 内部，靠 FieldID 取列、补列，不做主键查找，也不跨段搬行。
- **不填普通缺失字段。** 非函数输出的缺失字段由 reader 层按 `WithPresentFields` 填默认值/null；物化器只处理函数输出。
- **不处理部分存在的函数输出。** `functionOutputIndexesToMaterialize` 发现同一函数的多个输出字段只有部分物理存在时返回 `WrapErrDataIntegrityMsg`，直接失败。
- **不支持任意函数类型。** `newFunctionMaterializer` 只接受 `FunctionType_BM25` 与 `FunctionType_MinHash`，其他类型返回 `unsupported function type`。
- **不接受可空的函数输出。** 构造 BM25/MinHash 物化器时检查 `outputField.GetNullable()`，为真就报 `function output field cannot be nullable`。
- **不解码 LOB 文本。** 输入列必须是 `*array.String`；遇到 `*array.Binary` 会报"cannot materialize bm25 from text binary values without lob decoding"，因为 LOB 解码是上游 `newTextDecodedCompactionSegmentRecordReader` 的事。

### 上下游是谁

- **reader 构造侧**：`newCompactionSegmentRecordReaderWithFields` 用 `compactionSegmentStorageFields` 拿到 `existingFields`，把它作为 `WithPresentFields` 交给 `storage.NewManifestRecordReader` / `NewBinlogRecordReader`，并原样返回，避免 reader 重开 manifest。
- **压缩调用侧**：`mergeSortMultipleSegments`、`mixCompactionTask`、`clusteringCompactionTask`、`sortCompactionTask` 都先拿 `existingFields`，再 `NewRecordMaterializer(writerSchema, schema.GetFunctions(), existingFields)`，最后 `newMaterializedRecordReader(reader, materializer)` 把物化器套到 reader 上。
- **下游**：`MergeSort` 的 `appendColumns` / `Sort` 的 `prepareAppendDefaults` 从派生 Record 按 FieldID 取列，写出的新段因此列完整。`lineage.sources[i].present` 记录物理存在字段，供 LOB 文本大小血缘分析使用。

<figure class="wiki-viz" data-viz="milvus-materializer-column-sources" data-kind="graph-relate" data-title="同一 Record 的列来自物理存储与函数计算两条路径"></figure>

## 数据结构长什么样

### RecordMaterializer：三个字段的薄壳

`RecordMaterializer` 只有三个字段：`materializers []FunctionMaterializer` 是每个需要计算的函数的运行器；`schema *schemapb.CollectionSchema` 是目标 Schema；`pendingOutputs map[int64]struct{}` 是本物化器负责计算的 FieldID 集合。注释强调 pendingOutputs 是"唯一从它包装的 Record 里缺席的 schema 字段"，因为普通缺失字段已由 reader 填好。这个集合决定 `newSelectedRecord` 该跳过哪些列。

### FunctionMaterializer：两种函数实现的共同接口

`FunctionMaterializer` 接口只有 `Materialize(rec storage.Record) (map[int64]arrow.Array, error)` 与 `Close()`。实现有 `bm25FunctionMaterializer` 与 `minHashFunctionMaterializer`，都持有 `runner function.FunctionRunner`、`inputFieldIDs`、`outputFieldIDs`、`missingOutputIndexes`、`outputFields map[int64]*schemapb.FieldSchema` 与 `ownRunner bool`。`missingOutputIndexes` 是"哪些输出字段真正需要算"的下标列表；`ownRunner` 表示这个 runner 是不是本物化器创建的，决定 Close 时是否要关掉它。

### materializedRecord：借用 + 拥有的组合

`materializedRecord` 有 `base storage.Record`、`computed map[int64]arrow.Array` 与 `cleanupOnce sync.Once`。`Column(fieldID)` 先查 computed，命中就返回算出来的列，否则回落到 base。`TryColumn` 同理回落到 `storage.TryRecordColumn`。`Len()` 直接取 base 的长度——函数输出按整批计算，行数必然与输入一致。`Retain()` / `Release()` 对 base 与所有 computed 列同时操作。

### selectedRecord 与 recordSelection：按行区间切片

`recordSelection` 有 `ranges []rowRange` 与 `length`；`rowRange` 是 `{start, end}`。`selectedRecord` 持有 base、selection 与 `columns map[int64]arrow.Array`。`newSelectedRecord` 遍历 `typeutil.GetAllFieldSchemas(schema)` 对每个字段调 `buildSelectedColumn`：用单字段 builder 把 selection 的各行区间 Append 进去、Build 出列并 Retain。它刻意"eagerly"把所有字段切片，列集在 Record 生命周期内固定——注释解释这是为了避免某个 lazily 创建的列逃过 wrapper 的 Retain 快照、被多释放一次。

### materializedRecordReader：推进时清理上一帧

`materializedRecordReader` 持有 `base storage.RecordReader`、`materializer *RecordMaterializer`、`current storage.Record`。`Next()` 先 `cleanupMaterializedRecord(r.current)` 再置 nil，然后 `base.Next()` 拿记录、`materializer.Wrap(rec)` 包一层、存进 current 并返回。`Close()` 同样先清理 current，再关 materializer 与 base reader。`current` 这一份"上一帧派生记录"就是生命周期管理的锚点。

### newSelectedRecord 的字段筛选

`newSelectedRecord` 唯一跳过的是 `pendingOutputs` 里的字段——这些字段马上要被函数算出来，不该从 base 里切片。注释特别说明"never decided by probing base.Column"：不能靠"探测列在不在"来决定，因为 base 按 reader 契约是 readSchema 宽的，普通缺失字段已经填好了，探测会把它们误判为存在。这个设计把"哪些列要算"在构造期就固定下来，避免运行期的不确定行为。

### 函数输出字段的类型约束

两种物化器对输入与输出类型都有硬约束，构造期逐字段校验：BM25 要求输入字段是 `DataType_VarChar`（文本列；若文本以 LOB 形式落盘则必须先由上游解码）、输出是 `DataType_SparseFloatVector`；MinHash 要求输入是 VarChar、输出是 `DataType_BinaryVector`。此外，输出字段的 `GetNullable()` 必须为真时被拒绝——函数输出不能是 nullable。这些约束直接对应 `Materialize` 里的类型断言：BM25 把输出断言成 `*schemapb.SparseFloatArray`，MinHash 断言成 `*schemapb.FieldData` 再取 `GetVectors().GetBinaryVector()`。类型不匹配时先 `releaseArrowArrays(result)` 再返回 `WrapErrFunctionFailedMsg`，不会留下半成品列。

<figure class="wiki-viz" data-viz="milvus-materializer-step-machine" data-kind="step-machine" data-title="物化 reader 逐帧包装的推进步骤"></figure>

## 怎么实现的

### 第一步：构造期校验输出字段的所有权

`NewRecordMaterializer` 先建 `outputOwners map[int64]string`，遍历所有 `functionSchema.GetOutputFieldIds()`。若某个 FieldID 被两个函数声明，返回 `WrapErrDataIntegrityMsg("function output field %d is declared by both function %s and function %s")`。这一步在造任何 runner 之前完成——注释写明这是构造期不变量，防止损坏的元数据进入记录热路径。它保证后续 `materializedFields` 的写入不会互相覆盖。

### 第二步：判断每个函数是否需要物化

对每个 functionSchema 调 `functionOutputIndexesToMaterialize(functionSchema, existingFields)`。该函数先检查 outputFieldIDs 非空（空集合是 schema 损坏，不能当成"没什么要算"）；然后收集所有输出下标，统计物理存在的个数 `presentCount`。三者分支：全部存在返回 `nil, nil`（什么都不做）；部分存在返回数据完整性错误；全部缺失返回完整下标列表。这个"全有或全无"策略避免了半物化状态。

### 第三步：创立函数运行器与具体物化器

需要物化时，`function.NewFunctionRunner(schema, functionSchema)` 建运行器；runner 为 nil 报 `WrapErrFunctionFailedMsg`。随后 `newFunctionMaterializer(schema, runner, outputIndexes, true)` 按 `functionSchema.GetType()` 分派到 BM25 或 MinHash 分支，其他类型报 `unsupported function type`。`newBM25FunctionMaterializer` 要求输入字段是 VarChar（文本 LOB 解码已在上游完成）、输出是 SparseFloatVector 且非 nullable；`newMinHashFunctionMaterializer` 要求输入 VarChar、输出 BinaryVector 且非 nullable。

### 第四步：记录 pendingOutputs 并返回

构造循环里每处理一个函数，就把它实际计算的输出 FieldID 写进 `materializedFields`；循环结束把它赋给 `materializer.pendingOutputs`。如果某个函数不需要物化（`len(outputIndexes)==0`），直接 continue，不建 runner。最终 `RecordMaterializer` 只持有真正需要算的那些函数运行器。`hasMaterialization()` 判断 `len(m.materializers) > 0`，为假时 `newMaterializedRecordReader` 直接返回 base reader，不增加任何包装层。

### 第五步：Wrap 的快捷路径

`Wrap(rec)` 就是 `WrapWithSelection(rec, nil)`。`WrapWithSelection` 先看 selection：非 nil 时 `newSelectedRecord(rec, schema, pendingOutputs, selection)` 把 base 切片成 selectedRecord 作为 `base`。接着 `if !m.hasMaterialization() return base, nil`——没有函数输出要算时，连派生 Record 都不造，零开销。这条快捷路径让"Schema 没有函数字段"的常见情况完全不受物化层影响。

### 第六步：逐个 materializer 计算输出列

有物化时，`WrapWithSelection` 建 `functionOutputs map[int64]arrow.Array`，遍历 `m.materializers`，调 `materializer.Materialize(base)` 拿到 `{fieldID: arrow.Array}`，合并进 map。BM25 的 `Materialize` 先用 `stringInputsFromRecord` 把每个输入列抽成 `[]string`（逐行 `Value(i)`，跳过 IsValid 为 false 的行），`runner.BatchRun(inputs...)` 得到 `[]*schemapb.SparseFloatArray`，再 `buildSparseFloatVectorArrowArray` 转成 arrow 列；MinHash 同理，但输出是 `*schemapb.FieldData` 里的 BinaryVector，转成 `storage.BinaryVectorFieldData` 后 `buildArrowArrayFromFieldData`。

### 第七步：行数校验与失败清理

两条 Materialize 路径都检查输出行数：BM25 用 `len(outputSparseArray.GetContents()) != rowCount` 判错；MinHash 用 `fieldData.RowNum() != rec.Len()` 判错。`buildArrowArrayFromFieldData` 内还有一次 `fieldData.RowNum() != rowCount` 的复核。任何一步失败都先 `releaseArrowArrays(result)` 释放已经算出的列，再返回错误——不会泄漏派生列。多个 materializer 的输出合并时若某个失败，同样释放之前收集的所有列，并 `cleanupMaterializedRecord(base)`。

### 第八步：构造派生 Record 返回

所有函数算完后，若 `len(functionOutputs)==0` 返回 base；否则返回 `&materializedRecord{base: base, computed: functionOutputs}`。下游通过 `Column(fieldID)` 取值时，computed 命中就返回计算列，否则落到 base 的物理列或 reader 填的默认列。这一层对下游完全透明：`MergeSort` 的 `appendColumns` 只按 FieldID 取列，不知道哪一列是算出来的。

### 第九步：reader 包装的逐帧推进

`materializedRecordReader.Next()` 的顺序是关键：先清理上一帧 `r.current`，再 `base.Next()`，再 `Wrap(rec)`，最后把 wrapped 存进 current 返回。清理只针对派生列，base record 由 reader 在自己的下一次 Next/Close 时释放。注释明确"rec stays owned by the base reader; it is released on its next Next/Close, never here"——Wrap 失败时物化器不碰 base 的所有权。这个"清理上一帧、再读下一帧"的节奏，保证任意时刻只有一个派生 Record 活着。

### 第十步：清理的幂等与边界

`materializedRecord.cleanupDerived()` 用 `cleanupOnce.Do` 包住 `releaseArrowArrays(r.computed)` 与 `cleanupMaterializedRecord(r.base)`；`selectedRecord.cleanupDerived()` 只释放自己的 `columns`，不递归释放 base（base 始终是借用的）。`cleanupMaterializedRecord(record)` 通过 `derivedRecord` 接口断言，只对实现了该接口的派生 Record 调用 `cleanupDerived`，普通 base Record 原样不动。这套设计让重复清理安全，也明确了"谁拥有谁释放"。

### 第十一步：与 reader 层缺失字段填充的分工

`compactionReadSchema` 对每个字段调 `compactionFieldReadable`：物理存在为 true；否则若 `!field.GetIsFunctionOutput()` 也为 true——普通缺失字段留在 readSchema 里，由 `WithPresentFields` 让 reader 填 default/null。只有"函数输出且物理缺失"的字段被排除出 readSchema，交给物化器。这个分工在 `newCompactionSegmentRecordReaderWithFields` 里落地：它把 `existingFields` 原样传给 `NewManifestRecordReader` / `NewBinlogRecordReader`，避免 reader 重开 manifest 再推导一遍 present fields。

### 第十二步：跨压缩类型的统一接入

`mergeSortMultipleSegments`、`mixCompactionTask` 的 `mergeSplit`、`clusteringCompactionTask.mappingSegment`、`sortCompactionTask` 都走同一套模板：`newTextDecodedCompactionSegmentRecordReader` 拿 reader 与 existingFields → `NewRecordMaterializer` → `newMaterializedRecordReader`。差异只在后续处理（过滤、分桶、排序），物化层完全一致。这一致性让"函数输出列补齐"成为压缩路径的公共能力，而不是每种压缩各写一遍。

### 第十三步：Zoom 场景——BM25 列缺失的整条链

设旧段写了文本列 `text` 与主键，Schema 后来加了 BM25 函数输出列 `text_sparse`。旧段的 `existingFields` 里没有 `text_sparse`。`compactionReadSchema` 把它从 readSchema 剔除，reader 只返回有 `text` 的 Record。`NewRecordMaterializer` 看到 `text_sparse` 不在 existingFields，建 `bm25FunctionMaterializer`。`Wrap(rec)` 从 `rec.Column(textFieldID)` 抽出 `[]string`，`BatchRun` 算出每个文本的稀疏向量，`buildSparseFloatVectorArrowArray` 转成 arrow 列，挂到 `materializedRecord.computed[textSparseFieldID]`。下游按 FieldID 取列时拿到计算列，写出的新段因此带上了过去从未落盘的 BM25 列。

<figure class="wiki-viz" data-viz="milvus-materializer-missing-column-fork" data-kind="flow-chart" data-title="某列在旧段缺失时的三类填充分支"></figure>

## 一次操作里数据怎么变

看一个最小实例：一个旧段有 4 行、物理列是 `pk`（主键）、`text`（文本）、`version`（后加的普通字段，旧段无值）、`text_sparse`（BM25 函数输出，旧段无值）。Schema 声明 `text_sparse = BM25(text)`，`existingFields = {pk, text}`。

| 步 | 动作 | Record 形态 | 说明 |
|---|---|---|---|
| 0 | 读 manifest | `existingFields={pk,text}` | `compactionSegmentStorageFields` 从 manifest 取物理列 |
| 1 | 构造 readSchema | 字段 = `pk,text,version` | `text_sparse` 被 `compactionFieldReadable` 排除 |
| 2 | 建 reader | 带 `WithPresentFields` | `version` 由 reader 填 default/null |
| 3 | 建物化器 | `pendingOutputs={text_sparseID}` | 只有 BM25 输出需要算 |
| 4 | base.Next | base Record 有 3 列 | `text_sparse` 缺席 |
| 5 | Wrap | `computed[text_sparseID]` 出现 | `BatchRun` 算出 4 个稀疏向量 |
| 6 | 派生 Record | Column 优先查 computed | 4 列齐全，行数仍为 4 |
| 7 | appendColumns | 写出 4 行 4 列 | 新段列对齐新 Schema |
| 8 | 下一帧 Next | 先清理上一帧派生列 | base 仍由 reader 管 |

两个观察点。第一，`version` 与 `text_sparse` 虽然都"在旧段缺失"，走的却是两条完全不同的路：`version` 留在 readSchema 里由 reader 填默认值，`text_sparse` 被排除后由物化器算出来。这正是"缺列填默认"与"函数输出重算"的分工，不能混为一谈。第二，物化发生在 Record 粒度而非行粒度：`BatchRun` 一次性处理 4 行的文本，产出的 arrow 列直接挂到派生 Record 上；`Len()` 仍取 base 的长度，所以函数实现的输出行数必须严格等于输入行数，源码在两处做了校验。

再看失败分支。`existingFields` 若变成 `{pk, text, text_sparse}`，`functionOutputIndexesToMaterialize` 看到全部输出都在，返回 nil，物化器不建任何 runner，`hasMaterialization()` 为假，`newMaterializedRecordReader` 直接返回 base reader——零包装、零计算。若 `existingFields` 只含 `text_sparse` 而不含同一函数的另一个输出（假设有两个输出），`presentCount != 0 && != len` 触发数据完整性错误，压缩任务失败。这个"全有或全无"策略保证了不会出现"一半列是算的、一半列是存的"这种难以调试的中间态。

最后看生命周期。第 8 步清理上一帧时，`cleanupDerived` 释放 computed 里的 arrow 列，但对 base Record 只是"停止借用"——`cleanupMaterializedRecord(r.base)` 对普通 Record 是 no-op，因为 base 没有实现 `derivedRecord`；真正的 base 释放发生在底层 reader 的 `Next` / `Close`。如果下游需要把派生 Record 留到 reader 推进之后（比如 `storage.Sort` 的 Retain），必须自己调 `Retain()` / `Release()`；否则 reader 一推进，base 的 arrow 缓冲就失效，派生 Record 里指向 base 的列也会失效。

把第 6 步的派生 Record 展开成列级视图。此帧返回的 `materializedRecord` 对外暴露四个 FieldID：`pk` 与 `text` 经 `Column` 查 computed 未命中、回落到 base 的物理列；`version` 同样回落，但它的 arrow 数组是 reader 用 `WithPresentFields` 填出的全 null（或默认值）；`text_sparse` 在 computed 里命中，返回 `BatchRun` 算出的稀疏向量列。`TryColumn` 的回落路径稍有不同——它用 `storage.TryRecordColumn` 查 base，语义仍一致。四个列的 `Len()` 都是 4，与 `base.Len()` 相同，这是函数输出行数校验保证的不变量。

再看 BM25 计算这一步的数据形状。`stringInputsFromRecord(rec, textFieldID)` 拿到 `*array.String`，逐行 `Value(i)` 抽出 4 个文本（IsValid 为 false 的行留空字符串）；`runner.BatchRun(inputs...)` 返回 4 个 `*schemapb.SparseFloatArray`，每个内含词项下标与权重；`buildSparseFloatVectorArrowArray` 先复核 `len(contents) == rowCount`，再包成 `storage.SparseFloatVectorFieldData` 交给 `buildArrowArrayFromFieldData`，后者用单字段 schema 建 arrow builder、Build 出 Record、取 `Column(0)` 并 Retain 后返回。这一整条链没有任何逐行写入 Record 的逻辑——全是批量构造与一次列引用。

## 关键取舍

**源码事实：** `RecordMaterializer` 只物化缺失的函数输出列；普通缺失字段由 reader 按 `WithPresentFields` 填默认值；`functionOutputIndexesToMaterialize` 对部分存在的输出报数据完整性错误；`newFunctionMaterializer` 只支持 BM25 与 MinHash；派生 Record 只借用 base、自己拥有 computed 列；`cleanupOnce` 保证清理幂等。

**架构推论：**

- 按 FieldID 在同一 Record 内补列，比按主键跨段拼行简单得多，代价是要求 reader 层先把物理列投影成完整的逻辑列集。
- 函数输出"全有或全无"避免半物化状态，代价是部分物化的 Schema 演进场景必须整段重写而不能增量补。
- 批量 `BatchRun` 摊薄函数调用开销，代价是必须校验输出行数与输入严格相等。
- 借用 + 拥有的所有权划分避免重复释放，代价是调用方跨 reader 推进保留 Record 时必须显式 Retain/Release。

而主核 `engine/db/` 的行物化走"按 tuple slot 读整行、缺字段由默认值补齐"，没有"函数输出列需重算"的概念；Milvus 把可计算列建模成 Schema 里的 Function，让物化成为压缩路径的公共层。

## 边界与常见误解

- **误解一：物化器按主键把分散在各段的列拼成整行。** 不。它只在单个 Record 内按 FieldID 取列、补函数输出列，不查主键、不跨段搬行。
- **误解二：旧段缺的普通字段也由物化器填。** 不。普通缺失字段由 reader 按 `WithPresentFields` 填 default/null；物化器只处理函数输出列。
- **误解三：新加字段旧段无值就填一个"中间值"。** 不。普通字段填默认值/null；函数输出字段要么全算、要么（部分存在时）报错，没有"中间值"分支。
- **误解四：`Wrap` 会释放传进来的 base Record。** 不会。base 由底层 reader 拥有，物化器只清理自己算出的派生列。
- **误解五：Schema 没有函数字段时也有包装开销。** 没有。`hasMaterialization()` 为假时 `newMaterializedRecordReader` 直接返回 base reader。
- **误解六：任意函数类型都能物化。** 不能。`newFunctionMaterializer` 只接受 BM25 与 MinHash，其他类型报 unsupported。
- **误解七：函数输出列可以是 nullable。** 不行。BM25 与 MinHash 物化器构造时都检查 nullable，为真直接报错。
- **误解八：BM25 输入端可以是任意编码的文本列。** 不行。只接受 `*array.String`，遇到 `*array.Binary` 要求先做 LOB 解码。
- **误解九：`newSelectedRecord` 靠探测 base.Column 判断哪些列要算。** 不。它靠构造期固定的 `pendingOutputs` 跳过列，注释明确不能用探测。
- **误解十：派生 Record 可以跨 reader 推进安全使用。** 不行。调用方保留超过一次 Next 就必须显式 Retain/Release，否则 base 的 arrow 缓冲失效。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/datanode/compactor/record_materializer.go` | `NewRecordMaterializer` | 构造期校验输出所有权、建运行器 |
| `internal/datanode/compactor/record_materializer.go` | `WrapWithSelection` / `materializedRecord` | 计算函数输出列并挂到派生 Record |
| `internal/datanode/compactor/record_materializer.go` | `materializedRecordReader.Next` | 逐帧清理并包装 |
| `internal/datanode/compactor/record_materializer.go` | `functionOutputIndexesToMaterialize` | 全有或全无的物化判定 |
| `internal/datanode/compactor/compactor_common.go` | `compactionReadSchema` / `compactionFieldReadable` | 区分可合成字段与需物化字段 |
| `internal/datanode/compactor/merge_sort.go` | `mergeSortMultipleSegments` | 物化器在归并路径的接入 |
| `internal/storage/record_reader.go` | `RecordReader` | 借出记录的 reader 契约 |

## 参考

- [Milvus RecordMaterializer 源码](https://github.com/milvus-io/milvus/blob/master/internal/datanode/compactor/record_materializer.go)
- [Milvus 压缩读取公共逻辑源码](https://github.com/milvus-io/milvus/blob/master/internal/datanode/compactor/compactor_common.go)
- [Milvus compaction 文档](https://milvus.io/docs/compaction.md)

## 与主核 / AI 的关系

记录物化与主核 `engine/db/` 的行投影是同一问题的两种形态：都要把"逻辑 Schema 要求的列"变成"读者手里完整的行"。主核靠 catalog 的默认值与 tuple 槽位，Milvus 额外引入 Function 概念——有些列不是"缺了填默认"，而是"能从别的列算出来"。这把物化变成一个通用的、可插拔的计算层，也让压缩必须处理函数实现的契约（输出行数、nullable、类型）。

对 agent 工程有三条可搬用的经验：其一，把"能计算的派生字段"建模成 Schema 里的声明而非散落在读写代码里，压缩等后台路径才能自动补齐；其二，所有权要显式区分"借用"与"拥有"，清理时只释放自己创建的资源；其三，对"全有或全无"的资源状态用构造期判定固定下来，比运行期探测更可预测、也更容易诊断。
