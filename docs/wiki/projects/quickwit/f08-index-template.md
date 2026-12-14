---
project: quickwit
feature: index-template
title: 索引模板 IndexTemplate：按名字模式匹配并批量约束新建索引
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-config/src/index_template/mod.rs
    symbols: [IndexTemplate, apply_template, validate, index_id_patterns, priority, doc_mapping_uid]
  - path: quickwit/quickwit-config/src/index_template/serialize.rs
    symbols: [VersionedIndexTemplate, IndexTemplateV0_8, deny_unknown_fields]
  - path: quickwit/quickwit-config/src/lib.rs
    symbols: [validate_identifier, validate_index_id_pattern]
  - path: quickwit/quickwit-metastore/src/metastore/file_backed/index_template_matcher.rs
    symbols: [IndexTemplateMatcher, InnerMatcher, cmp_by_priority_desc, find_match]
  - path: quickwit/quickwit-metastore/src/metastore/file_backed/index_id_matcher.rs
    symbols: [IndexIdMatcher, try_from_index_id_patterns, is_match, build_regex, negative_matcher]
  - path: quickwit/quickwit-metastore/src/metastore/file_backed/mod.rs
    symbols: [find_index_template_matches, template_matcher, IndexTemplateMatch]
  - path: quickwit/quickwit-control-plane/src/control_plane.rs
    symbols: [apply_index_template_match, find_index_template_matches]
---

# 索引模板 IndexTemplate：按名字模式匹配并批量约束新建索引

## 先讲个场景

你要为一个日志平台接一百个微服务，每个服务的索引名形如 `logs-orders-2026`、`logs-payments-2026`。它们需要完全一样的字段映射、分片数和保留策略——如果每次都手工写一份索引配置，一百个服务就是一百份复制粘贴，改一次字段要改一百处。索引模板就是为这种场景准备的：运维写一份模板，声明「所有 `logs-*` 的索引都按这套映射和设置创建」，之后再有服务上线，只要索引名匹配，系统会自动把模板套到新索引上。

更关键的是，模板只在**创建索引那一刻**生效。它不是一个持续约束运行期索引的「策略对象」——索引建好之后，模板改了，老索引不会跟着变。这与很多人第一眼的直觉相反：模板不是继承关系，而是一次性展开。理解这一点，才能明白为什么 quickwit 的模板系统不复杂——它本质上只是「按名字查配置 + 填默认值」的一次性动作。

这一页讲清楚这个动作的完整链路：模板长什么样、索引名怎么匹配、多个模板撞车时谁说了算、模板字段与显式配置怎么合并、以及为什么「套模板」这件事被放在 control plane 而不是索引创建 API 里。读完你会明白：模板为什么能批量约束索引，却不会变成运行期的隐藏依赖。

## 一句话职责

`IndexTemplate` 按 `index_id_patterns`（支持 `-` 前缀的排除模式）匹配索引名，多个命中时按 `priority` 降序 / `template_id` 升序取第一个，再由 `apply_template` 把 `doc_mapping`、`indexing_settings`、`ingest_settings`、`search_settings`、`retention` 展开成一份 `IndexConfig`，在 control plane 的 `get_or_create_open_shards` 路径里自动创建索引。

## 机制是什么

### 模板是一份「可展开的配置骨架」

`IndexTemplate` 定义在 `quickwit-config` crate 的 `index_template/mod.rs`。它的字段分两类：一类是模板自身的元数据——`template_id`（模板名）、`index_id_patterns`（匹配的索引名模式列表）、`priority`（优先级）、`description`（说明）、`index_root_uri`（索引根路径）；另一类是真正要展开的配置字段——`doc_mapping`、`indexing_settings`、`ingest_settings`、`search_settings`、`retention_policy_opt`。后一类字段名与 `IndexConfig` 一一对应，`apply_template` 就是把它们搬到新索引上。

注意 `index_root_uri` 的处理：它是模板字段里唯一一个会被「 join 索引名」的字段，实际索引 URI 等于 `index_root_uri`（或集群默认的 `default_index_root_uri`）拼上 `index_id`。这解释了为什么 `test_index_template_apply` 里设置 `index_root_uri = Some("ram:///indexes")` 后，`logs-foo` 落到 `ram:///indexes/logs-foo`；把 `index_root_uri` 置空后，则落到集群默认的 `s3://test-bucket/indexes/logs-bar`。模板既能规定根路径，也能沿用集群默认。

### 匹配发生在 metastore，展开发生在 control plane

模板匹配的入口是 metastore RPC `FindIndexTemplateMatches`：control plane 把一批尚未存在的 `index_ids` 一次性发过去，metastore 返回每个索引命中的模板（序列化后的 `index_template_json` 与 `template_id`）。文件后端用内存里的 `IndexTemplateMatcher` 做线性搜索，Postgres 后端用一条 SQL 查询。两种后端给出相同形状的 `IndexTemplateMatch`，control plane 侧完全不关心匹配是怎么实现的。

展开则发生在 control plane 的 `apply_index_template_match`：它把 `index_template_json` 反序列化成 `IndexTemplate`，调用 `apply_template(index_id, default_index_root_uri)` 得到 `IndexConfig`，再用 `CreateIndexRequest::try_from_index_and_source_configs` 连 source 一起建索引。把这个动作放在 control plane 而不是索引创建 API，是因为触发点是「写入请求带来一个还不存在的索引名」——control plane 是第一个知道这件事的组件，它负责把「按模板自动建索引」补上，再走正常的 `metastore.create_index`。

### 匹配规则：glob 模式 + 负向排除

index ID 模式的语义写在 `IndexIdMatcher` 的注释里：不含 `*` 的模式按精确匹配；含 `*` 的模式把 `*` 替换成 `.*`、其他正则元字符全部转义，再编译成 `RegexSet`。此外，以 `-` 开头的模式是**负向模式**——它从匹配结果里排除索引名。这与模板 YAML 里的写法一致：`index_id_patterns: ["logs-*", "-logs-internal"]` 表示匹配所有 `logs-*` 但排除 `logs-internal`。

`try_from_index_id_patterns` 要求至少有一个正向模式，否则返回 `InvalidArgument`。`is_match` 的判定是 `positive_matcher.is_match(index_id) && !negative_matcher.is_match(index_id)`——正向命中且负向不命中才算匹配。负向模式单独放在 `negative_matcher` 这个 `RegexSet` 里，整组一起判断，不存在「前一个正向命中被后一个负向覆盖」这种顺序依赖。

模式串本身也有校验：`validate_index_id_pattern` 要求字符集匹配 `[a-zA-Z*][a-zA-Z0-9-_\.\*]{0,254}`，且禁止 `**`。这条规则让模式保持简单——不允许「多个星号」这种等价形式。模板的 `template_id` 走 `validate_identifier`，要求以字母开头、长度 3–255、只允许字母数字与 `-_.`。

### 多个模板撞车：优先级降序 + 模板名升序

`IndexTemplateMatcher` 维护一个 `inner_matchers` 列表，每个元素包着 `template_id`、`priority` 与编译好的 `IndexIdMatcher`。构造与插入时都会调用 `sort_by_priority_desc`，用 `InnerMatcher::cmp_by_priority_desc` 按 `(-priority, template_id)` 排序。`find_match` 做线性搜索，返回第一个命中的 `template_id`。源码注释坦白说这个算法是 naive 的，模板多了应当改进——但当前规模下够用。

优先级规则的含义很具体：两个模板都匹配同一个索引名时，`priority` 大的赢；优先级相同则 `template_id` 字典序小的赢。源文件测试 `test_index_template_matcher` 专门验证这一点：`test-template-foobar` 的优先级是 200、模式 `test-index-foobar*`，插入后 `test-index-foobar` 从原本匹配 `test-template-foo`（优先级 100）变成匹配 `test-template-foobar`；删掉高优先级模板后，又回落到 `test-template-foo`。Postgres 后端的 `find.sql` 用 `SELECT DISTINCT ON (index_id) ... ORDER BY index_id, -priority, template_id ASC` 表达同样的选择逻辑。

<figure class="wiki-viz" data-viz="quickwit-index-template-match-graph" data-kind="graph-relate" data-title="模板匹配规则与新建索引的套用路径"></figure>

### 展开时每个索引拿到独立的 doc_mapping_uid

`apply_template` 有一行看似不起眼但很关键的代码：它先 `let mut doc_mapping = self.doc_mapping.clone()`，然后把 `doc_mapping.doc_mapping_uid = DocMappingUid::random()`。注释写着「Ensure that the doc mapping UID is truly unique per index」。这意味着即使一百个索引由同一份模板展开，它们的 `doc_mapping_uid` 也各不相同——前文 f05 讲过，这个 uid 是索引元数据版本的一部分，用来判断映射是否变化。如果模板直接共享一个 uid，改模板后所有索引会被误判成「映射未变」。

展开只发生在创建时：模板字段被复制到 `IndexConfig` 后，索引就与模板解耦了。后续修改模板不会回写已有索引——这与「模板是配置骨架而非继承父类」的定位一致。

### 文件后端与 Postgres 后端的两条查询路径

文件后端的 `find_index_template_matches` 持有状态读锁，对每个待查 `index_id` 调 `template_matcher.find_match`，命中后再从 `templates` map 里取出模板、序列化成 JSON，组装成 `IndexTemplateMatch`。Postgres 后端则用 `find.sql` 一次查询多个 `index_id`：把索引名数组 `unnest` 成临时表，与 `index_templates` 按 `positive_index_id_patterns` / `negative_index_id_patterns` 做 `LIKE ANY` 连接，再用 `DISTINCT ON` 选优先级最高者。两条路径返回 identical 的 `FindIndexTemplateMatchesResponse`，control plane 无需区分。

### 模板的增删改查也走 metastore

REST 层 `template_api/rest_handler.rs` 提供五个 handler：`create_index_template_handler`、`get_index_template_handler`、`update_index_template_handler`、`delete_index_template_handler`、`list_index_templates_handler`。它们只做两件事——反序列化请求体、调用 `validate()`、再转发给对应的 metastore RPC；模板本体以 JSON 字符串存在 metastore 里。注意 `update_index_template` 实际调用的是 `create_index_template` RPC（带 overwrite 语义），这是 API 层对 metastore 接口的复用。

## 数据结构长什么样

### VersionedIndexTemplate 的类型标签

模板的序列化形态是 `VersionedIndexTemplate`，一个带 `#[serde(tag = "version")]` 的枚举。当前只有一个变体 `V0_8(IndexTemplateV0_8)`，但通过 `#[serde(alias = "0.7")]` 与 `#[serde(alias = "0.8")]` 接受旧版本号，实际写出时统一为 `version: "0.9"`。这与索引元数据、split 元数据的版本化策略一样：读旧版本，写新版本。

`IndexTemplateV0_8` 带 `#[serde(deny_unknown_fields)]`，未知字段会直接反序列化失败——写错一个字段名不会被静默忽略。`retention` 字段在内部叫 `retention_policy_opt`，通过 `#[serde(rename = "retention")]` 暴露给用户。

### IndexTemplate 的字段布局

| 字段 | 类型 | 作用 |
|---|---|---|
| `template_id` | `String` | 模板唯一标识，走 `validate_identifier` |
| `index_id_patterns` | `Vec<String>` | glob 模式列表，`-` 前缀为排除 |
| `index_root_uri` | `Option<Uri>` | 索引根路径，空则用集群默认 |
| `priority` | `usize` | 多模板命中时的选择依据 |
| `description` | `Option<String>` | 纯说明，不参与逻辑 |
| `doc_mapping` | `DocMapping` | 字段映射，展开时深拷贝并换新 uid |
| `indexing_settings` | `IndexingSettings` | 索引器设置 |
| `ingest_settings` | `IngestSettings` | 摄取设置 |
| `search_settings` | `SearchSettings` | 搜索设置 |
| `retention_policy_opt` | `Option<RetentionPolicy>` | 保留策略 |

前五个是模板自身的元数据，后五个是要展开到索引的配置。`#[serde(default)]` 让后四个配置字段在缺省时取各自类型的默认值——模板可以只写 `doc_mapping` 而不写其他设置。`doc_mapping` 本身没有 `default`，它是模板必填字段：没有字段映射就无法构造 `IndexConfig`。

这套字段布局反映了一个边界：模板只负责「索引的配置」，不负责「索引的身份与状态」。`index_id` 由请求给出、`index_uri` 由根路径拼出、`doc_mapping_uid` 每次随机生成——这些都不属于模板。而 `SplitState`、`checkpoint`、`delete_opstamp` 这类运行期状态更不会出现在模板里，它们是索引创建后才由 metastore 维护的。模板是纯粹的「创建输入」，不是运行期对象的快照。

### 从模板到索引配置的字段映射

`apply_template` 构造 `IndexConfig` 时逐字段复制：

- `index_id` ← 请求里的索引名（参数）
- `index_uri` ← `index_root_uri.or(default).join(index_id)`
- `doc_mapping` ← 模板的深拷贝，但 `doc_mapping_uid` 换成随机值
- `indexing_settings` / `ingest_settings` / `search_settings` / `retention_policy_opt` ← 原样克隆模板字段

这里没有「字段级合并」——比如用户显式传了一个部分配置，模板不会只填缺失字段。模板的输入是「索引名 + 集群默认根路径」，输出是一份完整的 `IndexConfig`。所谓「显式配置优先于模板」在这个系统里体现为：不走模板路径的 `create_index` API 完全不查模板，走模板路径的自动创建则全盘采用模板值。

<figure class="wiki-viz" data-viz="quickwit-index-template-apply-diff" data-kind="state-diff" data-title="模板套用前后索引配置字段的差异"></figure>

### 匹配结果的 IndexTemplateMatch

metastore 返回的 `IndexTemplateMatch` 含三个字段：`index_id`（被匹配的索引名）、`template_id`（胜出的模板名）、`index_template_json`（序列化后的模板）。control plane 拿到后立刻反序列化，不需要再查一次 metastore——模板内容随匹配结果一起返回，这是为了减少往返。

### 测试揭示的行为边界

`test_index_template_validate` 展示四类校验失败：空 `template_id`、空 `index_id_patterns`、空模式串、格式错误的 `retention_policy`。`test_metastore_find_index_template_matches` 展示三个匹配案例：`test-index-foo` 命中 `foo` 模板；`test-index-fool` 被负向模式 `-test-index-fool` 排除，返回空；`test-index-foobar` 同时匹配 `foo`（200）与 `foobar`（100）模板，因优先级高而选 `foo`。这三条断言把「正向、排除、优先级」三种规则钉死在测试里。

## 怎么实现的

### 第一步：模板创建请求进入 REST 层

`create_index_template_handler` 接收 `VersionedIndexTemplate` 请求体，先转成 `IndexTemplate`、调 `validate()`，再序列化成 JSON 字符串填入 `CreateIndexTemplateRequest`。`validate()` 依次检查：模板 ID 合法、模式列表非空、每个模式合法、`validate_index_config` 校验映射/索引/搜索/保留策略的交叉约束。`validate_index_config` 是索引配置的统一校验入口——模板与直接建索引用的是同一套规则，不存在「模板能写出非法配置、直接建索引却不行」的缝隙。

### 第二步：metastore 持久化模板

文件后端把模板存进 `Manifest.templates`（一个 `HashMap<IndexTemplateId, IndexTemplate>`），并通过 `State.template_matcher` 维护编译好的匹配器。`insert` 一个新模板时会重新编译该模板的 `IndexIdMatcher` 并插入列表，再重排优先级。`remove` 则按 `template_id` 从列表里 `retain` 掉。Postgres 后端把模板 JSON 与拆出的正/负模式数组存进 `index_templates` 表，`find.sql` 直接用 SQL 的 `LIKE ANY` 做匹配，不需要在内存里编译正则。

### 第三步：写入请求触发自动建索引

control plane 处理 `get_or_create_open_shards` 时，对每个 subrequest 先查 `self.model.index_uid(&subrequest.index_id)`。若索引不存在，就把 `index_id` 收进待查列表；全部收集完后，一次性发 `FindIndexTemplateMatchesRequest { index_ids }` 给 metastore。这是批处理——一百个新索引一次 RPC 就能拿到全部匹配结果，而不是一百次往返。

### 第四步：匹配与优先级选择

文件后端在锁内遍历 `index_ids`，对每个调 `template_matcher.find_match`（线性扫描已按优先级排好序的 `inner_matchers`，返回第一个 `is_match` 为真的模板）。Postgres 后端用 `find.sql` 的 `DISTINCT ON (index_id)` 与 `ORDER BY -priority, template_id ASC` 做同样的选择。两条路径都返回 `Vec<IndexTemplateMatch>`，没有匹配到的 `index_id` 不出现在结果里——control plane 对它们不做任何事，后续流程会因索引不存在而按既有逻辑处理。

### 第五步：展开模板，自动创建索引

对每个 `IndexTemplateMatch`，`apply_index_template_match` 反序列化模板、调用 `apply_template`，得到 `IndexConfig`。源码注释指出这里有个刻意的简化：模板创建的索引禁用 ingest V1，source 固定为 `[SourceConfig::ingest_v2(), SourceConfig::cli()]`。接着用 `CreateIndexRequest::try_from_index_and_source_configs` 构造请求，把多个 `create_index` future 放进 `FuturesUnordered` 并发执行。注释也坦白：当前若某个模板应用失败会让整个操作失败，作者计划改成部分失败——这是已知的可改进点。

### 第六步：模板与索引生命周期的解耦

索引一旦创建，就带着展开后的 `IndexConfig` 独立存在。它不知道自己来自哪个模板，`IndexMetadata` 里没有 `template_id` 字段。所以：改模板不影响老索引；删模板不影响已建索引；同一模板展开的索引之间除了配置相同，没有任何运行期联系。这种设计让模板退化成「创建时的便捷入口」，而不是一个需要维护继承关系的活对象——这正好符合它「批量约束新建索引」的职责边界。

### 为什么校验分两层

模板创建时 `validate()` 会把配置校验一遍，展开时 `apply_template` 不再校验——因为模板已经保证合法。但 `validate_index_config` 对 `index_root_uri` 的拼接不做校验：`Uri::join` 在展开时才执行，若 `index_id` 含非法字符，会在 `apply_template` 里报错。control plane 把这个错误包装成 `MetastoreError::Internal { message: "failed to apply index template" }`。这是一处「创建时校验配置、展开时校验参数」的分工。

### 为什么不用「字段级覆盖」

考虑另一种设计：用户显式传的配置只覆盖模板的部分字段。quickwit 没有这么做，原因是自动建索引的触发点根本没有「用户显式配置」——control plane 看到的只有索引名，所有配置都来自模板或集群默认。引入字段级合并需要一个「部分配置」的数据结构，而当前场景里没有它的输入源。保持「全盘展开」让实现保持简单，也让行为可预测：给定模板与索引名，得到的 `IndexConfig` 是确定的。

### 负向模式为什么用独立 RegexSet

`IndexIdMatcher` 把正向与负向模式分别编译成两个 `RegexSet`，`is_match` 要求正向命中且负向不命中。若把负向模式混进同一个 `RegexSet`，就没法表达「排除」——正则集合是并集语义。分成两组后，负向模式之间也是并集：任一负向模式命中就排除。这与 Postgres 后端的 `cardinality(negative_index_id_patterns) = 0 OR index_id NOT LIKE ANY (negative...)` 完全等价——空负向集合时视为不排除。

### 优先级排序的稳定性

`cmp_by_priority_desc` 用 `.reverse()` 把默认的升序比较反转成降序，再用 `.then_with(|| template_id.cmp(...))` 打破平局。排序在 `try_from_index_templates` 与 `insert` 后都会执行，用 `sort_unstable_by`。因为比较器 total ordered（优先级 + 模板名唯一），不稳定排序不会造成相同优先级、相同模板名的歧义。模板 ID 唯一由 metastore 保证，所以这个比较器是全序。

### 从「匹配」到「创建」的错误传播

`find_index_template_matches` 在文件后端需要持读锁遍历模板，并用 `expect("template should exist")` 断言匹配器返回的 `template_id` 在 `templates` map 里一定存在。这是一条不变量：匹配器是从同一份模板集合构造的，若出现不一致说明状态损坏，直接 panic 比静默返回错误更安全。control plane 侧的错误处理则温和得多——`apply_index_template_match` 的失败被包装成 `MetastoreError::Internal`，由上层决定是否中断整批。

<figure class="wiki-viz" data-viz="quickwit-index-template-control-plane-flow" data-kind="flow-chart" data-title="control plane 中模板匹配与自动建索引的分支"></figure>

## 一次操作里数据怎么变

以「写入 `logs-orders-2026`，索引不存在，有两个模板 `logs-common`（priority 10，模式 `logs-*`）与 `logs-orders`（priority 100，模式 `logs-orders*`）」为例：

| 步 | 组件 | 状态变化 |
|---|---|---|
| 0 | 运维 | 创建两个模板，metastore 按优先级排好（orders 在前） |
| 1 | control plane | 查 `model.index_uid("logs-orders-2026")` → None |
| 2 | control plane | 发 `FindIndexTemplateMatchesRequest{["logs-orders-2026"]}` |
| 3 | metastore | 文件后端线性扫描：`logs-orders` 模式先命中，返回该模板 JSON |
| 4 | control plane | 反序列化 → `apply_template` → `IndexConfig`（新 `doc_mapping_uid`） |
| 5 | control plane | 构造 `CreateIndexRequest`，并发调用 `create_index` |
| 6 | metastore | 新索引 `logs-orders-2026` 出现，source 为 ingest_v2 + cli |
| 7 | 后续写入 | 索引已存在，不再查模板 |

第 3 步是优先级决胜点：若只配 `logs-common`，它会命中；加了 `logs-orders` 且优先级更高后，改用后者。第 7 步说明模板是一次性动作——索引建好后，再改这两个模板都不会影响它。还要注意第 5 步的并发语义：一批缺失索引各自展开、各自创建，它们之间的成功与失败互不影响（尽管源码注释坦白说当前任一个失败会中断整批，这是计划改进的点）。从用户视角，整个过程发生在一次写入请求里——应用方只管往 `logs-orders-2026` 写数据，模板匹配与索引创建都在 control plane 内部完成，不需要调用方先手工建索引。这正是模板「批量约束新建索引」的价值：新服务上线时，运维不必预先为它建索引，只需保证它的名字落进某个模板的模式范围。

### 负向模式生效的一次操作

若 `logs-common` 的模式是 `["logs-*", "-logs-internal*"]`，写入 `logs-internal-metrics` 时：正向 `logs-*` 命中，负向 `logs-internal*` 也命中，`is_match` 返回 false，模板不匹配。若此时没有其他模板，metastore 返回空匹配列表，control plane 不自动建索引——写入会因索引不存在而走既有失败路径。负向模式不是「回退到默认配置」，而是「不让这个模板参与匹配」。

### 优先级相同的一次操作

若两个模板优先级都是 100，`cmp_by_priority_desc` 的第二关键字 `template_id` 决定胜负：`logs-a` 会排在 `logs-b` 前面。Postgres 侧的 `ORDER BY ... template_id ASC` 给出同样结果。这保证两种后端对同一组模板给出相同选择——否则同一份配置在文件版与 Postgres 版集群上会展开出不同索引，这是不可接受的。

### 模板展开的 uid 独立性

同一份模板展开 `logs-orders-2026` 与 `logs-payments-2026`，两次 `apply_template` 各生成一个随机 `DocMappingUid`。f05 讲过，`doc_mapping_uid` 是判断映射是否变化的关键字段——若两个索引共享 uid，改其中一个的映射可能被误判成「另一个也没变」。独立 uid 让每个索引的映射版本可以独立演化。

## 关键取舍

**一次性展开 vs 运行期继承。** 模板只在建索引时展开，不维护模板与索引的关联。换来的是极简的实现——没有继承链、没有模板变更的传播逻辑，代价是改模板不影响老索引。对「批量约束新建索引」这个目标而言，这个取舍是合适的。

**线性搜索 vs 索引结构。** 文件后端的 `IndexTemplateMatcher.find_match` 是线性扫描，源码注释承认模板多了要改进。当前模板数量不大（一个集群通常几份到几十份），线性搜索的常数极小，比维护 trie 或倒排索引简单。Postgres 后端则把匹配下推到 SQL，用 `LIKE ANY` + `DISTINCT ON` 让数据库做这件事——两种后端在「简单 enough」与「利用数据库能力」之间各自取舍。

**全盘展开 vs 字段级覆盖。** 自动建索引没有用户输入的部分配置，所以模板必须提供完整配置。全盘展开让行为确定、实现简单，代价是无法表达「用户给一点、模板补其余」——这在当前触发路径里没有需求。

**严格校验 vs 宽松兼容。** `IndexTemplateV0_8` 用 `deny_unknown_fields`，拼错字段直接失败；`validate_index_id_pattern` 禁止 `**`，逼用户写简单模式。这些严格性把配置错误挡在模板创建阶段，代价是兼容性差——但它让运行期行为可预测。

## 边界与常见误解

**误解一：以为改模板会更新已有索引。** 不会。索引创建后与模板完全解耦，`IndexMetadata` 里没有 `template_id`。模板的生命周期只覆盖「建索引那一刻」。

**误解二：以为负向模式是「回退默认配置」。** 不是。`-logs-internal*` 只是让这个模板不参与匹配；若没有其他模板命中，索引不会自动创建。

**误解三：以为多个模板命中会合并字段。** 不会。按 `(-priority, template_id)` 排序后只取第一个胜出模板，其余完全忽略。

**误解四：以为 `index_root_uri` 会被所有索引共享。** 不会。它是模板字段，但展开时会在末尾拼上 `index_id`；未设置时才用集群默认根路径。

**误解五：以为模板里的 `doc_mapping` 会被多个索引共享同一份 uid。** 不会。`apply_template` 每次都克隆并生成新 `DocMappingUid`，注释明确要求「truly unique per index」。

**误解六：以为模板展开发生在索引创建 API 里。** 不是。它发生在 control plane 处理 `get_or_create_open_shards` 的路径上，由「索引不存在」这个条件触发；直接调用 `create_index` 不查模板。

**误解七：以为 Postgres 与文件后端的匹配算法一致。** 结果一致，实现不同。文件后端用内存 `RegexSet` 线性扫描，Postgres 后端用 `find.sql` 的 `LIKE ANY` + `DISTINCT ON`。前者胜在简单，后者把选择下推给数据库。

**误解八：以为写错模板字段名会被忽略。** 不会。`IndexTemplateV0_8` 带 `deny_unknown_fields`，未知字段直接反序列化失败；空 `template_id`、空模式列表、非法 `retention` 也都在 `validate()` 里被拒绝。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-config/src/index_template/mod.rs` | `IndexTemplate` / `apply_template` / `validate` | 模板结构、展开与校验 |
| 同上 | `index_id_patterns` / `priority` / `doc_mapping_uid` | 匹配模式、优先级与 uid 独立性 |
| `quickwit/quickwit-config/src/index_template/serialize.rs` | `VersionedIndexTemplate` / `IndexTemplateV0_8` | 版本化序列化与严格字段 |
| `quickwit/quickwit-config/src/lib.rs` | `validate_identifier` / `validate_index_id_pattern` | 模板名与模式串的校验规则 |
| `quickwit/quickwit-metastore/src/metastore/file_backed/index_template_matcher.rs` | `IndexTemplateMatcher` / `cmp_by_priority_desc` / `find_match` | 文件后端的优先级匹配 |
| `quickwit/quickwit-metastore/src/metastore/file_backed/index_id_matcher.rs` | `IndexIdMatcher` / `is_match` / `build_regex` | glob 与负向模式的正则编译 |
| `quickwit/quickwit-metastore/src/metastore/file_backed/mod.rs` | `find_index_template_matches` / `IndexTemplateMatch` | 文件后端的匹配 RPC |
| `quickwit/quickwit-control-plane/src/control_plane.rs` | `apply_index_template_match` / `find_index_template_matches` | 自动建索引的触发与展开 |

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit-config/index_template` 与 control plane 的自动建索引路径。
- [Quickwit 文档：索引模板](https://quickwit.io/docs/configuration/index-template)：模板配置的用户侧说明。
- [Quickwit 文档：索引配置](https://quickwit.io/docs/configuration/index-config)：`IndexConfig` 各字段的含义。

## 与主核 / AI 的关系

主核用「建表 DDL + catalog 事务」管理结构化定义；quickwit 用「一次性展开的模板 + metastore 里的 IndexConfig」管理索引定义。三条启示：

1. **配置模板应是一次性动作，而不是运行期继承。** 继承链会带来变更传播与版本兼容问题；一次性展开把复杂度留在创建时，让运行期对象保持简单。AI 系统里给 agent 批量生成配置时，同样的原则适用。
2. **匹配规则要同时表达「包含」与「排除」。** quickwit 用正向/负向两个 `RegexSet` 实现，Postgres 侧用 `LIKE ANY` + `NOT LIKE ANY`——两种后端语义一致。给规则引擎设计模式匹配时，排除语义必须是一等公民。
3. **优先级决胜要全序。** `(-priority, template_id)` 保证任意两个模板都能比出高下，文件版与 SQL 版给出相同结果。分布式系统里，「同一输入在不同后端得到不同结果」是最难查的 bug 之一——全序比较器是廉价且可靠的防线。
