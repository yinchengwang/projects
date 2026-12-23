---
project: diskann
feature: free-id-allocation-reuse
title: 自由 ID 分配与复用：Freelist 先取回收队列，空了才铸新号，再不够就合作扫描与推进纪元
page_type: feature
schema_version: 2
refs:
  - path: diskann-inmem/src/freelist.rs
    symbols: [Freelist, Id, Scan, pop, pop_recycled, scan, push, SCAN_SIZE]
  - path: diskann-inmem/src/store/mod.rs
    symbols: [Store, Config, acquire, scan_acquire, slot, try_acquire, try_drain, CHECK_FREELIST_EVERY, SCAN_ADVANCE_RETRY_LIMIT]
  - path: diskann-inmem/src/tag.rs
    symbols: [Tag, AVAILABLE, RETIRING]
  - path: diskann-inmem/src/epoch.rs
    symbols: [Registry, Drain, Retire, try_advance]
---

# 自由 ID 分配与复用：Freelist 先取回收队列，空了才铸新号，再不够就合作扫描与推进纪元

<figure class="wiki-viz" data-viz="diskann-f60-pick-id-branches" data-kind="flow-chart" data-title="Freelist::pop 的三条分叉：回收队列、铸新号与请求扫描"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f60-pick-id-branches.html" title="Freelist::pop 的三条分叉：回收队列、铸新号与请求扫描" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 先讲个场景

在 `diskann-inmem` 的真实运行中，高性能建图和在线删除常常同时发生：插入线程几微秒前刚拿到一个编号，删除线程几毫秒后才把它的槽位标记退休，与此同时若干检索线程还拿着旧的编号在读它。如果分配器用一个全局锁和一张空闲栈管理编号，每次分配都要串行排队，而且在读多写少的内存索引里，这把锁会成为新的瓶颈；如果分配器完全不管复用，每次插入都往高水位后面推一个新号，那么经过若干轮全量替换之后编号就顶满了。本页讲的是 `diskann-inmem` 如何在这两端之间取舍：用一个容量可配的无锁回收队列、一个只增不减的原子高水位与一套合作扫描策略共同回答“下一个空槽位编号是什么”。我们把 `Freelist` 放在前台，把真正决定去留的标签 CAS 与纪元回收放在幕后，沿一次插入请求从 `Store::acquire` 到交回 `Exclusive` 的全过程看这几个部件怎样各司其职。

## 一句话职责

`Freelist` 是 `diskann-inmem` 里找空闲槽位编号的无锁加速结构：`pop` 依次尝试有界的回收队列、`id_limit` 以内的单调铸号、再给出扫描提示；`Store::acquire` 在其上叠了最多 20 轮的“取号—认领—合作扫描—推进纪元”循环。它不保证发放的编号一定空闲，回收队列满了的编号会丢弃，权威仍是 `tag::Authoritative`。

## 机制是什么

`diskann-inmem/src/freelist.rs` 的模块文档把取号顺序写成三层。第一层是回收：以前归还的槽位编号放在一个原子队列里，队列有界以省内存，并且“是找槽位的优先方式”。第二层是铸号：回收队列为空时就从最大已铸编号 `next` 继续发放，但只发到配置的 `id_limit` 为止；文档强调这条路径“只在托管槽位初装时起作用，是为静态建图提供的快路径”，到顶后铸号永久停用。第三层是扫描：两者都没有时 `pop` 返回 `Id::Scan`，由 `Store` 去权威标签表按区间找 `AVAILABLE`。源码把“回收 → 铸号”的优先级写死在 `Freelist::pop` 里，把“扫描 → 推进纪元”的策略放在 `Store::acquire` 里，两层之间以 `Id` 这个只有两个变体的枚举为界。

`Id` 定义为 `Found(u32)` 与 `Scan`，带 `#[must_use]`，提示调用方不能丢弃结果。`Freelist::pop` 的返回路径就三步：`if let Some(id) = self.recycled.pop() { return Id::Found(id); }` 先取队列；未命中则 `let mut next = self.next.load(Relaxed)`，`while next < self.id_limit` 循环做 `compare_exchange(next, next + 1, Relaxed, Relaxed)`，成功返回 `Found(next)`、失败取 `actual` 重试；两步都不中返回 `Id::Scan`。整个过程没有锁，多线程同时 `pop` 时铸号段靠 CAS 保证同一个 `next` 只会被一个线程推进，因此铸出的新号互不重复。

需要注意的是 `Freelist` 自己声明的边界：“它并不试图成为槽位编号已用未用的权威列表，其职责主要是提升性能；必须用权威集合（如 `AtomicTag`）才能正确管理槽位。”这解释了为什么 `Store::slot(id)` 在取到 `Found(id)` 后仍要做一遍 `try_acquire`：编号可能已由别人先认领，或者它仍在退休队列中、标签是 `RETIRING`，`freelist.pop` 只是给了一个候选。

`Freelist` 还有一条独立于 `pop` 的直接回收路径 `pop_recycled`：只从队列取，不会铸号。它供 `Store::scan_acquire` 在扫描中途“回头看”，如果别的线程已经往队列里放了回收号，就立刻拿走去认领，从而不必把整个 256 桶区间扫完。`push(id)` 则是把编号放回队列，返回是否成功入队；`id ≥ id_limit` 直接拒绝，队列满时 `ArrayQueue::push` 失败也返回 `false`。

<figure class="wiki-viz" data-viz="diskann-f60-freelist-state" data-kind="collection-state" data-title="Freelist 同一时刻的字段：有界的回收队列、单调的 next 与 scan_bucket"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f60-freelist-state.html" title="Freelist 同一时刻的字段：有界的回收队列、单调的 next 与 scan_bucket" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`Freelist` 的声明只有四个字段。`recycled: ArrayQueue<u32>` 来自 `crossbeam_queue`，是一个容量在构造期给定、入队不加锁的有界 FIFO 队列：`Freelist::new(id_limit, recycled)` 里 `ArrayQueue::new(recycled.get().into_usize())` 一次分配定长数组，之后 `push` 在满时失败、`pop` 返回队首，先进先出，与栈不同。它在 `Freelist` 里是一个普通成员而不是 `Arc`，由 `Store` 拥有与共享；所有修改都只经由 `&self` 上的原子接口，所以 `Store` 的多条线程能同时引用它。`id_limit: IdLimit` 是它能管理、也允许被铸出或放回的最大编号开区间上界；`push`/`append` 对 `>= id_limit` 的编号直接拒绝，铸号路径也不会发出它们。`next: AtomicU32` 记录下一个未铸出的编号，初值 0，只增不减，到 `id_limit` 后铸号无效。`scan_bucket: AtomicU32` 是扫描桶的游标，初值 0，只有 `Freelist::scan` 会 `fetch_add(1)` 推进它。源码注释说明“该结构占用的内存是 `O(recycled)`”，即队列容量决定常驻内存。`Store::new` 里这四样东西与 `tags`、`registry`、`neighbors`、`slots` 一起装进 `Store`，`Freelist` 是其中唯一只关心“编号从哪里来”、不管槽位内容的成员。

队列容量从哪里来？`store/mod.rs` 的 `Config` 有两个字段：`epoch_guard_slots: NonZeroUsize` 与 `freelist_recycle_capacity: NonZeroU32`。`Config::new()` 里 `DEFAULT_FREELIST_RECYCLE_CAPACITY` 是 1024，`Config::freelist_recycle_capacity(&mut self, ...)` 可改；`Store::new` 拆包后 `Freelist::new(id_limit, freelist_recycle_capacity)` 把这个容量传进队列。`Config` 的文档注释说得很直白：加大队列能让更多回收编号在不触发扫描的情况下被取到，代价是更多内存。这里的容量只影响快路径的命中范围，不改变 ID 空间大小，也不改变 `id_limit` 的硬上限。

`Tag` 在这里承担权威的角色，其 `AVAILABLE`（值 0）与 `RETIRING`（值 2）是扫描与分配必须区分的两个状态：`Store::acquire` 的扫描只认 `AVAILABLE`；已经从退休队列弹出、正在等纪元回收的编号标签仍是 `RETIRING`，不能直接复用。`tag::Authoritative` 默认全部初始化为 `Tag::AVAILABLE`，所以扫描在初始阶段可以扫到任意一个尚未使用的编号。

`Store::acquire` 的控制流用三个循环常量控制成本。`SCAN_ADVANCE_RETRY_LIMIT` 取 20，既是最外层重试次数，也让 `scan_acquire` 每次最多只扫描 `id_limit.div_ceil(20)` 个编号——源码注释解释：“扫描可能相当慢，因此每次只扫约 1/20 的可写范围，外层重试循环提供更广的覆盖。”`CHECK_FREELIST_EVERY` 取 4：扫描线程连续处理了 4 个桶都没拿到编号时，才去 `freelist.pop_recycled()` 看一眼。还有 `Freelist` 私有的 `SCAN_SIZE = 256`，决定一个桶覆盖的连续编号长度，注释说“要让一个扫描至少覆盖一条缓存行”。

<figure class="wiki-viz" data-viz="diskann-f60-reuse-vs-delete-curve" data-kind="curve-plot" data-title="教学推演：删除比例上升时复用率与铸号次数的关系（有界队列容量的影响），非基准实测"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f60-reuse-vs-delete-curve.html" title="教学推演：删除比例上升时复用率与铸号次数的关系（有界队列容量的影响），非基准实测" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 先看回收队列为何先被检查

`Freelist::pop` 第一句就是 `if let Some(id) = self.recycled.pop() { return Id::Found(id); }`。这条路径只有一次 `ArrayQueue::pop`，排队中的编号已经过回收流程、标回 `AVAILABLE` 并放入空闲池，是“最便宜”的来源；更重要的是它让被删除的编号重新投入使用，使编号高水位 `next` 不需要继续抬升。只要队列非空，后面的铸号和扫描都不会被触发。源码的回收落点是 `Store::try_drain` 末尾的 `self.freelist.push(i)`，也就是说退休编号经过纪元推进、后端复位、标签写回 `AVAILABLE` 之后才会进入这里。

### 铸号靠单调的原子 CAS

队列为空后，`pop` 读 `next` 并检查 `next < id_limit`，然后 `compare_exchange(next, next + 1, Ordering::Relaxed, Ordering::Relaxed)`。成功就直接返回 `Id::Found(next)`：注意 CAS 返回的是旧值 `next`，新值是 `next + 1` 存在计数器里——所以发出的编号是 0、1、2……依次递增，`next` 本身等于已铸编号的个数，也等于高水位加一。失败时用 `Err(actual)` 更新局部变量再试，与别人竞争失败不会发出重复编号。CAS 和读都用 `Relaxed` 序，因为编号天然互异，且这只是对标签表的预筛选，不需要靠它建立数据可见性；真正建立同步的是之后 `Store::try_acquire` 的 Acquire CAS。当 `next` 达到 `id_limit`，循环退出，永远不会再铸新号，这也意味着 `next` 永不回退：没有“把刚铸的号还回去”的路径。

### 铸号耗尽后：扫描一个分桶区间

`pop` 返回 `Id::Scan` 时，`Store::acquire` 调 `self.scan_acquire()`。它先算 `remaining = id_limit.div_ceil(SCAN_ADVANCE_RETRY_LIMIT)`，这是本轮最多扫描的槽数，例如 `id_limit` 一万时是 500，一万个编号要分 2–3 轮才可能扫完一整圈。循环里每次 `self.freelist.scan()` 拿到一个 256 宽的 `Scan` 区间：`Freelist::scan` 先判 `id_limit == 0` 返回空区间，否则 `num_buckets = id_limit.div_ceil(SCAN_SIZE)`，`bucket = scan_bucket.fetch_add(1, Relaxed) % num_buckets`，再把 `bucket * SCAN_SIZE` 作为起点、`min(start + 256, id_limit)` 作为终点。`fetch_add` 让并发线程各自拿到不同的桶序号，所以多个同时扫描的线程在未回绕时扫的是互不相交的区间。计数溢出后回绕是允许的，源码说“可能产生一点冗余扫描，但这很少见”。

拿到 `Scan` 后 `scan_acquire` 逐项读 `tags[slot]`，若 `load(Relaxed) == Tag::AVAILABLE`：还没有收获时调 `try_acquire(tag, slot)` 尝试认领，成功就记进 `acquired` 但不立刻返回，而是继续扫完当前桶；之后再遇到 `AVAILABLE` 的编号就 `freelist.push(slot)` 放进回收队列，让别的线程通过 `pop` 拿到它——这就是“合作扫描”。扫完一个桶后若已有 `acquired` 就返回；否则累计 `chunks_since_freelist_check`，满 `CHECK_FREELIST_EVERY`（4）就调用 `pop_recycled()` 看有没有别的线程送来的号，有就 `Store::slot(id)` 认领并返回。整个 `while remaining != 0` 跑完仍空手则返回 `None`。

### 扫描空手的回退：try_drain 推进纪元

`scan_acquire()` 返回 `None`，`acquire` 调 `self.try_drain()`：它内部调 `registry.try_advance()`，能推进则遍历返回的 `Drain`，逐个走后端 `reclaim`、把标签改回 `AVAILABLE`、调用 `freelist.push(i)`。所以推进纪元本身并不直接给本次 `acquire` 一个编号——它把回收的编号放进队列，要等下一轮循环的 `pop` 从队列里取出来。`acquire` 的整个流程因此可以概括为：对一个 `for _ in 0..SCAN_ADVANCE_RETRY_LIMIT` 循环，`freelist.pop()` 给出 `Found(id)` → `slot(id)` 成功就返回、失败就继续；给出 `Scan` → `scan_acquire()` 成功就返回、失败就 `try_drain()` 后继续；20 轮都拿不到才返回 `None`。

### push 的边界与丢号

`Freelist::push(id)` 很短：`if id < self.id_limit.value() { self.recycled.push(id).is_ok() } else { false }`。越界编号与满队列入队失败都返回 `false`，`Store::try_drain` 里 `self.freelist.push(i)` 的返回值没有处理——队列满时该编号不会进入队列，它没有其他登记处，但仍是 `AVAILABLE`，以后会被扫描发现，或者被其他线程扫描时顺便 push 回来。测试 `push_returns_false_when_recycled_full` 用容量 2 验证第三条推入返回 false，并确认先前入队的 2、3 仍能按序 pop 出来；`push_rejects_ids_at_or_above_max` 验证 `id=4`、`u32::MAX` 在 `max=4` 时都被拒。`Store::scan_acquire` 里对 `AVAILABLE` 槽位的回填 `self.freelist.push(slot)` 也走同一条路径，所以扫描阶段本身就在重新填充队列。

### 多个并发取号者的互不干扰

测试 `concurrent_pop_yields_unique_ids` 起 8 条线程带屏障同时 `pop`，断言所有线程收集到的编号排序后正好是 `0..4096` 且没有重复——赌的是 `next` 的 CAS 不会让两个线程拿到同一个值。`concurrent_scan_partitions_one_pass` 验证 4 个桶、4 条线程各调一次 `scan()` 能把整个 `0..max` 不重不漏地分完。而真实的 `Store` 里还有一层并发保护：`Found(id)` 不等于可用，`Store::slot(id)` 内部的 `try_acquire` 对标签做 CAS；两个线程即使从不同来源拿到同一个 id，也只有一方能把 `AVAILABLE` 改成 `OWNED`。`Freelist` 里可写的字段全是原子或并发队列，没有互斥锁。

### 复用为何对长跑服务重要

按模块文档的模型：如果每删除一个向量编号就永久损失，ID 空间高水位会随累计 deletions 单调上升，最终超过 `id_limit` 时铸号停用；此后只有已回收的编号或扫描到的空闲槽能被复用。回收队列和扫描把那些槽捡回来。队列容量有限，满时丢弃的编号没有被忘掉——它们仍是 `AVAILABLE`，扫描时会被再次收录进队列；`Store::try_drain` 一次最多回收一批，随后扫描兜底保证编号不会永久漏掉。这一整套机制与 `tag.rs` 的状态机是配套的：编号只是候选，真正把槽位从 `AVAILABLE` 推入 `OWNED` 的始终是 `try_acquire` 的 CAS。

## 一次操作里数据怎么变

取 `id_limit = 4`、回收队列容量 2 的 `Store`（示范值）。初始：标签 `[AVAILABLE; 4]`，`next = 0`，队列空，`scan_bucket = 0`。

1. 第一次 `acquire`：`freelist.pop()` 队列空、`next = 0 < 4`，CAS 得到 `Found(0)`；`slot(0)` 对标签 CAS `0→1` 成功，返回 `Exclusive`，`next` 变成 1。此时标签 `[OWNED, AVAILABLE, AVAILABLE, AVAILABLE]`。
2. 第二次、第三次：铸号分别得 1、2，`next = 3`。如果此时对 0 调用 `retire(0)` 并经 `try_drain` 回收，`try_drain` 把标签 `RETIRING→AVAILABLE`、`freelist.push(0)` 入队成功。接下来一次 `acquire` 会先 `pop` 得 `Found(0)` 而不是铸新号 3——队列优先；`slot(0)` 再次 CAS 成功，`next` 保持 3。
3. 若铸号不是优先项而回收队列有多项：设队列里已有 `[0,1]`（容量 2）。`pop` 先弹出 0，再弹出 1；第三次 `pop` 队列空，才铸 `next = 3`。这期间若又有编号回收，`push` 因队列满失败，只返回 false。
4. `next` 达到 `id_limit = 4` 后，若此时标签是 `[OWNED, OWNED, OWNED, OWNED]`、队列空：`pop` 返回 `Scan`，`scan_acquire` 按 `remaining = 4.div_ceil(20) = 1` 取一个桶，扫到第一个编号标签为 `OWNED`（非 AVAILABLE），整段扫完空手；`CHECK_FREELIST_EVERY` 未达 4；`remaining` 变 0，返回 None。`acquire` 调 `try_drain`，若有可回收的就推进并把编号放入队列，下一轮 `pop` 取到它。
5. 若有某个编号已被回收、标签 `AVAILABLE` 但不在队列里：扫描到达该桶时 `tags[slot] == AVAILABLE`，`try_acquire` 成功即返回。若扫描线程已经有收获，这次遇到的空闲槽会被 `freelist.push` 进队列，留给别的线程。

把上面的步数再放大一点看几个关键数值。设 `id_limit = 10000`：`SCAN_ADVANCE_RETRY_LIMIT = 20` 让 `scan_acquire` 每轮的 `remaining` 初始为 `10000.div_ceil(20) = 500`，所以一次调用通常只看 1–2 个 256 宽的桶，20 轮循环全部失败才相当于把 10000 个编号扫过一遍。`scan_bucket.fetch_add(1) % num_buckets` 中 `num_buckets = 10000.div_ceil(256) = 40`，因此 `scan_bucket` 的第 40 次推进回绕到 0，这时并发线程可能拿到已经扫过的桶，源码把这称为“可接受的冗余”。每一步中真正改变共享状态的只有两类动作：编号进入 `recycled` 队列（`try_drain` 的回收或扫描线程的顺带回填），或某个槽位的标签经 CAS 从 `AVAILABLE` 变成 `OWNED`。其余如 `next` 与 `scan_bucket` 的推进只是分配器的簿记，不改动任何槽位内容。这也说明为什么并发正确性最终落在标签上：即使 `Freelist` 暂时“多给”或“少给”几个编号，标签的互斥 CAS 仍保证每个槽位只会被一个写者独占，扫描只是多发或漏发候选。对上层调用者而言，`acquire` 返回 `None`（20 轮均未成功）比返回一个错误更常见，它表示此刻没有可认领的编号，调用方可以稍后重试而不是把它当成永久失败。

## 关键取舍

队列容量换命中率。`freelist_recycle_capacity` 越大，更多回收编号能进快路径，扫描与铸号消耗越少；代价是结构常驻内存按容量增长。`Config` 的文档直言“加大容量能取到更多回收编号而不触发扫描，但会花更多内存”。满时丢弃编号并非泄漏：编号仍在标签表里是 AVAILABLE。

铸号只进不退、不做空闲池管理。`next` 是单调整数，回收的编号永远不会减少它。好处是铸号只需一次 CAS、没有堆分配的槽表；代价是编号空间的高水位一旦升高就不回落，于是必须有回收队列或扫描让“已铸但空闲”的编号重新可用，否则高水位持续上升。这一设计也意味着 `next` 不是“当前活跃点数”，而是“历史最高铸号”。

扫描以合作换覆盖。单线程扫描整张标签表在百万级编号上太贵，所以把 `id_limit` 分 20 份、每轮只扫一份，并把扫到的额外空闲槽回填进共享队列；其他线程的每次 `pop` 都可能直接受益。代价是回填满队列时失败、多余扫描在 `scan_bucket` 回绕后可能出现。

权威与加速器分离。`Freelist` 可以给出过期、冲突或重复的编号候选，但不能把忙槽给成空闲——最终判定是标签 CAS。这使 `Freelist` 的实现更简单（原子变量 + 无锁队列），也让编号的正确性不依赖提前把 `Freelist` 做到完全精确。

容量、释放时机与用法

## 边界与常见误解

- **“`Freelist::pop` 返回的编号一定可用。”** 否。它是加速结构，不是权威；`Store::acquire` 拿到 `Id::Found(id)` 后还要 `Store::slot(id)` 做标签 CAS，失败继续下一轮。源码文档明言“`Freelist` 并不试图成为槽位编号已用未用的权威列表”。
- **“回收队列满了，被丢弃的编号就丢了。”** 编号只是没有进快路径，它的标签仍是 `AVAILABLE`，`Freelist::push` 返回 false 但槽位状态没变；合作扫描经过时会把它重新收录进队列。
- **“铸号耗尽了，所有空槽都不可用了。”** 只是 `next` 走完，`pop` 改返回 `Id::Scan`；扫描、`try_drain` 回收与已被别人 `push` 进队列的编号仍可被取到，测试 `pop_returns_scan_when_max_zero` 也显示零上限时直接 Scan。
- **“`next` 就是当前占用数。”** 它不是：回收不会减它，铸一次加一次，到 `id_limit` 就永久停用。它是已铸编号的高水位计数。
- **“单线程扫描会扫完整张表。”** `scan_acquire` 一轮只扫约 `id_limit.div_ceil(20)` 个槽位，外层 20 轮重试才覆盖全表；并且 `Freelist::scan` 的桶由全局 `scan_bucket` 轮转，并发时各线程拿不同桶。
- **“`scan_bucket` 只增不减，所以扫描会一直扫新区域。”** 当 `id_limit` 非零时桶号取模 `num_buckets` 后回绕；`while` 循环与 `scan_bucket` 本身都不是按压可整除划分，`remaining` 用 `saturating_sub` 扣减以避免下溢。`Freelist::scan` 在 `id_limit == 0` 时直接返回 `0..0`，不会除零。
- **“`pop_recycled` 是 `pop` 的别名。”** 前者只 `recycled.pop()` 返回 `Option<u32>`，不铸号、不返回 Scan；测试 `pop_recycled_does_not_mint` 断言队列空时它返回 None 且 `next` 仍为 0，随后 `pop()` 才铸出 0。

## 源码落点

- `diskann-inmem/src/freelist.rs`：`Freelist`（`new`、`pop`、`pop_recycled`、`scan`、`push`）、`Id`、`Scan`、常量 `SCAN_SIZE`，以及模块文档的三层优先级说明。
- `diskann-inmem/src/store/mod.rs`：`Config`（`freelist_recycle_capacity`、`DEFAULT_FREELIST_RECYCLE_CAPACITY`）、`Store::acquire`、`scan_acquire`、`slot`、`try_acquire`、`try_drain`、常量 `SCAN_ADVANCE_RETRY_LIMIT`、`CHECK_FREELIST_EVERY`。
- 权威状态定义见 `diskann-inmem/src/tag.rs` 的 `Tag::AVAILABLE`、`Tag::RETIRING` 与 `Authoritative`。
- 纪元推进：`diskann-inmem/src/epoch.rs` 的 `Registry::try_advance`、`Drain`、`Retire`（回收时机详见 f58）。
- 现有测试：`freelist.rs` 中的 `pop_mints_sequentially_until_exhausted`、`recycled_ids_take_precedence_over_minting`、`push_returns_false_when_recycled_full`、`push_rejects_ids_at_or_above_max`、`pop_recycled_does_not_mint`、`scan_covers_full_range_in_one_pass`、`concurrent_pop_yields_unique_ids`、`concurrent_scan_partitions_one_pass`。

## 参考

- 外部原理：[Fast and Robust Memory Reclamation for Concurrent Data Structures](https://www.cl.cam.ac.uk/techreports/UCAM-CL-TR-579.pdf)（EBR 的出处）。
- 上游仓库：[microsoft/DiskANN](https://github.com/microsoft/DiskANN)；`crossbeam_queue::ArrayQueue` 是有界无锁队列。
- 本系列：[`f58-epoch-retire-reclaim-separation.md`](f58-epoch-retire-reclaim-separation.md)（编号何时被回收）、[`f59-slot-state-machine-publish-order.md`](f59-slot-state-machine-publish-order.md)（标签状态机）。

## 与主核 / AI 的关系

主核 `diskann/src/graph/index.rs` 的 `multi_insert` / `insert` 只看到 provider 返回的内部编号，不感知 `Freelist`：`diskann-inmem` 的 `Provider` 在 `set_element` 时向 `Store::acquire` 要一个可写槽位。对上层索引而言，编号复用意味着一个已经被删除、又被重新分配的编号在两次生命周期里代表不同向量——任何缓存了 `(internal_id, generation)` 之外的读者缓存都可能张冠李戴，这由 f58 的 epoch 与 f59 的标签覆盖。对 AI 记忆类应用，持续增删反而让编号空间重新紧致化，避免了“编号越用越稀疏、缓冲区越来越大”的退化；代价是墓碑绝不能只清编号而不清内容，而本层用 `AVAILABLE` 状态与 EBR 保证旧读者不会看到复用后的编号。
