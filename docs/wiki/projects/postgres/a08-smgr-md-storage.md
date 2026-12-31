---
project: postgres
feature: smgr-md-storage
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/smgr/smgr.c
    symbols: [smgropen]
  - path: src/backend/storage/smgr/md.c
    symbols: [mdcreate, mdextend]
---

# 关系物理存储（smgr 与 md）

<figure class="wiki-viz" data-viz="postgres-a08-smgr-md-storage" data-kind="flow-chart" data-title="smgr 与 md 分段存储"></figure>

## 一句话职责

smgr 将关系文件操作路由到存储实现，md 实现把逻辑块映射到磁盘上的关系段文件。

## 先讲个场景

缓冲池要写一页到磁盘，它不会自己去调 POSIX 的 `open` —— 它调 `smgrwrite`。这条「关系储物柜」链有两个名字：`smgr` 是接口，`md` 是内建的实现。

先看两层的分工。`smgr` 定义了「对关系文件能做的事」：创建、打开、扩展、读、写、查块数、prefetch、truncate、unlink。它并不决定文件叫什么、块放在哪里——那些是 `md` 的事。`md` 把每个关系 fork 切成一串固定大小的段文件，一个 `BlockNumber` 先要换成「第几段、段内第几块」，然后才是「文件偏移多少字节」。

为什么是段而不是一个文件？注释里写得很直白：为了支持比操作系统单文件大小上限还大的关系。代价是每个逻辑块多一次除法、段要一个一个毕业、以及「段之间的空洞」这件事必须被显式处理。

先记住一条边界：`smgr` 不管 WAL 的顺序。`md` 的文件写入发生在 WAL 之后，是调用方（`bufmgr`）的纪律；`md` 自己也只把脏段登记给 sync worker。它也不决定缓冲页是否驻留内存——共缓冲池是 `bufmgr` 那一层。

## 数据结构长什么样

### 两个定位结构

- **`RelFileLocator`**：`spcOid`（表空间）、`dbOid`（数据库）、`relNumber`。注释强调这些字段都是 `Oid`，因为它在哈希表里当 key，结构体里不能有未用的 padding。
- **`RelFileLocatorBackend`**：在它外面再加一个 `backend`——普通关系用 `INVALID_PROC_NUMBER`，后端本地临时关系用该后端的 proc number。注释说临时关系总是临时的，崩溃就没了，从不 WAL-log，也不会被 fsync。

### `SMgrRelationData`

`smgr_rlocator` 必须在最前面（它是哈希表的查找键），然后是 `smgr_targblock`、`smgr_cached_nblocks[MAX_FORKNUM + 1]`、`smgr_which`；md 自己的私有字段是 `md_num_open_segs[MAX_FORKNUM + 1]` 与 `md_seg_fds[MAX_FORKNUM + 1]`（`MdfdVec *`），最后是 pin 支持的 `pincount` 与链表节点。注释里说 md 的这些数组是 palloc 的，在 `MdCxt` 这个内存上下文里。

### `MdfdVec`

只有两个字段：`File mdfd_vfd`（fd.c 里的虚拟文件描述符）与 `BlockNumber mdfd_segno`（从 0 开始的段号）。每一段一个。段号是「这一段文件装的是该关系的第几段」，不是块号。

### `f_smgr` 方法表

一组函数指针：`smgr_init`、`smgr_shutdown`、`smgr_open`、`smgr_close`、`smgr_create`、`smgr_exists`、`smgr_unlink`、`smgr_extend`、`smgr_zeroextend`、`smgr_prefetch`、`smgr_maxcombine`、`smgr_readv`、`smgr_startreadv`、`smgr_writev`、`smgr_writeback`、`smgr_nblocks` 等等。`smgrsw[]` 是这张表，`reln->smgr_which` 是下标。注释提醒：smgr 子函数通常用 `elog(ERROR)` 报错，例外是 `smgr_unlink` 用 `WARNING`——因为它在提交后清理路径上。

### `behavior` 标志

`_mdfd_getseg` 的 `behavior` 参数是一组位：`EXTENSION_FAIL`、`EXTENSION_RETURN_NULL`、`EXTENSION_CREATE`、`EXTENSION_CREATE_RECOVERY`、`EXTENSION_DONT_OPEN`。它们决定「段不存在时是报错、返回 NULL、还是创建它」。

### 段文件的名字

`relpath` 把 `RelFileLocator` + fork + 段号拼成路径；段的编号直接写在文件名末尾（数据库版本很久以前的约定）。`MdPathStr` 与 `MD_PATH_STR_MAXLEN` 是路径缓冲的定长表示。

### 三层名字别混

`RelFileLocator` 是「哪个关系」，`SMgrRelation` 是「这个关系在本后端里的句柄」（一个缓存条目），`MdfdVec` 是「这个关系的一个段文件在本后端里的句柄」。它们三层层层包含：`SMgrRelationData.smgr_rlocator` 是定位，`md_seg_fds[]` 是段数组，每个元素是 `MdfdVec`，其 `mdfd_vfd` 指向 fd.c 的 VFD。

### 缓存的块数与目标块

`smgr_targblock` 与 `smgr_cached_nblocks[]` 的注释说它们会在缓存失效事件时被重置为 `InvalidBlockNumber`，并且「目前只在恢复时有保证」——因为扩展关系并没有一个缓存失效机制。所以读这两个字段要清楚它们可能是旧的。

### 段与 fork 的关系

一个关系可以有几个 fork：`MAIN_FORKNUM`、`FSM_FORKNUM`、`VM_FORKNUM`、`INIT_FORKNUM`（`MAX_FORKNUM` 个之内）。`md_num_open_segs[]` 与 `md_seg_fds[]` 都是按 fork 分开的数组，所以「第 3 块」这种说法永远属于某个 fork。`smgr_cached_nblocks[]` 同样是每个 fork 一个缓存值。`smgrcreate` 创建哪个 fork、`smgrtruncate` 截哪个 fork，都由这个 fork 号指定。

### 为什么段要连续编号

注释里把磁盘上的形状写成三条规律：完整段大小恰为 `RELSEG_SIZE` 块、只有一个部分段、其余为 0 大小的 inactive 段。段号由 `blocknum / RELSEG_SIZE` 直接算出，中间不能缺——所以超过现有段号、跳着写某个更高段时，`_mdfd_getseg` 会走一个 `for` 循环把中间的段补出来（不足 `RELSEG_SIZE` 的补零）。

## 机制是什么


`SMgrRelation` 是后端内代表物理关系文件的句柄，smgr 按关系定位信息缓存句柄，并通过存储管理器方法表分派创建、打开、扩展、读取、写入、截断和同步等操作。默认 md 存储实现将关系的 fork 划分为固定上限大小的段文件，使逻辑块号可映射到段号及段内偏移。

这层处理关系文件的物理组织，不解释页内 tuple、不决定缓冲页是否驻留，也不制定 WAL 原子性规则。buffer manager 管理共享页缓存及脏页；WAL 负责变更日志与恢复顺序；md 提供它们下方的文件块 I/O 接口。`smgropen` 的句柄缓存也不是 relcache 的元数据缓存，二者生命周期和键空间不同。

`SMgrRelation` 是后端内代表物理关系文件的句柄，smgr 按关系定位信息缓存句柄，并通过存储管理器方法表分派创建、打开、扩展、读取、写入、截断和同步等操作。默认 md 存储实现将关系的 fork 划分为固定上限大小的段文件，使逻辑块号可映射到段号及段内偏移。

这层处理关系文件的物理组织，不解释页内 tuple、不决定缓冲页是否驻留，也不制定 WAL 原子性规则。buffer manager 管理共享页缓存及脏页；WAL 负责变更日志与恢复顺序；md 提供它们下方的文件块 I/O 接口。`smgropen` 的句柄缓存也不是 relcache 的元数据缓存，二者生命周期和键空间不同。

「一个关系一个句柄」的键是 `RelFileLocatorBackend`（定位 + 后端），所以同一个物理关系在不同后端的缓存里各有一份 `SMgrRelation`。句柄里缓存着段数组与最后已知的块数，属于后端私有状态——这意味着 md 的读写是要靠后端自己对缓存的维护来保证一致的，别的后端扩展了关系不会通知你。

## 怎么实现的


smgr 的 `smgropen` 以关系 locator 查找或创建 `SMgrRelation`，将实现方法绑定到该句柄。调用者经 smgr 接口请求块操作后，方法表将请求送到 md。md 针对每个 fork 维护已打开段的描述向量 `MdfdVec`；其条目保存文件句柄和段编号等信息，实际文件打开最终经 VFD 接口完成。

创建关系时 `mdcreate` 建立首段文件并登记段状态。扩展时 `mdextend` 依据块号计算段位置；若目标块越过当前段容量，路径会创建/打开后续段并写入块数据。多块扩展可采用批量接口降低逐块开销。读取、写入和块数查询同样先定位相应段，再由 VFD 对文件偏移执行操作。删除、截断或同步会更新段文件状态，并处理打开句柄与脏段追踪。

调用通常由 buffer manager 或关系管理上层发起；md 的文件写入本身不自动替代 WAL 先行写出要求。后端内的 SMgrRelation/段句柄按后端生命周期管理，特定共享缓存或辅助进程场景可直接打开句柄；不能假设一个后端的句柄状态被其他进程共享。

smgr 的 `smgropen` 以关系 locator 查找或创建 `SMgrRelation`，将实现方法绑定到该句柄。调用者经 smgr 接口请求块操作后，方法表将请求送到 md。md 针对每个 fork 维护已打开段的描述向量 `MdfdVec`；其条目保存文件句柄和段编号等信息，实际文件打开最终经 VFD 接口完成。

创建关系时 `mdcreate` 建立首段文件并登记段状态。扩展时 `mdextend` 依据块号计算段位置；若目标块越过当前段容量，路径会创建/打开后续段并写入块数据。多块扩展可采用批量接口降低逐块开销。读取、写入和块数查询同样先定位相应段，再由 VFD 对文件偏移执行操作。删除、截断或同步会更新段文件状态，并处理打开句柄与脏段追踪。

调用通常由 buffer manager 或关系管理上层发起；md 的文件写入本身不自动替代 WAL 先行写出要求。后端内的 `SMgrRelation`/段句柄按后端生命周期管理，特定共享缓存或辅助进程场景可直接打开句柄；不能假设一个后端的句柄状态被其他进程共享。

段的定位在 `_mdfd_getseg`：`targetseg = blkno / RELSEG_SIZE`，若段已打开就直接返回对应的 `MdfdVec`；否则按行为标志（创建、失败、返回空）逐段打开。段内偏移是 `blocknum % RELSEG_SIZE` 乘 `BLCKSZ`。

## 一次操作里数据怎么变

### 一次 `smgropen`

1. 若 `SMgrRelationHash == NULL`：`hash_create("smgr relation table", 400, ...)`，`dlist_init(&unpinned_relns)`。
2. `brlocator.locator = rlocator; brlocator.backend = backend;` 做 `hash_search(..., HASH_ENTER, &found)`。
3. 新条目：`smgr_targblock = InvalidBlockNumber`、`smgr_cached_nblocks[]` 全清为 Invalid、`smgr_which = 0`、`pincount = 0` 并挂到 `unpinned_relns`。
4. `smgrsw[reln->smgr_which].smgr_open(reln)` 调 `mdopen`——它什么都不打开，只保证结构体存在（真正的打开发生在首次访问某一段时）。
5. `HOLD_INTERRUPTS()` 包住整个过程，`RESUME_INTERRUPTS()` 在返回前放开。

### 一次 `mdextend`

1. 检查 `blocknum` 不等于 `InvalidBlockNumber`（否则报 `beyond 4294967295 blocks`）。
2. `v = _mdfd_getseg(reln, forknum, blocknum, skipFsync, EXTENSION_CREATE)`。
3. `seekpos = (pgoff_t) BLCKSZ * (blocknum % RELSEG_SIZE)`。
4. `FileWrite(v->mdfd_vfd, buffer, BLCKSZ, seekpos, WAIT_EVENT_DATA_FILE_EXTEND)`，返回值不是 `BLCKSZ` 就报错。
5. 若 `!skipFsync && !SmgrIsTemp(reln)`：`register_dirty_segment(reln, forknum, v)`。

### 一次段号换算

`targetseg = blkno / RELSEG_SIZE`。若它已小于 `reln->md_num_open_segs[forknum]`，直接 `&reln->md_seg_fds[forknum][targetseg]`。否则对每个未打开的段：查 `_mdnblocks(v)`；在 `EXTENSION_CREATE` 且当前段不满时先 `mdextend` 补零到 `RELSEG_SIZE`；然后 `_mdfd_openseg(reln, forknum, nextsegno, flags)` 打开它。遇到已存在的短段而行为不是创建时，报 `previous segment is only N blocks`。

### 一次创建

`mdcreate`：`isRedo && md_num_open_segs[forknum] > 0` 直接返回；`TablespaceCreateDbspace(...)` 确保目录存在；`relpath()` 算路径；`PathNameOpenFile(path.str, _mdfd_open_flags() | O_CREAT | O_EXCL)`；失败且 `isRedo` 时再打开一次（不带 O_EXCL）；然后 `_fdvec_resize(reln, forknum, 1)` 填第 0 段的 `MdfdVec`；非临时关系 `register_dirty_segment`。

### 一次释放句柄

`smgrpin` 只把 `pincount` 加一；从 0 到 1 的时刻把条目从 `unpinned_relns` 摘下。`smgrunpin` 减到 0 再挂回去。`AtEOXact_SMgr()` 在事务结束时遍历 `unpinned_relns`，对每条 `smgrdestroy`：调各 fork 的 `smgr_close` 并释放条目。

### 一次 `smgrextend` → `mdextend`

`smgrextend(SMgrRelation reln, ForkNumber forknum, BlockNumber blocknum, const void *buffer, bool skipFsync)` 是 `smgr.c` 的对外壳，它按 `reln->smgr_which` 找到 `smgrsw[..].smgr_extend`，在 md 里就是上面的 `mdextend`。`skipFsync` 一层层传下去：为真时连 `register_dirty_segment` 都不调——这通常是「已经由 checkpointer 等路径保证会刷」的情况。

### 一次 `smgrreadv` 的多块读

读一次可以覆盖多个块。`smgrreadv` 把 `blocknum` 与 `nblocks` 传给 md 的 `mdreadv`，后者按段边界把这次读切成若干次，每次 `FileRead` 读一段并算自己的段内偏移。`smgr_maxcombine` 告诉调用方「从这里起最多能一次读多少块」，`bufmgr` 用它来拼更大的 I/O。

### 一次 `mdtruncate` 的三类段

设要保留 `nblocks` 块。对每个 fork：`curopensegs` 个已打开段里，`priorblocks` 以内的都留下；如果某段既在保留范围内又超出 `nblocks`，它会被截成恰好需要的大小；再往后的段变成 0 大小（`inactive`）——注释提醒这就是「mdtruncate 之后还能再次扩展」时旧句柄仍然有效的原因。超过 `curopensegs` 的其他段则被 unlink 掉。

### 一次 `mdwrite` / `mdread` 的定位

写（或读）一个块：`_mdfd_getseg(..., blkno, ...)` 拿到 `MdfdVec`，`seekpos = (pgoff_t) BLCKSZ * (blkno % RELSEG_SIZE)`，然后 `FileWrite`（或 `FileRead`）从 `seekpos` 起处理 `BLCKSZ` 字节。这就是「segno 决定哪个文件，取余决定文件内偏移」的全部。

`mdwrite` 结束前还会 `Assert(_mdnblocks(reln, forknum, v) <= RELSEG_SIZE)`，即这次写入后该段仍然不得超过段长度：段大小是一条写在断言里的不变量。

## 边界与常见误解

- 以为 `smgr` 就是文件系统：它是方法表分发层，真正的布局在 `md`。
- 以为 `smgr` 是 relcache 一样的元数据缓存：`SMgrRelationHash` 的键是物理定位 + 后端，生命周期是「到事务结束」或 pin 住期间。
- 以为 `mdopen` 会打开文件：它不打开；真正打开发生在 `_mdfd_getseg` 第一次访问某一段时。
- 以为关系文件总是一个：按 `RELSEG_SIZE` 分段的，段号是 `blocknum / RELSEG_SIZE`。
- 以为 `md` 会负责 WAL 顺序：不，它只负责把页写出去；「先日志后数据」是 `bufmgr`/WAL 端的事。
- 以为 `mdtruncate` 会把后面所有段文件删掉：被截断的段被置为 0 大小（inactive），不删，因为别人可能还拿着文件句柄。
- 以为段文件看不出来多大：`_mdnblocks(v)` 查出来，超过 `RELSEG_SIZE` 会 `FATAL "segment too big"`。
- 以为 `smgr` 可以随意并发释放：`smgrreleaseall` 之类非重入代码用 `HOLD_INTERRUPTS()` 包着。
- 以为 `smgr` 能替调用方选中页或决定写回时机：`smgr`/`md` 只做文件块 I/O，什么时候写由 `bufmgr` 决定。
- 以为 `mdcreate` 的 `isRedo` 分支会报错：它允许关系已存在——重做时打开已存在的段就好。

- 以为 `smgr.unlink` 失败会报错：模板注释说它用 `WARNING`，因为加载路径是提交后的清理，已经不能回滚。
- 以为 `RelationGetNumberOfBlocks` 不会碰到 `smgr`：第 12 章的 `RelationGetNumberOfBlocksInFork` 就是调 storage manager 的 `smgrnblocks` 得块数。

## 关键取舍


- 以固定容量分段而非单个无限增长文件，便于文件系统兼容、块号寻址和段级操作；换成单文件需面对极大文件限制及更复杂的文件系统差异。
- smgr 采用方法分派，而不是让 buffer manager 直接调用 POSIX 文件接口，从而保留替代存储实现边界；代价是多一层间接调用。
- 关系块 I/O 与缓存、WAL 解耦，便于职责清晰；若 md 同时维护脏页和事务日志语义，会造成层间耦合并重复状态管理。

- 以固定容量分段而非单个无限增长文件，便于文件系统兼容、块号寻址和段级操作；换成单文件需面对极大文件限制及更复杂的文件系统差异。
- smgr 采用方法分派，而不是让 buffer manager 直接调用 POSIX 文件接口，从而保留替代存储实现边界；代价是多一层间接调用。
- 关系块 I/O 与缓存、WAL 解耦，便于职责清晰；若 md 同时维护脏页和事务日志语义，会造成层间耦合并重复状态管理。
- 被截断的段保留为 0 字节的 inactive 文件而不删除：给别的后端与 checkpointer 的旧文件句柄留一个仍然有效的名字；代价是清理要等到后面。
- 句柄带 pin 计数：relcache 里的引用 pin 住它，保证在事务中途被别的路径用到时不会消失；代价是事务结束才统一销毁。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/smgr/smgr.c` | `smgropen` | 获取或创建关系物理句柄 |
| `src/backend/storage/smgr/md.c` | `mdcreate` | 创建 fork 的物理文件 |
| `src/backend/storage/smgr/md.c` | `mdextend` | 按逻辑块扩展关系段 |
| `src/backend/storage/smgr/md.c` | `MdfdVec` | 表示已打开关系段及其 VFD |
| `src/backend/storage/file/fd.c` | `PathNameOpenFile` | md 使用的底层文件句柄接口 |

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/smgr/smgr.c` | `smgropen` | 查找或创建 SMgrRelation 句柄 |
| `src/backend/storage/smgr/smgr.c` | `smgrpin` | pin 住句柄，防止事务结束时销毁 |
| `src/backend/storage/smgr/md.c` | `mdcreate` | 建立关系的首段文件 |
| `src/backend/storage/smgr/md.c` | `mdextend` | 按段位置写入一个块并扩展关系 |
| `src/backend/storage/smgr/md.c` | `_mdfd_getseg` | 由块号定位段，必要时打开或创建 |
| `src/include/storage/smgr.h` | `SMgrRelationData` | 句柄结构：定位、缓存块数、段数组、pin 计数 |
| `src/include/storage/relfilelocator.h` | `RelFileLocator` | 物理定位三元组 |

## 参考


- [PostgreSQL 官方文档：数据库物理存储](https://www.postgresql.org/docs/current/storage-file-layout.html)
- [PostgreSQL 官方文档：数据库页布局](https://www.postgresql.org/docs/current/storage-page-layout.html)
- [PostgreSQL 源码：smgr.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/smgr/smgr.c)

- [PostgreSQL 官方文档：数据库物理存储](https://www.postgresql.org/docs/current/storage.html)
- [PostgreSQL 官方文档：表空间与文件布局](https://www.postgresql.org/docs/current/storage-file-layout.html)
- [PostgreSQL 源码：md.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/smgr/md.c)
- [PostgreSQL 源码：smgr.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/smgr/smgr.c)
- [PostgreSQL 官方文档：关于 segment（--with-segsize）](https://www.postgresql.org/docs/current/configure.html#CONFIGURE-INTEGER)

## 与主核 / AI 的关系


主核可借鉴关系逻辑句柄与具体文件组织实现分层，以及逻辑块到分段偏移的映射。AI 负载不会改变该层的存储语义；向量、嵌入等数据若进入关系页，仍需遵从上层页格式与 WAL 协议。

smgr/md 的分段与定位方式可以选择性借鉴到需要按固定大小切片管理大文件的系统，但它的段号、下标、offset 三层换算和 PostgreSQL 的 relfilenode 布局是绑定的。主核不该把 md 的缓存假设（后端私有、无失效通知）原样搬过去。

