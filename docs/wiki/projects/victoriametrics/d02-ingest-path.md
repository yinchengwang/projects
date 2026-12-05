---
project: victoriametrics
feature: ingest-path
title: 接入侧的插入上下文与行批
page_type: feature
schema_version: 1
refs:
  - path: app/vminsert/common/insert_ctx.go
    symbols: [InsertCtx, TryPrepareLabels, WriteDataPoint, addRow, FlushBufs]
  - path: lib/storage/metric_name.go
    symbols: [MetricName, MarshalMetricNameRaw, UnmarshalRaw]
  - path: lib/storage/storage.go
    symbols: [Storage, AddRows, maxMetricRowsPerBlock]
---
## 一句话职责

写入侧要解决的是「几十种协议的写入格式，怎么变成同一种可下推的行」。`app/vminsert/common/insert_ctx.go` 的 `InsertCtx` 就是这个归一化点：每个请求复用一个上下文，先把标签规范化（`TryPrepareLabels`）、再把 `(ts, value)` 写成 `storage.MetricRow`（`WriteDataPoint` → `addRow`）、攒够就 `FlushBufs` 一次性交给 `vmstorage.VMInsertAPI.WriteRows`。它不负责落盘、不负责索引、也不负责查询。

## 机制是什么

`InsertCtx` 的字段划分暴露了它的三段职责：`Labels sortedLabels` 是当前序列的标签，`mrs []storage.MetricRow` 是待提交的行批，`mms []metricsmetadata.Row` 是元数据行批，`metricNameBuf []byte` 是所有行的标签编码共用的字节池，`relabelCtx` 与 `streamAggrCtx` 分别是 relabel 与流式聚合的上下文，`skipStreamAggr bool` 是它们的开关。**一个 `InsertCtx` 服务一个请求，其中所有行共享同一个 `metricNameBuf`** ——这是整个写入侧的分配优化核心。

标签的编码格式在 `lib/storage/metric_name.go`。`MetricName` 只有两个字段：`MetricGroup []byte` 与 `Tags []Tag`，注释写「Tags are optional. They must be sorted by tag Key for canonical view. Use sortTags method.」`MarshalMetricNameRaw(dst, labels)` 把 `[]prompb.Label` 编码成一条字节串，规则很具体：跳过空值标签（注释「Skip labels without values, since they have no sense in prometheus」）、把 `__name__` 的 `Name` 截成空串（于是指标名以「空键」的形式出现）、每个字段前放 2 字节长度（`marshalStringFast` 里 `if len(s) > math.MaxUint16 { logger.Panicf(...) }`）。`UnmarshalRaw` 是严格逆过程：读到 `len(key) == 0` 就写 `mn.MetricGroup`，否则 `mn.AddTagBytes(key, value)`。

为什么用「空键代表指标名」这种巧妙编码？因为它让「标签集」与「指标名」共用同一套 `(key, value)` 序列化格式，`sortTags` 只需把 `job` 类标签挪到 `Tags[0]`、`instance` 类挪到 `Tags[1]`（注释：「This guarantees that indexdb entries for the same (job, instance) are located close to each other on disk. This reduces disk seeks and disk read IO」），而**不需要为指标名单独开一个字段**。`sortTags` 还负责去重：「The last tag value wins for duplicate tags」，用 `sort.Stable` 而非 `sort.Sort`，注释解释「in order to preserve the order of tags with duplicate keys」以及「sort.SliceStable allocates a lot」。

**与 prometheus 的对照**：prometheus 的 `labels.Labels` 是一串 `(name, value)` 的**结构体切片**，写入时直接进 `Head`，序列化只在 WAL 与远端写时发生；VictoriaMetrics 在接入侧就把标签**压成一条字节串**（`MetricNameRaw`），后续存储与索引全用这条字节串，避免反复解析。

## 怎么实现的

`TryPrepareLabels(hasRelabeling bool)` 是每条序列一次的前置步骤。它先按需 `ApplyRelabeling()`，`len(ctx.Labels) == 0` 就返回假（整个序列被丢弃）；再检查 `timeserieslimits.Enabled() && timeserieslimits.IsExceeding(ctx.Labels)`，超限也返回假；最后 `ctx.SortLabelsIfNeeded()` 排序。注意它返回 `bool` 而不是 error——**丢弃是正常路径**，调用方据此跳过这一行。

`WriteDataPoint(prefix, labels, timestamp, value)` 只有两步：`metricNameRaw := ctx.marshalMetricNameRaw(prefix, labels)`，然后 `ctx.addRow(metricNameRaw, timestamp, value)`。`marshalMetricNameRaw` 用「记下起点、往共享缓冲追加、切出不含多余容量的切片」这套手法：`start := len(ctx.metricNameBuf)`、追加 prefix 与 `storage.MarshalMetricNameRaw` 结果、`metricNameRaw := ctx.metricNameBuf[start:]`、最后 `return metricNameRaw[:len(metricNameRaw):len(metricNameRaw)]`——三下标切片是为了**禁止后续 append 越界写到别人身上**。

`addRow` 往 `ctx.mrs` 追加一条 `storage.MetricRow{MetricNameRaw, Timestamp, Value}`，然后在 `len(ctx.metricNameBuf) > 16*1024*1024` 时主动 `ctx.FlushBufs()` 早提交，防止一个请求把缓冲撑爆。

`FlushBufs()` 的顺序很关键：先看流式聚合是否启用（`sas.IsEnabled() || deduplicator != nil` 且未 `skipStreamAggr`），把 `ctx.mrs` 推进 `streamAggrCtx` 并按需 `dropAggregatedRows` 移除已聚合的原始行；然后 `ingestionRateLimiter.Register(len(ctx.mrs))` 记限流额度；再 `err := vmstorage.VMInsertAPI.WriteRows(ctx.mrs)`；无论成败都 `ctx.Reset(0)`；失败则包成 `httpserver.ErrorWithStatusCode` 并置 `http.StatusServiceUnavailable`。**`INSERT` 的接口只有 `WriteRows`/`WriteMetadata`/`IsReadOnly` 三个方法**（见 `lib/vminsertapi/api.go`），所以接入侧与存储侧的解耦点是这个三方法接口。

存储侧 `Storage.AddRows(mrs []MetricRow, precisionBits uint8)` 把大批行再切成 `maxMetricRowsPerBlock = 8000` 的小块逐块调 `s.add(...)`，注释说「Add rows to the storage in blocks with limited size in order to reduce memory usage」；`getMetricRowsInsertCtx` 从 `sync.Pool` 取 `metricRowsInsertCtx{rrs, tmpMrs}` 复用缓冲。

## 关键取舍

**源码事实：** `app/vminsert/common/insert_ctx.go` 的 `InsertCtx` 持有 `mrs []storage.MetricRow`、`metricNameBuf []byte`、`relabelCtx`、`streamAggrCtx`、`skipStreamAggr`；`TryPrepareLabels` 在标签空/超限时返回 `false`；`addRow` 在 `len(ctx.metricNameBuf) > 16*1024*1024` 时主动 `FlushBufs`；`FlushBufs` 先做流式聚合与限流登记，再 `vmstorage.VMInsertAPI.WriteRows(ctx.mrs)`，失败包成 `http.StatusServiceUnavailable`。`lib/storage/metric_name.go` 的 `MarshalMetricNameRaw` 跳过空值标签并把 `__name__` 的 Name 截空，`marshalStringFast` 在长度超 `math.MaxUint16` 时 panic；`sortTags` 把 job 类标签移到 `Tags[0]`、instance 类移到 `Tags[1]` 并用 `sort.Stable` 去重（后者胜）。`lib/storage/storage.go` 的 `maxMetricRowsPerBlock = 8000` 与 `Storage.AddRows` 的分块循环。

**架构推论：** 其一，**「一条序列一条字节串」**把标签解析成本从「每行一次」降到「每序列一次」，是写入吞吐的第一贡献项。其二，**共享 `metricNameBuf`** 把分配次数从 O(行数) 降到 O(1)，代价是持有周期变长、需要显式 `FlushBufs` 兜底。其三，**接入侧只有三方法接口**，使得「单机版直接调 `VMStorage`」与「集群版走 RPC」可以共用同一份解析代码。其四，**流式聚合在 flush 时做**而不是每行做，让聚合能在整批数据上运作。其五，**`16MB` 的早提交阈值**是「单请求内存上限」与「提交次数」之间的实证折中。

**而有一处主核明显更强：** 主核 `engine/db/` 的写入有**事务边界**：`BEGIN`/`COMMIT` 让一批写入要么全成功要么全回滚，失败时不会留下半批数据。VictoriaMetrics 的 `InsertCtx` 攒到 `16MB` 就 `FlushBufs` 提交，中途失败**已提交的批次无法回滚**，只能靠调用方重试（而重试又依赖去重机制吸收重复）。主核在写入的原子性上明显更强。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `app/vminsert/common/insert_ctx.go` | `InsertCtx` | 每请求复用的插入上下文 |
| `app/vminsert/common/insert_ctx.go` | `TryPrepareLabels` | relabel / 限流 / 排序，返回是否保留 |
| `app/vminsert/common/insert_ctx.go` | `WriteDataPoint` / `addRow` | 标签编码 + 行入批 |
| `app/vminsert/common/insert_ctx.go` | `FlushBufs` | 聚合、限流登记、下推存储 |
| `lib/storage/metric_name.go` | `MarshalMetricNameRaw` / `UnmarshalRaw` | 标签集 ↔ 字节串 |
| `lib/storage/metric_name.go` | `MetricName` | `MetricGroup` + 已排序 `Tags` |
| `lib/storage/storage.go` | `AddRows` / `maxMetricRowsPerBlock` | 8000 行分块下推 |
| `lib/storage/storage.go` | `Storage` | 存储门面 |

## 参考

- [VictoriaMetrics 写入协议文档](https://docs.victoriametrics.com/victoriametrics/single-server-victoriametrics/#how-to-import-time-series-data)
- [VictoriaMetrics 源码：app/vminsert/common/insert_ctx.go](https://github.com/VictoriaMetrics/VictoriaMetrics/blob/master/app/vminsert/common/insert_ctx.go)
- [VictoriaMetrics 源码：lib/storage/metric_name.go](https://github.com/VictoriaMetrics/VictoriaMetrics/blob/master/lib/storage/metric_name.go)

## 与主核 / AI 的关系

主核 `engine/db/` 的写入路径是「解析 SQL → 绑参 → 剥元组 → 走对应的模态 `db_*_insert` → 写 WAL → 改堆页」，每一段都有明确的失败语义与回滚点。VictoriaMetrics 的写入路径是「解析协议 → relabel → 编码标签 → 攒批 → 下推」，**没有回滚点**，一致性靠「不可变 part + 重试 + 去重」三者合成。

**具体对照**：`InsertCtx` ≈ 主核的元组插入上下文（`TupleTableSlot` 式的复用缓冲），都是「每批一次复用、避免逐行分配」；`metricNameBuf` 的三下标切片 ≈ 主核内存上下文里「禁止跨上下文写入」的保护，但主核有机制强制、VM 只靠写法约定；`maxMetricRowsPerBlock = 8000` ≈ 主核批量插入的批大小（如 `COPY` 的 `MAX_BUFFERED_TUPLES`），都是「一次锁/一次提交处理多少行」的实证常量；`VMInsertAPI` 的三方法 ≈ 主核 table AM 的 `tuple_insert`，都是「上层不关心下层怎么存」。**主核更强的一处**是失败原子性：主核 `COPY` 中途失败整批回滚，VM 的 `FlushBufs` 中途失败留下已提交前缀。

对 agent 工程直接的启示有五条。其一，**「把'丢弃'做成返回值而非异常」**：`TryPrepareLabels` 返回 bool，调用方据此跳过，比抛异常便宜也更清晰。其二，**「每请求一条共享缓冲」**：把逐条分配改成共享字节池，但必须配一个「超过阈值强制 flush」的兜底。其三，**「切出子切片时用三下标封顶容量」**：`raw[:n:n]` 能防止后续 append 污染邻居。其四，**「接入层只依赖窄接口」**：三个方法的接口让单机与集群共用解析代码。其五，**「把'已提交前缀不可回滚'写进文档」**：批提交的边界就是故障恢复的边界，必须让调用方知道重试语义。
