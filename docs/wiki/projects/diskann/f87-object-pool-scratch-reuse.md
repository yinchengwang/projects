---
project: diskann
feature: object-pool-scratch-reuse
title: "对象池与搜索暂存复用：池只保存空闲对象，借完可以新建，不能保证每次查询零分配"
page_type: feature
schema_version: 2
refs:
  - path: diskann-utils/src/object_pool.rs
    symbols: [ObjectPool, AsPooled, TryAsPooled, PooledRef, PooledArc, PoolOption, new, with_capacity, try_get_or_create, get_or_create, lock, modify, try_modify, DerefMut, Drop]
  - path: diskann/src/graph/index.rs
    symbols: [DiskANNIndex, search_scratch, new]
  - path: diskann/src/graph/search/scratch.rs
    symbols: [SearchScratch, PriorityQueueConfiguration, AsPooled, create, modify, clear, resize]
  - path: diskann/src/graph/pipnn/partitioning.rs
    symbols: [StripeBuffers, AsPooled, modify]
---
## 先讲个场景

每次搜索要在暂存区记下访问过哪些节点、待展开展开的候选以及临时邻接 ID。把上一次查询的这些结构丢掉，下一查询再从头构造，会重复为容器安排空间。`ObjectPool<SearchScratch>` 将结束查询的可复用对象留给之后，当前已经在用的对象则不会被同时交给别人。若暂时没有空闲会创建，容量到时也会丢弃多余归还。它节省的是可能的分配和重置，并不表示一次查询永远不分空间或不会扩容。

并行查询访问同一索引，每个查询要在暂存区记录已访问节点、最优候选和临时邻接 ID。前一查询结束后若立刻丢掉结构，下一查询就会重新构建集合。`ObjectPool<SearchScratch>` 把空闲对象放入互斥队列，查询借出可独占访问的一个，结束时放回；池中没有空闲时也能调用创建函数。这里省的是可以再次使用的分配和构造，不等于池锁定了一次查询，也不保证冷缓存、扩容或其他资源从不申请。


## 一句话职责

`ObjectPool<T>` 用 `Mutex<VecDeque<T>>` 管理空闲对象，可配置空闲容量；`PooledRef` 或 `PooledArc` 是归还型的独占租约，`AsPooled` 与 `TryAsPooled` 负责任务参数的创建和复用前整洁。搜索以这些对象复用已分配的容器，而不是共享进行中的搜索状态。

## 机制是什么

池的 `len()` 是当前空闲数，`is_empty()` 只判断这个队列是否为空，不代表已没有借出对象。`capacity` 是队列的软重入上限，不是并发查询的最大数。`new(args, initial_size, capacity)` 用 `AsPooled::create` 建初值；`try_new` 用可返回错误的 `try_create` 做初始化，构造中失败就返回整体错误。初始化数可以超过之后设置的容量，现有条目并不因此清走；后续归还检查现存队列长度，只有小于上限才 push_back。因此初始超额后可留下旧的超额，不能简单解读为总对象数永不超过设置值。

从队列取出由 `get_or_create`／`try_get_or_create` 完成。锁只能暂时持有到 `pop_front`，然后释放，才在取出的对象上 `modify` 或 `try_modify`，或在空队列时创建。`get_ref` 返回与池借期相绑定的 `PooledRef`；`get` 在 `Arc<ObjectPool<T>>` 上取得带池 Arc 的 `PooledArc`，可不依赖栈上本地池变量寿命。两者 Deref 到对象，可变访问也由独占租约持有，没有把同一个进行中的 scratch 同时交给两个调用。`PoolOption` 用枚举区分直接拥有的未池化对象与带池租约的对象，因此某些调用可选择不用池而保持同一访问形式。

**AsPooled 的约定不是只把旧对象返回。** `modify(args)` 必须使原有值在语义上等同于 `create(args)`；`TryAsPooled::try_modify` 失败允许丢弃该候选，不返回池。错误对象不应在之后成为另一个任务的合法池项。`SearchScratch` 的 modify 确实 `clear()` 四个结构及计数，再调整固定优先队列的长度并预留新任务需要的值；可伸缩配置则在复用时换成新的固定优先队列。只清空但留下旧高度、旧的容量假设，不能凭对象地址相同算已复用。


## 数据结构长什么样

`ObjectPool<T>` 本身只有空闲 `Mutex<VecDeque<T>>` 与 `Option<usize>` 容量。已借出的对象位于 `PooledRef` 或 `PooledArc` 内，不是可能被另一个调用 pop 的队列成员；握有这些租约的对象数加上池内空闲数用于描述当前状态。`iter()` 只能看到池里现存队列的一端，不能凭它推断仍在计算的搜索列表或排序名次。`PooledRef` 的 `ManuallyDrop<T>` 防止在对象被 move 给队列时执行 Drop，租赁包装自己的 Drop 控制归还还是最终析构。`PooledArc` 额外保留 Arc，可令池在外部句柄存活时继续存在，直到最后一个相关 Arc 引用消失。

从队列借出对象时，项目不携带它未来的搜索参数，调用方提供参数给 modify。每个对象都有仅有一次借用的可变访问，Queue 里元素的顺序与搜索结果优先级完全不是一回事；不能因为刚从前面取出就只有单条路径。池也不识别某个对象曾用于哪次计算。

`PooledRef` 与池一样可用作搜索入口的命名作用域租约，不能脱离这个父对象。对象在队列里仅是储备；用来跟踪查询的另有 best、visited 等字段，它们复用时也是被唯一查拥有者写。池不会按查询 ID 提供索引，只按这个对象的类型及当前任务参数重置，不用知道库里哪条向量被访问。

`SearchScratch<I,Q>` 的 `best:Q` 既存已有候选并决定下一项待访问候选项，池本身不替它选择搜索路径；`visited:HashSet<I>` 记已访问 ID，防止对同一节点重复请求；`id_scratch:Vec<I>` 给同步实现暂存邻接列表，拿到副本后尽量减少邻接列表的锁占用；`beam_nodes:Vec<I>` 给束搜索的每跳节点；`hops`、`cmps` 是两个 u32 计数。对象中部分字段供不同搜索模式使用，所以它们不是所有查询流程都需要填满的全局状态。固定优先队列与可伸缩优先队列影响暂存适配，池化这一路径在复用时会将可伸缩队列换成固定队列。

`TryAsPooled<A>::Error`、`AsPooled<A>::create/modify`、`TryAsPooled<A>::try_create/try_modify` 用 trait 的关联泛型区分不同参数形式。非错误版本调用者的代价是不能用 `try_get_ref` 返回错误；注释的无错误接口不是库保证池内所有操作均无内存申请。`ObjectPool` 存储 T，不要求每个 T 都只有一个新增分配器；复用 T 的外层结构在内部 HashSet 增长、队列扩展等位置仍可以分配或重整。


## 怎么实现的

### 1. 池里的对象和正在借用的对象不能混着数

`len()` 读取 mutex 保护队列的长度。举例：初始三个，借出两个后只余一台可立即 pop，归还其中一个后队列才增长。若队列由于初始值已满或多笔并发先返回而达到容量，将租约丢回时就须判断是否还装得下。运行中的租约占池外位置，池本身可能已有空闲的其他同类型对象；不同调用不会因为池名相同就互相得到同样的状态。刚归还的对象位于尾端，后续 `pop_front` 按队列次序取用。


### 2. 取空以后会创建，池名不承诺固定峰值

`get_or_create` 和它的 try 版本先在锁下弹出一项，若没有就离开锁再调用 T 的创建函数。因而“有池”不阻止池空时新的 `SearchScratch` 被构造。`try_new` 是初始化错误，不是发出一次有固定代价的预订。每次可变访问仍须有各自租约，不能直接把一份正在写入的 visited 集合交给另一位。

### 3. 新增和返还各有清楚的所有权通道

正常取到 T 后，用 `ManuallyDrop::new(item)` 交给 PooledRef 或 PooledArc。返回的包装在 Drop 时先检查是否入池；若入池，`ManuallyDrop::take` 将值移回队列，不再为这一值执行原 T 的析构。若已无空间，则解锁后 `ManuallyDrop::drop` 执行原 T。PooledRef 持有的是对池的借用，PooledArc 则持有拥有池的 Arc。返还的是也许可重配的 T，不是把当前租约继续给另一查询。修改失败也可导致丢弃该对象，此时析构就在原租约结束处发生。

### 4. modify 是业务层面的恢复，而非复制旧对象

`SearchScratch::modify` 先清空 best、visited、id_scratch、beam_nodes，并将 hops 和 cmps 清零，防止前一个查询结果污染新查询。随后设置固定规模的候选优先队列，按请求 L 加冻结点数；可伸缩队列被换为固定模式。注意 `visited` 在已有一次是 `HashSet` 的对象上 `clear()`，通常能复用哈希表存储，不要由这个代码动作断言容量每次必不变。`beam_nodes` 和邻接 ID 缓冲的重用也仅为实现可能，非它们的元素个数一定不变。

### 5. 两类租约解决不同的存活范围

`PooledRef` 保存父池的共享引用，作为对象释放时自动还给同一个池，它的父借用不能脱离本地生命周期。`PooledArc` 保存真正拥有池的 Arc，更高层可在持有池的同时跨异步任务持有租约；这不代表 T 自动是 'static 可任意给无约束的对象，所需类型约束仍在。`PoolOption::NonPooled` 不用池，随后对象直接析构；PoolOption Pooled 仍只给一个租约的 Deref 访问。池提供复用渠道而不等价于完全共享的数据视图，也不意味着会自动设置异步调度优先级。

### 6. `lock()` 的毒化处理不等于把 T 当作无错

池锁只包围队列，不包围执行 modify。`lock` 若收到毒化 MutexGuard，会先 `clear_poison()` 再 `into_inner`；注释信赖 VecDeque 在 panic 过程中保持内部一致，池自身只做不 panic 的短操作。`AsPooled`、`TryAsPooled` 的调用发生在锁外，所以它们可以 panic 或失败而不把队列留在持锁时期。这个安排保住了队列可再用，并不自动保护已经局部修改的 T 的析构是否幂等；正常丢弃与调用者处理仍需各自正确。

### 7. 池满时插到队尾，归还路径要留意析构 panic

两租约 Drop 都在 mutex 锁下观察 `guard.len()` 与上限比较。能放则 `push_back`，不能则释放 guard，让 T 析构时可申请内存或 panic，而不会一边析构一边持队列锁。缺少空间时先释放锁再析构，可避免 T 的实现因申请内存或 panic 时还压着队列锁。T::drop 的 panic 一旦传播，当前租约的清理和上层是否截获失败，要由调用边界决定。

### 8. `SearchScratch` 估算值可影响复用容量

`estimate_node_visited_set_size` 按约一点一乘最大度、图 slack、搜索 L 作上界估计并向上取整，用来向 HashSet 预留空间。`AsPooled::create` 因而先为队列和访问集合给容量，`modify` 只清空和改队列，不重新按本次 L 申请整个暂存对象。它仅是估容量，不能据此保证查询中从无分配或内存不会增长；实际访问可能超估计。调用方传入带 slack 的度数用来预留搜索空间，不是实际返回邻居数。

## 一次操作里数据怎么变

先考虑上限为二、空闲队列有两个的普通路径。查询甲调用 get_ref 后弹出第一项（余一），在锁外清理并在 visited 中写入甲的访问结果；此时查询乙借出第二项，空闲零。甲结束后该对象回到队列，空闲为一；乙来自第二个对象，仍由排他租约占着，空闲队列里已取走的对象不会被别的调用访问。两方归还后最多有空闲二，要视归还期间有没有新借出才能判断。

又例如先有大小容量为二的空闲队列，借出三次，此时将有三种可能位置：第一、第二可能在队列归还后变回空闲对象，第三仍握在正在搜索的调用中，它归还时也许只能先入一个空槽，另一个则被析构。若后来再有任务，可能再用刚回来的结构，这不需要重做每个容器从头分配，但不必保证每次都被复用。

如果不止一项借出，多笔对象的归属只看完成先后，不能假定按开始顺序归还。

若甲在乙未归还时又有一个独立请求丙而池空，则丙实际走 create，队列仍零，直到相关租约返回。若同时还有第三个租约，最后归还时队列已达二，第三项析构。仅依据一次归还看到的新长度判断峰值，会漏掉仍在其它查询中的对象。再取旧对象前，modify 先清空上一查询的 visited、候选和计数，因此不会把上次的节点当作新查询已访问。

第一次借出后队列里少的是被拿走的那些对象，而不是一条全局锁定的状态。若同级有两个任务开始在空闲队列里各取一个，它们可以对两个不同对象分别写 visited 和 best；一个任务不能借出同一个对象给另一个，因为租约的独占使用权随持有者移动。在调用方看来对象在 Dref 里就如同借用，可是实质是借后要按池规则归还，而不是立刻删除。

若新的请求在别人归还前到来且已经空队，它创建的会话对象没有从原队列拿走第三个空对象，因队列里原本只有两个。它释放时若仍有人用，则队列增长一；以后再归还一些便可能超过空闲上限，多余项销毁，原本的算术不是池大小等于所有对象数。把 `visited.clear()` 放到新任务开始前再做，也可避免旧查询的访问标记让新任务跳过本来应看节点。

## 关键取舍

每次新建对象语义直接，省下池管理、锁以及准备旧态的工作；重复查询含多容器，复用对象可省一些构造和容量预留，池空时创建、池满时丢弃，并不是预装无限库存。把锁放在提取和归还的两个窗口，允许搜索本身并行，不用一条队列锁包住每次向量计算。代价是 modify 的契约必须严格：复用比构造更容易保留本应清除的旧状态。池化或验证少分配的实现成本要另通过实际分配记录、失败和并发场景检验，不把这项候选当所有生产查询均无分配承诺。

## 边界与常见误解

- **不是 capacity 就是最大并发数。** 只是队列空闲上限，初始化可取超过它的队列；池空时仍可创建对象，租约在池外;容量把名额留做重用，不给调用者借出许可。
- **不是 `len()` 等同查询、比较或已借数。** 它是当前空闲项目数；对象被租出后长度下降，借出中的结果不因此被释放，visited 也不会共享给另一个查询。只有队列引用列表，不是整个执行中的索引实例。
- **不是返回的 T 就是全新对象。** 复用时保留某些内部容器与可能的旧内容，必须把可见结果重置到符合 create 语义；Try 修改失败和溢出池应丢弃候选，不能留入自己不合规的对象。
- **不是锁保护每次改值。** 只有取出和归还时短期锁队，`modify` 以及搜索工作发生在锁外；租约 DerefMut 独占它拥有的对象。Poison 恢复针对互斥队列，不清理其他字段、不保证锁外业务失败可回退。
- **不是对象池保证全程零申请。** 未命中创建、内部集合扩容、队列操作都可能申请或失败；async 的可存租约也需适当类型与持有年限。`PoolOption` 是为不使用池的调用保留同样访问接口，池化不改变搜索正确性。

## 源码落点

| 位置 | 符号 | 观察点 |
|---|---|---|
| `diskann-utils/src/object_pool.rs` | `ObjectPool`、`get_or_create`、`try_get_or_create`、`lock` | 空闲队、池空创建、锁外修改与 poison |
| `diskann-utils/src/object_pool.rs` | `PooledRef`、`PooledArc`、`Drop`、`PoolOption` | 排他租约、延迟析构与 staged 归还 |
| `diskann-utils/src/object_pool.rs` | `AsPooled`、`TryAsPooled`、`modify`、`try_modify` | 复用必须恢复到新对象语义 |
| `diskann/src/graph/index.rs` | `DiskANNIndex::new`、`search_scratch` | 暂存池创建规模与调用侧借期 |
| `diskann/src/graph/search/scratch.rs` | `SearchScratch`、`AsPooled`、`clear`、`modify`、`estimate_node_visited_set_size` | 哪些字段重置，容量预留仅估计 |

## 参考

- [DiskANN 源码](https://github.com/microsoft/DiskANN)：`diskann-utils` 的对象池、归还析构和共享池测试，`diskann` 搜索租约接入。
- [Rust `Mutex`](https://doc.rust-lang.org/std/sync/struct.Mutex.html)：互斥及毒化状态的语言语义，帮助区分排他锁和池内项目所有权。

## 与主核 / AI 的关系

并行检索需要各自的临时访问集合，下次查询又可能重新用到相似大小的集合。对象池能减少每次从头构造的开销，但不会替向量索引校准搜索深度或让某个被遗漏的节点自动进了候选。推理服务也可遇相似的需求，仍需先清掉前任务带来的状态、保证独立访问，才能复用缓冲。用池空、满载、modify失败和取消时丢弃等情形核对，比只看默认命中的一条路径更能说明它有没有兑现复用。

<figure class="wiki-viz" data-viz="diskann-f87-pool-states" data-kind="collection-state" data-title="空闲对象和借出对象各有归属：池的长度不是总数或并发上限，也不保存搜索分数"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f87-pool-states.html" title="空闲对象和借出对象各有归属：池的长度不是总数或并发上限，也不保存搜索分数" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f87-scratch-nested" data-kind="arch-layers" data-title="租约管 SearchScratch 整体，best、visited、邻接缓冲和beam各自清理再供下一次使用"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f87-scratch-nested.html" title="租约管 SearchScratch 整体，best、visited、邻接缓冲和beam各自清理再供下一次使用" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f87-borrow-return" data-kind="sequence-diagram" data-title="短锁借还：先弹出并释放队列锁，再做modify；搜索期间不一直占用锁"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f87-borrow-return.html" title="短锁借还：先弹出并释放队列锁，再做modify；搜索期间不一直占用锁" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f87-saturation" data-kind="flow-chart" data-title="池满、modify失败和最后的池释放分别处理：租约归还与逐对象析构不混在一起"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f87-saturation.html" title="池满、modify失败和最后的池释放分别处理：租约归还与逐对象析构不混在一起" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>
