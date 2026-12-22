---
project: vespa
feature: cluster-state
title: ClusterState：集群状态与节点可用性广播
page_type: feature
schema_version: 2
refs:
  - path: vdslib/src/vespa/vdslib/state/clusterstate.h
    symbols: [ClusterState, NodeMap, NodeCounts, CSP, getVersion, getDistributionBitCount, getNodeState, setNodeState, serialize]
  - path: vdslib/src/vespa/vdslib/state/clusterstate.cpp
    symbols: [ClusterState, parse, parseSorD, serialize, getNodeState, setNodeState, removeExtraElements, getTextualDifference]
  - path: vdslib/src/vespa/vdslib/state/nodestate.h
    symbols: [NodeState, getState, getCapacity, getInitProgress, similarTo, verifySupportForNodeType]
  - path: vdslib/src/vespa/vdslib/state/nodestate.cpp
    symbols: [NodeState, verifySupportForNodeType]
  - path: vdslib/src/vespa/vdslib/state/state.h
    symbols: [State, oneOf, validClusterState]
  - path: vdslib/src/vespa/vdslib/state/cluster_state_bundle.h
    symbols: [ClusterStateBundle, getBaselineClusterState, getDerivedClusterState, getVersion]
  - path: vdslib/src/vespa/vdslib/state/cluster_state_bundle.cpp
    symbols: [ClusterStateBundle, getDerivedClusterState, getVersion]
  - path: storage/src/vespa/storage/storageserver/statemanager.cpp
    symbols: [StateManager, try_set_cluster_state_bundle, onSetSystemState, notifyStateListeners, enableNextClusterState]
  - path: clustercontroller-core/src/main/java/com/yahoo/vespa/clustercontroller/core/SystemStateBroadcaster.java
    symbols: [SystemStateBroadcaster, broadcastNewStateBundleIfRequired, broadcastStateActivationsIfRequired]
  - path: storage/src/vespa/storage/distributor/externaloperationhandler.cpp
    symbols: [ExternalOperationHandler, bounce_with_wrong_distribution, bounce_with_busy_during_state_transition]
---

# ClusterState：集群状态与节点可用性广播

## 先讲个场景

一个新节点正在恢复自己的桶，此时其他节点照常接写入。集群不能因为它暂时不可用就把整个集群停下，也不能继续把每个桶的新副本默认塞给它。分发器需要知道谁该接收新归属，内容节点需要知道谁仍可参与恢复，客户端需要知道原来那个分发器是否已经退出了这份工作。若每个进程各自等待、各自猜测，就可能出现请求在两个分发器之间来回反弹，或者把数据写到已停止对外服务的节点。

Vespa 用 `ClusterState` 描述一个版本下各类节点允许处于什么状态：它是集群控制器依据节点报告和调度决定形成的快照，不是每台机器自己的状态文件。控制器把同一份快照及由它推导的桶空间状态发给各节点；节点接收后按版本控制新旧，接着本地监听者更新对请求和后台任务的判断。路由、理想归属和恢复流程因而都能指向同一个决定，即使它们实际执行的时刻并不相同。

<figure class="wiki-viz" data-viz="vespa-clusterstate-snapshot" data-kind="collection-state" data-title="集群状态里各节点可用性的快照状态"></figure>

## 一句话职责

`ClusterState` 是带版本号的状态值：记录集群级状态、分布位数和按类型与编号索引的节点状态；它回答节点此刻的可用性与约束，不负责发送消息，也不直接挪动文档。

## 机制是什么

### 先有决定，再让参与者看到

控制器采集节点上报，调度维护、退役和初始化等决定，再把结果发布为版本化的状态。分布式环境的困难在于上报总有时延，某台机器可能只知自己的异常并且错以为别人正常。集中的版本决定让每个节点不必成为全局观察者：节点报告在这些决定中起参考作用，实际如何限制请求、把哪些桶移到谁那里，则看当前分发来的状态。状态版本不是文档更新时间，它标识一趟对集群分布的安排，而不是内容改了多少次。

### 可用性是命令被允许执行的状态集合

状态不是简单的“在线”或“离线”标签。`State` 把节点和集群在不同阶段的决定拆开，`DOWN` 表示不应参与；`STOPPING`、`INITIALIZING`、`RETIRED` 让维护和恢复具有不同的分布含义；`MAINTENANCE` 允许在维护期间继续承担部分工作。消费者用 `oneOf` 声明自己接受哪些状态，例如找分发器或判断就绪副本的算法并不把所有可用状态都认作同一件事。一个节点“进程还活着”并不能推出它健康，也不能推出它已经能接受新的主副本。

### 状态与桶归属之间只隔一次理想计算

`Distribution` 不只拿桶号作为输入：它读取状态中每个节点的状态字符串和容量，据此罗列理想副本。因此状态变化不必预先算出全集群一个巨大的“桶搬家清单”，各持有相关分布配置的组件可以在需要时按同一状态算出新的目标。状态一页说明的是可入选项，分布页决定这些选项怎样得名次，桶数据库才能比较持有情况并推动维护。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="vespa-clusterstate-broadcast-sequence" data-kind="sequence-diagram" data-title="状态变更广播到各节点的时序图"></figure>

### 文本能化简，条目背后不能丢语义

`ClusterState` 的私有字段包括 `_version`、`_nodeCount`、`_clusterState`、`_nodeStates`、`_description` 和 `_distributionBits`。`_nodeStates` 是 `NodeMap`，键为节点类型和编号，值为 `NodeState`。一个默认就是 `UP`、而且没有说明的节点不占一个显式条目；超过 `_nodeCount` 的编号被查询时得到 `DOWN`，配置范围内的省略编号则按 `UP` 查询。这让一部集群状态的文本无需列满所有健康机器，但读者不能把源文本里没出现当作永远没参与。

### 节点值和容器状态各有自己的层次

`NodeState` 持有所属类型、状态指针、描述、容量、初始化进度、最低使用位数和启动时间；它可以在多个位置被只读分享。`ClusterStateBundle` 则并不只是一页节点表：它有基线状态 `_baselineClusterState`、按空间取的 `_derivedBucketSpaceStates`、可选喂入阻塞 `_feed_block`、分布配置和是否延迟激活的标记。某个桶空间没有单独推导状态时，查询会回退到基线而不是返回空值。下游需要的是该桶空间的视图，只读基线可能少一次转换。

### 查询节点时才知道的缺省值，不应写回原表

节点查询的几种默认值不是让人随意补写。请求一个范围外的编号只得到共享的停机值；同一类型范围内的编号未见显式条目，则得到共享的正常状态。显式条目保存的是区别于省写形式的状态，因此有描述或容量的正常节点也会存在，而不是把其字段散放在状态包以外。文本序列化时会跳过没有差别的内容，因此只用源文本判断节点是否存在或某个字段采用何值会造成误读。比较两个状态值时，计数与显式节点集合共同参与身份，不能只凭其中一项就断言相等；调试比较也可以另用 `getTextualDifference` 查看节点语义差异，它不同于广播接收所用的版本检查。

| 层次 | 保存什么 | 地址怎么入口 |
|---|---|---|
| 节点状态 | 单节点的状态、容量、进度等 | 由类型与编号定位 |
| 集群状态 | 版本、位数、集群级状态与节点条目 | `ClusterState` 值本身 |
| 状态包 | 基线、派生视图、分布配置和喂入限制 | `ClusterStateBundle` |
| 节点的当前视图 | 哪一份状态包正在限制本地动作 | `getClusterStateBundle` |

## 怎么实现的

### 序列化以前先理解两种记号

`version`、`bits`、`cluster` 控制状态包自身的属性：分布位数会被写入集群状态，集群级状态要通过合法性验证，描述会从转义字符还原。文本解析接受空格等分隔的“键:值”词条，未知键只被忽略而不是任意解释。`storage:N` 和 `distributor:N` 说明数量，较长的路径如 `.3.s:m` 的省略形式要先依附于前一个绝对路径，才能知道 `.3` 属于哪类节点。解析器为每个节点临时积累键值，遇到下一个节点或结束时再构造一个 `NodeState`，这样做把原文本中散落的字段聚合成一个可核验的值。

### 能压缩的描述，不等于可变的数据结构

`NodeState` 的 `UP` 没有额外说明时，创建节点状态会将显式条目删除；反之，从文本构造时会依次追加末尾那些“有显式记录、状态恰为 `DOWN` 且说明为空”的编号并减小计数，直到碰到不同条件。查询时按是否越过计数选择默认状态。所以两个文本写法可以表示同一组状态，甚至去掉后缀后更紧凑。反过来，有说明的停机节点不能被省去，否则检查者将不能复现其特殊语义。压缩处理的是同一个模型的可观察形式，并没有减少模型的查询能力。

### 把节点变化放在同一张快照里

`setNodeState` 会先验证节点类型是否支持该状态。若写入比原先计数更大的编号，中间的编号补为停机状态，然后更新计数。普通 `UP` 节点没有描述就删除显式项；否则写入或更新条目，并清理可压缩的后缀。容量等字段也编码在这个节点项里，改变容量不会单独产生另一个边表，而是成为一个新的节点状态版本；请求的可用性、归属算法使用的权重与就绪判断因此可以针对同一个版本共同解释。节点自身上报的是观察到的事实，这里的状态则是下发后参与决定的值。

### 版本不是排序整张表的字典序

`setVersion` 给值带一个版本号；状态开始为空或未完成时，版本也可能不可用。在内容节点，`StateManager` 接受收到的 `ClusterStateBundle`，并将其暂存为待激活的一组状态。版本不同，新旧关系并不交给文本长度或某个节点状态判断：控制时有严格递增要求，收到小于当前有效版本的包会被拒绝并回复拒绝原因。`onSetSystemState` 收到的是整个包，不只是几句节点更新，因此即便只有某个桶空间的状态变化，版本也一起约束它的接收顺序。

### 收到包与真正生效之间发生了什么

`StateManager::notifyStateListeners` 在状态锁内把待激活包放入当前状态，旧值被移出，并维护最近若干历史值和时间。随后在尽量少持有状态锁的情况下通知所有监听者，让分发器、存储链和文件服务有机会换用一种新的世界观。注释中的中止后重跑是重要细节：监听期间如果又来了另一个待激活状态，剩余监听者不必先把已经过时的状态逐段传播完，外层循环会从新的状态继续。这里的“原子”是对听众所见的替换点和一轮通知而言，各监听者内部完成与否仍有先后。

### 激活协议与版本筛选不是同一件事

控制器先在 `SystemStateBroadcaster` 中选择需要发送的节点，并通过 `setSystemState` 发送包；另一条发送路径是 `activateClusterStateVersion`。包中包含延迟激活标记时，节点可以已接受一份新状态却尚未把它当作已报告生效的版本，等显式激活请求到达才切换。为何要把收到和激活分开？状态分发给很多节点不是一次全局原子操作，需要一个统一版本让之后的工作能辨认哪些节点先收到、哪些尚未切换到新版本。不能把“调用了发送”直接理解为“各节点已经一致”。

### 要发给谁，控制器得记住进度

 broadcaster 为每个节点记录已发送或已确认的状态版本，并保留与激活相关的记录。它可以判断某节点是否还需要收到当前包或激活；分发器和存储节点的确认也不当作同一件事。激活的总体进度还有收敛版本，控制器可以用它识别哪些分发器已经接受并激活了新状态。节点数量多时，这份逐节点进度是控制面状态，并不复制成每份业务文档的属性，也不在归属计算的公式里。控制面用确认推进发布，计算面用已激活快照判定归属，职责不同但靠版本号关联。

### 谁改变当前版本，谁拒绝旧版本

控制器广播线程为每个节点保存最近一次已经发送或确认过的状态版本，节点自身的应答和版本激活应答分别推进这些记录。节点拒绝重复或倒退的版本时，会把已见版本交回，方便控制端判断该对象落后，而不是将同一个快照无限重发。发送集合还会排除当前视图中不可达的节点，并滤掉已经收到该包或激活请求的对象。对于延迟激活，广播器先确认所有分发器收到包，再推进激活阶段；只有激活的确认也齐了，才记为已经收敛，并触发 `handleAllDistributorsInSync`。这两条确认链说明，集群决定正式推进的时机不只是消息已离开控制器，还取决于接收方已进入哪种阶段。

### 分发进度与数据就绪进度是两个版本门槛

状态包已经让分发器选择一个理想目标，却不等于这个目标的内容节点已经收齐文档。控制器能够利用激活进度决定何时改变下一次调度，不能把节点对状态的确认当作它已经拥有每一份数据。节点收到调度请求时，仍由分发侧检查当前桶数据库是否已有足够副本、是否可以走下一步。若每一步都等到所有节点同时激活才继续，会阻塞可并行的工作；若只凭发出的消息就宣布迁移完成，又会提前回收原持有者。`ClusterState` 负责明确版本对应哪一种可用条件，其它组件在这一门槛内再做必要检查。

### 派生状态为何不只是一个字段

`ClusterStateBundle` 为每个桶空间持有派生状态，某些文档类型需要比基线更保守或更宽松的条件。通过 `getDerivedClusterState` 取值的查询只访问本空间，避免把全局数据就绪要求强加给普通文档。更新时若没有单独派生视图，就可以用基线决定；但特征不同时，派生结果要各自参与业务。不能把所有状态字符串等价成同一份集群状态包，因为同一版本下不同空间看待某个节点的可用状态可能不同。

### 什么时候必须明确拒绝请求

`ExternalOperationHandler` 在执行外部写操作前，查询当前桶空间对桶的归属。若本机已不是当前状态的所有者，回复 `WRONG_DISTRIBUTION` 并把可读取的状态发回客户端，让它改去别处。如果还没有任何已激活版本，则回 `BUSY` 而不是伪造一份空分布。更微妙的是新状态正在将桶转走：当前仍持有、目标状态不再那么要它时，分发器可以用 `BUSY` 推迟，避免客户端在新旧分发器之间来回尝试。它同时还按配置区分读请求是否允许从过渡状态读取，普通写路径选择不跨越危险边界。这解释了状态广播为何要早于迁移完成传递，也解释了为何接管方仍不能凭一份新目标立刻认定全部副本就绪。

### 过期是相对的，不是墙钟计时器

`ClusterState` 是某个版本下的事实切片。节点若因网络中断没收到新版本，本地运行时不会自动凭年龄把整份快照判为过期；缺失的告警与控制器的交互也不能代替可靠的状态传播。系统的安全边界由控制器发布状态时设定的规则和下发的版本顺序承担，节点在收到后的检查重点是不能倒退到更低版本。因此判断“我的状态是否过期”需要控制器视角或经过认证的查询路径，而不是在本机读取一个时间字段后自行假设整个集群已改变。那份旧快照仍可被本地代码读取，但使用它的操作若超出它能够代表的范围，就可能被当前所有者的拒绝或新消息纠正。

### 连接断开与状态无效又要分开

节点健康可能反映进程是否可触发，而新状态则决定它应处于哪种工作模式。状态文本里的 `DOWN` 是控制器经过判断后发给节点的角色，不等于立即证明进程已死；监控看到离线也不直接等于存储内部所有副本已经删除。内容节点在收到状态后可能先把桶从对外服务中停用，再等待维护和迁移处理；恢复时又需要区分底层的实际数据是否已经就绪。状态的作用是让各层采用一致的目标和权限，具体 I/O 的完成由相应组件报告并在后序状态中体现。

### 读到旧包时，如何保留安全底线

副本数据库和搜索视图通常不会在同一毫秒切换，所以状态层规定可接受的请求，执行层再决定何时搬数据。若新状态认为某节点停机，既有客户端应尽快能被引导到其他分发器，而不是以不可控的方式继续写到它那里；若迁移目标尚在初始化，旧副本要等到新副本足够安全后才清理。`Bouncer` 等消费者根据状态对消息作出放行或拒绝，各层不必维护自己的手工应急名单。正确性由此依赖状态切换的边界，而非假设所有节点收到消息的瞬间完全相同。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="vespa-clusterstate-stale-route" data-kind="flow-chart" data-title="状态过期时路由保守处理的分叉图"></figure>

以下例子聚焦一台内容节点收到新状态时，本地数据和路由视图怎么换，而非一次真实在线实验。初始版本 v9 中节点一报告维护、节点二不可用；管理者在控制器端决定使用新版本 v10，使节点一进入退役、节点二进入有条件的可用状态后，保存为节点收到的状态包。旧版本当前仍负责回答已有请求，新包首先作为待激活值被接受，不是把 v9 的节点表原地改成 v10。

随后本地走激活路径，v10 成为当前包：`_nodeCount`、节点表、集群状态和分布位等成为一个相互对应的快照；需要更新监听器的组件重新读取节点状态，理想算法从这个版本开始重新筛选桶的候选。旧 v9 因此只在历史记录里保留用于观察；不能把 v10 的节点二放回 v9 的其他节点行来拼一个新状态。若中途控制器又推来 v11，本地可能合并掉尚未通知完的 v10，仅通知 v11 给剩余组件。已经执行完成的外部写操作不会被回滚，之后按新视图做判断；未完成的迁移也可能因这个更新改变方向。

数据处理结果还体现为两种拒绝。请求发给一个在 v10 中已不再拥有该桶的分发器时，它回带 v10 的状态，让客户端依据权威路由更正。发给在 v10 中将被移走、但仍可能承担旧工作的节点时，分发器可以回“过渡中”的忙碌而不是鼓励来回弹跳。原持有者的数据不会因为返回拒绝而立即清除；迁移目标也未必已经拿到完整副本。状态只让“谁可以继续做”的边界更清楚，存储层随后让实际副本逐步归拢。原持有者要在确认新副本安全后才回收，分发器还要看自己是否在理想名单里；这些事后核查都能指向同一传入版本，但都不等于新增了一条状态条目。

## 关键取舍

**下发决定，而非让大家各自观测后达成一致。** 控制器汇总不同噪声源并给状态定版本，使路由、归属和迁移指向同一个决定。代价是控制面成了发布链路上的必要协调点，其不可用会延迟新决定；节点无法从孤立的本地观测自行升级出一个合法新版本。

**广播整张快照或整包，而不是逐行补丁。** 接收者可先得到完整新值再决定是否激活，避免新节点值配旧集群位数这类拼合。代价是每次发送要携带可能与前一版相同的条目；压缩与省略只适合降低表示量，不能用来省去语义核对。版本包还能让控制器按节点跟踪确认，不必让每个组件反推受到哪些增量影响。

**维护与恢复不等于同时进入同一种“可用”。** 把节点状态细分并由调用者以 `oneOf` 选择，会让算法能按用途拒绝不同的状态，而不是只设一个开关。代价是代码里每处允许列表都成为业务契约，新状态若没有显式处理，可能会被漏掉或被错误地视作停机。

## 边界与常见误解

- 节点上报状态、控制器发布状态、某个组件看到的快照是三种数据。它们通常相互影响，却不是同一个对象；不能把上报显示在线直接当成已发布可用。
- `ClusterState` 本身没有发送监听者的功能。序列化、递归处理和查询只产出或读取值；广播、确认激活和请求拒绝发生在各自的协作组件。
- 没有显式条目的节点并不必然不存在。还需要看该节点类型在 `_nodeCount` 中占据的范围；超过范围的默认值是停机，范围内的默认值可以是 `UP`。
- 状态中包含容量和分布位数，不代表这些字段可以绕过分布配置。节点在该次状态中的容量能改变分数，而组树和副本预算来自另一份 `Distribution`；两者都要匹配调用上下文。
- 快照带版本，没有自动按时间报废的承诺。收到未来版本、乱序旧版本、尚未激活的版本，以及真正成为当前状态，是不同阶段，不能只拿版本数字的大小推断节点实际正在使用哪一份。
- “已请求迁移”不等于“新副本就绪”；“已不再在理想名单里”也不等于“旧数据已清空”。状态指示目标与约束，实际磁盘持有者必须由副本和存储状态另行确认。

## 源码落点

- `vdslib/src/vespa/vdslib/state/clusterstate.cpp`：`parse`、`getNodeState`、`setNodeState`、`serialize`，负责文本到值、默认状态和快照的定型。
- `vdslib/src/vespa/vdslib/state/nodestate.h`：`NodeState` 的字段、容量与启动信息，这些字段成为节点是否入选的输入。
- `vdslib/src/vespa/vdslib/state/cluster_state_bundle.cpp`：`getDerivedClusterState`、`getVersion`，解释基线、空间派生视图和包版本。
- `storage/src/vespa/storage/storageserver/statemanager.cpp`：`try_set_cluster_state_bundle`、`notifyStateListeners`、`enableNextClusterState`，处理版本校验、待激活与切换。
- `clustercontroller-core/src/main/java/com/yahoo/vespa/clustercontroller/core/SystemStateBroadcaster.java`：`broadcastNewStateBundleIfRequired` 与 `broadcastStateActivationsIfRequired`，把发布和激活分成两个阶段。
- `storage/src/vespa/storage/distributor/externaloperationhandler.cpp`：`bounce_with_wrong_distribution` 与 `bounce_with_busy_during_state_transition`，展示分发的状态反馈如何改变客户端和迁移请求。

## 参考

- [Vespa 集群状态与分发](https://docs.vespa.ai/en/content/idealstate.html)：集群变化中状态、节点可用性和分布的关系。
- [Vespa 运维中的集群控制器](https://docs.vespa.ai/en/operations/cluster-controllers.html)：控制器的选择与集群状态发布背景。
- [Vespa 节点状态参考](https://docs.vespa.ai/en/reference/node-states.html)：可用状态及其在集群操作里的语义。

## 与主核 / AI 的关系

主核的副本与租约各有自己的视图，Vespa 提醒将**决定的状态**和**已经完成的存储事实**分开：控制器可以决定某个候选暂时不再收新桶，但不会因此认为它的磁盘是空的。向量索引从内存热切换到磁盘可服务同样需要两阶段，让路由看见“马上可替换”，而不只盯着进程是否存活。AI 服务的副本扩展也可以把新版本状态看作统一权限表：新模型已在汇报中能响应，不代表它能正确承载旧数据的全部请求，必须在使用这份新视图前验证其实际就绪状态。


