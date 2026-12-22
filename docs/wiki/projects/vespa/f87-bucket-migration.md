---
project: vespa
feature: bucket-migration
title: 桶迁移：MergeBucket、源副本清理与副本门槛
page_type: feature
schema_version: 2
refs:
  - path: storage/src/vespa/storage/distributor/operations/idealstate/mergeoperation.cpp
    symbols: [MergeOperation, generateSortedNodeList, addIdealNodes, addCopiesNotAlreadyAdded, onStart, onReceive, sourceOnlyCopyChangedDuringMerge, deleteSourceOnlyNodes, shouldBlockThisOperation, estimate_merge_memory_footprint_upper_bound]
  - path: storage/src/vespa/storage/distributor/operations/idealstate/mergeoperation.h
    symbols: [MergeOperation, generateSortedNodeList, shouldBlockThisOperation, isBlocked, deleteSourceOnlyNodes, _mnodes, _infoBefore, _removeOperation]
  - path: storage/src/vespa/storage/distributor/operations/idealstate/mergemetadata.h
    symbols: [MergeMetadata, _nodeIndex, _sourceOnly, _copy, checksum, trusted, source_only]
  - path: storage/src/vespa/storage/distributor/operations/idealstate/mergelimiter.cpp
    symbols: [MergeLimiter, EqualCopies, Statistics, limitMergeToMaxNodes, addNodes]
  - path: storage/src/vespa/storage/distributor/statecheckers.cpp
    symbols: [SynchronizeAndMoveStateChecker, check, merging_effectively_disabled_for_state_checker, DeleteExtraCopiesStateChecker, removeRedundantEmptyOrConsistentCopies, enoughCopiesKept, copyIsInIdealState, bucketHasNoData, check]
  - path: storage/src/vespa/storage/distributor/operations/idealstate/idealstateoperation.cpp
    symbols: [IdealStateOperation, checkBlock, MAINTENANCE_MESSAGE_TYPES]
  - path: storage/src/vespa/storage/distributor/pending_bucket_space_db_transition.cpp
    symbols: [PendingBucketSpaceDbTransition, DbMerger, insertInfo, removeCopiesFromNodesThatWereRequested, merge, merge_into_bucket_databases]
  - path: storage/src/vespa/storage/distributor/stripe_bucket_db_updater.cpp
    symbols: [StripeBucketDBUpdater, MergingNodeRemover, merge, remove_superfluous_buckets, update_read_snapshot_after_activation, read_snapshot_for_bucket]
---

# 桶迁移：MergeBucket、源副本清理与副本门槛

## 先讲个场景

集群原来让节点 0 与节点 1 持有桶 4/2 的副本，现在节点 2 应替代节点 0 成为首选持有者。应用不关心谁来处理“搬迁”，只希望命中文档、插入新文档、并继续查询旧内容时不要出现空窗。分发器需要既让节点 2 收到旧数据，又让节点 0 在数据还不确定被收齐之前继续保住一份；当节点 2 已拿到数据后，多出来的节点 0 也不能永远留在副本表里。

这就是桶迁移在 Vespa 中的实际形态。副本迁移不使用“把桶的所有权字段从 A 改成 B”这个原子动作。分发器先根据集群状态与分布策略得出副本应该放哪里，再借助合并命令让内容节点汇合文档，读取回复后持续调度，最后让额外副本经过单独的条件检查被去掉。

另一个场景是迁移执行到一半，新节点遇到长尾网络故障，旧副本已经完成合并，分发器却迟迟收不到回复。此时如果凭“新节点属于理想集合”先删旧副本，服务就少了一份确定可用的数据。若随后某台理想节点维护下线，之前多留的那份恰好可能重新变成必需副本。因此这里需要把三种决定分开：这次命令有哪些节点参与、元数据的过渡视图何时允许替换、以及多份副本在哪个条件下可以主动删除。

<figure class="wiki-viz" data-viz="vespa-bucket-migration-copy-to-cut" data-kind="step-machine" data-title="桶迁移：从副本汇合到源副本清理"></figure>

## 一句话职责

以 `MergeOperation` 把旧源与目标的新份并发汇合，在 `SynchronizeAndMoveStateChecker` 的维护计划中把副本补向理想集合，再由 `DeleteExtraCopiesStateChecker` 与合并操作自身的回复检查决定何时清理源副本。

## 机制是什么

### 这里的迁移是期望、真实副本与维护动作三层

底层 `Distribution` 把桶 id、状态与节点图变成理想节点列表；`BucketDatabase` 则列实际报告存在的内容副本。两者之间往往有差距。合并操作既不假定目标已有桶，也不假定源不在理想节点；它先构造可参与本次汇合的节点列表：从理想节点中找出已有副本，再把其余实际持有者作为额外参与者加入。新目标没有记录时，可以在操作的临时记忆中先给定一个最近创建的副本描述，而不是提前在数据库里伪造一个被读到的完整副本。

### 复制与移除分两次决定

合并回复成功只证实一次命令的返回。源副本的删除放在回复后的检查里，使用单独的 `DeleteBucket` 命令；这条命令还会检查计数器、来源只读约束与阻塞条件。遇到新集群状态或有一份源在合并期间发生变化，维护逻辑可以留下多余副本等待下一次检查。因此保存多一份，是正常状态；看到等价 checksum 就直接把源删掉并不符合这些函数。

### 合并并非单纯从一个节点拖文件

多个副本检查不是只看“有没有桶”而是找缺失的理想位置与不同步的副本。节点间用合并功能把文档汇到一份一致的集合，源头与接收者可能都参与；但这不意味着允许任何一份副本先改写。理想排列、source only 标记与有界参与数量共同决定这次可以收进哪些节点。

## 数据结构长什么样

### 副本表、理想列表与元数据三份对象

`BucketDatabase::Entry` 的 `BucketInfo` 存节点副本列表，每个 `BucketCopy` 携节点号、校验值、信任与时间相关属性；`MergeMetadata` 用 `_nodeIndex`、`_sourceOnly` 和指向 `_copy` 的短生命周期指针给某次操作标出角色。`_copy` 指向 `newCopies` 数组或数据库条目，调用不应把它误当成永久索引。`checksum()`、`trusted()`、`source_only()` 是排序与判断用的访问函数。

| 对象 | 在这次迁移里表示什么 | 不表示什么 |
|---|---|---|
| `BucketCopy` | 分发器已知某节点的副本元信息 | 不会替内容节点提交文档 |
| `MergeMetadata` | 对本次汇合参与者与源只读的说明 | 不是另一份存储，也不是持久化副本 |
| `_infoBefore` | 发合并命令前的桶内副本信息 | 不能拿来证明中途没有新写入 |
| `_mnodes` | 已经发出或准备发出的 `MergeBucketCommand::Node` 标记 | 不代表每个节点都已经完成 |
| `_removeOperation` | 合并成功后建立的源移除子操作 | 不会在同一调用中省略维护阻塞规则 |

### 分发队列如何收窄合并规模

`MergeOperation` 持有默认十六节点的 `_limiter`。`generateSortedNodeList` 先收集 `getIdealStorageNodes(state, bucketId, "ui")` 中真实存在的副本作为不可标成 source only 的集合，再把其余实际副本附加进去，先来者若是前 `redundancy` 个则保留非只读，后面的标记 `_sourceOnly`。需要注意，生成名单过程中还会沿实际副本原始顺序决定谁可删，而不能只从当前集群状态“理应在哪里”来推导旧源的位置。

如果候选比上限更大，`MergeLimiter::limitMergeToMaxNodes` 根据复制品的 `checksum` 建 `EqualCopies` 组。只有既 `trusted()` 又非 source only 的副本计入这个选择器的 trusted count；离谱的是，普通副本可能包含一些不在单个校验组里的桶变体，轮转选组可以带进更多不同变体。有 trusted 时，它保留一个可信副本，再从未挑成员中轮转补足；最后稳定排序把 `_sourceOnly` 放在后。这个限制只是单次命令参与集的上界，并非选择器宣称的“检查过多少项”上限。

### 清理与检查输入

`IdealStateManager` 遍历自己的 checker 列表并生成最高优先级的维护工作。同步移动 checker 会调 `checkForNodesMissingFromIdealState` 和 `checkIfBucketsAreOutOfSyncAndNeedMerging`，把节点集合交给 `MergeOperation`。额外副本 checker 单独遍历桶内每份副本，保存 `keptIdealCopies`、`keptNonIdealCopies`，用 `copyIsInIdealState` 判断是否是活跃或退役维护中的节点；一致性、活跃身份，以及有没有最近创建还没有合并的空份，都是能否删的决定项。

## 怎么实现的

### 找真实副本，不把理想状态当成迁移凭证

`SynchronizeAndMoveStateChecker::check` 先排除合并被禁用、桶处于不一致分裂、存在维护节点、理想节点在 pending 状态不可用，或者所有副本无效的桶。这些前置条件让“迁移”不会在正在准备的状态上抢跑，也避免给维护中节点发操作。`MergeNodes result(c.entry())` 后面才收集缺理想节点的信息与不同步信息。如果维护动作只是补位而不是打补丁，checker 的结果是 `needsMoveOnly()`，那么它匹配较低调度优先级；复核合并和普通背景迁移有各自的维护优先级。

`MergeOperation::onStart` 重新从当前 `BucketDatabase` 获取桶。不存在则把 `_ok` 设假并结束；不依赖调度器取出 checker 时那份旧快照。对于请求里列出的每个 node，若没有数据库副本，造一条 `BucketCopy::recentlyCreatedCopy(0, node)`，把它暂存在局部 `newCopies` 中；已有的拿真 `BucketCopy`。`_infoBefore` 此时取整条桶信息、不是下一时刻的。然后名单重新调用 `generateSortedNodeList` 做排序和数量削减。

这段顺序有一个重要区别：检查器给出“哪些节点要搬”的意图，合并启动时再根据当前实际副本表与集群状态作最终部分重排。状态可能在排队间改变，因此不能把 checker 的节点列表当成无条件发出的命令列表。若最后少于两个参与者，操作直接失败并记录只有一个副本可用；复制不靠一条从源到目标的神秘单边命令完成。

### 可读源与目标的可读源不是一回事

标记为 `_sourceOnly` 的副本能提供已有文档，但不该成为普通可写副本的替代者。结果清理会让它从副本表消失，如果此期间它的元数据已经改变，删除就没有可靠依据。onReceive 的成功分支随后读取新的桶条目：桶消失直接结束；存在则 `sourceOnlyCopyChangedDuringMerge` 看 `_mnodes` 内每条 `sourceOnly` 的副本。它使用先存储的 `_infoBefore` 与现 `BucketCopy::consistentWith` 比较，有变就置失败、增加 source_only_copy_changed 指标并结束，不继续删。

对于非 source only 的旧副本，虽然也拿到合并结果之后参与清理判断，代码并没有对它们逐个采用这套一致性阻断；它们的删除资格主要由删除那一刻的 `DeleteExtraCopiesStateChecker` 决定。一个常见的误解是“所有参与的源都一样处理”，实际只有 source only 会经 `deleteSourceOnlyNodes` 单独列入删除命令。

### 清单的组成与合并上限

`addIdealNodes` 先在理想节点中和现存节点按编号匹配；没有数据库记录的节点根本不会在这里加入，因为这份入参来自实际持有者，目标空副本由前面的暂时占位作为候选。因此不是任何集群状态里的理想节点都会在这一轮立刻被写入。理想副本若是空位，需由其它维护阶段或在后续检查时考虑创建；代码明确没有在这里做“凭一个桶号直接往无数据节点建立全量文档”的工作。

`addCopiesNotAlreadyAdded` 才把不在结果里的其它实际副本追加；追加时按 `result.size() > redundancy` 标记 source-only。注意这是按最终列表序号决定，而不是说每台不在理想集合的节点总有只读权限。结论是一个合并里理想集合内已经有几个真实份，就会决定后面哪些多余份成为本次可被移除的候选。`MergeLimiter` 再剔除部分副本时，可能使某个具体的源没有被本次选择，这是正常结果；检查器会再次规划后续工作，清理只能针对本次 `_mnodes` 里标了 sourceOnly 的节点。

合并估计内存时，`estimate_merge_memory_footprint_upper_bound` 按 `checksum` 去重加副本已用文件大小，以最坏不重叠相加，再与最大期望合并块大小比较；当一份副本仅含一个文档时，该单文档大小不被这个合并块上限压低。这是对内存上界和单文档例外的估算，不是判断副本完整性的承诺。

### 先发合并，再由回复触发子操作

`onStart` 产生的 `MergeBucketCommand` 附有 `getBucket`、`_mnodes`、唯一时间戳、集群状态版本和内存预算。默认发送到节点集合中最小节点序号的节点，避免转发链锁倒序；所有参与者都支持无序链时才会设 `set_use_unordered_forwarding(true)`。消息超时设为一小时，防止挂起的节点一直占着合并。发送流水之后，真正的副本一致性要看异步回复，不是发送即确认。

`onReceive` 在存有 `_removeOperation` 时，把消息先送子命令。它完成时按子命令 ok 决定本操作结果，并记录 source_only_copy_delete_failed。这种两段式对象没有额外持久共享的迁移任务表；它只是以内存中的操作对象持有 send 后的参数和正在走的下一个子动作。

### 在取消与失败中保全仍可能需要的副本

如果合并的发布取消范围 `_cancel_scope.is_cancelled()`，即便收到的 reply 是成功，也会将 `_ok` 标为假、不进入删除流程。这个判断理由写得很明确：某个之前是只读源的节点，可能因其他理想节点不可用现在重新进入必要的理想集合；在这种不完整视图里删错源比暂时多一份危险。失败结果可能是 busy、关键维护失败或非关键失败，流程记录相应信息后结束，不能当成功把源去掉。

`DeleteExtraCopiesStateChecker::check` 是删副本的第二道思路：无效副本存在、含维护理想副本、桶没有文档或副本数还不超过 redundancy、最近空副本等情况都不安排这项清理。既非空且可超过定量的桶，`removeRedundantEmptyOrConsistentCopies` 逐份判断，达到 `keptIdealCopies + keptNonIdealCopies >= redundancy` 并且不是 active 的同步额外副本可以排队 RemoveBucket。这并不能保证任意时刻副本表都绝不少于冗余：重建、待同步的空位、有效副本损坏需要先处理等边界之下，代码的安全侧是“不够就不主动删”，而不是每次守恒的直接证明。

### 后台反压与清理时机

`MergeOperation::shouldBlockThisOperation` 把 feed 写入消息列入阻塞来源；`IdealStateOperation::checkBlock` 又会查看桶的阶段顺序器、pending cluster state、以及成员节点的待处理消息。合并检查尽量避免与同桶的写同时跑到结果清理阶段。`isBlocked` 对普通桶还会检查节点是否 busy，但是 global 空间的桶优先绕过 busy 这一条件，避免高优先级桶被普通限流饿死。

`deleteSourceOnlyNodes` 先找本次 source only 且当前数据库仍存在的副本，不存在无需发送删除。它构造 `RemoveBucketOperation`，在真正发送前 `operation_sequencer` 可让它被后来的队列或其它在途动作挡住。这个阻塞情形不能当成失败后可盲重试；源可能已被删，必须读取维护状态核对。原代码甚至把删除操作的调度优先级压到不高于普通 feed 的 120，防止清理源抢占正常写入；清理处理是一个受控命令，不只是“多出来立刻丢”。

### 用过渡快照承接数据库修改，而非瞬间广播旧退役点

新状态生效时，`PendingBucketSpaceDbTransition::DbMerger` 更新数据库副本；它删旧副本时依据所请求节点是否过时以及该副本时间是否早于本次请求。刚请求之后写入的元数据不能被旧的过时回复直接覆盖。合并与新副本的 `BucketCopy::BucketInfo` 只有在尚未存在或有差异时加入，并按新状态的理想顺序放入记录，同时延后 `TrustedUpdate`，最后再更新条目。这个细节保证描述节点上有什么的读回与一条正在收尾 merge 的回复能够干拢对表。

在分发器切换的瞬间还可能在将来收到的查询里看到已经不在当前状态里的桶。`StripeBucketDBUpdater::remove_superfluous_buckets` 使用 `MergingNodeRemover` 抽掉非本分发器或属于不可用节点的桶；如果有待显示的旧状态，不能立即把旧条目删光。它把移出的桶暂存到只读库，并借 `update_read_snapshot_before_db_pruning` 持有的快照保护这段边界。状态激活后稳定读视图才替换这个过渡视图，可继续按当前状态查副本。因此上层看到的是读快照代次切换，不是收到一条 merge 回复后就认定了全世界的写入已经结束。

## 一次操作里数据怎么变

先用一个明确例记住：桶 4/2 在节点 0、1 有原副本，新状态理想为节点 2、1，redundancy 为 2。检查器先从 p1 与 p2 得出目标集合；节点 2 尚不存在，进入节点列表时有暂时空副本。`onStart` 将实际参与的份编号重排，旧节点 1 在理想列表里非 source only，旧节点 0 成为额外源，后来写成功只证明合并结束。

收到成功 reply 后，分发器看当前桶：源 0 的信息没有和 `_infoBefore` 矛盾，取消也未发生，因而发送只针对源 0 的 `DeleteBucket`。删除成功时，删除响应改变数据库的副本集合，接下来维护扫描按删后状态继续；若删除被挡、目标不可返回或源变动，源暂时保留，它是否还属于理想副本以下次集群状态读回计算，而不是把这次对象中一成不变的目标当成永久的理想节点名单。冗余清理由另一个 checker 根据当时份数选择，看到额外源并不自动把它送出队列。

更广的边界是分桶状态变更：先由 UPDATER 从内容节点回读哪些副本存在，然后在分发器约束下替换或保留条目，清理只清已证实可从活跃集合退下来的通知。内容节点之间一边合并一边还可能接收新消息；有些新写入位于某副本，所以最终合并后并非所有历史聊表的时间戳仍不变。用于一个操作的内存 `_mnodes` 与 `_infoBefore` 只用于保护那条源的删除，不能当作跨桶事务快照。

在状态发布阶段，`onStart` 先把节点按实际持有情况组成集合，再追加空目标与标记旧源；命令离开分发器时集群状态版本随它带去。内容节点之间的汇总与分发器发送删除之间并不共用一次全局锁：分发器保有读快照和回复入口，后端可以在后台完成搬并入返回成功。收到成功回执以后，先查这份字典是否仍是原来的桶、源描述是否发生过变化，再判断是否已被取消，只有这些证据都支持时，额外的只读源才进入独立的删除阶段。合并的计量、命令优先级和删除的优先级是不同对象，也只是控制流量与抢占的工具；它们本身不保证某一刻数据库的副本数精确等于理想值。

<figure class="wiki-viz" data-viz="vespa-bucket-migration-ownership-states" data-kind="collection-state" data-title="桶的归属记录与副本数：把操作拆开看"></figure>

<figure class="wiki-viz" data-viz="vespa-bucket-migration-abort-fork" data-kind="flow-chart" data-title="合并不得报成功，清理不能越权"></figure>

## 关键取舍

**让内容节点完成数据移动，分发器只调度。** 分发器不拿桶里所有文档重发一遍，合并让已有副本互相比对。代价是回复、合并限流与重试本来就不是零等待；愿景归属变化不代表数据在发出一条命令后就全部可查。用独立清理让故障窗口内仍留有源，拿到内容节点确认后才减少持有数。

**有界合并而不是一次性纳所有源。** 节点数过多时全参与会放大内存与消息成本；`MergeLimiter` 选择参与者，但保留副本校验和不同的候选，以免只挑相同副本白白浪费。代价是限制会造成多轮，所以选择器不是所有 plans 的最终状态；下一次由 null 或桶扫描进行调度。

**保守删除而承认非硬不变量。** 源变动、合并取消、维护节点或有效副本不足都让清理让路。真正的顺序是先确保服务与可恢复，再达到理想的额外副本数。这种策略有时留下违反精确理想副本数的短暂状态，也会让指标看见“仍存在非理想副本”。这是有意接受的安全余量，不是分发器无法删。
## 边界与常见误解

**“有一个把桶从源移到目标的 CopyBucket RPC。”** 本仓迁移路径使用理想状态生成、源从内容节点复制数据的合并协议及单独的删除命令。图里的“复制”是数据流和保留策略的说法，不是虚构的命令名。源码里的 `MergeBucketCommand`、`DeleteBucket` 才是实际调度面。

**“目标加入理想节点后，切换旧的副本记录就完事了。”** 空闲目标最初可能只有占位信息；成功合并仍会触发源变更检查与待处理写操作阻塞。说这些不是否认并发安全，而是它们变成了“哪里还保留着份”的判断问题，不能等一个全局提交符号证明整个集群静默。

**“redundancy 就是运行时副本数绝不会超过或低于的硬边界。”** 清副本一方在不达数量时停止删除，还跳过有效副本异常、仍在待建桶等情形；这份保守策略不是整集群的硬不变量。新增副本需要时间、可用性和合并限流，空副本不当作成功确认。用户查状态时要把配置意图、数据库记录和内容节点含数据的副本分开看。

**“看见相同校验值可以直接删源。”** 删除资格还与 source-only、活跃身份、数量、新满空位、合并中变更及队列阻塞有关。相等校验值是某一刻的判断依据，既不能证明合并没有在中途被打断，也不能证明删除不会撞上一份尚未发布的新写入。失败可能只涉及一个桶的一次尝试，撤销的是一条维护决策，不是给所有内容节点回滚事务。

## 源码落点

| 符号 | 文件 | 在路径里的作用 |
|---|---|---|
| `MergeOperation` | `storage/src/vespa/storage/distributor/operations/idealstate/mergeoperation.h` | 要参与节点的内存状态与发送/回复阶段 |
| `SynchronizeAndMoveStateChecker::check` | `storage/src/vespa/storage/distributor/statecheckers.cpp` | 根据缺失理想份或不同步生成合并 |
| `generateSortedNodeList` | `storage/src/vespa/storage/distributor/operations/idealstate/mergeoperation.cpp` | 理想优先追加再标只读源 |
| `limitMergeToMaxNodes` | `storage/src/vespa/storage/distributor/operations/idealstate/mergelimiter.cpp` | 用校验组和上界挑选参与份 |
| `deleteSourceOnlyNodes` | `storage/src/vespa/storage/distributor/operations/idealstate/mergeoperation.cpp` | 成功与取消检查之后独立发送删除 |
| `DeleteExtraCopiesStateChecker::check` | `storage/src/vespa/storage/distributor/statecheckers.cpp` | 保留门槛与删除资格等另一个视角 |
| `PendingBucketSpaceDbTransition::DbMerger` | `storage/src/vespa/storage/distributor/pending_bucket_space_db_transition.cpp` | 新状态下的记录更新和时间戳保护 |

## 参考

- [Vespa 仓库](https://github.com/vespa-engine/vespa)：核对了 `MergeOperation`、`MergeLimiter`、`DeleteExtraCopiesStateChecker`、`StripeBucketDBUpdater` 和相关 state checker 的当前源码。
- [Vespa 文档](https://docs.vespa.ai/)：作为服务层概念入口；本页的事实口径以仓库源码为准。

## 与主核 / AI 的关系

主核若用分片保存向量索引，迁移要考虑断开旧分片时不能先丢数据；这里的保护是副本验证与延后清理。对一个向量索引而言，最可比的是分片重平衡时从源拉取已构建段，再等目标可查询；Vespa 把这个动作放在桶副本维护层，并不等同于 HNSW 向量图本身。AI 检索服务看重的是变更期间可以继续查旧位置，以及失败后从某个节点名自动推出的状态不能当作事实。这里有明确原子提交的单位吗？没有一条、两个桶一并完成的那种简化模型。分区状态图、来源副本与回复时间才是可核对的证据。
