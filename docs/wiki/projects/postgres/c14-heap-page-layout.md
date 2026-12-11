---
project: postgres
feature: heap-page-layout
title: 堆页物理布局、槽位增长与碎片整理
page_type: feature
schema_version: 2
refs:
  - path: src/include/storage/bufpage.h
    symbols: [PageHeaderData, PageGetFreeSpace, PageGetItemId, PageGetItem, PageGetMaxOffsetNumber]
  - path: src/include/storage/itemid.h
    symbols: [ItemIdData, LP_UNUSED, LP_NORMAL, LP_REDIRECT, LP_DEAD, ItemIdGetOffset]
  - path: src/backend/storage/page/bufpage.c
    symbols: [PageInit, PageAddItemExtended, PageGetFreeSpace, PageRepairFragmentation]
  - path: src/backend/access/heap/hio.c
    symbols: [RelationPutHeapTuple, RelationGetBufferForTuple]
---

# 堆页物理布局、槽位增长与碎片整理

## 先讲个场景

想象一个活页笔记本，每页纸都印好了页眉，页眉上记着这一页的几件事：这页最后一次被改是什么时候、有没有被撕坏、正文从哪写到哪。

这本笔记本有个古怪的规矩：**正文不是从上往下写的，而是从下往上写**。你要加一段内容，就把它贴在纸的最底下，往上堆。而目录（第几段在第几行）是从上往下填的。

于是两个方向对着长，中间的空白越来越小。等到目录的下边缘碰上正文的上边缘，这页就满了，你得换下一页。

为什么不两个都从上往下写？因为那样你永远不知道「这页还剩多少地方」——正文的长度是变化的，目录的长度也是变化的，两个都在动，剩余空间就变成了「要在文件里找空洞」的问题。而**从上往下、从下往上对向生长**，剩余空间永远是中间那一条连续的缝，两个数字一减就出来了。

PostgreSQL 的堆页就是这个笔记本。页眉叫 `PageHeaderData`，目录叫 line pointer 数组（每条是一个 `ItemIdData`），正文是元组（tuple）的真实数据。这一页要讲的就是：这三个部分各自的字节在哪里、谁指向谁、插入一条记录时哪些数字会变、以及**删掉记录之后那些字节为什么不回来**。

## 一句话职责

`PageHeaderData` 用 24 个字节记住一页的 WAL 位置、校验和、空闲区上下界与待清理事务，让「页内还有多少空间」和「第 N 个元组在哪」都能 O(1) 回答，而不需要扫整页。

## 机制是什么

### 它解决什么

三个问题：

1. **页内寻址**：给定一个 `(page, itemOffsetNumber)`，怎么在不扫全页的前提下找到那条元组的字节？
2. **空间核算**：插入一条 52 字节的元组之前，怎么 O(1) 判断放不放得下？
3. **版本追溯**：崩溃恢复时，哪些页需要重放 WAL、哪些页已经落盘可以跳过？

### 它不解决什么

四个明确的边界，都容易被误解：

- **不解决跨页**：`PageHeaderData` 只管一页。一条记录超过约 2 KB 时由 TOAST 拆到另一张表（见 c08），堆页本身不会跨页存一条记录。
- **不解决空间回收**：删掉一条元组后它占的字节不会立刻还给空闲区，只是把槽位标成 `LP_DEAD`。真正的回收要靠 `VACUUM` 或页内 prune（见 c02）。**「删除不等于腾出空间」是新手最常踩的坑。**
- **不解决并发**：页头里的数字不是原子更新的。并发插入由 buffer content lock 保护（见 a01），页头本身没有版本号或序列号。
- **不判断 MVCC 可见性**：通用 page API 完全不看 xmin/xmax。可见性判断在 `heapam` 层（见 c04）。**页层只负责「字节在哪、多长、什么状态」，不负责「这条记录对当前事务可见吗」。**

### 上下游是谁

- **上游**：`bufmgr.c` 把页从磁盘读进 shared_buffers，读进来的 `Page` 就是 `char *` 指向的 8 KB。页头在这一步被 `PageInit` 或从磁盘反序列化出来。
- **下游**：`hio.c` 的 `RelationGetBufferForTuple` 选页、`RelationPutHeapTuple` 调 `PageAddItem` 落元组；`heapam` 的顺序扫描通过 `PageGetMaxOffsetNumber` + `PageGetItemId` 逐条取。
- **邻居**：索引页用的是同一套 `PageHeaderData`，差别只在 `pd_special` 指向的特殊区里放了索引自己的元数据（B-tree 放 `BTMetaPageData`）。**同一套页格式被多种页类型复用，这是 PG 存储层最省事的设计之一。**

## 数据结构长什么样

页头 24 字节，字段与宽度全部来自 `src/include/storage/bufpage.h` 的 `PageHeaderData`：

```c
typedef struct PageHeaderData
{
    PageXLogRecPtr pd_lsn;              /* 8 B  WAL 位置 */
    uint16         pd_checksum;         /* 2 B  校验和 */
    uint16         pd_flags;            /* 2 B  标志位 */
    LocationIndex  pd_lower;            /* 2 B  空闲区起点 */
    LocationIndex  pd_upper;            /* 2 B  空闲区终点 */
    LocationIndex  pd_special;          /* 2 B  特殊区起点 */
    uint16         pd_pagesize_version; /* 2 B  页大小+版本（打包） */
    TransactionId  pd_prune_xid;        /* 4 B  最早可清理 xid */
    ItemIdData     pd_linp[FLEXIBLE_ARRAY_MEMBER];  /* 槽位数组，长度不定 */
} PageHeaderData;
```

`LocationIndex` 是 `typedef uint16 LocationIndex;`——**2 字节**，所以 8 KB 页的偏移用 16 位就够（最大 65535 > 8192），32 KB 页刚好卡在上限内。

**24 字节里一个 padding 都没有**，因为 `8 + 2+2+2+2+2+2 + 4 = 24`，每个字段的偏移都自然满足自身对齐要求。这不是巧合：如果 `pd_prune_xid` 排到中间，后面就会出现 2 字节空洞，页头变 26 字节——**每页多付 2 字节，乘以几十 GB 的库就不是小数目**。

为什么 `pd_lsn` 必须放第一位？因为它是唯一需要 8 字节对齐的字段。排在若干 2 字节字段之后，编译器会在它前面插 padding 把它顶到 8 的倍数上，页头立刻就超了。**「宽字段在前、窄字段在后」是 C 结构体压尺寸的通用手法**，`PageHeaderData` 是教科书级例子。

为什么三个边界字段都用 2 字节而不是 `int`？因为它们存的是页内偏移，页最大 32 KB，15 位就够。三个字段各省 2 字节共 6 字节——**页头从 30 压到 24，省了 20%**。

<figure class="wiki-viz" data-viz="heap-header-struct" data-kind="struct-layout" data-title="PageHeaderData 物理布局（24 字节，零 padding）"></figure>

### 槽位：4 字节的位域

槽位不是指针，是**位域**：

```c
typedef struct ItemIdData
{
    unsigned lp_off:15,     /* 元组在页内的偏移 */
             lp_flags:2,    /* 槽位状态 */
             lp_len:15;     /* 元组的字节长度 */
} ItemIdData;
```

`15 + 2 + 15 = 32` 位，正好 4 字节。**没有 padding，也没有浪费位**。

为什么偏移只用 15 位？因为 32 KB 是 PG 允许的最大页大小（`BLCKSZ` 上限），32768 需要 16 位，但最高位留给长度用不上。**这是「按最坏情况省一位」的典型做法。**

`lp_flags` 四个取值，定义在 `itemid.h`：

| 值 | 宏 | 含义 | `lp_len` |
|---|---|---|---|
| 0 | `LP_UNUSED` | 空槽位，可立即复用 | 必须为 0 |
| 1 | `LP_NORMAL` | 正常指向一条元组 | > 0 |
| 2 | `LP_REDIRECT` | HOT 重定向，指向另一个槽位 | 必须为 0 |
| 3 | `LP_DEAD` | 已死，可能有存储也可能没有 | 任意 |

**`LP_REDIRECT` 是 HOT 更新的关键。** 一条记录被 UPDATE 但新版本还在同一页时，旧槽位不指向元组，而是指向新槽位——这样所有指向旧槽位的索引都不必更新。**索引省下的写放大，代价是堆页上要有重定向链条。**

还有一个容易忽略的细节：`ItemIdData` 是**位域而非独立字段**，所以取值必须用宏。`ItemIdGetOffset(itemId)` 展开成 `((itemId)->lp_off)`，读的是那 15 位；`ItemIdSetNormal(itemId, off, len)` 一次性写三个域。**直接赋 `lp_off` 在某些编译器上会被位域符号性坑到**——`unsigned` 位域是良定义的，但如果哪天有人把 `unsigned` 改成 `signed`，15 位偏移一旦超过 16383 就会变负数。这也是为什么 `BLCKSZ` 的 32 KB 上限不只是「省一位」的结果，还是这套位域语义能成立的前提。

### 三者谁指向谁

<figure class="wiki-viz" data-viz="heap-space-scale" data-kind="struct-layout" data-title="堆页布局与三段字节结构"></figure>

**三条边界把一页切成四段**，全部可以从 `PageHeaderData` 的三个字段读出来：

| 边界 | 含义 | 谁在动它 |
|---|---|---|
| `pd_lower` | 空闲区起点（= 页头 + 槽位数组的终点） | 每插一条槽位 `+= 4` |
| `pd_upper` | 空闲区终点（= 元组数据区的起点） | 每写一条元组 `-= MAXALIGN(len)` |
| `pd_special` | 特殊区起点（堆页一般等于页大小） | 建页时定下，之后不变 |

**图上点任一段**会展开那一层的字节结构：页头是 8 个字段、槽位是 15+2+15 的位域、元组头是 union 加两个 infomask。这三层宽度分别是 24 / 4 / 24 字节，正好能拼进一条 8 KB 的页里而互不重叠。

**关键观察：槽位顺序与元组的物理顺序相反。** 槽位 0 指的是最靠近页尾的元组，槽位 1 指向它的低地址邻居。这直接意味着：

- **不能靠地址顺序推断插入顺序**。想按插入顺序读，必须按槽位号读。
- **顺序扫描走的是槽位数组**，不是从 `pd_upper` 往页尾爬。
- **删除一个槽位后它在数组里的位置不消失**，只是变成 `LP_UNUSED`。数组长度只看 `pd_lower`。

**为什么这个不对称值得强调**：如果两者同向生长，剩余空间就变成「在文件里找空洞」的问题——一个连续的、可 O(1) 判断的空闲区反而拿不到了。相向生长换来的是 `pd_upper - pd_lower` 这一次减法，代价是物理顺序与逻辑顺序相反。**PG 选了「读者多花一点心思」而不是「引擎每次多扫一遍」。**

## 怎么实现的

### 初始化一页

`PageInit(page, pageSize, specialSize)` 做四件事：整页清零、`pd_lower = MAXALIGN(SizeOfPageHeaderData)`、`pd_upper = pageSize - specialSize`、`pd_special = pageSize - specialSize`。

`MAXALIGN(24) = 24`（8 字节对齐下 24 本身就是 8 的倍数）。这一步之后空闲区 = 8192 − 24 − 0 = 8168 字节，同时把页大小与布局版本写进 `pd_pagesize_version`——**这个字段决定了这页能不能被当前版本正确解读**。

### 判断放不放得下

`PageGetFreeSpace(page)` 是两次减法：`pd_upper - pd_lower`。

注意它返回的是**空闲区字节数，不是「还能放几条元组」**。要放一条元组需要 `MAXALIGN(lp_len) + sizeof(ItemIdData)`。

**这里有个容易错的边界**：`PageGetFreeSpace` 不预留对齐空间，而 `PageAddItemExtended` 写入时会 `MAXALIGN`。于是「算出来够、实际放不下」是可能的——这是已知细节，`PageGetFreeSpaceForMultipleTuples` 就是为批量插入专门算的。

### 插入一条元组：五步

`PageAddItemExtended` 的流程：

1. **校验**：`offsetNumber` 是 `InvalidOffsetNumber`（自动追加）还是合法槽位号；`size` 是否超页大小。
2. **选槽位**：指定 offset 时可覆盖未使用槽，或在中间插入并移动 line pointer；未指定时先扫 free-line hint 找可复用的 unused 槽，否则追加新槽。
3. **算空间**：`MAXALIGN(size)` 与新增 ItemId 所需 lower 增量；不够就 `return InvalidOffsetNumber`。
4. **写数据**：拷到 `pd_upper - size` 处——**元组从页尾向低地址写**。
5. **写槽位 + 更新边界**：`ItemIdSetNormal(itemId, upper - size, size)`，`pd_lower += sizeof(ItemIdData)`，`pd_upper -= MAXALIGN(size)`。

heap flag 还限制可分配 line pointer 数（`MaxHeapTuplesPerPage`），这是第二道闸门。

<figure class="wiki-viz" data-viz="heap-insert-steps" data-kind="step-machine" data-title="插入一条元组：页内空间六步变化"></figure>

### 读一条元组

两步，都是 O(1)：

```c
ItemId itemId = PageGetItemId(page, offsetNumber);   // &pd_linp[offsetNumber-1]
Item   item   = PageGetItem(page, itemId);           // (Item)((char*)page + ItemIdGetOffset(itemId))
```

`offsetNumber` 是 **1-based**（`InvalidOffsetNumber = 0`），所以内部要减 1。**这个约定贯穿整个 PG 的 `ItemPointerData`**，跨代码读时最容易出错的地方之一。

### 页内碎片整理

`PageRepairFragmentation` 收集仍占存储的 ItemId，把活元组字节压紧到页尾、改写其偏移、保留逻辑槽号，尾部 unused line pointer 可截短以降低数组占用。

它要求 **cleanup lock**——因为它在移动正在被别的进程读的字节。这是一条独立路径，不在插入热路径上。

<figure class="wiki-viz" data-viz="heap-compaction" data-kind="step-machine" data-title="碎片整理：三条死元组怎么被压紧"></figure>

### 选页：谁决定往哪一页插

`RelationGetBufferForTuple` 的顺序是：先试 backend 的 target block（缓存上次成功的页），再向 FSM 要候选；读入并拿到 buffer 排他锁后**重新算 `PageGetHeapFreeSpace`**——因为 FSM 的数据可能是旧的。

候选过时就记录真实空闲量、再查 FSM，最终无可用页才扩展关系。

`RelationPutHeapTuple` 要求调用方已持排他锁，调 `PageAddItem` 得到实际 offset 后回填 `t_self` 与 `t_ctid`。

**插入失败在这里是 PANIC，不是错误返回**——因为空间已在前置选页时验证过，此时失败意味着不变量被破坏。

## 一次操作里数据怎么变

假设 8 KB 页，`pd_lower = 24`、`pd_upper = 8192`，插入一条 52 字节的元组（对齐后 56）：

| 步 | 动作 | `pd_lower` | `pd_upper` | 空闲区 |
|---|---|---:|---:|---:|
| 0 | 空页 | 24 | 8192 | 8168 |
| 1 | 算 `PageGetFreeSpace` | 24 | 8192 | 8168 ≥ 56+4 ✓ |
| 2 | 元组写到 `8192−56=8136` | 24 | 8192 | 8168 |
| 3 | `pd_upper` 下调 | 24 | **8136** | 8112 |
| 4 | 槽位 0 写 `(off=8136, len=52, NORMAL)` | 24 | 8136 | 8112 |
| 5 | `pd_lower += 4` | **28** | 8136 | 8108 |

**第 2 步和第 3 步之间有一瞬「字节已写、页头未改」。** 这个瞬间是安全的：页头还认为那片是空闲区，任何读者都不会去读它。

**反过来先改页头就危险了**：`pd_upper` 一变，那片区域逻辑上就属于元组，此时崩溃或并发读者会拿到未初始化内存。PG 的选择是 **「先让字节就位，再让页头承认它」**——这个顺序保证了任何时刻读到的页头都不会指向无意义的字节。

**槽位写入排在数据之后，是同一个道理。** 指针不能先于被指向者存在。**「先让被指向者存在，再让指针生效」是这类布局的通用纪律**，与主核 `heap.c` 完全一致。

**再看插入第二条（68 字节，对齐后 72）**：槽位 1 写 `(off=8064, len=68)`，`pd_upper` 变 8064，`pd_lower` 变 32。槽位 0 → 8136，槽位 1 → 8064。**槽位号越大，物理偏移越小。**

### 什么时候算满

判据不是 `pd_lower < pd_upper`，而是减去了需要新增的槽位：

```
if (pd_lower + sizeof(ItemIdData) > pd_upper - MAXALIGN(size))
    return InvalidOffsetNumber;
```

`>` 而不是 `>=`：**空闲区正好等于「一条元组 + 一个槽位」时仍可插入**，插入完成后 `pd_lower == pd_upper`、空闲区为 0。

**为什么算 `MAXALIGN(size)` 而不是 `size`？** 元组按 `MAXIMUM_ALIGNOF`（8 字节）对齐，`pd_upper` 减的是对齐后长度。52 字节的元组实际吃 56 字节——**「剩 54 字节」时放不下一条 52 字节的元组**，这个差别只有几个字节，但决定判断会不会差一格。

### 目录序与物理序相反，扫描怎么走

`PageGetMaxOffsetNumber(page)` 由 `pd_lower` 反推槽位数：

```c
return (OffsetNumber) ((pd_lower - SizeOfPageHeaderData) / sizeof(ItemIdData));
```

顺序扫描（`heapgetpage`）拿到上界后**按槽位号 1..N 遍历**，不是按物理地址。所以磁盘上相邻的两条元组，槽位号不一定相邻（中间可能有 `LP_UNUSED`）。

**这对性能有直接影响**：顺序扫描的 IO 模式是「按槽位号访问、物理地址跳跃」。页内做过多次删除-插入后，这种跳跃会明显降低预取效率——**这是一类「表看起来不大但扫描很慢」的成因**。

## 关键取舍

### 取舍一：为什么元组倒着写

正着写（页头 → 元组 → 槽位）会让空闲区夹在元组与槽位之间，**长度依然可算**，但寻址变复杂：槽位指向元组，元组位置取决于前面所有元组的总长，删一条就要重算后面所有偏移。

倒着写的代价是**槽位序与物理序相反**，好处是**元组偏移一旦写下就不会被后来的插入改变**。HOT 更新、`ctid` 稳定性、索引指向的 TID 全都依赖「元组位置不会无故漂移」。

**换成正着写会怎样**：每次插入都要重排已有元组的偏移，所有 `ctid` 失效，所有索引都要更新。代价大到不可接受。

### 取舍二：为什么槽位是 4 字节位域而不是 8 字节指针

代价是**页最大 32 KB**。要支持 1 MB 页，就得把 `lp_off` 扩到 20 位，整个布局翻新。

好处是**每页固定开销减半**。8 KB 页能装约 160 条元组，槽位总开销 640 字节（7.8%）；用 8 字节指针就是 1280 字节（15.6%）。**这 7.8% 直接换算成磁盘占用与 IO 次数。**

**换成 8 字节槽位会怎样**：同样一张表多占约 8% 空间，顺序扫描多读约 8% 的页。对 TB 级库这个差是可观的。

### 取舍三：为什么 TID 指向槽位而不是字节地址

TID 里的 offset 是**槽号**，不是字节偏移。多占一层槽表与间接寻址，但允许页面整理移动 tuple bytes 而不改变现存 TID 的身份。

**直接存字节偏移会怎样**：紧凑化（`PageRepairFragmentation`）之后所有指向该页的 TID 全部失效，必须全库重写索引。PG 宁可多一层间接，也不要那种级别的写放大。

### 取舍四：为什么页头不校验 CRC 之外的一致性

页头里没有魔数、没有代数校验、没有版本链，**唯一保护是 `pd_checksum`**。

这意味着：如果页头被上层 bug 写坏，除了 checksum 能抓物理损坏，逻辑错误抓不到。**PG 把校验成本放在页级 CRC 上，而不是每字段冗余校验**——8 KB 页的 CRC32C 在当代 CPU 上是几百纳秒，每字段都校验会贵好几倍。

### 取舍五：为什么页层只报失败、选页在 heap 层

`PageAddItemExtended` 返回 `InvalidOffsetNumber` 就结束了，它不负责「换一页再试」。选页、重试、扩展关系全在 `RelationGetBufferForTuple` 里。

**反过来会怎样**：通用 page API 就得依赖 relation / FSM / 锁的生命周期，页格式 API 与 I/O 策略耦合，索引页、FSM 页都没法复用同一套原语。

## 边界与常见误解

**误解一：以为 DELETE 会腾出空间。**
其实 `DELETE` 只把槽位标成 `LP_DEAD`、给元组写上 xmax，**`pd_upper` 一点不动**。空间要等 `VACUUM` 或页内 prune 才回收。一张表删掉一半数据后 `pg_relation_size` 不变，就是这个原因。

**误解二：以为 `pd_lower` 会随删除下降。**
不会。`pd_lower` 只在**槽位被物理移除**时下降，而那发生在 `PageRepairFragmentation`。日常删除只改槽位的 `lp_flags`。

**误解三：以为槽位号等于插入顺序。**
槽位号只在「追加」时递增。若中间有 `LP_UNUSED` 且走 `offsetNumber` 指定路径（如 HOT 更新复用旧槽），新元组会填进旧号。**`ctid` 第二个字段不是单调序号，它只是当前槽位表的索引。**

**误解四：以为一页只能放一条大记录。**
单条元组超过约 2 KB（`TOAST_TUPLE_THRESHOLD`）时变长字段被压到 TOAST 表，堆页只留 18 字节指针（见 c08）。**所以堆页几乎不会因为「记录太大」拒绝插入，只会因为「碎片太多」拒绝。**

**误解五：以为 `LP_REDIRECT` 是软删除标记。**
它是 HOT 更新的**正向重定向**：旧槽位指向新槽位，让旧索引继续有效。`LP_DEAD` 才是「这条已经没人要了」。两者都会让 `lp_len = 0`，所以**光看长度分不出来，必须看 `lp_flags`**——这是读页代码时最容易混淆的一处。

**误解六：以为页满了就必须换新页。**
`RelationGetBufferForTuple` 在无可用页时先尝试**扩展关系**追加空页；但若整个页里只有很少几条活元组、空闲区被死元组切碎，真正的解法是 prune 或 vacuum 之后复用这一页。**「加页」是最后手段，不是第一反应**——磁盘上的一页是 8 KB，随手加页会让表体积膨胀得比预期快。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/include/storage/bufpage.h` | `PageHeaderData` | 页头结构体，24 字节，零 padding |
| `src/include/storage/bufpage.h` | `PageGetFreeSpace` | 空闲区 = `pd_upper - pd_lower` |
| `src/include/storage/bufpage.h` | `PageGetItemId` | 取槽位（1-based 转 0-based） |
| `src/include/storage/bufpage.h` | `PageGetItem` | 按槽位取元组字节 |
| `src/include/storage/bufpage.h` | `PageGetMaxOffsetNumber` | 由 `pd_lower` 反推当前槽位数 |
| `src/include/storage/itemid.h` | `ItemIdData` | 4 字节位域：15 位偏移 + 2 位标志 + 15 位长度 |
| `src/include/storage/itemid.h` | `LP_UNUSED` / `LP_NORMAL` / `LP_REDIRECT` / `LP_DEAD` | 四种槽位状态 |
| `src/include/storage/itemid.h` | `ItemIdGetOffset` | 从位域取偏移 |
| `src/backend/storage/page/bufpage.c` | `PageInit` | 清零页并初始化三条边界 |
| `src/backend/storage/page/bufpage.c` | `PageAddItemExtended` | 选槽、算空间、写数据、推边界 |
| `src/backend/storage/page/bufpage.c` | `PageRepairFragmentation` | cleanup lock 下压缩空隙、改写槽偏移 |
| `src/backend/access/heap/hio.c` | `RelationPutHeapTuple` | 持排他锁调 `PageAddItem` 并回填 TID |
| `src/backend/access/heap/hio.c` | `RelationGetBufferForTuple` | target block/FSM 选页、锁后核实、重试或扩展 |

## 参考

- [PostgreSQL 文档：数据库页布局](https://www.postgresql.org/docs/current/storage-page-layout.html)
- [PostgreSQL 文档：VACUUM 与空间回收](https://www.postgresql.org/docs/current/routine-vacuuming.html)
- [PostgreSQL 源码：bufpage.h](https://github.com/postgres/postgres/blob/master/src/include/storage/bufpage.h)
- [HOT: Heap-Only Tuples 设计说明](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/README.HOT)

## 与主核 / AI 的关系

主核 `engine/db/` 的页结构走同一条路，但选择不同。对照这页，给 agent 五条工程启示：

1. **「两头对向生长」是页内空间管理的最优解之一。** 主核 `storage/heap.c` 与 `pager.c` 里剩余空间同样靠两个偏移相减，不需要空洞表。**判断这类设计好不好，看的是「剩余空间能不能 O(1) 算出来」，不是能不能塞得更满。**
2. **槽位是指针的替代品，代价是页大小上限。** PG 用 15 位偏移换 4 字节槽位，把页锁在 32 KB 以内。主核同样是固定 `BLCKSZ`。**任何「用相对偏移省空间」的设计都要先回答：容器最大能多大？**
3. **删除不等于回收，存储引擎必须显式暴露这条语义。** PG 靠 VACUUM，LSM 靠 compaction，主核的页回收同样要独立路径。**API 层不讲清楚，用户就会以为 DELETE 立刻释放。**
4. **页头是每页成本，字段宽度要按「页数 × 字节」算。** 24 字节看着小，乘 1250 万页是 300 MB。主核新增页头字段时同样要算这笔账。
5. **碎片只能靠显式整理，不能塞进插入热路径。** `PageRepairFragmentation` 是独立入口、要求 cleanup lock。**把「顺手整理」塞进热路径，会让插入延迟出现不可预测的长尾**——存储引擎里最经典的一类性能陷阱。
