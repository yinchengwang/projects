---
project: weaviate
feature: hnsw-commitlog-recovery
title: HNSW 提交日志：图结构崩溃恢复
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/vector/hnsw/commit_logger.go
    symbols: [hnswCommitLogger, HnswCommitType, AddNode, ReplaceLinksAtLevel, SetEntryPointWithMaxLayer, switchCommitLogs]
  - path: adapters/repos/db/vector/hnsw/startup.go
    symbols: [init, restoreFromDisk, applyLoadedState]
  - path: adapters/repos/db/vector/hnsw/compact/loader.go
    symbols: [Loader, Load, loadWALFile, nodeIDLimit]
  - path: adapters/repos/db/vector/hnsw/compact/in_memory_reader.go
    symbols: [InMemoryReader, Do, readReplaceLinks, readDeleteNode]
  - path: adapters/repos/db/vector/hnsw/compact/wal_writer.go
    symbols: [WALWriter, WriteAddNode, WriteReplaceLinksAtLevel]
  - path: adapters/repos/db/vector/hnsw/compact/compactor.go
    symbols: [Compactor, RunCycle, createSnapshot, chooseAction]
---

# HNSW 提交日志：图结构崩溃恢复

## 先讲个场景

一个 collection 已经灌进去几百万条向量，HNSW 图在内存里长成了一张多层邻接网络。机器突然断电，进程被杀。重启之后，调用方第一次查询就要求返回最近的十条——但内存是空的，所有顶点、所有层的邻居表、入口点和当前最高层号都不存在了。

如果没有一套把图结构持久化的机制，恢复只能靠重新灌一遍原始向量重新建图，那等于把几小时的导入重做一次。Weaviate 的做法是把**每一次图结构变更都写成一条提交日志**：新节点落点写一条 `AddNode`，某层邻居表被整体替换写一条 `ReplaceLinksAtLevel`，给邻居补一条反向边写一条 `AddLinkAtLevel`，入口点被抬高写一条 `SetEntryPointWithMaxLayer`，删除写墓碑与删点记录。日志按文件时间戳排好序，重启时一条条重放，内存图就被重建出来。

这里有三个容易被低估的问题。第一，**顺序就是状态**：日志里没有"图谱"这种快照字段，每条记录只说"把某个节点的某层邻居换成这一串"，所以恢复必须从最老的文件、最老的记录开始逐条应用，跳一条或反序一条，图就变了。第二，**磁盘上不止一种日志文件**：有最老的快照、归并过的排序文件、压缩文件和当前正在写的活动文件，它们的时间戳区间会重叠、会互相覆盖，恢复前必须先决定"哪些文件该读、哪些已经被别的文件包含"。第三，**崩溃往往留下半条记录**：raw 文件尾部可能被截断，压缩文件可能有磁盘级损坏，恢复必须能识别这类残缺、把它们截到最后一个完整记录，而不是让整张索引下线。

还有一个前置的名词校正要做：很多资料把这套机制描述成"图文件与日志文件对齐到同一版本"，仿佛磁盘上有一份独立的图快照再加一份增量日志。**实仓不是这样**：HNSW 图在磁盘上唯一的持久化形态就是提交日志目录里的那组文件，没有第二份"主图文件"。所谓版本对齐，实际上是文件的时间戳区间、快照的 `EndTS` 与活动日志之间的对齐——谁覆盖谁、谁该被过滤、谁从哪一条继续写。这一页就沿着写入、轮换、发现、重放、压缩这条链把这件事讲透。

<figure class="wiki-viz" data-viz="weaviate-commitlog-write-sequence" data-kind="sequence-diagram" data-title="一次插入中日志与内存图各写什么：publishNode 先日志后内存，writeLayer 在节点锁内先改内存再记日志"></figure>

## 一句话职责

`hnswCommitLogger` 是 HNSW 图结构变更的专属预写日志：每条变更经 `WALWriter` 编成定长头的二进制记录追加进活动文件，文件超过阈值由 `switchCommitLogs` 轮换；重启时 `restoreFromDisk` 调 `compact.Loader.Load`，扫描日志目录、按时间戳排序、用快照 `EndTS` 与重叠区间过滤文件，再由 `InMemoryReader.Do` 逐条重放成内存图，最后 `applyLoadedState` 把顶点数组、入口点、墓碑与量化状态一次性装回索引。

## 机制是什么

### 先明确"版本对齐"在实仓里到底是什么

很多二手资料把这套机制说成"磁盘上有一份图文件、再加一份提交日志，恢复时把两者对齐到同一版本"。实仓里找不到这样一份独立的图文件——`commitLogDirectory(h.rootPath, h.id)` 指向的目录里只有 snapshot、sorted、condensed、raw 和 live 几类提交日志文件，没有第二个Graph文件等着和日志对版本。所谓版本对齐，落实在三个地方：一是文件名里编码的 `StartTS` / `EndTS` 必须首尾衔接、不能有覆盖缺口；二是快照的 `EndTS` 必须准确表达"我已经包含到这个时间点为止的全部变更"，好让 `filterFilesAlreadyInSnapshot` 把更早的 WAL 整份跳过；三是恢复完成后新建的活动日志必须以一个 strictly later 的时间戳命名，避免和刚读过的旧文件撞名。把这三层说清楚，后面"崩溃恢复靠日志补回哪一段"才有精确含义——补回的不是"图文件落后的一段"，而是"快照 EndTS 之后、活动日志起点之前的那批结构变更记录"。

### 它解决什么

**第一，把"内存图"变成可重建的状态。** HNSW 的搜索正确性依赖三样东西：每个顶点在第几层、每层邻居表是什么、全局入口点是谁。这三样都不是从向量本身能推出来的——它们是插入时贪心搜索和启发式剪枝的结果。`AddNode`、`ReplaceLinksAtLevel`、`SetEntryPointWithMaxLayer` 这三类记录把结果而非过程记下来，恢复时不需要重跑插入算法，直接把结果装回去。

**第二，让崩溃点落在记录边界上。** `WALWriter` 的每次写入都是"写一字节类型码 + 写若干定长整数字段 + 写变长载荷"，`WALCommitReader` 按同样的格式读。`loadWALFile` 遇到 `io.EOF` 或 `io.ErrUnexpectedEOF` 时把文件截到 `LastValidOffset()`，于是下次启动只会看到完整的记录。写入侧还有一个关键约定：`init` 里恢复完成后创建的 `hnswCommitLogger` **无条件新建 raw 文件，从不往已存在的日志尾部追加**——所以截断过的坏文件不会被继续写坏，它只是留在目录里等待被压缩流程清走。

**第三，用时间戳区间解决"多份日志谁说了算"。** 日志目录里可能同时存在 `.snapshot`、`.sorted`、历史 raw 和当前 live 文件。`.sorted` 文件由压缩流程把若干 raw 归并出来，`.snapshot` 又把旧快照与排序文件合成一份全量状态。两份文件覆盖的时间区间可能重叠，`FileDiscovery` 会算出 `Overlaps`，`Loader.filterOverlappedFiles` 把被包含的文件剔除；快照又用自己的 `EndTS` 划定"我已经包含了到此为止的全部变更"，`filterFilesAlreadyInSnapshot` 把 `EndTS` 不大于它的 WAL 文件整份跳过。恢复读的集合因此是"快照作为起点 + 严格晚于快照的排序/压缩/原始/活动文件"。

### 它不解决什么

- **不重放向量数据本身。** 提交日志只记图结构与压缩参数，`AddNode` 里只有节点编号与层数。向量本体在 LSMKV 存储里，查询时按编号回查；恢复出的顶点对象带着空的向量缓存，首次访问从底层存储取。
- **不保证每次变更都立刻落盘。** `WALWriter` 前面套着 `bufio.NewWriterSize(fd, 32*1024)`，写入先进缓冲；`close` 的注释明说 `no fsync, matching Flush's durability`。只有 `switchCommitLogs` 轮换时才显式 `oldWriter.Flush()` 加 `oldFile.Sync()`。断电瞬间缓冲区里尚未 flush 的最后几条可能丢失——这是 durability 与写放大之间的选择，不是 bug。
- **不把损坏的压缩文件当成致命错误。** `loadWALFile` 对 `FileTypeSorted` 与 `FileTypeCondensed` 的读取错误也选择截断到最后一个有效记录并标记 `RecoveredFromCrash`，注释解释的理由是"让整张索引因为一个坏段下线代价太大"，因此接受 best-effort 的召回损失。压缩路径本身仍会 fail closed，不会拿坏文件当归并输入。
- **不做跨集合的全局恢复协调。** 每个 HNSW 索引按自己的 `id` 拥有独立的日志目录，`commitLogDirectory(h.rootPath, h.id)` 只处理本 shard 本向量的图；多个分片的恢复并行发生，彼此之间没有顺序约束。

### 上下游是谁

- **上游**：插入路径 `insert.go` 的 `publishNode` 与 `insertInitialElement` 写 `AddNode` / `SetEntryPointWithMaxLayer`；邻居构建 `neighbor_connections.go` 的 `writeLayer` 与 `connectNeighborAtLevel` 写 `ReplaceLinksAtLevel` / `AddLinkAtLevel` / `ClearLinksAtLevel`；删除路径写 `AddTombstone` / `RemoveTombstone` / `DeleteNode`；压缩器 `PersistCompression` 写 `AddPQ` / `AddSQ` / `AddRQ` 等。
- **下游**：`compact.Loader.Load` 产出 `LoadResult`，`applyLoadedState` 消费它；`h.metrics.ObserveVectorIndexRestore` 记录恢复耗时，`cachePrefilled` 标记缓存是否需要预热。
- **邻居**：备份路径 `PrepareForBackup(true)` 强制轮换日志，让既有文件变成只读，`SnapshotMutableFiles` 再按路径排除活动文件；`indexcounter` 提供文档 ID 计数器，给 `nodeIDLimit` 一个上界来识别越界的坏记录。

<figure class="wiki-viz" data-viz="weaviate-commitlog-replay-machine" data-kind="step-machine" data-title="Loader 重放的最短推进：发现文件、过滤重叠、读快照、逐条应用、截断残缺尾巴"></figure>

## 数据结构长什么样

### 提交类型是一个紧凑的枚举

`HnswCommitType` 是 `uint8`，常量用 `iota` 排下来：`AddNode`、`SetEntryPointMaxLevel`、`AddLinkAtLevel`、`ReplaceLinksAtLevel`、`AddTombstone`、`RemoveTombstone`、`ClearLinks`、`DeleteNode`、`ResetIndex`、`ClearLinksAtLevel`、`AddLinksAtLevel`、`AddPQ`、`AddSQ`、`AddMuvera`、`AddRQ`、`AddBRQ`、`AddRQCentered`。类型注释写得很直白：256 个取值，"plenty of room for future extensions"。`String()` 方法给每个类型返回可读名字，日志与诊断按这个名字聚合计数。

新增类型只能往后追加，不能插在中间——记录里存的是枚举的数值，重排常量会让老日志被解释成另一种操作。第九个类型 `ResetIndex` 的语义是把整个图清空：重放时 `hasReset` 置真、入口点与层数归零、`Nodes` 重建、`Tombstones` 重建、`Compression` 置空。

### 每种记录的字段形态

`WALWriter` 用一组私有辅助函数写定长字段：`writeCommitType` 写一字节类型，`writeUint64` / `writeUint32` / `writeUint16` 写定长整数，`writeFloat32` / `writeByte` / `writeBool` 写标量。在这个基础上：

| 记录 | 写入函数 | 载荷 |
|---|---|---|
| `AddNode` | `WriteAddNode(id, level)` | 节点编号 uint64 + 层数 uint16 |
| `SetEntryPointMaxLevel` | `WriteSetEntryPointMaxLevel(ep, level)` | 入口点编号 + 层号 |
| `AddLinkAtLevel` | `WriteAddLinkAtLevel(source, level, target)` | 源节点 + 层 + 单个目标 |
| `AddLinksAtLevel` | `WriteAddLinksAtLevel(source, level, targets)` | 源节点 + 层 + 目标列表 |
| `ReplaceLinksAtLevel` | `WriteReplaceLinksAtLevel(source, level, targets)` | 源节点 + 层 + 目标列表 |
| `AddTombstone` / `RemoveTombstone` | `WriteAddTombstone` / `WriteRemoveTombstone` | 节点编号 |
| `DeleteNode` | `WriteDeleteNode(id)` | 节点编号 |
| `ResetIndex` | `WriteResetIndex()` | 无载荷 |
| `AddPQ` / `AddSQ` / `AddRQ` 等 | 各自的 `WriteAddPQ` / `WriteAddSQ` / `WriteAddRQ` | 量化器参数与码本数据 |

`AddLinksAtLevel` 与 `ReplaceLinksAtLevel` 的差别很要紧：前者是"在现有层上追加这些目标"，后者是"把整层换成这些目标"。`readReplaceLinks` 在重放时调的是 `Connections.ReplaceLayer`，`readAddLinks` 调的是 `BulkInsertAtLayer`。删除后重连与并发插入都依赖这个差别——如果只有追加没有替换，被删的边永远清不掉。

### 日志目录里的四类文件

`FileDiscovery.Scan` 按文件名后缀把文件分成 `FileTypeRaw`、`FileTypeCondensed`、`FileTypeSorted`、`FileTypeSnapshot`。裸时间戳文件名是 raw，带 `.sorted` / `.condensed` / `.snapshot` 后缀的是对应类型；文件名里的时间戳被解析成 `StartTS` 与 `EndTS`，合并在文件名的区间用下划线分隔。

| 文件类型 | 谁产生 | 语义 |
|---|---|---|
| `live` | 当前 `hnswCommitLogger` | 正在追加的活动日志，名字也是时间戳 |
| `raw` | 日志轮换后的旧活动文件 | 按操作发生顺序记录的原始流 |
| `sorted` | `Compactor.convertFileToSorted` | 把 raw/condensed 重放成"按节点编号排序"的规范流 |
| `condensed` | 旧版本压缩产物 | 历史格式，仍能被发现与读取，逻辑上等同排序文件 |
| `snapshot` | `Compactor.createSnapshot` | 旧快照加全部排序文件合成的全量起点 |

`collectWALFiles` 把 sorted、condensed、raw 依次收集，再把 `LiveFile` 也追加进去——注意启动时会读活动文件，压缩时不会，因为压缩不能碰正在写的文件。`BuildMergedFilename(startTS, endTS, type)` 把区间编码回文件名，`createSnapshot` 里有一段专门的防误删判断：如果输出文件名与某个输入文件同名（老快照与排序文件时间戳相同的情况），必须跳过删除，否则刚写出的新快照会被当成旧输入删掉，图就真丢了。

### 重放产出的内存结构

`ent.DeserializationResult` 是重放的目标容器：`Graph.Nodes` 是 `[]*ent.Vertex` 的稠密数组，编号即下标；`Graph.Entrypoint` 与 `Graph.Level` 是全局入口；`Graph.Tombstones` 是 `map[uint64]struct{}`；`Graph.NodesDeleted`、`Graph.LinksReplaced`、`TombstonesDeleted` 是辅助映射；压缩状态通过 `SetCompressionPQData` 等一族方法挂上去。

`Vertex.Connections` 是 `packedconn.Connections`，按层存邻接表，支持 `GrowLayersTo`、`InsertAtLayer`、`BulkInsertAtLayer`、`ReplaceLayer`、`ClearLayer`、`LenAtLayer`、`CopyLayer`。重放时它不是简单的切片拼接——层数要对得上、每层容量受 `maxConnectionsPerNodeInMemory`（值为 4096）约束，超过就截断并告警。

### 两个上界常量

`maxNodeID = 100_000_000_000` 是索引能容纳的理论最大节点编号，注释说这对应约 750GB 的地址空间，与旧版反序列化器一致。`nodeIDLimit` 还会读 shard 的文档 ID 计数器，返回 `counter + docIDCounterSlack`，其中 slack 是 `1 << 24`，用来覆盖"断电时计数器落后于日志"的情形；计数器读不到或本身就是 0、超过 `maxNodeID` 时返回 0 表示不设额外上界。任何记录里的节点编号越过这条线就被当作坏数据跳过，`growIndexToAccommodateNode` 直接返回 `errInvalidNodeID`，调用方继续读下一条。

<figure class="wiki-viz" data-viz="weaviate-commitlog-version-state" data-kind="state-diff" data-title="恢复完成前后的版本对齐：快照 EndTS、被过滤的重叠文件、活动日志起点三者怎么衔接"></figure>

## 怎么实现的

### 第一步：写入侧把"结构变更"翻译成类型化记录

图结构变更有四类入口，各自调用不同的日志方法，顺序并不统一，这一点最容易照着二手资料写错。`publishNode` 是**先写日志再改内存**：先 `h.commitLog.AddNode(id, node.level)`，成功后才在 `shardedNodeLocks.Lock(id)` 保护下写 `h.nodes[id] = node`，最后 `h.Preload(id, vector)`。`insertInitialElement` 更干脆：持 `h.Lock` 时先 `SetEntryPointWithMaxLayer`，再设 `entryPointID`，再 `AddNode`，再扩数组、放节点、预热向量。

邻居构建走的 `writeLayer` 顺序相反：它在 `n.node.Lock()` 内先把算好的邻居 `ReplaceLayer` 写进内存，再调 `commitLog.ReplaceLinksAtLevel` 记日志。注释明确解释"写与日志条目都在节点锁下发生，所以日志按链接被建立的顺序重放"。`connectNeighborAtLevel` 同理：先 `appendConnectionAtLevelNoLock`，再 `AddLinkAtLevel`；如果邻居层已经满了，就先用 `selectNeighborsHeuristic` 重挑，然后 `ClearLinksAtLevel` 再逐条 `AddLinkAtLevel`。

所以"日志落盘后图变更才生效"只对 `AddNode` 这类路径成立；邻居改写是先内存后日志。两者都在各自锁的临界区里，外部观察者看不到中间态，但恢复语义不同：如果进程在 `ReplaceLayer` 之后、`ReplaceLinksAtLevel` 之前崩掉，这条边改内存生效了却没进日志，重启后丢失——这是可接受的，因为下一次插入会重新选择邻居，图最终仍收敛。

### 第二步：WALWriter 把调用编成字节流

`hnswCommitLogger` 的每个写方法都是同一个模板：拿 `l.Lock()`、检查 `l.closed`（关闭后一律返回 `ErrCommitLogClosed`）、调 `l.walWriter` 对应的写入方法、解锁。`SetEntryPointWithMaxLayer` 把 `int` 层号转成 `uint16`，`ClearLinksAtLevel` 同样转 `uint16`，其余方法原样透传。

`WALWriter` 持有一个 `io.Writer`，`WriteAddNode` 先 `writeCommitType(w, AddNode)`，再 `writeUint64(w, id)` 与 `writeUint16(w, level)`。`WriteReplaceLinksAtLevel` 先写类型、源节点、层，再写目标个数与逐个目标。解码端 `WALCommitReader.ReadNextCommit` 按类型分派到 `AddNodeCommit`、`ReplaceLinksAtLevelCommit` 等具体结构。`WriteResetIndex` 只写一个类型字节，没有载荷——这也是它能把整张图清空的原因：重放器看到这个类型就把累计状态全部丢掉。其余形如 `WriteAddPQ` / `WriteAddSQ` 的方法都遵循同一套"先类型码、后定长字段、最后变长载荷"的编码方式。

### 第三步：日志轮换把"可追加文件"变成"只读段"

`switchCommitLogs(force bool)` 在 `l.Lock()` 里先 `Stat` 当前文件，尺寸不超过 `maxSizeIndividual` 且不是强制轮换就返回。真要轮换时顺序很讲究：`oldWriter.Flush()` 把缓冲写下去，`oldFile.Sync()` 把字节刷到盘上，然后**先**用 `nextCommitLogFileName(info.Name())` 算出新文件名并 `openNewCommitLog` 打开新文件，**再**把 `l.currentFile` / `l.currentWriter` / `l.walWriter` 切到新文件（连同新建 32KB 的 `bufio.Writer` 与新的 `WALWriter`），最后才关旧文件。

这个顺序是故障安全的：每一步都可能失败（磁盘满、IO 错误），只要新文件还没打开成功，`l.currentFile` 就仍指向健康的旧 fd，下一次 `AddNode` 继续往旧文件写，轮换留到下个周期重试；不会出现"指针已经指向已关闭 fd"的窗口。旧文件关闭失败只记一条 Warn，不影响轮换结果——字节已经 flush 且 sync，关文件只是清理。

`nextCommitLogFileName` 还有一个反直觉的设计：新文件名取 `max(now, currentTS+1)`，而不是单纯用当前秒。因为一秒内可能发生两次轮换，若都用当前秒命名，第二个文件会和刚轮换出去的旧文件重名，备份只拷已关闭文件、不拷活动文件，那批数据就漏了。注释直接点出"名字会跑到时钟前面"，而 `createNewCommitFile` 负责处理重启后这种超前时间戳。

### 第四步：启动时先发现文件集合，再决定读谁

`init` 的顺序是：建 `pools`，`restoreFromDisk`，然后才创建 `hnswCommitLogger`。也就是说，恢复期间用的不是日志写入器，而是只读的 `compact.Loader`；恢复完成后新建的活动日志是一个全新的 raw 文件，绝不往旧文件尾部续写。

`restoreFromDisk` 先 `MkdirAll(commitLogDirectory(...))`——目录存在性本身被别处（动态索引迁移检测）当作"索引是否有状态"的信号，所以不能省。接着 `compact.NewLoader` 传 `Dir`、`Logger`、`NodeIDsAreDocIDs`，调 `Load()`。`Load` 内部是十步：先迁移旧目录下的快照；再清理上次中断留下的临时文件与 `.migrating` 文件；再清理"raw 文件与同名 condensed 并存"这种坏组合；然后 `FileDiscovery.Scan` 发现全部文件；`collectWALFiles` 收集待读集合；`filterOverlappedFiles` 剔除被合并包含的文件；按 `StartTS` 从老到新排序；有快照时用 `filterFilesAlreadyInSnapshot` 剔除已被快照覆盖的文件；预扫一遍待读 WAL 的最大节点编号，让快照的 `Nodes` 数组一次分配到位；最后读快照、按序读 WAL。

预扫最大节点编号这一步看着多余，实则是为了修一个真实的性能问题：如果先按初始容量读快照，后面每来一个大编号的 WAL 记录都要把整个 `O(maxNodeID)` 的数组重新分配一次。先算出最终尺寸，`WithMinNodes(walMaxID+1)` 让快照读取器一次开够，后续应用 WAL 时不再整体搬迁。

### 第五步：每条 WAL 文件独立截断与容错

`loadWALFile` 打开文件、建 `WALCommitReaderForFile(file, f.Type, maxNodeID, logger)`、再套 `NewInMemoryReader`，调 `inMemReader.Do(state, false)`——`keepLinkReplaceInformation=false` 是因为启动时构建的是最终状态，不需要为压缩保留"某层被替换过"的标记。

错误处理按文件类型分三路。`errNodeIDBeyondLimit` 表示记录里的节点编号超过上界，注释判断"只有损坏（比如错位读取了半条日志）才会这样"，于是先 `saveTail` 把尾部原样留档（防止其实是计数器错了），再 `truncateToLastValidRecord` 截掉。raw/live 文件的 `io.EOF` / `ErrUnexpectedEOF` 是典型的"崩溃打断写入"，截到最后一个有效记录后返回 `crashed=true`。sorted/condensed 文件的读取错误走第三路：这类文件本应通过 `SafeFileWriter` 的"临时文件 + fsync + rename"原子写入，不该有撕裂尾；出现错误说明是磁盘级损坏，选择截到最后一个有效记录、保留前面读到的内容、把文件修成可读状态，代价是这部分召回 best-effort。三种情况都会让 `LoadResult.RecoveredFromCrash` 为真，`restoreFromDisk` 据此打一条"corrupt commit log tail truncated"的日志。

### 第六步：InMemoryReader 逐条把记录应用成图

`InMemoryReader.Do` 的核心是 `for` 循环里 `ReadNextCommit()` 加类型 switch。`AddNodeCommit` 走 `readNode`：先 `isCorruptLevel` 检查层数是否越过 `packedconn.MaxLayerCount`，越界就跳过；再 `growIndexToAccommodateNode` 按 1.2 倍或 `MinimumIndexGrowthDelta` 扩容；节点不存在就 `packedconn.NewWithMaxLayer(uint8(c.Level))` 建一个带层数的顶点，已存在但连接为空则补建，连接已有则 `GrowLayersTo` 把层数抬上去，最后把 `Level` 写成记录里的值。

`SetEntryPointMaxLevelCommit` 不调辅助函数，直接写 `out.Graph.Entrypoint` 与 `out.Graph.Level`，并置 `EntrypointChanged=true`——多个文件重放时，最后一个入口点记录胜出，这正是"后写覆盖先写"的语义。`AddLinkAtLevelCommit` 走 `readLink`：源节点不存在就先建一个默认顶点，目标编号越界就丢掉这条边，否则 `InsertAtLayer`。`AddLinksAtLevelCommit` 走 `readAddLinks`：先按 4096 截断，再用 `filterValidTargets` 过滤越界目标，最后 `BulkInsertAtLayer`。

### 第七步：替换与清空是重连语义的关键

`readReplaceLinks` 与 `readAddLinks` 结构几乎一样，收尾一个是 `ReplaceLayer`、一个是 `BulkInsertAtLayer`。`ReplaceLayer` 把整层邻接表换成新的目标列表，所以删除后重连、邻居超限时重挑，都靠它把旧边真正抹掉。它还有个 `keepReplaceInfo` 分支：为真时在该节点的该层记一笔 `LinksReplaced`，注释说明这对压缩产出 `.condensed` 文件至关重要——否则重新序列化时会丢掉"这一层曾被整体替换过"的信息。

`readClearLinks` 把节点的整个 `Connections` 重置为按当前层数新建的空结构，节点不存在就直接返回。`readClearLinksAtLevel` 更细：只清指定层，而且 `LenAtLayer > 0` 才清，避免无谓写入；在 `keepReplaceInfo` 模式下即便节点不存在也要把它建出来，为的是把"清过这一层"这个事实保留下来。`readDeleteNode` 把 `Nodes[id]` 置 nil 并在 `NodesDeleted` 里记一笔——注意它不清邻接表，因为节点已被置空，指向它的边在查询侧由墓碑与存在性检查挡掉。

### 第八步：墓碑与压缩状态也从日志恢复

`AddTombstoneCommit` 与 `RemoveTombstoneCommit` 直接改 `out.Graph.Tombstones` 映射。移除时有个细节：如果要移除的编号不在墓碑集合里，就记进 `TombstonesDeleted`——注释解释这是为了兼容老日志，老日志里可能存在"先移除后添加"的顺序，需要把移除动作保留下来供后续清理。`ResetIndexCommit` 是全局清空，把入口点、层数、节点数组、墓碑集合、压缩状态全部复位，并把 `hasReset` 置真供压缩器读取。`AddPQCommit` 等分支各自调 `out.SetCompressionPQData` 一族方法并 `SetCompressed(true)`，让恢复后的索引知道自己仍是压缩索引，不必重新量化。

### 第九步：从重放结果回到可用索引

`applyLoadedState` 先拿 `h.Lock()` 与 `h.shardedNodeLocks.LockAll()`，把 `state.Nodes()` 经 `convertEntityNodes` 转成内部顶点数组，设 `currentMaximumLayer` 与 `entryPointID`，解锁；再拿 `tombstoneLock` 装 `tombstones`。压缩状态分支很多：`state.Compressed()` 为真时把 `h.compressed` 置真、`h.cache` 丢弃置空，然后按 PQ / SQ / RQ 分支重建压缩器；PQ 分支里如果 `pqConfig.Segments == 0`（说明用户没设、当初是自动算的）就用数据里的维度补上。多向量且非 Muvera 的索引还要 `restoreDocMappings`，把文档编号到向量编号的映射从存储里读回。

`restoreFromDisk` 收尾时，只有真正加载出状态才记 `ObserveVectorIndexRestore`；空目录或只有空文件的新索引直接返回，`cachePrefilled` 置真，让后续压缩流程可以立刻进行。

### 第十步：压缩把日志收敛成"快照 + 少量排序文件"

`Compactor.RunCycle` 每轮做六件事：清理孤儿临时文件；`FileDiscovery.Scan`；`resolveOverlaps` 删掉被归并包含的文件；`convertToSorted` 把 raw/condensed 转成 sorted；重新扫描；`decideAction` 决定是 `ActionMergeSorted` 还是 `ActionCreateSnapshot` 或什么都不做。每一步都检查 `shouldAbort`，但正在写的那个文件一定跑完——`SafeFileWriter` 的临时文件若中途放弃会留下无法从函数内部清理的残渣。

`chooseAction` 的决策基于两个量：sorted 文件占快照加 sorted 总大小的比例 `sortedRatio`，以及配置里的 `SnapshotThreshold`（默认 0.20）与 `MaxFilesPerMerge`（默认 5）。没有快照时，sorted 文件超过 5 个就先归并、否则直接建初始快照；有快照时，比例超过阈值说明写放大可接受、值得建新快照（但文件太多仍要先归并），比例低于阈值就只归并多余的小文件。`createSnapshot` 把所有输入按 `StartTS` 排序、建多路迭代器、`NWayMerger` 归并、`SnapshotWriter` 经原子写落盘，成功后删掉输入文件——唯独跳过与输出同名的那个输入，理由前面已经讲过。

### 第十一步：备份把活动日志排除在一致性边界外

`HaltForTransfer` 调 `commitLog.PrepareForBackup(true)` 强制轮换，使已有文件全部变成只读；`SnapshotMutableFiles` 在遍历日志目录时按 `ActiveFilePath()` 的路径排除活动文件，并说明 HNSW 从不原地改写既有文件，所以不需要额外处理可变文件的快照。轮换后的新活动文件正在接收写入，不进备份集；备份恢复后用 `ResumeAfterBackup` 重新挂上维护周期。这条链保证"备份拷到的图"是某个时间戳之前的完整状态，而"当前服务写的图"继续在新文件里增长——两者通过时间戳衔接，这就是这套系统里最接近"版本对齐"的东西。


## 一次操作里数据怎么变

跟踪一次"新增第 1000 个节点并给它连三条边"的完整过程，看磁盘与内存各自留下什么。

1. **建节点**：`publishNode` 调 `AddNode(1000, level=1)`，`WALWriter` 写出类型字节与两个字段，进 32KB 缓冲；返回后才把 `nodes[1000]` 放进去并预热向量。此刻磁盘上未必已有这几字节——它们在 bufio 缓冲里。
2. **连边**：`writeLayer` 在节点锁内把第 0 层邻居改成 `[12, 57, 301]`，随后写 `ReplaceLinksAtLevel(1000, 0, [12,57,301])`；`connectNeighborAtLevel` 给每个邻居补反向边，写三条 `AddLinkAtLevel(12, 0, 1000)` 等。若某邻居层满，则先 `ClearLinksAtLevel` 再一组 `AddLinkAtLevel`。
3. **抬高入口**：如果这个节点的层数超过当前最高层，`SetEntryPointWithMaxLayer(1000, 1)` 先落日志，再改 `entryPointID` 与 `currentMaximumLayer`。
4. **轮换**：日志体积跨过 500MB 阈值，`switchCommitLogs` flush 加 sync 旧文件，用 `max(now, oldTS+1)` 命名新 raw 文件，切指针，关旧文件。旧文件从此只读，等待压缩。
5. **压缩**：维护周期里 `RunCycle` 发现若干 raw 文件，`convertToSorted` 把它们重放成按节点编号排序的 `.sorted` 文件；sorted 体量相对快照超过 20% 时 `createSnapshot` 合成新快照并删掉旧输入。
6. **崩溃与重启**：进程在步骤 2 与 5 之间被杀。重启后 `Load` 发现旧快照 + 若干 sorted + 最后一个 raw + live 文件，按 `StartTS` 排序，用快照 `EndTS` 跳过已覆盖的 WAL，逐条应用到 `DeserializationResult`；如果 live 尾部有半条 `AddLinkAtLevel`，截到最后一个有效记录并标记 `RecoveredFromCrash`。
7. **装回索引**：`applyLoadedState` 把顶点数组、入口点、墓碑、压缩器装回去。节点 1000 与它的三条边回来了；如果崩在那条没来得及写日志的边中间，那条边不在，但下一次插入会重新选邻居。

贯穿全过程的不变式只有一条：**日志里完整的记录，按时间顺序重放，得到的图与崩溃前内存里的图一致**。缓冲里未 flush 的字节、被截断的尾巴、被压缩流程删掉但已被快照覆盖的文件，都不破坏这条不变式。

再补两个容易忽略的观察点。第一，步骤 2 里的三条反向边如果崩在中间，可能出现"节点 1000 的第 0 层有邻居 12，但 12 还没来得及反连回来"的不对称状态；这不违反重建不变式，因为那三条 `AddLinkAtLevel` 里只有写出去的完整记录会被重放，而后续任何一次以 12 为源的插入或重连都会重新评估并补上这条边，图在后续写入中自愈。第二，步骤 5 的压缩改变的是磁盘文件集合，不改变图的逻辑内容：sorted 与 snapshot 由同一批记录重放得出，所以无论崩溃发生在压缩前还是压缩后，`Load` 重放出的顶点数组、入口点和墓碑集合都相同——差别只在恢复要读多少文件、花多长时间。这两点合起来解释了为什么这套系统敢把图结构的持久化完全交给日志：它不是追求每一刻的磁盘镜像都与内存逐字节相同，而是保证"任何完整记录都不会丢，任何丢失都能被后续写入补回"。

## 关键取舍

**日志顺序 vs 节点锁顺序。** `AddNode` 先日志后内存，保证"能被别人看到的节点一定已经可恢复"；`writeLayer` 先内存后日志，是因为邻居计算必须在节点锁内一次完成，中途插日志会让并发插入看到半更新的邻接表。两种顺序并存，换来的是各自临界区的最小化，代价是崩溃窗口的位置不统一——排障时必须逐条路径看，不能一概而论。

**接受尾部丢失 vs 每次 fsync。** 写入只走 bufio，只有轮换才 sync。如果每次结构变更都 fsync，百万节点建图的写放大不可接受；代价是崩溃可能丢最后几条边，而图结构本身有自愈性（后续插入重选邻居）。这是"图可重建"这个前提才允许的取舍——对象数据走 LSMKV 的 WAL，那里有更强的持久性保证。

**截断坏文件 vs 索引下线。** sorted/condensed 文件损坏时选择截到有效处并继续，而不是让整个索引加载失败。好处是一个坏段不会让整个 collection 不可用；代价是这段之后的记录丢失，召回 best-effort。压缩路径仍 fail closed，把"继续服务"的宽松限定在加载路径。

**阈值压缩 vs 实时压缩。** `SnapshotThreshold=0.20` 与 `MaxFilesPerMerge=5` 决定何时归并、何时建快照。阈值高则快照少、恢复时要重放的 sorted 文件多；阈值低则快照频繁、写放大高。默认值把两者折中在"排序文件占两成"处，同时用 5 个文件上限防止一次归并吞太多输入。

**计数器上界 vs 无上界。** `nodeIDLimit` 用文档计数器加 1<<24 的 slack 划一条线，越界记录当坏数据丢。好处是能把错位读取的半条日志挡住；代价是计数器本身落后太多时可能误伤合法的大编号——slack 的存在正是为了给这种落后留余量，且尾部会被 `saveTail` 留档以便事后核对。

## 边界与常见误解

- **以为磁盘上有一份独立"图文件"加一份日志、恢复时要对齐两者版本。其实没有独立图文件**：图的持久化形态就是提交日志目录里的 snapshot / sorted / raw / live，所谓的对齐是文件时间戳区间与快照 `EndTS` 的对齐。把这一点写反，后面整套恢复逻辑都会讲错。
- **以为所有结构变更都是"先写日志再改内存"。其实只有 `publishNode` / `insertInitialElement` 是这样**：`writeLayer` 与 `connectNeighborAtLevel` 是在节点锁内先改内存、再写日志。两者都在锁内，外部看不到中间态，但崩溃窗口不同。
- **以为重启时会往上次的活动日志尾部续写。其实 `init` 创建的是全新 raw 文件**：注释明说日志写入器从不追加已有文件，所以 `loadWALFile` 里对坏文件做截断不必担心"下次继续写坏"。
- **以为 `ReplaceLinksAtLevel` 与 `AddLinksAtLevel` 可以互换。其实前者是整层替换、后者是追加**：删除重连与超限重挑都依赖替换把旧边抹掉，用追加会让已删的边复活。
- **以为 `DeleteNode` 会把邻接表也清掉。其实它只把 `Nodes[id]` 置 nil 并记 `NodesDeleted`**：指向它的边靠墓碑与存在性检查在查询侧挡掉，物理清理由后台墓碑清理完成。
- **以为 `ResetIndex` 只是重置入口点。其实它清空入口点、层数、节点数组、墓碑集合和压缩状态**，是重放器里唯一的全局清空操作，压缩器还要靠 `hasReset` 把 reset 之前的旧文件全部丢弃。
- **以为恢复遇到坏文件就整张索引失败。其实加载路径选择截断并继续**，只有压缩路径对坏输入 fail closed；恢复结果里的 `RecoveredFromCrash` 就是这条宽松策略的标记。
- **以为 `AddNode` 里存着向量本体。其实只有编号和层数**：向量在 LSMKV 存储里，恢复出的顶点缓存是空的，首次访问才回查底层。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/vector/hnsw/commit_logger.go` | `hnswCommitLogger` / `HnswCommitType` / `switchCommitLogs` | 写方法模板、类型枚举、日志轮换的故障安全顺序 |
| `adapters/repos/db/vector/hnsw/insert.go` | `publishNode` / `insertInitialElement` | 先日志后内存的建节点路径 |
| `adapters/repos/db/vector/hnsw/neighbor_connections.go` | `writeLayer` / `connectNeighborAtLevel` | 节点锁内先改内存再记日志的连边路径 |
| `adapters/repos/db/vector/hnsw/startup.go` | `init` / `restoreFromDisk` / `applyLoadedState` | 恢复入口、加载器调用、状态装回索引 |
| `adapters/repos/db/vector/hnsw/compact/loader.go` | `Loader` / `Load` / `loadWALFile` / `nodeIDLimit` | 文件发现、过滤、排序、截断与节点上界 |
| `adapters/repos/db/vector/hnsw/compact/in_memory_reader.go` | `InMemoryReader` / `Do` / `readReplaceLinks` / `readDeleteNode` | 逐条重放成内存图的核心 switch |
| `adapters/repos/db/vector/hnsw/compact/wal_writer.go` | `WALWriter` / `WriteAddNode` / `WriteReplaceLinksAtLevel` | 定长头加变长载荷的二进制编码 |
| `adapters/repos/db/vector/hnsw/compact/compactor.go` | `Compactor` / `RunCycle` / `chooseAction` / `createSnapshot` | 日志收敛成快照与排序文件的周期 |

## 参考

- [Weaviate 官方仓库](https://github.com/weaviate/weaviate)：`adapters/repos/db/vector/hnsw` 与其中的 `compact` 子包，本页所有符号的出处。
- [Weaviate 文档：HNSW 索引配置](https://docs.weaviate.io/weaviate/database/schema/indexing)：图索引参数与持久化行为的官方说明。
- [HNSW 论文：Efficient and robust approximate nearest neighbor search using Hierarchical Navigable Small World graphs](https://arxiv.org/abs/1603.09320)：分层导航图与邻居选择的原始算法背景。

## 与主核 / AI 的关系

主核的向量索引层同样要在重启后恢复结构，但把"日志"与"索引文件"分成了不同实体；weaviate 的做法是把结构变更本身当成唯一真相，图不被单独持久化。两条路线对 AI 应用的启示不同。

1. **能被重建的状态不必单独持久化。** 图邻居是插入算法的产物，而不是原始数据。把"变更意图"记下来比重建整份结构省得多；给 agent 设计有状态的组件时，先分清哪些是可推导的中间态、哪些是不可丢失的输入。
2. **顺序敏感的状态要把顺序写进格式里。** 这里的记录没有版本号、没有校验和，靠文件时间戳与记录顺序定义最终状态。任何重排常量的改动都会让老日志失真，这类格式变更必须像协议升级一样对待。
3. **锁内的写入顺序决定了崩溃窗口。** 先日志后内存与先内存后日志各有理由，混用之前必须说明每条路径的取舍，否则排障时会把"丢一条边"误判成"日志写坏了"。
4. **宽松加载配严格写入是一条可用的组合。** 加载时截断坏文件保服务，压缩时对坏输入 fail closed 防扩散；把"继续服务"的边界划在读取侧，写入侧始终守住一致性。
5. **备份边界要落在文件轮换上。** 强制轮换让旧文件只读、活动文件排除出备份集，比给正在写的文件做快照简单得多。给 agent 设计备份流程时，"先切文件再拷"往往比"冻结写入"代价更低。
