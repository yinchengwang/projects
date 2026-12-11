---
project: pg_duckdb
feature: shared-preload-libraries-p-g-init
title: shared_preload_libraries 加载与 _PG_init 钩子六处注册
page_type: feature
schema_version: 2
refs:
  - path: src/pgduckdb.cpp
    symbols: [_PG_init, process_shared_preload_libraries_in_progress, PG_MODULE_MAGIC_EXT]
  - path: src/pgduckdb_guc.cpp
    symbols: [InitGUC, InitGUCHooks, DuckAssignTimezone, MakeDirName, DefineCustomDuckDBVariable]
  - path: src/pgduckdb_hooks.cpp
    symbols: [DuckdbInitHooks, DuckdbPlannerHook, DuckdbExecutorStartHook, prev_planner_hook, DuckdbEmitLogHook]
  - path: src/pgduckdb_node.cpp
    symbols: [DuckdbInitNode, duckdb_scan_scan_methods, duckdb_scan_exec_methods, RegisterCustomScanMethods]
  - path: src/pgduckdb_background_worker.cpp
    symbols: [InitBackgroundWorkersShmem, ShmemRequest, ShmemStartup, StartBackgroundWorkerIfNeeded]
  - path: src/pgduckdb_xact.cpp
    symbols: [RegisterDuckdbXactCallback, DuckdbXactCallback, DuckdbSubXactCallback, transaction_handler_configured]
---

# shared_preload_libraries 加载与 _PG_init 钩子六处注册

## 先讲个场景

运维照 README 装 pg_duckdb，把库文件放进 `pg_config --pkglibdir`，在 `postgresql.conf` 末尾追加一行 `shared_preload_libraries = 'pg_duckdb'`，然后为了让"配置生效"执行了 `pg_ctl reload`。日志静悄悄，`pg_ctl` 返回成功，一切看起来都好了。

接着 `CREATE EXTENSION pg_duckdb;`：

```
ERROR:  pg_duckdb needs to be loaded via shared_preload_libraries
HINT:  Add pg_duckdb to shared_preload_libraries.
```

这句话在运维眼里是荒谬的——配置里明明写了。于是排查跑偏：查配置文件名对不对、查 `ALTER SYSTEM` 有没有覆盖、查是不是被 `include_dir` 拼坏了、查装的版本要不要改库名。真正的解释只有一句：**那一行配置从来没被读过**。`shared_preload_libraries` 是 `PGC_POSTMASTER` 参数，只在 postmaster 启动那一刻读一次，reload 只会在内存里给它挂一个"待重启生效"的标记。

而那个报错之所以出现，恰恰因为 `CREATE EXTENSION` 真的碰了这个库：扩展脚本里的 C 函数用 `MODULE_PATHNAME` 声明，语言校验器在建函数时 `dlopen` 这个 `.so` 并调用它的 `_PG_init`，那一刻 `process_shared_preload_libraries_in_progress` 是假，守卫于是抛错，整个 `CREATE EXTENSION` 事务回滚。**所以"扩展建不出来"其实是配对成功的信号，"建出来了"才说明预加载路径走通了**——这条反直觉的因果，是本页要讲清的第一件事。

第二件事更隐蔽：就算预加载配对了、`CREATE EXTENSION` 也成功了，此刻系统里**仍然没有 DuckDB 实例**。`_PG_init` 一次都没有创建过它，没连过 MotherDuck，没读过 `pg_extension`。它只在 postmaster 里干了六件事：登记参数、抢一个内核 GUC 的赋值钩子、串起七个执行期钩子、注册一种自定义扫描节点、申请一块共享内存并挂上两段生命周期回调、登记事务与子事务回调。这六件事全是"把位置占好"，没有一件是"开始干活"。干活要等到某个会话里第一条真正需要 DuckDB 的查询到达 planner 钩子，实例才被惰性建出来。

于是这一页讲的是 pg_duckdb 的"接线图"：一行配置如何变成一组参数、七个钩子槽位、一种扫描方法和一块共享内存。这张图没接好，后面所有机制——planner 下推、CustomScan 执行、事务桥接、MotherDuck 目录同步——都不会有机会运行；而这张图接得对不对，从外面看只有两种表现：要么 `CREATE EXTENSION` 报错，要么一切正常但某类查询悄悄走了 Postgres。

## 一句话职责

`_PG_init` 是 `pg_duckdb.so` 被 postmaster 在预加载窗口里载入时唯一会被调用的入口：它先用 `process_shared_preload_libraries_in_progress` 拒绝一切非预加载的载入方式，再按固定顺序调六个初始化函数——`InitGUC` 定义 28 个 `duckdb.*` 参数、`InitGUCHooks` 把内核 `TimeZone` 的赋值钩子接到 DuckDB 上、`DuckdbInitHooks` 串起七个执行期钩子、`DuckdbInitNode` 注册 `DuckDBScan` 自定义扫描方法、`InitBackgroundWorkersShmem` 申请共享内存并挂 `shmem_request`/`shmem_startup` 回调、`RegisterDuckdbXactCallback` 登记事务与子事务回调——六步全部只做登记，不创建 DuckDB 实例、不读系统表、不启动任何进程。

## 机制是什么

### 它解决什么

三个硬约束，每一个都只有"在预加载窗口里做"这一种合法解法：

1. **自定义 GUC 必须在共享内存定尺寸之前定义完**。`PGC_POSTMASTER` 级的自定义参数若在预加载窗口之外定义，内核直接 `elog(FATAL)`；即便是 `PGC_USERSET`，`DefineCustom*Variable` 也会把变量挂进全局 GUC 表，而这张表在 postmaster 里只有一份，子进程靠 `fork` 继承。`duckdb.postgres_role` 就是 `PGC_POSTMASTER` 级——它决定"哪些角色被允许使用 DuckDB 执行"，必须在进程树建好之前定型。
2. **执行期钩子必须让每一个后端都看得见**。planner、executor、utility 这些钩子变量是 postmaster 的全局变量，`fork` 出来的后端继承同一份值。只在 postmaster 里装一次，全集群生效；如果在某个会话里装，就只有那个会话的后续查询受影响。pg_duckdb 要的是"任何一条 SQL 都可能被下推"，只能在预加载窗口里装。
3. **附加共享内存必须在尺寸计算之前申请**。`RequestAddinShmemSpace` 只能在 `shmem_request_hook`（或预加载窗口本身）里调，晚了就没有位置了。pg_duckdb 为 MotherDuck 目录同步的后台工作进程状态申请了一块 `BackgroundWorkerShmemStruct`，再加一张以数据库 OID 为键的哈希表。这两样东西的尺寸参与总共享内存计算，必须在 `InitializeMaxBackends` 之前报上去。

### 它不解决什么

五条边界，每一条都对应一类真实的误判：

- **不创建 DuckDB 实例**。预加载阶段连 `DuckDBManager::IsInitialized()` 都是假。真正建实例发生在第一条需要 DuckDB 的查询里，而且每个后端进程各建一份（同一进程内复用）。所以"预加载成功"离"能查 parquet"还差一整条 lazy 初始化链。
- **不判断扩展是否安装**。`IsExtensionRegistered()` 要读 `pg_extension`，必须在一个活动事务里跑；预加载阶段根本没有事务上下文，连 `ActiveSnapshot` 都没有。pg_duckdb 于是把"扩展装没装"这个判断推到每个钩子函数内部，读一次缓存起来，靠失效回调刷新。
- **不注册静态后台工作进程**。这一点和 pg_cron 正好相反：pg_cron 在 `_PG_init` 里 `RegisterBackgroundWorker` 占一个永久槽位，pg_duckdb 只在预加载里申请共享内存，真正的 worker 由会话在需要时用 `RegisterDynamicBackgroundWorker` 动态注册。预加载阶段一个进程都不 fork。
- **没有 `_PG_fini`**。整个仓库里没有这个符号的定义，PostgreSQL 内核里也没有它的引用点——`dlclose` 不会去找它。所有清理只能挂 `before_shmem_exit` / `on_proc_exit` 之类的回调，`_PG_init` 里登记的共享内存状态正是一个例子。
- **不做 `pg_upgrade` 短路**。pg_cron 在 `_PG_init` 第一行判 `IsBinaryUpgrade` 就 `return`，pg_duckdb 没有这道判断。原因在取舍一节展开：它预加载阶段不写任何东西到用户库，危险面比 pg_cron 小得多。

### 上下游是谁

- **上游**：`postgresql.conf` 的 `shared_preload_libraries` 被读成 `shared_preload_libraries_string`；`process_shared_preload_libraries()` 把 `process_shared_preload_libraries_in_progress` 置真，`load_libraries` 按逗号切分，对每个名字调 `load_file`，最终落到 `internal_load_library`：`dlopen` → 校验 magic block → `dlsym("_PG_init")` → 调用。
- **下游**：`DefineCustom*Variable` 写进 GUC 表；七个 `*_hook` 全局变量被覆盖；`RegisterCustomScanMethods` 把 `duckdb_scan_scan_methods` 挂进内核的自定义扫描方法登记表；`shmem_request_hook` / `shmem_startup_hook` 在共享内存生命周期的两个时刻被回调；`RegisterXactCallback` / `RegisterSubXactCallback` 把两个 C++ 回调挂进事务管理器。
- **邻居**：`pg_duckdb.control` 的 `module_pathname = '$libdir/pg_duckdb'` 决定 `.so` 从哪里 `dlopen`；`PG_MODULE_MAGIC_EXT`（新版本内核）或 `PG_MODULE_MAGIC`（旧版本）提供 ABI 校验块；`duckdb.*` 参数族是后面所有机制的开关面——`duckdb.force_execution` 决定是否强制下推，`duckdb.postgres_role` 决定谁能用。

<figure class="wiki-viz" data-viz="pgduckdb-init-layers" data-kind="arch-layers" data-title="_PG_init 的六处登记分别落在哪一层：GUC 表、内核钩子变量、扫描方法表、共享内存、事务管理器"></figure>

## 数据结构长什么样

### 六次调用的形状

`_PG_init` 的函数体只有九行有效代码，六次调用的形态高度一致：没有返回值、没有参数、失败就抛错。这种"全副作用、全 void"的签名是刻意的——预加载阶段没有调用方可以接收返回值，任何"注册失败"都只能变成异常让 postmaster 起不来，或者变成日志让问题延后发现。

| 顺序 | 调用 | 落在哪个文件 | 实际写入了什么 |
|---|---|---|---|
| 1 | `pgduckdb::InitGUC()` | `pgduckdb_guc.cpp` | 9 个 `DefineCustomVariable` + 19 个 `DefineCustomDuckDBVariable`，共 28 条 GUC 定义 |
| 2 | `pgduckdb::InitGUCHooks()` | `pgduckdb_guc.cpp` | 替换内核 `TimeZone` 参数的 `assign_hook`，旧钩子存进 `prev_tz_assign_hook` |
| 3 | `DuckdbInitHooks()` | `pgduckdb_hooks.cpp` | 6 个钩子槽位 + 转调 `DuckdbInitUtilityHook()` 的第 7 个 |
| 4 | `DuckdbInitNode()` | `pgduckdb_node.cpp` | 填 `duckdb_scan_scan_methods` 与 `duckdb_scan_exec_methods`，注册 `"DuckDBScan"` |
| 5 | `pgduckdb::InitBackgroundWorkersShmem()` | `pgduckdb_background_worker.cpp` | 两段共享内存回调 + 一个随机 UUID 会话提示 |
| 6 | `pgduckdb::RegisterDuckdbXactCallback()` | `pgduckdb_xact.cpp` | `RegisterXactCallback` + `RegisterSubXactCallback` 各一次 |

### 十二个钩子槽位

"六处注册"指的是六次函数调用，它们在 PostgreSQL 里实际占用的槽位是十二个。把这张表记住，比记住函数名有用得多——因为排查线上问题时，症状总是落在槽位上，而不是调用上。

| 槽位 | 装上的函数 | 有没有标准实现兜底 | 什么时候被调用 |
|---|---|---|---|
| `planner_hook` | `DuckdbPlannerHook` | `standard_planner` | 每条 SQL 规划时 |
| `ExecutorStart_hook` | `DuckdbExecutorStartHook` | `standard_ExecutorStart` | 执行器启动时 |
| `ExecutorFinish_hook` | `DuckdbExecutorFinishHook` | `standard_ExecutorFinish` | 执行器收尾时 |
| `ExplainOneQuery_hook` | `DuckdbExplainOneQueryHook` | `standard_ExplainOneQuery` | `EXPLAIN` 每条查询 |
| `emit_log_hook` | `DuckdbEmitLogHook` | 无（`prev` 可能为 `NULL`） | 每次写日志 |
| `post_parse_analyze_hook` | `DuckdbPostParseAnalyzeHook` | 无（`prev` 可能为 `NULL`） | 语法分析后 |
| `ProcessUtility_hook` | `DuckdbUtilityHook` | `standard_ProcessUtility` | 每条 DDL/工具命令 |
| `shmem_request_hook` | `ShmemRequest` | 前一个钩子（可为 `NULL`） | 共享内存尺寸计算前 |
| `shmem_startup_hook` | `ShmemStartup` | 前一个钩子（可为 `NULL`） | 共享内存挂载后 |
| `RegisterXactCallback` | `DuckdbXactCallback` | 无（列表追加） | 每个事务事件 |
| `RegisterSubXactCallback` | `DuckdbSubXactCallback` | 无（列表追加） | 每个子事务事件 |
| `TimeZone.assign_hook` | `DuckAssignTimezone` | 内核自带时区校验 | `SET TimeZone` 与 SIGHUP |

前七个槽位的形状是"保存旧值再覆盖"：`prev_planner_hook = planner_hook ? planner_hook : standard_planner`。这个三元表达式是整段代码里最容易被低估的一行——**钩子变量默认是 `NULL`，不是指向标准实现**。写成 `prev_planner_hook = planner_hook` 再无条件调用，就是空指针解引用，而且只在"没有别的扩展先装钩子"的干净环境里崩，测试环境里往往复现不出来。只有 `emit_log_hook` 与 `post_parse_analyze_hook` 两个槽位允许 `prev` 为 `NULL`，所以调用点前面都有 `if (prev_emit_log_hook)` 这样的守卫——因为这两个钩子没有 `standard_*` 函数可退。

### 两个方法的登记表

`DuckdbInitNode()` 填的两份结构体是 C++ 侧与内核之间的第二类契约面。它们都是文件级全局变量（`duckdb_scan_scan_methods` 不是 `static`，因为 `pgduckdb_planner.cpp` 要拿它的地址去填 `CustomScan` 节点）：

| 字段 | 填的值 | 谁读 |
|---|---|---|
| `duckdb_scan_scan_methods.CustomName` | `"DuckDBScan"` | `EXPLAIN` 输出、错误信息 |
| `.CreateCustomScanState` | `Duckdb_CreateCustomScanState` | 执行器实例化扫描状态 |
| `duckdb_scan_exec_methods.BeginCustomScan` | `Duckdb_BeginCustomScan` | 扫描开始 |
| `.ExecCustomScan` | `Duckdb_ExecCustomScan` | 逐行取数据 |
| `.EndCustomScan` | `Duckdb_EndCustomScan` | 扫描结束 |
| `.ReScanCustomScan` | `Duckdb_ReScanCustomScan` | 重扫（游标回退、nestloop 内侧） |
| `.ExplainCustomScan` | `Duckdb_ExplainCustomScan` | `EXPLAIN` 展开计划 |
| `.EstimateDSMCustomScan` 等五个 | `NULL` | 不支持并行、不支持 DSM |

`memset` 清零之后逐字段赋值，与 `BackgroundWorker` 描述体的写法同理：结构体里有内核将来会加的新字段，逐个赋值能保证未定义字段是零而不是栈垃圾。五个并行相关字段显式写 `NULL` 也不是冗余——它是一句"这里我们明确不支持"的声明，比留空更可读。

### 共享内存的两段式

`InitBackgroundWorkersShmem()` 在预加载窗口里做的事，是把两个回调挂到共享内存生命周期的两端：

- **请求段**：`ShmemRequest` 里调 `RequestAddinShmemSpace(sizeof(BackgroundWorkerShmemStruct))`。此刻还在算总尺寸，只是"报个数"。
- **启动段**：`ShmemStartup` 里用 `ShmemInitStruct("DuckdbBackgroundWorker Data", ...)` 真正拿到指针，再用 `ShmemInitHash("ProcBgwStatePerDB", 1, max_worker_processes, ...)` 建一张以数据库 OID 为键的哈希表。`found` 为真表示别的进程已经建好了，直接附着。

新版本内核（19 之后）把这两个回调收进一个 `ShmemCallbacks` 结构体，用 `RegisterShmemCallbacks` 一次登记。源码在这里留了一段注释解释为什么结构体必须是 `static`：**`RegisterShmemCallbacks` 只保存指针，回调是在 `InitBackgroundWorkersShmem` 已经返回之后才被调的**，栈上的结构体那时早就没了。这是 C 回调注册接口的经典陷阱，也是这段代码里唯一一处"看起来多余的 `static` 其实是正确性要求"。

`InitBackgroundWorkersShmem` 末尾还做了一件与共享内存无关的事：用 `DirectFunctionCall1(gen_random_uuid, 0)` 生成一个 UUID，`uuid_out` 转成字符串，`strcpy` 进 `bgw_session_hint`。这个字段后面被用来标记"本次会话提示是否已被复用"，是 MotherDuck 连接复用的判据之一。它必须在这里初始化，因为它是 postmaster 的全局变量，子进程靠 `fork` 继承同一个值。

### GUC 的 boot 值为什么不能 palloc

`InitGUC` 里有两个参数的默认值不是字面量，而是 `MakeDirName("temp")` 与 `MakeDirName("extensions")`，拼出 `$PGDATA/pg_duckdb/temp` 这类路径。这个函数只有四行，但注释写了五行解释为什么它用 `strdup` 而不用 `palloc`：

> 这个结果会被当作 GUC 的 boot value，而 PostgreSQL 不会拷贝 boot value，所以它必须在进程的整个生命周期内有效。这段代码在库被加载时执行，有 `shared_preload_libraries` 时就是在 postmaster 里，而 postmaster 的内存上下文在子进程里是被删掉的。所以不能用 palloc。

翻译成一句可操作的规则：**在预加载窗口里分配的、要活过 `fork` 的内存，不能用 `palloc`**。`palloc` 分配在 `CurrentMemoryContext` 里，而 postmaster 的上下文在子进程启动时会被重置；`strdup` 走 `malloc`，跨 `fork` 有效。这个坑很小，但踩上之后的症状很怪：某些后端里 `duckdb.temporary_directory` 显示成一串乱码，另一些后端里正常。

<figure class="wiki-viz" data-viz="pgduckdb-hook-chain" data-kind="graph-relate" data-title="七个执行期钩子的 prev 指针链：每个 Init 先存旧值再覆盖，prev 可能指向标准实现也可能为 NULL"></figure>

## 怎么实现的

### 第零步：唯一的守卫

函数体第一句就是分流，而且只有这一条分支：

```c
	if (!process_shared_preload_libraries_in_progress) {
		ereport(ERROR, (errmsg("pg_duckdb needs to be loaded via shared_preload_libraries"),
		                errhint("Add pg_duckdb to shared_preload_libraries.")));
	}
```

这个布尔量在整个后端生命周期里只为真几行——`process_shared_preload_libraries()` 置真、调 `load_libraries`、立刻置假。所以它为假等于宣告"这个 `.so` 是被别的路径载入的"，具体有三种：会话里 `CREATE EXTENSION`（语言校验器 `fmgr_c_validator` 触发 `load_external_function`）、会话里 `LOAD 'pg_duckdb'`、以及 `session_preload_libraries` / `local_preload_libraries`。

选择 `ereport(ERROR)` 而不是 `return` 或 `elog(WARNING)`，是本页最重要的一个决定。`return` 会让 `CREATE EXTENSION` 静默成功，得到一个"表在、函数在、查询全走 Postgres"的半残状态；`WARNING` 会被 `client_min_messages` 吃掉。`ERROR` 则保证**第一次有人碰到这个库，问题就变成一次可见的失败**，而且 hint 直接给出修法。代价也真实：任何忘记预加载的部署都会在建扩展这一步彻底卡住，没有任何"先试试看"的余地。

这条守卫还解释了一个容易困惑的现象：如果 `shared_preload_libraries` 里压根没写 pg_duckdb，那没有任何人会去加载这个库，`_PG_init` 不会被调用，这条 `ERROR` 也就不会出现。日志一片干净，恰是因为问题在"没人来碰它"这一层。**静默与报错的分界线不在配没配对，而在有没有人碰过它。**

### 第一步：定义 28 个 duckdb.* 参数

`InitGUC` 是整段代码里最长的一节，28 条定义按用途分成三组。第一组是 pg_duckdb 自己的行为开关，走 `DefineCustomVariable`：`duckdb.force_execution`（`PGC_USERSET` + `GUC_REPORT`，让客户端能看见它被改了）、`duckdb.unsafe_allow_execution_inside_functions`（`PGC_SUSET`，函数内执行 DuckDB 需要超级用户放开）、`duckdb.unsafe_allow_mixed_transactions`、`duckdb.convert_unsupported_numeric_to_double`、`duckdb.log_pg_explain`、`duckdb.threads_for_postgres_scan`（1 到 `MAX_PARALLEL_WORKER_LIMIT`）、`duckdb.max_workers_per_postgres_scan`（0 到同界）、`duckdb.postgres_role`、`duckdb.force_motherduck_views`。

第二组是"作用在 DuckDB 实例上"的参数，走 `DefineCustomDuckDBVariable`：`enable_external_access`、`allow_community_extensions`、`allow_unredacted_secrets`、`allow_unsigned_extensions`、`autoinstall_known_extensions`、`autoload_known_extensions`、`max_memory`、`temporary_directory`、`max_temp_directory_size`、`extension_directory`、`threads`、`default_collation`、`motherduck_session_hint`、`disabled_filesystems`、`allowed_directories`、`azure_transport_option_type`、`custom_user_agent`。

这个包装函数做的事只有一件，但很关键：它给每条 GUC 都挂上 `GucCheckDuckDBNotInitdHook`。这个检查钩子问的是 `DuckDBManager::IsInitialized()`——一旦当前后端已经建好了 DuckDB 实例，再改这些参数就被拒，报错信息提示"重连或者用 `duckdb.recycle_ddb()` 重置实例"。因为 DuckDB 实例在创建时就把这些选项烧进去了，DuckDB 侧没有"运行期改内存上限"这种接口。

第三组是两个别名对：`duckdb.max_memory` 与 `duckdb.memory_limit` 绑同一个 `duckdb_maximum_memory` 变量，`duckdb.threads` 与 `duckdb.worker_threads` 绑同一个 `duckdb_threads`。两条定义各自独立，改任何一条，另一条的 `SHOW` 结果也会跟着变——因为它们共享存储位置。这是参数改名的兼容做法，代价是 GUC 表里多两条记录。

`duckdb.postgres_role` 是这 28 条里唯一的 `PGC_POSTMASTER`，还带 `GUC_SUPERUSER_ONLY`。它必须重启改，因为它决定"哪些角色能进 DuckDB 执行路径"，而这条判断发生在每个后端的每次规划里，靠的是继承下来的全局变量。

### 第二步：抢走内核的 TimeZone 赋值钩子

`InitGUCHooks` 只有一件事，但要绕两道弯。

第一道是找到内核已经定义好的 `TimeZone` 参数本体。`find_option` 在内核里是不导出的静态函数，所以 pg_duckdb 在 16 之前自己写了一份：遍历 `get_guc_variables()` 返回的数组，用 `pg_strcasecmp` 逐条比对名字。16 之后内核导出了这个符号，就不需要自己找了。第二道是按版本取字段——19 之前 `config_string` 是个独立结构体，之后 `config_generic` 内联了 `_string` 成员，取值写法不同。

找到之后做三件事：把原来的 `assign_hook` 存进 `prev_tz_assign_hook`，把自己的 `DuckAssignTimezone` 装上去，然后在自己的实现里先调旧钩子、再推 DuckDB：

```c
static void
DuckAssignTimezone(const char *newval, void *extra) {
	prev_tz_assign_hook(newval, extra);
	auto *tz = pg_get_timezone_name(*((pg_tz **)extra));
	InvokeCPPFunc(DuckAssignTimezone_Cpp, tz);
}
```

三个细节值得单独说。**第一，为什么必须调旧钩子**：`TimeZone` 的原始 `assign_hook` 负责把字符串解析成 `pg_tz *` 并做校验，跳过它就等于放弃时区合法性检查，整个集群的时间函数都会受影响。**第二，为什么用 `extra` 而不是 `newval`**：`newval` 是用户输入的原始字符串（可能是 `'Asia/Shanghai'`，也可能是一个缩写的别名），`extra` 里装的是解析好的 `pg_tz *`，`pg_get_timezone_name` 能把它规范成标准名。DuckDB 那边要的是规范名，不是用户随便写的别名。**第三，为什么在 `_Cpp` 里用 `GetConnectionUnsafe`**：`GetConnection` 要求当前有活动事务好去刷新连接状态，而 GUC 可以在事务之外被改（`SET LOCAL` 回退、SIGHUP 重载都是），所以只能用不检查事务的那个变体。

这一步的深层意义在于：**这是 pg_duckdb 唯一一处修改内核既有参数的行为，而不是新增自己的参数**。它没有定义 `duckdb.timezone`，而是让 `SET TimeZone = 'UTC'` 同时改 Postgres 和 DuckDB。用户不用记两个名字，代价是这段代码强依赖内核 `config_string` 的内部布局，每次大版本升级都要重新核对一遍。

### 第三步：串起七个执行期钩子

`DuckdbInitHooks` 是十二个槽位里最密集的一段，七行"存旧值 + 覆盖"，最后转调 `DuckdbInitUtilityHook()`。写法统一成同一个模式：

```c
	prev_planner_hook = planner_hook ? planner_hook : standard_planner;
	planner_hook = DuckdbPlannerHook;
```

这个模式的正确性依赖两件事：**钩子变量默认是 `NULL`**（所以必须给标准实现兜底），以及**装钩子的顺序决定调用顺序**（后来者在外层）。如果集群里同时装了 pg_duckdb 和另一个也装 `planner_hook` 的扩展，谁后预加载谁就在外层，它调 `prev_planner_hook` 时才轮到先装的那个。这个"洋葱"结构没有中央调度，全靠每个扩展老实保存并调用 `prev`。

七个钩子里，`planner_hook` 是主入口：它先判 `IsExtensionRegistered()`，再看查询里有没有 DuckDB 表或 DuckDB 专属函数（`NeedsDuckdbExecution`），或者 `duckdb.force_execution` 开着且有 FROM 子句（`ShouldTryToUseDuckdbExecution`），命中就调 `DuckdbPlanNode` 造一个 `CustomScan`。三个判断的顺序本身就是语义：**"非 DuckDB 不可"优先于"用户想强制"**，反过来会让 `SELECT current_setting('work_mem')` 这类查询被强行下推并返回错误结果。

`ExecutorStart` 与 `ExecutorFinish` 两个钩子管的是命令号（command id）与自动提交：遇到明显的 DuckDB 写操作（INSERT/UPDATE/DELETE 目标是 DuckDB 表）就在执行前抢占当前命令号，让"单语句事务"在真正写之前就定型，失败得早一点。`ExecutorStart` 里还维护一个 `executor_nest_level` 计数器，用来识别"在函数里执行 DuckDB"的场景。

`ExplainOneQuery` 钩子把 `EXPLAIN` 的三个上下文（是否 `ANALYZE`、输出格式、是否 CTAS）存进全局变量，供后面 `Duckdb_ExplainCustomScan` 拼 DuckDB 自己的执行计划。源码注释解释了为什么不放进 `CustomScan` 节点的 `custom_private`：那是"非平凡改动"，而 `EXPLAIN` 每次执行都会重规划，全局变量在这个窗口里是安全的。

`emit_log_hook` 是七个里最特殊的一个——它不是"拦截查询"，而是"修饰错误"。它做三件事：把日志里的敏感信息（secret、连接串）打码；当错误是 `ERRCODE_UNDEFINED_COLUMN` 且查询串里出现 `read_parquet`/`read_csv`/`delta_scan` 之类的行返回函数时，补一条 hint 告诉用户要用 `r['colname']` 语法；当错误码像"MotherDuck 目录过期"（未定义列/模式/表）时，触发一次活动信号让后台同步重新跑起来。这三件事都只能挂在 `emit_log_hook` 上，因为在别处拿不到 `ErrorData`。

`post_parse_analyze_hook` 做一件很窄的事：如果语句是涉及 secret 的 utility 语句，且 `duckdb.allow_unredacted_secrets` 为假，就把 `query->queryId` 置 0。目的是让 `pg_stat_statements` 跳过它——那个扩展会把 utility 语句的原文存下来，而 `CREATE USER MAPPING ... OPTIONS (key '...')` 的原文里有密钥。**这是一个跨扩展协作的例子：不改 `pg_stat_statements` 一行代码，靠"清空 queryId 让它自己跳过"来达成目的。**

第七个槽位 `ProcessUtility_hook` 单独在 `pgduckdb_ddl.cpp` 里装，所以 `_PG_init` 的第三处调用实际上装了两个槽位。它在最前面有一道特殊短路：`TransactionStmt` 与 `SET TRANSACTION` 直接透传，连 `IsExtensionRegistered` 都不调。原因写得很清楚——`BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY` 这类命令必须是会话里的第一条语句，如果钩子为了初始化元数据缓存先跑一条查询，用户这条 `BEGIN` 就会失败。

### 第四步：注册 DuckDBScan

`DuckdbInitNode` 只做登记，两段 `memset` + 逐字段赋值 + 一次 `RegisterCustomScanMethods`。它在整个链条里的位置很关键：**planner 钩子造出来的 `CustomScan` 节点，其 `methods` 指针指向的必须是已经登记过的结构体**，否则执行器在 `ExecInitCustomScan` 里会报 "unregistered custom scan"。因为两件事都发生在预加载窗口里、都早于任何查询，实际顺序无所谓；但概念上的依赖是硬的：方法先登记，plan 才能引用。

`CustomName` 取 `"DuckDBScan"`，`EXPLAIN` 输出的节点名就是它。`EXPLAIN (FORMAT text)` 里看到的那行 `Custom Scan (DuckDBScan)`，字面量就来自这里。

### 第五步：共享内存

这一段按内核版本分成三条路，是全页条件编译最密集的地方：

- **19 之后**：组一个 `static const ShmemCallbacks`，`request_fn = ShmemRequest`、`init_fn = ShmemInit`，交给 `RegisterShmemCallbacks`。
- **15 到 18**：`shmem_request_hook` 存在，先存旧值再覆盖成 `ShmemRequest`；`shmem_startup_hook` 同样处理。
- **15 之前**：没有 request 钩子，只能在预加载窗口里**直接调用** `ShmemRequest()`——这也解释了为什么这个函数必须从 `_PG_init` 里被调到：在没有 request 钩子的年代，预加载窗口是唯一能申请的时机。

三个分支的共同点是"请求在前、启动在后"，而两段之间隔着整个 `CalculateShmemSize` 与 `CreateSharedMemoryAndSemaphores`。`ShmemStartup` 里那段 `LWLockAcquire(AddinShmemInitLock, LW_EXCLUSIVE)` 是标准做法：多个进程可能同时走到这里（`EXEC_BACKEND` 下每个后端都会跑一遍 startup 钩子），必须用附加共享内存初始化锁串行化，靠 `ShmemInitStruct` 返回的 `found` 判断"我是第一个还是后来者"。

### 第六步：事务与子事务回调

`RegisterDuckdbXactCallback` 有一个幂等守卫 `transaction_handler_configured`，置真之后再来就直接返回。这个守卫的存在有两个原因：一是 `EXEC_BACKEND` 下子进程可能重复跑预加载，二是某些路径会显式再调一次注册。没有守卫的话，同一个回调会被挂两遍，`XACT_EVENT_PRE_COMMIT` 时 DuckDB 事务被提交两次——第二次必然抛错。

登记的 `DuckdbXactCallback` 是一个 extern "C" 的薄壳，内部走 `InvokeCPPFunc(DuckdbXactCallback_Cpp, event)`。这个包装是全局约定，不是这一处的特例：**所有从 C 调进 C++ 的入口都要经过 `InvokeCPPFunc`**，因为它负责把 `duckdb::Exception` 与 `std::exception` 转成 `elog(ERROR)`，同时把 `PG_exception_stack` 复位。C++ 异常穿过 `PG_TRY` 是未定义行为，会留下一个指向已销毁栈帧的 `PG_exception_stack`，之后任何 `elog(ERROR)` 都会在 `PG_CATCH` 里崩。源码在 `cpp_wrapper.hpp` 里用一大段注释解释了这个坑。

回调本体分派事务事件：`XACT_EVENT_PRE_COMMIT` 提交 DuckDB 事务、`ABORT` 回滚、`PREPARE`/`PRE_PREPARE` 直接抛"不支持预备事务"、`COMMIT` 什么都不做（注释解释了为什么不能在 `COMMIT` 事件里提交：那时失败会变成 PANIC，而 DuckDB 的提交已经在 `PRE_COMMIT` 完成）、`default` 分支对未知事件直接抛异常以"硬失败"。子事务回调更简单：`SUBXACT_EVENT_START_SUB` 且当前有活动 DuckDB 事务时，抛 "SAVEPOINT is not supported in DuckDB"。

### 为什么这里没有 pg_upgrade 短路

pg_cron 在 `_PG_init` 第一行判 `IsBinaryUpgrade` 就返回，pg_duckdb 没有这一步。差别来自"预加载阶段写了什么"：

pg_cron 在 `_PG_init` 里注册的是一个**静态后台工作进程**，它会真的被 fork 出来、连库、按分钟执行用户 SQL。升级期间那是一个从旧集群抄来的 `postgresql.conf` 配着一个人造中间态数据库，跑用户任务等于往半成品上写数据。pg_duckdb 在 `_PG_init` 里只登记参数和钩子，一个进程都不 fork，一条用户 SQL 都不执行，唯一的副作用是往 GUC 表里加 28 条定义和申请一块共享内存——两件事在升级期间都无害。

代价是 pg_duckdb 少了一层保护：如果将来有人在 `_PG_init` 里加了"启动时就建 DuckDB 实例"这类动作，升级期间就会出问题，而现在的代码里没有 `IsBinaryUpgrade` 这道提醒。**这是一个"当前安全但缺少护栏"的状态，不是"设计上判定不需要"。**

<figure class="wiki-viz" data-viz="pgduckdb-preload-gate" data-kind="flow-chart" data-title="预加载标志为真与为假两条出口：哪条路上会装完十二个槽位，哪条路上 CREATE EXTENSION 直接回滚"></figure>

## 一次操作里数据怎么变

拿一次冷启动走完：`postgresql.conf` 里 `shared_preload_libraries = 'pg_duckdb'`，集群里已经 `CREATE EXTENSION pg_duckdb`，客户端准备跑第一条 `SELECT * FROM 's3://bucket/x.parquet'`。执行 `pg_ctl start`。

| 步 | 谁在动 | 动作 | 关键状态 |
|---|---|---|---|
| 0 | 起点 | 进程还没起 | 磁盘上有 `pg_duckdb.control`、`.so`、已建好的扩展对象 |
| 1 | postmaster | 读 `postgresql.conf` | `shared_preload_libraries_string = "pg_duckdb"` |
| 2 | postmaster | `process_shared_preload_libraries()` | `_in_progress = true` |
| 3 | postmaster | `dlopen` + magic 校验 + `dlsym` | 库已加载，ABI 块比对通过 |
| 4 | `_PG_init` | 守卫判断 | `_in_progress` 为真，继续 |
| 5 | `InitGUC` | 28 条定义 | GUC 表多 28 项，`duckdb_maximum_memory = 4096`、`duckdb_temp_directory` 指向 `pg_duckdb/temp` |
| 6 | `InitGUCHooks` | 换 `TimeZone.assign_hook` | `prev_tz_assign_hook` 存住内核钩子 |
| 7 | `DuckdbInitHooks` | 七个槽位 + 各自 `prev` | 钩子变量全部指向 `Duckdb*Hook` |
| 8 | `DuckdbInitNode` | 两份方法表 + 注册 | 内核方法表里出现 `"DuckDBScan"` |
| 9 | `InitBackgroundWorkersShmem` | 挂回调 + 生成 UUID | `bgw_session_hint` 有值；`ShmemRequest` 待调 |
| 10 | `RegisterDuckdbXactCallback` | 两次登记 | 事务管理器链表各多一项，`transaction_handler_configured = true` |
| 11 | postmaster | `ShmemRequest` 被回调 | 附加共享内存请求量多了 `sizeof(BackgroundWorkerShmemStruct)` |
| 12 | postmaster | `load_libraries` 返回 | `_in_progress = false`、`_done = true` |
| 13 | postmaster | 算尺寸、`ShmemStartup` 被回调 | `BgwShmemStruct` 就位，`ProcBgwStatePerDB` 哈希表建好 |
| 14 | postmaster | 恢复完成，`PM_RUN` | 可以接受连接 |
| 15 | 后端 | `fork` 完成 | 十二个槽位、28 条 GUC、UUID 全部继承过来 |
| 16 | 后端 | 第一条查询进 `planner_hook` | `IsExtensionRegistered()` 首次读 `pg_extension` 并缓存 |
| 17 | 后端 | `DuckdbPlanNode` | `duckdb_scan_scan_methods` 被引用进 `CustomScan` |
| 18 | 后端 | `ExecutorStart` → `BeginCustomScan` | DuckDB 实例在这一刻才被建出来 |

四点值得留意。

**第一，第 16 步之前，任何一次 `IsExtensionRegistered` 都没有被调用过。** 元数据缓存是惰性的，第一条查询才建。所以"预加载成功"和"扩展可用"是两件事：前者在 postmaster 里完成，后者要等到有会话真的发起查询。

**第二，第 11 步与第 13 步之间隔着整个共享内存尺寸计算。** 请求段报的数字如果和启动段实际要的对不上（`ShmemInitStruct` 要的比 `RequestAddinShmemSpace` 报的多），在 `found` 为假的那次会直接 FATAL。两段代码里的 `sizeof` 是同一个表达式，这是防错的关键——如果启动段改成"按 `max_worker_processes` 动态算"，就必须同步改请求段。

**第三，第 17 步能不能成立，取决于第 8 步有没有跑过。** 方法表是全局变量，"注册"只是把它的地址挂进内核的链表，内核并不拷贝内容。所以第 8 步之后再去改 `duckdb_scan_exec_methods` 的字段，仍然会影响执行——这与 `BackgroundWorker` 描述体"整块拷走后就失效"的语义正好相反。

**第四，第 18 步是唯一会真的创建 DuckDB 实例的地方。** 也就是说，一个"预加载配了、扩展建了、但从来没人查询"的集群里，DuckDB 一个字节的内存都没分配过。这个惰性对运维很友好（起库快、不连 MotherDuck），对排查很不利（"装了但没用"和"装了且坏了"在进程列表里长得一样）。

### 为什么 GUC 定义必须在预加载窗口里

两个理由叠在一起。语义层：`duckdb.postgres_role` 决定"哪些角色能进 DuckDB 执行路径"，而这个判断在每个后端的每次规划里做，靠的是 `fork` 继承下来的全局变量；如果它能在运行期改，各后端手里的值与 GUC 表里的值就会不一致，没有机制去同步。实现层：`PGC_POSTMASTER` 级自定义参数只能在 `process_shared_preload_libraries_in_progress` 为真时创建，否则内核 `elog(FATAL)`——那句 `cannot create PGC_POSTMASTER variables after startup` 是硬编码在 `DefineCustom*Variable` 公共入口里的。

`FATAL` 而不是 `ERROR` 也有理由：触发时扩展可能已经挂了半截钩子，抛 `ERROR` 会留下不一致的半初始化状态（钩子装了、参数没定义），后续查询会用着缺参数的钩子继续跑。让进程死掉是唯一干净的处理。

### 为什么时间戳钩子要改内核参数而不是新增一个

如果 pg_duckdb 定义自己的 `duckdb.timezone`，用户就得同时设两个参数，还得自己保证它们一致——忘了设 DuckDB 侧就会用 UTC 去解析带时区的数据，结果与 Postgres 侧不一致，而且错得很安静（时间差几个小时，不是报错）。抢 `TimeZone` 的赋值钩子把这件事变成"设一次，两边都对"。

代价是这段代码依赖内核内部结构：`config_generic` 的字段布局、`config_string` 在哪个成员里、`find_option` 导不导出、`GucStringAssignHook` 的签名。源码里为此写了三段条件编译（`PG_VERSION_NUM < 160000` 自己实现 `find_option`、`< 190000` 取 `tz->assign_hook`、否则取 `tz_generic->_string.assign_hook`）。**这是全页最脆弱的一处代码，也是"用户体验好"必须付的税。**

## 关键取舍

### 取舍一：非预加载就 `ERROR`，而不是降级成"只装 Postgres 侧"

代价是：忘记配 `shared_preload_libraries` 的部署连 `CREATE EXTENSION` 都过不去，一条 SQL 都没法用。对于"先试着装一下看看"的评估者，这个门槛显得很不友好。

换成"没预加载就只建表建函数、不装钩子"会怎样：`CREATE EXTENSION` 成功，`SELECT duckdb.query(...)` 也能跑（它走普通函数调用，不经过 planner 钩子），但所有"透明下推"的能力全部失效——`SELECT * FROM 'x.parquet'` 会报语法错，`duckdb.force_execution = on` 什么也不做，用户会得到一个"能用但只对一半"的扩展，然后花几个小时怀疑自己的查询写错了。**用一次显式失败换掉一个静默半残，这是整页最值得记住的取舍。**

### 取舍二：抢内核 `TimeZone` 的钩子，而不是新增 `duckdb.timezone`

代价是：这段代码与内核内部数据结构强耦合，每次 PostgreSQL 大版本升级都要重新核对 `config_string` 的布局与 `find_option` 的可见性；同时它让 pg_duckdb 成为"修改了内核参数行为"的扩展，排查时必须记得 `SET TimeZone` 会引发一次 DuckDB 侧的 `SET`。

换成独立参数会怎样：多一个用户必须记住的名字，多一种"两边不一致"的故障模式，而且不一致的后果是静默的错误结果而不是报错。**把一致性做成默认，把耦合留给自己，这笔交易对时区这种"错了很难发现"的语义是划算的。**

### 取舍三：只申请共享内存，不注册静态后台工作进程

代价是：MotherDuck 目录同步的 worker 必须由某个会话在需要时动态注册，所以"没人连库"时不会有 worker 在跑。`StartBackgroundWorkerIfNeeded` 里的判据也很保守——只有 `IsMotherDuckEnabled()` 为真、且当前数据库还没有同名 worker 时才注册。

换成 pg_cron 那样的静态 worker 会怎样：worker 从 postmaster 启动就常驻，同步更及时，但要永久占一个 `max_worker_processes` 名额，而且"预加载阶段就注册"意味着连"这个集群用不用 MotherDuck"都不知道——纯本地用户会白养一个进程。**用一个"按需启动"的 worker 换掉一个"永久常驻"的名额，代价是首次同步会有一次懒启动延迟。**

### 取舍四：`_PG_init` 不做任何 I/O

代价是：`duckdb.temporary_directory` 与 `duckdb.extension_directory` 的默认值只是拼出路径字符串，并不创建目录；真正的目录创建推迟到 DuckDB 实例初始化时。如果那时路径不可写（`$PGDATA` 权限不对），报错发生在第一条查询里，而不是启动时——运维会以为是查询的问题。

换成"预加载时就 `mkdir`"会怎样：启动时就能发现权限问题，但预加载阶段做文件 I/O 是明确不推荐的（postmaster 此时还没完成自己的初始化，任何阻塞或失败都会让整个集群起不来，连日志都不一定能写出来）。**用"错误晚一点暴露"换掉"postmaster 启动期做 I/O"，对一个可选扩展来说是正确的一侧。**

## 边界与常见误解

**误解一：以为配了 `shared_preload_libraries` 就一定加载了。** 配了值不等于读了值。`pg_ctl reload` 只把它标记成"待重启生效"，日志里那句 "parameter cannot be changed without restarting the server" 默认级别下很容易被忽略。判断"到底加载了没有"要看两件事：`SHOW shared_preload_libraries` 里有名字（说明配置被读到），以及随便跑一条 `duckdb.*` 查询或 `SHOW duckdb.force_execution` 不报 "unrecognized configuration parameter"（说明库真的被加载、参数被定义过）。

**误解二：以为 `CREATE EXTENSION` 失败说明配置写错了。** 恰恰相反。那句 "needs to be loaded via shared_preload_libraries" 只在"有人在非预加载路径上碰了这个库"时才会出现。如果配置里压根没写，`CREATE EXTENSION` 也会走同一条 `dlopen` 路径并撞上同一个错误——所以这条错误无法区分"写了但没重启"和"根本没写"。区分办法只有一个：看 `SHOW shared_preload_libraries` 的输出。

**误解三：以为 `LOAD 'pg_duckdb'` 可以替代预加载。** 不能，而且它撞的是同一道守卫。`LOAD` 在会话里执行，`process_shared_preload_libraries_in_progress` 是假，`_PG_init` 直接 `ereport(ERROR)`。更根本的原因是语义不合：共享内存请求与 `shmem_startup` 钩子必须发生在 postmaster 启动阶段，会话里加载的库没有这个机会。`session_preload_libraries` 与 `local_preload_libraries` 同样不行。

**误解四：以为预加载成功就等于 DuckDB 可用。** `_PG_init` 不创建实例、不读 `pg_extension`、不检查数据目录权限。一个"库加载了、扩展没建"的集群里，钩子全部装好，但每次进 `planner_hook` 都会发现 `IsExtensionRegistered()` 为假，然后安静地走 Postgres。**钩子装好与功能可用之间，隔着一个 `CREATE EXTENSION` 和一个惰性实例初始化。**

**误解五：以为这六个初始化函数会被每个后端各调一遍。** 正常 `fork` 模型下，库在 postmaster 里加载过，子进程继承内存映像，`_PG_init` 不会再跑。只有两种进程会重跑：`EXEC_BACKEND`（Windows）下的每个子进程（`launch_backend.c` 主动调一次 `process_shared_preload_libraries`），以及会话里首次 `LOAD`。所以 `_PG_init` 里不能放"每会话都该初始化一次"的东西——`transaction_handler_configured` 这道幂等守卫正是为 `EXEC_BACKEND` 准备的。

**误解六：以为 `emit_log_hook` 的 `prev` 一定存在。** 它可能是 `NULL`，因为内核没有 `standard_emit_log` 这样的兜底函数。所以 `DuckdbEmitLogHook` 里必须写成 `if (prev_emit_log_hook) prev_emit_log_hook(edata);`。同样的情况出现在 `post_parse_analyze_hook` 与 `shmem_startup_hook` 上。**"钩子一定有前一个"是一个常见但错误的假设**，把它们和 `planner_hook` 那种有 `standard_*` 兜底的槽位混为一谈，就会写出空指针崩溃。

**误解七：以为 `duckdb.max_memory` 与 `duckdb.memory_limit` 是两个独立参数。** 它们绑定同一个 `duckdb_maximum_memory` 变量。`SET duckdb.max_memory = '2GB'` 之后 `SHOW duckdb.memory_limit` 也会变成 2GB。同理 `duckdb.threads` 与 `duckdb.worker_threads`。改任意一个都影响另一个，因为它们根本没有各自的存储位置。

**误解八：以为这些参数都能在会话里随时改。** 分三类：`duckdb.postgres_role` 是 `PGC_POSTMASTER`（只能重启改）；带 `GucCheckDuckDBNotInitdHook` 的那一批在 DuckDB 实例建好之后就改不动了，报错提示重连或 `duckdb.recycle_ddb()`；剩下的才是随时可改。**"改不了"与"改了没用"是两种不同的失败**，前者报错，后者静默。

**误解九：以为 `_PG_fini` 会在扩展卸载或后端退出时被调用。** PostgreSQL 内核里没有这个符号的任何引用点，`dlclose` 也不会去 `dlsym` 它。pg_duckdb 整个仓库里连声明都没有。清理逻辑只能挂 `before_shmem_exit` / `on_proc_exit`，而 `InitBackgroundWorkersShmem` 里那块共享内存的正确释放方式是"让 postmaster 随进程退出一起回收"，不是一个 fini 钩子。

**误解十：以为预加载阶段报错会留下"半装好的扩展"。** 不会。预加载窗口里的 `ereport(ERROR)` 发生在 postmaster 启动过程中，此时还没有任何用户事务，也没有可回滚的目录变更。后果是 postmaster 直接起不来（`load_libraries` 的失败会让启动中止），而不是"集群起来了但扩展半残"。**这是预加载阶段与运行期最大的语义差别：这里没有"部分成功"这个状态。**

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/pgduckdb.cpp` | `_PG_init` | 全页主角：一道守卫 + 六次登记 |
| `src/pgduckdb.cpp` | `process_shared_preload_libraries_in_progress` | 区分"预加载"与"会话里加载"的唯一标志 |
| `src/pgduckdb.cpp` | `PG_MODULE_MAGIC_EXT` | 新内核的 ABI 校验块，带 name 与 version |
| `src/pgduckdb_guc.cpp` | `InitGUC` | 28 条 `duckdb.*` 参数定义 |
| `src/pgduckdb_guc.cpp` | `DefineCustomDuckDBVariable` | 给每条作用在实例上的 GUC 挂"实例建好后不可改"检查 |
| `src/pgduckdb_guc.cpp` | `InitGUCHooks` | 抢走内核 `TimeZone` 的 `assign_hook` |
| `src/pgduckdb_guc.cpp` | `DuckAssignTimezone` | 先调旧钩子再把规范时区名推给 DuckDB |
| `src/pgduckdb_guc.cpp` | `MakeDirName` | boot 值用 `strdup` 而非 `palloc`，因为要活过 `fork` |
| `src/pgduckdb_hooks.cpp` | `DuckdbInitHooks` | 七个执行期槽位的统一"存旧值再覆盖" |
| `src/pgduckdb_hooks.cpp` | `prev_planner_hook` | 洋葱结构的核心：`NULL` 时回落 `standard_planner` |
| `src/pgduckdb_hooks.cpp` | `DuckdbPlannerHook` | 主入口：判断是否值得下推 |
| `src/pgduckdb_hooks.cpp` | `DuckdbExecutorStartHook` | 命令号抢占与嵌套层计数 |
| `src/pgduckdb_hooks.cpp` | `DuckdbEmitLogHook` | 唯一会修饰 `ErrorData` 的钩子，`prev` 可为 `NULL` |
| `src/pgduckdb_node.cpp` | `DuckdbInitNode` | 注册 `"DuckDBScan"` 扫描方法 |
| `src/pgduckdb_node.cpp` | `duckdb_scan_scan_methods` | 非 `static`，因为 planner 要拿它的地址 |
| `src/pgduckdb_node.cpp` | `duckdb_scan_exec_methods` | 五个 DSM/并行字段显式写 `NULL` |
| `src/pgduckdb_background_worker.cpp` | `InitBackgroundWorkersShmem` | 三段式版本分叉 + 生成会话提示 UUID |
| `src/pgduckdb_background_worker.cpp` | `ShmemRequest` | 报出附加共享内存尺寸 |
| `src/pgduckdb_background_worker.cpp` | `ShmemStartup` | 建结构体与 `ProcBgwStatePerDB` 哈希表 |
| `src/pgduckdb_background_worker.cpp` | `StartBackgroundWorkerIfNeeded` | 动态注册 worker，与静态注册形成对照 |
| `src/pgduckdb_xact.cpp` | `RegisterDuckdbXactCallback` | 幂等守卫 + 两次登记 |
| `src/pgduckdb_xact.cpp` | `DuckdbXactCallback` | 事务事件分派，`COMMIT` 事件故意留空 |
| `src/pgduckdb_xact.cpp` | `DuckdbSubXactCallback` | 遇到 `SAVEPOINT` 直接抛"不支持" |
| `src/pgduckdb_xact.cpp` | `transaction_handler_configured` | 防止 `EXEC_BACKEND` 下重复注册 |

## 参考

- [pg_duckdb 官方仓库](https://github.com/duckdb/pg_duckdb)：本文所有符号的出处，`src/pgduckdb.cpp` 的 `_PG_init` 与 `src/pgduckdb_guc.cpp` 的 28 条参数定义都在这里。
- [pg_duckdb 官方文档：Getting Started](https://github.com/duckdb/pg_duckdb/blob/main/README.md)：`shared_preload_libraries = 'pg_duckdb'` 的安装要求与 `CREATE EXTENSION` 的顺序，与本文第零步的守卫逐条对得上。
- [PostgreSQL 文档：Client Connection Defaults（含 shared_preload_libraries）](https://www.postgresql.org/docs/current/runtime-config-client.html)：`shared_preload_libraries` 的官方语义与"改后需重启"的说明。
- [PostgreSQL 文档：Writing Custom Scan Providers](https://www.postgresql.org/docs/current/custom-scan.html)：`CustomScanMethods` 与 `CustomExecMethods` 的字段契约，对应本文第四步的两份结构体。
- [PostgreSQL 源码：access/xact.h](https://github.com/postgres/postgres/blob/master/src/include/access/xact.h)：`RegisterXactCallback`/`RegisterSubXactCallback` 的声明与 `XactEvent` 枚举，以及"`PRE_COMMIT` 里提交、`COMMIT` 里只放非关键清理"的注释出处。
- [PostgreSQL 文档：Shared Memory and LWLocks](https://www.postgresql.org/docs/current/xfunc-c.html)：`RequestAddinShmemSpace`、`ShmemInitStruct` 与 `shmem_request_hook`/`shmem_startup_hook` 的调用时序。

## 与主核 / AI 的关系

主核的模块加载是"链接期静态确定 + 运行期开关"，没有"库被载入时执行一次初始化"的钩子。对照这一页，五条工程启示：

1. **"能被加载"和"被正确加载"之间要有一条显式守卫。** `process_shared_preload_libraries_in_progress` 把误用变成会响的错。给 agent 写插件式扩展点时，如果只暴露入口函数而不暴露"你是怎么被加载的"，它写出静默半残初始化的概率极高。
2. **注册与干活必须分开。** `_PG_init` 只登记、零 I/O、零实例创建，因此它能在 postmaster 这种"什么都不能失败"的环境里安全执行。反过来，把所有初始化都塞进入口函数的系统，启动慢且失败面大。
3. **钩子链的每条边都要能处理 `NULL`。** pg_duckdb 的七个槽位里有两个 `prev` 可以为 `NULL`，代码因此分成两种写法。没有中央调度的洋葱结构，正确性完全依赖每个参与者守规矩。
4. **boot 值的内存归属是一个真实约束。** `MakeDirName` 用 `strdup` 的那段注释，值得每个写"跨进程共享配置"的人读一遍——`palloc` 出来的默认值在子进程里是悬垂指针。
5. **惰性初始化的代价是故障发现得晚。** pg_duckdb 把"建 DuckDB 实例""读 `pg_extension`""建目录"全部推后到第一条查询，换来快速启动；代价是权限问题、路径问题、连接问题都在第一条 SQL 里才暴露。这套交换对可选扩展合理，对"必须起来的核心组件"就不合理。
