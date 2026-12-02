---
project: chroma
feature: collection-model
title: 集合与租户数据模型
page_type: feature
schema_version: 1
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
