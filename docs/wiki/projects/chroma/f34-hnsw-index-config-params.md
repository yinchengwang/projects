---
project: chroma
feature: hnsw-index-config-params
title: HnswIndexConfig 参数三件套：图密度、构建宽度与搜索宽度
page_type: feature
schema_version: 2
refs:
  - path: rust/index/src/hnsw.rs
    symbols: [HnswIndexConfig, HnswIndexConfigError, new_ephemeral, new_persistent, DEFAULT_MAX_ELEMENTS, init, validate_vector]
  - path: rust/types/src/collection_schema.rs
    symbols: [HnswIndexConfig, merge_hnsw_configs, is_hnsw_config_default, get_internal_hnsw_config_with_legacy_fallback]
  - path: rust/types/src/hnsw_configuration.rs
    symbols: [InternalHnswConfiguration, HnswConfiguration, UpdateHnswConfiguration, default_m, default_construction_ef, default_search_ef, from_legacy_segment_metadata]
  - path: rust/index/src/hnsw_provider.rs
    symbols: [HnswIndexProvider, create, fork, open, HnswIndexRef]
  - path: rust/segment/src/distributed_hnsw.rs
    symbols: [DistributedHNSWSegmentWriter, from_segment, apply_materialized_log_chunk]
  - path: rust/cli/src/hnsw_config_repair.rs
    symbols: [HnswConfigRepairArgs, repair, run]
---

# HnswIndexConfig 参数三件套：图密度、构建宽度与搜索宽度

## 先讲个场景

你在 chroma 里建集合时写了一句配置：`hnsw:space=cosine, max_neighbors=16, ef_construction=100, ef_search=100`。跑了一阵，召回率不够，你想把 `ef_search` 提到 200 试试。你改了集合配置，重新查询，发现效果没变——或者变了，但你不确定是哪里生效的。于是你去源码里找"参数是怎么传给 hnswlib 的"。

然后你撞上一个很有意思的事实：**仓里有两个同名结构体都叫 `HnswIndexConfig`。**

一个在 `rust/index/src/hnsw.rs`，是 hnswlib 的内部配置，六个字段：`max_elements`、`m`、`ef_construction`、`ef_search`、`random_seed`、`persist_path`。另一个在 `rust/types/src/collection_schema.rs`，是对外集合配置的一部分，七个字段全是 `Option`：`ef_construction`、`max_neighbors`、`ef_search`、`num_threads`、`batch_size`、`sync_threshold`、`resize_factor`。前者有 `m` 和 `random_seed`，后者没有；后者有 `max_neighbors` 和 `resize_factor`，前者没有。

你在文档里看到的"HNSW 参数三件套 m / ef_construction / ef_search"，其实是内部结构的叫法；用户侧把 `m` 写成 `max_neighbors`，而且根本没有 `random_seed` 这个旋钮。这两个结构之间隔着一次显式转换。

第二个卡点是"哪几个参数改了要重建索引"。直觉上三个都影响图，改了都得重建。但源码里 `HnswIndexProvider::open` 只接 `ef_search` 一个参数，`create` 才接 `m`、`ef_construction`、`ef_search` 三个。这说明 `ef_search` 是搜索期参数，加载旧图时就能改；`m` 与 `ef_construction` 是建图期参数，已经烘进图的结构里，换值必须重新建图。

第三个卡点是默认值。`default_m()` 返回 16、`default_construction_ef()` 返回 100、`default_search_ef()` 返回 100，但用户配置里这些字段都是 `Option`——`None` 意味着"用默认"。`InternalHnswConfiguration::default()` 干脆是 `serde_json::from_str("{}").unwrap()`，空 JSON 解出全套默认值。

这一页要把这套双层配置讲清：两个同名结构各自管什么、默认值从哪来、老集合的 `hnsw:*` metadata 怎么回退、参数怎么流到 hnswlib、以及为什么"换组参数就要重建索引"这句话只对两个字段成立。

## 一句话职责

`HnswIndexConfig` 在 chroma 里有两个：对外那一个（`rust/types/src/collection_schema.rs`）以 `Option<usize>` 声明 `max_neighbors` / `ef_construction` / `ef_search` 等可调项并做范围校验；对内那一个（`rust/index/src/hnsw.rs`）把它们翻译成 hnswlib 能吃的具体值 `m` / `ef_construction` / `ef_search` / `random_seed` / `max_elements` / `persist_path`，供 `HnswIndex::init` 建图；其中只有 `ef_search` 在加载已有图时还能改，`m` 与 `ef_construction` 一旦烘进图结构就必须重建。

## 机制是什么

### 它解决什么

**一、把用户的"部分覆盖"变成 hnswlib 的"全值配置"。** 用户建集合时可能只写 `max_neighbors=32`，其余留空。对外的 `HnswIndexConfig` 七个字段全是 `Option`，`#[validate(range(...))]` 只在字段有值时校验。`From<(Option<&Space>, Option<&HnswIndexConfig>)> for InternalHnswConfiguration` 这一步逐个 `if let Some(...)` 覆盖默认值，最终产出一个所有字段都有具体值的 `InternalHnswConfiguration`。这一步是"配置归一化"：下游不再需要判断 `Option`。

**二、把建图参数和搜索参数分开传。** `HnswIndexProvider::create(m, ef_construction, ef_search, ...)` 接三个参数，`new_ephemeral(m, ef_construction, ef_search)` 造内部配置，`HnswIndex::init` 把 `m` / `ef_construction` / `ef_search` / `random_seed` 一起交给 `hnswlib::HnswIndex::init`。而 `HnswIndexProvider::open` 与 `fork` 只接 `ef_search`，因为图的邻接表在建图时已按 `m` 定死、搜寻候选池 `ef_construction` 也早已用完；加载时唯一还能调的是搜索期的 `ef_search`。

**三、让老集合的 metadata 仍能生效。** chroma 早期把 HNSW 参数写进 segment 的 metadata，键名是 `hnsw:space` / `hnsw:construction_ef` / `hnsw:search_ef` / `hnsw:M` / `hnsw:num_threads` 等。`InternalHnswConfiguration::from_legacy_segment_metadata` 先把 metadata 里所有 `hnsw:` 开头的键过滤出来，序列化成 JSON 再按一个内部结构反序列化——注意字段名与对外配置不同（`hnsw:M` 对 `m`、`hnsw:construction_ef` 对 `construction_ef`）。`get_internal_hnsw_config_with_legacy_fallback` 的收口规则是：当新配置等于默认值、而老配置不等于默认值时，用老配置；否则用新配置。

**四、把参数合法性校验收在配置层。** 三个核心参数的 ranges 一致地写在对内与对外结构上：`ef_construction` / `ef_search` 是 1..=4096，`max_neighbors`（对外）/ `m`（对内）是 2..=128。`#[serde(deny_unknown_fields)]` 让未知字段直接反序列化失败。`UpdateHnswConfiguration` 另有四个字段但没有 `ef_construction`——更新路径不允许改构建期参数，这是类型层面的"改了要重建"约束。

### 它不解决什么

**不提供 `random_seed` 的用户配置入口。** 内部 `HnswIndexConfig` 有 `random_seed`，但 `new_ephemeral` 与 `new_persistent` 都把它钉成 0；对外的 `HnswIndexConfig` 与 `HnswConfiguration` 都没有这个字段。想换随机种子只能改代码。

**不做参数热更新。** `UpdateHnswConfiguration` 允许改 `ef_search`、`max_neighbors`、`num_threads`、`resize_factor`、`sync_threshold`、`batch_size`，但没有触发重建的逻辑。改 `max_neighbors` 在配置里能过校验，可已经建好的图不会因此改变——要走重建（例如 compaction）才生效。

**不决定小段是否建图。** `DEFAULT_MAX_ELEMENTS = 100` 是内部配置的初始容量，不是"小于 100 条不建图"的开关。容量不足时 `resize(capacity*2)` 翻倍，注释说明设小值是为了减少 S3 拉取字节数。

**不直接计算召回率或延迟。** 三件套对图密度与搜索宽度的影响是算法层面的，chroma 仓里没有根据参数估算指标的公式；要做取舍只能靠基准测试。

### 上下游是谁

- **上游**：集合创建/更新请求里的 `CollectionConfiguration` → `Schema` → `get_internal_hnsw_config_with_legacy_fallback`；也有一条直接从 segment metadata 走 `from_legacy_segment_metadata` 的老路径。
- **中间**：`InternalHnswConfiguration` 的八个字段（space、ef_construction、ef_search、max_neighbors、num_threads、resize_factor、sync_threshold、batch_size）。
- **下游**：`DistributedHNSWSegmentWriter::from_segment` 取出 `max_neighbors` / `ef_construction` / `ef_search` / `space`，调 `HnswIndexProvider::create` 或 `fork`；后者再调 `new_ephemeral` 与 `HnswIndex::init`。

## 数据结构长什么样

### 两个同名结构：字段逐个对照

内部结构（`rust/index/src/hnsw.rs`）：

```
pub struct HnswIndexConfig {
    pub max_elements: usize,
    pub m: usize,
    pub ef_construction: usize,
    pub ef_search: usize,
    pub random_seed: usize,
    pub persist_path: Option<String>,
}
```

六个字段，全部具体值。`new_ephemeral(m, ef_construction, ef_search)` 把 `max_elements` 设为 `DEFAULT_MAX_ELEMENTS`、`random_seed` 设为 0、`persist_path` 设为 `None`；`new_persistent` 多接一个 `&Path`，把 `persist_path` 设为 `Some(path.to_string())`，路径不是合法 UTF-8 时返回 `HnswIndexConfigError::MissingConfig("persist_path")`。`HnswIndexConfigError` 只有一个变体，`ChromaError::code()` 映射成 `InvalidArgument`。

对外结构（`rust/types/src/collection_schema.rs`）：

```
pub struct HnswIndexConfig {
    pub ef_construction: Option<usize>,   // 1..=4096
    pub max_neighbors: Option<usize>,     // 2..=128
    pub ef_search: Option<usize>,         // 1..=4096
    pub num_threads: Option<usize>,
    pub batch_size: Option<usize>,        // min 2
    pub sync_threshold: Option<usize>,    // 2..=4096
    pub resize_factor: Option<f64>,       // 1.0..=10.0
}
```

七个字段全是 `Option`，`#[serde(skip_serializing_if = "Option::is_none")]` 让未设置的字段不出现在序列化结果里，`#[serde(deny_unknown_fields)]` 拒绝未知键。这里没有 `m`（叫 `max_neighbors`），没有 `random_seed`，没有 `persist_path`，也没有 `max_elements`。

<figure class="wiki-viz" data-viz="chroma-hic-graph" data-kind="graph-relate" data-title="两个同名 HnswIndexConfig 的持有关系：对外 Option 配置如何经 InternalHnswConfiguration 流到 hnswlib 的建图参数"></figure>

### InternalHnswConfiguration：转换的中转站

```
pub struct InternalHnswConfiguration {
    pub space: Space,                 // 默认 L2
    pub ef_construction: usize,       // 默认 100
    pub ef_search: usize,             // 默认 100
    pub max_neighbors: usize,         // 默认 16
    pub num_threads: usize,           // 默认 available_parallelism()
    pub resize_factor: f64,           // 默认 1.2
    pub sync_threshold: usize,        // 默认 1000
    pub batch_size: usize,            // 默认 100
}
```

八个字段全是具体值。`Default` 实现是 `serde_json::from_str("{}").unwrap()`——空 JSON 靠各字段上的 `#[serde(default = "...")]` 填出全套默认值。`num_threads` 与 `batch_size` 还带 `#[serde(skip_serializing)]`，不参与序列化。

`HnswConfiguration` 是另一个对外形态，`#[cfg_attr(feature = "pyo3", pyo3::pyclass)]` 让它能暴露给 Python；字段仍是 `Option`，但带 `space`。`From<HnswConfiguration> for InternalHnswConfiguration` 逐字段 `unwrap_or(default_*())`，`From<InternalHnswConfiguration> for HnswConfiguration` 则每个字段都包成 `Some`。这两个互转是 Python 客户端与 Rust 内核之间的配置桥梁。

### 三个默认函数与一个空间默认

`default_construction_ef()` = 100，`default_search_ef()` = 100，`default_m()` = 16，`default_space()` = `Space::L2`。`default_num_threads()` 用 `std::thread::available_parallelism()`，拿不到就回退 1；`default_resize_factor()` = 1.2，`default_sync_threshold()` = 1000，`default_batch_size()` = 100。

`Space` 枚举有三个变体，serde 名分别是 `l2` / `cosine` / `ip`（对应 `L2` / `Cosine` / `Ip`）。`DistributedHNSWSegmentWriter::from_segment` 里把 `hnsw_configuration.space.clone().into()` 转成 `DistanceFunction` 传给 provider，所以空间选择也走同一份配置。

### UpdateHnswConfiguration：少了 ef_construction 的更新面

```
pub struct UpdateHnswConfiguration {
    pub ef_search: Option<usize>,
    pub max_neighbors: Option<usize>,
    pub num_threads: Option<usize>,
    pub resize_factor: Option<f64>,
    pub sync_threshold: Option<usize>,
    pub batch_size: Option<usize>,
}
```

对比创建态少了两个字段：`space` 与 `ef_construction`。`ef_construction` 缺席是关键——它只在建图时有用，更新一个已经存在的集合时改它没有意义。但 `max_neighbors` 仍在更新面里，这就产生了一个陷阱：改了能过校验，但对已建的图不生效，要等重建。

<figure class="wiki-viz" data-viz="chroma-hic-diff" data-kind="state-diff" data-title="创建态、更新态与 hnswlib 内部三份配置的字段差异，以及随机种子为何始终为 0"></figure>

### DEFAULT_MAX_ELEMENTS：注释里写明的取舍

```
pub const DEFAULT_MAX_ELEMENTS: usize = 100;
```

上方有四行注释：设小值是为了防止索引膨胀，膨胀会直接增加从 S3 拉取的字节数、抬高查询延迟；代价是 compaction 时有更多数据搬移与分配，但 compaction 是后台操作，可以接受。这条注释把"对象存储优先"的设计取向写在常量旁边，是理解 chroma 为什么不像常规 HNSW 那样给一个大初始容量的关键。

### 配置的两条校验路径：validate 与 serde

三件套的合法性有两层保障。`#[validate(range(...))]` 是 `validator` crate 的派生校验，只在显式调用 `.validate()` 时触发；`#[serde(deny_unknown_fields)]` 是反序列化期的结构校验，字段拼错时 `from_str` 直接报错。两者分工不同：前者管"值对不对"，后者管"键对不对"。

`HnswIndexConfigError` 只有一个变体 `MissingConfig(String)`，映射成 `ErrorCodes::InvalidArgument`。`new_persistent` 里 persist_path 不是合法 UTF-8 时用它，字符串内容是字段名 `"persist_path"`。这个错误类型与对外配置的 `Validate` 派生是两套独立机制——一个在构造内部配置时报错，一个在反序列化用户 DTO 时报错，读者不要混为一谈。

### IndexConfig 与 HnswIndexInitConfig：下传给 hnswlib 的最后一层

`HnswIndex::init` 接两个参数：`index_config: &IndexConfig`（含 dimensionality 与 distance_function）与 `hnsw_config: Option<&HnswIndexConfig>`（含 max_elements / m / ef_construction / ef_search / random_seed / persist_path）。它构造 `hnswlib::HnswIndexInitConfig`，把两组字段拼在一起。`hnsw_config` 为 `None` 时返回 `WrappedHnswInitError::NoConfigProvided`——内部配置不可省略。

这最后一层解释了"三件套"名字的来历：对外七个 Option 字段里，真正决定图结构与搜索行为的只有三个能一路流到 hnswlib——`max_neighbors`→`m`、`ef_construction`、`ef_search`。`num_threads` / `batch_size` / `sync_threshold` / `resize_factor` 是 chroma 自己 compaction 与索引维护用的，不下传到 hnswlib 的建图配置。选型清单把它们笼统称作"参数三件套"，正是按这条下传路径切的。

## 怎么实现的

### 第一步：用户配置进入 Schema，先做字段级合并

`Schema::reconcile_with_defaults(user_schema, knn_index)` 把用户 schema 与 `Schema::new_default(knn_index)` 合并。HNSW 部分走 `merge_hnsw_configs(default_hnsw, user_hnsw)`：两边都有值时逐字段 `user.xxx.or(default.xxx)`——用户的 `Some` 优先，用户的 `None` 回退到默认；一边为 `None` 时直接取另一边。

这个"字段级"合并很重要：用户只写 `max_neighbors=32` 时，其余六个字段仍来自默认 schema，不会被整体覆盖成空。`Schema::merge` 另有 `DefaultsMismatch` 校验——两个 schema 的 defaults 不同就拒绝合并，避免把语义不一致的两套配置拼在一起。

### 第二步：validate 在配置层拦住非法值

`HnswIndexConfig` 上派生了 `Validate`，三个核心字段的 range 与 `InternalHnswConfiguration` / `HnswConfiguration` / `UpdateHnswConfiguration` 一致：邻居数 2..=128，两条 ef 1..=4096。测试 `neighbor_bounds_apply_to_all_configuration_formats` 用 `[0,1,2,128,129]` 五种值分别验证四种配置形态（internal / HnswConfiguration / UpdateHnswConfiguration / HnswIndexConfig）的 `validate()` 结果一致，还额外验证了 legacy metadata 路径 `hnsw:M` 的校验。

`#[serde(deny_unknown_fields)]` 让拼错字段名（比如写成 `m` 而不是 `max_neighbors`）直接反序列化失败，而不是静默忽略。对 agent 生成配置来说这是一条好约束：错误在入口暴露，不会一路传到 hnswlib 才炸。

### 第三步：get_internal_hnsw_config_with_legacy_fallback 收口新旧配置

`Schema::get_internal_hnsw_config_with_legacy_fallback(segment)` 先调 `get_internal_hnsw_config()`。拿到配置就 `validate()`；同时调 `InternalHnswConfiguration::from_legacy_segment_metadata(&segment.metadata)` 解析老 metadata。然后判断：`if config == InternalHnswConfiguration::default() && config != config_from_metadata`，返回老配置；否则返回新配置。拿不到内部配置则返回 `Ok(None)`，由调用方映射成 `MissingHnswConfiguration`。

这条"默认即未设置"的规则让老集合平滑过渡：如果用户在 schema 里什么都没写（得到全默认配置），但 segment metadata 里写着 `hnsw:M=64`，就用 64；如果用户显式写了配置且不等于默认，用户配置优先。

### 第四步：legacy metadata 的解析细节

`from_legacy_segment_metadata` 先 `metadata.clone().into_iter().filter(|(k, _)| k.starts_with("hnsw:"))` 过滤出 HNSW 相关键，再 `serde_json::to_string` 后按 `LegacyMetadataLocalHnswParameters` 反序列化。这个内部结构的字段重命名很具体：`hnsw:space`、`hnsw:construction_ef`、`hnsw:search_ef`、`hnsw:M`、`hnsw:num_threads`、`hnsw:resize_factor`、`hnsw:sync_threshold`、`hnsw:batch_size`。解析完 `params.validate()?` 再返回。

注意 `hnsw:M` 里的 M 是大写——这是历史遗留的键名，不能写成 `hnsw:m`。`#[serde(deny_unknown_fields)]` 在这一层同样生效：metadata 里若有其它 `hnsw:*` 键（比如 `hnsw:foo`）会导致反序列化失败。

### 第五步：从 InternalHnswConfiguration 到 hnswlib

`DistributedHNSWSegmentWriter::from_segment` 取三个字段：`hnsw_configuration.max_neighbors`、`hnsw_configuration.ef_construction`、`hnsw_configuration.ef_search`，调 `hnsw_index_provider.create(&segment.collection, max_neighbors, ef_construction, ef_search, dimensionality as i32, space.into(), &prefix_path)`。

`create` 里 `HnswIndexConfig::new_ephemeral(m, ef_construction, ef_search)` 造出内部配置，`HnswIndex::init(&index_config, Some(&hnsw_config), id)` 把六个字段全部传给 `hnswlib::HnswIndex::init` 的 `HnswIndexInitConfig`：distance_function、dimensionality、max_elements、m、ef_construction、ef_search、random_seed、persist_path。`HnswIndexInitConfig` 要求的这些字段，正好对应内部结构那六个字段加索引配置里的维度与距离函数。

测试 `parameter_defaults` 验证了这条链：默认 `InternalHnswConfiguration` 造出的内部配置，`m` 等于 `default_m()`（16）、`ef_construction` 与 `ef_search` 等于各自的默认函数、`random_seed` 等于 0、`max_elements` 等于 `DEFAULT_MAX_ELEMENTS`；把 `max_neighbors` 部分覆盖成 10 后，`config.m` 变成 10，其余仍是默认。

### 第六步：加载路径只接 ef_search

`HnswIndexProvider::open` 与 `fork` 的签名里没有 `m` 与 `ef_construction`，只有 `ef_search`。`load_from_hnsw_data(&hnsw_data, &index_config, ef_search, id)` 把搜索宽度传给加载函数；图的邻接表来自文件，不再按参数重建。

这正是"换组参数就要重建索引"的精确含义：
- 改 `ef_search`：新请求用新值 `open` 同一份图即可，图文件不动。
- 改 `max_neighbors` / `ef_construction`：已有图的邻接表是按旧 `m` 建的、候选池是按旧 `ef_construction` 选的，`open` 不接这两个参数，所以只能走 compaction 重新 `create` 一张图。
- 改 `random_seed`：用户配置层根本没有这个字段，内部构造恒为 0。

`rust/cli/src/hnsw_config_repair.rs` 这个 CLI 工具的存在也侧面印证了这一点——它是给已经建好的索引做配置修复用的，说明配置与图结构之间确实存在"改了要修"的耦合。

### 第七步：commit 不落参数，flush 也不写配置

`DistributedHNSWSegmentWriter::commit()` 转发到 provider 的 `commit()`，后者直接返回 `Ok(())`；`flush()` 序列化图成四个 hnswlib 文件（header / data_level0 / length / link_lists），但 chroma 自己不额外写一份参数文件。参数烘在建图过程里——`m` 决定每层邻居上限、`ef_construction` 决定插入时候选池大小，这些结果体现在邻接表的内容中，而不是一份可改的 JSON。

这也解释了为什么 `HnswIndexConfig::new_persistent` 的 `persist_path` 字段虽然存在，常规路径却用 `new_ephemeral`：provider 的 `create` 用的是 ephemeral 配置，持久路径只体现在 `DistributedHnswInner.prefix_path` 上，供 flush 拼对象存储键。

<figure class="wiki-viz" data-viz="chroma-hic-curve" data-kind="curve-plot" data-title="m 与 ef_construction 增大时图密度、内存与建图耗时的取舍曲线，以及 ef_search 在加载期仍可调的边界"></figure>

## 一次操作里数据怎么变

拿一次"用户把 `max_neighbors` 从 16 改成 64、`ef_search` 从 100 改成 200"的操作走完整条链，只看每一步的状态变化。起点：集合已有一张按 `m=16` 建好的图，四个文件在对象存储上。

| 步 | 经过什么 | 产生的状态变化 | 谁持有值 |
|---|---|---|---|
| 1 | 用户提交 `UpdateHnswConfiguration { max_neighbors: Some(64), ef_search: Some(200), .. }` | 六个 `Option` 中两个有值 | 对外更新 DTO |
| 2 | validate 检查 `max_neighbors=64` 在 2..=128、`ef_search=200` 在 1..=4096 | 校验通过；无状态变化 | 校验期 |
| 3 | 配置写进集合的 schema / configuration | 对外 `HnswIndexConfig.max_neighbors` 变成 `Some(64)` | sysdb 记录 |
| 4 | 下一次查询构造 plan，`Scan` 带上更新后的 `CollectionAndSegments` | 段文件还是旧图 | plan 快照 |
| 5 | `from_segment` 取 `get_internal_hnsw_config_with_legacy_fallback` | `InternalHnswConfiguration.max_neighbors=64`、新配置非默认，不回退 legacy | 局部变量 |
| 6 | 若走 `create`（compaction 重建） | `new_ephemeral(64, 100, 200)` → `HnswIndex::init` 用 m=64 建新图 | 新 `HnswIndexRef` |
| 7 | 若走 `open`（普通查询） | 只把 `ef_search=200` 传给 `load_from_hnsw_data`，图的 m 仍是 16 | 缓存里的旧图 |
| 8 | 新图 flush 后段 metadata 更新 | 后续 `open` 才读到 m=64 的邻接表 | 对象存储文件族 |

三点值得单独记。

**第一，第 3 步到第 7 步之间有一个"配置已改、图未改"的窗口。** `max_neighbors=64` 已经写进 sysdb，但已有图仍按 m=16 建。只有 compaction 触发 `create` 时新值才生效。这个窗口不是一个 bug，而是"建图参数不可热改"的直接后果。

**第二，`ef_search` 是唯一立即生效的参数。** 第 7 步里它被传给 `open`，所以查询侧马上用 200 的搜索宽度；不需要重建图。但要注意 provider 的缓存键是 `CollectionUuid`——如果缓存里已有该集合的图（`get` 命中且 id 匹配），`open` 直接返回缓存引用，`ef_search` 也不会重新应用。想让新 `ef_search` 生效，往往要等缓存条目被替换或进程重启。

**第三，`random_seed` 全程是 0。** 内部结构有这个字段，`HnswIndexInitConfig` 也接它，但 `new_ephemeral` / `new_persistent` 都写死 0，对外配置无此字段。所以即使你重建索引，图的随机种子也不变——建图确定性来自 hnswlib 自身，不来自 chroma 配置。

### 如果改的是 ef_construction

它连"更新面"都没有——`UpdateHnswConfiguration` 里没有这个字段，用户无法通过更新接口改它。要换值只能在建集合时指定，或走内部路径重建。这是类型系统对"构建期参数"的最小保障。

## 关键取舍

### 取舍一：两个同名结构，分隔用户面与内核面

**拿到的是**：用户面可以是全 `Option`、带 range 校验、能序列化成 Python 类；内核面全是具体值、能直接喂给 hnswlib。两边的演进互不干扰——给用户加一个 `batch_size` 不需要动内核配置。

**付出的是**：同名带来认知负担，读者必须先看文件路径才知道说的是哪一个；转换逻辑集中在 `From` 实现里，字段名不一致（`m` vs `max_neighbors`）容易在口头交流时说错。**用"两层各自清爽"换掉了"一个名字一个含义"**。

### 取舍二：默认值用 Option + serde default，不用显式常量表

**拿到的是**：用户只写关心的字段，其余自动填默认；`InternalHnswConfiguration::default()` 一行 `serde_json::from_str("{}")` 就得到全套默认值，不需要维护一份手写的默认值结构。

**付出的是**：默认值分散在多个 `default_*()` 函数里，改一个要确认对内与对外两处一致；`None` 的语义是"用默认"，因此无法区分"用户显式写了默认值"和"用户没写"，`get_internal_hnsw_config_with_legacy_fallback` 只能靠"等于默认"来近似判断，这正是 legacy 回退规则看起来绕的原因。**用"配置简洁"换掉了"设置来源可追溯"**。

### 取舍三：ef_search 加载期可调，m/ef_construction 必须重建

**拿到的是**：调搜索精度不需要重建索引，降低运维成本；建图参数烘进图结构，查询路径不必携带一堆配置。

**付出的是**：改邻居数与构建宽度要等 compaction，存在"配置已改、图未改"窗口；`UpdateHnswConfiguration` 虽然允许改 `max_neighbors`，但对已建的图无即时效果，容易误导用户。**用"搜索灵活性 + 图结构稳定"换掉了"所有参数即时生效"**。

### 取舍四：random_seed 不暴露给用户

**拿到的是**：建图结果在相同输入下确定，便于复现问题；少一个用户可调的旋钮，配置面更小。

**付出的是**：无法通过换种子来缓解某些图分布退化场景；内部结构有字段但永远取 0，读代码时容易以为它可配。**用"确定性"换掉了"随机化调优能力"**。

## 边界与常见误解

**误解一：以为只有一个 `HnswIndexConfig`。** 实际有两个：内部在 `rust/index/src/hnsw.rs`（m / random_seed / max_elements / persist_path），对外在 `rust/types/src/collection_schema.rs`（max_neighbors / 七个 Option 字段）。

**误解二：以为用户配置的字段叫 `m`。** 对外叫 `max_neighbors`，取值范围 2..=128；`m` 只出现在内部结构里，由 `new_ephemeral` 的第一个参数传入。

**误解三：以为 `random_seed` 可以在集合配置里调。** 不能。对外配置无此字段，内部构造恒为 0。

**误解四：以为三个参数改了都要重建索引。** 只有 `m` 与 `ef_construction` 烘进图结构必须重建；`ef_search` 是搜索期参数，`open` / `fork` 就能接新值。

**误解五：以为改了 `ef_search` 立刻生效。** provider 缓存键是 `CollectionUuid`，若缓存命中且 id 匹配，`open` 直接返回旧引用，新的 `ef_search` 不会被应用；要等缓存替换或重启。

**误解六：以为 `DEFAULT_MAX_ELEMENTS=100` 表示"小于 100 条不建图"。** 它是内部配置的初始容量，超了就 `resize(capacity*2)`；设小值是为了减少 S3 拉取字节数，见常量上方的注释。

**误解七：以为 `UpdateHnswConfiguration` 能改 `ef_construction`。** 更新面里没有这个字段，构建期参数不能通过更新接口改。

**误解八：以为 legacy metadata 的键是 `hnsw:m`。** 实际是 `hnsw:M`（大写），还有 `hnsw:construction_ef` / `hnsw:search_ef` 等；`from_legacy_segment_metadata` 用 `#[serde(rename = "...")]` 逐个映射。

**误解九：以为 legacy 回退总是用老配置。** 规则是"新配置等于默认且老配置不等于默认"才用老配置；用户显式写了非默认配置时，用户配置优先。

**误解十：以为 flush 会写一份参数文件。** 不会。flush 只写四个 hnswlib 文件；参数烘在建图过程里，chroma 自己不持久化一份可改的配置。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/index/src/hnsw.rs` | `HnswIndexConfig` | 内部结构六字段，含 m / random_seed / max_elements / persist_path |
| `rust/index/src/hnsw.rs` | `new_ephemeral` / `new_persistent` | 造内部配置，random_seed 恒为 0 |
| `rust/index/src/hnsw.rs` | `DEFAULT_MAX_ELEMENTS` | 初始容量 100，注释说明 S3 字节数取舍 |
| `rust/index/src/hnsw.rs` | `init` / `validate_vector` | 把六字段传给 hnswlib 建图；查询前校验维度 |
| `rust/types/src/collection_schema.rs` | `HnswIndexConfig` | 对外七字段 Option 配置，含 range 校验 |
| `rust/types/src/collection_schema.rs` | `merge_hnsw_configs` | 字段级合并：用户 Some 优先，None 回退默认 |
| `rust/types/src/collection_schema.rs` | `get_internal_hnsw_config_with_legacy_fallback` | 新旧配置收口规则 |
| `rust/types/src/hnsw_configuration.rs` | `InternalHnswConfiguration` | 八字段具体值中转站 |
| `rust/types/src/hnsw_configuration.rs` | `default_m` / `default_construction_ef` / `default_search_ef` | 16 / 100 / 100 三个默认值 |
| `rust/types/src/hnsw_configuration.rs` | `from_legacy_segment_metadata` | 解析 hnsw:* 老 metadata |
| `rust/types/src/hnsw_configuration.rs` | `UpdateHnswConfiguration` | 更新面，缺 ef_construction 与 space |
| `rust/index/src/hnsw_provider.rs` | `create` / `open` / `fork` | create 接三参数，open/fork 只接 ef_search |
| `rust/segment/src/distributed_hnsw.rs` | `from_segment` | 取三件套并调 provider |
| `rust/cli/src/hnsw_config_repair.rs` | `repair` / `HnswConfigRepairArgs` | 已建索引的配置修复工具 |

## 参考

- [chroma 官方仓库](https://github.com/chroma-core/chroma)：`rust/index/src/hnsw.rs`、`rust/types/src/collection_schema.rs`、`rust/types/src/hnsw_configuration.rs`、`rust/index/src/hnsw_provider.rs` 是本页所有符号的出处。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：`m`（每层最大邻居数）、`ef_construction`（建图候选池）、`ef_search`（搜索候选池）的算法定义。
- [serde 属性文档](https://serde.rs/container-attrs.html)：`deny_unknown_fields` 与字段级 `skip_serializing_if` 的行为，解释未知字段为何在入口就失败。
- [hnswlib 仓库](https://github.com/nmslib/hnswlib)：`HnswIndexInitConfig` 里 max_elements / m / ef_construction / ef_search / random_seed 的实际含义。

## 与主核 / AI 的关系

主核把配置烘进页与 catalog，chroma 把配置拆成"用户 DTO + 内部具体值"两层并按建图期/搜索期分流。对 agent 工程的五条启示：

1. **同名结构要带路径说清。** 两个 `HnswIndexConfig` 分处 types 与 index 两层，口头讨论必须带完整路径，否则很容易把 `max_neighbors` 的校验规则和 `m` 的建图语义混为一谈。
2. **Option 配置 + 字段级合并是用户覆盖的正确形态。** 用户只写关心的字段，合并时逐字段 Some 优先；但要知道"等于默认"不等于"用户没写"，legacy 回退因此需要额外规则。
3. **区分建图期参数与搜索期参数。** 只有 `ef_search` 在加载期可调，`m` / `ef_construction` 必须重建；把这两类混在一个更新 DTO 里会让用户以为改了立刻生效。
4. **缓存键会吞掉参数更新。** `ef_search` 改了但缓存命中时不会重新应用——任何"运行期可调参数"都要想清楚缓存条目是否携带参数快照，否则调了也不生效。
5. **随机种子不暴露就写死 0 并说明。** 内部结构留着字段却恒为 0，读者会误以为可配；要么暴露、要么在构造处写清"确定性建图，种子固定"。
