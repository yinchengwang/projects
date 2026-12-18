---
project: tantivy
feature: executor-cross-segment-parallel
title: Executor 的跨段并行：一次查询怎么把多个段分给多个线程
page_type: feature
schema_version: 2
refs:
  - path: src/core/executor.rs
    symbols: [Executor, SingleThread, ThreadPool, map, multi_thread, single_thread]
  - path: src/core/searcher.rs
    symbols: [search_with_executor, segment_readers, search]
  - path: src/index/index.rs
    symbols: [search_executor, set_multithread_executor, set_executor]
  - path: src/collector/mod.rs
    symbols: [Collector, collect_segment, merge_fruits, SegmentCollector]
  - path: src/reader/warming.rs
    symbols: [warming_executor]
---

# Executor 的跨段并行：一次查询怎么把多个段分给多个线程

## 先讲个场景

想象一家图书馆把书架拆成十几个独立的小房间，每个房间都有自己的索引卡片。你要找一句话涉及的几本书，最快的方式不是一个人挨个房间慢慢翻，而是同时派十几个人各管一个房间，最后把各自的发现汇总。tantivy 的索引恰好就是这样拆的：一个索引由若干不可变的段组成，查询时每个段都要独立地把命中文档扫一遍、算分、挑出自己段内的候选。这些活儿彼此不依赖，天然可以并行。

但并行不是白来的。派出去的人手要有个调度中心，得决定"谁去哪个房间""每个人手上拿什么工具""谁先回来、结果按什么顺序拼回去"。更要紧的是，这些被派出去的人不能各自去翻写操作的台账——否则并发查询会互相打架。tantivy 的做法是让每个任务只携带它需要的那一段的只读视图和一份预先算好的查询计划，工作线程不需要碰任何写端状态，干完把结果丢回一个信箱就结束。

这一页要讲清的就是这个调度中心：它怎么把段变成任务、默认为什么不并行、开了线程池之后又怎样按段切活、结果顺序靠什么保证不乱。读完你会明白一个常被误解的事实——它的并行粒度是段，不是文档，因而一个巨大单段无论开多少线程都快不起来。

<figure class="wiki-viz" data-viz="tantivy-executor-gantt" data-kind="timeline-gantt" data-title="四个段分配到两个工作线程的时间轴"></figure>

## 一句话职责

`Executor` 把一批段级的搜索任务映射到单线程顺序执行或 rayon 线程池并行执行，只负责调度与回收结果，不解析查询、不打分、不持有任何写端状态；它也不是自动加速器——默认实现就是调用线程里跑一遍。

## 机制是什么

### 它解决什么

第一，它把"按段扇出"这件事从搜索主流程里抽出来，让 `search_with_executor` 只需造一次查询计划，然后把每个段交给 `collect_segment` 处理，调度细节全交给执行器。第二，它让单线程与多线程共用一套代码路径——同一段收集逻辑，换个执行器就能并行，收集器本身不用改。第三，它保证了结果的确定性顺序：线程池版本为每个任务记住原始下标，回收时按下标填坑，返回顺序与段顺序严格一致，不会因为线程完成先后不同而让分页结果漂移。

### 它不解决什么

**其一，它不做文档级切分。** 任务数等于段数，一个段就是一个不可再分的任务。单段索引上开线程池毫无帮助，源码注释直说"对单个大段无能为力"，这一点后面反复强调。

**其二，它不是吞吐优化。** 并行只降低单条查询的平均响应时间，源码注释明确写"不会提升吞吐，实际上可能有害"——因为多条查询原本可以各自占一个线程，现在一条查询抢占多个 worker，反而互相争抢。

**其三，它不决定用不用并行。** 用哪种执行器由 `Index` 持有：默认 `SingleThread`，必须显式调用 `set_multithread_executor` 才会换成线程池。执行器只是执行策略，不是自动开关。

**其四，它不负责一致性。** 段集合的一致性由 `Searcher` 快照保证，执行器拿到的任务参数就是那一刻的段读端列表，它自己不判断新老。

### 上下游是谁

上游是 `Index`：它持有执行器实例，通过 `search_executor` 暴露给 `Searcher`，并由 `set_executor` / `set_multithread_executor` 配置。预热子系统 `warming.rs` 里的 `warming_executor` 也复用同一个枚举，按线程数决定预热时是否并行。下游是收集器体系：`Collector` 的 `collect_segment` 是真正被调度的任务体，`merge_fruits` 负责把各段结果收拢。核心调用点在 `src/core/searcher.rs` 的 `search_with_executor`，调度实现在 `src/core/executor.rs` 的 `map`。

<figure class="wiki-viz" data-viz="tantivy-executor-fallback" data-kind="flow-chart" data-title="执行器选择与段数限制的并行分支"></figure>

## 数据结构长什么样

`Executor` 本身是一个枚举，只有两个变体。理解它要分两层看：执行器实例这一层很薄，真正"装进任务队列"的东西在 `map` 的泛型参数里。

**执行器实例的字段布局**（64 位平台，宽度按 Rust 官方 ABI 口径）：

| 变体 | 载荷类型 | 宽度 | 为什么是这个宽度 |
|---|---|---:|---|
| `SingleThread` | 无载荷 | 0 字节 | 零大小类型，仅作标记，不占栈空间 |
| `ThreadPool` | `Arc<rayon::ThreadPool>` | 8 字节 | Arc 是一个指针宽度，内部含强/弱计数各一 usize |

枚举整体会带一个判别式（discriminant），所以 `Executor` 的栈上大小约为一个指针加一个判别槽；对比一下，如果直接存 `rayon::ThreadPool` 值而不是 Arc，就要为整个池对象付空间，也无法被 `Clone` 成多份共享——源码给 `Executor` 派生了 `Clone`，靠的就是 Arc 的引用计数克隆。这个布局还带来一个便利：`search_executor()` 返回的是 `&Executor`，调用方只借用一个指针大小的句柄，不会复制线程池。`Clone` 的两个分支因此都是 O(1)：单线程分支克隆零大小标记，线程池分支只递增 Arc 的强引用计数。

`single_thread()` 与 `multi_thread(num_threads, prefix)` 是两个构造函数。前者返回一个没有载荷的 `Executor::SingleThread`；后者用 `rayon::ThreadPoolBuilder` 设置线程数与线程名前缀，再 `build()?` 并包进 Arc——`build` 返回 `Result`，所以线程池创建失败（例如线程数非法）会向上传播，不会静默退回单线程。

**任务参数的字段布局。** `map` 接收 `args: impl Iterator<Item = A>`，在搜索路径里 `A` 就是 `segment_readers.iter().enumerate()` 产出的二元组：

| 组成 | 类型 | 宽度 | 为什么 |
|---|---|---:|---|
| 段序号 | `usize` | 8 字节 | `enumerate()` 的计数，进入收集器前转成 `u32` |
| 段读端 | `&SegmentReader` | 8 字节 | 借用的胖度为零的引用，指向快照里的只读视图，任务不拥有它 |
| 查询计划 | `&dyn Weight` | 16 字节 | trait 对象胖指针（数据指针 + 虚表指针），只造一次，被所有任务共享借用 |
| 结果槽 | `Option<R>` | 取决于 R | `result_placeholders` 按任务数预分配，None 表示尚未回收 |
| 回传消息 | `(usize, R)` | 8 字节 + R | 经 crossbeam 无界通道发回，下标用于回填坑位 |

注意"每个任务自带 scorer"这句话的准确含义：任务携带的是段号与段读端，scorer 是在 `collect_segment` 内部由 Weight 在该段上现造的，Work 线程因此完全不需要访问写端——它只读段文件、只读预编译好的 Weight。这正是并行安全的根基。

**为什么必须是借用而不是拥有。** 任务参数里的 `&SegmentReader` 与 `&dyn Weight` 都是借用，它们的生命周期由 `pool.scope` 包住——scope 保证所有 spawn 的任务在离开作用域前结束，因此这些引用不会变成悬垂指针。如果改成把段读端移动进任务，就要么克隆整个段读端（包含倒排、fast field、fieldnorm、alive bitset 等一堆对象，代价巨大），要么用 Arc 包一层引入引用计数开销。借用让任务队列保持极薄：一个段号加一个引用，任务本身的构造几乎免费。并发安全的最后一道锁在搜索路径之外——段文件不可变，写端只追加新文件并换元数据指针，工作线程自始至终没有写端对象可以触碰，也就不存在"边读边写"的竞态。

**结果槽为什么要预分配成定长 `Vec<Option<R>>`。** 因为 map 的根本契约是按输入顺序返回 `Vec<R>`：输入迭代器是段列表的 enumerate，输出第 i 项必须对应第 i 个段。线程池里任务完成顺序不确定，唯一可靠的办法就是先按 `num_fruits` 开好固定数量的坑，每个任务回传时带上自己的下标 `pos`，收集方写 `result_placeholders[pos]`。这个结构还顺带提供了完整性校验——最后拍平时若长度不等于 `num_fruits`，就说明有任务没回传，报内部错误，而不是悄悄少返回一个段的结果。

<figure class="wiki-viz" data-viz="tantivy-executor-task" data-kind="struct-layout" data-title="搜索任务携带的段号与共享查询计划"></figure>

## 怎么实现的

### 造计划，只造一次

`search_with_executor` 的第一行是 `query.weight(enabled_scoring)?`。这一步把查询编译成 `Weight`，其中已经算好了 BM25 的 idf 等跨段统计。整个查询周期只造一次，随后所有段任务共享这一个计划的引用。这就是为什么跨段统计必须在扇出之前完成——idf 依赖全索引文档频率，逐段各自算既浪费又不一致。

### 先校验再扇出

紧接着是 `collector.check_schema(self.schema())?`，在真正开任务之前先确认收集器与 schema 兼容（比如按某字段排序但该字段不是 fast field，就在这里报错）。把校验放在开线程之前，避免任务都跑起来才失败——既省去无谓开销，也让错误直接冒泡到调用方。

### 单线程分支：直接 for 循环

`map` 匹配到 `SingleThread` 时，代码刻意不用 `collect`——注释说 collect 会让栈追踪膨胀、妨碍性能剖析。实现是先 `Vec::with_capacity(args.size_hint().0)`，再逐个 `result.push(f(arg)?)`。遇到 `Err` 立即 `?` 返回，后面的任务不再执行。这是默认路径，也是绝大多数用户的实际路径。

### 线程池分支：先收齐参数

`ThreadPool(pool)` 分支先把迭代器收成 `Vec<A>`，记下 `num_fruits = args.len()`。这一步是有意的：后面每个任务要 `enumerate()` 拿下标，且要按任务数预分配结果槽，必须先知道总数。收成 Vec 也意味着 `args` 的惰性被消费掉，任务列表在 spawn 前就固定了。

### 用 scope.spawn 扇出，借用而非移动

线程池分支建一个 `crossbeam_channel::unbounded()`，在 `pool.scope(|scope| { ... })` 里对每个 `(idx, arg)` 调 `scope.spawn`。关键写法是 `let f_ref = &f; let fruit_sender_ref = &fruit_sender;`——注释明确说这么做是因为不想让闭包与发送者被 move 进每个任务；取引用后，所有任务共享同一份收集逻辑与同一个发送端。每个任务执行 `f_ref(arg)`，把 `(idx, fruit)` 发回通道。`scope` 的语义保证这些借用在 scope 结束前有效，任务跑完才继续往下走。

### 按下标回填，顺序与段一致

回收阶段预分配 `result_placeholders: Vec<Option<R>>`，长度等于任务数，初值全 None。遍历 `fruit_receiver`，每收到一个 `(pos, fruit_res)` 就把 `fruit_res?` 填到 `result_placeholders[pos]`。注意这里的 `?`：任何一个任务返回错误，整个 `map` 立即返回错误。收齐后把所有 Option 拍平成 `Vec<R>`，若个数不等于任务数就报内部错误——这是在防御"有任务静默丢失"的情形。

### panic 必然传播

文档注释承诺：无论哪个分支，任务里的 panic 都会传播给调用方。单线程分支靠直接调用自然传播；线程池分支靠 rayon `scope` 的语义。测试 `test_panic_propagates_single_thread` 与 `test_panic_propagates_multi_thread` 固化了这一点，后者连 panic 消息都传不出来（注释坦白承认这是局限）。所以段内 scorer 抛 panic 不会静默产生半份结果。

### 结果与代价的收敛

`search_with_executor` 拿到 fruits 后调 `collector.merge_fruits(fruits)`。例如 TopDocs 会把每段的前 K 名再归并成全局前 K，Count 会把各段计数相加。至此执行器的职责结束：它不知道也不关心 Fruit 是什么类型，泛型参数 `R` 让它对收集器完全透明。

## 一次操作里数据怎么变

以"4 个段、线程池 2 个 worker、段 0 和段 2 体量大、段 1 和段 3 小"为例。每步只改变一处状态：

| 步 | 动作 | 任务队列 | worker 状态 | 结果槽变化 |
|---|---|---|---|---|
| 1 | `search_with_executor` 造出唯一 `Weight` | 空 | 两个 worker 空闲 | 全部 None |
| 2 | `args.collect()` 收成 4 个 `(idx, &SegmentReader)` | 4 项待发 | 两个 worker 空闲 | 全部 None |
| 3 | `scope.spawn` 段 0 与段 1 | 剩 2 项待发 | worker A 跑段 0、worker B 跑段 1 | 全部 None |
| 4 | 段 1 先完成，发送 `(1, fruit1)` | 剩 2 项待发 | worker B 空闲，取段 2 | 槽 1 = fruit1 |
| 5 | 段 0 完成，发送 `(0, fruit0)` | 剩 1 项待发 | worker A 取段 3 | 槽 0 = fruit0 |
| 6 | 段 2、段 3 依次回传 | 空 | 两个 worker 空闲 | 槽 2、3 填好 |
| 7 | 拍平 4 个槽，交 `merge_fruits` | 空 | 空闲 | 变成有序 `Vec<R>` |

为什么是这个顺序：必须先收齐参数才能预分配槽位与按下标回填，否则不知道该开几个坑。反过来如果边生成任务边发送，就无法用下标保证结果顺序，分页会出现"同样的查询两次返回顺序不同"的 bug。另一个细节是完成顺序与段顺序无关——段 1 比段 0 先回，靠下标回填把顺序纠正回来。

worker 空闲时的取任务顺序也值得说清：线程池的 worker 没有固定绑定的段，谁空了就去 `scope` 里领下一个未执行的 spawn。上表里段 1 先完成后 worker B 立刻接手段 2，段 0 跑完的 worker A 再接手段 3——这与"大段独占线程、小段排队"的说法不矛盾：大段在执行期间确实占满一个 worker，但小段完成后 worker 会继续消化队列。真正决定总耗时的，是两个大段无法被进一步切分，段 2 必须等 worker B 空出来才能开始，于是 74 个时间单位的下界被锁死。

再看"每步只改一处"的 discipline：第 3 步只新增了槽 1 的值，没有动其他槽；第 4 步只把 worker A 的当前段从 0 换成 3。读者如果把这些状态列在一起看，就能清楚看到因果关系——正因为槽位按段号回填，最终拍平的顺序才等于段顺序，而不是完成顺序。若反过来让先完成的先入结果队列，同样一次查询的返回顺序就会随机器负载变化，上层的分页与 diff 测试全部不可靠。

## 关键取舍

### 取舍1：为什么按段切而不是按文档切

按文档切能均匀负载，但要为每个文档单独造游标与打分上下文，成本远超文档本身的处理。代价是大段会独占一个 worker，出现长尾——上表里段 0 和段 2 明显更慢，整体响应时间由最慢的段决定。换成按文档块切分，负载更均匀，但要重新设计 scorer 的可分割状态和跨块统计共享，tantivy 选择不做这份复杂，接受"单大段无能为力"的诚实边界。

### 取舍2：为什么默认单线程而不是默认并行

默认在调用线程跑，省掉线程池的创建与任务调度开销，小索引和单段场景最快。代价是用户若想降低延迟必须手动 `set_multithread_executor`，很多人不知道这一步，误以为 tantivy 天然并行。换成默认多线程，会让低并发场景多付调度成本，还可能因抢占 worker 损害整体吞吐——源码明确注释了这一点，所以默认选保守。

### 取舍3：为什么结果用下标回填而不是完成序

按完成序收集实现更简单，但返回顺序会随调度波动。代价是维护 `Vec<Option<R>>` 与一次拍平，多占一点内存与一次遍历。换成完成序，分页、top-K 归并、结果对比全部失去确定性——对搜索服务是灾难。这里用一点内存换确定性，非常划算。

### 取舍4：为什么 panic 不吞掉

吞掉 panic 能让"一条查询失败不影响其他段"，代价是可能返回部分结果而调用方毫不知情。源码选择传播——测试固化了两个分支都 panic。换成吞掉，调用方会拿到看似正常但缺段的结果，比直接失败更危险。

## 边界与常见误解

**误解1：以为设了多线程执行器，一个 1000 万文档的单段就会变快。** 实际任务数等于段数，单段只 spawn 一个任务，并行度上限被段数卡死。源码注释直接说对单大段无能为力，想提速要靠合并策略把段变多，或靠多个查询并发。

**误解2：以为段数小于线程数时代码里有"自动退化为串行"的分支。** 实际没有这个显式分支；线程池版本仍对每个段 spawn 一个任务。段数为 1 时"结果上"等于串行，且默认执行器本来就是 `SingleThread`，需要显式调用 `set_multithread_executor` 才会建池。图 2 展示的是执行器选择与任务数上限的真实分支，而非一个不存在的降级判断。

**误解3：以为并行会提升服务整体吞吐。** 实际相反，源码注释说它"不提升吞吐，实际可能有害"，只降低单条查询的平均响应时间。高并发服务若把每条查询都铺满线程池，反而互相争抢 worker。

**误解4：以为工作线程会各自重新算一遍 idf。** 实际 `Weight` 只在 `search_with_executor` 开头造一次，跨段共享同一份引用；每段现造的是 scorer，不含跨段统计。

**误解5：以为某段任务失败会返回其余段的部分结果。** 实际 `fruit_res?` 让任何 `Err` 直接冒泡，panic 也会传播，不会静默产出半份结果。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/core/executor.rs` | `Executor` | 执行器枚举：单线程与线程池两个变体 |
| `src/core/executor.rs` | `map` | 任务扇出、下标回填、panic 传播的核心实现 |
| `src/core/executor.rs` | `multi_thread` | 用 rayon 按线程数建池 |
| `src/core/searcher.rs` | `search_with_executor` | 造一次 Weight、按段扇出、归并 Fruit |
| `src/index/index.rs` | `set_multithread_executor` | 把默认单线程执行器换成线程池 |
| `src/collector/mod.rs` | `collect_segment` | 被调度的段级任务体 |
| `src/reader/warming.rs` | `warming_executor` | 预热路径复用同一执行器抽象 |

## 参考

- [tantivy 源码：executor.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/core/executor.rs)
- [tantivy 源码：searcher.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/core/searcher.rs)
- [rayon 官方文档：scope 与线程池](https://docs.rs/rayon/latest/rayon/)
- [tantivy 官方文档](https://docs.rs/tantivy/latest/tantivy/)

## 与主核 / AI 的关系

主核 `engine/db/` 的并行执行可以按块或分区切分，粒度可配；tantivy 的并行度上限被段数锁死，源码自己承认这是"rather naive"的实现。这是两种存储哲学的直接投影：主核的页可变、需要复杂并发控制，因而把并行做进计划层；tantivy 的段不可变、几乎无段内并发，因而把并行做成一层薄薄的按段扇出。

对 agent 工程有三点启示：其一，**并行的粒度决定了收益上限**，如果数据切分天然不均（段大小差异大），再多线程也有长尾，要先把切分做对；其二，**默认行为是产品决策**，把并行设为可选而非默认，避免小场景倒贴调度成本，这个"保守默认"值得在文档里讲清；其三，**结果顺序的确定性要用结构保证**（下标回填），而不是靠调度器的偶然行为，否则分页与复现都会出问题。
