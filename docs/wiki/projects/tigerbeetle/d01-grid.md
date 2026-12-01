---
project: tigerbeetle
feature: grid
title: Grid 块寻址与缓存层
page_type: feature
schema_version: 1
refs:
  - path: src/vsr/grid.zig
    symbols: [GridType, CachePolicy, BlockPtr, CheckpointTrailer]
---
## 一句话职责

`Grid` 把磁盘抽象成按 `u64` 地址访问的定长块（`block_size` 字节），在内存里做 16 路组相联缓存，并把本地读失败的请求排队等待跨副本修复。

## 机制是什么

文件头注释定义：「The Grid provides access to on-disk blocks (blobs of `block_size` bytes). Each block is identified by an "address" (`u64`, beginning at 1). Recently/frequently-used blocks are transparently cached in memory.」注意**地址从 1 开始**，0 被保留作哨兵（这与 `FreeSet` 的注释一致）。`BlockPtr = *align(sector_size) [block_size]u8`，`BlockPtrConst` 是 const 版本——**块指针强制扇区对齐**。

`GridType(Storage)`（第 30 行）内部 `const Grid = @This();`，持有 `superblock`、`trace`、`free_set`、两个 `CheckpointTrailer`（分别用于 free set 的 acquired / released 编码）、块数组 `blocks: []align(sector_size) [block_size]u8`、引用计数 `blocks_references`、`blocks_missing`（`GridBlocksMissing`）与 16 路组相联 `Cache`。

**缓存的关键 indirect 层。** `cache: Cache` 与 `cache_locations: []u32` 分离，注释解释：「The block at cache[x] is found at blocks[cache_locations[x]]. This indirection is necessary because the SetAssociativeCache is not aware of references held by e.g. scans, so it may evict a block we still need.」**缓存淘汰与引用计数解耦**——缓存可以逐出，但正在被扫描引用的块由 stash（`stash_free` / `stash_used` / `stash_available`）保活。

## 怎么实现的

**三种缓存策略 `CachePolicy`。** `cache_bypass = 0`（不查不缓存）、`cache_lookup_no_admit = 1`（查但不缓存新读）、`cache_lookup_and_admit = 2`（查且缓存）。注释说明枚举顺序按优先级排列，可用 `max()` 选最高优先级——**策略是可组合的**。

**读请求的双回调模式。** `ReadBlockCallback` 是 union：`from_local_storage`（本地失败就报错）与 `from_local_or_global_storage`（本地失败进入链表，Replica 每 tick 询问，直到块被修复后回调才触发）。这直接支撑跨副本块修复：`read_global_queue` 专门放「本地已失败、等待其它副本修复」的读。

**块校验分类。** `ReadBlockResult` union 区分 `valid`、`invalid_checksum`（块头 checksum 错）、`invalid_checksum_body`（块体错）、`unexpected_command`（header 合法但 command 不是 block，注释说这是 misdirected IO）、`unexpected_checksum`（块有效但不是期望的块）、`invalid_padding`（最后扇区 padding 损坏，「repair it just to be safe」）。注释强调「Although we distinguish between the reasons why the block is invalid, we only use this info for logging, not logic」——**细分原因只用于诊断，不影响修复决策**。

**checkpoint 一致性。** `Write` 与 `Read` 都带 `checkpoint_id: u128`，注释说明写入/读取期间校验 checkpoint 不推进；`Read` 还带 `coherent: bool`，注释写明 `coherent=true` 表示块属于当前 checkpoint、读会在下一个 checkpoint 前完成、回调必须是 `from_local_or_global_storage`。这套机制把「块的生命周期与 checkpoint 绑定」显式化。

**I/O 队列分层。** `write_iops` / `read_iops` 是 `IOPSType` 限流队列，`write_queue` / `read_queue` 是请求链表，`read_pending_queue` 是「已入 read_queue 但还没拿到 read_iops」的等待链，`read_global_queue` 是等修复的读。四层队列把「调度」「限流」「跨副本恢复」分开治理。

## 关键取舍

**源码事实：** `src/vsr/grid.zig`（1741 行）模块注释 "Each block is identified by an address (u64, beginning at 1)"；`BlockPtr = *align(sector_size) [block_size]u8`；`CachePolicy` 三档（79-86 行）；`ReadBlockCallback.from_local_or_global_storage` 注释 "this read will be added to a linked list, which Replica can then interrogate each tick"；`cache_locations` 的 indirect 注释 "the SetAssociativeCache is not aware of references held by e.g. scans, so it may evict a block we still need"；`set_associative_cache_ways = 16`；`Read.coherent: bool` 与 `checkpoint_id: u128`。

**架构推论：** 「缓存 indirect + stash 引用计数」让高速缓存可以激进淘汰而不破坏正在进行的扫描。

**架构推论：** 「读失败分两种回调」把跨副本修复变成读路径的一等状态，而非异常分支。

**架构推论：** 「块校验细分只用于日志」避免诊断分类污染修复逻辑。

**架构推论：** 「读写带 checkpoint_id」把 checkpoint 边界变成可校验的并发约束。

而有一处主核明显更强：**`engine/db/` 的 buffer pool 有 `pg_buffercache` 扩展可查每个页的 dirty/usage count**；TigerBeetle 的 Grid 缓存命中、stash 占用只能从代码不变量与 trace 推断，缺少可查询的缓存视图。

对 agent 工程最直接的价值有五条。其一，**「缓存与引用计数解耦」**：高淘汰率的缓存不能假设用户不持有对象。其二，**「失败回调分本地/全局」**：agent 的取数失败要区分「重试本地」与「请求同伴」。其三，**「诊断细分不进逻辑」**：错误分类用于日志，修复决策保持单一。其四，**「操作携带epoch/checkpoint 标识」**：并发操作要能检测版本推进。其五，**「队列分层治理」**：调度、限流、恢复各占一条队列。
## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/vsr/grid.zig` | `GridType` | 块存储层工厂（1741 行文件） |
| `src/vsr/grid.zig` | `CachePolicy` | 三档缓存策略 |
| `src/vsr/grid.zig` | `BlockPtr` | 扇区对齐块指针类型 |
| `src/vsr/grid.zig` | `CheckpointTrailer` | free set 在 checkpoint 中的编码 |

## 参考

- [TigerBeetle 源码仓库](https://github.com/tigerbeetle/tigerbeetle)
- [PostgreSQL buffer cache 文档](https://www.postgresql.org/docs/current/storage-buffer.html)
- [PostgreSQL pg_buffercache 扩展](https://www.postgresql.org/docs/current/pgbuffercache.html)

## 与主核 / AI 的关系

**与 PostgreSQL 的对照：** 主核 `engine/db/` 的 buffer pool 缓存的是 B-tree/heap 页，通过 `pg_buffercache` 可查 dirty 与 usage；TigerBeetle 的 Grid 缓存的是定长 block，用 16 路组相联 + indirect `cache_locations` + stash 引用计数，且本地读失败会自动转到 `read_global_queue` 等跨副本修复——**这是单节点 buffer pool 没有的能力**。

**对 agent 工程的启示：** 其一，缓存与引用计数解耦以支持激进淘汰；其二，失败回调分本地/全局两条路径；其三，错误细分只进日志不进决策；其四，并发操作携带 checkpoint 标识防版本推进；其五，调度/限流/恢复队列分层治理。
