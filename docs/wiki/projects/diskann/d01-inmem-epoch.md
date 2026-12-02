---
project: diskann
feature: inmem-epoch
title: 内存索引与 epoch 回收
page_type: feature
schema_version: 1
refs:
  - path: diskann-inmem/src/lib.rs
    symbols: [Provider, Context, Strategy]
  - path: diskann-inmem/src/epoch.rs
    symbols: [Registry, ReadGuard, WriteGuard, Retire, try_advance]
  - path: diskann-inmem/src/repr/mod.rs
    symbols: [Representation, RepresentationConfig, retire, read_guard]
---
## 一句话职责

为内存 Vamana 索引提供并发安全的向量存储与邻接表表示，用 epoch-based reclamation 让读多写少场景下的读者无需加锁即可安全访问。

## 机制是什么

`diskann-inmem/src/lib.rs` 把核心导出收敛为 `Provider` / `Context` / `Strategy` 三件套，内部模块包括 `epoch`、`freelist`、`neighbors`、`prefetch`、`tag` 与 `repr` / `store`。`repr/mod.rs` 定义 `Representation` trait：一个内存图表示「拥有邻接表与向量数据」，用 `0..id_limit()` 的 u32 ID 索引、`capacity()` 个可写槽位。方法包含 `retire(i)`（ retired ID 最终会被回收复用）、`is_readable(i)`、`read_guard()`（防止 ID 被回收的读保护）。`RepresentationConfig` 把大结构的分配推迟到 `build()`——**`Provider::new` 可以先构造再分配**，服务于「先建索引对象后加载数据」的流程。

`epoch.rs` 的模块文档用整段解释 epoch-based reclamation（EBR）要解决的问题：读者要能以「只产生 CPU cache 读流量」的方式问「我能安全读这份数据吗」，而写者要知道何时可以安全覆写。EBR 把「退休（retire）」与「回收（reclaim）」分开：retire 只是让新读者不再通过安全检查，已通过检查的旧读者可能还在访问；用单调递增的 epoch 证明安全——**若条目在 epoch N 被退休，只有所有读者都进入 N+1 或更高时才能回收**。文档坦承后果：「misbehaving (e.g. long-lived) readers can delay reclamation indefinitely」。

## 怎么实现的

原语分工明确：`Registry::read_guard` / `write_guard` 返回 `ReadGuard` / `WriteGuard`，保护其创建 epoch 的数据；`Registry::retire` 返回 `Retire`，通过它退休的条目会缓冲到「所有可能观察到它的 guard 都被销毁」；`Registry::try_advance` 成功后返回 `Drain`，调用方处理可回收条目。文档还说明 `ReadGuard::share` 像 `Arc` 一样可原子引用计数共享，但「reference count lives inside the Registry」「does not require an initial allocation」——**热路径上共享读保护不触发堆分配**。`RegistryHandle::assert_guard_belongs` 可校验 guard 是否属于同一 registry。

`Worker Exclusion` 提供 `try_exclude_workers` / `try_exclude_writers`：等待当前某类 worker 完成并阻塞新注册，用于需要一致性快照的场景。文档明确这只是等待/阻塞机制，「It's the responsibility of the user of the Registry to register read-only workers and writers in a way that takes advantage of this functionality」——**原语不替调用方保证正确性**。retired payload 固定为 u32 ID（通常解释为外部存储下标），不是通用 deferred-drop EBR——这是针对向量索引场景的刻意窄化。

起始点位置也有讲究：`repr/mod.rs` 内部文档说「By default, start points get located at the beginning of the physical slot space」，序列化后可紧凑重载或带插入余量重载，起点仍在最前面，因此「internal edges do not need any processing to handle start point relocation」。

## 关键取舍

**源码事实：** `diskann-inmem/src/epoch.rs`（3149 行）模块文档逐字写「EBR solves this problem by separating when data is 'retired' versus 'reclaimed'」，并警告「misbehaving (e.g. long-lived) readers can delay reclamation indefinitely」。`repr/mod.rs`（334 行）的 `Representation` trait 要求 `retire(i)` / `is_readable(i)` / `read_guard()`，`RepresentationConfig::build()` 用于「defer allocation of large in-memory data structures」。内部文档说明起点默认位于物理槽空间开头，序列化重载时无需处理起点迁移。`ReadGuard::share` 的引用计数住在 Registry 里，不需初始分配。

**架构推论：** 「读无锁、写延迟回收」把读密集负载的同步成本压到接近零——代价是长事务会拖住回收，与 PG 的 VACUUM 长事务保留 dead tuple 同构。

**架构推论：** 「retired payload 固定 u32」牺牲通用性换取紧凑实现——ID 即外部存储下标，避免泛型 drop 的复杂性。

**架构推论：** 「起点固定在槽空间开头」让序列化/重载不需要改写边——把布局约束变成重载时的零成本。

**架构推论：** 「分配推迟到 build」让 Provider 可以先构造配置对象，再由调用方在合适时机承担大内存分配。

**而有一处主核明显更强：** PG 的 MVCC 有 `xmin/xmax` 与 `pg_stat_activity` 可见的事务快照，`VACUUM` 能报告 `dead tuples` 数量；DiskANN 的 EBR 只有进程内的 epoch 推进，没有任何系统级视图能回答「当前有多少 retired 条目未回收、谁阻塞了回收」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `diskann-inmem/src/lib.rs` | `Provider` | 详见正文分析 |
| `diskann-inmem/src/lib.rs` | `Context` | 详见正文分析 |
| `diskann-inmem/src/lib.rs` | `Strategy` | 详见正文分析 |
| `diskann-inmem/src/epoch.rs` | `Registry` | 详见正文分析 |
| `diskann-inmem/src/epoch.rs` | `ReadGuard` | 详见正文分析 |
| `diskann-inmem/src/epoch.rs` | `WriteGuard` | 详见正文分析 |
| `diskann-inmem/src/epoch.rs` | `Retire` | 详见正文分析 |
| `diskann-inmem/src/epoch.rs` | `try_advance` | 详见正文分析 |
| `diskann-inmem/src/repr/mod.rs` | `Representation` | 详见正文分析 |
| `diskann-inmem/src/repr/mod.rs` | `RepresentationConfig` | 详见正文分析 |
| `diskann-inmem/src/repr/mod.rs` | `retire` | 详见正文分析 |
| `diskann-inmem/src/repr/mod.rs` | `read_guard` | 详见正文分析 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)
- [DiskANN 项目 Wiki（论文与机制总览）](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)
- [DiskANN 论文（NeurIPS 2019）](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)

## 与主核 / AI 的关系

内存索引与 epoch-based reclamation 同主核（多模态数据库内核 `engine/db/`）的 MVCC 与 VACUUM 在「并发读者与回收者如何共存」上是经典同构问题，差距在系统级可见性。

**其一，EBR vs MVCC 快照。** `Registry::read_guard` 保护创建 epoch 的数据，对应 PG 的 MVCC snapshot 与 `xmin/xmax` 可见性判断——**「读者看到的是某个时间点的稳定视图」**。PG 的 `pg_stat_activity` 能看到活跃快照，DiskANN 的 epoch 只活在 Registry 内。

**其二，retire/reclaim 分离 vs VACUUM。** `Registry::retire` 让新读者不再访问，`try_advance` 才真正回收，对应 PG 的 tuple 死标记与 VACUUM 回收——**「标记删除与物理回收必须分离」**。PG 能报告 dead tuples 数，DiskANN 无。

**其三，长读者阻塞 vs 长事务。** 文档警告「misbehaving readers can delay reclamation indefinitely」，对应 PG 的长事务阻止 VACUUM 回收 dead tuples（`pg_stat_activity` 的 `xact_start` 可查）——**「读事务寿命决定回收延迟」**。

**其四，ReadGuard::share vs PinBuffer。** `share` 的引用计数住在 Registry、无初始分配，对应 PG BufferPool 的 pin/unpin 计数——**「共享读保护要避免每次分配」**。

**其五，起点固定 vs 系统目录固定入口。** 起点位于槽空间开头、重载不改写边，对应 PG 的 `pg_class` 中 relfilenode 稳定——**「固定入口简化重定位」**。

**而有一处主核明显更强：**「MVCC 状态与回收进度可查询」。PG 的 `pg_stat_activity`、`pg_stat_progress_vacuum`、`pg_locks` 共同回答「谁持有旧快照、回收到哪、谁在等」；DiskANN 的 EBR 只有进程内 epoch，无法从外部诊断回收阻塞。

对 agent 的启示有五条。其一，**「读写并发用 epoch 分离」**：读密集检索避免加读锁。其二，**「删除分两阶段」**：标记与回收分离。其三，**「长读要有限制」**：agent 的长时间检索不能无限拖住回收。其四，**「共享读保护要零分配」**：热路径用原子引用计数。其五，**「回收状态要可观测」**：agent 记忆系统的"哪些向量可回收"必须能回答。
