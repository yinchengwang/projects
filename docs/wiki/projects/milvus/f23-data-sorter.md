---
project: milvus
feature: data-sorter
title: 数据排序 DataSorter：写入期按主键排序
page_type: feature
schema_version: 2
refs:
  - path: internal/storage/data_sorter.go
    symbols: [DataSorter, getRowIDFieldData, Len, Less, Swap, swapValidData, swapFixedRows, moveFixedRow, nullableVectorRanks, newNullableVectorRanks, add, rankBefore, rankOfValid, getNullableVectorDataRanks, moveNullableVectorPhysicalIndex, swapCompactNullableFixedRows, moveSparseRow, swapCompactNullableSparseRows, invalidateNullableVectorMapping]
  - path: internal/storage/data_sorter_test.go
    symbols: [TestDataSorter, TestDataSorterNullableCompactVectors, TestDataSorterNullableCompactVectorsInterleavedRows, BenchmarkDataSorterNullableCompactVectorSort]
  - path: internal/storage/field_data.go
    symbols: [LogicalToPhysicalMapping, GetPhysicalOffset, GetValidCount, Build, Int64FieldData, FloatVectorFieldData, GetRow]
  - path: pkg/common/common.go
    symbols: [RowIDField, RowIDFieldName]
  - path: pkg/util/typeutil/schema.go
    symbols: [GetAllFieldSchemas]
---

# 数据排序 DataSorter：写入期按主键排序

## 先讲个场景

一批插入到达写入侧时，各行在内存里是按列存放的：`Int64FieldData` 里是一个 `[]int64`，`FloatVectorFieldData` 里是一段连续的 float，`StringFieldData` 里是 `[]string`。这些列的下标是"逻辑行号"，第 i 行的所有字段都藏在各自切片的下标 i。现在有个需求：让这批行按主键（内部 `row_id`）单调递增排列，好让后续的归并、查找能线性扫描而不是反复回跳。

难点不在"把主键列排个序"——`sort.Sort` 一行就能做到。难点在于**所有列必须同步重排**：主键列动了，向量列、文本列、标量列、有效性位图都得跟着动，否则第 i 行的主键换成别人的，其他列还留在原位，整行就错位了。更麻烦的是 nullable 向量：它的物理存储是紧凑的（空行不占字节），逻辑行号到物理槽位之间有一层映射，交换两行时这层映射也要跟着重建。

Milvus 的做法是把这一整套重排封装成一个 `DataSorter`，让它实现 Go 标准库的 `sort.Interface`。排序器只负责"比什么"（`Less`）和"换什么"（`Swap`），把算法交给 `sort.Sort`。这一页就按这条真实路径讲：比较为什么只沿 `row_id` 字段、`Swap` 如何跨全部字段同步搬动、定长与变长列各自的交换方式、nullable 紧凑向量为什么要靠一棵 Fenwick 树算物理槽位，以及一个容易被忽略的事实——这套排序器在仓里目前只有测试在调用。

## 一句话职责

把一个列式 `InsertData` 包装成 `sort.Interface`：用内部 `row_id` 字段比较大小，交换时同步重排全部字段的全部列，并对 nullable 紧凑向量重建逻辑到物理的映射。

## 机制是什么

### 比较只认内部 row_id，不认用户主键

`getRowIDFieldData` 从 `InsertData.Data` 里取 `common.RowIDField`（常数值 0，字段名 `RowIDFieldName`）这一列。`Less(i, j)` 把它断言成 `*Int64FieldData`，然后返回 `ids[i] < ids[j]`。注意这里比较的是**系统生成的 row_id**，不是用户在 schema 里声明的那个主键字段。用户主键可以是字符串、可以是复合语义，而 row_id 恒为 int64、单调递增分配，用它排序等于按写入顺序/内部序号排列，代价最低、语义最稳。

`Len()` 同样依赖这一列：取不到、类型不是 `*Int64FieldData`、或数据是 nil，都返回 0，让 `sort.Sort` 直接收工。`Less` 还做了完整的边界检查——`i`、`j` 越界时返回 true（"不必交换"），而不是 panic。这种"异常输入就跳过重排"的写法，让排序器在非标准数据上退化成保序而不是崩溃。

### 严格小于意味着不稳定

`Less` 用的是严格 `<`：两个 row_id 相等时返回 false。`sort.Sort` 本身是不稳定排序，相等元素谁先谁后没有保证。这一点必须说清楚：清单里"相等保持稳定、同主键行相对顺序不变"的说法在源码里**找不到依据**——代码里没有 `sort.Stable`，也没有任何 tie-break 字段。相等的 row_id 在排序后可能换位，也可能不换位，取决于 `sort.Sort` 内部的划分。真正被保证的是"最终 row_id 序列非降"，不是"相等行的原始顺序不变"。

### Swap 是一次跨字段的原子搬动

`Swap(i, j)` 是这套机制的核心。它先延迟初始化 `AllFields`——若为空就调 `typeutil.GetAllFieldSchemas(ds.InsertCodec.Schema.Schema)` 把 schema 里的全部字段枚举出来。然后遍历每个字段，从 `InsertData.Data[field.FieldID]` 取该列，按 `field.DataType` 分派到对应的搬运方式。没有这一列（字段在 schema 里存在但本批没写）就跳过。

关键在于"一次交换，整行同步"：所有列用的是同一对下标 i、j，所以交换完成后，第 i 行的每个字段都来自原来的第 j 行，第 j 行同理。行不会被拆散。这也是为什么排序器要看 schema ——它必须知道一共有哪些字段，才能把所有列都翻一遍。

### 定长、变长、紧凑三条搬运路径

不同数据类型的物理形态不同，交换方式分三类。标量（Bool/Int8/16/32/64/Float/Double/Timestamptz）和字符串、数组、JSON、Geometry 直接交换 `data[i]` 与 `data[j]`，同时用 `swapValidData` 交换有效性位图。定长向量（FloatVector/BinaryVector/Float16/BFloat16/Int8Vector）用 `swapFixedRows(data, i, j, rowWidth)`：一行占 `rowWidth` 个连续元素，循环 `idx := 0 .. rowWidth-1` 逐元素交换，其中 FloatVector 的 `rowWidth` 是 `dim`，BinaryVector 是 `dim/8`，Float16/BFloat16 是 `dim*2`，Int8Vector 是 `dim`。稀疏向量交换 `Contents` 里的 `[]byte` 切片。

最难的是 nullable 紧凑向量：物理数组里只放有效行，空行不占槽位。这一路走 `nullableVectorRanks` 与 `swapCompactNullableFixedRows`（稀疏向量走 `swapCompactNullableSparseRows`），先在 Fenwick 树上把逻辑行换成物理槽位，再搬数据。

<figure class="wiki-viz" data-viz="milvus-sorter-steps" data-kind="step-machine" data-title="批内排序推进：比较 row_id、交换整行、顺序写出"></figure>

## 数据结构长什么样

### DataSorter：只存四个字段的包装器

`DataSorter` 结构体有四个成员：`InsertCodec *InsertCodec`、`InsertData *InsertData`、`AllFields []*schemapb.FieldSchema`、`nullableVectorDataRanks map[int64]*nullableVectorRanks`。前两个是输入，`AllFields` 是延迟枚举的字段清单，最后那个是按 fieldID 缓存的 rank 树。它本身不持有数据副本——所有交换都原地发生在 `InsertData.Data` 的各列上。这让它很轻：排序过程的额外空间只有 `AllFields` 切片和每列一棵的 Fenwick 树。

### InsertData：以 fieldID 为键的列式地图

`InsertData.Data` 是 `map[int64]FieldData`，键是 fieldID，值是一个 `FieldData` 接口。每种字段类型对应一个具体结构：`Int64FieldData` 的 `Data` 是 `[]int64`，`FloatVectorFieldData` 的 `Data` 是扁平的 `[]float32`（一行 `Dim` 个），`SparseFloatVectorFieldData` 的 `Contents` 是 `[][]byte`。`Swap` 通过类型断言取出具体结构，再按类型决定搬运粒度。列式布局让"交换一行"变成"在每列各做一次局部交换"，而不是搬一个结构体数组。

### nullableVectorRanks：一棵 1-based 的 Fenwick 树

`nullableVectorRanks` 只有一个字段 `tree []int`，长度是 `len(validData)+1`。构造时 `newNullableVectorRanks` 遍历有效性位图，对每个有效行调 `add(i, 1)`。`add` 从 `logicalIdx+1` 开始按 `idx += idx & -idx` 向上累加，`rankBefore` 从 `logicalIdx` 开始按 `idx -= idx & -idx` 向下求和，`rankOfValid(logicalIdx)` 返回 `rankBefore(logicalIdx+1) - 1`——也就是该有效行之前有多少个有效行，正好是它在紧凑数组里的物理槽位下标。树让"逻辑行→物理槽位"的换算从线性扫描降到对数时间。

`getNullableVectorDataRanks` 按 fieldID 缓存这棵树；缓存命中的条件是 `len(ranks.tree) == len(validData)+1`。一旦有效性位图长度变了，缓存失效、重建。这保证排序过程中反复交换时不必每行重建树。

### LogicalToPhysicalMapping：被排序打散的映射

`LogicalToPhysicalMapping` 定义在 `field_data.go`，有 `validCount int` 与 `l2pMap map[int]int` 两个字段。`GetPhysicalOffset` 把逻辑行号翻译成物理偏移，映射为 nil 时表示恒等映射；`Build` 按有效性位图从 `startLogical` 起重建映射。nullable 向量在写入期靠它把紧凑字节放回逻辑行槽。`invalidateNullableVectorMapping` 在每次紧凑交换前把 `validCount` 归零、`l2pMap` 置 nil——因为排序会打乱原有的映射，留着旧值会指向错误的物理位置。这个失效动作是 `Swap` 与写入期编码之间的一处硬契约：排序动过顺序后，`DataCodec.Serialize` 阶段会重新 `Build` 映射，把紧凑字节放回正确的逻辑行槽；若沿用旧映射，读端 `GetRow(i)` 会拿到别的行的向量。

`Int64FieldData` 与 `FloatVectorFieldData` 这两个具体结构也值得对照：`Int64FieldData` 的 `GetRow(i)` 直接返回 `Data[i]`，定宽这一次索引就是全部成本；`FloatVectorFieldData.GetRow(i)` 在 nullable 时先查 `getNullableVectorPhysicalOffset`，再返回 `Data[physicalIdx*Dim:(physicalIdx+1)*Dim]`，多了一次映射和一次切片。正因为读端成本不同，`Swap` 才把定宽标量和紧凑向量分成两条路径——前者交换元素即可，后者必须同步维护映射。测试 `TestDataSorter_Len` 与 `TestDataSorter_Less` 还专门覆盖了空输入、非 Int64 行 id 列与越界下标，确认这些退化情形下 `Len()` 返回 0、`Less()` 返回 true，排序器不会崩。

<figure class="wiki-viz" data-viz="milvus-sorter-rank-tree" data-kind="tree-ops" data-title="Fenwick 树上的 rank 下切：从逻辑行号查物理槽位"></figure>

## 怎么实现的

### 第一步：包装输入，延迟枚举字段

构造 `DataSorter` 时只需塞进 `InsertCodec` 与 `InsertData`，`AllFields` 留空。第一次 `Swap` 时若 `AllFields == nil`，才调 `typeutil.GetAllFieldSchemas` 从 schema 里枚举全部字段。延迟的好处是：如果这批数据只有一行、`sort.Sort` 根本不会调用 `Swap`，就省掉这次枚举。

### 第二步：sort.Sort 驱动比较

`sort.Sort(dataSorter)` 反复调 `Len`、`Less`、`Swap`。`Less` 每次都从 `InsertData.Data` 重新取 row_id 列（不缓存），因此若排序期间有人改了这一列，比较结果会跟着变——不过正常流程里排序是独占的，不会发生这种并发改动。`Less` 的越界保护让异常下标退化成"不交换"，避免算法越界时 panic。

### 第三步：定长标量的一次交换

以 Int64 列为例，`Swap` 断言出 `*Int64FieldData`，取其 `Data []int64`，执行 `data[i], data[j] = data[j], data[i]`，再调 `swapValidData(fd.ValidData, i, j)` 把有效性位图同位交换。`swapValidData` 在位图为空时直接返回，非空时交换两个 bool。Bool、各整型、浮点与 Timestamptz 走同一模式，只是断言的类型不同。

### 第四步：字符串与复合类型的一次交换

String/VarChar 取 `*StringFieldData` 交换 `Data []string`；Array、JSON、Geometry 同样交换各自的切片或字节。这些字段的一行就是一个切片元素，交换元素等于交换整行内容，不必像定长向量那样按 `dim` 拆开。SparseFloatVector 交换 `Contents` 里的 `[]byte` 切片引用——切片本身不拷贝内容，只换指针，代价是常数级。

### 第五步：定长向量按 rowWidth 逐元素交换

`swapFixedRows(data, i, j, rowWidth)` 先处理 `i == j` 或 `rowWidth == 0` 的退化情况，然后循环 `rowWidth` 次，把 `data[i*rowWidth+idx]` 与 `data[j*rowWidth+idx]` 对调。FloatVector 传 `dim`，一行 128 维就是 128 次交换；BinaryVector 传 `dim/8`（位向量按字节存）；Float16/BFloat16 传 `dim*2`（每元素两字节）；Int8Vector 传 `dim`。`rowWidth` 是"一行占多少个元素"的统一抽象，把不同向量类型的差异收敛到一个参数。

### 第六步：nullable 向量先换 rank，再搬数据

`swapCompactNullableFixedRows(i, j)` 先调 `invalidateNullableVectorMapping` 作废旧映射，然后看两行的有效性：都为有效时，用 `ranks.rankOfValid(i)` 与 `ranks.rankOfValid(j)` 查出两个物理槽位，直接 `swapFixedRows` 这两个槽位的数据；一有效一无效时，调用 `moveNullableVectorPhysicalIndex`——它先在 Fenwick 树上给有效行 `add(-1)`、给无效行 `add(+1)`，用 `rankBefore(to)` 算出目标物理位，同时翻转 `validData`，再调 `moveFixedRow` 把数据从源物理位搬到目标物理位。`moveFixedRow` 先把源行拷到临时切片，再按 `from < to` 决定往哪边挪动区间，最后写入目标——避免覆盖中间数据。稀疏向量走 `swapCompactNullableSparseRows`，把 `moveFixedRow` 换成 `moveSparseRow`（搬 `[]byte` 引用）。

### 第七步：排序后的语义

`sort.Sort` 返回后，`InsertData.Data[0].(*Int64FieldData).Data` 已按 row_id 非降排列，其余字段列保持同行对齐。测试 `TestDataSorter` 用三行数据把最后一行挪到最前，逐个断言所有字段列都同步变化；`TestDataSorterNullableCompactVectorsInterleavedRows` 用 `[40,10,30,20,50]` 交错有效位，验证排序后 row_id 变成 `[10,20,30,40,50]`，而 nullable 向量的 `ValidData` 变成 `[false,false,true,true,true]`、`Data` 只存 `[30,40,50]` 三个有效值。这两个测试把"整行同步"和"紧凑映射重建"两件事钉死。尤其第二个测试：`GetRow(0)` 与 `GetRow(1)` 返回 nil（两个空行），`GetRow(2)` 才返回 `[30]`——说明排序后逻辑行号、有效性位图与紧凑数据三者重新对齐，而这份对齐是 `Swap` 里 `invalidateNullableVectorMapping` 加上编码期 `Build` 共同维护的。

### 第八步：调用点的真实状况

必须诚实指出：在仓内 Go 源码里，`DataSorter` 的调用点只出现在 `data_sorter_test.go`（含 `BenchmarkDataSorterNullableCompactVectorSort`），生产写路径里没有找到 `sort.Sort(dataSorter)`。也就是说，这套排序器目前是一个**已实现、有测试、但未接入主写入流的工具**，而不是"每次落盘前必然执行的一步"。清单里"落盘前按主键规整"描述的是它的设计意图，不是当前生产行为。写这页不能把意图当现状。

<figure class="wiki-viz" data-viz="milvus-sorter-cost-curve" data-kind="curve-plot" data-title="批量大小增大时的排序耗时：攒批的摊销示意"></figure>

## 一次操作里数据怎么变

看一个最小实例：集合有 row_id（fieldID 0）、Bool 标记（100）、VarChar 标题（101）、2 维 FloatVector（102）四列，写入 3 行，初始 row_id 为 `[30, 10, 20]`。

| 步 | 动作 | 数据形态 | 说明 |
|---|---|---|---|
| 0 | 包装输入 | `InsertData.Data` 四个键 | `AllFields` 仍为空 |
| 1 | `sort.Sort` 首次调 `Less(0,1)` | 比较 `30 < 10` → false | 沿 row_id 列取值，不碰其他列 |
| 2 | 首次 `Swap(0,1)` | 枚举 `AllFields` | `typeutil.GetAllFieldSchemas` 展开四字段 |
| 3 | row_id 列交换 | `[10, 30, 20]` | `Int64FieldData.Data` 就地交换 |
| 4 | Bool 列交换 | `swapValidData` 同步 | 有效性位图跟着 row_id 翻 |
| 5 | 标题列交换 | `[]string` 换元素 | 每行一个字符串，常数级 |
| 6 | 向量列交换 | `swapFixedRows(..., rowWidth=2)` | 一行 2 个 float，逐元素对调两行 |
| 7 | 后续比较与交换 | row_id → `[10, 20, 30]` | 所有列保持同行对齐 |
| 8 | 返回 | 整批有序 | `GetRow(i)` 取到第 i 行时各字段来自同一原始行 |

两个观察点。第一，第 3 到第 6 步是同一次 `Swap` 内部完成的——读者若只看 row_id 列，会觉得"只换了一列"，实际上四列全换了，这才没有把行拆散。第二，第 6 步的 `rowWidth=2` 来自 schema 的 `dim=2`，而不是切片总长；向量列在内存里是扁平的，必须靠 `dim` 才知道一行在哪里结束。若把 `rowWidth` 误当成切片总长，一次交换就会把整列来回翻转，得到的每行向量全是错行数据——这是实现这类列式重排时最典型的越界事故。

把实例换成带 nullable 向量的版本，就能看清"紧凑布局"这一步。测试 `TestDataSorterNullableCompactVectorsInterleavedRows` 里五行 row_id 是 `[40,10,30,20,50]`，FloatVector 的 `ValidData` 为 `[true,false,true,false,true]`，物理 `Data` 只存 3 个有效值 `[40,30,50]`（每值 1 维）。排序过程中每交换一次，`swapCompactNullableFixedRows` 都先让 `L2PMapping` 失效，再按两行的有效性决定是"交换两个物理槽位"还是"用 Fenwick 树把有效行的槽位搬到空行腾出的位置"。等 `sort.Sort` 返回，row_id 是 `[10,20,30,40,50]`，`ValidData` 变成 `[false,false,true,true,true]`，`Data` 变成 `[30,40,50]`。此时第 0、1 行是空行，`GetRow(0)`、`GetRow(1)` 返回 nil；第 2 行（row_id=30）的 `GetRow(2)` 先经映射查到物理槽位 0，再从 `Data[0:1]` 切出 `[30]`。每一步都对应 `data_sorter_test.go` 的断言，而不是凭空描述的理想行为。

再看 nullable 紧凑向量的例子。五行 row_id `[40,10,30,20,50]`，FloatVector 的 `ValidData` 为 `[T,F,T,F,T]`，物理 `Data` 只存三行有效值 `[40,30,50]`（各 1 维）。排序到 row_id `[10,20,30,40,50]` 后：`ValidData` 变成 `[F,F,T,T,T]`，`Data` 变成 `[30,40,50]`。第 1、2 行是空行，不占物理槽位；第 3 行（row_id 30）的逻辑下标 2 经 `LogicalToPhysicalMapping.GetPhysicalOffset(2)` 映射到物理槽位 0。`swapCompactNullableFixedRows` 在每次交换前 `invalidateNullableVectorMapping`，是因为一旦顺序被打乱，旧的 l2pMap 会指向错误槽位，必须作废后由编码路径重新 `Build`。

## 关键取舍

### 用 sort.Interface 而非手写排序算法

把"比什么"和"换什么"交给 `sort.Interface`，排序本身用标准库的 `sort.Sort`（不稳定、对数线性）。好处是代码短、算法经过充分验证；代价是拿不到稳定性保证，也不便插入排序特有的优化（比如已有序时提前退出）。清单里"相等保持稳定"的期待在这套实现里落空，若要稳定性必须换 `sort.Stable`——但那会改变对等值的处理成本。

### 按 row_id 排序而非用户主键

row_id 是 int64 且由系统分配，比较只是一次整数运算；用户主键可能是字符串，比较要逐字节。代价是排序结果只反映内部序号，不反映用户业务上的主键语义——它服务的是"让归并线性扫描"这类存储层目标，不是"让用户按业务主键查"。

### 紧凑存储 + Fenwick 树 vs 空行占位

nullable 向量不存空行，省空间，但每次交换都要在 Fenwick 树上做对数级换算，并作废重建 L2P 映射。若改成空行也占一个全零向量槽位，交换可以退化成普通的 `swapFixedRows`，代价是大量空行白占字节。Milvus 选了省空间那条路，把复杂度付在排序路径上。

### 延迟初始化 AllFields

字段清单在第一次 `Swap` 时才枚举。省掉单行数据的枚举开销，代价是 `Swap` 里要留一次 nil 判断——这是很轻的代价，换来"排序不发生时零成本"。

## 边界与常见误解

**误解一：以为相等 row_id 的相对顺序会保持。** `Less` 用严格 `<`，`sort.Sort` 不稳定，源码里没有 `sort.Stable`，相等行不保证稳定。

**误解二：以为排的是用户 schema 里的主键。** 排的是内部 `common.RowIDField`（值为 0、`RowIDFieldName` 为 `RowID`）这一 int64 列，与用户主键字段无关。

**误解三：以为生产写路径每次落盘前都会排序。** 仓内 `DataSorter` 的调用点只在 `data_sorter_test.go`，生产路径未接入；"落盘前规整"是设计意图而非现状。

**误解四：以为 `Swap` 只动 row_id 一列。** 它遍历 `typeutil.GetAllFieldSchemas` 的全部字段，每列都按同一对下标交换，缺列才跳过。

**误解五：以为向量列按单个 float 交换。** `swapFixedRows` 按 `rowWidth = dim`（或其字节倍数）逐元素交换，一行是一段连续块。

**误解六：以为 nullable 向量交换就是翻 `ValidData`。** 还要在 Fenwick 树上换算物理槽位、调 `moveFixedRow` 搬数据、并 `invalidateNullableVectorMapping` 作废旧映射。

**误解七：以为 `nullableVectorRanks` 缓存永远有效。** 缓存命中的条件是树长度等于 `len(validData)+1`，位图长度一变就重建。

**误解八：以为 `Len()` 总返回行数。** 取不到 row_id 列、类型不是 `*Int64FieldData`、或数据为 nil 时返回 0。

**误解九：以为 `Less` 越界会 panic。** 它显式检查 `i`、`j` 范围，越界返回 true 让 `sort.Sort` 跳过交换。

**误解十：以为 Fenwick 树的 `rankOfValid` 直接给物理下标。** 它返回 `rankBefore(logicalIdx+1) - 1`，即该有效行之前的有效行数，这个 counts 才是紧凑数组的槽位。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/storage/data_sorter.go` | `DataSorter` / `Len` / `Less` / `Swap` | `sort.Interface` 三件套与全字段同步交换 |
| `internal/storage/data_sorter.go` | `nullableVectorRanks` / `rankBefore` / `rankOfValid` | Fenwick 树把逻辑行换算成紧凑物理槽位 |
| `internal/storage/data_sorter.go` | `swapCompactNullableFixedRows` / `moveNullableVectorPhysicalIndex` | nullable 向量的 rank 搬运与映射作废 |
| `internal/storage/data_sorter_test.go` | `TestDataSorter` / `TestDataSorterNullableCompactVectorsInterleavedRows` | 整行同步与紧凑映射重建的验证 |
| `internal/storage/field_data.go` | `LogicalToPhysicalMapping` / `GetPhysicalOffset` / `Build` | 逻辑行到物理字节区的映射及其重建 |
| `pkg/common/common.go` | `RowIDField` / `RowIDFieldName` | 排序键的内部字段定义 |
| `pkg/util/typeutil/schema.go` | `GetAllFieldSchemas` | `Swap` 延迟枚举全部字段 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：`data_sorter.go`、`data_sorter_test.go`、`field_data.go` 的出处。
- [Go sort 包文档](https://pkg.go.dev/sort)：`sort.Interface` 契约、不稳定排序的语义与 `sort.Stable` 的差别。
- [Fenwick Tree 介绍](https://en.wikipedia.org/wiki/Fenwick_tree)：前缀和树的 `add` / 前缀查询原理，对应 `rankBefore` 的 `idx -= idx & -idx` 下切。

## 与主核 / AI 的关系

主核 `engine/index/` 的向量索引按主键组织行时用有序数组便于线性归并，Milvus 把"整行重排"做成 `sort.Interface` 包装器。对照这一页，六条工程启示：

1. **列式数据的重排必须是原子的。** 让 agent 实现"按某列排序"时，要求所有列按同一对下标同步交换，并写断言验证行没被拆散——只排一列是最常见的错位 bug。

2. **不稳定排序要显式声明。** `Less` 用严格 `<`、`sort.Sort` 不稳定；让 agent 描述排序语义时必须说清"是否保持等键顺序"，别把意图写成现状。

3. **区分设计意图与生产现状。** 这套排序器只在测试里被调用；让 agent 写文档时，先 grep 调用点再决定用"会执行"还是"已实现但未接入"。

4. **紧凑存储把复杂度挪到更新路径。** nullable 向量省字节，代价是交换要查 Fenwick 树；让 agent 在"省空间"与"改起来快"之间做选择时，把两边的成本都写出来。

5. **派生映射必须在数据变动时作废。** `invalidateNullableVectorMapping` 在每次紧凑交换前清掉 l2pMap；让 agent 维护缓存映射时，把"失效点"和"重建点"成对设计。

6. **用参数收敛类型差异。** `rowWidth` 把 FloatVector/BinaryVector/Float16/Int8Vector 的交换差异收成一个整数；让 agent 写通用搬运代码时，先找这种"一行占几个元素"的统一量。
