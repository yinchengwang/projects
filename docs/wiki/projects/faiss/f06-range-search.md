---
project: faiss
feature: range-search
title: range_search 半径查询与变长结果集
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexFlat.cpp
    symbols: [range_search, range_search_L2sqr, range_search_inner_product, compute_distance_subset]
  - path: faiss/IndexFlatCodes.cpp
    symbols: [range_search, search1, dispatch_range_ResultHandler]
  - path: faiss/IndexIVF.cpp
    symbols: [range_search, range_search_preassigned, scan_list_func, max_empty_result_buckets]
  - path: faiss/impl/AuxIndexStructures.h
    symbols: [RangeSearchResult, RangeSearchPartialResult, RangeQueryResult, BufferList]
  - path: faiss/impl/AuxIndexStructures.cpp
    symbols: [do_allocation, set_lims, copy_result, merge, append_buffer]
  - path: faiss/impl/ResultHandler.h
    symbols: [RangeSearchBlockResultHandler, dispatch_range_ResultHandler, add_results]
  - path: faiss/utils/distances.cpp
    symbols: [range_search_L2sqr, range_search_inner_product]
---

# range_search 半径查询与变长结果集

## 先讲个场景

你要找「离查询点不超过 0.3 的所有向量」，而不是「最近的 10 个」。这时 `search(n, x, k, ...)` 帮不了你——k 是个固定数，可你根本不知道半径 0.3 里有多少条：可能是 0 条，可能是 3 条，也可能是 3 万条。你若先取一个大 k 再自己筛距离，就陷入两难：k 取小了会漏掉半径内的向量，k 取大了又浪费内存和计算。

faiss 为这件事提供了 `range_search`：参数是半径 `radius`，返回的是每条查询一个**变长**的结果区间。调用方先构造一个 `RangeSearchResult(nq)`，查询完成后读它的 `lims` 数组——第 i 条查询的结果就是 `labels[lims[i] : lims[i+1]]`，命中数直接是 `lims[i+1] - lims[i]`。半径内一条都没有时这个区间为空，命中很多时它自动扩容，调用方不需要预先猜大小。

这里有个和 Top-K 搜索的根本差别值得先摆出来：Top-K 用固定大小的堆维护「只留最好的 k 个」，因为答案数量固定；半径查询没有 k 这个约束，堆就失去了意义——半径内的每一条都要留下，一条都不能丢。于是 faiss 换了一套结果容器：定长分块缓冲 + 末尾一次性线性拷贝。这一页讲的就是这套变长结果怎么在扫描期收集、怎么在并行线程间合并、怎么最终落进 `lims/labels/distances` 三块连续数组。

## 一句话职责

`range_search` 把「半径内全部命中」做成一条和 Top-K 并行的搜索路径：扫描期用 `C::cmp(radius, dis)` 判断准入、命中即写入 `RangeSearchPartialResult` 的分块缓冲；收尾时 `set_lims` 统计每条查询的命中数、`do_allocation` 把 `lims` 从「计数」前缀化成「偏移」并一次性分配结果数组、`copy_result` 把分块缓冲线性拷到连续区间；并行模式用 `RangeSearchPartialResult::merge` 合并多线程的分块结果。

## 机制是什么

### 半径不是 k：判据从「相对」变成「绝对」

Top-K 的准入判据是 `C::cmp(threshold, dis)`，其中 threshold 是当前堆里的最差值——它随扫描动态收紧，是相对的。半径查询的判据是 `C::cmp(radius, dis)`，radius 是调用方给定的固定阈值，全程不变，是绝对的。`RangeSearchBlockResultHandler::add_results` 里那句 `if (C::cmp(radius, dis)) qres.add(dis, j)` 就是全部判定：命中就写，不命中就跳过，没有堆、没有替换、没有 threshold 刷新。

比较器方向仍然复用同一套：`dispatch_range_ResultHandler` 按 `is_similarity_metric(metric)` 选 `CMin` 或 `CMax`。L2 距离用 `CMax`，`C::cmp(radius, dis)` 是 `radius > dis`，即距离小于半径才留下；内积用 `CMin`，`radius < dis`，即内积大于阈值才留下。同一份 `radius` 参数在两种度量下语义相反（距离上限 vs. 相似度下限），这是调用方必须自己记得的事。

### 结果容器是分块缓冲，不是堆

半径查询不知道会有多少命中，所以不能用一个固定长度的数组接着。faiss 用 `BufferList`：一串定长的缓冲块，每块存 `buffer_size` 个 `(ids, dis)` 对，加一个写指针 `wp`。`add(id, dis)` 时若 `wp == buffer_size` 就 `append_buffer()` 开一块新的，否则写进当前块的 `wp` 位置再推进指针。`RangeSearchResult` 构造时把默认 `buffer_size` 设为 `1024 * 256`（26 万条），意思是「一般查询一块就够，超了再开」。

这套设计服务于并行：一个线程扫一段距离矩阵，结果是它自己的一块 `RangeSearchPartialResult`，里面既有 `BufferList` 的分块缓冲，也有一个 `queries` 向量记录「这条 partial result 里属于每条查询的结果数」。线程间不共享写指针，最后再合并。注释写得很清楚：目标是支持「一线程一查询」和「多线程一查询」两种并行方式，用定长块而不是指数扩容的内存。

### 变长结果的最终形态：lims 前缀和

`RangeSearchResult` 的字段是 `nq`、`lims`（长度 nq+1）、`labels`、`distances`、`buffer_size`。`lims` 是前缀和的载体：调用方构造时 `memset` 成全 0；扫描期各 partial result 把每条查询的命中数累加进 `lims[qno]`；收尾 `do_allocation` 先把它从「每条的计数」原地改成「每条的起始偏移」（`n = lims[i]; lims[i] = ofs; ofs += n;`），再按总偏移 `ofs` 一次性 `new` 出 `labels` 和 `distances`。于是第 i 条查询的结果恰好落在 `[lims[i], lims[i+1])` 这个半开区间——`lims` 前后差就是命中数，所有结果平铺在后段连续内存里。

<figure class="wiki-viz" data-viz="faiss-range-lims" data-kind="array-segments" data-title="lims 数组怎么把三条查询的变长结果切分成连续区间"></figure>

## 数据结构长什么样

### RangeSearchResult：三块数组描述全部结果

`RangeSearchResult` 只有五个字段：`nq`（查询数）、`lims`（长度 nq+1 的偏移数组）、`labels`（长度等于总命中数的 id 数组）、`distances`（同长度的距离数组）、`buffer_size`（分块缓冲的块大小，构造默认 `1024 * 256`）。构造时 `lims` 被 `memset` 成全 0，`labels` 与 `distances` 都是空指针——分配发生在搜索结束的 `do_allocation` 里，而不是构造期。

`do_allocation` 可以被重写（虚方法），注释说明目的是让脚本语言（如 Lua、Python）在自己的矩阵类型里分配结果表，避免一次拷贝。这是 faiss 绑定层常用的扩展点：C++ 侧只管把命中数填进 `lims`，真正的内存由上层决定。

### BufferList：一串定长块加一个写指针

`BufferList` 持有 `buffer_size`、一个 `std::vector<Buffer>` 与写指针 `wp`。每个 `Buffer` 有一对数组 `ids`（idx_t）与 `dis`（float）。构造时 `wp = buffer_size`，含义是「当前没有可用块」——第一次 `add` 发现 `wp == buffer_size`，就 `append_buffer()` 开第一块并把 `wp` 归零。之后每次 `add(id, dis)` 写进 `buffers.back()` 的 `wp` 位置再推进指针。

`copy_range(ofs, n, dest_ids, dest_dis)` 负责把逻辑上连续的 `[ofs, ofs+n)` 从分散的块里拷出来：先用 `ofs / buffer_size` 算出起始块号，再逐块 `memcpy`，跨块时循环推进。这套抽象让「多线程各自 append、最后线性化」成为可能。

### RangeQueryResult 与 RangeSearchPartialResult

`RangeQueryResult` 是一条查询在一次 partial result 里的记账：`qno`（查询号）、`nres`（命中数）、`pres`（所属 partial result）与 `stats`（倒排链扫描统计）。`RangeSearchPartialResult` 继承 `BufferList`，另持一个 `res` 指针与一个 `std::vector<RangeQueryResult> queries`；`new_result(qno)` 往向量里追加一条并返回一个引用，供扫描器写入。

`RangeSearchBlockResultHandler` 的 `add_results` 用 `j0` 找对应的 partial result——它的注释说这有点绕，因为内层循环是数据库向量而不是查询。若 `j0` 与当前 partial result 匹配就复用，否则新建。这样同一批距离矩阵里不同列块的命中会被分到不同的 partial result，最后再 merge。

### 判据与方向：复用同一套比较器

结果容器变了，判据仍复用 `ordered_key_value.h` 的 `CMax`/`CMin`。L2 用 `CMax`，`C::cmp(radius, dis)` 是 `radius > dis`；内积用 `CMin`，是 `radius < dis`。`dispatch_range_ResultHandler` 按度量与 `sel` 是否为空展开四个模板实例，没有 k 分档——因为半径查询根本没有 k 这个维度。

### 命中写入是一次 append，没有淘汰

半径查询的写入路径极短：距离算出来 → `C::cmp(radius, dis)` 命中 → `RangeQueryResult::add(dis, id)` → `nres++` 并 `pres->add(id, dis)` → `BufferList::add` 写进块缓冲。整条链没有比较堆顶、没有替换、没有无效化门槛。这也是半径查询的一个成本特征：如果半径设得很大，命中数接近库大小，扫描期几乎每条候选都触发一次缓冲写，结果数组可能和库本身一样大。半径查询的空间占用比 k 难估得多——k 是调用方定的，半径内的命中数却由数据分布决定。

### 并行合并：先计数，再分配，再拷贝

`RangeSearchPartialResult::merge` 处理「多线程一查询」：先把所有 partial result 里每条查询的 `nres` 累加进 `result->lims[qno]`，调一次 `do_allocation` 分配总空间，再对每个 partial result 调 `copy_result(true)`——增量模式会把 `lims[qno]` 往后推，于是多个 partial result 的结果依次追加到同一条查询的区间里。`finalize` 则处理 omp 并行区内的单线程情况：`set_lims` 写计数 → omp barrier → omp single 做 `do_allocation` → barrier → 各线程 `copy_result`。两处都体现了同一个纪律：**先知道总数，才分配连续数组，最后才拷贝**。

### 和 Top-K 共用的骨架

两条路径共用比较器（`CMax`/`CMin`）、共用 `BlockResultHandler` 的掩码逻辑、共用 dispatch 的分派方式，甚至共用距离计算内核。差别只在结果处理器：Top-K 是 `HeapBlockResultHandler` / `Top1BlockResultHandler` / `Top2BlockResultHandler` / `ReservoirBlockResultHandler` 四档，范围是 `RangeSearchBlockResultHandler` 一档。理解了这一点，就不会误以为半径查询内部也在维护堆，也不会奇怪为什么它的结果是不定长的。

<figure class="wiki-viz" data-viz="faiss-range-accept" data-kind="flow-chart" data-title="距离在半径内与半径外的接纳分叉：命中写入缓冲，否则直接跳过"></figure>

## 怎么实现的

### 入口一：IndexFlat 按度量分派

`IndexFlat::range_search` 先检查 `result` 非空，然后从 `params->sel` 取出掩码，按 `metric_type` 分三路：`METRIC_INNER_PRODUCT` 走 `range_search_inner_product`，`METRIC_L2` 走 `range_search_L2sqr`，其余度量回落到 `IndexFlatCodes::range_search`。两个 dedicated 函数内部都只是构造一个 `Run_search_L2sqr` 或 `Run_search_inner_product` consumer，再调 `dispatch_range_ResultHandler`——距离计算的实际循环在 consumer 的 `f` 里，handler 只负责「算出距离后怎么处理」。

### 入口二：IndexFlatCodes 的解压缩路径

`IndexFlatCodes::range_search` 走的是通用路径：`Run_search_with_decompress_res` consumer + `dispatch_range_ResultHandler`。和上者的差别在于距离怎么算——flat 索引的码就是原向量，可以直接在原始缓冲上跑 BLAS；压缩索引要把码解码成临时向量才能算距。结果处理完全一致，这体现了 handler 抽象的复用价值。

### 入口三：IndexIVF 的两阶段与早停旋钮

`IndexIVF::range_search` 比 flat 多一步粗量化：先查 `quantizer` 非空、`is_trained` 为真，再从 params 取 `cur_nprobe = min(nlist, params->nprobe)`，让粗量化器 `search(nx, x, cur_nprobe, coarse_dis, keys)` 算出每条查询要探哪些桶，预取这些桶后调 `range_search_preassigned`。

`range_search_preassigned` 才是逐桶扫描的主体。它除了 `nprobe`、`max_codes`、`sel`，还有一个 Top-K 搜索没有的旋钮 `max_empty_result_buckets`——半径查询专用，用来在连续若干桶都没命中时提前停止，避免在一个稀疏区域白扫很多桶。它有两条前置约束：`invlists->use_iterator` 为真时不允许 `max_codes` 和 `store_pairs`；`max_empty_result_buckets != 0` 时要求 `parallel_mode == 0`（这个早停只在单线程下生效）。扫描循环里每个线程各持一个 `RangeSearchPartialResult`，用 `scan_list_func` 逐桶处理：桶号无效或桶为空就跳过，否则 `scanner->set_list(key, coarse_dis)` 后由 `iterate_codes_range` 或逐条扫描把命中写进 `qres`。

### 分派：dispatch_range_ResultHandler

`dispatch_range_ResultHandler` 是 `ResultHandler.h` 里的模板函数。宏 `DISPATCH_C_SEL` 只做一件事——实例化 `RangeSearchBlockResultHandler<C, use_sel>` 并调 `consumer.f(resb, args...)`。外层按度量选 `CMin`/`CMax`、按 `sel` 是否为空选 `use_sel` 的编译期布尔，共四条实例。和 Top-K 的分派相比，它没有按 k 分档——半径查询没有 k，所以只有这一档。

### 分块写结果：add_results

`RangeSearchBlockResultHandler::add_results(j0, j1, dis_tab)` 处理「一次给一批距离」的路径。它用 `j0` 定位该用哪个 `RangeSearchPartialResult`——注释说这有点绕，因为内层循环是数据库向量而不是查询。找到或新建 pres 后，对每个查询 i 取它的距离行 `ip_line`，遍历 `[j0, j1)` 里的每个距离，`if (C::cmp(radius, dis)) qres.add(dis, j)`。注意写进去的 id 是 `j`（列号），也就是数据库向量的序号。

### 收尾：set_lims → do_allocation → copy_result

`finalize`（omp 并行区内的单查询收尾）与 `merge`（并行区外的多线程合并）走的是同一套三步。`set_lims` 把每条查询的 `nres` 写进 `res->lims[qno]`；`do_allocation` 断言 `labels` 与 `distances` 还是空指针，然后把 lims 原地前缀化成偏移，按总数分配两块数组；`copy_result` 遍历 partial result 里的每条 `RangeQueryResult`，用 `BufferList::copy_range` 把它那段命中从分块缓冲拷到 `res->labels + res->lims[qno]` 与对应 distances。增量模式下每拷完一条查询就把 `lims[qno]` 推后，供下一个 partial result 追加。

### 半径查询的复杂度账

半径查询没有堆，扫描期的比较是 O(n) 次标量判断，命中写入 O(m) 次（m 是命中数），收尾是 O(nq + m) 的一次性分配与拷贝。空间占用是 O(m)——m 由半径与数据分布决定，不是调用方能直接控制的量。相比之下 Top-K 的空间固定为 O(nq·k)。这是选择 range_search 时最重要的成本直觉：**半径越大，结果数组越接近整库大小**，而且命中写入会挤占 cache。

<figure class="wiki-viz" data-viz="faiss-range-scale" data-kind="space-scale" data-title="半径放宽时命中数与结果数组占用的非线性增长"></figure>

## 一次操作里数据怎么变

拿 3 条查询、半径 0.3 的例子。扫描期各查询命中数分别是 2、0、4。

| 阶段 | lims 内容 | labels / distances | 说明 |
|---|---|---|---|
| 构造 `RangeSearchResult(3)` | `[0, 0, 0, 0]` | 都为空指针 | lims 被 memset 成全 0，buffer_size=262144 |
| 扫描期：`BufferList` 积累 | 不变 | 分块缓冲里按命中顺序追加 6 条 `(id, dis)` | 查询 1 命中 2 条、查询 2 命中 0 条、查询 3 命中 4 条 |
| `set_lims` | `[2, 0, 4, 0]`（下标 0..2 是计数） | 未分配 | 把每条的 nres 写进 lims[qno]，注意此时还是计数不是偏移 |
| `do_allocation` | `[0, 2, 2, 6]` | 分配 6 个 idx_t + 6 个 float | lims 从计数前缀化成起始偏移，末位 6 是总数 |
| `copy_result` | `[0, 2, 2, 6]` 不变 | 查询 0 占 `[0,2)`，查询 1 占 `[2,2)` 空，查询 2 占 `[2,6)` | 从分块缓冲线性拷到连续区间，空区间不写 |

第 3、4 步是理解 `lims` 的关键：同一个数组在 `set_lims` 后装的是「各查询命中数」，在 `do_allocation` 后变成「各查询起始偏移」，而 `lims[nq]` 始终是总数。调用方读的是后者，所以 `lims[i+1] - lims[i]` 既是命中数，也是这段区间在 `labels` 里的长度。

把这几步串成一次完整调用，数据形态一共切换四次。第一次是构造后的「全零计数态」：`lims` 是长度 nq+1 的零数组，`labels`/`distances` 为空，唯一已经确定的是 `buffer_size`。第二次是扫描期的「分散写入态」：命中不停追加进 `BufferList` 的定长块，此时有效数据散落在若干块里，`wp` 指向最后一块的写位置，而 `lims` 还什么都不知道。第三次是收尾的「集中计数态」：`set_lims` 或 `merge` 把所有 partial result 的 `qres.nres` 汇总进 `lims[qno]`，总命中数第一次成为一个已知量。第四次是「连续结果态」：`do_allocation` 把计数原地前缀化成偏移并分配两块连续数组，`copy_result` 再把分散块的命中按偏移线性拷进去。

这四个形态的切换顺序不能颠倒——必须先把所有命中都收集完、计数都汇总完，才能知道该分配多大的连续数组。这意味着半径查询不是流式的：它在扫描期可以一边算一边 append，但最终输出必须等所有线程都到齐。相比之下 Top-K 的结果缓冲区大小从一开始就是 `n*k`，可以边扫边写、随时交付。这是「变长结果」为了拿到连续内存布局而付出的同步代价。

另一个值得注意的细节是 `copy_result` 的增量模式。`merge` 在多线程合并时传 `incremental = true`，每拷完一个 partial result 就把 `lims[qno]` 往后推 `qres.nres`——于是同一条查询来自不同线程的命中会依次追加到它的区间尾部，而不是互相覆盖。而 `finalize` 的单线程路径传默认的 `false`，`lims[qno]` 保持不动。同一段拷贝代码靠一个布尔参数兼顾了「单块落位」与「多块追加」两种语义。

### 一个容易忽略的边界

`do_allocation` 开头 `FAISS_THROW_IF_NOT(labels == nullptr && distances == nullptr)` 意味着这个函数只能调一次。这也是为什么并行合并要先在所有 partial result 上累加完 `lims` 再调一次 `do_allocation`——如果在 partial result 里各调一次，第二次就会撞上这条断言。单查询的 `finalize` 用 `#pragma omp single` 保证只有一个线程执行它，同样是这个原因。

## 关键取舍

### 用分块缓冲而不是预留大数组

定长块按需追加，避免预先按「最坏情况」分配整库大小的结果区。代价是结果在扫描期是散落在多个块里的，收尾要做一次 `copy_range` 线性化——多一次内存拷贝。换来的是内存随实际命中数增长，而不是随库大小增长。

### 先计数再分配，而不是边扫边扩容

`lims` 走「计数 → 偏移」两阶段，让最终 `labels`/`distances` 是一块连续数组，调用方按偏移直接切片。若边扫边扩容重分配，会破坏连续性或付出反复搬迁的代价。代价是收尾必须知道所有 partial result 的计数才能分配——这要求并行合并有一个屏障点，不能真正流式输出。

### 半径查询不设堆

半径没有「只留 k 个」的约束，堆的门槛机制无处施展。faiss 选择让命中直接 append，代码路径比 Top-K 短得多。代价是对半径失配缺乏保护：半径过大时命中接近整库，结果数组和写入开销都失控——这个责任完全交给调用方。

### 早停旋钮只在单线程下提供

`max_empty_result_buckets` 能在连续空桶时提前收手，但它要求 `parallel_mode == 0`，与并行扫描互斥。这是用「并行度」换「稀疏区域早停能力」：想要早停就得单线程，想要并行就得放弃这个旋钮。faiss 把选择权交给调用方，而不是替他决定。

## 边界与常见误解

**误解一：以为半径查询内部也用堆维护 Top-K。** 完全不用。它走 `RangeSearchBlockResultHandler`，命中直接写 `BufferList`，没有堆、没有替换、没有 threshold。堆是 Top-K 路径专用的。

**误解二：以为 `lims` 从构造起就是偏移。** 不是。构造时全 0，扫描期装各查询命中数，`do_allocation` 才原地前缀化成起始偏移。调用方读到的必须是后者，直接拿 `set_lims` 之后的状态当偏移会读错区间。

**误解三：以为 `radius` 在 L2 和内积下含义相同。** 相反。L2 用 `CMax`，`C::cmp(radius, dis)` 是 `radius > dis`，半径是距离上限；内积用 `CMin`，是 `radius < dis`，半径是相似度下限。同一个数在两种度量下方向相反。

**误解四：以为 `do_allocation` 可以被每个线程各调一次。** 不行。它开头断言 `labels == nullptr && distances == nullptr`，只能调一次。并行合并必须先累加所有 partial result 的计数再统一分配，`finalize` 用 `#pragma omp single` 正是为此。

**误解五：以为半径查询的结果按距离排序。** 不保证。`RangeSearchResult` 的注释明说 `distances`（corresponding distances）是 not sorted——命中按扫描顺序写进缓冲，收尾只做线性拷贝，不排序。需要排序的调用方要自己排。

**误解六：以为 `radius` 在各类索引上的语义完全一样。** 方向一致，但「半径内的命中」如何产生取决于索引。flat 索引直接对全库算距离逐一判断；IVF 只探 `nprobe` 桶，且额外有 `max_empty_result_buckets` 早停与 `max_codes` 预算。同样是半径 0.3，IVF 的召回依赖粗量化器把真近邻分进了被探的桶——半径查询并不天然「精确」。

**误解七：以为 `copy_result` 每次都会推进 `lims`。** 只有 `merge` 传 `incremental = true` 时才推进，用于多 partial result 追加；`finalize` 的单线程路径用默认值 false，`lims` 不动。把这两条路径混起来看，会误以为偏移在拷贝阶段还在变。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/IndexFlat.cpp` | `range_search` | 按度量分派到 L2 / 内积 / 通用三条路径 |
| `faiss/IndexFlat.cpp` | `range_search_L2sqr` | L2 半径查询入口 |
| `faiss/IndexFlatCodes.cpp` | `range_search` | 压缩索引的解压缩半径查询路径 |
| `faiss/IndexIVF.cpp` | `range_search_preassigned` | 逐桶扫描主体，`max_empty_result_buckets` 早停 |
| `faiss/impl/AuxIndexStructures.h` | `RangeSearchResult` | `lims/labels/distances` 变长结果结构 |
| `faiss/impl/AuxIndexStructures.cpp` | `do_allocation` | lims 从计数前缀化成偏移并一次性分配 |
| `faiss/impl/AuxIndexStructures.cpp` | `BufferList` | 定长分块缓冲，命中按需 append |
| `faiss/impl/AuxIndexStructures.cpp` | `merge` | 多线程 partial result 的计数累加与增量拷贝 |
| `faiss/impl/ResultHandler.h` | `RangeSearchBlockResultHandler` | `add_results` 里 `C::cmp(radius, dis)` 命中写入 |
| `faiss/impl/ResultHandler.h` | `dispatch_range_ResultHandler` | 按度量与掩码分派，无 k 分档 |
| `faiss/utils/distances.cpp` | `range_search_inner_product` | 内积半径查询入口 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`Index.h`、`impl/AuxIndexStructures.h`、`impl/ResultHandler.h` 是本页符号的出处。
- [faiss C++ API: faiss::RangeSearchResult](https://faiss.ai/cpp_api/struct/structfaiss_1_1RangeSearchResult.html)：`lims` / `labels` / `distances` 的输出约定与内存布局说明。
- [faiss wiki: FAQ](https://github.com/facebookresearch/faiss/wiki/Faiss-indexes)：range_search 与 k-NN search 的适用场景对照。

## 与主核 / AI 的关系

主核若要支持「半径内全部命中」这类变长查询，faiss 这套「先计数、再分配、最后线性化」的流程有三个可直接借用的工程点：

1. **变长结果不要边扫边扩容。** 用分块缓冲收集、用前缀和一次性分配连续数组，既避免反复搬迁，又让调用方按 `[lims[i], lims[i+1])` 直接切片。给 agent 写返回变长结果的接口时，这个两段式是比 `vector<vector<T>>` 更可预测的形状。

2. **同一个数组承担两种语义要有明确切换点。** `lims` 在 `set_lims` 后是计数、在 `do_allocation` 后是偏移，切换点用断言「只能分配一次」钉死。接口若复用字段做多阶段状态，就得把阶段转换做成不可重复的单向操作，否则并发下会出现重复分配。

3. **旋钮的适用条件要写进契约。** `max_empty_result_buckets` 只在 `parallel_mode == 0` 下生效，faiss 用抛异常显式拒绝而非静默忽略。给 agent 设计参数时，把「这个选项和那个模式互斥」做成构造期校验，比让它运行时悄悄失效要安全得多。

4. **什么不排序也要写清楚。** 半径查询的结果按扫描顺序返回、不按距离排序，这个「不承诺」本身就是接口的一部分。主核若对外提供类似接口，应当明确标注顺序保证，避免调用方误以为拿到的是有序列表。
