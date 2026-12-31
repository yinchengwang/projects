---
project: milvus
feature: rootcoord-broker
title: 根协调 broker
page_type: feature
schema_version: 2
refs:
  - path: ./internal/rootcoord/broker.go
    symbols: [Broker, ServerBroker, watchInfo, GetSegmentStates, WatchChannels]
---

<figure class="wiki-viz" data-viz="milvus-d01-rootcoord-broker" data-kind="flow-chart" data-title="Milvus rootcoord broker：Broker 接口、ServerBroker 与三态变两态"></figure>

## 一句话职责

`rootcoord/broker.go` 把 rootcoord 对外的协调查询收敛成一个 `Broker` 接口与 `ServerBroker` 实现：释放集合/分区、查询段信息、监听通道、确认 GC 与索引状态，全部以 `mixCoord` 的 RPC 转发。

## 机制是什么

rootcoord 是 DDL 的权威，但它不是数据面组件；很多“DDL 之后还要问别人”的操作需要一个出口。`Broker` 就是这个出口：`ReleaseCollection`、`ReleasePartitions`、`GetQuerySegmentInfo`、`WatchChannels`、`UnwatchChannels`、`GetSegmentStates`、`GcConfirm`、`DropCollectionIndex`、`ShowResourceGroups`。

`ServerBroker` 只有一个字段 `s *Core`，由 `newServerBroker(c)` 在 `Core.initInternal` 中构造并赋给 `c.broker`。它实现了 `Broker` 的子集（接口声明里的方法，含 `GetSegmentIndexState` 这类额外方法），所有转发目标都是 `b.s.mixCoord`。也就是说 ServerBroker 是“rootcoord Core 到 mixCoord”的适配层：它不写元数据，只把请求翻译成目标组件的 RPC 并统一错误语义。

`watchInfo` 是通道监听的入参结构：`ts`、`collectionID`、`partitionID`、`vChannels []string`、`startPositions []*commonpb.KeyDataPair`、`schema *schemapb.CollectionSchema`、`dbProperties []*commonpb.KeyValuePair`。它把“从哪个时间点、哪些虚拟通道、用什么 schema”打包成一个值，避免 `WatchChannels` 长出七个参数。

### 为什么把跨组件调用收进接口

rootcoord 内部依赖 Broker 接口而不是具体的 mixCoord：测试里可换成 mock，不必起真实的 mixCoord 组件。

### 为什么保留三态压两态

GC 确认的语义是「是否可以安全回收」—— 不确定就答 false，安全优先；代价是调用方分不清是 RPC 错还是没做完。

### 为什么 rootcoord 不直连组件

所有跨组件调用都走 mixCoord 转发 —— rootcoord 只需要一个连接目标，组件增减对它透明。

### 为什么方法都是薄转发

所有真正的工作都在 mixCoord 与各数据节点：Broker 只负责把 rootcoord 的「问别人」翻译成 RPC —— 薄到只是一层适配。

### 接口与实现的分离

业务代码用 Broker 接口，靠 ServerBroker 提供实现—— 依赖倒置让 rootcoord 的测试不依赖 mixCoord。

### 为什么错误包装在 broker 层

merr 在 broker 层统一做：调用方按错误类别判断，不用逐个去解析混合来源的错误码。

### 为什么把方法都放在一个文件

broker.go 只有 243 行：跨组件调用本身就是少量薄转发，放一个文件便于审阅。

## 怎么实现的

每个方法都遵循同一模板：构造带 `Base` 的请求、调用 `mixCoord`、检查返回 `ErrorCode`、用 `merr` 包装失败。`ReleaseCollection` 用 `commonpbutil.NewMsgBase(commonpbutil.WithMsgType(commonpb.MsgType_ReleaseCollection))` 并带 `NodeID: b.s.session.GetServerID()`；`ReleasePartitions` 在参数为空时直接返回 nil，体现“无可释放即成功”的幂等处理。

`WatchChannels` 把 `watchInfo` 摊平成 `datapb.WatchChannelsRequest`：`CollectionID`、`ChannelNames`、`StartPositions`、`Schema`、`CreateTimestamp` 与 `DbProperties`，检查 `resp.GetStatus().GetErrorCode()` 而非顶层错误码。`UnwatchChannels` 目前只有一行 `// TODO: release flowgraph on datanodes.` 与 `return nil`，是明确的未实现点，不应被写成已支持。

`GetSegmentStates` 直接 `return b.s.mixCoord.GetSegmentStates(ctx, req)`，不额外包装；`GetQuerySegmentInfo` 则构造 `GetSegmentInfoRequest` 并带上 `MsgType_GetSegmentState` 与 sourceID。`GcConfirm` 最值得注意：RPC 错误时打 `gc is not finished` 并返回 false；错误码非成功时打 `code` 与 `reason` 也返回 false；只有成功且 `GetGcFinished()` 才返回 true。这是“三态变两态”的保守选择。

`DropCollectionIndex` 用 `indexpb.DropIndexRequest{IndexName: "", DropAll: true}` 实现“删这个集合的所有索引”；`ShowResourceGroups` 用 `merr.CheckRPCCall` 统一校验；`GetSegmentIndexState` 返回 `resp.GetStates()`。辅助函数 `toKeyDataPairs`/`toMap` 在 map 与 `KeyDataPair` 切片之间转换，供需要结构化位置的调用方使用。

### WatchChannels 的摊平

watchInfo 的每个字段按名字映射进 WatchChannelsRequest —— 一个一一对应的翻译，没有额外逻辑。

### 为什么 UnwatchChannels 留着 TODO

释放 datanode 上的 flowgraph 还没有新的调用点 —— 先留着 TODO 并返回 nil，而不是假装实现。

### GetSegmentStates 为什么透传

它直接返回 mixCoord 的响应 —— 没有共享的包装也足够，调用方要自己看错误码。

### toKeyDataPairs 的方向

map 转 KeyDataPair 切片在发请求前做、toMap 在收响应后做 —— 两个方向的转换都有仓库。

### 一次测试怎么替换

测试里给 Core 一个假 broker —— 不必起 mixCoord 的 RPC 服务。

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

## 先讲个场景

### 场景一：DDL 之后还要问别人

rootcoord 是 DDL 的权威，但它不是数据面组件 —— 释放集合、查段信息、监听通道这些「DDL 之后还要问别人」的操作需要一个出口，这个出口就是 Broker。

### 场景二：把跨组件调用收进一个接口

Broker 接口只有九个方法，但每个都转发到 mixCoord 的 RPC —— rootcoord 内部只需要依赖这个接口，测试里用假的实现就能替换。

### 场景三：监听通道的参数打成一包

WatchChannels 要 ts、collectionID、partitionID、vChannels、startPositions、schema、dbProperties 一大堆 —— 打包成 watchInfo 一个值传。

### 场景四：GC 确认的保守回答

GcConfirm 在 RPC 出错、错误码非成功、或 GetGcFinished 为假时都返回 false —— 只有确认完成才为 true。

### 场景五：toKeyDataPairs 与 toMap 的互转

辅助函数 toKeyDataPairs 与 toMap 在 map 与 KeyDataPair 切片之间转换 —— 供需要结构化位置的调用方使用。

### 场景六：GetSegmentIndexState

GetSegmentIndexState 返回 resp.GetStates() —— 比接口里声明的多出来的方法，ServerBroker 也实现了。

### 场景七：统一的 merr 错误语义

每个方法失败都用 merr 包装 —— 错误码跨组件保持一致，代价是每个方法重复同样的四行样板。

## 数据结构长什么样

### Broker 接口的方法

ReleaseCollection、ReleasePartitions、GetQuerySegmentInfo、WatchChannels、UnwatchChannels、GetSegmentStates、GcConfirm、DropCollectionIndex、ShowResourceGroups —— 九项。

### ServerBroker 的唯一字段

s *Core —— 由 newServerBroker(c) 在 Core.initInternal 中构造并赋给 c.broker；一切转发经由 b.s.mixCoord。

### watchInfo 的字段

ts、collectionID、partitionID、vChannels（[]string）、startPositions（[]*commonpb.KeyDataPair）、schema（*schemapb.CollectionSchema）、dbProperties（[]*commonpb.KeyValuePair）。

### 请求的 Base 与 NodeID

commonpbutil.NewMsgBase(WithMsgType(...)) 构造 Base；NodeID 取 b.s.session.GetServerID() —— 标识谁发的请求。

### WatchChannelsRequest 的字段

CollectionID、ChannelNames、StartPositions、Schema、CreateTimestamp、DbProperties —— watchInfo 摊平的结果。

### GetSegmentInfoRequest 的构造

GetQuerySegmentInfo 构造 GetSegmentInfoRequest，带 MsgType_GetSegmentState 与 sourceID —— 段信息查询。

### DropIndexRequest

indexpb.DropIndexRequest{IndexName: "", DropAll: true} —— 删这个集合的所有索引。

### getSegmentIndexState 的返回

GetSegmentIndexState 返回 resp.GetStates() —— 一个按段索引的状态列表，查询里判断索引是否已建成。

### KeyDataPair 的结构

Key（键名）与 Data（值）两个字段 —— startPositions 与 toKeyDataPairs 都基于它。

### Broker 接口的注释

Broker communicates with other components —— 一句话说清定位：它是对外协调的出口。

### MsgBase 的字段

MsgType、NodeID（源服务器 ID）等 —— NewMsgBase 构造它，每个请求都带。

### 请求与响应的类型

每个方法对应一对请求与响应结构：ReleaseCollection 用 ReleaseCollectionRequest、GetSegmentStates 用 GetSegmentStatesRequest —— 都来自 pb 包。

### broker 的赋值点

c.broker 在 Core.initInternal 里被赋值；之后 rootcoord 内部通过 c.broker 调这些方法 —— 而不是直接碰 mixCoord。

### Broker 与 mixCoord 的关系

Broker 的每个方法都是 mixCoord 同名方法的薄包装 —— 多出来的只有错误检查与 MsgBase 构造。

### KeyDataPair 列表的用途

startPositions 是 []*commonpb.KeyDataPair —— 每个通道的起始位置描述用键值对表示。

### 通过主题的 trace

NodeID: b.s.session.GetServerID() —— 请求带着发起者的服务器 ID，便于追踪。

### watchInfo 是值对象

watchInfo 把「从哪个时间点、哪些虚拟通道、用什么 schema」打包成一个值 —— 传给 WatchChannels 的只有它。

### GcConfirm 的返回类型

返回 bool —— 没有错误返回值，错误信息只进日志（gc is not finished 与 code、reason）。

### 请求里的 sourceID

GetQuerySegmentInfo 的请求里带 sourceID —— 标识这次查询的来源。

### 各方法请求的措辞

ReleaseCollection 带 MsgType_ReleaseCollection，GetQuerySegmentInfo 带 MsgType_GetSegmentState —— MsgType 跟着操作走。

### Broker 接口的声明方式

Broker 是 Go 接口：列出方法签名 —— 实现方是 ServerBroker；测试里可以写假实现。

### 为什么 watchInfo 不直接当 RPC 参数

watchInfo 是内部值对象、不是 pb —— 到 RPC 边界要摊平成 WatchChannelsRequest。

### 请求构造的上下文

NewMsgBase 需要 MsgType 与 NodeID —— 前者是操作类别、后者是服务器标识，两者都从方法与 Core 里取。

### release 请求只有 name

ReleaseCollection 请求里带 DbName 与 CollectionName —— 没有更多字段，因为它只是一个触发。

### release 请求不带 Base 的集中去处

Base 的构造集中在 commonpbutil.NewMsgBase —— 统一设置时区、时间戳与来源。

### 接口方法的返回类型

多数返回 (resp, error)；GcConfirm 只返回 bool；GetSegmentStates 返回 (resp, error) 直接透传 —— 签名各不相同。

### 字段的命名空间

watchInfo 的字段用小写开头（未导出）—— 只在本包内传递。


### GetSegmentStates 的响应结构

返回 GetSegmentStatesResponse：含每段的状态与错误码 —— 直接透传，不重新包装。


### 为什么 watchInfo 里的 schema 要传

schema 一起传过去：接收方才知道该按什么结构理解通道里的数据 —— 监听通道不只是「听」，还要知道「听什么」。


### Broker 的两种使用者

一是在 DDL 流程里调用（释放集合、释放分区），二是查询路径（监听通道、取段信息）—— 同一条 broker 路。


### 小结论

几个数据结构都围绕「请求-响应」成对出现，方法本身很短。

## 一次操作里数据怎么变

### 一次 ReleaseCollection

构造带 Base 的请求（WithMsgType 为 MsgType_ReleaseCollection），带 NodeID → 调 mixCoord → 检查 ErrorCode → 失败用 merr 包装。

### 一次 ReleasePartitions 的空参数

参数为空时直接返回 nil —— 无可释放即成功，幂等的处理方式。

### 一次 WatchChannels 的摊平

把 watchInfo 摊平成 datapb.WatchChannelsRequest 后校验 resp.GetStatus().GetErrorCode()，而不是顶层错误码。

### 一次 GcConfirm 的三态

RPC 错误 → 打 gc is not finished 并返回 false；错误码非成功 → 打 code 与 reason 返回 false；成功且 GetGcFinished 才返回 true。

### 一次 UnwatchChannels

只有一行 TODO: release flowgraph on datanodes 与 return nil —— 明确的未实现点，不要写成已支持。

### 一次 GetSegmentStates

直接 return b.s.mixCoord.GetSegmentStates(ctx, req) —— 不额外包装，透传。

### 一次构造请求的四行样板

取 Base（带 MsgType 与 NodeID）→ 填参 → 调 mixCoord → 检查 ErrorCode 并 merr 包装 —— 每个方法都这样。

### 一次 GetQuerySegmentInfo 的请求

构造 GetSegmentInfoRequest，带 MsgType_GetSegmentState 与 sourceID —— 再调 mixCoord。

### 一次 ShowResourceGroups

用 merr.CheckRPCCall 统一校验 —— 与其他方法一样把失败归进 merr。

### 一次错误码检查的位置

resp.GetStatus().GetErrorCode() —— WatchChannels 检查的是内部 status 而不是顶层错误码。

### 一次调用的顺序

构造 Base → 填请求 → 调 mixCoord → 判断 ErrorCode → 成功返回响应或 nil、失败返回 merr 包装的错误。

### 一次 ReleaseCollection 的 MsgType

WithMsgType(commonpb.MsgType_ReleaseCollection) —— 消息类型标识这次操作。

### 一次 toMap 的转换

toMap 把 KeyDataPair 列表转回 map —— 反向变换。

### 一次 GetSegmentIndexState 的返回

直接返回 resp.GetStates() —— 不包装，调用方拿到的是 pb 状态列表。

### 一次 release 的成功路径

构造请求成功 → mixCoord 返回成功 → 方法返回 nil —— 中间没有错分类的转换。

### 一次失败路径的日志与错误

GcConfirm 失败只打日志并返回 false，其他方法则返回 merr 包装的错误 —— 两种错误处理方式并存。

### 一次空响应处理

resp 为空时 GetStatus() 返回 nil、GetErrorCode() 为 0 —— 判空链让空响应也被当作成功。

### 一次 ReleasePartitions 的两种情形

参数为空 → 直接返回 nil；非空 → 走同样的请求构造与校验路径。

### 一次各方法错误形态

多数方法返回 merr 包裹的 error；GcConfirm 不返回 error 只返回 bool；GetSegmentStates 直接透传响应。

### 一次 emit 的可读性

成功与失败的路径都不打印 —— 日志只在 GcConfirm 里打 code 与 reason。

### 一次 GetSegmentStates 的错误检查

它不检查 error 之外的错误码 —— 由调用方自行判断响应里的状态。

### 一次调用失败的恢复

broker 不重试：失败直接把错误返回给调用方 —— 重试策略在上层。

### 一次事件链

ReleaseCollection 的 RPC 失败 → merr 包装 → rootcoord 的 DDL 流程失败 → 调用方看到错误。

## 边界与常见误解

- 「broker 会改元数据」：不会，它不写元数据 —— 只把请求翻译成目标组件的 RPC 并统一错误语义。
- 「UnwatchChannels 已实现」：只有 TODO 与 return nil —— 你调它不会真的释放 datanode 上的 flowgraph。
- 「GcConfirm 返回 false 就是 GC 没完成」：false 也可能是 RPC 失败 —— 三态压成了两态，调用方分不出。
- 「ReleasePartitions 会报错如果你传空」：恰恰相反，参数为空直接返回 nil —— 无可释放即成功。
- 「错误检查看顶层错误码」：WatchChannels 检查的是 resp.GetStatus().GetErrorCode()，不是顶层。
- 「ServerBroker 独立管理连接」：它的所有转发目标都是 b.s.mixCoord —— 没有自己直连的组件。
- 「DropCollectionIndex 要指定索引名」：它传 DropAll: true、IndexName 为空串 —— 删的是该集合的全部索引。
- 「ShowResourceGroups 返回错误码自己看」：它用 merr.CheckRPCCall 统一校验，错误语义与其他方法一致。

- 超长的参数列表：watchInfo 把七个字段打成值对象，避免 WatchChannels 长出七个参数 —— 也把语义固化成了结构体字段。
- 传输的对象：Broker 是整个 Core，ServerBroker 只有 s *Core 一个字段 —— 别把它当独立服务。

- 谁构造了 ServerBroker：newServerBroker(c) 在 Core.initInternal 里调 —— 初始化时一口气建好。
- 上下文传递：每个方法都接 ctx —— 取消信号随 RPC 传给 mixCoord。

- 上下文 ctx 的取消：每个方法都接 ctx 并传给 mixCoord —— 调用方取消请求会向下传播。
- broker 何时可用：Core.initInternal 构造完之后才有 —— 之前调用 c.broker 会是 nil 指针。

- 方法命名对应关系：Broker 的 GetQuerySegmentInfo 调的是 mixCoord 的 GetSegmentInfo —— 名字不完全相同。
