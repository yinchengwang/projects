---
project: milvus
feature: schema
title: Schema 与存储列解析
page_type: feature
schema_version: 1
refs:
  - path: ./pkg/util/typeutil/schema.go
    symbols: [SchemaHelper, StorageColumnResolver, storageColumnResolverConfig, StorageColumnResolverOption, GetPrimaryKeyField, GetPartitionKeyField, GetClusteringKeyField, EstimateSizePerRecord]
---
## 一句话职责

`schema.go` 把 `CollectionSchema` 变成可快速查询的 `SchemaHelper`（主键、分区键、聚类键、动态字段的 O(1) 定位），并用 `StorageColumnResolver` 决定字段在外部源与段 manifest 中对应的物理列名。

## 机制是什么

Milvus 的 schema 不只是一组字段：它还携带主键、分区键、聚类键、动态字段、时区属性、外部存储 spec 与函数输出标记。`SchemaHelper` 在构造时把这些“特殊字段”的一次性扫描结果缓存进偏移量字段：`nameOffset map[string]int`、`idOffset map[int64]int`、`primaryKeyOffset`、`partitionKeyOffset`、`clusteringKeyOffset`、`dynamicFieldOffset`，并保留 `allFields []*schemapb.FieldSchema`（注释写“include sub-fields in StructArrayField”）。

`CreateSchemaHelper` 的构造是严格校验：nil schema 报 `schema is nil`；重复字段名报 `duplicated fieldName: %s`，重复 ID 报 `duplicated fieldID: %d`；主键、分区键、聚类键、动态字段各自只能出现一次，否则报 `primary key is not unique` 等。时区从 `schema.GetProperties()` 的 `common.TimezoneKey` 读取，未找到时用 `common.DefaultTimezone`。这意味着后续查询不需要再遍历 schema，也不允许“多个主键”这种歧义结构存在。

`GetPrimaryKeyField`、`GetPartitionKeyField`、`GetClusteringKeyField` 都只是检查 offset 是否为 -1：若是返回 `failed to get primary key field: no primary in schema`、`no partition key in schema`、`not clustering key in schema`，否则返回 `allFields[offset]`。这种“构造时校验、查询时 O(1)”的模式贯穿整个 helper。

`StorageColumnResolver` 解决另一个问题：字段到物理列的映射。注释写明“Source columns are columns read from the user's external source; manifest-stored columns are columns read from Milvus segment manifests after refresh or function execution”。它把两类物理视图分开：外部源列名与 manifest 存储列名。

## 怎么实现的

`EstimateSizePerRecord(schema)` 委托给 `estimateSizeBy(schema, customPolicy)`；另有 `EstimateMaxSizePerRecord`/`EstimateAvgSizePerRecord` 使用不同策略。`estimateSizeBy` 逐字段按 DataType 累加：Bool/Int8 加 1，Int16 加 2，Int32/Float 加 4，Int64/Double/Timestamptz 加 8；VarChar/Text/Array/JSON/Geometry 调 `getVarFieldLength(fs, policy)`；BinaryVector 用 dim/8，FloatVector 用 dim*4，Float16/BFloat16 用 dim*2；SparseFloatVector 用注释里的“150 non-zeros”估算；ArrayOfVector 用 `assumedArrayLen := 10` 乘元素向量大小。这个估算直接决定段容量与资源预算。

`StorageColumnResolverOption` 是函数选项，`WithStorageColumnExternalSpec` 允许调用方传入源 manifest 上下文里的 external spec；注释强调“It is only an override hint; if it does not resolve to milvus-table, the resolver still falls back to schema.ExternalSpec”。`NewStorageColumnResolver` 依次检查 option spec 与 schema 的 `ExternalSource`/`ExternalSpec`，`isMilvusTableStorageSpec` 用 `specutil.ParseExternalSpec` 并比较 `spec.Format == specutil.FormatMilvusTable`；解析失败视为不是 milvus-table。

`SourceDataColumnName` 有三道排除：函数输出字段（`IsFunctionOutputField`）永远是目标本地生成列，不是源数据；外部系统/虚拟字段返回 false；milvus-table 用 `fieldID` 的字符串作列名。否则若 `ExternalField` 非空，优先用 struct 父列名（通过 `externalStructParent`）再退回 `extField`。`SourceDataColumnNames` 去重收集列名，并在 milvus-table 且有用户主键时追加时间戳列 `strconv.FormatInt(common.TimeStampField, 10)`，注释说明这是为了让 segcore 保留删后重插顺序。

`ManifestStoredColumnName` 在 milvus-table 下对虚拟主键返回 false，其余用 fieldID；非 milvus-table 若有 ExternalField 走外部列名，否则也退到 fieldID。`IsSourceDataField` 只是对 `SourceDataColumnName` 的布尔封装。这三组方法让同一个逻辑字段在“外部源刷新”和“段 manifest 读取”两种上下文有确定列名，避免写出读不到的列。

## 关键取舍

**源码事实：** `pkg/util/typeutil/schema.go`（5187 行）中 `SchemaHelper` 有 `primaryKeyOffset/partitionKeyOffset/clusteringKeyOffset/dynamicFieldOffset` 四个 int 字段，初值 -1；`CreateSchemaHelper` 用 `merr.WrapErrParameterInvalidMsg` 拒绝重复 name/id 与重复主键/分区键/聚类键；`EstimateSizePerRecord` 的 ArrayOfVector 分支写 `assumedArrayLen := 10`；`StorageColumnResolver` 注释写“Source columns are columns read from the user's external source; manifest-stored columns are columns read from Milvus segment manifests”；`WithStorageColumnExternalSpec` 注释写“only an override hint”。

**架构推论：**

- 构造期一次性校验并缓存偏移，让查询路径零遍历、零歧义，代价是 schema 变更后必须重建 helper。
- 大小估算用固定假设（如数组长度 10）而非真实数据，能给出预算但对偏斜数据会失准。
- 源列与 manifest 列分离，让外部表刷新与内部段读取互不污染，代价是调用方必须选对上下文方法。
- 函数输出字段被明确排除在源列之外，防止把目标本地生成列误读成外部数据。

而有一处主核明显更强：`engine/db/` 的 catalog 用 `pg_attribute`/typmod 给出精确的列类型与长度约束，并可被 `EXPLAIN` 引用；这里的大小估算依赖启发式常量，无法像 `pg_stats` 那样按数据分布校准。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pkg/util/typeutil/schema.go` | `SchemaHelper` | 缓存字段偏移与特殊键位置 |
| `pkg/util/typeutil/schema.go` | `GetPrimaryKeyField` / `GetPartitionKeyField` / `GetClusteringKeyField` | O(1) 取特殊字段 |
| `pkg/util/typeutil/schema.go` | `EstimateSizePerRecord` | 按 schema 估算单行大小 |
| `pkg/util/typeutil/schema.go` | `StorageColumnResolver` | 源列/manifest 列映射 |
| `pkg/util/typeutil/schema.go` | `storageColumnResolverConfig` / `StorageColumnResolverOption` | 配置 external spec 覆盖 |

## 参考

- [Milvus schema 工具源码](https://github.com/milvus-io/milvus/blob/master/pkg/util/typeutil/schema.go)
- [Milvus schema 文档](https://milvus.io/docs/schema.md)
- [PostgreSQL pg_attribute 文档](https://www.postgresql.org/docs/current/catalog-pg-attribute.html)

## 与主核 / AI 的关系

`SchemaHelper` 对应 `engine/db/` 的 catalog 与 `TupleDesc`：主键、分区键、聚类键的偏移类似系统列位置，`duplicated fieldName/fieldID` 校验类似建表时的重复列拒绝。`EstimateSizePerRecord` 类似规划器用 typmod 估算行宽，但主核还能从 `pg_stats` 取真实分布。

`StorageColumnResolver` 对应主核的“逻辑列名 → 物理列/TOAST 关系”：源列是外部表列，manifest 列是段内物理列；虚拟主键与函数输出列就像生成列，不占有源存储。时间戳列被加入源列以保序，类似主核把 xmin 作为隐式系统列保留。

给 agent 的启示：

1. schema 解析一次做严格校验，后续查询用缓存偏移，别每次重扫。
2. 区分“逻辑字段”与“两种物理列视图”，避免把生成列当源数据。
3. 大小估算要显式标注假设值，便于后续用真实统计替换。
4. 主键/分区键/聚类键缺失时给出精确错误，不让调用方猜。
5. 为稳定标识给出单一映射函数，避免各模块自行拼列名。
