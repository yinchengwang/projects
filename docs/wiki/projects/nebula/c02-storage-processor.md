---
project: nebula
feature: storage-processor
title: 存储侧图查询与写入处理器
page_type: feature
schema_version: 1
refs:
  - path: src/storage/query/GetNeighborsProcessor.cpp
    symbols: [GetNeighborsProcessor, process, doProcess, buildPlan, buildTagContext, buildEdgeContext]
  - path: src/storage/mutate/AddEdgesProcessor.cpp
    symbols: [AddEdgesProcessor, process, doProcessWithIndex, edgeIndexKeys, deleteDupEdge, indexVal]
  - path: src/storage/BaseProcessor.h
    symbols: [BaseProcessor, doPut, doRemove, pushResultCode, onFinished]
  - path: src/interface/storage.thrift
    symbols: [GetNeighborsRequest, AddEdgesRequest, ExecResponse]
  - path: src/codec/RowWriterV2.cpp
    symbols: [RowWriterV2, write, finish, setNullBit]
---

## 一句话职责

在 storaged 上接收 graphd 下推的邻边扫描与带索引写入请求，构建存储侧表达式计划，按分区生成 KV 操作并回填结果或错误码。

## 机制是什么

**存储层把图操作实现为一组 processor**。`src/storage/` 下按职责分目录：`query/` 有 `GetNeighborsProcessor`、`GetPropProcessor`、`ScanVertexProcessor`、`ScanEdgeProcessor`、`GetDstBySrcProcessor`；`mutate/` 有 `AddVerticesProcessor`、`AddEdgesProcessor`、`DeleteEdgesProcessor`、`UpdateVertexProcessor` 等；`index/` 有 `LookupProcessor`；`admin/` 有压缩、checkpoint、重建索引等任务；`kv/` 有裸 KV 的 `GetProcessor` / `PutProcessor`。**每个 processor 对应一个 thrift RPC**，职责边界与协议一一对应。

**`BaseProcessor` 是所有处理器的基类**。`src/storage/BaseProcessor.h` 定义通用的 `process` / `onFinished` / `onError` / `pushResultCode` / `handleErrorCode` / `handleLeaderChanged`，以及 `doPut` / `doRemove` / `doRemoveRange` 等 KV 写操作和 `MemoryCheckScope` 内存检查。当请求打到的不是 Leader 时，`handleLeaderChanged` 返回 `E_LEADER_CHANGED` 并把新 Leader 告诉 graphd，由客户端重试——**这是存算分离架构里不可缺少的错误路径**。`src/interface/storage.thrift` 定义 `GetNeighborsRequest`、`AddEdgesRequest`、`ExecResponse` 等结构，是 graphd 与 storaged 的契约面。

**查询侧的核心是把表达式下推**。`src/storage/query/GetNeighborsProcessor.cpp` 的 `process` 调用 `doProcess`，其中 `buildPlan` 构建存储侧执行节点，`buildTagContext` / `buildEdgeContext` 为每种 tag/edge 解析列与过滤条件，`buildTagColName` / `buildEdgeColName` 生成返回列名。processor 支持 `runInSingleThread` 与 `runInMultipleThread` 两种执行方式，按请求规模选择。`TraverseSpec` 中的 `limit` 与 `random` 字段（源码注释写着 `todo(doodle): specify by each query`）控制每条边的采样数量——**图遍历的「每跳边数上限」是防止超级节点打爆存储层的关键开关**。

**写入侧要同时维护数据与索引**。`src/storage/mutate/AddEdgesProcessor.cpp` 的 `process` 做 VID 长度与 schema 校验后调用 `doProcess`；带索引时走 `doProcessWithIndex`，`edgeIndexKeys` / `indexVal` / `collectIndexValues` 计算索引键与值，`deleteDupEdge` 处理重复边，`modifyOperationKey` / `deleteOperationKey` 记录补偿标记。写入前 `getEdgePropReader` 读取旧值用于更新与 TTL 判断。**「先校验 schema，再算索引键，再写操作标记，最后写数据」是插入路径的固定顺序**。

**值编码由 codec 负责**。`src/codec/RowWriterV2.cpp` 的 `RowWriterV2` 按 `PropertyType` 逐字段编码，`writeItem` / `writeList` 处理标量与容器，`setNullBit` / `clearNullBit` / `checkNullBit` 管理可空位图，`finish` 收尾。读取侧 `RowReaderV2` 用 `getValueByName` / `getValueByIndex` 解码。`NebulaCodecImpl` 提供 `encode` / `decode` / `getRowReader` 入口。**键由 `NebulaKeyUtils` 决定位置，值由 `RowWriterV2` 决定解释**。

## 怎么实现的

**读路径**：`GetNeighborsProcessor::process` → `doProcess` → `isValidVidLen` 校验 → `checkAndBuildContexts` 内部调 `buildTagContext` / `buildEdgeContext` → `buildPlan` 构造存储侧算子（如 `GetNeighborsNode`、`FilterNode`、`AggregateNode`）→ `runInSingleThread` 或 `runInMultipleThread` 执行 → `onProcessFinished` 汇总结果，`pushResultCode` 逐分区记录状态。**每个分区独立处理，最后按 partId 合并**。

**写路径**：`AddEdgesProcessor::process` 先 `CHECK_NOTNULL(env_->schemaMan_)`，取 `getEdgeType` 与 schema；`doProcessWithIndex` 中 `getSrcId` / `getRank` / `getDstId` 拆出边键要素，`edgeIndexKeys` 生成索引键，`indexVal` 生成索引值，`getEdgePropReader` 读旧值，`ttlValue` 判断过期，最后经 `BaseProcessor::doPut` 落到 KV 引擎。失败时 `pushResultCode(E_EDGE_NOT_FOUND / E_INVALID_SPACEVIDLEN, partId)`。

**分区与 Leader 语义**：请求按 partId 分发，只有 Leader 分区接受写入；Follower 返回 `E_LEADER_CHANGED`。`BaseProcessor::handleLeaderChanged` 统一处理，避免每个 processor 重复实现。写入经 `Part::asyncAppendBatch` 进入 Raft，复制成功后才应用到 KV。

**表达式与投影**：`QueryBaseProcessor-inl.h` 里的 `buildTagContext` / `buildEdgeContext` 从请求中的 `VertexProp` / `EdgeProp` 提取属性名，找不到时返回 `E_TAG_PROP_NOT_FOUND` / `E_EDGE_PROP_NOT_FOUND`。`RowReaderV2::getValueByName` 按 schema 的字段索引读取值。**schema 版本差异在 codec 层吸收**。

## 关键取舍

**源码事实：** `GetNeighborsProcessor.cpp` 有 `process`、`doProcess`、`buildPlan`、`buildTagContext`、`buildEdgeContext`、`runInSingleThread` / `runInMultipleThread`，并从 `traverse_spec` 读取 `limit` 与 `random`；`AddEdgesProcessor.cpp` 有 `doProcessWithIndex`、`edgeIndexKeys`、`indexVal`、`deleteDupEdge`、`modifyOperationKey`、`getEdgePropReader`、`ttlValue`；`BaseProcessor.h` 有 `doPut`、`doRemove`、`pushResultCode`、`onFinished`、`handleLeaderChanged`；`RowWriterV2.cpp` 有 `setNullBit` / `clearNullBit` / `finish`。

**架构推论：** 「一个 RPC 一个 processor」让权限、错误码与监控粒度都能对齐协议方法，代价是 processor 数量多、模板代码重复——`BaseProcessor` 用继承消解一部分。

**架构推论：** 「过滤与投影下推到 storaged」减少跨网络传输的数据量，是存算分离架构的必然选择；代价是 storage 侧也要维护一套表达式求值器。

**架构推论：** 「索引与数据双写 + 操作键补偿」让写入路径复杂，但换来了属性索引与图数据的一致视图。

**架构推论：** 「每跳 limit 与 random」是超级节点场景的护栏；没有它，一条广度优先查询就能拖垮整个分区。

**而有一处主核明显更强：** 主核 `engine/db/` 的 query 层与 storage 层在同一进程内通过 SPI 回调访问，WAL/MVCC/catalog 共享事务边界；NebulaGraph 的 processor 通过 thrift 与 graphd 通信，跨节点错误码与重试要靠 `E_LEADER_CHANGED` 等协议约定。对 agent 工程而言，**「把计算放到数据旁边」能省网络，但会增加被下推侧的实现复杂度与调试难度**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/storage/query/GetNeighborsProcessor.cpp` | `GetNeighborsProcessor` / `buildPlan` | 邻边扫描与存储侧计划 |
| `src/storage/mutate/AddEdgesProcessor.cpp` | `AddEdgesProcessor` / `doProcessWithIndex` | 带索引的边插入 |
| `src/storage/BaseProcessor.h` | `BaseProcessor` / `pushResultCode` | 通用错误处理与 KV 写入 |
| `src/interface/storage.thrift` | `GetNeighborsRequest` / `ExecResponse` | 存储 RPC 契约 |
| `src/codec/RowWriterV2.cpp` | `RowWriterV2` / `finish` | 属性值编码 |

## 参考

- [NebulaGraph 官方仓库](https://github.com/vesoft-inc/nebula)
- [NebulaGraph 存储服务架构](https://docs.nebula-graph.io/master/1.introduction/3.nebula-graph-architecture/4.storage-service/)
- [Apache Thrift 官方文档](https://thrift.apache.org/docs/)

## 与主核 / AI 的关系

主核 `engine/db/` 的 query 与 storage 通过 SPI 在同进程内协作；NebulaGraph 用 thrift RPC 把 processor 部署到数据所在节点。

**第一，下推是分布式的必然。** `buildTagContext` / `buildEdgeContext` 把过滤放到 storaged；agent 把工具调用下推到拥有数据的服务，同样能减少上下文传输。

**第二，错误码是跨服务的接口契约。** `E_LEADER_CHANGED` 告诉调用方重试目标；agent 的工具返回也应携带可机器判定的重试提示，而不是只有自然语言错误。

**第三，超级节点护栏要前置。** `limit` / `random` 在请求侧就限制边数；agent 调用检索工具时也应设定返回条数上限，防止低质量大结果淹没上下文。

**第四，双写要有补偿。** 索引与数据双写靠操作键；agent 同时更新缓存与外部系统时，同样需要记录待补偿动作。

**第五，主核在同进程一致性上更省心。** 主核 query 与 storage 共享事务与 buffer pool，NebulaGraph 要靠协议拼接；agent 拆分服务前应评估是否真的需要跨进程边界。
