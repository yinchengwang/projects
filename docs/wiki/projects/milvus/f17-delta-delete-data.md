---
project: milvus
feature: delta-delete-data
title: 增量删除 DeltaData：删除标记单独成文件
page_type: feature
schema_version: 2
refs:
  - path: internal/storage/delta_data.go
    symbols: [DeltaData, initPkType, Append, DeleteLog, Parse, BuildDeleteRecord, NewDeltaDataWithData]
  - path: internal/storage/data_codec.go
    symbols: [DeleteCodec, NewDeleteCodec, Serialize, Deserialize, NewDeleteBinlogWriter]
  - path: internal/storage/serde_delta.go
    symbols: [MultiFieldDeltalogStreamWriter, createDeltalogWriter, newDeltalogDeserializeReader, supportMultiFieldFormat, LegacyDeltalogWriter]
  - path: internal/storage/binlog_writer.go
    symbols: [DeleteBinlogWriter, NextDeleteEventWriter]
  - path: internal/querynodev2/segments/segment.go
    symbols: [LoadDeltaData, Delete, advanceLastDeltaTimestamp]
  - path: internal/core/src/segcore/DeletedRecord.h
    symbols: [DeletedRecord, DeleteSnapshot, LoadPush, StreamPush, InternalPush, Query, DumpSnapshot]
---

# 增量删除 DeltaData：删除标记单独成文件

## 先讲个场景

你往一个已经灌了 100 万行的集合里删 10 条记录。直觉上，数据库应该找到那 10 行，划掉它们，把剩下的 999990 行重新写一遍。但 Milvus 不这么干：它连那 10 行所在的数据文件都不打开，只是新写一个很小的"删除日志"文件，里面记着 10 个主键和各自的时间戳，然后把这个文件的路径登记到段的加载清单里。原来那个装着 100 万行的数据文件一个字节没动，磁盘上还躺着那 10 行的完整内容。

删除的可见性完全靠读的时候补上：查询节点加载段时，先把删除日志读回来，把 10 个主键交给底层的 C++ 段，段内部把它们翻译成一个"删除位图"——第几行被删了。之后任何查询扫描到一行，都要先问一句"这行在删除位图里吗"，在就跳掉，不在才返回。所以用户看到的是 999990 行，但磁盘上仍是 100 万行的字节。

这个设计把一次删除从"重写整个数据段"变成"追加一个小文件"，代价是读路径多了一道过滤。这一页讲的就是这条删除链路的完整实现：删除标记在内存里怎么攒（`DeltaData`）、怎么编码成独立的 binlog（两种 deltalog 格式）、怎么通过 delegator 转发给各个段、以及 C++ 段里的 `DeletedRecord` 如何把主键翻译成位图并在查询时过滤。

## 一句话职责

`DeltaData` 把一批 `(主键, 时间戳)` 删除对攒成独立的增量数据；`DeleteCodec.Serialize` 把它们写成单独的删除 binlog（不碰原始数据文件）；查询节点加载时反序列化回 `DeltaData`，经 `LoadDeltaData` 交给 segcore 的 `DeletedRecord`，由 `InternalPush` 按主键找到行偏移、维护删除列表与位图，`Query` 在查询时按时间戳把被删行从结果里抹掉——删除的可见性靠读时过滤，而非物理重写。

## 机制是什么

### 删除不走"改原文件"这条路

Milvus 的段一旦封存（sealed），字段数据文件是不可变的：它们被上传到对象存储，由 manifest 登记，多个查询节点可能同时加载它们。要删其中一行就必须重写整个字段文件，再让所有节点重新加载——这既慢又制造一致性难题。增量删除绕开了这一点：删除操作产出的是一份独立的 deltalog，它和原始数据文件通过"段 ID + 主键"关联，而不是通过物理偏移关联。原始数据按主键被删除日志"隔空指向"，这就是删除标记文件与主数据文件之间的关系。

### 删除标记只有两样东西：主键和时间戳

一条删除记录就是一个 `DeleteLog`，字段是 `Pk`（主键）、`Ts`（时间戳）、`PkType`。没有值、没有向量、没有行号。时间戳是关键——它让删除具备版本语义：一行在时间点 t 被删，那么 t 之前的查询仍应看到它，t 之后才不可见。删除因此不是简单的"打一个永久的叉"，而是"从某个时刻起不可见"，这正是 MVCC 语义在向量检索里的落地。

### 内存容器 DeltaData 与 DeleteData 的分工

仓里有两个装删除对的容器。`DeleteData` 是较早的结构，直接持 `Pks []PrimaryKey`、`Tss []Timestamp`、`RowCount`，用 `Append`/`AppendBatch`/`Merge` 累积；`DeltaData` 是更紧凑的容器，主键存进类型化的 `PrimaryKeys`（`Int64PrimaryKeys` 或 `VarcharPrimaryKeys`），时间戳单独一个切片，加 `delRowCount` 与一次性初始化的 `pkType`。`DeltaData.Append` 在第一次追加时通过 `initPkType` 用 `typeInitOnce` 锁定主键类型，之后主键与时间戳按下标一一对应。删除日志反序列化出来的结果是 `DeltaData`，加载路径也消费 `DeltaData`，`DeleteData` 更多出现在 streaming 删除转发的入口。

### 两种 deltalog 磁盘格式

`createDeltalogWriter` 按配置 `DataNodeCfg.DeltalogFormat` 在两个格式间选："json" 走 `newDeltalogStreamWriter`，把每条 `DeleteLog` 用 `json.Marshal` 编成字符串写进单列字符串列；"parquet" 走 `newMultiFieldDeltalogStreamWriter`，把主键和时间戳写成两列 Arrow（Int64/VarChar 主键列 + Int64 时间戳列）。读端 `newDeltalogDeserializeReader` 靠 `supportMultiFieldFormat` 读描述事件的 extras 里的 `version` 字段判断是不是 `MultiField`，再选 `newDeltalogMultiFieldReader` 或 `newDeltalogOneFieldReader`。这是新旧格式共存的兼容层：新写 parquet，旧 json 仍可读。

### 写盘与原始数据完全解耦

`DeleteCodec.Serialize` 用 `NewDeleteBinlogWriter` 建一个删除专用 writer，通过 `NextDeleteEventWriter` 拿到事件 writer，逐条把 `DeleteLog` 编成字符串 append 进 payload，`SetEventTimestamp` 写事件时间范围，最后 `Finish` + `GetBuffer` 交付一个 `Blob`。注意这里 writer 的类型是 `DataType_String`——删除事件只有一个字符串列，没有向量列、没有标量列，所以删除 binlog 比插入 binlog 短得多。它与插入 binlog 共享同一套 binlog 骨架（魔数、描述事件、事件链），但 payload 结构完全不同。

### 读时过滤发生在 segcore 的 C++ 层

Go 侧只负责把主键和时间戳搬到 CGO 边界：`LoadDeltaData` 用 `ParsePrimaryKeysBatch2IDs` 把主键转成 ID，proto 序列化后连同时间戳指针塞进 `CLoadDeletedRecordInfo`，调用 `C.LoadDeletedRecord`。真正的"按主键找行、置位图"在 C++ 的 `DeletedRecord::InternalPush` 里完成——它拿主键去 `search_pk_func_` 查行偏移，把 `(时间戳, 行偏移)` 插进有序删除列表 `deleted_lists_`，并在 `deleted_mask_` 里置位。查询时 `Query` 遍历删除列表里时间戳不晚于查询时间的项目，在结果位图里把对应行标掉。

### 位图加速与快照

`DeletedRecord` 为快路径准备了一个原子快照 `DeleteSnapshot`：它持有某一时刻的 `max_ts` 和整份删除位图的克隆。当查询时间戳 ≥ 快照的 `max_ts` 时，`Query` 直接把快照位图 OR 进结果，完全不遍历有序删除列表。`UpdateLatestSnapshot` 在每次 push 后更新这个快照，`InvalidateSnapshotsCovering` 在有更早时间戳的删除插进快照游标之前时把快照作废，`DumpSnapshot` 按批把删除列表固化成位图快照供慢路径跳读。这一层是纯查询加速，语义上等价于"遍历全部早于查询时间的删除项"。

<figure class="wiki-viz" data-viz="milvus-delta-file-pointer" data-kind="graph-relate" data-title="原始数据文件与被删主键的隔空指向：删除日志按主键而非物理偏移关联原行"></figure>

## 数据结构长什么样

### DeltaData：类型化主键 + 平行时间戳

`DeltaData` 的字段是 `pkType`、`deletePks`、`deleteTimestamps`、`delRowCount`、`initCap` 和 `typeInitOnce`。`deletePks` 是实现 `PrimaryKeys` 接口的类型化容器：`Int64PrimaryKeys.values` 是 `[]int64`，`VarcharPrimaryKeys` 存字符串；`deleteTimestamps` 是 `[]Timestamp`。两条切片严格按下标对齐——第 i 个主键对应第 i 个时间戳。这种平行数组布局让追加是两次 append，`MemSize` 直接用主键 `Size()` 加时间戳条数乘 8 估算，`Reset` 只把切片截到 0 长度以便复用容量。

### 一次性主键类型初始化

`initPkType` 用 `sync.Once` 包住类型判定：第一次 `Append` 时按 `pk.Type()` 建出 `Int64PrimaryKeys` 或 `VarcharPrimaryKeys`，其它类型返回 "unsupported pk type" 错误。之后 `typeInitOnce` 不再执行，主键类型被锁定。`NewDeltaDataWithPkType` 和 `NewDeltaDataWithData` 提供预置类型的构造，后者还会校验主键切片与时间戳切片长度相等，不等就报 "length of pks and tss not equal"。这个一次性初始化保证同一份 `DeltaData` 不会混入两种主键类型。

### DeleteLog：删除记录的文本与二进制形态

`DeleteLog` 的 `Parse` 兼容两种文本格式：优先按 JSON 解析，要求 `ts`/`pk`/`pkType` 三个字段都在，再按 `pkType` 把 `pk` 解析成 Int64 或 VarChar 主键；解析失败则退回老的 `"pk,ts"` 逗号分隔格式（只支持 Int64）。`UnmarshalJSON` 提供标准 JSON 反序列化路径。这套兼容逻辑是为了读旧版本写下的 json 格式 deltalog——老格式只有一行字符串，没有 `pkType`，靠逗号切分。

### DeleteCodec 产出的最小 Blob

`DeleteCodec.Serialize` 返回的 `Blob` 只填 `Value`（binlog 字节）与 `MemorySize`（删除数据的原始内存大小），没有 `Key` 和 `RowNum`——这一点与插入 Blob 不同。删除事件的时间范围通过 `eventWriter.SetEventTimestamp` 与 `binlogWriter.SetEventTimeStamp` 写进事件固定部分，`AddExtra(originalSizeKey, ...)` 把原始字节数记进描述事件 extras 供读端估算。删除 binlog 的 payload 就是一列字符串（json 格式）或两列 Arrow（parquet 格式），没有向量、没有 nullable 位图。

### parquet 格式的两列 Arrow

`MultiFieldDeltalogStreamWriter.GetRecordWriter` 用 `ArrowTypeForField` 按主键类型造 `pk` 列类型（Int64 或 String），配一个 Int64 的 `ts` 列，`newDeltalogMultiFieldWriter` 用 `NewRecordBuilder` 逐行 append 主键与时间戳。`writeDeltalogHeaders` 先写 `MagicNumber`，再写描述事件（extras 里加 `version=MultiField`），然后写删除事件头与 `deleteEventData`。读端 `supportMultiFieldFormat` 正是靠描述事件里这个 `version` extra 来认格式——格式标记写在文件头，不靠扩展名猜。

### DeletedRecord 的三份内部结构

C++ 侧 `DeletedRecord` 同时维护三样东西：`deleted_lists_`（`SortedDeleteList`，按时间戳排序的 `(ts, offset)` 列表，是删除记录的真源）、`deleted_mask_`（按行偏移置位的位图，供查询快速判断）、以及 `earliest_delete_ts_`（行偏移到最早删除时间戳的索引，按需惰性建立）。再加一个原子的 `latest_snapshot_`（整份位图快照 + max_ts）与一组分位图快照 `snapshots_`。真源是排序列表，位图和快照都是它的派生加速结构——理解这一点，就不会把"位图"误当成删除数据的本体。

<figure class="wiki-viz" data-viz="milvus-delta-collections" data-kind="collection-state" data-title="段内两个集合：被删主键集合与仍有效行集合的此消彼长"></figure>

## 怎么实现的

### 第一步：删除请求变成 DeleteData

删除从消息流进入查询节点，被整理成一个或多个 `DeleteData`（持 `Pks`/`Tss`/`RowCount`）。delegator 的 `forwardStreamingDeletion` 按配置选转发策略：`StreamingForwardPolicyBF` 走 `forwardStreamingByBF`，先用 Bloom Filter 把主键筛到命中的段，再只给这些段下发删除；`StreamingForwardPolicyDirect` 走 `forwardStreamingDirect`，按分区分组后把整批删除广播给该分区的所有段。前者省网络与计算，后者省 BF 判定的延迟——策略由 `QueryNodeCfg.StreamingDeltaForwardPolicy` 决定，代码里还留着注释说"size too large 时转 direct"是待做项。

### 第二步：BF 命中矩阵按段拆删除

`forwardStreamingByBF` 先 `PinOnlineSegments` 把当前在线段钉住，保证 BF 判定与删除下发之间段不会被释放；然后 `applyBFInParallel` 并行为每个删除批次算出"哪些段命中哪些主键"的矩阵，返回 `BatchApplyRet`（含 `Segment2Hits` 与 `StartIdx`）。主协程遍历这个矩阵，把命中的 `(pk, ts)` 收进 `delRecords[segmentID]`。注意这里传的是主键下标而非值本身：`pks[startIdx+i]` 与 `tss[startIdx+i]` 按下标取，保证主键与时间戳仍然对齐。BF 只是"可能命中"的粗筛，真正的行级判定留给段内的 C++ 层。

### 第三步：BufferForwarder 攒批下发

无论 BF 还是 direct 路径，最终都通过 worker 的删除接口下发。`addL0GrowingBF` 用 `NewBufferedForwarder` 建一个缓冲器，回调里 `NewDeltaDataWithData` 把攒下的主键与时间戳装成 `DeltaData` 再 `LoadDeltaData`。`BufferForwarder.Buffer` 每次 append 一个 `(pk, ts)`，达到 `bufferSize` 就触发 `doSync` 把整批冲出去，`Flush` 在结束时冲掉尾巴。攒批的意义是减少跨节点删除请求的次数——单条删除走一次 RPC 太贵，攒到阈值再发。

### 第四步：DeleteCodec 把删除写成独立 binlog

在 datanode 侧，删除日志走另一条路持久化：`DeleteCodec.Serialize` 建 `DeleteBinlogWriter`，逐条 `NewDeleteLog` + `json.Marshal` + `AddOneStringToPayload`，把一批删除压成一个字符串列的 binlog；新路径则用 `createDeltalogWriter` 按配置选 json/parquet writer，通过 `LegacyDeltalogWriter.Write` 把 Record 里的 pk/ts 两列转成 `DeleteLog` 写进 `SerializeWriterImpl`，`Close` 时 finalizer 产出 Blob 并交给 uploader 上传。两条路径都只产出删除文件，绝不打开或改写插入数据文件——这就是"删除标记单独成文件"的物理含义。

### 第五步：写描述头与格式标记

`DeltalogStreamWriter.writeDeltalogHeaders` 与 `MultiFieldDeltalogStreamWriter.writeDeltalogHeaders` 结构一致：先 `binary.Write` 写 `MagicNumber`，构一个 `NewBaseDescriptorEvent` 填集合/分区/段 ID，加 `originalSizeKey` extra（原始未压缩字节数），parquet 路径额外加 `version=MultiField`；然后 `newEventHeader(DeleteEventType)`、构造 `deleteEventData`（起止时间戳都设为 1，因为真正的删除时间藏在每条记录里，事件头的时间只是占位）、算 `EventLength`、写头、写事件数据。读端靠描述事件里的 `version` extra 分辨格式，这个标记随之成为新旧格式的分水岭。

### 第六步：删除文件登记到加载清单

删除 binlog 写好后，它的路径作为 `Deltalogs` 条目登记进段元数据（datacoord 维护），随段加载请求一起下发到查询节点。查询节点加载段时，`LoadDeltaLogs` 路径把清单里所有删除文件路径下载成 Blob，交给 `CreateDeltalogReader` 读出 `DeleteLog` 序列，逐步累积进一个共享 `DeltaData`。`segment_loader.go` 的注释明确写到：子清单（child manifest）要在父删除源之后读，让所有删除记录先折进同一份 `DeltaData`，再交给 segcore——这样段看到的是一份合并后的删除视图，而不是多次零散的加载。

### 第七步：读端认格式并还原 DeleteLog

`newDeltalogDeserializeReader` 先 `supportMultiFieldFormat` 打开第一个 blob 的 binlog reader，读 `Extras[version]` 判断是否为 `MultiField`。是则 `newDeltalogMultiFieldReader` 走 `simpleArrowRecordReader`：按 Arrow 列类型（INT64/STRING）把主键读成 `Int64PrimaryKey` 或 `VarCharPrimaryKey`，时间戳列读成 `uint64`；否则 `newDeltalogOneFieldReader` 用 `DeserializeReaderImpl` 逐行 `Parse` 老的单列字符串。两条路径最终都产出 `*DeleteLog`，差异全部收敛在 reader 层，上层只见统一的删除记录流。

### 第八步：DeltaData 累积与类型对齐

读出的每条 `DeleteLog` 被 `DeltaData.Append` 收进去：`initPkType` 锁定类型，`deletePks.Append` 追加主键，`deleteTimestamps` 追加时间戳，`delRowCount` 加一。`NewDeltaDataWithData` 构造时校验两列等长，避免错位。这一步还体现了前面说的平行数组设计——主键与时间戳始终同增同减，任何一条删除都不会只有主键没有时间戳，否则后续 CGO 传递时按下标取会越界。

### 第九步：LoadDeltaData 跨 CGO 边界

`LocalSegment.LoadDeltaData` 先查 `DeleteRowCount()==0` 直接返回空删除，再 `PinIf(IsNotReleased)` 保证段没被释放。它取 `DeletePks()` 与 `DeleteTimestamps()`，用 `ParsePrimaryKeysBatch2IDs` 把主键转成 proto ID，`proto.Marshal` 成字节；把时间戳指针、ID 字节指针、长度和行数装进 `CLoadDeletedRecordInfo`，通过 `GetLoadPool().Submit` 异步调用 `C.LoadDeletedRecord`。之所以放在 load pool 而不是在线写 pool，注释写得很清楚：压缩后大量的删除回放不能饿死在线 insert/delete，否则水位（tSafe）推进会被拖住。

### 第十步：不按水位跳过，交给 segcore 去重

`LocalSegment.Delete` 里有一段重要注释：`DeletedRecord::InternalPush` 对 `(主键, ts)` 是幂等的，重复删除同一个已删行会在内部被丢弃；因此这里**不能**加"ts 低于水位就跳过"的优化。在 L0 转发 + 部分 L0 压缩的场景下，批次里会有低于水位但尚未应用到本段的 ts，跳过就会静默丢删除。同样的注释出现在 `LoadDeltaData`。这体现了正确性优先于微优化：去重的职责被明确放在 C++ 层，Go 层不做可能出错的提前裁剪。

### 第十一步：InternalPush 按主键找行并置位

C++ 侧 `InternalPush` 是删除落地的核心。它先用 `SortByTimestamp` 把主键与时间戳按 ts 排序（已排好就直接返回原指针），再用 `search_pk_func_` 按主键批量查出每个主键对应的行偏移，回调里逐个处理。`max_ts_before_push` 记录本批之前的全局最大已插入删除时间，用来判断新来的删除是不是"更老的补删"：对已删除行，若 `delete_ts >= max_ts_before_push` 说明是重复或更晚的删除，直接跳过；若更早且该行已 settle，也跳过。`EarliestDeleteTs` 惰性建索引，找出每行最早的删除时间，避免更晚的重复删除污染最早时间。

### 第十二步：delete_ts 与 insert_ts 的边界

回调里还有一道边界检查：若 `insert_record_` 里该行的 `insert_ts` 非零且 `delete_ts <= insert_ts`，就跳过这条删除——早于或等于插入时间的删除对这行无效。正常段调用 `search_pk_func_` 时用 `include_same_ts=false`，只有 `insert_ts < delete_ts` 的行才会进回调，所以这道检查对生产路径是冗余的，但它让直接调用者（含测试）也守住同一边界。通过检查后，代码把 `(delete_ts, offset)` 插进 `deleted_lists_`，在 `deleted_mask_` 里置位，维护 `earliest_delete_ts_`，并更新 `max_inserted_ts_`。

### 第十三步：一致性守卫——插入失败要回滚索引

`InternalPush` 用 `folly::makeGuard` 包了两件事：万一 push 中途抛异常，计数 `n_`/`mem_size_` 要按已成功插入的条目记账；`ClearLatestSnapshot` 要在失败时清掉最新快照，让查询退回慢路径，而不是拿一个不完整的快照回答。更细的是 `indexed_new_row` 逻辑：若某行的 `earliest_delete_ts_` 索引条目是本次新建的，而随后往 `deleted_lists_` 插入失败，代码会把刚建的索引条目擦掉。这套"先建索引、失败回滚"的写法保证删除记录列表与最早时间索引在任何时刻都不会分叉。

### 第十四步：DumpSnapshot 与查询快路径

`DumpSnapshot` 按 `DELETE_DUMP_BATCH_SIZE` 把排序列表切成一批批位图快照，每个快照记 `dump_ts` 和游标 `snap_next_pos_`，供慢路径用 `lower_bound` 直接跳到游标位置继续扫。`Query` 分两条路：查询时间戳 ≥ `latest_snapshot_->max_ts` 时直接 OR 整份快照位图（快路径，完全不遍历列表）；否则取最后一个 ts 不超过查询时间的分位图快照，OR 进去后从游标继续遍历排序列表，把 `ts <= query_timestamp` 且 `offset < insert_barrier` 的项在结果位图里置位。快路径让"查当前最新数据"这种最常见场景几乎零成本。

### 第十五步：快照失效与更早删除的代价

当有删除的时间戳早于某个快照游标（`InvalidateSnapshotsCovering` 检测到 entry 落在游标之前）时，所有快照作废并重建——因为快照位图是在假设"新删除都排在游标之后"的前提下增量的，早到的大删除会让快照缺行。这就是为什么 L0 转发场景里"不能按水位跳过旧删除"：旧删除必须真的进列表，代价是快照偶尔重建。代码在 `snapshots_` 为空或 entry 不小于最后游标时直接返回，避免每次 push 都去抢快照锁。这一条把"删除可以按任意顺序到达"的正确性和快照加速的开销权衡得很清楚。

<figure class="wiki-viz" data-viz="milvus-delta-visible-rows" data-kind="state-diff" data-title="删除前后可见行数对比：磁盘字节不变，结果位图少了几行"></figure>

## 一次操作里数据怎么变

看一个最小实例：段里有 5 行（主键 1..5），删主键 3 和 5，查询时间戳取删除之后。

| 步 | 动作 | 内存/文件状态 | 结果 |
|---|---|---|---|
| 0 | 段加载完，无删除 | `deleted_lists_` 空，`deleted_mask_` 全 0 | 5 行都可见 |
| 1 | 删除 (3,ts=100),(5,ts=110) | `DeleteData.Pks=[3,5]`,`Tss=[100,110]` | 待转发 |
| 2 | DeleteCodec.Serialize | 一份 deltalog blob，含两条 DeleteLog | 删除文件落盘 |
| 3 | 加载段读 deltalog | `DeltaData` 装 2 个主键、2 个时间戳 | 等 CGO 下发 |
| 4 | LoadDeltaData | `CLoadDeletedRecordInfo` 带 2 个 ID | 进入 segcore |
| 5 | InternalPush | `deleted_lists_=[(100,off2),(110,off4)]` | 位图置位 2、4 |
| 6 | UpdateLatestSnapshot | `latest_snapshot_.max_ts=110` | 快路径就绪 |
| 7 | Query(ts=120) | 120≥110，直接 OR 快照位图 | 行 3、5 被过滤 |
| 8 | 用户观察 | 磁盘 5 行字节未动 | 返回 3 行 |

三个观察点。第一，删除前后磁盘上的插入数据文件字节完全相同——变的只是多了一份 deltalog 和内存里的位图，这正是 state-diff 图里"左半不变、右半少两行"的来历。第二，`insert_barrier` 限定位图只覆盖已插入的行：删除列表里的 offset 若 ≥ `insert_barrier`（迟到删除指向尚未插入的行），查询时会被忽略，避免越界置位。第三，`delete_ts` 与查询时间戳的比较是逐项做的：若查询时间戳取 105（在两次删除之间），只有主键 3 被过滤，主键 5 仍可见——删除是带时间版本的，不是永久的开关。

再看乱序到达的场景。假设主键 5 的删除（ts=110）先到，主键 3 的删除（ts=100）后到。第二批 push 时 `max_ts_before_push=110`，主键 3 的 `delete_ts=100 < 110` 被认作"更老的补删"，`older=true`。若主键 3 那行之前已被 settle（在更早的批次里处理过更老的匹配），就跳过；否则走正常插入，`EarliestDeleteTs` 会保证这行的"最早删除时间"不被后续更晚的删除覆盖。`InvalidateSnapshotsCovering` 发现 ts=100 落在快照游标之前，把快照作废——下一次查询退回慢路径，从排序列表头重新扫，结果依然正确。乱序不影响最终可见行集合，只影响快路径命中率。

最后看重复删除。对主键 3 连发两次 (3,ts=100)。第一次正常插入列表并置位；第二次 `search_pk_func_` 仍返回同一行偏移，`already_deleted=true` 且 `delete_ts=100 >= max_ts_before_push`（若 max_ts_before_push ≤ 100）就会被 `return` 跳过；即便走到 `EarliestDeleteTs` 比较，`delete_ts >= EarliestDeleteTs` 也会跳过。所以列表里只有一条 (100,off2)，位图只置一次位，`n_` 计数不会重复增长。这就是 Go 层注释"不要在前面按水位跳过，交给 segcore 幂等去重"的底气。

## 关键取舍

### 独立删除文件 vs 原地重写数据段

单独写 deltalog 让删除变成 O(删除条数) 的追加写，数据段保持不可变、可被多节点安全共享；代价是读路径每次查询都要额外过滤，且段加载时要多读一份删除文件。Milvus 选择前者，因为向量检索的写多删少的负载下，重写大段的成本远高于读时位图过滤。

### 按主键关联 vs 按物理行号关联

删除日志存主键而非行号，让删除在段被压缩、行偏移变化后依然有效；代价是每次删除都要用主键去查行偏移（`search_pk_func_`），比直接置位贵。这个取舍把删除从"依赖物理布局"变成"依赖逻辑身份"，是段可以独立压缩的前提。

### 位图快路径 vs 每次遍历排序列表

`latest_snapshot_` 让"查最新数据"几乎零成本；代价是旧删除到达时快照要作废重建，且快照持有整份位图克隆占内存。Milvus 把快路径做成可失效的缓存，正确性仍由排序列表兜底——典型的可牺牲性能、不可牺牲正确性的设计。

### 攒批下发 vs 逐条删除

`BufferForwarder` 攒到阈值再发，省 RPC 次数；代价是删除可见性略有延迟（缓冲区未满时不触发）。对最终一致性的检索场景，这点延迟可以接受；代码里"size too large 转 direct"的 TODO 说明团队还在权衡攒批与延迟。

## 边界与常见误解

**误解一：以为删除会改写原始数据文件。** 不会。删除只产出 deltalog，插入数据文件一个字节不动；可见性靠读时位图过滤。

**误解二：以为删除标记存的是物理行号。** 存的是主键加时间戳。`InternalPush` 要用主键去 `search_pk_func_` 查行偏移，删除因此不依赖段的物理布局。

**误解三：以为 `DeltaData` 和 `DeleteData` 是同一个东西。** 不是。`DeleteData` 用 `[]PrimaryKey` + `[]Timestamp` 的松散切片，`DeltaData` 用类型化的 `PrimaryKeys` + 平行时间戳切片并一次性锁定主键类型；流转发入口多用前者，加载与反序列化产出后者。

**误解四：以为 deltalog 只有一种格式。** 有 json 与 parquet 两种。`supportMultiFieldFormat` 靠描述事件 extras 里的 `version=MultiField` 区分，新写 parquet、旧 json 仍可读。

**误解五：以为 `deleteEventData` 的起止时间戳就是删除发生时间。** 不是。写日志时起止都设为 1 占位，真正的删除时间在每条 `DeleteLog.Ts` 里；事件头的时间范围只是 binlog 骨架要求填的字段。

**误解六：以为 Go 层按水位跳过旧删除是优化。** 恰恰相反，`Delete`/`LoadDeltaData` 的注释明确禁止这么做——低于水位但尚未应用的删除会被静默丢掉，去重必须交给 segcore 的幂等 `InternalPush`。

**误解七：以为 `deleted_mask_` 是删除数据的真源。** 不是。真源是 `deleted_lists_`（按时间排序的删除列表），位图与快照都是它的派生加速结构，快照失效后从列表重建。

**误解八：以为查询快路径总被命中。** 不。只有 `query_timestamp >= latest_snapshot_->max_ts` 才走快路径；更早的查询或刚发生早到删除导致快照作废时，都退回遍历排序列表的慢路径。

**误解九：以为 `delete_ts <= insert_ts` 的删除会生效。** 不生效。`InternalPush` 显式跳过这类删除——一个在行插入前就发生的删除对它无效。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/storage/delta_data.go` | `DeltaData` / `Append` / `DeleteLog.Parse` | 删除对的内存容器与文本编解码 |
| `internal/storage/data_codec.go` | `DeleteCodec.Serialize` / `Deserialize` | 删除 binlog 的写与读 |
| `internal/storage/serde_delta.go` | `createDeltalogWriter` / `supportMultiFieldFormat` | json/parquet 两种 deltalog 格式的分派 |
| `internal/storage/binlog_writer.go` | `DeleteBinlogWriter.NextDeleteEventWriter` | 删除专用事件 writer |
| `internal/querynodev2/segments/segment.go` | `LoadDeltaData` / `Delete` | CGO 下发删除与水位推进 |
| `internal/core/src/segcore/DeletedRecord.h` | `InternalPush` / `Query` / `DumpSnapshot` | 主键到行偏移、位图与快照查询 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：`delta_data.go`、`serde_delta.go`、`DeletedRecord.h` 的出处。
- [Milvus 删除与压缩文档](https://milvus.io/docs/delete.md)：删除如何经压缩最终物理回收的背景。
- [Apache Arrow Go 文档](https://pkg.go.dev/github.com/apache/arrow/go/v17/arrow)：parquet 格式 deltalog 的两列 Arrow 编码依据。

## 与主核 / AI 的关系

主核 `engine/db/` 的删除是把行的 xmax 写成删除事务号、靠 MVCC 快照按事务可见性判断；Milvus 把删除做成独立的、带时间戳的增量文件，靠读时位图过滤。对照这一页，六条工程启示：

1. **不可变数据 + 增量标记优于原地重写。** 让 agent 设计删除时，优先把"改一行"变成"追加一条带版本的标记"，避免重写大对象与多副本一致性问题。

2. **逻辑身份胜过物理位置。** 删除存主键而非行号，压缩后仍有效。让 agent 设计关联时，用稳定 ID 而非偏移、下标这类会变的坐标。

3. **去重要放在唯一的权威层。** Go 层不按水位提前跳过，把幂等去重收敛到 `InternalPush`。让 agent 设计多级处理链时，明确哪一层是正确性的唯一守卫，其它层不做可能出错的提前裁剪。

4. **快路径要可失效，正确性由慢路径兜底。** 快照能作废重建，排序列表是真源。让 agent 写缓存加速时，永远保留一条不依赖缓存的正确路径。

5. **兼容层写在格式头里。** 新旧 deltalog 靠描述事件 extras 的 `version` 区分，不靠扩展名。让 agent 设计持久化格式时，把版本标记内嵌到文件头。

6. **乱序到达是常态，不是异常。** 旧删除可能晚到、重复删除可能发生，实现要天然容忍乱序。让 agent 处理事件流时，用"按版本归并 + 幂等"替代"假设有序"。
