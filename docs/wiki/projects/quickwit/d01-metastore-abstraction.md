---
project: quickwit
feature: metastore-abstraction
title: Metastore 服务抽象与 Postgres 与文件双后端
page_type: feature
schema_version: 1
refs:
  - path: quickwit/quickwit-metastore/src/metastore/mod.rs
    symbols: [MetastoreServiceExt, STREAM_SPLITS_CHUNK_SIZE, FilterRange]
  - path: quickwit/quickwit-metastore/src/metastore/postgres/metastore.rs
    symbols: [PostgresqlMetastore]
  - path: quickwit/quickwit-metastore/src/metastore/file_backed/mod.rs
    symbols: [FileBackedMetastore, LazyIndexStatus, mutate]
  - path: quickwit/quickwit-metastore/src/metastore_factory.rs
    symbols: [MetastoreFactory, UnsupportedMetastore]
  - path: quickwit/quickwit-metastore/src/metastore/postgres/migrator.rs
    symbols: [Migrations]
---
## 一句话职责

用一个 gRPC 服务定义把「索引、源、split、删除任务、分片」的元数据读写统一成一套 RPC，再提供 Postgres 与「对象存储上的 JSON 文件」两种可替换后端。

## 机制是什么

Quickwit 的 metastore 不是库内的一层 trait，而是一个**独立的 gRPC 服务**：`metastore.proto` 里的 `service MetastoreService` 定义了 40 余个 RPC，从 `CreateIndex`、`UpdateIndex` 到 `StageSplits`、`PublishSplits`、`OpenShards`、`CreateDeleteTask`。所有组件（索引器、搜索器、janitor）拿到的都是 `MetastoreServiceClient`，因此「元数据在哪」对它们不可见。

**RPC 之上的便利方法放在扩展 trait 里。** `MetastoreServiceExt` 只加了一个 `index_exists`：把 `index_metadata` 的 `NotFound` 翻译成 `Ok(false)`，其余错误照传。注释是「An extended trait for [`MetastoreService`]」——这是刻意的分层：能靠已有 RPC 组合出来的语义不新增 RPC。

**列举 split 是流式的，不是一次返回全部。** `ListSplits` 在 proto 里声明为 `returns (stream ListSplitsResponse)`，配套的 `MetastoreServiceStreamSplitsExt` 提供 `collect_splits`、`collect_splits_metadata`、`collect_split_ids` 三个消费器；每批大小由 `STREAM_SPLITS_CHUNK_SIZE = 100` 决定（注释「Splits batch size returned by the stream splits API」）。这条设计让「一个索引有千万个 split」时内存不炸，也让 postgres 侧能边查边发。

**过滤条件集中成一个可序列化的查询对象。** `ListSplitsQuery` 有十几个字段：`index_uids`、`node_id`、`limit`/`offset`、`split_states`、`tags`、`time_range`、`max_time_range_end`、`delete_opstamp`、`update_timestamp`、`create_timestamp`、`mature`、`sort_by`、`after_split`、`included_split_ids`、`excluded_split_ids`。两个 id 集合字段带着 `#[serde(default)]` 与解释：「the query crosses nodes as JSON, so during a rolling upgrade an older caller serializes it without this key and an upgraded metastore must still deserialize the query」。

**范围过滤有自己的小类型，语义按 SQL 习惯。** `FilterRange<T>` 只有 `start`/`end` 两个 `Bound`，方法 `is_unbounded`、`contains`、`overlaps_with`；`Default` 实现是两端都不限。它存在的原因是 prost 不能直接表达 `Bound<T>`，于是在 Rust 侧用一个普通结构体，序列化时展开成两个 optional 字段。

**排序由枚举表达而不是字符串。** `SortBy` 有 `None`、`Staleness`、`IndexUid`、`MaturityTimestamp` 四档，注释把每档的用途写明：`Staleness` 是「Used by the delete pipeline to process the splits with the most pending delete work first」、`IndexUid` 是「Used for stable pagination across all indexes」、`MaturityTimestamp` 是「Used by the compaction planner」。

**后端通过工厂注册，未支持的后端有一个显式的替身。** `MetastoreFactory` trait 只有 `backend()` 与 `resolve(config, uri, options)` 两个方法；`MetastoreFactoryOptions` 目前只有 `read_only: bool`，注释限定「Only supported by the PostgreSQL backend」。`UnsupportedMetastore` 实现同一 trait 但 `resolve` 直接返回错误——用它占位，配置里写了未编译进来的后端时能在解析期报出清晰信息，而不是运行期 panic。

## 怎么实现的

**Postgres 后端把「连接池 + 迁移」当成构造的一部分。** `PostgresqlMetastore` 只有两个字段：`uri` 与 `connection_pool: TrackedPool<Postgres>`。`PostgresqlMetastoreOptions` 有五个开关：`metastore_kind`、`read_only`、`skip_migrations`、`skip_locking`、`skip_deferred`，`from_env` 会读四个 `QW_POSTGRES_*` 环境变量，注释解释了为什么用 `get_bool_from_env_cached!`：「These environment variables are process-global and don't change over a process's lifetime, so they're read (and logged) once rather than on every metastore construction」。`new_read_only` 走的是一条更严格的组合：`read_only: true, skip_migrations: true`，注释是「the read replica cannot be written to and is migrated by the primary」。

**迁移分成「必需」与「延迟」两条轨道，延迟轨道靠咨询锁选主。** `Migrations::run` 先跑 `get_migrations()`（`sqlx::migrate!("migrations/postgresql")`），再 spawn 一个后台任务跑 `get_deferred_migrations()`（`migrations/postgresql_deferred`）。选主用 PostgreSQL advisory lock：`DEFERRED_MIGRATIONS_LOCK_KEY_1 = 424242`、`DEFERRED_MIGRATIONS_LOCK_KEY_2 = 1789`，注释是「These two ints are arbitrary magic (but stable) numbers that make up the key for the deferred migrations lock.」并执行 `SELECT pg_try_advisory_lock($1, $2)`；代码还特意 `connection.detach()`，理由写在注释里：「Postgres will automatically unlock the advisory lock on a session end/conn drop. Detaching the connection scopes it to this one session, which guarantees Postgres will automatically unlock for us, including on failure/panic.」

**文件后端的类型注释本身就是一份运维警告。** `FileBackedMetastore` 的注释先说清结构：「stores all the metadata associated to each index into as many files and stores a map of indexes (index_id, index_status) in a dedicated file `manifest.json`」，再用两条「!!! Important note」提醒：manifest 的索引表不保证穷尽（「an index metadata file can be on the storage but not present in the states map」），并且「it is strongly advised to restrict the `FileBackedMetastore` usage to the following use cases: testing; single-node environment; multiple-nodes environment with only one writer and readers」。

**文件后端的状态是三态加一级懒加载。** `LazyIndexStatus` 有 `Creating`、`Active(LazyFileBackedIndex)`、`Deleting`，注释说明两个过渡态的意义：「`Creating` indicates that the metastore updated the manifest file with this state but not yet the index metadata file; `Deleting` indicates that the metastore updated the manifest file with this state but the index metadata file is not yet deleted.」——把「两处写入之间的中间态」显式建模。

**写路径是「复制一份、改、落盘、替换缓存」。** `mutate` 先取 `OwnedMutexGuard` 并校验 `index_uid`，然后 `let mut index = locked_index.clone()`，在副本上跑 `mutate_fn`；`MutationOccurred::No` 直接返回不动盘；`Yes` 才 `put_index(&*self.storage, &index)`，成功后 `*locked_index = index` 整体替换。落盘失败时注释写得很坦白：「For some of the error type here, we cannot know for sure whether the content was written or not. Just to be sure, let's discard the cache.」——于是把该索引的缓存项换成新的 `LazyFileBackedIndex` 并把 `locked_index.discarded = true`，`get_locked_index` 的循环会在看到 `discarded` 时重取。

**懒加载项带一个「最近被本地改过」的翻转位。** `LazyFileBackedIndex` 的字段是 `OnceCell<Arc<Mutex<FileBackedIndex>>>`；轮询任务 `poll_index_metadata_once` 先 `if locked_index.flip_recently_modified_down() { return; }`，即刚被本地写过的索引这一轮跳过重读，避免用自己的写盖掉自己的写。

**请求与载荷之间的转换层单独成套。** 每个 RPC 请求都配一个 `*RequestExt`：`StageSplitsRequestExt::try_from_splits_metadata` 把 `Vec<SplitMetadata>` 序列化成一条 JSON 放进 `split_metadata_list_serialized_json`，`deserialize_splits_metadata` 反向解析；`PublishSplitsRequestExt` 与 `ListSplitsRequestExt` 也是同一套路。这是「proto 里只放字符串、结构演进不受 proto 约束」的代价换来的灵活性。

## 关键取舍

**源码事实：** `metastore/mod.rs` 的 `STREAM_SPLITS_CHUNK_SIZE = 100`、`ListSplitsQuery` 两个 id 集合字段的「rolling upgrade」注释、`SortBy` 四档各自的用途注释；`postgres/metastore.rs` 的 `PostgresqlMetastoreOptions::from_env` 与「read (and logged) once」、`new_read_only` 的「cannot be written to and is migrated by the primary」；`migrator.rs` 的 `DEFERRED_MIGRATIONS_LOCK_KEY_1 = 424242`、`pg_try_advisory_lock` 与「including on failure/panic」；`file_backed/mod.rs` 的两条「!!! Important note」、`LazyIndexStatus` 三态注释、`mutate` 的「we cannot know for sure … discard the cache」。

**架构推论：** 把 metastore 定义成远程服务而不是本地库，让「元数据可以独立扩缩容」成为可能，也让读取侧可以用只读副本；代价是每条元数据路径都要过一次网络与序列化。

**架构推论：** 文件后端的存在不是为了生产可用性，而是为了「零依赖本地跑通」与「单元测试无需起 Postgres」；类型注释把适用边界写死，是把「不要在生产用」这句话变成可评审的文字。

**架构推论：** 「写盘失败即丢弃缓存」是一种诚实的降级：在没有事务的存储上，宁可重读一次也不带着不确定的缓存继续跑。

**而有一处主核明显更强：多步变更的原子性。** 主核 `engine/db/` 的 catalog 变更在同一个事务里完成并写 WAL，`Creating`/`Deleting` 这种中间态不会暴露给读者；Quickwit 的文件后端必须自己造两个过渡态，且注释承认「manifest 不保证穷尽」，读者要靠额外一次存储探测才能确认索引是否存在。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `quickwit/quickwit-metastore/src/metastore/mod.rs` | `MetastoreServiceExt` | RPC 之上的便利方法（如 index_exists） |
| `quickwit/quickwit-metastore/src/metastore/mod.rs` | `STREAM_SPLITS_CHUNK_SIZE` | 流式列举 split 的每批条数（100） |
| `quickwit/quickwit-metastore/src/metastore/mod.rs` | `FilterRange` | 上下界都可选的过滤区间与 contains/overlaps |
| `quickwit/quickwit-metastore/src/metastore/postgres/metastore.rs` | `PostgresqlMetastore` | 连接池 + 迁移启动的 Postgres 后端 |
| `quickwit/quickwit-metastore/src/metastore/file_backed/mod.rs` | `FileBackedMetastore` | manifest + 每索引一个文件的文件后端 |
| `quickwit/quickwit-metastore/src/metastore/file_backed/mod.rs` | `LazyIndexStatus` | Creating / Active / Deleting 三态 |
| `quickwit/quickwit-metastore/src/metastore/file_backed/mod.rs` | `mutate` | 复制改再落盘、失败即丢缓存的写路径 |
| `quickwit/quickwit-metastore/src/metastore_factory.rs` | `MetastoreFactory` | 按 backend 造客户端的工厂 trait |
| `quickwit/quickwit-metastore/src/metastore_factory.rs` | `UnsupportedMetastore` | 未支持后端的显式占位实现 |
| `quickwit/quickwit-metastore/src/metastore/postgres/migrator.rs` | `Migrations` | 必需迁移 + 咨询锁选主的延迟迁移 |

## 参考

- [Quickwit 源码：quickwit-metastore](https://github.com/quickwit-oss/quickwit/tree/main/quickwit/quickwit-metastore)
- [Quickwit 的 metastore 配置文档](https://quickwit.io/docs/configuration/metastore-config)
- [Quickwit 源码：metastore.proto](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-proto/protos/quickwit/metastore.proto)
- [PostgreSQL 咨询锁文档](https://www.postgresql.org/docs/current/explicit-locking.html)
- [sqlx 迁移机制说明](https://docs.rs/sqlx/latest/sqlx/macro.migrate.html)

## 与主核 / AI 的关系

Quickwit 的 metastore 抽象与主核 `engine/db/` 的系统目录都在保存「数据结构的描述」，但一个把它做成可远程访问的微服务，一个把它做成事务内的页结构。

**其一，远程 RPC vs 事务内目录。** `MetastoreService` 的 40 余个 RPC 让元数据可以跨进程、跨副本访问；主核的 catalog 在同一个事务与 WAL 之下，读写与数据变更同生共死。

**其二，流式列举 vs 游标扫描。** `ListSplits` 是 server streaming，批大小固定 100；主核的索引扫描是游标式的，可以随时中止且不占网络连接。

**其三，`FilterRange` vs 谓词下推。** 前者是序列化的区间对象，由 metastore 翻译成 SQL；主核的计划节点把谓词下推到扫描层，无需序列化。

**其四，`LazyIndexStatus` vs 系统目录可见性。** 前者需要显式的过渡态来标记「两处写入之间」，主核靠 MVCC 让未提交的变更对读者不可见。

**其五，`UnsupportedMetastore` vs 编译期特性。** 前者把「后端未编译进来」变成运行期可读的错误；主核侧这类能力差异通常由编译期 feature 或运行期参数决定，很少需要一个「替身对象」。

对 agent 工程的 5 条启示：其一，**把元数据做成服务，先想清楚每次访问的网络成本**，`STREAM_SPLITS_CHUNK_SIZE` 这类常量就是成本的显式化；其二，**给「未支持」一个具体对象**，比让调用方在 `match` 里兜底更易读；其三，**迁移要分必需与延迟两条轨道**，并用稳定的锁键选主，`424242/1789` 这种魔法数字也要注释来源；其四，**在没有事务的存储上，写失败必须丢掉缓存**，`discarded` 标志是这条纪律的最小实现；其五，**把「不保证穷尽」这类警告写进类型注释**，因为读者最容易在这里做出错误假设。
