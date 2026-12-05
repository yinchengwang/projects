---
project: victoriametrics
feature: cluster-roles
title: vminsert vmselect vmstorage 的三段分工
page_type: feature
schema_version: 1
refs:
  - path: app/vmstorage/vmstorage.go
    symbols: [VMStorage, InitSearch, NextBlock, WriteRows]
  - path: lib/vmselectapi/server.go
    symbols: [Server, NewServer, processSearch, processRPC]
  - path: app/vmselect/netstorage/netstorage.go
    symbols: [ProcessSearchQuery, Results, packedTimeseries, tmpBlocksFile]
---
## 一句话职责

集群版把「接收写入」「存储与检索」「计算指标」拆成三个独立进程：`vminsert` 只解析协议并下发，`vmstorage` 只负责存储与返回数据块，`vmselect` 只负责解析 MetricsQL 并算结果。三者之间走两条自定义 RPC：写入方向是方法数很少的 `vminsertapi.API`（`WriteRows` / `WriteMetadata` / `IsReadOnly`），读取方向是 `vmselectapi` 的 `Server` + `BlockIterator` 流式接口。这一层负责划清职责边界；它不定义单机存储的内部结构，也不定义具体指标怎么算。

## 机制是什么

职责切分的关键在 `app/vmstorage/main.go` 的一组包级变量与赋值：

```
VMInsertAPI = vmStorage
VMSelectAPI = vmStorage
GetSearch = vmStorage.GetSearch
PutSearch = vmStorage.PutSearch
RequestHandler = vmStorage.requestHandler
```

`vmStorage` 的类型注释点明它「impelements `vmselectapi.API` and `vminsertapi.API`」——**同一个 `VMStorage` 对象同时实现两个方向的接口**，这是「单机版与集群版共用一份存储代码」的结构前提。单机版的 `app/victoria-metrics` 直接把 `vminsert`、`vmselect`、`vmstorage` 三个包编进一个进程，所以这些包级变量让「调用方」不需要知道「对面是同进程还是跨网络」。

`vminsertapi.API` 只有三个方法，定义在 `lib/vminsertapi/api.go`：`WriteRows(rows []storage.MetricRow) error`、`WriteMetadata(mrs []metricsmetadata.Row) error`、`IsReadOnly() bool`。RPC 名字用 `RPCCall{Name, VersionedName}` 表达：`MetricRowsRpcCall` 是 `{Name: "metric_rows", VersionedName: "writeRows_v1"}`，`MetricMetadataRpcCall` 是 `{Name: "metricmetadata_rows", VersionedName: "writeMetadata_v1"}`——**协议里带版本化名字**，允许两端版本不一致时协商。

读取方向的 `Server`（`lib/vmselectapi/server.go`）字段说明它承担了什么：`api API`、`limits Limits`、`disableResponseCompression bool`、`ln net.Listener`、`concurrencyLimitCh chan struct{}`、`connsMap ingestserver.ConnsMap`、`wg sync.WaitGroup`、`stopFlag atomic.Bool`，以及一长串按 RPC 名字分的 `*metrics.Counter`（`searchRequests`、`labelNamesRequests`、`seriesCountRequests`、`tsdbStatusRequests`、`tenantsRequests`、`metricBlocksRead` 等）。`Limits` 只有四个字段，但每个都带 `FlagName`：`MaxConcurrentRequests` + `MaxConcurrentRequestsFlagName`、`MaxQueueDuration` + `MaxQueueDurationFlagName`——把「超限时报哪个 flag 名字」也做成参数，是为了让错误信息能直接指向配置项。

**与 prometheus 的对照**：prometheus 是**单进程单机**架构，抓取、存储、查询在同一进程内通过函数调用连接，没有 RPC 边界；它要做水平扩展只能靠 `remote_write` 把数据推给远端存储（如 VictoriaMetrics 自己或 Thanos）。VictoriaMetrics 从设计之初就把「存储」与「计算」拆开，所以 `vmselect` 可以无状态水平扩容。

## 怎么实现的

写入链：`vminsert` 的 `InsertCtx.FlushBufs()` 调 `vmstorage.VMInsertAPI.WriteRows(ctx.mrs)`；到了 `vmstorage` 侧，`VMStorage.WriteRows(rows)` 先 `vms.wg.Add(1)`，检查 `vms.s.IsReadOnly()`，若只读返回 `errReadOnly`（错误文本直接提示「check `-storage.minFreeDiskSpaceBytes` command-line flag value」），然后 `vms.resetCacheIfNeeded(rows)`，最后 `vms.s.AddRows(rows, uint8(*precisionBits))`。**注意 `WriteRows` 从头到尾没有「写到哪个节点」的信息**——它只关心「这批行怎么进本地存储」，节点选择不在这个接口的语义里。这份快照（单机分支）里 `lib/` 与 `app/` 都找不到 `-storageNode` 的分片逻辑（只有 `apptest/` 的端到端测试在拼这个参数），说明分片路由不在这份代码的编译单元内；`vmstorage` 这一侧只负责收下自己那份并落盘。

读取链分两段。集群模式下 `vmselect` 的 `netstorage` 通过 `vmselectapi` 客户端把 `storage.SearchQuery` 发出去，`vmstorage` 侧的 `processSearch` 调 `api.InitSearch(ctx, qt, sq)` 拿到 `BlockIterator`，然后循环 `NextBlock(ctx, dst)` 把块流式写回：`VMStorage.initSearch` 里实际做的是 `bi.sr.Init(ctx, qt, vms.s, tfss, tr, maxMetrics)`，`blockIterator.NextBlock` 则 `bi.sr.NextMetricBlock(ctx)` 后 `MustReadBlock` 再 `bi.marshal` 序列化。

单机模式下这条路被短路成函数调用：`netstorage.ProcessSearchQuery` 直接用 `vmstorage.GetSearch(ctx, qt, sq)` 拿到 `*storage.Search`（注释明确「This method is not part of the `vmselectapi.API` and must only be used by vmsingle HTTP handlers」），再用 `getSearch()` 从 `ssPool` 复用对象。拿到 `Search` 后 `ProcessSearchQuery` 做的是「把块流整理成按序列聚合的结果」：`blocksRead`、`samples` 两个计数用于限流判定；`packedTimeseries` 是按 metricName 归并后的序列集合；`tbf := getTmpBlocksFile()` 是**数据块临时文件**，把大块先落临时文件再按需读，避免一次性把所有块读进内存；`metricNamesBuf` 与 `brssPool`/`brsPool` 三个池化切片用于压低分配。

`Server` 侧的并发控制也值得看：`NewServer` 建 `concurrencyLimitCh := make(chan struct{}, limits.MaxConcurrentRequests)`，并注册两个 gauge `vm_vmselect_concurrent_requests_capacity`（`cap()`）与 `vm_vmselect_concurrent_requests_current`（`len()`）；`processRPC` 负责按 RPC 名分派到 `processSearch` / `processLabelNames` / `processSeriesCount` / `processTSDBStatus` 等处理函数，每个处理函数都对应一个 `*metrics.Counter`。

## 关键取舍

**源码事实：** `app/vmstorage/main.go` 把 `VMInsertAPI`/`VMSelectAPI`/`GetSearch`/`PutSearch`/`RequestHandler` 五个包级变量指向同一个 `vmStorage`，而 `vmstorage.go` 的 `VMStorage` 注释写「impelements `vmselectapi.API` and `vminsertapi.API`」。`lib/vminsertapi/api.go` 的 `API` 只有 `WriteRows`/`WriteMetadata`/`IsReadOnly`，RPC 名带 `VersionedName`（`writeRows_v1`、`writeMetadata_v1`）。`lib/vmselectapi/server.go` 的 `Server` 持 `concurrencyLimitCh`、`connsMap`、`stopFlag` 与每 RPC 一个 counter；`Limits` 的每个字段都配 `FlagName`。`VMStorage.GetSearch` / `PutSearch` 的注释都声明「not part of the `vmselectapi.API` and must only be used by vmsingle HTTP handlers」。`netstorage.ProcessSearchQuery` 用 `tmpBlocksFile` 落临时块、用 `packedTimeseries` 归并序列。

**架构推论：** 其一，**「一个对象实现两个接口 + 五个包级变量」**是单机/集群双形态的最低成本实现：同一份 `vmselect` 代码不必写两条路径。其二，**写入接口只有三个方法**，说明写入侧的解耦点被刻意压到极小，换存储实现只需实现三个函数。其三，**`VersionedName` 让协议可演进**，两端滚动升级时能识别对端能力。其四，**`Limits` 携带 flag 名**，把「错误信息要可操作」当作接口设计的一部分。其五，**`tmpBlocksFile`**说明「块流可能远大于内存」，`vmselect` 被迫在磁盘上做中转，这是「存储与计算分离」的隐含代价。

**而有一处主核明显更强：** 主核 `engine/db/` 是一个完整的单体内核，**跨组件的一致性由事务保证**：catalog 变更、WAL、MVCC 快照在同一个进程内协同，不存在「两个进程之间协议版本不一致」这类问题。VictoriaMetrics 的三段分工带来的是「协议演进、版本协商、连接管理、限流背压全都要自己实现」——`connsMap`、`stopFlag`、`concurrencyLimitCh`、`VersionedName` 四样东西在主核里都不需要。主核在「组件间语义一致性」这一点上结构性更强。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `app/vmstorage/vmstorage.go` | `VMStorage` | 同时实现写入与读取两个 API |
| `app/vmstorage/vmstorage.go` | `WriteRows` | 写入入口（只读检查 + 缓存重置） |
| `app/vmstorage/vmstorage.go` | `InitSearch` | 建 `BlockIterator` 供 RPC 流式返回 |
| `app/vmstorage/vmstorage.go` | `NextBlock` | 逐块序列化返回 |
| `lib/vmselectapi/server.go` | `Server` / `NewServer` | 读方向 RPC 服务端与并发闸门 |
| `lib/vmselectapi/server.go` | `processRPC` / `processSearch` | RPC 分派与检索处理 |
| `app/vmselect/netstorage/netstorage.go` | `ProcessSearchQuery` | 把块流整理成结果序列 |
| `app/vmselect/netstorage/netstorage.go` | `Results` / `packedTimeseries` / `tmpBlocksFile` | 结果容器、序列归并、临时块文件 |

## 参考

- [VictoriaMetrics 集群版架构](https://docs.victoriametrics.com/victoriametrics/cluster-victoriametrics/)
- [VictoriaMetrics 源码：lib/vmselectapi/server.go](https://github.com/VictoriaMetrics/VictoriaMetrics/blob/master/lib/vmselectapi/server.go)
- [VictoriaMetrics 源码：app/vmstorage/vmstorage.go](https://github.com/VictoriaMetrics/VictoriaMetrics/blob/master/app/vmstorage/vmstorage.go)

## 与主核 / AI 的关系

主核 `engine/db/` 是**单体内核**：SQL 解析、执行、存储、WAL 全在一个进程内，组件边界是函数调用与 latch，不是网络协议。VictoriaMetrics 的组件边界是网络协议，于是它必须自己解决「连接管理、版本协商、背压、只读模式、graceful shutdown」这五件事——`connsMap` 管连接、`VersionedName` 管版本、`concurrencyLimitCh` 管背压、`errReadOnly` 管只读、`wg.WaitAndBlock()` 管优雅退出。

**具体对照**：`vminsertapi.API` 的三方法 ≈ 主核 table AM 的 `tuple_insert` 接口——都是「上层不关心下层怎么存」的窄契约；`Limits` 带 `FlagName` ≈ 主核 `pg_settings` 里每个 GUC 都有 `short_desc`，都是「错误信息要能指回配置项」；`concurrencyLimitCh` ≈ 主核的 `max_connections` + 连接队列，都是「超限就排队，排队超时再报错」；`tmpBlocksFile` ≈ 主核 `work_mem` 不足时的临时文件落盘（`pg_stat_temp_files` 式机制），都是「内存装不下就借磁盘」。**主核更强的一处**是跨组件一致性：主核一个事务能同时改 catalog 和数据页，VictoriaMetrics 的 `vminsert` 与 `vmstorage` 之间没有事务，写入失败只能由调用方重试。

对 agent 工程直接的启示有五条。其一，**「用窄接口承载方向性职责」**：写入三个方法、读取一个流式迭代器，比一个万能 RPC 面更好演进。其二，**「让同一实现同时满足两个接口」**：单机与分布式共用代码，避免两套逻辑漂移。其三，**「协议名带版本」**：`writeRows_v1` 这种命名让滚动升级可控。其四，**「限流器要能报出配置项名」**：`Limits.MaxQueueDurationFlagName` 让报错直接可操作。其五，**「流式结果要能落盘中转」**：agent 处理超长工具输出时也该有「先落临时文件再按需读」的路径。
