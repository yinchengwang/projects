---
project: milvus
feature: growing-segment-insert
title: Growing 段增量写入：追加缓冲、主键映射与删除位图
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/segcore/SegmentGrowingImpl.cpp
    symbols: [PreInsert, Insert, Delete, LoadDeletedRecord, mask_with_delete, try_remove_chunks]
  - path: internal/core/src/segcore/SegmentGrowingImpl.h
    symbols: [SegmentGrowingImpl, insert_record_, deleted_record_, growing_indexes_]
  - path: internal/core/src/segcore/InsertRecord.h
    symbols: [InsertRecord, reserved, row_count, insert_pk, insert_pks]
  - path: internal/core/src/segcore/DeletedRecord.h
    symbols: [DeletedRecord, SortedDeleteList, DeleteSnapshot, StreamPush, Query, deleted_mask_]
  - path: internal/core/src/segcore/ConcurrentVector.h
    symbols: [ConcurrentVector, set_data_raw, num_chunk, acquire_chunks]
---

# Growing 段增量写入：追加缓冲、主键映射与删除位图

## 先讲个场景

数据节点收到一批写入，先把它们落到内存里一个正在生长的段，而不是立刻写对象存储。这个段叫 growing 段：它一边接受新行追加，一边要能被查询即时看到，还要能在用户删掉某个主键时把那一行挡在结果之外。想象一张不断变长的表：每来一批数据，就往每一列的末尾追加一段；与此同时，删除请求不碰数据本身，只是在一张"哪些行已删"的位图上把对应位置置一。查询扫段时，必须把列数据与这张位图合起来看——先按条件扫出候选行，再把位图为 1 的行屏蔽掉。

这件事的难点不在"追加"两个字，而在并发与一致性：多个写入协程可能同时追加，必须给每批行分配互不重叠的连续偏移；查询与写入同时进行，不能看到写了一半的行；删除可以按任意时间戳乱序到达，必须按时间戳判定时行是否可见；列数据被 interim 索引接管后还要能安全回收内存。这一页沿 `SegmentGrowingImpl` 的 `PreInsert`、`Insert`、`Delete` 三个入口，把 growing 段从"预留偏移—逐列写尾—主键映射—删除翻位"的完整路径讲清楚，重点回答三个问题：为什么追加是逐列尾写而不是整段重排、删除为什么只翻位不改数据、查询为什么必须合看数据与位图。

## 一句话职责

`SegmentGrowingImpl` 用 `InsertRecord` 里的 `ConcurrentVector` 分块列缓冲承接追加、用 `reserved` 原子计数分配连续行偏移、用主键到偏移的映射支持按主键定位，再用 `DeletedRecord` 的 `SortedDeleteList` 与 `deleted_mask_` 位图记录删除；查询通过 `mask_with_delete` 把位图叠加到候选集，实现"边写边查、删而不移"。

## 机制是什么

### 追加缓冲：分块列向量而非整段数组

growing 段的每一列都保存在一个 `ConcurrentVector` 里。它的底层是 `std::deque` 承载的定长分块：一旦某个块被追加进 deque，它的缓冲区地址就不再变动，所以写入只在尾部追加新块，不会搬动已有块。这样查询侧拿到的指向块数据的裸指针在一次扫描内始终有效——这是"边写边查"能成立的内存基础。维度列、标量列、时间戳列、行号列各有一份这样的向量，它们共享同一个逻辑行号空间：第 N 行的每个字段都落在各自向量的第 N 个位置。

### 删除位图：一本独立的账

删除不改写列缓冲，而是记进 `DeletedRecord`。它内部有两样东西：一棵 `SortedDeleteList`（`folly::ConcurrentSkipList`，按 `(Timestamp, Offset)` 排序，支持多线程写与读）和一张 `deleted_mask_` 位图。删除到达时先按主键找到行偏移，再把 `(删除时间戳, 行偏移)` 插进跳表，同时在位图上把该位置置一。位图是跳表的"物化快照"，查询走快路径时直接用它，走慢路径（查询时间戳早于快照最大时间戳）时才回跳表按时间戳逐条判定。

### 时间戳决定删除是否生效

删除不是"翻位就永远生效"，而是要看查询时间戳。同一行可以收到多条删除，只有删除时间戳小于查询时间戳、且大于该行的插入时间戳时，删除才算数。`DeletedRecord::Query` 把位图叠加到调用方传入的 `BitsetTypeView` 上：快路径在位图最大时间戳已被查询时间戳覆盖时直接 `inplace_or`；慢路径则遍历跳表，把时间戳不超限且落在 `insert_barrier` 内的行置位。这保证"按时间戳的一致读"：早于删除时刻的查询仍能看到那一行。

### 追加与删除的分工

`Insert` 负责把新行写进各列尾并登记主键映射，`Delete` 负责把已有主键标记为删除。二者都通过 `UpdateResourceTracking` 更新段的内存账本。它们对同一段并发执行时互不阻塞数据本身：写追加与新块，删除只改跳表与位图，查询读的是两者合成的视图。理解这一分工，是理解"删除在增量段只是翻位"的关键。

### 上下游是谁

上游是数据节点的写入通道：它先调 `PreInsert(size)` 预留一段连续偏移，再把行数据、行号、时间戳交给 `Insert`。本层是 `SegmentGrowingImpl` 加 `InsertRecord`/`DeletedRecord`/`ConcurrentVector`。下游是查询执行器：扫描段时先拿到候选位图，再调 `mask_with_delete` 叠加删除位图，最后按可见行读取列数据。段写满或被封存后，这些内容会转成不可变的 sealed 段，删除记录则作为 deltalog 单独落盘。

<figure class="wiki-viz" data-viz="milvus-growing-buffer-layout" data-kind="struct-layout" data-title="Growing 段的列缓冲与删除位图布局：新行追加到列尾、删除打到位图位"></figure>

## 数据结构长什么样

### InsertRecord：一段写入的全部容器

`InsertRecord` 持有几个核心成员：`reserved` 是一个原子计数，记录已分配的最大行偏移；`timestamps_` 与 `row_ids_` 是随行追加的时间戳列与行号列；`get_data_base(field_id)` 按字段 ID 取出该列的 `ConcurrentVector`；主键索引用 `insert_pk` 建立主键到偏移的映射；`row_count()` 给出当前有效行数。它既服务于 growing 段，也服务于 sealed 段的列加载，但在 growing 段里承担的是"可变追加缓冲"的角色。

### ConcurrentVector 的分块布局

每个 `ConcurrentVector` 按 `size_per_chunk_` 把元素切成块，`num_chunk()` 返回块数。`set_data_raw(element_offset, ...)` 在指定逻辑偏移写入一段数据，内部按块定位：先算 `chunk_id = offset / size_per_chunk_`，再算块内偏移，必要时在尾部 `emplace` 新块。读者用 `acquire_chunks()` 拿一份共享快照，块集合的替换在容器自己的锁下进行，读 COW 期间旧块依然存活——这正是 `try_remove_chunks` 能无锁回收的条件。

### DeletedRecord 的双层结构

`DeletedRecord` 的 `SortedDeleteList` 保存 `(Timestamp, Offset)` 有序对，`Comparator` 先比时间戳、再比偏移。`deleted_mask_` 是位图，`DeleteSnapshot` 把"最大删除时间戳 + 位图副本"打包成一个原子可替换的快照，`UpdateLatestSnapshot` 在每次推送后原子发布。这样查询快路径只需一次原子读加一次位或，不必碰跳表。`deleted_row_count()` 报告已删行数，`mem_size()` 计入删除结构的内存占用。

### 主键到偏移的映射

`Insert` 在写完各列后，用 `ParsePksFromFieldData` 从主键字段解析出 `PkType` 列表，再逐行 `insert_pk(pk, reserved_offset + i)`。删除时 `Delete` 先用 `insert_record_.contain(pk)` 过滤掉不存在的主键，再由 `search_pk_func_` 反查主键对应的行偏移。没有这层映射，删除就得全表扫主键列；有了它，删除能直接定位到要翻位的那一位。

### LOB 引用列与文本缓存

文本列在 growing 段里并不直接存字符串，而是存 `EncodedRef`（LOB 引用）。`Insert` 对 `DataType::TEXT` 字段调 `GetTextLobSpillover`，把文本写入溢写区得到引用，再把引用存进 `ConcurrentVector<std::string>`。查询时才通过 `TextColumnCache` 把这些引用解回原文。这个细节说明"列缓冲"里装的可能是引用而非值，读者不要以为每一列都是裸数据。

### 从清单字段到内存结构的对应关系

把一次写入的字段数据与追加后的内存结构对起来，能看清"逐列尾写"到底改变了什么。`row_ids` 与 `timestamps` 两个系统字段分别落到 `row_ids_` 与 `timestamps_` 两列，它们不进对象存储列缓冲的通用分支，而是单独写入、不挂 mmap descriptor；用户标量列按字段 ID 通过 `get_data_base(field_id)` 找到各自的 `ConcurrentVector`；向量列若已被 growing 索引接管就不再写原始块，否则按元素类型落到对应的定长块；可空列额外有一份 `ThreadSafeValidData`， validity 与数据值按同一逻辑偏移一一对应。文本列存的是 LOB 引用而非原文，结构体列还带一份元素偏移映射记录数组长度。这份对应关系说明：追加不是把一整行塞进连续内存，而是把同一行拆散到多列各自的尾部，靠统一的行号偏移再把它们拼回一行——这正是列式追加缓冲与行式页追加的根本区别。

<figure class="wiki-viz" data-viz="milvus-growing-insert-steps" data-kind="step-machine" data-title="追加一行到缓冲的推进：预留偏移、逐列尾写、登记主键、发布可见"></figure>

## 怎么实现的

### 第一步：PreInsert 预留连续偏移

`SegmentGrowingImpl::PreInsert(size)` 只做一件事：`insert_record_.reserved.fetch_add(size)`，返回分配区间的起点 `reserved_begin`。这是一个原子自增，多个并发写入各自拿到互不重叠的 `[begin, begin+size)` 区间。预留本身不写任何数据——它只是把行号空间切好。之所以先预留再写，是为了让并发写入能确定每批行的落点，避免两人写同一位置；同时也让查询知道"已分配到的最大偏移"，用 `insert_barrier` 界定扫描边界。

### 第二步：Insert 入口校验与 schema 快照

`Insert(reserved_offset, num_rows, row_ids, timestamps_raw, insert_record_proto)` 先断言 proto 的行数与 `num_rows` 相等，再取 `sch_mutex_` 的共享锁并 `get_schema_snapshot()`。共享锁的意义是：插入期间 schema 不能变，否则一批行会混用两种字段布局。接着遍历 `fields_data()`，为每个字段建立 `field_id -> offset` 的映射，断言没有重复字段、没有段里不存在的新字段。这一步纯校验，不改段状态。

### 第三步：补齐缺字段与几何对齐

循环 schema 的所有字段，凡是插入数据里没有、又不是函数输出字段的，就补一份空数据：结构体子字段用 `CreateNullStructSubFieldDataArray` 按已采集的数组长度补，其余用 `bulk_subscript_not_exist_field`。这是为了兼容"段用了新 schema、消息还是旧 schema"的场景。随后对 `GEOMETRY` 字段做 `ValidateGeometryInsertDataShape`，确保稀疏的物理载荷与逐行的 validity 对齐——在写列之前拦下，比在索引或缓存里当成空值处理要安全得多。

### 第四步：初始化函数输出索引并暂存向量输入

若本批有行，先 `InitializeFunctionOutputIndexes`，让函数输出字段的索引随数据一起建立。然后 `StageInsertVectorInput` 把向量字段的原始输入暂存进 `pending_vector_inputs_`：对可空字段还会构造 validity 前缀。之所以要暂存，是因为同步的 growing interim 索引会接管原始数据的所有权，之后原始列块可能被回收；暂存保证了重试时能重放同一份不可变载荷。这是"边写边建简易索引"路径的前置动作。

### 第五步：写时间戳列与行号列

进入正式写列阶段。`insert_record_.timestamps_.set_data_raw(reserved_offset, timestamps_raw, num_rows)` 把时间戳写进时间戳列，`stats_.mem_size` 累加相应字节；紧接着 `row_ids_.set_data_raw` 写行号列。注意源码注释：查询节点已经保证时间戳有序，所以 C++ 侧不再排序、不再复制字段数据——这是一处有意的省拷贝优化。两列都按 `reserved_offset` 落到各自的连续段，与后面各字段列的落点一一对应。

### 第六步：逐字段写列尾

遍历 schema 的用户字段，按字段类型走不同分支：`is_nullable()` 的字段先写 validity 数据；若该字段的向量列已被 growing 索引接管（`CanReleaseVectorColumn` 为真），就跳过原始列写入，因为索引已持有数据；文本字段把每行文本经 `WriteAndEncode` 变成 LOB 引用再写进 `ConcurrentVector<std::string>`；其余字段直接用 `get_data_base(field_id)->set_data_raw` 按偏移写尾。结构体代表字段还要用 `ExtractArrayLengths` 更新元素偏移。每个字段写完累加数据大小，变长字段更新平均行宽。

### 第七步：登记主键映射

用 `ParsePksFromFieldData` 从主键字段解析出本批的 `PkType` 列表，逐行 `insert_record_.insert_pk(pks[i], reserved_offset + i)`。这一步把"主键"与"行偏移"绑定，是删除能快速定位的基础。主键字段若缺失会断言失败——主键是 growing 段的硬要求，没有它既无法去重也无法删除。

### 第八步：更新资源并发布可见

最后 `UpdateResourceTracking(*schema)` 更新段内存账本，再 `CompleteGrowingRawRange(reserved_offset, reserved_offset+num_rows, false)`。注释写得很清楚：原始行只有在所有连接的 growing 消费方都接受同一段连续前缀后，才对查询可见。也就是说 `Insert` 返回并不等于"查询立刻看到这批行"，可见性由这个收尾动作统一发布，避免某个索引还没吃下数据时查询已经读到半批行。

### 第九步：Delete 过滤与排序

`Delete(size, ids, timestamps_raw)` 先解析主键，然后用 `remove_if` 过滤掉 `insert_record_.contain(pk)` 为假的主键——删一个不存在的行没有意义。剩下的 `(timestamp, pk)` 按字典序排序，拆成有序的 `sort_pks` 与 `sort_timestamps`。排序是 `DeletedRecord::InternalPush` 的前置条件：跳表按时间戳有序，快路径快照也要按最大时间戳判定。

### 第十步：StreamPush 落到跳表与位图

`deleted_record_.StreamPush(sort_pks, sort_timestamps.data())` 内部先 `SortByTimestamp`（已排序时直接复用原数组，省一次拷贝），再 `InternalPush`。回调里对每个 `(offset, delete_ts)`：跳过 `delete_ts <= insert_ts` 的删除（删早于插，无效）；把 `(delete_ts, Offset(row_id))` 插进跳表；growing 段先把 `deleted_mask_` 缩放到 `row_count()` 再 `set(row_id)`；更新最早删除时间戳索引 `earliest_delete_ts_`；最后 `InvalidateSnapshotsCovering` 让旧快照失效，并在末尾 `UpdateLatestSnapshot` 原子发布新快照。整段用 `folly::makeGuard` 保证异常时不留下半写入状态或过期快照。

### 第十一步：LoadDeletedRecord 恢复删除

封存或加载场景走 `LoadDeletedRecord(info)`：它把持久化的主键与时间戳反序列化成 `pks`、`timestamps`，直接 `deleted_record_.LoadPush`。`LoadPush` 与 `StreamPush` 共用 `InternalPush`，区别只在快照策略——加载阶段不立即 `DumpSnapshot`（源码里留了 TODO），且用 `max_load_timestamp_` 记录加载删除的最大时间戳，避免流式删除与加载删除的快照互相污染。

### 第十二步：查询如何合看数据与位图

查询扫描 growing 段时先得到候选 `BitsetTypeView`，再 `mask_with_delete(bitset, ins_barrier, timestamp)`，它直接转调 `deleted_record_.Query`。`Query` 断言位图大小等于 `insert_barrier`，先读原子 `latest_snapshot_`：若 `query_timestamp >= snapshot->max_ts`，说明快照覆盖了所有相关删除，直接 `inplace_or` 返回；否则进入慢路径，找到不超过查询时间戳的历史快照，从对应迭代器继续遍历跳表，把命中的行置位。合看之后，位图为 1 的行从候选集剔除。这解释了"增量段查询要合看数据与位图"——删除信息不在列里，只在位图里。

### 第十三步：内存回收与一致性

`try_remove_chunks` 在 growing 索引能覆盖某段已提交行（`CanReleaseVectorColumn(fieldId, covered_row_end)`）时，把对应向量列的 chunk 清空以省内存。注释特意说明这里不用 `try_lock`：`clear()` 在容器自己的锁下交换块集合，读者持有 `ChunkSnapshot` 固定自己正在走的那一代，所以回收总能进行；旧的 `try_lock` 在查询负载下会失败，导致停止写入的段再也收不回内存。这是追加缓冲一个容易被忽略的运维侧面。

### 第十四步：把全链路连起来

从写入看：`PreInsert` 切偏移 → `Insert` 校验、补字段、写各列尾、登记主键 → `CompleteGrowingRawRange` 发布可见；从删除看：`Delete` 过滤、排序 → `StreamPush` → 跳表加位图 → 快照发布；从查询看：扫候选 → `mask_with_delete` → 快路径位或或慢路径遍历跳表 → 剔除删除行。三条链共享同一个行号空间：列缓冲、主键映射、删除位图都按 `reserved_offset` 定位。正是这个统一偏移，让"逐列尾写 + 翻位删除 + 合看位图"三件事能拼成一致的增量段语义。

<figure class="wiki-viz" data-viz="milvus-growing-delete-mask" data-kind="state-diff" data-title="追加前后已删除位图的可见差异：新行默认未删、删除后位置一、查询跳过"></figure>

## 一次操作里数据怎么变

看一个最小实例：growing 段当前 3 行，随后追加 2 行，再删除第 1 行，最后用不同时间戳查询。

| 步 | 动作 | 数据形态 | 说明 |
|---|---|---|---|
| 0 | 初始 | 列 0..2，`reserved=3`，位图全 0 | 三行都可见 |
| 1 | `PreInsert(2)` | 返回 3，`reserved=5` | 预留偏移 [3,5) |
| 2 | `Insert(3,...)` | 各列写 3、4 位 | 逐列尾写，不重排 |
| 3 | `insert_pk` | pk→3、pk→4 入映射 | 删除可定位 |
| 4 | `CompleteGrowingRawRange` | 前缀 [3,5) 发布 | 两行对查询可见 |
| 5 | `Delete(pk of row0)` | `StreamPush` 翻位 | 位图位 0 置 1 |
| 6 | 查询 `ts < delete_ts` | 行 0 仍可见 | 慢路径按时间戳判定 |
| 7 | 查询 `ts > delete_ts` | 行 0 被跳过 | 快路径位或剔除 |

第 2 步是全页的关键：追加 2 行时，时间戳列、行号列、每个字段列各自在偏移 3、4 写入，没有任何整段拷贝或重排。若某字段是文本列，写进去的还是 LOB 引用而非原文，原文在查询时经 `TextColumnCache` 解出。这印证了"追加是逐列尾写"。

第 5 步删除只翻位图位 0，列缓冲里第 0 行的数据一个字节都没动。若之后查询的时间戳早于删除时间戳，第 6 步仍能看到它——这正是时间戳一致读的意义：删除不是物理抹除，而是"从某个时刻起不可见"。

第 6、7 步展示了快/慢两条路径的分界。删除推送后 `UpdateLatestSnapshot` 发布的最大时间戳是 `delete_ts`；查询时间戳大于它就走快路径，一次位或搞定；小于它就走慢路径，遍历跳表找时间戳更早的删除。两条路径叠加到同一个候选位图上，得到一致的可见集。

第 4 步的可见性发布容易被忽略：`Insert` 写完各列并不立即对外，要等 `CompleteGrowingRawRange` 确认所有 growing 消费方都接受这段前缀。这样即使 interim 索引还在吃数据，查询也不会读到"列已写、索引未跟"的半批状态。

把时间轴再拉长一点看：一批行从预留偏移到最终被封存，会经历"已分配但未写 → 已写但未发布 → 已发布可查 → 被删除标记 → 封存进 sealed 段"几个阶段。前两个阶段之间，`row_count()` 还没变大，查询的 `insert_barrier` 也不会越过这段区间；发布之后，行才进入可见集。删除发生后，行仍在列缓冲与可见扫描的范围内，只是被位图挡在结果之外，直到封存与压缩才真正把已删行从物理数据里剔除。理解这条时间轴，才能明白为什么 growing 段查询永远要"合看数据与位图"——在它被封存之前，物理数据与逻辑可见集始终是两份需要合成的信息。

## 关键取舍

**先预留偏移再逐列写，而不是整段 append。** 优点：`PreInsert` 的原子自增让并发写入各拿一段连续区间，写时无需全局锁，列缓冲只在尾部加块；代价：行号空间与实际写入分离，必须靠 `CompleteGrowingRawRange` 统一发布可见，链路多一步。

**删除翻位而非物理删除。** 优点：删一行不搬任何列数据，删除结构独立、可按时间戳判定；代价：列缓冲里始终留着已删行的数据，要靠后续封存与压缩才真正清理，查询每次都要叠加删除位图。

**跳表加快照的双层删除结构。** 优点：快路径一次原子读加位或，慢路径才遍历跳表，兼顾热点查询与乱序删除；代价：两套结构要维护一致性，`InvalidateSnapshotsCovering` 与 `makeGuard` 就是为异常安全付的代价。

**向量列可被 interim 索引接管并回收。** 优点：省内存，长写入的段不会一直留着已被索引覆盖的原始块；代价：`StageInsertVectorInput` 要暂存原始载荷、读者要靠 `ChunkSnapshot` 固定代际，复杂度转移到索引与回收协同上。

## 边界与常见误解

- **误解：追加一行会把整段重排。** `PreInsert` 只原子分配偏移，`Insert` 按 `reserved_offset` 在每列尾部 `set_data_raw`，已有块不搬动，只在尾部加新块。
- **误解：删除会把那一行从列里抹掉。** `Delete` 只往 `SortedDeleteList` 插记录并在 `deleted_mask_` 翻位，列数据一字不动。
- **误解：删了就立刻查不到。** 还要看时间戳：删除时间戳大于查询时间戳时行仍可见，`Query` 慢路径按 `(Timestamp, Offset)` 逐条判定。
- **误解：查询只看列数据。** 必须 `mask_with_delete` 把删除位图叠加到候选集，删除信息不在列里而在位图里。
- **误解：文本列缓冲里存的是字符串原文。** growing 段里存的是 `WriteAndEncode` 得到的 LOB 引用，查询时经 `GetGlobalTextColumnCache` 解回原文。
- **误解：`Insert` 返回后新行立即可查。** 要等 `CompleteGrowingRawRange` 接受连续前缀后才对查询发布可见。
- **误解：删除不存在的主键也会记账。** `Delete` 先用 `insert_record_.contain` 过滤掉不存在的主键，空集直接返回成功。
- **误解：被 growing 索引接管的向量列还留在缓冲里。** `try_remove_chunks` 在覆盖行数达标后会 `clear()` 向量列块以省内存。
- **误解：删除操作在增长段上不可逆。** 删除只改跳表与位图，同一行可以收到多条不同时间戳的删除；只有删除时间戳大于插入时间戳且小于查询时间戳时才生效，早于删除时刻的查询仍能看到该行。
- **误解：`deleted_mask_` 与跳表可以各自独立工作。** 位图是跳表的物化快照，查询时间戳落在快照之后走快路径直接位或，落在快照之前才回跳表按时间戳逐条判定；两者必须保持一致。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/core/src/segcore/SegmentGrowingImpl.cpp` | `PreInsert` | 原子分配连续行偏移 |
| `internal/core/src/segcore/SegmentGrowingImpl.cpp` | `Insert` | 校验、补字段、逐列尾写、登记主键、发布可见 |
| `internal/core/src/segcore/SegmentGrowingImpl.cpp` | `Delete` / `LoadDeletedRecord` | 过滤排序后推送删除 / 加载持久化删除 |
| `internal/core/src/segcore/SegmentGrowingImpl.cpp` | `mask_with_delete` / `try_remove_chunks` | 叠加删除位图 / 回收向量列块 |
| `internal/core/src/segcore/InsertRecord.h` | `InsertRecord` / `insert_pk` | 列缓冲容器与主键映射 |
| `internal/core/src/segcore/DeletedRecord.h` | `DeletedRecord` / `Query` | 跳表、删除位图与时间戳判定 |
| `internal/core/src/segcore/ConcurrentVector.h` | `ConcurrentVector` / `set_data_raw` | 分块列向量与按偏移写尾 |

## 参考

- [Milvus 源码仓库：SegmentGrowingImpl.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/segcore/SegmentGrowingImpl.cpp)
- [Milvus 文档：Segments 与数据插入](https://milvus.io/docs/insert-update-delete.md)
- [Milvus 架构总览：DataNode 与 QueryNode](https://milvus.io/docs/architecture_overview.md)

## 与主核 / AI 的关系

主核 `engine/db/` 的插入走"行式页内追加 + 事务可见性"，删除通过标记与回收，读请求靠闩锁与 LSN 判定可见；Milvus 的 growing 段因为要边写边被向量查询扫描，把同样的事拆成了原子偏移预留、分块列尾写与独立删除位图三条链。两者都坚持"删除不立刻物理抹除、按可见性判定"，但一个用页级事务、一个用时间戳加位图。

对 agent 工程有五条启示：其一，并发追加要先分配互不重叠的连续区间，再各写各的，避免全局锁；其二，把"已写入"与"对读者可见"分成两个动作，用统一前缀发布，能防半批状态；其三，删除做成独立的可按时间戳判定的账，比物理抹除更灵活；其四，读多写少时用"跳表 + 原子快照"双层结构，快路径只做一次位或；其五，回收内存时让读者用快照固定代际，可避免加锁又能安全释放。
