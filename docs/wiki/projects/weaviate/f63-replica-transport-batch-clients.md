---
project: weaviate
feature: replica-transport-batch-clients
title: 副本客户端传输：Client/WClient/RClient 双协议与批量请求
page_type: feature
schema_version: 2
refs:
  - path: usecases/replica/transport.go
    symbols: [Client, WClient, RClient, SimpleResponse, DeleteBatchResponse, DigestObjectsInRangeReq, CompareHashTreeRootsReq, CompareHashTreeRootsMultiReq, CompareDigests, OverwriteObjects, DigestObjects, FinderClient]
  - path: adapters/clients/replication.go
    symbols: [replicationClient, OverwriteObjects, CompareDigests, PutObject, PutObjects, DigestObjectsInRange]
  - path: adapters/clients/replication_grpc.go
    symbols: [grpcReplicationClient, OverwriteObjects, PutObject, PutObjects, CompareDigests]
  - path: adapters/clients/replication_mixed.go
    symbols: [switchReplicationClient, PutObject, PutObjects, OverwriteObjects, CompareDigests]
  - path: adapters/clients/remote_index.go
    symbols: [RemoteIndex, NewRemoteIndex, PutObject, BatchPutObjects, MultiGetObjects, MergeObject, GetShardQueueSize]
  - path: adapters/handlers/rest/clusterapi/grpc/replication_service.go
    symbols: [ReplicationService, PutObject, PutObjects, DeleteObjects, CompareDigests, OverwriteObjects, GetAsyncCheckpointStatus]
  - path: adapters/handlers/rest/clusterapi/grpc/server.go
    symbols: [asyncReplicationMethods]
  - path: adapters/handlers/rest/clusterapi/indices_replicas.go
    symbols: [replicatedIndices, deleteObjects, putOverwriteObjects, postCompareDigests, maxDecompressedReplicaBody]
  - path: entities/models/replication_config.go
    symbols: [ReplicationConfig]
---

# 副本客户端传输：Client/WClient/RClient 双协议与批量请求

## 先讲个场景

三副本集群里，节点 A 要把一条刚写入的对象送到 B，下一条要删除对象 X，再下一条批量读对不上版本要发修补。发送方在 `usecases/replica` 里按副本语义准备载荷，却不关心线上是 HTTP 还是 gRPC、载荷是 JSON、v1/v2 二进制还是原始字节。它面对的只有 `WClient` 的 `PutObject`、`DeleteObject`、`PutObjects`，以及 `RClient` 的 `CompareDigests`、`OverwriteObjects`、`HashTreeLevel` 等接口。两个节点之间究竟是 zstd 压缩后一次 HTTP PUT，还是一条一元 gRPC 调用，由装配时注入的具体客户端决定。

本页要澄清一个容易走偏的说法：仓库里并不存在名为 `ReplicaTransport` 或 `BatchTransport` 的类型，也不存在"先比版本清单、再只把差异对象**分块流式**余量推给对端"的那条传输路径。真正的传输层是**强类型的客户端/服务端契约**，每批对象编码后落在**一次请求体**里；差异筛选发生在调用这些批量 RPC 之前（哈希树根预过滤、`CompareDigests`），而不是在传输层边传边比。

<figure class="wiki-viz" data-viz="weaviate-replica-transport-client-trip" data-kind="sequence-diagram" data-title="一次副本 OverwriteObjects 的客户端到服务端事务路径"></figure>

## 一句话职责

`usecases/replica/transport.go` 定义副本之间读写的抽象：`WClient` 负责写，`RClient` 负责读与摘要，`Client` 两者合一。具体实现分布在 `adapters/clients`（REST 的 `replicationClient`、gRPC 的 `grpcReplicationClient`、按条件切换的 `switchReplicationClient`、以及非副本路径的 `RemoteIndex`），服务端入口在 `clusterapi/grpc` 的 `ReplicationService` 与 `clusterapi` 的 `replicatedIndices`。

## 机制是什么

### 读写分离的接口契约

`WClient` 只有七个写操作：`PutObject`、`DeleteObject`、`PutObjects`、`MergeObject`、`DeleteObjects`、`AddReferences`，外加事务性的 `Commit` 与 `Abort`。每个方法都带 `host, index, shard, requestID` 与 `schemaVersion`，返回 `SimpleResponse` 或 `error`。`requestID` 让同一副本事务的多次往返在服务端可以归类，`schemaVersion` 让接收方等到本地已应用对应版本后才处理这个分片。`RClient` 的读侧更偏诊断与对齐：`FetchObject`、`FetchObjects`、`CompareDigests`、`DigestObjects`、`DigestObjectsInRange`、`HashTreeLevel`、`CountObjects` 和三个 Async-checkpoint RPC。

### 批量不是"多次单条"，而是单次请求体承载列表

`PutObjects` 接收 `[]*storobj.Object`，`DeleteObjects` 接收 `[]strfmt.UUID` 与一个 `deletionTime`，`OverwriteObjects` 接收 `[]*objects.VObject` 与逐条 `RepairResponse` 回执。REST 侧 `replicationClient.PutObjects` 用 `ObjectList.Marshal(objects, clusterapi.MethodPut)` 把整批编成 body，再 `do(...)` 一次发完；`OverwriteObjects` 用 `VersionedObjectList.MarshalV2`/`MarshalRaw` 后交给 `zstdEncoder.EncodeAll` 压缩，发一个 `PUT` 到 `_overwrite`。返回都是切片级的 `SimpleResponse` 或 `[]types.RepairResponse`，失败可以逐对象体现在 `.Errors` 或 `.Err` 里，而不是整批 RPC 出错。

### 清单比较发生在 RPC 之前，不在传输层

`CompareHashTreeRootsReq`/`CompareHashTreeRootsMultiReq` 是根预过滤载荷，`CompareDigests` 把源端一小段摘要列表发给目标端，目标端只回目标缺失或更旧的条目。`DigestObjects` 的注释写明，它是复制器用来降低线上字节数的轻量表示。到写入阶段，准备好的 `objectsToPropagate` 已经被切成 `propagationBatchSize` 大小的批（`buildPropagationBatch`），每条批一次 `OverwriteObjects`。流控靠批大小、并发数与超时，不靠 chunked streaming。

### gRPC 与 REST 并存，按节点能力切换

`grpcReplicationClient.OverwriteObjects` 把同一批 `VObject` 序列化成 `VobjectsData`，以 `gRPC does not compress the body itself; zstd the raw payload` 的注释用 `CompressOverwriteRaw` 压缩，再发一条一元 `OverwriteObjects`，这与 REST 路径语义相同。`asyncReplicationMethods` 白名单标明异步复制用到的都是**非流式**一元 RPC。`switchReplicationClient` 在运行时按是否支持 gRPC 选择实现，让混合版本集群共存。

### 通用副本之外：RemoteIndex 才是"分片间搬运"的 REST 客户

不以副本一致性为目标的分片搬运、修复与探测走 `RemoteIndex`：`BatchPutObjects` 把批量写入打到远端，`MultiGetObjects` 批量取回，`GetShardQueueSize` 读对方分片的队列长度，`DeleteObjectBatch` 在远端做批量删除。它与 `replicationClient` 是两条客户端：前者用于复制/搬分片与检查状态，后者服务于同步复制的 `WClient`/`RClient` 契约。

<figure class="wiki-viz" data-viz="weaviate-replica-transport-batch-envelope" data-kind="collection-state" data-title="一批对象如何聚成一次请求体"></figure>

## 数据结构长什么样

### 接口层的数据形状

`Client` 是 `RClient` 与 `WClient` 的组合接口，不新增方法。`WClient` 每个方法以 `host, index, shard` 定位目标分片，以 `requestID string` 关联同一副本事务，以 `schemaVersion uint64` 做版本门控；写方法里只有 `PutObjects`、`DeleteObjects`、`AddReferences`、`PutObjects` 的覆盖版接收切片，其余是单对象。`RClient` 的 `CompareDigests(host, index, shard, digests []types.RepairDigest)` 接收源端摘要切片并返回需要处理的子集；`HashTreeLevel(..., level int, discriminant *hashtree.Bitset)` 按层取摘要用于树下降；`DigestObjectsInRange` 用 `initialUUID`/`finalUUID`/`limit` 限定区间。

### 响应与错误容器

`SimpleResponse` 只有 `Errors []replicaerrors.Error` 一个字段，`FirstError()` 返回第一条非空错误，便于调用方把"部分失败"定位到具体对象。`DeleteBatchResponse` 是 `Batch []UUID2Error`，每项带 `UUID` 与 `error`。`RepairResponse`（来自 `cluster/router/types`）带 `ID`、`UpdateTime`、`Deleted`、`Err`，`OverwriteObjects` 返回的切片为每个送出的对象各配一条回执。`DigestObjectsInRangeResp` 是 `Digests []types.RepairResponse`。

### 批量与流式相关的请求载荷

`CompareHashTreeRootsReq` 用 `Roots map[string][2]uint64` 避免指针接收者 JSON 序列化问题，`CompareHashTreeRootsMultiReq` 是多 class 的 `Classes map[string]map[string][2]uint64`。`CompareHashTreeRootsMultiClassResp` 在 `Error` 非空时表示接收方无法比较该类，发送方需要退回整树下降。`DigestObjectsInRangeReq` 用 `Limit int` 控制返回条数上限。`VObject` 在异步复制里可用 `RawBytes` 携带原始存储字节，REST 与 gRPC 都会走 `isRawVObjectBatch` 判定后选择 raw 编码。

### 实现层的类型

REST 实现是 `replicationClient`，字段包含 `client`、`zstdEncoder`、`timeoutUnit` 等；gRPC 实现是 `grpcReplicationClient` 与 `getClient(host)` 连接池；`switchReplicationClient` 持有两个 `Client` 并在调用时选路；`RemoteIndex` 持有 `httpClient`，提供非副本语义的 `BatchPutObjects`、`MultiGetObjects`、`GetShardQueueSize`、`DeleteObjectBatch`。服务端 `ReplicationService` 实现 `usecases/replica/types` 的 `Replicator` 接口，把每个 gRPC 请求解成领域对象后调用 `Index`/`DB`。

### 数据在界面之间的流向

从数据结构看，同一条对象消息在链路上被反复换装。业务层先持有 `storobj.Object` 或 `objects.VObject`；`VObject` 在同步读修复路径上带属性、向量与命名向量，在异步复制路径上则可只带 `RawBytes` 与 `StaleUpdateTime`，体积小且无需重新序列化字段。客户端把它编成 `VObject` 列表后交给 `MarshalRaw`/`MarshalV2`，得到的是一整块字节；压缩后成为 HTTP 请求体或 gRPC 的 `VobjectsData`。服务端收到后反向解回 `[]*objects.VObject`，再按条目逐一校验版本、落盘并产出 `[]RepairResponse`；回执回到源端后，`resolveObjectConflict` 依据 `Deleted` 与 `UpdateTime` 更新本地对象。整条链路里没有哪个结构会携带全量索引或全量分片内容，载荷始终只含调用方点名的那批对象。

### 各层字段的约束

接口层要求每次调用都带上 `host, index, shard` 这三段定位以及 `schemaVersion`；写路径还要 `requestID`，因为同一副本事务可能拆成多次内部调用，服务端要靠它把同一请求的步骤归到一起。`VObject` 上的 `StaleUpdateTime` 是目标端旧版本的时间戳，源端把它随对象一起送来，目标端据此判断自己是否在读与写之间被别人改过；不相等就返回冲突而不覆盖。返回侧的 `RepairResponse` 同样以对象 `ID` 为核心，`UpdateTime` 表示处置后的版本时间，`Deleted` 标明结果是墓碑还是实体，`Err` 只在失败时非空。`SimpleResponse.Errors` 是数组，意味着一次 `PutObjects` 可以部分成功，调用方需要逐条检查而不是只看有无错误返回。`CompareDigests` 的入参与出参都是 `[]types.RepairDigest`，但返回的子集在目标端判定：目标缺失或已墓碑时 `UpdateTime` 为 0，源端更新时带较大时间，源端可据此区分"补发"与"覆盖"。这些字段共同构成无状态的线协议。

<figure class="wiki-viz" data-viz="weaviate-replica-transport-encoding-branch" data-kind="flow-chart" data-title="OverwriteObjects 的编码与压缩分叉"></figure>

## 怎么实现的

### 契约集中在一处，实现按传输方式分家

所有副本调用都签名在 `usecases/replica/transport.go`，实现层不决定语义只决定线格式。`RClient.CompareDigests` 的注释说明了它和 `OverwriteObjects` 的分工：源端送出自己的摘要，目标端只返回缺失或源端更新的条目，随后源端提出 `Overwrite` 并按 `DeletionStrategy` 处理删除冲突。这条"先比摘要、再发覆写"的流程是**调用顺序**而非某个传输对象的方法。`FinderClient` 嵌在 `transport.go` 里，是对 `RClient` 的一层包装：它给每次读请求附上 `schemaVersion`（通过 `fc.schemaVersion()` 取得），让远端分片等本地已应用该 class 版本再返回，从而把"版本门控"从各个实现里提出来统一做。它不改变传输格式，只决定调用时机和附带参数。

### REST：zstd 压缩后的单请求体

`replicationClient.OverwriteObjects` 先判定批量是否全是 raw 形式：是则 `VersionedObjectList.MarshalRaw`，否则 `MarshalV2`，然后 `zstdEncoder.EncodeAll(body, ...)` 压缩，用 `newHttpReplicaRequest` 发 `PUT` 到 `_overwrite`，并设 `X-Request-Compression: zstd` 与 `X-Request-Encoding`。它**没有逐 RPC 重试**，注释说明由异步复制调度器在下一轮重试整个周期。`PutObjects` 则经 `ObjectList.Marshal` 编成正文后 `do(...)`，带 `MAX_RETRIES` 退避重试。`DigestObjectsInRange` 的注释提到 REST 会把对象列表 base64 编码进查询串，因此范围摘要接口被引入以避免 URL 长度问题。服务端 `putOverwriteObjects` 用 `readRequestBodyWithOptionalCompression` 解压，并用 `http.MaxBytesReader` 把解压后的正文上限钉在 `maxDecompressedReplicaBody`（2 GiB），与 gRPC 侧上限对齐，防止压缩炸弹撑爆接收方内存；再按 `X-Request-Encoding` 头在 `UnmarshalRaw`/`UnmarshalV2`/`Unmarshal` 之间三选一，把结果交给 `replicator.OverwriteObjects`，最后用 JSON 序列化 `[]RepairResponse` 作为响应体。

### 摘要比较的线上格式

`CompareDigests` 在 REST 与 gRPC 上共用一种紧凑二进制格式：每条记录固定 `CompareDigestsRecordLength`（25 字节），由 `RepairDigestsToBinary` 编码，接收方用 `RepairDigestsFromBinary` 解码。目标端 `postCompareDigests` 的正文上限是 `CompareDigestsMaxBodyBytes`（4 MiB），而 `maxDiffBatchSize`（10000）乘以 25 字节仍留有余额，测试里专门守卫这点。返回的"需要处理的子集"里，`UpdateTime` 为 0 表示目标缺失或已墓碑，另有条目表示源端严格更新；源端据此把对象放进 `objectsToPropagate`，再进入批量 `OverwriteObjects`。

### gRPC：非流式一元 RPC 与显式压缩

`grpcReplicationClient.OverwriteObjects` 以 `protocol.OverwriteObjectsRequest{Index, Shard, VobjectsData, Encoding}` 调用 `client.OverwriteObjects`；raw 编码时自己做 zstd，因为 gRPC 自身不压缩正文；普通批量走 JSON。`PutObjects`、`CompareDigests` 等同样是单请求单响应。`server.go` 的 `asyncReplicationMethods` 把这些方法登记为非流式，只放行白名单中的一元调用，因此异步复制路径上没有"客户端流/服务端流"。gRPC 侧 `OverwriteObjects` 给请求套了一个 `COMMIT_TIMEOUT_VALUE` 秒的超时，并在错误返回时经 `asyncNotReadyGRPCError` 翻译成对端可重试的 sentinel。

### 切换与错误语义

`switchReplicationClient` 根据 `useGRPC()` 返回值选择实现，它有两个字段 `grpcClient` 与 `restClient`，每个方法都按 `if s.useGRPC()` 二选一，调用方不感知。它的 `CompareHashTreeRootsMulti` 只在 gRPC 分支缓存会话对象，REST 分支保持不复用（注释：REST 正在为异步复制退役）。gRPC 错误经 `asyncNotReadyGRPCError` 映射：`FailedPrecondition` 的 maintenance 文本转成 `ErrReplicaMaintenance`，其余转 `ErrAsyncReplicationNotActive`；`Unavailable` 只在对端明确回 `NodeNotReadyMsg`/`LocalIndexNotReadyMsg` 时转 `ErrReplicaBooting`，否则保持原错误，避免把真实传输故障伪装成"稍后重试"。REST 侧由 `asyncNotReadyError` 做对应切换：412 转 `ErrAsyncReplicationNotActive`，418 转 `ErrReplicaMaintenance`，503 转 `ErrReplicaBooting`，其余保持 HTTP 错误文本。

### 批量流的子集筛选与背压点

异步复制在调用 `OverwriteObjects` 前，把 `objectsToPropagate` 按 `propagationBatchSize` 切成多批，`propagationConcurrency` 个 worker 并发，`propagationTimeout` 限总时长；超出的对象留到下一轮 `hashBeat`。`collectObjectsToPropagate` 以 `propagationLimit` 为上限收集，`objectsToPropagateWithinRange` 每批只发出 `diffBatchSize` 个摘要，因此哈希树差异再大也不会在一次请求里膨胀成海量条目。这正是"批量传输"的来源：网络里传的是已经筛好的差异子集，而且每批一次请求。

### 服务端对等入口

REST 在 `replicatedIndices` 上以处理器收对象写入、删除、`putOverwriteObjects`、`postCompareDigests`、`postCompareHashTreeRootsMulti` 等；gRPC 在 `ReplicationService` 上以一元方法收同名调用，再调用用例层 `Replicator`。协议差异被这两端吞掉，`Index` 与 `Shard` 看到的是相同的一组领域方法。服务端在 `indicesHandler` 里先检查维护模式与 `nodeReady`，维护中若未放行异步复制就回 418，未就绪回 503，这呼应了客户端侧的 sentinel 映射。

### 为什么没有"流式大对象"路径

回看接口：`RClient` 与 `WClient` 没有任何返回流或接收 `io.Reader` 的方法，gRPC 服务端 `asyncReplicationMethods` 也只登记一元方法。一批对象在客户端先完整编入内存（`MarshalRaw` 后的 `bodyCompressed`），再整体发送；大对象的内存占用由每轮的 `propagationLimit`、`propagationBatchSize` 与 `diffBatchSize` 约束，而非传输层的分块流控。若未来要对超大对象做流式，需要在 `transport.go` 新增流式方法，并在两端处理器里实现。

## 一次操作里数据怎么变

异步复制的一轮 `hashBeat` 里，节点 A 的 shard 拿 `localObjectsToPropagate` 与 `remoteStaleUpdateTimeByUUID`：先按 `remoteStaleUpdateTimeByUUID` 里的旧时间给每对象填 `StaleUpdateTime`，再 `MultiObjectRawByID` 读本地原始字节组成 `VObject{RawBytes}` 列表，切成每批不超过 `propagationBatchSize` 的切片。每个 worker 取一批调用 `replicationClient.OverwriteObjects`：这批 `VObject` 序列化（raw 时 `MarshalRaw`）、zstd 压缩、HTTP PUT 到 B 的 `_overwrite`。B 侧 `putOverwriteObjects` 解压、按 `X-Request-Encoding` 解析，再交给 `OverwriteObjects` 逐条做时间戳校验和落盘，返回 `[]RepairResponse`，其中失败对象带 `Err`；A 拿到回执后 `resolveObjectConflict` 按删除策略决定本地删除或标记未解决。从头到尾数据只在请求体里成批流动，既没有一个"版本清单流"对象，也没有边传边过滤的分块。若某一批 RPC 整体失败，`propagateObjects` 记录错误并返回，未成功的对象留到下一轮重新经过哈希树比较。

再看同步复制里一条 `PutObjects` 的批量：`Replicator.PutObjects` 把同一分片的多个对象组成一次请求，`replicationClient.PutObjects` 用 `ObjectList.Marshal(objects, clusterapi.MethodPut)` 得到整块正文，走 `newHttpReplicaRequest` 发 `POST`，并带 `requestID` 与 `schemaVersion`。服务端 `replicatedIndices.postObjectBatch` 解析后经 `replicator.PutObjects` 交到 `Index`，返回 `SimpleResponse`，其中 `Errors` 列表为每个失败对象各留一条。客户端若拿到的 `FirstError()` 非空，就知道整批中哪些对象没写成，可以只重试这些对象而不是全部。整次调用只用一个请求体承载这批对象，也没有逐对象的往返。

最后看一轮异步复制的完整变化：T0 时对象 X 在 A 更新为新版本，T1 一轮 `hashBeat` 发现差异，把它加入 `localObjectsToPropagate`；T2 时 `buildPropagationBatch` 读取原始字节并填上目标旧时间；T3 时压缩后的请求体到达 B，`putOverwriteObjects` 解出 `VObject`；T4 时 B 校验旧时间并写入，返回 `RepairResponse{ID, UpdateTime, Deleted:false}`；T5 时 A 收到回执交给 `resolveObjectConflict`，因非删除直接放行；T6 时下一轮 `frequencyWhilePropagating` 的快周期再次比较，若已一致就回到长间隔 `frequency`。整个过程中网络只见到两次独立的一元 RPC：一次比较摘要、一次覆写批量，没有谁在一条连接里持续推送。

换成删除路径则多变一次：若 A 本地删除了对象 Y，`hashBeat` 把它当作文本或墓碑送进同一批，B 的 `Overwrite` 若发现本地仍有更新版本会返回 `Deleted:true`，于是 A 的 `resolveObjectConflict` 按策略决定是否反删本地；`DeleteOnConflict` 下直接以回执时间调用 `DeleteObject`，`TimeBasedResolution` 只在回执时间更新时带 `skipIfLocalNewer` 删除，`NoAutomatedResolution` 则记 `objectsNotResolved` 并留待人工判断。数据在这里并没有新增一份副本，只是每个参与节点最终对删除标记与更新时间达成一致。

<figure class="wiki-viz" data-viz="weaviate-replica-transport-cutoff-branch" data-kind="flow-chart" data-title="Overwrite 回执后删除冲突的三路走向"></figure>

## 关键取舍

- **接口契约集中、实现按协议分家**：新增一致性需求只改 `transport.go`，但每个实现（REST/gRPC/切换）都要补齐；换协议不改用例层。
- **批量走单请求体**：编码压缩成本与对端解析峰值随批次线性增长，换来更少的往返；线下筛选交给 `CompareDigests` 与 `diffBatchSize`，并有 2 GiB 解压上限兜底。
- **单一请求无流式背压**：内存里先组好整批再发，内存上限由 `propagationLimit`/`propagationBatchSize` 控制，而不是靠 HTTP 流控。
- **错误的可解释性**：`asyncNotReadyGRPCError` 只在明确文本时把 `Unavailable` 降级成可重试，宁可暴露真实故障，也不静默吞掉；REST 侧用状态码表一一对应。

## 边界与常见误解

- **并不存在 `ReplicaTransport` 或 `BatchTransport` 类型**，源码里所有相关符号是 `Client`/`WClient`/`RClient` 接口与它们的具体实现；按这些名字检索源码不会命中。调用方直接依赖接口，协议实现由装配决定，切换器在运行时按配置选择 gRPC 或 REST。
- **不存在"先比版本清单再流式只传差异"的传输层**。筛选差异的是 `CompareHashTreeRoots`/`CompareDigests` 等 RPC 与哈希树下降，发生在写入之前；`OverwriteObjects` 本身不比较版本，只做带 `StaleUpdateTime` 的条件覆写。
- **大对象不走分块流**。REST 与 gRPC 都是把一批对象一次性编码进一个请求体；源端内存占用由每轮收集上限与批大小决定，没有单独的流式大对象路径。`RemoteIndex` 也只是一个 HTTP 客户端，它的"批量"同样是一次请求承载一组对象。
- **`RemoteIndex` 不是同步复制的传输实现**。它提供分片搬运与状态查询（`BatchPutObjects`、`GetShardQueueSize` 等），与 `replicationClient`/`grpcReplicationClient` 是并行存在的两个客户端，混用会把搬分片语义误当成一致性复制。同理，`GetShardQueueSize` 查的是对端分片异步索引队列长度，不是副本复制队列的深度。
- **REST 压缩是客户端做的，不是服务端协商的**。请求头 `X-Request-Compression: zstd` 由客户端明确设置，服务端按同一头解压；没有自动内容协商，也不代表传输层支持流式分块。

## 源码落点

- `usecases/replica/transport.go`：`Client`、`WClient`、`RClient`、`SimpleResponse`、`DeleteBatchResponse` 与各种摘要/哈希树请求载荷。
- `adapters/clients/replication.go`：`replicationClient` 的 REST 实现，`OverwriteObjects` 的 zstd 单请求体。
- `adapters/clients/replication_grpc.go`：`grpcReplicationClient` 的一元 gRPC 实现与错误映射。
- `adapters/clients/replication_mixed.go`：`switchReplicationClient` 的协议切换。
- `adapters/clients/remote_index.go`：`RemoteIndex` 的批量写入、批量读取与队列长度查询。
- `adapters/handlers/rest/clusterapi/grpc/replication_service.go`：gRPC 服务端入口。

## 参考

- Weaviate 源码 [usecases/replica/transport.go](https://github.com/weaviate/weaviate/blob/main/usecases/replica/transport.go)
- Weaviate 源码 [adapters/clients/replication.go](https://github.com/weaviate/weaviate/blob/main/adapters/clients/replication.go)
- Weaviate 源码 [adapters/clients/replication_grpc.go](https://github.com/weaviate/weaviate/blob/main/adapters/clients/replication_grpc.go)
- Weaviate 源码 [adapters/clients/remote_index.go](https://github.com/weaviate/weaviate/blob/main/adapters/clients/remote_index.go)

## 与主核 / AI 的关系

对主核实现多副本或向量旁路复制时，最省事的是先定一组传输无关的读写接口，再分别实现本地 loopback、HTTP 与 RPC 三种传输，而不是造一个万能 Transport 对象。批量差异同步的关键不在传输层，而在调用之前把差异筛到子集；把"筛差异"和"传批次"拆成两段，便于给两边分别设上限与超时。若未来要引入真正的分块流，传输契约需要显式扩展到流式方法并定义背压，不能默认现有批量接口已经是流式的。
