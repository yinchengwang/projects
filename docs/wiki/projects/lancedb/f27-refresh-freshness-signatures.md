---
project: lancedb
feature: refresh-freshness-signatures
title: refresh 填充与 freshness 输入签名：只重算变过的分片
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/refresh.rs
    symbols: [RefreshColumnResult, execute_refresh_column, execute_refresh_column_with_source, ensure_inputs_filled, ensure_no_rte_spec, declared_expression, count_fragment_gains, fill_stream, record, evaluate]
  - path: rust/lancedb/src/table/freshness.rs
    symbols: [StalenessPlan, staleness_against, staleness_from_state, fragment_input_signature, input_basis, Bases, DirtyRows, FreshnessState, record_freshness, write_signatures, prune_sidecars, MAX_CARRY_FORWARD_VERSIONS, Step, definition_version]
  - path: rust/lancedb/src/table/computed_columns.rs
    symbols: [SOURCE_SIGNATURE_META_KEY, DEFINITION_VERSION_META_KEY, PENDING_FILL_SIGNATURE_META_KEY, RECORDED_AT_VERSION_META_KEY, INPUTS_META_KEY, ComputedColumnKind]
---

# refresh 填充与 freshness 输入签名：只重算变过的分片

## 先讲个场景

一张十亿行的表上声明了一列 `doubled = x * 2`。声明阶段它全为空，值要靠刷新来填。如果每次刷新都把十亿行重新算一遍，哪怕只有一小批数据改动，代价也和全表重写一样。真正可用的刷新必须回答三个问题：哪些分片自上次计算后输入变过、哪些分片只是多了几行没填值、哪些分片的保留值依然有效。LanceDB 的答案是 freshness 机制——给每个分片记录一份「输入数据身份」签名，刷新时把当前签名与记录值比对，一致就跳过、变了才重算、只有个别行脏就补脏行。

这套机制的精妙在于签名记的是「物理身份」而不是「内容摘要」。一个文件被重写但值没变，签名也会不同——因为存储 base 或文件路径变了。这看起来像保守，但换来了简单可靠：不用读内容就能判断输入是否还是当初那份。压缩产生的新分片则用另一条 `carried_forward` 路径继承父分片的签名，避免一次压缩就让所有计算列全量重算。本页讲清刷新怎么按签名分流出三条路径、签名与脏行位图怎么存在旁路 sidecar 里，以及为什么一次刷新可能写出不止一个版本。

<figure class="wiki-viz" data-viz="lancedb-refresh-freshness-signatures-steps" data-kind="step-machine" data-title="按依赖顺序逐列填充并各自提交的推进"></figure>

## 一句话职责

刷新计算列时先按签名算出每个分片的陈旧计划，再逐分片走「整片重算 / 空值补填 / 跳过」三条路，把值写进一个新版本，最后把这次计算所依据的输入状态记进旁路 sidecar；签名记录失败只 warnings 不回滚已写入的值。

## 机制是什么

### 刷新是声明之后的第二个阶段

声明只写规则、列全空；`execute_refresh_column` 才把值填进去。刷新入口先 `require_experimental_functions`，再 `ensure_mutable` 确认句柄可写，然后 `ensure_no_rte_spec` 拒绝在 RTE 写规格的表上刷新——刷新枚举的是基准分片，写规格把可见行留在它触不到的未收敛层里，成功返回会静默漏掉可读的行。和声明一样，RTE 拒绝也查残留 MemWAL 分片目录这个持久证据。

### 「陈旧」是一个结构化的计划

`staleness_against` 不返回布尔值，而是返回 `StalenessPlan`，带五个字段：`recompute_all` 表示定义变了、所有行都陈旧；`dirty` 是输入变过或从未记录的分片集合；`row_dirty` 是签名一致但只有部分行脏的逐行状态；`pending_fill` 是值仍然有效、但新插入的行还没分配的签名；`inherited` 是压缩从干净父分片继承来的签名。三个判定方法 `is_dirty`、`has_dirty_rows`、`needs_recompute` 把这份计划变成刷新循环可以直接问的问题。

### 签名是物理身份而不是内容

`fragment_input_signature` 对每个输入字段收集它的存储 base 身份：数据文件路径、列索引，以及 overlay 的覆盖位图与提交版本，拼起来做一次 `short_hash`。注释写得很清楚——删掉的行不算，因为被删的行不会被计算，留下来的行保留值；签名是物理身份不是内容，所以保值的重写也会读成变化。压缩因此要单独跟踪，不能靠签名自身解决。`Bases::of` 用 URI 解析后的 location 作为身份，查询串只用于选 commit handler 被去掉，dataset 根下面补 `/data`——同一份文件在写它的表与通过 base 读它的分支或浅克隆上签名相同，不同 base 下的文件保持区分。

### 脏行位图有两种表示

`DirtyRows` 是枚举：`Rows(RoaringBitmap)` 列出脏的物理偏移，`AllExcept(RoaringBitmap)` 表示除记录的干净偏移外全脏。后一种用于「签名变了之后的局部刷新」——避免为一个部分填充的分片物化一整张位图。`live_dirty_rows` 把两种表示都归约到当前存活行上，`mark_dirty` / `mark_clean` 对两种表示分别做集合并减。这样「只有几行脏」与「几乎全脏」都能高效表达。

### 旁路状态存在 sidecar 里

签名表、逐行脏状态、失败证据与 basis 一起组成 `FreshnessState`，编码进数据集旁的 sidecar 对象，而不是塞进 manifest。注释解释为什么：这些是按分片与按行的细节，不适合进清单；sidecar 用 digest 命名（`SIDECAR_REF` 前缀加哈希），字段元数据里只保留一个引用键。`FreshnessState::normalize` 在解码后做一致性校验：脏状态与失败证据引用的分片必须有签名，失败行必须被覆盖行包含，签名必须是 64 位十六进制，basis 长度不超过 u16。

### 定义版本让规则变更触发全量重算

`definition_version(&expression)` 给表达式算一个版本标识，存进字段元数据 `DEFINITION_VERSION_META_KEY`。`staleness_from_state` 第一件事就是比对字段里记的版本与当前表达式版本：不一致就返回 `recompute_all=true`。这样一旦有人改了计算列的规则，即使输入签名没变，所有行也会被重算——否则旧签名会误导引擎以为值还有效。这是「规则变了要重算」的直接保证。

### 签名一致也要分辨「pending fill」

`staleness_from_state` 逐分片算当前签名，然后分三类：分片没有记录签名、但 pending 快照里的签名与当前一致，归入 `pending_fill`（值有效，只差新行的分配）；存储签名或继承签名与当前不同，归入 `dirty`；签名一致但有逐行脏状态，归入 `row_dirty`。这个三分让「值还在、只差几行」与「输入真的变了」走上不同路径——前者不必重算已有值。

### 压缩用 carried forward 继承

`get_rte_stats` 之外的普通压缩产生新分片时，`step_at` 从事务历史里读出 `Step::Compaction`，带每组压缩的「消费的旧 id → 产生的新 id」映射。`carried_forward` 据此把干净父分片的签名继承给新分片；`MAX_CARRY_FORWARD_VERSIONS` 限制只能从 1024 个版本以内的记录继承，太久远的映射就不再携带，产生的分片改为重算。追加则走 `Step::Append`：新分片没有计算值，作为 pending fill 处理。行级移动（update）既不继承也不算追加——它重写了被移动的行，不能认为输入原样保留。

<figure class="wiki-viz" data-viz="lancedb-refresh-freshness-signatures-segments" data-kind="array-segments" data-title="旁路对象里签名表与脏行位图的分段布局"></figure>

## 数据结构长什么样

### StalenessPlan 的五个字段

`StalenessPlan` 是刷新的决策入口：`recompute_all: bool`、`dirty: HashSet<u32>`、`row_dirty: RowStateMap`、`pending_fill: SignatureMap`、`inherited: SignatureMap`。`SignatureMap` 是 `{fragment id -> input signature}` 的有序映射，`RowStateMap` 是 `{fragment id -> DirtyRows}`。缺少的分片默认为干净。这些结构都是「按分片 id 索引」的，刷新循环遍历数据集分片时用 id 直接查表。

### FreshnessState 的七个元素

`FreshnessState` 带 `signatures`（签名表）、`row_state`（逐行脏状态）、`failure_coverage`（有确切结局的物理行）、`failed_rows`（其中失败的子集）、`failure_evidence_recorded`（sidecar 是否 v3 格式）、`basis`（这次计算所依据的身份串）、`intent_id`（每次 begin 生成的唯一 UUID）。`intent_id` 让相同 basis 与相同脏行的重复 begin 也携带新身份，用来 fence 掉过期的非 noop 收尾，注释明确写「没有逐行租约」。

### FailureEvidence 的覆盖约束

`FailureEvidence` 带 `known_rows` 与 `failed_rows`，后者必须是前者的子集——`validate` 会拒绝「失败行没被已知行覆盖」的更新。这条约束让状态读能区分三种情况：Absent（没有任何证书）、Uncertified（sidecar 早于失败证据，陈旧计划仍可用但行分类要另找证据）、Certified（精确陈旧与当前代次失败行）。严格状态读不会像规划器那样把读不懂的 sidecar 转成保守重算，而是显式报告证据等级。

### Bases 与 location

`Bases` 带 `own`（表自己的 location）与 `registered`（按 base id 索引的 location 映射）。`location(base_id)` 在无 base 时返回 own，有 base 时查注册映射，查不到报「base path id not found」。`location(uri, is_dataset_root)` 把 URI 转成解析后的 URL，截掉查询串、去掉尾部斜杠，dataset 根再补 `/data`。签名的稳定性就建立在这套规范化上。

### InputFields 的列路径映射

`InputFields` 是 `{列路径 -> field id 列表}`，键是列的路径向量，值先放字段自己的 id 再放祖先 id——因为打包文件把物理列记在祖先 id 下。`fields_for_paths` 从 schema 与输入路径构造它。`input_basis` 遍历分片的每个数据文件，用 `column_of` 找出包含输入字段的文件与列索引，收集成 `(location, path, column)` 三元组；overlay 额外带覆盖位图与提交版本。签名就是对这些三元组的短哈希。

### RefreshColumnResult 的两个数

`RefreshColumnResult` 带 `rows_filled`（实际算出值的行数，只计请求的列，替它填的输入列不算）与 `version`（这次操作关联的提交版本）。`RefreshExecution` 内部还带 `source_version`（读值所依据的源版本）与 `published_version`（最后写出的版本），异步 Job 会把它们分别上报，让调用方知道「从哪个版本读、发布到哪个版本」。

### sidecar 的分段编码与 digest 引用

`encode_sidecar` 把 `FreshnessState` 按段写入字节流：先写签名表，再写逐行脏状态，然后是失败覆盖与失败行，最后写 basis 与 `intent_id`。其中脏行集合由 `encode_bitmap` 用 RoaringBitmap 序列化，稀疏与稠密两种表示都压成紧凑位图。`write_sidecar` 对编码结果算摘要、按 digest 命名写入对象存储，字段元数据里只留一个带 `sidecar:` 前缀的引用——manifest 不膨胀，读证书时按引用取回解码。这段布局解释了为什么签名与脏行适合旁路：它们体积随分片与行数变化，放进版本历史会反复复制同一份大对象。

## 怎么实现的

### 入口与表达式绑定

`execute_refresh_column` 取到 `execute_refresh_column_with_source` 的 `.result`。后者先 `ensure_mutable`、`ensure_no_rte_spec`，拿当前数据集句柄；`declared_expression(&dataset, column)` 从字段元数据 `EXPRESSION_META_KEY` 读出规则文本。然后用 `computed_columns::bind` 把表达式绑到 ArrowSchema 上，得到 `BoundExpression`——它带着类型、输入列路径与根列清单。绑定用数据集自己的 session，注册的函数与缓存都能复用。

### 先确认输入列已经填好

`ensure_inputs_filled` 遍历表达式的根列，跳过不是计算列的输入。对每个计算列输入，只认 `ComputedColumnKind::Sql`；其他种类报 `NotSupported`，请调用方先刷新那个输入列。SQL 输入则逐分片跑 `count_fragment_gains` 数未填行，只要还有未填行就报 `InvalidInput`，消息里带上未填行数并请调用方先刷新输入。这一步防止「输入的占位 null 被当成真实值参与求值并被永久保留」——依赖顺序错了会直接报错，而不是悄悄算出错误结果。

### 一次性算出陈旧计划

在遍历分片之前，刷新先算好三件事：`fields_for_paths` 得到输入字段映射、`Bases::of` 得到存储身份、`definition_version` 得到规则版本；然后 `staleness_against(&dataset, column, &definition, &inputs)` 一次算出整份 `StalenessPlan`。注释强调这是「从读值的那份 manifest 一次性决定」。这意味着刷新期间即使并发写入产生新版本，分片的去留分类仍基于开始时那份快照，不会中途改判。

### 遍历分片、逐片分类

循环 `dataset.get_fragments()`，每片先 `u32::try_from(fragment.id())`，放不进签名映射就报运行时错误。`recompute = staleness.needs_recompute(fragment_id)` 决定是否为整片重算。`whole = recompute || ...` 的短路很关键：重算直接整片做，不再探测空值收益；否则调用 `count_fragment_gains` 算 `(gained, unfilled)`，`gained == 0` 就 `continue` 跳过整片，`rows_filled += gained`。当 `unfilled` 等于该片总行数时也算整片——一片全空不如整体重填。

### count_fragment_gains 的探测方式

`count_fragment_gains` 用数据集的 scanner 只扫当前分片，投影输入根列，加行 id，挂上 `{column} IS NULL` 过滤，再配置 blob 输入。对每批数据调 `evaluate(bound, evaluation_batch(...))` 求值，累计 `gained += num_rows - evaluated.null_count()`。也就是说它真的算了一遍表达式，只为了数「有多少行会从 null 变成值」——这是对「值还没填」的精确探测，而不是靠签名猜。签名决定分片级去留，探测决定空值填充的收益。

### 整片重算时记录签名

当 `whole` 为真，循环把该片的当前输入签名 `fragment_input_signature(&bases, fragment.metadata(), &inputs)` 记进本地 `computed: SignatureMap`。注释写明「这次刷新完整算过的分片，签名按读到的版本记」。这份本地表随后交给 `record`，成为新的 freshness 证书的一部分。跳过或只补空值的分片不进这张表——它们没有生成一份「完整从这份输入算出」的凭证。

### fill_stream 按物理顺序填值

`fill_stream` 用 scanner 投影根列加目标列，`include_deleted_rows()` 保留删除行——注释解释删除行不会被读回，但列文件必须在位置上和数据文件对齐。表达式刷新替换整列文件，所以任何逐行脏状态都让这一片走整片重算。`output_is_blob` 时额外取目标列的 field id，配好 blob 输入与输出。每片填完调 `fragment.write_columns(values, &column_schema)` 得到 `replacement`，用数据集自己的字段构造 `column_schema`，保证 commit 时与 manifest 的身份校验天然成立。

### 一次 DataReplacement 提交写回所有分片

所有分片的 replacement 收集齐后，`Dataset::commit` 用一个 `Operation::DataReplacement { replacements, data_change: true }` 提交，显式带上 `source_version`，用数据集自己的 session。这是乐观并发交接：如果源版本已被别人推进，提交会在内核层冲突；lancedb 不在这里重试。一次刷新调用因此只产生一次数据提交——多行多分片都在同一版本落地，不是每片一个版本。

### record 把输入状态记进 sidecar

值提交后调 `record`，它转给 `freshness::record_freshness(latest, Some(pinned), column, definition, inputs, computed)`。`pinned` 是 `(旧数据集, staleness)` 这一对，让签名记录基于读值时的那份 manifest。注释写得很直白：record 永不让刷新失败——值已经提交，缺一个印章只是让下次刷新多算一遍；失败只打一条 warning，说明具体是哪个列、原因是什么。返回的 `Some(version)` 是印章落地的版本，也就是这次刷新最后写出的版本。

### 没有值要填时也可能写印章

`replacements.is_empty()` 时不做数据提交，但仍尝试 `record`——注释解释印章可能仍有东西要记：列还没纳入证书，或者压缩带来的分片需要继承签名。若 `record` 返回 `Some`，用 `table.dataset.update(latest)` 换句柄；否则返回 `rows_filled: 0` 与 `version = source_version`。这让「没有新值但证书需要更新」成为一个合法结果，不会因为没有数据变更就跳过状态维护。

### 印章失败也返回成功

`record` 失败时 `unwrap_or(new_dataset.version().version)` 把版本退回到数据提交的版本；`RefreshExecution.published_version` 在有印章时是印章版本，否则是数据提交版本。调用方拿到的 `rows_filled` 与 `version` 始终自洽：值确实写进了那个版本，只是证书可能缺失。下次刷新会把缺证书的分片当作未记录，保守地重算一遍——用一次额外计算换「刷新永不因记录失败而回滚」的可靠性。

### 异步 Job 的预校验

`execute_refresh_column_async` 在 spawn 之前先做 `ensure_mutable`、`ensure_no_rte_spec`、`declared_expression` 三道校验，注释说明「坏输入要在这次调用里报，而不是等到 Job 里才报」。校验通过后 spawn 任务，任务内跑同一条 `execute_refresh_column_with_source`，完成后 `bump_freshness` 通知句柄刷新状态，并把 `rows_assigned`、`source_version`、`published_version` 等装进 Job 结果。同步与异步共用同一实现，只在错误报告时机上不同。

### freshness 侧的三分判定

`staleness_from_state` 先比定义版本，不一致直接 `recompute_all`；再查有没有分片没有记录签名，有就跑 `carried_forward` 继承压缩带来的签名。然后逐片比对：没有旧签名但 pending 快照签名与当前一致 → `pending_fill`；旧签名或继承签名与当前不同 → `dirty`；签名一致但有逐行脏状态 → `row_dirty`。最后按存活分片过滤 `inherited` 与 `row_dirty`。这份计划直接决定刷新循环里每片走哪条路。

### sidecar 的编码与清理

`encode_sidecar` 把 `FreshnessState` 编成字节，签名表、行状态位图与失败证据分别编码；`encode_bitmap` 用 RoaringBitmap 序列化脏行集合。`write_sidecar` 按 digest 命名写入对象存储，`read_sidecar` 按 digest 读回。`prune_sidecars` 清理不再被任何字段元数据引用的旧 sidecar——每次刷新可能留下新 digest，旧对象要靠这一步回收。sidecar 与 manifest 分离，让逐行状态不污染版本历史。

<figure class="wiki-viz" data-viz="lancedb-refresh-freshness-signatures-fork" data-kind="flow-chart" data-title="签名一致、签名变化与行级例外三条分叉"></figure>

## 一次操作里数据怎么变

### 首次刷新：全部分片未记录

声明后第一次刷新，`stored_freshness_state` 返回 Absent，`staleness_against` 给出默认计划——`dirty` 为空，但每个分片都没有记录签名。遍历时 `needs_recompute` 为假，`count_fragment_gains` 探测到每行目标列都是 null，`gained` 等于行数、`unfilled` 等于行数，走整片填值。所有分片都进 `computed`，一次 DataReplacement 提交写出全部值，`record` 把签名表写进新 sidecar。版本从声明版推进到刷新版。

### 输入没变时的第二次刷新

第二次刷新时每个分片都有记录签名，`staleness_from_state` 逐片比对当前签名与存储签名一致，`dirty`、`row_dirty` 都为空。`count_fragment_gains` 过滤 `IS NULL` 后没有批次，`gained == 0`，每片都 `continue`。`replacements` 为空，不做数据提交；`record` 发现证书已存在也不写新印章，返回 `None`，刷新返回 `rows_filled: 0`、版本不变。这就是「签名一致就跳过」——代价只是读一遍 manifest 与 sidecar，不碰数据。

### 输入分片追加新行

某分片被追加了新行，新行在计算列上是 null。签名因为追加产生新数据文件而变化——但如果追加的分片 id 未记录且 pending 快照签名与当前一致，会归入 `pending_fill`，保留已有值、只分配新行。若签名确实变了，分片进 `dirty` 走整片重算。两种路径都由签名比较决定，不需要扫描全表。

### 只有几行脏

签名一致但 `row_dirty` 里有记录（比如之前一次局部 Function 刷新留下脏行），`needs_recompute` 为真因为 `has_dirty_rows` 命中，走整片重算。注释解释了为什么「表达式刷新替换整列文件，所以任何行级脏状态都升级为整片重算」——列文件是按片写的，没法只改其中几行而不重写整列。行级脏的精细表达主要服务于 Function 列的刷新路径，expression 列会保守升级。

### 压缩后的继承

一次压缩把分片 3、4 合成分片 9。`step_at` 从事务的 Rewrite 操作读出消费与产生的 id 映射，`carried_forward` 把 3、4 的签名继承给 9（`inherited`）。`staleness_from_state` 看到 9 的当前签名等于继承签名，就不把它标脏——压缩本身不触发重算。若压缩发生在 1024 个版本之前，映射不再携带，9 会被当作未记录重算。

### 规则变化后的全量重算

如果计算列的表达式从 `x * 2` 改成 `x * 3`，`definition_version` 变化，`staleness_from_state` 直接返回 `recompute_all=true`。所有分片的 `needs_recompute` 都为真，整片重算并重新记录签名。即使输入一个字节没动也不会误用旧值——定义版本这一道闸门保证了规则与值的一致性。

### 签名记录失败

`record_freshness` 因为 sidecar 写入失败返回错误，`record` 只打 warning 并返回 `None`。数据提交已经完成，值都在新版本里；`published_version` 退回数据提交版本，刷新整体成功。下次刷新看到这些分片没有记录签名，会保守重算——多花一次计算，但不会让已经成功写入的值回滚。这是一个刻意的「宁可多算不可回滚」取舍。

## 关键取舍

### 物理签名 vs 内容哈希

签名记的是存储身份（base、文件路径、列索引、overlay），算起来便宜、判断可靠，代价是保值重写也会被判变化、压缩要靠额外映射继承。内容哈希能识别「值没变」，但要在签名阶段读全部数据，把一个 O(manifest) 的判断变成 O(data)。这里明确选了前者：签名阶段不碰数据，精确性留给 `count_fragment_gains` 探测。

### 签名粗筛 + 探测精算

分片级去留靠签名（便宜），空值填充的收益靠 `count_fragment_gains` 实际求值（贵但只在该片疑似有收益时跑）。两级结构让「输入没变的表」刷新几乎免费，让「只有几行没填的表」只扫那一片。`gained == 0` 的短路是这套设计的关键——它避免对干净分片做无谓的列文件重写。

### sidecar 旁路 vs manifest 内联

逐行脏状态、失败证据、签名表都存在对象存储的 sidecar 里，manifest 只留 digest 引用。好处是版本历史不被逐行状态膨胀、分支与克隆可以共享同一份输入身份（`Bases` 让同一文件在不同表上签名一致）；代价是要额外维护 sidecar 的写入、读取与清理（`prune_sidecars`），且读证书多一次对象存储往返。

### record 永不失败 vs 原子提交

值和证书分两次提交，且证书失败不影响值。牺牲了「一次刷新全有或全无」的原子性，换来「已算出的值绝不因为记账失败而回滚」。对大表刷新来说，重算一遍的成本远低于丢掉一次昂贵的填充——这个取舍把可靠性放在原子性前面。

### 保守重算 vs 信任不确定状态

读不懂的 sidecar 在规划器里转成 `recompute_all=true`，严格状态读则显式报 `Uncertified`。前者让刷新总能给出安全结果，后者让状态查询能区分「不知道」与「干净」。两条路径服务不同调用方：刷新要能干活，状态查询要诚实。

## 边界与常见误解

- **签名是物理身份不是内容**：重写但值不变的文件签名也会变，压缩靠 `carried_forward` 继承而不是靠签名相等。
- **刷新不能在 RTE 表上做**：未收敛层的行触不到，`ensure_no_rte_spec` 连残留 MemWAL 分片目录一起查，命中就拒绝。
- **输入列没填不能刷新下游**：`ensure_inputs_filled` 遇到计算列输入还有未填行就报 `InvalidInput`，非 SQL 种类的输入直接 `NotSupported`。
- **规则变了会全量重算**：`definition_version` 不一致直接 `recompute_all`，签名再一致也没用。
- **行级脏在表达式列会升级为整片重算**：列文件按片写，`needs_recompute` 认 `has_dirty_rows`；行级精细表达主要服务 Function 列。
- **一次刷新通常是一个数据版本**：所有分片的 replacement 在一次 `DataReplacement` 提交里落地；印章可能再写一个版本，失败则退回数据版本。
- **证书失败不回滚值**：`record` 只 `log::warn`，刷新返回成功，下次刷新对缺证书的分片保守重算。
- **sidecar 要清理**：每次刷新可能留下新 digest 对象，`prune_sidecars` 负责回收不再被引用的旧对象。
- **1024 版本以上的压缩不继承**：`MAX_CARRY_FORWARD_VERSIONS` 限制继承窗口，太久远的压缩产物改为重算。
- **删除行不进签名**：被删的行不会被计算，签名只覆盖存活数据的物理身份，留下来的行保留值。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/table/refresh.rs` | `execute_refresh_column` / `execute_refresh_column_with_source` | 刷新主流程、逐分片分类与一次提交 |
| `rust/lancedb/src/table/refresh.rs` | `ensure_inputs_filled` / `ensure_no_rte_spec` / `count_fragment_gains` / `fill_stream` | 依赖校验、RTE 拒绝、收益探测与值填充 |
| `rust/lancedb/src/table/freshness.rs` | `StalenessPlan` / `staleness_against` / `staleness_from_state` | 陈旧计划的三分判定与定义版本闸门 |
| `rust/lancedb/src/table/freshness.rs` | `fragment_input_signature` / `Bases` / `DirtyRows` / `FreshnessState` | 物理签名、行状态与 sidecar 状态 |
| `rust/lancedb/src/table/freshness.rs` | `record_freshness` / `prune_sidecars` / `MAX_CARRY_FORWARD_VERSIONS` | 证书写入、sidecar 清理与压缩继承窗口 |
| `rust/lancedb/src/table/computed_columns.rs` | `SOURCE_SIGNATURE_META_KEY` / `DEFINITION_VERSION_META_KEY` / `PENDING_FILL_SIGNATURE_META_KEY` | 声明侧为刷新预留的元数据键 |

## 参考

- [LanceDB 官方文档](https://docs.lancedb.com/)
- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)
- [RoaringBitmap 位图压缩说明](https://github.com/RoaringBitmap/CRoaring)

## 与主核 / AI 的关系

refresh 与 freshness 把「增量重算」做成基于持久化输入签名的分片级决策，与主核 `engine/db/` 里物化视图增量维护与脏页跟踪同构：都靠记录输入的身份或版本来避免全量重算。差别在于这里把签名与脏行状态放在数据集旁的 sidecar，而非事务日志里，并允许证书缺失时保守重算。

对 AI 工程而言有四个要点：把刷新理解成「签名粗筛 + 探测精算」两级，而非全表重算；依赖列要先刷新下游才能刷新；规则变化会触发全量重算，改表达式要评估代价；证书失败会导致下次多算但不会丢数据。把「输入签名 + 脏行状态 + 定义版本 + sidecar 证书」显式建模，agent 才能预测一次刷新的代价，并在签名失配时判断该重算还是该补行。
