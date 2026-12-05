---
project: greptimedb
feature: catalog-manifest
title: Catalog 与 Region Manifest
page_type: feature
schema_version: 1
refs:
  - path: src/catalog/src/lib.rs
    symbols: [CatalogManager, RegisterTableRequest]
  - path: src/common/catalog/src/lib.rs
    symbols: [format_full_table_name]
  - path: src/mito2/src/manifest/manager.rs
    symbols: [RegionManifestManager]
  - path: src/mito2/src/manifest/action.rs
    symbols: [RegionMetaActionList, RegionEdit]
  - path: src/mito2/src/manifest/storage.rs
    symbols: [ManifestObjectStore]
---
## 一句话职责

元数据分成两层：`CatalogManager` 管**表级**信息（有哪些 catalog / schema / table、每张表的 `TableInfo` 与 `TableId`），`RegionManifestManager` 管**region 级**信息（这个 region 的元数据、当前有哪些 SST 文件、哪些已被删除、flush 到哪个 WAL entry）。前者回答「表在哪」，后者回答「数据文件有哪些」。两者都不碰数据页，也不参与查询执行——它们是「谁的元数据由谁负责」这条边界的物化。

## 机制是什么

**`CatalogManager` 是一个纯 trait，且每个方法都带 `Option<&QueryContext>`。** 方法是 `catalog_names()`、`schema_names(catalog, query_ctx)`、`table_names(catalog, schema, query_ctx)`、`catalog_exists` / `schema_exists` / `table_exists`、`table(catalog, schema, table_name, query_ctx) -> Result<Option<TableRef>>`，以及一批带默认实现的派生方法：`table_id(...)` 通过 `table(...)` 再取 `t.table_info().ident.table_id`、`table_ids(&[TableName])` 与 `table_infos_by_ids(&[TableId])` 都是循环单个查询并**「保序、保重复、缺失返回 None」**。

`table_ids` 的注释值得单读：它「在给定的 catalog 与 schema 里解析名字，不使用 query context，也不做隐式的 PostgreSQL catalog 查找」。**把「隐式 catalog 查找」显式排除掉**，是为了让批量解析的结果可预测。

**表名格式统一走一个函数。** `common/catalog/src/lib.rs` 提供 `format_schema_name`、`format_full_table_name`、`format_full_flow_name`、`build_db_string`、`parse_optional_catalog_and_schema_from_db_string`、`parse_catalog_and_schema_from_db_string`。也就是说**「表怎么被叫」这件事只有一个实现**，而不是散落在 SQL 层、catalog 层、日志里各拼一次。

**`RegionManifestManager` 有一个完整的类图文档。** 注释里用 PlantUML 画了关系：`RegionManifestManager` 组合 `ManifestObjectStore`、`RegionManifest`、`RegionManifestOptions`；`RegionMetaActionList` 内含 `RegionMetaAction`，而 `RegionMetaAction` 是 `ProtocolAction | RegionChange | RegionEdit | RegionRemove` 的四选一；`RegionEdit` 含 `region_version`、`files_to_add`、`files_to_remove`、`flushed_sequence`；`RegionCheckpoint` 含 `last_version` 与可选的 `RegionManifest`。字段是 `file_metadata_interner`、`store: ManifestObjectStore`、`last_version: Arc<AtomicU64>`、`checkpointer: Checkpointer`、`manifest: Arc<RegionManifest>`、`staged: StagedActions`、`stats: ManifestStats`、`stopped: bool`。

**`RegionManifest` 是「一份自洽的文件清单」**：`metadata: RegionMetadataRef`、`files: HashMap<FileId, FileMetaRef>`、`series_indexes`（默认空且跳过序列化）、`series_window_seconds: Option<i64>`（注释：「在首次原生 series 索引发布时固定，过期后保留」）、`removed_files: RemovedFilesRecord`、以及 `flushed_entry_id`。`removed_files` 的注释极长且关键：「同一份 checkpoint 与 action 文件恢复出来的 manifest，在这个字段上可能不同，因为 checkpointer 可能用当前机器时间驱逐一些 removed files。这是可接受的，因为 removed files 不在正常读写路径上」——**这是一处显式承认的非确定性**。

**`RegionEdit` 是「一次文件变更」的完整描述**：`files_to_add`、`files_to_remove`、`series_indexes_to_add` / `_remove`、`timestamp_ms`（注释：「帮助确定文件删除时间」）、`compaction_time_window`、`flushed_entry_id`、`flushed_sequence`、`committed_sequence`，以及 `#[serde(flatten)] wal_recovery: WalRecoveryEdit`。

**`ManifestObjectStore` 是「manifest 目录的对象存储门面」**：`object_store`、`path`、`manifest_cache: Option<ManifestCache>`、`size_tracker`、`checkpoint_storage: CheckpointStorage<CheckpointTracker>`、`delta_storage: DeltaStorage<DeltaTracker>`、`staging_storage: StagingStorage`、`conditional_publication: bool`（注释：「delta 是否条件创建、以及最后一个 checkpoint 是否靠 LIST 找」）。

## 怎么实现的

**文件名即版本号，且零填充。** `delta_file(version)` 返回 `format!("{version:020}.json")`，`checkpoint_file(version)` 返回 `format!("{version:020}.checkpoint")`，`LAST_CHECKPOINT_FILE = "_last_checkpoint"`。零填充到 20 位是为了**字典序等于数值序**——这样对象存储的 `list` 结果天然按版本排序，恢复时只需取最后一个。`DELTA_RE` 与 `CHECKPOINT_RE` 分别匹配 `^\d+\.json` 与 `^\d+\.checkpoint`。

**压缩默认 Gzip，但要能回退。** `DEFAULT_MANIFEST_COMPRESSION_TYPE = CompressionType::Gzip`，同时保留 `FALL_BACK_COMPRESS_TYPE = CompressionType::Uncompressed`，注释写明理由：「为了向后兼容，用户的 manifest 文件可能没有压缩，所以遇到问题时需要回退」。`file_compress_type(path)` 从扩展名反推（`00000000000000000000.json.gz` → GZIP），失败则回落 `Uncompressed`。

**checkpoint 距离可配，且 0 表示禁用。** `RegionManifestOptions.checkpoint_distance` 的注释：「两个 checkpoint 之间的版本区间；设为 0 禁用 checkpoint」。`MitoConfig.manifest_checkpoint_distance` 的默认是 10。

**条件发布支持「两个写者抢同一个版本」。** `conditional_publication` 的注释：「两个写者能否为同一个版本竞争，从而使 delta 以固定名字条件创建、恢复时从列出的最高 checkpoint 开始」。这在共享存储的多副本场景里是必须的——不能假设「只有一个写者会写出 v17」。

**staging 期间的 action 不占版本、不写盘。** `StagedActions` 字段是 `actions: RegionMetaActionList`、`view: Option<Arc<RegionManifest>>`（注释：「有 staged action 时，应用了这些 action 的 manifest 视图」）、`attempted: Option<Vec<u8>>`（注释：「可能已写出的 end commit 的编码字节；重试会提交同样的字节，且这些字节保留期间不追加其它 action」）。`only_adds_staged_files` 则识别「一个重试的导入只添加已 staged 的文件」这种幂等情形。

**删除文件的清理是「按时间戳分组 + 延迟」。** `RemovedFiles` 是 `removed_at: i64` + `files: HashSet<RemovedFile>`，`RemovedFilesRecord` 是它们的列表；`add_removed_files(removed, at)` 只在非空时追加一组；`clear_deleted_files(deleted)` 从各组里剔除真正删掉的文件并丢掉空组；`update_file_removed_cnt_to_stats(stats)` 把总数写进 `stats.file_removed_cnt`。`evict_old_removed_files` 有一条硬分支：**`if !opt.enable_gc { self.removed_files.clear(); return Ok(()) }`**——GC 关着就一条都不留。

**`RemovedFile` 有三种形态且实现了手写反序列化。** `Narthex(FileId)`、`File(FileId, Option<IndexVersion>)`、`Index(FileId, IndexVersion)`，`Deserialize` 用 `#[serde(untagged)] CompatRemovedFile { Enum(...), FileId(FileId) }` 兼容「旧格式里只有 FileId」的情况。

## 关键取舍

**源码事实：** `delta_file` 与 `checkpoint_file` 都把版本号零填充到 20 位，`LAST_CHECKPOINT_FILE` 是 `_last_checkpoint`；`DEFAULT_MANIFEST_COMPRESSION_TYPE` 是 Gzip 但保留 `FALL_BACK_COMPRESS_TYPE` 走 Uncompressed；`checkpoint_distance` 注释写明「设为 0 禁用 checkpoint」；`RegionManifest.removed_files` 的注释明确承认「同一份 checkpoint 与 action 恢复出的 manifest 在该字段上可能不同」；`evict_old_removed_files` 在 `!enable_gc` 时直接 `clear()`；`StagedActions.attempted` 为「重试提交同样字节」保留了已编码字节；`CatalogManager::table_ids` 的注释声明「不使用 query context、也不做隐式 PostgreSQL catalog 查找」。

**架构推论：**
- **文件名即版本、零填充即排序。** 零填充到 20 位让对象存储的 `list` 天然按版本有序，恢复时「取最后一个 checkpoint + 之后所有 delta」是纯字符串操作。这是把「分布式对象存储没有原子计数器」这件事用命名约定绕过去的典型手法：**不引入序号服务，让文件名承担顺序。**
- **压缩要能回退，因为历史数据不会跟着代码升级。** `FALL_BACK_COMPRESS_TYPE` 的存在说明「读路径必须容忍旧格式」是硬需求。主核若改页格式，同样需要「读到旧魔数就走旧解码器」。
- **`removed_files` 的非确定性是被接受的。** 这处注释极其珍贵：它承认了「同一份输入恢复出不同输出」的可能，并给出理由（removed files 不在读写路径上）。**在元数据系统里，把「哪些字段允许非确定」写清楚，比追求全局确定更现实。**
- **checkpoint 距离可设为 0 来禁用。** 这让「宁可恢复慢也别写额外文件」成为一种可配置的选择，而不是硬编码策略。
- **staging 期间不占版本、不写盘，靠 `attempted` 做幂等。** 这是「一次重分区可能产生大量中间文件，但你不想为每一步都推进版本」的解法：把全部 action 攒在内存里，最后一次性提交；重试时提交同一份字节，因此幂等。
- **`CatalogManager` 每个方法都吃 `QueryContext`。** 这暗示元数据可见性可能是 per-session 的（不同租户看到的表不同）。代价是每次查表都要传上下文，好处是权限与可见性无法被「忘记检查」。

**而有一处主核明显更强：** 主核 `engine/db/` 的 catalog 是**单进程内存结构 + 磁盘页**：`catalog/catalog.c` 里的系统表与用户表在同一个 pager 下，建表/删表与数据写入走同一套 WAL 与同一个事务边界，所以「表存在」与「数据可读」是**原子的**。GreptimeDB 把这两件事拆到了两个存储：表级信息在 meta 服务（靠 `CatalogManager` 背后的 KV 后端），region 级文件清单在对象存储上的 manifest 文件里。于是存在一个真实窗口：**meta 认为表已创建、但 region manifest 还没写出**（或反之）。这个窗口在 `RegionManifestManager::new` 的 `flushed_entry_id` 参数、`RegionMetaActionList` 的多 action 提交、以及 `conditional_publication` 的「两写者抢版本」注释里都能看到补丁痕迹。主核不存在这个窗口，因为它的表定义与数据页在同一次 `db_` 调用里落盘。另一处差距是审计：主核的 catalog 改动会进 WAL，能重放；GreptimeDB 的 manifest 采用「delta + checkpoint」形式，历史 delta 会被 checkpointer 合并掉，**改动的完整历史不保证保留**。

## 源码落点

- `src/catalog/src/lib.rs` —— `CatalogManager` trait 全方法与 `table_ids` / `table_infos_by_ids` 的「保序保重复」注释、`RegisterTableRequest` / `DeregisterTableRequest` / `RenameTableRequest` 等请求类型、`system_schema` 与 `information_extension` 模块。
- `src/common/catalog/src/lib.rs` —— `format_full_table_name` / `format_schema_name` / `build_db_string` / `parse_catalog_and_schema_from_db_string` 的名字格式约定。
- `src/mito2/src/manifest/manager.rs` —— 类图文档、`RegionManifestManager` 全字段、`RegionManifestOptions.checkpoint_distance` 与 `conditional_publication`、`StagedActions` 三字段与 `only_adds_staged_files`。
- `src/mito2/src/manifest/action.rs` —— `RegionManifest` 全字段与 `removed_files` 的长注释、`RegionMetaActionList` 与 `split_region_change_and_edit`、`RegionEdit` / `WalRecoveryEdit`、`RegionCheckpoint`、`RemovedFiles` / `RemovedFile` 的兼容反序列化。
- `src/mito2/src/manifest/storage.rs` —— `delta_file` / `checkpoint_file` 的零填充、`LAST_CHECKPOINT_FILE`、`DELTA_RE` / `CHECKPOINT_RE`、`ManifestObjectStore` 全字段、`file_compress_type`。
- `src/mito2/src/manifest/checkpointer.rs` —— `Checkpointer` 的合并触发与 `RegionCheckpoint` 的写出。

## 参考

- [GreptimeDB 官方文档：元数据与 Catalog](https://docs.greptime.com/user-guide/concepts/data-model)
- [Apache Iceberg 表规范：元数据文件](https://iceberg.apache.org/spec/)
- [Delta Lake 事务日志协议](https://github.com/delta-io/delta/blob/master/PROTOCOL.md)
- [GreptimeDB 源码仓库](https://github.com/GreptimeTeam/greptimedb)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 `catalog/catalog.c` 与 `wal/`，这一页给出五条 agent 启示：

1. **用命名约定承担顺序，避免引入序号服务。** 零填充 20 位让 `list` 天然有序，恢复逻辑变成「取最后一个 checkpoint + 之后的 delta」。主核若要写多份元数据快照，也可以用同样的命名约定而不是维护一个分配器。
2. **读路径必须容忍旧格式，且要有回退常量。** `FALL_BACK_COMPRESS_TYPE` + `RemovedFile` 的手写 `Deserialize` 是两条落地手法。主核改页/记录格式时必须同时写「旧魔数 → 旧解码器」。
3. **把「允许非确定的字段」写进注释。** `removed_files` 的长注释是范式。主核若引入任何依赖机器时间或调度顺序的字段，必须在头文件里声明「该字段不参与一致性判断」。
4. **元数据操作要能幂等重试。** `StagedActions.attempted` 保留已编码字节以保证重试提交同一份内容。主核的 DDL 路径若可能被重试，同样需要「同一份字节重放不产生第二个版本」。
5. **每个元数据查询都传上下文，别留「忘记鉴权」的口子。** `CatalogManager` 的每个方法都吃 `Option<&QueryContext>`。主核的 `catalog/catalog.c` 公开函数若不带会话参数，权限与可见性就只能靠调用方自觉。
