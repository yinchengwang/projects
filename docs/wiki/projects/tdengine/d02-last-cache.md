---
project: tdengine
feature: last-cache
title: last 与 last_row 缓存
page_type: feature
schema_version: 1
refs:
  - path: source/dnode/vnode/src/tsdb/tsdbCache.c
    symbols: [tsdbOpenCache, tsdbCacheUpdate, tsdbCacheGetBatch, tsdbCacheNewTableColumn]
  - path: source/dnode/vnode/src/tsdb/tsdbCacheRead.c
    symbols: [tsdbRetrieveCacheRows, tsdbCacherowsReaderOpen]
  - path: source/libs/executor/src/cachescanoperator.c
    symbols: [createCacherowsScanOperator, doScanCacheNext]
  - path: source/dnode/vnode/src/vnd/vnodeCfg.c
    symbols: [cacheLast, cacheLastSize, cacheLastShardBits]
---
## 一句话职责

last 缓存为每张子表的指定列维持一份「最新一行」的旁路副本，`last_row` 缓存额外保留该行的时间戳。作用是让 `SELECT LAST(col) FROM tb` 与 `SELECT LAST_ROW(*) FROM tb` 这两类查询不必回扫主存储 —— 直接读缓存即可返回。它不保证数据完整性（缓存可以关闭、可以丢），也不参与主存储的读路径。

## 机制是什么

**缓存按列建，不是按表建。** `tsdbCacheNewTableColumn(pTsdb, uid, cid, col_type, lflag)` 的入参是「子表 id + 列 id + 列类型 + 标志」，`lflag` 区分 `LFLAG_LAST`（last 缓存）与 `LFLAG_LAST_ROW`（last_row 缓存）。**按列建意味着同一张表的不同列可以只有部分被缓存** —— 若超级表有二十列但用户只查其中三列的 LAST，只有那三列进缓存。

**两种缓存的语义不同。** `LFLAG_LAST` 存「该列非 NULL 的最后一行」，`LFLAG_LAST_ROW` 存「该表最后一行（所有列一起）并带时间戳」。**前者按列独立推进（某列最后一次非空可能早于表的最后一行），后者整行共享同一时间戳**。这个区别决定了实现：last 缓存每列一个槽，last_row 缓存每表一组槽。

**缓存是分片的，分片数由 `cacheLastShardBits` 决定。** 子表按 uid 哈希到 2^N 个分片，每个分片独立加锁。**分片是为了降低锁竞争** —— 十万子表的库若用一把锁，写入时全部串行。

**缓存容量用 `cacheLastSize` 限制。** 超过容量时的淘汰策略是「按分片整体丢弃」而不是 LRU。**这个选择很实际**：last 缓存的价值在于「命中就是省一次磁盘读」，未命中只是退化到正常路径，错误代价极低；而维护 LRU 需要额外的链表与锁。**「整体丢弃」让实现简单到只需一个计数器，且丢弃后重建的成本可以接受**。

**缓存更新在写入路径上，不在读取时。** `tsdbCacheUpdate` 在数据写入内存表时同步更新缓存 —— 判断「这次写的行是否比缓存里的更新」，是则替换。**这意味着即使主存储还没落盘，缓存里的值已经是最新的**，所以读缓存不会读到旧值。

**批量更新走 `tsdbCacheUpdateFromIMem`。** 它从内存表（`IMem`）里按批提取最新值更新缓存，用于「打开缓存时初始化」或「批量写入后的补偿」。**有批量路径的原因是逐行更新在小批写入时开销占比过高**。

**缓存可以整体关闭。** `cacheLast` 配置项控制是否启用。**关闭后 LAST 查询走正常路径**（扫时间线最后一块），性能差但仍正确。**这个可关闭性很重要** —— 缓存占内存且只对特定查询有用，嵌入式或内存受限场景需要关掉。

## 怎么实现的

**写入路径：`tsdbInsertTableData` → 判断是否更新缓存 → `tsdbCacheUpdate`。** 每写入一批行，若该表的某列在缓存里注册过，就比较「新行的时间戳是否大于缓存里的时间戳」，是则替换槽里的值。**比较在最后一行的粒度上做，不做逐行比较** —— 一批里只要有更新的行就取那行。

**读取路径：算子直接读缓存。** `createCacherowsScanOperator` 造一个特殊的扫描算子，`doScanCacheNext` 一次性把缓存里所有相关表的行输出成数据块。**它不访问主存储的文件系统** —— 这正是缓存的价值所在：LAST 查询的耗时与数据量无关，只与子表数相关。

**`tsdbRetrieveCacheRows` 是缓存侧的批量读接口。** 给定「表 id 集合 + 列 id 集合」，返回这些表的缓存行。`tsdbCacherowsReaderOpen` 打开一个读者（游标式遍历），两者配合支持「一次读一大批」。

**缓存结构是「分片 → 槽数组」。** 每个分片是一块连续内存，按「表 id 模分片数」定位，槽内按列 id 排列。**连续内存而非哈希表，是因为表 id 本身就适合做数组下标**（TDengine 的 uid 是递增分配的）。**代价是 uid 稀疏时浪费空间** —— 删表后留下的空洞无法回收。

**缓存与主存储的一致性靠「写入时同步」保证。** 因为缓存更新发生在写入路径上（且在主存储落盘之前），所以缓存永远不落后于主存储。**反向的滞后是允许的**：缓存可能比主存储「新」（主存储还在内存表里没落盘），但读缓存本来就是读最新值，不矛盾。

**缓存不参与崩溃恢复。** 重启后缓存为空，第一次 LAST 查询会走正常路径或触发批量重建（`tsdbCacheUpdateFromIMem`）。**这个「可丢弃」性质让缓存实现不必考虑持久化**，只需考虑正确性。

**`last_row` 需要额外的时间戳列。** `LFLAG_LAST_ROW` 的槽里除了各列的值还要存时间戳，因为 `SELECT LAST_ROW(*)` 要返回完整行含时间。**last 缓存不需要时间戳**（用户只要值）。

## 关键取舍

**源码事实：** `tsdbCacheNewTableColumn(uid, cid, col_type, lflag)` 按列建缓存，`lflag` 区分 `LFLAG_LAST` 与 `LFLAG_LAST_ROW`；`cacheLastShardBits` 决定分片数（2 的幂）；`cacheLastSize` 限制容量，超限按分片整体丢弃而非 LRU；`tsdbCacheUpdate` 在写入路径上同步更新；`tsdbCacheUpdateFromIMem` 是批量更新路径；`cacheLast` 可整体关闭；`createCacherowsScanOperator` / `doScanCacheNext` 让算子直接读缓存不碰主存储；缓存不持久化，重启后为空。

**架构推论：**

- **按列建缓存而非按表，是「只缓存用户真正查的列」的精细化。** 一张二十列的超级表，用户可能只对其中两列做 LAST 查询。按表缓存会浪费 90% 空间。**代价是「缓存了哪些列」本身需要元数据管理**（列注册表），且新增列时要显式注册。
- **「整体丢弃」而非 LRU 是「正确性代价低」时的合理简化。** 缓存未命中只是慢，不会错。**LRU 需要在每次读时更新链表**（写操作），这与「读路径不加锁」的目标冲突。**这个取舍揭示了缓存设计的一条原则：淘汰策略的复杂度应与「未命中的代价」成反比**。
- **分片是为了写并发，不是为了读并发。** 写入路径要更新缓存，若一把锁则所有写入串行。**分片后不同 uid 的写入可并行**，代价是「跨分片的查询要逐分片读再合并」。
- **缓存更新在主存储落盘前完成，保证「缓存永远不旧」。** 若反过来（落盘后才更新），则存在「数据已落盘但缓存还是旧值」的窗口，此时读缓存会返回过期结果。**这是正确性要求，不是性能优化**。
- **缓存不持久化让崩溃恢复变简单，但重启后的首次查询会变慢。** `tsdbCacheUpdateFromIMem` 的批量重建是补偿手段，但它只能从内存表（`IMem`）重建 —— **若内存表在重启后为空（数据已全部落盘），缓存就只能靠后续写入逐步填充**，首次 LAST 查询仍需扫主存储。
- **按 uid 做数组下标依赖「uid 递增分配」这个前提。** 一旦 uid 分配策略变成稀疏随机（如哈希生成），连续数组就会浪费大量空间。**这是把「分配策略」与「存储结构」耦合的表现** —— 改分配策略会连带影响缓存结构。

**而有一处主核明显更强：** 主核 `engine/db/` 的查询优化走的是**索引驱动**的路径：`SELECT max(ts)` 这类聚合在有 B+ 树索引时，直接在索引上取最后一个键，不需要读取数据页、不需要额外缓存结构 —— **「取最大值」的代价是 O(log n) 的索引下降，与数据量无关**。TDengine 的 last 缓存是把「最后一行的值」在写入时物化到旁路存储，靠「额外空间 + 写入时维护」换取读时的 O(1)。**同一类查询（取极值），主核靠索引结构天然解决，TDengine 靠旁路缓存绕过主存储。** 主核的优势在于**通用性**：任何列、任何排序方向、任何「取前 N / 后 N」都能靠同一套索引结构支撑；TDengine 的缓存只能服务 LAST 与 LAST_ROW 两种特定形态，换一种查询（如「倒数第二行」）就失效。但主核的劣势是**写入时要维护索引**（B+ 树分裂），而 TDengine 的缓存维护只是改一个槽值。

## 源码落点

- `source/dnode/vnode/src/tsdb/tsdbCache.c` —— 缓存主体。`tsdbOpenCache`（打开缓存）、`tsdbCacheUpdate`（写入路径更新，分 `NoLock` 与加锁两版）、`tsdbCacheGetBatch`（批量读）、`tsdbCacheNewTableColumn`（按列注册，区分 `LFLAG_LAST` / `LFLAG_LAST_ROW`）、`tsdbCacheUpdateFromIMem`（从内存表批量重建）。
- `source/dnode/vnode/src/tsdb/tsdbCacheRead.c` —— 读接口。`tsdbRetrieveCacheRows`（批量取行）、`tsdbCacherowsReaderOpen`（游标式遍历）。
- `source/libs/executor/src/cachescanoperator.c` —— 算子层。`createCacherowsScanOperator`（造缓存扫描算子）、`doScanCacheNext`（一次输出缓存行，不碰主存储）。
- `source/dnode/vnode/src/vnd/vnodeCfg.c` —— 配置项。`cacheLast`（开关）、`cacheLastSize`（容量上限）、`cacheLastShardBits`（分片位数）。
- 写入路径的调用方：`source/dnode/vnode/src/tsdb/tsdbMemTable.c` 的 `tsdbInsertTableData`（写入后触发缓存更新）。

## 参考

- [TDengine 官方文档](https://docs.tdengine.com/)
- [TDengine LAST 与 LAST_ROW 函数](https://docs.tdengine.com/tdengine-reference/sql-manual/functions/)
- [TDengine GitHub 仓库](https://github.com/taosdata/TDengine)
- [时序数据库的缓存与预聚合设计](https://docs.tdengine.com/basic-features/)

## 与主核 / AI 的关系

主核 `engine/db/` 与 TDengine 的 last 缓存代表两种「极值查询」的解法。对照两者，给 agent 五条工程启示：

1. **先问「这个查询形态是否值得物化」，再决定要不要缓存。** TDengine 只为 LAST 与 LAST_ROW 两种形态做物化。**物化是「用写时的成本换读时的速度」**，只有在「该查询高频 + 主路径足够慢」时才划算。主核若考虑为某个聚合做物化视图，同样要先量化收益。
2. **「未命中的代价低」时，淘汰策略可以极简。** last 缓存整体丢弃而非 LRU，因为未命中只是慢。**主核的 buffer pool 用 LRU/clock 是因为未命中要读磁盘，代价高** —— 两者选择不同是因为代价不同，不是设计水平不同。
3. **分片是为了写并发。** 若缓存只在读时更新（如 lazy fill），分片意义不大；因为要在写路径更新，分片就成为必需。**主核若有「写入时维护的辅助结构」（如统计信息、索引），同样要考虑并发路径的锁粒度**。
4. **缓存不落后于主存储是正确性要求。** 更新必须在落盘之前（或至少在可见性生效之前）。**主核若有任何缓存层（如 catalog cache、plan cache），必须保证「数据变更后缓存立即失效」**，否则会读到旧 schema 或旧计划。
5. **依赖「分配策略」的数据结构是脆弱的。** last 缓存用 uid 做数组下标，依赖 uid 递增。**主核的页号、xid、对象 id 若也用作数组下标，其分配策略变更会连带影响这些结构** —— 需要在定义处标注这个耦合。
