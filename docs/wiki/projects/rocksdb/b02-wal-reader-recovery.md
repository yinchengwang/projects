---
project: rocksdb
feature: wal-reader-recovery
title: WAL 读取与崩溃恢复
page_type: feature
schema_version: 2
refs:
  - path: db/log_reader.cc
    symbols: [Reader, ReadRecord, ReportCorruption]
  - path: db/wal_manager.cc
    symbols: [WalManager, GetSortedWalFiles]
---

<figure class="wiki-viz" data-viz="rocksdb-b02-wal-reader-recovery" data-kind="flow-chart" data-title="WAL 读取与崩溃恢复：分片重组、两层校验与恢复模式"></figure>

## 一句话职责


从 WAL 文件逐块读取物理记录、按类型重组逻辑记录，并在可配置的恢复模式下处理截断、损坏与压缩声明。

把 WAL 文件里的物理分片读回一条条完整的逻辑记录（WriteBatch 字节串）：用 in_fragmented_record 与 scratch 做 Full/First/Middle/Last 重组，逐片校验 CRC 并按类型处理压缩、前驱日志与时间戳声明，所有损坏经 ReportCorruption 上报，由 WALRecoveryMode 与上层决定是否中止。

## 先讲个场景

上一次写入在写到一半时断电。重启时，恢复代码沿着 `WalManager::GetSortedWalFiles` 给出的文件顺序，对每个 WAL 文件建一个 `Reader`，然后不断调用 `ReadRecord` 取出一条逻辑记录——每条就是一个完整的 `WriteBatch` 字节串——再交给 `WriteBatch` 重放。

问题在于文件并不总是整洁的。最后一片可能只有开头没有结尾；回收复用的文件开头可能还残留着上一轮写的记录；块尾的填充零不是任何记录；CRC 可能因为磁盘坏道而不匹配。`Reader` 必须在字节流里把这些情况一一分辨清楚：哪些是可以安全跳过的填充，哪些是一条完整的记录，哪些是损坏，而损坏到底该报错中止还是继续往后读，则交给恢复模式和上层去决定。

这一页讲的是 WAL 的读侧：一个分片重组状态机、两层校验、四种恢复模式下的分支，以及文件集合层面怎样界定「从哪个文件、哪条记录开始重放」。

## 数据结构长什么样


### Reader 的状态

`Reader` 构造时接收：日志文件（`SequentialFileReader`）、一个 `Reporter*`（损坏上报的注入点）、`checksum` 是否校验的开关、本文件的 `log_num`、`track_and_verify_wals`、`stop_replay_for_corruption`、`min_wal_number_to_keep`，以及观察到的前驱日志信息。它内部维护：

- `backing_store_`：一块 `kBlockSize`（32768）大小的缓冲区，每次从文件读入一块。
- `buffer_`：当前缓冲区对应的 `Slice`；`eof_`、`read_error_`、`eof_offset_`。
- `block_offset_`（块内已消费的偏移）、`last_record_offset_`（最后交出的逻辑记录在文件中的偏移）、`end_of_buffer_offset_`。
- `in_fragmented_record_` 由局部分支维护：一个布尔量加一个 `scratch` 字符串缓冲。
- `hash_state_`（XXH3 流式摘要状态）、可选的 `uncompress_`（压缩声明解出后建立）。

### `ReadRecord` 的输出与返回

`bool Reader::ReadRecord(Slice* record, std::string* scratch, WALRecoveryMode wal_recovery_mode, uint64_t* record_checksum = nullptr)`：返回 `true` 时 `*record` 指向一条完整的逻辑记录；返回 `false` 表示文件结束或遇到只能当作结束处理的情形（EOF、旧记录）。`record_checksum` 非空时写入这条逻辑记录的 XXH3 摘要。`scratch` 由调用者提供、用来暂存跨分片的内容。

### 物理片在 `ReadPhysicalRecord` 眼里的种类

`ReadPhysicalRecord(Slice* result, size_t* drop_size, RecordType* type)` 并不只返回 `RecordType` 枚举里的四种分片；它还会返回几类内部信号：`kEof`（读完了）、`kBadHeader`（头都不完整）、`kBadRecord`（校验和或长度不合法、未知且不可忽略的类型）、`kOldRecord`（recyclable 头里的 log number 与本文件不符）、以及各类元数据类型（`kSetCompressionType` 等）。`drop_size` 表示这一片坏数据有多少字节，供 `ReportCorruption` 报告使用。

### 四种恢复模式的名字与含义

- 绝对一致：假定上次是干净关闭的，日志里的任何错误都是真正的错误，一律上报。
- 时间点恢复：只允许日志末尾的那条记录不完整，其余一律上报；若损坏可能在中段挖出一个洞，仍要报错让上层判断。
- 容忍尾部损坏：默认模式。只容忍文件末尾的不完整记录，读到损坏就停，之前的记录照样重放。
- 跳过所有损坏：遇到坏记录就丢弃并继续往后找，尽量多救回可读的记录。

这四档名字取自 RocksDB 的恢复模式枚举，写进数据库打开选项里；同一次打开的所有 WAL 文件共用同一个模式。

### 缓冲区与偏移量怎么算

读程序不是一次把整个文件读进内存，而是每次最多从文件读三十二千字节到一块固定大小的缓冲区里，然后在缓冲区内部逐片解析。它要记三个位置的数：一个是当前已经消费到缓冲区里的第几个字节，一个是「最后一条完整交出去的记录」在文件中的起始偏移，一个是「这块缓冲区结尾」在文件中的偏移。为什么要有最后一个？因为读进来的字节数常常少于缓冲区长度，只有知道缓冲区的末尾在文件里的位置，才能判断某一片的长度是不是越过了块尾、以及当前是不是真的读到了文件结尾。头里写的长度若超过了「块内偏移加头长之后剩余的空间」，那就说明这片的长度字段本身不值得信任，要按坏记录上报，并把这块剩余部分一并算作丢弃字节。

## 机制是什么


**`Reader::ReadRecord` 是 WAL 的反向解析器**。`db/log_reader.cc` 起的函数用 `for (;;)` 无限循环反复调用 `ReadPhysicalRecord(&fragment, &drop_size, record_checksum)`，按返回的 `RecordType` 做 `switch`。**核心状态是 `in_fragmented_record` 布尔与 `scratch` 缓冲区**：遇到 `kFirstType` 就把 fragment 拷进 scratch 并置位，遇到 `kMiddleType` 就 append，遇到 `kLastType` 就 append 后把整个 scratch 作为一条逻辑记录返回。**「用累加缓冲区重组分片」是 writer 侧分片机制的镜像**。

**恢复模式是这里的第二维度**：函数签名带 `WALRecoveryMode wal_recovery_mode` 参数，注释说明：`kAbsoluteConsistency` 在干净关闭后不容忍任何错误；其他模式只能忽略最后一个 WAL 文件的不完整记录（推测是重启时正在写的）。代码里 `kBadHeader` 与 `kEof` 分支都会根据模式决定是否调用 `ReportCorruption`——**注释明确「Report an error here, which higher layers can choose to ignore when it's provable there is no hole」**，把最终决策权交给上层。

**`ReportCorruption` 是损坏上报的统一出口**：reader 持有 `Reporter*` 指针，所有异常（partial record without end、missing start、truncated header、多次 SetCompressionType、压缩声明不在首位、无法解码等）都通过它上报。这是一个策略注入点——**恢复策略与解析逻辑解耦**。

**`WalManager` 负责文件集合层面**：`GetSortedWalFiles` 返回按编号排序的 WAL 文件列表，恢复时按序重放。**「单文件解析」与「多文件排序」分成两层**，reader 不必知道文件边界。

**`drop_size` 是损坏范围的度量**：`ReadPhysicalRecord` 通过 `drop_size` 告诉调用方这段坏数据有多长，`ReportCorruption(drop_size, "truncated header")` 据此上报。**「报告坏了多少字节」比「报告坏了」更有用**——上层可据此决定是否还能从后续块继续重放。

**`kBadHeader` 与 `kEof` 的合并分支**：`kBadHeader` 上报后 `FALLTHROUGH_INTENDED` 到 `kEof`，然后是「若正在拼分片则上报不完整记录」。**「错误与文件结束走同一段收尾代码」避免了两条路径的语义漂移**。

**元数据记录在重放时被执行而不只是被跳过**：`kSetCompressionType` 初始化解压器、`kPredecessorWALInfoType` 校验前驱链、`kUserDefinedTimestampSizeType` 更新时间戳大小。**「格式里的声明在读取侧有副作用」是自描述格式能成立的关键**。

### 一个三段式的状态机

`ReadRecord` 的循环体可以看成三段状态：没有在拼分段时，读到 `kFullType` 立即交出、读到 `kFirstType` 进入下一状态；在拼分段时，`kMiddleType`/`kLastType` 不断追加、`kLastType` 收尾交出、`kFullType` 或新的 `kFirstType` 出现则说明旧分段缺失结尾，报 `partial record without end` 后清空重来；一旦读到 `kEof`/`kBadHeader`/`kOldRecord` 这类「不能再往后正常读」的信号，就按恢复模式决定报告与否，清空未完成的分段并返回 `false`。整个状态机的状态只有 `in_fragmented_record` 布尔、`scratch` 缓冲与 `hash_state_` 三者。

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

### `ReadPhysicalRecord` 里的长度与类型检查

`ReadPhysicalRecord` 先确保缓冲区还有足够字节读出一个头；若块内剩余不足头长，就把 `block_offset_` 直接推进到下一个块的起点（跳过填充）。随后读 checksum、length、type 各字段：`length` 若超出「块内剩余减去头长」则返回 `kBadRecord`（drop_size 为整块剩余），防止把跨块的半头当成合法长度；`type` 若大于 `kMaxRecordType` 且未置 `kRecordTypeSafeIgnoreMask`，同样返回 `kBadRecord`；若置了忽略位则跳过这一片继续循环。recyclable 头多读 4 字节 log number 并与 `log_num_` 比较，不等则返回 `kOldRecord`。最后 `Unmask(crc)` 与本地重算的 CRC 比较，不符返回 `kBadRecord`（reason 为 checksum mismatch，由调用方上报）。

### `ReportCorruption` 的注入式设计

`Reader` 不直接写日志、也不抛异常，而是调用 `reporter_->Corruption(bytes, msg)`。`Reporter` 是一个只有一个虚函数的抽象类；DB 恢复代码在创建 `Reader` 时传入自己的子类实例，后者记录错误并可能设置「停止重放」的标志。这样同一份 `Reader` 既能服务正常写入前的检查，也能服务不同宽容度的恢复：解析逻辑不变，只是对「损坏」这件事的反应不同。`stop_replay_for_corruption` 正是这样一个来自上层的开关。

## 一次操作里数据怎么变


### 一条 18 字节的 WriteBatch 跨块读回来

假设它被切成 11 字节的 First 片（在上一块末尾）和 7 字节的 Last 片（下一块开头）。第一次调用 `ReadRecord` 时：

1. `ReadPhysicalRecord` 返回 `kFirstType` 与 11 字节片段。`in_fragmented_record` 为假；`XXH3_64bits_reset(hash_state_)`；`scratch->assign(fragment)`；`XXH3_64bits_update(hash_state_, fragment)`；置 `in_fragmented_record = true`。循环继续。
2. 下一次 `ReadPhysicalRecord`：块内剩余不足一个头，跳到下一块，读到 `kLastType` 与 7 字节片段。`in_fragmented_record` 为真；`XXH3_64bits_update`；`scratch->append(fragment)`；`*record_checksum = XXH3_64bits_digest(hash_state_)`；`*record = Slice(*scratch)`；`last_record_offset_ = prospective_record_offset`；返回 `true`。

调用者拿到的是连续的 18 字节，与写进去的 `rep_` 一致。

### 遇到截断的尾巴

如果第二次 `ReadPhysicalRecord` 返回的是 `kEof`（文件在这里结束，没有 Last 片），而 `in_fragmented_record` 仍为真：模式为 `kAbsoluteConsistency` 或 `kPointInTimeRecovery` 时先 `ReportCorruption(scratch->size(), "error reading trailing data due to encountering EOF")`；随后无论哪种模式都 `scratch->clear()`，返回 `false`。那条不完整的逻辑记录不会被交出去，也不会被重放——它对应的那次写入在崩溃前没有写完最后一片，按定义就是未完成。

### 读到一条旧记录

若这个 WAL 文件是回收复用的，文件开头可能残留上一次使用时的记录：它们的 recyclable 头里 log number 与当前 `log_num_` 不同，`ReadPhysicalRecord` 返回 `kOldRecord`。在非 `kSkipAnyCorruptedRecords` 模式下，`ReadRecord` 把旧记录当成 EOF：若正在拼分段则报 trailing data 并清空，然后返回 `false`；若是点时间恢复模式，还会额外报告旧日志。于是「回收复用」的语义被精确定义为：越过旧记录之前的部分，一律视为当前日志的结束。

### 当一条记录被读了一半时上层看到什么

上层（数据库打开流程）看到的接口很简单：反复调用读一条记录，直到它返回假。每次返回真时，拿到的是一个完整的字节串，可以直接交给批处理对象去重放。如果文件末尾恰好是一条没写完的记录，调用方会先看到假，同时上报回调被以「读尾部数据时遇到文件结尾」为由调用一次；如果模式不是前两档，这次上报不会中断重放，调用方只是平静地结束这个文件的读取，已经拿到手的那些完整记录全都已重放。

### 四个模式在同一个损坏点上的不同动作

假设某片记录的校验码不匹配。读一条记录的函数在底层拿到坏记录的信号后，先看当时是否正在拼一条分段记录：若在拼，就以「记录中途出错」上报；无论是否在拼，随后都会把缓冲区清空、退出分段状态，并按模式决定是继续循环寻找下一条还是直接返回假。绝对一致与时间点恢复两种模式会把每次上报都当成需要上抛的错误；容忍尾部与跳过所有两种模式则可能只是记录一下、继续往后。这就是为什么同一份损坏的日志，在严格模式下数据库拒绝打开、在宽容模式下却能启动并带着部分数据——差别全在模式，而不在校验逻辑本身。

## 边界与常见误解

1. **「恢复时遇到损坏一定终止」——不一定。** 四个 `WALRecoveryMode` 的容忍度不同：`kAbsoluteConsistency` 不容忍任何错误；`kPointInTimeRecovery` 只容忍文件末尾的不完整记录；`kTolerateCorruptedTailRecords` 容忍尾部损坏；`kSkipAnyCorruptedRecords` 尽力跳过所有损坏。最终是否中止由上层（DB 打开流程）依据 `ReportCorruption` 的反馈决定。
2. **「填充零会被当成记录」——不会。** `ReadPhysicalRecord` 在块内剩余不足一个头时直接跳过这些字节；`kZeroType` 是预分配文件的保留值，不是可解析的记录类型。
3. **「CRC 不匹配就一定是数据损坏」——也可能读到的是复用文件里的旧记录。** recyclable 记录的头里带 log number，若与当前文件不符，返回的是 `kOldRecord` 而不是 checksum 错误；只有 log number 相符而校验失败才报 checksum mismatch。
4. **「`scratch` 是 Reader 的成员，调用者不用管」——它是调用者传入的缓冲区。** 分段记录拼装时它被 assign/append/clear，返回 `false` 时其内容已清空。
5. **「压缩会改变校验和比较的对象」——校验的是解压后的内容。** 记录级 XXH3 摘要基于解压后的逻辑字节；物理 CRC 则基于写入磁盘的压缩后字节。
6. **「一个 WAL 文件对应一个 WriteBatch」——不对。** 一个文件里顺序放着许多条逻辑记录，每条对应一个 WriteBatch；一个 WriteBatch 也可能被切成多个物理分片跨块（甚至跨文件时由上层轮转到下一个 Reader）。

## 关键取舍


**源码事实：** `db/log_reader.cc`注释定义恢复模式语义：`kAbsoluteConsistency` 下干净关闭不容忍错误，其他模式只忽略最后一个日志的不完整记录。 `Reader::ReadRecord` 用 `switch (record_type)` 处理 `kFullType` / `kFirstType` / `kMiddleType` / `kLastType` / `kSetCompressionType` / `kPredecessorWALInfoType` / `kUserDefinedTimestampSizeType` / `kBadHeader` / `kEof`，`kBadHeader` 分支明确「Report an error here, which higher layers can choose to ignore when it's provable there is no hole」。要求 SetCompressionType 必须是首条记录。第 135/149/162 行用 `XXH3_64bits_update` 累积逻辑记录 checksum。`db/wal_manager.cc` 定义 `WalManager` 与 `GetSortedWalFiles`。

**架构推论：** 「恢复模式可配置」把「严格一致」与「尽力恢复」变成策略参数——**同一解析器服务不同 SLA**。

**架构推论：** 「损坏上报注入 Reporter」让解析与策略解耦，但也意味着上报的完整性依赖调用方——**注入点要约定「所有异常必须上报」的契约**。

**架构推论：** 「元数据记录在恢复时执行」让格式自描述，但也要求 reader 支持所有历史记录类型——**兼容性债务随格式演进累积**。

**架构推论：** 「物理 CRC + 逻辑 checksum」是双层校验，代价是两次哈希计算——**正确性优先于热路径性能，符合恢复路径是冷路径的定位**。

**而有一处主核明显更强：「恢复决策可观测、可重放」。** 主核的 `wal/recovery.c` 配合 `txn/mvcc.c` 与 catalog 能明确回答「恢复到哪个 xid、跳过了哪些记录、为什么」；RocksDB 的 `ReportCorruption` 只是回调，**上层如何决策、跳过了多少记录缺少结构化记录**。对 agent 工程而言，**「恢复报告要可查询」比「能恢复」更重要**。

对 agent 工程最直接的价值有五条。其一，**「恢复策略参数化」**：agent 状态恢复要有 strict/best-effort 模式。其二，**「分片重组的状态机」**：流式消息要维护 in_progress 状态。其三，**「格式协商记录首写」**：流开头声明编码。其四，**「双重校验」**：分片与整体分别校验。其五，**「恢复报告可查询」**：跳过了什么、为什么，要留结构化记录。

### 为什么把损坏处置放进恢复模式而不是解析器

如果解析器自己决定「遇到损坏就退出」，那么同一个解析器无法同时满足绝对一致、时间点恢复与尽力修补三种需求；而如果解析器自己决定「总是跳过」，则绝对一致模式下的静默丢数据会变成无法察觉的隐患。把上报与处置拆开，解析器只回答「这一片是什么」，上层按模式回答「能不能接受」，代码只需一份。这也是为什么 `ReportCorruption` 带一个 `drop_size`——它告诉上层「丢了多少字节」，上层才能判断数据是否还有空洞。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `db/log_reader.cc` | `Reader` | WAL 解析器 |
| `db/log_reader.cc` | `ReadRecord` | 分片重组 + 恢复模式分支 |
| `db/log_reader.cc` | `ReportCorruption` | 损坏上报注入点 |
| `db/wal_manager.cc` | `WalManager` | WAL 文件集合管理 |
| `db/wal_manager.cc` | `GetSortedWalFiles` | 按编号排序的日志文件列表 |

### 符号与文件对应

- `db/log_reader.cc`：`Reader` 的构造函数、`ReadRecord`、`ReadPhysicalRecord`、`MaybeVerifyPredecessorWALInfo`、`InitCompression`、`ReportCorruption`、`LastRecordOffset`；`Reporter` 的虚析构。
- `db/log_reader.h`：`Reader` 与 `Reporter` 的声明、`WALRecoveryMode` 枚举所在（定义于 `include/rocksdb/options.h` 或 `db/wal_filter.h` 相关头）。
- `db/log_format.h`：`RecordType` 枚举与各类常量，reader 与 writer 共用。
- `db/wal_manager.cc`：`WalManager::GetSortedWalFiles`、WAL 文件的创建、归档与清理。
- `db/db_impl/db_impl_open.cc`：恢复流程，按 `GetSortedWalFiles` 的顺序为每个文件创建 `Reader` 并驱动 `ReadRecord`。

## 参考



- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [WAL Reader 源码：db/log_reader.cc](https://github.com/facebook/rocksdb/blob/main/db/log_reader.cc)
- [RocksDB Wiki: WAL Recovery Modes](https://github.com/facebook/rocksdb/wiki/WAL-Recovery-Modes)
- [PostgreSQL WAL 恢复文档](https://www.postgresql.org/docs/current/wal-recovery.html)

- [RocksDB Wiki：WAL 恢复与恢复模式](https://github.com/facebook/rocksdb/wiki/Write-Ahead-Log-File-Format)
- [log_reader.cc 源码](https://github.com/facebook/rocksdb/blob/main/db/log_reader.cc)
- [RocksDB 选项手册：WALRecoveryMode 说明](https://github.com/facebook/rocksdb/wiki/Options)

- [RocksDB Wiki：WAL 文件格式与恢复模式说明](https://github.com/facebook/rocksdb/wiki/Write-Ahead-Log-File-Format)
- [RocksDB 选项手册：WALRecoveryMode 的取值含义](https://github.com/facebook/rocksdb/wiki/Options)
- [log_reader.cc 源码](https://github.com/facebook/rocksdb/blob/main/db/log_reader.cc)

## 与主核 / AI 的关系

RocksDB 的 WAL 恢复与主核（多模态数据库内核 `engine/db/`）的 `wal/recovery.c` 在「**崩溃后如何把磁盘上不完整的状态变成一致的状态**」这个问题上同构，但策略表达方式不同。

**「恢复模式参数 vs 固定恢复协议」是第一种差异。** RocksDB 的 `WALRecoveryMode`（`kAbsoluteConsistency` / `kPointInTimeRecovery` 等）作为 `ReadRecord` 参数传入，让同一解析器服务不同严格程度；主核的 `wal/recovery.c` 遵循固定的恢复协议，从最后完整 checkpoint 开始按 LSN 重放——**参数化更灵活，固定协议更容易证明正确性**。

**「Reporter 回调 vs 恢复日志表」是第二种差异。** RocksDB 用注入的 `Reporter` 上报损坏，调用方决定如何处理；主核把恢复过程写入结构化日志（对应 `pg_stat_activity` 风格的系统视图），**「恢复报告可查询」是主核的成熟度优势**。

**「XXH3 逻辑 checksum vs CRC + xid 边界」是第三种差异。** RocksDB 对整条逻辑记录算 XXH3 摘要，防止分片错配；主核用 xid 与 LSN 边界判定记录完整性——**前者是内容校验，后者是边界校验**。

**「WAL 排序重放 vs checkpoint + 段重放」是第四种差异。** RocksDB 用 `GetSortedWalFiles` 按编号重放到最小未刷盘日志号；主核的 `db_recover.c` 结合 checkpoint 与 WAL 段——**两者都需要一个明确的「从哪里开始重放」的锚点**。

**而有一处主核明显更强：「恢复边界与事务可见性一致」。** 主核恢复后，MVCC 的 `xmin/xmax` 与 catalog 状态一起决定哪些事务可见；RocksDB 重放后只恢复 KV 与 sequence，**事务级语义需要上层 transaction 模块自己处理**。

对 agent 工程最直接的价值有五条。其一，**「恢复策略参数化」**：agent 状态恢复要有严格与尽力两种模式。其二，**「分片重组的状态机」**：流式消息维护 in_progress 状态。其三，**「格式协商记录首写」**：流开头声明编码。其四，**「双重校验」**：分片与整体分别校验。其五，**「恢复报告可查询」**：跳过记录及原因要结构化留痕。
