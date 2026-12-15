---
project: faiss
feature: meta-indexes
title: MetaIndexes 复合索引容器：组合层只做包装、不发明新算法
page_type: feature
schema_version: 2
refs:
  - path: faiss/MetaIndexes.h
    symbols: [IndexSplitVectors, own_fields, threaded, sub_indexes, sum_d, add_sub_index, sync_with_sub_indexes, IndexRandom, seed]
  - path: faiss/MetaIndexes.cpp
    symbols: [IndexSplitVectors, sync_with_sub_indexes, search, IndexRandom, reconstruct]
  - path: faiss/impl/ThreadedIndex.h
    symbols: [ThreadedIndex, addIndex, removeIndex, runOnIndex, own_indices, indices_]
  - path: faiss/IndexShards.h
    symbols: [IndexShardsTemplate, successive_ids, add_shard]
  - path: faiss/IndexShards.cpp
    symbols: [add_with_ids, search, translate_labels, merge_knn_results, syncWithSubIndexes]
  - path: faiss/IndexReplicas.cpp
    symbols: [IndexReplicasTemplate, onAfterAddIndex, search, reconstruct, syncWithSubIndexes]
---

# MetaIndexes 复合索引容器：组合层只做包装、不发明新算法

## 先讲个场景

你已经会用 `IndexFlatL2` 做精确搜索，也会用 `IndexIVFPQ` 做压缩检索。现在需求变复杂了：数据太大要分到几台机器上；业务要求搜出来的标签必须是自己的业务编号；精度不够还得再精排一次。你当然可以动手改 `IndexIVFPQ` 的循环，把分片、映射、精排全塞进去——但那样每个索引族都要重写一遍同样的胶水代码，IVF 一套、HNSW 一套、PQ 一套，很快就失控。

faiss 的解法是「组合层」：保持 `Index` 这套 `train`/`add`/`search` 契约不变，再写一批只做包装的容器类。它们内部持有一个或多个内层 `Index` 指针，自己不发明任何新的距离算法或量化方式，只负责把调用转发、把数据分派、把结果合并。`MetaIndexes.h` 就是这批容器的家——它定义了 `IndexSplitVectors` 与 `IndexRandom`；而 `IndexShards`、`IndexReplicas`、`IndexIDMap`、`IndexRefine`、`IndexPreTransform` 这些同族容器分布在各自的头文件里，共享同一个设计范式。

理解这一层的关键是：容器和算法是两个正交的维度。算法决定「一批向量怎么变成码、怎么算距离」，容器决定「这些算法实例怎么拼起来对外仍像一个 Index」。你可以把任何算法塞进任何容器，容器之间还能互相嵌套——把 `IndexIDMap` 套在 `IndexShards` 外面，就同时得到分片与业务编号映射。这一页讲清这层容器安在哪、怎么持有内层、以及几类容器各管什么事。

## 一句话职责

`MetaIndexes` 这一组复合容器把一个或多个内层 `Index` 包进同一个 `Index` 接口：自己只做分派、映射、合并与参数校验，不做量化也不算距离，从而让「算法」与「组合方式」可以自由搭配、任意嵌套。

## 机制是什么

### 组合层在索引体系里的位置

`Index` 基类只规定 `train`/`add`/`search` 三种动作的契约，不规定数据怎么存。具体索引族——`IndexFlat`、`IndexIVF`、`IndexPQ`、`IndexHNSW`——各自实现算法，是组合层的「下家」。复合容器则站在这些算法之上：它们继承 `Index`，所以对外看起来仍是普通索引；对内却把调用转给一个或多个算法实例。

`MetaIndexes.h` 里的 `IndexSplitVectors` 就是典型：它继承 `Index`，持有 `std::vector<Index*> sub_indexes`，把一条向量按维度切成几段、每段交给一个子索引。它自己不做任何距离计算——`add`、`train`、`reset` 干脆都抛「not implemented」，只把 `search` 实现成「各段分别搜、结果拼起来」。这说明容器可以只实现契约的一部分，把用不到的动作显式拒绝，而不是假装支持。

<figure class="wiki-viz" data-viz="faiss-meta-layers" data-kind="arch-layers" data-title="复合容器在索引体系中的位置：上层是只做包装的组合件，下层是真正存向量算距离的算法族，调用单向向下"></figure>

### 容器与算法正交，因此能任意嵌套

因为容器自己也满足 `Index` 接口，它的内层指针可以指向另一个容器。`IndexIDMap` 套 `IndexShards`，`IndexPreTransform` 套 `IndexIVFPQ`，`IndexRefine` 的 base 又能套 `IndexPreTransform`——每一层只多一层转发，语义可叠加。嵌套的深度没有硬性上限，唯一的约束是相邻两层的维度、度量、标签口径要对得上。这也是为什么组合件的构造期校验特别多：它们得替整套嵌套守住底层一致性。

### ThreadedIndex 是分片与副本的公共底座

`IndexShardsTemplate` 与 `IndexReplicasTemplate` 都继承 `ThreadedIndex<IndexT>`。这个基类持有一个 `std::vector<std::pair<IndexT*, std::unique_ptr<WorkerThread>>> indices_`：每个内层索引配一个可选的工作线程。`isThreaded_` 决定开不开线程；`own_indices` 决定析构时是否 delete 内层索引。`runOnIndex` 把一个函数应用到所有内层索引——多线程时投递到各自线程并用 `waitAndHandleFutures` 汇总异常，单线程时顺序执行并收集所有异常后统一抛出。这套底座让分片与副本不必各自重写线程管理。

### 子索引加入时的三项校验

`ThreadedIndex::addIndex` 在加入子索引时强制一致性：若集合为空且自身 `d == 0`，就从第一个子索引继承维度；否则新索引的 `d` 必须等于已设维度，否则抛「dimension mismatch」。非空集合还要求 `metric_type` 与第一个索引一致、指针不能重复。这让「同构索引才能组合」从约定变成构造期硬检查。

### syncWithSubIndexes 把外层元数据对齐内层

`IndexShards::syncWithSubIndexes` 从第一个子索引抄 `d`、`metric_type`、`is_trained`、`ntotal`，再遍历其余子索引校验三者一致并把 `ntotal` 累加起来。没有子索引时把 `is_trained` 置 false、`ntotal` 置 0。每次增删子索引、每次 train/add/remove 之后都会调它。外层索引的元数据因此永远是内层状态的一个汇总视图，而不是独立维护的一份可能过期的副本。

## 数据结构长什么样

### 一张持有关系图

每个容器至少持有一个内层 `Index*`：`IndexIDMap` 持 `index`，`IndexRefine` 持 `base_index` 与 `refine_index`，`IndexPreTransform` 持 `chain` 与 `index`，`IndexShards`/`IndexReplicas` 持 `indices_` 数组，`IndexSplitVectors` 持 `sub_indexes` 数组。有的还带所有权开关：`IndexIDMap::own_fields`、`ThreadedIndex::own_indices`、`IndexSplitVectors::own_fields`。

<figure class="wiki-viz" data-viz="faiss-meta-holds" data-kind="graph-relate" data-title="容器到内层索引的持有关系：每个复合件持有一个或多个 Index 指针，因此嵌套可以任意深"></figure>

### IndexSplitVectors 的字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `sub_indexes` | `std::vector<Index*>` | 每段向量交给的子索引，按维度顺序排列 |
| `sum_d` | `idx_t` | 已加入子索引的维度总和，必须等于外层 d 才能搜 |
| `threaded` | `bool` | 是否用工作线程并行查各段 |
| `own_fields` | `bool` | 析构时是否 delete 所有子索引 |

### ThreadedIndex 的字段

`indices_` 是「索引指针 + 工作线程」的配对数组；`isThreaded_` 记录是否多线程；`own_indices` 记录是否负责释放。`count()` 返回子索引数，`at(i)` 返回第 i 个。这些字段被 Shards 与 Replicas 共用，是两个容器行为差异的公共地基。

### IndexShards 与 IndexReplicas 的同构校验差异

两者都要求子索引同维、同度量、同训练状态；但 `IndexReplicas::onAfterAddIndex` 还额外要求新副本的 `ntotal` 与已有副本相等——因为副本之间存的是相同数据，行数必须一致。`syncWithSubIndexes` 的收尾检查里，`IndexReplicas` 多一条 `FAISS_THROW_IF_NOT(this->ntotal == index->ntotal)`，而 `IndexShards` 是 `ntotal += index->ntotal` 累加。这一条差异决定了它们的数据分布语义完全不同。

### 四类容器的分工

`IndexIDMap` 管标签映射，`IndexRefine` 管粗搜精排，`IndexShards` 管数据分片，`IndexReplicas` 管查询副本。它们各改一个维度、互不重叠，因此可以叠加使用。`IndexSplitVectors` 则是另一种分片——按**维度**切而不是按**数据量**切，服务于 MultiIndexQuantizer 这类把向量拆成子空间的场景。

### 一张字段对照表

| 容器 | 持有 | 所有权开关 | 额外状态 |
|---|---|---|---|
| `IndexIDMap` | `index` 一个指针 | `own_fields` | `id_map`（IDMap2 另有 `rev_map`） |
| `IndexRefine` | `base_index` + `refine_index` | `own_fields` / `own_refine_index` | `k_factor` |
| `IndexShards` | `indices_` 数组 | `own_indices`（继承） | `successive_ids` |
| `IndexReplicas` | `indices_` 数组 | `own_indices`（继承） | 无（默认 threaded=true） |
| `IndexSplitVectors` | `sub_indexes` 数组 | `own_fields` | `sum_d` / `threaded` |

这张表解释了为什么它们的构造期校验不同：只持一个指针的容器校验维度与度量即可；持数组的容器还要校验成员之间同构（副本额外校验 `ntotal` 相等）；`IndexShards` 多出的 `successive_ids` 让它还要判断标签能否平移。

### IndexRandom 这个特殊成员

`MetaIndexes.h` 里还定义了一个不合群的类 `IndexRandom`：它继承 `Index`，只持一个 `int64_t seed`，构造时把 `is_trained` 置 true、`ntotal` 设为传入值。`add` 只把 `ntotal += n`，不存任何向量；`search` 用 `RandomGenerator(seed + ivec_checksum(...))` 随机挑 k 个不重复的标签、再造一串随机距离，`reconstruct` 也直接按 seed 现造一个随机向量。它主要用于计时基准——测搜索框架本身的开销时，用一个「零存储、纯随机」的索引当基线，把算法成本从测量里剔除。它说明组合层对内层算法完全不挑：连这种不存数据的伪索引也能套进容器。

### 搜索期分配的临时缓冲

`IndexShards::search` 分配 `all_distances` 与 `all_labels` 各 `nshard * k * n` 个元素、外加一个长度 `nshard` 的 `translations` 数组。`IndexSplitVectors::search` 同样按 `nshard * k * n` 分配两块缓冲，还为每个子索引拷出一份 `sub_d * n` 的查询切片。这些临时内存随分片数线性增长——分片越多，归并前的候选总量越大，这是分片换容量时必须付的归并代价。

<figure class="wiki-viz" data-viz="faiss-meta-matrix" data-kind="matrix-grid" data-title="四种复合件分工对照：IDMap 改标签、Refine 改精度、Shards 分数据、Replicas 分查询，各管一件事"></figure>

## 怎么实现的

### IndexSplitVectors 的按维度切分搜索

`search` 先拒绝非空 `params`，要求 `k == 1`、`sum_d == d`。它为每个子索引分配一块结果缓冲，然后按子索引序号 `no` 算偏移：`ofs` 累加前面所有子索引的维度，从查询向量 `x + ofs + i*d` 处拷出 `sub_d` 维形成一个子查询，交给该子索引搜。`threaded` 为真时用 `WorkerThread` 并行，否则顺序调用。

结果合并很特别：`factor` 从 1 开始，第 0 个子索引的结果直接落在输出；第 i 个的结果按 `labels[j] += labels_i[j] * factor`、`distances[j] += distances_i[j]` 累加，然后 `factor *= sub_indexes[i]->ntotal`。这相当于把各子空间的标签按基数混成一个组合编号、距离按分量求和——正是 MultiIndexQuantizer 需要的「笛卡尔积量化」语义。任一子索引返回 -1，合并结果就写 -1、距离写 NaN。

### IndexShards 的按数据量分片

`add_with_ids` 把 n 条向量按 `i0 = no * n / nshard`、`i1 = (no+1) * n / nshard` 均分给各分片，每个分片只 `add` 自己那段。`successive_ids=true`（默认）时禁止传 `xids`，且要求只在 `ntotal == 0` 时单次 add——因为此时标签靠「分片内行号 + 前面分片大小」推导，多次 add 会破坏这个关系。`successive_ids=false` 时若没传 `xids`，就自动编号 `ntotal + i` 再分发。

搜索时每个分片对**全部**查询搜自己那份数据，结果写进 `all_distances`/`all_labels` 的第 `no` 块。若 `successive_ids` 为真，`translations[s+1] = translations[s] + at(s)->ntotal` 算出每个分片的标签偏移，`translate_labels` 把非负标签加上偏移，最后用 `merge_knn_results` 按度量方向（相似度用 `CMax`、距离用 `CMin`）从 nshard×k×n 个候选里归并出全局 Top-k。`remove_ids` 要求 `successive_ids=false`——因为分片内行号依赖前面分片的大小，删一条会让所有后续偏移失效。

### IndexReplicas 的按查询分副本

`train`、`add`、`add_with_ids`、`remove_ids` 都是「所有副本收到同一调用」——`runOnIndex` 把同一批数据发给每个副本，所以副本持有完全相同的数据集。`search` 则相反：它把查询切成 `queriesPerIndex = ceil(n / count)` 大小，第 i 个副本只处理 `base = i * queriesPerIndex` 开头的那段，直接把结果写进调用方输出对应位置——没有合并步骤，因为每个查询只由一个副本回答。`reconstruct` 固定转发给第一个副本。

`remove_ids` 删完后靠 `syncWithSubIndexes` 收尾：若各副本删掉了不同数量，副本间 `ntotal` 不再相等，校验抛异常——源码注释明确写「Throws when the replicas removed different counts」。这道检查保证副本数据始终严格一致。

### 组合链的一次转发

容器的方法体大多很薄：抄元数据、调 `runOnIndex` 或逐个调内层、再 `syncWithSubIndexes`。真正的算法在内层。这种「薄壳」结构让组合逻辑可被单独审查，也让某个容器出问题时能快速定位——它只可能错在分派、映射或合并，不会错在距离计算。

## 一次操作里数据怎么变

以 `IndexShards`（两个分片、`successive_ids=true`）为例。

构造时依次 `add_shard(A)`、`add_shard(B)`。第一次加入时外层 `d` 从 A 继承，校验 B 同维同度量；每次加入后 `syncWithSubIndexes` 把 `ntotal` 汇总成两片之和（初始为 0）。

`add(10, x)`：走 `add_with_ids(10, x, nullptr)`。`successive_ids` 为真且 `ntotal == 0`，通过。分片 0 拿 `i0=0, i1=5` 添 5 条，分片 1 拿 `i0=5, i1=10` 添 5 条。各分片的标签是自己的局部行号 0..4。`syncWithSubIndexes` 把外层 `ntotal` 更新成 10。

`search(q, 3)`：两个分片各搜自己的 5 条，返回局部标签。`translations = [0, 5]`，分片 1 的标签被 `translate_labels` 加 5 变成全局行号。`merge_knn_results` 从两片各 3 个、共 6 个候选里挑出距离最小的 3 个。用户看到的是[0,10) 范围内的全局标签，完全不知道数据分了两片。

换成 `IndexReplicas`（两个副本）：`add(10, x)` 让两个副本**各**添 10 条，外层 `ntotal` 仍是 10（同步时校验相等，不累加）。`search(10 条查询)` 时副本 0 处理前 5 条、副本 1 处理后 5 条，结果直接写回，不做合并。同一批查询被摊到两个线程，延迟下降而召回不变——因为每个副本都有全量数据。

把 IDMap 套在 Shards 外面，就得到「分片 + 业务编号」的组合链：search 从 Shards 拿到平移后的全局行号，再交给 IDMap 的 `search_ex` 收尾换算成业务编号。整条链上每一层只动一个口径——Shards 负责把分片内行号变成全局行号，IDMap 负责把全局行号变成业务编号，谁也不越界。若调用方在这一链上再传自定义选择器，IDMap 会用 `IDSelectorTranslated` 把业务编号条件翻译成全局行号条件，Shards 再按平移规则分发给各分片——翻译是逐层完成的，不是一次性跳到最后。

这条链也说明为什么所有权要逐层看：Shards 的 `own_indices` 若为 true，它负责释放作为内层的 IDMap；而 IDMap 自己的 `own_fields` 若为 true，它又负责释放更里层的算法索引。任一层置错都会导致泄漏或双重释放。`syncWithSubIndexes` 在每层各自维护自己的元数据视图——外层的 `ntotal` 来自内层汇总，不是独立的计数器。

### IndexSplitVectors 的标签混编

若两层子索引各有 `ntotal=10`，`search` 要求 `k=1`。子索引 0 返回标签 3，子索引 1 返回标签 7：合并后 `label = 3 + 7 * 10 = 73`，两分量距离相加。这给出「第 7 号子空间码本 × 第 3 号子空间码本」的组合编号——Quantizer 用它定位笛卡尔积里的一个格点。

### 所有权与生命周期

`own_indices`/`own_fields` 默认多为 false，表示内层索引由调用方释放；工厂路径往往置 true。析构时 `ThreadedIndex` 先停掉所有工作线程、等待退出，再按 `own_indices` 决定是否 delete——顺序不能反，否则线程可能访问已释放的索引。

## 关键取舍

**组合与算法解耦，换来可叠加性。** 容器只依赖 `Index` 契约，不依赖具体算法，所以任意算法可塞进任意容器。代价是每层都得重复做维度/度量校验，嵌套深时校验链变长。

**薄壳把错误限制在小范围。** 容器只做分派、映射、合并，出问题时定位快；但要正确读懂一整条组合链，得逐层厘清每层的标签口径与数据口径。

**分片提吞吐、副本提并发，二者互补。** `IndexShards` 把数据切开各存一份，省内存但每个查询要归并多路结果；`IndexReplicas` 把数据复制多份、查询分摊，召回不变但内存翻倍。选哪个取决于瓶颈在计算还是内存。

**同构约束前置，避免运行时错配。** `addIndex` 与 `syncWithSubIndexes` 在加入与每次操作后校验一致性，把「分片不同维」「副本行数不等」挡在构造与更新期，而不是等到搜索出错位结果才发现。

## 边界与常见误解

- **容器不是新算法。** 它不产生新码本、不算新距离，只包装已有索引。想提升召回得换内层算法或调它的旋钮。
- **`IndexSplitVectors` 只支持 `k=1`。** `search` 硬校验 `k == 1`，且其 `add`/`train`/`reset` 都抛未实现——它只服务于 MultiIndexQuantizer 的特定搜索路径。
- **`IndexShards::remove_ids` 要求 `successive_ids=false`。** 默认配置下标签依赖前面分片的大小，删除会让偏移全部失效，直接抛异常。
- **`IndexReplicas` 各副本必须同 ntotal。** 删除数量不一致会在 `syncWithSubIndexes` 抛异常；这是副本语义的硬要求，不是可有可无的检查。
- **`IndexReplicas::search` 不支持 `params`。** 源码直接 `FAISS_THROW_IF_MSG(params, ...)`，传搜索参数会报错。
- **`IndexShards` 归并按度量方向分流。** 相似度用 `CMax`、距离用 `CMin`；度量设错会让全局 Top-k 方向反掉。
- **`own_indices`/`own_fields` 默认 false。** 手工组合时内层索引的释放归调用方；要容器托管得显式置 true，否则要么泄漏要么双重释放。
- **嵌套要逐层对齐标签口径。** IDMap 把行号换成业务编号后，外面再套一个改标签的容器会二次解释。组合顺序本身是语义的一部分。
- **分片与副本的内存代价不同。** `IndexShards` 各分片只存一部分、总内存接近单份；`IndexReplicas` 每个副本存全量、内存按副本数翻倍。用副本提并发前先算清内存账。
- **`IndexRandom` 不存任何真实向量。** 它按 seed 现场造随机结果，只用于基准计时，不能当真索引做检索或重建。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `faiss/MetaIndexes.h` | `IndexSplitVectors` | 按维度切分的容器：持有 sub_indexes 与 sum_d |
| `faiss/MetaIndexes.cpp` | `search` | 分段查询、标签混编、距离求和 |
| `faiss/impl/ThreadedIndex.h` | `ThreadedIndex` | 分片/副本公共底座：indices_、runOnIndex |
| `faiss/IndexShards.h` / `IndexShards.cpp` | `IndexShardsTemplate` | 数据分片、标签平移、多路归并 Top-k |
| `faiss/IndexReplicas.cpp` | `IndexReplicasTemplate` | 数据复制、查询分摊、副本一致性校验 |
| `faiss/IndexIDMap.h` / `faiss/IndexRefine.h` | 同族容器 | 标签映射与粗搜精排，同一包装范式 |

## 参考

- [faiss 源码仓库](https://github.com/facebookresearch/faiss)
- [faiss Wiki：Faiss indexes](https://github.com/facebookresearch/faiss/wiki/Faiss-indexes)
- [MetaIndexes 头文件（上游）](https://github.com/facebookresearch/faiss/blob/main/faiss/MetaIndexes.h)
- [ThreadedIndex 头文件（上游）](https://github.com/facebookresearch/faiss/blob/main/faiss/impl/ThreadedIndex.h)

## 与主核 / AI 的关系

**与主核的关系**：复合容器对应主核里「索引组合拓扑」这一层——分区表、继承关系、分区裁剪与并行扫描都是「把多个物理索引对外呈现成一个逻辑索引」。区别在于主核把组合关系做成系统目录（`pg_inherits`、`pg_partitioned_table`），`EXPLAIN` 能展示走了哪些分区；faiss 的容器拓扑只存在于 C++ 对象的指针里，外部观察不到，也没有可查询的执行计划。两者都要求组合的成员同构（同维、同度量／同列类型），并把校验前置到构造期。

**与 AI 工程的关系**：其一，把「算法」与「组合方式」拆成正交的两层，是让系统可扩展的关键——新增一种算法不必重写所有组合，新增一种组合也不必改任何算法。其二，包装器必须完整满足被包装对象的接口，才能任意嵌套；faiss 用 `Index` 契约做到这一点。其三，组合层的职责要收敛：只做分派、映射、合并，不掺入算法，否则重复代码会指数级膨胀。其四，分片与副本是两种不同的扩展维度（分数据提容量、分查询提并发），选错会既费内存又不对症。其五，一致性校验要在加入与每次变更后做，运行时才发现错配的代价远高于构造期拒绝。其六，组合拓扑应当可观测——faiss 在这点上的短板提醒我们，Agent 系统若把组合关系藏在对象内部，就无法向调用方解释「这次检索到底走了哪些索引」。
