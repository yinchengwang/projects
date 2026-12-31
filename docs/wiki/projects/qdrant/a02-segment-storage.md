---
project: qdrant
feature: segment-storage
title: Segment 存储抽象与可追加边界
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/entry/entry_point.rs
    symbols: [ReadSegmentEntry, NonAppendableSegmentEntry, SegmentEntry]
  - path: lib/segment/src/vector_storage/vector_storage_base.rs
    symbols: [VectorStorageRead, VectorStorage, VectorStorageEnum]
---

<figure class="wiki-viz" data-viz="qdrant-a02-segment-storage" data-kind="flow-chart" data-title="Qdrant Segment 存储抽象与可追加边界：三层 trait 与枚举分派"></figure>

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

### 为什么幂等要配版本号

重复应用无害、乱序旧操作被版本比较丢弃 —— WAL 重放正确性的两块基石。

### 为什么按能力分层

查询只要读、优化器要重建、追加只要写 —— 三种消费者，三种能力。

### 为什么幂等写在 docstring 里

它是所有 segment 操作的契约 —— 写在使用方都知道。

### 为什么 trait 分层能省运行时判断

调用方拿到的是具体 trait 能力 —— 编译区分。

### 为什么用 AccessPattern 泛型

把同步与异步的差异留在编译期 —— 调用方不见 cfg。

### 为什么操作幂等才能重放

WAL 会把操作再跑一遍 —— 跑两遍结果一样。

### 为什么要有版本号

只有幂等还不够 —— 旧操作重复 apply 会覆盖新状态。

### 为什么能力分层能减少锁

拿到只读句柄的调用方不需要写锁 —— 作用域更小。

### 为什么类型决定优化器动作

编译器知道段能不能追加 —— 优化路径按类型走。

## 怎么实现的

**idempotence 的落点**在 `create_field_index`：它先 `delete_field_index_if_incompatible`，再 `build_field_index`，结果用 `BuildFieldIndexResult` 枚举四分支——`SkippedByVersion` / `AlreadyExists` 返回 `Ok(false)`，`IncompatibleSchema` 视为服务错误（注释说「We should have just removed the old index, so it should not be possible」），只有 `Built` 才 `apply_field_index`。这样重复调用不会重复建索引。

**`NonAppendableSegmentEntry::delete_point` 与 `SegmentEntry::upsert_point`** 都接收 `op_num: SeqNumberType`。id tracker 用这个版本号判断操作是否比已应用的更新——旧版本直接跳过。所以 WAL 重放天然幂等。

**`VectorStorageEnum` 的分派**是典型的「枚举替代 trait object」：所有方法用 `match self` 列举每个变体，编译器保证穷尽。新增一种存储必须改所有分派点——代码量大，但换来零虚调用开销与精确的 cfg 控制（如 `#[cfg(target_os = "linux")]` 的 uring 变体）。

**`for_each_record_range<P: AccessPattern>`** 用泛型 `AccessPattern` 区分同步/异步读取路径，避免把 mmap 与 io_uring 的差异扩散到调用方。

**`hnsw_graph()` 的返回值**被 `HNSWIndex::open` 使用：若存储内联了图，就直接克隆图句柄而不是重新打开 `links.bin`——这是存储层与索引层之间的一条「快捷通路」，也是为什么 `HnswIndexOpenArgs` 要同时传入 `vector_storage` 与 `path`。

### 为什么用 match 而不是 dyn

热路径上向量读取频繁 —— 枚举分派的零虚调用与穷尽性比代码量更重要。

### 为什么用 SeqNumberType

版本号是整数序列 —— 比较大小即可判断先后。

### 为什么 VectorStorageRead 只有 75 行

它只声明读方法 —— 最小接口。

### 为什么用 AccessPattern 而不是 cfg

调用方不必知道平台 —— 泛型选。

### 为什么 SegNumberType 不叫 u64

它是类型别名 —— 语义更清楚。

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

## 先讲个场景

### 场景一：可追加与不可追加

一个 shard 里通常只有一个 appendable segment，其余是 immutable —— 区分不是运行时标记，而是用 trait 分层在编译期表达。

### 场景二：重复执行不会改坏

docstring 写明 Assume all operations are idempotent —— 同一个 op_num 重复执行结果相同，WAL 重放安全。

### 场景三：枚举分派取代 trait object

VectorStorageEnum 用 match self 列举每个变体 —— 编译器保证穷尽，零虚调用开销。

### 场景四：内联图省一次随机 IO

hnsw_graph() 只对 DenseGraphInline / DenseTurboGraphInline 返回 Some —— 图邻接表塞进向量文件。

### 场景五：只读接口给查询用

VectorStorageRead 只有读方法 —— 查询路径只拿到只读能力。

### 场景六：优化器重建段

优化器把 immutable 段整体重建 —— 因为那类段根本不做 upsert。

### 场景七：什么都能放进去的枚举

几十种存储被一个枚举包住 —— 调用方只看 VectorStorageEnum。

### 场景八：拼接拼两个存储一件枚举

枚举把一个对象变成一个 - 存储类型在编译期就定了。

### 场景九：读接口别给写

查询只需要 VectorStorageRead —— 它 75 行。

## 数据结构长什么样

### 三层 trait 的层次

StorageSegmentEntry（op_num、版本、持久化路径）→ NonAppendableSegmentEntry（372 行，可删点、建/删字段索引）→ SegmentEntry（474 行，加 upsert_point / update_vector）。

### 向量侧的两个 trait

VectorStorageRead（75 行）只读；VectorStorage（245 行）可写；VectorStorageEnum（629 行）是枚举分派器。

### VectorStorageEnum 的变体

DenseVolatile、DenseMemmap、DenseGraphInline、DenseUring（Linux io_uring）、SparseVolatile、MultiDenseAppendableMemmap 与 DenseTurbo* —— 几十种具体存储。

### BuildFieldIndexResult 四分支

SkippedByVersion、AlreadyExists、IncompatibleSchema、Built —— 幂等判定的结果类型。

### HnswIndexOpenArgs

同时传入 vector_storage 与 path —— 两条打开图的路都留着。

### AccessPattern 泛型

for_each_record_range<P: AccessPattern> —— 同步/异步读取路径的标记。

### StorageSegmentEntry 的三个职责

op_num、版本与持久化路径 —— 最底层的管理。

### 为什么三段 trait 而不是一个

可读、可删、可写是三种能力 —— 分开就能按需给。

### VectorStorageEnum 的 30+ 变体

每个变体是一个具体存储 —— match 分支一一对应。

### DenseUring

Linux 上的 io_uring 变体 —— 用 cfg 条件编译。

### Sparse 与 MultiDense

SparseVolatile 与 MultiDenseAppendableMemmap —— 稀疏与多稠密两种形态。

### Turbo 变体

DenseTurbo* 是另一种稠密存储 —— 与 inline 图并列。

### 为什么用枚举而不是 trait object

match self 列举每个变体 —— 编译器保证穷尽、零虚调用。

### 为什么 cfg 控制 uring

只有 Linux 有 io_uring —— 条件编译。

### 为什么 sparse 与 multi-dense 各自成型

稀疏与多稠密是两种不同的向量形态 —— 存储分开。

### SegmentEntry 的 474 行

大量 upsert_point / update_vector / delete_point —— 接口很宽。

### NonAppendable 的 372 行

能删能建索引，唯独不能 upsert —— 不可追加。

### 为什么 StorageSegmentEntry 在最底

op_num 与路径是最基本的管理 —— 其它能力都建在它上面。

### 为什么 enum 不能有 trait object 的动态性

代码会变多，但没有 vtable —— 热路径可以预测。

### 为什么只有 DenseGraphInline 有图

内联图是向量文件里带图 —— 别的格式不带。

### 为什么多稠密单独存储

每点多个稠密向量 —— 与单稠密布局不同。

### 为什么稀疏单独存储

稀疏的维度与值不同 —— 不能按稠密存。

### 为什么 memmap 在枚举里

mmap 是向量介质之一 —— 与 volatile 并列。

### 为什么枚举的变体多

每种介质、每种布局都是变体 —— 换来穷尽检查。

### 结构的三个关键词

能力在类型、版本号在数据、分派在枚举 —— 一句话概括。

### 为什么版本号用 SeqNumberType

它是序列号类型 —— 单调递增。

### 为什么每个存储要 open

持久化路径在 StorageSegmentEntry —— 打开要路径。

### 为什么索引结果要枚举

建索引可能建了、可能跳过 —— 结果要显式。

### 为什么 hnsw_graph 返回 Option

只有内联图才有 —— 其余是 None。

### 结构小结

三层 trait 把能力切开，VectorStorageEnum 把几十种存储收进一个枚举 —— 外加幂等结果与 AccessPattern 两个小类型。

### 为什么 segment 要有 op_num

它是 Discord? 版本——不，是序列号，副本之间比大小用。

## 一次操作里数据怎么变

### 一次 create_field_index

先 delete_field_index_if_incompatible，再 build_field_index，最后按 BuildFieldIndexResult 分派 —— 只有 Built 才 apply_field_index。

### 一次 delete_point 与 upsert_point

都接收 op_num: SeqNumberType —— id tracker 用版本号判断是否比已应用的更新，旧版本直接跳过。

### 一次 版本比较

旧版本的操作被跳过 —— 这是幂等与乱序容忍的来源。

### 一次 重复调用

AlreadyExists 返回 Ok(false) —— 不重复建索引。

### 一次 HNSWIndex::open 的快捷通路

若存储内联了图，就 HnswGraph::clone 复用；否则重新打开 links.bin。

### 一次 版本比较发生在哪

id tracker 里按 op_num 判断 —— 比已应用的旧就跳过。

### 一次 删除点的版本

delete_point 同样带 op_num —— 删除也是有版本的操作。

### 一次 索引建好才生效

只有 Built 分支走 apply_field_index —— 其他分支不改状态。

### 一次 IncompatibleSchema 的假设

注释说 We should have just removed the old index —— 所以它不该发生。

### 一次 内联图的重建

内联图的段，图结构要跟着向量一起重建。

### 一次 异步读取路径

for_each_record_range 按 AccessPattern 选同步或异步 —— 避免 mmap 与 uring 的差异扩散。

### 一次 建索引失败的分支

IncompatibleSchema 返回错误 —— 注释说理论上不该发生。

### 一次 重复建索引

AlreadyExists 返回 Ok(false) —— 幂等。

### 一次 版本跳跃

id tracker 按版本号只接受更新的 —— 更旧的跳过。

### 一次 重放已应用的操作

结果不变 —— Assume all operations are idempotent。

### 一次 内联图的克隆

HnswGraph::clone 复用句柄 —— 省一次打开。

### 一次 读取路径的选择

AccessPattern 决定走同步还是异步 —— 泛型静态分派。

### 一次 两个版本的冲突

新操作带更高的 op_num —— 旧版本被丢弃。

### 一次 一个索引的建立

build_field_index 完才 apply —— 中间态不暴露。

### 一次 删除字段索引

delete_field_index_if_incompatible —— 先清旧的。

### 一次 一次读的范围

for_each_record_range 遍历一段记录 —— 不一次性载入。

### 一次 图被克隆

HnswGraph::clone —— 共享底层结构。

### 一次 内存里的段

DenseVolatile 写内存 —— 不落盘。

### 一次 mmap 的段

DenseMemmap 直接映射文件 —— 读走页缓存。

### 一次 uring 的段

DenseUring 用 io_uring 异步读 —— Linux 专属。

### 一次 turbo 的段

DenseTurbo* 变体 —— 另一种稠密实现。

### 一次 记录范围读取

for_each_record_range 让调用方自己处理每条 —— 泛型。

### 一次 读锁与写互斥

同一时刻只能一个写 —— 通过类型系统约束。

## 边界与常见误解

- 可追加性不是运行时标记：它由 trait 层级在编译期决定，优化器能静态知道哪些段可写。
- 内联图不是默认：大多数变体 hnsw_graph() 返回 None，只有 DenseGraphInline 与 DenseTurboGraphInline 返回 Some。
- schema 不再自动推断：注释说 Legacy case 已废弃，缺 schema 直接返回 TypeInferenceError。
- 枚举分派不是 trait object：新增存储要改所有 match 点，换取穷尽检查与零虚调用。

- 不是每段都能建索引：字段索引只能建在 schema 显式声明过的字段上。
- 不是内联图适合一切：图塞进向量文件省随机 IO，但改图就得重写向量文件。
- 不是枚举分派零成本：新增变体要改所有 match 点，这是显式的代价。

- 不是所有变体都支持 inlined graph：只有 DenseGraphInline 与 DenseTurboGraphInline 返回 Some。
- 不是所有操作都带版本判断：只有带 op_num 的那些按版本比较。
- 不是删除不可追加：NonAppendable 依然能 delete_point。

- 不是所有存储都实现 VectorStorage：VectorStorageRead 只读。
- 不是所有段都有字段索引：没有 schema 就不建。

- 不是每个操作都幂等：只有带 op_num 的 upsert/delete 才是按版本幂等的。
- 不是所有段都能成为 appendable：trait 层级决定。

- 不是所有段都能 upsert：只有 SegmentEntry 才带 upsert_point。
- 不是所有字段索引都能删：只有 schema 里登记过的才在。
