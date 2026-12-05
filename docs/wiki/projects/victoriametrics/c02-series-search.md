---
project: victoriametrics
feature: series-search
title: 从标签过滤到数据块的两级定位
page_type: feature
schema_version: 1
refs:
  - path: lib/storage/search.go
    symbols: [Search, SearchQuery, NextMetricBlock, BlockRef, MustReadBlock]
  - path: lib/storage/tag_filters.go
    symbols: [TagFilters, NewTagFilters, match, getCommonPrefix]
  - path: lib/storage/part_search.go
    symbols: [partSearch, nextTSID, nextBHS, readIndexBlock]
  - path: lib/storage/metaindex_row.go
    symbols: [metaindexRow, RegisterBlockHeader]
---
## 一句话职责

检索链要回答的是「给定一串标签过滤和一个时间范围，把命中的样本块逐个交出来」。它由三段拼成：`TagFilters` 把过滤条件规范化并维护公共前缀，`indexDB` 用倒排索引把过滤组合变成**有序的 TSID 列表**，`partSearch` 再在每个 part 里用「metaindex → index block → blockHeader」两级索引把这批 TSID 翻译成**具体的数据块位置**。`Search` 是这条链的门面，调用方只看 `NextMetricBlock` 与 `MustReadBlock`。它不负责解析查询语言，不负责把样本算成指标值，也不负责索引写入。

## 机制是什么

`TagFilters` 的结构只有两个字段：`tfs []tagFilter` 与 `commonPrefix []byte`，后者注释写「Common prefix for all the tag filters. Contains encoded `nsPrefixTagToMetricIDs`」。`NewTagFilters()` 直接把 `commonPrefix` 初始化成 `marshalCommonPrefix(nil, nsPrefixTagToMetricIDs)`——也就是说**过滤器的公共前缀在建对象时就固定为「标签倒排空间」**，之后每次 `Add` 都基于它拼键。这也解释了 `getCommonPrefix` 的用途：多个过滤器共享一段前缀，扫描时长度可预期。

`Add` 里塞了不少规范化逻辑。空标签值 `len(value) == 0` 会被改写成「取反匹配 `.+`」，注释说明目的是「filter out all the values with the given tag」；`isRegexp && value == ".*"` 时，正向过滤器直接 `return nil`（注释「Skip tag filter matching anything, since it equals to no filter」），负向则替换成 `.+`。这种「把语义边界写进构造期」的做法，让后面的 `match` 不需要再处理这些特例。

`SearchQuery` 是跨进程的检索请求载体：`SearchQuery` 结构里带租户信息与时间范围，在集群模式下由 vmselect 序列化后发给 vmstorage。`Search.Init` 的签名把整条链的输入都摆出来：`Init(ctx, qt, storage, tfss []*TagFilters, tr TimeRange, maxMetrics int) int`，返回值是「找到的序列数的上界」，注释原话「Init returns the upper bound on the number of found time series」。

两级索引的载体在 `part` 与 `metaindexRow`。`part` 持有 `metaindex []metaindexRow`、`metaindexSizeBytes`，以及 `timestampsFile`/`valuesFile`/`indexFile` 三个只读句柄；`metaindexRow` 的注释写「The row points to a single index block containing block headers」，字段是 `TSID`（该 index block 的**首个** TSID）、`MinTimestamp`、`MaxTimestamp`、`IndexBlockOffset`、`BlockHeadersCount`、`IndexBlockSize`。`RegisterBlockHeader` 维护这些聚合值：第一个 header 直接抄 TSID 与时间范围，后续只扩展 `Min`/`Max`。

**与 prometheus 的对照**：prometheus 的块索引是 `index.Reader` 里的 `postings` 偏移表 + `series` 段，查询时按 label 匹配得到 series ID，再在 chunk 段里找；VictoriaMetrics 的 metaindex 是**一层显式的「跳表」**——每个 `metaindexRow` 只记首 TSID 与时间边界，命中不了就跳过一个 index block，这是把「稀疏索引」用在 TSID 排序流上。

## 怎么实现的

`Search.Init` 先算 `retentionDeadline := int64(fasttime.UnixTimestamp()*1e3) - storage.retentionMsecs`，然后 `s.tsids = storage.SearchTSIDs(ctx, qt, tfss, tr, maxMetrics)` 拿到有序 TSID 列表，再 `s.ts.Init(storage.tb, tsids, tr)` 把列表交给 `tableSearch`。`tableSearch.NextBlock` 会依次遍历所有相关分区与 part，每个 part 起一个 `partSearch`，用堆做多路归并（`partitionSearch` 里就是 `partSearchHeap`），保证输出块按 `(TSID, MinTimestamp)` 有序。

`partSearch.Init(p, tsids, tr)` 的第一件事是**分区级裁剪**：`if p.ph.MinTimestamp <= tr.MaxTimestamp && p.ph.MaxTimestamp >= tr.MinTimestamp` 才接管 `tsids`，否则 `tsids` 为空、后续 `nextTSID` 立刻 `io.EOF`——一个只含不相交时间范围的 part 在这里就被跳过了。随后 `ps.nextTSID()` 把游标指向第一个待查 TSID。

`NextBlock` 的主循环是「没有 blockHeaders 就取下一批，有了就逐个判时间范围」：

```
for {
    if ps.err != nil { return false }
    if len(ps.bhs) == 0 { if !ps.nextBHS() { return false } }
    if ps.searchBHS() { return true }
}
```

`nextBHS` 才是两级索引的核心。它先 `skipTSIDsSmallerThan(&ps.metaindex[0].TSID)`——若当前 TSID 比 metaindex 首项小，快路径试一次 `nextTSID`，不行再 `sort.Search` 二分跳到不小于该值的 TSID，注释点明这是「Slower path - binary search for the next TSID」。接着 `skipSmallMetaindexRows` 整段跳过不可能命中的 metaindex 行，然后对首个 `mr` 做两道时间裁剪：`if mr.MaxTimestamp < ps.tr.MinTimestamp { continue }` 与 `if mr.MinTimestamp > ps.tr.MaxTimestamp { continue }`。通过后才用 `blockcache.Key{Part: ps.p, Offset: mr.IndexBlockOffset}` 去 `ibCache` 试缓存，未命中才 `ps.readIndexBlock(mr)` 真读。读到 index block 后 `ps.bhs` 就是一批 `blockHeader`，`searchBHS` 再按 TSID 与时间范围逐条筛。

`Search.NextMetricBlock` 在多路归并之上又加了一层业务过滤：若 `tsid.MetricID != s.prevMetricID` 且 `s.ts.BlockRef.bh.MaxTimestamp < s.retentionDeadline`，直接 `continue` 跳过（注释「Skip the block, since it contains only data outside the configured retention」）；随后用 `s.mns.search(...)` 反查 `MetricName`，查不到也跳过并说明「It should be automatically fixed」。`MustReadBlock` 最后按 `bh.TimestampsBlockOffset` / `ValuesBlockOffset` 读出两块字节，交给 `Block` 解码。

## 关键取舍

**源码事实：** `lib/storage/search.go` 的 `Search.Init` 注释「Init returns the upper bound on the number of found time series」，`NextMetricBlock` 有 `s.retentionDeadline` 裁剪与 `s.mns.search` 缺失即跳过的分支；`BlockRef` 注释「BlockRef is valid only until the corresponding Search is valid, i.e. it becomes invalid after Search.MustClose is called」。`lib/storage/tag_filters.go` 的 `TagFilters` 只有 `tfs` 与 `commonPrefix` 两个字段，`NewTagFilters` 把前缀固定为 `nsPrefixTagToMetricIDs`，`Add` 对空值与 `.*` 做特例改写。`lib/storage/part_search.go` 的 `partSearch.Init` 做 part 级时间裁剪，`nextBHS` 先 `skipTSIDsSmallerThan` 再 `skipSmallMetaindexRows`，并在时间不相交时 `continue`。`lib/storage/metaindex_row.go` 的 `metaindexRow` 字段与 `RegisterBlockHeader` 的聚合逻辑。

**架构推论：** 其一，**有序 TSID 是整条链的地基**——只有输出有序，才能用二分跳、才能用堆归并、才能让 `metaindexRow` 只记首 TSID。其二，**两级稀疏索引**让「打开一个 part」的成本从「读全部 header」降到「读一个 index block」。其三，**每层都先做时间裁剪**（part 级、metaindex 级、block 级），说明时间范围是最便宜的过滤维度。其四，**`blockcache` 缓存的是 index block 而不是数据块**，因为索引块被反复读、数据块往往只读一次。其五，**`BlockRef` 的生命周期绑在 `Search` 上**，避免为每个块分配独立对象，代价是调用方必须小心不要跨 `MustClose` 持有。

**而有一处主核明显更强：** 主核 `engine/db/` 的查询有**真正的优化器与代价模型**：可以选择索引扫描、位图扫描、顺序扫描，可以 join 重排，`EXPLAIN` 能给出每步的估算行数。VictoriaMetrics 的「规划」只有两条固定启发式——过滤条件按历史 `loopsCount` 排序、时间范围逐层裁剪——没有代价模型、没有 join 重排、也没有可展示的执行计划（只有 `querytracer` 的日志字符串）。主核在查询规划能力上明显更强。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lib/storage/search.go` | `Search` | 检索门面（`Init`/`NextMetricBlock`/`MustClose`） |
| `lib/storage/search.go` | `SearchQuery` | 跨进程检索请求 |
| `lib/storage/search.go` | `BlockRef` / `MustReadBlock` | 块引用与块读取 |
| `lib/storage/tag_filters.go` | `TagFilters` / `NewTagFilters` | 过滤条件与固定公共前缀 |
| `lib/storage/tag_filters.go` | `match` / `getCommonPrefix` | 单条过滤匹配与前缀获取 |
| `lib/storage/part_search.go` | `partSearch` | 单 part 的块流（堆归并） |
| `lib/storage/part_search.go` | `nextTSID` / `nextBHS` / `readIndexBlock` | TSID 跳转、两级索引推进、索引块读取 |
| `lib/storage/metaindex_row.go` | `metaindexRow` / `RegisterBlockHeader` | 稀疏索引行的字段与聚合 |

## 参考

- [VictoriaMetrics 源码：lib/storage/part_search.go](https://github.com/VictoriaMetrics/VictoriaMetrics/blob/master/lib/storage/part_search.go)
- [VictoriaMetrics 源码：lib/storage/search.go](https://github.com/VictoriaMetrics/VictoriaMetrics/blob/master/lib/storage/search.go)
- [VictoriaMetrics 查询性能调优文档](https://docs.victoriametrics.com/victoriametrics/troubleshooting/)

## 与主核 / AI 的关系

主核 `engine/db/` 的检索路径是「解析 SQL → 优化器选路径 → B+ 树定位 → 堆取行」，每一段都有独立的可观测面；VictoriaMetrics 的检索路径是「标签过滤 → 倒排取 TSID → 稀疏索引定位块」，**没有优化器这一段**，规划智慧被摊进了数据结构里（有序 TSID、两层稀疏索引、逐层时间裁剪）。

**具体对照**：`metaindexRow` 的「首 TSID + 时间范围」≈ 主核 B+ 树的分支页（只存子页的最小键），思路完全一样，只是 VM 的「键」是 TSID 与时间戳的二元组；`skipTSIDsSmallerThan` 的二分跳 ≈ 主核 index scan 定位起始叶页；`blockcache` 缓存索引块 ≈ 主核 shared_buffers 缓存索引页；`Search.NextMetricBlock` 的 `retentionDeadline` 裁剪 ≈ 主核的行级可见性检查，但 VM 检查的是「整块是否全部过期」而非「这一行是否对我的快照可见」。**主核更强的一处**是执行计划的可观测性：主核 `EXPLAIN ANALYZE` 能给真实行数与耗时，VM 只能靠 `querytracer` 的字符串轨迹。

对 agent 工程直接的启示有五条。其一，**「输出有序」是所有后续优化的前提**：先把结果排序，再谈跳表与归并。其二，**「稀疏索引优于稠密索引」**：像 `metaindexRow` 那样每条只记首键与范围，索引体积可压到数据的千分之一。其三，**「多层裁剪，先粗后细」**：先按目录级时间范围排除，再按索引块排除，最后才读数据。其四，**「缓存索引不缓存数据」**：复用率高的是导航结构而不是载荷。其五，**「引用对象绑生命周期」**：`BlockRef` 随 `Search` 失效，避免为每个结果分配堆对象。
