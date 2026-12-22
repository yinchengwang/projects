---
project: qdrant
feature: merge-optimizer-cap-segment-merge
title: MergeOptimizer 合批：用有限的新段收敛段数
page_type: feature
schema_version: 2
refs:
  - path: lib/shard/src/optimizers/merge_optimizer.rs
    symbols: [MergeOptimizer, plan_optimizations]
  - path: lib/shard/src/optimizers/segment_optimizer.rs
    symbols: [SegmentOptimizer, OptimizationPlanner, optimized_segment_builder, plan_optimizations]
  - path: lib/shard/src/optimizers/config.rs
    symbols: [default_segment_number, get_number_segments, get_max_segment_size_kb]
  - path: lib/collection/src/optimizers_builder.rs
    symbols: [OptimizersConfig, build_optimizers, optimizer_thresholds]
  - path: lib/collection/src/update_workers/optimization_worker.rs
    symbols: [UpdateWorkers, launch_optimization, ensure_appendable_segment_with_capacity]
  - path: lib/segment/src/id_tracker/mod.rs
    symbols: [MergedPointId, for_each_unique_point]
  - path: lib/segment/src/segment_constructor/segment_builder.rs
    symbols: [SegmentBuilder, update, build]
  - path: lib/segment/src/segment_constructor/batched_reader.rs
    symbols: [PointData, merge_from]
  - path: lib/shard/src/optimize.rs
    symbols: [execute_optimization, build_new_segment, finish_optimization, unwrap_proxy]
  - path: lib/shard/src/segment_holder/mod.rs
    symbols: [SegmentHolder, swap_new, register_segment_drop, register_post_flush_action]
  - path: lib/shard/src/locked_segment.rs
    symbols: [DropDataOutcome, try_drop_data]
---

# MergeOptimizer 合批：用有限的新段收敛段数

## 先讲个场景

长跑中的向量集合不断写入、删除、触发后台整理。某次整理把几张段压成新段，另一次创建索引合了两张，某些操作又逼出了一个承接写入的空段。用户的查询并不会区分这些历史；它通常都需要在同分片的多张段之间发问，再把结果合并、去重、排序。于是**数据看起来只有一份，查询却要触碰多份**。段越小越多，固定开销就越难摊薄，每张段都要维护自己的索引、统计与更新路径，后台还可能循环产生新段。

合并不是把所有很小的段一次塞进无上限的大文件。它先把候选按实际有效向量的大小排好，尽量填到 `max_segment_size_kb` 以下，再分别重建。若合并所有 appendable 后需要新开写段，结果甚至可能保持原来的总数量，所以策略还必须核对“这一轮真的能少一张吗”。这样，后台做的是让段数逐步朝目标靠近，而不是仅宽泛地降低每个段内的碎片。

## 一句话职责

`MergeOptimizer` 从当前剩余段中贪心找出能成批的小段，以体积上限约束每批；只有这一批至少三张，或至少能完成两批两张的合批时，才安排整理，最终靠通用优化器生成一个段的输出并替换多个源段。

## 机制是什么

### 合并对象是段，不是“能拼在一起的邻接向量”

每张段可以来自不同时间和不同写入批次，含有各自的外部 ID、内部偏移与图。合批之后，旧段之间不存在一个可以随手拼接的扁平文件：向量行要有统一的行号，图与负载需要在目标里重新建立，同一个外部点可能在不同源里有旧版本、新版本或删除记录。因此本页讲的合批是一次**多输入、单输出的段重建**，不是把段目录叫做新段，也不要求里面的点能作为一行简单连续拷贝。

### 目标是段数，但推进单位是批次

集合配置的 `default_segment_number` 经 `get_number_segments` 转成目标。零表示自动：源码按 CPU 的一半计算，再限制在二到八之间，因此引擎不会因此猜测“只需一张”。显式配置则采用指定的数。目标仅是策略方向；索引优化、真空整理、配置失配、失败或忙碌等都会干扰实际段数，故 `MergeOptimizer` 也不是一个总让 `len == target` 的硬约束。

### 为什么只看相对大小还不够

一张足够大的段本身可能是已经投入服务的好结构，若只剩这些小段凑不够合法输出，合批会直接放弃。软删空间会影响“合并后能更紧凑”，但 `MergeOptimizer` 排序使用的是 `max_available_vectors_size_in_bytes`，没有直接读删除比例或扫描每一条向量来算理论上的最终体积。所以本页区分“策划只用有效体积投影”“实际新段还有哪些真删点被丢弃”。这正是硬契约选题只列三步，第三图必须落到分支判断，而不仿造二进制精确字节吞并的原因。

## 数据结构长什么样

- `MergeOptimizer` 存 `default_segments_number`、`thresholds_config`、`segments_path`、`temp_path`、`segment_optimizer_config`、`hnsw_global_config` 与耗时计数器。它每次策划都读当前段；没有独立保存一个索引或数据历史。`OptimizerThresholds` 的计算前于每个任务，但每批提交时仍由当前可见数据与配置验证输入。
- `OptimizationPlanner.remaining` 是 `BTreeMap<SegmentId, &Arc<RwLock<Segment>>>`，被前面优化器已经拿走的段从 remaining 删除，因此合并不会从已占用的段上再拿计划。`scheduled` 记录要交给哪些优化器的批次；`running` 是调用前已活跃的整理数。`expected_segments_number()` 是这三者的计数之和，不查询每批次具体会输出多少点或多少字节。
- 合并策划的 `candidates: Vec<(SegmentId, usize)>` 是段 ID 和它当前有效向量的最大存储大小。`max_available_vectors_size_in_bytes` 是有符号结果外再补默认零的调用口径；实际读取失败并不等于真实大小零。排序若出现同大小，稳定排序保持原顺序，源码没有伪称按外部点范围做精细装箱。
- 合批会变成 `Vec<Vec<SegmentId>>`，其中每一条就是一个批次的输入 ID。目标段内部又生成 `PointData`：从哪张段哪个内部偏移复制到哪个新偏移；源可能有若干张，而输出只有一份新的 ID 追踪器。之后的 `new_segment_uuid` 是给磁盘目录的唯一身份，集合内新 `SegmentId` 与它是不同层级的编号。
- 持久化形态是任务与目录的生命周期，而不是记录批次图的快照文件。被选中源先由代理包住，重建结果落盘后换掉这些代理；旧段的 `LockedSegment` 还要被 `register_segment_drop` 持有，等后置动作到点才交 `try_drop_data`。结果可以是 `Ok`、`StillInUse` 交回可重试对象或 `Failed` 已消耗对象，后两者不能混写。
- 段集合到磁盘之间还有一层发布边界：`SegmentBuilder` 会在移入最终 UUID 目录后重新打开一份 `Segment`；代理旧界面、集合内可访问的新界面和可被下一次重启加载的磁盘版本，这三者不总在同一个瞬间完成。可加载的版本文件在追平合并后保存；提交新段以后旧目录还通过 post-flush 动作在空闲时交还，因此不应拿图上同一条内存切换箭头推导磁盘也在那一刻清空。
- 一个 `SegmentOptimizerConfig` 为多张源准备共同的目标形态，包含按名称区分的稠密与稀疏向量、负载方案、ID 追踪器放置与缓存策略。源码的 `SegmentConfig` 里 `vector_data` 与 `sparse_vector_data` 分别映射；每个向量有自己的存储、索引或许可。不能用“稀疏数据不占图空间”当作合并后总占用一定小，因为稀疏凝聚格式的表示、量化与不同数值类型仍随配置而有成本。
- 决策的临时目录归 `OptimizationPaths` 管理：中间的 `temp_path` 在内嵌构建器中生成、量化与导入，最后整体移到 `segments_path/<uuid>`。`NewSegmentToken` 对应新追加段的注册要求，而 `swap_new` 返回的是被替换的旧句柄；两者不是同一份“操作凭据”。在是否选择共享追加段、是否需创建注册新的承接段时，这种区分决定了不能先让合法写入路由进一个未登记的目录。

## 怎么实现的

### 1. 先算“已经有多少”，再算值得做几批

`plan_optimizations` 遍历 `planner.remaining()`，把每个段的最大可用向量体积提为一种权重，升序排好。`threshold` 由 `max_segment_size_kb.saturating_mul(BYTES_IN_KB)` 算出。若没有显式 `max_segment_size`，`get_max_segment_size_kb` 用建图线程数与 `DEFAULT_MAX_SEGMENT_PER_CPU_KB` 的乘积作为阈值；该线程数来自 `max_num_indexing_threads` 对命名向量的取最大，不一定是单核或任务内实际使用的线程。这不是固定生产 KB 数，部署结果由 CPUs 与配置确定。

初始 `last_candidate` 为 `(expected_segments_number() + 2).saturating_sub(default_segments_number)`。解释普通合法批时，设现有 n 个需要合并的候选、已安排及正在运行量／目标间同一类差额 q。该上界让每次处理“可能净少两张或三张”的一批，留一幅余量来处理一次归并时或产生一个空追加段的成本。若目前 `n <= t` 且没有额外差额，它的末尾是零，扫描不会启动；即使只差一张也可能因配额和至少两张的要求而不能立刻降。计算是 `usize` 饱和减法，候选量不足时再和列表长度取小。

### 2. 恒定总体积上界，不能只用“下一张放得下”

外层 `while taken_candidates < last_candidate.min(candidates.len())` 从当前起点切片扫描，初始化 `*size_sum = 0`，每遇一张先累加，**严格要求 `*size_sum < threshold`**，才把该段 ID 收入。因此是前缀式的连续批次，不是跳过中间某张后继续塞入；遇到第一张让和达或超过上限的段，`scan` 即停止向该批输出。后面的候选留给其他批次而不是被整个候选集删除。允许 `<` 而非 `<=`，与本段阈值临界的一对可能因体积变宽而无法合批。

若某批收集完 `< 2` 张，就立即 `return`。这时暂存的第一批也仍未送入 plan：不能把两张拼成一张却没有任何其他合法产出，否则从三张变成两张未必是本策略要达到的目标。认真看这里的单段，它可能是被最末尾配额挡住的大段，也可能本身已经等于或超过上限，并非只有“候选全部够小才执行”这一种前提。

### 3. 首二后二：少一个段的算术约束

第一轮 `is_first_batch = taken_candidates == 0`。若第一轮刚只有两张，就存进 `first_batch` 并继续找下一批。第一个合法结果若长度至少三：三张小段可写成一个合并段，而万一原来正在写入的 appendable 源全部被拿走，可另建一个承接写段，数量算术上仍净减少。若第一轮两张，必须再找一批至少两张，让两批分别合出一段；即使再造一个写入段，也能让两张两张地变成三张而不是保持四张。

后面轮次的批次不再反过来要求三张：有已成立的输出少段，再来一个两张批同样可以减少总数量。源码对调度重复规划有测试专用特例：`[A B] [C D]` 可整体安排，但继续用剩余集来重算时，单独 `[C D]` 回退；测试清楚把两批的协同约束留在同一方案里。算法本质是先验证这一轮有合法净产出，再提交，不需要合并前预占一份凭空出现的“为空段”。

### 4. 排序后的批次并非“最大的先合并”

`candidates.sort_by_key` 为升序，批次从最小一端取。配置段数很可能让最大的几张留在尾部，已凑够数量或会超上限的都保留为单独段。以表驱动测试中的一个手工例子为例：段体积按 `10,11,…,30`（示意量纲，单位不再是必要）从小到大，目标为 5，阈值取 67，则各增量之和可分到 `10+11+12+13+14=60`、`15+16+17+18=66`，再尝试 `19+20+21=60`、`22+23=45`、`24+25=49`、`26+27=53`、`28+29=57`。同一批里切割顺序由和决定，不能把整体最后一个数 30 也硬拉进某一张大段。

测试 `TEST_TABLE` 把真实策略投影成若干体积的期望分组，`test_merge_optimizer_test_table` 随机顺序构造输入仍让排序结果可复现；另有 `test_merge_optimizer` 真执行优化，并通过刷盘观察旧路径消失。这些是解释结构的证据，不是本页在部署上跑过的吞吐实验。目标变化引至不同的 `last_candidate`，计算的数量上限不是“最多被选几张”，后者由当前容量与最终候选边界共同决定。

### 5. 调度器看到的是剩余集合，已经安排的一批不再借用

`UpdateWorkers::launch_optimization` 取 `plan_optimizations` 的返回值逐个处理。每个建议项带着 `(optimizer, segments_to_merge)`，所以谁负责合并、谁负责建图可以有先后而不会混用同一段。它受 `limit` 的并发任务数和 `is_optimization_failed` 影响：如果前面任务失败，后续建议在该轮直接跳过；即使预算已拿到，也可能在真正创建任务前被限额拦下。计划是展开后的数组，未启动的批次不会自动成为已经保证的净减少。

每个任务仍先获取 IO 许可、换 CPU、在低优先级执行；`try_acquire` 失败会停止继续尝试后续批次。`ensure_appendable_segment_with_capacity` 在计划前检查是否还需一个可写段；被合并多个源后可能没有一张有空间的追加目的地，后台准备一张。实际执行 `execute_optimization` 又会查看是否有未被优化选中的活动 appendable 段，有便共享，否则创建额外段。这样，`MergeOptimizer` 的数量保证考虑的是“被保留段 + 合并输出 + 可能承接写入的新段”，而不是只看一次 `swap_new` 移走了几张。

### 6. 多个输入怎样组成一个刚刚组建好的目标

`SegmentOptimizer::optimize` 通过 `ShardOptimizationStrategy` 选择目标建段配置。`optimized_segment_builder` 汇总各段同一个向量名的可用字节；若有效总量超阈值或存在延迟点，会为输出选有索引的方案。这可以改变新段的部件形态，但不会因为是合批便关上 HNSW、量化或稀疏索引。内存映射与冷配置由阈值、特殊放置与已启用的标志决定；并非所有合并结果都变成不可追加，输出已是普通新段，但能力由配置决定。

`SegmentBuilder::update` 先用 `for_each_unique_point` 合源追踪器中的 ID，挑同一外部 ID 的最高版本，并丢弃最高版本已标删的候选。该逻辑不会只因一个旧段里还有同 ID 就把它 resurrected。然后才是 `ordering` 式的重排：把各源偏移、版本与租户排序值整理进一份点列表；写入向量时 `merge_from` 必须产生与目标追踪器预留相同的内部范围。序列要和属性、向量一起阅读，换段本质上是**重映射，不是把每个旧段的偏移直接保留成同一偏移**。

### 7. 产出和替换并不等于丢掉“原属于谁”的职责

`build_new_segment` 读原段，拼建输出；量化、ID、属性、向量与图写入各自目标部件；最终写入版本推迟到 `finish_optimization`。代理已为每张源装着可见性快照与追平日志，因此构建期间无论在哪个新旧段操作，读查询仍能看到那个时段正确的逻辑点。`optimize_segment_propagate_changes` 在主建造结束后追平代理收到的大部分变化；`finish_optimization` 拿最终短锁差分，刷盘、保存版本，再通过 `swap_new` 用一张新段替代代理解除的多个活动位置。

它同时从被换出的代理收集 `persistent_version` 到旧源目录的回收动作，等待后续刷盘确认。`flush_all_up_to` 看的是全体依赖与最小的可推进版本，不只是新合并段是否成功写了一次。`flush_all_up_to` 看的是全体依赖与最小的可推进版本，不只是新合并段是否成功写了一次。更准确地说，一张可能尚新的可追加段，也可以在旧前像依赖解除前被推迟清理：待清理的段不只是“早已没用的历史文件”，还可能是某些 CoW 操作依赖的旧状态。测试注释特别说明需要同步刷盘后才断言原路径消失，所以“已合并”要分为内存可见、持久化、和文件系统回收三个观察层。

### 8. 合批失败要能从代理里拿出原来的多份段

多张源中有一张已非原段、取消、复制未填完、命名向量与最新 schema 不匹配或更新追平中断，都会命中通用恢复路径。`unwrap_proxy` 先传播代理里的删除与索引变化，若传播失败则先不删代理；成功时保留可说已挂入的原始段并恢复相应 ID。尝试删除合并产物前，取消等分支还会清理没完成、没公开的孤立目录。已进入发布之后发生的异常不会假装 `Old` 还是当前的有效视图，调度器会把状态记录为错误或取消，并可能暂停相同轮中的后续计划。

失败不代表每次都能立即重试同一张段：若追平源都没了，数据早缺失就不是策略本身的重复规划问题。基础前提是保留的段仍是完整可读的源、代理恢复成功、运行时资源可用。原计划继续生效需要重新规划当前实际集合，而不是在旧 ID 数组上重放。

### 9. 桶形策略背后的步进预算，不只一张阈值线

把明确的组合过程分成可观察的环节，程序每次从 `taken_candidates` 选一个连续前缀，然后才推进到下一个起点。让候选的名义大小按 `10,11,…,30` 排列，目标数和候选数都已给定时，不同的上界会在同一个排名产生完全不同的切分。例如目标为 4，预算 233，前十四项之和 231 已经逼近上界，第十五个数无论如何放不进；后面的其余大段只在下一次前缀边界之后再试。若目标提高到 12，初值上界变小，扫到最后只留下十到十五个候选被允许纳入，较大来源继续作为单段存在。这个例子说明预算同时控制列表的切分与可触及的范围，不是只拿阈值削去某一条尾巴。

`taken_candidates` 每批前进 `batch.len()`，`last_candidate` 每次前进一。条件 `while taken_candidates < last_candidate.min(candidates.len())` 没有要求 `last_candidate` 一直小于长度再暴力加一；从已经扫描到的小段向前，前一次已取走的 ID 不会回来，新的前缀从剩余候选继续取。首轮只有两张时暂存 `first_batch` 尚未从该数组删除，但 `taken_candidates` 已按两张推进；若下一个查询连两张都凑不出，整个规划就返回，暂存那一份也不自动变成操作。若下一个有效批出现，代码先交首二批、再交当前批，顺序与外层看到的一致。调度者据此拿一组能够说明为什么该轮少了段的网络，而非只收到无上下文的段 ID 集合。

### 10. 相近输入体积下的排序稳定，图和跟踪机制不替代事实

相等的 `max_available_vectors_size_in_bytes` 在 Rust 稳定排序中保持迭代前顺序；规划者不是用邻居数、点的各维坐标或段的创建票号去打破同体积。读取段有锁，策划在真实段集合上抓取一份当时映射，之后实际执行重新查询源、确认还处于可操作状态。正在被索引优化、真空或配置改动处理的那一张会被前一轮从 `remaining` 删走，合批者看不到它再拿来凑量，调度和任务失败又会额外改变最终安排。

跟踪调用区分“确定少了几张”和“实际观察已经变到几张”。在 statistic 里的 `expected_segments_number` 不能直接解释为未来一次任务是否成功，也不能把名义 `n` 个候选当成一定有 `n` 张可读服务段。它最初加入运行计数，是为了不要在多个失败或预算受限的任务并行时给另一批过大的名额；而新任务的完整调度状态取决于目前的可启动性、限额和完成回调。技术所示的三步模型让人从统计出发理解批次合法性，不应忽略这些现实条件。

### 11. 分段重排后换掉的是服务入口，也是读取语义的稳定合同

假设用户用外部 ID 检索某个精确点。当它在源段的内部行由 7 重排到目标的行 2，旧位置和值可能还留在磁盘上，但新输出中的行 2 与那个外部 ID 对应，属性、全部向量与 ID 追踪器必须一致。从某张旧图走到候选节点后，最终评分定位的数据应处在同一目标投影下；不能拿某源 HNSW 的节点序号当作通用节点号。合批重写的同时需要重新解释该向量的图邻居作用域，这也解释了为什么多输入“合并”不能只是拼接邻接链表。

如果合并的源里向量名变化与最新集合不一致，`SegmentBuilder::update` 返回可重试的取消；这比委屈地丢掉某个仍被其他操作使用的维度更安全。`payload_schema` 与写入历史可能让输出重建索引，而目标配置完整时避免把后到的字段变化重复应用两次。合批器本身不做这些判断，但它的假设建立在这些条件被通用框架检查之后。

### 12. 怎样排查：先问可见、再问物理、最后看调度

排障时使用三层观察。第一层是集合活动集合里出现的是哪几张段、当前是代理还是合并输出；第二层是目标版本是否可被重启加载，以及旧后置回收动作为什么还没做；第三层是任务有没有因配额、源已变化或已到资源上限而取消。如果只是查到的实体在不同源看似重复，先核对外部 ID、版本和 tombstone 的胜者，而不是把全部 tasks 里都找不到的一处地址当作丢了数据。如果查询偶尔错挂到另一个 ID 上，则要检查向量存储区间是否与 ID 追踪器的新映射一致。

按这三种问题看，`MergeOptimizer` 的职责边界就清楚：它用大小预算和净减少规则决定建议，不负责凭空修复版本、删除或持久化缺陷。若打算确认机制在具体版本的行为，优先对照源码的本轮规划、构建与回收三处；生产数字则另从实际磁盘目录、查询延迟分布和写入吞吐获取。

## 一次操作里数据怎么变

下面的八行输入只用来画行号映射，**不**是上面 67 体积剪枝的同一组数字。我们要看同一张合批的输入怎样重新配置成两段顺序输出，业务应在外部点 ID、查询结果与跨段指针上得到一致的逻辑记录。

1. **源段 C1** 存外部点 `x:9`（内部行 0）与 `y:1`（行 1），**源 C2** 存 `x:12`（行 0，比 C1 中同 ID 的版本更大）与 `y:4`（行 1），**源 C3** 存 `z:5`（行 0）、`x` 的更新或删除。归并先按外部 ID 排版本，版本最大的被选；删除赢家不是活跃点。图例以 X1、X2 为版本事实示意，具体操作时刻还要读 WAL 的顺序。
2. **冻结这三个源并设代理**。原段的内部行与图仍然可被路由到，代理为原快照保留删除位图。此时线上的新写由增量承接，应能用已有一致性与当前快照正确查到它；相同外部 ID 的旧图命中仍不能成为第二条结果。
3. **目标分配新 row**。最常重排的是外部 ID 与目标内部行：`x` 可能从旧多个行挪到目标 0，`y` 到 1，`z` 到 2；源点位置与内部行不是一对倒序的物理拼盘。目标属性、向量与图一起消费这一套偏移。如果选了租户排序键，先按对应字段值排序，不以原始段序号当排序目标。
4. **构建追平与切换**。原源副本上的删点、中段指向新增追加段的迁移以及新点写在代理里累积。输出构建后追平，短窗口补齐最后变更；贴新版本并确认后把三张代理替成新段。`swap_new` 方是真实发布，并非搬完文件时就已看见结果。
5. **可释放内容不是同步的**。换下代理后旧行不立刻就会消失，反而是后置 `register_segment_drop` 要按确认条件执行。`try_drop_data` 若见仍被其他处理使用，会返回 `StillInUse` 原对象，让动作后重试；彻底丢目录才会释放前像。新进入写入会继续改变数量、有效密度和段组成，将下轮合批视作以此快照为起点。

<figure class="wiki-viz" data-viz="qdrant-merge-row-remap" data-kind="array-segments" data-title="多段点序并成一段：外部 ID 保留，段内偏移重新排列"></figure>

## 关键取舍

1. **以批为单位减少固定开销，避免每次都跨完整个集合。** 一个查询碰到的段越少，协调和重复计算的机会能下降；代价是合并需要多份拷贝、临时重映射与重新构造附属索引，并非合并后永远省时。真实大小、段间点分布和并发写入决定开销，不能承诺一个固定加速数。
2. **限制每批体积，用排序换可预测性。** 太大批会拉长一次重建和发布过程，也拖住更多被代理的流量。小批又可能无法减少段数。源码用严格上限加多批规则折中，不要求每一批都接近目标体积，也不为每批做全局最优装箱。
3. **大小不是压缩率的精确预测。** 有效体积用来排序和排除超大段，不替代 `VacuumOptimizer` 的删除率分析。合批时也会顺手不再复制软删和较低版本，单纯由合批触发的物理收益要把实际隐含删除量与索引重建成本分开看。
4. **优化后数量可能暂时回到原值。** 为保证继续接收更新，可能需要新建一个可写承接段；一次把三个源合成一个段，可能同时多出一张空写段，让这次净变化只有一张而不是两张。长期要靠上一轮结果继续被观察，不能把一个回合的暂时下降不足写成策略失效或已达成目标。
5. **后置清除让数据与日志一致性有交换。** 文件仍占用磁盘并不自动代表这些点还活。反过来，过于急于删文件可能让旧前像无法重放，代价是空间回收晚于段可见性；具体时点由水位、仍持有引用和失败状态共同决定。

## 边界与常见误解

- **不是超过目标一张就无条件并两张。** 两张批与一张新可写段可能有相同的总段数；至少要三张的一批或凑出两批。两张最后一批不会在本身没有另外合法批次时被提交，目标差额和容量会一起决定。
- **不是把小段先联成一张超大段再切片。** 每批扫描既有候选并严格小于配置上界，来源使用有效向量大小。源的内部字节布局、压缩后临时文件、索引或复制时的新变化都可令实际目录小于或大于规划估算，配置不是硬磁盘配额。
- **不是所有 appendable 合并必定会新增一个空段。** 有其他没被选中的活动 appendable 承接写时共享那个；有延迟点、有效体积或不可追加配置也影响输出形式。源码的保证是在追加承接的极限情况下靠合法批数抵消段数增加。
- **不是初建的目标一定没有索引，或内部行和外部点同号。** 目标配置依阈值为带图形态或其他索引分类，图需要重建；内部行可以因为 ID 归并、租约分片和唯一版本选择发生跳跃。用外部 ID 查回，不应把旧内部偏移当业务标识。
- **不是“目录换了”就说明旧数据已移除。** 后置回收可因 `StillInUse` 重试，刷盘水位也可能受其他段未持久状态约束。普通完成后也会由下一轮重新评估，不把一次成功替换视为集合级事务。

## 源码落点

- `lib/shard/src/optimizers/merge_optimizer.rs`：体积排序、批上限、首二后二规则与返回时机。
- `lib/collection/src/collection_manager/optimizers/merge_optimizer.rs`：合成批和真实优化的测试、表驱动边界、刷盘后旧路径消失。
- `lib/collection/src/optimizers_builder.rs` 与 `lib/shard/src/optimizers/config.rs`：配置转义、默认目标数、每线程体积投影。
- `lib/collection/src/update_workers/optimization_worker.rs`：多优化器计划消费、并发限制与写承接段。
- `lib/segment/src/id_tracker/mod.rs`、`segment_constructor/segment_builder.rs`：ID 版本处理、偏移重排及目标重建。
- `lib/shard/src/optimize.rs`、`segment_holder/mod.rs`、`locked_segment.rs`：代理、替换、后置数据释放及重试状态。

## 参考

- [Qdrant：优化器配置](https://qdrant.tech/documentation/guides/optimize/)
- [Qdrant：源码仓库](https://github.com/qdrant/qdrant)：`MergeOptimizer` 把“该合哪批”限定在规划函数里，复制、重映射与安全释放由公共执行框架完成。

## 与主核 / AI 的关系

向量检索的 RAG 应用希望“近义词有相似结果”，但不应希望把一个已经入库的点复制成几段回忆几个副本。合批在存储内部改变物理排列，外部 ID 仍是同一源记录，任何跨段去重和版本自洽都属于主核。模型提供的是向量求值，非对齐的段合批不会自动带来正确语义；召回是否可靠还来自原始数据、过滤与检索策略。理解行号重排为什么发生，能区分索引维护与数据迁移的业务错误。

<figure class="wiki-viz" data-viz="qdrant-merge-batch-steps" data-kind="step-machine" data-title="并段推进：先找合法批，再建新部件，最后后置释放"></figure>

<figure class="wiki-viz" data-viz="qdrant-merge-budget-fork" data-kind="flow-chart" data-title="预算不足怎么分叉：小段先试容差，大的继续作为单独段"></figure>
