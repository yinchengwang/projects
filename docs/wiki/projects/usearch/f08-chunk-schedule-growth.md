---
project: usearch
feature: chunk-schedule-growth
title: 容量增长：1024 行起步的倍增分块
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/ram_buffers.hpp
    symbols: [chunk_schedule, chunk_schedule_spanning, chunked_column, chunked_matrix, location_t, locate, nodes_before, nodes_in, chunks_for, doubling_chunks_k, doubling_nodes_k, cover, cover_, capacity, max_chunks_k]
  - path: include/usearch/dense/ram_index.hpp
    symbols: [chunk_schedule_t, max_node_count_k, reserve_capacity_t, reserve, capacity, memory_usage, capacity_claim_t, claim, release_capacity, create_next_chunk, vet_growth_, refill_unpublished_, claim_capacity, remaining_capacity_, ceiling_nodes_]
  - path: include/usearch/dense/types.hpp
    symbols: [geometry_t, connectivity_t]
  - path: include/usearch/utilities/ram_tables.hpp
    symbols: [keyed_nodes]
---

# 容量增长：1024 行起步的倍增分块

## 先讲个场景

你要往一个图索引里灌入上千万个向量，但事先并不知道最终会有多少。最朴素的做法是开一块足够大的连续数组，可「足够大」是多少？开小了中途要扩容，而扩容意味着把已经写好的几百万行整体搬到新地址——图里每条边的邻居槽存的是节点 ID，节点位置一变，所有指针都要跟着改，读者正在走的边可能瞬间失效。开大了又浪费内存，几百万行的空间可能一直空着。

usearch 走的是另一条路：它把节点存储切成一串**永不搬家的块**。第一块只有 1024 行，随后每块按 2 的幂翻倍——2048、4096、8192……一直长到 8,388,608 行（也就是 2^23）的「成熟块」，之后每块都保持这个尺寸。每个节点由「块号 + 块内偏移」唯一定位，一旦写入，这个地址就固定不动；扩容只是分配一个新块、把目录里的一个空指针填上去，旧块里的字节一个都不用碰。于是一次插入撞上容量上限时，代价不是「复制几百万行」，而是「分配一个新块、发布一个指针」。

这里还藏着一个容易误解的点：`reserve` 并不预先把所有内存铺好，它只是**提前把空间资格备好**——把容量计数器往前推、让后续的 claim 不必触发增长，但真正的块仍是第一次需要时才分配。这一页就把这条「1024 行起步、倍增分块、地址不变」的增长骨架拆开：块尺寸为什么是这样一条阶梯，`locate` 怎样用一次位运算算出节点落在哪块，容量计数器怎样选出唯一的增长者，失败时又怎样原样回滚而不丢数据。

<figure class="wiki-viz" data-viz="usearch-capacity-block-ladder" data-kind="space-scale" data-title="1024 行到 838 万行的分块尺寸阶梯"></figure>

## 一句话职责

`chunk_schedule<10, 23>` 定义了索引所有按节点 ID 寻址的列（向量、范数、邻居表、键表）共用的增长日程：块从 2^10=1024 行翻倍到 2^23=8,388,608 行，之后保持成熟块尺寸；`locate` 把节点 ID 闭式映射成「块号 + 块内偏移」，使节点地址一旦分配永不移动；`chunked_column` / `chunked_matrix` 用一张永不重分配的指针目录管理这些块，`create_next_chunk` 在容量不足时分配并发布新块，`reserve` 只是提前把容量资格备好而非真正铺满内存。

## 机制是什么

### 它解决什么

**把「扩容」从搬数据变成加指针。** 传统动态数组扩容要分配更大的连续区、复制全部元素、再释放旧区，代价随已写入节点数线性增长。倍增分块把存储拆成一系列独立的块，扩容时只分配一块新的、在目录里发布它的地址。旧块原封不动，因此在旧块里写入的节点地址永远有效——这对图索引至关重要，因为邻居表存的是节点 ID，游走时通过 `locate` 把 ID 翻译成块内地址，只要翻译规则不变，ID 就永远指向同一行。

**让扩容次数变成常数级。** 块尺寸按 2 的幂翻倍：前 14 块覆盖 1024 到 8,388,608 行的倍增区间，之后每块都是 838 万行。这意味着从 0 长到上亿节点，倍增阶段只需要十几次分配，之后每增加 838 万节点才分配一块。分配次数关于节点数是对数级乃至线性的低斜率，而不是每次扩容都付全额代价。源码注释把这件事写得很清楚：「doubling chunks give closed-form prefix sums, so `locate` is one `bit_width` plus a few adds」——倍增块带来闭式前缀和，定位只是一次位宽计算加几次加法，便宜到可以放进每一次游走跳转。

**把并发增长收敛成单一路径。** 容量状态由一个 `remaining_capacity_` 计数器表达：谁把它从非负减到负，谁就被选为增长者，独占运行 `create_next_chunk`；其他线程等待计数器变化后重试。增长者根据 acquire/release 配对，既是互斥机制也是新块的发布通道——读者只有在某个节点通过水印变得可见后才会触达它所在的块，这条链经过同一组原子量，因此块指针的发布对读者可见。

### 它不解决什么

它不提供「预留即占用」的语义：`reserve` 之后 `memory_usage()` 会把预留的行算进去，但物理块可能还没分配，真正的分配推迟到第一次需要该块时（或增长/加载路径里）。它也不允许缩容：`reset` 释放全部块，但单个块永不回收，删除节点更不被支持——`remove` 被显式 delete，为的就是简化并发管理。它不保证每次增长都恰好补上请求的缺口：`create_next_chunk` 按块整块分配，一次增长可能给出比缺口更多的行，多出来的进入 `remaining_capacity_` 供后续 claim 使用。它也不校验几何是否合法——那是 `vet_growth_` 在第一次增长时做的事，构造函数故意不分配、不校验，把失败都推迟到第一次真正需要存储的地方。进一步说，它不负责把已删除的节点回收成可复用的槽：`remove` 被显式删除，节点一旦认领就不会归还身份，被释放的只是「认领后放弃写入」的容量资格，而不是已写入的节点。它也不承诺目录里的块永远常驻：单线程 `reset` 会释放所有块，但那是一次整体清空，不属于增长机制本身。

### 上下游是谁

- **日程定义**：`chunk_schedule<first_nodes_log2_, slab_nodes_log2_>` 在 `utilities/ram_buffers.hpp`，dense RAM 索引实例化为 `chunk_schedule<10, 23>`，注释直接点明「1'024 rows first, doubling up to 8'388'608-row slabs」。
- **列存储**：`chunked_column` 存标量列（范数、键），`chunked_matrix` 存定宽行（向量、邻居表），两者的 `cover` / `cover_uninitialized` 分配并发布缺失的块。
- **容量协议**：`claim_capacity`、`release_capacity`、`create_next_chunk`、`remaining_capacity_`、`ceiling_nodes_` 在 `dense/ram_index.hpp`，负责增长者选举与回滚。
- **预留入口**：`reserve_capacity_t` 与 `reserve` 把「至少能装多少」翻译成一次 claim/release 往返，其中 ceiling 只能降低不能抬高。
- **键侧联动**：`keyed_nodes` 用同一份日程与最大节点数，其块随索引块一起增长，保证「每个节点的键」与「每个键的节点表」和行同寿。

## 数据结构长什么样

一套日程用两个编译期常量描述：`first_nodes_log2_ = 10` 表示第一块 2^10=1024 行，`slab_nodes_log2_ = 23` 表示成熟块 2^23=8,388,608 行。由此派生三个关键量：

- `doubling_chunks_k = 23 - 10 + 1 = 14`：倍增阶段的块数（第 0 块到第 13 块）。
- `doubling_nodes_k = 2^(23+1) - 2^10`：倍增阶段覆盖的节点总数，用 64 位表示，因为一段日程跨越的节点数可能超过 32 位 `size_t` 的寻址范围。
- `max_chunks_k = schedule::chunks_for(max_node_count_k)`：目录能容纳的块数上限，dense 索引的 `max_node_count_k = 2^32 - 2`（全 1 的 ID 是哨兵，永不发放）。

块的尺寸阶梯如下（倍增阶段按 2 的幂，之后恒定）：

| 块号 | 块尺寸（行） | 累计可寻址节点（含该块） |
|---|---|---|
| 0 | 1,024 = 2^10 | 1,024 |
| 1 | 2,048 = 2^11 | 3,072 |
| 2 | 4,096 = 2^12 | 7,168 |
| 3 | 8,192 = 2^13 | 15,360 |
| 4 | 16,384 = 2^14 | 31,744 |
| 5 | 32,768 = 2^15 | 64,512 |
| 6 | 65,536 = 2^16 | 130,048 |
| 7 | 131,072 = 2^17 | 261,120 |
| 8 | 262,144 = 2^18 | 523,264 |
| 9 | 524,288 = 2^19 | 1,047,552 |
| 10 | 1,048,576 = 2^20 | 2,096,128 |
| 11 | 2,097,152 = 2^21 | 4,193,280 |
| 12 | 4,194,304 = 2^22 | 8,387,584 |
| 13 | 8,388,608 = 2^23 | 16,776,192 |
| 14+ | 8,388,608（成熟块） | 每块再加 838 万 |

注意第 0 块的 1024 行不是「起步容量」的空谈：构造函数完全不分配，第一次增长 `create_next_chunk(1024)` 时才把它 cover 出来。所谓「1024 行起步」指的是第一块被首次分配时的大小。

`locate` 是全页最核心的闭式映射。倍增阶段用一个偏置技巧：把节点 ID 加上第一块尺寸 `2^10`，偏置后数值的最高有效位就编码了块号——`chunk = bit_width(biased) - 1 - first_nodes_log2_`，块内偏移是 `biased - bit_floor(biased)`。超过倍增区后走平坦路径：`flat = node - doubling_nodes_k`，块号是 `doubling_chunks_k + (flat >> 23)`，偏移是 `flat & (2^23 - 1)`。 inverses 由 `nodes_before(chunks)` 给出，它是 `locate` 的前缀和：倍增阶段是 `2^(10+chunks) - 2^10`，之后是 `doubling_nodes_k + (chunks - doubling_chunks_k) << 23`。

```cpp
using chunk_schedule_t = chunk_schedule<10, 23>;
// 每块的「行」列宽由 geometry 固定：向量 padded_row_values 行、邻居 connectivity 行
// 目录本身是 std::array<value_t*, max_chunks_k>，永不重分配
```

### 为什么块尺寸是 2 的幂

幂次让 `locate` 只需位运算：`bit_width`、`bit_floor`、移位与掩码替代了除法或二分查找。游走每跳都要把节点 ID 翻译成向量地址与邻居行地址，这个翻译若用除法会拖慢热路径；用位运算则只需几个周期。代价是块尺寸只能离散跳跃——请求 3000 行会一次拿到 1024+2048=3072 行的前缀，多出的 72 行进入剩余容量，供后续 claim 使用。

<figure class="wiki-viz" data-viz="usearch-capacity-stair-curve" data-kind="curve-plot" data-title="节点数与已分配块数的阶梯曲线"></figure>

### 列的两种形态：标量列与定宽行矩阵

`chunked_column` 存每个节点一个标量值（如范数 `vector_norms_t`、键哈希位），`operator[]` 按 `location_t` 或节点 ID 索引；`chunked_matrix` 存每个节点一行定宽值（向量标量、邻居 ID），`operator[]` 返回行首指针 `rows + offset * columns_`。两者共享同一份日程，因此同一个 `location_t` 能同时定位向量块、范数块、邻居块与键块。矩阵的行宽由第一次 `cover` 固定——这一性质正是下一页 `geometry_t` 冻结机制的物理基础：向量行的列宽、邻居行的槽数在第一次覆盖时写入 `columns_`，之后所有块都按这个宽度分配。

### 哨兵与末尾块的特殊处理

`max_node_count_k = 2^32 - 2` 让全 1 的 `node_id_unknown_k` 永远是哨兵，任何 claim 都不会发放到它。增长到最后一块时，`create_next_chunk` 会 `added_capacity -= 1`，为哨兵留出一个永不发放的行。邻居行用 0xFF 填充（`cover` 的 `fill=0xFF`），使得空槽读作 `node_id_unknown_k`，短行的尾槽作为终止符——于是不需要额外存储每行的邻居计数。

## 怎么实现的

### 第一步：构造期零分配

`ram_index` 的构造函数只把 `geometry_`、`kernel_`、分配器与预取器存进成员，不调用任何 `cover`。注释明确写「Nothing is allocated: a malformed geometry or a kernel the dtype's kits cannot finalize is refused at the first growth」。这样做的好处是：建一个索引对象几乎零成本，配置错误也不会在构造时抛出难以定位的失败，而是在第一次增长处集中暴露。

### 第二步：reserve 只推资格，不铺内存

`reserve(reserve_capacity_t)` 先 `store_min` 降低 ceiling（竞速的 reserve 保留最低的天花板），然后进入循环：当前 `capacity()` 已达标就直接返回；否则从已认领行数算到请求的差额，调用 `claim_capacity(claim_rows)`，紧接着 `release_capacity(claim_rows)`。关键在注释：「a deficit that fits in the free rows is granted without a growth and released, forever. Only a claim crossing the free rows elects a grower, and one growth covers it」——缺口若落在已有空闲行内，claim/release 往返不触发增长；只有跨过空闲区的那一次 claim 才选出增长者，一次增长覆盖整个请求。`reserve` 返回的 capacity 只是提示，因为每个 claim 仍会按需增长。

### 第三步：claim 用计数器符号选增长者

`claim_capacity(count)` 先校验 `count <= ceiling_nodes_`，然后无条件 `fetch_sub(count)` 减 `remaining_capacity_`，用减法前后的符号判定发生了什么：

- 旧值非负、新值为负：这恰好是跨越零的那次减法，当前线程成为增长者。它调用 `create_next_chunk(-new_remaining_capacity)`，只补亏损部分；若失败就把 `count + added_capacity` 加回计数器并返回的失败状态；成功则 `last_allocated_id_.fetch_add(count)` 发放认领起始行，再把新增容量 `store_add` 回计数器。
- 新值非负：空间已足够，直接 `fetch_add` 推进 `last_allocated_id_` 返回。
- 新值仍为负：其他线程正在增长，本线程回滚自己的减法并等待计数器变化后重试（`wait_type_` 的带上限监控等待，超时也重新轮询）。

`old >= 0 && new < 0` 中的 `old == 0` 是 load-bearing 的：容量可能恰好停在零，若写成 `old > 0` 就没人被选为增长者。

### 第四步：create_next_chunk 整块覆盖

增长者进入 `create_next_chunk(minimal_capacity)`，先跑 `vet_growth_`（内核是否被 dtype 的 kit 支持、维度非零且能被每存储值维度整除、连通度是 2 的幂），再循环到补足最小容量：

1. `hosted_rows = nodes_before(chunks_count_)`：当前已发布块覆盖的行数。
2. 若 `chunks_count_ == max_chunks_k` 或 `hosted_rows >= ceiling_rows`，返回 `overflow_k`（连同已增加的行数，调用方要把它们还回计数器）。
3. `covered_rows = nodes_before(chunks_count_ + 1)`：下一块发布后的累计行数。
4. 依次 `vectors_.cover(covered_rows, padded_row_values(geometry_))`、`norms_.cover`（仅当 `stores_norms()`）、`neighbors_.cover(covered_rows, geometry_.connectivity, 0xFF)`、`keyed_.cover(covered_rows)`。任何一步失败就返回已增加行数与失败状态。
5. `added_capacity += min(nodes_in(chunks_count_), ceiling_rows - hosted_rows)`，然后 `++chunks_count_`。跨越 ceiling 的块只认领 ceiling 以下的行。
6. 若 `chunks_count_ == max_chunks_k`，`added_capacity -= 1` 给哨兵留位。

注意四列的 cover 是按同一 `covered_rows` 前缀调用的：块总是整块整块地出现，向量、范数、邻居、键四列同步增长，不会出现某列缺块的不一致状态。

### 第五步：cover 的发布协议

`chunked_column::cover_` 遍历需要的新块，对每个空目录槽：分配 `nodes_in(chunk)` 个元素、按值类型零初始化或用分配器构造，然后用 `compare_exchange_strong(null, fresh, release, acquire)` 发布。若发布失败（别的线程抢先），就把自己分配的块释放掉——目录里的指针永远是单播的，不存在两个有效块争用同一槽。`chunk(index)` 用 acquire 加载目录指针，读者只有在节点可见后才会走到这一步，因此 acquire 与发布侧的 release 配对，保证看到指针就看到块内容。`capacity()` 从目录头部扫描连续非空槽，返回 `nodes_before(chunks)`——已发布块永远是前缀。

### 第六步：capacity 的双计数器视图

`capacity()` 返回「已认领行 + 剩余空闲行」：`claimed_entries` 来自 `last_allocated_id_`，`unclaimed_rows` 来自 `remaining_capacity_`（取正值，因为负值表示有增长者正在补亏损）。先读 release 侧、后读认领侧的顺序是 load-bearing 的——`release_capacity` 会先缩减认领计数再释放容量，读者看到的是偏保守的下界，正好适合 `reserve` 的比较。

### 第七步：release 先缩认领再放容量

`release_capacity(count)` 先把 `last_allocated_id_.store_sub(count, release)`，再处理 `remaining_capacity_`：在计数器非负时用 `fetch_add_if_at_least(released, released, release)` 归还；若为负（有增长者），先等待到非负再归还。先减认领计数再放容量，保证读者用 acquire 同时看到两者时不会高估。floor 参数设为 `released` 本身，使 `observed + count >= count` 恰好 admit 所有非负计数器而拒绝所有负值，避免把计数器从负推回正时误选出第二个增长者。

### 第八步：失败回滚不丢数据

三个失败点都被覆盖：ceiling 或目录溢出在计数 dance 之前就被拒绝（不增长、不污染计数器）；cover 分配失败时 `create_next_chunk` 返回已增加行数，调用方把它们加回 `remaining_capacity_`，已发布的块保留为前缀（不会泄漏也不会被孤立）；claim 失败时 `capacity_claim_t` 的析构函数调用 `release_capacity` 自动归还——这是 RAII 的两面：消费过的 claim 置零后析构什么也不做，未消费的 claim 死亡时把行还回去，因此一个中途放弃的批量事务不会让容量计数器永久缩水。

### 第九步：已写入节点的地址为何不变

`locate` 是纯函数，只依赖节点 ID 与编译期日程，不依赖已分配块的数量。节点 5000 在第 3 块（8192 行块）的偏移，无论目录里现在是 4 块还是 40 块，算出来的结果都一样。块一旦发布，目录槽里的指针不再改写，块内容只通过 `operator[]` 就地写入。因此插入新节点不会影响旧节点的向量地址与邻居行地址，游走中缓存的行指针也不会因为扩容而失效——这正是分块方案对图索引最重要的保证。

### 第十步：预备块与加载路径

`load_plan_t` 走的是特殊路径：它用 `cover_uninitialized` 把目标块铺成未填充状态，再通过普通 claim 协议认领行，最后用 `refill_unpublished_` 把未写行重置为零向量和 0xFF 邻居。这样加载一批节点时若中途失败，那些被 cover 的块保持「像增长留下的那样」，下一次增长会重新填充它们，不会留下半初始化的脏行。`load` 路径与增长路径共用同一套 claim/release 协议，所以并发的 reserve、insert、load 会争用同一个增长者选举，不会各自铺一套块。

### 第十一步：为什么 reserve 不铺满内存

如果 `reserve(1000万)` 真的立刻分配 1000 万行，调用方就要为「也许用不到」的空间付钱，而且分配失败会在 reserve 处一次性爆发。usearch 把 reserve 定义成「资格预留」：它只把 ceiling 降下来、把 capacity 资格通过 claim/release 确认一遍，物理块仍按增长日程逐块分配。源码注释直说 reserve 是 hint，插入自己会按需增长（`cpp/README.md` 也写「the calling thread; inserts grow on demand anyway」）。代价是 `reserve` 之后第一次插入仍可能触发分配并分摊一次失败，但换来了「预留不必立即兑现」的灵活性。

### 第十二步：块尺寸阶梯的实际意义

把阶梯画出来就能理解「扩容次数是常数级」：从 1024 到 8,388,608 行只经过 14 个倍增块，此后每个成熟块再装 838 万行。即使索引长到 2^32 行（约 42 亿），目录也只需约 500 个指针。相比之下，若用固定 1024 行的小块，同样规模需要 400 多万次分配；若用翻倍连续数组，则要反复复制几十亿行。倍增分块把「分配次数」压到对数级、把「每次分配的代价」压到常数级，两者相乘才是这条日程的真正价值。

<figure class="wiki-viz" data-viz="usearch-capacity-grow-flow" data-kind="flow-chart" data-title="满载插入、有空位插入与扩容失败的三种走向"></figure>

## 一次操作里数据怎么变

以「索引已有 1000 行、插入 100 行」为例：

| 步 | remaining_capacity_ | last_allocated_id_ | 块目录 | 发生了什么 |
|---|---|---|---|---|
| 0 | 24（1024 - 1000） | 1000 | 块 0 已发布（1024 行） | 初始状态 |
| 1 | 24 - 100 = -76 | 1000 | 不变 | claim 无条件减计数器，旧值 24 ≥ 0、新值 -76 < 0，本线程当选增长者 |
| 2 | -76 | 1000 | 不变 | `create_next_chunk(76)` 先过 `vet_growth_`，算 `covered_rows = nodes_before(1) = 3072` |
| 3 | -76 | 1000 | 块 1 发布（2048 行） | 四列 cover 同步完成，`added_capacity = 2048`，`chunks_count_ = 1` |
| 4 | -76 + 2048 = 1972 | 1100 | 块 1 已发布 | `last_allocated_id_.fetch_add(100)` 发放行 [1000,1100)，容量归还 |
| 5 | 1972 | 1100 | 块 1 已发布 | 插入接线、发布水印；节点 1000~1099 落在块 1 偏移 0~99 |

若第 2 步 cover 失败（例如内存不足），`create_next_chunk` 返回 `{0, out_of_memory_k}`，调用方把 100 加回计数器回到 24，`last_allocated_id_` 不动，块目录保持只有块 0。整批插入原样返回失败，没有半写入的节点。

这里「原样返回」有两层含义：其一，目录槽的指针要么是空、要么是一个已经完整初始化并 release 发布的块，不存在挂了一半的槽；其二，认领资格通过 `capacity_claim_t` 的析构回到计数器，下一次插入从这个干净状态重新开始。即便有多个线程在同一时刻等待增长，等待者看到的也是同一个发布后的前缀目录，而不是某个线程中途放弃留下的空洞。换句话说，失败路径与成功路径共用同一套计数器和目录协议，区别只在最后有没有推进发放器——这正是「扩容不会丢数据」的准确含义。

若初始 `remaining_capacity_ = 200`（已 reserve 过），第 1 步减法得到 100 ≥ 0，直接走「空间足够」分支：`fetch_add(100)` 发放行，完全不触发增长，块目录不变。这就是 reserve 的实际收益——不是内存提前铺好，而是把增长从插入热路径上挪走。

### 并发插入时的增长者选举

两个线程同时 claim，计数器初值 24，各减 100：原子减法串行化，一个看到 old=24→new=-76（当选增长者），另一个看到 old=-76→new=-176（新值仍负，回滚并等待）。增长者发布块 1 并把容量加回后，等待者被唤醒、重新减计数器，这次落在已发布的空闲行里，直接发放认领。整个过程只有增长者调用 cover，不会出现两个线程同时分配同一块。

### 天花板与哨兵

`ceiling` 可以通过 `reserve_capacity_t::ceiling` 只降不升。当 `hosted_rows >= ceiling_rows` 时增长返回 `overflow_k`；当目录满（`chunks_count_ == max_chunks_k`）时也返回 overflow。最后一块发放时会少算一行给全 1 哨兵，所以即使到达 2^32 - 2 个节点，发放器也不会回绕到哨兵值——这是 `dispense_` 永远不封顶出错的前提。

## 关键取舍

**倍增块尺寸 vs 固定块尺寸。** 2 的幂让 `locate` 是位运算、前缀和是闭式，代价是块尺寸离散跳跃、一次增长可能多给一些行。固定尺寸虽省一点内存，但定位需要除法或记录每块偏移，且分配次数随节点数线性增长——在千万级索引上，分配次数本身就是可观开销。

**目录指针数组 vs 连续数组。** 一个永不重分配的 `std::array<value_t*, max_chunks_k>` 换来节点地址稳定，代价是每个节点访问多一次间接寻址（先读目录槽再读块内元素）。usearch 用预取器在游走时提前把下一个候选的块加载进缓存，把这次间接寻址的延迟藏起来。

**构造期零分配 vs 构造即校验。** 把分配与校验推迟到第一次增长，使构造便宜、失败集中，代价是「一个几何写错的索引」在构造后看起来正常，直到第一次插入才失败。`vet_growth_` 是唯一的校验点，所有增长、加载路径都必须先过它。

**reserve 作为 hint vs 硬预留。** 不铺满内存让预留低成本，代价是第一次插入仍可能分配失败；把 capacity 定义成「已认领 + 剩余」的双计数器视图，让读者看到的容量是保守下界，避免基于过期容量做错误决策。

**哨兵占用一行 vs 额外计数。** 邻居行用全 1 填充满当终止符、节点 ID 全 1 当哨兵，省掉每行邻居计数与末尾特判，代价是最后一块永久少一行可用，以及 `remove` 被彻底禁止。

## 边界与常见误解

**误解一：以为第一块在构造时就分配了。** 不是。`ram_index` 构造零分配，第一次 `create_next_chunk` 才 cover 出 1024 行的块 0。「1024 行起步」说的是首块尺寸，不是构造时的预留。

**误解二：以为 `reserve` 会把指定容量的内存全部铺好。** 不是。`reserve` 是 hint，只确认容量资格、降低 ceiling，块仍按增长日程逐块分配；`memory_usage()` 把预留行算进去，但物理块可能不存在。

**误解三：以为扩容会搬动已写入节点。** 不会。`locate` 是纯函数，块一旦发布目录指针不再改，节点地址永久稳定。这正是分块方案为图索引提供的核心价值。

**误解四：以为块数一直翻倍到 2^32。** 不是。倍增只到第 13 块（8,388,608 行），之后每块保持这个成熟尺寸；到 2^32 行只需约 500 个目录指针，而不是几十亿个。

**误解五：以为 `capacity()` 等于已写节点数。** 不是。它是「已认领行 + 剩余空闲行」，包含已发放但未发布的行以及 reserve 预留的行；已写节点数是 `size()`（水印）。

**误解六：以为增长失败会留下半初始化的块。** 不会。`cover_` 发布的是前缀，未发布的块被丢弃；`load_plan_t` 失败时留下的未填充块由 `refill_unpublished_` 在下一次增长/加载时重新填充。

**误解七：以为并发插入会各自分配块。** 不会。只有把 `remaining_capacity_` 从非负减到负的那个线程成为增长者，其余线程回滚等待；目录槽的 CAS 发布也保证同一块只被一个线程挂上。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/utilities/ram_buffers.hpp` | `chunk_schedule` / `locate` / `nodes_before` / `nodes_in` | 倍增日程与闭式定位 |
| `include/usearch/utilities/ram_buffers.hpp` | `chunked_column` / `chunked_matrix` / `cover` / `capacity` | 分块列存储与块发布 |
| `include/usearch/dense/ram_index.hpp` | `chunk_schedule_t` / `max_node_count_k` | `<10,23>` 实例化与哨兵上限 |
| `include/usearch/dense/ram_index.hpp` | `reserve_capacity_t` / `reserve` / `capacity` | 预留资格与双计数器容量视图 |
| `include/usearch/dense/ram_index.hpp` | `claim_capacity` / `create_next_chunk` / `vet_growth_` | 增长者选举、整块覆盖与校验 |
| `include/usearch/dense/ram_index.hpp` | `capacity_claim_t` / `release_capacity` / `remaining_capacity_` | RAII 认领与失败回滚 |
| `include/usearch/dense/types.hpp` | `geometry_t` / `connectivity_t` | 行宽与邻居槽数的来源 |
| `include/usearch/utilities/ram_tables.hpp` | `keyed_nodes` | 与行同步增长的键表 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`utilities/ram_buffers.hpp` 的 `chunk_schedule` / `chunked_column`，`dense/ram_index.hpp` 的 `create_next_chunk` / `claim_capacity`。
- [USearch C++ SDK README](https://github.com/unum-cloud/usearch/blob/main/cpp/README.md)：`reserve` 是提示、插入按需增长的官方说明。
- [倍增数组与摊还分析参考](https://en.wikipedia.org/wiki/Dynamic_array)：连续数组扩容的摊还代价对照，帮助理解分块方案省掉的是什么。
- [C++ compare_exchange 内存序参考](https://en.cppreference.com/w/cpp/atomic/atomic/compare_exchange)：块指针 release 发布与 acquire 读取的配对。

## 与主核 / AI 的关系

主核的缓冲区与页管理面对同样的问题——如何在不知道最终规模时增长存储，又让已发出的地址保持稳定。对照这一页，五条工程启示：

1. **增长与搬家解耦。** 倍增分块让扩容只加指针不搬数据；任何会被外部持有的地址（行指针、页号、游标）都应优先采用这种「地址稳定」的增长结构。
2. **闭式映射优于查表。** `locate` 用位运算替代除法与二分，使翻译能放进每次游走跳转；热路径上的寻址计算要优先设计成闭式。
3. **预留与占用分离。** `reserve` 只给资格不铺内存， avoids 把「可能用不到」的成本提前兑现；资源预留接口应明确它是 hint 还是硬承诺。
4. **失败回滚要 RAII 化。** `capacity_claim_t` 析构自动归还未消费的认领，使跨多索引的批量事务能整体成功或整体失败，不留半写入状态。
5. **并发增长要单一选举点。** 用计数器符号选增长者、用 acquire/release 发布块目录，把并发分配收敛成一条路径；数据库内核的扩展块分配同样需要一个明确的唯一写入者。
