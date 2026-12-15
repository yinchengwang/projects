---
project: elasticsearch
feature: translog-corruption
title: Translog 损坏处理：校验失败即拒绝加载，绝不静默丢数据
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/translog/TranslogCorruptedException.java
    symbols: [TranslogCorruptedException, corruptedMessage, ElasticsearchException]
  - path: server/src/main/java/org/elasticsearch/index/translog/TranslogHeader.java
    symbols: [TranslogHeader, read, readHeaderVersion, VERSION_PRIMARY_TERM, headerSizeInBytes, verifyChecksum]
  - path: server/src/main/java/org/elasticsearch/index/translog/BaseTranslogReader.java
    symbols: [BaseTranslogReader, readSize, read, readRecord, checksummedStream]
  - path: server/src/main/java/org/elasticsearch/index/translog/Checkpoint.java
    symbols: [Checkpoint, read, checksumEntireFile, checkHeader]
  - path: server/src/main/java/org/elasticsearch/index/translog/Translog.java
    symbols: [Translog, recoverFromFiles, readCheckpoint, readGlobalCheckpoint, getCommitCheckpointFileName]
  - path: server/src/main/java/org/elasticsearch/indices/recovery/PeerRecoveryTargetService.java
    symbols: [PeerRecoveryTargetService, logGlobalCheckpointWarning, readGlobalCheckpointForRecovery]
---

# Translog 损坏处理：校验失败即拒绝加载，绝不静默丢数据

## 先讲个场景

节点磁盘坏了一小块，恰好落在某个分片的 translog 文件里。重启时分片要恢复内存状态，理论上可以"跳过损坏的那几条、把剩下的重放完"。但这有个致命问题：被跳过的操作可能包含用户以为已经写入成功的数据，一旦静默跳过，用户永远不知道自己丢了什么。更糟的是，损坏可能不止一条——文件尾部的截断会让"看起来完整"的记录实际上少了一半字段。

ES 的选择恰恰相反：任何校验失败都抛 `TranslogCorruptedException`，让分片加载失败，而不是猜一个起点继续。这个异常会一路冒泡到分片恢复层，最终让分片不可用、由集群重新分配或运维介入。理解这条路径，就理解了 ES 在 durability 上最核心的一条原则——**宁可显式失败，不可静默丢数据**。损坏处理不是"修复算法"，而是一整套"在哪校验、失败往哪冒泡、谁来兜底重建"的协议：从文件头、检查点、每条记录的校验和，到恢复层的丢弃索引从头来过，每一层都有明确职责。

这一页把校验失败的所有分支、损坏与完好分片的状态差异、以及校验器逐条扫描记录的真实轨迹逐一拆开。

<figure class="wiki-viz" data-viz="es-corrupt-verify-branch" data-kind="flow-chart" data-title="校验失败的分支路径"></figure>

## 一句话职责

Translog 损坏处理是在恢复读取的每一层（文件头、检查点、记录长度、记录校验和、term 一致性）做校验，任何失败都抛 `TranslogCorruptedException` 让分片拒绝加载，由恢复层丢弃可疑索引并从头重建，绝不跳过损坏数据继续服务。

## 机制是什么

### 一个异常类型贯穿所有校验点

`TranslogCorruptedException` 继承 `ElasticsearchException`，有三个构造器（source+details、source+cause、source+details+cause），`corruptedMessage` 统一生成消息："translog from source [...] is corrupted"，有 details 就追加。所有校验点——无论坏在文件头、检查点还是某条记录——都归一到这一个类型。好处是上层只需捕获一种异常：engine 层 `catch (IOException | TranslogCorruptedException)` 就能覆盖所有损坏情况，不必为每种损坏写分支。另有 `TruncatedTranslogException` 继承它，专用于"记录被截断"这类损坏，但它仍是同一继承树，冒泡路径一致。

### 校验发生在读取路径的多个点

损坏检测不是一次性的"打开文件扫一遍"，而是分散在实际读取的每一步。`TranslogHeader.read` 校验文件头；`Checkpoint.read` 先 `checksumEntireFile` 再 `checkHeader`；`BaseTranslogReader.readSize` 校验记录长度合法；`checksummedStream` 用 `BufferedChecksumStreamInput` 在建流时校验每条记录的 CRC；`read`/`readRecord` 校验 term 不新于文件头。每一层只管自己能证明的东西，合起来构成"读到的每条记录都完整且属于正确的 translog"的证据链。

### 先校验和、后解析是关键顺序

`Checkpoint.read` 的注释写得极清楚："We checksum the entire file before we even go and parse it. If it's corrupted we barf right here." 它先把整个文件读进 `ByteArrayIndexInput`，`CodecUtil.checksumEntireFile` 验证完才 `checkHeader` 解析版本。`TranslogHeader.read` 同样在读完 UUID、primary term 后先 `Translog.verifyChecksum(in)`，然后才比较 UUID——注释说"verify UUID only after checksum, to ensure that UUID is not corrupted"。这个顺序防止把损坏字节当成有效字段解析：若先解析后校验，一个坏的 UUID 长度可能让程序读出越界数据甚至误判为合法。

### 显式失败 vs 猜测恢复的取舍

损坏时"跳过继续"看似更可用，实则把数据丢失变成静默的。ES 的原则在代码里反复出现：检查点损坏抛异常、header 损坏抛异常、记录越界抛异常、UUID 不匹配抛异常。唯一一处宽容是 `IndexShard` 恢复本地 translog 时，对 `LOCAL_TRANSLOG_RECOVERY` 且 HTTP 状态为 `BAD_REQUEST` 的异常（主要是 `MapperParsingException`、xcontent 解析失败）记一句"ignoring recovery of a corrupt translog entry"后跳过——但源码的 TODO 明确写着"Don't enable this leniency unless users explicitly opt-in"，说明这是已知的技术债而非设计推荐。默认行为仍是显式失败。

### 恢复层的兜底：丢弃索引、从头恢复

校验失败最终由 recovery 层兜底。`PeerRecoveryTargetService` 在判断目标分片可晋升为主分片时，读全局检查点并检查与 Lucene 提交的一致性；若抛 `IOException | TranslogCorruptedException`，就调 `logGlobalCheckpointWarning` 记警告，然后把 `metadataSnapshot` 设为 `Store.MetadataSnapshot.EMPTY`、`startingSeqNo` 设为 `UNASSIGNED_SEQ_NO`——这意味着"丢弃本地 Lucene 索引，从空洞开始做一次完整的 peer recovery"。宁可从头复制一遍数据，也不带着可疑的本地状态继续。这是损坏处理的最外层安全网。

### 修复是显式的管理命令

`TruncateTranslogAction` 提供显式修复路径：`isTranslogClean` 用 `Translog.readGlobalCheckpoint` 加完整快照遍历（`while (snapshot.next() != null)`）确认 translog 能被从头到尾读完，只有干净才保留；否则删除所有 translog 文件、原子创建空 checkpoint 与空 translog、fsync 目录。这是 `elasticsearch-shard` 工具的 `remove-corrupted-segment-data / truncate-translog` 逻辑。修复不是自动发生的——它要求运维明确执行，因为截断 translog 意味着丢弃未固化的数据，这个决定必须由人做。

<figure class="wiki-viz" data-viz="es-corrupt-shard-state" data-kind="state-diff" data-title="损坏与完好 translog 的分片状态"></figure>

## 数据结构长什么样

损坏处理涉及的数据结构不是新类型，而是既有格式里那些"能被校验的字段"与"表达后果的状态字段"。理解它们，才能知道每一道校验在证明什么、失败后上层拿到什么。这一节把异常消息、文件头、检查点、记录与恢复兜底状态逐一摊开。

### 异常携带的上下文

`TranslogCorruptedException` 的 `source` 通常是文件路径，`details` 是具体原因。各类损坏的 details 都不一样："translog header corrupted"、"UUID length can't be larger than the translog"、"UUID length must be positive"、"translog header truncated"、"expected shard UUID ... but got: ... this translog file belongs to a different translog"、"operation size is corrupted must be [0..maxSize]"、"records's term is newer than translog header term"、"translog truncated"、"translog file doesn't exist with generation ... translog ids must be consecutive"。这些细节直接写进异常消息，运维从日志就能定位是哪种损坏，不必源码级调试。

### 文件头里的校验字段

`TranslogHeader.read` 读的文件头包含：codec 魔数与版本（`CodecUtil.checkHeader`，要求恰好 `VERSION_PRIMARY_TERM`）、4 字节 UUID 长度、UUID 字节、8 字节 primary term、以及 4 字节 CRC 校验和。`headerSizeInBytes` 把这些字段宽度相加算出头尺寸（版本 ≥ `VERSION_PRIMARY_TERM` 时含 Long.BYTES + Integer.BYTES）。读完校验和后 `assert channel.position() == headerSizeInBytes`，证明头被完整读取——一个断言把"读了多少"与"应该读多少"对齐。

### 检查点的校验范围

检查点文件小于一个磁盘块，可以原子写。`Checkpoint.read` 对整文件做 `checksumEntireFile`，再 `checkHeader` 验版本（接受 `VERSION_LUCENE_8 = 3` 与 `CURRENT_VERSION = 4`），最后按版本分派解析。捕获的损坏类型有四类：`CorruptIndexException`（校验和/格式错）、`NoSuchFileException`（文件缺失）、`IndexFormatTooOldException`、`IndexFormatTooNewException`，统一转成 `TranslogCorruptedException`。注意"文件不存在"也算损坏——恢复时缺一个 translog 文件与读到一个坏文件同样危险，不能默默跳过。

### 记录级的两道校验

每条记录的读取有长度与内容两道校验。`readSize` 读出 4 字节的操作大小，加 4 得到含长度字段本身的总长 `size`，与 `maxSize = sizeInBytes() - position` 比较：若 `size < 0 || size > maxSize`，抛"operation size is corrupted"。通过后才用 `checksummedStream` 建一个 `BufferedChecksumStreamInput` 读实际内容——CRC 校验在读完 stream 时由 `readRecord` 内部完成（校验和不匹配由 Lucene 的 checksum stream 抛异常）。两道校验分别挡住"长度字段坏"与"内容字节坏"。

### term 一致性字段

每条记录带 `primaryTerm()`，文件头也带 primary term。`BaseTranslogReader.read` 与 `readRecord` 都校验：若记录的 term 大于文件头的 term，且文件头 term 不是 `UNASSIGNED_PRIMARY_TERM`，抛"term is newer than translog header term"。这挡住"把别的 term 的记录塞进这个文件"的损坏——可能是文件被错配、也可能是写串了代。用文件边界加 term 校验双层保证，恢复时不需要信任记录自己声明的 term。

### 恢复层的安全网状态

`PeerRecoveryTargetService` 用两个字段表达"放弃本地状态"：`metadataSnapshot = Store.MetadataSnapshot.EMPTY` 与 `startingSeqNo = UNASSIGNED_SEQ_NO`。前者让后续的段复用判断得不到任何可复用段，后者让恢复范围从"一切都要"开始。这两步不是删文件，而是告诉恢复编排层"不要相信本地的 Lucene 索引与 translog 对应关系，走完整复制路径"。损坏的物理文件仍在磁盘上，由后续流程或运维决定如何处理。

<figure class="wiki-viz" data-viz="es-corrupt-scan-trace" data-kind="trace-path" data-title="校验器逐条扫描记录的轨迹"></figure>

## 怎么实现的

### 第一步：恢复入口先读检查点

`Translog` 构造与恢复入口先调 `readCheckpoint(location)`，再经 `readCheckpoint(location, expectedUuid)` 打开 checks point 对应的 tlog 文件、用 `TranslogHeader.read` 校验 UUID——确保检查点与目标 translog 配套。若这一步抛损坏异常，`recoverFromFiles` 还没开始，分片加载直接失败。`readGlobalCheckpoint(location, expectedUuid)` 是只读入口，recovery 用它取全局检查点并顺带校验 UUID，损坏同样冒泡。

### 第二步：逐代打开 reader 时校验存在性与一致性

`recoverFromFiles` 从当前代往下遍历到最小恢复代：当前代用传入检查点，老代读各自的 `translog-{gen}.ckp`。若 `openReader` 抛 `NoSuchFileException`，包装成 `TranslogCorruptedException`，details 写明"translog file doesn't exist with generation: i ... translog ids must be consecutive"——代号必须连续，缺一个就是损坏。若发现 `translog-{gen}.ckp` 已存在但内容与算出的检查点逐字段不等（`checkpoint.equals(checkpointFromDisk) == false`），抛"checkpoint file ... already exists but has corrupted content"。每代 reader 都经 `TranslogHeader.read` 校验头，损坏立即中断。

### 第三步：打开 reader 时校验文件头

`TranslogHeader.read` 走一条完整的校验链：`readHeaderVersion` 用 `CodecUtil.checkHeader` 验魔数与版本，捕获 `CorruptIndexException | IndexFormatTooOldException | IndexFormatTooNewException` 转成"translog header corrupted"；读 UUID 长度时越界或为负抛专门消息；用 `BufferedChecksumStreamInput` 读完头后 `Translog.verifyChecksum(in)` 验 CRC；`EOFException` 转成"translog header truncated"；最后比较 UUID，不匹配抛"belongs to a different translog"。任何一步失败，reader 打不开，分片加载失败。

### 第四步：扫描记录时逐条校验

`TranslogSnapshot.next()` 循环调 `nextOperation()`：先 `readSize` 读长度并校验范围，再 `checksummedStream` 建带 CRC 的流，`readRecord` 解析并校验和，`read`/`readRecord` 校验 term 不新于文件头。`readBytes` 若遇 `EOFException` 抛"translog truncated"——读到文件尾却还期待更多字节，说明文件被截断。批次记录 `IndexOperationBatch.TranslogRecord` 会 `explode()` 成多条操作放进 `pendingExploded` 队列，逐条 emit；损坏检测对每条都生效。

### 第五步：异常冒泡到 engine 与 shard

损坏异常沿调用栈冒泡：`InternalEngine` 在恢复 translog 时 `catch (IOException | TranslogCorruptedException)`，触发 engine 失败；`IndexShard` 的本地恢复路径默认重抛，仅在 `LOCAL_TRANSLOG_RECOVERY` 且 `BAD_REQUEST` 时记日志跳过（并标注 TODO 要改成 opt-in）。`PeerRecoveryTargetService` 在 peer recovery 的读全局检查点阶段捕获，走"丢弃索引从头恢复"的兜底。分层捕获让每层的反应匹配自己的职责：engine 让分片失败，recovery 决定重建范围。

### 第六步：显式修复命令的完整检查

`TruncateTranslogAction.isTranslogClean` 不只看头或检查点，而是构造一个完整 `Translog`、`newSnapshot(0, Long.MAX_VALUE)`，用 `while (snapshot.next() != null)` 遍历整个快照——只有每条记录都能被成功读出（包括所有 CRC 与 term 校验）才返回 true，遍历中抛任何异常都判为不干净。不干净时修复流程删除所有 translog 文件，原子创建新的空 checkpoint 与空 translog，并 fsync 目录。这个"全量遍历才算干净"的设计让修复命令不会留下半损坏的文件。

## 一次操作里数据怎么变

跟踪一次损坏文件从被发现到被处置的全过程。

| 步 | 输入 | 校验动作 | 结果 |
|---|---|---|---|
| 0 | 分片重启，目录里有损坏 tlog | `readCheckpoint` 读当前检查点 | 检查点自身先过 CRC 与版本 |
| 1 | 检查点指向代号 N | `TranslogHeader.read` 校验 N 的文件头 | 头坏→"header corrupted"，立即失败 |
| 2 | 头完好，扫描记录 | `readSize` 校验长度范围 | 越界→"operation size corrupted" |
| 3 | 长度合法，读内容 | `checksummedStream` + `readRecord` 校验 CRC | 校验错→损坏异常 |
| 4 | 内容完好，校验 term | 记录 term ≤ 文件头 term？ | 越界→"term newer than header" |
| 5 | 任一处失败 | 异常冒泡到 engine / recovery | 分片加载失败 |
| 6 | recovery 兜底 | `metadataSnapshot = EMPTY` | 丢弃本地索引，从头 peer recovery |

### 为什么"跳过坏记录"不可取

假设跳过一条坏记录继续重放。这条记录可能是某个文档的更新，后续记录依赖它建立了版本链；跳过它，后续操作会在错误的基础上应用，产生"看起来成功但状态错误"的数据。更糟的是用户收到写入成功的确认，却永远不知道数据丢了。ES 用显式失败把问题暴露出来：分片不可用会被监控发现、集群会重新分配、运维能介入；静默跳过则把损坏变成隐形的数据错误。这是 durability 系统里"fail fast"优于"best effort"的经典案例。

### 校验顺序如何防止误判

`Checkpoint.read` 与 `TranslogHeader.read` 都遵循"先完整性校验、后语义解析"。若顺序颠倒，一个损坏的 UUID 长度字段可能被读成一个合法的大数，程序为它分配缓冲区或读越界；一个损坏的 version 字段可能被当成支持的版本继续解析。先 CRC 后解析保证"进入解析的字节一定是写下去的原样字节"，把损坏的破坏力限制在"抛异常"而不是"误判为合法值"。这也是检查点文件要做成小于一个磁盘块、能原子写的原因——这两条配合，让"半写"状态在 CRC 这一层就被挡住。

### 缺失文件为何等同损坏

`recoverFromFiles` 遇到 `NoSuchFileException` 时不跳过而抛损坏，details 强调"translog ids must be consecutive"。因为代号是一个连续序列，缺一代意味着中间那批操作没有任何地方可恢复；默默跳过就会丢掉那段数据。这与检查点文件缺失（也转损坏异常）是同一逻辑：在 durability 路径上，"没有这个文件"和"这个文件是坏的"后果一样——都无法证明数据完整，因此都显式失败。

### recovery 兜底为何丢弃整个索引

有人会问：既然只是 translog 坏了，为什么要丢弃 Lucene 索引？因为 translog 与提交点是一对配套状态：提交点记录了"哪些操作已固化"，translog 记录了"固化之后还有哪些操作"。若 translog 损坏，就无法确定提交点与 translog 的对应关系是否可信——也许提交点本身引用的段已被破坏。保守做法是全部不信，从头做一次 peer recovery 从主分片复制完整数据。代价是一次全量复制，换来"绝不带着可疑状态继续"。

### leniency 分支为什么是技术债

`IndexShard` 对 `LOCAL_TRANSLOG_RECOVERY` 且 `BAD_REQUEST` 的异常（主要是 xcontent/mapper 解析失败）记日志跳过。这看似与"显式失败"矛盾，实则有区别：这类异常说明操作本身格式无法解析，而非存储介质损坏——重放它注定失败，跳过不会引入状态不一致（它从未被应用）。但源码 TODO 明确说"Don't enable this leniency unless users explicitly opt-in"，说明作者认为默认就该严格，宽容要用户主动选。这条边界值得记住：损坏（数据不可信）与坏请求（数据无法解析）是两类问题。

## 关键取舍

### 显式失败 vs 跳过继续

选择抛 `TranslogCorruptedException` 让分片加载失败，而不是跳过坏记录。好处是绝不静默丢数据、问题立刻可见；代价是分片暂时不可用、需要恢复或运维介入。durability 路径上"fail fast"一贯优先于"best effort"。

### 先校验和后解析 vs 先解析后校验

`checksumEntireFile` / `verifyChecksum` 都在解析字段之前跑。好处是坏字节不会被误判为合法值；代价是多一次全文件（或小文件）扫描——但检查点小于一个磁盘块，头只有几十字节，这个代价可以忽略。

### 缺失文件等同损坏 vs 当作空文件

缺一代 translog 或检查点文件都抛损坏，而不当作"没有数据"。好处代号连续性被强制，不会静默丢一段；代价是误删文件也会让分片起不来——但这正是想要的行为，误删与损坏后果相同。

### 全量遍历才算干净 vs 抽检

`isTranslogClean` 遍历整个快照才判定干净。好处是不留半损坏文件；代价是修复命令要读完整个 translog——但这是低频管理操作，值得用时间换正确。

## 边界与常见误解

**误解一：以为损坏会被自动修复后继续。** 不会。校验失败抛 `TranslogCorruptedException`，分片加载失败；修复要靠显式的 `TruncateTranslogAction` 管理命令。

**误解二：以为只有 CRC 一种校验。** 还有文件头 magic/version、UUID 匹配、记录长度范围、term 一致性、文件存在性与代号连续性、检查点逐字段一致性——多层校验。

**误解三：以为先解析字段再校验和。** 顺序相反：`checksumEntireFile` / `verifyChecksum` 先完整性校验，再解析，防止坏字节被误判为合法值。

**误解四：以为缺一个 translog 文件可以跳过。** 抛"translog ids must be consecutive"，代号必须连续，缺代等同损坏。

**误解五：以为 `TruncatedTranslogException` 是独立异常树。** 它继承 `TranslogCorruptedException`，冒泡路径与普通损坏完全一致，上层只需捕获一种类型。

**误解六：以为 term 校验可有可无。** 记录 term 大于文件头 term（且头 term 非 UNASSIGNED）就抛损坏，防止错代记录混入。

**误解七：以为恢复层只跳过坏的那一段。** `PeerRecoveryTargetService` 把 `metadataSnapshot` 设为 `EMPTY`、`startingSeqNo` 设为 `UNASSIGNED`，丢弃整个本地索引从头恢复，不是局部跳过。

**误解八：以为 `IndexShard` 的 leniency 是默认推荐行为。** 它只对 `LOCAL_TRANSLOG_RECOVERY` + `BAD_REQUEST` 生效，且源码 TODO 写明要改成 opt-in，默认仍是严格失败。

**误解九：以为修复命令抽检几行就够。** `isTranslogClean` 用 `while (snapshot.next() != null)` 遍历整个快照，任一条损坏都判不干净。

**误解十：以为 UUID 不匹配只是警告。** 它是 `TranslogCorruptedException`，details 写明"this translog file belongs to a different translog"，直接拒绝加载——防止读到别的索引的日志。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/translog/TranslogCorruptedException.java` | `TranslogCorruptedException` / `corruptedMessage` | 统一损坏异常与消息格式 |
| `server/src/main/java/org/elasticsearch/index/translog/TranslogHeader.java` | `TranslogHeader.read` / `readHeaderVersion` / `verifyChecksum` | 文件头、版本、UUID 与 CRC 校验 |
| `server/src/main/java/org/elasticsearch/index/translog/BaseTranslogReader.java` | `readSize` / `read` / `readRecord` | 记录长度、内容 CRC 与 term 校验 |
| `server/src/main/java/org/elasticsearch/index/translog/Checkpoint.java` | `read` / `checksumEntireFile` | 检查点整文件校验与版本兼容 |
| `server/src/main/java/org/elasticsearch/index/translog/Translog.java` | `recoverFromFiles` / `readCheckpoint` | 代号连续性、检查点一致性校验 |
| `server/src/main/java/org/elasticsearch/indices/recovery/PeerRecoveryTargetService.java` | `logGlobalCheckpointWarning` / `readGlobalCheckpointForRecovery` | 损坏时丢弃索引从头恢复 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`TranslogCorruptedException`、`TranslogHeader.read` 与 `TruncateTranslogAction` 的源码出处。
- [Elasticsearch translog 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-translog.html)：日志损坏与恢复语义的官方说明。
- [Elasticsearch 分片恢复文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/recovery.html)：peer recovery 在损坏时的兜底行为。

## 与主核 / AI 的关系

主核 WAL 靠 CRC 与显式的损坏状态处理坏记录，ES 把这套做法铺满整个读取路径。五条可迁移经验：

1. **统一损坏异常类型。** 所有校验点归到 `TranslogCorruptedException`，上层一处捕获，消息里带 source 与 details。
2. **完整性校验先于语义解析。** `checksumEntireFile` / `verifyChecksum` 先跑，坏字节不会被当合法值。
3. **缺失等同损坏。** 缺文件/缺代号不跳过，用"must be consecutive"强制连续性，避免静默丢段。
4. **显式失败优于猜测恢复。** 分片加载失败让问题可见；恢复层用 `EMPTY` 快照从头重建，宁可全量复制。
5. **修复要显式且全量。** `isTranslogClean` 遍历整个快照才判干净，截断由运维决定，不自动发生。
