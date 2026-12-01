---
project: tigerbeetle
feature: free-set
title: FreeSet 确定性空闲块管理
page_type: feature
schema_version: 1
refs:
  - path: src/vsr/free_set.zig
    symbols: [FreeSet, Reservation, reserve, forfeit, acquire, release, shard_bits]
---
## 一句话职责

`FreeSet` 用 reserve → acquire → forfeit 三阶段把并发块分配变成确定性顺序，并按 checkpoint 有效性延迟回收已释放块。

## 机制是什么

`src/vsr/free_set.zig` 开头 `Reservation` 的注释给出完整生命周期（17-43 行）：「Concurrent callers must reserve free blocks before acquiring them to ensure that acquisition order is deterministic despite concurrent jobs acquiring blocks in nondeterministic order.」四步是：①各 job 按确定性顺序 `reserve()` 自己可能需要的块数上界；②job 并发运行，各自只从自己的 reservation 里 `acquire()`；③完成后 `forfeit()` 丢弃 reservation；④所有 reservation 都 forfeit 后，预留未用的空间回收。

`Reservation` 字段是 `block_base` / `block_count` / `session`，其中 `session` 的注释是「An identifier for each reservation cycle, to verify that old reservations are not reused」——**用会话号防止旧 reservation 被重用**。

`FreeSet` 的核心状态（45-98 行）：`index`（BitSet，某 shard 有空闲块时对应位为 0）、`blocks_acquired`（置位=已占用）、`blocks_released`（本 checkpoint 释放、下个 checkpoint 变 durable 时回收）、`blocks_released_prior_checkpoint_durability`（当前 checkpoint 前释放的临时容器）、`reservation_blocks` / `reservation_count` / `reservation_state` / `reservation_session`。注意 `reservation_state: enum { reserving, forfeiting }`，注释说明「所有 reservation 必须全部 forfeit 后才能再 reserve」——**阶段不可逆，防止交错**。

**shard 设计。** `shard_bits = 8 * cache_line_size * 8 = 4096`（comptime assert）。注释解释：「Each shard is 8 cache lines because the CPU line fill buffer can fetch 10 lines in parallel. And 8 is fast for division when computing the shard of a block. Since the shard is scanned sequentially, the prefetching amortizes the cost of the single cache miss.」并给出容量示例：10TiB 盘 ÷ 64KiB block ÷ (512*8) blocks/shard ÷ 8 shards/byte = 5120B 索引。**用 bitset 分层索引把空闲块查找成本压到常数级**。

## 怎么实现的

**`reserve(reserve_count)`**。先 `assert(set.opened)`、`assert(reservation_state == .reserving)`。用 `find_bit(set.index, ..., .unset)` 找一个有空闲块的 shard，然后从 `max(shard_start * shard_bits, reservation_blocks)` 开始连续找 `reserve_count` 个未占用块（可能跨过已占用块，注释说「reservation may cover (and ignore) already-acquired blocks due to fragmentation」）。若块号超过 `blocks_count_limit` 返回 `null`。最后推进 `reservation_blocks += block_count`、`reservation_count += 1`，返回带 `session` 的 reservation。

**`forfeit(reservation)`**。assert session 匹配，`reservation_count -= 1`；若归零则 `reservation_blocks = 0`、`reservation_session +%= 1`、`reservation_state = .reserving`——**session 自增让所有旧 reservation 失效**；否则 `reservation_state = .forfeiting`，禁止新的 reserve。

**`acquire(reservation)`**。assert reservation 属于当前 cycle，在 `[reservation.block_base, block_base+block_count)` 范围内找未置位块，同时检查它不在 `blocks_released` 或 prior-durability 集合里。找到后置 `blocks_acquired` 位，若整个 shard 已满则 `index.set(shard)`，返回 `address = block + 1`（再次印证地址从 1 开始）。

**`release(address)` 的延迟回收。** 注释解释：「Leave the address acquired for now, but free it when the next checkpoint becomes durable. This ensures that it will not be overwritten during the current checkpoint — the block may still be needed if we crash and recover from the current checkpoint.」实现上：若 `checkpoint_durable` 为 true 直接 `blocks_released.set(block)`，否则放入 `blocks_released_prior_checkpoint_durability`。`mark_checkpoint_durable()` 在 checkpoint 变 durable 后把 prior 集合搬到 `blocks_released` 并调用 `free()` 真正清空位。**这是「崩溃恢复仍可能需要旧块」的显式保护**。

## 关键取舍

**源码事实：** `src/vsr/free_set.zig`（1381 行）Reservation 生命周期注释在 17-43 行；`reservation_state: enum { reserving, forfeiting }`（92-95 行）；`shard_bits = 4096` 且注释给出 10TiB 盘→5120B 索引的算例（100-113 行）；`reserve` 在 347 行、`forfeit` 在 386 行（`reservation_session +%= 1`）、`acquire` 在 411 行；`release` 在 516 行，注释 "it will not be overwritten during the current checkpoint"。

**架构推论：** 「reserve 先定顺序、acquire 才并发」把分布式确定性问题前置到单节点的分配协议里。

**架构推论：** 「session 号自增」让旧 reservation 即使被误用也会 assert 失败，而不是静默分配错块。

**架构推论：** 「释放延迟一个 checkpoint」用空间放大换崩溃安全，与 PG 的 VACUUM 延迟回收同理。

**架构推论：** 「shard bitset 索引」让 10TiB 盘的空闲空间索引只有几 KB，适合常驻内存。

而有一处主核明显更强：**`engine/db/` 有 `VACUUM FULL` 与 `pg_stat_user_tables.n_dead_tup` 可查询死元组数量并主动回收**；TigerBeetle 的释放完全由 checkpoint durability 驱动，没有「当前有多少块可回收」的运维查询入口——空间放大要靠理解 checkpoint 周期推断。

对 agent 工程最直接的价值有五条。其一，**「先预定再并发执行」**：多 agent 抢资源时先确定顺序再并行。其二，**「会话号防陈旧句柄」**：跨轮次任务要用 epoch 标识旧请求。其三，**「延迟回收保崩溃安全」**：agent 的中间产物要等检查点确认后再删。其四，**「分层 bitset 索引」**：海量小对象的空闲管理用分层索引压内存。其五，**「阶段不可逆枚举」**：reserving/forfeiting 用状态机防止交错调用。
## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/vsr/free_set.zig` | `FreeSet` | 空闲块状态机（1381 行文件） |
| `src/vsr/free_set.zig` | `Reservation` | 三阶段预留凭据（base/count/session） |
| `src/vsr/free_set.zig` | `reserve` / `forfeit` / `acquire` | 确定性分配生命周期 |
| `src/vsr/free_set.zig` | `release` / `shard_bits` | 延迟回收与 4096 位 shard |

## 参考

- [TigerBeetle 源码仓库](https://github.com/tigerbeetle/tigerbeetle)
- [PostgreSQL VACUUM 与死元组](https://www.postgresql.org/docs/current/routine-vacuuming.html)
- [EWAH 位图压缩（FreeSet 使用）](https://en.wikipedia.org/wiki/Extended_Word_Aligned_Hybrid)

## 与主核 / AI 的关系

**与 PostgreSQL 的对照：** 主核 `engine/db/` 用 MVCC 死元组 + VACUUM 回收空间，可通过 `n_dead_tup` 查询；TigerBeetle 的 `FreeSet` 用 checkpoint durability 驱动的两阶段释放（`blocks_released_prior_checkpoint_durability` → `blocks_released` → `free()`），没有可查询的「可回收块数」。两者都用「延迟回收」换崩溃安全，但一个靠 vacuum 进程，一个靠复制检查点。

**对 agent 工程的启示：** 其一，多 agent 抢资源先预定顺序再并行；其二，会话号防陈旧句柄；其三，中间产物等检查点确认后再删；其四，海量对象用分层 bitset 压内存；其五，阶段不可逆枚举防止交错调用。
