---
project: dgraph
page_type: overview
display_name: Dgraph
repo: https://github.com/dgraph-io/dgraph
license: Apache-2.0
language: Go
stars: 21838
stars_as_of: 2026-11-22
refs:
  - path: dql/dql.go
    symbols: [ParseDQL]
  - path: query/query.go
    symbols: [ProcessGraph]
  - path: posting/list.go
    symbols: [NewList]
  - path: posting/oracle.go
    symbols: [Oracle]
  - path: worker/draft.go
    symbols: [applyCommitted]
  - path: schema/schema.go
    symbols: [State]
  - path: graphql/schema/schemagen.go
    symbols: [NewHandler]
---

## 一句话职责

Dgraph 是分布式图数据库：以谓词为中心的 posting list 存储、Raft 复制组、MVCC 事务与 DQL/GraphQL 双查询面共同构成水平可扩展的图数据系统。

## 机制是什么

Dgraph 的核心不是“把表换成边”，而是**把三元组的每个 (谓词, 值) 当作一个倒排键**。一条 N-Quads 写入经解析变成 `pb.DirectedEdge`，由 `x.DataKey(attr, uid)`、反向键、索引键等二进制键落进 Badger；每个键对应一条 `posting.List`，由不可变基线加按 commitTs 排序的增量层构成。查询时 `ProcessGraph` 把 DQL 查询树拆成任务下发到对应 group，取回 UID 矩阵的列式结果再求交/过滤/排序。这套“谓词分片 + 倒排列存”的设计使图遍历变成 posting list 的集合运算。

第二个独有面是**时间戳与共识的分工**。Zero 分配全局 startTs/commitTs 并管理 tablet→group 映射；alpha 的 `posting.Oracle` 负责本地待决事务、读等待与提交裁决；变更经 `node.proposeAndWait` 进入 Raft 日志，再由串行 `processApplyCh` 落到本地 Badger。于是事务的“全局顺序”与“本地应用”被清楚分开。

第三个独有面是**双查询前端**。DQL/GraphQL+- 经词法状态机与解析器生成查询树；GraphQL 层则把 SDL 补全成完整模式、生成谓词 schema，并把类型化查询/变更重写成 DQL AST。两条路径最终都汇入同一执行链，GraphQL 并没有另起一套存储语义。

本文库按经审阅的机制单元组织：**5 个机制领域、共 10 篇机制页**，每篇对应一个可独立理解、可独立验证的机制单元，而不是一个源文件。

## 怎么实现的

五组依次是：A 解析与规划、B 存储与索引、C 事务与共识、D Schema 与导入、E GraphQL 层。A 组从 DQL 词法状态机讲到 SubGraph 展开与递归/最短路径；B 组覆盖 posting list 分层、tokenizer 与键布局；C 组覆盖 Oracle 时间戳裁决与 Raft apply/WAL；D 组覆盖谓词 schema/类型与 upsert/N-Quads；E 组覆盖 GraphQL 模式生成与重写。每页的具体边界、实现路径与取舍以该页正文为准，本页只做导航。

## 机制导航（10 篇 / 5 组）

### A-解析与规划（2 篇）

| 页文件 | 标题 |
|---|---|
| [`a01-dql-lex-parse.md`](a01-dql-lex-parse.md) | DQL 词法状态机与查询解析 |
| [`a02-subgraph-join.md`](a02-subgraph-join.md) | SubGraph 展开、过滤与递归遍历 |

### B-存储与索引（2 篇）

| 页文件 | 标题 |
|---|---|
| [`b01-posting-list.md`](b01-posting-list.md) | Posting List 分层与倒排读取 |
| [`b02-tokenizer-index.md`](b02-tokenizer-index.md) | Tokenizer 谓词索引与键布局 |

### C-事务与共识（2 篇）

| 页文件 | 标题 |
|---|---|
| [`c01-oracle-txn.md`](c01-oracle-txn.md) | startTs/commitTs 与 Oracle 冲突裁决 |
| [`c02-raft-apply.md`](c02-raft-apply.md) | Raft 提案、Apply 通道与 WAL |

### D-Schema与导入（2 篇）

| 页文件 | 标题 |
|---|---|
| [`d01-schema-types.md`](d01-schema-types.md) | 谓词 Schema、类型与指令解析 |
| [`d02-upsert-nquads.md`](d02-upsert-nquads.md) | upsert 块与 N-Quads 边展开 |

### E-GraphQL层（2 篇）

| 页文件 | 标题 |
|---|---|
| [`e01-graphql-schema-gen.md`](e01-graphql-schema-gen.md) | GraphQL 模式生成与校验 |
| [`e02-graphql-rewrite.md`](e02-graphql-rewrite.md) | GraphQL 到 DQL 的查询与变更重写 |

## 关键取舍

Dgraph 用“谓词分片 + 倒排列存”换水平扩展与图遍历效率，代价是查询规划要处理大量 UID 矩阵与集合运算；用 Zero 集中分配时间戳换全局顺序，代价是写路径要跨网络等待；用 DQL/GraphQL 双前端覆盖灵活查询与类型化开发，代价是要维护两条语义一致的重写链。相比主核的单机多模态内核，Dgraph 的分布式一致性机制更复杂，但单机低延迟与小部署并不占优。

## 源码落点

| 路径 | 符号 | 对应职责 |
|---|---|---|
| `dql/dql.go` | `ParseDQL` | DQL 入口分流 |
| `query/query.go` | `ProcessGraph` | 查询任务分派 |
| `posting/list.go` | `NewList` | 倒排列表分层 |
| `posting/oracle.go` | `Oracle` | 事务时间戳状态机 |
| `worker/draft.go` | `applyCommitted` | Raft apply 分派 |
| `schema/schema.go` | `State` | 内存 schema 状态 |
| `graphql/schema/schemagen.go` | `NewHandler` | GraphQL 模式生成 |

## 参考

- [Dgraph 官方文档](https://dgraph.io/docs/)
- [Dgraph GitHub 仓库](https://github.com/dgraph-io/dgraph)
- [Dgraph 设计文档](https://dgraph.io/docs/design/)
- [Badger 设计文档](https://github.com/dgraph-io/badger/blob/master/docs.md)

## 与主核 / AI 的关系

`engine/db/` 是单机多模态内核：catalog、WAL、MVCC、graph modality、B-tree 各自成层，依赖方向由 `tools/check_deps.sh` 强制；Dgraph 则围绕分布式共识与谓词倒排组织，层次跨包且大量逻辑依赖全局状态。主核的“分层门禁 + 显式 xid”对 agent 做局部改动更友好；Dgraph 的价值在于展示如何把图查询、事务与共识组合成可扩展系统。

给 agent 的启示：

1. 把“全局顺序”与“本地应用”分开设计，能同时获得一致性与实现简洁。
2. 图查询可落到集合运算上，但要把 UID 矩阵与过滤语义收敛到单一执行入口。
3. 双前端必须共享同一底层语义，否则会埋下两种查询行为不一致的隐患。
4. 时间戳裁决、apply、索引重建要明确异步边界，避免把重活塞进提交路径。
5. 对照主核：分层门禁与显式事务标识是降低 AI 维护成本的有效约束。
