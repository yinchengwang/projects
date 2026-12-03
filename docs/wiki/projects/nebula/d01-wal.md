---
project: nebula
feature: wal
title: 分片级文件 WAL 与日志回放
page_type: feature
schema_version: 1
refs:
  - path: src/kvstore/wal/FileBasedWal.cpp
    symbols: [FileBasedWal, getWal, appendLog, appendLogs, rollbackToLog, cleanWAL]
  - path: src/kvstore/wal/Wal.h
    symbols: [Wal, firstLogId, lastLogId, lastLogTerm, getLogTerm, appendLog]
---

## 一句话职责

为每个 Raft 分区维护一组滚动的 `.wal` 文件，提供日志追加、读取、回滚与过期清理，作为复制到状态机应用之间的持久缓冲。

## 机制是什么

**NebulaGraph 的 WAL 是 Raft 日志的物理载体**。`src/kvstore/wal/Wal.h` 定义抽象基类 `Wal`，接口包括 `firstLogId()`、`lastLogId()`、`lastLogTerm()`、`getLogTerm(LogID)`、`appendLog`、`appendLogs`、`rollbackToLog`、`linkCurrentWAL`、`reset`、`cleanWAL`。**这组接口把「日志」抽象成按 LogID 索引的持久化序列**，Raft 层只依赖接口，不关心底层是文件还是内存。

**`FileBasedWal` 是生产实现**。`src/kvstore/wal/FileBasedWal.cpp` 开头定义四个关键 flag：`wal_ttl` 默认 14400 秒（4 小时）、`wal_file_size` 默认 16MB、`wal_buffer_size` 默认 8MB、`wal_sync` 默认 false（不每次写都 fsync）。`FileBasedWal::getWal` 是静态工厂，接收目录、`FileBasedWalInfo`（含 spaceId、partId、idStr）、`FileBasedWalPolicy`、`preProcessor` 回调与 `DiskManager`；构造函数确保目录存在，创建 `AtomicLogBuffer` 作为写入缓冲，扫描所有 `.wal` 文件建立内存索引，并打开最后一个文件追加。

**文件名编码日志区间**。构造函数调用 `scanAllWalFiles()`，按「`<first id in the file>.wal`」约定解析文件名：用 `folly::split('.', fn, parts)` 拆出起始 LogID，跳过格式不符的文件。扫描后 `firstLogId_` 取最小文件的 `firstId()`，`lastLogId_` / `lastLogTerm_` 取最大文件的信息；`currFd_` 用 `O_WRONLY | O_APPEND` 打开最新文件。**「文件名即索引」让启动恢复只需列目录，不需要额外清单文件**。

**缓冲与持久化分层**。`logBuffer_` 是 `AtomicLogBuffer`，`wal_buffer_size` 控制内存缓冲大小；`appendLog` / `appendLogs` 先写缓冲，再由策略决定何时刷盘与是否 fsync。`wal_sync=false` 是默认权衡——**用少量崩溃丢失窗口换吞吐**，因为 Raft 的多副本复制已提供 durability，单个 Follower 的 WAL 丢失可由 Leader 重发补齐。`preProcessor` 回调在写盘前让 Raft 层给日志加上 term 等元信息。

**回滚与清理是运维接口**。`rollbackToLog(id)` 把日志截断到指定 ID，用于 Raft 冲突处理；`cleanWAL()` 按 `wal_ttl` 删除过期文件，`linkCurrentWAL()` 在快照场景下引用当前 WAL 文件；`reset()` 清空整个 WAL。`FileBasedWal::iterator` 提供顺序读取，`getLogTerm(id)` 让 Raft 查询任意日志的任期。**「追加 + 截断 + 过期删除」构成完整的日志生命周期**。

## 怎么实现的

**初始化流程**：`getWal(dir, info, policy, preProcessor, diskMan)` → 构造函数 → `FileUtils::fileType(dir)` 检查目录存在，不存在则 `makeDir` → `AtomicLogBuffer::instance(policy_.bufferSize)` → `scanAllWalFiles()` → 从首尾文件推导 `firstLogId_` / `lastLogId_` / `lastLogTerm_` → `open(info->path(), O_WRONLY | O_APPEND)` 打开当前文件。任一步失败用 `LOG(FATAL)` 终止进程——**WAL 初始化失败不能静默降级**。

**追加流程**：`appendLog` 在 `preProcessor_` 中让调用方编码 term 等元数据，写入 `AtomicLogBuffer`，当缓冲达到阈值或 `wal_sync` 为真时调用 `prepareNewFile` / 刷盘。文件达到 `wal_file_size` 时滚动新文件，新文件名以第一条日志的 LogID 开头。`appendLogs` 批量追加一组日志，减少系统调用次数。

**读取流程**：`WalFileIterator` 按文件顺序读取，`FileBasedWal::iterator` 对上层提供统一的日志遍历。`getLogTerm(id)` 从内存索引定位文件与偏移；若日志已被 `cleanWAL` 删除，Raft 层需要触发快照而非回放。

**与 Raft 的协作**：`RaftPart` 通过 `wal` 指针追加日志，Leader 用 WAL 缓冲未提交的日志并复制到 Follower；Follower 收到 `AppendLogRequest` 后先写本地 WAL 再回 ACK。日志提交后由 `Part::commitLogs` 应用到 KV 状态机。**WAL 是「复制的一致性载体」，KV 是「查询的状态载体」**。

## 关键取舍

**源码事实：** `src/kvstore/wal/FileBasedWal.cpp` 定义 `wal_ttl=14400`、`wal_file_size=16MB`、`wal_buffer_size=8MB`、`wal_sync=false`；`getWal` 是静态工厂；构造函数 `scanAllWalFiles()` 按 `<first id>.wal` 解析文件名；`src/kvstore/wal/Wal.h` 定义 `firstLogId`、`lastLogId`、`lastLogTerm`、`getLogTerm`、`appendLog`、`rollbackToLog`、`cleanWAL` 等纯虚接口。

**架构推论：** 「文件名编码起始 LogID」让恢复过程只需列目录与解析文件名，避免维护独立元数据文件——**用命名约定替代目录服务**。

**架构推论：** 「8MB 内存缓冲 + 默认不 fsync」把 WAL 写入延迟降到最低，安全性交给 Raft 复制；这是**持久化与吞吐的显式权衡**。

**架构推论：** 「4 小时 TTL + 快照」说明日志不是永久存储，过期日志必须配合快照才能安全删除——**日志保留期是恢复能力的上界**。

**架构推论：** 「回滚到 LogID」是 Raft 冲突解决的物理基础；没有截断能力，Follower 无法与Leader 对齐。

**而有一处主核明显更强：** 主核 `engine/db/` 的 WAL 与事务提交绑定，组提交保证一批记录的原子可见，且崩溃恢复与 MVCC 快照在同一进程内闭环；NebulaGraph 的 WAL 是 Raft 日志，顺序与 term 由共识协议决定，应用状态机还要等 `commitLogs`。对 agent 工程而言，**「日志是审计证据还是恢复手段」要先想清楚，两者的保留期与刷盘策略不同**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/kvstore/wal/FileBasedWal.cpp` | `FileBasedWal` / `getWal` | 文件 WAL 实现与工厂 |
| `src/kvstore/wal/FileBasedWal.cpp` | `appendLog` / `appendLogs` | 日志追加与滚动 |
| `src/kvstore/wal/FileBasedWal.cpp` | `rollbackToLog` / `cleanWAL` | 冲突截断与过期清理 |
| `src/kvstore/wal/Wal.h` | `Wal` / `firstLogId` / `getLogTerm` | WAL 抽象接口 |

## 参考

- [NebulaGraph 官方仓库](https://github.com/vesoft-inc/nebula)
- [Raft 论文](https://raft.github.io/raft.pdf)
- [NebulaGraph 存储设计博客](https://nebula-graph.io/posts/nebula-graph-storage-design/)

## 与主核 / AI 的关系

主核 `engine/db/` 的 WAL 服务事务恢复，NebulaGraph 的 `FileBasedWal` 服务 Raft 复制——同一个「日志」，目标不同。

**第一，日志用途决定刷盘策略。** `wal_sync=false` 是因为副本提供 durability；agent 的审计日志若作为合规证据就不能这么设置——**先明确日志的任务，再定持久化级别**。

**第二，命名约定可以替代元数据。** `<first id>.wal` 让启动扫描简单可靠；agent 落盘的事件文件也应用文件名编码时间或序号，减少读文件才能知道内容的开销。

**第三，保留期与快照必须配对。** `wal_ttl` 与清理流程提醒我们：只有日志没有快照，保留期一过就无法恢复；agent 的长期记忆也需要「全量快照 + 增量日志」双层结构。

**第四，回滚能力不可或缺。** `rollbackToLog` 让 Raft 能处理冲突；agent 的多步工作流也需要按步骤回滚，而不是只能整体重来。

**第五，主核的原子提交更内建。** 主核 WAL 组提交与事务边界一致，NebulaGraph 的日志提交要经 Raft 共识再应用到 KV；agent 跨工具的事务若没有统一提交点，也要显式定义「何时算提交」。
