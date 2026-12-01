---
project: rocksdb
feature: wal-reader-recovery
title: WAL 读取与崩溃恢复
page_type: feature
schema_version: 1
refs:
  - path: db/log_reader.cc
    symbols: [Reader, ReadRecord, ReportCorruption]
  - path: db/wal_manager.cc
    symbols: [WalManager, GetSortedWalFiles]
---

## 一句话职责

从 WAL 文件逐块读取物理记录、按类型重组逻辑记录，并在可配置的恢复模式下处理截断、损坏与压缩声明。

## 机制是什么

**`Reader::ReadRecord` 是 WAL 的反向解析器**。`db/log_reader.cc` 第 75 行起的函数用 `for (;;)` 无限循环反复调用 `ReadPhysicalRecord(&fragment, &drop_size, record_checksum)`，按返回的 `RecordType` 做 `switch`。**核心状态是 `in_fragmented_record` 布尔与 `scratch` 缓冲区**：遇到 `kFirstType` 就把 fragment 拷进 scratch 并置位，遇到 `kMiddleType` 就 append，遇到 `kLastType` 就 append 后把整个 scratch 作为一条逻辑记录返回。**「用累加缓冲区重组分片」是 writer 侧分片机制的镜像**。

**恢复模式是这里的第二维度**：函数签名带 `WALRecoveryMode wal_recovery_mode` 参数，注释（第 65–74 行）说明：`kAbsoluteConsistency` 在干净关闭后不容忍任何错误；其他模式只能忽略最后一个 WAL 文件的不完整记录（推测是重启时正在写的）。代码里 `kBadHeader` 与 `kEof` 分支都会根据模式决定是否调用 `ReportCorruption`——**注释明确「Report an error here, which higher layers can choose to ignore when it's provable there is no hole」**，把最终决策权交给上层。

**`ReportCorruption` 是损坏上报的统一出口**：reader 持有 `Reporter*` 指针，所有异常（partial record without end、missing start、truncated header、多次 SetCompressionType、压缩声明不在首位、无法解码等）都通过它上报。这是一个策略注入点——**恢复策略与解析逻辑解耦**。

**`WalManager` 负责文件集合层面**：`GetSortedWalFiles` 返回按编号排序的 WAL 文件列表，恢复时按序重放。**「单文件解析」与「多文件排序」分成两层**，reader 不必知道文件边界。

**`drop_size` 是损坏范围的度量**：`ReadPhysicalRecord` 通过 `drop_size` 告诉调用方这段坏数据有多长，`ReportCorruption(drop_size, "truncated header")` 据此上报。**「报告坏了多少字节」比「报告坏了」更有用**——上层可据此决定是否还能从后续块继续重放。

**`kBadHeader` 与 `kEof` 的合并分支**：`kBadHeader` 上报后 `FALLTHROUGH_INTENDED` 到 `kEof`，然后是「若正在拼分片则上报不完整记录」。**「错误与文件结束走同一段收尾代码」避免了两条路径的语义漂移**。

**元数据记录在重放时被执行而不只是被跳过**：`kSetCompressionType` 初始化解压器、`kPredecessorWALInfoType` 校验前驱链、`kUserDefinedTimestampSizeType` 更新时间戳大小。**「格式里的声明在读取侧有副作用」是自描述格式能成立的关键**。

## 怎么实现的

**`Reader::ReadRecord` 的五个关键分支**：

1. `kFullType` / `kRecyclableFullType`：单分片记录。如果此时 `in_fragmented_record` 且 scratch 非空，上报 "partial record without end(1)"（兼容老 writer 的 bug），然后直接返回 fragment。
2. `kFirstType`：开始分片。先检查是否有未结束的旧分片（"partial record without end(2)"），重置 checksum state，然后 `scratch->assign(...)` 并置 `in_fragmented_record = true`。
3. `kMiddleType`：追加到 scratch，若没有开始则上报 "missing start of fragmented record(1)"。
4. `kLastType`：追加、计算最终 checksum、把 `*record = Slice(*scratch)` 返回，并更新 `last_record_offset_`——**这是恢复时判断「哪些记录已经安全落盘」的关键偏移**。
5. `kSetCompressionType`：要求它是第一条记录（`if (first_record_read_) ReportCorruption("SetCompressionType not the first record")`），解码后 `InitCompression(compression_record)` 初始化解压器。**reader 与 writer 的格式协商在重放时自动完成**。

**还有两类元数据记录**：`kPredecessorWALInfoType` 用 `MaybeVerifyPredecessorWALInfo` 校验前驱 WAL 信息（防止文件被张冠李戴）；`kUserDefinedTimestampSizeType` 用 `UpdateRecordedTimestampSize` 更新用户自定义时间戳大小。**「格式里的元数据记录在恢复时被逐条执行，而不是被跳过」保证了重放的完整性**。

**CRC 与 checksum 双重校验**：`ReadPhysicalRecord` 内部校验每片的 CRC；`ReadRecord` 在启用 `record_checksum != nullptr` 时用 `XXH3_64bits_update` 对整条逻辑记录流式计算摘要，`kLastType` 时 `XXH3_64bits_digest` 得到最终值。**「物理 CRC + 逻辑 checksum」让损坏既能定位到分片，也能定位到逻辑记录**。

**`WalManager::GetSortedWalFiles`** 遍历 DB 目录，把日志文件按编号排序。恢复代码据此按序创建 `Reader`，重放到 `VersionEdit` 中记录的最小未刷盘日志号为止——**WAL 与 MANIFEST 的编号衔接构成恢复的边界**。

**`InitCompression` 与流式解压**：reader 在读到压缩声明后初始化 `uncompress_`，随后 `ReadPhysicalRecord` 会先解压再交给 `ReadRecord` 拼装；记录级 checksum 因此覆盖的是**解压后的逻辑内容**。**「校验对象是逻辑内容而非物理字节」让压缩与否不影响上层校验语义**。

**恢复的入口不在 reader 里**：`Reader` 只提供「从头读到尾」的能力，真正的重放由 `db_recover` 相关代码创建 reader 并驱动——`WalManager::GetSortedWalFiles` 给出文件顺序，最小未刷盘日志号给出终止边界。**「解析器不决定策略」让同一 reader 同时服务普通读取与崩溃恢复**。

## 关键取舍

**源码事实：** `db/log_reader.cc`（1080 行）第 65–74 行注释定义恢复模式语义：`kAbsoluteConsistency` 下干净关闭不容忍错误，其他模式只忽略最后一个日志的不完整记录。第 75 行 `Reader::ReadRecord` 用 `switch (record_type)` 处理 `kFullType` / `kFirstType` / `kMiddleType` / `kLastType` / `kSetCompressionType` / `kPredecessorWALInfoType` / `kUserDefinedTimestampSizeType` / `kBadHeader` / `kEof`，`kBadHeader` 分支明确「Report an error here, which higher layers can choose to ignore when it's provable there is no hole」。第 173–194 行要求 SetCompressionType 必须是首条记录。第 135/149/162 行用 `XXH3_64bits_update` 累积逻辑记录 checksum。`db/wal_manager.cc` 定义 `WalManager` 与 `GetSortedWalFiles`。

**架构推论：** 「恢复模式可配置」把「严格一致」与「尽力恢复」变成策略参数——**同一解析器服务不同 SLA**。

**架构推论：** 「损坏上报注入 Reporter」让解析与策略解耦，但也意味着上报的完整性依赖调用方——**注入点要约定「所有异常必须上报」的契约**。

**架构推论：** 「元数据记录在恢复时执行」让格式自描述，但也要求 reader 支持所有历史记录类型——**兼容性债务随格式演进累积**。

**架构推论：** 「物理 CRC + 逻辑 checksum」是双层校验，代价是两次哈希计算——**正确性优先于热路径性能，符合恢复路径是冷路径的定位**。

**而有一处主核明显更强：「恢复决策可观测、可重放」。** 主核的 `wal/recovery.c` 配合 `txn/mvcc.c` 与 catalog 能明确回答「恢复到哪个 xid、跳过了哪些记录、为什么」；RocksDB 的 `ReportCorruption` 只是回调，**上层如何决策、跳过了多少记录缺少结构化记录**。对 agent 工程而言，**「恢复报告要可查询」比「能恢复」更重要**。

对 agent 工程最直接的价值有五条。其一，**「恢复策略参数化」**：agent 状态恢复要有 strict/best-effort 模式。其二，**「分片重组的状态机」**：流式消息要维护 in_progress 状态。其三，**「格式协商记录首写」**：流开头声明编码。其四，**「双重校验」**：分片与整体分别校验。其五，**「恢复报告可查询」**：跳过了什么、为什么，要留结构化记录。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `db/log_reader.cc` | `Reader` | WAL 解析器 |
| `db/log_reader.cc` | `ReadRecord` | 分片重组 + 恢复模式分支 |
| `db/log_reader.cc` | `ReportCorruption` | 损坏上报注入点 |
| `db/wal_manager.cc` | `WalManager` | WAL 文件集合管理 |
| `db/wal_manager.cc` | `GetSortedWalFiles` | 按编号排序的日志文件列表 |

## 参考

- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [WAL Reader 源码：db/log_reader.cc](https://github.com/facebook/rocksdb/blob/main/db/log_reader.cc)
- [RocksDB Wiki: WAL Recovery Modes](https://github.com/facebook/rocksdb/wiki/WAL-Recovery-Modes)
- [PostgreSQL WAL 恢复文档](https://www.postgresql.org/docs/current/wal-recovery.html)

## 与主核 / AI 的关系

RocksDB 的 WAL 恢复与主核（多模态数据库内核 `engine/db/`）的 `wal/recovery.c` 在「**崩溃后如何把磁盘上不完整的状态变成一致的状态**」这个问题上同构，但策略表达方式不同。

**「恢复模式参数 vs 固定恢复协议」是第一种差异。** RocksDB 的 `WALRecoveryMode`（`kAbsoluteConsistency` / `kPointInTimeRecovery` 等）作为 `ReadRecord` 参数传入，让同一解析器服务不同严格程度；主核的 `wal/recovery.c` 遵循固定的恢复协议，从最后完整 checkpoint 开始按 LSN 重放——**参数化更灵活，固定协议更容易证明正确性**。

**「Reporter 回调 vs 恢复日志表」是第二种差异。** RocksDB 用注入的 `Reporter` 上报损坏，调用方决定如何处理；主核把恢复过程写入结构化日志（对应 `pg_stat_activity` 风格的系统视图），**「恢复报告可查询」是主核的成熟度优势**。

**「XXH3 逻辑 checksum vs CRC + xid 边界」是第三种差异。** RocksDB 对整条逻辑记录算 XXH3 摘要，防止分片错配；主核用 xid 与 LSN 边界判定记录完整性——**前者是内容校验，后者是边界校验**。

**「WAL 排序重放 vs checkpoint + 段重放」是第四种差异。** RocksDB 用 `GetSortedWalFiles` 按编号重放到最小未刷盘日志号；主核的 `db_recover.c` 结合 checkpoint 与 WAL 段——**两者都需要一个明确的「从哪里开始重放」的锚点**。

**而有一处主核明显更强：「恢复边界与事务可见性一致」。** 主核恢复后，MVCC 的 `xmin/xmax` 与 catalog 状态一起决定哪些事务可见；RocksDB 重放后只恢复 KV 与 sequence，**事务级语义需要上层 transaction 模块自己处理**。

对 agent 工程最直接的价值有五条。其一，**「恢复策略参数化」**：agent 状态恢复要有严格与尽力两种模式。其二，**「分片重组的状态机」**：流式消息维护 in_progress 状态。其三，**「格式协商记录首写」**：流开头声明编码。其四，**「双重校验」**：分片与整体分别校验。其五，**「恢复报告可查询」**：跳过记录及原因要结构化留痕。
