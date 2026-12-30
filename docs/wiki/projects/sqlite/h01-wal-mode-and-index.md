---
project: sqlite
feature: wal-mode-and-index
page_type: feature
schema_version: 2
refs:
  - path: src/wal.c
    symbols: [sqlite3WalOpen, sqlite3WalClose, sqlite3WalBeginReadTransaction]
  - path: src/pager.c
    symbols: [sqlite3PagerOpenWal, sqlite3PagerCloseWal]
---

# WAL 模式与索引文件

<figure class="wiki-viz" data-viz="sqlite-h01-wal-mode-and-index" data-kind="flow-chart" data-title="SQLite WAL 模式与索引文件：-wal、-shm 与 wal-index"></figure>

## 一句话职责

该机制负责 WAL 模式的开启与关闭、WAL 文件本身以及其共享内存索引（wal-index，即 `-shm` 文件）的建立与映射；帧的写入与读回（h02）、帧回写进数据库并截断 WAL 的检查点（h03）不在本页范围内。

## 先讲个场景

执行一句 PRAGMA journal_mode=WAL，磁盘上就多出两个文件：-wal —— 预写日志，记录每一次提交的帧；-shm —— 共享内存索引（wal-index），让多个进程能在同一份映射上协调「谁在写、谁在读、读到第几帧」。

场景一：应用从回滚日志模式切到 WAL。sqlite3PagerOpenWal 先问 VFS「支不支持共享内存」，再调 sqlite3WalOpen 打开日志文件、分配 Wal 对象；这一步同时决定索引是走 mmap 的共享内存还是进程内的堆内存（独占锁模式下 -shm 被省掉）。

场景二：读者开始一个读事务。sqlite3WalBeginReadTransaction 会反复尝试拿到某个读锁，失败就按退避节奏重试；拿到之后，读者看到的是「某个帧号之前」的快照，后续写者继续追加帧也不会影响它。

场景三：切回 DELETE 模式。sqlite3PagerCloseWal 先取数据库的 EXCLUSIVE 锁（别的连接会挡住它），检查点成功后按 PERSIST_WAL 决定删掉 -wal 还是截断它。

这一页讲三件事：三个文件与 136 字节索引头的布局（机制）、打开与关闭的流程（实现）、以及快照与锁这些读事务的细节。

### 为什么 WAL 模式需要 -shm 这个文件

回滚日志模式里每个连接轮流读写数据库文件，靠的是文件系统的字节锁。WAL 让读者不再阻塞写者：写者往 -wal 追加帧，读者按帧号读旧版本。要做到这一点，多个连接必须共享一份「当前帧号、页号到帧的映射、谁在写」的状态 —— 这就是 -shm 的作用。它不是数据库的持久化内容，所以崩溃后不需要它。

### 一次模式切换的完整流程

PRAGMA journal_mode=WAL 最终调用 sqlite3PagerOpenWal。Pager 层先确认这个 VFS 提供了 xShmMap（共享内存映射的方法），然后关掉回滚日志句柄、调用 sqlite3WalOpen 打开 -wal 文件并分配 Wal 对象。此时 pWal->hdr 还是空的，真正的索引头由第一次读事务去读（或恢复）。

## 数据结构长什么样

相关常量与结构：

- **WalIndexHdr（48 字节）**：索引头的两份拷贝里的第一份，含 iVersion、mxFrame 等字段；`assert(48 == sizeof(WalIndexHdr))`。
- **WalCkptInfo（40 字节）**：检查点信息，含 nBackfill（已回填到主库的帧数）、aLock 等；与两份头一起占 WALINDEX_HDR_SIZE = 136 字节。
- **索引页（WALINDEX_PGSZ = 32768）**：一个哈希表（ht_slot 槽 × HASHTABLE_NSLOT 8192）加一段页号数组（u32 × HASHTABLE_NPAGE 4096）。首个索引块被头部挖掉约 136 字节，只容纳 HASHTABLE_NPAGE_ONE = 4062 个槽。
- **锁**：WAL_WRITE_LOCK(0)、WAL_CKPT_LOCK(1)、WAL_RECOVER_LOCK(2)、WAL_READ_LOCK(I) = 3+I；读者锁数 WAL_NREADER = SQLITE_SHM_NLOCK - 3 = 5。锁字节从 WALINDEX_LOCK_OFFSET = 120 起，正好 8 个。
- **WAL 文件头**：WAL_HDRSIZE = 32 字节；每帧带 24 字节 WAL_FRAME_HDRSIZE 的帧头，正文是 pageSize 字节。
- **Wal 对象**：pWalFd（文件句柄，尾随在结构体后）、hdr（最近读到的头）、apWiData 与 nWiData（索引页指针数组）、readLock（-1 未持锁）、exclusiveMode（0 普通 / 1 独占 / 2 堆内存）、bShmUnreliable、syncHeader、padToSectorBoundary。

### 136 字节索引头怎么拼

WALINDEX_HDR_SIZE = 136 = 两份 WalIndexHdr（各 48 字节）加一份 WalCkptInfo（40 字节）。首块索引页的布局是：头部（136 字节，挖掉了哈希表与页号数组的前 136 字节空间，所以首块只有 4062 个槽），之后是哈希表槽数组与页号数组。walIndexHdr 返回首块首地址，walCkptInfo 返回偏移 24 字节处（sizeof(WalIndexHdr)/2）—— 也就是两份头之后的位置。

### 索引页：哈希表 + 页号数组

每页 32768 字节 = HASHTABLE_NSLOT 个 ht_slot 槽（8192 × 4 字节）加 HASHTABLE_NPAGE 个 u32 页号（4096 × 4 字节）。哈希函数用 HASHTABLE_HASH_1 = 383 做步长，把页号散列到槽里；冲突时沿槽向后探测。页号数组把「第 i 帧对应的数据库页号」按帧序存放，查映射时先哈希表定位再核对页号。

### 锁字节的布局

索引头后面紧跟着 8 个锁字节，从 WALINDEX_LOCK_OFFSET = 120 起：WAL_WRITE_LOCK 在 120，WAL_CKPT_LOCK 在 121，WAL_RECOVER_LOCK 在 122，五个读锁 WAL_READ_LOCK(0..4) 在 123 到 127。每个字节是一个 sqlite3_shm 锁（VFS 的 xShmLock 用）。八把锁里只有一把写锁、一把检查点锁、一把恢复锁，其余都是读者锁 —— 所以多个读者可以同时持有不同的读锁。

### Wal 对象里几个字段的含义

hdr 是最近一次成功读到的 WalIndexHdr 副本（判断快照用）；readLock 是当前持有的读锁下标，-1 表示没持锁；nBackfill 在 WalCkptInfo 里，表示已经回填到主库的帧数；mxFrame 是 WAL 里最后一个有效帧号；iCallback / pCallback 在检查点时回调上层。exclusiveMode 三态：0 普通共享内存、1 独占、2 堆内存（bNoShm 时为 2）。

### 帧与帧头

WAL 文件以 32 字节的文件头开始（magic、版本 3007000、页大小、检查点序号、salt 等），之后是一帧一帧的记录：每帧先一个 24 字节的帧头（页号、已提交库大小 dbSize、salt 两份、校验和），后面跟 pageSize 字节的页内容。一帧里页号与 dbSize 都为 0 时是提交标记。整帧大小 = 24 + pageSize。

### 哈希函数与槽位

walHashGet 用 HASHTABLE_HASH_1 = 383 作为初始槽位：哈希值由页号乘 383 再与表长取模得到；冲突时线性探测下一个槽。槽里存的是「页号数组的下标」，0 表示空槽。哈希表只建在 wal-index 的共享内存页里，不写进 -wal 文件 —— 所以 -shm 可以丢弃后由 walIndexRecover 按 -wal 内容重建。

### 读者与写者的锁状态

WAL 有四类参与者：写者持 WAL_WRITE_LOCK 排他锁；检查点持 WAL_CKPT_LOCK；恢复者持 WAL_RECOVER_LOCK；读者各持一个 WAL_READ_LOCK(I) 的共享锁，I 表示它读的帧之后的「读标记」槽位（read-mark）。读标记记录在 WalCkptInfo 的 aReadMark[5] 数组里，共 WAL_NREADER = 5 项。

## 一次操作里数据怎么变

**一次开启（PRAGMA journal_mode=WAL）**：① sqlite3PagerOpenWal 排除 tempFile 与已开 WAL；② sqlite3PagerWalSupported 检查非 noLock 且有 xShmMap（或 exclusiveMode）；③ 关掉回滚日志句柄 jfd，调 pagerOpenWal；④ 独占模式先取数据库 EXCLUSIVE 锁；⑤ sqlite3WalOpen：sqlite3MallocZero 分配 Wal + 文件对象，以 READWRITE|CREATE|WAL 打开 -wal，按 bNoShm 定 exclusiveMode，按设备能力清两个标志；⑥ 成功置 journalMode = PAGER_JOURNALMODE_WAL。

**一次读事务**：walBeginReadTransaction 循环调 walTryBeginRead；约第 6 次起开始 sleep，第 10 次起延迟 (cnt-9)*(cnt-9)*39 微秒，最多重试 100 次，超了返回 SQLITE_PROTOCOL。walIndexReadHdr 先 walIndexPage 映射首块；返回 SQLITE_READONLY_CANTINIT 就置 bShmUnreliable 并把 exclusiveMode 改成堆内存模式。之后 walIndexTryHdr 读两份头并验校验和，失败则取 WAL_WRITE_LOCK 重试，仍失败就 walIndexRecover 重建索引。

**一次关闭 WAL**：sqlite3PagerCloseWal 发现 pWal 为空但 -wal 存在就先 SQLITE_ACCESS_EXISTS，取 SHARED_LOCK 并 pagerOpenWal；然后取 EXCLUSIVE 锁调 sqlite3WalClose：先做 PASSIVE 检查点，读 PERSIST_WAL，不保留就 isDelete=1，最后 walIndexClose（堆内存逐页 free / 否则 xShmUnmap）、关 -wal、删或不删。

### 一次 walIndexPage 的取页

walIndexPage(pWal, iPage, ppPage) 先看 pWal->apWiData[iPage] 是否已经映射过：有就直接返回指针。否则进 walIndexPageRealloc：它先用 sqlite3Realloc 把 apWiData 放大到 (1+iPage) 个指针并清零新区间，然后按模式取页 —— 堆内存模式 malloc 32768 字节，共享内存模式调 xShmMap(pDbFd, iPage, 32768, writeLock, addr)。返回 SQLITE_READONLY 时置 WAL_SHM_RDONLY 位并把错误码改成 OK，让只读 shm 能继续用。

### 一次读锁的重试节奏

walTryBeginRead 返回 WAL_RETRY（-1）时，walBeginReadTransaction 继续循环。walTryBeginRead 内部用 cnt 计数：前 5 次不 sleep；第 6 次 sleep 1 微秒；从第 10 次起是 (cnt-9)*(cnt-9)*39 微秒，第 100 次约 323 毫秒，全部加起来约 10 秒；超过 WAL_RETRY_PROTOCOL_LIMIT 100 次返回 SQLITE_PROTOCOL。这段数字说明「读锁被占用」是预期内的常态，不是错误。

### 一次索引头的读与恢复

walIndexReadHdr 先映射首块，失败（非只读降级）直接返回错误码。接着 walIndexTryHdr 读两份头并验校验和：失败时，若 bShmUnreliable 为 0 且只读 shm，取 WAL_WRITE_LOCK 共享锁重试一次；仍失败返回 SQLITE_READONLY_RECOVERY。否则取写锁（排他）重试，拿到锁时 writeLock 置 2，重试仍失败说明头损坏，调 walIndexRecover 重建索引并置 *pChanged = 1。最后检查 hdr.iVersion != WALINDEX_MAX_VERSION 就 SQLITE_CANTOPEN。

### 一次检查点回填的入口

sqlite3WalClose 先取数据库文件 EXCLUSIVE 锁成功才进删除流程：置 exclusiveMode 为 WAL_EXCLUSIVE_MODE，调 sqlite3WalCheckpoint(...SQLITE_CHECKPOINT_PASSIVE...)，把 wal 里的帧全部回填到主库。成功后读 SQLITE_FCNTL_PERSIST_WAL：不为 1 就 isDelete=1（后续删 -wal）；为 1 且 mxWalSize>=0 则 walLimitSize(pWal, 0) 把 WAL 截到 0 字节。

### 一次全回填后的读锁选择

walTryBeginRead 会比对 pInfo->nBackfill 与 pWal->hdr.mxFrame：相等说明 WAL 已经全部回填到主库。此时取 WAL_READ_LOCK(0) 的共享锁并再读一次头，若头已变化（写者走了）就说明快照不一致，需要重试。持 READ_LOCK(0) 是「完全忽略 WAL 文件、直接读主库」的记号 —— 这是读者能走的最快路径。

### 一次模式切换的失败处理

sqlite3PagerOpenWal 在能力不足时返回 SQLITE_CANTOPEN 且不改变状态；sqlite3WalOpen 失败时调 walIndexClose(pRet, 0)、关闭 pWalFd、释放 pRet，*ppWal 不动。sqlite3PagerCloseWal 若拿不到 EXCLUSIVE 锁就返回 SQLITE_BUSY，关闭日志连接这一步不发生。这些失败路径都保证「要么完成切换，要么保持原样」。

## 边界与常见误解

- **以为 -shm 里存着数据库内容**：它只是索引与锁，不存页内容，也不落盘 fsync；删掉它后下次打开会通过 walIndexRecover 重建。
- **以为 VFS 不支持共享内存也能开 WAL**：sqlite3PagerWalSupported 要求 xShmMap 存在（或处于独占模式），否则 SQLITE_CANTOPEN，日志模式保持原值。
- **以为只读挂载的设备不能开 WAL**：共享内存不可写时会退化成私有堆内存索引（bShmUnreliable），代价是看不到别的连接的新写入。
- **以为关闭 WAL 不会阻塞**：sqlite3PagerCloseWal 需要 EXCLUSIVE 锁，其它连接没断开时拿不到锁，返回 SQLITE_BUSY。
- **以为 WAL 模式的锁和回滚模式一样**：WAL 的写锁、检查点锁、恢复锁与五个读锁都编在 -shm 索引头后面的 8 个字节里。
- **以为 wal-index 的大小是 4096 个槽**：每页哈希表 8192 个槽、页号数组 4096 项；首块因头部占位只剩 4062 项。
- **以为读事务第一次失败就报错**：walTryBeginRead 会重试上百次，第一次挂 SLEEP 的延迟只有 1 微秒，后面的延迟是平方增长。
- **以为 WAL 版本号是随便写的**：WALINDEX_MAX_VERSION 与 WAL_MAX_VERSION 都是 3007000，头里的 iVersion 不等就 SQLITE_CANTOPEN。

### 只读媒体与不可靠共享内存

只有 SQLITE_READONLY_CANTINIT（可打开但不可写、且无法确认有别的连接在维护它）才会触发降级：置 bShmUnreliable=1，exclusiveMode 改 WAL_HEAPMEMORY_MODE，此后读事务走 walBeginShmUnreliable，不再调 walIndexReadHdr。代价是这个连接看不到别的连接刚提交的内容。只有 xShmMap 返回低 8 位是 SQLITE_READONLY 时才置 WAL_SHM_RDONLY；恰好等于 SQLITE_READONLY 时把错误改成 OK。

## 机制是什么

WAL 模式下，一个数据库在盘上由三个文件描述：主库文件本身、`-wal` 预写日志文件、以及 `-shm` 共享内存索引。`-shm` 不是真的「读文件」——每个连接把它 mmap 进来当作共享内存，用来在多进程之间协调访问、并作为「帧号 → 数据库页号」映射的缓存。`-shm` 里不含数据库内容，也不是崩溃恢复所必需的，因此它从不落盘 fsync。

wal-index 的内存布局由 `wal.c` 中的一组常量钉死：`WalIndexHdr` 是 48 字节（`assert( 48 == sizeof(WalIndexHdr) )`），`WalCkptInfo` 是 40 字节（`assert( 40 == sizeof(WalCkptInfo) )`）。头部总长 `WALINDEX_HDR_SIZE` 为 136 字节（`assert( 136 == WALINDEX_HDR_SIZE )`），其构成是两份 `WalIndexHdr` 拷贝加一份 `WalCkptInfo`。8 个锁字节从 `WALINDEX_LOCK_OFFSET` 起算，该常量是 120（`assert( 120 == WALINDEX_LOCK_OFFSET )`），由 `sizeof(WalIndexHdr)*2+offsetof(WalCkptInfo,aLock)` 算出。

索引页大小 `WALINDEX_PGSZ` 由 `sizeof(ht_slot)*HASHTABLE_NSLOT + HASHTABLE_NPAGE*sizeof(u32)` 算出，等于 32768 字节（`assert( 32768 == WALINDEX_PGSZ )`）。其中 `HASHTABLE_NPAGE` 为 4096（必须是 2 的幂），`HASHTABLE_NSLOT` 为 `HASHTABLE_NPAGE*2`，即 8192；`HASHTABLE_HASH_1` 为 383。首个索引块被头部挖掉一段，只容纳 `HASHTABLE_NPAGE_ONE`（4062）个页号槽。

锁的编号也写死在常量里：`WAL_WRITE_LOCK` 为 0，`WAL_CKPT_LOCK` 为 1，`WAL_RECOVER_LOCK` 为 2，`WAL_READ_LOCK(I)` 为 `3+(I)`。读者锁的数量 `WAL_NREADER` 定义为 `SQLITE_SHM_NLOCK-3`，在默认 `SQLITE_SHM_NLOCK` 为 8 时是 5（`assert( 5 == WAL_NREADER )`）。

## 怎么实现的

### 打开：PAGER 层先判能力，再交给 WAL 层

`sqlite3PagerOpenWal` 是 Pager 层对外的入口。它先排除两类「无需动作」的情形：临时库（`pPager->tempFile`）和已经打开过 WAL 的连接（`pPager->pWal`），命中这两种情况时把 `*pbOpen` 置 1 直接返回 `SQLITE_OK`。其余情况下先做能力检查——`sqlite3PagerWalSupported` 的判定条件是：非 `noLock`、且（处于 `exclusiveMode` 或 VFS 的 `pMethods->iVersion>=2` 且存在 `xShmMap`）。不满足时返回 `SQLITE_CANTOPEN`，不进入 WAL 模式。随后无条件调 `sqlite3OsClose(pPager->jfd)` 关掉回滚日志句柄，再调用内部的 `pagerOpenWal`；成功时把 `pPager->journalMode` 设为 `PAGER_JOURNALMODE_WAL`，`pPager->eState` 置为 `PAGER_OPEN`。

`pagerOpenWal` 是真正的建连处：若 `pPager->exclusiveMode` 为真，先取数据库文件的 EXCLUSIVE 锁（`pagerExclusiveLock`），使「独占模式下用堆内存代替共享内存」的安排安全成立；然后调用 `sqlite3WalOpen(pPager->pVfs, pPager->fd, pPager->zWal, pPager->exclusiveMode, pPager->journalSizeLimit, &pPager->pWal)`，最后调 `pagerFixMaplimit`。

已存在 WAL 文件的库在打开时也走这条路：`pagerOpenWalIfPresent` 先用 `sqlite3OsAccess` 判断 `-wal` 是否存在，存在且数据库非空（`pagerPagecount` 得到的 `nPage` 不为 0）时调用 `sqlite3PagerOpenWal(pPager, 0)`；若 `nPage` 为 0 则删掉 `-wal`；若 `-wal` 不存在但 `journalMode` 已是 `PAGER_JOURNALMODE_WAL`，则改回 `PAGER_JOURNALMODE_DELETE`。

### `sqlite3WalOpen`：分配 Wal 对象并打开日志文件

`sqlite3WalOpen` 用 `sqlite3MallocZero(sizeof(Wal) + pVfs->szOsFile)` 分配内存，失败返回 `SQLITE_NOMEM_BKPT`。`pRet->pWalFd` 被安置在这块多分配内存的尾部（`(sqlite3_file *)&pRet[1]`），`readLock` 初始化为 -1 表示未持有任何读者锁。

日志文件以 `SQLITE_OPEN_READWRITE|SQLITE_OPEN_CREATE|SQLITE_OPEN_WAL` 打开。若 VFS 回填的 `flags` 带 `SQLITE_OPEN_READONLY`，则置 `pRet->readOnly = WAL_RDONLY`。

模式选择在这里定死：`pRet->exclusiveMode = (bNoShm ? WAL_HEAPMEMORY_MODE: WAL_NORMAL_MODE)`。`WAL_HEAPMEMORY_MODE` 为 2、`WAL_NORMAL_MODE` 为 0、`WAL_EXCLUSIVE_MODE` 为 1。`bNoShm` 来自 `pPager->exclusiveMode`，即 `PRAGMA locking_mode=EXCLUSIVE` 下的连接——此时不用共享内存，索引改为堆内存。

打开成功后按设备能力调整两个标志：若 `sqlite3OsDeviceCharacteristics(pDbFd)` 带 `SQLITE_IOCAP_SEQUENTIAL` 则 `syncHeader` 置 0；带 `SQLITE_IOCAP_POWERSAFE_OVERWRITE` 则 `padToSectorBoundary` 置 0。失败时调 `walIndexClose(pRet, 0)`、关闭 `pWalFd` 并释放 `pRet`，`*ppWal` 保持未修改。

函数开头还有一整块 `assert`，逐条钉住所有会改变 `-shm` 磁盘格式的常量：`sizeof(WalIndexHdr)` 为 48、`sizeof(WalCkptInfo)` 为 40、`WALINDEX_LOCK_OFFSET` 为 120、`WALINDEX_HDR_SIZE` 为 136、`HASHTABLE_NPAGE` 为 4096、`HASHTABLE_NPAGE_ONE` 为 4062、`HASHTABLE_NSLOT` 为 8192、`HASHTABLE_HASH_1` 为 383、`WALINDEX_PGSZ` 为 32768、`SQLITE_SHM_NLOCK` 为 8、`WAL_NREADER` 为 5、`WAL_FRAME_HDRSIZE` 为 24、`WAL_HDRSIZE` 为 32，以及 8 个锁字节的绝对偏移 `WALINDEX_LOCK_OFFSET + WAL_WRITE_LOCK` 为 120、+`WAL_CKPT_LOCK` 为 121、+`WAL_RECOVER_LOCK` 为 122、+`WAL_READ_LOCK(0..4)` 为 123..127。

### 索引的映射：`walIndexPage` 与两条来源

索引页的实际取用走 `walIndexPage`，它先看缓存：`pWal->nWiData<=iPage || (*ppPage = pWal->apWiData[iPage])==0` 成立时才落到 `walIndexPageRealloc`。

`walIndexPageRealloc` 处理两件事。其一是按需扩容指针数组 `pWal->apWiData`：用 `sqlite3Realloc` 重分配 `sizeof(u32*)*(1+(i64)iPage)` 字节，失败则把 `*ppPage` 置 0 并返回 `SQLITE_NOMEM_BKPT`；成功后把新增区间清零并更新 `pWal->nWiData = iPage+1`。其二是按模式取页：处于 `WAL_HEAPMEMORY_MODE` 时用 `sqlite3MallocZero(WALINDEX_PGSZ)` 在堆上分配，分配失败返回 `SQLITE_NOMEM_BKPT`；否则调用 `sqlite3OsShmMap(pWal->pDbFd, iPage, WALINDEX_PGSZ, pWal->writeLock, ...)` 让 VFS 做共享内存映射。

映射失败时还有一条降级分支值得注意：若返回码低 8 位是 `SQLITE_READONLY`，则置 `pWal->readOnly |= WAL_SHM_RDONLY`；若恰好等于 `SQLITE_READONLY`（不是更具体的错误），则把错误码改写成 `SQLITE_OK`——也就是把「共享内存只读」当作可继续的状态而非错误。

`walIndexHdr` 返回首块首地址（`(volatile WalIndexHdr*)pWal->apWiData[0]`），`walCkptInfo` 返回首块内偏移 `sizeof(WalIndexHdr)/2` 处的 `WalCkptInfo`，也就是两份头之后的那份检查点信息。

### 读事务：`sqlite3WalBeginReadTransaction` 与快照

`sqlite3WalBeginReadTransaction` 是给 Pager 层用的公开入口，它本身只做异常包装：把真正的逻辑委托给 `walBeginReadTransaction`，并用 `SEH_TRY` / `SEH_EXCEPT` 兜住访问 mmap 文件时抛出的结构化异常，异常路径上由 `walHandleException` 处理。

`walBeginReadTransaction` 反复调用 `walTryBeginRead`，直到返回值不再是 `WAL_RETRY`（`WAL_RETRY` 定义为 -1）。`walTryBeginRead` 里的重试节奏有明确数字：前 5 次重试不睡眠；从第 6 次起开始调 `sqlite3OsSleep`，第一次延迟 1 微秒；第 10 次及以后延迟按 `(cnt-9)*(cnt-9)*39` 微秒递增。源码注释写明：第 100 次（也是最后一次）重试延迟 323 毫秒，总延迟不到 10 秒。超过 `WAL_RETRY_PROTOCOL_LIMIT`（100）时返回 `SQLITE_PROTOCOL`。

`walTryBeginRead` 在 `!useWal` 时先调 `walIndexReadHdr(pWal, pChanged)` 读取索引头。若返回 `SQLITE_BUSY`，函数会区分情形：`pWal->apWiData[0]==0` 时改判为 `WAL_RETRY`（VFS 的 `xShmMap` 返回忙被视为瞬态）；否则尝试取 `WAL_RECOVER_LOCK` 的共享锁——能取到说明别处正在恢复，同样改判 `WAL_RETRY`；取不到则返回 `SQLITE_BUSY_RECOVERY`。

`walIndexReadHdr` 的降级链条是本页最完整的分支：先用 `walIndexPage(pWal, 0, &page0)` 映射首块；若这一步返回 `SQLITE_READONLY_CANTINIT`（共享内存可打开但不可写，且本线程无法确认存在另一个可写连接在维护它），则置 `pWal->bShmUnreliable = 1`、`pWal->exclusiveMode = WAL_HEAPMEMORY_MODE`、`*pChanged = 1`——即退化为私有堆内存索引。其它非 OK 返回直接作为错误上抛。

随后 `walIndexTryHdr` 尝试读两份头部拷贝并验校验和。首次失败时，源码注释给出的两种成因是「头部损坏」或「与写者竞争」：在 `bShmUnreliable==0 && (readOnly & WAL_SHM_RDONLY)` 时取 `WAL_WRITE_LOCK` 的共享锁重试一次；仍失败则返回 `SQLITE_READONLY_RECOVERY`。否则（可写情形）取 `WAL_WRITE_LOCK` 排他锁重试；若拿到锁时原先没持写锁，把 `pWal->writeLock` 置为 2（让 `walIndexPage` 表现得像持锁一样、并在 SEH 异常时解锁）；重试仍失败说明头部确实损坏，于是先 `walDisableBlocking(pWal)` 再调 `walIndexRecover(pWal)` 重建索引，并置 `*pChanged = 1`。

头读成功后还要校验版本号：`pWal->hdr.iVersion != WALINDEX_MAX_VERSION` 时返回 `SQLITE_CANTOPEN_BKPT`。`WALINDEX_MAX_VERSION` 为 3007000，与 WAL 文件格式版本 `WAL_MAX_VERSION` 同值。

`walTryBeginRead` 后续按 `pInfo->nBackfill` 与 `pWal->hdr.mxFrame` 比较判断「WAL 是否已被完全回填」：相等时取 `WAL_READ_LOCK(0)` 的共享锁并重新比对头部，若头部已变则不能继续（读者持 `READ_LOCK(0)` 意味着完全忽略 WAL 文件）。

### 关闭：`sqlite3PagerCloseWal` 与 `sqlite3WalClose`

从 WAL 模式退回回滚日志模式走 `sqlite3PagerCloseWal`。它先做一件容易被忽略的事：如果 `pPager->pWal` 为空但 `-wal` 文件确实存在（`sqlite3OsAccess` 的 `SQLITE_ACCESS_EXISTS` 判定为真），就先取 `SHARED_LOCK` 再调 `pagerOpenWal(pPager)` 把日志打开——必须这样才能在切模式前把残留的 WAL 检查点回主库。

随后取 `pagerExclusiveLock(pPager)`，成功则调 `sqlite3WalClose(pPager->pWal, db, pPager->walSyncFlags, pPager->pageSize, (u8*)pPager->pTmpSpace)`，并把 `pPager->pWal` 置 0、调 `pagerFixMaplimit(pPager)`。若关闭失败且 `pPager->exclusiveMode` 为假，则 `pagerUnlockDb(pPager, SHARED_LOCK)` 降级回共享锁。

`sqlite3WalClose` 的清理逻辑依赖「能否拿到数据库文件的 EXCLUSIVE 锁」：只有 `zBuf!=0` 且 `sqlite3OsLock(pWal->pDbFd, SQLITE_LOCK_EXCLUSIVE)` 成功时才进入删除流程——此时置 `pWal->exclusiveMode = WAL_EXCLUSIVE_MODE`（原为 `WAL_NORMAL_MODE` 时），调 `sqlite3WalCheckpoint(pWal, db, SQLITE_CHECKPOINT_PASSIVE, 0, 0, sync_flags, nBuf, zBuf, 0, 0)`。检查点成功后再读 `SQLITE_FCNTL_PERSIST_WAL` 提示：值不等于 1 时置 `isDelete = 1`（后续删 `-wal`）；等于 1 且 `pWal->mxWalSize>=0` 时改走 `walLimitSize(pWal, 0)` 把 WAL 截断到 0 字节。

无论是否删除，最后都调 `walIndexClose(pWal, isDelete)`、关闭 `pWalFd`；`isDelete` 为真时额外 `sqlite3OsDelete(pWal->pVfs, pWal->zWalName, 0)` 删掉 WAL 文件。释放 `pWal->apWiData` 与 `pWal` 本身。

`walIndexClose` 在 `pWal->exclusiveMode==WAL_HEAPMEMORY_MODE` 或 `pWal->bShmUnreliable` 时逐页 `sqlite3_free` 堆内存块；`pWal->exclusiveMode != WAL_HEAPMEMORY_MODE` 时调 `sqlite3OsShmUnmap(pWal->pDbFd, isDelete)` 解除共享内存映射并按标志决定是否删除 `-shm` 文件。

## 关键取舍

- **共享内存还是堆内存（源码事实）**：`sqlite3WalOpen` 用 `bNoShm` 一个布尔参数决定 `exclusiveMode` 取 `WAL_HEAPMEMORY_MODE` 还是 `WAL_NORMAL_MODE`。堆内存路径省掉了 `-shm` 文件和跨进程协调，代价是同一进程内必须独占数据库——官方文档在「Implementation Of Shared-Memory For The WAL-Index」一节明确说明：当 `locking_mode=EXCLUSIVE` 时 `-shm` 被省略，用堆内存替代 mmap 的 shm 文件。
- **能力检查放在 Pager 层而非 WAL 层（源码事实）**：`sqlite3PagerWalSupported` 判定的三个条件（`noLock` 为假、`exclusiveMode` 为真、或 `iVersion>=2 && xShmMap` 存在）决定了 WAL 能否启用。VFS 缺 `xShmMap` 时，`sqlite3PagerOpenWal` 返回 `SQLITE_CANTOPEN`，数据库停留在原日志模式——官方文档「Activating And Configuring WAL Mode」一节说明转换失败时 journal_mode 保持原值。
- **`SQLITE_READONLY` 被改写成 `SQLITE_OK`（源码事实）**：`walIndexPageRealloc` 中 `sqlite3OsShmMap` 返回 `SQLITE_READONLY` 时把 `pWal->readOnly |= WAL_SHM_RDONLY` 并令 `rc = SQLITE_OK`。这是把「共享内存只读」当作合法的降级状态而非失败，代价是要靠 `bShmUnreliable` 这条独立标记继续区分「只读但可信」与「只读且不可信」。
- **共享内存不可写时退化为私有索引（源码事实）**：`walIndexReadHdr` 收到 `SQLITE_READONLY_CANTINIT` 时，把 `exclusiveMode` 改为 `WAL_HEAPMEMORY_MODE` 并置 `bShmUnreliable = 1`。此路径下 `walTryBeginRead` 不再调 `walIndexReadHdr`，改走 `walBeginShmUnreliable`。代价是这种连接看不到别的连接刚写入的内容，官方文档「Read-Only Databases」一节说明只读媒体上的 WAL 库需要 `-shm`/`-wal` 已存在、目录可写、或使用 `immutable` 查询参数。
- **索引头双拷贝 + 校验和（源码事实）**：`walIndexTryHdr` 读两份 `WalIndexHdr` 拷贝并比对，同时验校验和；源码注释（tag-20200519-1）说明读顺序是「先读 [0] 再读 [1]，写则相反」，并用内存屏障阻止编译器与硬件重排。多写一份头换来的是无锁读的一致性检测。
- **切模式的排他锁代价（源码事实）**：`sqlite3PagerCloseWal` 必须先拿 EXCLUSIVE 锁才能关 WAL，否则返回 `SQLITE_BUSY` 且不关闭日志连接。这与官方文档「WAL Locks」一节一致：`SQLITE_LOCK_EXCLUSIVE` 阻止其他连接获取共享锁，从而防止在别的连接脚下删掉 WAL 文件；代价是切模式时其它连接必须全部断开。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/wal.c` | `sqlite3WalOpen` | 分配 `Wal` 对象、打开 `-wal` 文件、按 `bNoShm` 选择 `WAL_HEAPMEMORY_MODE` 或 `WAL_NORMAL_MODE`、按设备能力调整 `syncHeader` 与 `padToSectorBoundary`；开头以 `assert` 钉住全部 wal-index 格式常量 |
| `src/wal.c` | `sqlite3WalClose` | 取数据库 EXCLUSIVE 锁后跑一次 `SQLITE_CHECKPOINT_PASSIVE` 检查点，按 `SQLITE_FCNTL_PERSIST_WAL` 决定删除 `-wal` 还是截断到 0 字节，再经 `walIndexClose` 解除映射并释放 `Wal` |
| `src/wal.c` | `sqlite3WalBeginReadTransaction` | 读事务入口，用 `SEH_TRY`/`SEH_EXCEPT` 包装 `walBeginReadTransaction`，异常时交给 `walHandleException` |
| `src/pager.c` | `sqlite3PagerOpenWal` | Pager 层开启 WAL：排除临时库与已打开情形，经 `sqlite3PagerWalSupported` 判能力（失败返回 `SQLITE_CANTOPEN`），关掉 `jfd` 后调 `pagerOpenWal`，成功则置 `PAGER_JOURNALMODE_WAL` 与 `PAGER_OPEN` |
| `src/pager.c` | `sqlite3PagerCloseWal` | 退出 WAL 模式：必要时先 `pagerOpenWal` 打开残留 `-wal` 以便检查点，取 EXCLUSIVE 锁后调 `sqlite3WalClose`，失败且非独占模式时 `pagerUnlockDb` 降级回共享锁 |

## 与主核 / AI 的关系

暂无直接对应。主核 `engine/db/` 自带 `wal/` 层且分级规则规定 L1 的 `wal/` 只依赖 `common/`，与 SQLite 的 `wal.c` 无共享代码路径。

**架构推论：** SQLite 这套设计的可借鉴之处是「模式切换与能力探测下沉到 Pager 与 VFS 边界」——`sqlite3PagerWalSupported` 把「VFS 是否提供 `xShmMap`」这一唯一硬约束收敛成一处判定，其余代码不必再关心 VFS 差异；而 `walIndexPageRealloc` 里把 `SQLITE_READONLY` 改写成 `SQLITE_OK`、以及 `walIndexReadHdr` 中 `SQLITE_READONLY_CANTINIT` 退化到堆内存索引，代表了「共享内存不可用时降级而非失败」这一类容错策略的分级。但**架构推论：** 主核的 WAL 是否存在等价机制，无法从本页源码推断——本页读的是 SQLite 的 `src/wal.c` 与 `src/pager.c`，主核的 `wal/` 目录不在本页 refs 范围内，任何对应关系都需要另行取证。

## 参考

- [SQLite 官方文档：Write-Ahead Logging](https://sqlite.org/wal.html) —— 说明 WAL 模式的启用方式、共享内存的用途与 `locking_mode=EXCLUSIVE` 下省略 `-shm` 的行为，以及只读库的限制。
- [SQLite 官方文档：WAL-mode File Format](https://sqlite.org/walformat.html) —— 说明 wal-index 的 136 字节头部分区、8 个锁字节的偏移，以及 `WAL_READ_LOCK(N)` 与 read-mark 的对应关系。
- [SQLite 官方源码：src/wal.c](https://github.com/sqlite/sqlite/blob/master/src/wal.c) —— 支撑 `sqlite3WalOpen` / `sqlite3WalClose` / `sqlite3WalBeginReadTransaction` 的实现事实与常量取值。
- [SQLite 官方源码：src/pager.c](https://github.com/sqlite/sqlite/blob/master/src/pager.c) —— 支撑 `sqlite3PagerOpenWal` / `sqlite3PagerCloseWal` 的能力检查、模式切换与降级路径。
