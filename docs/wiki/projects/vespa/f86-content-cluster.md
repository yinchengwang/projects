---
project: vespa
feature: content-cluster
title: ContentCluster：控制面的节点账本、编排代际与安全停机
page_type: feature
schema_version: 2
refs:
  - path: clustercontroller-core/src/main/java/com/yahoo/vespa/clustercontroller/core/ContentCluster.java
    symbols: [ContentCluster, setNodes, setDistribution, getDistribution, orchestrationGeneration, bumpOrchestrationGeneration, calculateEffectOfNewState, nodesSafelySetTo, maxNumberOfGroupsAllowedToBeDown]
  - path: clustercontroller-core/src/main/java/com/yahoo/vespa/clustercontroller/core/ClusterInfo.java
    symbols: [ClusterInfo, setNodes, addNodeInfo, allStatesReported, getConfiguredNodes, getNodeInfo]
  - path: clustercontroller-core/src/main/java/com/yahoo/vespa/clustercontroller/core/NodeInfo.java
    symbols: [NodeInfo, setReportedState, setWantedState, setWantedStateOrchestrationGeneration, wantedStateOrchestrationGeneration, setGroup, getUserWantedState]
  - path: clustercontroller-core/src/main/java/com/yahoo/vespa/clustercontroller/core/NodeStateChangeChecker.java
    symbols: [NodeStateChangeChecker, evaluateTransition, canSetStateUp, canSetStateMaintenanceTemporarily, canSetStateDownPermanently, checkZeroEntriesStoredOnContentNode, checkIfNodesAreUpOrRetired, checkClusterStateAndRedundancy, checkRedundancy, Result]
  - path: clustercontroller-core/src/main/java/com/yahoo/vespa/clustercontroller/core/StorageNodeInfo.java
    symbols: [StorageNodeInfo]
  - path: clustercontroller-core/src/main/java/com/yahoo/vespa/clustercontroller/core/DistributorNodeInfo.java
    symbols: [DistributorNodeInfo]
  - path: clustercontroller-core/src/main/java/com/yahoo/vespa/clustercontroller/core/listeners/NodeListener.java
    symbols: [NodeListener]
  - path: vdslib/src/main/java/com/yahoo/vdslib/distribution/Distribution.java
    symbols: [Distribution, getRootGroup, getRedundancy]
---

# ContentCluster：控制面的节点账本、编排代际与安全停机

## 先讲个场景

运维想暂停一台内容节点做升级。它可能还保存着某个桶的最后一份可用数据，因此请求挂起之前，需要确认分散在各分发器上的副本没有少到不可接受。轮候下一位维护对象时，也要知道先前已经挂起的是哪一组，不能只见到节点报告“维护中”就再暂停一台相邻机器。另一个常见情况是控制面更换为另一种分组配置，先前留下的维护标记看起来仍然存在，但旧决策依据的拓扑已经变了。

`ContentCluster` 把这些判断使用的记录集中到聚类控制器的内存中：配置了哪些节点，每个对象分别拥有什么分发配置、上报过什么、希望它处于什么状态，以及当时是哪一代编排背景。它不执行重启，也不直接发送副本；它让控制面的状态修改与后续纠正，可以从同一份节点关系出发，并通过 `NodeStateChangeChecker` 判断一次改变是否安全。

<figure class="wiki-viz" data-viz="vespa-contentcluster-registry" data-kind="tree-ops" data-title="配置节点、分发视图及 decided 与 reported 状态的三层归属"></figure>

## 一句话职责

`ContentCluster` 是控制器内的内容集群记录对象：维护配置节点与分发关系、每节点的事实和期望状态，以及编排代际；它提供安全改变期望状态的判断，不承担内容节点上的文档存储。

## 机制是什么

### 一个配置索引，派生两个节点角色

Vespa 的内容集群为同一个配置节点编号安排分发器和存储节点的代表条目。面向查询的控制面仍可以把一台“节点”理解为编号，但真实的节点类型影响状态合法性、可切换字段与维护检查。`ClusterInfo` 因而既维护所有编号的只读配置视图，也维护分发器、存储节点各自的映射和按 `Node` 合并的查找表。`ContentCluster` 通过这些角色对应的 `DistributorNodeInfo`、`StorageNodeInfo` 接入上层的问题，而不会把整个集群只当作一张简单在线表。

### 期望不是事实，报告也不是最终状态

节点上报“我现在能做什么”，用户设置“我希望它做什么”，控制器最后发布的 `ClusterState` 则是另一层结果。控制面可能已收到期望，却仍在等待报告、迁移或安全门槛；反过来，真实故障会让报告变化，不会自动等于允许把用户希望的状态清掉。`ContentCluster` 保存这些数据以便协调，并不把任意一个报告条目当成能立即执行的授权。`wantedStateOrchestrationGeneration` 把维护决定和当时的配置背景相联，帮助区分用户动作与同一控制器的编排动作。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="vespa-contentcluster-safety-matrix" data-kind="matrix-grid" data-title="从维护到退役再到永久停机的安全门槛矩阵"></figure>

### 集群对象之外还有一张节点表

`ContentCluster` 保存集群名称、`ClusterInfo`、按节点编号取的 `nodeStartTimestamps`、允许停机的组数、Slobrok 观察代数和分发配置引用。节点表与这些对象相互关联：`NodeInfo` 是指向所属集群的节点记录，具有 `reportedState`、`wantedState`、编排代际和所属叶子组；`Distribution` 的信息不仅用于生成集群的理想归属，还在这里让控制器找到节点所在组。改变分发配置时，`setDistribution` 会遍历现有节点并重新设置组归属，避免只换一个字段却留下旧拓扑指针。

| 来源 | 这个结构记录的数据 | 能说明什么 |
|---|---|---|
| 配置与 `ClusterInfo` | 节点编号、类型对应的信息对象、组关系 | 哪些对象存在，哪些组可从控制面查询 |
| `reportedState` 与 `wantedState` | 上报事实、期望状态、状态说明 | 节点实际报告了什么，用户想让它做什么 |
| `wantedStateOrchestrationGeneration` | 设置期望时对应的控制面代数 | 这条期望是否出自相同配置与决策背景 |
| `HostInfo` 与分发器记录 | 版本、桶条目、文档数或最低副本数 | 安全门槛可使用的近期观察值 |

### 新建、更新、移除分别做什么

`setNodes` 把配置快照交给 `ClusterInfo::setNodes`。移除的对象先从分发器和存储映射中删除，上层收到 `handleRemovedNode` 回调；新加入的编号创建两类 `NodeInfo`，它们初始上报带有“Node missing.”说明，不能因为刚刚被配置就当作已有数据或可服务。已存在节点的配置退休标记则更新在存储记录里。这样同一次配置变化可以同时改变存在性和期望角色，尤其不能把现存的存储节点当成一个从没存在的对象来冷启动。

### 分发器视图的重设不是重新上报

`ContentCluster.setDistribution` 先替换分发引用，再遍历节点重新求所属组。`NodeInfo.setGroup` 又通过分发树的 `getGroupForNode` 获取叶子组。由此，安全变更在判断“另一个节点是否还挂起”时读的是当前拓扑。节点报告的历史仍可能指出这一节点之前经历过什么，但分组检查与容量统计必须以对应版本的配置解释。若组号在这里仍是旧组，就可能在旧邻居上判断新配置正在迁移的节点。

### 节点信息保存的字段有何用途

`NodeInfo` 存有最近可见时间、待回复的状态请求、连接目标和失败时间；这些用于跟踪控制面与真实对象是否保持联系。`reportedState` 是节点可用性证据，`wantedState` 是外部或编排组希望它作出的改变。记录还带有连接、初始化稳定性和启动相关的观察。普通停机与过早故障的状态会随报告一并提供给控制器；安全判断因此既不只是看一次“状态等于 UP”，也不会把节点刚启动正常地重新汇报成已经长期稳定。

### 检查器以快照为基础，逐条查

`NodeStateChangeChecker` 在安全模式下由操作目标创建，持有当前集群对象、分发配置的必需副本数和树遍历辅助器；它允许通过状态函数处理不同目标，也用 `Result` 区分允许、已设置与不允许并带上原因。`FORCE` 条件直接放行，说明安全模式不是不能改变状态的唯一入口；安全评估关注的是请求满足约束时能否执行，而不是替代身份认证或强制管理流程。

### 一份观察何时会对决策过时

单靠节点上报的“维护中”不能说明上次谁说它可以进入维护。节点记录和它的 `wantedStateOrchestrationGeneration` 把这项工作绑定到特定编排背景。`ContentCluster.bumpOrchestrationGeneration` 每调用一次递增，源码说明它是控制进程内的临时值；重启或重新选举可能使已有值失效，即便物理集群没有变化。它影响后续能否复用先前的安全结论，不会因为代数不相等就撤回已经写在节点上的期望。

### 编排与手动维护的层次

同一台节点上，普通的外部希望状态和编排器留下的说明可能同时存在，代码用 `ORCHESTRATOR_RESERVED_DESCRIPTION` 识别后一类。`nodesSafelySetTo` 仅从带这个保留说明的存储节点中寻找处于维护或停机状态的成员；普通 `UP` 则没有可由该函数恢复的痕迹。这个区别不是额外配方，而是防止安全编排把人工临时手动维护视为自己成功停机的证据，再次选择别的机器。

### 安全评估不是单一计数

需要决定能否挂起时，先看分组是否有正在维护的成员，并看每组允许的数量；再看当前所有节点的状态和未退休的要求。对于不只受最大组数约束的情形，还需看分发器看到的低冗余桶；最终可能还要确认各分发器的状态版本与控制器当前版本相同。这些条件跨不同观察源，有些版本可能没有给出足够信息，所以检查不能只读控制器的内存计数后放行。

### 分组的大小和允许的组数怎样相交

配置里允许的停机组数和叶子组的实际成员不能分开看。`checkIfOtherNodesHaveWantedState` 会统计已经处于非正常期望、并且不处于退休或正常的组，若目标就在那些组中，减掉它已计入的这一组，再看是否低于允许值。还要从各健康分发器对受影响节点的最低副本数作约束，之后代码才检查组数。因而在剩余容量紧张时，不能只因其同组允许再停一台就认定安全，单个桶可能已触及更低的副本条件。

## 怎么实现的

### 从外部请求进入安全判断

`ContentCluster.calculateEffectOfNewState` 接受节点、当前集群状态、条件、旧期望与新期望，再把当前集群和 `inMoratorium` 交给新创建的检查器。force 先短路，暂缓期则直接拒绝，非 `SAFE` 条件不进入这套检查；安全设置只支持存储节点，不把分发器的变更悄悄当作同一规则。已经存在完全相同的状态和说明时返回已设置，这种短路让此前成功的请求被重复调用时可以恢复同一个答案，即使现在重新检查的条件已不再成立。

### 目标不同，看的事实不同

新目标是 `UP` 时，如果此前已经希望它正常，就按已达成返回；否则至少要求节点现报正常，不能把一个仍在停机的对象直接当作已经恢复。维护和永久停机则继续检查是否有其他主体设置过不同说明的期望，以免编排覆盖人工正在进行的动作。返回结构的已设置状态与允许状态不同：前者意味着无需写入一份新动作，后者才能被当成可以继续做状态更改的候选。理由文本里解释了失败的来源，有助于客户端区分事实没跟上与容量不够。

### 临时维护先决定允许谁挂起

临时维护路径会检查另一个节点是否已经有不同于本次说明的期望；非分组的普通配置下，它对其他编号的存储与分发器逐一取用户期望，若发现不在正常状态就拒绝，避免一次只靠分片计数而排了几个不同组。分组配置由 `checkGroupedSetup` 分流：允许的最大组数如果是 `-1`，同一时点仅允许一个组有非正常期望；具体到组内的检查既查看已有允许对象，也可能拒绝一个刚写过期望但代际不同的节点。这里针对的是控制的集群形态，不是把同组的所有副本简单视为可以任意同时下线。

### 何时拒绝挂起可由其他主体解释

无组的普通配置还有一层说明保护：如果另一个编号已经在非正常期望，检查当前目标前还会判断是否来自不同说明的维护。即便尚未执行组数检查，也不能让新的编排覆盖一个显然由别人操作的暂停。对相同说明的请求，超时的控制应答不应把原本提交成功的动作直接判为失败；对说明不同的动作，拒绝可以避免同一机器身上出现两份都声称已成安全保护的计划。这是把安全判断放到提交之前，与仅检查“节点还活着”是两回事。

### 其他节点不在正常或退休态时，先停住

当目标不是当前状态中的停机，并且分组门槛放行后，还会逐个检查所有节点记录。其用户期望与集群状态中的节点都必须处于 `UP` 或 `RETIRED`，否则就拒绝继续设置维护。这个检查会囊括分发器，因为只有存储者健康不足以代表访问路径完整。已经人为挂起的节点或者未恢复的历史状态能让检查停在“其他某对象尚未好了”，即使这一次目标节点的本地报告是正常的；它保护的是既有过程，而不是非法状态下继续叠加新动作。

### 当前集群版本是发给谁确认的

分发器相关检查会拒绝没有已知分发器、或没有报告版本的分发器。对每个分发器，源码拿它的 `HostInfo` 所报集群状态版本与要检查的版本比对，必须相同，并且再读取它所知最低副本数。不能拿控制器的理想归属替代分发器的实际版本：某个分发器尚未激活当前状态时，它对自己的副本的认识可能仍对应前一个迁移阶段。相异版本不能安全叠加后续维护，尤其是新的状态已经改变归属时。

### 最低副本数不是空桶的单点真相

检查器从分发器报告的存储节点列表构造每存储编号的最差复制因子；没有上报该数值不当作零副本来单独触发拒绝。若某个受影响的节点有明确的最低值且低于配置的 `requiredRedundancy`，安全请求失败并指明地理位置编号。若仅仅某台分发器空闲，不代表所有桶已好；反之，一个桶最小统计值偏高，也不能说明所有更深的键前缀都安全。安全评估用保守门槛筛选，不等价于逐桶内容审计。

### 事件报告版本差错可能比容错更难

非安全模式或强制入口不采用这段判断，但安全请求依赖“这个报告真能在该时刻代表观察到的事实”。一次节点启动和一次完好上报之间可能有时间差；新近的上报状态也不能保证执行时的磁盘里仍有足够副本。安全检查尽量把版本一致性和最差事实结合起来，可它读取的仍是有限字段，不是点时间锁住的数据快照。管理员可以在条件不满足时被拒绝，而不是把一个低副本桶直接压成只有更少副本。

### 让一台节点永久停机为什么要经过退役

永久停机在安全模式下要求当前集群中该节点已经是退役状态，现报正常，并且 HostInfo 里的集群版本与控制器状态版本相同。它还会核对桶数，以及对于支持新指标的内容节点核对条目和文档数；缺新指标时才保留用桶数判断的路径。文档数量与条目数相互校验，以便发现明显矛盾，而不能只把一个“零桶”指标当成节点已经没有内容。退役先让系统收齐其他副本，最后对确认停止的节点执行永久停机，避免直接从健康状态改为永久停机时还有别的分发器正在复制该桶。

### 启动与历史事实的补栏

控制面不只是把节点刚报来的一行直接当结论。`ContentCluster` 还保有按节点保存的启动时间；`NodeInfo.setReportedState` 在节点由正常进入停机、维护或其他不可服务的阶段时，记下旧启动时间与当时所见状态，供后续判断是否在合适的恢复背景下重连。上一次上报消失与一次重启并不是同一种事件，同一进程重新可连时会刷新启动时间，新实例却可能留下可被控制的观察差异。安全控制在这方面以信息限制、暂缓或等待检查表达不确定性，而不是假定节点的最近一次健康响应必然反映它过去一段时间的完整工作情况。

### 一次紧急永久停机怎样拆成可检查的步骤

安全路径并不把永久停机与临时挂起混成一个按钮。临时挂起通常希望节点以后还会回来，现有副本仍可能在别处保留；永久停机对应移除这一份存储位置，因而源码要求它已经进入退役，确认该对象仍然可连接和工作，且所依据的版本及数据指标能够支撑最后一步。管理员从已经永久停机的机器开始动作，可能直接被状态前提拒绝；在节点未稳定前反复设置状态，也只会改变期望，不能绕过控制面对资格的要求。先处理迁移与恢复、达到明确的退役和目标数据条件，比直接强制停机更不依赖运气。

### 以前的停止不等价于今天的零数据

主机信息里的统计按最近可用值读取；这个路径是控制器的准入判断，不是读取所有桶的一次强一致扫描。源码也留下待做说明，指出尚未检查分发器视角是否仍有未完成的合并，而且默认空间的零条目检查不能简单直接推导全局空间也已空。这并不否定安全路径的价值：它把版本证据、节点角色、报告内容和近期指标做成一道可解释的门槛，但边界仍由具体的审计范围决定。管理员若要宣称数据从系统彻底消失，还需要另外查看真正的内容存储和清理结果。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="vespa-contentcluster-stop-sequence" data-kind="sequence-diagram" data-title="从暂停请求到永久停机之间的状态与责任物"></figure>

拿一个四台存储节点、两台冗余的普通集群为例。全部节点正常时，管理员请求把零号暂时设为维护。`calculateEffectOfNewState` 先判断这是安全模式且目标为存储节点，再看没有别的节点被挂起；控制器的当前状态、各分发器的状态版本和零号最低副本数都合格后返回允许，随后由上层写入零号期望维护并保留说明。在下一次状态生成时，希望状态与报告、控制面判断结合，发布的集群状态才可能把零号标为维护。写入期望的瞬间并不意味着所有客户端已经使用新状态。

再挂起一号需要重新计算。尽管当前目标仍可正常响应，其他节点区域的用户期望已经有零号不在正常状态；组数、同组允许条件或其他主体设置的说明会参与判断。没有其他问题且允许的停机组数还够时，可在属于零号的组内再选节点，但并非每次多一台都能得到相同结论。如果此前切换过分发配置并增加编排代际，零号旧维护说明就不再被当成新一代成功编排的证据，安全判断会要求回到能确认的背景。

真正的 retiring 步骤则不同：已暂停对象恢复或已通过控制流程进入退役，最终记录里不再以普通活跃成员承担全部工作。退役完成、报告正常、分发器版本与控制器一致，并且检查零号剩余条目允许清理之后，安全路径才可能接受永久停机。这个期间 `HostInfo` 的新值会覆盖旧观察，节点报告也可能在重连后改变。旧副本回收、版本变化与新期望分别更新不同字段，不把一次公开状态替换当作这些记录都已改写。

## 关键取舍

**控制面多存些记录，而不是每次都向所有节点临时询问。** `ClusterInfo` 和节点信息使组关系、期望、上报、版本与操作进度可以分别检查，避免同步请求层层阻塞控制循环。代价是缓存观察会滞后，必须用版本、代际和最近的指标提醒调用者何时不能依赖旧证据；对所有字段赋予全局事务一致性不是该对象的做法。

**安全模式先允许可解释的拒绝，force 仍可越过。** 这个分工使用户在不知道全部细节时也能避免直接破坏冗余，但不会被安全模式的默认门槛禁止暂停已知恢复不了的节点。若业务已经把 force 当作普通操作，就可能绕过这里的版本与数据条件；拒绝结果中带上原因，比一个笼统的不可用更有助于修正观察或选择另一个对象。

**分组约束与分发器观察是两道不同门。** 仅按组数就能防住某种大范围失衡，但不会证明每个桶还够；仅按最低副本数也可能漏掉同组群控对访问路径的叠加影响。组合检查门槛更全面，也更依赖当前分发树和分发器已报告的版本。改树时要重新归类，发布新版本时要等待观察对齐，否则门槛可能拿错历史事实来保护当前问题。

## 边界与常见误解

- `ContentCluster` 是控制面账本，不是物理集群的替代品。节点被删除、期望为 UP 或预计可以停机，都不能直接证明该机器上的桶已被迁移或覆写。
- 上报状态与用户希望或编排决定的期望是两类记录。`reportedState` 可以用来校验是否能以该状态为起点，但不等于可以直接将它从期望改成任何值。
- 安全评估不等于没有条件就永不动作。关键请求支持 `FORCE`，条件不是安全模式时结果不同；页面讨论的拒绝条件只针对这条评估路径，不能外推成整个状态管理 API 的规则。
- 没有报告最低复制数不被当成为零副本；检查器使用配置副本阈值和已报告的最低值。只要数据为空、尚未上报或该版本没有覆盖，安全结论就不能被解释成全部桶已实际验证。
- 编排代际属于某进程中的临时决策背景，而非文档版本或状态包版本。控制进程重启后它可能使一些看似相同的记录不再被复用来继续编排，但未必撤回原有节点期望。
- 永久停机检查的源码仍注明有未覆盖的检查点；尤其不可把默认空间的零条目检查直接泛化为全局空间和所有后台任务都已清空。

## 源码落点

- `ContentCluster.java` 的 `setNodes`、`setDistribution`、`orchestrationGeneration` 和 `calculateEffectOfNewState`，对应节点记录、拓扑重绑与评估入口。
- `ClusterInfo.java` 的 `setNodes` 与 `addNodeInfo`，解释移除回调、分发器与存储节点分开创建以及初值。
- `NodeInfo.java` 的 `setReportedState`、`setWantedState` 和代际访问器，区分上报事实、用户期望和编排上下文。
- `NodeStateChangeChecker.java` 的 `evaluateTransition`、`canSetStateMaintenanceTemporarily`、`canSetStateDownPermanently`，组数、版本和最低副本的保护逻辑。
- `StorageNodeInfo.java`、`DistributorNodeInfo.java` 与 `NodeListener.java`，说明编号按角色建模及控制面增加、移除时的通知边界。

## 参考

- [Vespa 内容集群与节点维护](https://docs.vespa.ai/en/content/idealstate.html)：集群调整和冗余维持的背景。
- [Vespa 节点状态](https://docs.vespa.ai/en/reference/node-states.html)：正常、维护、退役、停机等状态的语义。
- [Vespa 集群控制器](https://docs.vespa.ai/en/operations/cluster-controllers.html)：控制器产生集群状态并提供维护相关操作的背景。

## 与主核 / AI 的关系

主核做索引切换或副本缩容时也可借用这个分层：先把系统事实计出来，再把希望设置与已经生效分布区分开，并用一致的工作背景判断旧结论能否沿用。对 AI 推理集群，暂停一台带热度缓存或唯一分片的机器之前，控制面最好同时保存目标、观察和最近副本统计，以免只凭“没有最近请求”做决定。Vespa 的安全门槛不是凭空禁止变化，而是把后果、数据版本与控制动作对齐；另提供突破路径，让真正无法常规完成的任务仍由明确授权的人负责。

