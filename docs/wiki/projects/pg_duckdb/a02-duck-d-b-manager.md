---
project: pg_duckdb
feature: duck-d-b-manager
title: DuckDBManager 实例初始化与中途失败回滚
page_type: feature
schema_version: 2
refs:
  - path: src/pgduckdb_duckdb.cpp
    symbols: [DuckDBManager::Initialize, DuckDBManager::InitializeDatabase, DuckDBManager::Reset, manager_instance, SET_DUCKDB_OPTION, GetSessionHint]
  - path: include/pgduckdb/pgduckdb_duckdb.hpp
    symbols: [IsInitialized, Get, DuckDBManager, database, connection, secrets_valid, extensions_table_current_seq]
  - path: src/pgduckdb_guc.cpp
    symbols: [GucCheckDuckDBNotInitdHook, MakeDirName, DefineCustomDuckDBVariable]
  - path: src/pgduckdb_fdw.cpp
    symbols: [FindMotherDuckToken, FindMotherDuckDefaultDatabase, FindMotherDuckBackgroundCatalogRefreshInactivityTimeout]
  - path: src/pgduckdb_background_worker.cpp
    symbols: [PossiblyReuseBgwSessionHint, UnclaimBgwSessionHint, bgw_session_hint]
  - path: src/pgduckdb_options.cpp
    symbols: [pgduckdb_recycle_ddb]
---

# DuckDBManager 实例初始化与中途失败回滚

## 先讲个场景

一个已经跑起来的 pg_duckdb 集群，管理员想收紧安全边界：外部访问关掉，只留一个数据目录读本地文件。他在会话里敲了三句：

```
SET duckdb.enable_external_access = false;
SET duckdb.allowed_directories = '/data/warehouse/';
SET duckdb.disabled_filesystems = '';
```

前两句顺利。第三句报错：

```
ERROR:  Cannot set this variable after DuckDB has been initialized. Reconnect to
        Postgres or use `duckdb.recycle_ddb()` to reset the DuckDB instance.
```

他不理解——这明明是同一类参数，前两句为什么能改？答案在这三句之前就已经定了：这个会话在这之前跑过一条 `SELECT * FROM 's3://bucket/x.parquet'`，那条查询在 planner 钩子里惰性建出了一份属于本 backend 的 DuckDB 实例。**实例一旦建出来，配置就被烧进去了**，`duckdb.*` 里那批"作用在实例上"的参数从此只读，只有重连（换一个 backend）或显式 `duckdb.recycle_ddb()` 才能重来一次。

这个报错只说明"实例存在"，还有一件更危险的事它不说：**如果实例是"建了一半"的呢？** 想象构造过程走到一半——内存上限设好了、线程数设好了，但"禁用本地文件系统"这条还没执行——此时抛出错误。如果那份半配置实例被留下来，之后的查询会拿它当正常实例用：它有你设的内存和线程，却没有你设的文件访问限制。这类错误不会报错，只会让你以为限制生效了，而它其实根本没生效。

`DuckDBManager` 这个类存在的全部理由就是这两件事：把"一个 backend 一份 DuckDB 实例"这件事收进一个惰性初始化的单例，并且保证**任何一步失败的实例都不会被第二次拿到**。前者是便利，后者是正确性。

## 一句话职责

`DuckDBManager` 是 pg_duckdb 在每个 Postgres backend 进程里持有的那份 DuckDB 实例的唯一拥有者：它用 `manager_instance.database != nullptr` 这一个指针值同时充当"建过没建过"和"能不用能用"两个答案，用 `Get()` 做惰性构造，用 `Initialize()` 的 `try`/`catch` 把构造过程包成"要么完整成功、要么整体作废"的原子动作，用 `Reset()` 先销毁 `connection` 再 `delete database` 并把 `MotherDuck` 的会话提示还回共享内存。

## 机制是什么

### 它解决什么

三个硬约束，每一个都要求"实例的构造必须是全有或全无"：

1. **DuckDB 的配置只能在建库时给，建完就冻结。** `duckdb::DBConfig` 是 `duckdb::DuckDB` 构造函数的入参，`maximum_memory`、`threads`、`allow_unsigned_extensions` 这类选项在实例构造的那一刻被读进 `DatabaseInstance` 里，之后没有任何公共接口能改。所以"分几次慢慢配"这条路在 DuckDB 侧根本不存在——只能一次配完，配不完就必须整体丢掉重来。
2. **有些配置是安全边界，缺一条就漏。** `enable_external_access=false` 与 `allowed_directories` 这一对，加上 `disabled_filesystems`，共同构成"这个 backend 能碰哪些文件"的边界。它们在构造序列的**末尾**执行（因为前面的扩展安装和加载需要文件系统访问），恰恰是最容易被中途失败漏掉的那一段。一个缺了 `enable_external_access=false` 的半配置实例，等于把安全开关忘了扳。
3. **半配置实例会锁死补救手段。** `duckdb.*` 里那批作用在实例上的参数，其 check 钩子 `GucCheckDuckDBNotInitdHook` 问的是 `IsInitialized()`。一旦 `database` 不为空，用户就再也改不了这些参数，只能 `duckdb.recycle_ddb()` 或重连。也就是说：**留下半配置实例不仅让当前状态错，还让用户失去修正它的能力**。

### 它不解决什么

五条边界，每一条都对应一类真实的误判：

- **不做跨进程共享。** `manager_instance` 是 `src/pgduckdb_duckdb.cpp` 里的一个文件级静态对象，`fork` 之后每个 backend 各有一份。十个并发会话就是十份 DuckDB 实例、十套线程池、十份内存上限。这不是缺陷，是设计：DuckDB 的连接不是线程安全的跨进程资源，而 Postgres 的多进程模型要求每个 backend 自持状态。
- **不做重试。** `Initialize()` 失败后只是把实例删掉再抛出，不会自己重试第二次。下一次谁调 `Get()`，谁就触发一次全新的构造。所以"失败一次之后立刻重试能不能成"取决于失败原因：配置错就一直失败，瞬时的目录权限问题可能第二次就好了。
- **不管 `connection` 之外的连接。** `CreateConnection()` 会另建一条临时连接（后台工作进程、secret 校验用），那条连接不归 `manager_instance.connection` 管，`Reset()` 也不会去动它。它的生命周期由调用方自己的 `unique_ptr` 负责。
- **不撤销已注册的退出回调。** `InitializeDatabase()` 里那个 `before_shmem_exit(DuckdbBeforeShmemExit, 0)` 用函数内静态布尔量保证只注册一次，注册发生在建库之前。`Reset()` 不会、也无法撤销它——`SetExiting()` 是幂等的，留着无害。
- **不清空全部字段。** `Reset()` 只清 `connection` 与 `database` 两个指针，再还回会话提示。`default_dbname`、`secrets_valid`、`extensions_table_current_seq` 三个字段保持原值。`default_dbname` 会在下次构造时被覆盖，另外两个不会——这一点的后果在边界一节展开。

### 上下游是谁

- **上游**：所有需要 DuckDB 执行的路径都收敛到 `GetConnection()` 或 `GetConnectionUnsafe()`，这两个函数第一步都是 `Get()`；`Get()` 是唯一调用私有 `Initialize()` 的地方。planner 钩子、`DuckdbScan` 的 `BeginCustomScan`、DDL 转发、事务回调、`duckdb.query()` 系列函数全部走这条路。
- **下游**：`InitializeDatabase()` 直接操作 DuckDB 的 `DBConfig`、`DuckDB`、`Connection`、`StorageExtension`、`OptimizerExtension`、`ExtensionManager`、`DatabaseManager` 七类对象；它同时反向读 Postgres 的四类状态——`application_name` 与 `TimeZone` 两个 GUC、`duckdb.extensions` 这张扩展登记表、`duckdb` FDW 的 server 与 user mapping 选项。
- **邻居**：`GucCheckDuckDBNotInitdHook` 是这条链的反向开关（实例存在就不许改参数）；`RequireDuckdbExecution()` 是入口的角色闸门；`RefreshConnectionState()` 是每次取连接时的增量同步器，负责把 `disabled_filesystems`、Azure 传输选项、新增扩展、失效的 secret 补上。

<figure class="wiki-viz" data-viz="pgduckdb-manager-init-steps" data-kind="step-machine" data-title="Initialize 的六步推进：哪一步失败时 database 还是空指针，哪一步之后已经非空"></figure>

## 数据结构长什么样

### 单例对象与它的五个字段

`DuckDBManager` 的实例只有一份，声明为 `private` 构造函数 + 删除拷贝构造与拷贝赋值，加一个 `static DuckDBManager manager_instance`。这个对象的全部状态就是五个字段：

| 字段 | 类型 | 初值 | 谁写 | 谁读 |
|---|---|---|---|---|
| `extensions_table_current_seq` | `int64_t` | `0` | `RefreshConnectionState` 在重新 `LOAD` 扩展后更新 | `IsExtensionsSeqLessThan` 判断要不要重新加载扩展 |
| `database` | `duckdb::DuckDB *` | `nullptr` | `InitializeDatabase` 里 `new`，`Reset` 里 `delete` | `IsInitialized()`、`GetDatabase()`、`CreateConnection` |
| `connection` | `duckdb::unique_ptr<duckdb::Connection>` | 空 | `InitializeDatabase` 里 `make_uniq`，`Reset` 里置空 | `GetConnection`、`GetConnectionUnsafe` |
| `default_dbname` | `std::string` | `"<!UNSET!>"` | `InitializeDatabase` 里从 `DatabaseManager::GetDefaultDatabase` 取 | `GetDefaultDBName`（DDL 拼 SQL 用） |
| `secrets_valid` | `bool` | `false` | 构造函数置假、`RefreshConnectionState` 置真、`InvalidateDuckDBSecrets` 置假 | `RefreshConnectionState` 决定要不要重建 secret |

`default_dbname` 的初值刻意写成一个不可能与真实库名冲突的串 `"<!UNSET!>"`。这不是装饰：如果有代码路径在初始化完成前读它，拿到的会是一个明显错误的标记，而不是空串——空串会被当成"库名就是空的"继续往下拼 SQL，错误会在很远的地方才炸。

### 为什么 `database` 是裸指针

头文件里对这个字段有一段 `FIXME` 注释，读它是理解整个类设计取向的最短路径。大意是：**想用 `unique_ptr`，但现在不行**——MotherDuck 扩展会让 `duckdb::DuckDB` 的析构函数在进程退出时触发一次 ABORT，而 Postgres 会因此崩掉。不跑析构也没有实质坏处，反正进程马上要死；甚至少跑一次析构还更快一点。但注释也承认这只是权宜：跑析构是发现 bug 的好办法（注释里点了 issue 编号）。

这段话解释了本页看到的每一处不对称：

- `connection` 是 `unique_ptr`（它的析构是安全的），`database` 是裸指针（它的析构在进程退出时不安全）。
- `Reset()` 里 `connection = nullptr` 走的是正常析构，而 `delete manager_instance.database` 是显式调用——**这是全仓唯一一处会真正析构 `duckdb::DuckDB` 的地方**，因为它发生在 backend 还活着的时候，不是进程退出路径。
- 进程退出时（backend 正常结束、`on_proc_exit` 全部跑完），`database` 指向的那块内存不会被释放。操作系统会收走，`Reset()` 不会。

**"什么时候可以析构"和"能不能析构"是两个问题**：`unique_ptr` 只回答第二个。这段 `FIXME` 说的是第一个问题在这个类里无解——同一个析构函数，在 `recycle_ddb()` 里是安全的，在 `exit()` 里是致命的。

### 三组配置的三条顺序依赖

`InitializeDatabase()` 是一段长直线代码，中间有三次"顺序不能换"的约束。它们不是风格问题，换一下就会坏：

| 顺序约束 | 前一步 | 后一步 | 换了的后果 |
|---|---|---|---|
| 存储扩展先注册 | `StorageExtension::Register(dbconfig, "pgduckdb", PostgresStorageExtension)` | `ATTACH DATABASE 'pgduckdb' (TYPE pgduckdb)` | `ATTACH` 找不到名为 `pgduckdb` 的存储类型，直接报错，整个初始化失败 |
| SecretManager 先热身 | `SELECT count(*) FROM duckdb_secrets()` | 后面才 `SET disabled_filesystems` | 非超级用户场景下本地文件系统已被禁用，SecretManager 首次初始化时读不到本地密钥文件 |
| 白名单先于总闸 | `SET allowed_directories=[...]` | `SET enable_external_access=false` | DuckDB 明确拒绝在外部访问关闭后修改 `allowed_directories`，报错 |

源码在第三处留了一段两行的注释把理由写全：扩展的安装与加载需要文件系统访问，所以 `allowed_directories` 与 `enable_external_access` 只能放在 `LoadExtensions` 之后；而 `allowed_directories` 又必须在 `enable_external_access` 之前。两条约束夹出一个唯一位置——函数的最末尾。

第二条约束更隐蔽，注释只有一句："Force initialize the SecretManager while LocalFileSystem is still permitted."。它解释了一条看起来毫无意义的 `SELECT count(*)` 为什么要塞在 `ATTACH` 之后、扩展加载之前：`RefreshConnectionState` 里那条 `SET disabled_filesystems` 是**在每次取连接时**才执行的，而它一旦执行，非超级用户就再也拿不到本地文件系统。所以 SecretManager 必须在那个时刻到来之前完成一次初始化——否则第一次真正要用 secret 的查询会撞上"我已经没有文件系统权限了"。

<figure class="wiki-viz" data-viz="pgduckdb-manager-config-diff" data-kind="state-diff" data-title="初始化前后 DBConfig 上的关键选项：哪些来自 GUC、哪些被硬编码、哪些只在特定条件下才设"></figure>

## 怎么实现的

### 第一步：把构造包成原子动作

`Initialize()` 是整个类里最短的函数，也是全页最重要的一段：

```cpp
void
DuckDBManager::Initialize() {
	try {
		InitializeDatabase();
	} catch (...) {
		Reset();
		throw;
	}
}
```

三个字符级别上的决定，每一个都值得单独说。

**第一，`catch (...)` 而不是 `catch (duckdb::Exception &)`。** 构造过程里可能抛出的异常至少有四类：`duckdb::Exception`（DuckDB 侧的解析、执行、目录错误）、`std::filesystem::filesystem_error`（`create_directories` 失败）、`std::runtime_error`（`ThreadSignalBlockGuard` 的 `pthread_sigmask` 失败）、以及 `PostgresFunctionGuard` 把 Postgres 错误转成的 C++ 异常。用具体类型捕获会漏掉至少三类，而漏掉的后果正是本页开头描述的那种"半配置实例被留下"。`catch (...)` 是唯一不需要预先枚举失败类型的写法。

**第二，`Reset()` 在 `throw;` 之前。** 顺序不能反：如果先 `throw` 再 `Reset`，`Reset` 就永远执行不到（`throw` 之后函数就结束了）。这也是 `catch` 块里唯一要做的事——它不记日志、不做降级、不返回错误码，只是把现场打扫干净，然后把原始异常原样往上抛。**"回滚"在这里的语义是"删除"，不是"撤销"**：没有任何一步被逆序执行，整个实例直接被丢掉，下次从头建。

**第三，`throw;` 而不是 `throw ex;`。** 裸 `throw;` 重抛原始异常对象，保留其动态类型与全部字段（DuckDB 的 `Exception` 里带着错误类型、SQLSTATE、位置信息，`pg::ThrowAsDuckdbException` 生成的异常还带着 Postgres 的 detail 与 hint）。写成 `throw ex;` 会按静态类型切片，异常信息在跨越 `catch (...)` 之后会退化成一个 `std::exception`，最终 `InvokeCPPFunc` 拼出来的错误消息就只剩下半句。

函数上方那段注释把这段代码的存在理由写得比任何解释都清楚：

> Creates the DuckDB instance of the backend. If that fails halfway, e.g. because a statement that configures the instance fails or is cancelled, the instance is destroyed again. Later queries of the session would otherwise use it as it is, without the settings that were not applied yet, such as the ones that restrict file access.

注意注释里点出的两种触发方式："a statement that configures the instance fails **or is cancelled**"。用户按 `Ctrl-C` 取消一条正在初始化的查询，构造过程会在某个 `DuckDBQueryOrThrow` 里被打断——这也是一条失败路径，也要走 `Reset`。

### 第二步：`catch (...)` 接不住 Postgres 的 longjmp

这是本页最容易读错的一处，必须讲透。

Postgres 的错误机制是 `elog(ERROR)` → `errfinish` → `siglongjmp` 到最近的 `PG_exception_stack`。**`longjmp` 不是 C++ 异常，`catch (...)` 抓不住它**。如果 `InitializeDatabase()` 里某处直接调用一个会 `elog(ERROR)` 的 Postgres 函数，栈会直接从那个点跳回外层某个 `PG_TRY`，`Initialize()` 的 `catch` 块一行都不会执行，`Reset()` 也就不会跑——半配置实例原封不动留在 `manager_instance.database` 里。

那这段代码为什么在实测中管用？因为构造过程里**所有**碰 Postgres 的调用都被包过一层：

```cpp
const char *application_name = pg::GetConfigOption("application_name", true);
```

`pg::GetConfigOption` 的实现是 `return PostgresFunctionGuard(::GetConfigOption, name, missing_ok, restrict_privileged);`，而 `PostgresFunctionGuard` 展开到 `__PostgresFunctionGuard__`：它自己 `sigsetjmp` 一个局部 `PG_exception_stack`，在 `PG_TRY` 语义下调用目标函数，捕获到 Postgres 错误后用 `CopyErrorData()` + `FlushErrorState()` 把 `ErrorData` 取出来，再 `pg::ThrowAsDuckdbException` 抛成一个 C++ 异常。

于是链条变成：Postgres 报错 → `PostgresFunctionGuard` 内部 `longjmp`（在它自己的 `sigsetjmp` 范围内）→ 转成 C++ 异常抛出 → 穿过 `InitializeDatabase` 的栈 → 被 `Initialize()` 的 `catch (...)` 接住 → `Reset()` → `throw;` → 最终被最外层的 `InvokeCPPFunc` 接住 → 变成一条 Postgres `elog(ERROR)`。

**关键结论：`Initialize()` 的回滚能力不是 `catch (...)` 自带的，而是"构造过程中所有 Postgres 调用都被 Guard 包过"这个全局约定换来的。** 谁在 `InitializeDatabase()` 里加一行裸的 `elog(ERROR)` 或裸调一个会报错的 Postgres 函数，回滚就在那一行失效。这是一个不成文但必须遵守的约束，也是这一节标题里"接不住"三个字的实际含义。

同样地，`ThreadSignalBlockGuard` 的析构函数里那段 `pthread_sigmask(SIG_SETMASK, ...)` 失败时会 `throw std::runtime_error`。析构函数在 C++11 之后隐式 `noexcept`，所以那条 `throw` 实际会走到 `std::terminate` 而不是 `catch (...)`。这不是 bug，是一道"程序状态已经不可信"的兜底——恢复信号掩码失败意味着这个 backend 的信号语义已经乱了，让进程死掉比带着错乱状态继续跑更安全。

### 第三步：`database` 变真的那一刻

`InitializeDatabase()` 里那句 `database = new duckdb::DuckDB(connection_string, &config);` 是全页的分水岭：

```cpp
database = new duckdb::DuckDB(connection_string, &config);
```

因为 `Initialize()` 是通过 `manager_instance.Initialize()` 调的，这里的 `database` 就是 `manager_instance.database`。而 `IsInitialized()` 的实现是：

```cpp
static inline bool
IsInitialized() {
	return manager_instance.database != nullptr;
}
```

**所以 `new` 成功的那一微秒，`IsInitialized()` 就变成真了——而后面还有二十多步没跑。** 这中间存在一个真实窗口：实例已存在、`GucCheckDuckDBNotInitdHook` 已经开始拒绝改参数、但 `enable_external_access` 还没关、`pgduckdb` 存储扩展还没注册、`ATTACH` 还没跑、secret 还没热身。

这个窗口不会被外界观察到，原因只有一条：`Initialize()` 的 `catch` 会把 `database` 重新删回 `nullptr`。**`IsInitialized()` 的语义依赖这个 `catch` 的存在**——去掉 `Reset()`，`IsInitialized()` 就会从"实例可用"退化成"有人试过建实例"，而所有依赖它的判断（GUC 检查钩子、`DuckdbBeforeShmemExit` 的注册条件、`InvalidateDuckDBSecretsIfInitialized`、`ddb::DidWrites`）都会跟着错。

顺带说明为什么判据选 `database` 而不是 `connection`：`connection` 是 `unique_ptr`，它的赋值发生在 `make_uniq<duckdb::Connection>` 那一行，比 `database` 晚二十来步。如果用 `connection != nullptr` 当判据，`new` 之后到建连接之前的失败就会留下一个"看起来没初始化、实际已有一个半成品 `database`"的状态——下次 `Get()` 会再 `new` 一个，旧的泄漏且无人负责。**选哪个字段当判据，等于选哪个字段的生命周期必须与"初始化成功"严格对齐**；这里选的是更早、更底层、`Reset` 一定会删的那个。

### 第四步：信号封锁与目录预建

`new` 之前还有三件事，都不起眼，都影响失败面。

第一件是 `before_shmem_exit(DuckdbBeforeShmemExit, 0)` 的注册，用函数内 `static bool` 保证一次。回调体只有一行 `MainThreadDispatcher::SetExiting()`。注释解释了为什么必须挂 `before_shmem_exit` 而不是 `on_proc_exit`：回调按注册的**逆序**执行，所以它跑在 `ShutdownPostgres` 中止事务之前——这正是需要的时机。DuckDB 的工作线程如果卡在"等主线程帮忙跑一段 Postgres 代码"，主线程此时要退出了，那个等待必须被明确放弃；`SetExiting()` 把 `DispatcherState.exiting` 置真，`QueryIsAborting` 下一次检查时就会让排队中的工作全部以 `InterruptException` 失败，而不是永远挂着。

第二件是 `pgduckdb::ThreadSignalBlockGuard guard;`。构造函数 `sigfillset` 出一个全信号集，`pthread_sigmask(SIG_BLOCK, ...)` 把当前线程（也就是 Postgres 主线程）的所有信号挡在门外，同时把旧掩码存进 `_saved_set`；析构函数恢复。目的是注释里那句话："ensure signal is handled by the Postgres main thread only"——DuckDB 在建实例时会拉起线程池，如果此时来一个 `SIGINT` 恰好被某个 DuckDB 线程接走，Postgres 的中断处理链条就断了（信号处理器只该在主线程上跑，而 `PG_exception_stack` 也是主线程的栈）。这个 guard 的生存期覆盖整个 `InitializeDatabase()` 函数体，异常路径上也会先析构它再回到 `catch`——**这是 C++ RAII 与 Postgres 错误模型之间少见的、配合得刚刚好的一处**。

第三件是两行 `std::filesystem::create_directories`，分别建 `duckdb_temp_directory` 与 `duckdb_extension_directory`。这两个值来自 `MakeDirName("temp")` 与 `MakeDirName("extensions")`，默认展开成 `$PGDATA/pg_duckdb/temp` 与 `$PGDATA/pg_duckdb/extensions`。这里用 C++ 标准库而不是 Postgres 的 `mkdir`，是因为 `create_directories` 会递归创建父目录且幂等——`$PGDATA/pg_duckdb` 这一层可能还不存在。失败时抛 `std::filesystem::filesystem_error`，被 `catch (...)` 接住，`Reset()` 此时几乎是空操作（`database` 还是 `nullptr`，`UnclaimBgwSessionHint` 也没认领过东西）。**这是最便宜的一种失败**：什么都没建，什么都没删。

### 第五步：DBConfig 的填充顺序

`duckdb::DBConfig config;` 之后是四段填充，顺序本身携带信息。

第一段是两条硬编码：`custom_user_agent` 拼成 `"pg_duckdb, <duckdb_custom_user_agent>, <application_name>"`（后两段非空才拼），`default_null_order` 固定为 `"postgres"`。后者没有对应 GUC，因为它是 pg_duckdb 的存在理由之一——Postgres 的 `NULL` 默认排在最大值之后，DuckDB 默认排在最前，不统一的话 `ORDER BY` 的结果会与 Postgres 侧不一致，而且错得很难发现。

第二段是七个 `SET_DUCKDB_OPTION(...)` 宏调用：`allow_unsigned_extensions`、`allow_community_extensions`、`allow_unredacted_secrets`、`autoinstall_known_extensions`、`autoload_known_extensions`、`temp_directory`、`extension_directory`。宏体是 `config.SetOptionByName(#name, duckdb::Value(duckdb_##name))` 加一条 `elog(DEBUG2)`，用字符串化把 GUC 变量名与 DuckDB 选项名绑定成同一个字面量——**改 GUC 变量名时宏会自动跟着改，这是它比手写两次字符串更值钱的地方**。`SetOptionByName` 是运行期按名字查选项，拼错名字不会编译失败，只会初始化失败；宏把拼错的可能性压到了"变量名本身写错"这一种。

第三段是三个带条件的数值型选项。`maximum_memory` 只在 `> 0` 时设，且要手工把 MB 数转成 `"4096MiB"` 这样的字符串再交给 `DBConfig::ParseMemoryLimit`——注释说明了为什么要这么绕：GUC 的 `GUC_UNIT_MB` 实际单位是 MiB（见内核 `guc.c` 的单位换算表），而 DuckDB 的内存解析器认的是 `MiB` 后缀，直接传数字会被当成字节。`max_temp_directory_size` 只在非空串时设。`threads` 只在 `> -1` 时设——默认值就是 `-1`，含义是"不设，用 DuckDB 自己的默认（等于 CPU 核数）"。

第四段是 `connection_string`，也是唯一一段会读 Postgres 目录的地方，下一节单独讲。

<figure class="wiki-viz" data-viz="pgduckdb-manager-connect-string" data-kind="flow-chart" data-title="连接串拼装：IsMotherDuckEnabled 为真才拼 md: 前缀，token 与 session_hint 只在这一条分支上生效"></figure>

### 第六步：连接串与远端分支

`connection_string` 的默认值是空串，空串交给 `duckdb::DuckDB` 构造函数意味着"建一个内存库"。只有当 `pgduckdb::IsMotherDuckEnabled()` 为真时才改写成 `md:` 开头的串。

`IsMotherDuckEnabled()` 的实现是查两张 Postgres 系统表的结果：`cache.motherduck_foreign_server_oid != InvalidOid && cache.motherduck_user_mapping_oid != InvalidOid`——也就是说，**当前用户必须同时存在一个 `srvtype='motherduck'` 的 FDW server 和一个指向它的 user mapping**，两者缺一不算启用。这个判据刻意做得很严：只建了 server 没建 mapping（或者 mapping 建在别人身上）都不算，避免"半配好"的 MotherDuck 把查询引到远端去。

拼接过程值得逐段看：

- 先 `setenv("motherduck_disable_web_login", "1", 1)`。注释解释了原因：web login 收到的 token 不跨 backend 共享，每个 backend 都会弹一次浏览器窗口。共享 token 在实现上不简单，所以干脆关掉。
- `oss << "md:"`，然后 `AppendEscapedUri(oss, default_database)`。`default_database` 来自 `FindMotherDuckDefaultDatabase()`，读的是 server 的 `default_database` 选项；它可能是 `nullptr`，而 `AppendEscapedUri` 的第一行就是 `if (str == nullptr) return;`——**空指针被静默跳过，不是错误**。
- `oss << "?"` 是无条件拼的。于是连接串至少长成 `md:?`，后面才有 `session_hint`。这个多余的 `?` 在 DuckDB 的 URI 解析里是无害的，但它说明这段代码是"先摆好分隔符再按需追加"，而不是"先判断要不要追加再决定加不加分隔符"。
- `session_hint` 来自 `GetSessionHint()`：先看 GUC `duckdb.motherduck_session_hint`，非空就直接用；否则调 `PossiblyReuseBgwSessionHint()`。后者是"读缩放"场景的关键——它尝试从共享内存里认领后台工作进程的那一个 `bgw_session_hint`，认领成功就把 `state->bgw_session_hint_is_reused` 置真，然后把本 backend 的 `reused_bgw_session_hint` 置真，并顺手 `before_shmem_exit(UnclaimBgwSessionHint, 0)` 登记归还。这样"本次会话与后台 worker 共用同一个 DuckDB 实例"，而不是让 worker 独占一个。
- `token` 来自 `FindMotherDuckToken()`，逻辑按 `pgduckdb::is_background_worker` 分叉：后台 worker 取 server owner 的 user mapping，普通 backend 取当前用户的。取到且不等于字面量 `"::FROM_ENV::"` 时 `setenv("motherduck_token", token, 1)`——那个特殊值表示"用环境变量里的"，此时不覆盖。

两处 `setenv` 都是**进程级副作用**，而且都在 `Reset()` 里没有对应的"还原"。这意味着 `duckdb.recycle_ddb()` 之后如果改成连本地库，`motherduck_token` 仍在环境里；但因为连接串不再有 `md:` 前缀，这个残留不会被用到。**这类"只增不减的副作用"在单 backend 短生命周期里是可接受的，代价是不可重入。**

### 第七步：建库、注册、记账

`new duckdb::DuckDB(connection_string, &config)` 之后是三个注册动作，顺序有讲究：

`RegisterCACertificateFileSystem(*database->instance)` 给实例的文件系统注册一个 `LocalFileSystem` 的子类，用来在 httpfs 查找 CA 证书包时提供后端进程内的路径映射。它必须在任何网络请求发生之前完成——也就是必须在扩展加载之前。

`StorageExtension::Register(dbconfig, "pgduckdb", make_shared_ptr<PostgresStorageExtension>())` 把 `pgduckdb` 这个名字注册成一种存储类型。这是后面 `ATTACH DATABASE 'pgduckdb' (TYPE pgduckdb)` 能成立的前提：**`ATTACH` 的 `TYPE` 参数查的就是这张注册表**。没有它，`ATTACH` 会报"unknown storage type"，而这发生在 `new` 之后，必须靠 `Reset()` 回滚。

`OptimizerExtension::Register(dbconfig, UnsupportedTypeOptimizer::GetOptimizerExtension())` 注册一个跑在所有其他优化器之后的扩展，负责把 Postgres 不支持的 DuckDB 类型在计划里先处理掉。

然后是一段被大括号圈起来的"记账"：

```cpp
auto extension_active_load = extension_manager.BeginLoad(duckdb::ExtensionLoadOptions("pgduckdb"));
duckdb::ExtensionInstallInfo extension_install_info;
extension_active_load->FinishLoad(extension_install_info);
```

目的是让 `duckdb_extensions()` 的输出里出现 `pg_duckdb` 自己——用户查这个表时应该能看到扩展是装着的。**大括号不是风格，是正确性要求**：注释写明 `active_load` 持有扩展的锁直到自身析构，而 `duckdb_extensions()` 会先拿 client context 的锁再去拿那把锁。两把锁的顺序必须与 `duckdb_extensions()` 一致，否则就是死锁。所以 `active_load` 必须在跑任何查询之前销毁——大括号给出了这个销毁点。

### 第八步：建连接与五条 SQL

`connection = duckdb::make_uniq<duckdb::Connection>(*database);` 之后，取 `auto &context = *connection->context;`，接着依次执行六项动作——第一项不是 SQL，是取库名；后五项都是 SQL：

| 序号 | 语句 | 为什么必须在这一步 |
|---|---|---|
| 1 | `default_dbname = DatabaseManager::GetDefaultDatabase(context).GetIdentifierName()` | 后面所有 DDL 拼 SQL 都要用它当库名前缀，必须先定下来 |
| 2 | `SET TimeZone = <PG 的 TimeZone>` | 两库时区必须一致，否则带时区的转换会静默差几小时 |
| 3 | `SET default_collation = <duckdb_default_collation>` | 排序规则不一致会让 `ORDER BY` 与索引行为分叉 |
| 4 | `ATTACH DATABASE 'pgduckdb' (TYPE pgduckdb)` | 挂上 Postgres 目录，让 DuckDB 能看到 Postgres 表；依赖第七步的存储扩展注册 |
| 5 | `ATTACH DATABASE ':memory:' AS pg_temp` | 临时对象的落脚点，避免污染主库 |
| 6 | `SELECT count(*) FROM duckdb_secrets()` | 强制初始化 SecretManager，趁本地文件系统还被允许 |

后五项全部通过 `DuckDBQueryOrThrow(context, ...)` 执行。这个函数不长但很关键：它先用 `duckdb::Parser` 单独解析一遍语句，解析失败时用 `duckdb::ErrorData` 补上错误位置信息再抛；解析成功才逐条 `ExecuteStatement`。**先解析、再执行**这个两段式让"SQL 拼错了"和"SQL 执行错了"能给出不同的错误位置，而 `SET TimeZone = '...'` 这类语句的拼装错误恰恰是最常见的失败源——时区名里带引号、排序规则名带大小写，都要靠 `KeywordHelper::WriteQuotedAndEscaped` 转义。

`ExecuteStatement` 里还藏着与"中途失败"直接相关的一段：

```cpp
} catch (...) {
	StopStatement(context, dispatch_scope, res);
	throw;
}
```

`StopStatement` 会先把 dispatch scope 标记失败、停止接收工作，再 `InterruptIfOpen` 中断还开着的 DuckDB 结果，最后 `res.reset()`。注释解释了为什么顺序是这样："Destroying an unfinished result waits for the DuckDB tasks of the query, which must not wait for this thread then"——销毁一个未完成的结果会等 DuckDB 的任务跑完，而那些任务可能正等主线程帮忙跑一段 Postgres 代码。不先标记失败就是死锁。**初始化阶段的每条 `SET` 语句都会走这条路径，所以"中途失败"里最常见的那种（某条配置语句报错）本身也带着一层小型的资源清理。**

### 第九步：扩展加载与最后的收口

`if (duckdb_autoinstall_known_extensions) InstallExtensions(context);` 然后无条件 `LoadExtensions(context);`。两者都读同一张 Postgres 表：`ReadDuckdbExtensions()` 打开 `duckdb.extensions`，用 `GetActiveSnapshot()` 做系统表扫描，把每行的 `name`、`autoload`、`repository` 取出来。安装阶段对每一行都发 `INSTALL '<name>' FROM <repository>`（`repository` 是 `core` / `community` 这类已知值时直接拼，否则当 URL 转义后拼）；加载阶段只对 `autoload` 为真的行发 `LOAD '<name>'`。

这段代码的位置说明了一件事：**初始化 DuckDB 实例不只是 DuckDB 内部的事，它要读 Postgres 的目录**。所以这个函数必须在一个有活动快照、有事务上下文的环境里被调用——而 `Get()` 的调用点全部在 planner/executor/DDL 这类"已经在事务里"的路径上，这个前提由调用方保证，不由 `Initialize()` 自己检查。

最后两段是安全边界的收口。

`allowed_directories` 的处理有一处注释很长的防御：按逗号 `Split` 之后逐项 `Trim`，**空项一律丢弃**。注释解释了理由——DuckDB 会把空路径 canonicalize 成 backend 的当前工作目录，而那就是 Postgres 的数据目录。所以配置里一个多余的逗号（`/data/,` 或 `,s3://b/`）会静默把整个 `$PGDATA` 加进白名单。这个过滤只做一件小事，防的却是一个权限逃逸。

`if (!duckdb_enable_external_access) SET enable_external_access=false;` 是整条序列的最后一句。它没有 `else` 分支：默认值是 `true`，为真时什么都不做，而不是显式 `SET ... = true`。这不是偷懒——`DBConfig` 的默认值本来就是允许外部访问，多一条 `SET` 只会多一个可能失败的点。

### 第十步：`Reset()` 的三行与顺序

`Reset()` 只有四行有效代码：

```cpp
manager_instance.connection = nullptr;
delete manager_instance.database;
manager_instance.database = nullptr;
UnclaimBgwSessionHint();
```

第一行与第二行的顺序是硬约束：`duckdb::Connection` 内部持有对 `DatabaseInstance` 的引用，先 `delete database` 会让 `connection` 的析构踩到已释放内存。`connection = nullptr` 让 `unique_ptr` 走正常析构路径，把连接、它的 `ClientContext`、上下文里的结果与预备语句全部释放，然后才轮到 `database`。

第三行把指针置空，`IsInitialized()` 从此为假。**这一行是"回滚"真正生效的时刻**——前两行只是释放资源，第三行才是让下一次 `Get()` 重新构造的开关。顺序也不能换：如果先置空再 `delete`，中间那段时间 `IsInitialized()` 为假但内存还没释放，任何在 `delete` 里触发的回调（例如 DuckDB 析构时可能调的 Postgres 日志函数）都会看到一个自相矛盾的状态。

第四行 `UnclaimBgwSessionHint()` 与前两行完全无关，它是"归还"而不是"释放"。函数体第一句是 `if (!reused_bgw_session_hint) return;`，所以没认领过时是空操作；认领过则拿 `BgwShmemStruct->lock` 自旋锁，`FindState()` 找到本库的状态，把 `bgw_session_hint_is_reused` 置回假，再清本地标志。**为什么 `Reset()` 要管这个**：数据库实例没了，那条"与后台 worker 共用会话"的关系也就不成立了；不还回去的话，共享内存里的标记会一直是"已被占用"，直到 backend 退出时那个 `before_shmem_exit(UnclaimBgwSessionHint, 0)` 才兜底。`Reset()` 提前还，是为了让同一个 backend 里的 `recycle_ddb()` 之后能重新走一次认领。

`Reset()` 写成 `static` 而不是普通成员函数，并且函数体里显式写 `manager_instance.` 而不是 `this->`，这两点合起来是一个提示：**它会在"没有有效对象上下文"的地方被调用**。比如 `pgduckdb_metadata_cache.cpp` 在发现扩展已被卸载时会直接 `DuckDBManager::Reset()`，那里并没有一个 `DuckDBManager` 的引用可以调。

<figure class="wiki-viz" data-viz="pgduckdb-manager-attach-order" data-kind="sequence-diagram" data-title="建库到挂载四步的往返顺序：存储扩展注册必须在 ATTACH 之前，SecretManager 热身必须在禁用文件系统之前"></figure>

## 一次操作里数据怎么变

拿一次冷会话里的第一条查询走完。会话刚 `fork` 出来，`manager_instance` 五个字段全是构造函数给的初值（`database=nullptr`、`connection` 空、`default_dbname="<!UNSET!>"`、`secrets_valid=false`、`extensions_table_current_seq=0`），客户端发 `SELECT count(*) FROM 's3://bucket/x.parquet'`。

| 步 | 谁在动 | 动作 | 关键状态 |
|---|---|---|---|
| 0 | 起点 | 会话刚建 | `database == nullptr`，`IsInitialized()` 为假 |
| 1 | `DuckdbPlannerHook` | 进 `DuckdbPlannerHook_Cpp`（被 `InvokeCPPFunc` 包着） | C++ 异常可被转成 `elog(ERROR)` |
| 2 | `DuckdbPlanNode` | 判断需要 DuckDB 执行 | 决定建实例 |
| 3 | `GetConnection()` | 先 `RequireDuckdbExecution()` 查角色 | 无权限则在此报错，不建实例 |
| 4 | `Get()` | 见 `database` 为空，调 `Initialize()` | 进入 `try` |
| 5 | `InitializeDatabase` | 注册 `before_shmem_exit` + 建两个目录 | 目录已存在或刚建好 |
| 6 | 同上 | `DBConfig` 填完 7 个宏选项 + 3 个数值选项 | 配置对象就绪，实例还没有 |
| 7 | 同上 | `IsMotherDuckEnabled()` 为假，`connection_string` 仍是空串 | 将建内存库，不碰网络 |
| 8 | 同上 | `new duckdb::DuckDB(connection_string, &config)` | **`database` 非空，`IsInitialized()` 此刻为真** |
| 9 | 同上 | 注册 CA 文件系统、`pgduckdb` 存储扩展、优化器扩展 | 三个注册表就位 |
| 10 | 同上 | `BeginLoad`/`FinishLoad` 后大括号结束 | 扩展锁已释放 |
| 11 | 同上 | `make_uniq<Connection>` | `connection` 非空 |
| 12 | 同上 | `default_dbname` 从 `DatabaseManager` 取到真名 | 覆盖掉 `"<!UNSET!>"` |
| 13 | 同上 | `SET TimeZone` / `SET default_collation` | DuckDB 侧时区与排序对齐 |
| 14 | 同上 | `ATTACH 'pgduckdb' (TYPE pgduckdb)` | Postgres 目录以 DuckDB 库的形式出现 |
| 15 | 同上 | `ATTACH ':memory:' AS pg_temp` | 临时库就位 |
| 16 | 同上 | `SELECT count(*) FROM duckdb_secrets()` | SecretManager 已初始化 |
| 17 | 同上 | 读 `duckdb.extensions`，按需 `INSTALL`/`LOAD` | 扩展就位 |
| 18 | 同上 | `SET allowed_directories`（若配了） | 白名单先于总闸 |
| 19 | 同上 | `SET enable_external_access=false`（若配了） | 安全边界收口 |
| 20 | `ThreadSignalBlockGuard` | 析构，恢复信号掩码 | 主线程重新可收信号 |
| 21 | `Initialize()` | `try` 正常结束，不回滚 | `database` 保持非空 |
| 22 | `GetConnection` | `RefreshConnectionState(context)` | `disabled_filesystems` 首次下发、secret 首次加载、`secrets_valid` 置真 |
| 23 | `DuckdbScanState` | 拿到连接，准备执行 | 实例可用 |

四点值得留意。

**第一，第 8 步到第 19 步之间，`IsInitialized()` 已经是真而实例还没配完。** 这个窗口在本表里横跨十一步。它安全的原因只有一个：第 21 步之前的任何一步失败，都会走 `catch` → `Reset()`，把 `database` 删回 `nullptr`。所以"`IsInitialized()` 有意义"这件事，是 `Initialize()` 的 `catch` 赋予的，不是 `IsInitialized()` 自己保证的。

**第二，第 18 步与第 19 步的先后不能换。** 这两步是本表里唯一"顺序错了会直接报错"的一对——DuckDB 拒绝在外部访问关闭后改 `allowed_directories`。第 17 步与它们的关系同理：扩展安装需要文件系统访问，所以必须在第 19 步之前。

**第三，第 22 步是配置的"第二遍"。** `disabled_filesystems` 不在 `InitializeDatabase()` 里设，而在 `RefreshConnectionState()` 里设——每次 `GetConnection()` 都会跑一遍。原因是它依赖当前用户的权限（`pg::AllowRawFileAccess()`），而一个 backend 里的连接可能被不同角色先后使用。这也解释了第 16 步为什么必须放在初始化里：等到第 22 步第一次下发 `disabled_filesystems`，非超级用户的本地文件系统就没了，SecretManager 那时才初始化的机会已经错过。

**第四，失败路径与成功路径的分叉点在第 8 步。** 第 8 步之前失败，`Reset()` 只置空两个已经是空指针的字段、调一次立即返回的 `UnclaimBgwSessionHint()`——代价接近零。第 8 步之后失败，`Reset()` 要真的 `delete` 一个已经建好的 `duckdb::DuckDB`，销毁它的线程池、缓冲池、目录对象。所以"哪一步失败"决定了回滚有多贵，但不决定回滚是否发生。

### 失败一次之后再成功一次

把上面那张表改成失败版本：假设第 14 步 `ATTACH DATABASE 'pgduckdb' (TYPE pgduckdb)` 报错（比如 `pg_extension` 里没有 pg_duckdb，`PostgresStorageExtension` 在挂载时找不到对应目录）。

| 步 | 发生了什么 | `database` | `connection` | `secrets_valid` |
|---|---|---|---|---|
| a | `DuckDBQueryOrThrow` 抛 `duckdb::Exception` | 非空 | 非空 | false |
| b | 异常穿过 `InitializeDatabase`，`ThreadSignalBlockGuard` 析构恢复信号 | 非空 | 非空 | false |
| c | `Initialize()` 的 `catch (...)` 命中 | 非空 | 非空 | false |
| d | `Reset()` 第一行：`connection = nullptr` | 非空 | 空 | false |
| e | `Reset()` 第二行：`delete database` | 悬垂 | 空 | false |
| f | `Reset()` 第三行：`database = nullptr` | **nullptr** | 空 | false |
| g | `Reset()` 第四行：`UnclaimBgwSessionHint()` 立即返回 | nullptr | 空 | false |
| h | `throw;` 重抛原始异常，被 `InvokeCPPFunc` 转成 `elog(ERROR)` | nullptr | 空 | false |
| i | 该条查询向客户端报错 | nullptr | 空 | false |
| j | 会话里下一条查询再来，`Get()` 重新走完整流程 | 重新建 | 重新建 | false |

这张表要读出的信息有三条。

**失败之后状态是干净的，不是"部分可用"。** `IsInitialized()` 回到假、`connection` 空、`secrets_valid` 仍是假——三个字段的取值与"这个 backend 从来没建过实例"完全一致。用户下一条查询不会踩到任何残留。

**用户看到的错误是原始错误，不是"初始化失败"。** 第 h 步重抛的是 `ATTACH` 那句报错本身，`InvokeCPPFunc` 把它转成 `elog(ERROR)` 时前缀是 `(PGDuckDB/DuckdbPlannerHook_Cpp)` 加上原始消息。源码没有在 `catch` 里加任何"failed to initialize DuckDB manager"的包装——**它刻意让真正的失败原因直接浮出来**。包装一层会好看，但会把"是哪个 `SET` 语句错了"这个最有用的信息埋掉。

**失败可以被重试，但重试的是整个流程。** 第 j 步不是"从第 14 步继续"，而是从第 5 步重新开始：`before_shmem_exit` 已注册过（静态标志挡住重复），两个目录再 `create_directories` 一次（幂等），`DBConfig` 从头填一遍，`new` 一个全新的实例。这是"删除式回滚"的必然结果——它没有记录进度，也就没有断点续传。

### `secrets_valid` 为什么不在 `Reset()` 里清

这是本页唯一一处需要读者自己推的地方，源码没有注释。

`secrets_valid` 只有三个写入点：构造函数置 `false`、`RefreshConnectionState` 里加载完 secret 之后置 `true`、`InvalidateDuckDBSecrets()` 置 `false`。`Reset()` 不碰它。

后果是：如果一个 backend 里实例已经建好并跑过一次 `GetConnection()`（于是 `secrets_valid == true`），然后用户执行 `duckdb.recycle_ddb()`，`Reset()` 会把实例删掉但 `secrets_valid` 仍是 `true`。下一次 `GetConnection()` 建出新实例后调 `RefreshConnectionState`，`if (!secrets_valid)` 不成立，于是**跳过 `DropSecrets` + `LoadSecrets`**，新实例里一条 secret 都没有。

这条路径要成立需要三个条件同时满足：本 backend 之前成功加载过 secret、之后执行了 `recycle_ddb()`、期间没有发生任何让 `InvalidateDuckDBSecrets()` 被调用的目录变化。`InvalidateDuckDBSecrets()` 挂在 `USERMAPPINGOID` 与 `FOREIGNSERVEROID` 两个 syscache 回调上，所以**任何对 FDW server 或 user mapping 的 DDL 都会把它打回 `false`**，从而掩盖这个缺口。换句话说：改过凭据配置的人不会撞上，直接 `recycle` 的人会。

这也是为什么本页把它写成"边界"而不是"bug 猜想"——源码里能确认的事实是"`Reset()` 不清这个字段"和"`RefreshConnectionState` 用这个字段当跳过条件"，两者的组合后果是可推的；至于是否有意为之，注释里没有答案。

## 关键取舍

### 取舍一：`Reset()` 是删除而不是回滚

代价是：任何一次构造失败都要从头重来，没有"从上一步继续"的可能。如果失败发生在第 19 步（`SET enable_external_access=false`），前十八步建好的 `DBConfig`、注册的存储扩展、挂上的两个库全部白做。对一个含 `INSTALL`（可能需要下载扩展）的初始化流程来说，这个代价不小——重试一次可能又要下载一遍。

换成"记下进度、下次从断点续跑"会怎样：需要一个状态机记住"存储扩展注册过了""`ATTACH` 跑过了""secret 热身过了"，并且每一项都要能被重新进入时判定。这本身就是一整套额外状态，而它要解决的是一个**极少发生**的场景（配置错误导致的构造失败，改完配置才会好）。用一套常驻状态机换掉一个罕见路径上的重试开销，不划算。

**"回滚"这个词在这里的准确含义是"作废"**：不是把已做的事一件件撤销，而是把整个对象丢掉。这么做的额外好处是它顺带保证了"失败后的状态 == 从未尝试过的状态"这个强不变式——断点续跑永远给不出这个保证。

### 取舍二：`catch (...)` 全捕获，而不是分类处理

代价是：`catch (...)` 拿不到异常对象，只能 `throw;` 原样重抛。所以这段代码无法对不同类型的失败做不同处理（比如"目录不可写就换个目录"），也无法在回滚时记一条带异常类型的日志。

换成 `catch (duckdb::Exception &ex) { ... } catch (std::exception &ex) { ... }` 会怎样：必须预先枚举所有可能抛出的类型。构造过程里至少有四类（DuckDB 异常、`filesystem_error`、`runtime_error`、`PostgresFunctionGuard` 转出的异常），而其中"`PostgresFunctionGuard` 转出的异常"到底是什么类型取决于 `pg::ThrowAsDuckdbException` 的实现——这种跨层依赖不该由一个 `catch` 来承担。漏掉一类的后果是那一类失败不回滚，而**漏掉的这一类恰好是最可能发生的**（配置错误、权限错误都从 Postgres 侧来）。

`catch (...)` 换掉的是"分类处理能力"，得到的是"不遗漏"。对一个只做一件事（`Reset` + `throw`）的 `catch` 块来说，分类能力本来也用不上。

### 取舍三：用 `database` 指针当"已初始化"的唯一判据

代价是：`new` 成功到函数末尾之间有一个"名义已初始化、实际未配好"的窗口，这个窗口的正确性完全依赖 `catch` 的存在。任何绕过 `Initialize()` 直接写 `manager_instance.database` 的代码都会破坏它——虽然当前没有任何这样的代码，但这是一种"靠约定维持"的不变式，编译器不管。

换成"加一个 `bool initialized` 标志，在函数末尾置真"会怎样：判据与"构造成功"严格对齐，窗口消失。但会引入第二个真相来源：`Reset()` 要同时清两个字段，任何一处漏清就出现"标志说没初始化、指针却非空"或反过来的矛盾状态。而且 `IsInitialized()` 现在是内联在头文件里的单行函数，加一个字段会让它变成两字段合取，每个调用点都多一次读。

**这笔交易的核心是"单一真相来源优先于语义精确"**：指针既是所有权又是状态，虽然语义上有窗口，但不可能出现两个字段互相矛盾。窗口本身由 `catch` 兜住，代价被限制在一个函数里；而双字段的矛盾状态会扩散到所有读写点。

### 取舍四：`database` 用裸指针，进程退出时不析构

代价是：backend 正常退出时 `duckdb::DuckDB` 的析构函数不跑，它持有的内存、线程、文件句柄全部交给操作系统回收。更实际的代价是注释自己承认的那条——**不跑析构就少了一次发现 bug 的机会**（注释里点了 issue 编号，说明确实有 bug 是靠析构路径暴露的）。

换成 `unique_ptr` 会怎样：`Reset()` 里一行 `database.reset()` 就够了，`Reset()` 也能简化成"两个 `.reset()`"。但 MotherDuck 扩展会让 `duckdb::DuckDB` 的析构在进程退出时触发 ABORT，而 Postgres 会把这个 ABORT 当成崩溃——**一个扩展的析构 bug 会让整个 Postgres backend 在退出时崩掉，日志里还会留下一条看起来像 pg_duckdb 崩溃的记录**。

所以这不是"懒得改"，是"改了会崩"。注释把这条权衡写得很直白：不跑析构没有实质坏处（进程马上死），甚至更快；但应该修，因为析构是好工具。**这是一个明确记为技术债的取舍，而不是一个被忽略的细节。**

## 边界与常见误解

**误解一：以为 `Reset()` 是析构函数。** 它是个普通静态函数，`DuckDBManager` 甚至没有显式析构函数（默认的那个什么都不做）。`Reset()` 的语义是"把这个 backend 的实例作废，下次按需重建"，可以调任意多次；析构函数的语义是"对象生命周期结束"，一辈子一次。混淆这两者会得出错误结论，比如以为 `Reset()` 之后 `IsInitialized()` 一定为假——其实只要再跑一条需要 DuckDB 的查询，它立刻又变成真。

**误解二：以为 `catch (...)` 能接住 Postgres 的 `elog(ERROR)`。** 接不住。`elog(ERROR)` 走 `siglongjmp`，不是 C++ 异常，栈会直接跳到外层 `PG_TRY`，`catch` 块一行都不执行。这段代码之所以管用，是因为 `InitializeDatabase()` 里所有碰 Postgres 的调用都被 `PostgresFunctionGuard` 包过——它把 Postgres 错误在自己的 `sigsetjmp` 范围内接住，转成 C++ 异常再抛。**所以 `Initialize()` 的回滚能力是一个全局约定换来的，不是 `catch (...)` 语法自带的。** 在 `InitializeDatabase()` 里加一行裸 `elog(ERROR)`，回滚就在那一行失效。

**误解三：以为 `IsInitialized()` 为真等于实例可用。** 它的实现就是 `manager_instance.database != nullptr`，而 `database` 在 `new` 成功时就被赋值，后面还有二十来步。中间那个窗口里 `IsInitialized()` 为真而实例缺配置。窗口不可观测的唯一原因是 `Initialize()` 的 `catch` 会把指针删回空——**判据的语义由回滚逻辑赋予，两者是一体的**。

**误解四：以为每个会话第一次查询都会建一次实例，或者每次查询都建一次。** 都不对。`manager_instance` 是进程级静态对象，一个 backend 一份，同一 backend 内所有查询共用。`fork` 之后父子进程各有一份内存映像，所以是"每个 backend 一份"，不是"每个会话一份"（一个连接可以经历多次会话切换），也不是"每次查询一份"。

**误解五：以为 `duckdb.recycle_ddb()` 什么场景都能用。** 它前面有两道闸：`RequireDuckdbExecution()`（要求当前用户有 `duckdb.postgres_role` 的权限）和 `pg::PreventInTransactionBlock("duckdb.recycle_ddb()")`（不许在事务块里跑）。后者的理由写在源码注释里：DuckDB 事务可能已经开始了，重建数据库会破坏事务生命周期的假设。所以在 `BEGIN` 之后想靠它救场是行不通的。

**误解六：以为 `Reset()` 会把 `duckdb.*` 参数恢复成默认值。** 不会。GUC 的值存在 backend 的全局变量里，`Reset()` 完全不碰它们。它改的只是"这些参数还让不让改"——`GucCheckDuckDBNotInitdHook` 的判据变成假之后，`SET duckdb.max_memory` 又能成功了。所以 `recycle_ddb()` 的正确用法是"先 `recycle`，再 `SET`"，而不是"`recycle` 完参数就对了"。

**误解七：以为构造失败会留下"能用的那部分"。** 不会。`ATTACH` 失败后 `database` 被删回空指针，下次 `Get()` 从建目录重新开始，不是从 `ATTACH` 继续。这一点和很多"部分初始化"的系统相反：那些系统失败后留下一个半可用对象，让调用方自己判断哪些能力可用；这里的选择是"要么全有，要么从零再来"。

**误解八：以为初始化过程不碰 Postgres。** 它读 `application_name`、`TimeZone`、`duckdb_default_collation` 三个 GUC（前两个走 `PostgresFunctionGuard`），读 `duckdb.extensions` 表（`ReadDuckdbExtensions` 用 `GetActiveSnapshot()` 做系统表扫描），MotherDuck 场景下还要读 `pg_foreign_server` 与 `pg_user_mapping` 两张表里的选项。所以它必须在一个有活动快照、有事务上下文的环境里跑——这个前提由调用方（planner/executor/DDL）保证，`Initialize()` 自己不检查，也没法检查。

**误解九：以为 `ATTACH DATABASE 'pgduckdb' (TYPE pgduckdb)` 可以放在存储扩展注册之前。** 不行。`ATTACH` 的 `TYPE` 参数查的就是 `StorageExtension::Register` 填的那张表，未注册时直接报 `unknown storage type`。而这条 `ATTACH` 的位置又被另两条约束夹着：必须在 `new` 之后（要先有实例）、必须在 `LoadExtensions` 之前（扩展加载依赖 Postgres 目录已经挂上）。三个约束交叉出一个唯一位置。

**误解十：以为 `SELECT count(*) FROM duckdb_secrets()` 是多余的探测。** 它的作用是强制初始化 SecretManager，趁 `LocalFileSystem` 还没被 `disabled_filesystems` 禁掉。时机只有一次：`RefreshConnectionState()` 在第一次 `GetConnection()` 时就会下发 `disabled_filesystems`，而非超级用户的这个限制是终身的（DuckDB 不允许在建连接之后取消）。所以这条 `SELECT` 若被挪到 `RefreshConnectionState` 之后，非超级用户第一次真正要用 secret 时会撞上"没有文件系统权限"。

**误解十一：以为连接串只在 MotherDuck 启用且配得完整时才拼。** `IsMotherDuckEnabled()` 要求 FDW server 与 user mapping 同时存在，但连接串里跳过的部分不会报错：`FindMotherDuckDefaultDatabase()` 返回 `nullptr` 时 `AppendEscapedUri` 静默返回，`FindMotherDuckToken()` 返回空时整段 `setenv` 被跳过。于是可能出现 `md:?session_hint=...` 这种没有库名的连接串，也可能出现有库名没 token 的连接串。**这两个"部分缺失"都不会在初始化阶段报错，错误会推迟到第一次真正访问远端时。**

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/pgduckdb_duckdb.cpp` | `DuckDBManager::manager_instance` | 进程级唯一实例，`fork` 后每个 backend 各一份 |
| `src/pgduckdb_duckdb.cpp` | `DuckDBManager::Initialize` | `try` / `catch (...)` / `Reset()` / `throw`，全页的原子性来源 |
| `src/pgduckdb_duckdb.cpp` | `DuckDBManager::InitializeDatabase` | 建目录、填 `DBConfig`、拼连接串、`new` 实例、注册扩展、取库名 + 五条 SQL |
| `src/pgduckdb_duckdb.cpp` | `DuckDBManager::Reset` | 先释放连接再删实例再置空，最后还回会话提示 |
| `src/pgduckdb_duckdb.cpp` | `SET_DUCKDB_OPTION` | 字符串化宏，把 GUC 变量名与 DuckDB 选项名绑成同一字面量 |
| `src/pgduckdb_duckdb.cpp` | `GetSessionHint` | GUC 优先，否则尝试认领后台 worker 的会话提示 |
| `src/pgduckdb_duckdb.cpp` | `DuckdbBeforeShmemExit` | 退出时置 `exiting`，让等待主线程的 DuckDB 任务放弃 |
| `src/pgduckdb_duckdb.cpp` | `DuckDBManager::RefreshConnectionState` | 每次取连接时的增量同步：文件系统、Azure 选项、扩展、secret |
| `include/pgduckdb/pgduckdb_duckdb.hpp` | `IsInitialized` | `database != nullptr`，唯一判据 |
| `include/pgduckdb/pgduckdb_duckdb.hpp` | `Get` | 唯一的惰性构造入口 |
| `include/pgduckdb/pgduckdb_duckdb.hpp` | `database` | 裸指针，注释解释为何不能换成 `unique_ptr` |
| `include/pgduckdb/pgduckdb_duckdb.hpp` | `secrets_valid` | `Reset` 不清它，构成上文那条边界 |
| `src/pgduckdb_guc.cpp` | `GucCheckDuckDBNotInitdHook` | 实例存在后拒绝改参数，把回滚从卫生问题升级成正确性问题 |
| `src/pgduckdb_guc.cpp` | `MakeDirName` | 拼出 `$PGDATA/pg_duckdb/temp` 与 `/extensions` 两个默认目录 |
| `src/pgduckdb_fdw.cpp` | `FindMotherDuckToken` | 按是否后台 worker 分叉取 token |
| `src/pgduckdb_fdw.cpp` | `FindMotherDuckDefaultDatabase` | 可能返回 `nullptr`，连接串因此少一段 |
| `src/pgduckdb_background_worker.cpp` | `PossiblyReuseBgwSessionHint` | 从共享内存认领 worker 的会话提示 |
| `src/pgduckdb_background_worker.cpp` | `UnclaimBgwSessionHint` | `Reset` 时归还，未认领则立即返回 |
| `src/pgduckdb_options.cpp` | `pgduckdb_recycle_ddb` | 权限闸门 + 事务块禁令 + `Reset()` |

## 参考

- [pg_duckdb 官方仓库](https://github.com/duckdb/pg_duckdb)：本文所有符号的出处，`src/pgduckdb_duckdb.cpp` 的 `DuckDBManager` 实现与 `include/pgduckdb/pgduckdb_duckdb.hpp` 的字段声明都在这里。
- [pg_duckdb 官方文档：DuckDB 设置项](https://github.com/duckdb/pg_duckdb/blob/main/docs/settings.md)：`duckdb.max_memory`、`duckdb.threads`、`duckdb.enable_external_access` 这批"建实例后不可改"的参数清单，与 `GucCheckDuckDBNotInitdHook` 判据逐条对应。
- [DuckDB 文档：Configuration](https://duckdb.org/docs/configuration/overview)：`DBConfig` 的选项语义与"只能在实例构造时设置"的边界，对应本文第五步。
- [DuckDB 文档：Storage Extensions](https://duckdb.org/docs/extensions/storage)：`StorageExtension::Register` 与 `ATTACH ... (TYPE ...)` 的契约，对应本文第七步与第九步的顺序依赖。
- [PostgreSQL 文档：Server Programming Interface（错误处理与 PG_TRY）](https://www.postgresql.org/docs/current/spi-examples.html)：`PG_TRY`/`PG_CATCH` 与 `longjmp` 的语义，是本文"`catch (...)` 接不住 `elog(ERROR)`"那节的依据。
- [cppreference：std::filesystem::create_directories](https://en.cppreference.com/w/cpp/filesystem/create_directories)：`create_directories` 的幂等语义与 `filesystem_error` 抛出条件，对应第三步的目录预建。

## 与主核 / AI 的关系

主核（`engine/db/`）的初始化是"进程启动时一次完成、失败就退出"，没有 pg_duckdb 这种"在事务里惰性构造、失败要回滚"的形态。对照这一页，五条工程启示：

1. **"已初始化"的判据要选一个生命周期与成功严格对齐的字段。** pg_duckdb 选 `database` 指针，并且用 `catch` 把 `new` 之后的窗口兜住。选错字段（比如选 `connection`）会让窗口里的失败留下无人负责的资源。判据不是文档问题，是所有权问题。
2. **`catch (...)` 的能力边界必须写清楚。** 它接不住 `longjmp`。任何"把 C 库的错误模型与 C++ 异常混在一起"的系统，都要显式说明"错误在哪个边界上被转换"，否则回滚会在某个不经意的调用点上静默失效。
3. **RAII 与 C 的 `setjmp` 混用需要显式约定。** `ThreadSignalBlockGuard` 能正常工作，是因为它只在 C++ 异常路径上析构；如果 `InitializeDatabase` 中途被 `longjmp` 打出去，这个 guard 的析构就不会跑，信号掩码会永久留在封锁状态。pg_duckdb 用"所有 Postgres 调用都过 Guard"这条约定间接保证了这一点。
4. **回滚选"作废"而不是"撤销"，换来强不变式。** "失败后的状态 == 从未尝试过的状态"这条不变式，断点续跑式回滚永远给不出。对可选组件来说，这个不变式比省下的一次重试更值钱。
5. **顺序依赖要当接口写。** 本文有三处硬顺序（存储扩展先于 `ATTACH`、SecretManager 先于禁文件系统、白名单先于总闸），每一处都只在注释里说明。这类约束应该像类型一样被显式表达，否则下一次重构很容易在无声中把它们调换。
