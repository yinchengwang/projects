---
project: milvus
feature: pk-index-merge
title: 删除向量合并与主键索引维护：压缩后的段如何恢复 O(1) 主键定位
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/segcore/storagev2translator/SystemIndexTranslator.cpp
    symbols: [PkIndexTranslator, PkIndexCell, create_offset_map, estimate_pk_index_bytes]
  - path: internal/core/src/segcore/storagev2translator/SystemIndexTranslator.h
    symbols: [PkIndexCell, PkIndexTranslator, bulk_get_int64_pks_by_offsets]
  - path: internal/core/src/segcore/InsertRecord.h
    symbols: [OffsetMap, OffsetOrderedArray, OffsetOrderedMap, CompressedInt64PkArray, BruteForceSelectivity]
  - path: internal/core/src/segcore/ChunkedSegmentSealedImpl.cpp
    symbols: [bulk_subscript_from_state, PinPkIndex]
  - path: internal/core/src/segcore/ChunkedSegmentSealedImpl.h
    symbols: [search_pks, search_pks_with_two_pointers_impl, pk_lower_bound]
  - path: internal/datanode/compactor/segment_writer.go
    symbols: [SegmentWriter, WriteRecord, NewPrimaryKeyStats]
  - path: internal/storage/sort.go
    symbols: [MergeSort, compareWithLast, saveLast]
---

# 删除向量合并与主键索引维护：压缩后的段如何恢复 O(1) 主键定位

## 先讲个场景

一个段写满后，查询侧按主键点查一行（"把主键 42 那条的向量取出来"）要快，否则每次都全段扫描。段在写入期靠 `pk2offset` 这个内存索引把主键映射到行偏移，但压缩重写之后，输出段是一个新段——旧段的索引不会跟着搬过去。那么新段的主键索引从哪来？

源码给出的答案和直觉不太一样。压缩侧并不直接构造 `pk2offset` 索引，它做两件事：一边用 `EntityFilter` 把删除行与过期行从归并流里过滤掉，一边由 `SegmentWriter` 逐行喂 `pkstats`（主键统计：最小值、最大值与 Bloom Filter），最后序列化进段的 stats。真正的主键索引是在**新段被加载时**由 C++ 侧的 `PkIndexTranslator` 从主键列现场构建的：遍历主键列的每个 chunk、逐行 `insert(pk, offset)`、`seal()` 排序，得到可二分的有序数组；同时构建反向的 `offset2pk` 压缩数组。也就是说，"压缩合并时同步维护主键到行位的索引"要读准：**同步维护的是主键统计与有序的主键列，`pk2offset` 索引是加载时按列重建的**。

这一页把整条链讲透：压缩侧如何用归并保证主键有序、如何过滤删除行、写了哪些主键元数据；加载侧如何从主键列构建索引、索引的键值布局长什么样、按主键点查的两跳轨迹在哪里、以及排序段为什么可以完全不建 `pk2offset`。

## 一句话职责

压缩在重写段时过滤掉删除与过期行、把主键列按序写出并累积主键统计；新段加载时 `PkIndexTranslator` 从主键列重建 `pk2offset` 有序数组与 `offset2pk` 压缩数组，使按主键点查变成"索引定位偏移、偏移直达数据行"的两跳操作。

## 机制是什么

### 它解决什么

**第一，让点查不必全段扫描。** `OffsetOrderedArray` 在 `seal()` 时按主键排序，`find(pk)` 用 `std::lower_bound` 二分找到第一个相等的主键，返回它的所有行偏移。点查从 O(N) 线性扫降到 O(log N) 二分；一个主键只有一行时，就是一次比较链加一次取偏移。

**第二，用压缩的反向数组省内存。** `CompressedInt64PkArray` 存的是 `offset → pk`：全局最小值做 base，每 128 行一个 block，块内以块最小值为基准做 bit-packing 的差分编码，随机访问 O(1)。int64 主键的"按偏移取主键"不需要去读原始列，直接从压缩数组 `bulk_at` 出来。

**第三，排序段干脆不建正向索引。** `PkIndexTranslator::get_cells` 只在 `!is_sorted_by_pk` 时构造 `pk2offset`。排序段的主键列本身有序，查主键走 `search_pks_with_two_pointers_impl` 的双指针路径（`pk_lower_bound` 定位），反向 `offset2pk` 仍在，`pk2offset` 被省掉。`estimate_pk_index_bytes` 如实反映这一点：int64 排序段只算 `num_rows * sizeof(int64_t)`，未排序段算两倍；varchar 排序段直接是 0。

### 它不解决什么

- **不在压缩期构造 `pk2offset`。** 压缩输出的是有序主键列与 `pkstats` 统计；索引是加载期在 segcore C++ 里建的。
- **不保证主键唯一。** `pk2offset` 的值是一个 `vector<int64_t>`，同一个主键可以对应多个偏移（upsert 的多版本）；`find` 返回全部，`find_first_n_by_index` 逆序遍历取最新偏移。
- **不做删除判定。** 删除行由 `EntityFilter.Filtered` 在归并时过滤，索引构建阶段拿到的已经是干净的主键列。
- **不把 Bloom Filter 当点查索引。** `pkstats` 里的 BF 是粗粒度"主键是否存在"判定，用在写入去重与 L0 删除筛选，不是 O(1) 定位结构。

### 上下游是谁

- **上游**：`SegmentWriter.WriteRecord` 逐行 `pkstats.Update(pk)`；`MergeSort` 保证输出主键列有序；`EntityFilter` 过滤删除与 TTL 过期行。
- **本层**：`PkIndexTranslator` 把主键列翻译成 `PkIndexCell`（含 `pk2offset` 与 `offset2pk`）；`OffsetOrderedArray` 提供二分，`CompressedInt64PkArray` 提供反向取值。
- **下游**：`ChunkedSegmentSealedImpl::search_pk` 按主键取偏移；`bulk_subscript_from_state` 的快路径用 `bulk_get_int64_pks_by_offsets` 按偏移批量取主键；growing 段用 `OffsetOrderedMap`（`std::map`）支持增量插入。

<figure class="wiki-viz" data-viz="milvus-pkindex-build-tree" data-kind="tree-ops" data-title="新段加载时主键索引的构建路径"></figure>

## 数据结构长什么样

### OffsetMap 接口：六种操作定义一个主键索引

`OffsetMap` 是抽象基类，方法包括 `contain`、`find`、`find_range`、`insert`、`seal`、`empty`、`find_first_n`、`find_first_n_element`、`clear`、`memory_size`，以及默认返回 false 的 `is_zero_storage`。这套接口把"主键 → 偏移"的语义固定下来：增查范围、封存后只读、按 bitset 取前 N 个。`find_range` 支持 Equal / GreaterEqual / GreaterThan / LessEqual / LessThan 五种比较，范围查询靠有序容器的 `lower_bound` / `upper_bound` 实现。

### OffsetOrderedArray：封存段的键值紧排数组

sealed 段用 `OffsetOrderedArray<T>`，底层是 `std::vector<std::pair<T, int64_t>>`（offset 存成 `int32_t`）。`insert` 直接 `push_back`，`seal()` 调用 `sort` 一次排序置 `is_sealed=true`，之后 `insert` 会抛 `Unsupported`。`find` 用 `std::lower_bound` 定位后顺序收集所有相等键的偏移。`find_first_n_by_index` 在有序数组上正向遍历主键、按 bitset 过滤；growing 段的 `OffsetOrderedMap` 版本则逆序遍历同一主键的偏移向量，因为"growing 段偏移按时间戳排序，从后往前才能拿到最新版本"——注释写得很明确。

### CompressedInt64PkArray：offset→pk 的分块压缩

`CompressedInt64PkArray` 的 `kBlockSize = 128`。`build(pks, num_rows)` 先扫出全局最小值做 `base_`，再逐块算块最小值、块内最大差分决定位宽 `bits`，把差分按统一位宽 `pack_value` 塞进 `data_`，并记录 `block_offsets_`、`block_bases_`、`block_bit_widths_`。`at(offset)` 除以 128 得到块号、取模得到块内下标，`unpack_value` 解差分，返回 `base_ + block_base + delta`。`bulk_at(offsets, count, output)` 只是循环调 `at`。这解释了一个细节：offset 必须是构建时的行序偏移，压缩数组按下标访问，顺序错了取到的主键就错了。

### PkIndexCell 与 PkIndexTranslator：一份 cell 装两张结构

`PkIndexCell` 同时持有 `pk2offset_`（`unique_ptr<OffsetMap>`）与 `offset2pk_`（`unique_ptr<CompressedInt64PkArray>`），加 `is_int64_pk_` 与 `byte_size_`。`has_pk2offset()`、`empty_pks()`、`contain()`、`pk2offset()` 提供访问，`bulk_get_int64_pks_by_offsets` 只在有 int64 反向索引时可用。`PkIndexTranslator` 是 caching layer 的 `Translator<PkIndexCell>`，key 是 `seg_<id>_pk_index`，只有一个 cell（`CellIdMappingMode::ALWAYS_ZERO`）、支持驱逐，估算内存走 `estimate_pk_index_bytes`。

### Growing 段的 OffsetOrderedMap：可增量插入的 std::map

`OffsetOrderedMap<T>` 用 `std::map<T, vector<int64_t>, less<>, TrackingStdAllocator>`，值是可变长的偏移向量，`insert` 是 `map_[pk].emplace_back(offset)`，读侧加 `shared_mutex`。它不实现 `seal()`（调用即抛 NotImplemented），专供 growing 段；`memory_size()` 返回 `map_.get_allocator().total_allocated()`。sealed 段用数组、growing 段用树，是因为一个封存后只读、一个边写边查。

### PrimaryKeyStats：Bloom Filter 加首尾边界

压缩期写入的 `pkstats` 类型是 `storage.PrimaryKeyStats`，由 `NewPrimaryKeyStats(fieldID, dataType, maxCount)` 创建，内部维护一个 Bloom Filter 与 `MinPk`/`MaxPk` 两个边界。`Update(pk)` 每来一个主键就把它加进 BF 并更新 min/max；`SerializePkStats(stats, rowCount)` 把这份统计序列化成 blob 随段落盘。这份统计回答的是"某个主键是否可能在这个段里"以及"主键值域落在什么区间"——写入去重、L0 删除拆分与段裁剪用它做粗粒度判定，命中它会引出进一步精确检查，未命中则可以直接跳过整个段。它不是点查的 O(1) 定位结构，但为"要不要去这个段找"提供了第一道便宜的过滤。

### 键与偏移的宽度分工

`OffsetOrderedArray` 把主键存成模板类型 `T`（int64 或 `std::string`），把偏移压成 `int32_t`——一个段的行数不会超过 32 位有符号范围，这一压缩让每对键值更紧。`CompressedInt64PkArray` 则走另一条路：全局 base 用 `int64_t`，块内基准存相对全局 base 的 `uint64_t` 差值，块内 delta 按统一位宽 bit-pack。两者配合意味着正向索引为"按键找偏移"优化、反向数组为"按偏移找键"优化；`find(pk)` 返回的是 `int64_t` 偏移，而 `bulk_get_int64_pks_by_offsets` 收的也是 `int64_t*`，两边宽度对齐。`memory_size()` 对数组是 `sizeof(pair<T,int32_t>) * capacity`，对 map 是分配器实算，caching layer 据此记账。

<figure class="wiki-viz" data-viz="milvus-pkindex-layout" data-kind="struct-layout" data-title="主键索引的键值紧排布局与分块压缩"></figure>

## 怎么实现的

### 第一步：压缩侧用 EntityFilter 过滤删除与过期行

`mix_compactor.go` 与 `merge_sort.go` 在为每个输入段构造 reader 后，调 `ComposeDeleteFromDeltalogs(ctx, pkField.DataType, segment, ...)` 读取该段的删除主键到时间戳映射，再用 `NewEntityFilter(delta, collectionTTL, currentTime, commitTs)` 建过滤器。归并流里每行按主键类型断言列（`*array.Int64` 或 `*array.String`），取时间戳、可选 TTL 列，调 `segmentFilters[ri].Filtered(pk, ts, expireTs)`——返回 true 就丢弃该行。`EntityFilter` 内部同时判删除位点与 TTL 过期，并分别记 `GetDeletedCount()` / `GetExpiredCount()`，供后续 LOB 复用统计。这一步保证写进新段主键列的每一行都是有效行，索引构建时不必再做删除判定。

### 第二步：SegmentWriter 逐行累积主键统计

`SegmentWriter.WriteRecord` 对每一行先更新 `tsFrom` / `tsTo`，再按主键类型构造 `Int64PrimaryKey` 或 `VarCharPrimaryKey`，调 `w.pkstats.Update(pk)`，同时累加 BM25 统计与 `rowCount`。`pkstats` 由 `NewPrimaryKeyStats(pkField.GetFieldID(), dataType, maxCount)` 创建，`Finish()` 时用 `codec.SerializePkStats(w.pkstats, rowCount)` 序列化成一个 blob。这里的 `pkstats` 是 Bloom Filter 加 min/max——它是粗粒度的主键存在性判定，供写入去重与 L0 删除筛选使用，不是点查索引。压缩确实"同步维护"了主键元数据，但不是 `pk2offset`。

### 第三步：MergeSort 保证输出主键有序

`storage.MergeSort` 用每路一候选的小顶堆做线性归并，`compareKeys` 按键列比较。`compareWithLast(x)` 把当前候选与上一次输出的键比较：若键变小说明输入未按归并键排序，直接返回 `WrapErrDataIntegrityMsg` 数据完整性错误——注释强调"发出的键绝不能下降"是归并正确性的前提。`saveLast(x)` 保存上一次输出的键（varchar 用可复用 buffer 拷贝，避免每行分配）。输出段因此是有序主键列，这正是加载侧能走 `is_sorted_by_pk` 分支的基础。

### 第四步：加载时 PkIndexTranslator 从主键列建索引

`PkIndexTranslator::get_cells` 是索引真正诞生处。它先 `CheckCancellation`，建空的 `pk2offset` 与 `offset2pk`，对主键列的所有 chunk 调 `PrefetchChunks` 预取。int64 分支：若 `!is_sorted_by_pk` 才 `create_offset_map` 建 `OffsetOrderedArray<int64_t>`；然后逐 chunk 取 `DataOfChunk` 转成 `int64_t*`，逐行 `all_pks.push_back(pk)` 并且若 `pk2offset` 存在就 `pk2offset->insert(pk, offset)`，`offset++`。最后用 `all_pks` 构建 `CompressedInt64PkArray`。varchar 分支类似，但不构建反向压缩数组，只往 `pk2offset` 插 `std::string(pk)`。非排序段最后 `pk2offset->seal()` 排序封存；排序段跳过这一步，因为它压根没建正向索引。

### 第五步：create_offset_map 按主键类型选实现

`create_offset_map(data_type)` 是一个小工厂：INT64 返回 `OffsetOrderedArray<int64_t>`，VARCHAR 返回 `OffsetOrderedArray<std::string>`，其他类型抛 `DataTypeInvalid`。这解释了为什么主键只支持 int64 与 varchar——索引实现只有这两种模板实例。`estimate_pk_index_bytes` 与之一一对应：int64 未排序段估算 `num_rows * sizeof(int64_t) * 2`（正反两份），排序段只算一份；varchar 未排序段按 `sizeof(std::string) + 16` 估，排序段为 0（下限 1024）。估算值用于 caching layer 的内存记账，不是精确大小。

### 第六步：按主键点查的两跳轨迹

`InsertRecordSealed::search_pk(pk, timestamp, include_same_ts)` 先 `pk2offset_->find(pk)` 拿到偏移列表，再对每个偏移读 `timestamps_[offset]`，按 `<=`（含同时间戳）或 `<` 过滤，收集符合条件的 `SegOffset`。这就是"索引给偏移、偏移直达数据行"的两跳：第一跳二分定位偏移，第二跳按偏移回表取数据。找到偏移后，`bulk_subscript_from_state` 按字段读列；对 int64 主键列还有快路径——若 `pk_index->has_int64_pk_index()`，直接 `bulk_get_int64_pks_by_offsets(seg_offsets, count, output)` 从压缩反向数组取值，不碰原始列。

### 第七步：排序段走双指针路径

排序段没有 `pk2offset`，`search_pks_with_two_pointers_impl` 接手：先把输入主键排序，用 `GetAllChunks` 拿到所有 chunk pin，主循环用 `pk_lower_bound<PK>` 找第一个匹配位置，找到后 `find_last_pk_position` 找最后一个，把 `[start, end]` 区间一次性 `bitset.set` 成 true。`pk_lower_bound` 返回 `(chunk_id, in_chunk_offset, exact_match)`，最终偏移是 `GetNumRowsUntilChunk(chunk_id) + in_chunk_offset`。`is_zero_storage()` 的 `VirtualPKOffsetMap` 类似——它按键位提取推导偏移，调用方遇到它时从"全列扫描 + 双指针"短路到 `find_range`，复杂度从 O(M+N) 降到 O(M)。

### 第八步：范围查询与迭代器

`OffsetOrderedArray::find_range` 按 op 用 `lower_bound` / `upper_bound` 在有序数组上切区间：Equal 收集相等键，GreaterEqual 从 `lower_bound(target)` 到末尾，LessThan 从头到 `lower_bound(target)`，依此类推。每个命中的偏移再过 `condition(offset)`（例如时间戳 `<= ts`），置到 bitset。迭代器路径 `find_first_n` 按主键序遍历、bitset 过滤，limit 用 `Unlimited`（-1）或 `NoLimit`（0）时取全部；`BruteForceSelectivity = 10` 这个常量说明：当命中率超过 10% 时，用 pk 索引不如暴力取全部主键再排序——选择索引还是暴力扫由选择性决定。

### 第九步：growing 段的增量维护与 latest 语义

`InsertRecordGrowing` 的 `pk2offset_` 是 `std::map`，插入时直接 `emplace_back`。因为 growing 段的偏移按写入（时间戳）顺序递增，同一个主键的多个偏移在 vector 里天然按时间排序。`find_first_n_by_index` 逆序遍历这个 vector，第一个未被 bitset 屏蔽的偏移就是最新版本，找到即 break——注释写"PK 命中后无需继续遍历同一主键的其他偏移"。`clear()` 在段释放时清空 map，`memory_size()` 用 `TrackingStdAllocator` 统计实际分配。

### 第十步：压缩与索引重建的所有权分工

把整条链连起来看：`EntityFilter` 决定哪些行留下，`MergeSort` 决定留下的行按什么顺序写，`SegmentWriter` 记录主键统计（BF/min/max），`PkIndexTranslator` 在加载时从主键列现场构造点查索引。压缩侧从不写 `pk2offset`，加载侧也从不读删除日志——两者通过"有序且干净的主键列"这个契约解耦。这个分工有一个直接好处：压缩输出格式与索引结构各自演进，只要主键列还在，索引就能重建；代价是每次加载新段都要重新扫描主键列建索引，这是用一次性的加载成本换查询期 O(log N) 定位。

### 第十一步：双指针路径里的 chunk 级二分

排序段的 `pk_lower_bound<PK>` 不是在全段一维数组上二分，而是在分块主键列上做两级定位：先对 chunk 集合二分找到键所在的 chunk，再在该 chunk 内部找行内偏移，返回 `(chunk_id, in_chunk_offset, exact_match)` 三元组。`find_last_pk_position<PK>` 从第一个匹配位置往后扫，找到同一主键的最后一个位置，返回 `(last_chunk_id, last_in_chunk_offset)`。调用方用 `GetNumRowsUntilChunk(chunk_id) + in_chunk_offset` 把"块号 + 块内偏移"换算成全局 SegOffset，再一次性 `bitset.set(start, end-start+1, true)`。这条路径的关键在于主键列有序：一旦定位到第一个匹配，所有相同主键必然紧邻，只需连续区间置位，不必逐个二分。`GreaterEqual` / `LessThan` 等范围操作也是同一套 `pk_lower_bound` 加边界修正——例如 `GreaterThan` 命中后要把起点推到 `last_pk_position + 1`，`LessEqual` 要把终点推到 `last + 1`。

### 第十二步：删除记录如何借主键索引反查行位

删除侧 `DeletedRecord` 自己不持有主键索引，它持有一个 `search_pk_func_` 回调，由段把"`search_pk` 按主键找偏移"的能力注入进来。push 删除批次时，`search_pk_func_(pks, timestamps, callback)` 把每个删除主键翻译成 SegOffset，再交给回调按 offset 置删除位图。注释强调两件事：其一，`search_pk_func_` 按输入顺序报告匹配，所以一行在本批次里的首个匹配就是本批次最早的删除；其二，一行的有效删除时间取最早值，而删除可能跨批次乱序到达（持久化的 deltalog 先于剩余 L0 段、删除缓冲被重转发），因此代码用 `max_ts_before_push` 与 `settled` 集合判断哪些行的"最早删除"已经确定，避免后到的更旧删除被漏掉。此外还有 `delete_ts <= insert_ts` 的跳过判断——正常段调用 `search_pk` 时用 `include_same_ts=false`，只有 `insert_ts < delete_ts` 的行会进回调，这层检查是给直接调用者兜底。这段文字说明：主键索引不仅服务点查，也服务删除向量的回放——所谓"删除向量合并"在运行时仍要靠主键索引把删除主键映射回行位。

### 第十三步：反向压缩数组的构建与随机访问

`CompressedInt64PkArray::build(pks, num_rows)` 是加载期构建反向数组的完整过程。它先扫一遍所有主键找出全局最小值当 `base_`，再按 `kBlockSize = 128` 把行切成块；每块内部再找块最小值，算块内所有主键与块最小的差分，取最大差分决定该块的统一位宽 `bits`，把每个差分用 `pack_value` 按这个位宽写进 `data_`，同时记下 `block_offsets_`（块在 data_ 里的起始字节）、`block_bases_`（块最小值相对全局 base 的偏移）与 `block_bit_widths_`。构建完对三个向量与 data_ 各做一次 `shrink_to_fit` 回收多余容量。读取时 `at(offset)` 用 `offset / 128` 定位块、`offset % 128` 定位块内下标，`unpack_value` 解出差分，最后 `base_ + block_bases_[block_id] + delta` 拼回原始主键。这里有个容易忽略的前提：`offset` 必须是构建时的行序下标——数组按下标随机访问，行序一变取到的主键就错位。因此加载期 `get_cells` 里 `all_pks.push_back(pk)` 的顺序必须与 `pk2offset->insert(pk, offset)` 的 `offset++` 严格同步，两处都在同一个 chunk 循环里，这正是它们被写在一起的原因。`bulk_at` 只是循环调用 `at`，`bulk_get_int64_pks_by_offsets` 再包一层，因此按偏移批量取主键是 O(count) 次 O(1) 访问，没有分配。

### 第十四步：元素级迭代与窗口批量解析

结构化字段的元素级检索走 `find_first_n_element_by_index`，它与文档级 `find_first_n` 共享"按主键序遍历、bitset 过滤"的骨架，但返回的不是单一 seg_offset，而是 `(doc_offsets, element_indices, has_more)` 三元组。遍历顺序仍是主键升序、同一主键内偏移从后往前取最新版本，避免返回被 upsert 覆盖的旧行。区别在元素范围的解析方式：源码用 `kRangeBatchSize = 64` 做窗口——先按遍历顺序收集至多 64 个候选 doc offset 到一个定长数组，再用一次 `CopyRowElementRanges` 调用批量解析整个窗口的元素范围，而不是对每个 doc 做一次虚调用。注释说明得很清楚：为窗口内最终被跳过的 doc（已命中主键的旧偏移、超出 limit 的行）预取的范围是纯读操作，不会造成副作用，省下的虚调用开销远大于这点浪费。cursor 续扫用 `is_cursor_pk(pk, cursor)` 与 `element_offset <= cursor->last_element_offset` 判断当前元素是否已越过上次位置，保证翻页不重不漏。limit 为 `Unlimited` / `NoLimit` 时取全部，`more_hit_than_limit` 在命中数超过 limit 且还有未遍历项时置 true。这条路径把主键索引的顺序性直接变成了有序迭代器的分页能力——查询侧不用额外排序就能按主键顺序取元素。

### 第十五步：并发读取的锁与取消检查

索引建好后是只读结构，但 growing 段会边写边查，因此读路径要处理并发。`OffsetOrderedMap::find` / `contain` / `-memory_size` 全部持 `std::shared_lock<std::shared_mutex>`，写路径 `insert` / `clear` 持 `std::unique_lock`——多个查询可以并发读同一个主键，插入则独占。`InsertRecordSealed::search_pk` 同样在入口加 `std::shared_lock`，因为 sealed 段的 `pk2offset_` 虽不再插入，但 `timestamps_` 等伴随结构可能与加载/释放流程并发。构建侧 `PkIndexTranslator::get_cells` 在开头调 `CheckCancellation(ctx, segment_id_, ...)`，让查询取消或段卸载能及时中断一次可能很长的全列扫描——大段的主键列可能有百万行，逐行 `insert` 不是瞬间完成的。构建结束时 `PkIndexCell` 的 `byte_size_` 由两部分实际内存相加得到（`pk2offset_->memory_size() + offset2pk_->memory_size()`），caching layer 据此决定是否驱逐；被驱逐后查询再触发 `get_cells` 重建，整个过程可以重复执行且结果一致——这正是"索引是派生数据"这一设计在并发与内存管理上的兑现。

<figure class="wiki-viz" data-viz="milvus-pkindex-retrieve-trace" data-kind="trace-path" data-title="按主键取一行时从索引到数据段的轨迹"></figure>

## 一次操作里数据怎么变

看一个最小实例：压缩把段 10、11 归并成新段 20，主键是 int64，新段未排序；段 11 有一行主键 42 被删除。随后按主键 42 点查。

| 步 | 动作 | 数据形态 | 说明 |
|---|---|---|---|
| 0 | 压缩读段 10、11 | 两路 reader，各有 deltalog | 段 11 的删除主键含 42 |
| 1 | `EntityFilter.Filtered(42, ts)` | 返回 true | 删除行被丢弃 |
| 2 | `MergeSort` 归并 | 输出主键 `[7, 15, 23, 88]` | 有序，无 42 |
| 3 | `SegmentWriter.pkstats.Update` | BF + min=7 / max=88 | 序列化进 stats |
| 4 | 新段 20 落盘 | 主键列 + stats | 无 `pk2offset` 文件 |
| 5 | 加载段 20 | `get_cells` 遍历主键列 | `!is_sorted_by_pk` 建索引 |
| 6 | `insert(pk, offset)` ×4 | `[(7,0),(15,1),(23,2),(88,3)]` | offset 从 0 递增 |
| 7 | `seal()` | 按主键排序（本例已有序） | 建 `offset2pk` 压缩数组 |
| 8 | `search_pk(23, ts)` | `lower_bound` 得 offset=2 | 第一跳：二分 |
| 9 | `bulk_subscript(字段, [2])` | 取第 2 行的向量 | 第二跳：回表 |

第 2 步说明"删除向量合并"的真实含义：删除不是从索引里摘掉一个键，而是在压缩重写时让那一行根本不进入输出。新段的主键列里没有 42，加载时建出的索引自然也没有 42——`search_pk(42)` 的 `lower_bound` 落在 42 应在的插入点（23 与 88 之间），`find` 检查 `it->first == target` 不成立，返回空偏移，点查直接结束。

第 4、5 步的对比是全页的关键：段 20 的文件里没有 `pk2offset`，只有有序主键列和 stats；索引是加载那一刻在内存里重建的。这也是为什么 `PkIndexCell` 带 `byte_size_` 并接受 caching layer 驱逐——索引是可重建的派生数据，内存紧张时可以被换出，需要时由 translator 重新 `get_cells` 生成。

第 8 步的两跳在代码里分得很干净：`search_pk` 只负责"主键 → 偏移 + 时间戳过滤"，`bulk_subscript_from_state` 才负责"偏移 → 各列数据"。中间不经过任何线性扫描。若主键是 int64 且只取主键列本身，第 9 步还能走 `offset2pk` 压缩数组的快路径，连原始列都不读。对排序段，第 8 步换成双指针 `pk_lower_bound`，第一跳从二分变成有序列上的定位，回表这一跳不变。

时间戳过滤是第二跳之前的必要一步。`search_pk(pk, timestamp, include_same_ts)` 对 `find` 返回的每个偏移读 `timestamps_[offset]`，`include_same_ts` 为 true 时用 `ts <= queryTs`、为 false 时用 `ts < queryTs`，只保留满足条件的偏移。这是因为同一个主键可能有多版本：压缩虽然过滤了删除行，但 upsert 留下的多个版本仍可能存在；时间戳过滤保证按主键点查拿到的是查询水位内可见的那一版。若没有这一步，索引定位到旧版本偏移就会返回过期数据。

## 关键取舍

**源码事实：** 压缩侧用 `EntityFilter` 过滤删除与 TTL 行、`SegmentWriter.pkstats.Update` 累积 BF/min/max、`MergeSort` 的 `compareWithLast` 强制输出键不下降；加载侧 `PkIndexTranslator::get_cells` 按类型建 `OffsetOrderedArray` 并 `seal()` 排序，同时建 `CompressedInt64PkArray` 反向数组；`is_sorted_by_pk` 时不建 `pk2offset`；点查走 `search_pk` + `bulk_subscript` 两跳。

**架构推论：**

- 索引作为加载期派生数据而非压缩期持久化产物，让索引结构与文件格式解耦，代价是每次加载都要扫一遍主键列。
- 正反两张索引各有分工：正向 `pk2offset` 服务点查定位，反向 `offset2pk` 用分块压缩省内存并服务按偏移取主键。
- 排序段省掉正向索引，用双指针换内存，代价是查询路径要按 `is_sorted_by_pk` 分叉。
- growing 段用 `std::map` 支持增量插入并逆序取最新版本，sealed 段用排序数组二分，同一接口两种实现。

## 边界与常见误解

- **误解一：压缩时直接构造并持久化 `pk2offset`。** 不。压缩输出有序主键列与 `pkstats`；`pk2offset` 是加载时 `PkIndexTranslator` 从列重建的。
- **误解二：`pkstats` 就是点查索引。** 不。`pkstats` 是 Bloom Filter 加 min/max，做粗粒度存在性判定；点查索引是 `pk2offset` 有序数组。
- **误解三：主键必须唯一。** 不。`pk2offset` 的值是偏移向量，同一主键可有多版本；`find_first_n_by_index` 逆序取最新。
- **误解四：排序段也建 `pk2offset`。** 不。`!is_sorted_by_pk` 才建；排序段走双指针路径，只保留反向 `offset2pk`。
- **误解五：varchar 主键也有压缩反向数组。** 不。`offset2pk` 只对 int64 构建（`CompressedInt64PkArray`）；varchar 只建正向 `pk2offset`。
- **误解六：删除是"从索引里删键"。** 不。删除行在压缩重写时被 `EntityFilter` 过滤，根本不进入新段主键列。
- **误解七：点查一次访问就出结果。** 不。两跳：`search_pk` 二分得偏移，`bulk_subscript_from_state` 按偏移取列；只有取主键列本身才有压缩数组快路径。
- **误解八：高选择性场景也该用索引。** 不。`BruteForceSelectivity = 10`：命中超过 10% 时暴力取全部再排序更快。
- **误解九：`seal()` 后还能插入新主键。** 不。`OffsetOrderedArray::insert` 在 sealed 后抛 `Unsupported`；growing 段才用可插入的 `OffsetOrderedMap`。
- **误解十：`pkstats` 能直接给出主键的行偏移。** 不。它只有 BF 与 min/max，只能判断"可能在这个段"；行偏移来自加载期重建的 `pk2offset`。
- **误解十一：点查按主键不需要时间戳判断。** 不。`search_pk` 对每个候选偏移做 `ts <= queryTs`（或严格 `<`）过滤，避免返回 upsert 多版本里的过期版本。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/core/src/segcore/storagev2translator/SystemIndexTranslator.cpp` | `PkIndexTranslator` / `get_cells` | 加载期从主键列构建索引 |
| `internal/core/src/segcore/InsertRecord.h` | `OffsetOrderedArray` / `CompressedInt64PkArray` | 正向下标与反向压缩数组 |
| `internal/core/src/segcore/ChunkedSegmentSealedImpl.cpp` | `bulk_subscript_from_state` | 按偏移回表与主键快路径 |
| `internal/core/src/segcore/ChunkedSegmentSealedImpl.h` | `search_pks_with_two_pointers_impl` | 排序段双指针定位 |
| `internal/datanode/compactor/segment_writer.go` | `SegmentWriter` / `pkstats` | 压缩期逐行累积主键统计 |
| `internal/storage/sort.go` | `MergeSort` / `compareWithLast` | 归并排序与有序性校验 |

## 参考

- [Milvus PkIndexTranslator 源码](https://github.com/milvus-io/milvus/blob/master/internal/core/src/segcore/storagev2translator/SystemIndexTranslator.cpp)
- [Milvus OffsetMap 与压缩主键数组源码](https://github.com/milvus-io/milvus/blob/master/internal/core/src/segcore/InsertRecord.h)
- [Milvus compaction 文档](https://milvus.io/docs/compaction.md)

## 与主核 / AI 的关系

主核 `engine/db/` 的 B+tree 把主键索引作为持久化结构写进索引页，事务提交后索引与数据同在；Milvus 把主键索引当成加载期的派生结构，持久化的是有序主键列与统计，索引在内存里重建。两者都把"主键到行位"的映射做成独立结构，但一个把索引当一等公民、一个把列当真相来源。

对 agent 工程有三条可搬用的经验：其一，把派生索引与源数据解耦——只要源列在，索引就能重建，换来格式演进的自由；其二，正反两张索引各司其职，正向服务定位、反向用压缩省内存，比一张万能结构更省；其三，删除通过"重写时过滤"实现而不是"在索引里摘键"，让索引构建阶段完全不必关心删除日志，职责边界更干净。
