---
project: postgres
feature: query-preprocessing
page_type: feature
schema_version: 2
refs:
  - path: src/backend/optimizer/prep/prepjointree.c
    symbols: [preprocess_relation_rtes, preprocess_function_rtes]
  - path: src/backend/optimizer/prep/preptlist.c
    symbols: [preprocess_targetlist]
  - path: src/backend/optimizer/prep/prepagg.c
    symbols: [preprocess_aggrefs]
---

# 查询树预处理

<figure class="wiki-viz" data-viz="postgres-e02-query-preprocessing" data-kind="flow-chart" data-title="查询树预处理：关系 RTE、目标列表与聚合编号"></figure>

## 一句话职责


查询树预处理把解析重写后的 Query 整理成后续优化能够统一分析的关系、表达式和目标列结构。

在路径搜索之前，优化器对 Query 做一批预处理：`preprocess_relation_rtes` 读关系的属性/NOT NULL/继承子类并替换虚拟生成列，`preprocess_function_rtes` 常量化简并把可内联的函数 RTE 改写为子查询，`preprocess_targetlist` 按语句类型补齐目标列并加入 `ctid`/整行/行锁/MERGE action 等 resjunk 项，`preprocess_aggrefs` 为聚合查 `pg_aggregate`、解析多态类型、判定可共享的转移状态并编号；同属预处理的还有上拉子查询/子链接、降外连接、展开 UNION ALL 等改写。

## 先讲个场景


一条 SELECT 在解析器（parser）与分析器（analyzer）手里变成一棵 `Query` 树。这棵树基本上是 SQL 语句的直接翻译：FROM 里可能写着子查询、函数、带继承的表；WHERE 里有 IN 子查询与各种布尔表达式；目标列表里有聚合函数、窗口函数、`RETURNING`、系统列（`ctid`、`tableoid`）……如果优化器直接对这样一棵树做路径搜索，会很吃力：它不知道哪些列必不为空、哪些子查询可以摊平成连接、哪些聚合可以共享一次计算。
所以在「路径搜索」之前，有一批**预处理**步骤。它们不选索引、不排连接顺序、不算代价，只做一件事：把 Query 树改写成更容易分析的形式，并把后续阶段需要的元信息算出来、挂到树或 `PlannerInfo` 上。例如：
- `preprocess_relation_rtes`：对每个关系 RTE 读出属性与 NOT NULL 信息、记录继承子类，把对虚拟生成列的引用替换为生成表达式。
- `preprocess_function_rtes`：把函数 RTE 的表达式做常量化简；能内联的函数调用改写为子查询，让它参与后续优化。
- `preprocess_targetlist`：按语句类型补齐/调整目标列，加入执行器需要的 resjunk 列（行标识、RETURNING、行锁等）。
- `preprocess_aggrefs`：为每个聚合调用查 `pg_aggregate`、解析多态类型、把可以共享状态的聚合归到同一个 aggtransno。
- 还有更大的一类「上拉/下推/降级」：把 FROM 里的子查询上拉、把 WHERE 里的 IN/EXISTS 子链接变成半连接、把外连接降为内连接、把简单 UNION ALL 展开。
这一页讲的是这些预处理步骤的职责、实现要点与边界。上拉子查询、子链接与集合运算的详细机制另有专页（「子查询变换」）。

## 数据结构长什么样


### 被改写的对象：Query 树

预处理的输入输出都是 `Query` 的结构：`rtable`（`RangeTblEntry` 数组，每个 RTE 可能是一个关系、子查询、函数、VALUES、连接、CTE 引用等）、`jointree`（FROM 子句的连接树兼 WHERE 条件）、`targetList`（目标列与表达式）、`groupClause`/`groupingSets`/`havingQual`、`windowClause`、`sortClause`、`distinctClause`、`limitCount`/`limitOffset`、`setOperations`、`rowMarks`、`withCheckOptions`、`onConflict`、`returningList`……预处理既改「树里的表达式」（比如用生成表达式替换生成列引用、对表达式做常量化简），也改「树的结构」（把子查询的 RTE 上拉、把子链接换成半连接、把外连接改成内连接）。

`RangeTblEntry` 的 `rtekind` 决定它是什么：`RTE_RELATION`（表/视图）、`RTE_FUNCTION`、`RTE_SUBQUERY`、`RTE_JOIN`、`RTE_VALUES`、`RTE_CTE`、`RTE_RESULT` 等。预处理里针对不同种类做不同的处理，并会在 RTE 上打上一些标记（例如 `rte->inh` 是否要展开继承、`rte->lateral`、`rte->security_barrier` 等）。

### 预处理引入/填充的数据结构

**resjunk 列**：`TargetEntry` 的 `resjunk` 为真表示这一项只是给计划用的辅助信息（不出现在结果输出中）。`preprocess_targetlist` 对 UPDATE/DELETE 等会追加若干这样的小项：被更新的列号（`resjunk` 的整数常量）、`ctid`（行标识）、整行（whole-row）、行锁标记、MERGE 的 action 等。`ctid` 被用来让执行器找到要修改的堆行，而且对 `EvalPlanQual`（行被并发改了之后重新检查）也要用到。`tableoid`（分区表的来源）也在这里加入。

**`AggInfo` 与 `AggTransInfo`**：`preprocess_aggrefs` 为这层里的聚合建两张列表（挂在 `root->agginfos` 与 `root->aggtransinfos` 上）：每一个不同的聚合调用组对应一个 `AggInfo`（同一种聚合函数 + 同样的参数/排序/去重/过滤），每个共享的转移状态对应一个 `AggTransInfo`（记录转移函数、final 函数、转移状态类型、初始值、是否有 volatile 子表达式等）。`Aggref` 节点本身被写上 `aggno`（对应哪个 AggInfo）与 `aggtransno`（对应哪个转移状态）。两个不同的聚合若共用同一个转移函数与同样的输入（例如 `sum(x)` 与 `avg(x)` 都用同一个 sum 转移，只是 final 不同），就会共享同一个转移状态 —— 执行器只需算一次转移，两次 final 各取所需（注意：多个 final 对状态的读取是只读的，不会互相破坏）。

### 元信息的去处

`Plan` 阶段需要的这些信息有两处去处：一类写回 Query 的节点里（Aggref 的编号、TargetEntry 的 `resjunk`、RTE 的 `inh` 标记等）；另一类挂在 `PlannerInfo` 中新增的字段上（`agginfos`、`aggtransinfos`、`partition_directory` 之类）。预处理完成后，`subquery_planner` 才去调 `query_planner`/`grouping_planner`，它们读的就是这些被整理过的东西。

### 被改写的几类节点

`RangeTblEntry` 是预处理最常碰的节点：除了 `rtekind`，它还有 `inh`（是否要展开继承/分区）、`tablesample`、`security_barrier`、`selectedCols`/`insertedCols`/`updatedCols`（列权限）、`coltypes`/`coltypmods`/`colcollations`（函数或子查询的列类型）、`lateral` 等字段。预处理会读它、在它上面设置标记、把 `funcexpr` 变成子查询表达式。`TargetEntry` 的 `resjunk` 与 `ressortgroupref` 两个字段在 `preprocess_targetlist` 里被大量使用：前者决定这一项是否进入最终输出，后者把它与 ORDER BY/GROUP BY 的分组引用关联。`Aggref` 的 `aggno`、`aggtransno`、`aggdivno`（若有）在 `preprocess_aggrefs` 后变成有意义的编号 —— 在此之前它们只是占位。还有 `PlaceHolderVar`（子查询上拉时「需要延迟计算」的表达式）与 `PlaceHolderInfo`（记录它该在哪里计算），它们不是预处理里 `preprocess_targetlist` 直接建的，而是上拉子查询后由 `assign_planner_vars` 一类步骤引入，属于同一段「整理 Query」的工作。

## 机制是什么



预处理不是路径选择，而是为优化器后续识别关系、约束和表达式语义准备输入。关系 RTE 处理会检查继承标记、收集 NOT NULL 属性并展开虚拟生成列；函数 RTE 会做常量化简并尝试内联为子查询。目标列表处理依语句类型补齐或调整目标列，也会加入执行所需的 junk 列；聚合预处理则为相同或可共享状态的 Aggref 编号。

这些步骤有明确边界：此机制不决定扫描/连接算法，也不执行聚合计算。它允许原地改写 Query 与 Aggref；后续 `PlannerInfo` 构建和路径生成依赖整理后的表达式与目标列，执行器最终消费计划所需的输出列。

预处理要回答三个问题：SQL 里的「关系」到底指什么（哪张表、哪些继承子表、哪个生成列）；「表达式」能否被安全改写或内联；「执行器需要的额外信息」有哪些该显式放进目标列表。它不改计划，却决定了后续能否做某些推理 —— 没有 NOT NULL 的收集，谓词下推就不敢把条件移到内连接里；没有聚合编号，执行器就无法共享转移状态；没有 resjunk 的行标识，UPDATE/DELETE 就找不到行。

预处理要回答三个问题：SQL 里的「关系」到底指什么（哪张表、哪些继承子表、哪个生成列）；「表达式」能否被安全改写或内联；「执行器需要的额外信息」有哪些该显式放进目标列表。它不改计划，却决定了后续能否做某些推理 —— 没有 NOT NULL 的收集，谓词下推就不敢把条件移到内连接里；没有聚合编号，执行器就无法共享转移状态；没有 resjunk 的行标识，UPDATE/DELETE 就找不到行。

这一组预处理服务的是「让后面的推理有据可用」。举例来说：谓词下推与外部连接化简需要知道某列是否 NOT NULL；连接顺序枚举需要先知道 WHERE 里的 IN 子查询能否变成半连接、FROM 里的子查询能否上拉成平表；聚合与窗口的规划需要每个聚合调用有确定的编号与状态定义，才能在代价估算与后续计划里按编号找到它。预处理也许看起来只是「动手工活」，但正是这些改写决定了搜索空间有多大。

## 怎么实现的



1. `preprocess_relation_rtes` 遍历初始 range table，只处理关系 RTE；以已有锁状态打开关系，检查继承子类、缓存 not-null 属性，并在需要时以生成表达式替换虚拟生成列引用。
2. 处理 jointree 与子链接之前，`preprocess_function_rtes` 对函数 RTE 的表达式常量化简，并在可行时把 SQL 函数等改写为子查询形式，使新产生的查询也能进入后续优化。
3. `preprocess_targetlist` 按命令类型整理目标列：INSERT 按表属性顺序补齐缺项，UPDATE 保存目标列号并重编号；UPDATE/DELETE/MERGE 等还注册行身份列，rowmark、MERGE action 与 RETURNING 也可能要求追加 resjunk 项。
4. `preprocess_aggrefs` 遍历表达式并从 `pg_aggregate` 读取转移/最终函数与初始值，解析多态转移类型。`AggInfo` 表示聚合调用，`AggTransInfo` 表示可复用的转移状态；将结果编号写回 Aggref 的 `aggno`、`aggtransno`。
5. 合并仅在参数、排序、DISTINCT、FILTER、转移函数及状态等条件满足时进行；含易变函数或不可共享 final function 状态时不复用。信息挂在当前 `PlannerInfo` 生命周期内供成本估算和上层规划使用。

这些预处理函数有一个共同形态：遍历 Query 的某个部分（RTE 数组、目标列表、表达式树），读取系统表信息（`pg_class`/`pg_attribute`/`pg_aggregate`）或已有分析结果，然后把改写结果写回节点或 `PlannerInfo`。它们大多是幂等的、一次性作用于刚分析过的 Query；每一个都以 `PlannerInfo *root`（或 `Query *parse`）为上下文，将结果挂在 `root` 的相关字段里。

此外，「表达式改写」这部分往往还要和求值语义一起考虑：比如 `eval_const_expressions` 折叠常量时不能折叠 volatile 函数；`inline_function` 内联 SQL 函数时要检查函数体能不能内联（含集合运算、volatile、递归等就不行）。

这些预处理函数有一个共同形态：遍历 Query 的某个部分（RTE 数组、目标列表、表达式树），读取系统表信息（`pg_class`/`pg_attribute`/`pg_aggregate`）或已有分析结果，然后把改写结果写回节点或 `PlannerInfo`。它们大多是幂等的、一次性作用于刚分析过的 Query；每一个都以 `PlannerInfo *root`（或 `Query *parse`）为上下文，将结果挂在 `root` 的相关字段里。

此外，「表达式改写」这部分往往还要和求值语义一起考虑：比如 `eval_const_expressions` 折叠常量时不能折叠 volatile 函数；`inline_function` 内联 SQL 函数时要检查函数体能不能内联（含集合运算、volatile、递归等就不行）。

从实现上说，这一组函数共享几个前提。第一个是**输入对象是刚分析出来的 Query 树**：它还没有被规划过，所有 RTE 都是「原始」的；改写由 `subquery_planner` 在合适的时机按固定顺序调用。第二个是**改写要能重复/可验证**：例如给每个 `Aggref` 编号时用「在列表里找等价项」的办法，避免重复编号；改写生成列引用时只对这次涉及的表达式做，不传播到无关位置。第三个是**改写需用系统表信息**：关系属性、NOT NULL、pg_aggregate 等从 syscache/relcache 读取（缓存的加载由那些模块负责），预处理只是消费。

## 一次操作里数据怎么变


### `preprocess_relation_rtes` 的一次遍历

对每个 `RTE_RELATION`：先确定它的继承状态（`rte->inh` 表示是否要递归子表 —— 对 `SELECT` 的普通表除非有 `INHERIT`/分区否则 false），把该表的 `RangeTblEntry` 的 `relid` 拿到，用已持有的锁打开关系（`table_open` / `relation_open` 带 `NoLock`），读其 `TupleDesc`，把每个属性的 `attnotnull` 收集到 `root->notnull_attrs`（或等价的列表）里，供后续「NOT NULL 约束推理」使用。然后处理虚拟生成列：对 `rte->selectedCols` 里的每列，若是 `GENERATION` 产生的存储列，就把该列在 `targetList` 中替换为其生成表达式（`get_generation_expr`），以便优化器看到它。它的工作很机械，就是「读系统信息、填表、改引用」。

### `preprocess_function_rtes` 的一次遍历

函数 RTE（`RTE_FUNCTION` 或 `RTE_TABLEFUNC`）里的 `funcexpr` 先被 `eval_const_expressions` 化简（把能算的常量算掉）。然后如果这个函数是 SQL 函数（`prokind` 等）或者内联可行，就尝试 `inline_function`：拿到函数的查询体，用参数替换，内联成子查询表达式（把该 RTE 的 `rtekind` 改为 `RTE_SUBQUERY` 或把 `funcexpr` 改为子查询的表达式）。内联不成功（如函数是 volatile、集合返回函数不可内联、参数不匹配等）就保留为 `RTE_FUNCTION`。这一步也处理 `LATERAL` 函数 RTE 与在 JOIN 中的函数 RTE。

### `preprocess_targetlist` 的命令类型分支

- **INSERT**：目标列表必须与表的列一一对应（缺的列补 NULL 常量或列的默认表达式），任何生成列、缺失列都被妥善处理。
- **UPDATE**：把要更新的目标列按表字段顺序放入目标列表；对每个被改列，额外输出它的「列号」信息（一个 resjunk 项，供执行器知道要改哪一列）。目标列表里也要有旧行的 `ctid`（用来定位）以及 `tableoid` 等。
- **DELETE**：只需要 `ctid`（加表 oid）；删行时按行标识找。
- **MERGE**：除了 `ctid`、新旧值，还需要 MERGE 的 action（执行器要知道是哪条 WHEN 分支），以 resjunk 常量等输出。
- **SELECT / 带 RETURNING 的修改**：输出列表中要保留 `RETURNING` 表达式；`FOR UPDATE`/行锁要求 `ctid` 或 `tableoid` 之类的可达性信息。
- 对分区表，还有 `tableoid`（知道来自哪个分区）、路由所需的边界值等。
最终得到本层的 `processed_tlist`，`query_planner` 与后续上层规划都基于它。

### `preprocess_aggrefs` 的判定与编号

对表达式里遇到的每个 `Aggref`：先确认它的聚合函数在 `pg_aggregate` 里，取 `aggtransfn`、`aggfinalfn`、`agginitval` 等；若聚合的转移类型或结果类型是多态（`anyelement` 等），就以参数的最终类型把它解析成具体类型（`resolve_polymorphic_tupdesc` 或用 `get_aggregate_argtypes` 得到的类型）。然后判断它能不能与已发现的某个 `AggTransInfo` 共享状态：转移函数相同、转移状态类型相同、输入的（参数表达式是否等价）、`DISTINCT`/`ORDER BY`/`FILTER` 是否相同、以及「这次聚合里没有 volatile 函数」（`contain_volatile_functions` 检查）—— 若都能复用就把它的 `aggtransno` 指向那个已有的；否则新建一个 `AggTransInfo`。最后为每个 `Aggref` 分配 `aggno`（同一个「聚合调用」在多个位置出现时可复用）并把编号写进 `Aggref` 节点。这些编号与状态定义在 `create_plan` 与执行器 `nodeAgg` 里被用来组织每个聚合状态的初始化与推进。

## 边界与常见误解


- 以为预处理会「选计划」：不会。它只改写 Query 与填元信息；路径、连接顺序、索引选择都在后续阶段。
- 以为 `preprocess_relation_rtes` 会展开继承表本身：它只是记录（`inh` 等）与子类；实际展开在后面的 `expand_inherited_rtentry`（分区裁剪）里。
- 以为函数 RTE 一定能内联成子查询：不，只在可行时（SQL 函数、非 volatile、参数匹配等）；否则保留为黑盒函数扫描（按估计行数代价）。
- 以为聚合的共享状态会改变结果：不会 —— 转移函数相同、输入相同、没有 volatial 副作用，多个 final 只读同一份状态；若聚合有发动或 DISTINCT/ORDER BY 不同就分开算。含 volatile 表达式时不能复用状态，因为那会改变函数调用次数。
- 以为目标列表里的 resjunk 项会让结果多出列：不会，`resjunk` 为自身的不会出现在最终输出中，只供计划内部使用。
- 以为预处理与重写规则是一回事：不是 —— 重写规则（views、rules）在 query rewrite 阶段就已经展开/改写过了（更早）；这里的预处理是优化器内部对 Query 的进一步整理。
- 以为生成的列在预处理后还是列引用：会对它做替换 —— 用它的生成表达式替换引用，以便后续按表达式处理。
- 以为预处理只对 SELECT：INSERT/UPDATE/DELETE/MERGE 也有各自的目标列表处理（行标识、列号、RETURNING、MERGE action 等）。

## 关键取舍


- **源码事实：**目标列表预处理加入 `ctid`、整行及其他 resjunk 信息，以适配更新删除、行锁和 EvalPlanQual。**架构推论：**把执行辅助数据显式放进目标列表让后续计划节点可传递行身份；若完全等到执行期临时推导，继承子表和行版本重查会缺少规划时已确定的列约定。
- **源码事实：**`prepagg.c` 拒绝对含 volatile 表达式的聚合复用，并要求 `aggorder`、`aggdistinct`、`aggfilter` 等一致；状态可共享时多个 final function 仍可分别执行。**架构推论：**保守限制避免改变调用次数及聚合语义；不做合并会重复状态转移成本，放宽条件则可能改变可观察副作用或状态内容。

- **预处理与路径搜索分离**：改写在先，代价与候选在后；代价是两段之间的接口（`PlannerInfo` 中被填的字段）很多，耦合不低。
- **关系信息从系统表读一次缓存**：NOT NULL、继承子类、列类型在预处理时读并放到 `PlannerInfo`；代价是要跟失效机制同步（relcache/syscache 已处理）。
- **函数内联成子查询**：能内联就可利用索引与连接优化；代价是内联可能改变错误可见性/调用次数（所以有严格的保守条件）。
- **目标列表里显式放 resjunk 项**：计划节点的输出里携带行标识等，简单直接；代价是每层都要传递这些额外列、内存增加。
- **聚合状态共享**：相同的转移状态只算一次；代价是判定条件复杂，且必须保证没有 volatile 副作用。
- **对表达式做静态分析（volatile 检查、等价性判断）**：能安全做很多改写；代价是「保守地放弃」的情形多，而且分析本身的正确性是正确性关键。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/optimizer/prep/prepjointree.c` | `preprocess_relation_rtes` | 读取关系元数据并展开规划期虚拟生成列 |
| `src/backend/optimizer/prep/prepjointree.c` | `preprocess_function_rtes` | 常量化简函数 RTE 并尝试内联转换 |
| `src/backend/optimizer/prep/preptlist.c` | `preprocess_targetlist` | 整理语句目标列和执行所需 junk 项 |
| `src/backend/optimizer/prep/prepagg.c` | `preprocess_aggrefs` | 识别聚合复用关系并标注聚合与状态编号 |

- `src/backend/optimizer/prep/prepjointree.c`：`preprocess_relation_rtes`、`preprocess_function_rtes`、`pull_up_sublinks`、`pull_up_subqueries`。
- `src/backend/optimizer/prep/preptlist.c`：`preprocess_targetlist`。
- `src/backend/optimizer/prep/prepagg.c`：`preprocess_aggrefs`、`preprocess_aggref`。
- `src/backend/optimizer/prep/prepqual.c`：`eval_const_expressions` 相关、布尔表达式化简。
- `src/backend/optimizer/plan/planner.c`：`preprocess_expression`、`subquery_planner` 中各预处理步骤的调用次序。

- `src/backend/optimizer/prep/prepjointree.c`：`preprocess_relation_rtes`、`preprocess_function_rtes`、`pull_up_sublinks`、`pull_up_subqueries`。
- `src/backend/optimizer/prep/preptlist.c`：`preprocess_targetlist`。
- `src/backend/optimizer/prep/prepagg.c`：`preprocess_aggrefs`、`preprocess_aggref`。
- `src/backend/optimizer/prep/prepqual.c`：`eval_const_expressions` 相关、布尔表达式化简。
- `src/backend/optimizer/plan/planner.c`：`preprocess_expression` 与 `subquery_planner` 中各预处理步骤的调用次序。

## 参考



- [PostgreSQL 文档：查询规划器](https://www.postgresql.org/docs/current/planner-optimizer.html) —— 查询树经优化后形成计划
- [PostgreSQL 源码：prepagg.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/prep/prepagg.c) —— 聚合状态预处理与共享条件

- [PostgreSQL 源码：prepjointree.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/prep/prepjointree.c)
- [PostgreSQL 源码：preptlist.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/prep/preptlist.c)
- [PostgreSQL 源码：prepagg.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/prep/prepagg.c)
- [PostgreSQL 文档：规划器的工作原理](https://www.postgresql.org/docs/current/planner-optimizer.html)

- [PostgreSQL 源码：prepjointree.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/prep/prepjointree.c)
- [PostgreSQL 源码：preptlist.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/prep/preptlist.c)
- [PostgreSQL 源码：prepagg.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/prep/prepagg.c)
- [PostgreSQL 文档：规划器的工作原理](https://www.postgresql.org/docs/current/planner-optimizer.html)

## 与主核 / AI 的关系


查询树标准化和聚合状态去重可作为主核查询规划的概念参照；实现并不相同。暂无直接 AI 对应。

预处理体现的是「在搜索之前先把问题整理好」：把隐含信息显式化（NOT NULL、继承子类、聚合可共享性），把不必要地嵌套的结构摊平（子查询上拉、函数内联），把执行侧的要求提前准备好（行标识、junk 列）。这与编译器的语法糖消除、常量传播属于同一类工作：**不改算法复杂度，但决定了后续优化能不能做得更狠**。

