---
project: sqlite
feature: connection-status-metrics
page_type: feature
schema_version: 2
refs:
  - path: src/status.c
    symbols: [sqlite3_status, sqlite3_db_status, sqlite3StatusUp, sqlite3StatusDown]
---

# 连接与全局状态统计

<figure class="wiki-viz" data-viz="sqlite-a06-connection-status-metrics" data-kind="flow-chart" data-title="SQLite 连接与全局状态统计：两层指标、两套维护方式"></figure>

## 一句话职责

想知道这个连接用了多少内存、页缓存命中了几次，调 sqlite3_db_status(db, SQLITE_DBSTATUS_CACHE_HIT, ...)；想知道整个进程的堆内存峰值，调 sqlite3_status(SQLITE_STATUS_MEMORY_USED, ...)。前者是连接级，后者是进程级 —— 两个函数、两套数据来源：库级维护两个数组（当前值 + 高水位），连接级是当场去问各个子系统。

场景一：诊断「内存为什么涨」。用 MEMORY_USED 的当前值与高水位比，高水位大幅高于当前说明出现过峰值；resetFlag=1 重置后再观察。

场景二：看缓存命中率。sqlite3_db_status 的 CACHE_HIT / CACHE_MISS 两个计数 —— 命中率低说明该加索引或调整 cache_size。

场景三：未决外键约束。DEFERRED_FKS 报告此刻还欠着的外键违例数 —— 它来自 db->nDeferredCons / nDeferredImmCons 两个计数器。

这一页讲三件事：两层指标与各自的存储（机制）、连接级怎么现算（实现）、以及并发与高水位的边界（取舍）。

`src/status.c` 提供两套对外的运行指标接口：`sqlite3_status()` / `sqlite3_status64()` 报告**进程级**指标（堆内存占用、单次分配上限、页缓存用量），`sqlite3_db_status()` / `sqlite3_db_status64()` 报告**单个连接级**指标（lookaside 槽位占用与命中、页缓存内存、模式内存、语句内存、缓存命中/未命中/写回、临时溢出字节、未决外键约束），两者都同时返回当前值与高水位，并支持把高水位重置回当前值。

## 先讲个场景

### 为什么要有两层统计

进程级的指标（堆内存总量、页缓存上限）由所有连接共享，只能有一份；连接级指标（lookaside 槽位、缓存命中数）属于某条连接，各记各的。两者混为一谈就没法回答「这条 SQL 花了多少」这类问题 —— db_status 的 STMT_USED 正是为此。

### 高水位为什么可以重置

高水位表示「历史最高的一次」，通常用来发现过的峰值。有了 resetFlag，观察者可以把它按回当前值，重新开始计峰 —— 这在监控循环里是标准做法：先读峰值，再重置，下一周期再读。

### 场景四：多个连接的监控

两个连接同时打开同一个数据库，各自调 sqlite3_db_status 读 CACHE_HIT —— 读到的是各自的命中数，互不干扰；但 sqlite3_status 读的 MEMORY_USED 是两个连接共享的进程级总量。互相对比、混用两种接口，就是这一页要讲清的两层结构。

### 场景五：STMT_USED 与大量预编译语句

一个连接里 prepare 了成千上万条语句，sqlite3_db_status 的 STMT_USED 会遍历 db->pVdbe 链表把每条语句的开销累加 —— 想要这条数字，就得付出一次遍历的代价。这也是「连接级指标当场计算」的直白体现。

## 数据结构长什么样

库级的存储是 status.c 里一个静态结构 sqlite3StatType：内含 nowValue[10] 与 mxValue[10] 两个数组，下标就是 SQLITE_STATUS_* 常量（0..9）。它用 SQLITE_WSD 修饰；定义 SQLITE_OMIT_WSD 时改由运行期分配的进程本地存储承载。元素的宽度随平台不同：SQLITE_PTRSIZE>4 时是 i64，否则 u32。

连接级的数据根本不在 status.c：sqlite3_db_status64 的 switch 逐个 case 去问子系统。LOOKASIDE_USED 问 db->lookaside（Lookaside 结构的 anStat[3]），CACHE_USED 问 Pager，SCHEMA_USED 问 db->aDb[i].pSchema，STMT_USED 遍历 db->pVdbe 链表，DEFERRED_FKS 取 db->nDeferredCons。

还有一张 statMutex[10] 表：标明每个指标由哪把互斥量保护，0 = 内存分配器锁、1 = 页缓存锁。

边界：本页讲统计接口本身；指标背后的内存与缓存机制各归各组（I 组页缓存、E 组 VDBE、F 组 B-tree）。

### sqlite3StatType 的布局

sqlite3StatType 里两个数组：nowValue[10] 是当前值、mxValue[10] 是历史最高。下标由 SQLITE_STATUS_* 常量给出，因此新增指标必须追加到末尾并同步扩大数组大小（数组长度由 sqlite3StatType 定义决定）—— 一个隐含的耦合：接口常量与结构体尺寸必须一起改。

### Lookaside 的 anStat[3]

连接级的 lookaside 计数在 Lookaside 结构上：anStat[0] 是已用槽位数，另外两个是命中数与 miss 数。db_status 的 LOOKASIDE_USED 直接读它 —— 这就是「连接级也有高水位来源」的一种：它用的是连接内自己记的计数器，而不是统一的数组。

### 输出参数的类型

sqlite3_status(int op, int *piCur, int *piHighWater, int resetFlag) 的输出是 int；sqlite3_status64 的输出是 sqlite3_int64*。连接级同理有 db_status 与 db_status64。64 位版本是给大内存值准备的：>2GB 的计数用 int 会溢出。

### 错误的 op 怎么办

如果 op 超出范围，函数不报错也不写入垃圾：sqlite3_stat_get 只在范围内用数组下标。有些实现版本会返回 SQLITE_ERROR 于越界 op；调用方不应依赖越界 op 的行为。

### 页缓存指标的两个大类

SQLITE_STATUS_PAGECACHE_USED（页缓存里已分配的页数）与 PAGECACHE_OVERFLOW（页缓存无法容纳、退而由普通堆内存分配的字节数）由 statMutex 都归给页缓存锁；PAGECACHE_SIZE 是页缓存用的总字节数，也由页缓存锁保护。这三个与内存分配器那组的区别是「加的是哪把锁」。

### 连接级指标的高水位从哪来

只有 lookaside 的 anStat[3] 算是连接内记的高水位（命中数与 miss 数）；多数 case 直接把高水位参数置 0。读出时 sqlite3_db_status 会把「当前值」与「高水位」分别写进调用方给的两个指针 —— 读到一个 0 高水位是正常的。

### 统计接口的签名约定

sqlite3_status(op, piCur, piHighWater, resetFlag) —— 三个输出参数：当前值、高水位、是否重置。sqlite3_db_status(db, op, piCur, piHighWater, resetFlag) 多一个 db 参数。两者都返回 SQLITE_OK 或错误码（例如 db 为空时返回 SQLITE_ERROR）。

## 一次操作里数据怎么变

一次 sqlite3_status64(op, piCur, piHighwater, resetFlag)：① 选锁 —— statMutex[op] 为非零就用 sqlite3Pcache1Mutex()，否则用 sqlite3MallocMutex()；② sqlite3_mutex_enter(pMutex)；③ 把 nowValue[op] 写进 *piCur、mxValue[op] 写进 *piHighwater；④ 若 resetFlag 非零，mxValue[op] = nowValue[op]；⑤ 解锁返回。

一次 sqlite3StatusUp(op, N)：在锁已持有的前提下，把 nowValue[op] 加 N，若超出 mxValue[op] 就把 mxValue[op] 设为新的 nowValue —— 高水位就是这样逐步「浮」上去的。sqlite3StatusDown 只减当前值。

一次 sqlite3_db_status64：进入 switch (op)，按 op 走到对应 case 现算（比如遍历 db->pVdbe 链表求 STMT_USED 的字节数），把结果写进输出参数；写到的「高水位」多半直接写 0 —— 连接级没有统一的高水位存储。

### 一次 StatusUp 与高水位的抬升

StatusUp(op,N)：nowValue[op] += N；若 nowValue[op] > mxValue[op]，mxValue[op] = nowValue[op]。这就是高水位单调不减的来源。StatusDown 只动 nowValue —— 因此当前值降下来后高水位保持不变，直到被显式重置。

### 一次 db_status 的 STMT_USED 计算

case SQLITE_DBSTATUS_STMT_USED：遍历 db->pVdbe 链表，对每个 Vdbe 加上 sizeof(Vdbe) 与它占用的动态内存；再把 vdbe 缓存里的语句也算上。结果写进 *pOut —— 这是个 O(语句数) 的计算，所以频繁调用要注意。

### 一次重置高水位的效果

sqlite3_status64(..., resetFlag=1)：读到当前值与高水位后，把 mxValue[op] 设为 nowValue[op]。之后的下一次 StatusUp 若超过它，新高水位才会出现。连接级的高水位本来就没存 —— 重置对它没意义（它没有可重置的东西）。

### 一次 MEMORY_USED 的记账

内存分配器每次 malloc 成功就 StatusUp(SQLITE_STATUS_MEMORY_USED, size)；free 时 StatusDown 同样大小。MALLOC_SIZE 记录单次分配的最大值（高水位）；MALLOC_COUNT 是当前存活分配的计数（每 malloc 加一、free 减一）。三者共用内存分配器锁，所以在分配器自己的锁里更新。

### 一次 db_status 的 SCHEMA_USED

case SQLITE_DBSTATUS_SCHEMA_USED：对 db->aDb[i].pSchema 里的每张表、每个索引、每个触发器，大致累加 sizeof(Table) + 相关内存；再算上模式字符串 etc. 这是一次遍历所有模式对象的开销 —— 若要反复读，记住它不便宜。

### 一次 PARSER_STACK 的记录

SQLITE_STATUS_PARSER_STACK 记录解析器栈的深度（高水位）。解析器（lempar.c）在每次进入一个语法规则时检查栈深度，超过就重分配 —— 这个指标就是「解析深度到过多少」的记录，用来评估语法树嵌套的代价。

### 一次 CACHE_WRITE 与 CACHE_SPILL

SQLITE_DBSTATUS_CACHE_WRITE 记录把页写回数据库文件的次数；CACHE_SPILL 记录缓存满时把脏页提前刷出去（spill）的次数。它们由 pager 在写回路径上更新 —— 这两个计数能回答「缓存压力有多大」。

## 边界与常见误解

不负责指标背后的子系统本身：页缓存、内存分配器、语句链表的生命周期各有页面。

边界：库级统计是进程全局的，多连接共享；连接级统计只统计一个连接。跨连接比较要同时调两层。

- 库级与连接级的区别

库级指标是进程全局的：两个连接同时看到同一个 MEMORY_USED。连接级只反映一条连接 —— 比如两个连接各自打开的语句，STMT_USED 各不相同。

- 三个已废弃的 scratch 指标

SQLITE_STATUS_SCRATCH_USED / SCRATCH_OVERFLOW / SCRATCH_SIZE 在头文件里标着 NOT USED —— 现代 SQLite 不再有 scratch 缓冲池（老版本为排序与临时结果保留的固定内存池已取消）。它们的下标还留着，但读数永远是 0。

- 并发：读要拿锁

库级统计的读也加锁（选 statMutex 指示的那把），所以 sqlite3_status 是线程安全的 —— 但返回的是加锁瞬间的快照，不是「稳定值」。

- 统计不等于性能分析

这些计数器是粗粒度的运行指标，不是 CPU profiler。想定位「哪儿慢」要用 TIMER 之类工具或 EXPLAIN。

### 已弃用的 scratch 缓冲池

SQLite 旧版有个固定大小的 scratch 缓冲池（给排序与临时结果用）；三个 SCRATCH_* 指标就是为它准备的。现在池没了，读数恒 0，但下标还占着位置。

## 机制是什么

SQLite 把「运行状态」拆成两层，每层的存储位置、并发保护方式、取值来源都不同：

- **库级（global）**：状态向量 `sqlite3Stat` 是一份进程内唯一的静态结构（`src/status.c` 里 `static SQLITE_WSD struct sqlite3StatType sqlite3Stat`），内含 `nowValue[10]` 与 `mxValue[10]` 两个长度为 10 的数组。数组长度由 `sqlite3StatType` 的定义决定，而 `nowValue` 的下标空间被 `SQLITE_STATUS_*` 常量占满：`SQLITE_STATUS_MEMORY_USED` 为 0、`SQLITE_STATUS_PAGECACHE_USED` 为 1、`SQLITE_STATUS_PAGECACHE_OVERFLOW` 为 2、`SQLITE_STATUS_SCRATCH_USED` 为 3、`SQLITE_STATUS_SCRATCH_OVERFLOW` 为 4、`SQLITE_STATUS_MALLOC_SIZE` 为 5、`SQLITE_STATUS_PARSER_STACK` 为 6、`SQLITE_STATUS_PAGECACHE_SIZE` 为 7、`SQLITE_STATUS_SCRATCH_SIZE` 为 8、`SQLITE_STATUS_MALLOC_COUNT` 为 9（常量定义在 `src/sqlite.h.in`）。其中 `SQLITE_STATUS_SCRATCH_USED`、`SQLITE_STATUS_SCRATCH_OVERFLOW`、`SQLITE_STATUS_SCRATCH_SIZE` 三个在头文件里被标注为 `NOT USED`，对应官方文档中的 `No longer used`。
- **连接级（db）**：数据不在 `status.c` 里维护，而是现算。`sqlite3_db_status64()` 在一个 `switch (op)` 里逐个 case 去问对应的子系统：lookaside 问 `db->lookaside`，页缓存问 Pager，模式内存问 `db->aDb[i].pSchema`，语句内存问 `db->pVdbe` 链表，未决外键问 `db->nDeferredImmCons` / `db->nDeferredCons`。

两个层级共用同一套「当前值 + 高水位 + 可重置」的语义，但实现方式完全相反：库级是真维护两个数组（`sqlite3StatusUp()` 负责同时维护当前值与高水位），连接级是**当场计算**当前值，高水位要么来自连接内自己记的计数器（lookaside 的 `anStat[3]`），要么直接写成 0。

`SQLITE_DBSTATUS_*` 常量取值为：`SQLITE_DBSTATUS_LOOKASIDE_USED` 为 0、`SQLITE_DBSTATUS_CACHE_USED` 为 1、`SQLITE_DBSTATUS_SCHEMA_USED` 为 2、`SQLITE_DBSTATUS_STMT_USED` 为 3、`SQLITE_DBSTATUS_LOOKASIDE_HIT` 为 4、`SQLITE_DBSTATUS_LOOKASIDE_MISS_SIZE` 为 5、`SQLITE_DBSTATUS_LOOKASIDE_MISS_FULL` 为 6、`SQLITE_DBSTATUS_CACHE_HIT` 为 7、`SQLITE_DBSTATUS_CACHE_MISS` 为 8、`SQLITE_DBSTATUS_CACHE_WRITE` 为 9、`SQLITE_DBSTATUS_DEFERRED_FKS` 为 10、`SQLITE_DBSTATUS_CACHE_USED_SHARED` 为 11、`SQLITE_DBSTATUS_CACHE_SPILL` 为 12、`SQLITE_DBSTATUS_TEMPBUF_SPILL` 为 13，头文件里 `SQLITE_DBSTATUS_MAX` 取 13，注释为 `Largest defined DBSTATUS`。

## 怎么实现的

### 状态向量的存放与 WSD 兜底

`src/status.c` 用 `SQLITE_WSD` 修饰 `sqlite3Stat`，并用 `wsdStat` / `wsdStatInit` 两个宏做编译期分派：

- 未定义 `SQLITE_OMIT_WSD` 时，`wsdStat` 直接展开成静态变量 `sqlite3Stat`，`wsdStatInit` 展开为空。
- 定义了 `SQLITE_OMIT_WSD`（目标平台不支持可写静态数据）时，`wsdStatInit` 展开成 `sqlite3StatType *x = &GLOBAL(sqlite3StatType,sqlite3Stat)`，把状态向量挪到运行期分配的进程本地存储里。

计数值本身的宽度也随平台变化：`src/status.c` 里 `SQLITE_PTRSIZE>4` 时 `sqlite3StatValueType` 取 `sqlite3_int64`，否则取 `u32`。这个 typedef 直接决定 `nowValue` / `mxValue` 的元素宽度。

### 并发保护：按指标归属选锁

`src/status.c` 里有一张静态表 `statMutex[10]`，每个元素标明该指标由哪把互斥量保护：值为 0 表示由内存分配器互斥量（`sqlite3MallocMutex()`）保护，值为 1 表示由页缓存互斥量（`sqlite3Pcache1Mutex()`）保护。表的内容依次是：内存已用量为 0、页缓存已用页数为 1、页缓存溢出字节数为 1、scratch 已用量为 0、scratch 溢出量为 0、单次分配大小为 0、解析器栈深度为 0、页缓存分配大小为 1、scratch 大小为 0、malloc 计数为 0。

所有读写的入口都用同一个模式选锁：`sqlite3StatusValue()`、`sqlite3StatusUp()`、`sqlite3StatusDown()`、`sqlite3StatusHighwater()` 四者都在 `assert()` 里检查 `sqlite3_mutex_held(statMutex[op] ? sqlite3Pcache1Mutex() : sqlite3MallocMutex())`；而 `sqlite3_status64()` 是自己显式加锁——它先算出 `pMutex = statMutex[op] ? sqlite3Pcache1Mutex() : sqlite3MallocMutex()`，再 `sqlite3_mutex_enter(pMutex)` 读出 `nowValue[op]` 与 `mxValue[op]`，若 `resetFlag` 非零则把 `mxValue[op]` 改写为 `nowValue[op]`，最后 `sqlite3_mutex_leave(pMutex)`。函数末尾有 `(void)pMutex;` 一行，注释写明用途是 `Prevent warning when SQLITE_THREADSAFE=0`。

### sqlite3StatusUp() 与 sqlite3StatusDown()：唯一的写入点

`sqlite3StatusUp(int op, int N)` 的函数体：先 `assert( op>=0 && op<ArraySize(wsdStat.nowValue) )` 与 `assert( op>=0 && op<ArraySize(statMutex) )`，再做持锁断言；随后 `wsdStat.nowValue[op] += N;`，然后 `if( wsdStat.nowValue[op]>wsdStat.mxValue[op] ) wsdStat.mxValue[op] = wsdStat.nowValue[op];`。也就是说**只有上升时才动高水位**。

`sqlite3StatusDown(int op, int N)` 的函数体：先 `assert( N>=0 )`（下降量必须非负），再做与 `sqlite3StatusUp()` 相同的 op 范围断言与持锁断言，最后只做 `wsdStat.nowValue[op] -= N;`——**高水位保持不变**。源码注释写明了这条规则：`The StatusDown() routine lowers the current value by N. The highwater mark is unchanged.`

这两个函数是全局状态唯一的写入口，实际调用方只有两处：

- `src/malloc.c` 的 `mallocWithAlarm()`：分配成功后按 `nFull = sqlite3MallocSize(p)` 调 `sqlite3StatusUp(SQLITE_STATUS_MEMORY_USED, nFull)`，并调 `sqlite3StatusUp(SQLITE_STATUS_MALLOC_COUNT, 1)`。`src/malloc.c` 的 `sqlite3_free()` 释放时对应地调 `sqlite3StatusDown(SQLITE_STATUS_MEMORY_USED, sqlite3MallocSize(p))` 与 `sqlite3StatusDown(SQLITE_STATUS_MALLOC_COUNT, 1)`。`src/malloc.c` 的 realloc 路径在新旧尺寸不等时调 `sqlite3StatusUp(SQLITE_STATUS_MEMORY_USED, nNew-nOld)`，其中 `nNew` 取 `sqlite3MallocSize(pNew)`、`nOld` 取 `sqlite3MallocSize(pOld)`。
- `src/pcache1.c` 的 `pcache1Alloc()`：从静态页缓存缓冲区取到槽位时调 `sqlite3StatusUp(SQLITE_STATUS_PAGECACHE_USED, 1)`；回退到 `sqlite3Malloc()` 时调 `sqlite3StatusUp(SQLITE_STATUS_PAGECACHE_OVERFLOW, sz)`，其中 `sz` 取 `sqlite3MallocSize(p)`。`src/pcache1.c` 的 `pcache1Free()` 释放槽位时调 `sqlite3StatusDown(SQLITE_STATUS_PAGECACHE_USED, 1)`，释放溢出的堆内存时调 `sqlite3StatusDown(SQLITE_STATUS_PAGECACHE_OVERFLOW, nFreed)`，其中 `nFreed` 取 `sqlite3MallocSize(p)`。

注意这些调用点全部被 `sqlite3GlobalConfig.bMemstat` 或 `SQLITE_DISABLE_PAGECACHE_OVERFLOW_STATS` 之类的编译开关包住（例如 `src/malloc.c` 的 `sqlite3Malloc()` 只在 `sqlite3GlobalConfig.bMemstat` 为真时才走 `mallocWithAlarm()` 路径，否则直接调 `sqlite3GlobalConfig.m.xMalloc()`），所以统计的开关本身就决定了这些计数器是否被维护。

### 高水位的另两种来源

`sqlite3StatusHighwater(int op, int X)` 是第三个写入口，只改高水位不改当前值：函数体先 `assert( X>=0 )`，把 `X` 转成 `sqlite3StatValueType newValue`，然后断言 `op` 只能是 `SQLITE_STATUS_MALLOC_SIZE`、`SQLITE_STATUS_PAGECACHE_SIZE`、`SQLITE_STATUS_PARSER_STACK` 三者之一，最后 `if( newValue>wsdStat.mxValue[op] ) wsdStat.mxValue[op] = newValue;`。

三个真实调用方分别是：

- `src/malloc.c` 的 `mallocWithAlarm()` 在 `sqlite3GlobalConfig.m.xRoundup(n)` 之后调 `sqlite3StatusHighwater(SQLITE_STATUS_MALLOC_SIZE, n)`，记录的是**用户请求的原始大小** `n` 而不是对齐后的 `nFull`；`src/malloc.c` 的 realloc 路径同样调 `sqlite3StatusHighwater(SQLITE_STATUS_MALLOC_SIZE, (int)nBytes)`。
- `src/pcache1.c` 的 `pcache1Alloc()` 在两条路径上都调 `sqlite3StatusHighwater(SQLITE_STATUS_PAGECACHE_SIZE, nByte)`，记录交给页缓存分配器的请求字节数。
- `src/tokenize.c` 在解析器栈增长时调 `sqlite3StatusHighwater(SQLITE_STATUS_PARSER_STACK, ...)`，记录最深解析栈深度。

### 读取入口与错误分支

`sqlite3_status64(int op, sqlite3_int64 *pCurrent, sqlite3_int64 *pHighwater, int resetFlag)` 的错误分支：先 `if( op<0 || op>=ArraySize(wsdStat.nowValue) ) return SQLITE_MISUSE_BKPT;`——越界直接返回 misuse 错误码，不碰任何状态。在 `SQLITE_ENABLE_API_ARMOR` 编译下还有 `if( pCurrent==0 || pHighwater==0 ) return SQLITE_MISUSE_BKPT;`。成功路径返回 `SQLITE_OK`。

`sqlite3_status()` 是 32 位薄壳：先在 `SQLITE_ENABLE_API_ARMOR` 下做同样的空指针检查，然后调 `sqlite3_status64(op, &iCur, &iHwtr, resetFlag)`，只在 `rc==0` 时才把 64 位值转成 `int` 写回 `*pCurrent` 与 `*pHighwater`，最后返回 `rc`。转换是直接强转 `(int)iCur`，不截位。

### 连接级：sqlite3_db_status64() 的逐项实现

`sqlite3_db_status64()` 先取 `db->mutex`（`sqlite3_mutex_enter(db->mutex)`），在 `SQLITE_ENABLE_API_ARMOR` 下还会做 `sqlite3SafetyCheckOk(db)` 检查，然后进入 `switch( op )`，末尾统一 `sqlite3_mutex_leave(db->mutex)` 并返回 `rc`。默认分支 `default: { rc = SQLITE_ERROR; }`，即未知动词返回 `SQLITE_ERROR`。

各分支的实测行为：

- **`SQLITE_DBSTATUS_LOOKASIDE_USED`**：调 `sqlite3LookasideUsed(db, &H)` 取当前值，`*pHighwtr` 写 `H`。`sqlite3LookasideUsed()` 的函数体用 `countLookasideSlots()` 分别数出 `db->lookaside.pInit` 与 `db->lookaside.pFree` 两个链表的长度（`countLookasideSlots()` 就是一条 `while( p ){ p = p->pNext; cnt++; }` 的链表遍历），在 `SQLITE_OMIT_TWOSIZE_LOOKASIDE` 未定义时再加上 `pSmallInit` 与 `pSmallFree` 两段；返回值是 `db->lookaside.nSlot - (nInit+nFree)`，高水位是 `db->lookaside.nSlot - nInit`。函数内断言 `db->lookaside.nSlot >= nInit+nFree`。`resetFlag` 非零时，把 `pFree` 链表尾接到 `pInit` 链表头上（`p->pNext = db->lookaside.pInit; db->lookaside.pInit = db->lookaside.pFree; db->lookaside.pFree = 0;`），小链表同样处理一次——即把所有空闲槽位「退还」为未使用状态。
- **`SQLITE_DBSTATUS_LOOKASIDE_HIT` / `_MISS_SIZE` / `_MISS_FULL`**：这三个动词在源码里靠 `op - SQLITE_DBSTATUS_LOOKASIDE_HIT` 的偏移取 `db->lookaside.anStat[]` 数组，函数里有 `assert( (op-SQLITE_DBSTATUS_LOOKASIDE_HIT)>=0 )` 与 `assert( (op-SQLITE_DBSTATUS_LOOKASIDE_HIT)<3 )` 守住边界。`anStat` 在 `src/sqliteInt.h` 里被注释为 `0: hits. 1: size misses. 2: full misses`。这三个分支里 `*pCurrent` 被写成 0，值只经 `*pHighwtr` 输出；`resetFlag` 非零时把对应的 `anStat` 项清零。三个 `anStat` 计数点的埋设位置在 `src/malloc.c` 的 `sqlite3DbMallocRawNN()`：请求大小 `n>db->lookaside.sz` 时 `db->lookaside.anStat[1]++`；从小池或大池取到槽位时 `db->lookaside.anStat[0]++`；两条链表都空、走 `dbMallocRawFinish()` 兜底时 `db->lookaside.anStat[2]++`。
- **`SQLITE_DBSTATUS_CACHE_USED` / `_CACHE_USED_SHARED`**：遍历 `i` 从 0 到 `db->nDb`，对每个非空的 `db->aDb[i].pBt` 取 `sqlite3BtreePager(pBt)` 得到 Pager，调 `sqlite3PagerMemUsed(pPager)` 累加。`_CACHE_USED_SHARED` 分支额外把每个 Pager 的数值除以 `sqlite3BtreeConnectionCount(pBt)`——按连接数摊分共享缓存的内存。整段被 `sqlite3BtreeEnterAll(db)` / `sqlite3BtreeLeaveAll(db)` 包住。这两个分支的 `*pHighwtr` 被写成 0，源码注释明确写 `The highwater mark is meaningless and is returned as zero`。
- **`SQLITE_DBSTATUS_SCHEMA_USED`**：函数体先置 `db->pnBytesFreed = &nByte`，把 `db->lookaside.pEnd` 临时挪到 `db->lookaside.pStart`（`assert( db->lookaside.pEnd==db->lookaside.pTrueEnd )` 守着前置条件），遍历 `db->nDb` 个 schema，把 `tblHash` / `trigHash` / `idxHash` / `fkeyHash` 四个哈希表的元素个数乘以 `sqlite3GlobalConfig.m.xRoundup(sizeof(HashElem))` 累加，再加四个哈希表自身 `sqlite3_msize()` 的开销；随后遍历 `trigHash` 调 `sqlite3DeleteTrigger()`、遍历 `tblHash` 调 `sqlite3DeleteTable()`，靠 `db->pnBytesFreed` 这个计数器把释放的字节数累加起来。收尾时把 `db->pnBytesFreed` 置 0、`db->lookaside.pEnd` 还原成 `db->lookaside.pTrueEnd`。`*pHighwtr` 写成 0。
- **`SQLITE_DBSTATUS_STMT_USED`**：同样借 `db->pnBytesFreed` 与 `db->lookaside.pEnd` 的挪位，遍历 `db->pVdbe` 链表（`pVdbe=db->pVdbe; pVdbe; pVdbe=pVdbe->pVNext`）逐个调 `sqlite3VdbeDelete(pVdbe)`，把释放的字节数累加到 `nByte`。`*pHighwtr` 写成 0。
- **`SQLITE_DBSTATUS_CACHE_HIT` / `_CACHE_MISS` / `_CACHE_WRITE` / `_CACHE_SPILL`**：`SQLITE_DBSTATUS_CACHE_SPILL` 的处理方式是 `op = SQLITE_DBSTATUS_CACHE_WRITE+1;` 然后 `deliberate_fall_through` 落到后面三个 case。函数里有 `assert( SQLITE_DBSTATUS_CACHE_MISS==SQLITE_DBSTATUS_CACHE_HIT+1 );` 与 `assert( SQLITE_DBSTATUS_CACHE_WRITE==SQLITE_DBSTATUS_CACHE_HIT+2 );`。遍历 `db->nDb`，对每个有 `pBt` 的连接调 `sqlite3PagerCacheStat(pPager, op, resetFlag, &nRet)` 累加进 `nRet`。`src/pager.c` 的 `sqlite3PagerCacheStat()` 里先 `eStat -= SQLITE_DBSTATUS_CACHE_HIT;` 再 `*pnVal += pPager->aStat[eStat];`，`reset` 非零时 `pPager->aStat[eStat] = 0;`。`SQLITE_DBSTATUS_CACHE_SPILL` 之所以要用 `CACHE_WRITE+1` 而不是独立下标，源码注释写明 `The _SPILL case is not contiguous because it was added later.`，且 `src/pager.c` 的 `sqlite3PagerCacheStat()` 用 `assert( PAGER_STAT_HIT==0 && PAGER_STAT_MISS==1 && PAGER_STAT_WRITE==2 && PAGER_STAT_SPILL==3 )` 保证映射关系。这组分支的 `*pHighwtr` 写成 0。
- **`SQLITE_DBSTATUS_TEMPBUF_SPILL`**：只取 `db->aDb[1].pBt`（临时库）的 Pager，调 `sqlite3PagerCacheStat(pPager, SQLITE_DBSTATUS_CACHE_WRITE, resetFlag, &nRet)`，再 `nRet *= sqlite3BtreeGetPageSize(db->aDb[1].pBt)` 把写次数折成字节数；然后加上 `db->nSpill`；`resetFlag` 非零时 `db->nSpill = 0`。`db->nSpill` 在 `src/sqliteInt.h` 里注释为 `TEMP content spilled to disk`，`src/vdbesort.c` 里做外部排序溢出的任务会 `db->nSpill += pSorter->aTask[ii].nSpill;`。`*pHighwtr` 写成 0。
- **`SQLITE_DBSTATUS_DEFERRED_FKS`**：`*pCurrent = db->nDeferredImmCons>0 || db->nDeferredCons>0;`，即只回「有/没有」一个布尔量；`*pHighwtr` 写成 0。

`sqlite3_db_status()` 是 32 位薄壳，调 `sqlite3_db_status64()` 后在 `rc==0` 时写回 `*pCurrent = C & 0x7fffffff;` 与 `*pHighwtr = H & 0x7fffffff;`。`& 0x7fffffff` 是显式掩码而不是截断，这一点与 `sqlite3_status()` 的直接强转不同。

### 谁会真正调用这些接口

`src/shell.c.in` 的命令行外壳是真实调用方：它用 `sqlite3_status64(iStatusCtrl, &iCur, &iHiwtr, bReset)` 查全局指标，并用 `sqlite3_db_status(db, SQLITE_DBSTATUS_LOOKASIDE_USED, ...)`、`SQLITE_DBSTATUS_LOOKASIDE_HIT`、`SQLITE_DBSTATUS_LOOKASIDE_MISS_SIZE`、`SQLITE_DBSTATUS_LOOKASIDE_MISS_FULL`、`SQLITE_DBSTATUS_CACHE_USED`、`SQLITE_DBSTATUS_CACHE_HIT`、`SQLITE_DBSTATUS_CACHE_MISS`、`SQLITE_DBSTATUS_CACHE_WRITE`、`SQLITE_DBSTATUS_CACHE_SPILL`、`SQLITE_DBSTATUS_SCHEMA_USED`、`SQLITE_DBSTATUS_STMT_USED` 查连接级指标，用 `sqlite3_db_status64(db, SQLITE_DBSTATUS_TEMPBUF_SPILL, ...)` 查临时溢出字节。

库内部还有两处读取全局指标的内部调用方：

- `src/malloc.c` 的 `sqlite3_memory_used()` 调 `sqlite3_status64(SQLITE_STATUS_MEMORY_USED, &res, &mx, 0)` 并返回 `res`；`src/malloc.c` 的 `sqlite3_memory_highwater(int resetFlag)` 调 `sqlite3_status64(SQLITE_STATUS_MEMORY_USED, &res, &mx, resetFlag)` 并返回 `mx`。
- `src/malloc.c` 的 `mallocWithAlarm()` 在 `mem0.alarmThreshold>0` 时用 `sqlite3StatusValue(SQLITE_STATUS_MEMORY_USED)` 读当前已用内存，与 `mem0.alarmThreshold` 比较决定是否触发 `sqlite3MallocAlarm()`；`src/malloc.c` 的 `sqlite3_soft_heap_limit64()` 同样用 `sqlite3StatusValue(SQLITE_STATUS_MEMORY_USED)` 计算超出量，再调 `sqlite3_release_memory()` 归还。`src/malloc.c` 的 realloc 路径也用 `sqlite3StatusValue(SQLITE_STATUS_MEMORY_USED)` 与 `mem0.hardLimit` 比较来判断是否拒绝扩容。

`src/loadext.c` 把 `sqlite3_status`、`sqlite3_status64`、`sqlite3_db_status`、`sqlite3_db_status64` 一并放进扩展 API 表，`src/sqlite3ext.h` 用 `#define sqlite3_status sqlite3_api->status` 等宏把它们重定向到该表，使扩展也能调用同一套实现。

## 关键取舍

**库级状态维护「当前值 + 高水位」两个数组，连接级只算当前值。** 这是本模块最核心的分工。库级指标（内存、页缓存）是持续累加的，写入点分散在 `src/malloc.c` 与 `src/pcache1.c`，所以必须在写入时就顺手维护高水位；连接级指标（模式内存、语句内存、缓存用量）全都可以当场遍历结构体算出来，不需要额外记账，代价是这些分支的高水位一律返回 0——官方文档也确认了这一点，例如 `SQLITE_DBSTATUS_CACHE_USED` 与 `SQLITE_DBSTATUS_SCHEMA_USED` 的 highwater 标为 `always 0`。

**连接级的「内存用量」用「释放掉再量」的方式得到精确值。** `SQLITE_DBSTATUS_SCHEMA_USED` 与 `SQLITE_DBSTATUS_STMT_USED` 的实现是把 `db->pnBytesFreed` 指向一个局部计数器，然后真的调 `sqlite3DeleteTrigger()` / `sqlite3DeleteTable()` / `sqlite3VdbeDelete()` 把对象释放掉，让释放路径把字节数累加到计数器里。这不是估算，是「先拆了再量」。同一手法也用来做高水位：lookaside 的高水位用 `db->lookaside.nSlot - nInit` 得到，即「总槽位数减去从未使用过的槽位数」，`src/sqliteInt.h` 里 `Lookaside` 结构体的注释解释了这套双链表设计的用意：`This dual-list allows use to compute a high-water mark - the maximum number of allocations outstanding at any point in the past`。

**32 位接口对高位做掩码而不是截断。** `sqlite3_db_status()` 用 `& 0x7fffffff` 保证结果非负，官方文档说明这是为了在超过 2,147,483,647 时「truncate the value」，而 `sqlite3_db_status64()` 返回完整值。相比之下 `sqlite3_status()` 用的是直接强转 `(int)iCur`，官方文档对它的措辞是「the values returned by sqlite3_status() are undefined」——库级接口在数值过大时不做保证。

**每个指标绑定一把互斥量，而不是全局一把锁。** `statMutex` 表把页缓存类指标（页缓存已用页数、页缓存溢出字节、页缓存分配大小）绑到 `sqlite3Pcache1Mutex()`，其余绑到 `sqlite3MallocMutex()`。这样页缓存的计数不会去争内存分配器的锁。代价是读接口必须先查表再取锁，多一次间接。

**下降不回收高水位。** `sqlite3StatusDown()` 只改 `nowValue`，函数体里没有任何碰 `mxValue` 的语句。这让高水位真正表示「历史峰值」而不是「近期的低水位反弹」。

**未使用的常量位保留而不重排。** `SQLITE_STATUS_SCRATCH_USED` / `_SCRATCH_OVERFLOW` / `_SCRATCH_SIZE` 三个下标被占用但不再使用，头文件里用 `NOT USED` 标注。保留空位意味着 `statMutex` 表的顺序与 `SQLITE_STATUS_*` 常量一一对应，代价是表里有三个永远为 0 的条目。

**高水位只在「显式重置」时回落，不随当前值自动回落。** `sqlite3_status64()` 与 `sqlite3_db_status64()` 里 `resetFlag` 非零时才把高水位改写为当前值。这让「采集峰值」与「重置基线」成为调用方显式控制的两个动作，而不是隐式行为。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| src/status.c | `sqlite3_status` | 32 位库级状态查询薄壳：调 `sqlite3_status64()`，成功时把 64 位值强转回 `int` 写回 |
| src/status.c | `sqlite3_status64` | 库级状态查询：op 越界返回 `SQLITE_MISUSE_BKPT`，按 `statMutex` 选锁读写 `nowValue` / `mxValue`，`resetFlag` 非零时把高水位压回当前值 |
| src/status.c | `sqlite3_db_status` | 32 位连接级状态查询薄壳：调 `sqlite3_db_status64()`，写回时用 `& 0x7fffffff` 掩码 |
| src/status.c | `sqlite3_db_status64` | 连接级状态查询：`switch(op)` 分派到 lookaside / 页缓存 / 模式 / 语句 / 缓存计数 / 临时溢出 / 未决外键各分支，未知动词落到 `default` 返回 `SQLITE_ERROR` |
| src/status.c | `sqlite3StatusUp` | 库级当前值与高水位的唯一上升写入口：`nowValue[op] += N`，超过高水位时同步抬升高水位 |
| src/status.c | `sqlite3StatusDown` | 库级当前值的下降写入口：`nowValue[op] -= N`，不动高水位；`N` 必须非负 |
| src/status.c | `sqlite3StatusValue` | 读库级当前值，调用方必须已持有对应互斥量 |
| src/status.c | `sqlite3StatusHighwater` | 只抬升高水位不改当前值，允许的 op 仅 `SQLITE_STATUS_MALLOC_SIZE` / `SQLITE_STATUS_PAGECACHE_SIZE` / `SQLITE_STATUS_PARSER_STACK` |
| src/status.c | `sqlite3LookasideUsed` | 统计 lookaside 当前占用槽位数与历史高水位，四个链表按 `SQLITE_OMIT_TWOSIZE_LOOKASIDE` 条件增减 |
| src/status.c | `countLookasideSlots` | 遍历 lookaside 链表统计节点数，`sqlite3LookasideUsed()` 的辅助函数 |
| src/status.c | `statMutex` | 静态互斥量归属表，逐个 `SQLITE_STATUS_*` 下标标注由内存分配器锁还是页缓存锁保护 |
| src/status.c | `sqlite3Stat` | 库级状态向量：`nowValue[10]` 与 `mxValue[10]`，元素类型由 `SQLITE_PTRSIZE>4` 决定取 `sqlite3_int64` 还是 `u32` |
| src/malloc.c | `mallocWithAlarm` | `sqlite3StatusUp(SQLITE_STATUS_MEMORY_USED, ...)` 与 `sqlite3StatusUp(SQLITE_STATUS_MALLOC_COUNT, 1)` 的埋设点，并用 `sqlite3StatusValue()` 读当前用量比对 `mem0.alarmThreshold` |
| src/malloc.c | `sqlite3_free` | 对应地调 `sqlite3StatusDown(SQLITE_STATUS_MEMORY_USED, ...)` 与 `sqlite3StatusDown(SQLITE_STATUS_MALLOC_COUNT, 1)` |
| src/malloc.c | `sqlite3_soft_heap_limit64` | 用 `sqlite3StatusValue(SQLITE_STATUS_MEMORY_USED)` 计算超限量，再调 `sqlite3_release_memory()` 归还 |
| src/malloc.c | `sqlite3_memory_used` / `sqlite3_memory_highwater` | 分别通过 `sqlite3_status64()` 取 `SQLITE_STATUS_MEMORY_USED` 的当前值与高水位 |
| src/malloc.c | `sqlite3DbMallocRawNN` | lookaside 三个命中计数的埋设点：超出 `db->lookaside.sz` 计 size miss，取到槽位计 hit，双链表都空计 full miss |
| src/pcache1.c | `pcache1Alloc` | 埋设 `SQLITE_STATUS_PAGECACHE_USED` 与 `SQLITE_STATUS_PAGECACHE_OVERFLOW` 的上升计数，并调 `sqlite3StatusHighwater()` 记录页缓存分配大小 |
| src/pcache1.c | `pcache1Free` | 对应地调 `sqlite3StatusDown()` 归还页缓存已用页数与溢出字节 |
| src/pager.c | `sqlite3PagerCacheStat` | 按 `eStat - SQLITE_DBSTATUS_CACHE_HIT` 映射到 `pPager->aStat[]`，累加或按 `reset` 清零 |
| src/pager.c | `sqlite3PagerMemUsed` | `SQLITE_DBSTATUS_CACHE_USED` 的数据来源：按单页开销乘页数再加 Pager 自身大小 |
| src/btree.c | `sqlite3BtreeConnectionCount` | `SQLITE_DBSTATUS_CACHE_USED_SHARED` 用它把共享缓存内存按连接数摊分 |
| src/btree.c | `sqlite3BtreeGetPageSize` | `SQLITE_DBSTATUS_TEMPBUF_SPILL` 用它把写次数折成字节数 |
| src/tokenize.c | `sqlite3StatusHighwater` 调用点 | 记录最深解析器栈深度到 `SQLITE_STATUS_PARSER_STACK` |
| src/sqliteInt.h | `Lookaside` | lookaside 状态结构：`anStat[3]` 注释为 `0: hits. 1: size misses. 2: full misses`，`nSlot` 为已分配槽位总数 |
| src/sqlite.h.in | `SQLITE_STATUS_*` | 库级状态常量，取值 0 到 9，其中三个 scratch 常量标注 `NOT USED` |
| src/sqlite.h.in | `SQLITE_DBSTATUS_*` | 连接级状态常量，取值 0 到 13，`SQLITE_DBSTATUS_MAX` 取 13 |

## 与主核 / AI 的关系

**架构推论：** 主核（`engine/db/`）的分层规范要求 L0 common 之下每层只允许向下依赖。若主核也要暴露运行指标，最自然的做法是仿照 SQLite 拆成「库级指标（进程唯一状态向量 + 高水位）」与「连接级指标（当场遍历连接对象计算）」两层，并让库级写入点只落在内存分配层与页缓存层这两处。若把指标散落到各层自己维护，主核的 L2/L3 层就会直接依赖统计模块，违反依赖方向约束。

**架构推论：** SQLite 这套「按指标绑定互斥量」的表驱动做法，对主核的直接启示是：指标不是无成本的可观测点。`src/status.c` 里 `sqlite3StatusUp()` 的 `assert()` 明确要求调用方已持有对应互斥量，说明「埋一个计数点」等于「把该点的锁语义也定下来」。主核若要加埋点，必须同时把该点归入某一层的锁域，而不是在任意位置随手加一个全局计数器。

**架构推论：** 主核的嵌入式 SDK（`engine/src/sdk/`）只依赖 SQLite 一个外部库。若 SDK 想把 SQLite 的指标暴露给自己的使用者，可直接复用 `sqlite3_status64()` / `sqlite3_db_status64()` 这对 64 位接口——它们不截断，官方文档明确说明 `sqlite3_db_status()` 在值超过 2,147,483,647 时会截断而 `sqlite3_db_status64()` 返回完整值。在嵌入式场景下，SDK 用 32 位变体读大数值会静默丢数据。

**架构推论：** SQLite 的连接级内存指标是「释放后测量」而非「估算」（`SQLITE_DBSTATUS_SCHEMA_USED` / `_STMT_USED` 走 `db->pnBytesFreed` 计数器实测）。这对主核的含义是：如果主核想给出「模式占多少内存」这类精确数字，代价是必须支持一次可回收的遍历。主核若改用「按对象数乘平均大小」的估算路径，则必须显式声明该数字是估算值，不能与 SQLite 的语义混同。

## 参考

- [sqlite3_status — sqlite.org C 接口文档](https://sqlite.org/c3ref/status.html)：`sqlite3_status()` / `sqlite3_status64()` 的官方语义，以及各 `SQLITE_STATUS_*` 参数的说明（`SCRATCH_*` 标注为 `No longer used`）。
- [sqlite3_db_status — sqlite.org C 接口文档](https://sqlite.org/c3ref/db_status.html)：`sqlite3_db_status()` / `sqlite3_db_status64()` 的官方语义与各 `SQLITE_DBSTATUS_*` 选项的说明，含 highwater 恒为 0 的说明。
- [sqlite/sqlite 仓库 src/status.c — GitHub 源码页](https://github.com/sqlite/sqlite/blob/master/src/status.c)：`sqlite3_status()`、`sqlite3_db_status()`、`sqlite3StatusUp()`、`sqlite3StatusDown()` 的实现原文。
- [sqlite/sqlite 仓库 src/malloc.c — GitHub 源码页](https://github.com/sqlite/sqlite/blob/master/src/malloc.c)：`sqlite3StatusUp()` / `sqlite3StatusDown()` / `sqlite3StatusValue()` / `sqlite3StatusHighwater()` 的埋设点与堆告警逻辑。
- [sqlite/sqlite 仓库 src/pcache1.c — GitHub 源码页](https://github.com/sqlite/sqlite/blob/master/src/pcache1.c)：页缓存已用页数与溢出字节的计数点，以及静态页缓存缓冲区耗尽时回退到 `sqlite3Malloc()` 的路径。
- [sqlite.org Fossil 源码树 src/status.c](https://sqlite.org/src/doc/trunk/src/status.c)：SQLite 官方 Fossil 仓库中 `src/status.c` 的在线浏览版。
