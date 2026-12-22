---
project: milvus
feature: rootcoord-broker-proxy
title: Broker 协调者中介：跨组件的 RPC 代理
page_type: feature
schema_version: 2
refs:
  - path: internal/rootcoord/broker.go
    symbols: [watchInfo, Broker, ServerBroker, newServerBroker, ReleaseCollection, ReleasePartitions, GetQuerySegmentInfo, WatchChannels, UnwatchChannels, GetSegmentStates, DropCollectionIndex, GetSegmentIndexState, ShowResourceGroups, GcConfirm, toKeyDataPairs, toMap]
  - path: internal/rootcoord/root_coord.go
    symbols: [Core, initInternal, validateResourceGroups, SetMixCoord, setProxyClients]
  - path: internal/rootcoord/ddl_callbacks_drop_collection.go
    symbols: [newCollectionTombstone, collectionTombstone, ConfirmCanBeRemoved, Remove, dropCollectionV1AckCallback]
  - path: internal/rootcoord/ddl_callbacks_drop_partition.go
    symbols: [newPartitionTombstone]
  - path: internal/rootcoord/tombstone/scheduler.go
    symbols: [NewTombstoneSweeper, tombstoneSweeperImpl, AddTombstone, triggerGCTombstone, tombstoneEntry]
  - path: internal/rootcoord/tombstone/tombstone.go
    symbols: [TombstoneSweeper, Tombstone]
  - path: internal/coordinator/mix_coord.go
    symbols: [mixCoordImpl, ReleaseCollection, ReleasePartitions, GetLoadSegmentInfo, GetSegmentStates, WatchChannels, GcConfirm, DropIndex, GetSegmentIndexState, ListResourceGroups]
  - path: internal/types/types.go
    symbols: [MixCoord, MixCoordComponent]
---

# Broker 协调者中介：跨组件的 RPC 代理

## 先讲个场景

某个 Milvus 实例里，RootCoord 想把一条集合删掉。删掉并不只是把名字从元数据里划掉：查询节点上还加载着这个集合的内存段、数据节点上还挂着未压缩的段、索引服务里还留着索引任务、查询协调的回调里还留着加载配置。在多机部署里，这些角色分属不同进程，散布在不同机器上；在单机 `mixcoord` 进程里，它们又只是同一个进程里的几个成员变量。但不管哪种部署，RootCoord 里负责发这些「请放掉某个集合」请求的代码只有一份，它调用的对象叫 `broker`。

这页讲的就是这层中介：`Broker` 接口长什么样、`ServerBroker` 怎样把每个方法翻成一条 protobuf 请求交给 `mixCoord`、谁在调用它、回调出错时错误怎样回到 RootCoord 的调度器里。读完之后你会明白一件看起来朴素其实很关键的事：在 Milvus 当前代码里，协调者是「一条通道上的复用器」，而不是「一个自己攒数据再计算的中间人」。

<figure class="wiki-viz" data-viz="milvus-rcb-sequence" data-kind="sequence-diagram" data-title="请求经 Broker 到目标组件的往返"></figure>

## 一句话职责

`Broker` 是 RootCoord 访问其他协调组件（QueryCoord、DataCoord 乃至 Proxy）的唯一出口：它声明十几个集合生命周期相关的方法，`ServerBroker` 把它们翻译成对 `mixCoord` 的 gRPC 风格调用，并统一把传输错误和 `commonpb.Status` 里的错误码折算成 Go `error`，于是 RootCoord 的业务调用方只需要处理一种错误形式。

## 机制是什么

### 接口只声明，不实现

`internal/rootcoord/broker.go` 里先是 `watchInfo` 结构体，再是 9 个方法的 `Broker` 接口：`ReleaseCollection`、`ReleasePartitions`、`GetQuerySegmentInfo`、`WatchChannels`、`UnwatchChannels`、`GetSegmentStates`、`GcConfirm`、`DropCollectionIndex`、`ShowResourceGroups`。接口本身没有一行逻辑，它只规定「RootCoord 需要对别人做哪些事」。实现体是 `ServerBroker`，它只有一个字段 `s *Core`，由 `newServerBroker(s)` 构造——这意味着代理并不持有自己的连接，它借用宿主 Core 手里的 `mixCoord` 客户端。

### 每个方法都是「拼请求 → 发出 → 判错误码」

代理方法的结构机械得惊人：构造一个请求消息（带 `commonpbutil.NewMsgBase` 的 `MsgType`，有时还带 `SourceID`），调用 `b.s.mixCoord.<同名或近名方法>`，先看 `err`，再看响应里的 `ErrorCode` 或 `Status`。例如 `ReleaseCollection` 把 `CollectionID` 与 `NodeID` 塞进 `querypb.ReleaseCollectionRequest`，`resp.GetErrorCode() != commonpb.ErrorCode_Success` 时返回 `merr.Error(resp)`，成功则打印「done to release collection」后返回 nil。`GetSegmentIndexState` 从 `resp.GetStates()` 里只取状态数组；`ShowResourceGroups` 只取 `resp.GetResourceGroups()`；`GcConfirm` 什么都不返回，只把 `GcFinished` 折成 bool。

### 错误有两条返回通道，Broker 统一成一条

gRPC 调用有两种失败：传输层的 `err`（网络断、超时、对端没起）和应用层的 `Status/ErrorCode`（对端回了但说失败）。调用方处理两条通道会非常啰嗦。Broker 把两者都转成 Go 的 `error`：前者原样返回，后者用 `merr.Error(resp)` 把 protobuf 状态还原成 `merr` 错误（保留错误码和消息）。唯一的例外是 `GcConfirm`：它返回 bool，任何失败都只记一条 Warn 日志然后返回 false。

### 真正的连线在宿主核心里完成

`Core` 结构体同时持有 `broker Broker` 与 `mixCoord types.MixCoord`。`initInternal` 先建好替身，再 `c.broker = newServerBroker(c)`；`SetMixCoord(s)` 则在服务启动阶段把客户端塞进 `c.mixCoord`。因为 `ServerBroker` 持有的是 `*Core` 指针，`SetMixCoord` 之后再调用任何代理方法都能看到新的客户端。这种「晚绑定」让 RootCoord 可以在没有协调服务时先完成装配，直到运行期才真正发请求。

<figure class="wiki-viz" data-viz="milvus-rcb-graph" data-kind="graph-relate" data-title="Broker 与数据组件的连线图"></figure>

## 数据结构长什么样

### Core 里的两个字段

`Core` 与 Broker 相关的只有 `broker Broker` 与 `mixCoord types.MixCoord` 两项。前者是接口值，后者是 `types.MixCoord` 接口——它内嵌了 `Component`、`rootcoordpb.RootCoordServer`、`querypb.QueryCoordServer`、`datapb.DataCoordServer`，所以一个 `mixCoord` 句柄同时具备三个协调者的全部 RPC 方法。这解释了为什么 `broker.go` 能在一个结构体里既调 `ReleaseCollection`（属 QueryCoord）又调 `GcConfirm`（属 DataCoord）。

### ServerBroker 与 watchInfo

```go
type ServerBroker struct{ s *Core }

type watchInfo struct {
    ts             Timestamp
    collectionID   UniqueID
    partitionID    UniqueID
    vChannels      []string
    startPositions []*commonpb.KeyDataPair
    schema         *schemapb.CollectionSchema
    dbProperties   []*commonpb.KeyValuePair
}
```

`watchInfo` 不是请求体，而是内部参数包：`WatchChannels` 要把它拆成 `datapb.WatchChannelsRequest` 的 `CollectionID`、`ChannelNames`、`StartPositions`、`Schema`、`CreateTimestamp`、`DbProperties` 六个字段。两个转换函数 `toKeyDataPairs`（map→切片）与 `toMap`（切片→map）用来在 `commonpb.KeyDataPair` 列表和 `map[string][]byte` 之间互转，`startPositions` 就是这种列表。

### Broker 方法一览

| 方法 | 请求类型 | 调用的 mixCoord 方法 | 失败时返回 |
|---|---|---|---|
| `ReleaseCollection` | `querypb.ReleaseCollectionRequest` | `ReleaseCollection` | err / `merr.Error(resp)` |
| `ReleasePartitions` | `querypb.ReleasePartitionsRequest` | `ReleasePartitions` | err / `merr.Error(resp)` |
| `GetQuerySegmentInfo` | `querypb.GetSegmentInfoRequest` | `GetLoadSegmentInfo` | 原样返回 resp 与 err |
| `WatchChannels` | `datapb.WatchChannelsRequest` | `WatchChannels` | err / `merr.Error(resp.GetStatus())` |
| `UnwatchChannels` | —（空实现） | 不调用 | 恒为 nil |
| `GetSegmentStates` | `datapb.GetSegmentStatesRequest` | `GetSegmentStates` | 原样透传 |
| `DropCollectionIndex` | `indexpb.DropIndexRequest` | `DropIndex` | err / `merr.Error(rsp)` |
| `GetSegmentIndexState` | `indexpb.GetSegmentIndexStateRequest` | `GetSegmentIndexState` | err / `merr.Error(resp.GetStatus())` |
| `ShowResourceGroups` | `milvuspb.ListResourceGroupsRequest` | `ListResourceGroups` | `merr.CheckRPCCall` |
| `GcConfirm` | `datapb.GcConfirmRequest` | `GcConfirm` | 失败吞掉返回 false |

### Broker 方法一览（接上表之后：共同形态）

表中的三列回答了每个代理方法「发给谁、怎么判错」，但不同方法在请求体拼装上还有差别：有的只填两个业务 ID（`GcConfirm` 只有集合与分区），有的还要填来源节点与消息类型（`ReleaseCollection`、`ShowResourceGroups`），有的则带可选的过滤条件（`GetSegmentIndexState` 的 `IndexName` 与段列表）。把它们放在一起看，会发现代理本身几乎没有私有数据结构：它不维护队列、不建映射表、不保存上次响应，唯一「属于它」的类型是 `ServerBroker` 的 `s *Core` 指针与那条辅助转换的 `watchInfo`。这种极薄的设计意味着 broker 出错的可能性集中在两处——请求字段拼错、状态判断漏掉——而不太会有「代理内部状态和真实状态不一致」的第三类问题。

从依赖方向看，`Broker` 接口在 `internal/rootcoord` 包里声明，被 `ddl_callbacks_drop_collection.go`、`ddl_callbacks_drop_partition.go` 与 `root_coord.go` 的内容引用；实现 `ServerBroker` 依赖 `types.MixCoord`，而 `types.MixCoord` 又内嵌了三个协调服务的 RPC 接口。这条依赖链是单向的：业务层只知道 `Broker`，代理层知道 `MixCoord`，协调层互不知道 RootCoord 的 broker。若要替换对端的连接方式（例如未来换成真正的远程客户端），只需要换一个新的 `Broker` 实现，调用方一行不改。

### 请求消息的字段从哪里来

表中九行方法的请求类型全部来自 Milvus 的 protobuf 生成包，代理不自己定义消息体，只在已有消息里填字段。填法分三类。第一类填「身份」：`commonpbutil.NewMsgBase` 加上 `WithMsgType` 指定 RPC 种类，再加 `WithSourceID` 或 `WithTimeStamp`——`ShowResourceGroups`、`GetQuerySegmentInfo` 用 `SourceID`，`ReleaseCollection` 把本节点 ID 填进专门的 `NodeID` 字段而不是 `MsgBase`。第二类填「范围」：集合 ID、分区 ID 列表或段 ID 列表，决定这次操作作用在哪些对象上。第三类填「模式」：`DropIndexRequest` 的 `DropAll: true` 与空 `IndexName` 表示「清空该集合下全部索引」而不是精确删一条；`ReleasePartitions` 在收到空分区列表时直接返回、不发请求。理解这三类填法，就能看懂为什么同一个 `ServerBroker` 里有的方法只有三行、有的要十多行。

## 怎么实现的

### 构造与装配

`initInternal` 里，`c.broker = newServerBroker(c)` 只传 `c` 自身，不传任何配置。也就是说代理的行为完全由宿主决定：消息的 `SourceID` 取 `b.s.session.GetServerID()`，资源组校验使用 `c.broker.ShowResourceGroups`。装配顺序上，`newServerBroker` 在 `newTimeTickSync`、`proxyWatcher` 之后、`ddlTsLockManager` 之前，和 `c.quotaCenter = NewQuotaCenter(c.proxyClientManager, c.mixCoord, ...)` 相邻——同一个 `mixCoord` 还同时被 QuotaCenter 与 broker 使用。

### ReleaseCollection 与 ReleasePartitions

两者都是「请求→响应状态→error」的直译。`ReleaseCollection` 传 `NodeID: b.s.session.GetServerID()`，让 QueryCoord 知道是谁要求释放；`ReleasePartitions` 先在 `len(partitionIDs)==0` 时直接返回 nil，避免发空请求。成功日志分别打「release collection」与「release partitions done」。这两者当前在 `broker.go` 里并非由 tombstone 调用，而是接口承诺的一部分；RootCoord 内部若要通过 broker 释放加载状态，用的就是它们。

### WatchChannels：把 watchInfo 拆开

`WatchChannels` 先打 Info 日志，然后把 `info.ts` 写成 `CreateTimestamp`——注意字段名变了，时间戳不再是「ts」而是数据节点关心的「创建时刻」。`info.partitionID` 并没有出现在请求里：当前实现只按集合维度 watch 渠道。响应检查的是 `resp.GetStatus().GetErrorCode()`，因为 DataCoord 的 WatchChannels 返回的是 `WatchChannelsResponse{Status}` 而不是裸的 `Status`。`UnwatchChannels` 是空实现，函数体只有一句 `TODO: release flowgraph on datanodes` 注释和 `return nil`——调用它不会向任何组件发消息。

### GetSegmentStates 与 GetQuerySegmentInfo 的透传差异

`GetSegmentStates` 只写「return b.s.mixCoord.GetSegmentStates(ctx, req)」，既不包装也不检查错误码；它把「如何解释响应」的责任留给调用方。`GetQuerySegmentInfo` 则自己构造请求：`MsgType_GetSegmentState`、`SourceID` 取本节点 ID，然后把 `resp, err` 一起返回而不过滤状态码——调用方要自己看 `resp.GetStatus()`。这两个方法说明 broker 并不总是「全部归一成 error」，有的方法保留了原始响应形态。

### DropCollectionIndex：DropAll 的固定开关

代理调用 `mixCoord.DropIndex` 时把 `IndexName` 置空、`DropAll` 置为 true、只填 `PartitionIDs`。含义是：这条方法不是「删某个索引」，而是「把这个集合（或这些分区）的全部索引任务撤掉」——删集路径需要这个语义。错误判断用 `rsp.ErrorCode != commonpb.ErrorCode_Success`，即直接看 drop 返回的 `commonpb.Status`。

### GetSegmentIndexState 与 ShowResourceGroups

前者请求里带 `IndexName` 与 `SegmentIDs`，成功后只返回 `resp.GetStates()`，把外层的 `Status` 丢掉——错误已经由 `merr.Error(resp.GetStatus())` 转成 Go error 了。后者带 `MsgType_ListResourceGroups` 与 `SourceID`，用 `merr.CheckRPCCall(resp, err)` 一次性判断「传输错或失败状态」，成功返回 `resp.GetResourceGroups()`。RootCoord 的 `validateResourceGroups` 就是通过它校验集合属性里引用的资源组是否真实存在，不存在则返回 `merr.WrapErrResourceGroupNotFound`。

### GcConfirm：bool 化的错误处理

`GcConfirm` 向 DataCoord 发 `datapb.GcConfirmRequest{CollectionId, PartitionId}`。成功且 `GcFinished` 为真才返回 true；任何传输错误、非 Success 状态码都打 Warn「gc is not finished」并返回 false。因此调用方看到的只是「能不能删」，看不到具体原因——这与 tombstone 清扫器「没确认就下次再问」的语义正好匹配。

### 真正在做「协调」的不是 Broker 而是 mixCoord

值得说清楚：`ServerBroker` 只是一个转发器。协调逻辑在 `mixCoordImpl` 里：`ReleaseCollection` 等转发给 `queryCoordServer`，`GetSegmentStates` 等转发给 `datacoordServer`。`mixCoord` 把三个协调服务挂在同一个对象上，于是 RootCoord 只需要依赖一个接口就能触达三个组件。所谓的「Broker 中转」并不是消息队列，而是 Go 进程内一次方法调用。

### 再看一个最薄的响应：只取 slice 与 bool

`GetSegmentIndexState` 的响应对从调用方眼里看只是一个状态数组：请求里带集合 ID、索引名与段 ID 列表，回来以后先判 `resp.GetStatus()` 里的 `ErrorCode`，不是成功就 `merr.Error(resp.GetStatus())` 返回错误；是成功才把 `resp.GetStates()` 取出来交回。外层响应结构里的其他字段（例如整个 `Status` 对象）在代理边界之后就不再出现在调用方的类型里了。`ShowResourceGroups` 同理：响应里只取 `resp.GetResourceGroups()` 得到 `[]string`，其余都靠错误路径承载。

这两个方法的共同点很直白：**对外只暴露业务数据的形状，把信封（状态、错误码）在代理内部消化掉**。相比之下，`GetQuerySegmentInfo` 与 `GetSegmentStates` 把整个响应对象原样返回，调用方要继续自己看 `Status`——这两组接口在「谁负责检查响应」这件事上并不一致。读代码时如果好奇「为什么有的方法返回 `resp`、有的只返回切片」，答案就藏在这条分界线上：代理决定是否替调用方读完信封。

### 请求里两种 ID 的角色

`ReleaseCollection` 请求里同时有两个容易混淆的 ID：`CollectionID` 是「对哪个集合做操作」，`NodeID` 是「是谁在要求做这件事」，后者取自 `b.s.session.GetServerID()`。`ShowResourceGroups` 与 `ListResourceGroupsRequest` 用的是另一套：`MsgBase` 里的 `SourceID` 标注请求来源节点，`commonpbutil.WithMsgType` 标注消息种类。`GcConfirm` 则只带两个业务 ID（集合与分区），连 `MsgBase` 都不带。它们都是 `datapb`/`querypb`/`indexpb` 里定义好的 protobuf 消息，字段由各自的父级 RPC 约定，不在代理里重新定义。

### 新增一个代理方法要改哪些地方

以「假设有一个新的释放动作」为例：先在 `Broker` 接口里加一行签名；在 `ServerBroker` 上写一个实现体，典型形态是 `if err != nil { return err }` 加状态码检查；如果目标方法属于 `types.MixCoord` 已经内嵌的某个协调服务，直接调用；若目标协调服务尚未把该方法暴露到 `MixCoord`，则还要在 `MixCoord` 接口与其 `mixCoordImpl` 上加转发方法。最后是调用方：RootCoord 的任务或回调在拿到代理后按 Go error 处理。中间没有注册表、没有分发中心——这层中介的「扩展点」就是语言层面的接口实现。

## 一次操作里数据怎么变

看「配置资源组」的一个小往返。`validateResourceGroups(ctx, properties, "collection")` 从属性里取出资源组名列表，拿到 `rgs`；若为空直接返回 nil。非空时调 `c.broker.ShowResourceGroups(ctx)`：代理发出 `ListResourceGroupsRequest`（带 `MsgType_ListResourceGroups` 与 `SourceID`），`mixCoordImpl.ListResourceGroups` 再调 `queryCoordServer.ListResourceGroups`，拿到 `[]string` 响应回来。Broker 检查 `merr.CheckRPCCall(resp, err)`，成功时取出 `ResourceGroups`，失败时返回包装后的 error。

回到 `validateResourceGroups`：它把返回的列表建成 `existingRGs map[string]bool`，逐个检查 `rgs` 中的名字。全部存在则返回 nil，请求继续往下走；只要有一个不存在，就返回 `merr.WrapErrResourceGroupNotFound(rg)`，集合创建被拒绝。整个过程不改任何状态，只是「读一次对端的列表、在本地比对」——一次典型的只读穿透。

再对比 `GcConfirm` 路径：它不返回错误，只返回 bool；`GcConfirm` 假时 tombstone 不会被移除，会在下一轮清扫时再次通过这条链路询问，直到返回真或待清扫项一直挂着。数据的「变化」是清扫器里那一项的去留，而不是 broker 自己保存了什么——broker 无状态。

把这条链路写成状态迁移，一共四个可见状态。**初始**：调用方手里只有「资源组名列表」这个字符串切片，`existingRGs` 还没建。**已查询**：`ShowResourceGroups` 返回一组名字，代理拿到的响应被抽出 `ResourceGroups`，此时调用方拥有对端当前的全部资源组名。**比对中**：`validateResourceGroups` 以返回的名字建一个 `map[string]bool`，然后对请求里的每个名字查表。**终态二选一**：全部命中返回 `nil`，调用继续走后续校验；任一未命中返回 `merr.WrapErrResourceGroupNotFound(rg)`，该错误带着缺失的名字回到调用方，集合属性校验中止。

这条链路里没有任何写操作：不新建资源组、不改属性、不在代理里存缓存。所以如果同一时刻别处正删了一个资源组，这里可能查到旧列表并放行——一致性取决于对端和读取时刻，而不由代理保证。理解这一点对排查「为什么属性里引用的资源组后来不见了」之类的问题很重要：代理只是一个把问题问出去的出口。也正因为它不存状态，重试一次就是再问一次，不会留下半截记录。

<figure class="wiki-viz" data-viz="milvus-rcb-diff" data-kind="state-diff" data-title="直连与经 Broker 的失败可见性差异"></figure>

## 关键取舍

**统一错误口径，代价是丢失原始细节。** 把两种失败都折成 `merr.error` 让上层调用方只写 `if err != nil`；但 `merr.Error(resp)` 只能保留 `ErrorCode` 与 `Reason`，一些只在响应对象里才有的上下文（例如 `GetSegmentIndexState` 的 `Status` 被丢掉）就此不可见。`GcConfirm` 直接把错误折成 bool，连 reason 都不往上带。

**不是所有方法都做归一。** `GetSegmentStates`、`GetQuerySegmentInfo` 仍然返回 `resp, err` 二元组，调用方必须自己做状态判断；而 `ReleaseCollection` 等已经处理了状态码。这造成接口里「两种风格并存」，新增方法时需要沿用调用方的预期而不是一律照搬。

**为测试留下接口。** `Broker` 是接口而不是具体类型，因此 RootCoord 的各个任务可以做依赖注入；也不会因为它在 `Core` 中的字段位置变化而影响调用方。

**无状态、晚绑定。** `ServerBroker` 不缓存任何对端信息，所有数据都以实时调用为准。它依赖 `Core` 的 `mixCoord` 在使用前已被 `SetMixCoord` 注入——如果注入晚了，对端为 nil，调用会 panic。装配顺序由 `initInternal` 与启动流程保证。

**协调者合一的复用。** 把三个协调服务放进一个 `mixCoord` 接口，Broker 不需要维护三个客户端；但接口同时内嵌三套庞杂 RPC，任何新增协调方法都会扩大这个接口的实现面积。真正执行语义在 `mixCoordImpl` 的各转发方法里。

## 边界与常见误解

**误解一：经 Broker 会被校验、非法变更会被拦截。** 这是一个过度解读。`ServerBroker` 不做任何业务校验，它只把参数拼成请求、转发、把响应状态折成错误。合法性判断在目标协调组件的服务端实现里；`UnwatchChannels` 甚至是空操作，根本不会发出请求。

**误解二：Broker 是独立运行的服务或消息队列。** `ServerBroker` 只是 RootCoord 的一个字段，通过 Go 方法调用访问 `mixCoord` 客户端；没有独立进程、端口或队列，没有持久化。它在 `initInternal` 里构造，宿主退出即消失。

**误解三：`WatchChannels` 会把分区信息带过去。** 当前实现只用了 `info.collectionID`、`info.ts`、`info.vChannels`、`info.startPositions`、`info.schema`、`info.dbProperties`，`info.partitionID` 没有进入请求。

**误解四：`GetSegmentStates` 失败会返回 error。** 它原样返回 `resp` 与 `err`，是否属于应用层失败由调用方判断；这与 `ReleaseCollection` 的状态归一不同。

**误解五：删除集合时会逐个调用这些 broker 方法。** 在当前代码里，删集合的清理步骤走的是广播消息和 `DropCollectionDataView`，broker 主要被 tombstone 的 `GcConfirm` 与 `ShowResourceGroups` 校验使用；接口里的其余方法属于为调用方保留的能力。读代码时不要看到接口就推断所有方法都在热路径上。

## 源码落点

| 文件 | 符号 | 作用 |
|---|---|---|
| `internal/rootcoord/broker.go` | `Broker` / `ServerBroker` / `watchInfo` | 接口与实现、watch 参数包 |
| `internal/rootcoord/broker.go` | `ReleaseCollection` / `ReleasePartitions` / `WatchChannels` / `DropCollectionIndex` / `GetSegmentIndexState` / `ShowResourceGroups` / `GcConfirm` | 各自转发与错误归一 |
| `internal/rootcoord/broker.go` | `UnwatchChannels` | 空实现 |
| `internal/rootcoord/broker.go` | `toKeyDataPairs` / `toMap` | 键值对列表与 map 互转 |
| `internal/rootcoord/root_coord.go` | `Core` 的 `broker` 与 `mixCoord` 字段 | 宿主持有的接口 |
| `internal/rootcoord/root_coord.go` | `initInternal` | `newServerBroker(c)` 装配 |
| `internal/rootcoord/root_coord.go` | `SetMixCoord` | 注入协调客户端 |
| `internal/rootcoord/root_coord.go` | `validateResourceGroups` | 通过 `ShowResourceGroups` 校验资源组 |
| `internal/rootcoord/ddl_callbacks_drop_collection.go` | `collectionTombstone.ConfirmCanBeRemoved` | `GcConfirm` 调用点 |
| `internal/coordinator/mix_coord.go` | `ReleaseCollection` / `GcConfirm` / `WatchChannels` 等 | 转发给各子协调服务 |
| `internal/types/types.go` | `MixCoord` | 内嵌三个协调服务接口 |

## 参考

- [Milvus 源码：rootcoord/broker.go](https://github.com/milvus-io/milvus/blob/master/internal/rootcoord/broker.go)
- [Milvus 源码：rootcoord/root_coord.go](https://github.com/milvus-io/milvus/blob/master/internal/rootcoord/root_coord.go)

- [Milvus 源码：rootcoord/ddl_callbacks_drop_collection.go](https://github.com/milvus-io/milvus/blob/master/internal/rootcoord/ddl_callbacks_drop_collection.go)

## 与主核 / AI 的关系

- **给主核的接口边界经验**：大系统里「谁去找谁」最好收成一个接口，调用方只依赖接口就是一种依赖倒置。代价是这个接口的每个方法都要像 `ServerBroker` 那样重复「拼请求→调用→检查状态」的模板代码；若要加自动校验，应该放在目标端和消息基座里，而不是指望代理。
- **给 AI 检索系统的启示**：把「协调者」与「代理」分开——代理薄、无状态、易替换；协调逻辑在对端。RAG 里的 query router / reranker 网关也应只做协议转换与错误归一，业务规则下沉到各服务。
- **阅读时的定位**：查「某个集合的加载何时被释放」应去读 QueryCoord 与 tombstone 清扫；查「RootCoord 能对外发哪些协调请求」才看这页。
