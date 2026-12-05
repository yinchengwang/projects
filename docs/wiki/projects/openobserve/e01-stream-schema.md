---
project: openobserve
feature: stream-schema
title: Stream 概念与 Schema 演进
page_type: feature
schema_version: 1
refs:
  - path: src/infra/src/schema/mod.rs
    symbols: [STREAM_SCHEMAS_LATEST, SchemaCache, mk_key, is_widening_conversion]
  - path: src/db/src/schema.rs
    symbols: [merge, delete_fields]
  - path: src/common/src/meta/stream.rs
    symbols: [Stream, StreamSchema, SchemaEvolution]
  - path: src/config/src/utils/schema.rs
    symbols: [infer_json_schema, format_stream_name]
---

## 一句话职责

这条机制负责回答一件事：**「这个 org 的这个 stream，现在有哪些列、这些列从什么时候开始长这样、新来的一批行要不要把列加宽」**。它维护 stream 的列结构、设置与版本历史，并在新数据到来时决定如何演进既有 schema；它不负责文件怎么组织（那是 A、B 组）、也不负责查询怎么优化（那是 C、D 组）。判断边界的方法很简单：凡是「把一列 byte 落到哪里」的问题归别人，凡是「这一列存不存在、叫什么、什么类型、从哪一刻起有效」的问题归这里。

## 机制是什么

**Stream 的身份是三元组，不是名字。** `mk_key` 把身份拼成 `/schema/{org_id}/{stream_type}/{stream_name}`（`SCHEMA_KEY` 是这个前缀常量），源码里的单测直接钉住形态：`("/test_org", Logs, "test_stream")` 得到 `/schema/test_org/logs/test_stream`。之所以带上 `stream_type`，是因为同名 stream 可以在 logs 与 metrics 下各存在一份、schema 完全不同；之所以把 org 放在路径里，是因为这个 key 同时是元数据库里的一行键，前缀扫描天然按 org 分片。`StreamType` 有九态（Logs / Metrics / Traces / Profiles / ServiceGraph / EnrichmentTables / Filelist / Metadata / Index），每个类型带三个能力位：`support_uds()`（能不能用户定义 schema）、`support_index()`（能不能建二级索引）、`support_dynamic_partition()`（日粒度分区能不能动态升降级）。

**对外的 Stream 是一个聚合视图，对内是两份东西。** `common::meta::stream::Stream` 把 `name`、`stream_type`、`stats`、`schema`（`Vec<StreamField>`，只有名字与类型字符串）、`settings`、`total_fields`、`uds_schema`、`is_internal`、`is_derived`、`inherited_retention_days` 拼成一次 API 响应；而持久层只存一份 Arrow `Schema`（带 metadata）。也就是说**列定义、stream 设置、创建时间、是否派生，全都住在一个 Arrow Schema 的 metadata 里**，没有第二张表。`unwrap_stream_settings` / `unwrap_stream_created_at` / `unwrap_stream_start_dt` / `unwrap_stream_is_derived` 这一族函数就是这个设计的读侧接口，名字本身在说明「settings 是 schema 的附属物」。

**缓存是两层而不是一层。** `STREAM_SCHEMAS` 的类型是 `RwAHashMap<String, Vec<(i64, Schema)>>`——key 到「按时间排序的版本序列」，`i64` 是这一版的 `start_dt`；`STREAM_SCHEMAS_LATEST` 的类型是 `RwAHashMap<String, SchemaCache>`——key 到「当前生效的那一版」的高性能包装。两者同一把前缀、不同的用途：写路径只关心最新一版，查询与保留期要按时间范围挑版本。`SchemaCache` 的字段很少但每个都有理由：`schema: SchemaRef`（`Arc<Schema>`，克隆不深拷贝字段数组）、`fields_map: Arc<HashMap<String, usize>>`（列名到序号的索引；源码注释写明用 `Arc` 是为了宽表克隆时不深拷贝几千条索引项）、`hash_key`（`Schema::hash_key()` 的结果，memtable 按它分分区）、`is_derived`。旁边还有三个辅助结构：`ORG_USER_STREAMS`（`RwHashMap<org, u32>`，O(1) 回答「这个 org 有没有真用户数据流」）、`STREAM_SETTINGS` + `STREAM_SETTINGS_ATOMIC`（后者是 `ArcSwap` 快照，读侧完全无锁）、`STREAM_RECORD_ID_GENERATOR`（雪片 id，注释说明因为 `generate()` 要 `&mut` 所以用 `RwHashMap` 而非 `RwAHashMap`）。

**版本不是链，是带时间边界的序列。** 每一版 schema 的 metadata 里挂 `created_at`、`start_dt`，被新版取代时补一个 `end_dt`。于是「某个时间点的 schema 是什么」退化成在一段有序区间里查 `start_dt <= t <= end_dt`——`get_versions` 就是干这个的：它先把落在范围内的版本收进来，再补一条「窗口起点之前的上一版」到最前面（注释：`older version of schema before start_dt should be added in start`），窗口内没有版本时补最后一版。`count_cached_versions_since` 更细，它数「`since` 之后创建的版本数，且排除每个 stream 的最旧那版（那版是创建，不算演进）」，并在同一个读锁里对所有 stream 求和——这个函数的语义被单测逐条钉死（三版 stream 在 `since=200` 时得 2，在 `since=0` 时也得 2 而不是 3）。

**加宽是白名单，不是任意类型变换。** `is_widening_conversion(from, to)` 是一张大 `match` 表：`Boolean` 可以升到任意数值与字符串，`Int8/16/32/64` 逐级可升且都能升到浮点与 utf8，`UInt*` 单向往上且能升到 `Utf8`，`Float16→Float32→Float64`，`Utf8 → LargeUtf8`，兜底分支是「任何类型都能升到 `Utf8`」。值得留意的是那些**不在**表里的方向：`Int64 → Int32`、`Float64 → Int64`、`Utf8 → Int64` 全都不允许——数值能变字符串，字符串不能变回数值，因为旧数据里可能存着解析不了的文本。这张表是 schema 演进唯一合法性的定义处。

## 怎么实现的

**推断先于合并，且有快路径。** 写入侧不会为每批数据都动元数据：`check_for_schema` 先用 `infer_json_schema_from_map` 从这批行推断出一份 schema，再 `schema_eq` 与缓存里的最新版比对，相等就直接返回 `is_schema_changed: false`（快路径，零 IO 零锁）。`schema_eq` 本身也是两段：先比 `fields` 向量是否逐元素相等（顺序敏感的快路径），不相等才按名字排序再比一次——这个设计承认「同一组列、不同顺序」应当算相同。推断侧还有一个 `convert_data_type`，它在**一批之内**就把同名列的冲突就地合并：`Utf8` 遇到 `Int64` 就保持 `Utf8`，`Int64` 遇到 `Float64` 就升 `Float64`，`Float64` 遇到 `Utf8` 就升 `Utf8`，遇到完全无法共存的组合直接返回 `Cannot infer schema from conflicting types`。

**推断的最后一步是「修正」，不是「照抄」。** `fix_schema` 做四件确定的事：丢掉 `DataType::Null` 的列（推断时值全 null 的列没有类型可言）；对 `traces` 强制补上 `start_time` / `end_time` 两个 `UInt64` 列（先过滤再追加，避免重复）；把 `_timestamp` 钉成非空 `Int64`；对 `metrics` 把 `HASH_LABEL` 从 `Int64`/`Float64` 改成非空 `UInt64`。最后按列名排序。**排序是这里的隐含契约**：因为后续的 `schema_eq`、`get_merge_schema_changes`、`Schema::hash_key()` 全都假设列序稳定，不排序的话同一批数据的推断结果会随 JSON 键序抖动，hash 抖动会直接导致 memtable 分分区抖动。

**合并走「无条件回调 + 单次事务」而不是「读-改-写」。** `infra::schema::merge` 调用元数据库的 `get_for_update(key, NEED_WATCH, None, Box::new(callback))`——把整个「读旧值、判断、算新值、写回」塞进存储层的一把锁里。回调里有三条分支：无值 → 新建一版（顺便补 `created_at`/`start_dt`，注释解释了为什么要先判 metadata 缺键再补：`build_key drops a zero start_dt, so a new schema row must get a real one`）；有值但 `get_merge_schema_changes` 说没变 → 直接 `Ok(None)` 表示不写；有值且变了 → 算出 `merged_fields`，再看要不要开新版本。

**开不开新版本，取决于「这批变化里有没有真实的类型变更」。** 这是整个演进逻辑里最精细的一处：`field_datatype_delta` 里既有「加宽」的字段，也有「不改类型、只打 `zo_cast` 标记」的字段（不可加宽的冲突字段会被打上 `zo_cast=true`，表示读这批数据时按老 schema 强转）。代码用一个 `filter` 把带 `zo_cast` 的剔掉，如果剔完为空就 `need_new_version = false`——注释写得很直接：`Casting of data to existing schema isnt new version, we remove records with zo_cast metadata`。**「加列」会开新版本，「只发生类型冲突、靠强制转换兼容」不开新版本**，因为后者不改变列的语义。

**开新版本时写的是两行而不是一行。** 回调返回 `(Some(prev_bytes), Some((key, new_bytes, Some(start_dt))))`：前者是**覆盖**旧的那一行（先给旧版 metadata 补 `end_dt`，再整条 JSON 写回），后者是**按 `start_dt` 新增**一条。`merge` 与 `update_setting`、`delete_fields` 都是这个模式——它们共用「同一份数据既要被改写又要被追加」的语义。`delete_fields` 尤其干净：删列必然产生新版本，所以它无条件给旧版打 `end_dt`、给新版打 `start_dt`、用 `filter_map` 把被删的列剔掉，同时把 `settings.defined_schema_fields` 里对应的名字一并 retain 掉——**删列必须同时从 UDS 定义里删，否则 UDS 会继续要求一个已经不存在的列**。

**并发靠三层防线。** 第一层是 `local_lock`：`handle_diff_schema` 按 `{org}/{type}/{name}` 拿一把本地异步锁，把同一节点内对同一 stream 的 schema 演进串行化；拿到锁后**重读缓存**并再比一次，若别的线程已经合并过就 `Ok(None)` 直接返回（注释 `the caller still holds the schema it started from`）。第二层是存储层的 `get_for_update`：跨节点/跨连接的正确性由存储层在回调期间持锁保证。第三层是重试：`while retries < cfg.limit.meta_transaction_retries`，失败就退避重试，超限才把错误抛给调用方。

**异步补写：晚到的旧数据会再开一版。** `check_for_schema` 里有一段容易被忽略的逻辑：如果这批数据的 `record_ts` 小于当前版本的 `start_dt`，就把 `need_insert_new_latest` 置真，然后在正常合并完之后**再用 `now_micros()` 调一次 `handle_diff_schema`**。语义是「历史数据不能改写当前版本的起点」，所以给当前版本补一条「从此刻开始」的副本——否则那条 `start_dt` 会被推到过去，把已经用它解释过的数据重新解释一遍。

**缓存的写侧有一条被测试强制的纪律。** `insert_latest` / `remove_latest` 是唯一被允许改 `STREAM_SCHEMAS_LATEST` 的入口，因为它们顺带维护 `ORG_USER_STREAMS` 这个计数索引。这条纪律不是靠注释，而是靠一个**扫描整个 Rust 源码树**的测试：`test_every_latest_cache_write_keeps_the_user_stream_index` 遍历 `src/` 下所有 `.rs`，找每一处 `STREAM_SCHEMAS_LATEST.write()`，在命中处向后看 12 行，只要发现对 guard 直接调 `insert`/`remove`/`retain`/`clear`/`extend`/`entry`/`drain` 就判失败，并要求至少扫到 9 个写入点。这是「不变量要能被机器证明」的一种极端形态：**用源码扫描给一个约定加 CI**。

**stream 名字在进入元数据前会被规范化。** `format_stream_name` 先做一次字节扫描，若全是 ASCII 字母数字或 `_` `:` 就直接返回（必要时按 `format_stream_name_to_lower` 配置转小写），否则用 `RE_CORRECT_STREAM_NAME`（`[^a-zA-Z0-9_:]+`）把所有非法字符段替换成 `_`。源码注释解释了为什么先扫一遍：`the regex dominates this call, and one byte scan settles the common untouched name`。配套的 `format_partition_key` 更严格（只保留字母数字与 `= - _`，且截到 100 字符），因为分区键要拼进文件路径。

## 关键取舍

**源码事实：** `mk_key` 拼出 `/schema/{org_id}/{stream_type}/{stream_name}` 且单测逐条断言形态；`STREAM_SCHEMAS` 是 `RwAHashMap<String, Vec<(i64, Schema)>>`（版本序列），`STREAM_SCHEMAS_LATEST` 是 `RwAHashMap<String, SchemaCache>`（当前版），两者共用 `SCHEMA_KEY` 前缀；`SchemaCache::fields_map` 的注释是 `Arc so cloning a cached entry does not deep-copy the field index, which can hold thousands of entries for wide streams`；`STREAM_RECORD_ID_GENERATOR` 用 `RwHashMap` 的理由写在注释里：`because of high write ratio as SnowflakeIdGenerator::generate() requires a &mut`；`fix_schema` 的文档注释要求「`start_time`/`end_time` 恒为 `UInt64`、`__hash__` 恒为 `UInt64`、去掉 null 列、按名字排序」；`merge` 的注释写 `build_key drops a zero start_dt, so a new schema row must get a real one`；版本闸门的注释写 `Casting of data to existing schema isnt new version, we remove records with zo_cast metadata`；`get_versions` 的注释写 `older version of schema before start_dt should be added in start`；`format_stream_name` 的注释写 `the regex dominates this call, and one byte scan settles the common untouched name`；`put_stream_settings` 的注释写 `All mutations of the settings cache must go through this function ... callers must never rebuild the snapshot themselves`，`publish_stream_settings` 补一句 `the clone is shallow (String keys + Arc refcount bumps)`；`get_partition_time_level` 的注释写 `file retention is always hourly for logs, metrics, traces, and profiles`；`SERVICE_GRAPH_METRICS_PREFIX` 的注释写 `Every metric the service-graph writer derives from trace spans starts with this.`；测试 `test_every_latest_cache_write_keeps_the_user_stream_index` 扫描全仓 `.rs`、要求 `sites >= 9` 且每处 `STREAM_SCHEMAS_LATEST.write()` 后 12 行内必须走 `insert_latest`/`remove_latest`。

**架构推论：**
- **「一版 schema 等于一个时间区间」是把不可变性借给了元数据。** 因为历史版本被 `start_dt`/`end_dt` 夹住且从不就地改字段，任何时刻的查询都能拿「当时生效的那一版」去解码当时的文件，Parquet 文件里不需要内嵌完整 schema。代价是每一次演进都要**同时改两行**（旧版补 `end_dt`、新版补 `start_dt`），这两行必须落在同一个存储层事务里，否则会出现「两版都覆盖 t」或「t 无人覆盖」的空洞。
- **演进策略是「加宽而非拒绝」。** `is_widening_conversion` 的白名单让同一列可以从 `Int32` 长到 `Int64` 再到 `Float64` 再到 `Utf8`，一条上升路径覆盖了绝大部分真实漂移（计数变浮点、数值变字符串）。代价是不可逆：一旦某列变成 `Utf8`，它就永远回不去，后续所有查询都要按字符串比较，索引与布隆过滤器也跟着按字符串建。
- **`zo_cast` 是「不升版本」的逃生口。** 无法加宽的类型冲突不报错、不丢数据，而是把冲突字段标上 `zo_cast` 交给读侧强转，版本号不动。这让「一批脏数据」不会污染整个 stream 的版本线，代价是**同一版本的列在不同文件里可能编码不同**，读侧必须尊重这个标记。
- **settings 与 schema 同居是省一次 IO，也是加一条耦合。** `unwrap_stream_settings` 从 Arrow `Schema.metadata()` 里取出 `settings` 再反序列化，省掉一次元数据查询；代价是任何一次 settings 修改都要走 `update_setting` 做「读最新版、合并 metadata、写回」，而 `STREAM_SETTINGS` 与 `STREAM_SETTINGS_ATOMIC` 两份缓存必须同步——这就是为什么 `put_stream_settings` 的注释要用「所有写都必须经过这三个函数」这种措辞。
- **缓存写入纪律用源码扫描来守。** 一个「必须走 `insert_latest`」的约定，正常做法是 code review；这里做成了一个跑在 `cargo test` 里的全仓文本扫描测试。好处是它不会随着 PR 数量增加而失效，坏处是它对重构脆弱（改个变量名就可能误报或漏报），并且它只覆盖这一条纪律。
- **`ORG_USER_STREAMS` 把「这个 org 有没有用户数据」变成 O(1)。** 这个索引在每次 `insert_latest`/`remove_latest` 里增量维护，并在计数归零时 `remove_if` 掉键。取舍是：任何绕过这两个函数直接写缓存的代码都会让计数漂移，而漂移的后果不是崩溃、是「这个 org 被当成没有数据」——所以才有上面的扫描测试。

**而有一处主核明显更强：** 主核 `engine/db/` 的 catalog 把「列定义」当成**参与事务与崩溃恢复的第一类行数据**，而不是一段可以就地打补丁的 JSON 元数据。它的四张系统表 id 硬编码（`SYS_TABLE_ID`/`SYS_COLUMN_ID`/`SYS_INDEX_ID`/`SYS_INDEXCOL_ID`，用户表从 `CAT_FIRST_USER_ID` 起），系统表 schema 也硬编码在 `catalog_load.c` 里——注释把理由写在头文件里：「查 sys_table 得先知道 sys_table 在哪」，不硬编码就是自举死锁。`catalog_create_table` 走 `write_col_rows`，每列一行 `heap_insert`，而这次插入**带真正的 xid 并写 WAL**，所以建表与恢复是同一套机制；`catalog_load` 把 `sys_column` 读回来时逐行校验 `cno` 落在 `[0, meta.ncols)` 内、并核对 `got == (int)e->meta.ncols`，不等就返回 `E_CORRUPT`——**元数据不一致是损坏，不是容忍项**。还有 `CAT_MAGIC`（`"MDB1"`）与 `CAT_VERSION` 组成的格式闸门，以及 `REC_MAX_COLS`/`SQL_MAX_COLS` 都是 32 的显式上限。OpenObserve 这边，schema 的「版本边界」是靠给两个 JSON 对象的 metadata 里塞 `end_dt`/`start_dt` 字符串来表达的，既没有格式版本号（改语义没有升版位），也没有任何一致性校验：如果只成功写了新版而漏了旧版的 `end_dt`，得到的是一个「两版都声称自己在 t 之后有效」的序列，`get_versions` 会安静地返回两份，没有任何地方会判它损坏。**主核这条路径能在打开库时就报出「列数与元数据对不上」，OpenObserve 做不到，也不打算做**——因为它的取向是「先接受数据，实在不行加宽」，而不是「先保证一致，否则拒绝打开」。

## 源码落点

- `src/infra/src/schema/mod.rs` —— `STREAM_SCHEMAS`（版本序列）与 `STREAM_SCHEMAS_LATEST`（当前版）两张全局表、`ORG_USER_STREAMS` 计数索引、`STREAM_SETTINGS` 与 `ArcSwap` 快照 `STREAM_SETTINGS_ATOMIC`、`SCHEMA_KEY` 前缀、`SERVICE_GRAPH_METRICS_PREFIX`、`mk_key`/`get_cache`/`get_from_db`/`insert_latest`/`remove_latest` 的缓存读写、`get_versions` 的时间窗口补齐逻辑、`count_cached_versions_since` 的「排除最旧一版」、`merge` 的 `get_for_update` 三分支与双行写回、`update_setting`/`delete_fields`/`delete`、`get_merge_schema_changes` 的加宽判定与 `zo_cast` 标记、`SchemaCache` 四字段与 `MemorySize` 实现、`is_widening_conversion` 的完整白名单、`unwrap_stream_settings`/`unwrap_stream_created_at`/`unwrap_stream_start_dt`/`unwrap_stream_is_derived` 一族 metadata 读侧、`get_partition_time_level` 与 `get_partition_time_level_at`、`get_stream_setting_fts_fields`/`index_fields`/`bloom_filter_fields` 的默认字段合并、`org_has_user_stream`、`is_service_source_stream`、`insert_counted`/`remove_counted`/`user_data_org`，以及扫描全仓源码的 `test_every_latest_cache_write_keeps_the_user_stream_index`。
- `src/db/src/schema.rs` —— `merge`/`update_setting`/`delete_fields`/`delete` 四个 `infra::schema` 的门面，每次调用后按 `super_cluster.enabled` 决定要不要把这次变更投给 `o2_enterprise::enterprise::super_cluster::queue`（`schema_merge`/`schema_setting`/`schema_delete_fields`/`stream_delete`）；`set_stream_is_llm` 与 `ensure_gen_ai_fields_in_schema_inner` 展示「先迁 schema 再改 settings」的顺序约束（注释：`The schema migration above must succeed before its query fields are persisted into an already-enabled UDS.`）；`DB_SCHEMA_FIELDS` 用 `LazyLock` 硬编码 `o2_db_*` 字段与唯一的非 `Utf8` 例外 `o2_db_batch_multiplier`（`Int64`）；`list_stream_schemas` 按前缀从 `STREAM_SCHEMAS_LATEST` 过滤出 `StreamSchema`；`list`/`cache`/`list_streams_from_cache`/`get_stream_count_cached` 是按 org 与类型列举。
- `src/common/src/meta/stream.rs` —— `Stream` 聚合视图（`name`/`stream_type`/`stats`/`schema: Vec<StreamField>`/`settings`/`uds_schema`/`total_fields`/`pattern_associations`/`is_derived`/`is_internal`/`inherited_retention_days`）、`StreamSchema`（`stream_name` + `stream_type` + Arrow `Schema`）、`SchemaEvolution`（`is_schema_changed` + `types_delta`）、`SchemaRecords`、`StreamCreate`、`StreamDeleteFields`、`FieldUpdate`/`StreamUpdateFields`。
- `src/config/src/utils/schema.rs` —— `infer_json_schema` 及其 `from_seekable`/`from_map`/`from_values` 三个变体、`infer_json_schema_from_object` 对 `String`/`Number`/`Bool`/`Null` 的映射与「超大数值按字符串保留」的分支、`convert_data_type` 的批内类型合并、`fix_schema` 的四条修正与排序、`format_stream_name` 的字节快路径 + `RE_CORRECT_STREAM_NAME` 慢路径、`format_partition_key` 的 100 字符上限、`schema_eq` 的快慢两段、`filter_source_by_partition_key`。
- `src/config/src/meta/stream.rs` —— `StreamType` 九态与 `support_dynamic_partition`/`support_index`/`support_uds` 三个能力位、`StreamField`、`StreamSettings` 与 `UpdateStreamSettings`、`DistinctField`（`PartialEq` 只比名字，注释用 WARNING 标出）、`PartitionTimeLevel`。
- `src/infra/src/schema/history/mod.rs` + `sqlite.rs` + `postgres.rs` —— `SchemaHistory` trait 的三个方法（`create_table`/`create_table_index`/`create`）、`connect` 按 `meta_store` 分派到 sqlite 或 postgres、`init` 建表建索引；`SqliteSchemaHistory::create` 的 `INSERT ... ON unique violation → Ok(())` 幂等写。
- `src/schema/src/lib.rs` —— `check_for_schema` 的快路径与 `need_insert_new_latest` 的历史补写、`handle_diff_schema` 的 `local_lock` + 缓存重读 + 重试循环、`get_schema_changes`、`check_request_columns_limit`、`stream_schema_exists`、`save_stream_settings` 与 `refresh_local_stream_cache`（后者注释交代了「读回 DB 而非缓存刚写的值」的理由，以及读-插非原子的窗口）。

未建页但相关：`src/compaction/src/retention.rs` 的 `delete_by_date` 在删数据时把 `get_versions` 拿到的旧版逐个写进 `schema_history` 再从元数据库删掉（`schema_versions.pop()` 保留当前版）——**版本历史的持久化归档是保留期删除顺手做的**，这条链路说明「版本序列」的生命周期与文件生命周期是绑在一起的。

## 参考

- [OpenObserve 官方文档：Schema 与 stream 设置](https://openobserve.ai/docs/streams/)
- [OpenObserve GitHub 仓库](https://github.com/openobserve/openobserve)
- [Apache Arrow Schema 与 metadata 规范](https://arrow.apache.org/docs/format/Columnar.html#schema)
- [DataFusion 的 Schema 与类型系统](https://datafusion.apache.org/user-guide/sql/data-types.html)
- [Apaches Arrow 的 JSON 推断实现](https://docs.rs/arrow-json/latest/arrow_json/reader/fn.infer_json_schema.html)

## 与主核 / AI 的关系

主核 `engine/db/` 的 schema 是**由 catalog 事务化维护的行数据**：`catalog_create_table` 拿一个真实 `xid`，把每列一行 `heap_insert` 进 `sys_column`，这次插入与其他任何行插入走同一条 WAL 路径；重新打开库时 `catalog_load` 逐行读回并核对列数，对不上就 `E_CORRUPT`。OpenObserve 的 schema 是**一段 JSON 元数据 + 一套加宽白名单**：没有格式版本号，没有一致性校验，靠 `start_dt`/`end_dt` 字符串表达版本边界，靠 `is_widening_conversion` 表达合法性。两者对「schema 演进」这件事的答案截然不同——主核答案在「先保证同步恢复，再谈演进」，OpenObserve 答案在「先让数据进来，演进就地完成」。对照给 agent 五条工程启示：

1. **「一版元数据 = 一个时间区间」比「一版元数据 = 一个版本号」更好查、更难改。** OpenObserve 用 `start_dt`/`end_dt` 让「某个时刻的 schema」变成一次有序区间查找，代价是每次演进都写两行、且两行必须原子。这个模式值得主核在「按时间可见的 DDL」上借鉴（例如 `TS` 模态的列升降级），但**必须补上 OpenObserve 缺的那一步**：两行的写入要么同一事务，要么在打开时校验「区间互不重叠且无空洞」。只靠注释说「我们总是写两行」是不够的——主核的 `catalog_load` 已经示范了校验要怎么写。
2. **类型演进用白名单，绝不用黑名单。** `is_widening_conversion` 把允许的方向逐条列出，兜底是「升到 `Utf8`」，**任何没列出的方向默认不允许**。这比「除了这几种都允许」安全得多：新出现的 `DataType` 变体会自动落进兜底分支而不是被放过。主核若将来支持 `ALTER TABLE ... TYPE`，正确的默认值同样是「拒绝」。
3. **「不需要升版本」必须是一个显式判定，不能是隐式结果。** OpenObserve 用 `filter(|f| f.metadata().get("zo_cast").is_none())` 从 delta 里剔掉强制转换项，再判 `need_new_version`。如果写成「delta 非空就升版」，那么每次遇到脏数据都会凭空多一个版本，`get_versions` 的窗口查找会退化成线性扫描大量等价版本。**让「什么不算变化」有代码，和让「什么算变化」有代码一样重要。**
4. **缓存的不变量要能被机器验证，而不是靠 review。** 那个扫描 `.rs` 源文件的测试是极端做法，但它抓住了一个真实的失效模式：`ORG_USER_STREAMS` 与 `STREAM_SCHEMAS_LATEST` 必须同步更新，漏一处不会崩、只会让某个 org 被误判为「没有数据」。主核的等价物是 `latch_lock()`/`latch_unlock()` 必须成对、`xid` 必须显式传参（`catalog.h` 里那段「没有 `catalog_set_xid`，这是有意的」的注释就是在守这条）——这些纪律若只写在文档里，PR 数量一多必然破；写成可执行的检查（哪怕是很笨的源码扫描）才守得住。
5. **演进逻辑的中心必须在写路径，而不是读路径。** OpenObserve 把「是否加宽、是否升版」全放在 `check_for_schema`/`handle_diff_schema`（写入侧），读侧只做「按时间挑一版」。这让读路径完全无锁、无重试，代价是写路径要拿两次锁（`local_lock` + 存储层 `get_for_update`）并支持重试。主核的 `mvcc_visible` 也是同一取向：把判断放在写入时把 xmin/xmax 写好，读侧只做比较。**凡是「让读变简单」的设计，都要在写的复杂度上买单，要买得明确。**
