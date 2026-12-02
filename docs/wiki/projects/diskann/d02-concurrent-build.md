---
project: diskann
feature: concurrent-build
title: 并发批量插入与删除
page_type: feature
schema_version: 1
refs:
  - path: diskann/src/graph/index.rs
    symbols: [DiskANNIndex, multi_insert, max_minibatch_par, DynamicBalancer, InplaceDeleteMethod, ConsolidateKind]
  - path: diskann/src/graph/glue.rs
    symbols: [SearchStrategy, InsertStrategy, PruneStrategy, SearchAccessor, PruneAccessor, InplaceDeleteStrategy]
  - path: diskann/src/provider.rs
    symbols: [DataProvider, SetElement, Delete, HasId, ExecutionContext]
---
## 一句话职责

用三阶段并发 multi-insert、动态负载均衡与原地删除实现实时图更新，无需全局重建或合并。

## 机制是什么

`diskann/src/graph/index.rs` 的 `DiskANNIndex::multi_insert` 文档把批量插入拆成三阶段：(1) Set Elements，(2) Candidate Generation，(3) graph update。第一阶段并行把外部 ID 写进 `DataProvider` 并收集内部 ID；第二阶段做图搜索 + 剪枝，若 `intra_batch_candidates` 非零则先把批内候选加进来；第三阶段聚合反向边、更新图、必要时二次剪枝。注释明确「This phase is partitioned so each parallel task updates a disjoint set of elements」——**并发写的不相交分区是正确性的关键**。

两个并发旋钮：`max_minibatch_par` 限制同时 spawns 的任务数（「puts an upper bound on the extracted parallelism」），超过该数的向量会被切成多轮；`intra_batch_candidates` 控制批内候选数。文档给了极实用的经验：批大或 Self-similarity 高时设成 32 左右；设 0 时若「unique back edge sources 少于 batch size 的 8 倍」仍会启用 bootstrap——「8」是为初始建图阶段挑的启发式阈值。

删除走 **`inplace_delete`**：文档注释说它「deletes a vertex without needing to loop over the entire graph to find its out-neighbors」，需配合后台 `drop_deleted_neighbors` 使用，并给出论文链接 `https://arxiv.org/abs/2502.13826`（IP-DiskANN）。`ConsolidateKind` / `InplaceDeleteMethod` 提供策略选择，`consolidate_vector` 做后续整理。**这套设计直接对应 README 里「no merges, rebuilds, patches needed」的承诺**。

## 怎么实现的

`multi_insert` 的具体步骤：先算 `num_tasks = config.max_minibatch_par()`；`set_elements(context, &vectors, &ids, num_tasks)` 并行写入并返回 guards；用 `DynamicBalancer::new(guards.iter().map(|g| g.id()))` 动态分配任务（注释说单项处理耗时数百微秒，远大于原子自增的同步开销）；然后 `num_tasks.get() - 1` 个任务通过 `tokio::spawn` 后台跑，最后一个任务在当前线程执行——**减少一次任务切换**。在每个任务里完成候选生成与图更新，`Arc<DynamicBalancer>` 让空闲任务动态偷取剩余工作，避免静态切分导致的长尾。

`graph/glue.rs` 的模块文档解释策略体系：`SearchStrategy` 构造 `SearchAccessor` → 贪心搜索 → `SearchPostProcess` 级联后处理；`InsertStrategy` 先 `SetElement` 再做图搜索，剪枝委托给 `PruneStrategy`；`InplaceDeleteStrategy` 同构。注释坦言「The relationship between strategies and indexing algorithms can feel like having 'action at a distance'」——用 trait 把算法骨架和 provider 具体实现解耦，代价是间接性。

`provider.rs` 定义 `DataProvider` 与相关 trait：`SetElement` 负责分配内部 ID（可返回 guard 通知失败以便自动清理映射）；`Delete` 区分软删除（外部 ID 标记删除但内部 ID 仍可达）与硬删除（release）；`ExecutionContext::wrap_spawn` 让 provider 在 tokio spawn 前嵌套 future（如插入性能追踪），默认恒等。**上下文透传让存储层能注入观测而不改算法代码**。

## 关键取舍

**源码事实：** `diskann/src/graph/index.rs`（2729 行）的 `multi_insert` 文档逐字写三阶段「Set Elements, Candidate Generation, and graph update」，并说明「each parallel task updates a disjoint set of elements」。`inplace_delete` 注释写「without needing to loop over the entire graph to find its out-neighbors」，建议配合 `drop_deleted_neighbors` 后台运行，引用 IP-DiskANN 论文。实现用 `DynamicBalancer` 与 `num_tasks.get() - 1` 个后台任务 + 本地最后一个任务。`glue.rs`（1191 行）承认策略与算法的关系「can feel like having 'action at a distance'」。`provider.rs`（702 行）区分 soft/hard deletion，`ExecutionContext::wrap_spawn` 默认恒等。

**架构推论：** 「不相交分区 + 动态均衡」同时保证并发正确性与负载均衡——比静态 hash 分区更能吸收偏斜。

**架构推论：** 「原地删除 + 后台清理」把删除从 O(全图扫描) 降为局部边修补，是长期更新流下召回稳定的前提。

**架构推论：** 「策略 trait 间接层」让同一算法跑在内存 / SSD / BfTree provider 上——通用性的代价是可读性下降。

**架构推论：** 「guard 自动清理映射」把失败回滚责任下放到 provider，算法层只处理成功路径。

**而有一处主核明显更强：** PG 的 `pg_locks` 展示每事务的锁模式与等待关系，`pg_stat_activity.wait_event_type` 给出等待类型；DiskANN 的并发冲突只靠不相交分区与 epoch 保护规避，没有可查询的锁/等待视图，也没有死锁检测——出问题时只能靠日志推断。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `diskann/src/graph/index.rs` | `DiskANNIndex` | 详见正文分析 |
| `diskann/src/graph/index.rs` | `multi_insert` | 详见正文分析 |
| `diskann/src/graph/index.rs` | `max_minibatch_par` | 详见正文分析 |
| `diskann/src/graph/index.rs` | `DynamicBalancer` | 详见正文分析 |
| `diskann/src/graph/index.rs` | `InplaceDeleteMethod` | 详见正文分析 |
| `diskann/src/graph/index.rs` | `ConsolidateKind` | 详见正文分析 |
| `diskann/src/graph/glue.rs` | `SearchStrategy` | 详见正文分析 |
| `diskann/src/graph/glue.rs` | `InsertStrategy` | 详见正文分析 |
| `diskann/src/graph/glue.rs` | `PruneStrategy` | 详见正文分析 |
| `diskann/src/graph/glue.rs` | `SearchAccessor` | 详见正文分析 |
| `diskann/src/graph/glue.rs` | `PruneAccessor` | 详见正文分析 |
| `diskann/src/graph/glue.rs` | `InplaceDeleteStrategy` | 详见正文分析 |
| `diskann/src/provider.rs` | `DataProvider` | 详见正文分析 |
| `diskann/src/provider.rs` | `SetElement` | 详见正文分析 |
| `diskann/src/provider.rs` | `Delete` | 详见正文分析 |
| `diskann/src/provider.rs` | `HasId` | 详见正文分析 |
| `diskann/src/provider.rs` | `ExecutionContext` | 详见正文分析 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)
- [DiskANN 项目 Wiki（论文与机制总览）](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)
- [DiskANN 论文（NeurIPS 2019）](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)

## 与主核 / AI 的关系

并发批量插入与原地删除同主核（多模态数据库内核 `engine/db/`）的事务并发与 WAL 在「更新如何不破坏索引」上同构，但冲突可见性与回滚语义差距明显。

**其一，不相交分区 vs 行锁。** `multi_insert` 每个任务更新不相交元素集，对应 PG 的行级锁与 `pg_locks`——**「并发写要划分所有权」**。PG 的锁冲突可在 `pg_locks` / `pg_stat_activity.wait_event_type` 查看，DiskANN 靠分区规避、无冲突视图。

**其二，DynamicBalancer vs 并行 Hash Join。** 动态负载均衡把剩余工作分给空闲任务，对应 PG 并行查询的动态工作分配——**「静态切分会留长尾」**。`EXPLAIN ANALYZE` 能看到并行 worker 的实际行数，DiskANN 无。

**其三，SetElement guard vs 失败回滚。** provider 返回的 guard 在插入失败时通知清理 ID 映射，对应 PG 的事务回滚与 WAL undo——**「失败要能撤销部分写入」**。但 PG 有完整事务语义，DiskANN 文档坦言「errors encountered during tasks spawns are suppressed」，错误语义仍在修订。

**其四，inplace_delete vs MVCC 删除。** 原地删除只修补局部边、后台 `drop_deleted_neighbors` 清理，对应 PG 的 `DELETE` 标记 xmax + VACUUM 回收——**「删除是两阶段：逻辑标记 + 后台清理」**。PG 的 xmax 可查，DiskANN 的删除标记只在 provider 内。

**其五，策略 trait vs executor 节点。** `glue.rs` 的 Search/Insert/Prune strategy 对应 PG 的 executor 节点与 plan 节点——**「算法骨架与数据访问解耦」**，代价是「action at a distance」的可读性。

**而有一处主核明显更强：**「事务语义与冲突可见性」。PG 有 `BEGIN/COMMIT/ROLLBACK`、MVCC 快照、`pg_locks`、`pg_stat_activity.wait_event_type`，更新失败能精确回滚并向调用方报告；DiskANN 的并发插入明确说部分错误被抑制，且无锁/等待视图——这是主核在工程成熟度上的显著优势。

对 agent 的启示有五条。其一，**「并发写划分不相交所有权」**：避免锁冲突。其二，**「动态负载均衡」**：按任务实际耗时偷取工作。其三，**「失败要精确报告」**：抑制错误会摧毁 agent 的一致性判断。其四，**「删除分两阶段」**：逻辑删除 + 后台清理。其五，**「冲突与等待要可观测」**：agent 的并发记忆更新必须能诊断谁阻塞了谁。
