---
project: nebula
page_type: overview
display_name: NebulaGraph
repo: https://github.com/vesoft-inc/nebula
license: Apache-2.0
language: C++
stars: 12474
stars_as_of: 2026-11-23
refs:
  - path: src/parser/GQLParser.h
    symbols: [GQLParser, parse, Sentence]
  - path: src/graph/service/QueryEngine.cpp
    symbols: [QueryEngine, execute]
  - path: src/kvstore/raftex/RaftPart.cpp
    symbols: [RaftPart, appendLogAsync, leaderElection]
  - path: src/meta/MetaServiceHandler.cpp
    symbols: [MetaServiceHandler, future_createSpace]
  - path: src/common/utils/NebulaKeyUtils.cpp
    symbols: [NebulaKeyUtils, tagKey, edgeKey]
---

## 一句话职责

NebulaGraph 是 vesoft 开源的分布式图数据库：把 nGQL 查询翻译成算子计划，由无状态的 graph 层下推到带 Raft 副本的 storage 层，在 RocksDB 上以编码后的 KV 键存取点边与索引。

## 机制是什么

**架构是三层存算分离**。源码 `src/` 下的目录分布直接映射三个进程角色：`src/parser`、`src/graph`（632 文件，最大模块）、`src/clients` 组成查询层 graphd；`src/storage`、`src/kvstore`、`src/codec` 组成存储层 storaged；`src/meta` 是元服务 metad。`src/common`（425 文件）被三层共用，放数据类型、表达式、schema 抽象、Thrift 客户端管理与键工具。

**查询层无状态，存储层分片复制**。graphd 只持有 session 与计划，执行时通过 `StorageClient` 把请求发给各分区 Leader；storaged 的每个分区（`src/kvstore/Part.cpp` 中的 `Part` 继承 `RaftPart`）是一组 Raft 副本，写操作经 Raft 复制后才应用到本地 KV 引擎（默认 RocksDB，见 `NebulaStore.cpp` 的 `DEFINE_string(engine_type, "rocksdb", ...)`）。metad 用自身的 KV 存 space/tag/edge/index/user 等元数据，并负责心跳与负载均衡。

**协议是 Thrift 而非 gRPC**。`src/interface/` 下只有五个 `.thrift` 文件：`common.thrift`、`graph.thrift`、`meta.thrift`、`raftex.thrift`、`storage.thrift`；全仓源码检索不到 gRPC 的服务定义。graph 侧的 `AuthResponse` / `ExecutionResponse`、storage 侧的 `GetNeighborsRequest` / `AddEdgesRequest`、Raft 侧的 `AppendLogRequest` / `AskForVoteRequest` 都是 Thrift 结构体。

**图数据到 KV 的映射是整套系统的地基**。`src/common/utils/NebulaKeyUtils.cpp` 用 `tagKey` / `edgeKey` 把点边编码成「分区前缀 + VID + Tag/EdgeType + Rank + Dst」的字节键，`OperationKeyUtils` 用特殊操作键表达带索引写入的两阶段提交；`IndexKeyUtils::encodeValues` 把属性值编码成索引键。`src/codec/RowWriterV2.cpp` 与 `RowReaderV2.cpp` 负责按 schema 版本编解码值。

**索引分两类**：内建的属性索引在 storaged 内以 KV 前缀扫描实现（`src/storage/index/LookupProcessor.cpp` 的 `LookupProcessor` 构建 `IndexNode` 执行树）；全文索引则旁路到 Elasticsearch（`src/common/plugin/fulltext/elasticsearch/ESAdapter.cpp` 的 `ESAdapter`），由 `FulltextIndexScanExecutor` 把命中 VID 回填图查询。**这是 NebulaGraph 与「把所有索引都塞进同一引擎」的系统最大的结构差异**。

## 怎么实现的

**一条查询的实际路径**：graph.thrift 的 `GraphService` 收到请求 → `QueryEngine::execute` 构造 `RequestContext` 与 `QueryContext` → `QueryInstance::validateAndOptimize` 调 `GQLParser::parse` 得到 `Sentence` 树 → `Validator::validate` 做语义校验 → `Optimizer::findBestPlan` 在等价组上找最低成本计划 → `AsyncMsgNotifyBasedScheduler` 驱动执行器 → `GetNeighborsExecutor` 等通过 `StorageClient` 发 RPC。storage 侧 `GetNeighborsProcessor::process` 构建表达式上下文并扫描点边，结果按 `ExecutionResponse` 回填。

**写入路径**：`AddEdgesProcessor` 在 `doProcessWithIndex` 中先写 `edgeIndexKeys` 索引项、再用 `modifyOperationKey` / `deleteOperationKey` 写操作键，最后 `Part::asyncAppendBatch` 把一批 KV 变更交给 Raft；`RaftPart::appendLogAsync` 经 `Host::sendAppendLogRequest` 复制到多数派，`commitLogs` 后应用到 RocksDB。

**关键源码约束**：`GQLParser::parse` 在 `GQLParser.h` 中检查 `FLAGS_max_allowed_query_size`，超长查询直接返回 `Status::SyntaxError`；`GraphSessionManager::reclaimExpiredSessions` 周期性回收过期 session；`SchemaManager::getSpaceVidLen` 决定 VID 长度，`NebulaKeyUtils::isValidVidLen` 在写入前校验。

## 关键取舍

**源码事实：** `src/kvstore/NebulaStore.cpp` 默认 `engine_type = "rocksdb"`，但 KV 引擎被抽象为 `KVEngine.h`，`Part.cpp` 通过 `asyncPut` / `asyncMultiPut` 等统一接口访问；`src/kvstore/wal/FileBasedWal.cpp` 定义 `wal_file_size` 默认 16MB、`wal_buffer_size` 默认 8MB；`src/kvstore/raftex/RaftPart.cpp` 定义 `max_batch_size` 为 256 条日志一批，`host` 端 `max_outstanding_requests` 默认 1024；`src/graph/optimizer/Optimizer.cpp` 有 `max_plan_depth` 默认 512 的规划树深度护栏。

**架构推论：** 存算分离让 graphd 可任意水平扩缩，代价是每次邻边访问都要跨网络——**计算下推到存储侧是必然选择**，`GetNeighborsProcessor` 里构建 `TagContext` / `EdgeContext` 正是把过滤与投影下推。

**架构推论：** 分区是复制与调度的基本单位，`Part` 同时是 Raft 状态机与 KV 分区的载体——**一致性边界与数据分片边界重合**，简化了故障切换。

**架构推论：** 全文索引交给 ES 让文本检索能力成熟，但引入第二个分布式系统与双写一致性问题——`RebuildFTIndexTask` 与 listener 机制就是为了弥补这条裂缝。

**而有一处主核明显更强：** 主核 `engine/db/` 是单进程多模态内核，catalog / WAL / MVCC / B-tree 共享一套 buffer pool 与事务边界，schema 变更与数据写入在同一事务内可见；NebulaGraph 的 schema 在 metad、图数据在 storaged、全文索引在 ES，跨三个组件的一致性只能靠异步协议与重建任务逼近。对 agent 工程而言，**能力边界越分散，越需要显式的版本与协调协议**。

## 源码落点

| 路径 | 作用 |
|---|---|
| `src/parser`、`src/graph` | nGQL 语法树、计划、优化与执行 |
| `src/storage`、`src/codec` | 存储侧处理器与行编解码 |
| `src/kvstore`、`src/kvstore/raftex`、`src/kvstore/wal` | 分区、Raft 复制与 WAL |
| `src/meta`、`src/common/meta` | 元服务与 schema 抽象 |
| `src/interface` | 五个 Thrift 协议定义 |
| `src/common/utils` | 点边/索引/操作键的编码工具 |

## 参考

- [NebulaGraph 官方仓库](https://github.com/vesoft-inc/nebula)
- [NebulaGraph 架构文档](https://docs.nebula-graph.io/master/1.introduction/3.nebula-graph-architecture/)
- [NebulaGraph Raft 与存储设计](https://nebula-graph.io/posts/nebula-graph-storage-design/)

## 与主核 / AI 的关系

主核 `engine/db/` 是 PostgreSQL 风格的多模态内核：catalog 管 DDL、WAL 与 MVCC 提供事务语义、B-tree 与 graph modality 共用 buffer pool。NebulaGraph 走的是另一条路——**用分布式协议换取水平扩展，用组件拆分换取独立演进**。

**第一，schema 的位置决定一致性的范围。** 主核的 catalog 与数据同处一个事务边界；NebulaGraph 的 schema 在 metad，靠 `SchemaManager` 缓存下发，schema 变更与数据写入不是原子的。agent 系统的工具定义与执行结果如果分处不同存储，也会遇到同类问题。

**第二，WAL 的角色不同。** 主核 WAL 服务于崩溃恢复与复制；NebulaGraph 的 `FileBasedWal` 先服务 Raft 日志，再落到 RocksDB。agent 的「事件日志」若同时承担审计与重放，也要注意两者对顺序与保留期的要求不同。

**第三，多模态的接缝。** 主核 graph modality 与 B-tree 共享事务；NebulaGraph 的全文索引走 ES，只能靠 listener 与 rebuild 任务追平。agent 把向量检索、全文检索与图检索拼在一起时，同样要为「跨索引一致性」买单。

**第四，可验证性优先。** NebulaGraph 的每个机制都能在固定源码目录找到对应实现；agent 工程也应让每条能力有明确的代码锚点，便于审查与回放。

**第五，拆分不是免费的。** 三个进程、五种 Thrift 协议换来的是部署复杂度；agent 架构在拆服务之前应先问：单机事务能否覆盖需求。
