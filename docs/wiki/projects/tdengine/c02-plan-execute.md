---
project: tdengine
feature: plan-execute
title: 逻辑计划、代价改写与算子执行
page_type: feature
schema_version: 1
refs:
  - path: source/libs/planner/src/planner.c
    symbols: [planCreateAllLogicPlans, planOptimizeAllLogicPlans, planCollectTaskDependency]
  - path: source/libs/planner/src/planLogicCreater.c
    symbols: [createQueryLogicNode, createRootLogicNode, makeScanLogicNode]
  - path: source/libs/planner/src/planPhysiCreater.c
    symbols: [makePhysiNode, createDataBlockDesc, createScanPhysiNodeFinalize]
  - path: source/libs/planner/src/planOptimizer.c
    symbols: [scanPathOptimize, pushDownCondOptCalcTimeRange]
  - path: source/libs/executor/src/executor.c
    symbols: [qCreateExecTask, qExecTask, qDestroyTask]
  - path: source/libs/executor/src/operator.c
    symbols: [createOperator, getNextBlockFromDownstream]
---
## 一句话职责

把语义分析产出的 `SQuery` 变成可执行的算子树：先生成若干候选逻辑计划，再用代价模型与规则改写选出一个，最后实例化成物理算子并流式拉取数据块。它不解析语法，也不管时间线文件的内部格式。

## 机制是什么

**先「生成全部逻辑计划」，再「优化选一个」。** `planCreateAllLogicPlans` 不是生成一个计划再改，而是生成多个候选（比如「先扫后聚合」与「先聚合后扫」两种顺序），然后 `planOptimizeAllLogicPlans` 用规则与代价筛选。**多候选而非单候选，是因为时序查询的计划空间虽小但差异巨大** —— 一个错误的顺序可能意味着扫十倍的数据。

**逻辑节点是「算子 + 子节点 + 表达式」的三元结构。** `createQueryLogicNode` 造查询节点（挂着选择列表与最终输出），`createRootLogicNode` 造根节点（包裹整个查询），`makeScanLogicNode` 造扫描节点（表、时间范围、条件）。**它们是逻辑层的，还不知道用什么物理算法**。

**物理计划生成是「逻辑节点 → 物理算法」的映射。** `makePhysiNode` 按逻辑节点的类型选择物理实现（扫描可以是全扫、时间范围扫、标签过滤扫），`createDataBlockDesc` 描述输出数据块的列布局，`createScanPhysiNodeFinalize` 在扫描节点生成后回填元信息（实际要读的列、块大小）。

**优化有两类：规则改写与代价选择。** `scanPathOptimize` 是规则改写 —— 把「扫描后过滤」改成「扫描时用时间范围裁剪」；`pushDownCondOptCalcTimeRange` 是它的具体实现：从 WHERE 条件里抽出时间约束，算出可以裁剪的时间区间。**这两个函数名字就说明了做法**：把条件下推到扫描层。

**执行是「拉模型」而非「推模型」。** `createOperator` 造算子，`getNextBlockFromDownstream` 从下游拉一个数据块 —— 上层算子调下层的拉取函数，而不是下层主动推给上层。**拉模型的好处是天然有背压**：上层处理不过来就不拉，下层自然停。

**任务依赖先收集再执行。** `planCollectTaskDependency` 在计划生成后遍历整棵树，收集「哪些任务依赖哪些任务」的 DAG。`qCreateExecTask` 按这个 DAG 创建执行任务，`qExecTask` 执行单个任务，`qDestroyTask` 清理。**任务化是为了支持并行**：无依赖的任务可以并发跑。

## 怎么实现的

完整链路：`SQuery` → `planCreateAllLogicPlans` 生成候选逻辑计划集合 → `planOptimizeAllLogicPlans` 对每个候选做规则改写并用代价估算打分 → 选最优 → `makePhysiNode` 逐节点生成物理算子 → `planCollectTaskDependency` 收集任务 DAG → `qCreateExecTask` 建任务 → `qExecTask` 执行 → `qDestroyTask` 清理。

**候选计划的来源是「算子顺序的不同排列」。** 对一个「扫描 + 聚合 + 排序」的查询，候选可能是「scan→agg→sort」「scan→sort→agg」「agg(scan)→sort」等。**候选数受限制**（不是全排列），因为时序查询的算子类型有限（scan / agg / project / sort / limit / interval）。

**代价模型简单但够用。** 主要依据是「预计扫描的数据量」——由时间范围、表数、是否有标签过滤共同决定。**它不是通用数据库那种基于统计信息的代价模型**（没有直方图、没有选择率估算），而是「时间范围 × 表数 × 块数」的简单相乘。**这个简化的前提是「时序查询的瓶颈永远是 IO」**，在这个前提下简单模型够用。

**规则改写里最有价值的是时间范围下推。** `pushDownCondOptCalcTimeRange` 从 WHERE 里抽出形如 `ts > X AND ts < Y` 的条件，算出 `[X, Y]` 区间，塞进扫描节点的属性。**这样扫描层就能跳过整个不相关的时间段，不必读出来再过滤**。这是时序查询性能的第一大来源。

**标签过滤下推是第二大来源。** 超级表的标签存在独立的索引结构里，若 WHERE 里有标签条件（如 `location = 'bj'`），可以先用标签索引查出匹配的子表 id 列表，再只扫这些子表。**这一步在 `scanPathOptimize` 里做**，它判断「条件里的列是标签还是普通列」，标签走索引、普通列留给执行期过滤。

**物理算子分两类：阻塞与非阻塞。** 排序是阻塞的（要收齐全部数据才能输出第一行），扫描与投影是非阻塞的（逐块流式）。**`getNextBlockFromDownstream` 的调用链在遇到阻塞算子时会卡住**，直到该算子收齐数据 —— 这意味着内存占用取决于阻塞算子缓存多少。

**任务 DAG 支持并发执行。** 一个查询可能涉及多个 vnode 的扫描（分布式场景），每个 vnode 的扫描是一个独立任务，它们的输出汇总到一个聚合任务。`planCollectTaskDependency` 收集的依赖关系让「多 vnode 并行扫、一个节点聚合」成为可能。

**执行期错误处理是「任务级」的。** `qExecTask` 返回错误时，整个查询失败并清理全部任务。**没有「部分成功」的语义** —— 因为时序查询的结果要么完整要么无意义（聚合值少算一个 vnode 就是错的）。

## 关键取舍

**源码事实：** `planCreateAllLogicPlans` 生成多个候选而非单个，`planOptimizeAllLogicPlans` 做规则与代价筛选；`scanPathOptimize` 与 `pushDownCondOptCalcTimeRange` 把时间条件与标签条件下推到扫描层；`createOperator` / `getNextBlockFromDownstream` 是拉模型；`planCollectTaskDependency` 收集任务 DAG，`qCreateExecTask` / `qExecTask` / `qDestroyTask` 是任务生命周期；`makePhysiNode` 按逻辑节点类型选物理算法。

**架构推论：**

- **多候选 + 简单代价模型，是「计划空间小但选择重要」的合理组合。** 通用数据库要用复杂代价模型是因为计划空间巨大（多种 JOIN 顺序）；时序查询的算子少、顺序差异有限，枚举几个候选 + 简单估算就够。**代价是「新算子加入时要手写候选生成规则」**，不如基于规则的系统那样自动扩展。
- **时间范围与标签下推是时序查询的两个命脉。** 前者跳过不相关时间段，后者跳过不相关子表。**缺少任何一项，查询都会退化成全表扫描** —— 这就是为什么这两个优化被单独成函数而不是混在通用优化器里。
- **拉模型天然支持背压，但阻塞算子是例外。** 排序要收齐数据才能输出，此时上游的拉取已经完成、下游还没开始消费，中间的数据全在内存里。**这是「ORDER BY 在大结果集上会 OOM」的根本原因**，缓解手段是限制结果集大小或外部排序。
- **任务 DAG 而非线程池，让「扇出 + 汇总」的并行有明确的结构。** 每个 vnode 扫描是一个任务，聚合是一个任务，依赖关系决定谁等谁。**代价是 DAG 的构建与调度本身有开销**，对单 vnode 的简单查询可能不划算 —— 这也是为什么小查询会走「单任务快路径」。
- **没有「部分成功」语义是正确的。** 聚合查询少算一个 vnode 的结果是错的，宁可整体失败也不返回部分结果。**这与「日志采集」类场景相反** —— 采集遗漏一条是可以接受的，聚合遗漏一个分片不行。
- **代价模型不含统计信息，这是刻意的简化。** 时序数据的分布相对均匀（按时间递增写），直方图价值不大。**但如果数据有明显倾斜（比如某段时间写入量暴增），简单模型会误判**。

**而有一处主核明显更强：** 主核 `engine/db/` 的查询执行（若存在）有**统一的行/列表示与算子接口**：每个算子实现 `next()` 返回一行或一块，算子之间通过固定接口组合，且 `EXPLAIN ANALYZE` 能给出每个算子的实际行数与耗时。TDengine 的算子层虽然也是拉模型，但**算子的中间表示是「数据块 + 列布局描述」（`createDataBlockDesc`）**，不同算子的块格式可能不同，且缺乏统一的运行期统计输出。**同一个「这个查询慢在哪」的问题，在主核里看 `EXPLAIN ANALYZE` 的算子级耗时，在 TDengine 里需要开日志或 perf 才能定位到具体算子。** 这是「为极致性能手写算子」的代价：每个算子可以为特定数据布局优化，但丧失了通用框架带来的可观测性。

## 源码落点

- `source/libs/planner/src/planner.c` —— 计划总入口。`planCreateAllLogicPlans`（生成候选）、`planOptimizeAllLogicPlans`（优化筛选）、`planCollectTaskDependency`（收集任务 DAG）。
- `source/libs/planner/src/planLogicCreater.c` —— 逻辑节点构造。`createQueryLogicNode`、`createRootLogicNode`、`makeScanLogicNode`。
- `source/libs/planner/src/planPhysiCreater.c` —— 物理节点生成。`makePhysiNode`（逻辑到物理的映射）、`createDataBlockDesc`（块布局）、`createScanPhysiNodeFinalize`（扫描节点回填）。
- `source/libs/planner/src/planOptimizer.c` —— 优化规则。`scanPathOptimize`（扫描路径改写）、`pushDownCondOptCalcTimeRange`（时间范围下推）。
- `source/libs/executor/src/executor.c` —— 任务执行。`qCreateExecTask`（按 DAG 建任务）、`qExecTask`（执行）、`qDestroyTask`（清理）。
- `source/libs/executor/src/operator.c` —— 算子框架。`createOperator`（造算子）、`getNextBlockFromDownstream`（拉一个块）。
- 相关算子实现：`source/libs/executor/src/` 下的 `scanoperator.c`、`aggregateoperator.c`、`sortoperator.c`、`projectoperator.c`、`cachescanoperator.c`（见 d02 篇）。

## 参考

- [TDengine 官方文档](https://docs.tdengine.com/)
- [TDengine 查询引擎与执行流程](https://docs.tdengine.com/tdinternal/arch/)
- [TDengine GitHub 仓库](https://github.com/taosdata/TDengine)
- [Volcano 迭代器模型](https://en.wikipedia.org/wiki/Iterator_model)

## 与主核 / AI 的关系

主核 `engine/db/` 与 TDengine 的查询执行代表两种「计划与算子」组织方式。对照两者，给 agent 五条工程启示：

1. **先问「计划是怎么选的：规则、代价，还是枚举候选」。** TDengine 是「枚举几个候选 + 简单代价」；通用数据库是「规则改写 + 统计代价」。**选择取决于计划空间大小**，空间小就别上复杂模型。
2. **下推是时序/列存查询的第一性能来源。** 时间范围下推跳过时间段，标签下推跳过子表。主核若做列存或时序模态，**这两类下推必须在计划阶段就做**，不能留给执行期过滤。
3. **拉模型有天然背压，但阻塞算子会破坏它。** 排序、聚合、DISTINCT 都需要收齐数据。**主核的算子设计若也用拉模型，必须为阻塞算子设定内存上限**，否则大结果集会 OOM。
4. **任务 DAG 让「扇出 + 汇总」的并行有结构。** 每个分片扫描是任务，聚合是任务，依赖决定等待关系。主核若支持并行查询（`Gather` / `PartialAggregate`），同样需要显式的任务依赖图。
5. **可观测性与手工优化是负相关的。** TDengine 的算子为特定数据布局手写，性能好但缺乏统一的 `EXPLAIN ANALYZE` 级观测。主核若追求通用可观测性，算子接口必须统一且携带统计输出 —— **两者不可兼得**，要在设计初期就选定。
