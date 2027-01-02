---
project: rocksdb
feature: cache
title: 分片 Block Cache 与淘汰
page_type: feature
schema_version: 2
refs:
  - path: cache/lru_cache.cc
    symbols: [LRUCache, Insert, Lookup, Erase]
  - path: cache/clock_cache.h
    symbols: [ClockCache, GetTable, ShardedCache]
---

<figure class="wiki-viz" data-viz="rocksdb-e01-cache" data-kind="flow-chart" data-title="分片 Block Cache 与淘汰：ShardedCache、LRU 链表与引用计数"></figure>

## 一句话职责



把索引块、数据块、过滤块缓存进按哈希分片的内存池，用 LRU 或 CLOCK 淘汰策略在并发下维持命中率与内存上限。

把从 SST 读出的解压块按「文件号 + 块偏移」缓存在内存里，通过 ShardedCache 把容量与锁切成若干分片、每片用 LRU（哈希表 + 双向链表 + 引用计数）或近似 LRU 的时钟算法淘汰，使重复读取命中时不必再读盘、解压与校验。

把从 SST 读出的解压块按「文件号 + 块偏移」缓存在内存里，通过 ShardedCache 把容量与锁切成若干分片、每片用 LRU（哈希表 + 双向链表 + 引用计数）或近似 LRU 的时钟算法淘汰，使重复读取命中时不必再读盘、解压与校验。

## 先讲个场景


一个频繁访问的热点键每秒被读上万次，每次都要从 SST 里取同一个数据块。如果不缓存，每次都得从文件读一段字节、解压、校验，再在块内查找——CPU 与 I/O 全浪费在重复劳动上。RocksDB 的 block cache 就是为此存在的：从文件读出来的块（解压后）留在内存里，下次同一个块再来直接命中；每个表、每个数据库的读写共享这一份缓存。

但是成千上万条读线程同时来查同一个缓存时，一把全局大锁会成为瓶颈。于是缓存被切成若干分片，每个分片各有一把锁与独立的容量；块的键（文件号加块偏移）哈希到某一片，不同片互不阻塞。在每一片内部，RocksDB 默认用最近最少使用的双向链表做淘汰，也提供近似 LRU 的环形时钟策略以减少元数据与锁内操作。而无论哪种策略，都有一个共同的约束：淘汰一个缓存项时，可能仍有读线程正拿着这个块在用，不能立刻释放它——这就是引用计数存在的原因。

## 数据结构长什么样




### `ShardedCache` 与分片

`ShardedCache`（`cache/sharded_cache.h`）继承自 `Cache` 抽象类。它把总容量切开：`GetPerShardCapacity()` 返回每片容量（`capacity / num_shards`，按最小值约束处理）。每个 shard 是一个具体策略对象（`LRUCacheShard` 或 `ClockCacheShard`），各自拥有独立的互斥锁与自己的哈希表、淘汰结构。一次 `Lookup(key)` 先按 key 的哈希决定 shard，再在该 shard 的锁内完成查找。

### `LRUHandle`：一个缓存项

`LRUHandle`（LRU 实现的内部结构）字段包括：`void* value`、`void (*deleter)(...)`、`size_t charge`、`size_t key_length`、`char key_data[1]`（变长键，紧跟在结构后面）、`uint32_t hash`、`uint32_t refs`（引用计数）、`LRUCacheShard::LRUHandle* next`（哈希桶链）、`LRUHandle* prev` / `next`（LRU 双向链表）、`uint64_t hash_next` 等。`in_cache` 语义由「是否在哈希表里」表达。`LRUHandle` 的引用计数是它能在被淘汰后继续存活的关键。

### `LRUCacheShard` 的内部结构

一个 shard 有：哈希桶数组 `table_`（桶数 `length_`，每个桶是一个 `LRUHandle*` 链表）、一个「高优先级池」链表 `high_pri_pool_` 与低优先级链表、`lru_` 指针（低优先级链表的头）、`usage_`（当前所有项 charge 之和）、`capacity_`、`mutex_`、`high_pri_pool_ratio` 等。`LRUHandle` 在链表中按最近使用排序：链表的头是最近使用的，尾部是「低优先级里最久未用的」。

### `ClockCacheShard`

`ClockCacheShard`（`cache/clock_cache.h`）实现环形时钟算法：内部有一个槽数组（`CacheSlot`，含 `Acquire`/`Release`/`IsOccupied`/访问位等状态），`Lookup` 命中把访问位置位；`Insert` 时顺时针扫描，若槽的访问位为一就清零继续，为零就替换。它没有双向链表移动的开销，适合高并发低延迟的读热点；但淘汰结果只是近似 LRU。头文件里 `ClockCache` 与 `LRUCache` 共享 `ShardedCache` 基类，构造参数与统计接口一致。

### 一条块缓存项带着哪些东西

一个缓存项除了保存块的数据（解压后的字节）与它占用的容量字节数之外，还必须保存用来定位它的键——也就是文件号加块偏移组成的那一小段字节；此外有它的哈希值、引用计数、在哈希桶中的后继指针，以及在淘汰链表中的前后指针。所有这些字段合起来就是一个缓存项对象；键是变长的，直接紧跟在结构体的定长部分之后，避免多一次内存分配。缓存之所以需要记住自己占用了多少容量，是因为淘汰判断看的是「所有项的占用之和是否超过容量」，而不是项的数量。

### 高优先级池与低优先级池

LRU 链表的尾部是最久未使用的项，最先被淘汰。但只读一次就被丢弃的块（如一次性大范围扫描读到的块）如果被插到链表头部，会把反复访问的热点块一路挤向尾部。为此分片内部区分两条逻辑上的池子：高优先级池与低优先级池；根据块的用途或插入标志，它可以被放进高优先级池，高优先级池里的项只有在低优先级池清空之后才会被淘汰。这并不改变引用的语义，只是调整了淘汰的先后次序。

## 机制是什么


**block cache 是 RocksDB 读路径的第二道防线**（第一道是 bloom filter）。从 SST 读出的块可以留在内存里复用，避免重复解压与 I/O。

**分层结构是「Cache → ShardedCache → 具体策略」**。`cache/sharded_cache.h` 定义 `ShardedCache`，把总容量平均切给 N 个 shard（`GetPerShardCapacity()`），每个 shard 独立加锁。**分片是对抗锁竞争的第一手段：不同的 key 哈希到不同 shard，互不阻塞**。

**两种策略并列**：

- **`LRUCache`**（`cache/lru_cache.cc`）：经典 LRU，shard 内一把 mutex，维护 `lru_` 双向链表与 `LRUHandleTable` 哈希表；支持 `high_pri_pool_ratio` / `low_pri_pool_ratio` 的优先级池。
- **`ClockCache` / HyperClockCache**（`cache/clock_cache.h`）：注释明确说明它「specifically tailored for use as BlockBasedTableOptions::block_cache」，优势是「Lock/wait free (no waits or spins) for efficiency under high concurrency」、「For concurrency control, most Lookup() and essentially all Release() are a single atomic add operation」，用「generalized + aging variant of CLOCK eviction」。代价是哈希表不可扩容（固定容量）、只支持 16 字节 key、优先级强制较宽松。

**统一的 `Cache` 接口让 block cache 策略可替换**：`Insert` / `Lookup` / `Erase` 三个核心动作 + `Release`（引用计数减一）。**「插入要有 charge（字节成本）」是这套接口的关键设计**——缓存按字节而非按条目计量。

**`LRUHandleTable` 的扩容上限是显式常量**：`Resize` 在 `length_bits_ >= max_length_bits_` 或 `>= 31` 时直接返回，注释解释「if we made the table bigger, we would allocate more addresses but only the same number would be used」以及「Avoid undefined behavior shifting uint32_t by 32」。**「扩容必须有上限，且上限要有理由」**。

**`GetPinnedUsage` 是 `usage_ - lru_usage_`**：`lru_usage_` 是所有仍在 LRU 链表里的条目占用，两者之差就是被外部持有的部分。**「pin 占用由两个计数器相减得出」让统计只需维护两个数，而不是遍历**。

### 为什么分片能提升并发而不同时提高全局命中率

在单个 LRU 链表上做每次命中的「挪到表头」需要独占那把锁。若把容量切成 N 片、每片一条小链表，命中时只需锁住自己那一片，冲突概率随 N 下降。代价是容量也被静态切成 N 份：某片的项不能淘汰到别的片去腾地方，所以若访问分布高度偏斜，热片会频繁淘汰而冷片还空着。实际部署里常通过调大分片数或选合适容量来平衡这两者。

## 怎么实现的




**`LRUCacheShard::Insert`（`lru_cache.cc`）只做三件事**：`CreateHandle` 分配 handle、设置 priority 与 in_cache 标记，然后交给 `InsertItem`做真正的插入与淘汰。**「构造」与「插入」分离，让 standalone handle 可以复用同一构造逻辑**。

**`InsertItem` 的核心语义在容量控制上**：`EvictFromLRU` 把候选条目摘到 `last_reference_list`，然后在锁外 `NotifyEvicted`。**「先摘链、后通知」避免在持锁期间回调用户代码**——这是避免死锁的经典纪律。

**`LRUCacheShard::Lookup`** 在锁内查哈希表、命中就把 handle 移到 LRU 头部并 `Ref()`，返回给调用方。调用方用完后必须 `Release`——**「Lookup 即加引用、Release 即减引用」让 handle 在缓存淘汰后仍可安全使用**。

**`LRUCacheShard::Erase`** 的注释很关键：「Free the entry here outside of mutex for performance reasons」——锁内只从哈希表移除并更新计数，锁外才 `e->Free(...)`。**「析构放锁外」是热点缓存的必备纪律**。

**`CreateStandalone`** 是一个特殊路径：创建不入哈希表的独立 handle，仍计入 `usage_`，若 `strict_capacity_limit_` 且超容量则可能「uncharged」（`kUnchargedStandaloneTotalCharge`）或返回 nullptr。**「独立 handle 可以记账也可以不记账」把内存预算的控制权交给调用方**。

**HyperClockCache 的取舍**：固定容量换来完全无锁；`Release()` 只做一次原子减，不主动删除无引用条目，因此「If pinned entries leave little or nothing eligible for eviction, performance can degrade substantially」。**这是用可预测性换极端并发下的最坏情况**。

### `LRUCache::Lookup` 的核心步骤

`LRUCacheShard::Lookup(Key key, uint32_t hash)`：加锁 → `table_.Lookup(key, hash)` 找到 handle → 若找到且仍在缓存中则 `Ref(handle)`（`refs.fetch_add(1)`）→ `LRU_Remove(handle)` 并从 LRU 链表头插入（`LRU_Append`）→ 按高优先级池策略更新计数 → 解锁返回。`LRUCache::Insert(key, value, charge, deleter)` 委托给对应 shard 的 `Insert`：先按 charge 判断是否能放入（与 `strict_capacity_limit` 相关）→ 建立 `LRUHandle` → 加入哈希表 → 放入 LRU 链表头 → 若 `usage_ > capacity_` 进入 `EvictFromCache` 循环，从链表尾淘汰 `refs == 1` 的项。

### `Release` 与 deleter

`Cache::Release(Handle* h)` 最终调用到 `LRUCacheShard::Release(handle)`：减少 `refs`，若归零则调用该 handle 的 deleter 释放 value 与 handle 自身内存；若 handle 仍在缓存中，缓存自身持有的那个引用不会让它归零。`Cache::Erase(key)` 与 `Release` 不同：它把 handle 从哈希表与链表中摘除（`in_cache = false`），然后调用一次 `Release` 归还缓存的引用——若有读者还持有，不会立即 free。

### 分片对象的构造与查找路径

创建一个缓存时，先按请求的分片数分配一个分片对象数组，每片对象的容量是总容量除以分片数并按最小值取整；再为每片初始化它的哈希桶数组、空链表头与互斥锁。查找一个键时，先把键的字节算成一个哈希值，然后不对分片数取模，而是用哈希的高位与掩码决定落到哪个分片；定位到分片后先加该分片的锁，在分片的哈希桶里顺着链表找键相同的项。找到后把它的引用计数加一、从当前位置摘出并挂到最近使用的一端，解锁返回。插入的路径相似：先在锁内决定有没有足够的容量放下，再创建项、挂入哈希桶与链表头、超出容量就从尾部逐个淘汰；若开启了严格容量限制且一个项本身就超过容量，则插入会直接失败而不是强行放入。

### 分片对象的构造与查找路径

创建一个缓存时，先按请求的分片数分配一个分片对象数组，每片对象的容量是总容量除以分片数并按最小值取整；再为每片初始化它的哈希桶数组、空链表头与互斥锁。查找一个键时，先把键的字节算成一个哈希值，然后不对分片数取模，而是用哈希的高位与掩码决定落到哪个分片；定位到分片后先加该分片的锁，在分片的哈希桶里顺着链表找键相同的项。找到后把它的引用计数加一、从当前位置摘出并挂到最近使用的一端，解锁返回。插入的路径相似：先在锁内决定有没有足够的容量放下，再创建项、挂入哈希桶与链表头、超出容量就从尾部逐个淘汰；若开启了严格容量限制且一个项本身就超过容量，则插入会直接失败而不是强行放入。

## 一次操作里数据怎么变




### 一次 Lookup 命中时句柄的变化

1. 调用 `BlockCache::Lookup(CacheKey)` → 计算哈希 → 选 shard → 加锁。
2. 在 shard 的哈希表里找到对应 `LRUHandle*`：`refs += 1`（交给调用者的新引用）；`in_cache` 为真，说明它仍在缓存里。
3. 把该 handle 从它当前所在链表中摘出、插到 LRU 链表头部（或高优先级池头部），标记 `InHighPriPool` 与「已访问」。
4. 解锁并返回该 handle 的 `Cache::Handle*`。调用者拿到后用它读块内容；用完后必须调用 `Release(handle)`。

### 一次 Insert 触发淘汰时发生什么

1. 构造新的 `LRUHandle`，`charge = 块字节数 + 元数据估计`，`refs = 1`（调用者持有），`in_cache = true`。
2. 放入哈希表与 LRU 链表头，`usage_ += charge`。
3. 若 `usage_ > capacity_`：从链表尾取 handle，若它 `refs == 1`（只有缓存自身持有）则将其从哈希表移除、`in_cache = false`、`refs--` 归零 → 调用 deleter 释放内存；`usage_ -= charge`。若 `refs > 1`（仍有读者持有），则此 handle 暂时不能释放，但它已不在缓存里，后续不会再被命中；等最后一个读者 `Release` 时才真正释放。
4. 重复此过程直到 `usage_ <= capacity_`，或者达到了 `strict_capacity_limit` 允许的短暂超出上限。

### 读者仍持有已被淘汰的块

这种情况的处理正是引用计数的意义：读者手里的 `Handle` 是 `LRUHandle*`，其 `refs` 至少为 1 直到它调用 `Release`。`Release` 里若 `refs` 降到 0 则 `delete` handle 并调用 deleter 释放 value；若它还在缓存中（`in_cache` 为真）则 `refs` 不会归零（缓存自身持有一个引用）。因此淘汰只影响「以后还能不能被命中」，不影响「现在正读着的人」。

### ClockCache 下一个槽的更新

`Lookup` 命中 → 该槽的访问位置位。`Insert` 时若槽被占：读访问位，为 1 则清零并把时钟指针前移一格（第二次机会）；为 0 则把该槽的旧 handle 换出、放入新 handle。如果旧 handle 仍有外部引用，它同样不会立即释放，只是从槽里被摘下。

### 容量紧张时读者与写者交错发生什么

设想分片里只剩很小的空间，一个新块插入后总占用超过容量。插入线程在锁内从链表尾开始看：第一个候选如果引用计数为一，说明只有缓存自身拿着它，于是把它从哈希桶摘下、释放其内存与占用计数；若计数大于一，说明有读者正拿着它，淘汰流程跳过它去看更靠前的项，或者把它挪到一边等它自然被释放。读者此时仍能读到完整块内容，用完释放后，该项的计数归零并被回收。于是「容量已满」并不会阻塞任何读者，只是该分片在下一次插入时要多走几步寻找可回收的项；如果所有项都有读者持有，是否允许短暂超出容量取决于严格容量限制开关。

## 边界与常见误解


1. **「缓存里存的是整个 SST 文件」——不是。** 缓存项是单个块（数据块、索引块、过滤块等），键是文件号加块偏移（以及块类型）；同一个文件的每个块各自独立缓存。
2. **「被淘汰的项立刻释放内存」——不一定。** 若还有读者持有（引用计数大于一），内存要等最后一个读者释放时才归还；淘汰只是把它从可命中的集合里移除。
3. **「分片后各片容量可以互相借用」——不能。** 每片容量是总容量静态平分的结果；某一热片满了会先淘汰自己的项，即便其它片还空着。
4. **「ClockCache 与 LRUCache 的淘汰顺序完全一致」——不同。** Clock 给每个被访问过的槽一次「第二次机会」，得到的淘汰顺序只是近似最近最少使用；换来的是更少的元数据与更简单的锁内操作。
5. **「把 block cache 容量设为 0 会让系统出错」——不会。** 关闭缓存只是每次查找都不命中、重新读盘，正确性不受影响；缓存是纯性能设施。
6. **「同一个 cache 不能被多个数据库共享」——可以。** 多个 DB 或列簇可以共用同一个 `BlockCache` 对象，共享同一份内存预算；此时各 DB 的块靠各自的文件号区分。

## 关键取舍


**源码事实：** `cache/clock_cache.h`注释列出 HyperClockCache 的收益与代价：lock/wait free、`Lookup()` 与 `Release()` 多为单原子操作、generalized + aging CLOCK 淘汰；代价是固定版本哈希表不可扩容、只支持 16 字节 key、优先级强制较宽松、「If pinned entries leave little or nothing eligible for eviction, performance can degrade substantially」。`cache/lru_cache.cc` `LRUCacheShard::Insert`、 `InsertItem`、 `Lookup`、 `Erase`（注释「Free the entry here outside of mutex for performance reasons」）、 `CreateStandalone`（`kUnchargedStandaloneTotalCharge` 与 `strict_capacity_limit_`）、 `LRUCache::LRUCache(const LRUCacheOptions& opts) : ShardedCache(opts)`。

**架构推论：** 「按字节 charge 而非按条目」让缓存预算与内存真实占用对齐，**避免大块撑爆缓存**。

**架构推论：** 「分片 + 每片独立锁」是最简单有效的并发扩展方式，代价是容量在分片间不均衡。

**架构推论：** 「Lookup 加引用、Release 减引用」让淘汰与使用解耦，**缓存可以在任何时候淘汰，但使用方仍安全**。

**架构推论：** 「析构与通知放锁外」是避免回调死锁的必要纪律，**任何持锁回调用户代码的设计都应怀疑**。

**而有一处主核明显更强：「缓存页与锁等待可查询」。** 主核的 `storage/pager.c` 配合 `common/lockstat.c` 能回答「哪个页被谁 pin、等锁多久」；RocksDB 的 `GetUsage` / `GetPinnedUsage` 只给总量，**看不到单个条目的归属与等待**。

对 agent 工程最直接的价值有五条。其一，**「按成本记账而非按条数」**：agent 的上下文缓存应按 token 计。其二，**「引用计数 + 显式释放」**：缓存命中后要 pin。其三，**「分片降低竞争」**：热点缓存按 key 分片。其四，**「持锁不回调」**：锁内只做数据结构操作。其五，**「缓存状态可查询」**：占用与 pin 归属要可见。

### LRU 与 Clock：精确度与开销的交换

LRU 的链表在每次命中都要做指针摘除与插入，开销是确定的常数但会增加锁内时间；它的淘汰顺序是精确的「最久未用」。Clock（环形时钟近似）只需置一个访问位、扫描时清位，热路径更短、元数据更少；代价是访问位只有一位，被访问过的项会得到一次额外机会，淘汰的顺序只是近似 LRU。两者都按分片独立维护，因此同样的取舍在各片内独立发生。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `cache/lru_cache.cc` | `LRUCache` | 分片 LRU 实现 |
| `cache/lru_cache.cc` | `Insert` | 创建 handle 并插入 |
| `cache/lru_cache.cc` | `Lookup` | 命中并加引用 |
| `cache/lru_cache.cc` | `Erase` | 移除条目（析构放锁外） |
| `cache/clock_cache.h` | `ClockCache` | 无锁 CLOCK 变体 |
| `cache/clock_cache.h` | `GetTable` | 固定容量哈希表访问 |
| `cache/clock_cache.h` | `ShardedCache` | 分片基类 |

### 符号与文件对应

- `include/rocksdb/cache.h`：`Cache` 抽象接口（`Lookup`、`Insert`、`Erase`、`Release`、`SetCapacity`、`NewLRUCache`、`NewClockCache`）。
- `cache/sharded_cache.h` / `cache/sharded_cache.cc`：`ShardedCache` 的容量分片与哈希选片。
- `cache/lru_cache.h` / `cache/lru_cache.cc`：`LRUCache`、`LRUCacheShard`、`LRUHandle`、`LRUCache::Lookup`、`Insert`、`Erase`。
- `cache/clock_cache.h`：`ClockCache`、`ClockCacheShard`。
- `table/block_based/block_based_table_reader.cc`：`BlockFetcher` 如何用 `BlockCache` 取块。

## 参考




- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [Cache 基类：include/rocksdb/cache.h](https://github.com/facebook/rocksdb/blob/main/include/rocksdb/cache.h)
- [RocksDB Wiki: Block Cache](https://github.com/facebook/rocksdb/wiki/Block-Cache)
- [CLOCK 页置换算法](https://en.wikipedia.org/wiki/Page_replacement_algorithm)

- [RocksDB Wiki：Block Cache](https://github.com/facebook/rocksdb/wiki/Block-Cache)
- [lru_cache.cc 源码](https://github.com/facebook/rocksdb/blob/main/cache/lru_cache.cc)
- [RocksDB Wiki：Memory Usage 与 block cache 预算](https://github.com/facebook/rocksdb/wiki/Memory-usage-in-RocksDB)

- [RocksDB Wiki：Block Cache 的配置与分片说明](https://github.com/facebook/rocksdb/wiki/Block-Cache)
- [lru_cache.cc 源码](https://github.com/facebook/rocksdb/blob/main/cache/lru_cache.cc)
- [include/rocksdb/cache.h 接口文档注释](https://github.com/facebook/rocksdb/blob/main/include/rocksdb/cache.h)

- [RocksDB Wiki：Block Cache 的配置与分片说明](https://github.com/facebook/rocksdb/wiki/Block-Cache)
- [lru_cache.cc 源码](https://github.com/facebook/rocksdb/blob/main/cache/lru_cache.cc)
- [include/rocksdb/cache.h 接口文档注释](https://github.com/facebook/rocksdb/blob/main/include/rocksdb/cache.h)

## 与主核 / AI 的关系

RocksDB 的 block cache 与主核（多模态数据库内核 `engine/db/`）的 `storage/pager.c` 缓冲池在「**如何把磁盘块缓存在内存并用淘汰策略控制占用**」上高度同构，但实现风格差异明显。

**「用户态分片缓存 vs 统一缓冲池」是第一种差异。** RocksDB 的 cache 是可插拔组件，索引块/数据块/过滤块都可以单独配置甚至用不同 cache；主核的 buffer pool 是引擎内核的一部分，所有页（heap、btree、index）共用同一池。**统一池让内存预算只有一个决策点，可插拔让不同块类型有不同策略**。

**「按字节 charge vs 按页固定大小」是第二种差异。** RocksDB 每条目带 `charge`，可精确计量；主核按页（如 8 KB）计量，页内空间利用率由 `page.c` 管理。**前者精确但每条目元数据更多，后者简单但可能浪费页内空间**。

**「引用计数 + Release vs pin/unpin」是同构机制的不同命名**，两者都让淘汰与使用解耦。

**「LRU / CLOCK vs 时钟扫描（clock sweep）」几乎同构**：主核的 buffer pool 常用 clock sweep 近似 LRU，RocksDB 提供两种真实实现可切换。

**而有一处主核明显更强：「脏页与刷盘状态可查询」。** 主核的 pager 能回答「这页是否脏、上次刷盘 LSN、被哪些 xid pin 住」（配合 `common/lockstat.c` 与恢复日志）；RocksDB 的 cache 只缓存不可变块，`GetUsage`/`GetPinnedUsage` 只给总量，**没有单条目归属视图**——因为块本身不可变，不需要脏页概念，但代价是**无法回答「这个块为什么还在内存里」**。

对 agent 工程最直接的价值有五条。其一，**「按成本记账」**：agent 上下文缓存按 token 计。其二，**「引用计数 + 显式释放」**：命中后要 pin。其三，**「分片降低竞争」**：热点缓存按 key 分片。其四，**「持锁不回调」**：锁内只做结构操作。其五，**「缓存状态可查询」**：占用与 pin 归属要可见。
