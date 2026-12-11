---
project: pg_cron
feature: p-g-init-shared-preload-libraries
title: _PG_init 与 shared_preload_libraries 强制加载
page_type: feature
schema_version: 2
refs:
  - path: src/pg_cron.c
    symbols: [_PG_init, PgCronLauncherMain, bgw_start_time, bgw_function_name, process_shared_preload_libraries_in_progress, IsBinaryUpgrade, RegisterBackgroundWorker, CacheRegisterRelcacheCallback]
  - path: src/task_states.c
    symbols: [LaunchActiveJobs, RefreshTaskHash, InitializeTaskStateHash]
  - path: src/job_metadata.c
    symbols: [InitializeJobMetadataCache, InvalidateJobCacheCallback, CronJobCacheValid, MarkPendingRunsAsFailed]
  - path: include/pg_cron.h
    symbols: [CronTableDatabaseName, LaunchActiveJobs]
---

# _PG_init 与 shared_preload_libraries 强制加载

## 先讲个场景

运维照文档装好 pg_cron，往 `postgresql.conf` 里加了 `shared_preload_libraries = 'pg_cron'`，为了让改动生效、又不想打断业务，顺手执行了 `pg_ctl reload`。`pg_ctl` 返回成功，日志里多了一行 "parameter cannot be changed without restarting the server"，被当成无害告警划过去了。

然后 `CREATE EXTENSION pg_cron;` 报错：

```
ERROR:  pg_cron can only be loaded via shared_preload_libraries
HINT:  Add pg_cron to the shared_preload_libraries configuration variable in postgresql.conf.
```

问题就在这里**这句话本身自相矛盾**：配置里明明写了，为什么还说没写？于是排查方向立刻跑偏——去查配置文件路径、查是否写错了库名、查是不是 `ALTER SYSTEM` 覆盖了它，甚至怀疑安装包版本不对。真正的原因只有一句：那条配置**从来没有被读过**。

`shared_preload_libraries` 是 `PGC_POSTMASTER` 参数，只在 postmaster 启动那一刻被读一次，之后任何 reload 都只是把它标记成"待重启生效"，值进不了内存。于是 postmaster 从来没加载过 `pg_cron.so`；等到 `CREATE EXTENSION` 建 C 函数、语言校验器 `dlopen` 这个库时，库是"第一次"被载入，`_PG_init` 也就第一次跑起来——而此刻它看到的 `process_shared_preload_libraries_in_progress` 是假。

这里必须分清两件事。`CREATE EXTENSION` 是在某个客户端会话里跑一段 SQL 脚本，会话结束它做过的一切都只是留在磁盘上的目录项，没有任何东西还在跑。而定时任务要求的是：postmaster 一启动就有一个属于 pg_cron 的子进程常驻，它自己连数据库、自己读 `cron.job`、自己按分钟推进，客户端连不连、断不断、有没有人登录，都不影响它。**这样的进程只能由 postmaster 在启动阶段创建，而 postmaster 唯一肯加载扩展代码的时机就是处理 `shared_preload_libraries` 那几行**——重启之外没有第二条路。

所以这一页讲的是 pg_cron 的"出生证"：配置文件里的一个名字，怎样在 postmaster 启动的最早期变成一个已加载的动态库、一组登记好的配置参数、一条排队等着被 fork 的后台工作进程记录。这条链上任何一环断掉，后面所有机制——cron 表达式解析、待跑队列、两种执行路径——都不会有机会运行。看懂之后你会明白三件事：为什么 reload 之后的报错会自相矛盾，为什么 `cron.*` 里有八个参数改完必须重启，以及为什么 launcher 被 `kill -9` 之后会自己回来、而干净退出反而不回来。

## 一句话职责

`_PG_init` 是 `pg_cron.so` 被 postmaster 载入时的唯一初始化钩子：它先拒绝两种不该初始化的场合（二进制升级、非预加载路径），再在 GUC 系统里登记 `cron.*` 参数族、登记一条 relcache 失效回调，最后把一份 `BackgroundWorker` 描述——启动时机 `BgWorkerStart_RecoveryFinished`、入口函数名 `PgCronLauncherMain`、重启间隔 1 秒——交给 `RegisterBackgroundWorker` 挂进 postmaster 的静态后台工作进程表，此后 launcher 由 postmaster 自己 fork，与任何客户端会话无关。

## 机制是什么

### 它解决什么

三个具体问题，每一个都对应一类真实的部署事故：

1. **需要一个生命周期超过所有会话的执行体**。定时任务的本质是"没人看着也要按时发生"。会话会被断开、连接池会回收、客户端进程会退出，所以任何"在会话里等下五分钟"的做法都不成立。后台工作进程是 PostgreSQL 给出的答案：它由 postmaster fork，有自己的 PGPROC 槽位，能在 `pg_stat_activity` 里出现，能做数据库连接，能收发信号，而它的父亲是 postmaster 而不是某个客户端——客户端全断光它照样活着。
2. **配置错误必须变成一次显式失败，而不是静默不干活**。运维最容易犯的错是"只 CREATE EXTENSION 没配预加载"。如果 `_PG_init` 在这种情况下默默返回，结果是任务永远不跑、日志一片干净，排查要从头怀疑调度逻辑。所以源码在这里选择 `ereport(ERROR)`，并在 hint 里直接写出该往 `postgresql.conf` 加哪一行。
3. **加载顺序的硬约束必须在唯一的入口处兑现**。PostgreSQL 对扩展有两条死规矩：`PGC_POSTMASTER` 级的自定义参数只能在预加载窗口里定义（之后再定义是 `elog(FATAL)`），静态后台工作进程只能在共享内存初始化之前注册（之后再注册是 `elog(ERROR)`）。这两条约束把"什么时候可以初始化"压成了一段很窄的窗口，而 `_PG_init` 正好站在窗口里。

### 它不解决什么

四条边界，都是新手最容易误判的地方：

- **不负责建表建函数**。`cron.job`、`cron.job_run_details`、`cron.schedule()` 这些都由 `CREATE EXTENSION` 执行的 SQL 脚本创建，与预加载完全无关。但这两件事不能反过来推：脚本建 C 函数时会让语言校验器加载这个库，而那条路径必然撞上前面的 `ereport(ERROR)`，整个 `CREATE EXTENSION` 事务回滚——**所以"表真的建出来了"恰好能证明预加载配对了**。反过来倒是常见状态：预加载配了、还没 `CREATE EXTENSION`，此时 launcher 已经活着，但 `cron.job` 表不存在，它每轮读到的都是空任务表（`LoadCronJobList` 里显式处理了这种情况，把表当成空的）。
- **不负责把 `.so` 放到正确位置**。库文件路径来自 `pg_cron.control` 的 `module_pathname = '$libdir/pg_cron'`，具体落到哪个目录由安装时的 `pg_config --pkglibdir` 决定。放错了是 `dlopen` 的失败，跟 `_PG_init` 里的逻辑无关。
- **不做版本语义兼容**。`PG_MODULE_MAGIC` 只校验 ABI 结构体的字段逐字节相等（编译期的主版本、块大小、`sizeof(Datum)` 之类），它不能判断"这个版本的 pg_cron 与这个版本的 PostgreSQL 行为是否兼容"。ABI 对得上、逻辑对不上，是运行时才会暴露的另一类问题。
- **不负责在 launcher 死后重启它**。重启是 postmaster 的 `maybe_start_bgworkers` 在管，判据是 `bgw_restart_time` 加上子进程的退出码。`_PG_init` 这里只负责把 `bgw_restart_time` 填成 1，剩下的语义完全由 postmaster 决定——包括"退出码 0 就永久不重启"这条反直觉的规则。

### 上下游是谁

- **上游**：`postgresql.conf` 的 `shared_preload_libraries` 被读进 `shared_preload_libraries_string`；`process_shared_preload_libraries()` 把 `process_shared_preload_libraries_in_progress` 置真，调用 `load_libraries`，它按逗号切分字符串（`SplitDirectoriesString`），对每个名字调 `load_file`，最终落到 `internal_load_library`：`dlopen` 打开、校验 magic block、`dlsym` 找 `_PG_init` 并调用。
- **下游**：`RegisterBackgroundWorker` 把描述体拷进 `PostmasterContext` 里的一条 `RegisteredBgWorker`，头插入 `BackgroundWorkerList`。之后 `maybe_start_bgworkers` 按 `bgw_start_time` 决定什么时候 fork，新进程走 `BackgroundWorkerMain`，用 `LookupBackgroundWorkerFunction(bgw_library_name, bgw_function_name)` 找到 `PgCronLauncherMain` 的地址。
- **邻居**：`pg_cron.control` 提供 `module_pathname` 与 `default_version`；`pg_cron.sql` 提供扩展对象；仓库根的 `pg_cron.conf` 只有一行 `shared_preload_libraries = 'pg_cron'`，是回归测试用 `--temp-config` 喂给临时实例的——也就是说测试跑的就是真实部署的同一条路径。

<figure class="wiki-viz" data-viz="pgcron-preload-layers" data-kind="arch-layers" data-title="postmaster、扩展库与 launcher 的加载层次：哪一层能注册工作进程，哪一层只能建表"></figure>

## 数据结构长什么样

### BackgroundWorker 描述体

这个结构体是扩展与 postmaster 之间唯一的契约面，字段全部由 postmaster 读，扩展只负责填。pg_cron 在 `_PG_init` 里把它当局部变量用，所以第一行是 `BackgroundWorker worker = {0,};`——清零很重要，任何没被显式赋值的字段都会是垃圾。

| 字段 | 类型 | pg_cron 填的值 | 谁读它、读来干什么 |
|---|---|---|---|
| `bgw_name` | `char[96]` | `"pg_cron launcher"` | 日志与 `ps` 里的进程名 |
| `bgw_type` | `char[96]` | `"pg_cron launcher"`（11 及以上） | `pg_stat_activity.backend_type` 的显示名，空则回落成 `bgw_name` |
| `bgw_flags` | `int` | `BGWORKER_SHMEM_ACCESS \| BGWORKER_BACKEND_DATABASE_CONNECTION` | 决定能不能挂共享内存、能不能连库 |
| `bgw_start_time` | `BgWorkerStartTime` | `BgWorkerStart_RecoveryFinished` | postmaster 判断"现在该不该 fork 它" |
| `bgw_restart_time` | `int` | `1`（秒） | 崩溃后隔多久重启；`BGW_NEVER_RESTART` 表示永不 |
| `bgw_library_name` | `char[1024]` | `"pg_cron"` | worker 里据此加载库 |
| `bgw_function_name` | `char[96]` | `"PgCronLauncherMain"` | worker 里据此 `dlsym` 入口 |
| `bgw_main_arg` | `Datum` | `Int32GetDatum(0)` | 作为参数传给入口函数 |
| `bgw_extra` | `char[128]` | 全零 | 静态 worker 里基本不用 |
| `bgw_notify_pid` | `pid_t` | `0` | 启动/退出时给哪个后端发 `SIGUSR1`；静态 worker 必须为 0 |

两处容易读漏的设计。**第一，`bgw_flags` 的那两个位是配套的**：`BGWORKER_BACKEND_DATABASE_CONNECTION` 表示这个进程会调 `BackgroundWorkerInitializeConnection` 连一个库，而带这个位的 worker 不允许把 `bgw_start_time` 设成 `BgWorkerStart_PostmasterStart`——`SanityCheckBackgroundWorker` 会直接拒绝，因为 postmaster 刚起来时还没有任何数据库可用。pg_cron 正好两个都填，于是启动时机被迫退到"恢复完成之后"。

**第二，`bgw_notify_pid` 必须是 0**。`RegisterBackgroundWorker` 里专门有一段：非零就报 "only dynamic background workers can request notification"。静态 worker 是 postmaster 自己的固定编制，没有"注册者"这个概念，自然也没有人能等它的启动通知。

### 为什么入口是字符串而不是函数指针

源码里留着一段条件编译：

```c
#if (PG_VERSION_NUM < 100000)
	worker.bgw_main = PgCronLauncherMain;
#endif
	worker.bgw_main_arg = Int32GetDatum(0);
	worker.bgw_notify_pid = 0;
	sprintf(worker.bgw_library_name, "pg_cron");
	sprintf(worker.bgw_function_name, "PgCronLauncherMain");
```

10 之前填的是函数指针，之后改成"库名 + 函数名"两个字符串。原因不是风格：postmaster 与 worker 之间可能隔着一次 `exec`（Windows 上的 `EXEC_BACKEND` 就是这样），函数地址在另一个地址空间里毫无意义。字符串是可序列化的，worker 起来之后自己 `dlopen`、自己 `dlsym`，地址在哪个进程里都成立。**这段宏本身就是"工作进程的启动方式从 fork 演化为 fork+exec"这件事的化石**。

顺带一个后果：worker 里那次加载会再执行一遍 `_PG_init`（如果该进程里库还没加载过）。这正是 `RegisterBackgroundWorker` 里那条"在子进程里静默返回"的分支存在的原因，后面第八步会讲。

### 那份结构体的字节

按 LP64 对齐规则算一遍，能看出 `MAXPGPATH` 那 1024 字节把结构体撑到了 1.4 KB 量级：

| 字段 | 偏移 | 长度 | 说明 |
|---|---|---|---|
| `bgw_name` | 0 | 96 | `BGW_MAXLEN` |
| `bgw_type` | 96 | 96 | 同上 |
| `bgw_flags` | 192 | 4 | |
| `bgw_start_time` | 196 | 4 | 枚举按 `int` 存 |
| `bgw_restart_time` | 200 | 4 | 秒，或 `BGW_NEVER_RESTART` |
| `bgw_library_name` | 204 | 1024 | `MAXPGPATH`；`char` 无对齐要求，紧跟其后 |
| `bgw_function_name` | 1228 | 96 | |
| （padding） | 1324 | 4 | 让下一个字段落回 8 的倍数 |
| `bgw_main_arg` | 1328 | 8 | `Datum` 是指针宽度，这是全结构体对齐最严的成员 |
| `bgw_extra` | 1336 | 128 | `BGW_EXTRALEN` |
| `bgw_notify_pid` | 1464 | 4 | `pid_t` |
| （尾部 padding） | 1468 | 4 | 结构体整体按 8 对齐 |

加起来 `sizeof(BackgroundWorker) = 1472`。两处 padding 都不是作者手写的：第一处是因为 `bgw_library_name` 与 `bgw_function_name` 都是字符数组、没有对齐要求，所以它们直接贴在 `bgw_restart_time` 后面，一直排到 1324 才轮到需要 8 字节对齐的 `Datum`；第二处是结构体整体对齐到最大成员宽度（8）的余数。**如果哪天有人给 `bgw_flags` 前面插一个 `int`，后面所有字段都会平移 4 字节，而 `pg_cron.c` 里的初始化代码一个字都不用改**——这正是"用字段名赋值、不手算偏移"的价值。

真正要记住的只有一件事：**这个结构体会被 postmaster 整块拷进自己的内存上下文，之后扩展再改它就没用了**。所以 `_PG_init` 里那份是"一次性提交"的，提交完就丢。

<figure class="wiki-viz" data-viz="pgcron-bgw-struct" data-kind="struct-layout" data-title="BackgroundWorker 的字段与偏移：96、1024、8 三种宽度怎么拼出 1472 字节"></figure>

### cron.* 参数族

`_PG_init` 里连续十二个 `DefineCustom*Variable` 调用（十一个参数，`cron.max_running_jobs` 因为要按 `cron.use_background_workers` 换默认值与上下界，写成了互斥的两个分支），每一个都绑定一个全局变量。这张表的重点是 context 那一列——它决定"改完要不要重启"：

| 参数 | context | 绑定变量 | 默认值 |
|---|---|---|---|
| `cron.database_name` | `PGC_POSTMASTER` | `CronTableDatabaseName` | `"postgres"` |
| `cron.log_statement` | `PGC_POSTMASTER` | `CronLogStatement` | `true` |
| `cron.log_run` | `PGC_POSTMASTER` | `CronLogRun` | `true` |
| `cron.enable_superuser_jobs` | `PGC_POSTMASTER` | `EnableSuperuserJobs` | `true` |
| `cron.host` | `PGC_POSTMASTER` | `CronHost` | `"localhost"` |
| `cron.use_background_workers` | `PGC_POSTMASTER` | `UseBackgroundWorkers` | `false` |
| `cron.max_running_jobs` | `PGC_POSTMASTER` | `MaxRunningTasks` | 见下 |
| `cron.timezone` | `PGC_POSTMASTER` | `cron_timezone` | `"GMT"` |
| `cron.launch_active_jobs` | `PGC_SIGHUP` | `LaunchActiveJobs` | `true` |
| `cron.log_min_messages` | `PGC_SIGHUP` | `CronLogMinMessages` | `WARNING` |
| `cron.match_dom_and_dow` | `PGC_SIGHUP` | `CronDomDowAndLogic` | `false` |

`cron.max_running_jobs` 的默认值与上下界随 `cron.use_background_workers` 分叉，这是这张表里唯一一个"默认值依赖另一个 GUC"的条目：

- `use_background_workers = off`（默认）：默认 `MaxConnections` 与 32 取小，范围 `0 .. MaxConnections`。因为这条路径要开 libpq 连接，每个并发任务占一个连接槽。
- `use_background_workers = on`：默认 `max_worker_processes - 1` 与 5 取小，上限 `max_worker_processes - 1`。因为这条路径每个任务占一个后台进程槽。

注意源码里那两个 `DefineCustomIntVariable` 是写在 `if (!UseBackgroundWorkers) ... else ...` 的两支里的——`UseBackgroundWorkers` 在上一行刚被 `DefineCustomBoolVariable` 定义出来，此刻它已经不是默认值 `false` 了，而是 `postgresql.conf` 里写的值。这件事能成立，靠的是配置文件的读取发生在预加载之前。

还有一个细节值得单说：`cron.timezone` 多带了一个参数 `check_timezone`。它是内核导出的 GUC 检查钩子（声明在 `utils/guc_hooks.h`，实现在 `commands/variable.c`），负责把时区字符串规范化并校验它是不是一个已知时区——复用内核这一个函数，比自己写一遍时区表校验便宜得多，也保证了 `cron.timezone` 接受的写法与内核 `timezone` 参数完全一致。这也是 `#if PG_VERSION_NUM >= 160000` 那段头文件切换的原因：钩子类型的声明从 `commands/variable.h` 搬到了 `utils/guc_hooks.h`。

## 怎么实现的

### 第一步：配置文件里的一个名字

`shared_preload_libraries` 是个普通的 `PGC_POSTMASTER` 字符串参数，值形如 `'pg_cron'`、`'pg_stat_statements,pg_cron'`。`load_libraries` 拿到原始串后先复制一份再 `SplitDirectoriesString` 切开，然后逐个 `load_file`。名字里不含路径分隔符时，会在 `$libdir` 下找——所以 `'pg_cron'` 等价于 `'$libdir/pg_cron'`，而 `pg_cron.control` 里的 `module_pathname` 写的正是这个值。

切分失败（比如引号没闭合）只报 `LOG` 级而不是 `ERROR`：预加载阶段报错会让 postmaster 直接起不来，代价是"一个逗号写错，整个数据库不可用"，这比"这条预加载被忽略"严重得多。

### 第二步：internal_load_library 的三道关

`internal_load_library` 做三件事，顺序固定：

1. **`dlopen(filename, RTLD_NOW | RTLD_GLOBAL)`**。`RTLD_NOW` 要求所有符号现在就解析完，缺符号立刻失败而不是等到第一次调用；`RTLD_GLOBAL` 让后加载的库能看到先加载的库的符号——预加载列表里多个扩展互相依赖时靠它。
2. **校验 magic block**。`PG_MODULE_MAGIC` 展开成一个返回 `Pg_magic_struct *` 的函数，postmaster 拿它与自己编译期的那份逐字段比较：长度必须相等，ABI 字段整块 `memcmp` 必须为 0。不匹配就 `dlclose` 再报 `incompatible_module_error`，提示"这个模块是为哪个版本编的"。没有 magic block 直接报 "missing magic block"。
3. **`dlsym(handle, "_PG_init")` 并调用**。找不到就什么都不做——不是所有预加载库都有初始化函数。找到了就调，**此时 `process_shared_preload_libraries_in_progress` 为真，这是它唯一为真的时刻**。

第三关之后还有一个容易被忽略的事实：**`_PG_fini` 从来不会被调用**。PostgreSQL 内核里根本没有这个符号的引用点，`dlclose` 也不会去 `dlsym` 它。pg_cron 自己在文件开头声明了 `void _PG_fini(void);`，但整个仓库里没有它的定义——那行声明是历史遗留，不是承诺。所以"扩展卸载时要做清理"这件事，在这个生态里不存在对应的钩子；要清理只能靠 `on_proc_exit` 之类的回调。

### 第三步：第一个 if，二进制升级

函数体第一句就是分流：

```c
	if (IsBinaryUpgrade)
	{
		return;
	}
```

`IsBinaryUpgrade` 由 postmaster 的 `-b` 命令行开关置真。`pg_upgrade` 启动新旧两个集群时都会带上它（`pg_ctl ... -o "-p %d -b ..."`），注释写的是"Undocumented flag used for binary upgrades"。

为什么这里要直接返回：升级期间新集群的 `postgresql.conf` 是从旧集群抄过来的，里面必然有 `shared_preload_libraries = 'pg_cron'`，于是 `_PG_init` 一定会被调到。如果照常往下走，就会真的注册一个 launcher，而它在升级过程中醒来、连库、按分钟推进——**在一个人为制造出来的中间态数据库上执行用户的 SQL**。这不是理论风险，`pg_cron` 的更新日志里就有一条“修复 pg_cron 在 pg_upgrade 期间运行的问题”。

返回而不是报错也是必要的：预加载列表里可能还有别的库，这一个库的"我不该工作"不应该变成"整个 postmaster 起不来"。

### 第四步：第二个 if，预加载标志

```c
	if (!process_shared_preload_libraries_in_progress)
	{
		ereport(ERROR, (errmsg("pg_cron can only be loaded via shared_preload_libraries"),
						errhint("Add pg_cron to the shared_preload_libraries "
								"configuration variable in postgresql.conf.")));
	}
```

`process_shared_preload_libraries_in_progress` 在 `process_shared_preload_libraries()` 里被置真、调完 `load_libraries` 后立刻置假，全程只有几行。所以这个标志为假，等于说"这个 `.so` 是被别的路径载入的"，具体有三种：

- **会话里 `CREATE EXTENSION pg_cron`**：建 C 函数时语言校验器 `fmgr_c_validator` 会 `load_external_function`，把库 `dlopen` 进来并调 `_PG_init`；
- **会话里 `LOAD 'pg_cron'`**：一样的直通路径；
- **`session_preload_libraries` / `local_preload_libraries`**：后两个是"每建立一个会话就加载一遍"，语义上完全不适合常驻进程。

三条都走同一个结论：这不是我们想要的发生方式，报错并给出 hint。这就是那个"扫码即得"的报错——**只要有人碰到这个库，错误立刻出现，而且 hint 直接给出修法**。

注意这条错误带来的一个推导：如果 `shared_preload_libraries` 里压根没写 pg_cron，那么没有任何人会去加载这个库，`_PG_init` 不会被调用，那条 ERROR 也就不会出现。日志一片干净，正是因为问题在"没人来碰它"这一层。**静默和报错的分界线不在于配没配对，而在于有没有人碰过它**。

### 第五步：登记 relcache 失效回调

```c
	/* watch for invalidation events */
	CacheRegisterRelcacheCallback(InvalidateJobCacheCallback, (Datum) 0);
```

回调实现在 `src/job_metadata.c`：只要失效事件涉及的 relation 是缓存的 `cron.job`（或者任一方是 `InvalidOid`），就把 `CronJobCacheValid` 置假、把缓存的 relation OID 清掉。launcher 主循环每轮开头检查这个布尔量，假就 `RefreshTaskHash()` 重读整张任务表。

这条回调能作用到 launcher 身上，靠的是进程继承：launcher 是 postmaster 的子进程，`fork` 之后把 postmaster 里那份回调登记表一起带走了，所以它不用自己再登记一次。而在 `EXEC_BACKEND`（Windows）下，子进程是 `exec` 出来的，什么都要重来——`launch_backend.c` 在跑子进程的 `main_fn` 之前会主动调一次 `process_shared_preload_libraries()`，于是 `_PG_init` 在子进程里又跑一遍，回调再登记一次。**同一条注册语句，"在 postmaster 里注册"和"在每个子进程里各注册一份"两种解释都成立，取决于平台**。

### 第六步：定义 cron.* 参数族

十二个 `DefineCustom*Variable` 调用（十一个参数，其中 `cron.max_running_jobs` 分成两支），各自带一个 context，其中最要紧的是 `PGC_POSTMASTER`。为什么必须在这里定义，内核给了硬理由：

```c
	if (context == PGC_POSTMASTER &&
		!process_shared_preload_libraries_in_progress)
		elog(FATAL, "cannot create PGC_POSTMASTER variables after startup");
```

`FATAL` 不是笔误：这个检查在 `DefineCustomIntVariable` 之类的公共入口里，触发时扩展可能已经挂了半截钩子，抛 `ERROR` 会留下一个不一致的半初始化状态，所以只能让进程死掉。而 `PGC_POSTMASTER` 参数之所以不能后定义，是因为它们的值参与共享内存尺寸的计算——`max_connections`、`shared_buffers` 这类参数必须在 `InitializeMaxBackends` 之前定型，扩展参数如果也能改这个量，就永远算不准。

顺带说清一件事：这三个 `PGC_SIGHUP` 参数（`cron.launch_active_jobs`、`cron.log_min_messages`、`cron.match_dom_and_dow`）之所以能热改，是因为 launcher 主循环里显式处理了 `ConfigReloadPending`——收到 `SIGHUP` 后调 `ProcessConfigFile(PGC_SIGHUP)`，再 `SetConfigOption("log_min_messages", cron_error_severity(CronLogMinMessages), PGC_POSTMASTER, PGC_S_OVERRIDE)` 把值推给它自己这个进程，并把 `CronJobCacheValid` 置假强制重读任务。**参数本身只是"可重载"，真正让它生效的是 launcher 循环里那段代码**——这也是 `cron.log_min_messages` 能在不重启的情况下改变 launcher 日志级别的完整原因。

### 第七步：填 BackgroundWorker 描述

```c
	worker.bgw_flags = BGWORKER_SHMEM_ACCESS | BGWORKER_BACKEND_DATABASE_CONNECTION;
	worker.bgw_start_time = BgWorkerStart_RecoveryFinished;
	worker.bgw_restart_time = 1;
```

三个字段各有讲究。`bgw_flags` 选 `BGWORKER_SHMEM_ACCESS` 是唯一可能的选项——内核已经不接受不带这个位的 worker 了，`SanityCheckBackgroundWorker` 会直接拒绝，注释说得很直白："We used to support workers not connected to shared memory, but don't anymore."

`bgw_start_time` 取 `RecoveryFinished` 是"恢复完成才启动"的语义。这个选择直接解释了 README 里那句"hot standby 上不跑任务，promote 之后自动开始"——`bgworker_should_start_now` 只在 `PM_RUN` 状态下对 `RecoveryFinished` 返回真，而 `PM_HOT_STANDBY` 只满足 `ConsistentState`。

`bgw_restart_time = 1` 是"崩溃后等 1 秒再重启"。这个字段的合法区间是 `BGW_NEVER_RESTART`（-1）或 `0 .. 一天`，所以 0 是允许的——但 0 意味着"立刻重启"，一个每次启动都立刻崩的 launcher 会变成不带间隔的死循环重启。1 秒是给这条路径加的最小阻尼，也是全仓唯一一处"用时间换日志可读性"的取值。选 `BGW_NEVER_RESTART` 则相反：launcher 一旦异常退出就永久消失，而这个进程恰好是整个 pg_cron 唯一的调度者。

### 第八步：RegisterBackgroundWorker 的四个拒绝条件

这个函数看着只是把结构体拷进链表，实际上有四道门，任何一道都能让注册静默失败：

1. **必须从 postmaster 里调，或者正在预加载**。判据是 `IsUnderPostmaster || !IsPostmasterEnvironment`。在 `EXEC_BACKEND` 或单用户模式下，后端进程也会处理 `shared_preload_libraries`，此时静态 worker 无法注册（`BackgroundWorkerData` 在那个进程里是空的），所以内核的处理是：**如果正在预加载就静默 `return`**。注释承认这有点"sloppy"，但因为大量扩展的 `_PG_init` 不区分自己跑在 postmaster 还是 backend，只能容忍。不满足这个宽免条件时报 `LOG` 级的 "must be registered in shared_preload_libraries"。
2. **共享内存还没初始化**。`BackgroundWorkerData != NULL` 就 `elog(ERROR)`。这条约束把注册窗口钉死在 `BackgroundWorkerShmemInit` 之前——共享内存里的槽位数组按注册数量算大小，注册完了才能定尺寸，定了尺寸就不能再加。
3. **`SanityCheckBackgroundWorker` 通过**。检查 `bgw_flags`、带库连接时不允许 `PostmasterStart`、`bgw_restart_time` 范围、并行 worker 不允许重启等。失败只报 `LOG` 然后返回，静默丢弃。
4. **名额没超**。`++numworkers > max_worker_processes` 时报 "too many background workers" 并 hint 调大 `max_worker_processes`。**这一条最阴**：预加载列表里排在前面的扩展先把名额吃掉，pg_cron 排在后面就可能静默失败——注册函数返回 `void`，调用方拿不到任何反馈。

四道门全过之后，`rw` 从 `PostmasterContext` 里分配（`MCXT_ALLOC_NO_OOM`，OOM 时返回 `NULL` 而不是报错），结构体整块拷贝，然后 `dlist_push_head` 进 `BackgroundWorkerList`。

### 第九步：postmaster 什么时候真的 fork 它

注册只是登记，不是启动。真正 fork 发生在 `maybe_start_bgworkers`，它的判据是 `bgworker_should_start_now(bgw_start_time)`：

```c
		case PM_RUN:
			if (start_time == BgWorkerStart_RecoveryFinished)
				return true;
			pg_fallthrough;
```

`PM_RUN` 是"崩溃恢复完成、开始接受连接"的状态。所以时间线是：postmaster 起来 → 读配置 → 预加载（`_PG_init` 注册 worker）→ 定共享内存尺寸 → 启动 startup 进程做恢复 → 状态推进到 `PM_RUN` → `maybe_start_bgworkers` 发现有一条待启动的 worker → fork。**从注册到真正跑起来，中间隔着整个崩溃恢复过程**。

### 第十步：worker 里怎么找到入口

新进程走 `BackgroundWorkerMain`：装信号处理器、`InitProcess`、`BaseInit`，然后

```c
	entrypt = LookupBackgroundWorkerFunction(worker->bgw_library_name,
											 worker->bgw_function_name);
```

`LookupBackgroundWorkerFunction` 先看库名是不是 `"postgres"`（内核自带的 worker 走一张静态表），不是就 `load_external_function("pg_cron", "PgCronLauncherMain", true, NULL)`——**worker 自己再 `dlopen` 一次这个库**。如果这个进程里库还没加载过（`EXEC_BACKEND` 场景），这次加载会再触发一遍 `_PG_init`，而它会因为 `IsUnderPostmaster` 且正在预加载（子进程主动跑过预加载）而静默跳过 `RegisterBackgroundWorker`——第八步那条"sloppy"分支正是为这个场景准备的。

入口拿到后，`PgCronLauncherMain` 的前几件事固定：装 `SIGHUP`/`SIGINT`/`SIGTERM` 处理器（必须早于 `BackgroundWorkerUnblockSignals`）、`BackgroundWorkerInitializeConnection(CronTableDatabaseName, NULL, 0)` 连上元数据库、`pgstat_report_appname("pg_cron scheduler")` 让自己在 `pg_stat_activity` 里可辨认、然后 `MarkPendingRunsAsFailed()` 把上次遗留的 `starting`/`running` 记录改成 `failed` 并写上 `server restarted`。

那次 `MarkPendingRunsAsFailed` 有三个前置守卫：`PgCronHasBeenLoaded()` 为假（扩展还没 CREATE 或正在升级）、`RecoveryInProgress()` 为真（还在恢复）、`JobRunDetailsTableExists()` 为假（表还没建）——命中任何一个就直接返回。**"launcher 起来了"和"能干活"是两件事，这行守卫就是分界线**。

### 第十一步：退出与重启的语义

`postmaster` 的 `CleanupBackend` 里对后台工作进程有一段专门的处置：

```c
		if (!EXIT_STATUS_0(exitstatus))
		{
			/* Record timestamp, so we know when to restart the worker. */
			rw->rw_crashed_at = GetCurrentTimestamp();
		}
		else
		{
			/* Zero exit status means terminate */
			rw->rw_crashed_at = 0;
			rw->rw_terminate = true;
		}
```

翻译过来：**退出码 0 表示"我自己想退出"，postmaster 会把 `rw_terminate` 置真，从此不再启动它；退出码非 0（且不是 1）算崩溃，记时间戳，`bgw_restart_time` 秒之后重启；退出码 1 是 FATAL，同样走重启路径。**

所以"launcher 挂了会自己回来"这句话只对一半情况成立。`kill -9` 是信号致死，走崩溃路径，1 秒后回来；进程内部 `ereport(FATAL)` 是退出码 1，也回来；但如果是干净地 `proc_exit(0)`，那就永久下线，而且**日志里只有一行 `DEBUG1` 级的退出记录**（`LogChildExit(EXIT_STATUS_0(exitstatus) ? DEBUG1 : LOG, ...)`），默认配置下根本看不见。

<figure class="wiki-viz" data-viz="pgcron-preload-branches" data-kind="flow-chart" data-title="IsBinaryUpgrade 与预加载标志的两条出口：哪个分支 return、哪个分支 ereport"></figure>

### 第十二步：一个初始化函数要跨七个大版本

`_PG_init` 及其周边这一段代码里，`PG_VERSION_NUM` 条件编译出现了二十多次，它们不是洁癖，是"同一段逻辑在过去十年里被内核改过很多次"的账簿。挑几处与加载链直接相关的：

- **`< 100000` 才填 `worker.bgw_main`**。10 之前静态 worker 靠函数指针启动，之后改成库名加函数名两个字符串。这条分界线同时解释了为什么 `PgCronLauncherMain` 要标 `PGDLLEXPORT`——在 Windows 上从 DLL 里 `dlsym` 一个函数，符号必须显式导出。
- **`>= 110000` 才填 `worker.bgw_type`**。11 引入这个字段专门区分"进程名"与"类型名"：`bgw_name` 进进程标题与日志，`bgw_type` 进 `pg_stat_activity.backend_type`。源码里还先 `snprintf(worker.bgw_type, BGW_MAXLEN, "pg_cron launcher")` 再填——因为 `{0,}` 清零之后它是空串，而内核最后会把空的 `bgw_type` 回落成 `bgw_name`，回落能工作，但显式填更可控。
- **`< 130000` 用 `PostgresSigHupHandler`，否则用 `SignalHandlerForConfigReload`**。同一个处理函数改了名字，声明也从 `postmaster/postmaster.h` 挪到 `postmaster/interrupt.h`。这处不在 `_PG_init` 里而是在 launcher 里，但它属于同一条"启动时把信号接好"的链条。
- **`>= 160000` 引 `utils/guc_hooks.h`，否则引 `commands/variable.h`**。GUC 的 check/assign 钩子类型搬了家，`check_timezone` 的签名依赖它。
- **`< 190000` 才自己定义 `PG_SIG_IGN` 和 `server_message_level_options` 表**。后者是 `log_min_messages` 这类枚举 GUC 的取值表，在旧版本里不是对外符号，扩展只能逐条复制一份（`debug5` 到 `panic` 十四项）。**这是枚举型 GUC 的典型代价**：`cron.log_min_messages` 的合法值一旦与内核的 `log_min_messages` 脱节，用户设一个内核认识、pg_cron 不认识的值就会被拒。
- **`< 150000` 自己复制一份 `error_severity`**。源码注释写得很老实："copied from elog.c"。这个函数把 `elevel` 数字翻成 `"ERROR"` 这样的字符串，供 `bgw_generate_returned_message` 拼反馈消息；旧版本不导出，只能抄。

这几处合起来说明一件事：**初始化代码是最容易被内核演进反复碾过的地方，因为它同时碰 GUC 定义、共享内存登记、后台进程注册、信号处理四套接口，而这四套接口十年里没有一套没改过**。写这类代码时把 `PG_VERSION_NUM` 当一等公民，比事后做兼容层便宜得多。而每一次 `#if` 的上界（`< 180000`、`>= 130000`）都是一次"这个 API 从这个版本起长这样"的历史断言——它们也是这类代码最难维护的部分，因为没人会在升级时回头删掉旧分支。



## 一次操作里数据怎么变

拿一次冷启动走完：`postgresql.conf` 里有 `shared_preload_libraries = 'pg_cron'` 和 `cron.database_name = 'postgres'`，集群里已经 `CREATE EXTENSION pg_cron`，`cron.job` 里有一条每分钟的任务，`pg_stat_activity` 里还有三条 `job_run_details` 停在 `running`（上次被 `kill -9` 干掉的现场）。执行 `pg_ctl start`。

| 步 | 谁在动 | 动作 | 关键状态 |
|---|---|---|---|
| 0 | 起点 | 进程还没起 | 磁盘上有 `cron.job` 与三条 `running` 记录 |
| 1 | postmaster | 读 `postgresql.conf` | `shared_preload_libraries_string = "pg_cron"` |
| 2 | postmaster | `process_shared_preload_libraries()` | `_in_progress = true` |
| 3 | postmaster | `dlopen` + magic 校验 + `dlsym` | 库已加载，`file_list` 多一条 |
| 4 | `_PG_init` | `IsBinaryUpgrade` 为假 | 继续 |
| 5 | `_PG_init` | `_in_progress` 为真 | 继续 |
| 6 | `_PG_init` | 登记 relcache 回调 | `CronJobCacheValid` 有了唯一的置假入口 |
| 7 | `_PG_init` | 定义 11 个 `cron.*` 参数 | `CronTableDatabaseName = "postgres"`、`MaxRunningTasks` 按 `MaxConnections` 定型 |
| 8 | `_PG_init` | 填描述体、`RegisterBackgroundWorker` | `BackgroundWorkerList` 多一条，`numworkers = 1` |
| 9 | postmaster | `load_libraries` 返回 | `_in_progress = false`、`_done = true` |
| 10 | postmaster | 定共享内存尺寸、`BackgroundWorkerShmemInit` | 此后注册的 worker 一律被 `elog(ERROR)` 拒绝 |
| 11 | startup 进程 | 崩溃恢复 | `pmState = PM_STARTUP`，worker 不启动 |
| 12 | postmaster | 恢复到一致点 | `pmState = PM_RUN` |
| 13 | postmaster | `maybe_start_bgworkers` | fork 出 `pg_cron launcher` |
| 14 | launcher | `BackgroundWorkerInitializeConnection` | 连上 `postgres` |
| 15 | launcher | `MarkPendingRunsAsFailed` | 三条 `running` → `failed`，`return_message = 'server restarted'` |
| 16 | launcher | `ereport(LOG, "pg_cron scheduler started")` | 进入主循环 |

四点值得留意。**第一，第 7 步和第 10 步之间没有别的机会**：GUC 定义必须在共享内存定尺寸之前，worker 注册也必须在共享内存初始化之前，两个"之前"落在同一段代码里，这就是预加载窗口的形状。

**第二，第 9 步之后 `_in_progress` 变假，从此任何到 `_PG_init` 的路径都会走 `ereport(ERROR)`**。所以一个已经跑起来的集群里，谁要是手贱 `LOAD 'pg_cron'`，拿到的是明确的错误而不是第二份 launcher。

**第三，第 13 步之前，`cron.job` 里的任务一条都不会被处理**，包括 `@reboot`。`@reboot` 的语义是"launcher 第一次进主循环时给每个标了 `WHEN_REBOOT` 的任务加一次 `pendingRunCount`"，它依赖 launcher 活着，不是依赖 postmaster 起来。

**第四，第 15 步是"重启即清算"的全部实现**：没有任何崩溃检测机制，就是 launcher 每次启动时无条件把历史遗留在 `starting`/`running` 的记录改成失败。代价是"如果一个任务真的还在跑，它的记录会被误判"——但这不可能发生，因为 launcher 重启意味着整个集群重启过，那些"还在跑"的进程早就没了。

<figure class="wiki-viz" data-viz="pgcron-preload-trace" data-kind="trace-path" data-title="从配置项到 launcher 打日志的十六个落点：哪几步在 postmaster，哪几步已经在另一个进程"></figure>

### 为什么 GUC 定义必须在预加载窗口里

两个理由叠在一起，一个在语义层、一个在实现层。

语义层：`cron.database_name` 决定 launcher 连哪个库，而 launcher 是 postmaster 的子进程，它启动时读的是**继承下来的全局变量**，不是重新查 GUC 表。如果参数能在运行期改，launcher 手里的值和 GUC 表里的值就会不一致，而且没有任何机制会去同步。把它定成 `PGC_POSTMASTER`，等于声明"这个值在进程树建好那一刻就冻结了"。

实现层：`PGC_POSTMASTER` 级自定义参数只能在 `process_shared_preload_libraries_in_progress` 为真时创建，否则 `elog(FATAL)`。这条硬约束的本意是保护共享内存尺寸计算：postmaster 在预加载之后立刻调 `InitializeMaxBackends`，此后共享内存布局就定了，任何"能影响尺寸"的参数都不许再出现。扩展参数被一刀切进同一类，代价是连不占共享内存的 `cron.timezone` 也只能重启改——这是内核为了简单付出的代价，不是 pg_cron 选错了。

### 为什么 cron.* 写错名字不报错

配置文件的解析对"合法自定义名"是宽容的：形如 `foo.bar`（至少一个点、每段是合法标识符）的名字，即便此刻没有任何扩展认领它，也会被安静地收下——`ProcessConfigFile` 的第一遍遍历只对"连自定义名都不合法"的条目报错，合法名一个字符都不打印；等到第二遍应用值时才给它建一个占位符变量，值存在占位符里。

这个设计有两个后果，方向相反。好的一面：扩展没预加载时配置文件照样能起，运维不会因为"先写配置、后装扩展"把集群搞挂——等扩展真正加载时，`define_custom_variable` 会找到同名占位符，把里面存着的值重新应用一遍（值非法时降级成 WARNING），所以先写配置后加载是安全的。坏的一面：`cron.databse_name` 这种拼写错误就是一个**完全不同名的合法占位符**，永远没有扩展来认领它，参数值静默作废，而 pg_cron 看到的是默认值 `postgres`。**"配置写错了但没有任何提示"这类事故，根因在这个占位符机制，不在 pg_cron**。

真正会报错的只有"连自定义名都不合法"的情况，比如 `cron` 没有点、`cron.1st` 以数字开头——那时 postmaster 会打出 "unrecognized configuration parameter ... in file ... line N"，并把整个配置文件标记为有错、这一轮不应用任何改动。

## 关键取舍

### 取舍一：强制 preload，而不是"没配就退化成一个普通函数"

代价是：忘记配 `shared_preload_libraries` 的用户拿到的是一个**会 ERROR 的库**，而不是一个"能部分工作"的库。任何一次 `CREATE EXTENSION`、任何一次 `LOAD`，都会撞上那条 "pg_cron can only be loaded via shared_preload_libraries"。

换成"没预加载就只建表、不注册 worker"会怎样：用户会得到一个看起来装好了的 pg_cron，表在、函数在、`SELECT cron.schedule(...)` 能插进去，然后永远不执行。这种"成功安装但静默失效"的状态比报错难排查一个数量级——日志干净、`pg_stat_activity` 里没有可疑进程、表里数据还都正常。**用一次显式失败换掉一个静默失效，这是这一页里最值得记住的取舍**。

### 取舍二：IsBinaryUpgrade 直接 return，而不是注册一个不干活的 worker

代价是：pg_upgrade 期间 `cron.*` 参数一个都不会被定义（因为参数定义写在那句 `return` 之后）。配置文件里的 `cron.database_name` 于是变成占位符，`CREATE EXTENSION` 脚本开头那句 `current_setting('cron.database_name')` 的语义在升级窗口里是"读占位符的值"或"参数不存在"。这正是 `job_metadata.c` 里 `PgCronHasBeenLoaded()` 额外判断 `IsBinaryUpgrade` 的原因——升级期间一律按"扩展脚本未执行"处理。

换成"照常注册但让 launcher 什么都不做"会怎样：需要在 launcher 里再加一层 `IsBinaryUpgrade` 判断，而这个标志在 fork 出来的子进程里是否可靠、升级结束后是否需要重新判断，都是新的坑。**在最前面一刀切掉，比在下面每一层都加判断更省事，代价是升级期间这个库等于"半残"**。

### 取舍三：静态 worker，而不是动态 worker

代价是：pg_cron 占一个 `max_worker_processes` 的固定名额，永远不释放。32 个后台进程槽位，它拿走一个，别的扩展少一个。而且名额检查发生在注册时，超了只是 `LOG` 一句，注册函数返回 `void`，扩展自己完全不知道失败了。

换成 `RegisterDynamicBackgroundWorker`（会话里注册、按需启动）会怎样：能按需启停、能拿到 `BackgroundWorkerHandle` 做通知，但**动态 worker 必须由某个 backend 进程注册**，而 pg_cron 要的恰恰是"没有 backend 也要活着"。动态注册从根本上满足不了这个需求。**用一个永久占用的槽位换掉"必须有人在场"这个前提，这笔交易对一个常驻调度器是划算的**。

### 取舍四：启动时机定在 RecoveryFinished

代价是 hot standby 期间完全不能调度。一个只读备库上游有任务表、有新任务插入，pg_cron 也不会跑它们——要等 promote。

换成 `BgWorkerStart_ConsistentState` 会怎样：备库上就能启动，但 `BGWORKER_BACKEND_DATABASE_CONNECTION` 的 worker 在一致性状态只能读，`MarkPendingRunsAsFailed` 里的 UPDATE 会失败，任务启动时的连接与写回也做不了。换成 `PostmasterStart` 更不行——`SanityCheckBackgroundWorker` 直接拒绝"带库连接的 worker 从 postmaster 启动"。**"恢复完成才启动"不是保守，是"要连库就得等库能用"的直接推论**。

## 边界与常见误解

**误解一：以为配了 `shared_preload_libraries` 就一定加载了。** 配了值不等于读了值。配置文件的改动只有 postmaster 重启时才被读进来；reload 只把它标记成 `GUC_PENDING_RESTART`。所以"配置里有这一行"和"这个库被加载过"是两件事，判断后者要看 `pg_stat_activity` 里有没有 `pg_cron launcher` 这个进程，或者日志里有没有 `pg_cron scheduler started`。

**误解二：以为改了 `shared_preload_libraries` 用 `pg_ctl reload` 就能生效。** 不能，而且失败方式很误导人：reload 只打一句 "parameter cannot be changed without restarting the server"，`pg_ctl` 的退出码仍然是 0。真正撞墙要等到下一次有人碰这个库——而那时报错说"只能通过 shared_preload_libraries 加载"，听起来像配置根本没写。同理 `cron.*` 里八个 `PGC_POSTMASTER` 参数也都只能重启改。

**误解三：以为 `cron.*` 参数写错名字会报错。** 只要名字形如 `a.b`，配置文件解析就会把它当合法的自定义名收下（`valid_custom_variable_name` 只查语法），既不报错也不用它。所以 `cron.databse_name` 是**完全静默**的：pg_cron 看到的是默认值 `postgres`，任务全跑到 postgres 库去了。

**误解四：以为 launcher 挂了都会自动回来。** 只有非零、非 1 的退出码（信号致死等）和退出码 1（FATAL）会走"记录崩溃时间戳、`bgw_restart_time` 秒后重启"。退出码 0 会让 postmaster 把 `rw_terminate` 置真并 `ForgetBackgroundWorker`，**永久不再启动**，而且那条退出记录是 `DEBUG1` 级，默认配置下连日志都看不到。

**误解五：以为 `_PG_init` 是"每个连接调一次"的钩子。** 正常 `fork` 模型下，库在 postmaster 里加载过，子进程继承内存映像，不会再调 `_PG_init`。只有两种进程会重跑：`EXEC_BACKEND`（Windows）下的每个子进程（`launch_backend.c` 主动调 `process_shared_preload_libraries`），以及会话里首次 `LOAD`。所以里面不能放"每会话都该初始化一次"的东西——那样的代码在 Linux 上只在 postmaster 里跑过一遍。

**误解六：以为 `_PG_fini` 会在卸载时被调用。** PostgreSQL 内核里没有这个符号的任何引用点，`dlclose` 也不找它。pg_cron 只有文件开头一行 `void _PG_fini(void);` 声明，**没有定义**。所以扩展里写 `_PG_fini` 是纯装饰，清理逻辑必须挂 `on_proc_exit` 或 `before_shmem_exit`。

**误解七：以为 hot standby 上也会跑任务。** `bgw_start_time = BgWorkerStart_RecoveryFinished` 决定了 `bgworker_should_start_now` 只在 `PM_RUN` 返回真。备库的 `pmState` 最高到 `PM_HOT_STANDBY`，launcher 根本不会被 fork。promote 之后状态推进到 `PM_RUN`，它才起来——所以"备库上任务不跑、切主之后自动开始"是同一个字段的两个侧面。

**误解八：以为 `cron.max_running_jobs` 的默认值是个常数。** 它随 `cron.use_background_workers` 分叉，也随 `MaxConnections` / `max_worker_processes` 变化。更要紧的是**上下界也在变**：默认路径的范围是 `0 .. MaxConnections`，bgworker 路径是 `0 .. max_worker_processes - 1`。同一个数字在两种配置下可能一个合法一个非法。

**误解九：以为 launcher 起来就会连上正确的库。** 它连的是 `CronTableDatabaseName` 这个全局变量，而这个值来自 `cron.database_name`——一个 `PGC_POSTMASTER` 参数。如果配置文件里写的是另一个库名，launcher 会连过去，而 `CREATE EXTENSION` 在别的库里被 `pg_cron.sql` 开头那段 `DO` 块拒绝（它要求当前库等于 `cron.database_name`，只有 `contrib_regression` 例外）。**两个检查从两头夹住了同一件事：一个集群里只能有一个库装 pg_cron**。

**误解十：以为 `bgw_restart_time = 1` 意味着"每秒重试"。** 不是。它是"崩溃之后等 1 秒再重启"，而 `maybe_start_bgworkers` 每次只处理一遍，重启间隔由 `TimestampDifferenceExceeds(rw_crashed_at, now, restart_time * 1000)` 判定。如果 launcher 每次启动都立刻崩，那就是**每秒崩一次、每秒重启一次**——日志会被刷满，但集群还能用。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/pg_cron.c` | `_PG_init` | 全页主角：两个 if 分流、登记回调、定义 GUC、注册 worker |
| `src/pg_cron.c` | `_PG_fini` | 只有声明没有定义，说明卸载钩子不存在 |
| `src/pg_cron.c` | `RegisterBackgroundWorker` | 静态 worker 登记，四道拒绝条件在此收敛 |
| `src/pg_cron.c` | `IsBinaryUpgrade` | 二进制升级时的提前返回判据 |
| `src/pg_cron.c` | `process_shared_preload_libraries_in_progress` | 区分"预加载"与"会话里加载"的唯一标志 |
| `src/pg_cron.c` | `CacheRegisterRelcacheCallback` | 把 `cron.job` 失效事件接到任务缓存上 |
| `src/pg_cron.c` | `bgw_start_time` | 填 `BgWorkerStart_RecoveryFinished`，决定 hot standby 不跑 |
| `src/pg_cron.c` | `bgw_function_name` | 填 `PgCronLauncherMain`，worker 在子进程里据此 `dlsym` |
| `src/pg_cron.c` | `PgCronLauncherMain` | 入口：装信号、连库、清算历史、进主循环 |
| `src/task_states.c` | `LaunchActiveJobs` | `cron.launch_active_jobs` 绑定的全局变量本体 |
| `src/task_states.c` | `RefreshTaskHash` | 用 `LaunchActiveJobs && job->active` 算出 `isActive` |
| `src/task_states.c` | `InitializeTaskStateHash` | launcher 起来后建任务哈希 |
| `src/job_metadata.c` | `InvalidateJobCacheCallback` | relcache 失效时把 `CronJobCacheValid` 置假 |
| `src/job_metadata.c` | `CronJobCacheValid` | 主循环每轮检查的那个布尔量 |
| `src/job_metadata.c` | `InitializeJobMetadataCache` | launcher 起来后建 `cron.job` 元数据缓存 |
| `src/job_metadata.c` | `MarkPendingRunsAsFailed` | 启动时把历史 `running` 改成 `failed` |
| `include/pg_cron.h` | `CronTableDatabaseName` | `cron.database_name` 的存储位置，launcher 连库用它 |
| `include/pg_cron.h` | `LaunchActiveJobs` | 跨文件共享的 GUC 变量声明 |

## 参考

- [pg_cron 官方仓库](https://github.com/citusdata/pg_cron)：本文所有符号的出处，`src/pg_cron.c` 与 `include/` 覆盖整条加载链。
- [pg_cron README 的 Setting up 一节](https://github.com/citusdata/pg_cron/blob/main/README.md)：`shared_preload_libraries = 'pg_cron'`、`cron.database_name`、hot standby 行为的上游说明，与本文的字段取值逐条对得上。
- [PostgreSQL 文档：Client Connection Defaults（含 shared_preload_libraries）](https://www.postgresql.org/docs/current/runtime-config-client.html)：`shared_preload_libraries` 的官方语义与"改后需重启"的说明。
- [PostgreSQL 文档：Background Worker Processes](https://www.postgresql.org/docs/current/bgworker.html)：`BackgroundWorker` 结构体、`bgw_start_time` 三档语义与 `RegisterBackgroundWorker` 的调用约束。
- [PostgreSQL 文档：pg_upgrade](https://www.postgresql.org/docs/current/app-pgupgrade.html)：`-b`（binary upgrade）模式的存在理由，解释了本文第三步为什么要提前返回。

## 与主核 / AI 的关系

主核的模块加载目前是"链接期静态确定 + 运行期开关"，没有一个"库被载入时执行初始化"的钩子。对照这一页，五条工程启示：

1. **"能被调用"和"被正确调用"之间要有一条显式的守卫。** `_PG_init` 用一个全局布尔量区分"预加载"和"别的方式加载"，把误用变成会响的错。给 agent 写插件式扩展点时，如果只暴露入口函数而不暴露"你怎么被加载的"，它写出静默失效的初始化的概率极高。
2. **初始化窗口的边界要写进代码，而不是写进文档。** 这里两条边界都是内核代码在挡：`PGC_POSTMASTER` 晚了是 `FATAL`，worker 注册晚了是 `ERROR`。文档可以被跳过，断言不能。**能自动挡住的约束不要只写成注释。**
3. **注册类接口要能回报失败。** `RegisterBackgroundWorker` 返回 `void`，名额超了只 `LOG` 一句，扩展自己完全不知道。这是这套 API 最容易被误用的地方——agent 生成"注册一个常驻任务"的代码时，几乎不会想到去检查 `max_worker_processes` 还剩几个。
4. **退出码是语义，不是噪声。** 0 表示"我主动退出、别重启"，非 0 表示"我挂了、请重启"。这个约定在 postmaster 里是硬编码的。给 agent 设计任何"受监督进程"时，把退出语义固定成这套（干净退出 vs 崩溃退出），比让它自己发明状态码可靠得多。
5. **"启动即清算"是最省事的崩溃恢复。** launcher 没有崩溃检测、没有心跳、没有 `lease`，就是每次启动时把所有 `starting`/`running` 的记录改成失败。之所以正确，是因为"launcher 重启"必然意味着"整个集群重启过"，反证是平凡的。**当恢复动作的触发条件足够强时，恢复逻辑可以退化成一个无条件 UPDATE。**
