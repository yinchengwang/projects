---
project: quickwit
feature: index-metadata-snapshot
title: IndexMetadata 配置快照：每次配置变更都生成一个新的元数据版本
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-metastore/src/metastore/index_metadata/mod.rs
    symbols: [IndexMetadata, new, new_with_index_uid, update_index_config, index_config, index_uri]
  - path: quickwit/quickwit-metastore/src/metastore/index_metadata/serialize.rs
    symbols: [VersionedIndexMetadata, IndexMetadataV0_8, V0_8]
  - path: quickwit/quickwit-config/src/index_config/mod.rs
    symbols: [IndexConfig, SearchSettings, prepare_doc_mapping_update, indexing_params_fingerprint]
  - path: quickwit/quickwit-doc-mapper/src/doc_mapping.rs
    symbols: [DocMapping, doc_mapping_uid]
  - path: quickwit/quickwit-proto/protos/quickwit/metastore.proto
    symbols: [UpdateIndex, IndexMetadataRequest]
---

# IndexMetadata 配置快照：每次配置变更都生成一个新的元数据版本

## 先讲个场景

你给一个日志索引加了个默认搜索字段：原来 `search_settings.default_search_fields` 是空的，现在改成 `["message", "service"]`。你调用 `update_index` 提交，返回成功。但你很快发现一个奇怪现象：新发布的 split 按新默认字段查询能命中，而几天前发布的旧 split 好像还是按老规则——某些查询在旧 split 上查不到本该命中的文档。

原因是 quickwit 的查询解释依赖**发布 split 时的配置快照**。`IndexMetadata` 把 `IndexConfig` 整个内联进索引记录，字段映射、索引设置、摄取设置、搜索设置、保留策略全都在里面。读端解释一个 split 的字段类型、默认搜索字段、分词器时，用的是「这个 split 发布时的那份配置」，而不是「现在索引的最新配置」。改配置不会改写已经落盘的 split，只会生成一份新的元数据版本；新旧 split 在不同版本下各自自洽。

这一页讲清楚这份快照长什么样、为什么改映射必须换 `doc_mapping_uid`、以及 `search_settings` 这种「看起来只影响查询」的字段为什么会触发元数据更新。读完你会明白：为什么 quickwit 宁可让同一索引内存在多份配置视图，也不原地修改 split 的解释规则。

## 一句话职责

`IndexMetadata` 是一个索引的完整配置快照：索引身份（`index_uid`）、整份 `IndexConfig`（含 `index_uri`、`doc_mapping`、`search_settings` 等）、每个 source 的 checkpoint、创建时间与 source 表都内联在一条记录里。`update_index_config` 逐字段比较新旧配置，返回是否发生了 mutation；`VersionedIndexMetadata` 用 `#[serde(tag = "version")]` 给快照带版本号，让旧快照能被反序列化并转换到当前结构。

## 机制是什么

### 配置整体内联，不做增量补丁

`IndexMetadata` 的字段只有五个：`index_uid`、`index_config`、`checkpoint`、`create_timestamp`、`sources`。注意没有「配置版本历史」字段——每次更新直接整份替换 `index_config`。`IndexConfig` 自身包含 `index_id`、`index_uri`、`doc_mapping`、`indexing_settings`、`ingest_settings`、`search_settings`、`retention_policy_opt` 七项。改其中任意一项，都生成一份新的 `IndexConfig` 再放进新的 `IndexMetadata`。

这种设计的后果是**配置变更没有就地修改**：老的 split 元数据仍引用老配置，新的 split 用新配置。查询侧解释一个 split 时按它自己的配置视图来，因此同一索引里可以同时存在「按旧映射建的段」与「按新映射建的段」。

### 两个「版本」不是一回事

quickwit 有两个容易混淆的版本概念。`VersionedIndexMetadata` 上的 `version: "0.9"`（带 `0.8`/`0.7` 兼容别名）是**序列化格式版本**，用于反序列化旧快照；`IndexUid` 里的 incarnation id 是**索引身份版本**，索引删除重建后 uid 变化。而配置变更本身没有一个叫 `version` 的递增序号——它靠 `doc_mapping_uid` 的随机 ULID 与整份结构比较来识别「配置是否变了」。

<figure class="wiki-viz" data-viz="quickwit-index-metadata-snapshot-struct" data-kind="struct-layout" data-title="IndexMetadata 里 index_uri、doc_mapping 与 search_settings 的整体内联"></figure>

### 改映射要换 doc_mapping_uid

`prepare_doc_mapping_update` 是配置更新的关键闸门。它先把新映射的 `doc_mapping_uid` 临时替换成当前值，再比较两份 `DocMapping` 是否相等——如果相等就返回 `(new, false)`，表示没有变化。若不等，则要求新映射必须带一个不同的 `doc_mapping_uid`，否则报 `InvalidArgument`。此外还检查 timestamp 字段不能改、tokenizer 必须是旧集合的超集等约束。

为什么这么严格？因为 `doc_mapping_uid` 是 split 与配置之间的绑定键：每个 `SplitAttrs` 都记录产出它的 `doc_mapping_uid`。读端按 split 的 uid 找到对应映射来解释字段。若改了映射内容却复用同一个 uid，读端就会用新规则解释按旧规则写的段，产生静默错误。随机 ULID + 强制不同，等于把「配置版本」编码进 uid。

### update_index_config 的 mutation 判定

`update_index_config` 依次处理五个字段：`doc_mapping` 走 `prepare_doc_mapping_update`，其余四个（`indexing_settings`、`ingest_settings`、`search_settings`、`retention_policy_opt`）直接比较相等性。只要任一字段不同就置 `mutation_occurred = true` 并写回。注意它**不校验权限、不触发重索引**——这些是上层 metastore 服务的事。它只回答一个问题：「这份新配置相对旧配置，有没有实质变化」。

改 `search_settings` 的 `default_search_fields` 会让 `search_settings != index_config.search_settings` 成立，于是 mutation 发生、生成新元数据版本。但因为没有改 `doc_mapping`，`doc_mapping_uid` 保持不变——旧 split 仍能被正确解释，只是查询时的默认字段随读到的配置版本而变。这就是「字段没变但版本号递增」的真实含义：quickwit 里没有一个叫 version 的自增整数在配置变更时递增，变化体现在整份元数据的替换与（映射变更时）uid 的更换上。

### 它不解决什么

- **不改写已存在的 split。** 改配置只影响之后的发布与查询解释，旧 split 的物理文件不动。
- **不做配置回滚。** 元数据被整份替换，没有历史版本链；要回退得重新提交一份旧配置。
- **不自动重索引。** 映射变了，旧 split 不会自动按新映射重建；是否重建由运维决定。
- **不管索引模板。** `IndexTemplate` 是新建索引时的套用规则，与已有索引的 `IndexMetadata` 更新是两条路径。

### 上下游是谁

- **上游**：`UpdateIndex` RPC 带来新的 `IndexConfig`；索引模板在新建时提供初始配置。
- **核心**：`update_index_config` / `prepare_doc_mapping_update` 决定变更是否合法、是否发生 mutation。
- **下游**：metastore 持久化新 `IndexMetadata`；索引管道按 `doc_mapping_uid` 解释文档；查询侧按 split 的 uid 找到对应映射解释字段。

## 数据结构长什么样

### IndexMetadata 的五个字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `index_uid` | `IndexUid` | 索引身份 + incarnation id，删除重建后变化 |
| `index_config` | `IndexConfig` | 整份配置：uri、映射、索引/摄取/搜索设置、保留策略 |
| `checkpoint` | `IndexCheckpoint` | 每个 source 分区的处理位点 |
| `create_timestamp` | `i64` | 索引创建时间（Unix 秒） |
| `sources` | `HashMap<SourceId, SourceConfig>` | 数据源定义表 |

`new(index_config)` 用 `IndexUid::new_with_random_ulid` 生成随机 uid，checkpoint 取默认空值，时间戳取当前 UTC 时间。`index_uri()` 是便捷访问器，直接返回 `index_config.index_uri`。

### IndexConfig 的七个字段

`IndexConfig` 带 `#[serde(deny_unknown_fields)]`——配置里的未知字段会被拒绝，防止拼写错误被静默忽略。它还带 `#[serde(into = "VersionedIndexConfig")]` 与 `try_from`，序列化时走版本化中间结构，与 `IndexMetadata` 的版本包装是两层独立机制。

### 快照里的 source 表

`sources` 是一个 `HashMap<SourceId, SourceConfig>`，把数据源定义也内联进索引元数据。每个 source 的位置进度则单独放在 `checkpoint`（`IndexCheckpoint`）里，按 source 再按分区组织——配置与进度分字段但同记录。新增 source 时 `add_source` 会同时往 checkpoint 里 `add_source`，保证配置表与进度表同步；重复 source_id 返回 `AlreadyExists` 错误。这个细节说明：`IndexMetadata` 不只是「配置快照」，它还是索引级所有可变状态的聚合根。`indexing_params_fingerprint()` 只对 `doc_mapping.doc_mapping_uid` 与 `indexing_settings` 做 SipHash——这是索引管道判断是否要重启的指纹，故意不含 `search_settings`（改搜索设置不影响索引构建）。

### 序列化版本的包装

`VersionedIndexMetadata` 用 `#[serde(tag = "version")]`，当前只有 `V0_8` 一个变体（`rename = "0.9"`，带 `0.8`/`0.7` 别名）。序列化时 `From<IndexMetadata>` 把五个字段摊进 `IndexMetadataV0_8`；反序列化时 `TryFrom` 把 sources 从 `Vec<SourceConfig>` 收拢回 `HashMap`，并检查重复 source_id。`sources` 在 `IndexMetadata` 里是 map、在序列化结构里是 vec——这个转换是版本兼容层存在的原因之一。

### update_index_config 的比较顺序

`doc_mapping` → `indexing_settings` → `ingest_settings` → `search_settings` → `retention_policy_opt`。前者的变更合法性由 `prepare_doc_mapping_update` 把关，后四者只做相等性比较。返回值 `bool` 表示「是否发生 mutation」，调用方据此决定是否持久化新版本。

### SearchSettings 到底有多小

`SearchSettings` 是当前版本里最简单的一个配置结构——只有一个字段 `default_search_fields: Vec<String>`，带 `#[serde(default)]` 与 `deny_unknown_fields`。它小到几乎不值得单独成结构，但被放进 `IndexConfig` 就有明确意义：默认搜索字段是查询期的解释规则，与索引构建无关。把它与 `doc_mapping` 分开，正是为了让「改默认字段」这种轻量变更不需要动映射、不需要换 uid、不需要重建 split。`indexing_params_fingerprint` 只哈希 `doc_mapping_uid` 与 `indexing_settings`、刻意不含 `search_settings`，也从侧面印证了这个定位——改搜索设置不影响索引管道是否重启。

### checkpoint 与配置快照同处一条记录

`IndexMetadata` 把 `checkpoint` 与 `index_config` 放在同一条记录里，意味着「配置」与「摄取进度」在存储层一起读写。这样设计的原因在发布流程：`publish_splits` 既要登记新 split、又要推进 checkpoint，若两者分处不同记录就做不到一次原子提交。把 checkpoint 内联进索引元数据，让「split 可见」与「位点推进」能落到同一个存储事务里——这也是快照结构看似臃肿、实则服务原子性的原因。

<figure class="wiki-viz" data-viz="quickwit-index-metadata-snapshot-diff" data-kind="state-diff" data-title="改 search_settings 前后元数据内容的变化"></figure>

## 怎么实现的

### 第一步：新建索引固化初始快照

`IndexMetadata::new(index_config)` 生成随机 `IndexUid`、空 checkpoint、当前时间戳、空 source 表。这份初始快照把 `IndexConfig` 整体内联，之后所有变更都基于它做整份替换。索引 URI 缺失时 `new` 会 panic——源码注释明确写了这个前提。

### 第二步：更新请求带来新配置

`UpdateIndex` RPC 把新的 `IndexConfig` 交给 metastore。metastore 从存储读出当前 `IndexMetadata`，调用 `update_index_config` 把新配置的五个字段逐个比较写回。注意这里没有「补丁」概念：新配置是调用方提供的完整结构，未提及的字段会用默认值——所以客户端必须先读出当前配置再改，否则会丢字段。

### 第三步：映射更新的三重校验

`prepare_doc_mapping_update` 做三件事：先把新 uid 临时换成旧 uid 比较内容，内容相同则无变化；内容不同则强制要求新 uid ≠ 旧 uid，否则报错；再校验 timestamp 字段不变、tokenizer 集合是旧集合的超集。这些约束保证「旧 split 的解释规则不被破坏」——timestamp 字段参与时间裁剪与保留策略，改了它旧 split 的时间范围就失去意义；tokenizer 缩窄会让旧 split 里按旧 tokenizer 建的 term 无法被查询侧复现。

### 第四步：非映射字段只比相等性

`search_settings` / `indexing_settings` / `ingest_settings` / `retention_policy_opt` 的更新没有额外校验，直接 `!=` 比较。任一不同就写回并标记 mutation。`search_settings` 的改动不触发 `doc_mapping_uid` 变化，也不重建 split——它只改变读端本次查询的解释方式。这就是为什么「改默认搜索字段」不会让旧数据失效：旧 split 的字段映射没变，只是默认搜哪些字段变了。

### 第五步：持久化新版本

metastore 把更新后的 `IndexMetadata` 重新序列化成 `VersionedIndexMetadata`（当前版本 `0.9`）写回存储。文件后端走原子写、Postgres 后端走行更新——具体机制由 metastore 实现决定，`IndexMetadata` 本身不关心。读取时 `try_from` 把旧版本快照转换到当前结构，因此 0.7/0.8 写的历史快照仍能打开。

序列化的另一层是 `IndexConfig` 自己的 `VersionedIndexConfig`——配置结构也用版本化中间体做兼容（比如旧版本把 `doc_mapping_uid` 反序列化成 nil 值）。两层版本包装各管一层：外层管索引记录整体布局，内层管配置字段演进。这种分层让「加一个搜索设置字段」不必改索引记录格式，也让「改记录结构」不影响已有配置的解读。

### 第六步：读端按 split 的配置解释

查询规划阶段从 metastore 拿到索引元数据，结合 split 的 `doc_mapping_uid` 决定用哪份映射解释字段。由于 quickwit 的 split 元数据里带 `doc_mapping_uid`，即使索引当前配置已更新，旧 split 仍能找到与自己匹配的那份映射——前提是配置更新遵守了「改映射换 uid、不改映射保留 uid」的纪律。这份纪律是配置快照机制能自洽运转的核心约定。

实际查询时会从索引元数据里取出 `search_settings.default_search_fields` 作为默认搜索字段列表：用户查询未显式指定字段时，引擎按这份列表展开查询。注意它取的是**当前元数据版本**里的设置，而不是 split 里的——所以改默认字段立刻对新查询生效，不需要等新 split 发布。这也是 `search_settings` 与 `doc_mapping` 的微妙差别：前者是「查询期规则」，跟当前快照走；后者是「写入期规则」，跟 split 自己的 uid 走。理解这个差别，才能解释为什么改默认字段能让旧 split 的查询行为跟着变，而改映射却不能。

### 快照被读到的时机

metastore 的 `IndexMetadataRequest` 与 `IndexesMetadata` 接口让查询节点按索引 uid 拉取当前快照。查询节点通常缓存这份快照，只在变更时刷新——具体刷新策略由调用方决定，`IndexMetadata` 结构本身不带缓存语义。但无论缓存多久，一个关键点不变：读端拿到的永远是一份**完整的、某个时刻的**配置，不会是「新配置的一半 + 旧配置的一半」。整份替换的代价在这里变成收益——读端不需要处理配置字段间的中间状态。

也正因为快照是自包含的，索引节点重启后只要能拉到最新 `IndexMetadata`，就能重建全部解释规则，不必从多个配置表拼装。`index_uri()` 便捷方法直接从内联配置里取存储位置，让 split 定位与配置解释共享同一份来源——这一个字段就体现了「把配置整体内联」带来的简洁：读端一次拉取，什么都不用再猜。

<figure class="wiki-viz" data-viz="quickwit-index-metadata-snapshot-flow" data-kind="flow-chart" data-title="配置更新时逐字段比较与校验的分支"></figure>

## 一次操作里数据怎么变

给一个已存在的索引改 `search_settings.default_search_fields`，从空改成 `["message"]`：

| 步 | 对象 | 关键字段 | 结果 |
|---|---|---|---|
| 0 | 当前 IndexMetadata | uid=U1, search_fields=[], doc_mapping_uid=D1 | 从存储读出 |
| 1 | 新 IndexConfig | search_fields=["message"], 其余同旧 | 调用方构造完整配置 |
| 2 | `update_index_config` | `doc_mapping` 内容相同 → mutation=false；`search_settings` 不同 → mutation=true | 写回新 search_settings |
| 3 | 新 IndexMetadata | uid=U1（不变）, search_fields=["message"], doc_mapping_uid=D1 | 整份替换 |
| 4 | 序列化 | `VersionedIndexMetadata::V0_8`，version="0.9" | 写回 metastore |
| 5 | 后续查询 | 按新默认字段搜索，旧 split 的 D1 映射仍有效 | 配置生效 |

这张表刻意不画「版本号自增」这一列，因为 quickwit 根本没有这样的字段。发生变化的只有 `index_config` 整份结构：第 3 步写回的新快照与第 0 步的唯一差别就是 `search_settings.default_search_fields` 从空列表变成 `["message"]`。`index_uid`、`doc_mapping_uid`、`checkpoint` 三个字段原样保留——这正是「配置快照替换」而非「版本号递增」的具体表现。

注意 uid 与 doc_mapping_uid 都没变——变的是 `index_config` 整份结构里的一项。若第 2 步改的是 `doc_mapping` 且新映射没带新 uid，`prepare_doc_mapping_update` 会在第 2 步直接报错，整次更新失败。

### 两种变更路径的对比

把「改 search_settings」与「改 doc_mapping」放在一起看，能看清快照机制的边界。前者：新 uid 等于旧 uid，新 doc_mapping_uid 等于旧值，`update_index_config` 返回 `mutation=true` 是因为 search_settings 不等；持久化后旧 split 的映射解释完全不受影响，查询侧只是默认字段变了。后者：新映射必须带一个随机生成的新 doc_mapping_uid，否则 `prepare_doc_mapping_update` 直接报 `InvalidArgument`；持久化后新 split 用新 uid 产出，旧 split 仍带旧 uid，查询侧靠 split 自带的 uid 区分两份映射。两条路径共用同一份 `IndexMetadata` 结构与同一套序列化，但一个「无感生效」、一个「必须换身份」——分界线就是 `doc_mapping_uid`。

### version 字段的三个角色

序列化包装上的 `version="0.9"` 只解决「旧快照怎么读」；`IndexUid` 的 incarnation 解决「索引是不是同一个」；`doc_mapping_uid` 解决「字段按哪份规则解释」。三者都不自增、都不参与「配置版本」比较。把这三个问题分开，是 quickwit 能同时做到「配置可演进、索引可重建、split 可自解释」的前提。

### 配置快照与 split 的关系

每个 split 的 `SplitAttrs` 带 `doc_mapping_uid`，记录它产出时用的映射版本。查询一个 split 时，若索引当前配置的 uid 与 split 的 uid 不同，说明映射更新过——quickwit 依赖「映射变更必须换 uid」的约定，让读端能区分不同映射版本的 split。改 `search_settings` 不动 uid，所以新旧 split 共享同一份映射解释，只是查询时的默认字段不同。

## 关键取舍

**整份替换 vs 增量补丁。** 好处是配置自包含、读端一次拿到完整视图；代价是客户端必须读-改-写完整配置，且没有配置历史链。`IndexConfig` 的 `deny_unknown_fields` 部分缓解了「漏字段」问题——未知字段直接报错而不是静默丢弃。

**uid 绑定 vs 版本号。** 用随机 ULID 绑定 split 与映射，比自增版本号更适合分布式环境（各索引节点独立生成、无冲突）。代价是 uid 不携带顺序信息，想知道「哪个映射更新」要查元数据时间或比较哈希。

**映射变更严格校验 vs 灵活更新。** `prepare_doc_mapping_update` 要求换 uid、timestamp 字段不变、tokenizer 超集——这些约束挡住了会破坏旧 split 的变更，代价是某些「本来安全」的修改也被拒。这是「旧数据不能被新规则误读」这条正确性底线换来的。

## 边界与常见误解

**误解一：以为改配置有自增版本号。** 没有。`version` 字段是序列化格式版本（0.9），配置变更靠整份 `IndexConfig` 替换与 `doc_mapping_uid` 变化体现。

**误解二：以为 `IndexUid` 变化代表配置更新。** 不是。`IndexUid` 的 incarnation id 在索引删除重建时变化；更新配置保留同一个 uid。

**误解三：以为改 `search_settings` 要重建索引。** 不需要。它不改映射、不动 uid、不重写 split，只改变读端解释。真正需要重建的是 `doc_mapping` 变化且希望旧 split 按新映射重新索引时——那也不是自动发生的。

**误解四：以为 `update_index_config` 会校验并拒绝非法配置。** 它只处理映射的 uid/timestamp/tokenizer 约束，其余字段只做相等性比较。完整配置校验在 metastore 的调用方（如 `UpdateIndex` 服务层）完成。

**误解五：以为 `sources` 在磁盘上是 HashMap。** 在内存结构里是 `HashMap<SourceId, SourceConfig>`，序列化结构 `IndexMetadataV0_8` 里是 `Vec<SourceConfig>`，`try_from` 时按 source_id 重建 map 并查重。

**误解六：以为 `V0_8` 这个 Rust 变体名对应磁盘上的 version 值 0.8。** 不是。变体名是历史命名，`#[serde(rename = "0.9")]` 才是当前写出的版本字符串，且同时带 `0.8`/`0.7` 的兼容别名——老快照读到的是同一个变体。

**误解七：以为 default_search_fields 是 split 的属性。** 不是。它属于 `IndexConfig.search_settings`，是查询期规则，取自索引当前元数据；split 自身只带 `doc_mapping_uid`，绑定的是写入期映射。把两者混在一起会得出「改默认字段要等新 split」的错误结论。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-metastore/src/metastore/index_metadata/mod.rs` | `IndexMetadata` | 五个字段的快照结构 |
| 同上 | `update_index_config` | 逐字段比较、决定 mutation |
| `quickwit/quickwit-metastore/src/metastore/index_metadata/serialize.rs` | `VersionedIndexMetadata` | `#[serde(tag = "version")]` 版本包装 |
| `quickwit/quickwit-config/src/index_config/mod.rs` | `IndexConfig` | 七字段整份配置 |
| 同上 | `prepare_doc_mapping_update` | 映射更新的 uid/timestamp/tokenizer 校验 |
| `quickwit/quickwit-doc-mapper/src/doc_mapping.rs` | `doc_mapping_uid` | split 与配置的绑定键 |
| `quickwit/quickwit-proto/protos/quickwit/metastore.proto` | `UpdateIndex` | 配置更新 RPC |

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit-metastore` 与 `quickwit-config` 的实现。
- [Quickwit 文档：Index configuration](https://quickwit.io/docs/configuration/index-config)：`IndexConfig` 各字段的语义。
- [Quickwit 文档：Metastore](https://quickwit.io/docs/concepts/architecture)：索引元数据与 split 的关系。

## 与主核 / AI 的关系

主核的 catalog 用系统表存放可查询的 schema，变更可以原地更新并带版本；quickwit 用「整份配置快照 + uid 绑定 split」让分布式索引节点各自无冲突地解释数据。三条启示：

1. **配置即快照。** 把整份配置内联进每条索引记录，读端一次拿到自洽视图，避免「配置读到一半被改」。给 agent 设计配置系统时，快照比增量补丁更可推理。
2. **用 ULID 绑定数据与规则。** 随机 uid 比自增版本号更适合分布式，且强制「改规则换 uid」把静默误读变成显式报错。
3. **区分三类版本。** 序列化格式版本、索引身份版本、映射版本各管一件事；混为一谈会让「改配置」与「重建索引」的边界模糊。
