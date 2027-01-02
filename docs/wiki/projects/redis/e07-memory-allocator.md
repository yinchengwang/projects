---
project: redis
feature: memory-allocator
page_type: feature
schema_version: 2
refs:
  - path: src/zmalloc.c
    symbols: [zmalloc, zfree, zrealloc, zmalloc_used_memory, zmalloc_get_rss, zmalloc_get_private_dirty, zstrdup]
---

# 内存分配与用量统计

<figure class="wiki-viz" data-viz="redis-e07-memory-allocator" data-kind="flow-chart" data-title="# 内存分配与用量统计"></figure>

## 一句话职责

`src/zmalloc.c` 是 Redis 全部内存申请的单一入口：它在 `malloc` 之上加了一层可替换的分配器适配、一条 OOM 的统一处置路径、一套按线程分槽的用量记账，以及跨平台的 RSS 与私有脏页探测。

## 先讲个场景

Redis 的 INFO memory 里有一行 `used_memory:`，精确到字节。这个数字从哪里来？每一次 `zmalloc`、`zrealloc`、`zfree` 都要更新它，而 Redis 是多线程的：主线程、IO 线程、后台线程都在分配内存。如果只用一把全局锁保护一个计数器，每次分配都要争一把锁。Redis 的做法是给每个线程一个「记账槽」：槽位按缓存行对齐，主线程与 IO 线程有各自专属的槽（单写者，读写都是普通原子 load/store），多出来的线程共享 8 个槽（需要原子 RMW）。全局用量就是这些槽的求和。与此同时，Redis 需要一个「峰值」——历史上最高的 `used_memory`：这个值只在某线程累计增长超过 100KB 时才去扫描全局并用 CAS 尝试抬高。再往外一层：进程的 RSS 与「私有脏页」不是分配器能回答的，要去读 `/proc/self/stat` 或 `/proc/self/smaps`，按平台分派，兜底则退回 `used_memory`。最后，当分配真的失败时，Redis 不是直接 abort，而是把控制权交给一个可替换的 OOM 处理器。

## 数据结构长什么样




### used_memory_entry 与线程槽

`used_memory_entry` 的布局是：`atomic long long used_memory`、`atomic long long last_peak_check`、以及一个 `padding[CACHE_LINE_SIZE - 16]` 让整个结构占满一条缓存行。`static used_memory_entry used_memory[MAX_ENTRIES]` 声明为 `__attribute__((aligned(CACHE_LINE_SIZE)))`。`MAX_ENTRIES = DEDICATED_ENTRIES(8) + SHARED_ENTRIES(8)`，`SHARED_ENTRIES_MASK = 7`。另有 `static redisAtomic size_t num_active_threads`、`zmalloc_peak`（类型 size_t）、`zmalloc_peak_time`（time_t）、`static __thread long my_thread_index = -1`。`init_my_thread_index()` 首次把 `my_thread_index` 从 -1 变为槽号：`atomicGetIncr(num_active_threads, idx, 1)`；`idx < 8` 直接用 idx，否则 `8 + (idx & 7)`。`zmalloc_reserve_thread_slots(n)` 把主线程设为 0 槽并把 `num_active_threads` 设为 n；`zmalloc_register_reserved_slot()` 让预留线程从 1 开始的计数器认领槽位。这就是主线程和 IO 线程拿到专属槽的方式。

### 两种「分配块」的样子

在**没有** `HAVE_MALLOC_SIZE` 的平台（例如某些 libc），`zmalloc` 返回给调用方的是一个指向「前缀头之后」的指针：真实分配块的前 8 个字节（`sizeof(size_t)`）存着请求大小（注意存的是 `MALLOC_MIN_SIZE(size)` 钳过的值，即至少 `sizeof(long)`），后面才是调用方能写的区域。`zmalloc_size(ptr)` 的实现于是是 `realptr = (char*)ptr - PREFIX_SIZE; size = *(size_t*)realptr; return size + PREFIX_SIZE`；`zmalloc_usable_size(ptr)` 则是 `zmalloc_size(ptr) - PREFIX_SIZE`。在**有** `HAVE_MALLOC_SIZE` 的平台（jemalloc / tcmalloc / macOS / glibc 的 `malloc_usable_size`），`PREFIX_SIZE` 是 0、返回的指针就是真实块首，`zmalloc_size(ptr)` 直接转发到分配器的查询函数，`zmalloc_usable_size(p)` 被宏定义为 `zmalloc_size(p)`。两种情况下接口看起来一样：`zfree(ptr)` 不需要调用方知道实际大小，`zmalloc_usable` 可以带回可用大小。第三种能力 `HAVE_ALLOC_WITH_USIZE` 更省一步：`malloc_with_usize(size, &usize)` 在分配的同时把可用大小写进 `usize`，不用再回头查。

### 记账槽之外的几块静态状态

峰值与时间：`static redisAtomic size_t zmalloc_peak = 0;` 与 `static redisAtomic time_t zmalloc_peak_time = 0;`，都是原子读写的标量，只在 `update_zmalloc_stat_alloc` 的 CAS 成功路径里被抬高，后者写成 `time(NULL)` 的秒级时间戳。线程号：`static __thread long my_thread_index = -1`（线程本地），首次分配时被写成槽号；主线程在 `zmalloc_reserve_thread_slots` 里被置成 0。活跃线程计数 `static redisAtomic size_t num_active_threads = 0;` 在每次新线程第一次分配时加一，也用来在 `zmalloc_used_memory` 中确定要遍历哪些槽（被钳到 16）。`zmalloc_oom_handler` 是一个全局函数指针，默认指向 `zmalloc_default_oom`，在 server.c 的 main 里被替换成 `redisOutOfMemoryHandler`。这些都是 quicklist 的 `alloc_size`、sds 的 `alloc` 等更上层结构所依赖的底层记账，但它们自己并不持有任何数据结构的内存。

### 为什么槽位要按缓存行对齐

若 16 个槽位紧挨着放，主线程写自己的计数器时会把两个槽所在的缓存行一起置为脏，其它线程读写另一槽时就会互相「假共享」——每次都因为缓存行失效而重读，性能反而比一把锁还差。因此每个 `used_memory_entry` 都填充到 `CACHE_LINE_SIZE`（常见 64 字节）并且数组整体按该值对齐：结构体里两个 `long long` 之外用 `char padding[...]` 填满一条缓存行。表的大小因此是 16 × 64 字节 = 1KB，这是纯粹为性能付出的固定空间。相比之下，`zmalloc_peak` 这种全局标量只有一个，读写不发生在线程间频繁的同一缓存行上，就不做填充。`num_active_threads` 同理。这条设计把「累加计数器的热点」从全进程共享的一条缓存行分散到每线程各自的一条缓存行上——是无锁计数能扩展的关键。

## 机制是什么


**分配器适配。** 编译期通过 `USE_JEMALLOC` / `USE_TCMALLOC` 决定底层分配器，`zmalloc.c` 用宏把 `malloc` / `calloc` / `realloc` / `free` 整体重定向到 `je_malloc` / `tc_malloc` 等。jemalloc 下还额外声明了 `je_malloc_with_usize` 一族接口——它们在分配的同时把**实际可用字节数**一并返回，Redis 因此能在分配那一刻就知道真实占用，而不必事后猜测。

**编译期调参。** `je_malloc_conf` 是 jemalloc 的配置串，源码注释写明用途：「raise per-bin tcache limits for small size classes so bursts of same size small allocations don't spill into the arena which reduces performance」，值为 `lg_tcache_nslots_mul:3,tcache_nslots_small_max:1000`——小对象线程缓存的槽位倍数从 2 倍提到 8 倍、单 bin 硬上限从 200 提到 1000。

**前缀头。** `PREFIX_SIZE` 在 `HAVE_MALLOC_SIZE` 下是 0（分配器能直接告诉你这块内存多大）；否则是 `sizeof(size_t)`（64 位上是 8），Redis 自己在每次分配的**前面**存一个 size 头，这样 `zmalloc_size` 就能反查大小。返回给调用方的指针是 `ptr + PREFIX_SIZE`。

**最小分配尺寸。** `MALLOC_MIN_SIZE(x)` 是 `(x) > 0 ? (x) : sizeof(long)`，注释解释原因：「use a minimum allocation size to match the jemalloc behavior that doesn't return NULL in this case」——保证申请 0 字节时不会拿到 NULL。

**按线程分槽的用量记账。** `used_memory` 是一个长度为 `MAX_ENTRIES`（`DEDICATED_ENTRIES` 8 + `SHARED_ENTRIES` 8 = 16）的数组，每项按缓存行对齐（`CACHE_LINE_SIZE`），每项含两个原子量：`used_memory`（该线程累计申请量）与 `last_peak_check`（上次做全局峰值检查时的累计量）。前 8 个是**专属槽**（主线程 + IO 线程），只有一个写者，可以用「load + store」这种不带 lock 前缀的廉价原子操作；第 9 个及以后的线程**共享 8 个槽位**，槽号由线程序号取模得到，必须用完整的原子 RMW。

**峰值统计是节流的。** `PEAK_CHECK_THRESHOLD` 是 `1024 * 100`，即 100KB。只有当本线程的累计量比上次检查时**多出超过 100KB**时，才会去扫描全局、尝试用 CAS 循环发布新的 `zmalloc_peak`。

本页只讲分配与统计这一层。各数据结构的内存布局是 e03 / e05 / e06；淘汰策略是 c05。

### 为什么单独做一层封装

使用 jemalloc 时 Redis 可以直接用 `je_malloc`，但仍有四件事需要在统一的地方解决：一是**统计**，INFO memory 要求精确到字节的 `used_memory`，同时要多线程无锁地累加；二是**可用大小查询**，sds 的 `alloc`、quicklist 的 `alloc_size`、listpack 的 `realloc` 都要知道分配器真实给了多少；三是**可移植性**，有的分配器能回答可用大小、有的不能，不能的平台要自己加前缀头；四是**失败处置**，让 OOM 变成一个可替换的策略而不是直接 abort。zmalloc 层就是这四件事的收敛点：所有分配都经过这里，记账路径与被调用的分配器解耦。

## 怎么实现的


**申请：`zmalloc(size)`。** 它调 `ztrymalloc_usable_internal(size, NULL)`，失败时走 `zmalloc_oom_handler(size)`。`ztrymalloc_usable_internal` 的流程：

1. **溢出保护**：`if (size >= SIZE_MAX/2) return NULL;`——源码注释写明「Possible overflow, return NULL, so that the caller can panic or handle a failed allocation.」
2. **实际申请**：`malloc(MALLOC_MIN_SIZE(size) + PREFIX_SIZE)`。
3. **三条记账路径**，取决于平台能力：
   - 有 `HAVE_ALLOC_WITH_USIZE`：`malloc_with_usize` 直接返回可用大小，按它记账。
   - 有 `HAVE_MALLOC_SIZE`：`zmalloc_size(ptr)` 反查大小，按它记账。
   - 都没有：把请求尺寸写进前缀头，按 `size + PREFIX_SIZE` 记账，返回的指针是 `ptr + PREFIX_SIZE`。

`ztrymalloc` 是失败返回 NULL 的版本；`zmalloc_usable` 额外把可用字节数通过出参带回。

**释放：`zfree(ptr)`。** 空指针直接返回。三条路径与申请时对称：有 `HAVE_ALLOC_WITH_USIZE` 用 `free_with_usize` 拿回旧大小；有 `HAVE_MALLOC_SIZE` 用 `zmalloc_size(ptr)`；都没有则从前缀头读出大小后交还 `ptr - PREFIX_SIZE`。`zfree_usable` 在释放的同时把被释放的字节数带给调用方；`zfree_with_size(ptr, size)` 是 jemalloc 专用路径，直接调 `je_sdallocx` 跳过 emap 查找，注释提醒「'size' must be the usable size to keep zmalloc used_memory accounting accurate」——**传错尺寸会破坏记账**。

**扩容：`zrealloc(ptr, size)`。** 走 `ztryrealloc_usable_internal`，失败且 `size != 0` 时调 OOM 处理器。注意 `size == 0` 的情况不触发 OOM——那是「释放」的语义。`ztryrealloc` 返回 NULL 而不 panic，`zrealloc_usable` 额外回填新旧两个可用尺寸。

**复制字符串：`zstrdup(s)`。** 先 `strlen(s) + 1` 算出长度，再 `zmalloc_usable(l, usable)` 申请，最后 `memcpy(p, s, l)`。`zstrdup_usable` 是带出参的版本。

**OOM 处置是可替换的。** 默认处理器 `zmalloc_default_oom` 往 stderr 打一行 `zmalloc: Out of memory trying to allocate %zu bytes`，`fflush` 后 `abort()`。全局函数指针 `zmalloc_oom_handler` 可以通过 `zmalloc_set_oom_handler` 换掉。真实调用方是 `src/server.c` 的 `redisOutOfMemoryHandler`——Redis 把自己那套「打日志、拒绝请求」的处置接了进来。

**用量汇总：`zmalloc_used_memory()`。** 读出 `num_active_threads`，**钳到 `MAX_ENTRIES`**，然后把前 `num_active_threads` 个槽位的 `used_memory` 原子读出来求和返回。钳位是必要的——因为溢出线程是按 `SHARED_ENTRIES_MASK` 取模共享槽位的，真实活跃线程数可能超过 16。

**峰值：`zmalloc_get_peak_memory()` / `zmalloc_get_peak_memory_time()`。** 峰值由 `update_zmalloc_stat_alloc` 维护：先更新本线程计数，再看 `thread_used - thread_last_peak_check_used > PEAK_CHECK_THRESHOLD` 是否成立；成立则取一次全局快照 `used_mem = zmalloc_used_memory()`，与已发布的 `zmalloc_peak` 比较，若更大就用 **CAS 循环**尝试发布——注释解释：「on failure, `old_peak` is refreshed with the latest peak value, and we retry only while our snapshot still exceeds it.」发布成功后记下 `zmalloc_peak_time = time(NULL)`。最后把 `last_peak_check` 更新为本线程当前计数，形成节流。

释放侧 `update_zmalloc_stat_free` 只减本线程计数，**不更新全局峰值**——峰值只增不减，符合「峰值」的定义。

**RSS 探测：`zmalloc_get_rss()`。** 按平台分派：Linux 走 `HAVE_PROC_STAT`，读 `/proc/self/stat` 的第 24 个字段（RSS，单位是页）再乘 `sysconf(_SC_PAGESIZE)`；macOS 走 `HAVE_TASKINFO` 用 `task_info` 取 `resident_size`；FreeBSD / DragonFly 走 `sysctl` 取 `ki_rssize` / `kp_vm_rssize`；NetBSD / OpenBSD 走 `sysctl` 取 `p_vm_rssize`；Haiku 遍历 area；Solaris 走 `HAVE_PSINFO` 的 ioctl。**兜底分支返回 `zmalloc_used_memory()`**，源码注释写明：「If we can't get the RSS in an OS-specific way for this system just return the memory usage we estimated in zmalloc()」，并补了一句后果——「in this case, the fragmentation ratio will be always 1」。

函数上方的警告值得原样记下：「the function zmalloc_get_rss() is not designed to be fast and may not be called in the busy loops where Redis tries to release memory expiring or swapping out objects.」

**私有脏页：`zmalloc_get_private_dirty(pid)`。** 它转调 `zmalloc_get_smap_bytes_by_field("Private_Dirty:", pid)`。Linux 下（`HAVE_PROC_SMAPS`）打开 `/proc/self/smaps`（`pid == -1`）或 `/proc/<pid>/smaps`，逐行用 `strncmp` 匹配字段名，找到后按 `k` 截断、`strtol` 读出 kB 数再 `* 1024` 累加。macOS 走 libproc 的 `proc_pidinfo`，其中 `AnonHugePages:` 直接返回 0，注释说明「THP feature is not supported in this platform」。**代价被写在注释里**：「depending on the platform and memory footprint of the process, this call can be slow, exceeding 1000ms!」

**其它两个辅助接口。** `zmadvise_dontneed(ptr)` 在 Linux + jemalloc 下把指针按页对齐后调 `madvise(..., MADV_DONTNEED)`，注释说明用途：「We do that in a fork child process to avoid CoW when the parent modifies these shared pages.」`zmalloc_get_memory_size()` 读物理内存大小。

**真实 caller。**

- **分配 / 释放 / 扩容。** `zmalloc` / `zfree` / `zrealloc` 是全仓的默认内存出口：`src/sds.c`、`src/dict.c`、`src/listpack.c`、`src/quicklist.c`、`src/object.c` 等结构层全部走这一层。
- **用量统计。** `zmalloc_used_memory` 的真实调用方遍布各处：`src/server.c` 在启动时用 `server.initial_memory_usage = zmalloc_used_memory()` 记录基线；在 `getMaxmemoryState` 里同时取当前用量与 `zmalloc_get_peak_memory()`；在 serverCron 里采样 `server.cron_malloc_stats.zmalloc_used`；还用它算 `server.stat_fork_rate`。`src/evict.c` 在淘汰决策时读当前用量；`src/config.c` 用 `zmalloc_used_memory() - freeMemoryGetNotCountedMemory()` 算「计入上限的用量」；`src/db.c` 在删除键前后对比用量以统计释放量；`src/object.c` 用它校验对象大小统计；`src/networking.c` 用它判断客户端输出缓冲是否超限；`src/module.c` 用它算模块的内存占比；`src/rdb.c` 在 RDB 里写 `used-mem` 辅助字段。
- **RSS 探测。** `zmalloc_get_rss` 在真实代码里只有一处调用：`src/server.c` 的 serverCron 里 `server.cron_malloc_stats.process_rss = zmalloc_get_rss();`——**放在定时任务里而不是热路径上**，与函数注释里的「不适合在忙循环里调用」相吻合。
- **私有脏页。** `zmalloc_get_private_dirty(-1)` 的真实调用方是 `src/childinfo.c`，用来测量 fork 子进程的写时复制内存。另有 `src/latency.c` 调 `zmalloc_get_smap_bytes_by_field("AnonHugePages:", -1)` 读透明大页用量。
- **OOM 处理器。** `zmalloc_set_oom_handler(redisOutOfMemoryHandler)` 在 `src/server.c` 的初始化路径里调用。
- **页释放。** `zmadvise_dontneed` 在 `src/server.c` 的 fork 子进程路径里调用，用来尽早把不再需要的页还给操作系统，避免父进程后续修改时触发写时复制。

**退化与回退路径。**

- **申请失败默认是终止进程。** `zmalloc` 在分配失败时走 OOM 处理器，默认实现是打日志后 `abort()`。Redis 用 `zmalloc_set_oom_handler` 换掉了这个行为，改成自己的错误处理。
- **有 `try` 变体可以避免终止。** `ztrymalloc` / `ztryrealloc` 返回 NULL 而不 panic；`sds` 的 `sdstrynewlen`、listpack 的 `lpInsert` 等上层接口在需要时用它们把失败往上抛。
- **尺寸溢出会被挡在分配之前。** `size >= SIZE_MAX/2` 直接返回 NULL，避免 `size + PREFIX_SIZE` 溢出成一个很小的数。
- **记账按「实际可用字节」而不是「请求字节」。** 在有 `HAVE_MALLOC_SIZE` 或 `HAVE_ALLOC_WITH_USIZE` 的平台上，分配器可能给出比请求更大的块，Redis 按真实大小记账；代价是这块内存**没有被任何人使用**也计入了用量。
- **共享槽位意味着统计是近似的。** 超过 8 个线程后，多个线程的用量被折叠进同一个槽位——总数仍然准确（求和不丢），但单线程的归因不再准确。
- **峰值检查被节流到 100KB 粒度。** 小于 100KB 的用量跳变不会立刻反映到峰值上——这是刻意的性能取舍。
- **RSS 拿不到时退化成用量。** `zmalloc_get_rss` 的兜底分支返回 `zmalloc_used_memory()`，源码注释直接点出后果：碎片率会**恒等于 1**。
- **私有脏页探测可能超过 1 秒。** 注释明写这个耗时，因此它只适合在 fork 子进程这种「一次性、可以慢」的场合调用。

### 统计宏与短操作函数

`update_zmalloc_stat_alloc(bytes_delta)` 和 `update_zmalloc_stat_free(num)` 是两个内联函数，前者做「累加 + 每 100KB 一次的峰值检查」，后者只累减。`update_used_memory_entry(entry, delta)` 内部按 `my_thread_index < DEDICATED_ENTRIES` 分派：专属槽调用 `atomicIncrGetSingleWriter`（单写者原子），共享槽调用 `atomicIncrGet`（完整 RMW）。`zmalloc_used_memory()` 每次从 `num_active_threads` 读活跃线程数，`if (local_num_active_threads > MAX_ENTRIES) local_num_active_threads = MAX_ENTRIES`，再循环 `atomicGet` 16 个槽求和。这一函数在峰值检查里会被反复调用，所以是原子的读而不是加锁。`zmalloc_get_peak_memory()` 与 `zmalloc_get_peak_memory_time()` 只是原子读。`zmalloc_set_oom_handler` 一条赋值语句。

## 一次操作里数据怎么变




### 一次 zmalloc(100) 的全过程

调用 `zmalloc(100)`：进入 `ztrymalloc_usable_internal(100, NULL)`。先在 `HAVE_ALLOC_WITH_USIZE` 或 `HAVE_MALLOC_SIZE` 两种能力下走分支：jemalloc 的 `malloc_with_usize(100, &size)` 会分配一块 size class 为 128 字节的块并返回可用大小 128；于是 `update_zmalloc_stat_alloc(128)`：`init_my_thread_index()` 给当前线程分配槽位，`update_used_memory_entry(&used_memory[idx], 128)` 把该槽的 `used_memory` 加上 128（前缀有 `atomic`，专属槽用单写者版本），返回线程累计值 `thread_used`；读 `entry->last_peak_check`，若 `thread_used - thread_last_peak_check > 102400`，就把所有槽的 `used_memory` 原子读出求和得到 `used_mem`、与 `zmalloc_peak` 比较、用 CAS 循环尝试发布新峰值并记录时间，最后把 `last_peak_check` 设为 `thread_used`。没有足够增量时跳过这一步。函数返回指针。稍后 `zfree(ptr)` 调 `zmalloc_size(ptr)` 拿回 128，`update_zmalloc_stat_free(128)` 把槽计数减掉 128——峰值不动。整个过程中计数器总和在分配后精确增加了 128，而不是 100。

### 一次 realloc 与一次线程槽溢出

**realloc 记账。** `zrealloc(p, 1000)` 在 jemalloc 上：先 `oldsize = zmalloc_size(p)` 得到旧可用大小（比如 128），`newptr = realloc(p, 1000)`；若返回 NULL 就把 `*usable = 0`、`*old_usable = oldsize` 并返回 NULL（上层 `zrealloc` 因 `size != 0` 调 OOM）；成功时 `update_zmalloc_stat_free(128)` 把线程槽减 128、`size = zmalloc_size(newptr)`（比如 1024）再 `update_zmalloc_stat_alloc(1024)` 把槽加 1024，于是 `used_memory` 净增 896，而非请求差的 900。在无前缀查询能力的平台，则要先把 `realptr = p - 8` 的头部读出来，`realloc(realptr, size + 8)`，对新块头部写回 `MALLOC_MIN_SIZE(size)`，并返回 `newptr + 8` 给调用方。**线程槽溢出。** 假设第 10 个线程第一次分配：`init_my_thread_index()` 调 `atomicGetIncr(num_active_threads, idx, 1)` 得到 `idx = 9`（前 8 个已被主线程与 IO 线程占用），`idx >= 8`，于是 `my_thread_index = 8 + (9 & 7) = 9`；该线程之后每次分配都用这个槽，`update_used_memory_entry` 因 `9 < 8` 为假而走 `atomicIncrGet` 这条完整原子 RMW 路径。稍后第 18 个线程的 `idx = 17`，`17 & 7 = 1`，也被映射到 9 号槽——两个线程在同一个槽上并发加减，靠原子 RMW 保证不丢失更新。

### 一次 serverCron 的 RSS 刷新

`src/server.c` 1539 行附近：`server.cron_malloc_stats.process_rss = zmalloc_get_rss();`。在 Linux 上 `zmalloc_get_rss()` 进入 `HAVE_PROC_STAT` 分支：打开 `/proc/self/stat`，用 `fgets` 逐行读到一行，然后用 `get_proc_stat_ll(23, &field)` 取第 24 个字段（0 基的 23）即 RSS 的页数，再乘以 `sysconf(_SC_PAGESIZE)` 得到字节数。这个数字写进 `server.cron_malloc_stats`，供 INFO memory 的 `used_memory_rss` 与 `mem_fragmentation_ratio`（RSS 除以 used_memory）使用。它不改变 `used_memory`，也不触发任何分配。`serverCron` 还会定时调用 `zmalloc_get_allocator_info`（jemalloc）以取得 `allocator.active / allocator.resident / allocator.allocated` 三个数——那是 jemalloc 内部的 arena 统计，更新后存在 `cron_malloc_stats` 里。同样在 serverCron 的 `zmalloc_get_private_dirty` 相关路径上，`src/childinfo.c` 的 `updateChildInfo` 在 fork 出的子进程里读 `/proc/self/smaps` 的 `Private_Dirty:` 字段，用来估算 fork 时写时复制的拷贝量。

### 一次 OOM 处置的路径

当 `zmalloc(size)` 的 `ztrymalloc_usable_internal` 返回 NULL（溢出保护或分配器失败）时，`zmalloc` 调 `zmalloc_oom_handler(size)`。默认情况下它指向 `zmalloc_default_oom`：往 stderr 打印一行 `zmalloc: Out of memory trying to allocate %zu bytes`，`fflush(stderr)`，然后 `abort()`。但 `src/server.c` 的 `main` 会执行 `zmalloc_set_oom_handler(redisOutOfMemoryHandler)`，把指针换成 Redis 自己的版本：它往日志写一条说明（包括请求字节数），并让进程结束或返回错误——取决于它被调用的位置，注释里写明这是为了在受限容器中给出可诊断的信息而不是静默崩溃。要点是：**记账在失败路径上不发生变化**——分配没成功就不调用 `update_zmalloc_stat_alloc`，所以 `used_memory` 保持调用前的值；而 `size >= SIZE_MAX/2` 的溢出保护在碰分配器之前就返回 NULL，同样不会记账。相比分配失败的「零变化」，`zrealloc(ptr, 0)` 的释放路径会扣减旧大小并返回 NULL，调用方不应当把它当失败重试。

## 边界与常见误解


1. **「`used_memory` 统计的是请求大小」——不是。** 有 `HAVE_MALLOC_SIZE` 时用 `zmalloc_size(ptr)` 返回的**实际可用字节**记账（jemalloc 的 size class 余量也计入），因此 `used_memory` 通常略大于请求之和。
2. **「`used_memory` 是一条全局变量」——不是。** 它是 16 个缓存行对齐槽位的求和；前 8 个专属、后 8 个共享。
3. **「线程再多也能各自记账」——不是。** 超过 16 个线程共享 8 个槽，靠原子 RMW 保证正确，但争用更贵。
4. **「峰值是精确的」——不是。** 只有某线程自上次检查后累计增量超过 100KB 才做全局快照 CAS；峰值时间也是那一刻的 `time(NULL)`。
5. **「free 会降低峰值」——不会。** `update_zmalloc_stat_free` 只减线程计数，Peeak 只增不减。
6. **「zmalloc 失败一定 abort」——不是。** 默认 OOM 处理器 abort，但 `zmalloc_set_oom_handler` 可替换；Redis 在 main 里换成 `redisOutOfMemoryHandler`。
7. **「`zrealloc(ptr, 0)` 是分配失败」——不是。** size==0 且 ptr 非空时语义是释放，返回 NULL 且不触发 OOM；ptr==NULL 则是普通 malloc。
8. **「`zfree_with_size` 传什么都行」——不行。** 注释强调 size 必须是 usable size，否则 `used_memory` 记账漂移。
9. **「RSS 可以在热路径调用」——不行。** 注释明说不是 fast 函数，某些平台读 smaps 可能超过 1000ms。兜底（无平台实现）时返回 `used_memory`，碎片率恒为 1。

10. **「`zmalloc_size` 总是存在」——不一定。** 没有分配器查询能力的世界由 `zmalloc_size` 的 `#ifndef HAVE_MALLOC_SIZE` 实现兜底，靠前缀头反查；可用 `zmalloc.h` 里按分配器定义的宏判断是哪种路径。
11. **「`MALLOC_MIN_SIZE` 把请求改成 `sizeof(long)` 会让记账也按它走」——小心区分。** 申请 0 字节时实际按 `sizeof(long)`（64 位 8 字节）分配，但 `ztrymalloc_usable_internal` 在无前缀分支里记账用的是 `size = MALLOC_MIN_SIZE(size)` 再加 `PREFIX_SIZE`；在有 `HAVE_MALLOC_SIZE` 分支里用的是 `zmalloc_size(ptr)` 返回的真实值。两条路径的记账口径都对应「实际占用」。
12. **「`zmalloc_used_memory` 与 `zmalloc_get_rss` 是一回事」——不是。** 前者是分配器记账之和，后者是操作系统的驻留集读数；两者之差构成碎片率。RSS 读不出来时实现退回前者，此时碎片率恒为 1。
13. **「分配器的统计只在 zmalloc 层」——不是只有。** `zmalloc_get_allocator_info(refresh_stats, &allocated, &active, &resident, ...)` 以及按 arena 的版本直接向 jemalloc/tcmalloc 取 allocated/active/resident 三档，MEMORY STATS 里的 `allocator.*` 字段就是它。

## 关键取舍


**源码事实：** 全部内存申请经由 `zmalloc.c`，底层分配器在编译期切换。**源码事实：** 有 `HAVE_MALLOC_SIZE` 时无前缀头，否则自建 8 字节前缀。**源码事实：** 用量记账按线程分 8 个专属槽 + 8 个共享槽，专属槽用单写者原子。**源码事实：** 峰值检查以 100KB 为节流粒度，发布用 CAS 循环。**源码事实：** RSS 在 7 类平台上分别实现，兜底返回 `zmalloc_used_memory()`。**源码事实：** 私有脏页靠读 `/proc/self/smaps`。**源码事实：** OOM 处理器是可替换的函数指针，Redis 换成了自己的实现。

**架构推论：** 用「每线程一个缓存行对齐的计数槽」替代一把全局锁，把内存统计的开销从「每次分配都要争锁」降到「每线程一次 load + store」——这是典型的用空间（缓存行填充）换吞吐的做法，代价是 16 个槽位就占掉 16 条缓存行。**架构推论：** 峰值统计节流到 100KB，等于声明「峰值只需要近似准确」——这与 `used_memory` 本身要求精确形成对照，两者的精度需求被明确区分开了。**架构推论：** 「按实际可用字节记账」保证了碎片不会被算成「用户的内存」，但也意味着**用户用不到的内存照样计入 maxmemory 判定**；这是一个偏向「保守限流」的取舍。**架构推论：** OOM 默认 abort 而把替换点留给上层，是把「内存耗尽」当成不可恢复的状态；Redis 换成自己的处理器，说明它认为内存压力是**可恢复的运行时状态**（可以拒绝写、可以淘汰），这与很多数据库把 OOM 当 fatal 不同。主核是多写者引擎，这套分槽记账的思路**可以照搬**（每线程或每分片一个缓存行对齐的计数器），但共享槽位那部分不适合——主核的分片数可能远超 16 个，需要换成「按分片 ID 直接索引」的无锁方案。另一条值得带走的是「**读 `/proc/self/smaps` 拿私有脏页**」这个手段：它是 Linux 上唯一能区分「这块内存是自己写的」与「这块内存只是别人共享的」的低成本方法，对做写时复制优化的存储引擎价值很高。AI 侧则要警惕**记账精度与实际占用的偏差**：Redis 的 `used_memory` 是分配器视角的占用，与「模型权重实际占用」不是一回事；若把 Redis 的内存指标直接当作向量库容量规划依据，会在碎片与元数据上产生系统性高估。

### 可用大小 vs 请求大小

记账采用分配器返回的 usable 大小。jemalloc 的 size class 会给请求多出一些字节：请求 100 得到 128，那么 128 都算进 `used_memory`。好处是 `used_memory` 更接近真实占用、碎片不会藏在「用不到」的地方；代价是用户在 INFO 里看到的 `used_memory` 会略大于他能理解的请求之和，并且 `maxmemory` 的判定是按这个略大的数字。

### 16 个槽与 100KB 的节流

槽位就 16 个：主线程和 IO 线程（专属）拿走前 8 个，其余线程共享后 8 个——这承认了「Redis 的分配线程很少」这一前提，而不是通用的线程安全计数器。峰值检查以 100KB 为粒度，等价于声明「峰值只需要近似」；与之对照，`used_memory` 本身要求精确。RSS 与 smaps 读数是慢操作，每次 serverCron 才取一次 RSS，绝不在数据路径里调用。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/zmalloc.c` | `zmalloc` | 分配入口：适配底层分配器、做溢出与最小尺寸保护、记账，失败时走可替换的 OOM 处理器 |
| `src/zmalloc.c` | `zfree` | 释放入口：按平台取出已分配尺寸后归还，并回退本线程的用量计数 |
| `src/zmalloc.c` | `zrealloc` | 调整尺寸入口：复用内部实现，失败且尺寸非零时触发 OOM 处理 |
| `src/zmalloc.c` | `zmalloc_used_memory` | 用量汇总：累加各线程计数槽位的已分配字节 |
| `src/zmalloc.c` | `zmalloc_get_rss` | 进程常驻内存探测，按平台分别实现，拿不到时退化为已分配用量 |
| `src/zmalloc.c` | `zmalloc_get_private_dirty` | 私有脏页总量探测，读取 smaps 并按字段累加 |
| `src/zmalloc.c` | `zstrdup` | 字符串复制：算长度、申请、拷贝三步 |

### 符号与文件对应

- `src/zmalloc.c`：`used_memory[]`（112）、`init_my_thread_index`（118）、`zmalloc_reserve_thread_slots`（136）、`update_used_memory_entry`（168）、`update_zmalloc_stat_alloc`（181）、`update_zmalloc_stat_free`（223）、`zmalloc_default_oom`（228）、`zmalloc_oom_handler`（235）、`ztrymalloc_usable_internal`（246）、`zmalloc`（284）、`ztrymalloc`（291）、`zmalloc_usable`（298）、`zmalloc_with_flags`（310）、`zcalloc`（430）、`ztryrealloc_usable_internal`（458）、`zrealloc`（545）、`zfree`（585）、`zfree_usable`（605）、`zfree_with_size`（635）、`zstrdup`（654）、`zmalloc_used_memory`（658）、`zmalloc_get_peak_memory`（673）、`zmalloc_get_peak_memory_time`（679）、`zmalloc_get_rss`（774 起）、`zmalloc_get_private_dirty`（1196）。
- `src/zmalloc.h`：`HAVE_MALLOC_SIZE`、`zmalloc_size` 宏（按分配器）、`PREFIX_SIZE`、`HAVE_ALLOC_WITH_USIZE`、`zmalloc_get_rss`、`zmalloc_get_allocator_info`、`zmalloc_set_oom_handler`。
- `src/server.c`：`serverCron`（1539）调用 `zmalloc_get_rss`；main 里 `zmalloc_set_oom_handler(redisOutOfMemoryHandler)`（8523）；`src/childinfo.c`：fork 子进程里 `zmalloc_get_private_dirty(-1)`（71）。

## 参考


- [Redis 源码：zmalloc.c](https://github.com/redis/redis/blob/unstable/src/zmalloc.c)
- [Redis 源码：zmalloc.h](https://github.com/redis/redis/blob/unstable/src/zmalloc.h)
- [Redis 文档：内存优化](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/)

- [Redis 源码：src/zmalloc.c（分配、记账与 RSS）](https://github.com/redis/redis/blob/unstable/src/zmalloc.c)
- [Redis 源码：src/zmalloc.h（编译期能力与接口）](https://github.com/redis/redis/blob/unstable/src/zmalloc.h)
- [Redis 文档：内存优化（INFO memory 指标）](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/)

## 与主核 / AI 的关系

这一页对主核最有价值的是**「内存统计不是一个数，而是三个数」**这个区分：`zmalloc_used_memory` 是进程分配器视角的占用，`zmalloc_get_rss` 是操作系统视角的常驻，`zmalloc_get_private_dirty` 是「自己写脏的页」。三者能回答完全不同的问题——「我分配了多少」「我实际占着多少物理页」「我改动了多少共享页」。主核的多模态场景里这三者差距极大：模型权重是 mmap 出来的（RSS 大但 zmalloc 记账小），向量索引是堆上的（两者接近），而写时复制会制造「RSS 大但不是自己写脏的」的假象。把这三个数分开报，比报一个「内存占用」有用得多。

第二条是**「按线程分槽记账 + 缓存行填充」**这条无锁统计法，主核可以直接借用：多线程写入引擎里，每分片一个 `alignas(64)` 的计数器，统计时逐槽求和，不必引入全局锁。Redis 这版只留了 16 个槽是因为它的线程模型简单，主核需要按分片数扩展。

第三条是 `zmadvise_dontneed` 这个具体手段：在 fork 子进程里主动把不再需要的页还给内核，避免父进程后续修改这些共享页时触发写时复制。主核若用进程级隔离做多租户或快照，这条手段能显著降低 CoW 带来的内存放大。

AI 侧最实用的一条是**「私有脏页」这个指标**：Redis 用它来量化 fork 子进程写坏了多少共享页，从而判断 bgsave / AOF rewrite 期间内存膨胀的来源。做向量检索系统时，若用 mmap 加载索引文件并 fork 做查询隔离，同样可以用私有脏页判断「子进程是不是把索引页都写脏了」——这比只看 RSS 精准得多。
