---
project: faiss
feature: refine-composite
title: 重排与索引组合器
page_type: feature
schema_version: 1
refs:
  - path: faiss/IndexRefine.cpp
    symbols: [IndexRefine, k_factor, reorder_2_heaps, refine_index]
  - path: faiss/IndexIDMap.cpp
    symbols: [IndexIDMap, add_with_ids, id_map]
  - path: faiss/IndexShards.cpp
    symbols: [IndexShards, syncWithSubIndexes, successive_ids]
---
## 一句话职责

用 `IndexRefine` 做「粗排 + 精排」两阶段、用 `IndexIDMap` 挂业务 ID、用 `IndexShards` 把多个索引拼成一个——把小索引用组合器拼成大系统。

## 机制是什么

**faiss 的组合器哲学是「不发明新算法，只把现有 Index 拼起来」。** 三个组合器解决三种正交问题：`IndexRefine` 解决精度（先快后准），`IndexIDMap` 解决标识（内部序号 ↔ 业务 ID），`IndexShards` / `IndexReplicas` 解决规模（分片/复制）。

`IndexRefine` 持有 `base_index`（快速但近似）与 `refine_index`（慢但精确）。构造时校验两者 `d`、`metric_type` 相同，若 `refine_index != nullptr` 还要求 `is_trained` 与 `ntotal` 一致——**「两个索引必须步调一致」是硬性不变量**。搜索时先让 base 取 `k_base = k * k_factor` 个候选，再用 refine 的距离计算机逐个精算，最后 `reorder_2_heaps` 取回前 k 个。**这是两阶段检索管道的标准实现**：recall 靠 `k_factor` 换，精度靠 refine 索引补。

`IndexIDMap` 解决「faiss 内部用 `0..ntotal-1` 连续编号，业务用任意 ID」的鸿沟。它继承 `IndexFlatCodes` 风格的模板 `IndexIDMapTemplate<IndexT>`，把 `add()` 直接改成抛 `"add does not make sense with IndexIDMap, use add_with_ids"`——**用编译期之外的运行时错误强制正确调用**。`add_with_ids` 先让底层 `index->add_ex`，再把 xids 逐个 `id_map.push_back`，`ntotal` 同步为底层 ntotal。

`IndexShards` 继承 `ThreadedIndex`，持有一组子索引与 `successive_ids` 标志。`syncWithSubIndexes()` 强制所有子索引 `metric_type` / `d` / `is_trained` 相同，累加 `ntotal`，并 **FIXME 注释坦白「assumes that nothing is currently running on the sub-indexes」**——一个诚实记录的限制。分片搜索时按 `successive_ids` 把各分片的本地标签加平移量，汇总成一个全局 Top-K。

## 怎么实现的

**`IndexRefine::search` 的关键在堆的重排。** `k_base = params ? k*params->k_factor : k*k_factor`，先 `FAISS_THROW_IF_NOT(k_base >= k)` 与溢出检查 `"n * k_base would overflow int64"`。base 搜索结果放在 `base_labels` / `base_distances`（若 `k != k_base` 就分配新缓冲）。然后 `#pragma omp parallel if (n > 1)` 每个线程拿一个 `refine_index->get_distance_computer()`，`set_query`，对 `k_base` 个候选逐个 `base_distances[ij] = (*dc)(idx)`——**精排阶段并行按查询分配**。最后按 metric 用 `CMax` / `CMin` 调 `reorder_2_heaps(n, k, labels, distances, k_base, base_labels, base_distances)`，从扩大的候选集中选出最终 k 个。

`IndexIDMapTemplate` 的构造函数要求 `index_->ntotal == 0`（否则抛 `"index must be empty on input"`），并把 `is_trained` / `metric_type` / `verbose` / `d` 从底层同步过来。`add_with_ids_ex` 同时支持 Float32 与 `NumericType`（通过 `add_ex`），`reset()` 同时清底层索引与 `id_map`。**`remove_ids` 会同时删底层向量与 ID 映射**，保证两侧对齐——这是组合器最容易出错的地方。

`IndexShardsTemplate::syncWithSubIndexes()` 在增删子索引时被调用（`onAfterAddIndex` / `onAfterRemoveIndex`）。空列表时 `is_trained = false, ntotal = 0`；否则以第 0 个分片为基准，逐个断言 `metric_type` / `d` / `is_trained` 相等，累加 `ntotal`。`IndexShards.cpp` 的 `translate_labels(n, labels, translation)` 给有效标签（>= 0）加平移量——**标签平移是分片的 glue 逻辑**。`successive_ids` 决定分片是「连续 ID 区间」还是「按取模分配」，`add` 时相应路由到某个分片。

## 关键取舍

**源码事实：** `faiss/IndexRefine.cpp`（398 行）的构造函数逐个校验 `base_index` / `refine_index` 的 `d`、`metric_type`、`ntotal`，`search` 用 `k_base = k * k_factor`、溢出检查、`get_distance_computer` 并行精排、`reorder_2_heaps` 选前 k；`faiss/IndexIDMap.cpp`（438 行）的 `add()` 抛 `"add does not make sense with IndexIDMap, use add_with_ids"`，`id_map.push_back(xids[i])` 同步；`faiss/IndexShards.cpp`（281 行）的 `syncWithSubIndexes` 断言子索引属性一致并带 FIXME 注释「assumes that nothing is currently running on the sub-indexes」，`translate_labels` 做标签平移。

**架构推论：** 「两阶段重排」把 recall 与精度解耦，`k_factor` 是唯一旋钮——简单但有效。

**架构推论：** 「强制用 add_with_ids」用运行时错误防止静默错位——**宁可吵闹，不可静默错误**。

**架构推论：** 「组合器要求子索引同构」让并行与标签平移成立，但限制了异构组合。

**架构推论：** 「FIXME 并发限制」说明组合器不是线程安全的通用容器——**文档化限制比假装安全更负责**。

**而有一处主核明显更强：「组合结构要能作为一级对象被查询与约束」。** faiss 的 `IndexRefine` / `IndexShards` 是 C++ 对象，外部看不到「这个索引由哪两个索引组成、k_factor 多少」；主核的 `pg_class` / `pg_inherits` / `pg_partitioned_table` 把表继承与分区关系建成系统目录，`EXPLAIN` 能展示——**组合结构在主核是可查询的元数据**。

对 agent 工程最直接的价值有五条。其一，**两阶段检索**：粗排扩候选、精排定序。其二，**强制正确调用**：宁可抛错也不静默错位。其三，**组合器要校验同构性**：避免标签错乱。其四，**限制要文档化**：FIXME 比假装安全好。其五，**组合结构可查询**：agent 的索引组合要能报告拓扑与参数。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `faiss/IndexRefine.cpp` | `IndexRefine` | 两阶段重排（398 行） |
| `faiss/IndexRefine.cpp` | `k_factor` / `reorder_2_heaps` | 候选放大与最终定序 |
| `faiss/IndexIDMap.cpp` | `IndexIDMap` | 业务 ID 映射（438 行） |
| `faiss/IndexIDMap.cpp` | `add_with_ids` / `id_map` | ID 同步入口 |
| `faiss/IndexShards.cpp` | `IndexShards` | 分片组合器（281 行） |
| `faiss/IndexShards.cpp` | `syncWithSubIndexes` | 子索引同构校验 |

## 参考

- [faiss 源码：IndexRefine.cpp](https://github.com/facebookresearch/faiss/blob/main/faiss/IndexRefine.cpp)
- [faiss 源码：IndexIDMap.cpp](https://github.com/facebookresearch/faiss/blob/main/faiss/IndexIDMap.cpp)
- [faiss 源码：IndexShards.cpp](https://github.com/facebookresearch/faiss/blob/main/faiss/IndexShards.cpp)
- [PostgreSQL 分区文档](https://www.postgresql.org/docs/current/ddl-partitioning.html)

## 与主核 / AI 的关系

faiss 的组合器与主核（多模态数据库内核 `engine/db/`）在「**用组合而非重新实现来扩展系统**」这个问题上同构——主核用 `spi/index_am.h` 把不同索引方法挂到同一执行框架。

**「IndexRefine 两阶段」对应主核的 Bitmap Heap Scan**：先用索引算出候选 TID 位图（粗排），再回堆表逐行重检查 Filter（精排）——**「先快后准」是数据库与向量检索共同的优化范式**。

**「IndexIDMap 业务 ID」对应主核的 `row_id` / `CTID`  duality**：主核有 `row_id`（逻辑）与页内槽号（物理）的映射，`vstore.h` 用 `row_id / k` 与 `row_id % k` 算术定位；faiss 用 `id_map` 显式存业务 ID——**都要区分逻辑标识与物理位置**。

**「IndexShards 分片 + translate_labels」对应主核的分区表与 `pg_inherits`**：主核把分区关系存进系统目录，faiss 把分片关系存在 C++ 对象里——**可查询性上主核更强**。

**「同构校验 + FIXME 并发限制」对应主核的分层铁律与 latch 成对纪律**：主核用 `tools/check_deps.sh` 强制依赖方向，faiss 用运行时断言强制子索引同构——**都是用约束换正确性**。

对 agent 工程最直接的价值有五条。其一，**两阶段检索**：扩候选再精排。其二，**强制正确调用**：错用立即抛错。其三，**组合器校验同构**：防止标签错乱。其四，**限制文档化**：明确并发边界。其五，**组合拓扑可查询**：agent 应能报告索引由什么组成。
