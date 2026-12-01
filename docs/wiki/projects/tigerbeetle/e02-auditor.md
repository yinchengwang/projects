---
project: tigerbeetle
feature: auditor
title: AccountingAuditor 状态机对账与到期
page_type: feature
schema_version: 1
refs:
  - path: src/state_machine/auditor.zig
    symbols: [AccountingAuditor, PendingTransfer, PendingExpiry, expire_pending_transfers]
  - path: src/state_machine.zig
    symbols: [StateMachineType, execute_create, post_or_void_pending_transfer, execute_pulse]
---
## 一句话职责

`AccountingAuditor` 从请求与回复重建期望账本状态，校验每条转账回复，并按集群时间推进 pending transfer 的到期——它是状态机的「影子实现」与正确性判据。

## 机制是什么

文件头注释定义职责（1-4 行）：「The Auditor constructs the expected state of its corresponding StateMachine from requests and replies. It validates replies against its local state. The Auditor expects replies in ascending commit order.」注意它不在生产路径上——`src/state_machine/auditor.zig` 属于测试/workload 基础设施，用独立的简化状态来交叉验证真实 `StateMachineType`。

核心数据：`PendingTransfer = { amount, debit_account_index, credit_account_index, query_intersection_index }`（43-48 行）；`PendingExpiry = { transfer_id, transfer_timestamp, expires_at }`（50-54 行）；`PendingExpiryQueue = PriorityQueue(PendingExpiry, ...)` 的 `compare` 先按 `expires_at` 升序、相同则按 `transfer_timestamp` 升序，并 assert 两者不全等——**到期事件有确定的全序**。

`AccountingAuditor`（68 行）持有 `accounts_state`（每个账户的 created / dr/cr transfer count / 首末 transfer 时间戳）、`pending_transfers`（id → PendingTransfer）、`pending_expiries`（优先队列）、`in_flight`（AutoHashMap，键是 `client_index + client_request`）、`query_intersections`、`changes_tracker`。`AccountState.update()` 按 dr/cr 累加计数并维护时间戳最小/最大值——这是「期望账本」的骨架。

`Options` 注释里有两个关键约束：`pulse_expiries_max`（每次 pulse 最多到期多少笔）与 `in_flight_max`，后者注释说「all stalled requests are still in-flight, even if their reply has actually arrived at the ReplySequence」——**审计器只认 `on_reply` 才算完成，与传输层解耦**。

## 怎么实现的

**期望结果集合而非单一结果。** `expect_create_accounts` / `expect_create_transfers` 返回 `CreateAccountStatusSet` / `CreateTransferStatusSet`（`std.enums.EnumSet`），把每个 in-flight 请求的**所有可能结果**记录下来，回复到达时只需判断实际结果是否在集合内——这是「模糊期望 vs 精确回复」的验证策略，适应并发乱序。

**到期处理 `expire_pending_transfers(timestamp)`。** assert 时间戳严格递增，然后从 `pending_expiries.peek()` 循环取出已到期的（`if (timestamp < expiration.expires_at) break`）。对每个到期：若 `pending_transfers.get(transfer_id)` 为空说明已 posted/voided，跳过；否则从 map 移除，并对称扣减借贷双方的 pending 余额（`dr.debits_pending -= amount`、`cr.credits_pending -= amount`），随后 assert 四个账户约束（debits/credits 不超额）均成立。最后受 `pulse_expiries_max` 限制，一轮最多到期一批，并通过 `changes_tracker.update(.{ .expiry = ... })` 记录变更事件。

**与生产状态机的对接。** `src/state_machine.zig` 的 `StateMachineType(Storage)` 在 `commit(client, op, timestamp, operation, body, output)` 里 switch operation：`.pulse => execute_pulse(timestamp)`，`.create_transfers` 等走 `execute_multi_batch`，查询类走 `execute_query_multi_batch`。`execute_create` 负责实际写入账户/转账树，`post_or_void_pending_transfer`（4036 行）处理两阶段转账的确认/撤销，`execute_pulse` 由集群时钟触发到期扫描（`ExpirePendingTransfersScanBuilderType` / `ExpirePendingTransfersWorkerType` 在文件末尾）。**审计器用同样的时间戳语义复算一遍，再与真实回复比对**。

**时间戳即主键。** 审计器里 `account_timestamp = timestamp - accounts.len + i + 1`——这与 `clock.zig` 的 `prepare_timestamp + object_index` 规则一致，说明 LSM 合成主键从时钟到状态机再到审计器贯穿始终。

## 关键取舍

**源码事实：** `src/state_machine/auditor.zig`（1009 行）模块注释 "constructs the expected state... validates replies against its local state"；`PendingTransfer` 在 43 行、`PendingExpiry` 在 50 行，`compare` 按 expires_at 再按 transfer_timestamp；`expire_pending_transfers` 在 459 行，含 `dr.debits_pending -= pending_transfer.amount` 与四个 assert；`in_flight_max` 注释 "all stalled requests are still in-flight"；`src/state_machine.zig` 的 `commit` 在 2538 行、`post_or_void_pending_transfer` 在 4036 行、`execute_pulse` 在 4506 行。

**架构推论：** 「审计器是影子状态机」用独立实现交叉验证，避免同一 bug 在两处同时出现。

**架构推论：** 「结果用 EnumSet 而非单值」承认并发下多个结果都可能合法，把验证退化成成员检查。

**架构推论：** 「到期按 (expires_at, timestamp) 全序」让不同副本的到期处理可复现。

**架构推论：** 「每 pulse 限额到期」把时间驱动的工作变成有界的增量任务，避免单拍卡死。

而有一处主核明显更强：**`engine/db/` 有真正的 SQL 事务与 `EXPLAIN ANALYZE` / `pg_stat_activity` 可查执行状态**；TigerBeetle 的审计器是测试期工具，生产状态机没有在线一致性校验视图——正确性靠 fuzz/workload 与审计器离线比对，而非运行时可查询约束。

对 agent 工程最直接的价值有五条。其一，**「影子实现交叉验证」**：agent 的关键输出用独立路径复算校验。其二，**「期望结果用集合」**：并发 agent 的多解结果用成员检查而非精确匹配。其三，**「到期事件全序」**：定时任务用 (时间, seq) 做稳定排序。其四，**「单拍有界」**：agent 的定时清理每轮限量，防长尾阻塞。其五，**「时间戳贯通全栈」**：从时钟到存储到校验用同一个序号语义。
## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/state_machine/auditor.zig` | `AccountingAuditor` | 影子账本状态机（1009 行文件） |
| `src/state_machine/auditor.zig` | `PendingTransfer` / `PendingExpiry` | 待处理转账与到期事件 |
| `src/state_machine/auditor.zig` | `expire_pending_transfers` | 有界到期与余额对称扣减 |
| `src/state_machine.zig` | `StateMachineType` / `execute_create` / `post_or_void_pending_transfer` / `execute_pulse` | 生产状态机对应路径 |

## 参考

- [TigerBeetle 源码仓库](https://github.com/tigerbeetle/tigerbeetle)
- [TigerBeetle 两阶段转账文档](https://tigerbeetle.com/docs/internals/two-phase-transfers)
- [PostgreSQL 事务隔离文档](https://www.postgresql.org/docs/current/transaction-iso.html)

## 与主核 / AI 的关系

**与 PostgreSQL 的对照：** 主核 `engine/db/` 用 MVCC + `SERIALIZABLE` / `pg_locks` 保证事务一致性，约束可在运行时查询；TigerBeetle 的 `AccountingAuditor` 是测试期影子状态机，用 `EnumSet` 记录可能结果并离线比对回复，生产路径靠 VSR 共识 + 确定性状态机保证一致。PG 用 `xmin/xmax` 判可见性，TigerBeetle 用集群时间戳作为对象主键与到期依据。

**对 agent 工程的启示：** 其一，关键输出用独立影子路径复算校验；其二，并发多解用集合成员检查；其三，定时任务用 (时间, seq) 全序；其四，单轮清理限量防长尾阻塞；其五，时间戳语义从感知到存储到校验保持一致。
