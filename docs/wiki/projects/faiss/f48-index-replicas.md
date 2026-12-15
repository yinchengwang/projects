---
project: faiss
feature: index-replicas
title: IndexReplicas 副本广播：完整数据复制、查询切片与写放大
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexReplicas.h
    symbols: [IndexReplicasTemplate, add_replica, remove_replica, syncWithSubIndexes, IndexReplicas]
  - path: faiss/IndexReplicas.cpp
    symbols: [onAfterAddIndex, train, add, search, syncWithSubIndexes, onAfterRemoveIndex]
  - path: faiss/impl/ThreadedIndex.h
    symbols: [ThreadedIndex, addIndex, runOnIndex, indices_, count]
  - path: faiss/impl/ThreadedIndex-inl.h
    symbols: [addIndex, runOnIndex, waitAndHandleFutures, handleExceptions, reset]
  - path: faiss/utils/WorkerThread.h
    symbols: [WorkerThread, add, stop, waitForThreadExit]
  - path: faiss/Index.h
    symbols: [Index, is_trained, ntotal, metric_type]
---

# IndexReplicas 副本广播：完整数据复制、查询切片与写放大

## 先讲个场景

你有一台 8 核机器，库不大——比如 50 万条 128 维向量，单次 `IndexFlatL2::search` 只要十几毫秒——但 QPS 上不去：查询是串行的，8 个核里有 7 个闲着。你想「把索引复制成 4 份，4 个线程各拿一份，同时接查询」。这跟 `IndexShards` 不是一回事：分片是把数据切开、每个线程只搜一片、最后归并结果；你要的副本是**每份都装完整数据**，任意一份都能独立回答任意一条查询。

于是你写 `IndexReplicas reps(d, /*threaded=*/true)`，用 `add_replica` 塞进 4 个已经建好、内容一致的 `IndexFlatL2`，然后像用一个普通索引那样调 `reps.search(n, x, k, distances, labels)`。你很可能会以为它把每条查询广播给 4 个副本再归并——毕竟「副本」这个词听起来就是这个意思。但源码给出的答案正好相反：**它把 n 条查询切成 4 段，第 i 个副本只处理第 i 段查询，结果直接写进调用方缓冲的对应偏移，全程没有归并动作**。每个副本看的是完整数据，只回答分给自己的那几条查询。

这个反差就是这一页最值钱的地方。副本提升的是**查询吞吐**（同一时刻处理更多查询），不是单次查询的延迟；它和分片恰好互补——分片切数据、广播查询、归并结果；副本切查询、复制数据、各答各的。而一旦你想写入，`add(n)` 会被广播到**每一个**副本：4 个副本意味着一次写入要落 4n 条向量，内存也是 4 倍。这就是副本的写放大，也是它只适合「读多写少」的根本原因。这一页沿着 `IndexReplicasTemplate` 的源码，把「复制查询、广播写入、顶层同步」这条链路讲透。

## 一句话职责

`IndexReplicasTemplate<IndexT>` 继承 `ThreadedIndex<IndexT>`，把多个**内容一致、维度一致、度量一致**的子索引包装成一个对外只暴露单一 `search`/`add` 接口的索引：查询按 `ceil(n / count())` 切片分派给各副本线程、结果直接落在全局缓冲；`train`、`add`、`add_with_ids`、`remove_ids` 广播给全部副本，随后 `syncWithSubIndexes()` 把第一个副本的状态镜像到顶层并校验其余副本一致。

## 机制是什么

### 副本与分片是一对镜像机制

把 `IndexReplicas` 和 `IndexShards` 放在一起看，四个维度正好对调：

| 维度 | `IndexShards`（分片） | `IndexReplicas`（副本） |
|---|---|---|
| 数据分布 | 切分到各片，每片只装一部分 | 完整复制到各副本，每份装全量 |
| 查询处理 | 同一批查询广播给所有片 | 查询按 `ceil(n/R)` 切成段分给各副本 |
| 结果处理 | 每片出本地 Top-k，归并成全局 Top-k | 各副本的结果直接写回调用缓冲的对应偏移，无归并 |
| 主要收益 | 降低单次大查询的墙钟延迟 | 提升单位时间内的查询吞吐 |

这张表说明了为什么「副本广播查询再归并」是错的记忆：那是分片的做法。`IndexReplicas::search` 里的注释写得很直白——`Partition the query by the number of indices we have`，按 `ceil(n / 副本数)` 切。它的目标是把**查询负载**摊到多个核上，而不是把一次查询拆开并行。

### 拆成两层：`IndexReplicasTemplate` 只管语义，`ThreadedIndex` 只管线程

`IndexReplicasTemplate` 自己几乎不管理线程，它继承的 `ThreadedIndex<IndexT>` 提供底座：一个 `std::vector<std::pair<IndexT*, std::unique_ptr<WorkerThread>>> indices_` 数组，每个元素是一个子索引指针加一条专属工作线程（当 `threaded=true` 时）。`addIndex` 把索引连同新 `WorkerThread` 一起 emplace 进去，`runOnIndex(f)` 把函数 `f` 提交给每条工作线程执行并等全部完成，`removeIndex` 先 `stop()` 再 `waitForThreadExit()` 才移除。

这层分离很好用：`threaded=false` 时 `indices_` 里的 `WorkerThread` 指针是空的，`runOnIndex` 走顺序分支——同一套副本语义可以退化成单线程，方便调试和对比。但语义层依然做同一件事：查询切片、写入广播、状态同步。

### 顶层状态是从第一个副本抄来的，不是自己算的

`syncWithSubIndexes()` 做两件事：先把第 0 个副本的 `d`、`metric_type`、`is_trained`、`ntotal` 抄到顶层（对二值索引还会走 `sync_d` 把 `code_size` 设成 `d / 8`）；再从第 1 个副本开始逐个断言这四个字段相等，任何一个不等就 `FAISS_THROW_IF_NOT` 抛异常。顶层索引因此不是一个独立计数器，而是一面**始终指向副本集体状态**的镜子。它保证了「从外面看，这一堆副本像一个索引」，但代价是把一致性检查集中在少数几个同步点上。

<figure class="wiki-viz" data-viz="faiss-replicas-relation-graph" data-kind="graph-relate" data-title="副本关系图：顶层 IndexReplicas 与 indices_ 数组中的多份完整索引，边上是真实字段名"></figure>

## 数据结构长什么样

### `IndexReplicasTemplate` 的类骨架

头文件里的声明比想象中短。`IndexReplicasTemplate` 只重写了几个 `IndexT` 的方法，加上两个回调和几个别名：

```cpp
template <typename IndexT>
class IndexReplicasTemplate : public ThreadedIndex<IndexT> {
   public:
    using component_t = typename IndexT::component_t;
    using distance_t = typename IndexT::distance_t;

    explicit IndexReplicasTemplate(bool threaded = true);
    explicit IndexReplicasTemplate(idx_t d, bool threaded = true);
    explicit IndexReplicasTemplate(int d, bool threaded = true);

    void add_replica(IndexT* index) { this->addIndex(index); }
    void remove_replica(IndexT* index) { this->removeIndex(index); }

    void train(idx_t n, const component_t* x) override;
    void add(idx_t n, const component_t* x) override;
    void add_with_ids(idx_t n, const component_t* x, const idx_t* xids) override;
    size_t remove_ids(const IDSelector& sel) override;
    void search(idx_t n, const component_t* x, idx_t k,
                distance_t* distances, idx_t* labels,
                const SearchParameters* params = nullptr) const override;
    void reconstruct(idx_t, component_t* v) const override;
    void syncWithSubIndexes();

   protected:
    void onAfterAddIndex(IndexT* index) override;
    void onAfterRemoveIndex(IndexT* index) override;
};

using IndexReplicas = IndexReplicasTemplate<Index>;
using IndexBinaryReplicas = IndexReplicasTemplate<IndexBinary>;
```

三个构造函数里，无参版把 `d` 交给 `ThreadedIndex(0, threaded)`，两个带维度版调 `ThreadedIndex(d, threaded)` 后再 `sync_d(this)`。`int` 版本存在的原因是 `idx_t`（`int64_t`）与 `bool` 之间的隐式转换有歧义——如果只留 `idx_t d`，写 `IndexReplicas(false)` 会被当成维度而不是 `threaded` 开关。这个细节提醒你：构造时最好显式写 `IndexReplicas reps(d, true)`，别省参数。

`add_replica`/`remove_replica` 只是 `addIndex`/`removeIndex` 的别名，没有额外逻辑；副本校验发生在 `onAfterAddIndex` 回调里，而不是这两个别名里。

### `ThreadedIndex` 的 `indices_` 与线程配对

`indices_` 的每个元素是 `(IndexT*, unique_ptr<WorkerThread>)`。当 `isThreaded_` 为 `true`，`addIndex` 为每个新索引分配一条 `WorkerThread`；为 `false`，分配空指针。这条配对关系决定了 `runOnIndex` 的两种执行路径：

| `isThreaded_` | `runOnIndex` 行为 | 异常聚合方式 |
|---|---|---|
| `true` | 每个索引提交一个 lambda 到自己的 `WorkerThread`，`waitAndHandleFutures` 阻塞等全部 `future<bool>` | 收集所有异常后统一 `handleExceptions` |
| `false` | 在当前线程顺序调用 `f(i, index)`，逐个 try/catch | 收集所有 `exception_ptr` 后统一 `handleExceptions` |

两种路径都保证「先让所有副本跑完，再统一抛错」，不会因为第 0 个副本失败就让第 1 个副本的工作半途而废。这是 `ThreadedIndex` 比「一个线程一个 try/catch」更讲究的地方。

### `component_t` 与二值副本的维度换算

`component_t` 对 `Index` 是 `float`，对 `IndexBinary` 是 `uint8_t`。`search` 里的 `componentsPerVec` 据此换算：普通浮点索引就是 `dim`，二值索引（`sizeof(component_t) == 1`）是 `(dim + 7) / 8`。因为查询切片是按「向量条数」而非「字节数」切的，偏移计算必须先乘上这个换算因子：`x + base * componentsPerVec`。漏掉这一步，二值副本会把查询切成错位的数据。

对应的 `sync_d` 也有两个重载：普通 `Index` 版是空函数（维度不需要再换算），`IndexBinary` 版先 `FAISS_THROW_IF_NOT(index->d % 8 == 0)` 再把 `code_size` 设成 `d / 8`。也就是说二值副本的维度必须是 8 的倍数，否则连构造都过不去。

### 顶层字段的真实来源

顶层 `Index` 的六个字段里，`IndexReplicas` 自己只维护四个：

| 顶层字段 | 谁写它 | 来源 |
|---|---|---|
| `d` | `syncWithSubIndexes` | 第 0 个副本的 `d` |
| `ntotal` | `syncWithSubIndexes` | 第 0 个副本的 `ntotal` |
| `is_trained` | `syncWithSubIndexes` / `ThreadedIndex::reset` | 第 0 个副本的 `is_trained`；`reset` 时直接置 `false` |
| `metric_type` | `syncWithSubIndexes` | 第 0 个副本的 `metric_type` |
| `verbose` | 调用方 | 不参与同步，各副本自己的 `verbose` 独立 |
| `metric_arg` | 调用方 | 不走 `syncWithSubIndexes`，需自己保证一致 |

`metric_arg` 不在同步清单里是一个容易被忽略的口子：两个 `METRIC_Lp` 但 `p` 不同的副本能通过 `syncWithSubIndexes` 的所有断言（它只查 `metric_type`），但返回的距离不可比。同理 `verbose` 本来就该独立——它只影响日志打印，各副本可以各打各的而不影响结果。

### 三个构造重载与维度默认值

无参会版把 `d` 留成 0，`add_replica` 第一个副本时才由 `ThreadedIndex::addIndex` 从 `index->d` 继承维度；带 `d` 的两个版本在构造时就锁定维度，之后加进来的副本必须与它相等。维度 0 与显式 `d` 的差别在加第一个副本时才显现：前者会「迁就」副本，后者会「约束」副本。选哪种取决于你希望维度由谁说了算。

## 怎么实现的

### 加副本：三次校验加一次同步

`onAfterAddIndex` 在第一个副本加入时走 `else` 分支，直接 `syncWithSubIndexes()` 把顶层字段初始化。从第二个副本开始，它拿 `at(0)` 当基准做三项检查：`ntotal` 相等（带格式化消息，报出两者各自的条数）、`is_trained` 相等（带消息）、`d` 相等（带消息）。任何一项不等就抛异常，`addIndex` 之前的 emplace 已经发生——也就是说失败的副本仍留在 `indices_` 里，除非调用方自己 `remove_replica`。`ThreadedIndex::addIndex` 本身还查 `metric_type` 一致与指针不重复，重复的索引指针会被直接拒绝。

### 查询：切片、派工、直接写回

`search` 开头三道守卫：`params` 非 `nullptr` 直接抛 `search params not supported for this index`（副本不支持按调用改预算）、`k > 0`、`count() > 0`（`no replicas in index`）。`n == 0` 直接返回。

然后算 `queriesPerIndex = (n + count() - 1) / count()`，也就是向上取整，并断言 `n / queriesPerIndex <= count()`。每个副本的 lambda 收到自己的序号 `i`，算出 `base = i * queriesPerIndex`，若 `base < n` 则 `numForIndex = min(queriesPerIndex, n - base)`，调用 `index->search(numForIndex, x + base * componentsPerVec, k, distances + base * k, labels + base * k)`。注意后两个指针已经带上了 `base * k` 偏移——每个副本把自己那段查询的结果写进全局缓冲的对应位置，`runOnIndex` 返回后函数就结束了，没有 merge、没有堆、没有二次排序。

### 写入：广播加同步

`train`、`add`、`add_with_ids`、`remove_ids` 的结构完全一样：构造一个 lambda 调子索引的同名方法，传给 `runOnIndex`，然后 `syncWithSubIndexes()`。`remove_ids` 多一步：先记下 `before = this->ntotal`，广播删除、同步之后再 `return before - this->ntotal`——返回的是顶层条数的差值。如果各副本删的条数不同，`syncWithSubIndexes` 的 `ntotal` 断言会抛异常，这个异常反而暴露了副本已经不一致的事实。

`reset` 没有在 `IndexReplicas` 里重写，用的是 `ThreadedIndex::reset`：广播 `index->reset()` 后，把顶层 `ntotal` 置 0、`is_trained` 置 `false`。这与其他写入路径不同——其他路径的顶层状态来自副本，而 `reset` 直接写死。效果一致的前提是所有副本都成功 reset。

### `reconstruct`：只问第一个副本

`reconstruct` 先查 `count() > 0`，然后 `at(0)->reconstruct(n, x)`。它不广播、不投票、不检查其他副本是否给出同样结果。这跟顶层状态取自第 0 副本的哲学一致：**读操作信第一个副本，写操作广播给全部副本**。

### 同步的并发前提

`syncWithSubIndexes` 上方有一条 `FIXME` 注释：它假设当前没有别的线程正在操作子索引——正常 API 下成立，但严格说应该用 `runOnIndex` API 来读状态。这条注释是并发使用的红线：不要在 `search` 进行中调 `add` 或 `add_replica`，否则顶层镜像可能读到一个中间态。

<figure class="wiki-viz" data-viz="faiss-replicas-query-slice-sequence" data-kind="sequence-diagram" data-title="查询按 ceil(n/R) 切片派给各副本的时序：结果直接写回全局缓冲、无归并"></figure>

## 一次操作里数据怎么变

拿 2 个副本、每副本 1000 条向量、4 条查询、`k = 10` 走一遍。此时 `queriesPerIndex = ceil(4 / 2) = 2`，`n / queriesPerIndex = 2 <= 2`，断言通过。

| 步 | 动作 | 顶层 `ntotal` | 副本 0 `ntotal` | 副本 1 `ntotal` | 本步真正发生的事 |
|---|---|---|---|---|---|
| 0 | 两个副本建成并加入 | 1000 | 1000 | 1000 | 第二次 `add_replica` 时三项校验通过，`syncWithSubIndexes` 抄状态 |
| 1 | `search(4, x, 10, D, I)` | 1000 | 1000 | 1000 | 副本 0 拿到查询 0–1，写 `D[0..19]`、`I[0..19]`；副本 1 拿到查询 2–3，写 `D[20..39]`、`I[20..39]` |
| 2 | `add(100, y)` 广播中 | 1000 | 1100 | 1100 | 两条线程各写 100 条；顶层此刻还是旧值 |
| 3 | `syncWithSubIndexes` 后 | 1100 | 1100 | 1100 | 顶层从第 0 副本抄到 1100，再断言副本 1 的 `ntotal` 相等 |
| 4 | 再次 `search(4, x, 10, D, I)` | 1100 | 1100 | 1100 | 每个副本在自己那份完整数据上答 2 条查询 |

第 2、3 步之间的窗口值得单独记：写入已经对副本生效，但顶层 `ntotal` 还停在 1000。虽然 `syncWithSubIndexes` 紧跟在 `runOnIndex` 之后，但这不代表它是原子的——夹在中间的异常会让顶层与副本脱节。对调用方来说，最直观的后果是「`add` 抛异常后，别假设 `ntotal` 和副本内容还自洽」。

第 1 步也要看清：**没有归并堆**。每个副本返回的是自己那 2 条查询的 10 个最近邻，恰好落在全局缓冲的对应位置。如果调用方误以为返回的是「4 条查询各自从两个副本里归并出的全局 Top-10」，就会在结果解释上出错——这里每个副本本来就装着全量数据，单个副本的 Top-10 已经是全局 Top-10。

### `n` 不能被整除时的尾段处理

若 `n = 5`、`R = 2`，`queriesPerIndex = ceil(5/2) = 3`：副本 0 拿 `base=0`、`numForIndex=min(3, 5-0)=3` 条，副本 1 拿 `base=3`、`numForIndex=min(3, 5-3)=2` 条。`min` 这一下保证最后一段不会越过 `n` 去读越界的查询向量，同时 `FAISS_ASSERT(n / queriesPerIndex <= count())` 保证段数不会超过副本数——两者合起来把「向上取整」带来的边界情况兜住。这也意味着第 1 段的副本可能比最后一段多答一条查询，负载并非严格均匀，但差异最多一条。

### 查询数少于副本数时的空转

若 `n = 1`、`R = 4`，则 `queriesPerIndex = ceil(1 / 4) = 1`。副本 0 的 `base = 0 < 1`，处理 1 条；副本 1 的 `base = 1` 已经不小于 `n`，整段被跳过，副本 2、3 同样空转。四条线程里只有一条真在干活。这说明副本的并行度上限是「查询条数」，小批量高 QPS 的场景要用多并发请求喂满它，而不是堆更多副本。

<figure class="wiki-viz" data-viz="faiss-replicas-write-diff" data-kind="state-diff" data-title="一次 add 在副本间广播前后的状态差异：写 n 条实际落 R×n 条，顶层等同步后才可见"></figure>

## 关键取舍

### 取舍一：切查询而不是切数据

如果切数据（分片），单次查询必须等所有片返回再归并，延迟取决于最慢那片；副本切查询则每个副本独立答完自己那几条，没有归并屏障。换来的是：副本对「单次查询延迟」毫无帮助——一个副本仍要扫全量数据；它只提高「同时能答多少条查询」。所以副本适合 QPS 瓶颈、不适合单次延迟瓶颈，这是选型的第一原则。

### 取舍二：数据冗余换吞吐

R 个副本占 R 倍内存，装的是同样的向量。用空间换的是查询并行能力：核数越多、并发查询越多，副本数越能线性放大吞吐。但如果数据本身已经大到单机装不下 R 份，这条路直接走不通——此时该考虑分片而不是副本。

### 取舍三：写广播带来的写放大

一次 `add(n)` 在 R 个副本上各写 n 条，总写入量 R×n，训练同理。这让「训练阶段临时加副本」变得很贵：每加一个空副本都要让它的 `ntotal`/`is_trained` 与已有的对齐，否则校验失败。实践中的正解是**先训练、先灌数据、最后再复制副本**，而不是反过来。

### 取舍四：顶层状态镜像而非独立维护

不自己维护 `ntotal` 和 `is_trained`，而是从副本抄，省掉了一套可能漂移的计数逻辑，也让「副本间不一致」在同步点必然暴露。代价是顶层状态有一个短暂的滞后窗口，而且 `metric_arg` 这类没进同步清单的字段靠调用方自律。

## 边界与常见误解

**误解一：以为 `search` 会把每条查询广播给所有副本再归并。** 恰好相反。它按 `ceil(n / count())` 把查询切成段，第 i 个副本答第 i 段，结果直接写到全局缓冲的 `base * k` 偏移，没有归并。广播查询、归并结果是 `IndexShards` 的做法。

**误解二：以为副本能降低单次查询延迟。** 每个副本都装全量数据，扫一遍的耗时和单索引一样。副本提升的是并发吞吐，不是单次延迟。

**误解三：以为传一个 `SearchParameters`（比如调 `nprobe`）能给副本调预算。** `search` 第一行就 `FAISS_THROW_IF_MSG(params, "search params not supported for this index")`，任何非空 `params` 都被拒绝。要调预算得在子索引上自己设好再加进来。

**误解四：以为 `reconstruct` 会从所有副本取结果比对。** 它只调 `at(0)->reconstruct(n, x)`，信第一个副本，不做交叉校验。

**误解五：以为 `add_replica` 只是挂个指针。** `onAfterAddIndex` 会校验 `ntotal`、`is_trained`、`d`，`ThreadedIndex::addIndex` 还会校验 `metric_type` 和指针是否重复；失败的副本可能已经留在 `indices_` 里，需要调用方显式清理。

**误解六：以为 `syncWithSubIndexes` 是原子的。** 源码上方的 `FIXME` 明说它假设子索引上没有并发操作。写入广播与同步之间、以及同步自身的遍历过程中，都不允许其他线程动这些子索引。

**误解七：以为 `threaded=false` 时语义会变。** 不变，只是 `runOnIndex` 走顺序分支，异常照样收集完再统一抛。可以用它做「同样结果、单线程」的对照基准。

**误解八：以为 `remove_replica` 立刻释放子索引。** 默认 `own_indices = false`，faiss 不负责 `delete`，调用方要自己管生命周期；`removeIndex` 只做停线程与移出数组。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/IndexReplicas.h` | `IndexReplicasTemplate` | 副本语义层的类声明，三个构造与全部重写方法 |
| `faiss/IndexReplicas.h` | `add_replica` / `remove_replica` | `addIndex` / `removeIndex` 的别名 |
| `faiss/IndexReplicas.h` | `IndexReplicas` / `IndexBinaryReplicas` | 浮点与二值两个实例化别名 |
| `faiss/IndexReplicas.cpp` | `search` | 查询切片与直接写回全局缓冲 |
| `faiss/IndexReplicas.cpp` | `train` / `add` / `add_with_ids` / `remove_ids` | 广播写入四兄弟 |
| `faiss/IndexReplicas.cpp` | `onAfterAddIndex` | 加副本时的三项校验 |
| `faiss/IndexReplicas.cpp` | `syncWithSubIndexes` | 顶层状态镜像与副本一致性断言 |
| `faiss/IndexReplicas.cpp` | `reconstruct` | 只问第 0 个副本 |
| `faiss/impl/ThreadedIndex.h` | `ThreadedIndex` / `indices_` / `count` | 线程化底座与副本容器 |
| `faiss/impl/ThreadedIndex-inl.h` | `addIndex` / `runOnIndex` / `waitAndHandleFutures` | 派工、等待与异常聚合 |
| `faiss/utils/WorkerThread.h` | `WorkerThread` / `add` / `stop` / `waitForThreadExit` | 每副本一条工作线程 |
| `faiss/Index.h` | `Index` / `is_trained` / `ntotal` / `metric_type` | 被同步的顶层字段 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`IndexReplicas.h`、`IndexReplicas.cpp`、`ThreadedIndex-inl.h` 的原始实现，本页所有符号的出处。
- [faiss wiki: Faiss for GPUs and multi-threading](https://github.com/facebookresearch/faiss/wiki/Faiss-for-GPUs-and-multithreading)：多索引并行搜索的官方说明，可对照副本与分片的适用场景。
- [faiss C++ API 文档](https://faiss.ai/cpp_api/index.html)：`Index` 抽象与各具体索引的接口契约。

## 与主核 / AI 的关系

主核的向量索引层也在做「同一个逻辑索引、多份物理副本」的设计，对照这一页有五条工程启示：

1. **先分清「切查询」还是「切数据」。** 两者对延迟、吞吐、内存的影响完全不同。给 agent 设计并行检索时，先问瓶颈是单次延迟还是并发吞吐，再决定用副本还是分片；把两个词混用会让整个方案跑偏。

2. **顶层状态最好来自唯一事实源。** `IndexReplicas` 的 `ntotal` 从副本镜像而来，避免自己维护一套可能漂移的计数。在有多个 worker 的系统里，谁写状态、谁读状态必须写清楚，否则 agent 生成的代码会在异常路径上留下不一致的计数器。

3. **同步点要显式，并且写进注释。** `syncWithSubIndexes` 的 `FIXME` 说明了一个隐含前提（调用时无并发）。凡是依赖「此刻没人改它」的代码，都要把这个前提写成注释或断言，否则并发一到就变成难查的诡异状态。

4. **「不支持」的参数要在入口就拒。** 副本对 `SearchParameters` 一律抛错，而不是悄悄忽略。给 agent 写库时，明确拒绝比默默降级更安全——后者会让调用方以为参数生效了。

5. **写放大要在选型时算清。** R 个副本意味着 R 倍内存和 R×n 的写入量。任何「复制多份换性能」的方案都要把写侧代价摆到台面上，尤其当写入是常态而非一次性建库时。
