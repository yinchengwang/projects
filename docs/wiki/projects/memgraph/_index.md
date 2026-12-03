---
project: memgraph
page_type: overview
display_name: Memgraph
repo: https://github.com/memgraph/memgraph
license: NOASSERTION
language: C++
stars: 4668
stars_as_of: 2026-11-23
schema_version: 1
refs:
  - path: src/memgraph.cpp
    symbols: [main]
  - path: src/storage/v2/storage.hpp
    symbols: [Storage]
---

## 一句话职责

Memgraph 是一个面向 Cypher 的内存图数据库：把 openCypher 文本编译成算子树，在带 MVCC 的顶点/边/属性图上执行，并可选地把每个事务的 delta 写入 WAL、流式复制到副本。

## 机制是什么

这十篇按「查询前端 → 优化与计划 → 存储与事务 → 持久化与索引 → 协议与集成」五组展开，每组两篇。真实机制集中在 `src/`：查询前端与解释器在 `src/query`（约 9.6 万行），图存储与 MVCC 在 `src/storage/v2`（约 6.7 万行），等价图优化器在 `src/query/plan_v2` 与 `src/planner`（C++ 模块接口），Bolt 协议在 `src/communication/bolt`，图算法模块在 `src/mage`，Kafka 流消费在 `src/integrations/kafka`。

## 怎么实现的

各篇的 `refs` 都指向仓库内真实文件，并按词边界正则逐符号验证。解析入口 `src/query/frontend/opencypher/parser.hpp` 用两阶段 SLL/LL；存储核心 `src/storage/v2/vertex.hpp` 用固定 80 字节布局加 delta 链；可见性由 `src/storage/v2/mvcc.hpp` 的 `ApplyDeltasForRead` 判定；持久化由 `src/storage/v2/durability/wal.hpp` 的 `WalFile` 完成；客户端接入由 `src/communication/bolt/v1/session.hpp` 的 `Session` 状态机驱动。

## 关键取舍

**源码事实：** 索引更新通过 `MakeUpdater()` 生成受事务控制的更新器，并在 `PublishIndex` 里带提交时间戳发布，而不是就地改写正在被读的结构；`TextIndexData` 还带有 `deferred_drop` 标志，把销毁推迟到最后一个快照引用释放。

**架构推论：**

- 内存优先换取遍历延迟，代价是必须靠 delta 链和 GC 管理版本生命周期。
- 计划缓存与 AST 缓存分开，且以文本而非哈希单独作为键，明确规避哈希碰撞误命中。
- WAL 头里预留 summary 区并在 `FinalizeWal` 回填，把「文件已包含哪些事务」与逐条 delta 解析解耦。
- 协议层把分块编解码与状态机分开，便于在不碰查询语义的前提下支持多版本 Bolt。
- 图算法放在可加载模块（MAGE）里，避免把 PageRank 等算法固化进内核。

**而有一处主核明显更强：** `engine/db/` 的 catalog 把 `catalog / WAL / MVCC / graph modality` 明确分层，Memgraph 的 schema 信息由 `SharedSchemaTracking` 与元数据 delta 分散维护，主核在「一个目录对象统一描述所有模态对象」这一点上更整齐。

## 源码落点

- `src/query/`：Cypher 前端、解释器、物理算子与执行上下文。
- `src/query/plan_v2/` 与 `src/planner/`：e-graph 重写与代价抽取。
- `src/storage/v2/`：内存布局、MVCC、索引、WAL、复制与快照。
- `src/communication/bolt/`：Bolt 状态机、分块编解码与值转换。
- `src/mage/`、`src/query/procedure/`、`src/integrations/`：图算法、模块加载与流消费。

## 参考

- [Memgraph 官方文档](https://memgraph.com/docs)
- [Memgraph GitHub 仓库](https://github.com/memgraph/memgraph)
- [openCypher 项目](https://opencypher.org)

## 与主核 / AI 的关系

对照 `engine/db/`（PostgreSQL 风格多模态内核），给 agent 五条工程启示：

1. 把「解析 / 计划 / 执行」的边界画在目录上：`src/query/frontend`、`src/query/plan_v2`、`src/query/interpret` 三者职责互不串味，agent 改一处时不会误伤另两处。
2. 版本链要显式：`ApplyDeltasForRead` 的隔离级别分支告诉我们，agent 不要假设「最新值就是可见值」，读路径必须带事务与视图参数。
3. 索引发布要走提交回调：主核的 catalog/WAL 分层也强调「变更在提交后才可见」，agent 设计异步任务时应把 eager mutation 与提交/回滚回调成对登记。
4. 协议适配与业务执行隔离：Bolt 状态机只做握手/鉴权/编解码，主核的 `spi` 层也是这种「薄适配」思路，agent 接入新协议时不应复制查询执行逻辑。
5. 把算法做成可加载模块：`src/mage` 里 PageRank/Louvain 与内核解耦，主核的 `modalities/graph` 也独立成层；agent 应优先扩展插件，而不是在热路径内核里堆叠算法。
