---
project: vespa
feature: distance-threshold
title: distanceThreshold：距离阈值与结果截断
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/prelude/query/NearestNeighborItem.java
    symbols: [NearestNeighborItem, distanceThreshold, setDistanceThreshold, getDistanceThreshold, toProtobuf]
  - path: searchlib/src/vespa/searchlib/query/tree/termnodes.h
    symbols: [HnswParams, get_distance_threshold, distance_threshold]
  - path: searchlib/src/vespa/searchlib/queryeval/nearest_neighbor_blueprint.cpp
    symbols: [convert_distance_threshold, _distance_heap, set_matching_phase, distance_threshold]
  - path: searchlib/src/vespa/searchlib/queryeval/nearest_neighbor_distance_heap.h
    symbols: [NearestNeighborDistanceHeap, set_distance_threshold, distanceLimit, used, _priQ]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp
    symbols: [top_k_by_docid, get_neighbors, distance_threshold, find_top_k]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_single_best_neighbors.cpp
    symbols: [get_neighbors, distance_threshold, peek]
---

# distanceThreshold：距离阈值与结果截断

## 先讲个场景

你用 `nearestNeighbor(embedding, q)` 查相似图片，加上 `{distanceThreshold:0.15}` 想把"不太像"的结果挡掉。预期很朴素：返回的距离都不超过 0.15。但线上出现两件怪事。第一，有时返回数远少于 `targetHits`——你以为阈值只是"过滤掉远的"，系统却真的只给了三条。第二，同一个查询在第一阶段排序里能看到某篇文档，到了第二阶段排序，这篇文档却不再算命中——阈值好像"变小了"又被"恢复"了。

这两件事的答案藏在两处不同的代码里。第一处是 `HnswSingleBestNeighbors::get_neighbors`：它先把候选堆截到 k，再逐个跳过 `hit.distance > distance_threshold` 的项，于是返回数可以少于 k——阈值是第二道闸，且作用在截断之后。第二处是 `NearestNeighborBlueprint::set_matching_phase`：一阶段匹配时距离堆由迭代器动态调低（"堆满了又来一篇更近的，就把最差的那条阈值降下来"），进入后续相位时又被重设为原始阈值；源码注释明说这是为了保证一阶段认为命中的文档在后续相位仍算命中。这一页把 `distanceThreshold` 从查询项一路追到最终截断：它怎么被换算、存在哪儿、在搜索期怎么被动态收紧、最后又怎么和 k 一起决定返回集。读懂之后你会明白，为什么它叫"阈值"却不是简单的"距离小于 X 就返回"，以及为什么按距离分布调它比按固定比例调更靠谱。

## 一句话职责

`distanceThreshold` 是最近邻查询的距离上限：查询项上默认 `Double.POSITIVE_INFINITY`（不限），经 `convert_distance_threshold` 换算到实际度量空间后存入蓝图的 `_distance_heap`；一阶段匹配中堆会随更近候选动态调低阈值，图搜索收尾时 `get_neighbors` 先按 k 截断再按阈值过滤，最终返回数因此可能少于目标数。

## 机制是什么

### 阈值是第二道闸，作用在 k 截断之后

`HnswSingleBestNeighbors::get_neighbors` 的实现不到二十行：先 `while (_candidates.size() > k) _candidates.pop()` 把堆压到 k 个，再遍历 `peek()`，跳过距离超过阈值的项，其余 `emplace_back(hit.docid, hit.distance)`。顺序很关键——**先按个数截，再按距离筛**。若堆里第 k 名的距离已经超过阈值，那 k 个里有若干会被丢掉，最终返回数就少于 k；反过来若阈值宽松，所有 k 个都通过，返回恰好 k 条。两道闸的先后不能交换：先按距离筛再按 k 截，得到的是"阈值内最近的 k 个"，而当前实现是"最近的 k 个里阈值内的"——在阈值宽松时两者相同，在阈值严格时当前实现会更早丢掉那些"第 k+1 名但距离合格"的候选。理解这个顺序，才能解释"为什么给了阈值反而少返回"。

### 默认值是正无穷，不是零

`NearestNeighborItem` 把 `distanceThreshold` 声明为 `double distanceThreshold = Double.POSITIVE_INFINITY`，`setDistanceThreshold` 只是简单赋值，`toString` 与 `discloser` 只在它不是无穷时才输出。`toProtobuf` 也只在不是无穷时写 `setDistanceThreshold`——这个判断与 f37/f33 里可空 `Double` 的模式不同：距离阈值用基本类型加哨兵值表达"未设"，因为无穷在距离语义里天然表示"不设限"。C++ 侧 `NearestNeighborTerm::get_distance_threshold()` 用 `value_or(infinity)` 解码，Java 的无穷哨兵与 C++ 的 optional 在此对齐。排障时若日志里看不到 distanceThreshold 字段，说明它就是默认的无穷，不是"忘了配"。

### 阈值要先换算到度量空间

蓝图构造时 `convert_distance_threshold(hnsw_params.distance_threshold, *_distance_calc)` 做一次转换：若传入值小于 `double` 最大值，调 `distance_calc.function().convert_threshold(distance_threshold)`，否则保留最大值。为什么需要换算？用户写的阈值是按某种度量表达的（比如余弦相似度或平方欧氏距离），而图搜索内部用的距离函数可能是另一种尺度——`convert_threshold` 把用户尺度映射到内部尺度，保证 `hit.distance > threshold` 的比较是在同一个空间里做的。这一步发生在蓝图构造期，一次换算、后续所有比较都用换算后的值。若度量类型选错，换算会把阈值映射到一个意外区间——这是"阈值好像没生效"的一类隐蔽原因。

### 距离堆：一阶段动态调低，后续相位恢复

`NearestNeighborDistanceHeap` 是一个最多装 k 个距离的优先队列，加一个原子存的距离阈值。构造时阈值是无穷、`_priQ` 预留 maxSize 容量。`used(distance)` 是动态调整入口：堆没满就 push；满了且新距离比堆顶（当前最差）更近就替换堆顶并 `adjust()`；一旦堆满 k 个，就把阈值原子更新为堆顶距离（只降不升，因为堆顶只会越来越小）。`distanceLimit()` 读当前阈值，`set_distance_threshold()` 写回原始值。这就是源码注释描述的机制："一阶段匹配时距离堆由迭代器调整，来了一篇距离更近的文档就把阈值降低"。代价是阈值在相位间会变——所以 `set_matching_phase` 在相位不是 FIRST_PHASE 时调 `_distance_heap.set_distance_threshold(_hnsw_params.distance_threshold)`，把阈值恢复成原始值，保证后续相位与一阶段看到同样的命中集合。

### 搜索期有两处阈值消费者

换算后的阈值有两条去处。其一，蓝图构造时 `_distance_heap.set_distance_threshold(_hnsw_params.distance_threshold)`，供一阶段匹配的迭代器动态维护；其二，`perform_top_k` 把 `distance_threshold` 作为实参传给 `find_top_k` 或 `find_top_k_with_filter`，后者经 `top_k_by_docid` 一路传到 `get_neighbors`。前者管"搜索过程中哪些文档算命中"，后者管"收尾时哪些候选被返回"。两处用同一个换算值，但生效时机不同：一个在迭代中，一个在结果截断时。把两者混为一谈，就会误以为"调低距离堆阈值就能多返回结果"——实际上 `get_neighbors` 仍用原始换算值筛，动态调低只影响一阶段的命中判定。

### 它不解决什么

距离阈值不控制探索深度——那是 `targetHits`、`explorationSlack` 与 `filter-first` 的事。它不改变排名——`get_neighbors` 返回的候选仍由一阶段排序表达式重新打分。它不是硬下限：`targetHits` 没凑够时不会自动放宽阈值去补数，返回少就少。它也不保证跨相位一致——这正是 `set_matching_phase` 要恢复阈值的原因；若没有恢复，后续相位看到的命中集会与一阶段漂移。

### 上下游是谁

上游是 `NearestNeighborItem` 的 `distanceThreshold` 字段。中间经 protobuf 到 `NearestNeighborTerm`，由蓝图 `convert_distance_threshold` 换算并存入 `_hnsw_params`。下游有两条：距离堆（一阶段动态阈值）与 `get_neighbors`（结果截断）。邻居是 f33 的 `approximate_threshold`（其实是过滤命中率下限）与 f37 的 `filter_first_upper_limit`（也是命中率判据）——这三者名字里都有 threshold，只有 `distanceThreshold` 真正是距离阈值，另外两个都是命中率。这个命名陷阱是本组页面反复强调的重点。

<figure class="wiki-viz" data-viz="vespa-distthresh-two-gates" data-kind="flow-chart" data-title="k 截断与距离阈值两道闸：先按个数截再按距离筛"></figure>

## 数据结构长什么样

### 查询项上的哨兵值

```java
private double distanceThreshold = Double.POSITIVE_INFINITY;
public double getDistanceThreshold() { return this.distanceThreshold; }
public void setDistanceThreshold(double threshold) { this.distanceThreshold = threshold; }
```

用 `double` 加无穷哨兵，与 f33/f37 里可空 `Double` 形成对照：距离阈值是连续量且无穷有明确语义，不需要区分"设了无穷"与"没设"；探索参数则因为"显式设 0"有意义才用包装类型。`toProtobuf` 的 `if (distanceThreshold != Double.POSITIVE_INFINITY)` 保证默认查询不携带这个字段，protobuf 解码侧 `value_or(infinity)` 兜底——两端用无穷对齐。一个边界：如果用户显式写 `distanceThreshold: Infinity`，protobuf 不会写这个字段，语义仍是"不限"，与显式设一个大有限值（会被写进 protobuf 并触发换算）不同。

### 蓝图的距离堆

```cpp
class NearestNeighborDistanceHeap {
    std::mutex                                            _lock;
    size_t                                                _size;
    std::atomic<double>                                   _distance_threshold;
    vespalib::PriorityQueue<double, std::greater<double>> _priQ;
};
```

`_priQ` 用 `std::greater<double>` 做比较器——这是个**小顶堆**，堆顶是当前 k 个里最小的距离？注意 `used()` 里 `else if (distance < _priQ.front())` 才替换堆顶，说明 `front()` 返回的是"最差"的距离（最大），否则逻辑反了。`vespalib::PriorityQueue` 的比较器语义需要留意：这里的效果是堆顶保存 k 个中最大的距离，`distance < front()` 表示新候选更优、替换最差。线程安全靠 `_lock` 保护 `_priQ`，阈值本身用原子存，读阈值不需加锁——多个搜索迭代器可并发往同一个堆里 `used()`，`distanceLimit()` 随时可读。这是一种典型的"共享 K 紧堆"设计：多个迭代器各自扫不同的文档，共同维护一个全局的距离上限，用来剪枝。

| 结构 | 字段 | 作用 |
|---|---|---|
| `NearestNeighborItem` | `double distanceThreshold` | 查询项声明，默认无穷 |
| `HnswParams` | `optional<double> distance_threshold` | protobuf 解码后的可选值 |
| `NearestNeighborBlueprint` | `_distance_heap` / `_hnsw_params.distance_threshold` | 动态阈值与原始阈值两份状态 |
| `NearestNeighborDistanceHeap` | `_priQ` / `_distance_threshold` | k 紧堆与原子距离上限 |

### 两份阈值的生命周期

原始换算阈值在蓝图构造时算一次，写进 `_hnsw_params.distance_threshold`，并用来初始化 `_distance_heap`。此后 `_distance_heap` 会在一阶段被 `used()` 动态调低，而 `_hnsw_params.distance_threshold` 保持不动。进入后续相位时 `set_matching_phase` 把堆的阈值恢复成原始值——源码注释解释：一阶段里阈值被迭代器降低过，若后续相位继续用这个降低值，会漏掉一阶段认为命中但距离略远的文档；恢复原始值保证两个相位的命中判定一致。两份阈值的分岔与合并，是这一页最容易被忽略的状态变化。

### 候选堆与最终列表

`SearchBestNeighbors`（`HnswSingleBestNeighbors` / `HnswMultiBestNeighbors`）内部是 `NearestPriQ` 候选堆。`get_neighbors` 先截堆到 k，再遍历 `peek()` 过滤距离——返回的是 `std::vector<Neighbor>`，每个元素只有 `docid` 与 `distance`。`top_k_by_docid` 最后按 docid 排序（`NeighborsByDocId`），所以最终列表的顺序不是距离序，而是文档号序；距离信息随元素返回供排序阶段读取。这个排序决策与 f37 一致：图搜索负责产出候选集，顺序交给下游排序框架。

### 阈值在两处消费的对照

| 消费者 | 时机 | 阈值来源 | 作用 |
|---|---|---|---|
| `NearestNeighborDistanceHeap` | 一阶段迭代中 | 原始值 + `used()` 动态降低 | 决定哪些文档算命中 |
| `get_neighbors` | 图搜索收尾 | 原始换算值（不变） | 决定哪些候选被返回 |

两处用同一个初始换算值，但前者会变、后者不变。这个差异解释了"为什么一阶段命中数可能多于最终返回数"——一阶段阈值被降低后收下了一批候选，收尾时仍用原始阈值筛，远的那些被丢弃。

## 怎么实现的

### 第一步：查询项接收并下发

`setDistanceThreshold(double)` 简单赋值，`getDistanceThreshold()` 返回该值，默认无穷。`toString` 在不是无穷时输出 `distanceThreshold=<值>`，`discloser.addProperty` 同理。`toProtobuf` 在不是无穷时调 `builder.setDistanceThreshold(distanceThreshold)`——注意这个方法签名是 `setDistanceThreshold`，与 C++ 蓝图内部那个同名方法分属不同类。下发后，C++ 侧 `NearestNeighborTerm::get_distance_threshold()` 用 `value_or(std::numeric_limits<double>::infinity())` 解码，与 Java 的无穷哨兵对齐。这条链没有 f33/f37 的 `value_or` 合并逻辑——距离阈值只有查询项一个来源，不读 rank profile 的全局默认。

### 第二步：蓝图构造期换算一次

`NearestNeighborBlueprint` 构造函数把 `hnsw_params.distance_threshold` 交给 `convert_distance_threshold`：若传入值小于 `double` 最大值，调 `distance_calc.function().convert_threshold(...)`，否则保留最大值。换算发生在构造期而非每次搜索，因为距离函数类型在蓝图构造时已确定，换算只需一次。换算结果存进 `_hnsw_params.distance_threshold`，并立刻 `_distance_heap.set_distance_threshold(...)` 写入距离堆的原子字段。此时距离堆的 `_priQ` 是空的，`distanceLimit()` 返回的就是原始换算阈值。

### 第三步：一阶段迭代中阈值被动态调低

多个搜索迭代器共享 `_distance_heap`，每遇到一篇命中文档就调 `used(distance)`：堆未满则 push；满了且新距离小于堆顶就替换堆顶并 `adjust()`；堆满后若当前原子阈值大于新的堆顶距离，就把它更新成堆顶。效果是随着更近候选不断出现，距离上限单调下降——这在多迭代器并发搜索里是一种有效的剪枝：后来者看到 `distanceLimit()` 变小，可以提前跳过远处文档。锁只保护 `_priQ`，原子量保证阈值读取无锁——这是为了让热路径上的 `distanceLimit()` 足够便宜。

### 第四步：perform_top_k 把原始阈值传进图搜索

`perform_top_k` 按过滤器状态分三路，但无论哪一路，最后两个实参都是 `exploration_slack` 与 `_hnsw_params.distance_threshold`。以无过滤路径为例：`find_top_k(stats, k, df, k + explore_additional_hits, exploration_slack, prefetch_tensors, doom, distance_threshold)`。`find_top_k` 拿读锁后调 `top_k_by_docid`，后者把阈值一路传到 `candidates.get_neighbors(k, distance_threshold)`。注意这里传的是 `_hnsw_params.distance_threshold`（原始换算值），不是 `_distance_heap.distanceLimit()`（动态值）——这是两处阈值不混淆的关键证据。

### 第五步：top_k_by_docid 的两道闸

`top_k_by_docid` 先 `top_k_candidates(...)` 拿到候选堆，再 `candidates.get_neighbors(k, distance_threshold)`，最后按 docid 排序。`HnswSingleBestNeighbors::get_neighbors` 的实现顺序是：先 while 循环把堆截到 k（弹出最差的），再 reserve 结果向量，遍历 `peek()` 的每一项，`if (hit.distance > distance_threshold) continue;`，否则 `emplace_back(hit.docid, hit.distance)`。这就是两道闸的全部代码：个数闸在前，距离闸在后。返回数等于"前 k 个候选中距离不超过阈值的数量"，可能从 0 到 k 不等。

### 第六步：set_matching_phase 恢复原始阈值

`set_matching_phase` 在相位不是 FIRST_PHASE 时调 `_distance_heap.set_distance_threshold(_hnsw_params.distance_threshold)`。源码注释用十几行解释：一阶段匹配时距离堆由迭代器调整，堆满了又来一篇距离更近的文档就把阈值降低；后续相位只用原始阈值、堆不再被迭代器更新，这样才能保证一阶段认为命中的文档在后续相位仍算命中。换句话说，`used()` 的动态调整是一阶段专属的优化，相位切换时要把全局可见的阈值拨回原始值，避免后续相位的判定被一阶段的临时收紧污染。这是一个容易被忽略的状态机：同一个原子量在两个相位里含义不同。

### 第七步：排序阶段读距离但不看阈值

`get_neighbors` 返回的 `Neighbor` 带 `distance` 字段，一阶段排序表达式可以通过排序特征读取它。`NearestNeighborDistanceHeap` 的动态阈值只影响命中集合与收尾截断，排序表达式本身不读阈值——它拿到的是已经筛过的候选集。这意味着调 `distanceThreshold` 改变的是"哪些候选进入排序"，不是"候选怎么排序"；想改排序要动 rank profile。这个分工在 AI 检索调参里很重要：召回阶段的距离阈值与排序阶段的打分函数是两组独立的旋钮。

<figure class="wiki-viz" data-viz="vespa-distthresh-heap-state" data-kind="collection-state" data-title="距离堆随更近候选调低阈值：used 如何收紧原子上限"></figure>

## 一次操作里数据怎么变

设 `targetHits=10`、`distanceThreshold=0.15`（换算后假设仍是 0.15）、候选堆里有 12 篇文档，距离从近到远是 0.02 到 0.40。

1. **构造期**：蓝图算出换算阈值 0.15，`_hnsw_params.distance_threshold=0.15`，`_distance_heap` 的原子阈值也是 0.15，`_priQ` 为空。

2. **一阶段搜索**：迭代器并发命中文档，每篇调 `used(distance)`。堆逐渐装满 10 个最近距离，堆顶（最差）从 0.40 一路降到比如 0.12——因为第 10 名的距离随着更近候选出现而变小。原子阈值随之从 0.15 降到 0.12。`distanceLimit()` 现在返回 0.12，后来者可以用它剪枝。注意这个过程里 `_hnsw_params.distance_threshold` 仍是 0.15。

3. **搜索收尾**：`top_k_candidates` 返回候选堆（10 个最近距离，最差 0.12）。`get_neighbors(10, 0.15)` 先 while 截到 10 个——本来就是 10 个，不变；再遍历 `peek()`，所有 10 个距离都 ≤ 0.12 < 0.15，全部通过。返回 10 条。

4. **换个阈值**：若用户设的是 0.08，换算后阈值 0.08。一阶段堆仍装满 10 个（最差 0.12），但原子阈值被 `used()` 降到 0.12——等等，0.12 大于 0.08，`used()` 里 `if (_distance_threshold > _priQ.front())` 会把阈值降到 0.12，但不会降到比 0.08 更低，因为堆顶是 0.12。收尾 `get_neighbors(10, 0.08)` 筛掉距离在 0.08 到 0.12 之间的那些，比如只剩 4 条。返回 4 条——目标 10，实际 4，阈值是第二道闸的直接后果。

5. **相位切换**：一阶段结束后 `set_matching_phase(SECOND_PHASE)` 把 `_distance_heap` 的原子阈值恢复成 0.08（原始换算值），不再是一阶段动态降到中间值。后续相位只用原始阈值，堆也不再被迭代器更新——保证一阶段收下的那 4 篇在二阶段仍算命中。若没有这步恢复，二阶段会用被一阶段降过的阈值（本例里是 0.12），把一阶段认为命中但距离在 0.08～0.12 的文档又算进命中——那反而是放宽了，源码注释描述的是相反方向的问题：堆被降低后，后续相位若继续用降低值，本应命中的文档可能被错误判定。无论方向，恢复原始值让相位间判定一致。

6. **最终列表**：`top_k_by_docid` 按 docid 升序排好这 4 条返回。排序阶段读它们的 `distance` 与一阶段分数重新排名，阈值不再参与。客户端看到的是 4 条按分数排好的结果，完全不知道背后有过 k 截断、距离筛选与相位恢复三步。

整个过程里最值得记住的是**两份阈值的分岔**：一阶段动态阈值会变，原始换算阈值不变；收尾截断用的是后者。把这两份混成一份，就会对"为什么一阶段算命中却没返回"和"为什么相位切换后命中集合变了"这两个问题束手无策。

## 关键取舍

<figure class="wiki-viz" data-viz="vespa-distthresh-drop-curve" data-kind="curve-plot" data-title="阈值收紧时返回数在距离密集区骤降"></figure>

**精度 vs 返回条数。** 阈值收紧能挡掉不太像的结果，提高精度，但直接减少返回数——"少而准"与"多而全"在此直接兑换。与 `targetHits` 不同，阈值不给系统补数的机会：筛掉就是筛掉了，不会为了凑够目标而放宽。

**先截 k 再筛 vs 先筛再截。** 当前实现是"最近的 k 个里合格的"，好处是搜索量由 k 控制、成本可预测；坏处是"第 k+1 名虽然合格却被截掉"。若改成"所有合格的里最近的 k 个"，需要无限扩大候选堆，成本不可控。这是用一点召回确定性换成本确定性。

**动态阈值剪枝 vs 相位一致性。** 一阶段让距离堆随更近候选降低阈值，可以剪掉大量远处文档，是重要的性能优化；代价是阈值成为相位相关的状态，必须在相位切换时恢复。`set_matching_phase` 的恢复逻辑是这条优化的必要配套，不是多余的防御代码。

**哨兵无穷 vs 可空 optional。** 距离阈值用 `double` 加无穷哨兵，省掉了包装类型与 null 判断，但无法区分"显式设无穷"与"没设"——两者语义恰好相同，所以没问题。探索参数用可空 `Double`，因为"显式设 0"与"没设"语义不同。这个对比体现了"按语义选表示"的设计纪律。

## 边界与常见误解

- **以为 distanceThreshold 是"距离小于 X 就返回 X 条"，其实它是第二道闸且作用在 k 截断之后。** `get_neighbors` 先把堆截到 k，再跳过超阈值的项，返回数可以少于 k。想靠调大阈值来"多返回几条"是无效的——多返回要靠调大 targetHits。

- **以为三个 threshold 参数都是距离阈值，其实只有这个是。** `hnsw.approximateThreshold` 是过滤命中率下限（见 f33），`hnsw.filterFirstThreshold` 也是命中率上限（见 f37），只有 `distanceThreshold` 经 `convert_distance_threshold` 换算后在 `get_neighbors` 里按距离筛。名字相同、语义完全不同。

- **以为一阶段的距离堆阈值就是最终截断阈值，其实有两份。** `_distance_heap.distanceLimit()` 在一阶段被 `used()` 动态调低，`get_neighbors` 用的是不变的 `_hnsw_params.distance_threshold`。`set_matching_phase` 在相位切换时把前者恢复成后者，保证相位间判定一致。

- **以为 `convert_threshold` 是简单的单位换算，其实它把用户度量空间映射到内部距离函数空间。** 若度量类型与阈值表达不一致，换算可能把阈值映射到意外区间，表现为"阈值好像没生效"。排查时要看换算后的值，不是查询里写的原值。

- **以为距离阈值参与排序，其实它只管命中与截断。** `get_neighbors` 返回的 `Neighbor` 带距离供排序特征读取，但阈值本身不进排序表达式。改排序要动 rank profile；改召回范围才动阈值。

- **以为显式设 `Infinity` 会下发一个大值，其实 protobuf 不写这个字段。** `toProtobuf` 判断 `!= Double.POSITIVE_INFINITY` 才写，显式无穷与未设走同一条路，C++ 侧 `value_or(infinity)` 兜底。想表达"几乎不限"要设一个明确的大有限值，那才会触发换算与下发。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `container-search/.../prelude/query/NearestNeighborItem.java` | `distanceThreshold` / `setDistanceThreshold` / `toProtobuf` | 查询项哨兵值与下发 |
| `searchlib/.../query/tree/termnodes.h` | `get_distance_threshold` / `HnswParams` | optional 解码与无穷兜底 |
| `searchlib/.../queryeval/nearest_neighbor_blueprint.cpp` | `convert_distance_threshold` / `_distance_heap` | 度量换算与阈值初始化 |
| `searchlib/.../queryeval/nearest_neighbor_blueprint.cpp` | `set_matching_phase` | 相位切换时恢复原始阈值 |
| `searchlib/.../queryeval/nearest_neighbor_distance_heap.h` | `NearestNeighborDistanceHeap` / `used` / `distanceLimit` | k 紧堆与动态阈值 |
| `searchlib/.../tensor/hnsw_index.cpp` | `top_k_by_docid` / `get_neighbors` | 两道闸的调用点 |
| `searchlib/.../tensor/hnsw_single_best_neighbors.cpp` | `get_neighbors` | 先截 k 再按距离筛的实现 |

## 参考

- [Vespa 文档：nearestNeighbor 查询算子](https://docs.vespa.ai/en/reference/query-language-reference.html#nearestneighbor)：distanceThreshold 的语法与语义说明。
- [Vespa 源码：nearest_neighbor_distance_heap.h](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/queryeval/nearest_neighbor_distance_heap.h)：共享 K 紧堆与动态距离上限实现。
- [Vespa 源码：hnsw_single_best_neighbors.cpp](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/tensor/hnsw_single_best_neighbors.cpp)：k 截断与距离截断的先后顺序。

## 与主核 / AI 的关系

距离阈值是召回阶段的精度旋钮：它不改变排序，只决定"哪些候选有资格进入排序"。在 RAG 场景里，它常被用来挡掉语义上明显不相关的片段——但要注意它的代价是返回数减少而不是补数，所以下游若假设"一定会拿到 targetHits 条"，必须能处理返回不足。三个调参要点：阈值要按距离分布定（在距离聚集区微调会导致返回数骤变，见第三张图），不要按固定比例拍；换算后的值才是真值，排查时看内部阈值而非查询原值；它在不同匹配相位有两份状态，相位切换会恢复原始值——这是为了相位间一致性，不是 bug。把它与 f33 的探索松弛、f37 的过滤策略一起看，才能完整回答"带过滤的向量查询为什么返回了这些、没返回那些"。
