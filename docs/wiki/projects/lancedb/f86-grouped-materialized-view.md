---
project: lancedb
feature: grouped-materialized-view
title: "带 GROUP BY 的物化视图：全源分组求值，绑定 IVF 分区模型"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/materialized_view.rs
    symbols: [MaterializedViewDefinition, refresh, MaterializedView, create_materialized_view_from_query]
  - path: rust/lancedb/src/materialized_view/query.rs
    symbols: [parse, render, check_grouping, canonical_expr, ident_sql]
  - path: rust/lancedb/src/materialized_view/grouped.rs
    symbols: [sql, plan, logical_plan, bind, bind_column, ivf_columns, stream, IvfPartition, IVF_PARTITION]
  - path: rust/lancedb/src/materialized_view/refresh.rs
    symbols: [execute_refresh, compute_stream, replace_fragments, replace_materialized_view_fragments]
---

# 带 GROUP BY 的物化视图

## 先讲个场景

一批客服记录按类别和批次持续追加，人想看的是「常见类别各有多少」的清单，而不是逐条查看原文。这个视图一旦定义，就不能把输入的一条新记录简单当作某个计数单独加一：源数据可能重新分类、删除、满足另一筛选条件，或晚到的新批次带有以前没出现的键。发布者希望已经查询的上游始终能看到完整快照，因而选择了先求值再整份发布的方式。

本页以本地实现的普通 `GROUP BY` 为核心。另一个很相近的名字 `ivf_partition` 也在分组定义里可用，另一个同名分组调用把源向量按 IVF 分区模型转换成组键。两者都在同一定义体系里，但可以是普通表达式分组，也可以使用函数分组，不能由调用名字统称成同一种增量统计，更不能靠源分片各算一份来替代全源求值。两者共同的校验方式值得分开读：哪些查询能在本仓库表达，哪个模型绑定源列，一次结果究竟怎样产出。

## 一句话职责

本地分组视图把源表按 `WHERE`、分组键与聚合表达式求成「一组一行」，在刷新时把完整结果经片上替换提交。`grouped::plan` 负责在空源 schema 上规划及收集输入行；`grouped::stream` 在读源时绑定模型并让 DataFusion 做分组；`replace_fragments` 一次替换当前物化行。它不会按源分片独立增量累计每组。

## 机制是什么

### 有 GROUP BY 并不自动是增量视图

普通投影视图的每次重建可以仅改变对应行；这个分组视图的当前结果是一份被查得出来的表。组可能由同一个源片的多行构成，也可能跨不同源片。源更新某个聚合输入，需重读当前查询相关的所有输入才能重新算出符号、空组、若干聚合值和对应键。本仓库执行完整分组，再把整批结果作为新版本。

`grouped::sql` 生成的是给 DataFusion 的逻辑查询，不以组号遍历源。`logical_plan` 做语义检查并生成类型化的逻辑计划。`stream` 返回记录批流，并非只返回计数的标量，也不同于每源行直接映射的普通流。它的输出随后交给 `replace_fragments`；整表替换保证读不到中间只在新旧各取一半的分组。

<figure class="wiki-viz" data-viz="lancedb-g71-grouped-plan-branches" data-kind="flow-chart" data-title="分组视图的规划与模型绑定：明确保留支持形状，拒绝无法证明的分组"></figure>

### 分组与展开：两条独立结构不能随意套叠

`check_grouping` 判断的是查询中的结构资格：若有分组，则 FROM 中不能有函数或列表展开项，不能是无别名的全输出星号，不能附带 LIMIT。不同机制可以组合，例如将分组视图再作为源给另一视图展开，不是在同一个定义里同时执行两者。拒绝本身把复杂查询留在定义白名单之外，避免解释出与原来不定行数不同的结果。

查询字段支持显式表达式加输出别名；裸列可由其末级名作为输出。GROUP BY 支持平凡表达式列表，不允许 SQL 的整组修饰、ROLLUP 或 GROUP BY ALL。HAVING 未建模；若意图是只保留某阈值以上的组，可由已有聚合表达式的等义筛选规则完成，或先付诸更复杂的受支持定义。SQL 代入并重排后要与存储的规范 SQL 一致，不能靠 `parser` 接受某项后就把它的影响忽略。

### 源上的普通筛选与展开输入

`stream` 给源扫描器传入 `filter` 并投影 `inputs`。这些输入由逻辑计划表达式的源列引用计算并去重：只选聚合结果不代表存储只需读计数，计数要读决定它的输入列；有过滤需要才能确定哪些行合格。不过不会被视图投影出来的中间输入不自动成为公开字段。如果某字段仅参与求值，仍可在扫描中作为输入而由聚合结果替代。

生产路径下，源过滤和投影在进入 DataFusion 之前发生，接着用上述空模型会话重新执行分组逻辑计划。不是对类似多级查询的嵌套结果再过滤；分组不能在一个源分片上先出组计数，然后指望后续算子将各分片的不完整统计直接合并。这里没有为这种错误分发方式安排额外约定。

## 数据结构长什么样

### 定义上分组键与投影的对应

`MaterializedViewDefinition` 仍保存唯一源 `source_table` 和命名空间、`projections: Vec<ViewProjection>`、`filter: Option<String>`、`group_by: Vec<String>` 与 `limit: Option<u64>`。其中 `projections` 的每个 `expression` 先计算，`output` 是视图中的字段名；元数据用 SQL 与 format 表示，在本地解析、规划之后才进入分组执行。`group_by` 中的键可以是表达式，不是必须为结果字段的名字；`limit` 在分组视图路径必须为空。`lateral` 也必须是空，分组后再横向展开可另设后续视图。

例如 `SELECT category, count(*) AS n FROM docs WHERE live = true GROUP BY category` 的逻辑边界是：键列选择类别，输出有类别与计数，源列 `live` 只用于筛选。`grouped::plan` 将谓词与分组键规范化、保持其他投影项，再利用源 Arrow schema 的计划收集输入并得到输出字段。为过滤需要读取的源列，即使不进入输出，也会正确进入输入集合；定义了什么规则与已经有多少条结果行不能相互替代。

### 结果行与聚合状态的所有权

一行分组输出由至少一个键及相应的 aggregate 值组成。键若为多个表达式，则多个值共同区分一个组；两个不同源文件里相同的组键对应同一输出键。输出表里的 position/分区片记录通常是它保存与重写的内部布局，不是定义中的组号或源分片号。物化后你可能看见一个组占的记录跨输出 Arrow batch，计划无需知道原来的哪些源行合到了那一行。

`stream` 接收 `inputs: &[String]`、目标 `schema: SchemaRef` 和共享 `rows_written: Arc<AtomicU64>`。来源是当前源快照；每个批次经 `to_view_batch` 转换后计算 `batch.num_rows()`，所以统计的是输出结果行数，而非源扫描行数。`RefreshMaterializedViewResult` 还带刷新的 `source_version` 与视图 `version`、`mode`，用来说明输入来源与结果版本而非源文件分布。`row_written` 是内部原子累加，由单次流计数，不会跨并发 reader 汇总源行读取数。

### IVF 分区模型的绑定对象

`IvfPartition` 是一个标量函数实现，携带 `bindings: HashMap<String, IvfBinding>`；`IVF_PARTITION` 为函数名，保存的是分区原则而非物化结果。`bind()` 先用 `logical_plan` 在源 schema 上走一遍计划，用 `ivf_columns` 遍历逻辑节点的表达式，寻找 `ivf_partition(column)`。参数必须是源表的裸列，如果有常量、嵌套函数等，不在支持白名单；找不到绑定的列不能假装全归某组。找到的列名校验、去重，再通过 `bind_column` 打开对应列上的 IVF 模型。

`IvfBinding` 保存同一索引的分区赋值信息，模型的核心是 IVF 的 `centroids` 与 `metric_type`。遍历源索引时要求字段匹配指定列，能取得模型的索引才参与。同一名称中多个段若出现不同指标，或同一分区模型的质心数据不一致，会报 `InvalidInput`，因为把一个段的模型拿来分配给全表会让别的段按错模型编码。它要求物理模型足够一致才能提供跨行的稳定分组含义；这不代表实际重算不会重新训练或改变源索引，也不意味着任何区号跨数据集相同。

## 怎么实现的

### 用同一规划器筛出可支持输入

`bind()` 的第一步是构造源 Arrow schema 的 `EmptyTable` 作空数据源；通过 `session(HashMap::new())` 得到仅含基础函数能力的会话，执行逻辑规划，不扫描数据。`ivf_columns` 递归访问每个逻辑节点的表达式：对 `Expr::ScalarFunction(call)` 找准确名字 `ivf_partition`，只接受一个 `Expr::Column`；其它参数记录首个 misuse 并返回非法输入。因此模型不是按文本 grep 调用名识别，它从已规划表达式判断绑定。`check(source, definition)` 的公开内部入口是 `bind(...).await.map(|_| ())`，把绑定失败转为视图定义不能使用的早期错误。

逻辑计划用 Arrow schema 算出返回类型和字段 nullable，同时把输出中默认声明列移除；具体结果流的类型要符合该 schema。若这边验证通过，刷新还要以真实物理 schema 再对一次。这两个阶段不存在「建时看到有空行所以不报错、后面结果却随任务自动转换成另一个 schema」的默认豁免。

### 决定可见的物化列

`grouped::plan` 先检查分组限制，再分别规划谓词表达式与投影表达式。在 `definition` 内调整输入键的规范化拼写和规范化谓词，随即调用 `logical_plan`，同时用 `ivf_columns` 在解析后的计划里检查函数参数的合法形式。接着全面遍历节点的 IR 表达式收集源列引用，只保留当前源 schema 真存在的字段，排序去重得到 `inputs`；再取逻辑计划 schema 的字段、清除声明默认栏，合成通用 `Planned`。这份规划结果给刷新输出字段合同，不能将外部表的计算表达式执行契约当作可以随意改列名的自由转换。

### DataFusion 分组一次完成

`stream` 的谓词来自同一个查询形状，常规普通投影可走扫描端谓词下推，分组路径仍需要跨输入形成组统计。对普通分组不杜撰额外预聚合逻辑，整个结果由当前所选输入与聚合表达式求值得到。它使用前述逻辑规划器将 source 表示为 `read_one_shot` 输入，让分组逻辑计划看到真实批次。`ctx.execute_logical_plan(planned).await` 和 `execute_stream` 取结果流。运行期间可处理多个批次的流式聚合，但计划读的是整个所选源；输出组数增大使结果更大，也未必让需要读取的源减少，实际耗时仍受计划、并行度和数据分布影响，不能画出无依据的固定耗时曲线。这里只负责把完整聚合结果送入替换流程，不会把各组历史中间值当成可长期维护的增量容器。

### 组键和聚合输出的关系

每个源的键组合形成同一个聚合组，聚合函数规范由 SQL parser、DataFusion 与受限计划共同决定，并不是先遍历视图每条输入再查询计数。本页没有固定分组数量或基数阈值限制，样本用两三个类别只是说明多行的合并方式。输出中键值相同的每个记录若匹配 schema 就能进批；同一个组不该拆分后再被重复相加。最终提交的新片只装此次计算结果。实际分区数与批次数量由执行引擎决定，不由示例的绘图长度表示。

### IVF 绑定遇到重训和索引缺失

`bind_column` 通过字段在源 schema 中的位置匹配索引字段。它会读取索引列表，尝试打开向量索引并取得 `ivf_model().centroids` 与实际 `metric_type`；打开失败或没有模型会跳过候选，最后如无唯一兼容候选，返回 `InvalidInput`。字段找到而模型缺失，就成为显式失败，不是把向量随意归到默认零组。同索引名不同段必须采用同一指标和相同质心，否则拒绝。字节向量只按汉明指标分配，浮点向量则不用汉明；余弦模型会先归一化向量，再以 L2 距离分配分区。空向量或余弦零向量不能放置时保留空分区值，而不是谎称落入第零组。该动作绑定的是分区模型与分配器，而不是直接做最近邻查询。视图的反复刷新可能随着源索引维护而选到不同模型；对上游比较时需把视图版本和源模型变化一起核对。

### 两种函数环境不同

普通分组规划用空会话检查表达式，它没有真实数据，所以容易忽略另一个约束：绑定 `ivf_partition` 时需要一个确实可用的模型。这里将数学计算与函数绑定分开。`session(bindings)` 把已绑定列加入标量 UDF，再执行查询；执行期间 `IvfPartition.invoke_with_args` 取得源的向量列，调用 `binding.assign`，返回 Arrow 分区列。入口的普通文本还没被解释为函数结果，数据实际来了才执行分区分配。由此同一逻辑计划可以在不同类的源索引模型下使用，但仍需定义可表达、数据字段对应。

### 替换与竞态仍是同一套协议

`compute_stream` 在 `definition.is_grouped()` 成立时直接调用 `grouped::stream(...).await`，非分组路径的扫描 pushdown 判定不覆盖它。完成后的记录流进入 `replace_fragments`。函数记录当前视图的版本和旧片 ID，通过未提交 Append 创建新片，再用一次 `Operation::Update` 移掉旧片换入新片，检查已知版本及刷新标记。grouped 路径没有设计另一套非原子的提交协议；如果发生其他提交，即使只是一次 compaction，也可能让期望版本不满足，需从当前状态重新求值。

<figure class="wiki-viz" data-viz="lancedb-g71-grouped-model-matrix" data-kind="matrix-grid" data-title="IVF 分区绑定：列、模型、类型与空的边界"></figure>

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="lancedb-g71-grouped-recompute" data-kind="step-machine" data-title="源筛选、聚合与完整替换：旧组结果不被原地修改"></figure>

设源表有三条合格记录当前视图 V1 保存两组结果，其中 `faq → 2`、`note → 1`。运维删除第二条 note，并加入 `(faq, true)`，筛选后源有两组数据：faq 从头到尾可以指定为 key=`faq`，新的完整派生的计数是三，note 输出组在一份新结果中不再存在。计算完的新行集必须是完整的：没有留下来源的 note 行不再拷进结果，faq 的两条旧贡献与新加入的一条共同形成这次计数。不能拿旧结果就地做 `faq+1` 和 `note-1`，因为任意源数据还可同时修改键名、筛选规则语义或聚合类型。

刷新在旧视图 V1 上取源快照 s8。先在当前定义上用源 schema 规划，选择分组函数所需的输入列；投射到计划包括 key 与计数来源。若含 IVF 分区，刷新会通过索引查找模型，并检验同一组模型的质心、指标一致。DataFusion 处理完整源，得到新行集并形成流。提交阶段用 `removed_fragment_ids` 清掉 V1 分片，加入全部新片，结果是 V2 可用版本。旧读者拿 V1 仍能看到旧计数；V2 读者一次转看到整批新结果。底层文件是否回收由另一规则负责。

若输入在同一刷新中变更：指定 `source_version` 就会选择该快照而不是后来的源；不指定则采用当时打开得到的快照，可多批读取。并发写入把视图从 V1 推到 V2，本次再以 V1 计算的结果期待 V2 替换时，若当前已是 V3 会报竞态。需要重新读取新源和新视图版本后重算，而不继续提交刚算出的过期结果。每组只拥有这时查询得到的一份计数；刷新替换整组行集后，不能让一部分读者仍从新旧两批中拣行。各表版本都有其字段，旧 V1 即使被保留，以 V2 为当前的查询不会因为旧记录可读就把它算进新的总量。

## 关键取舍

- **全量分组，换完整结果。** 跨分片的键会改变全局的组计数，只更新存活新旧对应的某一片会产生漏计和多计。每份组结果按一个当前快照重建，语义简单但源数据大时，算子需读取足够源，内存、延迟应依运行规模观察，不能由本页给出某种固定库总量速度。
- **不接受未支持的 SQL，换失败可解释。** `HAVING` 与分组修饰未纳入，不能据此向调用者保证任意分析查询成功；复杂逻辑可以明确返回语法限制，避免不正确的表达被误当原查询结果。展开可拆为另一层视图，也不保证拼合后拥有最佳执行计划。
- **让模型固化为绑定，换可读分组解释。** `ivf_partition` 的分组用源上真实、同质的 IVF 模型定义，查不到或模型不同即拒绝。训练、重训与新索引是外部变更，不是数据分组函数凭空承诺的永久映射。普通 `GROUP BY` 不受这些模型限制。

## 边界与常见误解

- **“带 GROUP BY 就是增量维护，或者只改一个源片就够了。”** 当前实现是全量求值后整份提交，不维护跨源碎片的每组增量计数。删除可使一个组消失，合法源行数不等于视图行数；分组键相同的源行落到一组，组号、源分片号和输出表版本不是同一个字段。
- **“向量分区视图只需查到索引名，结果会永远固定。”** 绑定每次刷新重新选择，同列出现多个歧义索引、缺列类型适配或段间模型不一致都会被拒绝；已有合法模型也会随维护改变。查询得到的结果仍是此刻视图版本保存的行，不是每次读时重新按模型分组。
- **“先过滤、分组，再用另一组函数展开可在同一视图组合。”** 这些动作分阶段可读；同一分组视图拒绝横向展开和无说明的派生修饰。刷新始终复用规划器对当前 schema 的检查，源列消失会改变可计算结果。

- **“刷新时只要新增出现的分组，旧组用上一版计数即可。”** 同一组可能因掉出一批旧成员而变小，所有成员的函数输入也会变；避免漏算只能按查询要求把应参与计算的行读全。当前结果是又全又旧两张表中的哪一个，应通过版本和源快照判断。

## 源码落点

- `rust/lancedb/src/materialized_view/grouped.rs`：`check`、`plan`、`bind`、`bind_column`、`logical_plan`、`stream`、`IvfPartition`、`ivf_columns`。
- `rust/lancedb/src/materialized_view/query.rs`：`canonical_expr`、`check_grouping`、`parse`、`render`、`ident_sql`，以及分组修饰的拒绝。
- `rust/lancedb/src/materialized_view/refresh.rs`：`compute_stream` 的分组分派、`replace_fragments` 的原子替换和版本检查。

## 参考

- [LanceDB 分组物化视图实现](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/materialized_view/grouped.rs)：规划、模型绑定与执行流。
- [LanceDB 本地刷新与替换](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/materialized_view/refresh.rs)：当前版本和旧分片一起替换。
- [LanceDB 查询形状检查](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/materialized_view/query.rs)：可保存的分组表达式及限制。

## 与主核 / AI 的关系

文档摘要可被分成组后用于报表或缓存，物化版的完整重算避免模型查询反复计算同一批统计；但它保存的是已成功物化的组，并非模型可实时归纳的证据。上游删除、撤回文档或变更筛选条件并不会由聚合值自行推导，检索应用应以实际源版本和结果版本追溯，若应用需要随时看见新源的总计，必须在业务允许延迟内显式求值并发布；grouped 视图不会在任意一次读取时自动按最新源刷新。指标旧的组虽有有效查询结果，却不应当用来证明源的新状态；物化只是一次计算的成果，和查询时动态求聚合是两种操作。

