---
project: greptimedb
feature: metric-engine
title: Metric Engine 逻辑表折叠
page_type: feature
schema_version: 1
refs:
  - path: src/metric-engine/src/engine.rs
    symbols: [MetricEngine, METRIC_ENGINE_NAME]
  - path: src/metric-engine/src/metadata_region.rs
    symbols: [MetadataRegion, decode_batch_stream]
  - path: src/metric-engine/src/data_region.rs
    symbols: [DataRegion]
---
## 一句话职责

Metric engine 解决的是时序场景里一个非常具体的问题：**指标表往往极多而且极窄**（一张表只有 `ts` + 几个 tag + 一两个 field），如果每张表都占一套独立的 region 与 SST，元数据与文件数会爆炸。它的解法是引入「逻辑 region / 物理 region」两层：逻辑 region 只是 meta 分配的一个 `RegionId`，**没有自己的存储**；真正的存储是一个「物理 region 组」，组里恰好两个物理 region —— 一个存数据（`DataRegion`），一个存「哪些逻辑表、哪些列存在」的元数据（`MetadataRegion`）。多张逻辑表的数据被塞进同一份物理数据文件里，用两个内部列（`__table_id`、`__tsid`）区分。

## 机制是什么

**`MetricEngine` 的类文档是本项目里最完整的一段设计说明。** 它用 mermaid `erDiagram` 画出关系：`LogicalRegion ||--o{ PhysicalRegionGroup`、`PhysicalRegionGroup ||--|| DataRegion`、`PhysicalRegionGroup ||--|| MetadataRegion`。核心判断有三条：

1. **两个 region group 编号**：`METRIC_DATA_REGION_GROUP = 0` 与 `METRIC_METADATA_REGION_GROUP = 1`；因为 `RegionId` 的定义允许转换，代码里通常只提一个「物理 region id」，需要时再转成另一个（`utils::to_metadata_region_id` / `utils::to_data_region_id`）。
2. **逻辑 region 是虚拟的**：「它没有专属存储与 region group，只有一个由 meta 服务器分配的 region id，其它一切都与同一物理 region group 关联的其它逻辑 region 共享」。
3. **两份操作的权限不同**。文档给了一张表：

| 操作 | 逻辑 region | 物理 region |
| --- | --- | --- |
| Create | 支持 | 支持 |
| Drop | 支持 | 有条件 |
| Write | 支持 | **不支持** |
| Read | 支持 | 支持 |
| Close | 支持 | 支持 |
| Open | 支持 | 支持 |
| Alter | 支持 | 有条件 |

两条星号注释：物理 region 只有在**全部**关联逻辑 region 都被删除后才能删；物理 region 只支持改 region 选项。

**两个内部列是折叠的物理基础。** 文档说明物理数据区含两个「对 metric engine 而言」的内部列，列名常量是 `DATA_SCHEMA_TSID_COLUMN_NAME`（`"__tsid"`）与 `DATA_SCHEMA_TABLE_ID_COLUMN_NAME`（`"__table_id"`），列 id 注册在 `ReservedColumnId`。语义是：**`tsid` 由全部 tag 哈希生成，`table_id` 从逻辑 region id 取来，用来区分不同逻辑表的数据**。mito 引擎还会再加它自己的内部列，所以物理 region 的列数比逻辑表多出两层。

**`MetadataRegion` 用 K-V 表存「存在性」。** 它把 `MitoEngine` 当底层（字段 `mito: MitoEngine`），schema 定为三列：`METADATA_SCHEMA_TIMESTAMP_COLUMN_NAME = "ts"`、`KEY_COLUMN_NAME = "k"`、`VALUE_COLUMN_NAME = "v"`（列下标 0/1/2）。文档注释说明了 key 的两族命名：`__region_<LOGICAL_REGION_ID>` 标记表存在（无 value）、`__column_<LOGICAL_REGION_ID>_<COLUMN_NAME>` 标记列存在（value 是列的语义类型，为避免 key 冲突**用 base64 标准无填充编码**）。两个前缀常量是 `REGION_PREFIX = "__region_"` 与 `COLUMN_PREFIX = "__column_"`。

它还有三处缓存与锁设计：`cache: Cache<RegionId, RegionMetadataCacheEntry>`（一个 region 的全部 k-v）、`cache_access_locks: CacheAccessLockRegistry`（**弱引用**索引，「只持有弱引用；强引用活在 `CacheAccessLockLease` 里，某 region 的最后一个 lease 被 drop 时移除条目，所以这张表在成功、出错、取消三种情况下都自清理」）、`logical_region_lock: RwLock<HashMap<RegionId, Arc<RwLock<()>>>>`（「需要串行化的操作使用的逻辑锁，例如更新与读取 region 列」）。

**`DataRegion` 是「跨物理表的数据操作门面」。** 它只有一个字段 `mito: MitoEngine`，文档与 `MetadataRegion` 几乎对称：`This is a generic handler like MetricEngine. It will handle all the data related operations across physical tables. Thus every operation should be associated to a RegionId, which is the physical table id + region sequence.` —— 即**每个操作都按物理 region id 定位，handler 自己完成 region group 的换算**。

**`PutGroupResult` 是批量写的分组回执**：`request_indices: Vec<usize>`（「输入批里的位置，同一 region 会有多条独立条目」）与 `result: Result<AffectedRows>`（「成功时是聚合行数；不暗示任何其它物理组的结果」）。注释还说明：**「在物理 region 分组之前就被拒绝的请求会产生单元素失败」**。

## 怎么实现的

**改名（alter）要走「列 id 复用 + 加锁」两条纪律。** `DataRegion::add_columns` 的注释列出四条：它会把给定列的 nullability 改成可空（因为 `SemanticType::Tag` 在逻辑 region 之间共享，必须是 nullable）；调用方不需要设置或校验列 id（本方法用底层 schema 调整并**复用物理 region 已有的列持久 id**）；它会把 nullable 标记置 true，且**这些改动是就地应用到 `columns` 上**；**「调用方必须持有物理 region 的加列锁，否则两个并发请求可能读到同一份元数据并把同一个列 id 分配给不同的列」**，并点名应使用 `MetricEngineInner::add_physical_columns`。这是一处极其明确的「锁责任在调用方」的接口契约。

**元数据读取把 stream 拆成 item 流。** `decode_batch_stream<T>(record_batch_stream, decode: fn(RecordBatch) -> Vec<T>) -> BoxStream<'static, Result<T>>` 用 `try_stream!` 逐 batch `try_next()`，对每个 batch 调 `decode` 再逐个 `yield`。配套的 `decode_record_batch_to_key_and_value` 把第 0 列当 key、第 1 列当 value，并用 `filter_map` 处理三种情况：都有值 → `(k, v)`；有 key 无 value → `(k, "")`（**空字符串代表「存在但无值」**，对应 `__region_` 标记）；无 key → 丢弃。

**列元数据用 JSON 存进 K-V。** `serialize_column_metadata` 是 `serde_json::to_string`，`deserialize_column_metadata` 失败时带 `raw` 上下文返回 `DeserializeColumnMetadataSnafu`——**把原始字符串留在错误里**，便于定位是哪条记录坏了。

**物理 DDL 的耗时单独打点。** `data_region.rs` 引入 `FORBIDDEN_OPERATION_COUNT`、`MITO_DDL_DURATION`、`PHYSICAL_COLUMN_COUNT` 三个指标，说明「对物理 region 的禁止操作」是要被计数的——有人尝试就该被看见。

**压缩可以按「物理 region 的一半」暂停。** `MetricEngine::pause_metadata_compaction(physical_region)` 直接转调 `mito.pause_compaction(utils::to_metadata_region_id(physical_region))` 并返回 `CompactionGuard`——**用 RAII 守卫恢复压缩**，避免忘记恢复。

## 关键取舍

**源码事实：** `MetricEngine` 的类文档用 mermaid 画了「逻辑 region → 物理 region 组 → DataRegion + MetadataRegion」的关系，并给了「物理 region 不支持 Write」的操作表；`METRIC_DATA_REGION_GROUP = 0` 与 `METRIC_METADATA_REGION_GROUP = 1` 让两个物理 region id 可互相转换；`__tsid` 由全部 tag 哈希、`__table_id` 从逻辑 region id 取；`MetadataRegion` 的 key 前缀是 `__region_` 与 `__column_`，列名用 base64 标准无填充编码避免冲突；`cache_access_locks` 只持弱引用、由 `CacheAccessLockLease` 持强引用并在最后一个 lease drop 时自清理；`DataRegion::add_columns` 的注释明确「调用方必须持有物理 region 的加列锁」。

**架构推论：**
- **「窄表折叠」是时序场景下唯一能压住元数据膨胀的办法。** 十亿张指标表若各占一套 region 与 SST，文件数与 manifest 体积都会失控。折叠之后**文件数由物理 region 数决定，而不由逻辑表数决定**——这是这条机制的全部价值。
- **代价是把「表的 schema」搬进了数据里。** 逻辑表的列信息不存在 catalog 里，而存在 `MetadataRegion` 的 K-V 行里（`__column_<id>_<name>` → 语义类型的 JSON）。所以**读一张逻辑表的 schema 等于查一次表**，而不是查一次内存 catalog。这也解释了为什么 `MetadataRegion` 必须带缓存和「缓存访问锁」。
- **两个内部列让「逻辑表」变成「普通过滤条件」。** 因为 `__table_id` 是普通列，查询某张逻辑表就是在物理数据上加一个 `WHERE __table_id = x`。**这是把多租户/多表隔离降级成谓词的技术**，代价是每个物理文件里都混着全部逻辑表的数据，绝大多数字节在查询时被跳过。
- **锁责任外移到调用方，是性能与安全的显式交换。** `add_columns` 不自己加锁，因为加锁范围要覆盖「读元数据 + 分配列 id + 写回」三个步骤，只有调用方知道边界在哪。但这让「忘记加锁」变成编译期查不出、运行期偶发的 bug——代码只能靠注释与 `MetricEngineInner::add_physical_columns` 这个唯一入口来约束。
- **弱引用注册表 + lease 是「缓存清理不依赖 region 生命周期」的解。** 注释说得很直白：`cache_access_locks` 在成功、错误、取消三种路径下都自清理。用泄漏换简单在这里是划算的：注册表永远不会因为某条错误分支忘记删除而无限增长。
- **物理 DDL 的「禁止操作」要计数。** `FORBIDDEN_OPERATION_COUNT` 表明有人会尝试直接写物理 region，这种尝试本身是可观测信号。

**而有一处主核明显更强：** 主核 `engine/db/` 的 schema 是**catalog 里的一等对象**：`catalog/catalog.c` 里的表定义有独立的页、独立的事务可见性，改一次 schema 与改一次数据走同一套 WAL 与 xid。Metric engine 把 schema 拆成「K-V 行 + JSON 值」存进数据表，于是出现三类主核没有的失败模式：**（1）列定义与物理列不一致**（`add_columns` 要「复用物理 region 已有的列持久 id」，说明两侧可能不同步）；**（2）schema 演化要跨两个 region group 协调**（`MetadataRegion` 写 K-V、`DataRegion` 加列，两者不在同一事务里）；**（3）读 schema 需要缓存 + 逻辑锁**（主核读 schema 只是一个内存指针）。另一处差距是删除语义：物理 region 只有在全部逻辑 region 都删掉之后才能删（文档表格的星号注释），这个「引用计数」在主核里不存在——主核删表就删数据。

## 源码落点

- `src/metric-engine/src/engine.rs` —— `MetricEngine` 的 mermaid 类文档与操作表、内部列说明、`impl RegionEngine for MetricEngine` 的 `name()` 返回 `METRIC_ENGINE_NAME`、`PutGroupResult`、`pause_metadata_compaction` 与 `CompactionGuard`、`MetricEngineInner::add_physical_columns`、`is_physical_region` 与 `has_skip_wal_writes`。
- `src/metric-engine/src/metadata_region.rs` —— `MetadataRegion` 四个字段与 `REGION_PREFIX` / `COLUMN_PREFIX`、`RegionMetadataCacheEntry`、`CacheAccessLockRegistry` 与 `CacheAccessLockLease` 的弱引用设计、`decode_batch_stream` 与 `decode_record_batch_to_key_and_value`、`serialize_column_metadata` / `deserialize_column_metadata`。
- `src/metric-engine/src/data_region.rs` —— `DataRegion` 的 handler 注释与 `add_columns` 的四条纪律、`validate_shared_column`、三个指标名。
- `src/store-api/src/metric_engine_consts.rs` —— `METRIC_DATA_REGION_GROUP` / `METRIC_METADATA_REGION_GROUP`、三列 schema 常量、`DATA_SCHEMA_TSID_COLUMN_NAME` / `DATA_SCHEMA_TABLE_ID_COLUMN_NAME`、`METRIC_ENGINE_NAME = "metric"`、`METADATA_REGION_SUBDIR` / `DATA_REGION_SUBDIR`。
- `src/metric-engine/src/row_modifier.rs` / `batch_modifier.rs` —— 写路径上补齐 `__tsid` 与 `__table_id`、读路径上按逻辑表裁剪。

## 参考

- [GreptimeDB 官方文档：Metric Engine](https://docs.greptime.com/user-guide/concepts/storage-engine)
- [GreptimeDB 官方文档：PromQL 与指标场景](https://docs.greptime.com/user-guide/query-data/promql)
- [Prometheus 数据模型](https://prometheus.io/docs/concepts/data_model/)
- [GreptimeDB 源码仓库](https://github.com/GreptimeTeam/greptimedb)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 `catalog/catalog.c` 与表 schema 管理，这一页给出五条 agent 启示：

1. **把 schema 放进数据里，必须同时给出缓存与逻辑锁。** `MetadataRegion` 的 `cache` + `cache_access_locks` + `logical_region_lock` 三件套缺一不可。主核若要支持「schema 存表里」这类动态模型，同样需要这三件。
2. **锁责任外移必须配唯一入口。** `add_columns` 的注释点名「应使用 `MetricEngineInner::add_physical_columns`」。主核若把锁放到调用方，就必须同时提供一个「唯一的公开入口函数」并在头文件写明「不要绕过它」。
3. **弱引用注册表比「记得删除」更可靠。** `CacheAccessLockLease` 的 drop 自清理覆盖成功/失败/取消三条路径。主核的注册表若靠显式注销，异常路径一定会漏。
4. **内部列是「把隔离降级成谓词」的通用手法。** `__table_id` 让多张逻辑表共存于一个物理文件。主核若要支持多模态共用存储，同样可以引入一个 `__modality_id` 内部列，而不是每个模态一套页。
5. **物理层要拒绝并计数非法操作。** 操作表里「物理 region 不支持 Write」是一条硬边界，`FORBIDDEN_OPERATION_COUNT` 让越过边界的行为可观测。主核的公开 API 若存在「不该被调用的内部入口」，也应计数而不是静默。
