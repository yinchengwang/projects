---
project: meilisearch
feature: settings-configurable-fields
title: 设置与可配置字段：改设置为什么是异步生效并触发后台重索引
page_type: feature
schema_version: 2
refs:
  - path: crates/meilisearch-types/src/settings.rs
    symbols: [Settings, searchable_attributes, filterable_attributes, sortable_attributes, displayed_attributes]
  - path: crates/milli/src/update/settings.rs
    symbols: [Setting, Set, NotSet, Reset, SettingsDiff, any_reindexing_needed, reindex_searchable, reindex_facets]
  - path: crates/index-scheduler/src/scheduler/create_batch.rs
    symbols: [SettingsUpdate, Batch, IndexOperation]
  - path: crates/index-scheduler/src/scheduler/autobatcher.rs
    symbols: [KindWithContent, SettingsUpdate]
  - path: crates/milli/src/update/new/reindex.rs
    symbols: [field_distribution]
---

# 设置与可配置字段：改设置为什么是异步生效并触发后台重索引

## 先讲个场景

你给一个商品索引加了个可过滤字段：`filterableAttributes = ["brand"]`。HTTP 返回 `202 Accepted`，你拿到一个 task uid。你立刻发起一次带 `filter = brand = "Acme"` 的查询，却收到一条错误——「字段不可过滤」。你等了几秒再查，同样的语句就正常工作了。

这不是 bug，而是 meilisearch 的核心设计：**设置更新不是同步改写索引，而是一条排进队列的 task**。调度器把它和相邻的更新合并成批次，后台执行；真正影响索引结构的变化（可搜索字段、可过滤字段、排序字段、向量配置等）会触发一次后台重索引。重索引期间，旧设置仍在工作，新设置要等批次完成才生效。

这里有个容易被忽略的层次：`Settings` 结构体里的每个字段都是 `Setting<T>` 枚举，有 `NotSet`（这次没提交）、`Set`（提交新值）、`Reset`（恢复默认）三态。`NotSet` 不是「没配置」，而是「这次更新不碰它」——这让一次局部设置更新不必携带全部字段。但到了执行阶段，`SettingsDiff` 会算出哪些字段真的变了、哪些变化需要重索引——`reindex_searchable`、`reindex_facets`、`reindex_vectors` 等判定分别对应不同的索引结构。

这一页讲清楚这条从 HTTP 到后台重索引的链路：设置分几类、三态怎么表达、task 怎么入队与合批、以及为什么「改可过滤字段」与「改排序字段」的代价完全不同。

## 一句话职责

`Settings<T>` 用 `Setting::{NotSet, Set, Reset}` 表达每个配置项的三种更新意图；HTTP 把设置更新写成 `KindWithContent::SettingsUpdate` task，调度器合批后交给 milli；milli 用 `SettingsDiff` 比较新旧设置，按 `any_reindexing_needed()` 决定是否重索引——可搜索、分面、向量、地理字段的变更各走不同重索引路径，排序规则与分页上限这类「查询期设置」则无需重索引。

## 机制是什么

### 三类字段，三种代价

`Settings` 的字段可以按「是否改变索引结构」分三类。第一类是**写入期索引结构**：`searchable_attributes`、`filterable_attributes`、`sortable_attributes`、`displayed_attributes`、向量 embedders、`localized_attributes` 等——它们决定文档入库时生成哪些倒排键、分面键、列存。改了这些，已有数据必须重算，触发重索引。第二类是**查询期规则**：`ranking_rules`、`pagination`、`search_cutoff_ms`、`synonyms` 等——它们只影响查询时怎么解释与排序，不改索引结构，通常无需重索引。第三类是**容错与分词微调**：`typo_tolerance`、`separator_tokens`、`dictionary`、`min_word_len_*`——这些影响查询词派生与分词，部分会触发重索引。

<figure class="wiki-viz" data-viz="meilisearch-settings-fields-struct" data-kind="struct-layout" data-title="Settings 里可搜索、可过滤、可排序字段的类型定义"></figure>

### Setting 三态：NotSet / Set / Reset

`crates/milli/src/update/settings.rs` 里的 `Setting<T>` 枚举有三个变体：`NotSet` 表示本次更新未指定该字段，`Set(T)` 表示给定新值，`Reset` 表示恢复默认。`apply` 方法把新设置叠加到旧设置上：遇到 `NotSet` 保留原值，遇到 `Set`/`Reset` 写回。这个三态设计让部分更新（PATCH 语义）成为可能——客户端只提交要改的字段，其余标 `NotSet`。

`meilisearch-types` 的对外 `Settings<T>` 用 `#[request]` 属性标注每个字段的类型、默认值与示例。`skip_serializing_if = "Setting::is_not_set"` 让未设置的字段不出现在 JSON 里。默认值写在属性里：`searchable_attributes` 与 `displayed_attributes` 默认是 `["*"]`（全部字段），`filterable_attributes` 与 `sortable_attributes` 默认是空列表——这解释了为什么刚建索引时任何字段都可搜索，但没有字段可过滤。

### 从 HTTP 到 task 队列

设置更新在 index-scheduler 里表示为 `KindWithContent::SettingsUpdate { index_uid, new_settings, is_deletion, allow_index_creation }`。`register` 把它写进 task 队列，状态是 `enqueued`，`details.settings` 记录提交的完整设置。调度 tick 时 `create_batch` 从队列挑任务，`autobatcher` 决定哪些相邻任务能合并——多个设置更新可以合成一个批次，但设置更新与文档操作不能混在一批（快照里的 stop reason 明确写着「document operation which cannot be batched with settings changes」）。

### SettingsDiff 决定要不要重索引

执行时 milli 把新设置与当前设置比较，产出 `SettingsDiff`。它有一组缓存的判定位：`cache_reindex_searchable_without_user_defined`、`cache_exact_attributes`、`cache_user_defined_searchables` 等。`any_reindexing_needed()` 汇总 `reindex_searchable() || reindex_facets() || reindex_vectors() || reindex_geojson()`；任一为真就调用 `reindex()` 重算索引。`reindex_searchable()` 又细分为「用户定义的可搜索字段变了」与「精确属性变了」两条路径——前者要重切全部词项，后者只需重算 exact 相关键。

### 重索引的现实代价

重索引不是简单重跑一遍分词。`milli::update::new::reindex::field_distribution` 遍历所有文档，按字段累加计数，最后 `put_field_distribution` 写回。可搜索字段变化会重新抽取词项、位置、邻近关系；可过滤字段变化会重建 facet 数据库；向量 embedder 变化可能触发 `RegenerateFragments` 或 `FullReindex`，需要重新调用模型生成向量。这正是「改设置要等几秒甚至几分钟」的原因——后台在做一次完整的数据重算，而不是改一个配置开关。

### 它不解决什么

- **不立即生效。** 设置更新是异步 task；HTTP 202 只表示入队成功，查询要等批次完成。
- **不原地修改索引结构。** 重索引是「重新生成索引数据」，不是改一个字段开关。
- **不保证所有设置变更都重索引。** 查询期设置（ranking rules、pagination 等）无需重索引，改完即生效。
- **不把设置与文档操作合批。** autobatcher 明确阻止两者混在同一批。

### 上下游是谁

- **上游**：HTTP 路由把 JSON 反序列化成 `Settings<Unchecked>`，注册为 `SettingsUpdate` task。
- **核心**：index-scheduler 合批与调度；milli 的 `Settings::apply` 与 `SettingsDiff` 判定。
- **下游**：`reindex()` 重新抽取数据；新设置写回索引元数据；后续查询按新设置解释。

## 数据结构长什么样

### 对外的 Settings 字段

`crates/meilisearch-types/src/settings.rs` 里 `Settings<T>` 带 `#[derive(Debug, Clone, Default, PartialEq)]` 与 `#[routes::request(setting)]`。字段包括：`displayed_attributes`（`WildcardSetting`）、`searchable_attributes`（`WildcardSetting`）、`filterable_attributes`（`Setting<Vec<FilterableAttributesRule>>`）、`sortable_attributes`（`Setting<BTreeSet<String>>`）、`foreign_keys`、`ranking_rules`、`stop_words`、`synonyms`、`typo_tolerance`、`faceting`、`pagination`、`embedders` 等二十多项。`WildcardSetting` 是允许 `["*"]` 的特殊 setting。

| 字段 | 类型 | 默认 | 变更代价 |
|---|---|---|---|
| `searchable_attributes` | `WildcardSetting` | `["*"]` | 重索引（重切词项） |
| `filterable_attributes` | `Setting<Vec<FilterableAttributesRule>>` | `[]` | 重索引（重建分面键） |
| `sortable_attributes` | `Setting<BTreeSet<String>>` | `[]` | 重索引（重建列存） |
| `ranking_rules` | `Setting<Vec<String>>` | 七条内置规则 | 查询期生效 |
| `pagination` | `Setting<PaginationSetting>` | 默认上限 | 查询期生效 |
| `embedders` | `Setting<HashMap<...>>` | 空 | 可能重新生成向量 |

### milli 内部的 Setting 三态

`Setting<T>` 的 `apply(new)` 用 `if let Setting::NotSet = new { return; }` 短路——未设置就不动。空列表更新常被转成 `Reset`（如 stop_words、dictionary、synonyms 的 `if empty { Reset } else { Set }`），让「清空」与「未指定」区分开。这个区分很关键：清空停用词表要真的生效，而不是被当成「没提交」。

### SettingsDiff 的判定位

`SettingsDiff` 缓存了多个布尔判定，避免在后续多次调用里重复比较。除了前面提到的 searchable/exact 相关位，还有 `reindex_proximities()`、`reindex_facets()`、`reindex_vectors()`、`reindex_geojson()`。`reindex_proximities()` 的注释说明：若任何可搜索设置变化，邻近索引也要重建——因为邻近规则依赖词项位置，而位置来自分词。这些判定把「一个设置变更」翻译成「哪些索引结构要重算」的映射表。

### task 记录里的设置快照

`KindWithContent::SettingsUpdate` 携带 `new_settings`（完整设置）与 `is_deletion`、`allow_index_creation` 两个行为开关。`Details::SettingsUpdate { settings }` 在 task 列表里回显设置内容，方便用户查看历史。快照文件里能看到 `stop reason: "batched all enqueued tasks"`——表示 autobatcher 把后续队列里的相关任务都合进了这批。

### WildcardSetting 的通配语义

`searchable_attributes` 与 `displayed_attributes` 用的是 `WildcardSetting`，而不是普通的 `Setting<Vec<String>>`。它额外支持 `["*"]` 这个通配值，表示「所有字段」。默认值就是 `["*"]`——所以一个刚建好、还没配过设置的索引，所有字段都可搜索、可展示。一旦显式提交一个字段列表，通配就被替换成具体列表，之后新增的字段不会自动进入可搜索集合。这是个容易踩的坑：开发者以为「新加的字段自然可搜」，结果因为之前设置过 searchable_attributes 而搜不到。

`filterable_attributes` 与 `sortable_attributes` 默认空列表，方向相反：不配置就什么都不能过滤、不能排序。这两个字段必须先声明，文档入库时才会为它们生成分面键与列存值——这是「声明先行」的索引结构约束，也是为什么改它们必须重索引。

### FilterableAttributesRule 的精细控制

`filterable_attributes` 的元素类型是 `FilterableAttributesRule`，它既可以是简单字符串（字段名），也可以是带 `attributePatterns` 与 `features` 的对象。`features` 里能单独开关 `facetSearch`、`filter.equality`、`filter.comparison`——比如允许等值过滤但禁止范围比较，或允许过滤但不建分面搜索。这种精细控制让索引结构能按真实需求裁剪：不需要范围查询的字段就不建数值索引，省空间也省重索引时间。这也说明「可过滤字段」不是一个布尔开关，而是一组能力组合，改其中一项同样会影响索引结构。

<figure class="wiki-viz" data-viz="meilisearch-settings-fields-flow" data-kind="flow-chart" data-title="设置变更引起任务入队、合批与失败出口的分支"></figure>

## 怎么实现的

### 第一步：HTTP 反序列化与部分更新

请求体被反序列化成 `Settings<Unchecked>`。未出现的字段保持 `NotSet`，出现但为空的按字段语义转成 `Set(空)` 或 `Reset`。`#[request]` 属性为每个字段指定错误类型（如 `InvalidSettingsSearchableAttributes`）与 schema 类型，让校验错误能定位到具体字段。

### 第二步：注册为异步 task

`SettingsUpdate` 写进 task 队列，状态 `enqueued`。HTTP 立刻返回 202 与 task uid——这就是「异步生效」的起点。此刻索引设置一个字节都没改，查询仍按旧设置工作。

### 第三步：autobatcher 合批

调度器 tick 时，`autobatcher` 把相邻的、可合并的任务合成一批。多个 `SettingsUpdate` 通常能合并（相同索引的设置更新合并成最终状态），但与文档操作不能混批——快照里的 stop reason 直接写明了这条边界。合批减少重索引次数：连续改三个设置字段，只在最后执行一次重索引。

### 第四步：milli 比较新旧设置

`Settings::apply` 把新设置叠加到当前设置。`SettingsDiff` 比较结果，设置各缓存判定位。若有任一 `reindex_*` 为真，`any_reindexing_needed()` 返回 true，触发 `reindex()`；否则只写回查询期设置，不碰索引数据。

### 第五步：重索引重算数据

`reindex()` 按需要重算的部分重新抽取：可搜索字段变化重新生成倒排词项与位置，可过滤字段变化重建 facet 键，向量配置变化可能重新调用 embedding 模型。`field_distribution` 遍历所有文档重算字段计数——它是「边写边累计」之外的全量重算路径，只在重索引或升级时跑。

### 第六步：生效

批次处理成功，task 状态变 `succeeded`，新设置写回索引。之后发起的查询按新设置解释——比如新增的 `brand` 现在可过滤。正在执行的查询不受影响，它们用的是发起时的设置快照。

<figure class="wiki-viz" data-viz="meilisearch-settings-fields-diff" data-kind="state-diff" data-title="设置更新前后查询可用字段的差异与生效延迟"></figure>

## 一次操作里数据怎么变

给一个已有 1000 篇文档的索引添加可过滤字段 `brand`，前后状态：

| 步 | task 状态 | filterable_attributes | 索引数据 | 查询 `brand = Acme` |
|---|---|---|---|---|
| 0 | — | `[]` | 无 brand 分面键 | 报错「不可过滤」 |
| 1 | enqueued | `[]`（旧设置仍生效） | 不变 | 仍报错 |
| 2 | processing | 正在应用 | 重建 brand 分面键 | 旧设置，仍报错 |
| 3 | succeeded | `["brand"]` | 新分面键就绪 | 正常返回命中 |
| 4 | — | 后续更新 brand 值 | 增量更新分面键 | 立即反映 |

第 1–2 步就是「生效延迟」窗口：设置已提交但尚未生效。客户端应轮询 task 状态到 `succeeded` 再依赖新字段，否则会拿到错误或旧结果。这个延迟的长度取决于文档数与重索引范围——1000 篇可能几秒，百万篇可能几分钟。

### 三态在一次连续更新里的作用

假设客户端先提交 `filterable_attributes = ["brand"]`，紧接着又提交 `sortable_attributes = ["price"]`。第二条请求里 `filterable_attributes` 是 `NotSet`——它不会把刚加的 brand 清掉。`apply` 遇到 `NotSet` 保留当前值，只更新 `sortable_attributes`。若 autobatcher 把两条合成一批，最终设置同时含 brand 与 price，只重索引一次。这解释了为什么部分更新 API 对异步系统如此重要：它让客户端不用先读全量设置再回写，避免覆盖并发更新。

### 不同字段的延迟差异

改 `ranking_rules` 没有重索引步骤，批次处理完就生效，延迟主要来自排队。改 `searchable_attributes` 要重切全部文档的词项，延迟与文档数成正比。改 embedder 配置若触发 `FullReindex`，还要重新调用外部模型生成向量，延迟可能是分钟级甚至受模型服务吞吐量限制。客户端无法从 task 类型本身推断延迟，只能靠任务状态机等待。

### 批次失败时的设置状态

若批次处理失败（如 embedding 模型服务不可用、磁盘满），task 状态变 `failed`，设置不会生效——索引保留旧设置与旧索引数据。这是异步 task 的一个重要保证：失败不会留下「设置改了但数据没重算」的中间态。`Details` 里会记录失败原因，客户端可据此重试。因为设置与文档操作不合批，一次设置批次失败也不会回滚已成功入库的文档——两者的原子性边界是批次，不是整个任务队列。

### 连续更新的最终状态

客户端在短时间内提交四次设置更新（改 ranking rules、加 filterable、加 sortable、改 pagination），autobatcher 可能把它们合成一批。最终生效的是四次更新的叠加：`apply` 依次处理，后一次里 `NotSet` 的字段保留前一次的值。批次完成后客户端只需等最后一个 task uid 变 `succeeded`，就能确定全部四次更新都已生效——不需要逐个轮询。这是合批带来的一个实用便利：一批里的任务共享同一个完成时刻。

## 关键取舍

**异步 task vs 同步生效。** 异步让 API 立即返回，把昂贵的重索引放到后台并可合批；代价是生效延迟与状态轮询的复杂度。meilisearch 选异步，因为重索引成本与文档规模成正比，同步会让大索引的设置更新变成不可接受的阻塞。

**三态 vs 全量覆盖。** `NotSet`/`Set`/`Reset` 让部分更新不会覆盖并发改动，也让「清空」与「未指定」可区分。代价是 `apply` 逻辑要处理三种分支，且对外 schema 要表达这些语义。

**按字段细分重索引 vs 一律全量重建。** `SettingsDiff` 的多个 `reindex_*` 判定让「只改排序规则」不触发数据重算；代价是判定逻辑复杂，且字段间依赖（如邻近索引依赖可搜索字段）必须写对，否则会漏重算。

## 边界与常见误解

**误解一：以为 HTTP 202 意味着设置已生效。** 不是。它只表示 task 已入队；字段真正可用要等批次完成、task 变 `succeeded`。

**误解二：以为 `NotSet` 是把字段恢复到默认。** 不是。`NotSet` 是「本次不碰它」，保留当前值；恢复默认要用 `Reset`（通常由空列表触发）。

**误解三：以为所有设置变更都触发重索引。** 不是。`ranking_rules`、`pagination`、`search_cutoff_ms` 等查询期设置无需重索引，批次完成即生效。

**误解四：以为设置更新能和文档更新合在同一批。** autobatcher 明确阻止——快照里的 stop reason 写着「document operation which cannot be batched with settings changes」。两者语义冲突，混批会让重索引看到不一致的数据视图。

**误解五：以为改 filterable_attributes 会立刻让所有旧文档可过滤。** 它会触发分面键重建，期间查询仍按旧设置；只有重建完成，旧文档才进入可过滤集合。

**误解六：以为 `field_distribution` 是每次写文档都全量重算。** 不是。正常写入走增量累计（`field_distribution_delta`），`reindex::field_distribution` 是全量重算路径，只在重索引或升级时跑。

**误解七：以为设置过 searchable_attributes 后新增字段仍自动可搜。** 不会。只有默认值 `["*"]` 才有通配语义；一旦显式设成具体列表，新字段必须手动加进去才能被搜索。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/meilisearch-types/src/settings.rs` | `Settings` | 对外设置结构与字段默认值 |
| `crates/milli/src/update/settings.rs` | `Setting` | `NotSet`/`Set`/`Reset` 三态 |
| 同上 | `SettingsDiff` | 按字段判定是否重索引 |
| `crates/index-scheduler/src/scheduler/create_batch.rs` | `SettingsUpdate` | 设置更新 task 与合批 |
| `crates/index-scheduler/src/scheduler/autobatcher.rs` | `KindWithContent` | 阻止设置与文档操作混批 |
| `crates/milli/src/update/new/reindex.rs` | `field_distribution` | 重索引时的全量字段计数 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`meilisearch-types`、`index-scheduler`、`milli` 的设置实现。
- [Meilisearch 文档：Settings](https://www.meilisearch.com/docs/reference/api/settings)：各设置字段的语义与默认值。
- [Meilisearch 文档：Asynchronous tasks](https://www.meilisearch.com/docs/learn/advanced/asynchronous_operations)：task 状态机与轮询。

## 与主核 / AI 的关系

主核的 catalog 变更多为同步 DDL，改了立即对整个系统可见；meilisearch 用异步 task + 后台重索引，让设置变更可合批、可中断。三条启示：

1. **三态更新适合异步系统。** `NotSet`/`Set`/`Reset` 让部分更新不覆盖并发改动，是 PATCH 语义在异步队列里的正确表达。
2. **把「配置变更」翻译成「哪些数据要重算」。** `SettingsDiff` 的细分判定避免为轻量变更付出全量重索引代价；给 agent 设计配置系统时，应显式建立这种映射而不是一律重建。
3. **异步生效要暴露状态机。** task 的 enqueued/processing/succeeded 让客户端知道何时可依赖新设置；隐藏延迟只会把错误推给调用方。
