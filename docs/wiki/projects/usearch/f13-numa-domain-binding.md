---
project: usearch
feature: numa-domain-binding
title: 内存域绑定：把分片与线程钉在同一颗 NUMA 上
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/ram_device.hpp
    symbols: [forkunion_allocator, forkunion_allocator_t, no_memory_domain_k, heap_serves_, spawn, acquire, memory_domain, on_calling_thread, for_tasks, for_threads]
  - path: include/usearch/dense/ram_indexes.hpp
    symbols: [ram_indexes, emplace, build_, build_shard_, pick_home_shard_, drain_tasks_, shards_]
  - path: include/usearch/dense/ram_index.hpp
    symbols: [ram_index, vectors_allocator_, memory_usage]
  - path: include/usearch/utilities/ram_shards.hpp
    symbols: [shard_set, emplace, open_shard_generation_, rank_first_fit, rank_fewest_entries, placement_match_t]
  - path: include/usearch/utilities/types.hpp
    symbols: [status_code_t, fu_memory_domain_id_t]
---

# 内存域绑定：把分片与线程钉在同一颗 NUMA 上

## 先讲个场景

一台双路机器，两颗 CPU 各带一条内存通道。你把一千万条向量分成两片，一片交给左边那颗 CPU 的线程走，一片交给右边。若分配器只知道「new 一块内存」，操作系统可能在右路节点上给左路线程需要的页——每次游走都跨 QPI 或 UPI 取数据，延迟翻倍，带宽还被互连吃掉一半。更糟的是，等你发现这个问题想补救时，页已经散布在两边，重新绑线程并不能把页搬过来。

USearch 的做法是在**分配时**就把这件事定下来：`forkunion_allocator_t` 带一个 `memory_domain` 字段，`allocate` 时按它调 `fu_allocate_on_domain_id` 或在 Linux/FreeBSD 的 `mmap` 路径上走 `pages_allocator_t`。建分片的 `build_(memory_domain)` 把这个分配器交给分片，分片的向量、邻居表、键表都从它切出来；开新代的 `build_shard_(like)` 直接复用同代分片的 `vectors_allocator_.memory_domain`。线程侧由 `ram_executor::spawn` 在指定域附近拉起线程池，`acquire` 再按每个线程的计算域查最近的本地内存域，给每线程建一枚放在该域上的 `arena_t`。

于是「谁走哪片」不是查询时猜的：`pick_home_shard_` 比较分片的 `vectors_allocator_.memory_domain` 与线程的 `memory_domain(thread)`，相等的那片就是主场。前面几页讲的轮转 insert 决定「行怎么摊开」，这一页讲的绑定决定「摊开之后页和线程站不站在一起」。它不会自动平衡负载——域比线程多或少时都会留下倾斜，这要等重分片的 `rank_first_fit` / `rank_fewest_entries` 来收敛。

<figure class="wiki-viz" data-viz="usearch-numa-cache-hierarchy" data-kind="cache-hierarchy" data-title="内存域、分片、线程 arena 与缓存的绑定层级"></figure>

## 一句话职责

`forkunion_allocator_t` 把一片的所有存储钉到一个 ForkUnion 内存域，`ram_executor` 把每个线程及其暂存 arena 钉到最近的本地域；`pick_home_shard_` 按两者相等挑主场片，让批量任务优先走本地内存。

## 机制是什么

### 分配器带着域走，而不是调用方临时指定

`forkunion_allocator` 是个有状态的分配器：字段 `memory_domain` 是 `fu_memory_domain_id_t`，默认 `no_memory_domain_k = -1`。`allocate(count)` 先算 `aligned_bytes_`，然后分三条路：

1. `heap_serves_(bytes)` 为真时走普通 `::operator new`——机器没有域、调用方没指定、或块小于一页；
2. 若平台按 `mmap` 放置（Linux/FreeBSD 的 `linux_numa_allocator_t` / `freebsd_numa_allocator_t`），用 `pages_allocator_t{domain}` 分配，一 GiB 以上请求 hugepage，否则按基页；
3. 其余平台直接 `fu_allocate_on_domain_id(domain, bytes, &memory)`。

关键是第一条：`heap_serves_` 在 `memory_domain == no_memory_domain_k` 或块小于 `fu::ram_page_size()` 时为真。也就是说，小对象（一条邻居表的几个槽位、一小段暂存）故意走普通堆——为一小节内存映射一页再 `munmap` 反而更贵。真正需要钉住的是向量列、节点块这类大块分配。绑定不是「所有字节都在域上」，而是「值得跨页的大块在域上」。

分配器在容器 move/swap 时把域一起带走：`propagate_on_container_move_assignment` 和 `propagate_on_container_swap` 都是 `true_type`，`is_always_equal` 是 `false_type`。这样容器被搬走后仍用原域释放，不会拿 A 域的分配器去释放 B 域的页。

### 建分片时绑定，开新代时继承

`ram_indexes::emplace(memory_domain)` 调 `build_(memory_domain)`，后者构造 `forkunion_allocator_t const allocator {memory_domain}`，再 new 出一个 `index_t(kernel(), geometry_, allocator, allocator, line_bytes_)`。这里向量分配器和邻居/键分配器是同一个域的对象，因此一片内部不存在「向量在本域、邻居表在彼域」的撕裂。

开新代走 `build_shard_(like)`：它读 `like.index->vectors_allocator_.memory_domain`，用同一个域建新片，再按 `shard_capacity_` 预留。于是「每个内存域一片」这个第一代拓扑被复制到每一代——分片数不随代数变化，域归属也不漂移。塔本身在构造时只拿一个通用 `forkunion_allocator_t allocator` 用于分片表与检查点目录，那张表很小，不需要每片域。

### 线程侧的绑定：spawn 与 acquire 两步

`ram_executor::spawn(topology, threads, exclusivity, allowed, memory_domain, scratch_limit)` 先按 `memory_domain` 决定线程池在哪儿拉起：`no_memory_domain_k` 时 `created.spawn(...)`，否则 `created.spawn_near(handle, memory_domain, ...)`——把 worker 线程本身钉到该域本地的计算核心上。随后 `acquire(topology, std::move(created), scratch_limit)` 做第二步：

1. 对每个线程调一次 `for_threads`，用 `fu_local_memory_of(topology, compute_domain, &memory_index)` 与 `fu_memory_domain_id_at_index(topology, memory_index, &memory_domain)` 查出该线程计算域最近的本地内存域，记进 `domains[thread]`；
2. 按 `domains` 的顺序给每个线程建 `arena_t{forkunion_allocator_t(domain), limit}`，存进 `arenas_per_thread_`。

于是 `memory_domain(thread)` 只是读 `arenas_per_thread_[thread].upstream().memory_domain`——线程的「家」在 acquire 那一刻就定下，之后查一次就够。`arena_t` 的块一旦分配也不搬，所以游走上下文指向的暂存始终在线程本地域上。若调用方选 `on_calling_thread`，只有一枚 arena，且明确挂在 `no_memory_domain_k` 上——单线程调用不值得探测拓扑。

### 主场选择：相等才算本地

`pick_home_shard_(thread, executor)` 遍历分片，返回第一个 `shards_[shard].index->vectors_allocator_.memory_domain == executor.memory_domain(thread)` 的下标；找不到才退回 `thread % shards`。`drain_tasks_` 让每个线程先 drain 自己的主场片，再按片序帮忙 drain 其余片。这个调度的语义很窄：它只决定「从哪片开始拉任务」，不决定轮转插入落哪片，也不改变分片的容量上界。

### 倾斜从哪来

拓扑不总是整齐对应。若内存域数少于线程数，两枚线程可能查到同一个域，于是两枚线程争一个域上的带宽；若内存域数少于分片数，同一域上会挂多个分片，它们共用一个域的通道。更隐蔽的一种：分片的内存域由建片时传进来的值决定，线程的内存域由拓扑查询结果决定，若建片时传的域不是任何 worker 的本地域，那片就永远没有主场，每个线程都得跨过去——`pick_home_shard_` 退回取模，所有访问都成了跨域。

`shard_set::rank_first_fit` 与 `rank_fewest_entries` 用 `placement_match_t::same_k` 表达「目标片是否和源片同域」：打包时优先同域，拆分时先挑行数最少的片、同域优先。重分片因此能把长期倾斜收敛，但不会自动改变线程与片的初始对应关系。

<figure class="wiki-viz" data-viz="usearch-numa-domain-matrix" data-kind="matrix-grid" data-title="内存域编号、分片编号与线程编号的对应矩阵"></figure>

<figure class="wiki-viz" data-viz="usearch-numa-access-timeline" data-kind="timeline-gantt" data-title="同域与跨域两种游走路径的访问时间轴"></figure>

## 数据结构长什么样

### 一枚分配器的字段

| 字段/成员 | 类型 | 作用 |
|---|---|---|
| `memory_domain` | `fu_memory_domain_id_t` | 页从哪个域来；`-1` 表示普通堆 |
| `propagate_on_container_move_assignment` | `std::true_type` | 容器 move 赋值时把域带走 |
| `propagate_on_container_swap` | `std::true_type` | 容器 swap 时把域带走 |
| `is_always_equal` | `std::false_type` | 不同域的分配器不相等，禁止互换释放 |
| `heap_serves_(bytes)` | 私有判定 | 无域、小于一页或平台不支持放置时走堆 |
| `places_by_mmap_k` | 编译期常量 | Linux/FreeBSD 走 `pages_allocator_t`，其余走 `fu_allocate_on_domain_id` |

`aligned_bytes_` 把请求按 `default_alignment_k` 向上取整，`heap_alignment_` 在一页以上按页对齐。这一层保证「域分配」和「堆分配」在对齐上表现一致，arena 切片时不必分开处理。一页以上按页对齐还有一层含义：域分配走 `mmap` 时页本身就是映射粒度，若请求长度不对齐，下一次分配就得从同一页中间切走，既破坏局部性也让释放时的长度对不上。

### 为什么域要跟着容器走

`is_always_equal = false_type` 是个容易被忽略的决定。标准容器在 move 赋值或 swap 时，会依据 propagate  trait 决定分配器是否跟着对象走。对普通无状态分配器，两边相等，怎么搬都行；对带域的分配器，A 域的分配器不能去释放 B 域的页，所以必须让分配器随容器一起搬。USearch 在这里选择了最保守也最正确的组合：move 赋值传播、swap 传播、永不声明「总是相等」。分片本身用 `unique_ptr<index_t>` 持有、从不搬动，但分片内部的向量列与块表会被移动或交换——这条 trait 保证它们在被搬走之后仍用原域释放。

### 执行器的每线程 arena 表

`ram_executor` 持有 `arenas_per_thread_`（一线程一枚）、`threads_`（ForkUnion 线程池）、`held_`（一次只让一个调用方驱动）、`cache_bytes_per_core_`（每核私有缓存字节数）。`arena` 的 `upstream()` 就是那枚带域的 `forkunion_allocator_t`，所以 `memory_domain(thread)` 是一次数组索引加字段读取，不做系统调用。

`reserve(bytes_per_thread)` 会把每枚 arena 清空后 `reserve_exactly`，保留上一次调用开过的最宽块作为高水位——「rewinds every thread's arena」的意思不是缩小容量，而是把写指针归零、复用已分配的空间。这跟域绑定配合得很好：arena 不搬，域也就不用重绑。

### 主场与排名的表示

`pick_home_shard_` 返回的是分片下标；`placement_match_t` 是个 `enum class : bool`，只有 `other_k` 与 `same_k` 两值。`rank_first_fit(entries, match)` 在同域时返回 0、否则 1，让打包优先把源片塞到同域目标；`rank_fewest_entries(entries, match)` 返回 `2 * entries + (same ? 0 : 1)`，先按现有行数排、同域优先。两者都不读向量，只比较域号与计数。把「是否同域」编码成一个布尔排名参数，是为了让打包与拆分共用同一套 `pack` 流程——源片与目标片的Placement 只在排名函数里被比较一次，搬移动作本身完全不关心内存域。

## 怎么实现的

### 第一步：无域时退回堆

`heap_serves_` 第一个条件是 `!places_on_domains_k`——如果 ForkUnion 在当前平台只提供可移植对齐分配器，就没有「域」概念，所有分配走堆。第二个条件是 `memory_domain == no_memory_domain_k`，调用方没指定域时也不绑定。第三个条件是块小于一页：小对象不值得映射整页。这三条让「绑定」成为可选优化而不是正确性依赖——把同样的代码放到单机上跑，语义不变，只是没有 NUMA 收益。

### 第二步：大块按域分配

跨过 `heap_serves_` 的块，在 Linux/FreeBSD 上由 `pages_allocator_t` 处理：`bytes >= fu::page_size_1g_k` 时先申请 1 GiB 大页，失败再退回基页；`mapped_bytes_` 在 1 GiB 以上按 1 GiB 向上取整，因为 `munmap` 不接受部分大页，释放时只能按同样的长度还。其余平台上 `fu_allocate_on_domain_id` 直接返回域内存或 `nullptr`。

### 第三步：建片时把域交给分片

`build_(memory_domain)` 构造两枚同域 `forkunion_allocator_t`（向量列和邻居/键列各一枚），传给 `index_t` 构造函数。分片内部的 `growing_buffer`、`chunked_column` 等容器都通过 `std::allocator_traits` 重绑定到元素类型，域随 `rebind` 传递。因此绑定发生在整片的数据布局层，不是某个热路径上的一次性提示。

### 第四步：开新代复用同代域

`build_shard_(like)` 不重新查询拓扑，直接读 `like.index->vectors_allocator_.memory_domain`。新片与它的「模板片」同域，再 `reserve(bound)` 预留到 `shard_capacity_`。这一步让分片集在扩容时保持拓扑形状不变——上一页讲的分片代数由此获得「每代同拓扑」的性质。

### 第五步：线程池按域拉起

`spawn` 的 `memory_domain` 参数决定 `spawn` 还是 `spawn_near`。若给了具体域但机器上没有本地计算核心，`spawn_near` 返回 `invalid_argument_k`，`dispatch_status` 把它转成 USearch 的 `status_code_t::invalid_argument_k`——绑定失败是显式错误，不是静默退回任意域。

### 第六步：acquire 给每线程定家

`acquire` 先 `for_threads` 跑一次查询，把每个线程的 `compute_domain` 翻译成本地 `memory_domain`。`fu_local_memory_of` 查「这个计算域附近的内存域编号」，`fu_memory_domain_id_at_index` 再把编号变成 ID。若任一步失败，对应 `domains[thread]` 留成 `no_memory_domain_k`，那枚 arena 之后走堆。查询成功后按 `domains` 顺序 push arena，域逐一落在对应线程上。

### 第七步：热路径只查一次数组

游走时 `drain_tasks_` 对每个任务调 `pick_home_shard_(thread, executor)`，它读一次 `memory_domain(thread)` 即一次数组索引，再逐片比较 `vectors_allocator_.memory_domain`。分片数通常等于域数，比较次数很小。找到主场就先 drain 它，找不到才取模——取模分支意味着这片没有本地线程，访问会跨域。

### 第八步：缓存字节也从拓扑来

`smallest_cache_bytes_per_core(topology)` 遍历所有计算域，取各域声明的最小每核缓存字节数。`refine_config_t::cache_bytes` 为零时，分片索引拿执行器的这个值作为每核缓存预算，进而决定 hub 数与邻域容量。缓存大小与域绑定一起来自同一次拓扑采集，避免「页在本地但算法按另一台机器的缓存 sizing」。

### 第九步：重分片按域排名

`rank_first_fit` 与 `rank_fewest_entries` 把「同域」编码进排名：`placement_match_t::same_k` 得 0 或 1 的加成。`shard_set::pack` 在打包时按排名把源片塞进目标，域匹配优先；拆分时按行数最少优先、同域加分。这样即使初始绑定有倾斜，重分片也能把数据往对的域上挪。

### 第十步：失败与回退

`spawn`  unsupported、`acquire` 的 `out_of_memory_k`、`fu_local_memory_of` 失败——都会在 `expected` 里返回具体状态，绝不把「没绑上」伪装成成功。唯一的静默回退是 `no_memory_domain_k` 本身：它是合法的「就用堆」，语义上不是失败，而是单机或未指定域时的正常路径。

## 一次操作里数据怎么变

设机器有两个内存域 D0、D1，线程池两枚线程 T0、T1，分片两片 S0、S1，各自绑定 D0、D1。批量插入 4 行，执行器持有者线程为 T0：

| 步 | 动作 | T0 主场 | T1 主场 | 数据落点 | 内存访问 |
|---|---|---|---|---|---|
| 0 | 建片：`emplace(D0)`、`emplace(D1)` | — | — | S0→D0，S1→D1 | 页按域映射 |
| 1 | `spawn(topology, 2, ..., D0)` 起池 | D0 附近核心 | D0 附近核心 | — | 线程本身在 D0 |
| 2 | `acquire` 查本地域 | `memory_domain(0)=D0` | `memory_domain(1)=D0`（若 D1 无本地核） | arena0→D0，arena1→D0 | 暂存按域放置 |
| 3 | 插入轮转 4 行 | — | — | 行 0、2→S0；行 1、3→S1 | 接线按目标片 |
| 4 | `drain_tasks_`：T0 从 S0 开始 | S0（同域） | S0（与 S1 都不同域？否：T1 也在 D0，S0 同域） | T0 先拉 S0 任务 | S0 本地 |
| 5 | T1 帮 drain S1 | — | 无主场（S1 在 D1）→ `thread % 2 = 1` | T1 拉 S1 任务 | S1 跨域 |

第 2 步是倾斜的来源：两枚线程查到的本地域都是 D0，`memory_domain(1)` 不是 D1。第 5 步里 S1 没有同域线程，`pick_home_shard_` 只能退回取模，T1 访问 S1 就跨了域。这不是代码错误——拓扑决定了 D1 没有可用 worker 核，绑定再正确也无济于事；此时要么减少 S1 的分片，要么让线程在 D1 上再起一组。

再补一个域比线程多的反向场景：机器有三个内存域 D0/D1/D2，但只起了两枚线程。`acquire` 查到 T0→D0、T1→D2，中间 D1 上挂着分片 S1。无论 T0 还是 T1，都没有人把 D1 当家，`pick_home_shard_` 对 S1 一律走 `thread % shards` 的回退。分片所在的页确确实实钉在 D1，线程也钉在 D0/D2，两者都「绑对了」，但彼此不相邻——这就是图二矩阵里那格空格的含义：域比线程多时，多出来的域没人负责，倾斜表现为「总有一片是客场」。要消掉它只能让线程布局覆盖那些域，光改分配器或光改调度都不够。

### 为什么不靠运行时补救

假设一开始用了普通 `operator new` 建片，页随第一次触摸散布到两边；之后即使把线程绑到 D0，OS 也不会自动把已分配的页迁到 D0。要补救就得 `mbind` 或重建索引。分配时绑定绕开了这整类问题：页第一次落位就在目标域，之后不再搬。代价是域必须在建片前确定，运行时改不了——这与上一页「几何构造后冻结」是同一种取舍。

### 换分配器会怎样

如果把 `forkunion_allocator_t` 换成 `std::allocator<byte_t>`，`build_(memory_domain)` 里的 `memory_domain` 参数就没地方传，`vectors_allocator_.memory_domain` 这一字段消失，`pick_home_shard_` 无法比较域号，只能一律走 `thread % shards`。分片数、轮转逻辑、归并逻辑都不变，但「同域优先」的调度与重分片排名全部失效——**绑定是分配器的属性，不是线程调度器能事后补上的**。这正是图一里"换一个分配器就白绑了"的含义。

## 关键取舍

**绑定时机 vs 灵活性。** 在 `allocate` 时定域，换来页一次落位、热路径不搬页；代价是域必须建片前决定，想改只能重建或重分片。单机上退化成堆分配，语义仍然正确。

**大块按域、小块走堆 vs 全部按域。** `heap_serves_` 让一页以下的小块继续用普通堆，省下一次映射一次 `munmap` 的开销；代价是这些小块不保证本地——但它们本来就是短命暂存，跨页访存成本比映射成本小得多。

**每线程 arena vs 共享暂存。** 一线程一枚 arena 消除了跨核争用，且 arena 跟着线程的域走；代价是内存按线程数线性增长，上限由 `scratch_limit_default_k`（1 GiB）压住。

**主场优先 vs 严格均衡。** `pick_home_shard_` 只保证「从本地片开始拉任务」，之后照样帮 drain 其他片；若一片没有同域线程就退回取模。它换来了本地性优先，但负载不一定均匀——均匀由轮转与重分片负责。

## 边界与常见误解

**误解一：以为所有字节都钉在域上。** 不是。`heap_serves_` 在小于一页或未指定域时走普通堆；绑定针对的是向量列、节点块这类大块。

**误解二：以为 `memory_domain` 是调用时参数。** 不是。它是分配器的字段，建片时写进 `forkunion_allocator_t`，之后随容器 move/swap 传播；查询时只是读这个字段。

**误解三：以为 `spawn(memory_domain)` 会顺带绑内存。** 不会。它只把 worker 线程拉到该域附近的核上；内存域由随后 `acquire` 给每线程 arena 选的 `forkunion_allocator_t` 决定。两步缺一不可。

**误解四：以为 `pick_home_shard_` 是负载均衡器。** 不是。它按域号相等挑「主场」，找不到才取模；均匀来自轮转路由与重分片排名，不来自这一行比较。

**误解五：以为域比线程少就一定出错。** 不是。两枚线程可查到同一本地域，两者都把那域当主场，只是共用带宽；若某片所在域没有任何 worker 本地，那片才永远没有主场，访问全靠跨城。

**误解六：以为换一个普通分配器还能保留绑定。** 不能。没有 `memory_domain` 字段，`pick_home_shard_` 的比较与 `build_shard_` 的域继承都无从谈起；分片拓扑看起来一样，实际全走堆，绑定信息彻底丢失。

**误解七：以为 `no_memory_domain_k` 表示失败。** 不表示。它是「无 NUMA 或调用方未指定」的合法状态，`heap_serves_` 据此走堆，是设计中的正常回退，不是错误码。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/utilities/ram_device.hpp` | `forkunion_allocator` / `heap_serves_` | 带域分配器：大块按域、小块走堆 |
| `include/usearch/utilities/ram_device.hpp` | `spawn` / `acquire` / `memory_domain` | 线程池按域拉起，每线程 arena 定家 |
| `include/usearch/dense/ram_indexes.hpp` | `emplace` / `build_` / `build_shard_` | 建片绑定与开新代域继承 |
| `include/usearch/dense/ram_indexes.hpp` | `pick_home_shard_` / `drain_tasks_` | 按域相等挑主场、批量任务调度 |
| `include/usearch/utilities/ram_shards.hpp` | `placement_match_t` / `rank_first_fit` / `rank_fewest_entries` | 重分片时的同域优先排名 |
| `include/usearch/utilities/types.hpp` | `status_code_t` | 域绑定失败的状态码 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`utilities/ram_device.hpp` 的域分配器与执行器、`dense/ram_indexes.hpp` 的主场选择。
- [ForkUnion 项目](https://github.com/unum-cloud/forkunion)：`fu_allocate_on_domain_id`、`fu_local_memory_of` 等拓扑与放置 API。
- [Linux NUMA 内存策略](https://www.kernel.org/doc/html/latest/admin-guide/mm/numa_memory_policy.html)：域放置所依赖的底层内存策略。
- [USearch 并发调用说明](https://github.com/unum-cloud/usearch/blob/main/include/usearch/README.md)：分片与执行器关系的官方描述。

## 与主核 / AI 的关系

主核做缓冲区管理时会把页与 worker 绑定在同一 socket 上；这一页给出三条可迁移的工程约束。

**第一，绑定要在分配时完成。** 域是分配器的字段而不是调用参数，线程绑定与页绑定在 `acquire` 里一次性配齐；事后补救要迁移已分配的页，代价高得多。

**第二，局部性是调度提示而非正确性依赖。** `pick_home_shard_` 找不到主场就退回取模，算法仍然正确，只是慢；把 NUMA 优化做成「绑不上就报错」反而降低可用性。

**第三，把拓扑与算法参数同源采集。** 每核缓存字节数来自同一次 `fu_topology` 扫描，refine 的缓存预算不再靠拍脑袋——AI 工程里做并行算子时，线程布局、内存布局与分块大小也应来自同一份拓扑事实。
