---
project: m3
feature: write-path-consistency
title: 写批路径与读写一致性级别
page_type: feature
schema_version: 1
refs:
  - path: src/dbnode/storage/database.go
    symbols: [writeBatch, WriteBatch, commitLog, SetSkipWrite]
  - path: src/dbnode/topology/consistency_level.go
    symbols: [ConsistencyLevel, ReadConsistencyLevel, WriteConsistencyAchieved, ReadConsistencyAchieved, ReadConsistencyTermination]
  - path: src/dbnode/client/session.go
    symbols: [WriteConsistencyAchieved, ReadConsistencyTermination, NumDesiredForReadConsistency]
  - path: src/dbnode/storage/series/series.go
    symbols: [NewDatabaseSeries, Write, ReadEncoded, bootstrapWrite]
---
## 一句话职责

这一篇讲 M3DB 的**写入编排**与**副本够不够**这两件事：`db.writeBatch` 负责把一个写批拆成「逐条写 shard → 集中补索引 → 一次性提交 commitlog」三段，`topology` 包里那组纯函数负责判定「几个副本应答了才算成功」。前者是单节点内的顺序问题，后者是客户端与多副本之间的等待问题。它不负责 commitlog 文件的字节格式（那是 `persist/fs/commitlog`），也不负责副本之间事后怎么对齐（那是 repair）。

## 机制是什么

写路径是**三段式且刻意延迟的**。`writeBatch` 遍历 `writes.Iter()`，每条记录调用 `n.Write` 或 `n.WriteTagged`（带标签时用 `convert.NewEncodedTagsMetadataResolver` 解析标签），拿到一个 `SeriesWrite` 结构体；这个结构体不是数据本身，而是**给 commitlog 与索引用的元数据**（`ts.Series` + `WasWritten` + `NeedsIndex` + `PendingIndexInsert`）。三段分别是：① 逐条写内存（可能异步、可能失败）；② 把本批所有待插入索引项用 `n.WritePendingIndexInserts(pending)` **一次性**提交——注释写的是「to limit lock contention」；③ 整批交给 `d.commitLog.WriteBatch(ctx, writes)`。

一致性级别是**两组独立的枚举 + 一组纯判定函数**。写侧 `ConsistencyLevel` 只有 `One` / `Majority` / `All`（外加一个内部 `consistencyLevelNone`）；读侧 `ReadConsistencyLevel` 有六个值：`ReadConsistencyLevelNone` / `ReadConsistencyLevelOne` / `ReadConsistencyLevelUnstrictMajority` / `ReadConsistencyLevelMajority` / `ReadConsistencyLevelUnstrictAll` / `ReadConsistencyLevelAll`。所谓 unstrict，注释写得非常清楚：**先按严格级别去等，等不到就退化成「至少有一个成功就返回」**。另有一个 `ConnectConsistencyLevel` 专管「连集群时至少连上几个节点」，五档（`Any` / `None` / `One` / `Majority` / `All`），`Any` 的策略注释是「attempt to connect to all, then the majority, then one and then none」。

三个枚举各配一套 `Valid*` 与 `Validate*`：`ValidConsistencyLevels()` / `ValidConnectConsistencyLevels()` / `ValidReadConsistencyLevels()` 三个函数都**返回副本**，注释统一解释为 `to avoid callers mutating the set of valid read consistency levels`——**不做防御性拷贝的话，任何调用方一次 `append` 就能污染全局合法集合**。`ConnectConsistencyLevel` 管的是另一件事：连接阶段至少连上几个节点，`Any` 的策略注释是「attempt to connect to all, then the majority, then one and then none」，即它自己有一条降级链，而不是单一阈值。

三个判定函数各管一件事，互不替代：`WriteConsistencyAchieved` 判「回执够不够」；`ReadConsistencyTermination` 判「是否可以提前收工」（`success >= majority` 就停，`All` 则必须 `remaining == 0`）；`ReadConsistencyAchieved` 判「最终是否达标」（`ReadConsistencyLevelUnstrictMajority` 只要 `numSuccess > 0`）。`NumDesiredForReadConsistency` 则回答「最多需要几份数据」——用于**提前截断解码量**。

## 怎么实现的

**每条写都能表达「跳过」与「失败」两种非成功态。** `writeBatch` 里失败会 `errHandler.HandleError(write.OriginalIndex, err)` 并 `writes.SetError(i, err)` 后 `continue`——**一条失败不中断整批**，错误按调用方给的原始下标回报。成功时 `writes.SetSeries(i, seriesWrite.Series)`；若 `!seriesWrite.WasWritten` 则 `writes.SetSkipWrite(i)`。这条「显式跳过」是必要的：注释说明当写是异步的、无法确定是否成功时，**宁可写 commitlog**（`wasWritten = true` 的默认值就是「往保守方向猜」）。

**索引插入必须延后合并。** `writeAndIndex` 在写成功后才判断 `entry.NeedsIndexUpdate(...)`，并把待插入项作为 `PendingIndexInsert` 返回，而不是当场写索引。原因写在 `writeBatch` 的注释里：集中一次 `WritePendingIndexInserts` 能把 N 次索引锁竞争压成 1 次。代价是「数据已可见但索引还没生效」有一个极短窗口。

**commitlog 也可以完全不用。** 若 `!n.Options().WritesToCommitLog()`，`writeBatch` 直接 `writes.Finalize()` 返回——批对象必须在此归还池子，因为不再有 commitlog 替它做这件事。

**一致性判定在客户端侧收敛。** `session.writeConsistencyResult` 把 `enqueued - resultErrs` 当成功数交给 `WriteConsistencyAchieved`，不满足就返回 `newConsistencyResultError`；读侧 `readConsistencyResult` 同样。**「什么时候可以停止等待」与「最终是否成功」是两个检查点**：`ReadConsistencyTermination` 在每次回执后判断，`CompareAndSwapInt32(&wgIsDone, 0, 1)` 保证 `allCompletionFn` 只跑一次。这段代码有一条很重要的注释：`pending` 递减必须放在 `success` 递增之后，否则可能把 `results[:success]` 里还是 nil 的槽位交出去——一个纯粹由竞态顺序导致的空指针。

**解码量按需截断。** 拿到足够回执后，`NumDesiredForReadConsistency(readLevel, numReplicas, majority)` 给出「理论上够用几份」，若它小于已成功份数就只取前几份，注释是 `Avoid decoding more data than is required to satisfy the consistency guarantees.`

**写 bootstrap 数据要绕开 series 锁。** `dbSeries.Write` 里判 `wOpts.BootstrapWrite` 后走 `bootstrapWrite`，用一条独立缓冲加独立 `bootstrap` 锁。注释的理由是：正常写入正在高频打这把 series 锁，bootstrap 若共用会「significantly interrupt write latency and cause entire DB to stall」。

## 关键取舍

**源码事实：** `WriteConsistencyAchieved` 对未知级别直接 `panic`；`ReadConsistencyAchieved` 里 `ReadConsistencyLevelNone` 无条件返回 `true`，而 `ReadConsistencyLevelUnstrictMajority` / `ReadConsistencyLevelUnstrictAll` 都退化成 `numSuccess > 0`；`ReadConsistencyTermination` 对 `ReadConsistencyLevelAll` / `ReadConsistencyLevelUnstrictAll` 一律 `return doneAll`（即 unstrict 在终止判定上并不提前收工，只在达标判定上放宽）；`writeBatch` 对每条写都调 `SetSeries`，注释解释 series ID 的生命周期要长于请求 span，为异步 commitlog 服务；`db.Write` 在 `!n.Options().WritesToCommitLog() || !seriesWrite.WasWritten` 时直接返回 nil。

**架构推论：**
- **「终止」与「达标」必须分开建模。** 若只有一个函数，`ReadConsistencyLevelUnstrictAll` 这种「尽力等全部、等不到也算过」的级别就写不出来。M3DB 把它拆成两个函数，代价是调用方必须两处都调——这也是 `session.go` 里那段 CAS 逻辑存在的原因。
- **跳过写（`SetSkipWrite`）是一等状态。** 它区分「这条数据写失败了」与「这条数据不需要写日志」，否则 commitlog 会把失败当成功、或把重复数据重复落盘。任何「批量 + 逐条结果」的接口都需要这种第三态。
- **索引延后合并是为吞吐让路。** 集中插入把锁竞争从 O(N) 降到 O(1)，代价是一个短暂的「数据可见、索引未更新」窗口。这个窗口在时序库可接受，因为它只影响「新 series 能否被标签查询找到」，不影响已存在 series 的数据读取。
- **bootstrap 走独立锁是正确的隔离，但代价是内存翻倍。** 一次 bootstrap 期间同一 series 可能同时存在正常缓冲与 bootstrap 缓冲，合并发生在 bootstrap 结束时。

**而有一处主核明显更强：** 主核 `engine/db/` 的写路径是**一个事务内的一条串行路径**：`spi/` 层开事务拿 xid，`storage/heap.c` 定位页槽，`wal/wal.c` 追加日志帧，`wal/wal_group.c` 做批量提交，提交点由 `txn/txn.c` 一处决定，MVCC 可见性由 `txn/mvcc.c` 一处判定。**「这条写成功了吗」在主核里只有一个答案来源**：WAL 是否 fsync 完成。M3DB 这里要跨三层判断：`seriesWrite.WasWritten`（内存写是否落地）、`commitlog` 的 `StrategyWriteWait` / `StrategyWriteBehind`（是否等刷盘）、`WriteConsistencyAchieved`（几个副本应答）。三个判断各有一个布尔值，组合起来有 8 种状态，其中「异步写 + 写后端 + 只看 one」这一种意味着**调用方拿到 nil 错误时数据可能既没落盘也没到多数副本**。主核的 `wal_group.c` 批量提交至少保证「返回即持久」，这条不变式在 M3DB 里是需要显式配置才能得到的。

## 源码落点

- `src/dbnode/storage/database.go` —— `db.writeBatch` 的三段编排（逐条写 / `WritePendingIndexInserts` 集中补索引 / `commitLog.WriteBatch`）、`SetSeries` 与 `SetSkipWrite` 的两个分支、`Write` 与 `WriteTagged` 的单条版本、`BatchWriter` 从 `writeBatchPool` 取批对象。包级错误 `errWriterDoesNotImplementWriteBatch`。
- `src/dbnode/topology/consistency_level.go` —— 四组枚举与四个判定函数：`ConsistencyLevel`（`ConsistencyLevelOne` / `ConsistencyLevelMajority` / `ConsistencyLevelAll`）、`ConnectConsistencyLevel` 五档、`ReadConsistencyLevel` 六档、`WriteConsistencyAchieved` / `ReadConsistencyAchieved` / `ReadConsistencyTermination` / `NumDesiredForReadConsistency`，以及 `ParseReadConsistencyLevel` 与各自的 `MarshalYAML` / `UnmarshalYAML`。文件末尾的字符串常量为 `unknown` / `anyStr` / `all` / `unstrictAll` / `one` / `none` / `majority` / `unstrictMajority`。
- `src/dbnode/client/session.go` —— `writeConsistencyResult` 与 `readConsistencyResult`、`allCompletionFn` 的 CAS 单次收敛、`NumDesiredForReadConsistency` 对解码量的截断、以及那条「pending 递减必须在 success 递增之后」的注释。
- `src/dbnode/storage/series/series.go` —— `dbSeries.Write` 的 bootstrap 分支、`bootstrapWrite` 如何绕开正常 series 锁、`ReadEncoded` 用 `NewReaderUsingRetriever` 串起内存缓冲与磁盘块。

## 参考

- [M3DB 官方文档：写入与一致性](https://m3db.io/docs/architecture/consistency/)
- [M3DB 官方文档：集群操作](https://m3db.io/docs/operational_guide/cluster_management/)
- [m3db/m3 GitHub 仓库](https://github.com/m3db/m3)
- [CAP 定理与可调一致性](https://en.wikipedia.org/wiki/CAP_theorem)

## 与主核 / AI 的关系

主核 `engine/db/` 用「WAL 提交点 + MVCC 可见性」两个机制回答「写成功了吗、读得到吗」；M3DB 用「跳过态 + 一致性级别函数」回答同一问题。对照两者，给 agent 五条工程启示：

1. **批量接口必须能逐条表达「成功 / 失败 / 跳过」。** `writes.SetError` / `SetSeries` / `SetSkipWrite` 三态缺一不可，且错误要带上调用方的 `OriginalIndex`。主核若给 `spi/` 加批量写入，返回值不能只有一个 `int` 计数。
2. **两阶段判定要显式拆开，不要合并成一个布尔。** `ReadConsistencyTermination`（能否收工）与 `ReadConsistencyAchieved`（是否达标）分开，才能表达 unstrict 语义。主核的 `latch_*` / `txn_*` 里若要加「尽力而为」的读路径，同样需要两个检查点。
3. **竞态顺序要写进注释，而不是只靠代码正确。** `session.go` 里那条「先递增 success 再递减 pending」的注释，是这段代码唯一可审查的形式化说明。主核 `txn/mvcc.c` 里类似的顺序依赖，也应当有等价注释。
4. **一次请求内的引用生命周期要显式延长。** `SetSeries` 的存在是因为 commitlog 异步、需要 series ID 活得比请求长。主核的 `wal/` 若做异步刷盘，也必须把日志项持有的 key 与值引用显式化，否则会出现悬垂指针。
5. **隔离「慢路径」要用独立锁而不是放宽主锁。** bootstrap 走独立缓冲与独立锁，才没有把正常写拖下水。主核的 `catalog_load.c` 与 `heap_compact.c` 这类离线路径，同样应当避免与在线写共用同一把 `latch`。
