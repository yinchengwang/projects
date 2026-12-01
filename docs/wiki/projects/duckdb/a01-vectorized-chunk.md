---
project: duckdb
feature: vectorized-chunk
title: DataChunk 与六种向量形态
page_type: feature
schema_version: 1
refs:
  - path: src/include/duckdb/common/types/data_chunk.hpp
    symbols: [DataChunk, Initialize, Append, Flatten, ToUnifiedFormat]
  - path: src/include/duckdb/common/types/vector.hpp
    symbols: [Vector, Flatten, ToUnifiedFormat, GetVectorType]
  - path: src/include/duckdb/common/enums/vector_type.hpp
    symbols: [VectorType, FLAT_VECTOR, DICTIONARY_VECTOR, SEQUENCE_VECTOR]
  - path: src/common/types/data_chunk.cpp
    symbols: [DataChunk, Append, Flatten, Slice, ReferenceColumns]
---
## 一句话职责

`DataChunk` 以固定容量的一批列向量承载查询中间结果，并让多个算子在同一批上连续工作。

## 机制是什么

DuckDB 的执行引擎不是一次处理一行，而是一次处理一批向量。批宽由 `vector_size.hpp` 里的 `DEFAULT_STANDARD_VECTOR_SIZE 2048U` 定义：`#ifndef STANDARD_VECTOR_SIZE` 允许编译期覆盖，随后用 `(STANDARD_VECTOR_SIZE & (STANDARD_VECTOR_SIZE - 1)) != 0` 的断言要求批宽必须是 2 的幂。一个 `DataChunk` 持有一组 `Vector data`，所有列共享同一个 `count`；类注释明确说 `DataChunk` 由 `DataChunk::Initialize` 初始化，其中的 vector 引用由 `DataChunk` 自身持有。

`VectorType` 枚举是这套模型的第二半：`FLAT_VECTOR` 是未压缩标准向量，`CONSTANT_VECTOR` 表示单值广播，`DICTIONARY_VECTOR` 在另一个向量上叠加选择向量，`SEQUENCE_VECTOR` 用起点和增量表示序列，`FSST_VECTOR` 存 FSST 压缩字符串，`SHREDDED_VECTOR` 用于 variant。**关键点是「压缩形态也是向量形态」**：算子看到的仍是 `Vector`，不需要为常量列或字典列另写一套执行路径。

`DataChunk` 与 `Vector` 的分工也很清楚：`DataChunk` 管批次边界（所有列同 cardinality），`Vector` 管列的物理表示。前者提供 `Append`、`Slice`、`Flatten`、`ToUnifiedFormat`；后者提供 `GetVectorType`、`Flatten`、`ToUnifiedFormat` 与 `Reference`/`Slice`。

## 怎么实现的

`DataChunk::Append`（`src/common/types/data_chunk.cpp`）先检查列数和当前 `size()`，再对每列调用 `data[i].Append(...)`；若传入 `SelectionVector`，就走带 `sel` 的重载，否则按 `other.size()` 整批追加。追加完成后 `CheckCardinality(current_size + sel_count)` 会遍历所有列验证 `v.size() == count_p`，不一致就抛 `InternalException`。这体现了「批次一致性」是硬约束——向量大小不能各自漂移。

`DataChunk::SetChildCardinality`（`:172`）展示了形态相关的细节：注释写着「null-buffer placeholders (InitializeEmpty) and non-flat/constant vectors cannot be resized」；只有 `FLAT_VECTOR` 与 `CONSTANT_VECTOR` 可以 `FlatVector::SetSize`，其它形态若 size 不匹配直接抛错。这解释了为什么 `ExpressionExecutor::Execute` 最后调用 `SetChildCardinality` 而不是简单赋值——它必须尊重向量表示的不变性。

`Vector::Flatten()`（`vector.cpp`）很短：`auto new_buffer = Buffer().Flatten(GetType())`，若返回非空就替换 `buffer`。`Vector::ToUnifiedFormat`（`:467`）先记录 `physical_type`，若形态不是 `FLAT_VECTOR`/`CONSTANT_VECTOR`/`DICTIONARY_VECTOR`，注释说「FSST/SEQUENCE/SHREDDED: flatten first so the buffer can provide unified format」，然后 `Buffer().ToUnifiedFormat(format)`。于是下游算子只需消费 `UnifiedVectorFormat` 的数据指针、有效性掩码与选择索引，就能统一处理六种形态。

`SelectionVector`（`selection_vector.hpp`）内部是 `sel_t *sel_vector` 加 `SelectionData` 共享所有权，`get_index(idx)` 在没有选择向量时直接返回 `idx`——「无选择」是零成本默认路径。这套结构让过滤算子只改选择向量，不必搬动数据。

## 关键取舍

**源码事实：** `src/include/duckdb/common/vector_size.hpp` 定义 `#define DEFAULT_STANDARD_VECTOR_SIZE 2048U`，并要求批宽是 2 的幂；`src/include/duckdb/common/enums/vector_type.hpp` 的 `enum class VectorType` 列出 `FLAT_VECTOR`（注释「standard uncompressed vector」）、`FSST_VECTOR`、`CONSTANT_VECTOR`、`DICTIONARY_VECTOR`、`SEQUENCE_VECTOR`、`SHREDDED_VECTOR` 六种；`src/common/types/data_chunk.cpp` 的 `SetChildCardinality` 注释写明「null-buffer placeholders (InitializeEmpty) and non-flat/constant vectors cannot be resized」，非扁平/常量形态 size 不等就抛 `InternalException`；`src/common/types/vector.cpp` 的 `ToUnifiedFormat` 对 FSST/SEQUENCE/SHREDDED 先 `Flatten()`。

**架构推论：** 固定 2048 行是在缓存局部性与函数调用开销之间取的折中；比主核 `VEC_BATCH=1024` 大一倍，但允许更多指令级并行。**把形态纳入类型系统**而非运行时 flag，使算子可以在编译期针对形态做特化。

**架构推论：** `CheckCardinality` 把「同批各列行数一致」做成硬错误，避免下游算子悄悄读到错位数据。**`ToUnifiedFormat` 对复杂形态先扁平化**则承认「统一视图不是免费的」——这是清晰的代价边界。

**架构推论：** `SelectionVector::get_index` 在没有选择集时直接返回下标，把常见路径的开销压到零；这说明 DuckDB 对「无过滤」路径做了专门优化。

**而有一处主核明显更强：可观测性。** 主核的 `page_fragmentation()`、`pager_free_count()` 这类函数让空间状态可直接查询；DuckDB 的 `VectorType` 虽然丰富，却没有把它暴露进类似 `pg_stat_activity` 的系统视图——agent 调试执行形态时只能读源码或调试器。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/duckdb/common/vector_size.hpp` | `STANDARD_VECTOR_SIZE` | 2048 行批宽，编译期可覆盖 |
| `src/include/duckdb/common/types/data_chunk.hpp` | `DataChunk` | 同基数多列向量容器 |
| `src/include/duckdb/common/types/vector.hpp` | `Vector` / `GetVectorType` | 单列物理表示与形态查询 |
| `src/include/duckdb/common/enums/vector_type.hpp` | `VectorType` | 六种向量形态枚举 |
| `src/common/types/data_chunk.cpp` | `Append` / `SetChildCardinality` | 批次追加与基数一致性 |
| `src/common/types/vector.cpp` | `Flatten` / `ToUnifiedFormat` | 形态扁平化与统一视图 |
| `src/include/duckdb/common/types/selection_vector.hpp` | `SelectionVector` | 行索引选择集 |

## 参考

- [DuckDB 源码：vector_size.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/common/vector_size.hpp)
- [DuckDB 源码：data_chunk.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/common/types/data_chunk.hpp)
- [DuckDB 文档：向量化执行](https://duckdb.org/docs/internals/overview)

## 与主核 / AI 的关系

DuckDB 的 `DataChunk` 与主核 `engine/db/` 的批式执行有直接对应关系，但成熟度差距明显。主核在 `src/common/config.h` 定义 `VEC_BATCH 1024u`，`src/query/exec_batch.c` 的注释写着「攒够 VEC_BATCH 行 → 按列求值 WHERE（选择向量）→ 按列投影 → 批进结果集」，`BatchCtx` 里也有 `bc->sel = xcalloc(sizeof(u16) * VEC_BATCH)`。这与 DuckDB 的 `DataChunk` + `SelectionVector` 是同一思路：**按列组织、批量求值、用选择向量代替行搬移**。

但差距在三处。第一，**批宽形态**：DuckDB 的 `VectorType` 有六种形态，常量列/字典列/序列列无需物化；主核 `AmBatchCol` 只有 `ints`/`reals`/文本池与 `nulls`/`extflag`，没有「常量向量广播」或「字典向量延迟解码」。第二，**基数不变量**：DuckDB 用 `CheckCardinality`/`SetChildCardinality` 强制所有列 size 一致并对非扁平向量拒绝 resize；主核的 `batch_reset` 只清零 nulls 与 extflag，没有等价的列基数断言。第三，**可观测性**：DuckDB 可通过 `GetVectorType()` 在运行时观察形态；主核没有 `pg_stat_activity.wait_event_type` 那样的执行状态视图，更没有 `EXPLAIN ANALYZE` 级别的逐算子行数和形态统计。

对 agent 工程的启示有五条。其一，**批量接口优先**：agent 调工具、取嵌入、写存储都要尽量成批，减少往返。其二，**压缩形态也是一等公民**：让常量/字典值保持懒解码，能显著减少 agent 上下文里的重复数据。其三，**基数不变量要显式断言**：agent 流水线里多分支结果合并时，必须校验行数一致。其四，**能力查询要内建**：像 `GetVectorType` 一样让调用方询问「这批数据是什么形态」。其五，**把状态暴露成可查询面**：主核缺少的执行形态视图，正是 agent 调试多步流水线时最需要的。
