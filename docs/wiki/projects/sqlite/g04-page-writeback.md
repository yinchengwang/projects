---
project: sqlite
feature: page-writeback
page_type: feature
schema_version: 2
refs:
  - path: src/pager.c
    symbols: [sqlite3PagerFlush, sqlite3PagerSync, sqlite3PagerTruncateImage, sqlite3PagerUnrefNotNull]
---

# 脏页写回与同步

<figure class="wiki-viz" data-viz="sqlite-g04-page-writeback" data-kind="flow-chart" data-title="SQLite 脏页写回与同步：flush、sync、truncate"></figure>

## 一句话职责

把页缓存里已经被标记为脏、且当前没有其他引用的页写回数据库文件，并按 `PRAGMA synchronous` 决定的强度把文件同步到磁盘；同时在事务提交时按需把文件截断到新的页数。

## 先讲个场景

一次事务提交，缓存里攒了几十页改过的内容，要按页写进数据库文件，然后 fsync，最后可能还要把文件截短。这段流程在 pager.c 里：sqlite3PagerFlush 把没有引用的脏页刷出去；pagerStress 在缓存满时回收一页；pager_write_pagelist 把页内容写到 (pgno-1)*pageSize 的偏移；sqlite3PagerSync 负责同步。

场景一：缓存溢出回收到一个脏页。pagerStress 先判断这个页带不带 NEED_SYNC、是不是在 SPILLFLAG_NOSYNC 保护下。回滚日志模式下先调 syncJournal 把日志同步到磁盘，再把页内容写进数据库文件 —— 顺序不能反：页先落地而日志没落盘，崩溃后旧内容就找不回了。

场景二：提交时文件要缩小。sqlite3PagerTruncateImage 只是把 dbSize 改成新页数；写回时一句 pgno<=dbSize 就把超出镜像的脏页挡在磁盘之外。

这一页讲三件事：写回、同步、截断三个动作（机制），pager_write_pagelist 的细节（实现），以及同步强度与已知取舍。

### 三个动作各自的问题

写回回答「这一页的新内容该放到文件哪里」；同步回答「这些字节什么时候真正落到盘上」；截断回答「文件中多出来的尾巴怎么办」。三件事都落在同一个文件描述符 fd 上，所以放在同一层处理；但它们也是三个独立的决策点 —— 数据库可以在某些配置（synchronous=OFF）下只写回不同步，也可以在回滚后把脏页全部丢弃而不写回。

### WAL 模式下的同一批脏页去哪了

WAL 模式下脏页不写主文件，而是由 pagerStress 调 pagerWalFrames 写成 WAL 帧；主库文件的同步落到检查点上。sqlite3PagerSync 仍然存在，但它的同步意义在 WAL 模式下变了：对主文件的 sync 不再承担事务持久化的职责，持久化由 WAL 文件上的同步保证。本页描述的三条路是回滚日志模式的路径。

## 数据结构长什么样

相关结构与常量：

- **Pager 的写回字段**：fd（主文件）、eState、eLock、dbSize（新镜像页数）、dbFileSize（磁盘上已写的页数）、dbHintSize、pageSize、syncFlags、noSync、doNotSpill、aStat[]。
- **同步级别**：PAGER_SYNCHRONOUS_OFF / NORMAL / FULL / EXTRA（一基编号）；PAGER_FULLFSYNC 位决定 syncFlags 用 SQLITE_SYNC_FULL(3) 还是 SQLITE_SYNC_NORMAL(2)；noSync 为真时 syncFlags=0。
- **溢出标志**：SPILLFLAG_OFF（cache_spill=OFF 时置）、SPILLFLAG_ROLLBACK、SPILLFLAG_NOSYNC；doNotSpill 存这些位。
- **统计下标**：PAGER_STAT_WRITE=2、PAGER_STAT_SPILL=3，aStat 数组里用来计数。
- **页标志**：PGHDR_NEED_SYNC（写前同步日志）、PGHDR_DONT_WRITE（可跳过写回）、PGHDR_MMAP（走内存映射释放路径）；PGHDR_DIRTY/CLEAN 的翻转在 pcache.c 里。
- **文件头位置**：change counter 在页内偏移 24 与 92，偏移 96 写 SQLITE_VERSION_NUMBER。

### 文件大小相关的三个量

dbSize 是事务将要抵达的页数（镜像大小），由 sqlite3PagerTruncateImage 改；dbFileSize 是已经写进文件的页数，只在 pager_write_pagelist 里随写入更新；dbHintSize 是已经向 VFS 预告过的文件大小。三者按 dbHintSize <= dbFileSize <= dbSize 的关系推进 —— 写回时的 pgno<=dbSize 判断比的正是第一个量（镜像），所以超界页不会被写下。

### eLock 与 eState 的配合

pager_write_pagelist 断言 eLock==EXCLUSIVE_LOCK：写数据库文件之前必须先持有排他锁，否则别的连接可能同时写同一页。eState 在提交前必须达到 PAGER_WRITER_CACHEMOD 或更高；截断（pager_truncate）要求 eState>=PAGER_WRITER_DBMOD 或 PAGER_OPEN。这两个字段是状态的单一来源，写回与截断都要先看它们。

### 文件头里的 change counter

数据库文件的第一页是页 1，它的文件头里有 change counter（偏移 24）与 version-valid-for（偏移 92），后者等于前者时这个计数器才算可信；偏移 96 是 SQLite 版本号。每次提交更新 change counter，并把 dbFileVers 读回内存。pager_write_pagelist 在写页 1 之前先调用 pager_write_changecounter 完成这些写入。

### aStat 与统计页

pager 的 aStat[] 数组记录写回次数、溢出次数、读次数等；在 sqlite3PagerOpen 时被作废，之后在写到页、spill 时累加。统计信息在 sqlite_stat1 这类页里不直接出现，但 sqlite3PagerFlush 与 pagerStress 每次操作都会改它 —— 所以 PAGER_STAT_WRITE=2、PAGER_STAT_SPILL=3 这些下标是状态的一部分。

### 内存映射页与普通页的释放差别

PgHdr 带 PGHDR_MMAP 时它是从内存映射的文件直接读来的页，释放走 pagerReleaseMapPage，把映射引用放回；否则走 sqlite3PcacheRelease 减引用计数。写回机制里只有在释放页引用（Unref）时才需要区分这两条路 —— 写内容本身不区分。

### Pager 上写回相关的函数指针

pagerStress 以回调的形式注册给页缓存（sqlite3PcacheOpen 的第五个参数）；页缓存满了要回收脏页时调它。这个回调的契约是「返回 OK 表示这页可以丢掉或写完了」。pPager->xReinit 是页重新初始化的回调，打开时由 Btree 传入。写回与缓存之间就靠这两条回调联系，没有直接的结构体引用。

### 扇区大小与写回粒度

sectorSize 是设备的扇区大小，SQLite 写回时的假设是「写一页不能破坏同一扇区里别的页」。当扇区大小大于页大小时（例如页 512、扇区 4096），pagerWriteLargeSector 会把这一扇区里的所有页都视为已被改动。页大小的选择也与扇区大小相关（见 G01），所以这两个字段不是孤立设置的。

## 一次操作里数据怎么变

**一次 sqlite3PagerFlush**：① rc = pPager->errCode，非零就带着这个错误返回；② MEMDB 直接跳过（内存库没有文件）；③ pList = sqlite3PcacheDirtyList(pPCache) 拿到按页号排序的脏页链；④ 遍历每个脏页，nRef==0 的调 pagerStress，其余跳过。

**一次 pagerStress(pPager, pPg)**：① errCode 非零（NEVER(errCode)）就返回；② doNotSpill 命中 ROLLBACK/OFF 返回，带 NEED_SYNC 且 NOSYNC 命中返回；③ aStat[SPILL]++；④ WAL 模式：subjournalPageIfRequired 后 pagerWalFrames 写帧；⑤ 回滚模式：先 syncJournal(pPager, 1)，再 pager_write_pagelist(pPager, pPg)；⑥ 成功则 sqlite3PcacheMakeClean(pPg)。

**一次 sqlite3PagerSync**：sqlite3OsFileControl(fd, SQLITE_FCNTL_SYNC, zSuper)，NOTFOUND 归一成 OK；若 OK 且 !noSync 再调 sqlite3OsSync(fd, syncFlags)。

### 一次 pager_write_pagelist 的逐页循环

pager_write_pagelist 遍历一条脏页链表：对每一页先判断 pgno<=dbSize 且不带 DONT_WRITE，满足才写；写之前若页号是 1 要先更新 change counter；写入的偏移是 (pgno-1)*pageSize，长度是 pageSize；写完更新 dbFileSize 与 aStat[WRITE]，并调 sqlite3BackupUpdate 通知备份。无论有没有写，最后都调 pager_set_pagehash 更新页哈希。整条链处理完，这一批脏页的「是否已写」状态就都确定了。

### 一次提交阶段的完整顺序

sqlite3PagerCommitPhaseOne 在非 WAL 分支里依次：pager_incr_changecounter 更新 change counter；writeSuperJournal 把主日志名写进日志；syncJournal 同步回滚日志；sqlite3PcacheDirtyList 取脏页；pager_write_pagelist 写进文件；sqlite3PcacheCleanAll 把所有页标干净；需要时 pager_truncate 补截；最后若 !noSync 调 sqlite3PagerSync 同步数据库文件。顺序不可调：日志必须比页先落盘，否则崩溃后旧内容回不来。

### 一次同步的两级入口

sqlite3PagerSync 先把同步这件事交给 VFS：发 SQLITE_FCNTL_SYNC（操作码 21），参数是 zSuper 字符串指针；VFS 不认识就回 SQLITE_NOTFOUND，被归一为 OK。只有这一步成功后，且 noSync 为假，才调 sqlite3OsSync(fd, syncFlags)。sqlite3OsSync 本身也有一层短路：flags 为 0 直接返回 OK，不进 VFS。

### 一次溢出回收的两种模式

pagerStress 开头检查 doNotSpill 是否命中 SPILLFLAG_ROLLBACK 或 SPILLFLAG_OFF，命中就直接返回 —— 回滚进行中不让缓存往外写页，关了 cache_spill 也不让。随后若页带 NEED_SYNC 而当前又处于 SPILLFLAG_NOSYNC，同样返回。通过之后 WAL 模式走 pagerWalFrames，回滚模式先 syncJournal 再写文件，成功后调 sqlite3PcacheMakeClean 把页标干净。

### 一次 WAL 溢出的子日志

WAL 模式下 pagerStress 写帧之前先 subjournalPageIfRequired(pPg)：如果页的旧内容需要进子日志，这一步先把原像记下来；之后 pagerWalFrames(pPager, pPg, 0, 0) 把页写成 WAL 帧。这说明同一个 pagerStress 入口两种模式下做的事不同，而差异被限制在这几行里、后面共享的只有置净那一步。

## 边界与常见误解

- **以为 flush 会刷所有脏页**：只刷 nRef==0 的页 —— 正在被上层使用的页不能动。
- **以为同步总是进 VFS**：syncFlags 为 0（noSync）时 sqlite3OsSync 直接返回 SQLITE_OK，连 xSync 都不调。
- **以为 SQLITE_NOTFOUND 是错误**：sqlite3OsFileControl 返回 NOTFOUND 被归一成 SQLITE_OK（VFS 不认识这个操作码），只有别的错误才上抛。
- **以为 sqlite3PagerTruncateImage 会改文件**：它只改内存里的 dbSize；真正改文件的是 pager_truncate，而且只在提交路径里调用。
- **以为扩大文件用 truncate 就行**：扩大时不改现有内容，只补写一个零页并用 SIZE_HINT 预告最终大小。
- **以为 DONT_WRITE 是永久的**：它只是跳过这一次写回，cached 页若再被修改会被置脏并清掉该位。
- **以为 PGHDR_NEED_SYNC 只影响这一页**：它决定写回之前是否要先 syncJournal，是一个与日志一致性挂钩的页级标记。
- **以为 page1 可以用 UnrefNotNull 释放**：它明确只用于非 page1 的引用，page1 要用 sqlite3PagerUnrefPageOne。

### 扇区比页大时

pagerWriteLargeSector 处理扇区大于页大小的情况：写一页会连带改到扇区里其他页的字节，所以必须把同一扇区内的所有页一并登记进日志。它的循环用 sqlite3PagerGet 取页，pager_write 逐页处理，最后用 sqlite3PagerUnrefNotNull 释放引用 —— 这正是 release 原语的一个使用点。

## 机制是什么

这一层解决的是「缓存里的新内容和磁盘上的旧文件如何一致」的问题，分三个动作：

1. **写回（writeback）**：把脏页内容写到数据库文件的对应页偏移上。
2. **同步（sync）**：对数据库文件描述符发起 `xSync`，把内容交给操作系统持久化。
3. **截断（truncate）**：当数据库镜像变小（auto-vacuum 把空闲页移到文件尾并裁掉，或事务扩展后再回缩）时，把磁盘文件裁到新的页数。

边界上，本机制不负责把修改前的原像写进回滚日志（那是 G03 的 `sqlite3PagerWrite` / `sqlite3PagerCommitPhaseOne` 里的 `syncJournal` 与 `pagerAddPageToRollbackJournal`），也不负责真正的 OS 层 `xWrite` / `xSync` 系统调用实现（J 组）；本机制只决定「写哪一页、写到哪个偏移、什么时候 sync、什么时候 truncate」。

**架构推论：** 由于写回与同步都发生在同一个 `Pager` 对象上、且都作用于同一个文件描述符 `pPager->fd`，本机制在 WAL 模式下被旁路——WAL 模式下脏页写往 WAL 帧而不是数据库文件，`sqlite3PagerSync` 对主库文件而言不再承担事务持久化的职责。

## 怎么实现的

### 写回入口：`sqlite3PagerFlush`

`sqlite3PagerFlush` 是「把所有未被引用的脏页刷到磁盘」的公开入口。函数体的逻辑很短：

- 先取 `int rc = pPager->errCode`，此前若已有错误则直接带着这个错误码返回。
- `if( !MEMDB )` 才继续：内存数据库没有文件可写。
- 调 `sqlite3PcacheDirtyList(pPager->pPCache)` 拿到按页号排序的脏页链表。
- 遍历链表，`if( pList->nRef==0 )` 即该页没有其他引用者，调用 `pagerStress((void*)pPager, pList)` 把它刷出去；`pList->nRef!=0` 的页被跳过——有引用的页正在被上层使用，不能在它脚下换内容。

### 真正的落盘：`pagerStress` → `pager_write_pagelist`

`pagerStress` 是页缓存交给分页器的「回调式回收钩子」（在 `sqlite3PagerOpen` 里以 `memDb?pagerStress:0` 的形式注册给 `sqlite3PcacheOpen`）。它的工作顺序：

- 早退条件一：`if( NEVER(pPager->errCode) ) return SQLITE_OK;`——已处于错误态时不回收，避免把半写状态落盘造成损坏。
- 早退条件二：`pPager->doNotSpill` 命中 `SPILLFLAG_ROLLBACK` 或 `SPILLFLAG_OFF` 时不回收；此外若该页带 `PGHDR_NEED_SYNC` 且处于 `SPILLFLAG_NOSYNC` 保护下也不回收。`SPILLFLAG_OFF` 由 `sqlite3PagerSetFlags` 在未设置 `PAGER_CACHESPILL` 时置位，对应 `PRAGMA cache_spill=OFF`。
- `pPager->aStat[PAGER_STAT_SPILL]++` 记录一次溢出回收（`PAGER_STAT_SPILL` 定义为 `3`）。
- WAL 模式走另一条路：先 `subjournalPageIfRequired(pPg)`，再 `pagerWalFrames(pPager, pPg, 0, 0)` 写一帧到 WAL。
- 回滚日志模式：`#ifdef SQLITE_ENABLE_BATCH_ATOMIC_WRITE` 下非临时文件先 `sqlite3JournalCreate(pPager->jfd)`；随后若 `pPg->flags&PGHDR_NEED_SYNC` 或 `pPager->eState==PAGER_WRITER_CACHEMOD`，先调 `syncJournal(pPager, 1)` 把日志同步。
- 最后 `rc = pager_write_pagelist(pPager, pPg)` 把页内容写进数据库文件。
- 成功时调 `sqlite3PcacheMakeClean(pPg)` 把页标记为干净。

`pager_write_pagelist` 是真正调用 OS 写的地方：

- 前置断言：`assert( !pagerUseWal(pPager) )`、`assert( pPager->eLock==EXCLUSIVE_LOCK )`——回滚日志模式下写数据库文件必须已持有排他锁。
- 若 `!isOpen(pPager->fd)`（临时文件尚未打开），先 `pagerOpentemp(pPager, pPager->fd, pPager->vfsFlags)`。
- **文件大小预告**：当 `pPager->dbHintSize<pPager->dbSize` 且当前页脏或页号超过 `dbHintSize` 时，用 `sqlite3OsFileControlHint(pPager->fd, SQLITE_FCNTL_SIZE_HINT, &szFile)` 告诉 VFS 最终文件大小为 `pPager->pageSize * pPager->dbSize`，并把 `pPager->dbHintSize` 更新为 `pPager->dbSize`。
- 逐页写入循环里有个关键判断：`if( pgno<=pPager->dbSize && 0==(pList->flags&PGHDR_DONT_WRITE) )`。页号超过 `pPager->dbSize` 的页**不写**——这正是 `sqlite3PagerTruncateImage` 收缩镜像后，被裁掉的页仍在缓存里但不应再落盘的机制；`PGHDR_DONT_WRITE` 由 `sqlite3PagerDontWrite` 置位，用于大 DELETE 时跳过不再需要的页。
- 写入偏移：`i64 offset = (pgno-1)*(i64)pPager->pageSize;`，写调用为 `sqlite3OsWrite(pPager->fd, pData, pPager->pageSize, offset)`，一次写满一页。
- 第 1 页特殊处理：写之前先 `pager_write_changecounter(pList)`，它把 `dbFileVers` 加一后用 `put32bits` 写入页内偏移 `24` 处，同时在偏移 `92` 写同样的计数器、偏移 `96` 写 `SQLITE_VERSION_NUMBER`。写完第 1 页后用 `memcpy(&pPager->dbFileVers, &pData[24], sizeof(pPager->dbFileVers))` 把内存里的版本号同步成文件里的值。
- 文件增长时更新 `pPager->dbFileSize`（`if( pgno>pPager->dbFileSize ) pPager->dbFileSize = pgno;`），并 `pPager->aStat[PAGER_STAT_WRITE]++`（`PAGER_STAT_WRITE` 定义为 `2`）。
- 写完通知备份：`sqlite3BackupUpdate(pPager->pBackup, pgno, (u8*)pList->pData)`。
- 无论写没写，都调 `pager_set_pagehash(pList)` 更新页哈希。

### 同步：`sqlite3PagerSync`

```c
int sqlite3PagerSync(Pager *pPager, const char *zSuper){
  int rc = SQLITE_OK;
  void *pArg = (void*)zSuper;
  rc = sqlite3OsFileControl(pPager->fd, SQLITE_FCNTL_SYNC, pArg);
  if( rc==SQLITE_NOTFOUND ) rc = SQLITE_OK;
  if( rc==SQLITE_OK && !pPager->noSync ){
    assert( !MEMDB );
    rc = sqlite3OsSync(pPager->fd, pPager->syncFlags);
  }
  return rc;
}
```

三步：

1. 先用 `sqlite3OsFileControl` 发 `SQLITE_FCNTL_SYNC`（操作码 `21`），参数是 `zSuper` 指针。这给自定义 VFS 一个「顺便处理同步」的机会。VFS 不认识这个操作码时返回 `SQLITE_NOTFOUND`，此时被就地归一成 `SQLITE_OK`，不算错误。
2. 只有上一步成功且 `!pPager->noSync` 时，才真正调 `sqlite3OsSync(pPager->fd, pPager->syncFlags)`。
3. `sqlite3OsSync` 在 `src/os.c` 里的实现是 `return flags ? id->pMethods->xSync(id, flags) : SQLITE_OK;`——`flags` 为 `0` 时直接返回 `SQLITE_OK`，根本不进 VFS。

`syncFlags` 的取值由 `sqlite3PagerSetFlags` 决定：`pPager->noSync` 为真时 `syncFlags = 0`（于是 `sqlite3OsSync` 直接短路）；否则若 `pgFlags & PAGER_FULLFSYNC` 则 `syncFlags = SQLITE_SYNC_FULL`（`0x00003`），否则 `syncFlags = SQLITE_SYNC_NORMAL`（`0x00002`）。`noSync` 在 `sqlite3PagerSetFlags` 开头被置位的情况有两种：`pPager->tempFile` 为真（临时文件不落盘），或 `level==PAGER_SYNCHRONOUS_OFF`（对应 `PRAGMA synchronous=OFF`）。

### 截断：`sqlite3PagerTruncateImage` 与 `pager_truncate`

`sqlite3PagerTruncateImage` **不改磁盘文件**，只改内存状态：函数体只有一句 `pPager->dbSize = nPage;`，并带两个断言 `pPager->dbSize>=nPage || CORRUPT_DB` 和 `pPager->eState>=PAGER_WRITER_CACHEMOD`。它的注释明确写了这个函数「只在提交事务前调用一次」，调用之后事务必须提交或回滚。它的作用是让 `pager_write_pagelist` 里那句 `pgno<=pPager->dbSize` 判断生效，把超出新镜像的脏页拦在磁盘之外。

真正改文件的是 `pager_truncate`：

- 只在 `isOpen(pPager->fd)` 且状态为 `pPager->eState>=PAGER_WRITER_DBMOD` 或 `pPager->eState==PAGER_OPEN` 时动手，并断言 `pPager->eLock==EXCLUSIVE_LOCK`。
- 先 `sqlite3OsFileSize(pPager->fd, &currentSize)` 取当前大小，`newSize = szPage*(i64)nPage`。
- `currentSize>newSize` 时调 `sqlite3OsTruncate(pPager->fd, newSize)` 真正截短。
- `currentSize<newSize` 且 `(currentSize+szPage)<=newSize` 时不改文件内容，而是用 `sqlite3OsFileControlHint(pPager->fd, SQLITE_FCNTL_SIZE_HINT, &newSize)` 预告大小，再把 `pPager->pTmpSpace` 清零后 `sqlite3OsWrite(pPager->fd, pTmp, szPage, newSize-szPage)` 补写最后一个零页——注释说明这是为了避开某些 OS 实现对「把文件截断到比当前更大」处理不当的问题。
- 成功后 `pPager->dbFileSize = nPage`。

`pager_truncate` 的调用点在 `sqlite3PagerCommitPhaseOne` 里：`if( pPager->dbSize>pPager->dbFileSize )` 时算出 `nNew = pPager->dbSize - (pPager->dbSize==PAGER_SJ_PGNO(pPager))` 再调 `pager_truncate(pPager, nNew)`。注释解释了这一分支的成因：本次事务扩展了数据库镜像、随后最后一页又被移入 freelist，导致最后一页从未写出，磁盘文件偏小，此时补截一次。

### 提交路径上的完整顺序

`sqlite3PagerCommitPhaseOne` 在非 WAL 分支里的顺序是：

1. `pager_incr_changecounter` 更新 change-counter（或在 atomic-write 优化可用时走 `pager_incr_changecounter(pPager, 1)` 的直接写模式）。
2. `writeSuperJournal(pPager, zSuper)` 把主日志名写进日志。
3. `syncJournal(pPager, 0)` 同步回滚日志。
4. `pList = sqlite3PcacheDirtyList(pPager->pPCache)` 取出脏页链表。
5. `pager_write_pagelist(pPager, pList)` 把脏页写进数据库文件。
6. `sqlite3PcacheCleanAll(pPager->pPCache)` 把所有页标记为干净。
7. 需要时 `pager_truncate` 补截文件。
8. `if( !noSync ) rc = sqlite3PagerSync(pPager, zSuper);` 最终同步数据库文件。

第 8 步的 `noSync` 是 `sqlite3PagerCommitPhaseOne` 的入参，注释写明：此时数据库文件本身不同步，调用方必须在 `sqlite3PagerCommitPhaseTwo` 删除日志文件之前自己调 `sqlite3PagerSync`。

### 引用释放：`sqlite3PagerUnrefNotNull`

`sqlite3PagerUnrefNotNull` 是「释放一个页引用」的内部版本：

- `if( pPg->flags & PGHDR_MMAP )` 时走 `pagerReleaseMapPage(pPg)`（内存映射页的释放路径不同），否则走 `sqlite3PcacheRelease(pPg)`。
- 函数注释明确约束：它只能用于「不是 page1 的最后一次引用」的场景，因为 btree 层在整个生命周期内持有 page1；末尾的 `assert( sqlite3PcacheRefCount(pPager->pPCache)>0 )` 标注了 `tag-20230419-2` 这个不变式。释放 page1 要用 `sqlite3PagerUnrefPageOne`，后者额外调 `pagerUnlockIfUnused(pPager)` 在页数归零时释放数据库锁。

在写回机制里它出现在 `pagerWriteLargeSector` 中：扇区大于页大小时，需要把同一扇区内的所有页一并登记进日志，循环里用 `sqlite3PagerGet` 取页后调 `pager_write(pPage)`，再用 `sqlite3PagerUnrefNotNull(pPage)` 释放引用。

## 关键取舍

**取舍一：只刷「无引用」的脏页。** `sqlite3PagerFlush` 的 `pList->nRef==0` 判断意味着被上层持有的脏页不会被后台刷盘。这换来的是「不会在别人脚下改内容」的内存安全，代价是脏页堆积在缓存里。

**取舍二：写回与日志同步的先后顺序不可颠倒。** `pagerStress` 里先 `syncJournal(pPager, 1)` 再 `pager_write_pagelist`，因为一旦页内容落到数据库文件，回滚日志里必须有对应的原像，否则崩溃后无法回滚。`PGHDR_NEED_SYNC` 这个页级标记正是用来表达「这一页的原像必须先落盘」的。

**取舍三：`sqlite3PagerSync` 把 `SQLITE_FCNTL_SYNC` 的 `SQLITE_NOTFOUND` 当成成功。** 源码注释在 `src/os.c` 的 `sqlite3OsFileControl` 处写明：核心必须用 `OsFileControl` 而不是 `OsFileControlHint`，因为自定义 VFS（如 zipvfs）在这里返回错误，通常意味着提交真的失败了。所以只有 `SQLITE_NOTFOUND`（「不认识这个操作码」）被放过，其他错误码照常向上传。

**取舍四：截断分「缩小」和「扩大」两种处理。** 缩小时真调 `sqlite3OsTruncate`；扩大时不动已有内容，只补写一个零页并用 `SQLITE_FCNTL_SIZE_HINT` 预告最终大小。这是为绕开某些 OS 实现对「扩大文件」语义不一致的处理。

**取舍五：`synchronous` 的强度在 `sqlite3PagerSetFlags` 里一次性定档。** `noSync` 决定 `syncFlags` 是否为 `0`（`0` 时 `sqlite3OsSync` 连 VFS 都不进），`PAGER_FULLFSYNC` 决定用 `SQLITE_SYNC_FULL` 还是 `SQLITE_SYNC_NORMAL`。`sqlite3PagerSetFlags` 的注释特别提醒不要把 `synchronous=FULL` 与 `SQLITE_SYNC_FULL` 混为一谈：后者指 macOS 风格的 `fcntl(F_FULLFSYNC)`，在非 macOS 平台上两者没有区别。

**取舍六：页级跳过写回。** `PGHDR_DONT_WRITE`（由 `sqlite3PagerDontWrite` 置位，条件是 `!pPager->tempFile && (pPg->flags&PGHDR_DIRTY) && pPager->nSavepoint==0`）让大 DELETE 场景下已经作废的页不必落盘。`sqlite3PagerDontWrite` 的注释称这一优化能让大 DELETE 提速四倍。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| src/pager.c | `sqlite3PagerFlush` | 把缓存里所有无引用的脏页刷盘；取 `sqlite3PcacheDirtyList` 的有序脏页链表，只处理 `nRef==0` 的页 |
| src/pager.c | `sqlite3PagerSync` | 同步数据库文件：先发 `SQLITE_FCNTL_SYNC`，再按 `syncFlags` 调 `sqlite3OsSync`；`noSync` 为真时跳过 |
| src/pager.c | `sqlite3PagerTruncateImage` | 只改内存状态 `pPager->dbSize = nPage`，让超出新镜像的脏页在写回时被 `pgno<=pPager->dbSize` 拦掉 |
| src/pager.c | `sqlite3PagerUnrefNotNull` | 释放页引用；MMAP 页走 `pagerReleaseMapPage`，其余走 `sqlite3PcacheRelease`；不得用于 page1 的最后一次引用 |
| src/pager.c | `pagerStress` | 页缓存的回收钩子；检查 `doNotSpill`/`SPILLFLAG_*` 早退，WAL 下写帧，回滚日志下先 `syncJournal` 再写回，成功后 `sqlite3PcacheMakeClean` |
| src/pager.c | `pager_write_pagelist` | 真正落盘：`sqlite3OsWrite` 按 `(pgno-1)*pageSize` 偏移写满一页，第 1 页先 `pager_write_changecounter`，写后更新 `dbFileSize` 并通知 `sqlite3BackupUpdate` |
| src/pager.c | `pager_truncate` | 实际改文件大小：缩小时 `sqlite3OsTruncate`，扩大时补写一个零页并用 `SQLITE_FCNTL_SIZE_HINT` 预告大小 |
| src/pager.c | `sqlite3PagerCommitPhaseOne` | 提交编排：更新 change-counter → `writeSuperJournal` → `syncJournal` → `pager_write_pagelist` → `sqlite3PcacheCleanAll` → `pager_truncate` → `sqlite3PagerSync` |
| src/pager.c | `sqlite3PagerSetFlags` | 依据 `PAGER_SYNCHRONOUS_MASK`/`PAGER_FULLFSYNC`/`PAGER_CACHESPILL` 决定 `noSync`、`syncFlags`、`walSyncFlags` 与 `SPILLFLAG_OFF` |
| src/pager.c | `pager_write_changecounter` | 把 change-counter 写入页内偏移 `24`，偏移 `92` 写同一计数器，偏移 `96` 写 `SQLITE_VERSION_NUMBER` |
| src/pager.c | `sqlite3PagerDontWrite` | 置 `PGHDR_DONT_WRITE` 跳过无用的页写回；条件含 `pPager->nSavepoint==0` |
| src/pager.c | `pagerWriteLargeSector` | 扇区大于页大小时把同扇区所有页一并登记进日志，循环内用 `sqlite3PagerUnrefNotNull` 释放引用 |
| src/pcache.c | `sqlite3PcacheDirtyList` | 返回按页号排序的全部脏页链表，`sqlite3PagerFlush` 与 `sqlite3PagerCommitPhaseOne` 都用它取脏页 |
| src/os.c | `sqlite3OsSync` | `flags ? id->pMethods->xSync(id, flags) : SQLITE_OK`，`flags` 为 `0` 时不进 VFS |
| src/os.c | `sqlite3OsFileControl` | 派发 `xFileControl`；注释说明核心必须用本函数而非 `sqlite3OsFileControlHint`，以便捕获 VFS 的真实失败 |

## 与主核 / AI 的关系

本机制是主核 `engine/db/storage/` 一层可以直接对照的样板：主核自研分页器同样要面对「脏页何时落盘」「文件何时 fsync」「文件如何截断」三件事，而 SQLite 在这里给出的答案有两点值得移植——

- **写回与元数据同步分离**：`sqlite3PagerSync` 里 `SQLITE_FCNTL_SYNC` 与 `sqlite3OsSync` 分两步，先把「同步这件事」交给可替换的 VFS 层，再决定是否真的落盘。主核若要支持自定义存储后端，这个分层直接可用。
- **截断只是内存状态的推迟执行**：`sqlite3PagerTruncateImage` 只改 `dbSize`，真正动文件的时机由提交路径统一决定，避免了「页已经被判死却仍占着磁盘」的不一致窗口。

对 AI 检索而言，本页覆盖的是 SQLite 里「缓存 → 文件」这条数据落地的边界：与之相邻的 G02（页获取与引用计数）解释了脏页如何被标记，G03（回滚日志写入）解释了原像如何被保存，H 组（WAL）则是同一批脏页的另一种落地方式。

## 参考

- [PRAGMA synchronous](https://sqlite.org/pragma.html#pragma_synchronous) —— 官方文档中同步级别（OFF / NORMAL / FULL / EXTRA）与各模式行为的定义。
- [PRAGMA cache_spill](https://sqlite.org/pragma.html#pragma_cache_spill) —— 官方文档中缓存溢出（spill）行为与 `PRAGMA cache_spill=N` 阈值语义的定义。
- [PRAGMA journal_mode](https://sqlite.org/pragma.html#pragma_journal_mode) —— 官方文档中 DELETE / TRUNCATE / PERSIST / MEMORY / WAL / OFF 各日志模式的说明。
- [Atomic Commit In SQLite](https://sqlite.org/atomiccommit.html) —— 官方文档中回滚日志与原子提交的整体流程。
- [sqlite/sqlite — src/pager.c（GitHub 镜像）](https://github.com/sqlite/sqlite/blob/master/src/pager.c) —— 分页器源码，本页所有函数体均以此为准。
