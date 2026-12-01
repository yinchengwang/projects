---
project: rocksdb
feature: cache
title: 分片 Block Cache 与淘汰
page_type: feature
schema_version: 1
refs:
  - path: cache/lru_cache.cc
    symbols: [LRUCache, Insert, Lookup, Erase]
  - path: cache/clock_cache.h
    symbols: [ClockCache, GetTable, ShardedCache]
---

## 一句话职责

把索引块、数据块、过滤块缓存进按哈希分片的内存池，用 LRU 或 CLOCK 淘汰策略在并发下维持命中率与内存上限。

## 机制是什么

**block cache 是 RocksDB 读路径的第二道防线**（第一道是 bloom filter）。从 SST 读出的块可以留在内存里复用，避免重复解压与 I/O。

**分层结构是「Cache → ShardedCache → 具体策略」**。`cache/sharded_cache.h` 定义 `ShardedCache`，把总容量平均切给 N 个 shard（`GetPerShardCapacity()`），每个 shard 独立加锁。**分片是对抗锁竞争的第一手段：不同的 key 哈希到不同 shard，互不阻塞**。

**两种策略并列**：

- **`LRUCache`**（`cache/lru_cache.cc`）：经典 LRU，shard 内一把 mutex，维护 `lru_` 双向链表与 `LRUHandleTable` 哈希表；支持 `high_pri_pool_ratio` / `low_pri_pool_ratio` 的优先级池。
- **`ClockCache` / HyperClockCache**（`cache/clock_cache.h`）：注释（第 34–70 行）明确说明它「specifically tailored for use as BlockBasedTableOptions::block_cache」，优势是「Lock/wait free (no waits or spins) for efficiency under high concurrency」、「For concurrency control, most Lookup() and essentially all Release() are a single atomic add operation」，用「generalized + aging variant of CLOCK eviction」。代价是哈希表不可扩容（固定容量）、只支持 16 字节 key、优先级强制较宽松。

**统一的 `Cache` 接口让 block cache 策略可替换**：`Insert` / `Lookup` / `Erase` 三个核心动作 + `Release`（引用计数减一）。**「插入要有 charge（字节成本）」是这套接口的关键设计**——缓存按字节而非按条目计量。

**`LRUHandleTable` 的扩容上限是显式常量**：`Resize` 在 `length_bits_ >= max_length_bits_` 或 `>= 31` 时直接返回，注释解释「if we made the table bigger, we would allocate more addresses but only the same number would be used」以及「Avoid undefined behavior shifting uint32_t by 32」。**「扩容必须有上限，且上限要有理由」**。

**`GetPinnedUsage` 是 `usage_ - lru_usage_`**：`lru_usage_` 是所有仍在 LRU 链表里的条目占用，两者之差就是被外部持有的部分。**「pin 占用由两个计数器相减得出」让统计只需维护两个数，而不是遍历**。

## 怎么实现的

**`LRUCacheShard::Insert`（`lru_cache.cc`（第 549 行））只做三件事**：`CreateHandle` 分配 handle、设置 priority 与 in_cache 标记，然后交给 `InsertItem`（第 373 行）做真正的插入与淘汰。**「构造」与「插入」分离，让 standalone handle 可以复用同一构造逻辑**。

**`InsertItem` 的核心语义在容量控制上**：`EvictFromLRU` 把候选条目摘到 `last_reference_list`，然后在锁外 `NotifyEvicted`。**「先摘链、后通知」避免在持锁期间回调用户代码**——这是避免死锁的经典纪律。

**`LRUCacheShard::Lookup`（第 431 行）** 在锁内查哈希表、命中就把 handle 移到 LRU 头部并 `Ref()`，返回给调用方。调用方用完后必须 `Release`——**「Lookup 即加引用、Release 即减引用」让 handle 在缓存淘汰后仍可安全使用**。

**`LRUCacheShard::Erase`（第 592 行）** 的注释很关键：「Free the entry here outside of mutex for performance reasons」——锁内只从哈希表移除并更新计数，锁外才 `e->Free(...)`。**「析构放锁外」是热点缓存的必备纪律**。

**`CreateStandalone`（第 560 行）** 是一个特殊路径：创建不入哈希表的独立 handle，仍计入 `usage_`，若 `strict_capacity_limit_` 且超容量则可能「uncharged」（`kUnchargedStandaloneTotalCharge`）或返回 nullptr。**「独立 handle 可以记账也可以不记账」把内存预算的控制权交给调用方**。

**HyperClockCache 的取舍**：固定容量换来完全无锁；`Release()` 只做一次原子减，不主动删除无引用条目，因此「If pinned entries leave little or nothing eligible for eviction, performance can degrade substantially」。**这是用可预测性换极端并发下的最坏情况**。

## 关键取舍

**源码事实：** `cache/clock_cache.h`（1245 行）第 34–70 行注释列出 HyperClockCache 的收益与代价：lock/wait free、`Lookup()` 与 `Release()` 多为单原子操作、generalized + aging CLOCK 淘汰；代价是固定版本哈希表不可扩容、只支持 16 字节 key、优先级强制较宽松、「If pinned entries leave little or nothing eligible for eviction, performance can degrade substantially」。`cache/lru_cache.cc`（737 行）第 549 行 `LRUCacheShard::Insert`、第 373 行 `InsertItem`、第 431 行 `Lookup`、第 592 行 `Erase`（注释「Free the entry here outside of mutex for performance reasons」）、第 560 行 `CreateStandalone`（`kUnchargedStandaloneTotalCharge` 与 `strict_capacity_limit_`）、第 652 行 `LRUCache::LRUCache(const LRUCacheOptions& opts) : ShardedCache(opts)`。

**架构推论：** 「按字节 charge 而非按条目」让缓存预算与内存真实占用对齐，**避免大块撑爆缓存**。

**架构推论：** 「分片 + 每片独立锁」是最简单有效的并发扩展方式，代价是容量在分片间不均衡。

**架构推论：** 「Lookup 加引用、Release 减引用」让淘汰与使用解耦，**缓存可以在任何时候淘汰，但使用方仍安全**。

**架构推论：** 「析构与通知放锁外」是避免回调死锁的必要纪律，**任何持锁回调用户代码的设计都应怀疑**。

**而有一处主核明显更强：「缓存页与锁等待可查询」。** 主核的 `storage/pager.c` 配合 `common/lockstat.c` 能回答「哪个页被谁 pin、等锁多久」；RocksDB 的 `GetUsage` / `GetPinnedUsage` 只给总量，**看不到单个条目的归属与等待**。

对 agent 工程最直接的价值有五条。其一，**「按成本记账而非按条数」**：agent 的上下文缓存应按 token 计。其二，**「引用计数 + 显式释放」**：缓存命中后要 pin。其三，**「分片降低竞争」**：热点缓存按 key 分片。其四，**「持锁不回调」**：锁内只做数据结构操作。其五，**「缓存状态可查询」**：占用与 pin 归属要可见。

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

## 参考

- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [Cache 基类：include/rocksdb/cache.h](https://github.com/facebook/rocksdb/blob/main/include/rocksdb/cache.h)
- [RocksDB Wiki: Block Cache](https://github.com/facebook/rocksdb/wiki/Block-Cache)
- [CLOCK 页置换算法](https://en.wikipedia.org/wiki/Page_replacement_algorithm)

## 与主核 / AI 的关系

RocksDB 的 block cache 与主核（多模态数据库内核 `engine/db/`）的 `storage/pager.c` 缓冲池在「**如何把磁盘块缓存在内存并用淘汰策略控制占用**」上高度同构，但实现风格差异明显。

**「用户态分片缓存 vs 统一缓冲池」是第一种差异。** RocksDB 的 cache 是可插拔组件，索引块/数据块/过滤块都可以单独配置甚至用不同 cache；主核的 buffer pool 是引擎内核的一部分，所有页（heap、btree、index）共用同一池。**统一池让内存预算只有一个决策点，可插拔让不同块类型有不同策略**。

**「按字节 charge vs 按页固定大小」是第二种差异。** RocksDB 每条目带 `charge`，可精确计量；主核按页（如 8 KB）计量，页内空间利用率由 `page.c` 管理。**前者精确但每条目元数据更多，后者简单但可能浪费页内空间**。

**「引用计数 + Release vs pin/unpin」是同构机制的不同命名**，两者都让淘汰与使用解耦。

**「LRU / CLOCK vs 时钟扫描（clock sweep）」几乎同构**：主核的 buffer pool 常用 clock sweep 近似 LRU，RocksDB 提供两种真实实现可切换。

**而有一处主核明显更强：「脏页与刷盘状态可查询」。** 主核的 pager 能回答「这页是否脏、上次刷盘 LSN、被哪些 xid pin 住」（配合 `common/lockstat.c` 与恢复日志）；RocksDB 的 cache 只缓存不可变块，`GetUsage`/`GetPinnedUsage` 只给总量，**没有单条目归属视图**——因为块本身不可变，不需要脏页概念，但代价是**无法回答「这个块为什么还在内存里」**。

对 agent 工程最直接的价值有五条。其一，**「按成本记账」**：agent 上下文缓存按 token 计。其二，**「引用计数 + 显式释放」**：命中后要 pin。其三，**「分片降低竞争」**：热点缓存按 key 分片。其四，**「持锁不回调」**：锁内只做结构操作。其五，**「缓存状态可查询」**：占用与 pin 归属要可见。
