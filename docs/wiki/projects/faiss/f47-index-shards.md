---
project: faiss
feature: index-shards
title: IndexShards 多线程分片并行搜索：一线程一片、本地 Top-k 与归并堆
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexShards.h
    symbols: [IndexShardsTemplate, add_shard, successive_ids, syncWithSubIndexes, IndexShards]
  - path: faiss/IndexShards.cpp
    symbols: [IndexShardsTemplate, translate_labels, search, add_with_ids, syncWithSubIndexes]
  - path: faiss/impl/ThreadedIndex.h
    symbols: [ThreadedIndex, addIndex, runOnIndex, indices_, waitAndHandleFutures]
  - path: faiss/impl/ThreadedIndex-inl.h
    symbols: [runOnIndex, waitAndHandleFutures, addIndex, handleExceptions]
  - path: faiss/utils/WorkerThread.h
    symbols: [WorkerThread, add, stop, waitForThreadExit]
  - path: faiss/utils/Heap.h
    symbols: [merge_knn_results, CMax, CMin]
---

# IndexShards 多线程分片并行搜索：一线程一片、本地 Top-k 与归并堆

## 先讲个场景

你手上有一亿条向量，单台机器装得下，但一次 `IndexFlatL2::search` 要扫一亿条，P99 延迟高得没法上线。你想到「把库切成四片、四个线程同时搜、再把四份结果合成一份」——这正是 `IndexShards` 干的事。你写 `IndexShards shards(/*d=*/128, /*threaded=*/true)`，往里 `add_shard` 四个各含 2500 万条的 `IndexFlatL2`，然后像用普通索引一样 `shards.search(n, x, k, distances, labels)`。四个线程在同一时刻各扫自己那 2500 万条，墙钟时间接近最慢的那一片，而不是四片之和。

但你可能踩的第一个坑是 ID。`successive_ids` 默认 `true`，意味着第 0 片返回的是本地行号 0..24999999，第 1 片也是 0..24999999——归并后会有四份重复的 0 号 ID。默认行为会对第 1 片加上 2500 万偏移、第 2 片加 5000 万，把本地行号翻译成全局行号。第二个坑是失败传播：四个线程里只要有一个在 `search` 里抛异常，`waitAndHandleFutures` 会把异常重新抛给调用方——**一片失败，整次查询失败**，不会只返回其余三片的部分结果。

这一页讲清 `IndexShards` 的完整链路：它怎么借 `ThreadedIndex` 底座为每个分片配一个专属工作线程，`search` 怎么一次性给所有线程派活、每个线程在哪段缓冲上写自己的本地结果、主线程怎么把 nshard × k 个候选归并成全局 k 个，以及 `successive_ids`、ID 平移、异常聚合这几处最容易被误读的细节。

## 一句话职责

`IndexShards` 是 `IndexShardsTemplate<Index>` 的别名，继承 `ThreadedIndex`：构造时可为每个子索引配一个专属工作线程（`threaded=true`），`search` 通过 `runOnIndex` 把同一个查询并发派给所有分片，每片把自己的 k 个最近邻写进一块独立的 `nshard × n × k` 缓冲，主线程用 `merge_knn_results` 按距离度量方向归并出全局 Top-k；`successive_ids` 控制是否把各片本地行号平移成全局 ID。

## 机制是什么

### 它站在哪一层：ThreadedIndex 底座

`IndexShardsTemplate<IndexT>` 继承 `ThreadedIndex<IndexT>`，而后者继承 `IndexT`（对浮点索引就是 `Index`）。所以 `IndexShards` 本身就是一个 `Index`——可以用 `index_factory` 之外的一切通用接口操作它。`ThreadedIndex` 持有一个 `std::vector<std::pair<IndexT*, std::unique_ptr<WorkerThread>>> indices_`：每个元素是一个子索引指针加一个可选的专属工作线程。`threaded=true` 时每个分片一个 `WorkerThread`；`threaded=false` 时线程指针为空，所有调用在调用线程里串行跑。

这套设计的关键纪律写在 `ThreadedIndex::addIndex` 的注释里：**一旦索引被加入，就不许再从别的线程碰它，只能通过 `runOnIndex`**。因为每个分片被它的工作线程独占，分片内部状态（比如 HNSW 的 visited table）不需要加锁。`IndexShards` 的并行因此是「按分片隔离状态」而不是「共享一片加锁」——这是它简单高效的核心原因。

### 分片不是复制，是数据切分

`IndexShards` 把向量切成 nshard 段，`add_with_ids` 时按 `i0 = no * n / nshard`、`i1 = (no+1) * n / nshard` 把第 `no` 片负责的向量区间切出来，只把 `x + i0 * components_per_vec` 交给该片的 `add`。注意 `components_per_vec` 对浮点索引是 `d`、对二值索引是 `(d+7)/8`——二值分片的维度按字节算。这与 `IndexReplicas` 形成鲜明对照：副本是每片都存全量、读时广播同一查询；分片是每片只存一部分、查询发给自己那段数据。

### 用「多片并行」换墙钟时间，不是换吞吐上限

分片把单次查询的扫描量按片均分，理论墙钟时间接近「最慢那片的耗时 + 归并成本」。片数接近核数时收益最好；片数远超核数反而会因为线程切换与归并开销变慢。分片不减少总计算量——nshard 片加起来还是要扫一亿条——它减少的是**一次查询的等待时间**。这是理解「吞吐近线性提升」的正确角度：在查询彼此独立的负载下，系统吞吐随可用核数增长，而不是凭空消灭了工作量。

### `successive_ids`：默认平移本地行号

`successive_ids` 默认 `true`，语义是「分片的返回 ID 是它在拼起来的大库里的连续行号」。`search` 里据此算 `translations[]`：`translations[0] = 0`，`translations[s+1] = translations[s] + at(s)->ntotal`，然后在每片结果上调用 `translate_labels(n*k, all_labels + no*k*n, translations[no])`，把该片的本地行号加上前面所有片的大小。`translate_labels` 会跳过负值（`-1` 表示空位），只平移有效 ID。

`successive_ids=false` 时不做平移，各片返回自己的原始 ID——这要求调用方在 `add` 时就用 `add_with_ids` 给每条向量指定了全局唯一 ID，且各片不能直接调 `add`（本地行号会冲突）。`add_with_ids` 的四种组合在头文件注释里列得很清楚：`true + 非NULL xids` 报错，`true + NULL` 只能在第一次单趟 add，`false + 非NULL` 按 xids 分配，`false + NULL` 从 ntotal 起编号。

### 失败传播：一片抛错，整次失败

`runOnIndex` 的并发分支给每个分片提交一个 lambda、收集 `std::future<bool>`，然后 `waitAndHandleFutures` 逐个 `fut.get()`。任何一片抛异常都被 `catch (...)` 收进 `exceptions` 向量，**等所有线程都完成后**由 `handleExceptions` 统一重新抛出。串行分支（threaded=false）同样收集异常、让其余分片继续跑完，最后统一抛。所以一片失败时查询不会返回部分结果——要么全部成功，要么抛异常。

<figure class="wiki-viz" data-viz="faiss-shards-timeline-gantt" data-kind="timeline-gantt" data-title="四个分片线程重叠搜索的时间轴：总时长接近最慢一片而非四片之和"></figure>

## 数据结构长什么样

### `IndexShardsTemplate` 的字段

```cpp
template <typename IndexT>
struct IndexShardsTemplate : public ThreadedIndex<IndexT> {
    bool successive_ids;
    void add_shard(IndexT* index) { this->addIndex(index); }
    void remove_shard(IndexT* index) { this->removeIndex(index); }
    void search(idx_t n, const component_t* x, idx_t k,
                distance_t* distances, idx_t* labels,
                const SearchParameters* params = nullptr) const override;
    void train(idx_t n, const component_t* x) override;
    void syncWithSubIndexes();
};
using IndexShards = IndexShardsTemplate<Index>;
using IndexBinaryShards = IndexShardsTemplate<IndexBinary>;
```

它自己只加一个 `successive_ids` 字段，其余全靠 `ThreadedIndex` 底座：`indices_`（子索引 + 工作线程对）、`own_indices`（是否负责 delete 子索引）、`isThreaded_`。`add_shard` 只是 `addIndex` 的别名，`remove_shard` 是 `removeIndex` 的别名。整个容器非常薄——它不做距离计算、不存向量，只做调度与归并。

### `ThreadedIndex` 的线程与队列

`WorkerThread` 内部是一个 `std::thread` 加一个 `std::deque<std::pair<std::function<void()>, std::promise<bool>>>` 任务队列，配一个 `std::mutex` 与 `std::condition_variable`。`add(f)` 把 lambda 入队并返回一个 `std::future<bool>`；工作线程在 `threadLoop` 里取任务执行，把结果写回 promise。`stop()` 请求退出，`waitForThreadExit()` 阻塞等待——析构时会先冲刷完所有排队任务再退出。每个分片一个这样的队列，派活时互不干扰。

### `search` 的三块临时缓冲

`search` 一进入就按 `nshard * k * n` 分配两块缓冲：

```cpp
std::vector<distance_t> all_distances(nshard * k * n);
std::vector<idx_t> all_labels(nshard * k * n);
std::vector<int64_t> translations(nshard, 0);
```

布局是 `(shard, query, rank)` 三维展平，每片占连续 `k * n` 个位置。第 `no` 片的 lambda 把结果写到 `all_distances.data() + no * k * n` 与 `all_labels.data() + no * k * n`——**每片写自己的独立区间，无锁、无竞争**。这就是「中间无锁共享」的实质：不是共享一片内存然后加锁，而是根本不共享写入区。`translations` 是长度 nshard 的偏移数组，只在 `successive_ids=true` 时填入非零值。

### 归并堆的方向选择

`merge_knn_results` 的模板参数 `C` 决定比较方向。`search` 末尾按 `is_similarity_metric(this->metric_type)` 分叉：相似度度量（内积）用 `CMax<distance_t, int>` 保留最大的 k 个，距离度量（L2）用 `CMin<distance_t, int>` 保留最小的 k 个。`CMax`/`CMin` 定义在 `faiss/utils/ordered_key_value.h`，`merge_knn_results` 的声明在 `faiss/utils/Heap.h`。方向与度量不一致会让 top-k 变成「最差的 k 个」——这是分片搜索最容易静默出错的地方之一。

### `syncWithSubIndexes`：把子索引状态汇总上来

`onAfterAddIndex` 与 `onAfterRemoveIndex` 都会调 `syncWithSubIndexes`：若没有分片，`is_trained = false`、`ntotal = 0`；否则取第 0 片的 `d`、`metric_type`、`is_trained`、`ntotal` 作为基准，然后遍历其余分片，用 `FAISS_THROW_IF_NOT` 校验 `metric_type`、`d`、`is_trained` 一致，并累加 `ntotal`。所以顶层 `ntotal` 是各片之和。维度或度量不一致的分片在加入时（`ThreadedIndex::addIndex` 里的 `FAISS_THROW_IF_NOT_FMT`）就会被拒，不会等到查询才发现。

这里有个值得注意的注释：`// FIXME: assumes that nothing is currently running on the sub-indexes, which is true with the normal API, but should use the runOnIndex API instead`。也就是说 `syncWithSubIndexes` 直接读各片的 `ntotal` 字段，没有走工作线程——它依赖「正常 API 下没有任务正在跑」这个前提。若在查询进行中并发调用 `add_shard`/`remove_shard`，就会打破这个前提。这是分片容器在并发修改上的隐性边界：查询与增删分片不能同时进行。

### 构造重载为什么有三个

三个构造函数分别接受 `idx_t d`、`int d`、以及不带 `d` 的 `bool threaded`。头文件注释给出 `int d` 重载的理由：`idx_t` 是 `int64_t`，与 `bool` 重载并存时，`IndexShards(128, true)` 里的 `128`（`int`）既能转 `idx_t` 又能转 `bool`，编译器会报二义性。补一个精确的 `int d` 重载消除歧义。不带 `d` 的重载则把维度留到第一个 `add_shard` 时从分片继承（`indices_.empty() && d == 0` 分支）。这三个重载是 C++ 重载决议与运行时便利性的折中，不是三个不同的功能。

| 字段/缓冲 | 归属 | 作用 |
|---|---|---|
| `indices_` | `ThreadedIndex` | 子索引指针 + 专属 WorkerThread 对 |
| `successive_ids` | `IndexShardsTemplate` | 是否把本地行号平移成全局 ID |
| `all_distances` / `all_labels` | `search` 局部 | 每片独立的 `nshard × n × k` 结果区 |
| `translations` | `search` 局部 | 每片的 ID 偏移量 |
| `ntotal` | 顶层索引 | 各片 ntotal 之和（`syncWithSubIndexes`） |

<figure class="wiki-viz" data-viz="faiss-shards-collection-state" data-kind="collection-state" data-title="每片本地 k 个候选与最终归并堆的状态：nshard×k 个候选合成全局 k 个"></figure>

## 怎么实现的

### 步骤一：构造时决定要不要线程

三个构造函数重载（`idx_t d`、`int d`、只有 `bool threaded`）都把 `threaded` 传给 `ThreadedIndex<IndexT>`，再调 `sync_d(this)`——对浮点索引是空操作，对二值索引校验 `d % 8 == 0` 并设 `code_size = d / 8`。`int d` 重载的注释说明了存在理由：C++ 里 `int` 会隐式转 `bool`，若只有 `idx_t d` 和 `bool threaded` 两个重载，`IndexShards(128, true)` 会有歧义。构造完成时 `indices_` 为空，`is_trained = false`。

### 步骤二：add_shard 把分片交给 ThreadedIndex 管理

`add_shard` 调 `ThreadedIndex::addIndex`：若当前还没有维度（`indices_.empty() && d == 0`），就从第一个分片继承 `d`；然后校验新分片维度与已有维度一致、度量类型一致、不是重复指针。校验通过后往 `indices_` 里 `emplace_back` 一个 `(index, isThreaded_ ? new WorkerThread : nullptr)` 对，再调 `onAfterAddIndex`——`IndexShardsTemplate` 重写它调 `syncWithSubIndexes`，把顶层的 `d`、`metric_type`、`is_trained`、`ntotal` 刷新成汇总值。移除分片走 `removeIndex`：先停掉并等待该分片的工作线程退出，再从 `indices_` 里擦除，最后 `onAfterRemoveIndex` 重新汇总。

### 步骤三：train 把同一批训练数据广播给每片

`train` 构造一个 lambda：若分片 `verbose` 就打印「begin train shard N on M points」，调 `index->train(n, x)`，再打印结束。然后 `runOnIndex(fn)` 把所有分片训完，`syncWithSubIndexes()` 汇总状态。注意每片拿到的是**同一份训练数据 `x` 与同一个 `n`**——因为每个分片都要独立学出自己的码本。这与 `add` 的数据切分不同：训练是广播，入库是切分。

### 步骤四：add_with_ids 把数据按区间切给各片

`add_with_ids` 先做前置校验：`successive_ids && xids` 同时成立直接抛（头文件注释给的文案是「It makes no sense to pass in ids and request them to be shifted」）；`successive_ids=true` 时还要求 `ntotal == 0`，即只支持单趟 add，因为之后追加会让连续行号语义失效。若 `successive_ids=false` 且没给 `xids`，就按 `ntotal + i` 造一份本地 ID。然后每个分片的 lambda 按 `i0 = no*n/nshard`、`i1 = (no+1)*n/nshard` 切出自己那段，有 ID 就调 `add_with_ids(i1-i0, x0, ids+i0)`，没有就调 `add(i1-i0, x0)`。`runOnIndex` 跑完后再 `syncWithSubIndexes` 汇总 `ntotal`。

### 步骤五：search 的派活阶段

`search` 先校验 `k > 0`，取 `nshard = count()`，分配 `all_distances`、`all_labels`、`translations` 三块缓冲。若 `successive_ids` 为真，先算平移表：`translations[0] = 0`，循环 `for (int s = 0; s + 1 < nshard; s++) translations[s+1] = translations[s] + at(s)->ntotal`——这里直接读 `at(s)->ntotal`，注释解释安全性：「Because we just called runOnIndex above, it is safe to access the sub-index ntotal here」（此处指前面的操作已经过 runOnIndex 同步）。然后构造查询 lambda：调 `index->search(n, x, k, all_distances + no*k*n, all_labels + no*k*n, params)`，紧接着对该片结果调 `translate_labels(n*k, all_labels + no*k*n, translations[no])`。`params` 被原样透传给每片——若参数是 `SearchParametersIVF` 之类，所有分片共用同一个对象，调用方需保证它在这期间不被改。

### 步骤六：translate_labels 的平移规则

`translate_labels` 是个小函数，逻辑却很关键：

```cpp
void translate_labels(int64_t n, idx_t* labels, int64_t translation) {
    if (translation == 0) return;
    for (int64_t i = 0; i < n; i++) {
        if (labels[i] < 0) continue;
        labels[i] += translation;
    }
}
```

它只在 `translation != 0` 时动数据，且**跳过负数**——`labels` 里的 `-1` 表示「这个位置没有结果」（比如某片向量数少于 k），不能被平移成一个正数 ID。平移直接加在每片写好的独立缓冲上，不需要额外内存。若漏掉这一步，用户拿到的就是一堆跨片重复的本地行号。

### 步骤七：runOnIndex 的并发派发

`ThreadedIndex::runOnIndex` 的并发分支遍历 `indices_`，对每个分片调 `p.second->add([f, idx, indexPtr]() { f(idx, indexPtr); })`，把返回的 future 收进 `std::vector<std::future<bool>> v`，然后 `waitAndHandleFutures(v)`。`WorkerThread::add` 把 lambda 压进该线程的任务队列，工作线程按序执行。因为每片有自己的线程与队列，nshard 个查询真正同时开始——这就是墙钟时间接近最慢一片的原因。串行分支（`isThreaded_=false`）则在同一线程里逐个调 `f(i, p.first)`，用 `try/catch (...)` 收集异常。

### 步骤八：waitAndHandleFutures 的异常聚合

`waitAndHandleFutures` 逐个 `fut.get()`，把抛出的异常连同分片编号存进 `exceptions`（`std::vector<std::pair<int, std::exception_ptr>>`）。注意它**不短路**：即使第 0 片失败，仍会等待其余所有 future 完成，避免工作线程带着未完成任务被析构。所有 future 收完后才 `handleExceptions(exceptions)` 统一重抛。对调用方来说，结果语义是「全成功或全失败」——不会拿到三片结果加一个空片。这也意味着任何一片的瞬时故障（比如某片索引内部状态损坏）都会让整次查询失败。

### 步骤九：merge_knn_results 归并

`runOnIndex` 返回后，`search` 按度量方向分叉：`is_similarity_metric(metric_type)` 为真时用 `CMax`，否则用 `CMin`，调 `merge_knn_results<idx_t, C>(n, k, nshard, all_distances.data(), all_labels.data(), distances, labels)`。归并的输入布局是 `(nshard, n, k)`，输出是 `(n, k)`。它把每片本地已排好序的 k 个候选当成一个有序序列，按比较器取出全局最优的 k 个——**不需要重扫任何分片的数据**，只处理 `nshard * n * k` 个已经算好的候选。这是「本地 Top-k + 归并」相对「全量收集再排序」的核心节省。

### 步骤十：remove_ids 与 reset 的特殊约束

`remove_ids(sel)` 要求 `successive_ids=false`，否则抛「remove_ids needs successive_ids = false」——因为连续 ID 模式下某片的 ID 依赖前面所有片的大小，删了前片的向量会让后片的 ID 平移量变化，无法局部处理。允许时它记录删除前 `ntotal`，`runOnIndex` 让每片各自 `remove_ids(sel)`，汇总后返回 `before - ntotal` 作为删除条数。`reset` 来自 `ThreadedIndex`：让每片各自 `reset()`，然后把顶层 `ntotal = 0`、`is_trained = false`。

### 步骤十一：析构时的线程收尾

`ThreadedIndex` 析构遍历 `indices_`，对每个分片若有工作线程就 `stop()` 再 `waitForThreadExit()`（注释说这也会冲刷所有排队任务），然后若 `own_indices` 为真就 `delete p.first`。所以 `IndexShards` 销毁时会确保没有线程还在跑——不会出现「查询还在进行、分片已被释放」的竞态。想让容器拥有分片，需把 `own_indices` 置 `true`；默认 `false`，分片由调用方负责释放。

### 步骤十二：多线程分片与二进制分片的同一套骨架

`IndexShardsTemplate` 是模板，`IndexShards = IndexShardsTemplate<Index>`、`IndexBinaryShards = IndexShardsTemplate<IndexBinary>` 是两个显式实例化（`IndexShards.cpp` 末尾）。二进制版本唯一的结构差异是 `sync_d` 会把 `d` 转成 `code_size`（`d/8`），以及 `components_per_vec` 按字节算。搜索、派发、归并的骨架完全复用——这正是模板抽象带来的收益：换距离类型不动调度代码。

<figure class="wiki-viz" data-viz="faiss-shards-sequence" data-kind="sequence-diagram" data-title="主线程派发到四个工作线程再回收结果的往返：每片写独立缓冲，中间无锁共享"></figure>

## 一次操作里数据怎么变

拿四个 `IndexFlatL2` 分片、每片 1000 条、`d = 128`，查一次 `k = 10`，看五个量的变化：顶层 `ntotal`、`translations[]`、`all_labels` 各片区、归并堆、返回 `labels`。

| 步 | 动作 | 顶层 ntotal | `translations` | `all_labels` | 归并堆 | 返回 |
|---|---|---|---|---|---|---|
| 0 | 构造 + 四个 add_shard | 4000 | — | — | — | — |
| 1 | 每片 add 1000 条 | 4000 | — | — | — | — |
| 2 | search 入口算平移表 | 4000 | `[0,1000,2000,3000]` | 未填 | — | — |
| 3 | 四线程各写各的 10 个 | 4000 | 同上 | 片0:0..999 中10个，片1:0..999 中10个…… | — | — |
| 4 | 各片平移 | 4000 | 同上 | 片1 加 1000，片2 加 2000，片3 加 3000 | — | — |
| 5 | 归并出全局 10 个 | 4000 | 同上 | 不变 | 40 取 10 | 全局 ID |

### 第 3 步的「四份 0..999」不是 bug

每片的 `IndexFlatL2` 都从 0 开始编号，所以四份本地结果里都可能出现 ID 7。`translations` 就是为了消歧：片 1 的 7 平移成 1007，片 2 的 7 变成 2007。如果第 4 步被跳过（比如自定义实现忘了调 `translate_labels`），归并会返回四个 7——这是分片搜索最典型的静默错误，结果看起来合理但 ID 全是重复的。

### 为什么第 5 步不用重扫

四片各返回 10 个候选，总共 40 个。全局 Top-10 必定在这 40 个里：因为每片本地 Top-10 已经把该片最好的 10 个挑出来了，该片排名 11 及以后的向量不可能比本片第 10 名更好，也就不可能进入全局前 10。`merge_knn_results` 只需在 40 个候选上跑一次归并，不用回任何分片重算距离。这是「local k + merge」正确的前提——若某片的本地返回数小于 k（向量不够），归并仍能从其他片补足。

### 一次失败的时间线

假设片 2 的 `search` 抛异常。片 0、1、3 照常跑完并把结果写进各自缓冲；`waitAndHandleFutures` 等到所有 future 完成，收集到片 2 的异常，`handleExceptions` 重新抛出。`search` 在归并之前就退出，`all_distances`/`all_labels` 随栈销毁。调用方拿不到任何部分结果——这与「返回三片结果、忽略失败片」的语义完全不同。若把 `threaded=false`，串行分支同样让其余片跑完再抛，行为一致。

### ID 平移与归并的联合例子

接着看一个具体的候选序列。四片各自的本地 Top-2 是：片 0 `[3, 7]`（距离 0.1、0.2）、片 1 `[7, 2]`（0.15、0.25）、片 2 `[1, 5]`（0.05、0.3）、片 3 `[4, 0]`（0.12、0.35）。平移后片 1 变成 `[1007, 1002]`、片 2 变成 `[2001, 2005]`、片 3 变成 `[3004, 3000]`。八个候选按距离排序取前 4：`2001(0.05)`、`3(0.1)`、`3004(0.12)`、`1007(0.15)`。注意全局前 4 里有两片各贡献一个、一片贡献两个（片 0 的 3 与 7 中只有 3 进入前 4，因为 7 的距离 0.2 排第 6）——归并只是在已有的 8 个候选里挑，没有碰任何分片的全量数据。本地 Top-2 丢弃的「片内第 3 名及以后」不可能进全局前 4，因为每片第 3 名的距离一定不小于该片第 2 名，而片内第 2 名已经在候选集里参与过比较了。

## 关键取舍

### 取舍一：一线程一片的独占模型 vs 共享索引加锁

`ThreadedIndex` 要求分片被专属线程独占，禁止跨线程直接碰分片。好处是分片内部（如 HNSW 的 visited table、IVF 的统计）完全无需加锁；坏处是分片数受限于可创建的线程数，且每个线程有固定开销。用「线程数 = 分片数」换掉了「细粒度锁的复杂度」——在分片数接近核数时这个交换很划算。

### 取舍二：本地 Top-k + 归并 vs 全量收集

每片只回 k 个而不是全量，把归并输入从「库大小」压到「nshard × k」。代价是必须保证每片至少能返回 k 个有效候选，且归并方向要与度量一致。这是几乎所有分布式 Top-k 检索的通用取舍：**用「本地截断可能丢失全局候选」的理论风险，换「归并成本与库大小无关」的实际收益**——而这个风险在本地 Top-k 的性质下其实为零。

### 取舍三：默认平移 ID vs 要求用户给全局 ID

`successive_ids=true` 让 `add()` 的用户不用操心 ID，代价是不能增量 add、不能 remove_ids，且 ID 依赖分片顺序。`false` 模式更灵活但需要用户自己分配全局 ID。默认选前者是因为「一次性 bulk load 后只读」是最常见用法——用灵活性换掉了开箱即用。

### 取舍四：异常聚合 vs 快速失败

`waitAndHandleFutures` 等所有线程完成才抛，而不是一片失败立刻返回。代价是失败的查询仍要等最慢的片跑完；收益是不会有工作线程带着未完成任务被析构。这是「资源安全优先于延迟」的选择——在失败路径上保持了与成功路径一致的线程生命周期。

## 边界与常见误解

**误解一：以为 `IndexShards` 把索引复制到每片。** 它切分数据，每片只存一部分。`successive_ids=true` 时的 `ntotal` 是各片之和，每片 `ntotal` 大约是总量的 1/nshard。想要每片存全量请改用 `IndexReplicas`。

**误解二：以为 `threaded=false` 时没有并行。** 它只是不给每片配专属工作线程，`runOnIndex` 仍在调用线程里逐个执行——所有调用串行完成。想并行必须 `threaded=true`。

**误解三：以为归并会把各片所有候选重新排序。** `merge_knn_results` 只处理每片已经选好的 k 个，共 `nshard × k` 个候选，不重扫分片数据。全局 Top-k 必定落在这些候选里。

**误解四：以为 `successive_ids=true` 时能增量 add 或 remove_ids。** `add_with_ids` 要求 `ntotal == 0`（单趟 add），`remove_ids` 直接抛异常——ID 平移依赖分片大小，增量修改会破坏这个语义。

**误解五：以为平移 ID 时 `-1` 也会被加偏移。** `translate_labels` 显式跳过负数。空位保持 `-1`，不会被翻译成一个合法 ID。

**误解六：以为一片失败会返回其余片的部分结果。** `waitAndHandleFutures` 等所有片完成后统一重抛异常，调用方拿不到部分结果。查询语义是「全成功或全失败」。

**误解七：以为度量方向由归并自己推断。** `search` 显式按 `is_similarity_metric(metric_type)` 选 `CMax` 或 `CMin`；选反了 top-k 会变成最差 k 个。度量类型在 `add_shard` 时已被校验一致，所以顶层字段可信。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/IndexShards.h` | `IndexShardsTemplate` | 分片容器声明，`successive_ids` 与一族重载 |
| `faiss/IndexShards.cpp` | `search` | 三块缓冲、平移表、本地搜索与归并从这里串起来 |
| `faiss/IndexShards.cpp` | `translate_labels` | 跳过 `-1`，把本地 ID 加平移量 |
| `faiss/impl/ThreadedIndex-inl.h` | `runOnIndex` | 并发派发与串行回落两条路径 |
| `faiss/impl/ThreadedIndex-inl.h` | `waitAndHandleFutures` | 收集 future 异常，等全部完成后统一重抛 |
| `faiss/utils/WorkerThread.h` | `WorkerThread` | 每分片的专属线程与任务队列 |
| `faiss/utils/Heap.h` | `merge_knn_results` | 把 `nshard × n × k` 候选归并成全局 `n × k` |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`IndexShards`、`ThreadedIndex` 与 `WorkerThread` 的源码出处。
- [faiss wiki: Faiss indexes](https://github.com/facebookresearch/faiss/wiki/Faiss-indexes)：`IndexShards` 与 `IndexReplicas` 的适用场景说明。
- [faiss C++ API: IndexShardsTemplate](https://faiss.ai/cpp_api/struct/structfaiss_1_1IndexShardsTemplate.html)：模板参数与 `successive_ids` 的官方契约。

## 与主核 / AI 的关系

主核要把单机多核用起来时，`IndexShards` 提供了一个「按数据切分、状态隔离、本地 Top-k 再归并」的完整样本，五条工程启示：

1. **并行化优先隔离状态，而不是加锁。** 每片被专属线程独占，分片内部无需锁。给 agent 设计并发模块时，先问「能不能把状态按 worker 切开」，再考虑共享加锁——前者简单得多。

2. **局部 Top-k + 归并几乎总是可行。** 只要每片能独立排出本地前 k，全局前 k 必然落在 nshard×k 个候选里。这是把「分布式检索」从难题变成简单工程的关键事实，也适用于 agent 聚合多个子检索器的结果。

3. **ID 语义要在设计期定死。** `successive_ids` 的默认值决定了能否增量写入、能否删除。给 agent 设计分区系统时，ID 是「本地编号 + 分区偏移」还是「全局唯一」,会连带影响写入、删除、迁移三条路径，不能事后补。

4. **失败语义要明确选一种。** 「全成功或全失败」与「返回部分结果 + 错误列表」都合理，但必须显式选择并在文档里写清。`IndexShards` 选前者，代价是失败查询要等最慢片完成——资源安全优先。

5. **模板骨架复用能省掉整类重复代码。** 浮点与二值分片共用同一套调度，只有 `sync_d` 与 `components_per_vec` 不同。让 agent 写多模态通用层时，把差异收缩成几个注入点，比复制两份实现更可靠。
