---
project: qdrant
feature: point-counts
title: 段内点计数：三种可用点数如何驱动优化与采样
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/entry/entry_point.rs
    symbols: [available_point_count, deleted_point_count, available_point_count_without_deferred, is_empty]
  - path: lib/segment/src/id_tracker/id_tracker_base/trait_def.rs
    symbols: [total_point_count, available_point_count, deleted_point_count]
  - path: lib/segment/src/id_tracker/point_mappings.rs
    symbols: [available_point_count, deferred_deleted_count]
  - path: lib/segment/src/segment/read_view/deferred.rs
    symbols: [deferred_point_count, available_point_count_without_deferred, has_deferred_points]
  - path: lib/shard/src/optimizers/vacuum_optimizer.rs
    symbols: [littered_ratio_segment]
  - path: lib/collection/src/collection_manager/segments_searcher/segment_search.rs
    symbols: [available_point_count_without_deferred]
---

# 段内点计数：三种可用点数如何驱动优化与采样

## 先讲个场景

你给一个集合做诊断，想回答三个看起来很简单的问题：这个段里现在有多少个点可以被查到？有多少个点已经被删了？其中多少个点其实还没建进图、查询时会被跳过？如果你打开 `SegmentEntry` 接口，会发现它没有「一个点数」，而是并排摆着 `available_point_count`、`deleted_point_count`、`available_point_count_without_deferred` 三个方法，外加一个 `is_empty`。它们的答案互不相同，而且差异不是 bug，是刻意的口径划分。

更微妙的是，这些点数并不只是给人看的统计。集合的采样搜索拿 `available_point_count_without_deferred` 决定 `ef` 要放大到多少，`fill_query_context` 把它累加进查询上下文供跨段预算分配；vacuum 优化器拿 `deleted_point_count / total_point_count` 判断这个段值不值得重建；holder 拿 `is_empty` 决定一个临时段能不能直接摘除。选错一个计数，轻则召回率漂移，重则把还有墓碑版本的段当空段丢掉、破坏删除的恢复能力。这一页讲这几种计数各自排除什么、公式怎么推、以及谁在用它们做决策。

## 一句话职责

`SegmentEntry` 暴露的三个计数构成一组「同一份点的不同口径视图」：`available_point_count` 排除软删除点但包含延迟点，`deleted_point_count` 是删除位数，`available_point_count_without_deferred` 在前者基础上再减去未删除的延迟点；`is_empty` 走的是 `total_point_count() == 0`，连全删的段都不算空——它们的差异由 id tracker 的删除位图、延迟水位线与查询上下文的消费点共同定义。

## 机制是什么

### 一个段里为什么需要不止一个「点数」

原因是段内的点同时处在好几个正交状态里：活/已删（删除位图）、已索引/延迟未索引（水位线）、物理存在/逻辑可见。任何一个「点数」都是对这组状态的一个投影：想知道「磁盘上占了多少行」用 `total_point_count`，想知道「用户查得到多少」用 `available_point_count_without_deferred`，想知道「这个段垃圾比例多高」用 `deleted_point_count`。把它们合并成一个数就会丢信息——vacuum 优化器需要知道垃圾比例，采样搜索需要知道「真正能命中多少点」，两者要的根本不是同一个数。

### `available_point_count` 的来源是删除位数

在 id tracker 层，`available_point_count()` 的默认实现是一行减法：`total_point_count() - deleted_point_count()`。`total_point_count` 包含所有软删除点，`deleted_point_count` 是 `deleted` 位图里置位的数量。所以「可用」在这里只排除了软删除点，不排除延迟点——这与上一页延迟机制的定义一致：延迟点已经写入、只是暂不可见，但它从未被删除，所以在 tracker 眼里仍然「available」。真正的可见性过滤发生在读路径的 `filter_deferred_and_deleted`，而不是这个计数里。

`PointMappings::available_point_count` 的实现更具体：它把 active 轨与 deferred 轨的四张 BTreeMap 长度加起来。源码注释特意说明「一个被遮蔽的外部 id 会贡献两个槽位，对应它实际占据的两个未标记墓碑的内部 id」——这说明这里的计数是**物理槽位数**，不是「不同外部 id 的个数」。当同一个外部 id 同时有 active 头和延迟头时，它在这个计数里占两份。这与参数命名里的「point」有出入，是排障时要记住的细节。

### `available_point_count_without_deferred` 才是「查询可见点数」

`SegmentReadView::available_point_count_without_deferred` 的公式是 `id_tracker.available_point_count().saturating_sub(deferred_point_count())`。`deferred_point_count` 又在 `read_view/deferred.rs` 里定义为 `total_point_count - deferred_internal_id - deferred_deleted_count`——即水位线以上、且未被删除的行数。两个 `saturating_sub` 是为了在任何中间态下都不会下溢成巨大数。

这个口径才是查询侧需要的「能命中多少点」：既排除了墓碑，又排除了尚未索引、对 `VisibleOnly` 读者隐藏的延迟点。代理段再叠一层 `deleted_deferred_count`：它的 `available_point_count_without_deferred` 先取被冻结段的计数，再减去代理侧删掉的延迟点，把「冻结段里的延迟点」与「优化期间在代理里又删掉的延迟点」合并成一个对外可见数。

### `is_empty` 故意把墓碑算作非空

`Segment::is_empty` 的实现是 `id_tracker.borrow().total_point_count() == 0`。`entry_point.rs` 的注释写得很清楚：段只要含有任何点就算非空，哪怕全被删除——因为删除版本在恢复时可能重要，光靠「可用点数」判断不可靠，代理段的情况下更是如此。payload 索引类型、存储类型都不参与这个判断。

这条口径保护了一个关键场景：holder 的 `remove_segment_if_not_needed` 在清理临时段时，只有在「还有别的 appendable 段 + 临时段为空 + 是原始段」三个条件同时成立时才真正删除段。若一个段只剩墓碑，`is_empty` 为 false，它会被保留——这些墓碑版本在 WAL 重放或崩溃恢复时是判断「哪些删除已经生效」的依据，丢掉就会让已删数据复活。

### 三个计数的消费点各不相同

| 计数 | 主要消费者 | 用途 |
|---|---|---|
| `available_point_count` | 向量存储统计、段信息展示 | 排除墓碑后的点数，含延迟点 |
| `deleted_point_count` | `VacuumOptimizer::littered_ratio_segment` | 算垃圾比例，决定是否重建 |
| `available_point_count_without_deferred` | 采样搜索、`fill_query_context`、scroll | 真正可命中的点数，决定采样预算 |
| `is_empty` | holder 的段摘除判断 | 决定临时段能否安全删除 |

`segment_search.rs` 的 `execute_batch_search` 把 `available_point_count_without_deferred` 与查询上下文里的全局可用点数一起喂给 `sampling_limit`，决定 `ef` 要放大多少；`fill_query_context` 则把每个段的这个值累加到 `QueryContext`，供跨段预算分配。选 `available_point_count` 会高估可命中的点数（把延迟点算进去），让采样预算偏小、召回下降——这正是「without_deferred」这个后缀存在的理由。

<figure class="wiki-viz" data-viz="qdrant-point-counts-matrix" data-kind="matrix-grid" data-title="三种点数与段处置的矩阵：存活多保留、删除多清理、空段摘除"></figure>

## 数据结构长什么样

### 四个计数的定义对照

| 方法 | 定义位置 | 公式/来源 | 删除点 | 延迟点 |
|---|---|---|---|---|
| `total_point_count` | id tracker trait | 映射槽位总数 | 计入 | 计入 |
| `available_point_count` | id tracker trait | `total - deleted` | 排除 | 计入 |
| `deleted_point_count` | id tracker trait | 删除位图置位数 | — | 视是否置位 |
| `deferred_point_count` | SegmentReadView | `total - cutoff - deferred_deleted` | 排除已删延迟 | 就是它 |
| `available_point_count_without_deferred` | SegmentReadView | `available - deferred_point_count` | 排除 | 排除 |
| `is_empty` | SegmentEntry | `total == 0` | 计入（非空） | 计入 |

一张表就能看出：从 `total` 到 `without_deferred`，排除的东西逐层增加，而 `is_empty` 走的是完全相反的「 widest」口径——连墓碑都算数。

### 延迟删除计数为什么需要单独维护

`deferred_point_count` 公式里的 `deferred_deleted_count` 是 `PointMappings` 额外维护的账：水位线及以上被置删除位的槽位数。如果每次算可见延迟点都重扫删除位图，段越大越贵，所以映射在切水位线时用 `count_ones()` 统计一次，之后每次在延迟区置删除位加一、从墓碑恢复减一。测试 `deferred_deleted_count_matches_deleted_bits` 断言这个增量账与直接扫描位图一致。代理段的 `deleted_deferred_count` 是同一类账的第二层，记的是优化期间在代理里删掉的延迟点。

### 双轨映射下的 active 与 deferred 两套计数

`PointMappings` 的四张 BTreeMap 里，`external_to_internal_num` 与 `external_to_internal_uuid` 存 active 头，`external_to_internal_num_deferred` 与 `external_to_internal_uuid_deferred` 存延迟头。`available_point_count` 把四张长度相加，注释明确这是「未墓碑的内部 id 数」而非「不同外部 id 数」：一个被 `shadowed` 位图标记的外部 id，它的 active 头与延迟头各占一个未墓碑槽，因此贡献 2。这与查询侧「一个外部 id 只出现一次」的语义不同——后者靠 `WithDeferred` 读者按 `shadowed` 去重，而计数不去重。排障时若拿这个计数去估算「去重后的点数」，在高延迟写入的段上会系统性偏高。

### `SegmentInfo` 与 size_info 里的计数呈现

`SegmentReadView::info()` 把计数切成两组：`num_points` 走 `available_point_count_without_deferred`（查询可见点数），`num_deleted_vectors` 则取 id tracker 的 `deleted_point_count`；`size_info` 是它的轻量版，跳过 schema 等字段以加快统计。这里的分组很有讲究——对外报表里「这个段有多少点」应该回答「用户查得到多少」，所以走 without_deferred；而「删了多少」单独成列，供运维判断垃圾比例。把两者混成一列会让报表在延迟导入期间显示虚高的点数。

### 三种计数的口径关系图

从物理行号出发：`total_point_count` 是所有行；删掉的行构成 `deleted_point_count`；剩下的「活行」是 `available_point_count`。活行里行号越过水位线的部分是 `deferred_point_count`；剩下的才是 `available_point_count_without_deferred`。这条链上每一步都是减法，且都用 `saturating_sub` 兜底。

注意「活行」在双轨映射里可能一个外部 id 占两行（active 头 + 延迟头），所以 `available_point_count` 是槽位数，不等于「外部 id 的去重数」。真正需要去重的是 `WithDeferred` 读者，它靠 `shadowed` 位图剔除被遮蔽的 active 头，但这个去重不反映在计数里。

<figure class="wiki-viz" data-viz="qdrant-point-counts-promote-steps" data-kind="step-machine" data-title="从删点累积到 vacuum 选中重建的推进：计数越过阈值后优化器才动手"></figure>

## 怎么实现的

### 从 id tracker 读到基计数

`Segment::available_point_count` 与 `deleted_point_count` 都直接转发给 `id_tracker.borrow()` 的同名方法；`is_empty` 读 `total_point_count()`。这些是最便宜的计数——id tracker 在内存里维护删除位数，读一次是 O(1)。`PointMappings::available_point_count` 把四张 BTreeMap 的 `len()` 相加，同样是 O(1)。

### 从段视图推算可见点数

`available_point_count_without_deferred` 与 `deferred_point_count` 定义在 `SegmentReadView` 上，需要 `with_view` 借出读视图才能算。它们读水位线（`id_tracker.deferred_internal_id()`）与延迟删除计数，做两次 `saturating_sub`。这个计算比基计数稍贵，但它反映的是「查询真正能看到多少点」，所以采样与预算路径愿意付这点成本。

### 代理段的二次扣减

`ProxySegment::available_point_count_without_deferred` 先取被冻结段的计数，再 `saturating_sub(self.deleted_deferred_count)`。因为优化期间新删除的延迟点只记在代理里、`deleted_deferred_count` 专门记这个数，两层相加才得到 holder 视角的完整值。`size_info` 与 `deleted_point_count` 也做类似合并——代理对外呈现的是「冻结段 + 代理增量」的合力，而不是任一单方。

### vacuum 优化器用点数算垃圾比例

`VacuumOptimizer::littered_ratio_segment` 用 `deleted_point_count() as f64 / total_point_count() as f64` 算点级垃圾比例，并要求 `total_point_count >= min_vectors_number` 且比例大于 `deleted_threshold`。`littered_vectors_index_ratio` 则从每个已索引命名向量的 `indexed_vector_count - available_vector_count` 算索引级删除比例，取最坏的一个。两条判据分别覆盖「整个段墓碑多」和「某路索引墓碑多」。被选中的段交给优化器重建，重建后的新段里墓碑行被丢弃，计数随之归零。

### 采样搜索用可见点数定预算

`execute_batch_search` 把 `available_point_count_without_deferred()` 作为段级点数，与 `QueryContext` 里累加的全局点数一起传给 `sampling_limit`。采样搜索会按「每段可见点数 / 全局点数」的比例决定从这个段取多少候选，`ef` 也会参照这个数放大。若用错口径（把延迟点算进去），预算会被摊薄到还没建图的点上，实际命中率下降。这是「计数影响正确性」而非「只影响报表」的直接例子。

### holder 用 is_empty 决定能否摘除段

`remove_segment_if_not_needed` 在清理临时段时检查三个条件：holder 里还有别的 appendable 段、临时段 `is_empty()` 为真、临时段是原始段。三者都成立才真正删除。注意它用的是 `is_empty`（total == 0），不是 `available_point_count == 0`——一个只剩墓碑的段 available 为 0 但 total 非 0，会被保留，从而保住删除版本信息。这与 f04 的「删除版本在恢复时有用」是同一条纪律的两端。

<figure class="wiki-viz" data-viz="qdrant-point-counts-empty-diff" data-kind="state-diff" data-title="优化摘除空段前后集合规模的变化：全删段保留墓碑与真正在空段被移除的差别"></figure>

## 一次操作里数据怎么变

拿一个段做连续删除，看四个计数怎么变（假设初始 10 个点，水位线设在第 8 行，删掉行 0、1、8）。这个例子的意义不止于看数字变化——它把「墓碑」「延迟」「可见」三种状态放在同一张表里，展示每一步操作分别牵动哪一层计数。理解这张表，就理解了为什么集合诊断面板上「点数」「删除数」「采样命中数」三个数字会在删除延迟区点时朝不同方向走。

| 步 | 动作 | total | deleted | available | without_deferred |
|---|---|---|---|---|---|
| 0 | 初始 | 10 | 0 | 10 | 8 |
| 1 | 删行 0 | 10 | 1 | 9 | 7 |
| 2 | 删行 8（延迟区） | 10 | 2 | 8 | 8 |
| 3 | 重写一个新点 | 11 | 2 | 9 | 9 |
| 4 | vacuum 重建 | 9 | 0 | 9 | 9 |

第 2 步最值得看：删的是延迟区的行 8，deleted 加一，`deferred_point_count` 因为 `deferred_deleted_count` 加一而减一，两者在 `without_deferred` 的减法里互相抵消，可见点数保持不变——删掉一个本来对查询不可见的延迟点，不会减少可见点数，这正是口径正确的表现。反过来说，如果这里用的是 `available_point_count`（含延迟点），你会看到它从 8 掉到 7，误以为「删点让可见数变少了」，其实少的是不可见的那部分。

第 3 步新点写入行号 11、在可见区，`available` 与 `without_deferred` 同时加一；若写入的是同一个外部 id 且落在延迟区，active 头会被延迟头遮蔽，`available_point_count` 作为槽位数反而加一，而 `without_deferred` 保持不变——这是双轨映射「物理槽位」与「逻辑可见点」又一次分道扬镳。第 4 步重建后墓碑行被丢弃，`total` 降到 9，所有口径归一。

vacuum 的判据也跟着这组数走：第 1 步 deleted/total = 0.1，第 2 步 = 0.2，若 `deleted_threshold` 设为 0.2 且 `min_vectors_number` 足够低，第 2 步就跨过了阈值——但注意分子用的是 `deleted_point_count`、分母用的是 `total_point_count`，都不是「可见点数」。用错分母（比如拿 `available_point_count`）会算出偏高的比例，让 vacuum 过早重建。

### 三个「空」的含义

| 场景 | total | available | is_empty | holder 动作 |
|---|---|---|---|---|
| 全新空段 | 0 | 0 | true | 可被摘除 |
| 全删段 | N | 0 | false | 保留（墓碑有恢复价值） |
| 只剩延迟点 | N | N | false | 保留，等优化建图放出 |

只有第一种才满足 `remove_segment_if_not_needed` 的摘除条件。「全删段不算空」看似反直觉，却是删除语义正确性的保障——如果你用 `available_point_count == 0` 去判断并删掉它，WAL 重放时会以为那些删除从未发生。

## 关键取舍

### 取舍一：计数分层，而不是一个「可见点数」走天下

四个口径分别服务统计、优化、查询、回收四条路径。好处是每条路径拿到正是它需要的数，坏处是 API 表面变复杂，调用方必须选对方法——`available_point_count` 与 `available_point_count_without_deferred` 只差一个后缀却差一个延迟区。源码用命名和方法签名把这份复杂性显式化，而不是藏在某个「智能」计数里。

### 取舍二：is_empty 用最宽口径

用 `total == 0` 而不是 `available == 0`，牺牲了「早点回收墓碑段」的空间收益，换回恢复正确性。代价是大量全删段会滞留到下一次 vacuum 才被清理——这是用磁盘换安全的默认选择。

### 取舍三：延迟删除单独记账

`deferred_deleted_count` 和代理的 `deleted_deferred_count` 让 `deferred_point_count` 不必重扫位图，用增量维护换 O(1) 计算。代价是多了一份可能与位图不一致的账，源码用测试和双重删除保护来兜底。任何增量计数都要回答「谁保证它和真值同步」。

### 取舍四：可见点数参与采样预算

把 `without_deferred` 喂给 `sampling_limit`，让采样预算基于「真正能命中的点数」而非「磁盘上的行数」。好处是延迟导入期间召回不塌陷，代价是采样路径要读 `SegmentReadView`、算减法，比读一个缓存的基计数贵一点。

## 边界与常见误解

**误解一：以为 `available_point_count` 是用户能查到的点数。** 不是。它只排除软删除点，仍包含延迟点；查询可见点数是 `available_point_count_without_deferred`。

**误解二：以为 `is_empty` 等价于 `available_point_count == 0`。** 不等价。全删段 available 为 0 但 `is_empty` 为 false，holder 因此不会把它当空段摘除。

**误解三：以为 `available_point_count` 是「不同外部 id 的个数」。** 在双轨映射里，同一外部 id 的 active 头和延迟头各占一个槽，`PointMappings::available_point_count` 把四张映射的长度相加，算的是槽位数。

**误解四：以为删掉一个延迟点会减少可见点数。** 不会。延迟点本来对 `VisibleOnly` 读者不可见，删它只增加 `deferred_deleted_count`、同时减少 `deferred_point_count`，两者在 `without_deferred` 公式里互相抵消。

**误解五：以为这些计数是精确实时值。** 代理段下它们是「冻结段 + 代理增量」的合并视图，且 `deleted_vector_count` 的文档明确说「可能不精确」；优化与 flush 的中间态里，计数反映的是那一刻的结构状态，不是最终落盘状态。

**误解六：以为 vacuum 的删除比例用的是可见点数做分母。** 不是。`littered_ratio_segment` 用 `deleted_point_count / total_point_count`，分子分母都含墓碑行，而不是用 `available_point_count`。用可见点数做分母会把延迟段也算成高垃圾比。

**误解七：以为 `available_point_count_without_deferred` 是缓存好的字段。** 它是 `SegmentReadView` 上现算的方法，走两次 `saturating_sub`，需要借出读视图才能调用；不像 `available_point_count` 那样在 id tracker 上 O(1) 可读。采样路径愿意付这点成本，是因为它要的是查询可见口径。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/entry/entry_point.rs` | `available_point_count` | 排除墓碑、含延迟点的基计数 |
| `lib/segment/src/entry/entry_point.rs` | `is_empty` | `total == 0`，全删段非空 |
| `lib/segment/src/id_tracker/id_tracker_base/trait_def.rs` | `total_point_count` | 含墓碑的槽位总数 |
| `lib/segment/src/id_tracker/point_mappings.rs` | `available_point_count` | 四张映射长度相加 |
| `lib/segment/src/segment/read_view/deferred.rs` | `deferred_point_count` | 水位线与延迟删除数推出的可见延迟点 |
| `lib/shard/src/optimizers/vacuum_optimizer.rs` | `littered_ratio_segment` | 用删除比例决定是否重建 |
| `lib/collection/src/collection_manager/segments_searcher/segment_search.rs` | `available_point_count_without_deferred` | 采样搜索的可见点数来源 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`SegmentEntry` 的计数接口、id tracker 的删除位图与真空优化器的出处。
- [Qdrant 优化器文档](https://qdrant.tech/documentation/guides/optimize/)：segment 优化、vacuum 阈值与索引重建的背景。
- [Qdrant 存储概念文档](https://qdrant.tech/documentation/concepts/storage/)：段、墓碑与点计数的组织方式。

## 与主核 / AI 的关系

主核（`engine/db/`）同样要为「统计、优化、查询、回收」提供不同的点计数，这一页有五条经验。

1. **一个实体可以有多种合法计数口径。** 把口径做成显式方法，而不是一个模糊的「count」，让每条路径拿它真正需要的数。给 agent 设计统计接口时，名字要能区分「含墓碑/不含墓碑/含未索引」。

2. **「空」的定义要按最保守的场景选。** qdrant 用 `total == 0` 保住墓碑版本，宁可晚回收也不误删。给 agent 写清理任务时，删除判定要问「丢掉它会不会让恢复逻辑出错」。

3. **派生计数用增量维护就要配一致性检查。** `deferred_deleted_count` 用测试断言与位图一致。给 agent 写缓存计数时，必须同时写「缓存与真值对齐」的验证，否则中间态会静默漂移。

4. **可见性计数要参与预算计算。** 采样搜索用 `without_deferred` 定 `ef`，避免把预算浪费在查不到的点上。给 agent 设计采样/限流时，用「真正可命中的量」做分母，而不是磁盘总量。

5. **计数口径写进注释和命名。** 每个方法旁边都标注「includes soft deleted / excludes deferred」这类说明，因为差一个后缀就是不同的正确性语义。给 agent 写 API 文档时，计数类字段的口径比数值本身更值得写清楚。
