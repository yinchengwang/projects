---
project: faiss
feature: id-selector-mask
title: IDSelector 删除掩码与条件搜索
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/IDSelector.h
    symbols: [IDSelector, IDSelectorRange, IDSelectorArray, IDSelectorBatch, IDSelectorBitmap, is_member, IDSelectorWithContext]
  - path: faiss/impl/IDSelector.cpp
    symbols: [IDSelectorRange, find_sorted_ids_bounds, IDSelectorBatch, is_member, bloom]
  - path: faiss/impl/ResultHandler.h
    symbols: [BlockResultHandler, is_in_selection, dispatch_knn_ResultHandler, dispatch_range_ResultHandler, use_sel]
  - path: faiss/utils/distances.cpp
    symbols: [knn_L2sqr, knn_inner_product, IDSelectorRange, IDSelectorArray]
  - path: faiss/IndexIVF.cpp
    symbols: [search_preassigned, remove_ids, sel_after_distance, assume_sorted]
  - path: faiss/invlists/DirectMap.cpp
    symbols: [DirectMap, remove_ids, Hashtable, NoMap, lo_listno, lo_offset]
  - path: faiss/IndexIDMap.h
    symbols: [IDSelectorTranslated, id_map, is_member]
---

# IDSelector 删除掩码与条件搜索

## 先讲个场景

一批向量已经灌进索引，现在业务上要把其中 200 条下架，或者只想在一个租户的子集里搜索。最笨的做法是把索引重建一遍——把要保留的向量重新 `add`，代价是整库重训或至少重灌。faiss 给了两条更轻的路：搜索期用一个 `IDSelector` 掩码过滤，或者对 IVF 索引直接调 `remove_ids` 从倒排链里物理移除。

这两条路的成本结构完全不同。搜索期掩码不改索引的任何字节：候选算完距离后先问一句「这个 id 在不在允许集合里」，不在就丢掉，堆里的 k 个名额只被有效候选占用。物理删除则会改动倒排链——有 DirectMap 时按 id 直接定位到桶和偏移，没 DirectMap 时得逐桶扫描所有 id。选错路径的后果很实在：掩码在大删除量下会让每次搜索都多付一次判定，`remove_ids` 在没直接映射时则要扫全库。

更复杂的是选择器的实现不止一种。范围选择器做两次比较，位图选择器做一次位测试，批量选择器用布隆过滤器加哈希集合，数组选择器是线性扫描。它们都实现同一个 `is_member(id)` 接口，但代价差好几个数量级。这一页讲的是：掩码怎么在搜索的热循环里生效、几种选择器各自怎么判定、以及删除时 DirectMap 的两种模式分别要走什么路径。

## 一句话职责

`IDSelector` 把「哪些 id 算有效」抽成一个纯虚 `is_member(idx_t)`，搜索路径用编译期布尔 `use_sel` 把带掩码与不带掩码的循环分成两份，候选先过 `is_in_selection` 再进堆；删除路径则把同一个接口交给 `DirectMap::remove_ids`，有直接映射时按 id 定位桶与偏移、无映射时逐桶扫全库。

## 机制是什么

### 一个纯虚方法撑起全部语义

`IDSelector` 的定义只有两个成员：纯虚的 `virtual bool is_member(idx_t id) const = 0` 和虚析构。头文件开头的注释写明了用途——「define a subset of vectors to handle (for removal or as subset to search)」。这一个方法同时服务于两个完全不同的场景：搜索期的条件过滤，和删除期的目标定位。faiss 没有为「删除选择器」和「搜索选择器」各写一套接口，这是它能复用同一批选择器实现的前提。

值得留意的是接口语义的一条隐含契约，写在 `IndexIVF.h` 的注释里：`is_member` 对同一个 id 必须在整个搜索期间返回相同答案。因为多线程扫描下，同一个 id 可能被不同线程在不同时刻问到，判定若不稳定，结果就无法复现。

### 掩码判定发生在进堆之前

搜索路径上，候选先过选择器再进结果处理器。`BlockResultHandler` 的 `is_in_selection(idx_t i)` 实现是 `return !use_sel || sel->is_member(i)`——`use_sel` 是编译期模板参数，不带掩码时整个表达式退化成常量 true，编译器把调用消掉。带掩码时每个候选付一次虚调用。

这一步的位置很关键：被掩码挡住的候选不会调用 `add_result`，所以不进堆、不占 k 个名额，也不会刷新 threshold。这正是「删除一批向量后仍能拿到 k 个有效结果」的原因——被删除的 id 不是先占名额再剔除，而是根本不参与竞争。如果反过来先取 Top-K 再过滤，就可能只剩 k-d 个结果。

<figure class="wiki-viz" data-viz="faiss-selector-flow" data-kind="flow-chart" data-title="候选先过 IDSelector 再进堆：被掩码挡住的候选不占 k 个名额"></figure>

## 数据结构长什么样

### IDSelector 家族的字段布局

所有选择器都只有一个纯虚方法，差别全在数据成员上。`IDSelectorRange` 有两个边界 `imin`/`imax` 加一个 `assume_sorted` 布尔；`IDSelectorBitmap` 是 `n` 加一个 `const uint8_t*` 位图指针；`IDSelectorArray` 是 `n` 加一个 `const idx_t*` id 数组指针，调用方必须保证指针在选择器生命周期内有效；`IDSelectorBatch` 最重——一个 `unordered_set<idx_t>`、一个 `vector<uint8_t>` 布隆位图、一个 `nbits` 位宽与一个 `mask` 掩码。组合器则只存指针：`IDSelectorNot` 一个、`And`/`Or`/`XOr` 两个。

这组字段决定了判定代价的量级：Range 两次整数比较，Bitmap 一次移位与位测试，Batch 一次布隆位测试加（大概率）一次哈希查找，Array 线性扫描 n 次。接口一致但成本可以差两个数量级——这是本页所有工程取舍的起点。

### IDScanContext 与上下文分派

`IDScanContext` 有三个字段：正在扫的连续 `ids` 数组、它的长度 `list_size`、以及被测 id 在数组里的位置 `j`。`IDSelectorWithContext` 在 `is_member` 之外多一个 `is_member_with_context`，让实现能利用「下一个要问的 id 就在旁边」这一局部性去做预取。`IDSelectorContextDispatch` 持两个指针——普通 `sel` 与可选的 `ctx_sel`——构造时做一次 `dynamic_cast`，`is_member(id, ctx)` 里只是一个三目选择。头文件注释特意说明：RTTI 成本只在每次倒排链扫描开始时付一次，每候选只留一个可预测分支；`store_pairs` 时上下文路径关闭。

### DirectMap 的 LO 编码

`DirectMap` 用三种 `Type` 表示映射状态：`NoMap`（默认，不存映射）、`Array`（顺序 id，只在 add 路径用）、`Hashtable`（任意 id）。映射值是 LO 编码的 `idx_t`——`lo_build(list_id, offset)` 把桶号移到高 32 位、偏移留在低 32 位，`lo_listno` 与 `lo_offset` 负责拆开。除了类型，结构里还有 `vector<idx_t> array` 与 `unordered_map<idx_t, idx_t> hashtable` 两块存储，按 type 二选一使用。

这个编码的妙处是把「桶号 + 桶内偏移」塞进一个 64 位整数，既能放进扁平数组快速索引，也能直接当哈希表的 value。删除时拆开它就能 O(1) 定位到要改的桶与位置。

### 四种选择器，四种判定代价

`IDSelectorRange` 存 `imin`、`imax` 两个边界，`is_member` 是 `id >= imin && id < imax`，两条比较。它还有一个 `assume_sorted` 标志：当倒排链的 id 有序且不用迭代器时，搜索期可以把选择器置空，改用 `find_sorted_ids_bounds` 做两次二分，把扫描范围直接缩到 `[jmin, jmax)`——这是唯一能**减少计算量**而非只过滤结果的选择器。

`IDSelectorBitmap` 存一个位图指针与长度，`is_member` 先检查 `i >> 3 < n`，再返回 `bitmap[i >> 3] >> (i & 7) & 1`，一次位测试。适合 id 密集、范围已知的场景。

`IDSelectorBatch` 存一个 `unordered_set` 加一个布隆过滤器。`is_member` 先算 `im = i & mask`，查 bloom 位；位没置就直接返回 false，只有可能命中才查 `set.count(i)`。构造时 `nbits` 从集合大小推出来再加 5，注释说 n=100 万时 nbits=25 最优。布隆的意义是把绝大多数「不在集合里」的候选挡在哈希查找之前。

`IDSelectorArray` 就是一串 id 指针，`is_member` 线性扫一遍。头文件自己承认「is_member calls are very inefficient」，但某些操作能直接用这串 id 而不逐个判定——`DirectMap::remove_ids` 的 Hashtable 分支就要求必须是这个类型。

### 布尔组合器：用组合而非新类型表达复杂条件

`IDSelectorNot`、`IDSelectorAll`、`IDSelectorAnd`、`IDSelectorOr`、`IDSelectorXOr` 都只存一个或两个 `IDSelector*`，`is_member` 里做一次取反或逻辑运算。`IDSelectorNot` 特别适合「删除一批」：给它一个描述待删集合的 Batch，就得到「保留其余所有」的语义。组合器可以嵌套，不需要为新条件写新类。

### 上下文感知：给掩码更多信息的尝试

`IDSelectorWithContext` 多了一个 `is_member_with_context(idx_t, const IDScanContext&)`，上下文里带着正在扫的连续 id 数组、长度与当前位置，让实现能利用局部性（比如预取即将被问到的条目）。`IDSelectorContextDispatch` 在每次倒排链扫描开始时做一次 `dynamic_cast`，之后每个候选只付一个可预测的分支；当 `store_pairs` 为真时上下文路径被禁用，回落到普通 `is_member`。这是对新接口成本的显式管理——RTTI 只付一次，热循环里不重复。

### 掩码与直接映射是两件事

搜索期掩码不改索引结构，删除期的 DirectMap 才涉及结构变更。`DirectMap` 有三种 `Type`：`NoMap`（默认）、`Array`（顺序 id，只支持 add）、`Hashtable`（任意 id）。它把外部 id 映射到 LO 编码的 `(list_no, offset)` 对——`lo_build` 把桶号放高 32 位、偏移放低 32 位，`lo_listno`/`lo_offset` 再拆开。有了这个映射，按 id 删除就是 O(1) 定位；没有它，只能逐桶扫描。

<figure class="wiki-viz" data-viz="faiss-selector-matrix" data-kind="matrix-grid" data-title="选择器判定矩阵：范围、位图、批量哈希、组合器各占一格"></figure>

## 怎么实现的

### 编译期分派：use_sel 把热循环分成两份

`dispatch_knn_ResultHandler` 与 `dispatch_range_ResultHandler` 都先看 `sel` 是否为空，然后在宏里把 `use_sel` 定成 true 或 false。`Top1BlockResultHandler<C, use_sel>`、`HeapBlockResultHandler<C, use_sel>`、`RangeSearchBlockResultHandler<C, use_sel>` 等模板类据此实例化出两份代码。带掩码的版本在 `add_results` 里调 `is_in_selection(j)`，不带掩码的版本这一句被编译期消掉。

这个设计的代价是模板实例数量翻倍（度量方向 × 掩码 × k 档），换来的是搜索热路径里没有「本次查询有没有掩码」的运行时判断。对每次要扫几十万候选的查询，这个判断若放在内层循环里，累计代价不可忽视。

### Flat 搜索的两条特殊路径

在 `knn_L2sqr` 与 `knn_inner_product` 里，`IDSelectorRange` 和 `IDSelectorArray` 有专门处理。`IDSelectorRange` 会把搜索区间裁剪到 `[max(imin,0), min(imax,ny))`，把 `y` 指针前移 `d*imin`，然后把 `sel` 置空——后续扫描根本不看得见区间外的向量；扫完再把结果的 id 全部加回 `imin`。`IDSelectorArray` 则直接走 `knn_L2sqr_by_idx` / `knn_inner_products_by_idx`，只算指定 id 的距离，连区间外的距离都不算。

这两条路径说明一个容易忽略的事实：选择器不只是「算完距离再过滤」，某些实现可以让引擎**根本不算**无关候选的距离。但绝大多数选择器（Batch、Bitmap、组合器）没有这种优化，只能事后判定——代价是距离计算照付。

### IVF 搜索：范围快捷路径与约束

`IndexIVF::search_preassigned` 先检查 `sel && store_pairs` 不能同时成立——`store_pairs` 意味着结果里存的是 `(list_no, offset)` 而不是真实 id，选择器没法解释它。然后它对 `IDSelectorRange` 做 `dynamic_cast`：若 `assume_sorted` 为真且不用迭代器，就把 `sel` 置空，走范围快捷路径；否则清掉 `selr`，退回通用逐条判定。

范围快捷路径在 `scan_list_func` 里调 `find_sorted_ids_bounds(list_size, ids, &jmin, &jmax)`，二分找出落在 `[imin, imax)` 的 id 区间，把 `list_size` 缩到 `jmax - jmin`，并把 codes 指针前移 `jmin * code_size`。桶内 id 有序时，这一步把无关候选完全排除在扫描之外。`sel_after_distance` 是另一个旋钮，让选择器在距离算完之后才应用——用于那些必须在距离域里判定的场景。

### 搜索期的准入链

把上面几条串起来：候选 id 先经上下文分派（`IDSelectorContextDispatch::is_member` 或普通 `is_member`）判定 → 通过后才调 `add_result` → 在堆里比 `C::cmp(threshold, dis)` → 命中才 `heap_replace_top`。两层判定一前一后：选择器管「这个 id 有没有资格」，堆管「这个距离够不够好」。前者是绝对集合判定，后者是相对排名判定，互不替代。

半径查询的多数路径也走同一层过滤：`dispatch_range_ResultHandler` 按 `sel` 选择 `use_sel`，`RangeSearchBlockResultHandler` 在 `add_results` 里用 `is_in_selection` 先筛一遍，命中才写分块缓冲。

### 删除路径一：NoMap 逐桶扫描

`DirectMap::remove_ids` 在 `type == NoMap` 时走穷举：对每个倒排桶启 omp 并行，用 `ScopedIds` 拿 id 数组，一个 `while` 循环从头走——若 `sel.is_member(idsi[j])` 为真，就把桶里最后一个元素搬到位置 j 并 `l--`（交换-压缩），否则 `j++`。循环结束后记下 `toremove[i] = l0 - l`。并行段之后有一个串行循环调 `invlists->resize(i, ...)` 真正缩短桶——注释说明这不能在并行段里做，因为磁盘后端可能触发 shrink。

这条路径的代价是 O(倒排链总条目数) 次 `is_member` 调用，但不需要任何额外内存。对一次性的大批量删除，它往往比维护一张全库映射表更划算。

### 删除路径二：Hashtable 按 id 定位

`type == Hashtable` 时反过来：要求 `sel` 必须是 `IDSelectorArray`（否则抛异常），然后逐个 id 在 `hashtable.find(id)` 里查，命中就取出 LO 编码，拆出 `list_no` 与 `offset`，用桶里最后一个元素填到被删位置、`hashtable.erase(res)`，并更新被搬动元素的哈希项为 `lo_build(list_no, offset)`，最后 `resize` 缩短桶。

这条路径是 O(待删 id 数)，但前提苛刻：要有映射表、要用数组选择器、要用可随机写的倒排后端（`BlockInvertedLists` 不支持）。`type == Array` 时删除直接抛「remove not supported with this direct_map format」——顺序 id 的映射表没有处理删除的分支。

### IDMap 的选择器翻译

`IndexIDMap` 把业务 id 映射到内部连续 id。当要在带 IDMap 的索引上用业务 id 做选择器时，`IDSelectorTranslated` 的 `is_member(id)` 写成 `sel->is_member(id_map[id])`——先用内部 id 查 `id_map` 得到业务 id，再交给原选择器判定。这一层翻译让同一份选择器既能用于裸索引也能用于 IDMap 包裹的索引，但注意它隐含 `id` 是合法内部下标，没有越界保护。

## 一次操作里数据怎么变

### 搜索：k 个名额始终留给有效候选

假设 k=3，库里有 id 0..9，要删的 id 是 {3,7}，用 `IDSelectorBatch`。扫描按 id 顺序，距离依次是 0.9, 0.8, 0.7, 0.1（id=3，被删）, 0.6, 0.5, 0.4, 0.05（id=7，被删）, 0.3, 0.2。

| 候选 id | 距离 | 选择器判定 | 堆动作 | 堆内有效结果 |
|---|---|---|---|---|
| 0 | 0.9 | 通过 | 进堆 | {0} |
| 1 | 0.8 | 通过 | 进堆 | {0,1} |
| 2 | 0.7 | 通过 | 进堆 | {0,1,2} |
| 3 | 0.1 | **挡住**（布隆命中→set 命中） | 无 | {0,1,2} |
| 4 | 0.6 | 通过 | 比门槛 0.9 好，替换 | {1,2,4} |
| 7 | 0.05 | **挡住** | 无 | {1,2,4} |
| 9 | 0.2 | 通过 | 替换 | {2,4,9} |

两个最近的距离（0.1、0.05）都属于被删 id，它们根本没进堆——所以最终 k=3 个结果全是有效的。若先取 Top-K 再过滤，前 3 名里会有两个被删 id，补位逻辑会很麻烦。

把这条轨迹再展开一层，看门槛与名额是怎么配合的。堆容量 k=3，前三条候选把三个槽填满，堆顶（门槛）是当前最差的 0.9。id=3 距离 0.1 本该刷新门槛，但掩码在 `add_result` 之前就把它截住——门槛仍是 0.9，堆仍是 `{0,1,2}`。紧接着 id=4 距离 0.6，先过掩码（通过），再比门槛（0.6 < 0.9），替换堆顶后门槛收紧到 0.7。id=7 距离 0.05 同样被截住，门槛纹丝不动。最后 id=9 距离 0.2 通过两关，替换后堆里是 `{2,4,9}`。

这里有个容易忽略的细节：一次成功的替换并不一定收紧门槛。如果新候选只是挤掉了原堆顶、而原堆顶本来就是门槛，门槛可能保持不变（f05 那张轨迹图的第 4 步就是这种情况）。掩码的存在让这件事更明显——被截住的候选连一次门槛刷新都不触发，等价于它们从未出现在扫描序列里。换句话说，掩码不是在结果集上做减法，而是在整个准入过程里把这些候选抹掉了。

从内存角度看，整个过程里被删向量始终躺在库里，`ntotal` 不变，倒排链不变，掩码对象只是调用方手里一个几十字节的 `IDSelectorBatch`。代价全部落在搜索期：每个候选多一次 `is_member` 调用。对 Batch 选择器，这次调用通常是「一次布隆位测试 → false」，比一次距离计算便宜得多——这是掩码方案划算的关键。

### 删除时索引结构的变化

用 `remove_ids(IDSelectorBatch{3,7})` 物理删除时，NoMap 路径对每个桶做交换-压缩：假设某桶 ids 是 `[1,3,5,7,9]`，扫到 j=1 发现 3 被删，把末尾 9 搬到 j=1 得 `[1,9,5,7,9]`，l 从 5 减到 4；j 仍是 1，再查 9 不在删除集，j++；扫到 j=3 发现 7 被删，把当前末尾 5 搬来——注意末尾此时是原 l-1=3 位置的 5，得到 `[1,9,5,5]`，l=3。最后 `resize(3)` 得到 `[1,9,5]`。桶的顺序被改变了，但集合语义正确。

<figure class="wiki-viz" data-viz="faiss-selector-delete-diff" data-kind="state-diff" data-title="直接映射开启与关闭时删除的代价与结构差异"></figure>

## 关键取舍

### 搜索期过滤 vs. 物理删除

掩码零写入、可逆、能随时换条件，但每次搜索都要付判定成本，被删向量仍占内存。物理删除一次性腾出空间、后续搜索无额外判定，但要改倒排链、可能触发磁盘 shrink，且不可逆。faiss 两者都提供，选择权在使用者。

### 编译期分派 vs. 运行时分支

`use_sel` 模板参数让热循环里没有掩码判断，代价是模板实例翻倍。对大库搜索这是划算的：一次判定省不多少，几十万次就很多了。

### 通用接口 vs. 专用快捷路径

`IDSelectorRange` 与 `IDSelectorArray` 在 flat 搜索里有专属路径，能避免算无关距离；其它选择器只能事后过滤。这是「接口统一、实现分层优化」的典型：抽象层只有一个方法，具体算法可以按类型 `dynamic_cast` 走快路，走不了就退回通用。

### 有映射 vs. 无映射

DirectMap 用内存换删除速度：Hashtable 分支 O(待删数)，但要维护一张全库 id→LO 表，且只支持数组选择器。NoMap 零额外内存，但删除要扫全库。Array 类型连删除都不支持——这不是遗漏，而是顺序 id 的映射无法在交换-压缩后正确更新。

## 边界与常见误解

**误解一：以为掩码会缩小 `ntotal`。** 不会。`IDSelector` 只影响 `is_member` 的判定，`ntotal` 和被删向量的存储都原封不动。掩码是查询期视图，不是删除。

**误解二：以为选择器是事后过滤 Top-K。** 不是。判定发生在 `add_result` 之前，被挡住的候选不进堆、不占名额、不刷新门槛——所以仍能得到 k 个有效结果。先取 Top-K 再过滤会少结果。

**误解三：以为所有选择器都能省距离计算。** 只有 `IDSelectorRange`（有序 id 时缩桶区间）和 `IDSelectorArray`（走 by_idx 只算指定 id）能。`IDSelectorBatch`、`IDSelectorBitmap` 及组合器都是先算距离再判 id。

**误解四：以为有 DirectMap 就一定能删。** 否。`Array` 类型直接抛异常；`Hashtable` 分支只接受 `IDSelectorArray` 且不支持 `BlockInvertedLists`。只有 `NoMap` 和 `Hashtable + IDSelectorArray` 两条路可用。

**误解五：以为 `IDSelectorContextDispatch` 每个候选都做 RTTI。** 它只在扫描开始时 `dynamic_cast` 一次，之后每候选一个可预测分支；`store_pairs` 时上下文路径整体关闭。

**误解六：以为 `IDSelectorTranslated` 会做越界检查。** `is_member(id)` 直接写 `sel->is_member(id_map[id])`，用内部 id 当下标，没有范围校验。传入非法内部 id 会越界读——这是包装器对调用方的隐含契约。

**误解七：以为 NoMap 删除后桶内顺序不变。** 交换-压缩会把桶尾元素搬到被删位置，顺序必然改变。依赖桶内顺序的调用方（比如假设 id 递增）在删除后会看到错乱的顺序，faiss 只保证集合语义、不保证顺序。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/impl/IDSelector.h` | `IDSelector` | 纯虚 `is_member` 接口与组合器家族 |
| `faiss/impl/IDSelector.cpp` | `IDSelectorBatch` | 布隆过滤器 + unordered_set 的两级判定 |
| `faiss/impl/IDSelector.cpp` | `find_sorted_ids_bounds` | 有序桶 id 的二分边界 |
| `faiss/impl/ResultHandler.h` | `is_in_selection` | `!use_sel || sel->is_member(i)`，编译期分派 |
| `faiss/utils/distances.cpp` | `IDSelectorRange` | flat 搜索的区间裁剪与 id 回移 |
| `faiss/IndexIVF.cpp` | `search_preassigned` | 范围快捷路径、`sel_after_distance`、组合约束 |
| `faiss/IndexIVF.cpp` | `remove_ids` | 转发到 DirectMap |
| `faiss/invlists/DirectMap.cpp` | `remove_ids` | NoMap 穷举压缩与 Hashtable 按 id 定位 |
| `faiss/IndexIDMap.h` | `IDSelectorTranslated` | 业务 id 到内部 id 的翻译 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`impl/IDSelector.h`、`invlists/DirectMap.cpp` 是本页符号出处。
- [faiss wiki: FAQ — How to delete vectors?](https://github.com/facebookresearch/faiss/wiki/FAQ#how-do-i-delete-vectors)：删除向量与掩码过滤的官方说明。
- [faiss C++ API: faiss::IDSelector](https://faiss.ai/cpp_api/struct/structfaiss_1_1IDSelector.html)：选择器接口与各实现的完整成员列表。

## 与主核 / AI 的关系

1. **过滤要在竞争之前。** faiss 把选择器放在堆准入之前，被挡住的候选不占名额。给 agent 写带权限过滤的检索时，过滤必须前置于 Top-K，否则会出现「结果数不足」的静默错误。

2. **一个窄接口支撑两个场景。** `is_member` 同时服务搜索过滤与删除定位，让同一批选择器复用。接口越窄，实现越多，系统越容易组合。

3. **编译期分派适合热循环。** `use_sel` 让「有没有过滤」成为代码生成期的选择而非运行期判断。对大批量扫描的接口设计，这类二元开关值得做成模板参数。

4. **索引结构变更要显式记账。** DirectMap 用三种类型把「能否按 id 删除」做成显式状态，不支持的组合直接抛错。给 agent 设计可变索引时，把「支持哪些变更」编码进类型或构造参数，比运行时静默降级更安全。

5. **可解释性缺口。** faiss 不记录「这次搜索有多少候选被掩码挡住、删除实际移除了多少条、桶顺序被改成了什么样」。主核若把这些做成可查询统计，agent 就能回答「为什么召回少了」「删除到底生效没有」——这正是 why / what-state 两问的落点。
