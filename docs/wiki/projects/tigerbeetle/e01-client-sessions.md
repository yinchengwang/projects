---
project: tigerbeetle
feature: client-sessions
title: ClientSessions 显式会话与确定性淘汰
page_type: feature
schema_version: 1
refs:
  - path: src/vsr/client_sessions.zig
    symbols: [ClientSessions, ReplySlot, Entry, evictee, encode, decode]
---
## 一句话职责

`ClientSessions` 为每个活跃客户端维护「显式会话号 + 最新已提交回复头」，并用确定性淘汰保证所有副本的客户端表逐字节一致。

## 机制是什么

文件头注释给出设计动机（16-31 行）：「We found two bugs in the VRR paper relating to the client table」——①正确性 bug：连续客户端崩溃可能导致 request number 碰撞，使不同请求拿到错误回复；②活性 bug：若对 request 和 prepare 消息都用客户端最新 request number 更新 client table，则请求在 view change 中被重排后可能把客户端锁在集群外。因此 TigerBeetle 采取不同做法：「register client sessions explicitly through the state machine to ensure that session numbers always increase」与「make a more careful distinction between uncommitted and committed request numbers」。

`Entry` 结构只有两个字段：`session: u64`（由 register 请求提交到集群的会话号）与 `header: vsr.Header.Reply`（客户端最新 committed 请求的回复头）。注释还点明：`ClientSessions` 序列化到 on-disk trailer，**回复正文另见 `ClientReplies`**——**头与正文分离存储**。

`ReplySlot = struct { index: usize }` 是回复槽位的句柄。`entries: []Entry` 预分配 `constants.clients_max` 个，`entries_by_client: AutoHashMap(u128, usize)` 做 client → index 映射，`entries_present: BitSetType(clients_max)` 标记占用。

## 怎么实现的

**磁盘编码。** `encode_size` 是 comptime 计算的：先写所有 `vsr.Header.Reply`（利用 buffer 对齐避免 padding），再写所有 `u64` session，最后断言 `size_max <= block_size - @sizeOf(vsr.Header)`——**整个 ClientSessions 必须装进一个 block**。`encode` / `decode` 用 `stdx.copy_disjoint` 拷贝；`decode` 里若 `session == 0` 则断言 header 全零，否则校验 `header.valid_checksum()`、`header.command == .reply`、`header.commit >= session`，再填入 map/bitset。

**put 的不变量。** `put(session, header)` 若 client 已存在：assert `existing.session == session`、`existing.header.cluster == header.cluster`、`existing.header.commit < header.commit`——**同一会话内 commit 必须严格递增**（防重放）。若是新 client：取 `entries_present.first_unset()` 分配槽位。两种路径都返回 `ReplySlot`。

**确定性淘汰 `evictee()`。** 注释很关键：「For correctness, it's critical that all replicas evict deterministically. We cannot depend on HashMap.capacity() since ensureTotalCapacity() may change across versions of the Zig std lib. We therefore rely on constants.clients_max, which must be the same across all replicas.」并且不依赖 `HashMap.valueIterator()` 的顺序，而是遍历 entries 数组，选 `commit` 最小的 entry（`if (entry.header.commit < evictee_reply.commit) evictee_ = &entry.header`），最后断言 `iterated == clients_max`。**每条 entry 的 commit 必须互不相同**——这由 `put` 的严格递增 + 全局 op 序号保证。

**get / remove / iterator。** `get(client)` 返回 Entry 并 assert session/command/client；`get_slot_for_client` 返回 ReplySlot；`get_slot_for_header` 还校验 checksum 相等才返回槽位（用于修复匹配）。`remove()` 从 map 删除、清 bitset、把 entry 清零——**清零保证磁盘编码时不会残留旧会话**。`Iterator` 用数组下标顺序遍历，只在 `entry.session != 0` 时返回，注释强调 bitset 与 entry 内容一致。

## 关键取舍

**源码事实：** `src/vsr/client_sessions.zig`（338 行）开头注释列出 VRR 论文的两个 bug；`Entry` 只有 session + reply header；`encode_size` 断言装进单 block（94-95 行）；`put()` 断言 `existing.header.commit < header.commit`（248 行）；`evictee()` 在 275 行，注释 "all replicas evict deterministically... cannot depend on HashMap.capacity()"；`get_slot_for_header()` 校验 checksum；`remove()` 把 entry 清零。

**架构推论：** 「显式会话 + 状态机注册」把客户端身份放进复制日志，避免论文中的碰撞/锁死问题。

**架构推论：** 「回复头与正文分离」让会话表能装进单块、修复时按 checksum 精确匹配正文。

**架构推论：** 「淘汰不依赖 HashMap 实现细节」是跨版本、跨副本确定性的硬要求。

**架构推论：** 「commit 严格递增 + 互不相同」既是防重放，也是确定性 LRU 的前提。

而有一处主核明显更强：**`engine/db/` 的 `pg_stat_activity` / `pg_locks` 可查询会话状态与锁等待**；TigerBeetle 的客户端表只在源码结构体与磁盘 trailer 里，缺少 SQL 级「当前会话、最近 commit、是否被淘汰」的可观测视图。

对 agent 工程最直接的价值有五条。其一，**「会话号由服务端分配且单调递增」**：agent 多轮对话要防请求号碰撞。其二，**「提交态与未提交态分离」**：agent 的未确认结果不能当已提交。其三，**「淘汰逻辑不依赖运行时实现细节」**：agent 的 LRU 要用稳定字段而非 hash 顺序。其四，**「头正文分离 + checksum 匹配」**：agent 缓存元数据与载荷可分开修复。其五，**「零值即空闲」**：持久化时清零保证无残留。
## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/vsr/client_sessions.zig` | `ClientSessions` | 客户端会话表（338 行文件） |
| `src/vsr/client_sessions.zig` | `ReplySlot` | 回复槽位句柄 |
| `src/vsr/client_sessions.zig` | `Entry` | 会话号 + 已提交回复头 |
| `src/vsr/client_sessions.zig` | `evictee` / `encode` / `decode` | 确定性淘汰与磁盘编解码 |

## 参考

- [TigerBeetle 源码仓库](https://github.com/tigerbeetle/tigerbeetle)
- [PostgreSQL 会话监控：pg_stat_activity](https://www.postgresql.org/docs/current/monitoring-stats.html)
- [Viewstamped Replication Revisited（客户端表讨论）](https://pmg.csail.mit.edu/papers/vsr-revisited.pdf)

## 与主核 / AI 的关系

**与 PostgreSQL 的对照：** PG 用 `pg_stat_activity` 暴露会话状态、用 `pg_locks` 暴露锁等待，会话由后端进程管理；TigerBeetle 的 `ClientSessions` 是**复制状态的一部分**，通过状态机显式注册会话、跨副本确定性淘汰，并序列化到磁盘 trailer。PG 的 `COPY` 协议处理批量请求，TigerBeetle 则把 client request 编进 prepare 由复制协议保证顺序。

**对 agent 工程的启示：** 其一，会话号服务端分配且单调递增，防碰撞；其二，提交态与未提交态分离；其三，淘汰不依赖 hash 顺序等实现细节；其四，元数据与载荷分离并按 checksum 匹配修复；其五，零值即空闲，持久化清零防残留。
