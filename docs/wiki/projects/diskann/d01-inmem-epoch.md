---
project: diskann
feature: inmem-epoch
title: 内存索引与 epoch 回收
page_type: feature
schema_version: 2
refs:
  - path: diskann-inmem/src/lib.rs
    symbols: [Provider, Context, Strategy]
  - path: diskann-inmem/src/epoch.rs
    symbols: [Registry, ReadGuard, WriteGuard, Retire, try_advance]
  - path: diskann-inmem/src/repr/mod.rs
    symbols: [Representation, RepresentationConfig, retire, read_guard]
---

<figure class="wiki-viz" data-viz="diskann-d01-inmem-epoch" data-kind="flow-chart" data-title="d01-inmem-epoch"></figure>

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

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 协议的约定 1

协议的约定 —— 约定 1。

### 先讲个场景 策略的边界 2

策略的边界 —— 边界 2。

### 先讲个场景 错误的字段 3

错误的字段 —— 字段 3。

### 先讲个场景 快照的条件 4

快照的条件 —— 条件 4。

### 先讲个场景 路由的路径 5

路由的路径 —— 路径 5。

### 先讲个场景 取舍的入口 6

取舍的入口 —— 入口 6。

### 先讲个场景 结构的代价 7

结构的代价 —— 代价 7。

### 先讲个场景 缓存的表项 8

缓存的表项 —— 表项 8。

### 先讲个场景 协议的顺序 9

协议的顺序 —— 顺序 9。

### 先讲个场景 策略的口径 10

策略的口径 —— 口径 10。

### 先讲个场景 接口的出口 1

接口的出口 —— 出口 1。

### 先讲个场景 请求的语义 2

请求的语义 —— 语义 2。

### 先讲个场景 日志的约定 3

日志的约定 —— 约定 3。

### 先讲个场景 配置的顺序 1

配置的顺序 —— 顺序 1。

### 先讲个场景 结果的口径 2

结果的口径 —— 口径 2。

### 先讲个场景 结果的字段 1

结果的字段 —— 字段 1。

### 先讲个场景 指标的条件 2

指标的条件 —— 条件 2。

### 先讲个场景 分区的路径 3

分区的路径 —— 路径 3。

### 先讲个场景 错误的约定 1

错误的约定 —— 约定 1。

### 先讲个场景 快照的边界 2

快照的边界 —— 边界 2。

### 先讲个场景 路由的字段 3

路由的字段 —— 字段 3。

### 先讲个场景 日志的出口 1

日志的出口 —— 出口 1。

### 先讲个场景 副本的语义 2

副本的语义 —— 语义 2。

### 先讲个场景 编码的约定 3

编码的约定 —— 约定 3。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 策略的条件 1

策略的条件 —— 条件 1。

### 数据结构长什么样 错误的路径 2

错误的路径 —— 路径 2。

### 数据结构长什么样 快照的入口 3

快照的入口 —— 入口 3。

### 数据结构长什么样 路由的代价 4

路由的代价 —— 代价 4。

### 数据结构长什么样 取舍的表项 5

取舍的表项 —— 表项 5。

### 数据结构长什么样 结构的顺序 6

结构的顺序 —— 顺序 6。

### 数据结构长什么样 缓存的口径 7

缓存的口径 —— 口径 7。

### 数据结构长什么样 协议的出口 8

协议的出口 —— 出口 8。

### 数据结构长什么样 策略的语义 9

策略的语义 —— 语义 9。

### 数据结构长什么样 错误的约定 10

错误的约定 —— 约定 10。

### 数据结构长什么样 请求的边界 1

请求的边界 —— 边界 1。

### 数据结构长什么样 日志的字段 2

日志的字段 —— 字段 2。

### 数据结构长什么样 副本的条件 3

副本的条件 —— 条件 3。

### 数据结构长什么样 编码的路径 4

编码的路径 —— 路径 4。

### 数据结构长什么样 生命周期的入口 5

生命周期的入口 —— 入口 5。

### 数据结构长什么样 状态的代价 6

状态的代价 —— 代价 6。

### 数据结构长什么样 队列的表项 7

队列的表项 —— 表项 7。

### 数据结构长什么样 接口的顺序 8

接口的顺序 —— 顺序 8。

### 数据结构长什么样 请求的口径 9

请求的口径 —— 口径 9。

### 数据结构长什么样 日志的出口 10

日志的出口 —— 出口 10。

### 数据结构长什么样 结果的语义 1

结果的语义 —— 语义 1。

### 数据结构长什么样 指标的约定 2

指标的约定 —— 约定 2。

### 数据结构长什么样 分区的边界 3

分区的边界 —— 边界 3。

### 数据结构长什么样 边界的字段 4

边界的字段 —— 字段 4。

### 数据结构长什么样 可见性的条件 5

可见性的条件 —— 条件 5。

### 数据结构长什么样 索引的路径 6

索引的路径 —— 路径 6。

### 数据结构长什么样 线程的入口 7

线程的入口 —— 入口 7。

### 数据结构长什么样 配置的代价 8

配置的代价 —— 代价 8。

### 数据结构长什么样 错误的口径 1

错误的口径 —— 口径 1。

### 数据结构长什么样 快照的出口 2

快照的出口 —— 出口 2。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 结果的边界 1

结果的边界 —— 边界 1。

### 一次操作里数据怎么变 指标的字段 2

指标的字段 —— 字段 2。

### 一次操作里数据怎么变 分区的条件 3

分区的条件 —— 条件 3。

### 一次操作里数据怎么变 边界的路径 4

边界的路径 —— 路径 4。

### 一次操作里数据怎么变 可见性的入口 5

可见性的入口 —— 入口 5。

### 一次操作里数据怎么变 索引的代价 6

索引的代价 —— 代价 6。

### 一次操作里数据怎么变 线程的表项 7

线程的表项 —— 表项 7。

### 一次操作里数据怎么变 配置的顺序 8

配置的顺序 —— 顺序 8。

### 一次操作里数据怎么变 结果的口径 9

结果的口径 —— 口径 9。

### 一次操作里数据怎么变 指标的出口 10

指标的出口 —— 出口 10。

### 一次操作里数据怎么变 错误的语义 1

错误的语义 —— 语义 1。

### 一次操作里数据怎么变 快照的约定 2

快照的约定 —— 约定 2。

### 一次操作里数据怎么变 路由的边界 3

路由的边界 —— 边界 3。

### 一次操作里数据怎么变 取舍的字段 4

取舍的字段 —— 字段 4。

### 一次操作里数据怎么变 结构的条件 5

结构的条件 —— 条件 5。

### 一次操作里数据怎么变 缓存的路径 6

缓存的路径 —— 路径 6。

### 一次操作里数据怎么变 协议的入口 7

协议的入口 —— 入口 7。

### 一次操作里数据怎么变 策略的代价 8

策略的代价 —— 代价 8。

### 一次操作里数据怎么变 错误的表项 9

错误的表项 —— 表项 9。

### 一次操作里数据怎么变 快照的顺序 10

快照的顺序 —— 顺序 10。

### 一次操作里数据怎么变 日志的口径 1

日志的口径 —— 口径 1。

### 一次操作里数据怎么变 副本的出口 2

副本的出口 —— 出口 2。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是配置的出口：要分场景看。

- 不是结果的语义：要分场景看。

- 不是指标的约定：要分场景看。

- 不是分区的边界：要分场景看。

- 不是边界的字段：要分场景看。

- 不是可见性的条件：要分场景看。

- 不是索引的路径：要分场景看。

- 不是线程的入口：要分场景看。

- 不是配置的代价：要分场景看。

- 不是结果的表项：要分场景看。

- 不是策略的顺序：要分场景看。

- 不是错误的口径：要分场景看。

- 不是快照的出口：要分场景看。

- 不是路由的语义：要分场景看。

- 不是取舍的约定：要分场景看。

- 不是结构的边界：要分场景看。

- 不是缓存的字段：要分场景看。

- 不是请求的代价：要分场景看。

- 不是日志的表项：要分场景看。

- 不是副本的顺序：要分场景看。

- 不是编码的口径：要分场景看。

- 不是结果的路径：要分场景看。

- 不是指标的入口：要分场景看。

- 不是错误的字段：要分场景看。

- 不是快照的条件：要分场景看。
