---
project: memgraph
feature: index-snapshot
title: 索引快照与异步发布
page_type: feature
schema_version: 1
refs:
  - path: src/storage/v2/indices/indices.hpp
    symbols: [Indices, UpdateOnAddLabel, UpdateOnSetProperty, MakeUpdater, RemoveObsoleteVertexEntries]
  - path: src/storage/v2/indices/text_index.hpp
    symbols: [TextIndex, TextIndexData, TextIndexActiveIndices, deferred_drop]
  - path: src/storage/v2/inmemory/label_property_index.hpp
    symbols: [InMemoryLabelPropertyIndex, CreateIndexOnePass, PopulateIndex, PublishIndex]
---
## 一句话职责

为 label、属性、文本、向量等索引维护「不可变快照 + 事务提交后发布」的更新路径，让读事务始终拿到一个稳定的索引视图，同时把重建/清理工作推迟到安全时机。

## 机制是什么

`src/storage/v2/indices/indices.hpp` 的 `Indices` 是索引集合的门面。它提供 `UpdateOnAddLabel(label, vertex, tx, mapper)`、`UpdateOnRemoveLabel`、`UpdateOnSetProperty(property, old, new, vertex, tx, ...)`、`UpdateOnEdgeCreation(...)` 等更新入口，以及 `MakeUpdater()` 返回一个 `ActiveIndicesUpdater`——注释说 GC 会调用 `RemoveObsoleteVertexEntries(storage, oldest_active_start_timestamp, token, ...)` 按「最老活跃事务开始时间戳」清理陈旧条目。也就是说索引条目带时间戳，清理以全局最老快照为界。

`TextIndex` 展示了不可变快照模式。`TextIndexData` 持有 `mgcxx::text_search::Context`、`LabelId scope`、`std::vector<PropertyId> properties` 与 `write_mutex`（注释：读不需要锁，因为 IndexReader/IndexWriter 独立）。它有 `bool deferred_drop{false}`，注释说明由 `DropIndex` 设置，让 context 在最后一个引用释放前保持有效——析构时才调用 `drop_index` 清理 tantivy 索引。`TextIndex::GetActiveIndices()` 返回 `std::make_shared<ActiveIndices>(index_)`，而 `ActiveIndices` 持有 `std::shared_ptr<IndexContainer const>`；`CreateIndex` 的注释明确：发布由调用方通过 `PublishActiveIndices` 完成，通常经由 `Transaction::commit_callbacks_` 延迟到 DDL 事务提交后才可见。

`InMemoryLabelPropertyIndex` 则展示了物理布局：`BasicEntry<Order, N>` 存 `IndexOrderedValues<N> values`、`Vertex *vertex`、`uint64_t timestamp`；`operator<=>` 对 DESC 只翻转 values 比较，vertex 与 timestamp 保持同序——注释说这是「for MVCC correctness」。`IndexPtrVariant<Order>` 按组合属性个数选择 array 支撑的固定 arity（1、2）或 vector 支撑的 `dynamic_extent`，arity 在创建时固定。`IndividualIndex::Publish(commit_timestamp, gauge)` 把新索引以提交时间戳发布。

## 怎么实现的

索引创建分阶段：`CreateIndexOnePass(label, properties, ...)`、`PopulateIndex(label, properties, vertices, ...)`、`RegisterIndex(...)`、`PublishIndex(label, properties, commit_timestamp, ...)`。注释解释了用途：先单遍扫描填数据，再用 `PublishIndex` 带提交时间戳把快照挂到 active indices 上。这个顺序保证事务看到的是「已提交且有完整数据」的索引，而不是半建状态。

`UpdateOnSetProperty` 接受旧值与新值，说明索引更新可以做成增量而不是全量重建；`TextIndexActiveIndices` 接口把 `UpdateOnAddLabel` / `UpdateOnRemoveLabel` / `UpdateOnSetProperty` / `RemoveNode` / `Search` / `Aggregate` / `ApplyTrackedChanges` 统一成虚函数，让事务只依赖抽象接口，不依赖具体索引实现。

`TextIndex` 与 `TextEdgeIndex` 的 TODO 注释坦承两者「~95% structurally identical」，CRTP/模板基类抽取被推迟；这是有意的技术债声明，而不是疏忽。GC 侧的 `RemoveObsoleteEntries` 与 `deferred_drop` 一起构成生命周期管理：读事务持有的快照引用会延长索引对象的存活，直到最老事务结束。

## 关键取舍

**源码事实：** `deferred_drop` 让删除的索引在最后一个快照引用释放后才清理；`BasicEntry` 的 DESC 排序只翻转 values 而保留 vertex/timestamp 次序；索引发布走提交回调。

**架构推论：**

- 不可变快照 + shared_ptr 让读路径无锁，写路径用独立 mutex，读写互不阻塞。
- 按最老活跃事务时间戳清理，是「快照可见性」在存储层的直接落地，避免回收仍被引用的版本。
- 固定 arity 用 array 内联，动态 arity 退化到 vector，兼顾常见小组合的性能与任意组合的灵活性。
- 提交后才发布索引，避免 DDL 事务回滚后留下半建索引。
- 文本/边文本索引的重复实现被显式标注为待重构，便于读者判断这是已知债务。

**而有一处主核明显更强：** `engine/db/` 的 `catalog/` 把索引、表、约束都作为目录版本的一部分统一发布，任何 DDL 都只改目录版本；Memgraph 的索引发布分散在 `Indices`、`TextIndex`、`InMemoryLabelPropertyIndex` 等多处回调里，agent 要同时追踪多个发布点，主核的单一目录版本更易推理。

## 源码落点

- `src/storage/v2/indices/indices.hpp`：`Indices` 更新入口、`MakeUpdater`、GC 清理与索引统计接口。
- `src/storage/v2/indices/text_index.hpp`：`TextIndexData`、`deferred_drop`、`TextIndexActiveIndices` 与提交回调发布注释。
- `src/storage/v2/inmemory/label_property_index.hpp`：`BasicEntry` 排序、`IndexPtrVariant`、`CreateIndexOnePass` / `PopulateIndex` / `PublishIndex`。
- `src/storage/v2/indices/active_indices.hpp`：事务读取的活动索引快照抽象。

## 参考

- [Memgraph 索引文档](https://memgraph.com/docs/querying/indexing)
- [Copy-on-write 数据结构说明](https://en.wikipedia.org/wiki/Copy-on-write)

## 与主核 / AI 的关系

1. **不可变快照优于原地更新**：读事务拿 shared_ptr 快照、写路径单独加锁；agent 维护共享配置时应发布新版本对象，而不是原地改字段。
2. **删除要延迟到引用释放**：`deferred_drop` 是经典安全删除模式；agent 关闭连接/释放资源时也应等最后一个使用者退出再真正销毁。
3. **清理以最老活跃事务为界**：`RemoveObsoleteVertexEntries` 用 oldest_active_start_timestamp；agent 做缓存淘汰时要考虑最慢消费者，避免淘汰仍被读取的条目。
4. **先建后发布**：`PopulateIndex` 完成后才 `PublishIndex`，避免半建状态被看到；agent 装配复杂对象时应先在私有状态构建，最后一步原子发布。
5. **对照 `engine/db/`**：主核用 catalog 版本统一发布所有对象，Memgraph 分散在多个索引类的回调里；agent 若改造索引，务必同时检查每一处发布点，避免漏掉某个索引类型。
