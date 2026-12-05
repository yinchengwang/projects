---
project: victoriametrics
feature: inverted-index
title: 倒排索引的命名空间布局
page_type: feature
schema_version: 1
refs:
  - path: lib/storage/index_db.go
    symbols: [indexDB, nsPrefixMetricNameToTSID, nsPrefixTagToMetricIDs, nsPrefixDateTagToMetricIDs, getMetricIDsForDateAndFilters, searchMetricIDsByDateAndFilters, mergeTagToMetricIDsRows, mustOpenIndexDB]
  - path: lib/storage/tsid.go
    symbols: [TSID, MetricGroupID, MetricID]
---
## 一句话职责

`indexDB` 把「标签组合」映射成「时间序列身份 `TSID`」。它不是一棵专门的倒排树，而是**在 `mergeset` 表里用前缀区分出十类命名空间**：`MetricName→TSID`、`Tag→MetricID`、`MetricID→TSID`、`MetricID→MetricName`、`Deleted→MetricID`，以及四类带 `Date` 前缀的每日索引。它只负责「给定标签过滤与日期，返回一批 metricID/TSID」；取样本数值是 `partSearch` 的事，过滤条件的解析是 `TagFilters` 的事。

## 机制是什么

十个常量就是这套索引的全部结构，`index_db.go` 文件头一字排开：`nsPrefixMetricNameToTSID = 0`、`nsPrefixTagToMetricIDs = 1`、`nsPrefixMetricIDToTSID = 2`、`nsPrefixMetricIDToMetricName = 3`、`nsPrefixDeletedMetricID = 4`、`nsPrefixDateToMetricID = 5`、`nsPrefixDateTagToMetricIDs = 6`、`nsPrefixDateMetricNameToTSID = 7`、`nsPrefixDateMetricIDToTSID = 8`、`nsPrefixDateMetricIDToMetricName = 9`。**这是「一种索引引擎、十种键空间」的经典做法**：所有查询都是「拼一个前缀 + 在 mergeset 里顺序扫」，没有第二套存储代码。

`TSID` 的字段语义值得单独读。`tsid.go` 的注释说「TSID is unique id for a time series. Time series blocks are sorted by TSID. All the fields except MetricID are optional. They exist solely for better grouping of related metrics. It is OK if their meaning differ from their naming.」四个字段是 `MetricGroupID uint64`、`JobID uint32`、`InstanceID uint32`、`MetricID uint64`。`MetricGroupID` 的注释举例说明「metric group 是同一指标名下不同标签的一组序列」；`JobID`/`InstanceID` 的注释直接引用 prometheus 的 job/instance 概念。

真正的排序意图藏在 `generateTSID` 的注释里：`MetricGroupID` 取 `mn.MetricGroup` 的 `xxhash`，`JobID` 取 `mn.Tags[0].Value` 的哈希、`InstanceID` 取 `mn.Tags[1].Value` 的哈希，注释说「This allows grouping data blocks for the same (job, instance) close to each other on disk. This reduces disk seeks and disk read IO ... For example, data blocks for time series matching `process_resident_memory_bytes{job="vmstorage"}` are physically adjacent on disk.」也就是说 **TSID 不只是身份，它还是磁盘上的物理聚簇键**。

**与 prometheus 的对照**：prometheus 的 `Head` 用 `series *stripeSeries`（分条带的哈希表）加 `postings *index.MemPostings` 做内存倒排，落盘块里另有一套 `index.Writer` 生成的倒排；两套结构、两套代码。VM 只有一套 mergeset，内存与磁盘的倒排是同一份数据的不同形态。

## 怎么实现的

写入侧由 `createGlobalIndexes` 演示：先 `db.metricIDCache.Set(tsid.MetricID)`，再用 `indexItems` 依次拼条目——`nsPrefixMetricNameToTSID` + `mn.Marshal()` + `kvSeparatorChar` + `tsid.Marshal()`，`nsPrefixMetricIDToMetricName` + `encoding.MarshalUint64(tsid.MetricID)` + `mn.Marshal()`，`nsPrefixMetricIDToTSID` + metricID + tsid，最后 `ii.registerTagIndexes(kb.B, mn, tsid.MetricID)` 为每个标签写 `Tag→MetricID`，统一 `db.tb.AddItems(ii.Items)`。每日索引走另一条 `createPerDayIndexes`，前缀换成 `nsPrefixDateTagToMetricIDs` 系列——注释与字段注释一起说明这是为了「按天裁剪搜索范围」。

读侧的核心是 `getMetricIDsForDateAndFilters(ctx, qt, date, tfs, maxMetrics)`。它的第一步不是查，而是**按代价排序**：为每个 `tagFilter` 取 `is.getLoopsCountAndTimestampForDateFilter(date, tf)` 拿到历史 `loopsCount`，注释说「Sort tfs by loopsCount needed for performing each filter. This stats is usually collected from the previous queries. This way we limit the amount of work below by applying fast filters at first.」——选择率差的过滤器先跑，能把候选集迅速压小。统计有保鲜期：`if currentTime > timestamp+3600` 且 `loopsCount <= 10e6` 时把计数归零重测。

真正的扫描在 `getMetricIDsForDateTagFilter`：先断言 `bytes.HasPrefix(tf.prefix, commonPrefix)`，用 `marshalCommonPrefixForDate` 拼日期前缀，再拼上过滤器自身前缀的剩余部分，然后把 `isNegative` 临时置假交给 `getMetricIDsForTagFilter`（注释：「isNegative for the original tf is handled by the caller」）。有一个易错的边界被显式处理：对于 `{foo=~"bar|"}` 这种「能匹配空标签」的正则，代码把它转成「{foo=~".+"} 减去 {foo!~"bar|"}」两步，注释引用两个 issue 作为依据。而 `getMetricIDsForDateAndFilters` 里的 `maxLoopsCount` 是硬上限，超出返回 `errTooManyLoops`。

`mergeTagToMetricIDsRows` 是这套索引与 mergeset 的接缝：作为 `MustOpenTable` 的 `prepareBlock` 回调传入，负责在合并时把同一 `(date, tag)` 前缀下的多个 metricID 列表**归并去重**，而不是简单拼接。

## 关键取舍

**源码事实：** `lib/storage/index_db.go` 定义十个 `nsPrefix*` 常量（0–9），`indexDB` 字段含 `tb *mergeset.Table`、`tagFiltersToMetricIDsCache`、`loopsPerDateTagFilterCache`、`metricIDCache`、`dateMetricIDCache`、`deletedMetricIDs atomic.Pointer[uint64set.Set]`，注释承认 `missingTSIDsForMetricID` 高企意味着「corrupted indexDB」、`missingMetricNamesForMetricID` 高企「may mean corrupted indexDB due to unclean shutdown」。`getMetricIDsForDateAndFilters` 用历史 `loopsCount` 排序过滤器；`getMetricIDsForDateTagFilter` 对空匹配正则做「取反减集」处理；`generateTSID` 的注释写明 TSID 字段用于让同 job/instance 的数据块「physically adjacent on disk」。`lib/storage/tsid.go` 的 `TSID` 注释「All the fields except MetricID are optional ... It is OK if their meaning differ from their naming.」

**架构推论：** 其一，**命名空间前缀而不是多张表**，让「新增一种索引」变成「加一个常量 + 写一批条目」，扩容成本极低。其二，**按历史代价排序过滤器**是把「查询规划」做进了一个位置固定的循环里，没有独立优化器，但抓住了最重要的启发式。其三，**每日索引的代价是写放大**：同一条序列每天都要重新写一遍 `(date, tag)→metricID`，换来的是「查一天不必扫全月」。其四，**TSID 兼作物理聚簇键**，说明 VM 把「索引顺序」与「存储顺序」绑成了一个决定——索引查出来的顺序直接就是最优的读盘顺序。其五，**把「索引可能损坏」写进计数器注释**，承认这套结构在非正常关闭时需要自愈路径。

**而有一处主核明显更强：** 主核 `engine/db/` 的 catalog 有完整的事务性 DDL 与系统表（`pg_class`/`pg_attribute` 式的元数据），索引是独立的 index AM，可以 `CREATE INDEX`、可以查「这个索引占多少页」、可以做 `REINDEX`。VM 的十种命名空间**没有任何可查询的元数据视图**，`indexDB` 的损坏检测只能靠 `missingTSIDsForMetricID` 这类计数器反推，也不能单独重建某一类索引。主核在元数据可观测性与可维护性上明显更强。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lib/storage/index_db.go` | `nsPrefixMetricNameToTSID` 等 10 个常量 | 十种键空间的定义 |
| `lib/storage/index_db.go` | `indexDB` | 索引主体，持有 mergeset 表与多级缓存 |
| `lib/storage/index_db.go` | `mustOpenIndexDB` | 打开索引并把 `mergeTagToMetricIDsRows` 注入 |
| `lib/storage/index_db.go` | `getMetricIDsForDateAndFilters` | 按历史代价排序后逐过滤求交 |
| `lib/storage/index_db.go` | `searchMetricIDsByDateAndFilters` | 标签名/标签值查询的直取优化入口 |
| `lib/storage/index_db.go` | `mergeTagToMetricIDsRows` | 合并期对 metricID 列表归并去重 |
| `lib/storage/tsid.go` | `TSID` / `MetricGroupID` / `MetricID` | 序列身份与物理聚簇键 |

## 参考

- [VictoriaMetrics 源码：lib/storage/index_db.go](https://github.com/VictoriaMetrics/VictoriaMetrics/blob/master/lib/storage/index_db.go)
- [VictoriaMetrics 索引设计文档](https://docs.victoriametrics.com/victoriametrics/single-server-victoriametrics/#indexdb)
- [Prometheus 索引格式说明](https://github.com/prometheus/prometheus/blob/main/tsdb/docs/format/index.md)

## 与主核 / AI 的关系

主核 `engine/db/` 的 `catalog/` 与 `index/btree.c` 分工明确：catalog 记「有哪些表、有哪些索引、索引建在哪几列」，B+ 树只负责「键 → 行指针」。VM 把这两件事压成一层——**没有 catalog，键空间由代码常量约定**。主核加索引是 DDL 操作、需要回填；VM 加一种前缀只需要新代码开始写。

**具体对照**：`nsPrefixTagToMetricIDs` ≈ 主核的二级索引条目格式（索引键 + 主键），但 VM 的「行指针」是 `metricID` 而非 `ctid`；`deletedMetricIDs atomic.Pointer[uint64set.Set]` ≈ 主核的 `pg_index.indisvalid` 加删除位图，但 VM 用内存集合而非页标记；`generateTSID` 的物理聚簇意图 ≈ 主核的 `CLUSTER` 命令，但 VM 是**建身份时就决定了物理顺序**，不需要额外重排；`loopsPerDateTagFilterCache` ≈ 主核 `pg_statistic` 的直方图，但 VM 存的是「这个过滤器大概要扫多少条」这一个标量。**主核更强的一处**是索引的可重建性：主核 `REINDEX` 有完整语义，VM 的索引与数据目录绑定，重建等于重灌。

对 agent 工程直接的启示有五条。其一，**「用前缀划分命名空间」**：一个 KV 引擎承载多种索引，比给每类索引写一套存储便宜得多。其二，**「按历史代价排序过滤条件」**：把「先跑便宜且高选择性的条件」变成默认策略，并缓存这个代价估计。其三，**「身份即聚簇键」**：让 ID 的生成规则同时决定物理顺序，省掉一次重排。其四，**「统计要有保鲜期」**：`timestamp+3600` 之后再决定是否重置估计值。其五，**「给损坏留计数器」**：像 `missingTSIDsForMetricID` 那样，把「本该存在却找不到」计成一个可告警的指标。
