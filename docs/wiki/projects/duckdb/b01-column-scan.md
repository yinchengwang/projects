---
project: duckdb
feature: column-scan
title: 列段扫描与选择下推
page_type: feature
schema_version: 2
refs:
  - path: src/include/duckdb/storage/table/column_data.hpp
    symbols: [ColumnData, ScanVector, SelectVector, FilterVector, Append]
  - path: src/storage/table/column_data.cpp
    symbols: [ColumnData, ScanVector, SelectVector, FilterVector, BeginScanVectorInternal]
  - path: src/include/duckdb/storage/table/column_segment.hpp
    symbols: [ColumnSegment, Scan, Select, Filter, Skip]
---
<figure class="wiki-viz" data-viz="duckdb-b01-column-scan" data-kind="flow-chart" data-title="列段扫描与选择下推：ColumnData、ColumnSegment 与三种扫描入口"></figure>

## 一句话职责


`ColumnData` 管理一列的多个 `ColumnSegment`，把上层向量扫描请求切成段内片段，并把选择与过滤尽量压到扫描阶段。

把列式存储里一段段压缩的 ColumnSegment 解码成算子的向量：ColumnData 通过 SegmentTree 按行号定位段，ScanVector / SelectVector / FilterVector 三个入口共享 BeginScanVectorInternal 的跨段续扫逻辑，用段统计剪枝、用选择向量只扫选中的行、用 FilterVector 把过滤下推到解码阶段。

## 先讲个场景

`SELECT shipdate FROM lineitem` 要读六百万行的 `shipdate` 列。这一列在磁盘上不是一个六百万个日期的数组，而是被切成许多段，每段几千到几十万行，各自用最合适的压缩方式存储：有的段日期连续且等间距（可以用起点加编号表示）、有的段大量重复值（可以游程编码）、有的段取值范围很窄（可以位打包）、有的段就是一堆字符串（可能用字典或通用压缩）。每一段就是一个 `ColumnSegment`，旁边记着这段的最小日期、最大日期、是否有空值等统计信息。

扫描算子要做的不是「逐行读表」，而是按行号范围找到起始段、把这段解码进 2048 行的结果向量、段用完了就换下一段。如果中间某个 WHERE 条件下推到扫描，它能先看段统计信息直接跳过不可能命中的段；对选中的行，还能只解码用到的那部分。这一页讲的就是列段、扫描状态和三种扫描入口（顺序、按选择、过滤）怎样把压缩的物理存储变成算子看到的向量。

## 数据结构长什么样


### `SegmentTree` 与 `ColumnData`

`ColumnData`（`src/include/duckdb/storage/table/column_data.hpp`）代表表的一列，它持有 `SegmentTree *data`（`ColumnSegmentTree`，一棵按行号范围索引的树，叶子指向 `ColumnSegment`）。`ColumnData` 还维护该列的 `ColumnStats`、`ColumnCheckpointState` 等。按行号定位一个段就是在这棵树上做一次范围查找：`GetSegment(row_index)` 返回包含该行的叶子。

### `ColumnSegment`

`ColumnSegment`（`column_segment.hpp`）继承 `SegmentBase<ColumnSegment>` 与 `BlockPackable`。它的成员包括：`SegmentStatistics stats`（最小值、最大值、空值计数等）、`ColumnSegmentType type`（持久化的 TRANSIENT 还是常驻的）、`idx_t start`（起始行号）、`idx_t count`（行数）、`block_ptr_t block`（块指针）、`CompressionFunction *function`（压缩函数）。它提供 `InitializeScan(ColumnScanState &)`、`Scan(...)`、`Select(...)`、`Filter(...)`、`Skip(...)`、`GetBlockId()`。

### `ColumnScanState`

一次扫描的状态（`column_data.hpp`）：

- `SegmentNode<ColumnSegment> *current`：当前段节点。
- `idx_t offset_in_column`：从本列开头已消费的行数。
- `idx_t internal_index`：当前段内部的起始索引。
- `vector<unique_ptr<ColumnScanState>> previous_states`：之前已扫过段的扫描状态，保留到整次扫描结束。
- `column_scan_state`：压缩函数自定义的扫描上下文（`ColumnSegment::ColumnScanState` 的 `scan_state` 成员）。
- `bool segment_checked`、`bool initialized` 等标志。

### `ScanVectorType`

压缩函数的扫描协议里有一个 `ScanVectorType` 枚举：`SCAN_ENTIRE_VECTOR`（把整个结果向量填满）与 `SCAN_PARTIAL_VECTOR`（只填一部分）。头文件注释写明：只有整向量扫描才允许直接输出压缩形态的向量（例如常量向量），部分扫描必须物化为普通扁平向量。

### 段树里的节点与链接

每一列有一棵按行号范围组织的树。树的内部节点记录「我这个子树的第一个段是哪一段、共有多少行」，叶子则指向一个列段。这样，给定一个绝对行号（比如「从第 1 234 567 行开始读两千行」），只要从根往下比大小就能在树高之内找到包含该行的那个段；之后沿叶子的兄弟链往后走，就能依次到达下一段。树的节点本身很轻，只存指针、段首行号和行数，真正的元数据（统计、压缩函数、块位置）都在段对象上。因此跨段扫描时，「从当前段换到下一段」本质上是树上的一次后继查找，以及把当前段指针替换为下一段的指针。

### 压缩函数提供的函数指针组

每个段都绑定一份压缩函数描述，里面是一组函数指针，覆盖了它在整个生命周期里要回答的所有问题：初始化一个扫描述（把压缩块的索引、字典、位宽等读进扫描上下文）、顺序扫描一批行到结果向量、按选择向量取若干行、带有谓词地过滤、跳过若干行、以及压缩分析时的若干步骤。扫描循环与段代码之间唯一的接口就是这些指针。所以同一个扫描循环可以遇到游程段、位打包段、字典段、通用压缩段，而无需任何种类判断——差别只在于调到的那个函数指针指向了哪段实现。

## 机制是什么


列式存储的基本单位在这里是「列段（ColumnSegment）」而不是页或行。一张表的一列由 `ColumnData` 表示，内部是 `SegmentTree`；每个 `ColumnSegment` 覆盖一段行号区间，并绑定一个 `CompressionFunction`。`ColumnSegment` 的声明（`column_segment.hpp`）继承 `SegmentBase<ColumnSegment>` 与 `BlockPackable`，持有 `SegmentStatistics stats` 和 `GetBlockId()`，说明段既是扫描单位也是持久化/压缩单位。

`ColumnData` 的扫描入口有三层：`ScanVector`（顺序扫一段到结果向量）、`SelectVector`（按选择向量扫子集）、`FilterVector`（扫描时直接过滤）。三者都先调用 `BeginScanVectorInternal`，共享跨段推进逻辑。上层看到的仍是 `Vector`，但数据来自不同压缩段——压缩细节被封在 `ColumnSegment::Scan` 之后。

`scan_type` 参数（`ScanVectorType`）区分整向量扫描与部分扫描。头文件注释在压缩函数协议里明确：「Emitting a compressed vector (e.g. a constant vector) is only allowed if scan_type is SCAN_ENTIRE_VECTOR」——只有整向量扫描才允许直接输出压缩形态，部分扫描必须物化成普通向量，避免结果索引错位。

### 为什么列段是扫描与压缩的共同单位

列存里同一列相邻的行往往有相关性（时间戳递增、类别码重复、数值范围窄），把一列切成段之后，每一小段可以用最合适的编码：等差的用起点+步长、重复值多的用游程、窄范围数值用位打包、字符串用字典或 FSST。每一段都自带一套「怎么解码、怎么按选择取、怎么过滤」的函数指针组，于是扫描路径不必预先知道这一段用了什么压缩，只需按段调用同一个接口。这就是为什么压缩细节「被封在 `ColumnSegment::Scan` 之后」：扫描循环只知道段的行号范围与函数指针，不知道位打包或 RLE 的存在。

## 怎么实现的



`BeginScanVectorInternal`（`:200`）先断言 `state.current`，清空 `previous_states`；首次扫描时对当前段 `current.InitializeScan(state)` 并记录 `state.internal_index = state.current->GetRowStart()`；若 `internal_index < offset_in_column`，先 `current.Skip(state)` 跳过已消费部分。这解释了为什么扫描状态能跨多次调用续扫。

`ColumnData::ScanVector`（`:219`）在 `SCAN_FLAT_VECTOR` 模式下检查结果向量确实是 `FLAT_VECTOR`，随后循环：`scan_count = MinValue(remaining, current_start + current.count - offset_in_column)`，若 `force_fetch_row` 则走 `FetchScannedRows`，否则 `current.Scan(...)`；推进 `offset_in_column` 与 `remaining`。若还有剩余，`data.GetNextSegment(*state.current)` 取下一节点，把旧 `scan_state` 移入 `previous_states`，初始化新段并 `segment_checked = false`。`previous_states` 的存在是因为压缩段的扫描状态可能持有 buffer handle，不能在跨段时提前释放。

`SelectVector`（`:260`）注释说它要「rebase the selection vector to the start of a segment scan」，并且「this owns its data, as compression functions can retain the selection vector (e.g. by slicing the result)」。因此它新建 `SelectionVector rebased_sel` 用局部偏移调用段扫描，再把结果映射回全局位置。没有选中行的段不会扫描，只跳过（`segments without any selected rows are not scanned, so they must be skipped in the next scan`）。

`FilterVector`（`:328`）先断言当前段能容纳整个 `target_count`（「ColumnData::Filter should be able to fetch everything from one segment」），然后调用 `current.Filter(...)` 原地更新 `sel`/`sel_count`。`CheckZonemap`、`CheckSegmentStatistics`（`:480`、`:518`）在扫描前用统计信息淘汰段。

### `BeginScanVectorInternal` 与 `Skip`

`BeginScanVectorInternal(ColumnScanState &state)`：`D_ASSERT(state.current)`；清空 `state.previous_states`；若 `!state.initialized` 则对当前段 `current.InitializeScan(state)` 并把 `state.internal_index = state.current->GetRowStart()`，置已初始化；若 `state.internal_index < state.offset_in_column`（即上次已消费到本段中部），调用 `state.current->Skip(state)` 让压缩函数的扫描上下文跳到正确位置。这个函数是三个扫描入口共用的起点，它保证无论上一次扫到哪，下一次都能从上一次停下的位置继续。

### `SelectVector` 的 rebase

`ColumnData::SelectVector(state, result, sel, count)`：选择向量里的行号是相对于整列的全局行号，而段 `Select` 只认段内偏移。因此它新建一个 `SelectionVector rebased_sel`，把每个选择行号减去段起点得到局部下标，再以 `result_offset` 把段输出写到结果对应位置；注释特别说明 `rebased_sel` 必须自有数据，因为有些压缩函数的 `Select` 会切片保留这个选择向量（例如常量段直接引用选择向量而不复制）。没有选中行的段不被扫描，但要推进 `state.current` 跳过。

### 结果向量的形态与扫描模式

当扫描请求的是整个输出向量且段恰好能一次把它填满时，某些压缩函数可以直接把结果「以压缩形态」交出来：典型例子是整段都是同一个常量，输出一个常量向量就能省掉两千个元素的填充；又比如整段是一个等差序列，直接输出序列向量（起点加步长）即可。一旦请求的只是某个范围的一部分行，这种「零物化」的输出就不安全了——结果向量的索引必须与选择的位置一一对应，压缩形态里的序号含义与请求的行号不再一致，于是协议要求这时必须把结果物化成普通的扁平向量。这个区分由扫描模式的枚举表达，并由压缩函数在内部据此选择分支。

## 一次操作里数据怎么变



### 一次顺序扫描跨过两段

设某列有两段：段 A 覆盖行 0..9999（用 RLE 压缩），段 B 覆盖行 10000..19999（用位打包）。某次 `ScanVector` 从行 0 开始要 2048 行：

1. `BeginScanVectorInternal`：`state.current` 为段 A，首次扫描调 `current.InitializeScan(state)`，`internal_index = 0`；`offset_in_column = 0`，不小于 `internal_index`，不 Skip。
2. 循环：`scan_count = min(2048, 0 + 10000 - 0) = 2048`。调 `current.Scan(state, result, 2048)`：段 A 的 RLE 解码函数把游程展开填进结果向量的扁平数组。`offset_in_column = 2048`，`remaining = 0`，结束。此时结果向量 2048 个日期。
3. 下一次调用 `ScanVector` 要 2048 行：此时 `state.current` 仍指向段 A，`offset_in_column = 2048`。`BeginScanVectorInternal` 中 `internal_index (0) < offset_in_column (2048)` → 先 `Skip` 把段 A 的扫描上下文推进到 2048 处。然后 `scan_count = min(2048, 10000 - 2048) = 2048`，段 A 继续解码填充，`offset_in_column` 到 4096。
4. …连续调用若干次后 `offset_in_column` 到达 10000。此时 `scan_count = min(2048, 10000 - 10000) = 0`，循环判断当前段已耗尽：`data.GetNextSegment(*state.current)` 取到段 B，把段 A 的扫描状态移入 `previous_states`，对段 B `InitializeScan`，`segment_checked = false`，再进入循环。
5. 段 B 的解码函数把位打包的整数解出来，填满请求的剩余行数；结果向量最后 `size` 为本次实际扫描的行数。

### 选择下推后，同一批里只解码需要的行

假设过滤条件已经下推到扫描：`shipdate > '2026-01-01'`。段 A 的统计信息（最小日期与最大日期）若显示该段的最大日期早于这个阈值，则整段直接跳过，连解码都不做；若段的最小日期大于阈值，则整段全部通过，不需要逐行比较。只有统计信息无法判定的段才进入真正的过滤：压缩函数一边从压缩字节里解出这一行的日期，一边与阈值比较，把通过的行填进结果向量并记下它们的行号。段 A 通过了一千行，但它原有五千行——结果向量里只有这一千个日期，后面投影与聚合算子只处理这一千行。对于按选择向量选取的路径，选择向量里的绝对行号会先在每一段内减去段首行号变成本地偏移，再把段解出的值写到结果对应的位置；没被选中的段同样不经过解码。

### 扫描状态里每个数字怎样一步步推进

开始时已初始化标志为假，当前段为空，已消费行数为零。第一次调用进入 `BeginScanVectorInternal`：把之前段的扫描状态清空，用当前段初始化压缩函数的扫码上下文，把段内索引记成该段的首行号，然后比较这个首行号与已消费行数——两者相等，不必跳过。随后循环里，这一批要取的行数取「还差的行数」与「本段剩余行数」中较小的一个，调该段的扫描函数把这么多行解出来，接着把已消费行数增加相同的量、把还差的行数减去相同的量。如果本段正好用完而还要更多，就去树里取下一段，把旧段的扫码上下文原封不动放进先前状态列表，给新段建新上下文，再继续循环。等这一批填满或列已到末尾，状态就此停住：当前段指针、已消费行数、当前段内的扫码上下文全都被保留，下一次调用直接从这些值接着走，这就是跨批续扫的全部秘密。

## 边界与常见误解


1. **「一列就是一段连续存储」——不是。** 一列由 `SegmentTree` 管理多个独立压缩的 `ColumnSegment`，每段的行数、压缩方式、统计都可以不同。
2. **「扫描时先解压再过滤」——不一定。** `FilterVector` 让过滤条件下推到段解码过程中，同时解码与判断；统计信息还可以让整段在解码前就被排除。
3. **「段统计信息只是统计」——还用于优化。** `CheckZonemap`／`CheckSegmentStatistics` 在扫描前用 min/max/null 计数跳过不可能命中的段。
4. **「任何扫描都能直接输出常量向量」——只有整向量扫描可以。** 协议规定 `SCAN_ENTIRE_VECTOR` 才允许直接输出压缩形态，部分扫描必须物化，避免结果索引错位。
5. **「扫描状态在每批之间重新初始化」——不会。** 状态在多次 `ScanVector` 调用之间保持：`offset_in_column` 记住已消费的行，续扫时对当前段 `Skip` 到该处。
6. **「previous_states 是多余的历史记录」——不是。** 压缩段的扫描上下文可能持有 buffer handle，跨段时不能提前释放它，因此旧段的扫描状态要保留到整次扫描结束。

7. **「扫描的返回行数一定等于请求的行数」——不一定。** 当列数据在请求的范围之前就结束（例如表只有这么长）时，`ScanVector` 返回的行数会少于请求；调用方要根据结果向量的大小决定批是否结束。
8. **「行号是用来定位段的，行数则是段自己决定的」——两者都参与。** 用绝对行号在段树里找到起始段，再由「本段覆盖的行区间」与「还差多少行」共同决定这一次真正解码多少行；所以段的边界也是结果向量中批边界的自然切分点。

## 关键取舍


**源码事实：** `src/storage/table/column_data.cpp` 的 `ScanVector` 用 `scan_count = MinValue<idx_t>(remaining, current_start + current.count - state.offset_in_column)` 切段；`:232` 分支 `if (state.scan_options && state.scan_options->force_fetch_row)` 走 `FetchScannedRows`，否则 `current.Scan(...)`；`:263` 的注释说 SelectVector 的 rebased selection「owns its data, as compression functions can retain the selection vector (e.g. by slicing the result)」；`:332` 的 `FilterVector` 断言「ColumnData::Filter should be able to fetch everything from one segment」。

**架构推论：** 以段为扫描单元让压缩、统计、I/O 三件事对齐；跨段时用 `previous_states` 保存旧段扫描状态，而不是立即释放——这是为了兼容压缩函数可能持有 buffer handle 的现实。**选择向量重基**把「全局行号」与「段内行号」隔开，避免压缩结果切片后索引失效。

**架构推论：** `CheckZonemap` 在 `ScanVector` 之前淘汰不可能命中的段，把过滤前移到 I/O 之前；但 `force_fetch_row` 分支说明某些更新/删除场景仍必须逐行取数，向量化路径并非万能。

**而有一处主核明显更强：MVCC 与可见性的分层。** 主核 `src/txn/mvcc.c` 提供 `mvcc_snapshot` / `mvcc_visible`，扫描者只需按快照判断元组可见性；DuckDB 把这层放在 `ColumnData` 之上，列段本身不承担可见性——这本身是好的分层，但主核把「可见性判定」做成了可单独测试的纯函数，对 agent 实现事务语义更友好。

### 段大小的取舍：树高与压缩率

段越小，每段的统计越精确、找到一种匹配的压缩方式越容易、按选择跳过整段的机会越多；但段越多，`SegmentTree` 的树越高、每段的元数据（统计、函数指针、块位置）越多，扫描时跨段的切换也越频繁。反之段越大，压缩只能照顾全段的共性（例如一段里前半递增后半随机就只能退化为通用压缩），但元数据与树的开销小。DuckDB 在写入与 checkpoint 时按行数与压缩分析结果决定段的划分，扫描性能与压缩率就在这个划分粒度上折中。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/duckdb/storage/table/column_data.hpp` | `ColumnData` | 一列的段树与扫描入口 |
| `src/storage/table/column_data.cpp` | `BeginScanVectorInternal` | 跨段扫描状态初始化 |
| `src/storage/table/column_data.cpp` | `ScanVector` | 向量化段扫描 |
| `src/storage/table/column_data.cpp` | `SelectVector` | 选择向量子集扫描 |
| `src/storage/table/column_data.cpp` | `FilterVector` | 扫描期过滤 |
| `src/storage/table/column_data.cpp` | `CheckZonemap` | 段级统计淘汰 |
| `src/include/duckdb/storage/table/column_segment.hpp` | `ColumnSegment` | 压缩段单位 |

### 符号与文件对应

- `src/include/duckdb/storage/table/column_data.hpp` / `src/storage/table/column_data.cpp`：`ColumnData`、`ColumnScanState`、`BeginScanVectorInternal`、`ScanVector`、`SelectVector`、`FilterVector`、`CheckZonemap`、`CheckSegmentStatistics`。
- `src/include/duckdb/storage/table/column_segment.hpp` / `column_segment.cpp`：`ColumnSegment`、`ColumnSegmentType`、`SegmentBase`、`BlockPackable`。
- `src/include/duckdb/function/compression_function.hpp`：`CompressionFunction`、`compression_scan_vector_t`、`compression_select_t`、`compression_filter_t`、`ScanVectorType`。
- `src/include/duckdb/storage/table/segment_tree.hpp`：`SegmentTree`、`GetSegment`。
- `src/storage/table/row_group.cpp`：`RowGroup::Scan` 如何按列调用 `ColumnData::ScanVector`。

## 参考



- [DuckDB 源码：column_data.cpp](https://github.com/duckdb/duckdb/blob/main/src/storage/table/column_data.cpp)
- [DuckDB 源码：column_segment.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/storage/table/column_segment.hpp)
- [DuckDB 文档：存储格式](https://duckdb.org/docs/internals/storage)

- [DuckDB 文档：存储与压缩格式](https://duckdb.org/docs/internals/storage.html)
- [DuckDB 源码：column_data.cpp](https://github.com/duckdb/duckdb/blob/main/src/storage/table/column_data.cpp)
- [DuckDB 源码仓库](https://github.com/duckdb/duckdb)

- [DuckDB 文档：存储、行组与列段的内部说明](https://duckdb.org/docs/internals/storage.html)
- [DuckDB 源码：column_data.cpp](https://github.com/duckdb/duckdb/blob/main/src/storage/table/column_data.cpp)
- [DuckDB 源码仓库](https://github.com/duckdb/duckdb)

## 与主核 / AI 的关系

主核 `engine/db/` 的扫描路径是「页 + slot」：`src/storage/heap_scan.c` 的 `heap_scan_next(s, rid, buf, bufsize, len_out)` 逐行从 `PageFrame` 取记录，缓冲池用 `pager_get`/`pager_unpin` 与 Clock 替换（`pager.c` 注释明确「逐出路径只可能挑 pin_count == 0 的帧」）。在批式执行路径上，`fill_batch_rowwise` 仍要把行逐条 `batch_add_row`；只有模态声明了 `AM_CAP_BATCH_SCAN | AM_CAP_BATCH_DECODE` 才走批路径。DuckDB 的 `ColumnData::ScanVector` 则原生以向量为单位，且一个 `SELECT col WHERE pred` 可在段内用 `FilterVector` 直接更新选择向量，**解码与过滤在同一遍完成**。

主核明显更强的部分在事务可见性：`src/txn/mvcc.c` 的 `mvcc_visible(snap, t, buf, len)` 与 `mvcc_snapshot` 给出了 PG 风格快照判定，DuckDB 的 `ColumnData` 这层并不做可见性判断（它由更高层的 `DataTable` 与事务上下文处理）。主核还有 `VACUUM FULL` 对应的 `vacuum_table` 与 `page_compact` 的碎片率 `page_fragmentation()`；DuckDB 依赖 checkpoint 重写列段，没有等价的在线页整理视图。PostgreSQL 有 `pg_locks`、`pg_stat_activity.wait_event_type` 这样的可观测面，主核也提供 `catalog_read_lock`/`catalog_write_lock` 与 `bt_lock`，但 DuckDB 的段级 `SegmentStatistics` 更偏向代价估算而非用户可查询视图。

对 agent 工程的启示有五条。其一，**扫描单位要匹配消费单位**：列存配向量、行存配批，别让中间层反复转换。其二，**过滤尽量贴近编码**：像 `compression_filter_t` 一样在解码前淘汰数据。其三，**跨段状态要可续传**：agent 长任务的分页读取必须保存游标而非重头扫。其四，**统计信息既服务优化也服务诊断**：zone map 命中率应可观测。其五，**事务可见性与物理扫描解耦**：主核的 MVCC 分层值得借鉴，别把可见性塞进存储编码。
