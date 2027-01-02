---
project: duckdb
feature: vectorized-chunk
title: DataChunk 与六种向量形态
page_type: feature
schema_version: 2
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
<figure class="wiki-viz" data-viz="duckdb-a01-vectorized-chunk" data-kind="flow-chart" data-title="DataChunk 与六种向量形态：2048 行一批、压缩形态即向量形态"></figure>

## 一句话职责


`DataChunk` 以固定容量的一批列向量承载查询中间结果，并让多个算子在同一批上连续工作。

把一批（最多 2048 行）的数据组织成多个列向量：DataChunk 持有 vector<Vector> 与统一的行数 count，Vector 以 FLAT/FSST/CONSTANT/DICTIONARY/SEQUENCE/SHREDDED 六种形态之一存储一列；算子通过 ToUnifiedFormat 的统一访问格式读取任意形态，通过 SelectionVector 只改行号不搬数据。

## 先讲个场景

假设你在 DuckDB 里执行 `SELECT sum(price * qty) FROM lineitem WHERE shipdate > DATE '2026-01-01'`。表有六百万行。DuckDB 不会一行一行地算：它把数据切成一批一批，每批最多 2048 行，一批里所有列用各自的 `Vector` 承载——`price` 一个向量、`qty` 一个向量、`shipdate` 一个向量。`DataChunk` 就是这「一批的行」：一个 `vector<Vector>` 加一个统一的行数 `count`。

执行 `price * qty` 的算子拿到这两个向量，对 2048 个位置做一个紧循环；`WHERE` 过滤算子不搬数据，只产出一个「哪些行通过了」的选择向量；`sum` 的聚合算子按选择向量挑出被选中的行累加。有些列在这一批里恰好全是同一个值（比如扫描时补上的常量列），就根本不必分配 2048 个副本——用 `CONSTANT_VECTOR` 一个值代表整列；字典编码或 FSST 压缩的字符串列的形态也照样是 `Vector`。算子看不到六种形态的差异，只在需要具体值的时候，用一个统一的访问格式把它们转成「指针数组 + 有效性掩码 + 选择向量」。

这一页讲这批数据结构和它的六种向量形态，以及它们之间如何转换。

## 数据结构长什么样


### 批宽常量

`src/include/duckdb/common/vector_size.hpp`：`#define DEFAULT_STANDARD_VECTOR_SIZE 2048U`；可用编译期宏 `STANDARD_VECTOR_SIZE` 覆盖；文件用预处理器条件 `#if (STANDARD_VECTOR_SIZE & (STANDARD_VECTOR_SIZE - 1) != 0) #error ...` 要求批宽必须是二的幂。幂次批宽让选择向量的掩码、分区与 SIMD 循环都更方便。

### `DataChunk` 的成员（`data_chunk.hpp`）

```cpp
class DataChunk {
public:
    vector<Vector> data;          // 本批的每一列
```
此外还有 `optional_idx count`（当所有列无法自行表达基数时显式记录，比如零列 chunk）、`vector<VectorCache> vector_caches`（缓存统一访问格式，避免重复转换）。它的公开接口包括 `Initialize`（带 context/allocator、可选 `initialize` 掩码）、`InitializeEmpty`、`Append`（两种重载）、`Slice`（四种重载）、`Flatten`、`ToUnifiedFormat`、`SetChildCardinality`、`CheckCardinality`、`Reset`、`Reference`、`Move`、`GetTypes`、`ToString`。

### `Vector` 的成员与六种形态的 Buffer

`Vector` 持有 `LogicalType type`、`VectorType vector_type`、`shared_ptr<VectorBuffer> buffer`、`optional_ptr<VectorBuffer> auxiliary`、`idx_t size`。六种 `VectorType` 对应不同的 Buffer 子类：`FLAT_VECTOR` → `VectorBuffer`（普通数组）+ 有效性掩码；`CONSTANT_VECTOR` → `VectorConstantBuffer`（单值）；`DICTIONARY_VECTOR` → `VectorDictionaryBuffer`（子向量 + 选择向量）；`SEQUENCE_VECTOR` → `VectorSequenceBuffer`（start、increment）；`FSST_VECTOR` → `VectorStringBuffer`/`VectorFSSTStringBuffer`（压缩字符串）；`SHREDDED_VECTOR` → `VectorShreddedBuffer`（结构化类型的子字段分开存储）。

### `UnifiedVectorFormat`：算子看到的统一视图

`struct UnifiedVectorFormat`（`unified_vector_format.hpp`）包含：`PhysicalType physical_type`、`const data_ptr_t data`（指向值数组或单值的地址）、`const ValidityMask *validity`（空值位图）、`const SelectionVector *sel`（行号间接层）、`optional_idx` 等。任何形态的向量都能通过 `ToUnifiedFormat` 填充它：`FLAT` 直接给指针，`CONSTANT` 给单值并把 sel 置为「全选同一位置」，`DICTIONARY` 把它的选择向量填进 `sel`——于是下游用 `data[sel->get_index(i)]` 这一种写法就能读任意形态的第 i 行的值。

### 有效性掩码（ValidityMask）与空值

每一列的值数组旁边还有一个位图，叫作有效性掩码：第 i 位为一表示第 i 行的值有效，为零表示这一行是空值。这个位图是按机器字打包的，所以判断空值只需一次位测试；而且它被多个形态共享——常量向量的掩码要么是全有效要么是全空，字典向量的掩码可以直接取其子向量的掩码再按选择映射。空值并不在值数组里写任何特殊值，所以不管这一列是整数、浮点、字符串还是结构体，空值判断都是同一套位操作。

### VectorCache：避免重复转换

统一访问格式的转换（尤其是把字典或常量向量转成统一视图）不是完全免费的。一个 DataChunk 会记住它每一列上一次转换出的统一格式，放在列式缓存里：若同一个向量的形态与内容没有变化，下一次读取直接复用，不必重新填充结构。这个缓存随着 chunk 的追加、切片或扁平化而失效重算；它解释了为什么在热循环里反复对同一列调用统一格式转换不会产生成倍的代价。

### 零列 chunk 的特殊情形

有些算子（例如只进不出的过滤、或纯粹的计数）会产生没有列的 DataChunk。这种 chunk 没有子向量可以推出行数，因此它把行数显式记在自己的计数成员里；反之有列的 chunk 一般把这个计数置为无效、由各列的大小推出。这一细节提醒我们：这个类里「行数」并不是唯一的权威来源，而是「显式计数优先，否则由列推得」。

## 机制是什么


DuckDB 的执行引擎不是一次处理一行，而是一次处理一批向量。批宽由 `vector_size.hpp` 里的 `DEFAULT_STANDARD_VECTOR_SIZE 2048U` 定义：`#ifndef STANDARD_VECTOR_SIZE` 允许编译期覆盖，随后用 `(STANDARD_VECTOR_SIZE & (STANDARD_VECTOR_SIZE - 1)) != 0` 的断言要求批宽必须是 2 的幂。一个 `DataChunk` 持有一组 `Vector data`，所有列共享同一个 `count`；类注释明确说 `DataChunk` 由 `DataChunk::Initialize` 初始化，其中的 vector 引用由 `DataChunk` 自身持有。

`VectorType` 枚举是这套模型的第二半：`FLAT_VECTOR` 是未压缩标准向量，`CONSTANT_VECTOR` 表示单值广播，`DICTIONARY_VECTOR` 在另一个向量上叠加选择向量，`SEQUENCE_VECTOR` 用起点和增量表示序列，`FSST_VECTOR` 存 FSST 压缩字符串，`SHREDDED_VECTOR` 用于 variant。**关键点是「压缩形态也是向量形态」**：算子看到的仍是 `Vector`，不需要为常量列或字典列另写一套执行路径。

`DataChunk` 与 `Vector` 的分工也很清楚：`DataChunk` 管批次边界（所有列同 cardinality），`Vector` 管列的物理表示。前者提供 `Append`、`Slice`、`Flatten`、`ToUnifiedFormat`；后者提供 `GetVectorType`、`Flatten`、`ToUnifiedFormat` 与 `Reference`/`Slice`。

### 为什么把「压缩形态」做成向量类型而不是编码层

在列存里，压缩通常是物理存储层的事（数据块上的 RLE、字典编码等），引擎读出来先解码再计算。DuckDB 把一部分压缩形态提升到了执行层的向量类型上：字典向量不需要解码就参与计算（比较、连接都可以直接在字典上做），常量向量永远只读一个值，序列向量（如行号）只存起点与步长。这样做的收益是「免解码」：算子循环里不必先把这个向量解压成 2048 个完整值；代价是每个算子都要面对多种形态——`ToUnifiedFormat` 用一个统一的间接访问接口把代价降到了「一层 `sel.get_index`」。

## 怎么实现的


`DataChunk::Append`（`src/common/types/data_chunk.cpp`）先检查列数和当前 `size()`，再对每列调用 `data[i].Append(...)`；若传入 `SelectionVector`，就走带 `sel` 的重载，否则按 `other.size()` 整批追加。追加完成后 `CheckCardinality(current_size + sel_count)` 会遍历所有列验证 `v.size() == count_p`，不一致就抛 `InternalException`。这体现了「批次一致性」是硬约束——向量大小不能各自漂移。

`DataChunk::SetChildCardinality`（`:172`）展示了形态相关的细节：注释写着「null-buffer placeholders (InitializeEmpty) and non-flat/constant vectors cannot be resized」；只有 `FLAT_VECTOR` 与 `CONSTANT_VECTOR` 可以 `FlatVector::SetSize`，其它形态若 size 不匹配直接抛错。这解释了为什么 `ExpressionExecutor::Execute` 最后调用 `SetChildCardinality` 而不是简单赋值——它必须尊重向量表示的不变性。

`Vector::Flatten()`（`vector.cpp`）很短：`auto new_buffer = Buffer().Flatten(GetType())`，若返回非空就替换 `buffer`。`Vector::ToUnifiedFormat`（`:467`）先记录 `physical_type`，若形态不是 `FLAT_VECTOR`/`CONSTANT_VECTOR`/`DICTIONARY_VECTOR`，注释说「FSST/SEQUENCE/SHREDDED: flatten first so the buffer can provide unified format」，然后 `Buffer().ToUnifiedFormat(format)`。于是下游算子只需消费 `UnifiedVectorFormat` 的数据指针、有效性掩码与选择索引，就能统一处理六种形态。

`SelectionVector`（`selection_vector.hpp`）内部是 `sel_t *sel_vector` 加 `SelectionData` 共享所有权，`get_index(idx)` 在没有选择向量时直接返回 `idx`——「无选择」是零成本默认路径。这套结构让过滤算子只改选择向量，不必搬动数据。

### 形态转换的入口

`Vector::Flatten()` 把任意形态变成 `FLAT_VECTOR`：`auto new_buffer = Buffer().Flatten(GetType()); if (new_buffer) buffer = std::move(new_buffer);`。各 Buffer 子类各自实现 `Flatten`：字典缓冲按 `sel` 把子向量中被选中的值复制出来；常量缓冲分配全长的数组并把每个位置填上同一个值；序列缓冲按 `start + i * increment` 生成所有值；FSST 缓冲解压字符串。已经扁平的向量返回空指针，于是 `if (new_buffer)` 为假、什么也不做——这就是无成本路径。

`Vector::ToUnifiedFormat(format)`：先记下 `format.physical_type = GetType().InternalType()`，再把 `format.owned_sel` 置空；若当前形态不是 FLAT/CONSTANT/DICTIONARY 三者之一（即 FSST/SEQUENCE/SHREDDED），先调 `Flatten()` 把向量就地物化，然后 `Buffer().ToUnifiedFormat(format)` 填 `data`、`validity`、`sel`。DICTIONARY 不 Flatten——它的选择向量直接进入 `format.sel`，下游用间接访问读取，这正是字典向量免解压的原因。

## 一次操作里数据怎么变


### 过滤一个 chunk：只产生选择向量

执行 `WHERE shipdate > DATE '2026-01-01'`：`shipdate` 这一列是 `FLAT_VECTOR`（从列扫描读进来的）。比较算子对 2048 行逐位比较，并写一个同样长度的布尔选择结果；随后这个布尔结果被转成 `SelectionVector`（通过的行号集合，比如 1300 个）。接着上层调用 `DataChunk::Slice(sel, 1300)`：对 chunk 的每一列 `data[i].Slice(sel, 1300)`，每一列在形状上改变为带选择的向量（`DICTIONARY_VECTOR` 或选择视图），值数组本身一动不动。此时 `chunk.size() == 1300`。

如果下游某个算子需要连续访问值（比如要调用一个只接受扁平数组的函数），它可以对每一列调 `Flatten(sel, 1300)`：`Buffer().FlattenSlice(type, sel, count)` 只把选中的 1300 个值按新顺序拷进一个新的扁平缓冲区，原向量被替换掉——从这一刻起这一列又变回 `FLAT_VECTOR`，丢弃了 748 行。这个「先不拷、必须时再拷」的懒物化，就是选择向量存在的理由。

### 拼一个输出 chunk：Append 带选择向量

哈希聚合算子的输出 chunk 在一块一块地被填满。每来一个输入 chunk（可能已经带选择向量），它就调用 `output.Append(input, sel, sel_count, VectorAppendMode::RESIZE_AND_APPEND)`：对每一列，把 `input.data[i]` 中由 `sel` 选出的 `sel_count` 个值追加到 `output.data[i]` 的末尾。输出 chunk 的 `count` 变为旧值加 `sel_count`；当它达到 2048（或本批结束），就被交给下一个算子。拼接期间如果输入列的形态是 `DICTIONARY_VECTOR`，Append 会在逐列追加时把被选中的值平铺到输出——所以输出列通常是 `FLAT_VECTOR`。

### 常量列在一批里的传播

假设上层执行 `SELECT price * 1.1 FROM lineitem`：乘法算子的右操作数被常量折叠成一个单值向量，也就是常量形态，它的值数组里只有一个双精度数，有效性掩码只有一位，却对外表示整批 2048 行都是这个数。算子循环里对每一行做乘法时，只要对右操作数取统一格式，就会拿到一个「选择向量恒为 0」的视图——每一次访问都读到同一个位置。结果是一个普通的扁平向量：2048 个双精度数被逐个算出、写入。于是常量只在一个位置存了一份，却参与了 2048 次计算，整批结束时它依然只占一份。

## 边界与常见误解


1. **「DataChunk 就是一行的集合，每列只是普通数组」——不是。** 每列是一个 `Vector`，可能是 `CONSTANT_VECTOR`、`DICTIONARY_VECTOR` 等六种形态之一；只有 `FLAT_VECTOR` 是普通数组。
2. **「执行时每批固定 2048 行」——最多 2048 行。** `STANDARD_VECTOR_SIZE` 是容量上限；一个 chunk 的 `size()` 可以从 0 到 2048 不等，最后一批通常更小。
3. **「算子必须处理六种形态」——不必。** 算子通常只需调用 `ToUnifiedFormat` 拿到统一格式，或对明确需要值的列 `Flatten`；六种形态的差异由 `Vector` 层吸收。
4. **「CONSTANT_VECTOR 也存 2048 个副本」——只存一个值。** 任何行读它都得到那个值；`ToUnifiedFormat` 后 `sel` 指向同一个位置。
5. **「可以在任意形态上设置向量大小」——不能。** 只有 `FLAT_VECTOR` 与 `CONSTANT_VECTOR` 可以由 `SetChildCardinality` 改大小；其它形态大小不符直接抛内部异常。
6. **「DataChunk 的 count 总是可以读」——它可能是无效的。** `count` 是 `optional_idx`；无效时 `size()` 通过 `DeriveSize()` 从各列的 size 推出（零列 chunk 才显式赋 count）。

7. **「DataChunk 的列数固定不变」——不是。** 列数是向量容器的长度，可以在初始化时按逻辑类型列表决定；切片与追加会保持列数一致，但不同的 chunk 可以有不同列数（例如投影下推后只剩需要的列）。
8. **「SelectionVector 会拷贝数据」——不会。** 它只是行号数组（或表示恒等的空指针）；切片操作把列的形态改成带选择的字典视图，值数组原样不动，只有显式扁平化时才真正复制被选中的值。

## 关键取舍


**源码事实：** `src/include/duckdb/common/vector_size.hpp` 定义 `#define DEFAULT_STANDARD_VECTOR_SIZE 2048U`，并要求批宽是 2 的幂；`src/include/duckdb/common/enums/vector_type.hpp` 的 `enum class VectorType` 列出 `FLAT_VECTOR`（注释「standard uncompressed vector」）、`FSST_VECTOR`、`CONSTANT_VECTOR`、`DICTIONARY_VECTOR`、`SEQUENCE_VECTOR`、`SHREDDED_VECTOR` 六种；`src/common/types/data_chunk.cpp` 的 `SetChildCardinality` 注释写明「null-buffer placeholders (InitializeEmpty) and non-flat/constant vectors cannot be resized」，非扁平/常量形态 size 不等就抛 `InternalException`；`src/common/types/vector.cpp` 的 `ToUnifiedFormat` 对 FSST/SEQUENCE/SHREDDED 先 `Flatten()`。

**架构推论：** 固定 2048 行是在缓存局部性与函数调用开销之间取的折中；比主核 `VEC_BATCH=1024` 大一倍，但允许更多指令级并行。**把形态纳入类型系统**而非运行时 flag，使算子可以在编译期针对形态做特化。

**架构推论：** `CheckCardinality` 把「同批各列行数一致」做成硬错误，避免下游算子悄悄读到错位数据。**`ToUnifiedFormat` 对复杂形态先扁平化**则承认「统一视图不是免费的」——这是清晰的代价边界。

**架构推论：** `SelectionVector::get_index` 在没有选择集时直接返回下标，把常见路径的开销压到零；这说明 DuckDB 对「无过滤」路径做了专门优化。

**而有一处主核明显更强：可观测性。** 主核的 `page_fragmentation()`、`pager_free_count()` 这类函数让空间状态可直接查询；DuckDB 的 `VectorType` 虽然丰富，却没有把它暴露进类似 `pg_stat_activity` 的系统视图——agent 调试执行形态时只能读源码或调试器。

### 向量化执行的账：批大小 × 拷贝成本

批越大，每个算子的虚调用与循环开销被摊得越薄；但一批要常驻内存、cache 命中率会下降，并且最后一批的浪费也越大。2048 这个默认值是空间局部性与摊薄开销之间的折中。第二个取舍是「是否物化」：字典向量与常量向量省了拷贝，但让每次访问多一层间接；`Flatten` 把间接变成直接却要一次拷贝。DuckDB 的策略是「默认推迟物化，需要时再做」，所以 `Flatten`/`ToUnifiedFormat` 这两个入口同时承担了「规范化」与「可能的拷贝」两件事。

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

### 符号与文件对应

- `src/include/duckdb/common/vector_size.hpp`：`DEFAULT_STANDARD_VECTOR_SIZE`、`STANDARD_VECTOR_SIZE` 与幂次断言。
- `src/include/duckdb/common/enums/vector_type.hpp`：`VectorType` 六种枚举。
- `src/include/duckdb/common/types/data_chunk.hpp` / `src/common/types/data_chunk.cpp`：`DataChunk::Initialize`、`Append`、`Slice`、`Flatten`、`CheckCardinality`、`SetChildCardinality`、`Reset`。
- `src/include/duckdb/common/types/vector.hpp` / `src/common/types/vector.cpp`：`Vector::Flatten`、`FlattenSlice`、`ToUnifiedFormat`、`Reference`、`Slice`、`SetValue`。
- `src/include/duckdb/common/types/selection_vector.hpp`：`SelectionVector` 与 `SelectionData`。
- `src/include/duckdb/common/types/unified_vector_format.hpp`：`UnifiedVectorFormat`。

## 参考



- [DuckDB 源码：vector_size.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/common/vector_size.hpp)
- [DuckDB 源码：data_chunk.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/common/types/data_chunk.hpp)
- [DuckDB 文档：向量化执行](https://duckdb.org/docs/internals/overview)

- [DuckDB 文档：Vectorized Execution 与向量大小](https://duckdb.org/docs/)
- [DuckDB 源码：data_chunk.cpp](https://github.com/duckdb/duckdb/blob/main/src/common/types/data_chunk.cpp)
- [DuckDB 源码：vector.cpp](https://github.com/duckdb/duckdb/blob/main/src/common/types/vector.cpp)
- [DuckDB 博客：Execution Engine 与向量化](https://duckdb.org/2021/06/25/query-execution.html)

- [DuckDB 博客：查询执行引擎与向量化](https://duckdb.org/2021/06/25/query-execution.html)
- [DuckDB 源码：vector.hpp 的六种向量形态](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/common/types/vector.hpp)
- [DuckDB 源码仓库](https://github.com/duckdb/duckdb)

## 与主核 / AI 的关系

DuckDB 的 `DataChunk` 与主核 `engine/db/` 的批式执行有直接对应关系，但成熟度差距明显。主核在 `src/common/config.h` 定义 `VEC_BATCH 1024u`，`src/query/exec_batch.c` 的注释写着「攒够 VEC_BATCH 行 → 按列求值 WHERE（选择向量）→ 按列投影 → 批进结果集」，`BatchCtx` 里也有 `bc->sel = xcalloc(sizeof(u16) * VEC_BATCH)`。这与 DuckDB 的 `DataChunk` + `SelectionVector` 是同一思路：**按列组织、批量求值、用选择向量代替行搬移**。

但差距在三处。第一，**批宽形态**：DuckDB 的 `VectorType` 有六种形态，常量列/字典列/序列列无需物化；主核 `AmBatchCol` 只有 `ints`/`reals`/文本池与 `nulls`/`extflag`，没有「常量向量广播」或「字典向量延迟解码」。第二，**基数不变量**：DuckDB 用 `CheckCardinality`/`SetChildCardinality` 强制所有列 size 一致并对非扁平向量拒绝 resize；主核的 `batch_reset` 只清零 nulls 与 extflag，没有等价的列基数断言。第三，**可观测性**：DuckDB 可通过 `GetVectorType()` 在运行时观察形态；主核没有 `pg_stat_activity.wait_event_type` 那样的执行状态视图，更没有 `EXPLAIN ANALYZE` 级别的逐算子行数和形态统计。

对 agent 工程的启示有五条。其一，**批量接口优先**：agent 调工具、取嵌入、写存储都要尽量成批，减少往返。其二，**压缩形态也是一等公民**：让常量/字典值保持懒解码，能显著减少 agent 上下文里的重复数据。其三，**基数不变量要显式断言**：agent 流水线里多分支结果合并时，必须校验行数一致。其四，**能力查询要内建**：像 `GetVectorType` 一样让调用方询问「这批数据是什么形态」。其五，**把状态暴露成可查询面**：主核缺少的执行形态视图，正是 agent 调试多步流水线时最需要的。
