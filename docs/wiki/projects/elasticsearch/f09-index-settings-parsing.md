---
project: elasticsearch
feature: index-settings-parsing
title: 索引 Settings 的解析：坏配置在启动阶段被拒绝
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/cluster/metadata/MetadataCreateIndexService.java
    symbols: [MetadataCreateIndexService, normalizeRequestSetting, aggregateIndexSettings, buildAndValidateTemporaryIndexMetadata, validateSoftDeleteSettings, validateIndexSettings]
  - path: server/src/main/java/org/elasticsearch/cluster/metadata/IndexMetadata.java
    symbols: [IndexMetadata, INDEX_SETTING_PREFIX, SETTING_NUMBER_OF_SHARDS, INDEX_NUMBER_OF_SHARDS_SETTING, SETTING_NUMBER_OF_REPLICAS, SETTING_INDEX_UUID, SETTING_VERSION_CREATED, getSettings]
  - path: server/src/main/java/org/elasticsearch/index/IndexSettings.java
    symbols: [IndexSettings, INDEX_SOFT_DELETES_SETTING, scopedSettings, version]
  - path: server/src/main/java/org/elasticsearch/common/settings/AbstractScopedSettings.java
    symbols: [AbstractScopedSettings, validate, ARCHIVED_SETTINGS_PREFIX]
  - path: server/src/main/java/org/elasticsearch/common/settings/IndexScopedSettings.java
    symbols: [IndexScopedSettings]
---

# 索引 Settings 的解析：坏配置在启动阶段被拒绝

## 先讲个场景

用户调用 `PUT /my-index` 并附上一份 settings：分片数、副本数、刷新间隔、软删除开关、store 类型。这些参数来自三个地方——请求体、索引模板、节点默认配置——它们要合并成一份最终配置，再决定这个索引能不能建。一个错误的分片数（0 或负数）、一个被废弃但仍写在请求里的设置、一个在 8.0 之后还试图关闭软删除的配置，都必须在集群状态被改动之前拦下来，否则一个坏索引会把整个集群拖进不可用状态。

ES 的做法是把"解析"和"校验"拆成两道关。第一道在 `normalizeRequestSetting` 里：把请求里的 setting 键统一加上 `index.` 前缀（`normalizePrefix(IndexMetadata.INDEX_SETTING_PREFIX)`），然后交给 `indexScopedSettings.validate(settings, true)` 做**语法层校验**——未知键、拼错的键、归档键都在这里被拒。第二道在 `aggregateIndexSettings` 末尾：等模板、请求、节点默认、系统提供值全部合并、补齐分片数/副本号/UUID/创建版本之后，再做**语义层校验**——分片上限、软删除与版本兼容、translog 保留设置、store 类型。两道关都过了，才用 `buildAndValidateTemporaryIndexMetadata` 在本地造一个临时 `IndexMetadata` 试探"这个配置能不能真的建出索引"。

这种"先归一化、再合并、再试探"的顺序很有讲究：很多设置的合法性依赖于最终合并结果（比如软删除是否允许关闭取决于创建版本，而版本可能来自模板），所以校验必须晚于合并；但明显拼错的键又应该在最早就被挡掉，避免污染后续合并。理解这两层分工，是理解"坏配置在启动阶段被拒绝"的关键。

<figure class="wiki-viz" data-viz="es-settings-parse-flow" data-kind="flow-chart" data-title="settings 解析与校验的分叉"></figure>

## 一句话职责

`MetadataCreateIndexService` 把请求、模板与节点设置的 settings 合并成一份最终配置，按"语法归一化 → 语义校验 → 试探建索引"三关拦截坏配置，最终把合法 settings 固化进 `IndexMetadata`。

## 机制是什么

### 两道关对应两类错误

`normalizeRequestSetting` 做语法层：给键加前缀后调 `indexScopedSettings.validate(settings, true)`。`AbstractScopedSettings.validate` 遍历每个键，`getRaw(key)` 查不到就走"unknown setting"分支——若键以 `ARCHIVED_SETTINGS_PREFIX` 开头，直接抛"was archived after upgrading, and must be removed"；若 `findSimilarKeys` 找到相似键，抛出"did you mean X?"的提示。多个错误用 `ExceptionsHelper.rethrowAndSuppress` 聚合后一次抛出。这是"拼写错、用了废弃键"这类错误的第一道网。

`aggregateIndexSettings` 末尾做语义层：`shardLimitValidator.validateShardLimit`、`validateSoftDeleteSettings`、`validateTranslogRetentionSettings`、`validateStoreTypeSetting`。这些检查依赖合并后的完整配置——分片数与节点容量比较、软删除开关与创建版本比较——必须在所有来源合并之后才能做。

### 合并的顺序决定优先级

`aggregateIndexSettings` 的合并顺序写得很清楚：先收集 `IndexSettingProvider` 提供的额外设置并 `applyTo`（注释写明优先级 Provided Settings → Template → Request），再 `indexSettingsBuilder.put(requestSettings.build())` 让请求覆盖模板，最后补齐默认分片数、副本数、创建日期、UUID、创建版本。这个顺序意味着：用户在请求里显式写的分片数能覆盖模板，但 `index.version.created` 由创建时节点能力决定（`IndexVersion.min(current, maxDataNodeCompatibleIndexVersion)`），provider 不允许设置它——源码注释明确说否则 provider 拿到的版本就不可信了。

### IndexMetadata 是 settings 的最终归宿

`IndexMetadata` 有一个 `private final Settings settings` 字段，通过 `getSettings()` 暴露。建索引的最终配置就存在这里，成为集群状态的一部分。`INDEX_SETTING_PREFIX = "index."` 定义了所有索引级设置的前缀，`SETTING_NUMBER_OF_SHARDS = "index.number_of_shards"`、`SETTING_NUMBER_OF_REPLICAS`、`SETTING_INDEX_UUID`、`SETTING_VERSION_CREATED` 都是这个命名空间下的常量。`INDEX_NUMBER_OF_SHARDS_SETTING` 用 `Setting.intSetting(..., 1, 1, maxNumShards, Property.IndexScope, Property.Final)` 定义——默认 1、最小 1、上限来自系统属性 `es.index.max_number_of_shards`，且带 `Final` 属性（建后不可改）。副本数则是 `Property.Dynamic`（可动态改）。

### 试探建索引：在本地先造一份临时元数据

`buildAndValidateTemporaryIndexMetadata` 把合并后的 settings 包装进一个临时的 `IndexMetadata.Builder`：`setRoutingNumShards(routingNumShards)`、`settings(indexSettings)`、`system(...)`，然后 `build()`。临时 setting 里先移除 `INDEX_NUMBER_OF_ROUTING_SHARDS_SETTING`（它只在真正创建时有用），再 `validateActiveShardCount(...)`。这一步在本地就能触发 `IndexMetadata.Builder.build()` 内部对 settings 的一致性断言——比如副本数与分片数组长度是否匹配——相当于"先试装一遍，装不上就在这里报错，不碰集群状态"。

### 软删除的硬规则

`validateSoftDeleteSettings` 只有一条规则：若 `INDEX_SOFT_DELETES_SETTING.get(indexSettings) == false` 且创建版本 `onOrAfter(V_8_0_0)`，抛 `IllegalArgumentException("Creating indices with soft-deletes disabled is no longer supported...")`。对应地，`IndexSettings` 构造器里有一条 `assert softDeleteEnabled || version.before(V_8_0_0)`。两处一起说明：8.0 之后软删除是强制的，不是默认而是不可关闭——这是一个用版本维度守卫的跨版本兼容规则。

<figure class="wiki-viz" data-viz="es-settings-metadata-layout" data-kind="struct-layout" data-title="IndexMetadata 里 settings 的字段位置"></figure>

## 数据结构长什么样

### 一份 settings 的去向

| 来源 | 合并方式 | 优先级 |
|---|---|---|
| `IndexSettingProvider` 提供值 | `providedSettings.applyTo(...)` | 最低，可被模板/请求覆盖 |
| 索引模板 settings | `combinedTemplateSettings` 进入 builder | 中 |
| 请求体 settings | `requestSettings.build()` 最后 put | 高，覆盖模板 |
| 节点默认 | 缺省时补分片数/副本/版本 | 兜底 |
| 自动生成 | UUID、创建日期、provided name | 系统写入 |

### IndexMetadata 里的关键字段

`IndexMetadata` 把 settings 作为 `private final Settings settings` 保存，与 `aliases`、`mapping`、`inSyncAllocationIds`、`waitForActiveShards`、`indexCreatedVersion` 等字段并列。几个关键 setting 常量：

| 常量 | 值 | 属性 |
|---|---|---|
| `INDEX_SETTING_PREFIX` | `"index."` | 所有索引级设置的命名空间 |
| `SETTING_NUMBER_OF_SHARDS` | `"index.number_of_shards"` | `Property.Final`，建后不可改 |
| `INDEX_NUMBER_OF_SHARDS_SETTING` | `intSetting(default 1, min 1, max es.index.max_number_of_shards)` | 上限可由系统属性调 |
| `SETTING_NUMBER_OF_REPLICAS` | `"index.number_of_replicas"` | `Property.Dynamic` |
| `SETTING_INDEX_UUID` | `"index.uuid"` | 分片身份 |
| `SETTING_VERSION_CREATED` | `"index.version.created"` | 创建版本，决定兼容规则 |

### 校验分层

| 层 | 方法 | 检查什么 |
|---|---|---|
| 语法 | `normalizeRequestSetting` → `indexScopedSettings.validate` | 未知键、拼错键、归档键 |
| 语义 | `aggregateIndexSettings` 末尾四个校验 | 分片上限、软删除、translog、store |
| 试探 | `buildAndValidateTemporaryIndexMetadata` | 临时元数据能否 build、活动分片数 |

### Settings 类本身

`Settings` 是不可变的键值容器，`Settings.builder()` 支持 `put`、`normalizePrefix`、`remove`、`build`。`normalizePrefix("index.")` 把不带前缀的键统一补上前缀——这解释了为什么用户写 `"number_of_shards": 1` 和 `"index.number_of_shards": 1` 等价。`IndexScopedSettings` 是 `AbstractScopedSettings` 的子类，注册了全部索引级 `Setting` 定义，`getRaw(key)` 就是在这张注册表里查键。

### 为什么 settings 要最终变成一个扁平容器

从表面看，settings 只是一堆 `index.xxx` 字符串到值的映射，但它是整个索引行为的"单一事实来源"。分片数的 Final 属性、副本数的 Dynamic 属性、软删除的版本守卫、translog 的保留策略、store 类型——这些分散在不同模块里的行为，都通过各自的 `Setting` 定义从同一个 `Settings` 容器里取值。`IndexSettings` 构造器和 `EngineConfig` 分别把这个容器里的值翻译成运行期字段与 writer 配置。正因为所有设置都汇聚到 `IndexMetadata.settings` 这个字段，集群状态每次 diff 才能用一份 settings 差异描述"这个索引的配置变了什么"——`IndexMetadata.Diff` 里专门有 `settingsDiff` 字段（注释说它用于向后兼容由老版本节点写入、还不会 diff settings 的场景）。理解这一点，就不会把 settings 当成建索引时用一次的临时输入：它是随集群状态长期存在、被所有节点共享的配置快照。

### 三类来源在容器里的叠加痕迹

合并后的 `Settings` 容器里能读出每一类来源的痕迹。用户显式写的分片数覆盖了模板默认值，这是请求的痕迹；`index.version.created` 由节点兼容版本算出后写进容器，这是集群环境的痕迹；`index.uuid` 与 `index.creation_date` 是系统自动生成的，这是身份与时间的痕迹。`IndexSettingProvider` 提供的设置排在最低优先级，若模板或请求显式写了同名键就会被覆盖——注释里"settings set to null in the template or the request cancels the provided value"说的就是这种取消机制。所以这份容器不是简单的"用户配置集合"，而是四类来源按优先级叠加后的最终结果，任何一类来源的变化都可能改变它的内容。

### 临时元数据与正式元数据的字段差异

`buildAndValidateTemporaryIndexMetadata` 造出的临时 `IndexMetadata` 与最终写进集群状态的正式对象有一个刻意的区别：临时对象去掉了 `INDEX_NUMBER_OF_ROUTING_SHARDS_SETTING`。因为这个设置只在真正创建分片路由时使用，提前留在配置里会干扰试探阶段的路由分片数计算。临时对象还显式 `setRoutingNumShards(routingNumShards)`，把路由分片数作为独立字段而非 settings 键传入。这种"试探用的配置与正式配置略有差异"的做法说明校验逻辑必须与真实构造流程对照着看——不能以为临时对象就是正式对象的逐字副本。

<figure class="wiki-viz" data-viz="es-settings-valid-invalid" data-kind="state-diff" data-title="合法与非法配置的处理结果"></figure>

## 怎么实现的

### 第一步：请求设置的归一化

`applyCreateIndexRequest` 一进来就调 `normalizeRequestSetting(request)`。它用 `Settings.builder().put(request.settings()).normalizePrefix(INDEX_SETTING_PREFIX).build()` 重建请求设置，再 `indexScopedSettings.validate(settings, true)`，最后把归一化后的 settings 写回 request。这一步保证后续所有代码看到的都是带 `index.` 前缀的规范键，且拼错的键在入口就被拒。

### 第二步：索引名与限制校验

`validate(request, projectMetadata, routingTable)` 依次做 `validateIndexLimit`（索引数上限）、`validateIndexName`（小写、不能与已有索引/别名冲突）、`validateIndexSettings`。后者收集 `getIndexSettingsValidationErrors` 的错误列表，非空就包成 `ValidationException` 再抛 `IndexCreationException`。这里还检查私有设置——`validatePrivateSettingsNotExplicitlySet` 遍历键，若 `setting.isPrivateIndex()` 且不是系统提供，就记一条"private index setting cannot be set explicitly"。

### 第三步：合并 settings

`aggregateIndexSettings` 是合并中枢。它先算 `createdVersion`：请求中若有 `SETTING_INDEX_VERSION_CREATED` 就用它，否则取 `IndexVersion.min(IndexVersion.current(), nodes.getMaxDataNodeCompatibleIndexVersion())`。然后 `IndexSettingProviders.collectAdditionalSettings(...)` 收集 provider 设置并 `applyTo`，再 `put(requestSettings)` 让请求覆盖模板。之后补齐 tier preference、创建版本、分片数、副本数、auto-expand replicas、创建日期、provided name、UUID。若是从已有索引 resize（`sourceMetadata != null`），还要 `prepareResizeIndexSettings(...)` 处理分片继承。

### 第四步：五个语义校验

合并完成后依次执行：`shardLimitValidator.validateShardLimit(...)` 检查集群分片数不超限；`validateSoftDeleteSettings` 检查 8.0+ 不允许关软删除；`validateTranslogRetentionSettings` 与 `validateStoreTypeSetting` 检查 translog 保留与 store 类型。这些校验都拿到的是最终 settings——模板、请求、默认值都合完了——所以判断依据完整。

### 第五步：试探建索引

`buildAndValidateTemporaryIndexMetadata` 用合并后的 settings 造临时 `IndexMetadata`：先读 `INDEX_HIDDEN_SETTING` 并检查点索引规则，移除 `INDEX_NUMBER_OF_ROUTING_SHARDS_SETTING`，`setRoutingNumShards(...)`、`settings(...)`、`system(...)` 后 `build()`，再 `validateActiveShardCount`。这一步用真实构造流程验证配置一致性，不需要先把索引写进集群状态。

### 第六步：IndexSettings 在运行期再解析一次

分片启动时 `IndexSettings(indexMetadata, nodeSettings)` 构造器把 node settings 与 metadata settings 合并（`Settings.builder().put(nodeSettings).put(indexMetadata.getSettings()).build()`），`scopedSettings = indexScopedSettings.copy(nodeSettings, indexMetadata)`，然后逐项读出 `version`、`mode`、`softDeleteEnabled`、`durability`、`refreshInterval`、`maxResultWindow` 等字段。`IndexSettings` 类注释说它"encapsulates all index level settings and handles settings updates"，并支持通过 `addSettingsUpdateConsumer` 注册动态设置的更新消费者。所以建索引时的校验是"准入关"，运行期的 `IndexSettings` 是"解析视图"。

### 第七步：动态设置与 Final 设置的边界

`Property.Final` 的设置在 `IndexSettings.updateSettings` 里不可改——分片数带 Final，副本数带 Dynamic。这个属性在建索引时就写进 `Setting` 定义，运行期更新 settings 时按属性决定能否变更。理解这一点就知道为什么 `index.number_of_shards` 建后不能改而 `index.number_of_replicas` 可以。

## 一次操作里数据怎么变

跟踪一次建索引请求，看 settings 在六个节点上的形态变化。

| 步 | 位置 | settings 形态 | 错误类型 |
|---|---|---|---|
| 0 | 请求体 | 原始键值，可能无前缀 | 拼错键、缺前缀 |
| 1 | normalizeRequestSetting | 统一加 `index.` 前缀 | 未知键、归档键在此被拒 |
| 2 | aggregateIndexSettings | 合并模板/请求/默认值并补齐 | 分片超限、软删除冲突在此被拒 |
| 3 | 临时 IndexMetadata | 去掉 routing shards 临时设置 | build 一致性错误在此暴露 |
| 4 | 集群状态 | settings 固化进 IndexMetadata | 无（已合法） |
| 5 | IndexSettings 构造 | 与 node settings 合并成运行视图 | 动态/Final 属性决定能否更新 |

### 第 0 步：原始请求

用户提交 `PUT /my-index`，settings 里写 `number_of_shards: 2`（无前缀）。此时 settings 还是原始键值，键可能不规范，值还没校验。

### 第 1 步：归一化与语法校验

`normalizePrefix("index.")` 把键变成 `index.number_of_shards`。`indexScopedSettings.validate(settings, true)` 遍历所有键：拼成 `index.number_of_shardz` 的键查不到，若找到相似键就提示"did you mean [index.number_of_shards]?"；归档键以 `archived.` 开头则直接要求删除。多个错误聚合后一次抛出。

### 第 2 步：合并与语义校验

模板的默认分片数、请求的覆盖值、节点的兜底值合并。若用户写了 `index.number_of_shards: 2000` 超过 `es.index.max_number_of_shards`，`validateShardLimit` 在集群层面拦截；若写了 `index.soft_deletes.enabled: false` 且创建版本 ≥ 8.0，`validateSoftDeleteSettings` 抛出"no longer supported"。

### 第 3 步：试探建索引

临时 builder 用最终 settings 造一份 `IndexMetadata`，`build()` 时检查 settings 与分片/副本数组的一致性，`validateActiveShardCount` 检查请求等待的活动分片数是否可达。这一步失败不会改动集群状态。

### 第 4 步：固化进集群状态

校验全部通过后，settings 写进正式的 `IndexMetadata`，成为集群状态的一部分。集群状态发布后，各节点看到的是同一份 settings。

### 第 5 步：运行期解析

分片启动时 `IndexSettings` 构造器把 metadata settings 与 node settings 合并成运行视图，逐项读成 `version`、`softDeleteEnabled`、`durability` 等字段。动态设置在运行期可通过 `addSettingsUpdateConsumer` 注册的消费者更新，Final 设置则不可变。

### 不变与变化

六步里 settings 的键值内容基本不变（除了补前缀、补默认值、移除临时 routing 设置），变化的是"它被谁解释、被哪道关检查"：第 1 步查语法，第 2 步查语义，第 3 步查一致性，第 5 步变成运行期视图。同一个键值在不同阶段被不同规则审视，这正是"坏配置早拒绝"的实现方式。

## 关键取舍

### 取舍一：语法校验早做 vs. 全部等合并后做

拼错键在入口就拒，语义错误等合并后再查。好处是明显错误立即反馈、依赖完整配置的判断又不失准确性；代价是同一个 settings 被遍历两次，代码分布在两个方法里。

### 取舍二：请求覆盖模板 vs. 模板覆盖请求

`requestSettings` 最后 put，覆盖模板。符合用户直觉——显式请求优先于模板默认；代价是模板作者无法强制某个值（除非用 Final 设置或在 provider 层处理）。

### 取舍三：试探建索引 vs. 纯静态校验

用真实的 `IndexMetadata.Builder.build()` 做一次试装，而不是把所有一致性规则手写一遍。好处是校验逻辑与真实构造共用、不会漂移；代价是构造期多做一次对象创建，且临时 metadata 的字段要与正式流程保持一致。

### 取舍四：版本维度守卫 vs. 一律允许

软删除能否关闭绑定创建版本（8.0 为界）。好处是老索引仍能用旧语义打开，新索引强制安全配置；代价是代码里要维护 `IndexVersions.V_8_0_0` 这条版本线，跨版本升级时要验证守卫仍然成立。

## 边界与常见误解

**误解一：以为 settings 只在请求入口校验一次。** 实际有两道关——入口的语法校验与合并后的语义校验，还有一次试探建索引。

**误解二：以为拼错的设置名会被忽略。** `AbstractScopedSettings.validate` 对未知键抛异常，还会 `findSimilarKeys` 给出"did you mean"提示。

**误解三：以为分片数可以在建后修改。** `INDEX_NUMBER_OF_SHARDS_SETTING` 带 `Property.Final`，建后不可改；副本数是 `Property.Dynamic`。

**误解四：以为模板设置优先于请求设置。** 合并顺序是 provider → template → request，请求覆盖模板。

**误解五：以为 8.0 后可以关闭软删除。** `validateSoftDeleteSettings` 明确禁止，`IndexSettings` 构造器还有 assert 守卫。

**误解六：以为 `index.version.created` 可以被用户随意指定。** 它可以出现在请求中，但 provider 不允许设置它，缺省值由节点兼容版本决定。

**误解七：以为 `IndexMetadata.settings` 只是原始请求的副本。** 它是合并、补齐、移除临时设置后的最终配置，还包含 UUID、创建日期、版本等系统生成字段。

**误解八：以为试探建索引会改集群状态。** `buildAndValidateTemporaryIndexMetadata` 只在本地造临时对象，校验失败不会触碰集群状态。

**误解九：以为 settings 只是建索引时用一次的临时输入。** 它作为 `IndexMetadata.settings` 长期存在于集群状态里，被所有节点共享，`IndexMetadata.Diff` 还专门有 `settingsDiff` 字段描述它的变化。

**误解十：以为临时元数据与正式元数据完全一致。** 临时对象刻意移除了 `INDEX_NUMBER_OF_ROUTING_SHARDS_SETTING`，并把路由分片数作为独立字段传入，因为该设置只在真正创建分片时使用。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/cluster/metadata/MetadataCreateIndexService.java` | `normalizeRequestSetting` | 前缀归一化与语法校验 |
| `server/src/main/java/org/elasticsearch/cluster/metadata/MetadataCreateIndexService.java` | `aggregateIndexSettings` | 合并与五个语义校验 |
| `server/src/main/java/org/elasticsearch/cluster/metadata/MetadataCreateIndexService.java` | `buildAndValidateTemporaryIndexMetadata` | 试探建索引 |
| `server/src/main/java/org/elasticsearch/cluster/metadata/IndexMetadata.java` | `settings` / `SETTING_NUMBER_OF_SHARDS` | settings 字段与关键常量 |
| `server/src/main/java/org/elasticsearch/index/IndexSettings.java` | `IndexSettings` | 运行期解析视图 |
| `server/src/main/java/org/elasticsearch/common/settings/AbstractScopedSettings.java` | `validate` | 未知键与归档键校验 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`MetadataCreateIndexService`、`IndexMetadata`、`IndexSettings` 的源码出处。
- [Elasticsearch 索引设置文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules.html)：索引级设置的完整清单与动态/静态属性。
- [Elasticsearch 索引模板文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-templates.html)：模板 settings 与请求 settings 的合并规则。

## 与主核 / AI 的关系

主核把配置校验收敛在加载阶段，ES 则把"语法—语义—试探"做成三级流水线。五条工程启示：

1. **归一化先行。** 先把键统一到规范形式，后续所有代码都看到同一种形态——AI agent 解析用户输入也应先归一化再分发。
2. **校验依赖完整上下文。** 需要合并后才能判断的规则（如软删除与版本兼容）必须放在合并之后，别在入口急着判。
3. **用真实构造做校验。** `IndexMetadata.Builder.build()` 的试装让校验与真实行为共用逻辑，避免两套规则漂移。
4. **版本维度守卫。** 安全规则的启用与版本绑定，老数据保持旧语义、新数据强制安全配置——AI 系统的格式升级也应带版本位。
5. **错误要可诊断。** 未知键给出"did you mean"、多个错误聚合后一次抛出——好的校验器不只拒绝，还告诉用户怎么改。
