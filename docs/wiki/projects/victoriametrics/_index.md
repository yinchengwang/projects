---
project: victoriametrics
page_type: overview
display_name: VictoriaMetrics
repo: https://github.com/VictoriaMetrics/VictoriaMetrics
license: Apache-2.0
language: Go
stars: 18170
stars_as_of: 2026-11-23
refs:
  - path: lib/storage/partition.go
    symbols: [partition, rawRowsShards, inmemoryParts, smallParts, bigParts]
  - path: lib/mergeset/table.go
    symbols: [Table, AddItems, maxInmemoryParts]
  - path: lib/storage/index_db.go
    symbols: [indexDB, nsPrefixTagToMetricIDs]
  - path: app/vmselect/promql/rollup.go
    symbols: [rollupFuncs, getRollupConfigs]
---
## 一句话职责

VictoriaMetrics 是一个 Prometheus 兼容的时序数据库：它用 **LSM（`lib/mergeset`）+ 月度分区（`lib/storage`）** 存数据，用 **前缀命名空间倒排索引（`indexDB`）** 找序列，用 **MetricsQL（`app/vmselect/promql`）** 算指标，并可选地拆成 `vminsert` / `vmselect` / `vmstorage` 三个进程横向扩展。

## 机制是什么

先把「它和 prometheus 到底哪里不一样」摆清楚，因为这决定了后面十篇的读法。两者都吃 Prometheus 生态的协议与查询语言，但存储骨架完全不同：

**prometheus 的骨架是「单机 TSDB + XOR chunk」。** `Head` 在内存里按 series 组织样本，样本按时间串成 chunk 链、用 XOR 差分编码压缩；超过 `chunkRange` 就冻结成不可变 `Block` 落盘，`Compactor` 按时间边界合并块；索引是 `index.MemPostings` 的内存倒排 + 块内 `index.Reader` 的自定义格式，**两套结构、两套代码**。它是拉取式、单进程、无 RPC 边界。

**VictoriaMetrics 的骨架是「通用 LSM + 分区」。** 所有「有序键值对」统一交给 `lib/mergeset`：它不懂语义，只负责缓冲、落 part、后台归并。倒排索引只是 mergeset 里的一批前缀键（`nsPrefixTagToMetricIDs = 1` 之类十个常量），样本块也是 part 里的有序记录，靠 `TSID` 排序与 metaindex 两级稀疏索引定位。写入先落 `rawRowsShards` 再转 `inmemoryPart`，然后按 small/big 两级 part 后台合并。它**没有 WAL**——一致性靠「part 一旦落盘即不可变」。

三条主线由此展开，各自的入口函数可以顺着读：

**写入侧**是四跳——`partition.AddRows` → `rawRowsShards.addRows`（按 `numRawRowsShards = cgroup.AvailableCPUs()` 分片）→ `flushRowssToInmemoryParts`（`mustCreateInmemoryPart` 造内存 part）→ `mustStoreToDisk` 落文件 part，之后交给 `smallPartsMerger` / `bigPartsMerger` 收敛。part 的规模上限不是常数而是函数：`getMaxInmemoryPartSize()` 把允许内存的 10% 摊给 `maxInmemoryParts = 60`，`getMaxSmallPartSize()` 按剩余内存除以 `defaultPartsToMerge = 15`。

**检索侧**是三段——`TagFilters`（`NewTagFilters` 就把 `commonPrefix` 固定成 `nsPrefixTagToMetricIDs`）→ `Storage.SearchTSIDs`（逐日/逐分区查 `indexDB` 后 `mergeSortedTSIDs` 归并）→ `Search.Init` / `NextMetricBlock`（`partSearch.nextBHS` 用 `metaindexRow` 与 `blockcache` 两级跳）。TSID 本身不只是身份：`generateTSID` 把同 `(job, instance)` 的序列排到相邻位置。

**查询侧**是三段——`getRollupConfigs` 把函数名与窗口翻成一组 `rollupConfig`（外加一个 `preFunc`）→ `EvalConfig` + `evalExpr` 按节点类型分派求值 → 各 rollup 函数在窗口内折叠。`EvalConfig` 的 `timestamps` 由 `sync.Once` 只算一次。

**存储与计算的边界**是可选的第三层切分：`VMStorage` 同时实现 `vmselectapi.API` 与 `vminsertapi.API`，单机版把这几个包编进一个进程、集群版换成 RPC，调用方看不出区别。

## 怎么实现的

本文按 **5 个机制域、共 10 篇机制页** 组织：

**A 分区表与保留（2 篇）**、**B LSM 与后台合并（2 篇）**、**C 倒排索引与检索（2 篇）**、**D 写入与去重（2 篇）**、**E 查询与集群分工（2 篇）**。

**A 组讲「数据按时间放在哪」。** 月度分区与三层 part 结构那一篇讲 `partition` 的 `rawRows`/`inmemoryParts`/`smallParts`/`bigParts` 四层与 `maxInmemoryParts = 60`、`defaultPartsToMerge = 15` 这些经验常量，*以及 `rawRows` 刻意不可检索这个取舍*。保留期水位与分区丢弃那一篇讲 `retentionWatcher` 的分钟级扫描与 `partitionWrapper` 的引用计数式删除，*`-retentionPeriod`/`-futureRetention`/`-maxBackfillAge` 三条水位为什么必须分开*。

**B 组讲「数据怎么收敛」。** mergeset 前缀有序 LSM 表那一篇讲 `Table` 的两层 part、`maxInmemoryParts = 30` 触顶背压、`commonPrefixLen` 的块内前缀压缩，*`PrepareBlockCallback` 为什么要求首尾条目不变*。分区内的三段式后台合并那一篇讲 `appendPartsToMerge` 的暴力搜索与 `minMergeMultiplier = 1.7` 的放大倍数判据，*`isInMerge` 标记如何防止两个合并器撞同一批 part*。

**C 组讲「怎么找到一条序列的块」。** 倒排索引的命名空间布局那一篇讲十个 `nsPrefix*` 常量与 `generateTSID` 的物理聚簇意图，*`getMetricIDsForDateAndFilters` 为什么先按历史 `loopsCount` 排序过滤器*。从标签过滤到数据块的两级定位那一篇讲 `partSearch.nextBHS` 的二分跳与两级裁剪，*`blockcache` 为什么只缓存索引块不缓存数据块*。

**D 组讲「数据怎么进来、重复怎么收」。** 去重区间与合并期去重那一篇讲 `DeduplicateSamples` 的区间对齐与「同时间戳取最大值、优先非 StaleNaN」两条规则，*`MinDedupInterval` 记进 `partHeader` 后如何支撑配置升级重算*。接入侧的插入上下文与行批那一篇讲 `InsertCtx` 的共享 `metricNameBuf`、`MarshalMetricNameRaw` 的空键编码，*`FlushBufs` 里流式聚合与限流登记的顺序*。

**E 组讲「怎么算、怎么拆」。** MetricsQL 滚动函数与窗口配置那一篇讲 `rollupFuncs` 注册表与四张辅助语义表，*`MayAdjustWindow` 为什么把 Grafana 缩放的体验需求写进引擎*。三段分工那一篇讲 `VMStorage` 同时实现 `vminsertapi.API` 与 `vmselectapi.API`，*`tmpBlocksFile` 揭示了块流可能远大于内存*。

**盘点范围**：`lib/` 与 `app/` 共 1037 个 Go 文件、269492 行（含 `vendor/` 的全仓是 1095 个文件、285679 行）。`lib/storage` 40067 行（81 文件）、`lib/promscrape` 34090（163）、`app/vmselect/promql` 27481（28）、`app/vmalert` 20961（77）、`lib/protoparser` 18005（82）、`app/vmselect/graphite` 14155（23）、`lib/mergeset` 6002（22）、`lib/encoding` 4080（27）。`app/vmui`（前端）、`deployment/`、`dashboards/`、`vendor/` 不建页。

## 关键取舍

**源码事实：** `lib/storage` 目录下**没有任何 WAL 实现**（全目录遍历搜不到 `WAL` 字样），写入可见性靠 `lib/storage/raw_row.go` 的 `pendingRowsFlushInterval = 2 * time.Second` 与 `lib/storage/partition.go` 的 `dataFlushInterval = 5 * time.Second` 两个定时器推进。`lib/storage/partition.go` 的 `minMergeMultiplier = 1.7` 注释原文「Higher value reduces write amplification (disk write IO induced by the merge), while increases the number of unmerged parts. The 1.7 is good enough for production workloads.」`lib/storage/index_db.go` 用十个 `nsPrefix*` 常量（0–9）划出十种键空间，全部落在同一个 `mergeset.Table` 上。`lib/storage/dedup.go` 的 `DeduplicateSamples` 在同时间戳时取最大值并优先非 `decimal.IsStaleNaN` 值，注释分别引用 issue 3333 与 10196。

**架构推论：** 其一，**「用不可变性替代日志」**：part 一旦写出就不再修改，于是崩溃恢复只需丢弃未落盘的 part，省掉了整套 WAL 与回放代码，代价是明确的丢数窗口。其二，**「按大小合并而非按时间合并」**：允许 part 时间范围重叠，所以随时可合并、写入更平滑，代价是必须做多路时间序归并与更高的写放大。其三，**「索引与数据共用一套引擎」**：新增一类索引只是加一个前缀常量，但没有 catalog、没有索引元数据视图、也不能单独重建某一类索引。其四，**「把重复当常态」**：多副本写入与 HA 双写是常态场景，所以按时间区间折叠而不是像 prometheus 那样报错。其五，**「TSID 兼作物理聚簇键」**：`generateTSID` 把同 job/instance 的序列排到相邻位置，让索引顺序直接等于最优读盘顺序。

**而有一处主核明显更强：** 主核 `engine/db/` 的写入有**事务边界与 WAL**：`COMMIT` 之前崩溃全部回滚、提交之后崩溃必定恢复，`catalog` 变更与数据页变更在同一事务里原子生效。VictoriaMetrics 在 `lib/storage` 里没有 WAL，`InsertCtx.FlushBufs` 攒到 16MB 就提交、中途失败已提交前缀不可回滚，且 `indexDB` 的损坏只能靠 `missingTSIDsForMetricID` 这类计数器反推。主核在**持久性保证与元数据可维护性**这两点上结构性更强。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lib/storage/partition.go` | `partition` | 月度分区与三层 part |
| `lib/storage/raw_row.go` | `rawRowsShards` | 按 CPU 数分片的写入缓冲 |
| `lib/storage/table.go` | `table` / `retentionWatcher` | 分区集合与保留期看门狗 |
| `lib/mergeset/table.go` | `Table` / `AddItems` | 通用 LSM 表 |
| `lib/mergeset/merge.go` | `mergeBlockStreams` | 多路归并 |
| `lib/storage/index_db.go` | `indexDB` / `nsPrefixTagToMetricIDs` | 倒排索引与十种键空间 |
| `lib/storage/tsid.go` | `TSID` | 序列身份兼物理聚簇键 |
| `lib/storage/search.go` | `Search` / `NextMetricBlock` | 检索门面 |
| `lib/storage/dedup.go` | `DeduplicateSamples` | 去重区间折叠 |
| `app/vmselect/promql/rollup.go` | `rollupFuncs` / `getRollupConfigs` | MetricsQL 折叠函数注册表 |
| `app/vmstorage/vmstorage.go` | `VMStorage` | 双向 API 实现 |
| `lib/vmselectapi/server.go` | `Server` | 读方向 RPC 服务端 |

## 参考

- [VictoriaMetrics 官方文档](https://docs.victoriametrics.com/)
- [VictoriaMetrics 源码仓库](https://github.com/VictoriaMetrics/VictoriaMetrics)
- [VictoriaMetrics 集群版架构](https://docs.victoriametrics.com/victoriametrics/cluster-victoriametrics/)
- [Prometheus 存储格式设计](https://prometheus.io/docs/prometheus/latest/storage/)

## 与主核 / AI 的关系

主核 `engine/db/` 是 PostgreSQL 风格的 OLTP 内核：catalog + WAL + MVCC + buffer pool + B-tree，写入靠原地更新、崩溃靠日志回放、删除靠 undo 与 vacuum。VictoriaMetrics 是它的**结构对照面**：没有 catalog（键空间是代码常量）、没有 WAL（靠不可变 part）、没有 MVCC（靠分区级引用计数）、没有 B+ 树（靠 LSM + 稀疏索引）。把它当「反面教材」读是浪费——**它展示了当写入吞吐与压缩率比事务语义更重要时，一台存储引擎能简化到什么程度**。

**具体对照**：`nsPrefix*` 十个常量 ≈ 主核 `catalog/` 里的系统表，但前者不可查询、不可演进；`metaindexRow` 的「首 TSID + 时间范围」≈ 主核 B+ 树分支页，思路一致；`minMergeMultiplier = 1.7` 的合并判据 ≈ 主核 autovacuum 的「哪些表值得 vacuum」，都在量化「做这件事值不值」；`partitionWrapper.refCount` ≈ 主核 buffer pin 计数，但 VM pin 的是整月数据而非一页；`DeduplicateSamples` ≈ 主核唯一约束的冲突处理，但主核报错、VM 折叠。

对 agent 工程直接的启示有五条。其一，**「不可变段 + 后台合并」比「原地更新 + 日志」更容易保证一致性**，如果 agent 的记忆存储不需要事务语义，这条路的维护成本低得多。其二，**「把重复当常态，用确定性规则折叠」**，比拒绝写入更适合多来源汇入的场景。其三，**「泛化一层、复用到底」**：抽象的收益远大于「为每类数据写一套存储」。其四，**「触顶背压优于丢数据」**：资源耗尽时应让上游变慢而不是静默失败。其五，**「没有 WAL 就要承认并写明丢数窗口」**，这是工程诚实的底线。
