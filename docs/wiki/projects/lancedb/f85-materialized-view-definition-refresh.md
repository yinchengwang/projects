---
project: lancedb
feature: materialized-view-definition-refresh
title: "物化视图定义与整表替换式刷新"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/materialized_view.rs
    symbols: [MaterializedViewDefinition, StoredDefinition, RefreshMaterializedViewBuilder, MaterializedView, refresh, execute_async, create_materialized_view_from_query, prepare_definition, create_materialized_view]
  - path: rust/lancedb/src/materialized_view/query.rs
    symbols: [parse, render, extract, check_grouping, needs_quote, ident_sql, canonical_expr]
  - path: rust/lancedb/src/materialized_view/refresh.rs
    symbols: [execute_refresh, replace_fragments, replace_materialized_view_fragments, compute_stream, refresh_lock, ensure_no_mem_wal, refresh_conflict_filter, RefreshMode, RefreshMaterializedViewResult]
  - path: python/python/lancedb/materialized_view.py
    symbols: [MaterializedView, AsyncMaterializedView, MaterializedViewDefinition, refresh, refresh_async]
---

# 物化视图：定义是查询，刷新整体替换

## 先讲个场景

团队用原始文档表生成一份供搜索、分析和人工审核共用的发布表：只选几列，过滤已经撤回的记录，预先算一个派生列；用户每次读都拿到同一列序，下游就不必再实现一遍清洗。这实际上是在将查询物化，物化视图同时保存「这段结果是什么」和「如何从源重新得到它」。查询结果本身可以被独立寻址、建索引，也能读取一个旧结果供比对，但它不会因源表刚插入一行就无提示地改变；更新发生在执行刷新时。

容易混淆的是物化视图、普通视图和读取时临时查询。普通视图每次按当前源求值，不保存那一份结果；这个名字的物化视图保存已经写入的行，并沿用自己的表版本。开发时把 SQL 写成引用，部署时再决定何时重算，发布时还要防止两个刷新任务互把对方的结果当作有效历史。下文解释这段边界：定义如何落库，选择或分组结果在何时才能算完，以及失败和并发提交最后怎样到达同一个版本。

## 一句话职责

`MaterializedViewDefinition` 把受支持的查询规范化后记到视图 schema 元数据，`MaterializedView` 包装一张有物化行的表；`refresh` 从源按锁定或最新版本求值，经内核暂存和原子替换形成新的表版本，不逐行原地改旧版本。Rust 负责定义、规划和替换接线，Python 保存定义并交给内核刷新。

## 机制是什么

查询先经定义解析与规范化，未建模的子句不能偷偷忽略。创建定义与刷新不共享同一份成功保证：定义可以保存，但每次源字段变化后仍可能不能重新规划，需要新的定义或兼容的源形态。

### 定义不是任意 SQL 的字符串复印件

<figure class="wiki-viz" data-viz="lancedb-g71-view-definition-sql" data-kind="state-diff" data-title="物化视图定义：规范化 SQL 与识别出的受限关系形状"></figure>

本地保存时先将查询中能识别到的可维护结构提取出来。`materialized_view::query::parse` 负责单条 SELECT 的词法规范化；`parse` 把注释、换行、引用和受支持形态重新渲染后再比较，若语义形状中存在未覆盖子句，则返回 `InvalidInput`。视图的 SQL 有具体、有限的支持面：这个保证远弱于「所有分析型查询都能注册」。

`MaterializedViewDefinition::from_sql` 调用 `parse`，`to_sql` 调 `render`。字段包括 `source_table`、`source_namespace`、`projections`、`lateral`、`filter`、`group_by`、`limit`。凭逻辑形状创建视图的 Builder 不能随意再叠加源局限定子句，像直接传入含投影的完整查询是另一入口。从 SQL 入口进，可以借鉴 `create_materialized_view_from_query`；使用结构化投影或筛选的构造路径则由定义和输入类型走对应的准备流程。若从本地 SQL 读取，存储的 canonical query 的回读会再次走定义校验，不会把远程端的任意定义伪装成本地能刷新。

### 当前定义可信，不代表一定可刷新

写入的元数据包括 `kind` 和 `format`；SQL 新定义可见 `definition_metadata_from_sql_with_defaults` 保存 query、default_database、默认命名空间。`read_definition` 对可以解析的返回 `StoredDefinition::Query`；遇到更高版本或陌生格式则返回 `Newer`。`execute_refresh` 见到后者返回 `NotSupported`，见到缺失则返回 `NotAMaterializedView`，不是退化成对普通表重写。这个区分防止老客户端把尚未理解的新定义打进行集。

查询解析、输出字段类型和存储格式分别独立校验，不能互相替代。schema 版本较新或名字是已知的 `kind`，都不能使引用未知查询形状的定义被当作普通表重写。即使建视图成功，之后删掉源列也会在下一次刷新映射时产生不匹配，需要重新创建兼容定义。

### 刷新看见的源和视图不是同一份旧值

<figure class="wiki-viz" data-viz="lancedb-g71-view-refresh-steps" data-kind="step-machine" data-title="一次本地 REBUILD：锁定、重载、规划、求值，再原子提交版新"></figure>

`execute_refresh` 先检查原生表，再检验可变性、按 URI 获得 `refresh_lock` 并重载持有视图。锁是进程内按地址的映射表，**不等同于跨进程分布式互斥**；它不替调用方调度所有 SDK 连接或直接存储写入者。刷新还会拒绝内存 WAL 残留或 RTE 写规格的视图/源，用 `ensure_no_mem_wal` 让内核看到的是稳定数据集，而非还可能合并到基础表的内存行。

视图重载成功之后才取出 `view_ds`，再从源打开读取快照；放宽的 `source_version` 会用 `checkout_version` 固定选取历史源。当前没有指定版本则用打开时的源快照，后续读取期间源可以继续有新提交。检查源 schema、计算输入以及计算列声明后，输出成为 record batch stream。最终更新本地句柄的首次替换只有在内核提交真正完成后才完成，不把暂存的分片视为已发布结果。

### 为什么整表重写仍是正确性优势

<figure class="wiki-viz" data-viz="lancedb-g71-view-replacement-diff" data-kind="state-diff" data-title="源版本变更后的发布结果：新行集新分片完整替换当前选择"></figure>

`refresh.rs` 的 `replace_fragments` 从当前视图 copy 读出旧 version 和所有 fragment ID。新行先以 Append 写为待替换分片，并不是直接接在当前可见数据集尾部；取得新分片后，用同一个 `Transaction::Update` 带 `removed_fragment_ids` 和 `new_fragments` 提交。`updated_fragments` 为空，更新只改所属的这个表对象。读取者也看不到“旧分片先清光、新结果稍后补上”的中间可见版本。

并发提交的守护是乐观检查：构造事务时带 `read_version`；提交后若版本不是原来的下一位，则报 `a concurrent commit raced this refresh`。由于重算期间可能已有其他 writers，不能依靠多半不会有冲突的默认调度；重试前重新读取源与定义。提交检查只守护写入时的版本，重算与暂存并不是同一个覆盖一切的大事务。若视图刚被他人刷新，旧结果可能基于更早的源，重试能避免将过期结果盖上去。

## 数据结构长什么样

### 定义、投影和源列

`MaterializedViewDefinition` 的 `source_namespace: Vec<String>` 给源表限定路径，叶子名 `source_table: String` 指定同数据库中的源，不能只从 view 当前行猜它。`projections: Vec<ViewProjection>` 的每一项包含 `expression` 与 `output`：先按表达式计算，再赋给输出字段；裸列的表达式和输出名相同，派生表达式要显式 `AS`。只有一项 `*` 时可保存 `star` 投影，其他项混用星号不行。零个投影可表示建定义而未指定列；之后给计算列补输入是另一机制，不要把空投影当作已经刷出零行，也不要把未被视图选中的列都写进输出。

`lateral: Option<ViewLateral>` 表示源行展开成多行；`LateralSource` 区分 `Unnest`（指定一个顶层列表列）与 `Function`（外部命名函数及位置参数），别名记在 `ViewLateral.alias`。普通投影、过滤和白名单函数展开共享定义形状，不是任意 `JOIN` 的通用计划。`filter: Option<String>` 保留规范化筛选，`group_by: Vec<String>` 则表示分组键；`limit: Option<u64>` 限定保留的行数，分组视图不能用它。源标识、输出投影、筛选规则、分组键与行数上限都在同一个定义对象中。这里没有「按时间戳只取增量」的状态字段，重算查询与定义之间也不会自动推断哪些行发生过变化。这些字段描述的是读取规则而不是已经计算的结果；它们不记录某次刷新在何源版本成功，更不会把一次外部结果转换声明成可长期缓存的数据。

### 物化行和视图元数据

视图底层是 Lance 表，绑定数据库连接、表名和数据集。物化的是结果行和 Arrow 行的列序与类型，不是源表一份拷贝。行快照带着自己的分片引用，不保存源每行到新行的增量索引，也不会记录每个派生值读取时所用的全部外部上下文。`MaterializedView::definition` 从当前 schema metadata 取定义，`definition_sql` 返回 canonical 拼写。`RefreshMaterializedViewResult.source_version` 是重算输入版本，`version` 是重写后的视图版本；两个表各自的计数不能混用。

`RefreshMaterializedViewBuilder` 同时持有待刷新的 view、`source_version: Option<u64>`、`full: bool` 和预算 `options`。`full` 对本机是调用语义提示，嵌入实现的本地 `execute_refresh` 始终用 `RefreshMode::Rebuild` 返回；远端则能按服务支持选其它模式，没有指定时服务决定。`RefreshMaterializedViewResult` 中 mode、rows_written、source_version 都有 Optional 外层，native 成功路径提供实际值，远程 client 不得因字段是 Option 就把未知当成零。`rows_written` 来自输出批次计数，是刷新本次输出的行数，不等于源遍历行数、文件增量、缓存占用或版本回滚范围。

## 怎么实现的

### 从建视图到一张真实表

`Connection::create_materialized_view_from_query` 接受名称和定义一个 Builder；`execute_native` 路径也要通过可维护的查询解析、定义/源 schema、初始物化等阶段。文档说明建完默认先完成初装，`with_no_data` 可以跳过这次填充。跳过初装不是合并一个新版本：视图表已经可以建立，结果行要另行刷新后才存在。进入方式不同还可能带出自动刷新、现代 data 或初始填充等异步组织；别将每种 builder 都当同一条同步调用链。

Builder 不只是向内核传 SQL。`prepare_declaration` 与 `prepare_definition` 还整理计算列输入。物化行里可以有由计算列规则派生的字段，若规则读到一个不投影给用户的源列，它会用内部输入列承接；`input_column_name` 生成带 `INPUT_COLUMN_PREFIX` 的名称，嵌套分隔符也会转成合法顶层名。输入列服务计算规则，不等于公开输出，也不意味着原来源改了一行后只需替换那一个格子。

### 从 SQL 文本变成能维护的查询形状

对 SQL，`query::extract` 只接受一条 `SetExpr::Select`；第一个 FROM 项必须是表，而不是直接放函数。表别名目的不清晰，读取源别名不允许；源限定名可能是命名空间加表。第二项可以是 `UNNEST` 或位置参数函数并要有别名，更多 FROM 项拒绝。`check_grouping` 不接受分组加展开，引导先在某视图分组，再从该视图展开；不允许 `SELECT *`、`GROUP BY`、`LIMIT` 同用，也不允许 SQL `HAVING` 或分组修饰符解析出来悄悄丢弃。这项拒绝是服务承诺的一部分，而不是漏做了某种数学优化。

从 SQL 直接建，完整查询中的字段/筛选都成被保存的定义。从构建器只给部分列和谓词时，调用者还要处理构造接口本身的限制；所以需要复现重新定义必须选择与存储 canonical query 一致的入口，平面 schema 不能当 SQL。`canonical_tokens` 会把双引号和反引号识别为标识符，再通过 `ident_sql` 输出规范拼写；`canonical_expr` 还检查表达式直至 EOF。需要引用时，例如名字是关键字、含空格或字面大小写而非纯小写，保存与规划就都用可读回的形式。文本看起来只是大小写和引号不同，也会影响在规划器中名称是否指向同一输出。

### 只有合法形状，才能交给规划器

`plan`/`grouped::logical_plan` 的关键是先用空源 schema 验证查询的列引用、类型、聚合与 projections，再依据规则决定扫描哪些输入。样本数据的值不能决定 schema 能否计划；需要的列从表达式引用收集、去重并排序，空数据验证输出仍应有正确类型。刷新时源真实表上有扫描路径，分组方案则先按源实际 Arrow schema 规划，结合源真应执行的谓词和输入列。不能把一张无数据的表当可以得出任意数值的计算器，也不能以静态例子计划代替 GPU 后处理全程。

`Plan` 中的 `inputs` 不是「所有列都要从存储读出来」；只让投影、谓词、聚合和计算列声明所需列进入扫描。某些输入只是中间用途。最终输出出去的行按字段的结构化类型使用 `to_view_batch` 对齐；若预期和实际类型有差异，后续不能靠全局宽松转换来掩盖，因为这会改变约定的视图 schema，也会改变后续索引的含义。

### 源过滤在何时进入查询

普通原生源有扫描投影和过滤能力，能够在读源时压掉一部分不需要的行。展开列表时，过滤是否在展开前就能保序需要规划：若外层 GROUP BY 或函数展开作为数据层次改变，单纯拿原始谓词先筛并不保证结果一致。`compute_stream` 对 grouped 直接交给 `grouped::stream`，本段不会沿用非分组路径那种 pushdown 假定。`stream` 会对源施加过滤、投影所需输入，再经 DataFusion 执行整条带分组的逻辑计划，最终流中转换到视图 schema。分组先需要全源相关的行，本仓库不维护跨所有源碎片的每组增量计数。

### 展开列与顶层类型的关系

`physical_unnest` 区分顶层列表列 `UNNEST` 与本机不能作为该视图类型的组件函数。后一类需要远端，原生源上会被报为 `NotSupported`，不能在本地悄悄把函数 flatten 成另一个列解释。`ViewUnnest` 由源列名和别名组成，展开计划在源行结果上执行，再映射给视图行。这样字段名和结果列序都是由建表时的 schema 决定；执行图层中的某一行可以变，但类型系统不会每次自动重新定义输出列。

### 本地执行：读取计划不是一次次覆盖一定成功

`execute_refresh` 进入后做互斥、重载、表资格、定义和原源资格检查，这些都是提交之前的前置条件。`reload` 是拿到比较大的实际当前状态，不只是在调用者手里的旧句柄记账。`RefreshMaterializedViewBuilder::validate` 会在之前拦截预算参数非法值；资源选项用于支持这类作业的后端，本地原生表带这些选项是 `NotSupported`，不应依赖其被静默忽略。本机刷新还有实验能力开关，具体可用性应符合入口实际检查，不能由「这个函数存在」推断默认客户端就保证支持。

执行还检查 `physical_unnest`、视图已存字段与源重算字段。按序比较名字、数据类型和 nullable：若已有非空字段的计划结果可空，字段合同会变，接口回报 schema 需重建。计算列存在但要求不可空而重算可空，也在这里被拦下。失败发生在结果流提交前，不对旧结果做部分覆盖；但调用若已经花了计算或写出临时部件，错误不承诺自动回收所有临时资源。

### 原子替换只是提交层承诺

`replace_fragments` 中使用未提交的追加流。如果该写返回的操作不是追加，报错 rejected；拿到 `new_fragments` 之前还不能删除旧分片。提交同时指明旧分片全删和新分片列表，并附一个 `inserted_rows_filter`。`refresh_conflict_filter` 取当前视图第一个字段的 ID，建立只含内部刷新标记 `REFRESH_TOKEN_ID` 的键存在过滤器；这个生成标记不是靠猜测用户业务主键来判重，也不是每行都执行一次读确认。内核对真实分片和版本参与判断，本地辅助函数只做替换接线。

`Compaction` 或后台合并可能让视图版本的前进不来自同一次 refresh。函数期望提交恰为新版本，不符合则报竞态。判断后 `native.dataset.update(committed)` 更新句柄。对同进程和后台写入，乐观结果可被报出；远程 SQL 的源码入口另有服务端自动重算/异步作业模型，不能用这个本地锁机制概括它。远程 builder 的 `source_version` 明确不支持，`full` 与资源预算交给服务语法，实现在支持的服务上可进行相应计划，不能将本地全部重建的结论推广过去。

### 维护与读的关系不止刷新

视图读是表读，与普通表一样可查询，也可建适配的索引或做优化，测试确认重建后可保留向量索引，但这不代表索引在源改变后自动定义正确。物化结果是此视图自己维护的版本，源有新行时它不会自动变成最新输入。当视图被重新定义或在另一任务中刷新时，旧读者持有的旧数据集仍可读它拥有的版本；是否回收其文件受保留策略和时间窗控制。倒不是「评出一次成功就永远可读」或「一定只有两个版本存在」。保存旧版本用于快照验证，但要识别文件空间仍被利用，另有 prune 的独立边界。

## 一次操作里数据怎么变

假设源 T 在 v7 有三行：`a=1, flag=true; a=2, flag=false; a=3, flag=true`。已发布视图 V2 有两行：`flag, n` 为 `true,2`、`false,1`。新源 v8 把 a=2 的 flag 改为 true 并加入 a=4。使用默认最新源刷新：扫描不再逐行原地改 V2。视图重新查询筛选后得到 `true` 的三个键，此时发布行数是 `true,3`、`false,0`；这是全文重算的分组结果，如果用的是不带 GROUP BY 的投影将在新结果中只看到三条合格行，`false` 不再保留原计数。演示中的数值来自合格行计算结果，实际操作还会读取过滤与聚合计划所需的输入，并对每批视图字段用 `to_view_batch` 校正到目标 Arrow schema；并非把源每行原样记下后再在最终排序时自动得出与 SQL 相同的结果。

一次本地 refresh 的步骤是：取得按 URI 的本地锁并重载，从当前定义解析及检查源是否稳定 ↓ 选中 v8，并以它的数据作为输入 ↓ 暂存全部新行并记输出行数（比如 2 行） ↓ 一个 Update 提交替换 V2 当前分片，结果版本可能为 V3（若期间没有别的提交）。旧 V2 保留着旧的片引用；如果站在旧版本去读，其旧结果是可区分的。新句柄若是 V3，在发布之后读取拿到新行集。组内行跨多个源分片时，仅改一个源分片也不会允许漏扫其它输入后再提交它作为完整新结果。

此时发生另一个写入提交：若后台把视图从 V2 推进 V3，而刷新用了旧快照，且期望 V3 替换，则提交后发现当前 V4，返回竞态错误，不覆盖新的当前版本。任务可读回当前源与定义、重算、求值，并以一次完整替换重试。刷新成功后发布新视图，失败的流也不会留下旧片已经全部清空而又未发布新结果的已提交状态。新提交与旧版本成员是分开的读快照，调用方可显式选版本验证前后差异；若已有一个读者指向旧版本，应明确自己的快照，而不是把读取期间自动失去旧片当作一次物化视图刷新的效果。

## 关键取舍

- **省重复扫描，换明确的陈旧数据。** 物化行可以独立查询、索引，支持需要稳定行集的下游；写或刷新与源读取之间存在可见滞后，没做生成前不能把 V2 当作 V8。普通视图不保存结果，每次跟当前源走，也有各次读扫描的代价。
- **重写整份，换确定的发布边界。** 针对整个当前视图的替换让下游在提交前仍看旧行集，提交后看完整新结果；没有跨版本增量数。分组或源更新常需重读相关范围，实际耗时依输入、谓词和计划，不能用一个固定倍率预判。
- **定义白名单，换可校验的语义。** 少量查询形状可解析、检查、维护并从持久格式读回；复杂连接、HAVING 或局部子句未纳入，明确报错而不是把近似执行当成原查询结果。可根据组合需要拆视图，不意味着一定能自动改写为最高效的计划。

## 边界与常见误解

- **“每次读会自动刷新最新源。”** 物化视图保存自己的行和版本；读它不会触发同读快照的源查询。远端可能有自动刷新调度或保存初装控制，本地 API 调用刷新仍应把它当需要跟踪的写入；用户只读查询不会自动代填结果。
- **“源码中的 `with_no_data` 意味着本地已经支持全部分析 SQL。”** 建立视图、跳过初始结果、从工厂函数取可读表是不同状态。本地定义由受限 parser 和 schema 处理；未知的更高 format 只标为 `Newer`，不能伪装成刷新成功。远端支持的 SQL 与能力不是本地解析器的上限。
- **“既然整份替换，就能把每次变化摊成每行代价。”** 组由多行聚合形成；修改一行可能影响邻居计数、最大值、空组和唯一性。本仓库的 grouped 路径全量求值后接同一个替换事务，没有隐藏的源增量表；`source_version` 是选择输入版本，不是只补该版本之后变化的开关。
- **“本地锁能挡住其他客户端写下最新版本，或旧版本会被删掉。”** 锁只在进程内，内核仍会在并发提交时报告版本不匹配；重算未成功后旧提交状态仍在那里。旧版本可能仍受保留策略保护；有意用不存在的版本表达刷新起点不意味着结果可以立刻固化到所有存储。

## 源码落点

- `rust/lancedb/src/materialized_view.rs`：`MaterializedViewDefinition`、`StoredDefinition`、`MaterializedViewInfo`、`CreateMaterializedViewBuilder`、`MaterializedView`、`prepare_definition` 与 `RefreshMaterializedViewBuilder`，包括原生与远端的执行分流。
- `rust/lancedb/src/materialized_view/query.rs`：`parse`、`render`、`extract`、`check_grouping`、`ident_sql`，定义白名单与规范化。
- `rust/lancedb/src/materialized_view/refresh.rs`：`execute_refresh`、`compute_stream`、`replace_fragments`、`refresh_lock`、`ensure_no_mem_wal`，以及版本冲突校验。
- `rust/lancedb/src/materialized_view/grouped.rs`：`plan`、`logical_plan`、`bind`、`stream`，当前分组求值和 IVF 绑定约束。
- `python/python/lancedb/materialized_view.py`：`MaterializedView`、`AsyncMaterializedView` 与刷新建造器，绑定定义、读取与 `refresh_async`。

## 参考

- [LanceDB 物化视图模块源码](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/materialized_view.rs)：定义和刷新入口的公开结构。
- [LanceDB 本地刷新实现](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/materialized_view/refresh.rs)：完整替换与冲突检查。
- [LanceDB 分组求值实现](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/materialized_view/grouped.rs)：输入投影、绑定和分组结果流。

## 与主核 / AI 的关系

对需要反复使用的检索证据行，先物化成明确版本的集合、再建索引可能降低每次重新解析的负担。代价是模型上下文引用的是当时写出的快照，源资料撤回或补充后，读取快照不会替你重跑规则；还要重新评估已建派生列和索引与目标版本的关系。此外，视图结果可被用于检索或人工核验，其内容是否过时由此版本对应的输入和刷新调度决定。源记录被撤回并不等于已物化结果自动消失，向量召回是在该快照上工作的，不能代替重新执行过滤规则。应用应为需要准确时效的模型上下文选定合适版本；刷新重写结果也不意味着已有下游记忆或模型参数随之更新。
