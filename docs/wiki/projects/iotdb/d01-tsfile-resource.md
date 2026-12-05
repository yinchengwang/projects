---
project: iotdb
feature: tsfile-resource
title: TsFile 资源与文件级时间索引
page_type: feature
schema_version: 1
refs:
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/tsfile/TsFileResource.java
    symbols: [TsFileResource, getTimeIndex, TsFileResourceStatus]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/tsfile/timeindex/ITimeIndex.java
    symbols: [ITimeIndex, getStartTime, putEndTime]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/tsfile/timeindex/ArrayDeviceTimeIndex.java
    symbols: [ArrayDeviceTimeIndex]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/tsfile/TsFileManager.java
    symbols: [TsFileManager, sequenceFiles, unsequenceFiles, TsFileResourceList]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/tsfile/generator/TsFileNameGenerator.java
    symbols: [TsFileNameGenerator, generateNewTsFilePath]
  - path: iotdb-core/datanode/src/main/java/org/apache/tsfile/write/TsFilePrecalculatedChunkWriter.java
    symbols: [TsFilePrecalculatedChunkWriter, writeChunk, ZERO_BUFFER_CAPACITY]
---
## 一句话职责

`TsFileResource` 是**一个 TsFile 的运行期档案**：文件句柄、设备级时间范围索引、版本号与层号、五个状态（未关闭 / 正常 / 合并候选 / 合并中 / 已删除）、以及挂在它上面的修改文件（mod file）。`TsFileManager` 是这些档案的容器，按时间分区把它们组织成有序/乱序两条双向链表。`TsFileNameGenerator` 负责给新文件起名，`TsFilePrecalculatedChunkWriter` 是底层按绝对偏移写 chunk 的原语。

## 机制是什么

**`TsFileResource` 的字段是「文件档案」的完整定义。** 关键几条：`volatile File file`（注释：发布新 File 的同时发布它不可变的 path）、三个后缀常量 `RESOURCE_SUFFIX = ".resource"` / `TEMP_SUFFIX = ".temp"` / `BROKEN_SUFFIX = ".broken"`、`VERSION_NUMBER = 1`、`TsFileResource prev/next`（注释：给 `TsFileResourceList` 用的双向链表指针）、`volatile ITimeIndex timeIndex`（用 `AtomicReferenceFieldUpdater` 更新）、`AtomicReference<Boolean> isEmpty`、`AtomicReference<TsFileResourceStatus> atomicStatus`、`AtomicInteger tierLevel`。

修改文件一侧有四个字段：`exclusiveModFileFuture`（`Future<ModificationFile>`，注释：resource 监视为 handle/future 这一对提供保护）、`sharedModFilePathFuture`（`CompletableFuture<String>`，注释：该 future 表示异步共享 mod 恢复完成）、`volatile ModificationFile exclusiveModFile` 与 `volatile ModificationFile sharedModFile` + `long sharedModFileOffset`、`volatile ModificationFile compactionModFile`。还有一个 `public static final boolean useSharedModFile = false` —— 共享 mod 文件的能力在代码里存在但被常量关掉了。

**`TsFileResourceStatus` 只有五个值**，且注释点明语义归类：`UNCLOSED`、`NORMAL`、`COMPACTION_CANDIDATE`、`COMPACTING`、`DELETED`，其中「NORMAL、COMPACTION_CANDIDATE、COMPACTING、DELETED 都算 CLOSED」。

**`ITimeIndex` 是文件级裁剪的核心接口。** 方法集：`getStartTime(deviceId)` / `getEndTime(deviceId)` / `getMaxEndTime()` / `getMinStartTime()` / `putStartTime` / `putEndTime` / `updateStartTime` / `updateEndTime` / `getStartAndEndTime` / `getPossibleStartTimeAndEndTime` / `definitelyNotContains` / `checkDeviceIdExist` / `isDeviceAlive` / `getDevices` / `stillLives` / `getTimePartition` / `getTimePartitionWithCheck` / `isSpanMultiTimePartitions` / `serialize` / `deserialize` / `calculateRamSize` / `createTimeIndex` / `endTimeEmpty`。

**`ArrayDeviceTimeIndex` 的实现选择值得注意。** 它用**并行数组**而不是 Map：`long[] startTimes`、`long[] endTimes`、`private Map<IDeviceID, Integer> deviceToIndex`（设备到数组下标的映射），外加 `minStartTime = Long.MAX_VALUE` 与 `maxEndTime = Long.MIN_VALUE` 两个全局界，初值 `INIT_ARRAY_SIZE = 64`。注释还写了内存估算的账：`MAP_NODE_SIZE` 按「ConcurrentHashMap.Node 与 HashMap.Node 都持一个 hash 与三个引用」来算。endTimes 的注释很关键：未封口的有序文件，其 end 值是 `Long.MIN_VALUE`。

**`TsFileManager` 用双层结构组织文件。** 字段：`readWriteLock resourceListLock`（注释：串行化查询、删资源文件、合并清理文件）、`String writeLockHolder`（谁持写锁的审计字段）、`TreeMap<Long, TsFileResourceList> sequenceFiles` 与 `unsequenceFiles`（键是时间分区号，值是文件双向链表）、`TreeMap<Long, ModFileManagement> modFileManagementMap`、`volatile boolean allowCompaction`、`AtomicLong currentCompactionTaskSerialId`。

## 怎么实现的

**文件名就是元数据。** `generateNewTsFileName(time, version, innerSpaceCompactionCount, crossSpaceCompactionCount)` 直接拼 `time + FILE_NAME_SEPARATOR + version + FILE_NAME_SEPARATOR + innerSpaceCompactionCount + FILE_NAME_SEPARATOR + crossSpaceCompactionCount + TSFILE_SUFFIX`，另一个重载多一个 `customSuffix`。`getTsFileName(fileName)` 反向用 `TsFileName.FILE_NAME_MATCHER` 解析。也就是说「文件是什么时候生成的、第几版、经过几次内部/跨空间合并」全部编码在名字里，不需要额外的元数据表。

**查询拿文件列表时按时间分区过滤。** `getTsFileList(sequence, timePartitions, timeFilter)` 先 `readLock()`，然后：`timePartitions == null` 时遍历整张 map 并用 `TimePartitionUtils.satisfyTimePartition(timeFilter, entry.getKey())` 过滤；给了具体分区就逐个 `chosenMap.get(timePartitionId)` 追加。方法里的注释解释了为什么必须加读锁：**`ConcurrentSkipListMap` 的迭代不是并发安全的**。

**`getAllTsFileListForQuery` 是「调用方已持锁」的变体。** 它不加锁，注释直接写「不需要再次获取锁，调用方应保证锁已获取」，返回 `Pair<List<TsFileResource>, List<TsFileResource>>`（左有序右乱序）。这是典型的锁上移（lock hoisting）：把一个 region 的一次查询要用的文件列表在**一次**读锁内取全，避免边查边加锁。

**写 chunk 可以按绝对偏移稀疏写。** `TsFilePrecalculatedChunkWriter` 的类注释：高性能底层 chunk 写入器，按绝对偏移直接写预先算好的物理 chunk，允许稀疏乱序写，持久化交给调用方（每个 staged piece 同步一次）。`writeChunk(...)` 的 javadoc 说明它同时写 chunk 与其可选的 group header；另一个参数 `rejectHoles` 的注释写着：拒绝不紧随前一块的 chunk，这是 IoTConsensusV2 的要求。`ZERO_BUFFER_CAPACITY = 64 * 1024` 与 `ZERO_CHUNK = new byte[ZERO_BUFFER_CAPACITY]` 是用来填洞的全零缓冲。

## 关键取舍

**源码事实：** `TsFileResource.useSharedModFile` 是 `public static final boolean = false`；文件名由 `time`/`version`/`innerCompactionCount`/`crossCompactionCount` 四段拼接；`TsFileManager` 的 `getTsFileList` 注释说明必须加读锁是因为 `ConcurrentSkipListMap` 的迭代不并发安全；`ArrayDeviceTimeIndex` 用两个 `long[]` + 一个 Map 而不是 Map of pairs；`TsFilePrecalculatedChunkWriter` 的 `rejectHoles` 是 IoTConsensusV2 的要求。

**架构推论：**
- **把元数据编进文件名，等于放弃改名自由换掉元数据表。** 代价是不能重命名文件；收益是任何一次目录扫描都能重建文件清单，恢复不依赖外部目录服务。这与 `StorageEngine.getLocalDataRegionInfo()` 的扫目录恢复是同一种设计哲学。
- **时间索引用并行数组而不是 Map，是内存优先的选择。** 设备数在单个 TsFile 里通常不大，`long[64]` 起步比 `HashMap` 省一个数量级的常数开销，代价是设备到下标还要一张 Map，且删除设备只能标记不能搬移。
- **共享 mod 文件被常量关掉，说明这个特性还没准备好。** 代码路径保留、常量置 false，是「留后门不开放」的标准形态；任何依赖它的行为都不能当既有语义。
- **`rejectHoles` 把共识协议的约束泄漏进了文件写入器。** IoTConsensusV2 要求 chunk 连续，于是底层 writer 多了个布尔参数；好处是能在写入点立刻发现违规，坏处是文件格式层知道了共识协议。

**而有一处主核明显更强：**主核 `engine/db/` 的文件元数据是**页头里的显式字段 + 一个系统目录**，读一个页头就知道这页属于哪个关系、哪个版本；IoTDB 把元数据拆成三处：文件名的四段编码、`.resource` 里的时间索引、以及 mod 文件里的删除记录。要在 IoTDB 里回答「这条时间戳的数据是否还在」，必须同时看 resource 的设备时间范围、mod 文件的删除谓词、以及 TsFile 内的 chunk 统计；主核查一次 MVCC 可见性即可。多副本与多版本删除让 IoTDB 必须这样拆，但排查成本真实存在。

## 源码落点

- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/tsfile/TsFileResource.java` —— 三个后缀常量、`VERSION_NUMBER`、`prev`/`next` 的链表用途注释、`TIME_INDEX_UPDATER`、`isEmpty` / `atomicStatus` / `tierLevel`、四个 mod file 字段及 `useSharedModFile` 常量、`getTsFilePath` / `increaseTierLevel` / `getTsFileSize`。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/tsfile/timeindex/ITimeIndex.java` —— 完整方法集，特别是 `getPossibleStartTimeAndEndTime` 与 `definitelyNotContains` 的裁剪语义。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/tsfile/timeindex/ArrayDeviceTimeIndex.java` —— `INIT_ARRAY_SIZE = 64`、`startTimes` / `endTimes` 两条并行数组、`deviceToIndex`、`minStartTime` / `maxEndTime`、`MAP_NODE_SIZE` 的内存估算账、endTimes 为 `Long.MIN_VALUE` 表示未封口有序文件。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/tsfile/TsFileManager.java` —— `resourceListLock` 的 javadoc、`writeLockHolder`、`sequenceFiles` / `unsequenceFiles` 的 `TreeMap<Long, TsFileResourceList>`、`allowCompaction`、`getAllTsFileListForQuery` 的「调用方已持锁」约定。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/storageengine/dataregion/tsfile/generator/TsFileNameGenerator.java` —— 四段命名与 `FILE_NAME_SEPARATOR`、`getTsFileName` 的反向解析。
- `iotdb-core/datanode/src/main/java/org/apache/tsfile/write/TsFilePrecalculatedChunkWriter.java` —— 类注释的「按绝对偏移稀疏写、持久化交给调用方」、`writeChunk` 的 javadoc、`rejectHoles` 与 `ZERO_BUFFER_CAPACITY`。

## 参考

- [Apache TsFile 文件格式文档](https://tsfile.org/)
- [Apache IoTDB GitHub 仓库](https://github.com/apache/iotdb)
- [Apache IoTDB 官网](https://iotdb.apache.org/)

## 与主核 / AI 的关系

主核 `engine/db/` 的元数据集中在页头与系统目录，IoTDB 把它拆成文件名 + resource + mod file。对照两者，给 agent 五条启示：

1. **元数据能编进名字就别建表。** 四段文件名让恢复只靠扫目录。主核若有「按版本命名的段文件」，同样能省掉一份索引。
2. **并行数组 + 一张下标映射，是「小集合高频遍历」的优选结构。** `ArrayDeviceTimeIndex` 的做法值得搬进主核任何 per-object 的小字典。
3. **锁上移要写成注释约定。** `getAllTsFileListForQuery` 明确「调用方应保证锁已获取」。主核所有 `*_unlocked` 后缀的函数都该这样写，否则下一个人会在没锁的地方调用。
4. **未封口的状态要有哨兵值。** `endTimes` 用 `Long.MIN_VALUE` 表示「有序但未封口」，比多一个布尔数组省空间也省一次判断。主核里凡是「可能还不知道」的数值字段，都该定一个不可能的哨兵并写进注释。
5. **能力关闭用常量而不是删代码。** `useSharedModFile = false` + `sharedModFilePathFuture` 字段保留了完整实现。主核在做渐进式特性时也应这样，但要确保没有代码路径依赖它。
