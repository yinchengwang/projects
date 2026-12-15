---
project: usearch
feature: ram-cursor
title: 外部游标：存储顺序与广度优先的两种读法
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/ram_walks.hpp
    symbols: [cursor_order_t, stored_k, breadth_first_k, breadth_first_walk, cursor_walk, lanes_k, visited_, visited_bases_, frontier_, expanded_, open, visit, expand, breadth_first, next, next_stored_, stored_nodes_]
  - path: include/usearch/basic/ram_indexes.hpp
    symbols: [ram_indexes_cursor, open, pull, first_shard_, epoch_, read_epoch, still_valid, retired_shards, links_keys_t, links_offsets_t]
  - path: include/usearch/basic/ram_index.hpp
    symbols: [ram_cursor, visible_count_, current_, seek, follow, refresh, reserve, staged_neighbors_, watermark_order_k]
  - path: include/usearch/utilities/types.hpp
    symbols: [shard_node, u1x64_t, divide_round_up, status_code_t, contended_k]
  - path: include/usearch/dense/ram_indexes.hpp
    symbols: [ram_indexes_cursor, open, pull, shard_node_t, links_keys_t, links_offsets_t]
---

# 外部游标：存储顺序与广度优先的两种读法

## 先讲个场景

你要把一个在线服务的图索引整体导出来，交给离线管线做二次训练。最朴素的想法是调一次查询把全库近邻捞出来，但那既慢又不对：查询给的是按距离排序的 Top-k，不是全量键；而且你真正想要的是「每个点以及它挂在谁身上」这张图本身，不是一次检索的结果。于是你需要一个外部读者：不进索引内部、不打扰正在写的线程，按自己的节奏一页一页把条目拉走，还希望顺带拿到每条边的另一端是谁。

这时候有两种完全合理的读法。**存储顺序**把每个分片从头到尾扫一遍，分片一个接一个，像翻一本按入库顺序排列的账簿——它最简单、最省内存、输出稳定，但相邻两条记录之间可能毫无图上的关系。**广度优先**从你给定的几个键出发，先看这几个点，再看它们指向的点，一层一层往外扩——它天然成簇，导出的是「从种子可达的这片子图」，但需要一个访问位图记住谁已经走过，否则同一条边会被反复入队。

USearch 把这两种读法收进同一个 `ram_indexes_cursor`：打开时不传种子就是存储顺序，传了种子就是广度优先；两种顺序共用同一个 `cursor_walk` 驱动器与同一套分片游标，位图只在广度优先那一支被分配，存储顺序那一支连一个 bit 都不占。调用方只看到 `open` 与反复调用的 `pull`，每次 `pull` 写一批键、可选地把每条边的对端键写进竞技场。整个游标绑定在打开那一刻的水印与纪元上：写入线程继续发布新批次不会影响这次读取，而一旦有破坏性窗口挪动了分片，下一次 `pull` 会直接报 `contended_k`，而不是悄悄读一份结构已经变了的图。

这一页按「单分片游标 → 两种顺序 → 分页位图 → 打开/取页时序」的顺序，把这套外部读接口讲清楚，并特别标出它**没有** `close` 这一步、以及「切换顺序」实际发生在打开时而不是中途。

## 一句话职责

`ram_indexes_cursor` 为每个存活分片配一把 `ram_cursor`，再持有一个 `cursor_walk`：`open` 读一次 `read_epoch` 并在 `starts` 为空时走 `stored_k`、非空时走 `breadth_first_k`，后一支用 `breadth_first_walk` 的 `visited_` 位图（每节点一 bit、按 `visited_bases_` 分片拼接）与 `frontier_` 队列去重并按访问顺序出队；`pull` 每次把下一页条目写进调用方的键跨度，可选地经 `links_keys_t` / `links_offsets_t` 收集每条边的对端键，破坏性窗口使 `epoch_` 失效后返回 `contended_k`。

## 机制是什么

### 两层游标：单点游走与多片遍历

要分清两层，否则会把位图安错地方。底下的 `ram_cursor` 是**单个分片**的外部读者：它持有索引的常量引用，构造时把 `last_visible_id_` 加载成 `visible_count_`，`current_` 直接初始化为这个水印（也就是「一开始停在末尾之外」）。它有三种移动方式：`seek(node)` 定位到某 ID 并把该点的邻居拷进私有暂存 `staged_neighbors_`，`operator++` 前进到下一个已发布 ID，`follow(slot)` 跳到暂存邻居里的第 `slot` 个。三种移动都只读——`seek` 在并发档下对邻居行的首槽取一次锁、拷完整行再放锁，之后 `follow` 只读这份私有拷贝。领地的边界永远是 `visible_count_`：任何大于等于它的节点都被 `seek` 以 `malformed_k` 拒绝。

上面的 `ram_indexes_cursor` 是**跨分片**的读者。它在 `open` 时按存活分片数构造一排 `shard_cursor_t`，每个游标各自快照自己分片的水印；遍历顺序与「当前站在哪」交给 `cursor_walk`。也就是说，底层游标解决「这一条的邻居是谁、这一条能不能读」，上层游标解决「下一条该读谁」。`cursor_walk` 不认识任何分片类型，它只拿到分片数与一个 `enter(shard)` 回调，回调负责刷新并报告该分片可见数。

### `cursor_order_t`：两种顺序，不是两种游标

`cursor_order_t` 只有两个值：`stored_k` 表示「每条都按存储顺序，逐分片给出」，`breadth_first_k` 表示「先给起点条目，再给它们链接到的条目，广度优先」。选择点只有一个：`open(indexes, starts)`。当 `starts` 为空，直接返回，位图的 `visited_bases_` 保持空——`breadth_first()` 的实现正是「`visited_bases_` 非空即为广度优先」。当 `starts` 非空，`open_breadth_first` 按每个分片的水印把位图开好，然后对每个种子键在每个分片里 `find_each` 找最低的那个节点，用 `visit` 登记为起点；一个键哪儿都没有就什么也不启动。

因此「从存储顺序切到广度优先」不是一个运行时动作：没有 `set_order`、没有中途改向的 API。顺序是在打开时由「有没有传种子」一次性决定的，之后整趟 `pull` 都按这个顺序走。所谓「两种顺序共用同一个访问位图」更精确的说法是：两种顺序共用同一个 `cursor_walk` 对象与同一个 `next` 出口；位图只属于广度优先这一支，存储顺序那一支根本不开位图，自然也就没有「切换时重置已读状态」的问题——从未分配过，谈不上重置。这是一个重要的源码事实，图与正文都会按它画。

### 位图：每节点一 bit，分片首尾相接

`breadth_first_walk` 的 `visited_` 是 `growing_buffer<u1x64_t>`，`u1x64_t` 就是 64 位字，`lanes_k = numeric_limits<u1x64_t>::digits`，也就是 64。`visited_bases_` 长度是分片数加一，第 `s` 个分片的位段从 `visited_bases_[s]` 开始，长度用 `divide_round_up(visible_of(s), 64)` 个 64 位字算出——最后一个字里多出来的位就空着。`open` 先把 `frontier_` 清空、`expanded_` 归零，再按这个布局把位图 `resize` 出来。这样每个节点无论属于哪个分片，都恰好对应一个 bit，且分片之间的位段不重叠。

`visit(shard, node)` 先算出字下标 `visited_bases_[shard] + node / 64` 与位 `1 << (node % 64)`；这一 bit 已经置上就直接成功返回，不重复入队；否则先把 `{shard, node}` 这个 `shard_node` 推进 `frontier_`，**推成功后才置 bit**。顺序很关键：如果先把 bit 置上、再发现队列扩容失败，这个节点就永远丢了。失败时位保持清零，调用方以后可以重试。`shard_node` 本身只是一个 8 字节的值——`u32_t shard` 加节点 ID，带默认的 `<=>` 排序——所以队列里装的是「哪个分片的第几个点」，不是指针。

### 存储顺序：不靠位图，靠一个只向前的游标

`next` 在非广度优先分支里走 `next_stored_`：`shard` 从 0 数到 `shards_count`，`node` 从 0 数到进入该分片时 `enter(shard)` 返回的可见数。只有刚到达一个分片（`next_stored_.node == 0`）时才调用 `enter`，所以它只会刷新一次；之后 `stored_nodes_` 记住该分片的可见数上限，逐条给出 `{shard, 0}`、`{shard, 1}` …… 直到 `node == stored_nodes_` 就跳到下一分片。这条路径完全不碰 `visited_`，也不认识 `frontier_`。它的内存开销是常数，代价是「相邻两条记录没有图上的邻接关系」。

注意 `enter` 在存储顺序里会调用分片的 `refresh()`，所以存储顺序能看见读取过程中新发布的节点——每进入一个分片才刷新一次，不是每条都刷。广度优先那条路刻意不刷新，因为位图是按打开时的水印开的，如果中途把可见数放大，新节点落在位图范围之外，`visit` 会越界。这一点写在 `pull` 的注释里：广度优先永不刷新，所以位图始终覆盖各分片游标当时的快照。

### 水印与纪元：两套正交的失效条件

游标有两条独立的「你还安全吗」判据。**水印**是逐分片的、数值型的：`visible_count_` 以下才可读，`refresh()` 可以把它往后推（但停在末尾之外的游标 refresh 后仍停在末尾之外，必须显式 `seek` 才重新进入）。它管的是「哪些 ID 在下一次取页时算数」。**纪元**是整索引的、事件型的：`open` 记下 `read_epoch()`，`pull` 每次收尾都调 `still_valid(epoch_)`，一旦破坏性窗口（clear、reshard 之类）挪动过分片，就返回 `contended_k`。它管的是「这份结构还是不是打开时那份」。

两者不会互相替代。写入线程发布新批次只推水印、不动纪元，广度优先游标对此完全无感——它读到的是一个静止切面；而 clear 会退役并重用分片，即使水印没变，纪元也已经失效。反过来，若只检查纪元不检查水印，游标就可能读到尚未发布的邻居 ID。底层 `seek` 在并发档对邻居首槽取锁、遇到锁哨兵等待，正是为了在「水印说可读、行还在被改写」的窄窗口里拿到一份自洽的邻居拷贝。

### 为什么拷贝到私有暂存，而不是直接读邻居行

`ram_cursor::seek` 把整行邻居拷进 `staged_neighbors_` 之后才让调用方通过 `neighbors()` 读；`follow(slot)` 也只在这份拷贝上跳。这样一趟 `pull` 里，同一条边的对端 ID 不会在两次读取之间被别的线程改写——游标看到的是那一次 `seek` 的瞬间。并发档下首槽用 `acquire` 取一次且绝不重读，其余槽用 `relaxed`，正是为了让「正在补边的人留下的旧而有效的混合」有定义；标记不可变/独占档则直接读普通内存，把这些原子全部编译掉。代价是每个分片游标都持有一份按连通度开的暂存缓冲，`open` 之前要先 `reserve`（dense 版在构造分片游标时逐个 `reserve`，basic 版留到第一次 `seek` 按需增长）。

<figure class="wiki-viz" data-viz="usearch-ram-cursor-order-step" data-kind="step-machine" data-title="同一个 cursor_walk 在打开时二选一：存储顺序不开位图，广度优先才分配 visited"></figure>

## 数据结构长什么样

### 两种游标的状态字段并排看

| 层 | 类型 | 关键字段 | 谁写它 |
|---|---|---|---|
| 单分片 | `ram_cursor` | `index_` / `staged_neighbors_` / `location_` / `staged_count_` / `visible_count_` / `current_` / `connectivity_` | 构造取水印与连通度，`seek` 写位置与暂存 |
| 跨分片 | `ram_indexes_cursor` | `shard_cursors_` / `walk_` / `first_shard_` / `epoch_` | `open` 一次性建立，`pull` 只读推进 |
| 顺序驱动 | `cursor_walk` | `breadth_first_` / `next_stored_` / `stored_nodes_` | `visit` 与 `next` 各自推进 |
| 广度优先 | `breadth_first_walk` | `visited_` / `visited_bases_` / `frontier_` / `expanded_` | `open` 开位图，`visit` 置位入队，`expand` 出队 |

`dense::ram_cursor` 比 basic 版多两个字段：`location_`（当前节点的分块与行号，每次 `seek` 算一次）与 `connectivity_`（构造时冻结的连通度），因为 dense 版的邻居是定宽行、首槽是锁字；basic 版邻居是变长 `growing_buffer`，所以暂存也是变长缓冲，且 `key()` / `value()` 直接从 `nodes_[current_]` 取。两版的 `visible_count_`、`current_`、`seek`、`follow`、`refresh` 语义一致，只是底层行的物理形态不同。

### `shard_node`：队列与分页的最小坐标

```cpp
template <typename node_id_type_>
struct alignas(sizeof(u64_t)) shard_node {
    u32_t shard = 0;
    node_id_type_ node = 0;
    friend constexpr std::strong_ordering operator<=>(shard_node const&, shard_node const&) noexcept = default;
};
```

一个 `shard_node` 就 8 字节：分片在放置顺序里的下标，加上该分片自己的节点 ID。`frontier_` 装的是它，`next_stored_` 也是它，`pull` 拿到的 `entry` 还是它。用它去定位一条记录要两步：先 `indexes.shard(entry.shard)` 或 `shards_[first_shard_ + entry.shard].index` 找到分片对象，再用 `entry.node` 在该分片游标上 `seek`。`first_shard_` 是打开时第一个存活分片的下标——clear 会原地退役分片而不搬走，所以之后所有 `pull` 都从这个基准偏移，而不是每次重算。

### 位图的字布局与分页跨度

访问位图不是按条目一个字节，而是按 64 个节点一个字：

| 分片 | 可见数 | 位段起点 `visited_bases_[s]` | 占字数 |
|---|---|---|---|
| 0 | 100 | 0 | `divide_round_up(100, 64) = 2` |
| 1 | 64 | 2 | 1 |
| 2 | 70 | 3 | 2 |

`visited_` 总长 5 个字（320 bit），节点 100 落在分片 1 的第 36 位，即字 2 的 bit 36。这个布局让「打开时快照」变成一次 `resize`：位段长度完全由当时各分片水印决定，之后不会变。`pull` 一次写 `keys.size()` 个键——调用方给多大的跨度就写多少条，最后不足一页时写实际数并返回。广度优先这一页按 `frontier_` 的出队顺序填，存储顺序这一页按 `{shard, node}` 的递增顺序填，两者写进同一个 `keys` 跨度，所以上层分页逻辑不需要知道自己走的是哪一支。

### 边的收集：竞技场里的两条平行磁带

当 `links_keys` 与 `links_offsets` 都给出时，`pull` 会把每条记录的对端键收进调用方的竞技场：`links_keys_t` 是所有对端键首尾相接的一条磁带，`links_offsets_t` 记录每条记录的段终点——第 `i` 条记录的邻居是 `links_keys[offsets[i] .. offsets[i+1])`。收尾时还多写一个 `links_offsets->push_back_reserved(links_keys->size())`，所以偏移量数组比条目数多一项。容量在写之前一次性 `reserve`：`links_keys` 预留 `size + neighbors.size()`，`links_offsets` 预留 `size + 1`；任一失败就整页拒绝，已写的条目保持有效，下一次 `pull` 可以重试。对端键经分片的 `key_of(neighbor)` 解析，解析失败的那条边被跳过，但当前记录照写。

### 快照与竞技场的所有权

`pull` 不拥有任何输出内存：`keys` 是调用方的跨度，`links_keys` / `links_offsets` 在调用方的 `arena_allocator` 上分配，`shard_cursors_` 与 `walk_` 才属于游标自己。这一区别解释了为什么游标可以被移动构造（默认 `operator=(ram_cursor&&) = delete`，basic 版移动构造是 `noexcept`、dense 版也是默认）但绝不允许拷贝——`ram_cursor` 的拷贝构造被显式删除，注释写明「拷贝暂存张量等于伪装成一次分配」。调用方负责给足竞技场，游标负责给出一致的切面。

<figure class="wiki-viz" data-viz="usearch-ram-cursor-pull-segments" data-kind="array-segments" data-title="每页 keys 是 frontier 出队或存储序号的一段；visited 位图只标已访问，不存顺序"></figure>

## 怎么实现的

### 第一步：`open` 读纪元、建分片游标、按种子决定顺序

`open(indexes, starts)` 第一件事是 `epoch_ = indexes.read_epoch()`，第二件事是 `first_shard_ = indexes.shards_.retired_shards()`，据此算出存活分片数。basic 版把全部存活分片逐个构造 `shard_cursor_t`，dense 版还对每个游标调一次 `reserve(allocator_)`，让定宽暂存提前落地。到这一步 `starts` 还没用上：若为空，`open` 就此返回，`cursor_walk` 仍处于存储顺序模式。

种子非空时，`open_breadth_first(count, visible_of)` 把位图按各游标 `visible_count()` 开好，然后对每个种子键、每个分片做一次 `find_each`，取该分片里最低的节点作为起点。找到的第一个分片就 `break`——同一个键可能存了多条向量、散在多个分片里，但广度优先只需要一个入口，取最低分片的最低节点。起点用 `walk_.visit` 登记，位被置上、节点进 `frontier_`。种子键在所有分片里都不存在，就什么都不登记，后续 `pull` 直接返回 0。

### 第二步：`next` 两支分流

`pull` 的循环条件是 `written != keys.size() && walk_.next(entry, shard_cursors_.size(), enter)`。在广度优先分支里，`next` 就是 `breadth_first_.expand(entry)`：从 `frontier_` 取 `expanded_` 位置上的节点并把 `expanded_` 加一，`expanded_ == frontier_.size()` 时返回 false。在存储顺序分支里，`next` 走前面说过的 `next_stored_` 循环，遇到分片边界才调 `enter(shard)`。两支返回同一个 `shard_node`，所以循环体完全共用。

`enter` 是个 lambda：`shard_cursors_[shard].refresh()`，然后返回 `visible_count()`。它只在存储顺序分支里被调到；广度优先分支里 `breadth_first()` 为真，`next` 在第一行就 `return`，lambda 根本不执行。这正是「广度优先读到静止切面」的机制来源：不是有人禁止刷新，而是那条路径上没有任何一行调用 `refresh`。

### 第三步：定位、暂存、入队、解析键

循环体拿 `entry` 做四件事。其一，`cursor.seek(entry.node)` 定位并暂存邻居，失败交给 `refused`。其二，若调用方要边，先给 `links_keys` 与 `links_offsets` 预留空间。其三，遍历暂存的每个 `neighbor`：广度优先且 `neighbor < cursor.visible_count()` 时 `walk_.visit(entry.shard, neighbor)`，让新发现的点进队；要边的话 `shard.key_of(neighbor)` 成功后把对端键追加到磁带。`neighbor` 大于等于快照的邻居是新鲜反向链接，`visit` 不会碰它们——这既避免越界，也保证这一趟读不到快照之后才出现的点。其四，`links_offsets` 写段终点，`shard.key_of(entry.node)` 解析当前记录的键写进 `keys[written++]`，解析失败交给 `refused`。

`refused` 是个小函数：先问 `indexes.still_valid(epoch_)`，若纪元仍有效就把「已写条数 + 原始状态」原样返回，让调用方看到部分成功；若纪元失效，就吞掉已写条数、返回 `{0, contended_k}` 附一句「A window moved the cursor's shard」。收尾还有一道 `if (!indexes.still_valid(epoch_)) return {0, contended_k}`：即使这一页恰好读空了，也要报告结构已经变了。退役分片保留记录，所以越过窗口的那次 `pull` 不会读到已经释放的内存——这是 epoch 与 retired-shard 一起提供的保证。

### 第四步：底层 `seek` 的首槽纪律

dense 版 `ram_cursor::seek` 的细节值得单独看。它先用 `chunk_schedule_t::locate(node)` 把 ID 换算成 `location_`，取到邻居行，然后对首槽做一次 `acquire` 加载并存进局部变量 `first_value`，之后绝不重读这一槽。并发档下若首槽是 `node_id_unknown_k`（锁哨兵）且节点还在 `size()` 之内，就用等待原语等到哨兵消失再加载一次；等待后仍是哨兵就返回 `contended_k`——这对应「forget 先把水印降下去、再把行填成哨兵」的窗口。其余槽用 `relaxed` 加载，标记档直接读普通内存。

暂存解码有两条规则：首槽等于节点自己表示「已发布但零邻居」，`staged_count_` 记 0；否则从槽 0 往后数到第一个 `node_id_unknown_k`，得到有效前缀长度。首槽是锁字这一设计意味着连通度个槽里真正能放的有效邻居数最多是「连通度减一」吗？不是——首槽在正常状态下就是第一个邻居，只有被锁住的瞬间才变成哨兵，等待结束后它恢复为真实 ID。所以有效前缀从槽 0 开始数，长度最多 `connectivity_`。

### 第五步：`follow` 与 `operator++` 的失败约定

`follow(slot)` 先检查 `slot < staged_count_`，再 `seek(staged_neighbors_[slot])`。它跳的目标是这份暂存里的 ID，而不是重新去读邻居行——所以一次 `seek` 之后连续若干次 `follow` 看到的都是同一份快照。若目标 ID 已经大于等于 `visible_count_`，`seek` 返回 `malformed_k`，调用方可以 `refresh()` 之后再试。`operator++` 走存储顺序：算 `next = current_ + 1`，越界就把 `current_` 设到水印并清空暂存；`seek(next)` 失败时仍把 `current_` 停在 `next`、清空暂存，之后对同一 ID 再 `seek` 可以重试。后自增 `operator++(int)` 被显式删除，理由同样是避免拷贝暂存张量。

### 第六步：刷新为何不把 past-end 游标拉回图里

`refresh()` 先记 `past_end = (current_ == visible_count_)`，再重新加载水印，最后**只在** `past_end` 为真时把 `current_` 设到新水印。一个停在中间的游标 refresh 后位置不变，只是边界变大；一个停在末尾之外的游标 refresh 后仍停在新的末尾之外，`operator bool()` 依然为 false。想重新进入图里必须显式 `seek(0)`。测试里专门验了这一点：竞赛写入线程不断发布，读者反复 `refresh` + `seek(0)` + 全扫，任何 `id() >= snapshot` 都算失败；写完后 parked 游标 refresh 仍为 false，`seek(0)` 才重新成功。这条约定让「我已经读完了」成为一个稳定状态，不会被别人的写入意外撤销。

<figure class="wiki-viz" data-viz="usearch-ram-cursor-open-sequence" data-kind="sequence-diagram" data-title="open 快照纪元与各片水印，pull 反复取页不刷新，窗口移动后报 contended"></figure>

## 一次操作里数据怎么变

设一个三分片索引，存活分片水印分别是 100、64、70，调用方给 `keys` 跨度 4、要边磁带，种子是两个键。下表跟踪打开与两次取页。

| 步 | 动作 | 位/队列状态 | 输出 |
|---|---|---|---|
| 0 | `open(indexes, starts)` | `epoch_` 固定；`first_shard_` 记下退役数；三个分片游标各快照水印；位图开 5 字 | 无 |
| 1 | 两个种子 `find_each` + `visit` | bit 置 2 个，`frontier_` 长 2，`expanded_=0` | 无 |
| 2 | 第一次 `pull`，`keys.size()=4` | 从 `frontier_` 出队 4 个，边发现的点陆续 `visit` 入队；`expanded_=4` | 4 个键 + 偏移数组 5 项 |
| 3 | 第二次 `pull` | 继续出队，队列可能已被前面的扩展填满 | 又一批键 |
| 4 | 期间发布新批次 | 水印变了，但 `epoch_` 没变；广度优先不 `refresh`，位图范围仍对得上 | 读数照旧 |
| 5 | clear 退役分片 | `still_valid(epoch_)` 变 false | `{0, contended_k}` |

第 2 步的「边发现的点入队」发生在写当前记录的同一圈循环里：遍历当前点的暂存邻居时，先看它是否小于该分片快照、再 `visit`。所以一页里靠后的记录可能是靠前的记录在这一页里刚发现的——广度优先的「层」是按出队顺序 implicit 的，不需要额外的层号字段。若这一页的四个起点在位图里已有两个重复种子，`visit` 会直接返回成功而不重复入队，实际写出的键数按去重后的队列算。

### 存储顺序的同一趟读会怎样

同一个索引，若 `starts` 为空，第 1 步就没有 `find_each`、`visited_bases_` 保持空。第一次 `pull` 从 `{shard 0, node 0}` 开始，按 `next_stored_` 逐条给到 `{shard 0, node 99}`，进入分片 1 时调一次 `enter(1)` 刷新其水印，再逐条给到 `{shard 1, node 63}`。`links_offsets` 的格式完全一样，只是邻居顺序来自各分片行的槽序，而不是发现顺序。这一趟的内存里没有 5 个字位图、没有 `frontier_`；代价是导出的键序列与图的拓扑无关。

### 部分成功与重试

若第一次 `pull` 写到第 3 条时某个 `key_of` 失败，但纪元仍有效，`refused` 返回 `{written=3, status=失败}`；调用方已经拿到 3 个有效键，下一次 `pull` 从第 4 条继续。若同一时刻发生了 clear，返回变成 `{0, contended_k}`，前面那 3 条虽然可能已经写进 `keys` 跨度，但按契约「none stand」——调用方不应把它们当作本次读取的成果。竞技场里那条边磁带也是同样处理：预留失败时整页拒绝，已追加的键留在磁带里但偏移量不会写全，重试会重新预留并继续追加。

## 关键取舍

**一次打开决定顺序，换取驱动器极简。** 没有 `set_order`，没有中途换向，`cursor_walk` 里只有一支 `breadth_first_` 与一对 `next_stored_`/`stored_nodes_`。这让 `pull` 的循环体完全不知道自己走的是哪一支，代价是想先按图走一段、再回头补扫全书的应用只能开两个游标。所谓「切换不重置已读状态」在这里被改成了一个更省事的事实：两支共用驱动器、位图只在其中一支存在，因此不存在切换时要不要清位图的选择题。

**广度优先不刷新，换取位图与水印永远对齐。** 位图按打开时的水印开，如果中途刷新把可见数放大，新节点会落在位段外、`visit` 越界。于是这条路干脆不刷新：读到的是一个静止切面，新发布的点这一趟永远看不到。存储顺序则逐分片刷新，能带上新点。两者覆盖不同需求，统一在同一个 `open` 参数上表达。

**用纪元兜底结构变化，而不是给每条记录上锁。** 水印管「哪些 ID 可读」，纪元管「分片还是不是那批分片」。clear 只需让 `still_valid` 翻假，所有在途游标下一次 `pull` 就收敛到 `contended_k`，不需要逐个通知。代价是任何破坏性窗口都会打断所有在途读取，调用方必须准备重试。

**邻居拷贝进私有暂存，换取一趟内自洽。** 并发档每次 `seek` 只锁一条记录的首槽、拷完整行、立刻放锁；写线程不会被游标拖住，读者也不会读到半改的邻居表。代价是每分片一份按连通度开的暂存，以及「首槽哨兵 → contended_k」这条必须单独处理的拒绝路径。

**输出零拷贝所有权，换取调用方承担容量规划。** `pull` 只写调用方给的跨度与竞技场，游标自己不分配输出缓冲。这让分配策略完全归调用方（可以复用竞技场、批量回收），代价是要边时必须先预留整页容量，失败只能整页重试。

## 边界与常见误解

**误解一：以为游标有 `close()`。** 源码里 `ram_cursor` 与 `ram_indexes_cursor` 都没有 `close` 成员函数。生命周期就是对象作用域：析构即结束，`pull` 读到 `false`/0 条就是自然读完。破坏性窗口不是通过 `close` 通知的，而是下一次 `pull` 用 `contended_k` 表达。

**误解二：以为可以在取页中途切换存储顺序与广度优先。** 不能。顺序在 `open` 时由 `starts` 是否为空决定，之后 `breadth_first()` 的判据固定不变。两种顺序共用 `cursor_walk` 与分片游标，但位图只属于广度优先那一支——存储顺序从未开过位图，谈不上「切换时重置已读状态」。

**误解三：以为 `visited_` 记录访问顺序。** 它只标「已访问」，一位一节点；顺序在 `frontier_` 的入队次序里。`expanded_` 是出队游标，`pull` 每写一条就前进一格。想从位图还原顺序是不可能的。

**误解四：以为广度优先游标会在新批次发布后自动看到新节点。** 不会。它不 `refresh`，位图按打开时的水印开，大于等于快照的邻居被跳过。要读新数据得关掉旧游标、重新 `open`。

**误解五：以为 `refresh()` 会把停在末尾的游标重新拉回第一条。** 不会。只有原本 past-end 的游标才把 `current_` 挪到新水印，仍然是 past-end；必须显式 `seek(0)` 才重新进入可见区域。测试里 parked 游标的行为就是这条规则的证据。

**误解六：以为 `pull` 返回 0 条就一定读完了。** 不一定。纪元失效时也返回 0 条，但状态是 `contended_k`。调用方必须看状态，不能只看条数。

**误解七：以为「每个分片一个游标」意味着每个分片一套访问位图。** 不是。位图是整索引一份、按分片切成首尾相接的位段；每分片一个的是 `ram_cursor`（负责定位与暂存邻居）。分片数出现在 `visited_bases_` 的长度上，而不是位图的份数上。

**误解八：以为 `links_offsets` 与键数等长。** 它是「边界」数组，长度是条目数加一，最后一项是整条边磁带的长度。第 `i` 条记录的邻居区间是 `offsets[i]` 到 `offsets[i+1]`。

**误解九：以为存储顺序也按访问位图去重。** 不去重。存储顺序按 ID 递增每个节点恰好给一次，重复键是不同节点各自的键——它不去重键，也不需要位图。去重是广度优先特有的需求：同一条边可能从多个起点到达。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/utilities/ram_walks.hpp` | `cursor_order_t` / `stored_k` / `breadth_first_k` | 两种顺序的枚举与打开时的二选一 |
| `include/usearch/utilities/ram_walks.hpp` | `breadth_first_walk` / `visited_` / `visited_bases_` / `lanes_k` | 每节点一 bit、分片拼接的访问位图 |
| `include/usearch/utilities/ram_walks.hpp` | `visit` / `expand` / `frontier_` / `expanded_` | 去重入队与按发现顺序出队 |
| `include/usearch/utilities/ram_walks.hpp` | `cursor_walk` / `next` / `next_stored_` / `breadth_first` | 两支共用的驱动出口 |
| `include/usearch/basic/ram_indexes.hpp` | `ram_indexes_cursor` / `open` / `pull` | 分片游标的建立、分页拉取与纪元检查 |
| `include/usearch/basic/ram_index.hpp` | `ram_cursor` / `seek` / `follow` / `refresh` | 单分片定位、邻居暂存与水印刷新 |
| `include/usearch/dense/ram_index.hpp` | `ram_cursor` / `staged_neighbors_` / `location_` | 定宽邻居行版游标的首槽锁与暂存 |
| `include/usearch/utilities/types.hpp` | `shard_node` / `u1x64_t` / `divide_round_up` | 队列坐标、位图字与分片位段长度 |
| `include/usearch/dense/ram_indexes.hpp` | `ram_indexes_cursor` / `links_offsets_t` | 稠密分片上的游标别名与边磁带类型 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`utilities/ram_walks.hpp` 中 `cursor_walk`、`include/usearch/basic/ram_indexes.hpp` 中 `ram_indexes_cursor` 的原始实现，本页所有符号的出处。
- [USearch C API 头文件](https://github.com/unum-cloud/usearch/blob/main/c/usearch/dense_index.h)：游标 `open`/`next` 风格接口的公开调用面，展示了键跨度与边磁带如何交给调用方。
- [ breadth-first search（Wikipedia）](https://en.wikipedia.org/wiki/Breadth-first_search)：访问位图 + 先进先出队列这一经典组合的背景，本页的 `visited_` 与 `frontier_` 是它的分片化实现。

## 与主核 / AI 的关系

主核在做全表导出、索引重建与一致性快照时，会遇到同一个问题：读者要一个稳定切面，写者不能停。这一页给出四条可迁移的约束。

**第一，切面要用一个可加载的数或纪元表达。** USearch 用逐分片水印管「读到哪」，用整索引纪元管「结构还在不在」，两者正交。给 agent 设计导出口时，先想清楚这两类失效要不要分开——混成一个布尔会把「新数据没看到」和「结构已经变了」搅在一起。

**第二，顺序是一种打开参数，不是一项运行时状态。** 两种读法共用驱动器、只在打开时二选一，省掉了中途换序时「要不要保留已读集合」的难题。agent 生成的遍历接口若允许多种顺序，最好把顺序固定在构造期，并明确每种顺序各自需要哪些辅助结构。

**第三，去重集合和顺序队列要分开存。** `visited_` 只回答「见过没」，`frontier_` 才回答「下一个是谁」。把两者合并成一个结构会让「已访问但不能再输出」这件事无法表达。

**第四，输出所有权要写进接口。** 游标只写调用方给的跨度与竞技场，不自己分配结果。这让批量导出可以复用缓冲区、 predictable 地规划内存——代价是容量不足时要准备整页重试。
