---
project: milvus
feature: build-session
title: BuildSession 索引构建会话与分片构建
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/indexbuilder/BuildSession.h
    symbols: [BuildSession, State, BuildRequest, BuildSource, BuildProduct, TryReserveBuild, LoadData, BuildFromSource, Publish, expected_rows]
  - path: internal/core/src/indexbuilder/BuildSession.cpp
    symbols: [VisitBuildField, GetObjectData, parallel_degree, SortBinlogPaths, MissingBatchRows, materialize_primary, decoded_rows, add_missing_rows, ReadDenseInput, Publish]
  - path: internal/core/src/indexbuilder/BuildInputMaterializer.h
    symbols: [BuildInputMaterializer, InputSpec, TryReserveBuild, MakeScalarBuildInputMaterializer]
  - path: internal/datanode/index/task_index.go
    symbols: [indexBuildTask, PreExecute, LoadData, createBuilder, Execute, TryReserveBuild, PostExecute, Reset]
  - path: internal/datanode/index/scheduler.go
    symbols: [getStateFromError, JobState_JobStateRetry, JobState_JobStateFailed, taskExecution, executeTask, finishTask]
---

# BuildSession 索引构建会话与分片构建

## 先讲个场景

用户给一个上千万行的集合建向量索引，DataCoord 把建索引任务拆成按段、按字段的一个个构建任务发给 DataNode。每个任务要从对象存储读回这个字段的所有 binlog 文件，解码成内存里的列，再交给 Knowhere 内核建索引，最后把产物写回对象存储。这条链路里有两个「分片」层面的事：一是单个 BuildSession 内部把输入文件按 `FILE_SLICE_SIZE` 切成批、并行下载解码，避免一次性把整列拉进内存；二是调度器把多个构建任务按资源槽位并发跑，失败的那个任务单独重试，不牵连其他任务。

这页按 `BuildSession.h` / `.cpp`、`BuildInputMaterializer.h`、`task_index.go` 与 `scheduler.go` 的真实代码，把「一次构建会话」从领料到落盘逐段拆开。先说明一个容易踩空的点：源码里的 `BuildSession` 是**一次源支撑的构建生命周期**——物化完整输入、调一次 typed builder、保留产物、发布；它内部并没有「按分片建多个索引再合并产物」的合并器。所谓「分片并行」落在两处：`VisitBuildField` 对文件批的并行读取，以及调度层对多个 `indexBuildTask` 的并发执行与逐个重试。深页的重点是把这两层分开讲清楚。

<figure class="wiki-viz" data-viz="milvus-bs-gantt" data-kind="timeline-gantt" data-title="各构建任务并行的时间重叠：总时长受最慢任务限制"></figure>

## 一句话职责

`BuildSession` 把一次索引构建收成一个有状态的会话：构造时归一并校验请求，`LoadData` 物化完整输入（可空字段补缺失前缀、文件按片并行读取），`Build` 调一次 builder 产出 `BuildProduct`（artifact 或 skipped-empty），`Publish` 把产物序列化落盘；Go 侧的 `indexBuildTask` 与调度器再把多个这样的会话并发编排，失败的任务按错误类别单独重试或判死。

## 机制是什么

### 会话是一次性的状态机

`BuildSession` 内部有 `State` 枚举：`Ready` → `Loaded` → `Artifact` / `SkippedEmpty`，或任一步失败进 `Failed`。`BuildFromSource` 就是 `LoadData()` 加 `Build()` 两步；`Build()` 要求当前必须是 `Loaded`，成功后保留 `product_`，失败就把会话毒化为 `Failed`。注释写得很直白：一次失败的构建会毒化会话，成功的构建保留产物直到会话销毁。没有「重建同一个会话」的入口——要重试就新建一个会话对象。

### 请求把来源与产物形态都写死

`BuildRequest` 带 `family`、`params`、`value_type`、`field_id`、`source`、`expected_rows`、`staging_parent`、`output`、`json_path`。其中 `source` 是个 variant：可以是 `V1BinlogBuildSource`（一组文件）、`StorageV2BuildSource`（列组的组的文件）或 `ManifestBuildSource`（一个 manifest 路径）。注释强调来源形态与产物传输都是显式的，不从 family 或引擎版本推断。这种显式化让会话不必猜「这批输入怎么读」。

### 三种来源对应三条读取路径

`VisitBuildField` 用 `std::visit` 按来源分派：V1 binlog 来源先 `SortBinlogPaths`，再按 `FILE_SLICE_SIZE` 与 `DEFAULT_FIELD_MAX_MEMORY_LIMIT` 算出 `parallel_degree`，把文件切成一批批 `batch_files`，用 `storage::GetObjectData` 并发取回，逐个过 visitor；Storage V2 来源调 `VisitFieldDataFromStorageV2` 按列组读；manifest 来源按字段类型分别走 `VisitTextFieldDataFromManifest`（TEXT 的 LOB 编码 cells）或 `VisitFieldDataFromManifest`。三条路径产出同一种 `FieldDataPtr` 批次，交给 materializer。

### 分片并行发生在文件批这一层

V1 路径的并行程答案是具体的：先取原子变量 `FILE_SLICE_SIZE`，断言大于零；`parallel_degree = max(1, DEFAULT_FIELD_MAX_MEMORY_LIMIT / slice_size)`；每次从剩余文件里取最多 `parallel_degree` 个组成一批，对这一批发起 `GetObjectData` 拿到一组 future，然后逐个 `future.get()`。任何 future 抛异常都记下第一个失败、等这一批都收完再重抛，不会把部分批次喂给 visitor。这保证「并行读取」不破坏「要么全批成功、要么整体失败」的语义。

### 缺失前缀由行数差推导

一个字段可能是在集合建立一段时间后才加进来的，源里只有字段写入之后的行，前面那段是缺的。`expected_rows` 是最终逻辑行数：会话用 `expected_rows - 实际解出的行数` 推出缺失前缀。非可空且无默认值的字段若缺行，`add_missing_rows` 抛 `DataFormatBroken`；可空字段用 `CreateMissingFieldData` 补空批，按 `MissingBatchRows` 分批加进去。读多了（超过 `expected_rows`）也在 visitor 里当场拒绝——行数校验是双向的。

<figure class="wiki-viz" data-viz="milvus-bs-steps" data-kind="step-machine" data-title="构建会话从领料到落盘的推进：物化输入、建产物、写元数据"></figure>

## 数据结构长什么样

### `BuildProduct` 是显式的二选一

它不是 artifact 基类，而是 `Kind::{Artifact, SkippedEmpty}` 的显式结果：`FromArtifact` 包住一个 `ArtifactPtr`，`SkippedEmpty` 表示这次构建没有产物。空字段的构建不产生文件，但仍是合法结果，`Publish` 对它返回空 `ArtifactStats`。把「空」做成一等公民，调用方就不必用空指针或异常来表示「没东西可发布」。

### `State` 的五种取值

`Ready` 是构造完、未物化；`Loaded` 是输入已备好、可以建；`Artifact` / `SkippedEmpty` 是已产出；`Failed` 是任何一步失败。`state_` 是会话的不变量守卫：每个动作都先断言自己要求的前置状态，错了就抛。状态机很小，但它把「一次会话只能走一条路」这件事写成了可检查的约束。`LoadData` 把状态先置 `Failed` 再物化的做法尤其值得注意：若物化中途抛错，会话停在 Failed，不会留下一个看似 Loaded 的半成品——失败是默认，成功才改写。

### `BuildRequest` 的十一个字段

`family` 决定构建器家族，`params` 是归一化的内核参数，`value_type` 是被索引字段的真实值类型（JSON 列 cast 成 DOUBLE 就用 DOUBLE，ARRAY<INT64> 用 INT64），`field_id` 是字段身份，`source` 是三选一来源，`expected_rows` 是最终逻辑行数，`staging_parent` 是家族自有的临时目录借用路径，`output` 描述产物形态，`json_path` 是 JSON 根路径。注释特意区分「来源只描述字段数据怎么传输」与「value_type 是被索引的值类型」——binlog 文件、列组或 manifest 都不决定值类型，把这两者混为一谈会在 JSON 投影字段上建错索引。`staging_parent` 是借用的父目录，会话注入 builder 参数但从不删除它。

### 三种 `BuildSource` 的 variant

`V1BinlogBuildSource` 是 `vector<string> files`；`StorageV2BuildSource` 是 `vector<vector<string>> files`（外层是列组，内层是文件）；`ManifestBuildSource` 只有一个 `manifest_path`。variant 让同一个 `BuildSession` 能服务老 binlog、Storage V2 列组与 V3 manifest 三代来源，而读取逻辑按来源分支，不混在一起。

### `BuildOutputSpec` 描述产物去向

它带 `generation`（`V1V2` 或 `V3`）与 `storage_namespace`（默认 Index），V3 还要求 `packed_file_name`。`NormalizeAndValidateRequest` 断言 V3 必须有 packed 文件名、V1/V2 必须没有；向量索引只走 V1/V2（`vector indexes have no V3 persisted format`）。产物形态在构造期就与来源、家族一起校验完，不会到发布时才发现格式不对。

### `BuildFieldSpec` 是 schema 的原生投影

它只有 `field_type`、`element_type`、`nullable`、`element_nullable`、`estimated_missing_row_bytes` 五个字段。注释说 protobuf/默认值解释仍留在 `BuildSession` 里，这一层只保留编排需要的原生类型。`estimated_missing_row_bytes` 直接喂给 `MissingBatchRows` 决定补缺批的行数上限——schema 信息在这里被翻译成内存预算。

### materializer 家族

`BuildInputMaterializer` 是调用方侧所有权的类型擦除：虚接口只有 `InputSpec()`、`Add(batch)`、`TryReserveBuild()` 与 `Build() &&`。标量用 `MakeScalarBuildInputMaterializer`，向量内存用 `VectorBuildMaterializer`，磁盘向量用 `VectorDiskBuildMaterializer`。会话按家族选具体 materializer，但只通过这些虚方法操作它。`TryReserveBuild` 默认 true，标量不预留向量构建容量，向量 materializer 把预留委托给选中的引擎。

### `OpContext` 与 `build_context_`

会话持有 `milvus::OpContext build_context_`，构造时把 `build_id` 从 `file_manager_context_.indexMeta` 取出来。这个上下文被注入 materializer 的参数里，一路传到内核构建调用——它让「这次构建」在日志、trace 与资源记账里有同一个身份。

<figure class="wiki-viz" data-viz="milvus-bs-shards" data-kind="collection-state" data-title="各分片/任务完成状态集合：完成待合并、失败待重试"></figure>

## 怎么实现的

### 第一步：构造会话并归一请求

`BuildSession(request, file_manager_context)` 先 `AdaptBuildField(file_manager_context)` 得到 `field_spec_`，把 `build_id` 写进 `build_context_`，再调 `NormalizeAndValidateRequest`。后者断言 FileManagerContext 有效、参数是 object、`expected_rows >= 0`、`field_id` 与上下文里的 field id 一致、`staging_parent` 非空；再按 generation 校验 packed 文件名；按字段类型做分派校验——向量字段要求 V1/V2、家族是 kVectorMem 或 kVectorDisk、值类型与字段/元素类型一致；ARRAY/JSON 走各自的兼容检查。所有结构性错误在这一步一次拦完。

### 第二步：参数归一与 JSON 路径

对 JSON 字段，`NormalizeJsonPath(params, json_path)` 校验已存在的 `JSON_PATH` 与 `nested_path` 都等于权威路径，然后删掉 `nested_path`、写入规范化的 `JSON_PATH`。`ParseJsonProjectionShape` 解析投影形状，会话断言请求的 `value_type` 与投影一致、flat 投影配 kJsonFlat 家族、有类型的投影用谓词家族。非 JSON 字段则断言 `json_path` 为空。路径别名在入口就被消歧，避免同一份参数里出现两个互相矛盾的字段名。

### 第三步：写入公共参数

`NormalizeAndValidateRequest` 末尾把 `FIELD_ID`、`local_dir`（等于 staging_parent）、`field_type`、`value_type` 写进参数，必要时写 JSON 投影形状。`ValidateOrSetInt64` / `ValidateOrSetString` 的语义是「已有值必须一致、没有就补上」——用户给的参数与会话推导出的身份若冲突，在这里就抛错。参数表在离开构造期时已经自洽。

### 第四步：`LoadData` 只做一次物化

`LoadData` 断言当前是 `Ready`，先把 `state_` 置为 `Failed`（失败默认），再 `materializer_ = Materialize()`，成功后置 `Loaded`。把先失败的策略写在赋值前是刻意的：若 `Materialize` 抛异常，会话就停在 `Failed`，不会留下一个看似可用的半成品。

### 第五步：`Materialize` 按家族造 materializer

`Materialize` 里先看 `req_.family`：向量磁盘造 `VectorDiskBuildMaterializer`，向量内存造 `VectorBuildMaterializer`，其余造标量 materializer。造出来后先 `InputSpec()` 拿输入规格、`ValidateInputSpec(spec)` 校验，再准备可选标量的 side input（`PrepareVectorSideInputPlan`）。磁盘家族若 `spec.use_memory` 为假或 `ReadDenseInput` 失败，就走 `materialize_primary` 流式物化；内存家族同理。所有路径最终都得到一个喂饱了批次、可以 `Build()` 的 materializer。

### 第六步：`ReadDenseInput` 直接从 manifest Alloc/Finish

对 `ManifestBuildSource`，`ReadDenseInput` 调 `ReadFieldDataFromManifestInto(manifest_path, context, expected_rows, allocate_fn)`：回调里 `materializer.AllocateInput()` 让 materializer 自己分配紧凑输入缓冲，读完 `FinishInput(rows)`。这条路径不在中间堆 `FieldDataPtr` 批次，适合向量列的大块连续输入。如果来源不是 manifest 或读取失败，返回 false，由 `materialize_primary` 走通用分批路径。

### 第七步：`materialize_primary` 推导缺失前缀

对 V1 binlog 与磁盘向量，会话先流式读一遍，记录 `decoded_rows`：若等于 `expected_rows` 就结束；否则重建 materializer，先 `add_missing_rows` 补上前缀，再重放源一遍，并断言两次读到的行数一致——行数在两遍之间变了就是 `DataFormatBroken`。对列组/manifest 来源，先把批次攒在 `batches` 里，等前缀长度确定后先补缺、再逐批 `Add`。两种策略的取舍是内存与重读：前者不保留整列但读两遍，后者只读一遍但要暂存批次。

### 第八步：`VisitBuildField` 的并行文件批

V1 分支把文件排序后按 `parallel_degree` 切批，对每批并发 `GetObjectData`，逐个 `future.get()` 并把 `codec->GetFieldData()` 交给 visitor。visitor 返回 `Stop` 就提前停；任何 future 抛异常都先记下、批末重抛。文件读失败不会被当成「缺失行」——它在这一层就失败整个构建。这条纪律和缺失前缀推导配合：只有「文件里根本没有这批行」才补默认/空值，「文件读不出来」永远是错误的。

### 第九步：可选标量 side input

向量构建可能带一个可选标量字段（如 BM25 的_avgdl 之类）。`PrepareVectorSideInputPlan` 断言 `side_inputs.size() == 1`、字段在 `VEC_OPT_FIELDS` 元数据里、类型受支持、`VECTOR_ARRAY` 不支持 side input。`MaterializeVectorScalarInfo` 按主输入的布局物化标量信息，`materializer->SetScalarInfo` 注入。这一步发生在主输入喂完之后、Build 之前，保证标量信息与主列行数对齐。

### 第十步：`TryReserveBuild` 在真正建之前问资源

会话提供 `TryReserveBuild`：`state_` 必须是 `Loaded`，返回 `!materializer_ || materializer_->TryReserveBuild()`。标量 materializer 直接 true；向量 materializer 把请求交给选中的引擎预留资源（例如 HNSW 按形状预留邻接表容量）。注释明确「false 保留已备好的输入以便重试；成功属于 Build」——预留失败不销毁输入，调用方可以稍后再试，不必重新物化。

### 第十一步：`Build` 调一次 typed builder

`Build` 断言 `Loaded`，若 materializer 存在就 `BuildProduct::FromArtifact(std::move(*materializer).Build())`，否则 `SkippedEmpty`；成功后 `materializer_.reset()`、状态转成 Artifact 或 SkippedEmpty。异常分两类：`SegcoreError` 且错误码是 `DataIsEmpty` 转成 SkippedEmpty（空字段合法），其他错误重置 product、置 `Failed` 并重抛；普通异常同样置 Failed 重抛。一次会话只 Build 一次，失败即毒化。

### 第十二步：`Publish` 序列化产物

`Publish` 要求状态是 Artifact 或 SkippedEmpty、product 存在；SkippedEmpty 返回空 stats。V3 产物走 `CreateIndexEntryWriterUnified(packed_file_name, is_index)` 写入，先 `Serialize(*writer)` 再 `Finish()`，用 `GetTotalBytesWritten()` 算大小并断言不溢出，按 namespace 拼出远端路径。V1/V2 走 MemoryFileManager 的 binlog writer 路径。产物写入可以增量上传，`Finish` 完成最终发布；失败时产物仍在，允许再调一次 `Publish`。

### 第十三步：Go 侧 `indexBuildTask` 把会话装进任务壳

`indexBuildTask` 持有 `indexcgowrapper.PreparedIndex`（原生 builder 的句柄）、`CreateJobRequest`、ChunkManager、TaskManager、TimeRecorder 与资源。`PreExecute` 把 `DataIds` 拼成 `DataPaths`（`BuildInsertLogPath`），解析参数、处理可选字段；`LoadData` 里调 `createBuilder`，后者按字段数据大小 `SetDiskIndexBuildParams` 与 `MergeResourceParams`（构建线程数随数据规模调），组装 `BuildIndexInfo`（含 InsertFiles、IndexParams、TypeParams、存储配置等），调 `indexcgowrapper.CreateIndexBuilder`。`Execute` 才真正 `it.index.Build()`；`TryReserveBuild` 转发给原生 builder；`PostExecute` 释放 C 索引对象；`Reset` 在调度器回收槽位前 Delete index。

### 第十四步：调度器并发与逐任务重试

`TaskScheduler` 用 `taskExecution` 记录每个任务的资源预订、槽位、admitted/active 标志。`executeTask` 记录构建开始时间与预估 CPU，调 `Execute(ctx)`，按结果映射 state；`finishTask` 在 `onFinish` 里归还资源，`PreparedTask` 先 `Reset()` 释放原生索引再归还内存槽位，再 `SetStateWithCost` 把最终状态、失败原因、结束时间与耗时一次写进 TaskManager——注释点明这是为了让并发的 QueryTask 不会看到「最终耗时配着旧的中途状态」。任务失败时 `getStateFromError` 分三类：确定性问题（配置错、桶不可达）与输入错误（JsonKeyInvalid、DimNotMatch、参数非法）判 `JobState_JobStateFailed`，不重派；其余判 `JobState_JobStateRetry`。取消（context canceled、Folly cancel）单独报 cancel label。这就是「失败分片单独重建」的真实含义：失败的是整个任务（一个段/一个字段的构建），调度器只重派它，不牵连同时跑的其他任务。

### 第十五步：会话内并行与任务间并发的边界

两层并行不能混为一谈：会话内的 `GetObjectData` 并行只涉及**读文件批**，输入最终仍汇入一个 materializer、一次 Build、一个产物；任务间的并发是调度器把多个 `indexBuildTask` 按资源槽位同时跑，每个任务有独立的会话与产物。会话内读失败会失败整个构建；任务间某个失败只重试那个任务。理解这条边界，才不会在文档里写出「分片各自建索引再合并」这种源码里不存在的机制。

## 一次操作里数据怎么变

看一次给某段某字段建 IVF_FLAT 的完整会话。

**构造**：请求带 family=`kVectorMem`、source=`V1BinlogBuildSource{f1..f12}`、`expected_rows=100000`、value_type=`VECTOR_FLOAT`、字段维度 768。`NormalizeAndValidateRequest` 校验家族/产物形态/字段身份，把 `FIELD_ID`、`local_dir`、`value_type` 写进参数。状态 `Ready`。

**LoadData**：`Materialize` 选 `VectorBuildMaterializer`，`InputSpec()` 给出输入规格，`ReadDenseInput` 因来源不是 manifest 返回 false，走 `materialize_primary`。`VisitBuildField` 把 12 个文件排序，按 `FILE_SLICE_SIZE` 与内存上限算出例如 `parallel_degree=4`，分三批并发 `GetObjectData`。每批解出的 `FieldDataPtr` 累计 `decoded_rows`；若只有 96000 行，说明缺 4000 行前缀：重建 materializer，`add_missing_rows` 按 `MissingBatchRows` 分几批补 4000 行默认值/空值，再重放 12 个文件（断言仍读到 96000 行）。状态转 `Loaded`。

**TryReserveBuild**：向量 materializer 把形状交给引擎预留 IVF 的桶容量，返回 true。输入保留，状态仍是 `Loaded`。

**Build**：`std::move(*materializer).Build()` 调 typed builder，内核训 16 个中心、分桶，产出 Artifact；会话把 product 存好、materializer 释放，状态转 `Artifact`。若内核返回 `DataIsEmpty`，转 `SkippedEmpty`，不产文件。

**Publish**：V1/V2 路径把 Artifact 序列化成 binlog 写回对象存储，`ArtifactStats` 记文件数与字节数。若上传中途失败，product 还在，可再 `Publish` 一次。

**任务层**：DataNode 的 `indexBuildTask` 把这套会话装在 `Execute` 里跑；调度器同时跑别的段任务。若这次任务的内核 Build 因 `InvalidParameter` 失败，`getStateFromError` 判 InputError → `JobState_JobStateFailed`，任务直接失败、不重派；若因临时 I/O 失败，判 `JobState_JobStateRetry`，调度器只重派这一个任务，其他任务继续。

**重试路径**：`JobState_JobStateRetry` 的任务被重新入队时，调度器新建一个 `indexBuildTask`、新建一个会话，从 `PreExecute` 的 `DataIds → DataPaths` 拼装开始重走。上一个任务在 `finishTask` 里已 `Reset()` 并归还槽位，所以重试不会带着旧 builder 的残骸。若重试仍失败且错误仍是暂时性的，会继续重试——但每次都是全新会话，不存在「半途接着建」的状态。

**空字段的短路**：若 `expected_rows = 0`，字段没有可索引的行。`Materialize` 里 `DataIsEmpty` 被转成空 materializer，`Build` 产 `SkippedEmpty`，`Publish` 返回空 stats。整个链路照常走一遍状态机，只是不产生文件——这让调用方不必为「空字段」单独写一条分支。

**并发记账**：任务开始时 `StoreIndexTaskExecutionStart` 写入开始时间与按是否向量索引估算的 CPU 数；结束时 `SetStateWithCost` 把状态、失败原因、结束时间与耗时一次写入。若中间有别的组件查询任务进度，它看到的要么是完整的「进行中 + 开始时间」，要么是完整的「终态 + 耗时」，不会看到两者错配的中间组合。

**资源归还的顺序**：`finishTask` 里 `onFinish` 用 defer 先登记；若是 `PreparedTask`，先 `Reset()` 让原生索引 `Delete()`，再 `debug.FreeOSMemory()`，最后才归还资源槽位。顺序反过来会出现「槽位已分给别人、旧索引还占着内存」的超额占用——这条顺序是调度器内存预算成立的前提。

## 关键取舍

**一次性会话 vs 可重试会话。** 会话失败即毒化，重试靠新建会话。收益是状态简单、不变量少；代价是重试要重新物化输入（尤其是流式路径要重读一遍文件）。

**流式两遍 vs 暂存一遍。** 磁盘向量与 V1 binlog 用流式两遍，省内存但读两次；列组与 manifest 暂存批次读一遍，但要占内存。会话按来源与家族选策略，不搞一刀切。

**并行读文件 vs 单产物。** 文件批并行下载解码，但输入汇入单一 materializer、一次 Build、一个产物。收益是不用写产物合并器；代价是单次 Build 的资源需求随总行数增长，所以有 `TryReserveBuild` 这道资源闸。

**缺失前缀推导 vs 元数据直读。** 前缀由 `expected_rows - decoded_rows` 推导，不直接信请求里的字段写入元信息。收益是与具体来源格式解耦；代价是必须两遍读或暂存批次来确认行数，且两遍行数必须一致。

**空结果一等公民。** `SkippedEmpty` 让空字段构建合法发布；收益是不用异常表示空；代价是每个调用点都要处理这个分支。

**任务级重试 vs 分片级重试。** 调度器按任务（段/字段）重试，不做任务内的分片级重试。收益是调度简单、失败隔离清晰；代价是一个超大段的任务失败要整段重做，不能只重做某几个文件批。

**状态与耗时原子写入。** `SetStateWithCost` 在一个临界区里写状态与耗时；收益是查询者看不到错配；代价是 TaskManager 的接口要为此专门提供一个合并方法。

## 边界与常见误解

**误解一：BuildSession 把大索引按分片各建一份再合并。** 源码里没有产物合并器。一次会话 = 一次 Build = 一个 `BuildProduct`。并行发生在文件读取批与任务调度层，不在产物层。

**误解二：并行读文件失败可以当成缺失行补默认。** 不行。`GetObjectData` 的 future 抛异常会在批末重抛、失败整个构建；只有文件里确实没有那些行（两遍读到的行数少于 expected）才补前缀。读不出来永远是错误的。

**误解三：失败后可以在同一会话上再 Build 一次。** 不行。`Build` 失败把 `state_` 置 `Failed`，后续动作断言前置状态会直接抛。重试要新建会话。

**误解四：`TryReserveBuild` 返回 false 就白做了输入。** 不会。false 只表示这次预留未成功，已备好的输入保留在 `Loaded` 状态，调用方可稍后重试预留或走 Build。

**误解五：所有索引产物都走 V3 打包文件。** 向量索引明确只走 V1/V2（`vector indexes have no V3 persisted format`）；V3 的 `packed_file_name` 是给标量等可打包产物用的。

**误解六：任务失败一律重试。** 不是。`getStateFromError` 把确定性问题与输入错误判 Failed 不重派，只有暂时性错误判 Retry。取消走单独的 cancel 标签。

**误解七：`Reset` 只是清内存指针。** 不只是。`indexBuildTask.Reset` 先 `Delete()` 原生索引对象，调度器在归还内存槽位前调用它，避免原生索引还持有内存时槽位已被别人占用。

**误解八：可选标量 side input 可以有多个。** 不支持。`PrepareVectorSideInputPlan` 断言恰好一个，且 `VECTOR_ARRAY` 不支持 side input；多了就抛 `Unsupported`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/core/src/indexbuilder/BuildSession.h` | `BuildSession` / `State` / `BuildProduct` | 会话状态机、请求结构与结果二选一 |
| `internal/core/src/indexbuilder/BuildSession.cpp` | `VisitBuildField` / `GetObjectData` / `materialize_primary` | 文件批并行读取、缺失前缀推导与物化 |
| `internal/core/src/indexbuilder/BuildInputMaterializer.h` | `BuildInputMaterializer` / `TryReserveBuild` | 输入物化的类型擦除与预留接口 |
| `internal/datanode/index/task_index.go` | `indexBuildTask` / `createBuilder` / `Execute` | Go 侧任务壳、builder 创建与执行 |
| `internal/datanode/index/scheduler.go` | `getStateFromError` / `finishTask` | 任务重试判定、资源归还与状态写入 |

## 参考

- [Milvus 源码：BuildSession.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/indexbuilder/BuildSession.cpp)：物化、并行读取、缺失前缀与发布的实现。
- [Milvus 源码：task_index.go](https://github.com/milvus-io/milvus/blob/master/internal/datanode/index/task_index.go)：DataNode 侧索引构建任务的生命周期。
- [Milvus 文档：索引构建](https://milvus.io/docs/index-explained.md)：用户侧建索引的流程说明。

## 与主核 / AI 的关系

主核（`engine/db/`）若要给大批量数据建索引，这套会话提供五条可借鉴经验：

1. **状态机收口一次性生命周期。** 用显式 `State` 把「一次会话只能走一条路」写成可检查的约束，失败即毒化，重试靠新对象，避免半成品状态被误用。
2. **缺失数据用行数差推导并双向校验。** 用 `expected_rows - decoded` 补前缀，同时拒绝解码过多行；读失败与读不足严格区分，前者失败、后者才补。
3. **并行限制在读，不在写。** 输入文件批并发读取，产物仍单点生成；避免引入产物合并器这类复杂机制，用资源预留闸控制单次 Build 的规模。
4. **空结果一等公民。** 用显式结果类型表达「没有产物」，让所有调用点统一处理，不用异常或空指针。
5. **失败按可重试性分类到调度层。** 确定性错误判死、暂时错误重试，任务级隔离；重试只重派失败任务，不牵连并发的其他任务。
