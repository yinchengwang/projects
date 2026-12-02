---
project: qdrant
feature: segment-storage
title: Segment 存储抽象与可追加边界
page_type: feature
schema_version: 1
refs:
  - path: lib/segment/src/entry/entry_point.rs
    symbols: [ReadSegmentEntry, NonAppendableSegmentEntry, SegmentEntry]
  - path: lib/segment/src/vector_storage/vector_storage_base.rs
    symbols: [VectorStorageRead, VectorStorage, VectorStorageEnum]
---
## 一句话职责

用「只读 / 不可追加 / 可追加」三层 trait 把 segment 的能力切分，让索引构建、向量读写和优化器各有稳定的接口边界。

## 机制是什么

qdrant 把「一段可独立索引的数据」叫 segment。一个 shard 里有多个 segment，其中通常只有一个是可追加的（appendable），其余是不可追加的（immutable）——这种区分不是运行时标记，而是**用 trait 分层在编译期表达**：

- **`StorageSegmentEntry`**：最底层，管理 `op_num`（序列号）、版本与持久化路径；
- **`NonAppendableSegmentEntry`**（`entry_point.rs`，372 行）：能删除点、建/删字段索引，但不能 upsert 向量；
- **`SegmentEntry`**（474 行）：继承前者，增加 `upsert_point` / `update_vector` 等可追加操作。

docstring 明确写「Assume all operations are idempotent」——同一个 `op_num` 重复执行结果相同。这是 WAL 重放正确性的前提：崩溃后重放一段已应用的操作，不会把 segment 改坏。

向量侧同样有两层 trait：`VectorStorageRead`（`vector_storage_base.rs`，75 行）只读，`VectorStorage`（245 行）可写；`VectorStorageEnum`（629 行）是几十种具体存储的枚举分派器，从 `DenseVolatile`、`DenseMemmap`、`DenseGraphInline`、`DenseUring`（Linux io_uring）到 `SparseVolatile` / `MultiDenseAppendableMemmap` 与 `DenseTurbo*`。

**第二个独有面是「内联图存储」**：`hnsw_graph()` 方法对大多数变体返回 `None`，只对 `DenseGraphInline` / `DenseTurboGraphInline` 返回 `Some`。这意味着图邻接表可以直接塞进向量文件，省掉一次随机 IO——但代价是图结构必须跟着向量一起重建。

## 怎么实现的

**idempotence 的落点**在 `create_field_index`：它先 `delete_field_index_if_incompatible`，再 `build_field_index`，结果用 `BuildFieldIndexResult` 枚举四分支——`SkippedByVersion` / `AlreadyExists` 返回 `Ok(false)`，`IncompatibleSchema` 视为服务错误（注释说「We should have just removed the old index, so it should not be possible」），只有 `Built` 才 `apply_field_index`。这样重复调用不会重复建索引。

**`NonAppendableSegmentEntry::delete_point` 与 `SegmentEntry::upsert_point`** 都接收 `op_num: SeqNumberType`。id tracker 用这个版本号判断操作是否比已应用的更新——旧版本直接跳过。所以 WAL 重放天然幂等。

**`VectorStorageEnum` 的分派**是典型的「枚举替代 trait object」：所有方法用 `match self` 列举每个变体，编译器保证穷尽。新增一种存储必须改所有分派点——代码量大，但换来零虚调用开销与精确的 cfg 控制（如 `#[cfg(target_os = "linux")]` 的 uring 变体）。

**`for_each_record_range<P: AccessPattern>`** 用泛型 `AccessPattern` 区分同步/异步读取路径，避免把 mmap 与 io_uring 的差异扩散到调用方。

**`hnsw_graph()` 的返回值**被 `HNSWIndex::open` 使用：若存储内联了图，就直接克隆图句柄而不是重新打开 `links.bin`——这是存储层与索引层之间的一条「快捷通路」，也是为什么 `HnswIndexOpenArgs` 要同时传入 `vector_storage` 与 `path`。

## 关键取舍

**源码事实：** `lib/segment/src/entry/entry_point.rs`（559 行）中 `NonAppendableSegmentEntry`（372 行）与 `SegmentEntry`（474 行）的 docstring 都写「Assume all operations are idempotent - which means that no matter how many times an operation is executed - the storage state will be the same」；`create_field_index` 明确不再自动推断 schema，注释说「Legacy case ... We don't do this anymore, as it is not reliable」，缺少 schema 直接返回 `TypeInferenceError`。`lib/segment/src/vector_storage/vector_storage_base.rs`（2192 行）的 `VectorStorageEnum` 列出 30+ 变体，`hnsw_graph()` 仅对 `DenseGraphInline` 与 `DenseTurboGraphInline` 返回 `Some`。

**架构推论：** 「用 trait 分层表达可追加性」让优化器能静态地知道哪些 segment 可以就地写入、哪些必须整体重建——**能力在类型系统里，不在运行时 if 里**。

**架构推论：** 「操作幂等 + 版本号」是**WAL 重放正确性的基石**：重复应用无害，乱序旧操作被版本比较丢弃。

**架构推论：** 「枚举分派替代 trait object」用**代码膨胀换零虚调用与穷尽性检查**，对热路径上的向量读取是值得的。

**架构推论：** 「不再自动推断 schema」是**把隐式行为改为显式契约**：模糊的自动推断不可靠，宁可让用户显式声明。

**而有一处主核明显更强：「存储访问方法的来源要能被审计」。** PG 有 `pg_settings.source` 与 `EXPLAIN ANALYZE` 显示参数与执行路径；qdrant 的 `VectorStorageEnum` 变体是编译期选出的，运行时无法回答「这个 segment 为什么用了 mmap 而不是 uring」——**「当前行为从何而来」在主核里是可查询的，在 qdrant 里靠读代码。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lib/segment/src/entry/entry_point.rs` | `ReadSegmentEntry` | 只读 segment 接口（36 行） |
| `lib/segment/src/entry/entry_point.rs` | `NonAppendableSegmentEntry` | 不可追加能力（372 行） |
| `lib/segment/src/entry/entry_point.rs` | `SegmentEntry` | 可追加能力（474 行） |
| `lib/segment/src/vector_storage/vector_storage_base.rs` | `VectorStorageRead` / `VectorStorage` | 向量读写 trait |
| `lib/segment/src/vector_storage/vector_storage_base.rs` | `VectorStorageEnum` | 30+ 存储变体分派（629 行） |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)
- [Qdrant 文档：存储与索引](https://qdrant.tech/documentation/concepts/storage/)
- [PostgreSQL 表访问方法（`TableAmRoutine`）](https://www.postgresql.org/docs/current/tableam.html)

## 与主核 / AI 的关系

Segment 存储抽象对应主核的**存储管理层与访问方法接口**。

**三层 trait 对应 PG 的 `TableAmRoutine` / `IndexAmRoutine`**：把「能做什么」定义成接口，选择哪种实现由配置决定。qdrant 更进一步用类型系统区分 appendable/immutable，PG 则在运行时通过 `rd_amroutine` 判断。

**`op_num` 幂等与版本比较**对应 PG 的 MVCC 可见性判断：`xmin`/`xmax` 决定某个元组版本是否对当前快照可见。两者都用「单调版本号 + 重复应用无害」换取恢复与并发的简洁性。

**`VectorStorageEnum` 的 30+ 变体**对应 PG 的 `pg_am` 系统表：多种访问方法共存，planner 按能力选一个。区别在于 PG 的选择在运行时可查，qdrant 在编译期固化。

**`hnsw_graph()` 的内联图快捷通路**对应 PG 的 TOAST：把大对象与主行一起存或外挂，是「访问局部性 vs 存储解耦」的经典权衡。

**「操作幂等」**对应 PG WAL 的重放纪律：物理 WAL 页 redo 天然幂等，所以崩溃恢复可以放心地重复应用。

对 agent 工程最直接的价值有五条。其一，**「能力用类型表达」**——agent 的工具要区分只读/可写，别靠运行时猜。其二，**「操作幂等 + 版本号」**——agent 的长任务步骤要能安全重试。其三，**「枚举分派换零开销」**——agent 的热路径可选这种取舍。其四，**「显式优于隐式推断」**——agent 的配置要显式声明，别猜 schema。其五，**「实现来源要可查」**——agent 存储后端的选择要记录到可查询的状态里。
