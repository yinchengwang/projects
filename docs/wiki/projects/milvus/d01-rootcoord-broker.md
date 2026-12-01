---
project: milvus
feature: rootcoord-broker
title: 根协调 broker
page_type: feature
schema_version: 1
refs:
  - path: ./internal/rootcoord/broker.go
    symbols: [Broker, ServerBroker, watchInfo, GetSegmentStates, WatchChannels]
---
## 一句话职责

`rootcoord/broker.go` 把 rootcoord 对外的协调查询收敛成一个 `Broker` 接口与 `ServerBroker` 实现：释放集合/分区、查询段信息、监听通道、确认 GC 与索引状态，全部以 `mixCoord` 的 RPC 转发。

## 机制是什么

rootcoord 是 DDL 的权威，但它不是数据面组件；很多“DDL 之后还要问别人”的操作需要一个出口。`Broker` 就是这个出口：`ReleaseCollection`、`ReleasePartitions`、`GetQuerySegmentInfo`、`WatchChannels`、`UnwatchChannels`、`GetSegmentStates`、`GcConfirm`、`DropCollectionIndex`、`ShowResourceGroups`。

`ServerBroker` 只有一个字段 `s *Core`，由 `newServerBroker(c)` 在 `Core.initInternal` 中构造并赋给 `c.broker`。它实现了 `Broker` 的子集（接口声明里的方法，含 `GetSegmentIndexState` 这类额外方法），所有转发目标都是 `b.s.mixCoord`。也就是说 ServerBroker 是“rootcoord Core 到 mixCoord”的适配层：它不写元数据，只把请求翻译成目标组件的 RPC 并统一错误语义。

`watchInfo` 是通道监听的入参结构：`ts`、`collectionID`、`partitionID`、`vChannels []string`、`startPositions []*commonpb.KeyDataPair`、`schema *schemapb.CollectionSchema`、`dbProperties []*commonpb.KeyValuePair`。它把“从哪个时间点、哪些虚拟通道、用什么 schema”打包成一个值，避免 `WatchChannels` 长出七个参数。

## 怎么实现的

每个方法都遵循同一模板：构造带 `Base` 的请求、调用 `mixCoord`、检查返回 `ErrorCode`、用 `merr` 包装失败。`ReleaseCollection` 用 `commonpbutil.NewMsgBase(commonpbutil.WithMsgType(commonpb.MsgType_ReleaseCollection))` 并带 `NodeID: b.s.session.GetServerID()`；`ReleasePartitions` 在参数为空时直接返回 nil，体现“无可释放即成功”的幂等处理。

`WatchChannels` 把 `watchInfo` 摊平成 `datapb.WatchChannelsRequest`：`CollectionID`、`ChannelNames`、`StartPositions`、`Schema`、`CreateTimestamp` 与 `DbProperties`，检查 `resp.GetStatus().GetErrorCode()` 而非顶层错误码。`UnwatchChannels` 目前只有一行 `// TODO: release flowgraph on datanodes.` 与 `return nil`，是明确的未实现点，不应被写成已支持。

`GetSegmentStates` 直接 `return b.s.mixCoord.GetSegmentStates(ctx, req)`，不额外包装；`GetQuerySegmentInfo` 则构造 `GetSegmentInfoRequest` 并带上 `MsgType_GetSegmentState` 与 sourceID。`GcConfirm` 最值得注意：RPC 错误时打 `gc is not finished` 并返回 false；错误码非成功时打 `code` 与 `reason` 也返回 false；只有成功且 `GetGcFinished()` 才返回 true。这是“三态变两态”的保守选择。

`DropCollectionIndex` 用 `indexpb.DropIndexRequest{IndexName: "", DropAll: true}` 实现“删这个集合的所有索引”；`ShowResourceGroups` 用 `merr.CheckRPCCall` 统一校验；`GetSegmentIndexState` 返回 `resp.GetStates()`。辅助函数 `toKeyDataPairs`/`toMap` 在 map 与 `KeyDataPair` 切片之间转换，供需要结构化位置的调用方使用。

## 关键取舍

**源码事实：** `internal/rootcoord/broker.go`（243 行）里 `Broker` 接口注释是“Broker communicates with other components”；`ServerBroker` 只有 `s *Core` 字段并由 `newServerBroker` 构造；`WatchChannels` 检查 `resp.GetStatus().GetErrorCode()`；`UnwatchChannels` 只有 `TODO: release flowgraph on datanodes.` 与 `return nil`；`GcConfirm` 在任一异常路径返回 false 并打 `gc is not finished`。

**架构推论：**

- 把跨组件调用收进一个接口，使 rootcoord 内部依赖可被 mock，测试不必起真实 mixCoord。
- 统一 `merr` 包装让错误码跨组件保持一致，代价是每个方法都要重复四行样板。
- `watchInfo` 值对象减少参数列表，但也把“通道监听的语义”固化成结构体字段。
- `GcConfirm` 把 RPC 失败与“GC 未完成”合并成 false，安全优先，代价是调用方无法区分两者。

而有一处主核明显更强：`engine/db/` 的 catalog 与 vacuum 能用 `pg_stat_progress_vacuum`、`pg_locks` 区分“正在做”“做失败”“没做”；这里一个 bool 把三种状态压平。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/rootcoord/broker.go` | `Broker` | 对外协调接口 |
| `internal/rootcoord/broker.go` | `ServerBroker` | 基于 `Core.mixCoord` 的实现 |
| `internal/rootcoord/broker.go` | `watchInfo` | 通道监听入参值对象 |
| `internal/rootcoord/broker.go` | `WatchChannels` / `GetSegmentStates` | 通道与段状态转发 |

## 参考

- [Milvus rootcoord broker 源码](https://github.com/milvus-io/milvus/blob/master/internal/rootcoord/broker.go)
- [Milvus 架构总览](https://milvus.io/docs/architecture_overview.md)
- [Milvus rootcoord 设计文档](https://github.com/milvus-io/milvus/tree/master/docs/design-docs)

## 与主核 / AI 的关系

`Broker` 与 `engine/db/` 的 postmaster/后台 worker 通信同族：协调者需要向执行者发起“释放、查询状态、确认 GC”的调用。主核用共享内存与 `pg_stat_activity` 让状态可查，rootcoord 用一个接口加 RPC 把状态查询外包给 mixCoord。

`GcConfirm` 的 bool 语义像主核的 `pg_stat_progress_vacuum`：主核能回答“进行到哪个阶段”，这里只能回答“好了没有”。`watchInfo` 对应主核的逻辑复制槽/起点参数：都是“从某位置开始消费”的显式契约。

给 agent 的启示：

1. 把跨组件调用抽成接口，便于替换与测试。
2. 对“空输入”定义成功语义，减少无意义 RPC。
3. 不要把未实现的方法写成已实现，保留 TODO 与显式返回。
4. 状态查询尽量返回可区分的多态，而不是压平成 bool。
5. 统一错误包装，避免每个调用点各自解释错误码。
