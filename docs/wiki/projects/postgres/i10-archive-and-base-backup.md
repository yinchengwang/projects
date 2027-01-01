---
project: postgres
feature: archive-and-base-backup
page_type: feature
schema_version: 2
refs:
  - path: src/backend/backup/basebackup.c
    symbols: [SendBaseBackup, perform_base_backup]
  - path: src/backend/access/transam/xlogfuncs.c
    symbols: [pg_backup_start, pg_backup_stop]
  - path: src/backend/postmaster/pgarch.c
    symbols: [pgarch_archiveXlog, PgArchiverMain]
---

# 归档与基础备份

<figure class="wiki-viz" data-viz="postgres-i10-archive-and-base-backup" data-kind="flow-chart" data-title="归档与基础备份"></figure>

## 一句话职责


WAL 归档、会话级备份模式接口与 `BASE_BACKUP` 物理复制是三个协作但独立的机制：archiver 尝试将已完成的 WAL 段交给配置的归档目标，备份模式接口管理起止点与备份状态，`BASE_BACKUP` 协议则传送数据目录快照及可选 WAL。

讲归档（archiver 的 .ready 状态机与重试）、会话级基础备份（pg_backup_start/stop）、以及 BASE_BACKUP 协议（SendBaseBackup/perform_base_backup）的传送与边界。

## 先讲个场景


备份一个正在运行的 PostgreSQL 数据库，难点在于「边跑边拷」：数据文件在变，WAL 在不断产生。PostgreSQL 的做法是「**一个数据目录的副本 + 从某个点起的 WAL**」：先进入一个「备份模式」记下开始位置（`startpoint` 与时间线 `starttli`），然后把数据目录拷出来；从 `startpoint` 开始的 WAL 必须保留下来，这样恢复时把数据副本复原、再重放这些 WAL，就能把数据库带到一个一致的时间点。这个过程中有几个各有职责的机制为本页的主角：**基础备份**（`pg_backup_start`/`pg_backup_stop`）进入/离开这个备份模式；**BASE_BACKUP 协议**（`SendBaseBackup`/`perform_base_backup`，`pg_basebackup` 用的就是它）在协议里执行备份、传 tar、并可选地把 WAL 一并打包；**archiver** 是一个独立的辅助进程，负责把 WAL 段「归档」到外部存储（执行 `archive_command` 或 `archive_library`），因为在 WAL 被回收之前必须有人把它送到别处。

需要先强调：这三个机制是**协作但不等同**的，而且都**不构成无条件保证**。基础备份只是提供了一份物理数据副本；`BASE_BACKUP` 只有在 `INCLUDE_WAL` 选项下才把 WAL 打包；archiver 会执行归档回调、在失败时重试，但并不保证归档目标已经持久保存了全部所需 WAL。最终你能不能从这些备份中恢复，还取决于归档配置、每个 WAL 是否真的送达、以及外部的保留策略 —— 没有归档或其它保留机制时，WAL 是可能被回收覆盖的。本页只讲这三个机制各自的数据流转与边界；WAL 本身的写入与 flush、恢复时如何把 WAL 取回来重放、以及流复制协议，都是别的页。

## 数据结构长什么样


### archiver 的状态文件与工作队列

archiver 工作的依据是 `pg_wal/archive_status/` 下的状态文件：每个 WAL 段在产生后如果等待归档，会有一个 `<段名>.ready` 文件；归档成功后它被改名为 `<段名>.done`。archiver 扫描这个目录，把 `.ready` 文件按优先级放进一个 `arch_heap`（`PgArch` 里的 `binaryheap`，容量 `NUM_FILES_PER_DIRECTORY_SCAN` = 64）—— 优先级规则是「越老越先」：`.history` 文件（时间线历史）视为比任何段更早，时间线 ID 小的排在前面。`PgArch` 里还有 `arch_files`（工作区，一个按优先级排序的文件列表）、`pgprocno`（archiver 的进程号，供后端唤醒它）、`last_sig`/`signal`（信号处理与主循环的交互）等字段。

### 基础备份的状态：`backup_state` 与 `backup_label`

`pg_backup_start`/`pg_backup_stop` 是会话级的 SQL 函数。开始备份时，它可以往 `backup_state` 里记录备份的细节，并把 `tablespace_map` 也分配在 `TopMemoryContext` 的某个子上下文里 —— 因为这些东西要一直活到 `pg_backup_stop` 调用（而普通的 per-tuple、per-transaction 内存早就会被重置）。`do_pg_backup_start` 在更底层进入备份模式：它控制 `XLogCtl` 里「最近一个 checkpoint 的重做点是否要保留」—— 本质上是提高 `XLogCtl->Insert.RedoRecPtr` 或强制保留一个 checkpoint 记录的 redo 点，使所需的 WAL 不被回收。停止备份时 `do_pg_backup_stop` 返回结束位置 `stoppoint` 与时间线，并由 `build_backup_content` 生成 `backup_label` 文件的内容。

### BASE_BACKUP 的 sink 链与选项

`perform_base_backup` 使用一个 `bbsink`（base backup sink）链来组织数据的发送：最底层是「数据写到哪」（如 `bbsink_copystream` 写到客户端的复制流，或者写到服务端文件）；上面可以叠压缩（gzip、lz4、zstd 各自的 `bbsink`）、限速（`bbsink_throttle`）与进度报告（`bbsink_progress`）。数据的产生端调用 sink 的 `begin_backup`/`begin_manifest`/`archive_contents`/`end_archive`/`end_backup` 等回调；每个 sink 做自己的处理后转给下一个。选项来自 `BASE_BACKUP` 命令：是否包含 WAL（`includewal`）、是否校验和、压缩算法与级别、限速、进度等；增量备份需要先上传 manifest（`UPLOAD_MANIFEST`）。

### 备份模式的状态：控制文件里的备份字段

基础备份的「备份模式」状态有一部分记录在控制文件（`pg_control`）的 `CheckPoint` 区里，如 `backup_startpoint`/`backup_endpoint`/`backup_label` 相关字段与「是否处于备份中」的标记；在内存里则对应 `XLogCtl`（WAL 控制的共享状态）中关于保留重做点、备份开始位置与备份计数（`backup_started_in_recovery` 等）的字段。备份模式对 WAL 保留的作用是「钉住从备份开始的 checkpoint 的重做点」，让从 `startpoint` 起的 WAL 段不被回收。`backup_label` 是最终备份里一个文本文件（由 `build_backup_content` 生成），它写明了备份的起始 checkpoint 位置（`START WAL LOCATION`）、检查点位置、时间线、以及 `backup_label` 自身需要被恢复过程读取的字段 —— 恢复时 PostgreSQL 先读 `backup_label` 才能知道该从哪个 WAL 位置开始重放。

### BASE_BACKUP 的选项与 sink 链上的对象

`perform_base_backup` 的 `BaseBackupOption`/`basebackup_options` 记录了这次备份的选项（是否带 WAL、校验和、压缩算法与级别、限速、是否增量、manifest 等）。每个 `bbsink` 是一个带函数表的结构：`begin_backup`/`begin_manifest`/`begin_archive`/`archive_contents`/`archive_file`/`end_archive`/`end_manifest`/`end_backup`；具体实现包括 `bbsink_copystream`（写到客户端复制流）、`bbsink_server`（写到服务端目录）、`bbsink_gzip`/`bbsink_lz4`/`bbsink_zstd`（压缩）、`bbsink_throttle`（限速）、`bbsink_progress`（进度报告）。每个 sink 有一个 `next` 指向链上的下一个 sink，处理完数据后转发。

## 机制是什么



三者解决的是协作恢复链上的不同问题，不构成无条件保证。基础备份在备份模式下记录 `startpoint`/`starttli`，提供物理数据副本；`BASE_BACKUP` 可按请求选项附带 WAL（`INCLUDE_WAL`），否则不会把后续 WAL 一并打包。archiver 根据 `.ready` 状态和配置执行归档回调，失败会重试并在本轮放弃后再试，并不保证归档目标已持久保存全部所需 WAL。恢复所需的 WAL 连续性取决于归档配置、成功交付、外部保留策略及备份选项；没有归档或其他保留机制时，WAL 可能被回收覆盖。

本页负责三个协作但不等同的机制：archiver 进程的 `.ready` 状态机与重试策略；`pg_backup_start`/`pg_backup_stop` 的会话级备份模式接口；`BASE_BACKUP` 协议下 `SendBaseBackup`/`perform_base_backup` 的传送与一致性处理。不负责 WAL 记录本身的写入与 flush（b01/b02），不负责恢复期如何取回并重放（b03 的 `RestoreArchivedFile`），也不负责流复制协议（i01）。只讨论各自的数据/WAL 传送与边界，不把三者概括为无条件归档或可恢复保证。

这三者的关系是：**基础备份**提供一个一致的数据副本（以及它对应的 `startpoint`/`stoppoint`），**BASE_BACKUP** 是把这个副本通过协议在线传送给客户端的方式（并可选择把所需的 WAL 一并打包），**archiver** 则负责在 WAL 段被回收之前把它们送到外部归档存储里，以便将来恢复时把「备份 + WAL」串起来。它们协作，但彼此并不保证对方成功：基础备份不保证归档会成功，archiver 不保证归档目标已持久保存所有需要的 WAL，BASE_BACKUP 默认也不包含 WAL。若要能够恢复，需要：数据副本 + 从 `startpoint` 起连续的 WAL（要么由归档提供、要么由 `INCLUDE_WAL` 打包、要么由其它保留机制保证），并实际验证这些文件都可读可用。

### 增量备份与 manifest

较新的 PostgreSQL 支持增量基础备份（`pg_basebackup --incremental`）：它需要先有一个基准备份的 manifest（`UPLOAD_MANIFEST` 上传），之后 `BASE_BACKUP` 只传输自基准以来发生变化的数据块（由 WAL 摘要/块引用等机制判断哪些块被修改过），生成一个增量 manifest。这正是 `SendBaseBackup` 里那条「要求增量备份必须已先 `UPLOAD_MANIFEST`」的来源。`perform_base_backup` 一开始就初始化 manifest（`InitializeBackupManifest`），在发送每个文件时记录它的校验/块信息，备份结束时通过 `bbsink` 写出 manifest 文件。本页只提这一点，未展开增量备份的块级细节。

## 怎么实现的


1. `PgArchiverMain` 在 `AuxiliaryProcessMainCommon` 后设置信号（SIGHUP/SIGTERM/SIGUSR1/SIGUSR2），把自己登记到 `PgArch->pgprocno` 以便后端能唤醒，分配 `arch_files` 工作区与按优先级比较的 `arch_heap`（容量 `NUM_FILES_PER_DIRECTORY_SCAN`，源码为 64），加载 archive 库后进 `pgarch_MainLoop`。
2. `pgarch_MainLoop` 每轮先 `ProcessPgArchInterrupts`（使 `archive_command`/`archive_library` 的配置变更尽快生效），再 `pgarch_ArchiverCopyLoop` 归档当前所有待归档文件，最后在 latch 上等待 `PGARCH_AUTOWAKE_INTERVAL`（源码 60 秒）超时、被唤醒或 postmaster 死亡；收到 SIGUSR2 后再跑一轮即退出。
3. `pgarch_ArchiverCopyLoop` 反复取 `pgarch_readyXlog` 返回的最老 `.ready` 文件。若 WAL 段本身已不存在（被回收）而只剩状态文件，就先 `unlink` 孤儿 `.ready`，连续 `NUM_ORPHAN_CLEANUP_RETRIES`（3 次）失败才放弃本轮；正常路径调 `pgarch_archiveXlog`，成功则 `pgarch_archiveDone` 改名为 `.done` 并上报统计，失败则重试，累计 `NUM_ARCHIVE_RETRIES`（3 次）后放弃本轮（下次循环再试）。
4. `pgarch_readyXlog` 优先复用上次目录扫描缓存的候选（并用 `stat` 确认 `.ready` 仍在），否则扫描 `pg_wal/archive_status` 用 `arch_heap` 取优先级最高的一批。排序把 `.history` 文件视为比任何段更早、时间线 ID 小者更早，因此旧时间线的段优先归档——源码注释认为这至少不比其它策略差。
5. `pgarch_archiveXlog` 自行安装 `sigsetjmp` 异常处理，因为 archiver 处在异常栈底部，普通 `ERROR` 会变成 FATAL 导致进程重启。它把归档活动写进 ps display，重置 `archive_context` 后调 `ArchiveCallbacks->archive_file_cb`；捕获到 ERROR 时清理锁/超时/等待状态、`FlushErrorState` 并返回 false，让循环重试该文件而不是重启进程。
6. `pg_backup_start` 拒绝同一会话重复开始备份，把 `backup_state` 与 `tablespace_map` 分配在 `TopMemoryContext` 子上下文中（因为要活到 `pg_backup_stop`），注册 abort handler 后调 `do_pg_backup_start`，返回 `startpoint`。`pg_backup_stop` 校验备份确在进行，调 `do_pg_backup_stop`，再用 `build_backup_content` 生成 `backup_label`，返回 `stoppoint`、`backup_label`、`tablespace_map` 三元组并删除上下文。
7. `SendBaseBackup` 是 `BASE_BACKUP` 协议入口：解析选项、置 `WALSNDSTATE_BACKUP`，要求增量备份必须已先 `UPLOAD_MANIFEST`；随后按需叠加 sink 链——`bbsink_copystream_new`（决定是否发给客户端）、`BaseBackupGetSink`（服务端委托目标）、throttle、gzip/lz4/zstd、progress——并用 `PG_TRY/PG_FINALLY` 保证失败时 `bbsink_cleanup`。
8. `perform_base_backup` 置 `backup_started_in_recovery`、初始化 manifest，`basebackup_progress_wait_checkpoint` 后 `do_pg_backup_start` 进入备份模式并拿到 `startptr`/`starttli`；随后整个主体被 `PG_ENSURE_ERROR_CLEANUP(do_pg_abort_backup, ...)` 包住，避免异常路径泄漏备份计数。它逐个 tablespace 生成 tar：主数据目录先写 `backup_label`、可选 `tablespace_map`，再 `sendDir`，最后在 `ControlFileLock` 保护下读 `pg_control` 并按 `PG_CONTROL_FILE_SIZE`（8192）补零发送。
9. 若请求包含 WAL，主目录的 tar 故意不结束，等 `do_pg_backup_stop` 得到 `stoppoint`/`stoptli` 后，扫 `pg_wal` 收集 `startsegno` 到 `endsegno` 范围内的段与 `.history` 文件，用 `compareWalFileNames` 排序、`CheckXLogRemoved` 校验连续性，再逐段追加入同一 tar；`same timeline` 之外的杂散段也会被带上，源码注释认为危害很小。

几个实现上的要点。**基础备份的备份模式**：`do_pg_backup_start` 在更底层做的是「保证 WAL 不被回收」——它让 checkpoint 记录的重做点「钉住」在备份开始的位置（`XLogCtl` 里的相关指针），这样从 `startpoint` 起的 WAL 会一直保留到备份结束（以及结束后在外部被归档）。**BASE_BACKUP 的 tar 生成**：`perform_base_backup` 对每个表空间调用 `sendDir` 递归发送目录里的文件；主数据目录还有一些特殊处理（跳过某些文件、把 `backup_label` 写在 tar 里、把 `pg_control` 放最后）。**错误清理**：整个备份主体由 `PG_ENSURE_ERROR_CLEANUP(do_pg_abort_backup, ...)` 包裹，如果中途出错（断连、IO 错误），会自动调用 `do_pg_abort_backup` 清理备份模式的状态，避免「备份计数」泄露导致以后无法再备份。**archiver 的独立**：archiver 是一个 `AuxiliaryProcess`，有自己的信号处理与主循环；后端通过信号唤醒它检查新的 `.ready` 文件。

## 一次操作里数据怎么变


把这几条链路放到一次「归档 + 备份」的典型操作中。

（1）**归档**。checkpoint 完成、某个旧 WAL 段不再被任何东西需要时，系统会先检查有没有归档要求：如果配置了 `archive_mode`，就把该段在 `pg_wal/archive_status/` 下的 `.ready` 状态文件建出来（或标记）并唤醒 archiver。archiver 被唤醒后扫描目录，用 `arch_heap` 选出最老的 `.ready` 文件（`.history` 比任何段都早），调用 `archive_command`（或 `archive_library` 的归档回调），把该段文件从 `pg_wal` 拷贝/移动到归档目标。归档成功，它把 `.ready` 改名为 `.done`（`pgarch_archiveDone`）并更新统计；失败则重试最多 3 次，仍失败就放弃本轮，本次主循环结束后（或在 60 秒后的下一次唤醒）再试这个文件。若该 `.ready` 对应的 WAL 段已经不在 `pg_wal` 里（因为被回收了），archiver 会清理这个孤儿的 `.ready`。注意：只有归档成功之后，系统才会认为该段「已归档」并在回收时放行（如果 `archive_mode = always` 等设置会阻塞回收）。

（2）**会话级基础备份**。会话 A 执行 `SELECT pg_backup_start('my_backup')`：它进入备份模式，返回 `startpoint`（一个 LSN）与时间线。此时在该会话里记录备份正在进行。接下来用户用外部工具（如 `rsync` 或文件系统快照）拷贝整个数据目录。拷贝完成后执行 `SELECT pg_backup_stop()`：它返回 `stoppoint`、`backup_label`（包含起始 checkpoint 位置等）与 `tablespace_map`（如有）。这一份数据目录 + 从 `startpoint` 起的 WAL，就能恢复到 `stoppoint` 时的状态。

（3）**BASE_BACKUP 协议**。`pg_basebackup` 连到数据库，用复制协议发 `BASE_BACKUP` 命令。`SendBaseBackup` 解析选项、置 walsender 状态为 `WALSNDSTATE_BACKUP`、搭好 sink 链（按选项加点压缩、限速、进度）。然后 `perform_base_backup` 进入备份模式（`do_pg_backup_start` 拿到 `startptr`/`starttli`），逐个表空间把文件打成 tar 发给客户端：主数据目录 tar 先写 `backup_label`（与可选的 `tablespace_map`），发送目录里的文件，最后在 `ControlFileLock` 共享锁保护下读 `pg_control` 补齐到 8192 字节后发送。如果命令里带了 `INCLUDE_WAL`，主目录 tar 不在文件发完后结束，而是等 `do_pg_backup_stop` 拿到 `stoppoint` 之后，扫描 `pg_wal` 把 `startsegno` 到 `endsegno` 之间的 WAL 段与 `.history` 文件按顺序追加进同一个 tar。

另外，WAL 归档还有一条与「回收」相关的配合：checkpoint 决定哪些 WAL 段可以回收时，会先看这些段是否还在等待归档（检查 `.ready` 状态）；如果 `archive_mode` 开启且某个段还没被归档，checkpoint 会尽量保留它（并等待/提醒），而 archiver 持续把 `.ready` 变成 `.done` 之后，这些段才真正可被回收。因此「最老优先」的归档顺序正好与「最老的段最先成为回收候选」的顺序一致 —— 这也是源码注释给出的理由之一。

## 边界与常见误解


- **误解：配置了 `archive_command` 就一定不会丢 WAL、一定能恢复到任意时间点。** 不保证。archiver 会执行回调并在失败时重试，但归档是否真的成功取决于命令/库是否把文件送达到并持久保存在目标上；此外还有 `archive_timeout`、`archive_mode`、以及外部保留策略的影响。没有归档或其他保留机制时，WAL 可能被回收覆盖。
- **误解：`BASE_BACKUP` 一定包含 WAL。** 默认不。只有在 `INCLUDE_WAL` 选项（`pg_basebackup --wal-method` 的相应模式）下才把 `start` 到 `stop` 之间的 WAL 段一起打进主目录的 tar；否则恢复时还需要另行提供 WAL。
- **误解：基础备份需要停库或锁住所有写入。** 不需要。备份模式让数据目录在拷贝期间继续被写入，所需的一致性靠「之后的 WAL 重放」保证（恢复时先把拷贝的文件、再重放从 `startpoint` 起的 WAL 到一致点）。
- **误解：归档失败会让 archiver 进程崩溃重启。** 不会。`pgarch_archiveXlog` 自己用 `sigsetjmp` 捕获 ERROR（因为 archiver 在异常栈底，普通 ERROR 会变成 FATAL），清理状态后返回 false，让循环重试。
- **误解：归档顺序可以随意（比如先归档最新的段）。** 源码注释说明必须最老优先：一是维持恢复所需的 WAL 链连续性，二是最老的段会最先成为 checkpoint 回收的候选 —— 先归档最新的话，最老的段可能在发出前就被回收了。
- **误解：`pg_backup_start` 可以在同一个会话里嵌套多次。** 它拒绝同一会话重复开始备份；而且备份状态放在 `TopMemoryContext` 的子上下文中，必须活到 `pg_backup_stop`。
- **误解：pg_control 是备份开始时就读好并在最前面发的。** 它是在主目录其它文件发送完之后才读的（且持 `ControlFileLock` 共享锁），以便反映较新的状态。
- **边界**：本页讲基础备份接口、BASE_BACKUP 的传送、archiver 的 `.ready` 状态机与重试。WAL 记录怎样写入与 flush、恢复时怎样从归档取回并重放、流复制协议、增量备份的 manifest 细节都不在本页。

## 关键取舍


- **源码事实：**归档顺序严格按最老优先。源码注释给出两个理由：维持恢复所需的 WAL 链连续性，以及最老的段会最先成为 checkpoint 回收候选。若按最新优先，段可能在发出前就被回收。
- **源码事实：**`pgarch_archiveXlog` 自建异常处理而非让 archiver 重启。源码注释指出 ERROR 在 archiver 会变成 FATAL；自行捕获避免频繁重启，代价是要手工清理 `LWLockReleaseAll`、`ConditionVariableCancelSleep`、`pgaio_error_cleanup` 等状态，且归档模块若有额外残留无法保证清除。
- **源码事实：**`BASE_BACKUP` 的主目录 tar 在 `includewal` 时延迟收尾，用同一 tar 追加 WAL 段。放弃「数据与 WAL 分成两个归档」的简单结构，换来客户端能拿到自包含的一包；代价是必须保证主目录确实最后发送（源码以 `Assert(lnext(state.tablespaces, lc) == NULL)` 守住）。
- **源码事实：**`pg_control` 在主目录其它文件之后才发送，且读取时持 `ControlFileLock` 共享锁。若先读再打包，备份期间 control file 可能已变化，导致 `pg_control` 与其余文件不一致；放在最后缩小了这个窗口。
- **源码事实：**`perform_base_backup` 用 `PG_ENSURE_ERROR_CLEANUP` 而非 `PG_TRY/PG_FINALLY` 处理 `do_pg_backup_start` 之后的错误。源码注释说明目的是不泄漏 backup counter——若只在正常路径调 `do_pg_backup_stop`，异常时后端会永久处于「备份中」状态。

- **源码事实：**归档顺序严格按最老优先。源码注释给出两个理由：维持恢复所需的 WAL 链连续性，以及最老的段会最先成为 checkpoint 回收候选。**架构推论：**若按最新优先，段可能在发出前就被回收（被覆盖），从而在恢复链上留下空白。
- **源码事实：**`pgarch_archiveXlog` 自建异常处理而不是让 archiver 重启。**架构推论：**源码注释指出 ERROR 在 archiver 会变成 FATAL；自行捕获避免频繁重启，代价是要手工清理 `LWLockReleaseAll`、`ConditionVariableCancelSleep` 等状态，且归档模块若有额外残留无法保证清除。
- **源码事实：**`BASE_BACKUP` 的主目录 tar 在 `includewal` 时延迟收尾，用同一 tar 追加 WAL 段。**架构推论：**放弃「数据与 WAL 分成两个归档」的简单结构，换来客户端能拿到自包含的一包；代价是必须保证主目录确实最后发送。
- **源码事实：**`pg_control` 在主目录其它文件之后才发送，且读取时持 `ControlFileLock` 共享锁。**架构推论：**若先读再打包，备份期间 control file 可能已经变化，导致 `pg_control` 与其它文件的时点不一致。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/backup/basebackup.c` | `SendBaseBackup` | 解析 `BASE_BACKUP` 选项、装配 sink 链并以异常安全方式驱动打包 |
| `src/backend/backup/basebackup.c` | `perform_base_backup` | 进入备份模式、逐 tablespace 打包、发送 control file 并可选追加 WAL 段 |
| `src/backend/access/transam/xlogfuncs.c` | `pg_backup_start` | 建立会话级备份上下文并调用 WAL 层进入备份模式，返回起始 LSN |
| `src/backend/access/transam/xlogfuncs.c` | `pg_backup_stop` | 结束备份、生成 `backup_label`，返回停止 LSN 与该文件内容 |
| `src/backend/postmaster/pgarch.c` | `pgarch_archiveXlog` | 在自带异常处理下调用归档回调，把单个 WAL 段送到外部存储 |
| `src/backend/postmaster/pgarch.c` | `PgArchiverMain` | archiver 进程入口：信号设置、共享槽登记、加载归档库并进入主循环 |

- `src/backend/postmaster/pgarch.c`：`PgArchiverMain`、`pgarch_MainLoop`、`pgarch_ArchiverCopyLoop`、`pgarch_readyXlog`、`pgarch_archiveXlog`、`pgarch_archiveDone`。
- `src/backend/access/transam/xlogfuncs.c`：`pg_backup_start`、`pg_backup_stop`。
- `src/backend/access/transam/xlog.c`：`do_pg_backup_start`、`do_pg_backup_stop`、`do_pg_abort_backup`、`build_backup_content`。
- `src/backend/backup/basebackup.c`：`SendBaseBackup`、`perform_base_backup`、`sendDir`、`bbsink`（`basebackup.c` 与 `basebackup_sink.c`）。

## 与主核 / AI 的关系


暂无直接对应。

热备份与 WAL 归档是「数据库可以在不停机的情况下做物理备份并恢复到任意时间点」的基础。它依赖的是一条清晰的链：备份模式钉住所需的 WAL → WAL 被送到别处（归档或打包） → 恢复时把数据副本与 WAL 一起用。对自研内核的启发是：备份不是「拷文件」那么简单，需要一种机制来记下「从哪儿开始拷的、之后需要哪些日志」，并确保这些日志在回收之前被安全送走；而这些环节中的每一步都可能失败，所以要有重试、清理和可验证的流程。

## 参考


- [PostgreSQL 文档：连续归档与时间点恢复](https://www.postgresql.org/docs/current/continuous-archiving.html) —— 支撑基础备份加 WAL 归档的恢复模型。
- [PostgreSQL 文档：pg_backup_start / pg_backup_stop](https://www.postgresql.org/docs/current/functions-admin.html) —— 支撑会话级备份模式接口的语义。
- [PostgreSQL 官方源码：basebackup.c](https://github.com/postgres/postgres/blob/master/src/backend/backup/basebackup.c) —— 支撑 BASE_BACKUP 打包流程与一致性处理。
- [PostgreSQL 官方源码：pgarch.c](https://github.com/postgres/postgres/blob/master/src/backend/postmaster/pgarch.c) —— 支撑 `.ready` 状态机、重试与异常处理策略。

- [PostgreSQL 源码：basebackup.c](https://github.com/postgres/postgres/blob/master/src/backend/backup/basebackup.c)
- [PostgreSQL 文档：连续归档与 PITR](https://www.postgresql.org/docs/current/continuous-archiving.html)
- [PostgreSQL 文档：pg_basebackup](https://www.postgresql.org/docs/current/app-pgbasebackup.html)

