---
project: sqlite
feature: memory-allocator
page_type: feature
schema_version: 2
refs:
  - path: src/malloc.c
    symbols: [sqlite3MallocInit, sqlite3MallocSize, sqlite3DbMallocSize, sqlite3HeapNearlyFull, sqlite3_soft_heap_limit64, sqlite3_hard_heap_limit64]
---

# 内存分配器

<figure class="wiki-viz" data-viz="sqlite-j03-memory-allocator" data-kind="flow-chart" data-title="SQLite 内存分配器：策略层、软硬上限与压力信号"></figure>

## 一句话职责

给全库提供统一的内存申请封装：把每次申请的尺寸记账到 `SQLITE_STATUS_MEMORY_USED` / `SQLITE_STATUS_MALLOC_COUNT` 统计里，并依据软/硬堆上限在临界点主动释放页缓存或直接拒绝分配。

## 先讲个场景

在 SQLite 里，几乎每一处「申请一块内存」最后都落到同一个入口：sqlite3Malloc、sqlite3DbMallocRaw、sqlite3Realloc。这一层不负责管理单块内存的页布局（那是 mem1/mem0 的事），它管的是三件跨模块的事：把每次申请的真实尺寸记账到状态计数器、按软/硬两个堆上限决定此刻是「先回收」还是「拒绝分配」、给下游一个「堆快满了」的原子标志。

什么时候会用到这些？当 lin 内存吃紧、页缓存和排序器的临时文件开始争内存时，SQLite 不会等到系统 malloc 返回空指针才反应，而是提前在申请路径上检查阈值、触发页缓存释放。

### 为什么要自己记账

底层系统 malloc 并不知道 SQLite 内部谁分了多少。把每次申请的尺寸记到 SQLITE_STATUS_MEMORY_USED 与 SQLITE_STATUS_MALLOC_COUNT，才能回答「内存用在哪」、才能在达到阈值时触发回收、才能让 PRAGMA memory_used 之类的观测接口有数据来源。

### 上限为什么分两级

软上限是一条「鼓励线」：越过它会先释放可回收的页缓存（sqlite3_release_memory），而不让分配直接失败；硬上限是一条「天花板」：越过它分配立刻返回空指针，由上层按 SQLITE_NOMEM 处理。两级共存，是因为回收成功的话分配还能继续。

## 数据结构长什么样

这一层只有一个全局单例：

- **mem0（Sqlite3Config 同级的静态结构）**：mutex（静态互斥量 SQLITE_MUTEX_STATIC_MEM）、alarmThreshold（软上限）、hardLimit（硬上限）、nearlyFull（原子标志）。
- **sqlite3GlobalConfig**：bMemstat（统计开关）、m（Sqlite3MemMethods 函数表：xMalloc/xFree/xRealloc/xSize/xRoundup/xRoundupSafe/xInit/xShutdown）、pPage 与 szPage（页缓存预分配缓冲描述）。
- **状态计数器**：SQLITE_STATUS_MEMORY_USED（已用字节）、SQLITE_STATUS_MALLOC_COUNT（块数）、SQLITE_STATUS_MALLOC_SIZE（单次申请尺寸的高水位）。
- **lookaside（连接级备选池）**：db->lookaside 的 pStart、pMiddle、szTrue、szSlot 等字段，让每连接的小块分配绕开堆。

尺寸常量：SQLITE_MAX_ALLOCATION_SIZE 默认 2147483391，LOOKASIDE_SMALL 为 128（SQLITE_OMIT_TWOSIZE_LOOKASIDE 时为 0），SQLITE_MUTEX_STATIC_MEM 是静态互斥量的编号。

### 状态计数器是怎么被读写的

sqlite3StatusValue(status) 读「当前值」，sqlite3StatusHighwater(status, X) 在 X 比「当前值」大时把「当前值」改写为 X（三种状态里 MALLOC_SIZE 就是高水位），sqlite3StatusAdd 与 sqlite3StatusDown 做加减。所有写操作都要先持有 mem0.mutex。

### Sqlite3MemMethods 函数表

函数表里每一项都是一个函数指针：xMalloc(int) 返回 void*、xFree(void*)、xRealloc(void*, int) 返回 void*、xSize(void*) 返回 int、xRoundup(int) 向上取整、xRoundupSafe 带溢出保护的取整、xInit(void*) 与 xShutdown(void*) 返回 int。应用用 sqlite3_config(SQLITE_CONFIG_MALLOC, &mem) 换掉整张表。

### lookaside 的区间几何

lookaside 是每连接一块预分配的连续内存：pStart 指向起点，szSlot 是每槽尺寸，nSlot 是槽数，pMiddle 是小尺寸槽与普通槽的分界，szTrue 是实际生效的槽尺寸（可能被钳位）。sqlite3DbMallocSize 用 pStart、pMiddle 两个指针比较来判断某块内存落在哪一段。

### sqlite3GlobalConfig 上的其他预算参数

除了 bMemstat 与 m，这个全局配置还有 szLookaside（lookaside 每槽尺寸，默认 1200）、nLookaside（槽数，默认 500）、szPage（页缓存预分配页大小）、pPage、szMmap（内存映射上限）与 mxMemdbSize 等。打开连接时 setupLookaside 会把它们转成每连接的 lookaside 参数。

### 原子标志与互斥量的边界

nearlyFull 用 AtomicLoad / AtomicStore 读写，是跨线程共享的「只写一处、读多处」标志；而 alarmThreshold、hardLimit 与三个状态计数器的修改都在 mem0.mutex 之下。读 nearlyFull 不加锁，这就是下游每次判断只需一次原子读的原因。

### 页缓存预分配的三个参数

sqlite3GlobalConfig 的 pPage、szPage、nPage 由 sqlite3PCacheBufferSetup(buf, sz, n) 设置：给页缓存一块预分配缓冲供它自管。sqlite3MallocInit 校验三者：pPage 为空、szPage 小于 512 或 nPage 不大于 0 任一成立就把 pPage 与 szPage 清零。

### 页面缓存里的那个预算结构

pcache1 有自己的全局对象 pcache1：szSlot（每个槽尺寸）、nSlot（槽数）、nMaxSlot、nFreeSlot、pLruHead/pLruTail 等。pcache1UnderMemoryPressure 在「页缓存条目比预分配的 szSlot 小」时读 pcache1.bUnderPressure，否则才去问 sqlite3HeapNearlyFull。

### 状态计数器的读取入口

sqlite3StatusValue 返回计数器的当前值；sqlite3_memory_used() 与 sqlite3_memory_highwater(resetFlag) 是对外的读接口，后者在 resetFlag 非零时把高水位清零。

### 尺寸取整与溢出保护

xRoundup 把请求尺寸向上取整（ROUND8 即 (n+7)&~7）；xRoundupSafe 在取整前先判断 n 是否超过 SIZE_T 上限减去对齐值，超了返回 0 让上层按 OOM 处理。

## 一次操作里数据怎么变

### 一次 sqlite3Malloc(n)

1. n==0 或 n 超过 SQLITE_MAX_ALLOCATION_SIZE 直接返回空指针。
2. bMemstat 为真则进互斥量走 mallocWithAlarm：先 xRoundup 取整得 nFull，再 sqlite3StatusHighwater 记高水位。
3. 若 alarmThreshold 大于 0 且 nUsed 不小于 alarmThreshold 减 nFull，把 nearlyFull 置 1 并 sqlite3MallocAlarm(nFull)；否则置 0。
4. 若 hardLimit 非 0 且同样判断成立则置空指针返回失败。
5. xMalloc(nFull) 成功则回读尺寸、累加 MEMORY_USED、MALLOC_COUNT 加一。

### 软上限设置时立刻回收

sqlite3_soft_heap_limit64(n) 设完后立刻 AtomicStore(&mem0.nearlyFull, n>0 且 n 不小于 nUsed)，出锁后算 excess = sqlite3_memory_used() - n，大于 0 就调 sqlite3_release_memory(excess & 0x7fffffff) 当场回收。

### 一次 free 的回账

sqlite3_free(p)：p==0 直接返回；统计开启时进 mem0.mutex，先 sqlite3StatusDown(MEMORY_USED, sqlite3MallocSize(p)) 扣字节，再 sqlite3StatusDown(MALLOC_COUNT, 1) 减块数，最后 xFree(p)。三步的顺序意味着查询计数器时可能短暂看到「已扣账但尚未真正 free」。

### 软上限为 0 与硬上限为 0

0 在两种上限里含义不同：硬上限 0 表示「无上限」；软上限被压到 0 且此时硬上限存在时，相当于软上限等于硬上限（n==0 会被收敛成 hardLimit）。

### sqlite3_realloc 的尺寸重整

sqlite3Realloc(pOld, nBytes) 先处理 0 的边界：pOld 为空等价于 malloc，nBytes 为 0 等价于 free 并返回空。然后用 xRoundup 把新旧尺寸都取整到 nOld 与 nNew，相等就直接返回原指针；不等时在互斥量下比较差值 nDiff 与上限，硬上限被越过就返回空指针。

### 一次 sqlite3Realloc 的路径

sqlite3Realloc(pOld, nBytes) 的步骤：nBytes 为 0 则 free 并返回空；pOld 为空则 malloc；nBytes 超过上限则返回空；xRoundup 得 nNew 与 nOld，nOld==nNew 直接返回原指针；否则持锁算 nDiff，比软上限触发 alarm，超硬上限返回空；xRealloc 成功则调整计数，失败且软上限有效时 alarm 后重试一次。

### 一次设置硬上限的连带效果

sqlite3_hard_heap_limit64(n) 设 n 之后还要检查：若 n 小于当前 alarmThreshold，或当前软上限本是 0，就把软上限改成 n。于是「只设硬上限」实际上同时激活了软上限，让回收线落在天花板上。

### 高水位只升不降

sqlite3StatusHighwater 把 status 的当前值与 X 比较，X 更大才写入。所以 SQLITE_STATUS_MALLOC_SIZE 记录的是「历史最大的一次申请」：一次申请巨大的块之后，这个值不会回落。

### 一次 soft limit 查询

sqlite3_soft_heap_limit64 传负值表示只查询：加锁读出 alarmThreshold 并原样返回，不改任何状态。

### 一次 32 位包装

sqlite3_soft_heap_limit(int n)：n 小于 0 时先归 0（即「查询」的 32 位版本也是查询），再转调 sqlite3_soft_heap_limit64(n)。

## 边界与常见误解

边界与常见误解：

- 以为统计总是开着：bMemstat 一关，sqlite3Malloc 就绕过 mallocWithAlarm 直接 xMalloc，连上限检查都不做——省了互斥量与记账，代价是失去硬上限保护与可观测性。
- 以为触到上限一定返回空指针：软上限只是触发回收（sqlite3MallocAlarm 先放互斥量再 sqlite3_release_memory），硬上限才让分配失败。
- 以为软上限可以单独关闭：硬上限存在时 sqlite3_soft_heap_limit64 会把 n 收敛到 hardLimit，n==0 也不例外。
- 以为 nearlyFull 是每次现场算的：它只是 mallocWithAlarm 顺带更新的原子标志，下游读它只是一次原子读。
- 以为 lookaside 指针也能交给 xSize：sqlite3DbMallocSize 会先判区间并返回 LOOKASIDE_SMALL 或 szTrue，因为连续内存池的「尺寸」由池参数决定。
- 以为 sqlite3Realloc 一定调 xRealloc：nOld==nNew 时直接复用原指针；nBytes==0 等价于 free 并返回 0。

- 以为 mallocWithAlarm 失败就立刻 OOM：SQLITE_ENABLE_MEMORY_MANAGEMENT 下首次 xMalloc 返回空且软上限有效时会 alarm 一次再重试。
- 以为 sqlite3MallocInit 只装分配器：它还校验页缓存预分配参数（pPage==0 或 szPage 小于 512 或 nPage<=0 就双双清零）并申请静态互斥量；xInit 失败时把 mem0 整个清空。
- 以为 sqlite3MallocSize 对任何指针都行：它断言该块属于 MEMTYPE_HEAP，lookaside 块要改用 sqlite3DbMallocSize。
- 以为 sqlite3MallocAlarm 在持锁时释放内存：它先放互斥量再调 sqlite3_release_memory 再重新进入，避免释放路径重入同一把锁。

## 机制是什么

这一层是 SQLite 内部内存的**策略层**，夹在业务代码与底层分配器之间，业务侧调用 `sqlite3Malloc()` / `sqlite3DbMallocRaw()` / `sqlite3Realloc()`，实际分配动作通过 `sqlite3GlobalConfig.m` 里的函数指针（`xMalloc` / `xFree` / `xRealloc` / `xSize` / `xRoundup` / `xInit` / `xShutdown`）转发到系统 malloc（`src/mem1.c`）或应用自定义实现（经 `sqlite3_config(SQLITE_CONFIG_MALLOC, ...)` 注册）。

它本身负责三件事：

1. **封装与尺寸统计**：`mallocWithAlarm` 先用 `xRoundup` 把请求尺寸向上取整（`src/mem1.c` 的 `sqlite3MemRoundup` 实现为 `ROUND8(n)`），申请成功后用 `xSize` 回读真实占用，分别累加到 `SQLITE_STATUS_MEMORY_USED` 和 `SQLITE_STATUS_MALLOC_COUNT` 两个状态计数器上。
2. **堆上限**：`sqlite3_soft_heap_limit64` 设软上限（触到就触发释放），`sqlite3_hard_heap_limit64` 设硬上限（触到就返回空指针制造 OOM）。硬上限默认是编译期常量 `SQLITE_MAX_MEMORY`，未定义时取 `0`，`0` 的含义是"无上限"。
3. **压力信号**：`sqlite3HeapNearlyFull` 返回一个原子标志 `mem0.nearlyFull`，供页缓存与外排排序器判断是否处于内存压力下。

## 怎么实现的

### 初始化

`sqlite3MallocInit` 做三件事：

- 若 `sqlite3GlobalConfig.m.xMalloc` 仍为 0（即应用没有注册自己的分配器），调用 `sqlite3MemSetDefault()` 装上默认实现。
- 用 `sqlite3MutexAlloc(SQLITE_MUTEX_STATIC_MEM)` 申请内存子系统的静态互斥量 `mem0.mutex`，此后所有统计与上限检查都在它保护下进行。
- 校验页缓存预分配参数：`sqlite3GlobalConfig.pPage==0 || szPage<512 || nPage<=0` 任一成立就把 `pPage` 与 `szPage` 双双清零（`src/main.c` 的 `sqlite3PCacheBufferSetup` 消费这三个值）。
- 最后调用 `xInit(pAppData)`；返回非 `SQLITE_OK` 时 `memset(&mem0, 0, sizeof(mem0))` 把整个子系统状态清零。

### 申请路径

`sqlite3Malloc(n)` 的分支：

- `n==0` 或 `n>SQLITE_MAX_ALLOCATION_SIZE` 时直接返回空指针。`SQLITE_MAX_ALLOCATION_SIZE` 定义在 `src/sqliteLimit.h`，默认 `2147483391`，且该文件里有一条 `#error` 断言其上界不得超过 `2147483391`。
- 若 `sqlite3GlobalConfig.bMemstat` 为真（统计开启，由 `sqlite3_config(SQLITE_CONFIG_MEMSTATUS, ...)` 决定），进入互斥量后调用 `mallocWithAlarm`；否则直接 `xMalloc((int)n)`，完全跳过统计与上限逻辑。

`mallocWithAlarm` 里的顺序是：

1. `nFull = xRoundup(n)` 得到实际申请尺寸。
2. `sqlite3StatusHighwater(SQLITE_STATUS_MALLOC_SIZE, n)` 记录单次申请尺寸的高水位。
3. 若 `mem0.alarmThreshold>0`（软上限已启用）：读 `nUsed = sqlite3StatusValue(SQLITE_STATUS_MEMORY_USED)`，判断 `nUsed >= mem0.alarmThreshold - nFull`。成立则把 `nearlyFull` 置 1 并调用 `sqlite3MallocAlarm(nFull)`；随后若 `mem0.hardLimit` 非 0，再判断 `nUsed >= mem0.hardLimit - nFull`，成立就直接 `*pp = 0` 返回失败。不成立（未到软上限）则把 `nearlyFull` 置 0。
4. 真正调用 `xMalloc(nFull)`。仅在定义了 `SQLITE_ENABLE_MEMORY_MANAGEMENT` 时，若首次申请返回 0 且软上限有效，会先 `sqlite3MallocAlarm(nFull)` 释放内存再重试一次。
5. 成功时用 `sqlite3MallocSize(p)` 回读尺寸，累加 `SQLITE_STATUS_MEMORY_USED`，并给 `SQLITE_STATUS_MALLOC_COUNT` 加 1。

`sqlite3MallocAlarm` 在 `alarmThreshold<=0` 时直接返回；否则先 `sqlite3_mutex_leave(mem0.mutex)`，调用 `sqlite3_release_memory(nByte)`，再重新进入互斥量。这是**先释放互斥量再释放内存**的顺序，避免释放路径里再次进入需要同一把锁的代码。

### 释放路径

`sqlite3_free(p)`：`p==0` 时直接返回；统计开启时进入互斥量，先 `sqlite3StatusDown(SQLITE_STATUS_MEMORY_USED, sqlite3MallocSize(p))` 扣账，再 `sqlite3StatusDown(SQLITE_STATUS_MALLOC_COUNT, 1)` 减计数，然后 `xFree(p)`。

### 软上限的设置与副作用

`sqlite3_soft_heap_limit64(n)`：

- 负参数是"只查询"语义：加锁读出 `mem0.alarmThreshold` 后原样返回。
- 若硬上限有效（`mem0.hardLimit>0`）且 `n` 超过硬上限或 `n==0`，把 `n` 强制收敛到 `mem0.hardLimit`。也就是说软上限在硬上限存在时**无法被关闭**，也不能高于硬上限。
- 设置后立刻 `AtomicStore(&mem0.nearlyFull, n>0 && n<=nUsed)`，其中 `nUsed` 来自 `sqlite3StatusValue(SQLITE_STATUS_MEMORY_USED)`。
- 出锁后计算 `excess = sqlite3_memory_used() - n`，`excess>0` 时调用 `sqlite3_release_memory((int)(excess & 0x7fffffff))` 立刻回收超额部分。

`sqlite3_soft_heap_limit(int n)` 是 32 位包装：`n<0` 先归 0，再调 `sqlite3_soft_heap_limit64(n)`。

### 硬上限的设置

`sqlite3_hard_heap_limit64(n)`：负参数同样只查询。`n>=0` 时写 `mem0.hardLimit = n`；并且若 `n<mem0.alarmThreshold` 或软上限当前为 0，就把软上限一并压到 `n`。**设置硬上限会自动激活软上限**，并把软上限约束在硬上限之内。

### 尺寸查询的两个入口

- `sqlite3MallocSize(p)`：断言该指针属于 `MEMTYPE_HEAP`，直接返回 `xSize(p)`。
- `sqlite3DbMallocSize(db, p)`：先判断指针是否落在 `db->lookaside` 区间内。落在 `pMiddle` 之上（两尺寸 lookaside 的小池）返回常量 `LOOKASIDE_SMALL`；落在 `pStart` 到 `pMiddle` 之间返回 `db->lookaside.szTrue`；都不落在 lookaside 区间才回落 `xSize(p)`。`LOOKASIDE_SMALL` 定义在 `src/sqliteInt.h`，在两尺寸 lookaside 打开时为 `128`，编译期定义 `SQLITE_OMIT_TWOSIZE_LOOKASIDE` 时为 `0`。`lookasideMallocSize` 是 `sqlite3DbRealloc` 的辅助函数，用同一套区间判断取旧块长度。

### 压力信号的下游

`sqlite3HeapNearlyFull()` 只做一件事：`return AtomicLoad(&mem0.nearlyFull);`。

两处真实调用方：

- `src/pcache1.c` 的 `pcache1UnderMemoryPressure`：当页缓存条目比预分配的 `pcache1.szSlot` 小时读自己的 `bUnderPressure` 标志，否则返回 `sqlite3HeapNearlyFull()`。
- `src/vdbesort.c` 的排序器 PMA（Priority Memory Allocation）扩容判定：条件之一是 `sqlite3HeapNearlyFull()` 返回真。

### 释放内存的实际去处

`sqlite3_release_memory(n)` 在定义了 `SQLITE_ENABLE_MEMORY_MANAGEMENT` 时转发给 `sqlite3PcacheReleaseMemory(n)`（`src/pcache1.c`），由它从 LRU 链尾部摘除未固定的页并累加释放字节数；未定义该宏时 `sqlite3_release_memory` 是返回 0 的空操作。

### 尺寸重整

`sqlite3Realloc(pOld, nBytes)`：`pOld==0` 等价于 `sqlite3Malloc(nBytes)`；`nBytes==0` 等价于 `sqlite3_free(pOld)` 并返回 0；`nBytes>SQLITE_MAX_ALLOCATION_SIZE` 返回 0。新尺寸经 `xRoundup` 得到 `nNew`，若 `nOld==nNew` 直接复用原指针；否则在互斥量下先比较 `nDiff = nNew - nOld` 与软/硬上限，超硬上限时直接返回 0（失败时调 `test_oom_breakpoint(1)`，仅 `SQLITE_DEBUG` 构建下有效）。`xRealloc` 返回空且软上限有效时，同样先 `sqlite3MallocAlarm` 再重试一次。

## 关键取舍

- **统计可关闭**：`sqlite3GlobalConfig.bMemstat` 一关，`sqlite3Malloc` 就绕过整个 `mallocWithAlarm` 路径，直接调 `xMalloc`，连上限检查都不做。代价是失去内存计量能力与硬上限保护，换来热路径上少一次互斥量进出。这是用"可观测性"换吞吐的典型取舍。
- **超限不是直接失败，而是先尝试自救**：`sqlite3MallocAlarm` 在触及软上限时先释放页缓存（`sqlite3_release_memory`），只有释放后仍越过硬上限才让 `mallocWithAlarm` 返回空指针。软/硬两级因此不是简单的阈值重复，而是"先回收、再拒绝"。
- **硬上限会绑定软上限**：`sqlite3_hard_heap_limit64` 一旦设了非 0 值，`sqlite3_soft_heap_limit64` 就无法再关闭软上限，也无法把它抬到硬上限之上。设计意图是让硬上限成为不可绕过的天花板，避免应用误以为软上限可以被当作唯一约束。
- **`nearlyFull` 是缓存标志而非实时计算**：`sqlite3HeapNearlyFull` 读的是 `mallocWithAlarm` 里顺带更新的原子标志，不是现场去读 `SQLITE_STATUS_MEMORY_USED` 再比较阈值。这样下游（页缓存、排序器）每次判断只是一次原子读，不必自己去摸状态计数器。
- **lookaside 与堆分开计量**：`sqlite3DbMallocSize` 会对 lookaside 区间内的指针直接返回槽位尺寸而不去调 `xSize`，因为 lookaside 块来自一块连续内存，其真实尺寸由 `db->lookaside.szTrue` / `LOOKASIDE_SMALL` 决定，交给 `xSize` 去问系统分配器会得到错误答案。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| src/malloc.c | sqlite3MallocInit | 初始化内存子系统：装默认分配器、申请静态互斥量、校验页缓存预分配参数、调用 xInit |
| src/malloc.c | sqlite3_soft_heap_limit64 | 设置/查询软堆上限；硬上限存在时把参数收敛到硬上限；设置后立即回收超额内存 |
| src/malloc.c | sqlite3_hard_heap_limit64 | 设置/查询硬堆上限；顺带把软上限压到不超过硬上限 |
| src/malloc.c | sqlite3HeapNearlyFull | 返回堆是否接近满的原子标志 `mem0.nearlyFull` |
| src/malloc.c | sqlite3MallocSize | 返回单块堆分配的实际占用字节数（走 `xSize`） |
| src/malloc.c | sqlite3DbMallocSize | 返回与连接关联的分配块尺寸：先判 lookaside 区间，再回落 `xSize` |

## 与主核 / AI 的关系

**架构推论：** 主核 `engine/db/` 自己实现了带页布局的堆分配（`engine/db/src/storage/heap.c`），与 SQLite 的这一层不是同一套东西：SQLite 这里是"函数指针 + 状态计数器 + 阈值回调"的策略层，不管理单块内存的页布局；单块内存的按页分配与复用由 `src/mem0.c` 的小内存块分配器承担（对应本组的 j04 页）。

**架构推论：** 主核的 `engine/src/sdk/` 直接依赖 SQLite，嵌入式 SDK 需要在受限内存环境里跑，因此 SQLite 这一层暴露的 `sqlite3_soft_heap_limit64` / `sqlite3_hard_heap_limit64` 正是 SDK 可用的现成手段：用软上限配页缓存回收，用硬上限给整个进程划出内存天花板。

## 参考

- SQLite 内存分配接口文档：<https://sqlite.org/c3ref/mem.html>
- SQLite 内存管理与 `sqlite3_release_memory`：<https://sqlite.org/memory.html>
- `sqlite3_soft_heap_limit64` API 说明：<https://sqlite.org/c3ref/soft_heap_limit64.html>
- `sqlite3_hard_heap_limit64` API 说明：<https://sqlite.org/c3ref/hard_heap_limit64.html>
- 源码镜像 `src/malloc.c`：<https://github.com/sqlite/sqlite/blob/master/src/malloc.c>
- 源码镜像 `src/sqliteInt.h`（`LOOKASIDE_SMALL` 定义）：<https://github.com/sqlite/sqlite/blob/master/src/sqliteInt.h>
