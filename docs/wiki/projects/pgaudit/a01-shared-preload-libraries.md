---
project: pgaudit
feature: shared-preload-libraries
title: shared_preload_libraries 装载门禁：不预加载就不给审计
page_type: feature
schema_version: 2
refs:
  - path: pgaudit.c
    symbols: [_PG_init, process_shared_preload_libraries_in_progress, inited, DefineCustomStringVariable, next_ExecutorStart_hook]
  - path: pgaudit.conf
    symbols: [shared_preload_libraries]
  - path: pgaudit.control
    symbols: [default_version, module_pathname, relocatable]
  - path: pgaudit--19.0.sql
    symbols: [pgaudit_ddl_command_end, MODULE_PATHNAME, CREATE EVENT TRIGGER]
  - path: t/010_check_stack.pl
    symbols: [shared_preload_libraries]
  - path: Makefile
    symbols: [REGRESS_OPTS, PGAUDIT_VERSION]
---

# shared_preload_libraries 装载门禁：不预加载就不给审计

## 先讲个场景

你接手一台已经在跑的 PostgreSQL，合规部门要求"所有对账表的读写都要留下审计痕迹"。你翻到 pgaudit，README 第一段就说它按 class 分类记录 DML、DDL、函数调用，还带全限定对象名。看起来是装个扩展、改两个 GUC 的事。

于是你照最顺手的路径来：把编译好的 `.so` 拷进 `$libdir`，`CREATE EXTENSION pgaudit`，然后 `SET pgaudit.log = 'all'`。前两条都成功了，`\dx` 里能看到 pgaudit；第三条却报了一个你没见过的错——`pgaudit must be loaded via shared_preload_libraries`。

这时候人的第一反应通常是"那我 `LOAD 'pgaudit'` 一下不就行了"。`LOAD` 也失败，报的是一模一样的错。再试 `ALTER SYSTEM SET pgaudit.log = 'all'` 然后重启，重启之后**数据库起不来了**——日志里是同一句话，但这次它是 FATAL，postmaster 直接退出。

三件事连起来看才明白：**pgaudit 根本没打算支持"运行期加载"这条路**。它在 `_PG_init` 的第一行就检查"我是不是正在被 `shared_preload_libraries` 装载"，如果不是，立刻报错退出。所以 `CREATE EXTENSION` 能成功（那只是往系统表里写两条函数定义和两个事件触发器），`LOAD` 不能成功（那是运行期加载），而写进 `shared_preload_libraries` 却拼错了库名时，错的是 postmaster 启动本身。

这一页要讲的就是这道门禁：`shared_preload_libraries` 在 PostgreSQL 里到底发生在什么时刻、pgaudit 凭什么能判断出自己处在那一刻、判断失败时 `ereport(ERROR)` 为什么在 postmaster 里会升级成致命错误，以及为什么这个看起来"很麻烦"的限制其实是审计扩展唯一诚实的选择。

## 一句话职责

`_PG_init` 用 `process_shared_preload_libraries_in_progress` 这个布尔标志判定自己是否处在 postmaster 预加载窗口内：不是就 `ereport(ERROR)` 拒绝启动；是就定义十一个自定义 GUC、把五个 hook 指针接进既有链、把 `inited` 置真——**门禁在一切副作用之前，失败路径上不留半装的审计链**。

## 机制是什么

### 它解决什么

三个具体的工程问题，每一个都对应一类真实故障：

1. **hook 必须在内核开始处理语句之前就位**。pgaudit 的全部能力来自替换 `ExecutorStart_hook`、`ExecutorCheckPerms_hook`、`ExecutorEnd_hook`、`ProcessUtility_hook`、`object_access_hook` 这五个全局函数指针。这五个变量的初值都是 `NULL`，内核的调用点写成 `if (ExecutorStart_hook) (*ExecutorStart_hook)(queryDesc, eflags); else standard_ExecutorStart(queryDesc, eflags);`——**NULL 的意思不是"没有实现"，而是"用内建实现"**。如果扩展在一条语句执行到一半时才把自己挂上去，那么它之前的语句漏记、之后的语句记了，审计就出现了没有标注的断层——而审计最不能接受的就是"不知道哪里缺了一段"。预加载把安装时机提前到任何用户连接建立之前，从第一个 backend 的第一条语句起，hook 就已经在链上。

2. **有几个 GUC 必须在 postmaster 阶段就定义好**。GUC 系统按上下文分级：`PGC_POSTMASTER` 的变量只能在 postmaster 启动期间创建，运行期再创建会被内核用 `elog(FATAL, "cannot create PGC_POSTMASTER variables after startup")` 直接终止进程——因为此刻无法确定"这个值在启动之后还会不会变"。一个扩展如果想让自己的某个参数享受"启动时定死、之后不可改"的语义，就只能在预加载窗口里定义它。反过来，凡是依赖这类参数的机制，都自动被绑到了预加载上。

3. **失败必须发生在没有业务连接的时候**。审计扩展最坏的失败模式不是"启动失败"，而是"启动成功但静默不记"。想象一下：扩展装上了，配置也写了，运维看到进程活着就以为审计在工作，三个月后合规检查发现日志里一条 DML 都没有。门禁把这种情况变成不可能——只要不满足条件，进程根本起不来，错误信息直接写在启动日志里，运维没有"以为它在工作"的余地。

### 它不解决什么

四条明确的边界：

- **不检查扩展是否已 `CREATE EXTENSION`**。预加载只管把 `.so` 载进内存、跑一遍 `_PG_init`，它完全不知道数据库里有没有那两条函数定义和两个事件触发器。所以会出现一种"半功能"状态：审计日志能记 DML，但 DDL 日志里的 `OBJECT_TYPE` 与 `OBJECT_NAME` 两列是空的——补全这两列靠的是 `pgaudit--19.0.sql` 装上的事件触发器，那一步是纯 SQL 层的，与预加载无关。

- **不保证 GUC 的值能生效**。预加载只保证变量**被定义**。如果 `postgresql.conf` 里的值在加载时还没被解析（配置文件的读取与库的加载有固定的先后），那么该值会以"占位变量"的形式先存下来，等真实变量定义时再回填。回填失败只会打 `WARNING` 然后退回默认值，不会让启动失败——这一点与门禁本身的严格程度形成对照，很容易被误读成"配置错了也会报错"。

- **不解决"装载了但配了 none"**。`pgaudit.log` 的出厂值就是 `none`，此时 `auditLogBitmap` 为 0，所有 hook 里的位与判断全部短路，日志里一行 `AUDIT:` 都不会出现。预加载成功 + 默认配置 = 一个完全安静但"已就绪"的 pgaudit。这是有意的：默认不记录，避免装完就淹没日志。

- **不负责卸载**。PostgreSQL 的动态库加载器没有卸载路径，加载过的库会一直留在进程里。所以门禁是单向的：一旦启动成功，这个 backend 生命周期内 pgaudit 的 hook 一定在链上，无法在运行期摘掉。这也解释了为什么"临时关掉审计"只能靠 GUC 位图，不能靠卸载扩展。

### 上下游是谁

- **上游**：PostgreSQL 的 `process_shared_preload_libraries()` 是唯一的调用者。它在 postmaster 启动序列里被调用一次，把窗口标志置真、遍历 `shared_preload_libraries` 里的每个库名、逐个 `load_file`，最后把标志置假并置 `process_shared_preload_libraries_done` 为真。

- **下游**：`DefineCustomStringVariable` 等一整套 GUC 定义函数（十一个），以及五个 `next_*_hook` 保存 / 替换的赋值。前者让 `pgaudit.log` 这类参数在数据库里可见可设，后者让审计真正接进语句处理链。

- **邻居**：`pgaudit.conf`（回归测试用的临时配置）与 `Makefile` 里的 `REGRESS_OPTS` 是这条门禁的测试侧落点——回归测试集群必须带着 `shared_preload_libraries = pgaudit` 启动，否则每一条断言都会撞在同一句错误上。

<figure class="wiki-viz" data-viz="preload-gate-flow" data-kind="flow-chart" data-title="_PG_init 的装载时机与拒绝分支：窗口标志为假就 ereport(ERROR)，后面十一个 GUC 与五个 hook 一行都不执行"></figure>

## 数据结构长什么样

### 编译单元的四个前置声明

`pgaudit.c` 在函数体之前有四样东西决定了这道门禁的形态，顺序本身就是契约：

```c
PG_MODULE_MAGIC_EXT(.name = "pgaudit", .version = PGAUDIT_VERSION);

void _PG_init(void);

PG_FUNCTION_INFO_V1(pgaudit_ddl_command_end);
PG_FUNCTION_INFO_V1(pgaudit_sql_drop);
```

`PG_MODULE_MAGIC_EXT` 展开成一个名为 `Pg_magic_func` 的导出函数，返回一个填好 ABI 字段的静态结构体。加载器 `dlopen` 之后第一件事就是 `dlsym` 找这个名字——找不到就直接报 `missing magic block` 并 `dlclose`，压根不会走到 `_PG_init`。所以**门禁其实有两道**：第一道是 ABI 兼容性检查，在 `_PG_init` 之前；第二道才是装载时机检查。前者挡的是"编译时的 PostgreSQL 与运行时的不是同一个大版本"，后者挡的是"加载时机不对"。

`_PG_init` 的声明是必须的：`dlsym` 按名字查找，名字拼错不会有任何编译期提示，只会在运行期变成一句 `could not find function`。

`.name` 与 `.version` 两个字段是 `PG_MODULE_MAGIC_EXT` 比老式 `PG_MODULE_MAGIC` 多出来的。它们在 PostgreSQL 19 里不参与兼容性判定（判定只看 ABI 字段），作用是让 `pg_available_extensions` 之类的自省能报出模块身份。`PGAUDIT_VERSION` 的值由 Makefile 从 `pgaudit.control` 的 `default_version` 抠出来当编译宏传进去——**版本号的单一来源是控制文件**，代码里的宏只是它的一个投影。

### 门禁用的那一个布尔量

判据只有一行，用的是内核导出的全局变量：

```c
/* Must be loaded with shared_preload_libraries */
if (!process_shared_preload_libraries_in_progress)
    ereport(ERROR, (errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
            errmsg("pgaudit must be loaded via shared_preload_libraries")));
```

这个变量在 `miscinit.c` 里定义，旁边还有两个同伴：`shared_preload_libraries_string` 存 GUC 的原始字符串，`process_shared_preload_libraries_done` 记录"这个窗口已经关闭"。三者关系是：字符串是输入，`in_progress` 是"正在处理中"的实时状态，`done` 是"处理完了"的终态。

关键在于 **`in_progress` 只在 `load_libraries` 调用期间为真**，而且它的置真/置假紧贴着加载循环：

```c
process_shared_preload_libraries_in_progress = true;
load_libraries(shared_preload_libraries_string, "shared_preload_libraries", false);
process_shared_preload_libraries_in_progress = false;
process_shared_preload_libraries_done = true;
```

所以它不是"这个库是被预加载的"这种持久属性，而是"现在正处在预加载那一刻"的时间窗口。任何在这之后发生的加载——`LOAD 'pgaudit'`、`CREATE EXTENSION` 触发的校验器加载、函数首次调用时的惰性加载——看到的都是假值。

### 十一个 GUC 与它们的上下文

`_PG_init` 里连续十一处 `DefineCustom*Variable`，全部用 `PGC_SUSET`：

| 变量 | 类型 | 出厂值 | check / assign |
|---|---|---|---|
| `pgaudit.log` | string | `none` | `check_pgaudit_log` / `assign_pgaudit_log` |
| `pgaudit.log_catalog` | bool | `true` | 无 |
| `pgaudit.log_client` | bool | `false` | 无 |
| `pgaudit.log_level` | string | `log` | `check_pgaudit_log_level` / `assign_pgaudit_log_level` |
| `pgaudit.log_parameter` | bool | `false` | 无 |
| `pgaudit.log_parameter_max_size` | int | `0` | 无 |
| `pgaudit.log_relation` | bool | `false` | 无 |
| `pgaudit.log_rows` | bool | `false` | 无 |
| `pgaudit.log_statement` | bool | `true` | 无 |
| `pgaudit.log_statement_once` | bool | `false` | 无 |
| `pgaudit.role` | string | 空串 | 无 |

两个细节值得单独看。第一，**没有一个是 `PGC_POSTMASTER`**。这意味着 pgaudit 并不需要"启动后不可改"这个语义，它需要的是"只有超级用户能改"（`PGC_SUSET`），外加"定义必须发生在预加载窗口"这个事实。所以门禁不是为了满足 GUC 上下文要求才存在的——它是为了 hook 安装时机才存在的，GUC 只是顺带。

第二，`pgaudit.log` 与 `pgaudit.log_level` 带着 check 与 assign 一对回调，其余九个都传 `NULL, NULL, NULL`。带回调的两个都是"字符串要在赋值前编译成整数"的类型：前者编成位图，后者编成 `DEBUG2`/`NOTICE`/`LOG` 这类枚举。而 `pgaudit.role` 虽然也是字符串，却不需要编译——它用的时候才去查 role OID。

### 五个 hook 指针的保存与替换

安装动作是五组一模一样的赋值：

```c
next_ExecutorStart_hook = ExecutorStart_hook;
ExecutorStart_hook = pgaudit_ExecutorStart_hook;
```

`next_*` 这五个静态指针就是"链"的全部实现：pgaudit 只记住自己被装进来之前链头是谁，自己的实现里在合适的时机转调 `next_*`。**这不是链表，是一条单向的栈**——每个后来的扩展都插在链头，先装的变成后装的"下一跳"。没有优先级、没有排序、没有卸载，装进来的顺序就是执行顺序的逆序。这个结构有一个直接后果：**pgaudit 无法知道自己是不是链尾**。它只能保证"如果 `next_*` 非空就转调"，至于那个指针指向的是 NULL（意味着内核会用 `standard_*`）还是另一个扩展，它不区分也不该区分。所以严格说这五个 `next_*` 不是"链尾"，而是"链上我后面那一跳"——NULL 只是表示后面没人了。

<figure class="wiki-viz" data-viz="preload-inherit-sequence" data-kind="sequence-diagram" data-title="postmaster 预加载与 backend 继承 hook 的时序：装载只发生一次，hook 指针随 fork 复制到每个 backend"></figure>

## 怎么实现的

### 第一步：postmaster 在什么时刻读配置

`PostmasterMain` 里读配置是**早于**加载库的，而且读了两遍：

```c
if (!SelectConfigFiles(userDoption, progname))
    ExitPostmaster(2);
...
CreateDataDirLockFile(true);
LocalProcessControlFile(false);
RegisterBuiltinShmemCallbacks();
process_shared_preload_libraries();
```

`SelectConfigFiles` 内部对 `ProcessConfigFile(PGC_POSTMASTER)` 调了两次，中间夹着一次 `SetConfigOption("data_directory", ...)`。两遍的理由是 `postgresql.conf` 的位置本身可能取决于 `data_directory`，而 `data_directory` 又要从配置文件里读——先读一遍拿到目录，切过去再读一遍拿到全量。这两遍之后，`shared_preload_libraries_string` 里已经是最终值。

所以到 `process_shared_preload_libraries()` 被调用时，`shared_preload_libraries`、`dynamic_library_path` 这些都已经是确定值了。**先有配置，后有加载**，这个先后顺序是整条链能工作的前提：加载器要用 `dynamic_library_path` 去找库文件，而这个值本身就是一个 GUC。

配置读完之后到加载之间还夹了 `CreateDataDirLockFile`、`LocalProcessControlFile`、`RegisterBuiltinShmemCallbacks` 三件事。它们的作用分别是：占住数据目录（防止两个 postmaster 同时启动）、读控制文件（拿到 `pg_control` 里的版本与状态）、注册内核子系统自己的共享内存需求。**加载被排在内核自己的共享内存登记之后、`process_shmem_requests()` 之前**——这个位置不是随便放的：扩展可以在 `_PG_init` 里通过 `RequestAddinShmemSpace` 追加需求，而内核必须在算出总大小之前把所有人的需求收齐。

### 第二步：load_libraries 切词与逐个加载

`load_libraries` 做四件事，顺序很紧：

先判空，`libraries == NULL || libraries[0] == '\0'` 直接返回——这是最常见的一条路，绝大多数集群没配这个参数。然后 `pstrdup` 出一份可写副本，因为 `SplitDirectoriesString` 会就地改写字符串。切词失败时报的是 `invalid list syntax in parameter "shared_preload_libraries"`，而且只报 `LOG` 不报 `ERROR`，然后**直接返回**——注意这里没有把窗口标志置假，因为置假是调用方的事。

切词用的是 `SplitDirectoriesString` 而不是 `SplitIdentifierString`。差别在引号处理：目录形式的列表允许用双引号包住含逗号或空格的路径，标识符形式不允许。这个选择与 `shared_preload_libraries` 允许写绝对路径这个事实配套——Windows 上的 `C:\Program Files\PostgreSQL\19\lib\pgaudit.dll` 必须能被引号保护。

然后是循环。每一项都已经"被规范化过"（注释里明确写了这一点），所以循环体只做两件事：如果 `restricted` 为真且路径里没有目录分隔符，就补上 `$libdir/plugins/` 前缀；然后 `load_file`。`shared_preload_libraries` 传的 `restricted` 是 `false`，`local_preload_libraries` 才是 `true`——后者是普通用户能设的，必须限制在受信目录里。

### 第三步：internal_load_library 的去重与 dlopen

`load_file` 只是薄薄一层：按需做受限名检查、把库名展开成完整路径、调 `internal_load_library`。真正的逻辑在后者，它做的第一件事是**查重**，而且是两遍：

```c
for (file_scanner = file_list;
     file_scanner != NULL && strcmp(libname, file_scanner->filename) != 0;
     file_scanner = file_scanner->next)
    ;

if (file_scanner == NULL)
{
    if (stat(libname, &stat_buf) == -1)
        ereport(ERROR, ...);
    for (file_scanner = file_list;
         file_scanner != NULL && !SAME_INODE(stat_buf, *file_scanner);
         file_scanner = file_scanner->next)
        ;
}
```

第一遍比字符串，第二遍比 inode 与设备号。为什么要两遍：同一个库可以用不同路径引用（符号链接、`$libdir` 展开前后的写法、Windows 上的短名），只比字符串会让同一个 `.so` 被 `dlopen` 两次。第二遍把它挡住——`SAME_INODE` 在非 Windows 上比较 `st_ino` 与 `st_dev`，Windows 上直接返回 `false`（因为 `st_ino` 在那边没有意义）。

两遍都没命中才真正加载。加载失败（`dlopen` 返回 NULL）时报 **`ERROR`**，不是 `LOG`：

```c
file_scanner->handle = dlopen(file_scanner->filename, RTLD_NOW | RTLD_GLOBAL);
if (file_scanner->handle == NULL)
{
    load_error = dlerror();
    free(file_scanner);
    ereport(ERROR, (errcode_for_file_access(),
            errmsg("could not load library \"%s\": %s", libname, load_error)));
}
```

`RTLD_NOW` 意味着所有未解析符号在 `dlopen` 当场就要能解决，不等第一次调用。`RTLD_GLOBAL` 让这个库的符号对其他库可见——有些扩展靠这个互相引用。这两条一起把"库能载进来但用的时候崩"提前成"载不进来"，是配置阶段能拿到的最早失败点。

### 第四步：magic block 与 _PG_init 的调用顺序

`dlopen` 成功后，加载器按固定顺序做三件事：查 `Pg_magic_func`、比对 ABI、调 `_PG_init`。

```c
magic_func = (PGModuleMagicFunction) dlsym(file_scanner->handle, PG_MAGIC_FUNCTION_NAME_STRING);
if (magic_func) { /* 比对 abi_fields，不一致就 dlclose + incompatible_module_error */ }
else { /* dlclose + "missing magic block" */ }
...
PG_init = (PG_init_t) dlsym(file_scanner->handle, "_PG_init");
if (PG_init) (*PG_init) ();
```

注意 `_PG_init` 是**可选**的（`if (PG_init)`），而 magic block 是**必需**的。这个不对称是有意的：一个只提供类型的扩展（比如纯 SQL 定义的类型转换函数）可能真的不需要初始化，但任何扩展都必须能被 ABI 检查。

ABI 比对用的是 `memcmp`，比的是 `Pg_abi_values` 整个结构体：`PG_VERSION_NUM / 100`、`FUNC_MAX_ARGS`、`INDEX_MAX_KEYS`、`NAMEDATALEN`、`FLOAT8PASSBYVAL`、`FMGR_ABI_EXTRA`。前四个都是编译期常量，所以这个比对等价于"你编译时用的 PostgreSQL 头文件与现在这个服务端是不是同一套配置"。`FLOAT8PASSBYVAL` 尤其阴险——它在不同平台上不一样，32 位与 64 位不同，所以一个在 32 位机器上编译的 `.so` 拿到 64 位服务端上会因为这一个字节而拒绝加载。

`incompatible_module_error` 报错时先 `dlclose` 再 `free`，把刚 `malloc` 的 `file_scanner` 一起放掉，然后才 `ereport(ERROR)`。**这个清理顺序与"什么时候挂链"绑在一起**：`file_scanner` 此刻还没进 `file_list`（源码里 `file_tail->next = file_scanner` 排在 `_PG_init` 调用之后），所以 `free` 掉它不会在链表里留下野指针。反过来，如果先挂链再调 `_PG_init`，那么 `_PG_init` 一旦失败，`file_list` 里就会躺着一个已 `free` 的节点，后续任何遍历都会读到垃圾。

### 第五步：门禁判断与 ereport(ERROR) 的真实后果

回到 pgaudit。`_PG_init` 进来第一件事不是判窗口标志，而是判一个静态变量：

```c
static bool inited = false;

if (inited)
    return;

if (!process_shared_preload_libraries_in_progress)
    ereport(ERROR, ...);
```

`inited` 判在门禁之前。理由不是"省一次判断"，而是它表达的是另一个维度：**这个库在这个进程里初始化过没有**。`internal_load_library` 已经按路径与 inode 双重去重，正常路径下 `_PG_init` 一个进程只跑一次；`inited` 是给"去重被绕过"留的兜底——同一个库被两个不同路径引用、`dlopen` 到已经有实例的进程、或者别的代码直接手调 `_PG_init`。真撞上时，重复定义 GUC 会报 `attempt to redefine parameter`，那个错误在 `define_custom_variable` 里是 `ERROR`，在 postmaster 里又是 FATAL。用一个静态变量挡住这整类事故，比让加载器去保证"绝不重复"便宜得多。

注意 `inited` **不**用来挡 `EXEC_BACKEND` 的重跑：那种场景下子进程是全新进程，静态变量从 false 开始，`_PG_init` 会完整跑一遍——这正是想要的，因为子进程需要自己那份 GUC 定义与 hook 指针。

然后才是门禁。这里最要紧的一点是：**`ereport(ERROR)` 在 postmaster 里会变成 FATAL**。`errstart` 里有一段明确的升级逻辑：

```c
if (elevel == ERROR)
{
    if (PG_exception_stack == NULL ||
        ExitOnAnyError ||
        proc_exit_inprogress)
        elevel = FATAL;
}
```

postmaster 没有 `setjmp` 处理器，所以 `PG_exception_stack` 是 NULL，`ERROR` 无条件升级成 `FATAL`，`errfinish` 走 `proc_exit(1)`，postmaster 直接退出。这就是"配置写错库名数据库起不来"的机制来源——不是 pgaudit 故意要拦住启动，而是 postmaster 里根本没有"报告错误然后继续"这条路。

同一个 `_PG_init` 在 backend 里被调用时结论完全不同。`LOAD 'pgaudit'` 发生在已有连接的 backend 内，那里有完整的异常栈，`ERROR` 被 `PG_CATCH` 接住，事务回滚，客户端拿到错误码 `ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE`（`55000`），连接继续可用。**同一行代码，两种宿主，两种后果**。

### 第六步：十一个 GUC 的定义为什么全都用 PGC_SUSET

`PGC_SUSET` 的语义是"超级用户或持有 `SET` 权限的角色可以设"，比 `PGC_USERSET`（谁都能设）严，比 `PGC_POSTMASTER`（只能启动时设）松。选它而不是 `PGC_POSTMASTER` 的直接好处是：`config` 说"设置可以在全局、库级、角色级指定"，而角色级的 `ALTER ROLE ... SET pgaudit.log = ...` 只有在变量不是 `PGC_POSTMASTER` 时才有意义——`PGC_POSTMASTER` 的值在 backend 里是只读的，`ALTER ROLE` 设了也不生效。

选它而不是 `PGC_USERSET` 的理由是审计的基本前提：**被审计者不能自己关掉审计**。如果 `pgaudit.log` 是 `PGC_USERSET`，任何一个应用账号只要执行一句 `SET pgaudit.log = 'none'`，之后的语句就全部隐形了。这条约束是 GUC 系统强制的，与钩子逻辑无关。

`pgaudit.log` 还挂了 `GUC_LIST_INPUT` 标志，意味着它的值会被当作逗号分隔的列表处理——这也解释了为什么 check 函数里可以直接 `SplitIdentifierString(rawVal, ',', &flagRawList)`。

### 第七步：五个 hook 的链式安装与 next 指针的含义

五个 hook 的安装是连续五行赋值，中间没有条件判断。这意味着**要么五个全装上，要么一个都不装**——因为门禁在它们之前就失败了，`ereport(ERROR)` 之后的那几十行代码一行都没执行。

`next_*` 五个静态指针初值都是 NULL，含义是"链尾"。每个 pgaudit 的 hook 实现里，在合适的位置做 `if (next_XXX_hook) next_XXX_hook(...)`，NULL 就是不转调。这个模式让 pgaudit 可以和别的扩展共存，代价是它永远无法控制自己相对别人的位置。

一个容易忽略的细节：五个 hook 的签名各不相同，`object_access_hook` 的形态是 `(ObjectAccessType access, Oid classId, Oid objectId, int subId, void *arg)`，与执行器那三个（都收 `QueryDesc *`）和 `ProcessUtility` 那一个（收 `PlannedStmt *` 加一串上下文参数）毫无共同点。所以"装 hook"这件事没有统一的模板可抄，五组赋值必须逐个人工核对签名与转调位置——尤其 `object_access_hook` 的 `void *arg` 是可变含义的，它指向哪个结构体取决于 `access` 的取值。

### 第八步：backend 继承与 EXEC_BACKEND 的两条路

非 `EXEC_BACKEND`（Linux 默认）的路径最简单：postmaster `fork()` 出 backend，整个地址空间被复制，`.so` 的映射、`file_list` 链表、五个 hook 指针、`auditLogBitmap` 的值全部原样继承。**backend 里不会再跑一遍 `_PG_init`**，`shared_preload_libraries` 在 backend 看来是"已经发生过的事"。

`EXEC_BACKEND`（Windows 默认）不同：子进程是 `CreateProcess` 出来的新进程，父进程的地址空间一点都没带过来。所以 `launch_backend.c` 里显式再调一次 `process_shared_preload_libraries()`：

```c
/*
 * if any preloaded libraries were loaded via shared_preload_libraries,
 * we should load them into all child processes to be consistent with the
 * non-EXEC_BACKEND behavior.
 */
process_shared_preload_libraries();
```

这一次调用同样会把 `in_progress` 置真，所以 `_PG_init` 里的门禁**通过**。于是同一个 `_PG_init` 在两种编译模式下被调用的情况是：非 `EXEC_BACKEND` 只在 postmaster 里跑一次；`EXEC_BACKEND` 在 postmaster 里跑一次、之后每个子进程各跑一次。两次都通过门禁，两次都需要定义自己那份 GUC 与 hook——因为地址空间不共享。

单用户模式（`postgres --single`）走第三条路：`postgres.c` 里也调了一次 `process_shared_preload_libraries()`，位置在 `InitializeMaxBackends()` 之前。所以 `--single` 模式下 pgaudit 同样能装上，只是因为单用户环境里没有正常的 backend 生命周期，很多 hook 根本不会被触发。

<figure class="wiki-viz" data-viz="preload-startup-diff" data-kind="state-diff" data-title="预加载成功与失败两种启动状态：失败时五个 hook 指针全部保持原值，链上不留半个 pgaudit"></figure>

### 第九步：为什么配置文件里写错名字会起不来，但写错值只会警告

两个失败路径的严重程度不同，机制也不同。

库名写错（`shared_preload_libraries = 'pgaudit_typo'`）走的是 `expand_dynamic_library_name` → `find_in_path` 找不到 → 拼上 `DLSUFFIX` 再找一次 → 还是找不到 → `stat` 失败 → `ereport(ERROR, "could not access file ...")`。在 postmaster 里，这个 `ERROR` 变 FATAL，启动中止。

值写错（`pgaudit.log = 'raed'`）走的是完全另一条路。`postgresql.conf` 在 `_PG_init` 之前就被解析过两遍，那时 `pgaudit.log` 这个变量**还不存在**，于是 GUC 系统为它建了一个**占位变量**（placeholder）：类型 `PGC_STRING`、上下文 `PGC_USERSET`、值就是那串原始字符串。等 `_PG_init` 里 `DefineCustomStringVariable` 定义真变量时，`define_custom_variable` 发现哈希表里有同名占位，于是把占位里的值"重放"到新变量上——重放时走正常的 `set_config_option_ext`，会调 pgaudit 的 check 函数，`raed` 不认识，check 返回 `false`。

关键在失败之后：重放用的是 `WARNING` 级别，不是 `ERROR`。源码注释把理由写得很清楚——"不想对坏值抛 ERROR，因为那会把一个才装载到一半的模块搞坏"。所以结果是：pgaudit 正常装载，`pgaudit.log` 退回默认 `none`，日志里多一条 `WARNING`，**数据库照常启动，审计静默关闭**。

这两种失败放在一起看，才能理解这道门禁的边界：它守的是"装载时机"，不守"配置内容"。一个写错的值可以让审计彻底失效而不阻止启动——这正是审计系统最危险的那种坏法。

### 第十步：测试侧怎么复现门禁

三个地方各自覆盖一个角度。

`pgaudit.conf` 只有一行 `shared_preload_libraries = pgaudit`，被 `Makefile` 的 `REGRESS_OPTS` 通过 `--temp-config` 传进 `pg_regress`。回归测试集群因此带着预加载启动。

`t/010_check_stack.pl` 是 TAP 测试，它不靠 `pg_regress`，而是自己 `init` 一个节点：

```perl
$node->init;
$node->append_conf('postgresql.conf', "shared_preload_libraries = 'pgaudit'");
$node->append_conf('postgresql.conf', "pgaudit.log = 'all'");
$node->start;
```

注意它把 `logging_collector` 关掉，让审计输出直接进 stderr，这样才能用 `log_contains` 读。这个测试验证的是 `ProcessUtility` 的栈检查，但它顺带证明了"预加载 + 配置 + 启动"这条最短路径是通的。

`pgaudit.control` 与 `pgaudit--19.0.sql` 覆盖安装侧：前者声明 `module_pathname = '$libdir/pgaudit'`、`relocatable = true`；后者用 `AS 'MODULE_PATHNAME', 'pgaudit_ddl_command_end'` 把 SQL 函数指向那个库里的 C 符号。`CREATE EXTENSION` 时 `fmgr_c_validator` 会真的 `dlopen` 一次去校验符号存在——这一次加载发生在 backend 里，窗口标志是假值，但校验器**只找符号不调 `_PG_init`**（`internal_load_library` 在命中 `file_list` 时会跳过初始化，而首次加载时 `_PG_init` 确实会被调）。

这里有一个真实的坑：`CREATE EXTENSION pgaudit` 在**没有**预加载的集群里执行时，`fmgr_c_validator` 触发的首次加载会让 `_PG_init` 跑一遍，门禁失败，扩展创建直接报错。所以正确顺序只能是先改配置重启，再 `CREATE EXTENSION`。

## 一次操作里数据怎么变

拿一次"从零到审计生效"的配置走完。起点是一台已经装好 PostgreSQL 19、`.so` 已 `make install` 到 `$libdir`、`postgresql.conf` 里 `shared_preload_libraries` 为空的集群。

| 步 | 动作 | `process_shared_preload_libraries_in_progress` | `file_list` | 五个 hook 指针 | `auditLogBitmap` |
|---|---|---|---|---|---|
| 0 | 起点：postmaster 未启动 | 假（初值） | NULL | 全为 NULL（内核走 `standard_*`） | 0 |
| 1 | `SelectConfigFiles` 读两遍配置 | 假 | NULL | NULL | 0 |
| 2 | `shared_preload_libraries_string` = `pgaudit` | 假 | NULL | NULL | 0 |
| 3 | `process_shared_preload_libraries()` 置窗口为真 | **真** | NULL | NULL | 0 |
| 4 | `load_file` → `internal_load_library` 未命中 | 真 | NULL | NULL | 0 |
| 5 | `dlopen` + magic block 比对通过 | 真 | NULL | NULL | 0 |
| 6 | `_PG_init` 门禁通过、定义 11 个 GUC | 真 | NULL | NULL | 0 |
| 7 | 五个 `next_*` 存 NULL、五个 hook 换实现 | 真 | NULL | **指向 pgaudit 的实现** | 0 |
| 8 | `_PG_init` 返回，节点挂进链尾 | 真 | **含 pgaudit** | pgaudit | 0 |
| 9 | 窗口置假、`_done` 置真 | **假** | 含 pgaudit | pgaudit | 0 |
| 10 | 第一个 backend `fork` 出来 | 假 | 继承 | 继承 | 0 |
| 11 | `SET pgaudit.log = 'all'` 触发 assign | 假 | 继承 | 继承 | **0xFFFFFFFF** |

三点值得留意。

**第 0 步的 `NULL` 不是"没有实现"。** 内核的调用点写的是 `if (hook) (*hook)(...); else standard_xxx(...);`，所以 `NULL` 等于"用内核自带的那份"。第 7 步把 `next_*` 存成 `NULL` 之后，pgaudit 的实现里那句 `if (next_ExecutorStart_hook) ...` 就走"否则调 `standard_ExecutorStart`"的分支——这正是单扩展场景下最常见的那条路。

**第三步到第六步之间，窗口标志为真而 `file_list` 还是空的。** 这是一个很短但很关键的窗口：`_PG_init` 里任何"遍历已加载模块"的代码在这里都会看到空表，任何依赖"我已经在链表里"的假设都不成立。所以 pgaudit 的 `_PG_init` 里没有任何这类调用——它只定义 GUC、装 hook，都是纯本进程内的动作。

**第七步与第八步的顺序不能换。** 源码里 `_PG_init` 在 `file_tail->next = file_scanner` 之前调用，意味着 hook 已经装好、而加载记录还没落链。如果 `_PG_init` 中途失败，`file_list` 是干净的，不会留下一个"hook 装了一半"的节点。这个顺序是失败安全的。

**第九步之后，窗口永远关闭。** 之后无论发生什么——`LOAD`、`CREATE EXTENSION`、`ALTER SYSTEM` + `pg_reload_conf()`——`in_progress` 都是假。`pg_reload_conf()` 只能重读配置，不会重跑 `process_shared_preload_libraries`，所以**改 `shared_preload_libraries` 必须重启**，这是 `PGC_POSTMASTER` 上下文决定的行为（改它只会在日志里写一句"需要重启"）。

### 为什么门禁必须放在最前面

`_PG_init` 里的顺序是 `inited` → 窗口标志 → 十一个 GUC → 五个 hook → `ereport(LOG)` → `inited = true`。把门禁放在 GUC 定义之前，是为了让失败路径**零副作用**。

假如顺序反过来——先定义 GUC 再判门禁——那么在 `LOAD 'pgaudit'` 的场景里会出现一种很难看的状态：十一个 `pgaudit.*` 变量已经进了 GUC 哈希表，`SHOW pgaudit.log` 能出值，但五个 hook 一个都没装。运维看到变量存在，会合理地推断"扩展在工作"，然后去查为什么没日志，最后卡在一个既不报错也不工作的谜里。

放在最前面就没有这个余地：门禁失败时，进程的 GUC 表、hook 链、`file_list` 三样东西一个都没被改过。**"要么全装要么全不装"这句话是靠语句顺序保证的，不是靠回滚**——`_PG_init` 失败路径上没有任何清理代码，因为它根本不需要。

### 为什么 `inited` 要判在门禁之前

两个判断回答的是两个不同问题：`inited` 问"这个进程里我初始化过没有"，窗口标志问"现在是不是预加载那一刻"。先问前者，是为了让"重复调用"变成一个完全安静的动作。

假如反过来，`_PG_init` 在窗口关闭之后被再调一次（比如某段代码手动调它，或者库被重新 `dlopen` 到一个已有实例的进程），先判窗口就会抛出 `pgaudit must be loaded via shared_preload_libraries`——而这个提示是**误导性的**：它其实是通过预加载装进来的，只是已经装过了。先判 `inited` 就不会产生这类假警报。

这个顺序还挡掉一类更实际的事故：重复定义 GUC。`define_custom_variable` 里遇到同名非占位变量会 `ereport(ERROR, "attempt to redefine parameter")`，而那个错误在 postmaster 里又是 FATAL。用一个静态变量把它挡在门外，比让加载器去保证"绝不重复"便宜得多。

## 关键取舍

### 取舍一：一律拒绝运行期加载，而不是"降级为无 hook 模式"

代价很硬：用户在 `LOAD 'pgaudit'` 或没配预加载就 `CREATE EXTENSION` 时会撞到错误，必须改配置重启才能用。对一个只想"试试看"的人来说，这个门槛足以劝退。

换成"检测到运行期加载就只定义 GUC、不装 hook，打个 WARNING 继续"会怎样？看起来更友好，实际是把一个配置错误变成一个静默的功能缺失。审计系统的全部价值在于"你能证明它一直在记"，一个"装上了但只记了一半"的扩展会让这个证明失效，而且失效得毫无痕迹。**用一次明确的启动失败换掉一个不可观测的半工作状态，这笔交换在审计场景里没有第二种答案。**

### 取舍二：hook 装在内核指针上，而不是注册一个可插拔的审计框架

代价是 pgaudit 必须和别的扩展共享五个全局函数指针，无法控制自己相对别人的位置，也无法卸载。如果另一个扩展也替换了 `ProcessUtility_hook` 并且没有正确转调 `next`，pgaudit 会被整条跳过——而它无从察觉。

换成"内核提供一个审计事件总线，扩展注册回调"会怎样？那需要改 PostgreSQL 内核，而 pgaudit 是一个 `contrib` 级扩展，它的存在前提就是"不改内核"。**用"依赖别人守规矩"换掉"必须改内核"，这是所有 PostgreSQL 扩展共同的取舍**，pgaudit 只是把它的后果放大到了审计这个不容许漏记的场景里。

### 取舍三：十一个 GUC 全用 `PGC_SUSET`，放弃"启动后不可改"

代价是超级用户可以在运行期把 `pgaudit.log` 改成 `none` 而不留痕迹——当然这个动作本身会被 `pgaudit.log` 之外的机制（`log_statement`、`ALTER SYSTEM` 的日志）记录，但那不是 pgaudit 的保证。审计配置的可变性是审计链上的一个真实弱点。

换成 `PGC_POSTMASTER` 会怎样？任何一次审计范围调整都要重启数据库，而角色级的 `ALTER ROLE ... SET pgaudit.log` 会完全失效（`PGC_POSTMASTER` 变量在 backend 里只读）。README 明确支持"全局 / 库级 / 角色级"三种作用域，这个能力直接依赖 `PGC_SUSET`。**用"配置可运行期修改"换掉"每次调整都要停机"，代价是把防护责任交给了超级用户权限本身。**

### 取舍四：`shared_preload_libraries` 写错库名让启动直接失败

代价是运维的一次手误会导致数据库不可用——在生产环境里这是一个需要事故流程的动作。

换成"找不到库就打 WARNING 继续启动"会怎样？那么一次拼写错误会变成"数据库正常启动、审计完全不存在"，而且要等到下一次合规检查才会被发现。**preload 列表里放的东西按定义就是"服务端级的基础设施"，基础设施缺失时启动失败比带病启动更安全。**这条判断在 PostgreSQL 里是一贯的：`shared_buffers` 配错也会让启动失败。

## 边界与常见误解

**误解一：以为 `CREATE EXTENSION pgaudit` 成功就代表审计在工作。** 不是。`CREATE EXTENSION` 只做两件事：往 `pg_proc` 里写两个 C 函数定义（`pgaudit_ddl_command_end` 与 `pgaudit_sql_drop`）、建两个事件触发器（`ddl_command_end` 与 `sql_drop`）。这两个触发器只在 DDL 时被内核调用，日志的其余部分全靠五个 hook。而 hook 只在预加载窗口里装。所以一个**没配预加载**的集群里 `CREATE EXTENSION pgaudit` 会直接失败（校验器触发首次加载，门禁拒绝）；而一个配了预加载但**没** `CREATE EXTENSION` 的集群里，DML 日志正常、DDL 日志的 `OBJECT_TYPE` 与 `OBJECT_NAME` 是空的。README 那句"扩展必须先于 `pgaudit.log` 设置"说的就是后面这半件事。

**误解二：以为 `LOAD 'pgaudit'` 是预加载的等价替代。** 完全不是。`LOAD` 走的是 `load_file`，此刻 `process_shared_preload_libraries_in_progress` 已经是假值，`_PG_init` 第一道真门禁就拒绝。拿到的是 `55000`（`ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE`），错误文本与预加载缺失时完全一样——**同一个错误消息，两种完全不同的成因**，这是排查时最容易走偏的地方。

**误解三：以为 `ALTER SYSTEM SET shared_preload_libraries = 'pgaudit'` 之后 `pg_reload_conf()` 就生效。** 不会。`shared_preload_libraries` 的上下文是 `PGC_POSTMASTER`，`guc.c` 里对 `PGC_POSTMASTER` 变量在 `PGC_SIGHUP` 重载时只做一件事：`prohibitValueChange = true`，然后在值不同的时候打一句"需要重启"。库的加载只发生在 postmaster 启动序列里，重载配置不会重跑那一段。**必须真的重启 postmaster。**

**误解四：以为扩展会在每个 backend 里重新初始化一遍。** Linux（非 `EXEC_BACKEND`）上不是。backend 是 `fork` 出来的，`file_list`、hook 指针、GUC 值全部原样继承，`_PG_init` 在 backend 生命周期里一次都不会跑。Windows（`EXEC_BACKEND`）上会跑，因为子进程是新进程，父进程的地址空间一点都没带过来，`launch_backend.c` 里显式再调一次 `process_shared_preload_libraries()`。**所以"初始化了几次"取决于编译模式**，而 `inited` 只保证"一个进程里最多一次"，它并不统一这两种模式的次数。

**误解五：以为加载成功 = 配置值也生效了。** 加载与赋值是两步，而且顺序上配置值先到（作为占位变量）。占位值回填到真变量时要过 check 函数，**失败只打 WARNING 然后退回默认值**，不会阻止启动。所以 `pgaudit.log = 'raed'` 的结果是：启动成功、扩展已就绪、`auditLogBitmap` 为 0、一条 `WARNING` 在日志里。这是最危险的一种配置错误，因为它与"配了 none"在外部表现上完全一样。

**误解六：以为门禁失败时数据库一定起不来。** 取决于宿主。在 postmaster 里，`ereport(ERROR)` 因为没有异常栈而升级成 `FATAL`，postmaster 退出、启动失败。在已经有连接的 backend 里（`LOAD`、`CREATE EXTENSION` 的校验器加载），`ERROR` 被 `PG_CATCH` 接住，事务回滚、连接继续可用。**同一行 `ereport(ERROR)`，两种宿主两种后果**——这正是排查时"为什么我这边只是报错、那边直接起不来"的原因。

**误解七：以为 pgaudit 会在加载时检查 `pgaudit.log` 之外的配置是否存在。** 不会。`_PG_init` 只定义变量、装 hook，它不读任何配置值、不查角色、不验证 `pgaudit.role` 指向的角色是否存在。角色名转 OID 发生在真正要用的时候（`audit_executor_enabled` 只看字符串非空，`log_select_dml` 里才去 `get_role_oid`）。所以 `pgaudit.role = 'no_such_role'` 会让启动完全正常，只是对象审计静默失效。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `pgaudit.c` | `_PG_init` | 门禁入口：`inited` 判重 → 窗口标志判断 → 十一个 GUC → 五个 hook |
| `pgaudit.c` | `process_shared_preload_libraries_in_progress` | 唯一的时机判据，只在 `load_libraries` 调用期间为真 |
| `pgaudit.c` | `inited` | 静态标志，让重复调用安静返回，避免 `attempt to redefine parameter` |
| `pgaudit.c` | `DefineCustomStringVariable` | 十一个 GUC 的定义入口，全部 `PGC_SUSET` |
| `pgaudit.c` | `next_ExecutorStart_hook` | 五个链尾指针之一，保存旧链头以便转调 |
| `pgaudit.c` | `PG_MODULE_MAGIC_EXT` | 第一道门禁：ABI 比对发生在 `_PG_init` 之前 |
| `pgaudit.conf` | `shared_preload_libraries` | 回归测试集群的预加载声明，只有一行 |
| `Makefile` | `REGRESS_OPTS` | 把 `pgaudit.conf` 作为 `--temp-config` 传给 `pg_regress` |
| `Makefile` | `PGAUDIT_VERSION` | 从控制文件抠版本号，编译成 `-DPGAUDIT_VERSION` |
| `pgaudit.control` | `default_version` | 版本号单一来源，`Makefile` 与 `PG_MODULE_MAGIC_EXT` 都读它 |
| `pgaudit.control` | `module_pathname` | `$libdir/pgaudit`，决定加载器去哪里找 `.so` |
| `pgaudit.control` | `relocatable` | 允许 `CREATE EXTENSION ... SCHEMA` 换 schema |
| `pgaudit--19.0.sql` | `pgaudit_ddl_command_end` | C 函数声明，`CREATE EXTENSION` 时触发校验器加载 |
| `pgaudit--19.0.sql` | `MODULE_PATHNAME` | 把 SQL 函数指向库里的 C 符号 |
| `pgaudit--19.0.sql` | `CREATE EVENT TRIGGER` | 两个触发器，DDL 对象名的补齐靠它们 |
| `t/010_check_stack.pl` | `shared_preload_libraries` | TAP 测试自己 `append_conf`，验证预加载 + 配置 + 启动最短路径 |

## 参考

- [pgAudit 官方仓库](https://github.com/pgaudit/pgaudit)：本文所有符号的出处，`pgaudit.c` 一个文件覆盖了全部 C 逻辑。
- [PostgreSQL 文档：shared_preload_libraries](https://www.postgresql.org/docs/current/runtime-config-client.html#GUC-SHARED-PRELOAD-LIBRARIES)：预加载的官方语义，包括"改它需要重启"与 `local_preload_libraries` 的受限目录规则。
- [PostgreSQL 文档：扩展的打包与安装](https://www.postgresql.org/docs/current/extend-extensions.html)：`PG_MODULE_MAGIC`、`_PG_init`、控制文件与 `MODULE_PATHNAME` 的官方说明，本文第一道门禁的契约来源。
- [PostgreSQL 文档：自定义选项](https://www.postgresql.org/docs/current/custom-options.html)：`DefineCustomStringVariable` 的参数位、`PGC_SUSET` 的语义，以及"placeholders 会在扩展定义真变量时回填"这条机制。

## 与主核 / AI 的关系

主核的扩展装载目前是"启动时按配置扫目录、逐个注册"，没有"装载时机门禁"这个概念。对照这一页，四条工程启示：

1. **初始化函数的副作用要能一次做完且可失败。** pgaudit 的 `_PG_init` 失败路径上没有任何清理代码，因为它把所有副作用（定义 GUC、装 hook）都排在唯一的失败判断之后。给 agent 写初始化逻辑时，"先做完所有检查再动手"比"动手后回滚"可靠得多——回滚代码是最少被测试到的那部分。

2. **时机判据要用"窗口"而不是"属性"。** `process_shared_preload_libraries_in_progress` 是"现在正处在那一刻"，不是"我是被预加载的"。前者无法伪造也无法在事后查询，后者需要维护一份持久状态。设计许可/装载类机制时，优先选前一种——它天然免疫"事后补一个标志"的绕过。

3. **错误级别是接口的一部分。** 同一行 `ereport(ERROR)` 在 postmaster 里是致命、在 backend 里是可捕获。这意味着"这个错误会不会让服务停下"取决于宿主而不取决于代码。给 agent 定这类约束时，必须把宿主写进规格，否则它会合理地假设"ERROR 就是报个错"。

4. **静默降级比明确失败更危险，但只能在一处让步。** 门禁本身一步不让（时机不对就失败），而配置值校验让了一大步（坏值只 WARNING、退回默认）。这个不对称是有道理的：时机是结构性的、可以一次性判准；值是运行期的、还可能来自 `ALTER ROLE` 的延迟生效。分清哪些检查必须硬、哪些检查只能软，是设计任何"守门"逻辑时最需要先说清的一件事。
