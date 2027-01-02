---
project: redis
feature: client-eviction
page_type: feature
schema_version: 2
refs:
  - path: src/server.c
    symbols: [clientEvictionAllowed]
---

# 客户端按内存驱逐

<figure class="wiki-viz" data-viz="redis-b06-client-eviction" data-kind="flow-chart" data-title="# 客户端按内存驱逐"></figure>

## 一句话职责

给「客户端占用的内存总量」设一个上限，超了就从占用最大的客户端开始断开——但主库连接、副本连接和被显式保护的客户端永远不在可驱逐之列。

## 先讲个场景


键的内存由 `maxmemory` 管，淘汰算法在 `src/evict.c`；但客户端（连接的输入输出缓冲、命令参数、订阅名表）自身占的内存是另一笔账，由独立的 `maxmemory-clients` 管。当所有普通客户端与订阅客户端占的内存总量超过这个限额，Redis 就要"踢掉"一些连接——不是删数据、不是淘汰键，而是直接关掉占用内存最多的那些客户端的连接。这条链路的入口是 `clientEvictionAllowed(c)`：它先回答"这个客户端允许被驱逐吗"（功能开关是否打开、是否被标记 `CLIENT_NO_EVICT`、有没有真实连接、类型是普通还是订阅），只有回答"是"的客户端才会被放进按内存大小分桶的索引里（`clientMemUsageBucket`），驱逐时才能被看到。驱逐本身 `evictClients` 从桶数组的最后一个（最大）桶开始，逐个取客户端 `freeClient`，每踢一个就把总量减下来，直到回落到限额之下。

键的内存由 `maxmemory` 管，淘汰算法在 `src/evict.c`；但客户端自身的占用是另一笔账，由独立的 `maxmemory-clients` 管。当所有普通客户端与订阅客户端占的内存总量超过这个限额，Redis 要「踢掉」一些连接——不是删数据、不是淘汰键，而是直接关掉占用内存最多的那些客户端的连接。链路的入口是 `clientEvictionAllowed(c)`：功能是否打开、客户端是否被标记 `CLIENT_NO_EVICT`、有没有真实连接、类型是普通还是订阅。只有放行的客户端才会被放进按大小分桶的索引 `clientMemUsageBucket` 里，驱逐时才看得见它们。`evictClients` 从桶数组末尾（最大）的桶开始，逐个取出来 `freeClient`，每踢一个就把总量减下来，直到回落到限额以下。

## 数据结构长什么样


### 桶结构

`clientMemUsageBucket` 只有两个字段：`list *clients`（桶内客户端链表）与 `size_t mem_usage_sum`（这些客户端的内存合计）。桶数组挂在 `server.client_mem_usage_buckets`，长度 `CLIENT_MEM_USAGE_BUCKETS = 1 + CLIENT_MEM_USAGE_BUCKET_MAX_LOG - CLIENT_MEM_USAGE_BUCKET_MIN_LOG`（33-15+1 = 19 个桶）。桶下标来自一次 `log2`：`bucket_idx = 8*sizeof(size_t) - clz(mem)`，先钳到 15..33，再减 15。于是下标 0 对应几十 KB、下标最大的对应 4GB 以上，大小翻一倍进下一个桶、减半退一个桶——不需要排序就能找到「最大的那批客户端」。初始化在 `initServer` 里仅当 `server.maxmemory_clients != 0` 时调用 `initServerClientMemUsageBuckets`，否则数组为 NULL、`evictClients` 开头判空直接返回。

### 客户端上的记账字段

每个客户端记有 `last_memory_usage`（上次统计到的内存占用）、`last_memory_type`（上次统计时的客户端类型）、`last_memory_shared` / `last_memory_unshared`（共享与非共享回复字节）、`last_watch_pubsub_mem`、指向自己所在桶的 `mem_usage_bucket` 与桶内链表节点 `mem_usage_bucket_node`。更新内存时 `updateClientMemoryUsage` 先把旧值从 `server.stat_clients_type_memory[旧类型]` 减去、再加入新值，并同步共享/非共享合计；桶内则 `mem_usage_sum` 加减、必要时把客户端节点从旧桶链表摘下插到新桶尾部。

### 全局总量与限额

`server.stat_clients_type_memory[4]` 按四个类别累计当前各客户端的占用；`evictClients` 拿的是其中普通与订阅两类之和，再减去 `stat_clients_watch_pubsub_shared_overcount`（watch 键与订阅名共享部分的重复计数）。限额由 `getClientEvictionLimit` 现算：正数 `maxmemory-clients` 直接用；负数表示占 `maxmemory` 的百分比（`maxmemory * (-maxmemory-clients) / 100`，需 `maxmemory > 0`）；为 0 或算不出则返回 0（关闭）。算出的结果不足 128 KB 时抬到 128 KB，避免配置太小导致根本连不上服务器。

### 桶里节点的类型与数组形状

桶数组里每一项都是 `{客户端链表, 字节合计}`；客户端结构体里则有一个指向自己所在桶的指针和一个桶内链表节点。入桶时先看客户端原来在不在某个桶里：在就先把它的字节从旧桶合计里扣掉，再看新大小对应的桶是否就是原来的桶——是就只更新合计、把指针挂上，不必移动节点；否则先从旧桶链表摘下来，再插到新桶尾部并记下新节点。因此每个客户端的桶归属完全由它的 `last_memory_usage` 决定，而 `last_memory_usage` 由上一次内存更新写入。驱逐时不需要读客户端的实时内存，直接取这个字段即可。

### 类型合计数组与桶的关系

`stat_clients_type_memory` 是四格的数组，按客户端类别（普通、副本、订阅、主节点）累加当前在册客户端的占用。这个数组与桶数组是两套并行的「账」：数组负责判断「总量是否超过限额」，桶负责回答「先踢谁」。更新一个客户端的内存时两套账都要动：数组（按类型扣旧加新）以及桶（按大小扣旧加新）。这也解释了为什么 `clientEvictionAllowed` 返回假时两套账都没有它的份——它不入桶、不进这两格的合计。

## 机制是什么


键的内存有 `maxmemory` 管（键级淘汰在 `src/evict.c`），**客户端自身的内存**则由另一个独立的上限 `maxmemory-clients` 管：当所有普通客户端与 pubsub 客户端占用的内存总量超过这个上限时，Redis 按占用从大到小踢连接，直到降回上限以下。

`clientEvictionAllowed` 是这条链路的**准入闸门**——它回答「这个客户端允许被驱逐吗」。判定结果不只影响驱逐本身，还影响这个客户端**会不会被纳入内存统计桶**（不可驱逐的客户端根本不入桶）。

本页只讲客户端级驱逐。键级 `maxmemory` 淘汰是另一条路径；单个客户端的输出缓冲越界判定在 b03。

### 为什么客户端内存要有独立上限

服务器的内存由几方共同消耗：键空间、复制积压缓冲、客户端缓冲。键级 `maxmemory` 通常给了驱动器足够好的淘汰目标；但如果客户端（尤其是订阅客户端——消息可以无限积压，或开了输出缓冲的慢客户端）不读回复，客户端内存会在键空间之外持续增长。给客户端总量单独设一个上限，并在这笔账上按「连接」为单位施压（关闭连接，而不是丢弃键），是驱动之外唯一能动作的地方——键还在，只是那个顽固的连接被断掉。准入闸门与分桶索引让这件事变成 O(桶数) 的粗粒度挑选，而不是每次都全量扫描并按大小排序。

## 怎么实现的


**准入闸门 `clientEvictionAllowed`。** 函数体只有几行：

```c
int clientEvictionAllowed(client *c) {
    if (server.maxmemory_clients == 0 || c->flags & CLIENT_NO_EVICT || !c->conn) {
        return 0;
    }
    int type = getClientType(c);
    return (type == CLIENT_TYPE_NORMAL || type == CLIENT_TYPE_PUBSUB);
}
```

三个否决条件：

- `server.maxmemory_clients == 0`——驱逐功能整体关闭。
- `c->flags & CLIENT_NO_EVICT`——客户端被显式标记为不可驱逐。`CLIENT_NO_EVICT` 在 `src/server.h` 里定义为 `(1ULL<<43)`，注释是「This client is protected against client ...」（客户端自己可以用 `CLIENT NO-EVICT` 打开这个标志）。
- `!c->conn`——没有连接的假客户端没有可断的连接。

然后是类型判定。`getClientType`（定义在 `src/networking.c`）把客户端分成四类，函数注释列得很清楚：`CLIENT_TYPE_NORMAL`（普通客户端，含 MONITOR）、`CLIENT_TYPE_SLAVE`（副本）、`CLIENT_TYPE_PUBSUB`（订阅了发布订阅通道的客户端）、`CLIENT_TYPE_MASTER`（代表我们上游主库的连接）。实现上先看 `CLIENT_MASTER` 标志，再看 `CLIENT_SLAVE`（但 MONITOR 虽然被打上副本标志，对外按普通客户端暴露），再看 `CLIENT_PUBSUB`，最后落到普通。

**只有 `CLIENT_TYPE_NORMAL` 与 `CLIENT_TYPE_PUBSUB` 允许被驱逐**——主库连接与副本连接都不允许。

**内存桶。** `clientMemUsageBucket`（`src/server.h`）就是一个 `{list *clients; size_t mem_usage_sum;}` 的结构。分桶函数 `getMemUsageBucket(mem)` 做的事是一次 log2：

```c
int size_in_bits = 8*(int)sizeof(mem);
int clz = mem > 0 ? __builtin_clzl(mem) : size_in_bits;
int bucket_idx = size_in_bits - clz;
if (bucket_idx > CLIENT_MEM_USAGE_BUCKET_MAX_LOG) bucket_idx = CLIENT_MEM_USAGE_BUCKET_MAX_LOG;
else if (bucket_idx < CLIENT_MEM_USAGE_BUCKET_MIN_LOG) bucket_idx = CLIENT_MEM_USAGE_BUCKET_MIN_LOG;
bucket_idx -= CLIENT_MEM_USAGE_BUCKET_MIN_LOG;
return &server.client_mem_usage_buckets[bucket_idx];
```

注释解释了这个设计的意图：「如果一个客户端的内存占用翻倍，它就移到下一个桶；如果减半，就往下移一个桶。」桶的下界是 `CLIENT_MEM_USAGE_BUCKET_MIN_LOG`（`src/server.h` 定义为 15，对应 32KB），上界是 `CLIENT_MEM_USAGE_BUCKET_MAX_LOG`（33，对应 4GB），桶的总数 `CLIENT_MEM_USAGE_BUCKETS` 由这两个常量算出（`1+33-15`）。

桶数组由 `initServerClientMemUsageBuckets`（`src/server.c`）分配，在 `initServer` 里当 `server.maxmemory_clients != 0` 时调用；`freeServerClientMemUsageBuckets` 负责释放。

**入桶与出桶。** `updateClientMemUsageAndBucketInternal` 的第一件事就是用准入闸门的结果决定去留：

```c
int allow_eviction = clientEvictionAllowed(c);
removeClientFromMemUsageBucket(c, allow_eviction);
if (!allow_eviction) {
    updateClientWatchPubsubMemoryUsage(c);
    return 0;
}
```

`removeClientFromMemUsageBucket(c, allow_eviction)` 的注释写得很直白：**如果这个客户端不能被驱逐，就把它从内存桶里移除**。也就是说——不可驱逐的客户端既不会被踢，也不会占用「可驱逐内存」的统计口径。

函数头的注释还点出一个已知偏差：它会过滤掉 no-evict、主库、副本三类客户端（无论驱逐是否开启），所以这几类客户端在 `INFO` 里的内存数值可能过时。

**限额 `getClientEvictionLimit`（`src/networking.c`）。**

```c
size_t maxmemory_clients_actual = SIZE_MAX;
if (server.maxmemory_clients < 0 && server.maxmemory > 0) {
    maxmemory_clients_bytes = (double)server.maxmemory * -(double)server.maxmemory_clients / 100;
    ...
} else if (server.maxmemory_clients > 0)
    maxmemory_clients_actual = server.maxmemory_clients;
else
    return 0;
if (maxmemory_clients_actual < 1024*128)
    maxmemory_clients_actual = 1024*128;
```

三种模式：`maxmemory-clients` 为负数时按 `maxmemory` 的百分比换算；为正数时直接作为字节数；为 0 时返回 0（不驱逐）。下限被钳到 128KB，注释解释原因：「不允许 `maxmemory-clients` 太小，以免出现我们完全无法与服务通信的糟糕配置」。

**驱逐循环 `evictClients`（`src/networking.c`）。** 它有两个真实调用点：

- `src/server.c` 的 `beforeSleep`——注释是「Disconnect some clients if they are consuming too much memory.」（见 a02）。
- `src/server.c` 的 `processCommand`——注释写明「We do this before key eviction, after the last command was executed and consumed some client output buffer memory.」，即在**键级淘汰之前**、在最后一条命令执行完并消耗掉一些客户端输出缓冲之后做客户端驱逐。紧接着的代码处理了一个自我驱逐的边界：`if (server.current_client == NULL) return C_ERR;`，注释是「If we evicted ourself then abort processing the command」——如果被踢掉的正好是当前正在服务自己的客户端，就中止这条命令的处理。

它的骨架是：

```c
if (!server.client_mem_usage_buckets) return;
int curr_bucket = CLIENT_MEM_USAGE_BUCKETS-1;      /* 从最大的桶开始 */
listRewind(server.client_mem_usage_buckets[curr_bucket].clients, &bucket_iter);
size_t client_eviction_limit = getClientEvictionLimit();
if (client_eviction_limit == 0) return;
while (subtractClientsWatchPubsubOvercount(
           server.stat_clients_type_memory[CLIENT_TYPE_NORMAL] +
           server.stat_clients_type_memory[CLIENT_TYPE_PUBSUB]) >= client_eviction_limit) {
    ...
}
```

循环条件读的是**两类可驱逐客户端的内存统计之和**，再减去 `subtractClientsWatchPubsubOvercount` 扣掉的部分——那个字段的注释是「被多于一个客户端持有的 WATCH 键与 Pub/Sub 名字带来的重复计费」。

桶内的处理：

```c
client *c = ln->value;
size_t last_memory = c->last_memory_usage;
int tid = c->running_tid;
if (tid != IOTHREAD_MAIN_THREAD_ID) {
    pauseIOThread(tid);
    updateClientMemUsageAndBucket(c);
}
if (c->last_memory_usage >= last_memory ||
    c->mem_usage_bucket == &server.client_mem_usage_buckets[curr_bucket])
{
    sds ci = catClientInfoString(sdsempty(),c);
    serverLog(LL_NOTICE, "Evicting client: %s", ci);
    freeClient(c);
    sdsfree(ci);
    server.stat_evictedclients++;
}
```

两处细节都有注释支撑。**其一**：客户端在 I/O 线程上时要先 `pauseIOThread` 并**重新**计算内存与桶。注释解释：内存用量与桶只在主线程里更新（处理命令时、`clientsCron` 里），可能已经滞后；不重算就可能「错误地驱逐」那些内存其实已经降下来的客户端。

**其二**：真正的驱逐条件是「内存没有下降 **或** 还在当前这个桶里」。重算之后如果内存确实降了、并且已经挪到了更小的桶，就跳过这个客户端。

踢掉之后若是 I/O 线程上的客户端，要 `resumeIOThread(tid)` 并**重置迭代器**——注释说明：更新内存用量与释放客户端都可能改变桶链表的 `next` 指针。

桶遍历完则 `curr_bucket--` 降一档并 `listRewind` 重新开始；降到底部仍超限时，记一条 `LL_WARNING` 日志「Over client maxmemory after evicting all evictable clients」并 `break`。

**配置切换 `applyClientMaxMemoryUsage`（`src/config.c`）。** `CONFIG SET maxmemory-clients` 会触发它。逻辑是：从 0 改成非 0 时先 `initServerClientMemUsageBuckets()` 建桶，然后遍历全部客户端逐个 `updateClientMemUsageAndBucket(c)`；从非 0 改成 0 时则对每个客户端 `removeClientFromMemUsageBucket(c, 0)`（第二个参数 0 表示「移除出桶」），最后 `freeServerClientMemUsageBuckets()` 释放桶数组。全过程包在 `pauseAllIOThreads()` / `resumeAllIOThreads()` 之间。

**退化路径。** 所有可驱逐客户端都踢完、内存仍超上限时，Redis **只记一条 WARNING 日志**，不做任何其它处置——主库连接与副本连接不会被踢（准入闸门挡住了），未认证或异常状态的客户端也不会被踢。这是有意的：宁可超限也不破坏复制链路。

### 更新追踪与分桶的调用链

`updateClientMemUsageAndBucket(c)` 在命令执行后、`clientsCron` 轮到时被调，它内部先 `clientEvictionAllowed(c)` 判断准入；不允许就 `removeClientFromMemUsageBucket(c, 0)` 摘掉并返回。允许时先算 `mem = getClientMemoryUsage(c)`，执行 `updateClientMemoryUsage(c)` 把旧类型、旧内存值从 `stat_clients_type_memory` 减去，把新值加上，并同步共享/非共享合计到 `stat_clients_shared_memory` / `stat_clients_unshared_memory`；再 `getMemUsageBucket(c->last_memory_usage)` 取桶，把 `mem` 累加到桶的 `mem_usage_sum`，若桶变了就把客户端的桶内节点从旧桶链表摘下、插进新桶链表尾部。另有 `updateClientWatchPubsubMemoryUsage(c)` 处理 WATCH 键与订阅名这段内存的增量变化，并按同一规则在桶间移动节点。驱逐本身在 `evictClients`：从最大的桶开始做 `listNext` 取客户端，遇到 IO 线程客户端会先 `pauseIOThread(tid)` 并重算内存，用「内存没降或仍在原桶」来避免误踢已变小的客户端；每个桶结束后 `curr_bucket--`。

## 一次操作里数据怎么变


### 一次驱逐的完整动作

设在 `beforeSleep` 里（写完回复之后也会调 `evictClients`）。这时普通与订阅客户端的占用合计（扣掉共享重复计数）超过了限额。函数从最后一个桶（最大占用）的链表头开始取一个客户端：记下它上次的内存值与所在线程。若它当前由 IO 线程处理，就先暂停该 IO 线程，并用 `updateClientMemUsageAndBucket(c)` 重新按客户端的实际占用刷新一次。然后做"复核"：只有当它的内存没有下降（`last_memory_usage >= last_memory`）或者它仍在当前这个桶里时，才真正 `freeClient(c)` 并把 `stat_evictedclients` 加一；否则它可能已经变小了，就不踢。每处理完一个就恢复 IO 线程并让该桶的遍历游标重新指向桶头（因为链表在更新与释放中被改过）。当这个桶遍历完（`listNext` 返回 NULL），就 `curr_bucket--` 换下一个更小的桶；如果所有桶都过了总额还没降下来，就记一条 `Over client maxmemory after evicting all evictable clients` 的告警并退出。被踢掉的客户端释放后其占用从类型合计里减去，所以这个 while 循环的条件迟早不成立。

### 一个慢订阅客户端的占用量慢慢涨到被踢

某个订阅客户端挂了很多频道、且从不读回复，它占用的内存（输入输出缓冲、命令参数、订阅名表）随着时间增长。每次它的内存变化后（命令处理完、或 cron 轮到它），`updateClientMemUsageAndBucket` 都会重算占用，把旧值从普通/订阅合计里扣掉、加上新值，并把它的桶内节点移向更大的桶。当它与所有其他普通、订阅客户端的总量第一次越过限额时，下一次到达 `beforeSleep` 或命令收尾处的 `evictClients` 就会开始驱逐：从最大的桶里取出它，复核（内存没降或仍在原桶）后 `freeClient`，它的占用从合计里扣除——如果这一下已经让总量降到线以下，循环条件立刻不成立，驱逐结束。它的连接被关掉，它占的订阅表与缓冲被释放；键空间里的键和值一条都没动。

## 边界与常见误解

1. **「`maxmemory-clients` 是单个客户端的上限」——不是。** 它是所有普通与订阅客户端的合计上限；单个客户端的上限是 `client-obuf-limits`（b03）。
2. **「主节点或副本连接也会被驱逐」——不会。** `getClientType` 返回 MASTER 或 SLAVE 的都不在允许类别内；MONITOR 虽带副本标志，但按 NORMAL 处理，可以被踢。
3. **「被 NO-EVICT 标记的客户端也会被计入总量并被踢」——不计入。** 闸门返回假时函数 `removeClientFromMemUsageBucket(c, 0)` 会把它从桶链表摘掉并置空桶指针，它不进总量也不被驱逐。
4. **「驱逐会动键数据」——不会。** 它只 `freeClient` 客户端对象；键空间、键的淘汰是另一回事。
5. **「配置很小的 `maxmemory-clients` 会生效」——不会。** 小于 128 KB 会被抬到 128 KB；`maxmemory-clients` 为负数且没有 `maxmemory` 时限额为 0（等于关闭）。
6. **「INFO 里的客户端内存一定是准的」——不一定。** 源码注释写明：不可驱逐类型（`NO-EVICT`、主节点、副本）的内存统计可能过时；并且驱逐时对 IO 线程上的客户端会先暂停线程再刷新占用，做完恢复。
7. **「桶里的客户端按精确大小排好序」——不是。** 桶只按 `log2` 粗分，同一桶内的客户端大小可差近一倍；驱逐只保证从最大的桶开始。

## 关键取舍


**源码事实：** 准入闸门只从三个维度否决——功能关闭、`CLIENT_NO_EVICT`、无连接；类型上只放行 `CLIENT_TYPE_NORMAL` 与 `CLIENT_TYPE_PUBSUB`。**源码事实：** 主库连接与副本连接永不被驱逐。**源码事实：** 分桶按 log2，桶范围从 32KB 到 4GB。**源码事实：** 限额有 128KB 的硬下限。**源码事实：** 驱逐前会对 I/O 线程上的客户端重新计算内存占用。**源码事实：** 可驱逐客户端全部踢完仍超限时只记 WARNING 日志。**源码事实：** 客户端级驱逐与键级 `maxmemory` 淘汰是两条互不替代的独立路径。

**架构推论：** 用 log2 分桶把「找出最占内存的客户端」从 O(N) 扫描变成 O(桶数 + 被踢数)，让驱逐可以在每轮 `beforeSleep` 里安全地做——代价是同一桶内的客户端之间没有精确的占用顺序，驱逐顺序在桶内是链表顺序。**架构推论：** 只踢普通与 pubsub 客户端，是因为这两类连接的内存是「为自己服务的中间产物」（输出缓冲、订阅名、WATCH 键），而主库与副本连接承载的是复制语义——踢掉它们换来的内存远小于拓扑震荡的代价。**架构推论：** 不可驱逐的客户端干脆不入桶，解决了「统计口径」与「驱逐集合」两个集合不一致的常见矛盾：Redis 让两者严格相等，代价是这些客户端在 `INFO` 里的内存数值可能过时（源码注释主动承认了这点）。**架构推论：** 在 I/O 线程上暂停再重算，是用一次短暂停顿换准确性——若不重算，Redis 会踢掉那些「内存其实已经降下来」的客户端，这在流式大结果场景下会误伤正常用户。**架构推论：** 与键级淘汰分开，意味着两个上限可以独立触发、互不替代——客户端内存吃紧不会去淘汰键，键空间吃紧也不会去踢客户端；主核若同时有会话缓冲与页缓存两类内存，更需要显式决定它们的优先级关系。

### 近似排序：log2 分桶

按内存精确排序需要维护有序结构（或每次全量扫描）。`log2` 分桶把一个客户端的大小压缩成 19 个档位中的一个：翻倍进一档、减半退一档。代价是同一桶内的客户端大小并不完全有序、驱逐的次序只在桶级精确；换来的是入桶与移桶都是 O(1) 指针操作和位运算，且「最大的桶」直接就是下标最大的桶。实际意义是「总能优先踢掉大客户端」，而不是「严格从大到小」。

### 驱逐时复核 vs 直接踢

对 IO 线程上的客户端，内存统计可能不是最新的（它由主线程在命令后或 cron 时更新），所以驱逐前先暂停它的 IO 线程、重新计算占用，只有确认没有变小、或者仍然在原桶里才踢。这增加了暂停与重算的开销，但避免了「因为过时的统计误踢一个已经恢复正常的客户端」。

## 源码落点



| 路径 | 符号 | 作用 |
|---|---|---|
| `src/server.c` | `clientEvictionAllowed` | 驱逐准入闸门：功能开关、`CLIENT_NO_EVICT`、无连接三者否决；类型上只放行普通客户端与 pubsub 客户端 |

### 符号与文件对应

- `src/networking.c`：`evictClients`、`getClientEvictionLimit`、`subtractClientsWatchPubsubOvercount`、`getClientType`、`getClientMemoryUsage`、`getClientOutputBufferMemoryUsage`、`updateClientUnsharedReplyBytes`。
- `src/server.c`：`clientEvictionAllowed`、`updateClientMemUsageAndBucketInternal`、`updateClientMemUsageAndBucket`、`updateClientMemoryUsage`、`updateClientWatchPubsubMemoryUsage`、`removeClientFromMemUsageBucket`、`initServerClientMemUsageBuckets`、`freeServerClientMemUsageBuckets`、`getMemUsageBucket`（static inline）。
- `src/server.h`：`clientMemUsageBucket`、`CLIENT_MEM_USAGE_BUCKET_MIN_LOG`（15）/`MAX_LOG`（33）/`CLIENT_MEM_USAGE_BUCKETS`、`CLIENT_NO_EVICT`、`server.maxmemory_clients`、`server.client_mem_usage_buckets`。
- 调用点：`src/server.c` 的 `beforeSleep` 与命令收尾处（"Disconnect some clients if they are consuming too much memory"）。

### 调用点与头文件

- 调用点在全仓共两处：`src/server.c` 的 `beforeSleep`（写完待发回复、时间统计之前：「Disconnect some clients if they are consuming too much memory」）与命令执行收尾处（「Disconnect some clients if total clients memory is too high」，在键级淘汰之前、最后一条命令执行完、输出缓冲内存被消费之后）。命令收尾处调完 `evictClients()` 会检查 `server.current_client == NULL`：若把自己踢掉了就中止后续处理并返回 `C_ERR`。
- 桶的数组与常量定义在 `src/server.h`：`clientMemUsageBucket`、`CLIENT_MEM_USAGE_BUCKET_MIN_LOG`、`CLIENT_MEM_USAGE_BUCKET_MAX_LOG`、`CLIENT_MEM_USAGE_BUCKETS`、`CLIENT_NO_EVICT`、`server.client_mem_usage_buckets`、`server.maxmemory_clients`。

## 参考


- [Redis 源码：server.c](https://github.com/redis/redis/blob/unstable/src/server.c) —— 内存桶的分配、客户端入桶出桶与准入判定。
- [Redis 源码：networking.c](https://github.com/redis/redis/blob/unstable/src/networking.c) —— `evictClients` 驱逐循环与限额换算。
- [Redis 文档：内存淘汰](https://redis.io/docs/latest/develop/reference/eviction/) —— `maxmemory-clients` 与客户端级驱逐的官方说明。
- [Redis 命令：CLIENT NO-EVICT](https://redis.io/docs/latest/commands/client-no-evict/) —— 客户端自我保护的标志。

- [Redis 源码：src/networking.c（evictClients 与限额计算）](https://github.com/redis/redis/blob/unstable/src/networking.c)
- [Redis 源码：src/server.c（clientEvictionAllowed 与内存桶）](https://github.com/redis/redis/blob/unstable/src/server.c)
- [Redis 文档：客户端驱逐（maxmemory-clients）](https://redis.io/docs/latest/develop/reference/clients/)

## 与主核 / AI 的关系

Redis 的客户端级驱逐解决的是「连接占的资源该不该算进服务端内存上限」这个问题，主核若暴露网络接口就必须回答同一个问题；但 Redis 的驱逐单位是**连接**，主核的会话通常绑定在连接上却承载着跨请求的状态（事务上下文、订阅、暂存结果集），按连接踢人可能连带丢掉会话状态。Redis 的「不可驱逐客户端不入统计桶」这条规则在主核里需要小心照搬——它意味着这类会话的内存对运维是不可见的，主核的多写者引擎更应该保证统计与实际占用一致，否则限流决策会基于错误的分母。对 AI 场景，驱逐一个正在做推理的连接几乎必然浪费全部已完成的算力，主核更合理的做法是取消该推理的物化并保留连接，或把 AI 会话排除在驱逐集合之外——这正是 Redis 用 `CLIENT NO_EVICT` 提供给应用的那条路。
