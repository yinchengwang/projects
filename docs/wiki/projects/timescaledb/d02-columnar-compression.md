---
project: timescaledb
feature: columnar-compression
title: 按 segmentby 切批的列式压缩
page_type: feature
schema_version: 1
refs:
  - path: tsl/src/compression/compression.h
    symbols: [Compressor, RowCompressor, COMPRESSION_ALGORITHM_ARRAY, COMPRESSION_ALGORITHM_DICTIONARY, COMPRESSION_ALGORITHM_GORILLA, COMPRESSION_ALGORITHM_DELTADELTA, COMPRESSION_ALGORITHM_BOOL, COMPRESSION_ALGORITHM_UUID, COMPRESSION_ALGORITHM_AIC, MAX_SEGMENTBY_CANDIDATES]
  - path: tsl/src/compression/compression.c
    symbols: [row_compressor_process_ordered_slot, row_compressor_new_row_is_in_new_group, row_compressor_append_ordered_slot, row_compressor_flush, compress_chunk, decompress_chunk, analyze_and_get_segmentby, segment_info_datum_is_in_group]
  - path: tsl/src/compression/algorithms/simple8b_rle_bitmap.h
    symbols: [simple8brle_rledata_value, simple8brle_bitmap_decompress]
  - path: tsl/src/compression/algorithms/aic/aic_analyze.c
    symbols: [aic_decide, aic_pfor_search, aic_dict_probe]
---
## 一句话职责

把 chunk 的行存数据按 `segmentby` 分组、按 `orderby` 排序，切成固定行数的批，每列选一个压缩算法把一整批值编码成一条压缩记录，并同时产出可用于跳过的批级元信息。

## 机制是什么

TimescaleDB 的压缩不是「把页压一下」，而是**把行存改成列存**：压缩后的 chunk 仍是 PG 表，但每一行对应原来的一批（默认 1000 行）数据，每列一个压缩后的值。这样做的收益是相邻值相似度高（时序数据的天然性质），代价是**点查要解压整批**。

`tsl/src/compression/README.md` 把算法 API 定义得很清楚：每个算法分两部分，压缩器（`<algorithm>_compressor_alloc` / `_append_null` / `_append_value` / `_finish`）和解压迭代器（`_decompression_iterator_from_datum_forward` / `_reverse`）。迭代器只有一个 `try_next` 返回 `DecompressResult`（值 / null / done），**只有前向与后向，没有随机访问**。这个限制是刻意的：列式压缩块是变长位流，「跳到第 N 行」做不到，只能顺序解。

`CompressionAlgorithmDefinition` 把前后向迭代器加 send/recv 组成函数指针表，`compression.c` 里的 `definitions` 数组为每个算法注册一条。算法枚举是稳定的整数常量，`compression.h` 里有一串 `StaticAssertStmt(COMPRESSION_ALGORITHM_GORILLA == 3, "algorithm index has changed")` 把它钉死——**算法编号是磁盘格式的一部分，动了就是数据不兼容**。清单是：`ARRAY`(1)、`DICTIONARY`(2)、`GORILLA`(3)、`DELTADELTA`(4)、`BOOL`(5)、`NULL`(6)、`UUID`(7)、`AIC`(8)，`_END_COMPRESSION_ALGORITHMS == 9`。`_MAX_NUM_COMPRESSION_ALGORITHMS` 是 128，给未来留位。

README 对每个算法的适用面有一句说明：

- `DeltaDelta`：取相邻整数的差分之差分，zigzag 编码后交给 `simple8b_rle`，「optimal for fixed rate-of-change」；
- `Gorilla`：Facebook Gorilla 的浮点 XOR 编码；
- `Dictionary`：一张唯一值表 + `simple8b_rle` 压缩的下标序列，「only be a space improvement if the data set is of relatively low cardinality」；
- `Array`：不压缩，只排列，「It is the compression mechanism used when no other compression mechanism works」；
- `Bool`：只用 `simple8b_rle` 存布尔，解压到 bitmap，且**和其他算法不同，它把最后一个非空值当作 null 的占位**，目的是「to make vectorization easier」；
- `UUID`：针对 UUIDv7，时间戳部分用 delta-delta，其余部分原样，并会按基数决定是否改存字典。

`simple8b_rle` 是共用底座：README 说它「compresses a series of uint64 values」，「packing the values into the least amount of bits necessary」，重复值走游程，并且是**header-only**——「Note that this is a header-only implementation as performance is paramount here as it is used as a primitive in all the other compression algorithms」。

`AIC` 是最新的一支，`aic_analyze.c` 里是一套「先算代价再决定用哪种」的分析器：`aic_dict_cap` 用「DICT 记录大小的下界」反解出「最多多少个字典键还能赢过当前最优」，`aic_dict_probe` 用它去探真实代价，`aic_pfor_search` 搜位宽（bit-width），`aic_decide` 做最终裁决。这套「先算上界、再探精确值」的思路与 DuckDB 的压缩候选三步打分同源。

## 怎么实现的

**切批是核心循环。** `row_compressor_process_ordered_slot` 是主入口，它的注释逻辑写成了代码：

```c
bool changed_groups = row_compressor_new_row_is_in_new_group(row_compressor, slot);
bool compressed_row_is_full = row_compressor_is_full(row_compressor, slot);
if (compressed_row_is_full || changed_groups)
{
    if (row_compressor->rows_compressed_into_current_value > 0)
        row_compressor_flush(row_compressor, writer, changed_groups);
    if (changed_groups)
        row_compressor_update_group(row_compressor, slot);
}
row_compressor_append_row(row_compressor, slot);
```

三件事：**判断是否换组**、**判断批是否满**、**按需 flush**。`rows_compressed_into_current_value > 0` 这个守卫避免在空批上 flush。

「是否换组」由 `row_compressor_new_row_is_in_new_group` 判定：遍历所有输入列，只看 `column->segment_info != NULL` 的列（即 `segmentby` 列），对每列调 `segment_info_datum_is_in_group`。后者是 NULL 感知的等值比较：

```c
if (segment_info->is_null != is_null) return false;   /* 一空一非空 → 新组 */
if (segment_info->is_null) return true;               /* 都空 → 同组 */
/* 都非空，走 eq 函数指针 */
```

这个「NULL 等于 NULL」的语义很重要：如果按 SQL 的三值逻辑，两个 NULL 不相等，那么每个 NULL 都会开新批，批会碎成一行一批、压缩完全失效。

`row_compressor_update_group` 用 `segment_info_update` 记录当前组的键值（`datumCopy` 深拷，NULL 时 `val = 0`），并 `Assert(column->compressor == NULL)` 保证「同一个列不能既是 segmentby 又是被压缩的」。

**`row_compressor_flush` 干四件事**：

1. `row_compressor_build_tuple` 把每列的压缩结果拼成一个元组；
2. **写 cagg 失效**：如果 `row_compressor->invalidation.hypertable_id != 0`，从批级 min/max 元信息里取时间列上下界，换算成内部 int64 后调 `continuous_agg_invalidate_range`。注释解释了一条细节：如果时间列没有 min/max 稀疏索引（说明它被配成了 `segmentby`），那么整批共享同一个值，`min = max = compressed_values[compressed_col]`，并用 `Ensure` 断言「cagg invalidation column has no minmax builder and is not segmentby」；
3. 重置元信息构建器（`builder->reset(...)`）；
4. 累加计数（`rowcnt_pre_compression`、`num_compressed_rows`），`MemoryContextSwitchTo` 回原上下文并 `MemoryContextReset(per_row_ctx)`。

**批级元信息**是压缩的另一半价值。`tsl/src/compression/` 下有 `batch_metadata_builder_minmax.c`、`batch_metadata_builder_bloom1.c`、`batch_metadata_builder_firstlast.c`——每个压缩行存的不只是压缩数据，还有「这一批的最小值 / 最大值 / 一个 bloom1 稀疏索引 / 首尾值」。扫描时先看元信息，能跳过的批直接不解压。这是列存系统「zone map」的标准做法，TimescaleDB 把它做成可插拔的 builder 列表。

**压缩入口 `compress_chunk(in_table, out_table, insert_options)`** 的注释把锁的取舍写明：

> We want to prevent other compressors from compressing this table, and we want to prevent INSERTs or UPDATEs which could mess up our compression. We may as well allow readers to keep reading the uncompressed data while we are compressing, so we only take an ExclusiveLock instead of AccessExclusive.

也就是**允许并发读、拒绝并发写**。这样长耗时的压缩不会阻塞查询，但也不会被中途插入搞乱。

排序路径有两条，按是否有匹配索引分派：有可用索引时走 `IndexScan`（省掉排序）；否则 `compress_chunk_sort_relation` + `tuplesort`。注释还通过 `ts_guc_debug_compression_path_info` 控制日志级别，说明这两条路径的行为差异是会被用户感知的。

压缩完成后源数据怎么处理由 `ts_guc_compress_truncate_behaviour` 决定：`COMPRESS_TRUNCATE_ONLY` 直接 `truncate_relation`（注释「Truncate the relation WITHOUT applying triggers. This is the main difference with ExecuteTruncate. Triggers aren't applied because the data remains, just in compressed form. Also don't restart sequences.」）；`COMPRESS_TRUNCATE_OR_DELETE` 则用 `ConditionalLockRelation(..., AccessExclusiveLock)` 循环重试，拿不到锁就退化成删行——**用可降级的锁策略换取不阻塞**。`ts_guc_enable_delete_after_compression` 已被标成 `ERRCODE_WARNING_DEPRECATED_FEATURE`。

`decompress_chunk` 是反向路径：`row_decompressor_init_batch` 初始化、`decompress_row` / `decompress_batch` 逐行或逐批还原，`row_decompressor_decompress_row_to_tablesort` 还能直接往 tuplesort 里灌（供重压缩用）。

`analyze_and_get_segmentby` 是「自动选 segmentby」的实现。README 把三条判据写成了一节：选「重要」的列（按它在索引里的位置，靠前更重要）、选「每个值有很多行」的列（不是维度列，且 `stadistinct > 1` 或有序列/identity）、多个候选时选分布最均匀的。`MAX_SEGMENTBY_CANDIDATES` 是 10、`MAX_SEGMENTBY_DISTINCT` 是 20，把分析成本钉死在常数。

## 关键取舍

**源码事实：** `tsl/src/compression/README.md` 写「There is no random access」于解压迭代器、写 `simple8b_rle` 是「header-only implementation as performance is paramount」、写 `Array` 是「the compression mechanism used when no other compression mechanism works」、写 Bool 压缩器「stores the last non-value as a place holder for the null values」；`compression.h` 用 8 个 `StaticAssertStmt` 把算法编号钉死并注明 `"algorithm index has changed"`；`compression.c` 的 `compress_chunk` 注释解释为何只取 `ExclusiveLock`；`truncate_relation` 注释写「Triggers aren't applied because the data remains, just in compressed form」；`segment_info_datum_is_in_group` 显式处理「都 NULL → 同组」。

**架构推论：** 「一批 1000 行压成一行」这个设计决定了所有后续约束：无随机访问（批内只能顺序解）、点查代价高、批级元信息成为必需（否则每次都要解压）。它本质上是**把 OLTP 的点查能力换成 OLAP 的扫描吞吐**，只在时序分析场景成立。

**架构推论：** 算法编号写进磁盘格式并加静态断言，是**格式兼容性的纪律**。任何对枚举顺序的调整都会让老数据无法解压，所以用编译期断言把这个事实钉在代码里，而不是靠 code review 记得。

**架构推论：** 「NULL 等于 NULL」的开新组语义说明：**压缩器的分组语义不必与 SQL 的等值语义一致**，它只需要「稳定且不产生过多碎批」。这是一个容易被忽略的自由度——如果照搬 `IS NOT DISTINCT FROM` 之外的语义，压缩率会崩。

**架构推论：** 压缩顺手写 cagg 失效（`continuous_agg_invalidate_range`）是「一次遍历，多个副作用」的优化。压缩本来就要扫全表并排序，顺便算出时间范围的 min/max 几乎免费；如果让 cagg 自己再扫一遍就浪费了。

**而有一处主核明显更强：** 压缩与扫描在同一层，不需要「解压迭代器」这层 API 缝。。 主核 `engine/db/` 的时序模态把压缩编解码放在存储层：`src/modalities/ts/dod.c`（delta-of-delta）、`gorilla.c`（浮点 XOR）、`rle.c`（delta + RLE）都是 `ts_column.c` 页读取路径的一部分，`ts_column_scan` 解压后直接给执行器，**没有「前向/后向迭代器」这个额外抽象**——因为主核的列式页是定长可定位的，天然支持按行号跳。TimescaleDB 之所以必须提供「只能顺序解」的迭代器，是因为它的压缩块是变长位流、且要兼容 TOAST 与 PG 的 `varlena` 表示。**「能不能随机访问」这一个属性，把两边的 API 形状彻底分开了。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `tsl/src/compression/compression.h` | `Compressor` / `RowCompressor` | 单列压缩器与整行（整批）压缩器 |
| `tsl/src/compression/compression.h` | `COMPRESSION_ALGORITHM_*` | 8 种算法的稳定编号（磁盘格式） |
| `tsl/src/compression/compression.h` | `MAX_SEGMENTBY_CANDIDATES` / `MAX_SEGMENTBY_DISTINCT` | 自动选 segmentby 的常数预算 |
| `tsl/src/compression/compression.c` | `compress_chunk` | 压缩入口（ExclusiveLock，允许并发读） |
| `tsl/src/compression/compression.c` | `decompress_chunk` | 反向解压 |
| `tsl/src/compression/compression.c` | `row_compressor_process_ordered_slot` | 切批主循环 |
| `tsl/src/compression/compression.c` | `row_compressor_new_row_is_in_new_group` | segmentby 换组判定 |
| `tsl/src/compression/compression.c` | `row_compressor_append_ordered_slot` | 已保证有序时的追加（不 flush） |
| `tsl/src/compression/compression.c` | `row_compressor_flush` | 构元组 + 写 cagg 失效 + 重置上下文 |
| `tsl/src/compression/compression.c` | `segment_info_datum_is_in_group` | NULL 感知的段内等值比较 |
| `tsl/src/compression/compression.c` | `analyze_and_get_segmentby` | 按索引位置/基数/均匀度自动选段列 |
| `tsl/src/compression/algorithms/simple8b_rle_bitmap.h` | `simple8brle_rledata_value` / `simple8brle_bitmap_decompress` | 共用底座 simple8b + RLE 的解码原语 |
| `tsl/src/compression/algorithms/aic/aic_analyze.c` | `aic_decide` / `aic_pfor_search` / `aic_dict_probe` | AIC 的算法裁决、位宽搜索、字典探测 |

## 参考

- [TimescaleDB 源码：compression README](https://github.com/timescale/timescaledb/blob/main/tsl/src/compression/README.md)
- [TimescaleDB 源码：compression.c](https://github.com/timescale/timescaledb/blob/main/tsl/src/compression/compression.c)
- [TimescaleDB 源码：compression.h](https://github.com/timescale/timescaledb/blob/main/tsl/src/compression/compression.h)
- [TimescaleDB 官方文档：压缩](https://docs.timescale.com/use-timescale/latest/compression/)
- [TimescaleDB 官方文档：segmentby 与 orderby](https://docs.timescale.com/use-timescale/latest/compression/about-compression/)

## 与主核 / AI 的关系

**扩展式时序 vs 自研内核：压缩是两边都能做的事，但实现深度完全不同。**

TimescaleDB 的压缩必须**寄生在 PG 的行存之上**：压缩后的 chunk 仍是一张 PG 表，压缩数据塞在 `varlena`（`CompressedDataHeader` 加负载）里，经过 TOAST 管道，靠 PG 的 `HeapTuple` 存取。这套结构带来三个不可回避的后果：第一，**压缩批必须自描述**（`CompressedDataHeader` 里有算法编号、行数、列数），因为 PG 不帮它管元数据；第二，**解压只能顺序**（位流变长，无法按行号定位）；第三，**必须自己提供前后向迭代器**（`tsl_get_decompression_iterator_init`），因为 PG 的 `TupleTableSlot` 接口不知道「批」这个概念。

主核 `engine/db/` 的时序模态把压缩放在**存储层原生位置**：`ts_column.c` 的列式页自己定义格式，页头有行数、位宽、算法标记，`dod.c` / `gorilla.c` / `rle.c` 是三个可被页读取路径直接调用的编解码函数，`ts_column_scan` 拿到的是解压后的列数组。没有 `varlena`、没有 TOAST、没有迭代器抽象。**主核可以做到「按页随机访问 + 页内顺序解」，TimescaleDB 只能做到「按批顺序解」。**

**第二处差别在「算法选择」。** TimescaleDB 的算法选择在**建策略时**由用户指定（`timescaledb.compress_segmentby` / `compress_orderby`，算法由类型推导），只有 AIC 这一支在**压缩时**逐批做代价裁决（`aic_decide`）。主核没有逐批裁决，但它把三种编码（`dod` / `gorilla` / `rle`）直接按类型绑定在列上——更简单、可预测，但不如 AIC 灵活。

**第三处差别在「元信息」。** TimescaleDB 有可插拔的批级元信息（min/max、bloom1、first/last，`batch_metadata_builder_*`），压缩与跳过是解耦的两层。主核的 `ts_prune` 是分区级裁剪（`ts_prune_select`），粒度更粗但路径更短。

**第四处差别在「压缩后的可写性」。** TimescaleDB 支持对压缩 chunk 做 INSERT/UPDATE（`compression_dml.c` 有 2662 行专门处理），这是极复杂的一块；主核的封窗（`ts_seal`）是**只读**的——封了就只读，新数据进新窗口。前者更灵活，后者简单得多。

对 agent 工程的启示有五条。其一，**格式常量必须用编译期断言钉死**：`StaticAssertStmt(COMPRESSION_ALGORITHM_GORILLA == 3, ...)` 比任何注释都可靠。其二，**分组语义可以偏离 SQL 语义**：压缩器只需要「稳定且不碎批」，不必等于三值逻辑。其三，**批级元信息是压缩的必要配套**：没有 min/max 就无法跳过，压缩率再高也换不来查询性能。其四，**切批循环要写成「先判后做」**：先算 `changed_groups` 与 `is_full`，再决定 flush，顺序错了就会漏批或重复批。其五，**锁的选择要写进注释**：`ExclusiveLock` 而非 `AccessExclusiveLock` 的理由（允许并发读）应当让后来者一眼看到，否则很容易被「顺手加严」。
