---
project: sqlite
feature: pcache-dirty-tracking
page_type: feature
schema_version: 2
refs:
  - path: src/pcache.c
    symbols: [sqlite3PcacheMakeDirty, sqlite3PcacheMakeClean, sqlite3PCacheIsDirty, sqlite3PCachePercentDirty]
---

# 脏页跟踪

<figure class="wiki-viz" data-viz="sqlite-i02-pcache-dirty-tracking" data-kind="flow-chart" data-title="SQLite 脏页跟踪：PgHdr 标志位、脏链表与 percent dirty"></figure>

## 一句话职责

在页缓存里给单个页打上「已修改」的脏标记并把它挂进脏页链表、写回成功后把标记摘掉，同时对外提供脏页占缓存容量的百分比，用于决定 TEMP 库是否需要在提交时落盘。

## 先讲个场景

在一条 UPDATE 执行期间，被修改的页仍留在内存里。缓存怎么知道哪些页还要写回？答案是一个位：PgHdr.flags 里 PGHDR_DIRTY 与 PGHDR_CLEAN 这对互斥位。改页时调 sqlite3PcacheMakeDirty 把它翻成脏并挂进一条按 LRU 排序的双向链表；写回成功后 pagerStress 调 sqlite3PcacheMakeClean 把它翻回净并摘出链表。

场景一：事务提交前缓存满了。pager 要挤掉一页——它沿脏链表从最旧的一端找候选，把干净页直接丢、脏页先写回再丢。链表的顺序就是「谁最久没被改」的答案。

场景二：TEMP 库没有日志文件，提交时是否要先落盘？pagerFlushOnCommit 调 sqlite3PCachePercentDirty 算脏页占比，超过 25% 就先写回。这个函数是整仓唯一用占比做决策的地方。

这一页讲三件事：PGHDR 那几个标志位的含义（机制）、置脏/置净/链表维护/占比统计四组原语（实现）、以及为什么只有 TEMP 库看占比（取舍）。

### 脏页与回滚日志的先后顺序

pager_write 的顺序是先 pager_open_journal 开回滚日志，再 sqlite3PcacheMakeDirty 置脏，最后在需要时把页的原像补进日志。这个顺序是必须的：如果先置脏再开日志，开日志失败就会留下「状态还在 WRITER_LOCKED、缓存里却已有脏页」的矛盾组合。页是不是脏回答的是「要不要写回」，是不是在日志里回答的是「崩溃后能不能还原」——两个问题分开问，靠的是分开的位与位图。

### 大 DELETE 与 DONT_WRITE

做一个大 DELETE 时，很多页被清空，页面内容直接可以丢弃不必写回。sqlite3PagerDontWrite 给这些页打上 PGHDR_DONT_WRITE。如果之后这些页又被修改，置脏路径会无条件清掉这个标志 —— 于是「可以丢弃」立刻变回「必须写回」。标志的生命周期就这么短：设置它的只有那个函数，清除它的只有置脏。

## 数据结构长什么样

相关的标志位、结构与常量：

- **PgHdr.flags 的位**：PGHDR_CLEAN(0x001)、PGHDR_DIRTY(0x002)、PGHDR_WRITEABLE(0x004)、PGHDR_NEED_SYNC(0x008)、PGHDR_DONT_WRITE(0x010)。
- **脏链表**：PCache.pDirty（最新、最脏的一端）、pDirtyTail（最旧的一端）、pSynced（指向较旧且 NEED_SYNC 已清的页）；节点用 PgHdr.pDirtyNext / pDirtyPrev。
- **操作码**：PCACHE_DIRTYLIST_REMOVE=1、ADD=2、FRONT=3（等于 REMOVE|ADD）。
- **PCache.eCreate**：脏链表摘空后置 2（不惜代价新建），加入时若 bPurgeable 为真且 eCreate 为 2 就改回 1。
- **容量口径**：numberOfCachePages 对 szCache>=0 直接取页数，负数按 (-1024*szCache)/(szPage+szExtra) 换算并钳到 1000000000；sqlite3PcacheOpen 里 szCache 初值 100、szSpill 1、eCreate 2。
- **bPurgeable**：内存库为假，脏页置净后不调 xUnpin；磁盘库为真。

### 位定义与互斥不变式

五个位都在 PgHdr.flags 这一个 int 里：CLEAN 与 DIRTY 互斥，二者必有其一；WRITEABLE 表示页已进日志可以安全修改；NEED_SYNC 表示写回之前必须先 fsync 回滚日志；DONT_WRITE 表示这页不需要写回。源码在 MakeDirty 里用断言保证 (flags & (DIRTY|CLEAN)) == DIRTY。因为互斥，翻转状态可以一次异或完成。

### 链表的两个端点与 pSynced

pDirty 指向最近加入的页（最脏），pDirtyTail 指向最旧的页。pSynced 是一个优化指针：它指向链表上某个较旧且 NEED_SYNC 已清的页，FetchStress 从它开始找可淘汰的脏页，省得从链表尾一路扫过去。因为它是链表上的一个位置，任何摘链操作都必须先修正它 —— 这就是 REMOVE 分支第一件事是检查 p->pSynced==pPage 的原因。

### PCache 里与脏页有关的三个量

szCache 是缓存的容量（正数页数、负数表示 KiB 的绝对值），szPage 与 szExtra 是页大小与每页额外字节 —— 后两个一起构成 numberOfCachePages 换算的分母。eCreate 是给底层 xFetch 的创建档位：脏链表摘空时置 2，加入时在可回收缓存上改回 1。三个量都只在 pcacheManageDirtyList 里被改。

### 容量换算的两种口径

PRAGMA cache_size 的正数直接就是页数。负数表示千字节：numberOfCachePages 计算 n = (-1024*szCache)/(szPage+szExtra) 得页数，并钳到 10 亿页的上限 —— 没有钳制的话一个很大的负值会溢出页图的大小。这个换算只在 PercentDirty 的分母里用到，不影响缓存的真实容量。

### pInJournal 位图与脏页的配合

PCache 之外，Pager 还有一张「哪些页已进回滚日志」的位图 pInJournal。页置脏时若 pInJournal 非空且该页不在位图里，就走 pagerAddPageToRollbackJournal 把页的原像写进日志并置位。所以「脏」并不等于「已保护」：页可能已被改，但它的原像还没写进日志；只有位图也置位了，回滚才回得到旧内容。两张表在页号上是对齐的。

### 每个页的两个链表指针

PgHdr 里除了 pDirtyNext/pDirtyPrev 这对脏链表指针，还有 pLruNext/pLruPrev —— 那是底层 pcache1 的 LRU 链表，专用于未钉住的页。两套链表互不干涉：上层看脏链表决定写回顺序，底层看 LRU 决定淘汰哪一页。同一个页可能同时在两条链上，也可能只在其中一条上（净页不在脏链上）。

### flags 里剩下的位

除上述五位，PgHdr.flags 还有 PGHDR_WRITEABLE（已进日志可修改）与 PGHDR_NEED_SYNC（写前要同步）。这两位的清除都发生在置净时：页干净之后「可修改」的授权与「写前同步」的要求都失效。还有 PGHDR_IN_JOURNAL 一类调试/统计用的位，它们在发布构建里不参与逻辑。所有这些位挤在一个 int 里，用按位与/或判断状态，不需要乘加。

## 一次操作里数据怎么变

**一次置脏（sqlite3PcacheMakeDirty）**：① 断言 nRef>0 且页状态自洽；② 外层看 flags 是否带 CLEAN 或 DONT_WRITE —— 都不带就返回；③ 清掉 DONT_WRITE；④ 若是净页，flags ^= (DIRTY|CLEAN) 翻转，调 pcacheManageDirtyList(ADD)；⑤ 再次断言自洽。

**一次置净（sqlite3PcacheMakeClean）**：① 断言页是脏的；② pcacheManageDirtyList(REMOVE) 摘链；③ flags &= ~(DIRTY|NEED_SYNC|WRITEABLE)，再置 CLEAN；④ nRef==0 时 pcacheUnpin。

**一次摘链**：如果 p->pSynced 指向本页就改成 pDirtyPrev；后继的 pDirtyPrev 改指前驱，前驱的 pDirtyNext 改指后继，头尾相应更新；链表空了 eCreate 置 2。

**一次算占比**：沿 pDirty 走一遍数出 nDirty，再 numberOfCachePages 得 nCache，返回 nCache ? (nDirty*100)/nCache : 0。

### 一次加入链表

pcacheManageDirtyList(p, ADD)：新页插到链表头 —— 它的 pDirtyPrev 为 0，pDirtyNext 指向原头，原头（若存在）的 pDirtyPrev 指向它；若链表原本为空则 pDirtyTail 也指向它；最后 pDirty 指向它。接着若 bPurgeable 为真且 eCreate 原来是 2，就把它改回 1；若 pSynced 为空且新页不带 NEED_SYNC，就让 pSynced 指向新页。

### 一次移除链表

pcacheManageDirtyList(p, REMOVE)：如果 pSynced 正指向本页，把它改成 pDirtyPrev（更旧的一页）；若有后继就把后继的 pDirtyPrev 指向本页的前驱，否则 pDirtyTail 更新；若有前驱就把前驱的 pDirtyNext 指向后继，否则 pDirty 更新；摘完若 pDirty 为空，则 eCreate 置 2。这一段没有引用计数改动 —— 链表只管顺序，不管谁在用页。

### 一次回滚后的全量清脏

sqlite3PcacheCleanAll 遍历 pDirty 链表，对每一页调 sqlite3PcacheMakeClean：它自己会在遍历中把节点摘掉，所以调用方要小心地保存 pDirtyNext。回滚后整个缓存都被清干净 —— 页内容恢复成了日志里的旧版本，与磁盘一致，不再需要写回。这也是为什么回滚之后不需要额外重置脏链表：链表空了，所有页都带 CLEAN。

### 一次 sqlite3PcacheMove 的链表动作

sqlite3PagerMovepage 把一页搬到一个新页号：先 sqlite3PcacheMove(pPg, pgno) 改键，再置脏。sqlite3PcacheMove 内部检查：若该页既是脏的又带 NEED_SYNC，就调 pcacheManageDirtyList(p, PCACHE_DIRTYLIST_FRONT) 把它提到链表最前 —— 因为改了页号的同步页在回滚时顺序很关键。之后 MakeDirty 才做「若已净则翻位入链」的常规动作。

### 一次截断里的清脏

sqlite3PcacheTruncate 在截掉某个页号之后的缓存项时，对页号大于目标的脏页逐个 sqlite3PcacheMakeClean，给它们打上 CLEAN 并摘链。这些页的内容已经不再重要（超出了文件新的大小），留着脏只会让将来白白写回；截断把它们直接标干净，等于说「这部分内容不要了」。

## 边界与常见误解

- **以为置净可以重复调用**：sqlite3PcacheMakeClean 的断言要求进入时页是脏的，重复调用会断言失败。
- **以为置脏是廉价操作**：外层条件带 OPTIMIZATION-IF-FALSE，绝大多数时候是重复置脏，直接返回。
- **以为脏链表的顺序是插入顺序**：它是 LRU 序 —— 最近被改的页在 pDirty 端。
- **以为百分比四舍五入**：整数除法向下取整，24.99% 会算成 24。
- **以为每个库提交时都看脏页占比**：pagerFlushOnCommit 对非 TEMP 库一律返回 1，占比只对 TEMP 库有意义。
- **以为 PGHDR_DONT_WRITE 会一直留在页上**：置脏路径无条件清掉它。
- **以为脏页写失败就会置净**：pagerStress 只在 rc==SQLITE_OK 之后调 MakeClean。
- **以为 NEED_SYNC 是另一个独立状态**：它和 DIRTY 一起加在 flags 上，置净时一并清掉。
- **以为 sqlite3PCacheIsDirty 永远存在**：它被 SQLITE_DIRECT_OVERFLOW_READ 包住，该选项关闭时函数不存在。

### 写回与置净的失败分支

pagerStress 写完一页（回滚模式走 pager_write_pagelist，WAL 模式走 pagerWalFrames）之后才在 rc==SQLITE_OK 分支里置净。写失败时页保持脏 —— 下一次挤页或提交还会再试。置净同时清掉 WRITEABLE 与 NEED_SYNC：WRITEABLE 原本表示「已进日志可以随意改」，页变干净之后可以重新被读进来修改；NEED_SYNC 表示「写前要 fsync」，写成功后自然不需要了。

## 机制是什么

页缓存中的每个页都有一份「脏/净」状态。`src/pcache.c` 顶部的注释把语义写死了：*A page cache entry is "clean" if it exactly matches what is currently on disk. A page is "dirty" if it has been modified and needs to be persisted to disk.*（净＝与磁盘当前内容完全一致；脏＝已被修改、需要落盘。）

这个机制由三块组成：

1. **页级脏标记**：在 `PgHdr.flags` 上用 `PGHDR_DIRTY` / `PGHDR_CLEAN` 这对互斥位表示（定义在 `src/pcache.h`，取值分别为 `0x002` 和 `0x001`）。
2. **脏页链表**：`PCache.pDirty`（最新/最脏的一端）与 `PCache.pDirtyTail`（最旧的一端）串起一条双向链表，链表节点用 `PgHdr.pDirtyNext` / `PgHdr.pDirtyPrev`。`src/pcache.c` 的结构注释明确说明这条链表**按 LRU 顺序维护**：`p was added to the list more recently than p->pDirtyNext`（p 的加入时间比 `p->pDirtyNext` 更晚）。
3. **脏页占比统计**：`sqlite3PCachePercentDirty` 把脏页数换算成缓存容量的百分比。

边界上，本机制只回答「这一页现在算不算脏」和「缓存里脏页占比多少」，不负责把脏页真的写回文件（那是 G04 的 `pagerStress` → `pager_write_pagelist` 路径），也不负责 WAL 模式下脏页如何变成 WAL 帧（H 组）；本机制提供的所有原语在两种日志模式下共用，区别只在上层写回路径的选择。

**架构推论：** 因为脏状态记录在 `PgHdr.flags` 上、而不是记录在页内容里，页缓存这一层不需要知道日志模式就能判断「这页需不需要落盘」；WAL 与回滚日志的差异被推迟到 `pagerStress` 里才分流。

## 怎么实现的

### 置脏：`sqlite3PcacheMakeDirty`

```c
void sqlite3PcacheMakeDirty(PgHdr *p){
  assert( p->nRef>0 );
  assert( sqlite3PcachePageSanity(p) );
  if( p->flags & (PGHDR_CLEAN|PGHDR_DONT_WRITE) ){    /*OPTIMIZATION-IF-FALSE*/
    p->flags &= ~PGHDR_DONT_WRITE;
    if( p->flags & PGHDR_CLEAN ){
      p->flags ^= (PGHDR_DIRTY|PGHDR_CLEAN);
      pcacheTrace(("%p.DIRTY %d\n",p->pCache,p->pgno));
      assert( (p->flags & (PGHDR_DIRTY|PGHDR_CLEAN))==PGHDR_DIRTY );
      pcacheManageDirtyList(p, PCACHE_DIRTYLIST_ADD);
      assert( sqlite3PcachePageSanity(p) );
    }
    assert( sqlite3PcachePageSanity(p) );
  }
}
```

函数体的分支只有两层：

- 外层判断 `if( p->flags & (PGHDR_CLEAN|PGHDR_DONT_WRITE) )` 是唯一入口条件。若页既不净、又没有 `PGHDR_DONT_WRITE` 标志，函数直接返回——注释里给这个分支标了 `/*OPTIMIZATION-IF-FALSE*/`，意思是「正常路径上这个条件应当为假」，即绝大多数调用是重复置脏一个已经脏的页，此时不需要任何操作。
- 进入外层后先无条件 `p->flags &= ~PGHDR_DONT_WRITE;`——**置脏会清掉 `PGHDR_DONT_WRITE`**。`PGHDR_DONT_WRITE` 由 `sqlite3PagerDontWrite` 置位（`src/pager.c`），用于大 DELETE 时跳过不再需要的页的落盘；该函数自己也有前置条件 `if( !pPager->tempFile && (pPg->flags&PGHDR_DIRTY) && pPager->nSavepoint==0 )`，即只有非临时文件、已经脏、且不在保存点内才允许置这个标志。
- 内层 `if( p->flags & PGHDR_CLEAN )` 命中才真正翻转：`p->flags ^= (PGHDR_DIRTY|PGHDR_CLEAN);` 用异或同时清掉 `PGHDR_CLEAN`、置上 `PGHDR_DIRTY`（这两个位恒定互斥且异或前 `PGHDR_CLEAN` 必为 1，所以一次异或就完成互换）。随后调 `pcacheManageDirtyList(p, PCACHE_DIRTYLIST_ADD)` 把页挂进脏页链表。

前置断言有两条：`assert( p->nRef>0 )` 要求页必须已被引用（钉住），`assert( sqlite3PcachePageSanity(p) )` 校验页状态自洽。

**调用方**：`sqlite3PcacheMakeDirty` 的实际调用方有三处，都在 `src/pager.c`：

- `pager_write`：写页前先开回滚日志，再置脏。源码注释写明了这个顺序的理由——*This is done before calling sqlite3PcacheMakeDirty() on the page. Otherwise, if it were done after calling sqlite3PcacheMakeDirty(), then an error might occur and the pager would end up in WRITER_LOCKED state with pages marked as dirty in the cache.*（开日志必须先于置脏，否则开日志失败会留下「状态是 WRITER_LOCKED 但缓存里已有脏页」的组合。）置脏之后，如果 `pPager->pInJournal!=0` 且该页不在 `pInJournal` 位图里，还要走 `pagerAddPageToRollbackJournal` 把页的原像补进回滚日志。
- `sqlite3PagerMovepage`：页号搬迁时先 `sqlite3PcacheMove(pPg, pgno)` 改键，再 `sqlite3PcacheMakeDirty(pPg)`。
- `pager_playback_one_page`：回放子日志（savepoint 回滚）时，对一个刚被 `sqlite3PagerGet` 取进内存的页调 `sqlite3PcacheMakeDirty(pPg)`，让这份「从子日志读回的旧内容」本身成为脏内容，以便后续被写回。

### 置净：`sqlite3PcacheMakeClean`

```c
void sqlite3PcacheMakeClean(PgHdr *p){
  assert( sqlite3PcachePageSanity(p) );
  assert( (p->flags & PGHDR_DIRTY)!=0 );
  assert( (p->flags & PGHDR_CLEAN)==0 );
  pcacheManageDirtyList(p, PCACHE_DIRTYLIST_REMOVE);
  p->flags &= ~(PGHDR_DIRTY|PGHDR_NEED_SYNC|PGHDR_WRITEABLE);
  p->flags |= PGHDR_CLEAN;
  pcacheTrace(("%p.CLEAN %d\n",p->pCache,p->pgno));
  assert( sqlite3PcachePageSanity(p) );
  if( p->nRef==0 ){
    pcacheUnpin(p);
  }
}
```

与置脏对称，但有三点差异：

1. **前置断言更强**：要求进入时页确实是脏的（`PGHDR_DIRTY` 置位且 `PGHDR_CLEAN` 未置位）。也就是说这个函数**不做幂等保护**，重复调用会直接触发断言失败。
2. **一次清三个标志**：`p->flags &= ~(PGHDR_DIRTY|PGHDR_NEED_SYNC|PGHDR_WRITEABLE);`。除了清脏位，还连带清掉 `PGHDR_NEED_SYNC`（要求写库前先 fsync 回滚日志）和 `PGHDR_WRITEABLE`（已入日志、可修改），然后置上 `PGHDR_CLEAN`。语义上这表示「这一页的内容已经和磁盘一致，无需再写、也不需要日志同步」。
3. **引用计数为零时触发 unpin**：函数末尾 `if( p->nRef==0 ){ pcacheUnpin(p); }`。`pcacheUnpin` 内部先判 `if( p->pCache->bPurgeable )`，只有缓存有后端存储（磁盘文件）时才真的调 `sqlite3GlobalConfig.pcache2.xUnpin(...)`；内存库（`bPurgeable` 为假）在这里是空操作。

**调用方**：

- `pagerStress`：这是**真正的落盘后置动作**。`src/pager.c` 里 `pagerStress` 在写完页内容（回滚日志模式下是 `pager_write_pagelist`，WAL 模式下是 `pagerWalFrames`）之后，于 `if( rc==SQLITE_OK )` 分支里调 `sqlite3PcacheMakeClean(pPg)`。也就是说「写成功才置净」，写失败保持脏状态，页会留待重试。
- `sqlite3PcacheTruncate`：截断缓存时，把页号大于目标页号的脏页逐个 `sqlite3PcacheMakeClean(pPg)`，让它们不再需要写回。
- `sqlite3PcacheCleanAll`：遍历 `pCache->pDirty` 链表，对每个页调 `sqlite3PcacheMakeClean(p)`，把整个缓存清干净。这是 `sqlite3PagerRollback` 之后统一清脏的路径（`src/pager.c` 中 `pager_playback_one_page` 的注释提到 *the cache is normally cleaned by sqlite3PcacheCleanAll() after rollback*）。

### 脏页链表维护：`pcacheManageDirtyList`

这是脏页跟踪的真正数据结构操作，操作码定义在 `src/pcache.c`：

```c
#define PCACHE_DIRTYLIST_REMOVE   1    /* Remove pPage from dirty list */
#define PCACHE_DIRTYLIST_ADD      2    /* Add pPage to the dirty list */
#define PCACHE_DIRTYLIST_FRONT    3    /* Move pPage to the front of the dirty list */
```

`pcacheManageDirtyList` 用位与方式组合操作：`0x01` 位表示先移除，`0x02` 位表示再加入，两者同时做就等于把页移到链表最前端（`PCACHE_DIRTYLIST_FRONT` 就是 `REMOVE|ADD`）。

- **移除分支**：先把 `p->pSynced` 修正——若 `p->pSynced==pPage`，则 `p->pSynced = pPage->pDirtyPrev`（指向更旧的一页）。然后摘链：若有 `pDirtyNext` 就让后继的 `pDirtyPrev` 指向前驱，否则（该页是尾节点）`p->pDirtyTail = pPage->pDirtyPrev`；若有 `pDirtyPrev` 就让前驱的 `pDirtyNext` 指向后继，否则（该页是头节点）`p->pDirty = pPage->pDirtyNext`。摘掉头节点后若链表变空（`if( p->pDirty==0 )`），把 `p->eCreate` 置为 `2`。源码注释解释了这个赋值的用途：*This is an optimization that allows sqlite3PcacheFetch() to skip searching for a dirty page to eject from the cache when it might otherwise have to.*（`eCreate` 是传给底层 `xFetch` 的建页标志，`2` 表示「尽最大努力分配新页」。）
- **加入分支**：把新页插到链表头——`pPage->pDirtyPrev = 0; pPage->pDirtyNext = p->pDirty;`，并让原头节点的 `pDirtyPrev` 指向它；若原链表为空则 `p->pDirtyTail = pPage`；最后 `p->pDirty = pPage`。此时若 `p->bPurgeable` 为真且 `p->eCreate` 原本是 `2`，把它改回 `1`（`1` 的语义是「方便就分配新页」）。
- **加入时的 `pSynced` 维护**：`if( !p->pSynced && 0==(pPage->flags&PGHDR_NEED_SYNC) )` 则 `p->pSynced = pPage`。源码注释说明这是优化：*if pSynced points to a page with the NEED_SYNC flag set sqlite3PcacheFetchStress() searches through all newer entries of the dirty-list for a page with NEED_SYNC clear anyway.*（`pSynced` 用来在事务中途挑一个「不需要日志同步」的脏页去淘汰。）

此外 `sqlite3PcacheMove` 在页号变更且该页同时带 `PGHDR_DIRTY` 与 `PGHDR_NEED_SYNC` 时，调 `pcacheManageDirtyList(p, PCACHE_DIRTYLIST_FRONT)` 把该页提到链表最前。

### 脏页占比：`sqlite3PCachePercentDirty`

```c
int sqlite3PCachePercentDirty(PCache *pCache){
  PgHdr *pDirty;
  int nDirty = 0;
  int nCache = numberOfCachePages(pCache);
  for(pDirty=pCache->pDirty; pDirty; pDirty=pDirty->pDirtyNext) nDirty++;
  return nCache ? (int)(((i64)nDirty * 100) / nCache) : 0;
}
```

- 脏页数靠**遍历整条脏页链表**统计，不是靠计数器维护——链表本身就是唯一事实来源。
- 分母 `nCache` 来自 `numberOfCachePages(pCache)`：若 `p->szCache>=0` 直接返回 `p->szCache`（页数口径）；否则按 `n = ((-1024*(i64)p->szCache)/(p->szPage+p->szExtra))` 把负数口径（千字节）换算成页数，并钳到上限 `if( n>1000000000 ) n = 1000000000;`。`sqlite3PcacheOpen` 里 `p->szCache` 的初值是 `100`。
- 百分比是**整数除法并向下取整**：`((i64)nDirty * 100) / nCache`。`nCache` 为 0 时返回 `0`，避免除零。

**调用方**：`src/pager.c` 的 `pagerFlushOnCommit` 里有一处 `return (sqlite3PCachePercentDirty(pPager->pPCache)>=25);`。该函数的完整前置条件是：`if( pPager->tempFile==0 ) return 1;`（非 TEMP 库一律要落盘）、`if( !bCommit ) return 0;`（只提交时）、`if( !isOpen(pPager->fd) ) return 0;`、`if( pPager->eState<PAGER_WRITER_CACHEMOD ) return 0;`，最后才落到那个 `>=25` 的判断上。所以这个 `25` 是**唯一使用脏页占比的地方**，且只对 TEMP 库生效。

### 有无脏页：`sqlite3PCacheIsDirty`

```c
int sqlite3PCacheIsDirty(PCache *pCache){
  return (pCache->pDirty!=0);
}
```

只有一行——脏链表头非空即表示缓存里有脏页。注意这个函数被 `#ifdef SQLITE_DIRECT_OVERFLOW_READ` 包住，**只在启用该编译选项时才会被编入**。

**调用方**：`src/pager.c` 的 `sqlite3PagerDirectReadOk` 里有 `if( sqlite3PCacheIsDirty(pPager->pPCache) ) return 0;`。该函数的注释列了直读需要同时满足四个条件，其中第 (3) 条正是「缓存中没有脏页」；它还要求 `pPager->fd->pMethods` 非空（条件 1）、VFS 具备 `SQLITE_IOCAP_SUBPAGE_READ` 特性（条件 2）、且目标页不在 WAL 中（条件 4，通过 `sqlite3WalFindFrame` 查 WAL 帧）。

## 关键取舍

1. **用链表而不是计数器**：`sqlite3PCachePercentDirty` 每次调用都要 O(n) 遍历脏链表换算百分比，没有维护独立的脏页计数。取舍在于脏链表本身是必需的（要按 LRU 顺序挑页淘汰），再维护一个计数器要多一处状态同步点，而脏页占比的查询频率极低——全仓只有 `pagerFlushOnCommit` 一处调用。

2. **`PGHDR_DIRTY` 与 `PGHDR_CLEAN` 双位互斥**：源码用 `p->flags ^= (PGHDR_DIRTY|PGHDR_CLEAN)` 一次异或完成切换，比「先清后置」两步少一个中间态。代价是页对象里同时存在两个语义相反的位，注释里明确写了 `assert( (p->flags & (PGHDR_DIRTY|PGHDR_CLEAN))==PGHDR_DIRTY );` 来保证不会出现两位同置或同清。

3. **置脏必须先于写日志，置净必须在写成功之后**：`pager_write` 里开回滚日志严格排在 `sqlite3PcacheMakeDirty` 之前，源码注释给出了理由（避免开日志失败时留下脏页）；`pagerStress` 里 `sqlite3PcacheMakeClean` 被 `if( rc==SQLITE_OK )` 包住，写失败就不置净。脏页状态因此始终精确反映「内容与磁盘不一致且仍需写回」。

4. **置净时连带清 `PGHDR_NEED_SYNC` 与 `PGHDR_WRITEABLE`**：因为页一旦和磁盘一致，就既不需要「写前同步日志」，也不再是「已入日志可修改」状态。这两个标志的清理被内建进置净动作，调用方不需要单独处理。

5. **置脏会撤销 `PGHDR_DONT_WRITE`**：这个标志是 `sqlite3PagerDontWrite` 为大 DELETE 场景打的「此页不必写回」标记，一旦该页再次被修改就必须重新落盘，所以置脏路径无条件清掉它。

6. **`sqlite3PCachePercentDirty` 的整数截断**：结果用 `((i64)nDirty * 100) / nCache` 计算，向上取整丢失。因此「脏页占比 ≥ 25%」这个判据实际是「至少 25%」，不存在因截断而少触发的情况；反过来，占比在 24.99% 附近时会落到 24 而不触发。

7. **`sqlite3PCacheIsDirty` 的编译期可选**：它被 `SQLITE_DIRECT_OVERFLOW_READ` 条件编译包住，未启用该选项时整个函数不存在。这让 `sqlite3PagerDirectReadOk` 这条直读路径整体成为编译期可裁剪的优化。

8. **脏链表同时承担 LRU 与同步提示两个职责**：`PCache.pDirty` / `pDirtyTail` 按 LRU 顺序维护，用于事务中途挑页淘汰；`PCache.pSynced` 指向「较旧且 `PGHDR_NEED_SYNC` 已清」的位置，用于快速找到不需要日志同步的淘汰候选。两者共用一条链表，所以 `pcacheManageDirtyList` 的移除分支必须同步修正 `pSynced`。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| src/pcache.c | `sqlite3PcacheMakeDirty` | 把页置脏：清 `PGHDR_DONT_WRITE`、翻转 `PGHDR_DIRTY`/`PGHDR_CLEAN`、入脏页链表；外层条件是 `p->flags & (PGHDR_CLEAN\|PGHDR_DONT_WRITE)` |
| src/pcache.c | `sqlite3PcacheMakeClean` | 把页置净：出脏页链表、清 `PGHDR_DIRTY`/`PGHDR_NEED_SYNC`/`PGHDR_WRITEABLE`、置 `PGHDR_CLEAN`；`nRef==0` 时调 `pcacheUnpin` |
| src/pcache.c | `pcacheManageDirtyList` | 脏页双向链表（LRU 序）的增删移操作，操作码 `PCACHE_DIRTYLIST_REMOVE`/`ADD`/`FRONT`；同步维护 `PCache.pSynced` 与 `PCache.eCreate` |
| src/pcache.c | `sqlite3PCacheIsDirty` | 返回 `pCache->pDirty!=0`，即缓存中是否存在脏页；受 `SQLITE_DIRECT_OVERFLOW_READ` 条件编译保护 |
| src/pcache.c | `sqlite3PCachePercentDirty` | 遍历脏链表得脏页数，除以 `numberOfCachePages` 换算百分比，整数除法向下取整 |
| src/pcache.c | `numberOfCachePages` | 缓存容量口径换算：`szCache>=0` 直接取页数，否则按 `(-1024*szCache)/(szPage+szExtra)` 换算并钳到 `1000000000` |
| src/pcache.c | `sqlite3PcacheCleanAll` | 遍历 `pCache->pDirty`，对每个脏页调 `sqlite3PcacheMakeClean`，整体清脏 |
| src/pcache.c | `sqlite3PcacheTruncate` | 截断时把页号大于目标值的脏页逐个 `sqlite3PcacheMakeClean` |
| src/pcache.c | `sqlite3PcacheMove` | 页号搬迁；若页同时带 `PGHDR_DIRTY` 与 `PGHDR_NEED_SYNC`，调 `pcacheManageDirtyList(p, PCACHE_DIRTYLIST_FRONT)` 提到链表最前 |
| src/pcache.c | `sqlite3PcacheDrop` | 丢弃页时若带 `PGHDR_DIRTY`，先 `pcacheManageDirtyList(p, PCACHE_DIRTYLIST_REMOVE)` |
| src/pcache.c | `pcacheUnpin` | 真正向底层缓存模块发 `xUnpin` 的包装；`bPurgeable` 为假（内存库）时是空操作 |
| src/pcache.c | `sqlite3PcacheOpen` | 初始化 `PCache`：`p->szCache = 100`、`p->szSpill = 1`、`p->eCreate = 2` |
| src/pcache.h | `PGHDR_CLEAN` / `PGHDR_DIRTY` / `PGHDR_WRITEABLE` / `PGHDR_NEED_SYNC` / `PGHDR_DONT_WRITE` | `PgHdr.flags` 的位定义，取值分别为 `0x001` / `0x002` / `0x004` / `0x008` / `0x010` |
| src/pager.c | `pager_write` | 写页入口：先 `pager_open_journal` 开回滚日志，再 `sqlite3PcacheMakeDirty`，随后按 `pInJournal` 位图补 `pagerAddPageToRollbackJournal` |
| src/pager.c | `pagerStress` | 落盘后置：`rc==SQLITE_OK` 时调 `sqlite3PcacheMakeClean(pPg)` 把写成功的页置净 |
| src/pager.c | `pagerFlushOnCommit` | 唯一的脏页占比调用点：`sqlite3PCachePercentDirty(pPager->pPCache)>=25`，且仅对 TEMP 库生效 |
| src/pager.c | `sqlite3PagerDirectReadOk` | 直读条件 (3)：`if( sqlite3PCacheIsDirty(pPager->pPCache) ) return 0;` |
| src/pager.c | `sqlite3PagerDontWrite` | 置 `PGHDR_DONT_WRITE` 标志，前置条件为非 TEMP 文件、页已脏、`nSavepoint==0` |
| src/pager.c | `pager_playback_one_page` | 回放子日志时对内存页调 `sqlite3PcacheMakeDirty` |

## 与主核 / AI 的关系

本机制在主核里的位置是「页缓存层与分页器层之间的一条窄接口」：页缓存（`src/pcache.c`）只维护内存里的脏状态和脏链表，分页器（`src/pager.c`）负责决定这些脏页何时、以何种日志模式落盘。两侧的契约就是本页描述的四个函数加上一组 `PGHDR_*` 标志位——脏页状态本身从不跨层复制，跨层传递的只有「这个页现在脏不脏」这一个比特。

**架构推论：** 脏页占比这一路统计之所以只服务 TEMP 库，是因为非 TEMP 库在提交路径上有回滚日志保证持久性，不需要靠脏页比例来决定是否提前落盘；TEMP 库没有 journal 文件，脏页只存在于内存，崩溃即丢失，所以要按占比判断是否值得先落盘。

对 AI 辅助开发而言，这一层是典型的「需要读源码而非读文档才能确认行为」的位置：`sqlite3PcacheMakeDirty` 的外层条件 `p->flags & (PGHDR_CLEAN|PGHDR_DONT_WRITE)` 带着 `/*OPTIMIZATION-IF-FALSE*/` 标记、`sqlite3PCacheIsDirty` 藏在 `#ifdef SQLITE_DIRECT_OVERFLOW_READ` 里、`sqlite3PCachePercentDirty` 的 `25` 阈值只写在 `pager.c` 的调用点上而不在 `pcache.c` 里——这些细节靠符号名猜是猜不出来的。同理，`sqlite3PcacheMakeClean` 的三个前置断言说明它**不是幂等函数**，调用方必须保证「调用时该页确实是脏的」，这一点也无法从函数名反推。

## 参考

- [sqlite3_pcache_methods2：应用自定义页缓存接口](https://sqlite.org/c3ref/pcache_methods2.html) —— 页缓存可插拔接口的官方说明，`sqlite3PCacheIsDirty` 所依赖的 `PCache` 结构就建立在这套接口之上。
- [PRAGMA cache_size](https://sqlite.org/pragma.html#pragma_cache_size) —— `numberOfCachePages` 的口径来源：正数为页数、负数为千字节，官方文档说明默认建议值是 `-2000`。
- [SQLite 源码：src/pcache.c](https://github.com/sqlite/sqlite/blob/master/src/pcache.c) —— 脏页跟踪四个符号及 `pcacheManageDirtyList`、`numberOfCachePages` 的实现。
- [SQLite 源码：src/pcache.h](https://github.com/sqlite/sqlite/blob/master/src/pcache.h) —— `PgHdr` 结构与 `PGHDR_*` 标志位定义。
- [WAL 模式](https://sqlite.org/wal.html) —— 脏页在 WAL 模式下改写为 WAL 帧的对照说明。
