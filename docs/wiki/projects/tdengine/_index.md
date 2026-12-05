---
project: tdengine
page_type: overview
display_name: TDengine
repo: https://github.com/taosdata/TDengine
license: AGPL-3.0
language: C
stars: 25203
stars_as_of: 2026-11-23
refs:
  - path: source/dnode/vnode/src/vnd/vnodeOpen.c
    symbols: [vnodeOpen, vnodeGetPrimaryDir]
  - path: source/libs/wal/src/walMeta.c
    symbols: [walGetLastVer, walGetCommittedVer, walGetAppliedVer]
  - path: source/dnode/vnode/src/tsdb/tsdbMemTable.c
    symbols: [tsdbInsertTableData, tsdbGetOrCreateTbData]
  - path: source/dnode/vnode/src/tsdb/tsdbMerge.c
    symbols: [tsdbDoMerge, tsdbMergerOpen]
  - path: source/libs/parser/src/parser.c
    symbols: [qParseSql, qAnalyseSqlSemantic]
  - path: source/libs/planner/src/planner.c
    symbols: [planCreateAllLogicPlans, planOptimizeAllLogicPlans]
---
## 一句话职责

TDengine 是面向工业物联网的时序数据库：它把「设备」建模成子表、把「设备类型」建模成超级表，用自研的列式文件（数据文件 + 多级 STT）存时序数据，用 WAL 保崩溃一致性，mnode 管全局元数据、vnode 管数据副本。整个系统用 C 写，追求的是极致写入吞吐与低存储成本。

## 机制是什么

TDengine 的机制可以按五条主线切分，本目录的 10 篇机制页正好一一对应：

**A 节点与分片。** vnode 是数据副本单元，一个 vgroup 在集群里有 N 个副本，每个副本对应一台 dnode 上的一个目录；`vnodeOpen` 按「WAL → TSDB → meta」的固定顺序装配。mnode 管全局元数据，它的 DDL 走「action 队列 + redo/undo + sdb 阶段推进」的事务模型 —— 阶段推进的那次 sdb 写入就是提交点。

**B 存储与持久化。** TSDB 用「内存跳表 + 数据文件 + 多级 STT 文件」三层组织数据，文件集的权威索引是 `current.json`，读者靠引用计数快照保证一致。WAL 有三个版本游标（`lastVer` / `committedVer` / `appliedVer`），fsync 是延迟批量的（阈值 `tsWalFsyncDataSizeLimit`），TSDB 提交是四段式（准备 / 开始 / 提交 / 中止）。

**C 查询。** 解析分三步：手写词法器切 token、递归下降建语法树、语义分析做名字解析与时间窗口展开。计划阶段生成多个候选再择优，优化主要是两类下推：时间范围下推（跳过不相关时间段）与标签下推（跳过不相关子表）。执行是拉模型（算子从下游拉数据块），任务按 DAG 并行。

**D 超级表与缓存。** 超级表定义 schema、子表存标签取值，两者共享一份列定义。标签索引用「明细索引」（每个 `(suid, 标签列, 值, uid)` 一条记录）而非集合索引，更新时双写。last 缓存按列物化「最新一行」，分片降低锁竞争，超容量则整片丢弃而非 LRU。

**E 订阅与整理。** 主题订阅与流任务都以 WAL 为数据源（一份日志两种用途），消费位点与检查点都要持久化。STT 合并是阶梯式多路归并，按「表」分组保局部性，文件集变更走「编辑 + 提交」两段式，未提交的编辑在崩溃后直接丢弃。

**盘点范围**：仓库 9710 个文件，C 源码集中 `source/libs/`（通用库：wal / parser / planner / executor / index / new-stream）与 `source/dnode/`（dnode 侧：vnode / mnode / tq）。本目录 10 篇只覆盖这两处的核心路径；`source/client/`（客户端驱动）、`source/os/`（平台适配）、`source/util/`（工具）不单独建页。

## 怎么实现的

10 篇机制页按 5 组组织，每组 2 篇：

- **A-节点与分片**：`a01-vnode-lifecycle`（vnode 生命周期与目录装配）、`a02-mnode-transaction`（mnode 元数据事务与 sdb 落盘）
- **B-存储与持久化**：`b01-tsdb-memfile`（TSDB 内存表与文件集）、`b02-wal-commit`（WAL 顺序号与提交阶段）
- **C-查询**：`c01-sql-parsing`（SQL 词法、语法与语义翻译）、`c02-plan-execute`（逻辑计划、代价改写与算子执行）
- **D-超级表与缓存**：`d01-supertable-tagindex`（超级表、子表与标签索引）、`d02-last-cache`（last 与 last_row 缓存）
- **E-订阅与整理**：`e01-stream-tmq`（主题订阅与流任务）、`e02-stt-merge`（STT 文件分级合并）

**读的顺序建议**：先读 A 组理解「vnode 与 mnode 的分工」，再读 B 组看「一次写入怎么从 WAL 走到文件」；C 组是查询全链路，D 组是 TDengine 最独特的两级元模型，E 组解释「后台在做什么」。**B 组是全局骨架**（写入的持久化与提交），其余各组都要靠它做上下文。

**为什么这 10 个机制最可验证**：每篇的 refs 都指向有明确函数名的 C 文件，且符号在正文里被真实解释。`vnodeGetPrimaryDir` 的切盘警告注释、`walGetLastVer` / `walGetCommittedVer` / `walGetAppliedVer` 三游标、`tsdbMergerOpen` 里的 `tsdbFSAllocEid`、`metaAddTableTag` 里的 `IS_INVALID_TYPE continue // never indexed`、`merger->cid = tsdbFSAllocEid` —— 全部可在源码中直接对照。

## 关键取舍

**源码事实：** `vnodeOpen` 的装配顺序是 WAL → TSDB → meta；WAL 有三个版本游标且 `lastVer >= committedVer >= appliedVer`；`walFsync` 在 `walGetLastFileCachedSize > tsWalFsyncDataSizeLimit` 时才真落盘；TSDB 提交是 `tsdbPreCommit` / `tsdbCommitBegin` / `tsdbCommitCommit` / `tsdbCommitAbort` 四段；标签索引用明细 key（`STagIdxKey` 含 uid）；last 缓存超限整片丢弃而非 LRU；STT 合并按表分组，文件集变更走编辑 + 提交，未提交编辑崩溃后丢弃；mnode 事务的阶段推进即提交点。

**架构推论：**

- **TDengine 的整个设计都在为「写密集、时间局部性强、数据量巨大」这一个场景优化。** 追加写、后台合并、延迟 fsync、last 缓存 —— 每个选择在写密集场景下最优，在读写均衡或事务密集型场景下都是错的。**理解这一点，才能理解为什么它不能当通用数据库用**。
- **「写优化」的代价集中在读路径的复杂度上。** 同一份数据在合并完成前可能存在于内存表、L0/L1 STT、数据文件四处，读时要归并全部来源并做时间戳去重。**这是 LSM 系结构的共同特征**，主核的 B+ 树用「就地更新」换取了读的确定性。
- **三个版本游标（last/committed/applied）表达了三种不同的持久性承诺。** 已写日志 = 不会丢，已提交 = 可重放，已应用 = 能查到。**三个而非两个，是为了让「写入已确认但查询还看不到」这个状态可表达**。
- **跨独立存储的原子性无法靠顺序假装。** mnode 的 sdb、vnode 的 WAL、TSDB 的文件集是三套独立存储，`vnodeCommitImpl` 只能在它们之间做「尽力而为的顺序推进」；meta 与 TSDB 之间没有共同日志，这是全系统最大的架构缺口。
- **每个常量都对应具体的场景假设。** `tsWalFsyncDataSizeLimit` 是可量化的丢失窗口，`merger.maxRow` / `minRow` 决定合并频率与查询性能的平衡，`cacheLastSize` 是缓存容量，`cacheLastShardBits` 是锁竞争与查询扇出的平衡。**场景一变，这些全部失效**。
- **「不支持」和「可关闭」都被显式表达。** 某些标签类型永不索引（`IS_INVALID_TYPE` + 注释）、last 缓存可整体关闭 —— 比「不支持但静默降级」诚实得多。

**而有一处主核明显更强：** 主核 `engine/db/` 是**单进程、单套 latch、单套 WAL、单套 MVCC 事务**的数据库内核：`latch_lock()/latch_unlock()` 成对、xid 显式传参、catalog 与数据页在同一个 pager 下、可见性判断集中在 `txn/` 一处。TDengine 把同一条写入路径拆成「WAL 三游标 + TSDB 四段提交 + mnode 事务 + 标签索引双写 + last 缓存更新 + STT 合并」六处独立机制，**「这次写入是否完整、是否可见」的问题在主核里读一个 `txn/` 目录，在 TDengine 里要跨六个模块取证**。这是「为极致写入吞吐做极致分层」的必然代价：每一层都能独立调优，但也意味着任何一致性问题都要跨模块分析。**主核的简单性来自它只服务一个进程、一套存储；TDengine 的复杂性来自它要服务集群、两种存储、多种访问模式。**

## 源码落点

盘点与选择依据（路径均在 `.cache/repos/tdengine` 下）：

- `source/dnode/vnode/src/vnd/` —— vnode 装配与提交。`vnodeOpen.c`（装配入口、`vnodeGetPrimaryDir` 切盘处理）、`vnodeCfg.c`（配置与校验）、`vnodeBufPool.c`（按盘共享的页池）、`vnodeTxn.c`（单副本事务）、`vnodeCommit.c`（提交链路）。
- `source/dnode/vnode/src/tsdb/` —— 数据存储。`tsdbMemTable.c`（内存跳表）、`tsdbFS2.c`（文件集与编辑）、`tsdbFSet2.c`（层级）、`tsdbDataFileRW.c` / `tsdbSttFileRW.c`（文件读写）、`tsdbCommit2.c`（四段提交）、`tsdbMerge.c` / `tsdbMergeTree.c`（合并与归并树）、`tsdbCache.c` / `tsdbCacheRead.c`（last 缓存）。
- `source/dnode/vnode/src/meta/` —— vnode 元数据。`metaTable.c`（标签与索引）、`metaQuery.c`（查询）、`metaCommit.c`（事务接口）。
- `source/dnode/vnode/src/tq/` —— 订阅。`tqScan.c`（取数）、`tqMeta.c`（位点与句柄）。
- `source/dnode/mnode/impl/src/` —— 全局元数据。`mndTrans.c`（事务）、`mndVgroup.c`（vgroup 分配）、`mndDb.c`（建库）、`mndStb.c`（超级表）、`mndCluster.c`（集群身份）。
- `source/dnode/mnode/sdb/src/sdb.c` —— mnode 的持久 KV。
- `source/libs/wal/src/` —— WAL。`walWrite.c`（写入与 fsync）、`walMeta.c`（三游标）、`walTxn.c`（事务性写入与轮转）。
- `source/libs/parser/src/` —— 解析。`parser.c`（总入口）、`parTokenizer.c`（词法）、`parAstCreater.c`（AST 构造）、`parTranslater.c`（语义翻译）。
- `source/libs/planner/src/` —— 计划。`planner.c`（总入口与任务 DAG）、`planLogicCreater.c`（逻辑节点）、`planPhysiCreater.c`（物理节点）、`planOptimizer.c`（下推优化）。
- `source/libs/executor/src/` —— 执行。`executor.c`（任务）、`operator.c`（算子框架）、`cachescanoperator.c`（缓存扫描）。
- `source/libs/index/src/index.c` —— 通用索引（标签索引用它）。
- `source/libs/new-stream/src/` —— 流任务。`streamRunner.c`（执行）、`streamCheckpoint.c`（检查点）。

未建页但作为上下文引用的模块：`source/client/`（各语言驱动）、`source/os/`（平台抽象）、`source/util/`（工具）、`source/libs/function/`（内置函数实现）。

## 参考

- [TDengine 官方文档](https://docs.tdengine.com/)
- [TDengine 架构说明](https://docs.tdengine.com/tdinternal/arch/)
- [TDengine 数据模型](https://docs.tdengine.com/basic-features/data-model/)
- [TDengine GitHub 仓库](https://github.com/taosdata/TDengine)

## 与主核 / AI 的关系

主核 `engine/db/` 与 TDengine 代表两种截然不同的系统定位：**单进程通用事务内核**与**写密集的分布式时序引擎**。对照两者，给 agent 五条工程启示：

1. **先确定「目标场景是写密集还是读写均衡」，再谈架构。** TDengine 全部设计围绕写优化；主核围绕通用性。**场景定了，存储结构、提交模型、查询路径全都跟着定**。agent 接手陌生代码库时，第一件该问的就是「这个系统假设的负载形状是什么」。
2. **分层越多，单点优化越极致，但一致性论证越难。** TDengine 六层独立机制 vs 主核一层事务边界。**代价是「一次写入是否完整」的取证成本差了一个数量级**。没有任何一种选择是普适最优。
3. **「未提交即无效」是后台任务的最佳模式。** STT 合并、索引构建、物化刷新都能用这个模式省掉回滚逻辑。主核的 `VACUUM`、索引重建同样适用。
4. **显式表达「不支持」与「可关闭」。** `IS_INVALID_TYPE` 的永不索引、last 缓存的可关闭 —— 比静默降级诚实。主核的类型系统若有能力缺失，应在 DDL 时报错而非运行期降级。
5. **常量的理由比常量的值更重要。** `tsWalFsyncDataSizeLimit`（丢失窗口）、`merger.maxRow`（合并频率）、`cacheLastShardBits`（锁竞争）—— 每一个都能追到具体的压力来源。主核的 `#define` 同样应标注它服务的前提，否则下一个人会随手改掉。
