---
project: faiss
feature: refine-composite
title: 重排与索引组合器
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexRefine.cpp
    symbols: [IndexRefine, k_factor, reorder_2_heaps, refine_index]
  - path: faiss/IndexIDMap.cpp
    symbols: [IndexIDMap, add_with_ids, id_map]
  - path: faiss/IndexShards.cpp
    symbols: [IndexShards, syncWithSubIndexes, successive_ids]
---

<figure class="wiki-viz" data-viz="faiss-d02-refine-composite" data-kind="flow-chart" data-title="Faiss 重排与索引组合器：IndexRefine、IndexIDMap、IndexShards"></figure>

## 一句话职责

用 `IndexRefine` 做「粗排 + 精排」两阶段、用 `IndexIDMap` 挂业务 ID、用 `IndexShards` 把多个索引拼成一个——把小索引用组合器拼成大系统。

## 机制是什么

**faiss 的组合器哲学是「不发明新算法，只把现有 Index 拼起来」。** 三个组合器解决三种正交问题：`IndexRefine` 解决精度（先快后准），`IndexIDMap` 解决标识（内部序号 ↔ 业务 ID），`IndexShards` / `IndexReplicas` 解决规模（分片/复制）。

`IndexRefine` 持有 `base_index`（快速但近似）与 `refine_index`（慢但精确）。构造时校验两者 `d`、`metric_type` 相同，若 `refine_index != nullptr` 还要求 `is_trained` 与 `ntotal` 一致——**「两个索引必须步调一致」是硬性不变量**。搜索时先让 base 取 `k_base = k * k_factor` 个候选，再用 refine 的距离计算机逐个精算，最后 `reorder_2_heaps` 取回前 k 个。**这是两阶段检索管道的标准实现**：recall 靠 `k_factor` 换，精度靠 refine 索引补。

`IndexIDMap` 解决「faiss 内部用 `0..ntotal-1` 连续编号，业务用任意 ID」的鸿沟。它继承 `IndexFlatCodes` 风格的模板 `IndexIDMapTemplate<IndexT>`，把 `add()` 直接改成抛 `"add does not make sense with IndexIDMap, use add_with_ids"`——**用编译期之外的运行时错误强制正确调用**。`add_with_ids` 先让底层 `index->add_ex`，再把 xids 逐个 `id_map.push_back`，`ntotal` 同步为底层 ntotal。

`IndexShards` 继承 `ThreadedIndex`，持有一组子索引与 `successive_ids` 标志。`syncWithSubIndexes()` 强制所有子索引 `metric_type` / `d` / `is_trained` 相同，累加 `ntotal`，并 **FIXME 注释坦白「assumes that nothing is currently running on the sub-indexes」**——一个诚实记录的限制。分片搜索时按 `successive_ids` 把各分片的本地标签加平移量，汇总成一个全局 Top-K。

### 为什么组合器不发明新算法

把 Index 当积木：精度不够就加 refine 层，编号不规范就套 IDMap，数据太大就分片 —— 上层只认 Index 接口，组合方式由配置决定。

### 为什么用运行时错误而不是编译期

add() 是虚函数，编译期拦不住 —— IndexIDMap 只能让 add() 在运行时抛错，用错误信息告诉你改用 add_with_ids。

## 怎么实现的

**`IndexRefine::search` 的关键在堆的重排。** `k_base = params ? k*params->k_factor : k*k_factor`，先 `FAISS_THROW_IF_NOT(k_base >= k)` 与溢出检查 `"n * k_base would overflow int64"`。base 搜索结果放在 `base_labels` / `base_distances`（若 `k != k_base` 就分配新缓冲）。然后 `#pragma omp parallel if (n > 1)` 每个线程拿一个 `refine_index->get_distance_computer()`，`set_query`，对 `k_base` 个候选逐个 `base_distances[ij] = (*dc)(idx)`——**精排阶段并行按查询分配**。最后按 metric 用 `CMax` / `CMin` 调 `reorder_2_heaps(n, k, labels, distances, k_base, base_labels, base_distances)`，从扩大的候选集中选出最终 k 个。

`IndexIDMapTemplate` 的构造函数要求 `index_->ntotal == 0`（否则抛 `"index must be empty on input"`），并把 `is_trained` / `metric_type` / `verbose` / `d` 从底层同步过来。`add_with_ids_ex` 同时支持 Float32 与 `NumericType`（通过 `add_ex`），`reset()` 同时清底层索引与 `id_map`。**`remove_ids` 会同时删底层向量与 ID 映射**，保证两侧对齐——这是组合器最容易出错的地方。

`IndexShardsTemplate::syncWithSubIndexes()` 在增删子索引时被调用（`onAfterAddIndex` / `onAfterRemoveIndex`）。空列表时 `is_trained = false, ntotal = 0`；否则以第 0 个分片为基准，逐个断言 `metric_type` / `d` / `is_trained` 相等，累加 `ntotal`。`IndexShards.cpp` 的 `translate_labels(n, labels, translation)` 给有效标签（>= 0）加平移量——**标签平移是分片的 glue 逻辑**。`successive_ids` 决定分片是「连续 ID 区间」还是「按取模分配」，`add` 时相应路由到某个分片。

### refine 阶段的并行

omp parallel if (n > 1) 每个线程拿一个 refine_index->get_distance_computer() 再 set_query —— 线程间不共享距离计算机。

### reorder_2_heaps 的来历

它按度量选 CMax 或 CMin 的堆比较器：L2 距离越小越好用最大堆（堆顶最远便于淘汰）、IP 越大越好用最小堆 —— 与 IndexFlat 的堆方向一致。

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

## 先讲个场景

### 场景一：粗排加精排

先让便宜的索引出 k 乘 k_factor 个候选，再用精确索引的距离计算机逐个重算，最后取前 k 个 —— 召回靠 k_factor 换，精度靠 refine 索引补。

### 场景二：把业务 ID 挂上去

内部编号是 0 到 ntotal-1，业务要的是任意 ID —— IndexIDMap 维护 id_map 数组把两者对起来；add 会直接抛错，必须用 add_with_ids。

### 场景三：把小索引拼成大索引

每个分片只放一部分向量：IndexShards 汇总各分片的结果，按 successive_ids 给本地标签加上平移量，得到全局 Top-K。

### 场景四：复制一份做并行查询

IndexReplicas 把同一份索引复制几份，查询时各副本并行、取最好的结果 —— 与分片正交。

### 场景五：IndexIDMap 的反查

IndexIDMap2 额外维护 rev_map（id 到内部位置的反向映射）—— 拿到业务 id 后能 O(1) 找回它对应的向量位置。

### 场景六：输出多个索引组合

index_factory 的描述串里可以写 (IVF,PQ) 这样的嵌套，也可以写 refine、idmap 的前缀 —— 组合器就是这样被工厂造出来的。

### 场景七：分片后顺序 id

successive_ids 为真时各分片的本地标签加上前面分片的 ntotal —— 于是全局 id 与分片顺序一致，可以直接当编号。

## 数据结构长什么样

### IndexRefine 的字段

base_index（快速但近似的索引）、refine_index（慢但精确）、k_factor（候选放大倍数）、own_fields —— 构造时校验两者 d 与 metric_type 相同。

### IndexRefine 的不变量

refine_index 非空时还要求 is_trained 与 ntotal 与 base 一致 —— 两个索引必须步调一致，否则精算的 id 对不上。

### IndexIDMap 的字段

index（底层索引）、id_map（std::vector<idx_t>：内部位置到外部 id 的映射）、own_fields —— ntotal 同步为底层 ntotal。

### IndexShards 的字段

分片数组、successive_ids 标志（决定本地标签是否加平移量）、ntotal 累加、metric_type / d / is_trained 取自分片约束。

### IndexIDMapTemplate 与 IndexIDMap2

IndexIDMapTemplate<IndexT> 是模板：IndexIDMap 与 IndexIDMap2 是它的实例 —— IndexIDMap2 额外维护反向映射（rev_map），支持按 id 反查。

### ThreadedIndex 的父子关系

IndexShards 继承 ThreadedIndex：子索引由它持有（own_fields 决定是否释放），增删时由 onAfterAddIndex / onAfterRemoveIndex 钩子触发同步。

### k_factor 的默认值

k_factor 默认是 1：放大到 k 乘 k_factor 个候选 —— 想提高召回就调大，代价是精算的数变多。

### base_distances 与 labels

base 搜索先写进 base_labels 与 base_distances（临时缓冲）；k 等于 k_base 时可以直接用输出缓冲，不等就另分配。

### id_map 的长度与 ntotal

id_map 的长度等于底层 ntotal —— 两者同步；reset 把 id_map 清空、remove_ids 从 id_map 里删掉对应项。

### successive_ids 的类型

bool：真表示本地标签按分片顺序加偏移，假表示各分片自己管理 id（可能重复）。

### IndexReplicas 与 IndexShards 的区别

IndexReplicas 持有同一索引的多份副本；IndexShards 持有不同数据。二者都继承 ThreadedIndex，但前者不拼数据、后者拼数据。

### 三个组合器的父类

IndexRefine 继承 Index；IndexIDMapTemplate 继承 IndexFlatCodes 风格的类型；IndexShards 继承 ThreadedIndex —— 都实现了 Index 的三组动作（train / add / search）。

### own_fields 与生命周期

组合器默认不释放被包装的子索引（own_fields 为假）—— 子索引由调用方持有；设为真则析构时连带释放。

### IndexIDMap2 的 rev_map

rev_map 是 std::vector<idx_t>：值 id 到内部位置的映射表（下标是 id 或位置）—— 支持从外部 id 直接找位置。

### 组合器的嵌套

组合器可以互相嵌套：Refine 的 base 是 Shards、Shards 的分片是 IDMap —— 层层组合只靠 Index 接口。

### IndexShards 的分片容器

子索引放在 std::vector<Index*> 里（由 ThreadedIndex 管理）—— 分片搜索时逐个调用各分片的 search。

### IndexIDMap 的 add_ex / add_with_ids_ex

add_with_ids_ex(x, xids, n, numeric_type) 同时支持 Float32 与 NumericType（通过 add_ex）—— 与扁平索引的 ex 系列对齐。

### 组合器的 d 与 metric_type

IndexIDMap 把 d、metric_type、verbose、is_trained 从底层同步；IndexShards 以第 0 个分片为基准 —— 组合器的字段是底层的镜像。

### IndexRefine 的基类字段

继承 Index 后自己再持 base_index 与 refine_index 两个指针 —— d、metric_type 也来自 base。

### k_factor 的类型

k_factor 是 float —— SearchParametersRefine 上也可以按查询改它。

### IndexRefine 的 own_fields

own_fields 为真时析构会释放 base 与 refine —— 共享索引的场合要设成 false。


### IndexShards 的分片偏移

succ交连续 id 模式下每个分片的偏移是它前面所有分片的 ntotal 之和 —— 汇总时加到本地标签上就得到全局 id。

## 一次操作里数据怎么变

### 一次 IndexRefine::search 的流程

① k_base = params ? k*params->k_factor : k*k_factor；② FAISS_THROW_IF_NOT(k_base >= k) 与 int64 溢出检查；③ base 搜索把结果写进 base_labels / base_distances（k != k_base 时另分配缓冲）；④ omp parallel if (n > 1)：每线程一个 refine 距离计算机，对 k_base 个候选取 idx 精算 base_distances[ij] = (*dc)(idx)；⑤ reorder_2_heaps 按 CMax / CMin 选出前 k。

### 一次 add_with_ids

先让底层 index->add_ex，再把 xids 逐个 id_map.push_back —— ntotal 同步为底层 ntotal；remove_ids 同时删底层向量与 id_map。

### 一次 syncWithSubIndexes

空列表时 is_trained = false、ntotal = 0；否则以第 0 个分片为基准逐个断言 metric_type / d / is_trained 相等，再累加 ntotal —— FIXME 注释：assumes that nothing is currently running on the sub-indexes。

### 一次分片搜索的标签平移

按 successive_ids 给各分片的本地标签加偏移（前 s 个分片的总 ntotal）—— 汇总后才是全局编号。

### 一次 reorder_2_heaps 的堆序

reorder_2_heaps(n, k, labels, distances, k_base, base_labels, base_distances)：CMax 用于 L2（距离越小越好）、CMin 用于 IP（越大越好）—— 与扁平索引的堆序一致。

### 一次精排的索引来源

(*dc)(idx) 里的 idx 是 base 返回的候选标签 —— refine 索引必须与 base 共享编号空间（ntotal 相同）。

### 一次 overflow 检查

n 乘 k_base 可能溢出 int64 —— FAISS_THROW_IF_NOT 检查后抛 n * k_base would overflow int64。

### 一次 Shards 的汇总

各分片返回的标签按分片偏移平移 → 汇到一个全局候选集 → 取前 k —— 每个分片的本地 Top-K 都不够全局 Top-K 时需要合并。

### 一次 IndexShards 的 search

对每个分片调 search 得本地结果 → 标签按 successive_ids 加平移 → 合并成全局候选 → 取前 k —— 与单索引的 search 结果形态一致。

### 一次 ntotal 的累加

syncWithSubIndexes 把各分片 ntotal 累加为总 ntotal —— 分片的 id 偏移量就是这里算出来的。

### 一次 empty 分片的搜索

某个分片 ntotal 为 0 时不贡献结果 —— 汇总时只是少了它的候选，不会出错。

### 一次 add_with_ids 的顺序

先底层 add_ex 把向量写进去，再把 xids 逐个 push 进 id_map —— 顺序反了会让映射与位置错位。

### 一次 refine 距离的覆盖

base_distances[ij] 被 (*dc)(idx) 的返回值覆盖 —— 精算距离写回同一个数组，堆重排读的就是它。

### 一次 emplace_back 与 push_back

id_map 是 std::vector：add_with_ids 用 push_back 追加 xids —— 容量不够时会 realloc，不影响下标语义。

### 一次 ntotal

IndexRefine 的 ntotal 取 base 的 —— 两个索引同步时 ntotal 自然一致。

### 一次 base 结果不足

k_factor 乘 k 可能超过 base 的 ntotal —— 不足时由堆序处理（空位标签为 -1）。


### 一次组合器的 add 传播

往 IndexIDMap 或 IndexShards 里 add，底层索引也会被写入 —— 组合器不单独存向量，只有映射与分片关系。

## 边界与常见误解

- 「IndexIDMap 可以直接 add」：add 会抛 add does not make sense with IndexIDMap, use add_with_ids —— 用它必须走 add_with_ids。
- 「IDMap 构造时底层可以有数据」：构造函数要求 index_->ntotal == 0，否则抛 index must be empty on input。
- 「refine_index 可空也能用」：refine_index 为空时 IndexRefine 只做 base 搜索 —— 两阶段退化成一阶段，等于没有精排。
- 「两个索引可以不同度量」：IndexRefine 校验 d 与 metric_type 必须相同；IndexShards 也逐个断言 metric_type / d / is_trained 相等。
- 「IndexShards 能在子索引忙时同步」：FIXME 注释明说 assumes that nothing is currently running on the sub-indexes —— 运行中重配子索引是未定义行为。
- 「k_factor 越大越好」：指出 k_base 放大太多会让精算代价飙升，而且 k_base 乘 n 可能溢出 int64（有检查）。
- 「id_map 可以随便删」：reset 同时清底层与 id_map；remove_ids 同时删两侧 —— 只清一侧会让两边错位。

- 索引构造顺序：IndexIDMap 的 index 必须已构造好且 ntotal 为 0 —— 先建底层、再套包装。
- id_map 的 push_back 顺序：与底层 add_ex 的顺序一致 —— 否则 id 与向量错位。

- refine_index 必须与 base 同步：ntotal 相同这一点在构造时校验，但之后的 add / remove 不会自动同步两边 —— 调用方要自己保证。
- 分片的空情况：空列表时 is_trained = false、ntotal = 0 —— 此时搜索会抛错。

- 只读的搜索：IndexRefine 的 search 不修改 base 与 refine，可以多线程并行；但 add 与 search 同时进行不安全。
- 组合器不改度量：搜索用的 metric 取 base 的，构造时已经要求两者一致。

- k_factor 的作用范围：请求级 SearchParametersRefine 的 k_factor 覆盖索引上的 —— 同一个索引可以按查询调放大倍数。
- IndexIDMap 的 ntotal 与底层：ntotal 同步为底层 ntotal；只改一边会导致 id_map 越界。
