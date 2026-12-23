---
project: diskann
feature: slot-state-machine-publish-order
title: 槽位状态机与发布顺序：Tag 的五种取值决定谁能读，Release 与 Acquire 决定何时能读
page_type: feature
schema_version: 2
refs:
  - path: diskann-inmem/src/tag.rs
    symbols: [Tag, AtomicTag, Authoritative, ReadOnly, can_read, is_reserved]
  - path: diskann-inmem/src/store/mod.rs
    symbols: [Store, Exclusive, publish, freeze, try_acquire, slot]
  - path: diskann-inmem/src/store/slots.rs
    symbols: [Slots, Exclusive, publish, freeze, abort, acquire, retire, reclaim]
  - path: diskann-inmem/src/store/intrusive.rs
    symbols: [Reader, Intrusive, Exclusive, read_in_bounds, can_read]
  - path: diskann-inmem/src/store/packed.rs
    symbols: [Packed, Exclusive, Readable]
  - path: diskann-inmem/src/store/checked.rs
    symbols: [Entry, ReadEntry, WriteEntry, publish, try_read]
  - path: diskann-inmem/src/store/simple.rs
    symbols: [Simple, Reader, can_read]
  - path: diskann-inmem/src/epoch.rs
    symbols: [Registry, ReadGuard, Retire, Drain]
---

# 槽位状态机与发布顺序：Tag 的五种取值决定谁能读，Release 与 Acquire 决定何时能读

<figure class="wiki-viz" data-viz="diskann-f59-intrusive-tag-layout" data-kind="struct-layout" data-title="槽位记录：数据区之后紧接 1 字节 AtomicTag 与对齐填充"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f59-intrusive-tag-layout.html" title="槽位记录：数据区之后紧接 1 字节 AtomicTag 与对齐填充" loading="lazy" style="width:100%;min-height:620px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 先讲个场景

想象 `diskann-inmem` 的一个并发图索引正在被多条写线程插入向量，同时有检索线程不断读取旧向量。一块容量有限的缓冲区按编号切成槽位：写者往某个空槽写字节，写完后希望所有读者都能看见；读者拿到一个编号后，要先判断它是不是有效数据，再读它的内容；日后删除时，槽位还得能被回收再利用。上一页（f58）讲了 epoch 回收决定“何时可以复用内存”，这一页要回答更靠前的问题：单个槽位此刻处于什么状态，状态用什么数值表示，谁有资格把它从一种状态推到另一种状态，以及写进去的字节凭什么对后来读到状态的人可见。

这三件事在源码里是分开落位的。`tag.rs` 定义了一份只有五种取值的 `Tag` 词表和一张合法性由使用者自行遵守的迁移图；`store/mod.rs` 的 `Store` 与 `Exclusive` 负责在真实操作中按正确内存序写标签；各后端（`intrusive`、`packed`、`simple`、`checked`）在读取时用自己的方式再查一次可读性。类型系统并不强制标签协议走对，源码模块文档原话是“only the documented transitions on Tag are sound, and it is the caller's responsibility to follow them”。下面按“词表—落位—迁移—读取—回收”的顺序把它走一遍。

## 一句话职责

`Tag` / `AtomicTag` 给每个槽位一个 1 字节的原子状态值，`Store::try_acquire` 用 CAS 把 `AVAILABLE` 改成 `OWNED` 取得独占，`Exclusive::publish`（或 `freeze`）先用 `Ordering::Release` 写标签把写入内容对外发布，读者用 `Ordering::Acquire` 读标签、确认 `can_read()` 后再读数据；`retire` 只把 `PUBLISHED` 推到 `RETIRING`，回收后回到 `AVAILABLE`。

## 机制是什么

先说词表。`Tag(u8)` 用五个具名常量划出两组：低值是 0 `AVAILABLE`、1 `OWNED`、2 `RETIRING`，高值是 254 `PUBLISHED`（`u8::MAX - 1`）与 255 `FROZEN`（`u8::MAX`）。`can_read` 只做一次比较 `self >= Self::PUBLISHED`：零到二都不可读，254 与 255 可读。`is_reserved` 表达“不是协议中途可以退休的值”：它写成 `(self <= Self::RESERVED) || (self == Self::FROZEN)`，其中 `RESERVED` 就是 `RETIRING`，所以 0、1、2 与 255 都算保留，只有 254 能进入退休。数值这样排不是巧合：源码注释说，可读与不可读各占高半区与低半区，使检查退化成单次比较；而保留值是连续的低段，让 `is_reserved` 也能一次比出。

再说数据结构的总体职责划分。`tag.rs` 的 `Authoritative` 是一个 `Arc<[AtomicTag]>`，按编号索引，是“槽位状态的权威来源”，构造时用 `Tag::AVAILABLE` 填满整个 `id_limit`；它提供 `read_only()` 产出 `ReadOnly` 句柄，后者持有同一份 `Arc` 克隆，`ReadOnly::can_read(i)` 以 `Ordering::Acquire` 读标签并返回是否可读，越界返回 `false`。但权威标签只是协议的一部分：`store/mod.rs` 的 `Store<T>` 还持有一个 `slots: T`（真正承载数据与各后端自己的可读性镜像）、`registry: Registry` 和 `neighbors`。模块注释明确说，标签对每个槽位是“authoritative”的，但后端（例如 `packed` 的位图、`checked` 的 `RwLock`）用自己的数据结构和锁来配合这套协议。

第三，内存序是这套机制的核心承诺。`Tag` 文档给出的四条合法迁移各自带了序要求：`AVAILABLE → OWNED` 用 CAS 确保独占；`OWNED → PUBLISHED` “必须是一个 `Ordering::Release` 存储，且只能由取得所有权的那条线程做”；`PUBLISHED → RETIRING` 必须在持有一个 `ReadGuard` 的情况下进行、可用 Relaxed；`RETIRING → AVAILABLE` 只能对从 `Drain` 取出的槽位做，并且“如果有写则这次迁移必须用 `Ordering::Release`”。读一侧的规则是对 `can_read()` 的检查可以在 `Ordering::Acquire` 加载之后进行。为什么不能把发布写成 Relaxed？设想写者对向量字节做了非原子写入，再用 Relaxed 把标签改成 PUBLISHED；读者 Relaxed 读到 PUBLISHED 后去读字节，硬件与编译器都允许读者看见旧字节。`Release` 存储与 `Acquire` 加载配对，才建立了 happens-before：写者发布之前的所有写入对读到该发布的读者可见。这是 Rust 内存模型下的标准同步对；在源代码层面，`Exclusive::publish` 里先完成 `Slots::Exclusive::publish`，再 `store(Tag::PUBLISHED, Ordering::Release)`，顺序不能互换，否则读者可能读到标签已发布却字节尚未写完的槽位。

第四，标签与各后端的关系并非“标签写完就完事”。因为数据真正落在后端自己的缓冲、位图或锁保护的结构里，`Store` 的每次状态变化都是“调用后端生命周期钩子 + 写标签”两步，`slots.rs` 把这层契约固化成三个 trait：`SlotsConfig::build` 在建库时拿到 `tag::Authoritative` 引用以便后端共享标签视图；`Slots::{acquire, retire, reclaim}` 是 Store 驱动的三个状态钩子；`Exclusive::{publish, freeze, abort}` 是写者持有期间必须择一调用的终结方法。模块注释特别强调：写者拿到的 `Exclusive` “**may not** be dropped or forgotten without one of these methods being called”——普通丢弃会经由 `store/mod.rs` 的 `Exclusive::drop` 走 `abort` 路径并写回 AVAILABLE，从而保证半途失败的写不会把槽位留在 OWNED。

<figure class="wiki-viz" data-viz="diskann-f59-slot-lifecycle" data-kind="step-machine" data-title="槽位状态机：认领、发布、冻结、中止、退休、回收六条迁移"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f59-slot-lifecycle.html" title="槽位状态机：认领、发布、冻结、中止、退休、回收六条迁移" loading="lazy" style="width:100%;min-height:620px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`Tag` 是 `#[repr(transparent)]` 的 `struct Tag(u8)`，只占一个字节，常量定义直接给出数值。`AtomicTag(AtomicU8)` 同样是 `#[repr(transparent)]`，在启用 quantization、integration-test 等特性时导出一个 `SIZE` 常量等于 `size_of::<Self>()`。`AtomicTag` 的方法很薄：`new(tag)`、`load(ordering)`、`store(val, ordering)`、`compare_exchange(current, new, success, failure)`，以及在测试与集成特性下提供的 `from_ptr`（把对齐的原始指针当成新增原子共享引用）。它们本身不做任何协议检查，注释反复提示“Memory orderings are the caller's responsibility”。

`Authoritative` 与 `ReadOnly` 是权威标签表的两面：前者唯一可写，持有 `Arc<[AtomicTag]>` 并实现 `Deref<Target = [AtomicTag]>`，因此 `authoritative[i].store(...)` 直接作用在具体槽位；后者只在需要只读视图的后端（`simple` 的 `Reader` 持 `&tag::ReadOnly`，`intrusive` 保存标签以做断言检查）之间克隆，不能修改。`Authoritative::new(id_limit)` 用 `repeat_n(Tag::AVAILABLE, id_limit.as_usize())` 初始化，整张表在构造期就确定了尺寸。

`store/mod.rs` 里与状态机直接打交道的两个结构最值得看。`Store<T>` 存 `slots: T`、`tags: tag::Authoritative`、`freelist: Freelist`、`registry: Registry`、`neighbors: Neighbors`——标签与槽位是分字段放的，但关注同一组编号。`Exclusive<'a, E>` 是写者拿到的写句柄，字段是 `tag: &'a AtomicTag`、`data: ManuallyDrop<E>` 和 `slot: u32`：它同时握着“我要改的标签”和“后端内部句柄”；`data` 用 `ManuallyDrop` 包裹，因为它的所有权要在 `publish`/`freeze` 里移交给 `ManuallyDrop::take`，而正常 `Drop` 时则交给 `abort`。`Slots::Exclusive` 对应的后端类型各自不同：`intrusive::Exclusive` 只有 `&mut Buffer` 类的东西并实现 `as_mut_slice`；`checked::Exclusive` 持有 `WriteEntry`（内含锁护卫）；`packed::Exclusive` 持有可写字节切片与后端句柄。

各后端如何“贴着数据放标签”，差异很大。`intrusive` 的 `Intrusive::bytes_plus_tag` 表示每条记录的字节数包含末尾一个标签的 `AtomicTag::SIZE`，记录本身是一段填充到 stride 的缓冲；`Reader::read_in_bounds` 先把记录的 unpadded 长度切成 `data` 和末尾 1 字节 `tag_ptr` 两段，再对 `tag_ptr` 做 `AtomicTag::from_ptr` 并 `load(Ordering::Acquire).can_read()`，通过则返回 `data.as_slice()`，否则 `None`。源码注释写明这是“Must be Acquire”。所以对 intrusive 来说，读一条数据只访问一次缓存行里的同一记录，标签就贴在数据后；`store/packed.rs` 则把可读位聚到另一张 `Readable { slots: Box<[AtomicU64]> }`，每 64 槽一个字，位与槽号一一对应，可读性是 1 bit/槽。`checked` 后端走最重的路线：每个 `Entry` 含 `readable: AtomicBool` 和 `state: RwLock<State>`，读前查 `readable`，写完先放写锁再 `store(true, Release)`，它的注释提醒“必须先在释放读护卫后再广播”。`simple` 后端的数据只是 `Buffer` 切片，可读性完全委托给共享的 `tag::ReadOnly`。

再补一层布局上的事实，免得把四种后端混为一谈。`intrusive` 的 `Intrusive` 记录每条按 `bytes_plus_tag()` 字节存进 `Buffer`，`prefetch_bytes_for` 还会把这个含标签的尺寸向下取整到预取单位；`Reader` 因此能在同一个缓存行里把数据与状态一起抓回来，代价是尾部 1 字节标签要与数据同处一个对齐切片。`packed` 的 `Packed` 则是“数据体 + 位图”两个独立块：数据体持有可写字节区，位图的 `Readable::new` 按 `id_limit.div_ceil(Bytes::CACHELINE)` 分配若干个 `AtomicU64`，每个字管 64 个槽，第 `i % 64` 位是槽 i 的可读位；读这条数据时先访问位图的第 `i / 64` 个字，再访问数据体的第 i 条记录，跨两处内存。`checked` 的 `Entry` 把状态与 `RwLock<State>` 一起装进结构体数组，`ReadEntry` 持 `RwLockReadGuard` 与 `readable` 引用，`WriteEntry` 持写锁护卫，状态迁移断言在持锁状态下完成。`simple` 的 `Simple` 仅有 `Buffer`，每个 `Reader` 另外拿着 `&tag::ReadOnly` 与 `ReadGuard`。四种布局对 `Store` 而言都藏在 `slots::Slots` 之后，`Store` 只持有 `Authoritative` 标签表与它们各自的句柄。

<figure class="wiki-viz" data-viz="diskann-f59-tag-action-matrix" data-kind="matrix-grid" data-title="五种 Tag 值与读者、写者、退休者动作的允许矩阵"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f59-tag-action-matrix.html" title="五种 Tag 值与读者、写者、退休者动作的允许矩阵" loading="lazy" style="width:100%;min-height:620px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 先看词表本身如何编码状态

`Tag::new(value)` 是私有的常量构造器，外部代码只能通过五个具名常量引用标签；`value()` 取回字节以便 `AtomicU8` 存取。`Tag` 实现了 `Display`，把五个已知值打印成 `Tag(AVAILABLE)` 这类可读文本，其余打印原始数值——测试 `test_display` 断言了 `Tag(3)` 与 `Tag(253)` 两个夹在词表缝隙里的值会被如实显示，这提醒读者词表之外的字节虽然可能被构造，却没有任何合法迁移经过它们。`is_reserved` 的语义有两部分：低段三个值与 FROZEN 都是保留值，“保留”的含义见 `Store::retire`——它们不是可以被退休的源状态。`can_read` 的注释解释为什么把它拆成“高可读 / 低不可读”两半：检查就是 `self >= Self::PUBLISHED` 一次比较，编译成一条字节比较指令。

### AtomicTag 只是 AtomicU8 的薄包装

`AtomicTag` 没有加锁也没有状态检查，四个方法直接转发给 `AtomicU8`。真正让标签安全的是类型层约束：模块开头说 `Tag` 更新与读取都“should use AtomicTag”，而 `Store` 只在 `try_acquire`、`retire` 和 `Exclusive` 的三个终结方法里写标签。`AtomicTag::from_ptr` 带 `unsafe`，要求指针按 `align_of::<AtomicTag>()` 对齐、在整个生命周期可读写、底层分配活得更久，并且“不得引入冲突的原子与非原子访问，或不同宽度的原子访问”。`intrusive` 的读者就是在这个前提上，从缓冲里临时把它当成 `&AtomicTag` 来加载标签。

### 认领：try_acquire 的两步读与 CAS

`Store::slot(i)` 先 `tags.get(i)`，越界直接 `None`，然后调用 `unsafe fn try_acquire(tag, slot)`。`try_acquire` 的面部动作只有两次原子操作：第一，`if tag.load(Ordering::Relaxed) != Tag::AVAILABLE { return None; }` 是一次乐观预检，避免对几乎肯定会被拒绝的槽位做更贵的 CAS；第二，`tag.compare_exchange(Tag::AVAILABLE, Tag::OWNED, Ordering::Acquire, Ordering::Relaxed)`。成功返回 `Ok(_)` 后才调用 `Slots::acquire(self.slots(), slot, Lifecycle::new())`，把后端句柄装进 `Exclusive { tag, data: ManuallyDrop::new(data), slot }`。CAS 为什么用 `Acquire` 作成功序？那段注释给出答案：上一次槽位被释放回 AVAILABLE 的转换是 Release 存储，Acquire 的 CAS 与之同步，使此前回收过程对槽位的复位写入对新写者可见。失败的比较交换用 Relaxed，因为失败时什么都没得到，无需建立任何先后关系。若 CAS 失败（另一个线程先到），`try_acquire` 返回 `None`，调用者继续从空闲列表取下一个编号。

`Store::acquire()` 把尝试封在最多 `SCAN_ADVANCE_RETRY_LIMIT`（20）轮循环里：每轮先问 `freelist.pop()`，得到 `Found(id)` 就交给 `slot(id)`，可能因 CAS 失败而落空；得到 `Scan` 就尝试合作扫描，仍失败则尝试推进纪元回收一些槽位，再回到取号。也就是说“能不能认领”与“编号从哪里来”在 Store 这一层是两层不同的判定：编号候选可能过期，最终仍要标签的 CAS 说了算。

### 写者独占期间与三种收尾

取得 `Exclusive` 后，写者经 `Exclusive::data(&mut self) -> &mut E` 获得后端写句柄，`intrusive::Exclusive::as_mut_slice` 借出 `&mut [u8]`，因为独占保证没有别的读护卫存在，写入无需任何原子协议。写完之后必须三选一。

`Exclusive::publish(self) -> u32` 的步骤：记下 `id = self.slot()`，把 `self` 包进新的 `ManuallyDrop` 屏蔽普通析构，用 `ManuallyDrop::take` 把内部句柄移出，调用 `slots::Exclusive::publish(data, Lifecycle::new())`，最后 `me.tag.store(Tag::PUBLISHED, Ordering::Release)`，返回 id。函数签名取 `self` 而非 `&self`，从类型上保证一个认领只能发布一次。后端 publish 具体做什么取决于后端：`intrusive::Exclusive::publish` 为空体（标签就是可读性来源）；`packed` 的 publish 在 `Readable` 位图上调用 `acquire(i).publish()` 置位；`checked` 的 `WriteEntry::publish` 替换 `State` 为 `Published`，断言旧状态是 `Available`，先丢弃写锁护卫，再以 Release 置 `readable = true`。

`Exclusive::freeze(self)` 与 publish 形制相同，唯一差别是最后写 `Tag::FROZEN`（也是 Release）。冻结防止槽位被退休，源码 `slots.rs` 的模块图把它标为终态，特别用于预加载后冻结整批数据，使只读建图阶段可以绕开并发。

正常 `Drop` 即 abort：如果 `Exclusive` 没有经过 publish 或 freeze 就被销毁（比如写途出错提前返回），`Drop::drop(&mut self)` 调 `ManuallyDrop::take` 取出内部句柄交给 `slots::Exclusive::abort`，再 `self.tag.store(Tag::AVAILABLE, Ordering::Release)`。这会丢弃写了一半的数据、把槽位还给空闲池。已经走过 publish 的路径里 `Exclusive` 已被包进新的 `ManuallyDrop`，其析构不会触发，因此不会出现“发布后又被 drop 写回 AVAILABLE”的情形。

### 读一侧：谁在查标签，怎么读

读取入口通常借 `Store::read_guard` 拿一个 `epoch::ReadGuard` 再构造后端 `Reader`。`Store::can_read_approximate(i)` 以 `Relaxed` 加载 `tags[i].can_read()`，文档直说它“只是近似、非同步”，只适合在不需要严格可见性的场合做筛选提示（例如过滤谓词评估）。真正的单次数据读走各后端：

`intrusive::Reader::read_in_bounds` 与 `can_read` 核实了贴数据放标签这一布局：`can_read(i)` 从缓冲第 i 条记录的起点加上 `unpadded - 1` 得到 `tag_ptr`，用 `AtomicTag::from_ptr(...).load(Acquire).can_read()`；`read_in_bounds` 不重复取指针，先把 `buffer.get_unchecked(i)` 截断到 `unpadded`，再 `split_unchecked(unpadded - 1)` 切出数据段与标签段，以 Acquire 读标签，可读则把数据段转成切片。这条路径的成功读取成本是一次标签原子加载，且加载与数据同处一条缓存行。

`simple::Reader` 持有 `&tag::ReadOnly`，`read_in_bounds` 先问 `self.tags.can_read(i)`（ReadOnly 内部用 Acquire 加载），通过才返回由 `buffer.get(i)` 截断到 `bytes` 的切片；这也是 `simple::Config::build` 在构造时向 `Authoritative::read_only()` 索要句柄的原因。

`packed::Reader` 持有 `&Packed`，读的可读性判断走 `Readable` 位图而不是权威 `Authoritative` 表；`Packed` 构造时接收 `tags.id_limit` 只为确定位图长度。位图的更新全部发生在 `store/packed.rs` 的 `slots::Slots`、`slots::Exclusive` 实现里。

`checked::Entry::try_read` 是另一番风味：读 `self.readable.load(Acquire)` 为真才走 `expect_read`，而 `expect_read` 故意不再检查 `readable`，直接用 `self.state.try_read()` 拿读锁护卫，源码注释解释是因为在两次检查之间槽位可能已退休，但 EBR 保证槽位不会被回收复用，读锁仍然可以拿到；`ReadEntry::retire` 以 `Release` 交换 `readable` 为假并断言旧状态为 `Published`。

### 退休只认 PUBLISHED

`Store::retire(i)` 先取 `tags.get(i)`（越界报 `OutOfBounds`），`current = tag.load(Relaxed)`，若 `current.is_reserved()` 立刻返回 `Err(SlotIsReserved { tag: current })`。这行检查把 AVAILABLE、OWNED、RETIRING 和 FROZEN 都挡在外面：空槽没内容可退，正在写的槽应由写者经 abort/publish 决定去留，已退休的不能重复退，冻结的要活到最后。通过后向 `registry.retire()` 索取一个 `WriteGuard`，失败映射为 `GuardUnavailable`。核心动作是 `tag.compare_exchange(current, Tag::RETIRING, Relaxed, Relaxed)`：成功后调用 `slots::Slots::retire(self.slots(), i, Lifecycle::new())` 把后端镜像也切到不可读（如 packed 清位、checked 把 readable 置假），最后 `guard.retire(i as u32)` 把编号入队等待回收；CAS 失败（被并发线程抢先改过标签）返回 `CouldNotClaimSlot`。这里标签 CAS 用 Relaxed 是源码刻意为之，注释说标签立刻变得不可读，新的读者不会进来，真正重写数据还得等标志推进。

### 回收与重新可用

`Store::try_drain` 从 `registry.try_advance()` 拿到 `Drain`，对每个弹出的编号 i：先断言 `tags.get(i)` 存在，否则 panic 报“回收时收到无效 ID”；调用 `unsafe { slots::Slots::reclaim(self.slots(), i, Lifecycle::new()) }` 让后端复位槽位（注释明确说“在写主标签之前先释放槽位，反过来会过早宣告可用”）；随后断言当前标签 `load(Relaxed)` 等于 `Tag::RETIRING`，不相等直接 panic “CONCURRENCY VIOLATION”；最后 `tag.store(Tag::AVAILABLE, Ordering::Release)` 并以 `freelist.push(i)` 把编号交回空闲池（在队列满时 `push` 返回 `false`，编号由扫描路径兜底找回）。这一 Release 存储与写者下次 `try_acquire` 里的 Acquire CAS 同步，形成“回收复位 → 谁先认领谁看见”的闭环。至此一个槽位走完 `AVAILABLE →(acquire) OWNED →(publish) PUBLISHED →(retire) RETIRING →(reclaim) AVAILABLE`，任一中间态都可沿合法边退出。

## 一次操作里数据怎么变

以“写者插入一条记录、随后读者读取、然后删除回收”为例，跟踪槽位 3（假设它刚从空闲池被分配）。第一步认领：`Store::try_acquire` 里 `AtomicU8` 由 0 经 CAS 变 1（成功序 Acquire），`tags[3]` 与（若有镜像）后端槽位就绪，调用者拿到 `Exclusive`，此时 `can_read` 对任何读者都是 false。第二步写数据：写者通过 `as_mut_slice` 把向量字节写进槽 3 的数据区——这不受原子保护，但此刻没有任何人能读到它，因为标签是 OWNED 即 1 低于 PUBLISHED。第三步发布：`Exclusive::publish` 先让后端让槽位可读，然后 `store(254, Release)`。Release 语义保证“数据区写入”和“镜像置位”都在标签变成 254 之前完成，且对任何随后 Acquire 读到 254 的线程可见。第四步读者读：`intrusive::Reader` 在同一记录末尾 Acquire 加载到 254，`254 >= 254` 为真，返回切片；此后只要读者还持着构造时拿到的 `ReadGuard`，即使槽位被退休也不担心被覆写。第五步退休：`Store::retire(3)` 确认 254 非保留，CAS 把标签改成 2（RETIRING），后端镜像同时清可读位，`guard.retire(3)` 把 3 放进对应纪元的队列；此刻新读者读标签得 2，`2 >= 254` 为假而拒绝。第六步回收：纪元推进、`Drain` 交出 3，`Slots::reclaim` 复位后端，断言标签仍为 2，然后 `store(0, Release)` 并以 `freelist.push(3)` 归还编号；下一位写者的 Acquire CAS 看到 0 即可重新认领。

对照一条异常路径：写者取得 OWNED 后因 `?` 提前返回，`Exclusive` 在作用域结束时 `Drop`：若没调过 publish/freeze，`abort` 复位后端并 `store(0, Release)`，数据被丢弃、槽位回到可用；若已 `publish` 则 `me.data` 已被 `ManuallyDrop::take` 移走并由新的 `ManuallyDrop` 接管，旧对象屏蔽了析构，不会再次走 abort 路径。

再对照冻结与失败重试两种走法。若写者在 OWNED 期间调用的是 `Exclusive::freeze`，标签从 1 直接变成 255，后端同步进入冻结状态；此后它永远不会出现在 `Drain` 里，`retire(3)` 读到 255 时 `is_reserved` 为真直接报 `SlotIsReserved`，槽位被永久占用——这正是预加载场景所需的语义。若两个写者同时争抢一个刚从 AVAILABLE 放出的编号 3：两者都先 Relaxed 读到了 0，但只有一个 CAS 能把 0 改成 1，胜者拿走 `Exclusive` 并把标签先写成 1；败者的 `compare_exchange` 返回实际值 1，`try_acquire` 返回 `None`，它不会碰后端数据，而是去 `freelist` 取下一个编号。整个过程中败者从未进入 OWNED，也就没有需要撤销的写入。若两个删除者同时对已发布的槽位 3 调 `retire`：两者都读到 254 并通过 `is_reserved` 检查，但只有一人能 CAS 254→2 成功，另一人的 `CouldNotClaimSlot` 表示“已经被别的线程标成 RETIRING 或状态变了”，同一编号不会重复入队。过期读者在这之后到达 `Reader`，在同一记录尾部读到 2，`can_read` 假而收到 `None`；已经持有 `ReadGuard` 且更早读到 254 的读者则不受影响，要等它的纪元登记被 `try_advance` 越过，这个编号才进得了回收。数据区、位图、标签这三样东西在整个流程中始终由标签值与纪元两道闸门协调，任何一步的内存序或顺序写错，都会在这条例子里表现为读者读到半写数据、读到已回收槽位，或者同一个编号被重复退休。

## 关键取舍

第一，状态值与数据分离还是贴身存放。intrusive 把 1 字节标签放进每条记录末尾，读一次缓存行就能同时拿到数据与标签，代价是每条记录多 1 字节并要按 `AtomicTag` 对齐；packed 把可读位聚成 1 bit/槽，读标签是访问另一张位图，换来数据区零额外字节和位图密度；checked 干脆用 `RwLock` 做调试与集成期的严格校验，读要拿锁护卫。源码把这几种实现并列在同一 `slots::Slots` trait 后面，选择权在装配 `Store` 的 `SlotsConfig`。

第二，权威标签与镜像双份。`Authoritative` 是统一的“是否可读/是否保留”的快速来源，但后端仍需自己的镜像（位图、`readable` 位）供自身读路径检查。两份状态靠 `Store` 里“先动镜像再动标签”或“先动标签再动镜像”的固定顺序保持一致；`checked::ReadEntry::retire` 的注释承认在 EBR 保护下清位与放锁的先后“并不重要”，这种宽松只有在正确持有纪元护卫的前提下才成立。

第三，近似检查与严格读取分列。`Store::can_read_approximate` 用 Relaxed 预判，代码注释直言“approximate and non-synchronizing”；而真正交付切片的后端 `read_in_bounds` 必须 Acquire 读标签并往往还要求 `Reader` 携带 `ReadGuard`。过滤评估之类可以容忍瞬时陈旧的路径用轻的，交付内存引用必须用重的，这条界线在源码里是以 `unsafe` 边界画出来的。

第四，类型系统不守卫协议。`Tag` 与 `AtomicTag` 自身没有任何检查，`Store::acquire` 拿到 `Exclusive` 后必须先写数据、再 publish，把 publish 写成 Relaxed 或在 publish 之后继续写数据都会破坏承诺。源码用 `Exclusive` 的消费式 `self` 签名与 `ManuallyDrop` 强制“必选一种收尾”，但对内存序不做编译期保证——`AtomicTag::store` 接受任意 `Ordering`，一切依赖调用者。

## 边界与常见误解

- **“标签只对 intrusive 后端是单一真相”不对。** `simple` 用 `Authoritative` 的只读视图，`packed` 的真实读检查走 `Readable` 位图，`checked` 走 `Entry.readable`。权威 `Authoritative` 表在 `Store` 里更多是登记与统一判定词汇，各后端的镜像语义必须以其自身实现为准；`tag.rs` 文档只保证“按文档迁移时是 sound 的”，并不替后端维护镜像。

- **“写数据需要原子操作”不对。** 写者经 CAS 获得独占的 OWNED 状态，期间没有任何读者能通过状态检查进入，数据区可以普通读写；保证可见性的是一次 release-acquire 握手，不是对数据的逐字节原子化。也正因此，一旦写者绕过 `Exclusive` 直接改数据、把标签 Relaxed 写成 PUBLISHED，读者就可能看见撕裂的字节。

- **“`can_read` 本身就是放行令”不对。** `can_read` 只是 `Tag >= PUBLISHED`；`Store::can_read_approximate` 甚至以 Relaxed 读它。真正安全读取还得后端 `Reader` 在 `ReadGuard` 有效期内完成其 Acquire 检查。它和 f58 讲的 EBR 是互补的两层：标签判“此刻状态是否可读”，纪元判“已读出的引用安全到何时”。

- **“`retire` 可以退休任何非空槽位或冻结槽位”不对。** `is_reserved` 把 255 FROZEN 与 0/1/2 一并排除，只有 `PUBLISHED` 能进入 `RETIRING`；`retire` 对 `OWNED`、`AVAILABLE`、`FROZEN`、`RETIRING` 一律返回 `SlotIsReserved`，对策是让槽位随写者正常收尾或永久保留。

- **“回收后标签回 AVAILABLE 不需要 Release”不对。** 回收路径在断言标签为 RETIRING 后用 Release 写回 AVAILABLE，这一释放与下一次认领的 Acquire CAS 配对，才保证复位后的后端状态对新写者可见；用 Relaxed 会留下数据竞争漏洞。另外，清单里“读写靠两次内存序保证顺序”是简化说法：认领 CAS 用 Acquire，发布与回收用 Release，retire 的 CAS 反而故意用 Relaxed，靠标签不再可读加 EBR 兜底。

## 源码落点

- 标签类型与词表、合法性文档：`diskann-inmem/src/tag.rs` 的 `Tag`（五个常量、`can_read`、`is_reserved`、`Display`）、`AtomicTag`（`load`、`store`、`compare_exchange`、`from_ptr`）、`Authoritative`、`ReadOnly`。
- 后端生命周期契约：`diskann-inmem/src/store/slots.rs` 的 `SlotsConfig`、`Slots`（`acquire`、`retire`、`reclaim`）、`Exclusive`（`publish`、`freeze`、`abort`）。
- Store 与写句柄：`diskann-inmem/src/store/mod.rs` 的 `Store`、`Exclusive`（`publish`、`freeze`、`Drop`）、`try_acquire`、`acquire`、`retire`、`try_drain`、`can_read_approximate`、`read_guard`、`write_guard`。
- 四种后端：`diskann-inmem/src/store/intrusive.rs`（`Intrusive`、`Reader`、`read_in_bounds`、`can_read`）、`diskann-inmem/src/store/packed.rs`（`Packed`、`Readable`）、`diskann-inmem/src/store/checked.rs`（`Entry`、`ReadEntry`、`WriteEntry`、`publish`、`retire`）、`diskann-inmem/src/store/simple.rs`（`Simple`、`Reader::read_in_bounds`）。
- 与纪元协议交汇：`diskann-inmem/src/epoch.rs` 的 `Registry`、`WriteGuard`、`Retire`、`Drain`（f58）。

## 参考

- 外部原理：[Fast and Robust Memory Reclamation for Concurrent Data Structures](https://www.cl.cam.ac.uk/techreports/UCAM-CL-TR-579.pdf)（epoch 回收的经典来源）。
- 上游仓库：[microsoft/DiskANN](https://github.com/microsoft/DiskANN)（diskann-inmem 所在工作区）。
- `diskann-inmem/src/tag.rs` 模块文档与 `Tag` 的 `Allowed Transitions` / `Reading` 注释：本页迁移图的原始出处。
- `diskann-inmem/src/store/slots.rs` 模块文档的 ASCII 状态图与 `Contracts` / `Safety Considerations` 两节。
- 实验性集成测试：`diskann-inmem/src/integration/store/checked.rs`、`packed.rs`、`intrusive.rs`、`simple.rs` 各自把 `Store` 与对应后端组合，`integration/store/mod.rs` 定义共享测试宏。
- 上篇 [`f58-epoch-retire-reclaim-separation.md`](f58-epoch-retire-reclaim-separation.md)，以及批量删除后的释放语义 f56、f57。

## 与主核 / AI 的关系

主核（`diskann` crate 的 `graph::DiskANNIndex`）本身不关心后端如何放标签，它通过 `DataProvider` 的 `NeighborAccessor`/`NeighborAccessorMut` 与 `SetElement` 等 trait 抽象读写；`diskann-inmem` 是把这些 trait 落到内存 `Store` 的一个 provider 实现。对上层建图、删除、检索而言，槽位状态机是隐式契约：只要 provider 保证"publish 之后别的线程可读、retire 之后不可读"，上层就可以用 `ReadGuard` 借出邻接表视图做过滤、剪枝、距离计算，而不用担心并发写者的半成品。对本 Wiki 而言，这一页补全了 f58 “纪元回收”之前的那半张拼图：EBR 决定何时能安全复用内存，Tag 决定一个槽位现在是否应当被读；两者合起来，才是 `diskann-inmem` 并发存储的完整可见性模型。
