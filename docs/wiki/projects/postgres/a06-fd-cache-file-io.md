---
project: postgres
feature: fd-cache-file-io
page_type: feature
schema_version: 2
refs:
  - path: src/backend/storage/file/fd.c
    symbols: [PathNameOpenFile, FileClose, pg_fsync]
---

# 虚拟文件描述符与文件 I/O

<figure class="wiki-viz" data-viz="postgres-a06-fd-cache-file-io" data-kind="flow-chart" data-title="虚拟文件描述符与 fd 缓存"></figure>

## 一句话职责



VFD 把后端逻辑文件句柄 `File` 与有限的 OS 文件描述符解耦：一个稳定的小整数指向 VFD 数组里的槽位，真正的 fd 只在需要时打开，被 LRU 关掉之后还能按记下的路径与标志重开，于是同时打开的文件可以远多于进程的 fd 上限。

## 先讲个场景

一个后端会同时碰到很多文件：关系段文件、排序与哈希的临时文件、WAL、快照文件……操作系统给每个进程的 fd 数量是有限的（`ulimit -n`）。如果每个文件都长期占着一个 fd，迟早会 EMFILE。

PostgreSQL 的办法叫 VFD：给调用者一个稳定的逻辑句柄 `File`（其实是数组下标），真正打开了哪个 fd 记在数组里。看某个文件时如果 fd 已经被关掉，就按记下来的路径与标志重新打开；打开之前先腾出空间——把 LRU 环上最久没用的那个关掉。

先记住一条容易混的边界：`FileClose` 是「关」不是「删」。文件会不会在关闭时被删除，取决于 `fdstate` 里有没有 `FD_DELETE_AT_CLOSE` 这一位；临时文件被创建时才会置上它。所以「关闭一个普通文件」与「关闭一个临时文件」在代码里走的是同一条路，只差一个位。

这一页讲三件事：`Vfd` 与 `VfdCache` 的布局、`max_safe_fds` 怎么决定谁该被关、以及 `pg_fsync` 在写回时扮演什么角色。缓冲池与 WAL 的职责不在这里——它们会在需要时调 `FileWrite`、`FileFlush`。

## 数据结构长什么样

### Vfd：一条虚拟文件描述符的全部字段

`typedef struct vfd` 在 `fd.c` 里：`int fd`（当前 OS 描述符，或 `VFD_CLOSED = -1`）、`unsigned short fdstate`（位标志）、`ResourceOwner resowner`、`File nextFree`、`File lruMoreRecently` / `lruLessRecently`（LRU 双向环的两个指针）、`pgoff_t fileSize`、`char *fileName`、`int fileFlags`、`mode_t fileMode`。`fileName` 是 malloc 出来的，关闭 VFD 时必须释放。

### 三张表 / 一个环

- **`VfdCache`**：`Vfd *` 数组，`File` 就是它下标。`VfdCache[0]` 不是可用条目，只当 LRU 环的表头。
- **LRU 环**：`lruMoreRecently` 指向更新的一端、`lruLessRecently` 指向更旧的一端。`Insert(file)` 把条目插到表头之后；`LruDelete` 关掉最旧的一个并把环收窄。`Insert` 里的四行指针更新就是一次「摘下再插到表头」。
- **空闲链表**：`VfdCache[0].nextFree` 起头，每个空槽的 `nextFree` 串起来。数组不够时 `AllocateVfd` 把 `SizeVfdCache` 翻倍（最小 32）再 `realloc`；新元素 `MemSet` 清零、`fd = VFD_CLOSED`。

### 位标志 `fdstate`

`FD_DELETE_AT_CLOSE`（关闭时删除）、`FD_CLOSE_AT_EOXACT`（事务结束时关闭）、`FD_TEMP_FILE_LIMIT`（计入 `temp_file_limit`）。三个位各管一个生命周期动作；同一个临时文件可以同时带两个位。`FileClose` 先看 `FD_TEMP_FILE_LIMIT` 扣掉 `fileSize`，再看 `FD_DELETE_AT_CLOSE` 决定要不要 unlink。

### 三个计数与三个上限

`nfile` 是「当前打开的 VFD 数」，`numAllocatedDescs` 是 `AllocateFile` / `AllocateDir` 这类非 VFD 描述符的数量，`numExternalFDs` 是外部 FD。上限 `max_safe_fds`（默认 `FD_MINFREE=48`）由 postmaster 启动时按 `max_files_per_process` 与 `getrlimit(RLIMIT_NOFILE)` 算出来：先扣掉 `NUM_RESERVED_FDS=10`，再保证至少 `FD_MINFREE` 个可用。

### 外部描述符与已分配描述符

`AllocateDesc` 记录 `AllocateFile` / `AllocateDir` / pipe / raw fd 这类不经过 VFD 的描述符：`kind`、`create_subid` 与一个 `union{file, dir, fd}`。它们被 `maxAllocatedDescs` 上限约束，并在 `numAllocatedDescs` 里计入 `max_safe_fds` 的比较——这就是 `ReleaseLruFiles` 的循环条件里出现三个计数的原因。

### 一个容易忽略的字段

`resowner`：登记了 `ResourceOwner` 的 VFD，在资源所有者被释放时能自动关闭——这是错误处理与事务结束时清理的入口，`FileClose` 里也会 `ResourceOwnerForgetFile` 把它撤销。`ResOwnerReleaseFile` 是释放回调，`ResOwnerPrintFile` 只在调试里打印。

### 临时文件的两套命名

`OpenTemporaryFile` 的路径是 `<tablespace tempdir>/PG_TEMP_FILE_PREFIX<pid>.<counter>`，计数器 `tempFileCounter` 每会话从 0 开始；`PG_TEMP_FILES_DIR` 与 `PG_TEMP_FILE_PREFIX` 一起让 `RemovePgTempFiles` 能在启动时认出孤儿临时文件。

### 三者关系的小结

- 描述符层：`Vfd.fd` 是内核对象，可关可开。
- 结构层：`File` 是 `VfdCache` 下标，稳定不换。
- 状态层：`fdstate` 的位决定关闭时做不做 `unlink`、事务结束时关不关、是否计入 `temp_file_limit`。

把这三层想清楚，`FileAccess` 的重开、`FileClose` 的删除、`LruDelete` 的关闭就都能对上号：它们动的都是同一个 `Vfd` 的不同字段。

### 数组增长的细节

`AllocateVfd` 每次把 `SizeVfdCache` 翻倍，至少 32。新加进来的一段先逐个 `MemSet(&VfdCache[i], 0, sizeof(Vfd))`，再 `nextFree = i + 1`，最后把首尾接到 `VfdCache[0].nextFree` 上——整段形成一个新的空闲链表。`realloc` 失败会 `ereport(ERROR, "out of memory")`，并且注意它先把结果放进 `newVfdCache` 再赋值，避免失败时把 `VfdCache` 指针冲掉。

`Vfd` 结构体没有自己的名字出现在引用里也能被检出来：它就在 `fd.c` 上部，紧跟着 `FD_DELETE_AT_CLOSE` 这三个宏之后。

## 机制是什么



一个后端会同时碰到很多文件：关系段文件、排序与哈希的临时文件、WAL、快照文件，操作系统给每个进程的文件描述符数量是有限的（`ulimit -n`）。如果每碰一个文件就长期占着一个 fd，迟早会撞上 EMFILE。VFD 做的事是把「逻辑上的文件」和「内核真的打开着的描述符」分开：调用方拿到的是 `File`——`VfdCache` 数组的下标，稳定、便宜；每个条目 `Vfd` 记着文件名、打开标志、访问模式，以及当前真正的 `fd`。

当需要新的 fd 而数量已经到顶时，VFD 会从 LRU 环上挑最久没用的条目，把它的内核 fd 关掉——条目本身不删，`File` 依然有效，下次访问时再按记录的 `fileName`、`fileFlags`、`fileMode` 打开。这个「关而不删」的回收让同时打开的文件数可以远超进程的 fd 上限，代价是每次访问都要先过 `FileAccess` 检查 fd 是否还在，必要时重开一次。

VFD 只管文件句柄资源与通用文件操作。关系文件怎么分段由 smgr / md 负责；能不能缓存页、淘汰谁由缓冲管理负责；什么时候必须 `fsync`、先日志后数据，是 WAL 规则与 checkpointer 的事。最后这一点很重要：`pg_fsync` 只是同步这一下的封装，它不定义数据库级恢复保证。

再补三句。`File` 这个下标在文件生命周期里不变，但 `Vfd.fd` 可以在 `VFD_CLOSED` 与一个真的内核描述符之间来回切换：`LruInsert` 负责把它切回去，`LruDelete` 负责把它切下来。`VfdCache` 只存在于每个后端自己的地址空间里，没有共享内存里的副本，所以不存在跨进程竞争 VFD 数组的问题——别的后端有自己的那一份。最后，文件名字符串是 `strdup` 出来的副本，路径换了、原字符串被释放也不影响这个条目。

## 怎么实现的



入口是 `PathNameOpenFile`，它把默认的创建模式交给 `PathNameOpenFilePerm` 完成真正的准备：`strdup` 文件名、`AllocateVfd()` 从空闲链表拿一个槽位（不够就把 `VfdCache` 数组翻倍）、`ReleaseLruFiles()` 先腾出空间，然后 `BasicOpenFilePerm` 打开。失败时 `FreeVfd` 把槽位还回去；成功后记下名字与标志，`Insert(file)` 进入 LRU 环。

`VfdCache[0]` 不是可用条目，而是 LRU 环的表头；`lruMoreRecently` / `lruLessRecently` 两个指针构成双向环。`LruDelete(file)` 关掉最旧的一个 fd 并把条目从环上摘掉，`ReleaseLruFile` 就是对它的一层包装；`ReleaseLruFiles` 循环到 `nfile + numAllocatedDescs + numExternalFDs < max_safe_fds` 为止。`max_safe_fds` 由 postmaster 按 `max_files_per_process` 与 `RLIMIT_NOFILE` 算出来，先扣掉 `NUM_RESERVED_FDS` 再留出 `FD_MINFREE`。

每次文件操作（`FileRead`、`FileWrite`、`FileReadV`、`FileWriteV` 等）开头先调 `FileAccess(file)`，它内部是 `LruInsert`：若 `FileIsNotOpen(file)` 就用记下的路径与标志 `BasicOpenFilePerm` 重开，成功之后 `Insert(file)` 把条目挪回最新端。因此调用者必须一直用 VFD 的 API，不能把底层 OS fd 当成稳定身份。

`FileClose` 处理关闭与生命周期：`close` 掉 fd、`--nfile`、从环上摘掉、按 `FD_TEMP_FILE_LIMIT` 扣减 `temporary_files_size`、按 `FD_DELETE_AT_CLOSE` 决定要不要 `unlink`，最后从 `ResourceOwner` 撤销登记并 `FreeVfd`。临时文件是否删除取决于创建时的标记，不应把「关闭文件」等同于「删除文件」。

`pg_fsync` 按平台能力与 `wal_sync_method` 在 `pg_fsync_writethrough` 与 `pg_fsync_no_writethrough` 之间选择，输入是实际 fd，何时同步由上层决定。并发边界是「后端私有」：`VfdCache` 属于一个进程，不是多后端共享的句柄表；其它后端的打开状态在它们自己的数组里。

还有两处细节值得记住。`AllocateVfd` 把数组翻倍时，先 `realloc` 到 `newVfdCache`，成功之后才赋给 `VfdCache`，免得失败时把指针冲掉；新加的一段会先 `MemSet` 清零再接到空闲链表尾部。`ReleaseLruFiles` 的循环条件是三个计数的和，注释里说 `numExternalFDs` 之所以也要算进来，是因为「外部 fd 也算在 fd 预算里」。

## 一次操作里数据怎么变

### 一次打开

1. `PathNameOpenFile` → `PathNameOpenFilePerm(fileName, fileFlags, pg_file_create_mode)`。
2. `strdup(fileName)`；`file = AllocateVfd()`（从空闲链表取，不够就翻倍）；`ReleaseLruFiles()`。
3. `fileFlags |= O_CLOEXEC`；`vfdP->fd = BasicOpenFilePerm(fileName, fileFlags, fileMode)`。
4. 失败：`FreeVfd(file)`、`free(fnamecopy)`、恢复 `errno`、返回 `-1`。
5. 成功：`++nfile`；填 `fileName`、`fileFlags`（去掉 `O_CREAT|O_TRUNC|O_EXCL`）、`fileMode`、`fileSize=0`、`fdstate=0`、`resowner=NULL`；`Insert(file)`；返回 `file`。

### 一次访问时发现 fd 已被关掉

1. `FileAccess(file)` → `LruInsert(file)`。
2. `FileIsNotOpen(file)` 为真：`ReleaseLruFiles()` → `BasicOpenFilePerm(fileName, fileFlags, fileMode)`。
3. 成功 `++nfile`，失败返回 `-1`（`errno` 带上原因）；两种都要 `Insert(file)` 把条目挪到最新端。
4. 重开成功后调用方继续用 `VfdCache[file].fd` —— 调用者从头到尾手里只有那个 `File` 下标。

### 一次写入（FileWriteV）

1. `FileAccess(file)`，失败返回。
2. 若 `temp_file_limit >= 0` 且这个 VFD 带 `FD_TEMP_FILE_LIMIT`：算出 `past_write = offset + 各 iov 长度之和`，超过 `fileSize` 的部分加到 `temporary_files_size` 上，若超过 `temp_file_limit * 1024` 就 `ereport(ERROR, ... "temporary file size exceeds temp_file_limit")`。
3. `pg_pwritev(vfdP->fd, iov, iovcnt, offset)`，前后 `pgstat_report_wait_start/end`。
4. 返回 `>= 0` 时把 `errno` 置成 `ENOSPC`（短写按「磁盘满」报的旧约定），并更新 `fileSize` 与 `temporary_files_size`；`errno == EINTR` 则 `goto retry`。

### 一次腾空间

`ReleaseLruFiles()`：`while (nfile + numAllocatedDescs + numExternalFDs >= max_safe_fds) { if (!ReleaseLruFile()) break; }`。`ReleaseLruFile` 取 `VfdCache[0].lruMoreRecently`（最旧的那个），`LruDelete` 里 `close()`、`nfile--`、`Delete(file)`。如果连一个打开的都没有，循环就提前退出——这时上层会自己报 fd 不足。

### 一次关闭

1. `FileClose(file)`：若 fd 还开着 → `close`、`--nfile`、`fd = VFD_CLOSED`、从 LRU 环摘掉。
2. 有 `FD_TEMP_FILE_LIMIT`：`temporary_files_size -= fileSize`。
3. 有 `FD_DELETE_AT_CLOSE`：`stat` 取大小 → `unlink(fileName)` → `ReportTemporaryFileUsage`。
4. 有 `resowner`：`ResourceOwnerForgetFile`。最后 `FreeVfd(file)` 把槽位还给空闲链表。

### 一次 fsync

`pg_fsync(fd)`：有 `HAVE_FSYNC_WRITETHROUGH` 且 `wal_sync_method == WAL_SYNC_METHOD_FSYNC_WRITETHROUGH` 时走 `pg_fsync_writethrough`，否则 `pg_fsync_no_writethrough`。后者在 `enableFsync` 为假时直接返回 0，否则 `fsync(fd)` 且遇 `EINTR` 重试。断言构建下还会检查这个 fd 的访问模式与被 fsync 的对象类型（目录 / 文件）是否兼容。

### 一次注册临时文件

`OpenTemporaryFile` 生成名字后以 `O_RDWR | O_CREAT | O_TRUNC | PG_BINARY` 打开，然后 `CloseTransientFile` 式的收尾会 `RegisterTemporaryFile(file)`：把 `FD_DELETE_AT_CLOSE | FD_CLOSE_AT_EOXACT` 置进 `fdstate`、记 `have_xact_temporary_files = true`，若 `interXact` 为假还会 `ResourceOwnerRememberFile`。之后的 `FileClose` 或事务结束就会把它关掉（并删除）。

### 一次 FileAccess 之外的失败

`BasicOpenFilePerm` 失败时 `errno` 被保存、恢复后返回 -1；`LruInsert` 把它原样传给 `FileAccess`，再往上则是 `FileRead` / `FileWrite` 的负返回值。注意 `ReleaseLruFiles` 在「一个打开的都没有」时只能 `break`，并不会报错——真正的错误在随后 `open` 那一步。

### 一次 LruDelete 的关闭失败

`LruDelete` 里 `close(vfdP->fd) != 0` 时只 `elog` 一条日志（级别取 `data_sync_elevel(LOG)`，临时文件则固定 LOG），不把错误往上抛——注释说「宁可漏掉这个 FD，也别把内部状态搞坏」。接着照样 `vfdP->fd = VFD_CLOSED`、`--nfile`、从 LRU 环 `Delete(file)`。所以 LRU 回收永远是「尽力而为」的：结构一定更新，内核对象可能残留。

如果 `FileWriteV` 的第一次写入就返回 `EINTR`，重试由它自己的 `goto retry` 处理，`FileAccess` 不会被再调一遍——重开只发生在条目刚刚被 LRU 关掉的时候。

## 边界与常见误解

- 以为 `FileClose` 就是删文件：删除取决于 `fdstate & FD_DELETE_AT_CLOSE`，普通文件关闭后还在。
- 以为 `File` 是 OS 的 fd：`File` 是 `VfdCache` 的下标，`Vfd.fd` 才是操作系统描述符，而且随时可能是 `VFD_CLOSED`。
- 以为打开后 fd 一直是开的：LRU 满了会被 `LruDelete` 关掉，下次访问由 `FileAccess` 重开。
- 以为 `max_safe_fds` 只是 VFD 的限额：`nfile + numAllocatedDescs + numExternalFDs` 三者合计才与它比较。
- 以为 `O_CREAT` 会被保存：存进 `Vfd.fileFlags` 的是 `fileFlags & ~(O_CREAT|O_TRUNC|O_EXCL)`，因为重开不该再创建或截断。
- 以为 `pg_fsync` 负责持久化的顺序：它只做同步这一下；什么时候必须 fsync、先 WAL 后数据，是上层（WAL 规则、checkpoint）的事。
- 以为临时文件名的前缀随便起：`PG_TEMP_FILE_PREFIX` 前缀是启动时 `RemovePgTempFiles` 认得出它们的前提。
- 以为短写会设错 errno：`FileWriteV` 成功时把 `errno = ENOSPC` 是**故意**的——一些调用方靠短写的 `%m` 报磁盘满。
- 以为 `temp_file_limit` 等于文件系统配额：它只是进程内对带 `FD_TEMP_FILE_LIMIT` 的临时文件做的记账，在 `FileWriteV` 里比较。

- 以为 `RegisterTemporaryFile` 只是计数：它把两个 lifecycle 位置进 `fdstate`，还会在 `have_xact_temporary_files` 里打一个「事务里有临时文件」的标。
- 以为 `ReleaseLruFiles` 一定会关掉一个 fd：只有在 `nfile > 0` 时才有得关，否则立刻返回，由调用方的 open 去暴露问题。
- 以为 `FD_CLOSE_AT_EOXACT` 在 `FileClose` 里处理：它在事务结束的清理路径里扫描所有带这个位的 VFD；`FileClose` 只看 `FD_DELETE_AT_CLOSE`。

## 关键取舍



- 用逻辑句柄换可控的 OS fd 占用：代价是重开时需要保留足够的元数据，并且某些访问会多出系统调用。若每个文件都常驻一个 fd，工作集稍大就会触及进程或系统上限。
- LRU 回收而不是拒绝新打开：让工作集大于限额的后端继续工作，代价是刚被关掉的 fd 可能立刻又被重开（抖动）。若每次 I/O 都无条件开关文件，系统调用开销会显著增加，所以 VFD 只在「fd 已被回收」时才重开。
- 三层计数一起与 `max_safe_fds` 比较（VFD + `AllocateFile` 类 + 外部 fd）：给 fd.c 之外的保留通道留出余量，避免它以为全部 fd 都可回收。
- 把文件持久化接口与数据库写入顺序分离：`pg_fsync` 只管同步，WAL 规则、checkpoint 进度由上层负责，VFD 不擅自推断事务或 checkpoint 的完成状态。
- 简单的数组 + 空闲链表 + LRU 环，而不是一棵更复杂的结构：`File` 只是一个下标，查 VFD 是 O(1)，代价是数组会随历史峰值翻倍增长。

另有一条：`VfdCache` 的条目只增不缩，历史峰值决定内存占用——文件名是 `strdup` 的、数组会翻倍到峰值。换来的是 `File` 下标 O(1) 访问和不用哈希查找；在单个后端里文件条目数远小于页数，这点内存可以接受。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `src/backend/storage/file/fd.c` | `PathNameOpenFile` | 建立虚拟文件句柄并进入 fd 预算管理 |
| `src/backend/storage/file/fd.c` | `ReleaseLruFiles` | 回收可回收的 OS fd |
| `src/backend/storage/file/fd.c` | `FileClose` | 关闭并清理 VFD |
| `src/backend/storage/file/fd.c` | `pg_fsync` | 封装同步文件刷新 |
| `src/backend/storage/file/fd.c` | `AllocateVfd` | 从空闲链表分配 VFD 槽位，必要时翻倍数组 |
| `src/backend/storage/file/fd.c` | `LruDelete` | 关掉 LRU 环最旧条目的 fd |
| `src/backend/storage/file/fd.c` | `LruInsert` | 访问前按需重开 fd 并回到环头 |
| `src/backend/storage/file/fd.c` | `OpenTemporaryFile` | 生成临时文件名并登记生命周期 |

表里前四行是这一页的主线，后四行是支撑它们的分配、回收与临时文件登记。

## 参考



- [PostgreSQL 官方文档：文件布局](https://www.postgresql.org/docs/current/storage-file-layout.html)
- [PostgreSQL 官方文档：可靠性与 WAL](https://www.postgresql.org/docs/current/wal-reliability.html)
- [PostgreSQL 源码：fd.c](https://github.com/postgres/postgres/blob/master/src/backend/storage/file/fd.c)
- [PostgreSQL 官方文档：运行时参数 temp_file_limit](https://www.postgresql.org/docs/current/runtime-config-resource.html#GUC-TEMP-FILE-LIMIT)
- [PostgreSQL 官方文档：max_files_per_process](https://www.postgresql.org/docs/current/runtime-config-resource.html#GUC-MAX-FILES-PER-PROCESS)
- [PostgreSQL 官方文档：文件描述符与 temp_tablespaces](https://www.postgresql.org/docs/current/runtime-config-file-locations.html)
- [PostgreSQL 官方文档：ResourceOwner](https://www.postgresql.org/docs/current/storage-file-fd.html)

## 与主核 / AI 的关系



VFD 适用于需要跨多种文件类型复用的资源约束管理：它不构成主核的关系存储格式，也不提供 AI 特定能力。主核若复用这一思路，应保留「稳定逻辑句柄 + 可回收底层资源」的分层，同时明确句柄有效期、重开条件与同步责任；不要把 VFD 当成文件系统缓存或持久化协议。

