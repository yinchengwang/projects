---
project: lancedb
feature: merge-insert-branches
title: merge_insert 条件分支：匹配更新、未匹配插入与源侧删除
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/merge.rs
    symbols: [MergeInsertBuilder, MergeFilter, MergeResult, when_matched_update_all, when_not_matched_insert_all, when_not_matched_by_source_delete, execute, execute_merge_insert, canonicalize_merge_filter, canonicalize_filters, matched_source_columns, validate_merge_source_fields, validate_merge_source_type, use_index]
  - path: rust/lancedb/src/table/merge/lsm.rs
    symbols: [lsm_dispatch_decision, LsmDispatch, LsmPlan, is_upsert_only, execute_lsm_merge_insert, lsm_merge_result, validate_single_shard]
  - path: python/python/lancedb/merge.py
    symbols: [LanceMergeInsertBuilder, when_matched_update_all, when_not_matched_by_source_delete, use_index, execute]
  - path: rust/lancedb/src/expr/sql.rs
    symbols: [canonicalize_sql_predicate]
---

# merge_insert 条件分支：匹配更新、未匹配插入与源侧删除

## 先讲个场景

一个商品表每天要接收上游的全量快照：快照里有的商品是老商品，价格变了要更新；有的是新品，要整行插入；还有的商品下架了，快照里不再出现，希望表里也删除。如果用「先查再写」实现，客户端得先把整张表拉回来逐行比对，再拼出一批更新、一批插入、一批删除——网络往返和代码量都随表大小增长，而且三步之间表可能已经被别人改过。

`merge_insert` 把这件事变成一次调用：调用方给出一批源数据 `new_data` 和用于配对的 `on` 列，再声明三种分支里哪些开启、每条分支挂什么条件。匹配上的行按「更新」分支处理，源侧独有的行按「插入」分支处理，目标侧独有（源侧没出现）的行按「源侧删除」分支处理。三条分支各自独立开关，更新与删除可以带条件，插入不带条件。底层把三种动作合成**一次提交**，因此整批只产生一个新版本——要么全部生效，要么全部不生效。

这里有几个容易踩的语义边界：源侧同一个键出现多次时「行为未定义」，当前实现可能产生多行副本，所以文档要求源侧键唯一；更新条件不满足不会把一行从「匹配」变成「未匹配」，它只是留在原地；条件表达式里用 `target.` 前缀引用目标（旧）行、用 `source.` 前缀引用源（新）行。这一页要把 builder 的分支配置、条件规范化、源字段校验、标准路径与 RTE 路径的分派逐一讲清。Lance 内核是 git 依赖不在本仓，join 与分片写入的内部实现不在本页范围，这里只写到 lancedb 自己的 builder、守卫、分派与底层调用交接处。

<figure class="wiki-viz" data-viz="lancedb-merge-branches-machine" data-kind="step-machine" data-title="一次 merge_insert 从按键匹配到单次提交落库的推进"></figure>

## 一句话职责

`MergeInsertBuilder` 把一次 upsert 配成 `on` 配对键与三条可独立开启的分支（匹配更新、未匹配插入、源侧删除），`execute_merge_insert` 校验条件与源字段后按标准路径或 RTE 路径分派，把三种动作交给底层合成一次提交，并返回版本号与行数统计。

## 机制是什么

### 三条分支是三个独立开关

`MergeInsertBuilder` 的字段把三种动作分别记成布尔量与可选条件：`when_matched_update_all` 配 `when_matched_update_all_filt`，`when_not_matched_insert_all` 单独一个布尔量，`when_not_matched_by_source_delete` 配 `when_not_matched_by_source_delete_filt`。`new` 里三者全是关闭的——只给 `on` 而不开任何分支，执行时什么也不改。条件用 `MergeFilter` 枚举承载，两个变体是 `Sql(String)` 与 `Expr(datafusion_expr::Expr)`，分别对应字符串谓词入口和表达式入口。

三个开关的不对称是有意的：更新与删除能挂条件，插入没有条件参数——源侧独有的行要么全部插入，要么全部不插。Rust 文档还特别说明，更新条件不满足只是让该匹配行保持原样，「不满足条件不会把匹配行变成未匹配行」。这条语义把条件限定为「是否应用这一分支的动作」，而不是「是否算作匹配」——配对结果在条件求值之前就已经由 `on` 列决定。

### 条件里的 target 与 source 前缀

Rust 侧 `when_matched_update_all` 的文档写明：条件写成 SQL 字符串时，用 `target.` 前缀引用目标表（旧数据）的行、用 `source.` 前缀引用源表（新数据）的行，例子是 `target.last_update < source.last_update`。Python 侧 `LanceMergeInsertBuilder.when_matched_update_all` 的文档进一步要求列引用必须以 `target.` 前缀开头来指代现有表数据，例如 `where="target.color = 'red'"`。两个前缀让同一段条件能同时读到参与配对的旧行与新行，这是「按时间戳决定是否覆盖」这类逻辑能写出来的前提。

条件在真正执行前会过一遍 `canonicalize_filters`：它把更新条件与源侧删除条件各自交给 `canonicalize_merge_filter`，后者对 `MergeFilter::Sql` 调 `canonicalize_sql_predicate` 做方言规范化，对 `MergeFilter::Expr` 原样保留。`canonicalize_sql_predicate` 用 `PredicateDialect` 分词，把双引号包裹的标识符改写成反引号包裹（先解 doubling 的 `""`，再把标识符里的反引号转义成 `` `` ``）——这一步统一了 SQL 谓词的标识符写法，避免在底层解析时因方言差异失败。

### use_index 决定 join 与写策略

`use_index` 默认是 `true`。文档说明：为真时，只要操作支持索引路径且所有配对键都有可用索引，就可以用标量索引做 join；索引式部分列更新会 patch 提供的非键列，重写每个含匹配的分片里的那些列。这样配对键上的索引覆盖得以保留，但被改写的非键列（包括向量索引）在 patched 分片里失去覆盖；新写入的行——插入行与整行替换——在 optimize 之前也不被既有索引覆盖。

设为 `false` 时执行全表扫描 join，用「删除再追加」的方式重写匹配行；即便为 `true`，若某个配对键没有可用索引、或部分列更新涉及 blob 列，也会退到这条全扫路径。文档明确警告：任何全扫计划都可能把整张目标表物化到 hash-join 的构建侧，在大表上耗尽服务端内存，`false` 不是通用的「行重写开关」，默认的 `true` 也不是内存保护。这一段是理解选题里「走索引只碰候选、全表行数线性增长」的源码依据。

<figure class="wiki-viz" data-viz="lancedb-merge-branches-matrix" data-kind="matrix-grid" data-title="三条分支开关与其允许条件的对应矩阵"></figure>

### 多匹配与源侧键唯一的硬要求

`when_matched_update_all` 的文档直白写着：如果存在多个匹配，行为是未定义的；当前会让行产生多个副本，但这个行为可能变化。这与 join 的语义一致——`on` 列不是强制主键，源侧同一键出现两行时两行都会与目标行匹配，更新动作可能各写一次。因此实践上要求源侧配对键唯一，不能指望引擎替你去重。这一条与 Python 侧文档逐字一致，是两套绑定共同暴露的约束。

### 超时与重试是两个独立预算

`timeout` 默认 30 秒，但默认只在第一次尝试之后才生效：源码注释举例，一次写尝试花 20 秒失败，第二次尝试再过 10 秒就被 30 秒总预算取消；而一次花一小时但首次就成功的写不会被取消。显式设置 `timeout` 后，预算作用于包括首次在内的所有尝试。`retries` 覆盖的是远端传输重试预算，`0` 关闭重试，模糊的写结果永不重放——它与本地事务冲突重试相互独立。两者一个管「总时长」、一个管「重试次数」，不要混为一谈。

### RTE 路径只接受 upsert 这一种形态

`lsm_dispatch_decision` 先做分派判断：`use_rte == Some(false)` 直接走标准路径；否则取表的数据集看 `mem_wal_index_details()`，没有写规格时，`use_rte(true)` 会报 InvalidInput，未设置则回标准路径。有写规格时还要过三道校验：表的 `unenforced_primary_key()` 不能为空；调用方给的 `on` 必须等于该主键（或留空表示默认用主键）；`is_upsert_only` 必须为真——即只开「无条件的匹配更新 + 未匹配插入」，不开源侧删除、不带任何条件。任一不满足都报错并提示 `use_rte(false)` 回到标准路径。

这解释了为什么带条件的分支在 RTE 表上会直接被拒：实时写路径只能表达纯 upsert，条件更新与源侧删除属于标准路径的能力。标准路径上三条分支任意组合、任意条件都可用；RTE 路径上只有最小形态可用，且结果统计也不同。这是同一份 API 在两种底层写路径上的能力差异，不是条件表达式写错。

<figure class="wiki-viz" data-viz="lancedb-merge-branches-index-diff" data-kind="state-diff" data-title="启用索引匹配与全表匹配在候选集合与索引覆盖上的差异"></figure>

## 数据结构长什么样

### MergeInsertBuilder 的十一个字段

Rust 侧 builder 有十一个字段：目标表 `table`（`Arc<dyn BaseTable>`）、配对列 `on: Vec<String>`、三个分支开关与两个条件、超时 `timeout: Option<Duration>`、重试 `retries: Option<u8>`、`use_index: bool`、`use_rte: Option<bool>`、`validate_single_shard: bool`。`new` 把分支开关全设为 `false`，`use_index` 设为 `true`，`validate_single_shard` 设为 `true`，`use_rte` 留空表示「按表是否安装写规格自动决定」。把 `use_rte` 做成三态（`None` / `Some(true)` / `Some(false)`）是关键：它既能表达「自动」，也能表达「强制走 RTE 并报错」与「强制走标准」。

### Python 侧的镜像 builder

Python 的 `LanceMergeInsertBuilder` 用一组下划线字段镜像 Rust：`_on`、`_when_matched_update_all`、`_when_matched_update_all_condition`、`_when_not_matched_insert_all`、`_when_not_matched_by_source_delete`、`_when_not_matched_by_source_condition`、`_when_not_matched_by_source_condition_expr`、`_timeout`、`_use_index`、`_use_rte`、`_validate_single_shard`。每个配置方法返回 `self` 支持链式调用；`execute` 把整份 builder 交给表的 `_do_merge` 转成底层请求。Python 侧额外支持 `Expr` 类型的删除条件，用 `col` / `lit` 构造的类型安全表达式会走 `_when_not_matched_by_source_condition_expr` 单独保存，不与字符串条件混在同一字段。

### MergeFilter 与两种条件入口

`MergeFilter` 只有 `Sql(String)` 与 `Expr(datafusion_expr::Expr)` 两个变体，分别由 `when_matched_update_all` / `when_not_matched_by_source_delete` 与 `*_expr` 系列方法产生。两种入口在 `canonicalize_merge_filter` 处分流：字符串要过 `canonicalize_sql_predicate`，表达式直接透传。统一成同一个枚举后，下游 `execute_merge_insert` 只需一个 match 就能把条件翻译成底层 `WhenMatched::update_if` / `update_if_expr` 与 `WhenNotMatchedBySource::delete_if` / `DeleteIf`，不必关心条件最初是怎么写出来的。

### matched_source_columns 与写入列集合

`matched_source_columns` 算出「匹配行真正要写哪些列」：若未开更新分支返回空；否则取源 schema 的所有字段，剔除 `on` 中的配对键列名。配对键在匹配行上保持相等，不需要重写。这个函数的结果被拿去调 `computed_columns::ensure_not_written`，拦下对计算列与赋值列的直接写入。源码注释还说明：函数输入列仍然可写，merge 会记录它们变化过的签名让下一次 refresh 重算受影响行；仅插入的 merge 不写任何列，新行的函数输出留给下一次 refresh。

### 源字段校验的递归规则

`validate_merge_source_fields` 遍历源字段，用 `HashSet` 查重，重复字段名报「merge source field '…' is specified more than once」；每个源字段必须能在目标 schema 里按名字找到，否则报「is not present in the table schema」；非 blob 字段再交给 `validate_merge_source_type` 做类型检查。后者对 struct/list/map/dictionary 递归下钻，blob 目标字段直接放过（交给 blob 强制转换处理范围收窄）。这段校验只在表含 blob 列或 JSON 字段时走，目的是防止 JSON 投影在遍历目标字段时把未知源字段悄悄抹掉。

### MergeResult 的七个统计字段

`MergeResult` 有七个字段：`version`、`num_inserted_rows`、`num_updated_rows`、`num_deleted_rows`、`num_attempts`、`num_rows`。`num_rows` 在标准路径上等于插入数加更新数；在 RTE 路径上，插入/更新/删除 breakdown 要等 compaction 才知道，于是前五个字段（含 version 与 num_attempts）全是 0，只有 `num_rows` 装着经过分片写入器写的总行数。`lsm_merge_result` 就是按这个形状构造的。调用方若用版本号做增量同步，必须知道自己走的是哪条路径——RTE 路径的版本字段不可用作提交版本。

### LsmDispatch 与 LsmPlan

`LsmDispatch` 有两个变体：`Standard` 表示没有写规格适用，`Lsm(LsmPlan)` 表示走 RTE 分片写入器。`LsmPlan` 装着 `LsmMode`、`dir_id` 与 `writer_config_defaults`；`LsmMode` 按分片规格的 transform 分成 `Bucket`（带 num_buckets 参数）、`Identity` 与 `Unsharded` 三种。分派判断发生在源数据规范化之后、标准路径构造 `LanceMergeInsertBuilder` 之前，因此条件规范化与字段校验对两条路径都生效。

## 怎么实现的

### 第一步：表层 merge_insert 创建 builder

`Table::merge_insert(&["id"])` 只做一件事：把 `on` 切片里的每个名字转成 `String`，调 `MergeInsertBuilder::new(self.inner.clone(), on_vec)`。Python 侧 `Table.merge_insert` 同样返回 `LanceMergeInsertBuilder(self, on)` 并接受字符串或可迭代对象。表层不校验配对列是否存在——校验发生在底层 `LanceMergeInsertBuilder::try_new` 里。builder 创建后处于「三分支全关、索引开启、单分片校验开启」的默认状态。

### 第二步：链式配置分支与条件

调用方依次调 `when_matched_update_all(Some(cond))`、`when_not_matched_insert_all()`、`when_not_matched_by_source_delete(None)` 打开三个分支。每个方法只设对应的布尔量与条件字段，不做语义校验——比如同时打开三个分支、或给更新分支传空字符串条件，builder 层都照单全收。条件可以是 SQL 字符串（Python 侧删除条件也接受 `Expr`）或 DataFusion 表达式，后者通过 `*_expr` 系列方法进入 `MergeFilter::Expr`。

### 第三步：execute 做条件规范化并转交

Rust 侧 `execute` 先调 `self.canonicalize_filters()?`，再 `self.table.clone().merge_insert(self, new_data).await`。`canonicalize_filters` 分别规范化两个条件字段，把 SQL 字符串里的双引号标识符改成反引号形式；任何分词错误在这里变成 `Error::InvalidInput`，Builder 不会被转交。Python 侧 `execute` 则先处理 `timeout`，再调 `_table._do_merge(self, new_data, on_bad_vectors, fill_value, retries=retries)`，由表把 builder 的字段拆进底层请求。

### 第四步：表层进入 execute_merge_insert

`NativeTable` 的 `merge_insert` 实现把 builder 交给 `execute_merge_insert`。它再次调 `params.canonicalize_filters()?`——因为底层入口也可能被别的调用方直达——然后取表 schema，算 `matched_source_columns` 并调 `computed_columns::ensure_not_written` 拦下计算列直写。这一步在触碰数据之前完成，失败时表版本不变。

### 第五步：源数据规范化

若表含 blob 列或 JSON 字段，`execute_merge_insert` 先 `validate_merge_source_fields` 校验字段名与类型，再把源包装成 `ScannableExec` 执行计划，套上 `cast_to_table_schema` 对齐 schema，用 `execute_stream` 跑出规范化后的流；否则直接用 `new_data.into_stream()`。这一步让「源字段顺序不同」「缺列」「字典类型」等写法在进入 join 前被统一，也把 JSON 扩展元数据保留到 Lance 编码为 JSONB 之前。

### 第六步：分派标准路径或 RTE 路径

`lsm_dispatch_decision(table, &params)` 按前节所述的四道判断返回结果。若是 `Lsm(LsmPlan)`，就调 `execute_lsm_merge_insert`，并按 `params.timeout` 决定是否用 `tokio::time::timeout` 包住 future——注意分派层自己处理超时，标准路径的超时逻辑在后面另写一份。若返回 `Standard`，才继续往下走；这一步把「带条件的分支」与「RTE 表」这两件互斥的事在入口处就分开。

### 第七步：把三个分支翻译成底层行为

标准路径先 `LanceMergeInsertBuilder::try_new(dataset.clone(), params.on)`，然后按 `(when_matched_update_all, filt)` 四元组匹配：双 false 走 `WhenMatched::DoNothing`，true 且无过滤走 `UpdateAll`，true 且 SQL 过滤走 `when_matched::update_if(&dataset, &filt)`，true 且表达式过滤走 `update_if_expr(expr)`。插入分支按开关选 `WhenNotMatched::InsertAll` 或 `DoNothing`——没有条件的位置。源侧删除按开关与条件选 `delete_if` / `DeleteIf(expr)` / `Delete` / `Keep` 四种 `WhenNotMatchedBySource` 行为。最后 `builder.use_index(params.use_index)` 把索引策略交给底层。所有翻译都是查表式的：本仓负责把四种输入形态映射到底层枚举，join 本身不在本仓。

### 第八步：执行、超时与版本推进

若设了 `timeout`，用 `retry_timeout(timeout)` 构造 job 并把 `execute(source)` 的 future 包进 `tokio::time::timeout`，超时转成 `Error::Runtime`；否则直接 `try_build()?.execute(source)`。拿到 `(new_dataset, stats)` 后，克隆出 `new_dataset`，尝试 `preserve_function_freshness` 记录 `FunctionWrite::Merge` 的函数签名——失败只记 warn 不回滚，因为提交已经完成。随后从 `new_dataset.manifest().version` 读版本号，`table.dataset.update(new_dataset)` 推进句柄，返回带七个统计字段的 `MergeResult`。

### 第九步：标准路径的版本与统计语义

标准路径的 `version` 来自底层提交后的 manifest，所以「一次 merge_insert 只产生一个版本」在这里得到落实：三种分支被翻译成同一个 builder 的三个行为，底层执行一次提交。`num_attempts` 记录事务冲突重试次数，`num_rows` 等于插入加更新。这也意味着一次调用里的更新与插入 share 同一个版本号——无法只回滚其中一类动作，必须靠 checkout 或 restore 处理整个版本。

### 第十步：RTE 路径的统计退化

RTE 路径在入口处就 `return`，不经过标准路径的版本读回。`lsm_merge_result` 把 `version`、`num_inserted_rows`、`num_updated_rows`、`num_deleted_rows`、`num_attempts` 全设为 0，只把写入分片器的总行数放进 `num_rows`。源码注释说明原因：插入与更新的区分要等 LSM compaction 才知道。调用方若忽略这个差异，会误以为 merge 没有推进版本——实际是这条路径刻意不返回细粒度统计。

### 第十一步：单分片校验的两档

`validate_single_shard` 默认 `true`，RTE 路径逐行检查分片归属；源码里的错误提示会指出第 0 行与后续行哈希到不同桶，并建议预分片或设为 `false`。设为 `false` 时只检查第一行，把它的分片用于整批输入——这是给已经预分片好的调用方的快路径。该参数对没有 RTE 写规格的表没有影响。它不改变分支语义，只改变写入前的分片校验强度。

### 第十二步：Python 侧的表达式条件通道

Python 的 `when_not_matched_by_source_delete(condition)` 接受 `str` 或 `Expr`：是 `Expr` 时把 `condition._inner` 存进 `_when_not_matched_by_source_condition_expr` 并清空字符串字段，否则存进字符串字段并清空表达式字段。两条通道互斥，保证底层请求里只带一种条件形态。更新分支在 Python 侧只接受字符串 `where`，这与 Rust 侧同时提供 `*_expr` 方法略有不同，写跨语言代码时要按各自 API 来。

### 第十三步：失败路径的统一特征

条件规范化失败、计算列直写、源字段重复或不存在、RTE 表上开了条件分支或源侧删除、`use_rte(true)` 却没有写规格——这些错误都发生在提交之前，底层存储不被触碰。唯一例外是 `preserve_function_freshness` 失败：它在提交之后才运行，只记 warn 不回滚。理解这个分界，才能在自动化流程里正确区分「可以安全重试」与「必须先核对表内容」的失败。

## 一次操作里数据怎么变

设目标表当前是 v7，三行：`id=1, name=A, price=10`、`id=2, name=B, price=20`、`id=3, name=C, price=30`；源批次三行：`id=1, price=11`、`id=4, price=40`，以及一个未出现的 id=2 被 `on` 配对判为目标侧独有。开三个分支：匹配更新挂条件 `target.price < source.price`，未匹配插入开启，源侧删除挂条件 `target.name = 'B'`。

| 步 | 源行 | 配对结果 | 分支判定 | v8 后状态 |
|---|---|---|---|---|
| 0 | — | — | — | v7，三行 |
| 1 | `id=1, price=11` | 匹配目标 `id=1` | 条件 `10 < 11` 成立，更新 | `id=1, price=11`，name 沿用 A |
| 2 | `id=4, price=40` | 源侧独有 | 插入分支开启，插入 | 新增 `id=4, name=null, price=40` |
| 3 | `id=3, name=C` | 目标侧独有 | 删除条件 `name='B'` 不成立，保留 | `id=3` 仍在 |
| 4 | `id=2, name=B` | 目标侧独有 | 删除条件成立，删除 | `id=2` 移出 |

一次调用后表从 v7 变成 v8，版本只加一。第 1 步里 name 列没有被源行赋值，沿用旧值——这正是「matched_source_columns 只剔除配对键、按源字段写入」的体现。第 3 步展示「条件不成立不等于未匹配」：id=3 在配对上仍是目标侧独有，但删除条件挡住了动作，它继续存在。若把 id=3 的 name 改成 B，它也会被删。

### 更新只改被赋值的列

匹配更新走 `matched_source_columns` 算出的列集合：源行里有哪些列（除 `on` 键）就写哪些列。源行没带的列保持目标行的旧值，不会被清空成 null。这与「整行替换」不同：整行替换只有在更新分支关闭而插入分支开启、且底层把匹配行按删除再追加重写时才出现（那属于 `use_index=false` 的全扫重写路径）。理解这一点，才知道选题里「更新不会重建整行存储」的边界在哪。

### 删除生成新版本而不是原地抹掉

源侧删除被翻译成 `WhenNotMatchedBySource::delete_if` / `Delete`，底层把它合成进同一次提交。旧版本 v7 的行仍可通过 `checkout(7)` 查看——版本指针不动，只是当前句柄推进到 v8。这就是「时间旅行能撤销删除」的落点：删除不修改历史版本的数据文件，只是新版本不再引用被删行。与 `delete` 谓词删除一样，撤销靠签出旧版本而不是「反向插入」。

### 条件不成立时的行归属

条件表达式只控制分支动作是否应用，不改变配对分类。第 3 步的 id=3 依旧是「目标侧独有」，只是删除条件没通过；若此时又开了别的针对「目标侧独有」的动作，本仓的三个分支里没有第二个可用——目标侧独有只有「删除」这一个开关。所以条件不成立的后果就是「什么也不做」，不是转去插入分支，也不是变成「匹配」。

### 索引路径与全表路径的行数差异

若 `on` 列有可用的标量索引且 `use_index=true`，join 只需在索引候选上求值，涉及的行数远小于全表；若关掉索引，全扫 join 要把目标表物化到 hash-join 构建侧，行数随表规模线性增长。源码注释用「耗尽服务端内存」描述大表上的风险，并指出即使为 `true`，配对键缺索引或更新含 blob 列也会退到全扫。因此 `use_index` 是一个「允许走索引」的提示，不是「保证走索引」的承诺。

### 源侧重复键的后果

若源批次里 `id=1` 出现两行，两行都会与目标 `id=1` 配对。文档说这种情况行为未定义，当前会创建多行副本——也就是说 v8 里 `id=1` 可能出现两次。引擎不在本仓做去重，也不报唯一性错误。这与 f20 要讲的「主键未强制」是一体两面：登记主键只供 merge 配对，不带来唯一性保证，源侧唯一性由调用方负责。

## 关键取舍

### 取舍一：三条分支独立开关，而不是一个枚举

好处是「只更新不插入」「只删不更新」这类组合能直接表达，且更新与删除各自的条件互不干扰；代价是调用方要理解三个开关的默认值都是关闭。把互斥动作做成可组合的开关，而不是一个 `MergeMode` 枚举，是这个 API 家族一贯的纪律——与 f17 的 `mode` / `on_nan_vectors` / `write_parallelism` 正交拆分同出一源。

### 取舍二：条件只作用于分支，不作用于配对

好处是配对结果确定、可解释——`on` 列一配好，谁匹配谁不匹配就定了，条件只决定动作是否应用；代价是调用方不能写「条件不满足就去插入」这类跨分支逻辑。源码文档专门强调「不满足条件不会把匹配行变成未匹配行」，把这条语义固定下来。

### 取舍三：RTE 路径只接受纯 upsert

好处是实时写层只需实现最小形态，不必在分片器里支持任意 join 条件与源侧删除；代价是带条件的 merge 必须显式 `use_rte(false)` 走标准路径。把能力差异做成入口处的报错，而不是悄悄降级，让调用方立刻知道要换路径。

### 取舍四：索引覆盖与内存安全都交给显式旋钮

`use_index` 为真能保住配对键上的索引覆盖，但被改写的非键列（含向量索引）在 patched 分片里失去覆盖；为假则可能把整张目标表物化到内存。文档拒绝把 `false` 包装成「通用行重写开关」，也拒绝把默认 `true` 说成内存保护——把代价摊开写清，让调用方按表规模与索引布局选择。

## 边界与常见误解

**误解一：以为一次 merge_insert 会产生多个版本。** 不会。三条分支被翻译成同一个底层 builder 的三个行为，标准路径一次提交只得到一个版本号。

**误解二：以为更新条件不成立时该行会走插入分支。** 不会。`when_matched_update_all` 文档明确：不满足条件只是保持匹配行原样，不会把它变成未匹配行。

**误解三：以为插入分支也能挂条件。** 不能。`when_not_matched_insert_all()` 没有条件参数，源侧独有的行是全插或全不插。

**误解四：以为源侧重复键会被去重或报错。** 不会。文档说多匹配行为未定义，当前可能产生多行副本，因此要求源侧键唯一。

**误解五：以为 `use_index=false` 只是「不用索引」这么轻量。** 不是。它会走全表扫描 join 并以删除再追加的方式重写匹配行，大表上可能把整张目标表物化到 hash-join 构建侧而耗尽内存。

**误解六：以为 `use_index=true` 能保证索引一定被用上。** 不能。配对键缺索引、或部分列更新含 blob 列时仍会退到全扫；它只是「允许用索引」的开关。

**误解七：以为 RTE 路径也返回版本号和各分支行数。** 不返回。`lsm_merge_result` 把 version、各分支行数、尝试次数全置 0，只报总行数，细分要等 compaction。

**误解八：以为 `timeout` 默认从第一次尝试就开始计时。** 不是。默认 30 秒只在首次尝试之后才生效；显式设置才作用于所有尝试。

**误解九：以为 `retries=0` 也会关掉本地事务冲突重试。** 不会。`retries` 只管远端传输重试预算，与本地冲突重试相互独立；模糊的写结果永不重放。

**误解十：以为 `on` 列必须是表的主键。** 标准路径不要求；只有 RTE 路径要求 `on` 等于表的未强制主键（或留空默认用主键）。这是两条路径的能力差异。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/lancedb/src/table/merge.rs` | `MergeInsertBuilder` / `MergeFilter` | 三分支开关与条件载体 |
| `rust/lancedb/src/table/merge.rs` | `when_matched_update_all` / `when_not_matched_insert_all` / `when_not_matched_by_source_delete` | 三条分支的配置入口 |
| `rust/lancedb/src/table/merge.rs` | `execute` / `canonicalize_filters` / `canonicalize_merge_filter` | 条件规范化与转交 |
| `rust/lancedb/src/table/merge.rs` | `validate_merge_source_fields` / `matched_source_columns` | 源字段校验与写入列集合 |
| `rust/lancedb/src/table/merge.rs` | `execute_merge_insert` / `MergeResult` | 分派、底层翻译与统计返回 |
| `rust/lancedb/src/table/merge/lsm.rs` | `lsm_dispatch_decision` / `LsmDispatch` / `is_upsert_only` | 标准/RTE 路径分派与形态校验 |
| `rust/lancedb/src/table/merge/lsm.rs` | `execute_lsm_merge_insert` / `lsm_merge_result` | RTE 写入与退化的统计 |
| `python/python/lancedb/merge.py` | `LanceMergeInsertBuilder` / `execute` | Python 侧镜像 builder 与表达式条件 |
| `rust/lancedb/src/expr/sql.rs` | `canonicalize_sql_predicate` | SQL 条件的标识符方言规范化 |

## 参考

- [LanceDB 官方仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/table/merge.rs` 与 `table/merge/lsm.rs`，本页所有 Rust 符号的出处。
- [LanceDB 文档：merge insert 执行方式](https://docs.lancedb.com/ingestion/merge-insert)：索引路径与全扫路径的性能、索引覆盖与内存取舍说明。
- [Lance 数据集 merge 语义](https://github.com/lancedb/lance)：`WhenMatched` / `WhenNotMatchedBySource` 的底层行为背景，内核不在本仓。
- [LanceDB Python API：merge_insert](https://docs.lancedb.com/apiReference/Python/table)：`LanceMergeInsertBuilder` 的链式配置示例。

## 与主核 / AI 的关系

主核用事务与 MVCC 把一次写做成原子提交，LanceDB 把「按条件批量改行」拆成三个可组合分支并在入口处分流到标准或实时路径。三条工程启示：

1. **互斥动作做成独立开关，条件只管动作不管配对。** 给 agent 设计批量写接口时，把「更新/插入/删除」拆成可组合的分支，并把条件语义固定为「是否应用该分支」，避免调用方靠猜判断行归属。
2. **能力差异要在入口处报错，不要静默降级。** RTE 表只接受纯 upsert，带条件的 merge 直接报 InvalidInput 并提示换路径；agent 因此可以立即改写请求，而不是拿到一个“成功但语义不同”的结果。
3. **把代价写进文档与字段名，而不是藏在默认值里。** `use_index` 的索引覆盖退化、`timeout` 的首次豁免、`retries` 与本地重试的独立，都要求调用方显式知晓；给 agent 的参数面应当同样把这些取舍暴露成可查询、可解释的开关。
