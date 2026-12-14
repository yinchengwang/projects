---
project: weaviate
feature: collection
title: Collection 集合与类模型：属性与向量配置
page_type: feature
schema_version: 2
refs:
  - path: entities/models/class.go
    symbols: [Class, VectorConfig, VectorIndexConfig, VectorIndexType, Vectorizer, ShardingConfig, Properties]
  - path: entities/schema/collection.go
    symbols: [Collection, CollectionFromClass, CollectionToClass, VectorIndexType, ShardingConfig]
  - path: entities/vectorindex/config.go
    symbols: [DefaultVectorIndexType, VectorIndexTypeHNSW, VectorIndexTypeDYNAMIC, VectorIndexTypeNone, ParseAndValidateConfig]
  - path: usecases/schema/class.go
    symbols: [AddClass, UpdateClass, validateCanAddClass, validateVectorSettingsFor, validatePropertyIndexing, setLegacyVectorDefaults]
  - path: usecases/schema/parser.go
    symbols: [ParseClass, ParseClassUpdate, parseVectorIndexConfig, parseGivenVectorIndexConfig]
  - path: adapters/repos/db/index.go
    symbols: [Index, withEachLoadedShard, ForEachLoadedShard, updateVectorIndexConfig, addProperty]
---

# Collection 集合与类模型：属性与向量配置

## 先讲个场景

你按官方教程建了一个集合，写了一个字段、一个向量器，然后往里面灌数据。三件事同时出问题。

第一，你写的 `dataType: ["string"]` 被服务端改成 `text`，`tokenization` 从你根本没设变成 `word`，`indexFilterable` 与 `indexSearchable` 两个字段凭空出现。你没写它们，它们却在返回体里。第二，你写了 `properties`，但忘了写 `vectorizer` 与 `vectorIndexType`，于是这个集合**根本没有向量索引**：不带向量能写进去，带向量的对象被一句 `collection X is configured without a vector index, but received a vector` 拒掉，`nearVector` 也查不了。第三，你建完集合之后想改集合级向量器，收到 `vectorizer is immutable: attempted change from "text2vec-weaviate" to "none"`；想把 `vectorIndexType` 从 `hnsw` 换成 `flat`，收到 `vector index type is immutable: attempted change from "hnsw" to "flat"`。而如果换成命名向量，同样的改动会得到另一种文案——`vector index type of vector "title_vec" is immutable`，带了向量名。

这三个现象来自同一份结构体。Weaviate 里这个结构在 wire 层叫 `models.Class`（JSON 里是 `class`，文档里已经改叫 collection），在内部叫 `Collection`。它是**一份可被 RAFT 复制的字节串**，不是一个内存对象：所有默认值填充、所有"能不能改"的判断、所有"属性能不能配这个索引"的拦截，都发生在把它从 map 变成类型化结构、再提交进日志的那几百行里。而一旦提交进去，就有一部分字段永久冻结，另一部分字段只对新写入的数据生效。

这一页要回答的就是这张模式表到底长什么样：哪些字段由调用方给、哪些由服务端补、哪几个改得动、属性类型与索引开关的合法组合由哪段代码拦、以及"改模式要广播到每个分片"这句流传很广的话在源码里到底对应到什么程度。

## 一句话职责

`models.Class` 是 Weaviate 的对象模式：`Class` 存集合名（首字母必须大写）、`Properties` 存属性列表（每个属性带 `DataType` 与三个索引开关）、`Vectorizer` 与 `VectorIndexType`、`VectorIndexConfig` 三个字段描述"集合级单向量"的来路与索引，`VectorConfig` 这个 `map[string]VectorConfig` 描述"命名向量"的并行路径，`InvertedIndexConfig`、`ShardingConfig`、`ReplicationConfig`、`MultiTenancyConfig`、`ModuleConfig` 描述四套旁路配置；建集合时它被逐层补默认值、逐项校验，然后作为一条 RAFT 日志提交，各节点按它建出 `Index` 与分片。

## 机制是什么

### 它解决什么

**一、把"模式"变成一条可复制的日志，而不是每个节点各读一份配置。** Weaviate 是集群，集合定义必须所有节点一致。做法是把 `models.Class` 序列化成 `api.AddClassRequest` 提交给 RAFT，由 FSM 在每个节点上重放。于是"模式"这个东西在系统里唯一的权威副本是日志，本地那份只是重放结果。这解释了为什么改模式比建模式难：建模式是"追加一条日志"，改模式是"追加一条日志并让已经落盘的数据结构跟上"。

**二、用"补默认值"把调用方的输入压成唯一形态。** 调用方可以只给 `class` 与 `properties`，也可以给全套 `vectorIndexConfig`。如果服务端不补齐，同一个语义会存成几十种不同的字节串，后续所有比较（比如更新时判断"这个字段变了没有"）都得写模糊匹配。所以 `AddClass` 的第一步不是校验而是填充：`setNewClassDefaults` 补多租户与复制配置，`setClassDefaults` 补向量索引类型、倒排索引默认值、每个属性的索引开关与分词方式。

**三、把"哪些字段能改"编码成显式的不可变断言，而不是靠文档提醒。** `VectorIndexType` 不可变、`Vectorizer` 不可变、多租户开关不可开关、分片数不可改、倒排索引的三个 `Index*` 开关不可改。这些断言集中在 `Parser.ParseClassUpdate` 与 `UpdateClassInternal` 两处，任何一条被触发都会在提交进 RAFT 之前把请求打回去。复制因子是例外：它不禁止下调，只在**上调**时校验节点与分片现有副本数够不够。

### 它不解决什么

**不解决"属性类型与向量配置的合法性"这件事的完整性。** 向量索引配置（`hnsw` 还是 `flat`、要不要 PQ）与属性类型之间几乎没有关系——属性类型只影响**倒排索引**能开哪几个开关，不影响向量索引。反过来，`VectorConfig` 里能配什么索引类型，只受"是不是多向量"这一条约束，与属性里有什么类型无关。所以"属性类型 × 向量配置"的组合矩阵实际上是一条对角线：两套配置各管各的，只有"多向量"这一个交叉点。

**不校验向量维度。** `models.Class` 里没有维度字段。维度是第一次批量写入时由 `hnsw.insertBatch` 里的 `trackDimensionsOnce` 从实际向量长度里 `Store` 进 `h.dims`（`int32`），之后每次写入前由 `hnsw.ValidateBeforeInsert` 拿 `h.dims.Load()` 与来向量长度比，不等就返回 `common.ErrWrongDimensions`。换句话说，维度是**数据教给索引的**，不是模式声明的。这是 Weaviate 与 faiss、Milvus 的一个显著差异，也是"为什么我建集合时没地方写 `dim: 768`"的答案。

**不保证属性一旦声明就不可删。** 删属性这条路在 `DeleteClassProperty` 里被明确拒绝，错误文案是"deleting a property is currently not supported"。所以属性只增不减，模式是单向演化的。

### 上下游是谁

- **上游**：REST 与 gRPC 的 schema handler 把请求体反序列化成 `models.Class`；`usecases/schema` 的 `Handler.AddClass` 是唯一入口，它负责补默认值、校验、调 `InitState` 生成分片状态、再交给 `schemaManager` 提交。
- **下游**：提交成功后各节点的 `executor.AddClass` 调 `Migrator.AddClass`，后者用 `NewIndex` 建出一个 `Index`，`Index` 之下再按分片建 LSM 桶与向量索引。`Index` 里缓存了 `vectorIndexUserConfig` 与 `invertedIndexConfig` 两份配置副本，供热路径读取。
- **邻居**：`modelsext` 包提供几个纯判定——`ClassHasLegacyVectorIndex`、`ClassGetVectorConfig`、`IsVectorIndexDropped`、`IsVectorlessUpdate`。它们不含状态，但决定了几乎所有校验分支走哪条路，是读懂这份结构体最短的一条捷径。

<figure class="wiki-viz" data-viz="weaviate-collection-layers" data-kind="arch-layers" data-title="Collection 模式定义到分片与索引的分层：模式在最上层被提交，分片在下层消费它"></figure>

## 数据结构长什么样

### 十三个字段与两组向量配置

`models.Class` 是 swagger 生成的，字段顺序就是 JSON 里的顺序：

| 字段 | 类型 | 语义 | 谁写它 |
|---|---|---|---|
| `Class` | `string` | 集合名，必须匹配 `[A-Z][_0-9A-Za-z]{0,254}` | 调用方给，服务端首字母大写 |
| `Properties` | `[]*Property` | 属性列表 | 调用方给，服务端补索引默认值 |
| `Vectorizer` | `string` | 集合级向量的来源模块名，`none` 表示由调用方自带 | 调用方给，缺省 `none` |
| `VectorIndexType` | `string` | `hnsw` / `flat` / `dynamic` / `hfresh` | 调用方给，缺省 `hnsw` |
| `VectorIndexConfig` | `interface{}` | 索引参数，解析后变成对应类型的 `UserConfig` | 调用方给，解析后由 `ParseAndValidateConfig` 产出 |
| `VectorConfig` | `map[string]VectorConfig` | 命名向量，每个名字一套 `{Vectorizer, VectorIndexType, VectorIndexConfig}` | 调用方给 |
| `InvertedIndexConfig` | `*InvertedIndexConfig` | BM25 的 k1/b、停用词、清理间隔 | 调用方给，缺省由 `setInvertedConfigDefaults` 补 |
| `ShardingConfig` | `interface{}` | 物理/虚拟分片数与策略，解析后变成 `sharding.Config` | 调用方给或由 `InitState` 生成 |
| `ReplicationConfig` | `*ReplicationConfig` | 复制因子与删除策略 | 调用方给，缺省取全局最小因子 |
| `MultiTenancyConfig` | `*MultiTenancyConfig` | 只要一个 `Enabled` 布尔 | 调用方给 |
| `ModuleConfig` | `interface{}` | 各模块自己的集合级参数 | 调用方给 |
| `ObjectTTLConfig` | `*ObjectTTLConfig` | 对象过期策略 | 调用方给 |
| `Description` | `string` | 纯注释，且是唯一可以在更新时改的属性级字段 | 调用方给 |

两组向量配置的关系是这份结构体最需要讲清的地方。**集合级单向量**用 `Vectorizer` + `VectorIndexType` + `VectorIndexConfig` 三个平铺字段，内部叫 legacy vector，在分片里它的名字是空字符串 `""`。**命名向量**用 `VectorConfig` 这张 map，key 是向量名。两者**可以同时存在**，但创建时不行——`validateCanAddClass` 第一句就是：

```go
if modelsext.ClassHasLegacyVectorIndex(class) && len(class.VectorConfig) > 0 {
    return fmt.Errorf("creating a class with both a class level vector index and named vectors is forbidden")
}
```

先建了单向量集合、之后再往回加命名向量是允许的，所以运行时的真实状态可以两者并存，`schemaConfig.ExtractVectorConfigs` 就是专门干这件事的：把 legacy 那套塞到空字符串 key 下，与 `VectorConfig` 合并成一张表。

### 内部那份 Collection 结构体，只覆盖老路

`entities/schema/collection.go` 里另有一个 `Collection` 结构体，转换入口 `CollectionFromClass` 的注释写的是"returns a Collection copied from m"。它把 `VectorIndexType` 从字符串换成了 int 枚举 `VectorIndexType`（`VectorIndexTypeEmpty` / `HNSW` / `Flat` / `HFresh`），把 `VectorIndexConfig` 换成类型化接口 `config.VectorIndexConfig`，把 `ShardingConfig` 换成一个八字段的展开结构体。看起来是更"干净"的一份。

回源码核对会发现两件事。**第一，它没有 `VectorConfig` 字段**，也没有 `ObjectTTLConfig`——命名向量这条路根本没被它覆盖。**第二，它的枚举里没有 dynamic**：`stringToVectorIndexType` 只映射了 `hnsw`、`flat`、`hfresh` 与空串，`CollectionFromClass` 遇到 `dynamic` 会走 `unknown vector index` 分支返回错误。再加上全仓 grep `schema.Collection` 找不到任何业务调用点（只有 `collection_model_test.go` 在测它的往返转换），结论很直接：这份结构体是历史遗留的映射层，不是当前模式模型的事实来源。读代码时若把它当成"内部真实形态"，会在命名向量与 dynamic 索引这两处同时读错。

<figure class="wiki-viz" data-viz="weaviate-collection-struct" data-kind="struct-layout" data-title="models.Class 的字段布局：两组向量配置并列、各自的默认值来自谁，以及 64 位下的真实宽度"></figure>

### 属性结构体与三个索引开关

`models.Property` 里跟索引有关的是四个指针布尔：`IndexFilterable`、`IndexSearchable`、`IndexRangeFilters`，加一个已废弃的 `IndexInverted`。用指针是为了区分"没设"与"设成 false"——`setPropertyDefaultIndexing` 只补 nil 的那些。默认规则是：`IndexFilterable` 一律补 `true`；`IndexSearchable` 只对 `text` 与 `text[]` 补 `true`，其余一律 `false`；`IndexRangeFilters` 一律 `false`。

`DataType` 是一个字符串切片，取值来自 `entities/schema/data_types.go` 的常量：`text`、`int`、`number`、`boolean`、`date`、`geoCoordinates`、`phoneNumber`、`blob`、`blobHash`、`uuid`，各自的数组形态（`text[]`、`int[]`……），嵌套类型 `object` 与 `object[]`，以及已废弃的 `string` 与 `string[]`。切片长度为 1 时按基本类型或嵌套类型解析；长度大于 1、或唯一元素首字母大写时按交叉引用（cref）解析，此时每个元素必须是一个已存在的集合名。`string` 这两个废弃类型不会留在最终模式里：`migratePropertyDataTypeAndTokenization` 会把它们改成 `text` / `text[]`，并把 `word` 分词改成 `whitespace`。

### 默认值到底从哪来

三处分层：`setLegacyVectorDefaults` 管集合级向量的类型与向量器；各索引包自己的 `SetDefaults` 管索引参数；`setInvertedConfigDefaults` 管 BM25 那套。集合级向量的默认值有一处极易读错：

```go
if modelsext.ClassHasLegacyVectorIndex(class) {
    h.setLegacyVectorDefaults(class)
}
```

`ClassHasLegacyVectorIndex` 的判据是"`Vectorizer`、`VectorIndexConfig`、`VectorIndexType` 三者任一非空"。也就是说**默认值只在调用方已经表态要一个集合级向量之后才填**。三个字段一个都不给，`setClassDefaults` 不会替你造出 `hnsw` 索引，集合落地为"无向量"状态。补上之后的默认值是：`Vectorizer = none`、`VectorIndexType = hnsw`（`vectorindex.DefaultVectorIndexType`，可用全局配置 `DefaultVectorIndexType` 覆盖）、`distance = cosine`。`hnsw` 的参数默认 `maxConnections = 32`、`efConstruction = 128`、`ef = -1`（表示让服务端自适应）、`flatSearchCutoff = 40000`、`cleanupIntervalSeconds = 300`、`vectorCacheMaxObjects = 1e12`；`flat` 的默认 `vectorCacheMaxObjects` 相同，RQ 位宽默认 8。

## 怎么实现的

### 第一步：名字规范化，在授权之前

`AddClass` 的头三行就把调用方的输入改掉了：`Class` 过一遍 `UppercaseClassName`、属性名过一遍 `LowercaseAllPropertyNames`、再把 `SearchableBlockmax` 这类内部字段清零（`clearInternalPropertyFields`）。顺序有讲究——名字规范化必须先于授权，否则同一个集合用不同大小写能绕过按名授权；而组装命名空间限定名（`namespacing.QualifyForCreate`）必须用原始名字，因为 `ClassNameRegexCore` 不允许冒号。

### 第二步：填默认值，而且只填一半

`setNewClassDefaults` 先判多租户：`shardingConfig` 与 `multiTenancyConfig` 同时给会直接报 "cannot have both"；多租户开启时 `ShardingConfig` 被写成 `DesiredCount: 0`（分片按租户动态建）；否则补成空 `MultiTenancyConfig`。然后 `setClassDefaults` 补向量、倒排、属性、复制四组默认值。复制因子这里有一处三段式校验：低于全局最小因子报错、高于全局最大因子报错、小于 1 则回落到最小因子。最后 `h.moduleConfig.SetClassDefaults(class)` 把模块自己的默认值塞进 `ModuleConfig`。

### 第三步：集合级校验，两条硬互斥在最前

`validateCanAddClass` 只做两件事，但都是硬互斥：legacy 与命名向量不能同时出现；`VectorConfig` 任何一项的 `VectorIndexType` 等于 `none` 也不许——`none` 是 `VectorIndexTypeNone` 这个哨兵值，表示"这个命名向量的索引已被 `DeleteClassVectorIndex` 删除、向量数据还在对象存储里"。随后进 `validateClassInvariants`，逐项校验：集合名、每个属性、向量设置、模块配置、多租户、复制配置、TTL、倒排配置。

### 第四步：属性校验——合法组合真正被拦的地方

这一段是"属性类型与索引配置能不能组合"的答案所在，落在 `validatePropertyIndexing` 与 `validatePropertyTokenization` 两个函数里，全部在建集合期执行：

- `indexInverted` 只要出现，就不能再出现另外三个开关，否则报"已废弃且不能同时设置"。
- `indexSearchable = true` 只允许 `text` 与 `text[]`（以及待迁移的 `string`），其余类型置 true 一律报错。
- `indexRangeFilters = true` 只允许 `int`、`number`、`date`，且**不允许**它们的数组形态——`int[]`、`number[]`、`date[]` 会走进 `fallthrough` 掉进 default 分支被拒。
- `tokenization` 只允许 `text` / `text[]`；`string` 只接受 `field` 与 `word`；其余类型只要非空就报 "tokenization is not allowed for data type"。

这里有一个**不对称**，读源码才能发现：`blob` 与 `blobHash` 不能开 `indexFilterable`，但这条检查只写在了嵌套属性的校验器 `validateNestedPropertyIndexFilterable` 里，顶层的 `validatePropertyIndexing` 没有对应的一条。所以顶层声明一个 `blob` 属性并显式写 `indexFilterable: true`，schema 这一层是放行的；后果出现在分片侧，`initPropertyBuckets` 里的 `createPropertyValueIndex` 会照配为它建过滤器桶，而真正把值写进倒排的 `analyzeValue` 对 `blob`/`blobHash` 走的是 `default: return nil, nil`，`analyzePrimitiveProp` 见 `items == nil` 就直接返回 nil 不追加——桶于是建了但从不进数据。

### 第五步：向量设置校验，分四条腿走

`validateVectorSettingsFor` 是整个校验里最长的一个函数，逻辑按"legacy"与"每个命名向量"两条线各走一遍：

- `validateVectorIndexTypeBasic`：`hnsw` 与 `flat` 直接过；`dynamic` 要求服务端开了自适应索引（`asyncIndexingEnabled`），否则报"the dynamic index can only be created when async indexing is enabled"；`hfresh` 直接过；其余一律 "unrecognized or unsupported vectorIndexType"。
- `validateVectorizer`：`none` 直接过，其他名字交给模块系统验，验不过会包一层 "vectorizer" 前缀。
- 解析配置：`parseLegacyVectorIndexConfig` / `parseNamedVectorIndexConfig` 负责把 map 变成类型化配置，`null` 之外的非法结构在这一步就被打回。
- 压缩策略与量化距离：`validateAllowedCompression` 与 `validateRQDistance` 处理运维侧的允许列表与"RQ 能不能压这个距离"。它们都带"祖父条款"——存量配置与更新后的配置压缩集合相同就跳过策略检查，否则一次收紧策略会把所有存量集合变成不可更新。

`parseGivenVectorIndexConfig` 里还有两条与"多向量"直接相关的约束：`none` 作为索引类型被显式拒绝；多向量只支持 `hnsw` 与 `hfresh`，配 `flat` 或 `dynamic` 会报 "multi vector index is not supported for vector index type"。

<figure class="wiki-viz" data-viz="weaviate-property-guard-matrix" data-kind="matrix-grid" data-title="属性类型与索引开关的合法矩阵：哪些格子在 schema 校验期被拦，哪些格子其实没拦"></figure>

### 第六步：生成分片状态

`AddClass` 在提交 RAFT 之前调 `sharding.InitState`。多租户集合走 `PartitioningEnabled = true` 分支，物理分片表留空（等租户创建时再填）；单租户集合按 `DesiredCount` 建物理分片、按 `DesiredCount * VirtualPerPhysical` 建虚拟分片，再把虚拟分片均匀分给物理分片。查询时 `PhysicalShard` 对对象 UUID 做 `murmur3` 取 64 位 token，落到某个虚拟分片，再读该虚拟分片的 `AssignedToPhysical`。这一步产生的 `*sharding.State` 与 `models.Class` 一起提交，构成一条完整的 AddClass 日志。

### 第七步：提交之后，各节点各建一份

`executor.AddClass` 收到重放请求后调 `Migrator.AddClass`，后者用 `NewIndex` 建出 `Index`，`Index` 里挂着一个 `shardMap`。每个分片的 LSM 桶由 `initPropertyBuckets` 建：属性开了 `indexFilterable` 就建一个 `StrategyRoaringSet` 的值桶，开了 `indexSearchable` 就建一个可写倒排桶，开了 `indexRangeFilters` 再建一个 `StrategyRoaringSetRange` 的范围桶；`geoCoordinates` 特殊，走 `initGeoProp` 而不是普通倒排桶。属性全关则一个桶都不建（`HasAnyInvertedIndex` 为假时直接 `continue`）。

### 第八步：改模式只广播给已加载的分片

这是最需要纠正的一件事。`UpdateClass` 走到 DB 层后，`Index.updateVectorIndexConfig` 用的是 `withEachLoadedShard`——名字已经说明了范围：**只有已加载的分片**。源码在 `updateReplicationConfig` 里更直白地留了一句"unloaded shards will fetch the latest config when they are loaded"：未加载的分片不推送，它下次被加载时从 schema 里读最新值。加属性走 `addProperty`，同样只对已加载分片动作，并且带一句注释解释为什么跳过冷分片——"they'd only be force-loaded to create empty buckets, which they build from the refreshed class at their next load anyway"。

所以"改模式会广播到每个分片"这句话只在"已加载"这个前提下成立。真正全量的是 `updateProperty` 与 `dropVectorIndex`，它们用的是 `ForEachShard` / `ForEachShardConcurrently` 加 `pinLoadedShard`，会为冷分片付出强制加载的代价；这也是它们为什么配了 `_NUMCPU` 的并发上限。

### 第九步：不可变字段的检查点分两处

创建期与更新期的检查不在一处。`Parser.ParseClassUpdate` 负责纯解析与配置层面的不可变（`vectorizer` 与 `vector index type` 两个字段经 `validateImmutableTextFields` 比对、集合名不可改、多租户开关不可开关、分片数与虚拟分片比不可改、倒排三个 `Index*` 开关不可改），`UpdateClassInternal` 负责依赖运行时状态的（复制因子上调前要确认每个分片现有副本数够、`rejectUnknownModules` 校验新引入的模块在本节点存在）。属性层面则统一成一条：`validatePropertiesForUpdate` 按名字排序后逐条比对，除了 `description`，任何字段变动都会被打回，文案明确指向"用 add property 接口加属性"。

## 一次操作里数据怎么变

拿一次"建集合 + 写一个对象"走一遍，只看与模式有关的字段。起点：一个空集群，全局默认向量索引类型是 `hnsw`，全局最小复制因子 1。

请求体是 `{"class": "article", "vectorizer": "text2vec-weaviate", "properties": [{"name": "Title", "dataType": ["string"]}]}`。

| 步 | 动作 | `Class` | `Properties[0]` | 向量三字段 |
|---|---|---|---|---|
| 1 | 收到请求 | `article` | `Title` / `string` / 三开关 nil | `text2vec-weaviate` / 空 / nil |
| 2 | `UppercaseClassName` + `LowercaseAllPropertyNames` | `Article` | `title` / `string` | 同上 |
| 3 | `setClassDefaults`：legacy 存在，补向量默认 | `Article` | 同上 | `text2vec-weaviate` / `hnsw` / `hnsw.UserConfig{cosine, 32, 128}` |
| 4 | `setPropertyDefaultIndexing` / `Tokenization` | `Article` | `title` / `string` / filterable=true, searchable=true, range=false / `word` | 同上 |
| 5 | `validateCanAddClass` + `validateClassInvariants` | 通过 | 通过（`string` 允许 `word`） | 通过 |
| 6 | `migrateClassSettings`：`string` → `text` | `Article` | `title` / `text` / 同上 / `whitespace` | 同上 |
| 7 | `ParseClass`：分片配置与索引配置解析成类型化 | 同上 | 同上 | `ShardingConfig` 变 `sharding.Config`，索引配置变 `hnsw.UserConfig` |
| 8 | `InitState` 生成分片状态 | 同上 | 同上 | 逻辑分片 `DesiredCount` 个、虚拟分片按比值生成 |
| 9 | RAFT 提交，各节点 `Migrator.AddClass` | 落地 | 落地 | 每个分片建 `Index`，属性开两个桶 |

第 6 步值得单看：`string` 与 `word` 是 v1.19 之前的形态，迁移函数把类型改成 `text`、把分词改成 `whitespace`，效果等价于"按空白切词并保留原大小写"。所以调用方以为自己写的是 `string`，服务端存的是 `text`；以为自己写的是 `word`，服务端存的是 `whitespace`。返回体里看到的那两个陌生字段（`indexFilterable`、`indexSearchable`）来自第 4 步。

接着写一个对象：`{"class": "Article", "properties": {"title": "Hello", "body": "..."}}`。

`Validator.Object` 先查 `class` 非空，再 `vector` 校验、最后 `properties` 校验。`properties` 逐键做三件事：把 key 首字母小写后找属性（`GetPropertyByName`），找不到即报错；按属性声明的 `DataType` 逐个类型解析值（`blob` 走 base64 校验、`date` 走时间格式、`geoCoordinates` 走经纬度）；遇到 `cref` 类型的属性再单独解析 beacon。**`body` 这个属性在模式里不存在**，于是这条写入在第 6 步之前就被拒绝——这就是"模式拦截"在实际写入路径上的落点。向量侧 `vector()` 做的是另一组判断：命名向量名必须在 `class.VectorConfig` 里，被标成 `none` 的向量拒绝写入，多向量索引收到的必须是二维数组、单向量索引收到的必须是一维数组。

如果这次是"改模式"而不是"建集合"，数据变化是这样的：`UpdateClassInternal` 先给 `updated` 补一遍默认值（因为更新请求里省掉的字段也必须与存量对齐才能比较），再 `ParseClass` 解析，然后依次过 `rejectVectorIndexTypeNone`、`validateVectorSettingsAgainst`、`validateUpdatingMT`、`rejectUnknownModules`、`mutableSettingsChanges`、`validateImmutableFields`，最后 `schemaManager.UpdateClass` 提交。各节点重放后 `executor.UpdateClass` 按顺序做四件事：更新集合级向量配置、更新命名向量配置、对标记为 `none` 的向量执行落盘删除、更新倒排配置与复制配置。注意第三件事的判据是"显式标记为 dropped"而不是"缺失"——源码注释专门解释了原因：缺失可能来自旧客户端省略字段，按缺失删索引等于静默删数据。

## 关键取舍

### 取舍一：默认值填补在服务端，代价是"你写的不等于存的"

服务端替调用方补 `indexFilterable`、`indexSearchable`、`tokenization`、`distance`、`maxConnections` 一整套。好处是同一个语义只对应一种字节串，更新时可以直接做深度比较（`validatePropertyForUpdate` 就是把两个属性结构体反射成 map 再 `reflect.DeepEqual`）。代价是"我建的集合"与"实际存的集合"之间永远差一层：调用方以为没设就是没开，实际可能已经开了。

### 取舍二：把向量维度排除在模式之外

维度不进模式换来的是"建集合时不需要知道 embedding 模型的维度"，同一个集合可以先写 768 维再写 1024 维——不，第二条会被 `hnsw.ValidateBeforeInsert` 拒掉，因为 `trackDimensionsOnce` 把第一次见到的长度 `Store` 成了唯一合法值。所以这个选择真正的收益是"模式与具体模型解耦"，代价是**维度错误从建集合期推迟到第一次写入期**，而且错误形态是一条 `new node has a vector with length X. Existing nodes have vectors with length Y`，第一次遇到很容易误判成数据问题而不是模式问题。

### 取舍三：改模式只推给已加载分片

已加载分片收到推送，冷分片等下次加载时从 schema 读最新值。好处是改模式不会被一次"把所有冷分片拉起来"的代价拖垮——多租户集合可能有上万个冷分片，逐个唤醒做一次空操作是不可接受的。代价是"模式变更的生效时刻"不再是一个点，而是一条随分片加载逐步追平的曲线，排查"为什么这个租户的行为和那个不一样"时很可能撞上这个滞后。

### 取舍四：不可变字段多，换来的是"改配置不需要迁移数据"

向量索引类型、向量器、分词方式（对既有数据）、分片数、倒排索引的三个 `Index*` 开关全部不可变。这些字段一旦能改，就意味着要重写已经落盘的数据结构：换索引类型要重建图，换向量器要让所有对象重新向量化，改分词要重建倒排。所以源码选择一律拒绝，把迁移成本推给"建新集合 + 迁数据"这条外路。代价是用户的运维动作从"改一下"变成"搬一次"。复制因子是这条规则的反例——它可升可降，只有上调时才校验"每个分片现有副本数是否够"，因为它改的是副本放置，不触碰数据的物理形态。

## 边界与常见误解

**误解一：以为内部有个跟 `models.Class` 对应的 `schema.Collection` 是事实来源。** `entities/schema/collection.go` 里的 `Collection` 没有 `VectorConfig`、没有 `ObjectTTLConfig`，枚举里也没有 `dynamic`，全仓也没有业务调用点。它是历史映射层，不是当前模型。

**误解二：以为不写 `vectorIndexType` 就会默认建 HNSW 索引。** 默认值的填充有前置条件：`ClassHasLegacyVectorIndex` 为真。`vectorizer`、`vectorIndexType`、`vectorIndexConfig` 三个都不给时，集合是"无向量"的：不带向量的对象照常写入，带向量的会被 `collection X is configured without a vector index, but received a vector` 拒掉，`nearVector` 也没有索引可查。

**误解三：以为"属性类型 × 向量索引类型"有一张组合矩阵。** 属性类型只约束倒排索引的三个开关与分词方式，跟 `hnsw`/`flat`/`dynamic`/`hfresh` 的选择完全无关。唯一的交叉点是"多向量"：只有 `hnsw` 与 `hfresh` 支持多向量索引，而这一条由 `parseGivenVectorIndexConfig` 按 `isMultiVector` 判断，跟属性无关。

**误解四：以为 `blob` 属性不能开 `indexFilterable` 这件事在建集合期被拦。** 只有**嵌套属性**的校验器里写了这一条。顶层 `blob` 属性写 `indexFilterable: true` 会通过 schema 校验，只是分片会为它建一个永远不进数据的桶。

**误解五：以为改 schema 一定会推送到每个分片。** 向量配置与新增属性走的是 `withEachLoadedShard` / `ForEachLoadedShard`，冷分片不推，等加载时从 schema 读。只有属性更新的裁剪与向量索引删除走全量遍历并可能强制加载冷分片。

**误解六：以为命名向量与集合级向量是二选一。** 创建时二选一（`validateCanAddClass` 会拒），但建完之后可以给一个已有集合级向量的集合再加命名向量，运行时两条路并存，`ExtractVectorConfigs` 把它们合并成一张表，legacy 那份用空字符串当 key。

**误解七：以为 `vectorIndexType: "none"` 是一个可以选的索引类型。** 它是内部哨兵，只在命名向量的索引被删除后由服务端写入，用来表示"向量数据还在、搜索索引没了"。创建时出现会被 `validateCanAddClass` 拒绝，更新时出现会被 `rejectVectorIndexTypeNone` 拒绝，正反两个方向都不能翻。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `entities/models/class.go` | `Class` | 模式本体，十三个字段与它们的 JSON 名 |
| `entities/models/class.go` | `VectorConfig` | 命名向量的三元组：`Vectorizer` + `VectorIndexType` + `VectorIndexConfig` |
| `entities/schema/collection.go` | `Collection` | 历史映射结构体，可当"当前模型不含什么"的对照 |
| `entities/schema/collection.go` | `CollectionFromClass` | 把 wire 结构转成内部结构，遇到 `dynamic` 会报未知索引 |
| `entities/vectorindex/config.go` | `DefaultVectorIndexType` | 默认索引类型 `hnsw` 的来源 |
| `entities/vectorindex/config.go` | `VectorIndexTypeNone` | `none` 哨兵的定义点，与删除索引 API 配套 |
| `usecases/schema/class.go` | `AddClass` | 建集合的完整流水线：规范化、默认值、校验、分片、提交 |
| `usecases/schema/class.go` | `validateCanAddClass` | 两条硬互斥：legacy 与命名向量不能同建、`none` 不能新建 |
| `usecases/schema/class.go` | `validatePropertyIndexing` | 属性类型与三个索引开关的合法组合，真正的拦截点 |
| `usecases/schema/class.go` | `validateVectorSettingsFor` | 向量设置的逐项校验，含 `dynamic` 需要自适应索引开关 |
| `usecases/schema/class.go` | `setLegacyVectorDefaults` | 向量默认值只在已表态要向量时才填 |
| `usecases/schema/class.go` | `UpdateClass` | 更新入口，含"删命名向量要更强权限"的判定 |
| `usecases/schema/parser.go` | `ParseClass` | 把分片配置与索引配置从 `interface{}` 解析成类型化 |
| `usecases/schema/parser.go` | `ParseClassUpdate` | 更新期的不可变断言集中地 |
| `usecases/schema/parser.go` | `parseGivenVectorIndexConfig` | 索引类型白名单与多向量只支持 hnsw/hfresh |
| `adapters/repos/db/index.go` | `withEachLoadedShard` | "只推已加载分片"这条语义的代码来源 |
| `adapters/repos/db/index.go` | `addProperty` | 新增属性时的分片遍历，冷分片跳过并说明理由 |

## 参考

- [Weaviate 官方文档：Collections](https://docs.weaviate.io/weaviate/config-refs/collections)：`vectorizer`、`vectorIndexType`、`vectorIndexConfig` 与命名向量的配置口径，以及每个字段的默认值说明。
- [Weaviate 官方文档：Schema 与属性类型](https://docs.weaviate.io/weaviate/config-refs/schema)：`dataType` 的完整取值表与 `indexFilterable`/`indexSearchable`/`indexRangeFilters` 各自允许的类型。
- [Weaviate GitHub 仓库](https://github.com/weaviate/weaviate)：`entities/models/class.go` 的生成结构体、`usecases/schema/class.go` 的建集合与更新流水线，本页所有符号的出处。

## 与主核 / AI 的关系

主核的模式也是"一份可复制的目录 + 逐层校验"，但差异集中在三处，值得对照：

1. **默认值该由谁补，决定了两边的可解释性上限。** 这里的默认值在服务端补齐，客户端永远看到的是补完之后的样子，"我写的就是存的"这条直觉失效。设计模式系统时更稳的做法是让服务端在响应里显式列出"我替你补了哪些字段"，否则每次排障都要重新做一次从请求体到落库值的差集计算。
2. **不可变字段要有统一的错误文案范式。** 这里每条不可变断言都带上了"从 X 改成 Y"两个实际值，排障时能直接看出是哪个字段拦的。这条纪律对 agent 生成代码尤其重要——错误信息里带原始值与目标值，比一句"该字段不可修改"省掉一整轮来回。
3. **"广播"这类动词必须写成范围明确的表述。** 同一份代码里既有"推给已加载分片"，也有"遍历全部分片并可能强制加载"，两者在文档里都被笼统叫作"更新模式"。凡是有惰性加载的地方，任何以"所有"为主语的描述都应该被替换成"已加载的"或"经加载后"。
4. **同一个概念有两套表示时，必须有一处明确宣布哪套权威。** 这里的 `Collection` 与 `models.Class` 并存多年，任一方都没有注释说"另一个已废弃"，导致读代码的人要靠 grep 调用点才能判断。给 agent 生成结构体映射层时，应在废弃方头部写死一行"仅供 A 使用，权威定义在 B"。
5. **校验的不对称是最容易漏的一类 bug。** `blob` 在嵌套属性上有 `indexFilterable` 禁令、在顶层没有，这不是设计选择而更像遗漏。把校验写成"按类型 × 开关的表格驱动"而不是"散在各处的 if"，这类不对称会立刻暴露成表格里的空格。
