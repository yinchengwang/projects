---
project: faiss
feature: topk-heap
title: 有序堆维护 TopK 最近邻结果
page_type: feature
schema_version: 2
refs:
  - path: faiss/utils/Heap.h
    symbols: [heap_heapify, heap_replace_top, heap_reorder, heap_addn, HeapArray, float_maxheap_array_t, heap_pop, heap_push]
  - path: faiss/utils/ordered_key_value.h
    symbols: [CMax, CMin, cmp2, neutral, is_max]
  - path: faiss/utils/Heap.cpp
    symbols: [HeapArray, addn, reorder, merge_knn_results, reorder_2_heaps]
  - path: faiss/utils/distances.cpp
    symbols: [knn_L2sqr, knn_db_parallel_impl, distance_compute_min_k_reservoir, knn_inner_product]
  - path: faiss/impl/ResultHandler.h
    symbols: [HeapResultHandler, HeapBlockResultHandler, dispatch_knn_ResultHandler, Top1BlockResultHandler, Top2BlockResultHandler, ReservoirBlockResultHandler]
  - path: faiss/impl/AuxIndexStructures.h
    symbols: [RangeSearchResult, RangeSearchPartialResult, RangeQueryResult]
---

# 有序堆维护 TopK 最近邻结果

## 先讲个场景

你有 100 万条向量，每次查询只要最近的 10 个。最直觉的做法是算完 100 万个距离，然后整体排序，取前 10 个。这条路径能跑，但它有个说不过去的地方：你为了得到 10 个答案，排了 100 万个元素的序，而排在后面的 999,990 个你根本不会看。排序做的是 O(n log n) 的工作，其中绝大部分比较发生在「注定不会被返回的元素之间」——这些比较对结果没有贡献。

faiss 的做法是把这件事翻过来：不排全库，只在内存里留一个大小恰好为 k 的小堆，堆里始终装「目前看到的、最好的 k 个」。每来一个新向量，先拿它的距离跟堆顶比一次——如果堆顶比它还好，这一条连堆都不用进，直接丢掉；如果它比堆顶好，才把堆顶换掉并往下拉一拉。扫完 100 万条，堆里就是全局最近的 10 个，最后把堆整理成有序数组返回。整个过程里，绝大多数向量只做了一次比较（算距离是另一回事，那一步省不掉），真正触发堆调整的只有那些刷新过准入门槛的少数。

这里有个必须一开始就说清的反直觉点：**对 L2 距离，faiss 用的是大顶堆，堆顶是「当前最差的那个」**。原因很实际——要踢的正是最差的那个，把它放在堆顶，替换就是 O(1) 定位加一次向下调整。换成小顶堆，堆顶是最好的，每次要踢最差就得先找到它，代价更高。这一页讲的就是这个小堆怎么建、怎么比、怎么替换、怎么在多线程下合并，以及 k=1、k=2、k 很大这些边界它为什么另开了一条路。

## 一句话职责

有序堆机制把「从 n 个候选里取最好的 k 个」变成「维护一个大小 k 的堆 + 一次跟堆顶的比较」：`heap_heapify` 用中性值填满 k 个槽位，`C::cmp(threshold, x)` 决定新候选是否准入，`heap_replace_top` 替换堆顶并向下 sift，`heap_reorder` 收尾把二叉堆整理成有序数组并数出真实结果数；同一套模板用 `CMax`（L2）与 `CMin`（内积）覆盖两种排序方向，用 `HeapArray` 把 nq 个查询的堆摊平到一块连续内存上并行处理。

## 机制是什么

### 排序方向被压缩进一个比较器对象

faiss 没有为 L2 和内积各写一套堆，而是把「什么叫更好」交给一个模板参数 `C`。`ordered_key_value.h` 里定义了 `CMax` 与 `CMin` 两个结构体，各自提供 `cmp`、`cmp2`、`neutral`、`is_max` 四个静态成员。`CMax::cmp(a, b)` 返回 `a > b`，`CMin::cmp(a, b)` 返回 `a < b`；头文件顶部的注释把准入规则写成一句话：一个新值 x 被保留，当且仅当 `C::cmp(threshold, x)` 为真。

套到距离上：L2 距离越小越好，用 `CMax`，threshold 是当前堆里最大的距离（最差的），新距离比它还小即 `threshold > x` 成立，准入；内积越大越好，用 `CMin`，threshold 是当前最小的内积（最差的），新内积比它还大即 `threshold < x` 成立，准入。**两个堆的堆顶都是「当前最差」**，差别只是「最差」在数值上是最大还是最小。

`neutral()` 是中性值：对 `CMax` 是 `std::numeric_limits<T>::max()`，对 `CMin` 是 `lowest()`。它的作用是给还没被真实候选占据的槽位一个「永远不会被任何真实候选超过」的哨兵——L2 空槽是正无穷大，任何有限距离都比它好；内积空槽是负无穷大，任何有限内积都比它好。`is_max` 这个布尔则让上层（比如距离计算的分派）在编译期判断当前是哪种方向。

### `cmp2` 用 id 打破平局

`cmp` 只看距离，距离相等时谁进谁留没规定；`cmp2` 多看一对参数：`CMax::cmp2(a1, b1, a2, b2)` 是 `(a1 > b1) || ((a1 == b1) && (a2 > b2))`，`CMin` 同理但符号反向。堆的 sift 过程统一用 `cmp2`，第二个参数传的是向量 id。这意味着距离完全相同的两个候选，谁被踢由 id 大小决定，且 L2 与内积方向相反（一个保留大 id，一个保留小 id）。这不是为了结果质量——距离相等本来谁都行——而是为了让算法在多线程、不同块切分下得到**确定且一致**的结果：两个线程各自算一半，合并时用同一套比较，不会因为遍历顺序不同产生不同答案。

### 一个堆就是两个平行数组，没有对象

`Heap.h` 开头就声明「There is no specific object for a heap」：单堆操作全是内联函数，堆由 `bh_val`（距离数组）和 `bh_ids`（id 数组）两段平行内存表示，长度 k。之所以不用类，注释写得很直白——堆通常很小，对象开销比算法本身还贵。数组下标用了一个小技巧：`heap_pop`、`heap_push`、`heap_replace_top` 进来第一件事是 `bh_val--; bh_ids--;`，把 0-based 的外部视图换成 1-based 的内部视图，于是父节点是 `i >> 1`、子节点是 `i << 1` 与 `i << 1 | 1`，省掉每次的加减换算。

`HeapArray` 是把「nq 个查询各一个堆」摊平的结构：字段只有 `nh`（堆数）、`k`（每堆容量）、`ids`（nh*k）、`val`（nh*k）四个，`get_val(key)` 就是 `val + key * k`。`float_maxheap_array_t` 与 `float_minheap_array_t` 分别是 `HeapArray<CMax<float, int64_t>>` 和 `HeapArray<CMin<float, int64_t>>` 的 typedef，前者用于 L2、后者用于内积。它的 `heapify`、`addn`、`reorder`、`per_line_extrema` 全在 `Heap.cpp` 里显式实例化，并且每个都带 `#pragma omp parallel for`——批量查询时堆与堆之间完全独立，天然可并行。

### 三板斧：建堆、替换、整理

一次 Top-K 搜索对堆的全部操作只有三步。`heap_heapify` 把前 k0 个已有元素逐个 `heap_push`，剩下的 k-k0 个槽位填 `neutral()` 与 id `-1`；`heap_addn` 或手写的循环里用 `C::cmp(bh_val[0], x)` 判断准入，命中就 `heap_replace_top`；最后 `heap_reorder` 反复把堆顶搬到数组尾部，得到从好到差的完整有序序列，并返回真实结果数 `nel`（数的是 id 不等于 -1 的槽位）。三步之间不再有任何数据结构需要维护——堆的不变式只有一条：`bh_val[0]` 永远是当前最差。

<figure class="wiki-viz" data-viz="faiss-topk-heap-state" data-kind="collection-state" data-title="k=4 的有序堆此刻装了什么：堆顶是最差但仍在候选内的那一个"></figure>

## 数据结构长什么样

### 比较器：四个静态成员构成的策略类型

`ordered_key_value.h` 里的 `CMax` 与 `CMin` 都没有数据成员，只提供四个静态接口。`T` 是键类型（距离，`float`），`TI` 是值类型（向量 id，`int64_t`）。`cmp(T a, T b)` 回答「a 是否比 b 更好」——`CMax` 返回 `a > b`，`CMin` 返回 `a < b`；`cmp2(T a1, T b1, TI a2, TI b2)` 在键相等时再用 id 打破平局；`neutral()` 返回空槽哨兵；`is_max` 是个编译期布尔，供上层判断方向。此外 `Crev` 指向相反的比较器，`nextafter` 给出一个方向上紧邻的下一个可表示值。这一层没有对象、没有虚调用，全部在编译期定型。

把「方向」做成类型而不是参数，好处是热循环里没有分支：编译器看到 `C = CMax` 就把 `a > b` 直接内联成一条比较指令。代价是每条实例化路径都要单独编译一遍——这也是为什么 `Heap.cpp` 末尾有一长串显式实例化。

### 单堆：两条平行数组，0-based 对外、1-based 对内

堆的物理表示只是 `bh_val`（长度 k 的距离数组）与 `bh_ids`（同长度的 id 数组）。没有 `size` 字段——容量 k 由调用方传入，有效元素数不显式记录，靠 id `-1` 标记空位。三个基本操作 `heap_pop`、`heap_push`、`heap_replace_top` 进函数第一件事是 `bh_val--; bh_ids--;`，把外部 0-based 的下标视图切成内部 1-based，于是父子关系是 `i >> 1`、`i << 1`、`i << 1 | 1`，省掉每层的偏移修正。

这个表示法把内存压到最小：一个 k=10 的堆只有 10 个 float 加 10 个 int64_t，共 120 字节，可以整个放进 L1 缓存。堆操作 O(log k) 的常数因子因此非常小——这是「堆虽是通用结构，在 faiss 里却快得像寄存器」的物理原因。

### 批量堆：HeapArray 把 nq 个堆摊平

`HeapArray<C>` 只有四个字段：`nh`（堆数，等于查询数 nq）、`k`（每堆容量）、`ids`（nh×k 的连续 id 数组）、`val`（nh×k 的连续距离数组）。`get_val(key)` 只是 `val + key * k`，`get_ids(key)` 同理。typedef `float_maxheap_array_t` 与 `float_minheap_array_t` 分别绑定 `CMax<float,int64_t>` 与 `CMin<float,int64_t>`。

摊平的意义在于并行：每个查询的堆是独立的一段，omp 循环按查询号切分，互不写同一块内存。`Heap.cpp` 里 `heapify`、`reorder`、`addn`、`per_line_extrema` 都带 `#pragma omp parallel for`，`addn` 的触发条件是 `ni * nj > 100000`——小批量不启并行，避免线程开销盖过收益。

### 结果处理器的类型矩阵

`ResultHandler.h` 用两层模板描述结果容器：`BlockResultHandler<C, use_sel>` 是批量基类，管 `i0/i1` 当前查询区间与 `sel` 掩码；具体处理器有 `Top1BlockResultHandler`（两个标量）、`Top2BlockResultHandler`（`dis2[2]`/`ids2[2]` 四个标量）、`HeapBlockResultHandler`（每查询一段 k 长度堆）、`ReservoirBlockResultHandler`（容量大于 k 的线性数组）、`RangeSearchBlockResultHandler`（分块缓冲）。`use_sel` 也是编译期布尔，`is_in_selection(i)` 展开成 `!use_sel || sel->is_member(i)`——不设掩码时这一句在编译期就消失。

`ResultHandlerUnordered<T,TI>` 是单查询的基类，字段只有 `threshold` 与一个 `stats`（倒排链扫描统计），虚函数 `add_result` 返回「是否修改了 threshold」。上层扫描器每算出一个距离就调它一次，不需要知道底下是堆还是寄存器。

### 邻接数据结构：半径查询的对照形态

`RangeSearchResult` 用 `nq`、`lims`（长度 nq+1）、`labels`、`distances`、`buffer_size` 五个字段描述变长结果：第 i 条查询的结果落在 `labels[lims[i] : lims[i+1]]`。`RangeSearchPartialResult` 继承 `BufferList`，后者是一串定长缓冲块加一个写指针 `wp`，`add` 时按需 `append_buffer`，最后用 `copy_range` 线性拷到结果数组。这套结构与固定容量的堆正好互补——前者为「不定长、全部命中」设计，后者为「定长、只留最好 k 个」设计，两者共用比较器方向但不共用容器。

### 门槛机制：为什么大多数候选只比较一次

真正省工作的不是堆本身，而是 threshold 这个缓存。`HeapResultHandler::add_result` 先把 `threshold`（等于 `heap_dis[0]`）存在局部变量里，每次先比 `C::cmp(threshold, dis)`：不满足就直接返回 false，一行比较结束；满足才调 `heap_replace_top`，然后**重新读回 `heap_dis[0]` 刷新 threshold**。由于新候选是从最好一侧进来的，门槛只会越来越严（L2 单调变小、内积单调变大），后扫描的候选被拒绝的概率越来越高。

对均匀分布的随机数据，扫过前若干个候选后门槛就接近真实第 k 小值，此后 n 个候选里只有极少数能刷新它。所以总代价接近「n 次距离计算 + n 次标量比较 + 少量 O(log k) 的堆调整」，而不是「n 次距离计算 + O(n log n) 的排序」。堆大小 k 只影响那少量调整的深度，log k 增长极慢——这是「k 从 10 加到 100 几乎不慢」的原因。

### 一次替换到底做了什么

`heap_replace_top` 的写法值得单独看。它把新值 `(val, id)` 从根往下沉：每一步先看两个子节点，用 `cmp2(bh_val[i1], bh_val[i2], ...)` 选出「更好」的那个（对大顶堆是更大的），再用 `cmp2(val, bh_val[i1], id, ...)` 判断新值是否比这个更好的子节点还好——如果是，说明位置合适，直接 `break`；否则把更好的子节点上移到当前位置，继续往下走。循环到没有子节点时，把新值落到最后的空位。

注意它和 `heap_push` 是**相反方向**：`heap_push` 是从尾部往上冒（新元素加入一个未满的堆），`heap_replace_top` 是从根部往下沉（替换一个已满堆的最差元素）。`heap_addn` 面向已满的堆，所以走的是后者；`heap_heapify` 面向空堆，逐条 `heap_push`，走的是前者。**同一段数组在「未满」和「已满」两个阶段用两套方向相反的调整**，这是理解 faiss 堆代码的关键。

<figure class="wiki-viz" data-viz="faiss-topk-heap-sift" data-kind="tree-ops" data-title="新候选更近时替换堆顶：沿较好的子节点一路下沉的路径"></figure>

### `heap_reorder` 把堆变成结果数组

`heap_reorder` 的循环每轮取 `bh_val[0]`（当前最差），对它做一次 `heap_pop(k - i, ...)`，然后把这个值写到数组尾部第 `k - ii - 1` 个位置。因为每轮拿走的是剩下的最差者，从尾部往前填的结果是「最差的排在最后、最好的留在最前」——循环结束时数组已经按从好到差排好。它同时用 `ii` 数出 id 不为 -1 的真实条目，最后用两次 `memmove` 把有效条目挪到数组开头，剩余位置填回 `neutral()` 与 `-1`。

这段解释了两个常见现象。第一，`search` 返回的 `k` 个槽位在 `k > ntotal` 时会有 `-1` 和 `neutral()`，因为空槽从建堆起就在那里，reorder 只是把它们搬到了尾部。第二，reorder 的复杂度是 O(k log k)，跟 n 无关；n 再大，收尾这一步也只是处理 k 个槽位。

### 一条候选向量的完整轨迹

从「算完距离」到「进堆或被丢」，一条候选的判定链是：`C::cmp(threshold, dis)` 为真 → `heap_replace_top(k, heap_dis, heap_ids, dis, id)` → `threshold = heap_dis[0]`；为假 → 直接丢弃。这条链里没有「先收集全部距离再排序」这一步，也没有「维护有序链表」这种额外结构。堆的不变式在每一步之后都成立，所以任何一个中途时刻停下，堆里就是到目前为止最好的 k 个——这让并行分块的中间结果可以直接合并，不需要额外的全局状态。

<figure class="wiki-viz" data-viz="faiss-topk-heap-trace" data-kind="trace-path" data-title="一条向量从全表扫描到被堆接纳或淘汰的轨迹"></figure>

## 怎么实现的

### 第一步：把「取最近 k 个」翻译成比较器与哨兵

入口的选择发生在 `dispatch_knn_ResultHandler` 里。它先看 `is_similarity_metric(metric)`：相似度度量（内积）走 `CMin<float, int64_t>`，距离度量（L2）走 `CMax<float, int64_t>`。这一步决定了整个后续路径里「大」是好还是坏。紧接着它看 `sel` 是否为空，把 `use_sel` 这个编译期布尔定成 true 或 false——这样带掩码和不带掩码的循环在编译期就分成两份，热路径里不留下 `if (sel)` 的运行时分支。

哨兵的选择藏在 `neutral()` 里：`CMax` 给 `numeric_limits<float>::max()`，`CMin` 给 `lowest()`。建堆时所有未填槽位都拿它当初值，于是「新候选是否准入」这个判断不需要额外计数堆里已有几个真实元素——空槽的值永远比任何真实候选差，第一条真实候选必然准入。这是用数值哨兵换掉一个分支的写法。

### 第二步：按 k 分派到四条结果处理器

`dispatch_knn_ResultHandler` 的宏 `DISPATCH_C_SEL` 列出四个分支：`k == 1` 用 `Top1BlockResultHandler`，`k == 2` 用 `Top2BlockResultHandler`，`k < distance_compute_min_k_reservoir` 用 `HeapBlockResultHandler`，否则用 `ReservoirBlockResultHandler`。`distance_compute_min_k_reservoir` 定义在 `distances.cpp`，默认值 100。

k=1 和 k=2 不走堆：维护 1 个或 2 个寄存器变量就够了，堆的数组寻址和 sift 在这种尺寸下是纯开销。`Top2BlockResultHandler::add_result` 用 `top2_insert` 比较新值和当前第二名，命中就把次优挤掉，同时把 `threshold` 设成第二名的值——小到可以用几个标量完全展开。k 在 3 到 99 之间才走真正的二叉堆，这也是「有序堆」这条机制的主战场。k ≥ 100 切到 reservoir：先用一个容量大于 k 的数组线性收集，满了用 `shrink_fuzzy` 按分位重选阈值再筛——它不是堆，属于「大 k 下减少 sift 次数」的另一条路，并行段结束后依然要通过 reorder 类接口输出有序结果。

### 第三步：单查询路径上堆的建立与收尾

`HeapResultHandler` 是「一次查询、一个堆」的封装。构造时它保存 `k`、`heap_dis`、`heap_ids`，并把 `threshold` 设成 `heap_dis[0]`——调用方必须已经把这块内存 heapify 过。`add_result` 是核心：先 `C::cmp(threshold, dis)`，不中返回 false；中则 `heap_replace_top`，再把 `threshold` 刷成新的 `heap_dis[0]`。

批量路径由 `HeapBlockResultHandler` 包一层。`SingleResultHandler::begin(i)` 拿到第 i 个查询在 `dis_tab`/`ids_tab` 里的切片，调 `heap_heapify` 填满 k 个槽位并把 threshold 设为堆顶；`end()` 调 `heap_reorder` 把该切片整理成有序结果。`begin_multiple`/`end_multiple` 是同一逻辑的批量版本：对 `[i0, i1)` 里每个查询分别 heapify，结束时对每个查询分别 reorder，后者带 `if ((i1 - i0) * k >= 1024)` 的 omp 条件。

两条路径的差别只是「谁负责 prepare 和 finalize」：单查询由调用方在 `begin/end` 里做，批量由 block handler 的 `begin_multiple/end_multiple` 做。中间的准入判断和替换逻辑共用同一个 `add_result`，所以顺序扫描和分块并行给出的结果完全一致。

### 第四步：分块路径里缓存 threshold 的价值

`HeapBlockResultHandler::add_results` 是分块并行的实际循环。它先取 `T thresh = heap_dis[0]` 到局部变量，然后遍历 block 里每个距离 `dis = dis_tab_i[j]`，只有 `C::cmp(thresh, dis)` 为真才调 `heap_replace_top` 并刷新 `thresh`。注意 `thresh` 是局部变量，不是每次都去读 `heap_dis[0]`——sift 路径里内存写少一次，编译器也更容易把它放进寄存器。

这段循环是整个机制的性能核心：距离计算已经是 O(n·d) 的大头，堆操作必须尽量轻。一次不中的候选只做一次浮点比较，零内存写；一次命中才付 O(log k) 的写放大。对 100 万条候选、k=10 的查询，命中的通常只有几十条量级，其余全是标量比较。

### 第五步：数据库并行下每线程一份堆，最后合并

`knn_db_parallel_impl` 走的是另一种并行维度：不是「一个查询一个线程」，而是把一个查询的 100 万条候选切成若干段，每个线程扫一段。它在每个线程里给全部 nx 个查询各建一份堆（`heap_heapify<C>(k, my_dis + i*k, my_ids + i*k)`），然后按 `db_parallel_block(nx)` 切块算距离、按上面的 threshold 循环准入。并行段结束后有第二个 omp 循环：对每个查询 i，先在输出 `vals/ids` 上 heapify，再依次把每个线程 t 的 k 个结果用 `C::cmp(out_dis[0], t_dis[j])` 判断后 replace_top，最后 `heap_reorder` 收尾。

这个「先各扫一段、再归并」的结构依赖一个性质：**每个线程的局部堆已经是它那段里的 Top-K**，因为堆顶门槛在段内单调收紧。全局 Top-K 必然落在某个段的局部 Top-K 里，所以把 nt 份局部 Top-K 再跑一次堆 merge 就是正确的。这正是 `merge_knn_results` 在分片场景做的事——注释明说那里的比较器是反向的，因为分片结果已经有序，要让最好的在堆顶供依次 pop，而不是让最差的在堆顶供替换。

### 第六步：`heap_addn` 与 `reorder_2_heaps` 的复用

`HeapArray::addn` 是「把一批距离喂进已满的堆」的通用入口：对每行 i，遍历 nj 个候选，命中 `C::cmp(simi[0], ip)` 就 replace_top。它带 `if (ni * nj > 100000)` 的 omp 条件，小批量不启并行。`addn_with_ids` 只多一个 `id_in` 指针与 `id_stride`，用来把候选的内部下标换成外部 id；`addn_query_subset_with_ids` 则只更新指定的查询子集。`Heap.cpp` 的显式实例化覆盖 `CMin/CMax × float/int × int32_t/int64_t` 六种组合，上层按需要取用。

`reorder_2_heaps` 把这套机制用在重排上：先用 `heap_heapify` 从 `k_base` 个粗排结果里取前 k 个建堆（第 7 个参数 `k0 = k`），若 `k_base != k` 再用 `heap_addn` 把剩余候选喂进去，最后 reorder。这说明堆机制不只用于「扫全库取 Top-K」，也用于「从一个已排序的较长候选表里取前 k 个再重排」——`IndexRefine` 的两阶段重排就走这条路。

### 第七步：从堆到返回值的最终形态

`heap_reorder` 结束时，输出数组的语义是：前 `nel` 个槽位是真实结果（从好到差），后 `k - nel` 个是哨兵。`nel` 由 `id != -1` 数出来，而不是由「距离不等于 neutral」数出来——因为真实距离有可能恰好等于 neutral（比如内积为 `lowest()` 的极端值），但 id 是可靠的占位标记。`knn_L2sqr` 与 `knn_inner_product` 在带 `IDSelectorRange` 时还会把结果的 id 整体平移 `imin`，那是在堆流程之外做的一次下标修正。

当 `k > ntotal` 时，空槽从建堆起就是哨兵，reorder 把它们搬到尾部，调用方拿到的是「真实结果 + `-1`/neutral 填充」。这不是错误路径，而是设计结果：`Index::assign` 和搜索 API 都按固定 `n*k` 缓冲返回，调用方必须自己按 id 是否为 -1 来判断有效条目数。

### 第八步：与 range_search 的对照

半径查询完全不走堆，走的是 `RangeSearchBlockResultHandler`：它的 `add_results` 里只有 `if (C::cmp(radius, dis)) qres.add(dis, j)`，命中就直接写进 `RangeSearchPartialResult` 的分块缓冲，没有容量上限、没有替换、没有 threshold 缓存。原因很直接——半径查询要求返回半径内**全部**结果，不能只留 k 个。堆的优势在于「只留最好的 k 个」，一旦 k 不再是约束，堆就失去意义。

两者共用的是比较器方向（`CMax`/`CMin`）和 id 选择逻辑，但结果容器不同：Top-K 用固定大小的 `dis_tab`/`ids_tab`，range 用 `BufferList` 的分块缓冲再 merge 到 `RangeSearchResult` 的 `lims/labels/distances`。理解了这一点就不会把「堆维护」误套到半径查询上，也不会奇怪为什么半径查询的结果是不定长的。

### 第九步：复杂度与内存账

设候选数 n、请求 k、堆容量 k。距离计算 O(n·d) 无法省；堆侧的成本是 O(n) 次标量比较加上 O(m·log k) 次替换，其中 m 是刷新过门槛的候选数（远小于 n）。建堆 O(k)，收尾 reorder O(k log k)。内存上，nq 个查询各一份 k 长度的 `val` 与 `ids`，合计 `nq·k·(sizeof(float)+sizeof(int64_t))`；数据库并行模式下每线程一份，再乘线程数——`should_use_db_parallel` 里那个 `kDbParallelMaxBytes`（256MB）就是在给这份内存设上限。

这些数字解释了调参直觉：k 从 10 加到 100，堆侧代价只按 log k 增长，真正变贵的是输出缓冲和后续重排；但 k 逼近 100 时会跨过 `distance_compute_min_k_reservoir` 切到 reservoir，那条路径不再保证「严格按堆序」的中间状态，是另一个权衡点。

### 第十步：谁在调用这套机制

`IndexFlat::search` 与 `IndexFlatCodes::search` 通过 `knn_L2sqr`/`knn_inner_product` 把整条堆路径跑一遍；IVF 的 `search_preassigned` 则在每条倒排链里用 `InvertedListScanner` 喂 `HeapResultHandler::add_result`，堆在 `search1` 开始时由 `heap_heapify` 建好、结束时由 `heap_reorder` 收尾。`IndexShards` 合并分片时用 `merge_knn_results`，`IndexRefine` 重排时用 `reorder_2_heaps`，HNSW 的候选池与结果集用 `MinimaxHeapT`（另一个模板，语义相近但实现独立，不在本页的 `Heap.h` 体系内）。

这条调用链说明：堆是 faiss 的公共底座，不绑定某个索引族。任何「从一堆候选里取最好 k 个」的地方，要么直接用 `Heap.h`，要么用语义等价的局部实现。理解一次 `heap_replace_top` 的 sift，就等于理解了全库搜索结果维护的通用形态。

## 一次操作里数据怎么变

拿一个具体例子：L2 距离，`k = 4`，查询 q 依次扫到 6 条候选，距离序列是 `2.4, 1.1, 3.8, 0.6, 2.0, 2.5`。`C = CMax`，用大顶堆，`neutral() = +∞`。最后那条 2.5 大于收紧后的门槛，会被一次比较直接拒绝——这正是「大部分候选只比一次」的现场。

| 步 | 动作 | 堆 val（数组序） | 堆顶（门槛） | 说明 |
|---|---|---|---|---|
| 0 | `heap_heapify(4)` | `[∞, ∞, ∞, ∞]`，ids 全 -1 | `+∞` | 四个空槽，任何真实候选都能进 |
| 1 | 2.4 准入，落到槽 0 | `[2.4, ∞, ∞, ∞]` | `+∞` | 堆未满，落位即可 |
| 2 | 1.1 准入 | `[2.4, 1.1, ∞, ∞]` | `+∞` | 仍未满 |
| 3 | 3.8 准入 | `[3.8, 1.1, 2.4, ∞]` | `+∞` | heap_push 把 3.8 冒到根，2.4 下沉 |
| 4 | 0.6 准入 | `[3.8, 1.1, 2.4, 0.6]` | `3.8` | 第 4 个真实候选填满堆，门槛才生效 |
| 5 | 2.0 与门槛 3.8 比 | `[2.4, 1.1, 2.0, 0.6]` | `2.4` | 2.0 < 3.8，替换堆顶并下沉；门槛收紧到 2.4 |
| 6 | 2.5 与门槛 2.4 比 | `[2.4, 1.1, 2.0, 0.6]` | `2.4` | 2.5 > 2.4，一次比较直接丢弃，堆没动 |
| 7 | `heap_reorder(4)` | `[0.6, 1.1, 2.0, 2.4]` | — | 从好到差排好，nel=4 |

第 5、6 步是门槛在起作用的两处：门槛从 3.8 收到 2.4，之后 2.5 一次比较就被拒绝。注意第 3 步堆还未满时的排序方向：新来的 3.8 被 `heap_push` 冒到了根——堆未满时根是「最差」，这是对的；第 5 步替换后根变成 2.4，仍是剩下里最差的。整个过程中「根 = 最差」这条不变式从没破过。

这个表格还可以用来说明一次操作的三个数据形态切换：0-based 平行数组（堆的中间态）→ 1-based 下标视图（sift 期间）→ 再回到 0-based 有序数组（reorder 之后）。同一个缓冲区在不同阶段承担「堆」与「结果表」两种语义，faiss 靠原地复用避免了任何额外拷贝——这是它能在 nq 很大时仍保持 cache 友好的关键。

### 两个容易被跳过的细节

第一，`heap_heapify` 只有在 `k0 > 0` 时才检查 `x` 指针非空；`k0 = 0` 时它只做填充循环。这意味着「用一个空堆起步」是合法且常见的用法——`HeapResultHandler` 的典型路径就是先 heapify 空堆，再靠 add_result 逐条填。

第二，`heap_reorder` 的 `memmove` 只在 `ii < k`（有空槽）时把有效段前移；若全部槽位都是真实结果，`memmove` 的长度恰好等于整段，等于一次原地拷贝。调用方拿到的输出缓冲始终是 `n*k` 的固定形状，有效条目数隐含在 id 不为 -1 的前缀里。

## 关键取舍

### 用大顶堆存最近邻，而不是小顶堆

L2 要的是最小值，直觉上该用小顶堆把最小值放堆顶。faiss 偏用大顶堆，把最大值（最差）放堆顶。理由只有一个：**替换操作要踢的正是最差项**，把它放在 O(1) 可达的根上，替换就是一次下沉；用最小值堆就得先遍历找到最大项，或者维护一个额外的指针。代价是「堆顶」这个名字在 L2 场景里指的是「最远的那一个」，读代码时必须先确认 `C` 是 `CMax` 还是 `CMin`。

### 用哨兵值代替显式计数

堆里有效元素个数可以不记，靠 `neutral()` 填充空槽、靠 id `-1` 标记空位。好处是准入判断永远只有一次比较，不需要分支判断「堆满了没」；坏处是输出里混着哨兵，调用方要自己数有效前缀，而且距离值若真等于 `neutral()` 也不影响判断（因为判据是 id）。这是用「输出约定」换「热路径分支」的典型取舍。

### 比较器模板化，而不是运行时分支

`CMax`/`CMin` 是类型不是对象，比较在编译期定型；`use_sel` 同理。好处是内循环里没有方向判断、没有掩码判断；坏处是 `dispatch_knn_ResultHandler` 要展开 `2（度量）× 2（掩码）× 4（k 档）` 共 16 条模板实例，编译时间与二进制体积上升。faiss 选了后者，因为搜索是热路径，编译一次、跑无数次。

### 按 k 分派四条路径，而不是一条堆走到底

k=1、k=2 用寄存器变量，3–99 用堆，≥100 用 reservoir。好处是每个尺寸区间都用最省的结构；坏处是同一份 API 背后的行为不完全一致——reservoir 的中间状态不是严格堆序，只是「阈值以下、容量以内」。使用者若依赖「中间结果有序」这种隐含性质，切档时会踩坑。faiss 把 `distance_compute_min_k_reservoir` 暴露成全局变量，允许调，但默认 100 是权衡后的经验值。

### 分块并行 + 归并，而不是全局共享一个堆

数据库并行模式让每个线程扫一段、各自维护局部 Top-K，最后再归并。好处是线程间无锁、无共享写；代价是每线程要存 `nx·k` 份堆，线程多时内存乘上去，所以要靠 `kDbParallelMaxBytes` 限流。这是用内存换并行度，并且只有在候选数足够大（`kDbParallelMinVectors = 10000`）时才启用。

## 边界与常见误解

**误解一：以为 L2 搜索用小顶堆，堆顶是最近的那个。** 恰好相反。L2 用 `CMax` 大顶堆，堆顶是当前**最差**（最远）的那个，因为它正是要被替换的项。内积才用 `CMin` 小顶堆，堆顶是最小内积（也是最差）。两种方向下堆顶都是「最差」，这才让替换逻辑可以统一。

**误解二：以为 `heap_heapify` 会把已有元素排好序。** 它只是逐个 `heap_push` 建堆，保证的是「根最差」这条弱不变式，不保证数组有序。真正排序发生在 `heap_reorder`，那是搜索结束时才做的一次收尾。中间的堆数组看起来杂乱是正常的。

**误解三：以为 `heap_push` 和 `heap_replace_top` 是同一个操作。** 方向相反：`heap_push` 从尾部往上冒，用于未满的堆；`heap_replace_top` 从根部往下沉，用于替换已满堆的堆顶。混淆两者会导致不理解为什么建堆阶段新元素能到根、而满员后新元素要从根开始走。

**误解四：以为 k 大一点只是多做几次比较。** k 跨过 `distance_compute_min_k_reservoir`（默认 100）会切到 `ReservoirBlockResultHandler`，那不是堆实现，中间状态不保证严格堆序。k=1、k=2 也各有专门的寄存器实现。所谓「有序堆」实际只覆盖 k 在 3..99 的区间。

**误解五：以为 `k > ntotal` 会报错或返回少于 k 条。** 不会。空槽从 `heap_heapify` 起就填着 `neutral()` 与 id `-1`，`heap_reorder` 把它们搬到输出尾部。调用方拿到的是固定 `n*k` 的缓冲，有效条目要靠 `id != -1` 判断。`Index::assign` 的注释与搜索 API 都遵循这个约定。

**误解六：以为半径查询也靠堆维护结果。** 完全不靠。`RangeSearchBlockResultHandler` 直接把半径内的候选写进分块缓冲，没有容量限制、没有替换、没有 threshold，因为它要返回全部命中而非前 k 个。堆机制只在 Top-K 路径上成立。

**误解七：以为 `MinimaxHeapT` 就是这里的 `HeapArray`。** 不是。HNSW 的候选池用的是 `faiss/impl/hnsw/MinimaxHeap.h` 里的另一套模板，语义相近（双堆、pop_min），但实现独立；本页的 `Heap.h` 是距离计算与索引搜索共用的那套。两者不要混为一谈。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/utils/ordered_key_value.h` | `CMax` / `CMin` | 把排序方向做成模板类型；`cmp2` 用 id 破平局，`neutral()` 给空槽哨兵 |
| `faiss/utils/Heap.h` | `heap_heapify` | 用中性值填 k 个槽位，建空堆 |
| `faiss/utils/Heap.h` | `heap_replace_top` | 替换堆顶并沿较好子节点向下 sift |
| `faiss/utils/Heap.h` | `heap_push` / `heap_pop` | 未满堆的上冒与 reorder 时的出堆 |
| `faiss/utils/Heap.h` | `heap_reorder` | 把二叉堆整理成有序数组，数出有效结果数 |
| `faiss/utils/Heap.h` | `HeapArray` / `float_maxheap_array_t` | nq 个查询的堆摊平到连续数组，按查询并行 |
| `faiss/utils/Heap.cpp` | `addn` / `reorder` | HeapArray 的批量喂入与批量整理，带 omp 条件 |
| `faiss/utils/Heap.cpp` | `merge_knn_results` | 分片结果归并，比较器反向以便依次 pop 最优 |
| `faiss/utils/Heap.cpp` | `reorder_2_heaps` | 从 k_base 个粗排候选里取前 k 个再重排 |
| `faiss/utils/distances.cpp` | `knn_db_parallel_impl` | 数据库并行：每线程一份堆，扫完再归并 |
| `faiss/utils/distances.cpp` | `distance_compute_min_k_reservoir` | k 分档阈值，默认 100 |
| `faiss/impl/ResultHandler.h` | `HeapResultHandler` | 单查询堆封装，`add_result` 先比 threshold 再替换 |
| `faiss/impl/ResultHandler.h` | `HeapBlockResultHandler` | 批量查询的 begin/end 与分块 add_results |
| `faiss/impl/ResultHandler.h` | `dispatch_knn_ResultHandler` | 按度量、掩码、k 分派到四种处理器 |
| `faiss/impl/AuxIndexStructures.h` | `RangeSearchResult` | 对照：半径查询的变长结果结构，不走堆 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`utils/Heap.h`、`utils/ordered_key_value.h`、`impl/ResultHandler.h` 是本页所有符号的出处。
- [faiss C++ API 文档](https://faiss.ai/cpp_api/index.html)：`Index::search` 的 `distances` / `labels` 输出约定与 `k` 的语义。
- [faiss wiki: Guidelines to choose an index](https://github.com/facebookresearch/faiss/wiki/Guidelines-to-choose-an-index)：k 与 nprobe、efSearch 等预算参数的关系，以及精确搜索与近似搜索的取舍。
- [Top-k selection 的经典算法说明（Wikipedia: Selection algorithm）](https://en.wikipedia.org/wiki/Selection_algorithm)：「维护大小 k 的堆」与全排序的复杂度对照。

## 与主核 / AI 的关系

主核的向量检索同样要返回 Top-K，但要把「取最好的 k 个」这件事做成可解释的系统行为，而不只是一次堆操作。五条工程启示：

1. **把排序方向做成类型，而不是散落的 if。** faiss 用 `CMax`/`CMin` 在编译期定方向，热路径里没有分支。给 agent 写检索代码时，度量方向应当是接口参数的一部分，而不是每个调用点自己判断。

2. **热路径靠哨兵与局部变量省分支。** `neutral()` 让准入判断只有一次比较，`thresh` 局部变量省掉重复内存读。这类优化不改变语义，却决定了大规模扫描的吞吐，是 agent 生成高性能代码时应当显式采用的模式。

3. **分档实现要在接口上说明行为差异。** k=1/2 用寄存器、中段用堆、大 k 用 reservoir，三者的中间状态一致性不同。若系统对外承诺「结果有序」，就必须在所有档位兑现，或把差异写进契约——否则调用方会在切档时看到意外。

4. **并行归併依赖局部最优的传递性。** 每线程扫一段、保留局部 Top-K、最后归并，正确性建立在「全局 Top-K 必在某个局部 Top-K 里」。设计分布式检索时，这条性质要显式证明并写成不变量，而不是靠测试碰运气。

5. **「do 做到极致」之外还要回答 why / what-state。** faiss 把堆选择做到极致，但不记录「这次搜索扫了多少候选、门槛从多少收到多少、有多少候选触发了替换」。主核若把这些做成 `EXPLAIN ANALYZE` 式的可查询视图，agent 就能解释检索行为、估算代价、定位召回异常——这正是「系统当前处于什么状态、为什么这样、跑了什么、花了多少」四问的落点。
