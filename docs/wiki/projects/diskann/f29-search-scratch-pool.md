---
project: diskann
feature: search-scratch-pool
title: 搜索暂存区复用：对象池借出、单次搜索独占与清空边界
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/search/scratch.rs
    symbols: [SearchScratch, PriorityQueueConfiguration, GRAPH_SLACK_FACTOR, estimate_node_visited_set_size, SearchScratchParams, AsPooled, modify, clear, new]
  - path: diskann/src/graph/index.rs
    symbols: [DiskANNIndex, search_scratch, search_internal, search, paged_search_with_init_ids]
  - path: diskann-utils/src/object_pool.rs
    symbols: [ObjectPool, PooledRef, get_ref, get_or_create, get, AsPooled]
  - path: diskann/src/graph/search/knn_search.rs
    symbols: [Knn, search]
  - path: diskann/src/graph/search/paged.rs
    symbols: [PagedSearch, scratch]
  - path: diskann/src/graph/glue.rs
    symbols: [SearchAccessor, expand_beam, NotInMut]
---

# 搜索暂存区复用：对象池借出、单次搜索独占与清空边界

## 先讲个场景

某个检索服务每秒要处理数百次小窗口查询。每条查询都会记下起点、候选邻居、访问过的编号，但请求结束后这些记录通常没有保留价值。若每次都在调用栈上创建新容器，释放后下一次还要申请；若让多个线程共用一个搜索对象，前一人的游标和访问标记就会干扰后一人的图遍历。

这里把两件事分开：索引持有对象池，查询用 `search_scratch` 临时借出一个 `SearchScratch`，离开作用域时这个借约才解除。对象池的锁只保护待借队列，不在整轮图搜索里一直加锁；每次查询拿到的是独占的可变借用，而不是同一个草稿的共享引用。理解这条边界，才能读懂“归还后复用内存”与“每轮数据重新起算”为何并不冲突。服务端若同时来了两个 L 不同的请求，两者可以各取一份草稿，各自保持自己的窗口与前沿；池里归还的顺序不决定谁的查询先收敛。下面同时追踪这份借约、内部容器和几次图跳，避免把对象池误看成搜索调度器。

<figure class="wiki-viz" data-viz="diskann-scratch-pool-layers" data-kind="arch-layers" data-title="搜索草稿复用：索引、对象池、暂存容器与搜索内核的职责分层"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-scratch-pool-layers.html" title="交互图" loading="lazy" style="width:100%;min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`SearchScratch` 集中放置一次图搜索的工作容器与计数；`DiskANNIndex` 通过对象池管理其生命周期；`Knn::search` 从池中借出、交给 `search_internal` 使用并以 drop 结束借用。它复用的是可清空的容器，不复用上一查询的访问结论。

## 机制是什么

可复用的对象不是图邻接表，也不是数据向量。`SearchScratch` 中的 `best` 记录窗口，`visited` 记录访问历史，`id_scratch`、`beam_nodes` 在同步展开时作临时编号缓冲区。`clear()` 清这些内容并归零 `hops`、`cmps`。池把已归还的对象投入队列；借出时先取对象，再按新的参数修改。对象池的容量是闲置对象上限，并非并发请求人数上限；没有对象时会创建，不应把它理解为有界线程池。

这个类有同步与异步共享的成员，也有各自专门成员，并不自带查询向量或距离函数。接收查询、计算距离的职责在访问器；`new` 的注释仍提过旧的查询字段，但当前字段列表已经以 `best`、`visited` 开头。草稿并不保存用来隔离所有后端的互斥锁，也不保证对同一 `Knn` 的并发调用各拿不同对象：每次调用的生命周期、同一访问器的共享与独占借用共同决定安全性。

## 数据结构长什么样

以下字段来自当前 `SearchScratch<I, Q = NeighborPriorityQueue<I>>`。类型中的 `Q` 允许换为别的邻居队列，例如多样性搜索另配队列；`best` 的模式取决于创建时参数，普通池化路径要求固定窗口。源码字段排列如下，示意的是归属和逻辑关系，并未给出 Rust 布局的字节偏移。

```rust
// 源码字段名与类型示意，省略约束和私有性
best: Q;
visited: HashSet<I>;
id_scratch: Vec<I>;
beam_nodes: Vec<I>;
hops: u32;
cmps: u32;
```

`HashSet` 来自 hashbrown。`id_scratch` 是邻接表拷贝缓冲，注释说明它属于同步索引，用于把边表内容拷出以缩短持有邻接表锁的时间，并非所有索引都会反复使用；`beam_nodes` 在当前同步内核中用于从最好候选里取出的每 hop 前沿。异步实现同样能使用 `best` 与 `visited`；本页不能由“存在这个字段”直接推出异步路径也做了拷贝。源码还说明 paged 情形下的队列可以是无界的，而 `visited` 与 `best` 要留在 `PagedSearch` 的草稿中。增删类型和容器容量是不同层次的问题。

在外层，`DiskANNIndex` 的三个字段是公开配置、公开数据后端与私有 `scratch_pool: ObjectPool<SearchScratch<DP::InternalId>>`。`ObjectPool` 用 `Mutex<VecDeque<T>>` 存闲置对象，另存 `capacity: Option<usize>`。队列里存的是已经构造好的草稿，不是可随意填写的模板参数；修改发生在对象被取出以后。因此，修改可能是重配队列也可能新建它，却不会悄悄把池里其他人的旧对象改坏。相反，池容量减少并不追溯到已借出者，需要靠借约结束后按当时限额决定接收与否。

`PooledRef` 保存 `ManuallyDrop` 的借出对象与指回池的引用；因为借约引用池，它不会从任意线程飘走，真正的归还发生在它 drop 的时候。搜索接收的是 `&mut SearchScratch`，周围池操作不会把同一对象再借出去，直到该引用用完。这就是并发查询分账的机制，不是给每个容器复制一份全库索引。`visited` 需要检查“是否曾有某个 ID”，`best` 需要“现在谁距离最近且还没有访问”，`beam_nodes` 只需保存下一轮要出的编号，三者的成员相同也不表示可以共用同一个容器。窗口满了可能淘汰条目，历史仍要回答“这个点曾经访问吗”；取出前沿会给窗口打旗标，但不必然把该前沿的邻点全部记住。把它们同时放入一份草稿，算法每次跳转就能从各自语义取值，而不需要重新查询后端整张访问表。

把几个生命周期错开也是结构的一部分。索引通常比查询寿命长，池可以跨索引构建与查询复用；借出对象覆盖单次调用，把清空、重建和归还聚合在这个尺度；局部邻居在 `search_internal` 的一轮内多次清空，直到函数结束才销毁。分页又不一样：`PagedSearch` 持有草稿与访问器，跨 `next_page` 保留 visits，普通池化对象却在每次 `modify` 时 Reset。这解释为什么不能把“回收了容器”理解成“恢复图状态”，也不能假设一个页句柄退出前其任意候选的旧访问记录会被剔除。

<figure class="wiki-viz" data-viz="diskann-scratch-pool-state" data-kind="collection-state" data-title="同一次查询的三个阶段：起点记录、前沿批量展开与最终窗口停留"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-scratch-pool-state.html" title="交互图" loading="lazy" style="width:100%;min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 一、构造索引时先准备对象，而非先跑查询

`DiskANNIndex::new` 取 `thread_hint.map_or(0, |x| x.get())`，用构造期 `l_build`、配置度数、零冻结点组成参数调用 `ObjectPool::new`，初始数量与容量都设为该线程提示数。`thread_hint` 为 `None` 时两者都是零，队列不预备对象也没有闲置上限；为 `Some(n)` 时先造 n 个对象、闲置容量也 n。源码没有把 `thread_hint` 当作并发许可或必须按线程数相等使用，借出与新建不读该值。初始队列显式建 n 个对象，与一般 `ObjectPool::new` 规避 `initial_size > capacity` 的文档分支不同，索引这里采用的参数相等。

### 二、对象池只在短临界区取对象，创建和修改后置

`ObjectPool::get_ref` 调 `get_or_create`，后者先 `self.lock().pop_front()`；临时锁 guard 在 `if let` 作用域结束后销毁，随后才 `modify(args)` 或 `create(args)`。源码以注释强调，不能把 `self.lock().pop_front()` 直接嵌进可能延长 guard 生命周期的条件里。因此归还者、借出者只同步排队动作，一次搜索的队列重配置、哈希集合清洗不会占住池锁。队列取空时创建新对象；`get_or_create` 返回 `T`，不强制闲置数量达到配置容量，也不等待其他借出者释放。

### 三、复用先清空，再统一窗口和访问历史

`AsPooled<&SearchScratchParams>` 的 `modify` 开头调用 `clear`，无论当前队列有没有扩过，都先舍弃上次的有效条目、历史、临时编号、前沿以及统计值。`clear` 把 `best`、`visited`、两个 Vec 清为空内容，并把 `hops`、`cmps` 置零；这里用的是清有效长度，不是让池丢掉所有后端容量。结构不保证清空后集合的底层槽字节逐一为零，调用方依赖的是逻辑上无条目，而不是内存消毒。这与把旧哈希桶简单设为“长度零”仍保留稀疏旧布局是同一类区别，后者可能更昂贵。

### 四、普通固定队列走重配，扩过的队列另建

清完以后，`modify` 看 `self.best.is_resizable()`。如果为假，就用 `reconfigure(param.l_value + param.num_frozen_pts)`；如果为真，直接替换成 `NeighborPriorityQueue::new` 构造的固定队列。扩展模式会留下增长策略与容量；普通搜索借到这样一块时，不能只改 `search_l` 就以为它变回定长修剪。重配置处理可见上限、截去多余可见项与容量，而新建明确回到固定构造。备份的 `id_scratch`、`beam_nodes`仍由本次逻辑调用填用，但 `modify` 没有为本次展开大小做独立的长容量计算。

### 五、借出的参数属于这一次查询

`search_scratch(l, additional)` 驱动这次修改。`l` 是默认窗口，`additional` 由调用方给出，源码注释举过滤起点导致额外占位的例子；参数组成 `l_value`、`max_degree_with_slack()`、`num_frozen_pts`。因此实际队列窗口是 `l + additional`。普通 `Knn::search` 先通过 `accessor.num_starting_points().await?` 数一次起点，再借 `self.l_value.get() + num_start_ids` 大小的草稿。起点会进队列，所以若不额外留出空间，可能压缩实际可见的窗口；这里的加法保留起点占位，不是说 `k` 已经限制在 LM 序列中。

### 六、访问集合由节点数估计预留，而非按 l 线性分配

`AsPooled` 的 `create` 用 `PriorityQueueConfiguration::Fixed(l + frozen)`，传入给 `visited` 的 size hint 是 `estimate_node_visited_set_size(max_degree, l)`。函数采用 `ceil(1.1 * max_degree * GRAPH_SLACK_FACTOR * l)`，`GRAPH_SLACK_FACTOR` 为 `1.3`。源码解释是访点上限约等于跳数上界乘度数，跳数一般与 L 相关，最大度再乘一个余量；`1.1` 标明是参考经验数据调整。它是启动预留成本的一个估计，不是访问算法每轮的强制截止线，也没有减去重复项。大 L 的查询在未命中对象需要新建时，可能先为访问集合要一块比小 L 草稿更大的空间。

### 七、Knn 借约覆盖初始化、搜索与结果处理

`Knn::search` 构造访问器并得到起点数后，用 `let mut scratch` 借草稿，调用 `search_internal`，之后用 `scratch.best.iter()` 作为候选流交给后处理写入外部 `output`。三个动作都在这个绑定完成之前，所以处理结果时并非已经还池后还乱读草稿。后续 `search_internal` 返回，因为同时只以 `&mut` 访问而不是交出去，普通成功流程退出函数便 drop；没有专门的 release 方法，也没有先写外部输出再解除借约造成两个后续线程同时写队列的问题。

### 八、候选队列之外的构造仍可能每轮分配

`search_internal` 开头从 `scratch.visited.is_empty()` 判断新搜索还是分页续搜。若空，`start_point_distances` 回调向 `visited` 插入起点、向 `best` 插入邻居，并加 `cmps`。主循环清 `beam_nodes`，取最多 `beam_width` 个未访问候选；展开后用 `NotInMut` 过滤访问集合，再由回调收集到 `neighbors`。这个 `neighbors` 是函数局部变量，每轮 `clear` 后重用，但它不在 `SearchScratch` 中。`search_internal` 每次调用有自己的局部缓冲；池化的是草稿，并未宣称连所有展开向量和分配都省掉。

### 九、搜索只要有未访问项就继续做一轮

`while scratch.best.has_notvisited_node() && !accessor.terminate_early()` 在取前沿前检查。`closest_notvisited` 既返回候选又把队列中标记置为已访问；若未取满 `beam_width`，仍对当前已收集的前沿调用 `expand_beam`。空前沿时源码直接调用展开，并未加非空判断，是否空转由访问器行为决定。`visited` 在展开前就装当前前沿，所以谓词过滤对同轮前沿与邻点有效；`search_internal` 的回填发生在展开返回之后，回填本身也不再调用谓词。这里是正常预定契约，部分访问器可以批量计算，所以不能把它逐条套成互斥的锁顺序。

### 十、返回统计与页句柄不都走归还

普通 `search_internal` 返回 `InternalSearchStats` 的拷贝，包含 `cmps`、`hops`；外部 `SearchStats::finish(result_count)` 合成结果数量。草稿的统计计数属于内部使用，不能从两个不同预算之间倒推出延迟或准确率。分页走 `paged_search` 经 `paged_search_with_init_ids`，它直接构造可增长队列的 `SearchScratch`，把访问器与草稿装进 `PagedSearch` 后返回，不借索引的 `scratch_pool`。分页 `search_internal` 可被多次调用，`visited` 不空时不重填起点，所以这时复用草稿意味着延续状态，而普通池化路径的 `modify` 却是从空开始。看到相似名字时要区分继续同一搜索和开启下一次搜索。

<figure class="wiki-viz" data-viz="diskann-scratch-pool-sequence" data-kind="sequence-diagram" data-title="从 Knn 借出 SearchScratch，到搜索完成、结果后处理与 drop 归池"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-scratch-pool-sequence.html" title="交互图" loading="lazy" style="width:100%;min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一次操作里数据怎么变

假想索引的普通查询用 L=4、单一起点，下面只给教学用的数值。初始化前池里有一个闲置草稿，里面可能还留着前一查询的候选与标记。`search_scratch(4, 1)` 把它取出，`modify` 清空，固定队列重配到 5；如果这是新建对象，则分配固定队列并给访问集合预留估计空间。例如最大度数 32，则 hint 取 `ceil(1.1 × 32 × 1.3 × 4)` 为 183，这是当前调用传出的估计值，不是未来一组节点访问一定不超过 183 的保证。起点编号 9 的距离为 0.8，起点候选入窗口，访问集合出现 9，比较次数记 1。新对象初始没有有效条目，复用的旧草稿此时也应已经回到没有历史的状态。两者的来源不同，调用搜索内核时看到的前提相同。

第一步拿 9 作前沿，9 已标访问；展开只把尚未见的邻点送进局部 `neighbors`。假设返回 2 的距离 0.3、5 的距离 0.6、8 的距离 1.7，窗口前有起点 0.8，因此 2、5 插到 9 前面；固定容量 5 尚未满，三条均保留，比较数加 3。此时队列中的访问旗标只把 9 设为真，其他三条尚未被取出。下一轮按当前游标找最近的未访问点，若先取 2，再取其后未被标访的 5，前沿里就会出现 2、5；不是按编号猜测顺序，而是按排好的距离与旗标选择。

取完两条，队列中相应条目的标记也变为真。再一次展开 `beam_nodes` 前清空该编号缓冲，真发现同轮两个前沿共指向一个新点，`NotInMut` 对 `visited` 的第一次插入允许通过，后一次同编号被挡下；再检查窗口满与不够满的分支，若满且新结果距离更差就淘汰，不会因为队列复用恢复上一轮长度。搜索返回错误时也会离开普通 `Knn` 的借用作用域而 drop，下一次普通 `modify` 仍从清空开始，不假定 `visited` 一定处于正常完整状态。结果交给决定 k 的后处理，不受池保留状态的干扰。

## 关键取舍

把“每次分配”摊成实时占用加上闲置缓存，换取可预测的尾延迟与干净接口。代价是内存峰值不只看一份草稿，池内还能有闲置对象，且不同 L 的借出者若并行，无法共享同一份可变列表。源码用容量限制闲置量避免一直留对象，但没有另行截停已经带有大集合的闲置对象，也没有保证每次搜索都不创建新的 buffer。队列、访问集合、局部邻居各可增长，因而“池里对象机制免费”或“线程提示决定并发”都不准确。

独占可变借用避免查询间数据竞争，复用时又必须让对象“像新的一样”。`modify` 的 clear、固定队列修正就是明确的重初始化协议；任何漏掉清理的访问历史都可能阻断本次图搜索，而漏掉对可扩队列的纠正则影响可见窗口。普通查询在作用域内借用，依赖 Rust 的 drop 归还；分页是保留持久状态的独立路径。比较迁移成本时，不能把两者的生命周期混成一个池借约。对象池省的是容器外框与部分尚未释放的后备空间，不等于所有临时数据结构都固定驻留。若请求经常带额外起点或 hashbrown 的负载变化，访问集合可能在一轮中扩容，随后成为池内对象的一部分；这不改变丢弃闲置对象的意义。

## 边界与常见误解

- **清单把 `search_scratch` 写成 `pub(crate)`，`Knn::search` 的 `let mut scratch` 绑定一直存活到后处理结束，所以不能把结果处理描述成“先还池、再读取队列”。**
- **池不管理整张图的寿命。** 索引的 `scratch_pool` 只交付可复用的草稿；普通 `Knn::search` 借出、处理后退出作用域才能归池。图遍历实际对草稿使用 `&mut`，而 `PooledRef` 独占归池；一个普通调用结束后，另一个线程可以重新借出同一对象，或者超过容量时对象被直接丢弃。
- **清零不等于零化。** `clear` 只是让三组主要内容逻辑为空，`Vec`、`HashSet`、优先队列的后备容量可保留。归还也不是销毁；达到池容量上限才不将多出的对象存档。访问集合是否重新分配取决于集合本次的操作和容量，并非总能靠 `size_hint` 断定。
- **图搜索不常持池锁。** `get_or_create` 出锁后才修改；一个查询持有的 `PooledRef` 独占自身对象，不锁整张图或整个索引。若还担心访问器及图写入的同读同写，需要分别看 provider 与访问器契约。
- **可扩与普通缓存不是一个重配过程。** 池借出可扩草稿时会替换为固定队列；分页则另走 `SearchScratch::new(Resizable, …)` 并留在句柄里，多次搜索 `visited` 不空就不重新投放起点。

## 源码落点

- [搜索草稿、统计与专用容器](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/scratch.rs#L15-L63)：类型持有 `best`、`visited` 与同步专用编号 Buffer。
- [对象池借用和归还、锁外初始化](https://github.com/microsoft/DiskANN/blob/main/diskann-utils/src/object_pool.rs#L118-L228)：`get_ref` 委派 `get_or_create`，借出后以 `PooledRef` 承载。
- [参数驱动的清空与重配置](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/scratch.rs#L130-L208)：探索池初始化、同步重置和访问估计。
- [索引借出与搜索内核](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/index.rs#L149-L189)：查看构造、参数和借用；[主循环](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/index.rs#L1930-L1996) 展示回填位置与局部邻居。
- [Knn 的真实借约范围](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/knn_search.rs#L169-L191) 与 [分页草稿构造](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/index.rs#L2093-L2151)：对照短期借出与句柄内保留。

## 参考

- [DiskANN 仓库](https://github.com/microsoft/DiskANN) 与 [SearchScratch 文档](https://docs.rs/diskann/latest/diskann/graph/search/struct.SearchScratch.html)：Rust workspace 中草稿与索引的接口说明；本页按当前检出而非旧 C++ 版本解读。
- [ObjectPool 文档](https://docs.rs/diskann-utils/latest/diskann_utils/object_pool/struct.ObjectPool.html)：初始化、闲置容量和语义等价重配的约定；文内数值示例是手算教学，不是运行基准。

## 与主核 / AI 的关系

数据库内核也有查询工作缓冲区，但复用必须同时证明清理掉的可变状态不影响事务可见性和后续结果。这里的启发是：将“短池锁、独占借用、逻辑清空、分页续用”分开建模，而不是用一个全局可变数组承接所有查询。AI 检索助手一般把单次问句候选与跨页游标分别管理；同一草稿借给构建搜索时不代表插入数据也被缓存。若为范围、多样性等改造窗口，应改动相应对象的配置与容器，不应把对象池看成让搜索语义自动相同的一层。
