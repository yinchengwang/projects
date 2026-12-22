---
project: diskann
feature: priority-queue-bounded-insertion
title: 邻居优先队列：定长修剪、分离存储与可增长的插入路径
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/neighbor/queue.rs
    symbols: [NeighborPriorityQueue, NeighborQueue, NeighborPriorityQueueIdType, BestCandidatesIterator, insert, get_lower_bound, closest_notvisited, reconfigure, reserve, is_full]
  - path: diskann/src/neighbor/mod.rs
    symbols: [Neighbor, id, distance]
  - path: diskann/src/graph/search/scratch.rs
    symbols: [SearchScratch, PriorityQueueConfiguration]
  - path: diskann/src/graph/index.rs
    symbols: [DiskANNIndex, search_internal]
---

# 邻居优先队列：定长修剪、分离存储与可增长的插入路径

## 先讲个场景

图搜索每访问一个邻点，都会收到编号和距离。调用方最后可能只要几条，但算法在途中还要记住有希望的点、区分已经展开与尚未展开的点。`NeighborPriorityQueue` 把这些职责放在一个队列里：条目按距离排序，另有布尔标识记录是否访问；普通搜索窗口满后不再增加有效项，而是淘汰最不必要的那个。它并不是查找最远点、删除后向上调整堆的二叉堆，而是两份有序的向量存储。

示意图要看清三个数：队列当前有几项、预留能装几项、搜索究竟允许选中到第几项。一个满队列发生插入，源码会先从有效区移除尾部，再放入新条目，因此容量不增加。两列 Vec 各自移动并不意味着图上有两个坐标系统：同一下标的一对值才是一项邻居。接下来先分清结构，再读实际插入；最后解释为什么选择已经访问的候选不等于重新计算它们的距离。

<figure class="wiki-viz" data-viz="diskann-priority-bounded-layout" data-kind="struct-layout" data-title="定长邻居优先队列：成对的独立向量、共享下标和选择游标"></figure>

## 一句话职责

在 `NeighborQueue` 的统一操作中，`NeighborPriorityQueue` 存最多一个有序邻域窗口，提供插入、最低未访问项取出、启发式排序与候选访问；内部区的标记服务于选择。常见 `Knn` 用固定队列，分页搜索等路径可用可增长配置。优先队列是搜索草稿的一部分，不是磁盘上的持久图表。

## 机制是什么

队列以一条简单的排序前提工作：有效项以距离从小到大排列，`closest_notvisited` 取最前面的尚未标记项，并把下标游标推进到下一个未标记点。已访问项留在位置上，未删除，因此选择下一个不会重新做排序或从头扫描已访问前项。插入则找新项的较低边界、可能去掉旧尾项、插到该位，并只在该位置早于游标时向前推游标。坐标变化会影响原先下标的意义，所以新项的插入位置很重要：应当把它放回正确候选位置，而不是另用一个“淘汰最远点”的独立操作。

普通 `Knn` 的 `PriorityQueueConfiguration::Fixed` 用 capacity 限制长度；`Resizable` 则在同一结构中避开固定裁剪，满时先扩大容量。定长与可拓的区别不是另一套图算法，而是 `auto_resizable` 和相应的插入分支。`search_param_l` 单独提供可见候选的上限；`reconfigure` 可改变它。因此不能把所有队列方法的遍历长度、可分配空间和搜索扫描终点当作同一个 count。

## 数据结构长什么样

`NeighborPriorityQueue<I>` 保存 `size`、`capacity`、`cursor`、`id_visiteds: Vec<(I, bool)>`、`distances: Vec<f32>`、`auto_resizable` 和 `search_param_l`。`I` 受 `NeighborPriorityQueueIdType` 约束，可以判等、拷贝、发送等；邻居不是单个 `Vec<Neighbor<I>>`，而是两个平行数组，注释明确说明这个布局是为了 SIMD 扫描距离。一个槽位的编号、布尔标志和距离分存，这里不猜测 Rust 字段二进制偏移；平台与 ABI 需要另行确认。

现有有效区间为 `0..size`；后备空间可能更大。读取下标须在 `size` 以内，`get_unchecked` 只可由调用者按此前提使用，`get` 才负责显式下标断言。查看访问状态和写状态各有 `set_visited` 与 `get_visited`。`auto_resizable` 指示满了是否增容；`search_param_l` 是选择范围上界。`clear` 会把两份 Vec 的有效内容清空，但保留原先容量、模式和搜索参数，不能把复用草稿的清理理解为释放全部内存。

```rust
// 结构声明（字段和布局意义，不是可编译的完整程序）
id_visiteds: Vec<(I,bool)>; distances: Vec<f32>;
size: usize; capacity: usize; cursor: usize; auto_resizable: bool; search_param_l: usize;
```

这两段内容必须一起读：编号、访问标记和距离是同一逻辑项的对应列；排序位置、有效区间和标志都能在存储里找到。`Neighbor` 只作为调用方创建、传递和读取距离的载体，队列内部并不用单个 `Neighbor` 数组存放全部窗口。`Vec` 本身可能保留尾部空槽，其报告的后备内存容量不是队列的 `capacity`；只有前 `size` 对值是可拿来判相等、排序和打标记的有效内容。

`NeighborQueue` 抽象还定义了 `get`、`size`、`capacity`、`search_l`、`clear`、`iter` 等操作。近邻特化的 `BestCandidatesIterator` 保存队列的共享引用与自己的遍历进度，不改变队列的访问标记；返回项的序列长度依赖 `search_param_l` 取小后的数值。这里命名为优先队列，是因为吐出候选的次序遵从距离；它并不使用二叉堆的父子下标约定，也不把“最差位置”作为独立静态字段。看上去相近的总容量、扫描距离和结果个数，在图里分别归到不同字段。

标记位的归宿也影响结构理解。字节或一位布尔如何实际打包由 Rust 编译器决定，图中的两个布尔值不是给实现硬加在任意内存地址上的结论。有效区间内每对值应能独立从两列重组为一个邻居，不能把第二列当作缓存副本另行排序。其余槽位没有有效语义，不能在结构图里直接推测它们的实际内存值。以上是逻辑存储的关系；若要判断 SIMD 可能怎样读取、读取窗口外的值会不会发生，还需另查扫描函数对有效边界的处理。观看结构图时，应当把同一列中互相重合的索引、标志和距离区分开，不把某个教学示意当作已经测定的字段偏移。

<figure class="wiki-viz" data-viz="diskann-priority-bounded-diff" data-kind="state-diff" data-title="固定窗口插新候选：淘汰最差项，按位置平移两份独立数组"></figure>

## 怎么实现的

### 一、两态构造决定的是策略，不只是初始长度

`NeighborPriorityQueue::new(search_param_l)` 同时设置 `capacity` 与 `search_param_l`，初始 `size=cursor=0`，`auto_resizable=false`，两份 Vec 用这个值 reserve。`auto_resizable_with_search_param_l` 的初值相同，但自动增长标志为真；`SearchScratch::new` 按 `Fixed` 与 `Resizable` 构造相应队列。随后配置改变时，`is_resizable` 与 `is_full` 以模式为条件，不能只看容量是否已填满就推出后续全部插入的行为。

### 二、两条几乎相同的插入路径先分叉

`insert` 接收 `Neighbor<I>`。它先跳过 NaN 距离：该值无法给有序位置提供可靠关系，仓库选择忽略它；源码不把这张 NaN 条目当作远端或近端。之后在调试构建下运行 `dbgassert_unique_insert`，核查编号是否已在队；发布构建的该断言成为空操作。这个约束是调用契约，不能把它描述成在每次普通插入中都验证了全部 ID 并自动去重。

### 三、满窗且新项更差时在查位前直接返回

固定模式下，只有 `size == capacity` 且尾项的 distance 小于新距离时，才直接返回。相等不会命中这个 `<` 条件。只有通过这个判断才继续，函数本身没有提供“新条目永远更近”的前置保证。可扩模式在 `size == capacity` 时调用 `reserve(1.max(capacity >> 1))`，两列后备存储追加空间并将逻辑容量增加这个额外数。例如容量为 8 时增加 4，容量为 9 时增加 4；容量为零增加 1。容量是逻辑字段，Vec 的物理分配容量仍由分配器决定，代码不保证二者的实际内存分配量逐位相同。

### 四、较低边界找的是插入位置，不是淘汰位置

`get_lower_bound` 的结果存入 `insert_idx`，具体是首个距离大于等于新距离的索引，没有发现时返回 `size`。因此同距项的位置比较明确：已有 1.2 和 1.5，插入 1.2 会在原来的 1.2 之前，后续相等插入也可以继续在该处之前，并没有强制按编号打破平局。较小距离通常靠前，在固定满窗时会替换尾项；这不等价于“查找最大距离的索引”。优化后的扫描与插入必须保持这种次序。

### 五、低边界走 SIMD，其他架构走线性扫描

在 x86_64 构建里，`get_lower_bound` 使用 `diskann_wide::alias!` 设定的向量别名和八路浮点比较。每轮先检查十六项，分两批各八项；看每批首个不小于目标的下标，按先后返回。剩余八项再比较一轮；余数通过 `load_simd_first` 扫描。其他架构的实现以原序遍历 `distances`，找第一个 `>= target`。两个入口遵守相同逻辑，却没有声称 SIMD 对所有微架构、每项长度都绝对提速。它只按距离找位，不是按 ID 排序。

### 六、截尾与两份向量插入的先后次序

如果此刻 `size == capacity`，普通插入先分别 `truncate(size-1)` 两份数组并减 `size`。因此固定队列满仓时先丢掉旧有效区最后一项，再做插入。插入下标和新距离是在截短之前由原有效区取得的，截短后插入同一对位置。对插入位置靠前的项，原下标等于或多于该位置的旧项会相应右移；原来已访问的布尔标记随对子一起移动。对尾部插入则是旧尾已去，新项占用末尾，不代表只换距离不改编号。

### 七、访问标记与新游标只回退，不乱重置

两个 Vec 分别插入新邻居及距离，令 `size += 1`，新 id 对的访问标志为 `false`。更新 `cursor` 的规则是只在 `insert_idx < cursor` 时令它等于该位置。于是插入更靠后的项不用回退；插到游标前，它可能成为下个未访问候选。固定模式还有满窗跳过分支，这时 `cursor` 也不必改变。因此“每次插入让游标归零”“新候选一律在队末”或“淘汰最差项就回去重新算最近的选中点”都不是本实现。

### 八、取出已访问点与移除条目是两个过程

`has_notvisited_node` 只检查 `cursor < search_param_l.min(size)`。`closest_notvisited` 在这个条件为真时，读取 `cursor` 指向的项，调用 `set_visited(current, true)`，再递增并跨过已标记项，最后返回取出项的编号和距离。它不删除该项，也不改变 `size` 或距离排列。索引记录候选时虽然会收到从队列返回的副本，之后从队列重新选时仍然根据标记跳过；其他搜索层访问历史与布尔标志发生在不同位置。

<figure class="wiki-viz" data-viz="diskann-priority-bounded-flow" data-kind="flow-chart" data-title="定长队列满与未满、可扩与不可扩、新距离上下界：从一个入口沿不同分支走"></figure>

### 九、可见窗口、重配置与清空各管一件事

不带外参的 `iter()` 返回 `BestCandidatesIterator`，长度取 `search_param_l.min(self.size)`，从真实下标 0 顺序读取邻居；它不按游标跳过已访问项。`drain_best(count)` 相反会从前面真正抽走 `count.min(size)` 对条目，重设游标为 0；泛型 `NeighborQueue` 接口没有把这一额外操作暴露为统一必需能力。`reconfigure(search_param_l)` 设置新的搜索参数，若它小于当前长度则两份 Vec `truncate`、缩 `size` 并约束游标；若大于容量则先 reserve 所需的额外量，最终重置逻辑 `capacity`。普通复用草稿还以 `clear` 返回空队列。

### 十、删除、访问字段与使用前提共同影响游标

`remove` 对收到的目标邻居找低边界，并检查该端项的编号匹配；只是位置同距但没有匹配编号不删。命中后两份向量同时移除，`size` 减一，游标只在 `index < cursor && cursor > 0` 时减一。`retain` 的紧凑过滤仅由实验多样性功能条件编译启用，会重置保留项的访问状态并把游标设为 0；`truncate` 也清游标。它们说明压缩会让下标意义改变，和普通找到最佳未访问点不同。正常搜索常由索引自持历史保证不再次插已访问编号；不能把重复条目测试或上述模式外的事例默认为所有任务自动启用。

### 十一、为什么搜索能把整个窗口交给这个队列

索引的 `search_internal` 在选定点后调用 `closest_notvisited`，多路批次仍从同一个队列取不同编号，再由展开结果回填。这样固定的保留、未访问选择与图访问互不替代：队列可以只占一个很小的空间，后端却应该用历史过滤与批内过滤降低重复项。`SearchScratch` 通过 `PriorityQueueConfiguration` 保留这些选择；要改增长模式，源码入口是队列构造或配置，不能只改一个本地长度变量。图中交错的字段和分支，让你可以从手算一小段队列反推搜索为什么有时没有新的前沿，以及何时需要增长或另作重配置。

## 一次操作里数据怎么变

先看填充阶段。设 `L=5`，依次插入 [3, 0.6]、[7, 0.8]、[5, 0.85]、[9, 1.2]、[2, 1.8] 这五个配对。它们的距离按给定次序本来就递增，所以两份主数组依次保存 `(id@3, 已访问)` 等配对与各浮点距离，没有发生组内重排。开始时容量和当前数都是零；插入结束之后，有效数量是五，八位值全为假，游标仍为零。`closest_notvisited` 取出 id@3 后只把旗标改真，前移游标到 1；再取 id@7 后游标到 2；若游标前已存在访问标记或有插到范围内的条目，它会跨过已标记项或从较低位置找新未访问者。

如果本阶段还没收满五条时插入的是 [8, 0.55]，有未满空槽，追加并按排序形成 [0.55, 0.6, 0.8, 0.85, 1.2]，共五项。它的插入位置 0 早于当时游标，因此游标等于 0，旧已访问状态随原对子移到后继下标。接着如果这个已满窗口接受的是 [4, 0.7]，尾部 1.2 的项先移出，新项插在 0.6 和现在的 0.8 之间，右端旧条目左移。若接收的是 [6, 1.3]，固定模式在满且 1.2 < 1.3 为真时直接返回，两个向量、`size`、`cursor` 和旗标都没有变化。若在空队列插入 1.3，不会读取尾项，因为前面还有 `size == capacity` 这个保护条件。相同距离在满窗中可能进入，严格更大的距离则不会，这个差别与代码前一项的严格比较一致。

如果队列采用可扩模式，容量 5 时再接收一项，新容量由原逻辑容量加 `1.max(capacity >> 1)` 决定，5 增长为 7。源码向两条 Vec reserve 这个额外值，随后容量只加这个数值，不求从物理分配增量直接推导。它的 `size` 也继续提高，固定模式的“插入最多保留五项”不适用于这种条目累积。选择时仍尊重可见候选的 search parameter；当修改它而截尾时，队列同时缩短两条 Vec 并缩小 `size`，由重配逻辑完成，不是普通插入的可扩分支。

## 关键取舍

把编号/访问标记与距离分在同下标的两份存储里，便于在 x86 上进行连续浮点比较，也方便同时移动对应项。代价是更新必须保持两边同长、同序和有效前缀一致，修改一处就要核算另一处，不是共享对象的单一容器。普通固定窗口的优越性来自已填满后的提前比较与固定长度；在前端插入时替换尾项仍需移动列中它后面的项，不能把“不扩容”说成“每次操作常数时间”。越靠前插入，移位的项越可能多。

插入使用的比较不按编号来稳定排序，并同一个较低边界值是这套实现的有意定义。窗口保留什么与何时访问资源的目标是近邻搜索，不是多键字典；所以不能以编号来预测某一距离相等条目一定先被选择。需要严格全序时应查看调用方是否另有约束或已用不同策略，不能默默假定队列能提供。`reconfigure` 和可扩插入给长等待或复用带来了不同尺度的空间；每轮 reserve 增量的物理分配也是成本来源，不能只从 `size` 判断。

## 边界与常见误解

- **固定容量不是自动分配完就清空。** 两个 Vec 可以实际分配大于 `size` 的内存，有效项仍按当前数量存取。满窗比较只对有效尾项，空队列不读最后下标；需要看 `size == capacity` 的判断与后续分支，不是把它们强加成一个总有界且永不改变的对象。容量和内存分配器上报值也不应混为一谈。
- **有效项不删旧访问点。** `closest_notvisited` 设一个布尔位再让游标前进，不抽走条目，所以 `iter`、可见 `BestCandidatesIterator` 仍可从 0 开始列出；`clear` 和 `drain_best` 则有更广的清理效果。看到旧点已被访问但还在数组，不等于搜索没维护状态；反而正是其位置和旗标共同决定跳过。
- **重复 ID 与 NaN 不是自动兼容的位置。** 普通插入跳过 NaN，调试构建有检查重复编号的断言，但公开契约将重复插入视为未定义行为，不在生产路径替你查找完整唯一性。`remove` 同时看编号且会检查边界；`retain` 清理时候只是实验功能模式。主要搜索靠访问器谓词、邻域收集断言和草稿历史保证去重，不能把队列这些额外操作当作绕过契约的理由。

## 源码落点

- [NeighborPriorityQueue 结构及两种构造，27–120 行](https://github.com/microsoft/DiskANN/blob/main/diskann/src/neighbor/queue.rs#L27-L120)：抽象接口、类型约束、双数组、有效区间，以及固定与增长配置的起态。
- [插入、截短与较低边界，131–298 行](https://github.com/microsoft/DiskANN/blob/main/diskann/src/neighbor/queue.rs#L131-L298)：`get_lower_bound` 的 SIMD 与标量两条实现都应按同一语义读，不与图查询的距离计算混淆。
- [取未访问项、重配与保留条件，315–384 行](https://github.com/microsoft/DiskANN/blob/main/diskann/src/neighbor/queue.rs#L315-L384)：游标、有效范围、reconfigure 与动态 reserve 的边界。
- [搜索如何调用队列，1957–1989 行](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/index.rs#L1957-L1989)：`DiskANNIndex` 的批次选择及回填，呼应 `NeighborQueue` 的操作抽象。

## 参考

- [DiskANN 仓库](https://github.com/microsoft/DiskANN)：Rust workspace 中的 `diskann` crate，优先队列实现归属 `neighbor` 模块；本页不引用旧 C++ 的同名结构。
- [NeighborPriorityQueue 文档](https://docs.rs/diskann/latest/diskann/neighbor/struct.NeighborPriorityQueue.html)：用于对照公开方法，判断容量、候选可见范围和可增长模式的各自含义。本页的各案例是手算教学，并非性能基准或库内全部运行结果。

## 与主核 / AI 的关系

从数据库内核借鉴的是接口边界：查询时持有局部草稿，复用已申请的缓存；候选与图本体分开，重新裁剪是候选策略，不是数据被删除。内存估算时常忽略临时叶数组，这里双 Vec 与每个邻居的标志变得更实际，同时 `set_visited` 与 `cursor` 的更新说明了为何重复访问与失效下标是难题。对向量检索生成应用则要把排名结果、是否访问和是否还有更远邻域分开，不能把同一个列表的所有字段当成相同语义。可扩模式适合多轮累积的场景，但若仍只保留普通固定长度窗口，多召回、过滤和额外并行度都需要分别命名与验证。
