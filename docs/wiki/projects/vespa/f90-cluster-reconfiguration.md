---
project: vespa
feature: cluster-reconfiguration
title: 集群重配置：待处理集群状态与版本激活
page_type: feature
schema_version: 2
refs:
  - path: storage/src/vespa/storage/distributor/top_level_bucket_db_updater.cpp
    symbols: [TopLevelBucketDBUpdater, onSetSystemState, onActivateClusterStateVersion, storage_distribution_changed_impl, remove_superfluous_buckets, process_completed_pending_cluster_state, activate_pending_cluster_state, enable_current_cluster_state_bundle_in_distributor_and_stripes]
  - path: storage/src/vespa/storage/distributor/pendingclusterstate.cpp
    symbols: [PendingClusterState, initializeBucketSpaceTransitions, shouldRequestBucketInfo, requestBucketInfoFromStorageNodesWithChangedState, requestNode, onRequestBucketInfoReply, merge_into_bucket_databases]
  - path: storage/src/vespa/storage/distributor/pending_bucket_space_db_transition.cpp
    symbols: [PendingBucketSpaceDbTransition, distributorChanged, markAllAvailableNodesAsRequiringRequest, updateSetOfNodesThatAreOutdated, storageNodeMayHaveLostData, DbMerger, insertInfo, removeCopiesFromNodesThatWereRequested, merge]
  - path: storage/src/vespa/storage/distributor/distributor_stripe.cpp
    symbols: [DistributorStripe, enableClusterStateBundle, cancel_ops_for_unavailable_nodes, legacy_erase_ops_for_unavailable_nodes, enterRecoveryMode, notifyDistributionChangeEnabled, read_snapshot_for_bucket]
  - path: storage/src/vespa/storage/distributor/stripe_bucket_db_updater.cpp
    symbols: [StripeBucketDBUpdater, read_snapshot_for_bucket, remove_superfluous_buckets, MergingNodeRemover, merge, update_read_snapshot_before_db_pruning, update_read_snapshot_after_db_pruning, update_read_snapshot_after_activation]
  - path: storage/src/vespa/storage/distributor/bucket_space_distribution_context.h
    symbols: [BucketSpaceDistributionContext, make_state_transition, make_stable_state]
---

# 集群重配置：待处理集群状态与版本激活

## 先讲个场景

集群管理员在节点清单里加一台内容节点，并调整分组树，理想归属随之变化。此时有一个控制端认为“已经配置好的集群”，各分发器手上仍保存着上一版集群状态，各内容节点还要接受一批持有信息回读请求。没有人希望集群先统一停止查询、等新分布估算完毕后再说；也没有人希望某台分发器先切换、另一台还根据旧状态选择写入目标，导致读旧表与新版本冲突。解决方式是让新版本在旁准备，各分发器先获得其所需的本机证据，再在一个由控制端驱动的阶段统一发布激活版本。

这里“拓扑再平衡”至少包含两件事：首先在内容节点之间安排理想副本该放哪、让多出来的持有份能在可见状态下核对；其次分发器的本地表、命令路由和节点故障处理要沿同一版本推进。数据从旧节点搬到新节点是维护层的后续工作；`PendingClusterState` 和 `TopLevelBucketDBUpdater` 先负责让替换版本的路由与数据库有足够的依据。

<figure class="wiki-viz" data-viz="vespa-reconfiguration-versioned-activation" data-kind="sequence-diagram" data-title="新拓扑变更：旧状态服务，新版本对齐"></figure>

## 一句话职责

`PendingClusterState` 收集新版本所需的内容节点持有信息并在本地形成过渡；`TopLevelBucketDBUpdater` 控制它何时合并、激活为稳定视图，并把故障节点的操作交给 `DistributorStripe` 处理。

## 机制是什么

### 版本切换之前，先确定“哪些节点值得问”

集群状态变化不等于每台机器都要从零上报。默认情形下，`PendingBucketSpaceDbTransition` 会看新状态下哪些内容节点启动时间更新、节点状态或磁盘状态有差异，再把继承自上一轮旧地图的节点加入本轮集合。它专门把上一轮收到但还没用完的旧地图传下去，避免一个几乎只有分布配置改变的事件不改变节点状态，却漏掉重新询问。分发器变动、分组继承关系变化、分布位宽改变等较大变化则扩大范围，有些路径直接要求所有可用节点重新报告。这里“请求哪些节点”是请求集判断，不是所有节点一起被锁。

### 控制端有一个对齐条件，分发器各自完成

源码把集群状态的处理拆为 `SetSystemStateCommand` 带来的版本准备，以及随后 `ActivateClusterStateVersionCommand` 带来的发布。不同分发器的具体进度可以先后不同。它们各自在本地记录一笔版本和一批尚未收到结果的请求；全部发出请求都已返回或已被延迟队列接收，且没有未发出的延迟请求，才能进入 `process_completed_pending_cluster_state`。真正切换功能则等控制端发出同一版本的激活命令。所以“收到新版本就切换”和“转换已完成就自动切换”不是两个等价说法，后者还取决于发布策略是否延迟激活。

<figure class="wiki-viz" data-viz="vespa-reconfiguration-activation-gate" data-kind="state-diff" data-title="激活是屏障：同一发行版本的差一拍"></figure>

### 数据表准备是可以重叠的两面

分发器准备新版本时，不一定先删完桶表再搬数据。`StripeBucketDBUpdater` 的 `_active_distribution_contexts` 与 `_explicit_transition_read_guard` 一起让读取者在过渡阶段各有快照：新状态下仍在库中的桶使用修改库，短暂只由旧状态路由的桶可以从只读库查。若在激活中旧视图仍可按本机旧状态定位，则有明确的读阶段转换；等到稳定状态建立用过同一套激活流程，不再把已准备待切换的上下文当成稳定上下文。这不是对跨桶并发做全体锁，它解决的是局部桶观察在版本变更时的衔接。

## 数据结构长什么样

### 新集群状态包如何变成几种视图

`PendingClusterState` 不只是存一个 `lib::ClusterStateBundle`，它还持有 `_prevClusterStateBundle`、`_newClusterStateBundle`、`_clusterStateVersion`、`_isVersionedTransition`、`_bucketOwnershipTransfer`、`_pendingTransitions`、`_node_features`、`_requestedNodes`、`_sentMessages` 和 `_delayedRequests`。前两套状态给差异判断提供上下文；后三组结构把“目前哪些请求在途、哪些是稍后重发、哪些已成功”区分为独立事实。`_requestedNodes` 在成功收到回复时被置位，但普通集群状态构造时的 owner 过渡与否另有标志，不能仅凭这一位就推断响应里有完整的数据副本。

| 结构 | 放置的数据 | 容易混淆的地方 |
|---|---|---|
| `PendingBucketSpaceDbTransition` | `_entries`、`_outdatedNodes`、`_prevClusterState`、`_newClusterState`、`_bucketOwnershipTransfer` | 过渡表不等于已经发布的稳定状态 |
| `_sentMessages` | 消息号映射到 `BucketSpaceAndNode` | 发送成功不是收到报告；它只说明请求已登账 |
| `_delayedRequests` | 单调时钟截止时间与目标 | 延迟重试的记录仍占住本轮未完成条件 |
| `_gathered_node_supported_features` | 从成功回复取到的节点能力位集 | 激活时与既有集合求并，不是按桶保存 |
| `OperationRoutingSnapshot` | 可路由或不可路由结果、读守卫与分布上下文 | 读的是哪个库和用哪个版本算是两问 |
| `_outdatedNodes` | 通过状态对比、继承或转换推断出来的候选节点 | 是发送候选集，不代表这些节点已接受请求或已回复 |
| `_active_distribution_contexts` | 按空间索引的活动分布上下文与数据库守卫 | 是服务读路的依据，不是另一份拷贝出来的完整桶数据 |

### 存储桶数据库的改动对象

`DbMerger` 保存本次回读得到的 `dbtransition::Entry` 列表，近似按桶键扫描写入修改库。`BucketCopy` 的值包括节点号、元数据和采集时间，因而同名桶、不同节点的新老数据可以分别决定。`BucketSpaceDistributionContext` 里同时保存分布、集群状态、默认空间集群状态与对应逻辑，有 `make_stable_state` 与 `make_state_transition` 两种构造。`invalidate_min_replica_stats` 等数据库统计进恢复模式后会暂时作废，旧统计不等于新配置已成事实。

### 同为过渡对象的三组输入

`PendingBucketSpaceDbTransition` 不仅保存新、旧状态和分布，还保存创建本轮请求时的时间戳。回读副本时同时记录所问节点、桶标识与采集时间，后面的删除旧描述和插入新描述都要参考这些字段。没有时间依据，一条慢到达的成功回复就可能把刚写入的较新元数据覆盖掉。`_gathered_node_supported_features` 则从回复另取节点能力位集，等激活时并入分发器已持有的能力；它不是按副本号保存的，也不是每条副本都必须相同的表。

## 怎么实现的

### 先产出未激活的待处理状态

`TopLevelBucketDBUpdater::onSetSystemState` 先看整包状态是否等同当前 active bundle；若没变直接略过。如果有新的 distribution 配置且控制端接管该配置来源，先调用 `storage_distribution_changed_impl(..., true)` 更新副本空间分布并按影响节点集生成一份待处理状态。这个参数是抑制回读发送，不是因为改分布不重要。代码注释把上下文说清楚：节点在控制端还没发新版本的状态时，拿旧集群状态回报的桶视图会被版本错配；所以先暂存分布变化、算出需要发请求的节点，马上创建的正式状态再复用这些节点。

后续再调用 `remove_superfluous_buckets` 处理当前稳定状态不能继续持有的桶，并构造对应的待处理状态，判断是否可以立即完成。注意处理顺序不是“先挂待处理表，再盲扫所有桶”，而是避免用一份还没准备好的待处理视图匆忙覆盖旧视图。

### 节点差异与旧地图的合并

`PendingBucketSpaceDbTransition` 构造时将 `_bucketOwnershipTransfer` 初始化为传入的 `distributionChanged`，当 `distributorChanged()` 真时强制设为真。它检查分布位数是否变化、本分发器是否由 DOWN 起步、同组分发器是否离开，或某组是否失去所有分发器。ownership 变化会让 `markAllAvailableNodesAsRequiringRequest` 把新状态下的可用节点列全；否则用 `updateSetOfNodesThatAreOutdated` 找 `storageNodeMayHaveLostData(index)`、`storageNodeChanged(index)` 的节点，再追加继承的地图。前者比较新、旧 `NodeState::getStartTimestamp`，后者 `oldNodeState.similarTo(newState)` 不一致才走，比较覆盖盘状态。

`initializeBucketSpaceTransitions` 对每个空间构造过渡对象，若该轮需要且没禁止发送，就调用 `requestNodes`。`requestBucketInfoFromStorageNodesWithChangedState` 遍历 `_outdatedNodes`，仍要检查新状态下节点是 up 而不是只凭旧地图；DOWN 的集群或者本分发器 DOWN 的请求会被 `shouldRequestBucketInfo` 跳过。通过检查的请求逐空间而不是扁平成任意点集，随附 `newClusterStateBundle.getDerivedClusterState(space)` 与 `distribution.getNodeGraph().getDistributionConfigHash()`。这样内容节点可以知道问的是哪个状态派生视图与哪张拓扑，而不是解析一条无版本的“请给我全部桶”。

### 响应并不直接改生产桶表

`requestNode` 将 `RequestBucketInfoCommand` 轻轻挂到 `_sentMessages` 后发送，用的是高优先级和有超时上限；待接收的响应本身并无“立刻更新”副作用。成功回复的 `onRequestBucketInfoReply` 先在已发出表里查消息号，不能识别的旧回复会被上层忽略；找到后记录 `setNodeReplied`，交给对应空间过渡，从条目构造采集时间同源的 `BucketCopy`，并保存节点支持的能力标志。`_sentMessages` 在这里被移除，进度才可能推进。失败回复不以 `done` 令本轮通过，而是加入 `_delayedRequests`，同时记录失败、拒绝的统计；重发发送的是新的命令记录，不只把一个迟到请求的返回塞进去。

延迟用单调时钟以一百毫秒为间隔作调度参考。`resendDelayedMessages` 在当前时间超过队首截止时取出请求重发。`_pending_cluster_state->getOutdatedNodesMap()` 在构造后可以传给下一次处理，因为还没有做得好的空间也仍值得再问。存在未完成当前请求的延迟项时，`done()` 为假；状态被新命令抢先替代时，旧回复无法在当前待激活表匹配，但正常路径会尝试回复旧 cluster state 命令，使控制端不必将失落的老响应永远等下去。

### 待处理簿在启动与完成时的策略差异

从 `SetSystemStateCommand` 创建的对象，`_isVersionedTransition` 为真；从本地分布配置改变创建的对象，走另一个构造，`_isVersionedTransition` 为假，ownership 标记初始为真。前者在 `process_completed_pending_cluster_state` 里如果 `isDeferred()` 为真，就只把命令送下链路一次、清除内部命令，等待专门激活。外部请求在激活前如何受保护由外部处理器决定：仅由分发器自己处理更新了分布，不是控制端状态消息的同一种发布。

`onActivateClusterStateVersion` 只有在当前版本等于命令版本时才推进：待处理表已完成则取全条纹访问守卫后激活，尚未完成则报错并回传实际版本零，使控制端重发；版本不同则回传那个实际版本。没有匹配待处理表时，非延迟配置里普通重发不会触发切换。这样版本一致性变成了一笔可回传的状态，而不是盲目广播假设。

### 激活顺序：先把动作送下，再换本机稳定视图

`activate_pending_cluster_state` 把每空间的回读结果合入桶数据库。对于版本化过渡，随后才在分发器与各条纹上启用新 bundle，并把命令消息送下；加入支持特性并更新读视图；重置待处理状态、清过期节点地图、清只读库，并记下切换耗时。对于纯粹分布配置变更，则调用 `notify_distribution_change_enabled`，进入恢复扫描，而不虚构对应一个控制端版本等待它来激活。

`enableClusterStateBundle` 不把旧状态丢掉：它在 `DistributorStripe` 里先在本地设置 `_clusterStateBundle`，再 `propagateClusterStates()`，`enterRecoveryMode()`。若启用操作取消，则调用 `cancel_ops_for_unavailable_nodes(old_state, state)`；否则使用管理操作的清理路径。新状态中不可用且找不到分组映射的节点都要处理，不仅按 down 判断；节点列表与分布配置不是原子刷新，所以“已消失的编号仍可能留旧命令”。取消把业务侧对客户端操作的映射与服务端 in-flight 管理动作分开考虑：分发器要保持客户端命令的对应，使迟到或连接状态变化仍能沿原 operation owner 收尾。

### 回复到达时，先保住更新的元数据

`PendingBucketSpaceDbTransition::DbMerger::merge` 把采集时间与库条目的时间放在同一判断里。对于发给被问节点且 `nodeIsOutdated` 的旧副本，只有当库内副本的时间小于本轮创建时间，才允许从这个节点去掉描述；命令发出后收到的新元数据，不能因为回复来晚了就被扫没。`insertInfo` 只拿出新增加或 `BucketCopy::BucketInfo` 有差异的条目，然后 `addNodes(copiesToAddOrUpdate, order, TrustedUpdate::DEFER)`，其中 order 是根据本轮新状态与新分布调用 `getIdealStorageNodes` 排好的。最后若还有条目，才 `updateTrusted()`。全有反复重建校验的代价，代码用延后状态更新来减少“暂时只剩一份而马上又来一份”的误判。

`addNodes` 的排序权在分布，它和 f87 中处理实际参与的副本集合是两个层：这里准备数据库描述，f87 的合并操作才决定节点实际读写源或接收份。一趟新状态并不保证立刻全量搬运已完成；它在屏障之后给维护调度器一张新的理想表，后续的 `SynchronizeAndMove` 仍必须看队列、挂起状态、节点和容量再实际执行。

### 过渡视图为何不是一次性改到最终状态

`StripeBucketDBUpdater::read_snapshot_for_bucket` 从当前 `BucketSpaceDistributionContext` 查桶。`bucket_owned_in_active_state` 不在旧职责范围时不路由，不为了新状态就随意扩大旧视图。若本桶在可修改库中尚无回读描述且未启用 stale reads，也返回不可路由，而非查一份空库后假装桶是空的；`stale_reads_enabled` 有业务边界，不代表正常路由总允许旧服务。桶在当前状态可路由但已从修改库剔除，时读只读库或其显式快照；否则读对应该空间的可修改数据库 guard。

在 `onSetSystemState` 移除超余桶前，代码先取得各空间的显式读守卫，给旧视图留下这一版数据库。移除逻辑 `MergingNodeRemover` 先看本分发器是否拥有该桶：不再属于自己的桶从修改库删，视发布原理决定是否暂存只读表；它不把已离开本分发器职责的桶当作本分发器需要落地的迁移。对仍然自己的桶，若节点不在新状态的可用集，或分布配置中不再有能组织它的位置，它会过滤剩余可用持有者；剩空则跳过条目并报告文档可能不可用，绝不记成“副本已迁好”。新的过渡上下文是 `make_state_transition`，激活之后是 `make_stable_state`。因此读视图的变化和控制端的版本屏障共同支持“换归属不意味着旧视图立刻抹掉”。

### 异步擦除与故障后的维护重启

`remove_superfluous_buckets` 可能漏掉某些节点，再进入回读把新版本接入表。之前写入的业务命令、分配与已发出的维护请求可能正在各满条纹的 tracker。`DistributorStripe::enableClusterStateBundle` 在开启取消配置时，会针对新状态中 unavailable 节点收到取消通知。它遍历旧、新最大节点编号，检查节点状态和 `getGroupForNode`；不可用或组无位置时清除 pending tracker 并触发该节点的取消处理。旧实现则仅按 DOWN 清管理收件箱。不能把老配置设为启用取消时仍视为同样语义；代码保留了这两条路径。无论哪条，该动作都不是保证内容节点没有收到命令，而是使分发器不在视图改变后继续正常调度已失去依据的操作。

`enterRecoveryMode` 把调度模式切成恢复、丢弃旧扫描累计、清无效内部数据库依赖统计。下一次本机桶扫描完成后才能给控制端可信的汇总。否则新视图还没检查完时汇报数据量或最小副本状态，会把旧图的数张冠李戴给新图。这解释了为何激活后一段时间还会见到恢复状态，而不是切换版本就保证所有计数即时生效。新状态中的 departed 节点和组拓扑也可能让典范份被算到不同的组，原理想份清除和新理想份的维护补位在时间上错开。

<figure class="wiki-viz" data-viz="vespa-reconfiguration-bucket-diff" data-kind="matrix-grid" data-title="新旧桶归属：读旧快照与写新表不一定同拍"></figure>

## 一次操作里数据怎么变

假定稳定集群中三个存储节点分别处于正常状态，桶 3/1 在节点零与一上有报告。管理员把节点二放进组内并改变分布。新状态启动时，分发器会按影响节点问对应内容节点“你这个版本下的桶持有信息”，回答进入 `PendingBucketSpaceDbTransition::_entries`，不是立即往修改库灌。收到第一张成功回复，内存里的请求仍可能还有别的等待项；如果本轮被延迟发布，控制端只收到处理进程已完成的通知，没有权限自行让本地视图前进。

等到激活命令到达，并验证待激活版本与请求的版本一致，`merge_into_bucket_databases` 才让条目经过 `DbMerger`：先删除那些满足请求过时与采集时间的旧描述，再按新状态理想序插入有变化的副本，更新信任标志。与此同时，稳定上下文替换成新状态的分布计算视图。随后本轮才允许正常维护，对理想份缺少的位置安排合并，把旧节点故障不再需要保留的副本与迁移动作交给 f87 的结构处理。若激活前另一版本抢先到达，旧命令可能被送回 reply、旧回复会被丢弃；这轮没有“两版混合计算”的授权。

网络故障时表也可以变化，但方向是保守：节点被异常标记使原路由的某些旧持有者不可用，UA/维护策略可以停止给它们新分配；重复命令、延迟回报和待合并状态记录先由 tracker 和 checker 阻止或提示，不能把未返回的写按成功副本算入新布局。例如一个未判别成功与否的旧 PUT 仍可能在原目标写入，分发器需要保留相应 operation owner，等待返回或业务层的重试幂等性按协议处理。重新激活后，恢复扫描会确保新状态的可服务性由实际扫描而不是旧统计声称达标。

## 关键取舍

**准备与生效分开。** 版本化变化让所有分发器先才作好本机数据库，再等中央授权。它多了网络轮次和滞留延迟，却避免控制端发布时还盲信任意节点已经收齐。分布配置变化另走本地文件路径，`_isVersionedTransition` 区分了二者，无关的状态不等同于必须延迟控制端的状态。

**把过渡处理当成可存储的读取状态。** 修改库和只读库分开，把还没激活的桶读描述隐去，使用显式守卫和读取时的上下文，能把旧桶短时间留在视图中。代价是读者必须同时理解所属分布状态、库和为什么不可路由，不能仅以 BucketDatabase 行是否存在为依据。

**允许空档但让它显式可见。** 对节点离开、分布不再覆盖旧节点的桶，删除失效副本描述有保守与报数逻辑。当桶没有剩余副本时，服务目标是让不可用显露、不自动把别的里桶数据冒充它。`is_distribution_config_change` 可迫使完整检查，普通状态则有时因为不可能移除持有者而省去桶库扫描。

## 边界与常见误解

**“配置变了，集群马上就按新理想分布在搬迁。”** 先过人下的请求集与信息合并，再入稳定路由和调度。理想节点有可用性也还可能维护和限流。新状态中的一个点不是一次成功的拷贝，也不可能因为已过激活而说某桶数据已经在所有理想节点完整落地。

**“所有变更都等控制端显式激活，或者立刻激活。”** 版本化集群状态可能延迟，但本地分布 config 的 `_isVersionedTransition` 是假，完成即通过 `notifyDistributionChangeEnabled` 进入调度；无延迟状态也能在完成后立即激活。不是同一启动入口，也不是同一个版本来源。

**“一条命令带着新集群状态，可以直接删所有旧表或取消所有请求。”** 读取有阶段快照；对已从修改库剔除的桶能从只读库服务，对不只在本状态职责范围内的桶返回不可路由。取消操作还有 release 开关的启用策略，取消针对节点不可用或在分布中消失的相应命令，不会等于向内容节点发送一个全球统一撤销。

**“pending 完成是分布式事务全体提交。”** `done()` 只看本地待收及延迟消息队暂空；各分发器先后到此点，控制端再通过明确版本激活。另一个版本可以抢占，所以旧回执的艺术不是保证，激活前还要核对实际版本。若路由与集群状态不一致查看本机扫描是否完成，恢复模式正表示统计仍不可信。

## 源码落点

| 符号 | 文件 | 在路径上的作用 |
|---|---|---|
| `PendingClusterState::initializeBucketSpaceTransitions` | `storage/src/vespa/storage/distributor/pendingclusterstate.cpp` | 为每个空间形成新状态过渡与会话请求 |
| `PendingClusterState::onRequestBucketInfoReply` | `storage/src/vespa/storage/distributor/pendingclusterstate.cpp` | 成功累积、失败延迟，维持待处理状态 |
| `TopLevelBucketDBUpdater::onActivateClusterStateVersion` | `storage/src/vespa/storage/distributor/top_level_bucket_db_updater.cpp` | 校验版本与完成条件，处理失配回报 |
| `TopLevelBucketDBUpdater::activate_pending_cluster_state` | `storage/src/vespa/storage/distributor/top_level_bucket_db_updater.cpp` | 数据库合并、上下文发布和清理 |
| `PendingBucketSpaceDbTransition::DbMerger` | `storage/src/vespa/storage/distributor/pending_bucket_space_db_transition.cpp` | 新读回与旧描述的时间、信任更新 |
| `DistributorStripe::enableClusterStateBundle` | `storage/src/vespa/storage/distributor/distributor_stripe.cpp` | 状态切换与未可用节点的处理入口 |
| `StripeBucketDBUpdater::read_snapshot_for_bucket` | `storage/src/vespa/storage/distributor/stripe_bucket_db_updater.cpp` | 按新旧状态与库选可路由观察 |
| `BucketSpaceDistributionContext::make_state_transition` | `storage/src/vespa/storage/distributor/bucket_space_distribution_context.h` | 准备过渡阶段的分布上下文 |

## 参考

- [Vespa 仓库](https://github.com/vespa-engine/vespa)：依据分发器状态更新实现核对符号、顺序与失效分支。
- [Vespa 文档](https://docs.vespa.ai/)：官方入口；版本、恢复状态和具体管理配置应以所读源码版本为准。

## 与主核 / AI 的关系

与主核的分片路由相比，Vespa 这里把版本准备与路由发布分开，并且保留稳定、过渡、待用三种观察，而不是在调度器无撤销时主线程强行切换所有路由。AI 在线检索扩节点时，常见做法是先让新索引分片追平，再切换查询路由；Vespa 在这之前还要统计各节点持有、确认数量、让维护调度在新的期望下继续补齐。状态可以因取消与节点异常而反转，不当承诺跨空间全局快照。判断一次改动是否完成，需要激活版本、恢复扫描、后续维护分别成立的证据。
