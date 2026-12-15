---
project: milvus
feature: deleted-record-bitmap-filter
title: 删除位图过滤 DeletedRecord 的查询语义：被删行即使最近也不返回
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/segcore/DeletedRecord.h
    symbols: [DeletedRecord, SortedDeleteList, DeleteSnapshot, deleted_mask_, deleted_lists_, Query, InternalPush, DumpSnapshot, earliest_delete_ts_, insert_barrier, max_load_timestamp_]
  - path: internal/core/src/segcore/SegmentGrowingImpl.cpp
    symbols: [LoadDeletedRecord, StreamPush, LoadPush]
  - path: internal/core/src/segcore/ChunkedSegmentSealedImpl.cpp
    symbols: [LoadDeletedRecord, LoadPush, StreamPush]
  - path: internal/core/src/segcore/DeletedRecordTest.cpp
    symbols: [StreamPush, LoadPush]
  - path: internal/core/src/common/BitsetView.h
    symbols: [BitsetView, BitsetType]
  - path: internal/core/src/bitset/bitset.h
    symbols: [inplace_or]
---

# 删除位图过滤 DeletedRecord 的查询语义：被删行即使最近也不返回

## 先讲个场景

你往集合里写了 100 万行向量，然后执行 `DELETE FROM t WHERE pk IN (...)` 删掉其中几百行。接着发起一次 topk=10 的相似搜索。用户预期很明确：**那些被删的行，哪怕离查询向量最近、距离几乎为零，也绝不能出现在结果里**。

但物理现实是：这几百行还老老实实躺在段的数据文件里，字节一个没少。删除没有回改原文件，也没有把行从列数组里抠掉——那太贵了。Milvus 的做法是**在段内维护一份"哪些行已删"的记录**：每行对应一个位，置位即删；查询时先把这些位收集成一张位图，再交给向量搜索，搜索过程碰到置位的候选直接跳过。于是"删除"从一个昂贵的写操作退化成一次位测试加一次查询期过滤。

这个设计引出三个必须讲清楚的问题。第一，删除记录用什么结构存，才能在乱序、重复删除下仍然正确？第二，删除带时间戳（MVCC 语义），查询也带时间戳——一个 ts=100 的删除对 ts=90 的查询应该不可见，这套时序怎么落地？第三，被删行不进结果后，topk 少一个名额吗，还是次近的行补位？这一页按 `DeletedRecord.h` 的真实实现逐段回答，并把 growing 段与 sealed 段两条写入路径一并对照。

<figure class="wiki-viz" data-viz="milvus-deleted-mask-layout" data-kind="struct-layout" data-title="删除位图的位与行号对应布局：一行一位、置位即删"></figure>

## 一句话职责

`DeletedRecord` 用按 `(Timestamp, Offset)` 排序的并发跳表 `SortedDeleteList` 记录每一次删除，用 `deleted_mask_` 位图作为"已删行"的去重缓存；查询时 `Query(bitset, insert_barrier, query_timestamp)` 只收集满足 `delete_ts <= query_timestamp` 的删除行，把它 OR 进过滤位图，向量搜索据此跳过这些行——被删行即使最近也不进结果。

## 机制是什么

### 一行一位：删除是位测试，不是列表搜

`deleted_mask_` 是一张 `BitsetType` 位图，长度等于段的行数：sealed 段通过 `set_sealed_row_count` 预先 resize 到 `sealed_row_count_`，growing 段则在每次删除时 resize 到 `insert_record_->row_count()`。行号 `row_id` 直接当位下标：`deleted_mask_[row_id]` 为真表示该行已删。判断一行是否被删因此是一次 O(1) 的位测试，与总删除数无关；如果改用链表或哈希表逐行查，复杂度会随删除量线性增长。

注意位图只是**去重缓存**，不是删除事实的唯一真相。真正的时序真相是 `deleted_lists_`——一个 `folly::ConcurrentSkipList<std::pair<Timestamp, Offset>, Comparator>`。Comparator 先比时间戳、时间戳相同再比行号，所以跳表天然按删除发生的先后排序，支持按时间戳范围前缀遍历。位图负责"这一行是不是已经删过、要不要跳过重复插入"，跳表负责"哪个时刻删了哪一行"。两者分工不同，缺一不可。

### 两条写入路径：流式推送与加载重放

删除记录从两个入口进来，语义不同。

`StreamPush` 处理实时删除流。它先 `SortByTimestamp` 把主键与时间戳按时间排序，再调 `InternalPush`；如果这批里最早的时间戳 `timestamps[0] >= max_load_timestamp_`，说明它不早于已经重放的加载水位，就调 `DumpSnapshot` 把这些删除固化进快照。

`LoadPush` 处理加载期重放（持久化 delta log 或转发过来的 L0 删除标记）。它同样排序后 `InternalPush`，然后把本批最大删除时间抬升 `max_load_timestamp_`，但**不触发 DumpSnapshot**——源码里那行 `//TODO: add support for dump snapshot when load finished` 直白地说明加载完成后还没有快照转储。理解这个差异很重要：流式路径会持续维护分段快照，加载路径只累积跳表与位图。

两套路径都收敛到 `InternalPush`，它才是真正改状态的地方。Growing 段的 `SegmentGrowingImpl::LoadDeletedRecord` 与 sealed 段的 `ChunkedSegmentSealedImpl::LoadDeletedRecord` 是 Go/C ABI 到 C++ 段的入口，分别按段的可写性选择这两条路径。

### 时序正确性：只有删在插之后才算删

MVCC 语义要求删除时间戳晚于插入时间戳才生效。`InternalPush` 里 `search_pk_func_` 回调报告每个主键匹配到的行，回调内部先查 `insert_record_->timestamps_[row_id]`，若 `delete_ts <= insert_ts` 直接 return——这条对生产调用者是冗余保险（正常调用方以 `include_same_ts=false` 搜主键），但让直接调用者与测试守在同一条边界上。

乱序删除是另一道坎。删除可能跨批次乱序到达（先来的持久化 delta log 比后来的 L0 段更早），所以代码用 `max_ts_before_push` 记住本次推送前的时间上限：已经删过的行若新删除时间戳不早于这个上限，直接跳过；`earliest_delete_ts_` 则记录"行 → 最早删除时间戳"，遇到更晚的删除也能跳过。若发现更早的删除则需要重设，并用 `settled` 位向量标记"这行在本批后续匹配已经 settled"。这套机制保证重复的、乱序的删除不会把同一行重复计入 `n_`（删除行计数）和跳表。

<figure class="wiki-viz" data-viz="milvus-deleted-candidate-trace" data-kind="trace-path" data-title="搜索候选逐个过删除位图的轨迹：置位候选直接弃、未置位才算距离"></figure>

### 快路径与慢路径：按查询时间戳分岔

`Query` 面对的是"给定查询时间戳，哪些删除已经生效"。它先检查跳表为空就直接返回；然后 atomic load `latest_snapshot_`——这是一个 `(max_ts, bitset)` 的一致视图。若 `query_timestamp >= snapshot->max_ts`，说明该快照覆盖了全部可见删除，直接 `bitset.inplace_or(snapshot->bitset, or_size)` 就完事，**一次跳表都不遍历**。这是快路径。

慢路径面对更早的查询时间戳：在 `snap_lock_` 共享锁下从后往前找最后一个 `first <= query_timestamp` 的分段快照，用 `accessor.lower_bound(snap_next_pos_[loc])` 把迭代器定位到该快照之后，先 OR 进快照位图，然后继续 `while (it != accessor.end() && it->first <= query_timestamp)` 逐条 `bitset.set(it->second)`，且只设 `offset < insert_barrier` 的行。这个 `insert_barrier` 就是 MVCC 可见行边界，防止把还没插入进来的行误标为删除。

### 搜索层兑现：被删行不占结果名额

`Query` 产出的位图被转成 `BitsetView` 交给搜索层。在 growing/sealed/index 三种搜索路径里，这张位图与标量过滤位图、可见性位图叠加，凡置位行在枚举候选时直接跳过。跳过的含义是"这一行根本不参与距离计算、也不占 topk 名额"——于是被删行退出榜单后，原本排在它后面的次近行自然补位，结果集大小保持 topk 不变（除非总有效行数不足 k）。这与"先算完距离再把删除行从结果里剔除"有本质区别：后者会浪费被删行的距离计算，还可能在跨段归并时留下名额空洞。

## 数据结构长什么样

### DeleteSnapshot：原子发布的一致视图

`DeleteSnapshot` 装两样东西：`Timestamp max_ts` 与 `BitsetType bitset`。两个构造函数分别接受右值（move）与常量引用（clone），后者用于从 `deleted_mask_` 造快照时做一次深拷贝——因为 `deleted_mask_` 会被后续删除继续修改，快照必须冻结当时的位图。`UpdateLatestSnapshot` 在 `snapshot_update_mutex_` 下 `std::make_shared<const DeleteSnapshot>(new_max_ts, deleted_mask_)`，再 `std::atomic_store(&latest_snapshot_, new_snapshot)` 原子替换。`InternalPush` 末尾若 `ENABLE_LATEST_DELETE_SNAPSHOT_OPTIMIZATION` 打开就更新它，否则 `ClearLatestSnapshot` 清空，让查询一律走慢路径。

### SortedDeleteList 与 Comparator

跳表的元素类型是 `std::pair<Timestamp, Offset>`，`Comparator` 先比较 `first`（时间戳），相等再比较 `second`（行号）。这个排序让"时间戳前缀"成为一段连续区间，`Query` 的 `it->first <= query_timestamp` 循环、`DumpSnapshot` 的批量游标、`InvalidateSnapshotsCovering` 的前缀判定全部依赖它。`DELETE_PAIR_SIZE = sizeof(std::pair<Timestamp, Offset>)` 是每个跳表条目的记账单位。

### deleted_mask_ 位图与行号对齐

位图下标严格等于段内行号 `SegOffset::get()`。sealed 段在 `set_sealed_row_count` 里一次性 `deleted_mask_.resize(row_count)`；growing 段因为行数持续增长，每次删除前 `deleted_mask_.resize(insert_record_->row_count())` 按需扩张。已删判定 `deleted_mask_.size() > row_id && deleted_mask_[row_id]` 带边界保护，避免 row_id 超出当前位图长度时越界。

### 最早删除时间索引

`earliest_delete_ts_` 是 `std::unordered_map<Offset, Timestamp>`，只在首次遇到"已删行收到更早删除"时惰性构建（`EarliestDeleteTs` 遍历整个跳表 `try_emplace`），之后随推送维护。源码注释解释了为何不用 folly F14：x86 上 conan 的 folly 以 SSE4.2 模式编译，而 segcore 没有开这个编译选项，混用会出问题。这是一个真实踩坑留下的选择。

### 分段快照与游标

`snapshots_` 是 `std::vector<std::pair<Timestamp, BitsetType>>`，每段记一个时间点与该时刻的完整删除位图；`snap_next_pos_` 记每段之后的下一个 `(Timestamp, Offset)` 位置；`dumped_entry_count_` 记已经固化进快照的条目数。三者配合让慢路径无需从跳表头扫到尾。若新删除落在快照游标之前（同时间戳、更小行号），`InvalidateSnapshotsCovering` 会在 `snap_lock_` 独占锁下清空全部快照与游标并重置计数，`DumpSnapshot` 随后从头重建。

### 内存记账字段

`n_` 是已删行数（`deleted_row_count()` 返回），`mem_size_` 是跳表条目与索引条目的字节估算，sealed 段还有 `estimated_memory_size_` 通过 `cachinglayer::Manager` 的 `ChargeLoadedResource`/`RefundLoadedResource` 与缓存层对账，且只在差值超过 64KB 时才更新，避免频繁小额记账。

### 快照失效的判定条件

`InvalidateSnapshotsCovering(entry)` 是快照正确性的守门人。它的判定很精细：若 `snap_next_pos_` 为空，或新条目 `entry` 不早于最后一个游标（`!Comparator()(entry, snap_next_pos_.back())`），说明它落在所有已转储快照之后，快照仍然有效，直接返回；否则在 `snap_lock_` 独占锁下清空 `snapshots_` 与 `snap_next_pos_`，把 `dumped_entry_count_` 归零。为何必须这么保守？快照位图是"到某时间戳为止的已删行集合"，若一条更早的删除插进了快照已经覆盖的前缀，这张位图就漏了那一行，慢路径 OR 上它会给出错误的可见集合。宁可整段重建，也不能让滞后快照参与查询。

### 删除计数的双重身份

`n_`（已删行数）与 `mem_size_`（字节估算）在 `InternalPush` 里用 `folly::makeGuard` 记账：仅当真正往跳表插入新条目时 `removed_num++`、`mem_add += DELETE_PAIR_SIZE`；新建最早删除索引条目时再 `+= EARLIEST_DELETE_TS_ENTRY_SIZE`。异常抛出的路径上，guard 仍把这两个增量累加回去，保证计数不因部分失败而漂移。这些计数不只是统计：`EarliestDeleteTs` 惰性建索引时用 `n_.load()` 做 reserve，`set_sealed_row_count` 用行数 resize 位图，都是拿它们当容量依据。

### BitsetView 与 inplace_or

查询产出的位图以 `BitsetType`/`BitsetView` 形态跨层传递：`BitsetView.h` 提供从 `BitsetType` 构造视图的入口，`bitset.h` 的 `inplace_or(other, size)` 把快照位图按位或进目标位图。这是快慢两条路径共用的汇合点——无论从快照还是从跳表收集，最终都变成同一张过滤位图。合并时 `or_size` 取两者较小值，防止快照位图比当前可见行数长时越界。这一点在 growing 段行数持续增长时尤其重要——旧快照可能只覆盖较早的行数，直接 OR 全量会越界。

<figure class="wiki-viz" data-viz="milvus-deleted-query-diff" data-kind="state-diff" data-title="删除前后同一查询的结果差异：被删行退出榜单、次近行补位"></figure>

## 怎么实现的

### 第一步：删除主键被转换成段内行号

删除请求带着主键与时间戳到达段层，段通过主键索引把主键解析成 `SegOffset`（行号）。`search_pk_func_` 这个回调以输入顺序报告每个主键的所有匹配行，并提供 `(offset, delete_ts)` 二元组。`InternalPush` 依赖"输入顺序即本批删除先后"这个约定来判断一行在本批内的最早删除——回调的注释写得很明确。

### 第二步：按时间戳排序，统一入口顺序

`LoadPush` 与 `StreamPush` 都先调 `SortByTimestamp(pks, timestamps, sorted)`：若时间戳已升序就直接返回原指针，否则按 `(ts, 原始下标)` 排序，同时用置换环原地重排主键向量，返回 `sorted.data()`。这一步让 `InternalPush` 只需处理有序输入，把乱序问题收敛到一个地方。

### 第三步：InternalPush 的去重与边界检查

拿到有序的 `(pk, ts)` 后，`InternalPush` 逐个交给 `search_pk_func_` 回调。回调里依次检查：已删且 `delete_ts >= max_ts_before_push` → 跳过；更早的删除且该行已 settled → 跳过；已删且 `delete_ts >= EarliestDeleteTs(...)` → 跳过并 settle；`insert_ts != 0 && delete_ts <= insert_ts` → 跳过（删在插之前无效）。所有检查通过后，才准备写入跳表。

### 第四步：先建索引再插入，异常时回滚

若该行尚未删除且 `earliest_delete_ts_` 已存在，先 `try_emplace(row_id, delete_ts)` 建索引条目；再 `accessor.insert({delete_ts, Offset(row_id)})`。若插入抛异常，刚建的索引条目立刻 `erase`，保证两个结构要么都变、要么都不变。插入成功后累加 `mem_add += DELETE_PAIR_SIZE`（以及新建索引时的 `EARLIEST_DELETE_TS_ENTRY_SIZE`），用 `folly::makeGuard` 保证异常路径也把计数补回。

### 第五步：置位 deleted_mask_ 并失效快照

只有 `!already_deleted` 时才真正 `deleted_mask_.set(row_id)` 并 `removed_num++`：sealed 段要求位图已按行数 resize，growing 段先 resize 到当前行数。随后 `InvalidateSnapshotsCovering(entry)` 检查新条目是否落在已有快照覆盖的前缀里，若是则清空全部快照。这一步是"快照永远不滞后于删除"的关键——但删除落在游标之后时快照仍有效，避免每次删除都重建。

### 第六步：流式路径转储分段快照

`StreamPush` 在最早时间戳不早于加载水位时调 `DumpSnapshot`。它按 `DELETE_DUMP_BATCH_SIZE` 一批批从跳表取条目，在临时 `bitmap` 上 `set`，以 `(dump_ts, bitmap.clone())` 追加或更新 `snapshots_` 末段，并推进 `snap_next_pos_` 与 `dumped_entry_count_`。若迭代提前耗尽（说明有条目插在游标之前），置 `need_rebuild=true`，清空快照从头再来。这个重建分支处理同时间戳乱序插入的边界情况。

### 第七步：查询快路径——原子快照一次 OR

`Query` 先 `Assert(bitset.size() == insert_barrier)`，跳表空则直接返回。然后 `std::atomic_load(&latest_snapshot_)`，若 `snapshot->max_ts > 0 && query_timestamp >= snapshot->max_ts`，取 `or_size = min(snapshot->bitset.size(), bitset.size())`，`bitset.inplace_or(snapshot->bitset, or_size)` 后返回。整条路径无锁、无遍历，代价只是位图长度的一次 OR——这是"删行查找是位测试"的最终形态。

### 第八步：查询慢路径——分段快照加跳表续扫

快路径不命中时，在 `snap_lock_` 共享锁下从 `snapshots_` 末尾往前找第一个 `first <= query_timestamp` 的段，记下 `next_iter = accessor.lower_bound(snap_next_pos_[loc])` 并先 OR 进该段位图；然后从 `next_iter`（没命中快照就从 `accessor.begin()`）开始 `while (it != accessor.end() && it->first <= query_timestamp)`，对 `it->second < insert_barrier` 的条目标 `bitset.set(it->second)`。时间戳上限与行号上限双重约束，保证早于查询时间的删除才生效、未插入的行不被误标。

### 第九步：搜索层拿位图跳过候选

`Query` 产出的位图变成 `BitsetView` 进入搜索。三种搜索路径都把它当作"这些行不可候选"的掩码：枚举候选时置位行直接跳过，不计算距离、不占 topk 名额。这就是"删除位图过滤的查询语义"的落地点——被删行即使距离最近，也因为位图置位而在候选枚举阶段被丢弃。

### 第十步：内存与生命周期对账

`deleted_row_count()` 返回 `n_`，`mem_size()` 返回字节估算；sealed 段的析构函数在 `estimated_memory_size_ > 0` 时向缓存层 `RefundLoadedResource` 归还配额。`InternalPush` 里 sealed 段的 `MIN_DELTA_SIZE = 64 * 1024` 阈值让小额变化不频繁记账，growing 段则由 `SegmentGrowingImpl::EstimateSegmentResourceUsage` 整体估算，不在 `DeletedRecord` 里单独计数。

## 一次操作里数据怎么变

看一个 growing 段 8 行的例子。初始 `deleted_mask_ = [0,0,0,0,0,0,0,0]`，跳表为空，`n_=0`。

**第一次删除**：删第 3 行，ts=100。`StreamPush` 排序后 `InternalPush` 回调拿到 `(offset=3, ts=100)`，`insert_ts=80 < 100` 通过检查；`earliest_delete_ts_` 建 `{3→100}`，跳表插入 `(100,3)`，`deleted_mask_[3]=1`，`n_=1`。因 `100 >= max_load_timestamp_(0)`，触发 `DumpSnapshot`，快照记下"ts=100 时第 3 行已删"。

**第二次删除（乱序）**：又来一条删第 5 行 ts=90，比上次早。回调发现第 5 行未删且 `delete_ts=90 > insert_ts=85`，插入 `(90,5)`，`deleted_mask_[5]=1`。新条目 `(90,5)` 落在快照游标之前，`InvalidateSnapshotsCovering` 清空快照，`DumpSnapshot` 从头重建，得到 "ts=90 时删 5、ts=100 时删 3" 两段快照。若再来一条重复删第 3 行 ts=120，`already_deleted=true` 且 `120 >= EarliestDeleteTs(3)=100`，直接跳过——重复删除不增计数。

**查询 ts=95**：快路径的 `latest_snapshot_.max_ts=100 > 95`，走慢路径。找到 `first=90` 的快照 OR 进位图，再从 `snap_next_pos_` 续扫，跳过 `ts=100 > 95` 的条目。最终位图只有第 5 行置位——ts=95 的读者看不到 ts=100 的删除，符合 MVCC。

**查询 ts=110**：快路径命中（`110 >= snapshot.max_ts=100`），直接 OR 快照，位图第 3、5 行置位。搜索时这两行即使离查询向量最近也被跳过，topk=3 的榜单由第 6、1、7 行这样的次近行补位，结果数仍是 3。若把位图方向记反（以为 1 表示命中），就会只返回被删的两行——这是最容易踩的坑。

再补一层工程视角。删除链路与写入链路是两条独立管线：写入走 `insert_record_` 的列缓冲，删除走 `deleted_lists_` 跳表，两者只在 MVCC 时间戳上交汇（`insert_barrier` 决定查询能看到哪些行，`query_timestamp` 决定能看到哪些删除）。这种解耦让"删一个正在被并发写入的 growing 段"成为可能——删除只需记录主键与时间戳，不必等待对应行落地。代价是查询时必须把两条管线的最新状态拼起来，这就是 `Query(bitset, insert_barrier, query_timestamp)` 三个参数的来历：一张位图、一条可见行边界、一个查询时间戳，三者共同定义"此刻哪些行既已插入、又未被删"。

最后看位图长度随写入增长时的边界行为。假设 ts=95 的查询发生在段只有 5 行时，删第 3 行的位图长度是 5；过了几分钟段增长到 8 行，`latest_snapshot_.bitset` 仍是长度 5 的旧快照。当 ts=110 的查询进来，快路径 `inplace_or(snapshot->bitset, or_size)` 用 `or_size = min(5, 8) = 5`，只在目标位图前 5 位做 OR，第 6–8 行不被误标。这种"按较小长度对齐"的写法让旧快照在段增长时依然安全——它覆盖不到的新行本来也没被删除过，默认存活是对的。若换成直接拷贝全量位图，越界或把新行误判成删除都会破坏正确性。

## 关键取舍

**位图去重 + 跳表记时序。** 位图让"这行删过吗"是 O(1) 位测试，跳表让"何时删的、某时间点哪些删生效"可范围遍历。代价是两个结构要维护一致性，异常路径需要回滚索引条目。

**append-only 删除记录，不回改原文件。** 删除只往跳表追加条目、在位图置位，数据文件字节不动。收益是删除写极轻、可乱序到达；代价是查询期必须多做一次位图过滤，且磁盘空间要等 compaction 才真正回收。

**原子快照快路径。** `query_timestamp >= max_ts` 时一次 `inplace_or` 返回，不遍历跳表。收益是绝大多数"查最新数据"的场景删除过滤几乎零成本；代价是要维护 `latest_snapshot_` 的原子替换、失效与内存拷贝。

**快照失效的保守策略。** 新删除落在快照覆盖前缀就清空全部快照重建。收益是绝不返回滞后的删除视图；代价是同时间戳乱序插入会触发整段重建，虽然罕见但代价不小。

**惰性最早删除索引。** `earliest_delete_ts_` 只在遇到乱序更早删除时才构建。收益是常见的顺序删除场景不付哈希表空间；代价是首次乱序时要遍历整个跳表建索引，且要避开 folly F14 的 ABI 坑。

## 边界与常见误解

**误解一：位图里 1 表示"有效行"。** 恰恰相反，`deleted_mask_` 与交给搜索的过滤位图里 1 表示"已删/要过滤"。`Query` 做的是把已删行 OR 进位图，搜索跳过置位行。

**误解二：删除后磁盘字节立即回收。** 不会。删除只在内存跳表与位图登记，列数据文件不变；空间回收发生在后续 compaction 把存活行重写成新段时。查询期靠位图过滤实现逻辑删除。

**误解三：删在插之前也生效。** 不生效。`InternalPush` 明确检查 `delete_ts <= insert_ts` 就跳过，因为删除一个还没插入的行没有意义。

**误解四：被删行让 topk 结果少一个。** 不会。搜索在候选枚举阶段就跳过被删行，它们不占名额，次近的有效行补位；只有有效行总数不足 k 时结果才变少。

**误解五：更早的查询时间戳也能看到后来的删除。** 不能。`Query` 只遍历 `it->first <= query_timestamp` 的条目，ts=100 的删除对 ts=95 的查询不可见，这是 MVCC 一致读的要求。

**误解六：deleted_mask_ 与 deleted_lists_ 是重复存储。** 不是。位图是去重缓存（避免重复插入跳表、加速"是否已删"判定），跳表是有序时序真相（支持按时间戳前缀查询）。两者在 `InternalPush` 里同步更新。

**误解七：加载期重放也会 DumpSnapshot。** `LoadPush` 不转储快照，源码里明确留了 TODO。只有 `StreamPush` 在满足 `timestamps[0] >= max_load_timestamp_` 时才转储。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/core/src/segcore/DeletedRecord.h` | `DeletedRecord` / `SortedDeleteList` | 删除记录主体：跳表存时序、位图去重 |
| `internal/core/src/segcore/DeletedRecord.h` | `Query` / `insert_barrier` | 快/慢两条查询路径、可见边界约束 |
| `internal/core/src/segcore/DeletedRecord.h` | `InternalPush` / `earliest_delete_ts_` | 去重、乱序处理、置位与异常回滚 |
| `internal/core/src/segcore/DeletedRecord.h` | `DumpSnapshot` / `DeleteSnapshot` | 分段快照转储与原子快路径 |
| `internal/core/src/segcore/SegmentGrowingImpl.cpp` | `LoadDeletedRecord` / `StreamPush` | growing 段的删除入口 |
| `internal/core/src/segcore/ChunkedSegmentSealedImpl.cpp` | `LoadDeletedRecord` / `LoadPush` | sealed 段的删除入口 |
| `internal/core/src/common/BitsetView.h` | `BitsetView` | 位图跨层传给搜索的视图类型 |
| `internal/core/src/bitset/bitset.h` | `inplace_or` | 快照位图合并进过滤位图 |

## 参考

- [Milvus 源码：DeletedRecord.h](https://github.com/milvus-io/milvus/blob/master/internal/core/src/segcore/DeletedRecord.h)：删除记录的跳表、位图、快照与查询路径实现。
- [Milvus 源码：SegmentGrowingImpl.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/segcore/SegmentGrowingImpl.cpp)：growing 段删除入口与流式推送。
- [Milvus 文档：删除操作](https://milvus.io/docs/delete.md)：用户侧 DELETE 语义与时间旅行的一致性说明。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）若做删除，需要在行级直接改标记或维护墓碑；Milvus 把删除做成"跳表记时序 + 位图过滤 + 查询期跳过"三段式，让删除写极轻、读时统一过滤。五条工程启示：

1. **能用位测试就别用列表搜。** 一行一位让"是否删除"成本恒定，与删除规模解耦。
2. **写时追加、读时过滤是可行的取舍。** 删除不回改原文件，把代价移到查询期；只要查询期过滤足够便宜（位图 OR + 跳过），总体就划算。
3. **一致性视图要原子发布。** `latest_snapshot_` 的 atomic store/load 让读者永远看到一个完整快照，不会读到"位图更新了一半"的中间态。
4. **乱序与重复是常态，不是异常。** `max_ts_before_push`、`settled`、`earliest_delete_ts_` 三套机制专门处理乱序删除，设计任何带时间戳的增量系统都要预设输入可能乱序。
5. **边界要显式标注。** `insert_barrier` 让"哪些行已经插入"成为显式参数，防止删除误伤尚未可见的行——给 agent 设计增量更新链路时也应把可见边界作为参数传递，而非隐式假设。
