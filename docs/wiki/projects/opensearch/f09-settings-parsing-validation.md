---
project: opensearch
feature: settings-parsing-validation
title: 索引 Settings 的解析：模板合并、注册校验与坏配置早拒绝
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/cluster/metadata/MetadataCreateIndexService.java
    symbols: [aggregateIndexSettings, normalizeRequestSetting, validateIndexSettings, validateErrors, getIndexSettingsValidationErrors, validatePrivateSettingsNotExplicitlySet, applyCreateIndexRequest]
  - path: server/src/main/java/org/opensearch/common/settings/AbstractScopedSettings.java
    symbols: [validate, getRaw, SettingsException, LevenshteinDistance, applySettings]
  - path: server/src/main/java/org/opensearch/common/settings/IndexScopedSettings.java
    symbols: [IndexScopedSettings, isPrivateSetting]
  - path: server/src/main/java/org/opensearch/cluster/metadata/IndexMetadata.java
    symbols: [IndexMetadata, getSettings, SETTING_NUMBER_OF_SHARDS, SETTING_INDEX_UUID]
  - path: server/src/main/java/org/opensearch/index/IndexSettings.java
    symbols: [IndexSettings, getValue, scopedSettings, updateIndexMetadata]
  - path: server/src/main/java/org/opensearch/indices/IndexCreationException.java
    symbols: [IndexCreationException]
---

# 索引 Settings 的解析：模板合并、注册校验与坏配置早拒绝

## 先讲个场景

你发一个 `PUT /my-index` 请求，body 里带着 `number_of_shards`、`number_of_replicas`、`refresh_interval`，可能还有一串插件设置。这时集群管理器（cluster manager）并不是把这些键值直接塞进索引就完了：它要先把请求里的设置和索引模板、插件提供的默认值合成一份完整配置，再逐个 key 验证「这个设置注册过吗、值合法吗、依赖的其他设置在不在」，最后还要做一批跨字段的业务校验——分片数是否超限、软删除能否关闭、translog 保留策略是否自洽。任何一步失败，索引创建请求在集群状态还没改动前就被拒绝，返回一条带原因的 `IndexCreationException`。

这套「早拒绝」是分布式系统里很值钱的性质。如果坏配置拖到分片已经开始分配、甚至部分节点已经建了目录才被发现，系统会进入一个半创建状态：集群状态里挂着索引，但分片起不来，清理起来远比一开始拒绝复杂。OpenSearch 把校验放在 `applyCreateIndexRequest` 改集群状态之前，正是为了把失败挡在门外面。

更微妙的是「合并顺序」。同一项设置可能同时出现在插件默认值、索引模板、创建请求里，谁覆盖谁有明确规则；还有一类设置被标成 private 或 internal，用户根本不能显式给。理解这条解析链，才能解释「为什么我明明传了设置却被模板覆盖」「为什么拼错一个字母会收到 did you mean 提示」这类日常困惑。

<figure class="wiki-viz" data-viz="os-settings-parse-flow" data-kind="flow-chart" data-title="创建索引时 settings 从合并到校验再到落 metadata 的分叉"></figure>

## 一句话职责

把创建请求、模板与插件默认合并成一份 settings，逐个 key 按注册表校验并做跨字段业务校验，合法则写入 `IndexMetadata`，非法则在改集群状态前抛 `IndexCreationException`。

## 机制是什么

### 合并有明确的优先级

`MetadataCreateIndexService.aggregateIndexSettings` 是合并的中心。它先为模板设置和请求设置各建一个 `Settings.Builder`，再建一个最终的 `indexSettingsBuilder`。合并顺序写死在代码注释里：**Explicit Defaults → Template → Request → Necessary Settings**。插件通过 `IndexSettingProvider.getAdditionalIndexSettings` 提供显式默认值，先放进去；接着放模板设置，覆盖显式默认；再放请求设置，覆盖模板；最后放必要设置——版本号、分片数、副本数、创建时间、provided name、UUID。这些必要设置是系统自产的，用户给不了也不该给。

### null 值是否决，不是覆盖

合并里有个精巧的处理：如果插件给的某项显式默认，在模板或请求里被设成 `null`，这不是「覆盖成空」，而是「取消这个显式默认」。代码遍历 `additionalIndexSettings.keys()`，发现模板或请求里对应 key 的 `get()` 为 null，就从三处一起删掉这个 key，让它回落到真正的默认值。这个机制让模板能主动撤销插件默认，而不只是改它的值。

### 校验分两层

第一层是注册表校验。`normalizeRequestSetting` 先用 `Settings.builder().put(...).normalizePrefix(IndexMetadata.INDEX_SETTING_PREFIX)` 把简写前缀补全，再调 `indexScopedSettings.validate(build, true)`。`AbstractScopedSettings.validate` 逐个 key 走：`getRaw(key)` 查注册表，查不到就用 `LevenshteinDistance` 找相似 key，抛 `SettingsException` 带 "unknown setting [...] did you mean [...]"；查得到就检查依赖（dependency 必须存在且值合法），最后 `setting.get(settings)` 触发值解析——类型不对、范围越界都在这一步炸出来。

第二层是业务校验。`aggregateIndexSettings` 在合并完成后做一批跨字段检查：`validateShardLimit` 看分片数是否超过集群上限；2.0 之后关闭软删除直接抛错；`validateTranslogRetentionSettings`、`validateStoreTypeSettings`、`validateRefreshIntervalSettings`、`validateSearchOnlyReplicasSettings` 各管一摊。`getIndexSettingsValidationErrors` 还检查私有设置是否被显式设置——`forbidPrivateIndexSettings` 打开时，`validatePrivateSettingsNotExplicitlySet` 遍历每个 key，若它是 `isPrivateIndex()` 就报错。

### 错误是聚合后再抛的

`validateErrors` 不遇到第一个错就抛，而是把 `validationErrors` 列表全塞进一个 `ValidationException`，再包成 `IndexCreationException` 抛出去。`AbstractScopedSettings.validate` 也是类似思路：遍历所有 key，每个 key 的异常收集进 `exceptions` 列表，最后 `ExceptionsHelper.rethrowAndSuppress` 一起抛。这样用户一次就能看到所有配置问题，不用改一个重试一次。

### 合法配置落到哪里

合并并校验通过后，`Settings indexSettings = indexSettingsBuilder.build()` 成为一份不可变的 `Settings`。`IndexMetadata.Builder.settings(...)` 把它写进 metadata，`IndexMetadata` 用 `private final Settings settings` 持有它，通过 `getSettings()` 暴露。`IndexSettings` 对象随后基于这份 metadata 构造：它把节点级 settings 和索引级 settings 合并（`Settings.builder().put(nodeSettings).put(indexMetadata.getSettings()).build()`，索引级覆盖节点级），再通过 `scopedSettings.get(...)` / `getValue(...)` 把几百个配置项读成强类型字段——分片数、translog  durability、refresh 间隔、各种 limit 都在这里定型。

<figure class="wiki-viz" data-viz="os-settings-metadata-layout" data-kind="struct-layout" data-title="IndexMetadata 与 IndexSettings 中 settings 的字段位置"></figure>

## 数据结构长什么样

### 三个承载 settings 的对象

| 对象 | 持有形式 | 角色 |
|---|---|---|
| `CreateIndexClusterStateUpdateRequest` | `settings()` | 用户原始请求 settings，尚未合并 |
| `IndexMetadata` | `private final Settings settings` | 集群状态里的权威配置，随 metadata 持久化与广播 |
| `IndexSettings` | `settings` + `scopedSettings` | 分片运行时的强类型视图，按节点合并后构建 |

`Settings` 本身是一棵扁平化的键值树，`Settings.Builder` 提供 `put`、`normalizePrefix`、`build` 等操作。`IndexMetadata` 里除了 settings，还有 `settingsVersion`（设置更新版本）、`state`、`aliases`、`mappings`、`primaryTermsMap`、`inSyncAllocationIds` 等字段——settings 只是 metadata 的一部分，但它是很多其他字段的来源。`getSettings()` 是读取这份权威配置的唯一入口；分片启动时 `IndexSettings` 就靠它拿到索引级设置，再与节点级设置合并成运行视图。两份 settings 的交界点很重要：只有写进 `IndexMetadata` 的配置才会随集群状态广播到所有节点，运行视图里的临时值不算数。

### 为什么要有 settingsVersion

每次动态更新设置，新 metadata 的 `settingsVersion` 递增。版本号让「设置变更」成为一次可追踪、可比较的集群状态事件：节点能判断自己手里的 metadata 是不是最新的，更新请求也能据此做幂等判断。它与 `IndexSettings.updateIndexMetadata` 里的 UUID 校验形成互补——版本号管「新不新」，UUID 管「对不对」。一个防止旧配置覆盖新配置，一个防止 A 索引的配置误用到 B 索引，两者缺一不可。在 cluster state 的发布语义里，「版本更大」意味着这条 metadata 更新比先前那条更晚发生；节点收到更小的版本号会忽略它，这正是分布式配置分发里最朴素的单调性保证。

### 合并后的必要设置

`aggregateIndexSettings` 注入的「必要设置」包括：`index.version.created`（集群里最小的非客户端节点版本）、`index.number_of_shards`（未给时取集群默认）、`index.number_of_replicas`（未给时取 cluster 默认副本数）、`index.auto_expand_replicas`、`index.creation_date`（`Instant.now()`）、`index.provided_name`、`index.uuid`（`UUIDs.randomBase64UUID()`）。其中 UUID 是索引的身份，更新设置时 `IndexSettings.updateIndexMetadata` 会比对新旧 UUID，不一致就抛 `uuid mismatch`，防止把 A 索引的设置应用到 B 索引。

### settings 的不可变性

`IndexMetadata.settings` 是 `final`，`Settings` build 之后不可变。设置更新不是原地改，而是造一份新 metadata（新 `settingsVersion`）再走 cluster state 发布。运行期 `IndexSettings.updateIndexMetadata` 收到新 settings 时，先比 UUID、比对内容是否相同（`same(...)`），不同才 `scopedSettings.applySettings(newSettings)` 并替换引用。这套「不可变 + 整体替换」让设置变更天然可广播、可回滚。

### 私有与内部设置的边界

`Setting` 用 Property 区分作用域：`isPrivateIndex()` 的设置由 OpenSearch 管理、用户不能显式设；`isInternalIndex()` 的设置通过专用 API 管理。创建索引时 `forbidPrivateIndexSettings` 打开会拒绝前者；更新设置时 `AbstractScopedSettings.validate` 的 `validateInternalOrPrivateIndex=true` 分支会拒绝两者，错误信息分别是 "can not update internal setting" 与 "can not update private setting"。这条边界保证 UUID、history UUID 这类身份字段不会被用户改坏。

## 怎么实现的

### 第一步：请求进入，先归一化

`applyCreateIndexRequest` 第一件事是 `normalizeRequestSetting(request)`：把请求 settings 复制进 builder，`normalizePrefix(IndexMetadata.INDEX_SETTING_PREFIX)` 补全 `index.` 前缀，再 `indexScopedSettings.validate(build, true)` 做一次早期注册校验。然后才 `validate(request, currentState)`，后者调 `validateIndexName`、`validateIndexSettings`、`validateContext`、`validateIngestionSourceSettings`。

### 第二步：合并四层来源

`aggregateIndexSettings` 按 Explicit Defaults → Template → Request → Necessary Settings 的顺序 `put`。插件默认值来自 `IndexSettingProvider.getAdditionalIndexSettings(index, isDataStreamIndex, templateAndRequestSettings)`。null 值撤销逻辑在遍历 additional settings 时处理。resize（shrink/split/clone）场景走 `prepareResizeIndexSettings` 分支，从源 metadata 继承设置。

### 第三步：逐个 key 注册校验

`AbstractScopedSettings.validate` 遍历 `settings.keySet()`（确定性顺序）。每个 key 先 `getRaw(key)`；找不到就借 `LevenshteinDistance` 生成 "did you mean" 提示并抛 `SettingsException`。找到则按 `validateDependencies` 检查依赖设置是否存在且值匹配，再 `setting.get(settings)` 解析值——int 写成非数字、time 写成无法识别的单位都在这里失败。私有/归档 key 可按开关跳过。

### 第四步：业务交叉校验

合并后的 `indexSettings` 送进一批专门校验：分片数超集群上限被 `validateShardLimit` 拒；`INDEX_SOFT_DELETES_SETTING` 为 false 且版本在 `V_2_0_0` 之后直接抛错；translog retention、store type、refresh interval、search-only replica 各有校验函数。这些检查跨多个字段，放不进单个 `Setting` 的解析里。

### 第五步：聚合错误、一次性抛出

所有校验错误收进 `validationErrors`，`validateErrors` 把它们塞进 `ValidationException` 再包成 `IndexCreationException`。`AbstractScopedSettings.validate` 内部同样聚合多个 key 的错误，最后 `ExceptionsHelper.rethrowAndSuppress`。用户在一次响应里能拿到全部问题。

### 第六步：写入 metadata 并构建运行视图

校验通过后 settings 进 `IndexMetadata`。分片启动时 `IndexSettings(indexMetadata, nodeSettings, indexScopedSettings)` 把节点级与索引级 settings 合并，`scopedSettings = indexScopedSettings.copy(nodeSettings, indexMetadata)` 建立可更新的作用域，再逐项读出强类型字段。运行期写路径通过 `getValue(INDEX_USE_COMPOUND_FILE)` 这类调用读当前值——这正是上一页 `EngineConfig.useCompoundFile()` 的来源。

### 第七步：更新走整体替换

动态设置更新通过 `IndexSettings.updateIndexMetadata(newMetadata)`：先从新 metadata 取 settings，比对版本、UUID 与 history UUID 一致，内容无变化直接返回 false，否则 `scopedSettings.applySettings(newSettings)` 让注册更新消费者（`addSettingsUpdateConsumer`）依次触发，再替换 `settings` 引用。不可变设置不会进消费者列表，因此运行时改不了——这也是为什么分片数只能在建索引时定。

<figure class="wiki-viz" data-viz="os-settings-valid-invalid-diff" data-kind="state-diff" data-title="合法与非法 settings 在处理链末端的不同结果"></figure>

## 一次操作里数据怎么变

跟踪两个创建请求——一个合法、一个把 `number_of_shards` 拼成 `number_of_shards2`——看五个量：归一化、合并、注册校验、业务校验、集群状态。

| 步 | 量 | 合法请求 | 拼错 key 的请求 |
|---|---|---|---|
| 0 | 归一化 | 前缀补全 | 前缀补全 |
| 1 | 合并 | 四层合并完成 | 四层合并完成 |
| 2 | 注册校验 | 全部 key 通过 | 抛 SettingsException |
| 3 | 业务校验 | 通过 | 未执行 |
| 4 | 集群状态 | 写入新 IndexMetadata | 不变 |

### 第 0 步：归一化

`normalizePrefix("index.")` 把 `number_of_shards` 补成 `index.number_of_shards`。拼错的 `number_of_shards2` 也补成 `index.number_of_shards2`——它看起来合法，但注册表里没有。

### 第 1 步：合并

四层来源合并。请求里的键覆盖模板与插件默认；必要设置注入 `index.uuid`、`index.creation_date` 等。两份请求在这一步看不出差别。

### 第 2 步：注册校验分叉

`indexScopedSettings.validate` 遍历到拼错的 key，`getRaw` 返回 null，`LevenshteinDistance` 算出它与 `index.number_of_shards` 距离 > 0.7，生成 "unknown setting [index.number_of_shards2] did you mean [index.number_of_shards]?"，`SettingsException` 往上抛。合法请求的每个 key 都走 `setting.get(settings)` 成功解析。

### 第 3 步：业务校验

只有合法请求走到这一步：分片数没超限、软删除保持开启、translog 与 refresh 设置自洽。拼错的请求在这里没有机会执行——校验是短路的。

### 第 4 步：集群状态

合法请求的 settings 写进 `IndexMetadata`，`applyCreateIndexRequest` 继续把新 metadata 放进 cluster state 并发布；拼错的请求 cluster state 一个字节都没改，返回 `IndexCreationException` 给客户端。

### 请求设置与索引模板的交集

合并顺序解释了一个常见困惑：模板里写了 `index.number_of_replicas: 2`，请求里又写 `1`，最终生效的是 `1`——因为请求在顺序上排最后。反过来，如果请求没写这项，模板的 `2` 就生效。插件默认值位于最底层，只在前两层都没给时才起作用。理解「后者覆盖前者」这一条，就能手推任意组合的最终值，不必去跑一遍创建请求。

### 归档设置的特殊待遇

`AbstractScopedSettings.validate` 遍历时可按 `ignoreArchivedSettings` 跳过以 `ARCHIVED_SETTINGS_PREFIX` 开头的 key。`archiveUnknownOrInvalidSettings` 能把不再识别的配置搬到归档前缀下，让索引在版本升级后仍能打开——这是「坏配置早拒绝」的例外通道：历史遗留配置不是新输入，允许带着走但会在启动时被归档。区分「用户新给的配置」与「旧版本留下的配置」，是这条通道成立的前提。

### 更新请求的区别

若不是创建而是更新设置，`IndexSettings.updateIndexMetadata` 多一层 UUID 比对：新 settings 的 `index.uuid` / history UUID 必须与当前一致。这一步防止把别的索引的配置误应用过来，是整体替换模式的安全锁。

## 关键取舍

### 早拒绝 vs. 边创建边校验

把全部校验放在改集群状态之前，换来干净的成功/失败二态；代价是创建路径要遍历所有 key、跑完所有跨字段检查，请求稍慢。对一个要发布到全集群的状态变更，这点前置成本远小于回滚半创建状态的代价。

### 集中注册表 vs. 散在 setter

`AbstractScopedSettings.validate` 用一个注册表管所有 key，意义是「拼错立刻有 did you mean」「私有/内部设置统一拦截」。代价是所有设置都得先注册，插件也要走 `IndexSettingProvider` 声明自己的设置。

### 不可变整体替换 vs. 原地改

`IndexMetadata.settings` 是 final，更新造新 metadata。这让设置变更能随 cluster state 广播与回滚，代价是每次更新都要重建对象并走一遍消费者链。

### 请求优先 vs. 模板优先

合并顺序让请求覆盖模板、模板覆盖插件默认，符合「用户显式意图最高」的直觉；代价是模板作者要知道自己的设置可能被请求悄悄盖掉，排错时得按优先级倒推。

## 边界与常见误解

**误解一：以为请求设置直接写进索引。** 它先与模板、插件默认合并，请求只是优先级最高的一层。

**误解二：以为拼错 key 会静默忽略。** 注册表校验会抛 `unknown setting` 并带 `did you mean` 提示。

**误解三：以为校验遇到第一个错就停。** 错误被聚合成 `ValidationException` 一次返回，注册表校验也用 `rethrowAndSuppress` 收集多个。

**误解四：以为模板里设 null 是清空。** 它是撤销插件的显式默认，让该 key 回落到真正默认值。

**误解五：以为私有设置只是建议别用。** `forbidPrivateIndexSettings` 打开时显式设置会直接被拒。

**误解六：以为设置更新是原地修改。** 它造新 metadata、新 settings，`IndexSettings.updateIndexMetadata` 整体替换引用并触发消费者。

**误解七：以为 `IndexSettings` 只读索引级设置。** 它把节点级与索引级合并，索引级覆盖节点级。

**误解八：以为分片数能在运行中改。** 它是必要设置、不可变，更新路径没有对应消费者。

**误解九：以为 UUID 只是标识、不参与校验。** 更新设置时 UUID 与 history UUID 不一致会直接抛 `uuid mismatch`。

**误解十：以为归档设置也走早拒绝。** 历史遗留配置可经 `archiveUnknownOrInvalidSettings` 搬到归档前缀下带过升级；被拒绝的是用户新给的配置。

**误解十一：以为运行视图里的值就是权威值。** 只有写进 `IndexMetadata` 的配置才随集群状态广播，`IndexSettings` 里的合并视图是派生结果。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `cluster/metadata/MetadataCreateIndexService.java` | `aggregateIndexSettings` | 四层来源合并与业务校验 |
| `common/settings/AbstractScopedSettings.java` | `validate` | 逐 key 注册校验与错误聚合 |
| `common/settings/IndexScopedSettings.java` | `isPrivateSetting` | 私有设置识别 |
| `cluster/metadata/IndexMetadata.java` | `getSettings` | metadata 中持有权威 settings |
| `index/IndexSettings.java` | `updateIndexMetadata` | 运行期强类型视图与整体替换 |
| `indices/IndexCreationException.java` | `IndexCreationException` | 非法配置的最终异常包装 |

## 参考

- [OpenSearch 官方仓库](https://github.com/opensearch-project/OpenSearch)：`MetadataCreateIndexService`、`IndexScopedSettings` 的源码出处。
- [OpenSearch 索引设置文档](https://opensearch.org/docs/latest/install-and-configure/configuring-opensearch/index-settings/)：可设置项与动态/静态分类。
- [OpenSearch 索引模板文档](https://opensearch.org/docs/latest/im-plugin/index-templates/)：模板设置与请求设置的合并关系。

## 与主核 / AI 的关系

主核把配置当成一个可查询的 catalog 表，OpenSearch 把配置当成一份随集群状态广播的不可变 `Settings`。五条工程启示：

1. **配置合并要有明确优先级。** 默认值、模板、请求三层谁覆盖谁写进代码注释，排错才有依据。
2. **校验放在状态变更前。** 早拒绝把失败压成二态，避免半创建状态。
3. **注册表让错误可解释。** `did you mean` 提示把「拼错」变成可自助修复的问题。
4. **不可变 + 整体替换天然可广播。** 分布式系统里，配置变更走状态发布比原地改安全得多。
5. **身份字段参与校验。** UUID 比对是整体替换模式里防止误用的一把锁——配置系统里最危险的不是值错，而是用错对象。
