---
project: milvus
feature: segment-writer
title: SegmentWriter：压缩输出的段写出器与切段边界
page_type: feature
schema_version: 2
refs:
  - path: internal/datanode/compactor/segment_writer.go
    symbols: [MultiSegmentWriter, SegmentWriter, NewMultiSegmentWriter, rotateWriterOrGrowCurrent, closeWriter, GetCompactionSegments, compactionAlloactor, errCompactionSegmentIDsExhausted, SetSegmentMaxRows, writeSlice, Write, Flush, Close]
  - path: internal/datanode/compactor/compactor_common.go
    symbols: [serializeWrite, newCompactionSegmentRecordReaderWithFields]
  - path: internal/datanode/compactor/mix_compactor.go
    symbols: [writeSegment, mixCompactionTask]
  - path: internal/datanode/compactor/merge_sort.go
    symbols: [mergeSortMultipleSegments]
  - path: internal/datanode/compactor/stats.go
    symbols: [buildCompactionOutputStats]
  - path: internal/storage/stats.go
    symbols: [PrimaryKeyStats]
---

# SegmentWriter：压缩输出的段写出器与切段边界

## 先讲个场景

压缩任务把几个旧段的记录读出来、过滤掉删除与过期行，最后要把结果写成新段。这件事看着简单——"把行写进文件"——但落地时有三个绕不开的问题。第一，一个压缩计划的输出未必只有一个段：输入总量可能超过目标段大小，写满就得切下一段，而切段必须发生在行边界上，不能把一个 Arrow Record 批次拦腰截断。第二，切段要分配新的段 ID 与日志 ID，这些 ID 是计划阶段预分配的、有预算上限，预算耗尽时不能让整任务失败，而要让当前段继续写完。第三，写完之后要把每个输出段的 binlog 路径、统计日志、manifest、行数与体积打包成 `CompactionSegment` 描述，交给上游登记，旧段才能在确认新段可用后退役。

`segment_writer.go` 用两个类型回答这套问题。一个是 `MultiSegmentWriter`（当前主线），它持有一个底层 `BinlogValueWriter`，按字节目标与行数上限切段；另一个是标记了 `deprecated` 的单段 `SegmentWriter`，它被 `index` 的统计任务等旧路径仍在调用。这一页以 `MultiSegmentWriter` 为主，同时把 `SegmentWriter` 的单段语义单独讲清楚，避免把两套 writer 的字段混在一起。

这里要纠正清单的一处措辞：写出器**不做**"登记新段后旧段下线"这件事，它只产出 `[]*datapb.CompactionSegment` 结果描述；段的注册、可见性切换与旧段回收发生在 `datacoord` 侧（执行器与任务调度那两页已覆盖）。写出器能承诺的只是"结果描述里的数字自洽"——行数、体积、日志路径、manifest 都来自它自己跟踪的计数器，不会在交接时被重算成另一个值。

## 一句话职责

`MultiSegmentWriter` 在压缩写入路径上把一路 `storage.Record` / `storage.Value` 切成若干个不超过目标大小与行数上限的输出段：写前调 `rotateWriterOrGrowCurrent` 判断是否切段，`writeSlice` 在行边界上拆批，`closeWriter` 把当前段的 binlog、统计、manifest 与体积打包成一个 `CompactionSegment` 追加进 `res`，最后 `GetCompactionSegments` 把整批结果交还调用方。

## 机制是什么

### 它解决什么

**第一，把"切段"变成 writer 内部的一次状态推进。** 调用方只管往 `Write` 里灌 Record，不必知道输出会被切成几段。`Write` 每处理一批前先调 `rotateWriterOrGrowCurrent`：当前 writer 为空时新建；体积达到 `segmentSize` 或行数达到 `segmentMaxRows` 时先关旧段再开新段；两者都未满时原样返回。切段因此对上层完全透明——`mergeSortMultipleSegments` 与 `mixCompactionTask.writeSegment` 用同一套 writer，不需要各自实现分段逻辑。

**第二，把切段边界钉在行上。** 一个 Arrow `Record` 可能含几十万行，若按字节切到批次中间，输出段的最后一行就会被截断。`Write` 在 `segmentMaxRows > 0` 时算 `room = segmentMaxRows - currentRows`，当本批剩余行数超过 room 时把 `end` 收到 `start + room`，由 `writeSlice` 用 `RecordBuilder.Append(r, start, end)` 造出一个恰好到上限的切片写出。于是每段的行数是精确的，不会"多写一批才切"。

**第三，把预算耗尽变成降级而不是失败。** 切段需要的段 ID 来自 `compactionAlloactor`，它在预分配 ID 用尽时置 `segmentIDBudgetExhausted` 标记。`rotateWriterOrGrowCurrent` 一旦看到这个标记就直接返回 nil，让当前段继续接收后续所有行；分配失败时若错误是 `errCompactionSegmentIDsExhausted` 则不向上抛，只记一条 Warn。这意味着"输出段可能比目标大"，但任务能完成——对后台压缩来说，完成比精确切段更重要。

### 它不解决什么

- **不注册段、不删旧段。** 它只产出 `CompactionSegment` 描述，后续登记与回收在 `datacoord`。
- **不做删除过滤。** 删除与 TTL 过滤在 `storage.Sort` 的 predicate / `EntityFilter.Filtered` 阶段完成（由 `mergeSortMultipleSegments` 与 `sortCompactionTask` 接入），writer 只看过滤后的行。
- **不并发安全。** 类型注释明写 `Not concurrent safe`，所有字段（writer、currentSegmentID、currentRows、res）都由调用方串行推进。
- **不重算统计。** `closeWriter` 里 `Stats` 由 `buildCompactionOutputStats` 直接聚合本次写出的日志与行数，接收方拷到 `SegmentInfo.Stats` 后不再重算；V3 manifest 内嵌统计的场景也靠 writer 自己跟踪的计数器。
- **单段 `SegmentWriter` 不切段。** 它写死一个 `segmentID`，`IsFull` 只回答"是否超过 `maxBinlogSize`"，真正切段得靠调用方重建 writer。

### 上下游是谁

- **上游**：`mixCompactionTask.mergeSplit` 用 `NewMultiSegmentWriter` 建 writer，逐段调 `writeSegment` 灌入过滤后的记录；`mergeSortMultipleSegments` 与 `bump_schema_version_compactor` 也走同一 writer；`sortCompactionTask` 用 `storage.NewBinlogRecordWriter` 直接写单段，不经过多段 writer。
- **下游**：`CompactionSegment` 结果进入 `lineage.finish(res)` 做文本大小血缘结算，再由 `datacoord` 落任务结果、注册新段。
- **邻居**：`SegmentWriter`（单段）服务于 `index/task_stats.go` 的 `serializeWrite`；两者共用 `newBinlogWriter` 与 `storage.NewBinlogSerializeWriter` 这条底层写盘链。

<figure class="wiki-viz" data-viz="milvus-segment-writer-write-return" data-kind="sequence-diagram" data-title="从 Write 到切段到产出结果描述的往返"></figure>

## 数据结构长什么样

### MultiSegmentWriter：三段状态

字段可以分成三组。**资源组**：`ctx`、`binlogIO`（负责 `Upload`）、`allocator *compactionAlloactor`、`params compaction.Params`、`rwOption`。**切段组**：`writer *storage.BinlogValueWriter`、`currentSegmentID`、`currentRows`、`segmentSize`（目标字节数）、`segmentMaxRows`（行数上限）、`maxRows`（Bloom Filter 用）、`binLogMaxSize`。**结果组**：`res []*datapb.CompactionSegment`、`storageVersion`、`schema`、`partitionID`、`collectionID`、`channel`、`batchSize`。

`segmentSize` 的注释很关键：它"might be changed dynamically"，所以以"创建压缩计划时确定的目标值"为准；writer 拿的是计划快照，不会随 paramtable 刷新而漂移。`segmentMaxRows` 与 `currentRows` 是后加的一维：段按字节计量，但窄行的段可能攒到几千万行，标量索引构建与加载期删除回放都随行数增长，所以计划同时下发行数上限，writer 与 planner 用同一套口径判断"输出满了没有"。

### compactionAlloactor：预分配 ID 的账本

`compactionAlloactor` 持有两个 `allocator.Interface`：`segmentAlloc` 发段 ID，`logIDAlloc` 交给底层 writer 发日志 ID；第三个字段 `segmentIDBudgetExhausted` 是预算耗尽的闸门。`allocSegmentID` 先查闸门，再 `AllocOne`；`markSegmentIDBudgetExhausted` 只置位，不回收。哨兵错误 `errCompactionSegmentIDsExhausted` 用 `errors.New` 定义，`rotateWriter` 在 `allocator.IsIDExhausted(err)` 时用 `errors.Mark` 打上它，让上层能用 `errors.Is` 区分"预算耗尽"与"真错误"。

### closeWriter 产出的结果描述

`closeWriter` 先把 `w.writer` 置 nil（防止重复关），再取 `GetLogs()`、`GetRowNum()`、`GetWrittenUncompressed()`，用 `storage.SortFieldBinlogs` 把字段 binlog 按 FieldID 排序，最后组装 `datapb.CompactionSegment`。字段来源可以逐项对照：

| 结果字段 | 来源 | 备注 |
|---|---|---|
| `SegmentID` | `w.currentSegmentID` | 切段时由 `allocSegmentID` 分配 |
| `InsertLogs` | `writer.GetLogs()` 的 fieldBinlogs | 经 `SortFieldBinlogs` 排序 |
| `Field2StatslogPaths` | `GetLogs()` 的 statsLog | 单条包成切片 |
| `NumOfRows` | `writer.GetRowNum()` | writer 自己累计 |
| `Bm25Logs` | `lo.Values(bm25Logs)` | 按 FieldID 展开 |
| `Manifest` | `GetLogs()` 的 manifest | V3 路径为 manifest 路径 |
| `ExpirQuantiles` | `GetLogs()` 的过期分位数 | 用于 TTL 统计 |
| `Stats` | `buildCompactionOutputStats(...)` | 本段的聚合体积，接收方不重算 |
| `StorageVersion` / `Channel` | writer 字段 | 计划快照 |

### 单段 SegmentWriter：另一套字段

`SegmentWriter` 持有 `writer *storage.BinlogSerializeWriter`、`closers []func() (*storage.Blob, error)`（每个字段 writer 的 `Finalize`）、`tsFrom` / `tsTo`（时间戳范围）、`pkstats *storage.PrimaryKeyStats`、`bm25Stats`、`rowCount` 与 `syncedSize` 两个原子计数器，以及 `segmentID` / `partitionID` / `collectionID` / `sch` / `batchSize` / `maxBinlogSize`。`tsFrom` 初值是 `math.MaxUint64`、`tsTo` 是 0，`WriteRecord` / `Write` 每写一行就收窄这个区间；`Finish` 把 `pkstats` 序列化成 blob，`GetTimeRange` 把区间包成 `writebuffer.TimeRange`，`SerializeYield` 则 Flush + Close + 逐个调 closers 取出字段 blob，然后 `clear()` 重建 writer 并把已写字节累加进 `syncedSize`——这是它复用同一个对象连续产出的方式。

### 单段 writer 的"满/空"判定族

`SegmentWriter` 把体积判定拆成五个小方法，语义各不相同：`IsFull` 用 writer 跟踪的未压缩写入量与 `maxBinlogSize` 比较；`FlushAndIsFull` 先 Flush 再比较，避免缓冲里的字节被漏算；`IsFullWithBinlogMaxSize(binLogMaxSize)` 允许调用方临时传入另一个上限，不依赖构造时的 `paramtable` 快照；`IsEmpty` 与 `FlushAndIsEmpty` 同理，判断是否一个字节都没写。这一族方法服务于 `index/task_stats.go` 的统计任务——它要靠它们决定何时把当前段切出去、何时跳过空段，所以"先 Flush 再判"的版本与"直接判"的版本必须同时存在：调用方可能刚写完值还没刷成 Record，此时直接判会低估体积。

### BM25 统计的序列化

`GetBm25Stats()` 返回内部的 `map[int64]*storage.BM25Stats`，`GetBm25StatsBlob()` 则把每个 FieldID 的统计调 `Serialize()` 转成 `*storage.Blob`，blob 的 `Key` 是 FieldID 的十进制字符串，`RowNum` 取 `stats.NumRow()`，`MemorySize` 是序列化后的 `len(bytes)`。任何一个字段序列化失败就立刻返回 nil 与错误，不会留下半组成的 map。这条路径与多段 writer 的 `closeWriter` 里 `bm25Logs` 的处理同源：两者都要把 BM25 稀疏向量的词频统计落盘，供全文检索加载时重建倒排信息。区别只在归属——多段 writer 把日志路径填进 `CompactionSegment.Bm25Logs`，单段 writer 把 blob 交给统计任务自己写。

### 两个体积计数器的分工

单段 writer 同时维护 `rowCount`（原子，写入行数）与 `syncedSize`（原子，已提交批次的累计字节）。`GetTotalSize()` 返回 `syncedSize.Load() + writer.GetWrittenUncompressed()`，即"已封批字节 + 当前 writer 未封批字节"；`WrittenMemorySize()` 只返回后者。每次 `SerializeYield` 结束都会 `clear()`：先把当前 writer 的写入量加进 `syncedSize`，再重建 writer、把 `tsFrom` 复位为 `math.MaxUint64`、`tsTo` 复位为 0。于是下一批的时间区间不会被上一批的最小/最大时间戳污染——这是复用同一个对象连续产出时最容易漏掉的一步。

<figure class="wiki-viz" data-viz="milvus-segment-writer-field-switch" data-kind="state-diff" data-title="切段瞬间 writer 内部字段的变化"></figure>

## 怎么实现的

### 第一步：NewMultiSegmentWriter 只做快照，不建底层 writer

构造函数把 `ctx`、`binlogIO`、`allocator`、目标大小、Schema、分区/集合 ID、channel、batchSize、`params.BinLogMaxSize`、`params.StorageVersion` 逐个存进结构，`res` 初始化为空切片。`rwOption` 如果调用方没给就置成空切片——这是为了后面 `rotateWriter` 能直接 append `WithUploader` 与 `WithVersion`，不必判空。此时 `writer` 是 nil，第一个 Record 进来时才由 `rotateWriterOrGrowCurrent` 触发 `rotateWriter`。

### 第二步：rotateWriter 是"分配 → 关旧 → 开新"三步

`rotateWriter` 先 `allocSegmentID`；分配失败若是 ID 耗尽错误，用 `errors.Mark` 包装成哨兵返回，否则原样返回。拿到新 ID 后先 `closeWriter()` 把旧段收尾，然后把 `WithUploader`（回调 `binlogIO.Upload`）、`WithVersion` 追加进 `rwOption`，调 `storage.NewBinlogRecordWriter` 以新 segmentID 建 writer，最后把 `currentSegmentID` 换成新 ID、`currentRows` 归零、`writer` 换成新的 `BinlogValueWriter`。顺序不可调换：先分配再关旧，是为了失败时不破坏当前可写段；先关旧再开新，是为了让两个段的日志 ID 不重叠。

### 第三步：rotateWriterOrGrowCurrent 的四条分支

第一支：`writer == nil`，直接 `rotateWriter`。第二支：预算已耗尽，返回 nil（降级的最外层短路）。第三支：算 `sizeFull = writtenUncompressed >= segmentSize` 与 `rowsFull = segmentMaxRows > 0 && currentRows >= segmentMaxRows`，两者都不满就返回 nil。第四支：调 `rotateWriter`，若返回的是 `errCompactionSegmentIDsExhausted`，标记预算耗尽、记一条 Warn（带 collectionID、partitionID、channel、当前段 ID、当前字节、目标大小），然后返回 nil；其他错误原样上抛。注意降级后的段会继续写到一个"已满"的 writer 上，日志里 `currentSize` 与 `expectedSegmentSize` 同时出现，正是为了让人能事后看出这个段超了目标。

### 第四步：Write 的行边界拆分

`Write(r)` 用 `for start := 0; ;` 循环。每轮先 `rotateWriterOrGrowCurrent`；再取 `end = r.Len()`，若行数上限生效且本批剩余行数超过 room，把 `end` 收到 `start + int(room)`。当 `start == 0 && end == r.Len()`（整批不需要拆）时直接 `w.writer.Write(r)`；否则走 `writeSlice`：`RecordBuilder.Append(r, start, end)` → `Build` → `writer.Write(slice)`，两次 `defer Release` 保证临时 Record 归还。写完 `currentRows += end - start`；`end >= r.Len()` 时返回，否则 `start = end` 进入下一轮。这里 `room` 不会为非正数：只有预算耗尽时才会让当前段吞下剩余全部行，而那时 `segmentMaxRows > 0 && room > 0` 的拆分条件不成立。

### 第五步：WriteValue 与 Flush 的边界

`WriteValue(v)` 走另一条路：先切段判断，再 `writer.WriteValue(v)`，`currentRows++`。它不做行边界拆分——一次只写一个值。`Flush` 把底层序列化缓冲刷成 Record 写进 binlog，但注释强调"记录不是立刻写到 binlog，而是缓冲满或 writer 关闭时才写"，所以调用方要在记录迭代前调它，避免底层 Record 被释放。`FlushChunk` 在 Flush 之后再调 `writer.FlushChunk()`，把已攒的记录成批提交。`Close` 只在 writer 非空时调 `closeWriter`，因此重复 Close 是安全的空操作。

### 第六步：closeWriter 把内存状态变成结果描述

`closeWriter` 先取局部 `writer := w.writer; w.writer = nil`，再调 `writer.Close()`；任何后续失败都不会让这个 writer 被关两次。`GetLogs` 一次返回五样东西：字段 binlog、stats log、bm25 logs、manifest、过期分位数。字段 binlog 经 `SortFieldBinlogs` 排序后写进 `InsertLogs`；`buildCompactionOutputStats` 拿排序后的日志、writer 的 `BinlogRecordWriter` 与行数生成 `Stats`。`w.res = append(w.res, result)` 之后记一条 Info 日志，字段里有 totalRows、totalSize、expected segment size 与 storageVersion。这段日志是排障切段异常的主要入口：totalSize 明显大于 expected 时，回去看是否有预算耗尽的 Warn。

### 第七步：预算耗尽为什么是降级而非失败

预分配段 ID 的数量在计划阶段由输入大小估算，实际写出可能因删除过滤、行边界拆分而多切段，估算不足就可能耗尽。若此时直接失败，一个已经写完大半的压缩任务会全部重做。writer 的选择是：把 `segmentIDBudgetExhausted` 置位，后续所有切段尝试都被短路，最后哪怕输出段超过目标也照常产出结果。代价是"目标段大小"这条承诺被打破，代价由后续的加载与索引构建承担；收益是任务完成。这是后台压缩典型的"可用性优先于精确性"取舍。

### 第八步：SetSegmentMaxRows 为什么单独给一个 setter

`segmentMaxRows` 不在构造函数里，而由 `SetSegmentMaxRows(max)` 设置，实现是 `w.segmentMaxRows = max(maxRows, 0)`。原因是行数上限来自压缩计划，而 `NewMultiSegmentWriter` 的调用方并不总是同一个计划类型：mix 压缩的 `mergeSplit` 拿到 `t.plan.GetMaxSegmentRows()` 后显式调用它，其他路径可以不调，于是 `segmentMaxRows` 保持 0、只按字节切段。这个 setter 让"按行数切"成为可选能力，而不是所有路径都必须传的一个参数。

### 第九步：单段 SegmentWriter 的写入与收尾

`WriteRecord(r)` 逐行遍历：先按 `common.TimeStampField` 收窄 `tsFrom`/`tsTo`，再按 `pkstats.PkType` 断言主键列（`Int64` 用 `*array.Int64`、`VarChar` 用 `*array.String`），调 `pkstats.Update(pk)`；BM25 字段按 FieldID 取 `*array.Binary`、逐行 `AppendBytes`；最后 `rowCount.Inc()`，整批交给 `writer.Write(r)`。`Write(v)` 是逐值版本，更新同一组统计。`Finish()` 先 Flush，再用 `NewInsertCodecWithSchema` 调 `SerializePkStats(pkstats, GetRowNum())` 产出主键统计 blob。`SerializeYield()` 是完整收尾：Flush + Close + 逐个 closers 取 blob，包成 `[]*storage.Blob` 与 `TimeRange` 返回，然后 `clear()` 把已写字节累加进 `syncedSize`、重建 writer、把时间戳区间复位——同一个对象因此可以连续产出多批。

### 第十步：体积口径的统一

多段写入器有两个体积读数：`GetWrittenUncompressed()` 是底层 writer 跟踪的未压缩写入量，`GetBufferUncompressed()` 是尚未刷出的缓冲量；单段 `SegmentWriter` 的 `WrittenMemorySize()`、`GetTotalSize()`（`syncedSize + 当前 writer 写入量`）是同类口径。切段判断用的是未压缩写入量而不是对象存储上的实际字节数，因为压缩率随数据变化，只有未压缩量才能与计划阶段的目标大小对齐。`Stats` 字段也用这个口径，注释明确它在 V2（数组 emitting writer）与 V3（manifest 内嵌统计）两种格式下都有效——这正是"接收方不重算"的前提。

<figure class="wiki-viz" data-viz="milvus-segment-writer-space" data-kind="space-scale" data-title="输出段体积与输入段总和的对比"></figure>

## 一次操作里数据怎么变

看一个最小实例：目标段大小 100 MB、行数上限 1000、输入三批 Record（400、700、300 行），其中第二批含 50 行被过滤掉的删除行（过滤已在 writer 之前完成，writer 只见 650 行）。

| 步 | 动作 | writer 状态 | res 内容 |
|---|---|---|---|
| 0 | `NewMultiSegmentWriter` | `writer=nil`, `currentRows=0` | 空 |
| 1 | `SetSegmentMaxRows(1000)` | `segmentMaxRows=1000` | 空 |
| 2 | `Write(400 行)` → 切段判断 | 新建段 A，`currentRows=0` | 空 |
| 3 | 写 400 行 | A，`currentRows=400` | 空 |
| 4 | `Write(650 行)` → room=600 | 用 `writeSlice` 切 600 行进 A | 空 |
| 5 | 同一次 Write 的后 50 行 | 切段：关 A、开 B，`currentRows=50` | A（1000 行） |
| 6 | `Write(300 行)` | B，`currentRows=350` | A |
| 7 | `Close()` | `writer=nil` | A + B |

第 5 步是最容易被算错的地方：`room = 1000 - 400 = 600`，第二批 650 行里前 600 行进 A 后 A 恰好 1000 行；随后循环再起一轮，`rotateWriterOrGrowCurrent` 看到 `currentRows >= segmentMaxRows` 才切段，余下 50 行进 B。writer 的切段判断在每轮写之前，不在写之后，所以"写完刚好满"不会立刻切，而是等下一批（或 Close）才收尾。若此后没有下一批，`Close` 会把 B 正常收尾——不会留下一个"满而未关"的段。

再看体积口径：假设 A 写满 1000 行时未压缩写入量是 98 MB，未达 100 MB 目标，切段完全由行数上限触发；B 的 350 行只有 34 MB，Close 时照样产出 `CompactionSegment`，不会因为它小就丢掉。若计划阶段只给了字节目标而没给行数上限，A 会继续吃下后续行直到 100 MB，切段点就会落在一个 Record 批次的内部边界上——这正是 `writeSlice` 存在的理由：字节上限触发切段时，它同样按行边界拆批，只是这个例子里没走到。

最后看预算耗尽。假设计划只预分配了两个段 ID，而数据需要三段：前两次 `rotateWriter` 正常拿到 A、B；第三次 `allocSegmentID` 返回耗尽错误，`rotateWriterOrGrowCurrent` 标记预算耗尽并记 Warn，C 的内容继续写进 B。最终 `res` 只有两段，B 的体积超过目标。上游拿到的是一个"段数比预期少、单段偏大"的结果，但没有失败；从日志里的 `currentSize` 与 `expectedSegmentSize` 能反推出这次降级。这是 writer 在"精确切段"与"任务完成"之间做的明确选择。

把第 5 步再拆细一层。`writeSlice` 并不是把原始 Arrow 列直接切片写出，而是用 `NewRecordBuilder(w.schema)` 造一个目标 Schema 的构建器，调 `rb.Append(r, start, end)` 把 `[start, end)` 行复制进去，`Build()` 出一个新 Record 再交给底层 writer。两次 `defer Release()`（构建器与临时 Record）保证临时内存及时归还。这个复制在窄行大批次里是实打实的开销，但它换来两个不变量：输出段的边界严格落在行上，且临时 Record 的列布局与新段 Schema 一致。若没有这一步，`RecordBuilder.Append` 的按行追加会在底层 writer 里重复发生，既慢又可能把字段投影搞乱。

还有一个容易被忽略的细节：`currentRows` 跨切段归零，但 `res` 只增不减。写完 A 后切到 B 时，`currentRows` 从 1000 变 0，而 `res` 已经装进 A 的描述；后续 B 的 50 行与 300 行只会加进 `currentRows`，不会回头改 A 的 `NumOfRows`。`closeWriter` 在关 B 时取的是 `writer.GetRowNum()`（底层 writer 自己数的行数），而不是 `w.currentRows`——两者在这一路恰好一致，但来源不同。若某条路径绕过 `Write` 直接操作底层 writer，`currentRows` 会与 `GetRowNum()` 脱节，切段判断就可能失准。这是这条写入路径的一个隐含契约：所有写入必须经过 `MultiSegmentWriter.Write` / `WriteValue`，不能绕过。

从结果描述的角度再看一遍：A 的描述里 `InsertLogs` 是按 FieldID 排序后的路径列表，`Stats` 是把这些路径与行数喂给 `buildCompactionOutputStats` 算出的聚合体积，`NumOfRows` 是 1000，`StorageVersion` 来自计划快照。B 的描述结构相同，只是 `NumOfRows` 是 350。两个描述会被 `lineage.finish(res)` 拿去做文本大小血缘结算，再随任务结果交给 `datacoord`。writer 结束时 `res` 里有几项，`datacoord` 就会看到几个新段——这个数量完全由切段逻辑决定。

## 关键取舍

**源码事实：** `Write` 在每轮写之前调 `rotateWriterOrGrowCurrent`，所以"写满"不会当场切段；`SetSegmentMaxRows` 用 `max(maxRows, 0)` 钳位，0 表示只按字节切；预算耗尽时 writer 降级为继续写当前段，只记 Warn；`closeWriter` 先把 `w.writer` 置 nil 再 Close，结果里的 `Stats` 由 `buildCompactionOutputStats` 生成且接收方不重算；单段 `SegmentWriter` 已标记 deprecated，但仍在 `index/task_stats.go` 的写入路径里使用。

**架构推论：**

- 把切段判断放在 writer 内部，压缩任务只需要单一写入口；代价是 writer 同时持有 ID 分配、切段、统计三种职责，字段多、状态转换要顺序正确。
- 行边界拆分保证段行数精确，代价是窄行大批次要多一次 `RecordBuilder.Append` 拷贝。
- ID 预算耗尽降级为"大段"，把可用性放在精确性前面；代价是后续加载与索引构建要承受偏大的段。
- 统计只算一次、接收方拷用，避免 V2/V3 两种格式下重复计算口径不一致；代价是结果描述里的数字完全依赖 writer 自跟踪，writer 计数错了没有第二道校验。

## 边界与常见误解

- **误解一：writer 会注册新段并删除旧段。** 不会。它只返回 `[]*CompactionSegment` 描述；登记与退役在 `datacoord` 侧。
- **误解二：写满目标大小会立即切段。** 不会。判断在每轮 `Write` 开头，写满后要等下一批或 Close 才收尾。
- **误解三：`segmentMaxRows=0` 表示不写行。** 相反，它表示不按行数切段，只看字节目标。
- **误解四：段 ID 耗尽会让压缩任务失败。** 不会。writer 标记预算耗尽、记 Warn、继续写当前段，输出可能是偏大的段。
- **误解五：`GetWrittenUncompressed()` 是对象存储上的实际字节数。** 不是。它是未压缩写入量，用来和计划阶段的目标大小对齐。
- **误解六：`SegmentWriter` 与 `MultiSegmentWriter` 是同一个类的两个名字。** 不是。前者是 deprecated 的单段 writer（带 closers、pkstats、时间区间），后者是当前主线的多段 writer，字段与切段语义都不同。
- **误解七：重复调 `Close()` 会关两次底层 writer。** 不会。`closeWriter` 先把 `w.writer` 置 nil，`Close` 只在非空时调用。
- **误解八：`Flush()` 等于把数据提交到 binlog。** 它只把值缓冲刷成 Record；真正落盘在缓冲满或 writer 关闭时，注释要求在迭代 Record 之前调用。
- **误解九：`currentRows` 就是结果里的 `NumOfRows`。** 不是。`NumOfRows` 取自底层 `writer.GetRowNum()`；`currentRows` 只是本 writer 用来判断行数上限的计数器，切段时归零。两者正常路径下相等，但不是同一个变量。
- **误解十：`closeWriter` 关段失败会留下一个已关的 writer。** 不会。它先把 `w.writer` 置 nil 再调 `Close()`；底层 Close 失败时 writer 引用已经被清掉，不会二次关闭，但结果描述也不会追加进 `res`。
- **误解十一：`rwOption` 每次切段都从零开始。** 不是。`rotateWriter` 每切一次就往 `w.rwOption` 追加一组 `WithUploader` / `WithVersion`；这是有意的累积，同一组选项被重复传入底层 writer，不会互相覆盖，但长任务里这个切片会随切段次数增长。
- **误解十二：结果描述里的 `Stats` 由 `datacoord` 重算。** 不。源码注释明确接收方把 `Stats` 原样拷到 `SegmentInfo.Stats`，不重算；V3 manifest 内嵌统计的 writer 靠自己跟踪的计数器填这个字段，重算反而会把它清成零。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/datanode/compactor/segment_writer.go` | `MultiSegmentWriter` / `NewMultiSegmentWriter` | 多段写入器的构造与状态 |
| `internal/datanode/compactor/segment_writer.go` | `rotateWriterOrGrowCurrent` / `rotateWriter` | 切段判断与"分配-关旧-开新" |
| `internal/datanode/compactor/segment_writer.go` | `Write` / `writeSlice` | 行边界拆分与记录写入 |
| `internal/datanode/compactor/segment_writer.go` | `closeWriter` / `GetCompactionSegments` | 结果描述组装与交付 |
| `internal/datanode/compactor/segment_writer.go` | `compactionAlloactor` / `errCompactionSegmentIDsExhausted` | 预分配 ID 预算与耗尽降级 |
| `internal/datanode/compactor/stats.go` | `buildCompactionOutputStats` | 输出段的聚合体积 |
| `internal/storage/stats.go` | `PrimaryKeyStats` | 单段 writer 累计的主键统计 |
| `internal/datanode/compactor/mix_compactor.go` | `writeSegment` | mix 压缩的写入调用点 |

## 参考

- [Milvus segment_writer.go 源码](https://github.com/milvus-io/milvus/blob/master/internal/datanode/compactor/segment_writer.go)
- [Milvus compaction 文档](https://milvus.io/docs/compaction.md)
- [Milvus 源码仓库](https://github.com/milvus-io/milvus)

## 与主核 / AI 的关系

段写出器回答的是"后台重写如何把结果交付给前台可见性"这个问题。主核 `engine/db/` 的 VACUUM 也把新版本写进新文件、提交后再回收旧文件，但主核把提交点放在事务与 catalog 里；Milvus 的 writer 只负责产出结果描述，把可见性与回收交给 `datacoord`，于是 writer 可以在不知道全局状态的情况下被多种压缩任务复用。

对 agent 工程有三条可搬用的经验：其一，把"切分边界"封装在被调方内部，调用方只给数据流，能显著降低多任务重复实现；其二，资源预算耗尽要显式降级并留痕（这里的 Warn 带 currentSize 与 expected），而不是静默失败或无声超限；其三，统计与结果描述一次性生成、下游拷用，能避免同一份数据在多处被重复计算成不同口径。
