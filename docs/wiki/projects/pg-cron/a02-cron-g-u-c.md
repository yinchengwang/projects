---
project: pg_cron
feature: cron-g-u-c
title: cron.* GUC 参数族与生效级别
page_type: feature
schema_version: 2
refs:
  - path: src/pg_cron.c
    symbols: [_PG_init, cron_error_severity, ShouldRunTask, ConfigReloadPending, MaxRunningTasks, cron_timezone]
  - path: src/job_metadata.c
    symbols: [CronHost, EnableSuperuserJobs, ScheduleCronJob, CronTableDatabaseName]
  - path: src/task_states.c
    symbols: [LaunchActiveJobs, RefreshTaskHash]
  - path: include/job_metadata.h
    symbols: [CronHost, EnableSuperuserJobs, CronJobCacheValid]
  - path: include/pg_cron.h
    symbols: [CronTableDatabaseName, LaunchActiveJobs]
---

# cron.* GUC 参数族与生效级别

## 先讲个场景

运维接到两个需求：一是把 pg_cron 的元数据从 `postgres` 库挪到业务库 `ops`，二是把调度器的日志从 `WARNING` 降到 `DEBUG1`，好排查一条总是不按时触发的任务。两个需求都属于"改个参数"，于是他把两行一起写进 `postgresql.conf`：

```
cron.database_name = 'ops'
cron.log_min_messages = 'debug1'
```

然后执行 `SELECT pg_reload_conf();`，返回 `t`。日志里出现了 `DEBUG` 级别的调度器输出，第二个需求成了；可是 `cron.job` 表还在 `postgres` 库里，第一个需求没成。没有任何报错，没有任何提示，两个参数一行之隔，一个生效一个不生效。

这就是 `cron.*` 参数族最容易踩的坑：**它不是一组同质的开关，而是按"谁能改、什么时候读"分成三档的**。`cron.log_min_messages` 的 context 是 `PGC_SIGHUP`，reload 就能改；`cron.database_name` 的 context 是 `PGC_POSTMASTER`，只有 postmaster 启动那一刻读一次，reload 只会把它标记成"待重启"，值压根进不了内存。更麻烦的是，`pg_reload_conf()` 在两种上下文里的日志级别不一样——postmaster 里报 `LOG`，普通后端里只报 `DEBUG3`，于是运维在会话里看日志，什么都看不见。

更阴的一层在运行期：`ALTER SYSTEM SET cron.max_running_jobs = 64;` 加 `pg_reload_conf()`，然后 `SELECT * FROM pg_settings WHERE name = 'cron.max_running_jobs';` 看到 `setting` 还是旧的、`pending_restart` 却是 `t`。这个 `t` 是内核给的唯一线索——它说明"配置文件里已经是 64 了，但进程里的变量还是旧值"。

还有第三层：`ALTER SYSTEM SET cron.max_running_jobs = 64;` 之后你重启了，`setting` 变成 64，但实际并发还是没到 64。因为 launcher 起来之后会拿 `MaxConnections`、`max_files_per_process`、`RLIMIT_NOFILE`、`max_worker_processes` 各压它一次。**配置值、内存里的变量、真正生效的上限，是三个不同的东西**。

看懂这一页，你会得到三样东西：一张"哪个参数改完要重启"的对照表，一套"为什么 reload 之后没有提示"的解释，以及一条判断"我改的这个值到底有没有生效"的排查路径。

## 一句话职责

`cron.*` 参数族是 pg_cron 与运维之间的唯一配置面：`_PG_init` 在预加载窗口里用十二次 `DefineCustom*Variable` 调用登记十一个参数，把每个参数绑到一个静态全局变量上，并声明它的 context——八个 `PGC_POSTMASTER`（改完必须重启）、三个 `PGC_SIGHUP`（改完 `pg_reload_conf()` 即生效），没有一个是 `PGC_USERSET`，因此这十一个值在运行期只能由 postmaster 或 launcher 自己写入，普通会话连 `SET` 都会被拒绝。

## 机制是什么

### 它解决什么

三个问题，一个比一个具体：

1. **把"部署形态"从编译期搬到配置期**。元数据放哪个库、任务走 libpq 会话还是后台工作进程、连库用哪个 host、并发上限多少、调度按时区算——这些在 Vixie cron 里是编译常量或者 `/etc/crontab` 里的固定格式，在 pg_cron 里必须能在装完之后按集群调整。十一个参数覆盖的正是这几件事，而且**每一个都直接对应代码里一个被读的全局变量**，不存在"配了但没人读"的参数。
2. **让"改完要不要重启"这件事变成类型系统的一部分**。`PGC_POSTMASTER` 与 `PGC_SIGHUP` 不是注释，是内核在 `set_config_option` 里逐条判的闸门。声明成 `PGC_POSTMASTER`，会话里 `SET` 直接报"cannot be changed without restarting the server"，reload 只打一条待重启提示；声明成 `PGC_SIGHUP`，reload 就真的会重新赋值。**用错 context 的代价不是"不生效"，而是"不生效且不告诉你"**，这就是它值得单独成页的原因。
3. **让参数值在进程树里保持一致**。launcher 是 postmaster 的子进程，它读的是继承下来的全局变量，不是每轮去查 GUC 表。把 `cron.database_name` 定成 `PGC_POSTMASTER`，等于声明"这个值在进程树建好那一刻冻结"，从而保证"配置文件里写的库"和"launcher 连的库"永远是同一个。如果它能被会话改，launcher 手里的值和 GUC 表里的值就会永久分叉。

### 它不解决什么

四条边界，每一条都容易被误当成参数的能力：

- **不提供任务级配置**。`cron.*` 全是集群级或进程级开关，`cron.job` 表里没有任何一列是"这个任务用哪个时区""这个任务走哪条执行路径"。想让某一条任务走 bgworker、另一条走 libpq，做不到——`cron.use_background_workers` 是全局的。
- **不做语义校验**。`cron.database_name` 是自由字符串，写一个不存在的库名照样能启动，要等 launcher 调 `BackgroundWorkerInitializeConnection` 才失败；`cron.host` 同理，写错的 host 只在 libpq 路径第一次连库时暴露。唯一带检查钩子的是 `cron.timezone`，而它校验的是"是不是一个已知时区"，不是"这个时区对你的任务合不合适"。
- **不负责热下发到已存在的会话**。`PGC_SIGHUP` 参数在 reload 后只影响"这一轮重新读配置的进程"。别的后端里那份全局变量不会自动跟着变——它们各自处理自己的 `ConfigReloadPending`。pg_cron 里真正把新值用起来的，只有 launcher 自己那段循环。
- **不保证"配了就一定生效"**。`cron.max_running_jobs` 的上界在定义期就按 `MaxConnections` 或 `max_worker_processes` 算好了，超界的值在占位符重放阶段被降级成默认值，只留一条 `WARNING`；就算在界内，launcher 起来后还会再夹一次。**这个参数有两次收敛，配置只是第一次输入**。

### 上下游是谁

- **上游**：`postgresql.conf` 与 `postgresql.auto.conf`（`ALTER SYSTEM` 写的就是后者）由 `ProcessConfigFile` 解析。对形如 `cron.xxx` 的合法自定义名，第一遍遍历只检查语法，第二遍应用时才建占位符变量。`pg_reload_conf()` 给 postmaster 发 `SIGHUP`，置 `ConfigReloadPending`，各进程在自己的主循环里调 `ProcessConfigFile(PGC_SIGHUP)`。
- **下游**：十一个参数各自的下游都在代码里，且分三处：`src/pg_cron.c` 里八个（`CronTableDatabaseName`、`CronLogStatement`、`CronLogRun`、`UseBackgroundWorkers`、`MaxRunningTasks`、`CronLogMinMessages`、`cron_timezone`、`CronDomDowAndLogic`），`src/job_metadata.c` 里两个（`CronHost`、`EnableSuperuserJobs`），`src/task_states.c` 里一个（`LaunchActiveJobs`）。
- **邻居**：`pg_cron.sql` 开头那个 `DO` 块用 `current_setting('cron.database_name')` 拒绝在错误的库里建扩展——**它是十一个参数里唯一被 SQL 层读到的一个**，而且读的不是 launcher 的变量，是当前会话的 GUC 表。

<figure class="wiki-viz" data-viz="pgcron-guc-matrix" data-kind="matrix-grid" data-title="十一个 cron.* 参数的 context、绑定变量与下游读取点对照格"></figure>

## 数据结构长什么样

### 十二次调用，十一个参数

`_PG_init` 里连续十二个 `DefineCustom*Variable`，按源码顺序：

| # | 参数 | 类型 | 绑定变量 | 默认值 | context | 定义在 |
|---|---|---|---|---|---|---|
| 1 | `cron.database_name` | string | `CronTableDatabaseName` | `"postgres"` | `PGC_POSTMASTER` | `src/pg_cron.c` |
| 2 | `cron.log_statement` | bool | `CronLogStatement` | `true` | `PGC_POSTMASTER` | `src/pg_cron.c` |
| 3 | `cron.log_run` | bool | `CronLogRun` | `true` | `PGC_POSTMASTER` | `src/pg_cron.c` |
| 4 | `cron.enable_superuser_jobs` | bool | `EnableSuperuserJobs` | `true` | `PGC_POSTMASTER` | `src/job_metadata.c` |
| 5 | `cron.host` | string | `CronHost` | `"localhost"` | `PGC_POSTMASTER` | `src/job_metadata.c` |
| 6 | `cron.use_background_workers` | bool | `UseBackgroundWorkers` | `false` | `PGC_POSTMASTER` | `src/pg_cron.c` |
| 7 | `cron.launch_active_jobs` | bool | `LaunchActiveJobs` | `true` | `PGC_SIGHUP` | `src/task_states.c` |
| 8 | `cron.max_running_jobs`（会话路径） | int | `MaxRunningTasks` | `min(MaxConnections, 32)` | `PGC_POSTMASTER` | `src/pg_cron.c` |
| 9 | `cron.max_running_jobs`（bgworker 路径） | int | `MaxRunningTasks` | `min(max_worker_processes - 1, 5)` | `PGC_POSTMASTER` | `src/pg_cron.c` |
| 10 | `cron.log_min_messages` | enum | `CronLogMinMessages` | `WARNING` | `PGC_SIGHUP` | `src/pg_cron.c` |
| 11 | `cron.timezone` | string | `cron_timezone` | `"GMT"` | `PGC_POSTMASTER` | `src/pg_cron.c` |
| 12 | `cron.match_dom_and_dow` | bool | `CronDomDowAndLogic` | `false` | `PGC_SIGHUP` | `src/pg_cron.c` |

第 8、9 两行是同一个参数的两次定义：第 7 个参数 `cron.use_background_workers` 刚刚把 `UseBackgroundWorkers` 从配置文件读成真实值，紧接着的 `if (!UseBackgroundWorkers) ... else ...` 按这个值挑一支执行，所以**每次启动只有一个 `DefineCustomIntVariable` 真的跑了，另一个分支的代码根本没被执行**。这就是"十二次调用、十一个参数"的全部原因。

### 每个参数带着哪几样东西

一次 `DefineCustom*Variable` 传的东西不多，但每一项都有后果：

| 位置 | 内容 | 谁看它 |
|---|---|---|
| 第 1 个 | 名字，必须形如 `a.b` | `valid_custom_variable_name` 只查语法；`pg_settings.name` 就是它 |
| 第 3 个 | 一句话描述 | `pg_settings.short_desc`，`\dconfig` 与文档生成用它 |
| 第 4 个 | `&变量` | **唯一的数据通路**：GUC 系统拿这个地址直接写内存 |
| 第 5 个 | boot_val | `check_GUC_init` 用它核对 C 变量初值，`RESET` 也回到它 |
| 第 6 个 | `GucContext` | 决定"谁能在什么时候改"，全页主角 |
| 第 7 个 | `GUC_SUPERUSER_ONLY` | 十一个参数全部带它，非超级用户看不见这些行 |
| 后三个 | check / assign / show 钩子 | 只有 `cron.timezone` 用了第一个 |

`GUC_SUPERUSER_ONLY` 的效果比名字窄：它不阻止谁去改（`PGC_POSTMASTER` 与 `PGC_SIGHUP` 已经让普通会话改不了了），它阻止的是**看**。`ConfigOptionIsVisible` 里判的是"当前用户有没有 `pg_read_all_settings` 的角色特权"，没有就把这一行从 `pg_settings` 里过滤掉。所以普通用户 `SELECT * FROM pg_settings WHERE name LIKE 'cron.%'` 得到零行，不是因为参数不存在，是因为看不见。

### 三个"默认值"不是一回事

一个 GUC 变量在内存里同时存着三份值，`cron.*` 的坑大多出在把它们混为一谈：

- **boot_val**：`DefineCustom*Variable` 第 5 个参数传的那个字面量，编译进代码，`RESET` 回到它。
- **reset_val**：本层配置的"缺省"，reload 时被重新算一遍，通常等于配置文件里的值。
- **value**：此刻真正生效的值，也是绑定变量里的内容。

`check_GUC_init` 在 `DefineCustom*Variable` 的公共入口里用 boot_val 核对 C 变量初值，四个类型的宽严完全不同，这张表解释了为什么 `pg_cron.c` 里的全局变量初值长成那样：

| 类型 | 判定 | 对应变量 |
|---|---|---|
| bool | 只在"变量为真且 boot_val 为假"时报错 | 六个 bool 的初值都等于各自 boot_val |
| int | **放行 0**，其余必须等于 boot_val | `MaxRunningTasks = 0` 靠这条豁免过审 |
| string | 放行 `NULL`，否则必须与 boot_val 相同 | `cron_timezone = NULL` 靠这条豁免 |
| enum | 必须严格等于 boot_val | `CronLogMinMessages = WARNING` |

`MaxRunningTasks = 0` 是这里最值得记住的一处：它的 boot_val 是个运行时算出来的数（`min(MaxConnections, 32)` 之类），不可能写成常量初值，于是只能填 0，而 0 恰好是"范围下界"这个合法值。**内核给 int 类型留的这个 0 豁免，正是为这类"默认值算不出来"的参数准备的**。

### 跨文件的那几个变量

十一个变量里只有三个是跨文件可见的，其余八个都是 `static`：

- `CronTableDatabaseName` 与 `LaunchActiveJobs` 声明在 `include/pg_cron.h`；
- `CronHost` 与 `EnableSuperuserJobs` 声明在 `include/job_metadata.h`。

这个划分不是随手写的：`CronTableDatabaseName` 被 `src/job_metadata.c` 的 `ScheduleCronJob` 读（用户没给 database 参数时拿它当默认），`LaunchActiveJobs` 被 `src/task_states.c` 自己定义又只在自己文件里用，`CronHost` 与 `EnableSuperuserJobs` 被 `pg_cron.c` 一侧完全不需要。**"谁是 static、谁进头文件"精确对应"谁跨文件读"，没有为了整齐而多暴露一个**。

<figure class="wiki-viz" data-viz="pgcron-guc-slots" data-kind="collection-state" data-title="十一个全局槽位与十二次登记的绑定关系：哪一次调用落进哪个变量"></figure>

## 怎么实现的

### 第一步：定义期的五个必需参数

`DefineCustomStringVariable` 这类函数虽然签名不同，公共部分都由 `init_custom_variable` 收口，它做四件事：检查 context 合法性、拒绝 `GUC_LIST_QUOTE`、分配 `config_generic`、填 name/context/flags/vartype。检查 context 那一段是整页的物理基础：

```c
	if (context == PGC_POSTMASTER &&
		!process_shared_preload_libraries_in_progress)
		elog(FATAL, "cannot create PGC_POSTMASTER variables after startup");
```

`FATAL` 不是手滑写成的大写。注释给的理由是"我们不知道调用方已经在这之前挂上了什么钩子"——抛 `ERROR` 会留下一个半初始化的模块，而 `FATAL` 让进程整个死掉，postmaster 重启它，恢复到干净状态。**这条规则把所有 `PGC_POSTMASTER` 自定义参数的出生窗口压进了预加载那几行**，也解释了为什么 `cron.*` 的定义必须写在 `_PG_init` 里而不是某个 SQL 函数里。

### 第二步：为什么十一个全是 GUC_SUPERUSER_ONLY

十一次调用传的第 7 个参数一模一样（两次 `max_running_jobs` 定义也都带着它，所以严格说是十二次）。理由分两层：第一层是安全，`cron.database_name` 决定 launcher 连哪个库、`cron.host` 决定它连到哪台机器、`cron.enable_superuser_jobs` 决定能不能以超级用户身份跑任务——这些都是提权面，不能让普通角色读。第二层更微妙：`cron.max_running_jobs` 的上下界依赖 `MaxConnections`，而 `MaxConnections` 本身是超级用户才能改的，把派生参数暴露给普通用户只会制造"看得到但改不了、而且看不懂为什么"的困惑。

### 第三步：max_running_jobs 的两次定义

这个参数是唯一一个定义体被 `if` 劈成两半的：

```c
	if (!UseBackgroundWorkers)
		DefineCustomIntVariable(..., &MaxRunningTasks,
			(MaxConnections < 32) ? MaxConnections : 32,
			0, MaxConnections, PGC_POSTMASTER, ...);
	else
		DefineCustomIntVariable(..., &MaxRunningTasks,
			(max_worker_processes - 1 < 5) ? max_worker_processes - 1 : 5,
			0, max_worker_processes - 1, PGC_POSTMASTER, ...);
```

为什么不能合成一个"下界 0、上界取两者较大"的定义：两条执行路径消耗的是两种不同的资源。默认路径每个并发任务开一个 libpq 连接，占一个 `max_connections` 槽位；bgworker 路径每个任务占一个 `max_worker_processes` 槽位。上界若取大的那个，用户在 bgworker 模式下就能把并发设到超过后台进程数，然后看着一批任务卡在 `WAITING` 永远起不来。**用一个 `if` 换掉一整类"配得进但跑不起来"的事故，这笔交易很划算**。

这里还有个时序依赖值得单说：`if` 判的 `UseBackgroundWorkers` 是上一个 `DefineCustomBoolVariable` 刚写进去的值，也就是配置文件里的值，不是 C 初值 `false`。这件事能成立，靠的是**配置文件在预加载之前就被读完**——如果顺序反过来，这个分支永远走 `!UseBackgroundWorkers` 那一支。

### 第四步：cron.timezone 的检查钩子

十一个参数里只有它带了 check 钩子，传的是内核导出的 `check_timezone`（声明在 `utils/guc_hooks.h`，实现在 `commands/variable.c`）。这个钩子做三件事：接受 `INTERVAL '...'` 与纯数字小时这两种偏移写法、其余按名字调 `pg_tzset` 查时区库、最后拒绝带闰秒的时区。它的 `extra` 输出是一个 `pg_tz *`，由 assign 钩子拿去装进会话时区变量。

复用它的收益是双向的：`cron.timezone` 接受的写法与内核 `timezone` 参数**逐字一致**（`'PRC'`、`'Asia/Shanghai'`、`'8'`、`INTERVAL '8 hours'` 都行），而且时区库只加载一次。自己写一份校验，迟早会和内核的写法分叉。这也是 `pg_cron.c` 顶部那段头文件切换的来源：钩子类型的声明在 16 之前放在 `commands/variable.h`，之后搬到 `utils/guc_hooks.h`。

### 第五步：log_min_messages 的枚举表与本地副本

`cron.log_min_messages` 是唯一一个枚举型参数，它需要一个 `config_enum_entry` 数组。数组从哪来，取决于 PostgreSQL 版本：

```c
#if PG_VERSION_NUM < 190000
#define PG_SIG_IGN SIG_IGN
static const struct config_enum_entry server_message_level_options[] = {
	{"debug5", DEBUG5, false},
	...
	{"panic", PANIC, false},
	{NULL, 0, false}
};
#endif
```

19 之前内核不把这个表当对外符号，pg_cron 只能逐条手抄十三项（`debug5` 到 `panic`，外加一个把 `debug` 别名到 `DEBUG2` 的项）。19 起内核在 `utils/guc.h` 里 `extern` 了它，于是本地副本被 `#if` 关掉。**这是枚举型 GUC 的固有代价：合法值集合是一张需要跟内核同步的表**。抄漏一项，用户设一个内核认识、pg_cron 不认识的值就会被拒，而错误信息只会说"invalid value"，不会说"你少抄了一项"。

### 第六步：PGC_POSTMASTER 的三道闸

同一个 context 声明，在三个不同时刻表现完全不同，这是全页最需要背下来的一张表：

1. **定义期**：不在预加载窗口里定义 → `elog(FATAL)`。
2. **运行期会话 `SET`**：`set_config_option` 走到 `case PGC_POSTMASTER`，发现 `context != PGC_POSTMASTER` → `ERROR: parameter "cron.database_name" cannot be changed without restarting the server`。
3. **reload 期**：`ProcessConfigFile` 以 `PGC_SIGHUP` 上下文重读，落进 `prohibitValueChange = true` 分支，**先算出新值再比**（因为存在规范化与检查钩子，不能直接比字符串）；值真的变了就置 `GUC_PENDING_RESTART` 并报同一条消息，然后**放弃这次赋值**。

第三点的"先算再比"值得停一下：同一个值写成 `'PRC'` 和 `'Asia/Shanghai'` 是两个字符串同一个时区，如果直接比原文，reload 会误判成"变了"从而每次都提示要重启。内核的做法是把新值走完钩子、算出最终可存储的形式再比较，相等就静默通过。**所以"reload 之后没有提示"既可能是没变，也可能是根本没读到——这两种情况要靠 `pending_restart` 区分**。

### 第七步：PGC_SIGHUP 的两步生效

把 context 改成 `PGC_SIGHUP` 只是拿到了"允许被 reload 改"的资格，真让新值生效的是 launcher 主循环里那段代码：

```c
		if (ConfigReloadPending)
		{
			ProcessConfigFile(PGC_SIGHUP);
			SetConfigOption("log_min_messages", cron_error_severity(CronLogMinMessages),
							PGC_POSTMASTER, PGC_S_OVERRIDE);
			ConfigReloadPending = false;
			CronJobCacheValid = false;
		}
```

四行各自有话说。`ProcessConfigFile(PGC_SIGHUP)` 重读配置文件并把三个 `PGC_SIGHUP` 参数的绑定变量就地改写——注意它是**在 launcher 这个进程里**跑的，改的是 launcher 自己那份全局变量，跟别的后端毫无关系。

`SetConfigOption("log_min_messages", ...)` 这一步才是真把日志级别用起来：`cron.log_min_messages` 的值经 `cron_error_severity` 翻成 `"DEBUG1"` 这样的字符串，再以 `PGC_S_OVERRIDE` 的源写进**内核的 `log_min_messages`**。源用 `PGC_S_OVERRIDE` 是为了绕过优先级比较，确保这个值一定盖过配置文件里那个全局设置；context 用 `PGC_POSTMASTER` 是因为只有它能强改。**换句话说，`cron.log_min_messages` 不是一个"被读的参数"，而是一条"往内核参数里灌值的指令"**。

`ConfigReloadPending = false` 清标志，`CronJobCacheValid = false` 强制下一轮 `RefreshTaskHash`——这一步是 `cron.launch_active_jobs` 能热改的全部机关。

### 第八步：launch_active_jobs 的第三跳

`cron.launch_active_jobs` 的值落到 `isActive` 上，中间隔了一个函数：

```c
		task->isActive = LaunchActiveJobs && job->active;
```

这一行在 `RefreshTaskHash` 里。它把两个布尔量做与：一个是 GUC（全局开关），一个是 `cron.job.active` 列（单任务开关）。所以关掉 `cron.launch_active_jobs` 的效果不是"删任务"，而是"所有任务算出来的 `isActive` 都是假"——主循环里 `ManageCronTask` 看到 `isActive` 为假就走 `RemoveTask` 把状态槽位删掉，任务从此不再推进；把开关打开、再触发一次刷新，任务又都回来了。**这条"可逆"性质是它与 `cron.unschedule` 的本质区别**，也是 README 里"不需要重启就能禁用全部任务"那句话的实现。

关键在"再触发一次刷新"：`isActive` 只在 `RefreshTaskHash` 里算，而 `RefreshTaskHash` 只在 `CronJobCacheValid` 为假时跑。所以第七步那句 `CronJobCacheValid = false` 不是可选的优化，**没有它，热改 `cron.launch_active_jobs` 会成功改到变量、但永远不会改到任何一个任务的 `isActive`**。

### 第九步：占位符机制，先写配置后装扩展

配置文件里写 `cron.database_name = 'ops'` 时，扩展可能还没被加载（甚至还没装）。`ProcessConfigFile` 的处理是：名字语法合法就先收下，第二遍应用时给它建一个 `GUC_CUSTOM_PLACEHOLDER` 变量，把值和来源堆在占位符里。

等 `_PG_init` 真的跑到 `DefineCustomStringVariable`，`define_custom_variable` 发现同名占位符存在，于是：先把真实变量初始化成默认值，替换哈希表里的条目，再把占位符里那一串 reset 值、当前值、以及堆栈里的历史值**按原顺序重放**一遍。重放时若某个值不合法（比如 `cron.max_running_jobs` 超出上界），处理方式是**打 WARNING 然后继续**，而不是抛 ERROR——注释写得很直白：不能因为一个坏值把"正在加载中的模块"打断。

这条机制有两个方向相反的后果。好的一面是部署顺序自由：先写配置、后装扩展、再重启，值会被正确接上。坏的一面是**拼写错误的参数名会变成一个永远没人认领的合法占位符**——`cron.databse_name` 静默作废，pg_cron 看到的是默认值 `postgres`，而配置文件里那一行看起来完全正常。

### 第十步：launcher 启动时的二次夹逼

`cron.max_running_jobs` 从配置文件到"真正允许几个任务同时跑"，要过两道。第一道是定义期的上下界（`0 .. MaxConnections` 或 `0 .. max_worker_processes - 1`），超界的值在占位符重放阶段被降级成默认值。第二道在 `PgCronLauncherMain` 里：

```c
	if (MaxConnections < MaxRunningTasks)
		MaxRunningTasks = MaxConnections;
	if (max_files_per_process < MaxRunningTasks)
		MaxRunningTasks = max_files_per_process;
	...
	if (MaxRunningTasks <= 0)
		MaxRunningTasks = 1;
```

中间还有 `RLIMIT_NOFILE`（POSIX）或 `_getmaxstdio()`（Windows），以及 bgworker 模式下的 `max_worker_processes - 1`。这一段的设计意图很明确：**GUC 给的是"我想要多少"，launcher 算的是"这台机器上真能开多少"**。每个并发任务要一个连接、一个 socket 文件描述符，文件描述符上限低于连接数上限时，先撞的是描述符。

最后那个"小于等于 0 就取 1"是最容易被忽略的一行：管理员把 `cron.max_running_jobs` 设成 0，本意可能是"暂停调度"，但代码把它折成 1。真要停调度，得用 `cron.launch_active_jobs = off`。**0 在这个参数上不表示"停"，只表示"下界"**。

<figure class="wiki-viz" data-viz="pgcron-guc-bounds" data-kind="curve-plot" data-title="三个上限谁先撞：MaxConnections、max_worker_processes 与 max_running_jobs 的交点"></figure>

### 第十一步：跨版本的账

`cron.*` 这一段的条件编译不算多，但每一处都对应一次内核接口变更：

- **`< 190000` 自己复制 `server_message_level_options`**：19 之前不是对外符号。同一条 `#if` 里还有 `#define PG_SIG_IGN SIG_IGN`，因为旧版本的 `port.h` 没有这个宏。
- **`>= 160000` 引 `utils/guc_hooks.h`，否则引 `commands/variable.h`**：GUC 钩子的声明搬了家，`check_timezone` 的签名依赖它。
- **`PG_VERSION_NUM < 150000` 自己复制一份 `error_severity`**：注释写着 "copied from elog.c"，因为旧版本不导出它，而 `bgw_generate_returned_message` 需要把 `elevel` 数字翻成 `"ERROR"` 这样的前缀。
- **`< 100000` 才填 `worker.bgw_main`**：这条不在参数族里，但它和参数族共享同一个 `_PG_init`，属于同一次接口演进。

四处合起来说明一件事：**参数族是最容易被内核演进波及的代码，因为它同时依赖枚举表、检查钩子的声明位置、和错误级别到字符串的映射**。这三样在十年里没有一样没动过。

### 第十二步：为什么没有 PGC_USERSET

十一个参数一个 `PGC_USERSET` 都没有，这不是保守，是三条硬约束共同推出来的：

- `CronTableDatabaseName` 决定 launcher 连哪个库，而 launcher 只连一次（`BackgroundWorkerInitializeConnection` 在启动时调用）。会话改了它，launcher 不会跟着改，值会分叉。
- `MaxRunningTasks` 要参与上界计算，如果能在会话里改，`CanStartTask` 里那个 `RunningTaskCount < MaxRunningTasks` 就会在 launcher 进程里用着被别的进程改过的值——而它们根本不是同一块内存。
- `UseBackgroundWorkers` 决定的是**定义期走哪一支**。它在 `_PG_init` 里被读一次，之后连"改"的语义都不存在：改它需要重新定义参数，重新定义参数需要重启。

**"能不能在会话里改"这件事，在这里不是策略选择，而是由"这个值什么时候被读"决定的**。被启动期读的，只能是 `PGC_POSTMASTER`；被每轮主循环读的，才有资格做 `PGC_SIGHUP`。

## 一次操作里数据怎么变

拿一次 `SELECT pg_reload_conf();` 走完，前提是 `postgresql.conf` 里同时改了 `cron.database_name` 与 `cron.log_min_messages`，launcher 正在跑。

| 步 | 谁在动 | 动作 | 关键状态 |
|---|---|---|---|
| 0 | 起点 | 配置文件已改，尚未 reload | 内存里 `CronTableDatabaseName = "postgres"`、`CronLogMinMessages = WARNING` |
| 1 | 会话 | `pg_reload_conf()` 给 postmaster 发 `SIGHUP` | postmaster 的 `ConfigReloadPending = true` |
| 2 | postmaster | `ProcessConfigFile(PGC_SIGHUP)` | 读到一个变了的 `PGC_POSTMASTER` 与一个变了的 `PGC_SIGHUP` |
| 3 | postmaster | `cron.database_name` 走 `prohibitValueChange` | 置 `GUC_PENDING_RESTART`，报一条 `LOG`，**赋值被放弃** |
| 4 | postmaster | `cron.log_min_messages` 直接赋值 | 绑定变量 `CronLogMinMessages = DEBUG1` |
| 5 | 会话 | 查 `pg_settings` | `cron.database_name` 的 `pending_restart` 为 `t`，`setting` 仍是 `postgres` |
| 6 | launcher | 收到 `SIGHUP`，下一轮开头发现 `ConfigReloadPending` | 进入 reload 分支 |
| 7 | launcher | `ProcessConfigFile(PGC_SIGHUP)` | 它自己那份 `CronLogMinMessages` 也是 `DEBUG1` 了 |
| 8 | launcher | `SetConfigOption("log_min_messages", "DEBUG1", ...)` | 内核的 `log_min_messages` 被灌成 `DEBUG1` |
| 9 | launcher | `CronJobCacheValid = false` | 下一轮必定重读任务表 |
| 10 | launcher | `RefreshTaskHash` | 每条任务重算 `isActive = LaunchActiveJobs && job->active` |
| 11 | 结果 | 日志变详细，元数据库没变 | 库名仍是 `postgres`，要等下次重启才可能变 |

四点值得留意。

**第一，第 3 步和第 4 步在同一个函数、相邻的两次调用里，行为完全不同**。区别只来自定义期传的那个 context，运行期没有任何额外判断。所以"这个参数改完要不要重启"在读源码时是查表，在运行时是内核查表——两次查的是同一张表。

**第二，第 5 步的 `pending_restart` 是运维唯一的线索**。它由 `GUC_PENDING_RESTART` 这个状态位翻出来，而这个位只在 `PGC_POSTMASTER` 参数的重载路径上被设或清：新值与当前值不等就置位、相等就清位。所以把配置文件里的值改回原样再 reload，标记会自己消失——它的语义精确到"配置文件里有个值等着重启才能生效"，不包括"你改了但改错了"。

**第三，第 6 步 launcher 收到的 `SIGHUP` 与 postmaster 收到的是同一个信号，但两者的处理完全不同**。postmaster 处理完就结束了（它不能改自己的 `PGC_POSTMASTER` 值）；launcher 处理完还要多做两件事——灌 `log_min_messages`、置缓存失效。**"参数可 reload" 是资格，"这段循环"才是实现**。

**第四，第 9 步与第 10 步之间没有别的入口**。`CronJobCacheValid` 只有两个地方会被置假：relcache 失效回调和这里。所以如果哪天有人删掉第 9 步那一行，`cron.launch_active_jobs` 会退化成"改得进去、但要等下一次别人改表才生效"——一个只在 SIGHUP 后才暴露的隐蔽 bug。

**第五，整个过程中没有任何一步会去改 `postgresql.conf`**。配置文件是输入，不是输出；第 3 步那个被放弃的赋值只存在于内存里的 `reset_val` 与状态位中，磁盘上那一行从头到尾没被动过。所以重启之后它会再走一遍同样的路径：读文件、算出新值、发现与当前值不同、这次因为是在启动期所以真的赋进去。**"reload 不生效"与"重启就生效"用的是同一份配置、同一个解析器，区别只在调用时传的 context**。

<figure class="wiki-viz" data-viz="pgcron-guc-reload" data-kind="state-diff" data-title="一次 pg_reload_conf 前后：哪个变量被改写、哪个只拿到一个待重启标记"></figure>

## 关键取舍

### 取舍一：全部锁在 POSTMASTER 与 SIGHUP，不给 PGC_USERSET

代价是：**没有任何参数能在会话里临时覆盖**。想试一个不同的时区、想在当前会话把日志调细一点，都做不到——`SET cron.timezone = 'PRC'` 直接报 "cannot be changed now"。调试时只能改配置文件、reload、观察、再改回来。

换成给几个参数开 `PGC_USERSET` 会怎样：`cron.log_min_messages` 看起来最适合——但它改的是 launcher 进程的内核 `log_min_messages`，而 launcher 不是你那个会话的子进程，你设的值传不过去。`cron.timezone` 也一样，调度判定发生在 launcher 里。**这些参数的读者全都不是"当前会话"，`PGC_USERSET` 在这里连语义都凑不出来**。

### 取舍二：max_running_jobs 写两个互斥定义，而不是一个宽范围

代价是：同一个参数在两套配置下有不同的默认值与不同的合法上界，`pg_settings` 里看到的 `max_value` 会随 `cron.use_background_workers` 变化。这会让"照抄别人的 `cron.max_running_jobs = 40`"变成一个不可移植的建议——在 bgworker 模式、`max_worker_processes = 8` 的机器上，这个值超界、被降级成默认值，只留一条 `WARNING`。

换成"上界统一取 `max(max_connections, max_worker_processes - 1)`"会怎样：定义简单了，但 bgworker 模式下用户能把并发设到超过后台进程数，然后看到一批任务永远停在 `WAITING`。**这里用一点定义期的复杂度，换掉了运行期一整类"配得进但跑不起来"的排查**。

### 取舍三：复用内核 check_timezone，而不是自己写时区校验

代价是：`cron.timezone` 的可接受写法被内核版本绑死——内核接受 `INTERVAL '8 hours'` 这种古怪写法，`cron.timezone` 就会一起接受；内核拒绝闰秒时区，`cron.timezone` 也一起拒绝。而且钩子声明的位置在 16 变了，多一处条件编译。

换成自己维护一张时区白名单会怎样：得自己处理"时区名规范化"（`PRC` 与 `Asia/Shanghai` 是同一个）、自己处理偏移写法、自己跟随 tzdata 更新。**任何一处跟不上，就会出现"内核认、pg_cron 不认"的分叉，而这种分叉的表现是任务按错时区跑，比报错难查得多**。

### 取舍四：launcher 启动时再夹一次，而不是信任 GUC

代价是：`cron.max_running_jobs` 的"配置值"和"生效值"可以不同，而且没有任何视图直接告诉你后者。要知道真实上限，得自己去读 `MaxConnections`、`max_files_per_process`、`RLIMIT_NOFILE`、`max_worker_processes` 再取最小——或者从 `pg_stat_activity` 里数同时跑着的任务数反推。

换成"GUC 说了算，不再夹"会怎样：用户在 `max_connections = 20` 的机器上设 `cron.max_running_jobs = 100`，然后一批任务在 `CRON_TASK_CONNECTING` 里排队等连接，超时后写进审计表的是 "connection failed"，而不是"连接数不够"。**在启动时夹一次，把一类"看起来像任务失败、其实是容量不足"的现象挡在了调度层之外**。

## 边界与常见误解

**误解一：以为 `pg_reload_conf()` 能让 `cron.database_name` 生效。** 不能。它是 `PGC_POSTMASTER`，reload 只会把它标记成 `GUC_PENDING_RESTART` 并放弃赋值。判断办法是查 `pg_settings` 的 `pending_restart` 列：`t` 表示"配置文件里有新值，等重启"。真正的切换要 `pg_ctl restart`。

**误解二：以为 reload 之后没提示就是改成功了。** 恰恰相反。`PGC_POSTMASTER` 参数在 reload 时的提示走 `ereport(elevel, ...)`，而 `elevel` 在 `ProcessConfigFile` 里按"是不是在 postmaster 里"分流：postmaster 是 `LOG`，普通后端是 `DEBUG3`。所以在会话里执行 `pg_reload_conf()` 之后去看日志，很可能看到的是"什么都没有"。**"没提示"是日志级别造成的，不是"改成功了"的意思**。

**误解三：以为 `SET cron.log_min_messages = 'debug1'` 能临时调日志。** 会报 `ERROR: parameter "cron.log_min_messages" cannot be changed now`。`PGC_SIGHUP` 在 `set_config_option` 里的判定是"上下文必须是 `PGC_SIGHUP` 或 `PGC_POSTMASTER`"，会话的 `SET` 两者都不是。要改只能 `ALTER SYSTEM SET` 加 `SELECT pg_reload_conf();`。

**误解四：以为改 `cron.log_min_messages` 就是在改内核的 `log_min_messages`。** 它是两个变量。`cron.log_min_messages` 是 pg_cron 自己的枚举参数，值经 `cron_error_severity` 翻成字符串后被 `SetConfigOption` 灌进 launcher 进程的 `log_min_messages`。所以它只影响 launcher 这个进程的日志（包括它替任务打的那几条），不影响别的后端，也不影响 `postgresql.conf` 里那个全局值。

**误解五：以为 `cron.max_running_jobs` 设成多少就是多少。** 两次收敛：定义期按 `MaxConnections` 或 `max_worker_processes - 1` 卡上界，超界值降级成默认值并只留 `WARNING`；launcher 启动时再按连接数、`max_files_per_process`、文件描述符上限各夹一次，最后还有一个"小于等于 0 就取 1"的兜底。**设 0 不等于停调度，要停调度用 `cron.launch_active_jobs = off`**。

**误解六：以为 `cron.host` 对 bgworker 模式也有用。** 它的 long_desc 直接写着 "This setting has no effect when background workers are used."。这个值在 `ScheduleCronJob` 里被写进 `cron.job.nodename` 列（建任务时取一次），而 bgworker 路径执行任务时压根不读 `nodename`——它用 DSM 把数据库名、用户名、命令传给 worker，自己连库。所以改 `cron.host` 对已经建好的任务也不会回溯修改 `nodename`。

**误解七：以为 `cron.enable_superuser_jobs = off` 只挡住新建任务。** 它有三个作用点：`ScheduleCronJob` 里拒绝"为超级用户建任务"、`cron_alter_job` 里拒绝"把任务改到超级用户名下"、以及 `TupleToCronJob` 里**把已有的超级用户任务整条跳过**并发一条 `WARNING`（"skipping job N since superuser jobs are currently disallowed"）。所以关掉它会让历史上以超级用户身份建的任务立即不再被调度，而不是"新任务不让建、老任务照跑"。

**误解八：以为 `cron.timezone` 决定任务里 SQL 的时区。** 它只影响**调度判定**：`ShouldRunTask` 用 `pg_localtime(&t, pg_tzset(cron_timezone))` 把当前时间换算成"这个时区现在是几分几号"，据此判位图。任务真的执行时，SQL 在另一个连接（或另一个 worker）里跑，`now()`、`current_date` 用的是那个会话/数据库的 `TimeZone`。**写 `0 9 * * *` 时，9 点是 `cron.timezone` 的 9 点；SQL 里写 `now()` 时，那个 now 是会话时区的 now**。

**误解九：以为参数名拼错会报错。** 只要形如 `cron.xxx` 语法合法，`ProcessConfigFile` 就静默收下并存进占位符。`cron.databse_name` 会变成一个永远没人认领的占位符，参数值静默作废。真正的拼写错误在 `pg_settings` 里表现为"少了那一行"，而不是"多了一行错的"。

**误解十：以为 `cron.launch_active_jobs = off` 会把任务删掉。** 它只让 `RefreshTaskHash` 算出的 `isActive` 全为假，主循环看到假就走 `RemoveTask` 把内存里的状态槽位删掉；`cron.job` 表一行不少、`active` 列也不变。重新打开并触发一次刷新，任务全部回来。**这是"暂停"而不是"删除"，也正因如此它才敢做成热改**。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/pg_cron.c` | `_PG_init` | 十二次 `DefineCustom*Variable` 与那个 `if` 分支所在 |
| `src/pg_cron.c` | `cron_error_severity` | 把 `cron.log_min_messages` 的枚举值翻成内核认识的字符串 |
| `src/pg_cron.c` | `ConfigReloadPending` | 主循环里判断"要不要重读配置"的标志 |
| `src/pg_cron.c` | `MaxRunningTasks` | 唯一一个定义期分两支、启动期再夹一次的变量 |
| `src/pg_cron.c` | `cron_timezone` | 唯一带 check 钩子的参数的绑定变量 |
| `src/pg_cron.c` | `ShouldRunTask` | `cron.timezone` 与 `cron.match_dom_and_dow` 的唯一读取点 |
| `src/job_metadata.c` | `ScheduleCronJob` | `cron.host`、`cron.enable_superuser_jobs`、`cron.database_name` 的第一个读取点 |
| `src/job_metadata.c` | `CronHost` | `cron.host` 的绑定变量，建任务时写进 `nodename` 列 |
| `src/job_metadata.c` | `EnableSuperuserJobs` | 三处权限判定共用的全局开关 |
| `src/job_metadata.c` | `CronTableDatabaseName` | 跨文件读取：用户没给 database 时的默认值 |
| `src/task_states.c` | `LaunchActiveJobs` | `cron.launch_active_jobs` 的绑定变量本体 |
| `src/task_states.c` | `RefreshTaskHash` | 把 GUC 与表里的 `active` 合成 `isActive` 的地方 |
| `include/pg_cron.h` | `CronTableDatabaseName` | 跨文件 GUC 变量的 extern 声明 |
| `include/pg_cron.h` | `LaunchActiveJobs` | 同上 |
| `include/job_metadata.h` | `CronHost` | 同上 |
| `include/job_metadata.h` | `EnableSuperuserJobs` | 同上 |

## 参考

- [pg_cron README 的 Extension settings 一节](https://github.com/citusdata/pg_cron/blob/main/README.md)：十一个参数的默认值与一句话说明，以及"sighup 级可用 `pg_reload_conf()` 完成、其余需重启"的官方表述，与本文的参数表逐条对得上。
- [PostgreSQL 文档：Setting Parameters](https://www.postgresql.org/docs/current/config-setting.html)：`postgresql.conf`、`ALTER SYSTEM`、`pg_reload_conf()` 三条改法各自的生效范围，解释了本文场景里"两个参数在一份文件里却分属两档"的由来。
- [PostgreSQL 文档：pg_settings 视图](https://www.postgresql.org/docs/current/view-pg-settings.html)：`context`、`pending_restart`、`source` 等列的语义——`pending_restart` 是本文判断"改完要不要重启"的唯一可查依据。
- [PostgreSQL 文档：Custom Options 与扩展自定义参数](https://www.postgresql.org/docs/current/runtime-config-custom.html)：`a.b` 形式的自定义名、占位符与"先写配置后装扩展"的官方说明。
- [PostgreSQL 源码：guc.c 中的 GucContext 判定](https://github.com/postgres/postgres/blob/master/src/backend/utils/misc/guc.c)：`PGC_POSTMASTER`、`PGC_SIGHUP` 在各赋值路径上的分支，本文第六步与第七步的事实来源。

## 与主核 / AI 的关系

主核的配置是"编译期宏 + 环境变量 + 运行期结构体字段"三套并存，没有一套统一的"谁能改、何时生效"的元数据。对照这一页，四条工程启示：

1. **配置项必须自带生效级别，而不是散在文档里。** 把 `PGC_POSTMASTER` 换成注释"改完要重启"，第一个漏看注释的人就会在半夜 reload 之后以为改成功了。**级别要作为数据存进配置项本身，由框架去执行**，pg_cron 这里只是复用了内核已有的机制。
2. **"默认值算不出来"要留哨兵值。** `MaxRunningTasks = 0` 能过 `check_GUC_init`，靠的是内核给 int 类型留的 0 豁免。自己设计配置系统时，若默认值依赖运行期参数，必须显式定义"未初始化"的表示，否则只能写一个假默认值，而假默认值会在某个边界上变成真的。
3. **参数的读取点决定它的级别，顺序不能反。** 先问"这个值在哪个进程、哪个时刻被读"，再决定它能不热改。反过来做（先拍一个 `PGC_USERSET` 再想办法同步）就会得到"改了但另一个进程不知道"的分叉状态，而这种 bug 只在多进程架构里出现。
4. **热改链路要包含"派生状态的重算"。** `cron.launch_active_jobs` 改到变量只是一半，`isActive` 的重算在 `RefreshTaskHash` 里，触发它的是那句 `CronJobCacheValid = false`。**任何"配置影响派生数据"的系统，都必须把"失效通知"当成配置生效的一部分**，否则热改就退化成"改得进去、用不上"。
