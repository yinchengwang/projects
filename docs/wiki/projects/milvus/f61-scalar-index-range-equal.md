---
project: milvus
feature: scalar-index-range-equal
title: 标量索引：范围与等值查询的加速结构
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/index/scalar/sort/IndexStructure.h
    symbols: [IndexStructure]
  - path: internal/core/src/index/scalar/sort/SortedIndexBuilder.cpp
    symbols: [SortedIndexBuilder, MakeNumericOffsets, AppendStringPosting, MakeStringOffsets]
  - path: internal/core/src/index/scalar/sort/SortedIndexReader.h
    symbols: [SortedIndexReader, SortedStorageView, SortedIndexStorage, SortedReaderState, SortedIndex]
  - path: internal/core/src/index/scalar/sort/SortedIndexReader.cpp
    symbols: [SetEqual, ShouldSkip, equal_range, lower_bound, upper_bound, ApplyMembership]
  - path: internal/core/src/index/scalar/sort/SortedIndexFormat.h
    symbols: [kIndexData, kIndexLength, kIdxToOffsets, kValidBitset, kStringMagic]
  - path: internal/core/src/exec/expression/IndexPathSelection.h
    symbols: [DetermineExecPath, ExprExecPath, ExprIndexRequirement, ReaderMatches, RequiredReader]
---

# 标量索引：范围与等值查询的加速结构

## 先讲个场景

你对一个一亿行的集合查 `price BETWEEN 100 AND 200` 或 `city = 'Shanghai'`。没有索引时引擎只能把整列读进内存、逐行比较，一亿次比较换来几千行结果。标量索引要做的事，是把这列预先按值组织好，让查询只碰相关的那一小段：等值查一次定位就能取出所有匹配行，范围查从下界读到上界就停，全程不扫描无关行。

Milvus 的封存段标量索引家族很多（Sorted、Bitmap、Inverted、Marisa、FM、Ngram、RTree、Text、Hybrid 等），但承担"数值与字符串的等值/范围"主力的是 Sorted 索引：把有效行的值排序成一个数组，同时维护一张"排序位次 → 原始行号"的反向映射。这一页聚焦 Sorted 的真实结构——它是什么、怎么建、查询怎么在有序数组上定位、范围窗口怎么处理。Bitmap、Inverted 等家族在结尾做对照，倒排索引单独成页。

先厘清一处措辞偏差：图规划里写"从根按值下切到叶子得行位"，听起来像 B 树。**源码里的 Sorted 索引不是树**，而是一个按值排序的数组加二分查找——`std::lower_bound` / `std::upper_bound` / `std::equal_range` 做的正是"从区间中间下切、逐步收窄到目标位置"。本页把"下切"讲成二分查找的折半路径，这是源码里真实存在的动作。

<figure class="wiki-viz" data-viz="milvus-scalar-key-tree" data-kind="tree-ops" data-title="标量索引的键下切定位路径：在有序数组上折半收窄"></figure>

## 一句话职责

Sorted 标量索引把一列的非空行按值排序成 `IndexStructure<T>{a_, idx_}` 数组，配上 `idx_to_offsets` 反向映射与 `valid_bitset` 有效性位图；查询时 `SortedIndexReader` 用 `equal_range` 做等值、用 `lower_bound`/`upper_bound` 框住范围窗口，先由 `ShouldSkip` 按 min/max 整段跳过，再按位次取回命中行号。

## 机制是什么

### 索引家族的分工

`internal/core/src/index/scalar/README.md` 写明：这个目录实现封存段的标量索引家族，每族各有 `IArtifactBuilder`、Artifact、Loader、Reader 四件套，族间通过无状态 helper 与族内模板复用代码，**没有跨族的有状态 builder/reader 基类**。Sorted 用单个 `SortedIndexReader<T>`，数值的"排序数组 + 行位"布局与字符串的"字典 + posting list"布局各自封装在类型专属的 storage view 里；Bitmap 的 posting key 用 `owned_t<T>`，字符串查找用透明比较。

### Sorted 的两套物理布局

数值列存的是 `IndexStructure<T>`：一个值 `a_` 加一个 `int32_t idx_`（原始行坐标），比较运算符只看 `a_`。构建时把有效行按值 `std::sort`，于是数组按值升序，同值行相邻。字符串列不按整值排序重复项，而是建一张"唯一值字典 + 每个值一条 posting list（行坐标升序）"，再生成 `row → 字典下标` 的反向映射。两套布局对查询暴露同一组方法（`SetEqual` / `Range` / `Lookup` / `ApplyMembership`），调用方不必知道自己面对的是数值还是字符串。

### 反向映射是"行位"的关键

`idx_to_offsets` 是一张长度为总行数的 `int32_t` 数组：`MakeNumericOffsets` 遍历排序后的数组，把 `result[row] = i`，即"原始行 row 的值排在数组第 i 位"。无效行（null）保持 -1。查询在排序数组里定位到位次后，`Lookup(offset)` 与 `Gather(offsets)` 靠这张表把位次翻译回原始行号——这就是"等值查一次定位多行、范围查只读一段"得以成立的结构基础。构造期断言 `value_lookup` 为真时这张表必须覆盖每一行，否则查询会读到悬空位次。

### 有效性位图与 null 语义

`valid_bitset` 标记哪些行有效。`NotIn` 与不等值查询从它 clone 一份，再清掉命中行；`IsNull` / `IsNotNull` 由 `INullReader` 实现。`all_valid` 优化让非空列不分配全 1 位图。字符串 postings 里，null 行不产生 posting，因此嵌套索引在自己的元素域里天然"全有效"。构造期断言位图长度等于总行数，把布局不一致挡在打开索引时。

### 执行路径是元数据选出来的

`IndexPathSelection.h` 的 `DetermineExecPath` 是纯函数：它拿表达式侧的 `ExprIndexRequirement`（字段、值类型、reader 种类、JSON 路径等）与段的 `FieldIndexCapability` 元数据比对，**不 pin 数据、不 cast reader 对象、不靠异常探测支持**。匹配上就选 `ExprExecPath::ScalarIndex` 并返回一个 `IndexKey`，调用方拿这个 key 只创建一次 reader；匹配不上就退回 `RawData` 暴力扫描。`ReaderMatches` 按 `RequiredReader`（Predicate / PatternMatch / TextMatch / Spatial 等）查 `caps`，`caps.exact == false` 的候选族只有在表达式接受候选集时才可用，否则也得退回扫描。

### 查询热路径上的缓存

`BinaryRangeExpr.cpp` 在 `ScalarIndex` 路径上不会每行重新查索引：它把 `IScalarPredicateReader<ReaderType>` 的范围结果缓存成一张 `TargetBitmap`，有 offset 输入时走 `ProcessIndexChunksAndGatherByOffsets` + `GatherCachedResultByOffsets` 按偏移 gather，没有时走 `ProcessIndexChunks` 一次性出整段位图，并断言结果大小与批大小一致。f47 讲的是"过滤位图如何喂给向量搜索"，本页讲的是这张位图**在索引内部是怎么被算出来的**——两者是上下游，不是同一层。

### 与其他标量家族的边界

Sorted 负责有序定位；Bitmap 用位图与 posting 做成员判断；Inverted 借 Tantivy 做倒排词项查询（下一页展开）；Marisa/FM/Ngram 做前缀、正则与 n-gram 候选；RTree 做空间范围；Hybrid 在 `Build` 时按字段形状、嵌套状态、基数与配置选一个具体家族并把选择记进 Artifact。Sorted 不处理 TEXT（Bitmap 的字符串检查也不含 TEXT），不做模糊匹配，不维护多列联合索引——它的能力边界就是单列等值、成员与范围。

<figure class="wiki-viz" data-viz="milvus-scalar-layout" data-kind="struct-layout" data-title="Sorted 索引键值与行位的排布：排序数组、反向映射与有效性位图"></figure>

## 数据结构长什么样

### `IndexStructure<T>` 只有一个值和一个行坐标

它是 24 行的小结构：`T a_` 与 `int32_t idx_`，六个比较运算符全部只比 `a_`。这个"比较只看值"的约定是 `std::equal_range` / `lower_bound` 能直接在 `IndexStructure` 数组上查找的前提——把行坐标塞进比较会让同值行无法聚成一段。

### 持久化的段名与魔数

`SortedIndexFormat.h` 定义一组常量：`kIndexData`（`"index_data"`）、`kIndexLength`、`kNumRows`、`kValidBitset`、`kIdxToOffsets`、`kVersion`，字符串索引另有 `kStringVersion = 1` 与 `kStringMagic = 0x5354524E47534F52ULL`。Loader 读文件时按这些段名取数据，读到的字节数必须等于声明长度，提前 EOF 直接报错——格式校验在打开阶段完成，不会拖到查询时才发现文件坏了。

### 一个具体的数值排布

假设列值按行是 `[30, 10, 20, 10, null]`（行号 0..4）。构建时跳过 null 行 4，得到 `IndexStructure{(10,1), (10,3), (20,2), (30,0)}`，按值排序后就是这个顺序。`idx_to_offsets` 是 `[3, 0, 2, 1, -1]`：行 0 的值排在位次 3，行 1 排在位次 0，行 4 无值故 -1。`valid_bitset` 是 `[1,1,1,1,0]`。查 `= 10` 时 `equal_range` 命中位次 [0,2)，经反向表翻译回行 {1,3}；查 `[15,25]` 时 `lower_bound(15)` 得位次 2、`upper_bound(25)` 得位次 3，只读这一格，翻译成行 {2}。

### 字符串的字典与 posting

同样五行字符串 `["sh","bj","sh","bj",null]`：`postings` 是 `{"bj":[1,3], "sh":[0,2]}`，字典按下界序是 `["bj","sh"]`，`MakeStringOffsets` 给出 `row → 字典下标` 的 `[1,0,1,0,-1]`。查 `city='sh'` 先在字典里定位到下标 1，再取它的 posting `[0,2]` 得行号；字符串比较用透明比较（`std::less<>`），`std::string_view` 查询不必构造临时 `std::string`。

### 请求 reader 的懒加载

`SortedIndexReader` 持有一个 `std::once_flag` 与 `std::shared_ptr<const SortedIndexStorage<T>>`，第一次查询（或 `Prefetch`）时 `GetStorage()` 才调 `index_->PinStorage(op_ctx_)` 把存储 pin 住，之后所有查询复用同一份。索引本体可以是常驻 storage，也可以是 `CacheSlot` 里的缓存 cell——冷索引按需换入，热索引常驻内存。这份"索引对象与请求 reader 分离"的设计让一个索引版本被多个并发请求共享，而每个 reader 只管自己的 pin 生命周期。

### 类型专属的 storage view

`SortedStorageView<T>` 有两个实例化：算术类型走 `std::is_arithmetic_v<T>` 那个，字符串走 `std::string_view` 特化。数值 view 持有 `IndexStructure<T>*` 与 `OpenArgs`（还带堆/文件字节数用于记账），所有比较在 `T` 上直接做；字符串 view 持有 `shared_ptr<const SortedStringLayout>`，字典与 posting 的装载方式（堆向量还是打包 mmap）对查询签名不可见。`SortedIndexStorage<T>` 把 state 与 values 合在一个 cache cell 里，`CellByteSize()` 把两部分的堆与文件字节加总——这就是缓存层决定换入换出的依据。

### 能力声明与接口一致

`SortedIndexReader<T>::Caps()` 必须与 reader 真实继承的接口对齐：数值实例虽然通过 `PatternMatchReaderAdapter` 继承，但只有 `T = std::string_view` 特化才真正挂上 `IPatternMatchReader`，所以数值实例的 caps 不能声明 pattern match。README 专门强调这一点，`IndexPathSelection` 的 `ReaderMatches` 正是信这份声明来选 reader——声明与实际不一致会让计划期选中不具备该能力的 reader，在执行期才炸。

### 字符串布局的三种装载形态

`SortedStringLayout::FromHeap` 把唯一值向量与 posting 列表直接持有在堆上，构建期内存形态选它；`FromPackedHeap` 读一段打包字节；`FromPackedMmap` 则复用一个 `SortedMmapOwner` 的只读映射。`SortedMmapOwner` 析构时先 unmap 再 unlink 文件，且拷贝被禁用——映射与文件同生共死。三种形态共用 `UniqueCount`/`Value`/`Posting` 三个虚方法，让 reader 完全不知道数据来自堆还是 mmap。

## 怎么实现的

### 构建：一次性吃下完整输入

`SortedIndexBuilder<T>::Build(const ScalarBuildInput<T>& input) &&` 要求一次传入全部批。README 写明输入借用稳定的 typed batch，值与逻辑行对齐、包含 null 行，变长字符串的底层内存在 `Build` 返回前必须存活；builder 可以在同步调用内反复遍历输入，但 builder 与 Artifact 都不得保留借来的输入。构建期先累加 `total_values` / `valid_values`，逐行把有效值装进 `data_.emplace_back(value, coordinate)`，无效位在 `validity_` 上 reset。

### 数值路径：排序加反向表

装完数据后 `std::sort(data_.begin(), data_.end())` 按值升序排好，`MakeNumericOffsets` 再扫一遍生成 `idx_to_offsets`。这里有一道溢出门禁：数据条目数超过 `int32_t` 上限就抛 `DataTypeInvalid`，因为行坐标与位次都塞在 `int32_t` 里。`total_num_rows_ == 0` 时抛 `DataIsEmpty`，空输入不产索引。排序完成后把 data、validity、offsets 与行数交给 `SortedIndexArtifact<T>` 序列化。

### 字符串路径：字典加 posting

字符串 builder 用 `std::map<std::string, SortedStringPostingList, std::less<>> postings_` 累积。`AppendStringPosting` 先 `lower_bound` 找键，不存在就 `emplace_hint` 插入空 posting，再把行坐标 push 进去；posting 天然按行升序（因为输入按行顺序遍历）。最后 `MakeStringOffsets` 生成 `row → 字典下标`。字符串布局同样有 `int32_t` 条目上限检查。

### 等值：`equal_range` 一次圈出所有同值行

`SortedStorageView<T>::SetEqual(value)` 在有序数组上做 `std::equal_range(begin, end, IndexStructure<T>(value))`，得到一个 `[first, second)` 区间，逐项 `SetNumericRow(result, it->idx_, true)` 把对应行置位。`ClearEqual` 是反向操作，把区间内的行清掉——`NotEqual` 就是先 clone 有效性位图再 `ClearEqual`。同值行在排序数组里相邻，所以一次 `equal_range` 就覆盖全部匹配行，不需要全列扫描。

### 范围：两端二分框住窗口

`Range(lo, hi, lo_inc, hi_inc)` 先拒掉空索引、`hi < lo` 与空窗口，然后 `first = lo_inc ? lower_bound(lo) : upper_bound(lo)`、`last = hi_inc ? upper_bound(hi) : lower_bound(hi)`——开闭区间靠选 `lower_bound` 还是 `upper_bound` 表达。单值比较（`>`、`>=`、`<`、`<=`）走同一套逻辑的简化版，按 `CompareOp` 只动 `first` 或 `last` 一端。

### 大窗口反向扫：命中超过一半就补集

范围查询有个重要的代价反转：如果命中区间 `[first,last)` 超过总行数的一半，逐项置位反而比"从全有效位图里删掉区间外的行"更贵。源码的判断是 `if (value_lookup && last - first > count / 2)`：成立时 `result = validity.clone()`，再遍历 `[begin,first)` 与 `[last,end)` 把区间外的行清掉；否则才逐项把区间内置位。这是"读窗口"与"读补集"之间按命中宽度切换的取巧，范围越窄越省、越宽时也不退化。

### 整段跳过：`ShouldSkip`

`ShouldSkip(lower, upper, op)` 拿排序数组的首尾值（`data->a_` 与末尾的 `a_`）当 min/max：`<` 且 `upper <= min`、`<=` 且 `upper < min`、`>` 且 `lower >= max`、`>=` 且 `lower > max`、`=` 且区间与 [min,max] 不相交，都直接返回空位图——连二分都不做。这与 f47 的"空过滤集零距离计算"衔接：索引层先把不可能命中的段整段跳过，向量搜索连位图都不用看。

### 成员判断与反向取值

`In(n, values)` / `NotIn` 走 `ApplyMembership`，内部用 `SortedMembership` 把查询值排序后与有序值做有序归并，避免每个查询值各做一次二分。`Lookup(offset)` 先查 `value_lookup`，再从 `idx_to_offsets[row]` 拿到排序位次、从排序数组取值；`Gather(offsets)` 按同样方式批量取，回调里给的 `string_view` 只在同步回调期间有效。反向映射让"按行取值"与"按值找行"两个方向都只做一次跳转。

### 查询落地到执行算子

上层 `PhyBinaryRangeFilterExpr` 在 `ScalarIndex` 路径上把 reader 的范围结果缓存成 `TargetBitmap`，按是否有 offset 输入选择 `GatherCachedResultByOffsets` 或直接用整段位图。路径选择本身在 `DetermineExecPath` 里完成：它只比对元数据，选出的 `IndexKey` 被 `SegmentInterface::CreateIndexReader` 用来创建一个 reader，整个表达式节点复用它。这条链把"选哪列索引"与"怎么读索引"分成两个时刻，前者在计划期、后者在执行期。

## 一次操作里数据怎么变

看五行浮点列 `[30, 10, 20, 10, null]` 建 Sorted 索引再查 `[15, 25]`。

**构建**：builder 遍历五行，行 4 是 null 只在 `validity_` 上 reset，其余四行装成 `IndexStructure{(30,0),(10,1),(20,2),(10,3)}`。`std::sort` 后顺序变成 `(10,1),(10,3),(20,2),(30,0)`。`MakeNumericOffsets` 生成 `idx_to_offsets = [3,0,2,1,-1]`。Artifact 把排序数组、位图、反向表写进 `index_data` / `valid_bitset` / `idx_to_offsets` 段，头部带版本；Loader 打开时按段名读回并校验长度。

**查询准备**：`DetermineExecPath` 看到谓词是 `price BETWEEN 15 AND 25`、字段上有 predicate 能力的 Sorted 索引、值类型匹配，返回 `ScalarIndex` + `IndexKey`。执行器调 `CreateIndexReader` 拿到 `SortedIndexReader<double>`，第一次 `Range` 触发 `GetStorage()` pin 住 storage。

**整段跳过**：`ShouldSkip(15, 25, Equal)` 拿首值 10、末值 30，区间 [15,25] 与之相交，不放行跳过。若查 `[100,200]`，`lower=100 > max=30` 直接返回空位图，连二分都不做。

**二分定位**：`first = lower_bound(15)` 折半下切，落在位次 2（值 20）；`last = upper_bound(25)` 落在位次 3（值 30）。命中区间长度 `3 - 2 = 1`，远小于 `count/2`，走逐项置位：`SetNumericRow(result, data[2].idx_=2, true)`，得位图 `[0,0,1,0,0]`。

**翻译回行**：反向映射在这里其实已随位次取出（`idx_` 字段就是原始行号），`idx_to_offsets` 则服务于反向的 `Lookup`：查 `price` 在第 2 行的值，`idx_to_offsets[2]=2`，排序数组第 2 位是 20。两个方向都不扫列。

**宽窗口**：若查 `[0, 25]`，`first=0`、`last=3`，长度 3 > 5/2，`result = validity.clone()` 得 `[1,1,1,1,0]`，再把 `[last,end)` 的位次 3（行 0，值 30）清掉，得 `[0,1,1,1,0]`。读的是补集而不是窗口本身。

**等值**：查 `= 10`，`equal_range` 命中位次 [0,2)，逐项置位行 1 与行 3，得 `[0,1,0,1,0]`。若查 `!= 10`，先 clone 有效性位图 `[1,1,1,1,0]`，再 `ClearEqual` 清掉行 1、3，得 `[1,0,1,0,0]`。

**交给下游**：位图回到 `PhyBinaryRangeFilterExpr`，有 offset 输入时按 gather 取对应批的位，最终汇成过滤位图交给向量搜索——那一段在 f47 里讲过，这里不再展开。

<figure class="wiki-viz" data-viz="milvus-scalar-range-trace" data-kind="trace-path" data-title="范围查询在索引数组上的遍历轨迹：两端游标收拢只读一段"></figure>

再看一次宽窄对比，理解"范围宽度直接决定读多少"。查 `[15,25]` 时窗口是位次 [2,3) 只一格；查 `[0,25]` 时窗口变成 [0,3) 三格，超过 `count/2=2.5`，触发补集路径：`result = validity.clone()` 得 `[1,1,1,1,0]`，再从 `[last,end)` 的位次 3（行 0，值 30）清掉一位，得 `[0,1,1,1,0]`。两种查法结果位图不同，但都只做了一次二分定位加一次局部遍历——宽度影响的是"读窗口还是读补集"与遍历格数，而不是要扫的整列行数。

把等值查也放进同一实例：`= 10` 用 `equal_range` 命中位次 [0,2)，直接置位行 1、3；`In(n, values)` 查多个离散值时走 `ApplyMembership`，`SortedMembership` 先把查询值排序，再与有序值做有序归并，每个查询值不必各做一次二分——这是"批量点查"比"循环单点查"快的来源。`NotIn` 则从有效性位图 clone 后把命中行清掉，null 行从头到尾不参与。

最后看内存与文件的分工：Artifact 把排序数组写进 `index_data`、反向表写进 `idx_to_offsets`、有效性写进 `valid_bitset`，Loader 打开时按段名读回；若索引被放进缓存层，第一个请求 reader 的 `GetStorage()` 会 pin 住 cell，之后请求共享。冷索引首次查询慢在换入，热索引直接命中内存——这份快慢差不在算法里，而在 `PinStorage` 的缓存路径上。

## 关键取舍

**排序数组 vs 树。** Sorted 选择"排序数组 + 二分"而不是 B 树：构建一次排好，查询纯读、缓存友好；代价是插入/删除要重建整段索引，所以它只用于封存段（growing 段靠暴力或简易结构）。

**按值排序 vs 按行排序。** 数组按值排、`idx_` 记住原始行，换来"范围只读一段"；代价是必须额外维护 `idx_to_offsets` 做反向翻译，且在构造期断言它覆盖每一行。

**窗口置位 vs 补集清除。** 命中超过一半就改读补集，避免宽范围下逐项置位变贵；代价是两条代码路径都要维护，`value_lookup` 为假时不能使用补集路径。

**透明比较 vs 临时字符串。** 字符串字典用 `std::less<>` 与 `string_view`，查询不必构造临时 `std::string`；代价是 `Gather` 回调里的 `string_view` 生命周期受限，调用方不能缓存它。

**元数据选路 vs 异常探测。** `DetermineExecPath` 只读能力元数据，不 pin 数据、不 cast、不靠异常试支持；代价是能力声明必须与 reader 实际继承的接口一致，README 专门提醒 `Caps()` 要匹配真实继承（数值 reader 不暴露 `IPatternMatchReader`）。

## 边界与常见误解

- **误解一：Sorted 索引是一棵 B 树。** 不是。它是按值排序的数组加 `lower_bound`/`upper_bound`/`equal_range` 二分查找，"下切"指的是折半收窄，不是树节点跳转。
- **误解二：等值查要线性扫一遍列。** 不。`equal_range` 在有序数组上一次圈出同值区间，同值行相邻；只有区间内行才被置位。
- **误解三：null 行也进排序数组。** 不。null 行只在 `validity_` 上复位，`idx_to_offsets` 对应位置为 -1；`NotIn` 从有效性位图 clone 后清除，天然不会把 null 算进来。
- **误解四：范围越宽读得越多。** 不一定。命中超过 `count/2` 时改走补集路径，从有效性位图里删掉区间外的行——宽度接近全列时反而更便宜。
- **误解五：执行期每行都重新查索引。** 不。`BinaryRangeExpr` 把范围结果缓存成 `TargetBitmap`，有 offset 输入时按 gather 复用，只创建一次 reader。
- **误解六：有索引就一定走索引路径。** 不。`DetermineExecPath` 比对元数据，能力不符、类型不匹配、候选族不精确且表达式不接受候选时都退回 `RawData`。
- **误解七：Sorted 也能做模糊匹配。** 不。前缀/正则/n-gram 归 Marisa、FM、Ngram；Bitmap 的字符串检查不含 TEXT；Sorted 只做等值、成员、范围与字符串的模式匹配适配（且仅字符串实例化暴露）。
- **误解八：字符串索引把重复值存多份字典项。** 不。`postings` 按唯一值建键，每个键挂一条 posting list；`MakeStringOffsets` 生成 `row → 字典下标`，重复值只占一个字典项。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/core/src/index/scalar/sort/IndexStructure.h` | `IndexStructure` | 值 + 原始行坐标的比较结构 |
| `internal/core/src/index/scalar/sort/SortedIndexBuilder.cpp` | `MakeNumericOffsets` / `AppendStringPosting` | 排序数组反向表与字符串字典 posting |
| `internal/core/src/index/scalar/sort/SortedIndexReader.h` | `SortedIndexReader` / `SortedStorageView` | 类型专属存储视图与请求 reader |
| `internal/core/src/index/scalar/sort/SortedIndexReader.cpp` | `SetEqual` / `Range` / `ShouldSkip` | 二分定位、窗口/补集切换与整段跳过 |
| `internal/core/src/index/scalar/sort/SortedIndexFormat.h` | `kIdxToOffsets` / `kStringMagic` | 持久化段名与字符串格式魔数 |
| `internal/core/src/exec/expression/IndexPathSelection.h` | `DetermineExecPath` / `ExprExecPath` | 元数据选路与索引/扫描分叉 |

## 参考

- [Milvus 源码：SortedIndexBuilder.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/index/scalar/sort/SortedIndexBuilder.cpp)：排序、反向表与字符串 posting 的构建过程。
- [Milvus 源码：SortedIndexReader.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/index/scalar/sort/SortedIndexReader.cpp)：二分定位、范围窗口与整段跳过的查询实现。
- [Milvus 文档：标量索引](https://milvus.io/docs/scalar-index.md)：用户侧可用的标量索引类型说明。

## 与主核 / AI 的关系

主核（`engine/db/`）的 B-tree 索引与这里的 Sorted 索引给出两条不同路线：

1. **排序数组 + 二分 vs 平衡树。** Milvus 面向只读封存段，一次排序后查询全靠二分，构建便宜、读缓存友好；主核 B-tree 支持原地插入删除，代价是节点分裂与随机写。选型差异来自"段不可变"这个前提。
2. **反向映射统一两个方向。** `idx_to_offsets` 把"按值找行"与"按行取值"都压成一次跳转，对应主核索引项里的 TID 与堆元组定位。
3. **按命中宽度切换读法。** 窗口超过一半读补集，类似主核 planner 在小结果与大结果间选择 index scan 还是 seq scan。
4. **元数据选路不做异常探测。** `DetermineExecPath` 只读能力声明，对应主核 planner 看 catalog 统计而非实际执行试探。
5. **能力声明与实际接口要一致。** README 反复提醒 `Caps()` 必须匹配 reader 真实继承，否则计划期选错路径——这是任何"声明式能力 + 动态派发"系统都要守的契约。
