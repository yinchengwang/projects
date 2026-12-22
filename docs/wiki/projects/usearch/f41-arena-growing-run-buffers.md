---
project: usearch
feature: arena-growing-run-buffers
title: arena 与 growing_buffer：一次分配多次切分
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/ram_buffers.hpp
    symbols: [growing_buffer, growing_arena, arena_allocator, caller_span_allocator, reserve_exactly, slice_, grow_, clear, reset, extend_uninitialized, a_buffer_allocator, reserved_capacity]
  - path: include/usearch/utilities/ram_device.hpp
    symbols: [ram_executor, arena_t, arena, reserve, scratch_limit_default_k, on_calling_thread, acquire]
  - path: include/usearch/dense/ram_indexes.hpp
    symbols: [carve_traversals_, carve_, tiled_fold_t, plan_insert]
  - path: test/utilities/ram_buffers.cpp
    symbols: [test_hash_set_arena_growth]
---

# arena 与 growing_buffer：一次分配多次切分

## 先讲个场景

一次 `search` 或一批 `insert` 进来，沿路上要排前沿、要记已访问、要暂存候选、要把某几行拼成一块临时区。如果这些数组各自 `new` 一块、退出时再各自 `delete`，那么一次查询就要和分配器握手十几次，而且每次握手都可能落进慢路径，还会让不同线程的暂存在堆上互相交错。`ram_executor` 为每个线程准备一张 `growing_arena`，这些数组把 `arena_allocator` 装到自己的 `growing_buffer` 上，`allocate` 只是在这张 arena 最新的 chunk 里挪一下游标：请求落到哪一块由 `chunks_` 指向的最新槽位决定，收回何时发生由 `clear()` 与 `reset()` 两个接口说清。一次调用结束，`ram_executor::reserve` 把每张 arena 倒回高水位，下一批查询接着用同一片内存，先前开出来的宽块则留给下一次复用。这份复用之所以安全，是因为倒回只改每块的长度、不搬字节，也不会有别的线程共享同一张 arena。

先看一次调用怎样倒回、切片、再倒回：

<figure class="wiki-viz" data-viz="usearch-f41-arena-lifecycle" data-kind="timeline-gantt" data-title="一次调用的时间轴：倒回、切片、使用、再倒回"></figure>

再看申不到空间时 arena 与 buffer 的两条分叉：

<figure class="wiki-viz" data-viz="usearch-f41-arena-growth" data-kind="state-diff" data-title="申不到空间时的两条分叉：arena 开新块，buffer 搬元素"></figure>

下面这张图把 `growing_arena` 的四个字段和它内部那条 `run_t` 的字节切分摆在一起看。

<figure class="wiki-viz" data-viz="usearch-f41-arena-layout" data-kind="struct-layout" data-title="growing_arena 的字段与最新 chunk 里的对齐切分"></figure>

## 一句话职责

`growing_buffer` 是一个异常的扁平动态数组：`reserve` 按 2 的幂并至少翻倍来扩张，存活元素经过移动构造搬到新块、旧块逐个析构；带 `_reserved` 后缀的接口和 `clear` 只在已预留容量内改 `size_`，不分配也不失败。`growing_arena` 是线程私有的 bump 分配器：`allocate(bytes, alignment)` 在最新的 chunk 末尾按地址对齐切出一段，不够就在它旁边新开一块至少两倍宽的 chunk，旧 chunk 连同其中的切片原位保留。`arena_allocator` 把二者接起来：容器把元素类型 rebound 后仍然落到同一张 arena 上取字节，`deallocate` 是空操作。

## 机制是什么

### 两个对象，两个扩张语义

`growing_buffer` 的三个数据字段是 `elements_`、`size_`、`capacity_`，外加一个 `[[no_unique_address]]` 的 `allocator_`。移动到新块的第一行就是 `allocator_.allocate(new_capacity)`，随后对新块中有效的 `size_` 个位置逐个 placement new 移动构造，再对旧块里的 `size_` 个元素调用析构，最后 `deallocate` 旧块，把 `elements_` 与 `capacity_` 换成新值。因此它扩张时**旧指针全部失效**是一句话能说完的，源码里也写死了 `is_nothrow_move_constructible` 与 `is_nothrow_destructible` 两条 `static_assert`：搬家过程中不能抛。

`growing_arena` 的扩张反过来：`grow_(width)` 先在 `runs_[chunks_]` 这个**空的** `run_t` 上 `reserve_exactly(width)`，成功才 `++chunks_`。旧的 `runs_[0..chunks_-1]` 完全没有被碰过，所以此前 `allocate` 返回的每一个 `std::byte*` 都还指向原来的字节。这就是“地址不动”承诺的全部依据——不是某种原地扩容技巧，而是根本不搬旧块。

### chunk 的方向是“旧在前、新在后”

`runs_` 的类型是 `std::array<run_t, max_chunks_k>`，`max_chunks_k` 取 `std::numeric_limits<std::size_t>::digits`。注释说明每个槽位的约定是“最旧在前，`chunks_ - 1` 是最新、承接下一次 bump 的那块，其余为空”。每个后来的 chunk 要求尽量达到前一个的两倍宽（`max_of(min_of(last_width * 2u, limit_ - capacity()), bytes + alignment)`，其中第二项把它压到上限以内），于是同时存活的 chunk 数目被比特位数封顶：64 位平台上最多 64 块。无需在 `runs_` 之外记录各块位置，因为 `capacity()` 就是这 `chunks_` 块的容量之和。

### 倒回与释放是两个动作

`clear()` 是复位：若有多块，先把最新一块与最旧的 `runs_[0]` 交换，再把 `runs_[1..]` 逐个 `reset()`，最后把留下的 `runs_[0]` 清 `size_`。注释说得很直白——“倒回保留最宽的块，丢掉被它超过的那些”，于是下一次 `reserve` 从上次的高水位开始，而不再从零开始重新分配。`reset()` 则对所有存活 chunk 调用 `run_t::reset()` 并把 `chunks_` 置零，释放全部字节。哪些 chunk 在存活、哪些已被丢弃，由 `clear()` 后残留在 `runs_[0]` 的那一块决定；`capacity()` 只统计前 `chunks_` 块，`reset()` 之后 arena 回到“没有块”的状态。

### 拿到 arena 分配器的是谁

`arena_allocator<value_type_, upstream_allocator_, alignment_>` 只存一个 `arena_t* arena`（为空即“拒绝一切请求”），复制交给别的容器时也只是复制这个指针、共用同一张 arena。它的 `allocate` 把 `count * sizeof(value_type_)` 与 `alignment_k` 交给 `arena->allocate`，再把返回的原始字节 `reinterpret_cast` 成 `value_type_*`；`deallocate` 什么也不做。`operator==` 比较的是 arena 指针，所以同一个 `upstream_t` 的不同 arena 上的分配器不相等，`is_always_equal` 是 `false`，而 `propagate_on_container_swap` 与 `propagate_on_container_move_assignment` 是 `true`——容器带着切片搬家时，它到的新地方必须换用那块内存所属的 arena 的分配器。代码里还有一条 `rebind`：因为 `alignment_` 是非类型模板参数，`std::allocator_traits` 的默认重绑定不适用，必须手写“上游与对齐跟着走”。

分配器的宽度与 arena 的字节无关：同一张 arena 还能同时服务不同 `value_type_` 的容器，只要各容器把自己的元素类型通过 `rebind` 挂上去，每次 `allocate` 都把 `count * sizeof(value_type_)` 换算成字节，再以各自的 `alignment_k` 对齐。`arena_allocator<byte_t>` 的 `reserved_bytes` 与 `arena_allocator<traversal_context_t>` 的 `reserved_bytes` 对齐的是同一类边界，但所用的步长不同。`ram_indexes` 里的 `carved_traversals_t` 就是一个例子：它的元素是 `traversal_context_t`，却仍绑定 `arena 0`，申请到的是元素数组，而每个上下文内部自持的 `arena_allocator<byte_t>` 从同一张 arena 切字节。

### `caller_span_allocator`：不作为的第三种来源

头文件里还有第三种分配器，它不像前两者那样会向系统要内存：`caller_span_allocator` 拿着调用方给的 `std::span<value_type_> caller_memory`，`allocate(count)` 只在 `count == caller_memory.size()` 时返回该 span 的首地址，否则返回 `nullptr`；`deallocate` 同样为空。它要求“恰好一次性分配整块 span”，把所有权明确交还给调用方。一个 `growing_arena` 以它为上游、被 `reserve_exactly` 以整个 span 作为唯一 chunk 播种后，任何后续 growth 要求的宽度都不会等于那个 span 的长度（它至少翻倍），所以这块内存永远不会被交出去两次。源码把它定义成仅用于“一块 span、一个容器”的窄场景，而不是通用分配器。

## 数据结构长什么样

先看 arena 的外壳。它没有单独的“头”，四个字段就长在对象里：一个放块数组的 `runs_`、一个记已启用块数的 `chunks_`、一个放上游分配器的 `upstream_`、一个上限 `limit_`。`runs_` 的每个槽位都是一个完整的 `run_t`，也就是一个以字节为元素的 `growing_buffer`，自带自己的指针、长度、容量与分配器；空槽位的指针为空、容量为零，但它照样存在，只是不占堆。

```text
growing_arena { runs_: array<run_t, bits(size_t)>, chunks_, upstream_, limit_ }
  runs_[0]          第一块（种子或上次倒回留下的最宽块）
  runs_[chunks_-1]  最新块，bump 游标 = runs_.back().size()
  runs_[chunks_..]  空块，不占堆
```

四者之间有一条顺着维持的关系：`chunks_` 只增不减直到倒回或释放，`runs_` 的前 `chunks_` 个槽位依次是越来越新的块，`capacity()` 等于这前 `chunks_` 块容量之和，且这个和从不超过 `limit_`。没有哪个字段记录“已分配了多少字节”，因为对 arena 来说分配出去的量就藏在各块自己的 `size_` 里，加起来就是 `size()`。也因此，两个成员函数读写的是同一组数：`clear()` 改 `runs_` 与 `chunks_` 的排列，`allocate()` 只改最后一块的 `size_`。

再看最新一块内部。它是一段连续的字节，前半段已经被历次 `allocate` 切走，末尾的游标 `size_` 指向下一片可用的起点。每次切分前先把游标对齐到所要求的边界，垫进去的字节没人用，却记在长度里。例子设上游 `malloc` 只保证 16 字节基址对齐而请求的 `alignment` 是 32：当前游标在 `base + 80`，垫入 16 字节到下一个 32 边界，再放 24 字节请求区，返回的却是 `data + size - bytes` 倒推出来的起点。

对齐用的不是“偏移量对齐”，而是把 `run.data() + run.size()` 当作绝对地址来向上取整（`divide_round_up<std::uintptr_t>(cursor, alignment) * alignment - cursor`）。注释特意写明“对齐按地址、不按偏移：上游只承诺 `malloc` 能承诺的东西”。代入上面的例子，`cursor = data + 80`，向上取到 32 的倍数得 96，`padding = 16`；`padding + bytes = 40` 若超过剩余容量，`slice_` 返回 `nullptr`，`allocate` 随即走增长分支。否则 `run.size()` 从当前值跳到 `size + 16 + 24`，返回值是 `run.data() + run.size() - 24`，即新游标往回收 24 字节，垫出的 16 字节留在请求区之前。

还有一处容易看漏：切出的片段并不总从“垫片之后”开始——返回的是 `run.data() + run.size() - bytes`，新游标却是 `run.size() + padding + bytes`。两者差的是 `padding`，也就是说请求区被放在游标抬升后的末尾，垫片在它前面。这样做的好处是只需要把 `size_` 往前推一次，不必在任何地方记录“这句从哪个偏移开始”。对读者而言，arena 里的每一段就是“上一个 `size_` 到下一个 `size_` 之间的字节”，中间可能含垫片，而段的终点就是新游标。

`arena_allocator` 这一侧还有一种“分配”是纯记账：`reserved_bytes(bytes)` 返回 `round_up_to_multiple(bytes, alignment_k)`，它不向 arena 要空间，只给出“下一段该从哪开始”的步长。`ram_indexes` 的 `carve_` 正是这样用它的——从一段已有的 `bytes_span_t` 前端按元素类型解释出一片，再把 span 的起点推进到 `reserved_bytes(bytes)` 处。这与 `growing_arena::slice_` 是两个层面的对齐：前者对齐“每段在 span 中的起点偏移”，后者对齐“缓存行与指令允许的真实地址”，只有在 span 的基址本身已按 `alignment_k` 对齐时两者才等价，源码没有做这个假设，所以真实地址对齐在任何情况下都由 `slice_` 兜底。

## 怎么实现的

### 先看 `growing_buffer` 的四条路

**查容量**。`reserve(new_capacity)` 第一句是 `if (new_capacity <= capacity_) return success_k`；否则先问 `ceil2(new_capacity) == 0`（向上取整溢出就报 `overflow_k`），再把 `max_of(reserved_capacity(new_capacity), capacity_ * 2u)` 交给 `reserve_exactly`。`reserved_capacity` 是 `max_of(ceil2(capacity), 16u)`，所以任何一次增长至少翻倍，且容量至少 16。这个“至少翻倍”就是摊还的依据：逐项 `push_back` 时，搬运总次数被总长度线性控制。

**预留但不重叠**。`reserve_exactly(new_capacity)` 一样先判 `<= capacity_`，然后就是那段搬迁循环。它在新的分配器回调返回失败后返回 `out_of_memory_k`，此前不清空任何东西。循环之后才 `annotate_container` 旧区间并 `deallocate` 旧块。源码在“新块”上先做了一次 `annotate_container(new_elements, new_elements + new_capacity, new_elements + new_capacity, new_elements + size_)`——注释说新块一开始整片都可寻址，所以先把多余部分标成不可用，等前缀逐个构造完成再打开。这和 `reset()` 里那句“先恢复整块可寻址，再还给分配器”是同一份地址消毒器契约的两头。

**失败后的状态**。`reserve_exactly` 在 `allocator_.allocate` 失败时没有动 `elements_` 与 `capacity_`。测试 `test_hash_set_arena_growth` 针对的是 arena 里的路径：它把 `ledger.byte_budget` 压到当前 `live_bytes` 后再要 `reserve(1u << 20)`，断言 `out_of_memory_k`，然后确认 `set.size()` 仍是 4096、4095 仍能 `contains`——即这张哈希表在扩张被拒后仍然完好。增长是“申请到手才切换”，不是“先搬走再申请”。

**只动 `size_` 的热路径**。`extend_uninitialized`、`push_back_reserved`、`pop_back`、`resize_reserved`、`clear` 都不碰 `capacity_`。`extend_uninitialized` 用 `static_assert(std::is_trivially_copyable<element_t>)` 保证“隐式生命周期类型”这个前提，注释说这类元素（包括 NumKong 的标量）从首次写入起获得生命周期，因此把 `size_` 往前推就等于交出一段可写的位置，不必逐个构造。`pop_back` 会对被弹出的那个对象调用析构；`resize_reserved` 在收缩时对尾部逐个析构、在扩张时用 placement new 而不分配。`clear` 用 `if constexpr (!std::is_trivially_destructible<element_t>)` 决定是否需要那趟析构循环。

### 再看 `growing_arena` 的分配与分叉

`allocate(bytes, alignment)` 只有两个出口。先看已有最新块：`if (chunks_) if (auto* slice = slice_(runs_[chunks_ - 1], bytes, alignment)) return slice;`。若返回空指针，说明这块最新 chunk 的剩余容量装不下“对齐垫 + 请求”。接着算 `last_width`（无块时为 0）和这次要开的宽度：`max_of(min_of(last_width * 2u, limit_ - capacity()), bytes + alignment)`。**这里有个容易漏的点**：当上限 `limit_` 挡在 `2 * last_width` 之前时，新块不会开到两倍，而是开到上限还允许的最大；如果连它都不够，`grow_` 里的 `if (width > limit_ - capacity())` 返回带 “Arena would pass its scratch limit” 的 `out_of_memory_k`，`allocate` 把失败折成 `nullptr`。

`grow_` 有三道门：`chunks_ == max_chunks_k` 拒绝（`out_of_memory_k`）、越过 `limit_` 拒绝（带消息）、再就是 `runs_[chunks_].reserve_exactly(width)`。最后一行才 `++chunks_`。所以失败时既没有多出一个 chunk，也没有把新块误算进 `capacity()`。`limit_ - capacity()` 在实现上假定 `capacity_ <= limit_`，而这由“每次只增长不超过余量”的检查顺着不变式保持。

`slice_` 的三行算术是全部对齐成本：算出当前末尾的绝对地址、算出到下一个 `alignment` 边界要垫的字节、比较 `run.capacity() - run.size() < padding + bytes`。有余量就 `run.extend_uninitialized(run.size() + padding + bytes)` 把游标推过去，返回 **`run.data() + run.size() - bytes`**——因为游标已经抬到了切片末尾，所以减回去才是切片的起址。这也解释了为什么没有元数据：切片的位置完全由 `size_` 推出来，不需要每个分配挂一个头。

`contains(pointer)` 顺手给了第三个出口：它逐块比较 `[data, data + capacity)`，告诉你这个指针落在哪一块里（或不在任何存活块里）。它被注释为“这一指针处的切片会被下一次倒回复用或释放”，是给调用方判断“还留在 arena 里吗”的只读查询，`tests` 并不依赖它做回收。

### 执行器如何把 arena 变成“每次调用一层”

`ram_executor` 里，`arena_t` 就是 `growing_arena<forkunion_allocator_t>`；`arenas_per_thread_` 是一个 `growing_buffer<arena_t>`，直接装对象的 `growing_buffer`，它的 `allocator_t` 与 `arena_allocator` 并不共享内存，只是各自容器。`on_calling_thread(scratch_limit)` 预留一个槽，塞进 `arena_t {forkunion_allocator_t {no_memory_domain_k}, limit_of_(scratch_limit)}`：**不探查拓扑**，只有一张给本次调用用的 arena。`acquire(topology, taken, scratch_limit)` 走另一条路：先在 `for_threads` 回调里逐线程问 `fu_local_memory_of(topology, compute_domain, &memory_index)`，得到该线程的 memory domain；随后才按线程数预留 `arenas_per_thread_`，并让第 `t` 张 arena 的 `upstream_` 是 `forkunion_allocator_t(domain)`。两处都经 `limit_of_(scratch_limit)` 把外部字节数翻成 `limit_`，`scratch_limit` 为零时落到 `scratch_limit_default_k`（`1 << 30`）。

`reserve(bytes_per_thread)` 是每次调用开头的那一下：对每张 arena 先 `clear()`（倒回、保留最宽块）再 `reserve_exactly(bytes_per_thread)`（若已无块则靠它开种子；已有块则直接返回 `success_k`）。任何一张失败就整体返回 `out_of_memory_k`。它发生在 `claim()` 之后——`claim()` 用 `held_.lock_if_free()`，并发的第二次调用拿到 `contended_k` 而不是等待——所以“倒回并复用”这件事在一个 executor 上同一时刻只有一个调用在推进。

### 调用方怎么“切”出各色暂存

`ram_indexes::carve_traversals_` 是在一页代码里能看到的完整样板：

```cpp
status_t carve_traversals_(carved_traversals_t& traversals, executor_t& executor) noexcept {
    if (status_t const rewound = executor.reserve(0); failed(rewound)) return rewound;
    if (failed(traversals.reserve_exactly(executor.size()))) return status_code_t::out_of_memory_k;
    for (std::size_t thread = 0; thread != executor.size(); ++thread)
        traversals.push_back_reserved(
            traversal_context_t {arena_allocator<byte_t, forkunion_allocator_t>(executor.arena(thread))});
    return status_code_t::success_k;
}
```

第一句 `executor.reserve(0)` 把所有 arena 倒回，第二句给“每线程一个上下文”的数组要够槽位，第三句逐个把**每张 arena 的分配器**塞进对应线程的 `traversal_context_t`。于是线程 0 的上下文里的哈希集、堆、已访问数组都从 arena 0 切，线程 1 的都从 arena 1 切；没有一张 arena 被两个线程同时 bump。`traversals` 这个数组本身来自 `arena_allocator<traversal_context_t, forkunion_allocator_t>`，它绑定的是 `executor.arena(0)`——也就是线程 0 的 arena 还会额外提供“每线程一个上下文”这个计数很小的数组。

`ram_indexes` 的 `tiled_fold_t` 构造函数则展示了在同一片 `bytes_span_t staged` 上连续切五块：`packs_`、`block_`、`ends_`、`keys_`、`maxima_`，每块都经 `carve_` 把 span 起点推进 `reserved_bytes(bytes)`。五块大小彼此独立、类型各不相同，却共用一段调用方给的缓冲。`carve_` 不调用任何分配器，只做 `elements_of<element_type_>(staged.first(bytes))` 转换，这正说明了 `arena_allocator::reserved_bytes` 是纯记账，预算与实际 bump 是分开写的。

### 分配的“地址不失效”边界

有一条链特别值得说清，也最容易写错。`growing_arena` 的分配器挂在**容器**上：容器要扩张时调的是自己的 `growing_buffer::reserve_exactly`，而它的分配器是 `arena_allocator`，所以 `allocator_.allocate(new_capacity)` 最终执行 `arena->allocate(count * sizeof(T), alignment_k)`。如果这次 arena 的**最新 chunk**不够，arena 会为它开一个新 chunk，先前切片还在旧 chunk 里、地址不动；如果最新 chunk 够，新数组就切成它的下一段，旧切片同样不动。**arena 自身从不搬动或释放任何存活切片**。

但 `growing_buffer` 这个容器把它自己的元素搬到新块了，于是指向旧数组里元素的指针失效。区别在“搬”发生在哪一层：`growing_buffer` 扩容时搬的是**它自己的元素**，指针不保；`growing_arena` 扩 chunk 时把旧块当作不可变历史留下，指针保。测试 `test_hash_set_arena_growth` 能直接印证：种子 `reserve_exactly(1024)` 后 `set.reserve(16)` 返回且 `ledger.live_bytes` 不变（种子块服务了这一请求）；`set.reserve(4'096)` 后 `ledger.live_bytes > seed_bytes` 且 `arena.capacity() > 1024`（在种子旁边多开了一块）；随后 `set.reset(); arena.clear();` 之后容量仍大于 1024——倒回保留了更宽的那块。

### 释放与倒回分别消耗什么

一次查询内部，各 `growing_buffer` 的 `clear()` 只是把 `size_` 归零（对非平凡类型顺带析构），不释放任何东西。一次查询结束，`ram_executor::reserve` 把所有 arena 倒回、只留最宽块；到 `ram_executor` 析构时，每张 arena 的 `~growing_arena` 经 `runs_` 析构，对当前的 `chunks_` 块调用 `reset()`，各自的 `upstream_` 归还字节。所以“整体释放”发生在块这一级，而“逐个回收”发生在元素这一级、由容器自己的析构负责——两者并不冲突。

最后看一个容易忽略的细枝：`growing_arena::reset` 与 `clear` 都**不会**调用切片里元素的析构函数，它们看到的只有字节。占着切片的容器必须在倒回之前把自己的活元素处理完——`growing_buffer::clear()` 对非平凡元素做的正是这件事，`arena_allocator::deallocate` 则是空操作。这也顺带解释了为什么 `arena_allocator` 对 `std::is_trivial` 的要求并不在实现里单独检查：切片返回值是 `void*` 级别，正确性由容器“先构造后析构、析构后才让 arena 倒回”的约定撑着，源码靠的是各容器 `clear` 与 `reset` 的成对。

## 一次操作里数据怎么变

用上面那条 `carve_traversals_` 开头的一小节作例，字节数字只用于说明账面，具体宽度由调用方传入。设 2 线程、`limit_` 足够大。`arena 0` 是上一个调用留下的：它保留了一块 4096 B 的最宽 `runs_[0]`，`chunks_` 为 1，`size_` 已被倒回为 0；`arena 1` 还从没开过块，`chunks_` 为 0。

```text
executor.reserve(0):
  arena 0: clear()  → chunks_ 已是 1，runs_[0].clear()，size_=0，capacity 仍 4096
  arena 1: clear()  → chunks_ == 0，直接 return
  reserve_exactly(0):
     arena 0: chunks_ != 0  → success_k，不动
     arena 1: chunks_ == 0  → grow_(0) 实际拿到宽度 0 的种子块预留
```

第二步的种子很有意思：`reserve_exactly(0)` 在 `chunks_` 为零时转给 `grow_(0)`，而 `grow_` 对宽度 0 也只是调 `runs_[0].reserve_exactly(0)`，后者因为 `0 <= capacity_` 立即返回成功并把 `++chunks_` 执行掉。于是倒回之后，“有块但一块都没分配”的 `arena 1` 成为一个合法的初始态：它的 `runs_[0]` 仍在空指针、容量零的状态，下一次 `allocate` 落进 `slice_` 失败，再走增长分支，此时 `last_width` 是 0，新宽度由 `bytes + alignment` 决定。

接着两次 `push_back_reserved(traversal_context_t{arena_allocator(executor.arena(thread))})`。`traversals` 数组自己是 `growing_buffer<traversal_context_t, arena_allocator<traversal_context_t, forkunion_allocator_t>>`，它绑 `arena 0`，元素大小按 `alignment_k` 取整：

- 第一次 `push_back_reserved` 时数组容量为零，于是触发 `reserve_exactly(2)`，从 `arena 0` 申请两块 `traversal_context_t` 大小的字节（向上取到对齐），切成第一片，数组的 `elements_` 指向它，`arena 0` 的 `size_` 前移。
- 第二次 `push_back_reserved` 直接用预留好的第二格，不再触及 `arena 0`。数组里两格的 `allocator` 各自指向 `arena 0` 与 `arena 1`：每线程上下文的分配器是构造时传进去的，线程 0 的指向 `arena 0`，线程 1 的指向 `arena 1`。

之后两个线程各自第一次想给自己要哈希表或堆时，请求才会真正落到 `arena 0` 与 `arena 1` 上，并且各自独立决定开不开新块。对 `arena 0`，它此刻既服务 `traversals` 数组又服务线程 0 的上下文，两者共用同一个 `size_` 游标，前者的片段不会因为后者的 `push_back` 而失效——后者只往游标后面写。对 `arena 1`，这次请求之前没有任何切片，它的 `size_` 仍是 0，开出来的第一块就是它的种子。这样，“同一张 arena 被两类对象共用”与“两张 arena 各自开块”就同时成立：前者靠共享的 `size_`，后者靠独立的 `chunks_`。

一次调用收尾时走向相反：各容器若能析构就析构，随后 `ram_executor::reserve` 或下一次调用开头的 `clear()` 把每张 arena 倒回。测试 `test_hash_set_arena_growth` 把这个过程写成了可断言的事件序列：种子 `reserve_exactly(1024)` 成功后记下 `seed_bytes`；`set.reserve(16)` 之后 `ledger.live_bytes` 仍等于它，说明种子块服务了请求；`set.reserve(4'096)` 之后 `ledger.live_bytes > seed_bytes`，说明在种子旁边多开了一块；把预算压满再要 `1u << 20` 被拒，存活元素一个也没少；`set.reset(); arena.clear();` 之后容量仍大于 1024，说明倒回丢掉了较小的块而留下了宽的那块。

## 关键取舍

- **扩容换地址换取简单。** `growing_buffer` 的每次扩容都是一次分配加一次搬迁，换来的是“任意时刻只有一块内存”这一简单不变式。代价是 `reserve` 必须在能看到旧指针的那层做——若业务方已经把自己元素的指针交给别人，扩容前就该先 `reserve` 到最终大小，或用 `arena` 切。
- **arena 不移动切片，但保留了旧块。** 新块至少两倍宽意味着内存消耗可能达到实际使用量的常数倍（高水位之前的那些块），由 `clear()` 丢掉被超过的块、`reset()` 全部归还来控制。换来的是 `allocate` 返回的地址永久有效，直到倒回或释放。
- **倒回保留最宽块是热路径的关键。** 下一次调用的前若干次分配很快落进这一块，不必再向 `upstream_` 要内存；测试 `test_hash_set_arena_growth` 的“倒回后只留下最宽块”就是这个语义的证据。
- **对齐算在地址上。** `slice_` 的 `padding` 可能非零，意味着 `size_` 略大于实际请求字节之和。换来的是不同 `alignment_` 的 `arena_allocator` 可以共存于一张 arena，而容器里 SIMD 内核的宽加载仍然有边界可依。
- **失败不破坏旧状态。** `reserve_exactly` 在 `allocate` 返回空后直接返回 `out_of_memory_k`，`arena::grow_` 在越界或分配失败时不 `++chunks_`；前者保住缓冲区，后者保住 arena 的 `capacity()` 与原先各切片。

## 边界与常见误解

- **清单里的“整块换新”说法与源码不符。** 选题清单写的是“容量不足就整块换新而不是原地扩，从而理解已有 run 的指针为什么不会失效”。源码里**换新的是 `growing_buffer` 自己**——它把元素搬到新块，旧指针不保；`growing_arena` 做的是“**保留旧 chunk、在最宽块后面开新块**”，切片地址不动的根因是旧块从未被搬动或释放，而不是原地扩容。两处要分开记，见 [ram_buffers.hpp](<D:/opensource-repos/vector/usearch/include/usearch/utilities/ram_buffers.hpp#L1403-L1485>) 与 [reserve_exactly](<D:/opensource-repos/vector/usearch/include/usearch/utilities/ram_buffers.hpp#L924-L943>)。
- **`arena_allocator` 的 `deallocate` 不是 bug。** 它是空操作，因为回收单位是整块 arena 的倒回与释放，不存在“归还单个切片”的操作；源码注释说得很明：“释放一个切片什么也不做，倒回才是释放”。判断指针是否被释放，要看 `arena.clear()` 或 `arena.reset()`，以及 `contains` 的结论。
- **`clear()` 与 `reset()` 对元素一视同仁。** 二者都只看见 `std::byte`，不调用任何析构。占着切片的容器必须在倒回前自己 `clear()`；`arena_allocator::deallocate` 为空也不意味着容器可以不析构就丢 —— `growing_buffer` 的成员函数逐个负责。
- **默认上限不是无限。** `growing_arena` 构造默认 `limit_ = SIZE_MAX`，但经 `ram_executor` 的 `limit_of_` 变成默认 `1 GiB`（`scratch_limit_default_k`）每线程；`limit_of_(0)` 对应默认值，不是零字节。源码里 `limit_ - capacity()` 与 `width > limit_ - capacity()` 都假定当前容量未超限。
- **`max_chunks_k` 是 `size_t` 的比特位数，不是固定 64。** 32 位平台上同时存活的 chunk 至多 32 块；这个数被“每块至少两倍宽”所封顶，所以不是一段可调参数。
- **`arena::size()` 的计数含对齐垫。** 它是所有存活块的 `run.size()` 之和，而 `run.size()` 把每次对齐前的 `padding` 也算进去了；把它当“实际请求字节之和”会低估。

## 源码落点

1. [工具缓冲头](<D:/opensource-repos/vector/usearch/include/usearch/utilities/ram_buffers.hpp#L819-L1023>)：`growing_buffer` 的四个字段、`reserve` / `reserve_exactly`、`extend_uninitialized`、`push_back_reserved`。
2. [arena 主体](<D:/opensource-repos/vector/usearch/include/usearch/utilities/ram_buffers.hpp#L1403-L1541>)：`growing_arena` 的 `runs_` / `chunks_` / `upstream_` / `limit_`，`allocate`、`slice_`、`grow_`、`reserve_exactly`、`clear`、`reset`、`contains`。
3. [两个分配器](<D:/opensource-repos/vector/usearch/include/usearch/utilities/ram_buffers.hpp#L1543-L1630>)：`caller_span_allocator`（必须恰好一次性分配调用方的 span）与 `arena_allocator`（`rebind`、`reserved_bytes`、空 `deallocate`）。
4. [RAM 执行器](<D:/opensource-repos/vector/usearch/include/usearch/utilities/ram_device.hpp#L200-L280>)：`ram_executor` 的 `arena_t`、`taxc`/`acquire` 的 memory domain、`reserve` 的倒回、`scratch_limit_default_k`。
5. [多索引切分](<D:/opensource-repos/vector/usearch/include/usearch/dense/ram_indexes.hpp#L2171-L2210>) 与 [carve_traversals_](<D:/opensource-repos/vector/usearch/include/usearch/dense/ram_indexes.hpp#L2713-L2726>)：`carve_` 与 `reserved_bytes` 的纯记账用法，和每线程上下文怎么从各自 arena 切。
6. [ram_buffers 测试](<D:/opensource-repos/vector/usearch/test/utilities/ram_buffers.cpp#L240-L279>)：`test_hash_set_arena_growth` 验证种子块服务、新块在种子旁打开、拒绝不破坏存活表、倒回只留最宽块。

## 参考

- [USearch 源码](https://github.com/unum-cloud/usearch)：以上头文件与测试的出处。
- [地址消毒器与 `annotate_container`](<D:/opensource-repos/vector/usearch/include/usearch/utilities/sanitizers.hpp>)：`growing_buffer` 在分配、构造、析构、释放四处调用它，见注释“全片可寻址先于存储归还”。
- [C++ `std::allocator_traits`](https://en.cppreference.com/w/cpp/memory/allocator_traits)：`rebind`、`propagate_on_container_move_assignment`、`propagate_on_container_swap` 的语义，解释 `arena_allocator` 为何显式重绑定并比较 arena 指针。
- [USearch 仓库](https://github.com/unum-cloud/usearch)：`ram_executor` 与 `ram_indexes` 的调用点均在此，可与本页引用的头文件对照。

## 与主核 / AI 的关系

向量库的每一次查询都要一批寿命极短的暂存：前沿、已访问集、候选重排区、打包块。把它们各自交给系统分配器，等于让热路径的延迟里混进分配器的抖动；把它们全放进一张按线程绑定的 arena，倒回成本就变成“改一个 `size_`”。这套“每线程一个 bump 区、块只增不减、释放按块”的做法同样适用于数据库的执行器、GPU 侧的内核启动与一次查询的多阶段算子——差别只在核心不符：arena 能给出的是“地址在块存活期稳定”，不能给出“任意长度字符串永不重定位”，后者仍需要容器自己的扩容策略。理解这个分工，才能既用上 `arena_allocator` 的零释放开销，又不把它当成通用对象生命周期的万能解。
