---
project: weaviate
feature: sort-multi-key
title: 排序器：多属性排序与倒排排序
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/sorter/comparator.go
    symbols: [comparator, newComparator, compare]
  - path: adapters/repos/db/sorter/basic_comparators.go
    symbols: [basicComparatorProvider, provide, stringComparator, dateComparator, lessValue, handleNils]
  - path: adapters/repos/db/sorter/comparable_sorter.go
    symbols: [comparabeSorter, insertSorter, addComparable, findPosition, defaultSorter, Less]
  - path: adapters/repos/db/sorter/inverted_sorter.go
    symbols: [invertedSorter, SortDocIDs, sortDocIDsWithNesting, sortRoaringSetASC, sortRoaringSetDESC, extractDocIDsFromBitmap, startNestedSort]
  - path: adapters/repos/db/sorter/lsm_sorter.go
    symbols: [LSMSorter, lsmSorter, Sort, createHelper, lsmSorterHelper, getSorted]
  - path: adapters/repos/db/sorter/query_planner.go
    symbols: [queryPlanner, Do, EstimateCosts]
---

# 排序器：多属性排序与倒排排序

## 先讲个场景

你在 Weaviate 里查一批文章，想"先按出版日期从新到旧，日期相同的再按标题字典序排，只要前 20 条"。这看起来是数据库最基础的 ORDER BY，但落到向量数据库里其实有两层难题。

第一层是**多键字典序**：两个对象比大小，先比日期；日期一样才比标题；标题也一样还得有个稳定的兜底，否则分页时同一条记录可能在两页里反复出现或消失。排序器必须把"主键优先、次键平手时才介入"这件事做成一个逐层推进的比较过程，而不是简单地把几个字段拼起来。

第二层是**从哪拿候选数据**。最朴素的办法是把对象桶里的每个对象反序列化、抽出排序属性、两两比较再排序——通用，但对象一多就要解码整张表。Weaviate 还有一条更快的路：如果排序属性建了 filterable 索引，倒排桶里的键本身已经按字节序排好，只要顺序保持了数据的逻辑序（日期、整数、浮点数就是），就能直接顺着桶游标读出已经有序的 docID，省掉反序列化与 N log N 的内存排序。代价是这条路只支持有限的场景，于是引擎需要一个查询规划器在两条路之间选。

这页讲的就是这两层：`comparator` 怎么做多键字典序比较，`invertedSorter` 怎么沿倒排桶走有序路径，`queryPlanner` 什么时候放行这条快路，以及升序和降序在两条路上分别怎么实现。

## 一句话职责

`lsmSorter` 接收 `[]filters.Sort` 排序键与候选 docID，`queryPlanner` 选择走倒排桶的 `invertedSorter` 还是走对象桶的插入排序，最终返回按多键字典序排列、`limit` 截断的 docID 列表。

## 机制是什么

排序模块的分层很清楚：入口是 `LSMSorter` 接口，实现为 `lsmSorter`；它先把排序请求交给 `queryPlanner.Do` 做路径决策；走快路时构造 `invertedSorter`，走慢路时用 `lsmSorterHelper` 遍历对象桶。两条路最终都产出 docID 序列，区别只在"有序序列怎么得到"。

多键比较的核心是 `comparator`。它持有一个 `[]basicComparator`，每个元素对应一层排序键。`compare(a, b)` 从 `level=0` 开始逐层调用 `comparators[level].compare(a.values[level], b.values[level])`，遇到第一个非零结果就返回——这正是字典序的定义：主键分出胜负就不再看次键。`values` 里每层放的是该对象在这个键上的值，由 `comparableCreator` 从对象二进制或对象结构里抽出。

每个 basic comparator 由 `basicComparatorProvider.provide(dataType, order)` 按数据类型选出。文本用 `stringComparator`（大小写不敏感，用 `strings.ToLower` 比），数值用 `float64Comparator`，日期用 `dateComparator`（`time.Time.Before`），布尔用 `boolComparator`；数组类型用对应的 `*ArrayComparator` 逐元素比，比完再按长度比；电话号码与地理坐标走 `float64ArrayComparator`；未知类型落到 `anyComparator`。每个比较器内部都有一个 `lessValue`，由 `lessValue(order)` 决定：升序返回 -1、降序返回 1。所以"降序"不是另写一套比较逻辑，而是把每个比较器的方向取反。

<figure class="wiki-viz" data-viz="weaviate-sort-type-matrix" data-kind="matrix-grid" data-title="数据类型到专用比较器的映射矩阵：文本数值日期布尔各有实现"></figure>

快路 `invertedSorter` 的前提是首排序键可过滤且用字节序保持编码的倒排桶。`sortDocIDsWithNesting` 从首键构造 bucket 名、用 `AcquireBucketForRead` 固定住桶，确认策略是 `StrategyRoaringSet`，再按 `orders[0]` 分到 `sortRoaringSetASC` 或 `sortRoaringSetDESC`。ASC 沿游标正序读，每行是一个 `(值, docID 位图)`，从位图里取出在 allowlist 中的 id；一旦攒够 limit 就可以提前退出。DESC 则先 `quantileKeysForDescSort` 估算尾部窗口，从后往前逐窗口读，最后整体反转。

多键在快路上靠**递归**处理：当某行的 docID 多于一个且还有后续排序键，`startNestedSort` 用这批平手 id 建一个 allowlist，递归调 `sortDocIDsWithNesting` 用剩余键再排一遍，把结果拼回去。这样不需要在内存里对全体候选做 N log N 排序，内存占用被限制在 limit 量级。

<figure class="wiki-viz" data-viz="weaviate-sort-compare-trace" data-kind="trace-path" data-title="候选对象沿多排序键逐层比较的轨迹：主键分胜负，平手才比次键"></figure>

## 数据结构长什么样

### comparable：排序的最小载体

`comparable` 结构只有四个字段：`docID uint64`、`values []interface{}`（按优先级排列的排序键的值，最重要在第 0 位）、`payload interface{}`（附带的原始数据或距离，不参与比较）。`comparableCreator` 负责从对象构造它：`createFromBytes` 用 `comparableValueExtractor.extractFromBytes` 从对象二进制里逐属性抽取，`createFromObjectWithPayload` 从已解码对象抽取。一个细节值得记住：`extractFromBytes` 对不存在的属性返回 `nil`，比较器用 `handleNils(aNil, bNil, lessValue)` 统一处理——两边都空算平手，一边空则按方向决定谁在前。

### 两种排序器：插入式与全量式

`comparabeSorter`（源码就是这个拼写）有两个实现。`insertSorter` 在添加元素时就维护有序队列：`addComparable` 先判 limit，未满就 `insert` 用 `findPosition` 二分找到插入位；满了就拿新元素和队尾比，只有"更小"才挤掉队尾。这让上限内存恒定为 limit，适合对象桶扫描这种边读边筛的场景。`defaultSorter` 则先无条件收下所有元素，在 `getSorted` 时调 `sort.Sort`，通过 `Less` 调 `comparator.compare(...) == -1` 完成全量排序。对象排序路径 `objectsSorter` 用后者，因为它拿到的已经是内存中的对象切片。

### 倒排排序的窗口与注解

`invertedSorter` 自己不持有状态容器，它依赖 `lsmkv.Bucket` 的 `CursorRoaringSetCtx`。DESC 路径的 `quantileKeysForDescSort` 按 allowlist 命中率估算要读多少行：`matchRate = ids.Len()/totalCount`，`estimatedRowsHit = max(1, limit/matchRate*2)`，再用桶的 `QuantileKeys` 取分位点，把键空间切成窗口。所有执行细节都通过 `helpers.AnnotateSlowQueryLogAppend(ctx, "sort_query_planner", ...)` 写进慢查询日志，包括扫描行数、seek 次数、实际命中率与嵌套深度——这是这套快路最重要的可观测性出口。

### 规划器的输入

`queryPlanner` 持有 store、`dataTypesHelper`、以及一个 `runtime.DynamicValue[bool]` 形式的全局开关。`Do` 先调 `EstimateCosts` 估出对象桶与倒排桶两条路的成本，只有倒排不更贵、排序键只有一层、首键类型是 date/int/number、属性桶存在、且开关未关闭时才返回 `useInverted=true`。任何一条不满足都静默回退到对象桶，并把原因写进慢查询日志。

`EstimateCosts` 的估算口径值得单独一提：对象桶路径按候选数与对象解码成本估，倒排路径按 `limit` 与 allowlist 命中率的比值估出要读的行数——命中率越低（过滤越严），倒排路径要读的行越多。这个估算解释了为什么"过滤很严 + 排序键有索引"未必走快路：allowlist 里对象稀疏时，倒排桶每行位图里命中的对象少，读很多行也凑不满 limit，成本反超对象桶。慢查询日志里那句 "predicts an estimated cost savings of %.2fx" 就是这条估算的输出，调参时可以直接拿它判断回退是否合理。

<figure class="wiki-viz" data-viz="weaviate-sort-order-diff" data-kind="state-diff" data-title="升序与降序的候选集相同，仅比较方向与返回顺序翻转"></figure>

## 怎么实现的

### 入口与路径决策

`Shard.sortedObjectList` 构造 `sorter.NewLSMSorter`，传进 store、读 schema 的回调、类目与开关；`lsmSorter.Sort` 先调 `queryPlanner.Do(ctx, nil, limit, sort)` 决策，再按结果分派：走倒排就 `NewInvertedSorter(...).SortDocIDs`，否则 `bucket.Count` 取总数、`createHelper` 建比较器与值抽取器、`getSorted` 遍历对象桶。带候选集的 `SortDocIDs` 与带距离的 `SortDocIDsAndDists` 是同构的两条分支，后者不查规划器——因为向量检索后的重排必须对每个给定 docID 读对象，倒排快路不适用。

### 对象桶慢路

`lsmSorterHelper.getSorted` 用 `bucket.Cursor()` 从头遍历，`storobj.DocIDAndTimeFromBinary` 解出 docID，`createFromBytes` 抽出排序值，`insertSorter.addComparable` 边读边维护 top-limit。带候选集的 `getSortedDocIDs` 用 allowlist 迭代器逐个 `GetBySecondaryWithBuffer` 按 docID 取对象二进制，复用缓冲区（`createFromBytes` 会把值拷出来，不保留切片引用，所以复用安全）。`objectsSorter.Sort` 走的是另一条：`defaultSorter` 收齐全部 `comparable`，`sort.Sort` 一次性排完，再把 payload 里的对象与距离写回原切片前 `slice` 位。

### 倒排快路

`invertedSorter.SortDocIDs` 进入 `sortDocIDsWithNesting`：`extractPropNamesAndOrders` 拆出属性名与方向，校验路径长度只能为 1（不支持按引用排序），`helpers.BucketFromPropNameLSM` 找桶并 `AcquireBucketForRead` 固定，`bucket.Strategy()` 必须是 `StrategyRoaringSet`。ASC 分支沿游标正序遍历，`extractDocIDsFromBitmap` 从每行位图里筛出在 allowlist 中的 id；无后续键时允许在攒够 limit 后立即 `earlyExit`，有后续键时必须读完当前行才能做平手子排序。DESC 分支按窗口从后往前读，每个窗口内也要读完（最好的结果总在窗口末尾），局部反转后再在最后整体 `slices.Reverse`。

### 平手的递归子排序

`startNestedSort` 是快路支持多键的关键：把当前行里"同值"的 docID 做成 `helpers.NewAllowList(ids...)`，用剩余排序键递归调 `sortDocIDsWithNesting`，并把 `nesting` 加一用于日志缩进。这一设计让多键排序保持字典序语义，同时把内存占用压在 limit 以内；代价是最坏情况下每行都会触发一次子查询，复杂度变成 O(命中行数 × 排序键层数)。

### 升值与降值的实现差异

在对象排序路径上，升序与降序共用同一套 `comparator`，唯一区别是 `lessValue(order)` 返回 -1 还是 1——每个具体比较器的 `compareFloats64` / `compareDates` / `compareStrings` 都把方向与这个符号相乘，所以翻转方向就是取反。候选集完全不变，只是队列里的顺序反了。倒排路径的 DESC 不能这样简单取反：桶是按 ASC 字节序存储的，所以走的是"尾部窗口探测 + 局部反转 + 整体反转"，并且为了平手时 docID 仍是升序，每个窗口的 id 列表要先 `slices.Reverse` 一次。

## 一次操作里数据怎么变

有三个候选对象：doc1 日期 2024-03-01、标题 "Zebra"；doc2 日期 2024-03-01、标题 "Apple"；doc3 日期 2024-05-01、标题 "Mango"。请求按 `published desc`、`title asc` 排序，limit=2。

1. **规划**：`queryPlanner.EstimateCosts` 发现首键 `published` 是 date 且建了 filterable 索引，只有一层排序键（此处简化为单键决策示例），开关未关，选择 `invertedSorter`。
2. **走倒排 DESC**：`quantileKeysForDescSort` 用命中率估出窗口，`sortRoaringSetDESC` 从最后一个日期窗口开始读。
3. **读行**：日期 2024-05-01 那行只有 doc3，先收下；日期 2024-03-01 那行有 doc1 与 doc2 两个平手 id。
4. **平手递归**：因为还有 `title asc` 这个后续键，`startNestedSort` 用 {doc1,doc2} 建 allowlist，递归按标题排：Apple(doc2) < Zebra(doc1)，得到 [doc2,doc1]。
5. **拼接与反转**：按窗口从后往前读时先收 doc3，再把 [doc2,doc1] 拼到前面，局部反转保证平手 id 的顺序，最后整体反转，limit 截断后返回 [doc3, doc2, doc1] 的前两位——doc3（最新日期）与 doc2（同日中标题最前）。

如果改成 `published asc`，对象排序路径会走 `insertSorter`：每读一个对象，`comparator.compare` 用 `dateComparator.lessValue = -1` 比较，日期早的 `compareFloats64` 类比晚的小，队列按升序维护。候选集还是这三个对象，没有任何增删，只是方向取反——这正是"排序方向只是比较器取反"的含义。唯一的例外是倒排 DESC 那条路：它换了读法（窗口探测）而不只是换比较符号，但产出的集合仍是同一批候选。

再看一个带过滤的场景：向量检索召回了 200 个 docID 与各自距离，随后要按 `price asc` 重排取前 10。`SortDocIDsAndDists` 不走规划器，直接 `lsmSorterHelper.getSortedDocIDsAndDistances` 逐个 `GetBySecondaryWithBuffer` 读对象，把价格喂给 `insertSorter`，同时把距离放进 payload。排序完成后 `extractPayloads` 把距离写回对应位置——排序键与距离是两套数据，后者只是"搭车"跟着对象走，不参与比较。

这里有个容易忽略的稳定性细节。`insertSorter.addComparable` 在满了之后只在 `comparator.compare(el, last) == -1` 时才挤掉队尾；`findPosition` 用二分找插入位，条件是 `compare(el, middle) != -1` 就往右半边走。也就是说，新元素与现有元素"平手"（compare 返回 0）时会排到同值元素的后面，先来的保持在前面。这让对象桶扫描顺序成为平手时的天然兜底序——虽然源码没有显式按 docID 兜底，但对象桶游标本身是稳定序，所以分页不会随执行计划抖动。相对地，倒排 DESC 路径为了平手时 docID 仍是升序，专门在 `processDESCWindow` 里对每个窗口的 id 列表先做一次局部 `slices.Reverse`，再在 `sortRoaringSetDESC` 末尾整体反转——两处反转叠在一起，才保证"日期相同的对象按 docID 升序"这个次生顺序不被整体反转搞反。这两条路径用不同手段达成了同一个目标：平手时顺序可预测。

## 关键取舍

**对象桶通用 vs 倒排桶快速。** 对象桶路径能排任何类型、支持任意多键，但要反序列化对象并做内存排序；倒排桶路径只读位图、内存 bounded by limit，却只支持 date/int/number 且规划器要先算成本。这个分歧由 `queryPlanner` 动态裁决，并写进慢查询日志供调参。

**多键靠递归而非内存排序。** 快路在平手时启动子查询，保持字典序与低内存，代价是平手多时子查询次数上升。`startNestedSort` 的日志带 nesting 缩进，正是为了让这种放大可见。

**方向在比较器里取反。** 对象路径的 asc/desc 共用比较器，只在 `lessValue(order)` 处翻转符号，代码量与出错面都小；倒排路径的 DESC 则用窗口探测适配 ASC 存储，属于"同一语义、不同实现"的妥协。

**空值由 `handleNils` 统一。** 每个比较器先 `untypedNil` 把类型化 nil 归一，再交给 `handleNils`；两边都空算平手，单边空按方向决定。这让"属性缺失"有确定语义，代价是每个比较器都要写一遍 untypedNil 模板。

**可观测性内建。** 规划决策、扫描行数、seek 次数、命中率、嵌套深度都进 `AnnotateSlowQueryLogAppend`。排序路径的选择不再是黑盒，但要看懂慢查询日志里 `sort_query_planner` 这一段才行。

## 边界与常见误解

**误解一：以为降序是另写一套比较器。** 不是。对象排序路径里 asc/desc 共用 `comparator`，`lessValue(order)` 只是把方向符号从 -1 翻到 1。候选集不变，变的只是队列顺序。

**误解二：以为倒排 DESC 也只是把比较符号取反。** 不是。倒排桶按 ASC 字节序存，DESC 走 `sortRoaringSetDESC` 的窗口探测与多次反转，且不能提前退出。方向语义相同，执行路径完全不同。

**误解三：以为多键排序是把几个字段拼成一个键。** 不是。`comparator.compare` 逐 level 比较，首个非零结果就返回；倒排快路在平手时递归子排序。这是字典序，不是字符串拼接。

**误解四：以为倒排排序支持所有类型。** 不是。`queryPlanner.Do` 只允许首键是 date/int/number，文本与布尔属性即便建了索引也回退对象桶，因为它们的字节序不等于逻辑序。

**误解五：以为能按引用路径排序。** 不能。`extractPropNamesAndOrders` 明确拒绝 `len(srt.Path) > 1`，报 "sorting by reference not supported"。

**误解六：以为带距离的向量检索后排序也走倒排快路。** 不走。`lsmSorter.SortDocIDsAndDists` 不用规划器，直接对象桶路径，因为必须按给定 docID 逐个读对象取距离。

**误解七：以为 `insertSorter` 和 `defaultSorter` 是同一个东西的两种名字。** 不是。前者边加边排、内存 bounded by limit；后者全量收集后 `sort.Sort`，用于对象切片重排。拼写 `comparabeSorter` 是源码里的历史笔误，两者都实现它。

**误解八：以为排序键空值会被当成 0 参与比较。** 不是。抽取器对缺失属性返回 nil，比较器用 `handleNils` 处理，空值既不等于 0 也不参与数值比较。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/sorter/comparator.go` | `comparator` / `compare` | 多键逐层字典序比较 |
| `adapters/repos/db/sorter/basic_comparators.go` | `basicComparatorProvider` / `provide` / `lessValue` | 类型到比较器映射与方向翻转 |
| `adapters/repos/db/sorter/comparable_sorter.go` | `insertSorter` / `defaultSorter` | 有界插入排序与全量排序 |
| `adapters/repos/db/sorter/inverted_sorter.go` | `invertedSorter` / `sortDocIDsWithNesting` / `startNestedSort` | 倒排快路与平手递归 |
| `adapters/repos/db/sorter/lsm_sorter.go` | `lsmSorter` / `Sort` / `SortDocIDsAndDists` | 入口分派与三条排序流程 |
| `adapters/repos/db/sorter/query_planner.go` | `queryPlanner` / `Do` / `EstimateCosts` | 快路决策与成本估算 |
| `adapters/repos/db/shard_read.go` | `sortedObjectList` / `sortDocIDsAndDists` | 分片侧调用点 |

## 参考

- [Weaviate 文档：排序](https://docs.weaviate.io/weaviate/manipulate-data/sort)：`sort` 参数与多键排序的官方说明。
- [Weaviate 源码：sorter 包](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/sorter)：`comparator.go`、`inverted_sorter.go`、`query_planner.go` 的实现。
- [字典序（Lexicographical order）](https://en.wikipedia.org/wiki/Lexicographic_order)：多键逐层比较的数学定义。

## 与主核 / AI 的关系

多属性排序是"同一语义、两条物理路径"的典型，对 AI 工程有三条启示。

其一，**快路的适用条件要显式判定，不能默认成立**。倒排排序只在首键可过滤且字节序保序时才对，规划器用成本与类型检查守住这条边界，不满足就静默回退。给 agent 的记忆检索设计排序加速时，同样要先写清"什么条件下这条快路才正确"，再谈性能——否则文本字段上的字节序排序会给出看似正常但语义错误的结果。

其二，**平手递归保留字典序，也保留可观测性**。`startNestedSort` 用嵌套子查询处理平手，把内存压在 limit 内，同时把嵌套深度写进慢查询日志。任何"为了性能改写排序语义"的优化，都应该像这里一样留一条可追查的日志，而不是悄悄换算法。

其三，**方向翻转看似简单，物理实现可能完全不同**。对象路径的 desc 只是比较器取反；倒排路径的 desc 却要换窗口探测策略。这提醒我们：同一个 API 参数在不同执行路径上可能有完全不同的代价曲线，调 RAG 重排参数（升序/降序、主次键顺序）时，不能只从语义上推断性能，要看实际走了哪条路。
