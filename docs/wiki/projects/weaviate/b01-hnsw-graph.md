---
project: weaviate
feature: hnsw-graph
title: HNSW 图索引
page_type: feature
schema_version: 1
refs:
  - path: adapters/repos/db/vector/hnsw/index.go
    symbols: [hnsw, entryPointID, flatSearchCutoff]
  - path: adapters/repos/db/vector/hnsw/insert.go
    symbols: [AddBatch, ValidateBeforeInsert, checkAndCompress]
  - path: adapters/repos/db/vector/hnsw/heuristic.go
    symbols: [selectNeighborsHeuristic]
---
## 一句话职责

维护 HNSW 分层近邻图：批量插入时校验维度、按需压缩，插入后按 Heuristic 1 裁剪邻居，搜索时按 ef/flatSearchCutoff 权衡。

## 机制是什么

`adapters/repos/db/vector/hnsw/index.go`（1292 行）的 `hnsw` 结构体注释逐项说明图状态：`maximumConnections`（每个节点边数上限）、`maximumConnectionsLayerZero`（0 层更高上限）、`currentMaximumLayer`（因层数指数衰减，当前最大层可能小于配置值）、`entryPointID`（最高层入口，新点更高层会成为新入口）。搜索参数 `efConstruction`（构建期）与 `ef`（查询期，另有 `efMin/efMax/efFactor` 只用于 ef=-1）。

**「initialInsertOnce」是关键并发防御**：注释说「make sure the very first insert happens just once, otherwise we accidentally overwrite previous entrypoints on parallel imports on an empty graph」——空图并行导入时首个插入必须只做一次，否则入口点互相覆盖。

删除侧有 `deleteLock`、`tombstoneLock`、`resetLock` 三把独立锁：删除/找新入口只能串行，但不能阻塞普通读；墓碑清理与 reset 互斥，reset 后墓碑清理直接放弃（`resetCtx`）。

**`flatSearchCutoff`**（注释「on filtered searches with less than n elements, perform flat search」）：过滤后候选很少时直接暴力扫，避免图遍历开销。

## 怎么实现的

`AddBatch`（`insert.go`，638 行）流程：

1. `ctx.Err()` 检查 + `allocChecker.CheckAlloc(estimateBatchMemory(vectors))` 内存预检（失败记 `MemoryAllocationRejected`）；
2. 多向量未开 Muvera 时拒绝；`ids`/`vectors` 长度不一致或空列表报错；
3. `trackDimensionsOnce.Do` 用第一个向量长度锁定维度，后续不一致就报错，`h.dims.Store`；
4. `checkAndCompress()`——RQ 激活时等 cache 填满后一次性建量化器、预载所有向量并 `h.cache.Drop()`；
5. `generateLevel()` 为每个 id 生成层，`growIndexToAccomodateNodeUnderCompressLock(maxId)` 扩 `nodes`；
6. 逐个 `normalizeVecForInsert` + `addOne`。

`ValidateBeforeInsert` 校验维度一致与 `validatePQSegments`——**PQ 分段数必须整除向量维度**（注释「pq segments must be a divisor of the vector dimensions」）。多向量版 `ValidateMultiBeforeInsert` 还检查段落维度一致。

`selectNeighborsHeuristic`（`heuristic.go`，162 行）是**Algorithm 1 邻居裁剪**：把候选从 max-queue 倒进 min-queue（closestFirst），逐个取 curr，若已有邻居 peer 满足 `peerDist < distToQuery` 就淘汰 curr。两个细节：

- 压缩时用 `compressor.NewBag()` 取压缩距离，非压缩时 `multiVectorForID` 取原始向量；
- `allAtZero := h.distancesNonNegative && input.Len() > 0 && input.Top().Dist == 0` 时跳过 O(n²) peer 循环——注释说 0 距离的大批重复坐标下裁剪规则不可能触发（issue 670）。

## 关键取舍

**源码事实：** `adapters/repos/db/vector/hnsw/index.go`（1292 行）注释「make sure the very first insert happens just once, otherwise we accidentally overwrite previous entrypoints on parallel imports on an empty graph」；`flatSearchCutoff` 注释「on filtered searches with less than n elements, perform flat search」。`adapters/repos/db/vector/hnsw/insert.go`（638 行）`validatePQSegments` 要求 `dims % pqConfig.Segments == 0`，`checkAndCompress` 中 RQ 初始化 `trackRQOnce.Do` 后 `h.cache.Drop()`。`adapters/repos/db/vector/hnsw/heuristic.go`（162 行）`allAtZero` 快路径指向 issue 670。

**架构推论：** 「首插一次性」把空图竞态收窄到一个 `sync.Once`，代价是并行导入前期串行。

**架构推论：** 「裁剪优先近邻」以 O(n²) 距离计算换图质量；全零快路径避免无意义计算。

**架构推论：** 「ef 双阶段」构建期高质量、查询期低延迟，代价是两个参数要分别调。

**架构推论：** 「过滤少时走 flat」承认图索引在小候选集上不划算——**算法选择要按数据规模切换**。

**而有一处主核明显更强：索引构建状态可查询。** PG 有 `pg_index.indisready`/`indisvalid` 与 `pg_stat_progress_create_index`；Weaviate 的 HNSW 构建/压缩进度只有内部 metrics，没有 SQL 级查询入口。

对 agent 的五条启示：其一，空结构首次写入要 once；其二，删除/墓碑/reset 用独立锁；其三，小候选集直接暴力；其四，量化参数要在插入前校验；其五，索引进度要可观测。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `adapters/repos/db/vector/hnsw/index.go` | `hnsw` | 图索引主结构 |
| `adapters/repos/db/vector/hnsw/index.go` | `entryPointID` | 最高层入口点 |
| `adapters/repos/db/vector/hnsw/index.go` | `flatSearchCutoff` | 小候选集走暴力搜索阈值 |
| `adapters/repos/db/vector/hnsw/insert.go` | `AddBatch` | 批量插入主流程 |
| `adapters/repos/db/vector/hnsw/insert.go` | `ValidateBeforeInsert` | 维度与 PQ 分段校验 |
| `adapters/repos/db/vector/hnsw/insert.go` | `checkAndCompress` | RQ 量化初始化与 cache 释放 |
| `adapters/repos/db/vector/hnsw/heuristic.go` | `selectNeighborsHeuristic` | 邻居裁剪 Algorithm 1 |

## 参考

- [Weaviate 源码：vector/hnsw/index.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/vector/hnsw/index.go)
- [Weaviate 源码：vector/hnsw/insert.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/vector/hnsw/insert.go)
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)
- [PostgreSQL 索引进度文档](https://www.postgresql.org/docs/current/monitoring-stats.html)

## 与主核 / AI 的关系

HNSW 与主核（多模态数据库内核 `engine/db/`）在「**可变索引的并发构建与质量维护**」这个问题上同构。

**其一，入口点 vs B-tree root。** `entryPointID` 随更高层新点更新，对应 PG B-tree 的根节点分裂后升级——**图/B 树都需要一个稳定起点**。

**其二，首插 once vs 新索引初始化。** `initialInsertOnce` 防空图并行覆盖入口，对应 PG 建索引时的 `indisready` 之前的互斥。

**其三，邻居裁剪 vs fillfactor。** `selectNeighborsHeuristic` 以距离换出度，对应 PG 的 `fillfactor` 留空间减少页分裂——**写放大与查询质量的折中**。

**其四，flatSearchCutoff vs seqscan 回退。** 小候选集走暴力，对应 planner 对小表选 Seq Scan 而非 Index Scan。

**其五，墓碑清理 vs VACUUM。** `tombstoneLock` + `resetCtx` 对应 PG 的 `VACUUM` 与 `REINDEX` 互斥。

**而有一处主核明显更强：索引构建与膨胀状态可查询。** PG 有 `pg_stat_progress_create_index`、`pg_index.indisvalid`、`pg_stat_user_indexes.idx_scan`；Weaviate 的图状态只藏在内存与 metrics。

对 agent 的五条启示：其一，空图首插要 once；其二，删除/清理/reset 分锁；其三，小候选集暴力搜索；其四，压缩参数插入前校验；其五，索引进度要可查询。
