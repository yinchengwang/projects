---
project: tantivy
feature: exp-unrolled-list-arena-doubling
title: "把「词 → 文档号列表」塞进 4GB 地址空间：8 起步、逐块翻倍到 32KB 的指数展开链表"
page_type: feature
schema_version: 2
refs:
  - path: stacker/src/expull.rs
    symbols: [ExpUnrolledLinkedList, FIRST_BLOCK_NUM, remaining_cap, block_num, head, tail, ensure_capacity, ExpUnrolledLinkedListWriter, write_u32_vint, extend_from_slice, get_block_size, full_blocks_len, increment_num_blocks, writer, iter_chunks, read_to_end, read_exact_into, load_block, advance_block, next]
  - path: stacker/src/memory_arena.rs
    symbols: [NUM_BITS_PAGE_ADDR, PAGE_SIZE, Addr, null_pointer, offset, new, page_id, page_local_addr, is_null, store, load, MemoryArena, mem_usage, len, is_empty, write_at, read, get_page, get_page_mut, slice, slice_from, slice_from_mut, slice_mut, add_page, allocate_space, Page]
---

# 把「词 → 文档号列表」塞进 4GB 地址空间：8 起步、逐块翻倍到 32KB 的指数展开链表

## 先讲个场景

索引器在概念上是一张 `HashMap<词, Vec<u32>>`：遇到某个词就把它所在的文档号追加到对应列表。真实实现里这张表可能有几百万个键，绝大多数键只有一两条文档号，而少数键（比如空分词后的公共词）会有上百万条。

如果每个键都挂一个 `Vec`，那几百万个 `Vec` 的头（指针、长度、容量三件套）本身就是可观的开销；如果给每个键预分配一大块，稀疏键会浪费掉 90% 以上。Tantivy 的答案是把列表本身做成**块大小指数增长的展开链表**，并且所有块都放在一个按 1MB 分页的 arena 里，地址只有 32 位。


这条取舍的直接后果是：索引器可以同时维护几百万条这样的链表而不爆内存，因为每条稀疏链表只占「一个块 + 一个链节」这十几字节，而不是一个 `Vec` 的三件套加一块堆分配。

这三件的共同点是都假设「一次写入、顺序读取」：写入时不知道未来会有多少条目，读取时也不需要回跳到中间某条。偏离这个假设（比如要在链中间插入）就会没有直接支持。
## 一句话职责

把两者放在一起看：arena 提供「不会移动的字节」，链表提供「可增长的序列」，前者靠分页避免搬家，后者靠块尾的链节找到下一段。两者都不提供「按索引随机访问第 n 项」的能力——顺序扫描才是它们共同的假设。

`ExpUnrolledLinkedList` 只用四个字段——`remaining_cap`（当前块剩余容量）、`block_num`（已分配的块序号）、`head` 与 `tail`（首块与末块的 arena 地址）——就表示一个可变长字节序列。写入用 `ExpUnrolledLinkedListWriter`，它把数据按 vint 追加进去，容量用尽时向 `MemoryArena` 申请下一块（块大小从 8 开始逐次翻倍，上限 32KB），并把新块地址写进旧块的尾部。读取用 `iter_chunks` 或 `read_to_end`，顺着块地址链走。

## 机制是什么

### 块大小序列不是「翻倍到上限」那么简单

`get_block_size(block_num)` 的实现是 `(1u32 << block_num.min(15)) as u16`。也就是说块大小是 **2 的 `block_num` 次方**，而 `block_num` 从 `FIRST_BLOCK_NUM = 2` 起步。于是第一块是 `2^2 = 4`……但 `full_blocks_len` 里的 `FIRST_BLOCK_SIZE = 1 << (FIRST_BLOCK_NUM + 1) = 8`，注释也写着「第一块大小为 8」。

这里有一个容易读错的地方：`get_block_size` 用的是 `1 << block_num`，而 `full_blocks_len` 的基准用的是 `1 << (block_num+1)`。两者相差一倍，原因在于 `remaining_cap` 的记账方式——`ensure_capacity` 把 `remaining_cap` 设为申请到的 `allocate` 字节数，而申请的是「块大小 + 一个 `Addr` 的字节数」；容量与块长的关系由 `increment_num_blocks` 之后重新取 `get_block_size` 决定。

**关键结论要比公式更重要**：块大小按 2 的幂序列增长，到 `2^15 = 32KB` 封顶。`get_block_size` 注释写得很直白：「Cap at 15 to prevent block sizes > 32KB；block_num 现在可以远大于 15，但块大小封顶」。封顶的原因藏在字段类型里：`remaining_cap` 是 `u16`，而 `u16::MAX = 65535`，若允许 `2^16` 就会溢出。

<figure class="wiki-viz" data-viz="tantivy-f25-expull-block-growth" data-kind="layer-graph" data-title="块大小从 8 逐次翻倍到 32KB 封顶，之后每块都是 32KB"></figure>

### `block_num` 溢出是被显式拦住的

`increment_num_blocks` 不是简单的 `+= 1`，而是 `checked_add(1).expect("ExpUnrolledLinkedList block count overflow - exceeded 4 billion blocks")`。注释给出了量级换算：「u32 能撑约 40 亿块；按每块 32KB 上限算，那是 128 TB」。

这条 `expect` 值得单独看：它是这份实现里唯一一处**主动 panic**的地方。其余地方（比如 `add_page` 的 `assert!(len <= PAGE_SIZE)`）也 panic，但那是「单次申请超过一页」的参数错误，而这条是「总量超过 u32 计数」的运行期极限。两者都属于「本不该发生、发生后必须停下」的类别。

<figure class="wiki-viz" data-viz="tantivy-f25-expull-write-path" data-kind="flow-chart" data-title="写入的三段：vint 编码、容量检查、换块并串链"></figure>


`Vec<Page>` 而不是链表：页在 `Vec` 里连续存放，第 k 页的下标就是 k。这与 `Addr` 的高 12 位页号一致，于是「页号 → 页」是一次数组索引，不需要额外查找结构。
## 数据结构长什么样

### 一个块里同时装着数据与链节

块的实际布局是「`allocate` 字节载荷 + 4 字节 `Addr`」。`ensure_capacity` 申请的总量写作 `allocate as usize + size_of::<Addr>()`。

这条布局决定两个性质：其一是每个块固定多花 4 字节，稀疏链表（比如只有一条文档号的词）等于多付 4 字节给链节；其二是**载荷长度不能从块里读出来**，必须由 `remaining_cap` 的初值或调用方的长度约定决定，因为块里没有存自己的长度。

### 四个字段与两种哨兵

三个字段 `remaining_cap`、`block_num`、`head`/`tail` 加起来 20 字节（`u16`+`u32`+两个 `u32`）。这是每条词一条链表的常驻成本——几百万个词就是几十 MB 的链表头，而不是几百万个堆分配。

`Addr` 的位段划分还与页大小绑定：`NUM_BITS_PAGE_ADDR = 20` 决定 `PAGE_SIZE = 1MB`，其余 12 位留给页号。改页大小就要同时改这两个常量，否则位段对不上。

| 字段 | 类型 | 语义 |
|---|---|---|
| `remaining_cap` | `u16` | 当前块还剩多少字节；`0` 触发换块 |
| `block_num` | `u32` | 下一个块的序号，决定块大小 |
| `head` | `Addr` | 首块地址，`null` 表示链表还没开始 |
| `tail` | `Addr` | 末块地址，新块挂到它后面 |

`Default` 实现把 `remaining_cap` 置 `0`、`block_num` 置 `FIRST_BLOCK_NUM`、`head` 与 `tail` 都是 `Addr::null_pointer()`（即 `u32::MAX`）。注释解释为什么 `remaining_cap` 是 0：「触发一次初始分配；用 `MemoryArena` 初始化会更好」。也就是说「空链表」不是「零块」，而是「下一次写必然分配一块」。

`Addr` 是 `u32` 的 newtype，拆成两段：高 12 位是页号、低 20 位是页内偏移（`NUM_BITS_PAGE_ADDR = 20`，`PAGE_SIZE = 1MB`）。于是最多 4096 页、合计 4GB。`new(page_id, local_addr)` 用 `(page_id << 20) | local_addr` 拼，`page_id` 用 `>> 20` 取，`page_local_addr` 用 `& (PAGE_SIZE - 1)` 取。

`null_pointer` 取 `u32::MAX`，`is_null` 判 `self.0 == u32::MAX`。这条选择等于把「页号 4095、页内偏移 0xFFFFF」这个最后一格留空——**理论上它是合法地址，但被保留为哨兵**。arena 的最大容量因此实际是 4GB 减一页。

页大小取 1MB 而不是更小的值，是「分页开销」与「大块连续」之间的折中：页越小，跨页次数越多、链节越多；页越大，最后一页的浪费越多，而一个 arena 只有 4096 页可用。1MB 让单页能装下一个封顶的 32KB 块及其上游几十块，同时 4096 页正好凑成 4GB 这个 32 位地址的自然上限。

### arena 的页是定长 `Box<[u8; PAGE_SIZE]>`

`Page` 有三个字段：`page_id`、`len`（已用字节）、`data`（1MB 的 boxed 数组）。`MemoryArena` 只有 `pages: Vec<Page>` 一个字段。

分配走 `allocate_space(len)`：先拿最后一页试 `allocate_space(len)`，失败就 `add_page(len)`——新建一页、`page.len = len`、返回 `Addr::new(new_page_id, 0)`。`add_page` 里有一条 `assert!(len <= PAGE_SIZE, "cannot allocate {len} bytes in the memory arena: larger than a page")`，注释写明「所有放不进当前页的分配都会走到这里，所以只需在这里检查一次，它不在热路径上」。

`mem_usage()` 返回 `pages.len() * PAGE_SIZE`——注释说明这是**上界**，因为它按整页计数，而最后一页可能只用了几个字节。`len()` 则是 `(pages.len()-1) * PAGE_SIZE + 最后一页的 len`，是实际用掉的字节数。两个方法故意给出不同的口径：一个用于内存估算，一个用于「已写了多少」。

<figure class="wiki-viz" data-viz="tantivy-f25-arena-page-layout" data-kind="matrix-grid" data-title="32 位地址的两段与三个哨兵/边界约定"></figure>

## 怎么实现的

### 换块只有一处，串链只写一个 `Addr`

`ensure_capacity(eull, arena, allocate)` 做四件事：向 arena 申请 `allocate + size_of::<Addr>()` 字节（多出的那部分是留给下一块地址的）；若 `head` 为空就把它设为新地址，否则 `arena.write_at(eull.tail, new_block_addr)` 把新地址写进旧块尾部；把 `tail` 指向新块；把 `remaining_cap` 设为 `allocate`。

这里要注意「块的尾巴里放下一块的地址」这个细节：每个块的**有效载荷**是 `allocate` 字节，紧随其后是 4 字节的 `Addr`。因此块的实际占用是 `allocate + 4`。`extend_from_slice` 在 `remaining_cap == 0` 时先 `increment_num_blocks()` 再取新块大小，然后 `ensure_capacity`。

`write_at` 的签名是 `write_at<Item: Copy>(&mut self, addr: Addr, val: Item)`，内部走 `slice_mut(addr, size_of::<Item>())` 加 `store`，而 `store` 是 `ptr::write_unaligned`。所以「串链」这一步是一次未对齐的 4 字节写——不做对齐检查，因为 arena 里的数据本来就不保证对齐。

### 未对齐访问是被文档明确记录的取舍

`memory_arena.rs` 的模块文档把限制写成一列：`Addr` 是 32 位、整块 arena 丢弃很便宜、对象不能实现 `Drop`、容量上限 4GB、不适合大于 1MB 的对象、**对象以未对齐方式存储，因此 API 不允许把它们当引用访问**。

最后一条直接解释了 `store` 与 `load` 为什么用 `write_unaligned`/`read_unaligned`：既然数据不保证对齐，就不能用普通指针写读，否则在部分平台上会崩。代价是这两个函数都在 `debug_assert_eq!(dest.len(), size_of::<Item>())` 里做了长度断言，而 release 构建下这条断言消失——长度错了会越界写。

`get_page` 与 `get_page_mut` 用 `get_unchecked`，即不做边界检查。它们的调用者 `slice`/`slice_mut` 传的是从 `Addr` 解出的页号，而 `Addr` 只可能由 arena 自己生成，于是「页号一定有效」这条不变式由构造过程保证，不需要每次检查。

`iter_chunks` 的游标用 `load_block` / `advance_block` / `next` 三个方法推进：`load_block` 装载当前块、`advance_block` 从当前块尾部读出下一块地址、`next` 返回当前块的字节切片。也就是说**读路径与写路径用的是同一根链**，链节地址存在前一块的尾部。


第四个场景是 vint 编码带来的变长：`write_u32_vint` 先 `serialize_vint_u32(val, &mut buf)` 把文档号编成 1 到 5 字节，再交给 `extend_from_slice`。文档号小时 1 字节，大时 5 字节。于是同一条列表的字节数取决于文档号分布而不是条目数——稠密段与稀疏段在同一份索引里的长度差异明显。
## 一次操作里数据怎么变

设一条极罕见的词，只出现在 1 篇文档里。写入时 `extend_from_slice` 发现 `remaining_cap == 0`，于是 `increment_num_blocks()` 把 `block_num` 从 2 变成 3，`get_block_size(3) = 8`，`ensure_capacity` 申请 `8 + 4 = 12` 字节。由于 `head` 为空，新地址直接成为 `head`；`tail` 也指向它；`remaining_cap = 8`。写入 1 个字节后剩 7。

这篇文档号占 1 字节，整条列表就占一个块加一个 `Addr`。

现在看一个高频词，写到 100 万条：块大小按 `8, 16, 32, …, 32768` 增长，前 14 块合计约 64KB，之后每块 32KB。100 万条若每条 1~2 字节 vint，总量在 2MB 左右，于是约 60 多个块封顶后继续追加。**前 14 次翻倍意味着这条列表的块大小序列只在前 64KB 里变化，之后完全是等长的 32KB 块。**

再看 `full_blocks_len(block_num)` 的两种取值：`block_num <= 15` 时返回 `(1 << block_num) - 8`；否则返回 `2^15 - 8 + (block_num - 15) * 2^15`。后者就是把「前段等比、后段等差」写成一行。它被用于计算「第 `block_num` 块之前的字节总量」——这条计算只在需要按块序号定位时有意义，`iter_chunks` 走的是地址链而不是这个公式。

第三个场景是一个特殊值：把 `block_num` 推到 65536。`get_block_size` 里 `block_num.min(15)` 让它仍然是 32KB，于是**块大小不再增长，只有 `block_num` 在涨**。`remaining_cap` 是 `u16`，装 32768 完全够用；这就是「封顶」与「`u16` 字段」两件事配套的原因。

最后看 arena 耗尽：地址高 12 位最多到 4095 页，合计 4GB。若某个 arena 真的写满 4GB，`add_page` 会继续 `pages.push`，但 `Addr::new(new_page_id, 0)` 里的 `new_page_id` 已经超过 4095，`page_id << 20` 会溢出到别的位段——**这份实现没有对 4096 页上限做显式检查**。文档只把 4GB 写成限制，代码里没有对应的断言。


把五个场景合起来看，`remaining_cap` 都是同一条判据：不为零就直接写，为零就换块。它不区分「列表刚开始」与「列表写到第 60 块」，于是这条路径在极稀疏与极稠密的词上走的是同一份代码——差别只在块大小序列走多远、以及每条文档号占几个 vint 字节。

场景里还有一个容易忽略的数字：`ensure_capacity` 申请的是「块大小 + 4 字节」，所以第一块实际占 12 字节而不是 8。对只有一条文档号的词，这 4 字节就是全部额外开销——它是整条链表的唯一「链节」。
## 关键取舍

第五个场景是「同一条链被重复写入」。`ExpUnrolledLinkedListWriter` 持有 `&mut eull` 与 `&mut arena`，借用检查保证同一时刻只有一份写游标；写完丢弃 writer 后，下一次 `writer()` 再从 `tail` 继续追加。于是多次写入是「同一根链的不同段落」，不是互相独立的记录。

- **指数增长而不是定长块。** 极常见词不必为少量数据付大块成本，常见词也不必为每块付链表开销；代价是块大小序列不可预测，定位第 N 块要顺链走。
- **块尾部存下一块地址。** 读写共用一根链，实现简单；代价是每块固定多花 4 字节。
- **32 位地址 + 1MB 页 = 4GB 上限。** 地址小、缓存友好；代价是单个 arena 不能超过 4GB，且 4096 页上限未做显式检查。
- **未对齐存储。** 省掉对齐填充、允许任意长度对象紧邻排放；代价是全部读写必须走 `read_unaligned`/`write_unaligned`，不能当引用用。
- **不检查页号边界。** 用 `get_unchecked` 换取热路径零检查；代价是错误地址会变成未定义行为而不是 panic。

## 边界与常见误解
- **`block_num` 决定大小，`remaining_cap` 决定何时换块。** 两者分工明确：前者只在换块时被读一次，后者在每次写入前被检查。
- **`iter_chunks` 与 `read_to_end` 读的是同一根链。** 块内字节顺序与写入顺序一致，没有额外重排。
- **链表不知道自己的总长度。** 要总长只能遍历一遍，没有 O(1) 的长度字段。
- **块里没有存自身长度。** 读取要靠调用方的长度约定或 `remaining_cap` 的初值，块本身不自描述。
- **`write_u32_vint` 复用的是与倒排相同的变长编码约定。** 跨模块共用，改动会影响两侧。

- **`Default` 的空链表有 0 块，但 `remaining_cap` 是 0 而不是某个正数。** 「空」是靠「下次写必然分配」实现的，不是靠单独的空标志。
- **`null_pointer` 用 `u32::MAX`，占掉了「第 4095 页页内偏移 0xFFFFF」这一格。** 它理论上是合法地址，被保留成哨兵，所以可用容量实际比 4GB 少一点点。
- **块大小封顶上界是 `2^15 = 32KB`，不是 `u16` 的上限。** 封顶理由是「防止块大小超过 32KB」，而 `u16` 的 65535 只是让 32768 能装下的必要条件。
- **`mem_usage()` 是上界、`len()` 是实值。** 前者按整页算，后者把最后一页按实际长度算；拿前者当「用了多少」会高估最多一页。
- **`block_num` 溢出会 panic，页号溢出不会。** 前者有 `checked_add` + `expect`，后者没有对应检查。

## 源码落点

- [模块文档的限制清单](/D:/opensource-repos/search/tantivy/stacker/src/memory_arena.rs#L8-L22)：32 位地址、4GB 上限、1MB 对象上限、未对齐存储与「不允许当引用访问」。
- [页尺寸与 `Addr` 的三段拆分](/D:/opensource-repos/search/tantivy/stacker/src/memory_arena.rs#L23-L71)：`NUM_BITS_PAGE_ADDR = 20`、`new`/`page_id`/`page_local_addr` 的位运算、`null_pointer` 与 `is_null`。
- [未对齐读写原语](/D:/opensource-repos/search/tantivy/stacker/src/memory_arena.rs#L73-L92)：`store` 与 `load` 的 `write_unaligned`/`read_unaligned` 与 `debug_assert_eq`。
- [arena 的分配与记账](/D:/opensource-repos/search/tantivy/stacker/src/memory_arena.rs#L104-L232)：`mem_usage` 的上界口径、`len` 的实值口径、`add_page` 的 `assert!(len <= PAGE_SIZE)`、`allocate_space` 的「先试末页再开新页」。
- [链表的四字段与默认值](/D:/opensource-repos/search/tantivy/stacker/src/expull.rs#L8-L56)：`FIRST_BLOCK_NUM = 2`、`remaining_cap` 为何从 0 起、两个 `Addr` 的 null 初值。
- [换块与串链](/D:/opensource-repos/search/tantivy/stacker/src/expull.rs#L58-L115)：`ensure_capacity` 的「多申请一个 Addr」「写进旧块尾部」与 `extend_from_slice` 的容量检查。
- [块大小公式与封顶](/D:/opensource-repos/search/tantivy/stacker/src/expull.rs#L116-L166)：`get_block_size` 的 `min(15)`、`full_blocks_len` 的两段公式、`increment_num_blocks` 的 `checked_add` 与 `expect`。

## 参考

- [Tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`stacker/src/expull.rs` 与 `stacker/src/memory_arena.rs`，本页所有符号的出处。
- [Rust 的 `ptr::write_unaligned` 文档](https://doc.rust-lang.org/std/ptr/fn.write_unaligned.html)：本页只用它确认「未对齐写不做对齐要求、但要求目标内存有效」这一语义，不引用其安全性讨论。

## 与主核 / AI 的关系

这是「把可变长序列塞进固定地址空间」的一个具体解法：用 32 位地址换取紧凑，用分页换取可增长，用块尾存链节换取读写同构。需要记住的三条边界是：`remaining_cap` 归零触发分配而不是零块、块大小到 32KB 就不涨了（因为 `u16` 装不下更大）、以及 arena 的 4GB 上限没有代码检查。把「块大小会一直翻倍」当成增长模型，会在高频词上算错内存占用；把 `mem_usage()` 当实际用量，则会高估最多一页。
