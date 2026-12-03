---
project: kuzu
feature: columnar-csr
title: 列块压缩与 CSR 邻接存储
page_type: feature
schema_version: 1
refs:
  - path: src/include/storage/table/node_table.h
    symbols: [NodeTable, NodeTableScanState]
  - path: src/include/storage/table/column_chunk.h
    symbols: [ColumnChunk, ChunkState, genericRangeSegments]
  - path: src/include/storage/compression/compression.h
    symbols: [CompressionType, INTEGER_BITPACKING, ALP]
  - path: src/include/storage/compression/float_compression.h
    symbols: [FloatCompression, EncodeException, MAX_EXCEPTION_FACTOR]
  - path: src/include/storage/table/csr_node_group.h
    symbols: [CSRNodeGroup, NodeCSRIndex, csr_list_t, CSRIndex]
---
## 一句话职责

用列块（ColumnChunk）承载节点/关系属性并就地压缩，用 CSR 的 offset/length 邻接表承载图的边拓扑。

## 机制是什么

Kùzu 的存储层有 82 文件、约 18,898 行，其中 `table/` 子目录占大头。它的核心思路是：**节点表按列存，关系表按 CSR 邻接表存**，两者都以 NodeGroup 为空间单位。

`NodeTable` 提供 `NodeTableScanState`、`NodeTableInsertState`、`NodeTableUpdateState`、`NodeTableDeleteState` 四种状态对象。插入状态里同时有 `nodeIDVector`、`pkVector` 与 `indexInsertStates`——说明主键索引更新和节点插入是同一个操作的两面。`NodeTableScanState::scanNext` 支持从 `(startOffset, numNodes)` 做范围扫描。

`ColumnChunk` 是列块的容器，持有一个或多个 `ColumnChunkData` 段。`ChunkState` 持有 `segmentStates` 并提供 `findSegment` 与 `rangeSegments`；头文件里的 `genericFindSegment` / `genericRangeSegments` 模板用二分前的线性扫描跨段推进，返回「实际扫描了多少值」——注意输入长度可以超过可用值，这是一个显式的边界契约。

压缩方面，`CompressionType` 只有四种：`UNCOMPRESSED`（0）、`INTEGER_BITPACKING`（1）、`BOOLEAN_BITPACKING`（2）、`CONSTANT`（3）、`ALP`（4）。注释写明压缩类型写进数据头，「so we can usually catch issues when we decompress uncompressed data by mistake, and to allow for runtime-configurable compression」。

浮点用 ALP（Adaptive Lossless floating-Point）：`FloatCompression<T>` 把 double/int64 或 float/int32 配对，`MAX_EXCEPTION_FACTOR = 4` 限制例外数量；`EncodeException<T>` 记录 `value` 与 `posInChunk`，例外单独存页、由列 reader 回填——`decompressFromPage` 的注释明确说「does not patch exceptions (this is handled by the column reader)」。

## 怎么实现的

CSR（Compressed Sparse Row）在 `csr_node_group.h` 里的表示很直接：`csr_list_t` 是 `{startRow, length}`，`NodeCSRIndex` 用 `bool isSequential` 加 `rowIndices` 双表示——顺序时 `rowIndices` 只存 `[startRow, length]` 两个值，`getRows()` 现场展开；非顺序时存每个行的下标。`turnToNonSequential()` 把顺序表示展开成显式向量，`setInvalid(idx)` 只在非顺序态工作。

`CSRIndex` 是 `std::array<NodeCSRIndex, StorageConfig::NODE_GROUP_SIZE>`，按节点在组内的 offset 索引；`getMaxOffsetWithRels()` 线性扫出最后一个有边的节点。头文件里两处 TODO 直言要拆开 isSequential/rowIndices、要把 CSRIndex 分两级以省空间——这是真实的工程债。

`PackedCSRInfo` 根据节点组大小与叶区域大小的 log 差算出 `calibratorTreeHeight`，再用 `LEAF_HIGH_CSR_DENSITY` 与 `PACKED_CSR_DENSITY` 的差算 `highDensityStep`，用于按密度决定 CSR 打包层级。

扫描时（`CSRNodeGroupScanState::tryScanCachedTuples`）先取 `boundNodeOffsetInGroup = boundNodeOffset % NODE_GROUP_SIZE`，再从 `header->getStartCSROffset` / `getCSRLength` 取 CSR Range；已有位掩码时逐行筛，否则 `setRange` 直接给一段。缓存游标 `nextCachedRowToScan` 在 `[nextRowToScan - numCachedRows, nextRowToScan)` 区间内才算命中，避免重复扫描。

`CSRRegion`（`csr_chunked_node_group.h`）记录 `sizeChange`、`hasInsertions`、`hasPersistentDeletions` 和逐列 `hasUpdates`；`needCheckpoint()` 由这些位决定。**注意注释警告：`sizeChange == 0` 不足以说明没有增删，可能只是插入数等于删除数**，所以 `hasInsertions` 必须单独记。

## 关键取舍

**源码事实：** `NodeCSRIndex` 有顺序/非顺序双表示，`setInvalid` 断言 `!isSequential`；`CompressionType` 五种取值，压缩类型写进数据头；`CSRRegion` 注释写明 sizeChange 为 0 不代表无增删；`FloatCompression` 的 `MAX_EXCEPTION_FACTOR = 4`。

**架构推论：** 双表示是对「大多数节点度数小且行号连续」的优化：常见路径只存两个整数，稀疏/乱序路径才付出向量代价。

**架构推论：** ALP 把不可压缩的浮点值抽成例外单独存页，是对「压缩率 vs 随机访问」的折中——例外由 reader 回填，解压函数保持纯粹。

**架构推论：** 按区域跟踪脏位而非整组重写，让增量 checkpoint 只触碰变化区域；显式记录 hasInsertions 避免了计数抵消带来的漏写。

**而有一处主核明显更强：`engine/db/` 的 `page_fragmentation()` 与逐层 `M<层>-<序号>` 坑位编号让存储缺陷可追踪、可查询；Kùzu 的 CSR 双表示与 ALP 例外机制更紧凑，但 `TODO` 里的空间效率问题与外部可观测性都还欠缺。** Kùzu 的增益是列块+CSR 的图原生存储，主核的增益是存储状态可查与缺陷可追。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/storage/table/node_table.h` | `NodeTable` | 节点表与四种扫描状态 |
| `src/include/storage/table/column_chunk.h` | `ColumnChunk` | 列块与段扫描 |
| `src/include/storage/compression/compression.h` | `CompressionType` | 压缩编码枚举 |
| `src/include/storage/compression/float_compression.h` | `FloatCompression` | ALP 浮点例外 |
| `src/include/storage/table/csr_node_group.h` | `CSRNodeGroup` / `NodeCSRIndex` | CSR 邻接表 |

## 参考

- [Kùzu 源码：csr_node_group.h](https://github.com/kuzudb/kuzu/blob/master/src/include/storage/table/csr_node_group.h)
- [CSR 稀疏矩阵格式](https://docs.scipy.org/doc/scipy/reference/generated/scipy.sparse.csr_matrix.html)
- [ALP 浮点压缩论文](https://www.vldb.org/pvldb/vol15/p3686-afonso.pdf)

## 与主核 / AI 的关系

对照 `engine/db/`：主核的 `modalities/graph/` 用 node/edge 页承载图，`page_fragmentation()` 让空间状态可查；Kùzu 用 `NodeTable` 列块 + `CSRNodeGroup` 邻接表把属性与拓扑分开存，扫描时按 offset/length 取 CSR 范围。主核有一处明显更强：**存储状态可观测**——agent 能查询碎片并决定重组；Kùzu 的 CSR 区域脏位、ALP 例外只在内部使用。

对 agent 工程的启示有五条。其一，**属性与拓扑分储**：列块管属性、CSR 管边，互不牵连。其二，**双表示优化常见路径**：连续行只存两个整数。其三，**不可压缩值抽成例外**：ALP 的例外回填让主路径保持纯粹。其四，**脏位要按实际变化记**：sizeChange 为 0 也可能有增删，必须单独记 hasInsertions。其五，**存储状态要可查询**：主核的 `page_fragmentation()` 提醒我们，agent 的自维护能力依赖底层状态面。
