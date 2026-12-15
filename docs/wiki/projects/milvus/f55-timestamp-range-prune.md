---
project: milvus
feature: timestamp-range-prune
title: 时间戳索引与时间范围裁剪
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/segcore/TimestampIndex.h
    symbols: [TimestampIndex, kTimestampIndexSliceRows, get_active_range, build_with, set_length_meta, GenerateFakeSlices, BuildTimestampIndex, memory_size, get_max_timestamp]
  - path: internal/core/src/segcore/TimestampIndex.cpp
    symbols: [build_with, get_active_range, GenerateFakeSlices, BuildTimestampIndex, timestamp_barriers_, start_locs_, upper_bound]
  - path: internal/core/src/segcore/ChunkedSegmentSealedImpl.cpp
    symbols: [get_active_range, timestamp_index]
  - path: internal/core/src/segcore/storagev2translator/SystemIndexTranslator.cpp
    symbols: [TimestampIndex]
---

# 时间戳索引与时间范围裁剪

## 先讲个场景

时序集合里每行都带一个事件发生时间戳，用户查询时说「只看最近一小时的数据」。如果查询节点对封存段做全段扫描，把几百万行的时间戳逐行比一遍再过滤，时间过滤就退化成一次全表扫。Milvus 的做法是给封存段建一个轻量的时间戳索引：建索引时把行按时间戳单调切成若干片，每片记下边界；查询时按 `query_timestamp` 在边界数组里二分，直接定位「还没确定的那一片」，片之前的整段都可见、片之后的整段都不可见，只扫中间那一小片。

这页按 `TimestampIndex.h` / `TimestampIndex.cpp`、`ChunkedSegmentSealedImpl.cpp` 的真实代码，把这条「用时间戳索引裁出时间窗，只扫窗内片」的链路还原：先看分片怎么按最小时间戳贪心切出，再看 `get_active_range` 怎么用 `upper_bound` 定位起始片，最后看窗口宽窄怎样线性决定实际扫描行数。这里的「窗内待扫块」是 `get_active_range` 返回的未决区间，不是全段——这正是时间过滤能省扫描量的根因。

<figure class="wiki-viz" data-viz="milvus-tsindex-tree" data-kind="tree-ops" data-title="时间戳索引的区间下切路径：按时间二分定位、越界即停"></figure>

## 一句话职责

`TimestampIndex` 给封存段的行按时间戳建单调分片：每片存 `[start, end)` 行区间与时间戳边界；`get_active_range(query_timestamp)` 先处理「全可见 / 全不可见」两个快路径，否则在边界数组上 `upper_bound` 定位唯一未决片并返回其行区间，让查询只扫这一片而不是整段。

## 机制是什么

### 分片是「前缀最小时间戳」贪心切出来的

`GenerateFakeSlices(timestamps, size, min_slice_length)` 从后往前扫：维护到当前位置为止的后缀最小值 `min_values[i]`，再从前往后用 `value`（已见最大值）与 `min_values[i]` 比较——当 `value <= min_values[i]` 且当前片长度已达 `min_slice_length` 时切一片。这个切法保证每片内部的时间戳范围不与前后片交错，最终 `build_with` 会断言 `last_max_v <= *min_v`（前一片最大值不超过后一片最小值），从而整段的边界数组 `timestamp_barriers_` 是单调的。默认片长度下限 `kTimestampIndexSliceRows = 4096`，避免切出过碎的片。切片的语义不是「固定 4096 行一块」，而是「在不破坏单调性的前提下尽量攒够 4096 行」。

### 索引只存三个数组

`TimestampIndex` 的成员很紧凑：`lengths_`（每片行数）、`start_locs_`（numSlice+1 个行起点前缀和）、`timestamp_barriers_`（numSlice+1 个时间戳边界），外加 `size_`、`min_timestamp_`、`max_timestamp_`。`memory_size()` 按这三个数组的元素个数算占用。`build_with` 对每片用 `std::minmax_element` 取最小最大：把每片最小值压入 `timestamp_barriers_`，最后再压入最后一片的最大值；`timestamp_barriers_[0]` 是全段最小，`timestamp_barriers_.back()` 是全段最大。注意边界数组比片数多一个——多出来的末尾元素是最大时间戳，用于「查询时间 ≥ 最大就全可见」的快路径。

### 快路径先吃掉两种极端

`get_active_range` 先看 `query_timestamp >= max_timestamp_`：最常见的情形，直接返回 `{size_, size_}`——空区间表示「没有未决片，整段都可见」。再看 `query_timestamp < min_timestamp_`：返回 `{0, 0}`——整段都不可见。这两个分支不做二分，时间过滤里绝大多数行要么足够老（可见）、要么足够新（不可见），只有跨越边界的那一小片需要真正比较。这是「时间过滤先缩小数据面」的第一层：极端情况连片都不用定位。

### 二分只定位一个未决片

落在 `[min_timestamp_, max_timestamp_)` 之间时，`upper_bound(timestamp_barriers_.begin(), end, query_timestamp)` 找第一个大于查询时间的边界。`block_id = (iter - begin) - 1`，断言落在 `[0, lengths_.size())`，返回 `{start_locs_[block_id], start_locs_[block_id+1]}`。因为边界单调，`upper_bound` 一次对数定位就够；返回的区间就是「这一片里的时间戳跨越了查询时间，需要逐行比较」，片之前的全部可见、片之后的全部不可见。窗口越窄，落进未决片的行数越少——`collection-state` 图要表达的正是这点。

### 调用方把区间当扫描范围

`ChunkedSegmentSealedImpl.cpp` 里两处调用 `timestamp_index->get_active_range`：一处传 `collection_ttl` 做过期裁剪，一处传查询 `timestamp` 做可见性裁剪。拿到的 `[beg, end)` 直接限定后续扫描的行范围——不是拿来当「过滤位图」，而是当「扫描起点与终点」。这把时间过滤从 O(全段) 降到 O(未决片)，而索引本身只占三个数组的内存。

### 时间窗宽度与扫描量的关系

因为只有一片未决，扫描行数≈那一片的行数加上两侧被整片跳过的行数。片是按 4096 行下限贪心切出的，所以「按小时查」若落在一两片内，只扫几千行；「全时查」则 `query_timestamp >= max_timestamp_` 返回空未决区间，反而连一片都不扫——它读全段是因为要返回全部数据，不是因为过滤失败。时间窗越窄，未决片占比越小，这个关系接近线性：窗宽每增加一个片宽，最多多扫一片。

<figure class="wiki-viz" data-viz="milvus-tsindex-window" data-kind="collection-state" data-title="时间窗内待扫块的集合状态：窗内块多则少，窗越窄扫描越省"></figure>

## 数据结构长什么样

### 单调边界数组

`timestamp_barriers_` 长度是片数 + 1，`[i]` 是第 i 片的最小时间戳，最后一项是最后一片的最大时间戳。`build_with` 构造时断言它 `std::is_sorted`，这是 `upper_bound` 能用的前提。`start_locs_` 同样是片数 + 1，`[i]` 是第 i 片起始行号，`[i+1]` 是结束行号（不含）。两个数组下标一一对应：「第 i 片的行区间」配「第 i 片的时间边界」。

### 行前缀和的构造

`build_with` 从 `offset = 0` 开始，逐片累加 `lengths_[slice_id]` 写入 `prefix_sums`，最后 `Assert(offset == size)`。`lengths_` 来自 `GenerateFakeSlices`，其元素之和等于总行数，所以前缀和最后一项是 `size_`。这保证 `get_active_range` 返回的 `start_locs_[block_id+1]` 不会越界。

### 后向最小值数组

`GenerateFakeSlices` 内部用 `std::vector<int64_t> min_values(size)` 存后缀最小值：从 `size-1` 倒着扫，`value = min(value, timestamps[offset])`，`min_values[offset] = value`。再从前往后用 `value`（此刻是前缀最大值）比较 `min_values[i]`，决定何时切片。这段逻辑没有额外分配，两个数组都在栈/堆上局部变量里，构造成员后即释放。

### 内存占用

`memory_size()` 返回 `sizeof(*this) + lengths_.size()*sizeof(int64_t) + start_locs_.size()*sizeof(int64_t) + timestamp_barriers_.size()*sizeof(Timestamp)`。对百万行、约 244 片（每片 4096 行）的段，三个数组各约 245 项，total 几 KB——相对段数据本身可以忽略。这是「轻量索引」的量化依据：不是另建一棵 B 树，而是三个平行数组。

### 在段里的位置

`ChunkedSegmentSealedImpl` 持有 `timestamp_index` 指针，在加载时由 `BuildTimestampIndex(data, num_rows)` 构造。`SystemIndexTranslator.cpp` 把 `sizeof(TimestampIndex)` 算进系统索引的字节预算，说明它是随段一起加载的常驻结构，不是查询期临时构造。

### 前缀最小值的物理意义

`min_values[i]` 之所以能用来切片，是因为它回答了「从第 i 行往后，最早的事件发生在什么时候」。当扫描到第 i 行时，若此前见过的最大时间戳 `value` 已经不大于 `min_values[i]`，说明「前面所有行的时间戳都不晚于后面所有行」——这是在这里下刀且保证跨片单调的充要条件。如果条件不满足，就得继续把后面的行并进当前片，直到找到这个分界。这个判定把「切片」变成一次线性扫描，不需要排序也不需要额外内存。

### 三个数组的对应关系图示化

把 `lengths_ = [4096, 4096, 4096, 4096]`、`start_locs_ = [0, 4096, 8192, 12288, 16384]`、`timestamp_barriers_ = [1000, 2000, 3000, 4000, 5000]` 三行对齐看：第 i 片占行区间 `[start_locs_[i], start_locs_[i+1])`，其时间戳下界是 `timestamp_barriers_[i]`。`upper_bound` 落在边界 j 时，`block_id = j - 1`，取的是「下界 ≤ 查询时间、上界 > 查询时间」的那一片。三个数组长度只差一，却支撑起「O(log m) 定位 + O(1) 取区间」的完整查询——这就是三数组设计的紧凑之处。

### `memory_size()` 的可预测性

索引的内存占用能精确算出来：`sizeof(*this)` 加三个数组各自的元素数乘元素宽度。`lengths_` 与 `start_locs_` 存 `int64_t`，`timestamp_barriers_` 存 `Timestamp`（底层是整数类型）。因为切片数由行数与 `min_slice_length` 决定，最坏情况片数不超过 `size / min_slice_length + 1`——百万行也只产生数百片，索引占用在 KB 量级且可上界估计。这让加载器可以把 `sizeof(TimestampIndex)` 连同数组预算记进系统索引统计，而不用担心它随数据暴涨。

<figure class="wiki-viz" data-viz="milvus-tsindex-curve" data-kind="curve-plot" data-title="时间窗宽度与扫描行数关系曲线：窗宽线性决定扫描量"></figure>

## 怎么实现的

### 第一步：封存时采集时间戳列

段封存后，时间戳列以连续数组存在。加载路径调用 `BuildTimestampIndex(data, num_rows)` 把这块数据交给索引构造器；增长段不需要这个索引，因为它本身按追加顺序可判断可见性，时间戳索引服务于封存段的随机定位。

### 第二步：`GenerateFakeSlices` 切出单调片

算法倒着算后缀最小值数组：对每个 `i`，`min_values[i]` 是 `[i, size)` 的最小值。正着扫时维护 `value` 为 `[0, i]` 的最大值，当 `value <= min_values[i]` 时说明「到 i 为止见过的所有时间戳都不大于 i 之后的最小值」，可以在这里切一刀而不破坏跨片单调性。切片还要求当前片长度 ≥ `min_slice_length`（默认 4096），避免碎片。循环结束把最后一片长度压入结果。

### 第三步：`set_length_meta` 与 `build_with` 填三个数组

`set_length_meta(std::move(lengths))` 先把每片长度存进 `lengths_`。`build_with(timestamps, size)` 逐片用 `std::minmax_element` 取 `[min_v, max_v]`，断言 `last_max_v <= *min_v` 保证单调，把 `*min_v` 压入边界数组、`last_max_v` 更新为 `*max_v`；循环结束把最后一片的 `last_max_v` 再压一次作为末尾边界。三个成员 `size_`、`start_locs_`、`timestamp_barriers_` 一次性 `std::move` 进去。

### 第四步：快路径一——查询时间越过全段最大

`get_active_range` 第一个判断：`query_timestamp >= max_timestamp_` 返回 `{size_, size_}`。语义是「所有行的时间戳都 ≤ 查询时间，整段可见，没有需要逐行判断的未决片」。调用方拿到空区间就知道不必再做片内比较。这是最常见路径，注释直接标了 `most common case`。

### 第五步：快路径二——查询时间早于全段最小

`query_timestamp < min_timestamp_` 返回 `{0, 0}`。语义是「所有行都比查询时间新，整段不可见」。同样空区间，但含义相反。两个快路径都不触碰二分，代价是两次整数比较。

### 第六步：中间情形用 `upper_bound` 定位

边界数组单调，所以 `upper_bound` 找第一个 `> query_timestamp` 的边界。假设边界是 `[100, 200, 300, 400]`，查询 250：`upper_bound` 返回指向 300 的迭代器，位置 2，`block_id = 1`，返回第 1 片的行区间。第 0 片（边界 100–200）全部 ≤ 250 可见，第 2 片（边界 300–400）全部 > 250 不可见，只有第 1 片跨越 250 需要逐行看。这个定位是 O(log numSlice)。

### 第七步：越界断言守住不变量

`Assert(0 <= block_id && block_id < lengths_.size())` 保证 `upper_bound` 的结果落在合法片内；`build_with` 里的 `Assert(is_sorted(...))` 与 `Assert(offset == size)` 保证边界与前缀和自洽。这些断言在 debug 构建里把坏索引当场拦下，避免线上返回错误行区间。

### 第八步：调用方按区间扫而不是按位图过滤

`ChunkedSegmentSealedImpl` 拿到 `[beg, end)` 后把它当扫描范围：TTL 裁剪用 `get_active_range(collection_ttl)` 得到过期前的可见区间，可见性裁剪用 `get_active_range(timestamp)` 得到当前查询应扫的区间。这里的区间是「未决片」，不是「命中行集合」——片内仍需逐行比时间戳，但片外整段跳过。

### 第九步：窗口宽窄的代价模型

设片宽约 4096 行、总片数 m。查询时间落在第 k 片时，未决扫描量是 `lengths_[k]`（≤ 几 KB 行），两侧 `m-1` 片靠索引整片跳过。窗口从「1 片」扩大到「3 片」最多多扫两片；窗口覆盖全段时查询时间 ≥ 最大边界，走快路径返回空区间，扫描策略由查询本身决定。这就是「按小时查远快于全时查」的结构性原因——不是索引让全时查变慢，而是窄窗只付一片的逐行代价。

### 第十步：TTL 与可见性复用同一索引

`get_active_range` 不关心传进来的时间语义是「TTL 截止」还是「查询快照」，它只按时间戳数值定位。`ChunkedSegmentSealedImpl` 两处调用分别传 `collection_ttl` 与查询 `timestamp`，同一套二分服务两种裁剪。把时间语义留在调用方，让索引保持纯数值工具，这是它能被复用的原因。

## 一次操作里数据怎么变

看一个具体例子：某封存段有 4 片，每片 4096 行，共 16384 行；时间戳边界数组是 `[1000, 2000, 3000, 4000, 5000]`（最后一项是最大时间戳）。

**建索引**：`GenerateFakeSlices` 按后缀最小值贪心切出 4 个长度 4096 的片。`build_with` 逐片取 min/max，`timestamp_barriers_ = [1000, 2000, 3000, 4000, 5000]`，`start_locs_ = [0, 4096, 8192, 12288, 16384]`，`min_timestamp_ = 1000`，`max_timestamp_ = 5000`。

**查询 A（query=500）**：`500 < min_timestamp_(1000)`，返回 `{0,0}`——整段不可见，零行扫描。这是「查很早以前」的快路径。

**查询 B（query=5500）**：`5500 >= max_timestamp_(5000)`，返回 `{16384,16384}`——整段可见，没有未决片。若用户就是要全量数据，扫描量由返回行数决定，与索引无关。

**查询 C（query=2500）**：落在中间。`upper_bound([1000,2000,3000,4000,5000], 2500)` 指向 3000（下标 2），`block_id = 1`，返回 `{4096, 8192}`。第 0 片（1000–2000）整片可见、第 2/3 片整片不可见，只扫第 1 片的 4096 行逐行比时间戳。若查询窗口更窄、只跨半片，实际逐行比较仍是一片——片是索引的最小粒度，这是用少量内存换定位速度的代价。

**TTL 裁剪**：传 `collection_ttl = 1500`，`upper_bound` 指向 2000（下标 1），`block_id = 0`，返回 `{0, 4096}`——只有第 0 片未决，其余按 TTL 规则处理。同一索引、同样二分，语义由调用方注入。

**切分不是等宽**：若时间戳呈斜坡分布，`GenerateFakeSlices` 可能切出长短不一的片——只要跨片单调即可。上例的等宽只为讲清二分；真实片长由数据分布决定，`lengths_` 逐片记录真实长度，`start_locs_` 用前缀和吸收不等宽。

**片内乱序仍正确**：假设第 1 片的 4096 行时间戳在 `[2000, 3000)` 内乱序排列，查询 2500 仍然返回 `{4096, 8192}` 让调用方逐行比较。二分只依赖跨片单调，不要求片内有序——这是「不重排数据」换来的代价，片内必须用最朴素的逐行判断，不能偷懒用二分。

**边界相等时的归属**：若某片最小值恰好等于查询时间，`upper_bound`（严格大于）会越过这个边界，把它归入前一片——因为「时间戳 ≤ 查询时间」的那片已全可见。相等边界不会造成「两片都未决」或「都不未决」，二分的结果唯一确定。

**构造期的断言代价**：`build_with` 里 `Assert(last_max_v <= *min_v)` 要求输入行的时间戳整体近似单调。若封存段的行时间戳乱序到跨片交错，`GenerateFakeSlices` 会把整段并成一片，`get_active_range` 退化成「一次扫全片」——索引不报错，但失去裁剪收益。换言之，这个索引的加速效果依赖写入期时间戳大体递增（事件按时间到达），它不是任意乱序列上的通用索引。

## 关键取舍

**三数组代替树结构。** 用 `lengths_` / `start_locs_` / `timestamp_barriers_` 而不是 B+ 树。收益是内存几 KB、二分 cache 友好；代价是只支持「按单一时间戳定位一片」，不支持任意列的范围索引。

**单调切片而不是逐行排序。** 切片要求跨片时间戳单调，片内可以乱序。收益是建索引只扫一遍、不重排数据；代价是片内仍需逐行比较，不能二分到行级。

**两个快路径前置。** 全可见 / 全不可见在二分前就返回。收益是极端查询零二分；代价是两次比较永远存在——对中间查询多两次整数比较，可忽略。

**片长下限防碎片。** `min_slice_length = 4096` 避免切出只含几行的片。收益是边界数组不会膨胀；代价是窄窗若恰好落进大片，仍要扫满一片——这是粒度换内存的取舍。

**时间语义留给调用方。** `get_active_range` 只认数值，TTL 与快照查询共用。收益是索引纯净可复用；代价是「这一片为什么未决」由调用方解释，索引本身不知道。

**断言守住不变量。** `is_sorted` / `offset == size` / `block_id` 范围三处断言。收益是坏索引在构造或查询当场暴露；代价是 release 构建下这些检查可能消失，依赖构造期数据正确。

## 边界与常见误解

**误解一：时间戳索引把行按时间排序了。** 没有。`GenerateFakeSlices` 只切片、不重排片内行；`build_with` 断言的是跨片最大值 ≤ 下片最小值，片内时间戳可以任意顺序。

**误解二：`get_active_range` 返回的是命中行位图。** 不是。它返回的是「未决片的行区间」`[beg, end)`，片内仍需逐行比时间戳；片外整段靠索引跳过。

**误解三：片宽固定 4096 行。** 不对。`kTimestampIndexSliceRows = 4096` 只是切片下限；真实片长由 `GenerateFakeSlices` 的单调性条件决定，可以比 4096 大，也可以因数据边界更早切分。

**误解四：全时查询会触发全段逐行扫描因为索引失效。** 不是。`query_timestamp >= max_timestamp_` 直接返回 `{size_, size_}` 空未决区间——索引告诉你「整段都可见」，扫描量由你要返回多少行决定，不是过滤失败。

**误解五：`timestamp_barriers_` 长度等于片数。** 少算一个。它是片数 + 1：前 numSlice 项是各片最小值，最后一项是最后一片最大值，专门服务「全可见」快路径。

**误解六：增长段也有时间戳索引。** 没有。时间戳索引服务封存段；`ChunkedSegmentSealedImpl` 持有它，增长段靠追加顺序判断可见性，不需要这套二分结构。

**误解七：`upper_bound` 之后还要在片内二分。** 不要。片内时间戳不保证有序，`get_active_range` 只定位到片级；片内只能逐行比较，不能二分。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/core/src/segcore/TimestampIndex.h` | `TimestampIndex` / `kTimestampIndexSliceRows` / `get_active_range` | 三数组结构、片长下限与区间定位接口 |
| `internal/core/src/segcore/TimestampIndex.cpp` | `GenerateFakeSlices` / `build_with` / `upper_bound` | 贪心切片、边界数组构造与二分定位 |
| `internal/core/src/segcore/ChunkedSegmentSealedImpl.cpp` | `get_active_range` / `timestamp_index` | TTL 与可见性两处调用，把区间当扫描范围 |
| `internal/core/src/segcore/storagev2translator/SystemIndexTranslator.cpp` | `TimestampIndex` | 系统索引字节预算计入索引结构 |

## 参考

- [Milvus 源码：TimestampIndex.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/segcore/TimestampIndex.cpp)：贪心切片、单调边界构造与 `get_active_range` 二分。
- [Milvus 源码：ChunkedSegmentSealedImpl.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/segcore/ChunkedSegmentSealedImpl.cpp)：封存段如何把时间区间当扫描范围。
- [Milvus 文档：时间旅行（Time Travel）](https://milvus.io/docs/time-travel.md)：用户侧按时间戳查询的历史版本语义。

## 与主核 / AI 的关系

主核（`engine/db/`）要做时序过滤时，Milvus 的这页给出五条经验：

1. **时间过滤先缩面再逐行。** 用轻量索引把「全段扫描」缩到「单片未决」，是范围过滤的通用套路——任何单调数值列都能照此切片。
2. **单调切片不重排数据。** 只要求跨片单调、片内可乱序，建索引一遍扫完且不动原数据；适合追加写、不可变段。
3. **边界数组用 `upper_bound` 一次定位。** 单调边界 + 前缀和让定位是 O(log m)，结构只是三个平行数组，内存与 cache 都友好。
4. **极端情况走快路径。** 全可见 / 全不可见在二分前返回，让最常见查询付最少代价；触碰索引前先问「是不是根本不用定位」。
5. **原语保持语义中立。** `get_active_range` 只认时间戳数值，TTL 与快照查询都复用它；把业务语义留在调用方，索引才能小而通用。
