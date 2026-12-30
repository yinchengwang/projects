---
project: hnswlib
page_type: overview
display_name: hnswlib
repo: https://github.com/nmslib/hnswlib
license: Apache-2.0
language: C++
stars: 6000
stars_as_of: 2026-12-30
schema_version: 1
refs:
  - path: hnswlib/hnswalg.h
    symbols: [HierarchicalNSW, addPoint]
---

## 一句话职责

hnswlib 是 HNSW 近似最近邻索引的 C++ 实现（单头文件 `hnswalg.h`），用分层邻近图做向量检索。

## 机制是什么

本库的机制页从**分层图**开始：第 0 层是一整块按点定长切分的内存（链接 + 向量 + label），高层链接逐点按需分配；新点层数由 `getRandomLevel` 抽指数分布给出，`mutuallyConnectNewElement` 把选中邻居双向连上。

## 怎么实现的

- [a01 SpaceInterface 的三函数契约](a01-space-interface.md)：距离定义与图算法分开。
- [f01 分层图](f01-hnsw-layered-graph.md)：内存布局、`getRandomLevel`、`searchBaseLayer`、`getNeighborsByHeuristic2`、`mutuallyConnectNewElement`。

## 关键取舍

- **写小页**：每次只讲清一个机制单元。
- **可执行的门禁**：字数、结构、引用、图与清单都由脚本逐条校验。

## 源码落点

- `hnswlib/hnswalg.h`、`hnswlib/visited_list_pool.h`。

## 参考

- [hnswlib 源码仓库](https://github.com/nmslib/hnswlib)
- [hnswlib README](https://github.com/nmslib/hnswlib/blob/master/README.md)

## 与主核 / AI 的关系

分层图的存储布局（热路径整块连续、冷数据按需分配）与「第 0 层 2M、高层 M」的边数约定，是向量索引在工程上可直接照搬的两处设计。
