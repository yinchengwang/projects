---
project: postgres
feature: cost-cardinality
page_type: feature
schema_version: 2
refs:
  - path: src/backend/optimizer/path/costsize.c
    symbols: [cost_seqscan, set_baserel_size_estimates, calc_joinrel_size_estimate]
  - path: src/backend/optimizer/path/clausesel.c
    symbols: [clauselist_selectivity, clause_selectivity]
---

# 成本与基数估算

<figure class="wiki-viz" data-viz="postgres-e09-cost-cardinality" data-kind="flow-chart" data-title="成本与基数估算：选择率、行数与代价公式"></figure>

## 一句话职责


成本与基数模型把统计信息、谓词选择率、输出宽度和执行工作量换算为每条 Path 的行数与 startup/total 成本估计。

`costsize.c` 与 `clausesel.c` 为候选路径估值：`clauselist_selectivity`/`clause_selectivity` 用统计（直方图、高频值、NDV）与数据类型对应的选择率函数估条件通过率（多条件先看扩展统计与范围组合、否则独立相乘）；`set_baserel_size_estimates` 得基表行数、`calc_joinrel_size_estimate` 按搭接类型与外键规则得连接行数；`cost_seqscan`/`cost_index`/`cost_sort`/`cost_hashjoin`/`cost_mergejoin`/`cost_agg`/`cost_gather` 以单位代价（页/元的代价）乘操作量算出启动与总代价，写回 Path。

## 先讲个场景


优化器要「比较」候选计划，就必须有办法给每条候选打分。打分的依据是**代价估计**（成本）与**基数估计**（行数）。两者是绑在一起的：后面的节点（连接、排序、聚合）的成本由它的输入行数决定，而输入行数又等于前一步输出的行数估计。
代价的两个量：**启动代价**（startup_cost，开始返回第一行之前所做的全部工作）与**总代价**（total_cost，返回全部行的工作）。同一个操作这两者可能大不相同：例如排序要先读完输入才能输出第一行，它的启动代价很高；而顺序扫描的启动代价几乎为零。上层如果只取前几行（`LIMIT`），就可能偏好启动代价低的路径。
代价怎么算？用一种「单位成本 × 操作量」的模型：
- 读页：`seq_page_cost`（顺序读一页）或 `random_page_cost`（随机读一页）
- 每行：`cpu_tuple_cost`（处理一个元组）
- 每索引项：`cpu_index_tuple_cost`
- 每个运算符/函数：`cpu_operator_cost`
再乘上「这个操作要读多少页、处理多少行、算多少次条件」。由此顺序扫描的代价约等于 `页数 × seq_page_cost + 行数 × cpu_tuple_cost + 每行条件求值成本`。
行数怎么估？这就是**基数估算**：对单表，`reltuples × 条件的选择率`；对连接，`两侧行数 × 连接选择率`（再按连接类型调整）；对聚合/去重，用分组列的不同值数（NDV）。**选择率**（0~1）是「条件为真的行的比例」，由数据类型对应的选择率函数（利用统计直方图与高频值）算出；多个条件默认按「相互独立」相乘，扩展统计或可识别的范围组合能纠正一部分。
这一页讲这些估值：选择率的计算（`clauselist_selectivity`/`clause_selectivity`）、基表与连接的行数估计（`set_baserel_size_estimates`/`calc_joinrel_size_estimate`）、以及代价公式（`cost_seqscan`/`cost_index`/排序/哈希/并行/参数化的考虑）。它不研究「哪个计划更好」（那是路径生成与路径比较的事）。

## 数据结构长什么样


### 代价与行数：Path / RelOptInfo 上的估计值

每条 `Path` 上有 `startup_cost`、`total_cost`（double）与 `rows`（double），它们由代价函数填写。`RelOptInfo` 上也有 `rows`（这个关系估计输出多少行）与 `reltarget`（输出列及其宽度估计）。`IndexOptInfo` 里有 `pages`/`tuples`/`tree_height`（索引的估计页数、元组数、B 树高度 —— 估算索引扫描的代价用），`amcostestimate`（索引 AM 提供的代价估算回调，比如 B 树自己的估算更准）。`ParamPathInfo` 中有 `ppi_rows`（在给定这组参数值时该路径的估计行数 —— 参数化路径的行数从这来）。上述字段都只是「估算」，它们的可靠性取决于统计信息与代价参数。

### 统计信息从哪来

`pg_statistic` 表（与 `pg_statistic_ext`）由 ANALYZE 收集：对每列的 `null_frac`（空值比例）、`n_distinct`（不同值数，负值为相对总行数的比例）、`most_common_vals`/`most_common_freqs`（高频值及其频率）、`histogram_bounds`（直方图的桶边界）。此外 `pg_class.reltuples`/`relpages` 记录表整体的行数与页数估计。估算时从 syscache 里取这些（已经加载的）。若某列没有统计（从未 ANALYZE），就用默认的选择率（如等值条件默认 0.5%，范围条件默认某个常数）—— 它们只保证「不崩」，精度无从谈起。

### 选择率的类型与 `RestrictInfo` 缓存

`RestrictInfo` 有 `norm_selec` 与 `outer_selec` 两个缓存字段（单表条件下与在带参数的场景下的选择率），一旦算过就记住，免得在连接枚举里反复调选择率函数。`clause_selectivity` 的分派表决定了「哪种表达式用哪种方法」：操作符 → 按操作符类别（等值/不等/范围/匹配等）找 `pg_operator.oprrest`/`oprjoin` 指定的选择率函数；函数/表达式 → `pg_statistic` 里如果有这个表达式的统计（表达式统计）就用；逻辑组合 → 递归。

### `JoinCostWorkspace`

连接代价函数有 `initial_cost_*` 与 `final_cost_*` 两段：先在一个 `JoinCostWorkspace` 中算出一些中间量（输入的总页数、内侧会被重扫几次、内存需求等），然后 `final_cost_*` 写回 `Path` 的 `startup_cost`/`total_cost`/`rows`。这个「两段式」让代价函数能在决定路径类型之前先探一探（比如判断内侧是否要用 Materialize、哈希表是否会落地）。

### 代价函数的输入从哪里来

代价函数（`cost_seqscan` 等）的输入有几个固定来源：`root`（`PlannerInfo`）里带的代价参数（从 GUC 读来的 `seq_page_cost`、`random_page_cost`、`cpu_tuple_cost`、`cpu_operator_cost`、`cpu_index_tuple_cost`、`parallel_setup_cost`、`parallel_tuple_cost` 等，存在 `root->glob`/`root` 的缓存字段）；关系的 `RelOptInfo`（`pages`、`tuples`、`rows`、`reltarget->width`、`baserestrictinfo`、`pathlist`）；索引的 `IndexOptInfo`（`pages`、`tuples`、`tree_height`、`amcostestimate` 的回调）；以及由上层传入的 `loop_count`（重扫次数）与 `parallel_divisor`（并行除数）。除此以外还会用到 `root->total_table_pages`（所有表的总页数 —— 估算某些内存操作时用来判断「表能否装进缓存」），以及 `work_mem`、`hash_mem_multiplier` 等内存参数（判断哈希表是否会溢出到磁盘、排序是否会用外部归并）。

### 统计信息的两层结构

在 `pg_statistic` 的层面，一列的统计是一个 `Form_pg_statistic`：`staattnum`、`stainherit`、`stanullfrac`、`stawidth`、`stadistinct`，以及最多几组「stakind / staop / stacoll / stanumbers / stavalues」的槽 —— `STATISTIC_KIND_MCV`（高频值，配一个频率数组）、`HISTOGRAM`（直方图桶界）、`CORRELATION`（物理相关性：一个 0 到 1 的值，表示「这一列的排序与物理页顺序的相关程度」，直接影响「范围扫描需要读多少页」的估算）。`pg_statistic_ext` 的扩展统计是另一层：`stxkind`（`dependencies`/`ndistinct`/`mcv`）、`stxexprs`、`stxstats`。规划器读取这些统计的路径是 syscache（`STATEXTDATASTXOID` 等），在 `clausesel.c`/`selfuncs.c` 里用 `get_attstatsslot` 之类函数取出来。

## 机制是什么



`costsize.c` 为扫描、连接、排序、聚合、并行等候选估算 I/O、CPU、表达式和节点额外工作的成本，同时估计路径输出行数；`clausesel.c` 依据表达式类别、操作符选择率函数、单列/扩展统计和连接类型估算谓词通过率。典型基础关系行数为基表 tuples 乘 base restriction 选择率；连接基数以两侧行数乘 join 条件选择率，并按外连接、半连接或反连接语义调整。

本页只负责估值，不负责生成路径候选（e05/e06）、非支配候选筛选（e08）或最终计划树构造（e12）。`selfuncs` 中的类型/操作符选择率估计器是选择率接口的 ADT 域协作点；这里说明 planner 如何调用它们，不重写其数据类型专用分布模型。估值是优化器用于相对比较的预测，不是执行器工作量保证。

代价与基数估算的共同框架是「把操作分解为单位成本 × 操作量」：读一页多少、处理一行多少、求值一个算子多少，然后统计这个计划要读多少页、处理多少行、求值多少算子。行数（基数）则来自统计信息与选择率模型的组合。这个框架的价值在于**可比性**：即使绝对值不准，只要各计划的相对代价关系大致正确，优化器就能选出较好的计划。

代价与基数估算的共同框架是「把操作分解为单位成本 × 操作量」：读一页多少、处理一行多少、求值一个算子多少，然后统计这个计划要读多少页、处理多少行、求值多少算子。行数（基数）则来自统计信息与选择率模型的组合。这个框架的价值在于**可比性**：即使绝对值不准，只要各计划的相对代价关系大致正确，优化器就能选出较好的计划。

此外，估值在优化器里是「贯穿式」的：不是先在某个阶段把值算好、然后只读不算 —— 路径生成、连接搜索、路径比较都会调用代价函数（因为候选的组合不断变化）。但同一个表达式的选择率会被缓存（`RestrictInfo` 的 `norm_selec`），关系级的行数也只在建模型后算一次，所以重复计算有但不失控。

## 怎么实现的



1. 基表目录信息先提供 pages、tuples、宽度、统计信息和限制条件。`set_baserel_size_estimates` 调 `clauselist_selectivity` 估算所有 base restrictions 的合并通过率，写入 `RelOptInfo.rows`，计算限制表达式成本，并估算输出 tuple width。
2. `clauselist_selectivity` 对单条条件直接调用 `clause_selectivity`；多条件时先识别单关系扩展统计可处理的子集，剩余条件再估值。对可识别的同变量范围条件组合上下界，避免把 `< hi` 与 `> lo` 错误地当成独立概率简单相乘；其余未解释条件使用选择率乘积这一近似。
3. `clause_selectivity` 按常量、Var、Param、NOT/AND/OR、操作符、函数、数组与行比较等节点分派：操作符经 restriction 或 join estimator 接口到类型相关选择率函数；`RestrictInfo` 可缓存普通/外连接选择率，伪常量与已证明冗余条件分别按其语义处理。
4. `cost_seqscan` 用 relation pages 乘 tablespace sequential page cost 得磁盘成本，用扫描 tuples 乘 tuple 与 qual per-tuple cost 得 CPU 成本，并按输出 rows 计目标列表投影。并行时通过 parallel divisor 分摊 CPU、将 path rows 调为每 worker 处理估计；I/O 成本暂不按 worker 分摊。
5. `calc_joinrel_size_estimate` 先从可匹配外键约束的等值条件提取 FK 选择率，避免多列外键被独立性假设低估/高估；再区分 outer join 自身 joinquals 与 pushed-down quals，按 INNER/LEFT/FULL/SEMI/ANTI 语义计算并调用 `clamp_row_est` 限制不合理结果。
6. 排序成本根据估计输入字节与 `sort_mem` 选择内存 quicksort、bounded top-K heap 或外部排序成本；节点把估值写回 Path，之后由路径比较机制使用。参数化路径使用其 ParamPathInfo 的 `ppi_rows`，不能把无参数化基表行数直接当成参数过滤后的输出量。

实现上有一些反复出现的细节：其一，所有行数结果都经过 `clamp_row_est` 限制（至少 1、至多 1e10），避免极端值把后续估算弄坏；其二，`RestrictInfo` 缓存选择率（`norm_selec`/`outer_selec`），因为同一个条件会在连接枚举中被反复询问；其三，代价函数常是两段式（`initial_cost_*` 与 `final_cost_*`，中间工作区 `JoinCostWorkspace`），先判断「需不需要 Materialize/排序/哈希表落地」等再定成本；其四，参数量如 `loop_count`（嵌套循环的循环数）、`parallel_divisor`（worker 数）会改变代价 —— 「同一个索引路径的不同用法有不同的成本」。

实现上有一些反复出现的细节：其一，所有行数结果都经过 `clamp_row_est` 限制（至少 1、至多 1e10），避免极端值把后续估算弄坏；其二，`RestrictInfo` 缓存选择率（`norm_selec`/`outer_selec`），因为同一个条件会在连接枚举中被反复询问；其三，代价函数常是两段式（`initial_cost_*` 与 `final_cost_*`，中间工作区 `JoinCostWorkspace`），先判断「需不需要 Materialize/排序/哈希表落地」等再定成本；其四，参数量如 `loop_count`（嵌套循环的循环数）、`parallel_divisor`（worker 数）会改变代价 —— 「同一个索引路径的不同用法有不同的成本」。

还有一点是「估算的分层递归」：基表的 `rows` 从 `tuples × selectivity` 来，连接的行数按两边 `rows` 算出来，上一层的节点（聚合、排序、LIMIT）再以它作输入 —— 每层的误差都会传播与放大。这就是为什么估算不准的后果难以预测：一个行数偏差会改变选择（例如该用索引却不用），进而改变实际执行的代价。

## 一次操作里数据怎么变


### 一个等值条件的选择率怎么估

设想 `WHERE t.a = 42`，`t.a` 是整数列，有统计：`most_common_vals` 里没有 42，直方图的桶覆盖 [1,1000]，`n_distinct` 为 500。`clause_selectivity` 遇到 `OpExpr`（`=`，左 `Var`，右 `Const`）：查操作符的 `oprrest` → 得到 `eqsel`（等值选择率函数）：它先看 42 是不是在 MCV 里（不在），再按 `1 / ndistinct` 的近似（默认按 `n_distinct` 估计）给出约 0.002；若 42 在 MCV 里就用它的频率（可能高得多）。再比如 `WHERE t.a > 500`：`scalarltsel` 用直方图算出落在 (500, 最大值] 的比例，约 0.5。`WHERE t.a IS NULL` → 用 `null_frac`。

### 多个条件：`clauselist_selectivity` 的步骤

1. **可用的扩展统计**：`clauselist_selectivity_ext` 先扫一遍 clauses，若某列的统计对象（`pg_statistic_ext`，如 `dependencies`、`ndistinct`、`mcv`）能覆盖其中若干条，就用它计算那部分的联合选择率（`statext_*` 的估算函数）。这在「几列相关」时能大幅纠正「独立相乘」的误差。
2. **范围组合**：若剩下的条件里有同一列的上界（`a < 10`）与下界（`a > 5`），`addRangeClause` 会把它们合成一个范围条件来计算（由 `ineq_histogram_selectivity` 之类按统计估计落在区间的比例），而不是把两个概率相乘。
3. **其余按独立相乘**：`s1 = list->selectivity` 逐步乘上每条条件的 `clause_selectivity`（并对每个 `RestrictInfo` 缓存）。若某条被证明为真（`is_pseudo_constant_clause`/`RestrictInfo` 里的冗余标志），它的选择率是 1，不乘。
4. `clamp_row_est` 在行数上做最后限制。

### 基表的行数

`set_baserel_size_estimates(root, rel)`：先取 `rel->tuples`（`get_relation_info` 从 relcache 读来的 `reltuples`，可能被 `estimate_rel_size` 按磁盘大小修正）；`rel->rows = clamp_row_est(rel->tuples * selectivity)`，其中 selectivity = `clauselist_selectivity(root, rel->baserestrictinfo, 0, JOIN_INNER, NULL)`。它同时估算「限制条件求值的 CPU 成本」（`cost_qual_eval`，把每个条件的求值代价乘以行数）与输出列的宽度（`rel->reltarget->width`，用各列的 `pg_statistic.stawidth` 或类型默认宽度）。`rel->rows` 是后面所有「以这个关系为输入」的代价估计的起点。

### 连接的行数

`calc_joinrel_size_estimate` 算一个 joinrel 有多少行。它把条件分成两组：`joinquals`（由这个连接自己施加的，即连接条件）与 `pushed-down`（从上层下推来的）。然后：
- INNER：`rows = outer_rows × inner_rows × sel(joinquals)`（内连接时下推条件也在 joinquals 里统算）。
- LEFT：先算匹配的行数（上面的公式），再保证不小于 `outer_rows`：`rows = max(matched, outer_rows)`。
- RIGHT：类似地至少 `inner_rows`。
- FULL：`rows = matched + (outer_rows - un matched) + (inner_rows - unmatched)`，不低于两侧之和的某种下界 —— 源码用 `n1 × n2 × jselec` 与 `max(n1, n2)` 等组合计算。
- SEMI：`rows = outer_rows × semijoin selectivity`（每外层行至多输出一次）；若 `sjinfo->semi_can_btree` 之类还可进一步调整。
- ANTI：`rows = outer_rows × (1 - semijoin selectivity)`（近似）。

对「外键约束」匹配的等值条件，用特殊规则（`fk_relid`/`estimate_multijoin`）：因为外键列与主键的等值关系不是独立事件 —— 外键值的分布直接决定匹配行数，所以这些连接的基数由 `1 / ndistinct(parent_key)` 之类估（源码的 `get_foreign_key_join_selectivity` 用外键的统计给出）。

### 扫描的代价函数

`cost_seqscan`：`path->startup_cost = 0`；`path->total_cost = pages × seq_page_cost + rows × cpu_tuple_cost + qual_cost + target_cost`。其中 `pages` 是表页数（`baserel->pages`），`rows` 是 `baserel->tuples`（注意：扫描要把所有行都读出来做条件判断，所以过滤条件是「每行求值」而输出行数用 `baserel->rows`），`cpu_tuple_cost` 按所有扫描的行数；「投影成本」按输出的行数算。并行版本：设 `parallel_divisor`（与 worker 数相关，启动成本修正）、`path->rows = baserel->rows / parallel_divisor`，CPU 成本按同样除数摊薄，I/O 不变。

`cost_index`：由索引的 `pages`（`IndexOptInfo->pages`）、`tuples`、`tree_height` 与堆表的 `relpages` 来估：读多少索引页（B 树扫描路径与层数相关）、访问多少堆页（用最小选择率 × 表行数 × 每页行数的公式，经 `index_pages_fetched` 处理缓存重叠），再算 CPU。含参数化（`loop_count`）与仅索引扫描（无堆访问）的分支。位图路径（`cost_bitmap_heap_scan` 与 `cost_bitmap_tree_node`）则先由各 `BitmapIndexScan` 的代价加起，再算位图堆扫描的成本（按访问的页数与 lossy 的比例）。

### 其他操作的代价

`cost_tuplesort`：内存中排序的 CPU 成本（比较次数 × `cpu_operator_cost`，受 `work_mem` 限制），若数据量超过 `work_mem` → 外部排序的 I/O（临时文件读写，按 `logtape` 的趟数模型）。`cost_hashjoin`：建哈希表（内侧行数 × 每行哈希 + 内存判断）+ 外侧探测；`cost_mergejoin`：两侧排序成本（若已有排序可省）+ 归并。`cost_agg`：聚合的转移成本（输出行数 × 转移函数成本）与（若需排序）排序成本。`cost_gather`：并行汇合（worker 启动 + 每行传输成本）。所有代价函数在写回 `path` 前都会 `clamp_row_est` 保证行数不小于 1。

## 边界与常见误解


- 以为代价是「预估的执行时间」：它只是相对比较的抽象单位（以 GUC 参数为单位的操作量），不等于毫秒。
- 以为估算的 rows 是精确的：它只是基于统计与独立性假设的估计；相关列、数据倾斜、没 ANALYZE 的表都可能估错。
- 以为多条件的选择率总是相乘：不 —— 有扩展统计或可识别的上/下界范围时会用更准的估计；默认情形才独立相乘。
- 以为连接的行数总是 `outer_rows × inner_rows × sel`：不，还要按连接类型调整（LEFT/RIGHT 有下界、SEMI/ANTI 有特殊的乘数），且外键匹配的等值条件有专门的估算规则。
- 以为 `cost_seqscan` 的「行数」是输出行数：它既用输入行数（扫描所有行才对每行求值）也用输出行数（投影）；这两个数不同。
- 以为并行会按 worker 数把 I/O 成本也摊薄：不 —— CPU 成本摊薄，I/O 一般假设已被预取、不摊薄（源码明确如此）。
- 以为参数化路径的行数用基表行数：不 —— 用 `ParamPathInfo.ppi_rows`（参数给定后过滤后的行数）。
- 以为每个表的统计都在 `pg_statistic` 里：没有 ANALYZE 的表没有（或者很少）统计条目，此时估算只能靠默认选择率。
- 以为估算只用于「选最便宜」：启动代价、行数也是路径比较的维度（LIMIT 场景需要低启动代价）。
- 以为代价参数（`seq_page_cost` 等）只影响性能、不影响正确性：确实不影响正确性，但影响选出的计划；调错参数会让优化器系统性地选错计划。

## 关键取舍


- **源码事实：**多谓词通常把剩余选择率相乘，只有可用扩展统计或可识别的范围对时才修正依赖性。假设独立计算开销低，却会在相关列谓词上偏离真实基数；完整联合分布建模需要统计数据支持和额外分析成本。
- **源码事实：**连接规模对外键匹配条件单独估算，原因是多列外键上的独立选择率假设表现差；其他条件仍依通用估计器。架构推论：这是局部使用约束语义纠正估值，不是对任意连接相关性的通用模型。
- **源码事实：**`cost_seqscan` 并行分摊 CPU 但假设磁盘 I/O 不可摊薄，因为系统已通常预取；若按 worker 平均摊薄 I/O，可能过度乐观，若实际并行 I/O 确有收益则该模型也可能保守。
- **源码事实：**排序成本用 `sort_mem` 与行宽估算内存/外部排序，并对有用 LIMIT 采用保留前 K 行的 bounded heap 模型；把所有排序按全量外排计费会惩罚 top-N，始终按内存排序则漏计临时文件 I/O。

- **独立假设 + 少量修正**：估计简单快速，但相关列上偏差大；扩展统计能治一部分。
- **统计来自 ANALYZE 的快照**：不用实时数据（否则规划太慢）；代价是可能过期（数据变了统计没变）。
- **单位代价用 GUC**：可调（SSD 上可降低 `random_page_cost`）；代价是「默认值」可能不适配硬件。
- **并行只摊 CPU 不摊 I/O**：对「磁盘已预取」的假设；代价是可能对并行扫描的读取成本过于保守/乐观。
- **外键等的特殊估算规则**：修正独立假设在强约束上最糟的情形；代价是要维护额外规则。
- **代价模型是解析公式**：能在规划时快速对所有候选比较；代价是无法表达缓存、并发、相关性的细节。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/optimizer/path/costsize.c` | `cost_seqscan` | 将 relation 页/元组、qual 与 target 成本写入顺序扫描 Path |
| `src/backend/optimizer/path/costsize.c` | `set_baserel_size_estimates` | 由表元组基数乘限制选择率，设置行数、限制成本及宽度 |
| `src/backend/optimizer/path/costsize.c` | `calc_joinrel_size_estimate` | 将 join/FK/pushed-down 选择率按连接类型换算为输出行数 |
| `src/backend/optimizer/path/clausesel.c` | `clauselist_selectivity` | 聚合谓词选择率并尝试统计依赖、范围约束组合 |
| `src/backend/optimizer/path/clausesel.c` | `clause_selectivity` | 为单表达式按节点和上下文分派选择率估计器 |

- `src/backend/optimizer/path/costsize.c`：`cost_seqscan`、`cost_index`、`cost_bitmap_heap_scan`、`cost_sort`/`cost_tuplesort`、`cost_hashjoin`、`cost_mergejoin`、`cost_nestloop`、`cost_agg`、`cost_gather`、`set_baserel_size_estimates`、`calc_joinrel_size_estimate`、`clamp_row_est`。
- `src/backend/optimizer/path/clausesel.c`：`clauselist_selectivity`、`clause_selectivity`、`addRangeClause`。
- `src/backend/utils/adt/selfuncs.c`：`eqsel`、`scalarltsel`、`mcv_selectivity`、`estimate_multijoin_sel` 等类型相关选择率函数。
- `src/backend/optimizer/util/plancat.c`：`estimate_rel_size`、`get_relation_info`（统计读取）。
- `src/backend/utils/adt/ts` ... 略。
- `src/include/optimizer/cost.h`：`Cost` 类型与各代价参数（`cpu_tuple_cost` 等）的宏/默认值。

- `src/backend/optimizer/path/costsize.c`：`cost_seqscan`、`cost_index`、`cost_bitmap_heap_scan`、`cost_sort`、`cost_tuplesort`、`cost_hashjoin`、`cost_mergejoin`、`cost_nestloop`、`cost_agg`、`cost_gather`、`set_baserel_size_estimates`、`calc_joinrel_size_estimate`、`clamp_row_est`。
- `src/backend/optimizer/path/clausesel.c`：`clauselist_selectivity`、`clause_selectivity`、`addRangeClause`。
- `src/backend/utils/adt/selfuncs.c`：`eqsel`、`scalarltsel`、`mcv_selectivity` 等类型相关选择率函数。
- `src/backend/optimizer/util/plancat.c`：`estimate_rel_size`、`get_relation_info`（统计读取）。
- `src/include/optimizer/cost.h`：`Cost` 类型、各代价参数的默认值。

## 与主核 / AI 的关系


暂无直接对应。估算模型的通用作用是为候选提供可比较的代价指标；主核若有规划成本模型，具体单位、参数与统计口径需单独从源码确认。

代价模型是「用一个便宜的解析式替代真实执行」的典型：要比较成千上万个候选计划，不可能真的跑一遍；于是用统计 + 固定公式对每个候选打分。它体现了所有「基于估算的决策」的共同问题：模型误差、统计过期、参数失配 —— 而系统的整体表现，往往取决于这些估算是否足够「相对正确」。在设计任何检索/计划系统时，先弄清「用什么量衡量候选、这个量靠什么统计估计」，比选一个花哨的算法更关键。

## 参考


- [PostgreSQL 文档：规划器使用的统计信息](https://www.postgresql.org/docs/current/planner-stats.html) —— 支撑统计信息、扩展统计与基数估算背景。
- [PostgreSQL 官方源码：costsize.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/costsize.c) —— 支撑扫描、连接、排序成本与关系行数计算。
- [PostgreSQL 官方源码：clausesel.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/clausesel.c) —— 支撑谓词选择率合并、范围配对和扩展统计调用。

- [PostgreSQL 源码：costsize.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/costsize.c)
- [PostgreSQL 源码：clausesel.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/clausesel.c)
- [PostgreSQL 文档：规划器代价参数](https://www.postgresql.org/docs/current/runtime-config-query.html)
- [PostgreSQL 文档：使用 EXPLAIN](https://www.postgresql.org/docs/current/using-explain.html)
- [PostgreSQL 文档：统计信息的使用](https://www.postgresql.org/docs/current/planner-statistics.html)

