---
project: memcached
feature: item-header-and-lru
title: "Memcached 的 item 头与 LRU 四段：48 字节头里挤下链表指针、时间和标志位；slabs_clsid 的低 6 位是 class、高 2 位是 LRU 段；命中时靠 FETCHED 与 ACTIVE 两个位决定是否搬到 WARM"
page_type: feature
schema_version: 2
refs:
  - path: items.c
    symbols: [do_item_alloc, do_item_alloc_pull, do_item_alloc_chunk, do_item_link, do_item_unlink, do_item_get, do_item_bump, do_item_update, do_item_link_q, do_item_unlink_q, item_free, item_make_header, item_size_ok, lru_pull_tail, ITEM_ntotal, ITEM_key, ITEM_suffix, ITEM_clsid, ITEM_lruid, ITEM_FETCHED, ITEM_ACTIVE, ITEM_CAS, ITEM_CHUNKED, ITEM_LINKED, COLD_LRU, HOT_LRU, TEMP_LRU]
  - path: memcached.h
    symbols: [_stritem, item, item_chunk, item_hdr, ITEM_LINKED, ITEM_CAS, ITEM_ACTIVE, ITEM_CHUNKED, ITEM_CHUNK, ITEM_HDR, ITEM_CFLAGS, ITEM_STALE, ITEM_key, ITEM_data, ITEM_ntotal, ITEM_clsid, ITEM_lruid, slabs_clsid, next, prev, h_next, exptime, nbytes, refcount, it_flags]
---

# Memcached 的 item 头与 LRU 四段

<figure class="wiki-viz" data-viz="memcached-f01-item-header-and-lru" data-kind="flow-chart" data-title="Memcached 的 item 头与 LRU 四段：字段布局、尾部偏移与 HOT/WARM/COLD 的搬运"></figure>


## 先讲个场景

Memcached 是纯内存缓存：一份数据在内存里就是一个 `item`。这个结构要同时满足几件事——能被 hash 链找到、能被 LRU 双链挪动、能被多个连接同时读、还要尽量少占字节。它的做法是把①头字段压到 `sizeof(item)` 这么小、②可选的 CAS 与 flags 用 `it_flags` 里的位决定「失不出现」、③键与值紧贴在头后面，靠 `ITEM_key` / `ITEM_data` 这些宏做指针偏移。

同时，同一个 `item` 要回答「我在哪一级 slab class」和「我在哪一段 LRU」两个问题。答案都编在 `slabs_clsid` 一个字节里：低 6 位是 class，高 2 位是段。这一段魔术在 `items.h`：`HOT_LRU` 是 0、`WARM_LRU` 是 64、`COLD_LRU` 是 128、`TEMP_LRU` 是 192。

把一次读写摊开看更清楚。写的时候，协议层先算好这条记录总共要多少字节——头是固定的，键长与值长是可变的，开 CAS 时再多 8 字节——然后按这个总数去问 slab 分配器「我属于哪一级」。分配器或许要先把别人淘汰掉才能空出一块。拿到内存后，头里塞进去的是键长、值长、过期时间与标志位，键与值紧跟在结构体后面。读的时候，先按哈希找到链上的节点，再判断它有没有过期或被 flush 过，都没有的话返回数据，顺手按命中次数把这条记录往热的那一段挪一挪。

所以这一页要回答两个问题：头上那些字节分别管什么？热、温、冷这三段是怎么靠一个字节的两位区分出来的？

## 一句话职责

- `item` 的固定头在 `memcached.h` 的 `struct _stritem` 里，尾部由 `ITEM_key` / `ITEM_data` / `ITEM_ntotal` 的宏按标志位拼出。
- `do_item_alloc` 按总字节数算出 `slabs_clsid`（哪一级），再从该级拉一块内存；`do_item_link` 同时挂进 hash 链与 LRU 双链。
- `do_item_get` 命中后按 `ITEM_FETCHED` 与 `ITEM_ACTIVE` 决定要不要把条目从 COLD 搬到 WARM。

- `item` 的头是定长的，字段被两把锁分成两组（`next`/`prev` 属 LRU 锁，其余属 item 锁）。
- 键与值不是结构体成员，而是紧跟其后的字节；取地址靠 `ITEM_key` / `ITEM_data` 宏按标志位算出来。
- `slabs_clsid` 一个字节塞了两个东西：低 6 位是哪个 slab class，高 2 位是哪个 LRU 段。
- `do_item_get` 命中后按 `ITEM_FETCHED` / `ITEM_ACTIVE` 两个位决定要不要把条目从 COLD 搬到 WARM。

- `do_item_link` 把条目同时挂进 hash 链与所在段的 LRU 双链；`do_item_unlink` 两处一起摘掉。
- 段号不单独存，读 `slabs_clsid` 的高两位就知道这个条目挂在 `heads[]` / `tails[]` 的哪一段上。

## 机制是什么

### 头字段一栏看全

`struct _stritem` 在 `memcached.h` 里：`next`/`prev`（LRU 双链，受 LRU 锁保护）、`h_next`（hash 链，受 item 锁保护）、`time`（最近访问）、`exptime`（过期时刻）、`nbytes`（数据长度）、`refcount`（引用计数）、`it_flags`（位标志）、`slabs_clsid`（class 与 LRU 段）、`nkey`（键长）。字段顺序不是随手排的：注释写明 `next`/`prev` 受 LRU 锁保护、其余受 item 锁保护——这把两把锁的边界直接写在了结构体里。

### 标志位是位图，不是字段

`ITEM_LINKED`（1）、`ITEM_CAS`（2）、`ITEM_SLABBED`（4）、`ITEM_FETCHED`（8）、`ITEM_ACTIVE`（16）、`ITEM_CHUNKED`（32）、`ITEM_CHUNK`（64）、`ITEM_HDR`（128）、`ITEM_CFLAGS`（256）、`ITEM_STALE`（2048）……这些值逐位安排，`it_flags` 一个 `uint16_t` 装得下十几个判断。`ITEM_PRESERVE_FLAGS` 把这些位划成一组「重分配时要保留」的标志（`ITEM_FETCHED|ITEM_TOKEN_SENT|ITEM_STALE|ITEM_KEY_BINARY`）。

### 尾部是「拼」出来的

`ITEM_key(item)` 的地址是 `&item->data` 再加「若有 CAS 就 +8」；`ITEM_data(item)` 的地址则再加 `nkey + 1`、若有 `ITEM_CFLAGS` 再加 flags 宽度、若有 CAS 再加 8。`ITEM_ntotal(item)` 把这套偏移写成四条加法：`sizeof(struct _stritem) + nkey + 1 + nbytes + (CFLAGS?flags宽:0) + (CAS?8:0)`。

### 分配时先算总大小，再选 class

`item_make_header` 做三件事：看 `flags` 决定要不要留位置存它（`*nsuffix` 取 0 或 `sizeof(flags)`），然后把 `sizeof(item) + nkey + *nsuffix + nbytes` 相加返回。`do_item_alloc` 拿到这个总数后，如果开了 `settings.use_cas` 再加 `sizeof(uint64_t)`，最后交给 `slabs_clsid(ntotal)` 得到 class 编号。**这个编号为 0 就代表「这一级装不下」**，`do_item_alloc` 直接 `return 0`，调用方当作分配失败。

### 大值：头和块分开借

如果 `ntotal` 超过 `settings.slab_chunk_size_max`，`do_item_alloc` 走另一条路：另算一个只含头部的 `htotal`，向更小的 slab class 借一块充当「头」，再打上 `ITEM_CHUNKED`。数据本身要等协议层读数据时才用 `do_item_alloc_chunk` 一块块接上来。这个分叉的注释把它说得很清楚：**大 item 仍然以大的 class 挂在 LRU 上，但头从完全不同的 class 里拉**——所以释放与统计的代码必须对大 item 特殊处理。

### 三个 debug 位

`memcached.h` 里还有几个不参与运行、只在调试时用的标志：`ITEM_SLABBED`（4）标记「这块内存还在空闲链上」、`ITEM_TOKEN_SENT`（512）与 `ITEM_STALE`（2048）——后者用于 `stale` 的 token 机制。它们和运行期的位混在同一个 `it_flags` 里，所以任何 `it_flags = ...` 的赋值都必须小心。

### 引用计数与两把锁

`refcount` 是 `unsigned short`。`do_item_link` 收尾处 `refcount_incr(it)` 让引用加到 2（一个来自分配时的初始 1，一个来自挂链）；`do_item_remove` 减到 0 才交给 `slabs_free`。LRU 路径上的 `lru_pull_tail` 会先 `item_trylock(hv)` 拿条目锁、再 `refcount_incr(search) != 2` 判断「是不是只有自己这一份引用」——两条判断合起来意味着**正在被别人读的条目不会被淘汰掉**，只会记一笔 `lrutail_reflocked`。

## 数据结构长什么样

### 三段偏移的公式

| 宏 | 地址 | 取决于 |
|---|---|---|
| `ITEM_key` | `&data + (CAS ? 8 : 0)` | 只有 CAS |
| `ITEM_suffix` | `&data + nkey + 1 + (CAS ? 8 : 0)` | 键长与 CAS |
| `ITEM_data` | `&data + nkey + 1 + (CAS ? 8 : 0) + (CFLAGS ? flags宽 : 0)` | 三者全看 |

### class 与段编在同一个字节里

`slabs_clsid` 是 `uint8_t`。`items.h` 里 `HOT_LRU=0`、`WARM_LRU=64`、`COLD_LRU=128`、`TEMP_LRU=192`，这四个值是 `(0..3)<<6` 也就是高两位。所以：

- `ITEM_clsid(item)` = `item->slabs_clsid & ~(3<<6)` —— 掩掉高两位，剩下 class 号；
- `ITEM_lruid(item)` = `item->slabs_clsid & (3<<6)` —— 只留高两位，得到段。

`CLEAR_LRU(id)` 与 `GET_LRU(id)` 是 `items.h` 里的同一套位运算，`do_item_alloc` 里用 `id |= HOT_LRU` 这种写法把段号打进去。

### 三种「头」的形态

除了普通 `item`，还有 `item_chunk`（大值的分块：自有 `head` 指回头、`size`/`used`、`orig_clsid`）与 `item_hdr`（把值放外存的记录）。二者与 `item` 共享头部结构，靠 `ITEM_CHUNK` / `ITEM_HDR` 位区分。`item_make_header` 负责算一份记录的 `nsuffix`（flag 后缀宽度）并回填 `prefix`。

### 各宏的展开

- `ITEM_key(item)`：`((char *)&item->data) + (it_flags & ITEM_CAS ? sizeof(uint64_t) : 0)`。
- `ITEM_suffix(item)`：在上面基础上再 `+ nkey + 1`。
- `ITEM_data(item)`：再加「CFLAGS 存在时的 flags 宽度」。
- `ITEM_ntotal(item)`：`sizeof(struct _stritem) + nkey + 1 + nbytes + (CFLAGS?flags宽:0) + (CAS?8:0)`。

注意 `nkey + 1` 那个 1：键后面放了一个终止用的空字节，`nkey` 字段注释也写着「key length, w/ terminating null and padding」。

### 段码的二进制长相

```
slabs_clsid 的 8 位:  [ 段 ] [ 段 ] [ class 的 6 位 ]
                        ^^ 这 2 位决定 HOT/WARM/COLD/TEMP
HOT_LRU  = 0   = 00xxxxxx
WARM_LRU = 64  = 01xxxxxx
COLD_LRU = 128 = 10xxxxxx
TEMP_LRU = 192 = 11xxxxxx
```

`ITEM_clsid` 把高两位掩掉，`ITEM_lruid` 只留高两位；`items.h` 里的 `CLEAR_LRU` / `GET_LRU` 是同一套运算。所以 `heads[]`、`tails[]`、`lru_locks[]` 这些数组可以同时按 class 与段来索引——`do_item_link_q` 里就是直接 `&heads[it->slabs_clsid]`。

### 三种头结构

| 结构 | 用途 | 独有字段 |
|---|---|---|
| `struct _stritem` | 普通条目 | `nbytes`、`nkey`、`exptime` |
| `struct _strchunk` | 大值的分块 | `head`、`size`、`used`、`orig_clsid` |
| `item_hdr` | 值放外存的条目 | 头部记录 |

它们共享同一套 `it_flags` 位，用 `ITEM_CHUNK` / `ITEM_CHUNKED` / `ITEM_HDR` 区分。

### 各宏对「有没有 CAS」的分叉

`ITEM_CAS` 这一位同时控制三处偏移：`ITEM_key` 要不要跳过 8 字节、`ITEM_data` 要不要跳过 8 字节、`ITEM_ntotal` 要不要多算 8 字节。`do_item_alloc` 在拿内存之后才 `it->it_flags |= settings.use_cas ? ITEM_CAS : 0`，而 `ITEM_set_cas(it, cas)` 也是先判位再写 `data->cas`——**一旦这个位没置上，写入 CAS 就会被静默跳过**，所以三处偏移必须共用同一个判定。

### `ITEM_PRESERVE_FLAGS`

`memcached.h` 把这个常量定义为 `ITEM_FETCHED|ITEM_TOKEN_SENT|ITEM_STALE|ITEM_KEY_BINARY`。名字暗示它的用途：当条目被「重新分配」或改写时，这些位要保留；其余随状态变化的位（LINKED、ACTIVE 之类）则应该重置。

### 字段逐个说

| 字段 | 类型 | 谁写 | 谁读 |
|---|---|---|---|
| `next` / `prev` | `struct _stritem *` | `do_item_link_q` / `do_item_unlink_q` | 遍历与淘汰 |
| `h_next` | `struct _stritem *` | `assoc_insert` | `assoc_find` |
| `time` | `rel_time_t` | `do_item_link`、`do_item_update` | `lru_pull_tail` 判断 age |
| `exptime` | `rel_time_t` | `do_item_touch` 或分配时 | `do_item_get` 判过期 |
| `nbytes` | `int` | 分配时 | `ITEM_data` 与响应拼装 |
| `refcount` | `unsigned short` | `refcount_incr` / 递减 | `lru_pull_tail`、`item_free` 断言 |
| `it_flags` | `uint16_t` | 多处 `|=` / `&=` | 几乎每条路径 |
| `slabs_clsid` | `uint8_t` | 分配时（`id | 段`） | `heads[]` / `tails[]` 下标 |
| `nkey` | `uint8_t` | 分配时 | `ITEM_key` / `ITEM_data` 偏移 |

`next`/`prev` 与 `h_next` 的分组由注释直接点出：前者受 LRU 锁，其余受 item 锁。这个分组是并发正确性的前提——读路径拿 item 锁查到节点后，还要拿 LRU 锁才能挪动它在双链中的位置。

### 与 leveldb 的一条记录对照

leveldb 的 memtable 记录用「长度前缀」切分字段，每个字段的长度写在前面；memcached 的 item 反过来，**头是定长的，字段位置靠标志位算出偏移**。两种做法的取舍正相反：leveldb 要先解一个 varint 才知道键在哪儿，且对畸形数据容错；memcached 不需要解析就能直接取到 `ITEM_key`，但前提是 `it_flags` 必须与写入时一致。memcached 里因此有一条隐含的约定：`ITEM_CAS` / `ITEM_CFLAGS` 这两个位一旦在分配时定下，就不能在中途翻转。

## 怎么实现的

### do_item_alloc 的六步

1. `if (nbytes < 2) return 0;` —— 值长度不足 2 直接拒绝；
2. `item_make_header(nkey + 1, flags, nbytes, suffix, &nsuffix)` 得到总字节数；
3. `if (settings.use_cas) ntotal += sizeof(uint64_t);` —— CAS 开关决定是否多 8 字节；
4. `unsigned int id = slabs_clsid(ntotal); if (id == 0) return 0;` —— 装不下就失败；
5. 若 `ntotal > settings.slab_chunk_size_max`，走大值分支：另算一个更小的 `htotal` 拿到 `hdr_id`，并从 `hdr_id` 取一块内存，打上 `ITEM_CHUNKED`；
6. 否则 `do_item_alloc_pull(ntotal, id)` 拿一块，回来设 `slabs_clsid = id | 段码`、`it_flags |= ITEM_CAS / ITEM_CFLAGS`、`nkey`、`nbytes`、拷贝键。

### do_item_alloc_pull 的循环

在 `items.c` 里它用一个 `for (i = 0; i < 10; i++)` 的循环：每次先尝试 `slabs_alloc(id, 0)`；拿不到就调 `lru_pull_tail(id, COLD_LRU, ..., LRU_PULL_EVICT, ...)` 去淘汰；若 `lru_segmented` 开了还顺带 `lru_pull_tail(..., HOT_LRU, ...)`。注释里说这是「有意让竞争留一点，让锁住尾部的 item 偶尔导致 OOM，而不是在内部绕开」。循环次数记到 `itemstats[id].direct_reclaims`。

### do_item_link 的顺序

`assert((it->it_flags & (ITEM_LINKED|ITEM_SLABBED)) == 0)` 之后：置 `ITEM_LINKED`、记 `it->time = current_time`、`STATS_LOCK` 里加 `curr_bytes` / `curr_items` / `total_items`、`ITEM_set_cas(it, cas)`、`assoc_insert(it, hv)` 挂 hash 链、`item_link_q(it)` 挂 LRU 链头、`refcount_incr(it)`。**「先打标志、再改统计、再挂链」这个次序**保证任何一个观察者只要看到链表里有它，就能看到一致的字段。

### do_item_unlink 的次序

`do_item_unlink` 对应地把 `ITEM_LINKED` 清掉、减统计、`assoc_delete`、`item_unlink_q`、再 `do_item_remove(it)`。也就是说**摘链与 hash 删除成对出现**，而且先摘 hash 再摘 LRU——读路径是 hash 起点，故只要 hash 里没有它，后来的 Get 就不会再指到它。

### 命中时的 do_item_bump

`do_item_get` 拿到 `it` 先 `refcount_incr`，再判断是否被 flush 掉（`item_is_flushed`）或已过期（`exptime != 0 && exptime <= current_time`）：两者都 `do_item_unlink` 后返回 `NULL`。没命中这些则调 `do_item_bump(t, it, hv)`。

`do_item_bump` 的逻辑很值得记住：开 `lru_segmented` 时——

- 还没有 `ITEM_ACTIVE`：若也没有 `ITEM_FETCHED`，置 `ITEM_FETCHED`；否则置 `ITEM_ACTIVE`，然后看段号：不在 `COLD_LRU` 就只更新 `it->time`，在 `COLD_LRU` 就走 `lru_bump_async` 异步入 WARM；异步失败则把 `ITEM_ACTIVE` 清回去。
- 也就是**第一次命中只置 FETCHED，第二次才置 ACTIVE**；两段位要凑齐才算「活跃」。

关 `lru_segmented` 时退化成老逻辑：置 `ITEM_FETCHED` 后 `do_item_update(it)`。

### `do_item_link_q` 的哨兵约定

双链的约定是「新条目插在队头」。`do_item_link_q` 开头就 `assert(it != *head)`，并断言「头尾要么都有值要么都空」（`(*head && *tail) || (*head == 0 && *tail == 0)`）。然后：`it->prev = 0`、`it->next = *head`、若旧头存在就让 `旧头->prev = it`、`*head = it`；如果尾为空在第一次挂链时把 `*tail` 也指到它。这样**链表用 `NULL` 作为两端结束标记**，不需要单独的哨兵节点。

### 摘链时的四个断言

`do_item_unlink_q` 在摘掉节点时必须同时更新头与尾：如果 `*head == it` 就断言它的 `prev` 为 0 并把头移到它的后继；如果 `*tail == it` 就断言它的 `next` 为 0 并把尾移到它的前驱。后面还有两句 `assert(it->next != it)` 与 `assert(it->prev != it)` 防止自环。改完之后相邻节点的指针互连，最后 `sizes[...]--`、`sizes_bytes[...] -= ITEM_ntotal(it)`。

### 一条被淘汰的条目怎么走

`lru_pull_tail(id, cur_lru, ..., LRU_PULL_EVICT, ...)` 从 `tails[id]` 开始往上找，最多试 `tries = 5` 个；每遇到一个不是 crawler 标记的节点就 `item_trylock` + 检查引用。找到能淘汰的，就 `do_item_unlink` 并从 freelist 或分配器回收。因为 `lru_pull_tail` 一种情况是「拿不到引用」，另一种是「条目过期」，`do_item_alloc_pull` 才需要在循环里多加几次尝试。

### 变长头部的实际计算顺序

`item_make_header` 只做加法：`sizeof(item) + nkey + *nsuffix + nbytes`，其中 `*nsuffix` 是 0 或 `sizeof(flags)`。注意它**不包含** CAS 的 8 字节——那是在 `do_item_alloc` 里单独决定的。这条分界很容易记混，因为 `ITEM_ntotal` 这个宏把 CAS 与 CFLAFS 都算进去了：写分配路径时要用「函数 + 可能的 8」，读已有条目时用宏。

## 一次操作里数据怎么变

### 一次 Put 的字段变化

1. `do_item_alloc` 返回 `it`：`slabs_clsid = id | HOT_LRU`，`nkey`、`nbytes`、`exptime` 写进头，`ITEM_key(it)` 处拷贝键、`ITEM_data(it)` 处留空待填；
2. `do_item_link`：`it_flags |= ITEM_LINKED`、`time=current_time`、CAS 写入 `ITEM_set_cas`、挂 hash 与 LRU、`refcount` 1→2；
3. 之后的写数据与 `refcount` 释放（由协议层调用方完成）不影响头里的字段布局。

### 一次 Get 的两次命中

- 第一次：`ITEM_ACTIVE` 没置、`ITEM_FETCHED` 没置 → 只置 `ITEM_FETCHED`，位置不动；
- 第二次：`ITEM_FETCHED` 已在 → 置 `ITEM_ACTIVE`；若在 `COLD_LRU`，把搬运动作投进异步队列 `lru_bump_async`；否则仅 `time` 刷新。
- 若 `do_item_bump` 的半路异步提交失败，把 `ITEM_ACTIVE` 清掉——下次命中会再试。

### 过期与 flush 的路径

`do_item_get` 先看 `item_is_flushed(it)` 再看 `exptime`：命中任一条就 `do_item_unlink` + `STORAGE_delete` + `do_item_remove`，并把 `was_found` 记成 2 或 3（flush 还是 expire），stats 里对应 `get_flushed` 与 `get_expired`。这条路径说明**过期不是删除，而是读到才发现**。

### 分配失败时会发生什么

`do_item_alloc_pull` 的循环最多转十次。每次抽不到就在统计里记一次 `direct_reclaims`；十次都失败则 `do_item_alloc` 把 `itemstats[id].outofmemory` 加一、返回 `NULL`，交给协议层回「SERVER_ERROR out of memory」一类错误。也就是说**淘汰与分配是同一段循环里的两件事**，没有独立的「先淘汰再重试」的调度层。

### 链接与摘链的对称

链接走 `do_item_link`：置 `ITEM_LINKED`、推进 `time`、累计 `curr_bytes` 与 `curr_items`、写 CAS、`assoc_insert`、`item_link_q`、`refcount_incr`。摘链走 `do_item_unlink`：清 `ITEM_LINKED`、回退统计、`assoc_delete`、`item_unlink_q`、`do_item_remove`。两者都遵循「**先改标志与计数，再动链**」这个次序，因为任何并发读者只要在链上看到这个节点，就应该同时看到一致的字段。

### 被 flush 与过期怎么分辨

`do_item_get` 有两个独立判定：`item_is_flushed(it)` 与 `exptime != 0 && exptime <= current_time`。命中前者把统计的 `get_flushed` 加一，命中后者加 `get_expired`，并把 `was_found` 分别记成 2 与 3（0 是没找到、1 是找到了）。这样统计里能分开看「被 flush 清掉」与「自己过期」两类读空。

### 候选读空的三条路径

读一条键，走到 `do_item_get` 时可能落到三条分支：①`assoc_find` 返回 `NULL`，压根没有；②找到了但 `item_is_flushed` 为真——这来自 flush_all 的标记，丢掉并让 `was_found=2`；③找到了但已过期——丢掉并让 `was_found=3`。三条分支最终都让调用方看到「读不到」，但统计里分属三项，也从另一面说明**删除有两种不同的语义**：显式删和过期删。

### 一次 Put 的字段变化

分配：从 freelist 拿到内存 → 设 `slabs_clsid = id | HOT_LRU`（或按 ttl 决定 TEMP、按 `lru_segmented` 决定 COLD）→ 写 `nkey`、`nbytes`、`exptime` → 拷贝键。链接：`it_flags |= ITEM_LINKED`、`time = current_time`、`refcount_incr`、置 CAS。两步之间条目的 `refcount` 从 1 变 2，最后协议层写入值后减回 1。

## 关键取舍

- **头是固定大小、尾巴是可变长度**：头字段都能被宏按偏移找到，省掉「变长头」的解析；代价是尾部要靠标志位拼，读宏时必须先判断 CAS 与 CFLAGS 两位。
- **class 与 LRU 段挤一个字节**：省下结构体一个字段、也让 `heads[]`/`tails[]` 的数组索引直接用 `slabs_clsid`；代价是 class 上限只有 63 个（低 6 位）。
- **位标志而不是枚举字段**：可以同时表达多个状态（CHUNKED + CHUNK、HDR + LINKED），代价是 `it_flags` 一旦被 `=` 覆盖式赋值就会丢状态，只能逐位 `|=` / `&=`。
- **命中时只抬「活跃位」不立刻搬**：把搬条目这种要锁 LRU 的活交给异步路径，读路径只改两个 bit；代价是 WARM 的迁移有一段延迟。

- **过期惰性处理**：`do_item_get` 读到过期条目才 `do_item_unlink`，而不是后台扫表。好处是写路径没有额外成本；代价是过期条目会占着内存直到被读到或被 LRU 淘汰。
- **大值拆块**：头从一个 class 借、块从别的 class 借，避免为了放一个超大头而把整页内存留给它；代价是释放时要按 `ITEM_CHUNKED`/`ITEM_CHUNK` 分别处理，统计也按 class 分开记。
- **`slabs_clsid` 一个字节两用**：省下一个字段、也让 `heads[...]` 的下标直接可用；代价是 class 数上限 63，而且读 class 必须掩位。

- **C 结构体 + 宏偏移的写法**：不需要为「有没有 CAS / 有没有 flags」各写一个结构体，运行时判断一次就是一次位与；代价是任何读键与值的代码都只能经宏，直接访问 `data` 会算错位置。
- **LRU 段用位与编码而不是枚举**：`HOT_LRU | id` 这种写法能直接拼进一个字节；代价是要在 `heads[]` 这种跨段数组里小心越界——`heads` 的长度必须覆盖 `4 << 6` 即 256 个槽。
- **两个锁分工**：链表互连用 `lru_locks[id]`，条目内容用 item 锁，两把锁的加锁顺序固定（先条目锁、后 LRU 锁）；代价是路径上必须清楚自己现在持哪把，否则 `item_trylock` 拿不到就放弃。

## 边界与常见误解

- **以为 `ITEM_ntotal` 是固定值**：它随 `it_flags` 里的 `ITEM_CAS` / `ITEM_CFLAGS` 变化，同一条键在 CAS 开关不同时占的字节不同。
- **以为 `slabs_clsid` 就是 class**：读 class 要用 `ITEM_clsid(item)` 掩掉高两位，直接用会把 LRU 段码当成 class 号。
- **以为第二次命中就一定会被搬走**：异步提交可能失败，失败后 `ITEM_ACTIVE` 会被清掉，下一次命中再试。
- **以为命中会重置过期时间**：`do_item_get` 只 `do_item_bump`，不碰 `exptime`；要改过期时间得走 `do_item_touch`。
- **以为 `do_item_unlink` 只摘 LRU 链**：它同时摘 hash 链并减统计、再 `do_item_remove`。

- **以为 `ITEM_ntotal` 与 `item_make_header` 的返回值是同一件事**：后者不含 CAS 的 8 字节，`do_item_alloc` 里是先拿它再加 `sizeof(uint64_t)` 的；宏则把 CAS 与 CFLAFS 都算进去了。

- **以为 `lru_pull_tail` 的返回值是「删了几个」**：它是「移除、过期或淘汰的条目数」，调用方拿它决定是否重试，并不关心具体是哪一种。
- **以为 `do_item_update` 一定把条目搬进 WARM**：它只是 `time` 刷新与队列重排；真正决定段的是 `do_item_bump` 里 `ITEM_ACTIVE` 的判断与 `lru_bump_async` 的调用。
- **以为 `heads[]` / `tails[]` 每段一个数组**：实际是一个按 `slabs_clsid` 全长索引的数组，段号乘进了下标里；所以访问时 `id` 必须已经或上段码。
- **以为 `servername` 那类字段也在 item 头里**：不在；头只放与存储相关的字段，协议层的信息不进来。

## 源码落点

- `items.c`：`do_item_alloc`（约 249 行起）、`do_item_alloc_pull`（162 行）、`do_item_alloc_chunk`（208 行）、`do_item_link`（485 行）、`do_item_unlink`（507 行）、`do_item_link_q` / `do_item_unlink_q`（407 / 447 行）、`do_item_get`（974 行）、`do_item_bump`（1032 行）、`lru_pull_tail`（1072 行）。
- `memcached.h`：`struct _stritem`（613 行起）、`ITEM_*` 标志位（582 行起）、`ITEM_key` / `ITEM_suffix` / `ITEM_data` / `ITEM_ntotal` / `ITEM_clsid` / `ITEM_lruid`（139–155 行）。
- `items.h`：`HOT_LRU` / `WARM_LRU` / `COLD_LRU` / `TEMP_LRU` 四个段码与 `CLEAR_LRU` / `GET_LRU`。

## 参考

- [Memcached 源码仓库](https://github.com/memcached/memcached)：`items.c`、`memcached.h`、`items.h`，本页全部符号的出处。
- [Memcached 文档](https://github.com/memcached/memcached/blob/master/doc/protocol.txt)：协议层与 item 的关系。

## 与主核 / AI 的关系

这一页对「缓存层怎么设计结构」有三个可直接借用的点：①把「锁的边界」写进结构体字段注释里（`next/prev` 受 LRU 锁、其余受 item 锁），比在调用点零散加锁更难出错；②把「级」与「段」这类分类码编进同一个字节，让数组下标与分类判定共用一次位运算；③把多次命中的活跃度用两个独立位（FETCHED / ACTIVE）表达而不是一个计数器，省空间也让判定成为一次位与。主核若要有热点淘汰，这三条可以直接照做。
