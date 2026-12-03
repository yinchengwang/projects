---
project: neo4j
feature: wal-checkpoint
title: WAL 日志写入与 checkpoint 触发
page_type: feature
schema_version: 1
refs:
  - path: community/wal/src/main/java/org/neo4j/wal/entry/LogEntry.java
    symbols: [LogEntry]
  - path: community/wal/src/main/java/org/neo4j/wal/LogFile.java
    symbols: [LogFile, getTransactionLogWriter, LogPosition, LogWriter]
  - path: community/kernel/src/main/java/org/neo4j/wal/checkpoint/CheckPointer.java
    symbols: [CheckPointer, checkPointIfNeeded, forceCheckPoint, TriggerInfo]
---
## 一句话职责

把事务的物理变更集追加到 WAL 日志并在满足阈值时写 checkpoint，标记哪些日志可以安全截断，从而把「崩溃后重放到哪个位置」持久化下来。

## 机制是什么

WAL（Write-Ahead Log）是 Neo4j 崩溃恢复的基础：事务的变更先写日志再改数据页。`LogFile` 接口的 Javadoc 说它 `Sees a log file as bytes, including taking care of rotation of the file into optimal chunks`。核心方法 `getTransactionLogWriter()` 返回 `LogWriter`——事务提交时把 representation 追加进日志。`getReader(LogPosition position)` 从指定位置打开读通道，注释强调它能 `read log entries from that position and onwards, through physical log versions`——**读日志可以跨物理日志文件版本**。`getRawReader` 是不做预加载优化的原始读者。

`LogEntry` 是日志条目的抽象，`extends Mask.Maskable`，只有两个方法：`byte getType()` 与 `String timestamp(long timeWritten)`。它定义了一个特殊单例 `SKIP`，其 `getType()` 与 `timestamp()` 都抛 `UnsupportedOperationException`，`toString(Mask)` 返回 `"SKIP"`。**SKIP 是一个「占位但不真正写入」的哨兵条目**——用于日志中需要占位但不需要类型的场景。`Mask.Maskable` 让日志条目在展示时可以遮蔽敏感信息。

`CheckPointer` 接口的 Javadoc 明确它 `represent a check pointer which is responsible to write check points in the transaction log`。方法族体现了不同触发语义：`checkPointIfNeeded(TriggerInfo)` 检查阈值满足才写，且注释 `does NOT handle concurrency since there should be only one check point thread running`；`tryCheckPoint` 若已有 checkpoint 进行就等待；`tryCheckPointNoWait` 不等待直接返回 -1；`forceCheckPoint(TriggerInfo)` 强制写。`forceCheckPoint` 还有一个重载接受 `(TransactionId, long appendIndex, long consensusIndex, LogPosition, TriggerInfo)`，注释说 `It is used by clustering to force checkpoint on logs after store copy`——**因果集群复制后需要强制对齐 checkpoint**。

每个方法返回 `long`——「used for the check pointing 的 append index」或 -1 表示未执行。`latestCheckPointInfo()` 返回最近一次 checkpoint 信息，无 checkpoint 时返回 unknown 值。`shutdown()` 关闭 checkpointer，之后的请求返回 -1。`compact()` 默认返回 0，用于日志压缩。

## 怎么实现的

事务提交路径：TxState 经 visitor 转成物理 changeset → `LogFile.getTransactionLogWriter()` 得到 writer → writer 把事务表示写成 `LogEntry` 序列追加到日志 → 写数据页。日志按物理文件版本滚动，`LogRotation` 负责切换。

checkpoint 路径：独立的 checkpoint 线程周期性调用 `checkPointIfNeeded(TriggerInfo)`。TriggerInfo 描述触发原因（时间阈值、日志大小阈值、外部请求）。方法检查条件：不满足直接返回 -1；满足则把当前数据库状态刷盘，在日志中写一条 checkpoint 记录，返回该 checkpoint 的 append index。**append index 是「崩溃恢复时重放起点」的持久化标记**——恢复时从最近 checkpoint 的 position 开始重放，之前的日志可以被裁剪。

`forceCheckPoint` 用于关库与集群场景：强制刷盘并写 checkpoint，可选 `skipLogPruning` 控制是否触发日志裁剪。重载版本带 `consensusIndex`，因为集群环境下 checkpoint 必须与 Raft 日志的共识索引对齐，避免 copy store 后日志与数据不一致。

`LogEntry.SKIP` 的 `toString("SKIP")` 与 `Mask.Maskable` 让诊断工具遍历日志时能对某些条目「跳过展示但不跳过位置」，保持日志偏移的准确性。`LogEntry.getType()` 的字节类型让 reader 能分发到不同的反序列化逻辑。

## 关键取舍

**源码事实：** `LogFile.getTransactionLogWriter()` 返回 `LogWriter`，`getReader(LogPosition)` 跨物理日志版本读取。`LogEntry extends Mask.Maskable`，`SKIP` 单例的 `getType()` / `timestamp()` 抛 `UnsupportedOperationException`，`toString` 返回 `"SKIP"`。`CheckPointer` 有 `checkPointIfNeeded`、`tryCheckPoint`、`tryCheckPointNoWait`、`forceCheckPoint` 多种触发方式，`checkPointIfNeeded` 注释强调单 checkpoint 线程、不处理并发。集群重载带 `consensusIndex`。

**架构推论：** 「checkpoint 单线程假设」让 checkpoint 逻辑不必处理并发——**并发约束写在接口注释里，由调用方保证**。

**架构推论：** 「append index 作为返回值」把 checkpoint 与日志位置绑定——**恢复起点必须是可持久化的单调位置**。

**架构推论：** 「try/force/noWait 多种触发」区分了「可等待」「强制」「立即返回」三种语义——**同一操作的不同时效性是独立 API**。

**架构推论：** 「集群 checkpoint 带 consensusIndex」说明分布式一致性会反向影响本地 WAL 格式——**集群协议与单机日志必须对齐**。

**而有一处主核明显更强：** Neo4j 的 WAL/checkpoint 分在 `community/wal` 与 `community/kernel` 两个模块，checkpoint 的单线程约束靠注释约定；主核 `engine/db/` 的 `wal/wal.c` 把写日志、组提交、checkpoint 收敛在一个模块，LSN 与刷盘点直接绑定。**对 agent 工程而言，「关键不变量由代码结构保证」比「靠注释约定调用方」更可靠**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `community/wal/.../entry/LogEntry.java` | `LogEntry` | 日志条目抽象与 SKIP 哨兵 |
| `community/wal/.../LogFile.java` | `LogFile` | 日志写入/读取/滚动接口 |
| `community/kernel/.../checkpoint/CheckPointer.java` | `CheckPointer` | checkpoint 触发与集群对齐 |

## 参考

- [Neo4j 事务日志文档](https://neo4j.com/docs/operations-manual/current/configuration/transaction-logging/)
- [Neo4j 源码：wal 模块](https://github.com/neo4j/neo4j/tree/2026.10/community/wal)
- [Write-ahead logging](https://en.wikipedia.org/wiki/Write-ahead_logging)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 `wal/wal.c` 与 `txn/txn.c`，WAL/checkpoint 给 agent 工程五条启示。

**「先日志后数据」对应主核的 WAL 组提交。** 主核把一批记录的 LSN 绑定提交；Neo4j 的 `LogWriter` 先写事务表示再改页。**agent 的关键状态变更要先写可重放日志，再改内存状态。**

**「append index 作为恢复起点」对应主核的 LSN 单调位置。** 主核用 LSN 标识刷盘点；Neo4j 的 checkpoint 返回 append index。**agent 的持久化任务要有单调版本号，崩溃后能精确恢复。**

**「多种触发语义」对应主核的显式生命周期纪律。** 主核区分强制刷盘与后台刷盘；Neo4j 的 try/force/noWait 把时效性显式化。**agent 的保存操作应区分「立即保存」「可等待」「后台保存」三种语义。**

**「集群 consensusIndex 对齐」对应主核的模态分层。** 主核 L4 模态层不互相依赖；Neo4j 的 checkpoint 重载说明集群协议会反向影响本地日志。**agent 的分布式记忆要处理本地状态与全局共识的对齐。**

**主核更强的一点：** 主核把 WAL 写入、组提交与 checkpoint 收敛在一个模块，不变量由代码结构保证；Neo4j 把 checkpoint 单线程约束写在注释里。**agent 应把关键不变量固化在代码结构里，而不是依赖文档约定。**
