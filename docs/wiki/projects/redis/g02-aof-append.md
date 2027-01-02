---
project: redis
feature: aof-append
page_type: feature
schema_version: 2
refs:
  - path: src/aof.c
    symbols: [aofWrite, feedAppendOnlyFile]
---

# AOF 追加日志

<figure class="wiki-viz" data-viz="redis-g02-aof-append" data-kind="flow-chart" data-title="# AOF 追加日志"></figure>

## 一句话职责

`feedAppendOnlyFile` 把一条写命令编码成 RESP 追加进内存 AOF 缓冲，`aofWrite` 把这块缓冲完整地写到 AOF 文件描述符上——AOF 记的是命令本身，重放这些命令即可还原数据集。

## 先讲个场景

一个开着 AOF 的服务：客户端 `SET k v`。`call()` 执行完命令后，命令被登记为要传播（PROPAGATE_AOF）；`propagateNow` 调 `feedAppendOnlyFile(dictid, argv, argc, duration)`——若当前选中的库还没写过，先拼一条 `SELECT`；然后把命令按 RESP 写进 `server.aof_buf`（`*3\r\n$3\r\nSET\r\n$1\r\nk\r\n$1\r\nv\r\n`）。命令返回后，在重新进入事件循环之前 `flushAppendOnlyFile(0)` 把缓冲 `write` 到当前 INCR 文件 `appendonly.aof.3.incr.aof`。`appendfsync everysec` 时 `write` 在命令路径上，`fsync` 交给 BIO 线程每秒一次；`always` 时 `redis_fsync` 就在返回客户端之前做完。若磁盘满导致 `aofWrite` 写不完，缓冲里剩下的字节留着、`aof_last_write_status` 变成 `C_ERR`，服务停止接受写命令，等下次 flush 写成功再恢复。经过一段时间文件变大，`BGREWRITEAOF` 让子进程把当前数据集重写成一个新的 BASE 文件，父进程同时开一个新的 INCR 接着写；子进程退出成功后才 `rename` 并改 manifest 换上去。

另一个常见场景是「开着 AOF 的机器突然掉电」。因为 `everysec` 策略下 `write` 已经把 RESP 命令交给内核页缓存，掉电只可能丢最后约一秒；但内核缓存里的字节不一定按命令边界对齐——如果正好写了一半，下次启动时 `loadSingleAppendOnlyFile` 用 `fread` 读缓冲、发现某条命令缺参数或缺少 `\r\n`，默认策略是**报错退出**；只有开了 `aof-load-truncated` 且这是最后一个文件，才会把文件截到最后一个完整命令（`valid_up_to`）并返回 `AOF_TRUNCATED` 继续启动。重写期间的崩溃更复杂：`BGREWRITEAOF` 会先切出一个新 INCR，父进程继续把新命令写进这个新文件，子进程则把当时的数据集写成一个新 BASE；子进程死后父进程到 `backgroundRewriteDoneHandler` 发现退出码非零，就把临时 BASE 删掉、把新 INCR 里积压的字节清空并删掉它，让旧的 manifest 原样生效。整个过程里 manifest 只在新文件全部改名成功之后才原子替换，所以进程任意时刻崩溃，磁盘上总有一份自洽的「旧 BASE + 旧 INCR 序列」。

## 数据结构长什么样

### manifest 文件

`appendonly.aof.manifest` 是一个纯文本清单，每行一个文件：

```
file appendonly.aof.2.base.rdb seq 2 type b
file appendonly.aof.1.incr.aof seq 1 type h
file appendonly.aof.2.incr.aof seq 2 type h
file appendonly.aof.3.incr.aof seq 3 type i
```

字段成对出现：`file <文件名>`、`seq <序号>`、`type <b|h|i>`，可选 `startoffset <复制偏移>` 与 `endoffset <复制偏移>`。`b` 是 BASE（最多一个，永远在最前）、`h` 是 HISTORY（已淘汰的旧 BASE/INCR，GC 后删除）、`i` 是 INCR（按 seq 递增的若干份，最后一份是当前写入的）。文件头（AOF 目录下 `appendonlydir/`）里的 `server.aof_manifest` 是内存表示：`base_aof_info`（`aofInfo*`）、`incr_aof_list`（`list*`）、`history_aof_list`（`list*`）、`curr_base_file_seq`、`curr_incr_file_seq`、`dirty`。`aofInfo` 是 `{sds file_name; long long file_seq; char file_type; long long start_offset; long long end_offset;}`。持久化走 `persistAofManifest(am)` → `writeAofManifestFile` → 写临时清单文件 + fsync + rename + fsync 目录，成功后 `dirty = 0`。

命名规则（`src/aof.c` 顶部注释）：BASE 为 `<aof_filename>.<seq>.base.rdb`（`aof_use_rdb_preamble` 为真）或 `.base.aof`；INCR 为 `<aof_filename>.<seq>.incr.aof`；临时文件有 `temp-appendonly.aof.incr.aof`、`temp-rewriteaof-<pid>.aof`、`temp-rewriteaof-bg-<pid>.aof`；清单临时文件名 `temp-appendonly.aof.manifest`。

### 三种 fsync 策略与 AOF 状态

`appendfsync` 的三个取值映射到 `src/server.h` 里的常量：`AOF_FSYNC_NO = 0`（交给操作系统）、`AOF_FSYNC_ALWAYS = 1`（每次 flush 后 `redis_fsync` 并在返回客户端前完成）、`AOF_FSYNC_EVERYSEC = 2`（默认；`write` 完成、`fsync` 由 BIO 线程后台每秒一次）。AOF 自身的状态：`AOF_OFF`（未开）、`AOF_ON`（追加中）、`AOF_WAIT_REWRITE`（刚开启等首次重写完成；此时若 `child_type == CHILD_TYPE_AOF` 才把命令写进 `aof_buf`）。


### 为什么 manifest「先写临时文件再改名」

`writeAofManifestFileToDir` 把内容先写到同目录的临时文件（名字见前文的 `temp-appendonly.aof.manifest`），`fflush` 后 `fsync`，再 `rename` 成正式名，最后 `fsyncFileDir`。这份顺序和 RDB 的落盘完全是同一个套路：`rename` 原子地让「清单」这个目录项指向新 inode，读者看到的 manifest 要么是完整的旧版本、要么是完整的新版本。注释还交代了为什么 history 文件不能立即 `unlink`：正在写这份文件的旧子进程或客户端可能还持有它的文件描述符，早删会让这些写到「孤儿 inode」上，所以旧文件先标成 `h`（HISTORY），等 `aofDelHistoryFiles` 在合适时机统一清理。

### 内存里的清单与文件名的序号

`aofInfo` 的字段是 `file_name`、`file_seq`、`file_type`、`start_offset`、`end_offset`；`file_type` 取 `'b'`/`'i'`/`'h'` 三个字符常量，`start_offset`/`end_offset` 是「这份 INCR 从哪个复制偏移开始写、到哪个偏移结束」，记下来是为了 `redis-check-aof` 之类的工具能核对顺序。清单对象 `aofManifest` 有 `base_aof_info`（至多一个）、`incr_aof_list`、`history_aof_list`、`curr_base_file_seq`、`curr_incr_file_seq` 与 `dirty`。每次重写成功：旧的 base 被 `getNewBaseFileNameAndMarkPreAsHistory` 标成 history、序号 `curr_base_file_seq` 自增、新 BASE 取名 `<aof_filename>.<seq>.base.aof|rdb`；`openNewIncrAofForAppend` 则把旧的 incr 全部标成 history、`curr_incr_file_seq` 自增、用 `<aof_filename>.<seq>.incr.aof` 开新文件并 `touchi`/`open` 带 `O_APPEND`。清单的变更都在一份 `aofManifestDup` 出来的副本上做，全部成功后才 `aofManifestFreeAndUpdate` 把指针换过去——这保证了「清单对象」本身也不会处于半改状态。

### 目录布局

`appendonlydir/`（配置项 `appenddirname`）下有：`appendonly.aof.manifest`、若干 `*.base.rdb` 或 `*.base.aof`、若干 `*.incr.aof`，以及重写期间的临时文件 `temp-rewriteaof-bg-<pid>.aof`（子进程写的）、`temp-appendonly.aof.incr.aof`（当 `aof_state` 处于 `AOF_WAIT_REWRITE` 时承接写入的临时 INCR）。旧版本的单文件 `appendonly.aof` 在启动时由 `upgradeAofIfNeeded` 识别并交给 `aofUpgradePrepare` 迁移成「一个 BASE 的 manifest」布局——那一步也是「写临时、改名」的顺序，所以升级过程中崩溃可以重试。`aof_dirname` 缺省时按 `appenddirname` 的配置值，目录不存在时启动会 `dirCreateIfMissing` 建出来。

## 机制是什么


AOF（Append Only File）与 RDB 是两种正交的持久化形态：RDB 记的是某一时刻的数据集切片，AOF 记的是**一条条写命令**。AOF 文件的内容是 RESP 协议的命令流，启动时按同样顺序把这些命令重新执行一遍，数据集就被还原出来。

落盘被切成两段。命令先进入内存缓冲 `server.aof_buf`，真正写文件由 `flushAppendOnlyFile` 统一做。源码注释写明了为什么这样切分：「Since we are required to write the AOF before replying to the client, and the only way the client socket can get a write is entering when the event loop, we accumulate all the AOF writes in a memory buffer and write it on disk using this function just before entering the event loop again.」——因为回复只能在事件循环里写出去，所以 AOF 必须在「再进一次事件循环之前」落盘。

文件组织是多部分 AOF：一个 manifest 记录 base 文件与 incr 文件列表，base 由 rewrite 生成并承载数据集快照形态，incr 是当前持续追加的文件；rewrite 期间新开一个 incr 文件承接写入。

fsync 策略有三档，定义在 `src/server.h`：`AOF_FSYNC_NO`（0）、`AOF_FSYNC_ALWAYS`（1）、`AOF_FSYNC_EVERYSEC`（2），配置项 `appendfsync` 的默认值是 `everysec`。AOF 自身状态也有三档：`AOF_OFF`、`AOF_ON`、`AOF_WAIT_REWRITE`。

本页只讲「追加进缓冲」与「落盘」这条链。命令什么时候被判定为「要写进 AOF」属于命令执行层（a05），快照格式属于 RDB（g01）。

### 为什么 AOF 要先缓冲再落盘

源码注释：Since we are required to write the AOF before replying to the client, and the only way the client socket can get a write is entering when the event loop, we accumulate all the AOF writes in a memory buffer and write it on disk using this function just before entering the event loop again。也就是说命令的回复并不会立即写 socket——它先躺在客户端的输出缓冲里，等下一次进入事件循环才发出去。于是 AOF 把「命令执行完」与「重新进入事件循环」之间这段时间当作窗口：所有在本次事件循环里产生的写命令先 `sdscatlen` 进 `server.aof_buf`，然后在 `beforeSleep` 的 `propagateNow` → `flushAppendOnlyFile` 里一次性 `write` 出去。回复发出去之前 AOF 数据已经（至少）交到了内核的页缓存里——`always` 时还 `fsync` 过。

### 为什么是多部分 AOF

旧式单文件 AOF 在重写时要同时兼顾两部分：旧的增量日志与新的快照。Redis 7 起改为：`appendonlydir/` 里放若干文件，由 manifest 描述它们的角色与顺序。**BASE** 最多一个（重写产出的快照，可以是 RDB 格式或命令流格式），**INCR** 可以有多个（重写期间开新的承接写入；重写失败再重试也会有多个），**HISTORY** 是被新 BASE 取代的旧文件（GC 时删）。读的时候只要按 manifest 的顺序：先 BASE 再 INCR（按 seq 递增），就等价于一份完整的 AOF。这样「重写」从「原地改写一个文件」变成「生成新 BASE + 换 manifest 指针」，旧文件在 manifest 切换之前一直有效，重写失败只需删掉临时文件。

### 三种 fsync 策略与写失败的处理

- `no`：只 `write`，不在 Redis 里调 fsync，掉电可能丢若干秒数据。
- `everysec`（默认）：`write` 在命令路径上，`fsync` 由 BIO 线程每秒一次后台执行。若后台 fsync 还在进行，下一次 `write` 先推迟（最多两秒），避免 `write` 被内核的 fsync 阻塞太久。
- `always`：每条命令的 flush 都在回复前 `redis_fsync`。写或 fsync 失败时直接 `exit(1)`——注释：回复可能已经发给客户端、库的修改也无法回滚，而 always 的契约就是「确认过的写一定在盘上」。

`aofWrite` 把 `write` 的短写、EINTR 都循环处理完；`flushAppendOnlyFile` 拿到不等于缓冲长度的返回值时：记录 errno、限频日志、短写尝试 `ftruncate` 回滚、把缓冲里已写出的前缀切掉、状态置 `C_ERR`（拒绝后续写命令）等下次重试。

### 重写的完整流程

`BGREWRITEAOF` → `rewriteAppendOnlyFileBackground`：先 `flushAppendOnlyFile(1)` 把现有缓冲写完（写不干净就中止），`openNewIncrAofForAppend` 打开新的 INCR 让重写期间的新写入有去处，然后 `redisFork(CHILD_TYPE_AOF)`。子进程在自己的写时复制视图上遍历所有库，把每个键用能重建它的命令写出来（`SET`/`RPUSH`/`SADD`/`ZADD`/`HSET`…），每条命令最多 `AOF_REWRITE_ITEMS_PER_CMD` 个元素；如果 `aof_use_rdb_preamble` 打开，整个 BASE 直接由 `rdbSaveRio` 生成 RDB 格式（重读时先 `rdbLoadRio(..., RDBFLAGS_AOF_PREAMBLE, ...)` 再接着读 RESP）。子进程写 `temp-rewriteaof-bg-<pid>.aof`，成功后 `exitFromChild(0)`。父进程的 `backgroundRewriteDoneHandler` 拿到退出码 0 后：深拷贝 manifest、把旧 BASE 标为 HISTORY 并生成新 BASE 文件名、`rename` 临时文件、把 WAIT_REWRITE 期间的临时 INCR 改名、把旧 INCR 标为 HISTORY（跳过正在写的那份）、`persistAofManifest` 原子替换清单、`aofDelHistoryFiles()` 异步删除、状态从 WAIT_REWRITE 转 AOF_ON。

### 读回

`loadAppendOnlyFiles` 读 manifest → 升序拼出 BASE + INCR 列表 → `startLoading` → 逐个 `loadSingleAppendOnlyFile`：读前 5 字节判断是不是 `REDIS`（RDB 前导）→ 其余按 RESP 逐条解析成 argv，用 `createAOFClient` 建的假客户端（`CLIENT_DENY_BLOCKING`、`CLIENT_ID_AOF`）调用 `cmd->proc` 重放。MULTI 之后的命令入队、EXEC 执行；中途遇到 EOF 或格式错误按 `aof_load_truncated`/`aof_load_corrupt_tail_max_size` 决定截断恢复还是报错。

## 怎么实现的


**追加侧：`feedAppendOnlyFile`。** 入参是目标库号 `dictid`、命令的 argv、参数个数与本命令耗时；开头断言库号合法（要么是 -1，要么落在 `server.dbnum` 范围内）。函数做四件事：

1. **时间戳注解。** `server.aof_timestamp_enabled` 打开时调 `genAofTimestampAnnotationIfNeeded(0)`：只有当「AOF 里当前记录的时间戳」小于「当前 unix 时间」时才生成一行 `#TS:<时间戳>\r\n`。函数注释写明注解格式是 "#TS:${timestamp}\r\n"，并说「TS is short of timestamp and this method could save extra bytes in AOF」；`force` 传 1 时无条件生成，用途是 AOF rewrite 子进程在开头无条件记一次时间戳。生成行的长度有断言上限 `AOF_ANNOTATION_LINE_MAX_LEN`（`src/server.h` 里是 1024）。配置项名是 `aof-timestamp-enabled`，默认关闭。
2. **SELECT 注入。** 若 `dictid` 不是 -1 且与 `server.aof_selected_db` 不同，先拼一条 `*2\r\n$6\r\nSELECT\r\n$<长度>\r\n<库号>\r\n` 追加进同一条缓冲，然后把 `server.aof_selected_db` 更新成新库号。`dictid` 为 -1 的语义是「这条命令不要写 SELECT」。
3. **命令体。** `catAppendOnlyGenericCommand` 按 RESP 写：先写 `*<argc>\r\n`，再对每个参数写 `$<长度>\r\n<字节>\r\n`。参数用 `getDecodedObject` 解码成 sds 后取长度与内容，写完 `decrRefCount` 放回。源码注释在这里点明设计原则：「All commands should be propagated the same way in AOF as in replication. No need for AOF-specific translation.」——AOF 里存的就是复制流里那一条命令，不做二次转换。
4. **进缓冲。** 只有两种状态会真正写进 `server.aof_buf`：`server.aof_state == AOF_ON`，或 `server.aof_state == AOF_WAIT_REWRITE` 且当前有 AOF rewrite 子进程在跑。同时把耗时累加进 `server.aof_cmd_duration`（这是「AOF 重放耗时估计」的输入）。

**追加侧的真实调用方。** `src/server.c` 的 `propagateNow` 是唯一调用点，条件是 `server.aof_state != AOF_OFF` 且传播目标带 `PROPAGATE_AOF` 位。命令本身何时被登记为要传播，属于命令执行层（a05），本页不重述。

**落盘侧：`flushAppendOnlyFile`。** 它不是本页的 refs 符号，但它是 `aofWrite` 的唯一调用者，逻辑必须交代清楚，否则 `aofWrite` 的返回语义无处安放。

- **空缓冲的分支。** `sdslen(server.aof_buf) == 0` 时不是简单返回：如果「已请求 fsync 的偏移」等于「当前 incr 文件大小」，说明数据都已落盘，此时把 `fsynced_reploff_pending` 推进到 `server.master_repl_offset`——注释解释这是为了避免 `WAITAOF` 挂住：模块用 `RM_Call` 加 `NO_AOF` 标志时复制偏移会前进，但 AOF 侧没有理由调 fsync，`WAITAOF` 可能等在一个只传播给副本、根本没进 AOF 的偏移上。否则，`everysec` 模式下距上次 fsync 超过 1000 毫秒且没有 fsync 在飞行中，就走 `try_fsync`；`always` 模式无条件走 `try_fsync`（注释说这一支也覆盖了「策略从 everysec 改成 always」的情况）。
- **推迟写入。** `everysec` 且 `force` 为 0 时，如果后台 fsync 还在进行中就推迟这次写：第一次推迟记下 `server.aof_flush_postponed_start = server.mstime`；两秒内再被调用就继续推迟；超过两秒则不再等，`server.aof_delayed_fsync` 加一并照写，同时打一条 NOTICE「Asynchronous AOF fsync is taking too long (disk is busy?). Writing the AOF buffer without waiting for fsync to complete, this may slow down Redis.」
- **真正写。** `aofWrite(server.aof_fd, server.aof_buf, sdslen(server.aof_buf))` 前后套 `latencyStartMonitor` / `latencyEndMonitor`，耗时按场景记成三个延迟事件之一：后台 fsync 在飞行中记 `"aof-write-pending-fsync"`，有活跃子进程记 `"aof-write-active-child"`，两者都没有记 `"aof-write-alone"`；此外还统一记一条 `"aof-write"`。写成功后 `server.aof_flush_postponed_start` 清零。写之前还有一条调试用的休眠：`server.aof_flush_sleep` 非零时先 `usleep`，这个值由 `DEBUG SLEEP` 设置，注释说是给测试用的。
- **短写与写失败。** 写出的字节数与缓冲长度不等时分两种：`aofWrite` 返回 -1 说明是写失败（errno 保留），记 `server.aof_last_write_errno = errno`；否则是短写，先用 `ftruncate(server.aof_fd, server.aof_last_incr_size)` 把这次写出的半截内容截掉——源码注释说截不掉就会在下次启动时拒绝加载这个 AOF——截成功则把 `nwritten` 置成 -1，失败只打一条 WARNING；`server.aof_last_write_errno` 记为 `ENOSPC`。错误日志按 `AOF_WRITE_LOG_ERROR_RATE`（源码里是 30 秒）限频。
- **错误后的两条路。** `always` 策略直接 `exit(1)`，注释说得很直接：回复已经在输出缓冲里、数据集改动也无法回滚，与用户有「已确认的写已同步到盘」的契约，所以只能退出。其他策略则把 `server.aof_last_write_status` 置为 `C_ERR`（注释说这是为了「stop accepting writes as long as the error condition is not cleared」），把没写出去的部分留在缓冲里（用 `sdsrange` 裁掉已写出的前缀），然后返回，下次调用再试。写入被拒的判定在 `src/server.c` 的 `writeCommandsDeniedByDiskError`：`aof_state` 不为 OFF 且 `aof_last_write_status == C_ERR`（或后台 fsync 的状态是错误）时返回 `DISK_ERROR_TYPE_AOF`，命令预检据此拒绝写命令。恢复路径是 `src/server.c` 的 cron 里每 1000 毫秒重试一次 `flushAppendOnlyFile(0)`；写成功后 `aof_last_write_status` 会被改回 `C_OK` 并打一条 NOTICE「AOF write error looks solved, Redis can write again.」
- **缓冲的复用。** 写成功后 `aof_current_size` 与 `aof_last_incr_size` 加上本次写出的字节数。缓冲本身尽量复用：空闲空间够大（`sdslen` 加 `sdsavail` 小于 4000）就 `sdsclear` 清空复用，否则释放并重建一个空的（源码注释说这个 4000 的上限来自 sds 的 4KB 分配档位减去一些开销，本身是任意的）。
- **fsync。** `try_fsync` 段：配置 `no-appendfsync-on-rewrite` 打开且有活跃子进程时直接返回不 fsync；`always` 策略调 `redis_fsync`（注释说 Linux 下它是 `fdatasync()`，为了不刷元数据），失败就 `exit(1)`，成功后更新 `aof_last_incr_fsync_offset`、`aof_last_fsync`，并把 `fsynced_reploff_pending` 推进到当前复制偏移；`everysec` 策略在距上次 fsync 超过 1000 毫秒且当前没有 fsync 在飞行中时，调 `aof_background_fsync` 把 fsync 交给后台 bio 线程——这就是「everysec」的实现方式。
- **后台 fsync 在飞行中的判定。** `aofFsyncInProgress` 查的是 `bioPendingJobsOfType(BIO_AOF_FSYNC) != 0`，也就是 bio 线程队列里有没有待做的 AOF fsync 任务。

**`aofWrite` 本身。** 它是 `write(2)` 的重试封装：循环写直到写完，`errno == EINTR` 直接重试；写失败时返回「已写出的字节数」（一个字节都没写成就返回 -1）。返回已写字节数而不是一律 -1 是关键——调用方靠它区分「完全没写出去」与「写了一半」，前者是错误，后者是短写，可以尝试用 `ftruncate` 收拾。函数头注释解释了为什么对块设备也要重试短写：「normally if the first call is short, there is a end-of-space condition, so the next is likely to fail. However apparently in modern systems this is no longer true, and in general it looks just more resilient to retry the write.」

**多部分 AOF 与文件切换。** `openNewIncrAofForAppend` 在 rewrite 时打开新的 incr 文件：`AOF_WAIT_REWRITE` 状态下先开一个临时 incr 文件承接写入，事后由 rewrite 收尾流程改名并写进 manifest；`AOF_ON` 状态下则复制一份 manifest、算出新 incr 文件名、打开文件并把 manifest 同步持久化，然后才替换 `server.aof_fd`。旧 fd 走 `aof_background_fsync_and_close`（后台 fsync 之后关闭）。注释明确说「开新文件」与「持久化 manifest」这两步是原子的，任一步失败整体回滚。

**开关路径。** `startAppendOnly` 把状态置为 `AOF_WAIT_REWRITE` 再触发后台 rewrite；有别的后台任务在跑或正在事务里时只置 `server.aof_rewrite_scheduled = 1` 推迟执行。`stopAppendOnly` 先 `flushAppendOnlyFile(1)` 强制落盘并 fsync，再关 fd、把状态置回 `AOF_OFF`、清空缓冲。注意 `startAppendOnly` 开头会显式忽略上一次的错误状态（`aof_last_write_status` 与后台 fsync 的状态），日志写的是「AOF reopen, just ignore the last error.」

**退化路径与真实调用方。** `flushAppendOnlyFile` 的调用点：`src/server.c` 的 `beforeSleep`（每轮事件循环睡前，force 为 0）、`src/server.c` 的 cron（推迟刷盘时 force 为 0；写失败后每 1000 毫秒重试一次，force 为 0）、`src/aof.c` 的 `stopAppendOnly`（force 为 1）、`src/aof.c` 的 `rewriteAppendOnlyFileBackground`（force 为 1）、`src/aof.c` 的备份封存路径（force 为 1）。rewrite 前那次强制刷盘带一条明确的放弃条件：缓冲没清空就拒绝这次 rewrite——源码注释说，如果缓冲里还有没写出去的命令就换新文件，这些命令会在新文件里再写一遍，重放时就会被执行两次，而部分写还可能让一条命令跨在两个文件之间。

### 清单的读写与切换

**写出。** `getAofManifestAsString(am)` 依次 `aofInfoFormat`：BASE、HISTORY 列表、INCR 列表。每行 `"file %s seq %lld type %c"`（文件名需要转义时用 `sdscatrepr`），有 `start_offset != -1` 时再跟 `startoffset`（以及 `endoffset != -1` 时的 endoffset）。`writeAofManifestFileToDir`：打开临时清单 `temp-appendonly.aof.manifest`，循环 `write`（EINTR 重试），`redis_fsync`，`rename` 到正式名，`fsyncFileDir`；任一步失败 `bg_unlink` 临时文件并返回 C_ERR。`persistAofManifest(am)`：`am->dirty == 0` 直接 C_OK；否则格式化、写、成功后清 dirty。

**读入。** `aofLoadManifestFromFile(am_filepath)`：逐行 `fgets`（行长上限 `MANIFEST_MAX_LINE = 1024`，无换行的长行报错）；`#` 注释跳过；`sdstrim` + `sdssplitargs`；要求 `argc >= 6 && argc % 2 == 0`；成对匹配 `file`/`seq`/`type`/`startoffset`/`endoffset`，未知键忽略（留扩展）；`file_name` 必须是 basename；`file_type` 只能是 `b`/`h`/`i`；多个 BASE 报「Found duplicate base file information」；多个 INCR 必须 seq 递增（`file_seq <= maxseq` 报 non-monotonic）；缺字段报 Invalid；任何错误打 FATAL 日志后 `exit(1)`。成功时设置 `curr_base_file_seq`/`curr_incr_file_seq`。

**改动。** `getNewBaseFileNameAndMarkPreAsHistory(am)`：旧 `base_aof_info`（若有）`file_type = AOF_FILE_TYPE_HIST` 并 `listAddNodeHead(history_aof_list)`；新 BASE 名 `%s.%lld%s%s`（`++curr_base_file_seq`、后缀 `.base`、格式 `.rdb` 或 `.aof`）；`dirty = 1`。`getNewIncrAofName(am, start_reploff)`：`++curr_incr_file_seq`，名 `%s.%lld.incr.aof`，带 `start_offset = start_reploff`，`listAddNodeTail(incr_aof_list)`，`dirty = 1`。`markRewrittenIncrAofAsHistory(am)`：从尾向前遍历 `incr_aof_list`，`aof_fd != -1` 时跳过最后一个（当前写入的），其余 `aofInfoDup` 成 HIST 加进 history 表头并从 incr 表摘除；`dirty = 1`。

### 追加与落盘的代码路径

`feedAppendOnlyFile` 的 4 步见视图。`catAppendOnlyGenericCommand` 用 `getDecodedObject(argv[j])` 解码每个参数为 sds（整数编码的对象转成字符串），逐段 `sdscatlen`。`genAofTimestampAnnotationIfNeeded(force)`：`if (force || server.aof_cur_timestamp < server.unixtime) { aof_cur_timestamp = force ? time(NULL) : server.unixtime; ts = sdscatfmt(sdsempty(), "#TS:%I\r\n", ...); }`；断言长度 ≤ `AOF_ANNOTATION_LINE_MAX_LEN`（1024）。

`flushAppendOnlyFile(force)`：`aofFlushFaultInjection(force)`（测试用的 DEBUG `AOF-FLUSH-FORCE-*`，返回 1 则直接放弃，不碰 AOF 文件）→ 空缓冲分支（见视图）→ `AOF_FSYNC_EVERYSEC` 时 `sync_in_progress = aofFsyncInProgress()` → `EVERYSEC && !force && sync_in_progress` 的推迟逻辑 → `aof_flush_sleep` 的测试延迟 → `aofWrite(fd, aof_buf, len)` → 延迟样本（`aof-write-pending-fsync` / `aof-write-active-child` / `aof-write-alone` / `aof-write`）→ 清 `aof_flush_postponed_start` → 短写/错误处理 → 成功时更新 `aof_current_size`/`aof_last_incr_size` 与缓冲复用 → `try_fsync`。

`aofWrite(fd, buf, len)`：循环 `write`，`nwritten < 0` 时 EINTR 继续，否则返回已写总数或 -1；`len -= nwritten; buf += nwritten; totwritten += nwritten`；返回 `totwritten`。

`try_fsync`：`aof_no_fsync_on_rewrite && hasActiveChildProcess()` → return；`ALWAYS` → `redis_fsync(aof_fd)` 失败 `exit(1)`，更新 `aof_last_incr_fsync_offset = aof_last_incr_size`、`aof_last_fsync = mstime`、`atomicSet(fsynced_reploff_pending, master_repl_offset)`；`EVERYSEC && mstime - aof_last_fsync >= 1000` → 若 `!sync_in_progress` 则 `aof_background_fsync(aof_fd)` 并更新 `aof_last_incr_fsync_offset`；`aof_last_fsync = mstime`。

### 重写子进程与父进程

`rewriteAppendOnlyFileRio(rio)`：写 `#TS` 注解（`force=1`）、`rewriteFunctions`、逐库 `SELECT`、逐键 `rewriteObject(aof, &key, o, j, expiretime)`（对象按类型生成命令：列表 `RPUSH`/`RPOP`、集合 `SADD`、有序集合 `ZADD`、哈希 `HSET`/`HMSET`、流 `XADD`/`XSETID`/`XGROUP`…，批量命令最多 `AOF_REWRITE_ITEMS_PER_CMD` 个元素）。`rewriteAppendOnlyFile(filename)`：临时文件 `temp-rewriteaof-<pid>.aof`；`rioInitWithFile`；`aof_rewrite_incremental_fsync` 时 `rioSetAutoSync(REDIS_AUTOSYNC_BYTES)` + `rioSetReclaimCache`；`startSaving(RDBFLAGS_AOF_PREAMBLE)`；`aof_use_rdb_preamble` 时 `rdbSaveRio(SLAVE_REQ_NONE, &aof, &error, RDBFLAGS_AOF_PREAMBLE, NULL)` 否则 `rewriteAppendOnlyFileRio(&aof)`；`fflush`/`fsync`/`reclaimFilePageCache`/`fclose`/`rename`/`stopSaving(1)`。

`rewriteAppendOnlyFileBackground`：`hasActiveChildProcess()` 或 `backup_state` 在快照/增量中 → 返回 C_ERR；`dirCreateIfMissing(aof_dirname)`；`aof_selected_db = -1`；`flushAppendOnlyFile(1)`；若 `sdslen(aof_buf) != 0` → 中止并记失败；`openNewIncrAofForAppend()`；`AOF_WAIT_REWRITE` 时 `bioDrainWorker(BIO_AOF_FSYNC)` 并初始化 `fsynced_reploff_pending`；`stat_aof_rewrites++`；`redisFork(CHILD_TYPE_AOF)`：子进程 `redisSetProcTitle("redis-aof-rewrite")`、`snprintf(tmpfile, "temp-rewriteaof-bg-%d.aof", getpid())`、`rewriteAppendOnlyFile(tmpfile)` 成功 `sendChildCowInfo` + `exitFromChild(0)`，否则 `exitFromChild(1)`；父进程记 `aof_rewrite_time_start = time(NULL)`、把 `aof_cmd_duration` 存进 `aof_cmd_duration_at_rewrite` 后归零。

`openNewIncrAofForAppend`：`aof_state == AOF_OFF` 返回 C_OK；`AOF_WAIT_REWRITE` → `getTempIncrAofName()` + 记 `tempIncAofStartReplOffset`；否则 `temp_am = aofManifestDup(server.aof_manifest)`、`getNewIncrAofName(temp_am, server.master_repl_offset)`；`open(..., O_WRONLY|O_TRUNC|O_CREAT, 0644)`；`temp_am` 时 `persistAofManifest(temp_am)`；`aof_background_fsync_and_close(old fd)`；`server.aof_fd = newfd`、`aof_last_incr_size = 0`、`aof_last_incr_fsync_offset = 0`；`aofManifestFreeAndUpdate(temp_am)`。

`backgroundRewriteDoneHandler(exitcode, bysignal)` 的成功分支见视图；失败分支 `aof_lastbgrewrite_status = C_ERR`、`stat_aofrw_consecutive_failures++`、日志（exitcode 或 signal；SIGUSR1 是白名单的「主动杀」不算失败）；`cleanup`：`aofRemoveTempFile(child_pid)` 删 `temp-rewriteaof-bg-<pid>.aof` 与 `temp-rewriteaof-<pid>.aof`；`AOF_WAIT_REWRITE` 时清空 `aof_buf`、删临时 INCR；恢复/清零 `aof_cmd_duration`；`aof_rewrite_time_last = now - aof_rewrite_time_start`；若仍是 WAIT_REWRITE 且 `aof_enabled` 则重新 `aof_rewrite_scheduled = 1`；最后 `backupHandleSnapshotDone()` 或 `backupHandleSnapshotFailed(...)`。

### 加载与截断

`loadSingleAppendOnlyFile`：`fopen` 失败按 `errno == ENOENT` 区分 `AOF_NOT_EXIST` 与 `AOF_OPEN_ERR`；`st_size == 0` → `AOF_EMPTY`；`posix_fadvise(POSIX_FADV_SEQUENTIAL)`；暂设 `server.aof_state = AOF_OFF`；`createAOFClient()` 建假客户端并切 `server.current_client`/`executing_client`；读 `sig[5]` 若为 `REDIS` → `fseek 0` + `rioInitWithFile` + `rdbLoadRio(&rdb, RDBFLAGS_AOF_PREAMBLE, NULL)`（期间 `active_defrag_paused++`）；否则 `fseek 0`。循环：`if (!(loops++ % 1024)) { loadingIncrProgress(...); processEventsWhileBlocked(); processModuleLoadingProgressEvent(1); }`；`fgets` 读行（EOF 则 break）；`buf[0] == '#'` 跳过；`buf[0] != '*'` → `fmterr`；`argc = atoi(buf+1)`（<1 或溢出 → fmterr）；对每个参数读 `$<len>` 行、`sdsnewlen(SDS_NOINIT, len)` + `fread`、读 2 字节 CRLF；`lookupCommand`（未知 → AOF_FAILED）；`multiCommand` 时记 `valid_before_multi = valid_up_to`；`CLIENT_MULTI` 且非 EXEC → 造 `pendingCommand`、`addPendingCommand`、`queueMultiCommand(fakeClient, cmd->flags)`，否则 `cmd->proc(fakeClient)`；断言无回复、无阻塞；`freeClientArgv`；`aof_load_truncated || aof_load_corrupt_tail_max_size` 时 `valid_up_to = ftello(fp)`；`rdb_key_save_delay`/`key_load_delay` 是测试延迟。

EOF 处若假客户端还在 `CLIENT_MULTI` → `valid_up_to = valid_before_multi; goto uxeof;`。`uxeof`：`aof_load_truncated` 为真 → `truncateAppendOnlyFile(aof_filepath, valid_up_to)`（`truncate` 后 `lseek(fd, 0, SEEK_END)`）成功则 `AOF_TRUNCATED` 走 `loaded_ok`；否则日志提示 `redis-check-aof --fix`。`fmterr`：`aof_load_corrupt_tail_max_size && st_size - valid_up_to < 阈值` → 同样截断返回 `AOF_BROKEN_RECOVERED`；否则 `AOF_FAILED`。`cleanup`：`firePostExecutionUnitJobs`、`freeClient(fakeClient)`、恢复 `current_client/executing_client`、`dup(fileno(fp))` 后 `fclose`、`bioCreateCloseJob(fd, 0, 1)` 后台回收页缓存、释放路径、返回 `ret`。`loadAppendOnlyFiles` 里只有 `last_file`（最后一个）的 `AOF_TRUNCATED`/`AOF_BROKEN_RECOVERED` 被接受，否则改判 `AOF_FAILED`；INCR 的空文件改判 `AOF_OK`；`stopLoading(ret == AOF_OK || ret == AOF_TRUNCATED)`。

### 开关与状态

`stopAppendOnly`：断言非 OFF；`aof_fd != -1` 时 `flushAppendOnlyFile(1)` + `redis_fsync` + close；`updateCurIncrAofEndOffset()`；`aof_fd = -1`、`aof_selected_db = -1`、`aof_state = AOF_OFF`、清 `aof_cmd_duration`、`aof_cmd_duration_at_rewrite`、`aof_rewrite_scheduled`、`aof_last_incr_size`、`aof_last_incr_fsync_offset`、`fsynced_reploff = -1`、`fsynced_reploff_pending = 0`；`killAppendOnlyChild()`；清空缓冲；`backupSetFailed("appendonly is stopped")`。

`startAppendOnly`：`aof_state = AOF_WAIT_REWRITE`；有别的活跃子进程或在 EXEC 里 → `aof_rewrite_scheduled = 1`；否则若已有 AOF 子进程先 `killAppendOnlyChild()`，再 `rewriteAppendOnlyFileBackground()`（失败回 AOF_OFF 并返回 C_ERR）；重置 `aof_last_fsync`；若之前 BIO fsync 或写错误状态是 C_ERR，日志并清成 C_OK。`applyAppendOnlyConfig` 依据 `aof_enabled` 与当前状态调用 `stopAppendOnly()` 或 `startAppendOnlyWithRetry()`（最多 10 次、每次 sleep 1 秒，失败 `exit(1)`）。

## 一次操作里数据怎么变

### 一次 `SET k v` 从命令到磁盘

1. 命令在 `call()` 中执行完，被 `propagatePendingCommands` 归入 `PROPAGATE_AOF` 这个传播目标。在事件循环末尾（`beforeSleep` 再入事件循环之前）调用 `propagateNow`；它检查 `server.aof_state != AOF_OFF` 且目标带 `PROPAGATE_AOF` 位，然后 `feedAppendOnlyFile(dictid, argv, argc, duration)`。
2. `feedAppendOnlyFile`：`dictid` 是这条命令作用的库（比如 0）；本地缓冲 `buf = sdsempty()`。`aof_timestamp_enabled` 打开且 `server.unixtime > aof_cur_timestamp` → `genAofTimestampAnnotationIfNeeded(0)` 生成 `#TS:<秒>\r\n` 追加；`dictid != -1 && dictid != aof_selected_db`（当前缓存是 -1 或别的库）→ 拼 `*2\r\n$6\r\nSELECT\r\n$1\r\n0\r\n`；`aof_selected_db = 0`。`catAppendOnlyGenericCommand(buf, 3, argv)` 写 `*3\r\n`，再依次为每个参数写 `$<len>\r\n` + 字节 + `\r\n`。`aof_state == AOF_ON` → `server.aof_buf = sdscatlen(aof_buf, buf, sdslen(buf))`，`aof_cmd_duration += duration`。
3. 回到事件循环前 `flushAppendOnlyFile(0)`：缓冲非空；`everysec` 且没有 fsync 在飞 → 直接调 `aofWrite(server.aof_fd, aof_buf, len)`。`aofWrite` 循环 `write`，遇 EINTR 继续，写满全部字节后返回 `nwritten`。`nwritten == sdslen(aof_buf)` → `aof_current_size += nwritten`、`aof_last_incr_size += nwritten`；缓冲够小就 `sdsclear` 复用，否则换新的 `sdsempty()`。
4. `try_fsync`：`appendfsync everysec` 且 `mstime() - aof_last_fsync >= 1000` → `aof_background_fsync(fd)`（进 BIO 的 fsync 队列，不等待完成），`aof_last_incr_fsync_offset = aof_last_incr_size`，`aof_last_fsync = now`。`appendfsync always` → `redis_fsync(fd)`（Linux 上是 `fdatasync`），失败 `exit(1)`，成功更新 fsynced_reploff_pending。`NO` → 什么都不做。
5. 若 fsync BIO 还在跑而 `flushAppendOnlyFile(0)` 又被调用：第一次推迟记 `aof_flush_postponed_start = now`；两秒内继续推迟；超过两秒 → `aof_delayed_fsync++`、打 NOTICE、照样 `aofWrite`。
6. `write` 返回 `-1`（ENOSPC）或短写：`aof_last_write_errno` 记录 errno、日志限频（`AOF_WRITE_LOG_ERROR_RATE = 30` 秒一条）；短写尝试 `ftruncate(fd, aof_last_incr_size)` 回滚到写之前，成功就把 `nwritten` 视作 -1。`ALWAYS` 策略 → `exit(1)`；其余 → `aof_last_write_status = C_ERR`（后续写命令被拒绝），把已成功写的部分从 `aof_buf` 头部 `sdsrange` 掉，下轮再 flush。

### 一次 BGREWRITEAOF 的切换

1. `BGREWRITEAOF` 命令 → `bgrewriteaofCommand`：已有 AOF 子进程在跑 → 报「already in progress」；有别的活跃子进程或在 EXEC 里 → `aof_rewrite_scheduled = 1` 回「scheduled」；否则 `rewriteAppendOnlyFileBackground()`。
2. `rewriteAppendOnlyFileBackground`：`server.aof_selected_db = -1`；`flushAppendOnlyFile(1)` 强制把缓冲写完（写不干净就中止重写，`aof_lastbgrewrite_status = C_ERR`，`stat_aofrw_consecutive_failures++`）；`openNewIncrAofForAppend()` 在一份旧 manifest 的深拷贝上 `getNewIncrAofName`、`open` 新 INCR 文件（AOF_ON 时持久化新 manifest 并换 fd；WAIT_REWRITE 时用临时名 `temp-appendonly.aof.incr.aof`、记 `tempIncAofStartReplOffset`）；然后 `redisFork(CHILD_TYPE_AOF)`。子进程 `rewriteAppendOnlyFile("temp-rewriteaof-bg-<pid>.aof")`；父进程复位 `aof_cmd_duration` 并返回。
3. 子进程里：写 `#TS` 注解（force=1）、`rewriteFunctions`、逐库写 `SELECT <db>` 再逐键 `rewriteObject`（每类对象生成重建它的命令，如 `RPUSH`/`SADD`/`ZADD`，每条命令最多 `AOF_REWRITE_ITEMS_PER_CMD` 个元素）；若 `aof_use_rdb_preamble` 为真则整个 BASE 用 `rdbSaveRio(..., RDBFLAGS_AOF_PREAMBLE, ...)` 写；`fflush`、`fsync`、`fclose`、`rename` 到 `temp-rewriteaof-bg-<pid>.aof`；`exitFromChild(0)`。
4. 父进程 `backgroundRewriteDoneHandler(0, 0)`：`temp_am = aofManifestDup(server.aof_manifest)`；`getNewBaseFileNameAndMarkPreAsHistory(temp_am)` 把旧 BASE 挪到 HISTORY 并产生新 BASE 名 `<aof_filename>.<seq>.base.rdb`；`rename("temp-rewriteaof-bg-<pid>.aof", 新 BASE 路径)`；若 `aof_state == AOF_WAIT_REWRITE` 再把临时 INCR 改名为新 INCR；`markRewrittenIncrAofAsHistory(temp_am)`（跳过当前正在写的那份 INCR）；`persistAofManifest(temp_am)` → `aofManifestFreeAndUpdate(temp_am)` → `aofDelHistoryFiles()`（BIO 里删旧文件）→ `aof_lastbgrewrite_status = C_OK` → 若原状态是 WAIT_REWRITE 转 AOF_ON。
5. 读出时：启动 `loadAppendOnlyFiles` 先 BASE 后按 seq 递增的 INCR 逐个 `loadSingleAppendOnlyFile`：文件开头 5 字节若是 `REDIS` 就用 `rdbLoadRio(..., RDBFLAGS_AOF_PREAMBLE, NULL)` 读前导；其余按行 RESP 解析成 `argv` 交给假客户端 `cmd->proc` 执行；只有最后一个文件允许被截断（`aof_load_truncated` → 截到 `valid_up_to` 返回 `AOF_TRUNCATED`）。

### 一条命令在缓冲里的生死

`feedAppendOnlyFile` 拼好命令后做的最后一件事是 `server.aof_buf = sdscatlen(server.aof_buf, buf, sdslen(buf))`，并累计 `server.aof_cmd_duration`（用于估算写盘耗时、决定是否触发重写）。随后 `flushAppendOnlyFile` 在回到事件循环前被调用：它先看 `server.aof_state` 与 `server.aof_fd`，拿 `sdslen(server.aof_buf)` 作要写的长度；若是 `always` 或 `no`，写完直接 `redis_fsync` 或不动；若是 `everysec` 且距上次 `aof_last_fsync` 已超过 1 秒，则 `aof_background_fsync` 把 fsync 排进 BIO 队列。写成功之后 `server.aof_buf = sdsrange(server.aof_buf, nwritten, -1)` 把已写部分砍掉，`server.aof_current_size`、`server.aof_last_incr_size` 与 `server.aof_fsync_offset` 往前推；如果写失败且 `nwritten > 0`（短写），同样先 `sdsrange` 掉已写的，把余下留到下一次。于是缓冲里永远只有「还没落盘的字节」，这既让写失败可以恢复，也让 `AOF_WAIT_REWRITE` 下的缓冲在重写失败时能被整块丢弃。


## 边界与常见误解

1. **「AOF 记的是数据」——不是，记的是写命令。** 文件内容是一条条 RESP 写命令，启动时用「假客户端」把命令重新执行一遍来还原数据集；RDB 才是数据切片。
2. **「AOF 里的命令会做 AOF 专用的改写」——不会。** 注释：All commands should be propagated the same way in AOF as in replication. No need for AOF-specific translation。AOF 用的是复制流里同一条命令。
3. **「每条命令都要写 SELECT」——不一定。** `feedAppendOnlyFile` 只在 `dictid != -1` 且与 `server.aof_selected_db` 不同时才注入 `SELECT` 并更新缓存；`dictid == -1` 表示这条命令不要写 SELECT。重写前把 `aof_selected_db` 置 -1，强制下一次写入带上 SELECT。
4. **「fsync 在客户端拿到回复之前完成」——取决于策略。** `appendfsync always` 在回复前 `redis_fsync`（Linux 上是 `fdatasync`）；`everysec` 的 `write` 在命令路径上而 `fsync` 由 BIO 线程后台做；`no` 完全交给操作系统。注释：`write` 完成只保证进了内核页缓存，掉电可能丢。
5. **「everysec 时 write 永远不会被耽搁」——会推迟。** 后台 fsync 进行中且 `force == 0` 时 `flushAppendOnlyFile` 先推迟，`aof_flush_postponed_start` 记时间；超过 2 秒不再等，`aof_delayed_fsync++` 并打 NOTICE 照写。
6. **「aofWrite 返回 -1 时缓冲就丢了」——不会。** 短写或 -1 时 `aof_last_write_status = C_ERR`（停止接受写命令），已写部分从 `aof_buf` 头部 `sdsrange` 掉，剩余留在缓冲里等下次 flush；写成功恢复 C_OK 并打日志。`appendsync always` 是唯一的例外：写失败直接 `exit(1)`（无法回滚，回复已可能发出）。
7. **「AOF 文件就是一个 appendonly.aof」——多部分 AOF 时代不是。** 由 `appendonlydir/` 下的 manifest 描述 BASE/INCR/HISTORY 文件；文件名形如 `appendonly.aof.<seq>.base.rdb`、`appendonly.aof.<seq>.incr.aof`。旧单文件 `appendonly.aof` 会在启动时被 `upgradeAofIfNeeded` 升成单 BASE 的 manifest。
8. **「manifest 写坏了能自动修」——不能。** `aofLoadManifestFromFile` 对空清单、超长行、字段错、多个 BASE、INCR 序号非递增、带路径的文件名都直接打日志并 `exit(1)`。
9. **「中间某个 AOF 文件被截断还能继续加载」——不行。** 只有**最后一个**文件允许 `AOF_TRUNCATED` / `AOF_BROKEN_RECOVERED`；非最后一份截断或损坏都是致命错误（日志：the truncated file is not the last file）。
10. **「重放时阻塞命令会卡住」——不会。** `createAOFClient` 把假客户端标成 `CLIENT_DENY_BLOCKING`：注释说 AOF 客户端阻塞会导致死锁（可能没人唤醒）、且破坏命令顺序。
11. **「重放时 MULTI 里的命令会逐条执行」——不会。** 假客户端在 `CLIENT_MULTI` 状态下把命令 `queueMultiCommand`，等 `EXEC` 才执行；读到 EOF 时仍在 MULTI 里 → 回滚到 `valid_before_multi` 并截断。
12. **「截断是默认打开的，可以随便丢尾巴」——`aof-load-truncated` 默认 yes，但只截到最后一个完整命令的 `valid_up_to`；** 若残留不是「短读」而是明显格式错误（`fmterr`），只有开了 `aof-load-corrupt-tail-max-size` 且残留小于阈值才截，否则报错并建议 `redis-check-aof --fix`。
13. **「AOF 能随时打开，打开前不用重写」——运行时开启走 `AOF_WAIT_REWRITE`。** `startAppendOnly` 置状态后等一次 `BGREWRITEAOF` 完成才转 `AOF_ON`；期间有别的子进程或正在 EXEC 就记 `aof_rewrite_scheduled` 稍后重试，失败回 `AOF_OFF`。
14. **「重写期间新写入会丢」——不会。** 重写开始前 `openNewIncrAofForAppend` 就打开新的 INCR 文件承接写入；重写成功后旧 BASE 与除当前 INCR 外的旧 INCR 才被标为 HISTORY 并删除。
15. **「`aof-flush-sleep`、`aof-timestamp-enabled` 之类是正式功能」——`aof-timestamp-enabled` 会写 `#TS:<秒>\r\n` 注解（默认关闭），重放时 `#` 开头的行被跳过；`aof-flush-sleep`/`aof-flush-force-*` 属于测试用的延迟/故障注入。**

## 关键取舍


**源码事实：** AOF 存命令而不是数据，重放即还原。**源码事实：** 命令先进内存缓冲、由事件循环睡前统一落盘。**源码事实：** fsync 策略三档，`always` 下写失败直接退出进程，`everysec` 下后台 fsync 最多被推迟两秒。**源码事实：** `aofWrite` 返回已写字节数，让调用方能区分短写与完全失败，并用 `ftruncate` 把半截内容截掉。**源码事实：** 写失败后 AOF 进入错误状态，`writeCommandsDeniedByDiskError` 据此拒绝写命令。**源码事实：** AOF 里存的命令与复制流里的是同一条，源码注释明确说不需要为 AOF 做单独转换。**源码事实：** rewrite 换文件前必须先把缓冲清空，否则命令会被写两遍。**源码事实：** `everysec` 的 fsync 由 bio 后台线程执行，主线程不阻塞。

**架构推论：** 「记命令」把持久化成本从「与数据集大小成正比」变成「与写命令条数成正比」，代价是同样数据量下 AOF 往往比 RDB 大，且重放耗时与写命令条数成正比而不是与数据量成正比。**架构推论：** 内存缓冲加睡前统一落盘把 N 次 `write` 系统调用合成 1 次，代价是落盘延迟被推到命令回复之前的那一轮事件循环，`appendfsync=always` 时这段延迟直接加在命令延迟上。**架构推论：** `always` 写失败就退出，是把「已确认的写」当成不可撤销的承诺，代价是一次磁盘故障会变成一次服务中断；`everysec` 则把同样的风险转成「最多丢一秒的写」。**架构推论：** 把 fsync 放进 bio 线程让主线程不被磁盘拖住，但 `everysec` 语义因此只是「后台线程每秒做一次」而不是「每秒一定完成」，磁盘繁忙时会滑到两秒以上。**架构推论：** AOF 与复制流共用同一种命令表示，使一条写命令的持久化路径只有一条，少了一处可能出错的地方；代价是无法表达「与复制不同的内容」，像 Lua 的 `redis.set_repl()` 这类传播限制会同时作用在 AOF 上。主核的多模态写入若要做类似的写前日志，日志粒度（一条写请求 vs 一个页）会直接决定重放成本——主核更适合页级日志而不是命令级日志。

### 为什么 AOF 用命令流而不是快照

RDB 快照重放快，但只代表某一时刻的完整数据集。AOF 记录每一条写命令，天生可以「增量追加」到文件尾——不需要每次持久化都重写整份数据；同时读出来重放就是命令执行，语义天然与运行时一致（包括 Lua 脚本效果、过期命令转化为 DEL 这类传播改写）。代价是文件体积大（同一条命令的每个参数都带 RESP 头）、启动重放慢（要重新执行命令），所以要周期性 `BGREWRITEAOF` 把历史压缩成当前状态的快照。

### 为什么把 fsync 从 write 策略里拆出来

`everysec` 让「写命令」与「刷盘」解耦：`write` 在命令路径上保持低延迟，`fsync` 交给 BIO 线程每秒一次。代价是后台 fsync 进行中时 `write` 可能被内核阻塞——于是又有推迟最多两秒、两种计时样本（`aof-write-pending-fsync` / `aof-write-active-child` / `aof-write-alone`）与 `aof_delayed_fsync` 计数器。`always` 选了相反的一头：每次回复之前 `redis_fsync`（Linux 上是 `fdatasync`），延迟更高但契约为零丢失，因此失败时宁可 `exit(1)` 也不带病运行。

### 为什么 write 失败时保留缓冲而不是丢命令

`write` 部分成功时 `aof_buf` 里已经写出的字节可以从头部切掉（`sdsrange(aof_buf, nwritten, -1)`），没写出去的留着；`aof_last_write_status = C_ERR` 让后续写命令被拒绝，避免继续堆积无法落盘的修改；下一次 `flushAppendOnlyFile` 成功就恢复 `C_OK`。只有 `always` 策略在写失败时直接退出——因为那一条命令的修改已经生效、回复也已发出，继续运行就违反了「确认过的写一定落盘」的承诺。

### 为什么 manifest 用「临时文件 + rename」

`persistAofManifest` 与 `aofSave` 用的是同一套把戏：新清单先写成 `temp-appendonly.aof.manifest`，`fsync` 后再 `rename` 到正式名，再 `fsyncFileDir` 目录项。这样掉电时清单要么是旧的、要么是新的，不会出现半份清单指向不存在的文件。而「先用深拷贝的 manifest 做改动、最后一次性替换 `server.aof_manifest`」则保证内存里的状态也只有「提交前、提交后」两种。

### 为什么读侧允许截断却不允许损坏

AOF 是「写到一半断电」这种场景最可能出现的文件：尾部一段可能只有不完整的一条命令。`aof-load-truncated` 默认打开，截到最后一个完整命令的偏移继续加载——损失的是最后一次写。但损坏发生在文件中间、或者截断的不是最后一个文件时，加载器没有安全的方式推断后面还有多少有效数据，于是报错要求用 `redis-check-aof --fix` 人工处理。`aof-load-corrupt-tail-max-size` 是给「明显格式错误但只在尾部很小一段」的情况留的例外。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/aof.c` | `feedAppendOnlyFile` | 把一条写命令编码成 RESP（含 SELECT 注入与时间戳注解）追加进内存 AOF 缓冲 |
| `src/aof.c` | `aofWrite` | `write(2)` 的重试封装，处理 EINTR 与短写，返回实际写出的字节数 |

### 符号与文件对应

- `src/aof.c`：清单——`aofInfoCreate`、`aofInfoFormat`、`aofManifestCreate`、`aofManifestFree`、`aofManifestDup`、`aofManifestFreeAndUpdate`、`getAofManifestAsString`、`getNewBaseFileNameAndMarkPreAsHistory`、`getNewIncrAofName`、`getTempIncrAofName`、`getLastIncrAofName`、`markRewrittenIncrAofAsHistory`、`writeAofManifestFileToDir`、`writeAofManifestFile`、`persistAofManifest`、`aofLoadManifestFromDisk`、`aofLoadManifestFromFile`、`aofUpgradePrepare`、`upgradeAofIfNeeded`、`aofOpenIfNeededOnServerStart`、`openNewIncrAofForAppend`、`aofManifestAddNewIncr`；追加与落盘——`catAppendOnlyGenericCommand`、`genAofTimestampAnnotationIfNeeded`、`feedAppendOnlyFile`、`flushAppendOnlyFile`、`aofWrite`、`aof_background_fsync`、`aof_background_fsync_and_close`、`updateCurIncrAofEndOffset`；加载——`loadAppendOnlyFiles`、`loadSingleAppendOnlyFile`、`createAOFClient`、`truncateAppendOnlyFile`、`loadPreLoadAOFFile`、`loadPreLoadManifestFile`；重写——`rewriteAppendOnlyFileRio`、`rewriteAppendOnlyFile`、`rewriteAppendOnlyFileBackground`、`bgrewriteaofCommand`、`backgroundRewriteDoneHandler`、`aofRemoveTempFile`、`aofRewriteLimited`；开关与统计——`startAppendOnly`、`startAppendOnlyWithRetry`、`stopAppendOnly`、`applyAppendOnlyConfig`、`getAppendOnlyFileSize`、`getBaseAndIncrAppendOnlyFilesSize`、`getBaseAndIncrAppendOnlyFilesNum`；`BACKUP` 相关：`backupIsInProgress`、`backupSetFailed`、`backupWriteManifest`、`backupHandleSnapshotDone`、`backupLinkFile`、`backupRemoveArtifacts`。
- `src/server.h`：`AOF_FSYNC_NO` / `AOF_FSYNC_ALWAYS` / `AOF_FSYNC_EVERYSEC`；`AOF_OFF` / `AOF_ON` / `AOF_WAIT_REWRITE`；`AOF_ANNOTATION_LINE_MAX_LEN`（1024）；`REDIS_AUTOSYNC_BYTES`（4MB）；`AOF_REWRITE_ITEMS_PER_CMD`；`server.aof_manifest`、`aof_buf`、`aof_fd`、`aof_selected_db`、`aof_current_size`、`aof_rewrite_base_size`、`aof_last_write_status`、`aof_last_write_errno`、`aof_delayed_fsync`、`aof_flush_postponed_start`、`aof_cmd_duration`、`aof_last_bgrewrite_status`、`stat_aofrw_consecutive_failures` 等字段。
- `src/server.c`：`propagateNow`（feedAppendOnlyFile 的唯一调用点）、`beforeSleep`（flushAppendOnlyFile 的调用点）、`serverCron`（重写调度 / `aofRewriteLimited`）。
- `src/config.c`：`appendonly`、`appendfilename`、`appenddirname`、`appendfsync`、`no-appendfsync-on-rewrite`、`auto-aof-rewrite-percentage`、`auto-aof-rewrite-min-size`、`aof-load-truncated`、`aof-load-corrupt-tail-max-size`、`aof-use-rdb-preamble`、`aof-timestamp-enabled`、`aof-rewrite-incremental-fsync`。
- `src/redis-check-aof.c`：读 manifest 与 AOF 文件、校验/修复（`--fix`、`--truncate-to-timestamp`）。

## 参考


- [Redis 源码：aof.c](https://github.com/redis/redis/blob/unstable/src/aof.c) —— AOF 追加与落盘的实现。
- [Redis 源码：server.h](https://github.com/redis/redis/blob/unstable/src/server.h) —— AOF 状态、fsync 策略与相关常量的定义。
- [Redis 文档：持久化](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/) —— AOF 的三种 fsync 策略与取舍。
- [Redis 文档：AOF 与多部分文件组织](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/#append-only-file) —— base/incr 拆分与 rewrite 的对外描述。
- [Redis 命令：CONFIG SET](https://redis.io/docs/latest/commands/config-set/) —— 运行时开关 AOF 与切换 fsync 策略的入口。
- [Redis 命令：BGREWRITEAOF](https://redis.io/docs/latest/commands/bgrewriteaof/) —— 触发 AOF rewrite、切换 incr 文件的入口。

- [Redis 源码：src/aof.c（AOF 实现）](https://github.com/redis/redis/blob/unstable/src/aof.c)
- [Redis 文档：持久化 / AOF](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/)
- [Redis 文档：多部分 AOF 与 appendonlydir](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/)
- [Redis 命令文档：BGREWRITEAOF / BGSAVE](https://redis.io/docs/latest/commands/bgrewriteaof/)
- [Redis 配置：appendfsync / aof-load-truncated / aof-use-rdb-preamble](https://redis.io/docs/latest/operate/oss_and_stack/management/config-file/)

## 与主核 / AI 的关系

主核若要做写前日志，Redis 这套「命令级日志」的价值主要在方法论而不在格式：把「追加进内存缓冲」与「落盘」分成两段、并在回复之前保证落盘完成，是任何需要「已确认即持久」的存储引擎都要满足的不变式。但主核是多写者引擎且数据是变长的多模态对象，命令级日志的重放成本会随对象大小放大——Redis 的一条 `SET` 是定长的，主核的一条「写入一个 1536 维向量」不是。因此主核更该抄的是「持久化必须早于对客户端可见」这条顺序约束（Redis 把它固化在 `beforeSleep` 的注释与顺序里），而不是 RESP 命令流这种具体载体。

另一个可借的点是错误语义的分层：Redis 把「写失败」分成不可恢复（`always` 策略下退出）与可恢复（保留缓冲、下次重试、期间拒绝写命令）两种，并给可恢复路径配了明确的拒绝写入的判定入口。主核的多写者引擎在磁盘故障时同样需要这两条清晰的边界，而不是让部分写入悄悄留在日志里。

AI 侧若把 Redis 当作向量检索的缓存层，AOF 的存在会把「每一条缓存写入」变成一次要落盘的命令，缓存的写入频率通常远高于业务写入，磁盘会被大量可丢弃的数据刷满；更实际的做法是把 AI 缓存放在独立的、不开 AOF 的实例上，靠上层重建——这也正是 `appendfsync=always` 之外、AOF 本身就该在纯缓存场景被关掉的原因。
