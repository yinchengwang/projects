---
project: zookeeper
feature: snapshot-recovery
title: 快照序列化与恢复回放
page_type: feature
schema_version: 1
refs:
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/persistence/FileSnap.java
    symbols: [FileSnap, serialize, deserialize, findNValidSnapshots, SNAP_MAGIC]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/persistence/SnapStream.java
    symbols: [SnapStream, sealStream, checkSealIntegrity, getOutputStream]
  - path: zookeeper-server/src/main/java/org/apache/zookeeper/server/persistence/FileTxnSnapLog.java
    symbols: [FileTxnSnapLog, restore, save, processTransaction, getLastLoggedZxid]
---
## 一句话职责

把整棵 DataTree 连同会话表一起序列化成 ZKSN 快照文件，并在启动时「选一个最新的可用快照载入，再把日志里比它新的部分逐条回放」；它不负责日志追加，也不负责运行期的请求定序。

## 机制是什么

**ZooKeeper 的恢复是「快照 + 增量日志」两段式**，`FileTxnSnapLog` 是把这两段粘起来的门面：它同时持有 `dataDir`（日志目录）与 `snapDir`（快照目录），对外只暴露 `restore` / `save` / `processTransaction` / `getLastLoggedZxid` 四个关键动作。**「日志与快照可以分目录」是一个部署层面的重要自由度**——日志需要频繁 fsync 适合本地磁盘，快照体量大适合放容量大的盘。

**快照文件的骨架极简**：`FileHeader(SNAP_MAGIC, VERSION, dbId)` 加一个序列化后的 DataTree，再跟若干段「seal」。`SNAP_MAGIC` 由 `ByteBuffer.wrap("ZKSN".getBytes()).getInt()` 算出（ASCII `ZKSN` 当大端 int），与日志的 `ZKLG` 形成一对。**快照文件名是 `snapshot.<hex zxid>`**，由 `Util.makeSnapshotName(lastZxid)` 生成——**「文件名带 zxid」是整个恢复流程的索引基础**：找最新快照不需要打开任何文件，只要按名字排序。

**seal 是这个格式最有意思的一处设计**。`serialize` 里不是写一次就完，而是分三次 `SnapStream.sealStream(snapOS, oa)`：第一次在写完 DataTree 后；第二次在 `dt.serializeZxidDigest(oa)` 返回真之后；第三次在 `dt.serializeLastProcessedZxid(oa)` 返回真之后。`sealStream` 的实现只有三行：`long val = os.getChecksum().getValue(); oa.writeLong(val, "val"); oa.writeString("/", "path");`。**它把「截至目前流上所有字节的 Adler32 校验和」写进流里**，读侧 `checkSealIntegrity` 就用同样的方式比对。**这就是「追加式 CRC 分段」：每段数据后面跟一段对它之前全部内容的校验和，因此可以在不改格式的前提下把新字段追加到老文件的尾部**。

**这个设计明确是为了向后兼容**。源码注释写得很直白：「Digest feature was added after the CRC to make it backward compatible, the older code can still read snapshots which includes digest」。**老版本读到第一个 seal 就认为文件结束，新版本继续读 digest 段与 lastProcessedZxid 段**——两代代码能读同一个文件。**代价是同一份快照有两个「结束点」，判断「文件是否完整」必须按版本决定读到哪一段**。

**快照的完整性判定不只看 CRC，还要看文件名**。`SnapStream.isValidSnapshot(file)` 先 `Util.getZxidFromName(file.getName(), FileSnap.SNAPSHOT_FILE_PREFIX)`，取不到 zxid 就直接判为无效；然后按 `getStreamMode` 分别走 GZIP / SNAPPY / CHECKED 三种校验。**「文件名必须能解出 zxid」是一条硬契约**：这排除了「写到一半的文件被命名为 snapshot.xxx 但内容是垃圾」这类情况之外的所有情况——名字对了才进入内容校验。

**压缩方式由文件扩展名决定，而不是由配置决定**。`SnapStream.StreamMode` 有三个值 `GZIP("gz")`、`SNAPPY("snappy")`、`CHECKED("")`，`getInputStream(File)` 里按 `getStreamMode(file.getName())` 选流类型。**因此「用旧配置写的 gz 快照，改成 CHECKED 之后仍能读」**——配置只影响写入，读取靠文件名自描述。这是一个很小但很关键的解耦。

**回放阶段只处理「比快照新的部分」**。`fastForwardFromEdits` 的第一行是 `TxnIterator itr = txnLog.read(dt.lastProcessedZxid + 1)`——**从快照的 `lastProcessedZxid + 1` 开始读，不从 0 开始**。`processTransaction` 对 `createSession` 与 `closeSession` 两类事务有额外动作：前者 `sessions.put(hdr.getClientId(), ((CreateSessionTxn) txn).getTimeOut())`，后者 `sessions.remove(hdr.getClientId())`，其余类型直接 `dt.processTxn(hdr, txn)`。**「会话表也是快照的一部分，且会话的创建与关闭都在日志里」**——这就是为什么重放不能跳过任何一个事务类型。

**回放过程会做一次摘要比对**：每处理一条事务就 `dt.compareDigest(hdr, itr.getTxn(), itr.getDigest())`。这是 3.6 之后引入的 `TxnDigest` 机制——**事务在生成时就把「处理后的树摘要」记进日志，重放时立刻验证**，任何一条应用结果不一致都能在当场被发现而不是在客户端读到错数据时才发现。

## 怎么实现的

**写侧入口是 `FileTxnSnapLog.save(DataTree, ConcurrentHashMap, boolean syncSnap)`**：`long lastZxid = dataTree.lastProcessedZxid` 取当前提交点，`new File(snapDir, Util.makeSnapshotName(lastZxid))` 造文件名，然后 `snapLog.serialize(dataTree, sessionsWithTimeouts, snapshotFile, syncSnap)`。**`syncSnap` 是个关键开关**：为真时 `SnapStream.getOutputStream` 用 `new AtomicFileOutputStream(file)`，为假时用普通 `FileOutputStream`。**`AtomicFileOutputStream` 保证「要么看到完整的旧文件、要么看到完整的新文件」**，不会出现半写快照；代价是多一次重命名。

**`save` 的异常处理揭示了一个真实的磁盘满场景**：捕获 `IOException` 后先判断 `snapshotFile.length() == 0`——若是空文件就尝试 `delete()`，注释解释「This may be caused by a full disk. In such a case, the server will get stuck in a loop where it tries to write a snapshot out to disk, and ends up creating an empty file instead. Doing so will eventually result in valid snapshots being removed during cleanup.」**这段注释值得逐字读**：它说的是「空快照文件会挤掉有效快照，导致越来越没有可恢复点」，因此必须当场删掉。

**`FileSnap.serialize` 的主体重载做三件事**：`SnapStream.getOutputStream(snapShot, fsync)` 打开流，`FileHeader header = new FileHeader(SNAP_MAGIC, VERSION, dbId)`，`serialize(dt, sessions, oa, header)`（内部先 `header.serialize(oa, "fileheader")` 再 `SerializeUtils.serializeSnapshot(dt, oa, sessions)`），然后依次 `SnapStream.sealStream` + 可选 digest 段 + 可选 lastProcessedZxid 段，最后更新 `lastSnapshotInfo = new SnapshotInfo(Util.getZxidFromName(snapShot.getName(), SNAPSHOT_FILE_PREFIX), snapShot.lastModified() / 1000)`。**注意 `lastModified() / 1000`——`SnapshotInfo` 存的是秒级时间戳**，这是为了与 `Stat` 的时间单位一致。

**读侧入口是 `FileSnap.deserialize(dt, sessions)`，它先取候选集再逐个试**：`List<File> snapList = findNValidSnapshots(100)`——**最多找 100 个可用快照**，注释写「we run through 100 snapshots (not all of them) if we cannot get it running within 100 snapshots we should give up」。然后 `for` 循环逐个：`Util.getZxidFromName` 取 zxid、`SnapStream.getInputStream(snap)` 打开流、`deserialize(dt, sessions, ia)` 反序列化、`SnapStream.checkSealIntegrity(snapIS, ia)` 验证第一个 seal、可选验证 digest 段与 lastProcessedZxid 段的 seal。**任一环节抛 `IOException` 就 `LOG.warn("problem reading snap file")` 并继续下一个**，全部失败才抛 `IOException("Not able to find valid snapshots in " + snapDir)`。

**这个「从新到旧逐个试」的策略是关键**。`findNValidSnapshots(100)` 返回的列表是**按 zxid 降序**的，因此第一次尝试就是最新快照，正常启动只读一个文件；只有最新文件损坏时才回退到次新。**「正常路径 O(1) 个文件、异常路径最多 O(100)」是恢复期的一个合理预算**。

**成功后必须把 `dt.lastProcessedZxid` 设为快照对应的 zxid**：`dt.lastProcessedZxid = snapZxid`。**这一行决定了后续回放从哪开始**——若设错，回放会重复或漏掉事务。

**`FileTxnSnapLog.restore` 是两段的编排者**：先 `snapLog.deserialize(dt, sessions)` 得 `deserializeResult`，再建 `new FileTxnLog(dataDir)` 并检查 `initialize` 文件是否存在（`Files.deleteIfExists(initFile.toPath())` 为真则 `trustEmptyDB = true`）。然后构造 `RestoreFinalizer` 闭包，其 `run()` 里 `fastForwardFromEdits(dt, sessions, listener)` 做回放，之后检查 `dt.getDigestFromLoadedSnapshot()` 是否仍非空——非空说明「日志不够覆盖快照的摘要 zxid」，打 warn 原文包含「which might lead to inconsistent state」。

**「空快照 + 非空日志」这个组合被显式拦下**：`if (-1L == deserializeResult)`（找不到任何快照）且 `txnLog.getLastLoggedZxid() != -1`（但日志里有东西）时，若 `trustEmptySnapshot` 为假就抛 `IOException(EMPTY_SNAPSHOT_WARNING + "Something is broken!")`。**这是 ZOOKEEPER-3056 提供的「升级逃生口」**：允许从 3.4.x 升级的用户把「有日志无快照」当成正常状态，但默认视为错误。

**回放循环里有一条方向性检查**：`if (hdr.getZxid() < highestZxid && highestZxid != 0)` 时打 `LOG.error` 但不中断，否则推进 `highestZxid`。**「zxid 倒退只报错不停」的理由与日志侧一致：中断回放等于放弃恢复**。每处理完一条还会 `listener.onTxnLoaded(hdr, itr.getTxn(), itr.getDigest())`，让上层（如 sync 过程）能感知进度。

## 关键取舍

**源码事实：** `FileSnap.SNAP_MAGIC` 由 `ByteBuffer.wrap("ZKSN".getBytes()).getInt()` 算出，与 `FileTxnLog.TXNLOG_MAGIC`（`ZKLG`）配对。`serialize` 的顺序是「`header.serialize` → `SerializeUtils.serializeSnapshot` → `sealStream` → `dt.serializeZxidDigest(oa)` 成功则再 `sealStream` → `dt.serializeLastProcessedZxid(oa)` 成功则再 `sealStream`」，每次 seal 的实现在 `SnapStream.sealStream` 里只有三行（写 `os.getChecksum().getValue()` 为 `val`，再写字符串 `"/"` 为 `path`）。`deserialize` 里 `findNValidSnapshots(100)` 的 100 是硬编码常量，注释原文是「we run through 100 snapshots (not all of them) / if we cannot get it running within 100 snapshots we should give up」。`restore` 里 `EMPTY_SNAPSHOT_WARNING` 与 `trustEmptySnapshot` 构成 ZOOKEEPER-3056 的逃生口。`SnapStream.StreamMode` 的三个常量是 `GZIP("gz")`、`SNAPPY("snappy")`、`CHECKED("")`，属性名常量 `ZOOKEEPER_SHAPSHOT_STREAM_MODE = "zookeeper.snapshot.compression.method"`（原文拼写就是 SHAPSHOT）。`SnapshotInfo` 的时间字段用 `snapShot.lastModified() / 1000`。

**架构推论：**

- **「追加式 seal」是这套格式里最值得学的模式**：它把「扩展文件格式」简化成「在尾部再追加一段 + 一个校验和」，而老 reader 在第一个 seal 处就停下。**代价是同一份文件有多个合法终点**，任何「文件是否完整」的判断都必须带上版本语义。
- **`findNValidSnapshots(100)` 的 100 是一个经验预算**：它同时限制了「损坏快照的容忍度」与「恢复期的 I/O 上限」。**这个数字既不是配置项也没有注释解释为什么是 100**——这是一个典型的「有理由但没写下来的魔法数」。
- **`AtomicFileOutputStream` 只在 `syncSnap` 为真时启用**：这暴露了一个部署权衡——用原子写换来「不会读到半写快照」，代价是每次快照多一次 rename 与一次同步的元数据操作。**关闭它能提速，但需要接受「启动时可能遇到半写文件并回退到次新快照」**。
- **「空文件即删」是一段带着血的注释**：磁盘满时反复产生空快照，会通过清理逻辑把有效快照挤掉。**这说明「失败时不留下产物」比「失败时留下痕迹供排查」更重要**。
- **`trustEmptySnapshot` 是显式的降级开关而不是自动判断**：ZOOKEEPER-3056 的逃生口默认关闭。**「宁可报错也不猜」是这里正确的默认值**。

**而有一处主核明显更强：** 主核 `engine/db/` 的检查点是「按页持久化 + 显式检查点记录」，与 ZooKeeper 的「整树重序列化」是两种量级的操作。主核的 `db_ckpt.c` 有 `db_checkpoint`、`db_checkpoint_internal`、`db_checkpoint_maybe` 三层：`_maybe` 按累积 WAL 量决定是否触发，`_internal` 执行，`db_checkpoint` 对外。**关键在于主核的检查点之后可以调 `wal_truncate` 把日志截到检查点位置**，而 ZooKeeper 的 `FileTxnSnapLog.save` 之后并不会自动截断日志——日志清理靠 `DatadirCleanupManager` 与 `PurgeTxnLog` 的独立周期任务，**「快照成功」与「日志可截断」两个事实之间没有耦合**。更具体地说，主核 `storage/pager.h` 的 `pager_min_dirty_lsn` 让「哪些脏页的 LSN 已持久化」成为可查询状态，ZooKeeper 则完全没有「快照覆盖到哪个 zxid 之前的多余日志可以删」的显式判定——它依赖「保留最近 N 个快照 + 对应日志」的经验规则。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/persistence/FileSnap.java` | `FileSnap` / `serialize` | 写 ZKSN 头 + 树 + 多段 seal |
| 同上 | `deserialize` / `findNValidSnapshots` | 从新到旧试读，最多 100 个 |
| 同上 | `SNAP_MAGIC` | `ZKSN` 魔数 |
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/persistence/SnapStream.java` | `sealStream` / `checkSealIntegrity` | 追加式 Adler32 分段校验 |
| 同上 | `getOutputStream` | 按 `syncSnap` 选原子/普通流，按扩展名选压缩 |
| `zookeeper-server/src/main/java/org/apache/zookeeper/server/persistence/FileTxnSnapLog.java` | `restore` | 「载快照 → 回放日志」两段编排 |
| 同上 | `save` / `processTransaction` / `getLastLoggedZxid` | 快照落盘、逐条应用、日志末端 zxid |

## 参考

- [ZooKeeper 源码：FileSnap](https://github.com/apache/zookeeper/blob/master/zookeeper-server/src/main/java/org/apache/zookeeper/server/persistence/FileSnap.java)
- [ZooKeeper 管理员指南：数据目录与清理](https://zookeeper.apache.org/doc/current/zookeeperAdmin.html)
- [ZooKeeper 内部原理](https://zookeeper.apache.org/doc/current/zookeeperInternals.html)
- [Apache ZooKeeper 官方站点](https://zookeeper.apache.org/)

## 与主核 / AI 的关系

快照与检查点是同一件事的两种规模：ZooKeeper 一次性重写整棵树，主核（`engine/db/`）按页增量落盘。这个差异直接决定了「恢复时间」的可预测性。

**「先载快照再回放增量」在主核里同样成立但边界更精确。** 主核 `wal/recovery.h` 的 `recovery_run` 与 `recovery_scan_xids` 负责从 WAL 重建，而检查点由 `db_checkpoint` 标记。**主核的优势是「检查点位置」是一个显式持久化的值**（`catalog_checkpoint_lsn` 与 `catalog_set_checkpoint_lsn`），ZooKeeper 的对应信息藏在「快照文件名里的 zxid」里——**它能用是因为文件名是索引，但它不能表达「快照已覆盖但我还想保留更多日志」这种中间状态**。

**「追加式 seal」对 agent 的日志设计有直接借鉴价值。** 把校验和做成「对之前全部内容的一次摘要」并写在数据之后，就可以在不改格式的前提下追加新段。**agent 的会话记录、轨迹文件都可以用这个模式做向后兼容的字段扩展**——代价是读取方必须按「读到第几个 seal 停」来决定兼容策略。

**「从新到旧逐个试」是一条通用的容错编排范式。** 主核的恢复路径同样是「先试最近的检查点，不行再退」，只是它的候选集是固定的几个而非 100。**agent 在选择资源（模型、缓存、快照）时应显式设定「最多试几个」的预算**，否则一次大范围损坏会变成长时间挂起。

**「失败不留产物」这一条尤其值得搬。** `save` 里那句「空快照会挤掉有效快照」的注释是真金：**agent 写文件、写缓存、写索引时，若产物可能被后续流程当成有效输入，那么失败时必须删除半成品**。

**「`trustEmptySnapshot` 默认关闭」是默认值的正确选择。** 主核 `common/error.h` 的错误码体系也是同样的取向：宁可返回 `DB_E_*` 让调用方处理，也不静默「尽力恢复」。**agent 在数据不完整时应报告而非猜测**。
