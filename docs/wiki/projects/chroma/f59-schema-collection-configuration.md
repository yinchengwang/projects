---
project: chroma
feature: schema-collection-configuration
title: Schema 与 CollectionConfiguration：建集合时定下的字段类型与索引距离
page_type: feature
schema_version: 2
refs:
  - path: rust/types/src/collection_schema.rs
    symbols: [Schema, ValueTypes, VectorIndexType, reconcile_schema_and_config, get_spann_config, get_internal_hnsw_config]
  - path: rust/types/src/collection_configuration.rs
    symbols: [InternalCollectionConfiguration, VectorIndexConfiguration, CollectionConfiguration, UpdateCollectionConfiguration, try_from_config]
  - path: rust/types/src/collection.rs
    symbols: [Collection, config, schema, reconcile_schema_for_read]
  - path: rust/frontend-core/src/collection_ops.rs
    symbols: [CreateCollectionPlan, plan_create_collection, supported_segment_types, reconciled_schema]
  - path: rust/frontend/src/server.rs
    symbols: [create_collection, InternalCollectionConfiguration]
  - path: rust/sysdb/src/sysdb.rs
    symbols: [create_collection, update_collection]
---

# Schema 与 CollectionConfiguration：建集合时定下的字段类型与索引距离

## 先讲个场景

一个应用要建一个"产品文档"集合，向量是 768 维，希望用余弦距离检索，同时文章正文要做全文搜索，价格字段要能按数值范围过滤。这些意图怎么落到 chroma 里？答案是在建集合时一次说清：用 `Schema` 描述"哪些字段是什么类型、每种类型建什么索引"，用 `CollectionConfiguration` 描述"用哪种向量索引、哪种距离空间、哪种 embedding 函数"。两者一起交进前端，前端把配置折算进 Schema，再把 Schema 与配置一起交给目录服务 `SysDb::create_collection` 存下来。

之后查询时，worker 要从集合对象里取出距离空间与索引参数才能建检索器。它读的是同一份 Schema——`Schema::get_spann_config()` 从 `keys[#embedding].float_list.vector_index` 或 `defaults.float_list.vector_index` 里把距离空间 `space` 与索引配置一起取出来。也就是说，建集合时写进去的那份 Schema，既约束写入时的字段类型，又为查询提供距离与索引参数。这就是"两者都存进目录"的实际含义。

为什么需要两个概念而不是一个？因为历史原因：老的接口用 `CollectionConfiguration`（扁平的 hnsw/spann/embedding_function），新的接口用 `Schema`（按值类型分层的索引表）。两套可以同时出现，代码里必须调和——`Schema::reconcile_schema_and_config` 负责这件事，用户同时给两份非默认配置时会报 `ConfigAndSchemaConflict`。这一页讲清楚两份结构各长什么样、怎么在建集合的路径上合并成一份、以及查询时又怎么从里面把距离取回来。

要理解这套设计的必要性，先想想没有 Schema 会怎样：写入端不知道 price 是 int 还是 string，就可能把 `42` 写成 `"42"`，之后按数值过滤时字符串列里根本找不到；查询端不知道距离是余弦还是欧氏，就可能用错误的相似度排序，Top-k 全错。chroma 把这两类信息集中到建集合时声明，写入与查询都回读同一份结构，从根上避免两端各猜一套。

这套机制的覆盖面比一次 create 更广。集合更新走 `SysDb::update_collection`，传的是 `InternalUpdateCollectionConfiguration`，Schema 这边通过 `Schema::apply_update_configuration` 把 spann 的 `search_nprobe`、`ef_search` 与 embedding function 的改动落到 defaults 与 `#embedding` 键上——但 HNSW 配置的更新被明确拒绝。读请求走到 `Collection::reconcile_schema_for_read`，它会把只有 configuration 没有 schema 的老集合补出 schema，或从已有 schema 反推 configuration，保证两条表示始终一致。

## 一句话职责

`Schema` 按值类型声明字段的索引方式（含向量距离空间），`CollectionConfiguration` 是面向用户的扁平索引/距离配置；建集合时两者经调和后一并写入目录，供写入端校验类型、查询端取回距离与索引参数。

## 机制是什么

### Schema 的两层索引表

`rust/types/src/collection_schema.rs` 里 `Schema` 结构体只有三个字段：`defaults: ValueTypes`、`keys: HashMap<String, ValueTypes>`（serde 重命名为 `keys`、别名 `key_overrides`）、`cmek: Option<Cmek>`。`ValueTypes` 按值类型分槽：`string`、`float_list`、`sparse_vector`、`int`、`float`、`boolean`，每个槽是 `Option<...ValueType>`，不配置就不序列化。字符串槽里可以有 `fts_index` 与 `string_inverted_index`；向量槽 `float_list` 里是 `vector_index: Option<VectorIndexType>`。

`VectorIndexType` 里的 `config: VectorIndexConfig` 带着 `space: Option<Space>`、HNSW/SPANN 参数与 `embedding_function`——距离空间就存在这里。仓里有两个特殊键常量：`DOCUMENT_KEY = "#document"` 与 `EMBEDDING_KEY = "#embedding"`，它们既出现在 `keys` 表里，也得到 defaults 的兜底。`Schema::get_spann_config()` 先查 `keys[#embedding]` 的向量索引，再回退到 `defaults.float_list`——这正是"按 key 覆盖优先、全局默认兜底"的查找顺序。

### CollectionConfiguration 的扁平形态

`rust/types/src/collection_configuration.rs` 里对外的是 `CollectionConfiguration`，三个可选字段：`hnsw: Option<HnswConfiguration>`、`spann: Option<SpannConfiguration>`、`embedding_function: Option<EmbeddingFunctionConfiguration>`。对内的是 `InternalCollectionConfiguration`，把 hnsw/spann 收成 `vector_index: VectorIndexConfiguration`（一个枚举：Hnsw 或 Spann），再加 `embedding_function`。`CollectionConfiguration` 与 `InternalCollectionConfiguration` 之间双向转换：对外一份 JSON，对内一份枚举。

`InternalCollectionConfiguration::try_from_config` 把外部配置折算成内部形态，并按 `default_knn_index` 处理用户没显式指定的情况；用户同时给 hnsw 与 spann 会报 `MultipleVectorIndexConfigurations`。`is_default()` 逐字段比对 HNSW/SPANN 的 8 个或 14 个参数是否都在默认值——这是"是否非默认配置"的判定依据，调和逻辑只看这个标志。

### 两份结构的调和

`Schema::reconcile_schema_and_config` 是合并入口：先校验"用户同时给了非默认 schema 与非默认 config"直接报 `ConfigAndSchemaConflict`；否则先用 `reconcile_with_defaults` 给 schema 补系统默认，再用 `reconcile_with_collection_config` 决定谁说了算——config 是默认时 schema 胜出（并从 config 补 embedding_function），config 非默认时把 config 转成 schema（`Schema::try_from(&InternalCollectionConfiguration)`）。这套逻辑让新旧两种客户端都能工作：只传 schema 的、只传 configuration 的、两者都传但其中一个是默认的，都能收敛出一份可存的 schema。

<figure class="wiki-viz" data-viz="chroma-schema-arch" data-kind="arch-layers" data-title="Schema 与 CollectionConfiguration 的架构层次"></figure>

## 数据结构长什么样

### Schema 与 ValueTypes 的字段

`Schema` 的 `defaults: ValueTypes` 是全局默认，`keys: HashMap<String, ValueTypes>` 是按具体字段名覆盖的配置。每个 `ValueTypes` 里六种槽位对应六种标量/向量类型，`StringValueType` 里 `fts_index`、`string_inverted_index` 各是一个可选配置；`FloatListValueType` 里 `vector_index` 是 `VectorIndexType`。`VectorIndexConfig` 带 `space`、`hnsw` 或 `spann` 参数、`embedding_function`。这个结构的关键是"按类型分槽 + 按 key 覆盖"——同一个字段可以有自己的索引配置，没配的就落到 defaults。

再往里一层看，每个索引槽都不是裸配置，而是"`enabled` 开关 + `config` 配置"的二元组：`FtsIndexType`、`VectorIndexType`、`SparseVectorIndexType`、`StringInvertedIndexType`、`IntInvertedIndexType`、`FloatInvertedIndexType`、`BoolInvertedIndexType` 全部是这个形状。`Schema::new_default` 的注释写明向量索引在除 `#embedding` 外的所有键上都置为 `enabled: false`——开关与配置分离，让"关着但保留参数"这种状态可以表达，调和时改参数不必先建索引。

`VectorIndexConfig` 的字段比对外配置更细：除了 `space`（注释列出 cosine、l2、ip 三种取值）与 `embedding_function`，还有 `source_key` 指定向量从哪个字段取，以及 `hnsw: Option<HnswIndexConfig>` 与 `spann: Option<SpannIndexConfig>` 两个算法配置槽。这个结构带 `#[serde(deny_unknown_fields)]`——写错字段名的 Schema 会在反序列化时直接被拒，不会悄悄当成默认。HNSW 参数每个都是 `Option` 且带取值范围校验：`ef_construction` 在 1–4096、`max_neighbors` 在 2–128、`ef_search` 在 1–4096、`batch_size` 最小 2、`sync_threshold` 在 2–4096、`resize_factor` 在 1.0–10.0。这些范围约束住在类型里，创建集合时就能拦住越界参数。

### Collection 上的两个字段

`rust/types/src/collection.rs` 的 `Collection` 同时带 `config: InternalCollectionConfiguration`（序列化名 `configuration_json`）与 `schema: Option<Schema>`。`config` 的 serde 用自定义函数 `serialize_internal_collection_configuration` / `deserialize_internal_collection_configuration`：写出时先转成对外的 `CollectionConfiguration` 再序列化，读入时反向。这样目录表 `configuration_json` 列里存的是对外 JSON 形态。

`Collection::reconcile_schema_for_read` 是读路径的自愈：有 schema 就用它反推 config，没有 schema 就从 config 生成 schema。这保证无论集合是老版本只写了 configuration_json，还是新版本两者都写，查询方拿到的是一致的（config, schema）对。

### 建集合计划里的产物

`rust/frontend-core/src/collection_ops.rs` 里 `CreateCollectionPlan` 带四个字段：`collection_id`、`segments`、`configuration`、`schema`。`plan_create_collection` 先校验用户的向量索引类型是不是执行器支持的类型（本地执行器不支持 Spann 就报 `SpannNotImplemented`），再调和 schema，再根据 schema 是否启用 spann/量化决定向量段用 `HnswDistributed` 还是 `Spann`/`QuantizedSpann`，最后产出三段（分布式：向量段 + `BlockfileMetadata` + `BlockfileRecord`）或两段（本地：向量段 + `Sqlite`）。

### 更新配置的形状

`UpdateCollectionConfiguration` 是对外的更新请求，三个可选字段：`hnsw`、`spann`、`embedding_function`；`InternalUpdateCollectionConfiguration` 把前两者收成 `vector_index: Option<UpdateVectorIndexConfiguration>`。`Schema::apply_update_configuration` 明确拒绝 HNSW 更新，只允许 spann 的 `search_nprobe`、`ef_search` 和 embedding function 落到 defaults 与 `#embedding` 键上。差距很关键：创建可以定 HNSW 的全部参数，更新却不能改它。

把两种更新的形状并排看更清楚：创建时的 `UpdateVectorIndexConfiguration` 是个枚举（`Hnsw(Option<UpdateHnswConfiguration>)` 或 `Spann(Option<UpdateSpannConfiguration>)`），走 `TryFrom<UpdateCollectionConfiguration>` 时若 hnsw 与 spann 同时给出就报 `MultipleVectorIndexConfigurations`。更新配置里 HNSW 那一支虽然存在，但真正落到 Schema 时会被拒绝——结构是通用的，执行是有选择地支持。这个"能表达但不支持"的差距，正是读代码时容易看漏的一层。

## 怎么实现的

### 从 HTTP 请求到目录写入

前端 `rust/frontend/src/server.rs` 的 `create_collection` 处理 POST：先把 `payload.configuration` 经 `InternalCollectionConfiguration::try_from_config` 转成内部形态（没给就用 `CollectionConfiguration::default()`，但仍按 `default_knn_index` 走一次折算），再构造 `CreateCollectionRequest::try_new` 交给前端门面。门面走到 `plan_create_collection` 调和 schema 与 config、决定段类型，最后把 `configuration`、`schema` 一起交给 `SysDb::create_collection` 写进目录。

<figure class="wiki-viz" data-viz="chroma-schema-trace" data-kind="trace-path" data-title="Schema 的一次实际轨迹"></figure>

### 建集合时怎么选段类型

`plan_create_collection` 的选择有两级。第一级是"执行器支持什么"：`supported_segment_types` 给分布式执行器返回 `HnswDistributed`、`Spann`、`QuantizedSpann`、`BlockfileRecord`、`BlockfileMetadata`，给本地执行器返回 `HnswLocalMemory`、`HnswLocalPersisted`、`Sqlite`；用户的配置若指向执行器不支持的索引，当场报错。第二级是"schema 里启用哪种"：调和后的 schema 若 `get_internal_spann_config().is_some()`，向量段就用 Spann（量化开启时 `QuantizedSpann`），否则用 HNSW。本地执行器若 schema 启用了 sparse index 会被拒绝——本地不支持稀疏索引。

### 查询时怎么取回距离

worker 的 `distributed_spann.rs`、`quantized_spann.rs`、`distributed_hnsw.rs` 在建段时都要从集合 schema 取配置。SPANN 路径调 `schema.get_spann_config()`，它返回的二元组里 `space` 来自 `VectorIndexConfig.space`——这就是距离空间。HNSW 路径调 `get_internal_hnsw_config_with_legacy_fallback`，先读 schema 里的内部 HNSW 配置；若 schema 缺失，就回退到段的 legacy metadata。两条路径都证明同一件事：查询用的距离与索引参数，源头是建集合时存进目录的 Schema。

### 配置与 schema 冲突的处理

`reconcile_schema_and_config` 的前置检查让"两份都非默认"直接失败，不去猜谁覆盖谁。这是有意的严格：如果用户既写了完整的 Schema 又写了完整的 CollectionConfiguration，两者可能指向不同的距离空间与索引参数，合并出的结果会难以预测——不如当场报错让用户改。代码注释里写得很明白：both non-default 的情况在更早的校验阶段就拒绝了。

### 更新路径的局限

`Schema::apply_update_configuration` 只改 spann 的两个查询参数和 embedding function，HNSW 更新返回 `SchemaError::InvalidConfigurationUpdate`。`SysDb::update_collection` 接收 `InternalUpdateCollectionConfiguration`，目录层按这个结构更新集合记录。也就是说，HNSW 集合建好之后其构造参数（ef_construction、M、space 等）不再改动；要换 HNSW 参数只能重建集合——这是理解配置生命周期的关键边界。

<figure class="wiki-viz" data-viz="chroma-schema-segments" data-kind="array-segments" data-title="Schema 的分段布局"></figure>

## 一次操作里数据怎么变

把"建一个 SPANN 集合"从头走一遍：

1. **客户端提交**：用户传 `CollectionConfiguration { spann: Some(...), embedding_function: Some(...) }` 与可选的 schema。
2. **前端折算**：`InternalCollectionConfiguration::try_from_config` 得到 `vector_index: VectorIndexConfiguration::Spann(...)`；同时按 `default_knn_index` 校验。
3. **调和 schema**：`plan_create_collection` 在 `enable_schema` 为真时调 `Schema::reconcile_schema_and_config`——用户只给了 config，schema 是默认，于是 config 转成 schema，`defaults.float_list.vector_index` 里带上 spann 配置与 `space`。
4. **选段**：调和后的 schema 里 `get_internal_spann_config().is_some()` 为真，向量段选 `Spann`（若租户开关 `enable_quantization` 为真则选 `QuantizedSpann`），另配元数据段与记录段。
5. **写目录**：`SysDb::create_collection` 收到 `configuration` 与 `schema`，写进集合记录——`configuration_json` 列存对外 JSON，`schema` 列存 schema 的序列化形态。
6. **查询回读**：worker 建段时 `schema.get_spann_config()` 从 `keys[#embedding]` 或 `defaults` 取出 spann 参数与 `space`，用这个距离空间构造检索器。

每一步都围绕同一份 schema 打转：第 3 步生成的 schema 既是第 4 步选段的依据，又是第 5 步写进目录的内容，还是第 6 步查询取配置的来源。configuration 在第 2 步折算后主要用于写目录与兼容老接口，实际驱动查询的是 schema。

想象一下如果第 3 步没做调和：用户传的 config 说用余弦距离，schema 却保持默认（默认空间可能不同），第 4 步选段和第 6 步取距离就会各读一份——结果检索排序和用户意图不符。调和把两份合并成唯一真相，这正是它在流程里不可省的原因。

再看更新：建完之后用户调用 update 改 spann 的 `search_nprobe`，`Schema::apply_update_configuration` 把新值写进 defaults 与 `#embedding` 键的 spann 配置，目录里的 schema 随之更新；下次建段时 `get_spann_config()` 读到的就是新值。但 HNSW 集合没有这条更新通道——改 HNSW 参数必须重建集合。这解释了为什么运维脚本 `hnsw_config_repair.rs` 要直接读目录、改配置、再写回：因为标准 update 路径不支持 HNSW。

倒数第二步的合法性也值得强调。第 5 步写目录时 `configuration_json` 列与 `schema` 列都由 serde 序列化：前者走自定义序列化函数，把内部枚举还原成对外的 hnsw/spann 形态；后者直接序列化 Schema 的层级结构。两列写在同一条集合记录里，读路径才有了互相反推的原料。若某一列缺失，`reconcile_schema_for_read` 就用另一列补齐——这是这套双表示设计能容忍老数据的根本原因。

## 关键取舍

**按类型分槽 vs 扁平配置。** Schema 用 `ValueTypes` 按 string/int/float/float_list/sparse_vector/bool 分槽，能表达"每种类型建不同索引"；CollectionConfiguration 用 hnsw/spann/embedding_function 三个字段，简单但表达力弱。两者并存是兼容老客户端的代价，调和逻辑负责收敛。

**严格冲突检查 vs 自动合并。** 两份都非默认就报 `ConfigAndSchemaConflict`，不猜用户意图。代价是需要用户改请求，收益是不会悄悄用错距离空间。

**创建可配 HNSW、更新不可改 HNSW。** `apply_update_configuration` 拒绝 HNSW 更新。这限制了运行时调参，但避免了运行中改索引构造参数导致的索引不一致——要换就重建。

**key 覆盖优先、defaults 兜底。** `get_spann_config` 先查 `#embedding` 键再查 defaults。这允许一个集合里某个字段用特殊距离/索引，其余字段用全局默认，灵活性来自两层结构。

## 边界与常见误解

- **误解：Schema 就是 CollectionConfiguration 换了个名字。** 不。Schema 是按值类型分槽、按 key 覆盖的索引表，CollectionConfiguration 是扁平的 hnsw/spann/embedding_function；两者通过调和函数收敛，但结构完全不同。
- **误解：同时传两份配置会以其中一份为准。** 不。两份都非默认时 `reconcile_schema_and_config` 直接报 `ConfigAndSchemaConflict`，必须先改成只有一份非默认。
- **误解：HNSW 参数建完还能改。** 不。`Schema::apply_update_configuration` 明确拒绝 HNSW 更新，只允许 spann 参数与 embedding function 更新。
- **误解：距离空间存在 CollectionConfiguration 的顶层字段里。** 不。`space` 存在 Schema 的 `VectorIndexConfig` 里（`keys[#embedding].float_list.vector_index.config.space` 或 defaults 同路径），查询时由 `get_spann_config` / `get_internal_hnsw_config` 取回。
- **误解：老集合只有 configuration_json 没有 schema 就不能查。** 不。`Collection::reconcile_schema_for_read` 会从 config 反推出 schema，读路径自愈。
- **误解：Schema 里的 `space` 建完就锁死。** 创建时确实由 config 折算写进 `VectorIndexConfig.space`，但 `Schema::update` 在 embedding function 更新时会同时改 defaults 与 `#embedding` 键里向量索引的 `config.embedding_function`；只有 HNSW 构造参数不可改，embedding function 这条线是可更新的。
- **误解：`VectorIndexType.enabled` 为 false 就等于没这个配置。** 不。`enabled` 与 `config` 是两个字段，关闭索引时参数仍可保留——调和与反推能读懂一份"关着但带参数"的配置。
- **误解：Schema 只影响向量检索，和标量过滤无关。** 不。`ValueTypes` 里的 `string_inverted_index`、`int_inverted_index`、`float_inverted_index`、`bool_inverted_index` 分别给字符串、整数、浮点、布尔字段建倒排索引，`FilterValidationError::IndexingDisabled` 会在过滤字段没开索引时报错。Schema 同时约束向量检索与标量过滤两条查询路径。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/types/src/collection_schema.rs` | `Schema`、`ValueTypes`、`reconcile_schema_and_config`、`get_spann_config` | Schema 结构、调和与查询回读 |
| `rust/types/src/collection_configuration.rs` | `InternalCollectionConfiguration`、`VectorIndexConfiguration`、`try_from_config` | 对外/对内配置转换 |
| `rust/types/src/collection.rs` | `Collection`、`reconcile_schema_for_read` | 集合对象上的双表示与读自愈 |
| `rust/frontend-core/src/collection_ops.rs` | `plan_create_collection`、`CreateCollectionPlan` | 建集合计划与段类型选择 |
| `rust/frontend/src/server.rs` | `create_collection` | HTTP 入口的配置折算 |
| `rust/sysdb/src/sysdb.rs` | `create_collection`、`update_collection` | 目录写入与配置更新 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)
- [HNSW 论文：Efficient and robust approximate nearest neighbor search](https://arxiv.org/abs/1603.09320)

## 与主核 / AI 的关系

与主核 catalog 的表定义类似：Schema 是集合的"字段目录"，规定每列的类型与可用索引，查询端据此选执行路径；区别在于 chroma 把向量距离空间也放进这份目录，让 ANN 检索的选择与 SQL 类型选择共用同一处声明，这正是向量库与普通关系库在模式模型上的核心差别。
