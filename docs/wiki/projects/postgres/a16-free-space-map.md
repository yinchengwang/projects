---
project: postgres
feature: free-space-map
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/freespace/freespace.c
    symbols: [GetPageWithFreeSpace, RecordPageWithFreeSpace, RecordAndGetPageWithFreeSpace]
---

# 空闲空间映射 FSM

<figure class="wiki-viz" data-viz="postgres-a16-free-space-map" data-kind="flow-chart" data-title="空闲空间映射 FSM：页内二叉树与近似档位"></figure>

## 一句话职责



FSM 以可快速搜索的近似记录，帮助写入路径找到可能容纳新数据的关系页。

FSM 以可快速搜索的近似记录，帮助写入路径找到可能容纳新数据的关系页。每个堆页对应一字节的档位，页内是二叉树、页间也是树，查的时候从根往下走。

FSM 以可快速搜索的近似记录，帮助写入路径找到可能容纳新数据的关系页。每个堆页对应一字节的档位，页内是二叉树、页间也是树，查的时候从根往下走。

## 先讲个场景



一张表刚插入了很多行又被删了大半。现在你要再插一行：得找一页还有空位的堆页。可这张表可能有一亿页 —— 从头扫一遍是一亿次读页，没人受得了。
PostgreSQL 的办法是给每张表配一张「空闲空间映射」（Free Space Map）：每个堆页对应一个字节，写着一个 0 到 255 的档位，表示这一页大约还剩多少空间。这一亿字节不是散在表里，而是单独存在关系的另一个 fork 文件里，按「树」来排：一页里有一棵二叉树，叶子就是各个堆页的档位；品页之上还有「上层的品页」，装着下层页的最大值。找的时候从树根往下走，一路挑最大的子树，几步就能定位到一页。
关键在于它是**近似**的：一字节表示不了精确字节数，档位之间是四舍五入取下的。所以找到的页不保证真放得下 —— 调用方上锁后会核验实际空间，不够就再记录、再找。这个机制不做「找得精准」的承诺，只做「大多数时候不必瞎扫」的加速。

## 数据结构长什么样



### `FSMPageData`：一页 FSM 的布局

头是 `int fp_next_slot` —— 一个轮转起点。注释解释了它为什么是 `int` 而不是更自然的 `uint16`：它**不加排他锁也会被更新**（各个后端各自往前挪，以此分散负载），而 `int` 更容易被原子地读写。后面是 `uint8 fp_nodes[FLEXIBLE_ARRAY_MEMBER]`。

节点按数组排：前 `NonLeafNodesPerPage`（= `BLCKSZ / 2 - 1`，8K 页时是 4095）个是内部节点，接着 `LeafNodesPerPage` 个是叶子，叶子数等于 `SlotsPerFSMPage`。内部节点记的是两个孩子的最大值，根在下标 0，孩子的下标是 `2x+1` 与 `2x+2`，父节点是 `(x-1)/2`。

### 一棵逻辑树

`FSMAddress{ int level; int logpageno; }` 是逻辑地址：`level` 是树上的层（`FSM_BOTTOM_LEVEL` 为 0，`FSM_ROOT_LEVEL` 为 `FSM_TREE_DEPTH - 1`），`logpageno` 是该层内的页号。

`FSM_TREE_DEPTH` 的取值是有讲究的：要能寻址到 2^32-1 个块，而 1626 是最小的满足 1626^3 ≥ 2^32-1 的数；256 是满足 256^4 ≥ 2^32-1 的最小数。所以当每页能装 1626 个以上槽时用 3 层，否则用 4 层 —— 源码注释说「实际上 4096 字节是最小的能用 3 层的块大小」。

### 地址换算

`fsm_get_location(heapblk)` 直接算：`logpageno = heapblk / SlotsPerFSMPage`、`slot = heapblk % SlotsPerFSMPage`。`fsm_logical_to_physical(addr)` 才是把逻辑地址翻成物理块号的地方：先把 logpageno 乘成「它最左边的叶页编号」，再从下往上累加各级有哪些页的号，得到该页在文件里的偏移块号。源码里这段循环写了 `FSM_TREE_DEPTH` 次，最后减去 level 再减一。

### 两个换算表

从空闲字节数到档位，和从档位到字节数，是两张不对等的表：空闲量往下取整（宁可少报）、需求量往上取整（宁可多要）。所以一个 `spaceNeeded` 的请求换来的 `min_cat`，必然大于等于任何真实满足该需求的页的实际档位。### 为什么要用树，而不是一张表

如果每一页的档位只是顺序存成一个大数组，找「第一个档位够大的页」就只能从头扫；一万页的关系就要读很多个块。把档位组织成二叉树之后，每个内部节点记的是它那棵子树里所有叶子的最大值。于是只要看根，就知道「这整页里有没有够大的」；有就沿着两个孩子中够大的那一个往下走，走到底就是那个叶子。查找代价从「与页数成正比」变成了「与树高成正比」，而树高只有三层或四层。

页内的树只覆盖这一页要表示的那么多页；页与页之间再套一层同样的结构：上一层的每个槽位记的是下一层某一页里的最大值。两层叠起来，层级数与每页槽数的乘方就能覆盖整个 32 位的块号空间。源码里专门算过：每页槽数不小于一千六百二十六时可以用三层，否则用四层；默认的块大小下是三层。

### 树的数组下标怎么来的

节点按「先上层后叶子」的顺序放进一个字节数组。内部节点在数组靠前的那一段，叶子紧跟在后。这样的排布使得「由叶子求父、由父求左右孩子」都只是简单的整数算术，不用额外存指针。整页读进来就自带完整的树，改一个叶子只需把它的祖先重新算一遍。

### 一句话讲清三种坐标

堆块号是「表里第几页」；逻辑地址是「第几层、这一层里的第几页」；物理块号是「这个 fork 文件里的第几个块」。前两者之间只是除法与取余，后两者之间是一段累加计算 —— 因为各层的页在文件里是交错排的，不是按层连续放。源码里那个按层循环的换算函数，就是在算「排在我前面的所有页一共有多少页」。

## 机制是什么



Free Space Map 是关系 FSM fork 中的页级空闲空间摘要树：叶节点对应主关系中的堆块，每项用一个字节量化可用空间；上层节点保存子树最大类别，供搜索剪枝。它服务于堆表及需要 FSM 的索引访问方法，减少为找空位而逐页探测的成本。

它不是页内空间的权威事实，也不预留空间或锁定候选页。并发插入、页变化和近似量化会令候选失准；调用方必须取得目标页锁后检查实际空间，不足时更新 FSM 并重试，找不到候选则可扩展关系。页布局与 tuple 插入仍由相应访问方法负责，FSM 不替代它们。

FSM（Free Space Map）为每个堆页记录一个字节的「空闲空间档位」，存在关系的独立 fork（`FSM_FORKNUM`）里。写入路径先问它「哪页有空」，再对返回的页上锁并核验实际空间 —— FSM 只提供候选，正确性由调用方检查。它也不会在页够空间时立刻更新自己；增量的维护大部分发生在 vacuum 与页操作时。

它不涉及锁、事务或 WAL 语义：FSM 的写入走 `MarkBufferDirtyHint`，被当作可以丢失的提示信息（hint）。即便崩溃后 FSM 不一致，`fsm_rebuild_page` / `FreeSpaceMapVacuum` 可以修回来 —— 这正是「近似」带来的自由：它不需要精确，只需要有用。

FSM（Free Space Map）为每个堆页记录一个字节的「空闲空间档位」，存在关系的独立 fork（`FSM_FORKNUM`）里。写入路径先问它「哪页有空」，再对返回的页上锁并核验实际空间 —— FSM 只提供候选，正确性由调用方检查。它也不会在页够空间时立刻更新自己；增量的维护大部分发生在 vacuum 与页操作时。

它不涉及锁、事务或 WAL 语义：FSM 的写入走 `MarkBufferDirtyHint`，被当作可以丢失的提示信息（hint）。即便崩溃后 FSM 不一致，`fsm_rebuild_page` / `FreeSpaceMapVacuum` 可以修回来 —— 这正是「近似」带来的自由：它不需要精确，只需要有用。

要理解 FSM 的地位：它是「一个好用的索引」，不是「一个必须正确的事实来源」。所以它的更新可以走 hints、可以在崩溃后丢弃、可以在 vacuum 时被重算；这让它在热路径上做得足够便宜。

## 怎么实现的



空间量化在 `freespace.c` 的 `fsm_space_avail_to_cat` 与 `fsm_space_needed_to_cat` 中完成。可用量向下归类，需求向上归类，减少把不足的页误当成确定可用；最高类别专门表示至少 `MaxFSMRequestSize` 的空间。因而记录有损，读回类别下界也只是估值。

FSM 页组成多层树。`fsm_get_location` 将 heap block 映射到叶页和槽位；`fsm_get_parent`、`fsm_get_child` 在各层间导航；`fsm_logical_to_physical` 将逻辑层级地址映射为 FSM fork 中深度优先排列的物理块。`fsm_search` 从根开始，按每页子树最大类别向下选择候选。若叶项指向关系末尾之外，会清掉该项并重新搜索；若下层实际最大值与上层摘要不一致，则回写上层并从根重试。

`GetPageWithFreeSpace` 将字节需求转为类别后发起查找。`RecordPageWithFreeSpace` 只更新叶项；提高可用空间时，上层摘要不一定立即可见，`FreeSpaceMapVacuum` 或 `FreeSpaceMapVacuumRange` 才递归重算上层。`RecordAndGetPageWithFreeSpace` 合并更新与再搜索，优先尝试同一 FSM 页内的合适槽位以减少锁操作和搜索距离。

FSM 页经缓冲管理器读取并由 buffer lock 保护；更新是提示型数据而非 WAL 保护的业务事实。`fsm_readbuf` 以可清零处理的读取模式面对损坏或撕裂页，并在并发初始化时取得排他锁后复核新页状态。搜索和更新之间允许竞争，过时的摘要会由后续搜索修补或 vacuum 重建。裁剪关系时由 `FreeSpaceMapPrepareTruncateRel` 处理尾部记录与物理截断准备，避免让候选越过主 fork 尾部。

`freespace.c` 维护逻辑层：`GetPageWithFreeSpace` 把需求换成档位并调 `fsm_search`；`RecordPageWithFreeSpace` 把实际空闲量换成档位后调 `fsm_set_and_search`；`RecordAndGetPageWithFreeSpace` 把两者合并成一次（在同一页 FSM 上设置并顺手搜索，尽量返回靠近旧页的块）。`fsm_search` 从根往下走逻辑树，在每层读一页 FSM、用 `fsm_search_avail` 在当前页的二叉树里找满足档位的槽；找不到就把父节点的值改为这一页的真实最大值再重试。

`fsmpage.c` 管页内细节：`fsm_get_avail` / `fsm_set_avail` 读写某个叶子；`fsm_set_avail` 改完后沿着 `parentof` 往上，把每个父节点设成两个孩子中的最大值，值不变就停；`fsm_search_avail` 在二叉树里找第一个满足条件的叶子（可按 `advancenext` 从 `fp_next_slot` 附近开始，以分散多个后端的访问）；`fsm_truncate_avail` 与 `fsm_rebuild_page` 用于批量重整。

维护路径是 `FreeSpaceMapVacuum` 与 `FreeSpaceMapVacuumRange`，它们递归遍历并把上层节点的值修正为下层实际的最大值。修改这些页时的并发保护就是缓冲池的锁：设置要用排他锁，搜索只用共享锁。

`freespace.c` 维护逻辑层：`GetPageWithFreeSpace` 把需求换成档位并调 `fsm_search`；`RecordPageWithFreeSpace` 把实际空闲量换成档位后调 `fsm_set_and_search`；`RecordAndGetPageWithFreeSpace` 把两者合并成一次（在同一页 FSM 上设置并顺手搜索，尽量返回靠近旧页的块）。`fsm_search` 从根往下走逻辑树，在每层读一页 FSM、用 `fsm_search_avail` 在当前页的二叉树里找满足档位的槽；找不到就把父节点的值改为这一页的真实最大值再重试。

`fsmpage.c` 管页内细节：`fsm_get_avail` / `fsm_set_avail` 读写某个叶子；`fsm_set_avail` 改完后沿着 `parentof` 往上，把每个父节点设成两个孩子中的最大值，值不变就停；`fsm_search_avail` 在二叉树里找第一个满足条件的叶子（可按 `advancenext` 从 `fp_next_slot` 附近开始，以分散多个后端的访问）；`fsm_truncate_avail` 与 `fsm_rebuild_page` 用于批量重整。

维护路径是 `FreeSpaceMapVacuum` 与 `FreeSpaceMapVacuumRange`，它们递归遍历并把上层节点的值修正为下层实际的最大值。修改这些页时的并发保护就是缓冲池的锁：设置要用排他锁，搜索只用共享锁。

写入路径用 `RecordAndGetPageWithFreeSpace` 把「报告旧页的实际空间」和「再要一个候选页」合成一次调用：它只在旧页所在的那一页 FSM 里设置并顺手搜索，尽量返回靠近旧页的块，省掉一次从根出发的往返。找不到了才回退到完整的 `fsm_search`。

代码的边界处理也值得记：`fsm_readbuf(rel, addr, extend)` 在 `extend` 为真时会扩展 FSM fork 的页；不扩展时读到不存在的页就返回无效缓冲，调用方按「没有数据」处理。

## 一次操作里数据怎么变



### 一次 `RecordPageWithFreeSpace`

`RecordPageWithFreeSpace(rel, heapBlk, spaceAvail)` 只有两步：把 `spaceAvail` 换成档位 `new_cat = fsm_space_avail_to_cat(spaceAvail)`；`fsm_get_location` 求出 `addr` 与 `slot`；调 `fsm_set_and_search(rel, addr, slot, new_cat, 0)`。后者读入这一页 FSM（`fsm_readbuf`，没有就扩展）、拿排他锁、`fsm_set_avail(page, slot, new_cat)` 改叶子并往上「冒泡」重算父节点，`MarkBufferDirtyHint` 标记脏页，然后放锁。

注释还提醒了一点：如果新值**高于**旧值，上层的父节点可能仍是旧的小值，直到下一次 `FreeSpaceMapVacuum` 才会被纠正 —— 也就是说，增大空闲量不保证立刻能被搜到，但减小会立刻生效。

### 一次 `GetPageWithFreeSpace` 与 `fsm_search`

`GetPageWithFreeSpace(rel, spaceNeeded)` 把需求换成 `min_cat`，调 `fsm_search(rel, min_cat)`。函数从 `FSM_ROOT_ADDRESS` 开始循环：读这一页 FSM，拿共享锁，调 `fsm_search_avail(buf, min_cat, (addr.level == FSM_BOTTOM_LEVEL), false)` 找第一个值 ≥ `min_cat` 的槽。找到后：若已在底层，`fsm_get_heap_blk(addr, slot)` 得堆块号；再看 `fsm_does_block_exist` —— 块超关系末尾就把该槽置 0、标脏、放手，并把 `restarts` 加一后从根重来。若还没到底层，`fsm_get_child(addr, slot)` 往下走一层。

在中间某层没找到（说明上层抄的值过期），`fsm_get_parent` 找父、`fsm_set_and_search(rel, parent, parentslot, max_avail, 0)` 把父节点改成这一页「实际最大」的值，然后从根重来。`restarts` 超过 10000 就返回 `InvalidBlockNumber`。### 请求接入的整条路径

写入路径在找不到能放下的页时，会拿着需要的空间大小来问 FSM。这个大小先被换算成一个档位：把字节数除以每一档的步长并向上取整。然后搜索从根页开始，读取这一页、加共享锁、在当前页的树里找满足档位的叶子。如果当前不是最底层，找到的叶子其实是「下一层哪一页可能够大」的提示，顺着它再往下一层。走到底层，叶子的槽号配合它所属的页编号，就能换算回堆里的块号。

真实的 FSM 并不会总那么理想。上层记的值可能比下层更小 —— 因为某个页之前只有很少空闲，后来被删除腾出了空间，而这条消息只写到了叶子、没有沿树一路改上去。这时搜索会在某一层发现「上层说没有，其实下层有」，于是它把这一页的实际最大值写回父节点，然后从根重新开始。这样虽然多走了一趟，但下次就能找到了。

## 边界与常见误解



- 以为 FSM 记的是精确空闲空间：每页只有一字节、256 档，得到的只是下界；找到的页仍可能放不下。
- 以为 FSM 在共享内存里：它存在关系自己的 `FSM_FORKNUM` fork 里，随关系持久化；只是读写时经过缓冲池缓存。
- 以为找不到页就等于没空间：`fsm_search` 返回无效块号意味着 FSM 里没有满足的档位，调用方应当扩展关系，但可能只是映射没更新。
- 以为 `RecordPageWithFreeSpace` 一定会让空间「立刻可被找到」：值变大时上层节点可能还是旧值，要等 vacuum 修正。
- 以为 `fp_next_slot` 只是统计：它被用来让多个后端从不同槽位开始找，减少「都挑同一个页」的碰撞。
- 以为页内树要重建：`fsm_set_avail` 改一个叶子后只往上一路取最大值，父节点没变就提前停止。
- 以为地址就是块号：`FSMAddress` 是（层，页内编号）的逻辑坐标，`fsm_logical_to_physical` 才把它换成一个物理块号。
- 以为搜索一定终止：源码给了 `restarts > 10000` 的紧急刹车，宁可返回「找不到」也不无限重试。
- 以为 FSM 能替代插入时的检查：返回的页只是「大概够」，调用方拿到锁后必须再量一遍；不够就写回真实值重来。
- 以为页里存的是二进制堆：不是，源码里写的是一个按层序排布的固定长度数组，靠整数算术找父子。
- 以为空闲空间图只在插入时更新：删除、修剪、vacuum 与许多页内操作都会报告更新；但那些只是尽力而为，整体的一致性靠 vacuum 的递归重建。

## 关键取舍



FSM 用字节类别与分层最大值换取紧凑存储和树搜索速度，代价是误差、过时摘要及偶发重试。若换成每页精确字节数并实时维护所有祖先节点，空间和写入锁竞争都会增加；若换成每次扫描主关系页，则无需摘要维护，却会把寻位开销转为大量随机读。FSM 选择容忍可修复的假阳性/假阴性，由页锁后的真实检查兜底。

- **每页只存一字节**：256 档 + 一个特殊的最大档；换成存精确值能省去核验，但映射会大 256 倍，无法快速读完。
- **页内页外两层树**：页内二叉树让一次「这一页里还有没有够大的槽」只看根就能答；页间树把定位从线性扫变成沿树走。换成只有一层数组就得线性找。
- **允许上层的值过期**：搜索时遇到「下层对不上」就顺手修；换成每次改叶子都把父链全改对会要跨页写多页。
- **把 FSM 当提示而非事实**：更新可以走 hint 路径、崩溃后可以丢，靠 vacuum 恢复；代价是调用方必须自己核验。
- **`fp_next_slot` 团转**：多个后端从不同槽位开始找，避免都往同一页上撞；代价是同一时间多个后端可能挑到不同页。

- **每页只存一字节**：256 档 + 一个特殊的最大档；换成存精确值能省去核验，但映射会大 256 倍，无法快速读完。
- **页内页外两层树**：页内二叉树让一次「这一页里还有没有够大的槽」只看根就能答；页间树把定位从线性扫变成沿树走。换成只有一层数组就得线性找。
- **允许上层的值过期**：搜索时遇到「下层对不上」就顺手修；换成每次改叶子都把父链全改对会要跨页写多页。
- **把 FSM 当提示而非事实**：更新可以走 hint 路径、崩溃后可以丢，靠 vacuum 恢复；代价是调用方必须自己核验。
- **`fp_next_slot` 团转**：多个后端从不同槽位开始找，避免都往同一页上撞；代价是同一时间多个后端可能挑到不同页。
- **更新不保证上层同步**：`RecordPageWithFreeSpace` 只改叶子并上冒到一个父节点值不变为止；要让「变大的空间」立刻可搜，得等 `FreeSpaceMapVacuum`。用「可能搜不到」换「写入便宜」。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/freespace/freespace.c` | `GetPageWithFreeSpace` | 将空间需求转成类别并查询候选页 |
| `src/backend/storage/freespace/freespace.c` | `RecordPageWithFreeSpace` | 更新某个 heap block 对应的叶槽 |
| `src/backend/storage/freespace/freespace.c` | `RecordAndGetPageWithFreeSpace` | 合并候选页状态更新与再搜索 |
| `src/backend/storage/freespace/freespace.c` | `fsm_search`、`fsm_vacuum_page` | 树搜索与上层摘要维护 |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/freespace/freespace.c` | `GetPageWithFreeSpace` | 按所需空间找候选堆页 |
| `src/backend/storage/freespace/freespace.c` | `RecordPageWithFreeSpace` | 把某堆页的空闲量写入 FSM |
| `src/backend/storage/freespace/freespace.c` | `fsm_search` | 沿逻辑树自上而下搜索 |
| `src/backend/storage/freespace/freespace.c` | `fsm_set_and_search` | 排他锁下设置一槽并可选搜索 |
| `src/backend/storage/freespace/freespace.c` | `fsm_logical_to_physical` | 逻辑地址 → 物理块号 |
| `src/backend/storage/freespace/fsmpage.c` | `fsm_set_avail` / `fsm_search_avail` | 页内二叉树的写入与查找 |
| `src/include/storage/fsm_internals.h` | `FSMPageData` | 一页 FSM 的头与节点数组 |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/freespace/freespace.c` | `GetPageWithFreeSpace` | 按所需空间找候选堆页 |
| `src/backend/storage/freespace/freespace.c` | `RecordPageWithFreeSpace` | 把某堆页的空闲量写入 FSM |
| `src/backend/storage/freespace/freespace.c` | `fsm_search` | 沿逻辑树自上而下搜索 |
| `src/backend/storage/freespace/freespace.c` | `fsm_set_and_search` | 排他锁下设置一槽并可选搜索 |
| `src/backend/storage/freespace/freespace.c` | `fsm_logical_to_physical` | 逻辑地址 → 物理块号 |
| `src/backend/storage/freespace/fsmpage.c` | `fsm_set_avail` / `fsm_search_avail` | 页内二叉树的写入与查找 |
| `src/include/storage/fsm_internals.h` | `FSMPageData` | 一页 FSM 的头与节点数组 |

## 参考



- [PostgreSQL 官方文档：空闲空间映射](https://www.postgresql.org/docs/current/storage-fsm.html)
- [PostgreSQL 官方文档：数据库物理存储布局（FSM fork）](https://www.postgresql.org/docs/current/storage.html)

- [PostgreSQL 官方文档：数据库物理存储](https://www.postgresql.org/docs/current/storage.html)
- [PostgreSQL 官方文档：VACUUM 与空闲空间映射](https://www.postgresql.org/docs/current/routine-vacuuming.html)
- [PostgreSQL 源码：freespace.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/freespace/freespace.c)
- [PostgreSQL 源码：freespace README](https://github.com/postgres/postgres/blob/master/src/backend/storage/freespace/README)

- [PostgreSQL 官方文档：数据库物理存储](https://www.postgresql.org/docs/current/storage.html)
- [PostgreSQL 官方文档：VACUUM 与空闲空间映射](https://www.postgresql.org/docs/current/routine-vacuuming.html)
- [PostgreSQL 源码：freespace.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/freespace/freespace.c)
- [PostgreSQL 源码：freespace README](https://github.com/postgres/postgres/blob/master/src/backend/storage/freespace/README)
- [PostgreSQL 源码：fsmpage.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/freespace/fsmpage.c)
- [PostgreSQL 源码：fsm_internals.h](https://github.com/postgres/postgres/blob/master/src/include/storage/fsm_internals.h)

## 与主核 / AI 的关系



在主核中，FSM 是存储层提供的候选定位提示，写入路径仍需在缓冲池页锁下验证和修改实际页。它不构成事务可见性、空间预留或持久化承诺；AI 可用它解释“为什么找页很快但仍可能重试”，不应把 FSM 记录当作当前页空间的精确测量。

FSM 的取值思路对很多索引结构都适用：把「找一块够大的空位」变成「在一棵记录子树最大值的树上二分」。它也是一个「松散一致性」的例子：数据可以稍微过期，读者自己核验，后台再统一修。

FSM 的取值思路对很多索引结构都适用：把「找一块够大的空位」变成「在一棵记录子树最大值的树上二分」。它也是一个「松散一致性」的例子：数据可以稍微过期，读者自己核验，后台再统一修。

