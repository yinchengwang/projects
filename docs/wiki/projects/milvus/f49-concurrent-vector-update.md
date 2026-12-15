---
project: milvus
feature: concurrent-vector-update
title: 并发向量 ConcurrentVector 的安全更新：单写追加与无锁读快照如何共存
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/segcore/ConcurrentVector.h
    symbols: [ConcurrentVector, ConcurrentVectorImpl, ThreadSafeValidData, write_data_raw, acquire_chunks, share_chunk_storage, get_span_base, offset_mapping_, valid_data_ptr_]
  - path: internal/core/src/mmap/ChunkVector.h
    symbols: [ChunkSnapshot, acquire, counter_, emplace_to_at_least, clear]
  - path: internal/core/src/common/GrowingOffsetMapping.h
    symbols: [GrowingOffsetMapping, Append, ValidCountBelow, GetPhysicalOffset, counts_]
  - path: internal/core/src/segcore/Record.h
    symbols: [get_barrier]
  - path: internal/core/src/query/SearchOnGrowing.cpp
    symbols: [acquire_chunks, PinGrowingIndex, CoveredRowEnd, FillEmptySearchResult]
---

# 并发向量 ConcurrentVector 的安全更新：单写追加与无锁读快照如何共存

## 先讲个场景

一个 growing 段正在被持续写入：数据节点把新插入的向量一批批追加到段里，与此同时查询节点正对这个段做暴力搜索。写入在往列数组尾部加行，读取在从头扫列算距离——两者跑在同一个进程的同一块内存上。如果读取时正好赶上写入把某列改到一半，就可能读到"这一行的向量是新值、主键还是旧值"的半行状态，这种撕裂的行一旦进入结果就是数据错误。

更微妙的是，growing 段有多列（主键、时间戳、向量、标量列、validity 位图），每列是一个独立的 `ConcurrentVector`。即使每列内部的写入是原子的，查询跨列取一行时也可能撞上"向量列已经加了新行、标量列还没加"的中间态。系统必须回答：**读凭什么相信它看到的是一组一致的行，而不是写入进行到一半的切面？**

这里要先纠正一个常见想象。选题里说"多线程同时写入 growing 段时列数据加锁保护"，但从这份源码看，growing 段的写入模型是**单写者**：`GrowingOffsetMapping` 的注释写得很清楚——每个 vchannel 由单个 goroutine 驱动，行按预留的逻辑顺序逐批到达；`append_mutex_` 只是用来在契约被违反时触发顺序断言，读路径根本不碰它。真正的并发控制不是"给写加锁"，而是"写只追加、读拿快照、可见性靠 MVCC 水位"。这一页按源码还原这套机制。

<figure class="wiki-viz" data-viz="milvus-concurrent-write-read-seq" data-kind="sequence-diagram" data-title="写线程追加与读线程扫描的交错时序：读先 pin 快照、再按 MVCC 边界无锁扫"></figure>

## 一句话职责

`ConcurrentVector` 用只追加的分块存储承载 growing 段的列数据，写入通过 `write_data_raw`/`emplace_to_at_least` 在预留偏移处填充、只增不搬；读取通过 `acquire_chunks()` 一次 pin 住一个 `ChunkSnapshot`（generation + 计数），再用 `get_barrier` 算出的可见行数边界扫描——写不阻塞读，读也不阻塞写，一致性来自"快照固定了存储代际、MVCC 固定了行范围"。

## 机制是什么

### 单写者 + 无锁读的整体模型

并发控制的第一个事实是写入者只有一个。`GrowingOffsetMapping.h` 的并发模型注释写明：growing 段的行按预留逻辑顺序逐批到达，由单个 goroutine 驱动；所有发布通过一个对 `counts_` 的 release-store 完成，读者一次 acquire-load 同时固定 `(valid_count, total_count)` 快照并让下面的所有数组内容可见。读路径不取任何锁——两个方向都是按偏移寻址的稠密数组，放在固定脊背的分块里，追加永远不会移动已经可见的条目。

这套设计取代了旧的"两个 `std::unordered_map` + `shared_mutex`"方案。旧方案里锁存在的唯一理由是并发 rehash 会让 `find()` 未定义，而且每个 valid 行在两个 map 里约花 64 字节。新方案只用一条 int32 数组（physical→logical），每个 valid 行 4 字节，null 行不占空间——稀疏可空列只为真正存的向量付费。这是"安全更新"与"空间效率"同时改善的一个少见案例。

### 列数据的分块存储：追加不搬动

`ConcurrentVectorImpl` 把每列的数据放在 `chunks_ptr_`（`ChunkVectorBase<Type>`）里。它有几个关键不变量：`chunks_ptr_` 在整个列的生命周期里稳定不重新赋值，`num_chunk()` 因此可以安全地直接读那个原子 `counter_`；`clear()` 只在容器内部互斥锁下交换 chunk 集合，已经 `acquire()` 出快照的读者仍持有旧集合的 shared_ptr，回收不会把正在读的缓冲抽走。

写入路径 `write_data_raw` 先把逻辑偏移换算成存储偏移：若启用紧凑映射存储，则从 `offset_mapping_.GetValidCount()` 取当前有效数作为存储起点，用 `bulk_is_valid_range` 一次性把这批行的 validity 读出来（一次加锁而不是逐行），`Append` 进映射；否则存储偏移就是逻辑偏移。然后 `emplace_to_at_least` 确保有足够 chunk，最后 `set_data` 把源数据切段填进各 chunk。整个过程只往尾部加、不重排既有行。

### validity 位图：固定分块的 deque

`ThreadSafeValidData` 是 growing 段的可空位图存储。它用 `std::deque<FixedVector<bool>>` 装固定大小的 per-chunk 缓冲，这样一旦 chunk 被追加，它的缓冲再也不移动——`get_chunk_data()` 返回的裸指针在并发插入（只在尾部加 chunk）期间始终有效。源码注释明确说这取代了可 resize 的 `FixedVector<bool>`：后者在插入时重分配，会让并发查询缓存的 validity 指针变成悬垂指针。

写入时 `set_data_raw` 在 `unique_lock<shared_mutex>` 下先 `check_no_gap` 校验无空洞（写入偏移不能越过当前长度，否则会发布一段没人写过的区间、读回来是垃圾），再 `reserve_to` 扩容、`write_bits` 逐块写位。读取时 `is_valid`、`bulk_is_valid`、`get_chunk_data` 都在 `shared_lock` 下取。注意一个契约：`get_chunk_data()` 借出的指针只能在本 chunk 范围内读，且调用方必须保证没有读者在重写这段已可寻址区间——这是"裸指针借出、非锁"模型要求的外部静止条件。

### 读快照：acquire 一次 pin 住代际

读路径的核心是 `acquire_chunks()`，它转发到 `chunks_ptr_->acquire()`。`acquire()` 在容器内部互斥锁下把 `{vec_, counter_.load()}` 作为一个 `ChunkSnapshot` 一起锁定——源码注释强调这是"读操作与写者同步的唯一地点"，这样 chunk 集合与它的计数不会来自不同代际。`ChunkSnapshot` 里的 `storage`（shared_ptr）负责保活：`clear()` 交换集合后，持有快照的读者仍在自己 pin 的那代集合上走，-search 的逐块读全部走带 `snap` 参数的重载，不再加锁。

`ConcurrentVectorImpl::empty()` 是这条纪律的范例：它先 `acquire()` 一个快照，再遍历快照里每个 chunk 的 size，而不是把裸 `size()`（一次 counter_ 读）和逐下标的访问器分开——那样两者之间若插入 `clear()`，就会把一次普通的空判断变成抛出的断言。同理 `get_physical_element(snap, ...)` 也用快照版访问，保证 `try_remove_chunks` 不能在读的中途释放缓冲。

### 可见性边界：快照不负责行可见

一个必须分清的职责：`ChunkSnapshot` 只固定"哪一代存储"，**不决定哪些行可见**。`ChunkVector.h` 的注释写明，行可见性由调用方的 MVCC 边界负责，快照之后追加的 chunk 永远不会被寻址到。查询侧 `SearchOnGrowing` 先把可见边界算出来：`plan_bound = info.active_count_ >= 0 ? info.active_count_ : segment.get_active_count(timestamp)`，然后才 `vec_ptr->acquire_chunks()`。也就是说，先定"能看到第几行"，再 pin"读哪一代存储"，顺序不可颠倒。

`Record.h` 的 `get_barrier(record, timestamp)` 是边界计算的实现：它对 `record.timestamps()` 做二分，返回第一个时间戳大于查询 ts 的位置——这个位置就是"ts 时刻已插入的行数"。查询只用这个 barrier 之前的行，后面的行要么还没插入、要么对查询不可见。

### 行号映射：逻辑到物理的无锁换算

当列启用紧凑映射存储时，逻辑行号与物理存储位置不再相等（null 行不占物理槽）。`GrowingOffsetMapping` 提供双向换算：`GetPhysicalOffset(logical_offset)` 在 physical→logical 严格递增的数组上二分，O(log valid_count)，null 行返回 -1；`GetLogicalOffset(physical)` 反向。`ValidCountBelow(logical_bound)` 用二分算出某个可见逻辑边界之前有多少有效行，供搜索扫描确定物理上界——源码特别警告查询**绝不能**用 `GetValidCount()` 当扫描边界，因为那个计数包含查询固定可见边界之后发布的行。

<figure class="wiki-viz" data-viz="milvus-concurrent-rowcount-state" data-kind="collection-state" data-title="并发追加下各列的当前行数状态：各列同进同退，可见边界 lag 于物理行数"></figure>

## 数据结构长什么样

### ConcurrentVectorImpl 的成员

`ConcurrentVectorImpl` 持有 `elements_per_row_`（每行的元素数，向量列等于维度）、`chunks_ptr_`（列数据块容器，稳定不换）、`valid_data_ptr_`（可空位图，可为 null）、`use_mapping_storage_`（是否紧凑存储）与 `offset_mapping_`（逻辑/物理行号映射）。`TraitType` 依据 `is_type_entire_row` 与元素类型在 `FloatVector`/`Float16Vector`/`BFloat16Vector`/`Int8Vector`/`BinaryVector` 间选择，决定 `get_span_base` 如何把 chunk 数据 reinterpret 成带维度的 Span。类显式删除拷贝与移动构造——列不可被搬动，这也是"缓冲地址稳定"的一部分。

### ChunkSnapshot 的两字段

`ChunkSnapshot` 只有两个字段：`std::shared_ptr<void> storage` 与 `int64_t count`。`storage` 持有那一代 chunk 集合的共享所有权，`count` 是与该代一起发布的 chunk 数。一旦 acquire，`storage` 保活、`count` 定界，后续所有 `get_chunk_data(snap, i)` / `get_chunk_size(snap, i)` 都按 snap 索引，不碰实时 counter_。它把"storage 与 count 必须同代"这个易错的时序约束封装进一个不可变值里。

### 分块 chunk 与 counter_

`ChunkVectorBase` 用原子 `counter_` 记录已发布的 chunk 数。`emplace_to_at_least(chunk_num, chunk_size)` 先把原始存储全部分配好、逐个 move 构造 chunk，成功一个才 `++counter_`——这样分配失败只会留下"计数之外"的槽，不会被读端看到。`size()` 直接返回 counter_，注释说它可能变旧、但不会撕裂。`clear()` 把 counter_ 归零并在内部锁下交换集合，保证 counter 与集合一起提交。

### GrowingOffsetMapping 的计数对

`counts_` 是一个 `std::atomic<uint64_t>`，把 `(valid_count, total_count)` 打包进一次原子读写：读者一次 acquire-load 就固定住两个计数，不会有"读到新 valid、旧 total"的错配。物理→逻辑数组放在固定脊背的几何增长分块里，第 c 块装 `kFirstChunk << c` 个条目，总分配不超过实际行数的 2 倍，小映射从 4KB 起步。逻辑→物理是二分，点查成本低；批量转换用游标 galloping，全区间遍历是 O(N)。

### validity 的分块 deque

`ThreadSafeValidData` 的成员是 `mutex_`（shared_mutex）、`chunks_`（deque of FixedVector<bool>）、`size_per_chunk_` 与 `length_`（实际元素数）。写按预留偏移定位（`element_offset`），读按 `offset / size_per_chunk_` 找块、`offset % size_per_chunk_` 找位。批量读 `bulk_is_valid_range(start, count, out)` 在单次锁内处理连续区间，正是紧凑存储写路径 `write_data_raw` 读 validity 时用的接口——它避免逐行加锁。

### 可见行边界 get_barrier

`Record::get_barrier` 输入一个 record（含 `timestamps()` 与 `row_count()`）和查询时间戳，二分返回第一个 `timestamp > ts` 的下标。这个下标同时是"ts 时刻可见行数"与"deleted_mask_ 的 insert_barrier"——上一页删除位图与这一页并发追加在这里交汇：`Query(bitset, insert_barrier, query_ts)` 用它限制哪些行可被标删，搜索用它限制扫到哪一行。

### 类型分层与专用特化

`ConcurrentVector<Type>` 只是 `ConcurrentVectorImpl<Type, true>` 的一层薄封装，真正撑起不同列类型的是一组显式特化：`std::string`、`Json`、`Array`、`ArrayValue`、`VectorArray`、`SparseFloatVector` 各有自己的 `ConcurrentVector` 特化，`FloatVector`/`BinaryVector`/`Float16Vector`/`BFloat16Vector`/`Int8Vector` 则落到 `ConcurrentVectorImpl<Type, false>` 的向量分支。分界点在于"一行是不是一个整值"：`is_type_entire_row=true` 的列（标量、字符串、稀疏）每行就是一个元素，`get_span_base` 直接 `get_span(snap, chunk_id)`；向量列每行是 `elements_per_row_` 个浮点，`get_span_base` 要把 chunk 数据 cast 成 `Span<TraitType>` 再带上维度。这个 `elements_per_row_` 在构造时确定，写入时 `set_data` 的 `copy_to_chunk(... element_count * elements_per_row_ ...)` 与读取时 `get_element` 的 `chunk_offset * elements_per_row_` 处处成对出现——它是跨类型复用同一套分块机制的接缝。

### 三种存储后端的选择

`SelectChunkVectorPtr<Type>(mmap_descriptor)` 在构造时按类型与是否有 `MmapChunkDescriptor` 选后端：普通内存 chunk 向量、mmap chunk 向量，以及 `ThreadSafeChunkVector`。它们都实现 `ChunkVectorBase<Type>` 的同一组虚函数（acquire、emplace_to_at_least、copy/move_to_chunk、快照版 get_chunk_data），所以上层 `ConcurrentVectorImpl` 完全不感知数据在内存还是文件里。这也是 `is_mmap()` 与 `share_chunk_storage()` 能统一工作的原因——增量索引通过 `share_chunk_storage()` 拿到的 `shared_ptr<ChunkVectorBase<Type>>`，无论后端是什么，都能按快照安全读。

<figure class="wiki-viz" data-viz="milvus-concurrent-halfrow-fork" data-kind="flow-chart" data-title="读到写一半行的判定与等待分支：先定可见边界、pin 快照、按边界扫"></figure>

## 怎么实现的

### 第一步：写入前先定偏移与 validity

写入一批行时，调用方（`SegmentGrowingImpl::Insert` 等）先按预留的逻辑偏移写好 validity，再调 `write_data_raw`。源码注释明确这个先后依赖：紧凑存储路径在 `write_data_raw` 里 `bulk_is_valid_range` 读回 validity，正因为调用方已经在同一偏移写过它，这次读回才是良定义的。若顺序颠倒，读回的是未初始化值，紧凑映射就会把行放到错误位置。

### 第二步：紧凑映射追加与 validity 统计

若 `use_mapping_storage_` 为真，`write_data_raw` 取 `storage_offset = offset_mapping_.GetValidCount()`，把这批 validity 读进临时数组，用 `std::count` 统计有效行数 `valid_count`，再 `offset_mapping_.Append(valid_data, element_count, element_offset, storage_offset)`。null 行不进入物理存储，只占 logical→physical 的一个 -1 查表结果。若 `valid_count == 0`（整批全 null），后面不会碰 chunk 存储。

### 第三步：扩容与切块填充

`emplace_to_at_least(upper_div(storage_offset + valid_count, size), elements_per_row_ * size)` 确保 chunk 数量够。随后 `set_data` 按 chunk 边界把源数据切成首段、中段、尾段：`chunk_offset + element_count <= size_per_chunk_` 时一次 `fill_chunk` 搞定，否则先填首段剩余空间、循环填中间整块、最后填尾段。`fill_chunk` 再按是否 `Move` 调 `chunks_ptr_->move_to_chunk` 或 `copy_to_chunk`，并可附一个 `check_data_valid` 回调逐元素校验 validity。

### 第四步：写者只追加，读者 pin 代际

写入从不搬运已发布的 chunk。`clear()` 若发生，是在容器内部锁下交换集合，旧集合由持快照者保活。读者进来第一件事是 `acquire_chunks()`，把 `{storage, count}` 作为不可分割的一代 pin 住。源码注释标出这是唯一的读写同步点：若先读裸 `size()` 再逐块访问，中间一次 `clear()` 就会让访问器对着新集合断言旧下标——`empty()` 与快照版访问器都是为消除这个窗口而写。

### 第五步：查询先算可见边界再 pin 快照

`SearchOnGrowing` 的顺序是硬约束：先算 `plan_bound`（来自 plan 层的 `active_count_` 或从时间戳经 `get_active_count` 推导），再 `acquire_chunks()`，再 `PinGrowingIndex` 看增量索引是否已经覆盖到 `plan_bound`。注释解释为何必须先定边界：独立发布的向量 reader 可能已经覆盖更大的范围（由别的 owner 喂进来的行），但那段范围对当前查询还不可见——不能因为索引 cover 了就扫过去。

### 第六步：按边界扫描，半行不进结果

搜索的可见行数取 `min(plan_bound, index.CoveredRowEnd())`（走索引时）或直接按 `plan_bound`（暴力时）。快照固定了"能读哪一代存储"，边界固定了"能读到第几行"，两者相乘保证读者永远落在写入完成的行范围内。写入进行到一半的那一批行，要么时间戳大于查询 ts 被 barrier 排除，要么还没进入已发布的 chunk——不会有第三种"半行"状态进入距离计算。若快照空且 `ValidCountBelow(plan_bound) == 0`，直接 `FillEmptySearchResult` 返回空。

### 第七步：读不阻塞写的边界

读路径对 `chunks_ptr_` 只做快照访问，对 validity 只在 `is_valid`/`bulk_is_valid` 处取短暂 `shared_lock`，对 offset mapping 完全无锁（原子计数 + 固定脊背数组）。写者只在扩容、追加、validity 写入时持锁，且这些锁都不被读取 snapshot 的扫描路径长时间占用。结果是"读不阻塞写"成立，**但边界是显式的**：`get_chunk_data()` 借出的裸指针若被拿去跨 chunk 长期持有、或有人重写已可寻址区间，静止条件就被破坏——这是调用方必须守的契约，不是容器能自动保证的。

## 一次操作里数据怎么变

看一个 growing 向量列从 2 行涨到 6 行、并发一次查询的例子。初始：向量列 chunk 0 Cell 有 2 行，`counter_ = 1`，`offset_mapping_.counts_` 记 `(valid=2, total=2)`，validity 位图长度 2。

**写入一批 2 行（全 valid）**：调用方先写 validity 位 `[1,1]` 到偏移 2。然后 `write_data_raw`：`storage_offset = GetValidCount() = 2`，`Append` 把逻辑 2、3 映射到物理 2、3，`valid_count=2`。`emplace_to_at_least` 确认 chunk 0 还装得下，`set_data` 把两行拷到偏移 2、3。`length_` 推到 4，`counts_` release-store 成 `(4,4)`。整个过程没有移动第 0、1 行。

**查询 ts 落在第 3 行可见**：`get_barrier` 对 timestamps 二分得 `plan_bound=3`（第 3、4 行... 时间戳更大或还没到）。查询 `acquire_chunks()` 拿到 `{storage=当前集合, count=1}` 的快照，扫 chunk 0 的第 0–2 行。此时若写者正在追加第 4、5 行，它改的是偏移 4、5——快照的 count 还是 1，但 MVCC 边界只到 2，所以新行根本不在扫描范围。读者看到的是"写入前"的一致切面。

**写入再追加 2 行、跨 chunk**：`size_per_chunk_` 假设为 4，追加到偏移 6 时 `emplace_to_at_least` 新增 chunk 1，`counter_` 变 2。旧查询手里的快照仍指向只有 chunk 0 的旧集合（count=1），它继续扫旧集合、完全不受影响；新查询 `acquire()` 才拿到 count=2 的新快照。这就是"generation + shared_ptr 保活"兑现的一致性。

**清空的边界**：若此时 `clear()` 把 counter_ 归零并交换集合，旧查询靠快照里的 `storage` 继续读旧集合，不会崩；但一个先读了裸 `size()`、后按旧下标访问 chunk 的路径会踩到断言——这正是 `empty()` 改用单快照遍历的原因。

再看一个跨列的分歧场景，说明为什么"各列行数同进同退"不能靠假设。假设一批插入因为某列的 `check_source_span` 校验失败而在中途抛异常：validity 已经写好、主键列已追加到 4 行，但向量列因为 payload 长度不符没有写入，仍停在 2 行。此时若查询直接按 `plan_bound=4` 扫向量列，就会去读不存在的第 2、3 行向量。系统的防线在于：可见边界不是从"某列当前有多少行"推导的，而是从 `timestamps()` 二分出来的 `get_barrier`——那批未成功写入的行没有有效时间戳推送，不会进入 barrier 的可见范围；同时查询侧 `waitSegmentReadGateRetry` 会在段还没就绪时重试。换句话说，"列数不一致时等待对齐"不是真的去比较各列行数然后 sleep，而是靠 MVCC 水位 + 段读门把未完成的批次挡在可见边界之外。

最后把时序串成一条完整的读路径：段收到查询 → 通过 `get_active_count(timestamp)` 或 plan 下发的 `active_count_` 定 `plan_bound` → `vec_ptr->acquire_chunks()` pin 住这一刻的 chunk 代际 → `PinGrowingIndex` 判断索引覆盖到哪 → 取 `min(plan_bound, CoveredRowEnd)` 作为实际扫描上界 → 逐 chunk 用快照版 `get_span_base(snap, chunk_id)` 取 Span → 对每行做距离计算，有效边界之外的行根本不会被枚举。整条链里没有任何"读写同一把锁"的地方；写者可以持续往尾部追加，读者拿的是被冻结的过去。这就是"多线程同时写入 growing 段、查询读到一致快照"在这份源码里的真实形态——单写者、只追加、快照保活、MVCC 定界，四者缺一不可。

## 关键取舍

**单写者 + 断言式防御，而非多写者加锁。** `append_mutex_` 只在写侧、只为抓乱序契约违反，读侧完全无锁。收益是读路径零锁竞争；代价是依赖"每 vchannel 单 goroutine"这个外部约束，一旦被打破就靠 `AssertInfo` 报错而不是自动修复。

**只追加 + 快照保活，而非原地更新。** 写入不搬动已发布行，读用 `ChunkSnapshot` pin 住代际。收益是读写互不阻塞、读者永不看到撕裂行；代价是 `clear()` 后旧集合要靠 shared_ptr 延迟释放，内存回收不是即时的（对段而言是"立即归还但快照持有者延后释放"）。

**原子计数对发布 offset mapping，而非 shared_mutex。** `counts_` 一次 release/acquire 固定 `(valid, total)`。收益是读零锁、每 valid 行只 4 字节；代价是 point lookup 要 O(log valid_count) 二分，且 append 必须严格升序（靠断言守）。

**MVCC 边界与存储快照分离。** 快照管"哪代存储"，barrier 管"哪些行可见"。收益是两个关注点解耦，索引可能超前覆盖也不会误读；代价是调用方必须按"先定边界、再 pin 快照"的顺序写，顺序错了注释里那一整段 bug 就会复现。

## 边界与常见误解

**误解一：growing 段支持多线程并发写入。** 不支持。源码明确是单写者模型，行按预留逻辑顺序逐批到达，`append_mutex_` 只是防御性断言，不是让多写者安全并发的锁。

**误解二：读会阻塞写、写会阻塞读。** 读路径对列数据走无锁快照、对 offset mapping 完全无锁，只在 validity 点查处取短暂 shared_lock；写者扩容/追加时不持有被读扫描长期占用的锁。真正的同步点只有 `acquire()` 一次。

**误解三：`ChunkSnapshot` 决定行可见性。** 不决定。它只固定"哪一代 chunk 集合 + 那一代的 chunk 数"；哪些行可见由查询的 `get_barrier`/`active_count_` 边界决定，快照之后追加的 chunk 永远不被寻址。

**误解四：查询可以用 `GetValidCount()` 当扫描边界。** 绝对不行。源码注释专门警告：这个计数包含查询固定可见边界之后发布的行，用它做边界会读到未确认、对查询 ts 不可见的行。正确做法是把 plan 层边界经 `ValidCountBelow` 换算。

**误解五：validity 的裸指针可以随便长期持有。** 不行。`get_chunk_data()` 借出的指针只在本 chunk 范围内有效，且调用方必须保证没有读者在重写这段已可寻址区间——这是外部静止条件，容器只能靠 `check_no_gap` 守"无空洞"，守不了这个。

**误解六：追加会移动已有行、让读缓存的指针失效。** 不会。chunk 用固定大小缓冲放在 deque/spine 里，追加只在尾部加，`clear()` 在容器内部锁下交换、旧集合由快照 shared_ptr 保活。这正是 `ThreadSafeValidData` 从可 resize 的 `FixedVector<bool>` 换成分块 deque 的原因。

**误解七：索引 cover 了就能直接扫到那个范围。** 不一定。`PinGrowingIndex` 拿到的增量索引可能覆盖到比 `plan_bound` 更大的范围（别的 owner 喂进来的行），必须先 `min(plan_bound, CoveredRowEnd())` 夹到可见边界内。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/core/src/segcore/ConcurrentVector.h` | `ConcurrentVectorImpl` / `write_data_raw` | 单写追加、逻辑/物理偏移换算、切块填充 |
| `internal/core/src/segcore/ConcurrentVector.h` | `ThreadSafeValidData` | 分块 validity 位图、裸指针借出的静止契约 |
| `internal/core/src/segcore/ConcurrentVector.h` | `acquire_chunks` / `share_chunk_storage` | 读快照 pin 代际、共享 chunk 所有权 |
| `internal/core/src/mmap/ChunkVector.h` | `ChunkSnapshot` / `acquire` / `counter_` | 代际+计数一起锁定、原子发布 chunk |
| `internal/core/src/common/GrowingOffsetMapping.h` | `GrowingOffsetMapping` / `counts_` / `ValidCountBelow` | 无锁行号映射、计数对原子发布、可见边界换算 |
| `internal/core/src/segcore/Record.h` | `get_barrier` | 由查询时间戳算可见行数边界 |
| `internal/core/src/query/SearchOnGrowing.cpp` | `PinGrowingIndex` / `CoveredRowEnd` | 索引覆盖判定与可见边界夹取 |

## 参考

- [Milvus 源码：ConcurrentVector.h](https://github.com/milvus-io/milvus/blob/master/internal/core/src/segcore/ConcurrentVector.h)：growing 列的分块存储、validity 与快照访问器。
- [Milvus 源码：GrowingOffsetMapping.h](https://github.com/milvus-io/milvus/blob/master/internal/core/src/common/GrowingOffsetMapping.h)：单写者无锁映射的并发模型与计数对发布。
- [Milvus 源码：ChunkVector.h](https://github.com/milvus-io/milvus/blob/master/internal/core/src/mmap/ChunkVector.h)：ChunkSnapshot 的代际 pin 与 counter_ 发布。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）若让写事务与读事务并发访问同一行，通常靠锁或 MVCC 版本链隔离；Milvus 的 growing 段走了一条更轻的路：写只追加、读 pin 快照、可见性靠时间戳水位，把"并发安全"压缩成几个原子发布点。五条工程启示：

1. **能只追加就别原地改。** append-only 让读缓存的指针天然稳定，省掉一整类悬垂指针 bug——`ThreadSafeValidData` 换掉可 resize 向量就是冲着这个。
2. **把易错时序封装成不可变值。** `ChunkSnapshot` 把"storage 与 count 必须同代"塞进一个结构体，调用方无法拼出跨代组合——给 agent 设计并发读取时，应把一致性约束做成类型，而不是靠文档提醒。
3. **原子发布一对相关计数。** `counts_` 把 `(valid, total)` 放进一次原子读写，读者绝不会错配；设计任何"多字段一起可见"的状态都应考虑打包放进一个原子字。
4. **"能力覆盖"不等于"可见"。** 增量索引 cover 到更远，仍要夹到 MVCC 边界——能力与可见性是两个正交维度，agent 的工具能返回某结果不代表那个结果对当前上下文可见。
5. **外部契约要在代码里写死。** 单写者、按序追加、借出指针的静止条件，都靠注释与断言显式化。并发系统的很多正确性依赖无法由数据结构自证，必须把契约写在调用点。
