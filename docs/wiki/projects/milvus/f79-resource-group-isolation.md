---
project: milvus
feature: resource-group-isolation
title: ResourceGroup：节点池、请求下限与转移关系
page_type: feature
schema_version: 2
refs:
  - path: internal/querycoordv2/meta/resource_group.go
    symbols: [ResourceGroup, NewResourceGroupConfig, NewResourceGroupFromMeta, GetCapacity, GetNodes, NodeNum, MissingNumOfNodes, RedundantNumOfNodes, ReachLimitNumOfNodes, OversizedNumOfNodes, MeetRequirement]
  - path: internal/querycoordv2/meta/resource_manager.go
    symbols: [ResourceManager, Recover, validateResourceGroupConfig, HandleNodeUp, HandleNodeDown, assignIncomingNode, mustSelectAssignIncomingNodeTargetRG, transferNode, AutoRecoverResourceGroup, recoverMissingNodeRG, recoverRedundantNodeRG, selectNodeForMissingRecover, selectNodeForRedundantRecover, validateResourceGroupIsDeletable, RegisterResourceGroupListener]
  - path: internal/querycoordv2/meta/replica_manager.go
    symbols: [Spawn, RecoverNodesInCollection, validateResourceGroups, buildSQNodeAssignmentHelpers]
  - path: internal/querycoordv2/meta/replica_manager_helper.go
    symbols: [collectionAssignmentHelper, updateIncomingNodesAndExpectedNode, updateExpectedNodeCountForReplicas]
  - path: internal/querycoordv2/meta/replica.go
    symbols: [GetResourceGroup, GetNodes, NeedWaitRGReady]
  - path: internal/querycoordv2/observers/resource_observer.go
    symbols: [checkAndRecoverResourceGroup]
  - path: internal/querycoordv2/ddl_callbacks_alter_resource_group.go
    symbols: [broadcastCreateResourceGroup, broadcastUpdateResourceGroups, broadcastTransferNode]
  - path: internal/views/coord/balancer/planning_context.go
    symbols: [CandidateNodes]
  - path: internal/views/coord/balancer/scoring.go
    symbols: [newAllocationContext, allocationContext, nodeScore, allocate]
  - path: internal/views/coord/balancer/classify.go
    symbols: [eligibleShardNode]
---

# ResourceGroup：节点池、请求下限与转移关系

## 先讲个场景

某个检索业务希望新增节点、扩几份副本时，不被另一业务的冷数据加载拖住。它把节点分进专门签名的资源组，再把副本的 `resourceGroup` 指向该组。另一业务看到的是同样的集合和向量，却在另一份节点库存上完成加载。资源组解决的是资源环境；它并不是每条数据的租户外键。若两组被告知能相互转节点，或流式查询节点仍在旧版本的扁平模式里，这种边界就会改变。

用完一个组准备的备用节点，是自动让一个组借走吗？源码里的转移、优先级与模式开关给出分层答案。先看池子是否够用，再看它的下限与上限，最后看谁允许转给谁；一个组合法不等于集群任何组都合法。回到示例，若加载配置仍在改、上游有另一个集合的请求，不能只问此刻最空的一台在哪里。本地负载规划比较的是目标组内的资源资格和目标负载。若想先借到闲人，须先改变组配置允许条件，再等待转移和历史工作处理完成；如果只是压低了负载阈值，不会扩大准入组。

实际交付还会经过两个时间：配置和节点账本先发生变化，服务视图与加载随后到达。源码能回答当前一组为何比另一组忙、何时允许为恢复出借节点，却不能替用户把普通组变成自动共享的全局算力池。

<figure class="wiki-viz" data-viz="milvus-resource-group-isolation-pools" data-kind="arch-layers" data-title="资源组选择节点；组内多副本共享池，但每份服务仍要有自己的节点"></figure>

## 一句话职责

`ResourceGroup` 记录组名、节点集合和 `rgpb.ResourceGroupConfig`；`ResourceManager` 管组的索引、节点入组出组、约束恢复与通知；`ReplicaManager` 把集合的每份副本归到一个组并分配节点。新的规划路径还需检查副本组、候选节点组与存活状态，因此“组里有人”不直接等于“这个副本能放段”。

## 机制是什么

### 组是资源边界，副本是服务边界

一个副本的 `Replica` 有 `ResourceGroup` 名称，节点可列为读写或只读。同组的多个副本竞争同一批节点来分散 RPC 和加载角色，不代表各自拥有独立节点池。资源组也可以包含只服务别的集合的节点，因此按组选人时不是把该组机器全部分给某个副本。恢复、布局和规划都先识别二者，再决定某一份服务的候选。

同理，用户端可以选组建副本，也可以通过加载配置决定组。数据库、集合或分区属于对象范围，资源组属于节点范围。集合、副本和节点池分别类比库内对象、检索需求与计算环境。哪些组需授权或是否可借用节点，与对象自身的导入、查询和权限模型分开回答。用租户做组标签之前，还要检查多租户共享集合、流式嵌入节点等边界。

### 请求数、上限和实际节点数不是同一个量

`rgpb.ResourceGroupConfig` 的 `Requests.NodeNum` 是请求的节点目标，`Limits.NodeNum` 是容量上限。创建新配置时，函数同时建立 `TransferFrom`、`TransferTo` 空数组。`MissingNumOfNodes` 是请求值大过当前基数的缺口；`OversizedNumOfNodes` 是超过请求的节点，还会把不符合过滤器的脏节点加进去。`ReachLimitNumOfNodes` 是从当前数到上限的余位，`RedundantNumOfNodes` 是超上限与脏节点的合计。它们给恢复器提供两种不同的压力信号。

请求并非一上来就必须在线的承诺；容量上限也不是一个实施内存或 CPU 配额的字段。在这段结构里两个字段都是 `NodeNum`。节点上的内存由查询资源规划、实际分配和反馈控制，子系统也能按组计汇总；本页的超额不表示已按字节计费或租户查询就此全被拒绝。分配器内的 `bandPenalty` 是均衡软代价，不是 `NodeNum` 的硬边界。

### 组有共享的容量，也有自己的遗留兼容语义

`NewResourceGroupFromMeta` 在没有新配置时，从旧容量构造。默认组是特例：请求为 0，允许保留至 `defaultResourceGroupCapacity`，它的 `GetCapacity` 也固定返回这一容量，而不简单返回请求值。别的旧组通常把旧容量恢复为请求和上限。默认组允许承接未被特定资源组接纳的节点，因此在判断“组间不共享”时，必须读成员与组配置；不能只把组名当成互斥的租户标签。

`GetNodes` 对普通组还会应用节点标签过滤器。真正的 `AcceptNode` 先拒绝不存在或声明了别组的节点，默认组则直接接纳仍存在的节点。组路由要检查兼容性，物理节点不太可能仅凭健康注册就进入所有候选池。全量集合的清理逻辑走 `GetAllNodes`，能发现即便过滤后看不见的成员，这使改标签后也能清理旧索引。

## 数据结构长什么样

在 `ResourceManager` 内部，`groups map[string]*ResourceGroup` 是按组名查的主索引，`nodeIDMap map[int64]string` 是节点归属的反向索引；`incomingNode` 是暂未归好组的新来者集合。这里没有为每个业务按 CPU 使用量建一张运行账单，而是用入组关系向规划与状态判断提供依据。`catalog` 保存组元信息，`nodeMgr` 提供节点状态与标签；两者对象、数据更新周期相异。组自身的 `nodes` 用去重集合表示，副本读取时再分读写、只读和流式节点角色。

复本分配的 helper 不是第二套持久数据库表。`collectionAssignmentHelper` 把集合的多个副本按组拆开；角色资格和已保存的请求同样重要。`rgpb.ResourceGroupConfig` 不把副本数写进资源组，副本配置中单独记录组名。一次组内建两份副本，可能把申请的总服务权重分给相同的节点；但每份副本应满足自己的服务要求。组里的零散空闲只存在于恢复器维护的 helper 中；处理一个副本时占用掉的人数从 `incomingNodes` 移出，后续副本就不能复用这个余额。组池资源可共享并不等于同一段可只放一次就满足两份副本。

`replicasInSameRGAssignmentHelper` 保存组中可用节点和未使用节点，再按预期给每一份服务一个 `expectedNodeCount`。合并集合级比较时，它会追踪节点是否仍被本集合适用于另一组，避免一个已经消费的地址再算一次空闲。副本有可恢复的旧节点时，恢复不必先把全部读状态立刻转成写角色；没有角色可复用的节点才去取空闲库存。这个 helper 是已经取得的组名单后的临时分配簿，不是 ResourceGroup 本身的第二个 `nodes` 列表。遇到一个已经超请求的组就能挑出若干会员，但这也不直接授权另一个组接纳它们，仍需 `AcceptNode` 和恢复转移。

新来的节点若指定了组，`createResourceGroupIfNotExists` 会为该组建立默认 `Requests=0`、`Limits=defaultResourceGroupCapacity` 的配置。普通未指定的新节点则优先给缺口最多、且接受它的组，其次是最有余位、且接受它的组，最后才落到默认组。该顺序试图消化请求与余量，不代表可以选择任意组的标准；“最后默认”也不表示自动解决方案已经把节点转给了正在等待更高请求的每个组。

## 怎么实现的

### 创建与修改在广播确认后落账

`broadcastCreateResourceGroup` 与 `broadcastUpdateResourceGroups` 使用 `StartUnreplicableBroadcastWithResourceKeys` 和独占的 `NewExclusiveClusterResourceKey`。注释说明资源组描述本集群节点，所有复制角色都应演化，但元数据本身不走业务数据复制。先生成带 `ResourceGroupConfigs` 的 `AlterResourceGroupMessageBuilderV2`，ack 回调转给 `AlterResourceGroups`。因广播语义不等于业务集合的复制就绪，这两类元数据也需要与业务逻辑的分层边界分清。

`updateResourceGroups` 先检查配置，再以 copy-on-write 方式构造变更新组；写 catalog 成功才替换内存映射和更新导出。catalog 失败会返回不可用，不要先对外宣告成功。写成功后触发 `rgChangedNotifier`，通知观察者重新审资源关系。配置下发与节点直达另一组之间仍隔着恢复步骤：仅改组的目标并不直接给 Node 下发搬段 RPC。

### 配置验证先挡住无意义状态

`validateResourceGroupConfig` 要求同时有请求和上限，两值不能为负，且上限不小于请求。`TransferFrom`、`TransferTo` 不能指向自己，不能指向不存在的组。除了这些基础不变量，名册还有数量上限，创建同名同配置可与幂等处理，而不同配置不能悄悄覆盖。删除前必须去掉转移引用，把上限清零，确认已无指定该组的物理节点；不能仅凭没装业务集合就认为有资格删默认组或删仍在被引用的组。

### 转移是两次角色变化，同一节点只该落在一组

`transferNode` 发现目标组不存在先报错。节点已在同组时是幂等空操作；从旧组到新组时，源组副本写操作中是 `UnassignNode`，目标组写操作中是 `AssignNode`。函数把修改的两份元信息一起经 `SaveResourceGroup` 保存，成功后再更新内存并唤醒监听者。`nodeIDMap` 的更新和物理成员列表一致，使反查归属不会拿着两条相反结果；清单恢复时也会检查已持久化的每组节点是否重复。

入组的 `HandleNodeUp` 过滤流式节点嵌入查询节点和正在停止的节点，将其记入 incoming 再尝试分派。成功后从 incoming 去除；分配失败后还能在观察器轮询 `AssignPendingIncomingNode` 时重试。`HandleNodeDown` 调 `unassignNode` 并通知变化。停机关心的清理在 `CheckNodesInResourceGroup` 对全量物理节点枚举，因此标签过滤不藏掉停机地址；即使某个入组暂时不可用，它的旧归属也不应永久留在用于规划的名册上。

### 缺口和冗余用不同的来源优先级

`selectNodeForMissingRecover` 只从有超过请求节点量的组挑源，源组规模超过 1000000 的冗余值优先；对于目标显式有 `TransferFrom` 的来源，会用大权重提升超出请求节点数的优先级。`selectNodeForRG` 先寻找脏节点，其次超过请求的正常节点。被选源可能愿意多给一个，不代表欠节点组就自动取得它：组过滤、接受条件、角色恢复和物理释放路径仍须执行。`transferNode` 再写清单，组元数据的变化先走完。

`selectNodeForRedundantRecover` 在目标侧优先看缺口，再根据源组 `HasTo` 的关系提升接近上限者的优先级，源超过上限或存在脏节点时也要排出。`AutoRecoverResourceGroup` 先补缺口再清冗余；若需要转移却无合法目标，“all resource group reach limits” 等错误可留到日志，不应改写为迁移已完成。转移可改变同一组的角色准备结果；它不会直接更新集合的旧容量估算，副本恢复还需消费更新后的组。

### 观察器按触发与超时检查，不会盲目重启整组

`ResourceObserver.schedule` 监听资源组版本，也受时间限制唤醒；`checkAndRecoverResourceGroup` 先派发未完成 incoming，再遍历资源组调用 `MeetRequirement`。只有在启用自动恢复后才对缺或超的组执行 AutoRecover。名称排序影响新节点的分配次序，但承担主判断的是当前请求、上限与可用节点，不是固定某一台机器。日志里的提醒也不会替代配置校验。

更新后处理同样不是单向清理：节点集合稳定、标签匹配、名额足时才无动作。脏节点的处理可能先移出，再以合法节点补位；`MeetRequirement` 错误报告要核对它判的是请求缺口还是上限以外，源码里有错误文本沿用了 `Requests.NodeNum` 的情况，因此排错应看判定分支而非只比较整句。资源组不会自动扩大本身的上限来容纳等待副本。

### 副本恢复要公平共用同组节点

`ReplicaManager` 的 `RecoverNodesInCollection` 按资源组复用节点集合，先验证组间没有重复的物理节点，再把集合内各副本的旧角色转配。`replicasInSameRGAssignmentHelper.updateExpectedNodeCountForReplicas` 用可用节点数除副本数量，余数分别多给一份，避免一个副本先吃掉全组节点。顺序先参考可恢复、已有分配，再作确定性排序，使空闲人员够时减少无谓角色切换。它是在组内的分组配额；没有按请求发给组外或扩充当前组的份额。

聚合 helper 的更新还有跨组边界：即使某个组里有表面空闲节点，只要同集合的另一组副本还在使用它，就从可新领的池中扣除。这防止恢复时同一个地址被两份同集合需求同时算作新获得。组内再来分配时，不能简单用大小除数量后不看已经绑定的角色；对于尚未用到的点才取进来。已有排布未坏时，状态持续有效与恢复的正常行为，都要按数据路径和转换保证解释。

`NeedWaitRGReady` 是另一层条件：具有等待标记的新副本尚未拿首节点时，组仍有请求缺口则跳过节点恢复；到超时或满足后恢复入选路径并清除标记。它避免回升副本时输在一半节点就过早加载。这里等待与资源组请求数有关，而服务完成还取决于数据与视图；不要把等待判定当成已加载的完成状态。

### 服务类型不同，资源组交接不能套一个开关

流式查询节点的节点群与组形成单独分配表。`buildSQNodeAssignmentHelpers` 在旧节点不带组标签的滚动升级中，允许未覆盖副本共享默认旧池，覆盖的副本仍保隔离；新严格模式则拒绝未覆盖副本的分配。缺少覆盖且严格关闭、也没有默认旧池时，会退回所有节点一起分配，以免重复使用同一节点。这个扁平兼容路径只在对应条件下发生，不是普通查询节点永远组间借用。对数据节点或查询节点，`ReplicaManager` 这一部分的恢复规则也有角色范围。

### 规划器把同组条件放到候选和打分两处

当前规划路径 `planningContext.CandidateNodes` 从组缓存拿成员，再筛节点的 `ResourceGroup`、`Alive` 和 `Stopping`。`layout` 为出现副本的组取候选节点，组内排序并分配预期份额；布局准备的结果进入每组副本的 `Targets`。这一步不采访外组机器的余额来顶替实际缺员。

深入分量放置，`newAllocationContext` 再以 `TargetNodes` 为边界检查节点是否与副本同组、存活且未停止，形成 `ctx.nodes`；评测或试放只在这批候选内。`nodeScore` 的全局带惩罚用该组的 `Demand` 除以组候选数作为均值，加容差后比较资源压力，不是要求所有资源组绝对相等。`allocate` 即使能选到一个人在另一个组而且更空的节点，也不会把它加入候选。规则先后在组约束和均衡之间表明，隔离是资格问题，均匀是组内的代价优化问题。

## 一次操作里数据怎么变

假设已有资源组 G1 有两台健康节点，集合副本的加载配置将其两份服务放在 G1；另有一个 G2 上的空闲节点。因为组间缺少转移授权或者另有复位目的，此时规划只能选择 G1 的两台。遇到一个段原先被登记在 G2 节点上，但该节点不属于此副本组，原来的位置就不应被视作合格的原位复用。需要为它找合法目标；可达目标都满载时，结果缺口可让分配失败并留下重试，而不是发一个跨组加载把它塞进 G2。

1. 配置先验证并保存，资源管理器的名册更新后通知副本恢复。G1 副本可以请求到足够节点，但此刻只是合法构成；`Prepare` 结果要经历节点实际加载、上报和可服务切换，资源组账本并不代替这段执行。
2. 若一个节点从 G1 转到 G2，要先按业务配置执行转移。两边清单写入成功后，反查映射改变。规划的下次组变化读取才会在 G2 出现此人、G1 失去他；同一时刻仍存有旧段的节点可能还需要以服务空缺或旧视图作为强制迁移信号，不靠删除一个组名来回收内存。
3. 对已有视图，只切换资源组名并不能让已在 G1 内存中保存的数据被按 G2 的约束认清。`classifyShard` 没就绪或当前需求改变时可产生新计划；`eligibleShardNode`、组选择、可用性等约束共同决定下一步。若已存在准备视图，原实现还要避免重复叠放，等待合适刷新。
4. 无节点组空闲时的恢复选源，不会把按旧版统计的空槽当成结果。若 `catalog` 写失败或组仍超限，保留实际修改前的事实或报告错误；若等待超时，必须先有明确合法替代物才算救起。等待标记与查询进度是两条不同轨迹。

<figure class="wiki-viz" data-viz="milvus-resource-group-isolation-capacity" data-kind="space-scale" data-title="容量与使用量：请求 quota 是软目标，上限和均衡带是不同量的分界"></figure>

上图要把数量和代价分开：请求 quota 是软目标，上限和均衡带是不同量的分界。把组里有余量画成租借额度，只对明确允许的转移关系和兼容候选成立；正常规划没有在租户组配额不足时把全部资源池借给该组。看节点配置和余额与看服务是否仍能被人接管也是两个问题。

## 关键取舍

**先稳定节点资格，再讨论均衡。** 同组节点外不进入常规候选，物理节点换组需要专门操作。代价是某些容灾或手工调度的跨组方案不能由一个更优的矛盾分数自动产生。用户要做容量迁移，应操作授权、转移和加载生命周期，而非期待每次均衡器顺手帮换个组。

**软目标允许请求与实到数短暂有差。** 缺员恢复时不用无限等待全部需求就位，冗余也可先让真正超上限或脏节点让出来；规划内的带惩罚吸收小幅差异。这意味着组已经运行却仍可低于请求，也可能有闲置，不把 `MeetRequirement` 当作用户查询必须同步经过的布尔开关。要按请求就位才首装时，另开副本 waiting 行为。

**公平能降低争夺，但并非没有代价。** 副本共享组优先级可靠恢复既有角色与按余数分发减少抖动。它并不预先证明哪个副本对延迟最敏感，也不消除等待各副本同时就绪。跨组角色与新的 view 还可能出现短暂双占，所以把请求可靠性全部压在一次公式上并不够。

**兼容比一行组名字更有历史。** 默认组、旧元数据容量恢复与严格/扁平流式模式体现新旧混部。它们提供过渡行为，但会令同一安装拥有非同等的隔离保证。把单个普通组群的规则推广到整个集群之前，先判定哪些服务类型与开关在生效。

## 边界与常见误解

**“资源组是 CPU 或内存配额的硬限制。”** 这组源码的请求与上限按节点个数计数，消费者以节点池与公平限制做判断。CPU、实际内存占用、负载和延迟的计费或限速在别处，不应把 `ResourceGroupConfig` 的这两个数值解读成它们。新的规划里有资源流量软目标，也并未变成按业务字节扣除的租户配额。

**“不同组永远不共享一台节点。”** `validateResourceGroups` 和 `transferNode` 防止一个节点同时被归为两个组；这条互斥不是永远禁止用完调拨、更没有禁止旧版本流式节点扁平退化。是否可调拨需要明确授权或命名对的配置；回退情况可能宽于普通组，不能从名字断言隔离强度。

**“请求数等于可用节点数上限。”** 请求是目标，上限是另一字段。恢复逻辑用缺员和超额两种差表现象，超请求不一定超上限。默认组也从容量推导兼容字段，但普通组需读懂各自配置。

**“执行 `TransferNode` 就会立即让目标集合按新组安全加载。”** 底层按清单变更和通知恢复，实际是否可服务依赖常规副本和视图推进。旧保留、在途视图、目标的不同以及注册的 wait 标记都让瞬时状态更复杂，转移不能绕过它们。容量百分比、loading 就绪和可查询也不是同一数字。

**“新建资源组是复制到每个复制角色，所以多租户数据也隔离了。”** 这里是组元数据的广播注释与代码，不是一段实现隔离的持久 DDL 事务；集合实际数据复制策略另论。对多租户共享集合，也不能假定一个节点池选择就把彼此的每条查询完全隔离。

<figure class="wiki-viz" data-viz="milvus-resource-group-isolation-fit" data-kind="flow-chart" data-title="同组没有合法节点时：缺口与强制加载如何分叉"></figure>

## 源码落点

| 文件 | 符号 | 作用 |
|---|---|---|
| `internal/querycoordv2/meta/resource_group.go` | `ResourceGroup`、`MissingNumOfNodes`、`RedundantNumOfNodes`、`GetNodes` | 节点集合、配额差值和标签过滤 |
| `internal/querycoordv2/meta/resource_manager.go` | `transferNode`、`recoverMissingNodeRG`、`recoverRedundantNodeRG` | 互斥成员、写入账本和恢复优先级 |
| `internal/querycoordv2/observers/resource_observer.go` | `checkAndRecoverResourceGroup` | 通知或超时后的代发与恢复 |
| `internal/querycoordv2/meta/replica_manager.go` | `RecoverNodesInCollection`、`buildSQNodeAssignmentHelpers` | 同组角色恢复、流式节点的兼容 |
| `internal/views/coord/balancer/planning_context.go` | `CandidateNodes` | 规划读取同组存活候选 |
| `internal/views/coord/balancer/scoring.go` | `newAllocationContext`、`bandPenalty` | 候选复检、组内负载带 |
| `internal/views/coord/balancer/classify.go` | `eligibleShardNode` | 视图分类时的节点合法资格 |
| `internal/querycoordv2/ddl_callbacks_alter_resource_group.go` | `broadcastUpdateResourceGroups` | 不可复制的组元数据广播 |

## 参考

- [Milvus 源码：资源组配置与余额](https://github.com/milvus-io/milvus/blob/master/internal/querycoordv2/meta/resource_group.go)
- [Milvus 源码：资源管理器](https://github.com/milvus-io/milvus/blob/master/internal/querycoordv2/meta/resource_manager.go)
- [Milvus 源码：规划侧节点资格](https://github.com/milvus-io/milvus/blob/master/internal/views/coord/balancer/planning_context.go)
- [Milvus 源码：资源观察器](https://github.com/milvus-io/milvus/blob/master/internal/querycoordv2/observers/resource_observer.go)

## 与主核 / AI 的关系

- **把资源候选的准入单独建模。** Agent 运行时可以给冷索引、工具缓冲和服务池建立同类的静态节点身份，再用更细的动态占用与延迟优化。仅为均衡引入一个池外机器会破坏已有说明，因此组入口应留有清楚的报错与重试路径。
- **软配额与物理容量分开报数。** 可用于本地推理、缓存分区或队列调度：后端观察到在线台数不等于用户保底，安全值必须是不同的上限。估算应保留真实观测和无法比较的值，避免将暂缺报告当成空闲。
- **要保证隔离，说明何时允许改变资格。** 节点变更需要追踪在途工作；有授权和新常态的构造后，才决定是否迁资源。这一思路可用于热切换模型分片，便于解释为什么调度器有时宁可报候选不足而不静默跨池加载。
