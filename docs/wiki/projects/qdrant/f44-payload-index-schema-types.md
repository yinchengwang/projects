---
project: qdrant
feature: payload-index-schema-types
title: 字段索引总览：PayloadIndexSchema 按类型分派专用结构
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/types.rs
    symbols: [PayloadFieldSchema, PayloadSchemaType, PayloadSchemaParams, expand]
  - path: lib/segment/src/index/payload_config.rs
    symbols: [PayloadIndexType, FullPayloadIndexType, IndexMutability, StorageType]
  - path: lib/segment/src/index/field_index/index_selector.rs
    symbols: [IndexSelector, new_index_with_type, new_index, index_builder]
  - path: lib/segment/src/index/field_index/field_index_base/field_index.rs
    symbols: [FieldIndex]
  - path: lib/segment/src/index/struct_payload_index/mod.rs
    symbols: [StructPayloadIndex, load_from_db, field_indexes]
  - path: lib/segment/src/index/plain_payload_index.rs
    symbols: [PlainPayloadIndex, query_points]
---

# 字段索引总览：PayloadIndexSchema 按类型分派专用结构

## 先讲个场景

给一批论文向量建集合，每条点除了向量还带着 `year`、`title`、`tags`、`location`、`published` 这些 payload。用户按住 `year >= 2020` 再搜相似论文，第一次很慢：没有任何字段索引，过滤只能每条候选点逐个读 payload 再判条件。于是在集合上声明 `year` 为 integer 字段索引、`tags` 为 keyword 字段索引，再查同一条件，速度快了一截。这里发生的事情不是"给整张表建了一个万能索引"，而是**按字段的值类型分别建了不同结构的索引**：整数走 `NumericIndex`，关键字走 `MapIndex`，布尔走 `BoolIndex`，地理坐标走 `GeoIndex`，文本走 `FullTextIndex`。

更微妙的是，同一个 integer 字段可以同时有两张索引：一张用于等值查找的 `IntMapIndex`，一张用于范围比较的 `IntIndex`——这是 `IntegerIndexParams` 的 `lookup` 与 `range` 两个开关。所以"给字段建索引"这句话在 qdrant 里实际是"按声明的 schema 生成一组 `FieldIndex`，每张有各自的文件目录、各自的读写路径"。查询侧看到 `FieldCondition` 时，先按字段路径找到这组索引，再逐个尝试让它们直接吐出候选点或给出基数估计；字段没建索引，就退回逐点校验的 `PlainPayloadIndex` 路径。理解这个分派过程，才能解释"为什么给 `tags` 建了 keyword 索引，`year` 的范围过滤还是慢"。

<figure class="wiki-viz" data-viz="qdrant-payload-schema-type-layers" data-kind="arch-layers" data-title="按字段类型分派到专用索引的分层：schema、selector、FieldIndex"></figure>

## 一句话职责

`PayloadFieldSchema`（含其展开后的 `PayloadSchemaParams`）声明每个 payload 字段的值类型与参数，`IndexSelector` 把类型翻译成一组具体的 `FieldIndex`——数值、关键字、布尔、地理、文本各有专用结构——查询时 `StructPayloadIndex` 按字段路径命中这些索引直接取候选点或估基数，未建索引的字段则由 `PlainPayloadIndex` 逐点校验兜底。

这里的关键词是"分派"与"一组"：前者指类型决定结构，integer 的数值范围查与字符串的前缀查不可能共用一张索引表；后者指一个字段不被限制为单一结构，`IntegerIndexParams` 的 `lookup` 与 `range` 两个开关就让同一个 integer 字段同时拥有 `IntMapIndex` 与 `IntIndex` 两张索引，分别服务等值匹配与范围比较。配置里保存的是 `PayloadFieldSchemaWithIndexType`——用户声明的 schema 加磁盘上实际生成的 `FullPayloadIndexType` 列表，加载时严格核对两者：一致按记录回放，缺文件按 `CreateIfMissing` 重建，种类对不上直接报 `service_error` 而不猜。查询侧 `FieldIndex` 是一个统一枚举，把十一种具体结构收进同一套 `FieldIndexRead` 接口，上层只看到"候选点"与"基数估计"两样产物。

## 机制是什么

### 它解决什么

**第一，把"值类型"翻译成"索引结构"。** payload 是 JSON，字段的值可能是整数、浮点、字符串、布尔、地理坐标、日期、UUID 或全文。`PayloadSchemaType` 枚举把这八类写成标签，`PayloadSchemaParams` 给每类挂上自己的参数（integer 有 `lookup`/`range`，keyword 有 `prefix`，text 有分词器等）。`IndexSelector::new_index` 对每个参数变体生成一个或多个 `FieldIndex`：数值类落到 `NumericIndex`、字符串类落到 `MapIndex`、文本落到 `FullTextIndex`、布尔落到 `BoolIndex`、地理落到 `GeoIndex`。数值的等值查找与范围查找结构不同，于是 integer 可以拆成两张索引并存。

**第二，让查询侧统一面对一个枚举。** `FieldIndex` 是一个枚举，把 `IntIndex`、`IntMapIndex`、`DatetimeIndex`、`FloatIndex`、`KeywordIndex`、`GeoIndex`、`FullTextIndex`、`BoolIndex`、`UuidMapIndex`、`NullIndex`、`Nested` 收进同一个类型，并实现同一套 `FieldIndexRead` 接口（`filter`、`estimate_cardinality`、`condition_checker`、`special_check_condition` 等）。上层 `StructPayloadIndex` 只需遍历字段的索引数组，不必知道底下是 B 树还是倒排表。

**第三，把"声明"与"落盘"分开。** 用户声明的是 `PayloadFieldSchema`，磁盘上实际保存的是 `FullPayloadIndexType`——它的 `index_type` 说明索引种类，`mutability`（`Mutable`/`Immutable`）说明能否继续写入，`storage_type`（`Gridstore` 或 `Mmap`）说明驻留布局。`StructPayloadIndex::load_from_db` 加载时会核对两者：类型一致就按已记录的索引类型打开，缺失则在 `IndexLoadMode::CreateIfMissing` 下重建。

### 它不解决什么

- **不负责距离计算。** 字段索引只筛选点 id，向量打分由 scorer 完成。
- **不负责组合逻辑本身。** `must`/`should`/`must_not` 的布尔组合由 `OptimizedFilter` 完成；字段索引只负责单条 `FieldCondition` 的候选与估计。
- **不保证每个字段只有一张索引。** integer 可同时有 `IntMapIndex` 与 `IntIndex`，nested 字段会把内层索引包一层 `NestedFieldIndexBuilder`。
- **不把全文与数值混成一张表。** 文本走倒排与 BM25，数值走有序键范围，互不共用。
- **不在未建索引的字段上加速。** 那是 `PlainPayloadIndex` 的全扫路径，索引开销为零、成本转嫁给逐点校验。
- **不替用户选参数。** `prefix`、`is_tenant`、`is_principal`、`memory` 这些是用户声明的意图，selector 只是忠实翻译。

### 上下游是谁

- **上游**：集合层的 `create_field_index` 把用户的字段类型写入 `PayloadConfig.indices`；一个字段的 schema 以 `PayloadFieldSchemaWithIndexType` 形式保存（schema + 已生成的 `FullPayloadIndexType` 列表）。
- **中段**：`StructPayloadIndex::load_all_fields` 遍历配置，逐字段调用 `load_from_db`；后者通过 `IndexSelector::new_index_with_type` 或 `new_index` 产出 `FieldIndex` 数组，填进 `field_indexes`。建段时则走 `IndexSelector::index_builder` 产 `FieldIndexBuilder`。
- **下游**：`StructPayloadIndexReadView::query_field` 把 `PrimaryCondition::Condition` 分发给字段索引取候选点；`estimate_field_condition` 拿 `CardinalityEstimation`，`OptimizedFilter::ordered_by_estimations` 据此决定先查哪一侧。

<figure class="wiki-viz" data-viz="qdrant-payload-schema-type-matrix" data-kind="matrix-grid" data-title="字段类型与索引结构适用性矩阵：错配即不加速"></figure>

## 数据结构长什么样

### PayloadFieldSchema：裸类型与带参类型

`PayloadFieldSchema` 有两个变体：`FieldType(PayloadSchemaType)` 存一个裸类型，`FieldParams(PayloadSchemaParams)` 存带参数类型。`expand` 方法把裸类型补上默认参数变成 `PayloadSchemaParams`，所以 `FieldType(Integer)` 与 `FieldParams(Integer 默认参数)` 在 `PartialEq` 下相等。八个参数变体分别是 `Keyword`、`Integer`、`Float`、`Geo`、`Text`、`Bool`、`Datetime`、`Uuid`。

### PayloadIndexType：磁盘上记录的实际种类

`PayloadIndexType` 是序列化的 snake_case 枚举，含 `IntIndex`、`IntMapIndex`、`DatetimeIndex`、`KeywordIndex`、`FloatIndex`、`GeoIndex`、`FullTextIndex`、`BoolIndex`、`UuidIndex`、`UuidMapIndex`、`NullIndex`。注意 `KeywordIndex` 既可能来自 keyword schema 也可能来自裸 keyword；`UuidIndex` 与 `UuidMapIndex` 都映射到 `MapIndex<UuidIntType>`，历史兼容留下两个名字。`FullPayloadIndexType` 把它与 `IndexMutability`、`StorageType` 打包，`StorageType::Mmap` 又带 `ImmutableLayout`（`Mmap` 或 `Heap`）区分冷读与加载进堆。

### FieldIndex：运行时的统一枚举

`FieldIndex` 的每个变体持有一个具体索引实例：`IntIndex(NumericIndex<IntPayloadType,...>)`、`KeywordIndex(MapIndex<str>)`、`GeoIndex(GeoIndex)`、`FullTextIndex(FullTextIndex)`、`BoolIndex(BoolIndex)`、`UuidMapIndex(MapIndex<UuidIntType>)`，还有 `DatetimeIndex`、`FloatIndex`、`IntMapIndex`、`NullIndex` 与 `Nested`。`get_full_index_type` 把变体映射回 `PayloadIndexType`，`inner()` 把带 value-indexer 的包装拆开，`add_point`/`remove_point`/`populate`/`wipe` 等方法在枚举层统一转发。

### 一个 integer 字段的两张索引

`IndexSelector::new_index` 对 `PayloadSchemaParams::Integer` 读 `IntegerIndexParams` 的 `lookup`（默认 true）与 `range`（默认 true）：`lookup` 为真时用 `map_new` 建 `IntMapIndex`，`range` 为真时用 `numeric_new` 建 `IntIndex`，两个 `Option` 串成一个 `Vec<FieldIndex>`。这解释了一个常见困惑：为什么 `Match::Value(整数)` 与 `Range` 在同一个字段上都快——它们命中了不同的索引结构。

### struct 与 plain 两条实现

`StructPayloadIndex` 持有 `payload`、`id_tracker`、`vector_storages`、`field_indexes`、`config`、`path`、`visited_pool`、`storage_type`、`journaled`。`PlainPayloadIndex` 只持有 `condition_checker`、`id_tracker`、`config`、`path` 四样，注释直说"does not really index anything"，用于小段——省去建索引成本，靠每次查询逐点校验换更新速度。

### 索引与段的生命周期绑定

`StorageType::from_appendable` 把段是否可追加翻译成索引的存储意图：可追加段用 `Gridstore`（`MapIndex::new_mutable`、`NumericIndex::new_mutable`），只读段用 mmap（`MapIndex::new_immutable`、`NumericIndex::new_immutable`）。同一份字段 schema 在可写段与只读段上会生成不同的物理实现，但运行时都以 `FieldIndex` 枚举暴露。

### 索引目录按字段路径命名

`index_selector.rs` 末尾的几个辅助函数把"字段路径"翻译成磁盘目录：`map_dir(dir, field)` 生成 `<field>-map`，`numeric_dir` 生成 `<field>-numeric`，`text_dir` 生成 `<field>-text`，`bool_dir` 生成 `<field>-bool`，`null_dir` 生成 `<field>-null`。`field.filename()` 把 JSON 路径拍平成文件名，所以 `a.b.c` 这样的嵌套键和 `a[].b` 这样的数组路径会落在不同目录，不会互相覆盖。这些名字同时被 `new_*` 与 `*_builder` 两条路径使用，是"声明→落盘"一致性的物理保证。

### schema_transition：类型相近不等于可原地换

`StructPayloadIndex::build_index` 并不盲目重建：它用 `schema_transition::classify(prev.schema, new_schema)` 把变化分成 `Identical`、`Compatible(diff)`、`Incompatible` 三类。完全一样返回 `AlreadyBuilt`；只改元数据（`diff.metadata_only()`）也返回 `AlreadyBuilt`，由 `drop_index_if_incompatible` 负责持久化；只是 `on_disk` 翻转（可能带 `enable_hnsw`）则走 `reuse_or_build_index`，把已有文件按新模式重新加载而不是从 payload 全量重建；真正不兼容才返回 `IncompatibleSchema`，要求用户先删索引。`set_indexed` 拿到 `IncompatibleSchema` 会报服务错误："Please drop the index first"。这说明"schema 改了要重建"并非绝对——结构兼容的变化可以复用文件，只有底层结构类型真的变了才重训。

### apply_index 的落盘契约

`PayloadIndex::apply_index` 把新生成的 `Vec<FieldIndex>` 插入 `field_indexes`，并从每个索引的 `get_full_index_type()` 收集类型列表，写进 `PayloadFieldSchemaWithIndexType` 后 `save_config`。源码注释给了明确契约：调用时 `field_index` 数据必须已经落盘，因为这份配置是加载器与 WAL 重放信任的"提交标记"——绝不能让配置列出一个 postings 只在内存里的索引。活段在 `Segment::build_field_index` 的 build 阶段先持久化再调此函数；加载期重建走 `load_from_db`；`SegmentBuilder` 段例外，因为 builder 未 flush 提升前根本不可加载。`drop_index` 则反过来：先从配置与 `field_indexes` 同时移除，再对每个索引调 `wipe()` 清文件，最后 `save_config`——配置与物理索引始终保持同步。

## 怎么实现的

### 第一步：从声明到配置

用户调用建索引 API 时，字段类型以 `PayloadFieldSchema` 进入 `PayloadConfig.indices`。配置里保存的不是裸字符串，而是 `PayloadFieldSchemaWithIndexType`：一份 `schema` 加一组 `types: Vec<FullPayloadIndexType>`。当 `types` 为空（例如旧版本数据或尚未生成索引），加载阶段要根据 `schema` 现场选择并回写；当 `types` 非空，则按记录的种类回放，避免同一段在不同机器上被打开成不同结构。这一步把"用户想要什么"与"磁盘上实际有什么"分开保存，后续所有分派都围绕这两份信息展开。

### 第二步：StructPayloadIndex 启动时遍历字段

`StructPayloadIndex::load_all_fields` 先 `std::mem::take(&mut self.config.indices)` 把配置中的索引表取出来，逐字段调用 `load_from_db`，把返回的 `Vec<FieldIndex>` 插进新的 `field_indexes: IndexesMap`。`load_from_db` 从 `id_tracker` 拿 `deleted_point_bitslice()`，这份位图会传给索引构造器，让索引在重建时跳过已删除点。`is_dirty` 标志汇总各字段是否需要回写 schema，最后若脏就 `save_config`。整个流程按字段独立进行：一个字段索引损坏不会阻止其他字段加载，损坏字段会记 `rebuild` 标记，走到重建分支。

### 第三步：两条打开分支

`load_from_db` 的核心分叉在 `payload_schema.types` 是否为空。为空时调 `IndexSelector::new_index` 按 schema 选结构；非空时调 `new_index_with_type` 按磁盘记录的 `index_type` 回放，并用 `payload_schema.expand()` 核对类型是否一致。nested 字段且 types 为空时直接标记重建，因为不知道按元素建的是哪种内层索引。`selector(&schema)` 把段的 `storage_type`（`Appendable`/`NonAppendable`）与字段的 memory 偏好打包成 `IndexSelector::Appendable { dir }` 或 `IndexSelector::NonAppendable { dir, memory }`，后续所有 `map_new`/`numeric_new`/`geo_new`/`text_new` 都在这个枚举上分派。

### 第四步：new_index_with_type 逐类型回放

`new_index_with_type` 是一个大的 `match (&index_type.index_type, payload_schema.expand().as_ref())`：`(IntIndex, Integer)` 走 `numeric_new` 并包成 `FieldIndex::IntIndex`，同时检查 `params.range == Some(false)` 的不一致并告警；`(IntMapIndex, Integer)` 走 `map_new` 包成 `FieldIndex::IntMapIndex`，检查 `params.lookup == Some(false)`；`(DatetimeIndex, Datetime)`、`(FloatIndex, Float)` 走 `numeric_new`；`(KeywordIndex, Keyword)` 走 `map_new` 并传 `params.prefix`；`(GeoIndex, Geo)` 走 `geo_new`；`(FullTextIndex, Text)` 走 `text_new`；`(BoolIndex, Bool)` 走 `bool_new` 并传 `index_type.mutability`；`(UuidIndex|UuidMapIndex, Uuid)` 都走 `map_new`；`(NullIndex, _)` 走 `new_null_index`。任何其他组合返回 `OperationError::service_error`，报"Schema defines ... but storage is ..."。这条硬错误是数据一致性守卫：schema 与落盘类型对不上时不猜，直接拒绝打开。

### 第五步：new_index 按 schema 现场选结构

`new_index` 是建索引意图的权威映射：`Keyword` → 一个 `KeywordIndex`；`Integer` → 按 `lookup`/`range` 两个开关生成 `IntMapIndex` 与 `IntIndex` 的子集；`Float` → `FloatIndex`；`Geo` → `GeoIndex`；`Text` → `FullTextIndex`；`Bool` → `BoolIndex`；`Datetime` → `DatetimeIndex`；`Uuid` → `UuidMapIndex`。注意这里 integer 分支里如果 `map_new` 或 `numeric_new` 返回 `None`（缺少索引文件且不允许创建），整个字段返回 `None`——两张索引要么都建，要么都不建，避免出现"范围查快、等值查慢"的半残状态。

### 第六步：字符串与 UUID 落到 MapIndex

`map_new` 对 `IndexSelector::NonAppendable { dir, memory }` 调 `MapIndex::new_immutable(&map_dir(dir, field), memory, deleted_points)`，对 `Appendable { dir }` 调 `MapIndex::new_mutable(map_dir(dir, field), create_if_missing, prefix_index)`。前者的只读结构按 `memory` 决定加载进堆还是走 mmap，并按 `deleted_points` 位图跳过删除点；后者的可变结构用 gridstore 存储，`prefix_index` 开关只为 keyword 字段打开，用于前缀匹配的有序键字典。`prefix_index` 在其他调用点一律传 `false`——这是"每种字段只配它需要的能力"的具体体现。

### 第七步：数值与日期落到 NumericIndex

`numeric_new` 的泛型签名是 `fn numeric_new<T: NumericIndexValue, P>(...)`，对只读段调 `NumericIndex::new_immutable(&numeric_dir(dir, field), memory, deleted_points)`，对可追加段调 `NumericIndex::new_mutable(numeric_dir(dir, field), create_if_missing)`。整数、浮点、日期三类 schema 都走这个函数，只是类型参数不同：日期在数值层以时间戳整数存储。于是三者在磁盘上共享同一套有序键 + 直方图 + point-to-values 结构，但以不同的 `FieldIndex` 变体暴露，避免把"日期比较"误写成字符串比较。

### 第八步：文本落到 FullTextIndex

`Text(text_index_params)` 分支调用 `text_new(field, params.clone(), create_if_missing, deleted_points)`，把分词器、停用词、BM25 参数交给全文索引。文本是唯一不走 `map_new`/`numeric_new` 的类型：它需要倒排表、词频和文档长度，结构完全不同。`new_index_with_type` 与 `new_index` 两条路径都指向同一个 `text_new`，所以按磁盘类型回放与按 schema 新建得到同样的索引结构。

### 第九步：布尔与空值索引

`Bool` 分支调 `bool_new(field, create_if_missing, deleted_points, mutability)`，其中 `mutability` 来自 `IndexMutability`——布尔索引在只读段与可写段有不同实现，但都以 `BoolIndex` 包装。这是 `new_index_with_type` 与 `new_index` 的一处差异：后者用 `self.default_mutability()` 而非磁盘记录的 `index_type.mutability`，因为新建索引时按段的存储意图决定。`NullIndex` 分支比较特殊：`(NullIndex, _)` 接受任意 schema 展开，调 `new_null_index` 并传 `total_point_count`——空值索引覆盖全部点，按点 offset 键控，不依赖具体值类型。

### 第十步：建段时走 builder 路径

`IndexSelector::index_builder` 不直接建索引，而是返回 `FieldIndexBuilder` 列表，供后台优化器批量构建。它对 keyword 返回 `KeywordMmapIndex`/`KeywordGridstoreIndex` builder，对 integer 同样按 `lookup`/`range` 返回 map builder 与 numeric builder 两个，对 float/geo/text/bool/datetime/uuid 各自返回对应 builder。可追加段用 `Gridstore` 系列，非追加段用 `Mmap` 系列。`builder.finalize()` 最终产出 `FieldIndex`，与 `new_index*` 路径汇合到同一个枚举。

### 第十一步：nested 包装与删除点处理

`index_builder` 的最后一步把每个 builder 送进 `nested_builder`：若 `payload_schema.nested()` 给出数组键（例如 `offers[]`），则用 `NestedFieldIndexBuilder::new(dir, field, array_key, builder)` 包一层，让索引按数组元素而非整点记录条目；否则原样返回。这里还有一处细节：nested 索引建索引时用 `BitSlice::empty()` 代替 `deleted_points`，因为内层 offset 只分配给存活点元素，构造期不会有已删除 offset。这个处理保证嵌套数组索引不会因段内历史删除而错位。

### 第十二步：枚举统一转发读写

`FieldIndexRead` 的实现（`field_index_read_impl.rs`）对 `filter`、`estimate_cardinality`、`for_each_payload_block`、`condition_checker`、`special_check_condition`、`numeric_index_for`、`facet_index_for` 等方法逐个变体转发。`FullTextIndex` 是几个方法的例外：`value_retriever()` 返回 `None` 让调用方回落到 payload，`score_bm25` 单独走 BM25 路径。上层不必知道这些特例——这就是枚举 + trait 的价值：把"哪种索引能干什么"的差异收敛在一个文件里。

### 第十三步：查询时按字段路径命中

`StructPayloadIndexReadView::query_field` 收到 `PrimaryCondition::Condition(field_condition)` 后，用 `field_condition.key` 在 `field_indexes` 中取索引数组，逐个调 `field_index.filter(field_condition)`，用 `find_map(...transpose())` 拿第一个能服务的索引吐出的点迭代器。没有这个字段的索引就返回 `None`，调用方退回全扫。`estimate_field_condition` 同理：先 `JsonPath::extend_or_new(nested_path, &condition.key)` 拼出嵌套字段全路径，再逐个索引 `estimate_cardinality`。两者共同构成"先估后取"的入口。

### 第十四步：未建索引字段的兜底

`PlainPayloadIndex::query_points` 从 `id_tracker.point_mappings().iter_internal_visible()` 拿全部可见点，逐个过 `filter_context.check(*id)`；`PlainFilterContext::check` 转给 `SimpleConditionChecker::check(point_id, filter)`。`estimate_cardinality` 返回 `min=0, exp=available/2, max=available` 的未知估计，`materialization_cost` 返回全部点数。这解释了为什么无索引过滤在数据量上涨时几乎线性变慢：每个候选点都要读 payload 并判一次条件，索引侧没有任何捷径。

### 第十五步：索引错配与重建

`load_from_db` 里如果 `new_index_with_type` 报错或结构缺失，`rebuild` 标记为真，字段会走 `build_detached_field_indexes` 重新构建；`is_dirty` 则让新生成的 `FullPayloadIndexType` 回写配置。类型不匹配本身是硬错误（上文的 `service_error`），但"索引文件不存在"不是——`create_if_missing` 为真时现场建一个新的。这条区分保证数据损坏不被静默吞掉，同时允许正常的新字段初始化。

### 第十六步：驻留布局随段切换

同一字段在可追加段用 `Gridstore`（`*GridstoreIndex` builder），在只读段用 `Mmap`（`*MmapIndex` builder）；`FullPayloadIndexType.storage_type` 记录结果，`ImmutableLayout::Mmap` 意味着读直连 mmap 文件、`Heap` 意味着打开时加载进堆。`StorageType::immutable_memory` 把字段 schema 的 `Memory` 偏好折算成实际打开方式：`Cold` 在 mmap 布局下保持冷读，`Pinned` 在堆布局下加载。于是"给索引选内存还是磁盘"是 schema 参数与段类型共同决定的结果，而非单一开关。

### 第十七步：运行时索引类型回写成落盘种类

`FieldIndex::get_full_index_type` 是反向映射：`IntIndex` → `PayloadIndexType::IntIndex`、`KeywordIndex` → `KeywordIndex`、`GeoIndex` → `GeoIndex`、`FullTextIndex` → `FullTextIndex`、`BoolIndex` → `BoolIndex`、`UuidMapIndex` → `UuidMapIndex`，依此类推。`StructPayloadIndex::apply_index` 收集每个索引的 `get_full_index_type()` 组成 `Vec<FullPayloadIndexType>`，写进 `PayloadFieldSchemaWithIndexType.types`。这一步把"运行时用的是哪个枚举变体"翻译成"磁盘上记录哪种索引"，让下次加载能走 `new_index_with_type` 精确回放。没有这个回写，重启后只能重新按 schema 猜，可能与建索引时选的结构不一致。

### 第十八步：可变性维度独立于驻留布局

`FullPayloadIndexType` 同时带 `mutability: IndexMutability` 与 `storage_type: StorageType`——这是两个正交维度。`IndexMutability::Mutable` 表示支持增删改，`Immutable` 表示只支持删除。`bool_new` 在 `new_index_with_type` 里显式传 `index_type.mutability`（按磁盘记录），在 `new_index` 里传 `self.default_mutability()`（按段的存储意图）。布尔索引因此有 mutable/immutable/mmap 三套实现，但都包成 `BoolIndex` 暴露。理解这点就不会把"索引放在磁盘"误当成"索引不可写"——驻留与可变性是两件事，组合后才有具体实现类。

### 第十九步：prefix_index 只给 keyword 打开

`map_new` 的 `prefix_index: bool` 参数在 keyword 分支传 `params.prefix.unwrap_or_default()`，在其他所有分支（IntMap、Uuid、UuidMap）都传 `false`。源码注释明确："prefix_index enables the sorted key dictionary for prefix matching; only meaningful for the keyword (string-keyed) index"。immutable 分支通过前缀索引文件是否存在来探测支持，mutable 分支则在 `MapIndex::new_mutable` 时按参数建字典。这是"每种字段只配它需要的能力"的又一处体现：给整数索引开前缀字典毫无意义，selector 在分派时就把这个能力收窄到 keyword 一支。

### 第二十步：字段索引与向量索引共享一条查询链

`StructPayloadIndexReadView::query_field` 产出的候选点不是终点：它交给 `OptimizedFilter` 做剩余条件校验，最终的点集再交给向量 scorer 打分。字段索引（`FieldIndex`）与向量索引（`VectorIndexEnum::Plain` / `Hnsw`）是两条独立的索引链，只在"候选点集合"这一层汇合。payload 索引能收窄参与打分的点，但不能改变打分本身；反过来，向量索引的 HNSW 图遍历也通过 `ScorerFilters` 借用过滤结果跳过不合格点。两条链的分工是 qdrant 查询执行的核心结构：先由 payload 索引与过滤逻辑定"哪些点有资格"，再由向量索引与 scorer 定"这些点里谁最近"。

### 第二十一步：字段索引的冷读与批量预取

`ConditionCheckerEnum::reads_cold_index` 决定校验路径：对 `Geo*`、`Numeric*`、`Map*` 的 RoMmap（冷磁盘）变体返回 `index().is_cold()`，对 bool、null、full-text、plain 恒为 false。`OptimizedFilter::into_matches` 据此分叉——冷索引走 `collect_matches` 按 `CHECK_BATCH_SIZE=1024` 分批 `check_batched`，让每批的磁盘读能重叠预取；非冷索引走惰性 `ids.filter(check_infallible)` 逐点判。这意味着同一个 keyword 字段索引，在 `memory=cold` 时按批读、在 `memory=pinned` 时逐点读，走的是 `MapStrRoMmap` 与 `MapStrWritable` 两个不同变体，但 `FieldIndex::KeywordIndex` 这一层对外不变。分派、驻留与查询路径在这里收束：selector 决定生成哪种结构，schema 的 memory 参数决定冷/热，`reads_cold_index` 决定批量还是惰性。

### 第二十二步：从配置回写看一致性闭环

把整个生命周期连起来看：`set_indexed` 写 schema → `build_index` 用 `classify` 判断能否复用 → `build_field_indexes` 经 `index_builder` 产出 builder → `finalize()` 得到 `FieldIndex` → `apply_index` 收集 `get_full_index_type()` 写回 `types` 并 `save_config`。下次打开走 `load_all_fields` → `load_from_db` → `types` 非空就 `new_index_with_type` 回放、为空就 `new_index` 现场选。配置里的 `types` 是这条闭环的"记忆"：它让重启后打开的索引结构与建索引时一致，避免"这次建的是 Map、下次打开猜成 Numeric"的错配。所有围绕 `PayloadIndexSchema` 的分派逻辑，最终都是为了维护这份 schema 与落盘类型的一致性——这也解释了为什么类型对不上时宁可报 `service_error` 也不猜。

### 第二十三步：从 plain 段切换时 schema 如何迁移

小段用 `PlainPayloadIndex` 时不生成任何 `FieldIndex`，但它的 `set_indexed` 仍把字段 schema 写进 `PayloadConfig`。当段优化器把小段换成 struct 段，`StructPayloadIndex::open` 读到这份配置，`load_all_fields` 逐字段发现 `types` 为空，就走 `new_index` 按 schema 现场建索引。这就是 schema 在两种实现之间的迁移路径：plain 段记下"用户想要什么"，struct 段负责"把它变成真实结构"。反过来 `drop_index` 在两个实现里都从配置移除 schema，struct 段还额外对每个索引调 `wipe()` 清文件。理解这条迁移，就能回答"为什么在 plain 段上声明索引查询没立刻变快"——结构生成被推迟到段换型那一刻，而 schema 只是提前记好意图。

<figure class="wiki-viz" data-viz="qdrant-payload-schema-filter-fork" data-kind="flow-chart" data-title="查询带条件时有索引走候选位图、无索引走全扫的分叉"></figure>

## 一次操作里数据怎么变

### 声明一个新字段索引

用户给 `tags` 声明 keyword schema → 配置里多一条 `PayloadFieldSchemaWithIndexType`（此时 types 可能为空）→ 段加载或后台优化触发 `new_index` → `map_new` 在 `map_dir(dir, field)` 下建 `MapIndex` → `builder.finalize()` 得到 `FieldIndex::KeywordIndex` → `get_full_index_type` 反填 `types` → 配置回写。此后 `Match::Value("tag")` 可以从 `MapIndex` 直接取候选点，而不再逐点读 payload。

### 一次带过滤的查询

请求带着 `Filter` 到 `StructPayloadIndexReadView::optimize_filter` → 每个条件先 `estimate_field_condition` 得到 `CardinalityEstimation` → `OptimizedFilter::ordered_by_estimations` 用 `passing = exp/total` 比较 must 侧与 should 侧谁更能淘汰点 → 主条件经 `query_field` 从字段索引取候选点 → 其余条件用 `ConditionCheckerEnum` 逐点或批量校验 → 命中集合交给向量 scorer 打分。字段索引在这里贡献的是"候选集合"和"估计值"两样东西。

### integer 字段从 lookup-only 改成 lookup+range

原 `IntegerIndexParams` 只有 `lookup=true, range=false`，`new_index` 只生成 `IntMapIndex`；改成 `range=true` 后，重建时多生成一个 `IntIndex`（含 `Histogram` 与有序键存储）。等值查询仍走原 `IntMapIndex`，范围查询开始走 `IntIndex`。这个变化要经过段的重建才落地：旧段文件里没有 `IntIndex` 的数据，配置改了不会凭空补出直方图。

### 段从可写变只读

索引优化把 appendable 段换成 non-appendable 段：`MapIndex::new_mutable` 管理的 gridstore 被刷成 mmap 文件，加载路径切到 `MapIndex::new_immutable(..., deleted_points, ...)`；`NumericIndex`、`GeoIndex`、`BoolIndex`、`FullTextIndex` 同样有 mutable → immutable/on-disk 两种实现。字段 schema 不变，`FieldIndex` 变体不变，变的是文件布局与 `FullPayloadIndexType.storage_type`。

### 索引建到一半被取消

`IndexSelector` 的 `Appendable` 分支在 `map_new` 里传 `create_if_missing`，可写段在首次声明字段时可以现场建出空索引；`NonAppendable` 分支则只读已有文件，`create_if_missing` 对它无效。这带来一个实际差异：往可写段加一个新字段索引，索引立刻存在并随后续 upsert 增量维护；而只读段上的字段如果 `types` 指向的文件不存在，`load_from_db` 会记 `rebuild`，走后台构建后再替换。理解这个差异，才能解释"为什么刚给老集合加索引时查询没立刻变快"——它取决于段当前是 appendable 还是已经固化成只读。

### 删除点如何进入索引

`load_from_db` 从 `id_tracker.deleted_point_bitslice()` 取回段内已删除点的位图，传给 `map_new`/`numeric_new`/`geo_new`/`text_new` 的 immutable 分支。只读索引重建时按这份位图跳过 tombstone 点，避免"查到已删点再回 id_tracker 过滤"的二次开销；可追加索引则在每次 `remove_point` 时增量维护。`PlainPayloadIndex` 没有这份位图参数，它靠 `iter_internal_visible()` 在枚举时直接跳过删除点——两条路径对"已删点"的处理时机不同，但结果一致。

## 关键取舍

**专用结构 vs 通用表。** 每种值类型有自己的索引结构，能针对类型做最优编码（整数的有序键 + 直方图、文本的倒排 + 词频、布尔的位图）；放弃的是统一实现的简洁——`FieldIndex` 枚举有十一个变体，`FieldIndexRead` 每个方法都要逐个转发，`FullTextIndex` 还有若干例外。

**一个字段多张索引 vs 单张。** `Integer` 用 `lookup`/`range` 拆成 map 与 numeric 两张，等值查走哈希/字典、范围查走有序键，两种负载互不拖累；代价是磁盘占用翻倍、更新时两张索引都要维护，且配置里要多存一个 `FullPayloadIndexType`。

**严格类型核对 vs 容错回放。** `new_index_with_type` 遇到 schema 与 `index_type` 不一致直接 `service_error`，不悄悄按另一边猜；这避免索引被错误结构打开导致结果静默错误，代价是存储损坏时该字段必须重建。

**小段 plain vs 建索引。** `PlainPayloadIndex` 不为小段建任何索引，更新零开销；代价是查询逐点扫。段变大后要靠优化器把它换成带索引的结构，这段转换期内的查询成本由段大小决定。

## 边界与常见误解

- **以为 `PayloadIndexSchema` 是一张具体的索引表。** 不是。它是字段名到 `PayloadFieldSchema` 的声明，`IndexSelector` 才把它翻译成一个或多个 `FieldIndex`。
- **以为一个字段只建一张索引。** integer 同时有 `lookup`（`IntMapIndex`）与 `range`（`IntIndex`）两张；UUID 还有历史名 `UuidIndex`/`UuidMapIndex` 指向同一实现。
- **以为 keyword 索引能加速 `range`。** 不能。keyword 落到 `MapIndex`，范围条件由 `NumericIndex` 服务；`new_index_with_type` 里类型对不上会直接报错。
- **以为 text 索引能当 keyword 精确匹配用。** 不。文本走 `FullTextIndex` 的倒排与 BM25，`value_retriever()` 返回 `None`，精确取值要回落 payload。
- **以为 schema 改了查询立刻变快。** 不。schema 只影响之后生成的 `FieldIndex`；已有段要经重建换索引结构，改配置不会凭空造出直方图。
- **以为 `PlainPayloadIndex` 完全没有配置。** 它有 `PayloadConfig`，会记录 `indexed_fields` 与索引类型，但 `query_points` 仍逐点校验；记录只是让 schema 在段换型时能迁移。
- **以为所有字段类型都能设 `memory`。** `PayloadSchemaParams::memory_placement` 统一读取八类的 `memory`/`on_disk`，但 Bool 索引等实现还有自己的 `IndexMutability` 维度，驻留与可变性是两件事。
- **以为 nested 索引按整点记录。** 不。`nested_builder` 按数组元素建内层索引，构造期用空 `BitSlice` 传 `deleted_points`，因为元素 offset 只分配给存活点。
- **以为 schema 改了一定要全量重建。** 不。`schema_transition::classify` 区分 `Identical`/`Compatible`/`Incompatible`，元数据变化与 `on_disk` 翻转都能复用文件，只有真正不兼容才要求删索引重建。
- **以为配置写入时索引可以还在内存里。** 不。`apply_index` 的契约要求索引数据先落盘，配置是加载器与 WAL 重放信任的提交标记；若配置列出只在内存里的 postings，恢复后会读到幽灵索引。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/types.rs` | `PayloadFieldSchema` / `PayloadSchemaParams` / `expand` | 字段类型声明与裸类型展开 |
| `lib/segment/src/index/payload_config.rs` | `PayloadIndexType` / `FullPayloadIndexType` / `IndexMutability` / `StorageType` | 落盘索引种类、可变性与驻留布局 |
| `lib/segment/src/index/field_index/index_selector.rs` | `IndexSelector` / `new_index_with_type` / `new_index` / `index_builder` | 类型到结构的分派中心 |
| `lib/segment/src/index/field_index/field_index_base/field_index.rs` | `FieldIndex` | 索引实例统一枚举 |
| `lib/segment/src/index/struct_payload_index/mod.rs` | `StructPayloadIndex` / `load_from_db` / `field_indexes` | 加载、回放与查询入口 |
| `lib/segment/src/index/plain_payload_index.rs` | `PlainPayloadIndex` / `query_points` | 无索引字段的逐点兜底 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`types.rs`、`payload_config.rs`、`index_selector.rs` 的直接出处。
- [Qdrant 过滤与索引文档](https://qdrant.tech/documentation/concepts/indexing/)：各 payload 字段索引类型的用户侧说明。

## 与主核 / AI 的关系

主核（`engine/db/`）若要给 agent 的长期记忆按属性检索，这一页给出四条可迁移经验。

1. **类型决定结构。** 不要做"万能属性索引"，按值类型分派：数值用有序键、标签用哈希/字典、文本用倒排，让每种负载走自己的结构。
2. **声明与落盘分离。** schema 记录用户意图，实际索引种类单独记录并在回放时严格核对；不一致时报错重建，而不是猜一个结构静默错下去。
3. **复合类型可拆多索引。** 一个字段的等值查与范围查可以各建一份，像 integer 的 `lookup`/`range` 那样按负载分开。
4. **保留无索引兜底。** 小数据集直接逐点校验省去建索引成本，并设置随规模切换结构的明确时机，而不是一开始就把所有字段都建满。
