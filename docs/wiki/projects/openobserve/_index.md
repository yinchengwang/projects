---
project: openobserve
page_type: overview
display_name: OpenObserve
repo: https://github.com/openobserve/openobserve
license: AGPL-3.0
language: TypeScript
stars: 23201
stars_as_of: 2026-11-29
refs:
  - path: src/ingester/src/writer.rs
    symbols: [Writer, WriterKey, WRITERS, should_rotate, freeze_memtable]
  - path: src/infra/src/schema/mod.rs
    symbols: [STREAM_SCHEMAS_LATEST, SchemaCache, mk_key, is_widening_conversion]
  - path: src/core/src/auth.rs
    symbols: [AuthExtractor, org_from_path, V2_ORG_MODULES]
  - path: src/search_service/src/partition/mod.rs
    symbols: [generate_partitions]
  - path: src/compaction/src/retention.rs
    symbols: [generate_retention_job, delete_by_date]
  - path: src/promql/src/engine/mod.rs
    symbols: [Engine]
---

## 一句话职责

OpenObserve 是一个把日志、指标、链路、profiling 四种可观测性数据统一装进「列式文件 + 对象存储」的云原生后端：写入先落 WAL 与内存列式表，冻结后写成带时间范围的 Parquet 文件，文件清单交给元数据库记账，查询靠 DataFusion 把文件当表读、靠时间分区并行切分、靠 tantivy 与 bloom 在扫描前裁文件。本目录用五组十篇机制页加若干补充页，把这条链路从「一次 HTTP 写入」讲到「多租户鉴权」。

## 机制是什么

**一句话概括架构取向：数据是不可变的列式文件，元数据是可变的小行，两者用「文件清单」这个中介解耦。** 这条取向决定了后面所有的取舍：因为文件不可变，所以它可以被任意缓存、任意并行读、任意重放；因为元数据小，所以它可以住进 SQLite/PostgreSQL 并支持按前缀扫描；因为两者之间隔着一层清单，所以合并、保留期删除、查询裁剪都是「改清单 + 写新文件」，而不是「改文件」。

**写入侧是三层：预处理 → WAL + memtable → 冻结。** `core` 的 `ColumnarBuckets` 把一次请求的行直接追加进 Arrow `ColumnBuilder`（稀疏列懒创建、`filled` 计数补 null），`ingester` 的 `WRITERS` 按桶把行分发到 `Writer`；`Writer::write_batch` 把同一批数据**编码一次、复用两次**——一份 Arrow IPC 字节追加进 `wal` crate 的 `.wal` 文件，一份留在 `MemTable` 里。`should_rotate` 是双阈值（WAL 压缩后/未压缩字节数、memtable 的 Arrow 内存量）加一个「超龄」条件（`created_at + max_file_retention_time`），保证写入量小的 stream 也会落盘。轮转时 `freeze_memtable` **在持有 memtable 写锁的情况下**把新 `Immutable` 插进 `IMMUTABLES`，注释的原话是 `no reader sees the rows in neither place`。

**落盘是「一 stream 一小时一 Parquet」，或者「一个 memtable 几个 `.pack`」。** 文件名编进 `min_ts`/`max_ts`（`{min_ts}.{max_ts}.{id}_{seq}.parquet`），于是查询侧不打开文件就能知道时间范围；footer 里再写一遍 `min_ts`/`max_ts`/`records`/`original_size`，两条通道互为补充。崩溃恢复靠 `.lock` 文件清单：写 `.par` → 建 `.lock` → 删 `.wal` → 改名 `.parquet` → 删 `.lock`，进程在任一步被杀都能从残留形态判断「这个文件完整不完整」。

**整理与生命周期都建在「文件清单 + 一致性哈希」上。** compaction 侧为每个 stream 维护一个「已整理到哪」的 offset（`db/compact/files` 的 `get_offset`/`set_offset`），`generate_job_by_stream` 用分布式锁 + 重读 offset 的方式认领 stream，`job_range` 按小时或按天切窗口，**未来的窗口不生成作业**（先等）。保留期侧把删除拆成两段：`generate_retention_job` 算过期区间并按天登记任务，`delete_by_date` 删清单行，`deleted::delete`/`drain` 之后做延迟物理删除；两者都用 `get_node_from_consistent_hash` 决定「这个作业该谁做」，**没有抢锁、没有心跳**。

**查询是多级裁剪加并行分区。** `search` 把文件列表注册成 DataFusion 表（`TableBuilder`），`search_service` 用 `generate_partitions` 把时间范围切成一串可并行、可早出的分区，`tantivy` 与 bloom（`bloom_pruner::prune`）在扫描前把不可能命中的文件整块排除。`promql` 是独立于 SQL 的求值引擎：`DEFAULT_LOOKBACK` 与 `MAX_DATA_POINTS` 决定「一个点要看多远、一次最多返回多少点」，`align_start_end` 把请求区间对齐到 step 网格。

**元数据侧是「一个 Arrow Schema 装下一个 stream 的一切」。** `infra::schema` 用 `/schema/{org}/{type}/{name}` 当键，`STREAM_SCHEMAS` 存「按 `start_dt` 排序的版本序列」、`STREAM_SCHEMAS_LATEST` 存「当前生效版」，`SchemaCache` 把 `fields_map` 包在 `Arc` 里让宽表克隆不深拷贝。列结构、stream 设置、创建时间、是否派生**全都塞在 Arrow Schema 的 `metadata()` 里**，演进靠 `is_widening_conversion` 这张类型白名单，靠「旧版补 `end_dt`、新版补 `start_dt`」表达时间边界。租户侧则从 URL 第一段解析组织（`org_from_path` 加 `V2_ORG_MODULES` 的 13 项例外表），`AuthExtractor` 把「凭证、动作、对象、组织、许可证位」打成坐标，`check_permissions` 委托给 OpenFGA，组织设置与组织状态各自有缓存与 watch。

**盘点上，这是一个 Rust 后端 + TypeScript 前端的大仓**：`src/` 下 2556 个 `.rs`、约 149.9 万行、43 个 crate，`web/` 下 9165 个前端文件（6284 `.ts` + 2204 `.vue`）本目录不建页。主要体量集中在 `core`（40.1 万行）、`infra`（27.4 万）、`api/management`（20.6 万）、`config`（18.6 万）、`search`（7.3 万）、`db`（3.8 万）、`api/http`（3.7 万）、`synthetics`（3.3 万）、`promql`（3.2 万）、`api/search`（3.0 万）、`search_service`（2.5 万）、`compaction`（1.0 万）。

## 怎么实现的

本目录按 **5 个机制组、共 10 篇机制页**组织，另加 `e01`、`e02` 两篇补充机制页与这份总览：**A 写入与持久化（2 篇）**、**B 整理与生命周期（2 篇）**、**C 查询与索引（2 篇）**、**D 搜索执行（2 篇）**、**E 元数据与租户（2 篇）**。每篇都只回答一个问题、都写清「不负责什么」，这样查一处机制时不必顺着整条链路读一遍。

**A 组讲「一次写入如何变成一份可查的数据」。** `a01-wal-ingest` 从 `ColumnarBuckets` 的列式建桶讲到 `freeze_memtable` 的锁顺序：`WRITERS` 是 `Vec<RwMap<WriterKey, Arc<Writer>>>`，桶数等于 `bucket_num + MEM_TABLE_INDIVIDUAL_STREAMS.len()`；共享 memtable 模式下 `WriterKey` 的 `org_id` 会被改写成 `shared_org_{bucket_idx}`（**桶号本身就是身份**）；`preprocess_batch` 让 WAL 与 memtable 共用同一个 `RecordBatch`，再用 `std::mem::take` 立刻释放原 JSON；`write_batch` 与 `write_batch_synced` 是两条独立的耐久承诺，不是一个布尔参数。`a02-parquet-persist` 讲落盘的两个形态（一 stream 一小时一 `.parquet` / 一 memtable 若干 `.pack`，后者只是把完整 Parquet 首尾相接）、文件名里编进 `min_ts`/`max_ts` 的用途、`PARQUET_MAX_ROW_GROUP_SIZE = 128 * 1024`、`_timestamp` 刻意关字典编码改用 `DELTA_BINARY_PACKED`、bloom 的 NDV 按 `rg_size / NDV_RATIO` 反算、以及 `.lock` 清单把「进程死在哪一步」变成四种可区分形态。

**B 组讲「文件如何被整理、如何过期」。** `b01-compaction-merge` 的两条主线是「offset 认领」与「窗口切分」：`get_offset` 返回 `(i64, String)`——偏移加正在处理的节点 uuid；`generate_job_by_stream` 抢到锁后**必须重读一次 offset**（注释 `maybe other node locked it first`）；`job_range` 让「窗口起点」与「offset」成为同一个问题；未来的窗口不生成作业。执行侧 `JobScheduler` 把 `recv` 串行化、每 `ttl = max(60, job_run_timeout / 4)` 秒续一次命、`holds_stream` 的日粒度作业要自己释放 stream 锁；`merge_files` 的输出 schema 是「最新 stream schema 与输入字段的交集」，既有新字段也不丢老列。`b02-retention-delete` 讲两段式删除：`generate_deletion_dates` **只输出被完整覆盖的天**（`start + day_micros(1) <= end`），`delete_by_date` 删清单行后再用 `level_prune_cutoff` 剪掉 `partition_time_level.changes` 里过期的记录（且必须 `get_from_db` 而不是读缓存），`deleted::delete` 与 `drain` 是宽松/严格两种模式，而 `delete_batch` 里有一行 `let strict = strict || is_org_deleting(org_id).await?` ——**组织整体删除时任何批次都必须严格**。

**C 组讲「查询引擎与索引裁剪」。** `c01-datafusion-engine` 拆开 DataFusion 外壳的六块：`create_runtime_env` 注册 `memory:///` 与 `wal:///` 两个自定义 `ObjectStore`（**让内存表与未落盘 WAL 数据能以「文件」身份参与查询**）、内存池三选一后套 `TrackConsumersPool` 再套 `PeakMemoryPool`（下限 `256MB`）、`OpenobserveQueryPlanner` 只在特定 `feature_*` 开关下才替换默认计划器、两处明确的「为兼容分布式拆分而关掉优化器」痕迹（`enable_physical_uncorrelated_scalar_subquery` 与 `enable_join_dynamic_filter_pushdown`）、`TableBuilder` 的四个可选项（排序声明 / 文件统计缓存 / 索引补过滤 / 时间补过滤）、`register_udf` 的内置函数清单与按 org 加载的 VRL transform。`c02-tantivy-index` 讲三套辅助结构：Tantivy 索引（`_all` 字段承载所有 FTS 字段、二级索引用 `"raw"` tokenizer + fast field、`_timestamp` 保留 i64 + FAST）、按小时聚合的 bloom filter、以及 `bloom_pruner::prune` 如何在扫描前整块排除文件。

**D 组讲「一次查询如何被切开并早出结果」。** `d01-search-partition` 的核心是 `PartitionSqlContext` 里那个 `time_splittable_output` 标志，注释把判据写死了：`Agg cache slices merge state; any other split concatenates final rows, which only time-ordered rows and histograms cut on their bucket grid survive.` —— **只有「按时间有序」或「直方图落在桶网格上」两种形态，切开再拼才等价于不切**。`calculate_partition_settings` 的两次对齐（`step < min_step` 抬高、`step % min_step` 向下取整）与「`max_query_range` 反过来压小步长」这个容易被忽略的相互作用；`generate_partitions` 的三条判据（有直方图偏移就整段一个分区、复杂查询整段一个分区、否则走 mini partition）。`d02-promql-engine` 讲六层结构：解析期就用 `SupportedModifiers` 拒掉求值器做不到的 binary fill 修饰符（**解析成功不等于能求值**）、`TableProvider` 的 `ScanSource` 三态（`Table` 物化 / `HashSorted` 逐系列 / `Blocks` 直读 MIDX 块）、`Engine::exec` 的三件预处理（`grouping_labels` 只加载需要的标签、`labels_dropped_at_root` 判定「可证明丢弃全部标签」从而完全不加载标签列、`uses_at`）、以及三级快速路径。

**E 组讲「元数据与租户」，也就是本目录新增的两篇。** `e01-stream-schema` 讲一个 stream 的列结构如何被维护与演进：`/schema/{org}/{type}/{name}` 是身份、`STREAM_SCHEMAS` 存版本序列而 `STREAM_SCHEMAS_LATEST` 存当前版、`SchemaCache` 把 `fields_map` 包进 `Arc`、`is_widening_conversion` 是类型白名单、`merge` 用存储层的 `get_for_update` 把「读-判-写」塞进一把锁、版本边界靠给两份 JSON 的 metadata 塞 `end_dt`/`start_dt`、`zo_cast` 是「不升版本」的逃生口、以及那个扫描全仓 `.rs` 来强制「缓存写入必须走 `insert_latest`」的测试。`e02-tenant-auth` 讲请求如何被认出身份与组织：`org_from_path` 用一张 13 项常量表切开「v2 路由」与「普通路由」两个世界、`AuthExtractor` 九字段是鉴权坐标、`check_permissions` 在 OSS 下恒 `false` 而在企业版委托 OpenFGA（且用 `user.email` 而非入参 id）、四种旁路各自「旁路 RBAC 但不旁路组织归属与许可证位」、`Session::` 标记必须防伪造、密码哈希缓存键是 `SHA-256(salt‖0x00‖pass)`、组织设置「缓存优先 + 闭包挑选 + 分字段写」、保留期四级回退里「估算可降级、删除不可降级」、以及 `blocked_orgs_middleware` 如何把封禁变成一层中间件。

## 关键取舍

**源码事实：** `ingester/src/writer.rs` 的 `freeze_memtable` 在持有 memtable 写锁时插入 `IMMUTABLES`，注释 `no reader sees the rows in neither place`；`preprocess_batch` 用 `std::mem::take` 清掉 `entry.data` 与 `entry.batch`，注释说明 WAL 与 memtable 共用同一份 Arrow IPC 字节；`wal/src/lib.rs` 的 `FILE_TYPE_IDENTIFIER` 是 13 字节 `OPENOBSERVEV2`、`ENTRY_HEADER_LEN = 8`（crc32 + 压缩长度）；`parquet.rs` 的 `generate_filename_with_time_range` 把 `min_ts`/`max_ts` 编进文件名，`PARQUET_MAX_ROW_GROUP_SIZE` 是 `128 * 1024`；`ingester/src/pack.rs` 的模块文档写 `Each segment is a complete, self-contained parquet file`；`ingester/src/wal.rs` 的五步 `.lock` 流程（写 `.par` → 建 `.lock` → 删 `.wal` → 改名 `.parquet` → 删 `.lock`）；`merge/job.rs` 抢锁后重读 offset，注释 `maybe other node locked it first`；`merge/file.rs` 的输出 schema 是「最新 schema ∩ 输入字段」；`retention.rs` 的 `generate_deletion_dates` 注释 `only for the days fully covered by the range`；`deleted.rs` 的 `delete_batch` 里 `let strict = strict || is_org_deleting(org_id).await?`；`datafusion/exec.rs` 注册 `memory:///` 与 `wal:///` 两个 `ObjectStore`，`DATAFUSION_MIN_MEM = 256MB`；`datafusion/exec.rs` 里 `enable_join_dynamic_filter_pushdown = false` 的理由是运行期 `DynamicFilterPhysicalExpr` 过不了 `RemoteScan`/Flight 边界；`partition/mod.rs` 的 `time_splittable_output` 注释 `Agg cache slices merge state; any other split concatenates final rows, which only time-ordered rows and histograms cut on their bucket grid survive.`；`promql/src/lib.rs` 的 `DEFAULT_LOOKBACK`/`MAX_DATA_POINTS`；`promql/src/parser.rs` 的 `SupportedModifiers` 拒绝 binary fill 修饰符；`infra/src/schema/mod.rs` 的 `SchemaCache::fields_map` 用 `Arc` 的理由是「宽表可能有上千条索引」；`is_widening_conversion` 是逐条列举的白名单；`core/src/auth.rs` 的 `V2_ORG_MODULES` 是 13 项手维护常量；`check_permissions` 在 OSS 下的实现体是 `false`，而 `check_folder_write_permissions` 在 OSS 下是 `true`；`db/src/organization.rs` 的 `org_retention_defaults` 注释 `a failed read is an error, never the possibly shorter global value.`

**架构推论：** 「不可变文件 + 可变小元数据 + 中间一层文件清单」是这个仓的主线。所有机制都能在这条线上找到位置：写入把可变状态压到 WAL 与 memtable（并尽快冻结成不可变）；落盘把不可变状态变成带时间范围的文件名；合并与删除改的都是清单而不是文件；查询靠清单剪文件、靠文件名与 footer 剪时间。**代价被推给了「重写整块」**：改一行数据要重写整文件，删一小时数据要重登记清单，所以 B 组的两篇（合并、保留期）在本仓里是体量不小的一块，而不是收尾工作。

**架构推论：** 「阈值 + 时间」取代了「容量 + 请求」。轮转看 WAL 与 memtable 两个字节量外加文件年龄；合并窗口看 offset 是否落到过去的小时/天；删除只输出「被完整覆盖的天」。**每一处都在避免「按事件驱动」**——因为事件驱动要求知道「现在有没有人还在读这个文件」，而那需要引用计数与全局协调；用时间与字节量做阈值，就不需要。

**架构推论：** 「配置化的类型能力」比「运行时的能力探测」更常见。`StreamType` 用三个 `support_*()` 方法回答「能不能 UDS / 能不能建索引 / 能不能动态分区」；`PartitionTimeLevel` 决定窗口粒度；`ScanSource` 三态决定 promql 怎么读。这三处都是**编译期查表**而不是运行时探测，省掉了每条路径上一个 `if let Some(cap) = ...`。

**架构推论：** 多处「同一件事有两个入口」，且都写明了为什么。`write_batch` 与 `write_batch_synced`（异步/同步耐久）、`delete` 与 `drain`（宽松/严格）、`get_org_setting` 与 `read_org_setting_primary`（读缓存/读主库）、`set_org_setting` 与 `set_org_ai_settings`（写全部/写一个字段）、`SchemaCache::new` 与 `new_from_arc`（接管/共享）。**把「两种语义不同的路径」做成两个名字，比给一个函数加布尔参数更难写错**——因为调用方必须为「我用哪一个」做一次显式选择。

**架构推论：** 元数据的「一致性」被明确降级为「最终一致」，而数据本身的一致性由文件不可变性保证。这解释了为什么组织设置要 watch、schema 要在写完 settings 后主动 `refresh_local_stream_cache`（注释承认「读与插不是原子，期间提交的写可能被覆盖，直到这个 stream 下次写」）、组织状态要 `broadcast_*` 到协调器。**元数据可以短暂不一致，因为它总有一个「下次写」或「watch 事件」会把它拉回来；而数据文件一旦写完就不会再变，所以不需要一致性协议。**

**而有一处主核明显更强：** 主核 `engine/db/` 在**「一次崩溃之后到底发生了什么」**这个问题上有完整答案，OpenObserve 只给出分层的近似。主核的 WAL 记录头是 28 字节（`WAL_HDR`），带 `lsn`/`prev_lsn`/`xid`/`type`/`page_id`/`slot`/`blen`/`alen`/`slot_off`，还有 32 字节文件头（`WAL_MAGIC` `"WAL1"`、`WAL_FORMAT_VERSION`、`WAL_ENDIAN_MARKER` 字节序探针），记录类型覆盖 `WAL_BEGIN`/`WAL_COMMIT`/`WAL_ABORT`/`WAL_INSERT`/`WAL_UPDATE`/`WAL_PAGEINIT`/`WAL_CHECKPOINT`/`WAL_ABORT_DONE`，恢复时能靠 `prev_lsn` 走 undo 链把未提交事务精确回滚、靠 `WAL_ABORT_DONE` 判断哪些前像可以随日志一起扔；commit 状态另有 `clog` 独立落盘，且 `txn_clog_sync` 的调用时机被规定在**截断 WAL 之前**（注释：顺序反了「提交状态随日志一起没了 → 重启后已提交的数据全部不可见」），恢复时 `txn_clog_max_xid` 与日志里的最大 xid 还要「两边取大」以免 xid 倒退。OpenObserve 的 WAL entry 只有 crc + 压缩长度 + 载荷，没有事务边界、没有 undo、没有页槽定位；`FORMAT_VERSION` 只标在文件头里表示「后面跟一个头长度 + 头内容」，schema 的版本演进反而完全不带格式版本号；崩溃恢复靠 `.lock` 文件清单**推断**「这个文件完整不完整」，而不是靠日志**重演**。对日志类数据这是合理的（丢几行日志远不如丢一笔转账严重，而且对象存储上的 Parquet 文件本身就是不可变且原子可见的），但**主核这条路径能在一次崩溃后算出「哪条记录属于未提交事务、该撤到哪个 slot」，OpenObserve 做不到，也不需要做**。

## 源码落点

| 路径 | 关键符号 | 作用 |
|---|---|---|
| `src/core/src/ingestion/columnar.rs` | `ColumnarBuckets` / `ColumnBuilder` / `BUILDER_START_ROWS` | 一次写入请求的行直接追加进 Arrow 列构建器，稀疏列懒创建 |
| `src/ingester/src/writer.rs` | `Writer` / `WRITERS` / `should_rotate` / `freeze_memtable` | 按桶分发写入、双阈值轮转、冻结时的锁顺序 |
| `src/wal/src/writer.rs` + `src/wal/src/lib.rs` | `Writer` / `HasherWrapper` / `FILE_TYPE_IDENTIFIER` / `ENTRY_HEADER_LEN` | snappy 帧 + crc32 的 WAL 字节流 |
| `src/ingester/src/memtable.rs` + `src/ingester/src/stream.rs` | `MemTable` / `Stream` / `Partition` | 内存列式表的 org/stream/partition 三层结构 |
| `src/config/src/utils/parquet.rs` | `new_parquet_writer` / `generate_filename_with_time_range` | Parquet 写选项与「文件名即时间范围」契约 |
| `src/ingester/src/pack.rs` + `src/ingester/src/wal.rs` | `PackWriter` / `check_uncompleted_lock_files` | `.pack` 多段打包与 `.lock` 崩溃恢复清单 |
| `src/compaction/src/merge/job.rs` + `file.rs` | `generate_job_by_stream` / `job_range` / `merge_files` | offset 认领、窗口切分、合并输出 schema |
| `src/compaction/src/worker.rs` | `JobScheduler` / `MergeWorker` / `MergeBatch` | 三级流水、续命、stream 锁释放 |
| `src/compaction/src/retention.rs` + `src/compaction/src/deleted.rs` | `generate_retention_job` / `delete_by_date` / `drain` | 两段式删除与宽松/严格模式 |
| `src/search/src/datafusion/exec.rs` + `planner.rs` | `create_runtime_env` / `TableBuilder` / `OpenobserveQueryPlanner` | DataFusion 外壳、自定义 ObjectStore、计划器扩展 |
| `src/tantivy_utils/src/index_builder/mod.rs` + `src/search/src/bloom_pruner.rs` | `create_tantivy_index` / `build_tantivy_schema` / `prune` | 全文与倒排索引、bloom 文件裁剪 |
| `src/search_service/src/partition/mod.rs` + `settings.rs` | `generate_partitions` / `calculate_partition_settings` | 时间分区切分与「切开是否等价」判定 |
| `src/promql/src/lib.rs` + `engine/mod.rs` | `Engine` / `TableProvider` / `align_start_end` | 独立于 SQL 的 PromQL 求值引擎 |
| `src/infra/src/schema/mod.rs` + `src/schema/src/lib.rs` | `STREAM_SCHEMAS_LATEST` / `SchemaCache` / `is_widening_conversion` / `handle_diff_schema` | 版本化 schema、加宽白名单、演进入口 |
| `src/core/src/auth.rs` + `src/db/src/organization.rs` | `AuthExtractor` / `org_from_path` / `V2_ORG_MODULES` / `get_org_setting` | 多租户路径解析、鉴权坐标、组织级设置 |

## 参考

- [OpenObserve 官方文档](https://openobserve.ai/docs/)
- [OpenObserve GitHub 仓库](https://github.com/openobserve/openobserve)
- [Apache Parquet 文件格式规范](https://parquet.apache.org/docs/file-format/)
- [Apache DataFusion 用户手册](https://datafusion.apache.org/user-guide/)
- [Apache Arrow 列式格式规范](https://arrow.apache.org/docs/format/Columnar.html)
- [tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)
- [PromQL 的语义与函数参考](https://prometheus.io/docs/prometheus/latest/querying/basics/)

## 与主核 / AI 的关系

OpenObserve 与主核（多模态数据库内核 `engine/db/`）在「写入如何变持久」「元数据如何演进」「查询如何少读」「租户如何隔离」四个问题上同构，但取向几乎处处相反：主核以 WAL + MVCC + buffer pool 的可变存储为核心，一切以「单个库的一致性」为最高优先级；OpenObserve 以不可变列式文件 + 文件清单为核心，一切以「一个进程服务无限多租户、存储成本随数据量线性」为最高优先级。

**其一，可变页 vs 不可变文件。** 主核的页必须支持原地更新，于是需要 latch、脏页刷盘、`WAL_BEGIN`/`WAL_COMMIT` 与 undo 链；OpenObserve 的文件一旦发布不再改变，于是段内并发控制几乎消失，代价是「改一行 = 重写整文件」，这条代价被 B 组的合并与保留期承担。

**其二，`prev_lsn` undo 链 vs `.lock` 残留清单。** 前者能在崩溃后**重演**出「哪个事务算数」；后者只能**推断**「这个文件完整不完整」。前者需要 28 字节记录头 + clog 独立落盘 + 严格的操作顺序（`txn_clog_sync` 必须在截断 WAL 之前）；后者只需要一个文件名列表和五步顺序。

**其三，schema 由事务维护 vs schema 靠加宽白名单自愈。** 主核把列定义写进 `sys_column`，每列一行，与业务数据共用 WAL 与 xid，打开库时校验列数对不上就 `E_CORRUPT`；OpenObserve 把 schema 与设置一起塞进 Arrow `Schema.metadata()` 的 JSON 里，靠 `is_widening_conversion` 白名单和 `zo_cast` 逃生口演进，没有任何一致性校验。

**其四，单库单世界 vs 路径即租户。** 主核 `db_open` 打开一个库就是一个世界，`db_connect` 共享缓冲池与 WAL 但不共享 xid 与快照；OpenObserve 一个进程服务无限多组织，组织身份从 URL 第一段流进每个请求，鉴权结论由外部授权服务 + 本地缓存 + 许可证位三方拼出。

**其五，可观测量证明「少读了」。** 主核的 `db_vec_page_reads` / `db_ft_page_reads` / `db_geo_page_reads` / `db_ts_page_reads` / `db_graph_reads` 是同一口径的计数器（`db.h` 里每个模态的诊断函数都注一句「和 X 是同一个思路：用可观测量证明『少读了』」）；OpenObserve 的对应物是 `STREAM_SCHEMAS.stats()` 这类缓存统计、`bloom_pruner` 的裁剪计数、以及 `status` 接口里逐个缓存的 `(len, cap, mem_size)` 三元组。**两者都把「效率」变成可观测的数，而不是靠读代码相信。**

对 agent 工程的 5 条启示：其一，**先把「什么是不可变的」定下来**，整条链路的并发控制难度就由这个决定——OpenObserve 用不可变文件换掉了段内锁，主核用 WAL + MVCC 换掉了文件级不可变，两条路都自洽，混着用必然出洞。其二，**元数据的版本边界要有格式版本号与一致性校验**，`start_dt`/`end_dt` 字符串这套做法省事，但它把「区间互不重叠且无空洞」这个不变量留给了调用方，而主核的 `CAT_MAGIC`/`CAT_VERSION` + `got != ncols → E_CORRUPT` 才是可交付的写法。其三，**「两种语义不同的路径」要两个名字**（`write_batch` / `write_batch_synced`、`delete` / `drain`、`set_org_setting` / `set_org_ai_settings`），绝不给一个函数加布尔开关——布尔开关会被调用方忘掉，而忘掉耐久承诺是致命的。其四，**容错等级按「错了会怎样」分级**（`global_retention_days` 可降级因为只影响估算，`org_retention_defaults` 不可降级因为影响真实删除；主核的 `btree_open` 失败绝不 `continue` 因为「索引静默消失」会退化成全表扫描而不报错）。其五，**关键不变量要能被机器验证**——OpenObserve 那个扫描全仓 `.rs`、要求每处 `STREAM_SCHEMAS_LATEST.write()` 都走 `insert_latest` 的测试很笨，但它守住了一条只靠 review 必然破的纪律；主核「`latch_lock()` 与 `latch_unlock()` 成对」「xid 必须显式传参」（`catalog.h` 里那段「没有 `catalog_set_xid`，这是有意的」）也是同一类要求。
