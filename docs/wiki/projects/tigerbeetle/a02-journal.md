---
project: tigerbeetle
feature: journal
title: 双环 WAL 日志与恢复
page_type: feature
schema_version: 1
refs:
  - path: src/vsr/journal.zig
    symbols: [Journal, JournalType, Slot, SlotRange, recover, write_prepare_header, Writing]
---
## 一句话职责

`Journal` 用磁盘上两段连续的环形缓冲区（header 环 + prepare 环）实现 WAL，负责 prepare 的冗余落盘与崩溃后的自我修复。

## 机制是什么

源码开头注释直接给出设计：`The WAL consists of two contiguous circular buffers on disk: vsr.Zone.wal_headers / vsr.Zone.wal_prepares`。两个环的分工是：

- **header 环**： `(redundant) prepare message headers`，每个槽位是 `constants.sector_size / @sizeOf(Header)` 个 header 对齐存放；
- **prepare 环**：完整 prepare 消息，每个槽位 padded 到 `constants.message_size_max`。

`JournalType(Replica, Storage)` 是编译期工厂（`src/vsr/journal.zig:137`），内部 `const Journal = @This();`。一个巧妙的冗余设计是：**在 header 环里，被预留槽位的 `op` 字段被设成对应槽位下标**（注释：`In each ring, the op for reserved headers is set to the corresponding slot index. This helps WAL recovery detect misdirected reads/writes.`）——**用 slot index 当哨兵来发现错位读写**。

`Slot` 是「一个跨两个环 + 内存数组 + dirty/faulty 位集的统一下标」，头文件注释列出它同时索引 `journal.headers`、`journal.headers_redundant`、`journal.dirty`、`journal.faulty`。关系很简单：`A header's slot is header.op % constants.journal_slot_count`。

## 怎么实现的

**环形区间 `SlotRange`。** 用 `head` / `tail` 表示闭区间，`contains()` 处理三种情况：`head < tail` 直接夹逼；`head > tail` 表示回绕（`slot <= tail or head <= slot`）；`head == tail` 时 `assert` 失败，注释明确 `Caller must handle this case separately`——**把空区间的责任推给调用者，避免歧义**。

**写路径。** `write_prepare_header(write: *Journal.Write)` 写冗余 header，`write_prepare_on_write_header` 在 header 写完后写 prepare。`lock_sectors()` 在写入前锁住扇区范围，防止并发写互相踩踏。`Writing` 枚举查询某个 header 是否正在写，注释对应 `journal.dirty`。

**恢复路径。** `recover(journal, callback)` 是总入口，依次调用 `recover_headers()`、`recover_prepares()`、`recover_prepare()`、`recover_slots()`、`recover_slot(slot, case)`、`recover_fix()`、`recover_done()`。恢复的核心是**逐槽判定**：对每个 slot 的多个冗余 header 版本，根据 checksum、op、dirty 标记挑出可信版本，必要时 `recover_fix()` 重写修复。`set_header_as_dirty()` 给可疑 header 打标，`remove_entries_from(op_min)` / `remove_entry(slot)` 在 checkpoint 后清理过期槽位。

**I/O 预算隔离。** 顶层有一组精细的 comptime 断言与常量：`reads_repair_count_max = journal_iops_read_max - reads_commit_count_max`，`reads_commit_count_max = 2`。注释解释：「We need at most two reads on commit path: one for commit_journal, and one for primary_repair_pipeline_read」，而限制修复读取数是为了「an asymmetrically partitioned replica cannot starve the cluster with get_prepare messages」——**修复流量被限额，不能饿死提交路径**。

**槽位数量的正确性约束。** comptime 断言包括 `slot_count % 2 == 0`、`slot_count % headers_per_sector == 0`、`slot_count > pipeline_prepare_queue_max`（后者注释：pipeline 长度是 view change 期间可重排 op 的上界）。还有一条关于「不要同时写所有冗余 header」的断言——注释说若同时写，崩溃可能造成连续 torn write 使整个 journal 失效；模拟器因只有两个扇区被排除在该断言外，改由模拟器运行时防止相关 torn write。
## 关键取舍

**源码事实：** `src/vsr/journal.zig`（2585 行）的模块注释原话 "The WAL consists of two contiguous circular buffers on disk"；`Ring.offset()` 里 header 环按 `sector_floor(slot.index * @sizeOf(Header))` 对齐、prepare 环按 `message_size_max * slot.index` 对齐；`SlotRange.contains()` 对 `head == tail` 直接 `unreachable`；`reads_commit_count_max: u6 = 2` 且 `reads_repair_count_max = journal_iops_read_max - reads_commit_count_max`；`recover()` 在 941 行，`recover_fix()` 在 1609 行，`write_prepare_header()` 在 1856 行。

**架构推论：** 「header 与 prepare 分环」让恢复可以先扫小块 header 再按需读大块 prepare，减少恢复期 I/O。

**架构推论：** 「reserved header 的 op 写 slot index」是廉价的错位写检测，用字段复用换诊断能力。

**架构推论：** 「修复 I/O 与提交 I/O 预算隔离」把「坏节点拖垮集群」的攻击面缩到常量级。

**架构推论：** 「槽位数必须大于 pipeline 深度」把 view change 重排上界编译期固化，而不是运行时碰运气。

而有一处主核明显更强：**`engine/db/` 的 WAL 有 `EXPLAIN ANALYZE` 与 `pg_stat_activity.wait_event_type` 这类可查询的执行/等待视图**；TigerBeetle 的 journal 修复过程只能从 `recover_fix()` 的日志与 trace 反推，缺少「当前 WAL 槽位健康度」的系统视图——诊断要靠读日志前缀与源码常量。

对 agent 工程最直接的价值有五条。其一，**「双环分层」**：agent 的日志元数据与载荷分开存，恢复先扫元数据。其二，**「哨兵值检测错位」**：写数据时附加自描述校验字段。其三，**「修复流量限额」**：agent 的自愈任务不能抢占主流程预算。其四，**「回绕区间显式建模」**：环形缓冲的边界条件单独抽象成类型。其五，**「编译期容量断言」**：把「恢复槽位够用」这类不变量在启动前证明。
## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/vsr/journal.zig` | `Journal` / `JournalType` | WAL 主体与编译期工厂（2585 行） |
| `src/vsr/journal.zig` | `Slot` / `SlotRange` | 环形槽位与回绕区间 |
| `src/vsr/journal.zig` | `recover` / `write_prepare_header` / `Writing` | 恢复入口、冗余写、写状态 |

## 参考

- [TigerBeetle 源码仓库](https://github.com/tigerbeetle/tigerbeetle)
- [TigerBeetle 内部文档：WAL](https://tigerbeetle.com/docs/internals/wal)
- [PostgreSQL WAL 文档](https://www.postgresql.org/docs/current/wal-internals.html)

## 与主核 / AI 的关系

**与 PostgreSQL 的对照：** PG 的 WAL 是单节点的重做日志，检查点与 `wal_level` / `synchronous_commit` 控制 durability；TigerBeetle 的 WAL 双环**直接服务于复制协议**——`on_prepare` 必须先写 journal 才回 `prepare_ok`，恢复时 `recover_fix()` 修的是「副本间要保持一致的那份日志」。PG 有 `pg_stat_activity.wait_event_type = 'WAL'` 可查等待，TigerBeetle 只能从 journal 模块日志推断。

**对 agent 工程的启示：** 其一，元数据与载荷分环让恢复成本可控；其二，预留槽写 slot index 是自描述数据的廉价范例；其三，`reads_repair_count_max` 的预算隔离思想可直接用到 agent 自愈任务限流；其四，`SlotRange` 把回绕边界收敛到一个类型，避免每个调用点重复判断；其五，把「槽位数 > pipeline 深度」写成编译期断言，agent 的队列容量也应显式证明而非经验值。
