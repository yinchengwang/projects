---
project: m3
page_type: overview
display_name: M3DB
repo: https://github.com/m3db/m3
license: Apache-2.0
language: Go
stars: 4910
stars_as_of: 2026-11-29
refs:
  - path: src/dbnode/storage/shard.go
    symbols: [dbShard, writeAndIndex]
  - path: src/cluster/placement/placement.go
    symbols: [Placement, InstancesForShard]
  - path: src/dbnode/encoding/m3tsz/encoder.go
    symbols: [NewEncoder, Encode]
---
## 一句话职责

M3DB 是 Uber 开源的**分布式时序数据库**：它把每个 series 按 murmur3 哈希到固定数量的 shard，把 shard 按 placement 分给多个副本节点，每个节点在本地用「commitlog（崩溃恢复）→ 内存块缓冲 → 时间块文件集（fileset）」三层组织数据，用 M3TSZ 压缩格式把块内数据点压成比特流，用 m3ninx 的倒排索引回答「哪些 series 匹配这些标签」，最后通过 PromQL / M3QL 两条查询入口把结果算成数据块。本目录 10 篇机制页覆盖它真正可验证的 10 个机制，分 5 组。

## 机制是什么

M3DB 的机制可以按五条主线切分，本目录的 10 篇机制页一一对应：

**A 分片与写路径。** `ShardSet` 把 series ID 折成 shard 号（`HashFn` 是 `murmur3.SeedSum32(seed, id) % length`，因此**哈希函数依赖 shard 总数**，重分区等于重洗牌）；单个 `dbShard` 用一个读写锁保护 `shardMap`，新 series 走**按 CPU 核分桶的异步插入队列**（`dbShardInsertQueue`），三级限流（每秒上限 / 批间退避 / 按核分桶）。写批路径 `db.writeBatch` 是三段式：逐条写 shard → 集中补索引 → 一次性提交 commitlog；一致性由 `topology` 包里的四个纯函数判定（写侧 one/majority/all，读侧另加两个 unstrict 变体）。

**B 提交日志与轮转。** commitlog 的默认组合是 `StrategyWriteBehind` + `FailureStrategyPanic`——「返回不代表落盘」但「出错立即崩」；每个 chunk 头 12 字节 = 长度 + 长度校验和 + 载荷校验和。落盘由 `flushManager` 四段顺序驱动：warm flush → commitlog 轮转 → snapshot → index flush，其中「先 flush 再 snapshot」是为了避免重复写；`retention.FlushTimeStart/End` 用纯函数算出可刷块区间（且公式里硬编码了「不刷当前块」）。

**C 索引与编码。** 倒排索引按时间块组织，block 有 open/sealed/closed 三态，sealed 之后写入被路由到冷写段而不是拒绝；可变段分前台/后台两层，一次写入必然伴随一次前台压缩（`foregroundCompactWithBuilder`），后台压缩则先做 GC 规划并跳过正在 GC 的段。M3TSZ 用 delta-of-delta 编码时间戳（等间隔采样时接近零比特）、用 10 的幂乘子把浮点转整数、用带 3/5 双阈值的滞后器跟踪有效位数。

**D 集群分配与修复。** placement 是**不可变快照 + etcd 单 key CAS**：每次变更 clone 出新对象、`Validate` 校验、`CheckAndSet` 写回，版本号由存储层返回；搬迁算法以 shard 为单位，优先级按 `Unknown → Initializing → Available` 的成本顺序，隔离组是硬约束。repair 按块**倒序**扫描元数据（大小 + 校验和），四路分支分类差异，两种策略（默认短路只修一个块、全扫到保留期尽头）。

**E 查询与聚合。** 查询引擎有三段式（compile → plan → execute）与两条互不相通的入口（`ExecuteProm` 直接转调 storage，`ExecuteExpr` 才走 block 流水线）；PromQL 用 AST 遍历，M3QL 用 PEG 文法驱动一个只有接口没有实现的 `scriptBuilder`。聚合侧 `aggregation.Type` 有 24 个有效值并压成一个 `uint64` 位图（`IDLen` 被 `init()` 的 panic 钉死为 1），三套累加器 `Counter` / `Gauge` / `Timer` 各管一类指标。

**盘点范围**：`.cache/repos/m3` 下 Go 源码全在 `src/`，排除 `_test.go` 后 1712 个文件、约 47.7 万行；含测试共 2789 个 `.go`、1077 个测试文件。体量分布（非测试文件数 / 行数）：`dbnode` 479 / 16.5 万、`query` 316 / 7.2 万、`aggregator` 123 / 2.8 万、`m3ninx` 118 / 2.0 万、`metrics` 113 / 2.9 万、`cluster` 99 / 2.8 万、`cmd` 112、`x` 208、`msg` 55、`m3em` 41。`--src-prefix` 因此取单一的 `src`。

## 怎么实现的

10 篇机制页按 5 组组织，每组 2 篇：

- **A-分片与写路径**：`a01-shard-series`（murmur3 分片集合与 shard 内 series 存储）、`a02-write-path-consistency`（写批路径与读写一致性级别）
- **B-提交日志与轮转**：`b01-commitlog`（提交日志的写等待策略与 chunk 校验）、`b02-flush-rotation`（flush 管理器的四段顺序与 block 轮转）
- **C-索引与编码**：`c01-inverted-index`（倒排索引 block 状态机与可变段合并）、`c02-m3tsz-encoding`（M3TSZ 的 delta-of-delta 时间戳与 int 优化）
- **D-集群分配与修复**：`d01-placement-allocation`（placement 版本化存储与 shard 搬迁算法）、`d02-repair`（副本元数据比对与 repair 两种策略）
- **E-查询与聚合**：`e01-query-engine`（查询引擎三段式与两条解析路径）、`e02-aggregation`（聚合类型矩阵与 64 位聚合 ID 压缩）

**读的顺序建议**：先读 A 组建立「shard 是归属单位、series 是存储单位」的双层直觉；再读 B 组看一条写怎么从内存走到文件集；C 组解释「文件里那些字节是什么」与「标签怎么查」；D 组是横向切面，回答「谁拥有哪些 shard」与「副本不一致怎么办」；E 组是出口，回答「查询怎么落到这些块上」。

**为什么这 10 个机制最可验证**：每篇的 refs 都指向有明确导出符号的文件，且符号都在正文里被真实解释。可数的常量包括：`chunkHeaderLen`（4+4+4）、`defaultBitSetLength = 65536`、`defaultFlushSize = 65536`、`defaultFlushInterval`（1 秒）、`MaximumQueueSizeQueueChannelSizeRatio = 8.0`、`maxMult = 6`、`numMultBits = 3`、`NumSigBits = 6`、`sigDiffThreshold = 3`、`sigRepeatThreshold = 5`、`maxOptInt = 10^13`、`bucketsCacheSize = 2`、`optimizedTimesArraySize = 8`、`defaultQueryDocsBatchSize = 256`、`IDLen = (maxTypeID)/64 + 1`；可数的枚举包括 `shard.State` 四态、`ReadConsistencyLevel` 六档、`ConnectConsistencyLevel` 五档、`blockState` 三态、`BlockType` 八值、`aggregation.Type` 的 24 个有效值。这些都能在源码里一眼核对，不依赖推断。

**selected 的 10 个机制在仓库里的位置是分散的**：`src/dbnode`（storage / persist / encoding / sharding / topology）、`src/cluster`（placement / shard / kv）、`src/query`（executor / parser / block）、`src/metrics/aggregation`、`src/aggregator/aggregation`。这正是 M3 的特征：**一个机制往往横跨「单节点存储」与「集群协调」两侧**，例如「写」在 `storage/shard.go`，「算几个副本算成功」在 `dbnode/topology/consistency_level.go`，「归属」在 `cluster/placement/`。

**未单独建页但作为上下文引用的目录**：`src/dbnode/client`（57 文件，会话与连接池）、`src/dbnode/network`（20 文件，RPC）、`src/dbnode/bootstrap` 与 `src/dbnode/storage/bootstrap`（首次装载数据）、`src/dbnode/namespace`（27 文件，保留期与索引配置）、`src/query/functions`（各类 PromQL 函数实现）、`src/query/storage`（存储抽象与 Prom 下推）、`src/m3ninx`（FST 段格式与 search 执行器）、`src/aggregator`（独立聚合服务的写回与选举）、`src/msg`（消息队列 producer/consumer）。

## 关键取舍

**源码事实：** `NewHashFn` 的取模除数是 shard 总数，`HashGen` 的类型签名就是「按长度生成哈希函数」；commitlog 默认 `StrategyWriteBehind` 而 `FailureStrategyPanic` 的注释写「the only correct behavior for M3DB nodes」；`ID()` 在 sealed 态把写入路由到冷写段而不是拒绝；`mutableSegments.WriteBatch` 里 memory builder 必须压成 FST 段才能被查询看到；`adjustOffset` 的注释承认「Prometheus rounds offsets up to step size」；`aggregation/id.go` 的 `init()` 里 `if IDLen != 1 { panic(...) }`；repair 的 `Compare` 对 `Checksum == nil` 直接 `continue` 并解释「防止乒乓」；`flushManager` 的 checkpoint 文件只在全程无错时才写。

**架构推论：**
- **M3DB 的「归属」外置、「数据」内嵌。** shard 归谁由 etcd 里的 placement 决定，数据本身完全本地（commitlog + fileset）。这让节点可以独立扩缩容，代价是元数据与数据分属两套一致性：placement 已是 v42 而节点可能还停在 v41 的 `Initializing`，中间那段靠 `Watch` 延迟与 `MarkShardsAvailable` 收敛。
- **「时间块」是贯穿全系统的唯一时间单位。** 缓冲按 blockStart 分桶（`bucketsCacheSize = 2`）、fileset 按 blockStart 命名、索引分块按 blockStart、flush 与 snapshot 按 blockStart 迭代、repair 按 blockStart 倒序。**「一张表」在物理上从不以整体形式存在**——它是「若干 shard × 若干时间块」的笛卡尔积。
- **默认值普遍押注「可用性优先」。** 写后端（不等待）、失败即 panic（不带坏状态跑）、bootstrap 走独立缓冲（不抢正常写的锁）、repair 跳过未合并数据（宁可不修）。四条默认值合起来表达一个取向：**宁可丢最后几秒数据，也不产生一个「看起来成功但其实不一致」的状态**。
- **每个性能优化都伴随一个显式的「异常态」。** 异步插队带来「数据已写、索引未生效」窗口；索引延后合并带来同样的窗口；warm flush 后 cold 写要靠 snapshot 追；repair 跳过的数据要靠下一轮补。**这些窗口都被写成了代码里的状态或注释，而不是留给运维发现**。

**而有一处主核明显更强：** 主核 `engine/db/` 是**单进程、单套锁、单套 WAL、单套事务**的数据库内核：`latch_lock()/latch_unlock()` 成对、xid 显式传参、catalog 与数据页在同一个 pager 下、MVCC 可见性集中在 `txn/mvcc.c`、崩溃恢复只需从 `wal_flushed_lsn` 之后重放。**「这条数据现在能不能读、写到哪了」在主核里各只有一个答案来源。** M3DB 要把同一个问题拆成四问：分片归属（placement 版本）、副本数（一致性级别）、持久化进度（三套独立标记：warm flush 的 version bucket、snapshot 的 uuid+commitlog 配对、index 的 `.info` Entries）、索引可见性（是否已压成 FST 段）。这是分布式分片存储的固有代价，但对 agent 意味着读码成本高一个量级：**任何「数据不一致」的排查在主核里是单文件，在 M3DB 里要跨 4 个包**。

## 源码落点

盘点与选择依据（路径均在 `.cache/repos/m3` 下，源码前缀统一为 `src`）：

- `src/dbnode/sharding/`（3 文件）—— `shardset.go` 的 `NewShardSet` / `NewHashFn` / `DefaultHashFn` / `validateShards`，`types.go` 的 `ShardSet` / `HashFn` / `HashGen` 三个声明。
- `src/cluster/shard/` —— `types.go` 的 `State` 四态（`Unknown` / `Initializing` / `Available` / `Leaving`）与 `Shard` 接口的 `CutoverNanos` / `CutoffNanos` / `SourceID` / `RedirectToShardID`，`shard.go` 的 `NewShard` / `NewShards` / `Clone`。
- `src/dbnode/storage/`（171 文件）—— `shard.go` 的 `dbShard` / `writeAndIndex` / `writableSeries`、`shard_insert_queue.go` 的 `dbShardInsertQueue` / `insertLoop` / `Insert`、`entry.go` 的 `Entry` 三接口与引用计数、`database.go` 的 `writeBatch` 三段式、`flush.go` 的四段 `Flush`、`index.go` 的 `nsIndex` / `flushBlock`、`series/series.go` 的 `dbSeries.Write` 与 bootstrap 分支、`series/buffer.go` 的 `dbBuffer` / `BufferBucketVersions` / `WarmFlush`、`block/block.go` 的 `dbBlock`、`repair.go` 的 `dbRepairer` / `shardRepairer`、`repair/types.go` 的 `Type` / `Strategy` 两组枚举、`repair/metadata.go` 的 `replicaMetadataComparer.Compare` 四路分支。
- `src/dbnode/persist/fs/`（62 文件）—— `fs.go` 的后缀常量（`InfoFileSuffix` / `DigestFileSuffix` / `CheckpointFileSuffix`）与 `filesetFilePattern`、`files.go` 的 `FileSetFile` / `ReadInfoFiles` / `FilesetPathFromTimeAndIndex`、`write.go` 的 `WriteAll` / `writeIndex` / `writeSummariesEntry` / `writeInfoFileContents` / `Close` 的「无错才写 checkpoint」、`commitlog/` 的 `commitLog` / `writer` / `reader` / 五组默认值常量。
- `src/dbnode/encoding/m3tsz/` —— `encoder.go` 的 `Encode` / `writeFirstValue` / `writeNextValue` / `writeIntVal` / `writeIntSigMult`、`timestamp_encoder.go` 的 `TimestampEncoder` / `writeDeltaOfDeltaTimeUnitUnchanged`、`m3tsz.go` 的全部 opcode 与 `convertToIntFloat`、`int_sig_bits_tracker.go` 的滞后器、`iterator.go` 的 `readerIterator.Next` / `readIntValDiff`。
- `src/dbnode/topology/consistency_level.go` —— 四组枚举与四个判定函数（`WriteConsistencyAchieved` / `ReadConsistencyAchieved` / `ReadConsistencyTermination` / `NumDesiredForReadConsistency`）。
- `src/cluster/placement/`（28 文件）—— `placement.go` 的 `Placement` / `Validate`、`storage/storage.go` 的 `CheckAndSet` 四步、`algo/sharded.go` 的五个动作、`algo/sharded_helper.go` 的 `placeShards` / `moveOneShard` / `mostUnderLoadedInstance` / `optimize`、`placements.go` 的历史快照。`src/cluster/kv/etcd/store.go` 的 `CheckAndSet` / `Watch` / `Commit`。
- `src/query/`（316 文件）—— `executor/engine.go` 的 `ExecuteProm` 与 `ExecuteExpr`、`executor/request.go` 的三段、`executor/state.go` 的 `GenerateExecutionState` 与 `createNode`、`parser/promql/parse.go` 的 `walk` / `adjustOffset` / 两个 lazy 变换、`parser/m3ql/grammar.peg.go` 的 `pegRule` 与 `m3ql.Execute`、`parser/m3ql/types.go` 的 `scriptBuilder`、`block/types.go` 的 `BlockType` / `Block` / `StepIter` / `SeriesMeta`。
- `src/metrics/aggregation/`（7 文件）—— `type.go` 的 24 个有效类型与三个 `IsValidFor*`、`id.go` 的 `IDLen` / `ID` / `ToProto` / `init()` panic、`id_compress.go` 的 `Compress`。`src/aggregator/aggregation/` 的 `counter.go` / `gauge.go` / `timer.go` / `common.go`。
- 未建页但作为上下文引用的目录：`src/dbnode/client`（会话与连接池、`fetch_tagged_results_accumulator.go` 的一致性收敛）、`src/dbnode/bootstrap*`（首次装载）、`src/dbnode/namespace`（保留期与索引配置）、`src/dbnode/network`（RPC）、`src/m3ninx`（FST 段与 search 执行器）、`src/query/functions`（PromQL 函数）、`src/query/storage`（Prom 下推）、`src/aggregator`（独立聚合服务的写回与 `election_mgr.go` 的选主）、`src/msg`、`src/m3em`。

## 参考

- [M3DB 官方文档](https://m3db.io/docs/)
- [M3DB 架构总览](https://m3db.io/docs/architecture/overview/)
- [M3DB 集群与 placement 操作](https://m3db.io/docs/operational_guide/placement/)
- [M3DB GitHub 仓库](https://github.com/m3db/m3)
- [Gorilla 时序压缩论文](https://www.vldb.org/pvldb/vol8/p1816-teller.pdf)
- [Prometheus PromQL 官方文档](https://prometheus.io/docs/prometheus/latest/querying/basics/)

## 与主核 / AI 的关系

主核 `engine/db/` 与 M3DB 代表两种截然不同的数据库实现策略：**单进程事务内核** 与 **分片复制的分布式时序引擎**。对照两者，给 agent 五条工程启示：

1. **先确定「工作单元」，再谈其它一切。** 主核的工作单元是「页 + 事务」，M3DB 的工作单元是「shard × 时间块」。定了工作单元，分片、缓冲、文件命名、flush 迭代、repair 扫描全都跟着定。agent 接手陌生代码库时，第一件该问的就是「这里的工作单元是什么」——而不是先看 `main`。M3DB 里 `bucketsCacheSize = 2`（只缓存当前块与前一块）就是「工作单元 = 时间块」这条判断的直接后果。
2. **压缩格式一经落盘就是不可回退的契约，必须把兼容策略与容量上限写成代码。** 主核用 `wal_hdr.h` 的 32 字节文件头 + 五字段校验把「版本不兼容」变成开库错误；M3DB 的 `aggregation/id.go` 用 `init()` 里 `if IDLen != 1 { panic(...) }` 把「聚合类型不能超过 64 个」变成启动期崩溃。**两者是同一个思路的两种实现：把不可回退的假设变成会立刻炸的检查，而不是文档里的一句话。**
3. **每一条「跳过 / 晚点再做」都要有注释和指标。** M3DB 有三处典型：commitlog 的 `StrategyWriteBehind`（1 秒/64 KB 才刷）、repair 对 `Checksum == nil` 的直接 `continue`（注释解释「防止乒乓」）、索引的「memory builder 未压成 FST 段则不可查」。三处都是主动放弃某条保证，且都配了指标（`maxBlocksSnapshottedByNamespace`、`IncValuesOutOfOrder`、`errUnableToWriteBlockConcurrent`）。主核若要引入任何异步或延迟，同样必须同时给出「放弃了什么」与「怎么观测」。
4. **分布式带来的每一条「新失败模式」都要有显式类型。** `ReadConsistencyLevelUnstrictMajority` / `errNotEnoughIsolationGroups` / `errRepairInProgress` / `ErrCommitLogQueueFull` 这类名字的共同点是「在单进程内核里不存在」。**agent 写分布式代码时，如果错误枚举里没有出现这类状态，说明还没想清楚。** 反过来，主核的 `E_*` 码表里没有「副本不够」这个错误，是因为它根本没有副本——这个「缺项」是正确的。
5. **常量的理由比常量的值更重要。** `defaultBacklogQueueSize = 1024 * GOMAXPROCS(0)` 是按核放大的积压上限、`MaximumQueueSizeQueueChannelSizeRatio = 8.0` 是上限与 channel 容量的比例、`sigDiffThreshold = 3` 与 `sigRepeatThreshold = 5` 是「多小算小」与「连续几次才降」、`bucketsCacheSize = 2` 是对写入局部性的赌注、`optimizedTimesArraySize = 8` 是「一次 tick 里要移除几个桶」的预估。主核的 `#define` 若有调优来源，注释里必须留证据——否则下一个人（或下一个 agent）会随手改掉。
