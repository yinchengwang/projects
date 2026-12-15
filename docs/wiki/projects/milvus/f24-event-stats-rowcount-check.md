---
project: milvus
feature: event-stats-rowcount-check
title: 事件统计与行数校验：写后自检
page_type: feature
schema_version: 2
refs:
  - path: internal/storage/statistics.go
    symbols: [StatisticsCollector, Digest, DigestWithFieldSizes, BuildStatsFromFieldBinlogs, TimestampQuantiles, NullCounts, InsertBinlogCount, DeleteNumRows]
  - path: internal/util/segmentutil/utils.go
    symbols: [ReCalcRowCount, CalcRowCountFromBinLog, CalcDelRowCountFromDeltaLog]
  - path: internal/datacoord/services.go
    symbols: [segmentsNumOfRows, CalcRowCountFromBinLog, SegmentInfo]
  - path: internal/datacoord/meta/meta.go
    symbols: [segmentLoadNormalizer, BuildStatsFromFieldBinlogs, SegmentFieldLogicalSizes, FieldLogicalSizeVersion]
  - path: internal/storage/binlog_writer.go
    symbols: [baseBinlogWriter, GetRowNums, GetEventNums, Finish, MagicNumber]
  - path: internal/storage/utils.go
    symbols: [checkNumRows, TransferColumnBasedInsertDataToRowBased]
---

# 事件统计与行数校验：写后自检

## 先讲个场景

一批数据写进段之后，元数据里留下两类数字：一类是"用户这批改了多少行"，另一类是"实际落盘的 binlog 文件里记了多少条"。听起来应该是同一个数，但 distributed 系统里它们可能因为一次中断写入、一次旧版本遗留、一次恢复路径的分叉而分道扬镳。查询节点加载段时若照着错误的行数去分配内存、切分列或判断可见性，轻则多读一段空字节，重则把截断的文件当成完整段用。

Milvus 没有把这件事押在"写入一定成功"上，而是把它拆成两半：写入侧顺手统计（每段落盘时记录事件数、行数、时间戳范围与空值计数），加载侧拿 binlog 里的 `EntriesNum` 反算行数，两边对账不一致就修正元数据。更微妙的是，V3 存储格式推翻了这套"从文件反算"的默认前提——它的 binlog 数组可能为空或只含 delta，行数以写入器 checkpoint 推进的 `NumOfRows` 为准。这一页讲的就是这条从"写时统计"到"读时对账"的完整链路，以及那条例外分支是怎么把对账逻辑短路的。

先澄清一个常见误解：清单里"多读的行被截断、少读触发重载"的说法在这份源码里**找不到对应实现**。真实的处理是"按 binlog 反算值修正元数据里的 `NumOfRows`，并打一条 warning"，没有截断也没有重载。写文档时把意图写成现状是最容易踩的坑，这一页按代码实际行为走。

## 一句话职责

在写入期累计段级事件与行数统计，在加载期用 binlog 的 `EntriesNum` 反算行数与元数据对账，不一致时按格式分派修正或信任策略。

## 机制是什么

### 写后自检分成两个时机

Milvus 的"自检"不是一个函数，而是两个时机的配合。第一个时机在**写入期**：`StatisticsCollector` 的 `Digest` / `DigestWithFieldSizes` 把每次同步（sync）的插入行、删除行、时间戳范围与字段空值计数折进累计状态，`numRows` 一路累加。第二个时机在**加载期**：`segmentLoadNormalizer` 与 `GetRecoveryInfo` 用 `CalcRowCountFromBinLog` 从 binlog 反算行数，和元数据 `NumOfRows` 比一比，不一致就修正。两者合起来才是"写后自检"：写的时候把账记清楚，读的时候拿原始凭证复核。

### 写入侧统计：StatisticsCollector 的 Digest

`Digest` 接收一次 sync 的四类信息：插入的 `map[int64]*datapb.FieldBinlog`、可选的 delta `FieldBinlog`、本批产生的 stats blob 字节数、插入行数与时间戳范围。它把工作转给 `DigestWithFieldSizes`，后者先把 `numRows += rows` 累加，再遍历 insert binlog：每个非空 `FieldBinlog` 的 `ChildFields`（没有就用 `FieldID`）都拿到一个 `NullCounts` 条目，即使为空也要占位——这是一个**存在性契约**，下游索引任务靠它判断某个成员字段是否真的被统计过。删除侧把 delta 的 `EntriesNum` 累加进 `deleteNumRows`，时间戳范围取 `TimestampFrom` 的最小与 `TimestampTo` 的最大。

### 从 binlog 重建统计：BuildStatsFromFieldBinlogs

段被序列化进元数据时，`Statistics` 结构体需要能被重新拼出来。`BuildStatsFromFieldBinlogs` 遍历四类 binlog（insert / stats / bm25 / delta）：insert 侧累加 `InsertBinlogSize`、递增 `InsertBinlogCount`、汇总每个字段的 `FieldNullCounts`；delta 侧累加 `DeleteNumRows`、递增 `DeltaBinlogCount`；然后按 `TimestampTo` 与 `EntriesNum` 排一个近似分位数 `TimestampQuantiles`。注意时间戳的最小值来源于遍历**所有**字段——同一行的同一时间戳会写进每个字段，遍历全字段才不会在"按 flush 拆分 binlog"的测试夹具上丢数据。分位数只取**第一个字段**的 binlog，因为 `CalcRowCountFromBinLog` 也是这么算的，两边口径必须一致。

<figure class="wiki-viz" data-viz="milvus-stats-count-state" data-kind="collection-state" data-title="段元数据显示数、统计数与 binlog 反算数的当前记录"></figure>

### 加载侧对账：CalcRowCountFromBinLog

`CalcRowCountFromBinLog` 只做一件事：取 `seg.GetBinlogs()` 的**第一个** `FieldBinlog`，把它的每个 `Binlog.EntriesNum` 相加。若任何一个 `EntriesNum <= 0` 就返回 `-1`——这是"陈旧的、条目数不对的 binlog"哨兵值。为什么只看第一个字段？因为同一批写入的每一行都会在每个字段的 binlog 里登记一次，任意一列的行数都等于段行数，不需要把所有列都加一遍（那会重复计数）。这个约定在 `BuildStatsFromFieldBinlogs` 里被明确注释成"First-field binlogs alone — every field shares the same per-file row counts"。

### 修正路径：ReCalcRowCount 与两个调用点

`ReCalcRowCount` 接收原段与克隆段，若 `StorageVersion == StorageV3` 直接返回——V3 的行数以写入器 checkpoint 为准，binlog 数组可能为空或只含 delta，反算没有意义。V1 下若反算值与 `NumOfRows` 不等且反算值大于 0，就打 warning 并把修正值写进克隆段的 `NumOfRows`。调用点有三处：`datacoord/meta/meta.go` 的 `segmentLoadNormalizer` 在段加载入口修正陈旧元数据（要求 `ManifestPath` 为空，避免动 V3 清单段）；`datacoord/services.go` 的 `GetRecoveryInfo` 在恢复信息组装时修正；后者还额外要求段状态是 Flushed / Flushing / Dropped，跳过导入中与 fake 段。

### 写入侧的行数一致性检查

对账不只发生在加载期。`checkNumRows` 在 `TransferColumnBasedInsertDataToRowBased` 里被调用：它取第一个 `FieldData` 的 `RowNum` 作基准，逐个比对时间戳列、row_id 列和其余所有列，任何一个不等就返回 false，上层立刻报"columns of insert data have different length"。这是一道**落盘前**的门禁——列式数据若各列长度不齐，转成行式时就会越界或错位，比加载期对账更早一层。`GetRowNums` 则在 binlog writer 侧统计事件 writer 的 payload 行数总和，`GetEventNums` 数事件 writer 个数，两者在 `Finish` 之后才有稳定的最终值。

<figure class="wiki-viz" data-viz="milvus-rowcount-reconcile" data-kind="flow-chart" data-title="行数对账分支：V3 短路、V1 修正、异常哨兵跳过"></figure>

## 数据结构长什么样

### StatisticsCollector：累计状态的六个槽

`StatisticsCollector` 维护 `numRows`、`insertBinlogSize`、`insertBinlogCount`、`deleteNumRows`、`fieldLogicalSizes` 与 `nullCounts` 等字段。前四个是标量计数器，`fieldLogicalSizes` 是按行区间累计的逻辑大小快照，`nullCounts` 是以 fieldID 为键的 map。`Digest` 每次把一批 sync 折进这些槽，`Publish` 阶段把累计值倒进 `datapb.Statistics`，让段元数据自带一份"这份段有多少.insert 文件、多少删除行、每个字段多少空值"的账本。

### datapb.Statistics 与 datapb.Binlog

`Statistics` 是元数据的统计容器，携带 `InsertBinlogCount`、`InsertBinlogSize`、`DeleteNumRows`、`NullCounts`、`TimestampQuantiles` 等字段。真正承载行数的是 `datapb.Binlog` 的 `EntriesNum`——每个物理 binlog 文件一个值，由写入侧在 `Finish` 时从 payload writer 的 `GetPayloadLengthFromWriter` 取到。字段与文件的关系是 `FieldBinlog`（一个 fieldID 对应一组 binlog，可能带 `ChildFields` 表示打包后的成员字段），`SegmentInfo.Binlogs` 是 `[]*FieldBinlog`。看清这三层嵌套，才能理解为什么反算只取"第一个字段的第一个 FieldBinlog"。

### baseEventHeader 与事件类型

每个 binlog 文件前面是魔数 `MagicNumber`（0xfffabc），接着是描述事件，再接着一串数据事件。`baseEventHeader` 有四个定长字段：`Timestamp`、`TypeCode`、`EventLength`、`NextPosition`。`EventTypeCode` 枚举了 `DescriptorEventType`、`InsertEventType`、`DeleteEventType` 及 DDL、索引文件等类型。行数统计就藏在 insert 事件的 payload 里——`GetPayloadLengthFromWriter` 返回的是"已 flush 行数加当前 builder 缓冲行数"，`baseBinlogWriter.Finish` 把每个事件 writer 的这个值累加到 `writer.length`，`GetRowNums` 在关闭后直接返回这个缓存值。

### SegmentInfo 的 NumOfRows 与 StorageVersion

`SegmentInfo.NumOfRows` 是元数据里记录的段行数，`StorageVersion` 决定它的权威性：V1 下它是"可能被写错的账"，由 binlog 反算来纠正；V3 下它是"从写入器 checkpoint 推进的权威值"，binlog 数组只是可空的传递缓存。这个开关贯穿 `ReCalcRowCount`、`segmentLoadNormalizer` 和 `GetRecoveryInfo` 三处，是全页最重要的分歧点。

### 描述事件里的身份与时间字段

`descriptorEventData` 嵌着 `DescriptorEventDataFixPart`，把集合、分区、段、字段四个 ID 与 `StartTimestamp`、`EndTimestamp`、`PayloadDataType` 定长写进每个 binlog 文件的头部。`descriptorEvent.Write` 在落盘前先调 `FinishExtra`，把 `EventLength` 算成"头部长度加数据长度"，`NextPosition` 算成"魔数长度加事件长度"——这两个值让读端能顺序跳过整个事件。行数统计之所以可信，前提就是这层身份字段把文件准确绑定到某个段的某个字段：`BuildStatsFromFieldBinlogs` 正是靠 `FieldID` 与 `ChildFields` 把文件归到字段，`GetRecoveryInfo` 则靠 `SegmentID` 把统计归回段。若头部与负载不一致，后面所有对账都会错位。

### FieldLogicalSizes：按行区间累计的大小快照

`StatisticsCollector` 还维护一份 `FieldLogicalSizes`，用 `FieldLogicalSizeVersion` 标记版本，按 `RowCount` 与逐字段字节数累计。`DigestWithFieldSizes` 在每次 sync 时把新增行的逻辑大小追加进去，`AppendFieldLogicalSizes` 负责合并。这份快照与 `NumOfRows` 成对：`segmentLoadNormalizer` 若发现版本不匹配或逐段快照缺失，就 `ClearFieldLogicalSizes` 清掉，避免旧 DataCoord 留下的未知 proto 字段混进新格式段。它说明"统计"在 Milvus 里不只是行数，还包括字段级字节估算，两者都要在加载时保持一致。

<figure class="wiki-viz" data-viz="milvus-stats-binlog-link" data-kind="graph-relate" data-title="统计记录到事件文件的指向：缺文件即对账失败"></figure>

## 怎么实现的

### 第一步：sync 写入时累计统计

一次同步任务结束时，`StatisticsCollector.Digest` 被调用，传入本批的 insert binlog、delta binlog、stats blob 字节数、行数与时间戳范围。`DigestWithFieldSizes` 先处理 `fieldLogicalSizes`，再 `numRows += rows`，然后遍历 insert 的每个 `FieldBinlog`：跳过没有 binlog 的空组，取 `ChildFields` 或 `FieldID` 作为成员，给每个成员播种一个 `NullCounts` 条目（零也算），再累加每个 `Binlog.FieldNullCounts`。delta 侧累加 `DeleteNumRows`，并维护 delta 时间戳的最小最大。

### 第二步：把累计值发布进段元数据

`StatisticsCollector` 的发布路径把六个槽写进 `datapb.Statistics`。同一份统计也能从 binlog 反推：`BuildStatsFromFieldBinlogs` 不依赖 collector 的内存状态，纯粹扫文件元数据重建统计。`meta.go` 在 `segmentLoadNormalizer` 里发现 `segment.GetStats() == nil` 时，就调用它把 insert / stats / bm25 / delta 四类 binlog 拼成一份 `Statistics` 补上——这是老段（统计尚未持久化）的兜底路径。

### 第三步：Finish 时把行数固化进事件头

写入侧的行数不是凭空来的。`baseBinlogWriter.Finish` 先校验起止时间戳非零，写入魔数，再逐个事件 writer：`SetOffset` 设置偏移、`Finish` 调用 `FinishPayloadWriter` 并算出 `EventLength` 与 `NextPosition`、`Write` 把事件头和数据写进 buffer，最后用 `GetPayloadLengthFromWriter` 把 payload 行数累加到 `writer.length`。`GetRowNums` 在 writer 关闭后直接返回这个缓存，未关闭时则临时遍历所有事件 writer 求和——两种口径一致，都来自 payload writer 的真实行数。

### 第四步：落盘前的列长一致性门禁

`TransferColumnBasedInsertDataToRowBased` 先把时间戳列与 row_id 列取出来，再把其余列按 fieldID 排好序，构造 `all := []FieldData{tss, rowIDs}`，追加其余列后调用 `checkNumRows(all...)`。任何一列长度不等就返回错误，上层不会把不对齐的列转成行。这道检查在写路径的最早一层拦住"列数不齐"这种结构性错误，比文件级对账更便宜。

### 第五步：加载入口的元数据修正

段加载走 `segmentLoadNormalizer`：先处理 `Stats == nil` 的兜底，再判断 `StorageVersion != StorageV3 && ManifestPath == ""`，满足就调 `CalcRowCountFromBinLog`。反算值大于零且不等于 `NumOfRows` 时，`clone()` 出副本，把副本的 `NumOfRows` 改成反算值。注意它只改克隆、不改原对象——这是"复制后改写"的元数据规范化惯例，避免污染仍在使用的旧段指针。紧接着还有一段字段逻辑大小的清理：`FieldLogicalSizeVersion` 匹配且集合是外部表或缺少逐段快照时，清掉 `FieldLogicalSizes`，防止旧 DataCoord 遗留的未知 proto 字段混入。

### 第六步：恢复信息里的第二次对账

`GetRecoveryInfo` 组装给查询节点的恢复信息时，对每个 flushed / flushing / dropped 段再做一次同样口径的对账：`segmentsNumOfRows[id]` 在 V1 下取反算值（若不等且大于零），否则取元数据值；V3 下直接取元数据值。这个 map 最终填进 `SegmentInfo.NumOfRows` 返回给加载方。两处调用同一函数、同一判定，形成了"入口 + 恢复"的双保险。

### 第七步：哨兵值与跳过条件

`CalcRowCountFromBinLog` 遇到 `EntriesNum <= 0` 返回 `-1`。所有调用点都要求反算值 `> 0` 才采用，因此 `-1` 实际效果是"跳过修正、保留元数据原值"。这是一条静默降级路径：陈旧 binlog 不会让段加载失败，但也不会被纠正——它把问题留给了后续可能的重写或人工介入。V3 段则完全不看 binlog 数组，`NumOfRows` 从写入器 checkpoint 推进，即使数组为空也不影响加载。

### 第八步：诚实指出没做的事

必须说清楚：仓内没有"行数对账失败就截断多读行"或"触发段重载"的代码。`ReCalcRowCount` 只修正元数据 `NumOfRows` 并打 warning，`BuildStatsFromFieldBinlogs` 只重建统计。清单里那句"多读的行被截断、少读触发重载"描述的是理想化恢复策略，不是当前实现。把这页写成"对账失败会自动修复数据"是错的——它只修正账本，不碰字节。

## 一次操作里数据怎么变

看一个最小实例：一个 V1 段，元数据 `NumOfRows = 100`，但有两个 insert binlog 的 `EntriesNum` 分别是 40 与 55。

| 步 | 动作 | 数据形态 | 说明 |
|---|---|---|---|
| 0 | 写入完成 | collector `numRows = 95` | `Digest` 累加两批 sync：40 + 55 |
| 1 | 发布统计 | `Statistics.InsertBinlogCount = 2` | `DeleteNumRows = 0`，`NullCounts` 按字段播种 |
| 2 | Finish 固化 | 每个事件头 `NextPosition` 指向下一段 | `writer.length` 累加两个事件 writer 的 payload 行数 |
| 3 | 段加载入口 | `Stats == nil` → `BuildStatsFromFieldBinlogs` 重建 | 从四个 binlog 类别拼出统计 |
| 4 | 反算行数 | `CalcRowCountFromBinLog` → 40 + 55 = 95 | 只读第一个字段的 FieldBinlog |
| 5 | 判定 | 95 ≠ 100 且 95 > 0 | 触发修正；V3 会在这一步短路 |
| 6 | 克隆改写 | `segCloned.NumOfRows = 95` | 原段指针不变，打 warning |
| 7 | 恢复信息 | `segmentsNumOfRows[id] = 95` | 填进返回给加载方的 `SegmentInfo` |
| 8 | 加载方 | 按 95 行分配与读取 | 不再按错误的 100 行切分列 |

两个观察点。第一，collector 累计值（95）与第 4 步的反算值（95）是两条独立路径得出的同一个数——这正是"双记账"的意义：一条是写入时顺手记的，一条是加载时从凭证反推的，互相印证。第二，第 6 步只改克隆：原段对象仍在元数据里带着 100，但所有下游消费者拿到的是修正后的副本，因此错误不会扩散。

把这个实例再推进一步，看统计侧同步发生什么。写这批数据时，`DigestWithFieldSizes` 不仅把 `numRows` 推到 95，还给每个 insert `FieldBinlog` 的成员字段播种 `NullCounts`：即使某字段这两批一个空值都没有，也要显式写入 0。发布后的 `Statistics` 里 `InsertBinlogCount = 2`、`InsertBinlogSize` 是两个文件 `MemorySize` 之和、`DeleteNumRows = 0`。加载时 `BuildStatsFromFieldBinlogs` 重新扫这两个文件，会得到同样的计数字段——若写入侧的 collector 状态丢失，单靠文件元数据也能把账本拼回来。两份账本的存在，正是"写后自检"能成立的基础。

再看异常分支。若第二个 binlog 的 `EntriesNum = 0`，`CalcRowCountFromBinLog` 在累加到它时直接返回 `-1`，调用点因 `> 0` 不成立而跳过修正，段仍以 `NumOfRows = 100` 加载。这时统计与元数据继续不一致，但没有 panic、没有加载失败——系统选择了"带病可用"而不是"严格拒绝"。若这是 V3 段，第 4 步根本不执行，`NumOfRows` 直接取 checkpoint 值，binlog 数组为空也不影响。`FieldLogicalSizes` 也会被顺带清理，防止版本不匹配的快照跟着错误行数一起进入加载方。

## 关键取舍

### 反算只取第一个字段 vs 遍历所有字段

`CalcRowCountFromBinLog` 只扫 `seg.GetBinlogs()[0]`。收益是 O(第一个字段的文件数)，代价是强依赖"每个字段 binlog 行数相同"这个不变量——它由写入侧的 `checkNumRows` 与列式转换保证。若这个不变量被破坏（比如某字段的 binlog 写漏了），反算会静默偏低。遍历所有字段能发现问题，但会把同一批行重复计 N 遍，反而要额外除字段数，复杂度与歧义都上升。

### 修正元数据 vs 修正数据

系统选择只改 `NumOfRows`，不动 binlog 字节。代价是"账错了"不会变成"数据好了"——如果真的少写了行，修正行数只是让加载不越界，不会凭空补回数据。收益是修正路径极轻，且不会在加载期做破坏性的重写。这是典型的"元数据自愈、数据靠上游重写"分工。

### V3 短路 vs 统一对账

V3 把 `NumOfRows` 设为权威，跳过 binlog 反算。收益是适配了"binlog 数组可空、只含 delta"的新存储格式；代价是 V3 下失去了一层从物理文件复核元数据的保护。三处调用点都用同一个 `StorageVersion != StorageV3` 判定，把这个分歧收敛到一处。

### 静默哨兵 vs 硬失败

`EntriesNum <= 0` 返回 `-1` 而非报错，让陈旧 binlog 不阻断加载。收益是恢复路径更鲁棒；代价是错误可能被长期掩盖，只能靠 warning 日志发现。这与写入侧 `checkNumRows` 的"立刻拒绝"形成对照：越早发现越严格，越晚发现越宽容。

## 边界与常见误解

**误解一：以为对账失败会截断或重载数据。** 真实行为只是修正克隆段的 `NumOfRows` 并打 warning，不动文件字节。清单里"多读截断、少读重载"的说法在源码里没有实现。

**误解二：以为 `CalcRowCountFromBinLog` 会把所有字段的 binlog 行数加起来。** 它只取第一个 `FieldBinlog`，因为每个字段都记同一批行，全加会重复计数。

**误解三：以为 `EntriesNum = 0` 会让段加载失败。** 它让反算返回 `-1`，调用点因 `> 0` 不成立而跳过修正，段仍按原元数据加载。

**误解四：以为 V3 段也会做 binlog 反算。** `ReCalcRowCount`、`segmentLoadNormalizer`、`GetRecoveryInfo` 三处都在 `StorageVersion == StorageV3` 时短路，V3 的 `NumOfRows` 来自写入器 checkpoint。

**误解五：以为 `Statistics` 只能从 collector 的内存发布。** `BuildStatsFromFieldBinlogs` 能从 binlog 元数据纯重建统计，`segmentLoadNormalizer` 在 `Stats == nil` 时用它兜底。

**误解六：以为空字段不需要统计条目。** `DigestWithFieldSizes` 给每个非空 `FieldBinlog` 的所有成员字段播种 `NullCounts` 条目，即使计数为零也要占位，这是下游索引任务的存在性契约。

**误解七：以为时间戳分位数来自所有字段。** `TimestampQuantiles` 只取第一个字段的 binlog，与 `CalcRowCountFromBinLog` 的口径保持一致。

**误解八：以为 `checkNumRows` 在加载期才跑。** 它在 `TransferColumnBasedInsertDataToRowBased` 里做落盘前的列长一致性检查，属于更早的一层门禁。

**误解九：以为 `GetRowNums` 永远遍历事件 writer。** writer 关闭后它直接返回 `Finish` 缓存的 `writer.length`，未关闭时才临时求和。

**误解十：以为修正会写回原段对象。** `ReCalcRowCount` 和 `segmentLoadNormalizer` 都先 `clone()` 再改副本，原段指针保持不变。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/storage/statistics.go` | `StatisticsCollector` / `Digest` / `DigestWithFieldSizes` | 写入期累计事件数、行数、空值与时间戳范围 |
| `internal/storage/statistics.go` | `BuildStatsFromFieldBinlogs` / `TimestampQuantiles` / `NullCounts` | 从四类 binlog 纯重建统计与存在性契约 |
| `internal/util/segmentutil/utils.go` | `CalcRowCountFromBinLog` / `ReCalcRowCount` | 首字段反算行数、按格式修正克隆段元数据 |
| `internal/datacoord/meta/meta.go` | `segmentLoadNormalizer` | 段加载入口的统计兜底与行数修正 |
| `internal/datacoord/services.go` | `segmentsNumOfRows` | 恢复信息组装时的第二次对账 |
| `internal/storage/binlog_writer.go` | `Finish` / `GetRowNums` / `GetEventNums` | 写入侧把 payload 行数固化进事件链 |
| `internal/storage/utils.go` | `checkNumRows` | 落盘前列长一致性门禁 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：`statistics.go`、`segmentutil/utils.go`、`services.go` 的出处。
- [Milvus 架构总览](https://milvus.io/docs/architecture_overview.md)：DataCoord 段元数据与 QueryNode 加载的职责划分。
- [Apache Parquet 统计信息](https://parquet.apache.org/docs/file-format/metadata/)：行组统计与空值计数的通用格式参照。

## 与主核 / AI 的关系

主核 `engine/db/` 的 WAL 与 catalog 把"提交计数"和"页级校验"放在同一事务边界里，Milvus 则把账本分散在写入 collector 与加载对账两处。对照这一页，六条工程启示：

1. **双记账要独立路径。** 写入侧累计与加载侧反算走两条独立代码路径，才能互相印证；让 agent 设计校验时，别让"记账"和"对账"共用同一个函数。

2. **反算口径要写进注释。** "只取第一个字段"依赖于全字段行数一致的不变量；让 agent 写反算逻辑时，把不变量的来源与破坏后果一并写清。

3. **修正元数据与修正数据要分开。** 系统只改 `NumOfRows` 不碰字节；让 agent 设计自愈时，先明确"自愈的是账本还是数据"，别混为一谈。

4. **格式开关要收敛到一处判定。** 三处调用点都用 `StorageVersion != StorageV3` 短路；让 agent 处理多格式兼容时，把分歧点抽成单一条件，避免各处自行判断。

5. **哨兵值要有明确的消费约定。** `-1` 代表"陈旧 binlog，跳过修正"；让 agent 定义错误码时，约定好调用方如何消费，而不是把它当普通行数。

6. **存在性条目不可省。** 零计数的 `NullCounts` 也要播种；让 agent 设计统计 map 时，区分"没有这个键"与"这个键的值为零"，下游语义完全不同。
