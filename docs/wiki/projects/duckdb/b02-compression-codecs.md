---
project: duckdb
feature: compression-codecs
title: 压缩候选的三步分析与编解码
page_type: feature
schema_version: 1
refs:
  - path: src/include/duckdb/function/compression_function.hpp
    symbols: [CompressionFunction, compression_init_analyze_t, compression_analyze_t, compression_final_analyze_t, compression_scan_vector_t]
  - path: src/include/duckdb/common/enums/compression_type.hpp
    symbols: [CompressionType, COMPRESSION_RLE, COMPRESSION_BITPACKING, COMPRESSION_ZSTD, CompressionTypeIsAvailable]
  - path: src/storage/compression/bitpacking.cpp
    symbols: [BitpackingInitAnalyze, BitpackingAnalyze, BitpackingFinalAnalyze, BitpackingCompress, BITPACKING_METADATA_GROUP_SIZE]
---
## 一句话职责

`CompressionFunction` 用一组函数指针描述列压缩算法的「分析—编码—扫描」生命周期，让多种编码按数据分布竞争上岗。

## 机制是什么

DuckDB 的列压缩不是「一列一种固定编码」，而是「同一物理类型的多个候选算法先分析、再按分数选择」。头文件 `compression_function.hpp` 用大段注释写清楚协议：系统先按列的物理类型筛出候选压缩方法，然后三步——`init_analyze` 初始化每个候选的状态；`analyze(state, input)` 按存储顺序喂入全部数据，返回 `false` 即提前淘汰；`final_analyze(state)` 返回分数；系统按分数决定使用哪个函数。

对应的 typedef 就是协议本体：`compression_init_analyze_t`、`compression_analyze_t`、`compression_final_analyze_t`、`compression_init_compression_t`、`compression_compress_data_t`、`compression_compress_finalize_t`。读取侧是 `compression_scan_vector_t`（读整个 `STANDARD_VECTOR_SIZE`）、`compression_scan_partial_t`（读任意数量）、`compression_select_t`（按选择向量读子集）、`compression_filter_t`（扫描时应用过滤）、`compression_skip_t`（跳过若干值，「non-trivial if random-access is not supported」）。**协议覆盖读写两侧，所以新增编码不必改 `ColumnData`。**

`CompressionType` 枚举列出 16 种编码：`COMPRESSION_UNCOMPRESSED`、`COMPRESSION_RLE`、`COMPRESSION_DICTIONARY`、`COMPRESSION_BITPACKING`、`COMPRESSION_FSST`、`COMPRESSION_PATAS`、`COMPRESSION_ALP`、`COMPRESSION_ALPRD`、`COMPRESSION_ZSTD`、`COMPRESSION_DICT_FSST` 等；`CompressionTypeIsAvailable` 还能把编码标记为 deprecated 或 not available yet，便于版本兼容。

## 怎么实现的

以 bitpacking 为例（`src/storage/compression/bitpacking.cpp`）：`BITPACKING_METADATA_GROUP_SIZE = STANDARD_VECTOR_SIZE > 512 ? STANDARD_VECTOR_SIZE : 2048`，`BITPACKING_SCAN_BATCH_SIZE = 128`，`BITPACKING_PREFETCH_GROUPS = 8`——批宽常量直接嵌入编码布局。

分析侧有三个函数：`BitpackingInitAnalyze` 创建 `BitpackingAnalyzeState<T>`；`BitpackingAnalyze` 逐批统计位宽，若发现不适合就返回 false；`BitpackingFinalAnalyze` 返回 `idx_t` 分数。`BitpackingState` 里还有 `ValidateBitpackingWidth` 与 `ValidateBitpackingMode`，说明编码参数本身也要校验。

写入侧 `BitpackingInitCompression` 创建 `BitpackingCompressionState<T, WRITE_STATISTICS>`（继承 `StandardCompressionState`），`BitpackingCompress` 把 `Vector` 写入压缩缓冲，`BitpackingFinalizeCompress` 收尾；`ApplyFrameOfReference` 先把值减基准，再做位打包。`WRITE_STATISTICS` 模板参数让同一算法可以带或不带统计信息写盘。

有效性掩码有独立编码：`compression_scan_validity_t` 与 `compression_select_validity_t` 的注释说「Validity codecs decode into a mask; the column layer handles the result vector's representation」，并且「Partial scans preserve existing invalid bits and bits outside the requested range」。这把 NULL 处理从值编码里拆出来，避免每种编码重复实现有效性语义。

## 关键取舍

**源码事实：** `src/include/duckdb/function/compression_function.hpp` 起的大段注释把协议写成三步：「1. The init_analyze is called ... 2. The analyze method is called with all of the input data ... analyze can return false ... 3. The final_analyze method is called, which should return a score」；`:157` 注释「Function prototype used for reading an entire vector (STANDARD_VECTOR_SIZE)」；`:180` 注释「non-trivial if random-access is not supported for the compressed data」；`src/storage/compression/bitpacking.cpp` 里 `if (pairs >= 10000)` 不在本机制而在连接枚举中体现预算思维——bitpacking 侧则有 `BITPACKING_SCAN_BATCH_SIZE = 128` 与 `BITPACKING_PREFETCH_GROUPS = 8`。

**架构推论：** 让候选算法「竞争上岗」而不是写死规则表，新增编码只需实现回调并注册到 `CompressionFunctionSet`；代价是每个列段在 checkpoint 前都要完整跑一遍分析。**读写回调对称**是这套协议能扩展的关键。

**架构推论：** `CompressionTypeIsAvailable` 把版本兼容（deprecated / not available yet）纳入编码选择，说明格式演进是一等需求；主核的页格式是固定 4096 字节结构，演进成本不同。

**而有一处主核明显更强：存储内部状态可诊断。** 主核把 `page_fragmentation()`、`page_free_bytes()`、`freelist` 暴露给上层，类似 PG 的 `VACUUM FULL` 与 `pg_stat_all_tables`；DuckDB 的压缩选择理由只在 checkpoint 内部使用，用户/agent 无法查询「为什么这列用了 bitpacking」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/duckdb/function/compression_function.hpp` | `CompressionFunction` | 压缩算法函数指针协议 |
| `src/include/duckdb/function/compression_function.hpp` | `compression_final_analyze_t` | 打分回调 |
| `src/include/duckdb/common/enums/compression_type.hpp` | `CompressionType` | 16 种编码注册项 |
| `src/include/duckdb/common/enums/compression_type.hpp` | `CompressionTypeIsAvailable` | 版本可用性判定 |
| `src/storage/compression/bitpacking.cpp` | `BitpackingAnalyze` | 位宽统计分析 |
| `src/storage/compression/bitpacking.cpp` | `BitpackingCompress` | 位打包写入 |

## 参考

- [DuckDB 源码：compression_function.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/function/compression_function.hpp)
- [DuckDB 源码：bitpacking.cpp](https://github.com/duckdb/duckdb/blob/main/src/storage/compression/bitpacking.cpp)
- [DuckDB 文档：压缩](https://duckdb.org/docs/internals/storage)

## 与主核 / AI 的关系

主核 `engine/db/` 的存储是 4096 字节固定页（`src/common/config.h: #define PAGE_SIZE 4096u`），记录以 slot 方式放在页内，`page_insert`/`page_get`/`page_delete` 直接操作 `u8[PAGE_SIZE]`。它没有「按列选压缩算法」的注册机制：模态层只有 JSON 大值的溢出链（`db_json_ovf.c`）与 `src/spi/storage_am.h` 的批解码接口。DuckDB 则把压缩做成可插拔函数集，`CompressionFunctionSet` 按 `PhysicalType` 建候选数组，`atomic<bool> is_disabled[COMPRESSION_TYPE_COUNT]` 支持运行时禁用某种编码。

主核明显更强的地方是**页的碎片与回收可观测**：`page_free_bytes`、`page_used_bytes`、`page_live_bytes`、`page_fragmentation()` 把页内空间状态暴露成函数，`freelist.c` 与 `vacuum_table` 有明确的回收路径；这类似 PG 的 `VACUUM FULL` 与 `pg_stat_all_tables`。DuckDB 的压缩统计只在 checkpoint 期用于选算法，用户查询无法直接看到「这一列为什么用了 bitpacking」。另外主核的 `pg_settings.source` 等价物（配置来源追踪）在 `src/common/config.h` 与运行时设置里有雏形，DuckDB 的 `Settings::Get<...>` 则更侧重优化器开关。

对 agent 工程的启示有五条。其一，**算法选择要基于采样统计**：agent 的检索策略（BM25/向量/混合）也应按数据分布打分。其二，**把协议做成函数指针表**：新增编码器/检索器不改核心循环。其三，**允许运行时禁用某种实现**：出问题时可快速回退到基线。其四，**读写两侧都要有回调**：只做编码不做扫描协议会留下语义缺口。其五，**可观测性要覆盖「为什么选它」**：agent 的路由决策也应留下可查询理由。
