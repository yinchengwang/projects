# -*- coding: utf-8 -*-
"""Materialize 的特性清单与图规划（wiki v2，阶段 A）。

**与同域前序项目的对照**：pg_ivm 只讲 Postgres 里的增量物化视图触发器刷新，
pulsar 讲消息 ledger 与游标，risingwave/flink 讲的是另一种流批一体执行器。
Materialize 的核心是一条「SQL → timely/differential dataflow → persist」的链：
前端把 CREATE MATERIALIZED VIEW 变成 dataflow 描述；compute 侧把 LIR 渲染成
oks/errs 双树，用 differential 的 (data, time, diff) 集合表达增量撤回；时间由
Antichain 前沿与 reclock 绑定统一；结果经 persist 的 shard 状态机持久化，再由
spine/compaction 与 GC 回收。集群侧由 ClusterController 调度 replica，clusterd
承载 compute/storage 两类实例。collection、timestamp、compaction、barrier、
watermark 都是 Materialize 源码里真实存在的实体，不是串词。

**源码锚点（实测自 D:\\opensource-repos\\stream\\materialize，
repo_index.path_for('materialize')，repo_scale.py --show 为 1,140,444 行 /
2,856 文件，T4-巨；门禁条目按 T3 放宽取 70–110。下面每条行数统一按
non-blank（非空行）口径统计，与 `repo_scale.py` 的 count_lines 不同口径时以
本处为准，避免拿 total 行数与 non-blank 行数混比）**：

SQL 前端（adapter/src/coord/sequencer）：
  inner.rs                      3,257 行 —— sequence_* 命令分派
  inner/create_materialized_view.rs  983 行 —— explain/create 校验、select_timestamps、REFRESH
  peek_sequencing.rs            2,230 行（non-blank）—— peek 的排序与返回
  catalog/transact.rs           4,751 行 —— DDL 事务与目录落地

compute（compute/src）：
  render.rs                     2,120 行 —— build_compute_dataflow / render_plan_expr / oks-errs 双树
  compute_state.rs              1,970 行 —— CreateDataflow/Schedule/AllowCompaction/Peek 命令
  render/reduce.rs              2,790 行 —— ReducePlan / HierarchicalPlan / get_monoid
  sink/materialized_view_v2.rs  1,487 行 —— 自纠正 persist_sink 与 batch 描述
  sink/correction.rs              722 行 —— Correction / consolidate_before / advance_since

storage（storage/src）：
  storage_state.rs              1,476 行 —— RunIngestion / RunSink / SuspendAndRestart
  render/persist_sink.rs        3,146 行 —— mint_batch_descriptions / write_batches / append_batches
  source/kafka.rs               2,049 行 —— KafkaSourceReader / resume upper
  source/postgres/replication.rs 1,573 行 —— 复制槽与快照

persist（persist-client/src/internal）：
  machine.rs                    3,019 行 —— Machine / compare_and_append / 幂等与不确定错误
  state.rs                      4,360 行 —— HollowBatch / Since / CompareAndAppendBreak
  trace.rs                      2,565 行 —— Trace / push_batch / exert / apply_merge_res
  state_diff.rs                 1,658 行 —— StateDiff / ProtoStateFieldDiffs
  state_versions.rs                —   —— SeqNo 状态版本与 rollup
  compact.rs / gc.rs                 —— Compactor / GarbageCollector
  persist/src/location.rs            —— Consensus::compare_and_set / Blob / SeqNo

时间与集群（timely-util / cluster-controller / clusterd）：
  timely-util/src/reclock.rs    1,823 行 —— reclock / remap_trace / reclocked_source_frontier
  timely-util/src/columnar/batcher.rs 1,259 行 —— Chunker / ColumnChunker / ColumnMerger
  cluster-controller/src/strategy.rs 845 行 —— Baseline/Graceful/OnRefresh 三种策略
  clusterd/src/lib.rs                —— ComputeRuntimeRole / process_ordinal_from_hostname

**深页判据**（设计文档 §3.2）：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
只有跨多文件、多次状态跃迁、失败模式多的机制链才进 DEEP：一条 SQL 建 MV 要跨
create_materialized_view→controller→compute_state→render→persist_sink→Machine；
一次 append 要跨 Indeterminate 重试、幂等判定、upper 冲突与 spine 合并。单个字段
声明或单个 handler 留作标准页。DEEP 以 GROUPS 的下标挑选，保证标题逐字一致。
现役白名单为 60 条深页 / 42 条标准页（共 102 页、226 张图），由 `totals()` 自动
算出，改 `_DEEP_PICKS` 后无需手改数字。
"""

# 按 (组下标, 特性下标) 选深页：跨多文件、多次状态跃迁、失败模式多的机制链。
# 2026-12-11 复核：退掉 5 条只挂 2 张图、且核心机制只落在单个文件里的条目
# （get_monoid → 只在 compute/src/render/reduce.rs；maybe_mint_batch_description →
# 只在 compute/src/sink/materialized_view.rs；determine_dataflow_expiration →
# 只在 compute/src/compute_state.rs；FueledMergeReq → 只在 persist-client/src/internal/trace.rs；
# clusterd 进程角色 → 启动分支只在 clusterd/src/lib.rs），保留的每条都真的跨多文件
# 或含多次状态跃迁。
_DEEP_PICKS = {
    0: (0, 1, 2, 8, 11),
    1: (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 13),
    2: (0, 1, 4, 5, 6, 7, 9),
    3: (0, 2, 3, 5, 7, 11),
    4: (0, 1, 2, 3, 4, 5, 6, 8, 9, 12, 13),
    5: (0, 2, 4, 5, 6, 8),
    6: (0, 1, 2, 3, 4, 5, 6),
    7: (2, 3, 4, 5, 8, 9),
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A SQL 前端与物化视图生命周期", [
        ("sequence_create_materialized_view 的视图校验与下发",
         "用户提交 CREATE MATERIALIZED VIEW（materialized view / 增量视图），前端先校验依赖与 REFRESH 选项，再把 dataflow 描述交给控制器",
         [("flow-chart", "从建表语句到 dataflow 描述的门禁",
           "让读者看到 create_materialized_view_validate 先于下发，从而理解非法依赖不会留下半建对象"),
          ("sequence-diagram", "前端到 controller 的建图往返",
           "让读者看到校验通过后才下发 dataflow，从而理解失败时用户拿到的是错误而不是空视图")]),

        ("select_timestamps 的双 as_of 选择",
         "同一次建视图要分别选 dataflow_as_of 与 storage_as_of，让 warmup 与用户可见性解耦",
         [("state-diff", "dataflow_as_of 与 storage_as_of 的差别",
           "让读者看到两者取不同时间点，从而理解 warmup 能提前跑而查询仍被挡在首次刷新之后"),
          ("step-machine", "least_valid_read 到时间戳的推进",
           "让读者看到 least_valid_read 先收敛再选点，从而理解读锁覆盖不到的依赖不会被选中"),
          ("flow-chart", "无 REFRESH 与有 REFRESH 的分叉",
           "让读者看到普通视图直接取 least_valid_read，从而理解 REFRESH 视图为何需要额外取整")]),

        ("REFRESH 调度与 until 边界",
         "REFRESH 视图按 RefreshSchedule 的 ats 推进，until 被最后一次刷新钉住",
         [("timeline-gantt", "刷新时点与 until 的时间轴",
           "让读者看到直到最后一个 at 才允许更新，从而理解 REFRESH 视图不会静默产生新数据"),
          ("flow-chart", "round_up_timestamp 失败时的拒绝",
           "让读者看到选不到首次刷新就报错，从而理解永不刷新的定义不会被悄悄接受"),
          ("state-diff", "刷新前后视图内容的差异",
           "让读者看到只在刷新点发生跳变，从而理解中间时刻查询看到的仍是上一版结果")]),

        ("CREATE INDEX 的 dataflow 描述生成",
         "建索引会生成一个导出索引集合的 dataflow，计算侧据此安排渲染",
         [("arch-layers", "前端、控制器与 compute 的分层",
           "让读者看到索引描述跨三层传递，从而理解前端不直接持有计算状态"),
          ("struct-layout", "索引描述里的 export 与 as_of 字段",
           "让读者看到描述携带导出 id 与起始前沿，从而理解 worker 知道从哪个时刻开始填充")]),

        ("explain_materialized_view 的视图解释路径",
         "用户用 EXPLAIN 看视图计划时走单独的 explain 分支，不真正创建 dataflow",
         [("flow-chart", "explain 与普通创建的分叉",
           "让读者看到 explain 分支提前返回，从而理解解释语句不会占用对象 id"),
          ("trace-path", "计划文本从 LIR 到用户的路径",
           "让读者看到解释走的是 humanize 后的字符串，从而理解它与实际渲染算子一一对应")]),

        ("DROP VIEW 的级联失效",
         "删除视图要同时撤销依赖它的对象与对应的 dataflow，避免残留计算",
         [("graph-relate", "视图、索引与依赖对象的关系",
           "让读者看到级联关系的边，从而理解为什么删父对象要连带处理子对象"),
          ("step-machine", "标记删除到物理卸载的推进",
           "让读者看到先改目录再发命令，从而理解恢复时不会读到半删对象")]),

        ("catalog apply 的目录落地",
         "DDL 的目录变更经 apply 阶段落地，成为后续命令可见的状态",
         [("state-diff", "apply 前后目录条目的差异",
           "让读者看到条目在 apply 里替换，从而理解未提交的 DDL 不会影响新建会话"),
          ("struct-layout", "目录条目里的 id 与依赖字段",
           "让读者看到条目保留依赖集合，从而理解删除时的级联判定依据从何而来")]),

        ("物化视图读路径的索引命中",
         "SELECT 查询视图时走已建好的索引集合，而不是重新扫源",
         [("trace-path", "查询请求到索引读取的轨迹",
           "让读者看到读路径跳过源集合，从而理解视图查询不需要重复计算历史"),
          ("layer-graph", "同一集合的源层与索引层",
           "让读者看到两层各自的集合副本，从而理解读哪个副本决定了延迟与成本")]),

        ("peek 的排序与结果返回",
         "一次性查询由 peek 排序后返回，超时或超限会被取消",
         [("collection-state", "queued_peeks 与 pending_peeks 的快照",
           "让读者看到两类队列分别装等待与已驱动的请求，从而理解取消要查两个地方"),
          ("sequence-diagram", "peek 从入队到响应的往返",
           "让读者看到响应在结果就绪后才发，从而理解取消前后不会重复回包"),
          ("flow-chart", "row iteration 超限的失败分支",
           "让读者看到 PeekRowIterationTracker 先计数再拒绝，从而理解失控查询不会拖垮 worker")]),

        ("事务边界与 read hold",
         "建视图前要拿到依赖 READABLE 的读锁，防止选中的时间戳失效",
         [("step-machine", "获取 read hold 到选时间戳的推进",
           "让读者看到读锁早于时间戳选择，从而理解依赖不会被并发 DDL 抽走"),
          ("state-diff", "持锁与释放时的可读范围",
           "让读者看到释放后范围收窄，从而理解为何 warmup 必须在持锁窗口内启动")]),

        ("权限与对象归属校验",
         "DDL 执行前校验角色权限与对象所有权，非法请求在计划阶段就被拒绝",
         [("matrix-grid", "角色与对象操作的权限格",
           "让读者看到哪些格子为真，从而理解所有权与全局权限的边界"),
          ("flow-chart", "权限不足时的提前拒绝",
           "让读者看到校验早于目录写入，从而理解拒绝请求不会污染目录状态")]),

        ("物化视图的持久化元数据",
         "视图定义与刷新 schedule 存进目录，重启后仍能恢复 dataflow",
         [("struct-layout", "目录条目的字段布局",
           "让读者看到条目同时带依赖与 refresh 字段，从而理解重启恢复能重建计划"),
          ("state-diff", "重启前后元数据的对比",
           "让读者看到关键字段保持不变，从而理解持久化不是临时内存态")]),

        ("前端到 controller 的命令下发",
         "前端把 DDL 变成控制命令，controller 再扇出到存储与计算实例",
         [("arch-layers", "前端、controller、实例的依赖方向",
           "让读者看到扇出只往一个方向走，从而理解实例不需要回连前端"),
          ("sequence-diagram", "一条命令的扇出时序",
           "让读者看到命令先到 controller 再到实例，从而理解失败重试由 controller 统一负责")]),
    ]),

    ("B timely/differential 渲染与算子", [
        ("build_compute_dataflow 的装配",
         "把 RenderDataflowDescription 变成 timely 作用域里的真实 dataflow",
         [("arch-layers", "描述、作用域与算子的层次",
           "让读者看到描述先进入 scope 再渲染，从而理解跨 worker 的图是同一份描述的多份实例"),
          ("step-machine", "as_of 到 until 的装配推进",
           "让读者看到 until 先与到期时间求交，从而理解过期数据不会进入渲染"),
          ("flow-chart", "导入为空时的立即启动分支",
           "让读者看到无导入时 starts_immediately 为真，从而理解hydration 早于 Schedule 也不算异常")]),

        ("render_plan 的 let 绑定",
         "RenderPlan 的 BindStage 先渲染 let 绑定，再渲染主体，绑定结果可被多处引用",
         [("step-machine", "每个 LetBind 的渲染推进",
           "让读者看到绑定先插入 collections 再被复用，从而理解多读绑定不会重复计算"),
          ("graph-relate", "LirId 到绑定集合的映射",
           "让读者看到 edges 由 id 指向已渲染集合，从而理解 Get 节点能直接取到上游"),
          ("state-diff", "绑定折叠错误前后的差异",
           "让读者看到 distinct_binding_errs 折叠重数，从而理解共享绑定不会放大错误消息")]),

        ("render_letfree_plan 的拓扑序",
         "let-free 计划按 topological_order 逐节点渲染，每个 LirId 只算一次",
         [("sequence-diagram", "拓扑序上节点渲染的往返",
           "让读者看到节点按序从 nodes 取出，从而理解下游不会先于上游渲染"),
          ("collection-state", "collections 映射的逐步增长",
           "让读者看到每步插入一个 LirId，从而理解 Get 失败只可能是计划本身错"),
          ("trace-path", "root_id 从集合中被取出的轨迹",
           "让读者看到只有根节点作为结果返回，从而理解中间集合只是复用缓存")]),

        ("render_plan_expr 的 oks/errs 双树",
         "每个表达式同时渲染正常行与错误行，可失败的算子往错误树注入错误",
         [("layer-graph", "oks 树与 errs 树的并行结构",
           "让读者看到两棵树同形并行，从而理解标量错误不会让整个图失去语义"),
          ("flow-chart", "Constant 常量错误的两侧生成",
           "让读者看到错误被单独放进 errs 集合，从而理解常量表达式失败也能被渲染"),
          ("state-diff", "错误可撤回与永久保留的差异",
           "让读者看到撤回由负 diff 表达，从而理解瞬时错误不会一直挡住查询")]),

        ("CollectionBundle 的三种形态",
         "一个逻辑集合可以是未排列 collection、若干 arranged 键，或两者并存",
         [("struct-layout", "CollectionBundle 的字段布局",
           "让读者看到 collection 与 arranged 并存，从而理解同一数据可被多种消费者读取"),
          ("matrix-grid", "消费者请求与可用形态的对照",
           "让读者看到某些请求必须走 arranged，从而理解 ensure_collections 何时补建索引"),
          ("state-diff", "补齐排列前后的 bundle 差异",
           "让读者看到补齐只增加键不删原集合，从而理解其他消费者不受影响")]),

        ("Get 的三种取数计划",
         "GetPlan 的 PassArrangements、Arrangement 与 Collection 决定复用还是重新展开",
         [("flow-chart", "GetPlan 三种分支的选择",
           "让读者看到 PassArrangements 直接裁剪键集，从而理解下游能零成本复用已有排列"),
          ("trace-path", "Arrangement 分支到 as_collection_core 的路径",
           "让读者看到带键分支会走核心展开，从而理解 MFP 在此时才真正生效"),
          ("struct-layout", "keys 的 arranged 与 raw 字段",
           "让读者看到两类键分开声明，从而理解断言能在渲染期发现缺失")]),

        ("Mfp 的 filter-map-project 合并",
         "MapFilterProject 把过滤、映射与投影合到一次遍历里，恒等时不生成算子",
         [("step-machine", "mfp 逐步变换行内容的推进",
           "让读者看到每一步只改表达式列，从而理解合并不会改变 SQL 语义"),
          ("flow-chart", "mfp 恒等时的短路分支",
           "让读者看到 is_identity 直接返回输入，从而理解无变换时不会多一层算子")]),

        ("FlatMap 与表函数展开",
         "FlatMap 用表达式集合把一行展开成多行，并把错误另送入错误树",
         [("array-segments", "单行到多行的展开布局",
           "让读者看到输出按 func 的返回序列排列，从而理解行数变化不会丢失原始时间"),
          ("flow-chart", "展开失败的 errs 分叉",
           "让读者看到错误走独立输出，从而理解部分行的失败不影响其余行")]),

        ("Join 的 linear 与 delta 两条路径",
         "JoinPlan 分 Linear 与 Delta 两种实现，按计划形态选不同排列策略",
         [("flow-chart", "JoinPlan 两分支的选择条件",
           "让读者看到计划类型决定实现，从而理解同一 SQL join 可走不同数据布局"),
          ("matrix-grid", "输入侧与排列键的对照格",
           "让读者看到每侧要的键不同，从而理解 join 前为何要确保特定 arrangement"),
          ("sequence-diagram", "两侧输入汇合的时序",
           "让读者看到汇合发生在同一时间戳上，从而理解增量 join 的撤回能互相抵消")]),

        ("reduce 的 monoid 与分层聚合",
         "ReducePlan 分普通、累积与分层形式，min/max 走层次化削减",
         [("tree-ops", "ReduceHierarchical 的削减树",
           "让读者看到逐层变粗的键，从而理解 min/max 能用半格性质合并"),
          ("struct-layout", "Accum 与 ReductionMonoid 的字段",
           "让读者看到 monoid 由 get_monoid 选取，从而理解不同聚合函数共享同一算子骨架"),
          ("flow-chart", "累积与非累积的分叉",
           "让读者看到可交换聚合走不同分支，从而理解为何有些聚合需要完整状态")]),

        ("TopK 的分层裁剪",
         "TopK 按 plan 分层保留前 K 行，并用 diff 表达淘汰",
         [("tree-ops", "TopK 的分层筛选树",
           "让读者看到候选集逐层收窄，从而理解大数据量下不必全量排序"),
          ("state-diff", "裁剪前后的行集合",
           "让读者看到被淘汰行以负 diff 消失，从而理解增量更新仍能维持前 K")]),

        ("Union、Negate 与 Threshold",
         "集合代数算子合并、取反与阈值过滤，都可按增量 diff 表达",
         [("collection-state", "多路输入的集合叠加",
           "让读者看到 oks 与 errs 分别 concatenate，从而理解两侧不会互相污染"),
          ("flow-chart", "consolidate_output 的开关分支",
           "让读者看到只有开启时才 columnar_consolidate，从而理解重复 diff 何时被折叠")]),

        ("ArrangeBy 的键集与策略",
         "ArrangeBy 按 forms 建排列，strategy 决定时间桶等物理策略",
         [("matrix-grid", "输入键与请求键的对照",
           "让读者看到哪些键已有排列，从而理解 ensure_collections 的补齐判定"),
          ("struct-layout", "forms 与 strategy 的字段",
           "让读者看到策略与键一同下发，从而理解同一集合可有多种物理组织")]),

        ("列存批与 consolidate",
         "columnar 批把 (data, time, diff) 分列存放，consolidate 折叠同键同时间的 diff",
         [("array-segments", "列式批的分段布局",
           "让读者看到列与偏移分开存放，从而理解宽行不会被逐行复制"),
          ("state-diff", "consolidate 前后的 diff 累积",
           "让读者看到同键同时间的多条合并成一条，从而理解下游状态不会无限膨胀"),
          ("flow-chart", "TemporalBucketing 的取舍分支",
           "让读者看到策略为桶化时才应用 summary，从而理解时间精度与状态的权衡")]),
    ]),

    ("C 增量视图维护与纠错", [
        ("差分集合的 (data, time, diff) 语义",
         "differential 把集合写成带时间的带符号更新，视图结果由各时刻累加得到",
         [("struct-layout", "一条 differential 更新的字段",
           "让读者看到 data、time、diff 三元组，从而理解同一行可反复增删而不丢历史"),
          ("timeline-gantt", "多个时间点上的更新重叠",
           "让读者看到不同时间的更新并存，从而理解查询 as_of 能回到过去某一版")]),

        ("撤回与重复删除",
         "负 diff 表达撤回，正负相互抵消，consolidate 把净值折叠掉",
         [("state-diff", "插入与撤回后的净值",
           "让读者看到正负更新抵消为零，从而理解错误数据能被撤回而不是留下墓碑"),
          ("collection-state", "同一键的更新堆",
           "让读者看到堆里同时存在正负项，从而理解读取时必须先 consolidation")]),

        ("accumulation 与 Monoid",
         "diff 满足 Monoid 性质，才能让聚合以可交换方式累积",
         [("matrix-grid", "聚合函数与 monoid 性质的对照",
           "让读者看到哪些函数可交换累积，从而理解 reduce 的分派条件"),
          ("graph-relate", "Semigroup、Multiply 与 Accum 的关系",
           "让读者看到 trait 之间的约束，从而理解自定义聚合必须满足的代数条件")]),

        ("get_monoid 与 ReductionMonoid",
         "每个聚合函数映射到具体 monoid，min/max 与 sum 走不同合并逻辑",
         [("flow-chart", "按聚合函数选 monoid 的分支",
           "让读者看到 get_monoid 返回具体实例，从而理解 reduce 不需要为每种函数写算子"),
          ("struct-layout", "ReductionMonoid 的内部状态",
           "让读者看到状态只保存单调摘要，从而理解分层合并为何可行")]),

        ("HierarchicalPlan 的层次化 min/max",
         "单调聚合先按粗键局部归约，再逐层合并回最终结果",
         [("tree-ops", "层次化归约的逐级合并",
           "让读者看到每层键更粗，从而理解 min/max 能避免全局单点热点"),
          ("state-diff", "每层归约前后的摘要",
           "让读者看到摘要被上层替换，从而理解最终结果仍等价于直接聚合")]),

        ("纠错输入与持久化快照",
         "compute 的自纠正 sink 一边收当前增量，一边读回 persist 里已写的集合做比较",
         [("graph-relate", "输入流与读回流的关系",
           "让读者看到两条来源汇入同一 sink，从而理解纠正不是简单追加"),
          ("sequence-diagram", "读回与写回的时序",
           "让读者看到读回先于 mint 决策，从而理解旧时间戳的撤回能被发现")]),

        ("persist_sink 的自纠正回路",
         "materialized_view_v2 持续比较应写值与已写值，用负 diff 修正偏差",
         [("flow-chart", "一致与不一致两条分支",
           "让读者看到不一致才生成纠正批，从而理解稳定状态下不会反复重写"),
          ("step-machine", "desired frontier 推进到写批的序列",
           "让读者看到 frontier 先推进再 mint，从而理解批的上下界不会倒退"),
          ("state-diff", "纠正前后的持久化集合",
           "让读者看到偏差被负 diff 抹平，从而理解查询结果最终收敛")]),

        ("Correction 缓冲与 consolidate_before",
         "写任务用 Correction 缓冲待写更新，按 upper 截断并折叠同键更新",
         [("collection-state", "Correction 缓冲当前内容",
           "让读者看到缓冲按时间分段，从而理解为何只取 upper 之前的部分"),
          ("state-diff", "consolidate 前后的缓冲",
           "让读者看到重复更新被折叠，从而理解写入 persist 的批更紧凑"),
          ("step-machine", "insert 到 advance_since 的推进",
           "让读者看到 since 推进后旧条目被裁掉，从而理解内存占用有上界")]),

        ("maybe_mint_batch_description 的时机",
         "只有 corrections 非空、frontier 前进或 persist 上界推进时才生成新批描述",
         [("flow-chart", "三个触发条件的或关系",
           "让读者看到任一条件满足才 mint，从而理解空转不会制造无效批"),
          ("struct-layout", "BatchDescription 的 lower 与 upper",
           "让读者看到描述携带上下界，从而理解 append 时的 CAS 期望值从何而来")]),

        ("上界、since 与 desired frontier",
         "writer watch persist shard 的上界，同时维护 desired ok/err frontier 驱动推进",
         [("timeline-gantt", "persist 上界与期望前沿的时间轴",
           "让读者看到两者可能错位，从而理解为什么要等待 wait_for_upper_past"),
          ("state-diff", "frontier 推进前后",
           "让读者看到上下界单调前进，从而理解乱序批不会被接受")]),

        ("as_of 与 hydration",
         "dataflow 从 as_of 开始读取历史，hydration 完成后才对外报告就绪",
         [("step-machine", "as_of 到 hydrated 的状态推进",
           "让读者看到hydration 开始由 logging 记录，从而理解查询何时能看到完整结果"),
          ("trace-path", "快照读到输出的轨迹",
           "让读者看到历史先被回放再进入实时增量，从而理解启动期不会漏掉旧数据")]),

        ("dataflow 到期与 until 求交",
         "时间依赖型 dataflow 由 determine_dataflow_expiration 算到期时间，并与 until 求交",
         [("timeline-gantt", "到期时间与计划 until 的交集",
           "让读者看到最终 until 取更早者，从而理解刷新结束后 dataflow 能停止"),
          ("flow-chart", "无时间依赖时跳过的分支",
           "让读者看到无依赖直接用默认到期，从而理解普通视图不会被强制停止")]),

        ("错误流与 DataflowError",
         "标量求值错误进 errs 集合，最终只要非空就视为出错",
         [("layer-graph", "oks 与 errs 的分层关系",
           "让读者看到两路独立传递，从而理解错误不会冒充正常行"),
          ("flow-chart", "错误是否可撤回的分叉",
           "让读者看到可撤回错误带负 diff，从而理解修正数据后查询能恢复")]),
    ]),

    ("D 时间与前沿", [
        ("Antichain 与偏序推进",
         "前沿用 Antichain 表示一组不可比较的最小时间，推进只能整体向前",
         [("struct-layout", "Antichain 的元素集合",
           "让读者看到前沿可含多个元素，从而理解多 worker 的进度不能被单个时间概括"),
          ("state-diff", "推进前后的前沿集合",
           "让读者看到旧元素被新元素支配，从而理解 backwards 的时间不会被接受")]),

        ("timely 与 differential 的双层时间",
         "RenderTimestamp 把用户时间与 differential 的点向量时间组合成 Product",
         [("layer-graph", "用户时间到点向量的映射",
           "让读者看到两层时间上下叠加，从而理解迭代与嵌套作用域里的顺序也能表达"),
          ("struct-layout", "Product 时间戳的字段",
           "让读者看到外层时间与 PointStamp 并列，从而理解内层迭代不会丢外部时间")]),

        ("reclock 的 remap 绑定",
         "源时间通过 remap_trace 绑定到内部时间，deferred 更新等待绑定到达",
         [("step-machine", "绑定到达后重定时的推进",
           "让读者看到 deferred 被逐批放行，从而理解源端乱序不会变成内部错序"),
          ("graph-relate", "源时间到目标时间的映射关系",
           "让读者看到绑定是函数式映射，从而理解同一源时间只能落到一个目标时间")]),

        ("reclocked_source_frontier 与 since 降级",
         "源前沿被重定时后用于推进输出 capability，并把 remap 的 since 一起降下去",
         [("timeline-gantt", "源前沿与重定时前沿的对照",
           "让读者看到两者可能落后，从而理解 capability 为何不能提前关闭"),
          ("state-diff", "降级前后的 remap since",
           "让读者看到 since 单调前移，从而理解旧绑定可被回收")]),

        ("外部时间到内部时间的对齐",
         "Kafka offset 等外部进度经 reclock 进入统一时间轴，供下游集合使用",
         [("flow-chart", "对齐成功与等待的分叉",
           "让读者看到无绑定时先挂起，从而理解下游不会看到未定义的时间"),
          ("trace-path", "外部进度进入内部集合的轨迹",
           "让读者看到映射后的时间进入 data，从而理解查询时间戳与源 offset 解耦")]),

        ("BatchingTimestampOracle 的批量分配",
         "写时间戳由后台任务批量分配，read_ts 通过 oneshot 等待可见性",
         [("sequence-diagram", "写时间戳申请与批提交的往返",
           "让读者看到多次申请被合并，从而理解高负载下分配不会成为单点瓶颈"),
          ("collection-state", "命令通道里的待处理申请",
           "让读者看到队列里攒着多个请求，从而理解批量大小的取舍")]),

        ("write_ts、read_ts 与 apply_write",
         "oracle 分开提供写时间戳、读时间戳与应用写入，保证读不会越过未提交写",
         [("step-machine", "从申请到 apply_write 的推进",
           "让读者看到 apply_write 在最后一步，从而理解读时间戳只反映已提交写"),
          ("state-diff", "apply 前后的可读上限",
           "让读者看到上限只在提交后前进，从而理解读到未提交数据是不允许的")]),

        ("frontier 上报与 FrontiersResponse",
         "compute 把读写输出前沿回报给 controller，删除集合时回空前沿",
         [("struct-layout", "FrontiersResponse 的三类前沿",
           "让读者看到 write/input/output 分列，从而理解 controller 能分别推进不同边界"),
          ("state-diff", "删除前后的空前沿",
           "让读者看到删除后返回空集合，从而理解上层能确认对象已彻底消失")]),

        ("allow_compaction 与 since 推进",
         "AllowCompaction 非空时推进 trace 的 since，空时直接删集合",
         [("flow-chart", "空与非空前沿的两条分支",
           "让读者看到空前沿走 drop_collection，从而理解读取者归零才会真正释放"),
          ("state-diff", "since 推进前的 trace 批次",
           "让读者看到旧批次被标记为可合并，从而理解 compaction 何时安全")]),

        ("REFRESH 的 round_up_timestamp",
         "刷新 schedule 把当前时间向上取整到下一个刷新点，并受 until 约束",
         [("timeline-gantt", "当前时间到刷新点的取整",
           "让读者看到取整落在未来点，从而理解两次刷新之间不会有新数据"),
          ("flow-chart", "取整超出 until 的拒绝",
           "让读者看到无下一个刷新点时报错，从而理解视图不会永远停在空态")]),

        ("TEMPORAL_BUCKETING_SUMMARY 的时间桶",
         "某些算子按配置的时间摘要把输入时间压到桶里，换取更小的状态",
         [("timeline-gantt", "精细时间与桶时间的对照",
           "让读者看到多个时间点映射到同一桶，从而理解精度损失换来状态减少"),
          ("state-diff", "桶化前后的更新数量",
           "让读者看到同桶更新被合并，从而理解下游 arrangement 更紧凑")]),

        ("reclock 绑定的持久化",
         "remap 集合本身也写进 persist，重启后重新加载绑定继续重定时",
         [("arch-layers", "绑定集合与数据集合的分层",
           "让读者看到绑定单独持久化，从而理解重启不会把源时间映射丢失"),
          ("sequence-diagram", "重启后加载绑定的时序",
           "让读者看到绑定先恢复再收数据，从而理解恢复期不会把旧数据错定时")]),
    ]),

    ("E persist 状态机与读写句柄", [
        ("shard 与 Machine 状态机",
         "persist 把一个 shard 的状态交给 Machine 串行应用，consensus 保证版本递增",
         [("arch-layers", "shard、Machine 与 Consensus 的分层",
           "让读者看到 consensus 在状态机下方，从而理解多 writer 并发靠 CAS 串行化"),
          ("step-machine", "SeqNo 递增的状态推进",
           "让读者看到每次命令产生新 SeqNo，从而理解状态版本可回放")]),

        ("Machine 与 Applier 的分工",
         "Machine 处理命令语义，Applier 负责缓存状态与 consensus 交互",
         [("graph-relate", "Machine、Applier 与 StateCache 的关系",
           "让读者看到职责分界，从而理解缓存过期由 fetch_and_update_state 修复"),
          ("flow-chart", "缓存命中与重新拉取的分支",
           "让读者看到 upper 不匹配时拉最新状态，从而理解本地缓存不是真相源")]),

        ("compare_and_append 主循环",
         "追加批次前先比对 shard upper，只有期望 upper 匹配才提交",
         [("step-machine", "构造幂等令牌到提交成功的推进",
           "让读者看到令牌在循环外生成，从而理解重试共用同一身份"),
          ("flow-chart", "upper 不匹配时刷新状态的分支",
           "让读者看到先 fetch 再比对，从而理解侧通道推进的 upper 能被识别"),
          ("state-diff", "提交前后的 shard upper",
           "让读者看到 upper 从 lower 前进到新值，从而理解批的区间被正式占用")]),

        ("幂等令牌与 Indeterminate 错误",
         "consensus 的不确定错误可能已提交，Machine 用 IdempotencyToken 判定是否重复",
         [("sequence-diagram", "不确定错误后重试的往返",
           "让读者看到重试沿用同一令牌，从而理解已提交不会变成二次写入"),
          ("flow-chart", "已提交与未提交的分叉",
           "让读者看到 AlreadyCommitted 直接成功，从而理解客户端不会误收失败"),
          ("state-diff", "重试前后的 writer 状态",
           "让读者看到最多保留最近令牌，从而理解存储不会无界增长")]),

        ("UpperMismatch 与 fetch_and_update_state",
         "冲突时拉取最新 seqno 与 upper，若仍不匹配才真正返回冲突",
         [("step-machine", "冲突到重新判定的推进",
           "让读者看到刷缓存发生在返回之前，从而理解竞态不会误报"),
          ("state-diff", "缓存更新前后的 upper",
           "让读者看到缓存追上真实状态，从而理解下一次重试可以成功")]),

        ("AlreadyCommitted 与 InlineBackpressure",
         "已提交表示重试命中旧结果，内联写超量则通过反压让写端退避",
         [("matrix-grid", "命令结果与处理方式的对照",
           "让读者看到四类结果各有处理，从而理解错误不会被当成成功"),
          ("flow-chart", "反压时的退避分支",
           "让读者看到写端收到 InlineBackpressure，从而理解内联批不会撑爆状态")]),

        ("HollowBatch 的内存布局",
         "HollowBatch 只保留批次元数据与指向 blob 的键，不把数据常驻内存",
         [("struct-layout", "HollowBatch 与 HollowBatchPart 的字段",
           "让读者看到 part 只带 key 与统计，从而理解状态机内存占用可控"),
          ("cache-hierarchy", "内存状态到对象存储的分层",
           "让读者看到真实更新在 blob 里，从而理解读取需要二次 fetch")]),

        ("WriterId、LeasedReaderId 与 CriticalReaderId",
         "不同句柄类型有独立身份，影响租约、过期与 compaction 权限",
         [("matrix-grid", "句柄类型与能力的对照",
           "让读者看到只有 critical reader 能推进 since，从而理解租约 reader 的限制"),
          ("graph-relate", "句柄到状态条目的映射",
           "让读者看到每类句柄对应独立状态，从而理解过期不会互相误删")]),

        ("ReadHandle 与 WriteHandle 的构建",
         "读写句柄共享 persist client 缓存，写句柄可从读句柄派生",
         [("graph-relate", "client 缓存与两类句柄的关系",
           "让读者看到句柄共享同一缓存，从而理解配置更新能同时生效"),
          ("struct-layout", "句柄持有的 shard 与 schema 字段",
           "让读者看到身份与 shard 绑定，从而理解跨 shard 写入必须重新构造")]),

        ("Listen 与 Subscribe 的订阅",
         "订阅者按前沿逐批 fetch，过期租约会释放读侧资源",
         [("sequence-diagram", "订阅批次拉取的往返",
           "让读者看到 fetch_next 后才推进前沿，从而理解消费者能控制进度"),
          ("state-diff", "过期前后的 reader 租约",
           "让读者看到过期后状态条目被清理，从而理解长期不读的消费者不会拖住 GC")]),

        ("schema 注册与 CaESchema",
         "写入前注册 key/value schema，compare_and_append 可携带 schema 演进信息",
         [("step-machine", "注册 schema 到拿到 SchemaId 的推进",
           "让读者看到 id 在批次中引用，从而理解读端能按同一 schema 解码"),
          ("flow-chart", "schema 冲突时的拒绝分支",
           "让读者看到不兼容演进被拒，从而理解旧数据不会被错误解释")]),

        ("SeqNo 与 Consensus::compare_and_set",
         "consensus 用 CAS 把状态写到下一个 SeqNo，失败者重试",
         [("step-machine", "CAS 成功与失败的推进",
           "让读者看到只有成功者推进 seqno，从而理解并发写有全序"),
          ("struct-layout", "VersionedData 的 seqno 字段",
           "让读者看到每条版本带序号，从而理解状态可从任意 seqno 回放")]),

        ("StateDiff 的增量编码",
         "状态变更以字段级 diff 编码，避免每次写整份状态",
         [("struct-layout", "StateFieldDiff 的字段布局",
           "让读者看到 diff 带键、值与类型，从而理解字段级更新可被精确回放"),
          ("state-diff", "应用 diff 前后的状态",
           "让读者看到只改一个字段，从而理解写放大被控制"),
          ("trace-path", "编码 diff 到应用回放的轨迹",
           "让读者看到同一编码用于持久化与恢复，从而理解两条路径语义一致")]),

        ("StateVersions 与 rollup",
         "live diffs 持续增长，rollup 把某 SeqNo 的状态压成快照以加速恢复",
         [("timeline-gantt", "diff 流与 rollup 时点",
           "让读者看到 rollup 落在特定 seqno，从而理解恢复只需回放其后的 diff"),
          ("state-diff", "rollup 前后的状态重建",
           "让读者看到快照加少量 diff 等价全量，从而理解恢复时间有上界")]),

        ("租约过期与 expire_writer",
         "writer 与 reader 都有租约，过期后状态机清理其条目",
         [("step-machine", "注册、续约到过期的推进",
           "让读者看到过期由时间戳判定，从而理解崩溃的写者不会永久占锁"),
          ("state-diff", "过期前后的状态条目",
           "让读者看到条目被移除，从而理解共识状态不会无界累积")]),
    ]),

    ("F 批、压缩与回收", [
        ("BatchBuilder 与批零件",
         "批由多个 part 组成，part 可以是 blob 引用或内联字节",
         [("array-segments", "批内 part 的分段布局",
           "让读者看到每个 part 带键与统计，从而理解读取时能按需拉取"),
          ("struct-layout", "Builder 的 lower 与 part 列表",
           "让读者看到 lower 在构造时固定，从而理解批只能追加到特定区间")]),

        ("内联写与背压",
         "小批数据可直接内联进状态，但总字节受限，超限时走背压",
         [("space-scale", "内联与 blob 的体积比例",
           "让读者看到内联只占很小份额，从而理解为何要设置总字节上限"),
          ("flow-chart", "超限时转 blob 的分支",
           "让读者看到InlineBackpressure 触发退避，从而理解状态机不会被内联数据撑爆")]),

        ("Trace spine 与 push_batch",
         "spine 把批按层级组织，push_batch 可能产生待合并请求",
         [("tree-ops", "spine 的层级批结构",
           "让读者看到批按从细到粗分层，从而理解合并能逐步减少批数"),
          ("collection-state", "spine 当前批集合",
           "让读者看到同层批数量受限，从而理解读取性能有上界"),
          ("flow-chart", "产生合并请求的分支",
           "让读者看到请求被返回而非立即执行，从而理解合并可异步调度")]),

        ("FueledMergeReq 与 exert",
         "合并消耗 fuel，exert 按预算返回一批可行请求",
         [("step-machine", "消耗 fuel 到产出请求的推进",
           "让读者看到预算决定合并规模，从而理解后台维护不会抢占前台写入"),
          ("state-diff", "合并前后的批层级",
           "让读者看到多个小批变成一个大批，从而理解读取时打开的文件更少")]),

        ("apply_merge_res_checked 的合并确认",
         "合并完成后要校验输入批仍匹配，才把结果替换回 spine",
         [("flow-chart", "校验通过与失效的两条分支",
           "让读者看到失效时丢弃结果，从而理解并发写入不会让旧合并覆盖新状态"),
          ("state-diff", "替换前后的 spine 批次",
           "让读者看到旧批次被新批次取代，从而理解 since 与 upper 仍然连续")]),

        ("CompactReq 与 Compactor",
         "后台压缩器按请求读取批、重编码并合并，再把结果应用回状态",
         [("sequence-diagram", "压缩器往返的时序",
           "让读者看到压缩在独立运行时执行，从而理解前台写入延迟不受影响"),
          ("step-machine", "请求到应用结果的推进",
           "让读者看到结果需要二次 apply，从而理解压缩不是就地改写")]),

        ("since 降级与 trace 裁剪",
         "读端 since 前移后，trace 可把旧批次合并或丢弃以释放空间",
         [("timeline-gantt", "since 前移与批可回收区间",
           "让读者看到只有 since 之前的批可回收，从而理解正在读的时间不会被删"),
          ("state-diff", "降级前后的可保留批",
           "让读者看到旧批被裁掉，从而理解存储占用随保留窗口变化")]),

        ("读路径 snapshot 与 since 检查",
         "ReadHandle 按 as_of 取快照，若请求早于 since 则拒绝",
         [("flow-chart", "快照可用与过期的分支",
           "让读者看到 verify_listen 先检查 since，从而理解过期读取不会被静默满足"),
          ("trace-path", "从批键到更新行的轨迹",
           "让读者看到先定位 HollowBatch 再 fetch part，从而理解读放大来自二次请求")]),

        ("GC 与 truncate_diffs",
         "GarbageCollector 回收不再引用的 blob 与旧 diff，rollup 之后才截断",
         [("step-machine", "计算可回收集合到截断的推进",
           "让读者看到截断在 rollup 之后，从而理解恢复点不会被提前删除"),
          ("graph-relate", "状态引用与 blob 的关系",
           "让读者看到只有无人引用的 blob 才删，从而理解在读批次不会被误回收"),
          ("state-diff", "回收前后的状态体积",
           "让读者看到旧版本消失，从而理解长期运行的 shard 不会无限膨胀")]),

        ("rollup 的写入与加载",
         "rollup 把状态编码成快照对象并记进状态，恢复时优先读最近快照",
         [("struct-layout", "EncodedRollup 的字段",
           "让读者看到快照指向 blob 键，从而理解状态与数据分离存放"),
          ("trace-path", "恢复时选择 rollup 的轨迹",
           "让读者看到先取最新 rollup 再回放 diff，从而理解恢复时间可控")]),

        ("S3Blob 的分段上传",
         "对象存储后端用 multipart 上传大对象，并保留单部件上传的兼容路径",
         [("flow-chart", "multipart 与普通上传的分支",
           "让读者看到按配置选择路径，从而理解不同历史对象都能读回"),
          ("array-segments", "分段对象的部件布局",
           "让读者看到部件按序组合，从而理解上传失败可只重传一段")]),

        ("hedge 与多后端选择",
         "读请求可同时打到主备后端，取先返回者以削尾延迟",
         [("sequence-diagram", "主备请求的竞速时序",
           "让读者看到较快者获胜，从而理解慢后端不会拖住整体延迟"),
          ("state-diff", "竞速前后的状态",
           "让读者看到只有一次结果被采用，从而理解重复读不会改变数据")]),
    ]),

    ("G 源与汇聚", [
        ("RunIngestion 与内部命令",
         "controller 下发 RunIngestion，worker 再广播内部命令完成实际建图",
         [("sequence-diagram", "外部命令到内部命令的传递",
           "让读者看到内部命令由 worker 产生，从而理解源可以在多个 worker 上分片"),
          ("flow-chart", "源与汇聚命令的分叉",
           "让读者看到两条路径分别处理，从而理解 ingestion 与 sink 状态互不混淆")]),

        ("CreateIngestionDataflow 的协调",
         "内部命令在 worker 间协调建图，并对齐源的起始进度",
         [("timeline-gantt", "多 worker 建图的时间轴",
           "让读者看到各 worker 先后完成，从而理解源就绪需要等待最慢者"),
          ("step-machine", "广播到建图完成的推进",
           "让读者看到广播早于渲染，从而理解所有 worker 看到同一份描述")]),

        ("Kafka 源 reader 与 resume upper",
         "KafkaSourceReader 按分区消费，KafkaResumeUpperProcessor 决定从哪里恢复",
         [("collection-state", "分区与消费进度的快照",
           "让读者看到每个 pid 有独立进度，从而理解分区分配变化时的恢复粒度"),
          ("flow-chart", "恢复点选择的分支",
           "让读者看到按 upper 决定重放起点，从而理解重启不会丢已确认消息")]),

        ("Postgres 复制槽与快照",
         "Postgres 源先做快照再跟逻辑复制，RewindRequest 协调两段交接",
         [("sequence-diagram", "快照与复制流衔接的时序",
           "让读者看到两段在一致点交接，从而理解不会重复或漏掉事务"),
          ("struct-layout", "RewindRequest 携带的 LSN 边界",
           "让读者看到回退请求带 LSN 边界，从而理解快照与复制流能从同一点对齐")]),

        ("persist_source 与快照模式",
         "计算侧从 persist 读取集合，SnapshotMode 决定从历史还是前沿开始",
         [("flow-chart", "快照模式的选择分支",
           "让读者看到模式决定读取起点，从而理解临时查询与物化视图读法不同"),
          ("trace-path", "shard 批到集合的读取轨迹",
           "让读者看到批被转成 differential 更新，从而理解下游算子无需知道 persist 细节")]),

        ("RunSink 与导出",
         "RunSink 把计算结果导出到外部系统，sink 描述携带目标与列集",
         [("arch-layers", "计算集合到外部系统的层次",
           "让读者看到导出在数据流末端，从而理解外部失败只影响该 sink"),
          ("step-machine", "建 sink 到写外部的推进",
           "让读者看到先建 dataflow 再连接目标，从而理解失败时不会写半个文件")]),

        ("健康状态与 SuspendAndRestart",
         "源或汇聚出错时先挂起，再按退避策略重启，避免热循环",
         [("state-diff", "运行与挂起状态的差异",
           "让读者看到挂起保留 id 与进度，从而理解重启不需要重建对象"),
          ("timeline-gantt", "SuspendAndRestart 的重启时间轴",
           "让读者看到重启由 SuspendAndRestart 内部命令触发，从而理解 worker 能在不重建对象的前提下恢复")]),

        ("oneshot ingestion 的一次性读取",
         "一次性源只在指定区间读取，完成后释放资源，不长期占用 worker",
         [("flow-chart", "一次性与长期源的分支",
           "让读者看到 oneshot 有明确终止点，从而理解它适合回填场景"),
          ("state-diff", "读取完成前后的资源占用",
           "让读者看到完成后句柄被释放，从而理解批量回填不会累积泄漏")]),

        ("源时间点对齐与 reclock",
         "外部源的进度先重定时到内部时间，才进入物化视图计算",
         [("timeline-gantt", "外部进度与内部时间的对齐",
           "让读者看到绑定把两者对齐，从而理解跨源 join 有共同时间轴"),
          ("flow-chart", "绑定缺失时等待的分支",
           "让读者看到更新先 deferred，从而理解早期数据不会用错时间")]),

        ("Iceberg 汇聚与目标提交",
         "Iceberg sink 把增量结果写成表快照，提交阶段保证只发布完整批次",
         [("step-machine", "缓冲到提交快照的推进",
           "让读者看到提交在最后一步，从而理解失败不会留下半张表"),
          ("state-diff", "提交前后的表快照",
           "让读者看到快照指针整体替换，从而理解读者不会看到部分写入")]),
    ]),

    ("H 集群与执行", [
        ("clusterd 进程角色",
         "clusterd 进程可承载 compute 或 storage guest，main 按参数进入不同运行时",
         [("arch-layers", "进程、guest 与命令通道的层次",
           "让读者看到 guest 在进程内分层，从而理解两类实例共享进程但状态隔离"),
          ("flow-chart", "按参数选择运行时的分支",
           "让读者看到角色在启动时确定，从而理解运行中不会切换职责")]),

        ("ComputeInstanceContext 与角色",
         "ComputeRuntimeRole 标明实例身份，决定谁拥有进程级全局状态",
         [("matrix-grid", "角色与全局状态的对照格",
           "让读者看到只有一个角色持有全局量，从而理解字典压缩等配置只设置一次"),
          ("struct-layout", "实例上下文的字段布局",
           "让读者看到上下文携带 worker 与配置，从而理解多实例共进程时不会串配置")]),

        ("ClusterController 的 reconcile",
         "控制器周期性 reconcile 实际 replica 与期望状态，收敛到一致",
         [("step-machine", "观察、计算差异到执行的推进",
           "让读者看到每轮先取状态再决策，从而理解短暂不一致能自愈"),
          ("graph-relate", "controller 与 replica 的关系",
           "让读者看到控制器只持有期望状态，从而理解 replica 崩溃后能被重建")]),

        ("Strategy 与 desired_replicas",
         "不同 Strategy 根据信号计算期望 replica 数与目标就绪集合",
         [("matrix-grid", "Strategy 与信号输入的对照",
           "让读者看到每类策略读取不同信号，从而理解扩缩容触发条件不同"),
          ("flow-chart", "signal_request 的决策分支",
           "让读者看到信号先被转换为请求，从而理解策略不直接操作集群")]),

        ("GracefulReconfiguration 的平滑切换",
         "平滑策略按记录逐步把流量切到新 replica，集合差决定目标",
         [("timeline-gantt", "新旧 replica 的重叠时间轴",
           "让读者看到两段重叠，从而理解切换期间查询仍有可用副本"),
          ("state-diff", "切换前后的就绪集合",
           "让读者看到目标集合逐步替换，从而理解不会一次性失去全部副本"),
          ("flow-chart", "forced_cutover_pending 的跳过分支",
           "让读者看到强制切换绕开平滑路径，从而理解紧急场景不会被拖慢")]),

        ("OnRefreshStrategy 的窗口决策",
         "刷新型集群在窗口内决定何时切到新版本，避免刷新高峰抖动",
         [("timeline-gantt", "刷新窗口与决策点",
           "让读者看到决策落在窗口边界，从而理解切换时间与刷新节奏对齐"),
          ("flow-chart", "窗口内外的分支",
           "让读者看到窗口外不触发，从而理解频繁刷新不会反复重建集群")]),

        ("ReplicaAllocation 与 workers",
         "副本分配记录进程数、worker 数与计费规格，决定如何启动实例",
         [("struct-layout", "ReplicaAllocation 的字段",
           "让读者看到位置与 workers 分开描述，从而理解同一规格可落在进程或 K8s"),
          ("matrix-grid", "分配类型与能力的对照",
           "让读者看到托管与非托管差异，从而理解控制器只对托管副本负责")]),

        ("命令通道与 ResponseSender",
         "compute server 把 controller 命令转成 timely worker 可消费的流，并回送响应",
         [("sequence-diagram", "命令进入与响应回送的往返",
           "让读者看到响应走独立通道，从而理解长命令不会阻塞后续命令接收"),
          ("collection-state", "通道缓冲的待处理命令",
           "让读者看到命令按序排队，从而理解 worker 处理顺序可预测")]),

        ("StartSignal 与 suspension",
         "导入存在时 dataflow 被挂起，Schedule 到达才 drop token 启动计算",
         [("step-machine", "创建、挂起到启动的推进",
           "让读者看到 token 被 drop 才解除挂起，从而理解所有导出都调度后才真正运行"),
          ("state-diff", "挂起与启动的 frontier",
           "让读者看到启动前前沿不动，从而理解查询不会读到未开始的集合"),
          ("graph-relate", "导出 id 到共享 token 的映射",
           "让读者看到多个导出共享一个 token，从而理解一个 dataflow 不会部分启动")]),

        ("CollectionState 与 hydration",
         "每个导出对象有独立集合状态，记录前沿、日志与 hydrate 进度",
         [("struct-layout", "CollectionState 的字段布局",
           "让读者看到状态同时含 dataflow_index 与日志，从而理解删除时能一起清理"),
          ("state-diff", "hydrate 前后的状态",
           "让读者看到 hydration 标记翻转，从而理解何时对象算就绪"),
          ("flow-chart", "无导入时立即设置开始的分支",
           "让读者看到 starts_immediately 提前打点，从而理解时间戳顺序不会颠倒")]),

        ("内存限制与背压",
         "计算侧按 dataflow_max_inflight_bytes 约束在途批大小，超限让上游减速",
         [("space-scale", "在途字节与上限的比例",
           "让读者看到接近上限时收紧，从而理解内存不会随输入无限增长"),
          ("flow-chart", "逻辑背压 limit_progress 的开关分支",
           "让读者看到 ENABLE_COMPUTE_LOGICAL_BACKPRESSURE 开启时调用 limit_progress，从而理解背压沿 dataflow 传导")]),

        ("日志与指标",
         "compute 把 operator、frontier 与 peek 事件写入日志，指标按命令和集合维度统计",
         [("graph-relate", "事件、日志与指标的关系",
           "让读者看到事件来自多个算子，从而理解观测数据能定位到具体 LirId"),
          ("struct-layout", "LirMetadata 的字段",
           "让读者看到算子名与地址区间并列，从而理解 EXPLAIN ANALYZE 能对齐渲染节点")]),

        ("进程 ordinal 与主机名",
         "同机多进程从主机名解析 ordinal，用于隔离与端口分配",
         [("flow-chart", "主机名解析成功与失败的分支",
           "让读者看到解析失败走默认路径，从而理解本地开发无需特定命名"),
          ("state-diff", "不同 ordinal 的进程配置",
           "让读者看到端口与绑定不同，从而理解同机多进程不会互相抢占")]),
    ]),
]


# 深页白名单：从 _DEEP_PICKS 按 (组下标, 特性下标) 取出，标题与 GROUPS 逐字一致。
DEEP = frozenset(
    items[i][0]
    for gi, (_, items) in enumerate(GROUPS)
    for i in _DEEP_PICKS.get(gi, ())
)


def totals():
    pages = len([1 for _, items in GROUPS for _ in items])
    deep = len(DEEP)
    std = pages - deep
    figs = sum(len(figs) for _, items in GROUPS for _, _, figs in items)
    return {
        "pages": pages,
        "deep": deep,
        "std": std,
        "figs": figs,
        "words": deep * 6800 + std * 4500,
    }


if __name__ == "__main__":
    print(totals())
