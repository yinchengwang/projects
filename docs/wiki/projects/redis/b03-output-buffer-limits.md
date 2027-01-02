---
project: redis
feature: output-buffer-limits
page_type: feature
schema_version: 2
refs:
  - path: src/networking.c
    symbols: [checkClientOutputBufferLimits, closeClientOnOutputBufferLimitReached]
---

# 输出缓冲上限与超限处置

<figure class="wiki-viz" data-viz="redis-b03-output-buffer-limits" data-kind="flow-chart" data-title="# 输出缓冲上限与超限处置"></figure>

## 一句话职责


按客户端类型（普通 / 副本 / pubsub）判定输出缓冲是否越界，越界了就把这个客户端断开——Redis 不做限流，只做断连。

Redis 按客户端类别防止不读回复的连接把内存堆在服务端：client-obuf-limits 给普通/副本/订阅客户端各配「硬上限字节数、软上限字节数、软上限持续秒数」；checkClientOutputBufferLimits 用 getClientOutputBufferLogicalSize 量出逻辑输出缓冲大小判越界（软上限须连续越界满秒，落回线下重新计时；未认证客户端 >1KB 即越界；副本限额抬到至少 repl-backlog-size），closeClientOnOutputBufferLimitReached 以异步或同步方式关闭连接。

## 先讲个场景

一个客户端不停发 `LRANGE` 读一个几百万元素的列表，却故意不读套接字的回复。服务端很快就把这条连接的输出缓冲（静态缓冲加回复链表）堆到几百兆。别的客户端还要用内存，这时 Redis 必须放弃它。它靠的是按客户端类别配置的一组输出缓冲限制：每类客户端各有三个数——硬上限（字节）、软上限（字节）、软上限持续秒数。

`checkClientOutputBufferLimits` 量出这个客户端当前的输出缓冲「逻辑大小」，和它所属类别的三个数比较：超过硬上限立即判越界；超过软上限时，从第一次看到的时刻开始计时，必须连续越界满规定秒数才算（中途回到线下就重新计时）。一些特殊规则也在这里：未认证的客户端输出超过 1 KB 就直接踢掉；副本客户端的限额会抬到至少等于复制积压缓冲区大小，免得它因为正常积压被断开。判定越界后，`closeClientOnOutputBufferLimitReached` 在回复写入或拷贝输出缓冲的路径上被调用，用异步关闭（打标记入队）或同步关闭把客户端释放。

## 数据结构长什么样


### `clientBufferLimitsConfig` 与 `server.client_obuf_limits`

配置项为每个客户端类别存一个三元组结构：

```c
typedef struct clientBufferLimitsConfig {
    unsigned long long hard_limit_bytes;
    unsigned long long soft_limit_bytes;
    time_t soft_limit_seconds;
} clientBufferLimitsConfig;
```

`struct redisServer` 里有 `clientBufferLimitsConfig client_obuf_limits[CLIENT_TYPE_OBUF_COUNT]`（按 `CLIENT_TYPE_NORMAL`、`CLIENT_TYPE_SLAVE`、`CLIENT_TYPE_PUBSUB`、`CLIENT_TYPE_MASTER` 这些枚举下标索引）。默认配置（`redis.conf`）：normal `0 0 0`（不限）、slave `256mb 64mb 60`、pubsub `32mb 8mb 60`。`0` 表示该上限不启用。

### 客户端的相关字段

`client` 里与限流相关的字段：`size_t reply_bytes`（回复链表块占用的字节）、`reply_bytes_shared`（引用式段的共享字节）、`reply_bytes_unshared`、`time_t obuf_soft_limit_reached_time`（第一次看到软上限的服务器时间；0 表示没计时）、`size_t bufpos`、`size_t buf_usable_size`。相关全局统计：`server.stat_client_outbuf_limit_disconnections`（因输出缓冲超限而被断开的客户端数）。

### 两个「大小」的区别

- `getClientOutputBufferLogicalSize(c)`：`getClientOutputBufferAllocSize(c)` +（非副本时）`c->reply_bytes_shared`。它衡量「客户端待发内容对应的逻辑字节」，共享大值会被算进来。
- `getClientOutputBufferMemoryUsage(c)`：`getClientOutputBufferAllocSize(c)` + `c->reply_bytes_unshared`。它衡量「服务端为这个客户端独占分配的实际内存」，用于客户端内存统计（CLIENT INFO 的 tot-mem 等）。

### 类别的判断与三元组的取值

客户端类别不是存起来的字段，而是每次由标志位现算：带着主节点标志的归为主节点类；带副本标志、且不是监视器客户端的归为副本类；带订阅标志的归为订阅类；其余是普通类。配置解析时，一个类别的三元组按「字节数、字节数、秒数」的顺序从配置字符串解析并存入该类别的槽位，单位后缀（千字节、兆字节、吉字节）按二进制倍率换算。存的时候有三个槽（普通、副本、订阅），主节点类别没有自己的槽位，而是在判定时被改按普通类别读取；还有一个槽位值用于边界标记。两个字节数都是无符号长整数，秒数是时间类型。值为零表示该限制关闭，所以最严格的「任何输出都算越界」不是用零表达，而是靠未认证客户端那条超过一千字节即断开的硬规则来表达。

### 内存字节从哪来、记在哪

输出缓冲的「已用字节」由三部分组成，判定时分别取用。第一是静态缓冲的分配占用——记录在客户端创建时由分配器报告的实际可用大小里；第二是回复链表各块所占的分配字节，累计在链接字节计数里；第三是引用式的批量字符串段——它们只复用了已有的大字符串对象，并没有拷贝字节，另有一个计数记录这些被引用内容的字节总量。判定逻辑大小是「第一加第二加第三」（副本不算第三）；判定实际内存是「第一加第二」，不算共享引用部分。此外有一个记录「首次越过软上限时的时刻」的字段，初值为零，用来和当前时刻做差；它落回线下的那次检查会被清零。越限断开的总次数记在服务端的统计量里。

## 机制是什么



一个不读回复的客户端可以无限期地把服务端内存堆在自己这边。Redis 对此的防线是 `client-obuf-limits` 配置项：它给每类客户端定一组三元组——**硬上限字节数**、**软上限字节数**、**软上限持续秒数**。

- 硬上限：越过立刻生效。
- 软上限：必须**连续**越界满指定秒数才算数；中间只要落回线下就重新计时。

判定函数是 `checkClientOutputBufferLimits`（返回非零表示已越界），处置函数是 `closeClientOnOutputBufferLimitReached`（真正把客户端关掉）。

本页只讲这条判定与处置链。回复怎么编码进来是 b02，字节怎么写出去是 b04。

### 为什么分硬上限与带持续时间的软上限

硬上限是对极端情况的立即止损：只要越过就断开，不等待。软上限用于区分「瞬时堆积」与「持续不读」：客户端可能在某一瞬间输出缓冲很大（例如一次拷贝输出缓冲或复制流的突发），但很快被写出去，这时没必要断开它——断开反而让正常客户端掉线。而一个真的不读回复的客户端会持续越界，超过规定秒数就断开。于是用「时间戳 + 连续越界」来区分两种情况，并且只要任何时候落回线下就清零时间戳重新计时。

### 为什么是「逻辑大小」而不是显存用量

输出缓冲里的字节有两类来源：一类是这个客户端独占的字节（静态缓冲里直接拷贝的内容、回复链表里动态分配的块）；另一类是被引用的大字符串——客户端只是记下了对它的引用，字节本身是所有引用者共享的。对普通客户端而言，引用了一堆大字符串也意味着它待发的内容非常多、同样会长期占用这些对象而不能释放，所以判定时把引用内容的字节也算进逻辑大小。副本则不同：它们通常共享全局的复制积压缓冲区（复制流本身就是一大块共享数据），如果把这些共享字节也算进每个副本的缓冲，正常积压就可能误触发断开；因此副本的逻辑大小不计共享字节，并且它们的限额还会被抬到不小于复制的积压缓冲区大小。

## 怎么实现的


**怎么量。** `checkClientOutputBufferLimits` 的第一行是 `unsigned long used_mem = getClientOutputBufferLogicalSize(c);`。

`getClientOutputBufferLogicalSize` 等于 `getClientOutputBufferAllocSize(c)` 加上 `c->reply_bytes_shared`（副本除外）。它的注释说明了为什么要加上共享部分：这包含了与键空间共享的内存，确保一个通过 copy-avoidance 索取海量数据的客户端**同样**受输出缓冲上限约束。

`getClientOutputBufferAllocSize` 分两支：

- 副本客户端：不算自己的 `c->reply_bytes`（副本用的是全局共享的复制缓冲），而是按 `c->ref_repl_buf_node` 往后推算出还挂着的复制缓冲块的总字节数加上链表节点开销。它的注释强调这个函数非常快，可以被反复调用，主要用途就是执行输出缓冲上限。
- 普通客户端：`c->reply_bytes` 加上链表节点开销（`sizeof(listNode) + sizeof(clientReplyBlock)`）。

**未认证客户端的额外门槛。** `if (used_mem > 1024 && authRequired(c)) return 1;`。源码注释写明理由：对未认证客户端限制输出缓冲，是为了防止它们不读回复来滥用它。这里 1024 是硬编码的字面量，不是配置项。

**分类。** `class = getClientType(c)`，取值为 `CLIENT_TYPE_NORMAL`（普通请求-应答客户端与 MONITOR）、`CLIENT_TYPE_SLAVE`（副本）、`CLIENT_TYPE_PUBSUB`（订阅者）、`CLIENT_TYPE_MASTER`（主库连接）。接下来 `if (class == CLIENT_TYPE_MASTER) class = CLIENT_TYPE_NORMAL;`，注释说明理由：**对输出缓冲限制而言，主库按普通客户端处理**。

**副本的下限修正。** 源码注释在这里给出了一条重要约束：副本客户端的软限与硬限都**不应该**设得比 `repl-backlog-size` 还低，否则副本可能在一次成功的部分同步之后仍被断开。因此：

```c
if (clientTypeIsSlave(c) && hard_limit_bytes &&
    hard_limit_bytes < (unsigned long long)server.repl_backlog_size)
    hard_limit_bytes = server.repl_backlog_size;
```

软限做同样的修正。注释还补了一句：这个调整没有额外内存成本，因为副本客户端本来就共享 backlog 缓冲；而 ASM（槽位迁移）客户端虽然用副本的限制，但有自己的输出缓冲，所以不参与这个调整。

**硬限与软限的比较。** 两者的字节数都取自 `server.client_obuf_limits[class]`；为 0 表示这一档不限制：

```c
if (server.client_obuf_limits[class].hard_limit_bytes && used_mem >= hard_limit_bytes) hard = 1;
if (server.client_obuf_limits[class].soft_limit_bytes && used_mem >= soft_limit_bytes) soft = 1;
```

注意比较用的是**修正后的** `hard_limit_bytes`/`soft_limit_bytes` 局部变量，而开关判断用的是未修正的原值——语义一致（修正只会把 0 之外的值抬高，不会把非 0 变成 0）。

**软限的持续判定。** 客户端上有一个 `c->obuf_soft_limit_reached_time` 字段记录「第一次看到软限被越过」的时刻：

```c
if (soft) {
    if (c->obuf_soft_limit_reached_time == 0) {
        c->obuf_soft_limit_reached_time = server.unixtime;
        soft = 0;   /* 第一次看到软限被越过，不算 */
    } else {
        time_t elapsed = server.unixtime - c->obuf_soft_limit_reached_time;
        if (elapsed <= server.client_obuf_limits[class].soft_limit_seconds)
            soft = 0;   /* 还没持续够久，不算 */
    }
} else {
    c->obuf_soft_limit_reached_time = 0;   /* 落回线下，计时清零 */
}
```

返回值是 `soft || hard`。

**处置函数 `closeClientOnOutputBufferLimitReached(c, async)`。** 前置检查有三条：

- `if (!c->conn) return 0;`——注释说「释放假客户端是不安全的」。
- `serverAssert(c->reply_bytes < SIZE_MAX-(1024*64));`，注释解释：实际内存不会溢出，但**逻辑**内存可能超过 `SIZE_MAX`。
- 若 `c->reply_bytes == 0 && c->reply_bytes_shared == 0 && !clientTypeIsSlave(c)`，或者客户端已经带 `CLIENT_CLOSE_ASAP` 标志，则返回 0。副本之所以例外，注释写明是因为 `c->reply_bytes` 对副本不适用（它们用全局复制缓冲）。

确认越界后，用 `catClientInfoString(sdsempty(), c)` 生成客户端信息，然后按 `async` 参数二选一：

- `async` 为 1：`freeClientAsync(c)`，日志是 `Client %s scheduled to be closed ASAP for overcoming of output buffer limits.`
- `async` 为 0：`freeClient(c)`，日志是 `Client %s closed for overcoming of output buffer limits.`

两者都记 `LL_WARNING` 级别。最后 `server.stat_client_outbuf_limit_disconnections++`，返回 1 表示「客户端已被（标记为）关闭」。

函数的注释解释了**为什么默认必须异步**：「我们不得不异步关闭客户端，因为这个函数是从那些不能安全释放客户端的上下文里调用的，也就是那些往客户端输出缓冲里推数据的底层函数。」`async` 为 0 的场景注释写明是「从 cron 里调用时有用」。

**配置来源。** `clientBufferLimitsDefaults`（`src/config.c`）给出三档默认值：

- normal：`{0, 0, 0}`——硬限、软限、秒数全为 0，即**默认不限制普通客户端的输出缓冲**。
- slave：`{1024*1024*256, 1024*1024*64, 60}`——硬限 256MB，软限 64MB，软限持续 60 秒。
- pubsub：`{1024*1024*32, 1024*1024*8, 60}`——硬限 32MB，软限 8MB，软限持续 60 秒。

`updateClientOutputBufferLimit` 负责解析配置字符串：格式是 `<class> <hard> <soft> <soft_seconds>` 四元组一组，参数个数必须是 4 的倍数，否则报「Wrong number of arguments in buffer limit configuration.」；class 用 `getClientTypeByName` 解析，`master` 这一类被明确拒绝（「Invalid client class specified in buffer limit configuration.」）；数值用 `memtoull` 解析并检查错误，软限秒数用 `strtoll` 解析且不允许为负。

**真实调用点。** 超限检查分布在三处：

- `src/networking.c` 的 `_addReplyPayloadToList`：新建回复链表块时调用，`async = 1`。
- `src/networking.c` 的 `_addBulkStrRefToBuffer`：copy-avoidance 把字符串引用写进缓冲时调用，`async = 1`。注释特别说明：即便 bulk string 是按引用存储、底层内存是共享的，这部分共享内存**仍然**计入该客户端的输出缓冲占用，所以照样要检查上限。
- `src/networking.c` 的 `setDeferredReply`：新建延迟回复节点时调用，`async = 1`。
- `src/networking.c` 的 `AddReplyFromClient`：模块把一个客户端的回复搬到另一个时调用，`async = 1`。
- `src/replication.c` 的 `replicationFeedSlaves`：`if (wr->new_blocks) closeClientOnOutputBufferLimitReached(slave, 1);`。
- `src/server.c` 的 `clientsCronRunClient`：`closeClientOnOutputBufferLimitReached(c, 0)`——这是唯一的同步关闭点，走 cron 路径。

**退化路径。** 超限的后果只有一种：**断开连接**。没有降级、没有丢弃部分回复、没有把回复转存到别处。客户端必须自己重连，重连后从头开始。异步关闭的客户端带 `CLIENT_CLOSE_ASAP` 标志，真正释放要等到 `beforeSleep` 里的 `freeClientsInAsyncFreeQueue`（见 b01）。

### 判定函数的细节

`checkClientOutputBufferLimits(c)`：`used_mem = getClientOutputBufferLogicalSize(c)`；未认证且 >1024 直接 1；`class = getClientType(c)`，`CLIENT_TYPE_MASTER` 改成 `CLIENT_TYPE_NORMAL`；读 `server.client_obuf_limits[class]` 的 `hard_limit_bytes`、`soft_limit_bytes`。若是副本（`clientTypeIsSlave(c)`）且对应限额非零并小于 `server.repl_backlog_size`，则把该限额临时抬到 `repl_backlog_size`（只用于比较）。然后 `hard = (hard_limit && used_mem >= hard_limit)`，`soft = (soft_limit && used_mem >= soft_limit)`。软的时间判定：`if (soft) { if (obuf_soft_limit_reached_time == 0) { 设时间; soft = 0; } else { elapsed = unixtime - 时间; if (elapsed <= soft_limit_seconds) soft = 0; } } else obuf_soft_limit_reached_time = 0;`。返回 `soft || hard`。

## 一次操作里数据怎么变



### 一个普通客户端越过软上限后怎样被关掉

配置假设为 normal `0 256kb 60`：没有硬上限，软上限 256 KB，需连续 60 秒。

1. 客户端不断读大值却不读回复，回复被追加到 `c->reply` 链表，`c->reply_bytes` 增长。每追加一段后 `closeClientOnOutputBufferLimitReached(c, 1)` 被调用：先排除无连接、已标记关闭、以及没有待发字节的客户端；再调 `checkClientOutputBufferLimits(c)`。
2. `used_mem = getClientOutputBufferLogicalSize(c)` ≥ 262144。`soft = 1`、`hard = 0`。第一次：`obuf_soft_limit_reached_time == 0` → 设为 `server.unixtime`（比如 T=1000），并 `soft = 0`——还没到时限，不关。
3. 之后的每次检查：`elapsed = server.unixtime - 1000`。只要 `elapsed ≤ 60`，`soft` 仍被置 0；如果某一次写出去一部分，`used_mem` 掉到 256 KB 以下，`soft = 0` 走 `else` 分支把 `obuf_soft_limit_reached_time` 清回 0。
4. 若一直没写出去，到 `elapsed > 60` 的那次检查：`soft` 保持为 1，`checkClientOutputBufferLimits` 返回 1。`closeClientOnOutputBufferLimitReached(c, 1)` 于是调 `freeClientAsync(c)`：置 `CLIENT_CLOSE_ASAP`、把 `c` 加入 `server.clients_to_close`，记一条告警日志并 `stat_client_outbuf_limit_disconnections++`。这一轮 `beforeSleep` 的 `freeClientsInAsyncFreeQueue` 把它真正释放。

### 未认证客户端越过一千字节的那次检查

一条刚建立、还没有认证的连接如果允许执行命令，可能被用来发一些会产生很大输出的操作。检查函数在计算完逻辑大小后先看两件事：这个连接是否处于「必须认证」的状态、它的逻辑输出是否已经超过一千字节。两者同时成立，就直接返回越界。处置函数随后看到它仍有连接且还有待发的字节，也不是已经标记关闭的，于是记录一条告警日志、把越限断开的计数加一，并以异步方式给它打上关闭标记放进待关闭队列。也就是说这条连接上的输出不需要等软上限那几十秒，逻辑大小一越过一千字节就会在写入回复或刷新输出缓冲的某一处被踢掉；这与普通客户端按类别三元组判定的路径是同一个检查函数里的两条分支。

### 硬上限在写入一段回复中途就被触发

假设某个订阅类客户端的硬上限设为三十二兆字节。它因为某个频道持续发消息，回复链表的字节数一路涨到刚好越过三十二兆。触发点在追加一段回复负载之后：追加函数发现当前块放不下、或者新块的占用让逻辑大小超过了硬上限，于是调用处置函数。检查算出逻辑大小不小于硬上限，硬越界标志为真，时间戳完全无关，函数返回越界；处置函数给出告警、计数加一、打上尽快关闭标记并入队。之后这条连接在本轮余下的回复追加里都会被写入闸门挡住，不再接受新字节；下一轮睡前钩子刷新待关闭队列时它被真正释放。整个过程不需要等任何持续时间，越过的那一次检查即为最终判定。

## 边界与常见误解


1. **「超过软上限立刻断开」——不是。** 软上限必须连续越界满 `soft_limit_seconds` 秒；期间任何一次检查落回线下都会把起始时间清零重计。
2. **「输出缓冲大小按还没发出的字节算」——是逻辑大小。** `getClientOutputBufferLogicalSize` = 分配占用 + 普通客户端的共享回复字节；与「实际独占内存」（`getClientOutputBufferMemoryUsage`）是两回事。
3. **「副本和普通客户端同规则」——不同。** 副本的硬/软上限若非零且小于 `repl-backlog-size`，按 `repl-backlog-size` 处理；副本的逻辑大小也不计共享字节（它们共享全局复制积压缓冲）。
4. **「未认证客户端与普通客户端同规则」——不同。** `checkClientOutputBufferLimits` 开头：`used_mem > 1024 && authRequired(c)` 直接判越界。
5. **「关闭一定立即释放」——不一定。** `closeClientOnOutputBufferLimitReached(c, async)` 在 `async=1` 时调 `freeClientAsync`（只打 `CLIENT_CLOSE_ASAP` 标记入队），在 `async=0` 时才调 `freeClient`。
6. **「这个检查对无连接的假客户端也生效」——不。** 函数第一行 `if (!c->conn) return 0;`；另外已带 `CLIENT_CLOSE_ASAP` 或没有任何待发字节的客户端也直接返回 0。

7. **「软上限计时从超限的那一刻起严格按整数秒对齐」——不是。** 它记录首次发现越界的服务器时间（秒级），之后用当前时间相减；因此计时精度只到秒，且第一次发现发生在哪个时刻取决于检查被调用的时机（写入回复、刷新待写队列等）。
8. **「禁用某项限制就把它设成一个很小的数」——不是。** 值为零表示该项不启用；若需要限制应设一个正数，而零会被当成「没配置」直接跳过比较。真正有效的下限由未认证连接的一千字节规则与副本的最小阈值来兜。

## 关键取舍


**源码事实：** 软限需要**连续**越界满 `soft_limit_seconds` 才生效，落回线下即清零计时。**源码事实：** 未认证客户端有 1024 字节的硬编码门槛。**源码事实：** 副本的软限与硬限会被抬到不低于 `repl-backlog-size`。**源码事实：** 主库连接按普通客户端的档位判定。**源码事实：** 普通客户端默认**没有**输出缓冲上限（默认三元组全为 0）。**源码事实：** 越界的唯一后果是断开连接；同步关闭只发生在 cron 一处，其余都走异步标记。

**架构推论：** 按客户端类型分档而不是全局统一，根因是三类客户端的输出行为根本不同——普通客户端的输出由客户端自己的读取速度决定，副本与 pubsub 的输出是服务端主动推送、客户端往往不读回复，后者才是真正的内存风险源。**架构推论：** 副本上限被抬到 `repl-backlog-size`，是因为复制链路的语义优先级高于内存上限——宁可多占一点内存，也不能在刚完成部分同步后把副本踢掉。**架构推论：** 越界即断连而不是丢弃后续回复或限流，是因为「丢弃回复」会让客户端把后续字节错当成它期望的数据，协议直接错位，比断连更难恢复。**架构推论：** 把检查放在写入侧（新建缓冲块时）而不是定时轮询，保证了超限内存不会在两次轮询之间无限增长；代价是单个大块在被发现前已经占用了内存。**架构推论：** 未认证客户端的 1KB 门槛把「认证前」的内存占用压到常数级，是用一条硬编码常量换掉一整条配额配置。

### 逻辑字节与实际内存的取舍

限流用「逻辑大小」（对普通客户端把共享回复字节也算进来）：一个普通客户端引用一个很大的字符串对象多次，实际内存只存了一份（对象被共享），但对它断开能释放它对这份对象的引用。而对副本，它本来就读复制积压缓冲区里的共享字节，若把这些也计入就会在正常积压时误判它超限，所以副本不计共享字节、且阈值下限抬到积压缓冲区大小。两种「大小」各有用途：限流看逻辑，内存统计与实际释放看独占。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/networking.c` | `checkClientOutputBufferLimits` | 按客户端类型判定硬限/软限是否越界，软限需持续满指定秒数 |
| `src/networking.c` | `closeClientOnOutputBufferLimitReached` | 越界后按 `async` 参数异步或同步关闭客户端，并累加断连统计 |

### 符号与文件对应

- `src/networking.c`：`getClientOutputBufferLogicalSize`、`getClientOutputBufferMemoryUsage`、`getNormalClientPendingReplyBytes`、`getClientType`、`checkClientOutputBufferLimits`、`closeClientOnOutputBufferLimitReached`。
- `src/server.h`：`clientBufferLimitsConfig`、`server.client_obuf_limits`、`CLIENT_TYPE_NORMAL`/`CLIENT_TYPE_SLAVE`/`CLIENT_TYPE_PUBSUB`/`CLIENT_TYPE_MASTER`、`server.stat_client_outbuf_limit_disconnections`、`client.obuf_soft_limit_reached_time`。
- `src/config.c`：`client-output-buffer-limit` 配置项解析（三元组进 `client_obuf_limits`）。

## 参考


- [Redis 源码：networking.c](https://github.com/redis/redis/blob/unstable/src/networking.c) —— 输出缓冲上限判定与断连处置的实现。
- [Redis 源码：config.c](https://github.com/redis/redis/blob/unstable/src/config.c) —— `client-obuf-limits` 的默认值与解析逻辑。
- [Redis 文档：内存优化](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/) —— 客户端输出缓冲占用与 `client-output-buffer-limit` 的说明。
- [Redis 文档：客户端](https://redis.io/docs/latest/develop/reference/clients/) —— 客户端分类的官方口径。

- [Redis 配置文档：client-output-buffer-limit](https://redis.io/docs/latest/develop/reference/clients/)
- [Redis 源码：src/networking.c 的 checkClientOutputBufferLimits](https://github.com/redis/redis/blob/unstable/src/networking.c)
- [Redis 源码：src/config.c 的输出缓冲限制解析](https://github.com/redis/redis/blob/unstable/src/config.c)

## 与主核 / AI 的关系

Redis 的输出缓冲上限解决的是「客户端不读回复」的经典问题，主核若要暴露网络接口就必须有对应机制，但主核是**多写者**引擎：Redis 的上限是**单个客户端**的私有缓冲，判定完全无锁；主核的查询结果缓冲往往是共享的（比如同一个共享 arena 或同一个物化结果集），按连接计量就会出现「一个连接读得慢、其他人陪它一起被限」的耦合问题，主核需要额外的记账维度。另外 Redis 的越界后果是断连，对 AI 流式输出尤其粗暴——主核更适合的做法是「取消该请求的物化、保留连接」。软限「连续 N 秒」的时间语义也依赖单一时间源，主核在并发下需要重新定义「持续」的含义。
