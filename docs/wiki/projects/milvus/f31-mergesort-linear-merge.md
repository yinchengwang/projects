---
project: milvus
feature: mergesort-linear-merge
title: 归并排序 MergeSort：多路有序段线性归并
page_type: feature
schema_version: 2
refs:
  - path: internal/storage/sort.go
    symbols: [MergeSort, rowIndex, rowHeap, sortKeyCol, extractKeys, advanceRecord, seedNext, compareKeys, compareWithLast, saveLast, keyInt64, keyString]
  - path: internal/datanode/compactor/merge_sort.go
    symbols: [mergeSortMultipleSegments]
  - path: internal/compaction/merge_sort.go
    symbols: [CanMergeSort]
  - path: internal/compaction/entity_filter.go
    symbols: [EntityFilter, NewEntityFilter, EntityFilterImpl, Filtered, GetDeletedCount, GetExpiredCount, GetMissingDeleteCount]
  - path: internal/storage/record_reader.go
    symbols: [RecordReader, Next, Close]
---

# 归并排序 MergeSort：多路有序段线性归并

## 先讲个场景

一批已经按主键排好序的 sealed 段要合并成一个大段。最朴素的做法是把所有行读进内存、整体排一次序、再写出去——但段可能有几千万行，全量排序的内存和 O(N log N) 的比较开销都吃不消。既然每个输入段内部已经有序，就不需要重排：像拉链一样，每次从各段的"当前行"里挑主键最小的那行写出，然后只推进那一段的游标。总比较次数从"每行 log 总行数"降到"每行 log 段数"，内存里只需要为每段保留一个当前记录和一个堆元素。

`storage.MergeSort` 做的就是这件事。它是 k 路归并，不是全排序：入参 `rr []RecordReader` 是一组已有序的输入，`predicate` 逐行判定是否保留，`sortedByFieldIDs` 给出归并键，输出经 `rw RecordWriter` 按批次写出。调用方 `mergeSortMultipleSegments` 在 DataNode 侧为每个输入段建 reader、套上记录物化与时间戳覆盖、按删除/TTL 构造 `EntityFilter`，再把这些 reader 交给 `MergeSort`。

这里必须先纠正清单里的两处措辞。第一，"每步只弹出最小主键的一段头行"——源码里堆里放的是每路**当前记录的下一个合格行**，不是整段只有"头行"常驻；段的其余记录仍在 reader 里按需 `Next()` 加载。第二，"被标记行在写出时丢弃"——实际丢弃发生在 `seedNext` 里：`predicate` 返回 false 的行根本不会进堆，也就永远不会被 `appendColumns` 写出。这两点按源码真实路径讲，不照抄图规划。

## 一句话职责

`MergeSort` 用一个小顶堆在多个已按归按键有序的 `RecordReader` 之间做 k 路归并：每路只保留一个当前记录和一个待写行，用 `predicate` 在入堆前滤掉删除/过期行，逐行弹出最小键、按批写出，并在发现输入无序时抛数据完整性错误。

## 机制是什么

### 它解决什么

**第一，把全量排序降成k路归并。** `Sort` 会把所有记录 Retain 在内存里，抽出扁平键数组后做稳定 LSD radix 排序（单个 int64 键时 O(N)）；`MergeSort` 的前提是输入本身已有序，于是只需要一个 `rowHeap`。源码的性能注释写得很直白：堆里每项对应一个 reader 而不是每个在途行，每行比较从 O(log totalRows) 降到 O(log len(rr))，堆小到能常驻缓存。

**第二，让内存随路数而非总行数增长。** `recs[ri]` 是每路当前持有的 `Record`，`keys[ri][fp]` 是它的归并键列，`outputColumns[ri][fi]` 是指向当前 arrow 列的引用，`pos[ri]` 是当前行号，`rowHeap.items` 每路一个 `rowIndex`。`CanMergeSort` 的注释明确说"Each reader holds a live record, so memory grows with the reader count"，并用 `MaxSegmentMergeSort` 给路数设上限。

**第三，把过滤放在写出之前。** `seedNext(ri)` 在把一行推进堆之前调用 `predicate(r, ri, i)`；只有返回 true 的行才 `h.push`。在压缩场景里，这个 predicate 由 `mergeSortMultipleSegments` 构造，内部调 `segmentFilters[ri].Filtered(pk, ts, expireTs)`，一次判定同时覆盖删除标记与 TTL 过期。被滤掉的行只让 `pos[ri]++`，不产生任何输出字节。

### 它不解决什么

- **不校验输入是否有序。** 它假设输入已按 `sortedByFieldIDs` 有序；如果发现弹出的键比上一次写出的键小，才用 `WrapErrDataIntegrityMsg` 报错。事前 eligibility 由 `CanMergeSort` 判断。
- **不对输入做全排序。** `radixSortByInt64` 属于同文件的 `Sort`，不属于 `MergeSort`；两者共用 `rowIndex` 与键类型，但算法不同。
- **不自己分配段 ID 或写文件。** `mergeSortMultipleSegments` 负责建 `NewMultiSegmentWriter`、`SetSegmentMaxRows`、预分配 ID，`MergeSort` 只管把行按序喂给 `RecordWriter`。
- **不永久持有 Record。** `RecordReader.Next()` 返回的是借来的记录，只在下一次 `Next`/`Close` 前有效；`MergeSort` 通过 `advanceRecord` 覆盖 `recs[ri]` 来推进，需要跨推进保留的字段（varchar 键、上次写出的键）都复制进可复用缓冲。
- **不处理任意主键类型。** `mergeSortMultipleSegments` 的 predicate 只为 `Int64` 与 `VarChar` 两种主键生成；`sortKeyCol` 也只支持 `keyInt64` 与 `keyString`，其他类型返回 `unsupported type for sorting key`。

### 上下游是谁

- **上游判定**：`compaction.CanMergeSort(plan, params)` 检查 `params.UseMergeSort` 打开、每个段的 `IsSorted`（或 namespace 分区键时的 `IsSortedByNamespace`）为真、段数不超过 `MaxSegmentMergeSort`；不满足就回退到 `mergeSplit`。
- **reader 构造**：`mergeSortMultipleSegments` 逐段建 `newTextDecodedCompactionSegmentRecordReader`，套 `NewRecordMaterializer` 补齐函数输出列，再用 `wrapReaderWithTimestampOverwrite` 覆盖时间戳，并从 deltalog 构造 `EntityFilter`。
- **输出侧**：`MergeSort` 把行写进 `MultiSegmentWriter`（经 `mergeTextSizeWriter` 包装时还会记录 LOB 行的来源段）；写完后 `writer.Close()`、`GetCompactionSegments()`，并给结果段打 `IsSorted` / `IsSortedByNamespace` 标记。

<figure class="wiki-viz" data-viz="milvus-mergesort-cursor-trace" data-kind="trace-path" data-title="多路游标每步弹出最小键的轨迹"></figure>

## 数据结构长什么样

### rowIndex：用坐标代替指针

`rowIndex` 只有两个 `int32` 字段：`ri` 是 reader 编号，`i` 是该记录内的行号。它按值存进堆，避免每行一次堆分配。`recNo[ri]` 单独计数"这一路读过几个 Record"，因为 `pos[ri]` 每换一个记录就归零——报错时要合成 `(record, row)` 坐标，靠的就是 `recNo[ri]` 与 `idx.i`。

### rowHeap：每路只放一个元素

`rowHeap` 自己实现小顶堆，`items []rowIndex` 加一个 `less` 闭包。`push` 做上浮、`pop` 把末尾元素搬到堆顶再下沉。手写而不用 `container/heap` 的原因是后者 `heap.Push` 收 `any`，每行 boxing 一次分配；归并是每行一次 push，这个开销不能忽略。`less` 先按 `compareKeys` 比较归按键，键相等时按 `x.ri < y.ri` 打破平局——因为每路在堆里最多一个元素，所以相等时两路的 ri 必然不同，稳定性由"同一路的行按 pos 递增重新入堆"保证。

### sortKeyCol：两种键列的零查找表示

`sortKeyCol` 有 `kind int`、`i64 []int64`、`str *array.String`。int64 键直接引用 arrow 的 `Int64Values()` 缓冲，varchar 键持有 array 指针以便 `Value(i)` 免 map 查找与类型断言。它在 `extractKeys(ri)` 里按 `recs[ri].Column(fid)` 重建，每次 `advanceRecord` 后刷新一次，而不是每次比较都查列。

### 四组按 reader 索引的并行数组

`recs []Record`、`keys [][]sortKeyCol`、`pos []int32`、`recNo []int32`、`outputColumns [][]arrow.Array` 都以 reader 编号为下标。`recs[ri] == nil` 是唯一的"这一路耗尽"哨兵；`advanceRecord` 在 `Next()` 返回错误（含 EOF）时把 `recs[ri]` 置 nil，并 `clear(outputColumns[ri])` 与 `clear(keys[ri])`，防止借来的 arrow 缓冲被后续推进覆盖后还被引用。

### 上次写出键的可复用缓冲

`lastI64 []int64` 与 `lastStrBuf [][]byte` 保存上一次弹出的键，`hasLast` 表示是否已有上次。`compareWithLast` 用它检查本次键是否倒退，`saveLast` 写入新值。varchar 用 `append(lastStrBuf[fp][:0], ...)` 复用底层数组，而不是每行 clone 一个字符串，这正是为了消掉"每比较一次就分配"的开销。

### outputColumns 与 appendColumns 的配合

`outputColumns[ri][fi]` 是第 ri 路当前 Record 的第 fi 列引用，`fi` 遍历 `rb.fields`（即 writer schema 的字段顺序）。`appendColumns(outputColumns[idx.ri], idx.i, idx.i+1)` 一次把这行的所有列追加进 `RecordBuilder`——注意它按行号区间 `[i, i+1)` 追加，而不是按字段名逐个查。这依赖 reader 构造时已用 `NewRecordMaterializer` 把函数输出列补齐、用 `existingFields` 对齐了 schema：如果某列在旧段里不存在，reader 契约保证它已填好默认值或 null，`MergeSort` 不再处理缺列。

### 批次大小与写记录的关系

`batchSize` 来自 `compactionParams.BinLogMaxSize`，单位是字节。`rb.GetSize()` 是 builder 累计的字节估算，`>= batchSize` 时 `writeRecord()` 把 builder 里的行 Build 成一个 arrow Record、交给 `rw.Write`，然后 `defer rec.Release()` 归还。这个阈值只控制"一次写多少行"，不改变归并顺序，也不切分输出段——后者由 `MultiSegmentWriter` 按 `MaxSize` 与 `SetSegmentMaxRows` 决定。理解这一层分离，才能明白为什么 `mergeSortMultipleSegments` 同时传了 `BinLogMaxSize` 给 `MergeSort` 又把 `plan.GetMaxSize()` 交给 writer。批次与段的职责互不重叠：前者管写性能，后者管物理文件大小。

<figure class="wiki-viz" data-viz="milvus-mergesort-reader-layout" data-kind="struct-layout" data-title="按 reader 索引的归并状态数组布局"></figure>

## 怎么实现的

### 前置门禁：CanMergeSort

`CanMergeSort` 先看 `params.UseMergeSort`，关闭就直接 false。它按 schema 判断是否 namespace 分区键：是则要求每个段的 `IsSortedByNamespace` 为真，否则要求 `IsSorted` 为真——注释强调"输入必须匹配本计划的顺序，而不只是随便有个 sorted 标记"。最后检查段数不超过 `MaxSegmentMergeSort`。单段也被允许：归并能保留 sorted 标记，而 `mergeSplit` 产出的段未排序、还要补一次 sort compaction。

### 构造 writer 与每路 reader

`mergeSortMultipleSegments` 用预分配段 ID 与 log ID 建 `NewLocalAllocator` 和 `NewCompactionAllocator`，再建 `NewMultiSegmentWriter` 并 `SetSegmentMaxRows`。它逐段构造 reader，套 `NewRecordMaterializer(writerSchema, writerSchema.GetFunctions(), existingFields)` 补齐函数输出列，用 `wrapReaderWithTimestampOverwrite` 覆盖时间戳，并从 deltalog 经 `ComposeDeleteFromDeltalogs` 构造 `EntityFilter`。

### 按主键类型生成 predicate

`predicate(r, ri, i)` 先让 `segmentTotalRows[ri]++`，再按主键类型取列：`Int64` 用 `*array.Int64.Value(i)`，`VarChar` 用 `*array.String.Value(i)`；时间戳列统一从 `common.TimeStampField` 取。有 TTL 字段时读 `*array.Int64` 的 `IsValid(i)`，无效则 `expireTs = -1`。最后返回 `!segmentFilters[ri].Filtered(pk, uint64(ts), expireTs)`——删除/过期行在这里被挡在堆外。

### 初始化：每个 reader 先装一发

主循环前先对所有 reader 调 `advanceRecord(i)`：它执行 `rr[ri].Next()`，把记录存进 `recs[ri]`，EOF 时置 nil；成功则 `pos[ri]=0`、`recNo[ri]++`、`extractKeys(ri)`，并把每列 arrow 数组填进 `outputColumns[ri]`。随后 `seedNext(i)` 把这一路第一行合格记录推进堆。EOF 直接跳过该路，不算错误。

### seedNext：跳过不合格行并维持每路一元素

`seedNext(ri)` 在 `recs[ri] != nil` 时循环：当前行若 `predicate` 为真就 `h.push(rowIndex{ri, i})` 并立即返回；为假则 `pos[ri]++` 继续。走完当前记录就 `advanceRecord(ri)` 换下一条记录，EOF 则正常返回 nil。`pos` 只在记录内前进、换记录才归零，所以每个 `(record, row)` 坐标恰好被 predicate 判定一次，不会重复过滤。

### 弹出、校验与追加

主循环 `h.pop()` 取出最小键的 `idx`。若 `hasLast` 且 `compareWithLast(idx) < 0`，说明输入没按归按键排好，返回 `WrapErrDataIntegrityMsg`，错误信息带上 reader / record / row 坐标与归按键字段 ID。校验通过后 `saveLast(idx)`，`rb.appendColumns(outputColumns[idx.ri], idx.i, idx.i+1)` 把这行的各列追加进 builder，随后 `numRows++`。

### 批次写出与游标推进

`rb.GetSize() >= batchSize` 时 `writeRecord()`：`rb.Build()` 出一个记录、经 `rw.Write(rec)` 写出、`defer rec.Release()`。源码注释解释这是为了绕开 Arrow v12 的小批量写性能问题——攒批会有额外内存拷贝，但比每行写快得多。写完 `pos[idx.ri]++` 再 `seedNext(idx.ri)`，把该路的下一行补进堆。循环结束时若 builder 还有剩余行，再写最后一批。

### 结果段标记与统计

`writer.Close()` 后 `GetCompactionSegments()` 拿到输出段；`isNamespaceSorted := common.UsesNamespacePartitionKey(plan.GetSchema())`，给每段设置 `IsSorted = !isNamespaceSorted` 与 `IsSortedByNamespace = isNamespaceSorted`——保证归并产物能被下一次 `CanMergeSort` 继续选中。最后汇总各 `EntityFilter` 的 `GetDeletedCount`/`GetExpiredCount`/`GetMissingDeleteCount`，上报删除与缺失删除指标。

<figure class="wiki-viz" data-viz="milvus-mergesort-delete-diff" data-kind="state-diff" data-title="删除行在入堆前被丢弃、存活行顺序不变"></figure>

## 一次操作里数据怎么变

看一个最小实例：3 个输入段，主键分别是 `[1,4,7]`、`[2,5,8]`、`[3,6]`，归按键是主键，批次阈值设成 3 行；段 2 的主键 5 被删除标记覆盖。

| 步 | 堆内容（ri:i） | 弹出 | 输出批次 | 说明 |
|---|---|---|---|---|
| 0 | `(0:0)=1, (1:0)=2, (2:0)=3` | — | — | 三路各装一发 |
| 1 | `(1:0)=2, (2:0)=3` | 1（ri0） | `[1]` | ri0 补入 4 |
| 2 | `(0:1)=4, (2:0)=3` | 2（ri1） | `[1,2]` | ri1 的 5 被 predicate 拒，直接补入 8 |
| 3 | `(0:1)=4, (1:1)=8` | 3（ri2） | `[1,2,3]` | 达阈值，写出第一批 |
| 4 | `(1:1)=8` | 4（ri0） | `[4]` | ri0 补入 7 |
| 5 | `(2:1)=6` 不存在，ri2 耗尽 | 6（ri2） | `[4,6]` | 键单调，无倒退 |
| 6 | `(1:1)=8` | 7（ri0） | `[4,6,7]` | 写出第二批 |
| 7 | 空 | 8（ri1） | `[8]` | 收尾写最后一批 |

两个观察点。第一，段 2 的 5 没有出现在任何堆状态里：它在 `seedNext` 里被 predicate 判为 false，只做了 `pos[1]++`，然后由同一个 `seedNext` 继续看下一行 8 并推入堆。所以"删除行回收"发生在入堆前，不是写出时。第二，第 2 步弹出的 2 之后，堆里是 3 和 4 而不是 5——因为 5 已被跳过，归并仍然保持输出键严格递增。

再看内存占用。这个例子里 `recs` 始终只有 3 个当前 Record，`keys` 每个 1 列，`rowHeap` 最多 3 个元素；即使每个段有 1000 万行，这三组数组的大小也不变。真正随数据量增长的是 `outputColumns` 引用的当前 arrow 列与 `rb` 中攒的批次——后者被 `batchSize` 卡住。这正是 `CanMergeSort` 用 `MaxSegmentMergeSort` 限制路数的原因：路数决定常驻内存的基线。

把无序场景也放进来：若段 1 实际是 `[1,9,4]`，第 3 步弹出 9 后 ri0 补入 4，`compareWithLast` 会发现 4 < 9，立即返回 `input record is not sorted by the merge key: reader 0 record 0 row 2 out of order`。归并宁可报错，也不静默产出乱序段——因为下游的二分查找与 sorted 标记都依赖这个不变量。

最后看时间戳覆盖的影响。`wrapReaderWithTimestampOverwrite(reader, s.GetCommitTimestamp())` 把读到的时间戳列统一改成段的提交时间；predicate 取 `common.TimeStampField` 时拿到的是覆盖后的值，再交给 `EntityFilter.Filtered(pk, uint64(ts), expireTs)`。这保证删除判定用的是"这个段提交时的时间"，而不是行写入时的原始时间戳——对 TTL 过期与并发删除的正确性都关键。在 3 段例子里，若段 2 的提交时间早于删除操作，5 就不会被判为已删除，仍会进入输出；这正是数据可见性与物理压缩交织的地方。

把批次写出也放进时间线：3 段例子的 `batchSize` 设为 3 行，第 3 步输出累计到 3 行时 `writeRecord` 写出第一批 `[1,2,3]`；第 6 步结束时 builder 里有 `[4,6,7]` 又满一批；第 8 步只剩 `[8]`，主循环结束后由最后的 `writeRecord` 收尾。注意每批之间 `rb.Build()` 出的 Record 随即 Release，builder 清空后继续接收后续行——因此内存占用被 `batchSize` 卡住，不会随总行数累积。

## 关键取舍

**源码事实：** `MergeSort` 的堆每路一个 `rowIndex`；`rowHeap` 手写以避开 `container/heap` 的 any boxing；`seedNext` 在入堆前调 predicate；`compareWithLast` 检查键倒退并返回数据完整性错误；`rb.GetSize() >= batchSize` 才写一批；`CanMergeSort` 用 `MaxSegmentMergeSort` 限制路数并要求所有输入排序标记匹配。

**架构推论：**

- 每路一元素把比较复杂度压到 O(N log k)，代价是要求输入预先有序，且路数受内存约束。
- 手写堆与扁平键列消掉每行分配，代价是代码量比 `container/heap` 大、要自己维护上浮下沉。
- 过滤前置让输出天然不带删除行，代价是 predicate 必须在每行上做一次 map 查列与类型断言（源码用扁平键列缓解了归按键部分）。
- 攒批写出绕开 Arrow 小批量写性能问题，代价是额外一次内存拷贝与 `batchSize` 调参。
- 乱序即报错保住 sorted 不变量，代价是上游标记一旦撒谎，压缩任务失败而不是降级。

而主核 `engine/db/` 的排序走"外排 + 显式排序键比较"，不依赖上游预先有序，因而在数据无序时仍能工作；Milvus 用前置门禁换来了线性归并的吞吐。

## 边界与常见误解

- **误解一：归并前会把所有行全排序一遍。** 不会。`MergeSort` 假设输入已有序，用堆做 k 路归并；全量 radix 排序是同文件 `Sort` 的事。
- **误解二：删除行在写出时才被丢掉。** 不是。`seedNext` 里 predicate 返回 false 的行根本不进堆，也不会被 `appendColumns` 追加。
- **误解三：每路只有一个"头行"常驻，其余都在盘上。** 每路持有一个当前 `Record`（一个 arrow 记录，可能含多行），堆里放的是其中下一个合格行；内存随 reader 数增长而非段内总行数。
- **误解四：`IsSorted` 有个就行。** 不行。`CanMergeSort` 要求每个段都按本计划的归按键有序；namespace 分区键场景下看的是 `IsSortedByNamespace`。
- **误解五：键相等的行的输出顺序是随机的。** 不是。`less` 用 reader 编号打破平局，同一路的行按 `pos` 递增重新入堆，因此相等键保持输入相对顺序。
- **误解六：输入乱序时会静默产出乱序段。** 不会。`compareWithLast` 发现键倒退就抛 `WrapErrDataIntegrityMsg`，并带上坐标与字段 ID。
- **误解七：`MergeSort` 自己按目标大小切段。** 不。切段由 `MultiSegmentWriter` 负责，`MergeSort` 只设定 `batchSize` 控制写记录的批次大小。
- **误解八：varchar 键每次比较都从 arrow 里 clone 字符串。** 不。`lastStrBuf` 复用底层字节数组，`sortKeyCol.str` 持有 array 指针用 `Value(i)` 读取，避免每行分配。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/storage/sort.go` | `MergeSort` / `rowHeap` | k 路归并主循环与小顶堆 |
| `internal/storage/sort.go` | `seedNext` / `compareWithLast` | 入堆前过滤与乱序检测 |
| `internal/storage/sort.go` | `rowIndex` / `sortKeyCol` | 免分配的坐标与键列表示 |
| `internal/datanode/compactor/merge_sort.go` | `mergeSortMultipleSegments` | reader 构造、predicate 与结果标记 |
| `internal/compaction/merge_sort.go` | `CanMergeSort` | 归并可行性门禁 |
| `internal/compaction/entity_filter.go` | `Filtered` | 删除与 TTL 过期判定 |
| `internal/storage/record_reader.go` | `RecordReader` | 借出记录的 reader 契约 |

## 参考

- [Milvus MergeSort 源码](https://github.com/milvus-io/milvus/blob/master/internal/storage/sort.go)
- [Milvus 压缩归并入口源码](https://github.com/milvus-io/milvus/blob/master/internal/datanode/compactor/merge_sort.go)
- [Milvus compaction 文档](https://milvus.io/docs/compaction.md)

## 与主核 / AI 的关系

多路归并与主核 `engine/db/` 的并行 Merge Append 同构：都假设各输入流已按排序键有序，用小顶堆选最小键，并依赖确定性 tie-break 保证结果可复现。差异在于主核把排序键可见性放在事务快照里，Milvus 靠 `IsSorted` 标记与 `CanMergeSort` 门禁把前提显式化，一旦标记失真就抛数据完整性错误。

对 agent 工程有三条可搬用的经验：其一，把"每路一个候选"的小堆作为流式合并的默认结构，比较代价只随路数增长；其二，过滤要在入堆前做，别让注定被丢弃的数据参与后续处理；其三，对"输入已满足前提"的假设要有运行时校验，前提被破坏时明确失败而不是产出错误结果。
