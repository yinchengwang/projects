---
project: quickwit
feature: alloc-tracker-callsite-threshold
title: "分配跟踪器：两张不扩容的哈希表，靠调用点累加值与已报告值的差距触发上报"
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-common/src/alloc_tracker.rs
    symbols: [Allocation, AllocStat, TrackerStatus, Allocations, Default, AllocRecordingResponse, ReallocRecordingResponse, init, record_allocation, record_reallocation, record_deallocation]
---

# 分配跟踪器：两张不扩容的哈希表，靠调用点累加值与已报告值的差距触发上报

## 先讲个场景

要在索引流水线里回答「谁在偷偷分配内存」。做法通常是给分配器挂一个钩子，每次 `malloc` 记一笔带调用点信息的账。但钩子本身就在分配路径上：如果记账时又去分配内存（比如插入哈希表触发扩容），就会递归调用自己，轻则统计失真，重则栈溢出。

更隐蔽的问题是「释放时怎么知道这块是哪个调用点分配的」。分配器只知道地址与大小，调用点信息在分配那一刻才有，必须自己存下来；而存这份映射的表又不能扩容。这几个约束叠在一起，决定了整个模块的形状。

Quickwit 的 `alloc_tracker` 把约束写在源码注释里：「keys and values in these maps should not allocate」与「we assume HashMaps don't allocate if their capacity is not exceeded」。于是整个模块的设计被两条硬约束推着走：表要在构造时一次性开够容量、满则停止记账而不是扩容、上报要在不分配的前提下完成。

## 一句话职责

`Allocations` 持有两张表：一张从内存地址到 `Allocation`（调用点散列与大小），一张从调用点散列到 `AllocStat`（次数、累计字节、上次上报字节）。`record_allocation`、`record_reallocation`、`record_deallocation` 三个入口分别处理新分配、变动与释放，每个都先看 `TrackerStatus` 是否已启动；只有 `record_allocation` 与 `record_reallocation` 会在「累计值超过上次上报值加间隔」时返回一个上报响应。

## 机制是什么

### 两张表容量在构造时定死，满了就拒绝

`Default` 里写死两个上限：`max_tracked_memory_locations = 128 * 1024`、`max_tracked_callsites = 32 * 1024`，两张 `HashMap` 都按上限的两倍开容量——注释解释这是「用 0.5 的负载因子避免扩容」，并且坦承 std 的 `HashMap` 没有严格保证，只是实测够用（指向一个叫 `test_tracker_full` 的测试）。

`record_allocation` 的前两个判断就是容量闸门：地址表满了返回 `TrackerFull("memory_locations")`，调用点表满了返回 `TrackerFull("tracked_callsites")`。注意它是「等于」而不是「大于等于」，因此只能在恰好填满的那一刻触发；一旦满了就持续返回 `TrackerFull`，因为后续每次调用都会再次命中这个判断。

这条设计把「记账不能引发分配」变成了「容量不足时记账功能停止」。代价是满表之后新分配完全不可见，监控会出现一段静默期而不是报错。

<figure class="wiki-viz" data-viz="quickwit-f24-alloc-tracker-tables" data-kind="state-diff" data-title="两张表的分工：地址表负责释放时找回调用点，调用点表负责累计与上报"></figure>

### 上报由「累计减已报告」的差值触发

`record_allocation` 命中两张表后做两件事：把 `Allocation` 以地址为键写入地址表；在调用点表里 `and_modify` 累加 `count` 与 `size`、`or_insert` 初始化为「次数 1、大小等于本次、已报告 0」。

随后算出 `entry.size >= entry.last_report + reporting_interval`。成立就把当前 `AllocStat` 拷出返回 `ThresholdExceeded`，并把 `last_report` 推到当前 `size`；不成立返回 `ThresholdNotExceeded`。于是上报次数与「累计字节跨过了多少个间隔」大致成正比，而不是与调用次数成正比——一次跨过两个间隔的分配只会报一次，并把已报告值直接追到当前值。

`reporting_interval` 来自 `init`，它同时清空两张表并把状态置为 `Started`。未调用 `init` 时状态是 `Stopped`，三个入口分别返回 `NotStarted` 或直接返回——跟踪器默认不工作。

<figure class="wiki-viz" data-viz="quickwit-f24-alloc-tracker-threshold" data-kind="matrix-grid" data-title="阈值判定的四个分支：未启动、表满、跨过间隔、未跨过"></figure>

## 数据结构长什么样

### 三个结构各自承担一段状态

| 结构 | 字段 | 本页关注的边界 |
|---|---|---|
| `Allocation` | `callsite_hash`、`size` | 以地址为键的临时记录，释放时靠它找回调用点。 |
| `AllocStat` | `count`、`size`、`last_report` | `Copy` 语义，上报时整份拷出给调用方。 |
| `Allocations` | 两张表、两个上限、`status` | 上限与状态都在结构里，容量不随负载变化。 |

`AllocStat` 派生 `Copy` 与 `Clone`，所以 `ThresholdExceeded(AllocStat)` 传的是一份快照而不是引用；调用方拿到后可以随意传递，不需要担心跟踪器内部状态被改写。`last_report` 与 `size` 都是 `ByteSize` 包装的 `u64`，两者在同一量纲下比较。

`TrackerStatus` 是两个变体：`Started { reporting_interval }` 与 `Stopped`。间隔直接放进变体里，而不是作为结构的独立字段，这样「启动后才有间隔」在类型层面就成立，不必依赖一个可能与状态不一致的额外字段。

### 两张表的键都不是「业务标识」

地址表的键是 `usize` 形式的指针值，调用点表的键是 `u64` 散列。两者都不是可解释的 ID：地址随进程内存布局变化，散列是调用点代码位置的函数。因此这份统计在进程重启后完全不可比，只能在同一进程内做相对比较。

| 表 | 键 | 值 | 谁写入 | 谁移除 |
|---|---|---|---|---|
| `memory_locations` | 指针地址 | `Allocation{callsite_hash, size}` | `record_allocation`、`record_reallocation` | `record_reallocation`（换址时）、`record_deallocation` |
| `callsite_statistics` | 调用点散列 | `AllocStat{count, size, last_report}` | 分配与重分配 | 计数归零时由释放移除 |

两张表的关系靠 `Allocation` 里那个 `callsite_hash` 维系：地址表只是为了在释放时能反查出属于哪个调用点。若地址表被容量闸门拒收，那块内存的释放也不会更新调用点表，统计里就少一次增加与一次减少。

`ByteSize` 是 `u64` 的新类型包装。`AllocStat` 三个字段都用它，所以「次数」与「字节数」在类型上区分开了，比较与累加只能同单位进行。

`Allocations` 没有派生出 `Send`/`Sync` 之外的额外同步语义：三个 `record_*` 方法都取 `&mut self`，因此调用方必须保证同一时刻只有一个线程在记账。注释里那句「these maps should not allocate」也隐含了这一点——若允许并发写入，就需要加锁，而加锁本身可能分配。把串行化交给外层，是这个模块能保持无分配的前提之一。

两个上限也解释了为什么容量用 `2 * max` 开：在 0.5 负载因子下，插入到 `max` 条时仍不会触发 rehash，因此「满则拒绝」的判断永远在扩容之前生效。若把容量开成 `max`，std 的默认负载因子可能让表在到达上限前就开始扩容，让整条约束失效。

## 怎么实现的

### 释放只减不报

`record_deallocation` 是唯一没有上报响应的入口，返回类型是 `()`。它先看状态：`Stopped` 直接返回。然后从地址表 `remove` 掉这条记录——`remove` 返回 `None` 说明「这块钱在跟踪启动前就分配了」，直接返回，不碰调用点表。

命中时它把 `count` 与 `size` 各减一/减本块大小，用的是 `saturating_sub`：即使调用点表里的记录已经小于这块，也不会下溢成天文数字。若减完 `count` 变成 0，就把这条调用点统计整条移除。

注意这里刻意**不更新 `last_report`**：释放不会触发上报，也不会把已报告值回退。因此「已报告」是一个只增不减的单调值，累计值可能小于它（大量释放之后），此时阈值判断持续为假，要等累计值重新超过它才会再报。

<figure class="wiki-viz" data-viz="quickwit-f24-alloc-tracker-release" data-kind="flow-chart" data-title="释放路径的三条早退：未启动、地址未知、调用点记录消失"></figure>

### 重分配区分「同一地址」与「地址变化」

`record_reallocation` 先比较旧指针与新指针。不同则从地址表移除旧条目（移除失败就直接返回「未跨阈值」，因为这块不在跟踪范围内），再把同一调用点、新大小写回新地址；相同则直接 `get_mut` 改大小，`get_mut` 失败同样早退。

两条路径都归约成 `(callsite_hash, old_size_bytes)`，然后算 `delta = 新大小 - 旧大小`（按 `i64` 算），把调用点表的 `size` 加上这个增量——增量可以是负的，因此这里用 `(size as i64 + delta) as u64` 而不是 `saturating_sub`。之后与分配路径一样做阈值判断，但返回的响应多带一个 `callsite_hash` 字段，因为调用方可能想按调用点区分来源。

若调用点表里查不到对应记录，函数返回「未跨阈值」并在注释里写明「tables are inconsistent, this should not happen」。这是一条防御分支：正常情况下地址表与调用点表同生同灭，只有并发或异常路径才可能错位。

### 测试用指针地址稳定性证明「不扩容」

模块自带的测试不只是校验数字，它还用一种间接办法证明表没有扩容：先记一条分配，取出 `memory_locations` 里该值的地址存进 `ref_addr`，之后每插入一次就断言同一个键取出的值地址仍是 `ref_addr`。注释解释为什么不用 `HashMap::capacity()`——「不明规范，实测不可靠」，而值的地址在扩容时会随搬移改变，因此断言地址稳定等价于断言未发生 rehash。

这条测试同时覆盖了三种情形：填满到上限后返回 `TrackerFull`、大量「删一条插一条」的负载下地址仍稳定、以及重分配因为不新建表项而同样保持稳定。它把「不分配」这条无法直接观测的约束，转成了可断言的地址稳定性。

## 一次操作里数据怎么变

设 `init` 传入间隔 2000，第一次分配：调用点散列 777、大小 1500、地址 1。地址表插入一条，调用点表插入 `count=1, size=1500, last_report=0`；阈值判断 `1500 >= 0+2000` 为假，返回未跨阈值。

第二次分配同样散列 777、大小 1500、地址 2：地址表再插一条，调用点表累加成 `count=2, size=3000`；`3000 >= 0+2000` 成立，返回 `ThresholdExceeded`，`last_report` 被推到 3000。

然后释放地址 2：地址表移除，调用点表变成 `count=1, size=1500`、`last_report` 仍是 3000。此时若再来一次 1500 的分配，累计回到 3000，判断 `3000 >= 3000+2000` 为假——即使总值已经回到之前报告过的位置，也不会重复上报。这就是「已报告值不回退」的直接后果：同样的累计值不会被报两次。

若把地址 1 这块重分配到新地址 3、大小改成 2000：`delta = +500`，累计变 `2000`，判断 `2000 >= 3000+2000` 仍为假。再分配一次到 4000，`delta = +2000`，累计 `4000`，`4000 >= 5000` 为假。要等累计超过 5000 才会重新上报。

还有一条与表满相关的情形：设地址表已满，此时再来一次分配。函数在写入两张表之前就返回 `TrackerFull("memory_locations")`，于是这次分配既不进地址表、也不动调用点表。紧接着释放这块内存，`remove` 返回 `None`，同样早退。整笔操作对统计完全透明——它既没有被计入，也没有被扣减，因此不会造成「只减未加」的漂移。

若调用点表满而地址表未满，情况不同：判断在写入地址表之前就发生，因此两张表都保持原样，不存在「地址记了但调用点没记」的中间态。这道顺序保证了两个上限不会互相制造不一致。

最后看 `init` 的影响：它以新间隔重置时清空两张表，所有调用点的累计与已报告值都归零。若在跟踪过程中重复调用 `init`，先前的统计就整体作废；源码没有保留历史快照的机制，因此「跨间隔对比增长趋势」必须由调用方自己在每次上报时记下返回的 `AllocStat`。上报返回的是快照而不是累积历史，这一点与「跟踪器记得一切」的直觉相反。

## 关键取舍

- **容量写死、满则停。** 用一次性的容量预算换取「记账路径不分配」的硬保证；代价是满表之后监控静默，无法通过扩容继续记录。
- **已报告值只增不减。** 让「同一累计值不重复上报」成为默认行为，避免抖动式上报；代价是大量释放后再增长时，要跨过更远的距离才报一次。
- **释放时清理零计数记录。** 调用点统计在 `count` 归零时被移除，使表项数量随活跃调用点浮动；代价是该调用点下次分配要重新建表项，并重新从 `last_report=0` 开始。
- **重分配对未知地址静默忽略。** 返回「未跨阈值」而不是报错；代价是跟踪器在启动前的分配被重分配时，统计会出现一小段缺口。

## 边界与常见误解

- **容量闸门是「等于」判断。** 只有在 `len` 恰好等于上限时返回 `TrackerFull`；此后每次调用都会命中同一个判断，因此一旦满就永久满，直到 `init` 重置。
- **释放不触发上报，也不回退已报告值。** 把 `last_report` 当成「当前总量」会误判阈值判断为何一直为假。
- **`AllocStat` 是快照而非引用。** `ThresholdExceeded` 里带的是拷贝，读它不会看到跟踪器后续的更新；需要最新值必须再次触发上报。
- **未调用 `init` 就什么都不会记。** 默认状态是 `Stopped`，三个入口分别返回 `NotStarted` 或直接返回；把它当作「自动开始跟踪」会得到全零统计。
- **地址表满之后的释放不会更新调用点表。** 那块内存的 `Allocation` 从未进入表，`record_deallocation` 的 `remove` 返回 `None` 就直接退出；于是「分配没记账、释放也没记账」成对缺失，调用点累计值不会因此偏大。
- **表满时两个上限的检查顺序固定。** 先查地址表再查调用点表，因此「地址表未满、调用点表满」时两张表都不变；把这条顺序理解成可以互换，会让「只记地址不记调用点」的错位状态显得可能。

## 源码落点

- [结构与默认容量](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/alloc_tracker.rs#L20-L66)：`Allocation`、`AllocStat`、`TrackerStatus`、两张表与 `2 倍容量`的负载因子注释。
- [响应枚举与启动](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/alloc_tracker.rs#L68-L91)：两类响应变体与 `init` 的「清表并置启动」。
- [分配的三段逻辑](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/alloc_tracker.rs#L101-L143)：状态检查、两道容量闸门、地址写入、调用点累加与阈值比较。
- [重分配的两种地址情形](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/alloc_tracker.rs#L149-L198)：同址改大小、换址搬记录、`i64` 增量与多带一个散列的响应。
- [释放与零计数清理](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/alloc_tracker.rs#L201-L224)：启动前分配的早退、`saturating_sub` 与移除整条统计。

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit/quickwit-common/src/alloc_tracker.rs`，本页符号出处。
- [Rust 标准库 HashMap 文档](https://doc.rust-lang.org/std/collections/struct.HashMap.html)：负载因子与扩容语义的官方说明；本页只用它核对「容量开够就不会分配」这一前提，不引用未验证的性能数据。

## 与主核 / AI 的关系

在检索与索引流水线上做内存归因，最怕的就是「测量本身改变了被测对象」。这个模块把「记账不分配」当成不可让渡的前提，代价是容量有限与满后静默。对依赖内存统计来判断是否需要限流的流程而言，必须知道这份统计在表满之后会停止更新，而不是把它当作全量真相。
