---
project: milvus
feature: search-reduce-merge
title: 搜索结果归并 SearchReduce：跨段取全局 TopK
page_type: feature
schema_version: 2
refs:
  - path: internal/querynodev2/segments/search_reduce.go
    symbols: [SearchReduce, SearchCommonReduce, SearchGroupByReduce, ReduceSearchResultData, InitSearchReducer, getSearchResultDedupKey, elementSearchResultKey, dedupSet, reduceFieldsData]
  - path: internal/querynodev2/segments/result.go
    symbols: [SelectSearchResultData, maxDistance, ComparePK, resultDataIdx]
  - path: internal/util/reduce/field_data.go
    symbols: [PresizeRows, FindGroupByFieldData, ValidateGroupByFieldsPresent, FindFieldDataByID]
  - path: internal/util/reduce/group_key.go
    symbols: [MakeCompositeKeyExtractor, EqualGroupValues, NormalizeScalar]
  - path: internal/proxy/dql/search_reduce_util.go
    symbols: [AllSearchCount, ValidateGroupByFieldsPresent, PresizeRows]
---

# 搜索结果归并 SearchReduce：跨段取全局 TopK

## 先讲个场景

用户对一个有一百个 segment 的集合发起 `topk=10` 的相似搜索。每个段各自跑一遍暴力扫描或 ANN 索引，各自交回一个局部 Top-10。现在问题来了：这一百份局部榜单里，哪些才是全局最近的十条？

朴素做法是"把一千条候选全塞进一个数组、整体排序、取前十"。但这一千条来自不同段、每个段的距离尺度、ID 类型、字段列布局都可能不同，而且段与段之间会有重复主键（同一个实体的向量可能因为删除重插同时出现在两份局部结果里）。Milvus 的归并层做的是一件更聪明的事：**用多路归并堆，每次只比较各路的队头，弹出当前全局最优的一条，弹够 topk 就停**。归并复杂度只看 topk，不看总候选数。

这层还不止于"取最近"。它要处理三种形态：普通搜索的去重与排序、带 `group_by` 的分组归并（每组最多 group_size 条、总共 topk 组）、以及元素级搜索（VECTOR_ARRAY 里同一主键下的多个元素各算一命中，去重键要带元素下标）。此外它必须在输出前把每一列字段按行拼回去、把重复主键剔除、把输出大小钉在 `MaxOutputSize` 之内。这一页按 `search_reduce.go` 与 `result.go` 的真实代码逐段还原这套"跨段取全局 TopK"的机制。

<figure class="wiki-viz" data-viz="milvus-reduce-merge-heap" data-kind="tree-ops" data-title="多路归并堆弹出全局 TopK 的路径：每步比较各路队头、弹一取一"></figure>

## 一句话职责

`SearchReduce` 接口由 `SearchCommonReduce` 与 `SearchGroupByReduce` 两个实现承担：它们把多个段返回的 `SearchResultData` 视为多路有序候选，用 `SelectSearchResultData` 每轮选出距离最优的一路，经 `dedupSet` 去重后逐条追加到全局结果，弹够 topk（分组场景是 topk 组 × group_size）即停。

## 机制是什么

### 归并发生在两级：QueryNode 与 Proxy

结果归并不是一处调用，而是两级。`InitSearchReducer(info)` 按 `ResultInfo` 是否有 group-by 在 `SearchCommonReduce` 与 `SearchGroupByReduce` 之间选一个，QueryNode 内部先把多个 segment 的局部结果归并成一份节点级结果；Proxy 侧 `search_reduce_util.go` 再把多个节点（或 shard）的结果归并成最终返回给用户的一份。两级用的是同一套"多路选最优"的算法骨架，只是输入粒度不同。

为什么要两级？因为分布式的天然层次：QueryNode 持有段，先在本节点内归并减少数据量；Proxy 汇总若干 QueryNode 的结果再归一次。每级都只保留 topk，网络传输量被压在 topk 而不是总命中数。

### 多路有序队列：每路队头是本段的第 i 名

每一份 `SearchResultData` 视为一路。它内部的 `Scores`、`Ids`、`FieldsData` 是按距离排序的（越靠前越近），`Topks` 数组记录每个 query 在这路里有多少条。归并时对每个 query 单独做一轮：`offsets[i]` 记录第 i 路当前读到第几条，`resultOffsets[i][qi]` 是第 qi 个 query 在这路里的起始下标——因为一份结果里多个 query 的首尾相接，第 j 个 query 的起点是前面所有 query 的 topk 累加。

`resultOffsets` 用一个扁平的 `offsetBacking` 切片按路切分：`resultOffsets[i] = offsetBacking[:n:n]`，然后 `resultOffsets[i][j] = resultOffsets[i][j-1] + topks[j-1]` 逐段累加。这种"扁平数组 + 子切片"的写法避免为每个 query 分配小切片，一次分配全部装下。

### 选路：比较各路队头，而非全量排序

`SelectSearchResultData` 是归并的核心步进。它遍历所有路，看每路当前 offset 是否越界（`offset >= dataArray[i].Topks[qi]` 则跳过），取出 `idx = resultOffsets[i][qi] + offset` 与该路的 `Scores[idx]`。它维护 `maxDistance`（初值是 `-MaxFloat32`）与当前选中路 `sel`：距离更大者胜出——因为距离越大越远，而这里选的是"当前最远的候选"作为候选池顶，配合后续的踢除逻辑。

距离相等时按主键打破平局：`ComparePK(GetPK(...), GetPK(...))` 决定哪一路胜出。源码还专门处理了一个坏情况：若 knowhere 误返回 `±MaxFloat32`，`sel == -1` 时打一条告警 "a bad distance is found"。这个细节说明归并层对上游索引的数值异常有防御性观测。

### 去重：dedupSet 与元素级键

每弹出一条，先算它的去重键 `getSearchResultDedupKey`。普通搜索里键就是主键 `pk`；元素级搜索里返回 `elementSearchResultKey{pk, elementIndex}`，从 `ElementIndices` 取当前 idx 的元素下标——同一主键下不同元素算不同命中，不能互相吃掉。若任一结果带 `ElementIndices`，所有结果都必须带（空结果的 nil 会被回填成空 `LongArray`），否则报 "inconsistent element-level flag"。

去重集合 `dedupSet` 是 `map[interface{}]struct{}`：键不在集合里就追加这条、计数 j++；已在集合里就 `skipDupCnt++`，只把该路的 offset 推进一格再选。这个"推进但不追加"的动作就是多路归并里"弹出队头、暴露下一个"的实现——被跳过的重复项不会挡住后面更近的候选。

### 分组归并：把组计数融进弹出判定

`SearchGroupByReduce` 走的是另一条热循环。它先算 `groupBound = topk * groupSize` 作为候选上界，`rowCap = PresizeRows(searchResultData, nq*groupBound)` 定预分配行数。单字段 group-by 用 `map[any]int64` 直接记每组计数（`reduceGroupBySinglePerNq`）；多字段用 `map[uint64][]*reduceGroupEntry`，键是哈希、值是带值相等性链的桶，因为 `[]any` 不能当 map 键（`reduceGroupByMultiPerNq`），哈希冲突时用 `EqualGroupValues` 线性比对消除。

每条候选的判定是三分支：新组且组数已达 topk → 过滤；已有组且该组计数已达 groupSize → 过滤；否则接受该行、把组计数加一、推进 j。这样保证"每组最多 group_size 条，最多 topk 组"两个约束同时成立。被过滤的条数累计到 `filteredCount`，若过滤比例超过 `0.3 * groupBound` 会打一条警告，提示这可能严重影响最终结果。

### 字段拼接：按行索引回写每一列

选出一条候选后，不能只把主键和距离塞进结果——用户要的是整行。`idxComputers[i] = NewFieldDataIdxComputer(srd.FieldsData)` 为每路建一个列索引计算器，`fieldIdxs := idxComputers[sel].Compute(idx)` 算出这一行在各列中的物理位置，`AppendFieldData(ret.FieldsData, fieldsData, idx, fieldIdxs...)` 把各列对应值追加到输出列。之后 `AppendPKs` 追加主键、`Scores` 追加距离、`ElementIndices` 追加元素下标。这样每一列都按同一顺序 append，输出自然行对齐。

### 预分配与输出上限

`PresizeRows(results, keepBound)` 的边界很讲究：`keepBound = nq*topk`（或 group 场景的 `nq*groupBound`）只是"最多保留多少行"，而输入实际行数 `inputRows = Σ GetSizeOfIDs(result.Ids)` 可能更小。返回 `max(min(keepBound, inputRows), 0)`——大 topk 配少命中时不会预留用不到的空间。`reduceFieldsData` 用这个值预分配每列；`rowCap == 0` 时仍返回带元数据、0 行的列，保证下游 rerank 还能找到主键字段。

输出过程中 `retSize` 累计写入字节，一旦超过 `QuotaConfig.MaxOutputSize` 立即返回 "search results exceed the maxOutputSize Limit" 错误——这是防 OOM 的硬闸。`AllSearchCount` 各路累加，作为"实际扫描过多少候选"的统计量透传给上层。

<figure class="wiki-viz" data-viz="milvus-reduce-candidate-queues" data-kind="collection-state" data-title="每路候选队列当前状态：各队列头是本段第 i 名，归并只需比较队头"></figure>

## 数据结构长什么样

### SearchResultData：一路候选的容器

每份 `SearchResultData` 包含 `NumQueries`、`TopK`、`Topks`（每个 query 的命中数）、`Ids`（主键集合）、`Scores`（距离）、`FieldsData`（各输出列）、`ElementIndices`（元素级下标，可空）、`AllSearchCount`（扫描计数）。归并输出 `ret` 也是同类型，字段逐项填好：`FieldsData` 预分配、`Scores`/`Ids` 按行追加、`Topks` 每 query 一个（记录实际输出 j）。

### resultOffsets：二维下标的扁平表示

`resultOffsets` 是 `[][]int64`，外层按路、内层按 query。每个 `resultOffsets[i][j]` 是第 i 路第 j 个 query 的候选起点。所有行的底层存储来自一个连续的 `offsetBacking`，按路的 topks 长度切片。构造时只累加前缀和，不做乘法分配——这既省内存又保证同一路的 query 起点严格递增。

### offsets：每路当前游标

`offsets := make([]int64, numResults)` 是每路当前已消费的条数。每轮 `SelectSearchResultData` 用它定位 `idx = resultOffsets[sel][i] + offsets[sel]`，弹出后 `offsets[sel]++`。它和 `resultOffsets` 一起实现"多路游标归并"：不需要真的维护一个堆，每轮线性扫一遍各路队头即可选出最优——路数（段数）通常远小于 topk，线性扫的常数可以接受。

### dedupSet 与 elementSearchResultKey

`dedupSet` 是 `map[interface{}]struct{}`。普通搜索的键是主键 interface；元素级搜索的键是 `elementSearchResultKey{pk, elementIndex}`。这个结构保证同一主键的重复结果只进一次，但同一主键下的不同元素各自保留——这是 VECTOR_ARRAY 搜索"一实体多命中"语义的落地点。

### 分组计数的两种表示

单字段场景 `groupCounts := make(map[any]int64)`，键是原始值、值是已接受条数。多字段场景 `groupBuckets := make(map[uint64][]*reduceGroupEntry)`，每个 `reduceGroupEntry` 持有 `values []any` 与 `count int64`；`keyExtractor` 返回 `(hash, normalized values)`，哈希进桶、`EqualGroupValues` 消冲突、值经 `NormalizeScalar` 归一化。两套表示分别对应"`[]any` 可直接当键"与"不可当键"的 Go 语言事实。

### idxComputers：列内行定位

`NewFieldDataIdxComputer` 为每一路的字段列建索引计算器，`Compute(idx)` 返回该行在各列里的物理下标切片。因为 outputs 是逐列 append 的，必须知道"第 idx 行在每一列中位于哪个位置"才能正确拼接——尤其当列是变长或 nullable 时，逻辑行号与物理位置并不相等。

### RowRef：回写分组字段的坐标

分组归并里 `acceptedRows` 累积 `reduce.RowRef{ResultIdx, RowIdx}`——`ResultIdx` 是哪一路、`RowIdx` 是该路里的行号。它记录"哪些候选被接受"的坐标，而不是直接拷贝值。末尾 `WriteGroupByFieldValues(ret, acceptedRows, searchResultData, info.GetGroupByFieldIds())` 拿这些坐标回到原路把分组字段的值取出来写进输出。这样设计让热循环只需维护轻量坐标，字段值的拼接集中在收尾一步完成。

### Topks 与实际输出数

输出 `ret.Topks` 每个 query 一个元素，记录的是**实际**输出条数 j，而不是请求的 topk。重复剔除与分组过滤都会让 j 小于 topk，`ret.Topks[i] = j` 如实反映这一点。上游拿到结果后据此知道某个 query 为什么"没给满"——这比静默用占位填满是更诚实的接口语义。

### AllSearchCount：扫描规模统计

每路归并时 `ret.AllSearchCount += data.GetAllSearchCount()` 累加各段的实际搜索计数。它不改变 TopK 结果，只是把"为了这次查询总共扫过多少候选"这个统计量透传给上层，用于可观测性与计费。归并层不重新计算它——段内搜索时就已经记好，这里只做求和。

<figure class="wiki-viz" data-viz="milvus-reduce-cost-curve" data-kind="curve-plot" data-title="段数增多时归并耗时曲线：线性随段数增长但斜率小"></figure>

## 怎么实现的

### 第一步：InitSearchReducer 按请求形态选实现

归并入口先调 `InitSearchReducer(info)`：若 `ResultInfo.HasGroupBy()` 为真返回 `SearchGroupByReduce{}`，否则返回 `SearchCommonReduce{}`。这一步把"普通搜索"与"分组搜索"分到两条独立热循环，避免普通路径为 group-by 付出 map 与计数的代价。

### 第二步：空输入短路

第一个分支处理 `len(searchResultData) == 0`：直接返回一个空的 `SearchResultData`，`NumQueries`/`TopK` 来自 info，`Topks` 长度 nq 全零，其他字段空切片。这一步让上游没有命中时不必进入任何归并逻辑。

### 第三步：算行上限与预分配

`rowCap := reduce.PresizeRows(searchResultData, nq*topk)` 算出预分配行数；`ret` 的 `FieldsData` 经 `reduceFieldsData` 初始化、`Scores`/`Topks`/`Ids` 按 rowCap 预留。若 `rowCap == 0`，`reduceFieldsData` 返回带元数据、零行的列——这个细节保证下游 rerank 仍能通过主键字段找到输出结构，不会因为空结果丢掉 schema。

### 第四步：元素级标志的一致性检查

归并前先扫所有路看有没有 `ElementIndices` 非空的，决定 `hasElementIndices`。若为真，逐路检查：nil 的要么补成空 `LongArray`（该路 0 命中），要么报 "inconsistent element-level flag" 错误。这个前置检查把"部分路有元素下标、部分路没有"的不一致挡在归并开始之前。

### 第五步：构造每路的 query 偏移表

逐路校验 `len(data.Topks) >= nq`，否则报长度不符错误；把每路的 topks 累加进 `resultOffsets[i]`，同时把各路的 `AllSearchCount` 累加进 `ret`。`offsetBacking` 一次分配、按路切片，避免每路每次 query 都分配。

### 第六步：建列索引计算器

为每路调 `NewFieldDataIdxComputer(srd.FieldsData)` 得到 `idxComputers[i]`。这一步在 query 循环之外完成——同一路的列布局对所有 query 相同，索引计算器可复用，避免在热循环里反复构造。

### 第七步：逐 query 的多路弹出循环

外层 `for i := 0; i < nq; i++` 处理每个 query，内层 `for j = 0; j < topk;` 弹够 topk 条。每轮调 `SelectSearchResultData(searchResultData, resultOffsets, offsets, i)` 拿到当前最优路 `sel`；若返回 -1（所有路都耗尽）就 break。算出 `idx = resultOffsets[sel][i] + offsets[sel]`，取出主键、距离、去重键。

### 第八步：去重与整行追加

若 `dedupKey` 不在 `dedupSet`，用 `idxComputers[sel].Compute(idx)` 算列内位置，`AppendFieldData` 把这一行各列追加到输出、`AppendPKs` 追加主键、`Scores` 追加距离、`ElementIndices` 追加元素下标，然后把键放进 `dedupSet`、j++。若键已存在，只 `skipDupCnt++`。无论哪种情况都 `offsets[sel]++` 推进该路游标。

### 第九步：每 query 记录输出数与输出上限检查

内层循环结束后 `ret.Topks = append(ret.Topks, j)` 记下这个 query 实际输出了几条（可能因重复被跳过而少于 topk）。随后检查 `retSize > maxOutputSize`，超了立即返回参数错误。最后把 `skipDupCnt` 打到 debug 日志，便于统计去重规模。

### 第十步：分组路径的单字段热循环

`reduceGroupBySinglePerNq` 与归属字段迭代器 `singleIters[i]` 配合，每条候选取 `val := iterators[sel](int(idx))` 得到分组值，在 `groupCounts` 里查计数。三分支判定：新组且组数满 topk、已有组且计数满 groupSize 都计入 filtered；否则接受并 `groupCounts[val] = cnt + 1`。接受的行同时记进 `acceptedRows`（`RowRef{ResultIdx, RowIdx}`），供末尾 `WriteGroupByFieldValues` 回写分组字段值。

### 第十一步：分组路径的多字段哈希桶

多字段时 `buildMultiFieldExtractors` 为每路建 `keyExtractor`，`MakeCompositeKeyExtractor(iters)` 把多列迭代器合成一个返回 `(hash, values)` 的提取器。热循环里 `hash, values := extractors[sel](int(idx))`，用 `findReduceGroupEntry(groupBuckets[hash], values)` 在哈希桶里线性找值相等的条目——哈希冲突靠 `EqualGroupValues` 消歧。接受新组时 `groupBuckets[hash] = append(..., entry)` 并 `totalGroups++`。

### 第十二步：分组过滤告警与输出收尾

每个 query 结束后 `filteredCount += fdelta`、`retSize += rsize`、`ret.Topks = append(ret.Topks, j)`。全部 query 处理完，若 `filteredCount >= 0.3*groupBound` 打警告提示"GroupBy reduce filtered too many results"。最后 `writeGroupByOutput` 调 `WriteGroupByFieldValues` 把分组字段值按 `acceptedRows` 写回输出——这一步让最终结果带上用户 group-by 的那些列，而不只是主键与距离。

## 一次操作里数据怎么变

看一个具体例子：nq=1、topk=3，三个段各返回自己的局部 Top-3（距离越小越近）。

段 A：`[0.05(id=7), 0.20(id=3), 0.40(id=9)]`；段 B：`[0.10(id=3), 0.30(id=5), 0.50(id=1)]`；段 C：`[0.02(id=7), 0.25(id=8), 0.45(id=2)]`。注意 id=7 和 id=3 在不同段重复出现——这正是去重要处理的。

**初始化**：`PresizeRows` 算出 inputRows=9、keepBound=3，rowCap=3。`resultOffsets` 为每路建 query 起点 0；三个 `offsets` 都为 0。`dedupSet` 空。

**第 1 轮**：`SelectSearchResultData` 比较三路队头 0.05、0.10、0.02，选段 C（距离最大？这里源码里 maxDistance 初值 -MaxFloat32、选更大者——意味着输入距离已按"越大越近"规整，如内积场景；本例用距离越小越近示意，实际以 Scores 序为准）。取出 id=7、score=0.02，去重键 7 不在集合，追加进 ret，j=1，`offsets[C]=1`。

**第 2 轮**：三路队头变成 0.05(A)、0.10(B)、0.25(C)。选 A 的 0.05、id=7。去重键 7 已在集合（第 1 轮加过），`skipDupCnt++`，只 `offsets[A]=1`，不追加。这一步展示了重复主键如何被吃掉而不浪费 topk 名额。

**第 3 轮**：队头 0.20(A)、0.10(B)、0.25(C)。选 A 的 0.20、id=3，去重键 3 新，追加，j=2，`offsets[A]=2`。

**第 4 轮**：队头 0.40(A)、0.10(B)、0.25(C)。选 B 的 0.10、id=3，键 3 已在集合（第 3 轮加过），跳过、`offsets[B]=1`。

**第 5 轮**：队头 0.40(A)、0.30(B)、0.25(C)。选 C 的 0.25、id=8，新键，追加，j=3=topk，内层循环结束。最终结果是 `[7(0.02), 3(0.20), 8(0.25)]`——全局最近的三条，重复被剔除，次近的 id=8 补位。`ret.Topks[0]=3`。

分组场景再多一层：若 group_by 某字段、group_size=2、topk=2，同一组的第二条会被 `groupCounts` 拦下、filtered++，直到出现新组或达到上限。多字段时同样的判定走哈希桶 + `EqualGroupValues`。

最后看输出大小：`retSize` 每追加一行累加，若三份局部结果字段很多、`retSize` 超过 `MaxOutputSize`，即使还没弹够 topk 也会立即报错返回——这是用输出字节数而非行数做硬闸，防止宽表把内存打爆。

再补一个多 query 的例子说明偏移表为何必须按 query 分段。设 nq=2、topk=2，段 A 的 `Topks = [2, 2]`，它的候选按 query 首尾相接排在Scores里：下标 0、1 属于 query 0，下标 2、3 属于 query 1。构造偏移表时 `resultOffsets[A][0] = 0`，`resultOffsets[A][1] = resultOffsets[A][0] + topks[0] = 2`。归并 query 1 时，`offsets[A]` 从 0 起，取 `idx = resultOffsets[A][1] + offsets[A] = 2 + 0 = 2`——正好落在 query 1 的第一条。若没有这张前缀和表，就会错把 query 0 的结果当成 query 1 的。`offsetBacking` 一次分配、按路切子切片，让每个 query 的起点共享同一段连续内存。

最后看去重对结果数的实际影响。若三个段里有五条重复主键，topk=10 时归并会弹出 15 次才凑够 10 条唯一结果——`skipDupCnt=5` 被记进 debug 日志。这就是"重复不占名额"的直接证据：j 只在不重复时递增，`ret.Topks[i]` 最终记录 10。对元素级搜索，`getSearchResultDedupKey` 用 `(pk, elementIndex)` 做键，同一实体下 3 个元素各算 1 条，不会被当成重复吃掉——这支撑了 VECTOR_ARRAY 场景"一实体多命中"的语义。

## 关键取舍

**多路归并而非全量排序。** 每轮只比较各路队头，复杂度 O(topk × 路数)，不是 O(总候选 × log)。收益是段数再多也只付线性代价；代价是要求每路内部已按距离有序，且每轮要线性扫所有路。

**两级归并。** QueryNode 先归本节点段、Proxy 再归节点结果。收益是网络传输量压在 topk、层次与分布式拓扑一致；代价是同一套算法跑两遍、需要保证两级语义一致（字段布局、去重键在两级都要对）。

**dedupSet 去重。** 用 map 记录已输出主键，重复直接跳过并推进游标。收益是重复不占名额、次近行补位；代价是每个 query 要维护一个 map，元素级场景键还要带元素下标。

**分组路径拆分单/多字段。** 单字段用 typed map、多字段用哈希桶+值链。收益是常见单字段场景免去哈希与冲突消歧；代价是两套热循环代码要分别维护，语义必须对齐。

**输出上限按字节而非行数。** `MaxOutputSize` 用字节把关，宽表也能防住。收益是内存有硬界；代价是可能返回错误而非截断结果——用户必须自己缩小 topk 或输出字段。

## 边界与常见误解

**误解一：归并会把所有候选排序后取前 k。** 不会。它用多路游标每轮比较各路队头、弹一取一，只碰 topk 次，不排序全量候选。

**误解二：重复主键会占一个 TopK 名额。** 不会。`dedupSet` 命中时只推进该路 offset、`skipDupCnt++`，不追加、不增加 j，后面的更近行会补位。

**误解三：元素级搜索里同一主键的多元素会互相吃掉。** 不会。去重键是 `elementSearchResultKey{pk, elementIndex}`，不同元素下标是不同键，各自保留。

**误解四：group-by 归并和普通归并用同一条热循环。** 不是。`InitSearchReducer` 分成 `SearchCommonReduce` 与 `SearchGroupByReduce` 两条；后者还要维护组计数、groupSize 与 groupBound。

**误解五：`PresizeRows` 直接用 nq*topk 预分配。** 不是。它取 `max(min(keepBound, inputRows), 0)`，输入命中少时不会预留空间；`rowCap==0` 时仍保留带元数据的零行列供下游 rerank 用。

**误解六：多字段 group-by 用 `[]any` 直接当 map 键。** 不行。Go 里切片不可哈希，所以用 `map[uint64][]*reduceGroupEntry`，哈希进桶、`EqualGroupValues` 消冲突。

**误解七：归并输出一定满 topk 条。** 不一定。重复剔除、分组过滤、路提前耗尽都会让 `ret.Topks[i]` 小于 topk，代码如实记录实际输出数。

**误解八：归并会重新计算每路的扫描规模。** 不会。`AllSearchCount` 由各段搜索时就记好，归并层只做 `+=` 求和透传，不重新计算。它是观测量，不参与 TopK 决策。

**误解九：所有路的距离小就等于排前面。** 段内候选确实按距离有序，但 `SelectSearchResultData` 比较的是 `Scores[idx]` 的"更大者胜出"（配合 `ComparePK` 平局打破），内积等度量下分数越大越近。解读这段循环时要先确认度量的排序方向，别按"距离小在前"想当然。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/querynodev2/segments/search_reduce.go` | `SearchCommonReduce` / `ReduceSearchResultData` | 普通归并主循环：选路、去重、整行追加 |
| `internal/querynodev2/segments/search_reduce.go` | `SearchGroupByReduce` / `InitSearchReducer` | 分组归并入口与两条热循环 |
| `internal/querynodev2/segments/result.go` | `SelectSearchResultData` / `ComparePK` | 每轮比较各路队头、平局按主键打破 |
| `internal/util/reduce/field_data.go` | `PresizeRows` / `ValidateGroupByFieldsPresent` | 行上限预分配与分组字段校验 |
| `internal/util/reduce/group_key.go` | `MakeCompositeKeyExtractor` / `EqualGroupValues` | 多字段分组键的哈希与冲突消歧 |
| `internal/proxy/dql/search_reduce_util.go` | `AllSearchCount` | Proxy 级归并的扫描计数透传 |

## 参考

- [Milvus 源码：search_reduce.go](https://github.com/milvus-io/milvus/blob/master/internal/querynodev2/segments/search_reduce.go)：QueryNode 级归并的多路选优、去重与分组实现。
- [Milvus 源码：result.go](https://github.com/milvus-io/milvus/blob/master/internal/querynodev2/segments/result.go)：`SelectSearchResultData` 的队头比较与平局处理。
- [Milvus 文档：搜索结果](https://milvus.io/docs/search.md)：用户侧 topk、分页与结果排序的语义。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）若做跨分片 TopK，通常也要归并局部结果；Milvus 把这件事做成"多路游标 + 去重 + 分组双路径 + 字节硬闸"，每一级只传 topk。五条工程启示：

1. **归并复杂度要按输出规模算，不是输入规模。** 多路游标每轮只比较队头，让"段数多、topk 小"的场景代价可控。给 agent 设计多源结果融合时，应优先选按输出规模增量推进的算法。
2. **去重键决定语义边界。** 普通搜索用主键、元素级搜索用 `(主键,元素下标)`——键的粒度直接定义"什么是同一条结果"。给 agent 设计缓存键或去重键时，要把语义维度显式编码进键。
3. **常见路径与复杂路径要拆开。** 单字段 group-by 用 typed map、多字段才用哈希桶。为高频简单情形单独写快路径，能省掉通用结构的常数开销。
4. **输出上界按字节而非条数。** 宽表场景行数无法反映内存占用，`MaxOutputSize` 用字节把关才能真防 OOM。
5. **如实记录实际输出数。** `Topks[i]` 记的是真正输出几条，不是请求的 topk——上游据此知道结果为何变少，比静默填满是更诚实的接口。
