---
project: nebula
feature: fulltext-index
title: 全文索引的 Elasticsearch 旁路
page_type: feature
schema_version: 1
refs:
  - path: src/graph/executor/query/FulltextIndexScanExecutor.cpp
    symbols: [FulltextIndexScanExecutor, execute, getESAdapter, accessFulltextIndex, ESQueryResult]
  - path: src/common/plugin/fulltext/elasticsearch/ESAdapter.cpp
    symbols: [ESAdapter, ESQueryResult, ESBulk, createIndex]
  - path: src/storage/index/LookupProcessor.cpp
    symbols: [LookupProcessor, process, doProcess, buildPlan, printPlan]
---

## 一句话职责

把 nGQL 的文本搜索谓词路由到 Elasticsearch，取回命中 VID/边键后回填图查询结果，与普通属性索引形成互补。

## 机制是什么

**NebulaGraph 有两类索引**。内建属性索引在 storaged 内以 KV 前缀扫描实现（`src/storage/index/LookupProcessor.cpp` 的 `LookupProcessor` 构建 `IndexNode` 执行树）；全文索引则交给外部 Elasticsearch：`src/common/plugin/fulltext/elasticsearch/ESAdapter.cpp` 实现 `ESAdapter` / `ESBulk` / `ESQueryResult`，`src/graph/util/FTIndexUtils.cpp` 提供 `getESAdapter` 与 `needTextSearch`。**这是架构上的关键分叉：文本检索能力借力成熟系统，代价是引入第二个分布式组件**。

**`FulltextIndexScanExecutor` 是查询侧入口**。`src/graph/executor/query/FulltextIndexScanExecutor.cpp` 的 `execute()` 先 `asNode<FulltextIndexScan>(node())` 拿到计划节点，调用 `getESAdapter(qctx_->getMetaClient())` 从 metad 获取 ES 客户端配置，再由 `accessFulltextIndex(ftIndexScan->searchExpression())` 发起文本检索。返回的 `ESQueryResult` 包含命中项：`Item` 要么是点 VID + score，要么是 `(src, dst, rank) + score`。执行器据此构造 `DataSet edges({"id", kScore})` 或 `vertices({"id", kScore})`，用 `finish` 回填结果。**全文索引返回的是图元素的标识，不是最终属性**。

**`ESAdapter` 封装 ES 的索引与查询 API**。`src/common/plugin/fulltext/elasticsearch/ESAdapter.cpp` 定义 `createIndex`、`dropIndex`、`clearIndex` 等，用 `ESBulk::put` / `delete_` 批量写入或删除文档，失败时返回 `Status::Error(folly::toJson(resp))`。`ESAdapter::setClients` 支持多个 ES 客户端。`FTIndexUtils::needTextSearch(Expression*)` 判断表达式里是否含文本搜索谓词——**优化器据此决定是否生成 FulltextIndexScan 节点**。

**创建与重建走独立路径**。`src/graph/executor/maintain/FTIndexExecutor.cpp` 有 `CreateFTIndexExecutor` / `DropFTIndexExecutor` / `ShowFTIndexesExecutor`；`src/meta/processors/index/FTIndexProcessor.cpp` 在 metad 侧校验 tag/edge 与列类型；`src/storage/admin/RebuildFTIndexTask.cpp` 通过 listener 机制从 Raft 日志回放重建索引，日志里明确处理「listener not ready, may be starting or waiting snapshot」。**重建任务是双写一致性的补救通道**。

**普通索引作为对照**。`LookupProcessor::process` → `doProcess` → `buildPlan` 构建 `IndexNode` 树，`printPlan` 打印执行结构，`runInSingleThread` / `runInMultipleThread` 执行扫描。**属性索引是「图引擎内部的事」，全文索引是「跨系统的事」**——这条边界决定了两者的一致性模型完全不同。

## 怎么实现的

**查询流程**：计划阶段的规则（如 `PushLimitDownFulltextIndexScanRule`、`MergeLimitAndFulltextIndexScanRule`）把 LIMIT 下推到全文扫描 → 执行期 `FulltextIndexScanExecutor::execute` 取 ES adapter → `accessFulltextIndex` 把 `TextSearchExpression` 转成 ES query → ES 返回 `ESQueryResult` → 按 `isEdge()` 分支构造点或边的 DataSet → `finish` 输出。score 作为 `kScore` 列保留。

**写入流程**：图数据写入经 Raft 提交后，listener 把变更同步到 ES（`ESBulk::put` / `delete_`）；索引定义存 metad（`FTIndexProcessor`）；新索引或落后索引通过 `RebuildFTIndexTask` 从日志重建。**主存储与 ES 的一致性最终收敛，但不是同步原子**。

**结果回填**：全文索引只给出 VID 或边键，后续计划节点（如 `FetchVertices` / `GetEdges`）再按这些键取属性。`DataSet edges({"id", kScore})` 中 `id` 列是 `Edge` 对象，`edge.type = ftIndexScan->schemaId()`。**「先检索标识，再取属性」让全文索引与图遍历解耦**。

**配置来源**：`FTIndexUtils::getESAdapter` 从 `meta::MetaClient` 取 ES 连接信息，返回 `StatusOr<ESAdapter>`；没有配置时返回 `Status::SemanticError("No text search client found")`。**索引能力是可选的，没有 ES 时普通查询不受影响**。

## 关键取舍

**源码事实：** `FulltextIndexScanExecutor.cpp` 有 `execute`、`getESAdapter`、`accessFulltextIndex`、`ESQueryResult`，并按 `isEdge()` 构造 `DataSet edges({"id", kScore})` 或 `vertices`；`ESAdapter.cpp` 有 `ESAdapter`、`ESBulk::put` / `delete_`、`createIndex`、`dropIndex`；`FTIndexUtils.cpp` 有 `needTextSearch` 与 `getESAdapter`，后者报 `No text search client found`；`RebuildFTIndexTask.cpp` 处理 listener 未就绪与快照等待；`LookupProcessor.cpp` 有 `buildPlan`、`printPlan`、`doProcess`。

**架构推论：** 「全文交给 ES」让文本相关性评分与分词能力无需自研，但图写入与索引更新变成跨系统最终一致。

**架构推论：** 「检索只返回标识」让全文索引与图遍历解耦，代价是多一次属性读取——**用一跳换了解耦**。

**架构推论：** 「重建任务 + listener」是双写系统必备的自愈通道；没有它，索引落后无法恢复。

**架构推论：** 「可选能力」让无 ES 部署仍可运行，但规划阶段必须知道索引是否存在，否则执行期才失败会浪费一次查询。

**而有一处主核明显更强：** 主核 `engine/db/` 的 B-tree 与 graph modality 在同一事务边界内更新，索引与数据版本天然一致；NebulaGraph 的 ES 旁路只能靠 listener 与 rebuild 追平。对 agent 工程而言，**「检索索引与真相源之间的距离」决定了一致性故障的窗口大小**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/graph/executor/query/FulltextIndexScanExecutor.cpp` | `FulltextIndexScanExecutor` / `accessFulltextIndex` | 全文扫描执行与结果回填 |
| `src/common/plugin/fulltext/elasticsearch/ESAdapter.cpp` | `ESAdapter` / `ESBulk` | ES 索引与批量写入适配 |
| `src/storage/index/LookupProcessor.cpp` | `LookupProcessor` / `buildPlan` | 内建属性索引对照 |
| `src/graph/util/FTIndexUtils.cpp` | `getESAdapter` | ES 配置获取 |

## 参考

- [NebulaGraph 官方仓库](https://github.com/vesoft-inc/nebula)
- [NebulaGraph 全文索引文档](https://docs.nebula-graph.io/master/3.ngql-guide/14.native-index-statements/5.full-text-index/)
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)

## 与主核 / AI 的关系

主核 `engine/db/` 的 B-tree 索引与数据同进程更新；NebulaGraph 的全文索引走 ES 旁路，是「跨系统索引」的典型案例。

**第一，借力成熟检索系统有代价。** ES 提供分词与相关性评分，但引入双写与重建；agent 接入向量库/搜索引擎时也要为一致性设计补偿。

**第二，检索返回标识是好抽象。** `ESQueryResult` 只给 VID/边键，再由图查询取属性；agent 的检索工具最好返回稳定 ID，而不是把大段内容塞回上下文。

**第三，自愈通道必须有。** `RebuildFTIndexTask` 让落后索引可恢复；agent 的缓存与索引也要有可重放入口。

**第四，能力可选要早判定。** `needTextSearch` 在规划阶段判断，避免执行期才发现缺配置；agent 也应在计划阶段确认工具可用性。

**第五，主核的一致性更内建。** 主核 B-tree 与数据在同一事务内更新，ES 旁路只能最终一致；agent 拆分检索与真相源时，要明确「多久算最新」。
