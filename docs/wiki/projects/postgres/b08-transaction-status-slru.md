---
project: postgres
feature: transaction-status-slru
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/transam/slru.c
    symbols: [SimpleLruReadPage, SimpleLruWritePage]
---

# SLRU 状态页缓存实现

<figure class="wiki-viz" data-viz="postgres-b08-transaction-status-slru" data-kind="flow-chart" data-title="SLRU 状态页缓存实现：bank 锁、槽状态与 LRU 淘汰"></figure>

## 一句话职责


SLRU 为按页组织、可循环回收的事务辅助数据提供共享内存页缓存，并协调页替换、I/O 与同步请求。

SLRU 是共享页缓存抽象，不定义页里的业务语义。调用方以 `SlruDesc`/`SlruOpts` 配置目录、段名、bank buffer 数量、同步 handler 和页序比较函数；共享数据记录每 slot 的页号、`page_status`、dirty 位、LRU 计数、buffer lock 与 bank lock。CLOG、SUBTRANS、MultiXact 等组件各自解释缓存页内容及何时截断。

## 先讲个场景


PostgreSQL 里有一批数据，它们不是表和索引：每个事务提交没提交（CLOG）、一个子事务属于谁（SUBTRANS）、多事务的成员是谁（MultiXact）、一个事务什么时候提交的（CommitTs）、LISTEN/NOTIFY 的消息（Notify）……它们的特点是：**按编号一项项查**，一项很小（几个字节），但总量随事务数增长，而且热路径上被极其频繁地访问。
这些数据不能放在普通的共享缓冲池里 —— 缓冲池的页要能存元组、要参与 WAL 与 vacuum。于是有一层专门的缓存：把每一项所属的**页**按页号缓存在共享内存里，需要的页不在就按需读盘，缓存满了就淘汰最久没用的页。这就是 SLRU（Simple LRU）。它自己虽然有几套实例（CLOG、SUBTRANS、MultiXact、Notify、Serial、CommitTs），但共用同一个模块 `slru.c`。
这一页讲的是这个模块：它怎么配置（`SlruOpts`）、共享内存里的槽数组与两类锁、读一页与写一页的完整流程、LRU 选页、checkpoint 时的批量写出、以及截断。页里面存什么、什么时候可以截断，那是各调用方的事（见 b06 与 b09）。

## 数据结构长什么样


### 调用方给的配置：`SlruOpts` 与 `SlruDesc`

`SlruOpts`：`name`（用户可见的名字）、`desc`（后端本地句柄的地址）、`nslots`（页槽数量）、`nlsns`（每页 LSN 组数，0 表示不适用）、`sync_handler`（同步请求处理器编号）、`Dir`（数据目录下的子目录名）、`long_segment_names`、`PagePrecedes`（页的先后比较函数）、`errdetail_for_io_error`（I/O 出错时补充错误信息的回调）、`buffer_tranche_id` / `bank_tranche_id`。这组选项通过 `SimpleLruRequest`（宏）提交，模块据此分配共享内存。`SlruDesc` 是每个后端的本地句柄：`options`、指向共享区的 `shared`、`nbanks`。`SimpleLruGetBankLock(ctl, pageno)` 用 `pageno % ctl->nbanks` 算出页属于哪个 bank。

### 共享区：`SlruSharedData`

字段：`int num_slots`；并行数组 `char **page_buffer`、`SlruPageStatus *page_status`、`bool *page_dirty`、`int64 *page_number`、`int *page_lru_count`；`LWLockPadded *buffer_locks`（每槽一把）、`LWLockPadded *bank_locks`（每 bank 一把）；`int *bank_cur_lru_count`；`XLogRecPtr *group_lsn` 与 `int lsn_groups_per_page`（只有需要 WAL-before-data 的实例，如 `pg_xact`，才会设置）；`pg_atomic_uint64 latest_page_number`；`int slru_stats_idx`。

### 四种页状态

`SlruPageStatus` 枚举：`SLRU_PAGE_EMPTY`（槽未使用）、`SLRU_PAGE_READ_IN_PROGRESS`（正在读入）、`SLRU_PAGE_VALID`（有效且不在写）、`SLRU_PAGE_WRITE_IN_PROGRESS`（正在写出）。`page_dirty` 是独立的一位：只可能在 `VALID` 或 `WRITE_IN_PROGRESS` 时为真，而在后者的情形下它表示「写出开始之后又被改脏了」。所以「正在写」与「脏」可以同时成立，这是设计上有意允许的。

### 两把锁与 LRU 计数

bank 锁保护一个 bank 内的共享元数据：哪个槽装哪个页号、状态、dirty、LRU 计数。每个槽另有一把 `buffer_locks[]`，作用是在真正的 I/O 期间「占住这个槽」而不必占住整个 bank —— 调用者拿到 bank 锁后先取 buffer 锁，再放 bank 锁，这样 I/O 期间 bank 锁是空闲的。LRU 计数按 bank 各自维护：`bank_cur_lru_count[bankno]` 每次访问加一，页的「年龄」是 `cur_count - page_lru_count[slotno]`，越大越老。`latest_page_number` 用原子读，因为它是「当前日志的尾页」，只用来避免淘汰它。### bank 是怎么划出来的

共享区的槽并不是一整片连续编号的。它按「bank」切成分区：每个 bank 有一段固定大小的槽（`SLRU_BANK_SIZE`），页号对 bank 数取余得到它所在的 bank，`SlotGetBankNumber(slotno)` 则由槽号反推它属于哪个 bank。这样做的好处是：每个 bank 的元数据（目录、LRU 计数、锁）相互独立，访问不同 bank 的请求几乎不互相干扰。bank 的个数由槽总数与每 bank 的槽数算出，而槽数由调用方的 `nslots` 决定，也可以用 `SimpleLruAutotuneBuffers` 按公式自动估算一个值。

`SlruSharedData` 的注释里特别说明 `latest_page_number` 是「当前日志末尾所在的页号」，它并不关键，只用来避免把这一页淘汰出去。它用原子量而不是在 bank 锁下保护，是因为每次访问都要读它，而它更新得很少 —— 用原子读可以省掉一次锁。

### LSN 组是干什么的

`group_lsn` 是一个可选数组：每页被分成 `lsn_groups_per_page` 组，每组记一个「这一组记录里最大的 WAL 位置」。为什么需要它？因为事务状态页里的每一项（每个事务的提交/回滚）都可能对应一条 WAL 记录，而写这个页到磁盘之前必须保证这些 WAL 都已经落盘。如果为每一项都存一个 LSN，那每页要多出很多字节；折中办法是把页分成组，每组只记一个最大值。写页时取所有组的最大值去刷 WAL —— 宁可多刷一点，不会少刷。只有 `pg_xact` 设置了它，其他 SLRU 的 `group_lsn` 是空指针，于是这条路径整个跳过。

## 机制是什么



SLRU 是共享页缓存抽象，不定义页里的业务语义。调用方以 `SlruDesc`/`SlruOpts` 配置目录、段名、bank buffer 数量、同步 handler 和页序比较函数；共享数据记录每 slot 的页号、`page_status`、dirty 位、LRU 计数、buffer lock 与 bank lock。CLOG、SUBTRANS、MultiXact 等组件各自解释缓存页内容及何时截断。

本页只讲读写缓存、页替换、物理 I/O 与同步抽象，不讲具体 XID 提交状态（b09）、XID 分配和查询语义，也不讲 MultiXact 的 offset/member 布局（b06）。Bank lock 保护相应分区内共享元数据，单 buffer lock 协调该 slot 的 I/O；实际磁盘分段命名和页内编码由配置者决定。

SLRU 是一个「带共享缓存的页文件」层。它把「页号到物理位置」的计算、页的读写、LRU 淘汰、脏页写回、同步请求这些重复劳动集中到一处，让上面的 CLOG、SUBTRANS、MultiXact 等只需要关心「一项记录在页里怎么放、怎么取」。它最精巧的地方是锁的划分：一把 bank 锁保护「目录」（谁在哪个槽），每槽一把 buffer 锁保护「I/O」，I/O 期间只持后者。

为什么需要这样一层？把「事务是否提交」这类问题单独放一张小表里按需去磁盘查，慢得不可接受 —— 每一次可见性判断都要查一次，一条查询会做成千上万次。所以它们必须有缓存。可它们又和普通的表数据不一样：没有元组头、没有行版本、不需要可以被更新或删除；读写粒度就是「一页里的一小段」。普通缓冲池对这一类访问来说太重了。SLRU 就是为这种「页式、按号寻址、只关心页缓存」的访问模式准备的轻量方案。

它与普通缓冲池的另一处不同是：它没有「时钟扫描」那种全局的淘汰算法，而是每个 bank 内一个简单的最近使用计数。选择牺牲者就是在所属 bank 里找一个最久没用的。这让查找代价固定在小范围内，不必扫描全池。

## 怎么实现的



1. 调用方取得目标页所在 bank 的 exclusive LWLock 后调用 `SimpleLruReadPage`。`SlruSelectLRUPage` 先查该 bank 是否已有目标页，否则选 EMPTY 或最久未用可回收 slot；最新页不会被淘汰，若候选正 I/O 中且无更优候选则等待并重试。
2. 命中页若仍 read-in-progress，或调用者不允许读取 write-in-progress 页，则用 `SimpleLruWaitIO` 等待 slot I/O 完成后重查状态。允许读写并发的调用者可根据自身数据语义选择 `write_ok`。
3. 未命中时先将 slot 标为 `READ_IN_PROGRESS` 并取得 per-buffer exclusive lock，再释放 bank lock执行物理读；读完重新取得 bank lock发布 VALID 或 EMPTY 状态，释放 buffer lock。失败在状态一致后经 callback 报告，避免持有共享控制锁做慢 I/O。
4. `SimpleLruWritePage` 调用内部写路径：bank lock 下检查页 dirty、标记 WRITE_IN_PROGRESS 并先清 dirty，再取得 buffer lock、释放 bank lock写盘。I/O 期间若并发写者再次修改页会重新置 dirty；完成时回收 VALID 状态，失败则恢复 dirty 后报错。
5. checkpoint 可用 `SimpleLruWriteAll` 写出所有脏页，并将文件同步任务交给配置的 sync handler；是否每页需要 WAL 先刷由 `group_lsn` 配置决定（例如 pg_xact 使用，其他 SLRU 不使用）。因此 SLRU 是页缓存和 I/O 管理层，既不负责事务日志提交，也不单独制定 WAL-before-data 语义。

1. 调用方取得目标页所在 bank 的 exclusive LWLock 后调用 `SimpleLruReadPage`。`SlruSelectLRUPage` 先查该 bank 是否已有目标页，否则选 EMPTY 或最久未用可回收 slot；最新页不会被淘汰，若候选正 I/O 中且无更优候选则等待并重试。
2. 命中页若仍 read-in-progress，或调用者不允许读取 write-in-progress 页，则用 `SimpleLruWaitIO` 等待 slot I/O 完成后重查状态。允许读写并发的调用者可根据自身数据语义选择 `write_ok`。
3. 未命中时先将 slot 标为 `READ_IN_PROGRESS` 并取得 per-buffer exclusive lock，再释放 bank lock执行物理读；读完重新取得 bank lock发布 VALID 或 EMPTY 状态，释放 buffer lock。失败在状态一致后经 callback 报告，避免持有共享控制锁做慢 I/O。
4. `SimpleLruWritePage` 调用内部写路径：bank lock 下检查页 dirty、标记 WRITE_IN_PROGRESS 并先清 dirty，再取得 buffer lock、释放 bank lock写盘。I/O 期间若并发写者再次修改页会重新置 dirty；完成时回收 VALID 状态，失败则恢复 dirty 后报错。
5. checkpoint 可用 `SimpleLruWriteAll` 写出所有脏页，并将文件同步任务交给配置的 sync handler；是否每页需要 WAL 先刷由 `group_lsn` 配置决定（例如 pg_xact 使用，其他 SLRU 不使用）。因此 SLRU 是页缓存和 I/O 管理层，既不负责事务日志提交，也不单独制定 WAL-before-data 语义。

还有几个接口值得记住。`SimpleLruZeroPage` 把一个新页的槽拿到手并清零，同时把 `latest_page_number` 更新到这个页 —— 它不写盘，只是让这个槽以「全零」的状态存在；`SimpleLruZeroAndWritePage` 则在清零之后立即写出去，供需要让磁盘上真的有一个空页的调用方使用。`SimpleLruReadPage_ReadOnly` 是只读版本：它不需要调用方预先拿排他锁，而是先用共享锁试着读，不够再升级，适合那些只查不改的读取。`SimpleLruDoesPhysicalPageExist` 只查磁盘上有没有这一页，不加载它。

最后是同步与错误处理。写盘时把 `FileTag` 登记到同步队列，由 checkpointer 统一做 fsync；登记失败就当场 `pg_fsync`。读写出错时先让共享状态回到一致（失败页置回 EMPTY 或重标脏），再通过 `SlruReportIOError` 报错，它会调调用方提供的 `errdetail_for_io_error` 来补充「是哪个操作在查哪一项时出的错」。

关于截断与防环绕，还有两点值得说明。`PagePrecedes` 回调的注释提醒：对于用 `SimpleLruTruncate` 的 SLRU，这个比较必须是模运算（环绕）意义上的比较，而不能直接用整数大小。源码提供了一个自检函数 `SlruPagePrecedesUnitTests`，在断言开启时自动跑一组边界检查，验证调用方给的比较函数确实构成一个一致的全序。`SimpleLruTruncate` 开头那条「最新页不能早于截止页」的检查则是防环绕的最后一道保险：如果它被触发，说明别处算错了截止页，函数记一条日志然后放弃截断，而不是删掉可能还要的数据。

还有一点是 `SimpleLruWaitIO` 的写法：等待者先放掉 bank 锁，再用缓冲区锁的共享模式「排一下队」拿到再放掉 —— 这实际上是在等持锁完成 I/O 的人放掉它；然后重新拿 bank 锁。拿不到缓冲区锁时（说明状态与锁不一致，可能是 I/O 失败后没恢复），它会检查并修复状态。这个函数体现了 SLRU 的一个约定：任何慢等待都不能握着 bank 锁。

## 一次操作里数据怎么变


### 读一页：从入口到返回

`SimpleLruReadPage(ctl, pageno, write_ok, opaque_data)` 的注释写明：调用者进入时必须持有该页所在 bank 的排他锁，返回时仍然持有。它先 `SlruSelectLRUPage(ctl, pageno)` —— 这一步可能在内部写盘（如果牺牲者是脏页），所以它可能需要暂时放锁再拿回来，但整体仍要求返回时持锁。选中槽后分两种情形：

- 若该槽已经是我们要的页（状态非 `EMPTY` 且页号匹配）：如果它正被读入，或者正被写出而调用者没传 `write_ok`，就 `SimpleLruWaitIO` 等待，然后 `continue` 重查；否则 `SlruRecentlyUsed` 更新计数、统计命中、返回槽号。
- 若未命中：断言选中的槽是 `EMPTY` 或「`VALID` 且不脏」；设页号、置 `READ_IN_PROGRESS`、清 dirty；取该槽的 buffer 锁；**放开 bank 锁**；调 `SlruPhysicalReadPage` 读盘；`SimpleLruZeroLSNs` 把该槽的 LSN 组清零；重拿 bank 锁，状态置 `VALID`（成功）或 `EMPTY`（失败）；放 buffer 锁；失败此时才 `SlruReportIOError`；成功则 `SlruRecentlyUsed`、统计未命中并返回。

### 写一页

`SimpleLruWritePage(ctl, slotno)` 调 `SlruInternalWritePage(ctl, slotno, NULL)`。后者的前提同样是持 bank 排他锁。它先循环等：若该槽状态是 `WRITE_IN_PROGRESS` 且页号还是这一页，就 `SimpleLruWaitIO`。然后检查「脏、状态 `VALID`、页号没变」三者，任一不满足就返回（无事可做）。接着把状态置 `WRITE_IN_PROGRESS`、清 dirty、取 buffer 锁、放 bank 锁、调 `SlruPhysicalWritePage`；回来后重拿 bank 锁：失败则把 dirty 重新置真，状态一律回 `VALID`，放 buffer 锁；失败才报错。若这次是 checkpoint 的批量写出（`fdata` 非空），还会累加统计计数。

### LRU 选页

`SlruSelectLRUPage` 只在本 bank 的槽范围内找。它先扫一遍：有没有槽已经是这个页号，有就返回。再扫场：遇到 `EMPTY` 立即返回它；同时给每个槽算 `this_delta = cur_count - page_lru_count[slotno]`（若为负就把它校正到零并记回），跳过页号等于 `latest_page_number` 的槽。`VALID` 的槽参与「最佳有效」比较，其他状态参与「最佳无效」。比较时先比 `this_delta` 大小，相等时用 `PagePrecedes(this_page_number, best_page_number)` 比页号。扫完之后：若没有任何有效的候选（全是 I/O 中的），就等「最久未用的那个无效候选」的 I/O 然后重来。若选中的有效候选是脏页，调 `SlruInternalWritePage` 写掉，再回到外层循环重新选。源码注释说「简单地重来一遍」是处理「牺牲者在写的过程中又被弄脏」这类边角情形最省事的办法。

### 物理写与同步请求

`SlruPhysicalWritePage` 由页号算出段号与段内偏移。若该 SLRU 配置了 `group_lsn`（只有 `pg_xact` 这样做），先在这页的若干 LSN 组里取最大值 `max_lsn`，不为零则 `START_CRIT_SECTION(); XLogFlush(max_lsn); END_CRIT_SECTION();` —— 这就是 WAL-before-data 在 SLRU 上的体现：这个页里有某个事务的提交状态，写它之前必须先让对应的 WAL 记录落盘。然后用 `pg_pwrite` 写到 `offset`，关闭（或复用批量写出时的句柄）；若 `sync_handler` 不是 `SYNC_HANDLER_NONE`，就构造一个 `FileTag` 调 `RegisterSyncRequest`，让 checkpointer 稍后 fsync；若队列满了就从这里直接 `pg_fsync`。

### checkpoint 写出与截断

`SimpleLruWriteAll(ctl, allow_redirtied)`：按槽号顺序遍历，每到另一个 bank 就先放旧 bank 锁、拿新 bank 锁；对每个非空槽调 `SlruInternalWritePage(ctl, slotno, &fdata)`，其中 `fdata` 记录了已经打开的文件，同段的后续写入复用同一个句柄。写完全部关文件，并 `fsync_fname(ctl->options.Dir, true)`。`SimpleLruTruncate(ctl, cutoffPage)` 先检查 `latest_page_number` 不能早于 cutoff（否则报「apparent wraparound」并返回）；再扫共享内存，把页号早于 cutoff 的槽释放掉（免得之后又被写回磁盘）；最后 `SlruScanDirectory` 删掉 cutoff 之前的所有段。

## 边界与常见误解


- 以为 SLRU 与普通共享缓冲池是一回事：不是。SLRU 是专用的页缓存，不存元组、不走 WAL 记录格式、不参与 vacuum；它只有「页缓存 + 按需 I/O」。
- 以为 SLRU 自己保证 WAL-before-data：只有配置了 `group_lsn` 的实例（目前是 `pg_xact`）才会在写页前刷 WAL；其他实例不设 LSN 组，就没有这一步。
- 以为写盘后就持久了：默认并没有立刻 fsync，而是登记一个同步请求，由 checkpointer 的 `ProcessSyncRequests` 统一处理；队列满时才退化为当场 fsync。
- 以为 `page_dirty` 在写期间一定是假的：写期间并发的修改会把 dirty 重新置真，而状态仍是 `WRITE_IN_PROGRESS`；所以「脏」和「正在写」可以同时成立。
- 以为读取时一直持有 bank 锁：读盘与写盘期间 bank 锁是放开的，只持该槽的 buffer 锁。这样同一 bank 的其他页不至于被一次慢 I/O 堵住。
- 以为最新的页也可能被淘汰：不会，`latest_page_number` 指向的那一页永远跳过，它是「日志的尾页」，下一秒就会被用到。
- 以为截断只是删文件：它还会扫一遍共享内存把要删范围内的槽释放掉，否则被淘汰机制或某次写回又会把它们带到磁盘上。
- 以为可以随意调用截断：必须保证从「算截止页」到「限制更新」的整个过程都是互斥的，否则可能删掉刚好被写入新数据的段。
- 以为页内数据结构是 SLRU 定义的：不是，它只提供整页的缓冲，页里怎么切分由调用方决定。

## 关键取舍


- **bank 控制锁与 per-buffer I/O 锁分离（源码事实）**：慢磁盘 I/O 期间释放 bank lock，其他 slot 仍可查找/管理；代价是必须在 I/O 前后明确状态并重新验证 slot 页号。若持 bank lock 跨越 I/O，某页慢读写会阻塞同 bank 全部缓存操作。
- **分 bank 的简单 LRU 而非全局哈希/精细置换结构（源码事实）**：页请求只扫描目标 bank，降低元数据和同步复杂度；代价是候选范围局部化，替换不是全局最优。最新页通过 `latest_page_number` 排除，减少热点尾页来回换入换出。
- **写入时先清 dirty，允许并发 redirty（源码事实）**：写盘开始后新修改会重新置 dirty；写成功不能错误地清除写入期间产生的新脏状态。若写期间禁止所有更新，需要让写者持有更长的独占锁，造成额外等待。
- **共用页缓存，不合并具体状态语义（架构推论，源码结构支持）**：各 SLRU 用相同页生命周期管理而提供不同命名、截断和错误回调，意味着共享缓存模块可复用但不能由其单独推断事务状态；替代为一个专用通用事务表会把不同 wraparound 与记录格式强行耦合。

- **bank 控制锁与 per-buffer I/O 锁分离（源码事实）**：慢磁盘 I/O 期间释放 bank lock，其他 slot 仍可查找/管理；代价是必须在 I/O 前后明确状态并重新验证 slot 页号。若持 bank lock 跨越 I/O，某页慢读写会阻塞同 bank 全部缓存操作。
- **分 bank 的简单 LRU 而非全局哈希/精细置换结构（源码事实）**：页请求只扫描目标 bank，降低元数据和同步复杂度；代价是候选范围局部化，替换不是全局最优。最新页通过 `latest_page_number` 排除，减少热点尾页来回换入换出。
- **写入时先清 dirty，允许并发 redirty（源码事实）**：写盘开始后新修改会重新置 dirty；写成功不能错误地清除写入期间产生的新脏状态。若写期间禁止所有更新，需要让写者持有更长的独占锁，造成额外等待。
- **共用页缓存，不合并具体状态语义（架构推论，源码结构支持）**：各 SLRU 用相同页生命周期管理而提供不同命名、截断和错误回调，意味着共享缓存模块可复用但不能由其单独推断事务状态；替代为一个专用通用事务表会把不同 wraparound 与记录格式强行耦合。
- **写盘不立即 fsync，登记同步请求**：把多次小写合并成一次由 checkpointer 做的 fsync，减少同步调用；代价是「写了」与「持久了」之间有一段窗口，依赖同步队列最终被处理。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/transam/slru.c` | `SimpleLruReadPage` | 查缓存或选 slot，协调在途 I/O 并读取缺页 |
| `src/backend/access/transam/slru.c` | `SimpleLruWritePage` | 将指定有效页交给内部脏页写出流程 |

| `src/backend/access/transam/slru.c` | `SimpleLruReadPage` | 取一页，必要时读盘 |
| `src/backend/access/transam/slru.c` | `SlruSelectLRUPage` | 在 bank 内找命中页或选牺牲者 |
| `src/backend/access/transam/slru.c` | `SlruInternalWritePage` | 写一个脏槽，写期间允许被重新弄脏 |
| `src/backend/access/transam/slru.c` | `SlruPhysicalWritePage` | pwrite、WAL 先刷、登记同步请求 |
| `src/backend/access/transam/slru.c` | `SimpleLruWriteAll` | checkpoint 时写出所有脏页 |
| `src/backend/access/transam/slru.c` | `SimpleLruTruncate` | 清槽并删掉截止页之前的段 |
| `src/backend/access/transam/slru.c` | `SimpleLruZeroPage` | 新页清零并更新最新页号 |
| `src/include/access/slru.h` | `SlruSharedData` | 共享槽数组与锁的定义 |

## 与主核 / AI 的关系


暂无直接对应。SLRU 可类比为面向辅助元数据的页缓存抽象，但主核若有页管理不能因此推定采用同一分 bank LRU 或锁协议。

SLRU 展示了「缓存目录与缓存内容分开加锁」的通用做法：目录锁只在决定用哪个槽、发布状态时短暂持有；真正的 I/O 只拿该槽的锁。这样一次慢盘操作不会把整组缓存都堵住。对任何带缓存的页式存储，这都是值得照抄的锁划分方式。

## 参考


- [PostgreSQL 官方源码：SLRU 实现](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/slru.c) —— 支撑 bank/slot 状态、读写 I/O 及 checkpoint 写出。
- [PostgreSQL 官方源码：SLRU 结构定义](https://github.com/postgres/postgres/blob/master/src/include/access/slru.h) —— 支撑共享 slot 元数据、锁与调用配置接口。
- [PostgreSQL 文档：资源消耗配置](https://www.postgresql.org/docs/current/runtime-config-resource.html) —— 提供事务状态缓存配置背景，具体缓存机制以源码为准。

- [PostgreSQL 源码：slru.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/slru.c)
- [PostgreSQL 源码：slru.h](https://github.com/postgres/postgres/blob/master/src/include/access/slru.h)
- [PostgreSQL 官方文档：事务提交状态与 pg_xact](https://www.postgresql.org/docs/current/storage-file-layout.html)
- [PostgreSQL 官方文档：WAL 与检查点](https://www.postgresql.org/docs/current/wal-configuration.html)

