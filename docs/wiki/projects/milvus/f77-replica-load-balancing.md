---
project: milvus
feature: replica-load-balancing
title: ReplicaManager：副本、资源组与节点负载
page_type: feature
schema_version: 2
refs:
  - path: internal/querycoordv2/meta/replica_manager.go
    symbols: [ReplicaManager, Spawn, SpawnWithReplicaConfig, Get, GetByCollection, GetByNode, GetByResourceGroup]
  - path: internal/querycoordv2/meta/replica.go
    symbols: [Replica]
  - path: internal/querycoordv2/meta/target_manager.go
    symbols: [TargetManager, CanSegmentBeMoved]
  - path: internal/views/coord/balancer/balancer.go
    symbols: [Balancer, DefaultBalancer, NewDefaultBalancer, Reconcile, apply]
  - path: internal/views/coord/balancer/layout.go
    symbols: [prepareLayouts, buildReplicaLayout, assignLayoutNodes]
  - path: internal/views/coord/balancer/classify.go
    symbols: [classifyShard, actionMust, actionMayOptimize, actionRelease]
  - path: internal/views/coord/balancer/policy_impl.go
    symbols: [DefaultBalancePolicy, Plan, initialProjectedRows]
  - path: internal/views/coord/balancer/allocate.go
    symbols: [allocate, allocationResult, materialize]
  - path: internal/views/coord/balancer/api/config.go
    symbols: [BalanceNode, BalanceConfig, DefaultBalanceConfig, Valid]
  - path: internal/views/coord/balancer/scoring.go
    symbols: [placementScore, energy, bandPenalty, preferredFanout, allocationContext, score, tryMoves, migrationCost, reusableResources]
---

# ReplicaManager：副本、资源组与节点负载

## 先讲个场景

某集合原来放在两台查询节点上。业务读得忙，于是增加一个副本，资源组里也多了新机器。用户可能希望“都切到空的那台”，但服务单位变多、某个节点上段较多、某段的资源还存在时没清理，是三个不同问题。若把副本数直接改成目标节点数，或者让两台高负载节点互换指数级多个沙袋，就会破坏副本的服务职责，也不可能让迁移瞬间完成。若调低门槛见一点差额就迁，负载几秒前刚算完，下一轮却又来回搬同一份东西。

本页以最新源码中的查询视图平衡器为主，同时回看 `ReplicaManager` 负责的组织与资源归属。读者要把“应有多少副本、有权使用哪些节点”“分片和段应放在哪个节点”“节点实际已经加载了什么”三个问题分开。实际放置仍会受查询服务能力、目标版本和未来反馈约束；下面给出的示意图是决策关系，不是性能基准或默认配置的百分数曲线。

## 一句话职责

`ReplicaManager` 管理集合的资源组、副本与节点之间关系，新视图平衡器在合法副本和候选节点的约束下，用分片、段、资源组的分布信息生成放置方案；其策略同时计分负载、集中度、扇出和迁移成本，执行之后再由观察更新负载。

<figure class="wiki-viz" data-viz="milvus-replica-load-balancing-constraints" data-kind="matrix-grid" data-title="资源组与节点条件决定放置候选"></figure>

## 机制是什么

### 副本管理保存组织，配置需求保存版本

旧路径中，`Replica` 含有成员节点和只读、可用等角色集合，以及资源组、加载优先级等。`ReplicaManager.Spawn` 与 `SpawnWithReplicaConfig` 创建或安排副本，`GetByCollection`、`GetByNode`、`GetByResourceGroup` 从不同维度查回同一批职责。新视图实现也用带版本的投入配置描述集合希望有哪些副本，用规划结果保存每副本的归属和候选节点。其背后的“多少份服务、用哪个资源组”是约束，不该用实际加载失败或已经有一个节点在线来替代。

副本的目标节点分配需要先具备可用的节点资源。源码在资源组节点尚未满足要求时可以暂缓首次分配，首次成功后条件清除；资源组不足也会报出不能服务。新视图布局会结合先前的归属、节点覆盖资源和候选列表来构建，而不把空节点列表当作合法全量放置。这是约束先于均衡的第一层：没有合格节点，再小的负载差也不能变成可行方案。

### 为什么不同集合会争夺同一张负载表

资源组把节点划入可服务范围，但不等于节点只能承载一个集合。多个集合和多个分片可能共享节点，布局若每次只看本集合段数，就会把所有负载叠加到同一个“看似空”的节点。源码的 `BalanceNode` 既有单集合规划规模，又有按工作节点汇总的正在服务、目标选择和准备中规模，规划器内部还保留私有占用表记录本批处理导致的变化。全局与局部的数据层次决定能否看到这种跨集合竞争。

“在准备中”也不能读成将来已验证会成功。准备中的结果占用可能影响计划，但并不等于已经可以从源侧无条件释放；下一批需要知道任务成功、失败、被替代还是仍有引用。因此计算既要考虑已有服务，又要谨慎地把新候选纳入投影，否则容易把同一台机器的容量在多个任务中重复花掉。

### 分片而非孤立段的规划单位

规划器先将受变化影响的分片分类：新增、需要重建、资源组或模式变更常是需要新视图的强制性条件；目标已基本合法却还有更优排列时，可以进入可选优化；已经取消的副本需要排出视图。`DefaultBalancePolicy.Plan` 先准备布局，再对候选分片调用分配。分类保证不能因为优化关闭就跳过必须加载的服务，也防止对本来应释放的分片继续花算力追求更好分布。

新视图以分片视图携带段数据、物理大小、数据版本、副本与查询资源等信息。`allocate` 从 `ShardDataView.SegmentsBySize` 开始，先过滤不在加载目标中的分区，再留意某些正在恢复该发布的保留分片需要保持既有视图中的段。优先保留原节点上仍然合法的段，以避免没有收益地让所有节点重载。这一环节说明放置计划不只是计算谁最空，还要尽量保住兼容的可复用资源与可见性边界。

### 放哪不是单一的一维百分数

`BalanceNode.Alive`、`Stopping` 与资源组属于是否能提供服务的事实；`UpLogicalSize`、`TargetLogicalSize`、`PendingLogicalSize` 是不同生命周期的容量证据。规划中的 `placementScore` 分开描述资源组的总体分布、局部集中度和扇出代价。`energy` 将权重施于相应部分，`bandPenalty` 在距平均值超过容差后才施罚；`concentrationPenalty` 关注某节点上分片或集合资源的超限部分；扇出还会考虑一个段被打开到多少服务节点是否合理。

所以“节点上段数一样多”不保证负载一样，一个段很大就比数个微小段需要更多读取与内存；“使用的机器一样多”不保证段分散力合适，集中阈值与搜索扇出产生不同开销。这些指标也没有被压成一个线性。一个、对所有数据库普适的真理，用户可读常量只是这个实现给出的默认配置。实际逻辑资源量由段视图和工程选择决定，页面不把它们直接改写为任意硬件的内存字节数。

### 阈值是带宽和最小增益，不只是少搬几回

源码默认配置 `DefaultBalanceConfig` 同时给出资源组总带宽的绝对和相对容差，以及 `MinScoreGain`、`MoveCostPerUnit` 和 `LoadCostPerUnit`。容差内负载不产生主要不均衡惩罚项；超过后才按盈余距离增长。可选的复合调整只有在能量改善超过最小收益且扣除迁移成本之后仍值得时才接受。因此很可能出现差距肉眼可见但不搬的情况：它在容差内，或变更省下 unsatisfied 惩罚不足以支付建立新加载的成本。

所谓“迟滞”不能说成完整控制器每次都必须等历史窗口。源码实际给出的是奖励门槛、成本估计、容差带和受保护的复用证据。迁移是耗资源的操作，多搬一次源侧仍可能等待清理；如果一次小改善反而把候选推到别的持续加载中，会更乱。这些是代码能验证的克制，不是用曲线拟合出来的经验值。

## 数据结构长什么样

### BalanceNode 与 BalanceConfig

`BalanceNode` 包括 `NodeID`、`Alive`、`Stopping`、`ResourceGroup`，以及 `UpLogicalSize`、`TargetLogicalSize`、`PendingLogicalSize`。前一项适合整体健康过滤，后三项分别从已服务、本批选择和正在准备的不同视角估计占用。规划先读取状态，再从选定节点扣旧分布、加新投影，不能在候选过程中直接改真实节点报告。

`BalanceConfig` 是可刷新的一套评分参数，包括 `ReconcileInterval`、`ShardBatchSize`、`OptimizationEnabled`、`MinScoreGain`、`ResourceGroupRelativeTolerance`、`ResourceGroupAbsoluteTolerance`、集中度权重与容差、`FanoutWeight`、`FanoutHysteresis`、`MoveCostPerUnit`、`LoadCostPerUnit` 和 `TargetLogicalSizePerNode`。`Valid` 拒绝非有限、负值、权重和为零、容差不合适或非正的批量与切分参数，保护上一个有效配置。所有阈值必须按此版本的使用方式理解，并非只是开关“均衡开不开”。

### ReplicaLayout 与分片的工作对象

布局以 `balancercache.ReplicaLayout` 组织副本、候选节点、`Owners` 和 `Targets`，由构建和节点分配函数调整。它有节点归属和每个副本的目标节点列表两级；节点数少于请求副本数等情况下，不能靠给同一节点重复写几个副本 ID 就宣布责任数量齐全。`ReplicaServing` 等函数还判断提供服务的资格；供公平计算的图有资源组、容量和复用限制，而不是所有机器随便连线即可。

在策略分配时，`allocationContext` 保留基础资源投影、每个节点分片逻辑量、总数和 `opened` 等规划证状，同时记录节点资格与复用候选。`SegmentDataView` 给出每个段的大小和所在分片信息，`ShardDataView` 给出集合与副本范围，`allocationResult` 保存 assignments 和 rowsByNode。前者说明每段放哪，后者累计投影给其他分片，防止批次中连续选值重复挤到同一张负载表。

### 已发布视图与结果不是同一对象

规划结果可以物化为带 `Assignments`、加载配置版本、分片数据和准备优先级的 `QueryViewAtCoordBuilder`，它表达未来工作与目标；真正可返回的版本依赖后续准备、反馈、发布与运行服务视图。节点本地的加载进度和已加载索引仍属于执行事实。所以同一份计划在不同阶段看起来不同：已保存候选、已发布工作视图、节点加载中、查询路径就绪，不是四个重复的名称。`allocationResult` 中的 assignments 是这一批建议，rowsByNode 是仅供后续计算用的估计，它们不能替代节点报告的服务规模。即使计划对象被保存，也不足以证明所有工作已经执行完毕；读取者应按它所属的版本和阶段解释。

## 怎么实现的

### 从副本到位：先理解角色与选择限制

`ReplicaManager.Spawn` 的签名接受集合和按资源组计数的副本数；`SpawnWithReplicaConfig` 使用配置生成副本。创建过程中还会处理资源组节点、可用集合、复制要求与旧归属。某节点的资源和它能否承担目标角色相关，不是看到 Health 为完好就默认可搬入普通段。只读节点可能供读但不再增加新段，增长段等特定角色可能有不同归属；因此不要把 `GetByNode` 中出现的每个节点都交给统一的均衡入场函数。

副本梳理完成之后还需要布局转换。`prepareLayouts` 把受变化影响集合中的副本按资源组分组，为每组查候选节点并和上次布局比较。节点成员、副本数量或集合所属资源组变化都可能要求重建；仅变化某个段时未必重建全部，但被选作目标布局会继续为后续分片提供 `TargetNodes`。在变化面扩大且超预算时，代码记录需要下一轮扫描的集合或分片，而不是悄悄跳过永久不再处理。

### 选节点不能只从作业出发

`buildReplicaLayout` 与 `assignLayoutNodes` 以覆盖资源和归属为基础决定目标列表。它先保持先前关系，必要时转移归属或找尚未归属的节点；然后在候选边内考察节点已有资源被多少份相关服务共享，避免每加一个“最先空”的节点却让所有副本重载相同大数据。`reusableResources` 只承认确认过且仍受保护、资源定义兼容的加载，兼容性未确认并不能算已经省下加载量。

分配也有边数和资源量的计算预算；大尺寸实例会先进入较便宜但保守的候选策略以保留规划可行性。最后目标列表仍代表方案，不是新配置生效后每台机器已经收到请求。这层的结果决定某分片优化能从哪些节点间选，进入下一层仅作候选约束，而不是把目标列表写死成只能原地不动。

### 分类决定分布问题的性质

`classifyShard` 先识别删去的副本、非法或缺失的分配、新配置或数据变化。`actionRelease` 和 `actionMust` 是独立路径，不能作为普通优化不小心跳过；若只是仍可服务、有优化空间，才使用 `actionMayOptimize`。`Plan` 只有优化启用且未处于延迟优化/预算状态时才会把可优化分片加入候选。`actionMust` 在优化关闭时仍须推进，体现了合法服务与成本优化不同等级。

`Plan` 接收的是受影响分片及只读规划上下文。它跳过正在变化的数据版本分片并记录所需重试，防止老师刚拿到旧版数据时发布更新的错误目标。对于强制候选，要生成物化的待处理计划，避免当前已服务版本被无条件倒退。可选候选若算完仍发现 assignments 未变，不浪费处理名额，也不把占用加到投影中。这份流程的关键远不止“挑一台机器”，而是知道此次为什么计算、哪份视图有权限推进。

### 分配开始于保留原位置

`allocate` 为每分片建立规划上下文，读取当前 segment-to-node 映射和候选节点；首先将仍然处于合格节点上的旧段照原位置登记。这一步供新段填位时计入基础容量，同时保留可复用的原资源。之后对还未放置的段遍历符合资格的节点，计算把段放入其中带来的增益和罚项，采用当前得分最好的候选。`optional` 模式遇到缺数据、缺副本或无合适节点等不满足先调整条件时返回空，由上层保留状态；普通“随便放”不等于可忽略准入失败。

在批量中，分配器并非把真实过去的分布重新加一遍无限制地看。`Plan` 先通过 `initialProjectedRows` 得到基础，针对一个分片减去当前占用，再把结果加入下一分片投影。若是释放、迁移失败或数据版本尚未兼容，后续会恢复或留作重试，不让虚假的减少使下一份计划误以为资源无限。`acceptRows` 改的是规划侧本地投影，公布方案才物化，而实际系统还是由真实加载推进。

### 逐步试放与复合动作有不同条件

`newAllocationContext` 计算平均量、允许偏差、分片的集中线与集合集中负担，也确定 `fanout` 目标。`nodeScore` 根据加段后的节点总量产出总体组不均衡和局部集中度罚项；`evaluate` 仅按变化节点计算边际差，适合反复试放一个个段。`optimize` 有条件地尝试把多个相关段一起搬走、收回某些空闲节点，也试单段改善。单段收益常数上界用来在不可能赚回门槛时提前停止，不是每段死板排序的静态表格。

`tryMoves` 计算改变后总分是否超过 `MinScoreGain` 并满足限制，可执行多个测试式改变；若更大的改善依赖同时搬完一组，只对一个段试移未必能发现，所以成组与单段试探不同。它并不列出所有组合求全局最佳；每次变更放在当前候选分配上评估，再接续下一次。这样处理的是有界局部搜索与可复用性约束，不能断言通过了某条启发式规则就是整个集群目标函数最优解。

### 真正采纳前还要扣非性能成本

`migrationCost` 对未处于原节点的段合计开销：原本有加载位置但改了节点时估计移动量，若目标没有可复用资源再付出加载成本。这个估算与惩罚改善一起决定可优化候选是否可采纳：按 `MinScoreGain` 筛掉太小收益，另外在回滚判断中扣除迁移开销。根函数 `allocate` 保存原位置，在优化后比较结果，若不值得便重置旧分配与本地记录。

这一比较既看到“均衡可能更好”，也看到“这次从哪儿搬以及要不要重新加载”。尚未完全确认的资源不能按已经缓存算节省；失败或新副本仍占用资源会改变未来投影。读者因此在曲线或图中看到的不只是差距，还有如何接近下一轮可见改进的边界。流量峰值、系统负载非线性增长未必按这个惩罚公式变化，分数不是用户感知查询延迟的绝对预测。

### 布署之间有反馈与批次边界

`DefaultBalancer.Reconcile` 读取当前缓存、构建上下文，调用策略生成 `BalancePlan` 再交给 `apply`。`apply` 提交候选和释放信息，操作包括发布新的协调视图或准备条件，成功后仍需观察工作推进。计划报错或部分失败都要纳入下一轮。配置中的批大小与间隔限制一个周期多少工作，并不意味着每个节点已经在这次周期内变为相等。

`Balancer.Trigger` 唤醒不直接代替规划。`DefaultBalancePolicy` 的反馈读取器与计划失败、资源准备信息可改变下一批是否值得优化；当已经出现新加载时，规划需从汇总的选定/准备工作重新估计值而非继续相信最初模板。观察、规划与任务准备始终分开，这也不是把最终全局平衡作为一种单步同步事务。

## 一次操作里数据怎么变

先看一个前段合法，但新增副本在资源组里还没有足够节点的例子。集合要求正值副本数，`ReplicaManager` 和投入配置记录服务意图；资源组通知或候选节点观察可能暂时为空。布局准备时能输出的目标列表不足，`allocationKind` 会保留必须重建的分类，或提交重试。实际节点数和节点容量决定是否可执行，以前成功加载过那台地址不代表此刻仍然合法。用户不能把暂时无节点理解成这个集合的需求被取掉。

当所需节点都可用，布局按集合副本、节点列表、既有归属与资源覆盖生成目标范围；节点只进入适配的副本，资源组的节点并不自动均属于全部副本。分配器读取分片旧分布、资源大小和合格节点，把原有且合规的段先放置在原处。新的段或失去原位置的段则试放到每一个合法节点，违法的目标不进入试算。每试一次只把本地投影计入规划占用，不立即对真实集群下发加载。

整个分片处理完毕后，计划把段 ID、分区和 manifest 信息装成协调视图，并记录固定加载配置版本。可选的放置还要通过分数和成本比较，不能达到门槛的改动不发布。若同一批另一个分片在下一轮派发，看到的本地占用包含先前分片已经安排的计划量；一个在推进中的迁移尚未释放源节点，后续就得避免重复给同一块内存额度。

提交后观察并非自动成功。执行者完成真实加载、视图反馈变成可用后再计入新的稳定输入；若加载慢或失败，负载估计将保留不同生命阶段，或由重试路径再处理。较差的旧节点暂有数据时也不应立即清掉，要先保证新的副本和查询路径能提供数据。因此“已经算出目标”“发布了准备”“可以释放”依次推进，而不是一次均衡调度原子地切换所有节点。

<figure class="wiki-viz" data-viz="milvus-replica-load-balancing-thresholds" data-kind="curve-plot" data-title="负载差、迁移成本与门槛的权衡"></figure>

<figure class="wiki-viz" data-viz="milvus-replica-load-balancing-plan" data-kind="step-machine" data-title="放置计算试放、计分再到提交"></figure>

## 关键取舍

**优先让布局与分配满足硬条件，再优化代价。** 资源组、合法节点、数据一致和配置版本不合格时，分片仍有自己的强制动作；不会为了几台更空的机器放弃服务要求。要求的副本或新区可能暂时没有节点，系统不能不报错就少做一份。

**负载衡量多个量，而非只看段数量。** 逻辑量、集中度、扇出和复用成本各覆盖方面，权重与容差能适应不同需求。但代价是调参有交互，某个分数升高不能简单说成整体延迟即将同比增长；需要结合具体视图与使用场景解释。

**成本估算保护已有工作，避免小改善造成连续重载。** 保原位置、确认可复用资源、扣除迁移加载成本有助于减少无谓操作。代价是合法但不完美的分布会持续存在，也不是完整最优；一些需要同时多段变动才能发现，粗暴扩大批量和贪心次数又可能超过规划开销。

**批次和已发布版本的异步推进。** 能在动态集群上增量求解并应对失败、元数据变化，但是学习效应需要时间，部分方案需要等别人先完成或通过重试才成立。用户看到差距比理论允许值高，应检查任务与反馈，不该只修正分数期望。

## 边界与常见误解

**“副本数增加就意味着每台节点上的负载平均。”** 副本表达独立的服务责任，节点落在资源组内且角色合适；新增资源会改变可行布局，不保证瞬间每节点等量。分片可能因内存、扇出或业务约束没法无限分散。

**“有多台健康节点就能把每个段随便搬。”** 适配角色、集合副本权限、数据和资源准备均限制候选。只读节点未必能承担普通加载，连接或资源不兼容会取消可复用资格。

**“所有迁移都按漂移阈值累计一段时间才决定。”** 当前源码可以看到容差带、最小分数收益、成本与反馈窗口等机制；不是所有路径只有单一时间门限。时间间隔是重新协调和分片观察的一部分，不是保证搬动后一定停留同样长的规则。

**“算法用局部试放，所以全局收敛必然成立。”** 局部试放与复合调整可能在有限情形下突破，但策略本身有预算、反馈和失败，不保证每个真实集群达到理论最优或永久稳定。图示是教学示意，不是任何安装的实测输出，不能当作运维承诺。

## 源码落点

| 文件 | 符号 | 作用 |
|---|---|---|
| `internal/querycoordv2/meta/replica_manager.go` | `ReplicaManager`、`Spawn`、`SpawnWithReplicaConfig` | 副本与资源组织 |
| `internal/views/coord/balancer/layout.go` | `prepareLayouts`、`buildReplicaLayout`、`assignLayoutNodes` | 由副本和资源候选构建布局 |
| `internal/views/coord/balancer/policy_impl.go` | `DefaultBalancePolicy`、`Plan` | 分类、批处理与投影占用 |
| `internal/views/coord/balancer/classify.go` | `classifyShard` | 强制变更、可选优化与发布的分类 |
| `internal/views/coord/balancer/allocate.go` | `allocate`、`materialize` | 保留原段、试放与视图物化 |
| `internal/views/coord/balancer/scoring.go` | `bandPenalty`、`tryMoves`、`migrationCost` | 评分、复合动作与迁移成本 |
| `internal/views/coord/balancer/api/config.go` | `BalanceNode`、`BalanceConfig` | 负载观察与配置参数 |

## 参考

- [Milvus 源码：replica_manager.go](https://github.com/milvus-io/milvus/blob/master/internal/querycoordv2/meta/replica_manager.go)
- [Milvus 源码：balancer/allocate.go](https://github.com/milvus-io/milvus/blob/master/internal/views/coord/balancer/allocate.go)
- [Milvus 源码：balancer/scoring.go](https://github.com/milvus-io/milvus/blob/master/internal/views/coord/balancer/scoring.go)
- [Milvus 源码：balancer/api/config.go](https://github.com/milvus-io/milvus/blob/master/internal/views/coord/balancer/api/config.go)

## 与主核 / AI 的关系

- **复制服务和均衡工作分开。** 跨节点复制检索索引时，资源组先限制候选，分片或分区的分布再影响成本；不能只以机器剩余内存选择。主核可为增量索引保留类似的两级模型。
- **计价放置不是免费算法。** 延迟和加载消耗会在在线切换时产生，最小增益和可复用证据可减少抖动。AI 检索放索引副本时尤其应避免把冷加载误记成资源已经存在于内存。
- **只承诺可验证策略而不夸大理论界限。** 分片分类、单步试验和批处理投影是实用折中。主核实现均衡可以用类似手段，但要明确每次用哪个版本来估计、谁负责成功回报，以及失败的结果如何重新计算。