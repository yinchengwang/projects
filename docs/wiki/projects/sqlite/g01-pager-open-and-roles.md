---
project: sqlite
feature: pager-open-and-roles
page_type: feature
schema_version: 2
refs:
  - path: src/pager.c
    symbols: [sqlite3PagerOpen, sqlite3PagerGetJournalMode, sqlite3PagerSetJournalMode, sqlite3PagerOkToChangeJournalMode]
---

# 分页器与回滚模式切换

<figure class="wiki-viz" data-viz="sqlite-g01-pager-open-and-roles" data-kind="flow-chart" data-title="SQLite 分页器：打开时定角色，切换时改标志位"></figure>

## 一句话职责

分页器打开时把一个数据库文件（或一个内存/临时库）包装成 `Pager` 对象并一次性分配其附属内存，同时决定这个 pager 初始处于哪种 journal 模式；此后 `sqlite3PagerSetJournalMode` 负责在回滚模式之间切换，`sqlite3PagerGetJournalMode` 负责读取当前模式，`sqlite3PagerOkToChangeJournalMode` 负责判定当前状态是否允许切换。

## 先讲个场景

B-tree 每打开一个数据库文件就调用一次 sqlite3PagerOpen：主库、attach 进来的附加库、临时库各有一个 Pager。打开时 Pager 一次分配好自己、页缓存对象、文件句柄与全部文件名的内存；同时也决定这个库的 journal 模式 —— 回滚日志、内存日志、关日志还是 WAL。

场景一：应用执行 PRAGMA journal_mode=WAL。OP_JournalMode 先把模式字符串翻译成整数常量（WAL 是 5），问门禁「现在能不能改」，能改才写进 pPager->journalMode。场景二：应用执行 PRAGMA journal_mode=DELETE 想关掉 WAL —— 门禁放行后，SetJournalMode 会走「删旧日志」分支，真正的 WAL 关闭由上层调 sqlite3PagerCloseWal 完成。

场景三：内存库。一条 URI 带 mode=memory 的连接打开后，journal 模式是 PAGER_JOURNALMODE_MEMORY（4），它只允许 OFF 与 MEMORY 两种值 —— SetJournalMode 会把其它请求改回旧值。

这一页讲三件事：内存块怎么切（机制）、打开与切换两段流程（实现）、以及模式门禁与位运算分组（取舍）。

### 分页器是谁的邻居

Pager 夹在两样东西中间：上面是 B-tree（它用 Pager 拿页、标记脏页、提交事务），下面是 VFS（文件读写、加锁、删除）。Pager 自己不装页内容 —— 页缓存是单独的 PCache 对象。它装的是元数据：文件句柄、日志句柄、日志模式、页大小、锁状态。这解释了为什么 Pager 的成员有二十多个但每个都不大：它们大多是标志与句柄。

### 为什么「角色」要在打开时定

一个 pager 一旦打开，它是主库、附加库还是临时库就定了 —— 主库与附加库共享一套事务协议，临时库不走日志，内存库永不落盘。把这些「角色」在打开时定死，后面的事务代码就不必每一步都回头看「这个库是什么」；唯一会变的只是 journal 模式这一个字节，而它的变化要经过专门的入口与门禁。

## 数据结构长什么样

相关结构、常量与标志：

- **Pager 结构**：journalMode（u8）、eState（PAGER_OPEN 0 到 PAGER_ERROR 6）、eLock（EXCLUSIVE_LOCK、RESERVED_LOCK、SHARED_LOCK 等）、journalOff（日志写入偏移）、fd 与 jfd（主文件与日志句柄）、pPCache、zFilename / zJournal / zWal 等。
- **journal 模式整数**：PAGER_JOURNALMODE_DELETE(0)、PERSIST(1)、OFF(2)、TRUNCATE(3)、MEMORY(4)、WAL(5)，QUERY(-1) 只查询。
- **PAGER 标志**：PAGER_OMIT_JOURNAL(0x0001)、PAGER_MEMORY(0x0002)、PAGER_CACHESPILL 等。
- **页大小常量**：SQLITE_DEFAULT_PAGE_SIZE = 4096，SQLITE_MAX_DEFAULT_PAGE_SIZE = 8192；页大小不小于扇区大小，临时文件扇区大小固定 512。
- **状态序列**：PAGER_OPEN(0)、PAGER_READER(1)、PAGER_WRITER_LOCKED(2)、PAGER_WRITER_CACHEMOD(3)、…、PAGER_ERROR(6)。eState 达到 PAGER_WRITER_CACHEMOD 就说明数据库已被修改过。
- **一块分配里的成员**：Pager、PCache、主文件对象、两个 journal 文件对象（主日志 + 子日志）、回指指针、4 字节前缀、文件名区、journal 名区、WAL 名区、3 字节收尾。

### 文件句柄与文件名在内存里的位置

整块内存里三个句柄依次是主文件、主日志（jfd）、子日志（sjfd），每个的大小是 VFS 的 szOsFile 或 sqlite3JournalSize 的较大者。文件名区之后是 4 字节的数据库前缀与 3 字节的结尾符 —— 这些是给 URI 与 8.3 文件名用的。固定的切分顺序让文件名指针可以直接算出来，不用额外的数组。

### 两个日志句柄与 journalFileSize

Pager 需要两个日志文件对象：主日志（写页的旧内容）与子日志（写日志自身溢出时的备份，两个文件一层套一层）。sqlite3JournalSize(pVfs) 返回 MAX(pVfs->szOsFile, sizeof(MemJournal)) —— 内存日志实现比文件对象大，所以按两者较大者分配，并用 ROUND8 对齐。

### eState 与 eLock 的关系

eState 描述事务阶段：PAGER_OPEN（什么都没做）、PAGER_READER（拿了读锁）、PAGER_WRITER_LOCKED（拿了写锁）、PAGER_WRITER_CACHEMOD（缓存被改过）、PAGER_ERROR（出错）。eLock 描述文件层持有的锁级别：SHARED、RESERVED、PENDING、EXCLUSIVE。eState 由事务推进，eLock 由 pagerLockDb/pagerUnlockDb 改 —— 两个状态字一起决定「这个库能不能关闭、能不能改模式、能不能写」。

### journalOff 与 mxPgno

journalOff 是当前日志写入位置，0 表示还没写过任何内容；门禁的第二条判断 journalOff>0 表示日志里已有内容，这时切模式不安全。mxPgno 是数据库允许的最大页号（初始 SQLITE_MAX_PAGE_COUNT = 0xfffffffe），由 B-tree 在修改时写入文件头。journalSizeLimit 限制日志文件大小，默认 -1 表示不限制。

### 页大小是怎么定下来的

默认 4096（SQLITE_DEFAULT_PAGE_SIZE）。可写库先调 setSectorSize 取设备扇区大小；若默认页大小比扇区小，就提到扇区大小，但不超过 SQLITE_MAX_DEFAULT_PAGE_SIZE（8192）。定义了 SQLITE_ENABLE_ATOMIC_WRITE 时，还会从默认值起按 2 的幂上探到 8192，检查设备是否支持对应档位的原子写位。这一段说明「页大小」是设备能力与默认值的折中，不是写死的常量。

### 完整名字的内存区

nPathname 是路径长度，zPathname 是分配出来给完整路径的缓冲区（2*(mxPathname+1) 字节）。之后单独留出 zJournal 与 zWal 两段：前者长 nPathname+8+1（-journal），后者 nPathname+4+1（-wal）。因为文件名的拼装只是拿原路径结尾换后缀，所以 zFilename、zJournal、zWal 三个指针共享同一个字符串的尾部，省掉了重复拷贝。

### 读写模式相关的几个布尔

memVfs 标记底层文件对象是不是内存 VFS；readOnly 标记库是不是只读（来自 VFS 回传的 flags）；tempFile 标记临时文件分支（同时也是内存库的分支）；exclusiveMode 标记独占锁模式；changeCountDone 标记文件头的 change counter 是否已更新；memDb 标记内存库。这些布尔在关闭时要一起参与判定，比如 readOnly 与 WAL 的关系。

## 一次操作里数据怎么变

**一次 sqlite3PagerOpen**：① journalFileSize = ROUND8(sqlite3JournalSize(pVfs))；② 处理 PAGER_MEMORY（memDb=1，有文件名则复制到 zPathname）；③ sqlite3OsFullPathname 求全路径，路径放不下 -journal 后缀就 SQLITE_CANTOPEN；④ sqlite3MallocZero 整块内存并按固定顺序切出各部件；⑤ 拼 journal 与 WAL 文件名；⑥ sqlite3OsOpen 打开主文件，按回传 flags 定 memVfs 与 readOnly；⑦ 选默认页大小（4096，受扇区大小与原子写能力影响）；⑧ 若不可写或带 IMMUTABLE 特性，跳临时文件分支（noLock=1、eLock=EXCLUSIVE）；⑨ sqlite3PagerSetPagesize 与 sqlite3PcacheOpen；⑩ 填 useJournal、mxPgno 等字段，最后定 journalMode。

**一次 PRAGMA journal_mode 切换**：OP_JournalMode 调 sqlite3PagerGetJournalMode 拿旧值；用 sqlite3PagerOkToChangeJournalMode 判断是否允许（不允许就退回旧值）；对临时文件或 WAL 不支持的情况拒绝切换；进出的两方向调 sqlite3PagerCloseWal 与 sqlite3BtreeSetVersion；最后 sqlite3PagerSetJournalMode 落地并返回。

### 一次页大小与页缓存的初始化

sqlite3PagerSetPagesize(pPager, &szPageDflt, -1) 真正设定页大小并分配每页额外空间；紧接着 sqlite3PcacheOpen(szPageDflt, nExtra, !memDb, !memDb ? pagerStress : 0, pPager, pPager->pPCache)。其中 pagerStress 是页缓存需要回收脏页时的回调 —— 这直接把 G 系列的页缓存与分页器连起来：pcache 满了要让 pager 写回一页，写回时 pager 才去调文件层。

### 一次 SetJournalMode 的失败与回退

SetJournalMode 记下 eOld 后按顺序处理：内存库降级（非 MEMORY/OFF 改回 eOld）、eMode==eOld 直接返回、写 journalMode、处理删旧日志、若是 OFF/MEMORY 关闭 jfd、返回 pPager->journalMode。上层 OP_JournalMode 在 rc 非零时把 eNew 置回 eOld —— 两层都做了「失败就回退」的处理，因为结果字符串要反映实际模式而不是请求模式。

### 一次进 WAL 的额外动作

OP_JournalMode 认为要从非 WAL 进 WAL 时，先确认 pPager->tempFile==0 且 sqlite3PagerWalSupported 为真，然后调 sqlite3PagerOpenWal 打开日志并建立 Wal 对象、调 sqlite3BtreeSetVersion 把文件格式改成 WAL 版并作废缓存。从 WAL 出去时则调 sqlite3PagerCloseWal 做检查点与清理。也就是说：真正的 WAL 合入与退出不在 Pager 的这一层，Pager 只负责模式的标志位。

### 一次临时文件的打开

临时文件分支的入口是源码标签 act_like_temp_file：把 tempFile 置 1，eState 设成 PAGER_READER，eLock 设成 EXCLUSIVE（假装已持锁），noLock 置 1 表示不加锁，再按 vfsFlags 决定 readOnly。真正的文件打开（sqlite3OsOpen）延迟到第一次写，因为临时库很可能只被读一次就删掉。内存库走的是同一条分支 —— 只是永远不落盘。

### 一次同步级别与标志的设置

打开末尾调用 sqlite3PagerSetFlags(pPager, (SQLITE_DEFAULT_SYNCHRONOUS+1)|PAGER_CACHESPILL)。SQLITE_DEFAULT_SYNCHRONOUS 默认是 2（NORMAL）；内部的 PAGER_SYNCHRONOUS_* 是一基编号，所以 +1 之后对应 FULL 级别。PAGER_CACHESPILL 打开，允许在缓存满时回写一页。之后 journalSizeLimit 设为 SQLITE_DEFAULT_JOURNAL_SIZE_LIMIT（-1，不限制），最后才定 journalMode。

## 边界与常见误解

- **以为模式切换失败会报错**：SetJournalMode 大多走「改回旧模式再返回」的路子（内存库降级、PRAGMA 层限制），PRAGMA 的语义是尽力切换并返回结果。
- **以为删日志是必须成功的**：删旧日志只是优化（源码注释原文），拿不到 RESERVED 锁就不删，不报错。
- **以为 eState 只是内部计数**：门禁 sqlite3PagerOkToChangeJournalMode 用 eState>=PAGER_WRITER_CACHEMOD 与 journalOff>0 两条判定，第二条被 NEVER() 包着 —— 理论上不该发生，但损坏的库会触发。
- **以为临时文件会有 WAL**：断言 pPager->tempFile==0 || eMode!=PAGER_JOURNALMODE_WAL，临时文件不能进 WAL。
- **以为 journal 模式是任意值**：setJournalMode 断言入参只能是六个模式常量之一。
- **以为内存库什么模式都能用**：内存库只接受 MEMORY 与 OFF，其它值一律改回旧模式。
- **以为文件名区大小是随手估的**：journal 名预留 nPathname+8+1、WAL 名预留 nPathname+4+1，路径长度直接决定内存开销。
- **以为打开过程中失败能部分保留**：任何一步非 OK 就关 fd、释放出错的缓冲区并 sqlite3_free(pPager) 后返回错误码。

### 内存库与只读库的不同对待

内存库（memDb）—— 包括 VFS 回传 SQLITE_OPEN_MEMORY 的情况 —— 只能保持 MEMORY 或 OFF 两种模式；只读库（readOnly 取自文件打开 flags）不能进 WAL，因为它需要写 -wal 文件。immutable 查询参数或设备特性带 SQLITE_IOCAP_IMMUTABLE 时，库被强制只读并走临时文件分支：不加锁、不写日志。

## 机制是什么

Pager 是 B-tree 与操作系统文件之间的中间层。每打开一个数据库文件（主库、附加库、临时库），B-tree 就通过 `sqlite3BtreeOpen` 调用一次 `sqlite3PagerOpen`，得到一个独立的 `Pager` 实例。Pager 自己不存储页内容——页缓存由 PCache 对象承担——它持有的是文件句柄、journal 文件句柄、journal 模式标志、页大小、锁状态等元数据。

「角色」指的是一个 pager 在事务持久性协议里的归属。SQLite 的 journal 模式用一组整型常量编码，定义在 `src/pager.h`：`PAGER_JOURNALMODE_DELETE` 为 0、`PAGER_JOURNALMODE_PERSIST` 为 1、`PAGER_JOURNALMODE_OFF` 为 2、`PAGER_JOURNALMODE_TRUNCATE` 为 3、`PAGER_JOURNALMODE_MEMORY` 为 4、`PAGER_JOURNALMODE_WAL` 为 5；另有 `PAGER_JOURNALMODE_QUERY` 为 -1 表示只查询不修改。这些数值通过 `PRAGMA journal_mode` 对外暴露，因此不能改动，否则会破坏兼容性。

角色的分配发生在打开阶段，而不是切换阶段。`sqlite3PagerOpen` 根据传入的 `flags` 与文件属性决定初始模式：若 `flags` 带 `PAGER_OMIT_JOURNAL`（`src/pager.h` 中定义为 `0x0001`），初始模式直接设为 `PAGER_JOURNALMODE_OFF`；否则若该 pager 是内存库（`PAGER_MEMORY`，`0x0002`）或底层 VFS 打开时返回了 `SQLITE_OPEN_MEMORY` 标志，则设为 `PAGER_JOURNALMODE_MEMORY`；其余情形保持 `sqlite3MallocZero` 分配后的零值，也就是 `PAGER_JOURNALMODE_DELETE`。

切换模式则由 `sqlite3PagerSetJournalMode` 完成。它接收一个新的模式常量并在允许时写入 `pPager->journalMode`，返回切换后的实际模式（可能与请求不同）。`sqlite3PagerGetJournalMode` 只是 `return (int)pPager->journalMode;`，不做任何加工。`sqlite3PagerOkToChangeJournalMode` 是一个准入门禁：当 `pPager->eState` 达到或超过 `PAGER_WRITER_CACHEMOD` 时返回 0，表示数据库已被修改过、不允许再改模式。

这层只管模式标志的读写与门禁。实际写 journal、回放回滚、提交两阶段都另有归属；WAL 也不在这层。

## 怎么实现的

### 打开：`sqlite3PagerOpen`

`sqlite3PagerOpen` 的第一个参数是 VFS，第二个是输出 `Pager*`，第三个是数据库文件名，第四个参数 `nExtra` 是每页额外分配的字节数，第五个 `flags` 是 `PAGER_*` 标志位组合，第六个 `vfsFlags` 透传给 VFS 的 `xOpen`，第七个是页重初始化回调 `xReinit`。

打开流程按顺序是：

1. **计算 journal 文件句柄大小**：`journalFileSize = ROUND8(sqlite3JournalSize(pVfs));`。`sqlite3JournalSize`（`src/memjournal.c`）返回 `MAX(pVfs->szOsFile, (int)sizeof(MemJournal))`。注释明确说明每个 pager 需要两个 journal 文件句柄——主日志与子日志（sub-journal）。

2. **处理内存库标志**：若 `flags` 含 `PAGER_MEMORY`，置 `memDb=1`；若同时给了非空文件名，则把文件名复制到 `zPathname` 并把 `zFilename` 置 0，使后面走「临时文件」分支。

3. **求全路径**：若 `zFilename` 非空，分配 `2*(pVfs->mxPathname+1)` 字节并调用 `sqlite3OsFullPathname`。若返回 `SQLITE_OK_SYMLINK` 且 `vfsFlags` 含 `SQLITE_OPEN_NOFOLLOW`，改判为 `SQLITE_CANTOPEN_SYMLINK`。随后有一个关键长度检查：`if( rc==SQLITE_OK && nPathname+8>pVfs->mxPathname ) rc = SQLITE_CANTOPEN_BKPT;`——因为回滚日志路径是数据库路径加 8 字节后缀（`-journal`），路径放不下就连日志都开不了。

4. **一次性分配整块内存**：`sqlite3MallocZero` 申请一块连续内存，内部按固定顺序切分出 `Pager` 结构、`PCache` 对象、主库文件句柄（`pVfs->szOsFile` 字节）、两个 journal 文件句柄（各 `journalFileSize` 字节）、一个指回 `Pager*` 的指针、4 字节数据库前缀、数据库文件名、URI 查询参数、journal 文件名（`nPathname+8+1`）、WAL 文件名（`nPathname+4+1`，受 `SQLITE_OMIT_WAL` 条件编译保护）以及 3 字节终止符。源码注释明确说明这个顺序与分隔符格式不能改，因为有第三方软件依赖「从 WAL 文件名反查数据库文件名」这种写法。

5. **拼装 journal 与 WAL 文件名**：journal 名 = 数据库路径 + 字面量 `-journal`；WAL 名 = 数据库路径 + 字面量 `-wal`。两者都受 `SQLITE_ENABLE_8_3_NAMES` 条件编译下的 `sqlite3FileSuffix3` 影响。

6. **打开主库文件**：`sqlite3OsOpen(pVfs, pPager->zFilename, pPager->fd, vfsFlags, &fout)`。`fout` 回传 VFS 实际打开的模式，据此判定 `pPager->memVfs`（`fout&SQLITE_OPEN_MEMORY`）与 `readOnly`（`fout&SQLITE_OPEN_READONLY`）。如果 URI 参数 `immutable` 为真，强制只读并跳过下面一段，直接跳到 `act_like_temp_file` 标签。

7. **选默认页大小**：初始值 `szPageDflt = SQLITE_DEFAULT_PAGE_SIZE`（`src/sqliteLimit.h` 中默认定义为 4096）。若可写，先调 `setSectorSize(pPager)` 取扇区大小；若 `szPageDflt` 小于 `pPager->sectorSize`，则取扇区大小，但扇区大小超过 `SQLITE_MAX_DEFAULT_PAGE_SIZE`（默认 8192）时改用 `SQLITE_MAX_DEFAULT_PAGE_SIZE`。定义了 `SQLITE_ENABLE_ATOMIC_WRITE` 时，还会从 `szPageDflt` 起按 2 的幂逐级上探到 `SQLITE_MAX_DEFAULT_PAGE_SIZE`，检查设备特性里是否带 `SQLITE_IOCAP_ATOMIC` 或对应的原子写能力位（`ii>>8`），命中就把 `szPageDflt` 提升到该档。这里还读取 `sqlite3OsDeviceCharacteristics` 的 `SQLITE_IOCAP_IMMUTABLE` 位，命中则改为只读并跳到 `act_like_temp_file`。

8. **临时文件/内存库分支**（`act_like_temp_file` 标签）：`tempFile=1`，`pPager->eState=PAGER_READER`、`pPager->eLock=EXCLUSIVE_LOCK`（假装已持锁），`pPager->noLock=1`（不加锁），`readOnly` 取自 `vfsFlags&SQLITE_OPEN_READONLY`。注释说明临时文件的文件要到第一次 `OsWrite()` 才真正打开，且内存库走的是同一个分支——内存库就是一个永不落盘、用内存回滚日志的临时文件。

9. **设页大小与开 PCache**：调用 `sqlite3PagerSetPagesize(pPager, &szPageDflt, -1)`（该函数为每页额外分配 `pageSize+8` 字节，末尾 8 字节清零，用途见其源码注释「8 bytes of zeroed overrun space is sufficient so that the b-tree cell header parser will never run off the end of the allocation」），再调 `sqlite3PcacheOpen(szPageDflt, nExtra, !memDb, !memDb?pagerStress:0, (void *)pPager, pPager->pPCache)`。`nExtra` 先经 `ROUND8` 取整并有断言 `nExtra>=8 && nExtra<1000`。

10. **出错回滚**：任何一步返回非 `SQLITE_OK`，则 `sqlite3OsClose(pPager->fd)`、`sqlite3PageFree(pPager->pTmpSpace)`、`sqlite3_free(pPager)` 后直接返回错误码。

11. **填写角色相关字段**：`pPager->useJournal = useJournal`（`useJournal` 由 `flags & PAGER_OMIT_JOURNAL` 决定）；`pPager->mxPgno = SQLITE_MAX_PAGE_COUNT`（`src/sqliteLimit.h` 中为 `0xfffffffe`）；`pPager->tempFile`、`pPager->exclusiveMode`、`pPager->changeCountDone`、`pPager->memDb`、`pPager->readOnly` 依次赋值；`sqlite3PagerSetFlags(pPager, (SQLITE_DEFAULT_SYNCHRONOUS+1)|PAGER_CACHESPILL)` 设置同步级别（`SQLITE_DEFAULT_SYNCHRONOUS` 在 `src/sqliteInt.h` 中默认定义为 2，内部 `PAGER_SYNCHRONOUS_*` 是一基编号，所以这里要 +1 对应 FULL）；`pPager->journalSizeLimit = SQLITE_DEFAULT_JOURNAL_SIZE_LIMIT`（`src/pager.h` 中默认定义为 -1，即不限制）；最后才按角色定 journal 模式——`!useJournal` → `PAGER_JOURNALMODE_OFF`，`memDb || memJM` → `PAGER_JOURNALMODE_MEMORY`，其余保持 DELETE。

### 读取：`sqlite3PagerGetJournalMode`

函数体只有一行 `return (int)pPager->journalMode;`，不做状态校验也不做转换。

### 设置：`sqlite3PagerSetJournalMode`

函数体逻辑：

1. 先用 `eOld = pPager->journalMode` 记住旧模式，并对入参做完整断言（只接受六个模式常量之一）。
2. 断言 `pPager->tempFile==0 || eMode!=PAGER_JOURNALMODE_WAL`，注释说明「This routine is only called from the OP_JournalMode opcode, and the logic there will never allow a temporary file to be changed to WAL mode」。
3. **内存库降级**：若 `MEMDB` 宏为真（`src/pager.c` 中该宏在 `SQLITE_OMIT_MEMORYDB` 未定义时展开为 `pPager->memDb`），则当 `eMode` 既不是 `PAGER_JOURNALMODE_MEMORY` 也不是 `PAGER_JOURNALMODE_OFF` 时，把 `eMode` 改回 `eOld`——内存库只允许这两种模式。
4. 若 `eMode==eOld` 则什么都不做，直接落到返回。
5. 否则写入 `pPager->journalMode = (u8)eMode`，然后处理「删除旧日志文件」这一优化：条件是 `!pPager->exclusiveMode && (eOld & 5)==1 && (eMode & 1)==0`。这个位运算是有意的编码——源码断言 `PAGER_JOURNALMODE_TRUNCATE & 5 == 1`、`PAGER_JOURNALMODE_PERSIST & 5 == 1`、`PAGER_JOURNALMODE_DELETE & 5 == 0`、`PAGER_JOURNALMODE_MEMORY & 5 == 4`、`PAGER_JOURNALMODE_OFF & 5 == 0`、`PAGER_JOURNALMODE_WAL & 5 == 5`。也就是说 `& 5` 把六个模式分成「会留下日志文件的」（TRUNCATE/PERSIST，位 0 置位）与「不留的」（DELETE/OFF，位 0 清零），而 WAL 的 `& 5` 是 5，位 0 也置位，因此从 WAL 切出时也会进入这条删除分支（此时删的是 WAL 文件，由上层 `sqlite3PagerCloseWal` 负责，见 `src/vdbe.c` 的 `OP_JournalMode` 分支）。
6. 删除动作需要保护：先 `sqlite3OsClose(pPager->jfd)`，若当前 `pPager->eLock>=RESERVED_LOCK` 则直接 `sqlite3OsDelete(pPager->pVfs, pPager->zJournal, 0)`；否则若状态是 `PAGER_OPEN` 先调 `sqlite3PagerSharedLock(pPager)` 拿共享锁，状态变为 `PAGER_READER` 后再调 `pagerLockDb(pPager, RESERVED_LOCK)` 拿保留锁，成功后才 `sqlite3OsDelete`。收尾时若状态是 `PAGER_READER` 则 `pagerUnlockDb(pPager, SHARED_LOCK)`，若状态是 `PAGER_OPEN` 则 `pager_unlock(pPager)`。源码注释说明删除日志只是优化，删不掉不算问题；且必须先拿保留锁，以免删掉别的连接正在用的日志。
7. 另一个分支：若 `eMode` 是 `PAGER_JOURNALMODE_OFF` 或 `PAGER_JOURNALMODE_MEMORY`，则 `sqlite3OsClose(pPager->jfd)` 关闭日志句柄。
8. 返回 `pPager->journalMode`（切换后的实际值）。

### 门禁：`sqlite3PagerOkToChangeJournalMode`

函数体是两条判断：若 `pPager->eState>=PAGER_WRITER_CACHEMOD` 返回 0；否则若 `NEVER(isOpen(pPager->jfd) && pPager->journalOff>0)` 也返回 0；其余返回 1。`PAGER_WRITER_CACHEMOD` 在 `src/pager.c` 中定义为 3，与 `PAGER_OPEN`（0）、`PAGER_READER`（1）、`PAGER_WRITER_LOCKED`（2）、`PAGER_ERROR`（6）构成状态序列。`journalOff` 是当前 journal 写入偏移，`journalOff>0` 说明日志里已经写过内容，此时切模式不安全。第二条带 `NEVER()` 包裹——按 SQLite 的约定，`NEVER()` 表示「理论上不该发生但仍需真实处理」的分支，因为损坏的数据库文件可能触发它。

### 调用链

`sqlite3PagerOpen` 在生产路径上的调用方是 `src/btree.c` 的 `sqlite3BtreeOpen`，它在分配 `Btree` 结构后调用 `sqlite3PagerOpen(pVfs, &pBt->pPager, zFilename, sizeof(MemPage), flags, vfsFlags, pageReinit)`，把 `sizeof(MemPage)` 作为每页额外空间、`pageReinit` 作为页重初始化回调。

journal 模式的切换入口是 `PRAGMA journal_mode`：`src/pragma.c` 的 `PragTyp_JOURNAL_MODE` 分支把模式名（`sqlite3JournalModename` 返回的小写名）转成 `PAGER_JOURNALMODE_*` 常量，然后对每个目标库发出 `OP_JournalMode` 指令。`src/vdbe.c` 的 `OP_JournalMode` 分支依次调用 `sqlite3PagerGetJournalMode` 取旧模式、用 `sqlite3PagerOkToChangeJournalMode` 做准入判断（不允许就退回旧模式）、对临时文件或 `sqlite3PagerWalSupported` 返回假的情况拒绝转入 WAL、进出 WAL 时调 `sqlite3PagerCloseWal` 与 `sqlite3BtreeSetVersion`，最后调 `sqlite3PagerSetJournalMode` 落地并用 `sqlite3JournalModename` 把结果转回字符串。

其他读取方：`src/backup.c` 的备份逻辑用 `sqlite3PagerGetJournalMode` 判断目标库是否处于 WAL 模式；`src/vacuum.c` 同样读取它；`src/vdbeaux.c` 用 `sqlite3PagerGetJournalMode(pPager)` 的结果作为 `aMJNeeded` 数组下标判断是否需要主日志。

## 关键取舍

- **模式用整数编码而不是枚举/字符串**：`src/pager.h` 注释说明这些数值经 `PRAGMA journal_mode` 对外暴露，改动会破坏兼容性，因此锁死在 `0`–`5`。代价是必须用位运算 `& 5` 去做模式分组，`sqlite3PagerSetJournalMode` 里那一串 `assert((PAGER_JOURNALMODE_XXX & 5)==...)` 就是这个选择的成本。

- **打开时一次性分配整块内存**：`sqlite3PagerOpen` 用一次 `sqlite3MallocZero` 切出 Pager、PCache、三个文件句柄和全部文件名。好处是打开路径上分配次数固定、不会出现部分初始化状态；代价是文件名区按 `nPathname` 上界预留（journal 名预留 `nPathname+8+1`，WAL 名预留 `nPathname+4+1`），路径长度直接决定内存开销，因此才有 `nPathname+8>pVfs->mxPathname` 就拒绝打开的检查。

- **临时文件与内存库共用一条打开分支**：源码注释明确「An in-memory database is the same as a temp-file that is never written out to disk and uses an in-memory rollback journal」。这条分支把 `eState` 预设为 `PAGER_READER`、`eLock` 预设为 `EXCLUSIVE_LOCK`、`noLock` 置 1，省掉了真实加锁与文件打开的开销。

- **模式切换失败时静默退回旧模式而非报错**：`sqlite3PagerSetJournalMode` 对内存库降级、对 `PRAGMA` 层级的多种限制，都走「改回 `eOld` 再返回」的路子；`OP_JournalMode` 在 `rc` 非零时也把 `eNew` 置回 `eOld`。这样 `PRAGMA journal_mode` 的语义是「尽力切换并返回结果」，而不是「要么切换成功要么报错」。

- **删日志文件只是优化**：`sqlite3PagerSetJournalMode` 里删除旧日志的整段逻辑，源码注释写明「Deleting the journal file here is an optimization only」，删不掉不报错。为避免删掉别人在用的文件，删除前要拿 `RESERVED_LOCK`，这会让一次模式切换产生额外的锁状态往返（`PAGER_OPEN` → `sqlite3PagerSharedLock` → `PAGER_READER` → `pagerLockDb(RESERVED_LOCK)`）。

- **`sqlite3PagerOkToChangeJournalMode` 用状态位而非显式标志**：`eState>=PAGER_WRITER_CACHEMOD` 这一条把「数据库已被修改」与「禁止改模式」合成一个判断，省掉单独标志位；代价是模式变更的准入条件被耦合到 pager 状态机上，改动状态机就要重新审视这条门禁。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/pager.c` | `sqlite3PagerOpen` | 打开数据库文件，分配 Pager/PCache/句柄/文件名区，并按 flags 与文件属性确定初始 journal 模式 |
| `src/pager.c` | `sqlite3PagerGetJournalMode` | 直接返回 `pPager->journalMode` |
| `src/pager.c` | `sqlite3PagerSetJournalMode` | 切换 journal 模式，含内存库降级、删除旧日志文件、关闭日志句柄等分支 |
| `src/pager.c` | `sqlite3PagerOkToChangeJournalMode` | 依据 `eState` 与 `journalOff` 判定当前是否允许切换模式 |
| `src/pager.h` | `PAGER_JOURNALMODE_*` | 六种 journal 模式的整型编码（DELETE 0 / PERSIST 1 / OFF 2 / TRUNCATE 3 / MEMORY 4 / WAL 5） |
| `src/pager.h` | `PAGER_OMIT_JOURNAL`、`PAGER_MEMORY` | `sqlite3PagerOpen` 的 flags 位，分别决定省略回滚日志与使用内存库 |
| `src/btree.c` | `sqlite3BtreeOpen` | `sqlite3PagerOpen` 的生产调用方 |
| `src/vdbe.c` | `OP_JournalMode` | `PRAGMA journal_mode` 的执行入口，编排查询、准入判断与模式切换 |
| `src/pragma.c` | `sqlite3JournalModename` | 模式常量与小写模式名的双向映射入口 |
| `src/pager.c` | `setSectorSize` | 决定 `pPager->sectorSize`，临时文件固定取 512 |

## 与主核 / AI 的关系

主核（`engine/db/`）有自己实现的 `storage/pager.c`，与 SQLite 的 Pager 是两套独立代码，符号名相同不表示语义相同。主核若复用本机制，值得带走的是「角色在打开阶段一次性定下来、切换阶段只改标志位」这一分层：把「这个库是主库/临时库/内存库、是否用日志」在构造期定清楚，后续的事务路径就不必反复追问。SQLite 这边的一个具体教训是：模式准入门禁必须绑定在真实的状态机上（`eState>=PAGER_WRITER_CACHEMOD`），凭「当前没有未提交改动」这类外部布尔量判断会在并发下失效。

AI 侧不直接参与这一层：journal 模式是持久性协议的选择，取舍依据是崩溃安全与吞吐，不是模型能力。但 AI 应用若通过 SQLite 承载向量索引等大对象数据，会直接撞上模式选择的后果——`PAGER_JOURNALMODE_MEMORY` 与 `PAGER_JOURNALMODE_OFF` 都放弃崩溃安全，`PRAGMA journal_mode=OFF` 在 `SQLITE_Defensive` 打开时会被 `src/pragma.c` 降级为查询而非设置。这些是应用层决策，需要在选型时显式说明，而不是让默认值静默决定。

## 参考

- [SQLite 官方文档：PRAGMA journal_mode](https://www.sqlite.org/pragma.html#pragma_journal_mode)
- [SQLite 官方文档：Atomic Commit In SQLite](https://www.sqlite.org/atomiccommit.html)
- [SQLite 官方文档：In-Memory Databases](https://www.sqlite.org/inmemorydb.html)
- [SQLite 源码：src/pager.c](https://github.com/sqlite/sqlite/blob/master/src/pager.c)
- [SQLite 源码：src/pager.h](https://github.com/sqlite/sqlite/blob/master/src/pager.h)
