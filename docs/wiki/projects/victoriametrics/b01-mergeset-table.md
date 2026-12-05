---
project: victoriametrics
feature: mergeset-table
title: mergeset 前缀有序 LSM 表
page_type: feature
schema_version: 1
refs:
  - path: lib/mergeset/table.go
    symbols: [Table, MustOpenTable, AddItems, maxInmemoryParts, maxPartSize, pendingItemsFlushInterval, flushInmemoryPartsToFiles]
  - path: lib/mergeset/encoding.go
    symbols: [inmemoryBlock, commonPrefixLen]
  - path: lib/mergeset/merge.go
    symbols: [mergeBlockStreams, blockStreamMerger]
---
## 一句话职责

`lib/mergeset` 是 VictoriaMetrics 的**通用 LSM 表**：它只接受「已排序的字节切片」（`Item`），把它们缓冲成内存块、刷成 part、再把多个 part 归并成一个，对外只提供「按前缀找条目」与「按前缀遍历」两类能力。它**不理解键的语义**——`indexDB` 的倒排索引、`date_metric_id_cache`、`metricsmetadata` 等等都是它的消费者，各自把自己的命名空间前缀编进键里。这一层是把「有序键值对」这件事从「时序」里抽出来的关键抽象。

## 机制是什么

`Table` 的核心状态是两组 part 切片与一个缓冲区：`inmemoryParts`、`fileParts`（注意与 `lib/storage` 的三层不同，这里是**两层**：内存与文件），以及 `rawItems`（裸条目的分片缓冲）。`MustOpenTable` 的签名把它需要的外部输入全暴露了：`path`、`flushInterval`、`flushCallback func()`、`flushCallbackInterval`、`prepareBlock PrepareBlockCallback`、`isReadOnly *atomic.Bool`。其中 `flushCallback` 的作用在注释里写得很清楚——`defaultFlushCallbackInterval = 10 * time.Second` 那条注释说「It is set relatively high in order to improve the effectiveness of caches reset by flushCallback」，即刷盘时顺手清掉索引侧缓存。

四个常量定义了这一层的规模与节奏：`maxInmemoryParts = 30`（注释：「This limit allows reducing CPU usage under high ingestion rate」，并且「If this number is reached, then the data ingestion is paused until background mergers reduce the number of parts below this number」——这是**背压**）、`defaultPartsToMerge = 15`、`maxPartSize = 400e9`（注释：应由「合并该规模 part 所需时间不超过一天」来约束）、`pendingItemsFlushInterval = time.Second`（数据可见性上限）。

索引块的组织靠两个结构：`inmemoryBlock`（内存里的一组条目 + 公共前缀）与 `blockHeader`，后者持有 `commonPrefix`、`firstItem`、`marshalType`、`itemsCount`、`itemsBlockOffset`、`lensBlockOffset` 等字段——**每个块只存公共前缀一次，每个条目只存后缀与长度**，这是 `commonPrefixLen` 存在的理由。

**与 prometheus 的对照**：prometheus 的索引是 `index.MemPostings`（内存倒排）+ 块内 `index.Reader` 的自定义格式，属于「为倒排专门写的结构」；VM 把这件事完全泛化——倒排索引只是 mergeset 里的一批前缀键，所以**索引与数据走同一套合并代码**。

## 怎么实现的

写入是 `AddItems(items [][]byte)`：注释写明「The function ignores items with length exceeding maxInmemoryBlockSize. It logs the ignored items」，然后 `tb.rawItems.addItems(tb, items)` 交给分片缓冲，同时累加 `itemsAdded` 与 `itemsAddedSizeBytes` 两个计数。缓冲到 `pendingItemsFlushInterval` 就由 `pendingItemsFlusher`（ticker 固定 1 秒，注释「do not add jitter in order to guarantee flush interval」）调 `flushPendingItems`，转成 `inmemoryParts`。再往下一步是 `flushInmemoryPartsToFiles`，由 `inmemoryPartsFlusher` 按 `tb.flushInterval` 触发，把内存 part 落成 `fileParts`。

合并由 `mergeBlockStreams(ph, bsw, bsrs, prepareBlock, stopCh, itemsMerged)` 完成：它从 `bsmPool` 取一个 `blockStreamMerger`，`Init` 时把每个 `blockStreamReader` 的首块 `Next()` 出来塞进 `bsrHeap` 并 `heap.Init`，然后 `Merge` 循环从堆顶取最小条目、写进 `bsw`。`Merge` 里有三处值得注意：其一，`updateStats` 把 `itemsMerged` 的更新**按秒攒批**，注释明确说这是为了「minimize expensive updates of itemsMerged var from concurrently running goroutines」并引用了一个 issue；其二，`flushIB` 负责把攒够的条目写成一个块；其三，`prepareBlock` 回调的契约写在类型注释里——「The callback must return sorted items. The first and the last item must be unchanged」，这是 mergeset 允许消费者介入合并的唯一口子（`indexDB` 用它做 `mergeTagToMetricIDsRows`）。

`commonPrefixLen` 在 `encoding.go` 里被 `updateCommonPrefixSorted` / `updateCommonPrefixUnsorted` 使用，实现「块内公共前缀」的增量维护；`maxInmemoryBlockSize` 则决定一个块能装多少字节，超出就切块。

## 关键取舍

**源码事实：** `lib/mergeset/table.go` 定义 `Table` 与 `MustOpenTable`，常量 `maxInmemoryParts = 30`（注释含「the data ingestion is paused until background mergers reduce the number of parts below this number」）、`defaultPartsToMerge = 15`、`maxPartSize = 400e9`、`pendingItemsFlushInterval = time.Second`、`defaultFlushCallbackInterval = 10 * time.Second`；`mergeInmemoryPartsToFiles` 用 `getPartsForOptimalMerge` 分批并发合并。`lib/mergeset/merge.go` 的 `mergeBlockStreams` 从 `bsmPool` 复用 `blockStreamMerger`，`Merge` 里按秒攒批更新 `itemsMerged`；`PrepareBlockCallback` 注释要求「must return sorted items. The first and the last item must be unchanged」。`lib/mergeset/encoding.go` 有 `inmemoryBlock` 与 `commonPrefixLen`。

**架构推论：** 其一，**泛化成「有序 KV」是最大的抽象收益**：索引、元数据、缓存全走一套代码，一套合并 bug 只需修一次。其二，**块内公共前缀**是倒排索引的关键压缩手段——同一标签的 metricID 列表前缀高度一致，只存一次能省掉大量字节。其三，**`maxInmemoryParts` 触发背压而非丢数据**，把「内存撑爆」换成「写入变慢」，是有意的可用性取舍。其四，**`flushCallback` 允许在刷盘时清缓存**，解决了「缓存与落盘不一致」这类问题而不需要在读路径加校验。其五，**`prepareBlock` 契约里锁死「首尾条目不变」**，保证合并后 part 的 `firstItem/lastItem` 元数据仍然有效，不用重新扫描。

**而有一处主核明显更强：** 主核 `engine/db/` 的 B+ 树有**原地更新与精确的页级并发控制**（latch 分级、SMO 保护），一次写只改一条路径上的页；mergeset 是 append-only，同一条键的多次写入会留在多个 part 里，直到合并才消失——**写放大与读放大都更高**，而且没有「更新一条已有条目」的低成本路径。主核在点更新场景下明显更强。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lib/mergeset/table.go` | `Table` | LSM 表主体，两层 part + 缓冲 |
| `lib/mergeset/table.go` | `MustOpenTable` | 打开/创建，注入 flush 回调与只读标志 |
| `lib/mergeset/table.go` | `AddItems` | 条目写入入口（超长丢弃并记日志） |
| `lib/mergeset/table.go` | `maxInmemoryParts` | 内存 part 上限，触顶即背压 |
| `lib/mergeset/table.go` | `maxPartSize` | 单 part 上限（按合并耗时定） |
| `lib/mergeset/table.go` | `flushInmemoryPartsToFiles` | 内存 part → 文件 part |
| `lib/mergeset/encoding.go` | `inmemoryBlock` / `commonPrefixLen` | 块内前缀压缩 |
| `lib/mergeset/merge.go` | `mergeBlockStreams` | 多路归并主循环 |
| `lib/mergeset/merge.go` | `blockStreamMerger` | 归并器（堆 + 攒批统计） |

## 参考

- [VictoriaMetrics 源码：lib/mergeset/table.go](https://github.com/VictoriaMetrics/VictoriaMetrics/blob/master/lib/mergeset/table.go)
- [VictoriaMetrics 索引与 mergeset 设计说明](https://docs.victoriametrics.com/victoriametrics/single-server-victoriametrics/#indexdb)
- [VictoriaMetrics 源码：lib/mergeset/encoding.go](https://github.com/VictoriaMetrics/VictoriaMetrics/blob/master/lib/mergeset/encoding.go)

## 与主核 / AI 的关系

主核 `engine/db/` 的对应物是 **B+ 树 + WAL**：B+ 树支撑点查与范围扫，WAL 支撑崩溃恢复；mergeset 没有 WAL，靠「part 一旦落盘就不可变」获得类似的恢复能力——它是**用不可变性替代日志**。主核的 `index/btree.c` 有 `db_index_*` 系列 API 与显式的 latch 层级；mergeset 只有一个 `Table`，并发靠 `partsLock` 与引用计数。

**具体对照**：`inmemoryParts` + `fileParts` 两层 ≈ 主核 buffer pool + 堆文件的页，但主核按页 pin、mergeset 按 part 引用计数；`maxInmemoryParts = 30` 的背压 ≈ 主核 `bgwriter` 的脏页水位，但主核是后台写、mergeset 是**拒收式限流**；`commonPrefixLen` 的前缀压缩 ≈ 主核 B+ 树页内的前缀压缩（`pg_index` 的 deduplication），思路一致但 mergeset 用在整个条目流上；`PrepareBlockCallback` ≈ 主核 index AM 的 `aminsert` 回调，但约束更窄。

对 agent 工程直接的启示有五条。其一，**「泛化一层、复用到底」**：把「键值有序」抽出来后，索引与元数据共用一个引擎，维护成本骤降。其二，**「不可变段 + 后台合并」比「原地更新 + 日志」更容易保证一致性**，代价是写放大。其三，**「触顶背压优于丢数据」**：资源耗尽时应让上游变慢。其四，**「回调要限制契约」**：`prepareBlock` 只允许改中间、不许动首尾，这类约束让优化不破坏元数据。其五，**「统计更新攒批」**：高频计数器先本地累加、按秒合并，避免热点原子变量争用。
