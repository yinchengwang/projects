---
project: chroma
feature: sqlite-sysdb
title: SqliteSysDb 本地目录存储：单机目录下的表结构与迁移机
page_type: feature
schema_version: 2
refs:
  - path: rust/sysdb/src/sqlite.rs
    symbols: [SqliteSysDb, create_collection, get_collection_with_segments, McmrNotSupportedError]
  - path: rust/sqlite/src/db.rs
    symbols: [apply_all_migration, validate_all_migrations, apply_migrations, SqliteMigrationError]
  - path: rust/sqlite/src/migrations.rs
    symbols: [MigrationDir, MIGRATION_DIRS, get_source_migrations, parse_migration_filename]
  - path: rust/sqlite/src/config.rs
    symbols: [SqliteDBConfig, MigrationMode, MigrationHash]
  - path: rust/sqlite/migrations/sysdb/00004-tenants-databases.sqlite.sql
    symbols: [tenants, databases, collections_tmp]
  - path: rust/types/src/collection.rs
    symbols: [CollectionAndSegments, is_uninitialized]
---

# SqliteSysDb 本地目录存储：单机目录下的表结构与迁移机

## 先讲个场景

在一台笔记本上跑 chroma，用户不需要先起一个独立的目录服务。写一个持久化路径，进程内就有一份"目录"：租户、数据库、集合、段四类元数据都存在同一个 SQLite 文件里，schema 演进由一批编号 SQL 文件管理。用户调 `get_or_create_collection` 时，请求不会跨网络去问 coordinator，而是在本地事务里查一张 `collections` 表、必要时插一行、再插几个 `segments` 行，然后提交。

这件事看起来只是"把服务换成库"，实际上牵动了一连串设计。`SqliteSysDb` 实现了与 gRPC 版 SysDb 同一套能力接口，所以上层的 Frontend 不需要知道自己连的是本地文件还是远端服务。但单机形态有它自己的边界：它明确不支持多副本拓扑，遇到拓扑选项会返回 `McmrNotSupportedError`；它也没有独立的记录段，构造 `CollectionAndSegments` 时把 metadata segment  clone 一份当 record segment 用。这一页讲清楚这张本地目录长什么样、写入怎么走事务、迁移文件怎么被应用与校验，以及它在哪里故意留了口子。

## 一句话职责

`SqliteSysDb` 是单机版的系统目录实现：把租户、数据库、集合与段存进本地 SQLite，用 `SqliteDb` 的迁移机把编号 SQL 文件按版本应用到库上，并在同一套 SysDb 接口里对不支持的多副本拓扑与附加函数显式报错。

## 机制是什么

### 一个包装、三个字段

`rust/sysdb/src/sqlite.rs` 里的 `SqliteSysDb` 只有三个字段：`db: SqliteDb`、`log_topic_namespace: String`、`log_tenant: String`。它不持有连接池、不持有事务状态——这些都封装在 `SqliteDb` 里。类注释明确要求它"Shareable"：可以被 clone 到多个线程而不产生分叉状态。这决定了它不能把可变状态放在自身字段里，所有变更都通过 `db.get_conn()` 拿到的连接在事务中完成。

`Configurable<SqliteSysDbConfig>::try_from_config` 是装配入口：它不从配置里新建数据库，而是从 `Registry` 里取出一个已经建好的 `SqliteDb`，再配上 `log_tenant` 与 `log_topic_namespace`。这个顺序很关键——迁移发生在 `SqliteDb` 创建阶段，SysDb 拿到的永远是一个已经完成 schema 初始化的连接。

### 表结构分三层

sysdb 的迁移目录里有 11 个 SQL 文件（00001 到 00011）。第 1 个建 `collections` 与 `collection_metadata`；第 2 个建 `segments` 与 `segment_metadata`；第 3 个给 collections 加维度列；第 4 个把租户与数据库层级引进来，建 `tenants`、`databases` 与 `collections_tmp`，把旧的 `collections` 表数据迁过去后改名；第 5 个去掉 topic；第 6 个加集合与段的元数据；第 7 个加 `config_json_str`；第 8 个加维护日志；第 9 个约束段必须归属集合；第 10 个加 `schema_str`；第 11 个做索引清理。

这套演进顺序解释了为什么代码里看到的列名有些"不整齐"：`topic` 曾经是 collections 的必填列（00001 里 `topic TEXT NOT NULL`），00005 才移除；`dimension` 与 `config_json_str`、`schema_str` 都是后来 ALTER 上去的。读 `create_collection` 的 INSERT 语句时，列顺序是 `(id, name, config_json_str, schema_str, dimension, database_id)`——这个顺序正是历次迁移叠加的结果，不是一次设计出来的。

<figure class="wiki-viz" data-viz="chroma-sysdb-tree" data-kind="tree-ops" data-title="本地目录的租户到段遍历路径"></figure>

### 为什么不需要独立服务

分布式形态下，SysDb 是一个 gRPC 服务：Frontend 发请求、coordinator 查数据库、返回结果，中间有网络、超时与版本竞争。本地形态把这些全压进一次进程内调用：`get_collections_with_conn` 用 sea_query 拼一条带 `inner_join(Databases)` 的查询，按 `collection_id`、`name`、`tenant`、`database` 四个可选条件动态加 where；`get_segments_with_conn` 再按 collection 取段。没有 RPC、没有重试、没有跨节点一致性——因为只有一个进程访问这个文件。

<figure class="wiki-viz" data-viz="chroma-sysdb-flow" data-kind="flow-chart" data-title="建集合事务与能力降级的分支流程"></figure>

代价是能力面收窄。`get_collections` 遇到 `DatabaseOrTopology::Topology` 直接返回 `McmrNotSupportedError(topology.to_string())`，这个错误实现 `ChromaError` 时映射为 `ErrorCodes::InvalidArgument`。`create_attached_function` 更直接：函数体只有一个 `Err(AttachFunctionError::InternalError(tonic::Status::unimplemented(...)))`，注释写着 TODO，等附加函数支持加到 SqliteSysDb 再实现。这两处是"同一接口、不同实现完整度"的诚实标记。

## 数据结构长什么样

### SqliteDb 与迁移表

`rust/sqlite/src/db.rs` 里的 `SqliteDb` 在创建时调 `initialize_migrations_table()` 再调 `apply_all_migration()`。迁移表有五个业务列：`dir`、`version`、`filename`、`sql`、`hash`——把每次应用的 SQL 原文与哈希都留下来。`rust_embed` 把三个迁移目录（sysdb、metadb、embeddings_queue）嵌进二进制，所以运行期不依赖外部 SQL 文件；`MIGRATION_DIRS` 是一个长度为 3 的常量数组。

`get_source_migrations` 遍历目录里的文件名，用 `parse_migration_filename` 拆出版本号与 scope，读文件内容，按配置的哈希算法算出 `hash`，再按版本升序排序。`MigrationHash` 有两个取值：`SHA256` 与 `MD5`。`SqliteDBConfig` 还带一个 `migration_mode`，取 `Apply` 或 `Validate`——前者应用未应用的迁移，后者只校验、发现未应用就报 `UnappliedMigrationsFound`。

### 校验的三种不一致

`validate_migrations_and_get_unapplied` 把已应用迁移与磁盘迁移按版本逐对 zip 比较，检查三件事：版本号不同报 `InconsistentVersion`；哈希不同报 `InconsistentHash`；SQL 文本不同也报 `InconsistentHash`（消息里带两边的哈希）。如果已应用的条数比磁盘上的多，也视为不一致。通过了这些检查之后，`source_migrations[applied.len()..]` 这一段就是要新应用的迁移。这套校验让"改了已应用的迁移文件"变成启动期错误，而不是静默的 schema 漂移。

### 集合与段的行形态

`collections` 表的主键是字符串 id，`name` 非空，`database_id` 外键指向 databases；`collection_metadata` 用 `(collection_id, key)` 做联合主键，值按类型分列存 `str_value`、`int_value`、`float_value`。`segments` 表存 `id`、`type`、`scope`、`topic`、`collection`，`segment_metadata` 同理用 `(segment_id, key)` 联合主键。注意 `segments.collection` 的外键在 00002 里写成 `REFERENCES collection(id)`（单数），而 00009 又加了 `collection NOT NULL` 约束——这是历史遗留的写法，靠 SQLite 的外键开关与后续迁移兜住。

类型分列这一设计值得多看一眼：同一个元数据键的值可以是字符串、整数或浮点，三者各占一列而非用一个 JSON blob。好处是过滤能下推到 SQL 的 `WHERE int_value > $1` 这类比较，代价是 `(collection_id, key)` 联合主键要求同一键只能有一种类型——写入端必须保证类型一致，否则同一键的类型切换会留下旧列残值。这就是前面机制页里"把数字写成字符串会导致过滤查不到"的落地点：类型被物理分进三列，比较时只会看对应列。

迁移表与业务表放在同一个 SQLite 文件里，但职责完全不同：业务表存目录数据，迁移表存 schema 演进历史。这种同库共存让"库版本"与"数据"天然一致——备份文件时两者一起被复制，恢复后不会出现在新库里跑旧迁移的错配。代价是每张业务表的备份里都夹带一份迁移原文，库会随时间略微变大。

`CollectionAndSegments` 在内存里是四段结构：`collection`、`metadata_segment`、`record_segment`、`vector_segment`。本地 SysDb 组装它时，metadata 与 vector 分别按 `SegmentScope::METADATA` / `VECTOR` 从段列表里 `find` 出来，缺任一个都返回 `GetCollectionWithSegmentsError::Field`；`record_segment` 直接写 `metadata_segment.clone()`，旁边注释写着 "single node Chroma does not have a record segment"。这是单机与分布式形态最实质的一处差异。

<figure class="wiki-viz" data-viz="chroma-sysdb-curve" data-kind="curve-plot" data-title="迁移步数与两种启动模式的取舍"></figure>

### 默认租户与默认数据库

00004 迁移里插了两行常量：`tenants (id) = ('default_tenant')`，`databases (id, name, tenant_id) = ('00000000-0000-0000-0000-000000000000', 'default_database', 'default_tenant')`。注释明确写默认租户 id 是字符串 `default_tenant`，其他租户才是 UUID。这解释了为什么本地客户端不传 tenant/database 也能工作——它们不是"空值默认"，而是迁移时真的写进表里的两行。

## 怎么实现的

### 建集合：一个带 immediate 锁的事务

`create_collection` 的第一步是 `db.get_conn().begin()`，紧接着 `db.begin_immediate(&mut *tx)`。`begin_immediate` 的作用是提前拿写锁，避免"先读后写"在并发下产生竞态。随后在同一个 tx 里调 `get_collections_with_conn` 按 `(name, tenant, database)` 查重：查到且 `get_or_create` 为真就直接返回已有集合，否则报 `CreateCollectionError::AlreadyExists(name)`。这一步把"存在即返回"的语义放在事务里完成，不需要上层再补一次条件写。

### 数据库解析与配置序列化

查重通过后，代码用一条裸 SQL `SELECT id FROM databases WHERE name = $1 AND tenant_id = $2` 找数据库 id。找不到返回 `DatabaseNotFound`，找到后用 `DatabaseUuid::from_str` 解析成 newtype，解析失败报 `DatabaseIdParseError`。

维度与配置的处理更微妙，在 `update_collection` 里能看到完整的并发纪律：更新 dimension 不是"先读后写"，而是一条 `UPDATE collections SET dimension = COALESCE(dimension, ?) WHERE id = ? RETURNING dimension`——这条语句先拿到 SQLite 的写事务，再返回赢家值。第一个写入者把 dimension 落定，后来者读回的 `actual` 若与自己的值不同就报 `DimensionMismatch`，注释明说这是为了跨 frontend 实例也一致。配置更新则走另一条分支：若集合已有 `schema`，就把更新应用到 schema、序列化进 `schema_str`；否则应用到 config、写 `config_json_str`——两条路互斥，由 `collection.schema` 是否存在决定。

### 插入集合与元数据

`INSERT INTO collections (id, name, config_json_str, schema_str, dimension, database_id) VALUES ($1..$6)` 用 sqlx 绑定六个参数。如果调用方传了 metadata，走 `update_metadata::<table::CollectionMetadata, _, _>` 把 `(k, v)` 转成 `(k, DatabaseValue)` 批量写进 `collection_metadata` 表。这一步与集合插入同处一个事务，所以元数据写失败会连带回滚集合行。

### 段插入复用同一事务

`for segment in segments` 循环调 `create_segment_with_tx(&mut *tx, segment)`：先 `INSERT INTO segments (id, type, scope, collection)`，把 `SegmentType` 与 `SegmentScope` 转成字符串存；如果段带 metadata，再用 `update_metadata::<table::SegmentMetadata, _, _>` 写 `segment_metadata`。所有段都插完后才 `tx.commit()`。返回的 `CreateCollectionResponse` 里，`log_position`、`total_records_post_compaction`、`version`、`size_bytes_post_compaction` 都是 0，`updated_at` 是 `SystemTime::UNIX_EPOCH`，`version_file_path`、`root_collection_id`、`lineage_file_path` 都是 None——本地新建集合还没有任何日志或版本文件，这些零值是"尚未发生"的诚实表达，而不是缺省占位。

### 读集合：两段查询加 scope 分拣

`get_collection_with_segments` 先调 `get_collections_with_conn(self.db.get_conn(), Some(collection_id), None, None, None, None, 0)` 取集合列表，取不到 first 就报 `NotFound(collection_id.to_string())`。再调 `get_segments_with_conn(self.db.get_conn(), collection_id, None, None, None)` 取段列表。然后按 scope 分拣：找 METADATA、找 VECTOR，各自缺失报 `Field("Missing metadata segment")` / `Field("Missing vector segment")`；record 用 metadata clone。这条路径没有任何跨进程调用，`db.get_conn()` 拿的是同一个连接池里的连接。

<figure class="wiki-viz" data-viz="chroma-sysdb-seq" data-kind="sequence-diagram" data-title="从配置装配到集合可见的跨组件时序"></figure>

### 迁移应用：逐个执行并记录

`apply_all_migration` 遍历 `MIGRATION_DIRS`，对每个目录分别取已应用迁移与磁盘迁移，算出差集，汇总后一次交给 `apply_migrations`。后者开一个事务，对每条迁移先 `tx.execute("PRAGMA foreign_keys = ON")`——代码旁有 TODO 说明这段从 Python 版抄来、在事务里其实不生效——再 `tx.execute(sqlx::query(&migration.sql))`，最后把 `(dir, version, filename, sql, hash)` 插进 `migrations` 表。注意所有目录的未应用迁移共用一个事务：要么全应用，要么全回滚。

### 校验模式：只读不写

`validate_all_migrations` 先检查迁移表是否已初始化，没初始化报 `MigrationsTableNotInitialized`；再对每个目录跑同一套 `validate_migrations_and_get_unapplied`，只要差集非空就报 `UnappliedMigrationsFound`。它不会执行任何 SQL，也不会写迁移表。这个模式适合生产部署：schema 变更由运维显式执行，进程启动时只确认库与代码版本一致，不一致就快速失败，而不是悄悄改库。

### 并发与分享

类注释强调 `SqliteSysDb` 可以被 clone 到多线程而无分叉状态。实现上靠两点：自身字段全是值类型与 `SqliteDb` 包装，没有可变内部状态；所有事务从 `db.get_conn()` 现场获取。写操作用 `begin_immediate` 提前占写锁，读操作走普通连接。这与分布式 SysDb 的乐观并发不同——本地形态把冲突交给 SQLite 的锁机制处理。

删除集合走的是同一套事务纪律，但方向相反。`delete_collection` 开事务，调 `delete_collection_with_conn(tenant, database, collection_id, segment_ids)`，返回 `was_found`；若为 false 就报 `DeleteCollectionError::NotFound`，不提交任何变更；为 true 才 `tx.commit()`。把"查是否存在"与"删"装进同一事务，避免并发删除时一个线程判存在、另一个线程删完导致误报成功。

值得留意的是 `delete_collection_with_conn` 的签名：参数写的是 `_segment_ids: Vec<SegmentUuid>`——下划线前缀说明它在这个实现里根本没被使用。真正的删除范围靠一串子查询按 `collection = $1` 现查：`DELETE FROM embedding_metadata WHERE id IN (SELECT id FROM embeddings WHERE segment_id IN (SELECT id FROM segments WHERE collection = $1))`，接着删 `embedding_fulltext_search`、`embeddings`、`segment_metadata`、`max_seq_id`，然后把向量段 id 快照进 `index_cleanup` 表（注释说明在删除事务里快照，不用调用方早先列的清单），最后删 `segments`、`collection_metadata` 与集合行。也就是说，调用方传进来的段 id 清单是被忽略的，删除边界完全由集合 id 的子查询决定——读签名时若以为清单是删除范围，会得出错误结论。这个设计把"删哪些段"的责任收在目录实现内部，避免调用方传入过期清单导致漏删。

读集合列表还处理了一对多展开。`get_collections_with_conn` 的内层查询先按条件筛出集合并按 id 升序、带 limit/offset 分页（注释指出 SQLite 要求给 offset 时必须设 limit，所以缺省用 `u32::MAX`）；外层再用 `from_subquery` 把结果当表，左连接 `collection_metadata`，同时 inner join databases 取 tenant 名与 database 名。一个集合有多条元数据行，查询会返回多行，代码用 `rows_by_collection_id: HashMap<CollectionUuid, Vec<SqliteRow>>` 把同 id 的行聚到一起再还原成 Collection。这个"分页在内、元数据 join 在外"的顺序很关键：如果先 join 再分页，一个集合的多条元数据会占掉多个分页名额，结果里就凑不齐 limit 个集合。

## 一次操作里数据怎么变

以"首次启动本地 chroma，然后建一个集合并读回"为例：

1. **建库**：`SqliteDb` 创建时初始化 `migrations` 表，遍历三个迁移目录，把 11 个 sysdb 迁移与其他目录的迁移依次执行，每条执行后登记 dir/version/filename/sql/hash。
2. **默认行就位**：00004 迁移已经插入 `default_tenant` 与 `default_database`，所以空库也有可归属的租户与数据库。
3. **装配**：`SqliteSysDb::try_from_config` 从 Registry 取出建好的 `SqliteDb`，配好 `log_tenant` 与 `log_topic_namespace`。
4. **建集合**：`create_collection` 开事务并 `begin_immediate`；按名字查重；解析 database id；把配置与 schema 序列化；INSERT collections 一行；写 collection_metadata；循环 INSERT 三个 segment 行与各自的 segment_metadata；提交。
5. **读回**：`get_collection_with_segments` 用 inner join 查到集合行，再查段行，按 scope 挑出 METADATA 与 VECTOR，把 metadata clone 成 record，组装 `CollectionAndSegments` 返回。
6. **缓存**：上层 `CollectionsWithSegmentsProvider` 发现 schema 为空时从 config 反推 `Schema`，然后把结果按 `CollectionUuid` 放进带 TTL 的缓存；下一次同集合请求在 TTL 内直接命中，不再查 SQLite。

反过来，如果库里已经应用过 00001–00010、而代码带了 00011，Validate 模式会在第 1 步就报 `UnappliedMigrationsFound` 并拒绝启动；Apply 模式则在同一个事务里补上 00011 再继续。这就是两种模式的分界：一个是"我改库"，一个是"库必须已经改好"。

再看一次"读缓存命中"的变化：第 5 步完成后，上层 `CollectionsWithSegmentsProvider` 用 `CollectionUuid` 作 key 把结果放进带 TTL 的缓存，value 里除了 `collection_and_segments` 还带一个 `expires_at`。下一次读同集合时，先查缓存并比较 `expires_at` 与当前时间，未过期就直接返回，SQLite 一行都不查；过期则走 sysdb 分区锁（`AysncPartitionedMutex` 按 collection_id 分片）后再查一次缓存做双重检查，仍未命中才真正读库。这段时间里发生的集合变更不会主动推送给缓存，只能等 TTL 到期——这是本地形态与分布式形态共用的时效取舍，本地只是把网络往返省掉了。

把写路径的失败点串起来还能看到事务边界的收益：解析 database id 失败、schema 序列化失败、metadata 写入失败、任一 segment 插入失败，任何一处用 `?` 向上抛都会让 `CreateCollectionResponse` 无法构造，事务对象 drop 时回滚。反过来，只有走到 `tx.commit()` 那一行，集合行、元数据行、三个段行才同时对外可见——用户要么看到完整集合，要么什么都没看到，不存在"集合建了但段没建"的中间态。

再走一条失败路径：创建集合时 database 名写错。第 4 步的 `SELECT id FROM databases` 返回 `RowNotFound`，映射成 `CreateCollectionError::DatabaseNotFound`，事务尚未提交，前面查重读到的东西没有任何副作用。若 metadata 写入中途失败，`?` 把错误向上抛，事务对象 drop 时回滚，集合行也不会残留——这正是把整条链放进一个事务的收益。

## 关键取舍

**本地目录 vs 独立服务。** 省掉网络、重试与跨节点一致性，代价是能力面收窄：拓扑选项报 `McmrNotSupportedError`，附加函数直接 unimplemented。单机能跑，但不承诺分布式能力。

**迁移原文入库 vs 只记版本号。** 把 `sql` 与 `hash` 都存进 `migrations` 表，让启动期能逐字节比对已应用与磁盘版本，代价是每行存一份 SQL 文本、表会随时间增长。

**Apply 与 Validate 两模式。** 开发期自动应用、生产期只校验，代价是同一份代码在不同配置下有不同副作用，部署时必须显式知道当前模式。

**record segment 复用 metadata segment。** 本地形态没有独立记录段，直接 clone，代价是 `CollectionAndSegments` 里三段指向同一份段数据，不能按段分别管理文件生命周期。

**一个事务装下全部迁移。** 要么全应用要么全回滚，避免半套 schema；代价是迁移期间长事务持有写锁，库越大启动越慢。

## 边界与常见误解

- **误解：`SqliteSysDb` 是 gRPC SysDb 的本地替身，能力完全一样。** 不。它对拓扑返回 `McmrNotSupportedError`，`create_attached_function` 直接返回 unimplemented；接口一致不代表实现完整。
- **误解：默认租户与默认数据库是代码里的默认值。** 不。它们是 00004 迁移里 `INSERT OR REPLACE` 写进表的真实行，租户 id 是字符串 `default_tenant`，数据库 id 是全零 UUID。
- **误解：迁移只在第一次启动时跑。** 不。每次创建 `SqliteDb` 都会调 `apply_all_migration` 算差集；Validate 模式下发现差集非空会报错而不是静默跳过。
- **误解：改了已应用的迁移文件，下次启动会重新执行。** 不。逐对比较 version 与 hash/sql，不一致报 `InconsistentVersion` 或 `InconsistentHash`，不会重放。
- **误解：本地集合有独立的记录段。** 不。`get_collection_with_segments` 里 `record_segment: metadata_segment.clone()`，注释明说单机版没有记录段。
- **误解：`begin_immediate` 是可有可无的优化。** 不。它在查重之前就占写锁，把"查不到再插"变成一个原子动作；去掉它，并发建同名集合会竞态。
- **误解：`PRAGMA foreign_keys = ON` 在迁移事务里可靠生效。** 代码旁的 TODO 明确说这是从 Python 版抄来的、在事务里不生效。不要假定迁移期间外键被强制检查。
- **误解：`CreateCollectionResponse` 里的零值是读取失败。** 不。`log_position`、`version`、`updated_at=UNIX_EPOCH` 表示新建集合还没有日志与版本，不是异常。
- **误解：删集合时传进去的 segment_ids 决定删哪些段。** 不。本地实现里那个参数写成 `_segment_ids`，根本没用；真正的删除范围由一串按 `collection = $1` 的子查询在事务内现查，调用方传的清单是被忽略的。
- **误解：更新维度时先读再写，靠上层Compare-and-swap。** 不。`update_collection` 用 `UPDATE ... SET dimension = COALESCE(dimension, ?) ... RETURNING dimension` 先把写事务拿到手再读回赢家值，发现不一致就报 `DimensionMismatch`——竞态交给 SQLite 的写锁而不是上层比较。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/sysdb/src/sqlite.rs` | `SqliteSysDb`、`create_collection`、`get_collection_with_segments` | 本地目录的 CRUD 与事务边界 |
| `rust/sqlite/src/db.rs` | `apply_all_migration`、`validate_all_migrations`、`apply_migrations` | 迁移差集计算、应用与校验 |
| `rust/sqlite/src/migrations.rs` | `MigrationDir`、`MIGRATION_DIRS`、`get_source_migrations` | 三个迁移目录与磁盘迁移读取 |
| `rust/sqlite/src/config.rs` | `SqliteDBConfig`、`MigrationMode`、`MigrationHash` | 迁移模式与哈希算法配置 |
| `rust/sqlite/migrations/sysdb/00004-tenants-databases.sqlite.sql` | `tenants`、`databases`、`collections_tmp` | 租户/数据库层级引入与默认行 |
| `rust/types/src/collection.rs` | `CollectionAndSegments`、`is_uninitialized` | 集合到三段的内存结构 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)
- [SQLite 官方文档：ALTER TABLE](https://www.sqlite.org/lang_altertable.html)

## 与主核 / AI 的关系

Chroma 用 `SqliteSysDb` 把"目录"降级为进程内的一个库文件，同时保留完整接口；主核的 catalog 是嵌在数据库内核里的层级命名空间，跟存储引擎共享事务与锁。这里是反向的：目录在 SQLite、向量与日志在对象存储，两者不共享事务边界——所以 `CollectionAndSegments` 只是一份快照，上层还要靠带 TTL 的缓存与 sysdb 分区锁来避免惊群。对 agent 工程的启示是：把"服务降级为库"能极大降低本地上手门槛，但必须在接口上显式标注降级后不支持的能力，否则调用方会带着分布式语义去用单机实现，在拓扑与附加函数这类边界上踩空。
