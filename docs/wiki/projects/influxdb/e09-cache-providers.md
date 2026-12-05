---
project: influxdb
feature: cache-providers
title: last 与 distinct 缓存的树形结构与 UDTF 出口
page_type: feature
schema_version: 1
refs:
  - path: influxdb3_cache/src/last_cache/cache.rs
    symbols: [LastCache, LastCacheKey, LastCacheStore, ValueColumnType, CreateLastCacheArgs]
  - path: influxdb3_cache/src/last_cache/provider.rs
    symbols: [LastCacheProvider, write_wal_contents_to_cache, evict_expired_cache_entries, create_cache_from_definition]
  - path: influxdb3_cache/src/last_cache/table_function.rs
    symbols: [LAST_CACHE_UDTF_NAME, LastCacheFunction]
  - path: influxdb3_cache/src/distinct_cache/table_function.rs
    symbols: [DISTINCT_CACHE_UDTF_NAME, DistinctCacheFunction]
  - path: influxdb3_cache/src/parquet_cache/mod.rs
    symbols: [ParquetCacheOracle, MemCacheOracle, create_cached_obj_store_and_oracle]
---
## 一句话职责

在写入路径上同步维护「每系列最近 N 个值」与「若干列的去重值集合」，并把它们注册成可以直接 `SELECT ... FROM last_cache(...)` 的表函数——InfluxDB 3 用内存换查询延迟的全部实现。

## 机制是什么

`influxdb3_cache` 里有三类缓存，各自解决一个具体的时序查询痛点：

**last cache（最近值缓存）。** `LastCache` 的字段注释把语义写全了：`count: LastCacheSize`（「Once the cache reaches this size, old values will be evicted when new values are pushed in」）、`ttl: Duration`（「Once values have lived in the cache beyond this `Duration`, they can be evicted using the `remove_expired` method」）、`key_column_ids: Arc<IndexSet<ColumnId>>`（「Uses an `IndexSet` for both fast iteration and fast lookup and more importantly, this map preserves the order of the elements, thereby maintaining the order of the keys in the cache」）、`value_columns: ValueColumnType`、`schema: ArrowSchemaRef`、`state: LastCacheState`。

结构本身是一棵**按 key 列分层嵌套的树**。`LastCacheKey` 只两个字段：`column_id: ColumnId` 与 `value_map: HashMap<KeyValue, LastCacheState>`，注释写「All values should point at either another key or a `LastCacheStore`」。也就是说第一个 key 列的值决定进入哪个分支，第二个 key 列的值决定下一层，最后一层落在一个 `LastCacheStore` 上。`LastCacheStore` 里是 `cache: HashMap<ColumnId, CacheColumn>`、`instants: VecDeque<Time>`、`last_time: Time`、`count`、`ttl`——**每个值列一个环形缓冲，共用一条时间戳队列**。

`LastCacheStore` 的 `len()` 有个细节：`self.instants.iter().filter(|i| i.elapsed() < self.ttl).count()`，**长度是「未过期元素数」而不是队列长度**。于是 TTL 不需要「到点就删」，只需要在读取时过滤，删除可以延后到 `remove_expired` 批量做。

**distinct cache（去重值缓存）。** `DistinctCache` 的字段：`max_cardinality`（「The maximum number of unique value combinations in the cache」）、`max_age`、`schema`、`state: DistinctCacheState`、`column_ids`、`data: Node`。构造时对每个列做类型校验：`InfluxColumnType::Tag | InfluxColumnType::Field(InfluxFieldType::String)` 映射成 `DataType::Utf8View`，其他类型返回 `CacheError::NonTagOrStringColumn`——**只缓存字符串型列**，因为去重集合对数值列意义不大且基数不可控。

**parquet cache（对象缓存）。** 它的接口是 `ParquetCacheOracle`，只有三个方法：`register(&self, cache_request: CacheRequest)`、`prune_notifier(&self) -> watch::Receiver<usize>`、`in_cache(&self, path: &Path) -> bool`。`CacheRequest` 有三档：`Immediate`（已经拿到字节，直接进缓存）、`Eventual`（需要从对象存储拉，`MemCacheOracle` 会派后台任务并在完成后通知）、`Evict`（主动驱逐）。`MemCacheOracle` 的注释说明了它的两种路径：「This implementation keeps a local reference to `MemCachedObjectStore` to immediately cache any requests. This also spins up the background job to cache any requests that require looking up parquet files from object store.」还有一个 `CACHE_REQUEST_BUFFER_SIZE: usize = 1_000_000` 与 `TODO(trevor): make this configurable with reasonable default`——**通道容量是拍下来的一个数，作者自己标了 TODO**。

**两个 UDTF 出口。** `LAST_CACHE_UDTF_NAME = "last_cache"`、`DISTINCT_CACHE_UDTF_NAME = "distinct_cache"`。`DistinctCacheFunction` 实现 `TableFunctionImpl`，`call` 的第一个参数必须是表名的字符串字面量（`plan_err!("first argument must be the table name as a string")`），第二个可选参数是缓存名；不给缓存名时有一条「只有一个就当它是它」的便利逻辑：`if table_def.distinct_caches.len() == 1 { ... } else { None }`——**歧义时拒绝而不是猜**（返回 `plan_err!("could not find distinct value cache for the given arguments")`）。

## 怎么实现的

**写入路径的同步维护。** `LastCacheProvider::write_wal_contents_to_cache(&wal_contents)` 是唯一入口，它的 doc comment 写清了过滤条件：「Only if rows are newer than the latest entry in the cache will they be entered.」实现是三层循环：遍历 `wal_contents.ops`，只处理 `WalOp::Write(batch)`（`WalOp::Noop(_) => ()`），对该库查 `catalog.db_schema_by_id(...).if_not_deleted()`，对该表查 `table_definition_by_id(...).if_not_deleted()`，然后对每个缓存、每个 `chunk.chunk_time_to_chunk` 里的每行调 `last_cache.push(row, Arc::clone(&table_def))`。**软删的库与表在这里被跳过**，和落盘路径的处理一致。

`LastCache::push` 的逻辑值得逐步看：先按 `key_column_ids` 顺序从 `row.fields` 里找值，**任一 key 列缺失就整行忽略**（注释「ignore the row if it does not contain all key columns」）；然后沿树下降，每层用 `cache_key.value_map.entry(value).or_insert_with(...)` 建子节点，最后一层建 `LastCacheStore`；中途用 `assert_eq!(&cache_key.column_id, col_id, "key columns must match cache key order")` 断言顺序，并在 doc comment 里声明「This will panic if the internal cache state's keys are out-of-order with respect to the order of the `key_columns`」。**顺序错误是 panic 而不是错误返回**，因为这是编程错误而非运行时状况。

`ValueColumnType` 决定值列集合何时扩展：`AcceptNew { seen }` 时 `should_update_schema_from_row` 检查「行里有 `seen` 中不存在的字段」，有则调 `update_last_cache_schema_for_new_fields` 重建 arrow schema 并更新 `seen`；`Explicit { .. }` 时永远返回 `false`。**所以「全非 key 列」模式的缓存会自动跟上表的新增列，而显式指定值列的缓存不会。**

**驱逐与过期。** `LastCacheProvider::evict_expired_cache_entries` 是纯遍历：`cache_map.iter_mut()` → 每个库 → 每个表 → 每个 `lc.remove_expired()`。`LastCacheState::remove_expired` 递归：`Key` 分支转发给 `k.remove_expired()`，`Store` 分支给 `s.remove_expired()`，`Init` 返回 `false`。返回 `bool` 是因为「这个节点清空后可以被父节点摘掉」，避免长期保留空分支。

**catalog 驱动的重建。** `create_cache_from_definition(db_id, table_id, cache_id)` 是「从目录定义重建缓存」的入口，它做三次查找，每次都失败即 `error!` 并 `return`：库不存在、表不存在、缓存定义不存在。**重建是尽力而为的**，缺一层就跳过这一层，不抛错——这样即使目录与缓存状态短暂不一致，进程也不会挂。查到后把 `LastCacheValueColumnsDef::AllNonKeyColumns` 映射成 `LastCacheValueColumnsArg::AcceptNew`，`Explicit { columns }` 映射成 `LastCacheValueColumnsArg::Explicit(...)`，完成「持久化定义 → 内存缓存」的还原。

**对象缓存的接线。** `create_cached_obj_store_and_oracle` 把 `MemCachedObjectStore` 与 `MemCacheOracle` 一起造出来，前者是 `ObjectStore` 的实现（读时命中就直接返回），后者是写侧的注册口。落盘路径在 `persist_parquet_file` 里顺手把 `ParquetFileDataToCache` 交出去，于是**刚写的文件不需要读回来就已经在缓存里**——这是「写时填充」而不是「读时填充」。

## 关键取舍

**源码事实：** `LastCache` 的 `IndexSet` 注释「preserves the order of the elements, thereby maintaining the order of the keys in the cache」；`LastCacheKey` 的「All values should point at either another key or a `LastCacheStore`」；`LastCacheStore::len` 用 `filter(|i| i.elapsed() < self.ttl).count()`；`LastCache::push` 的「ignore the row if it does not contain all key columns」与 `assert_eq!` 的顺序断言 + doc comment 里声明会 panic；`ValueColumnType::AcceptNew` 与 `should_update_schema_from_row`；`write_wal_contents_to_cache` 的「Only if rows are newer than the latest entry in the cache will they be entered.」与两处 `if_not_deleted()`；`DistinctCache` 构造的 `CacheError::NonTagOrStringColumn`；`DistinctCacheFunction::call` 的 `plan_err!` 与「只有一个缓存就用它」的便利；`ParquetCacheOracle` 的三个方法与 `CacheRequest` 三档；`MemCacheOracle` 的「immediately cache」与「background job」双路径；`CACHE_REQUEST_BUFFER_SIZE: usize = 1_000_000` 与 `TODO(trevor)`；`create_cache_from_definition` 的三次 `error!` + `return`。

**架构推论：**

- **缓存与 WAL 是同一份数据的两个视图**：`write_wal_contents_to_cache` 消费的 `Arc<WalContents>` 就是 WAL 通知者拿到的那个对象，所以「WAL 落盘成功」天然成为「缓存已更新」的前置条件——不需要单独的一致性协议。
- **树形结构而不是扁平 map**：把 key 列拆成层级，`Predicate::In` / `NotIn` 可以在每层裁剪搜索空间（`LastCacheKey::evaluate_predicate` 正是这么用的），代价是插入要沿路径走。
- **TTL 靠读时过滤而不是定时扫描**：`len()` 每次现算，`remove_expired` 只是回收内存。这让「过期」这个语义不依赖后台任务的调度精度。
- **写时填充对象缓存**，让「刚写的文件立刻被查」不必走往返；`put_adaptive` 返回的 `ObjectMeta` 与字节一起交给 `ParquetFileDataToCache`，省掉一次 GET。

**而有一处主核明显更强：** 主核 `engine/db/` 的缓冲区（buffer pool）是**页级、可达性驱动、带 pin 计数**的：一个页在被用到时被 pin 住，用完释放，替换算法按访问历史决定淘汰谁；`db_ckpt.c` 与 `pager.c` 保证「脏页一定在检查点前落盘」。InfluxDB 3 的三类缓存都是**语义级、手动声明、TTL/容量驱动**的：last cache 只缓存最近 N 个值，distinct cache 只缓存字符串去重，parquet cache 只缓存整文件。前者是通用的存储加速器，后者是三个具体的查询加速器。主核的机制能回答「为什么这个页还在内存里」，InfluxDB 3 的机制只能回答「这个缓存是否还新鲜」——这是「通用缓冲」与「领域缓存」的分野，前者适配任意查询，后者只服务时序场景里最高频的两三个模式。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `influxdb3_cache/src/last_cache/cache.rs` | `LastCache` | 容量、TTL、key 列、值列类型、arrow schema 与树根 |
| `influxdb3_cache/src/last_cache/cache.rs` | `LastCacheKey` | 一层 key 值到子节点的映射 |
| `influxdb3_cache/src/last_cache/cache.rs` | `LastCacheStore` | 叶子：值列环形缓冲 + 时间戳队列 + TTL |
| `influxdb3_cache/src/last_cache/cache.rs` | `ValueColumnType` | AcceptNew 与 Explicit 两种值列模式 |
| `influxdb3_cache/src/last_cache/cache.rs` | `CreateLastCacheArgs` | 建缓存的五个入参 |
| `influxdb3_cache/src/last_cache/provider.rs` | `LastCacheProvider` | 库 → 表 → 缓存三级 map 的持有者 |
| `influxdb3_cache/src/last_cache/provider.rs` | `write_wal_contents_to_cache` | 按 WAL 内容同步推送行，跳过软删库表 |
| `influxdb3_cache/src/last_cache/provider.rs` | `evict_expired_cache_entries` | 递归清理过期条目 |
| `influxdb3_cache/src/last_cache/provider.rs` | `create_cache_from_definition` | 从目录定义重建缓存，缺层即跳过 |
| `influxdb3_cache/src/last_cache/table_function.rs` | `LAST_CACHE_UDTF_NAME` | 常量 `last_cache` |
| `influxdb3_cache/src/last_cache/table_function.rs` | `LastCacheFunction` | 把缓存变成可 FROM 的表 |
| `influxdb3_cache/src/distinct_cache/table_function.rs` | `DISTINCT_CACHE_UDTF_NAME` | 常量 `distinct_cache` |
| `influxdb3_cache/src/distinct_cache/table_function.rs` | `DistinctCacheFunction` | 去重缓存的表函数实现 |
| `influxdb3_cache/src/parquet_cache/mod.rs` | `ParquetCacheOracle` | 注册、驱逐通知、命中查询三个方法 |
| `influxdb3_cache/src/parquet_cache/mod.rs` | `MemCacheOracle` | Immediate + Eventual 双路径的实现 |
| `influxdb3_cache/src/parquet_cache/mod.rs` | `create_cached_obj_store_and_oracle` | 缓存对象存储与 oracle 的一体构造 |

## 参考

- [InfluxDB 3 Core 源码仓库](https://github.com/influxdata/influxdb)
- [InfluxDB 3 Core 的 last cache 文档](https://docs.influxdata.com/influxdb3/core/admin/caches/)
- [InfluxDB 3 Core 的 distinct cache 文档](https://docs.influxdata.com/influxdb3/core/reference/internals/)
- [indexmap 的 IndexSet 文档](https://docs.rs/indexmap/latest/indexmap/set/struct.IndexSet.html)
- [DataFusion 的 TableFunctionImpl 文档](https://docs.rs/datafusion/latest/datafusion/logical_expr/trait.TableFunctionImpl.html)

## 与主核 / AI 的关系

主核 `engine/db/` 的缓存是**通用页缓存**，InfluxDB 3 的缓存是**三个领域加速器**。两者的差别不在实现质量，而在「缓存什么」这个问题的提法。

**其一，缓存的单位。** 主核按页缓存（`pager_frame.c` 的帧表），一页可以是索引页、heap 页、溢出页，缓存策略对内容无感知；InfluxDB 3 按语义缓存，`LastCacheStore` 只知道「这是一组值列 + 时间戳队列」，`MemCachedObjectStore` 只知道「这是一个文件」。前者通用但需要替换算法，后者专用但省掉替换算法。

**其二，一致性由谁保证。** 主核的页缓存靠 latch 与脏页标记，任何写都要先拿 latch；InfluxDB 3 的 last cache 靠「按 WAL 顺序 push」——因为只有单写者、且 `write_wal_contents_to_cache` 与 WAL 落盘共用同一个 `Arc<WalContents>`，所以「先落盘再更新缓存」这个顺序天然成立。**用顺序换锁**是这个设计最省的地方。

**其三，淘汰的依据。** 主核按访问频率与 LRU 淘汰；`LastCacheStore` 按 TTL 与容量淘汰；`MemCachedObjectStore` 按 `CacheRequest::Evict` 显式淘汰。后两者都需要「有人告诉它该淘汰谁」，前者自己判断。

**其四，能否被查询语言直接访问。** InfluxDB 3 的 `last_cache(...)` 与 `distinct_cache(...)` 是 SQL 里的一等公民；主核的页缓存完全不可见。这个差别让 InfluxDB 3 的用户可以主动把高频查询路由到缓存，也让「缓存是否命中」变成可写的 SQL 而不是需要读监控指标的事。

对 agent 工程的启示：**一，缓存可以按查询模式定制**，比通用缓冲更容易做对，代价是每加一种模式要多写一份维护逻辑。**二，用顺序代替锁**，让「缓存更新」成为「事件处理的下一步」而不是并发协作，是单写者架构最大的红利。**三，TTL 用读时过滤实现**，`len()` 现算 + `remove_expired` 批量回收，避免定时任务的精度问题。**四，重建要允许缺层**，`create_cache_from_definition` 的三次 `error!` + `return` 让目录与缓存短暂不一致时进程仍然可用。**五，写时填充优于读时填充**，刚落盘的文件顺手进缓存，省掉一次往返也省掉一次「缓存未命中」的判定。
