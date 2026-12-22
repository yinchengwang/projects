---
project: lancedb
feature: explain-and-analyze-diagnostics
title: explain_plan 与 analyze_plan：从物理计划文本到按节点量出的指标
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table.rs
    symbols: [BaseTable, explain_plan, analyze_plan, analyze_plan_is_remote]
  - path: rust/lancedb/src/table/query.rs
    symbols: [analyze_query_plan, create_plan, execute_generic_query, create_scanner_plan]
  - path: rust/lancedb/src/query.rs
    symbols: [ExecutableQuery, analyze_plan, analyze_plan_with_options, explain_plan, TakeQuery, analyze_plan_is_remote]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [explain_plan, analyze_plan, prepare_query_bodies, AnalyzePlanDistributedMetrics]
  - path: python/python/lancedb/query.py
    symbols: [LanceQueryBuilder, explain_plan, analyze_plan, AnalyzePlanDistributedMetrics]
  - path: python/python/lancedb/table.py
    symbols: [take_offsets]
---

# explain_plan 与 analyze_plan：从物理计划文本到按节点量出的指标

## 先讲个场景

一个向量查询本来只想返回五条结果，现在变得很慢。开发者先用 `explain_plan(true)` 看有没有真正走索引，又用 `analyze_plan()` 找哪一步耗时间。第一份输出很可能显示索引检索和精确计算混合在了一起；第二份则出现读取行数、输出字节、请求数以及多行计时。它们不是同一份报告的两个格式：前者只描述计划怎样组织执行，后者会运行并返回带指标的文本。更难的是远程表，分析报告的节点发生在服务端，本地只能描述取回恢复或转发请求。要读懂这两份诊断，必须把调用入口、底层节点、指标名称和结果保证分开判断。先取一份较短的过滤结果作为对照，再解释完整向量查询，容易看出究竟是读取器拿回了很多行，还是上层排序与截断得晚。不要事后强给这些记录安上因果，只有实际指标和可重复的改动才支持那个结论。

## 一句话职责

`explain_plan` 把查询对应的执行计划渲染成文本，`analyze_plan` 则按后端路径执行查询并返回带运行时指标的报告；它们用于检查值得怀疑的执行形状，不是索引必用、结果正确或性能一定改善的自动判定。

<figure class="wiki-viz" data-viz="lancedb-explain-tree-index-branches" data-kind="tree-ops" data-title="索引树与平扫树：在计划文本里找证据"></figure>

## 机制是什么

### 先看是谁在解释

`BaseTable` 上 `explain_plan` 有默认实现：先 `create_plan`，再用 `DisplayableExecutionPlan` 按 `indent(verbose)` 输出。它对查询只创建默认选项的计划，并不负责测量。`analyze_plan` 在 trait 上则是抽象方法，由表实现。`NativeTable` 把它交给 `analyze_query_plan`，那里调用 `lance_analyze_plan`；`RemoteTable` 把它发给 `/v1/table/{identifier}/analyze_plan/`。所以看到的是本地执行器、Lance 计划分析器还是远端服务返回，要先看表后端，不能套用同一种解释。

### 计划文本记录结构，也携带特定节点的参数

向量检索可能是专用检索子树、平扫加距离计算，或者组合了索引候选与精确回退的树。`create_plan` 的宿主变换只修改特定分支。`explain` 从真实的 `ExecutionPlan` 出发，能看见宿主插入的 `ProjectionExec`、取行恢复层、合并层，但内核节点名字由 Lance 和 DataFusion 决定。看到 `KNNVectorDistance` 并不能单独证明未用 ANN；看到读取器也不能一律确认其内部读了向量索引。

### 指标是一份实跑证据，不是由计划名反推

`analyze_plan` 的返回类型仍是字符串。对本地查询的一般实现，框架运行带测量包装的计划并输出各节点信息；远端则由分析端点收集对应信息。读取次数、输出行和计算时间只有在实际路径支持时才有意义。观测指标能够提示“少了多少分片和行”“用掉了多少 IO 或任务等待”，但这些数位于哪个节点，必须以该行缩进和键名一起读。

## 数据结构长什么样

这里的数据不是一张把节点和指标写死的结构表。程序暴露的输入是查询构建器和选项，输出则是可打印的层次文本。分析接口返回的是物理执行计划的渲染结果，节点数、空格缩进与键值配对才勾勒出一棵执行树。树中的一行先识别节点身份，再拿同一行后面的指标解释它；把不同行相同的键拼接起来没有意义。各节点只报告有的指标，并不因报告型接口就承诺包含所有分布式数据。例如普通计算的输出行数，与读取层实际扫描的行数处在不同的过程位置。一个节点可能因过滤损失很多行，它上游的读取器却已经处理了更宽的输入。典型分析行包含节点名、`elapsed`、`metrics=[…]`，读取类节点还可能有 `rows_scanned`、`fragments_scanned`、`ranges_scanned`、`bytes_read`、`iops`、`requests`、`task_wait_time`；普通计算节点往往只有 `output_rows`、`elapsed_compute`、`output_bytes`，另一些有 `output_batches`、`row_replacements` 等专属键。`test_analyze_plan` 只断言文本含 `metrics=`，验证的是报告形态，不能由此推导每个后端、每种节点都提供相同的键。

读取类节点通常多提供关于碎片、读取范围和请求的信息。碎片表示数据组织层次，行数是逻辑记录数量，字节数是其编码后读取规模，请求数是向存储发出的调用规模；这几者并不是一一对应。普通计算节点可能有字节输出，却并不访问外部存储。汇总节点还可能引用多个输入分区，某条元素大于等于另一节点时要看它是否在流入还是流出同一批记录。因此分析报告不是一张每行同列的普通关系表，不能看到相邻两行都写了 bytes 就把它们相加当成读取总量。

此外，同一层可能存在顺序无关的兄弟支线，文本缩进有助于追溯来源，却不像手工画树的边图那样给出所有子节点的坐标。有些延迟执行器即使计划中保留预览或内嵌描述，也要按实际实现理解它的指标，而不是把展示过的对象一律视为已经跑的节点。这也是为什么同一次分析的文字版适合定位，跨次优化则要保留查询构建、对象路径与选项。

<figure class="wiki-viz" data-viz="lancedb-explain-metrics-layout" data-kind="struct-layout" data-title="analyze 输出：把节点名字、计时和指标对齐读"></figure>

### 两种选项分别控制分析什么

`analyze_plan()` 通过 `analyze_plan_with_options` 使用默认 `QueryExecutionOptions`。在该结构里，`max_batch_length` 会影响本地批量流的长短，`analyze_plan_distributed_metrics` 默认 `Aggregate`，另有 `PerWorker` 和 `Full` 两种远端分布视图。它们控制不同方面：前者是你想让执行器如何组批，后者是汇报粒度；不存在一个字段同时保证更快的响应和完整的采样。

## 怎么实现的

### 本地解释：先形成计划再缩进

`Query`、`VectorQuery` 与 `TakeQuery` 入口都把原请求转到表中的解释方法；前两种通常交给 `create_plan`。`BaseTable` 默认方法设置默认执行选项，并用 `DisplayableExecutionPlan::new(plan.as_ref())`。`indent(verbose)` 控制树上属性是否展开；并非每个参数都会无条件打印。该方法可看到 create_plan 已做的替代，例如余弦距离子树的投影、子查询资格的前置包装。它没有调用执行流，因此不能带走运行中发生的 I/O 行数；反复解释也不等价于已有性能采样。

### 本地分析：活着的执行计划，而非静态图示

`NativeTable::analyze_plan` 调用 `query::analyze_query_plan`。该函数同样先 `create_plan`，再把计划交给 `lance_analyze_plan`，参数使用默认收集设置。此时数据由内核分析器实际读取，执行器报告有统计意图的信息。宿主这里的职责明确是委派和把结果返回，它没有自行计算每个节点的耗时的公式。`QueryExecutionOptions` 中的批长等选项通过 `create_plan` 到达审计目标；返回前的流包装没有在分析函数里被手工重写。在测试里 `max_batch_length: 10` 的调用，断言仍为带 `metrics=` 的分析结果。

### 取行查询的两条诊断线

`TakeQuery::explain_plan` 不走一般查询的简单解释。如果 `has_take`，调用 `explain_take_plan`；它先 `prepare_take_lookup` 再用内层请求解释。恢复节点与分页节点由 `wrap_take_explanation` 拼接出缩进；存在按行标识取回后的输出投影时，再多包 `ProjectionExec` 这一行。调用者可在同一文本中看到真实取回条件、内层读取、恢复和分页，而不是把它误认为简单的平扫。`TakeQuery::analyze_plan_with_options` 则先检查 `analyze_plan_is_remote`：远端返回的报告应保留远端视角，所以准备好去重的内层请求后直接送服务分析，不根据本地协议虚构恢复操作指标；本地则把带恢复层的计划真正跑完、收集，再格式化为分析文本。

### 远端解释：一次请求可能对应多份服务计划

`RemoteTable::explain_plan` 的普通查询走远端计划端点，请求体含 `verbose` 和 `query`。它通过 `prepare_query_bodies` 按读快照准备查询体；多个查询体分别调用服务，返回文本汇总。多份用 `Plan #` 分隔，所以不能把第一段当作所有多向量计划的完整报告。发送追踪和读取快照用于保留一致性和错误定位，不是把内核节点搬回客户端。这个接口是执行、解释还是分析，由路径区分；不要从返回中是否出现某些字来推断另两种路径实际发生的操作。

### 远端分析：保留服务的统计口径

`RemoteTable::analyze_plan` 发往对应分析端点。除 `Aggregate` 外，它会把 `distributed_metrics` 放在查询参数里；多个请求并行后汇总为字符串，多份用 `Query` 标头分开。先前已经准备的取行请求仅表达独立行 lookup，这使服务端指标与客户端恢复职责分开。分析服务自身怎么计时有赖于该实现支持哪些响应，不是 LanceDB 日志可见内容的同义词。统计层的分布模式改变查看方式，并未授权调用方从聚合耗时分之几来猜每分区绝不重叠的运行情况。

### 在分析之前弄清是否真的可诊断

`create_plan` 仍会校验向量、规划过滤、判断是否需要 RTE 等多个宿主步骤，错误会在输出之前返回。`configure_scanner` 为解释和运行写入选项；对子查询则可能只安装预览规划，真正资格扫描的执行由 `SubqueryPrefilterExec` 的流触发。解释文本中出现延迟资格节点的名字，不等于已读取所有资格行；实际分析才可能驱动它。对不支持、未实现或不具可访问能力的操作，API 可以返回错误，不存在保证所有查询形状都能自动给出完整指标。

## 一次操作里数据怎么变

### 从普通查询到诊断文本

首先构造 `Query` 或 `VectorQuery`，其请求包含列、limit、过滤和向量参数；空查询也可以被解释。转到表后，`create_plan` 根据路由生成对象，可能在这里重写尺度、采用精确分支或在高于扫描器的层面包装资格算子。`explain_plan` 把它按缩进转成字符串，不执行扫描。`analyze_plan` 则让执行器消费计划：读取、计算、归并并刷新测量状态；返回时已发生数据访问，但并不意味着写表版本更新。若用相同索引用户的普通 `execute` 取结果，得到的是记录流，分析接口得到报告文本，两个输出目的不同。

### 带取行时的状态和层数

例如请求空取行列表、只有一列的表、重复行标识与分页，可能先看到 `GlobalLimitExec`，其下 `TakeRestoreExec`，再向下经过 lookup plan 的读取与过滤节点。恢复器并不是提前把原始行泛化到所有列，而是根据查到的行和原始次数在地图次序中再做组合。解释文本能展示这个层次；分析时其中每个节点产生的计数应合起来理解。按行标识且显式排序与按偏移 `preserve_order` 的次序规则不同，分析中若要看到实际形状需用与所测请求一致的构建器，不能简化后直接代替测量。

### 实际读到了什么与最后留下什么

`analyze_plan` 可能传入比默认更小的 `max_batch_length`；报告列之间反映的是这次请求、快照及其节点。若上游输出五条，而底层读取器累积读了一万行，多量的行不会自动被报告逐行作为结果输出，它们是中间代价。若过滤器在评分后截短输出，上游的计时包含着过滤前读取，即使连结果都没有达到目标 k。在远程结果中，可能多份文本对应不同请求；不要直接做跨报告的总和并和本地单请求耗时比较。

## 关键取舍

### 静态计划和实测分开

把创建计划和打印分开，使工具能在没有执行样本时检查树是否出现预想的 ANN 结构，也允许分析真实执行只走一条入口。解释便宜不代表免费：它仍构建计划、读 schema 和元信息；它没执行不代表它不对索引/过滤给出错误，比如查询不合法会在规划阶段失败。源程序把这两件事分开，不是把条件检查分成一个专门的优化器阶段。

### 观测以局部证据为中心

节点局部指标保留了过滤、重排和读取的位置关系，比“总耗时大所以索引没用”更可追查。代价是读者需知道数据和执行模型。并行的节点耗时相互重叠，聚合指标又可能丢失每个工作者的区分；输出行不是读取字节数，也不表示所有读取行都作为结果流出。观测内容依赖版本、表路径和本地或远端能力。

### 不把接口名当作性能承诺

功能名中的 `analyze` 表示执行并分析，不是要求一定快，更不是让系统自动重规划出最佳索引。拿出来比较时，要对同一条件改变一个关键参数并复查召回，区分慢在候选规模、等待还是重复计算。

<figure class="wiki-viz" data-viz="lancedb-explain-slow-query-trace" data-kind="trace-path" data-title="沿计划树定位慢点：先数行，再看花费"></figure>

## 边界与常见误解

- **`explain` 没看到 ANN 不等于没有索引文件。** 要分远端计划、取行恢复、子查询、精确分支等不同外层；数据实际选用哪种索引，仅凭一个名字无法确定。用 `explain` 取得结构证据，再用 `analyze` 看哪段有真实工作量。
- **`analyze_plan` 不是纯文字推断。** 本地会触发执行，远端向服务请求运行时信息；取行分析甚至会运行到收集本地恢复结果。对昂贵查询先缩范围或使用只读思路，别把诊断和普通的免费解释混在一起。
- **输出小说明不了读得少。** 读取器的 `rows_scanned`、bytes 与上层 `output_rows` 是不同语义。若先看到大量扫描，之后再看到只剩几行，代价可能已经发生；如果某节点输出大但花费很小，也不应仅以该比例定为瓶颈，应把参与一行的字节数、过滤条件与并行任务调度纳入对照。
- **Python 的 `take` 与 Rust 的执行分页不是同一个包装面。** Python 文档明确 Rust 的取回先恢复再分页，但 Python take 构建器及 Query 转换不暴露分页，不能从例子推定两者参数完全同构。

## 源码落点

本地调度参考 `rust/lancedb/src/table/query.rs` 的 `analyze_query_plan`、`create_plan` 与 `execute_generic_query`，查询 trait 与取行包装参考 `rust/lancedb/src/query.rs` 的 `ExecutableQuery` 和 `TakeQuery`。远端协议及报告分段见 `rust/lancedb/src/remote/table.rs` 的 `explain_plan`、`analyze_plan`、`prepare_query_bodies`。Python 的 `explain_plan(verbose)`、`analyze_plan(distributed_metrics)` 入口定义在 `python/python/lancedb/query.py` 的 `LanceQueryBuilder`。真实框架节点渲染和每个指标的计算在相应版本的内核依赖里，本仓不伪造其绝对路径或实现。

## 参考

- [LanceDB 表读取与计划接口](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table.rs)：核对 `BaseTable::explain_plan` 默认实现与远端分析保留原则。
- [LanceDB 远端查询协议](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/remote/table.rs)：查看计划与分析端点的请求体、多份计划输出和分布式指标选项。
- [LanceDB Python 查询构建器](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/query.py)：对照文档里的典型分析输出与函数签名，注意场景只是文档示例，不是本页运行测量。

## 与主核 / AI 的关系

`engine/db` 的索引扫描、统计计数也有同样的取证需求，但具体函数和单位以主核代码为准。对 AI 服务，诊断文本应该是检索管线的外部观察依据，而不是让模型凭空缝补的日志故事。先用计划确认“它打算怎样做”，再看分析知道“它实际做了多少”，最后在有召回基线的测试上决定是否改过滤或索引。不要把本页的虚构数值、计划示意当成仓库性能基准；更不要仅凭节点词或一次延迟就承诺查询走索引。

