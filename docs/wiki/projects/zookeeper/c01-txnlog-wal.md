---
project: zookeeper
feature: txnlog-wal
title: 事务日志追加与预分配
page_type: feature
schema_version: 1
refs:
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/persistence/FileTxnLog.java
    symbols: [FileTxnLog, append, commit, padFile, crcValue, TXNLOG_MAGIC, LOG_FILE_PREFIX, truncate]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/persistence/FilePadding.java
    symbols: [FilePadding, padFile, setCurrentSize, calculateFileSizeWithPadding]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/persistence/TxnLog.java
    symbols: [TxnLog, append, commit, iterator]
---
## 一句话职责

把已定序的事务按「魔数头 + CRC + 长度 + 字节」的记录格式追加进日志文件、按预分配块补齐空洞、并用一次 `force` 把一批记录刷成可恢复状态；它不负责快照，也不负责把日志回放进内存树。

## 机制是什么

**ZooKeeper 的日志格式只有一个文件头加一串同构记录**。文件头是 `FileHeader(TXNLOG_MAGIC, VERSION, dbId)`——`TXNLOG_MAGIC` 由 `ByteBuffer.wrap("ZKLG".getBytes()).getInt()` 算出（即 ASCII `ZKLG` 当作大端 int），`VERSION = 2`，`dbId` 是数据目录的随机标识。**`dbId` 的作用是拒绝「把别的集群的日志拷进来」**：加载时比对，不一致就报错而不是静默回放。

**每条记录是「CRC + 长度 + 序列化字节」三段**。写侧：`byte[] buf = request.getSerializeData()`，`Checksum crc = makeChecksumAlgorithm()`，`crc.update(buf, 0, buf.length)`，`oa.writeLong(crc.getValue(), "txnEntryCRC")`，再 `Util.writeTxnBytes(oa, buf)`。读侧对应 `ia.readLong("crcvalue")` + `Util.readTxnBytes(ia)` 再重算 CRC 比对。**「CRC 放在数据前面」而不是后面，是流式读的必然选择**：读方要先知道校验值才能判断后面读到的字节是否可信。

**记录没有「事务长度」以外的框架信息，也没有类型标签**——类型在序列化字节内部（`TxnHeader` 的 `type` 字段）。**这意味着日志格式的演进只能靠 `TxnHeader` 的字段演进，而不能像 LSM 引擎那样在记录头里加新标记位**。代价是兼容性靠 `VERSION` 一维控制，收益是每条记录只多 8 字节 CRC。

**预分配是整个设计的性能核心**。`FilePadding` 的 `preAllocSize` 默认 `65536 * 1024`（64 MB），可用 `zookeeper.preAllocSize`（单位 KB）覆盖。每次 append 前先 `fileSize = filePadding.padFile(fos.getChannel(), filePosition)`——**如果当前写入位置超出了已预分配的文件长度，就把文件一次性扩到下一个 64 MB 边界**。扩容用的是一个 `ByteBuffer.allocateDirect(1)` 的直接缓冲区 `fill`，通过定位到目标末端再写一个字节来「撑」文件。**在 ext4 这类支持稀疏文件的文件系统上，这一步几乎是 O(1) 的元数据操作**；这也是 ZooKeeper 敢用 64 MB 这么激进的预分配的原因。

**「预分配出来的空洞」必须能被读侧识别为 EOF**。这正是 `FileTxnIterator.next()` 里那句注释的意思：「Since we preallocate, we define EOF to be an...」——具体判据是 `bytes == null || bytes.length == 0` 就抛 `EOFException`。**于是一条被截断或未写完的记录不会变成「读出一个长度为零的怪事务」，而是干净地终止迭代并跳到下一个日志文件**。

**刷盘是「先 flush 全部 stream，再对每个 stream force」两段**。`commit()` 里第一段处理内存中的 `logStream`：`logStream.flush()`、`filePosition += unFlushedSize`、若超出预分配长度则把 `fileSize` 顶上去、`unFlushedSize = 0`；第二段遍历 `streamsToFlush` 里所有 `FileOutputStream`，逐个 `log.flush()` 并在 `forceSync` 为真时 `channel.force(false)`。**`forceSync` 默认开启**（`zookeeper.forceSync` 不等于 `no`），关掉它能大幅提速但会失去「回复即持久」的保证。

**fsync 慢会被显式告警并计数**。`syncElapsedMS > fsyncWarningThresholdMS` 时 `serverStats.incrementFsyncThresholdExceedCount()` 并打一条长日志，原文包含「which will adversely effect operation latency」——**这是 ZooKeeper 把「磁盘抖动」变成可观测事件的少数几处**，阈值来自 `fsync.warningthresholdms` 系统属性。

**截断是「定位到某 zxid 的开头、把文件截短、删掉后续日志文件」三步**。`truncate(zxid)` 用 `new FileTxnIterator(this.logDir, zxid)` 定位到该 zxid 所在记录的起始位置，`input.getPosition()` 拿偏移，`raf.setLength(pos)` 截短当前文件，再 `while (itr.goToNextLog())` 把后续日志文件逐个 `delete()`。**「截到记录边界而非字节边界」是关键**：`FileTxnIterator` 构造时已经越过所有 `zxid < 目标` 的记录，所以 `getPosition()` 恰好是下一条的开头。

## 怎么实现的

**append 的第一步是「没有流就开新文件」**。`logStream == null` 时：用 `Util.makeLogName(hdr.getZxid())` 造出文件名（实现是 `LOG_FILE_PREFIX + "." + Long.toHexString(zxid)`，即 `log.<hex>`），建 `FileOutputStream` 与 `BufferedOutputStream`，包成 `BinaryOutputArchive`，写 `FileHeader(TXNLOG_MAGIC, VERSION, dbId)`，`logStream.flush()`，再用 `oa.getDataSize()` 前后差值算出「这次头写了多少字节」加到 `filePosition`，`filePadding.setCurrentSize(filePosition)`，最后把裸 `fos` 加进 `streamsToFlush`。**「用 OutputArchive 的 dataSize 差值量实际写出字节」是这套代码里反复出现的技巧**——它避免手工维护「序列化后有几个字节」这种易错算术。

**append 里还有一条 zxid 单调性检查**：`if (hdr.getZxid() <= lastZxidSeen)` 只打 `LOG.warn`（原文 `Current zxid {} is <= {} for {}`），不阻断，但会把 `lastZxidSeen` 更新为新值。**「告警而不拒绝」的取舍是：日志的权威性来自写入顺序本身，拒绝写入会造成更严重的不可恢复**；这条 warn 的价值在于让「序列号倒退」这一异常在日志里留痕。

**每条记录的写入顺序是 CRC → 长度 → 原始字节**：`crc.update(buf, 0, buf.length)` 后 `oa.writeLong(crc.getValue(), "txnEntryCRC")`，再 `Util.writeTxnBytes(oa, buf)`。**注意 CRC 只覆盖 `buf`（事务体），不覆盖长度字段**——这意味着长度字段被篡改时不会触发 CRC 失败，而是会被 `Util.readTxnBytes` 读出一个错误的长度。**这是这个格式的一个已知弱点**：它假设长度字段不会独立损坏（同一磁盘块内的单比特错误会同时污染两者，多数情况下仍会被 CRC 抓到）。

**`unFlushedSize` 与 `filePosition` 的分离是「写进缓冲」与「写进内核」的分界**：append 只累 `unFlushedSize`（注释写「the data just write to the cache, not flushed」），`commit()` 才把它并进 `filePosition`。**因此 `filePosition` 永远等于「已经进入内核缓冲区的字节数」，而 `unFlushedSize` 是「还在用户态缓冲区的字节数」**。预分配判定用的是 `filePosition`，所以它算的是「已进入内核的位置」，不会为尚未 flush 的字节提前扩容。

**`getCurrentLogSize` / `setTotalLogSize` / `getTxnLogSizeLimit` 构成一套日志体积治理**：`setTxnLogSizeLimit` 读的是 `zookeeper.txnLogSizeLimitInKb`，配合 `SyncRequestProcessor` 的 `shouldSnapshot` 一起决定何时滚动。**「日志文件个数」与「日志总字节数」两个维度都在管**，因为固定文件数在小事务场景下会让总字节数失控。

**读侧的 `FileTxnIterator` 是一个跨文件的正向游标**。构造时 `FileTxnIterator(logDir, zxid, fastForward)` 用 `FileTxnLog.getLogFiles(logDirList, snapshotZxid)` 拿到排好序的日志文件数组，跳到包含目标 zxid 的那个文件，然后逐条 `next()` 直到 `hdr.getZxid() >= zxid`。`fastForward` 参数控制「是否跳过比目标小的记录直接定位」——**恢复路径用 `false`（逐条读并校验），同步路径可用 `true`（省掉无关记录的解码）**。

**`next()` 的三段错误处理各对应一种物理现实**：`EOFException`（读不到长度或长度为 0）→ 关闭当前流并 `goToNextLog()`，递归调 `next()`；CRC 不匹配 → 抛 `IOException(CRC_ERROR)`，其中 `CRC_ERROR = "CRC check failed"` 是具名常量；其他 `IOException` → 关闭流并向上抛。**「EOF 越过文件边界继续、CRC 错误立即失败」这个不对称是刻意的**：预分配空洞必然产生 EOF，而 CRC 错误意味着真实损坏。

**`getLastLoggedZxid` 是「最后一次写到的位置」的唯一权威**：它遍历日志文件取最大 zxid，恢复流程与 `QuorumPeer.startLeaderElection` 里构造初始投票都用它。**选举必须先知道这个值**——否则可能选出一个「日志更少」的 leader，从而违反 Zab 的安全性。

## 关键取舍

**源码事实：** `FileTxnLog` 的常量集中在一处：`static final int TXNLOG_MAGIC = ByteBuffer.wrap("ZKLG".getBytes()).getInt()`、`static final int VERSION = 2`、`static final String LOG_FILE_PREFIX = "log"`、`static final String CRC_ERROR = "CRC check failed"`，以及两个 fsync 告警属性 `fsync.warningthresholdms` 与 `zookeeper.txnLogSizeLimitInKb`。`forceSync` 是 `private final boolean forceSync = !System.getProperty("zookeeper.forceSync", "yes").equals("no")`。`FilePadding` 的 `preAllocSize` 默认 `65536 * 1024`，`fill` 是 `ByteBuffer.allocateDirect(1)`。`commit()` 里 `channel.force(false)` 的两参形态与 `syncElapsedMS > fsyncWarningThresholdMS` 的告警文本（含「which will adversely effect operation latency」）都在同一方法体内。`truncate(zxid)` 用 `RandomAccessFile.setLength(pos)` + `while (itr.goToNextLog()) logFile.delete()`。`FileTxnIterator.next()` 对 `bytes.length == 0` 抛 `EOFException`，注释原文是「Since we preallocate, we define EOF to be an」。

**架构推论：**

- **64 MB 预分配是「用文件系统元数据操作换系统调用次数」**：正常写入永不触发文件扩展，只有每 64 MB 边界处才有一次 `padFile`。**代价是稀疏文件在非稀疏文件系统（如未启用 sparse 的 ext3 或某些网络文件系统）上会真的分配 64 MB 块**，这也是 ZooKeeper 文档强调 `dataLogDir` 应该放本地磁盘的原因。
- **CRC 只覆盖事务体不覆盖长度字段**是格式层面的一个妥协。**若把长度也纳入 CRC，就无法在读到损坏长度时判断「该跳多远」**——长度与 CRC 是鸡与蛋的关系。ZooKeeper 选择了「先信长度、再验内容」，代价是长度损坏会导致读到错位的数据并被 CRC 抓到（此时整体失败而非部分恢复）。
- **`force(false)` 而非 `force(true)`**：后者连文件元数据（mtime、大小）都刷。**跳过元数据刷盘意味着崩溃后文件长度可能小于实际写入量**——而预分配空洞 + EOF 判定的组合恰好让这种「长度偏小」是安全的。**两个设计在这里咬合**：预分配让长度字段不精确也无妨，`force(false)` 让每次 fsync 更便宜。
- **`lastZxidSeen` 倒退只 warn 不抛**是「日志的地位高于单条记录的合法性」的体现。**代价是这类异常只能靠人看日志发现**。
- **`truncate` 用 `RandomAccessFile.setLength` 而不是重写文件**：前者是 O(1) 元数据操作，后者要考虑原子性。**代价是截断后崩溃会留下「已截短但后续文件未删完」的中间态**，因此 `truncate` 之后的 `goToNextLog` + `delete` 循环没有回滚能力。

**而有一处主核明显更强：** 主核的 WAL 有一整套 ZooKeeper 缺少的治理设施。具体来说，`engine/db/src/wal/wal.c` 提供了 `wal_truncate(w, keep_lsn)` 这个「保留到某个 LSN」的**显式截断原语**，而 ZooKeeper 的 `FileTxnLog.truncate(zxid)` 只能在 `syncFollower` 的 TRUNC 分支与恢复路径被调用，且其语义是「物理截短到某 zxid 的记录边界」，没有「保留最近多少」的概念。更重要的是 **主核有 `wal/wal_group.c` 的 `wal_group_durable` 与 `wal_group_fsync_calls`**——组提交被做成了独立可观测的组件，能直接回答「多少次 fsync 摊了多少条记录」；ZooKeeper 的组提交埋在 `SyncRequestProcessor.toFlush` 与 `FileTxnLog.commit` 两处，**没有「本次 flush 包含多少条记录」的直接指标**（只有 `BATCH_SIZE`）。另外主核的 `wal_hdr.h` 把记录头做成结构化定义，而 ZooKeeper 的记录头是「CRC long + 长度 + 不透明字节」，**没有任何可扩展的版本位**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/persistence/FileTxnLog.java` | `FileTxnLog` / `append` | 开文件、写 CRC 与事务体、维护位置 |
| 同上 | `commit` | 两段 flush + `channel.force(false)` + fsync 告警 |
| 同上 | `padFile` / `TXNLOG_MAGIC` / `LOG_FILE_PREFIX` | 预分配入口、`ZKLG` 魔数、`log.<hex>` 命名 |
| 同上 | `crcValue` / `truncate` | 读侧 CRC 校验变量、按 zxid 截断 |
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/persistence/FilePadding.java` | `FilePadding` / `padFile` / `setCurrentSize` / `calculateFileSizeWithPadding` | 64 MB 预分配与目标长度计算 |
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/persistence/TxnLog.java` | `TxnLog` / `append` / `commit` / `iterator` | 日志层接口，恢复路径只依赖它 |

## 参考

- [ZooKeeper 管理员指南：持久化与性能](https://zookeeper.apache.org/doc/current/zookeeperAdmin.html)
- [ZooKeeper 源码：FileTxnLog](https://github.com/apache/zookeeper/blob/master/zookeeper-server/src/main/java/org/apache/zookeeper/server/persistence/FileTxnLog.java)
- [ZooKeeper 配置文件参考](https://zookeeper.apache.org/doc/current/zookeeperAdmin.html#sc_configuration)
- [Apache ZooKeeper 官方站点](https://zookeeper.apache.org/)

## 与主核 / AI 的关系

ZooKeeper 的日志与主核（`engine/db/`）的 WAL 都是「先写日志再改内存」的传统实现，但主核在可观测性与截断治理上走得更远。

**「预分配 + EOF 判定」在主核里有同构做法但更结构化。** 主核 `storage/pager.c` 用固定大小的页（`pager_get` 按页号取帧），文件长度天然是页的整数倍，**不存在「预分配空洞怎么判定为 EOF」这个问题**——页头有校验位，坏页直接判定为无效。ZooKeeper 因为日志是字节流，才需要「长度为 0 即 EOF」这个约定。**这提示一个通用规律：定长单元比变长记录少一整类边界问题**。

**「组提交」在主核里被抽成独立组件。** `wal_group.c` 的 `wal_group_init`/`wal_group_durable`/`wal_group_fsync_calls` 让「一批事务共享一次 fsync」成为可测试、可计数的机制；ZooKeeper 的组提交是 `SyncRequestProcessor` 里 `toFlush` 队列的副产物，**无法单独测试「这条事务搭了哪一次 fsync 的车」**。**agent 在实现批处理时，应把「批次边界」显式建模成一个对象，而不是依赖队列的自然行为**。

**「截断原语要有明确契约」是这次对照里最实用的一条。** 主核 `wal_truncate(w, keep_lsn)` 的签名就把语义说清楚了：保留到哪个 LSN。ZooKeeper `truncate(zxid)` 的语义是「删掉 zxid 及其之后的所有记录」——**方向相反但同样明确**。真正的差距在于 ZooKeeper 的调用点分散（同步路径 + 恢复路径），**没有统一的「何时该截断」判定入口**。agent 处理版本回退时同样需要单一入口。

**「fsync 慢即告警」是一条可直接搬到 agent 的纪律。** `FileTxnLog.commit` 在 `syncElapsedMS > fsyncWarningThresholdMS` 时既计数又打长日志，把「偶发磁盘抖动」变成可聚合的事件。**agent 的工具调用也应设置「慢调用阈值」并把超阈值的调用计数上报**，否则性能退化只能靠用户抱怨发现。

**「CRC 不覆盖长度」这个弱点提醒 agent 注意校验范围的设计。** 主核 `storage/page.c` 的 `page_set_checksum`/`page_verify_checksum` 覆盖整页（含页头），因为它们有固定长度不会形成鸡与蛋依赖。**凡是变长编码，校验字段的覆盖范围必须显式设计并写下「为什么不覆盖某字段」**——ZooKeeper 这里只留了一句隐含的假设，没有注释说明。
