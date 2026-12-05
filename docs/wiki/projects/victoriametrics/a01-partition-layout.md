---
project: victoriametrics
feature: partition-layout
title: 月度分区与三层 part 结构
page_type: feature
schema_version: 1
refs:
  - path: lib/storage/partition.go
    symbols: [partition, rawRowsShards, AddRows, flushRowssToInmemoryParts, inmemoryParts, smallParts, bigParts, maxInmemoryParts, defaultPartsToMerge]
  - path: lib/storage/raw_row.go
    symbols: [rawRow, rawRowsShards, pendingRowsFlushInterval]
  - path: lib/storage/table.go
    symbols: [table, mustOpenTable, MustAddRows]
---
## 一句话职责

`lib/storage` 把时序数据按**自然月**切成互不重叠的 `partition`，每个分区内部再按「内存 → 小文件 part → 大文件 part」三层组织数据。`partition` 自己持有三类 part 切片（`inmemoryParts`、`smallParts`、`bigParts`）、一个候选缓冲区（`rawRows rawRowsShards`）和一份该分区的倒排索引 `idb *indexDB`，名字形如 `YYYY_MM`，时间范围由 `tr TimeRange` 圈定。它只解决「一份数据这段时间放哪一层」；过期分区怎么丢交给保留期看门狗，索引键怎么解释交给 `indexDB`，合并策略交给后台合并器。这一层是把「无界的写入流」折成「可管理的时间桶」的第一道结构。

## 机制是什么

`partition` 的字段注释本身就是设计说明：`rawRows` 是「recently added rows that haven't been converted into parts yet」，注释紧跟一句关键限定——「rawRows aren't visible for search due to performance reasons」，即刚进缓冲区的行**查不到**；`inmemoryParts` 是「inmemory parts with recently ingested data, which are visible for search」，一经转换就可见；`smallParts` 与 `bigParts` 都标注「file-based」，区别只在条目数。三层不是审美选择，而是把「可见性」与「持久性」拆成两个独立维度：写入先变得可见（内存 part），再变得可恢复（落盘 part），最后变得紧凑（大 part）。

三层之间还有一条不那么显眼但很关键的线索：**part 的大小上限不是一个常数，而是一个由剩余内存算出来的函数**。`getMaxInmemoryPartSize()` 的注释是「Allocate 10% of allowed memory for in-memory parts」，实现在 `max(uint64(0.1*float64(memory.Allowed())/maxInmemoryParts), 1e6)`——把允许内存的 10% 摊给 60 个内存 part；`pt.getMaxSmallPartSize()` 的注释是「Small parts are cached in the OS page cache, so limit their size by the remaining free RAM」，用 `max(uint64(mem)/defaultPartsToMerge, 10e6)` 并再被 `getMaxOutBytes` 夹一次。也就是说这一层的「规模」同时受内存配额、去重常数 `defaultPartsToMerge`、剩余磁盘三者约束。

三个常量把这三层的规模钉住：`maxInmemoryParts = 60`（注释承认实际值可能超出，如果内存合并器跟不上新 part 的产生速度）、`defaultPartsToMerge = 15`（注释写明「has been obtained empirically - it gives the lowest possible overhead」）、`maxBigPartSize = 1e12`（注释说它限制的是「构建大 part 的最大耗时」，这个时间不该超过几天）。缓冲区侧另有两条：`numRawRowsShards = cgroup.AvailableCPUs()`（注释：分片越多，多核上的 CPU 争用越低、带宽越高）与 `pendingRowsFlushInterval = 2 * time.Second`（注释：保证缓冲行落成 part 从而对检索可见）。

**与 prometheus 的对照在这里第一次显形**：prometheus 的 `Head` 是一个**按 series 索引的样本容器**，写入即进 chunk 链、可见性由 `DB.blocks` 与 `Head` 的边界统一管；VictoriaMetrics 的分区**不按 series 组织**，它按时间组织，series 身份完全外置到 `TSID` 加倒排索引里。所以 VM 的「可见」是 part 级的原子切换，prometheus 的「可见」是 series 级的 chunk 追加。

## 怎么实现的

写入路径是「四跳」。第一跳 `partition.AddRows(rows []rawRow)`，注释把前置条件写死：所有行必须落在该分区的时间范围内、必须有合法的 `PrecisionBits`；函数体只在 `isDebug` 时逐行校验，然后调 `pt.rawRows.addRows(pt.flushRowssToInmemoryParts, rows)`。第二跳在 `rawRowsShards.addRows`：用 `shardIdx.Add(1) % shardsLen` 轮转选分片写，攒到 `defaultPartsToMerge` 条就交出 `rowssToFlush` 整批 flush，避免每行一次转换。

第三跳 `flushRowssToInmemoryParts(rowss)`：先滤掉空切片，再按 `inmemoryPartsConcurrencyCh` 限流并发地用 `mustCreateInmemoryPart` 造内存 part，随后**在内存里反复合并**（`mustMergeInmemoryParts`），直到剩余 part 的 `size >= getMaxInmemoryPartSize()` 才 `addToInmemoryParts`——最后这个函数在锁内追加切片并立刻 `startInmemoryPartsMergerLocked()`，把后续合并交给后台。`mustCreateInmemoryPart` 里有三处 panic 断言（`MinTimestamp > MaxTimestamp`、早于分区下界、晚于分区上界），是分区边界的最后防线。

三层 part 的落地还要靠一份清单文件才能快速恢复。`partNamesJSON` 只有 `Small []string` 与 `Big []string` 两个字段，`mustWritePartNames(pwsSmall, pwsBig, dstDir)` 把两串 part 目录名 marshal 成 JSON 后 `fs.MustWriteAtomic` 到 `partsFilename`；`getPartNames` 会跳过 `pw.mp != nil` 的内存 part（注释「Skip in-memory parts」）并 `sort.Strings` 排序。启动时 `mustReadPartNames` / `mustReadPartNamesFromDir` 读回这份清单，比逐个 `readdir` 加解析目录名要快，也让「哪些 part 属于本分区」有了单一权威来源。

第四跳在 `table` 层：`table.MustAddRows(rows)` 先拿分区快照，逐个试 `ptw.pt.HasTimestamp(rows[j].Timestamp)`，找到能容纳整批的分区就把它**换到 `tb.ptws` 首位**（注释：下次更快命中），然后 `ptw.pt.AddRows(rows)` 直接返回；`mustOpenTable` 负责建 `small/`、`big/`、`indexdb/` 三套目录并 `mustOpenPartitions` 恢复。

## 关键取舍

**源码事实：** `lib/storage/partition.go` 的 `type partition struct` 写明 `rawRows` 注释「aren't visible for search due to performance reasons」，`inmemoryParts` 注释「visible for search」，`smallParts`/`bigParts` 注释「file-based」；常量 `maxInmemoryParts = 60`（注释承认实际可能超出）、`defaultPartsToMerge = 15`（「obtained empirically」）、`maxBigPartSize = 1e12`（按「构建耗时不超过几天」定）、`dataFlushInterval = 5 * time.Second`。`lib/storage/raw_row.go` 有 `numRawRowsShards = cgroup.AvailableCPUs()` 与 `pendingRowsFlushInterval = 2 * time.Second`。`lib/storage/table.go` 的 `MustAddRows` 在命中分区后把该分区换到 `tb.ptws` 首位，注释「so it will be detected faster next time」。

**架构推论：** 其一，**缓冲不可见是刻意的性能交易**——省掉写入时维护可检索结构，代价是最新两秒的数据查不到。其二，**三层 part 而非一层**，是因为「小文件多」与「大文件合并慢」两个问题的最优解不同：小 part 用数量换写放大，大 part 用合并耗时换读放大。其三，**按 CPU 数分片 + 整批 flush** 说明瓶颈被认定为锁争用而不是编码。其四，**分区名里编码了 `RowsCount/BlocksCount/Min-MaxTimestamp`**，让启动恢复不必读全部元数据。其五，**分区键是自然月**，所以「跨月查询」必然是多分区 fan-out，这是后续所有检索路径的结构前提。

**而有一处主核明显更强：** 主核 `engine/db/` 的页与表空间由 buffer pool 统一管理，脏页有 `pg_buffercache` 式的可观测面、崩溃后由 WAL 保证「已提交即可恢复」；VictoriaMetrics 在 `lib/storage` 里**根本没有 WAL**（全目录搜不到 WAL 实现），只能靠 `dataFlushInterval = 5s` 的定时落盘兜底，进程崩在两次 flush 之间就丢内存 part。主核在这一点的持久性语义是硬保证，VM 是尽力而为。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lib/storage/partition.go` | `partition` | 分区结构体，持有三层 part 与 `idb` |
| `lib/storage/partition.go` | `AddRows` | 入口，把行交给 `rawRows` |
| `lib/storage/partition.go` | `flushRowssToInmemoryParts` | 缓冲 → 内存 part，含内存内合并 |
| `lib/storage/partition.go` | `mustCreateInmemoryPart` | 造内存 part 并断言分区边界 |
| `lib/storage/raw_row.go` | `rawRowsShards` | 按 CPU 数分片的候选缓冲 |
| `lib/storage/raw_row.go` | `pendingRowsFlushInterval` | 2 秒可见性上限 |
| `lib/storage/table.go` | `table` / `mustOpenTable` | 分区集合与目录恢复 |
| `lib/storage/table.go` | `MustAddRows` | 选分区并把命中分区提到首位 |

## 参考

- [VictoriaMetrics 源码：lib/storage/partition.go](https://github.com/VictoriaMetrics/VictoriaMetrics/blob/master/lib/storage/partition.go)
- [VictoriaMetrics 存储架构文档](https://docs.victoriametrics.com/victoriametrics/single-server-victoriametrics/#storage)
- [VictoriaMetrics 源码：lib/storage/raw_row.go](https://github.com/VictoriaMetrics/VictoriaMetrics/blob/master/lib/storage/raw_row.go)

## 与主核 / AI 的关系

主核 `engine/db/` 的对应物是「表空间 + 段 + buffer pool」这套三层映射：主核用 B+ 树把行放进页、页放进段，脏页由 buffer pool 刷盘；VM 用时间桶把行放进 part、part 放进分区，脏 part 由定时器刷盘。差别在于**主核的层是为了定位一行，VM 的层是为了丢弃一段时间**——主核删数据要逐页写 undo，VM 删数据只需 `os.RemoveAll` 一个目录。

**具体对照**：`partition.tr TimeRange` ≈ 主核的表空间按时间的分区裁剪；`inmemoryParts` ≈ buffer pool 里被钉住的脏页，但 VM 的脏页**直接参与查询**（可见），主核的脏页要先落盘才进检查点；`rawRows` 缓冲 ≈ 主核的 WAL buffer，但 VM 的缓冲**不写日志**，崩溃即丢；`defaultPartsToMerge = 15` ≈ 主核 checkpoint 的批量页数，都是「经验值而非推导值」。

对 agent 工程直接的启示有五条。其一，**「写入缓冲要显式声明不可见窗口」**：agent 的工具结果落库后有一段不可检索期，必须在 API 上写明而不是让人误判。其二，**「按 CPU 数分片 + 整批提交」**：并发写共享状态时先分片再批量。其三，**「层级规模用经验常量钉住」**：像 `maxInmemoryParts = 60` 那样给每层一个硬上限，并在注释里承认它是经验值。其四，**「元数据编码进名字」**：agent 的产物文件名应带上足以判断是否需要打开的摘要信息。其五，**「没有 WAL 就要承认丢数窗口」**：如果 agent 的记忆写入不做 fsync，必须把「最多丢 5 秒」写进文档。
