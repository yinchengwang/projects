---
project: opensearch
feature: translog-corruption-handling
title: Translog 损坏处理：校验失败就拒绝加载分片，绝不静默丢数据
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/translog/TranslogCorruptedException.java
    symbols: [TranslogCorruptedException, corruptedMessage]
  - path: server/src/main/java/org/opensearch/index/translog/Checkpoint.java
    symbols: [read, checksumEntireFile, checkHeader, TranslogCorruptedException]
  - path: server/src/main/java/org/opensearch/index/translog/Translog.java
    symbols: [verifyChecksum, readOperation, readOperations, recoverFromFiles, readGlobalCheckpoint, readCheckpoint]
  - path: server/src/main/java/org/opensearch/index/translog/BaseTranslogReader.java
    symbols: [readSize, read, getPrimaryTerm]
  - path: server/src/main/java/org/opensearch/index/translog/TranslogHeader.java
    symbols: [read, readHeaderVersion, getTranslogUUID]
  - path: server/src/main/java/org/opensearch/index/shard/IndexShard.java
    symbols: [failShard, discardCorruptLocalRemoteTranslog, isTranslogBackedByRemoteStore]
---

# Translog 损坏处理：校验失败就拒绝加载分片，绝不静默丢数据

## 先讲个场景

节点重启，分片开始恢复。它读出 `translog.ckp`，发现校验和不对；或者检查点没问题，但某个 translog 文件里的一条操作 checksum 与算出来的不一致；再或者操作里带着一个比文件头还高的 primary term。这些都是"数据已经不是写入时的样子"的信号——可能是磁盘位翻转、写一半断电、文件被误改，也可能是拿错了别的分片的日志。面对损坏，OpenSearch 只有一条原则：**抛 `TranslogCorruptedException`，让分片加载失败，而不是跳过坏记录继续恢复**。因为跳过一条操作意味着静默丢掉一次写，用户会以为数据还在，查询却永远找不到——这比"分片暂时不可用"糟糕得多。

这一页把散落在多个类里的损坏检测点串成一条链：检查点文件的全文件校验、文件头的 codec 与 UUID 校验、每条操作帧的 checksum、序号/任期的一致性断言，以及恢复入口拿到异常后的处理（分片失败、远端存储场景下丢弃本地缓存重试）。三张图分别看校验失败的分支、损坏与完好时分片状态的差别，以及校验器扫描一条记录的轨迹。

<figure class="wiki-viz" data-viz="os-tlog-corrupt-verify-branches" data-kind="flow-chart" data-title="校验失败的各个分支"></figure>

## 一句话职责

在恢复读到的每一个环节（检查点、文件头、操作帧、任期）做校验，一旦发现损坏就抛 TranslogCorruptedException 让分片拒绝加载，而不是跳过坏数据。

## 机制是什么

`TranslogCorruptedException` 是损坏信号的统一载体。它继承 `OpenSearchException`，有三个构造路径：`(source, details)`、`(source, cause)`、`(source, details, cause)`。`corruptedMessage` 把所有消息统一成 "translog from source [xxx] is corrupted" 加可选细节——这在运维日志里是一个可搜索的固定前缀，看到它就知道是 translog 损坏而不是普通 IO 错误。它还有一个从 `StreamInput` 反序列化的构造，说明这个异常可以跨节点传播——副本节点恢复失败时能把损坏原因传回协调者。

检测点分布在五层。第一层是**检查点文件**：`Checkpoint.read` 打开 `NIOFSDirectory` 后第一件事是 `CodecUtil.checksumEntireFile(indexInput)`，对整个文件做校验和，坏了当场抛异常；然后 `checkHeader` 验 codec 与版本（`VERSION_LUCENE_BIG_ENDIAN=3` 到 `CURRENT_VERSION=4`），`CorruptIndexException`、`NoSuchFileException`、`IndexFormatTooOldException`、`IndexFormatTooNewException` 全被包装成 `TranslogCorruptedException`。第二层是**文件头**：`TranslogHeader.readHeaderVersion` 用 `CodecUtil.checkHeader` 验 codec，坏头抛损坏异常；`tryReportOldVersionError` 识别 1.x/2.x 旧格式并给出明确报错；`read(path, channel)` 还检查 UUID 长度必须为正、不能大于文件大小，`read(expectedTranslogUUID, path, channel)` 进一步比对 UUID 是否与 Lucene 提交点记录的一致——拿错日志直接判损坏。

第三层是**操作帧的 checksum**。写入侧 `writeOperationNoSize` 先 `resetDigest()`，序列化操作，再 `out.writeInt((int) out.getChecksum())`——每帧尾部带一个 4 字节校验和，长度前缀本身不计入校验（读侧先 `resetDigest`）。读取侧 `readOperation` 读出 `opSize`，小于 4 就抛"operation size must be at least 4"；若流支持 mark，先跳过 `opSize-4` 调 `verifyChecksum` 快速验一遍再 reset 回来解析，解析完再验一次。`verifyChecksum` 比较 `in.getChecksum()` 与读出的 4 字节，不等就抛 `TranslogCorruptedException`，消息带上 expected 与 got 的十六进制值。`EOFException` 被转成 `TruncatedTranslogException`（它继承 `TranslogCorruptedException`），消息写明"reached premature end of file, translog is truncated"。

第四层是**操作长度与位置的边界**。`BaseTranslogReader.readSize` 从磁盘读出 4 字节长度，加上 4 字节本身得 `size`，再算 `maxSize = sizeInBytes() - position`；若 `size < 0 || size > maxSize`，抛"operation size is corrupted must be [0..maxSize] but was: size"。这是防止损坏的长度字段导致越界读取或分配巨大缓冲。第五层是**任期 fencing**：`BaseTranslogReader.read` 解析出操作后，若 `op.primaryTerm() > getPrimaryTerm()` 且文件头 term 不是未分配值，抛"operation's term is newer than translog header term"——更高任期的操作出现在旧任期的文件里，说明文件配错或被篡改。

<figure class="wiki-viz" data-viz="os-tlog-corrupt-shard-states" data-kind="state-diff" data-title="损坏与完好 translog 的分片状态差别"></figure>

## 数据结构长什么样

### 异常家族

| 异常 | 触发点 | 语义 |
|---|---|---|
| `TranslogCorruptedException` | 检查点、文件头、checksum、term 不一致 | 通用损坏，统一前缀 "is corrupted" |
| `TruncatedTranslogException` | `readOperation` 捕获 EOFException | 帧被截断，是损坏的子类 |
| `TranslogException` | 轮转/同步失败等 | 操作失败，不等于数据损坏 |

这个分层很重要：只有前两种让分片拒载，`TranslogException` 更多是"这次操作没成功"的信号。`discardCorruptLocalRemoteTranslog` 只 `unwrap` `TranslogCorruptedException`，不会误删因为普通 IO 失败而报错的本地 translog。

### 检查点读取的校验顺序

`Checkpoint.read` 的步骤严格排序：先 `checksumEntireFile`（全文件），再 `checkHeader`（codec + 版本），再按版本分派解析，最后 `assert indexInput.length() == V4_FILE_SIZE`。校验在解析之前，是因为损坏字节若先被当成数值参与判断，错误会以更难追踪的形式扩散——比如一个被改坏的 `offset` 可能指向文件之外，后续读取会抛出看似无关的越界异常。先校验让根因一目了然。

### 文件头里的身份校验

`TranslogHeader` 持有 `translogUUID` 与 `primaryTerm`。`read(path, channel)` 读 codec 头、UUID 长度、UUID 字节、term、校验和，任何一步异常都包装成损坏。UUID 校验放在 checksum 之后——源码注释写明"verify UUID only after checksum, to ensure that UUID is not corrupted"，必须先确认字节没坏，比对 UUID 才有意义。`Translog.readCheckpoint(location, expectedUUID)` 在读检查点后打开 `checkpoint.generation` 对应的文件头，把 Lucene 提交点里的 UUID 传进去比对——检查点合法但指向一个 UUID 不符的文件，同样判损坏。

### 每帧的字节布局与 checksum

`writeOperationNoSize` 写出的帧是：`[4 字节长度][操作体][4 字节 checksum]`。长度是操作体字节数，不含长度自身、含 checksum；`readSize` 读到的长度加 4 才是整帧大小。checksum 用 `BufferedChecksumStreamOutput` 的 CRC 类摘要，在 `resetDigest()` 之后只对操作体计算——长度前缀被显式排除（`readOperation` 里 `in.resetDigest()` 的注释："size is not part of the checksum"）。读侧 mark-supported 时先跳到 checksum 处验一遍再 reset 回来解析，是为了在反序列化之前就拦下坏帧，避免坏字节流进对象构造器。

### 恢复入口的几个快照

分片恢复前会读两个快照：`Translog.readGlobalCheckpoint(path, translogUUID)` 与 `Translog.readMinTranslogGeneration(path, translogUUID)`。两者都走 `readCheckpoint(location, expectedUUID)`——先读检查点再验文件头 UUID。若检查点损坏或 UUID 不符，异常向上抛，`IndexShard.recoverLocallyUpToGlobalCheckpoint` 捕获后记 debug 日志并返回 `UNASSIGNED_SEQ_NO`（"skip local recovery as failed to find the safe commit"），把恢复交给更保守的路径。**注意这里不是静默吞掉**——它只是放弃"本地恢复到全局检查点"这条捷径，后续仍会走完整的 peer recovery。

### 分片状态的两条路

损坏发生在本地 translog 且没有远端副本时，`LocalTranslog` 构造失败，分片无法进入 POST_RECOVERY；`IndexShard` 在 PEER 恢复路径的 catch 里 `failShard("corrupted preexisting index", e)` 并回调 `RecoveryFailedException`。损坏发生在远端存储分片时走 `discardCorruptLocalRemoteTranslog`：它先判断 `isTranslogBackedByRemoteStore()` 且异常链里确实有 `TranslogCorruptedException`，才 `IOUtils.rm(translogLocation)` 删掉本地缓存目录，让下一次恢复从远端重新下载。注释写明只有远端持有完好副本时才能这么做——普通分片的本地 translog 是唯一副本，删了就是真丢数据。

<figure class="wiki-viz" data-viz="os-tlog-corrupt-scan-trace" data-kind="trace-path" data-title="校验器扫描一条记录的轨迹"></figure>

## 怎么实现的

### 从检查点入口开始的连锁校验

`LocalTranslog` 构造函数第一步 `readCheckpoint(location)`。若检查点文件校验失败，`Checkpoint.read` 抛 `TranslogCorruptedException`，构造直接失败——不会带着可疑偏移去打开任何 tlog 文件。若检查点合法，接着处理"未提交下一代"的清理，再 `recoverFromFiles(checkpoint)`：从当前代反向遍历，每代用 `Checkpoint.read` 读自己的冻结副本（同样全文件校验 + 头校验），`openReader` 打开时 `TranslogReader.open(channel, path, checkpoint, translogUUID)` 内部会读文件头并比对 UUID。任何一环抛异常，构造失败，分片拒载。

### 连续性检查也是损坏检测

`recoverFromFiles` 在反向遍历时，若 `translog-${i}.tlog` 不存在就抛 `TranslogCorruptedException`，消息里强调"translog ids must be consecutive"。缺文件本身不一定是位翻转——可能是清理顺序出错或文件被人为删除——但对恢复而言后果一样：日志链断了，不能假装后面的操作都在。此外它断言 `reader.getPrimaryTerm() <= primaryTermSupplier.getAsLong()`（代号越高 term 不能倒退），并比对当前代冻结副本与活检查点的 `equals`——不一致就抛"checkpoint file already exists but has corrupted content: expected X but got Y"。这三类检查把"文件缺失""任期倒退""双份检查点不一致"都收进同一个损坏出口。

### 逐条读取的 checksum 流程

恢复真正重放时，`InternalEngine.applyTranslogOperation` → `translogManager` 读出每条 `Operation`。`Translog.readOperation(BufferedChecksumStreamInput)` 是核心：读 4 字节长度 → 校验长度 ≥ 4 → `resetDigest()` → 若 mark-supported 则 mark、skip 到 checksum、`verifyChecksum`、reset → `Translog.Operation.readOperation(in)` 反序列化 → 再 `verifyChecksum(in)`。两次校验中第一次是提前拦截（坏帧不进对象构造），第二次是最终确认（解析过程本身没改动字节）。`verifyChecksum` 把期望值与实际值都输出成十六进制，日志里能直接比对。

### 截断与坏长度的分流

`EOFException` 转成 `TruncatedTranslogException`，消息区分于"checksum 错"——前者是文件写到一半，后者是字节被改。运维从异常类型就能判断根因方向。`readSize` 的长度越界是第三种：`size > maxSize` 说明长度字段本身坏了，可能是位翻转落在长度的高字节上。三种都被归到损坏家族，但细节消息不同，方便排查。

### 任期异常的语义

`BaseTranslogReader.read` 里的 term 检查防的是"文件配错"而非"字节坏掉"。一个 term=7 的操作出现在文件头 term=4 的日志里，字节 checksum 可能完全正确——它确实是某次合法写入，只是被写进了错误的文件。这种情况下 checksum 检查过不了关，必须由 term 比较拦下。这也是为什么轮转时任期变化必须换文件：同一个文件代里混两个任期，这条断言会在恢复时错误触发。`Translog.add` 里对称的 `operation.primaryTerm() > current.getPrimaryTerm()` 检查则在写入侧拦同类问题。

### 远端存储的特殊处理

`discardCorruptLocalRemoteTranslog(failure)` 被 `IndexShard` 在打开 translog 失败的 catch 里调用。它的守卫条件有两个：`isTranslogBackedByRemoteStore()` 为真（说明本地目录只是远端副本的缓存），以及 `ExceptionsHelper.unwrap(failure, TranslogCorruptedException.class) != null`（确实是损坏而非普通 IO 失败）。两个条件都满足才记 warn 日志并 `IOUtils.rm(translogLocation)`；`IOUtils.rm` 自己失败时作为 suppressed 加到原异常上。下次恢复因为本地目录不存在，会从远端完整下载——注释说明这正是"本地代被复用"优化引入前的无条件行为，现在只在证明本地副本错了才做。

### 不重试的边界

`index.allocation.max_retries` 限制了反复失败的分片被重新分配的次数。远端场景下若不丢弃坏缓存，每次恢复都会复用同样的字节、抛同样的异常、分片失败，直到超过重试上限变成未分配——注释明确写出这个后果，正是 `discardCorruptLocalRemoteTranslog` 存在的原因。本地场景没有可丢弃的副本，`failShard` 就是终点：分片保持失败状态，需要人工介入（从快照恢复、分配新的副本，或接受数据丢失后重建索引）。

### 校验和写入侧的配对

损坏检测要成立，写入侧必须诚实写 checksum。`Translog.writeOperationNoSize` 对操作体计算 CRC 并附在帧尾；`Checkpoint.createCheckpointBytes` 用 `CodecUtil.writeHeader` / `writeFooter` 给整文件加校验和；`TranslogHeader.write` 也 `out.writeInt((int) out.getChecksum())`。三处写入与三处读取严格配对。任何一处漏写都会让恢复时把合法数据误判为损坏——这也是为什么这些方法是 `static` 且集中管理，而不是散落在各调用点。

## 一次操作里数据怎么变

设想一个分片在第 5 代写了一条索引操作，帧长 120 字节，操作体 checksum 是 `0x7A3F91C2`。写入侧 `writeOperationNoSize` 先 `resetDigest()`，序列化 `Index(seqNo=220, primaryTerm=4, ...)`，`getChecksum()` 得到该值并写成尾部 4 字节。随后 `syncUpTo` 把帧刷盘、写检查点，检查点 offset 推进 120 字节，`numOps` 加一。

现在磁盘位翻转发生在操作体的某个字节上，但 checksum 字段本身没坏。节点重启恢复：检查点文件完好，`checksumEntireFile` 通过，`checkHeader` 通过，解析出 offset 与 generation=5。`recoverFromFiles` 打开 `translog-5.tlog`，`TranslogReader.open` 读文件头——codec、UUID、term 都正常。`readSize` 从位置读出 120，加 4 得 124，`maxSize` 更大，长度合法。`BufferedChecksumStreamInput` 读入 124 字节，若支持 mark，先 skip 到末尾读 checksum `0x7A3F91C2`，但此时 `getChecksum()` 算出来是 `0x7A3F91C3`（字节变了），`verifyChecksum` 抛 `TranslogCorruptedException("checksum verification failed - expected: 0x7A3F91c3, got: 0x7A3F91c2")`。注意 expected 是当前算出的、got 是文件里的——日志里两个值差一位。`LocalTranslog` 构造失败，分片不进入 POST_RECOVERY。

换一种损坏：位翻转落在长度字段上，读出 12 亿。`readSize` 算出 `size=1200000004 > maxSize`，抛"operation size is corrupted must be [0..4096] but was: 1200000004"——根本不会尝试分配缓冲。再换一种：操作体 checksum 完好，但操作里的 primaryTerm 是 7，而文件头 term=4。checksum 通过，`read` 里的 term 断言抛"operation's term is newer than translog header term; operation term[7], translog header term [4]"——拦下"合法字节写在错误文件"的情况。

看分片层后果。若这是普通分片，`recoverLocallyUpToGlobalCheckpoint` 调 `Translog.readGlobalCheckpoint`，`readCheckpoint(location, expectedUUID)` 里文件头校验失败抛异常，catch 记 debug 并返回 `UNASSIGNED_SEQ_NO`——放弃本地捷径。最终 `startRecovery` 的 PEER 分支若也失败，`failShard("corrupted preexisting index", e)` 被调，分片失败、不加载。用户查询这个分片会报错，而不是返回"少了一条"的结果。

若这是远端存储分分片，本地 `translog-5.tlog` 的 checksum 坏了：`discardCorruptLocalRemoteTranslog` 看到 `isTranslogBackedByRemoteStore()=true` 且异常链里有 `TranslogCorruptedException`，记一条 warn："local translog at [...] is corrupt; deleting it so that the next recovery downloads it from the remote store"，然后 `IOUtils.rm(translogLocation)`。下一次分配时本地目录为空，恢复从远端下载完好副本，分片正常起来——这是唯一一种"损坏后能自动恢复"的情形，前提是别处有可信副本。

最后看正常路径作为对照：所有帧 checksum 通过、term 不倒退、检查点与冻结副本一致、代号连续。`recoverFromFiles` 返回按代号递增排列的 reader 列表，`createWriter(generation+1, ...)` 开启新代，分片进入 POST_RECOVERY → STARTED。损坏检测的价值正是在这条正常路径的反面：任何一环出问题都停在门口，而不是让坏数据混进搜索结果。

## 关键取舍

第一组取舍是"跳过坏记录继续恢复 vs 整个分片拒载"。跳过能最大化可用性，但会让用户面对"查询不到明明写成功的数据"这种更隐蔽的错误。OpenSearch 选择拒载：分片不可用是显式的、可观测的、能触发告警的；静默丢数据是隐式的、无法自证的。这个取舍贯穿所有损坏检测点。

第二组取舍是"先校验再解析 vs 边解析边校验"。检查点文件先 `checksumEntireFile` 再解析，操作帧先 verify 再反序列化（mark-supported 时）。多做一次扫描的代价换来坏字节不进入对象构造，错误信息也更准确——"文件坏了"而不是"某个字段值不合理"。

第三组取舍是"本地损坏一律拒载 vs 远端场景丢弃缓存重试"。远端存储分片的本地 translog 只是缓存，别处有可信副本，所以删掉坏缓存再下载是安全的；本地分片的 translog 是唯一副本，删了就真丢了，只能拒载。守卫条件 `isTranslogBackedByRemoteStore()` 把两种情形区分开，避免"为了恢复可用性而丢数据"。

## 边界与常见误解

- **以为校验失败会跳过坏记录**：不会。所有检测点都抛 `TranslogCorruptedException` 或其子类，`LocalTranslog` 构造失败、分片拒载，不存在"跳过继续"的路径。

- **以为 checksum 覆盖整帧**：不是。`writeOperationNoSize` 先 `resetDigest()` 再算 checksum，长度前缀不计入；checksum 只覆盖操作体。读侧对应地先 `resetDigest()` 再验。

- **以为 `TruncatedTranslogException` 是另一类错误**：它继承 `TranslogCorruptedException`，只是把"文件截断"与"字节被改"区分开，便于排查，处理策略一致。

- **以为 term 不一致也是字节损坏**：不一定。term 检查拦的是"合法操作写进错误任期文件"——checksum 可能完全正确，这是文件配错而非位翻转。轮转时任期变化换文件正是为了不触发这条断言。

- **以为 `recoverLocallyUpToGlobalCheckpoint` 捕获异常是吞掉损坏**：不是。它只放弃"本地恢复到全局检查点"这条捷径，返回 `UNASSIGNED_SEQ_NO` 让恢复走更完整的路径；损坏仍会被后续入口重新发现并拒载。

- **以为远端分片损坏后本地删了就没事**：只有在远端持有完好副本时才安全。`discardCorruptLocalRemoteTranslog` 用 `isTranslogBackedByRemoteStore()` 守卫，普通分片不会删本地 translog——那是它唯一的副本。

- **以为分片失败后会自动无限重试**：不会。`index.allocation.max_retries` 限制重试次数；远端缓存丢弃能让重试有意义，本地损坏重试只会反复失败直到分片未分配。

## 源码落点

- `server/src/main/java/org/opensearch/index/translog/TranslogCorruptedException.java`：统一损坏异常与 `corruptedMessage` 固定前缀。
- `server/src/main/java/org/opensearch/index/translog/Checkpoint.java`：`read` 中 `checksumEntireFile` → `checkHeader` → 分版本解析的顺序。
- `server/src/main/java/org/opensearch/index/translog/Translog.java`：`verifyChecksum` / `readOperation` / `readOperations` / `recoverFromFiles` / `readGlobalCheckpoint`。
- `server/src/main/java/org/opensearch/index/translog/BaseTranslogReader.java`：`readSize` 的长度边界检查、`read` 的 term 检查。
- `server/src/main/java/org/opensearch/index/translog/TranslogHeader.java`：codec/版本/UUID/校验和校验与旧版本错误报告。
- `server/src/main/java/org/opensearch/index/shard/IndexShard.java`：`failShard`、`discardCorruptLocalRemoteTranslog`、`isTranslogBackedByRemoteStore` 的远端守卫。

## 参考

- [OpenSearch 官方文档：分片恢复与分配](https://opensearch.org/docs/latest/indexing/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)
- [Apache Lucene 官方文档：CodecUtil 与校验和](https://lucene.apache.org/core/)

## 与主核 / AI 的关系

损坏处理不参与打分，却是 AI 检索数据可信度的底线。向量段未 flush 时只存在于 translog 里，一次位翻转若被静默跳过，kNN 查询会永远少一条最近邻而没有任何报错——这种"安静的错误"对 RAG 答案质量是致命的。OpenSearch 选择在检查点、文件头、每帧 checksum、任期四个层面拦截，任何一层不通过就让分片拒载，把这个隐患变成显式告警。对向量场景还有一层含义：远端存储索引的本地 translog 只是缓存，损坏时靠 `discardCorruptLocalRemoteTranslog` 删缓存重新下载，向量不会丢；但纯本地索引的向量只能靠拒载暴露问题，运维需要从快照或源数据重建。理解这条边界，才能回答"为什么向量写成功了却查不到、节点还报分片失败"——不是向量索引坏了，而是保护机制在拒绝加载一份已经不可信的日志。
