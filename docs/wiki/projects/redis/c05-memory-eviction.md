---
project: redis
feature: memory-eviction
page_type: feature
schema_version: 2
refs:
  - path: src/evict.c
    symbols: [performEvictions]
---

# 内存淘汰

<figure class="wiki-viz" data-viz="redis-c05-memory-eviction" data-kind="flow-chart" data-title="# 内存淘汰"></figure>

## 一句话职责

当进程用内存超过 `maxmemory` 时，Redis 按配置的淘汰策略挑出「最该被回收」的键并删掉，回收过程有采样近似、有时间预算、有跨调用的续跑机制，目标是先把内存拉回限制内而不是一次性解决。

## 先讲个场景

客户端执行一条会大量写入的命令，服务端内存逼近 `maxmemory`。在命令真正执行之前，`performEvictions` 先判断内存是否超限、能不能靠淘汰一些键腾出空间。它的返回有三个：`EVICT_OK` 表示没问题（或者现在不适合淘汰，此时它给出的是一个"假装没问题"的结果）；`EVICT_RUNNING` 表示仍然超限、但淘汰还在进行中；`EVICT_FAIL` 表示超限且已经没有可淘汰的键了。它的目标并不是一次性把内存降到线下——文档注释说得很清楚："improve the memory situation - not to immediately resolve it"。如果一次调用里腾出的内存还不够，它会启动一个 ae 时间事件，继续分批淘汰直到达标或无可淘汰。淘汰什么由策略决定：Redis 不维护精确的全局 LRU 链表，而是用**采样近似**——每次随机采一小批键，算一个"该淘汰程度"的分数，放进一个容量为 16 的候选池 `EvictionPoolLRU`，从池里取分数最高（最该淘汰）的那个键删掉；删完再采、再选，循环到释放够多或时间用完为止。

## 数据结构长什么样


### 候选池

`EvictionPoolLRU` 是一个长度为 `EVPOOL_SIZE`（16）的静态数组，每个条目是 `evictionPoolEntry`：`key`（sds 键名）、`idle`（按策略算出的分数，越大越该淘汰）、`dbid`（属于哪个库）、`slot`（键所在槽位）以及 `cached`（块尾的定长小缓冲，键名短时直接拷进这里以复用分配）。池按 `idle` 升序排列，最右端是最佳候选；**池在多次 `performEvictions` 调用之间保持**，以便累积多次采样得到的候选，提高近似的质量。代价是池里的键可能后来被删了（ghost）或被标为 NO-EVICT，取出时必须用 `kvstoreDictFind` 重新确认。

### 分数怎么算

策略不同，「分数」不同，但都用同一个字段 `idle`、同一个方向「越大越该淘汰」：LRU/LRM 用 `estimateObjectIdleTime(kv)`（离上次访问越久越大）；LFU 用 `255 - LFUDecrAndReturn(kv)`（把频率取反，所以低频键分数高）；`volatile-ttl` 用 `ULLONG_MAX - kvobjGetExpire(kv)`（越早到期的分数越高）。LRU 的时钟精度 `LRU_CLOCK_RESOLUTION` 是一千毫秒——访问时间只粗粒度更新，所以空闲时间也是近似的。

### 内存计算的四个量

`getMaxmemoryState` 输出：`total`（`zmalloc_used_memory()` 报告的总量）、`logical`（扣掉不计数部分后的已用内存）、`tofree`（`mem_used - maxmemory`，需要释放的量）、`level`（已用与上限之比）。不计数部分由 `freeMemoryGetNotCountedMemory` 给出：AOF 缓冲、复制积压缓冲中超出 `repl-backlog-size` 的部分、以及槽位迁移客户端的输出缓冲。结构上淘汰循环只用一个计数 `mem_freed` 累加每次释放的内存，并和 `mem_tofree` 比较是否还要继续。

### 池条目里的缓存 sds

池条目的 `cached` 是一段定长的字符数组，紧跟在结构里，用来就地存放短的键名（长度不超过 `EVPOOL_CACHED_SDS_SIZE`）。sds 的头部就写在这段内存的开头，键名字节跟在后面；入池时若键名够短，就把键名复制进来并写好长度，让 `key` 指针指向 `cached`；取出时判断 `key != cached` 决定是否需要 `sdsfree`。这样在频繁采样时避免为每个样本分配与释放一个 sds。也正因为缓存与 key 指针可能不同，条目在被覆盖时（中间插入右移或左移挤掉最差者）要把 `cached` 指针保存下来再 `memmove`，并在释放旧 key 时避免释放 `cached`。

### 候选池之外的状态

- `isEvictionProcRunning`（静态）：是否已经有一个淘汰时间事件在跑；`startEvictionTimeProc` 只在它为假时注册，避免重复注册。
- `next_db`（函数内静态）：随机策略下轮流访问各数据库的起点。
- `server.stat_last_eviction_exceeded_time`、`server.stat_total_eviction_exceeded_time`：这次超限开始时刻与累计超限时长。
- `server.stat_evictedkeys`（由 `deleteEvictedKeyAndPropagate` 与通知更新）、`server.maxmemory_samples`、`server.maxmemory_eviction_tenacity`、`server.lazyfree_lazy_eviction`。
- 策略位：`MAXMEMORY_FLAG_ALLKEYS`（从主字典采样）与 `MAXMEMORY_FLAG_LRU`/`MAXMEMORY_FLAG_LFU`/`MAXMEMORY_FLAG_LRM`，以及 `MAXMEMORY_NO_EVICTION`、`MAXMEMORY_VOLATILE_TTL`、`MAXMEMORY_ALLKEYS_RANDOM`、`MAXMEMORY_VOLATILE_RANDOM`。

## 机制是什么



`src/evict.c` 的 `performEvictions` 是这条链路的唯一入口。函数的文档注释把定位写得很清楚：「Check that memory usage is within the current "maxmemory" limit. If over "maxmemory", attempt to free memory by evicting data (if it's safe to do so).」

注释还点明了它**不是**一次性的修复：「The goal of this function is to improve the memory situation - not to immediately resolve it.」——如果一轮下来还没降到限制内，就启动一个 ae 时间事件继续淘汰，直到达标或无可淘汰。

返回值有三个：`EVICT_OK`（内存没问题，或现在不适合淘汰）、`EVICT_RUNNING`（仍然超限，但淘汰还在进行中）、`EVICT_FAIL`（超限且无可淘汰物）。

策略上，Redis 不维护精确的全局 LRU 链表，而是用**采样近似**：注释说「Redis uses an approximation of the LRU algorithm that runs in constant memory. Every time there is a key to expire, we sample N keys (with N very small, usually in around 5) to populate a pool of best keys to evict of M keys」。候选池大小是常量 `EVPOOL_SIZE`（源码里定义为 16），采样数量是配置项 `maxmemory-samples`（默认 5，可配范围 1 到 64）。

本页只讲键级淘汰流程。客户端级驱逐在 b06，过期扫描在 c04，内存分配器本身在 e07。

### 为什么是采样近似

精确的全局 LRU 需要一个随每次访问更新的链表，每个键的每次读都要动链表节点，内存与时间开销都按访问次数线性增长。Redis 用一个对象内 24 位的 `lru` 字段（16 位访问时间加 8 位对数频率）记录访问时间与频率，淘汰时只随机采一批样本来估计「谁最久没访问」：采到的样本里挑分数最高的删掉。采样数越大近似越准但耗时越多，`maxmemory-samples` 默认 5（可配 1 到 64）。候选池保留 16 个各次采样里分数最高的候选，跨调用累积，使「从多次采样里挑一个」比「每次重新采再挑」更接近真正的 LRU。直方图的代价是 O(采样数) 而不是 O(键数) 的常数空间。

### 不撞上 `EVICT_FAIL` 的策略选择

各种策略之间的差别集中在采样的键集合与分数：`allkeys-*` 从主字典采样，`volatile-*` 从过期字典采样；`lru` 与 `lfu` 用对象上那个复用字段写出的访问信息算分数，`ttl` 用对象里过期时间戳的倒数，`random` 不看分数直接随机选。它们共用一个候选池、一个删除与传播路径，所以切换到哪种策略只改变「怎么选受害者」，不改「删掉之后怎么做」。当可淘汰的键比需要的少时，返回 `EVICT_FAIL`、或在 `blessed_blocked` 情形下允许有限超限；`EVICT_RUNNING` 则意味着还有时间事件在后台继续。

## 怎么实现的


**先判断能不能淘汰。** `isSafeToPerformEvictions` 有四个否决条件：正在执行超时的长命令（`isInsideYieldingLongCommand()`）或正在载入数据（`server.loading`）时返回 0；本实例是副本且配置了忽略 maxmemory（`server.repl_slave_ro` 路径上的 `repl_slave_ignore_maxmemory`）时返回 0——注释说「默认副本应该忽略 maxmemory，只是做主节点的精确镜像」；当前客户端带 `CLIENT_MASTER` 与 `CLIENT_ASM_IMPORTING`（槽位迁移的数据导入）时返回 0，注释解释这是为了避免迁移因淘汰失败而出错；`PAUSE_ACTION_EVICT` 动作被暂停时返回 0。注意返回 0 时 `performEvictions` 直接给出 `EVICT_OK`——注释写明「we don't goto update_metrics here because this check skips eviction as if it wasn't triggered. it's a fake EVICT_OK」。

**算还差多少内存。** `getMaxmemoryState` 报的 `mem_reported` 是 `zmalloc_used_memory()`；随后减掉 `freeMemoryGetNotCountedMemory()` 得到 `mem_used`。被减掉的部分是 AOF 缓冲、超过 backlog 部分的复制缓冲、以及槽位迁移客户端的输出缓冲。`freeMemoryGetNotCountedMemory` 的注释解释了为什么不能把它们算进已用内存：「the eviction should use mostly data size, because it can cause feedback-loop when we push DELs into them, putting more and more DELs will make them bigger, if we count them, we need to evict more keys, and then generate more DELs, maybe cause massive eviction loop, even all keys are evicted.」需要释放的量是 `mem_tofree = mem_used - server.maxmemory`。

**策略不匹配就失败。** 策略是 `MAXMEMORY_NO_EVICTION` 时直接给 `EVICT_FAIL`——注释说「We need to free memory, but policy forbids」。

**时间预算。** `evictionTimeLimitUs` 把配置项 `maxmemory-eviction-tenacity`（0 到 100，默认 10）换算成微秒上限：不大于 10 时是线性映射 `50 * tenacity`（注释写「A linear progression from 0..500us」）；大于 10 且小于 100 时是几何映射 `500.0 * pow(1.15, tenacity - 10.0)`，注释说「A 15% geometric progression, resulting in a limit of ~2 min at tenacity==99」；等于 100 时返回 `ULONG_MAX`，即不限制淘汰时长。

**采样与候选池。** 对 LRU/LFU/LRM 策略与 `MAXMEMORY_VOLATILE_TTL` 策略，候选来自候选池 `EvictionPoolLRU`。池是跨调用持久的，注释说明它是「across performEvictions() calls」保存的，用来提升 LRU 近似的质量。池的填充由 `evictionPoolPopulate` 完成，它从随机选出的槽里取 `maxmemory_samples` 个键，按策略算一个「空闲分」并按升序插入池中：

- LRU/LRM 策略用 `estimateObjectIdleTime`——按 LRU 时钟估算对象多久没被访问；`LRU_CLOCK_RESOLUTION` 是 1000 毫秒。
- LFU 策略用 `255 - LFUDecrAndReturn(kv)`，注释解释「we want to evict keys with lower frequency first. So inside the pool we put objects using the inverted frequency subtracting the actual frequency to the maximum frequency of 255」。
- `MAXMEMORY_VOLATILE_TTL` 策略用 `ULLONG_MAX - kvobjGetExpire(kv)`——注释说「the sooner the expire the better」。
- 分数越高越适合淘汰；池按升序排列，所以最右端是最好的候选。
- 带 NO-EVICT 标记的键（`blessIsNoEvict`）被直接跳过，不计入候选。

采样要遍历**所有数据库**，注释给的理由是「We don't want to make local-db choices when expiring keys, so to start populate the eviction pool sampling keys from every DB.」。每库的采样预算有两个停止条件：本库采到的可淘汰键数达到 `maxmemory_samples` 就停；本库键数小于 `maxmemory_samples*10` 也停——注释说「If there are not a lot of keys in the current db, dict/s may be very sparsely populated, exit the loop without meeting the sampling requirement.」

随机策略（`MAXMEMORY_ALLKEYS_RANDOM` 与 `MAXMEMORY_VOLATILE_RANDOM`）不走候选池，直接随机取键；注释说明它用静态变量 `next_db` 轮流访问各个库。

**挑出受害者。** 从池尾（分数最高）往回找：`kvstoreDictFind` 确认这个键还在，命中就是受害者；没命中就是「ghost」（注释：「the pool may contain keys that no longer exist」），摘掉继续往下找。`performEvictions` 里还有一条针对 NO-EVICT 的补救：池是跨调用持久的，一个键可能在入池时还不是 NO-EVICT，之后被标记了——注释写明「The pool persists across performEvictions() calls, so a key pooled while unblessed may since have been marked NO-EVICT. The entry is already removed from the pool above; skip it as a target and try the next one.」

**全是 NO-EVICT 键时的处理。** 如果采样到的键全部带 NO-EVICT 标记，代码不会立刻放弃：它记一个 `blessed_only_rounds` 计数并重试，直到 `EVICTION_MAX_BLESSED_ONLY_ROUNDS`（源码定义为 8）轮才放弃。注释解释了为什么把检查挪到池扫描之后：「so we can tell two cases apart: 1. sampled nothing at all -> no keys to evict, stop here. 2. sampled keys but all were blessed -> retry, don't stop.」放弃时置 `blessed_blocked = 1`。

**删除受害者。** 动作包在 `enterExecutionUnit(1, 0)` 与 `exitExecutionUnit()` 之间：造一个键对象，调 `deleteEvictedKeyAndPropagate(db, keyobj, &key_mem_freed)`——这个调用同时删键、发 `evicted` 通知、传播 DEL/UNLINK、并返回这次释放的内存量——然后 `postExecutionUnitOperations()` 把传播发出去。`mem_freed` 累加，`keys_freed` 加一。

**每 16 个键检查一次状态。** `if (keys_freed % 16 == 0)` 里做三件事：有副本时 `flushSlavesOutputBuffers()`，注释说「we may start spending so much time here that is impossible to deliver data to the replicas fast enough」；若 `lazyfree-lazy-eviction` 打开（对象在别的线程里释放），就重新查一次内存状态，达标就退出——注释解释「the "mem_freed" amount is computed only across the dbAsyncDelete() call, while the thread can release the memory all the time」；最后若 `elapsedUs(evictionTimer) > eviction_time_limit_us` 就调 `startEvictionTimeProc()` 并跳出——注释说「If we suddenly need to free a lot of memory, don't want to spend too much time here.」

**跨调用续跑。** `startEvictionTimeProc` 用 `aeCreateTimeEvent(server.el, 0, evictionTimeProc, NULL, NULL)` 注册一个时间事件；`evictionTimeProc` 反复调 `performEvictions()`，返回 `EVICT_RUNNING` 就返回 0 表示继续，否则返回 `AE_NOMORE` 让时间事件自行删除。续跑时 `performEvictions` 返回的是 `EVICT_RUNNING` 而不是 `EVICT_OK`。

**失败后的等待。** 结果为 `EVICT_FAIL` 时，若 `bioPendingJobsOfType(BIO_LAZY_FREE)` 非空，说明有些对象正在后台线程里释放，代码会在预算内做短暂等待：每次 `usleep` 最多 1000 微秒，等待期间重新查内存状态，达标就把结果改成 `EVICT_OK`。

**NO-EVICT 造成的超限的宽容处理。** 若因为全是 NO-EVICT 键而失败（`blessed_blocked`），代码允许一定程度的超限：`mem_tofree <= server.maxmemory / EVICTION_OVERUSE_DIVISOR`（源码里 `EVICTION_OVERUSE_DIVISOR` 定义为 4，即 1.25 倍）时把结果改成 `EVICT_OK`。注释写明理由：「the blessing is likely why - failing the write with OOM would punish the user for a limit they deliberately raised. Tolerate a bounded overshoot: let the command run (EVICT_OK) while used memory stays within maxmemory*factor; we reclaim on later commands. Past the factor we still OOM (the hard ceiling).」

**统计与延迟样本。** 结束时若结果是 `EVICT_RUNNING` 或 `EVICT_FAIL` 就开始累计 `stat_last_eviction_exceeded_time`；若变成 `EVICT_OK` 就把它并入 `stat_total_eviction_exceeded_time` 并清零。整段淘汰耗时用 `latencyAddSampleIfNeeded("eviction-cycle", latency)` 记录，等待后台释放那段另记为 `"eviction-lazyfree"`。

**真实调用方。** `src/server.c` 的 `processCommand` 在执行命令前调 `performEvictions()`，条件是 `server.maxmemory` 非零且不在超时的长命令里；返回 `EVICT_FAIL` 时置 `out_of_memory`，随后会拒绝那些会增加内存占用的命令。`src/evict.c` 的 `evictionTimeProc` 是第二个调用方，负责续跑。另一个相关入口是 `src/server.c` 的 `dictResizeAllowed` 调 `overMaxmemoryAfterAlloc`——注释说明「we can stop dict to expand provisionally if used memory will be over maxmemory after dict expands, but to guarantee the performance of redis, we still allow dict to expand if dict load factor exceeds HASHTABLE_MAX_LOAD_FACTOR」。

### 候选池的插入与淘汰

`evictionPoolPopulate` 对每个样本算好分数后，在池里找第一个空位或者第一个分数比它小的位置 `k`；如果 `k == 0` 而池已满，说明这个样本比池里最差的还差，直接丢弃；否则若 `k` 指向空位，直接放下；若插在中间而池右侧还有空位，`memmove` 把 `k` 之后的内容右移一格；若池没有空位，则 `k--`、把 `0..k` 的内容左移一格挤出分数最低的那个。键名长度不超过 `EVPOOL_CACHED_SDS_SIZE` 时拷进该条目自带的 `cached` 小缓冲（存好长度），`pool[k].key = pool[k].cached`，避免每次为键名分配与释放 sds；更长的键才 `sdsdup`。池右端（下标 15）是分数最高的候选，选择时从 15 往下找第一个在库里仍在、且不是 NO-EVICT 的键。`performEvictions` 里对全 NO-EVICT 的采样结果用 `blessed_only_rounds` 计数重试，达到 `EVICTION_MAX_BLESSED_ONLY_ROUNDS`（8）才置 `blessed_blocked` 并放弃；随机策略分支（`ALLKEYS_RANDOM`、`VOLATILE_RANDOM`）则用 `kvstoreGetFairRandomDictIndex` 选槽、`kvstoreDictGetRandomKey` 取键，`next_db` 轮流访问各库。

## 一次操作里数据怎么变



### 一次淘汰循环的数据流

`mem_freed = 0`，条件 `mem_freed < mem_tofree` 成立，进入循环。调用 `evictionPoolPopulate` 用 `kvstoreGetFairRandomDictIndex` 选一个随机的槽位字典、`kvstoreDictGetSomeKeys` 取 `maxmemory_samples` 个样本：每个样本若是 NO-EVICT 直接跳过（不在候选计数里）；否则按策略算分数，按升序插进 16 格池（满且分数最低则丢弃）。采样对每个库都做，直到每库可淘汰样本数够或库内键数太少。随后从池尾往前找：取出条目、把条目从池里摘掉，用 `kvstoreDictFind` 确认键还在——不在就是 ghost，继续往下；还在但现在是 NO-EVICT 也跳过。找到 `bestkey` 后，`enterExecutionUnit` 包住 `deleteEvictedKeyAndPropagate(db, keyobj, &key_mem_freed)`：键从主字典和过期字典里删掉，发 `evicted` 通知，把 DEL/UNLINK 登记传播并刷出；`mem_freed += key_mem_freed`、`keys_freed++`。每删到 16 的倍数时：刷副本输出缓冲、在惰性删除开启时重新查一次内存是否已达标、检查是否超过时间上限。达标后循环结束，返回 `EVICT_OK`。

### 一个 EVICT_RUNNING 如何收尾

假设这次库里键很多、一次调用腾不出 `mem_tofree`。循环里每删 16 个键就检查一次时间：若当前经过的微秒超过 `eviction_time_limit_us`，调 `startEvictionTimeProc` 注册一个零延迟的时间事件 `evictionTimeProc` 并跳出循环。这时 `isEvictionProcRunning` 为 1，函数按 `result = isEvictionProcRunning ? EVICT_RUNNING : EVICT_OK` 给出 `EVICT_RUNNING`，再走到指标更新：`stat_last_eviction_exceeded_time` 为 0 时开始计时。回到事件循环后，这个时间事件立刻被触发，`evictionTimeProc` 又调 `performEvictions`：可能仍然超时，返回 `EVICT_RUNNING`，回调返回 0（表示下次事件延迟为零，继续）；也可能这一趟里 `mem_freed` 已经达到 `mem_tofree`，返回 `EVICT_OK`，回调把 `isEvictionProcRunning` 清 0 并返回 `AE_NOMORE`，时间事件自己删除；指标里把从开始计时到现在的时长累加进 `stat_total_eviction_exceeded_time`，并把起始时刻归零。若某一次返回 `EVICT_FAIL`（无键可淘汰），同样结束时间事件，但 `stat_last_eviction_exceeded_time` 仍不清零——超限状态还在。

### 无可淘汰时的那一次等待

另一条路走到 `cant_free` 标签：`result` 还是 `EVICT_FAIL`。此时如果惰性删除线程里还有未完成的释放任务，`performEvictions` 会在这个标签下做一段短暂的等待：只要 `bioPendingJobsOfType(BIO_LAZY_FREE)` 为真且经过的时间还没到 `eviction_time_limit_us`，就反复查 `getMaxmemoryState`——若已达标就把结果改成 `EVICT_OK` 并跳出；否则 `usleep` 一小段（不超过一毫秒）再查。这段等待有延迟统计 `eviction-lazyfree`。之后若仍是 `EVICT_FAIL` 且标志 `blessed_blocked` 为真（放弃是因为采样只碰到 NO-EVICT 键），再做一次容忍判断：若现在的 `mem_tofree` 不超过 `maxmemory` 除以某个倍数（`EVICTION_OVERUSE_DIVISOR`），就允许这一次超限、返回 `EVICT_OK`；否则保持 `EVICT_FAIL`，调用方据此拒绝会导致内存增长的命令。最后在 `update_metrics` 里统一记录这次的结果对应的超限时长。

## 边界与常见误解

1. **「`EVICT_OK` 表示内存一定在线下」——不一定。** 不适合淘汰时（`isSafeToPerformEvictions` 返回 0）也会给 `EVICT_OK`，注释称之为 fake；另外 NO-EVICT 键迫使放弃时，允许在 `maxmemory` 的超限容忍内仍返回 `EVICT_OK`。
2. **「淘汰会遍历所有键找一个最久没访问的」——不是。** 它随机采样一小批键算分数放进 16 格池，取分数最高者；`maxmemory-samples` 默认 5。
3. **「`volatile-*` 策略下过期字典外的键也会被淘汰」——不会。** `ALLKEYS` 类策略用 `db->keys`，其余用 `db->expires`（只装带 TTL 的键）。
4. **「NO-EVICT 键在所有策略下都不会被选中」——确实不会，但需要特别注意。** 池跨调用持久，一个键入池时不是 NO-EVICT、之后被标记，出池时还会再检查一次；采样全是这类键时会重试最多 8 轮（`EVICTION_MAX_BLESSED_ONLY_ROUNDS`）才放弃。
5. **「时间用完就停了，不用再淘汰」——不。** 超时后 `startEvictionTimeProc` 注册 ae 时间事件，`evictionTimeProc` 反复调 `performEvictions`，`EVICT_RUNNING` 时返回 0 继续；期间 `performEvictions` 的返回值也是 `EVICT_RUNNING`。
6. **「`maxmemory` 按 `zmalloc_used_memory` 直接比」——不。** 要先减去 AOF 缓冲、复制缓冲超出积压的部分、迁移客户端的输出缓冲——否则 DEL 会让这些缓冲变大反过来触发更多淘汰形成死循环。
7. **「副本也会按 `maxmemory` 淘汰」——默认不会。** `server.masterhost && server.repl_slave_ignore_maxmemory` 时直接跳过；槽位迁移导入期间（`CLIENT_ASM_IMPORTING`）同样跳过。

## 关键取舍


**源码事实：** 淘汰是采样近似而非精确 LRU，候选池大小固定为 16，采样数由 `maxmemory-samples` 控制（默认 5）。**源码事实：** 已用内存要扣掉 AOF 缓冲、复制缓冲与迁移客户端输出缓冲，注释给的理由是避免「驱逐循环」。**源码事实：** 淘汰有单次时间预算，由 `maxmemory-eviction-tenacity` 映射而来； tenacity 为 100 时不设上限。**源码事实：** 淘汰删除是否异步由 `lazyfree-lazy-eviction` 决定（默认关闭）。**源码事实：** 每删 16 个键才检查一次时间与内存状态。**源码事实：** 副本默认忽略 maxmemory。**源码事实：** NO-EVICT 键可以造成最多 1.25 倍 maxmemory 的有界超限。**源码事实：** 淘汰结果通过延迟监控的 `eviction-cycle` 与 `eviction-lazyfree` 两个样本暴露。

**架构推论：** 用采样近似换常数内存，是因为精确 LRU 需要在每个键上维护链表指针，对海量小键来说指针开销本身就不可接受；代价是淘汰的对象不一定是理论上最该淘汰的那个，且在访问分布倾斜时会稳定地偏。**架构推论：** 扣掉复制缓冲与 AOF 缓冲是一个「反馈环切断」的设计——淘汰会产生 DEL，DEL 会进入复制流与 AOF，若把这两处内存算进已用量，淘汰量与缓冲增长会互相放大直到把数据全删光。主核若也做内存回收，回收动作本身的日志与通知开销同样需要从配额里排除，否则会出现同样的雪崩。**架构推论：** 「改善而非解决」+ 时间事件续跑，是把一个可能持续数秒的大额回收摊进事件循环，避免单条命令被长时间阻塞；代价是超限状态会持续一段时间，期间写命令可能被拒绝。主核是多写者引擎，可以把回收放到后台线程，但同样需要回答「超限期间读请求怎么办、拒绝策略是什么」这个问题。**架构推论：** NO-EVICT 的 1.25 倍宽容带，说明 Redis 承认「用户主动标记不可回收的键」与「硬性内存上限」存在冲突，选择用有界超限换取用户的标记不被惩罚；主核若提供类似「这张表不参与回收」的能力，必须一并定义超限时的行为，否则标记反而会让写请求被 OOM 拒绝。

### 时间裁剪：tenacity 的三个区间

`maxmemory-eviction-tenacity` 决定一次 `performEvictions` 调用最多花多久：不大于 10 时为线性（`50*tenacity` 微秒，0 到 500，默认 10 → 500 微秒）；大于 10 且小于 100 时为几何增长（`500 * 1.15^(tenacity-10)`，到 99 约两分钟）；等于 100 则无限制（`ULONG_MAX`）。超时就注册时间事件延后继续，而不是把一次命令处理卡在这里——注释说「If we suddenly need to free a lot of memory, don't want to spend too much time here」。代价是内存可能在一小段时间内仍处于超限状态，期间新的写命令可能因 `EVICT_FAIL` 被拒绝（`EVICT_RUNNING` 允许继续）。这种「把超限时间摊开来」的取舍，等价于一个隐式的队列：当前命令先返回，后续由事件循环慢慢清。

### 把 DEL 缓冲排除在已用内存之外

淘汰会产生 DEL 命令，DEL 会进入复制缓冲或 AOF 缓冲；如果这些缓冲也算进已用内存，淘汰每释放一点又推高已用内存，就会越淘汰越要淘汰。因此 `getMaxmemoryState` 用 `freeMemoryGetNotCountedMemory` 把三类缓冲从已用内存里扣掉。代价是总量上可能超过 `maxmemory` 一点，但避免了反馈环导致把全部键淘汰光。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `src/evict.c` | `performEvictions` | 键级淘汰的主体：安全判定、内存缺口计算、采样选候选、删除与传播、时间预算与跨调用续跑 |

### 符号与文件对应

- `src/evict.c`：`performEvictions`（约 543 行）、`evictionPoolPopulate`（139）、`estimateObjectIdleTime`、`LFUDecrAndReturn`、`evictionPoolAlloc`（117）、`EvictionPoolLRU`、`getMaxmemoryState`（395）、`freeMemoryGetNotCountedMemory`（329）、`overMaxmemoryAfterAlloc`（436）、`isSafeToPerformEvictions`（479）、`evictionTimeLimitUs`（502）、`startEvictionTimeProc`（467）、`evictionTimeProc`（453）、`isEvictionProcRunning`；常量 `EVPOOL_SIZE`、`EVPOOL_CACHED_SDS_SIZE`、`EVICTION_MAX_BLESSED_ONLY_ROUNDS`、`LRU_CLOCK_RESOLUTION`。
- `src/db.c`：`deleteEvictedKeyAndPropagate`；`src/server.h`：`MAXMEMORY_*` 策略位、`PAUSE_ACTION_EVICT`、`server.maxmemory_eviction_tenacity`、`server.maxmemory_samples`、`server.lazyfree_lazy_eviction`。
- `src/ae.c`：`aeCreateTimeEvent`；`src/server.c`：`call()` 之前的 `performEvictions` 调用点。

### 与内存相关的查看入口

`getMaxmemoryState` 和 `overMaxmemoryAfterAlloc` 也被 `INFO memory` 的组装代码使用：前者输出 `used_memory`、`used_memory_rss`、`maxmemory` 与「距离上限百分比」相关的字段。测试可以通过 `INFO` 看 `evicted_keys`（`stat_evictedkeys`）、`eviction_cycle` 延迟样本与 `used_memory`；配置检查可以用 `maxmemory-eviction-tenacity` 与 `maxmemory-samples` 调整并观察淘汰多少键耗时多久。`server.c` 的命令分发里在 `call()` 之前调 `performEvictions` 并判断返回值的分支是理解「OOM 错误如何出现」的入口。

## 参考



- [Redis 源码：evict.c](https://github.com/redis/redis/blob/unstable/src/evict.c)
- [Redis 文档：内存优化](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/)
- [Redis 文档：配置 maxmemory 与淘汰策略](https://redis.io/docs/latest/develop/reference/eviction/)
- [Redis 命令：CONFIG GET](https://redis.io/docs/latest/commands/config-get/)

- [Redis 源码：src/evict.c（performEvictions 与候选池）](https://github.com/redis/redis/blob/unstable/src/evict.c)
- [Redis 配置参考：maxmemory 与 maxmemory-policy](https://redis.io/docs/latest/operate/oss_and_stack/management/config-file/)
- [Redis 文档：淘汰策略与 maxmemory-samples / maxmemory-eviction-tenacity](https://redis.io/docs/latest/develop/reference/eviction/)

- [Redis 文档：memory 相关命令与配置说明（maxmemory-samples）](https://redis.io/docs/latest/operate/oss_and_stack/management/config-file/)
- [Redis 命令文档：INFO（memory 段字段）](https://redis.io/docs/latest/commands/info/)
- [Redis 源码：src/server.h 的 maxmemory 策略常量](https://github.com/redis/redis/blob/unstable/src/server.h)

## 与主核 / AI 的关系

Redis 这套淘汰是「命令执行前的同步检查 + 有预算的采样回收 + 事件循环续跑」的组合，主核做向量段的内存回收时，有两点值得直接借用：一是把回收动作自身的日志/通知开销从配额里排除（Redis 扣 AOF 与复制缓冲就是切断反馈环），二是回收超限期间要有明确的降级语义而不是让请求无限失败。

但 Redis 的候选池是「键」粒度的，池固定 16 项、采样默认 5 个键；主核的多模态对象是向量段，回收的最小单位是页或段，采样近似的误差会被放大——按段回收时，一次误判就可能释放或占用大量内存，因此主核更适合在段/页粒度上做精确的引用计数与空闲空间管理，而不是把 Redis 的采样近似照搬过来。

AI 侧若用 Redis 承担向量缓存的容量控制，`maxmemory` 淘汰会与向量 TTL 过期同时作用于同一批键，两者的顺序决定了「还没过期但被淘汰」和「已过期但没被回收」这两类偏差各自有多大。淘汰策略若设成 `volatile-ttl`，只有带 TTL 的键参与淘汰——这对纯缓存是合适的，但对混放了业务键与缓存键的实例是一次误伤。
