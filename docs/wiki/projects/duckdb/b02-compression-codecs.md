---
project: duckdb
feature: compression-codecs
title: 压缩候选的三步分析与编解码
page_type: feature
schema_version: 2
refs:
  - path: src/include/duckdb/function/compression_function.hpp
    symbols: [CompressionFunction, compression_init_analyze_t, compression_analyze_t, compression_final_analyze_t, compression_scan_vector_t]
  - path: src/include/duckdb/common/enums/compression_type.hpp
    symbols: [CompressionType, COMPRESSION_RLE, COMPRESSION_BITPACKING, COMPRESSION_ZSTD, CompressionTypeIsAvailable]
  - path: src/storage/compression/bitpacking.cpp
    symbols: [BitpackingInitAnalyze, BitpackingAnalyze, BitpackingFinalAnalyze, BitpackingCompress, BITPACKING_METADATA_GROUP_SIZE]
---
<figure class="wiki-viz" data-viz="duckdb-b02-compression-codecs" data-kind="flow-chart" data-title="压缩候选的三步分析与编解码：CompressionFunction 协议与位打包实现"></figure>

## 一句话职责


`CompressionFunction` 用一组函数指针描述列压缩算法的「分析—编码—扫描」生命周期，让多种编码按数据分布竞争上岗。

DuckDB 列段压缩的公共协议与选择机制：每种物理类型有一组候选 CompressionFunction，写入一段前对每个候选依次 init_analyze、逐批 analyze、final_analyze 得到分数，取分数最小者；同一个结构体还提供压缩与扫描（整向量、部分、选择、过滤、跳过）的函数指针，新增编码只需实现这张表。

## 先讲个场景

你往 DuckDB 里导入一列一千二百万个整数，取值在 0 到 300 之间，大量重复，而且相邻行常常彼此相等。这一列该用什么方式压缩？游程编码对连续重复最有效；位打包对窄范围整数只要 9 位一个值；帧参照只存一个最小值再加上每个值的偏差；字典把不同的值抽出来、用索引替换；实在不行还有 ZSTD 兜底。DuckDB 并不会预先规定「整数列就用位打包」——它在写这一段数据之前，**把该物理类型下的所有候选压缩函数各跑一遍分析**：每个候选依次收到数据的各个向量，一边统计一边判断自己是否适合，最后各自给出一个「压缩后大概占多少字节」的分数；分数最低的候选胜出，这一整段就用它的压缩函数写盘。

这个协议还覆盖了读的一侧：每个候选不仅要能分析、能压缩，还要能顺序扫描、按任意行数扫描、按选择向量取子集、扫描时过滤、跳过若干值——全都是一组函数指针。分析、写入、读取全部通过同一张指针表暴露出来，所以新增一种编码不需要修改扫描循环。这一页讲这套协议，以及位打包这一具体实现如何走完这三步分析。

## 数据结构长什么样


### `CompressionFunction` 结构体

`CompressionFunction`（`compression_function.hpp`）是协议的数据载体：`CompressionType type`、`PhysicalType data_type`，以及一整组指向实现函数的指针：

| 阶段 | 指针字段 |
|---|---|
| 分析 | `init_analyze`、`analyze`、`final_analyze` |
| 压缩写入 | `init_compression`、`compress_data`、`compress_finalize` |
| 扫描读取 | `init_segment_scan`、`scan_vector`、`scan_partial`、`select`、`filter`、`skip`、`scan_validity`、`select_validity` |
| 追加（非 checkpoint 路径） | `init_append`、`append`、`finalize_append`、`revert_append` |
| 序列化 | `serialize_state`、`deserialize_state`、`visit_block_ids`、`get_segment_info` |
| 预取 | `init_prefetch` |

结构体里还有 `CompressionValidity validity`（空值掩码是单独压缩还是本函数能一并处理）与若干元数据字段（是否支持 early exit、是否检查 zonemap 等）。

### `CompressionFunctionSet`

`CompressionFunctionSet` 按 `PhysicalType` 分桶，每种类型保存一组可用的 `CompressionFunction*`。写入时 `GetCompressionFunctions(PhysicalType)` 返回候选列表；带 `CompressionType` 参数的查询则用来检查「某种编码是否成立于该类型」。某个编码若被标记为 deprecated 或尚未启用，`CompressionTypeIsAvailable` 会让它从候选里被排除，但它的解码函数仍然注册在案，以保证旧文件还能读。

### `AnalyzeState` 与 `CompressionState`

分析状态是 `AnalyzeState` 的派生类，各编码自己定义（比如位打包的是 `BitpackingAnalyzeState<T>`，里面有扫描状态、位宽统计与已分析行的计数）。压缩状态 `CompressionState` 的派生类似（`BitpackingCompressionState<T, WRITE_STATISTICS>`，继承自 `StandardCompressionState`），扫描时用的是 `ColumnSegment::ColumnScanState` 里编码自定的上下文。

### 空值掩码是单独的一件事

列里除了值之外还有「哪些行是空值」的有效性掩码。协议把这个维度单独建模：压缩函数描述结构里有一个字段说明空值掩码是专门再用一个压缩函数处理，还是本函数顺手也能把它压了；多数编码选择前者，即值用一种编码（例如位打包），掩码再用游程之类编码另一条流。于是扫描时除了要调用值扫描函数，还要由适配层调用掩码的读取回调把这一批行的空值位填进结果向量的有效性掩码。协议里为此单列了两个只处理掩码的轻量指针，它们在整向量与选择两种情形下分别被调用；这种拆开也让「整段全是空」或「整段没有空值」成为一种可以几乎不花代价表达的情形。

### 分析状态与压缩状态里装什么

以位打包为例，分析状态里存着已分析的值个数、迄今发现的最大位宽、以及某种模式下参数是否一直合法；它在每收到一批值时把这些累计量更新一遍，若中途发现某个值需要的位宽超过该类型允许的上限，就返回失败退出候选。压缩状态则持有输出缓冲区、当前分组写到了第几组、本段共用了多少组、每组的基准值与位宽；每来一批值就按组边界切开、减去基准后把定宽位串写进缓冲区；收尾时把最后一组补齐并把整段的头信息（组数、类型、每值位宽等）写到段数据前面。读侧的取数函数只持有一个扫描状态对象，里面是「当前解码到第几组、组内位偏移、已产出多少值」。

## 机制是什么


DuckDB 的列压缩不是「一列一种固定编码」，而是「同一物理类型的多个候选算法先分析、再按分数选择」。头文件 `compression_function.hpp` 用大段注释写清楚协议：系统先按列的物理类型筛出候选压缩方法，然后三步——`init_analyze` 初始化每个候选的状态；`analyze(state, input)` 按存储顺序喂入全部数据，返回 `false` 即提前淘汰；`final_analyze(state)` 返回分数；系统按分数决定使用哪个函数。

对应的 typedef 就是协议本体：`compression_init_analyze_t`、`compression_analyze_t`、`compression_final_analyze_t`、`compression_init_compression_t`、`compression_compress_data_t`、`compression_compress_finalize_t`。读取侧是 `compression_scan_vector_t`（读整个 `STANDARD_VECTOR_SIZE`）、`compression_scan_partial_t`（读任意数量）、`compression_select_t`（按选择向量读子集）、`compression_filter_t`（扫描时应用过滤）、`compression_skip_t`（跳过若干值，「non-trivial if random-access is not supported」）。**协议覆盖读写两侧，所以新增编码不必改 `ColumnData`。**

`CompressionType` 枚举列出 16 种编码：`COMPRESSION_UNCOMPRESSED`、`COMPRESSION_RLE`、`COMPRESSION_DICTIONARY`、`COMPRESSION_BITPACKING`、`COMPRESSION_FSST`、`COMPRESSION_PATAS`、`COMPRESSION_ALP`、`COMPRESSION_ALPRD`、`COMPRESSION_ZSTD`、`COMPRESSION_DICT_FSST` 等；`CompressionTypeIsAvailable` 还能把编码标记为 deprecated 或 not available yet，便于版本兼容。

### 为什么用「多候选先分析」而不是固定编码

固定编码简单，但对分布的变化无能为力：整数列可能是递增的时间戳（适合 FOR 加位打包）、可能是只有几十个不同值的类别码（适合字典）、可能随机分布（只有通用压缩划算）。让每个候选先「看一遍数据」再报一个预估代价，就能让数据自己选出最合适的编码，而引擎不需要内置决策树。代价是分析过程要多读一遍数据、并维护每个候选的分析状态；但它发生在写入/检查点阶段，不是查询热路径，因此这个代价可以接受。

## 怎么实现的



以 bitpacking 为例（`src/storage/compression/bitpacking.cpp`）：`BITPACKING_METADATA_GROUP_SIZE = STANDARD_VECTOR_SIZE > 512 ? STANDARD_VECTOR_SIZE : 2048`，`BITPACKING_SCAN_BATCH_SIZE = 128`，`BITPACKING_PREFETCH_GROUPS = 8`——批宽常量直接嵌入编码布局。

分析侧有三个函数：`BitpackingInitAnalyze` 创建 `BitpackingAnalyzeState<T>`；`BitpackingAnalyze` 逐批统计位宽，若发现不适合就返回 false；`BitpackingFinalAnalyze` 返回 `idx_t` 分数。`BitpackingState` 里还有 `ValidateBitpackingWidth` 与 `ValidateBitpackingMode`，说明编码参数本身也要校验。

写入侧 `BitpackingInitCompression` 创建 `BitpackingCompressionState<T, WRITE_STATISTICS>`（继承 `StandardCompressionState`），`BitpackingCompress` 把 `Vector` 写入压缩缓冲，`BitpackingFinalizeCompress` 收尾；`ApplyFrameOfReference` 先把值减基准，再做位打包。`WRITE_STATISTICS` 模板参数让同一算法可以带或不带统计信息写盘。

有效性掩码有独立编码：`compression_scan_validity_t` 与 `compression_select_validity_t` 的注释说「Validity codecs decode into a mask; the column layer handles the result vector's representation」，并且「Partial scans preserve existing invalid bits and bits outside the requested range」。这把 NULL 处理从值编码里拆出来，避免每种编码重复实现有效性语义。

### 位打包实现的模板化

`bitpacking.cpp` 里的实现大量使用模板：`BitpackingAnalyzeState<T>`、`BitpackingCompressionState<T, WRITE_STATISTICS>`、`BitpackingCompressionFunction<WRITE_STATISTICS>`、`BitpackingInitAnalyze<T>`、`BitpackingScanPartial<T>` 等，在注册时按具体物理类型实例化。`WRITE_STATISTICS` 模板参数让同一个实现既能写「带统计」的段也能写「不带统计」的段。`BitpackingCompress` 的骨架是：读输入向量经 `UnifiedVectorFormat`，若是带基准的模式就先减基准，再把每个值以固定位宽写入位流缓冲；每积满一组就写出该组的元数据（基准、位宽）。解码 `BitpackingScanPartial` 则是位流的逆运算：从给定行的位偏移（组号 × 组内每值的位宽）读出位串、展开成定宽整数、再加回基准。

### 读侧的适配层怎样统一调用不同编码

扫描函数签名里带有「段、扫描状态、要取多少个值、结果向量、结果中的起始偏移、扫描模式」这些参数；但各种编码在解码循环上的结构差别很大：位打包是按组位操作、游程是按段展开、字典是先查索引再取字典值、通用压缩是按块解压再拷贝。为了让 `ColumnData` 的扫描循环不为每种编码写一遍，上层用一个通用的「整向量扫描」适配：它反复调用某个较小批次的解码回调（例如每次解码一百二十八个值），把结果按偏移推进；对只能整块输出的编码（比如通用压缩按压缩块解压），适配器会先缓存解出的中间结果再分发。只有在整向量扫描的情况下，编码才被允许直接把结果写成常量向量或序列向量这类压缩形态；部分扫描时适配层会把输出变成普通的扁平数组并按请求的偏移写入。

### 哪些编码在什么类型上可选

每种物理类型对应一张候选表：整数类型有未压缩、游程、位打包、帧参照、字典、几种浮点/整数互转编码、通用压缩；浮点类型另有若干针对浮点序列的编码与浮点转整数的编码；字符串类型有未压缩、字典、快速符号表压缩、字典叠加符号表、通用压缩，以及对短字符串按固定长度内联的处理。变长嵌套类型（列表、结构体、映射）通常只有未压缩，但它们的子列各自走自己的压缩选择。指针式列（例如列出字段的指针）和几何类型也有专门的编码；通用的压缩始终作为兜底存在于几乎所有类型中。

## 一次操作里数据怎么变


### 位打包分析的三步：一个整数序列走完流程

设要写入的整数段的值都落在 0..300 之间。候选是 `BitpackingCompressionFunction<true>`（模板参数控制是否写统计）。

1. `BitpackingInitAnalyze<int32_t>`：`BitpackingAnalyzeState<int32_t>` 创建，其中分析状态记录最大位宽、已分析行数等，初始为空。
2. 对每一个写入的向量（最多 2048 个值）调用 `BitpackingAnalyze`：函数读取向量（经统一格式），更新「这些值需要多少位才能表示」的位宽统计。若过程中发现位宽超过该类型支持的上限（或该模式下不适用），直接返回 `false`——这个候选被淘汰，不再参与后续比较。
3. 全部向量喂完后 `BitpackingFinalAnalyze` 返回一个 `idx_t`：按已统计的位宽、组大小与元数据开销估算压缩后的总字节数。它和其他候选的分数比较，最小者胜出。
4. 胜出后 `BitpackingInitCompression` 创建压缩状态；逐批调 `BitpackingCompress`：每批先用 `ApplyFrameOfReference` 把值减去本段的最小值（基准），再做位打包写入压缩块；`BitpackingFinalizeCompress` 收尾写入组元数据。

写完后段里存的是：每 N 个值一组的位打包数据 + 每组一个元数据（可能是每组的基准与位宽，具体见 `BitpackingState`）。扫描时 `BitpackingScanPartial` 按请求行数从对应的位偏移处读出并解包。

### 一份数据的分析记录怎样累加

假设一个整数段被分五次写入、每次最多两千行。第一次写入前，每个候选的初始化函数各自建立一个分析状态。每来一批，所有还没被淘汰的候选都收到这一批的向量：位打包候选记下这批值需要多少位、更新全段迄今的最大位宽；游程候选数一数连续相同的值有多少、估一下游程数；帧参照候选更新最小值与最大值；字典候选往一个收集表里放不同的值。到第五批时，有的候选可能已经在第二批就返回了失败（例如值太分散导致位宽超过上限）而退出比较。五批结束，每个幸存候选的收尾函数算出各自的预估字节数：位打包用「最大位宽乘值个数再加每组元数据」，游程用「游程对数乘每对字节数」，字典用「字典项数乘项大小加值个数乘索引宽度」。其中最小的那个分数对应的候选，就在接下来整段的实际压缩中被选用；如果有多个候选分数相同，则按固定的候选顺序取先者，保证结果可复现。

## 边界与常见误解


1. **「一列只能用一种编码」——不是。** 每个 `ColumnSegment` 独立选择压缩函数；同一列的不同段完全可以用不同编码（分析是针对将要写入的那一段数据做的）。
2. **「分析分数是精确的压缩后大小」——是估算。** `final_analyze` 返回一个分数，通常是按统计出的位宽与组开销估算的字节数；选择依赖这个估算，而真实压缩大小可能略有出入。
3. **「所有候选都一定参与比较」——返回 `false` 的会被提前淘汰。** `analyze` 在任何一批发现数据不适合（例如位宽超限）就返回 `false`，该候选不再进入 `final_analyze`。
4. **「压缩函数只负责写」——协议覆盖读写两侧。** 扫描、部分扫描、按选择取子集、过滤、跳过、空值掩码读取都是同一结构体里的指针；新增编码必须把它们全部（或由默认适配器提供）实现。
5. **「批宽只是执行参数，与存储格式无关」——有关。** 位打包的组大小用 `max(STANDARD_VECTOR_SIZE, 2048)`，扫描批大小 128 等常量直接进入编码布局；换批宽编译会让写出的格式不同。
6. **「已废弃的编码不能再读」——仍能读。** `CompressionTypeIsAvailable` 只决定它是否出现在新写的候选里；解码函数保留注册，所以旧数据仍可扫描。

7. **「分析阶段会改写数据」——不会。** 分析函数只读取输入的向量来累计统计量，不改动向量也不产生任何输出字节；真正的写入发生在选定编码之后的压缩阶段。
8. **「值压缩和空值掩码压缩用的是同一个函数」——通常不是。** 协议把有效性掩码单独建模：一般由另一个压缩函数对掩码位图单独编码，扫描时再由适配层把掩码读出来填进结果向量；只有少数编码声明可以一并处理。

## 关键取舍


**源码事实：** `src/include/duckdb/function/compression_function.hpp` 起的大段注释把协议写成三步：「1. The init_analyze is called ... 2. The analyze method is called with all of the input data ... analyze can return false ... 3. The final_analyze method is called, which should return a score」；`:157` 注释「Function prototype used for reading an entire vector (STANDARD_VECTOR_SIZE)」；`:180` 注释「non-trivial if random-access is not supported for the compressed data」；`src/storage/compression/bitpacking.cpp` 里 `if (pairs >= 10000)` 不在本机制而在连接枚举中体现预算思维——bitpacking 侧则有 `BITPACKING_SCAN_BATCH_SIZE = 128` 与 `BITPACKING_PREFETCH_GROUPS = 8`。

**架构推论：** 让候选算法「竞争上岗」而不是写死规则表，新增编码只需实现回调并注册到 `CompressionFunctionSet`；代价是每个列段在 checkpoint 前都要完整跑一遍分析。**读写回调对称**是这套协议能扩展的关键。

**架构推论：** `CompressionTypeIsAvailable` 把版本兼容（deprecated / not available yet）纳入编码选择，说明格式演进是一等需求；主核的页格式是固定 4096 字节结构，演进成本不同。

**而有一处主核明显更强：存储内部状态可诊断。** 主核把 `page_fragmentation()`、`page_free_bytes()`、`freelist` 暴露给上层，类似 PG 的 `VACUUM FULL` 与 `pg_stat_all_tables`；DuckDB 的压缩选择理由只在 checkpoint 内部使用，用户/agent 无法查询「为什么这列用了 bitpacking」。

### 结构化编码与通用压缩的分工

结构化的编码（位打包、游程、字典、帧参照、FSST、ALP 等）各自针对某种数据规律，解码时反推回原值、速度快；它们对不符合规律的数据则无效甚至膨胀，因此在分析阶段就会被淘汰或得到高分。通用压缩（如 ZSTD）对任何输入都能给出一定压缩比，但解码比结构化编码慢，适合作为兜底。一个「先分析、按分取最小」的选择机制让两者在同一框架下竞争：有规律的数据会被结构化编码选中（更快也更小），没有规律的数据落到通用压缩，极端情况则保持未压缩。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/duckdb/function/compression_function.hpp` | `CompressionFunction` | 压缩算法函数指针协议 |
| `src/include/duckdb/function/compression_function.hpp` | `compression_final_analyze_t` | 打分回调 |
| `src/include/duckdb/common/enums/compression_type.hpp` | `CompressionType` | 16 种编码注册项 |
| `src/include/duckdb/common/enums/compression_type.hpp` | `CompressionTypeIsAvailable` | 版本可用性判定 |
| `src/storage/compression/bitpacking.cpp` | `BitpackingAnalyze` | 位宽统计分析 |
| `src/storage/compression/bitpacking.cpp` | `BitpackingCompress` | 位打包写入 |

### 符号与文件对应

- `src/include/duckdb/function/compression_function.hpp`：`CompressionFunction` 结构体、`AnalyzeState`、`CompressionState`、`CompressionFunctionSet`，以及全部 `compression_*_t` 函数指针 typedef 与协议注释。
- `src/include/duckdb/common/enums/compression_type.hpp`：`CompressionType` 枚举与 `CompressionTypeIsAvailable`、`CompressionTypeToString` 等。
- `src/storage/compression/bitpacking.cpp`：`BITPACKING_METADATA_GROUP_SIZE`、`BitpackingInitAnalyze`、`BitpackingAnalyze`、`BitpackingFinalAnalyze`、`BitpackingCompress`、`BitpackingScanPartial` 等。
- `src/storage/compression/` 下其余编码：`rle.cpp`、`dictionary.cpp`、`fsst.cpp`、`zstd.cpp`、`alp.cpp`、`alp_rd.cpp`、`patas.cpp` 等。
- `src/function/compression/compression.cpp`：各物理类型的压缩函数注册表（候选列表的来源）。

## 参考



- [DuckDB 源码：compression_function.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/function/compression_function.hpp)
- [DuckDB 源码：bitpacking.cpp](https://github.com/duckdb/duckdb/blob/main/src/storage/compression/bitpacking.cpp)
- [DuckDB 文档：压缩](https://duckdb.org/docs/internals/storage)

- [DuckDB 文档：存储与压缩（Lightweight Compression）](https://duckdb.org/docs/internals/storage.html)
- [DuckDB 源码：compression_function.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/function/compression_function.hpp)
- [DuckDB 源码：bitpacking.cpp](https://github.com/duckdb/duckdb/blob/main/src/storage/compression/bitpacking.cpp)

- [DuckDB 文档：存储与轻量压缩编码列表](https://duckdb.org/docs/internals/storage.html)
- [DuckDB 源码：compression_function.hpp 协议定义](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/function/compression_function.hpp)
- [DuckDB 源码：bitpacking.cpp](https://github.com/duckdb/duckdb/blob/main/src/storage/compression/bitpacking.cpp)

## 与主核 / AI 的关系

主核 `engine/db/` 的存储是 4096 字节固定页（`src/common/config.h: #define PAGE_SIZE 4096u`），记录以 slot 方式放在页内，`page_insert`/`page_get`/`page_delete` 直接操作 `u8[PAGE_SIZE]`。它没有「按列选压缩算法」的注册机制：模态层只有 JSON 大值的溢出链（`db_json_ovf.c`）与 `src/spi/storage_am.h` 的批解码接口。DuckDB 则把压缩做成可插拔函数集，`CompressionFunctionSet` 按 `PhysicalType` 建候选数组，`atomic<bool> is_disabled[COMPRESSION_TYPE_COUNT]` 支持运行时禁用某种编码。

主核明显更强的地方是**页的碎片与回收可观测**：`page_free_bytes`、`page_used_bytes`、`page_live_bytes`、`page_fragmentation()` 把页内空间状态暴露成函数，`freelist.c` 与 `vacuum_table` 有明确的回收路径；这类似 PG 的 `VACUUM FULL` 与 `pg_stat_all_tables`。DuckDB 的压缩统计只在 checkpoint 期用于选算法，用户查询无法直接看到「这一列为什么用了 bitpacking」。另外主核的 `pg_settings.source` 等价物（配置来源追踪）在 `src/common/config.h` 与运行时设置里有雏形，DuckDB 的 `Settings::Get<...>` 则更侧重优化器开关。

对 agent 工程的启示有五条。其一，**算法选择要基于采样统计**：agent 的检索策略（BM25/向量/混合）也应按数据分布打分。其二，**把协议做成函数指针表**：新增编码器/检索器不改核心循环。其三，**允许运行时禁用某种实现**：出问题时可快速回退到基线。其四，**读写两侧都要有回调**：只做编码不做扫描协议会留下语义缺口。其五，**可观测性要覆盖「为什么选它」**：agent 的路由决策也应留下可查询理由。
