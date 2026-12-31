---
project: milvus
feature: schema
title: Schema 与存储列解析
page_type: feature
schema_version: 2
refs:
  - path: ./pkg/util/typeutil/schema.go
    symbols: [SchemaHelper, StorageColumnResolver, storageColumnResolverConfig, StorageColumnResolverOption, GetPrimaryKeyField, GetPartitionKeyField, GetClusteringKeyField, EstimateSizePerRecord]
---

<figure class="wiki-viz" data-viz="milvus-e01-schema" data-kind="flow-chart" data-title="Milvus Schema 与存储列解析：SchemaHelper 的 O(1) 查找与两类物理列"></figure>

## 一句话职责

`schema.go` 把 `CollectionSchema` 变成可快速查询的 `SchemaHelper`（主键、分区键、聚类键、动态字段的 O(1) 定位），并用 `StorageColumnResolver` 决定字段在外部源与段 manifest 中对应的物理列名。

## 机制是什么

Milvus 的 schema 不只是一组字段：它还携带主键、分区键、聚类键、动态字段、时区属性、外部存储 spec 与函数输出标记。`SchemaHelper` 在构造时把这些“特殊字段”的一次性扫描结果缓存进偏移量字段：`nameOffset map[string]int`、`idOffset map[int64]int`、`primaryKeyOffset`、`partitionKeyOffset`、`clusteringKeyOffset`、`dynamicFieldOffset`，并保留 `allFields []*schemapb.FieldSchema`（注释写“include sub-fields in StructArrayField”）。

`CreateSchemaHelper` 的构造是严格校验：nil schema 报 `schema is nil`；重复字段名报 `duplicated fieldName: %s`，重复 ID 报 `duplicated fieldID: %d`；主键、分区键、聚类键、动态字段各自只能出现一次，否则报 `primary key is not unique` 等。时区从 `schema.GetProperties()` 的 `common.TimezoneKey` 读取，未找到时用 `common.DefaultTimezone`。这意味着后续查询不需要再遍历 schema，也不允许“多个主键”这种歧义结构存在。

`GetPrimaryKeyField`、`GetPartitionKeyField`、`GetClusteringKeyField` 都只是检查 offset 是否为 -1：若是返回 `failed to get primary key field: no primary in schema`、`no partition key in schema`、`not clustering key in schema`，否则返回 `allFields[offset]`。这种“构造时校验、查询时 O(1)”的模式贯穿整个 helper。

`StorageColumnResolver` 解决另一个问题：字段到物理列的映射。注释写明“Source columns are columns read from the user's external source; manifest-stored columns are columns read from Milvus segment manifests after refresh or function execution”。它把两类物理视图分开：外部源列名与 manifest 存储列名。

### 为什么用偏移数组而不是 map

偏移量是 int 下标：查主键就是 allFields[primaryKeyOffset] 一句，比每次在 map 里查名字更快，且大小固定。

### 为什么构造时就校验

主键必须有且只有一个、分区键可选但不能有两个 —— 这些不变量在构造时查一次，之后所有查询都信任 helper，不再重复遍历。

### 为什么 helper 只读

构造后不再修改：字段列表与偏移量都固定，所以并发查询不需要加锁。

## 怎么实现的

`EstimateSizePerRecord(schema)` 委托给 `estimateSizeBy(schema, customPolicy)`；另有 `EstimateMaxSizePerRecord`/`EstimateAvgSizePerRecord` 使用不同策略。`estimateSizeBy` 逐字段按 DataType 累加：Bool/Int8 加 1，Int16 加 2，Int32/Float 加 4，Int64/Double/Timestamptz 加 8；VarChar/Text/Array/JSON/Geometry 调 `getVarFieldLength(fs, policy)`；BinaryVector 用 dim/8，FloatVector 用 dim*4，Float16/BFloat16 用 dim*2；SparseFloatVector 用注释里的“150 non-zeros”估算；ArrayOfVector 用 `assumedArrayLen := 10` 乘元素向量大小。这个估算直接决定段容量与资源预算。

`StorageColumnResolverOption` 是函数选项，`WithStorageColumnExternalSpec` 允许调用方传入源 manifest 上下文里的 external spec；注释强调“It is only an override hint; if it does not resolve to milvus-table, the resolver still falls back to schema.ExternalSpec”。`NewStorageColumnResolver` 依次检查 option spec 与 schema 的 `ExternalSource`/`ExternalSpec`，`isMilvusTableStorageSpec` 用 `specutil.ParseExternalSpec` 并比较 `spec.Format == specutil.FormatMilvusTable`；解析失败视为不是 milvus-table。

`SourceDataColumnName` 有三道排除：函数输出字段（`IsFunctionOutputField`）永远是目标本地生成列，不是源数据；外部系统/虚拟字段返回 false；milvus-table 用 `fieldID` 的字符串作列名。否则若 `ExternalField` 非空，优先用 struct 父列名（通过 `externalStructParent`）再退回 `extField`。`SourceDataColumnNames` 去重收集列名，并在 milvus-table 且有用户主键时追加时间戳列 `strconv.FormatInt(common.TimeStampField, 10)`，注释说明这是为了让 segcore 保留删后重插顺序。

`ManifestStoredColumnName` 在 milvus-table 下对虚拟主键返回 false，其余用 fieldID；非 milvus-table 若有 ExternalField 走外部列名，否则也退到 fieldID。`IsSourceDataField` 只是对 `SourceDataColumnName` 的布尔封装。这三组方法让同一个逻辑字段在“外部源刷新”和“段 manifest 读取”两种上下文有确定列名，避免写出读不到的列。

### 构造函数里三件事

建 nameOffset 与 idOffset → 查重 → 找四类特殊字段与读时区 —— 之后 helper 只读不会再变。

### 为什么外部分析要有回退

option spec 来自 source manifest 上下文，可能是别的格式；解析不到 milvus-table 就回退 schema 的 ExternalSpec —— 两个来源互为后备。

### SourceDataColumnNames 去重的意义

下游按列名读源数据时只读一次 —— 去重在列名收集阶段就完成。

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

## 先讲个场景

### 场景一：Schema 不只是字段表

它还携带主键、分区键、聚类键、动态字段、时区属性、外部存储 spec 与函数输出标记 —— SchemaHelper 在构造时一次性扫描并把偏移缓存下来。

### 场景二：查主键是 O(1)

GetPrimaryKeyField 只检查 primaryKeyOffset 是不是 -1：是就返回 failed to get primary key field: no primary in schema，否则返回 allFields[offset]。

### 场景三：字段在两种物理视图里的列名

SourceDataColumnName 给外部源读的列名，ManifestStoredColumnName 给段 manifest 读的列名 —— 同一个逻辑字段两种上下文各有确定列名。

### 场景四：函数输出不是源数据

IsFunctionOutputField 的字段永远是目标本地生成列，SourceDataColumnName 直接返回 false —— 它不来自外部源。

### 场景五：估一条记录多大

EstimateSizePerRecord 逐字段按 DataType 累加 —— 估算直接决定段容量与资源预算。

### 场景六：三个估算策略

EstimateSizePerRecord、EstimateMaxSizePerRecord、EstimateAvgSizePerRecord 三个入口用不同的 policy —— 同一份 schema 三种估算。

### 场景七：把字段解析成列名

同一个逻辑字段在外部源刷新与段 manifest 读取两种上下文有确定列名 —— 避免写出读不到的列。

## 数据结构长什么样

### SchemaHelper 的字段

nameOffset（map[string]int）、idOffset（map[int64]int）、primaryKeyOffset、partitionKeyOffset、clusteringKeyOffset、dynamicFieldOffset、allFields（[]*schemapb.FieldSchema，注释 include sub-fields in StructArrayField）。

### 四个偏移量的约定

主键、分区键、聚类键、动态字段各自一个 int 偏移，初值 -1 表示不存在 —— 查不到就报 no primary in schema 之类的错。

### 时区与时戳

时区来自 schema.GetProperties() 里的 common.TimezoneKey，缺省用 common.DefaultTimezone；timestamptz 类型的字段会用到它。

### StorageColumnResolver 的两类列

外部源列（source columns：从用户 external source 读到的列）与 manifest 存储列（from Milvus segment manifests after refresh or function execution）—— 两类物理视图分开。

### StorageColumnResolver 的配置

storageColumnResolverConfig 里存着解析所需的状态；StorageColumnResolverOption 是函数选项，WithStorageColumnExternalSpec 传入外部 spec。

### 外部 spec 的覆盖规则

option spec 只是 override hint：若它不能解析成 milvus-table，就回退到 schema 的 ExternalSpec —— 注释写得明确。

### 物理列名的两种来源

milvus-table 格式用 fieldID 的字符串作列名；非 milvus-table 则看 ExternalField（struct 父列名或 extField）—— 走到外部列名或退回 fieldID。

### nameOffset 与 idOffset 两个映射

按字段名与字段 ID 双向查位置：schema 用名字查字段时走 nameOffset、用 id 查时走 idOffset —— 两个 map 在构造时一次填好。

### allFields 会包含子字段

注释 include sub-fields in StructArrayField —— 所以偏移量指向的是展开后的列表下标，而不是原始字段列表。

### FieldSchema 的关键属性

DataType、Nullable、IsPrimaryKey、IsPartitionKey、IsClusteringKey、IsDynamic、ExternalField —— 判定特殊字段与列名都看它。

### schema 的属性表

schema.GetProperties() 是一个键值表：时区键 common.TimezoneKey 就在这里读；缺省时用 common.DefaultTimezone。

### 外部存储 spec 的字段

spec 里有 Format（是否 FormatMilvusTable）、external source 路径与列映射 —— isMilvusTableStorageSpec 比较的就是 Format。

### 偏移量的类型与初值

四个偏移量都是 int：构造时置 -1，扫描到对应特殊字段时写入下标 —— 初值约定就是「没有这个键」。

### StorageColumnResolver 的状态

解析器持 schema 与可选的外部 spec —— 所有方法都是按 schema 的字段属性决定列名，不存列名表。

### 外部列名的回退链

ExternalField 非空时：先看 struct 父列名（externalStructParent），再退回 extField —— 两级回退。

### 列名的类型

SourceDataColumnName 返回 (string, bool)：bool 为 false 表示这个字段不该有源列名 —— 与 ManifestStoredColumnName 同样。

### 动态字段的位置

dynamicFieldOffset 是四类特殊字段之一：动态字段（$meta 之类）在 schema 里也登记了偏移量 —— 查它也是 O(1)。

### 属性键的约定

common.TimezoneKey 与 common.DefaultTimezone 是共享常量 —— 时区读取失败时的默认值也在这里。

### 估算的输入与输出

EstimateSizePerRecord 的输入是 schema（只看字段类型与维度），输出是一个 int64 字节数 —— 与实例数据无关。

### 外层与内层字段

StructArrayField 的子字段展开进 allFields；父字段与子字段共享一个偏移数组 —— 这是 allFields 要说清的事。

### 解析器的返回值约定

列名函数返回 (string, bool)：第二个值表示该字段是否有这个上下文的列 —— 与可能为空的列名区分。

### 外部源 spec 的两个字段

spec 的 ExternalSource 与 ExternalSpec 都是可选属性，NewStorageColumnResolver 会依次读它们 —— 谁有效取谁。


### 为什么 nameOffset 与 idOffset 并存

不同的调用方分别按名字与按接口 ID 查字段；两个 map 一次构造两份索引，省一次遍历 —— 空间换取查找速度。


### 估算与资源预算

估算结果直接决定段容量与资源预算，因此不确定的地方（稀疏向量非零个数、数组长度）都取一个保守假设，而不是精确统计。

## 一次操作里数据怎么变

### 一次 CreateSchemaHelper

对每个字段填 nameOffset 与 idOffset（同时查重：duplicated fieldName / duplicated fieldID）；再扫一遍找到 primary/partition/clustering/dynamic 四类特殊字段，各只允许一次（primary key is not unique 等）。

### 一次 GetPrimaryKeyField

检查 primaryKeyOffset 是否为 -1：是则返回错误，否则返回 allFields[offset] —— 三个 getter 同一模式。

### 一次 EstimateSizePerRecord

委托给 estimateSizeBy(schema, customPolicy)；EstimateMaxSizePerRecord 与 EstimateAvgSizePerRecord 用不同策略 —— 相同字段、不同策略。

### 一次 SourceDataColumnName

三道排除：函数输出字段返回 false；外部系统与虚拟字段返回 false；再按 Milvus 格式取列名，否则看 ExternalField 非空。

### 一次 SourceDataColumnNames 的追加

去重收集列名后，若 milvus-table 且有用户主键，追加时间戳列 strconv.FormatInt(common.TimeStampField, 10) —— 注释说这是为了让 segcore 保留删后重插顺序。

### 一次 getter 的错误信息

primary 缺失报 failed to get primary key field: no primary in schema；partition 缺失报 no partition key in schema；clustering 缺失报 not clustering key in schema —— 各自不同。

### 一次 EstimateSizePerRecord 的字段大小

Bool 与 Int8 加 1、Int16 加 2、Int32 与 Float 加 4、Int64 与 Double 与 Timestamptz 加 8；VarChar、Text、Array、JSON、Geometry 调 getVarFieldLength(fs, policy)。

### 一次向量字段的估算

BinaryVector 用 dim/8、FloatVector 用 dim 乘 4、Float16 与 BFloat16 用 dim 乘 2、SparseFloatVector 用 150 non-zeros 估算、ArrayOfVector 用 assumedArrayLen := 10。

### 一次 ManifestStoredColumnName

milvus-table 下虚拟主键返回 false；非 milvus-table 若有 ExternalField 走外部列名，否则退到 fieldID —— 三条分支。

### 一次 source 列名的收集

SourceDataColumnNames 先是去重收集所有通过 SourceDataColumnName 的字段列名 —— 不去重的列名会在下游重复读列。

### 一次外部 spec 的优先级

WithStorageColumnExternalSpec 传入的 spec 优先；若它不 resolve 到 milvus-table，则回退到 schema.ExternalSpec —— 覆盖是「提示」而非强制。

### 一次字段类型的分支

estimateSizeBy 按 DataType 的 switch 累加大小 —— 未知类型不会加错，靠 getVarFieldLength 兜底可变字段。

### 一次 getter 的返回值形态

返回 *schemapb.FieldSchema 与 error；错误时前者为 nil —— 调用方要么判错要么用返回值。

### 一次 Resolve 三种输入

SourceDataColumnName、SourceDataColumnNames、ManifestStoredColumnName 三者各自调用 resolver —— 同一组规则分成三个入口。

### 一次时间戳列的追加

真实列名收集完后再追加时间戳列并去重 —— 顺序决定序列化后的列顺序。

### 一次 GetPartitionKeyField

检查 partitionKeyOffset 是否为 -1，否则返回 allFields[offset] —— 与 GetPrimaryKeyField 同构。

### 一次 GetClusteringKeyField

检查 clusteringKeyOffset 是否为 -1，否则报 not clustering key in schema —— 聚类键同样可选。

### 一次字符字段的长度

getVarFieldLength(fs, policy) 给 VarChar、Text、Array、JSON、Geometry 估算 —— 按变量字段策略算。

### 一次外部列的列名换向

SourceDataColumnName 与 ManifestStoredColumnName 对同一字段可能给出不同列名 —— 上下文不同列名就不同。

## 边界与常见误解

- 「schema 可以有两个主键」：不行，CreateSchemaHelper 拒绝，报 primary key is not unique —— 歧义结构不允许存在。
- 「offset 找不到就返回零值」：不存在时 offset 是 -1，查不到就返回错误，不是返回空字段。
- 「SourceDataColumnName 总能给出列名」：函数输出字段、外部系统字段、虚拟字段都会返回 false —— 它们不是源数据。
- 「option spec 一定生效」：它只是 override hint；解析不成 milvus-table 就回退到 schema 的 ExternalSpec。
- 「manifest 里哨兵主键也能当列」：milvus-table 下虚拟主键返回 false —— 它不落 manifest。
- 「估算就是精确大小」：EstimateSizePerRecord 是估算（SparseFloatVector 用 150 non-zeros、ArrayOfVector 假设长度为 10）—— 为预算服务。
- 「milvus-table 就不读时间戳列」：恰恰相反，SourceDataColumnNames 会给带用户主键的 milvus-table 追加时间戳列，为了 segcore 保留删后重插顺序。

- Resolve 的结果：解析失败视为不是 milvus-table —— specutil.ParseExternalSpec 的错误不会被当成致命错误抛出。
- Name 与 FieldID 都可能被用：SourceDataColumnName 在 milvus-table 下用 fieldID 的字符串作列名，而不是字段名。

- 字段存在但偏移为 -1：说明它不是特殊字段（比如普通字段的主键标记为假）—— getter 会报 no primary。
- schema 为 nil：CreateSchemaHelper 直接报 schema is nil，不会试图遍历。

- isMilvusTableStorageSpec 比较的是 spec.Format == specutil.FormatMilvusTable —— 不是看有没有 ExternalSpec。
- ExternalSource 与 ExternalSpec 是两种属性：NewStorageColumnResolver 先看 option，再看 schema 的 ExternalSource 与 ExternalSpec。

- 字段重复的判定：字段名重复与字段 ID 重复分别报错 —— 两者都查。
- 分区键与聚类键的缺失：都是报错而不是返回 nil —— 调用方要按错误处理。
