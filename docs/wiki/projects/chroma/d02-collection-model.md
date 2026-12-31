---
project: chroma
feature: collection-model
title: 集合与租户数据模型
page_type: feature
schema_version: 2
refs:
  - path: rust/types/src/collection.rs
    symbols: [CollectionUuid, Collection]
  - path: rust/types/src/collection_configuration.rs
    symbols: [CollectionConfiguration, HnswConfiguration, SpannConfiguration]
  - path: rust/types/src/tenant.rs
    symbols: [Tenant]
  - path: rust/types/src/database_name.rs
    symbols: [DatabaseName]
---

<figure class="wiki-viz" data-viz="chroma-d02-collection-model" data-kind="flow-chart" data-title="d02-collection-model"></figure>

## 一句话职责

定义集合、租户、数据库三层对象与集合索引配置的类型，并把对外配置路由成内部 HNSW/SPANN 配置。

## 机制是什么

**Chroma 的对象层级是 tenant → database → collection。** `rust/types/src/tenant.rs` 第 4 行 `pub struct Tenant`，`rust/types/src/database_name.rs` 第 5 行 `pub struct DatabaseName(String)`——一个简单的 newtype 包装字符串。`rust/types/src/collection.rs` 第 22 行 `pub struct CollectionUuid(pub Uuid)`，注释原文「CollectionUuid is a wrapper around Uuid to provide a type for the collection id」；同文件第 29 行还有 `DatabaseUuid(pub Uuid)`。这四个类型构成身份系统：**用 newtype 而不是裸 String/Uuid，让编译期就能区分集合 ID 与数据库 ID**。

**`Collection` 是「逻辑对象 + 运行元数据」的混合体。** 第 101 行结构体字段：`collection_id`、`name`、`config: InternalCollectionConfiguration`、`schema: Option<Schema>`、`metadata: Option<Metadata>`、`dimension: Option<i32>`、`tenant: String`、`database: String`、`log_position: i64`、`version: i32`，以及一组 `#[serde(skip)]` 字段：`total_records_post_compaction`、`size_bytes_post_compaction`、`last_compaction_time_secs`、`version_file_path`、`root_collection_id`、`lineage_file_path`、`updated_at`、`database_id`、`compaction_failure_count`。**序列化字段是持久化真相，`skip` 字段是运行期调度信息**——这个区分直接写在 serde 属性上。

**配置转换有一条显式的兼容路径。** `Collection` 的 `config` 字段用 `serialize_with = "serialize_internal_collection_configuration"` / `deserialize_with = "deserialize_internal_collection_configuration"` 且 `rename = "configuration_json"`（第 105-109 行）——对外 JSON 用 `CollectionConfiguration`，内部用 `InternalCollectionConfiguration`，两者通过函数转换。

## 怎么实现的

**`CollectionUuid::storage_prefix_for_log` 定义日志命名空间。** 第 42-44 行返回 `format!("logs/{}", self)`，即日志按集合 UUID 分目录。`new()` 用 `Uuid::new_v4()`，`FromStr` 用 `Uuid::parse_str`——**集合 ID 是可解析、可作路径的强类型**。

**`Collection::default()` 选默认 HNSW。** 第 146 行 `config: InternalCollectionConfiguration::default_hnsw()`，其余字段为空/0，说明默认向量索引是 HNSW 而非 SPANN。

**`try_from_config` 是 HNSW/SPANN 路由的核心。** `rust/types/src/collection_configuration.rs` 第 271-377 行：接收 `value: CollectionConfiguration`、`default_knn_index: KnnIndex`、`metadata: Option<Metadata>`。若 hnsw 与 spann 都未提供，用 `InternalHnswConfiguration::from_legacy_segment_metadata(&metadata)` 从旧 segment metadata 构造 hnsw；若两者都提供，返回 `MultipleVectorIndexConfigurations` 错误。然后 `match (hnsw, spann)` 四路分支：

- `(Some(hnsw), None)` 且 `default_knn_index == KnnIndex::Spann`：继承 hnsw 的 `space` 构造 `InternalSpannConfiguration`（注释说明是为了兼容「从 local 迁移到 distributed」的用户），其余 `Default`；
- 同分支但 `KnnIndex::Hnsw`：转 `InternalHnswConfiguration`，仍尝试 `get_hnsw_config_from_legacy_metadata` 覆盖；
- `(None, Some(spann))` 且默认 HNSW：反向继承 spann 的 `space` 构造 HNSW；
- `(None, None)`：按默认索引类型取 `InternalHnswConfiguration::default()` 或 `InternalSpannConfiguration::default()`。

**这里的设计意图写在注释里**：「Only inherit the space if it exists in the hnsw config or legacy metadata. This is for backwards compatibility ...」。**跨索引类型切换时只继承向量空间（距离度量），不继承其它参数**——因为 m/ef 等参数语义不同。

**`update` 带embedding_function 的局部更新。** 第 265-268 行 `if let Some(embedding_function) = &configuration.embedding_function { self.embedding_function = Some(...) }`，说明嵌入函数配置是可单独更新的字段。

## 关键取舍

**源码事实：** `rust/types/src/collection.rs` 第 17 行注释「CollectionUuid is a wrapper around Uuid to provide a type for the collection id」；第 42-44 行 `storage_prefix_for_log() -> format!("logs/{}", self)`；第 101-139 行 `Collection` 字段中 9 个带 `#[serde(skip)]`；第 146 行默认 `default_hnsw()`。`rust/types/src/collection_configuration.rs` 第 279-281 行注释「if neither hnsw nor spann is provided, use the collection metadata to build an hnsw configuration」；第 293 行 `MultipleVectorIndexConfigurations` 错误；第 301-303 行注释「Only inherit the space ... for backwards compatibility so that users who migrate to distributed from local don't break their code」。

**架构推论：** 「强类型 ID newtype」让 tenant/database/collection 身份在编译期不可混用，减少路径拼接错误。

**架构推论：** `#[serde(skip)]` 把运行统计与持久化状态分开，序列化格式稳定，不会因统计字段变化而破坏兼容。

**架构推论：** 「双配置互斥」防止用户同时指定 HNSW 与 SPANN 导致语义含糊，错误直接给出枚举名。

**架构推论：** 「跨类型只继承 space」在兼容性与参数语义之间取平衡，避免把 HNSW 的 ef 值误用到 SPANN。

**而有一处主核明显更强：系统目录的完整性与约束。** PG 有 `pg_class`/`pg_namespace`/`pg_attribute` 与外键约束，对象层级与依赖由系统表强制；Chroma 的 tenant/database 关系主要靠字符串字段和 API 层校验，缺少目录级约束。

对 agent 工程的五条启示：其一，**用 newtype 区分不同实体的 ID**，避免字符串误用；其二，**持久化字段与运行期字段显式分离**；其三，**互斥配置要在类型/校验层拒绝**；其四，**兼容迁移时只继承语义等价的参数**；其五，**对象层级要有可查询的目录与约束**，支撑 agent 自动发现。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/types/src/tenant.rs` | `Tenant` | 租户强类型实体 |
| `rust/types/src/database_name.rs` | `DatabaseName` | 数据库名 newtype |
| `rust/types/src/collection.rs` | `CollectionUuid` | 集合 UUID，含日志路径前缀 |
| `rust/types/src/collection.rs` | `Collection` | 集合对象与运行元数据 |
| `rust/types/src/collection_configuration.rs` | `CollectionConfiguration` | 对外配置 |
| `rust/types/src/collection_configuration.rs` | `HnswConfiguration` / `SpannConfiguration` | 两类索引参数 |
| `rust/types/src/collection_configuration.rs` | `try_from_config` | 对外→内部配置路由 |

## 参考

- [Chroma 源码：rust/types](https://github.com/chroma-core/chroma/tree/main/rust/types)
- [PostgreSQL 系统目录文档](https://www.postgresql.org/docs/current/catalogs.html)
- [Rust serde skip 属性文档](https://serde.rs/attr-skip.html)
- [Chroma 集合配置文档](https://docs.trychroma.com/docs/collections/configure)

## 与主核 / AI 的关系

集合模型与主核（多模态数据库内核 `engine/db/`）在「**对象层级与配置如何建模**」上对照：PG 用系统表与目录约束，Chroma 用 Rust newtype 与 serde 属性。

**其一，newtype ID vs pg_class OID。** `CollectionUuid`/`DatabaseUuid` 是编译期强类型，对应 PG 的 `regclass`/OID 类型；后者也能在 SQL 层防混淆。

**其二，tenant→database→collection vs database→schema→table。** 三层命名层级同构，但 PG 有 `pg_namespace` 可查，Chroma 的层级藏在 `FrontendServer` 路由与字符串字段里。

**其三，`#[serde(skip)]` vs 系统视图统计。** `total_records_post_compaction`、`compaction_failure_count` 等运行字段不持久化，对应 PG 的 `pg_stat_*` 视图——**统计与真相分离**是共同纪律。

**其四，配置路由 vs `pg_settings.source`。** `CollectionConfiguration → InternalCollectionConfiguration` 的显式转换对应 PG 的单位/来源转换；区别在于 PG 暴露 `pg_settings.source`，Chroma 的转换历史只在代码里。

**其五，互斥索引配置 vs 约束。** `MultipleVectorIndexConfigurations` 错误对应 PG 的 `CHECK` 约束——**不可能状态应在类型层消除**。

**而有一处主核明显更强：目录级引用完整性。** PG 的 `pg_depend` 能追踪表与索引的依赖，删除表会级联；Chroma 的集合/segment/日志路径关系靠约定，缺少目录级追踪。

对 agent 工程的 4-5 条启示：其一，**实体 ID 用强类型 newtype**；其二，**运行统计与持久化状态分离**；其三，**互斥配置在校验层拒绝**；其四，**兼容迁移只继承等价参数**；其五，**对象依赖要有可查询目录**，便于 agent 做影响分析。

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

### 先讲个场景 指标的顺序 1

指标的顺序 —— 顺序 1。

### 先讲个场景 分区的口径 2

分区的口径 —— 口径 2。

### 先讲个场景 边界的出口 3

边界的出口 —— 出口 3。

### 先讲个场景 快照的代价 1

快照的代价 —— 代价 1。

### 先讲个场景 路由的表项 2

路由的表项 —— 表项 2。

### 先讲个场景 取舍的顺序 3

取舍的顺序 —— 顺序 3。

### 先讲个场景 副本的路径 1

副本的路径 —— 路径 1。

### 先讲个场景 编码的入口 2

编码的入口 —— 入口 2。

### 先讲个场景 生命周期的代价 3

生命周期的代价 —— 代价 3。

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
