---
project: faiss
feature: threaded-index-worker-thread
title: ThreadedIndex 线程池与 WorkerThread：一索引一线程的任务队列与生命周期
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/ThreadedIndex.h
    symbols: [ThreadedIndex, addIndex, removeIndex, runOnIndex, reset, count, at, own_indices, indices_, isThreaded_]
  - path: faiss/impl/ThreadedIndex-inl.h
    symbols: [ThreadedIndex, addIndex, removeIndex, runOnIndex, reset, waitAndHandleFutures, onAfterAddIndex, onAfterRemoveIndex]
  - path: faiss/utils/WorkerThread.h
    symbols: [WorkerThread, stop, waitForThreadExit, add, startThread, threadMain, threadLoop, wantStop_, queue_, monitor_]
  - path: faiss/utils/WorkerThread.cpp
    symbols: [WorkerThread, runCallback, stop, add, threadMain, threadLoop, waitForThreadExit]
  - path: faiss/impl/FaissException.h
    symbols: [handleExceptions, FaissException]
  - path: faiss/IndexShards.cpp
    symbols: [IndexShardsTemplate, runOnIndex, syncWithSubIndexes]
---

# ThreadedIndex 线程池与 WorkerThread：一索引一线程的任务队列与生命周期

## 先讲个场景

你按官方示例拼了一个 `IndexShards`，构造时把 `threaded` 设成 `true`，再把四个 `IndexFlat` 分片用 `add_shard` 挂进去。界面上看着一切正常，于是你顺手把那四个子索引指针也存了一份，想绕开分片层直接往其中一片 `add` 一批向量、再用另一片 `search`——理由很实际：只想给某一片补数据，不想惊动其余三片。程序没有当场报错，但下一次通过 shards 查出来的 `ntotal` 对不上，压测里偶尔还崩在结果堆的写入上。翻到 `ThreadedIndex.h` 的注释你才明白两句话：其一，`The interface to this class itself is not thread safe`；其二，一旦 `addIndex`，在关停之前「只能通过管理它的那条线程触碰它，用 `runOnIndex` 干活」。四个分片各有一条 `WorkerThread` 在后台守着，你绕过 `runOnIndex` 直接调子索引，等于让两条线程同时写同一份 `codes`——数据竞争不是会不会发生的问题，而是什么时候暴露的问题。

另一个场景更隐蔽：服务退出时卡住几秒甚至更久。你以为析构只是释放几块内存，实际上 `~ThreadedIndex` 会逐条 `stop()` 再 `waitForThreadExit()`，而 `WorkerThread::threadMain` 在收到关闭信号后还要把队列里残留的任务**全部跑完**才退出。有一片正在跑长查询，退出就得等它。也就是说，这个线程池不仅决定「怎么把活分出去」，还决定「怎么收工」——它把启停、任务派发、异常回传、残留冲刷四件事做成一个闭环。这一页就拆这个底座：为什么是「一索引一线程」而不是共用池，`add` 返回的那个 `future<bool>` 里的 bool 到底表示什么，队列空时线程靠什么睡着，关闭信号到达后那条分叉判定把它带向哪里。

## 一句话职责

`ThreadedIndex<IndexT>` 是把「一子索引一专属线程」固化下来的模板底座：`indices_` 把每个子索引与它的 `WorkerThread` 绑成一对，`runOnIndex` 把 lambda 投递到各分片自己的线程并等回执；`WorkerThread` 用 `deque` 任务队列加 `condition_variable` 阻塞等待，实现「有任务就跑、无任务就睡、收到关闭信号先冲刷残留再退出」；`threaded=false` 时整条线程设施退化成主线程顺序循环，但两套路径都把子线程异常聚合成一个统一异常抛回调用方。

## 机制是什么

### 一个子索引配一条专属线程，数量对齐才有意义

`addIndex` 每挂一个子索引，就在 `indices_` 里塞进一个 `pair<IndexT*, unique_ptr<WorkerThread>>`，其中 second 是 `isThreaded_ ? new WorkerThread : nullptr`。于是线程数**恰好等于分片数**：挂四个分片、开 threaded，就有四条长期存活的后台线程，每条只服务一个分片。这不是偷懒，而是和 `IndexShards` / `IndexReplicas` 的工作模型对齐的：一次 `train` / `add` / `search` 要同时在每个分片上跑同一个动作，一分片一线程正好让它们并行，且每个分片的内部状态（码本、倒排表、`ntotal`）永远只在自己那条线程上被改，天然免锁。代价是线程数随分片数线性增长——分片远多于物理核时会过度订阅，上下文切换吃掉并行收益；只挂一片却开 threaded，则白养一条后台线程，没有任何并发收益。所谓「线程数与分片数对齐避免空转」，说的就是这件事：这个底座不替你限流，它把线程数交给分片策略决定。

### 一次投递是「异步入队 + 同步回执」两段

`runOnIndex(f)` 的 threaded 分支先遍历所有分片，把 `f(i, indexPtr)` 包成 lambda 交给各自的 `WorkerThread::add`，拿到一串 `std::future<bool>`；投递完之后才调 `waitAndHandleFutures` 逐个 `fut.get()` 阻塞等待。所以它是**先全部派发、后统一等待**——不是派一个等一个。这样四条线程能真正同时开跑，且某个分片抛异常不会阻断其余分片的投递。const 版 `runOnIndex` 用 `const_cast` 把 `const IndexT*` 转发成非常量版的 lambda，复用同一套派发逻辑。

### 非 threaded 分支不是「少几条线程」，而是换了一套执行路径

很多人把 `threaded=false` 理解成「同一套代码但线程数为 1」，不对。它走的是 `runOnIndex` 里完全独立的一个 `else`：在主线程里 `for` 循环直接调用 `f(i, p.first)`，并用 `try { ... } catch (...) {}` 把每个分片的异常连同下标收进 `vector<pair<int, exception_ptr>>`，循环跑完再交给 `handleExceptions`。注意它的注释写明「Multiple exceptions may be thrown; gather them as we encounter them, while letting everything else run to completion」——一个分片抛错，后面的分片照样跑完。threaded 分支的 `waitAndHandleFutures` 做的是同一件事：逐 future `get()`、逐个 catch、最后一起抛。两条路径的执行载体不同，但「不让一个分片的失败拖累其他分片、最后统一报错」的语义是一致的。

### 接口不线程安全是刻意划出的边界

头文件把 `addIndex` / `removeIndex` 与索引成员都放在递归调用之外，明确要求：索引一旦被托管，外部就不能再从别的线程碰它。`indices_`、`isThreaded_`、`count()`、`at()` 这些都没有加锁，调用方若并发改分片集合，行为未定义。这个边界把并发收敛到唯一入口 `runOnIndex`——它是线程安全地把工作送进拥有该索引的那条线程的唯一通道。换句话说，这个类并不是「一个线程安全的索引容器」，而是「一个把不安全索引安全托管的框架」：安全来自纪律，不来自锁。

<figure class="wiki-viz" data-viz="faiss-threaded-dispatch-sequence" data-kind="sequence-diagram" data-title="主线程 add 投递、工作线程 threadLoop 取出执行、promise 回执到 future 的往返时序"></figure>

## 数据结构长什么样

### `ThreadedIndex` 的四个成员

头文件里真正承载机制的成员只有四个：`indices_` 是 `std::vector<std::pair<IndexT*, std::unique_ptr<WorkerThread>>>`，是「索引 + 它的管家线程」的配对表；`isThreaded_` 是构造期定死的布尔，决定整个生命周期走线程路径还是顺序路径；`own_indices` 是 public 布尔、默认 `false`，决定析构和 `removeIndex` 时是否 `delete` 子索引；模板参数 `IndexT` 同时是 `Index`（浮点）或 `IndexBinary`（二值），因此 `IndexShards` / `IndexBinaryShards` / `IndexReplicas` / `IndexBinaryReplicas` 四个别名共用这一份实现。`count()` 返回 `indices_.size()`，`at(i)` 返回第 i 个 `pair` 的 first——这两个访问器本身无锁。

### `WorkerThread` 的五个成员与它们的状态含义

`WorkerThread.h` 里是五个字段：`thread_` 是真正跑 `threadMain` 的 `std::thread`；`mutex_` 保护队列与退出标志；`monitor_` 是 `std::condition_variable`，用于「队列空时阻塞、入队或关闭时唤醒」；`wantStop_` 是退出标志；`queue_` 是 `std::deque<std::pair<std::function<void()>, std::promise<bool>>>`，即「任务 + 它的回执承诺」的先进先出队列。注意 `queue_` 的元素除了任务本身还内嵌一个 `promise<bool>`：每个任务自带一条回执通道，`add` 把对应的 `future<bool>` 立即返回给投递方，任务跑完（`runCallback`）时往这条通道写值或写异常。这也解释了为什么 `add` 不必等任务跑完就能返回——回执是异步的。

### `future<bool>` 里的 bool 到底表示什么

`WorkerThread::add` 的注释写得很清楚：future 状态为 `true` 表示 lambda 确实在 worker 线程上跑了；`false` 表示它没跑，因为 worker 正在或已经退出。实现上，`add` 先持锁检查 `wantStop_`，若已置位就构造一个局部 `promise`，`set_value(false)` 后直接返回——任务**根本不入队**。正常路径下 `runOnIndex` 只往活着的线程派活，拿到的都是 `true`；但这个 bool 是个重要的状态位：它让「关闭后误投递」变成一次静默的 `false`，而不是崩溃或无限等待。

### 异常聚合的容器

`faiss/impl/FaissException.h` 里 `handleExceptions` 接收 `std::vector<std::pair<int, std::exception_ptr>>&`——下标 i 是产生异常的分片号，`exception_ptr` 是捕获到的异常。`runCallback` 在 worker 线程里用 `set_exception(std::current_exception())` 把异常塞进 promise；主线程的 `fut.get()` 重新抛出它，被 `waitAndHandleFutures` 的 `catch (...)` 捕获后按分片号收进这个 vector，最后交给 `handleExceptions` 聚合成一个可抛出的 `FaissException`。非 threaded 分支直接 `std::current_exception()` 收集，走同一个出口。于是无论开不开线程，调用方看到的都是「一个异常」，而不是四个。

### 关闭路径上的三个状态点

`stop()` 只做两件事：持锁把 `wantStop_` 置 `true`，然后 `monitor_.notify_one()` 唤醒等待中的线程。它**不等待线程退出**——等待是 `waitForThreadExit()` 里 `thread_.join()` 的职责，且用 `try { ... } catch (...) {}` 吞掉 join 可能抛的异常（例如线程已不可 join）。`threadMain` 则在 `threadLoop` 返回后断言 `FAISS_ASSERT(wantStop_)`，确认自己是「被正常关闭」而非「循环自行结束」，然后把 `queue_` 里剩下的任务逐个 `runCallback` 冲刷干净。三个状态点——`wantStop_` 置位、`threadLoop` 返回、队列清空——构成完整的关停协议。

<figure class="wiki-viz" data-viz="faiss-threaded-idle-gantt" data-kind="timeline-gantt" data-title="分片负载不均时四条 WorkerThread 的忙闲交替与先到先闲时间轴"></figure>

## 怎么实现的

### 第一步：构造函数把 `isThreaded_` 定死

两个构造函数都在初始化列表里定 `isThreaded_`：`ThreadedIndex(bool threaded)` 委托给 `ThreadedIndex(0, threaded)`，`ThreadedIndex(int d, bool threaded)` 则 `: IndexT(d), isThreaded_(threaded)`。之后没有任何地方改它——这是生命周期级决策，不是运行时开关。想切换只能在构造时选 `IndexShardsTemplate(threaded, successive_ids)` 或 `IndexReplicasTemplate(d, threaded)` 的参数。

### 第二步：`addIndex` 的三道校验与一次绑定

`addIndex` 先处理维度：`indices_` 为空且 `this->d == 0` 时，从第一个子索引继承 `index->d`；随后无条件 `FAISS_THROW_IF_NOT_FMT(this->d == index->d, ...)` 校验维度一致。非空时再查两项：`FAISS_THROW_IF_NOT_MSG(index->metric_type == existing->metric_type, ...)` 保证度量一致，再遍历 `indices_` 用 `FAISS_THROW_IF_MSG(p.first == index, ...)` 拒绝重复挂同一个指针。三关过后才 `indices_.emplace_back(std::make_pair(index, std::unique_ptr<WorkerThread>(isThreaded_ ? new WorkerThread : nullptr)))`，最后调空的虚钩子 `onAfterAddIndex(index)`——子类在这里做同步（如 `IndexShards` 的 `syncWithSubIndexes`）。

### 第三步：`WorkerThread` 构造时用空任务做启动屏障

`WorkerThread()` 先 `startThread()`（内部 `thread_ = std::thread([this]() { threadMain(); })`），紧接着 `add([]() {}).get()`。这一行常被认为多余，其实是**启动屏障**：它让构造函数返回前，工作线程至少已经从 `monitor_.wait` 里被唤醒并跑完一个任务，保证调用方拿到对象时线程确实处于就绪状态，而不是还在创建途中。

### 第四步：`runOnIndex` 的 threaded 分支先派后等

threaded 分支对每个分片 `v.emplace_back(p.second->add([f, idx, indexPtr]() { f(idx, indexPtr); }))`。lambda 按值捕获分片下标与裸指针，投递后立即拿回 `future<bool>`；全部投完再 `waitAndHandleFutures(v)`。这个顺序是关键：如果边投边等，四个分片就会串行化；先投完再等，四条线程才真正并行。`waitAndHandleFutures` 逐个 `fut.get()`，catch 到的异常按分片号存入 vector，最后 `handleExceptions(exceptions)` 统一抛。

### 第五步：`threadLoop` 的阻塞与退出分叉

工作线程的主循环是 `while (true)`：持 `std::unique_lock` 进入 `while (!wantStop_ && queue_.empty()) monitor_.wait(lock);`，队列空且没收到关闭信号就睡住、不耗 CPU；醒来后先判 `if (wantStop_) return;`——注意这个判断在取任务之前，意味着关闭信号一到，循环**立即退出**，不再从队列取新任务。只有没关闭时才 `data = std::move(queue_.front()); queue_.pop_front();`，释放锁后到锁外执行 `runCallback(data.first, data.second)`。把任务执行放在锁外，是让工作线程跑长任务时其他线程仍能 `add` 入队。

### 第六步：`stop` 与 `threadMain` 的残留冲刷

`stop()` 置位 + 通知后，`threadLoop` 的退出条件成立并返回；`threadMain` 接着 `FAISS_ASSERT(wantStop_)`，然后 `for (auto& f : queue_) runCallback(f.first, f.second);` 把队列里还没来得及跑的任务全部执行完。这实现了析构注释承诺的「This will also flush all pending work」：关停不丢任务。需要注意，已经从队首取出、正在 `runCallback` 的那个任务不在 `queue_` 里，它会在 `threadLoop` 解锁后照常跑完，也不会丢。

### 第七步：非 threaded 分支的异常收集

顺序路径在 `for` 里 `try { f(static_cast<int>(i), p.first); } catch (...) { exceptions.emplace_back(std::make_pair(static_cast<int>(i), std::current_exception())); }`，跑完整个循环后 `handleExceptions(exceptions)`。一个分片抛错不会提前 `return`，后面的分片照常执行——这与 threaded 分支「全部投递后才 wait」是同一种「不让一个失败拖累其余」的取舍，只是载体从 future 换成了 `exception_ptr`。

### 第八步：析构与 `removeIndex` 的关闭顺序

`~ThreadedIndex` 遍历 `indices_`：threaded 时断言每个 pair 都有 worker，逐条 `stop()` + `waitForThreadExit()`；非 threaded 时断言没有 worker。随后若 `own_indices` 为真才 `delete p.first`。`removeIndex` 逻辑相同，先在 `indices_` 里找到目标，停线程、等待退出、`erase`、调 `onAfterRemoveIndex`，最后按 `own_indices` 决定是否 delete；找不到则抛 `FAISS_THROW_MSG("IndexReplicas::removeIndex: index not found")`——文案里写死 `IndexReplicas` 是历史遗留，`IndexShards` 调用时也会看到这句话。

### 第九步：`reset` 的聚合清零

`ThreadedIndex::reset` 只有三行：`runOnIndex([](int, IndexT* index) { index->reset(); }); this->ntotal = 0; this->is_trained = false;`。它借道 `runOnIndex`，所以每个子索引的 `reset` 都在自己的线程上跑；跑完再把聚合层的两个状态清零。这里不与 `syncWithSubIndexes` 联动，而是直接写死 0 和 false——因为所有分片都被 reset 后，其状态本就该是这两个值。

<figure class="wiki-viz" data-viz="faiss-threaded-shutdown-fork" data-kind="flow-chart" data-title="任务队列空、新任务入队与关闭信号到达时的线程分叉判定"></figure>

## 一次操作里数据怎么变

拿一个 `IndexShards`（`threaded = true`）挂三个分片，看一次 `runOnIndex` 调用前后各线程队列与回执的变化。

| 步 | 主线程动作 | 各 WorkerThread 队列 | future 状态 | 说明 |
|---|---|---|---|---|
| 0 | 构造 + 三次 `addIndex` | 各线程已启动、队列空 | 无 | 每个 `addIndex` 新建一个 `WorkerThread`，构造期用空任务屏障确认就绪 |
| 1 | `runOnIndex(f)` 投递分片 0 | 分片 0 队列长度为 1 | f0 未就绪 | 入队 + `notify_one`，可能立刻被取走 |
| 2 | 继续投递分片 1、2 | 各队列 0–1 条 | f0/f1/f2 未就绪 | **先投完三个**，不等待 |
| 3 | `waitAndHandleFutures` 逐个 `get()` | 工作线程取任务、锁外执行 | 先完成的先置值 | `fut.get()` 阻塞，任务异常在此重新抛出 |
| 4 | 三个 `future` 全部返回 | 队列重新为空 | 全部就绪（true） | 线程回到 `monitor_.wait`，不占 CPU |
| 5 | 调用 `stop()` | 队列仍空 | — | `wantStop_ = true` + `notify_one` |
| 6 | `waitForThreadExit()` | `threadLoop` 见 `wantStop_` 返回，`threadMain` 冲刷残留 | — | `thread_.join()` 回收 |

第 2 步是整个设计的枢纽：如果改成「投一个、等一个」，第 1 步的 future 就会把主线程堵住，分片 1、2 的队列要等分片 0 跑完才有机会入队，三条worker线程实际串行。源码选择先遍历投递、后遍历等待，才让一索引一线程真正换来并行。

### 关停时的两种队列状态

第 5 步若队列为空，`threadLoop` 被唤醒后直接 `return`，`threadMain` 的冲刷循环什么都不做，`join` 很快返回。若队列里还压着任务（比如调用方在 `stop` 前刚投了一批），`threadLoop` 醒来先看到 `wantStop_` 为真就 `return`，残留任务由 `threadMain` 的 `for (auto& f : queue_)` 逐个跑完——这些任务的 `promise` 仍会 `set_value(true)`，只是投递方若已经退出，`future` 对象析构时不会再有人读取这个结果。换言之，「冲刷」保证任务被**执行**，不保证有人**观察**结果。

### 分片不均时的空转从哪里来

假使三个分片的数据量是 10000 / 100 / 100，`runOnIndex` 给每个分片派的是「扫自己那份」的同一形态任务，于是线程 0 忙很久，线程 1、2 很快就跑完回到 `monitor_.wait`。此时 `fut.get()` 仍要等最慢的分片 0——并行度被最慢分片钉死。这不是线程池的缺陷，而是「一分片一线程、无工作窃取」的直接后果：闲着的线程不会去帮忙的线程分担，因为每个分片的状态只属于它自己的线程。分片粒度越不均，加速比越差。

### 异常从子线程到调用方的完整路径

若分片 1 的任务抛异常：`runCallback` 的 `catch (...)` 把它 `set_exception` 进分片 1 的 `promise`；主线程在第 3 步对分片 1 的 `fut.get()` 重新抛出；`waitAndHandleFutures` 的 `catch (...)` 按 i=1 收进 `exceptions`；其余 future 继续被 `get()`；全部跑完后 `handleExceptions` 聚合成一个 `FaissException` 抛出。调用方拿到的异常里带分片号，能定位是哪一片出的错——这正是 `vector<pair<int, exception_ptr>>` 里那个 int 的用途。

## 关键取舍

### 取舍一：一索引一专属线程 vs 全局线程池

专属线程让分片状态免锁——每个索引只被一条线程碰；全局池需要额外的任务亲和性保证，否则同一分片可能被不同线程先后访问，仍要加锁或做内存屏障。代价是线程数随分片数线性增长，无法限流。faiss 把「该开多少分片」的决定权交给调用方，底座本身不做过载保护。

### 取舍二：`deque` 单队列 + 条件变量 vs 工作窃取

每个 `WorkerThread` 只服务一个索引，没有跨线程偷任务的需求，所以用最简单的 FIFO `deque` 加 `condition_variable` 就够。这省掉了窃取算法的复杂度和伪共享，代价是负载不均时闲线程帮不上忙——前述 10000/100/100 的场景就是明证。选它是因为场景规整（同构分片、同形态任务），不是因为池化技术本身更优。

### 取舍三：阻塞等待 vs 自旋轮询

`monitor_.wait(lock)` 让空队列的线程真正睡住，零 CPU 占用；代价是每次入队都要 `notify_one`、每次唤醒都有上下文切换延迟。对「一次查询派发一批任务、之后长时间空闲」的检索负载，这个取舍明显有利——线程绝大多数时间在睡，而不是空转烧核。

### 取舍四：关闭时冲刷残留 vs 直接丢弃

`threadMain` 在退出前把 `queue_` 里剩下的任务全跑完，兑现了「stop 会 flush pending work」的承诺；代价是关停延迟不可控——残留任务跑多久，退出就等多久。另一种做法是收到关闭信号立即丢弃队列、直接退出，退出更快但会静默丢掉已经成功 `add` 的任务（`future` 永远等不到值或被置 false）。faiss 选了「宁可慢退出、不丢已收任务」。

### 取舍五：关闭后误投递静默返回 false vs 抛异常

`add` 在 `wantStop_` 时构造一个 `promise` 并 `set_value(false)` 直接返回，不抛异常。这让关闭竞态变成可观察的状态位而不是程序崩溃；但 `runOnIndex` 的 `waitAndHandleFutures` 只 `get()` 不检查 bool，所以上层感知不到「任务没跑」。这是把责任留给调用方的一个边界：正常生命周期下不会发生，若发生，调试时得回头看 future 的 bool。

### 取舍六：接口不线程安全 vs 内部全面加锁

`indices_`、`isThreaded_`、`count()`、`at()` 均无锁，头文件明说接口本身不是线程安全的。加锁能让容器随意并发改动，但会在每次 `runOnIndex` 派发时引入锁竞争，还会让「索引只能由管家线程触碰」这条更强的约束被掩盖——即使容器加锁，子索引内部状态仍不能在别的线程改。faiss 用纪律换掉了锁开销，把并发收敛到唯一安全入口。

## 边界与常见误解

**误解一：以为 `threaded=false` 只是「开一条线程的线程池」。** 它根本不创建 `WorkerThread`（`addIndex` 往 pair 的 second 塞 `nullptr`），`runOnIndex` 走的是主线程 `for` 循环分支，两套代码路径完全不同。

**误解二：以为 `stop()` 会等到线程真正退出。** 它只置 `wantStop_` 并 `notify_one`，是异步请求；真正阻塞等待的是随后调用的 `waitForThreadExit()`（内部 `thread_.join()`）。两者必须配对使用，析构和 `removeIndex` 都是先 stop 后 wait。

**误解三：以为收到关闭信号后工作线程会先把手头队列里的任务跑完再退出。** 恰好相反：`threadLoop` 醒来后先判 `if (wantStop_) return;` 立即退出循环，残留任务由 `threadMain` 在其后的冲刷循环里跑。任务确实会被执行，但执行点不在 `threadLoop` 里。

**误解四：以为 `future<bool>` 的 bool 表示任务是否成功。** 它只表示「lambda 是否在 worker 线程上被运行」——`true` 是跑了，`false` 是没跑（线程正在/已经关闭）。任务内部抛异常走的是 `set_exception`，由 `fut.get()` 重新抛出，与这个 bool 无关。

**误解五：以为子线程抛异常会让线程死掉、程序崩掉。** `runCallback` 用 `catch (...)` 拦下所有异常并 `set_exception`，工作线程继续存活处理下一个任务；异常被搬运到主线程的 `handleExceptions` 统一抛出，且带分片号。

**误解六：以为一个分片抛错会中断其余分片。** 两条路径都刻意「让其余任务跑完」：threaded 分支先投完所有任务再 `waitAndHandleFutures`，非 threaded 分支在 catch 后继续循环。最后才聚合抛出一个异常。

**误解七：以为可以并发调用 `addIndex` / `removeIndex` 动态改分片。** 头文件明说接口本身不是线程安全，`indices_` 的访问没有锁；分片集合的变更必须在没有并发 `runOnIndex` 的时段做。

**误解八：以为拿到子索引指针就能直接 `add`。** 一旦 `addIndex`，该索引只能由管理它的那条线程通过 `runOnIndex` 触碰；外部直接调用会造成数据竞争。保存子索引指针只适合只读观察其字段，且要自己保证没有并发写入。

**误解九：以为 `own_indices=true` 时 `removeIndex` 只是从表里移除。** 它还会 `delete index`；`own_indices=false` 时所有权仍归调用方。析构同理——默认 `false` 意味着 faiss 不会替你释放子索引，忘记释放就是泄漏。

**误解十：以为 `reset()` 会把 `is_trained` 交给 `syncWithSubIndexes` 推导。** `ThreadedIndex::reset` 直接写死 `ntotal = 0` 与 `is_trained = false`，不读子索引状态；这与 `IndexShards` 的 `syncWithSubIndexes`（从子索引汇总）是两条独立路径。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/impl/ThreadedIndex.h` | `ThreadedIndex` | 模板底座声明，接口不线程安全的约定 |
| `faiss/impl/ThreadedIndex.h` | `indices_` | 索引与 `WorkerThread` 的配对表 |
| `faiss/impl/ThreadedIndex.h` | `isThreaded_` / `own_indices` | 生命周期级线程开关与所有权标志 |
| `faiss/impl/ThreadedIndex-inl.h` | `addIndex` | 维度、度量、重复三道校验后绑定线程 |
| `faiss/impl/ThreadedIndex-inl.h` | `runOnIndex` | 先派后等的 threaded 分支与 try/catch 顺序分支 |
| `faiss/impl/ThreadedIndex-inl.h` | `waitAndHandleFutures` | 逐 future `get()`、按分片号收集异常 |
| `faiss/impl/ThreadedIndex-inl.h` | `removeIndex` / 析构 | stop + wait 的关闭顺序与 `own_indices` 释放 |
| `faiss/impl/ThreadedIndex-inl.h` | `reset` | 借道 `runOnIndex` 清零聚合状态 |
| `faiss/utils/WorkerThread.h` | `WorkerThread` | 五个成员与 `future<bool>` 状态语义的注释 |
| `faiss/utils/WorkerThread.cpp` | `add` | 入队 + 通知；关闭后返回 `false` |
| `faiss/utils/WorkerThread.cpp` | `threadLoop` | 阻塞等待与关闭信号退出的分叉 |
| `faiss/utils/WorkerThread.cpp` | `threadMain` / `runCallback` | 冲刷残留任务与异常转 promise |
| `faiss/utils/WorkerThread.cpp` | `stop` / `waitForThreadExit` | 异步关闭请求与 `join` 回收 |
| `faiss/impl/FaissException.h` | `handleExceptions` | 按分片号聚合异常并统一抛出 |
| `faiss/IndexShards.cpp` | `IndexShardsTemplate` / `syncWithSubIndexes` | 子类钩子的真实调用方 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`ThreadedIndex.h`、`WorkerThread.cpp`、`IndexShards.cpp` 的出处，本页全部符号的来源。
- [faiss C++ API: IndexShards](https://faiss.ai/cpp_api/struct/structfaiss_1_1IndexShards.html)：分片索引的构造参数与 `threaded` 开关说明。
- [C++ std::condition_variable 参考](https://en.cppreference.com/w/cpp/thread/condition_variable)：阻塞等待与 `notify_one` 的标准语义，理解 `threadLoop` 睡醒路径的底层依据。
- [C++ std::future / std::promise 参考](https://en.cppreference.com/w/cpp/thread/future)：回执通道与 `set_exception` 重抛机制，对应本页的异常搬运链。

## 与主核 / AI 的关系

主核的执行层同样要把任务分派到线程并聚合结果。对照这一页，五条工程启示：

1. **状态归属决定并发边界。** 一索引一线程让每个分片状态只在一条线程上被改，用归属关系换掉了锁。给 agent 设计并发模块时，先问「这份状态能不能固定给一条线程」，能就别用共享加锁。

2. **派发与等待要分开。** `runOnIndex` 先投完再等，才让并行真正发生；边投边等会把并行度压回 1。任何「批量任务 + 统一收割」的设计都要检查这个顺序，尤其是 agent 并发调用外部工具时。

3. **关停协议要显式建模。** `stop` 是请求、`waitForThreadExit` 是确认、`threadMain` 冲刷是承诺——三段缺一不可，且「不丢任务」与「快速退出」只能选一头。服务的 shutdown 路径应当有同等的显式状态机，而不是靠析构隐式完成。

4. **异常要带来源、要能聚合。** 子线程异常被转进 `exception_ptr`、按分片号收集、最后聚合成一个可抛异常。这种「不让一个失败拖累其余、最后统一报告并定位来源」的模式，正是 agent 批量执行时需要的错误语义。

5. **安全来自收窄入口，不是到处加锁。** 类接口本身不线程安全，但唯一的 `runOnIndex` 是安全通道。把并发收敛到少数几个受控入口，比在每个字段上加琐细的锁更容易验证，也更容易向调用方解释。
