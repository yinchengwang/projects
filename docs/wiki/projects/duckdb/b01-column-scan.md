---
project: duckdb
feature: column-scan
title: 列段扫描与选择下推
page_type: feature
schema_version: 1
refs:
  - path: src/include/duckdb/storage/table/column_data.hpp
    symbols: [ColumnData, ScanVector, SelectVector, FilterVector, Append]
  - path: src/storage/table/column_data.cpp
    symbols: [ColumnData, ScanVector, SelectVector, FilterVector, BeginScanVectorInternal]
  - path: src/include/duckdb/storage/table/column_segment.hpp
    symbols: [ColumnSegment, Scan, Select, Filter, Skip]
---
## 一句话职责

`ColumnData` 管理一列的多个 `ColumnSegment`，把上层向量扫描请求切成段内片段，并把选择与过滤尽量压到扫描阶段。

## 机制是什么

列式存储的基本单位在这里是「列段（ColumnSegment）」而不是页或行。一张表的一列由 `ColumnData` 表示，内部是 `SegmentTree`；每个 `ColumnSegment` 覆盖一段行号区间，并绑定一个 `CompressionFunction`。`ColumnSegment` 的声明（`column_segment.hpp`）继承 `SegmentBase<ColumnSegment>` 与 `BlockPackable`，持有 `SegmentStatistics stats` 和 `GetBlockId()`，说明段既是扫描单位也是持久化/压缩单位。

`ColumnData` 的扫描入口有三层：`ScanVector`（顺序扫一段到结果向量）、`SelectVector`（按选择向量扫子集）、`FilterVector`（扫描时直接过滤）。三者都先调用 `BeginScanVectorInternal`，共享跨段推进逻辑。上层看到的仍是 `Vector`，但数据来自不同压缩段——压缩细节被封在 `ColumnSegment::Scan` 之后。

`scan_type` 参数（`ScanVectorType`）区分整向量扫描与部分扫描。头文件注释在压缩函数协议里明确：「Emitting a compressed vector (e.g. a constant vector) is only allowed if scan_type is SCAN_ENTIRE_VECTOR」——只有整向量扫描才允许直接输出压缩形态，部分扫描必须物化成普通向量，避免结果索引错位。

## 怎么实现的

`BeginScanVectorInternal`（`:200`）先断言 `state.current`，清空 `previous_states`；首次扫描时对当前段 `current.InitializeScan(state)` 并记录 `state.internal_index = state.current->GetRowStart()`；若 `internal_index < offset_in_column`，先 `current.Skip(state)` 跳过已消费部分。这解释了为什么扫描状态能跨多次调用续扫。

`ColumnData::ScanVector`（`:219`）在 `SCAN_FLAT_VECTOR` 模式下检查结果向量确实是 `FLAT_VECTOR`，随后循环：`scan_count = MinValue(remaining, current_start + current.count - offset_in_column)`，若 `force_fetch_row` 则走 `FetchScannedRows`，否则 `current.Scan(...)`；推进 `offset_in_column` 与 `remaining`。若还有剩余，`data.GetNextSegment(*state.current)` 取下一节点，把旧 `scan_state` 移入 `previous_states`，初始化新段并 `segment_checked = false`。`previous_states` 的存在是因为压缩段的扫描状态可能持有 buffer handle，不能在跨段时提前释放。

`SelectVector`（`:260`）注释说它要「rebase the selection vector to the start of a segment scan」，并且「this owns its data, as compression functions can retain the selection vector (e.g. by slicing the result)」。因此它新建 `SelectionVector rebased_sel` 用局部偏移调用段扫描，再把结果映射回全局位置。没有选中行的段不会扫描，只跳过（`segments without any selected rows are not scanned, so they must be skipped in the next scan`）。

`FilterVector`（`:328`）先断言当前段能容纳整个 `target_count`（「ColumnData::Filter should be able to fetch everything from one segment」），然后调用 `current.Filter(...)` 原地更新 `sel`/`sel_count`。`CheckZonemap`、`CheckSegmentStatistics`（`:480`、`:518`）在扫描前用统计信息淘汰段。

## 关键取舍

**源码事实：** `src/storage/table/column_data.cpp` 的 `ScanVector` 用 `scan_count = MinValue<idx_t>(remaining, current_start + current.count - state.offset_in_column)` 切段；`:232` 分支 `if (state.scan_options && state.scan_options->force_fetch_row)` 走 `FetchScannedRows`，否则 `current.Scan(...)`；`:263` 的注释说 SelectVector 的 rebased selection「owns its data, as compression functions can retain the selection vector (e.g. by slicing the result)」；`:332` 的 `FilterVector` 断言「ColumnData::Filter should be able to fetch everything from one segment」。

**架构推论：** 以段为扫描单元让压缩、统计、I/O 三件事对齐；跨段时用 `previous_states` 保存旧段扫描状态，而不是立即释放——这是为了兼容压缩函数可能持有 buffer handle 的现实。**选择向量重基**把「全局行号」与「段内行号」隔开，避免压缩结果切片后索引失效。

**架构推论：** `CheckZonemap` 在 `ScanVector` 之前淘汰不可能命中的段，把过滤前移到 I/O 之前；但 `force_fetch_row` 分支说明某些更新/删除场景仍必须逐行取数，向量化路径并非万能。

**而有一处主核明显更强：MVCC 与可见性的分层。** 主核 `src/txn/mvcc.c` 提供 `mvcc_snapshot` / `mvcc_visible`，扫描者只需按快照判断元组可见性；DuckDB 把这层放在 `ColumnData` 之上，列段本身不承担可见性——这本身是好的分层，但主核把「可见性判定」做成了可单独测试的纯函数，对 agent 实现事务语义更友好。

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

## 参考

- [DuckDB 源码：column_data.cpp](https://github.com/duckdb/duckdb/blob/main/src/storage/table/column_data.cpp)
- [DuckDB 源码：column_segment.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/storage/table/column_segment.hpp)
- [DuckDB 文档：存储格式](https://duckdb.org/docs/internals/storage)

## 与主核 / AI 的关系

主核 `engine/db/` 的扫描路径是「页 + slot」：`src/storage/heap_scan.c` 的 `heap_scan_next(s, rid, buf, bufsize, len_out)` 逐行从 `PageFrame` 取记录，缓冲池用 `pager_get`/`pager_unpin` 与 Clock 替换（`pager.c` 注释明确「逐出路径只可能挑 pin_count == 0 的帧」）。在批式执行路径上，`fill_batch_rowwise` 仍要把行逐条 `batch_add_row`；只有模态声明了 `AM_CAP_BATCH_SCAN | AM_CAP_BATCH_DECODE` 才走批路径。DuckDB 的 `ColumnData::ScanVector` 则原生以向量为单位，且一个 `SELECT col WHERE pred` 可在段内用 `FilterVector` 直接更新选择向量，**解码与过滤在同一遍完成**。

主核明显更强的部分在事务可见性：`src/txn/mvcc.c` 的 `mvcc_visible(snap, t, buf, len)` 与 `mvcc_snapshot` 给出了 PG 风格快照判定，DuckDB 的 `ColumnData` 这层并不做可见性判断（它由更高层的 `DataTable` 与事务上下文处理）。主核还有 `VACUUM FULL` 对应的 `vacuum_table` 与 `page_compact` 的碎片率 `page_fragmentation()`；DuckDB 依赖 checkpoint 重写列段，没有等价的在线页整理视图。PostgreSQL 有 `pg_locks`、`pg_stat_activity.wait_event_type` 这样的可观测面，主核也提供 `catalog_read_lock`/`catalog_write_lock` 与 `bt_lock`，但 DuckDB 的段级 `SegmentStatistics` 更偏向代价估算而非用户可查询视图。

对 agent 工程的启示有五条。其一，**扫描单位要匹配消费单位**：列存配向量、行存配批，别让中间层反复转换。其二，**过滤尽量贴近编码**：像 `compression_filter_t` 一样在解码前淘汰数据。其三，**跨段状态要可续传**：agent 长任务的分页读取必须保存游标而非重头扫。其四，**统计信息既服务优化也服务诊断**：zone map 命中率应可观测。其五，**事务可见性与物理扫描解耦**：主核的 MVCC 分层值得借鉴，别把可见性塞进存储编码。
