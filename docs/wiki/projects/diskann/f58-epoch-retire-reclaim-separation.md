---
project: diskann
feature: epoch-retire-reclaim-separation
title: epoch 回收：retire 让新读者停步，reclaim 等最慢的 guard 离场
page_type: feature
schema_version: 2
refs:
  - path: diskann-inmem/src/epoch.rs
    symbols: [Registry, Inner, GuardSlot, SlotEpoch, ReadGuard, WriteGuard, Retire, Drain, read_guard, try_advance, can_advance, try_exclude_workers, try_exclude_writers, share, notify]
  - path: diskann-inmem/src/store/mod.rs
    symbols: [Store, can_read_approximate, try_drain, acquire, scan_acquire, SCAN_ADVANCE_RETRY_LIMIT]
  - path: diskann-inmem/src/store/packed.rs
    symbols: [Packed, Reader, read_in_bounds, Readable]
  - path: diskann-inmem/src/provider/mod.rs
    symbols: [scoped, Scoped, delete, release]
  - path: diskann-inmem/src/repr/mod.rs
    symbols: [Representation, read_guard, retire, is_readable]
  - path: diskann-inmem/src/repr/full.rs
    symbols: [Full, reader, writer]
  - path: diskann-inmem/src/tag.rs
    symbols: [Tag, RETIRING, AVAILABLE, PUBLISHED]
---

# epoch 回收：retire 让新读者停步，reclaim 等最慢的 guard 离场

<figure class="wiki-viz" data-viz="diskann-f58-retire-visibility" data-kind="state-diff" data-title="同一份数据在三段时刻的可见性：退休后新读者拒绝，旧读者仍可读，回收后才可复用"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f58-retire-visibility.html" title="同一份数据在三段时刻的可见性：退休后新读者拒绝，旧读者仍可读，回收后才可复用" loading="lazy" style="width:100%;min-height:620px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 先讲个场景

想象一个内存里的向量索引正在被几十个检索线程同时使用，运维还要在线删掉一批旧向量，并让新写入复用腾出来的槽位。直接用互斥锁保护整张表，读多写少时会把读请求排成一队；直接覆写槽位，又可能有读了一半邻接表的线程在下一毫秒去读同一段字节。`diskann-inmem` 选择的是纪元回收：读者用 `Registry::read_guard` 登记自己读的是哪一代，写删除方的 `Store::retire` 先把槽位标成不可读、再把这个编号交给 `Retire` 队列；真正可以重写那块内存，要等到 `Store::try_drain` 从 `Registry::try_advance` 拿到 `Drain` 并逐个弹出编号时才发生。下面沿着这条链路，把“已经删了”和“已经能覆写”这两个时刻分开看；它们之间隔着最慢读者的离场时间。在这个小场景里，读请求只是短暂借用一份已发布的数据，写请求把一项旧内容标成退休并等着复用那块槽；真正需要想清楚的是：谁还在访问这份即将消失的数据，凭什么证明他们已经不在了。

## 一句话职责

`epoch.rs` 只提供“登记读者—推进纪元—交出可回收的 u32 编号”这套簿记；槽位的可见性与内存复用由 `Store` 和 `Packed` 的标位实现。模块文档把原因说得很白：retire 关闭的是新读者的安全检查，reclaim 则要证明在退休前通过检查的读者已经不再访问数据。

## 机制是什么

先说时间线。`Registry` 的中央纪元从 1 开始单调递增，推进只能在 `exclusive` 互斥锁保护下进行。只有 `can_advance` 的返回值是 `(min == current, min)` 为真时才会把 current 加一，而它判断的 `min` 是所有已占用 `GuardSlot` 登记纪元中的最小值。因此“是否还有旧读者”不是看某个计数器，而是看一张读者登记表里最慢的那一格；这个最慢的槽位如果没有刷新，回收就停在原地。

再说两个动作。新读者能否读一份数据，`Store::can_read_approximate` 只读它自己的 `Tag`（`Relaxed` 加载）：`PUBLISHED` 与 `FROZEN` 可以读，`RETIRING` 不可读。这个判断是近似且不同步的，真正的读要经 `Packed` 的 `Reader`：它构造函数里带一个 `epoch::ReadGuard`，并且 `Packed::reader` 会先做 `handle.assert_guard_belongs(&guard)`，保证这份保护来自同一张登记表；`read_in_bounds` 再看 `Readable` 原子位图决定返回切片还是 `None`。也就是说，读者侧有两道检查——标签看它“当前是否可读”，纪元看它“在可读的那段时间里槽位是否会被复用”。

<figure class="wiki-viz" data-viz="diskann-f58-reader-min" data-kind="timeline-gantt" data-title="读者纪元与回收点的相对位置：最慢的登记者把 current 的推进拦在门前"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f58-reader-min.html" title="读者纪元与回收点的相对位置：最慢的登记者把 current 的推进拦在门前" loading="lazy" style="width:100%;min-height:620px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`Inner` 里并排放着四样东西。`guards: Box<[GuardSlot]>` 是读者登记表，默认 256 格（`DEFAULT_GUARD_SLOTS`），每格一个 `SlotEpoch`（`AtomicU64`）加一个 `references: AtomicUsize`。`SlotEpoch` 的布局很紧：低 62 位是纪元值，第 62 位是写者标记 `WRITE_MASK`，第 63 位是控制侧用来要求 worker 在退出前通知的 `NOTIFY_MASK`；值是 0 才表示这格空闲。`ReadGuard` 本身只存两条引用——`&GuardSlot` 与 `&Inner`，`share()` 只把 `references` 加一，不碰登记表以外的任何内存，因此把一份保护分给多个读取线程不会带来额外分配。

`retiring: Box<[SegQueue<u32>; 4]>` 是回收队列，按 `epoch % 4` 选桶。`Retire::retire` 把编号压进 `guard.registry().retiring[queue(guard.epoch().value())]`，注意用的是写者拿到的纪元而不是新的；`Drain` 由 `try_advance` 在推进后用 `last_queue(current.value())` 取出，即 `queue(current - 2)`。`Drain` 持着 `_exclusive: MutexGuard<Waiters>`，`pop()` 只是弹出这个桶的队首。`Drain` 注释写明：只要它还活着，别的线程就不能推进纪元，所以处理完回收要及时让 `Drain` 析构。

`exclusive: CachePadded<Mutex<Waiters>>` 是控制侧互斥锁；`Waiters::Pending(n)` 表示有人正在等 n 个 worker 发出通知。`epoch: CachePadded<Epoch>` 是中央计数器，它的高两位不是纪元：`READ_LOCK`（第 63 位）表示排除全部 worker，`WRITE_LOCK`（第 62 位）表示只排除写者；`Epoch::read_acquire` 按 `value >> 62` 映射到 `EpochRead::Ready`、`WorkersExcluded`、`WritersExcluded` 三种状态。`hint: AtomicUsize` 只是个加速找空槽的提示。除此之外的 `Store` 还有 `tags`（权威状态）、与 `Packed` 里 `Readable` 位图并存的二级标记，以及 `freelist` 空闲列表和邻居存储——这些都不在 `Inner` 里，是本层调用方自己的职责。回收时这里还牵出一件事：`freelist` 不是地址表，它先发号再收号，`Freelist::pop` 在没有回收项时会按序发新编号，只有在编号用尽且扫描也找不到空槽时才靠推进纪元回收；已回收的编号则经 `Freelist::push` 放入可复用队列，`pop_recycled` 可单独取出。

`Packed` 这一侧把这些位组织成 `Readable { slots: Box<[AtomicU64]> }`：编号 i 对应 `i / 64` 个字的 `i % 64` 位，模块注释算出 100 万向量只需约 125 kB，密度足以常驻缓存。所以“能不能读”的第一层是位图（`can_read_unchecked`），第二层是 `Reader` 连同其中的 `epoch::ReadGuard` 一起活着的这段借用期。
读一方另有一个包装：`repr::ReadGuard` 把 `epoch::ReadGuard` 与它来自的那张表绑在一起，是 `Representation::read_guard` 的返回类型；`Scoped` 持有它，把这个保护原样分给 `Filtered` 的多个搜索访问器，靠 `share()` 共享同一格登记。`DiskANNIndex` 的 `SearchAccessor` 在 `full.rs` 的 `__search_accessor` 里经 `guard.map(repr::ReadGuard::into_inner)` 交回 `epoch::ReadGuard`，由 `packed::Reader` 接管。这意味着 guard 的糖衣不同，底下的纪元是一份；任何从 `Scoped` 切出来的视图要活得长于它原本的检索，就必须持有同一份 `ReadGuard` 的克隆，而不是依赖外层结构的自动续命。

## 怎么实现的

### 注册这样一把便宜的保护

`Registry::register` 先 `read_acquire` 读中央纪元：`WorkersExcluded` 直接 `Err(Unavailable)`；`WritersExcluded` 时读者放行、写者报错。拿到 `epoch` 后从 `hint` 取出起始位，顺序遍历所有 `GuardSlot` 尝试 `try_acquire_relaxed`——对 0 做 `compare_exchange`，写入 `epoch | mask`（写者多带 `WRITE_MASK`）。抢到槽位后不急着返回：先做 `fence(SeqCst)`，再重读中央纪元，若纪元变了就更新 `final_epoch` 继续循环；只有读到与登记值一致才跳出，并把槽位从旧纪元改登到 `final_epoch`（`update_relaxed`）。整个过程在 `rc`、`test` 和 `integration-test` 之外只有一次 CAS 与一次栅栏和重读，没有互斥锁。`Unavailable` 的文档也直说它来自“没有任何空槽”或“worker 正被排除”。

这段重读为什么少不了？`internal_docs` 给出一段证明：控制侧在 `can_advance` 扫槽之前打 CF 栅栏，worker 抢槽之后打 WF 栅栏。若 WF 排在 CF 之前，控制侧必然能看到这次占用（或之后对同格的修改），而 worker 登记纪元只增不减，所以该槽不会让回收误推进。若 CF 排在 WF 之前，worker 的重读会看到控制侧读到的纪元或更新值，随后把槽位挪到不低于它；挪之前槽位停在旧纪元，只可能保守地拖慢推进。这个握手的代价是——读者可能“追着”控制侧的推进跑好几轮，所以重读循环每次都重新读中央纪元并比较。

<figure class="wiki-viz" data-viz="diskann-f58-guard-check" data-kind="flow-chart" data-title="纪元检查通过与失败的读者分叉：不阻塞等待，失败就返回错误稍后重试"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f58-guard-check.html" title="纪元检查通过与失败的读者分叉：不阻塞等待，失败就返回错误稍后重试" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

### 三个可见性判定，各读各的

只想看某内部编号“还能不能读”，最省事的是 `Store::can_read_approximate`：只做一次 `Relaxed` 的 `tag.load()` 看 `can_read()`，且注释直白地说是近似、不同步的判断。`Representation::is_readable` 便转发到它，`provider::status_by_internal_id` 用它把结果映射成 `Valid`、`Deleted` 或越界错误。给过滤查询做预计算时（如 `Scoped::evaluate` 逐条看外部编号是否命中谓词），用这个检查已足够快；真正读取向量内容时才会走 `Packed::Reader::read_in_bounds` 再看 `Readable` 位图。当前检索由 `ExpandBeam::evaluate` 调用 `reader.read_in_bounds`，已退休的槽位返回 `None` 而不是错误；而越界编号会被提前判成 `OutOfBounds`。

### 退休是两道落子：先标位，再入队

`Store::retire` 的步骤是有序的。先 `tags.get(i)` 做越界检查，若当前标签 `is_reserved()` 就拒绝；再向 `registry.retire()` 要一个 `Retire`——它其实是一个 `WriteGuard`。接着 `compare_exchange` 把权威标签从现值改写成 `Tag::RETIRING`，成功后调用 `slots::Slots::retire(self.slots(), i, Lifecycle::new())`，即 `Packed` 里的 `readable.retire(i)` 抹掉位图上的可读位，最后才 `guard.retire(i as u32)` 把编号入队。若 CAS 失败则返回 `Err(RetireError::CouldNotClaimSlot)`。`RetireError` 还区分 `OutOfBounds`、`SlotIsReserved` 与 `GuardUnavailable`。写者 guard 在离开作用域时释放，而入队的编号成为这笔删除留给未来的唯一凭证。

### 推进的三个条件与一次借用

`Registry::try_advance` 先 `try_lock_if_no_waiters` 尝试拿 `exclusive`：拿不到、或锁里的状态是 `Waiters::Pending`，都直接 `None`；这省了一次无谓的扫表。拿到锁后 `can_advance` 打 CF，读 current 作为 `min` 初值，再逐槽 `current_value_relaxed()`，非零者取最小值，最后打 Acquire 栅栏并返回 `min == current`。成功时才 `advance_release(current)`——若 `current` 恰好是 `U62::MAX` 或前后不一致就 panic；然后取 `retiring[last_queue(current.value())]` 包成 `Drain` 返回。不成功直接 `None`，锁随 guard 析构而释放。

### 回收点为什么指向 `current - 2`

`Inner` 的注释配了一幅“1 Safe to drain / 2 Epoch N-1 / 3 Epoch N……”的四格图：编号在纪元 N 退休时，属于 N 的读者仍可能活动，所以这格不能马上刷；再推进一次，进入 current=N+1，且 `min==current` 说明所有读者至少到了 N+1，此时退休于 N-1 的那代（`queue(current - 2)`）才可安全放出。用 `queue(N+1)` 即 N+1 模 4 的桶，与 `queue(N-1)` 同余 2 mod 4，所以同一格可以复用。这就是为什么即使“当前已经没有读者”，一次推进也可能只给出更旧的一桶编号；`Store::try_drain` 拿到 `Drain` 并不等于刚好拿到你上一次删除的那个编号。

### 回收还要等全局推进，但不需要先做一次分配

`Store::try_drain` 只有 `registry.try_advance()?` 成功才继续：它记录 `drain.len()`，逐项校验编号在界内；先 `unsafe { slots::Slots::reclaim(self.slots(), i, Lifecycle::new()) }`，再 `assert_eq!` 权威 tag 仍是 `RETIRING`，用 `Release` 存储改成 `AVAILABLE`，最后 `freelist.push(i)`，返回本次条数。`Slots::reclaim` 是槽位实现的 `unsafe fn`，它与 `Slots::retire` 是两个不同的生命周期阶段，`Lifecycle` 只能在 `store` 模块内构造，避免外部乱调半截转换。

### `Full` 表示怎样把 guard 传到底

`Full<T>` 的 `reader` 要么用调用方给的 guard，要么自己 `self.store.read_guard(|packed, guard| packed.reader(guard))`；`writer` 则申请 `write_guard` 后 `into_read_guard` 转成只读形态；`read_guard` 的实现来自 `representation!` 宏，直接借出 `store` 的 guard 包成 `repr::ReadGuard`。写路径经 `Set::set` → `store.acquire()` 拿到一个 `Exclusive` 槽位，数据先写进槽，`Guard::publish(self)` 才移交 `slot.publish()` 让标签变成可读，未发布拿到的只是 `Guard::id`。`provider` 层的 `delete` 先把 `retire` 做成功再 `entry.delete()` 释放外部编号映射；`release` 在内存 provider 里是空实现，因为退役和机械回收由标的层管理。上面这些让“删除”在 provider 语义里与“槽位可复用”不一定是同一拍。

### 取数前顺手推进：`acquire` 的回收时机

`Store::acquire` 与回收共用一张空闲列表：它最多循环 `SCAN_ADVANCE_RETRY_LIMIT`（20）次，每次先从 `freelist` 弹出编号；弹到 `Scan` 提示时走 `scan_acquire` 用 `Freelist::scan` 切出一段不重叠的编号空间线性扫描可用的 `AVAILABLE` 槽位；仍没拿到就把 `try_drain()` 当作推进机会。因此回收通常“搭便车”发生在写路径取槽的间隙里，不需要专门的回收线程；也不保证每次删除后有人马上推进。`Drain` 下标在 `try_drain` 里若越界会 `panic!`，源码把它当作不可恢复的程序缺陷而不是普通错误。

### 读保护不是永久票：`share` 与 `Drop`

`ReadGuard::share` 用 `fetch_add(1, Relaxed)` 增加共享计数，只有计数器最后一次 `fetch_sub(1, Release) == 1` 时才打 `Acquire` 栅栏并 `clear_release` 把登记槽清零；清零时旧值里有 `NOTIFY_MASK` 就把 `Obligation::Notify` 带给 `Inner::notify`，由它更新 `pending` 并在归零时 `notify_one()` 唤醒。这解释了为什么共享一份 guard 的代价是常数操作、而最后一个持有者必须显式析构：没析构的 guard 就相当于一个仍在读该纪元的读者，没有时间上限的概念。

### 排除与通知：和推进共用一把控制锁

`try_exclude_workers` 与 `try_exclude_writers` 经 `try_lock`：先拿 `exclusive`，再在中央纪元上 `set_lock_release` 置位，栅栏之后逐槽 `must_notify_relaxed` 给目标 worker 的槽位加 `NOTIFY_MASK`，统计需要通知的个数写入 `Waiters::Pending`，然后 `waiter.wait_while` 在条件变量上等待归零。`must_notify` 循环用 CAS 防止和 worker 改槽位竞争，若槽位已被清空就跳过。退出的 worker 在 `Drop` 里调用 `notify` 减一；`SlotEpoch::clear_release` 用一次 `swap(0, Release)` 同时拿走并清零，因此不会漏通知。`Unavailable` 仅在尝试时返回 `Err`，而排除操作可能在条件变量上等，是否真的睡、多久，取决于传入的 `LockDelay` 策略。

### 推进与排除都串行在控制锁上

注释强调所有控制侧操作互斥：正在推进时不能再发起排除，排除等待期间推进也要失败。`try_lock_if_no_waiters` 同时检查锁可拿与 `Waiters::None` 两项，所以 `try_advance` 不会在别的线程排队等 worker 通知的时候把纪元推进。`Waiters` 只在 `try_lock` 开头的尝试被 `Pending` 挡住，或者 `exclusive` 被另一个控制动作占着——任一失败都只是返回 `None`，不阻塞。

## 一次操作里数据怎么变

设 `current=6`，九个槽位中只有 `guards[0]` 被一位纪元 5 开始读的旧读者占用，`guards[1]` 由一位纪元 6 的新读者占用，其余为空。旧读者在读期间，某写者对内部编号 3 调用 `Store::retire`：任意一次分配返回了 `freelist` 里的 3，写者已经 `publish`，标签为 `PUBLISHED`，`Readable` 位图的 3 位为 1。`retire` 拿到写者 guard（当前纪元 6），CAS 把 `tags[3]` 从 `PUBLISHED` 换成 `RETIRING`，`Packed::retire` 清掉位图第 3 位，最后把 3 压进 `retiring[queue(6)]=retiring[2]`。此时在别的线程上，`can_read_approximate(3)` 返回 `false`，Reader 读 3 返回 `None`；但已经拿到切片引用的旧读者不受影响，旧内容原封不动。若此时 `try_advance`，`can_advance` 看到 `guards[0]` 的纪元是 5，`min=5≠6`，返回 `None`，连一次推进都不做，更不会回收。

旧读者 `Drop` 后 `guards[0]` 清零，只剩 `guards[1]=6`。这时再 `try_advance`：`min` 等于 `current=6`，成功，`advance_release` 把 current 改成 7，取 `retiring[last_queue(6)]`，即 `queue(4)=0` 号桶，得到 `Drain`。编号 3 在 2 号桶里，所以这次 `try_drain` 回收不到它。当另一个写者需要槽位且空闲列表与扫描都拿不到时，`acquire` 可能又调用 `try_drain`；若这次推进成功（要等所有 guard 都不低于 7），它拿到 `queue(5)` 号桶，即 1 号桶——这也不是 3 所在的 `queue(6)`；再一次推进到 current 8 才能拿走 `queue(6)`，理论上就是 3 出桶之时。每次桶被取走时，`try_drain` 对每个 id 先执行 `slots::reclaim`，断言标签仍为 `RETIRING` 后写 `AVAILABLE`，再把 id 推进 `freelist`。因此编号 3 从“不可读到新读者”到“可被新写者取走”至少要经历“旧读者退场、当前纪元越过登记纪元、回收桶轮转”这三件事，缺一不可。这条时间线上每次看到的状态都能用 `Store::try_drain` 的返回值核对：当它返回 `Some(n)`，意思是这一桶被移出 n 个编号并各做了一次 `reclaim`，并非“当前所有退休编号都清完了”。新的空闲编号从 `freelist` 取走时要不要先经过扫描，取决于 `Freelist::pop` 是命中回收项还是返回 `Scan`；在回收尚未发生时，扫描找到的空位与刚入队的编号是两条独立来源。还要注意这一页的四桶坐标以“推进发生的那一刻”为基准：编号在哪个桶，取决于写者调用 `retire` 时自己的纪元登记值，而不是删除操作的业务时间；任何把纪元计数当成墙钟、或者把桶号想成固定某个逻辑阶段的读法都会对错号。

## 关键取舍

这个设计把读路径做成了“读一个原子变量、写一个槽位”，读多写少时的临界区几乎没有，允许任意多线程并发读；代价是写路径必须容忍延迟回收，且只有读者数量在 `guards` 的容量内才能登记成功，满了就 `Err(Unavailable)`，需要调用方重试。它还要求“长读者”是例外而不是常态：一个不 Drop 的 guard 会让 `can_advance` 永远返回 `None`，整个索引的槽位池就只会缩不扩，像 `acquire` 那样循环扫描失败也回收不出东西。模块文档的 “misbehaving (e.g. long-lived) readers can delay reclamation indefinitely” 正对应于这种尾部延迟而非功能错误。

第二处取舍在粒度：`Registry::retire` 返回的 `Retire` 以 `WriteGuard` 记账，从而旧读者是否已经把数据读进 CPU 缓存这件事交给纪元来证明；`retiring` 的数量是所有写者的退休总量，`try_drain` 的交出是批量的，不是为每个 id 配一个单独计时器。`SCAN_ADVANCE_RETRY_LIMIT` 与 `hint` 只是启发式，注释明说 “This is a guess and probably needs tuning”，不应把它们当硬性性能保证。读检查的近似性也一样：`can_read_approximate` 不同步，单独用作“现在还能读”的权威答案并不充分，真正的读取路径还要拿着 guard 再过 `read_in_bounds`；给过滤结果预先算位图的 `Scoped` 用 `ReadGuard::share` 把同一份保护交给多个搜索 accessor，这也是源码里 `scoped` 函数存在的理由。

## 边界与常见误解

- **“收到 `Drain` 就等于拿到被删的 ID”不对。** `try_advance` 取的是 `last_queue(current)`，不是当前纪元的桶；`Store::retire` 入的是写者自己纪元的桶。刚退休的编号至少要在一次推进之后落进 `queue(current - 2)` 那个桶，通常要多次推进才会被 `try_drain` 弹出。每次 `try_drain` 返回的是这一次弹出多少条，不是累计。
- **`WriteGuard` 比 `ReadGuard` 多的是阻挡写者删除的能力，不是能写数据的权限。** 两者都以登记槽位保护自己的纪元；`WriteGuard::into_read_guard` 还可把写者身份改成只读形态，但仍算写者参与 `WritersExcluded` 的等待。`try_exclude_writers` 档下仍允许新读者进入，排除的是在途写者的 **Drop**，需要 worker 在析构时发通知，否则锁释放后并不能证明旧写者已走。
- **读路径不加互斥锁，不等于整套系统无锁。** 读 register 不碰 `exclusive`；控制侧的 `try_advance`、排除操作以及 `Store::retire` 调用 `Registry::retire` —— 后者实际拿的是 `write_guard` —— 都要过这张登记表。真正重负载的读并发靠原子 CAS，写与回收的串行化靠 `Inner::exclusive` 与 `Waiters` 状态。`Drain` 持锁期间处理队列，若把它存得过久，推进、回收、新的写删除都会被一并拖住。
- **`diskann` 主库的 provider 删除不等于本页 EBR。** `diskann-inmem` 的 `delete` 先 `retire` 再释放映射；其他 provider（如磁盘或 Bf-Tree）用自己的页存储和回收机制。`Provider::delete` 返回 `Ok` 只表示那次 `retire` 登记完成，和槽位何时可覆写是两个独立事实。

## 源码落点

本页的机制代码全在 `diskann-inmem/src/epoch.rs`：模块文档给“为何分离退休与回收”的论证；`registry`、`register`、`can_advance`、`try_advance`、`try_exclude_workers`、`try_exclude_writers`、`Drain` 与 `Retire` 是骨架；`diskann-inmem/src/store/mod.rs` 的 `Store::retire`、`try_drain`、`acquire`、`scan_acquire` 展示回收如何落到槽位；`diskann-inmem/src/store/packed.rs` 的 `Reader::read_in_bounds`、`readable.can_read_unchecked` 与 `diskann-inmem/src/tag.rs` 的 `Tag` 状态机是可见性的另一半；`diskann-inmem/src/repr/mod.rs` 与 `diskann-inmem/src/repr/full.rs` 把 `ReadGuard` 接到读取分派上；`diskann-inmem/src/provider/mod.rs` 的 `scoped` 与 `delete` 是上层使用者；`diskann-inmem/src/epoch.rs` 的测试模块包含 `can_advance`、并发推进与槽位生命周期的验证，可作为核对细节的起点。

## 参考

- [epoch-based reclamation 的经典论文（Fraser）](https://www.cl.cam.ac.uk/techreports/UCAM-CL-TR-579.pdf)：读侧登记纪元、以最小活跃纪元判断何时可重用的原始思路。
- [DiskANN 上游仓库](https://github.com/microsoft/DiskANN)：Rust workspace 中 `diskann-inmem` 的 EBR 实现与测试。
- [crossbeam 的 epoch 回收实现](https://docs.rs/crossbeam-epoch/latest/crossbeam_epoch/)：同类的纪元守卫与清理模式，可对照本页的四桶设计与 SeqCst 握手。

## 与主核 / AI 的关系

主核 `engine/db/` 的读写与回收链路若要做低延迟读、延迟复用，本页的拆分关系值得直接借用：把“逻辑上不可见”的标位与“物理上可覆写”的回收分成两个时刻，让读路径只碰原子字而把等待推给写路径；同时别忘了在本页的所见中登记槽位有上限、推进不是自动持续进行，长读者的代价是整个池子的复用速度。对 AI 服务里常驻的内存知识库，删除旧版本后哪些读者的 guard 没释放、回收被判 `None` 的频率，比一次搜索快慢更能揭示资源是否会泄漏；建议把 `try_drain` 成功的轮次与 `Drain` 条数做成指标，在长驻守护进程里设置读侧的 `Scoped` 生命周期上限，避免一个慢查询把槽位一直拖在 `RETIRING`。
