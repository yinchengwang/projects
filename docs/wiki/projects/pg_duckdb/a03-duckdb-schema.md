---
project: pg_duckdb
feature: duckdb-schema
title: DuckDB schema 的创建与表映射
page_type: feature
schema_version: 2
refs:
  - path: src/pgduckdb_metadata_cache.cpp
    symbols: [IsExtensionRegistered, BuildDuckdbOnlyFunctions, IsDuckdbOnlyFunction, schema_oid, duckdb_only_functions]
  - path: src/catalog/pgduckdb_transaction.cpp
    symbols: [SchemaItems::GetTable, PostgresTransaction::GetSchema, PostgresContextState, QueryEnd]
  - path: src/catalog/pgduckdb_table.cpp
    symbols: [PostgresTable::SetTableInfo, PostgresTable::GetScanFunction]
  - path: src/pgduckdb_ruleutils.cpp
    symbols: [pgduckdb_db_and_schema, pgduckdb_relation_name, pgduckdb_get_tabledef, pgduckdb_function_name]
  - path: src/pgduckdb_types.cpp
    symbols: [ConvertPostgresToDuckColumnType, ConvertPostgresToBaseDuckColumnType, CreateUnsupportedPostgresType, GetPostgresDuckDBType]
  - path: src/pgduckdb_ddl.cpp
    symbols: [WrapQueryInDuckdbQueryCall, EntrenchColumnsFromCall, duckdb_create_table_trigger, DuckdbHandleDDLPre]
---

# DuckDB schema 的创建与表映射

## 先讲个场景

一位刚装好 pg_duckdb 的 DBA 想看看到底发生了什么。他在 psql 里依次敲：

```sql
CREATE TABLE public.t (id int, name text, price numeric(10,2));
INSERT INTO public.t VALUES (1, 'a', 9.90);
SELECT count(*) FROM duckdb.query('SELECT * FROM public.t');
```

第二句进去三行数据，第三句返回 3。他接着敲 `\dn` 和 `\dt`，看到的是 Postgres 自己那套名字：schema `public`、表 `t`。他再敲 `\d duckdb.*`，看到一堆类型和函数，看不到任何一张叫 `t` 的表。

于是他问了三个问题：

1. **Postgres 的表没有复制到任何地方，DuckDB 是怎么"看见"它的？** 如果没看见，那条 `SELECT * FROM public.t` 里的 `public.t` 是谁解析的？
2. **`duckdb` 这个 schema 里为什么装的是类型和函数，而不是 DuckDB 的库？** 那 DuckDB 那边的库叫什么？
3. **为什么 `SELECT * FROM duckdb.query(...)` 不能直接 `SELECT *`，而要写 `r['col']`？** 返回的这个"行"到底是个什么东西？

三个问题指向同一层东西：**两侧目录之间的映射**。Postgres 有 `pg_namespace` / `pg_class` / `pg_attribute` 三张目录表，DuckDB 有 catalog / schema / table 三层 `CatalogEntry`。让 DuckDB 的执行器直接读 `pg_class` 是不可能的——它要的是 `TableCatalogEntry`，要 `GetColumns()` 返回的 `ColumnList`，要 `GetScanFunction()` 返回一个表函数。所以 pg_duckdb 做的事是：**在 DuckDB 的目录树里凭空造一个库，让这个库的每一次 `LookupEntry` 都当场去 Postgres 目录里现查一遍**。

`duckdb.query` 则是这套映射的反向使用：它把一段 SQL 文本原样交给 DuckDB，返回类型写成 `SETOF duckdb.row`，让 Postgres 的解析器有一个具体的行类型可以挂。这个"行"不是元组，是一个占位符；`r['col']` 是唯一能把它拆成列的写法。

## 一句话职责

`duckdb schema` 这套机制由三块咬合而成：**DuckDB 侧**用 `PostgresCatalog` / `PostgresSchema` / `PostgresTable` 三个 `CatalogEntry` 子类把 Postgres 的 schema 与表映射成 DuckDB 的目录项，映射是惰性的、每查询重建的；**Postgres 侧**用 `pgduckdb::cache` 这一个静态结构记住 `duckdb` schema 的 OID、一族"假类型"的 OID、`duckdb` 表访问方法的 OID 和一份 54 个 `duckdb_only_functions` 的 OID 名单；**两侧之间的桥**是 `pgduckdb_db_and_schema` 那五条名字映射分支和 `ConvertPostgresToDuckColumnType` 那张类型映射表。

## 机制是什么

### 它解决什么

三个硬约束，每一个都要求"目录不能拍快照、必须现查"：

1. **DuckDB 的执行器只认自己的目录对象。** 无论是 binder 解析 `FROM t`、优化器做列裁剪、还是执行器建扫描，拿到的都必须是 `duckdb::TableCatalogEntry &`。它不会去问"这张表在 Postgres 里长什么样"，它只问 `GetColumns()`。所以 Postgres 的每一张可被 DuckDB 读到的表，都必须在某个时刻被包装成一个 `TableCatalogEntry`。
2. **Postgres 的目录是活的。** 表可以被 `ALTER TABLE` 加列、可以被 `DROP`、可以被另一个会话换掉列类型。如果初始化时把 `pg_class` 拍一份快照塞进 DuckDB 的目录树，那么第一个 `ALTER TABLE` 之后它就错了，而且错得很隐蔽：DuckDB 按旧的列类型去拆 Postgres 的元组槽，读到的是错位的字节。所以映射的粒度不能是"一次"或"一个 backend"，只能是"一次查询"。
3. **有些返回类型在 Postgres 里根本不存在。** `SELECT * FROM read_parquet('x.parquet')` 这条 SQL 要能通过 Postgres 的 parse analysis，`read_parquet` 就必须在 `pg_proc` 里有一条记录、有一个具体的返回类型。DuckDB 的 STRUCT / MAP / UNION / VARIANT 在 Postgres 的类型系统里没有对应物，所以扩展脚本先造了六个"假类型"：`duckdb.row`、`duckdb.struct`、`duckdb.map`、`duckdb.union`、`duckdb.variant`、`duckdb.unresolved_type`，各自还有一个数组类型。它们的输入输出函数一律 `elog(ERROR)`——**它们只服务于解析期，永远不该有值**。

### 它不解决什么

- **不复制数据。** `PostgresTable` 里没有一行数据，只有 `rel`、`snapshot`、`cardinality` 和一个 `ColumnList`。真正的读取发生在 `GetScanFunction()` 返回的 `PostgresScanTableFunction()` 里，由 `PostgresTableReader` 从 Postgres 拉行。
- **不镜像 DDL 的双向性。** Postgres 建表时不会顺手在 DuckDB 里建表（只有 `USING duckdb` 的表才会）；反过来，DuckDB 侧的目录项也不会在 Postgres 里留下任何记录。
- **不把 DuckDB 的 catalog 暴露成 Postgres 的 schema。** Postgres 里的 `duckdb` schema 是一个普通 namespace，装的是类型、函数、`duckdb.extensions` 登记表和事件触发器。它与 DuckDB 那个被 `ATTACH` 进来的库只是**重名**，没有从属关系。
- **不做名字的自由翻译。** 只有以 `ddb$` 开头的 Postgres schema 才编码了"DuckDB 的哪个库、哪个 schema"；普通 schema 就是同名映射（`public` 与 `pg_temp` 两个特例除外）。
- **不保证类型无损。** `NUMERIC` 精度超过 38 位会被拒绝，除非显式打开降级开关；多精度整数族是向上对齐到"装得下"的那个 Postgres 类型，而不是原样保留。

### 上下游是谁

- **上游**：planner 钩子的 `ContainsDuckdbItems` 用 `IsDuckdbTable(rte->relid)` 判断要不要下推、用 `IsDuckdbOnlyFunction(funcid)` 判断函数是否是 DuckDB 专属；parser 里的 `DuckdbSubscriptTransform` 处理 `r[e]` 时第一件事就是 `IsExtensionRegistered()`；DDL 前置钩子 `DuckdbHandleDDLPre` 用 `IsDuckdbSchemaName` 决定 `ddb$` schema 里的表默认用哪个表访问方法。
- **下游**：DuckDB 的 `Catalog::LookupSchema` / `SchemaCatalogEntry::LookupEntry` / `TableCatalogEntry::GetScanFunction` 三个虚函数；Postgres 的 syscache（`PROCNAMEARGSNSP`、`AMNAME`、`TYPENAMENSP`、`AUTHNAME`）与 `RangeVarGetRelid`。
- **邻居**：a02 讲的 `DuckDBManager::InitializeDatabase` 里那句 `ATTACH DATABASE 'pgduckdb' (TYPE pgduckdb)` 就是把这套 catalog 挂进实例。本页讲挂进去之后它怎么回答"有没有这个 schema、有没有这张表、这一列是什么类型"。

## 数据结构长什么样

### 同一个问题，两侧各有一份答案

映射的全部内容可以先压成一张对照表。左边是 DuckDB 问的问题，中间是它拿到的对象，右边是 Postgres 侧真正回答问题的系统目录：

| DuckDB 问的 | 拿到的对象 | Postgres 侧真正的答案 |
|---|---|---|
| 有没有 schema `public` | `PostgresSchema` | `get_namespace_oid` / `pg_namespace` |
| schema 里有没有表 `t` | `PostgresTable` | `RangeVarGetRelid` → `pg_class` |
| 表 `t` 有哪些列、什么类型 | `ColumnList` | `RelationGetDescr` → `pg_attribute` |
| 表 `t` 大概多少行 | `cardinality`（`double`） | `estimate_rel_size` |
| 怎么读表 `t` | `PostgresScanTableFunction()` | `PostgresTableReader` 起一条 `SELECT ... FROM ONLY <rel>` |
| 函数 `read_parquet` 是谁的 | `IsDuckdbOnlyFunction` 的布尔值 | `pg_proc` 的 OID 在不在名单里 |

关键在最后两列的对应关系：**每一条都是"现查"，没有一条是缓存下来的**。缓存里只有 OID 与名单（下一节），列与行永远现查。

<figure class="wiki-viz" data-viz="pgduckdb-schema-name-mapping" data-kind="flow-chart" data-title="pgduckdb_db_and_schema 的五条分支：public 映射到默认库的 main，pg_temp 映射到 pg_temp.main，ddb$xxx 走转义解码"></figure>

### `pgduckdb::cache` 的十七个字段分四族

`src/pgduckdb_metadata_cache.cpp` 里那一个匿名 struct 是整个 Postgres 侧的"我知道什么"：

| 族 | 字段 | 用途 |
|---|---|---|
| 门禁 | `valid`、`version`、`installed`、`initializing` | 决定能不能读其余字段、什么时候重算、扩展装没装、当前是否正在初始化 |
| 身份 | `extension_oid`、`schema_oid` | `pg_extension` 里本扩展的 OID；`duckdb` schema 的 OID |
| 类型 | `row_oid`、`struct_oid`、`unresolved_type_oid`、`union_oid`、`map_oid`、`variant_oid`、`json_oid`、`struct_array_oid`、`union_array_oid`、`map_array_oid`、`variant_array_oid` | 十一个假类型的 OID，供类型映射与下标变换比对 |
| 能力 | `table_am_oid`、`postgres_role_oid`、`duckdb_only_functions` | `duckdb` 表访问方法的 OID、权限闸门角色 OID、54 个专属函数的 OID 列表 |

四个门禁字段里最容易被忽略的是 `initializing`。它的注释解释了一条真实的递归：初始化 cache 时会调 `InitUserDataCache()`，后者末尾调 `StartBackgroundWorkerIfNeeded()`，某些路径下这会触发一次查询，而查询进 planner 钩子第一件事就是 `IsExtensionRegistered()`。**如果不设这个标志，第一次初始化就会无限递归。** 所以 `initializing` 为真时函数直接 `return false`——"正在初始化"被当成"还没装"。

`version` 是一个只增不减的计数器，每次重算 `cache.version++`。它存在的理由是给外部一个"这份判断有没有过期"的廉价判据，`CacheVersion()` 直接把它返回出去；后台目录同步用它比对自己上次看到的版本。

### 六个假类型，输入输出全是错误

`duckdb.row` 在扩展脚本里的定义值得整段看：

```sql
CREATE TYPE duckdb.row (
    INTERNALLENGTH = VARIABLE,
    INPUT = duckdb.row_in,
    OUTPUT = duckdb.row_out,
    SUBSCRIPT = duckdb.row_subscript
);
```

四个成员各司其职：`INTERNALLENGTH = VARIABLE` 让 Postgres 允许它是一个变长"值"（实际上从不存在值）；`INPUT` 与 `OUTPUT` 是 `duckdb_row_in` / `duckdb_row_out`，两个函数的函数体都是一句 `elog(ERROR, ...)`——**这个类型不可构造、不可打印**；`SUBSCRIPT` 指向 `duckdb_row_subscript`，它返回一张 `SubscriptRoutines` 表，让 `r['col']` 这种写法能通过 parse analysis。

这一条设计直接解释了本页开头的第三个问题：`duckdb.query(...)` 的返回类型是 `SETOF duckdb.row`，你拿到的是"行"这个抽象类型，Postgres 不知道它有几列、列叫什么，所以只能靠 `r['col']` 在**类型层面**索引；真正把它变成列的工作发生在 deparse 阶段（第九节）。

### 目录项的容器：`PostgresContextState` 的三个字段

`src/catalog/pgduckdb_transaction.hpp` 里的两个类构成了 DuckDB 侧的容器：

```cpp
class SchemaItems {
    duckdb::string name;
    duckdb::unique_ptr<PostgresSchema> schema;
    duckdb::unordered_map<duckdb::string, duckdb::unique_ptr<PostgresTable>> tables;
};

class PostgresContextState : public duckdb::ClientContextState {
    duckdb::unordered_map<duckdb::string, SchemaItems> schemas;
    void QueryEnd() override;
};
```

`schemas` 挂在 **ClientContext** 的 registered state 上，不是挂在事务上、也不是挂在 backend 上。`QueryEnd()` 的全部实现就是 `schemas.clear()`。所以这些目录项的生命周期是**一条 DuckDB 查询**：查询开始前没有，查询结束后全没。这就是第二节里"不能拍快照"那条约束在代码上的落点——代价是每次查询都要重查一次 `pg_class`，收益是永远不会读到已经死掉的 relid。

## 怎么实现的

### 第一步：`IsExtensionRegistered` 的三道前置返回

这是全页被调用次数最多的函数，也是分支最多的函数。真正建 cache 之前有四道门：

```cpp
if (cache.valid) {
    return cache.installed;
} else if (cache.initializing) {
    return false;
}

if (IsAbortedTransactionBlockState()) {
    elog(WARNING, "pgduckdb: IsExtensionRegistered called in an aborted transaction");
    return false;
} else if (!IsTransactionState()) {
    return false;
} else if (!ActiveSnapshotSet() && ActivePortal == nullptr) {
    return get_extension_oid("pg_duckdb", true) != InvalidOid;
}
```

四道门的语义各不相同，逐条看：

- **`cache.valid` 为真**：这是唯一会走"读缓存"的路径，返回 `cache.installed`。注意 `valid=true` 与 `installed=false` 是允许同时成立的——"我确认过扩展没装"本身也是一个有效的缓存结果。
- **`cache.initializing` 为真**：防递归，见上一节。
- **事务已中止**：此刻任何 catalog 访问都会再抛一次错、把原始错误冲掉，所以发一条 `WARNING` 后返回假。注释写得很直白："We need to run `get_extension_oid` in a valid transaction"。
- **不在事务里**：同样没法查。
- **没有活动快照、也没有活动 portal**：这条分支不建缓存，只是当场查一次 `get_extension_oid`。原因是 syscache 扫描需要一个可见性快照，而某些调用点（例如某些退出路径）没有。**这一条是"能用一次"与"能缓存"的分界**：不满足缓存条件时降级成单次查询，而不是报错。

<figure class="wiki-viz" data-viz="pgduckdb-schema-cache-fill" data-kind="step-machine" data-title="IsExtensionRegistered 的九个推进点：四道前置返回、一道 CREATE EXTENSION 门、一次填充、最后两行开关"></figure>

### 第二步：正在跑自己那条 `CREATE EXTENSION` 时不许缓存

过了四道门，还有第五道，也是最精妙的一道：

```cpp
static Oid creating_pgduckdb_extension_oid = InvalidOid;
if (creating_extension && CurrentExtensionObject == creating_pgduckdb_extension_oid) {
    return false;
}
```

它要防的是一个"自食其果"的场景。`CREATE EXTENSION pg_duckdb` 的脚本很长，跑到一半时 `pg_extension` 里已经有本扩展的行（所以 `get_extension_oid` 会成功），但后面的对象——包括 `CREATE ACCESS METHOD duckdb`——还没建出来。如果这时候把 cache 建起来，`cache.table_am_oid` 会被填成 `InvalidOid`（也就是 0）。

后果不是"少一个 OID"这么轻。`IsDuckdbTable(Form_pg_class relation)` 的实现是 `relation->relam == cache.table_am_oid`。当 `cache.table_am_oid` 是 0 时，**所有 `relam = 0` 的关系都会被判定成 DuckDB 表**——序列的 `relam` 就是 0。更糟的是失效回调只订阅了 `pg_namespace` 上的 `duckdb` schema，脚本后面建 AM 这件事根本不会让它失效，于是这份错误的 cache 会一直有效到有人 DROP 掉 `duckdb` schema 为止。

所以这段代码的策略是：**在脚本执行期间一律不缓存，让第一次调用发生在脚本结束之后**。后面那个 `if (creating_extension && CurrentExtensionObject == extension_oid)` 分支（在 `get_extension_oid` 之后）是为了把这条判断做便宜——脚本里会有几十上百次钩子调用，每次都 `strcmp` 扩展名太浪费，所以第一次命中后把 OID 记进 `creating_pgduckdb_extension_oid`，后续直接比 OID。这段维护性注释交代得很清楚：它只在 `creating_extension` 为真时被读，所以命令结束后不需要重置。

### 第三步：失效回调只能挂在 `pg_namespace` 上

`cache` 的失效监听是一处妥协：

```cpp
callback_is_configured = true;
schema_hash_value = GetSysCacheHashValue1(NAMESPACENAME, CStringGetDatum("duckdb"));
CacheRegisterSyscacheCallback(NAMESPACENAME, InvalidateCaches, (Datum)0);
```

理想情况下应该订阅 `pg_extension` 的变化，但**Postgres 没有 `pg_extension` 的 syscache**，只有 heap 表。所以退而求其次：订阅 `pg_namespace` 的 `NAMESPACENAME` 缓存，并用 `GetSysCacheHashValue1` 预先算出 `"duckdb"` 这个名字的哈希值。回调第一行就是比哈希：

```cpp
if (hash_value != schema_hash_value) { return; }
if (!cache.valid) { return; }
```

两个提前返回把绝大多数无关的 namespace 变更挡在门外。真正的清除动作是四句：`initializing = false`、`valid = false`、如果原来 `installed` 就 `list_free` 那份函数名单并把 `extension_oid`、`table_am_oid`、`postgres_role_oid` 三个 OID 置为 `InvalidOid`。

**这里有一个可以预判的缺口**：`ALTER EXTENSION pg_duckdb UPDATE` 不改变 `duckdb` schema 的名字，所以不会触发这个回调。源码注释自己承认了这一点（"This is not perfect, as it doesn't cover extension updates"）。实践中的后果是：升级扩展后，正在运行的 backend 可能还拿着旧版本的类型 OID 名单，直到它重新连一次或有人动一下 `duckdb` schema。这不是本页要解决的问题，但它是"为什么 PG 侧必须有一份缓存"的代价本身。

### 第四步：一次把 OID 取齐，顺序也是语义

`cache.valid = true` 之前的填充是一段直线代码，顺序不能换：

1. `cache.extension_oid = extension_oid;` 与 `cache.installed = ...`——先定"装没装"，后面所有 OID 查询都以此为前提。
2. `cache.version++`——版本号在填充**之前**自增。这样即使后面某一步抛错，一个"尝试过"的信号也留下了，下一次调用不会误以为版本没变。
3. `if (cache.installed) { InitUserDataCache(); ... }`——用户数据缓存（MotherDuck 的 server / user mapping OID）在这里初始化。
4. `BuildDuckdbOnlyFunctions();`——建 54 个函数名的 OID 名单。
5. `cache.table_am_oid = GetSysCacheOid1(AMNAME, ...)` 与 `cache.schema_oid = get_namespace_oid("duckdb", false)`。
6. 十一个类型 OID 全部用 `GetSysCacheOid2(TYPENAMENSP, ..., 名字, cache.schema_oid)` 取——注意第二个参数是 schema OID，**限定在 `duckdb` schema 里找**，避免同名的 `json` 之类被误取。
7. `postgres_role_oid`：配置为空串就用 `BOOTSTRAP_SUPERUSERID`；配置了但查不到，先 `WARNING` 再回退到 `BOOTSTRAP_SUPERUSERID`。
8. `cache.valid = true; cache.initializing = false;`——最后两行才是"这份 cache 可读"的开关。

第 3 步与第 4 步的先后是有讲究的：`InitUserDataCache()` 可能触发查询，而查询会重新进 `IsExtensionRegistered`。此时 `valid` 还是假、`initializing` 为真，所以那次递归调用会走"正在初始化"分支返回假——**它看到的是一个"扩展没装"的世界，而不是一个"扩展装了但名单还没建"的半成品世界**。如果反过来先建名单再初始化用户数据缓存，递归调用看到的 `valid` 依旧为假，效果相同；真正不能容忍的是把 `valid = true` 提前——那会让递归调用在名单还是 `NIL` 的状态下认为一切就绪，于是 `read_parquet` 被当成普通 Postgres 函数，查询直接报"函数不存在"。

### 第五步：`BuildDuckdbOnlyFunctions` 的三重过滤

这份名单是"哪些函数只能由 DuckDB 执行"的唯一答案，构造过程比看上去严谨：

```cpp
const char *function_names[] = {"read_parquet", "read_csv", ..., "map_values"};

for (uint32_t i = 0; i < lengthof(function_names); i++) {
    CatCList *catlist = SearchSysCacheList1(PROCNAMEARGSNSP, CStringGetDatum(function_names[i]));
    for (int j = 0; j < catlist->n_members; j++) {
        HeapTuple tuple = &catlist->members[j]->tuple;
        Form_pg_proc function = (Form_pg_proc)GETSTRUCT(tuple);
        if (getExtensionOfObject(ProcedureRelationId, function->oid) != cache.extension_oid) {
            continue;
        }
        MemoryContext oldcontext = MemoryContextSwitchTo(TopMemoryContext);
        cache.duckdb_only_functions = lappend_oid(cache.duckdb_only_functions, function->oid);
        MemoryContextSwitchTo(oldcontext);
    }
    ReleaseSysCacheList(catlist);
}
```

三重过滤，每一重都必要：

- **按名字查而不是按 OID 硬编码。** OID 在不同数据库里不同，扩展升级重装后也会变，所以只能按名字找。
- **`PROCNAMEARGSNSP` 是按"名字 + 参数类型 + schema"索引的列表缓存**，同名函数可能有多条重载。所以外层是数组遍历、内层是列表遍历，双重循环。
- **`getExtensionOfObject(ProcedureRelationId, function->oid) != cache.extension_oid` 这一句是关键。** 用户可以自己建一个叫 `read_parquet(text)` 的函数，它也躺在 `pg_proc` 里、也会被上面那条 syscache 查到。只有"属于本扩展"的才进名单。**没有这一句，用户随便定义一个同名函数就能把查询劫持到 DuckDB 上去。**

内存上下文那两句不是风格问题：`cache` 要跨事务活，而当前内存上下文是事务级的，事务一结束就整块释放。所以每次 `lappend_oid` 之前都切到 `TopMemoryContext`，之后再切回来。注释只有一句"the cache needs to outlive the current transaction"，但它是这份名单能一直有效的唯一原因。

第四个细节是 `lappend_oid` 本身：名单是 `List *`，`IsDuckdbOnlyFunction` 的实现是一次线性 `foreach_oid`。源码注释主动记了这笔账——"if this list ever becomes large we should consider using a different datastructure (e.g. a hash table). For now using a list is fine though." 54 个元素的线性扫描，在一次查询里会被 binder 调用成百上千次，仍然是纳秒级；换成哈希表就得处理"名字到 OID 到集合"的两级结构，不值得。

顺带说清名单的边界：它收录的是"**返回 `duckdb.row` 的行函数**与**只能在 DuckDB 里求值的标量/聚合函数**"，从 `read_parquet`、`read_csv`、`read_json`、`delta_scan`、`iceberg_scan` 这类表函数，到 `json_*` 一族、`map_*` 一族、`strftime` / `time_bucket` 这类时间函数，再到 `query` / `view` 两个"入口函数"。**新增一个 DuckDB 专属函数时，必须同时改扩展脚本（`CREATE FUNCTION`）和这个数组。** 漏改的后果不是报错，而是那个函数被当成普通 Postgres 函数去执行，最终撞上 `duckdb_only_function` 的 `elog(ERROR)`——错误信息会指向"只能由 DuckDB 执行"，而不会告诉你"名单忘了加"。

### 第六步：Postgres 的表怎么变成 DuckDB 的目录项

DuckDB 的 binder 解析 `FROM public.t` 时，调用链是 `PostgresCatalog::LookupSchema` → `PostgresTransaction::GetCatalogEntry(SCHEMA_ENTRY, "public", "")` → `PostgresSchema::LookupEntry` → `PostgresTransaction::GetCatalogEntry(TABLE_ENTRY, "public", "t")`。最后一跳的代码很短：

```cpp
auto context_state = context.lock()->registered_state->GetOrCreate<PostgresContextState>("pgduckdb");
auto schemas = &context_state->schemas;
auto it = schemas->find(schema);
if (it == schemas->end()) { return nullptr; }

auto &schema_entry = it->second;
return schema_entry.GetTable(name);
```

两个分支值一提。**schema 找不到就返回 `nullptr`，而不是现建一个**——这意味着 DuckDB 里 `CREATE SCHEMA` 到 `pgduckdb` 库上不会自动"创建"一个 Postgres schema，而是在更上层被 `PostgresCatalog::CreateSchema` 的 `NotImplementedException` 拦下。反过来，`GetSchema`（schema 层）是**会现建**的：查 map、miss 就 `make_uniq<PostgresSchema>` 塞进去。所以 `PostgresSchema` 是"见一次建一次、查询结束就扔"的缓存壳，`PostgresTable` 才是真正回答"表长什么样"的对象。

`GetTable` 的四步是一条完整的惰性链路：

1. 先查 `tables` map，命中直接返回。
2. `GetRelidFromSchemaAndTable(name, entry_name)`：把 schema 名与表名塞进 `makeRangeVarFromNameList`，再 `RangeVarGetRelid(rangevar, AccessShareLock, true)`。第三个参数 `true` 是 `missing_ok`，**表不存在时返回 `InvalidOid` 而不是报错**——这一点很重要，因为 DuckDB 的 binder 会用"返回空"来表达"没有这张表"，从而给出自己的 `Catalog Error`。
3. `PostgresTable::OpenRelation(rel_oid)`：内部把 `CurrentResourceOwner` 临时换成 `TopTransactionResourceOwner` 再调 `relation_open`。注释解释了为什么必须这样：**打开关系时用的 resource owner 必须与关闭时一致**，而 DuckDB 的扫描可能在别的 resource owner 上下文里结束，所以统一钉在 `TopTransactionResourceOwner` 上。
4. `SetTableInfo(info, rel)` + `EstimateRelSize(rel)` + `make_uniq<PostgresTable>(...)`。

`SetTableInfo` 是逐列转类型的地方，它本身就是类型映射的入口：

```cpp
auto tupleDesc = RelationGetDescr(rel);
const auto n = GetTupleDescNatts(tupleDesc);
for (int i = 0; i < n; ++i) {
    Form_pg_attribute attr = GetAttr(tupleDesc, i);
    auto col_name = duckdb::string(GetAttName(attr));
    auto duck_type = ConvertPostgresToDuckColumnType(attr);
    info.columns.AddColumn(duckdb::ColumnDefinition(duckdb::Identifier(col_name), duck_type));
    pd_log(DEBUG2, "(DuckDB/SetTableInfo) Column name: '%s', Type: %s", ...);
}
```

注意这里**没有跳过 `attisdropped` 的列**——它按 `natts` 全量遍历。这与 `pgduckdb_get_tabledef` 那条路径（跳过被删列）不同，因为这里的语义是"让 DuckDB 看到与 Postgres 元组槽完全一致的列布局"，删列留下的空洞必须保留，否则下标会错位。

`EstimateRelSize` 只在 `relkind` 属于"有表访问方法"或索引时才调 `estimate_rel_size`，否则返回 0。理由很实际：视图、外部表之类没有块数概念，问 `estimate_rel_size` 会得到无意义的值，而 0 会让 DuckDB 的优化器把它当成小表、优先广播，反而是更安全的默认。

### 第七步：PG 列类型到 DuckDB 逻辑类型，两段映射

`ConvertPostgresToDuckColumnType` 只做两件事：先取基类型，再按维度包 `LIST`。真正的 switch 在 `ConvertPostgresToBaseDuckColumnType` 里：

```cpp
int32 type_modifier = attribute->atttypmod;
Oid typoid = pg::GetBaseTypeAndTypmod(attribute->atttypid, &type_modifier);
switch (typoid) {
case BOOLOID:
case BOOLARRAYOID:
    return duckdb::LogicalTypeId::BOOLEAN;
...
```

第一个值得注意的细节是 **`pg::GetBaseTypeAndTypmod` 先剥掉 domain**。Postgres 的 domain 是一个带约束的别名类型，DuckDB 没有这个概念；不剥掉就会落到 `default` 分支变成 unsupported。剥掉之后 domain 的约束在 DuckDB 侧就不存在了——这是一个已知的语义损失，DuckDB 只看到基类型。

第二个细节是 **数组 OID 与标量 OID 并列写在同一个 case 里**。`BOOLOID` 与 `BOOLARRAYOID` 都返回 `BOOLEAN` 而不是 `LIST(BOOLEAN)`，因为数组的外层 `LIST` 由第二段按 `attndims` 统一加。这样写的好处是**标量与数组的类型映射不可能漂移**：改一处就同时改了两种形态。如果另开一个"数组版本"的 switch，两份表迟早会不一致。

映射的主体是一张可以背下来的表：

| Postgres 类型 | DuckDB 逻辑类型 | 备注 |
|---|---|---|
| `bool` | `BOOLEAN` | |
| `"char"`（`CHAROID`） | `TINYINT` | 内部单字节类型，不是 `char(n)` |
| `int2` / `int4` / `int8` | `SMALLINT` / `INTEGER` / `BIGINT` | 一一对应 |
| `text` / `varchar` / `bpchar` | `VARCHAR` | 三者合并，长度约束不传 |
| `date` / `time` / `timetz` | `DATE` / `TIME` / `TIME_TZ` | |
| `timestamp` / `timestamptz` | `TIMESTAMP` / `TIMESTAMP_TZ` | |
| `interval` | `INTERVAL` | |
| `bit` / `varbit` | `BIT` | |
| `float4` / `float8` | `FLOAT` / `DOUBLE` | |
| `numeric(p,s)` | `DECIMAL(p,s)` | 见下 |
| `uuid` | `UUID` | |
| `json` / `jsonb` | `JSON` | |
| `regclass` | `UINTEGER` | OID 是无符号 32 位 |
| `bytea` | `BLOB` | |
| `duckdb.*` 六个假类型 | `STRUCT` / `MAP` / `UNION` / `VARIANT` | 由 `default` 分支按 OID 比对 |

`NUMERIC` 是唯一带一段逻辑的分支。先把 `atttypmod` 拆成精度与标度（`numeric_typmod_precision` 与 `numeric_typmod_scale` 两个位运算辅助函数），然后判断四种不合法情形：

- `type_modifier == -1`：**没写精度**。Postgres 允许 `numeric` 不带精度（任意精度），DuckDB 的 `DECIMAL` 必须给精度，所以直接拒绝，并提示可以用 `duckdb.convert_unsupported_numeric_to_double` 降级。
- `precision < 1 || precision > 38`：DuckDB 的 `DECIMAL` 上限是 38 位。
- `scale < 0 || scale > 38`：标度范围。
- `scale > precision`：Postgres 允许、`DECIMAL` 不允许的组合。

四种情形给了四条不同的错误消息，这是刻意的——**用户看到"NUMERIC 没写精度"和"精度超过 38"应该采取完全不同的动作**。降级开关打开时走另一条路：返回一个 `DOUBLE`，并挂上 `NumericAsDouble` 这个 `ExtraTypeInfo`。这个标记是反向转换时的线索，它让"这个 DOUBLE 原本是 NUMERIC"这个事实能一路传到结果回填阶段。

`default` 分支的兜底是 `CreateUnsupportedPostgresType("Oid=" + ...)`。它不抛异常，而是造一个**毒值**：

```cpp
auto info = duckdb::make_uniq<duckdb::ExtensionTypeInfo>();
info->modifiers.emplace_back(duckdb::Value(error_message));
return duckdb::LogicalType(duckdb::LogicalType::INVALID)
    .WithAlias("UnsupportedPostgresType")
    .WithExtensionInfo(std::move(info));
```

三件事被编码进这一个值：`id()` 是 `INVALID`（任何正常操作用到它都会失败）、别名字面量是 `"UnsupportedPostgresType"`（供识别）、`extension_info.modifiers[0]` 是给用户看的错误消息（供报错时原样抛出）。**这是全页最值得学的一个技巧：把"错误"变成值继续往下传，而不是在发现的地方抛。** 收益在下一节。

### 第八步：毒值为什么必须推迟到优化器才炸

如果 `CreateUnsupportedPostgresType` 在映射时就抛异常，那么"这张表里有一列是我们不认识的类型"会直接变成"这张表在 DuckDB 里根本不可读"。但 Postgres 的语义是：你完全可以 `SELECT id FROM t` 而不碰那一列。

所以检查被推迟到 DuckDB 的优化器扩展里，`UnsupportedTypeOptimizer` 只做两件事：

```cpp
void VisitOperator(duckdb::LogicalOperator &op) {
    if (op.type == duckdb::LogicalOperatorType::LOGICAL_GET) {
        auto &get = op.Cast<duckdb::LogicalGet>();
        for (auto &column_id : get.GetColumnIds()) {
            if (!column_id.IsVirtualColumn()) {
                CheckForUnsupportedPostgresType(get.returned_types[column_id.GetPrimaryIndex()]);
            }
        }
    }
    LogicalOperatorVisitor::VisitOperator(op);
}
```

第二个检查点是 `VisitExpression`，对每个表达式的返回类型调一次同一个函数。两处合起来把"毒值最后可能出现在哪里"穷举完了：一是被扫描出来但没参与任何表达式的列（比如 `SELECT *` 时的直出列），二是被某个表达式消费掉的列。

`CheckForUnsupportedPostgresType` 的判据是双重的——`id() == INVALID` **且**别名字面量匹配 `"UnsupportedPostgresType"`。第二个条件不能省：`INVALID` 在 DuckDB 内部还有别的用途，只比 `id()` 会误伤。命中之后取 `modifiers[0]` 拼成 `NotImplementedException`。于是用户看到的是：

```
Unsupported PostgreSQL type found in query: Oid=12345
```

而不是一条"读取表 t 失败"。**错误信息里带着原始类型 OID，这正是能直接定位问题的信息。**

这条设计还顺带解释了一个行为：`SELECT * FROM t` 里如果 `t` 有一列是 `box`（几何类型，不在映射表里），整条查询会失败；而 `SELECT id FROM t` 会成功。**失败点与"是否真的用到那一列"严格对齐**，这是"毒值"方案的直接收益。

<figure class="wiki-viz" data-viz="pgduckdb-schema-type-map" data-kind="matrix-grid" data-title="两条映射表的合并视图：哪些是一一对应、哪些是多对一、哪些需要就地决策、哪些只能变成毒值"></figure>

### 第九步：反向映射与 `GetPostgresDuckDBType`

结果回来的时候要走反方向：DuckDB 类型的 `LogicalType` 要变成 Postgres 的 `Oid`，因为 Postgres 的元组槽需要知道每个属性用哪个类型的输入函数。

`GetPostgresDuckDBType` 的 switch 比正向那张表"挤"得多，因为 DuckDB 的类型比 Postgres 宽：

| DuckDB 类型 | Postgres OID | 为什么 |
|---|---|---|
| `BOOLEAN` | `BOOLOID` | |
| `TINYINT`、`UTINYINT`、`SMALLINT` | `INT2OID` | Postgres 没有单字节整数，向上对齐 |
| `INTEGER`、`USMALLINT` | `INT4OID` | 同上 |
| `BIGINT`、`UINTEGER` | `INT8OID` | 无符号 32 位最大约 42 亿，`int8` 装得下 |
| `UBIGINT`、`HUGEINT`、`UHUGEINT` | `NUMERICOID` | 超出 64 位，只能借 `numeric` |
| `VARCHAR` | `TEXTOID` 或 `JSONOID` | `type.IsJSONType()` 为真时走 JSON |
| `TIMESTAMP` / `_SEC` / `_MS` / `_NS` | `TIMESTAMPOID` | 精度差异在值转换时统一到微秒 |
| `TIMESTAMP_TZ` / `_NS` | `TIMESTAMPTZOID` | |
| `STRUCT` / `TUPLE` | `duckdb.struct` 的 OID | 假类型 |
| `UNION` | `duckdb.union` 的 OID | |
| `MAP` | `duckdb.map` 的 OID | |
| `VARIANT` | `duckdb.variant` 的 OID | 老版本扩展没有这个类型，需要判 OID 非零 |

多对一是常态而不是缺陷。有符号与无符号在 DuckDB 里是不同类型，在 Postgres 里并到同一个类型，**正确性由值域保证而不是由类型名保证**：`UINTEGER` 最大 4294967295，`int8` 上限远大于它；`UBIGINT` 能到 2^64-1，只有 `numeric` 装得下。这个方向不可逆，也就是说"DuckDB 的 `UINTEGER` 转成 Postgres 的 `int8` 之后再转回去会变成 `BIGINT`"，跨语言的类型镜像本来就做不到完全对称。

`GetPostgresDuckDBType` 的第一句是 `CheckForUnsupportedPostgresType(type);`——反向映射同样是毒值的检查点。这一点很关键：毒值可能从扫描列一路传到结果类型上，而这里是**最后一个能拦住它的地方**；如果这里也放过，毒值会变成 `format_type` 里的一个非法 OID，错误在现场之外很远的地方才爆出来。

### 第十步：Postgres 的 schema 名怎么变成 DuckDB 的库与 schema

完整的名字映射在 `pgduckdb_db_and_schema` 里，五条分支按顺序判断：

```cpp
List *
pgduckdb_db_and_schema(const char *postgres_schema_name, const char *duckdb_table_am_name) {
    if (duckdb_table_am_name == nullptr) {
        return list_make2((void *)"pgduckdb", (void *)postgres_schema_name);
    }
    if (strcmp("duckdb", duckdb_table_am_name) != 0) {
        return list_make2((void *)duckdb_table_am_name, (void *)postgres_schema_name);
    }
    if (strcmp("pg_temp", postgres_schema_name) == 0) {
        return list_make2((void *)"pg_temp", (void *)"main");
    }
    if (strcmp("public", postgres_schema_name) == 0) {
        auto dbname = pgduckdb::DuckDBManager::Get().GetDefaultDBName().c_str();
        return list_make2((void *)dbname, (void *)"main");
    }
    ...
```

五条分支对应五种"这个 Postgres 对象在 DuckDB 里该叫什么"：

| 分支 | `duckdb_table_am_name` | 结果库 | 结果 schema | 什么时候走到 |
|---|---|---|---|---|
| 1 | `nullptr` | `pgduckdb` | Postgres schema 原名 | 该关系没有 `duckdb` 表访问方法（普通 Postgres 表、视图） |
| 2 | 非 `"duckdb"` 的其它 AM 名 | 该 AM 名 | 原名 | 其它扩展注册的表访问方法 |
| 3 | `"duckdb"` 且 schema 是 `pg_temp` | `pg_temp` | `main` | 临时表 |
| 4 | `"duckdb"` 且 schema 是 `public` | 默认库名 | `main` | 持久 DuckDB 表落在默认 schema |
| 5 | `"duckdb"` 且其余 | 解 `$` 转义得到 | 解 `$` 转义得到 | MotherDuck 同步来的表 |

第 1 与第 2 条的区别值得说清：**"是不是 DuckDB 表"由表访问方法决定，不是由 schema 名决定**。普通 Postgres 表（`table_am` 为 `nullptr`）一律映射到 `pgduckdb` 这个被 `ATTACH` 进来的库，因为它的读路径是"通过 Postgres 自己的 executor 拉行"；`USING duckdb` 的表则映射到默认库或 MotherDuck 库，因为它的数据真的存在 DuckDB 那边。

第 3、4 条的"映射到 `main`"是两个特例，理由是语义等价：DuckDB 的默认库的主 schema 叫 `main`，Postgres 的默认 schema 叫 `public`；临时 schema 的名字在两边都叫 `pg_temp`，但 DuckDB 的临时库主 schema 也叫 `main`。把 `public` 与 `pg_temp` 都映射到 `main` 之后，**默认路径下的 SQL 不需要写 schema 前缀**——`FROM public.t` 与 `SELECT * FROM t` 都会落到 `main.t`。

第 5 条那段循环是本页最不直观的一段，它在解码 `ddb$` 编码。规则是：`ddb$` 之后的第一个裸 `$` 是库名与 schema 名的分隔符，`$$` 是字面 `$` 的转义。所以 `ddb$my_db` 解成 `("my_db", "main")`（没有第二个 `$` 时 schema 默认为 `main`），`ddb$my_db$analytics` 解成 `("my_db", "analytics")`，`ddb$a$$b` 解成 `("a$b", "main")`。编码侧在 `PgSchemaName` 里：`oss << "ddb$" << StringUtil::Replace(db_name, "$", "$$")`。

**这套编码换到的是"不额外维护一张映射表"**：Postgres 的 schema 名本身就是 DuckDB 库与 schema 的编码，`pg_namespace` 就是那张映射表。代价在两处：名字里的 `$` 必须转义，以及 `ddb$` schema 不能由用户建、也不能改名删除——`DuckdbHandleDDLPre` 里 `CREATE SCHEMA`、`ALTER SCHEMA RENAME`、`DROP SCHEMA` 三条路径都显式 `elog(ERROR)`。

### 第十一步：`duckdb.query` 的两层解析

本页开头第三个问题的完整答案横跨两层，混淆这两层是读这份代码最常见的错误。

**第一层是 Postgres 的 parse analysis。** `duckdb.query(text)` 不是语法糖，它就是扩展脚本里 `CREATE FUNCTION` 出来的一个普通 Postgres 函数：

```sql
CREATE FUNCTION duckdb.query(query text)
RETURNS SETOF duckdb.row
SET search_path = pg_catalog, pg_temp
AS 'MODULE_PATHNAME', 'duckdb_only_function'
LANGUAGE C;
```

它能通过解析，靠的是返回类型 `SETOF duckdb.row` 那个假类型存在。它的 C 实现 `duckdb_only_function` 只有一句有效代码：

```cpp
char *function_name = DatumGetCString(DirectFunctionCall1(regprocout, fcinfo->flinfo->fn_oid));
elog(ERROR, "Function '%s' only works with DuckDB execution", function_name);
```

**这是一个"永远不该被调用"的函数**。如果 Postgres 的执行器真的调到它，说明下推判定失败了，错误信息里的函数名就是"哪个函数没被认出来"的线索。

**第二层是 planner 钩子的下推判定。** `ContainsDuckdbItems` 用 `query_tree_walker` / `expression_tree_walker` 遍历整棵树：

```cpp
if (IsA(node, FuncExpr)) {
    FuncExpr *func = castNode(FuncExpr, node);
    if (pgduckdb::IsDuckdbOnlyFunction(func->funcid)) { return true; }
}
if (IsA(node, Aggref)) {
    Aggref *func = castNode(Aggref, node);
    if (pgduckdb::IsDuckdbOnlyFunction(func->aggfnoid)) { return true; }
}
```

`FuncExpr` 与 `Aggref` 两种节点各查一次，因为聚合函数走的是另一个字段 `aggfnoid`。`Query` 节点则先 `ContainsDuckdbTables(query->rtable)` 再递归子查询。**所以"这条查询要不要交给 DuckDB"这个判定的答案是 OID 名单给的，不是 SQL 文本匹配给的。**

配套的 `pgduckdb_function_name` 是这条判定的 deparse 侧：

```cpp
if (!pgduckdb::IsDuckdbOnlyFunction(function_oid)) { return nullptr; }
auto func_name = get_func_name(function_oid);
return psprintf("system.main.%s", quote_identifier(func_name));
```

名单内的函数在 deparse 时被改写成 `system.main.read_parquet(...)`——`system` 是 DuckDB 内置系统库的名字，`main` 是它的主 schema。名单外的同名函数返回 `nullptr`，deparse 保持原样，于是它会被 Postgres 自己执行。**同一份名单同时服务于"下推判定"和"名字改写"两件事，它们必须一致，而共用一份名单是保证一致的最省事办法。**

这里有一个极易看反的地方：`src/pgduckdb_hooks.cpp` 里还有一个 `ContainsDuckdbRowReturningFunction`，实现是九个 `strstr`：

```cpp
return strstr(query_string, "read_parquet") || strstr(query_string, "read_csv") || ...
       || strstr(query_string, "duckdb.query");
```

**它不参与下推决策**，只出现在 `DuckdbEmitLogHook` 里，用来在两种特定错误上加 `hint`：`ERRCODE_UNDEFINED_COLUMN`（用户忘了写 `r['col']`）与 `ERRCODE_SYNTAX_ERROR`（用户还在用老版本 `AS (col type, ...)` 的列定义列表写法）。**把它当成"下推判定用的字符串匹配"是彻底读错了**——它是错误信息的美化器。

### 第十二步：`duckdb.row` 的下标怎么变成列引用

`r['col']` 能成立，靠的是两个阶段的配合。

**解析阶段**：`duckdb.row` 的 `SUBSCRIPT` 指向 `duckdb_row_subscript`，它返回 `duckdb_row_subscript_routines`。真正的变换函数 `DuckdbSubscriptTransform` 做了三条硬性限制：

- 下标必须是**常量**（`CoerceSubscriptToText` 里 `if (!IsA(subscript_expr, Const))` 直接 `ereport(ERROR, "must be a constant")`）。
- 下标必须能隐式转成 `text`。
- 不允许切片（`A_Indices` 的 `lidx` 非空就报错）。

第一条限制的理由在下一阶段：**deparse 的时候需要拿到列名字面量**。如果下标是一个运行期表达式，deparse 出来的 SQL 就没法把它变成 `.col`。

**deparse 阶段**：`pgduckdb_strip_first_subscript` 检查 `SubscriptingRef` 的 `refexpr` 是不是一个指向 `duckdb.row` 的 `Var`，是的话把**第一个**下标剥掉、改写成 `.col`：

```cpp
appendStringInfo(buf, ".%s", quote_identifier(extval));
SubscriptingRef *shorter_sbsref = (SubscriptingRef *)copyObjectImpl(sbsref);
shorter_sbsref->refupperindexpr = list_delete_first(shorter_sbsref->refupperindexpr);
```

只剥第一个，后面的继续交给 `printSubscripts`——因为第二个下标起是真正的 DuckDB 下标语义（数组元素、JSON 键），该原样保留。于是 `r['a'][1]` 会变成 `r.a[1]`：第一个下标是列引用，第二个是数组下标。

为什么不直接让 DuckDB 自己去解释 `r['col']`？因为那样生成的列名会是 `r['col']` 这个表达式文本，而不是 `col`。**列名会污染到所有上层：`ORDER BY` 的引用、结果集的字段名、嵌套查询里对外层列的引用，全都得跟着变成一个带方括号的怪名字。** 剥成 `.col` 之后，DuckDB 看到的就是一个普通的结构体字段访问，列名自然是 `col`。

### 第十三步：写方向的另一半——`pgduckdb_get_tabledef`

到这一步为止讲的都是"读"。写方向（`CREATE TABLE ... USING duckdb`）走的是另一条路，但它复用的正是同一套名字映射与类型映射。

Postgres 侧的 `duckdb` 表访问方法是一组几乎全空的回调：`duckdb_tuple_insert`、`duckdb_multi_insert`、`duckdb_tuple_delete`、`duckdb_tuple_update` 全部是 `NOT_IMPLEMENTED()` 或直接返回。**它存在的意义不是执行写，而是让 `pg_class.relam = duckdb` 这个事实成立**——这样后续的 `IsDuckdbTable` 判断、planner 的下推判定、以及 `pgduckdb_db_and_schema` 的第 4/5 条分支才有一个可靠依据。

真正的建表发生在 `ddl_command_end` 事件触发器 `duckdb_create_table_trigger` 里。它先做一次 SPI 查询找出本次 DDL 里 `relam` 是 `duckdb` 的表：

```sql
SELECT DISTINCT objid AS relid, pg_class.relpersistence = 't' AS is_temporary
FROM pg_catalog.pg_event_trigger_ddl_commands() cmds
JOIN pg_catalog.pg_class ON cmds.objid = pg_class.oid
WHERE cmds.object_type = 'table'
  AND pg_class.relam = (SELECT oid FROM pg_am WHERE amname = 'duckdb')
```

这段 SQL 在触发器里跑之前，`search_path` 被临时钉成 `pg_catalog, pg_temp`、`duckdb.force_execution` 被临时关掉。后者的理由注释写明：`pg_event_trigger_ddl_commands` 在 DuckDB 里不存在，不关掉强制下推这条查询自己就会失败。

拿到 `relid` 之后，`pgduckdb_get_tabledef(relid)` 把 Postgres 目录 deparse 成一段 DuckDB 的 `CREATE TABLE`。它的输出以这两句开头：

```cpp
appendStringInfo(&buffer, "CREATE SCHEMA IF NOT EXISTS %s; ", db_and_schema);
appendStringInfoString(&buffer, "CREATE TABLE %s (", relation_name);
```

`db_and_schema` 就是上一节那个五分支函数的结果，`relation_name` 来自 `pgduckdb_relation_name`——它先取 `relnamespace` 的名字、再取 `DuckdbTableAmGetName(relation_oid)`，两者一起喂给同一个函数，最后拼上 `quote_identifier(relname)`。**读路径与写路径共用同一个名字映射函数，这是"两侧看到的表名必须一致"的唯一保证。**

`get_tabledef` 里有一串硬拒绝，逐条都是"Postgres 有、DuckDB 没有"的概念：

| 拒绝的东西 | 错误信息里的理由 |
|---|---|
| 分区表 | DuckDB 的表访问方法不能用在分区表上 |
| 非普通表（视图、外部表等） | DuckDB 只支持普通表 |
| 是某个分区的成员 | DuckDB 表不能当分区 |
| 外键 | DuckDB 表不支持外键 |
| 列压缩 | DuckDB 不支持列压缩 |
| identity 列 | DuckDB 不支持 identity |
| STORED 生成列 | DuckDB 只支持 VIRTUAL 生成列，而 Postgres 只支持 STORED |

还有一条不用表格列的：`relpersistence` 既不是 TEMP 也不是 PERMANENT 时报"只支持 TEMP 和非 UNLOGGED"。**这些拒绝都发生在建 DuckDB 连接之前**——注释专门说明 `pgduckdb_get_tabledef` 会在建连接和开事务之前被调用，所以"不支持"能在最便宜的时刻报出来。

非临时表还有一步登记：

```cpp
INSERT INTO duckdb.tables (relid, duckdb_db, motherduck_catalog_version, default_database)
VALUES ($1, $2, $3, $4)
```

这张 `duckdb.tables` 表是给 `duckdb_drop_trigger` 用的。`DROP` 走的是 `sql_drop` 事件触发器，**触发时对象已经没了，`pg_class` 里查不到它的 `relam`**，所以"被删的这张表曾经是不是 DuckDB 表"这个判断只能靠事前记下的 `relid`。这是本页唯一一处"为了补偿目录不可回溯而额外造的目录"，也是"镜像目录"这件事永远无法做到零成本的证据。

## 一次操作里数据怎么变

拿一条冷会话里最典型的查询走完：`SELECT count(*) FROM duckdb.query('SELECT * FROM public.t')`。

| 步 | 谁在动 | 动作 | 关键状态 |
|---|---|---|---|
| 0 | 起点 | 会话刚 fork，`cache` 全是零值 | `valid == false`、`initializing == false` |
| 1 | planner 钩子 | 调 `IsExtensionRegistered()` | 走第五道门之前先过四道前置返回 |
| 2 | 同上 | 不在中止事务里、有事务、有活动快照 | 允许建 cache |
| 3 | 同上 | 不是 `creating_extension` 自己 | 允许继续 |
| 4 | 同上 | 注册 `NAMESPACENAME` 失效回调，算 `schema_hash_value` | 回调只认 `duckdb` 这一条 |
| 5 | 同上 | `extension_oid`、`installed`、`version++` | `installed` 为真 |
| 6 | 同上 | `InitUserDataCache()` | MotherDuck 的三个 OID 落定 |
| 7 | 同上 | `BuildDuckdbOnlyFunctions()`，54 个名字 × 若干重载 | 名单里出现 `duckdb.query` 的 OID |
| 8 | 同上 | `table_am_oid`、`schema_oid`、十一个类型 OID、`postgres_role_oid` | 全部非零 |
| 9 | 同上 | `valid = true; initializing = false;` | **此后所有判断都读缓存** |
| 10 | `ContainsDuckdbItems` | 遍历 `FuncExpr`，`duckdb.query` 的 funcid 在名单里 | 命中，决定下推 |
| 11 | `DuckdbPlanNode` | 建 CustomScan 节点，带原始 `Query` 树 | 计划就绪，尚未执行 |
| 12 | `GetConnection()` | 走 a02 的惰性初始化，`ATTACH DATABASE 'pgduckdb'` | DuckDB 侧出现 `pgduckdb` 库 |
| 13 | DuckDB binder | 解析 `SELECT * FROM public.t`，先 `LookupSchema("public")` | 调进 `PostgresCatalog::LookupSchema` |
| 14 | `PostgresTransaction::GetSchema` | `schemas` map miss → `make_uniq<PostgresSchema>` | `PostgresContextState.schemas` 多一项 |
| 15 | `PostgresSchema::LookupEntry` | 转调 `GetCatalogEntry(TABLE_ENTRY, "public", "t")` | |
| 16 | `SchemaItems::GetTable` | `tables` map miss → `GetRelidFromSchemaAndTable` | `RangeVarGetRelid` 拿到 `t` 的 OID |
| 17 | 同上 | `PostgresTable::OpenRelation(rel_oid)` | `relation_open` 用 `TopTransactionResourceOwner` |
| 18 | `PostgresTable::SetTableInfo` | 逐列 `ConvertPostgresToDuckColumnType` + `AddColumn` | `int → INTEGER`、`text → VARCHAR` |
| 19 | 同上 | `EstimateRelSize(rel)` | `cardinality` 是一个 `double` |
| 20 | 同上 | `make_uniq<PostgresTable>` 存进 `tables` map | 目录项就绪 |
| 21 | `PostgresTable::GetScanFunction` | 返回 `PostgresScanTableFunction()` + `PostgresScanFunctionData` | 绑定数据里带 `rel`、`cardinality`、`snapshot` |
| 22 | `PostgresScanGlobalState` | 在主线程上 `ConstructTableScanQuery` 拼扫描 SQL | `SELECT ... FROM ONLY public.t` |
| 23 | 执行 | DuckDB 按块拉行，行由 `PostgresTableReader` 从 PG 读 | `count(*)` 聚合在 DuckDB 侧算 |
| 24 | 查询结束 | `PostgresContextState::QueryEnd()` 执行 `schemas.clear()` | **目录项全没，含 `PostgresTable` 与它持有的 `Relation`** |
| 25 | 析构 | `PostgresTable::~PostgresTable` 在主线程 `CloseRelation` | 若事务已中止则跳过，由 resource owner 兜底 |

五点值得留意。

**第一，第 9 步之后的状态才是"可缓存"的，但它只缓存 OID，不缓存表结构。** 整张表里第 16 到 20 步做的所有事情——`relid`、列名、列类型、基数——都发生在第 20 步之后，且在第 24 步被全部丢弃。**下一次同样的查询会把 16 到 20 步重做一遍。** 这不是低效实现，而是"Postgres 的目录是活的"那条约束的直接代价。

**第二，第 14 步与第 16 步的缓存粒度不同。** `schemas` map 缓存的 `PostgresSchema` 是"这个名字存在"这一事实，所以同一查询里第二张表 `public.u` 会命中第 14 步、但一定会重做第 16 步。**schema 的存在性可以在一条查询内假设稳定，表的存在性不能**——因为同一条查询里前面的 CTE 或子查询可能造出新的临时对象。

**第三，第 24 步的 `schemas.clear()` 会连带析构 `PostgresTable`，而后者的析构函数会去 `CloseRelation`。** 这意味着整个清理动作发生在 DuckDB 的 `ClientContextState` 销毁路径上，也就意味着它可能不在主线程。所以 `~PostgresTable` 的第一句是 `RunPostgresOnMainThread("~PostgresTable", [&]() {...})`，并且里面先判 `pg::IsTransactionState()`——事务已经中止时 relation 已由 resource owner 释放，再关一次就是二次释放。

**第四，第 22 步的 `ConstructTableScanQuery` 必须跑在主线程。** 它要拼 SQL 并准备扫描，这个过程会调 Postgres 的 planner 与 executor 钩子、还可能起并行工作进程。注释写得很直接："Setting up the scan runs Postgres code, e.g. the planner and executor hooks of other extensions, and can start Postgres parallel workers. So it happens on the main thread."

**第五，整条链路上没有一次"把表结构存下来"的动作。** 这是本页与 a02 最大的区别：a02 讲的是"一个进程一份实例"这种长生命周期对象，本页讲的所有对象都是"一次查询一份"的短命对象。**同一套代码里两种生命周期并存，靠的是把两者的边界画在 `ClientContext` 上**——实例挂在 `DuckDBManager` 的静态成员上，目录项挂在 `ClientContext` 的 registered state 上。

<figure class="wiki-viz" data-viz="pgduckdb-schema-context-state" data-kind="collection-state" data-title="PostgresContextState.schemas 的装填与清空：schema 壳可在一条查询内复用，表项每次现查，QueryEnd 一次性清空"></figure>

### 表不存在时会发生什么

把上面那张表改成失败版本：`t` 在第 15 步之后被另一个会话 `DROP` 掉了。

| 步 | 发生了什么 | `cache.valid` | `schemas` map |
|---|---|---|---|
| a | `RangeVarGetRelid(..., missing_ok = true)` 返回 `InvalidOid` | true | 已有 `public` 一项 |
| b | `IsValidOid(rel_oid)` 为假，`GetTable` 返回 `nullptr` | true | 不变 |
| c | `PostgresSchema::LookupEntry` 把 `nullptr` 交回 DuckDB binder | true | 不变 |
| d | DuckDB 报 `Catalog Error: Table with name t does not exist` | true | 不变 |
| e | 该查询中断，`QueryEnd()` 照常清空 `schemas` | true | 清空 |

三点信息。**第一，`missing_ok = true` 是这里唯一正确的选择**：如果它报错，DuckDB binder 就分不清"这张表不存在"和"这个库里有别的问题"，错误信息会退化成一句 Postgres 的 `relation does not exist`，而用户看到的是"查 DuckDB 时 Postgres 报了个错"。**第二，`cache.valid` 不受影响**——表被删不是"扩展被动过"，没有理由让 OID 缓存失效。**第三，失败路径同样会走 `QueryEnd()`**，因为它是 `ClientContextState` 的虚函数，与查询成败无关。

## 关键取舍

### 取舍一：目录项惰性生成、每查询重建

代价是：同一条查询里查两张表要查两次 `pg_class`，同一个表在两条查询之间要被转两次类型。对一张宽表（几百列）来说，`SetTableInfo` 的循环与 `ConvertPostgresToDuckColumnType` 的 switch 每次都要走一遍。更实际的代价是**无法做跨查询的目录级优化**——比如 DuckDB 无法在 prepare 阶段缓存"这张表有哪几列"，因为下一次查询拿到的可能是另一份 `ColumnList`。

换成"按 `relid` 缓存 `ColumnList`、用 syscache 回调失效"会怎样：Postgres 确实有 `RELOID` 的 syscache 回调，技术上可行。但失效粒度会成为问题——`ALTER TABLE` 加一列会失效，改列类型会失效，但**`ATTACH`/`DETACH` 分区、以及 `SET search_path` 导致的可见性变化不会**。而本页第一节那条约束的要害是"错得隐蔽"：一个过期的 `ColumnList` 不会让查询报错，只会让 DuckDB 按错的布局去拆元组槽，读出来的是错位的字节。**用一个不可能出错的慢路径，换掉一个可能出错的快路径，这是这一处的取舍。**

### 取舍二：用 `ddb$` 前缀把库名与 schema 名编码进 Postgres schema 名

代价是：名字里的 `$` 必须转义成 `$$`，解码循环要处理"连续两个 `$`"与"单个 `$` 分隔符"的歧义；`ddb$` schema 不能由用户创建、不能改名、不能删除，三条路径都在 `DuckdbHandleDDLPre` 里硬拒；schema 名会变得不可读（`ddb$my_db$analytics`）。

换成"在 Postgres 里建一张 `duckdb.schema_mapping` 表维护三元组"会怎样：名字可读，转义消失，也能支持更复杂的映射。但那张表本身要在**每一次名字解析**时被查一次，而名字解析发生在 deparse 与 binder 的最内层循环里——每解析一个表名就是一次 SPI 或 syscache 查询。而且它自己也需要失效机制，等于把"用 `pg_namespace` 当映射表"省下的复杂度全还回去，还多了一张需要备份、需要权限管理的表。

这笔交易的核心是：**编码把"两套命名空间的对应关系"变成纯函数，而纯函数没有一致性维护成本。** `$` 的转义与不可读的名字是它的价格。

### 取舍三：`unsupported` 类型做成毒值，推迟到优化器

代价是：错误信息不再是"建表/读表时就发现"，而是"查询计划阶段"；毒值要一路穿过 `ColumnList`、`LogicalGet.returned_types`、表达式返回类型，任何一个环节把它丢掉，错误就永远不会被发现。`UnsupportedTypeOptimizer` 必须覆盖两个检查点（扫描列与表达式），漏掉一个就有盲区。

换成"映射时就抛异常"会怎样：错误时机更早，实现更简单，不需要 `ExtensionTypeInfo` 那三层装饰。但语义上会变成"**这张表因为有一列是 `box`，所以整个表在 DuckDB 里不可读**"。而 Postgres 用户完全可能只查其中一列。这不是理论上的可能性——`SELECT id FROM t` 是最常见的写法之一，而一张业务表里有几何列、范围类型列、自定义枚举列都很正常。

**毒值方案买到的是"失败点与是否真的用到那一列严格对齐"**，这正是用户直觉期望的行为。它的价格是错误时机从"映射"推迟到"优化"，以及一个必须覆盖全的检查点清单。

### 取舍四：`duckdb_only_functions` 用名单而不是命名空间判定

代价是：这份 54 个名字的数组必须与扩展脚本里的 `CREATE FUNCTION` 手工保持同步。新增一个 DuckDB 专属函数时漏改数组，后果不是编译错误，而是运行期那个函数被当成普通 Postgres 函数执行、撞上 `duckdb_only_function` 的 `elog(ERROR)`，错误信息只说"只能由 DuckDB 执行"，不说"名单漏了"。

换成"凡是 `duckdb` schema 里的函数都算 DuckDB 专属"会怎样：零维护，新加函数自动生效。但用户也可以在 `duckdb` schema 里建自己的函数（该 schema 的 `USAGE` 权限是授给 `PUBLIC` 的），而且更糟的是——**`duckdb` schema 里的函数不全是"必须由 DuckDB 执行"的**，`duckdb.recycle_ddb`、`duckdb.create_azure_secret`、`duckdb.raw_query` 都是正常由 Postgres 执行的 C 函数。用 schema 判定会把它们一并劫持到 DuckDB 去。

**名单方案换来的是精确性：只有真正需要 DuckDB 执行器的函数才进名单。** 这份精确性的价格是一份需要手工维护的常量表——而它至少是集中在一处的、一眼能数清的。

## 边界与常见误解

**误解一：以为 DuckDB 里有一份 Postgres 表的副本。** 没有。`PostgresTable` 只持有一个 `Relation` 指针、一份 `ColumnList`、一个基数估计和一个快照，没有任何数据。行是在执行阶段由 `PostgresScanTableFunction` 从 Postgres 现读的。所以"走 DuckDB 查 Postgres 表"这件事省下的是**计算**，不是**传输**——所有被选中的行仍然要从 Postgres 的 buffer 里读出来。

**误解二：以为 `duckdb` 这个 schema 就是 DuckDB 的库。** 它是 Postgres 里的一个普通 namespace，装的是假类型、`duckdb.*` 函数、`duckdb.extensions` 与 `duckdb.tables` 两张登记表和若干事件触发器。DuckDB 侧那个装着 Postgres 表的库叫 `pgduckdb`，是 `ATTACH DATABASE 'pgduckdb' (TYPE pgduckdb)` 挂进来的；`USING duckdb` 的表则在默认库里。两者只是重名。

**误解三：以为 Postgres 的 schema 在 DuckDB 里同名。** 三个例外：`public` 映射到默认库的 `main`，`pg_temp` 映射到 `pg_temp.main`，`ddb$X$Y` 解码成库 `X`、schema `Y`。其余同名。所以 `search_path` 里有 `public` 时，`SELECT * FROM t` 在 DuckDB 侧看到的是 `main.t`。

**误解四：以为 `SELECT * FROM duckdb.query(...)` 返回的是一张真表。** 返回类型是 `SETOF duckdb.row`，一个不可构造、不可打印的占位类型。取列的唯一方式是 `r['col']`，而且下标必须是常量文本。`SELECT *` 拿到的是一列"行"，不是展开后的列。

**误解五：以为 `read_parquet` 能被下推是因为 SQL 文本里出现了这个名字。** 下推判定只查 OID 名单（`IsDuckdbOnlyFunction(funcid)`）。`ContainsDuckdbRowReturningFunction` 那一串 `strstr` 只出现在 `DuckdbEmitLogHook` 里，用于给两类错误拼 `hint`，不参与任何执行路径的选择。

**误解六：以为 metadata cache 缓存了表结构。** 它只缓存 OID 与函数名单：扩展 OID、schema OID、十一个类型 OID、表访问方法 OID、权限角色 OID、54 个函数 OID。列名、列类型、基数从来不在里面——它们在 `SchemaItems::GetTable` 里每次现查。

**误解七：以为 `ALTER EXTENSION pg_duckdb UPDATE` 之后 cache 会失效。** 不会。失效回调只订阅 `pg_namespace` 上 `duckdb` 这一条，而更新脚本不改变 schema 名。源码注释自己承认了这个缺口。实践后果是：升级后正在跑的 backend 可能还拿着旧版本的类型 OID 名单，需要重连才彻底干净。

**误解八：以为 `CREATE EXTENSION` 执行期间 cache 已经可用。** 不可能。`creating_extension` 且 `CurrentExtensionObject` 是 pg_duckdb 时直接返回假，且用一个静态 OID 记住这次命令以免每条语句都重查 `pg_extension`。若没有这道门，脚本跑到一半时 `table_am_oid` 会是 0，而 `IsDuckdbTable` 判的是 `relam == table_am_oid`——所有序列都会变成"DuckDB 表"。

**误解九：以为 `numeric` 一定能映射到 DuckDB。** 不写精度的 `numeric`（`typmod = -1`）直接拒绝，因为 `DECIMAL` 必须给精度；精度或标度超过 38 也拒绝。只有显式 `SET duckdb.convert_unsupported_numeric_to_double = true` 才会降成 `DOUBLE`，代价是精度损失（并留下一个 `NumericAsDouble` 标记供反向转换识别）。

**误解十：以为 `ddb$` 开头的 schema 名是用户起的。** 它是 `PgSchemaName` 生成的：`ddb$` + 库名（`$` 转义成 `$$`），schema 名不是 `main` 时再追加一段。用户不能 `CREATE SCHEMA ddb$x`，不能把已有 schema 改名成 `ddb$` 开头，也不能 `DROP` 它——三条路径都是 `elog(ERROR)`。

**误解十一：以为 `USING duckdb` 的表由 Postgres 的 `duckdb` 表访问方法写入。** 那个 AM 的 `tuple_insert` / `multi_insert` / `tuple_delete` / `tuple_update` 全是空实现或 `NOT_IMPLEMENTED`。它的作用只是让 `pg_class.relam` 上有这个标记，从而让目录判定成立。真正的建表与插入发生在 `ddl_command_end` 的事件触发器里，由 deparse 出来的 DuckDB SQL 完成。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/pgduckdb_metadata_cache.cpp` | `cache`（匿名 struct） | 十七个字段的 Postgres 侧缓存，四族分工 |
| `src/pgduckdb_metadata_cache.cpp` | `IsExtensionRegistered` | 四道前置返回 + `creating_extension` 门 + 一次填充 |
| `src/pgduckdb_metadata_cache.cpp` | `BuildDuckdbOnlyFunctions` | 54 个函数名的三重过滤与 `TopMemoryContext` |
| `src/pgduckdb_metadata_cache.cpp` | `IsDuckdbOnlyFunction` | 线性遍历名单，下推判定的唯一依据 |
| `src/pgduckdb_metadata_cache.cpp` | `InvalidateCaches` | 只认 `duckdb` schema 的哈希，清三族字段 |
| `src/pgduckdb_metadata_cache.cpp` | `IsDuckdbTable` | `relam == table_am_oid`，表归属的唯一判据 |
| `src/catalog/pgduckdb_transaction.cpp` | `SchemaItems::GetTable` | 惰性四步：map → relid → Relation → `PostgresTable` |
| `src/catalog/pgduckdb_transaction.cpp` | `PostgresTransaction::GetSchema` | schema 层会现建，表层不会 |
| `src/catalog/pgduckdb_transaction.cpp` | `PostgresContextState::QueryEnd` | `schemas.clear()`，目录项生命周期是一次查询 |
| `src/catalog/pgduckdb_table.cpp` | `PostgresTable::SetTableInfo` | 逐列转类型，保留被删列以对齐元组槽 |
| `src/catalog/pgduckdb_table.cpp` | `PostgresTable::GetScanFunction` | 返回 `PostgresScanTableFunction` 与绑定数据 |
| `src/pgduckdb_types.cpp` | `ConvertPostgresToBaseDuckColumnType` | 标量与数组 OID 并列的 switch |
| `src/pgduckdb_types.cpp` | `ConvertPostgresToDuckColumnType` | 剥 domain、按 `attndims` 包 `LIST` |
| `src/pgduckdb_types.cpp` | `CreateUnsupportedPostgresType` | 毒值三要素：`INVALID` + 别名 + 错误消息 |
| `src/pgduckdb_types.cpp` | `GetPostgresDuckDBType` | 反向映射，入口先查毒值 |
| `src/pgduckdb_ruleutils.cpp` | `pgduckdb_db_and_schema` | 五条名字映射分支与 `ddb$` 解码 |
| `src/pgduckdb_ruleutils.cpp` | `pgduckdb_relation_name` | 库 + schema + 表名的唯一拼装点 |
| `src/pgduckdb_ruleutils.cpp` | `pgduckdb_get_tabledef` | 写方向的 deparse 与七条硬拒绝 |
| `src/pgduckdb_ruleutils.cpp` | `pgduckdb_function_name` | 名单内函数改写成 `system.main.<name>` |
| `src/pgduckdb_ddl.cpp` | `duckdb_create_table_trigger` | 事件触发器里真正建 DuckDB 表并登记 `duckdb.tables` |
| `src/pgduckdb_ddl.cpp` | `DuckdbHandleDDLPre` | `ddb$` schema 默认 AM、`CREATE SCHEMA ddb$` 拒绝 |
| `src/pgduckdb_ddl.cpp` | `WrapQueryInDuckdbQueryCall` | 把查询包成 `duckdb.query('<deparse>')` |
| `src/pgduckdb_ddl.cpp` | `EntrenchColumnsFromCall` | 生成 `r['col']::type` 的显式列清单 |
| `src/pgduckdb_unsupported_type_optimizer.cpp` | `UnsupportedTypeOptimizer` | 毒值的两个检查点：扫描列与表达式 |
| `include/pgduckdb/pg/string_utils.hpp` | `IsDuckdbSchemaName` | 整个 `ddb$` 体系的唯一判据 |

## 参考

- [pg_duckdb 官方仓库](https://github.com/duckdb/pg_duckdb)：本文所有符号的出处，`src/catalog/` 下五个文件构成 DuckDB 侧的目录映射，`src/pgduckdb_metadata_cache.cpp` 是 Postgres 侧的缓存。
- [pg_duckdb 官方文档：DuckDB 表与 schema](https://github.com/duckdb/pg_duckdb/blob/main/docs/tables.md)：`USING duckdb` 的建表语义与 `ddb$` schema 的用户视角说明，与本文第十三节对应。
- [DuckDB 文档：Catalog 与 Schema](https://duckdb.org/docs/sql/statements/create_schema)：`Catalog` / `SchemaCatalogEntry` / `TableCatalogEntry` 三层目录的接口契约，是本文第五、六节里三个子类的父类定义。
- [DuckDB 文档：Data Types](https://duckdb.org/docs/sql/data_types/overview)：`DECIMAL` 的 38 位精度上限与 `STRUCT` / `MAP` / `UNION` / `VARIANT` 的语义，是本文第七、九节两张映射表的依据。
- [PostgreSQL 文档：系统目录](https://www.postgresql.org/docs/current/catalogs.html)：`pg_namespace` / `pg_class` / `pg_attribute` / `pg_proc` / `pg_am` 五张表，是"每一列答案都在 syscache 里现查"这条设计的对象。
- [PostgreSQL 文档：扩展与事件触发器](https://www.postgresql.org/docs/current/event-triggers.html)：`ddl_command_end` 与 `sql_drop` 两个时机的差别，是本文第十三节"为什么需要 `duckdb.tables` 登记表"的依据。

## 与主核 / AI 的关系

主核（`engine/db/`）的 catalog 是"自己拥有、启动时加载、事务内可见"的一体化目录，没有"两个目录系统之间做映射"这个问题。对照这一页，五条工程启示：

1. **映射层要选一个"每次都能重算"的粒度，而不是"尽量少算"的粒度。** pg_duckdb 把目录项的生命周期定在一次查询上，代价是重复查系统表，收益是永远不会读到已死的 `relid`。当一个映射的两端都可能独立变化时，缓存过期比缓存缺失危险得多——缺失会在现场报错，过期会静默读错字节。
2. **"错误"可以做成值往下传，但检查点必须穷举。** `UnsupportedPostgresType` 这个毒值让"表里有不支持的列"与"查询不用那一列"能够共存，代价是检查点清单必须覆盖扫描列与表达式两条路。这类"延迟报错"的设计，价值全在检查点的完备性上；漏一个检查点，毒值就会变成远端的非法 OID。
3. **缓存要显式区分"没装""不知道""正在装"三种状态。** `valid` / `installed` / `initializing` 三个布尔量把这三态拆开，`initializing` 专门用来挡住递归。用一个 `bool initialized` 表达三态，是这类代码最常见的错误来源。
4. **命名约定可以替代映射表，前提是编码可逆。** `ddb$` 方案把库名与 schema 名编码进 Postgres schema 名，省掉了第四张表；它的可行性完全依赖 `$` 到 `$$` 的转义可逆，以及"用户不能建 `ddb$` schema"这条约束。**用约定替代数据结构时，必须同时封住所有能让约定不成立的入口。**
5. **同一份清单服务两个用途时，共用是正确性的保证，而不是省事。** `duckdb_only_functions` 同时服务于下推判定与名字改写；如果拆成两份，迟早会不一致，而不一致的后果是"判定了要下推，但改不出正确的名字"。这类"必须同步的多处真相"应该被合并成一处，哪怕它的形态是一段手写常量。
