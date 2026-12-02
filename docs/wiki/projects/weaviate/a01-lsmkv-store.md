---
project: weaviate
feature: lsmkv-store
title: LSM 存储与索引桶
page_type: feature
schema_version: 1
refs:
  - path: adapters/repos/db/lsmkv/store.go
    symbols: [Store, AcquireBucketForRead, AcquireBucketConsistentViewForRead]
  - path: adapters/repos/db/lsmkv/bucket.go
    symbols: [Bucket, flushAndSwitchMu, lifetimeLock]
  - path: adapters/repos/db/lsmkv/strategies.go
    symbols: [StrategyReplace, StrategyInverted, StrategyRoaringSet, DefaultSearchableStrategy]
  - path: adapters/repos/db/lsmkv/commitlogger.go
    symbols: [memtableCommitLogger, lazyCommitLogger, walPath]
---
## 一句话职责

把 shard 内的对象、属性、倒排词项装进同一套 LSM 存储：多个 bucket 各有策略，写前经 WAL 落盘，读时固定 bucket 生命周期。

## 机制是什么

Weaviate 的存储核心是自研 LSM 引擎 `lsmkv`（`adapters/repos/db/lsmkv/`）。`Store` 文档注释说它「groups multiple buckets together, it *owns* one folder on the file system」——一个 shard 目录由若干 bucket 组成：对象 bucket、属性 bucket、倒排 bucket、向量 bucket 等。

**同一套 memtable→WAL→segment 机制服务不同数据类型**，靠的是策略枚举（`strategies.go`）：

- `StrategyReplace`：一键一值、幂等 PUT，用于对象主数据；
- `StrategySetCollection`：一键多无序值；
- `StrategyMapCollection`：一键多键值对，是旧版 BM25 倒排；
- `StrategyRoaringSet` / `StrategyRoaringSetRange`：位图与范围过滤索引；
- `StrategyInverted`：带 BlockMax WAND 的新版倒排（BM25 全文）。

`DefaultSearchableStrategy(useInvertedSearchable bool)` 在 `StrategyInverted` 与 `StrategyMapCollection` 之间选默认全文策略——**同一逻辑索引可以落在不同物理策略上**，由迁移状态决定。

第二个要点是**读路径的生命周期固定**：`Store.AcquireBucketForRead` 用 `bucketAccessLock.RLock()` 找 bucket，再拿 `b.lifetimeLock.RLock()`，返回释放函数；`AcquireBucketConsistentViewForRead` 进一步把 segment 视图与 bucket pin 合成一个 view，释放时一起 drop。

## 怎么实现的

`Bucket`（`bucket.go`，3148 行）的结构体注释给出两条不变量：

1. `lifetimeLock` 让一次读 pin 住 bucket；`Shutdown` 先拿 `Lock()` 排空所有 pin 再 unmap segment——**注释明确说不能加 drain 超时，因为「timeout-then-free would SEGFAULT a reader」**。锁序是「lifetimeLock OUTER, flushLock INNER」。
2. `flushAndSwitchMu` 串行化 `FlushAndSwitch`：两个调用者重叠时，第二个的 `atomicallySwitchMemtable` 看到 `active.Size() == 0` 早退，第一个仍在刷 `b.flushing`，随后的 `CursorOnDisk` 就会漏数据（注释指向 GH issue 212）。锁序「flushAndSwitchMu MUST be acquired BEFORE flushLock」。

**WAL 在 `commitlogger.go`**：接口 `memtableCommitLogger` 定义 `writeEntry` / `put` / `append` / `add` / `walPath` / `flushBuffers` / `sync` 等方法；`lazyCommitLogger` 第一次写时才 `mayInitCommitLogger()` 调 `newCommitLogger(path, strategy, 0)`，文件不存在时创建；`walPath(path)` 简单拼 `path + ".wal"`。写先落 WAL，再进 memtable；flush 把 memtable 变成 segment 后 WAL 可回收。

`Store` 的 teardown 注释同样强调：「no teardown path may hold bucketAccessLock across a draining bucket.Shutdown — deregister first, then drain outside the lock, or the whole store deadlocks」。这些注释不是泛泛而谈，而是对真实死锁/segfault 事故的防御。

## 关键取舍

**源码事实：** `adapters/repos/db/lsmkv/bucket.go`（3148 行）注释「Order: lifetimeLock OUTER, flushLock INNER」「timeout-then-free would SEGFAULT a reader」「flushAndSwitchMu MUST be acquired BEFORE flushLock」，并记下 issue 212 的漏数据场景。`adapters/repos/db/lsmkv/strategies.go`（146 行）列出六种策略，`strategyUsesSharedIndexWriter` 让 RoaringSet/Inverted 不走二级索引 writer。`adapters/repos/db/lsmkv/commitlogger.go`（452 行）`lazyCommitLogger` 把 WAL 创建推迟到第一次写。

**架构推论：** 「一个引擎六种策略」复用 WAL/segment/compaction，代价是策略分支散落热路径（源码多次为 inlining budget 拆慢路径）。「读固定视图」用显式 pin 换取无锁一致性，代价是释放契约必须由调用者遵守。

**架构推论：** 「不设 drain 超时」说明宁可阻塞也不能让 reader 访问已 unmap 的内存——**正确性优先于可用性**。

**架构推论：** 「默认策略可切换」让 BM25 索引格式可迁移，代价是查询端要同时理解 MapCollection 与 Inverted。

**而有一处主核明显更强：WAL 状态可查询。** PG 有 `pg_stat_replication` 的 `sent_lsn`/`replay_lsn`、`pg_current_wal_lsn()`；Weaviate 的 WAL 恢复逻辑正确，但没有系统视图回答「刷到哪里、还差多少」。

对 agent 的五条启示：其一，多种数据类型可共用一套 durable log；其二，读写锁序要写进注释并测试；其三，一致性读最好用显式 pin；其四，后台合并要串行化；其五，恢复进度要可观测。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `adapters/repos/db/lsmkv/store.go` | `Store` | 桶集合、目录所有者 |
| `adapters/repos/db/lsmkv/store.go` | `AcquireBucketForRead` | 读前 pin bucket（lifetimeLock） |
| `adapters/repos/db/lsmkv/store.go` | `AcquireBucketConsistentViewForRead` | bucket 与 segment 视图一起固定 |
| `adapters/repos/db/lsmkv/bucket.go` | `Bucket` | active/flushing memtable + SegmentGroup |
| `adapters/repos/db/lsmkv/bucket.go` | `flushAndSwitchMu` | 串行化 FlushAndSwitch |
| `adapters/repos/db/lsmkv/bucket.go` | `lifetimeLock` | 读 pin / Shutdown 排空 |
| `adapters/repos/db/lsmkv/strategies.go` | `StrategyReplace` | 对象主数据策略 |
| `adapters/repos/db/lsmkv/strategies.go` | `StrategyInverted` | BlockMax WAND 倒排策略 |
| `adapters/repos/db/lsmkv/strategies.go` | `StrategyRoaringSet` | 位图过滤索引策略 |
| `adapters/repos/db/lsmkv/strategies.go` | `DefaultSearchableStrategy` | MapCollection/Inverted 默认切换 |
| `adapters/repos/db/lsmkv/commitlogger.go` | `memtableCommitLogger` | WAL 写接口 |
| `adapters/repos/db/lsmkv/commitlogger.go` | `lazyCommitLogger` | 首次写才建 WAL 文件 |
| `adapters/repos/db/lsmkv/commitlogger.go` | `walPath` | `<path>.wal` |

## 参考

- [Weaviate 源码：lsmkv/store.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/lsmkv/store.go)
- [Weaviate 源码：lsmkv/bucket.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/lsmkv/bucket.go)
- [LSM Tree 综述](https://www.cs.umb.edu/~poneil/lsmtree.pdf)
- [PostgreSQL WAL 文档](https://www.postgresql.org/docs/current/wal-intro.html)

## 与主核 / AI 的关系

`lsmkv` 与主核（多模态数据库内核 `engine/db/`）在「**一份 durable log + 多种物理策略**」这个问题上同构。

**其一，桶策略 vs 表访问方法。** `StrategyReplace`/`StrategyInverted` 对应 PG 的 `TableAmRoutine`/`IndexAmRoutine`——同一 CRUD 接口挂不同物理布局，planner/查询层不关心底层。

**其二，WAL 与刷盘。** `memtableCommitLogger` + `.wal` 对应 PG 的 WAL 与检查点；`lazyCommitLogger` 的懒创建相当于「没有写就不分配 WAL 段」。

**其三，读固定视图 vs MVCC 快照。** `AcquireBucketConsistentViewForRead` 把 bucket 与 segment 引用一起 pin，对应 PG 的 MVCC 快照持有 xmin/xmax——**读期间底层结构不能消失**。

**其四，锁序纪律。** `lifetimeLock` 外、`flushLock` 内对应 PG 的 `BufferContentLock` 与 `lwlock` 分级；两者都把锁序写进注释防死锁。

**其五，后台刷盘串行化。** `flushAndSwitchMu` 对应 PG 的 `Checkpointer` 互斥——**同一批脏页只能有一个刷盘者**。

**而有一处主核明显更强：WAL 与刷盘进度可查询。** PG 有 `pg_stat_replication.sent_lsn/replay_lsn` 与 `pg_current_wal_lsn()`；Weaviate 没有系统视图回答「刷到哪里、还差多少」。

对 agent 的五条启示：其一，异构数据可共用 durable log；其二，锁序要注释加测试；其三，一致性读用显式 pin；其四，后台合并要串行化；其五，恢复进度要可观测。
