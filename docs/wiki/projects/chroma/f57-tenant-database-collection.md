---
project: chroma
feature: tenant-database-collection
title: Tenant、Database、Collection 三级命名：SysDb 的层级映射
page_type: feature
schema_version: 2
refs:
  - path: rust/sysdb/src/sysdb.rs
    symbols: [SysDb, create_tenant, create_database, delete_database, create_collection, get_collections]
  - path: rust/sqlite/migrations/sysdb/00004-tenants-databases.sqlite.sql
    symbols: [tenants, databases, collections_tmp, default_tenant, default_database]
  - path: rust/sqlite/migrations/sysdb/00001-collections.sqlite.sql
    symbols: [collections, collection_metadata]
  - path: rust/sqlite/migrations/sysdb/00002-segments.sqlite.sql
    symbols: [segments, segment_metadata]
  - path: rust/sysdb/src/sqlite.rs
    symbols: [delete_database, delete_collection_with_conn]
  - path: rust/spanner-migrations/migrations/0001-create_tenants.spanner.sql
    symbols: [tenants, resource_name, last_compaction_time]
  - path: rust/spanner-migrations/migrations/0004-create_collections.spanner.sql
    symbols: [collections, database_id, tenant_id, is_deleted]
---

# Tenant、Database、Collection 三级命名：SysDb 的层级映射

## 先讲个场景

第一次用 chroma 的时候，很多人会以为集合（collection）是顶层对象：建一个集合、往里插数据、查询，就像用一个独立的向量表。但真正发一个请求，路径里带着的不是集合名一个字段，而是 `tenant`、`database`、`collection` 三样东西。前端路由是 `/api/v2/tenants/{tenant}/databases/{database}/collections`，gRPC 请求里也带 `tenant` 与 `database` 字段。为什么一个向量库要三级命名？

答案是隔离。租户是计费与资源配额的边界，数据库是同一租户下的一批集合的容器，集合才是真正存向量与文档的地方。删除数据库时，必须把数据库下的所有集合连带处理掉——否则集合会成为孤儿。这三级不是逻辑上的分组，而是 SysDb 表结构里真实的外键链：`databases.tenant_id` 指向 `tenants.id`，`collections.database_id` 指向 `databases.id`，每一级都带 `ON DELETE CASCADE`。

这一页就沿着 sysdb 的迁移脚本与 `SysDb` 的门面方法，把这三级怎么建表、怎么关联、删除时怎么级联讲清楚。

## 一句话职责

租户、数据库、集合是三层命名容器，SysDb 用 `tenants`、`databases`、`collections` 三张表映射它们（本地 SQLite 与分布式 Spanner 两套实现）；`SysDb` 门面把建租户、建库、建集合、删库的操作分发给对应实现，删除数据库时先逐个删掉它下面的所有集合，再删库本身。

## 机制是什么

### 迁移脚本里的三级建表

本地 SQLite 版本里，三级表不是一开始就有的。`00001-collections.sqlite.sql` 最早只建了 `collections`（字段 `id`、`name`、`topic`，`name` 全局唯一）和 `collection_metadata`。到了 `00004-tenants-databases.sqlite.sql`，才引入租户与数据库：

- `tenants` 表只有 `id TEXT PRIMARY KEY` 一列，加一个 `UNIQUE (id)`。默认租户的 id 直接写死成字符串 `default_tenant`（脚本注释说得很清楚："The default tenant id is 'default_tenant' others are UUIDs"）。
- `databases` 表有 `id TEXT PRIMARY KEY`（全局唯一）、`name TEXT NOT NULL`（每个租户内唯一）、`tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE`，外加 `UNIQUE (tenant_id, name)`——保证同一租户下不能有重名数据库。默认数据库 id 是全零 UUID `00000000-0000-0000-0000-000000000000`，名字 `default_database`，挂在 `default_tenant` 下。
- `collections_tmp` 表把原来的 `collections` 迁过来，新增 `database_id TEXT NOT NULL REFERENCES databases(id) ON DELETE CASCADE`，唯一约束从 `UNIQUE (name)` 变成 `UNIQUE (name, database_id)`——集合名只在数据库内唯一，不同数据库可以有同名集合。

迁移的最后三步很有意思：`INSERT OR REPLACE` 默认租户与默认数据库，再把旧 `collections` 表的行连同全零 database_id 一起搬进 `collections_tmp`，`DROP TABLE collections`，最后 `ALTER TABLE ... RENAME TO collections`。这是一次在线表结构演进——老数据不丢，只是补上了层级归属。

### 外键链与级联删除

三级表的关系是一条链：`tenants.id ← databases.tenant_id`，`databases.id ← collections.database_id`。两条外键都声明 `ON DELETE CASCADE`，所以数据库层面的删除会自动带走下游行。第 9 个迁移 `00009-segment-collection-not-null.sqlite.sql` 又补了一刀：把 `segments.collection` 改成 `NOT NULL` 并保留 `REFERENCES collection(id)`——每个段必须归属一个集合，段不单独挂在库或租户上。

不过 chroma 的代码并没有完全依赖数据库的级联删除。`SqliteSysDb::delete_database` 做的是显式两阶段：先 `get_collections_with_conn` 把这个库下的所有集合查出来，逐个调 `delete_collection_with_conn`，然后才 `DELETE FROM databases WHERE name = $1 AND tenant_id = $2`。为什么要显式删集合而不是只删库？因为删集合不只是删一行目录记录，还要处理集合下的段、版本文件等资源——这些副作用必须在同一个事务里逐个完成。级联外键是最后的安全网，显式删除才是主路径。

### Spanner 版本的三级表

分布式版用 Spanner，表结构更厚。`0001-create_tenants.spanner.sql` 建 `tenants`，除了 `id` 主键，还有 `is_deleted`、`created_at`、`updated_at`、`last_compaction_time`、`resource_name`。`0002-create_databases.spanner.sql` 建 `databases`，字段 `id`、`name`、`tenant_id`、`is_deleted` 与两个时间戳。`0004-create_collections.spanner.sql` 建 `collections`，字段最全：`collection_id`、`name`、`dimension`、`database_id`、`database_name`、`tenant_id`、`is_deleted` 以及两个带 `allow_commit_timestamp=true` 的时间戳，主键是 `collection_id`。

注意集合表同时冗余了 `database_id`、`database_name`、`tenant_id` 三个字段——Spanner 版把完整层级路径烤进了集合行里，查询集合时不必再回连数据库表。这是与 SQLite 版不同的取舍：SQLite 版靠外键 join，Spanner 版靠冗余换查询简单。`is_deleted` 字段说明删除是软删除（打标志而非物理删行），与 SQLite 版物理删除不同。

### SysDb 门面：一个枚举，三种后端

`SysDb` 是一个枚举，变体有 `Grpc`、`Sqlite`、`Test`。每个方法都是同样的模式：匹配 self 的变体，把调用转发给对应实现。比如 `create_database` 把 `database_id: Uuid`、`database_name: DatabaseName`、`tenant: String` 转给 grpc/sqlite/test 三套；`create_collection` 接 tenant、database、collection_id、name、segments、configuration、schema、metadata、dimension、get_or_create 十个参数，同样三路转发。

`SysDb::Test` 分支在 `create_collection` 里直接构造一个 `Collection`——填好字段（`log_position: 0`、`version: 0`、各种运行期字段为 0 或 None、`database_id: DatabaseUuid::new()`），再塞进内存的 `test_sysdb`。这条分支说明集合对象本身与存储后端解耦：目录层只负责记录集合的元数据，实际的向量与文档在段和对象存储里。

### 三层身份怎么在请求里传

前端路由把三级名字放在 URL 路径里；gRPC 请求则把 tenant 与 database 放进消息字段。`SysDb::get_collections` 用 `GetCollectionsOptions` 把过滤条件打包——里面 `tenant: Option<String>`、`database_or_topology: Option<DatabaseOrTopology>` 是两级容器，`collection_id`/`collection_ids`/`name` 是集合级。这套结构让一次查询既能「列出某库下所有集合」，也能「按 uuid 取单个集合」，还能「按 tenant 跨库统计」。

`DatabaseName` 是个有意思的类型——`rust/types/src/database_name.rs` 里它是 `DatabaseName(String)` 的 newtype，`new()` 要求名字至少 3 个字符，`as_ref()` 取出字符串，`topology()` 用 `split_once('+')` 解析出 `+` 前的部分作为拓扑标记（`sysdb.rs` 的 `get_database` 据此决定是否路由到 mcmr client）。也就是说数据库名不只是标签，还编码了部署拓扑信息。`get_collections_to_gc` 带 `tenant: Option<String>` 过滤，回收任务可以按租户分批扫描集合，避免一次扫全库。

<figure class="wiki-viz" data-viz="chroma-tnt-tree" data-kind="tree-ops" data-title="Tenant、Database、Collection 上的遍历过程"></figure>

## 数据结构长什么样

### Collection 里的层级字段

`rust/types/src/collection.rs` 里的 `Collection` 结构体，把三级身份都带了：`tenant: String` 与 `database: String` 是明文名字，`database_id: DatabaseUuid` 是数据库的 uuid，`collection_id: CollectionUuid` 是集合自己的 uuid，此外还有 `name`。运行期字段用 `#[serde(skip)]` 标记，比如 `total_records_post_compaction`、`size_bytes_post_compaction`、`version_file_path`、`root_collection_id`、`lineage_file_path`、`compaction_failure_count`。这些字段不序列化进 JSON，只在进程内流转。

`CollectionUuid` 与 `DatabaseUuid` 都是对 `Uuid` 的 newtype 包装， derive 了 `Copy, Clone, Debug, Default, Deserialize, Eq, PartialEq, Ord, PartialOrd, Hash, Serialize`。`CollectionUuid::new()` 生成 v4 uuid，`storage_prefix_for_log()` 返回 `"logs/{uuid}"`——集合身份直接决定日志在对象存储里的前缀。名字可以改，`CollectionUuid` 不变，所以日志路径不随改名而失效。

### 段表与元数据表

`segments` 表（`00002`）有 `id`、`type`、`scope`、`topic`、`collection` 五列，`collection` 是指向集合的外键；`segment_metadata` 用 `(segment_id, key)` 做主键，值分 `str_value`、`int_value`、`float_value` 三列——元数据值按类型分列存储。第 9 个迁移把 `segments.collection` 改成非空，段从「可选归属」变成「必属一集合」。

`collection_metadata` 同理：主键 `(collection_id, key)`，值也按三种类型分列。这些元数据表是「集合/段的标签」——比如集合的配置曾经存在 collection_metadata 里，后来 `00007-collection-config.sqlite.sql` 才单独加配置列。

### 三级遍历的两条读路径

读集合时可以按名字，也可以按 uuid。`SysDb::get_collections` 接 `GetCollectionsOptions`，里面可带 `tenant`、`database_or_topology`、`collection_id`、`collection_ids`、`name` 等过滤条件。`get_collection_with_segments` 则按 `(database, collection_id)` 取集合连同它的段列表——注意它传的是 uuid 而不是名字，说明内部引用靠身份而非名字。

Spanner 版还有 `get_collection_by_crn`（按 tenant resource name + database + name 取集合），这是给跨区域名字解析用的：资源名（resource_name）是租户的稳定标识，名字可能会变。

### 三套 schema 的字段对照

把三张表按层级排一遍，差异一目了然。`tenants` 表在本地版只有 `id` 一列，在 Spanner 版多出 `is_deleted`、`created_at`、`updated_at`、`last_compaction_time`、`resource_name` 五列——`last_compaction_time` 让调度器知道每个租户上次合拢到哪，`resource_name` 是跨区域的稳定标识。`databases` 表两版都有 `id`、`name`、`tenant_id`，Spanner 版多两个时间戳和 `is_deleted`。`collections` 表差异最大：本地版靠 `database_id` 外键 join 回数据库表，Spanner 版直接冗余 `database_id`、`database_name`、`tenant_id` 三个字段，还带 `is_deleted` 与两个 commit timestamp。

这种差异不是随意的：本地版数据量小、单库事务廉价，走规范化设计省空间；Spanner 版跨区域查询昂贵，把层级路径烤进集合行，一次读就能拿到完整归属，不必三次往返。代价是改名或迁移时要同时更新冗余字段——这是用写入复杂度换读取简单。

### 默认租户与默认数据库

迁移脚本里写死了两个默认值：`default_tenant` 与 id 全零的 `default_database`。这是为了兼容早期的单用户用法——用户不指定 tenant/database 时，请求落到这对默认值上。`Collection` 结构体的 `Default` 实现里 `tenant`、`database` 都是空字符串，但真正入库时会被替换成默认值或用户指定的值。默认值是「三级层级向后兼容」的关键：老客户端只传集合名，服务端也能补全成完整的三层路径。

<figure class="wiki-viz" data-viz="chroma-tnt-diff" data-kind="state-diff" data-title="Tenant、Database、Collection 操作前后对比"></figure>

## 怎么实现的

### 建租户与建库

`SysDb::create_tenant` 接一个 `tenant_name: String`，转发给 grpc 或 sqlite 的 `create_tenant`。Spanner 版的租户表有 `resource_name` 字段——`update_tenant` 方法允许用 `tenant_id` 与新的 resource_name 更新它。这说明租户名字与资源名是两个概念：名字给人看，资源名给系统做跨区域定位。

`SysDb::create_database` 接 `database_id: Uuid`、`database_name: DatabaseName`、`tenant: String`。三层身份在这里一次性凑齐：数据库有全局唯一的 uuid，名字只在租户内唯一，租户由字符串指定。SQLite 实现把这个 id 存成 TEXT，Spanner 版同样用 STRING(MAX)。

### 建集合时把层级一次性写进去

`SysDb::create_collection` 是三级命名汇聚的地方。它同时接收 tenant、database、collection_id、name 与一堆集合属性。SQLite 实现的 `create_collection` 会先查数据库拿到 `database_id`（`00004` 之后 collections 表存的是 database_id 而不是名字），然后把 `Collection` 对象组装出来——名字、配置、schema、维度、tenant、database 都填进去。

`Collection` 里的 `tenant` 与 `database` 是冗余存的字符串字段，与 `database_id` 并存。这样一串请求进来时，前端不用为了拼集合信息再回查目录——集合对象本身就带着完整路径。

### 删库的两阶段

`SqliteSysDb::delete_database` 前面说过。这里补细节：它用 `self.db.get_conn().begin().await` 开一个事务，在这个事务里查集合、逐个删、最后删库行、`tx.commit()`。如果任何一步失败，整个事务回滚——不会出现「库删了但集合还在」的中间态。这是三级层级一致性的关键：`delete_collection_with_conn` 内部还会处理段的清理，虽然外键级联能兜底删行，但资源释放必须显式做。

`finish_database_deletion` 是分布式版的后置步骤——软删除打标之后，后台任务真正清理资源时调用它收尾。SQLite 版没有这个方法对应的实现（返回 `unimplemented` 或直接走本地逻辑）。

### 名字解析的边界

`validate_name` 这类校验只在建库时生效——已有的租户与数据库名字不会被反复校验。跨租户访问则由 `validate_collection_scope` 以 `NotFound` 拒绝：一个租户不能看到另一个租户的集合，即使它知道对方的 collection uuid。这是一种「用 NotFound 代替 Forbidden」的安全策略——不泄露资源是否存在。

<figure class="wiki-viz" data-viz="chroma-tnt-curve" data-kind="curve-plot" data-title="Tenant、Database、Collection 随参数变化的取舍"></figure>

## 一次操作里数据怎么变

集合身份的创建与库的删除是两条不同方向的路径：前者从零凑齐三级归属，后者把一棵子树连根拔起。把两条都走一遍，才能看清层级字段在事务边界里怎么流动。

建一个集合再删掉它所在的库，三级表的变化如下：

1. **起点**：`tenants` 有 `default_tenant`，`databases` 有全零 id 的 `default_database`（`tenant_id = default_tenant`），`collections` 为空。
2. **建租户**：`tenants` 插入一行新 id；`resource_name` 在 Spanner 版里同时填好。
3. **建库**：`databases` 插入一行新 uuid 的 id、`name = mydb`、`tenant_id` 指向新租户。
4. **建集合**：`collections` 插入一行，`id` 是新的 `CollectionUuid`、`name = docs`、`database_id` 指向 mydb 的 uuid；`collection_metadata` 写入 key-value 元数据。
5. **写段**：`segments` 插入一行，`collection` 指向步骤 4 的集合 id（非空）。
6. **删库**：`delete_database` 开事务，查出 mydb 下的 docs 集合，显式删集合（连带段），再 `DELETE FROM databases`，提交。此刻 `collections` 与 `segments` 中属于该库的行都没了。
7. **级联兜底**：如果有人绕过代码直接 `DELETE FROM databases`，外键 `ON DELETE CASCADE` 也会带走 `collections` 行——但段与版本文件的资源清理不会自动发生，所以要走代码路径。
8. **事务提交**：上面第 6 步的所有删除都在 `begin()` 到 `commit()` 之间；任何一步出错就回滚，绝不会出现「库没了集合还在」或「集合没了段还在」的中间态。这也是为什么 `delete_database` 不直接依赖外键级联——级联删行不经过事务里的资源清理逻辑。

名字解析这条读路径与写路径正好互补。`get_collection_by_crn` 拿 tenant resource name + database + name 三样去查集合：先从 resource_name 定位租户，再用 database 与 name 找集合。这条路径与按 uuid 的 `get_collection_with_segments` 并存——前者给人用的名字查，后者给系统用的身份查。`get_collections` 的 `DatabaseOrTopology` 枚举还能按拓扑过滤：`Topology` 变体从 database 名字里解析出 `+` 前的部分，跨区域扫描时用它做路由。一个删除请求从前端走到目录层，名字已经被翻译成 uuid，后续所有内部引用都不再依赖字符串。

反过来，重建目录或迁移数据时走的是相反方向：从一行的 `database_id` 回查 `databases` 表拿到名字与 `tenant_id`，再拼出完整的三层路径填进 `Collection` 对象。SQLite 版靠 join 完成（查询里把 databases 表连进来），Spanner 版因为集合行已经冗余了 `database_name` 与 `tenant_id`，一次读就够了。同一个逻辑在两套后端里走的路不同，但对外暴露的 `Collection` 结构完全一致——这就是门面枚举 `SysDb` 的价值：屏蔽后端的存储差异，向上只给一种集合视图。

## 关键取舍

**三级命名换隔离边界。** 多一层租户和多一层数据库，代价是每次请求都要解析三层路径、目录表多两次 join；收益是计费、配额、权限都能挂在租户上，库可以作为逻辑分组，集合名只在同一库内唯一。

**SQLite 用外键 + 显式删除，Spanner 用冗余 + 软删除。** 本地版追求结构简单，靠外键约束保证层级完整、靠事务保证删库一致性；分布式版把层级路径冗余进集合行、用 `is_deleted` 打标，换取跨区域查询的便利与删除的可恢复性。

**名字与 uuid 并存。** 对外用名字（可读、可变），对引用用 uuid（稳定、不可变）。`CollectionUuid::storage_prefix_for_log()` 让日志路径只依赖 uuid，所以集合改名不影响已有日志与段的定位。

**用 NotFound 拒绝跨租户访问。** 不告诉调用方「资源存在但你没权限」，而是直接说「没这个资源」，避免泄露存在性。

**规范化的 SQLite 与冗余的 Spanner。** 本地版把层级拆成三张外键相连的表，查询靠 join；分布式版把层级烤进集合行，查询只需一次读。两者没有优劣之分，是不同部署规模下的取舍。

**默认值的兼容成本。** 写死 `default_tenant` 与全零数据库 id 让老客户端只传集合名也能工作，代价是每套迁移脚本都要记得插入这两行——漏了就会让老请求撞上「库不存在」。

**显式删除优先于级联。** 外键级联是最后的安全网，不是主路径。真正的资源清理必须在代码里逐层做，这要求 `delete_database` 自己查询、自己开事务、自己删集合，逻辑更重但更可控。

## 边界与常见误解

- **误解：集合是顶层对象。** 不。所有集合都归属某个 database，所有 database 都归属某个 tenant；请求路径里三层都得有。
- **误解：删库只删一行。** 不。`SqliteSysDb::delete_database` 会先逐个删库下所有集合（连同段与资源），再删库行，全程在一个事务里。
- **误解：集合名全局唯一。** 早期 `00001` 迁移确实是 `UNIQUE (name)`，但 `00004` 之后变成 `UNIQUE (name, database_id)`——集合名只在数据库内唯一。
- **误解：跨租户访问会返回 403 Forbidden。** 不。`validate_collection_scope` 返回 `NotFound`，故意不泄露资源是否存在。
- **误解：Spanner 版集合表只存 database_id。** 不。它同时冗余了 `database_id`、`database_name`、`tenant_id` 三个字段，还有 `is_deleted` 软删除标志。
- **误解：默认租户 id 也是 uuid。** 不。`00004` 迁移写死 `default_tenant` 这个字符串作为默认租户 id，默认数据库的 id 才是全零 uuid。
- **误解：删库靠外键级联就够了。** 不。外键只能删行，段与版本文件的资源释放要靠 `delete_database` 里显式逐个删集合来触发。
- **误解：租户名与资源名是一回事。** 不。Spanner 版租户表同时有 `id` 与 `resource_name`，`update_tenant` 能单独改资源名；跨区域定位靠稳定的资源名，而不是会变的名字。

三级层级里最容易踩的坑，是把「名字唯一」误当成「身份唯一」。集合名只在数据库内唯一，数据库名只在租户内唯一，只有 uuid 是全局唯一的。任何跨请求的引用——日志路径、段归属、版本文件——都用 uuid；名字只出现在用户入口处。理解这一点，前面那些「为什么改了名引用还有效」「为什么删库要按 uuid 查集合」的问题就都通了。

<figure class="wiki-viz" data-viz="chroma-tnt-layout" data-kind="struct-layout" data-title="Tenant、Database、Collection 的存储结构排布"></figure>

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/sysdb/src/sysdb.rs` | `SysDb` | 三级命名操作的门面枚举 |
| `rust/sqlite/migrations/sysdb/00004-tenants-databases.sqlite.sql` | `tenants`、`databases` | 本地版三级建表与默认租户/库 |
| `rust/sysdb/src/sqlite.rs` | `delete_database` | 删库两阶段与事务 |
| `rust/spanner-migrations/migrations/0004-create_collections.spanner.sql` | `collections` | 分布式版集合表与层级冗余字段 |
| `rust/types/src/collection.rs` | `Collection`、`CollectionUuid` | 集合对象与身份类型 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)
- [Chroma 官方文档：Tenants and Databases](https://docs.trychroma.com/docs/concepts)
- [SQLite 外键 ON DELETE CASCADE 文档](https://www.sqlite.org/foreignkeys.html)

## 与主核 / AI 的关系

三级命名对应主核 catalog 的 database/schema/table 层级：都是「逻辑分组 → 容器 → 数据表」的三段式。区别是主核用 schema 做命名空间并追踪对象依赖，chroma 用 tenant/database 做资源隔离边界，且没有跨层依赖追踪。

对 agent 工程的启示有两条。其一，**身份与名字分离**：agent 操作长期资源时，引用要用稳定 id；名字给人看，可以变。其二，**层级删除要显式处理资源**：外键级联只能删行，真正的资源释放必须在代码里逐层做——否则会留下一堆孤儿对象。
