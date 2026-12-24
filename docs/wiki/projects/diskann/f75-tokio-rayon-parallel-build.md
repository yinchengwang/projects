---
project: diskann
feature: tokio-rayon-parallel-build
title: "构建的并行调度：Tokio 派任务、内部算法可再并行，两级工作并非总是越多越好"
page_type: feature
schema_version: 2
refs:
  - path: diskann-benchmark-core/src/build/api.rs
    symbols: [Build, Parallelism, BuildResults, BatchResult, build, build_tracked, build_inner, ControlBlock, Chunks]
  - path: diskann-benchmark-core/src/build/graph/single.rs
    symbols: [SingleInsert, build]
  - path: diskann-benchmark-core/src/build/graph/multi.rs
    symbols: [MultiInsert]
  - path: diskann-benchmark-core/src/tokio.rs
    symbols: [runtime, runtime_with]
  - path: diskann-benchmark-core/src/rayon.rs
    symbols: [runtime_with]
  - path: diskann-tools/src/utils/ground_truth.rs
    symbols: [compute_ground_truth_from_data]
---
## 先讲个场景

给一份很大的向量集建索引时，若每批数据都等上一批完全写完再开始，机器有多个处理器却只能忙一个；如果把所有计算都交给同一个线程池，又可能最常见耗时的异步存储读取没有填满工作线程。DiskANN 基准核心把两件不同的事情拆开：外层切分可并行处理的记录范围，底层选一个插入或训练算法执行。有时外层的批量并行很合适，有时内层已有并行，再套外层争夺资源只会增加开销。理解哪些层有工作、由谁分配，比只看线程数或最大同时任务数更有用。下面先分清这个仓库里究竟采用哪个执行器，再说明调度器如何派发一个范围，以及哪些是源码中真正负责并行的部分。若只看任务数，会把所有忙碌都误归到同一层。


## 一句话职责

`diskann-benchmark-core::build` 的 `Build` trait 把一个范围变成异步构建任务，`Parallelism` 决定固定、动态或单执行者切分；`build_tracked` 把任务派给已给的 Tokio 运行时并收集每批结果。另有独立 rayon 线程池和管理正确性工具用于某些计算；两个调度库不是同一个可互换线程数开关。

## 机制是什么

`Parallelism::dynamic(batchsize, ntasks)` 用原子 `ControlBlock` 的 `fetch` 式 CAS 领取下一段 `[start,end)`，每个被 spawn 的任务循环 `next()`，吞下若干批直到取不到；因此较快的任务可以多做几批，没有静态把每个数据片的长度提前锁死。`Sequential` 只是这个动态算法的单任务版本，批仍存在，并不是每个构建 call 只给一个数据项。`Fixed` 先用 `PartitionIter` 把输入按任务数分成尽量均衡的连续范围，再在每段内按 `Chunks` 切批；`batchsize` 为 `None` 时整个分区进入一次 `build`，不是自动选某个小值。

**外层工作量与数据索引单位不同。** `Build` 的对象负责 `num_data()` 并有异步 `build(range)`；`SingleInsert` 在一个范围里循环调用索引插入，`MultiInsert` 先把范围子视图转为拥有的矩阵并带上输入 ID，再调用一次 multi-insert。外层每批是一个调度单元；内层 multi-insert 自己的批次和并行由其他参数控制。多路并发调用情况的约束写在 `multi.rs` 注释及调用点上，不能仅由 `ntasks` 决定最终有没有同时写同一图。

**Tokio 是异步执行，Rayon 是阻塞计算的线程池。** `tokio::runtime(num_threads)` 用 `Builder::new_multi_thread().worker_threads(n)` 建运行时，实际并行度取决于任务有没有被这些工作线程继续轮转。Rayon 的另一个 `ThreadPoolBuilder` 可能用于离线真值或矩阵批计算的 `par_iter_mut`，通常从另一层同步调用；不能说每个 `Worker` 都额外拥有一个 Rayon 线程，也不能把环境里的线程数当成本代码算好的总线程数。


## 数据结构长什么样

`Parallelism` 有三种枚举项。`Dynamic { batchsize: NonZeroUsize, ntasks: NonZeroUsize }` 中，前者是单批数据范围的尺寸上限，后者是创建异步执行者数；`Fixed { batchsize: Option<NonZeroUsize>, ntasks: NonZeroUsize }` 中先按任务数切连续段再选择细分批；`Sequential { batchsize }` 的 `ntasks` 等价为一。这里的 `NonZeroUsize` 防止零批或零任务走错分支，实际的大小适配和运行时创建仍可能报错。

`BatchResult<T>` 以外包结果类型承载每批范围、执行时间与构建输出。`BuildResults<T>` 汇总每批结果并暴露端到端时长。按运行时任务分组的内部记录保留 `Vec<Vec<BatchResultsInner>>`，首个下标对应派出的任务编号，而不是把时间线一摊平后按结束顺序排列。因此同一线程池完成先后可能与报告中的分组位置不同。决定可复现性时要看任务是否消耗共享状态、图的维护、结果与其观测方式之间的交错，不能只按分组标签读。

`ControlBlock` 内是 `AtomicUsize` 头和最大数据点数，以及一个非零批大小。CAS 至多推进到 `num_data`，不会跨过声明的末尾；到 `next == start` 时返回 `None`。固定路径的 `Chunks` 则是 `current`、`end` 与 `chunk_size` 的小迭代器，每次取小段，最后的实际长度小于给定值仍返回。动态用完还剩不足批的数据也照样交给下一次执行，利用每次范围的左闭右开界。

**结果与输入各有归属。** 对于单插入，共享矩阵和任务范围决定每个执行者读的行；对于多插入，子视图变为一份拥有型批供内部调用，外部任务不必保留单独改写那份数据。范围本身可从低到高算 ID，但插入改变的是共同索引的邻接图。因此对输入列表的结构了解，并不足以推导一次并行执行后图会与另一种分派先后相等；公平调度也不能替代对并发写关系的检查。

**输入分配并非零拷贝基线。** `SingleInsert` 直接持数据矩阵并给范围行切片；`MultiInsert` 当前在 `build(range)` 中取子视图后 `to_rowmajor_owned()`，随即将拥有的向量和范围 ID 交给索引。两个入口数据可能已经被共享为 `Arc`，但并发还涉及多个数据副本、插入暂存、消息队列与图缓存。任务数少方便控制，不代表所有内存随线程线性分配；任务数多也不等于能把这些副本容量缩成每个任务平均份额。



<figure class="wiki-viz" data-viz="diskann-f75-lanes" data-kind="timeline-gantt" data-title="固定切分与动态领取的示意差别：横向时间不是实测，只显示谁先空下来"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f75-lanes.html" title="固定切分与动态领取的示意差别：横向时间不是实测，只显示谁先空下来" loading="lazy" style="width:100%;min-height:560px;border:0;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f75-dispatch" data-kind="flow-chart" data-title="外层调度决策：同一个 Build trait，在动态、固定、单执行者间用不同派发方法"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f75-dispatch.html" title="外层调度决策：同一个 Build trait，在动态、固定、单执行者间用不同派发方法" loading="lazy" style="width:100%;min-height:560px;border:0;border-radius:8px"></iframe>

## 怎么实现的

### 1. 驱动者在已存在的运行时上执行整段 build

`build_tracked` 用传入的 `&tokio::runtime::Runtime` 做 `block_on`，构造内部 `build_inner` future；`build` 不创建新运行时，只调用 `build_tracked(..., None)`。因此建一个带 n 工作线程的运行时不保证实际启动 n 个构建任务，也不负责替调用者选 CPU 亲和性。由具体路径设置 `ntasks`，内层又可能阻塞或提供异步等待。用不对的运行环境，取决于是否在运行时线程内调用和嵌套的 block 策略。不能因为同为 async 就认为调用方无需指定运行器。

### 2. 动态执行者抢同一张原子卡

`build_inner_dynamic` 对每个 `(0..ntasks.get())` 创建执行 future，共享 `Arc` 的构建对象、控制块、进度回调。每次 `.next()` 用 CAS 取得连续范围；范围被确认后该执行者调用 `build_clone.build(batch.clone()).await`。仅在完成后读其时长、调用 progress 并保存一份结果。失败会沿 `?` 返回到该任务的 `JoinSet` 等待方。这里没有在每个失败后盲目重置全局头、把所有数据重新派出的设计，不能把框架描述为内建的任意失败重试或断点续跑。

### 3. 固定分片用另一种工作区策略

`build_inner_fixed` 先创建一组分区 future，每个拿到一个 `PartitionIter` 的连续段。若设置了批大小就通过 `Chunks` 进一步切；没有设置时只有非空分区会调用 `build`。数量为奇数等非整除的情况，最后的区间可能小，固定线程容易在长批结束后先后停下。它并不像动态派发那样在别的任务结束后再领取尾批。若任务数大于数组点数，部分分区可以空，不能默认全数组在空区间也应产生结果。

### 4. 运行结果属于任务，不属于数据排序结果

各执行 future 把 `BatchResultsInner` 放进自己的 `Vec`，等待所有 handle 后按创建顺序组成外层任务组；之后包装成 `BuildResults`。不同批可能共享索引写入路径，不保证输出按原数据顺序到达，也不保证完成时间相同。端到端计时在这些工作都等待结束之后取值。此时创建 runtime、构造对象、头尾写盘等是否包含在端到端时间中也要具体看，不能仅看该计时字段就认定测量了程序从零到完成的全部工作。

### 5. 进度回调在每次完成之后，且可能被并发调用

动态代码在异步任务内取时间，成功后调用 `p.progress(batch.len())`。所有任务共享进度接口，这意味着实现需要处理并发调用；数值提前按批大小无效时不能靠进度数判断成功，因为回调描述完成量、外层收集结果才持有结果。进度函数的最后 `finish` 在等待全部 handle 之后调用一次。对 UI 或日志写入是否妥善处理并发事件由具体实现决定，本层没有加一把全局互斥来帮它串行化。

### 6. 内层并行是另一种资源限制

具体算法可能选择自己的多插入批与并行策略。构建层把内层任务当成外部一个可等待的 `build(range)`，不能检测它内部用了多少线程或把它提前限流；也不因外层已并行就自动关掉内层并行。外层 `Sequential` 使范围不跨执行者，内层仍可以工作。因此要看实际使用 `SingleInsert`、`MultiInsert` 还是其他实现，并对照它们自身参数与文档；两者层叠是结构事实，最优共存数没有在通用 API 里自动推导。

### 7. 线程池着哪个依赖的职责不同

虽然 `build` 的并发编排是 Tokio，仓库的其他离线任务确实用 Rayon；例如真值计算中的 `par_iter_mut` 与 `create_thread_pool` 走自己的同步任务池。`diskann-benchmark-core/src/rayon.rs` 在受控辅助位置上提供建立 `rayon::ThreadPool` 的入口，`tokio.rs` 的测试只断言配置的 `num_workers()`；这不是同时全量基准的吞吐或资源占比测量。页面所说的“多线程构建”并不能以 Rayon 来概括整个 Tokio 构建路径。

### 8. 时间坐标和测量有效性

`ControlBlock` 的数组范围、固定分区、调度时间和每个批输出是四类不同信息。调度开始时 `Instant::now()`，批结束时算时间差，外层在结束等待后算 whole-span 时长。重复实验的机器安静程度、上次留下缓存、磁盘频宽或任务逆序都会改变观测，但调度打印的是运行时间，不是规范化的理论 CPU 周期。内存压力也可能使调度者等待或增发开销；建议以受控测量选择参数，而不是把模式名称当作通用加速器。

## 一次操作里数据怎么变

一次启动先把运行器设置为期望的工作线程数。运行期间，业务 future 可能在等待批数据时让出控制，其他 future 可用于推进；并发数和可执行工作数不是同一种统计。仅用线程数乘批长度推算最长耗时会漏掉排队、IO和循环调度。假设四条逻辑任务时间不等、固定策略先按任务数分好各自区域，后两条不再登机领取尚未处理区域；长任务尾段导致其他线程先空闲。动态策略在每批完成后从原子头继续领取，少于三批只剩一段的也照样产生结果。这里是抽象时序例子，不是对本机硬件或生成器耗时的预测或实际曲线数据。

一个 multi-insert 作业则由外层把一段向量切片变成拥有型批，带上全部对应 ID 进入内层并发，写图状态的并发控制和并行由内层接收。完成的批返回其输入范围与输出，按所属外部执行者分组；中途失败可让等待返回错误，已经完成的局部不一定被撤销。只有所有观察所需的写入都成功且报告确实收集到，才能用结果数证明本次批量工作覆盖完整输入。单独追踪一批的成功与完成后是否还须等待其他任务，是理解这张报告的前提。

结果对象还保留类型擦除前后的关系：内部各批的输出是 `Box<dyn Any + Send>`，顶层按原构建类型转回具体值，再组装面向调用者的扁平 `output` 列表。这个列表的每项附加原来的任务编号和输入范围，而不是重新排序所有批次。若只想读吞吐和耗时，可以看总墙钟与各批延迟；若想证明一个编号范围已经处理，则需要看其范围字段和返回记录。两类问题不能靠同一组总和代替，尤其是异常时有错误又夹杂未完成批的情况。

## 关键取舍

动态调度用共享原子头换负载平衡，可能会产生任务切换和 CAS 竞争；固定分区减少协调但容易尾部不均。批太小会频繁调度和记结果，批太大又不好补空，索引写入本身的批内候选与存储瓶颈也要配合。减少外层并行数有可能给阻塞内层或 Rayon 工作留出核，不一定越少越慢，越多的线程也不能保证更多吞吐。任务是切片或范围不保证对索引完全独立，对共享图内部仍需有正确的并发语义；本节仅按源码描述可调度的单位与接口，不在没有实验数据时编造曲线和最优值。

## 边界与常见误解

- **不是仓库内没有 Rayon，也不是所有构建都靠它。** 当前 benchmark-core 的分派主体是 Tokio，独立真值等代码另有 Rayon 线程池；并行工具名字和实际调用链不得互换。
- **不是线程数越大总耗时单调变短。** 调度开销、任务尾部、存储竞争和内存压力都可能让收益停住或变差；表中不承诺曲线或临界值，需按实际负载测量。
- **不是把 `MultiInsert` 包给多个固定任务就自动安全或更快。** 多插入的内层也可并行，外层还要核对所用策略与实现是否支持多执行者同时访问。源码有这种用法边界，不能只看独立向量段推断共享图无冲突。
- **不是任务区间不重叠就已保证完整构建。** 每个 range 的 ID 可以不同，算法却在同一索引写邻接、处理图更新与缓存；发生错误时没有把所有成功批撤销后再录一个整体结果。这样它更适合测量与调度，不提供通用数据库事务。
- **不是结束时间的平均值全相同。** 批范围、延迟、端到端时间、端到端含初始化的边界与线程池资源都不是一个变量。性能报告要读字段实际定义，不拿某次线程数加倍的示意推为实测结果。

## 源码落点

| 位置 | 符号 | 观察点 |
|---|---|---|
| `diskann-benchmark-core/src/build/api.rs` | `Parallelism`、`ControlBlock`、`Chunks` | 动态与固定划分 |
| `diskann-benchmark-core/src/build/api.rs` | `build_inner_dynamic`、`build_inner_fixed` | Tokio 派发与每组结果收集 |
| `diskann-benchmark-core/src/build/graph/multi.rs` | `MultiInsert` | 外层范围变成内层批并提醒内部并行 |
| `diskann-benchmark-core/src/tokio.rs`、`rayon.rs` | `runtime`、`runtime_with` | 两种线程池的设施分离 |
| `diskann-tools/src/utils/ground_truth.rs` | `compute_ground_truth_from_data` | Rayon `par_iter_mut` 的真实调用 |

## 参考

- [DiskANN 仓](https://github.com/microsoft/DiskANN)：`diskann-benchmark-core` 的 build 调度实现及自带测试。
- [Tokio runtime 文档](https://docs.rs/tokio/latest/tokio/runtime/)：多线程调度器的语言侧含义，不等同于本项目批大小的指导值。

## 与主核 / AI 的关系

批量容差搜索中的扫描、嵌入离线预处理与索引创建都面临任务不均匀的问题。把用户请求的可等待点与内层计算分开，可以避免所有层各自默认开满线程；而正确性要靠共享数据实现自己的约定，不能靠切片互不为空推过去。对主核而言，两套调度器共存是现实需求，关键是在每次集成时明确由谁分配工作、谁等待 IO、计数与失败如何回到上层；这些设计选择不应假装成一条由线程数决定的速度规律。




<figure class="wiki-viz" data-viz="diskann-f75-scheduler-boundary" data-kind="arch-layers" data-title="执行层和计算层分开看：异步编排、内层图算法、同步计算池可能同时出现"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f75-scheduler-boundary.html" title="执行层和计算层分开看：异步编排、内层图算法、同步计算池可能同时出现" loading="lazy" width="100%" height="560" style="border:0;border-radius:8px"></iframe>
