---
project: milvus
feature: sealed-segment-chunked-load
title: Sealed 段分块加载与冷热分层：按块算、按块取、按块换入
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/segcore/ChunkedSegmentSealedImpl.cpp
    symbols: [LoadFieldData, load_column_group_data_internal, num_chunk_data, num_chunk, chunk_size, get_chunk_by_offset, is_mmap_field, prefetch_chunks, chunk_data_impl, resolve_field_data_warmup_policy, resolve_field_data_group_warmup_policy]
  - path: internal/core/src/segcore/ChunkedSegmentSealedImpl.h
    symbols: [ChunkedSegmentSealedImpl, mmap_field_ids, StagedStateCommitter, CapturePublishedState]
  - path: internal/core/src/mmap/ChunkedColumn.h
    symbols: [ChunkedColumnBase, DataOfChunk, GetChunk, GetAllChunks, GetNumRowsUntilChunk, ManualEvictCache]
  - path: internal/core/src/mmap/ChunkedColumnInterface.h
    symbols: [ChunkedColumnInterface, PrefetchChunks, CancelWarmup, GetChunkIDByOffset, GetChunkIDsByOffsets]
  - path: internal/core/src/mmap/ChunkVector.h
    symbols: [ThreadSafeChunkVector, ChunkSnapshot, acquire, clear]
---

# Sealed 段分块加载与冷热分层：按块算、按块取、按块换入

## 先讲个场景

一个封存段可能有几百万行、上百 MB 的列数据，但一次查询往往只碰其中很小一部分行。如果加载时把整段所有列一次性读进内存，查询延迟还好，内存却撑不住；如果完全按需从盘上读，第一次碰到冷数据的查询就会很慢。Milvus 的做法是把列切成一块一块：加载时按"预热策略"决定哪些块进内存、哪些留在盘上或 mmap；查询按块定位、按块取数，缺块时再换入。这样热列常驻、冷块留盘，大段不必全量进内存。

这件事的关键不是"切块"本身，而是三件事要协同：一是块的布局要能按行偏移快速定位到块号和块内偏移，不必解压整列；二是加载期要把"哪些字段预热、哪些字段走 mmap" expressed 成策略，落到列上；三是查询期要有明确的缺块路径——`prefetch_chunks` 预热、块访问时按块 pin、必要时从盘换入。这一页沿 `ChunkedSegmentSealedImpl` 的 `LoadFieldData` 到 `chunk_data_impl`，把"封存段按块加载、冷热分层、查询按块取数"的完整链路讲清楚，重点回答三个问题：为什么按块定位能随机取而不解压整列、冷块换入为什么首次慢后续快、以及 mmap 字段与非 mmap 字段的边界在哪。

## 一句话职责

`ChunkedSegmentSealedImpl` 把封存段每列组织成 `ChunkedColumn`（块集合 + `CacheSlot`），加载时按 `warmup_policy` 决定同步/异步预热或禁用、按 `mmap_field_ids` 决定字段是否走内存映射；查询时 `chunk_data_impl` 按 `(field_id, chunk_id)` 取块，`prefetch_chunks` 提前换入，块访问经 `PinWrapper` 固定代际，实现"按块算、按块取、按块换入"。

## 机制是什么

### 列 = 块集合 + 缓存槽

封存段的每个字段对应一个 `ChunkedColumnBase`，它持有一个 `CacheSlot<Chunk>`。`num_chunks_` 来自 `slot->num_cells()`，也就是缓存槽里的 cell 数；`num_rows_until_chunk` 记录每个块之前的行数，用来把全局行偏移翻译成 `(chunk_id, offset_in_chunk)`。块数据是定长的（或按变长类型用专门的 chunk 类型）。缓存槽既负责"块在不在内存"，也负责 pin 计数：读者 `PinCells(op_ctx, {chunk_id})` 拿到一个 `PinWrapper`，在它存活期间块不会被回收。

### 按块定位，不解压整列

给定行偏移，`GetChunkIDByOffset` 在 `num_rows_until_chunk` 数组上二分，直接返回所在块号；`GetChunkIDByOffsets` 批量做同样的事。取数时 `DataOfChunk` 只对目标块 `PinCells`，然后拿块内数据指针。整个过程不碰其他块，也没有"解压整列"的步骤——每块独立可读，这正是随机取块不必解压整列的原因。向量列还有 `Span(op_ctx, chunk_id)` 直接返回块上的 span 视图。

### 冷热分层：预热策略与 mmap 字段

加载路径上，`resolve_field_data_group_warmup_policy` 对一组字段聚出一个策略：`sync` 同步预热、`async` 异步预热、`disable` 不预热（首次访问时惰性换入）。策略来自 schema 的字段/集合级 warmup 配置、索引是否存在、以及字段是否 `ShouldPreload`。同时 `mmap_field_ids` 标记哪些字段走内存映射——mmap 字段的块由操作系统按需调页，不预热进内存；非 mmap 字段的块由缓存槽管理，预热策略决定何时换入。两条机制叠加，构成"热列常驻、冷列按需换入"。

### 缺块换入：首次慢、后续快

缓存槽的 cell 命中时直接返回内存中的块；未命中时加载对应 binlog 片段、构造块、放进槽里。第一次查询碰到冷块要付一次 I/O 与构造成本，所以慢；后续查询命中同一块就直接拿内存块，所以快。`prefetch_chunks` 允许查询或加载器提前把一批块换入，把 I/O 挪到查询之前。这就是"首次慢、后续快"的成因：不是查询算法变了，而是数据驻留状态变了。

### 上下游是谁

上游是 f41 讲的段加载器：`LoadSegments` 下发 `LoadFieldData`，封存段据此建列、建缓存槽、定预热策略。本层是 `ChunkedSegmentSealedImpl` 加 `ChunkedColumn` 与缓存槽。下游是查询执行器：按表达式拿到行偏移集合，转成块号，逐块 `Span`/`DataOfChunk` 取数，再拼成结果向量。段被释放时 `ManualEvictCache` 清空缓存槽块，`CancelWarmup` 取消未完成的异步预热。

<figure class="wiki-viz" data-viz="milvus-sealed-cache-hierarchy" data-kind="cache-hierarchy" data-title="封存段数据在盘、内存与缓存间的层级：热列常驻、冷列按需换入"></figure>

## 数据结构长什么样

### ChunkedColumnBase：一列的位置

`ChunkedColumnBase` 构造时接收一个 `CacheSlot<Chunk>` 与 `FieldMeta`，记下 `nullable_`、`data_type_`、`num_chunks_ = slot->num_cells()`，并用 `GetNumRowsUntilChunk().back()` 算出总行数。它提供三种取数视图：`DataOfChunk`（原始字节）、`Span`（定长列）、`StringViews`/`ArrayViews`/`VectorArrayViews`（变长与复合类型）。`GetChunkIDByOffset` 与 `GetChunkIDsByOffsets` 是块定位的入口，`PrefetchChunks` 是预热入口，`ManualEvictCache`/`CancelWarmup` 是回收入口。

### CacheSlot 的 cell 与 pin

缓存槽把一列切成若干 cell，每个 cell 对应一个块。读者拿到的是 `PinWrapper`：它在构造时增加 cell 的 pin 计数，析构时减少。只要 pin 还活着，块数据就稳定可读——这是并发查询与块回收能共存的基础。`SemiInlineGet(slot_->PinCells(op_ctx, {chunk_id}))` 同步等待 pin 就绪；`PinAllCells` 则 pin 全部块，用在需要全列扫描的场景。

### num_rows_until_chunk：块偏移数组

这是按块定位的核心索引：第 i 项存前 i 个块的行数前缀和。`GetChunkIDByOffset(offset)` 在这个数组上二分，找到满足 `until[i] <= offset < until[i+1]` 的块号。块大小不必完全相等——数组存的是实际前缀和，所以变长或末尾不满的块也能正确定位。`num_rows_until_chunk(chunk_id)` 返回某块之前的总行数，用来把块内偏移换回全局偏移。

### 运行时状态与发布状态

`ChunkedSegmentSealedImpl` 把段状态分成"已发布状态"与"运行时资源状态"。`CapturePublishedState()` 拿一份不可变快照，里面含字段布局、load_info、`field_data_ready_bitset` 与 `mmap_field_ids` 等；加载走 staged 状态，完成后用 `StagedStateCommitter.Publish` 一次性发布。查询只读已发布快照，不会看到加载到一半的列——这是"加载不半对外"在封存段的落点。

### warmup 策略的解析

`resolve_field_data_warmup_policy` 的优先级值得记下：系统字段直接返回请求里的显式策略；`ShouldPreload` 为假的字段返回 `disable`；向量字段且没有可用索引时，走向量索引的 warmup 策略（因为此时原始向量列就是搜索路径）；其余情况显式策略优先，否则回落字段级或集合级配置。`resolve_field_data_group_warmup_policy` 把组内各字段策略聚合成一个：`sync` 优先于 `async`，`async` 优先于 `disable`。

### 块类型家族

`ChunkedColumn` 按数据类型派生出 `ChunkedVariableColumn`（字符串/JSON）、`ChunkedArrayColumn`、`ChunkedVectorArrayColumn` 与定长的 `ChunkedColumn`，统一由 `MakeChunkedColumnBase` 按 `data_type` 选择。不同派生类共享 `ChunkedColumnBase` 的块定位与 pin 逻辑，只在"如何从块里取一段视图"上不同。这说明"按块取数"是统一骨架，变长类型只是换了取视图的方式。定长列用 `DataOfChunk` 拿到原始字节指针，向量列再经 `Span` 转成带类型的 span；变长列则由 `StringViews`/`ArrayViews` 按块内偏移切出视图。所有派生类都从同一个 `slot_` 取 cell，因此换入与回收的行为一致。

### field_data_ready_bitset 与列就绪门

已发布快照里的 `field_data_ready_bitset` 按字段 ID 记位：`num_chunk`、`num_chunk_data`、`chunk_size`、`chunk_data_impl` 几乎都先 `get_bit(ready, field_id)` 检查。位为 0 时，这些接口走保守回退（例如 `num_chunk` 直接返回 1、`chunk_size` 返回 0），而不会去访问一个还没构建好的列。这与 staged 加载相配合：只有 `StagedStateCommitter.Publish` 之后，ready 位和新列才一起对查询可见。可以说，ready 位是"这个字段的数据列已经可用"的单一事实来源，缺了它查询就可能碰到半构建的列。

<figure class="wiki-viz" data-viz="milvus-sealed-array-segments" data-kind="array-segments" data-title="分块列数据的块偏移段布局：每块独立索引、按块定位"></figure>

## 怎么实现的

### 第一步：LoadFieldData 进入 staged 加载

`ChunkedSegmentSealedImpl::LoadFieldData(load_info, op_ctx, is_replace)` 先拿 `reopen_mutex_`，`CapturePublishedState()` 拿到当前已发布快照，再 `CloneRuntimeResourceState` 与 `ClonePublishedState` 造一份临时 staged 状态，`StagedStateCommitter` 盯着它。真正的加载在 staged 上做，完成后 `MakeStateDelta`、`Publish` 一次性切换。这样查询始终读旧快照或新快照，不会读到中间态。

### 第二步：按 storage version 分派

内部 `LoadFieldData(load_info, segment_load_info, op_ctx, ...)` 按 `storage_version` 分派：值为 2 走 `load_column_group_data_internal`（Storage V2/V3 的列组格式），其余走 `load_field_data_internal`（旧格式逐列 binlog）。两条路径最终都产出 `ChunkedColumn` 与缓存槽，只是输入文件格式不同。这一层把"文件格式差异"挡在列构建之前。

### 第三步：列组加载决定字段与预热

`load_column_group_data_internal` 遍历 `load_info.field_infos`：先 `SortByPath` 整理 insert_files，从文件与 arrow schema 解析列组里的字段 ID 列表，过滤掉 schema 里没有的字段，算出 `milvus_field_ids`。`merged_in_load_list` 标记组内是否有字段需要加载。接着用 `resolve_field_data_group_warmup_policy` 对这一组字段聚出 warmup 策略，并把 `mmap_dir_path` 与策略带进后续的列构建上下文。

### 第四步：规划分块并建缓存槽

`PlanGroupChunkPacking` 按字段元信息、insert_files 与段/列组标识规划块打包方式。每列最终对应一个 `CacheSlot<Chunk>`：它知道列有多少 cell（块），每个 cell 怎么从 binlog 片段构造。`ChunkedColumnBase` 用 `slot->num_cells()` 初始化 `num_chunks_`，并从 `GetNumRowsUntilChunk()` 得到总行数。到这里，"列"已经从文件变成"块集合 + 缓存槽 + 偏移数组"。

### 第五步：预热策略落到块

聚合出的 warmup 策略决定何时把 cell 换入：`sync` 在加载期同步 pin 并构造全部块，查询时块已在内存；`async` 在后台预热，查询可能撞上尚未完成的块；`disable` 不预热，首次访问时惰性构造。`resolve_field_data_warmup_policy` 还把"向量列无索引"的情况强制按向量索引策略处理——因为这时原始向量列就是搜索路径，不能因为字段级配置是 disable 就让它每次现读。

### 第六步：mmap 字段走操作系统换页

`is_mmap_field(field_id)` 查运行时的 `mmap_field_ids` 集合。mmap 字段的块通过 `SelectChunkVectorPtr` 选择带 `MmapChunkDescriptor` 的实现（`FixedLengthChunk`/`VariableLengthChunk` 带 mmap 描述符），块数据由操作系统按需调页，不占进程预热内存；非 mmap 字段用普通内存块，由缓存槽的预热策略管理。这就是"冷块留盘"的两种形态：非 mmap 冷块在缓存槽外、首次访问时由 segcore 构造；mmap 冷块在文件映射里、首次访问时由 OS 缺页换入。

### 第七步：查询按偏移定位到块

查询拿到一组行偏移后，`get_chunk_by_offset(field_id, offset, op_ctx)` 先 `CapturePublishedState`，检查字段的 `field_data_ready_bitset`，再 `column->Prepare(op_ctx)` 确保列就绪，最后 `column->GetChunkIDByOffset(offset)` 返回块号。`num_chunk_data` 在快路径里也先查 ready 位、再 `Prepare`、再 `num_chunks()`。注意 `Prepare` 是按需的：它不保证所有块都在内存，只保证列结构就绪——真正的数据驻留由块级 pin 决定。

### 第八步：按块 pin 并取视图

`chunk_data_impl(field_id, chunk_id)` 取到列后调 `column->Span(op_ctx, chunk_id)`；变长列走 `chunk_string_view_impl` → `StringViews`，数组列走 `ArrayViews`。底层都是 `ChunkedColumnBase::DataOfChunk` 的模式：`SemiInlineGet(slot_->PinCells(op_ctx, {chunk_id}))` 拿到 `ca`，`ca->get_cell_of(chunk_id)` 得到块，返回块上的视图，并用 `PinWrapper` 持有 `ca` 保证读取期间块不被回收。整个过程只 pin 目标块，其他块不受影响。

### 第九步：批量偏移转成块号集合

`GetChunkIDsByOffsets(offsets, count)` 把一批行偏移批量翻译成块号列表，`ToChunkIdAndOffset` 是它的封装。`BulkIsValid` 用它一次 pin 多个块：`ToChunkIdAndOffset(offsets, count)` 得到 `(cids, offsets_in_chunk)`，然后 `PinCells(op_ctx, cids)` 一次 pin 所有相关块，逐行用块内偏移取值。这是"按块取数"在批量场景的高效形态：一次 pin、逐个读，避免每行都 pin 一次。

### 第十步：prefetch 把 I/O 挪到查询前

`prefetch_chunks(field_id, chunk_ids)` 先检查 ready 位，再 `column->PrefetchChunks(op_ctx, chunk_ids)`；`prefetch_chunks_locked` 是持锁版本，对整列预热。预热的本质是在查询真正到来前触发 cell 的构造/换入。它解释了"首次慢、后续快"可以被工程化改善：把已知会访问的块提前换入，首次查询也不慢——代价是预热本身要花内存与时间，且可能被证明是白预热（查询没用到）。

### 第十一步：回收与取消

段释放时 `ManualEvictCache` 调 `slot_->ManualEvictAll()` 清空所有块，`CancelWarmup` 取消未完成的异步预热。这两步保证释放段不会漏内存，也不会让后台预热在段释放后继续写已被回收的槽。`ChunkedColumnBase` 的析构函数里直接 `slot_->CancelWarmup()`，把取消做成 RAII。

### 第十二步：把全链路连起来

加载看：staged 状态 → 按格式分派 → 列组解析字段 → 规划块与缓存槽 → 按 warmup 策略预热或标记 mmap → Publish 发布。查询看：行偏移 → `GetChunkIDByOffset(s)` → `Prepare` → `PinCells` → `get_cell_of` → 块视图 → `PinWrapper` 持有直到读完。回收看：`ManualEvictCache`/`CancelWarmup`。三层围绕同一个"块"概念：加载时造块、查询时取块、释放时清块。理解这一点，就理解了为什么 Milvus 不把封存段当成一整块内存，而是当成一组可独立换入换出的块。

<figure class="wiki-viz" data-viz="milvus-sealed-cold-chunk-fork" data-kind="flow-chart" data-title="查询命中冷块时的换入分支：缺块触发从盘读入并入缓存"></figure>

## 一次操作里数据怎么变

看一个最小实例：某封存段一列 3 个块，块前缀行数为 `[0, 4096, 8192, 10000]`，加载时 warmup=`disable`、非 mmap，随后两次查询各取一行。

| 步 | 动作 | 数据形态 | 说明 |
|---|---|---|---|
| 0 | `LoadFieldData` | staged 状态、列组解析 | 尚未 Publish |
| 1 | 建列与缓存槽 | 3 个 cell，前缀 `[0,4096,8192,10000]` | 块布局就绪 |
| 2 | warmup=disable | 无 cell 被 pin | 冷段，块未换入 |
| 3 | Publish | 已发布快照含列与 mmap 标记 | 段对查询可见 |
| 4 | 查 offset=5000 | `GetChunkIDByOffset`→块 1 | 二分定位，不碰块 0/2 |
| 5 | `PinCells({1})` | 块 1 从盘构造并换入 | 首次慢 |
| 6 | 查 offset=5200 | 同块 1，缓存命中 | 后续快 |
| 7 | 段释放 | `ManualEvictAll` | 清空 3 个 cell |

第 4 步是全页的关键：`offset=5000` 落在块 1（前缀 4096..8192），`GetChunkIDByOffset` 二分前缀数组直接给出块号，查询完全不读块 0 与块 2 的数据。若这一列有一百万行，定位成本也只是 O(log 块数)——这就是"随机取块不必解压整列"的具体含义。

第 5、6 步展示了冷热差异的本质。第一次查块 1，cell 未命中，`PinCells` 触发从 binlog 构造块、放进缓存槽，付一次 I/O；第二次查同块的另一行，cell 已在内存，直接拿块视图。查询代码一行没变，慢的只有第一次——所以"首次慢、后续快"是数据驻留状态的变化，不是算法分支。

第 2 步的 `warmup=disable` 是刻意选择：如果这里改成 `sync`，第 1 步之后就会同步 pin 全部 3 个块，第 4 步查询时块 1 已在内存，首次也不慢，但加载时间变长、内存占用变高。这就是预热策略的权衡点：把 I/O 成本从查询时挪到加载时，总量不变，只是分布不同。

第 7 步回收时 `ManualEvictAll` 清掉所有 cell；若第 2 步选了 `async` 且预热还没跑完，析构里的 `CancelWarmup` 会先取消它，避免后台任务往已释放的槽里写块。两个动作合起来保证块生命周期闭合。

把两次查询连起来看，还能读出驻留状态的转移。第一次查 offset=5000 时，块 1 从冷变热——`PinCells` 触发构造、块进入缓存槽、pin 计数归零后块留在槽里。第二次查 offset=5200 仍落在块 1，cell 直接命中，无需再走 binlog。假如这中间有一次 `prefetch_chunks({1})`，块 1 会在查询到来前就被换入，那么连第一次查询也不会慢。换句话说，三次动作的差别只在"块何时进缓存"：加载期预热、查询前 prefetch、或查询时惰性换入，数据本身与查询算法完全相同。这正是分层设计的可贵之处——把 I/O 时机的选择权交给策略，而不是写死在查询路径里。

## 关键取舍

**按块组织列，而不是整列连续内存。** 优点：随机取块只 pin 目标块，定位 O(log 块数)，内存可按块换入换出；代价：要维护 `num_rows_until_chunk` 前缀数组与块级 pin，跨块扫描要处理多个块。

**预热策略把 I/O 从查询挪到加载。** `sync` 换查询首屏延迟为加载时间，`async` 折中，`disable` 省内存但首次查询慢。没有 universally correct 的选择，只有匹配工作集的选择；`resolve_field_data_warmup_policy` 的优先级规则就是对不同字段类型分别做这个选择。

**mmap 字段与缓存槽字段分开。** mmap 借操作系统按需调页，省去 segcore 自己的构造逻辑；非 mmap 由缓存槽精确控制预热与淘汰。代价是两套驻留机制并存，`is_mmap_field` 与 warmup 策略要协同判断，排障时要分清是缺页还是缺 cell。

**staged 状态加一次性 Publish。** 优点：加载中间态不对查询暴露，字段 ready 位与列结构一起切换；代价：链路里有已发布快照、staged 状态、运行时资源状态三套对象，理解成本高。

## 边界与常见误解

- **误解：封存段加载会一次把整列读进内存。** `warmup=disable` 时块惰性换入，`is_mmap_field` 为真时块由 OS 按需调页；只有 `sync` 预热才在加载期构造全部块。
- **误解：按行取数要解压整列。** `GetChunkIDByOffset` 在块前缀数组上二分定位，`PinCells` 只 pin 目标块，其他块不参与。
- **误解：首次查询慢是查询算法不同。** 查询代码不变，慢在冷块首次构造/换入；后续同块命中缓存即快。
- **误解：所有字段用同一预热策略。** `resolve_field_data_group_warmup_policy` 对组内字段聚合：sync 压 async、async 压 disable；向量列无索引时强制走向量索引策略。
- **误解：mmap 字段也由缓存槽预热。** mmap 字段的块由带 `MmapChunkDescriptor` 的 chunk 实现，靠 OS 缺页换入，不由 warmup 策略控制驻留。
- **误解：加载中的列能被查询看到。** 加载在 staged 状态上做，只有 `StagedStateCommitter.Publish` 之后的新快照才对查询可见，字段 ready 位同步切换。
- **误解：`Prepare(op_ctx)` 会把整列换入内存。** `Prepare` 只保证列结构就绪，数据驻留在块级由 `PinCells` 决定。
- **误解：段释放后异步预热还会继续。** `ChunkedColumnBase` 析构时 `CancelWarmup()`，`ManualEvictCache` 再 `ManualEvictAll()`，取消未完成任务并清空块。
- **误解：字段的 ready 位为 0 时接口还能正常取数。** `num_chunk`、`chunk_size`、`chunk_data_impl` 都先查 `field_data_ready_bitset`，位为 0 时走保守回退或抛错，不会访问未就绪的列。
- **误解：mmap 字段与非 mmap 字段的冷块换入由同一套机制负责。** mmap 冷块靠 OS 缺页，非 mmap 冷块由 `CacheSlot` 的 cell 构造；前者不进预热策略，后者受 warmup 控制。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/core/src/segcore/ChunkedSegmentSealedImpl.cpp` | `LoadFieldData` / `load_column_group_data_internal` | staged 加载入口与列组分块构建 |
| `internal/core/src/segcore/ChunkedSegmentSealedImpl.cpp` | `get_chunk_by_offset` / `chunk_data_impl` | 偏移定位块号、按块取视图 |
| `internal/core/src/segcore/ChunkedSegmentSealedImpl.cpp` | `prefetch_chunks` / `is_mmap_field` | 预热门换入、mmap 字段判定 |
| `internal/core/src/segcore/ChunkedSegmentSealedImpl.cpp` | `resolve_field_data_warmup_policy` | 字段/组级预热策略解析 |
| `internal/core/src/mmap/ChunkedColumn.h` | `ChunkedColumnBase` / `DataOfChunk` | 块集合、按块 pin 与取数 |
| `internal/core/src/mmap/ChunkedColumnInterface.h` | `GetChunkIDByOffset` / `PrefetchChunks` | 块定位与预热接口 |
| `internal/core/src/mmap/ChunkVector.h` | `ChunkSnapshot` / `clear` | mmap 块快照与回收 |

## 参考

- [Milvus 源码仓库：ChunkedSegmentSealedImpl.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/segcore/ChunkedSegmentSealedImpl.cpp)
- [Milvus 文档：Segment 与索引加载](https://milvus.io/docs/load-and-release.md)
- [Milvus 架构总览：QueryNode 内存与 mmap](https://milvus.io/docs/architecture_overview.md)

## 与主核 / AI 的关系

主核 `engine/db/` 的 buffer pool 把页按需读入内存、脏页回写，冷热由 LRU 与锁管理；Milvus 的封存段因为列不可变且按分析型查询访问，把同样的事做成了列块 + 缓存槽 + warmup 策略：块对应页、pin 对应闩锁、预热策略对应预取启发式、mmap 字段对应 OS 级换页。两者都坚持"按需驻留、并发读稳定"，但一个围绕可变页与事务，一个围绕不可变列块与快照。

对 agent 工程有五条启示：其一，把大对象切成可独立换入的块，能让随机访问只付局部成本；其二，用前缀数组把全局偏移翻译成块号，定位快且能容纳不等长块；其三，把预热做成可配置策略（sync/async/disable），让 I/O 成本在加载与查询之间可调；其四，让读者用 pin 固定正在读的那一代数据，可无锁并发又能安全回收；其五，加载中间态用 staged 加一次性发布，读者永远只见完整状态。
