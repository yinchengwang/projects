---
project: pg_tle
feature: shared-preload-libraries
title: shared_preload_libraries 装载与钩子安装
page_type: feature
schema_version: 2
refs:
  - path: src/uni_api.c
    symbols: [_PG_init, _PG_fini, pg_tle_init, passcheck_init, clientauth_init]
  - path: src/tleextension.c
    symbols: [pg_tle_init, pg_tle_fini, prev_hook, PU_hook, process_shared_preload_libraries_in_progress]
  - path: src/passcheck.c
    symbols: [passcheck_init, check_password_hook, next_check_password_hook, passcheck_shmem_startup]
  - path: src/clientauth.c
    symbols: [clientauth_init, prev_clientauth_hook, clientauth_launcher_main, IsBinaryUpgrade, BackgroundWorkerList]
  - path: include/compatibility.h
    symbols: [_PU_HOOK, _prev_hook, pu_parsetree]
---

# shared_preload_libraries 装载与钩子安装

## 先讲个场景

按文档把包装好，执行 `CREATE EXTENSION pg_tle;`——报错。报错内容不是"找不到控制文件"，而是 `pg_tle must be loaded via shared_preload_libraries`。此刻库里没有 `pgtle` schema，一行元数据都没建出来，但错误已经把原因和修法一次说清了：这个库必须先被写进 `postgresql.conf` 的 `shared_preload_libraries`，让 postmaster 在启动时把它载进来。

这个"错得早"是刻意的。换成"没预加载就退化成一个普通库"，用户会拿到一个看起来装好的 pg_tle：`pgtle` schema 在、`pgtle.install_extension()` 可用、扩展文本也确实存进了表，然后 `CREATE EXTENSION my_tle` 报一句"control file for my_tle does not exist"——因为本该接管这条语句的钩子从头到尾没装上。真正的根因隔着三层，日志里只有一条与控制器文件有关的错误，排查方向完全是错的。

更隐蔽的一层在 clientauth。配置里补上 `pgtle.enable_clientauth = 'on'`，`ALTER SYSTEM` 之后 `SELECT pg_reload_conf();`，`SHOW pgtle.enable_clientauth` 已经显示 `on`，登录时的认证钩子却依然不生效。原因不在 GUC 系统：认证钩子和那几个常驻的后台工作进程是在**预加载窗口里**安装的，改参数只能改值，不能让安装动作重跑一次。它只认重启。

所以这一页讲的是 pg_tle 的出生流程：配置文件里的一个名字，怎样在 postmaster 启动的最早期变成一个已加载的动态库、七个自定义参数、五条钩子链上的新表头，以及 N 条排队等 fork 的后台进程记录。看懂之后三件事会变清楚：为什么这个库报错报得这么早，为什么有的一半开关能热改、另一半必须重启，以及为什么 `_PG_fini` 写了却几乎永远不会被执行。

## 一句话职责

`_PG_init` 是 `pg_tle.so` 被 postmaster 在预加载窗口载入时唯一的入口函数，它按固定顺序把三个子系统的初始化串起来：`pg_tle_init` 先验证"确实在预加载窗口里"、再接管 `ProcessUtility_hook`；`passcheck_init` 无条件挂上 `check_password_hook`、登记共享内存与 `shmem_startup_hook`，并定义两个 `pgtle.*` 参数；`clientauth_init` 先定义五个参数，然后按"是否二进制升级、是否开启"两道闸决定要不要挂认证钩子、要不要登记 N 个静态后台工作进程；`_PG_fini` 只还原 `ProcessUtility_hook` 一个指针。

## 机制是什么

### 它解决什么

三个具体问题，每一个都对应一类真实的部署事故：

1. **钩子是进程级全局量，只能在进程树分叉之前改写**。`ProcessUtility_hook`、`check_password_hook`、`ClientAuthentication_hook` 都是 postmaster 地址空间里的函数指针，后端进程 `fork` 之后继承一份副本。要让每个后端都看见"钩子已经装好"，唯一的时机是 postmaster 自己还没 fork 的时候，也就是预加载窗口。会话里 `LOAD 'pg_tle'` 只能改写当前这一个进程的指针，其他连接看不见——这不是实现懒，是这套机制的结构使然。
2. **常驻的后台工作进程只能在这个窗口里登记**。`clientauth` 不想在认证阶段跑用户函数，它把连接信息丢进共享内存队列，交给一个连了数据库的后台进程去做。静态后台进程走 `RegisterBackgroundWorker`，必须早于共享内存定尺寸，因为共享内存里给 worker 的槽位数组按注册数量算大小。这个约束把"什么时候能登记"压成一段很窄的窗口。
3. **配置错误必须一次性显式失败，而不是留一堆半成品**。三条初始化里只有第一条带守卫，另外两条依赖它的失败来短路。这个设计选择把"你是不是没配预加载"这种问题在最前面就变成一条带 hint 的 ERROR，而不是让后面的初始化各自撞墙。

### 它不解决什么

四条边界，都是新手最容易误判的地方：

- **不负责创建任何数据库对象**。`pgtle` schema、`feature_info` 表、那些 `LANGUAGE C` 的 API 函数全部由 `CREATE EXTENSION pg_tle` 执行的 SQL 脚本创建。所以"我这次预加载配了"和"扩展装好了"是两件独立的事：配置对了但还没 `CREATE EXTENSION` 时，钩子装上了，`pgtle` 里一张表都没有，`PU_hook` 每次都会因为 `get_extension_oid` 返回无效 OID 而直接放行。
- **不负责把 `.so` 放到正确目录**。库路径来自 `pg_tle.control` 里的 `module_pathname = '$libdir/pg_tle'`，具体目录由安装时的 `pg_config --pkglibdir` 决定。放错了是 `dlopen` 失败，与这里三行初始化无关。
- **不负责语言执行**。pg_tle 里没有语言处理器：TLE 脚本用 PL/pgSQL、plv8、plperl 写，执行由 PostgreSQL 和对应的语言扩展提供。预加载阶段一行与语言相关的事都没做。
- **不负责让 GUC 立刻生效**。`clientauth_init` 在窗口里读一次 `pgtle.enable_clientauth` 就决定了装不装钩子；默认 `off` 时钩子根本没装，之后把参数改成 `on` 也不会让安装动作重跑，只能重启。反方向（`on` 改 `off`）倒是能靠 reload 生效，因为钩子体内也有一句相同的判断。

### 上下游是谁

- **上游**：`postgresql.conf`（或 `ALTER SYSTEM` 写出的配置文件）把 `pg_tle` 读进 `shared_preload_libraries_string`；`process_shared_preload_libraries()` 把 `process_shared_preload_libraries_in_progress` 置真，调 `load_libraries`，按逗号切分后逐个 `load_file`，最终在 `internal_load_library` 里 `dlopen`、校验 `PG_MODULE_MAGIC`、`dlsym` 找 `_PG_init` 并调用。
- **下游**：`PU_hook` 接管建改扩展的语句（下一组页讲），`passcheck_check_password_hook` 接管改密码，`clientauth_hook` 接管认证后检查；`clientauth_launcher_main` 是静态 worker 的入口，由 postmaster 在状态推进到位后 fork。
- **邻居**：`pg_tle.control` 提供 `module_pathname`、`default_version`、`schema = pgtle`、`relocatable = false`；仓库根的 `regress.conf` 只有一行 `shared_preload_libraries = 'pg_tle'`，回归测试用 `--temp-config` 把它喂给临时实例——测试跑的就是真实部署的同一条路径。

<figure class="wiki-viz" data-viz="pgtle-preload-layers" data-kind="arch-layers" data-title="uni_api.c 到三个 init 的调用层次：谁无条件装钩子，谁在两道闸后面"></figure>

## 数据结构长什么样

### 五条钩子链与它们的前驱

pg_tle 一共碰五条钩子链。每条都遵守同一个约定：先用一个 `static` 全局量把当前链头存起来，再把链头指向自己。这个"前驱"是链式钩子的全部契约——没有它，你只能覆盖别人的钩子，不能共存。

| 钩子全局量 | 前驱变量 | 在本文件里 | 什么时候装 |
|---|---|---|---|
| `ProcessUtility_hook` | `prev_hook` | `tleextension.c` | `pg_tle_init`，无条件 |
| `check_password_hook` | `next_check_password_hook` | `passcheck.c` | `passcheck_init`，无条件 |
| `ClientAuthentication_hook` | `prev_clientauth_hook` | `clientauth.c` | `clientauth_init`，过两道闸之后 |
| `shmem_startup_hook` | `prev_shmem_startup_hook` | `passcheck.c` / `clientauth.c` | 各自 `_init`，无条件 |
| `shmem_request_hook` | `prev_shmem_request_hook` | `passcheck.c` / `clientauth.c` | 各自 `_init`，仅 PG 15 及以上 |

<figure class="wiki-viz" data-viz="pgtle-hook-state-diff" data-kind="state-diff" data-title="安装前后五个钩子指针的指向：谁留下了前驱，谁没有回滚备份"></figure>

两处容易读漏的地方。**第一，两个 `prev_shmem_startup_hook` 是两个互不相干的静态变量**：`passcheck.c` 存一份、`clientauth.c` 存一份；`passcheck_init` 先装，它的前驱是 `NULL`；`clientauth_init` 后装，它的前驱就是 `passcheck_shmem_startup`。链式顺序于是变成了"安装顺序的逆序"——真正跑起来时先执行 `clientauth_shmem_startup`，它调自己的前驱，才轮到 `passcheck_shmem_startup`。**第二，`shmem_request_hook` 只有 PG 15 及以上才有前驱变量**，低版本直接在 `_init` 里调 `RequestAddinShmemSpace`，代码里用 `#if PG_VERSION_NUM >= 150000` 分成两支。

### BackgroundWorker 描述体（clientauth 版）

`clientauth_init` 在栈上声明一个 `BackgroundWorker`，填完之后在循环里反复登记。这个结构体是扩展与 postmaster 之间唯一的契约面，字段全部由 postmaster 读：

| 字段 | clientauth 填的值 | 谁读它、读来干什么 |
|---|---|---|
| `bgw_flags` | `BGWORKER_SHMEM_ACCESS \| BGWORKER_BACKEND_DATABASE_CONNECTION` | 决定能不能挂共享内存、能不能连库 |
| `bgw_start_time` | `BgWorkerStart_ConsistentState` | postmaster 判断何时 fork |
| `bgw_restart_time` | `1` | 崩溃后隔 1 秒重启 |
| `bgw_notify_pid` | `0` | 静态 worker 必须为 0 |
| `bgw_library_name` | `PG_TLE_EXTNAME`（即 `"pg_tle"`） | worker 里据此加载库 |
| `bgw_function_name` | `"clientauth_launcher_main"` | worker 里据此 `dlsym` 入口 |
| `bgw_type` | `"pg_tle_clientauth worker"`（不带序号） | `pg_stat_activity.backend_type`；也是事后回读链表核对用的匹配键 |
| `bgw_name` | `"pg_tle_clientauth worker worker N"` | 进程标题与日志；只有它带序号 |
| `bgw_main_arg` | `Int32GetDatum(i)` | 第几号 worker，决定它扫队列里哪些槽 |

`bgw_start_time` 选 `ConsistentState` 而不是 `RecoveryFinished`，这一格就能解释 pg_tle 与同域调度类扩展的差别：认证发生在连接建立阶段，只读备库上照样有人连、照样要认证，所以 worker 必须能在"恢复到一致点"就起来，不能等 `PM_RUN`。

`bgw_main_arg` 用整数下标而不是指针，是跨进程传递的必然结果：postmaster 与 worker 之间可能隔着一次 `exec`（Windows 的 `EXEC_BACKEND`），函数地址和指针在另一个地址空间里毫无意义。整数是唯一能安全过界的载荷，所以每个 worker 靠 `i` 自己去算"我负责 `i, i+N, i+2N...` 这些槽"。

### 七个 GUC 与它们的 context

三个 `_init` 一共定义七个参数，全部带 `pgtle.` 前缀。context 那一列直接决定"改完要不要重启"：

| 参数 | context | 定义在哪 | 默认值 |
|---|---|---|---|
| `pgtle.enable_password_check` | `PGC_SIGHUP` | `passcheck_init` | `off` |
| `pgtle.passcheck_db_name` | `PGC_SIGHUP` | `passcheck_init` | 空串 |
| `pgtle.enable_clientauth` | `PGC_SIGHUP` | `clientauth_init` | `off` |
| `pgtle.clientauth_db_name` | `PGC_POSTMASTER` | `clientauth_init` | `"postgres"` |
| `pgtle.clientauth_num_parallel_workers` | `PGC_POSTMASTER` | `clientauth_init` | `1`，范围 `1 .. min(MaxConnections, 256)` |
| `pgtle.clientauth_users_to_skip` | `PGC_SIGHUP` | `clientauth_init` | 空串（`GUC_LIST_INPUT`） |
| `pgtle.clientauth_databases_to_skip` | `PGC_SIGHUP` | `clientauth_init` | 空串（`GUC_LIST_INPUT`） |

两个 `db_name` 的差别值得单说。`passcheck_db_name` 默认是**空串**，空串意味着"不用后台进程、就在当前会话里直连查"——所以它能是 `PGC_SIGHUP`，改完下一次改密码就按新值走。`clientauth_db_name` 默认 `"postgres"`，它要喂给常驻 worker 的 `BackgroundWorkerInitializeConnection`，而 worker 在 fork 之后读的是**继承下来的全局变量**，热改不会传过去；把它定成 `PGC_POSTMASTER`，等于声明"这个值在进程树建好那一刻就冻结了"。

`clientauth_num_parallel_workers` 的上界写成 `min(MaxConnections, 256)` 而不是常量，因为它要与共享内存里那个定长数组对齐——数组长度就是 `CLIENT_AUTH_MAX_PENDING_ENTRIES = 256`，worker 数不能超过槽位数，否则有一批槽永远没人扫。

### 预加载阶段只登记尺寸，不建结构

一个反直觉的事实：三个 `_init` 里没有一次 `ShmemInitStruct`。预加载阶段只做两件事——`RequestNamedLWLockTranche` 报"我要一把命名锁"、`RequestAddinShmemSpace` 报"我要多少字节"；真正的结构体是在 `shmem_startup_hook` 里建出来的，那个钩子在 postmaster 分配完共享内存之后才跑。

这个分工解释了两件事故。**一是共享内存尺寸算错时错误出现得很晚**：`_init` 里报的尺寸和 `startup` 里建的结构必须一致，两边都调同一个 `*_shared_memsize()` 才安全；pg_tle 两个子系统都是这么写的（`passcheck_shared_memsize` / `clientauth_shared_memsize` 各自返回 `MAXALIGN(sizeof(...))`）。**二是 `_init` 里读不到任何共享状态**：那一刻共享内存还没建，`clientauth_ss`、`passcheck_ss` 都还是 `NULL`，所以任何"初始化时先看一眼共享内存里有什么"的写法都会崩。

## 怎么实现的

### 第一步：配置文件里的一个名字

`shared_preload_libraries` 是普通的 `PGC_POSTMASTER` 字符串参数。`load_libraries` 拿到原始串先复制一份再 `SplitDirectoriesString` 切开，逐个 `load_file`。名字里不含路径分隔符时在 `$libdir` 下找，所以 `'pg_tle'` 等价于 `'$libdir/pg_tle'`，而 `pg_tle.control` 里的 `module_pathname` 写的正是这个值。仓库根那份 `regress.conf` 除了许可证注释就只有一行 `shared_preload_libraries = 'pg_tle'`，回归测试每次都用它起临时实例——这行配置不是示例，是被测试覆盖的部署路径。

### 第二步：dlopen、magic 与 _PG_init

`internal_load_library` 的顺序固定：先 `dlopen`（`RTLD_NOW | RTLD_GLOBAL`，所有符号现在解析完，且后加载的库能看到先加载的），再校验 `PG_MODULE_MAGIC` 展开出的 `Pg_magic_struct` 与内核编译期那份逐字段相等，最后 `dlsym(handle, "_PG_init")` 并调用。找不到 `_PG_init` 就什么都不做——不是每个预加载库都有初始化函数。

`uni_api.c` 极短，全部内容就是 `PG_MODULE_MAGIC;` 加两个函数：

```c
_PG_init(void)
{
	pg_tle_init();
	passcheck_init();
	clientauth_init();
}
```

三行的**顺序是语义的一部分**，不是排版。第一条带"是否在预加载窗口"的守卫，第二三条不带；所以运行时 `LOAD 'pg_tle'` 撞在第一条上就抛错，后面两条根本轮不到执行。这是一个"用第一道门保护整条链"的写法，代价是顺序一旦被改动，保护就消失了。

### 第三步：pg_tle_init 的两道闸

```c
	static bool inited = false;

	if (inited)
		return;

	if (!process_shared_preload_libraries_in_progress)
		ereport(ERROR, (errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
						errmsg("pg_tle must be loaded via shared_preload_libraries")));
```

第一道闸是幂等保护：`inited` 是函数内 `static`，同一个进程里第二次进 `pg_tle_init` 直接返回。它防的是"同进程被调两次"——若没有这行，第二次会把 `prev_hook` 覆盖成自己的 `PU_hook`，钩子链出现自环，一次 `CREATE EXTENSION` 就无限递归。注意它**不**影响 `EXEC_BACKEND` 场景：子进程是 `exec` 出来的，静态变量全部重置，`inited` 初值为假，所以 `_PG_init` 会在子进程里照常重跑一遍——那正是子进程需要的（它的钩子全局量还是内核默认值）。

第二道闸是那个报错。`process_shared_preload_libraries_in_progress` 全程只真几行，所以它为假等价于说"这个库是被别的路径载入的"，具体有以下几种：会话里 `CREATE EXTENSION pg_tle`（建 `LANGUAGE C` 函数时语言校验器 `fmgr_c_validator` 会 `load_external_function`，把库 `dlopen` 进来并调 `_PG_init`）、会话里 `LOAD 'pg_tle'`、以及配错成 `session_preload_libraries` / `local_preload_libraries`（后两个"每个会话加载一遍"）。三条走同一个结论：报错，不给退化路径。

这里有一个容易被忽略的推论：**如果配置里压根没写 pg_tle，那么没有任何人会去加载这个库，这条 ERROR 也不会出现**。日志干净，`pgtle` schema 不存在，一切正常得可疑。静默与报错的分界线不在"配没配对"，而在"有没有人碰过它"。

### 第四步：PU_hook 的签名由宏决定

装钩子只有两行，但被装的函数在不同 PG 主版本上签名不同：`ProcessUtility_hook` 的参数表在 10/13/14 三个节点各变过一次（引入 `PlannedStmt`、引入 `QueryCompletion`、再加一个布尔量）。`compatibility.h` 用三个宏把差异吸收掉：

- `_PU_HOOK` 展开成 `PU_hook` 的**定义头**（返回类型加完整形参表）；
- `_prev_hook` 展开成对前驱的**调用表达式**；
- `_standard_ProcessUtility` 展开成对内核原函数的调用。

三个宏必须成套使用：写 `if (prev_hook) _prev_hook; else _standard_ProcessUtility;` 才能在每个版本上都编译通过。源码里这个三元组出现在三处——事务语句提前放行、扩展未安装提前放行、以及函数末尾对"我没插手"的统一转发。三处都得写全，漏一处就是某个分支上钩子链断掉。

`pu_parsetree` 是第四个宏，展开成 `(Node *) pstmt->utilityStmt`。它存在的原因和签名宏一样：把"从参数里掏出语法树"这件事收在一处，免得每个分支各写一遍，将来内核改结构时漏改一处。

### 第五步：passcheck 为什么"永远装钩子"

`passcheck_init` 第一件事就是装钩子，注释写得很直白——"We always load password check hook to avoid restarts"：

```c
	next_check_password_hook = check_password_hook;
	check_password_hook = passcheck_check_password_hook;
```

注意它**没有**在 `_init` 里判断开关。开关的判断在钩子函数体内部：进来先调前驱，再看 `enable_passcheck_feature == FEATURE_OFF` 就返回。这样一来 `pgtle.enable_password_check` 就能是 `PGC_SIGHUP`——参数从 `off` 改成 `on` 的那一刻起，下一次 `ALTER ROLE ... PASSWORD` 就会被接管，不需要重启，也不需要重新加载库。钩子常驻的成本是一次函数调用，收益是"改配置即生效"。

代价是每次改密码都会穿过 pg_tle 的代码，哪怕这个功能关着。钩子链上多一环就是多一层风险，所以它把最贵的部分（建 worker、连库、跑用户函数）全放在开关之后，前置只有一次全局变量比较。

### 第六步：共享内存请求的两个时代

两个子系统都要一块共享内存和一把命名轻量锁，但"在哪儿申请"这件事在 PG 15 改了：

```c
#if (PG_VERSION_NUM < 150000)
	RequestNamedLWLockTranche(passcheck_shmem_name, 1);
	RequestAddinShmemSpace(passcheck_shared_memsize());
#endif

#if (PG_VERSION_NUM >= 150000)
	prev_shmem_request_hook = shmem_request_hook;
	shmem_request_hook = passcheck_shmem_request;
#endif
```

低版本在 `_init` 里直接申请；15 及以上必须挂 `shmem_request_hook`，在那个钩子里申请。这道分界线在核心里是一个硬闸：`RequestAddinShmemSpace` 开头就是 `if (!process_shmem_requests_in_progress) elog(FATAL, "cannot request additional shared memory outside shmem_request_hook")`，而 `process_shmem_requests_in_progress` 只在 `process_shmem_requests()` 里置真——那个函数先置真、调 `shmem_request_hook`、再置假。所以 PG 15 上在 `_init` 里直接调这个函数是 `FATAL`，postmaster 起不来；`RequestNamedLWLockTranche` 有一模一样的守卫。

为什么内核要把这一步推迟：尺寸计算要等 `MaxBackends`、`MaxConnections` 这类量算完之后才能定型，而 `_init` 跑在那个时刻之前。`shmem_request_hook` 就是"参数已经定了、总量还没算"那一段留给扩展的接口。

两支都不忘先存前驱、再挂自己，顺序与别的钩子完全一致。也因此两个 `prev_shmem_request_hook` 是两份独立的静态变量，链式顺序同样是安装顺序的逆序。

### 第七步：clientauth 的三个早退

`clientauth_init` 的结构是"先定义参数，再做三件事之前的三道闸"：

```c
	/* Do not register hooks or background workers if we are in pg_upgrade */
	if (IsBinaryUpgrade)
		return;
	/* Do not register hooks or background workers if clientauth is disabled */
	if (enable_clientauth_feature == FEATURE_OFF)
		return;
```

两个 `return` 都在挂钩子与登记 worker 之前，所以默认配置（`off`）下这个函数把五个参数定义完就结束了，一条钩子、一个 worker 都没有。

`IsBinaryUpgrade` 那一支处理的是 `pg_upgrade`：升级期间新集群的配置文件是从旧集群抄来的，`pgtle.enable_clientauth` 很可能还是 `on`，于是 `_init` 一定会被调到。如果照常往下走，就会真的登记一批认证 worker，而它们在升级过程中连接到一个人为制造出来的中间态数据库上跑用户函数。提前切掉比在 worker 里再加一层判断便宜，代价是升级窗口里 clientauth 完全不工作——而那本来就该是它的语义。

`enable_clientauth_feature == FEATURE_OFF` 这一支更值得琢磨：它在 `_init` 里读一次参数就决定了装不装。所以 `pgtle.enable_clientauth` 虽然标着 `PGC_SIGHUP`，**单靠 reload 无法真正开启功能**——参数值改了，钩子装的时机已经过去了。文档里那句"set ... to on and restart the database"就是这件事的直白翻译。反过来，"开 → 关"是能靠 reload 生效的：钩子体里也有一句相同的判断，改完下一次连接就被放行。这也解释了为什么它与 `pgtle.enable_password_check` 同名同型却是两种命运：后者的钩子无条件装，两个方向都能热改。

### 第八步：登记 worker 并回读链表核对

真正登记的是一个循环，每个 worker 只改 `bgw_name` 与 `bgw_main_arg` 两个字段，其余共享：

```c
	for (int i = 0; i < clientauth_num_parallel_workers; i++)
	{
		snprintf(worker.bgw_name, BGW_MAXLEN, "%s worker %d", clientauth_worker_name, i);
		worker.bgw_main_arg = Int32GetDatum(i);
		RegisterBackgroundWorker(&worker);
	}
```

`RegisterBackgroundWorker` 返回 `void`，名额超了只打一条 `LOG` 就静默丢弃——这是这套 API 最著名的坑。pg_tle 的处理是**事后回读链表自证**：遍历 `BackgroundWorkerList`，数出 `bgw_type` 等于 `"pg_tle_clientauth worker"` 的条目，少于期望值就报错，hint 直接给出两个可选动作（调大 `max_worker_processes`，或调小 `pgtle.clientauth_num_parallel_workers`）。

这个自证成立的前提是 `bgw_type` 被显式填成了可识别的字符串，且**不带序号**——所以它才是匹配键。`bgw_name` 那头反而有个小瑕疵：模板是 `"%s worker %d"` 而 `clientauth_worker_name` 本身已经是 `"pg_tle_clientauth worker"`，于是 `ps` 里看到的名字是 `pg_tle_clientauth worker worker 0`，`worker` 重复了一次。它只影响观感，不影响任何判定——因为核对用的是 `bgw_type`，不是 `bgw_name`。若不留 `bgw_type`，内核会把它回落成 `bgw_name`，那时按前缀匹配就得先把重复的 `worker` 处理掉。

顺带说清一个容易混淆的对比：**`passcheck` 的 worker 是动态的，`clientauth` 的是静态的**。passcheck 在钩子函数里 `RegisterDynamicBackgroundWorker` 拿一个 `BackgroundWorkerHandle`，用完 `TerminateBackgroundWorker` 收掉，一次只有一个；clientauth 走 `RegisterBackgroundWorker`，占的是 postmaster 的固定编制，进程一直活着扫队列。前者解决"偶发的一次跨库查询"，后者解决"每个连接都要判一次"。

### 第九步：_PG_fini 为什么基本不会跑

`uni_api.c` 里另一个函数只有一行：

```c
_PG_fini(void)
{
	pg_tle_fini();
}
```

而 `pg_tle_fini` 只有一句 `ProcessUtility_hook = prev_hook;`。

这段代码是可疑的，原因有三个层次。**其一，内核不调用 `_PG_fini`**：`internal_load_library` 只 `dlsym` `_PG_init`，`dlclose` 也不会去找这个符号，所以"卸载扩展时还原钩子"这件事在 PostgreSQL 里没有对应时机。**其二，即使被调用，它也只还原一条链**：`check_password_hook`、`ClientAuthentication_hook`、两个 `shmem_startup_hook` 全都不管，`inited` 也不会被重置——所以还原完再进一次 `pg_tle_init` 会因为 `inited` 为真直接返回，钩子再也装不上。**其三，它与 `_PG_init` 不对称**：init 侧有三个子系统各自的入口，fini 侧只有 `pg_tle_init` 有配对函数，`passcheck_init` 与 `clientauth_init` 根本没有对应的 fini——这不是遗漏，而是那两个子系统本来就没有"卸载"这个语义（钩子一旦装上、worker 一旦登记，只能由 postmaster 的退出带下去）。

结论不是"这行代码写错了"，而是"它守的是一条不存在的路径"。真正需要清理的资源——共享内存结构、后台进程——也不是靠还原指针能释放的，那些属于 postmaster 的生命周期。

## 一次操作里数据怎么变

拿一次冷启动走完：`postgresql.conf` 里有 `shared_preload_libraries = 'pg_tle'` 和 `pgtle.enable_clientauth = 'on'`、`pgtle.clientauth_num_parallel_workers = 2`，集群里已经 `CREATE EXTENSION pg_tle`。执行 `pg_ctl start`。

| 步 | 谁在动 | 动作 | 关键状态 |
|---|---|---|---|
| 0 | 起点 | 进程还没起 | 磁盘上有 `pgtle.feature_info` 表、可能有 TLE 制品函数 |
| 1 | postmaster | 读 `postgresql.conf` | `shared_preload_libraries_string = "pg_tle"`、`pgtle.*` 七个值已可读 |
| 2 | postmaster | `process_shared_preload_libraries()` | `_in_progress = true` |
| 3 | postmaster | `dlopen` + magic 校验 + `dlsym` | 库已加载，`file_list` 多一条 |
| 4 | `pg_tle_init` | `inited` 为假、`_in_progress` 为真 | 继续 |
| 5 | `pg_tle_init` | `prev_hook = ProcessUtility_hook`（此时为 `NULL`） | 链头变成 `PU_hook`，前驱为 `NULL` |
| 6 | `passcheck_init` | 装 `check_password_hook`、定义 2 个参数 | 密码钩子链头变成 pg_tle 的函数 |
| 7 | `passcheck_init` | 低版本直接申请共享内存；15+ 挂 `shmem_request_hook` | 尺寸需求已登记，结构尚未创建 |
| 8 | `clientauth_init` | 定义 5 个参数 | `enable_clientauth_feature = on`、`num_parallel_workers = 2` |
| 9 | `clientauth_init` | `IsBinaryUpgrade` 为假、开关为 `on` | 过两道闸，继续 |
| 10 | `clientauth_init` | 申请共享内存、装 `ClientAuthentication_hook`、装 `shmem_startup_hook` | 认证钩子链头换成 pg_tle 的函数 |
| 11 | `clientauth_init` | 循环两次 `RegisterBackgroundWorker`，回读链表 | `BackgroundWorkerList` 多两条，核对通过 |
| 12 | postmaster | `load_libraries` 返回 | `_in_progress = false`、`_done = true` |
| 13 | postmaster | 定共享内存尺寸、分配 | 此后 `passcheck_ss` / `clientauth_ss` 可被创建 |
| 14 | postmaster | 跑 `shmem_startup_hook` 链 | 先 `clientauth_shmem_startup`（建 256 槽队列、初始化 2 组条件变量），再 `passcheck_shmem_startup` |
| 15 | postmaster | 状态推进到一致点 | 静态 worker 满足启动条件，fork 出两个 clientauth worker |

四点值得留意。**第一，第 5 步 `prev_hook` 拿到的是 `NULL`**，因为 pg_tle 通常是预加载列表里唯一动 `ProcessUtility` 的库。真出现第二个扩展也挂这条链时，后装的那个前驱才非空——顺序由预加载列表的书写顺序决定。**第二，第 9 步那道闸决定了第 10 到 15 步全都不发生**：默认 `off` 时，这次启动的 pg_tle 只有一个 PU 钩子和一个密码钩子，没有任何认证 worker，`pg_stat_activity` 里也看不到它们。**第三，第 14 步的钩子链是逆序执行的**：`clientauth` 后装所以先跑，它跑完调前驱才轮到 `passcheck`，两个 `ShmemInitStruct` 都在 `AddinShmemInitLock` 保护下先后完成。**第四，第 4 步那次 `inited` 判断在 `EXEC_BACKEND` 下会再走一遍**：子进程是 `exec` 出来的，静态变量全部重置，`inited` 初值为假，于是 `_PG_init` 在子进程里重跑；此时 `process_shared_preload_libraries_in_progress` 仍为真（内核在 `EXEC_BACKEND` 的子进程里会主动跑一次预加载），所以它不会报错，而是把钩子在子进程里再装一遍——这一遍恰好是子进程需要的，它自己那份钩子全局量还是内核默认值。

<figure class="wiki-viz" data-viz="pgtle-preload-branches" data-kind="flow-chart" data-title="pg_tle_init 的两道闸与 clientauth_init 的两道闸：哪条路 return、哪条路 ereport"></figure>

### 为什么默认配置下 clientauth 什么都没装

这是最容易被误读成 bug 的行为，但它是三件事叠出来的必然结果。

第一，认证钩子要在**每个新连接**上生效，而钩子是进程级全局量，只有 postmaster 在 fork 之前装好，子进程才继承得到。第二，`clientauth` 的执行体是一个连了数据库的常驻 worker，它必须在共享内存定尺寸之前登记，也就是同一个窗口。第三，这个功能对性能有实质影响（每个连接多一次共享内存往返，还要等 worker 唤醒），所以默认值定成 `off`。

三者合起来：装钩子的时机只有一处、且只有一次，开关的默认值又是关，于是"默认情况下这个功能连钩子都不存在"。它跟"钩子装上了但内部判开关"是两种设计，差别体现在改配置的方向上——后者两个方向都能靠 `SIGHUP` 生效，前者只有"关"这个方向能，要从关变成开只能重启。`pgtle.enable_password_check` 走的是后一种，`pgtle.enable_clientauth` 走的是前一种，两者名字长得像，行为完全不同。

### 为什么守卫只写一条

`pg_tle_init` 检查 `process_shared_preload_libraries_in_progress`，`passcheck_init` 和 `clientauth_init` 都不检查。这不是漏写，是把检查集中到链首：只要第一条抛了 `ERROR`，后面两条不会执行，等价于三条都有守卫。

但它有一个明确的前提——`_PG_init` 里的调用顺序不能变，也不能有谁单独调后两个函数。这个前提在源码里没有任何强制：没有注释声明、没有断言、没有测试。把 `passcheck_init()` 提到第一行，`LOAD 'pg_tle'` 依然会报错（`pg_tle_init` 还在链上），但报错之前那个会话里已经挂上了密码钩子——一条装着、却永远不会被预加载路径补全的钩子链。错误照旧，副作用多了一条，排查时更容易怀疑错方向。

更稳妥的写法是让每个 `_init` 自己守一次（成本是一次布尔比较），或者在 `_PG_init` 里写一行注释把顺序的语义钉住。现在这个写法省了两次判断，代价是把一条隐含契约散在了三个文件里。

## 关键取舍

### 取舍一：强制 preload，而不是退化成普通库

代价是：忘记配 `shared_preload_libraries` 的用户拿到的不是一个"能部分工作"的库，而是一个会 `ERROR` 的库。任何一次 `CREATE EXTENSION pg_tle`、任何一次 `LOAD`，都会撞上那条 `pg_tle must be loaded via shared_preload_libraries`。

换成"没预加载就只建表、不装钩子"会怎样：用户会得到一个看起来装好了的 pg_tle，`pgtle` schema 在、API 函数在、`pgtle.install_extension()` 能成功写入，然后 `CREATE EXTENSION some_tle` 报"control file does not exist"——一个和根因毫无关系的错误。**用一次显式失败换掉一个错位三层的静默失效，这是这一页最值得记住的取舍。**

### 取舍二：clientauth 的开关在 init 里读，而不是在钩子里读

代价是：`pgtle.enable_clientauth` 被定义成 `PGC_SIGHUP`，看起来能热改，实际只有"关"这个方向生效，必须重启才能开。同一族里 `pgtle.enable_password_check` 是两个方向都能热改的，两个参数长得几乎一样，行为却不同，用户很容易在这一点上浪费半天。

换成"钩子永远装、内部判开关"会怎样：需要额外解决"worker 数量也是 `PGC_POSTMASTER`，钩子热开之后 worker 从哪来"这个问题——静态 worker 只能在预加载窗口登记，钩子开了却没有 worker，连接会卡在等条件变量上。**用"必须重启才能开"这个明确的代价，换掉"钩子开了但没人处理"这种死锁，对一个默认关闭的功能是划算的。**

### 取舍三：静态 worker，而不是动态 worker

代价是：`clientauth` 占 `pgtle.clientauth_num_parallel_workers` 个 `max_worker_processes` 名额，永远不释放，而且是在集群启动时就占掉——即使这一整天没有一个人登录。默认 1 个，配到 4 就是 4 个常驻。

换成 `RegisterDynamicBackgroundWorker`（`passcheck` 走的那条）会怎样：能按需启停、用完就收，但要付"每次连接都要起一个进程"的成本，而认证是热路径上的每一次连接。`passcheck` 一次只有一个改密码请求，动态开合合理；`clientauth` 每秒可能有几十次连接，每次 `fork` 一个进程是不可接受的。**同一个扩展里两种 worker 都用上了，选择的依据是"这件事发生的频率"，不是 API 新旧。**

### 取舍四：pg_tle 自己接管 ProcessUtility，而不是注册事件触发器

代价是：`PU_hook` 每次都要在 utility 路径上跑一遍，包括那些与扩展完全无关的 DDL；而且它必须自己处理事务状态（`TransactionStmt` 要在 `get_extension_oid` 之前跳过，否则中止事务里的 `ROLLBACK` 会触发一次不在事务里的 relcache 查找）。

换成事件触发器会怎样：事件触发器是 SQL 层的函数，`ddl_command_start` 只能"看见然后拒绝"（`RAISE EXCEPTION`），没有任何手段替换掉这次命令的执行体——而"接管 `CREATE EXTENSION` 并用自己的方式装配"必须整体替换执行体。预加载窗口里另有一个 C 层钩子 `object_access_hook`，但它的形参只有 `(access, classId, objectId, subId, arg)`，拿不到完整的 `CreateExtensionStmt`，也就无从改写 `CREATE EXTENSION` 的参数。**用一条要在每个 DDL 上都跑一遍的钩子，换到"能在语句执行前完整接管"的能力，这是这个扩展存在的技术前提。**

## 边界与常见误解

**误解一：以为 `CREATE EXTENSION pg_tle` 等于把功能装上了。** 实际它只建 schema、表和一批 `LANGUAGE C` 的 API 函数。建这些函数的瞬间，语言校验器会 `dlopen` 这个库并调 `_PG_init`，此刻 `process_shared_preload_libraries_in_progress` 为假，`pg_tle_init` 直接 `ereport(ERROR)`——所以**真没配预加载时，`CREATE EXTENSION pg_tle` 本身就会失败**。能看到 `pgtle` schema 建出来，反倒说明至少有一个进程在预加载窗口里加载过它。

**误解二：以为改了 `shared_preload_libraries` 用 `pg_reload_conf()` 就能生效。** 不能。它是 `PGC_POSTMASTER` 参数，重载时只会打一句"parameter cannot be changed without restarting the server"，并标记 `GUC_PENDING_RESTART`。必须重启。同理 `pgtle.clientauth_db_name` 与 `pgtle.clientauth_num_parallel_workers` 也都只能重启改。

**误解三：以为 `pgtle.enable_clientauth` 是 `PGC_SIGHUP`，所以热改就能用。** 两个方向不对称：**开 → 关**能生效（钩子体内也有一句 `if (enable_clientauth_feature == FEATURE_OFF) return;`，改完下一次连接就直接放行）；**关 → 开**不能（默认 `off` 时钩子根本没装，`clientauth_init` 那次读取错过了，改值不会让安装动作重跑）。要真正开启必须重启。这是"参数可重载"与"功能可热开"之间最容易混淆的一处。

**误解四：以为 `_PG_fini` 会在卸载扩展时被调用。** PostgreSQL 内核里没有这个符号的任何引用点，`dlclose` 也不找它。pg_tle 的 `_PG_fini` 因此是一条不会被执行到的路径；而且它只还原 `ProcessUtility_hook` 一条链，就算被调用，`check_password_hook` 与认证钩子也还挂着，`inited` 也还是真。

**误解五：以为 `_PG_init` 是"每个连接调一次"的钩子。** 正常 `fork` 模型下，库在 postmaster 里加载过，子进程继承内存映像，不会再调 `_PG_init`。只有两类进程会重跑：`EXEC_BACKEND`（Windows）下的每个子进程，以及会话里首次 `LOAD`——而对 pg_tle 来说后一条路径会直接撞上那条 ERROR，等于什么都装不上。所以里面不能放"每会话都该初始化一次"的东西：那样的代码在 Linux 上只会在 postmaster 里跑过一遍。

**误解六：以为配到 `session_preload_libraries` 也差不多。** 它是"每建立一个会话就加载一遍"，`in_progress` 一样为假。写错变量的运维会发现每个新连接都报同一条 `must be loaded via shared_preload_libraries`，而钩子永远装不上。`local_preload_libraries` 同理，且它还有额外的路径限制。

**误解七：以为 worker 名额不够时 `RegisterBackgroundWorker` 会报错。** 它返回 `void`，名额超了只打一条 `LOG` 就丢弃。pg_tle 的应对是登记完回读 `BackgroundWorkerList` 按 `bgw_type` 数一遍，不足就报错并提示调大 `max_worker_processes`——这一步是扩展自己补的，不是内核保证的。

**误解八：以为 `pgtle.clientauth_num_parallel_workers` 可以随便调大。** 上界是 `min(MaxConnections, 256)`，因为共享内存里的槽位数组长度是固定的 `CLIENT_AUTH_MAX_PENDING_ENTRIES = 256`。调超了参数会被拒；调到 256 意味着每个连接一个专属 worker，那是把 `max_worker_processes` 当连接池用。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/uni_api.c` | `_PG_init` | 全页起点：三行调用，顺序即语义 |
| `src/uni_api.c` | `_PG_fini` | 只有 `pg_tle_fini()` 一行，内核不会调它 |
| `src/tleextension.c` | `pg_tle_init` | 幂等守卫 + 预加载守卫 + 接管 `ProcessUtility_hook` |
| `src/tleextension.c` | `pg_tle_fini` | 只还原 `ProcessUtility_hook`，不重置 `inited` |
| `src/tleextension.c` | `prev_hook` | 保存原链头的静态变量，`PU_hook` 的转发目标 |
| `src/tleextension.c` | `PU_hook` | 被装的钩子本体，三处转发共用同一套 `_prev_hook` 三元组 |
| `src/tleextension.c` | `process_shared_preload_libraries_in_progress` | 区分"预加载"与"会话里加载"的唯一标志 |
| `src/passcheck.c` | `passcheck_init` | 无条件装密码钩子、定义 2 个参数、登记共享内存 |
| `src/passcheck.c` | `check_password_hook` | 被接管的全局链头 |
| `src/passcheck.c` | `next_check_password_hook` | 前驱，钩子体开头先转发 |
| `src/passcheck.c` | `passcheck_shmem_startup` | 真正 `ShmemInitStruct` 的地方，预加载阶段只登记尺寸 |
| `src/clientauth.c` | `clientauth_init` | 5 个参数、两道闸、装钩子、登记 N 个静态 worker、回读核对 |
| `src/clientauth.c` | `prev_clientauth_hook` | 认证钩子链的前驱 |
| `src/clientauth.c` | `clientauth_launcher_main` | 静态 worker 入口，按 `bgw_main_arg` 决定扫哪些槽 |
| `src/clientauth.c` | `IsBinaryUpgrade` | 升级期间直接 return，不登记钩子与 worker |
| `src/clientauth.c` | `BackgroundWorkerList` | 登记后回读核对 `bgw_type` 的链表 |
| `include/compatibility.h` | `_PU_HOOK` | 把三个 PG 版本的 `PU_hook` 签名收成一个宏 |
| `include/compatibility.h` | `_prev_hook` | 按版本展开成正确的转发调用 |
| `include/compatibility.h` | `pu_parsetree` | `(Node *) pstmt->utilityStmt`，各分支统一取语法树的入口 |

## 参考

- [pg_tle 官方仓库](https://github.com/aws/pg_tle)：本文所有符号的出处，`src/uni_api.c` 与三个 `_init` 覆盖整条装载链。
- [pg_tle 安装文档](https://github.com/aws/pg_tle/blob/main/docs/01_install.md)：三种把 `pg_tle` 写进 `shared_preload_libraries` 的方法，以及"必须先配置再 `CREATE EXTENSION`"的上游说明。
- [pg_tle hooks 文档](https://github.com/aws/pg_tle/blob/main/docs/04_hooks.md)：`passcheck` 与 `clientauth` 三态开关的语义，以及 clientauth 那句"set to on and restart the database"。
- [PostgreSQL 文档：Client Connection Defaults（含 shared_preload_libraries）](https://www.postgresql.org/docs/current/runtime-config-client.html)：`shared_preload_libraries` 的官方语义与"改后需重启"的说明。
- [PostgreSQL 文档：Background Worker Processes](https://www.postgresql.org/docs/current/bgworker.html)：`BackgroundWorker` 结构体、`bgw_start_time` 三档语义与 `RegisterBackgroundWorker` 的调用约束。

## 与主核 / AI 的关系

主核的模块加载是"链接期静态确定 + 运行期开关"，没有"库被载入时执行初始化"的钩子。对照这一页，四条工程启示：

1. **把加载方式的约束写成会响的错，而不是注释。** `pg_tle_init` 用一次 `ereport` 把"必须预加载"钉住，代价是忘配的用户立刻见错、收益是没有人会拿到一个静默失效的安装。给 agent 写插件式扩展点时，如果只暴露入口不暴露"我是怎么被加载的"，写出静默失效初始化的概率极高。
2. **初始化顺序是一种隐含契约，要显式写下来。** 三条 `_init` 只有第一条带守卫，靠顺序保护后两条；改一行顺序就静默失去保护。**能自动挡住的约束不要只靠调用顺序。**
3. **注册类接口不回报失败，就得自己回读核对。** `RegisterBackgroundWorker` 返回 `void`，名额超了只 `LOG` 一句；pg_tle 补了一次链表遍历。agent 生成"注册一个常驻任务"的代码时几乎不会想到这一步。
4. **开关的默认值要和它的安装时机一起设计。** 同一族里一个参数能热改、另一个必须重启，区别不在参数类型，而在"安装动作能否推迟到调用时"。设计功能的开关时，先问清楚它管的东西是"每次调用时读的状态"还是"进程树建好时定型的结构"。
