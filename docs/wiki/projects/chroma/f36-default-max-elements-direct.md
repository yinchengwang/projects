---
project: chroma
feature: default-max-elements-direct
title: DEFAULT_MAX_ELEMENTS=100：初始容量与小图暴力回退的真相
page_type: feature
schema_version: 2
refs:
  - path: rust/index/src/hnsw.rs
    symbols: [DEFAULT_MAX_ELEMENTS, HnswIndexConfig, new_ephemeral, new_persistent, HnswIndexConfigError, resize, capacity, len, init]
  - path: rust/segment/src/distributed_hnsw.rs
    symbols: [apply_materialized_log_chunk, len_with_deleted, capacity, resize, DistributedHNSWSegmentWriter]
  - path: rust/segment/src/local_hnsw.rs
    symbols: [LocalHnswSegmentReader, query_embedding, len_with_deleted, get_all_ids, get, distance, BinaryHeap]
  - path: rust/worker/src/execution/operators/knn_log.rs
    symbols: [KnnLogInput, Knn, run, BinaryHeap, max_heap, materialize_logs]
  - path: rust/worker/src/execution/orchestration/knn.rs
    symbols: [KnnOrchestrator, batch_distances, try_start_knn_merge_operator]
---

# DEFAULT_MAX_ELEMENTS=100：初始容量与小图暴力回退的真相

## 先讲个场景

你在 chroma 里建一个小集合，只写几十条向量。选型清单告诉你：`DEFAULT_MAX_ELEMENTS = 100`，"元素少于这个阈值时索引不建图、直接线性扫描，省掉建图成本"。于是你很自然地以为源码里有一行 `if len < 100 { brute_force() }`，甚至以为小集合压根不会创建 HNSW 图。

回源码一看，事情不是这样。`rust/index/src/hnsw.rs` 第 13 行的常量上方有个四行注释，说的完全是另一回事：把初始容量设小，是为了防止索引膨胀，膨胀会抬高从 S3 拉取字节数、直接影响查询延迟；代价是 compaction 时更多数据搬移与分配，但 compaction 是后台操作，可以接受。换句话说，`100` 是**初始容量**，不是"不建图的开关"。

那"小集合走暴力扫描"的说法从哪来？仓里确实有两处暴力路径，但触发条件都不是"元素数 < 100"这么简单。第一处在 `LocalHnswSegmentReader::query_embedding`：它算 `delete_percentage = (len_with_deleted - actual_len) / len_with_deleted`，只有 `delete_percentage > 0.2 && actual_len < 100` 才暴力扫；两个条件必须同时满足。第二处在日志算子 `Knn`：尚未并进图的日志本来就用 `BinaryHeap` 线性算距离，和集合大小无关。

这一页要做的事，就是把"100"在 chroma 里的真实身份讲清楚：它是 `new_ephemeral` / `new_persistent` 写进内部配置的 `max_elements`，是容量翻倍策略的起点，是小图删除退化场景里暴力回退的半个条件，而不是构建路径上的分叉开关。你会看到三处用到 100 的代码彼此并不相连，把它们误拼成一条"小索引不建图"的链路，是本页要纠正的核心误解。

## 一句话职责

`DEFAULT_MAX_ELEMENTS` 是 hnswlib 索引的初始容量常量（值 100），由 `HnswIndexConfig::new_ephemeral` / `new_persistent` 写入 `max_elements`，容量不足时由写入路径按 `capacity * 2` 翻倍；它本身不决定是否建图，真正的小图暴力回退发生在 `LocalHnswSegmentReader::query_embedding` 的"删除比例 > 0.2 且实际元素 < 100"双条件处，以及未入图日志的 `BinaryHeap` 线性扫描里。

## 机制是什么

### 它解决什么

**一、给 hnswlib 一个小的初始分配。** `HnswIndexConfig::new_ephemeral(m, ef_construction, ef_search)` 把 `max_elements` 设为 `DEFAULT_MAX_ELEMENTS`，`random_seed` 设为 0，`persist_path` 设为 `None`；`new_persistent` 同样设 100，只多一个 UTF-8 路径。`HnswIndex::init` 把这个值连同 `m`、`ef_construction`、`ef_search` 一起交给 `hnswlib::HnswIndexInitConfig`，hnswlib 据此预分配第零层与邻接表。

**二、把扩容成本从查询路径挪到后台。** 初始容量设小，索引文件就小，查询时从 S3 拉的字节数就少。代价是插入时更频繁触发 `resize`。源码注释明确接受这个取舍：搬运与分配发生在 compaction，而 compaction 是后台操作。这是"对象存储优先"设计取向在一个常量上的落地。

**三、在小图被删除打退化时兜底。** `LocalHnswSegmentReader::query_embedding` 先拿 `len_with_deleted` 与 `len`，算出删除比例。如果比例超过 0.2 且实际元素少于 100，就走暴力分支：遍历 `get_all_ids()` 返回的存活 id，逐个 `get` 出向量、按需归一化、算距离，用 `BinaryHeap` 维护 top-k。注释说得很直接："index is degraded, so we brute force the search"。

**四、覆盖未入图的日志。** `Knn` 算子在 `knn_log.rs` 里对 `materialize_logs` 的结果逐条算距离，同样用 `BinaryHeap` 维护 `fetch` 个最近邻。这条路径与小图无关，是 WAL 与图索引滞后的必然结果——写入先进日志，查询必须同时看日志和图。

### 它不解决什么

**不做"小集合不建图"的分叉。** 全仓 `DEFAULT_MAX_ELEMENTS` 只出现四处：常量定义、`new_ephemeral`、`new_persistent`、两处测试断言。`DistributedHNSWSegmentWriter::from_segment` 判断的是 `segment.file_path` 是否为空，而不是元素数；为空就 `create` 建空图，哪怕最后只写一条。

**不做小图专用的内存布局。** 100 条向量和 10 万条向量用的是同一个 `HnswIndex` 结构、同样四个持久化文件，没有"小索引用裸数组文件"的旁路。

**不估算召回率或延迟。** 暴力回退的 0.2 与 100 是经验阈值，仓里没有用它们推导收益的公式；注释只说"很可能退化"。

**不参与跨段合并。** "每段搜出候选再合并"是 `KnnMerge` 与前端 `fan_out_knn` 的事，`DEFAULT_MAX_ELEMENTS` 不出现在那条链上。

### 上下游是谁

- **上游**：`DistributedHNSWSegmentWriter::from_segment` 从 `InternalHnswConfiguration` 取三件套调 `HnswIndexProvider::create`；`create` 调 `HnswIndexConfig::new_ephemeral` 时把 100 写进 `max_elements`。
- **中间**：`HnswIndexInitConfig.max_elements` → hnswlib 的初始分配；`HnswIndex::capacity()` / `resize()` / `len_with_deleted()` 把容量与长度暴露给写入路径。
- **下游**：写入路径 `apply_materialized_log_chunk` 在 `index_len + 1 > index_capacity` 时翻倍；查询路径 `LocalHnswSegmentReader::query_embedding` 用 `actual_len < 100` 加删除比例决定是否暴力回退。

## 数据结构长什么样

### 常量与四行注释

```
// Setting it to a small value to prevent
// bloating of the index which directly impacts query latency by increasing
// the amount of bytes that need to be fetched from s3. The trade off is that
// there will be more data movement/allocations during compaction which is
// acceptable since compaction is a background operation.
pub const DEFAULT_MAX_ELEMENTS: usize = 100;
```

注释把因果链写全了：小容量 → 索引不膨胀 → S3 拉取字节少 → 查询延迟低；反面是 compaction 搬移多 → 后台操作可接受。这四行是理解这个常量唯一权威的说明，清单里"省掉建图成本"的说法并不在注释里。

### HnswIndexConfig 里的位置

```
pub struct HnswIndexConfig {
    pub max_elements: usize,        // = DEFAULT_MAX_ELEMENTS
    pub m: usize,
    pub ef_construction: usize,
    pub ef_search: usize,
    pub random_seed: usize,         // 恒为 0
    pub persist_path: Option<String>,
}
```

六个字段全是具体值。`new_ephemeral` 与 `new_persistent` 都把 `max_elements` 写死成 100，用户配置没有这个旋钮——对外的 `HnswIndexConfig`（`rust/types/src/collection_schema.rs`）七个 `Option` 字段里没有 `max_elements`，`InternalHnswConfiguration` 也没有。想调初始容量只能改代码，这与 `m` / `ef_construction` / `ef_search` 可从集合配置一路传下来形成对照。

<figure class="wiki-viz" data-viz="chroma-dme-segments" data-kind="array-segments" data-title="DEFAULT_MAX_ELEMENTS=100 作为初始容量的分段布局与 capacity*2 翻倍边界"></figure>

### 长度、容量与删除计数的三个口径

`HnswIndex` 把底层状态拆成三个查询口：`len()` 返回存活元素数，`len_with_deleted()` 返回包含已删除槽位的总数，`capacity()` 返回已分配容量。三者关系大致是 `len() <= len_with_deleted() <= capacity()`。

写入路径用 `len_with_deleted()` 判断扩容，因为删除槽位仍占着分配，不能复用；查询回退路径用 `len()` 作为"实际元素数"，用两者的差算删除比例。把这两个口径混用会得到完全不同的判断——这也是"100 是不是阈值"最容易搞错的地方：写入侧的比较对象是 `capacity`，查询侧才是 `100`，二者没有任何条件语句把它们连起来。

### 暴力回退分支的形状

`LocalHnswSegmentReader::query_embedding` 的暴力分支不长，但每一步都对应一个具体状态：

1. `get_all_ids()` 取 `(valid_ids, _deleted_ids)`，只遍历存活 id。
2. 把 `allowed_offset_ids` 收成 `HashSet`，过滤不在允许集里的 id。
3. `get(*curr_id)` 取出向量，取不到就返回 `QueryError`。
4. Cosine 距离时 `normalize` 向量，其余距离原样用。
5. `distance_function.distance(curr_embedding, embedding)` 算距离。
6. `max_heap` 不满 `k` 就 push，否则只在 `top.measure > curr_distance` 时替换堆顶。
7. `max_heap.into_sorted_vec()` 返回有序结果。

这条路径没有图、没有 ef_search、没有 allowed/disallowed 双数组参数，是纯粹的距离计算加堆维护。它的复杂度是 O(存活元素数 × 维度)，与索引规模线性相关；正因为如此它只被限定在小图场景，大图仍走对数级近似的图游走。

`max_heap` 的排序方向也值得留意：`RecordMeasure` 的 `Ord` 让距离大的排前面，所以 `peek()` 拿到的是当前 top-k 里最远的那个。新候选只有比它更近才替换堆顶，这样堆里始终保留距离最小的 k 条。`into_sorted_vec()` 最后把堆按升序展开，输出与图分支的 `query` 返回顺序一致，调用方才能无差别地把两批结果交给 `KnnMerge`。

### 日志侧的另一个暴力分支

`Knn::run` 在 `knn_log.rs` 里做的是同一类事：`materialize_logs` 把日志记录物化成带 embedding 的 `MaterializedLogRecord`，逐条排除 `DeleteExisting`、按 `SignedRoaringBitmap` 的 Include/Exclude 过滤，算距离后维护 `BinaryHeap::with_capacity(self.fetch)`，最后 `into_sorted_vec()`。测试 `test_overfetch` 用 100 条日志、`fetch=200`，断言只返回 100 条——这里的 100 是测试数据条数，不是常量阈值，别和 `DEFAULT_MAX_ELEMENTS` 混为一谈。

<figure class="wiki-viz" data-viz="chroma-dme-layers" data-kind="layer-graph" data-title="100 这个数字在配置层、索引层与查询层的三份副本及其互不相连的关系"></figure>

## 怎么实现的

### 第一步：create 把 100 写进内部配置

`HnswIndexProvider::create` 调 `HnswIndexConfig::new_ephemeral(m, ef_construction, ef_search)`，后者把 `max_elements` 设为 `DEFAULT_MAX_ELEMENTS`。这一步没有分支：不管集合最终会有 1 条还是 100 万条向量，初始容量都是 100。`HnswIndex::init` 把六个字段交给 hnswlib，`hnswlib::HnswIndex::init` 才真正分配内存。

`new_persistent` 也写 100，但常规 flush 路径用的是 ephemeral 配置，持久路径只体现在 `DistributedHnswInner.prefix_path` 上。`new_persistent` 主要在测试里用来验证字段值，`parameter_defaults` 断言 `config.max_elements == DEFAULT_MAX_ELEMENTS`。

### 第二步：插入时按容量翻倍，而不是按阈值建图

`apply_materialized_log_chunk` 对每条 AddNew/UpdateExisting/OverwriteExisting 记录先 hydrate 出 embedding，然后：

```
let index_len = index.hnsw_index.len_with_deleted();
let index_capacity = index.hnsw_index.capacity();
if index_len + 1 > index_capacity {
    index.with_upgraded(|index| index.hnsw_index.resize(index_capacity * 2))
}
```

初始 100，第一条插入不会触发扩容；第 101 条时 `100 + 1 > 100` 成立，`resize(200)`；再满则 400、800……源码注释写着 "Bump allocation by 2x"。这就是"小容量"的完整代价：前几次扩容频繁，但都发生在 compaction 的写入路径上。

### 第三步：查询侧的两个 100 完全独立

`LocalHnswSegmentReader::query_embedding` 里的 `actual_len < 100` 是一个字面量，不是 `DEFAULT_MAX_ELEMENTS` 常量的引用。它和写入侧的初始容量没有任何引用关系——两处都写 100 纯属数值巧合（或者说设计上的默契），改常量不会改暴力回退阈值。

回退条件是 `delete_percentage > 0.2 && actual_len < 100`。前者要求删除比例超过 20%，后者要求实际元素不足 100。只有"小图 + 大量删除"才回退；一个小但没有删除的图仍走正常 HNSW 查询，一个大但删除比例高的图也走正常查询。

### 第四步：暴力分支与图分支的入参不同

图分支调 `index.query(&embedding, k, allowed_ids, &[])`，带 `allowed_ids` 与空的 disallowed 数组；暴力分支用 `HashSet` 过滤 `allowed_offset_ids`，没有 disallowed 概念。图分支的候选池由 `ef_search` 控制，暴力分支的候选池就是全部存活 id。两者的输出都包装成 `RecordMeasure { offset_id, measure }`，所以调用方看不出走了哪条路。

### 第五步：KnnMerge 把日志与图的结果合起来

`KnnOrchestrator::new` 里，若 `hnsw_reader` 为 `None`，`batch_distances` 初始化为 `vec![Vec::new()]`；否则为空向量。两条任务分别跑 `KnnLogOperator` 与 `KnnHnswOperator`，各自产出 `Vec<RecordMeasure>` 塞进 `batch_distances`。`try_start_knn_merge_operator` 在长度达到 2 时启动 `KnnMergeOperator`，`Merge { k: fetch }` 把两批按距离归并截断到 k。

所以"小集合走暴力扫描"的完整画面是：日志部分永远暴力，图部分在删除退化时暴力，两者结果再归并。元素数本身从不单独决定走哪条路。

### 第六步：缓存与加载路径不碰这个常量

`HnswIndexProvider::fork` 与 `open` 从四文件恢复图时，`load_from_hnsw_data` 只接 `IndexConfig`（维度与距离函数）、`ef_search` 与 `id`，没有 `max_elements` 参数。图大小已经烘在 `data_level0.bin` 等文件里，加载路径不重新分配初始容量。也就是说 100 只在"建一张新图"时出现，一旦图落盘，它就不再参与任何决策。

`new_persistent` 虽然也把 100 写进配置，但常规 flush 路径用的是 ephemeral 配置，持久路径只体现在 `DistributedHnswInner.prefix_path` 上。`parameter_defaults` 测试断言 `new_persistent` 造出的 `config.max_elements == DEFAULT_MAX_ELEMENTS`，还把 `max_neighbors` 部分覆盖成 10 验证其余字段仍是默认——这条测试侧面确认了 100 是构造期常量，不是运行期可调阈值。

<figure class="wiki-viz" data-viz="chroma-dme-trace" data-kind="trace-path" data-title="一次写入与一次查询沿 100 这个数值走过的点与跳过的分支的实际轨迹"></figure>

## 一次操作里数据怎么变

拿一个只写 30 条向量、删掉 10 条的小集合看状态流转。

| 步 | 经过什么 | 产生的状态变化 | 谁持有值 |
|---|---|---|---|
| 1 | `create` → `new_ephemeral` | `max_elements = 100`，`capacity()` 为 100 | 内部 `HnswIndexConfig` |
| 2 | 前 100 条 `add` | 图逐步建起，容量未变 | `HnswIndex` |
| 3 | 第 101 条写入（若继续加） | `resize(200)`，容量翻倍 | 底层 hnswlib 索引 |
| 4 | 删除 10 条 | `len_with_deleted` 不变，`len` 减 10 | 删除标记 |
| 5 | 查询：`delete_percentage = 10/30 ≈ 0.33` | 超过 0.2 | 局部变量 |
| 6 | `actual_len = 30 < 100` | 双条件成立，走暴力分支 | 分支判定 |
| 7 | `get_all_ids()` → 30 个存活 id | 逐个取向量算距离 | `BinaryHeap` |
| 8 | `into_sorted_vec()` | 返回 top-k | `Vec<RecordMeasure>` |

三点值得单独记。第一，第 1 步的 100 与第 6 步的 100 来源不同，一个是常量、一个是字面量；改前者不会改变第 6 步的行为。第二，如果不删除，`delete_percentage = 0`，哪怕只有 3 条向量也走正常图查询——所以"小集合不建图"不成立。第三，日志里的记录不经过这 8 步，它们由 `KnnLogOperator` 单独暴力扫，再与图结果归并。

把这条轨迹摊开看，状态变化集中在三个变量上：`capacity` 只在写入侧翻倍，`len_with_deleted` 记录占过的槽位，`len` 记录当前存活数。查询侧的暴力判定读的是后两者，写入侧的扩容判定读的是前两者。两组判定各取所需，从不在同一行代码里相遇。这正是"100 不是统一开关"的最直接证据——如果它真是全局阈值，写入与查询两侧应该引用同一个常量、在同一处做判断，而不是各写各的。

再想一层：如果第 5 步只有 19 条被删（比例 0.19），条件不成立，查询会走一张已经明显退化的图。这是经验阈值的固有边界——0.2 不是数学推导出来的最优值，只是"删除够多才值得线性扫"的粗略分界。反过来，如果集合有 500 条、删除了 200 条（比例 0.4），也不会回退，因为 `actual_len < 100` 不成立。设计者显然认为大图即使退化也比全表扫描快。这两侧的取舍都写在条件里，读代码时要把两个数字一起看，不能只看其中一个。

## 关键取舍

### 取舍一：初始容量小，换 S3 字节数

**拿到的是**：索引文件更小，查询时拉取字节更少，延迟更低；小集合不会为用不上的容量付出存储与传输成本。

**付出的是**：插入时 `resize` 更频繁，每次翻倍都要重新分配并搬移数据。源码注释把这个代价归给后台 compaction，认为可以接受。**用"查询路径省字节"换掉了"写入路径多搬移"**。

### 取舍二：暴力回退用两个条件的合取

**拿到的是**：只有"小图且删除多"这种图结构确实退化的场景才付线性扫描成本；正常小图仍走图查询，大图即使删除多也不退化到 O(n)。

**付出的是**：阈值 0.2 与 100 都是经验值，没有自适应；一个 99 条、删除 19% 的图仍走可能已退化的图查询。**用"简单可预测"换掉了"按实际退化程度动态判断"**。

### 取舍三：日志永远暴力，图按需暴力

**拿到的是**：WAL 与图索引滞后的问题被自然解决——未并图的日志必须逐条算距离，否则会漏掉最新写入；不需要为少量日志建临时图。

**付出的是**：日志量大时 `KnnLogOperator` 的线性扫描成为瓶颈；`bruteforce_candidate_limit` 等配置是为别的算子准备的，这里没有限额。**用"正确性优先"换掉了"日志侧的可扩展性"**。

## 边界与常见误解

**误解一：以为 `DEFAULT_MAX_ELEMENTS=100` 是"小于 100 不建图"的开关。** 它是初始容量，构建路径没有按元素数分叉；空的 `file_path` 才决定是否 `create` 空图。

**误解二：以为小索引用裸数组文件。** 100 条和 10 万条用同一个 `HnswIndex`、同样四个文件。

**误解三：以为 `delete_percentage > 0.2` 单独就能触发暴力回退。** 还要 `actual_len < 100`，两个条件同时成立才走。

**误解四：以为 `actual_len < 100` 引用了 `DEFAULT_MAX_ELEMENTS`。** 它是 `local_hnsw.rs` 里的字面量 100，两者没有代码引用关系。

**误解五：以为 `len_with_deleted()` 和 `len()` 可以互换。** 扩容判断用前者，删除比例用后者；混用会让扩容提前或回退误判。

**误解六：以为 `test_overfetch` 里的 100 是常量阈值。** 那是测试数据条数，`fetch=200` 时返回 100 条，只说明堆不会超过实际记录数。

**误解七：以为暴力回退也走 `ef_search` 候选池。** 暴力分支遍历全部存活 id，与 `ef_search` 无关。

**误解八：以为日志与图的候选在 `Knn` 里直接拼接。** 它们先各成一批，再由 `KnnMergeOperator` 按距离归并截断到 k。

**误解九：以为加载已有图时还会用 `max_elements` 分配。** `load_from_hnsw_data` 不接这个参数，图大小来自持久化文件，100 只在建新图时出现。

**误解十：以为 Cosine 距离只在日志侧做归一化。** 图分支的 `KnnHnswOperator` 与暴力分支都会在 Cosine 时 `normalize` 查询向量，两侧语义一致。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/index/src/hnsw.rs` | `DEFAULT_MAX_ELEMENTS` | 初始容量 100，四行注释说明 S3 字节数取舍 |
| `rust/index/src/hnsw.rs` | `new_ephemeral` / `new_persistent` | 把 100 写入 `max_elements` |
| `rust/index/src/hnsw.rs` | `resize` / `capacity` / `len` | 扩容与三个长度口径 |
| `rust/segment/src/distributed_hnsw.rs` | `apply_materialized_log_chunk` | `capacity * 2` 翻倍发生在写入路径 |
| `rust/segment/src/local_hnsw.rs` | `query_embedding` | 删除比例 > 0.2 且 `actual_len < 100` 的暴力回退 |
| `rust/worker/src/execution/operators/knn_log.rs` | `Knn::run` | 日志侧 `BinaryHeap` 线性扫描 |
| `rust/worker/src/execution/orchestration/knn.rs` | `try_start_knn_merge_operator` | 两批候选归并截断到 k |

## 参考

- [chroma 官方仓库](https://github.com/chroma-core/chroma)：`rust/index/src/hnsw.rs`、`rust/segment/src/local_hnsw.rs`、`rust/worker/src/execution/operators/knn_log.rs` 是本页所有符号的出处。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：图索引的构建与搜索语义，帮助区分"初始容量"与"是否建图"两个问题。
- [Rust BinaryHeap 文档](https://doc.rust-lang.org/std/collections/struct.BinaryHeap.html)：`into_sorted_vec` 在两条暴力路径里如何把堆变成有序 top-k 结果。

## 与主核 / AI 的关系

主核把索引容量当页内参数，chroma 把它当对象存储字节预算。对 agent 工程的五条启示：

1. **常量注释比名字更可信。** `DEFAULT_MAX_ELEMENTS` 看起来像"最大元素数阈值"，但四行注释说的是初始容量；遇到这种名字要回源码读注释，别按字面推机制。
2. **同一个魔数可能有多处独立来源。** 写入侧常量 100 与查询侧字面量 100 没有引用关系，改一处不会改另一处；排查阈值行为时要分别 grep。
3. **把经验阈值写成条件合取。** 暴力回退要"小图 + 高删除比例"同时成立，避免单一条件过宽；但也意味着阈值无法自适应，要在文档里讲清边界。
4. **滞后数据不建临时索引。** 未并图的日志直接线性扫再归并，用正确性换扩展性；这套模式在 WAL 类系统里很常见。
5. **三个长度口径要在变量名上区分。** `len`、`len_with_deleted`、`capacity` 混用会让扩容与回退判断悄悄出错，值得在代码评审里单独检查。
