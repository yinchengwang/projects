---
project: postgres
feature: wal-resource-manager
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/transam/rmgr.c
    symbols: [RmgrStartup, RmgrCleanup, RmgrNotFound]
---

# WAL rmgr 分派

<figure class="wiki-viz" data-viz="postgres-b15-wal-resource-manager" data-kind="flow-chart" data-title="WAL rmgr 分派：RmgrTable、宏展开建表与自定义注册"></figure>

## 一句话职责


`RmgrTable` 把 WAL record 头部的 `xl_rmid` 映射到一组资源管理器回调，供启动/清理阶段遍历，并在运行期遇到未知 ID 时将问题升级为错误。

每条 WAL record 的 `xl_rmid` 指出它由哪个 resource manager（rmgr）定义解释。`rmgr.c` 通过对 `access/rmgrlist.h` 做宏展开建立全局 `RmgrTable[RM_MAX_ID + 1]`：列表每项的 `rm_name`、redo、desc、identify、startup、cleanup、mask、decode 函数指针填入同一槽位。`RmgrData` 在 `xlog_internal.h` 里定义；`rm_name == NULL` 是该槽未注册的判据。表项索引就是 `RmgrId`，内建 ID 的数值来自列表顺序，扩展 ID 是另一段范围。

## 先讲个场景


WAL 里的一条记录，头里有三个东西说明了「它是什么」：`xl_rmid`（资源管理器编号）、`xl_info`（这一族底下的具体类型）、以及随后的数据。`xl_rmid` 是这些字节里最关键的一个分派依据：因为同一个 `xl_info` 的值，对「堆表」与「B 树」来说含义完全不同；同样一段数据，一个是元组修改，另一个是页分裂。
所以解码器读到一条记录时，第一件事之一就是用它去查一张表，得到「这族记录的处理者」—— 一组函数：怎么把它重放到数据页上（`rm_redo`）、怎么把它描述成人类可读的文字（`rm_desc`）、怎么给出它的类型名（`rm_identify`）、有没有模块级的初始与清理（`rm_startup`、`rm_cleanup`）等。这张表叫 `RmgrTable`，每一项是一个 `RmgrData`。
这一页讲这张表怎么来的、怎么查、扩展怎么往里注册；以及那个只有模块级才会被调用的 `RmgrStartup` / `RmgrCleanup`。重点关注的是分派接口本身：记录的种类与具体含义在每个 rmgr 自己的代码里，记录的描述与识别在 b16，具体 redo 在 b03。

## 数据结构长什么样


### `RmgrId` 与 ID 的分布

`RmgrId` 是 `uint8`。内建 rmgr 的编号来自 `access/rmgrlist.h` 里的条目顺序（当前是 23 项，从 `RM_XLOG_ID` 开始，最后是 `RM_XLOG2_ID` 之类）。`rmgr.h` 里的常数：`RM_MAX_ID = UINT8_MAX`、`RM_MAX_BUILTIN_ID = (RM_NEXT_ID - 1)`、`RM_MIN_CUSTOM_ID = 128`、`RM_MAX_CUSTOM_ID = UINT8_MAX`、`RM_N_IDS = 256`、`RM_N_BUILTIN_IDS`、`RM_N_CUSTOM_IDS`。另有 `RM_EXPERIMENTAL_ID = 128`，给还在开发、尚未申请正式 ID 的扩展用（注释链接到 wiki 上的 CustomWALResourceManagers）。

`RmgrIdIsBuiltin(rmid)` 是 `rmid <= RM_MAX_BUILTIN_ID`；`RmgrIdIsCustom` 是 `rmid >= 128 && rmid <= 255`；`RmgrIdIsValid` 是两者之或。头文件注释警告：`RM_MAX_ID` 必须能装进 `RmgrId`，加宽这个类型会影响 WAL 文件格式。

### `RmgrData`

```c
typedef struct RmgrData
{
    const char *rm_name;
    void (*rm_redo) (XLogReaderState *record);
    void (*rm_desc) (StringInfo buf, XLogReaderState *record);
    const char *(*rm_identify) (uint8 info);
    void (*rm_startup) (void);
    void (*rm_cleanup) (void);
    void (*rm_mask) (char *pagedata, BlockNumber blkno);
    void (*rm_decode) (struct LogicalDecodingContext *ctx,
                       struct XLogRecordBuffer *buf);
} RmgrData;
```

八项：名字、重做、描述、识别、启动、清理、掩码、逻辑解码。`rm_mask` 用于一致性检查（把页中某个块的区域掩掉再比较）；`rm_decode` 只在开了逻辑解码时被用到。`rmgr.c` 里的宏注释说「必须与 xlog_internal.h 里的 RmgrData 定义保持同步」。

### `RmgrTable` 与辅助判据

`RmgrData RmgrTable[RM_MAX_ID + 1]` —— 一个以 ID 为下标的固定长度数组（256 项）。`RmgrIdExists(rmid)` 判据是 `RmgrTable[rmid].rm_name != NULL`。`GetRmgr(rmid)` 是内联函数：存在则返回该槽的 `RmgrData` 副本，否则调 `RmgrNotFound(rmid)`（它抛 ERROR 并提示检查 `shared_preload_libraries`）。

### 那份列表文件

`rmgrlist.h` 特意**没有** include guard —— 它要被同一个编译单元里多次 include，每次配合不同的 `PG_RMGR` 宏定义。它的一行长这样：

```
PG_RMGR(RM_XLOG_ID, "XLOG", xlog_redo, xlog_desc, xlog_identify, NULL, NULL, NULL, xlog_decode)
```

依次是：符号名、文本名、redo、desc、identify、startup、cleanup、mask、decode。文件头注释说，这张表的顺序定义了 ID，新增条目只能加在末尾，而且改动这个列表可能需要提升 `XLOG_PAGE_MAGIC`。### 为什么名字单独占一个字段

`rm_name` 同时承担三个职责：给人看的显示名、目录视图里 `pg_get_wal_resource_managers` 的第二列、以及「这一槽有没有被注册」的判据。把「是否存在」编码进名字（NULL 即空）省掉了一个单独的位图或计数，但也意味着名字不能为空寄存器 —— 注册自定义 rmgr 时的第一条检查正是「名字非空」。

### 为什么每个 rmgr 的接口是「一组函数」而不是一个结构体或一个虚表类

因为这几个动作虽然都属于同一个 rmgr，但调用它们的时机与调用者完全不同：`rm_redo` 由恢复主循环和备库重放调用（每条记录一次）；`rm_desc` / `rm_identify` 由 `pg_waldump` 之类的工具调用（只为打印）；`rm_startup` / `rm_cleanup` 只在恢复开始和结束各调用一次；`rm_mask` 只在一致性检查里用；`rm_decode` 只在逻辑解码时用。把它们放在同一个结构里，只是因为它们都由同一个「方言」定义，而不是因为它们会被同时调用。

### 回调的参数形状说明了它的输入

`rm_redo(XLogReaderState *record)` 与 `rm_desc(StringInfo buf, XLogReaderState *record)` 的第二个参数都是解码器状态而不是裸记录：因为重做与描述都要访问记录里被引用的块、镜像、主数据 —— 这些都只有经过 `xlogreader` 的解码函数才能取出来（见 b04）。`rm_identify(uint8 info)` 相反，只需要那一个字节，因为它只回答「这个值叫什么」。

## 机制是什么




每条 WAL record 的 `xl_rmid` 指出它由哪个 resource manager（rmgr）定义解释。`rmgr.c` 通过对 `access/rmgrlist.h` 做宏展开建立全局 `RmgrTable[RM_MAX_ID + 1]`：列表每项的 `rm_name`、redo、desc、identify、startup、cleanup、mask、decode 函数指针填入同一槽位。`RmgrData` 在 `xlog_internal.h` 里定义；`rm_name == NULL` 是该槽未注册的判据。表项索引就是 `RmgrId`，内建 ID 的数值来自列表顺序，扩展 ID 是另一段范围。

本页只讲这个**回调分派接口层**：静态内建表构造、startup/cleanup 全表遍历、未知 ID 错误。它不讲 rmgr 的 record 描述输出（b16）、各具体 rmgr redo 如何修改页面（b03）、WAL 记录的组装/写入过程（b01），也不展开逻辑解码回调细节。特别是 `RmgrStartup` / `RmgrCleanup` 不参与每条 WAL record 的 redo：它们只在模块级生命周期被显式调用。

扩展注册发生在 preload 阶段。`RegisterCustomRmgr` 检查名字非空、ID 位于 `RM_MIN_CUSTOM_ID..RM_MAX_CUSTOM_ID`、调用时正处于 `shared_preload_libraries` 初始化窗口，并且 ID 与名称都没有冲突；检查通过才把 `RmgrData` 整体复制入表。注册时序不是实现偶然，而是确保 postmaster 与所有 backend 看到一致函数表的接口约束。

资源管理器（rmgr）是「WAL 记录的一个方言」：它定义这一族记录的 `xl_info` 取值、数据格式、重放逻辑与描述方式。分派层要做的事情很单纯：按 `xl_rmid` 找到那个方言的处理接口，把记录交给它。这张表之所以是一个定长数组而不是哈希表，是因为 ID 空间本来就只有 256 个，而且必须是协议的一部分 —— 记录里存的就是这个数字。

可以把 rmgr 想成 WAL 里的「插件类型」。WAL 的格式是通用的（头 + 若干块引用 + 数据，见 b01），但「这些数据是什么意思」完全由生产它的 rmgr 决定。分派层就是一个根据类型字段找到对应实现的注册表。与一般的插件系统相比它有两处简化：一是注册表的容量与编号都固定在协议里（一个字节）；二是注册只在启动时做一次，运行期不再变化。

再说一层它和恢复流程的关系。恢复的每一步其实是同一句话：「按 `xl_rmid` 找到 rmgr，再把这条记录交给它的 `rm_redo`」。但并不是所有需要「按记录种类分派」的地方都走这张表：比如 `xact.c` 在提交时按自己的 `xl_info` 判断该写哪种记录；`xlog.c` 在处理特殊 XLOG 记录（如 `XLOG_SWITCH`）时直接用 `info` 比较。也就是说，这张表只统一了「按资源管理器分派」这一层；资源管理器内部的二级分派是各 rmgr 自己的事。

这也解释了为什么 `rm_startup` 只有少数几个内建项设置了：绝大多数 rmgr 的重做是无状态的 —— 给它一条记录、一张页，它就能改对（页上带着 LSN 做判断）。只有那些在恢复期间需要维护额外全局状态的（索引的某些缓存、锁相关的表），才要在开始与结束时做点什么。

## 怎么实现的



1. **声明表项形状与 ID 域。** `rmgr.h` 定义 `RmgrId` 为 `uint8`，并通过 `PG_RMGR` 再次 include `rmgrlist.h` 生成内建 `enum RmgrIds`。`RM_MAX_ID` 必须能装入 8 位；头文件注释说明改变宽度会影响 WAL 文件格式。`RM_MIN_CUSTOM_ID` 从 128 起，`RM_MAX_CUSTOM_ID` 是 `UINT8_MAX`。
2. **在一个位置展开内建表。** `rmgr.c` 定义自己的 `PG_RMGR` 宏，使列表每一行转成 `{ name, redo, desc, identify, startup, cleanup, mask, decode }` 初始化项，初始化全局 `RmgrTable[RM_MAX_ID + 1]`。必要的 rmgr 头文件在该编译单元集中 include，使各回调声明可见。
3. **启动/结束时按 ID 遍历。** `RmgrStartup` 从 0 到 `RM_MAX_ID` 扫描，先 `RmgrIdExists` 跳过空槽，再在 `rm_startup != NULL` 时调用；`RmgrCleanup` 同样跳空槽、仅对非空 cleanup pointer 调用。它不对单个 manager 做排序或异步并发，回调在遍历者的调用线程内同步执行。
4. **访问表项时统一检查注册状态。** `xlog_internal.h` 的 `GetRmgr(rmid)` 在 `RmgrIdExists` 为 false 时调 `RmgrNotFound`，否则返回该槽结构体副本。`RmgrNotFound` 发 `ERROR`，提示用户在 `shared_preload_libraries` 加入实现该 rmgr 的扩展。
5. **注册扩展项。** `RegisterCustomRmgr` 首先排除空名、范围外 ID 与错误调用时机，再扫表以大小写不敏感方式拒绝重复名称；所有检查过后以 `RmgrTable[rmid] = *rmgr` 一次性安装整份 vtable，最后记 LOG。`pg_get_wal_resource_managers` 也从同一表迭代，只返回已注册项，并标出 built-in/custom，说明目录视图与分派共用同一事实来源。

这里没有运行期对表加锁的路径：内建表编译时初始化，扩展只能在 preload 初始化阶段注册；此后表作为只读共享代码数据由每个 backend 使用。ID/名称冲突在注册时失败，缺失的 ID 在实际获取时失败，而非静默选择默认解释器。

还有两点实现细节值得记。第一，`RmgrTable` 是一个全局数组，定义在 `rmgr.c` 里，头文件里以 `extern PGDLLIMPORT RmgrData RmgrTable[];` 声明 —— PGDLLIMPORT 让 Windows 上的动态库也能访问它（因为扩展可能需要）。第二，`GetRmgr` 与 `RmgrIdExists` 都用 `#ifndef FRONTEND` 包着：前端工具（如 `pg_waldump`）有自己的解码方式，不链接这个表。

`rmgr.c` 的宏注释写着「必须与 xlog_internal.h 里的 RmgrData 定义保持同步」。这不是空话：宏的展开顺序是 `name, redo, desc, identify, startup, cleanup, mask, decode`，而 `RmgrData` 的字段顺序恰好相同。任何一边加了字段而另一边忘了，编译器会因为类型不匹配抱怨，但若两处都加了而顺序不同，就可能悄悄错位 —— 两者只是「暂时一致」的约定，没有自动检查。

补充一个使用上的注意点。因为 `GetRmgr` 返回的是结构体副本，调用者拿到的 `rm_redo` 等函数指针是从表里读出来的；这在多进程环境下没有问题，因为扩展注册发生在 `shared_preload_libraries` 的初始化窗口（postmaster 启动时、fork 出后端之前），此后每个后端继承的函数表内容相同。如果有人在运行期往表里写，各后端会看到不同的内容 —— 注册时机的那道检查就是为了杜绝这种情形。

最后是那个目录函数：`pg_get_wal_resource_managers` 以集合返回三列（编号、名字、是否内建），它和分派用的是同一张表。用户可以用 `SELECT * FROM pg_get_wal_resource_managers();` 看到本机加载了哪些 rmgr；若某份 WAL 是从别的实例带过来的，里面有本机未注册的 rmgr，恢复时就会在 `RmgrNotFound` 上停下来。

## 一次操作里数据怎么变


### 编译时：同一份列表怎样生成两种东西

第一次 include（在 `rmgr.h` 里）之前，`PG_RMGR` 被定义成只取第一个参数：`#define PG_RMGR(symname,name,redo,desc,identify,startup,cleanup,mask,decode) symname,`，于是列表展开成一个枚举 `RmgrIds`，每个条目就是一个枚举常量，它们的值由顺序决定。列表尾部跟着一个 `RM_NEXT_ID`，之后 `#undef PG_RMGR`。

第二次（在 `rmgr.c` 里），`PG_RMGR` 被重新定义成生成一个初始化项：`{ name, redo, desc, identify, startup, cleanup, mask, decode },`，用来初始化 `RmgrTable[]`。因为数组长度是 `RM_MAX_ID + 1` 而内建项只有二十几个，后面那些槽的 `rm_name` 为 NULL —— 这就是「稀疏数组」的实现方式：靠静态初始化把内建项填进各自的槽（按顺序对应枚举值），其余保持零。

`rmgr.c` 还需要把各 rmgr 的头文件都 include 进来，让那些 `*_redo`、`*_desc` 等函数声明可见；源码里用 `/* IWYU pragma: begin_keep */` 包住了那一串 include，提示静态分析工具不要删它们（它们不是没用到，而是被宏间接用到）。

### 运行时：一条记录的分派

恢复主循环 `ApplyWalRecord` 用错误上下文包住那一次调用，然后 `GetRmgr(record->xl_rmid).rm_redo(xlogreader)`。`GetRmgr` 先判空：若该 ID 没有被注册（例如 WAL 是某个扩展写的，但本机没有加载那个扩展），`RmgrNotFound` 抛 ERROR。注意这里**只**查这个 ID：一条记录的全部处理都交给同一个 rmgr 的 `rm_redo`，由它根据 `xl_info` 在内部再分派。

### 模块级：RmgrStartup 与 RmgrCleanup

`RmgrStartup()`：`for (int rmid = 0; rmid <= RM_MAX_ID; rmid++) { if (!RmgrIdExists(rmid)) continue; if (RmgrTable[rmid].rm_startup != NULL) RmgrTable[rmid].rm_startup(); }`。`RmgrCleanup()` 同形，只调 `rm_cleanup`。它们在 `PerformWalRecovery` 里：开始重放之前调 `RmgrStartup()`，主循环结束之后调 `RmgrCleanup()`。内建 rmgr 里设置了 `rm_startup` 的是 Btree、Gin、Gist、SPGist 四个（它们要在恢复开始时处理各自的全局状态）。

### 注册一个扩展的 rmgr

`RegisterCustomRmgr(RmgrId rmid, const RmgrData *rmgr)`：

1. `rmgr->rm_name == NULL || strlen(rmgr->rm_name) == 0` → ERROR「custom resource manager name is invalid」。
2. `!RmgrIdIsCustom(rmid)` → ERROR「custom resource manager ID %d is out of range」，提示给一个 `RM_MIN_CUSTOM_ID..RM_MAX_CUSTOM_ID` 之间的值。
3. `!process_shared_preload_libraries_in_progress` → ERROR，detail 说「Custom resource manager must be registered while initializing modules in "shared_preload_libraries"」。
4. `RmgrTable[rmid].rm_name != NULL` → ERROR，detail 给出已经占用这个 ID 的名字。
5. 扫 `0..RM_MAX_ID`：对所有已注册项用 `pg_strcasecmp` 比名字，相同则 ERROR，detail 给出已有项的 ID。

通过后 `RmgrTable[rmid] = *rmgr;` 整份赋进去，再 `ereport(LOG, "registered custom resource manager "%s" with ID %d")`。

### 查看已注册的 rmgr

`pg_get_wal_resource_managers()` 返回集合（三列：`rmid`、`rm_name`、是否内建），实现是对 `0..RM_MAX_ID` 遍历、跳过 `!RmgrIdExists` 的槽，`rm_name` 取自 `GetRmgr(rmid).rm_name`，内建与否用 `RmgrIdIsBuiltin(rmid)`。### 表在查询与恢复两条路径上的不同用法

恢复路径只用到 `rm_redo`：`GetRmgr(record->xl_rmid).rm_redo(xlogreader)`。`pg_waldump` 之类会用到 `rm_identify` 与 `rm_desc`：前者把 `xl_info` 的低四位映射成名字，后者把记录的细节写进一个 `StringInfo`。逻辑解码用到 `rm_decode`。这几条路径互不干涉，但共享同一张表 —— 一个扩展只要注册一次，它的记录在恢复、在 waldump 的输出里、在逻辑解码里就都能被认出来。

## 边界与常见误解


- 以为 `xl_rmid` 就是「记录类型」：它只是「哪一族」；具体是哪一种要看 `xl_info`（低四位归调用方、高四位归 rmgr 使用，`XLR_INFO_MASK`/`XLR_RMGR_INFO_MASK`）。
- 以为 `rm_startup` 每条记录都调：不。它只在恢复开始时整表遍历一次；`rm_cleanup` 只在结束时一次。
- 以为 rmgr 的 ID 可以在运行期重新分配：不行。内建编号由列表顺序固定（写进了 WAL），自定义只能在 128..255 且需在所有进程看到一致的表。
- 以为可以用 `shared_preload_libraries` 之外的位置注册：注册检查了 `process_shared_preload_libraries_in_progress`，必须在那个窗口里。
- 以为相同名字、不同大小写可以并存：注册时用 `pg_strcasecmp` 拒绝重名。
- 以为没注册的 rmgr 会被跳过或当成未知记录处理：不会。`RmgrNotFound` 是 ERROR；读到了却解释不了，恢复无法继续。
- 以为表需要加锁：初始化（内建为编译期，扩展在 preload 期）之后不再改动，所以运行期没有锁。
- 以为 `RmgrTable` 里每一项都是有效的：它是稀疏的，只有内建的那二十余项与已注册的自定义项有 `rm_name`，其余为 NULL。
- 以为 `rm_name` 只是给人看的：它同时是「这一槽有没有被注册」的判据。
- 以为改了 `rmgrlist.h` 的顺序只影响显示：顺序就是 ID，调换会让旧 WAL 被解释成另一种记录。

## 关键取舍


**用固定宽度 ID 与稀疏数组，不用动态哈希表。** `RmgrId` 是 `uint8`，表直接按 ID 索引，空项用 `rm_name == NULL` 表示。放弃的是开放式任意数量的 rmgr 与运行期增删；换来的是 WAL record 只需携带紧凑 ID、读取回调时无需哈希计算或锁。代价是可用 ID 空间有限，且增加内建 ID 的顺序会影响协议值；这也是 `RM_MAX_ID` 必须落在 8 位范围内的原因。

**扩展只允许在 `shared_preload_libraries` 阶段注册。** 放弃的是会话级 `LOAD` 后立即安装 rmgr 的灵活性，因为 WAL 记录可能被任何 backend 或恢复进程读到，而 per-session 注册会让同一 ID 在同一集群各进程意义不同。替代方案是全局共享内存可变表并对每次查表加锁/版本控制，复杂度与启动恢复风险都更大。此限制不是推断：`RegisterCustomRmgr` 明确在 `!process_shared_preload_libraries_in_progress` 时报错，`RmgrNotFound` 又给出对应 preload hint。

**未知 ID 采取 hard error，不跳过或当作空记录。** 记录必须由正确的 rmgr 解码，否则 redo / 识别结果可能与磁盘状态不一致。放弃的是跨版本时对未知新记录的宽容读取；代价是旧二进制遇到新扩展产生的 ID 会停止，而不是带着不完整状态继续。真实 fail path 是 `GetRmgr` 调用 `RmgrNotFound`，后者 `ereport(ERROR)` 并要求加载实现该 rmgr 的扩展。

**启动/清理 callback 逐槽同步调用。** 不引入通用优先级、并发调度或依赖图，回调顺序就是 ID 顺序，表中空 callback 直接跳过。放弃的是复杂模块可能要求显式依赖排序的表达能力；替代方案会使每个 manager 还需声明依赖与失败回滚协议。当前源码没有这层抽象，调用者也没有等待/并发处理逻辑，因此文档不假定有。

- **固定宽度的 ID 与稀疏数组**：一次下标访问、没有哈希也没有锁；代价是 ID 空间只有 256 个，且内建项的编号被写入 WAL 格式。
- **用 `rm_name == NULL` 作「未注册」的判据**：省掉一个单独的位图；代价是每个查表的地方都要看名字。
- **`GetRmgr` 返回结构体的副本，而不是指针**：调用者拿到的虽然只是当前表项的拷贝（所有函数指针都一样），但对宏/内联的简单调用足够。
- **扩展注册被限制在 preload 的初始化窗口里**：保证 postmaster 与所有后端看到一致的表；代价是扩展不能在运行期动态增删 rmgr。
- **`rm_startup` / `rm_cleanup` 是整表遍历**：简单，不需要谁登记；代价是每个恢复了恢复上下文相关的 rmgr 都要在这两个时机做自己的初始化。
- **遇到未注册 ID 抛 ERROR 而非跳过**：读到一条不能解释的记录，继续下去只会让数据更糟。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/transam/rmgr.c` | `RmgrStartup` | 启动生命周期入口：逐个跳过空槽，对有 `rm_startup` 回调的已注册 manager 同步调用初始化 |
| `src/backend/access/transam/rmgr.c` | `RmgrCleanup` | 清理生命周期入口：与启动遍历同样按 ID 检查注册项，只对非空 `rm_cleanup` 回调同步执行收尾 |
| `src/backend/access/transam/rmgr.c` | `RmgrNotFound` | 未知 `RmgrId` 的硬失败出口，抛出 ERROR 并提示 preload 对应扩展，避免以错误解释继续处理 WAL |

## 参考


- [PostgreSQL 官方源码：rmgr.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/rmgr.c) —— 内建表构造、startup/cleanup 遍历与 custom 注册校验
- [PostgreSQL 官方源码：rmgr.h](https://github.com/postgres/postgres/blob/master/src/include/access/rmgr.h) —— `RmgrId` 宽度与内建/扩展 ID 范围
- [PostgreSQL Wiki：Custom WAL Resource Managers](https://wiki.postgresql.org/wiki/CustomWALResourceManagers) —— 扩展如何申请稳定的全局唯一 rmgr ID

- [PostgreSQL 官方文档：自定义 WAL 资源管理器](https://www.postgresql.org/docs/current/custom-rmgr.html)
- [PostgreSQL Wiki：Custom WAL Resource Managers](https://wiki.postgresql.org/wiki/CustomWALResourceManagers)
- [PostgreSQL 源码：rmgr.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/rmgr.c)
- [PostgreSQL 源码：rmgrlist.h](https://github.com/postgres/postgres/blob/master/src/include/access/rmgrlist.h)

## 与主核 / AI 的关系


暂无直接对应。

这是一张以协议值直接下标的函数表：等价于「用记录里的一个字节选择处理程序」。用列表文件 + 宏把「枚举」和「表」从同一份清单展开，是一种很值得借鉴的做法：编号、名字、回调、描述只要在清单里写一行，两边自动对齐，不可能出现「枚举加了但表里忘了」。

