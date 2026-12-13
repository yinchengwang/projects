---
project: pg_cron
feature: launcher-max-running-tasks
title: launcher 与 max_running_tasks 的并发闸
page_type: feature
schema_version: 2
refs:
  - path: src/pg_cron.c
    symbols: [PgCronLauncherMain, MaxRunningTasks, RunningTaskCount, CanStartTask, ManageCronTask, PollForTasks]
  - path: src/task_states.c
    symbols: [RefreshTaskHash, CurrentTaskList, InitializeCronTask, RemoveTask]
  - path: include/task_states.h
    symbols: [CronTaskState, CronTask, pendingRunCount]
  - path: src/job_metadata.c
    symbols: [MarkPendingRunsAsFailed, InsertJobRunDetail, UpdateJobRunDetail, NextRunId]
  - path: include/job_metadata.h
    symbols: [CronStatus, GetCronStatus]
---

# launcher 与 max_running_tasks 的并发闸

## 先讲个场景

有个运维把 `cron.max_running_jobs` 从 4 调到 32，重启，`pg_settings` 里 `setting` 显示 32，`pending_restart` 为 `f`。他以为自己现在能同时跑 32 条任务了，于是接了 40 条每分钟执行的汇总任务，每条平均跑 90 秒。结果第二天早上他数 `pg_stat_activity` 里 `pg_cron scheduler` 拉起的连接，同时只有 12 条左右在跑，其余全在排队，队列越积越长。他先去查配置——32 没错；再去查连接数上限——`max_connections = 100`，也没撞；最后查文件描述符——`ulimit -n` 是 1024，更没撞。三个数都够，怎么就只有 12 条？

答案不在配置里，在 launcher 这个后台进程的内存里。`MaxRunningTasks` 确实是 32，但真正决定"此刻能不能再起一条"的是另一个变量 `RunningTaskCount`，它只在 launcher 进程自己的堆上，`pg_settings` 看不见，任何视图都看不见。更关键的是，一个任务的槽位不是"跑完就还"，而是从**准入那一刻**就占上：`ManageCronTask` 在 `CRON_TASK_WAITING` 分支里先 `RunningTaskCount++`，然后才去建 libpq 连接。于是连接慢、连接失败、发送失败的任务也都在占槽，槽位被"正在连接"的任务占满时，后面所有 `pendingRunCount` 大于零的任务只能干等——而它们在 `cron.job_run_details` 里连一行记录都还没写。

还有一层更隐蔽的：同一个任务永远不会有两个实例同时跑，但它的待跑次数会攒着。一条每 30 秒执行、每次跑 5 分钟的任务，`pendingRunCount` 会在五分钟里涨到 10，然后跑完一次立刻再跑一次，看起来像"补跑"。这不是 bug，是 `CronTask` 以 `jobId` 为键的直接后果，也是 pg_cron 与"开一堆 worker 各抢一条任务"的调度器的根本差别。

看懂这一页，你会得到三样东西：一张"launcher 每轮到底在哪一行决定起不起任务"的判决表、一套"为什么并发数到不了配置值"的排查路径、以及一份 `CronTaskState` 十态里哪一步该减计数的对照。

## 一句话职责

launcher 的并发闸是 pg_cron 唯一的限流器：它以 `jobId` 为键维护一张 `CronTaskHash`，每个任务在 `CronTask.state` 上挂一个状态、在 `pendingRunCount` 上挂一个待跑计数，用 launcher 进程内的两个 `static int`（`RunningTaskCount` 与 `MaxRunningTasks`）做准入判决，判决函数只有一行三个条件，通过后立刻占槽、写审计、推进状态机，失败或完成后在状态机的出口把槽位还回去。

## 机制是什么

### 它解决什么

三个问题，一个比一个具体：

1. **把"配置的并发数"变成"进程内可执行的判决"**。`cron.max_running_jobs` 只是一个 GUC 值，它不知道怎么判断"现在能不能再起一条"。launcher 把它夹逼成 `MaxRunningTasks`（细节在 a02 页拆过，本页只取结论），再配一个 `RunningTaskCount` 做分母，两者一比就是判决。这个判决发生在 `CanStartTask` 里，只有三个条件，且全部是内存读——不需要查表、不需要问 postmaster、不需要拿锁。
2. **让"同一任务不并发"成为结构性质，而不是纪律**。`CronTaskHash` 的键是 `int64 jobId`（`HASH_ELEM` 配 `sizeof(int64)`），所以同一个 job 在 launcher 里只有一份任务状态。两个实例要同时跑，就必须同时存在两份 `CronTask`，而这在哈希表里不可能。多出来的触发不丢，累加到同一份 `pendingRunCount` 上。**"不并发"不是靠加锁实现的，是靠数据结构实现的**。
3. **把"起一条任务"拆成可中断的多步，每步都能失败、都能回收**。一条任务从 `CRON_TASK_WAITING` 走到 `CRON_TASK_RUNNING` 要经过 `START`、`CONNECTING`、`SENDING`（libpq 路径）或 `BGW_START`（后台工作进程路径），每一步都可能因为连接失败、超时、任务被 `unschedule` 而转到 `CRON_TASK_ERROR`。状态机的价值在于：**无论从哪一步掉出去，出口都是同一个 `ERROR` 分支，槽位都在那里还**。

### 它不解决什么

四条边界，每一条都容易被误当成闸门的能力：

- **不做跨进程限流**。`RunningTaskCount` 是 launcher 的进程内变量。如果有第二个 launcher（`cron.database_name` 配错、或同一集群里两个库各装一份扩展），两张 `CronTaskHash` 互不可见，限流各算各的。pg_cron 靠"一个集群一个 launcher"这个前提，而不是靠任何共享计数器。
- **不排队到磁盘**。`pendingRunCount` 只活在内存里。launcher 一重启（`bgw_restart_time = 1`，崩溃后一秒重启），所有积压清零；同时 `MarkPendingRunsAsFailed` 会把审计表里 `starting` 与 `running` 的行统一改成 `failed`、`return_message` 写 `server restarted`。**重启丢掉的不只是队列，还有"这些任务跑到一半"这件事的现场**。
- **不保证公平**。`CurrentTaskList` 是 `hash_seq_search` 遍历哈希表的顺序，`ManageCronTasks` 按这个顺序逐条推进。槽位有限时，先被遍历到的任务先占槽。哈希顺序与 job id 有关但不是单调的，所以**并发打满时谁先跑没有可承诺的语义**，也没有轮转、没有优先级。
- **不管单条任务的执行时长**。`startDeadline` 只在 `START`、`CONNECTING`、`SENDING`、`BGW_START` 这四个"启动阶段"状态上有意义，`CRON_TASK_SENDING` 一旦成功发出查询就把 `startDeadline` 清零。所以 `CronTaskStartTimeout`（默认十秒）管的是"连不上、发不出"，不是"跑太久"。要停一条长任务，只能 `cron.unschedule` 让它 `isActive` 变假，走 `jobCanceled`。

### 上下游是谁

- **上游**：`RefreshTaskHash` 决定"哪些任务存在、哪些是活的"。它先把哈希里所有 `isActive` 置假，再从 `cron.job` 读全表，对每个 job 调 `GetCronTask`（不存在就 `HASH_ENTER` 并 `InitializeCronTask`），最后写 `isActive = LaunchActiveJobs && job->active` 与 `secondsInterval`。缓存失效的那条链（trigger → relcache → `CronJobCacheValid`）在 a15 页，本页只消费结果。
- **下游**：`StartAllPendingRuns` 负责"加计数"，`ManageCronTask` 负责"减计数并推进状态"。两者在同一个主循环里一前一后调用，中间隔着 `WaitForCronTasks`（最多等一秒的 `poll`）。这个顺序意味着**本轮新加的 `pendingRunCount` 最早在下一轮才可能变成一次真正的启动**——先算待跑、再等 I/O、最后推进状态机。
- **邻居**：`cron.job_run_details` 是闸门唯一的对外可见面。准入通过时插一行 `starting`，连接成功改 `connecting`/`sending`，发出查询改 `running`，结束时写 `succeeded` 或 `failed`。所以"哪条任务什么时候占了槽"这件事，事后只能从这张表的 `start_time` 与 `end_time` 反推。

## 数据结构长什么样

### CronTask：一个任务的全部可变量

`include/task_states.h` 里 `CronTask` 一共十六个字段，按职责分成四组：

| 组 | 字段 | 作用 |
|---|---|---|
| 身份 | `jobId`、`runId` | `jobId` 是哈希键；`runId` 每次准入时由 `NextRunId` 从 `cron.runid_seq` 取，写审计时用它定位那一行 |
| 状态 | `state`、`pollingStatus`、`isSocketReady`、`isActive` | `state` 是十态机的当前态；`pollingStatus` 是 libpq 的读写意图；`isSocketReady` 是上一轮 `poll` 的结果；`isActive` 由 `RefreshTaskHash` 算出来 |
| 队列 | `pendingRunCount`、`lastStartTime`、`secondsInterval`、`startDeadline` | 待跑次数、上次启动时刻（interval 任务据此判到期）、到期判定的间隔、启动阶段的截止时刻 |
| 资源 | `connection`、`sharedMemoryQueue`、`seg`、`handle`、`errorMessage`、`freeErrorMessage` | libpq 连接、bgworker 路径的共享内存队列与 DSM 段、后台工作进程句柄、错误文本以及"这串文本要不要 free"的标志 |

十六个字段里没有一个是"任务定义"：命令、库名、用户名、节点端口全在 `CronJob` 里，通过 `GetCronJob(jobId)` 从元数据缓存现取。**`CronTask` 只存"这一次运行的状态"，定义永远是外部的**。这个划分让 `RefreshTaskHash` 可以随便重读 `cron.job` 而不影响正在跑的任务——它只改 `isActive` 与 `secondsInterval` 两个字段。

### 两个进程内整数：真正的闸门

`RunningTaskCount` 与 `MaxRunningTasks` 都是 `src/pg_cron.c` 里的 `static int`，初值都是 0：

```c
static int RunningTaskCount = 0;
static int MaxRunningTasks = 0;
```

它们一个来自配置（`MaxRunningTasks` 绑定到 GUC，再被 launcher 夹逼一次），一个来自运行（`RunningTaskCount` 由状态机加减）。两者放在同一个文件、同一个编译单元里，是因为**只有 `pg_cron.c` 里的状态机读写它们**——`task_states.c` 完全不碰这两个数。这个划分是刻意的：任务哈希管"有哪些任务"，状态机管"此刻几个在跑"，两件事分开，才不会出现"刷新任务列表顺手把计数也重算"的耦合。

`MaxRunningTasks` 的初值是 0，这有一个真实后果：如果有任何代码在 `_PG_init` 之后、`PgCronLauncherMain` 夹逼之前就读它，读到的是 0。而 `CanStartTask` 的条件是 `RunningTaskCount < MaxRunningTasks`，0 会让所有判决为假。所以**"夹逼那几行"必须发生在主循环第一次调用 `ManageCronTasks` 之前**，位置在函数开头、连库之后、`InitializeTaskStateHash` 之前，一步都不能挪。

### 十态机：状态是字段，不是对象

`CronTaskState` 是个 `typedef enum`，十个值从 0 到 9：

| 值 | 名字 | 含义 | 谁把它置进来 |
|---|---|---|---|
| 0 | `CRON_TASK_WAITING` | 空闲，等下一次准入 | `InitializeCronTask`、`DONE` 分支 |
| 1 | `CRON_TASK_START` | 刚占槽，准备建连接 | `WAITING` 分支（libpq 路径） |
| 2 | `CRON_TASK_CONNECTING` | 连接建立中 | `START` 分支 |
| 3 | `CRON_TASK_SENDING` | 连接好了，等 socket 可写 | `CONNECTING` 分支 |
| 4 | `CRON_TASK_RUNNING` | 查询已发出，等结果 | `SENDING` 分支 |
| 5 | `CRON_TASK_RECEIVING` | 枚举里有，状态机里没有分支 | 无人 |
| 6 | `CRON_TASK_DONE` | 本轮结束，待回收 | `RUNNING`、`ERROR` 分支 |
| 7 | `CRON_TASK_ERROR` | 出错，待回收并写审计 | 四个启动阶段各自判失败、`jobCanceled`、`jobStartupTimeout` |
| 8 | `CRON_TASK_BGW_START` | 刚占槽，准备起后台工作进程 | `WAITING` 分支（bgworker 路径） |
| 9 | `CRON_TASK_BGW_RUNNING` | 工作进程在跑 | `BGW_START` 分支 |

`CRON_TASK_RECEIVING` 是这条枚举里的化石：它在头文件里占了一格，`ManageCronTask` 的 `switch` 里却没有对应分支，会掉进 `DONE`/`default`。**这说明状态枚举是从早年的状态机里留下来的，现在的"收结果"发生在 `RUNNING` 分支里**，没有单独一态。

### 哈希、快照与生命周期

`CronTaskHash` 建在专属内存上下文 `CronTaskContext` 里（`InitializeTaskStateHash` 创建），键是 `int64`，条目大小是 `sizeof(CronTask)`，初始 32 桶。任务的出生只有一条路径：`RefreshTaskHash` 遍历 `cron.job` 时 `GetCronTask(jobId)` → `hash_search(..., HASH_ENTER, ...)` 发现不存在 → `InitializeCronTask`。`InitializeCronTask` 逐个赋值的字段是十三个：`runId`、`jobId`、`state`（置 `CRON_TASK_WAITING`）、`pendingRunCount`（0）、`connection`、`pollingStatus`、`startDeadline`、`isSocketReady`、`isActive`（`true`）、`errorMessage`、`freeErrorMessage`、`seg`、`sharedMemoryQueue`。注意 `lastStartTime` 与 `secondsInterval` **不在里面**——前者由 `GetCronTask` 在 `HASH_ENTER` 之后单独设成 `now`，后者由 `RefreshTaskHash` 在同一个循环里从 `job->schedule.secondsInterval` 抄过来；`handle` 则由 `BGW_START` 分支在起进程成功后整体赋值。

`GetCronTask` 在 `HASH_ENTER` 之后还多做一件事：给新任务设 `lastStartTime = GetCurrentTimestamp()`。注释写得很直白——**interval 任务的第一次计时从"pg_cron 第一次知道这个任务"开始，不是从任务创建时刻开始**。所以一条 `30 seconds` 的任务在扩展刚装好时不会立刻跑，而是等三十秒。

死亡只有一条路径：`RemoveTask(jobId)` → `hash_search(..., HASH_REMOVE, ...)`。调用点有两个，都在 `ManageCronTask` 里：`WAITING` 分支发现 `!task->isActive` 时、`ERROR` 分支发现 `!task->isActive` 时。**"被 unschedule 的任务"不是立刻消失的，而是先被标记成不活，再等状态机走到一个安全的检查点才被摘掉**——因为正在跑的任务不能凭空删，它的连接、DSM 段、队列都还得回收。

<figure class="wiki-viz" data-viz="pgcron-launch-admit" data-kind="flow-chart" data-title="一轮主循环里的准入判决：三个条件、两道闸、一个占槽动作"></figure>

## 怎么实现的

### 第一步：循环把四件事排成固定顺序

主循环体只有八行有效代码，顺序不能换：

```c
		AcceptInvalidationMessages();
		if (ConfigReloadPending) { ... CronJobCacheValid = false; }
		if (!CronJobCacheValid) RefreshTaskHash();
		taskList = CurrentTaskList();
		currentTime = GetCurrentTimestamp();
		StartAllPendingRuns(taskList, currentTime);
		WaitForCronTasks(taskList);
		ManageCronTasks(taskList, currentTime);
		MemoryContextReset(CronLoopContext);
```

`CurrentTaskList` 每轮重新从哈希里取一遍，得到一个 `List *` 快照。这个快照的语义是"指针列表"，不是深拷贝：`ManageCronTask` 完全可能在处理某条任务时调 `RemoveTask` 把哈希里的条目删掉，而 `taskList` 里那个指针仍然指向同一块内存。**这是安全的，因为 `RemoveTask` 只是 `HASH_REMOVE`，`CronTask` 的内存归 `CronTaskContext` 管、不会在这轮里被释放**；下一轮重新取列表时它就不在了。真正需要担心的是"同一轮里某个任务既在列表里又被删了，后面还有人访问它"——所以删除只发生在状态机的两个出口，而这两个出口之后就不再碰这条任务。

`MemoryContextReset(CronLoopContext)` 在循环末尾，清的是本轮临时分配（`polledTasks` 与 `pollFDs` 两个数组、审计 SQL 的 `StringInfo`）。它不影响 `CronTaskHash`（在 `CronTaskContext`）也不影响元数据缓存。**"每轮都重置"是长跑调度器不泄漏内存的全部机关**。

### 第二步：加计数发生在算时间的那个函数里

`StartAllPendingRuns` 只做加法，它给 `pendingRunCount` 加一的路径有三条：

1. **`@reboot` 一次性补偿**：`RebootJobsScheduled` 为假时，把所有 `flags & WHEN_REBOOT` 且 `isActive` 的任务各加一，然后把标志置真。这个标志是 `static bool`，进程级，所以 launcher 重启一次就再补一次。
2. **interval 任务到期**：`secondsInterval > 0 && isActive`，且 `pendingRunCount == 0`，且距 `lastStartTime` 已超过 `secondsInterval` 毫秒，加一。**条件里的 `pendingRunCount == 0` 是关键**：注释解释了它——一条该每三十秒跑、实际跑了五分钟的任务，只在跑完后立即补一次，然后回到正常节奏，而不是补十次。
3. **cron 表达式的虚拟分钟推进**：`MinutesPassed(lastMinute, currentTime)` 大于零时，`StartPendingRuns` 按 `ClockProgress` 分类逐虚拟分钟 `ShouldRunTask`，命中就加一。

第三条是唯一可能一次加很多的地方：时钟跳过 5 分钟以上时，`CLOCK_JUMP_FORWARD` 分支会逐个补上错过的定时任务（wildcard 只补当前分钟），而 `CLOCK_CHANGE`（跳变超过三小时）走 `default` 分支——它只做一次 `ShouldRunTask(schedule, currentMinute, true, true)`，两个 `doWild`/`doNonWild` 都为真，等价于"当前这一分钟按完整规则判一次"，中间错过的时刻全部跳过。这段时钟分类在 a17 页拆，本页只需要记住**它只改 `pendingRunCount`，不改任何状态、不占任何槽**。

`StartAllPendingRuns` 对 `!task->isActive` 的任务直接 `continue`，注释说明"任务已被 unschedule，不该再排新的运行；它会在下一次 `ManageCronTask` 里被安全移除"。所以**加计数这一步对"死任务"是零影响**，不会出现"删了任务还在排队"。

### 第三步：准入判决只有一行

```c
static bool
CanStartTask(CronTask *task)
{
	return task->state == CRON_TASK_WAITING && task->pendingRunCount > 0 &&
		   RunningTaskCount < MaxRunningTasks;
}
```

三个条件用 `&&` 串起来，顺序有含义：先看状态（最便宜、也最能排除"正在跑"的任务），再看队列（排除"没事可做"的），最后看容量（唯一的全局条件）。写成这个顺序不是因为短路优化，而是因为**前两个条件是任务本地的、第三个是全局的**；读代码的人一眼能看出"这个函数在问什么"。

`RunningTaskCount` 是 `static` 的，只在 `pg_cron.c` 里可见，而 `CanStartTask` 也在这个文件里。所以这个判决**没有任何锁、没有任何原子操作**——launcher 是单线程的，主循环一次只跑一轮。这一点很重要：如果哪天有人把状态机改成多线程，这个判决就是第一个要加锁的地方，而它现在的正确性完全建立在"只有一个执行流"上。

### 第四步：占槽与写审计在同一个分支里

`ManageCronTask` 的 `CRON_TASK_WAITING` 分支是整页最密的一段：

```c
		case CRON_TASK_WAITING:
		{
			if (!task->isActive) { RemoveTask(jobId); break; }
			if (!CanStartTask(task)) break;

			task->pendingRunCount -= 1;
			if (UseBackgroundWorkers)
				task->state = CRON_TASK_BGW_START;
			else
				task->state = CRON_TASK_START;
			task->lastStartTime = currentTime;
			RunningTaskCount++;

			task->runId = NextRunId();
			if (CronLogRun)
				InsertJobRunDetail(task->runId, &cronJob->jobId, ...);
		}
```

四件事按顺序发生，每一步的顺序都有后果。**先减 `pendingRunCount` 再占槽**：如果反过来，`CanStartTask` 的第二个条件在下一轮会重复命中同一次待跑，等于一次触发跑两次。**先置状态再占槽**：`state` 从 `WAITING` 变成 `START` 之后，即使这一轮后面出错，下一轮进 `switch` 也不会再走 `WAITING` 分支重复占槽。**`lastStartTime` 用的是 `currentTime`（本轮开头取的），不是取当前时刻**：这样同一条任务在同一轮里的时间基准一致，也避免了"状态机跑得慢导致计时漂移"。

`RunningTaskCount++` 的位置是整页最值得记住的一行：**它在建连接之前**。也就是说一条任务从"决定要跑"到"真的发出去"这段时间，槽位已经被占了。连接慢、连接失败、发送失败的任务全都占着槽，而它们占的时长由 `CronTaskStartTimeout`（默认十秒）封顶。这就是开篇那个"配置 32、实际只跑 12"的一部分原因：**槽位算的是"启动中 + 运行中"，不是"运行中"**。

审计表那一行的插入也在这里，`runId` 从序列取，`status` 写 `starting`。这一步被 `CronLogRun` 包着——关掉它，`cron.job_run_details` 就不再记录任何运行，但状态机照跑，槽位照占。

### 第五步：为什么 WAITING 分支没有 break

`CRON_TASK_WAITING` 的 `case` 结尾没有 `break`，代码直接掉进 `CRON_TASK_START`。注释写的是"previous case 末尾没有 break，为了不加额外一秒，这里再做一次检查"。实际效果是：**准入通过的那一轮，同一个 `switch` 里会连续执行 `START` 分支**，把连接建起来。

这个穿透有一个副作用值得知道：`CRON_TASK_START` 分支里那句 `if (!UseBackgroundWorkers)` 判的是全局开关，而 `WAITING` 分支刚刚也判过同一个开关来决定置 `START` 还是 `BGW_START`。两次判同一个值，是因为穿透是静态的——`switch` 无法"条件穿透"，所以 `START` 分支自己再判一次，且在 bgworker 模式下不 `break`、继续掉进 `BGW_START`。**这是一条从 `START` 到 `BGW_START` 的二级穿透**，靠的是"bgworker 模式下 `START` 分支的 `if` 体不执行、于是落到下一个 case"。

`START` 分支做的事：`PQconnectStartParams` 建一个非阻塞连接（关键字数组里是 host、port、`fallback_application_name`、`client_encoding`、`dbname`、`user`），`PQsetnonblocking(connection, 1)`，`PQsetNoticeReceiver` 挂一个空的通知接收器，然后立刻查 `PQstatus`。如果是 `CONNECTION_BAD`，直接置 `ERROR` + `"connection failed"`——**这一步不占额外的轮次，同一个 `switch` 里就失败了**。

### 第六步：启动阶段的三个出口与一个截止时刻

`CONNECTING` 与 `SENDING` 两个分支的顺序几乎一样：先 `jobCanceled`（任务被 unschedule 了吗），再 `jobStartupTimeout`（超过截止时刻了吗），再查 `PQstatus`（连接还活着吗），最后才看 `isSocketReady`（这一轮 `poll` 说 socket 可读/可写吗）。

`jobStartupTimeout` 只做一件事：

```c
	if (TimestampDifferenceExceeds(task->startDeadline, currentTime, 0))
	{
		task->errorMessage = "job startup timeout";
		task->pollingStatus = 0;
		task->state = CRON_TASK_ERROR;
		return true;
	}
```

`startDeadline` 在 `START` 分支里被设成 `currentTime + CronTaskStartTimeout`，也就是十秒之后。十秒这个数不是经验值，是 `static int CronTaskStartTimeout = 10000;` 这个变量初值，注释写 `maximum connection time`。`BGW_START` 分支用的是同一个截止时刻，区别是它把 `RegisterDynamicBackgroundWorker` 塞进 `do ... while (!registered && !jobStartupTimeout(task, GetCurrentTimestamp()))` 里反复试——**后台工作进程槽位不足时，那十秒是被"反复注册"用掉的，不是被一次连接用掉的**；十秒还没抢到槽，就 `CleanupCronTask`、置 `ERROR`，并额外报一条 `WARNING: out of background worker slots` 带 `errhint("You might need to increase max_worker_processes.")`。

`SENDING` 分支成功发出查询后做了一件事：`task->startDeadline = 0;`。**从这一刻起超时机制对这条任务失效了**。所以一条跑了三小时的查询不会被任何地方打断，除非 `cron.unschedule` 让它 `isActive` 变假、下一轮 `jobCanceled` 把它打成 `ERROR`。这个取舍很明确：pg_cron 没有"查询超时"这个配置项，它只管启动超时。

### 第七步：三个减计数的位置

`RunningTaskCount--` 在整个文件里出现三次，每处都对应一条任务真正结束的路径：

| 位置 | 场景 | 之后做什么 |
|---|---|---|
| `CRON_TASK_RUNNING` 分支 | libpq 路径：`PQgetResult` 读到 `NULL`，结果全部处理完 | `PQfinish`、清连接与 socket 标志、置 `DONE` |
| `CRON_TASK_BGW_RUNNING` 分支 | bgworker 路径：`GetBackgroundWorkerPid` 返回 `BGWH_STOPPED` | `CleanupCronTask`（摘队列、detach DSM）、置 `DONE` |
| `CRON_TASK_ERROR` 分支 | 任何错误路径 | `PQfinish`、若任务已不活则 `RemoveTask`、写 `failed` 审计、置 `DONE` |

三处之后都跟着"置 `DONE`"，而 `DONE` 分支会把任务复位回 `WAITING`（或保留 `isActive` 为假等下一轮删）。**"减计数"与"回空闲"是两个动作，中间隔着一次 `switch` 里的穿透**——`ERROR` 分支减完计数、置 `DONE` 之后会继续掉进 `DONE` 分支，同一个 `switch` 里完成复位。这就是为什么 `ERROR` 分支那句 `/* fall through to CRON_TASK_DONE */` 不是注释而是承诺：漏了它，出错的任务会卡在 `DONE` 状态但没被复位，下一轮进 `DONE` 分支再复位一次——**看起来能自愈，但那一次多出来的轮次里 `state` 是 `DONE`，`CanStartTask` 为假，等于少了一个槽**。

注意 `jobCanceled` 与 `jobStartupTimeout` 造成的失败**不在当轮减计数**：它们只是把 `state` 改成 `ERROR` 然后 `break`，减计数发生在下一轮进入 `ERROR` 分支时。所以"取消一条正在跑的任务"到"槽位真的还回来"之间隔着至少一轮循环。**这个延迟只有一轮，量级是毫秒到一秒（`MaxWait`），但它意味着连续取消多条任务时槽位回收会滞后一轮**。

### 第八步：DONE 分支的两个分岔

```c
		case CRON_TASK_DONE:
		default:
		{
			int currentPendingRunCount = task->pendingRunCount;
			CronJob *job = GetCronJob(jobId);

			if (job != NULL && job->active)
				InitializeCronTask(task, jobId);
			else
				task->state = CRON_TASK_WAITING;

			task->pendingRunCount = currentPendingRunCount;
		}
```

先把 `pendingRunCount` 存一份，因为 `InitializeCronTask` 会把它清零；复位完再写回去。这个"存—复位—还原"的三步是 pg_cron 积压语义的全部实现：**任务跑完时攒下的待跑次数不会被丢弃，而是立刻让它再跑一次**。

两个分岔的差别在于"任务还在不在"：`job != NULL && job->active` 时走完整复位（`InitializeCronTask` 那十三个字段，`isActive` 也被置回 `true`）；否则只把 `state` 置回 `WAITING` 而**不动 `isActive`**。于是下一轮 `WAITING` 分支的第一句 `if (!task->isActive) { RemoveTask(jobId); break; }` 会把它摘掉。**这条"多绕一圈才删"的路径是故意的**：`DONE` 分支手里还拿着 `GetCronJob(jobId)` 的返回值，而元数据缓存可能已经失效，此刻删任务会让"审计表刚写完的那一行"与"内存里的任务"瞬间不一致；绕一圈之后，删除发生在一个不需要元数据的上下文里。

### 第九步：poll 里还有第二道闸

主循环的 `WaitForCronTasks` 在有任务时调 `PollForTasks`，后者把所有任务分成三类处理，其中最前面有一句容量检查：

```c
		if (activeTaskCount >= MaxRunningTasks)
		{
			/* already polling the maximum number of tasks */
			break;
		}
```

`activeTaskCount` 只统计"真的要塞进 `pollfd` 数组"的任务：`CRON_TASK_CONNECTING`、`SENDING`、`RUNNING`、`BGW_RUNNING` 这四态。空闲的 `WAITING` 任务走 `continue` 不占坑；有活可干的任务（`ERROR`、`DONE`、或 `CanStartTask` 为真）会让函数**直接 `return`**——"有活就别等"。

所以这个 `break` 的语义是"`pollfd` 数组最多装 `MaxRunningTasks` 个"，而不是"最多跑 `MaxRunningTasks` 个"。正常情况下它不会被触发：每个被统计的任务都已经占了一个槽，`RunningTaskCount` 先到上限，`activeTaskCount` 也到上限，此时剩下的任务要么空闲、要么本来也起不来。**但它一旦触发，本轮后面的任务就完全不参与判断**——包括已经 `DONE` 或 `ERROR` 的任务，它们的回收要等下一轮。因为 `pollTimeout` 上限是 `MaxWait = 1000` 毫秒，代价是**最多一秒的回收延迟**。

`PollForTasks` 结尾还有两处兜底值得记：`activeTaskCount == 0` 时不调 `poll`，改调 `WaitForLatch`——没有任何 socket 可等，就等信号或超时；`pollTimeout <= 0` 时强行改成 1 毫秒，注释说"interval 任务可能频繁过期，注入 1 毫秒等待以免进入紧循环"。**这两行合起来保证主循环永远不会零延迟空转**，也就保证了 `MemoryContextReset` 与 `CHECK_FOR_INTERRUPTS` 一定会被执行到。

<figure class="wiki-viz" data-viz="pgcron-launch-states" data-kind="step-machine" data-title="十态机里每一步改哪个字段、在哪一步加槽在哪一步还槽"></figure>

## 一次操作里数据怎么变

拿一条 `30 seconds` 的 interval 任务走完一次完整生命周期，假设 `MaxRunningTasks = 2`，此刻 `RunningTaskCount = 1`，另有一条任务正在另一个槽里跑。

| 步 | 谁在动 | 动作 | 关键状态 |
|---|---|---|---|
| 0 | 起点 | 任务刚被 `RefreshTaskHash` 收进哈希 | `state = WAITING`、`pendingRunCount = 0`、`RunningTaskCount = 1` |
| 1 | `StartAllPendingRuns` | 距 `lastStartTime` 超过 30 秒 | `pendingRunCount = 1` |
| 2 | `StartAllPendingRuns` | 本分钟无 cron 表达式命中 | `pendingRunCount` 保持 1 |
| 3 | `WaitForCronTasks` | `CanStartTask` 为真，直接返回不等待 | 无变化 |
| 4 | `ManageCronTask` | `WAITING` 分支：`CanStartTask` 为真（`1 < 2`） | `pendingRunCount = 0`、`state = START` |
| 5 | `ManageCronTask` | 占槽、取 `runId`、写审计 | `RunningTaskCount = 2`、审计表多一行 `starting` |
| 6 | `ManageCronTask` | 穿透到 `START`：`PQconnectStartParams` 成功 | `state = CONNECTING`、`startDeadline = now + 10s` |
| 7 | 下一轮 `poll` | socket 可写，`PQconnectPoll` 返回 `PGRES_POLLING_OK` | `state = SENDING`、审计改 `sending` |
| 8 | 下一轮 `poll` | socket 可写，`PQsendQuery` 返回 1 | `state = RUNNING`、`startDeadline = 0`、审计改 `running` |
| 9 | 运行中若干轮 | `PQisBusy` 为真，每轮直接 `break` | 无变化，`RunningTaskCount` 仍是 2 |
| 10 | `StartAllPendingRuns` | 距 `lastStartTime` 又超过 30 秒，但 `pendingRunCount != 0` 不成立 | `pendingRunCount` 加到 1 |
| 11 | `StartAllPendingRuns` | 第二个 30 秒再来一次 | `pendingRunCount = 2`（同时刻只跑一个实例） |
| 12 | `ManageCronTask` | `RUNNING` 分支：`PQgetResult` 读到 `NULL` | `PQfinish`、`state = DONE`、`RunningTaskCount = 1` |
| 13 | `ManageCronTask` | 穿透到 `DONE`：job 仍活跃，`InitializeCronTask` | 字段全复位，`state = WAITING` |
| 14 | `ManageCronTask` | 还原积压 | `pendingRunCount = 2` |
| 15 | 下一轮 | `CanStartTask` 为真，立刻再跑一次 | `pendingRunCount = 1`、`RunningTaskCount = 2` |

五点值得留意。

**第一，第 5 步与第 8 步之间 `RunningTaskCount` 一直是 2。** 从"决定要跑"到"真的在跑"中间隔着连接建立与发送，这段时间槽位已经被占。所以判断"还能不能再起一条"的时刻，比"这条任务真的在工作"的时刻早得多。这就是把 `CronTaskStartTimeout` 设得过大（比如一分钟）会让并发看起来"莫名变少"的原因——**槽位被"正在连接"的任务借走了，借期等于超时值**。

**第二，第 10 步与第 11 步证明"积压"是被允许的，但"并发实例"不是。** 同一个 `jobId` 在哈希里只有一份 `CronTask`，所以第二、第三次触发只能变成 `pendingRunCount` 的增量。这条任务跑完时（第 14 步）积压被原样还原，下一轮立刻再跑——**"补跑"的表现是"一条任务连续不断地跑"，不是"同时跑好几份"**。

**第三，第 12 步的 `PQgetResult` 读到 `NULL` 不等于"查询成功"，但也不等于"会走 `ERROR` 分支"。** 结果分类发生在 `GetTaskFeedback` 里：`PGRES_COMMAND_OK` 与 `PGRES_TUPLES_OK` 写 `succeeded`；`PGRES_FATAL_ERROR` / `PGRES_BAD_RESPONSE` 把 `state` 改成 `CRON_TASK_ERROR`、把错误文本存进 `task->errorMessage`、并往审计表写 `failed`。**但 `RUNNING` 分支在 `while (PQgetResult(...) != NULL)` 之后是无条件执行的**——`PQfinish`、`task->state = CRON_TASK_DONE;`、`RunningTaskCount--;` 三行不带任何条件，于是 `GetTaskFeedback` 刚设的 `ERROR` 当场被覆盖成 `DONE`。这条路径的净效果是：审计表里那一行**确实是 `failed`**（错误信息也在），但 `ERROR` 分支没有被执行，`cron job N failed` 那条 `LOG` 不会出现，下一轮直接从 `DONE` 走复位。**"审计表说失败、日志里没有失败"这个观感差就是这么来的**，而槽位仍然只减一次。

**第四，`RunningTaskCount` 从来不会被"重算"。** 它只在三处 `++`/`--` 里变，没有任何地方遍历哈希重新数一遍。这意味着**任何一条漏减的路径都会永久占住一个槽**，直到 launcher 重启。代码里三处减计数都紧跟在"置 `DONE`"之前，`jobCanceled` 与 `jobStartupTimeout` 的失败也最终走到 `ERROR` 分支——**设计上不允许存在"改了状态但没减计数"的路径**，这条不变量是本页最该背下来的一条。

**第五，整个过程中 `MaxRunningTasks` 一次都没变。** 它不是"剩余额度"，是"总容量"；`RunningTaskCount` 才是"已用"。两者相减得到的"剩余"从来没有被存进任何变量，每次判决都现算。**没有"信号量"、没有"可用槽计数"，只有一个总数一个已用数**——这是最简单也最不容易出错的限流形态，代价是每次判决都要读两个变量。

<figure class="wiki-viz" data-viz="pgcron-launch-overlap" data-kind="timeline-gantt" data-title="一条慢任务占住槽位时 pendingRunCount 怎么攒、RunningTaskCount 怎么不动"></figure>

## 关键取舍

### 取舍一：槽位在准入时占，而不是在发出查询时占

代价是：并发上限被"启动阶段"借走一部分。`CronTaskStartTimeout` 是十秒，如果集群连接建立慢（比如走 TCP 到一个高延迟的备机），一条任务可能占槽十秒然后失败，这十秒里别的任务起不来。运维看到的是"并发数到不了配置值"，而 `pg_stat_activity` 里连一条对应的连接都没有——**因为连接还没建起来，或者已经失败了**。

换成"发出查询成功后才占槽"会怎样：`CanStartTask` 就要提前放行 N 条任务同时去建连接，实际并发连接数会在"恰好在这一刻都连上了"时短暂超过 `MaxRunningTasks`。对一个靠 `max_connections` 兜底的扩展来说，**短暂超限比长期少跑更危险**——超限会撞 `too many clients`，而少跑只是慢。

### 取舍二：不排队到磁盘，积压只在内存

代价是：launcher 一重启，`pendingRunCount` 全部清零。一条每五分钟该跑一次、因为长时间积压已经攒了十次的汇总任务，重启之后只剩"下一次正常触发"。更严重的是 `MarkPendingRunsAsFailed` 会把审计表里所有 `starting`/`running` 的行改成 `failed` + `server restarted`——**"跑到一半"这件事在数据上是彻底断掉的**，重启后不会续跑。

换成"把待跑次数落盘"会怎样：需要一张队列表、需要事务性地"取任务并标记已取"、需要在 `cron.job_run_details` 之外再维护一套状态。而 pg_cron 的全部元数据只有两张表，多一张队列表就多一套一致性约束，且 launcher 每轮都要读写它——**一个每分钟跑一轮的调度器，为"崩溃后不丢积压"付这个代价并不划算**，因为积压本身就是"没跟上"的信号，丢掉它反而让系统回到稳态。

### 取舍三：按哈希遍历顺序推任务，不做公平调度

代价是：并发打满时，谁先跑取决于 `hash_seq_search` 的顺序。给四十条任务、两个槽位，可能某几条任务连续跑很多轮，另几条一直排不上。**没有 `ORDER BY`、没有优先级列、没有轮转游标**。运维能做的只有"把重要的任务单独放到另一个库"（另一个 launcher）或者"提高并发上限"。

换成按 `start_time` 或 `jobid` 排序推任务会怎样：每轮要排序一遍，代价是 `n log n` 的比较——在任务数上百时不算大，但它引入一个新的语义：**"`jobid` 小的先跑"是一个用户可见的承诺**，而这个承诺在任务增删、缓存刷新时会漂移。pg_cron 选择不承诺任何顺序，也就不需要为顺序的一致性负责。

### 取舍四：只有启动超时，没有执行超时

代价是：一条 `SELECT pg_sleep(3600)` 会占住一个槽整整一小时，且没有任何配置项能限制它。唯一的打断方式是 `cron.unschedule(jobid)`——它让 `isActive` 变假，下一轮 `jobCanceled` 把任务打成 `ERROR` 并 `PQfinish`。**"任务跑太久"在 pg_cron 里不是一个可配置的边界，而是一个必须人工介入的状态**。

换成加一个 `cron.job_timeout` 会怎样：需要判断"超时后怎么办"——发 `PQcancel` 还是直接 `PQfinish`？前者是优雅取消但目标后端可能不理，后者会留下一个后台还在跑的查询。而且"多久算久"对批处理任务和实时任务完全不同，做成集群级 GUC 只会让一半用户设错。**把这件事留给运维用 `unschedule` 手动处理，比给一个必然被设错的全局超时更诚实**。

## 边界与常见误解

**误解一：以为 `cron.max_running_jobs` 就是"同时在跑的任务数"。** 它只是 `MaxRunningTasks` 的配置来源，而 `RunningTaskCount` 统计的是"已占槽"——包含正在建连接、正在发送、正在等后台工作进程启动的任务。所以 `pg_stat_activity` 里 `application_name = 'pg_cron'` 的行数（任务连接靠 `fallback_application_name` 打成这个）**小于等于** `RunningTaskCount`，而不是等于：`starting` 与 `connecting` 阶段还没有后端进程可数。要知道真实占用，得看 `cron.job_run_details` 里 `status` 为 `starting`/`connecting`/`sending`/`running` 的行数；launcher 自己是另一行，`application_name` 是 `pg_cron scheduler`。

**误解二：以为同一个任务可以并发跑多个实例。** 不能。`CronTaskHash` 以 `jobId` 为键，一个 job 只有一份 `CronTask`，而 `CanStartTask` 要求 `state == CRON_TASK_WAITING`。任务在跑时 `state` 不是 `WAITING`，第二次触发只能把 `pendingRunCount` 加一。**"不并发"是哈希键的直接后果，不是靠数据库锁或 `SELECT FOR UPDATE` 实现的**——这也是 pg_cron 不需要在 `cron.job` 上加行锁的原因。

**误解三：以为 `pendingRunCount` 有上限。** 没有。它是 `uint`，`StartAllPendingRuns` 每次命中就 `+= 1`，没有任何封顶。一条每十秒触发、每次都跑十分钟的任务，积压会涨到六十，然后以"跑完立刻再跑"的方式排空。这段时间里它在 `cron.job_run_details` 里是连续的行，`start_time` 一条接一条——**看起来像"卡住了"，实际是"在追"**。要判断是哪种，看 `pendingRunCount` 的增长速度与单次执行时长的比值。

**误解四：以为 `CronTaskStartTimeout` 会杀掉跑太久的任务。** 不会。`startDeadline` 只在 `START`、`CONNECTING`、`SENDING`、`BGW_START` 四态上被检查，`SENDING` 成功发出查询后立刻 `startDeadline = 0`，`jobStartupTimeout` 里 `TimestampDifferenceExceeds(0, currentTime, 0)` 恒为真——**但 `RUNNING` 分支根本不调它**（`jobStartupTimeout` 的 `Assert` 也只允许那三态）。所以跑三小时的查询不会被十秒超时打断。

**误解五：以为 `cron.unschedule` 会立刻停掉正在跑的任务。** 它只让 `cron.job.active` 变假，下一轮 `RefreshTaskHash` 把 `isActive` 置假，再下一轮状态机在 `CONNECTING`/`SENDING`/`RUNNING`/`BGW_RUNNING` 四个分支的 `jobCanceled` 检查里发现它，置 `ERROR` + `"job canceled"`，然后 `PQfinish`（libpq 路径）或 `TerminateBackgroundWorker` + `WaitForBackgroundWorkerShutdown`（bgworker 路径）。**延迟是两到三轮循环，量级一到两秒**；而目标后端收到的是连接断开，不是 `pg_cancel_backend`。

**误解六：以为 `RunningTaskCount` 出错会自愈。** 不会。它没有任何重算入口，只在三处 `--`。如果某条路径漏减（比如 `ERROR` 分支忘了 `fall through` 到 `DONE`，导致任务卡在 `DONE`），槽位就永久少一个，直到 launcher 退出重启（`bgw_restart_time = 1`，崩溃后一秒重启）。**判断"是不是漏了槽"的方法**：并发打满时，`cron.job_run_details` 里 `running` 状态的行数明显少于 `MaxRunningTasks`，且没有任何 `starting`/`connecting` 的行——说明计数虚高。

**误解七：以为 `PollForTasks` 会检查所有任务。** 它有一个 `if (activeTaskCount >= MaxRunningTasks) break;` 在循环最前面，所以最多只看 `MaxRunningTasks` 个"要 poll 的任务"。正常情况下这不影响正确性（每个被统计的任务都已占槽，槽满了本来就起不来新的），但它会让**本轮排在后面的 `DONE`/`ERROR` 任务不被看见**，回收延后一轮。因为 `pollTimeout` 上限是 `MaxWait = 1000` 毫秒，这个延后最多一秒。

**误解八：以为 `MemoryContextReset(CronLoopContext)` 会清掉任务状态。** 不会。`CronTaskHash` 建在 `CronTaskContext` 里（`InitializeTaskStateHash` 创建），元数据缓存在 `job_metadata.c` 自己的上下文里，而每轮重置的是 `pg_cron loop context`——里面只有 `polledTasks`、`pollFDs` 这类本轮临时数组与审计 SQL 的 `StringInfo`。**三个上下文的分工是"任务状态 / 元数据 / 每轮临时"**，重置哪一个都不会影响另外两个。

**误解九：以为 launcher 重启后任务会接着跑。** 不会。`MarkPendingRunsAsFailed` 在 `PgCronLauncherMain` 开头就把审计表里 `starting` 与 `running` 的行改成 `failed`、`return_message` 写 `server restarted`。然后 `InitializeTaskStateHash` 建一张空哈希，`RefreshTaskHash` 重新从 `cron.job` 长出所有任务，`GetCronTask` 给每个新任务设 `lastStartTime = now`。**所以 interval 任务的计时是"从 launcher 认识它那一刻"重新开始**，重启前积压与进度全丢。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/pg_cron.c` | `PgCronLauncherMain` | 夹逼 `MaxRunningTasks`、初始化任务哈希、跑主循环 |
| `src/pg_cron.c` | `MaxRunningTasks` | 并发总容量，`static int`，GUC 绑定后被夹逼一次 |
| `src/pg_cron.c` | `RunningTaskCount` | 已占槽数，只在三处 `--`、一处 `++` |
| `src/pg_cron.c` | `CanStartTask` | 准入判决，三个条件的唯一实现 |
| `src/pg_cron.c` | `ManageCronTask` | 十态机的 `switch`，占槽与还槽都在这里 |
| `src/pg_cron.c` | `PollForTasks` | 第二道闸（`activeTaskCount` 上限）与 1 毫秒兜底 |
| `src/task_states.c` | `RefreshTaskHash` | 算出 `isActive` 与 `secondsInterval`，任务出生的唯一入口 |
| `src/task_states.c` | `CurrentTaskList` | 每轮从哈希取指针快照 |
| `src/task_states.c` | `InitializeCronTask` | 十六字段复位，`DONE` 分支复用 |
| `src/task_states.c` | `RemoveTask` | `HASH_REMOVE`，两个安全出口各一处 |
| `include/task_states.h` | `CronTaskState` | 十态枚举，含已废弃的 `CRON_TASK_RECEIVING` |
| `include/task_states.h` | `CronTask` | 状态、队列、资源三组字段 |
| `src/job_metadata.c` | `MarkPendingRunsAsFailed` | 重启时把 `starting`/`running` 改成 `failed` |
| `src/job_metadata.c` | `InsertJobRunDetail` | 准入时插 `starting` 行 |
| `src/job_metadata.c` | `UpdateJobRunDetail` | 每次状态推进改一行 |
| `src/job_metadata.c` | `NextRunId` | 从 `cron.runid_seq` 取本次运行的编号 |
| `include/job_metadata.h` | `CronStatus` | `starting`/`running`/`sending`/`connecting`/`succeeded`/`failed` 六态 |
| `include/job_metadata.h` | `GetCronStatus` | 枚举到字符串的唯一映射 |

## 参考

- [pg_cron README](https://github.com/citusdata/pg_cron/blob/main/README.md)：`cron.max_running_jobs` 的官方说明，以及"同一 job 同时只跑一个实例、多余的排队"那段与本文 `pendingRunCount` + `CanStartTask` 的对应关系。
- [PostgreSQL 文档：Background Worker Processes](https://www.postgresql.org/docs/current/bgworker.html)：`bgw_restart_time`、`BgWorkerStart_RecoveryFinished`、`BGW_NEVER_RESTART` 的语义，解释了 launcher 崩溃后为什么一秒重启、而任务 worker 为什么不重启。
- [PostgreSQL 文档：Asynchronous Command Processing](https://www.postgresql.org/docs/current/libpq-async.html)：`PQconnectStartParams` / `PQconnectPoll` / `PQsendQuery` / `PQisBusy` / `PQgetResult` 的非阻塞状态序列，本文第六步与第七步的事实来源。
- [PostgreSQL 文档：cron.job_run_details 视图说明（pg_cron）](https://github.com/citusdata/pg_cron#viewing-job-run-details)：`status`、`return_message`、`start_time`、`end_time` 四列的语义，本文用它反推"哪条任务什么时候占了槽"。
- [PostgreSQL 源码：shm_mq 与 DSM](https://github.com/postgres/postgres/blob/master/src/backend/storage/ipc/shm_mq.c)：bgworker 路径回传结果所用的共享内存队列，`CleanupCronTask` 里 `shm_mq_detach` 与 `dsm_detach` 的对象。

## 与主核 / AI 的关系

主核的并发控制是"线程池 + 连接池 + 请求队列"三层结构，池的大小在启动时固定，队列满则拒绝。对照这一页，四条工程启示：

1. **限流器的最小形态是"一个总数 + 一个已用数"**。`MaxRunningTasks` 与 `RunningTaskCount` 两个整数就能完成准入判决，不需要信号量、不需要原子计数、不需要锁。**前提是执行流唯一**；一旦引入多线程，第一个要加锁的就是这个判决，而它加锁的代价远小于"用信号量把简单问题复杂化"。
2. **占资源的时机决定限流的语义**。pg_cron 在"决定要跑"时占槽，于是槽位包含了启动阶段的全部不确定性。如果反过来在"真的发出去"时占槽，就必须接受瞬时超限。**选哪个取决于"超限的后果"与"慢一点的后果"哪个更严重**——对一个靠 `max_connections` 兜底的服务，前者会立刻报错，后者只是慢。
3. **"不并发"最好由数据结构保证，而不是由锁保证**。以 `jobId` 为键的哈希天然保证一个任务一份状态，`pendingRunCount` 是最自然的积压表达。**如果换成一堆 worker 抢队列，就必须有"领取"语义、要有超时重投、要有幂等标记**——三者都是锁与事务的复杂度。
4. **计数器的正确性靠"不变量"而不是"重算"**。`RunningTaskCount` 没有重算入口，它的正确性完全建立在"每条失败路径都走 `ERROR` 分支、每个 `ERROR` 分支都减计数"这条不变量上。**任何"性能优化"（比如把 `ERROR` 的 `fall through` 改成 `break`）都会打破它，而且打破之后不会立刻报错，只是槽位永久少一个**。这种"沉默的资源泄漏"是并发代码里最难查的一类 bug，防它的办法只有一条：**让计数器的增减成对出现，且在同一段代码里可读**。
