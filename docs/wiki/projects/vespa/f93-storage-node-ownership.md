---
project: vespa
feature: storage-node-ownership
title: 存储节点与桶归属：可用性、归属判定与分发器账本
page_type: feature
schema_version: 2
refs:
  - path: storage/src/vespa/storage/distributor/bucket_ownership_calculator.h
    symbols: [BucketOwnershipCalculator, _cached_decision_superbucket, _cached_owned, this_distributor_owns_bucket]
  - path: storage/src/vespa/storage/distributor/bucket_ownership_calculator.cpp
    symbols: [this_distributor_owns_bucket, superbucket_from_id, getIdealDistributorNode, TooFewBucketBitsInUseException, NoDistributorsAvailableException]
  - path: storage/src/vespa/storage/distributor/storage_node_up_states.h
    symbols: [storage_node_up_states]
  - path: storage/src/vespa/storage/distributor/stripe_bucket_db_updater.h
    symbols: [MergingNodeRemover, distributorOwnsBucket, has_unavailable_nodes, getNonOwnedEntries]
  - path: storage/src/vespa/storage/distributor/stripe_bucket_db_updater.cpp
    symbols: [setCopiesInEntry, has_unavailable_nodes, MergingNodeRemover, storage_node_is_available, remove_superfluous_buckets, getIdealStorageNodes]
  - path: storage/src/vespa/storage/distributor/distributor_stripe.cpp
    symbols: [DistributorStripe, cancel_ops_for_buckets_no_longer_owned, BucketOwnershipCalculator, enumerate_matching_pending_bucket_ops]
  - path: vdslib/src/vespa/vdslib/distribution/distribution.cpp
    symbols: [getIdealNodes, getDistributorSeed, getStorageSeed, getIdealDistributorGroup, getIdealDistributorNode, getIdealStorageNodes, TooFewBucketBitsInUseException, getIdealGroups]
  - path: vdslib/src/vespa/vdslib/state/state.h
    symbols: [State, UNKNOWN, MAINTENANCE, DOWN, STOPPING, INITIALIZING, RETIRED, UP, oneOf]
---

# 存储节点与桶归属：可用性、归属判定与分发器账本

## 先讲个场景

集群原本有三个存储节点，每个桶的副本分布在两台机器上。某晚一台机器维护，进程或控制器给出的状态不再是正常服务，分发器重新计算每个桶的承载者；服务恢复时再按新状态重算。运维看到的只是“文档还能查到、写入还能确认”，内存里真正发生的却是两类不同更新：一类问“这个桶应由哪个分发器负责”，另一类问“这个桶的数据副本还应在哪些存储节点上”。

把两件事混成一句“节点状态决定桶归属”会出错：分发器有理想分发器节点，存储节点有理想存储节点列表。`BucketOwnershipCalculator` 只回答前一个问题；它的调用者包括旧桶表清理和挂起操作取消。存储节点可用性由 `storage_node_up_states()` 与分布配置共同决定，清理器据此删掉账本里的不可用副本。状态变化先让某个状态字符改变，再由分发与簿记代码把改变投到桶表上，并不存在一个中央的“桶状态”字段被所有人原地改写。

<figure class="wiki-viz" data-viz="vespa-f93-ownership-state" data-kind="collection-state" data-title="同一份状态快照，两个不同的归属查询"></figure>

## 一句话职责

节点状态与分布配置共同派生分桶的合法目标；分发器按桶决定本地是否负责，存储节点可用性决定副本账本保留或剔除哪些副本。

## 机制是什么

### 状态是带字符编码的节点事实，不是桶的字段

`State` 用静态实例表达 `UNKNOWN`、`MAINTENANCE`、`DOWN`、`STOPPING`、`INITIALIZING`、`RETIRED`、`UP` 等状态，序列化成一字符。`oneOf("uim")` 这样的判断只比对编码字符，不依赖节点名。集群状态快照里每一类节点各有自己的状态；同一台物理机若承担多个角色，分发器与存储节点是两个被查询的对象。

可用性取决于调用情境：清理器的 `storage_node_up_states()` 返回 `"uri"`，分发器理想目标查询传 `"uim"`。因此拿某条路径的一个状态字符串概括所有判断，会把维护中可承载写入的节点或退役中不可作为新目标等细节混在一起。源码把状态和可用状态字符作为输入传下来，而不是把某个隐藏布尔值当事实。

### 分发器归属与存储副本归属是两种角色

桶归属这条线上有两个被查的集合：分发器角色做“哪个分发器持有这个桶的账本”，存储角色做“哪些存储节点应该持有副本”。`Distribution::getIdealNodes` 以 `NodeType::DISTRIBUTOR` 或 `NodeType::STORAGE` 进入同一计算骨架，但种子、组选择和结果上限不同。分发器只取一个可用的理想目标；存储节点按冗余与分组得到列表。清理器先问分发器是否本地负责；只有本地负责的桶才继续清理副本列表。这是先确认账本归属、再看文档副本是否仍可信任的顺序。

### 快照输入，结果只用于本次处理

`BucketOwnershipCalculator` 持有只读的 `_state` 与 `_distribution` 引用、`_this_node_index`，还有可变缓存 `_cached_decision_superbucket` 和 `_cached_owned`。缓存的是上次查到的超级桶编号与本地是否拥有；同一个分发器实例按桶次序遍历时能复用，跨到其他超级桶就重算。头文件明确它非线程安全。它是批处理期间的判定器，不是所有请求共享的全局路由缓存。

<figure class="wiki-viz" data-viz="vespa-f93-node-down-flow" data-kind="flow-chart" data-title="节点不可用时分发器怎样改账本"></figure>

## 数据结构长什么样

### 归属计算器：五个字段，两个是可写缓存

构造参数按值保存引用、当前节点索引和初值，`_cached_decision_superbucket` 初值为 `UINT64_MAX` 表示尚无缓存命中，`_cached_owned` 初值为假。`this_distributor_owns_bucket` 是 `const` 成员函数却可以改缓存，因此两个缓存字段都声明为 `mutable`。若缓存命中，直接返回旧布尔结果；未命中时调用 `_distribution.getIdealDistributorNode(_state, bucket_id, "uim")`，把计算结果以“返回结果是否等于本分发器索引”存下。

超级桶键来自私有函数 `superbucket_from_id`：取 `id.getRawId()` 并掩去高位，仅留 `distribution_bits` 低位。因此两个桶若在这些低位相同就共享决定，不必对每个子桶重复生成随机打分；前提是调用者按桶编号有序使用。把对象跨线程共享，或跨多个快照长期保留，都会破坏缓存所依赖的输入不变性。实现只比较键和 `_cached_owned`，任何状态与分布的变更都必须由调用者换用新计算器，而不是祈望缓存自己失效。

### 存储节点副本表与可用性布尔表

清理器的输入是旧桶数据库的每个 `BucketDatabase::Entry`。条目里的 `BucketCopy` 带存储节点下标。`MergingNodeRemover` 在构造时按存储节点数建立 `_available_nodes` 布尔向量：只有状态处于接收到的可用字符集合里、并且在分布配置的节点图里有分组映射的节点才为真。两个条件缺一不可，所以仅在状态里写“可用”但配置图没有该节点的编号也不会进可用集合。

`_distribution` 的图结构把节点组织成组，`getIdealStorageNodes(state, bucket, upStates)` 返回存储候选顺序。账本中已有的副本与理想顺序并不要求相同；清理器保留仍可用副本并用顺序重排，理想列表用来给 `addNodes` 提供排序依据，而不是直接覆盖成只含理想节点的集合。清理器还有 `_nonOwnedBuckets` 缓存用于延迟启用的情况下另存非本分发器的条目，另有桶和文档删除计数；它们与节点状态或副本表分开计数。归另一个分发器负责的桶被跳过；在需要保留只读视图时，它们的条目会收进 `_nonOwnedBuckets` 后改存到只读库。删除计数来自没有可用副本的条目登记的最大文档数，它表示账本上失联的副本数，不等于已经确认磁盘上的数据被销毁。

<figure class="wiki-viz" data-viz="vespa-f93-two-way-diff" data-kind="state-diff" data-title="下线和上线：桶账本与真实数据的距离"></figure>

## 怎么实现的

### 第一步：从桶号和分发位数算一个稳定种子

`Distribution::getDistributorSeed` 只取桶的原始编号和按当前 `getDistributionBitCount()` 剪出的掩码，所以同一桶在相同状态和分布口径下得到同一随机种子。分发器计算还要选组：`getIdealDistributorGroup` 若在叶组就返回自身，否则由组种子驱动随机评分，跳过所有分发器都不可用的子树，选中可用组后递归；组容量不是平均分配名额，而是用 `pow(score, 1.0 / capacity)` 调分。

`getIdealNodes` 先拒绝比集群分发位数更短的桶，抛出 `TooFewBucketBitsInUseException`：短桶的几个子范围应由不同节点处理，不能说哪个节点独立拥有整桶。冗余为默认时取配置冗余，为零直接没有目标。对分发器，它只取一个组，并把每个可用节点的随机分作为候选；如果最后没有可用候选抛出 `NoDistributorsAvailableException`。这说明不存在可用分发器时并非算出“所有人共有”，而是无法给出合法归属。

### 第二步：存储节点先选组，再在可用节点里排序

存储节点走的是存储种子：基础低位来自桶编号，超过三十三位的桶编号还会异或高位段。先由 `getIdealGroups` 找组分布；全局分布开启与否会影响组选择方式；随后只考虑 `upStates` 允许的节点。非退役节点会让评分索引向前推进，退役节点在伪行列出时则跳过递增步骤，避免一次退役产生两轮搬动。容量大于普通值的节点分数取幂调整。每组的理想拷贝数从冗余预算得出，最后把各组选出的节点依次放进结果。“理想”是给定状态的函数，不是说现有副本已全部迁移完成。

### 第三步：用新快照决定是否保留旧分发记录

分发器的桶表不是用节点自述填出来的。`StripeBucketDBUpdater` 在移除多余条目的步骤里，把新状态、分布与本地分发器索引交给清理器。旧表里的副本记录先过本地分发器归属判断；一个桶由本分发器负责才看自己记的存储副本，不由本分发器负责就不改动副本表。所以状态变化不是对任意节点发删除令，而是经归属与可用性两层计算后，决定哪些旧观察仍值得保留。这里修补的是分发器的本地账本，存储节点上的文件受另一条维护路径处置。

### 第四步：存储目标要同时在状态与分布里有位置

`Distribution` 的存储选择还看组结构。一个存储节点只有分组映射成立并且状态落在可用集合里，才可能进入理想顺序。节点池可以做嵌套组，`getIdealGroups` 依据组容量和冗余预算向下挑组。分发器清除过期副本时复用同一份分布计算，因此账本整理与理想顺序采用相同的状态和配置口径。若分组映射缺失，即便状态字符写着可用，清理器构造的 `_available_nodes` 也不会把带此下标的副本当成可继续保留的。

### 第五步：旧账本按归谁、副本可用性交还结果

`remove_superfluous_buckets` 用新状态和分布构造 `MergingNodeRemover`，把它交给桶数据库的合并入口处理旧条目。处理器对不属于本地的桶返回 `Skip`；属于本地但没有存储副本的条目也 `Skip`。所有副本都可用就 `KeepUnchanged`，只保留仍可用的副本，再以理想存储节点次序恢复排序返回 `Update`；没有可用副本时计数桶和文档并返回 `Skip`，使旧条目不再留在活跃簿记里。它参照 `getIdealStorageNodes` 的结果排序，却不会凭空为尚未存在的副本造出条目。

### 第六步：失效归属还要留意在途请求

`DistributorStripe::cancel_ops_for_buckets_no_longer_owned` 拿到新状态的分布与当前分发器索引另建 `BucketOwnershipCalculator`，用“新状态下不再归本地”的判断函数遍历 `_pendingMessageTracker` 的待处理桶操作。源码注释特别说明不把“刚从旧桶库里移除的桶集合”当候选集合，因为候选不在库里时仍可能有在途消息，只信被删掉的条目会漏取消。挂起操作由跟踪器枚举；桶库清理按本地是否负责和副本是否可用处置旧条目。这两条路径共享归属判断，操作对象却不是同一个表。

### 第七步：延迟启用把非本地条目转成过渡读

`shouldDeferStateEnabling()` 为真时，清理器会把不再归本地负责的条目放入 `_nonOwnedBuckets`，`remove_superfluous_buckets` 随后将这份拷贝写入只读库供过渡读。合并操作本身不改节点状态，也不亲自移动文档或发存储消息；它只在当前分发器旧账本上做裁决。要确认真正搬完，仍需看状态生效、桶合并与迁移。清理器的可用集合固定于构造时的状态；另一个线程换快照与此对象无关。

### 第八步：归属异常的结果是本地不负责

计算器捕获 `TooFewBucketBitsInUseException` 和 `NoDistributorsAvailableException` 并返回假。这让“桶的粒度不允许这类决策”或“暂无可用的合法分发器”表现为“这件工作不由本地分发器承担”，避免清理动作拿不完整归属去误删本地账本。它不是说状态里没有可用节点就由别的节点接手；后续路由与状态过渡另走各自机制。计算器没有从异常恢复或切换集群快照的能力。

## 一次操作里数据怎么变

取一个已登记在分发器旧桶表的桶，初态两副本都在并且本分发器负责。节点的状态变成不再包含于 `storage_node_up_states()` 的字符，新快照到来。清理器在新状态下先以本分发器索引和分布创建判定器。若查询的超级桶没缓存就按分发位数取低位，算理想分发器，若还是本地则通过归属判定；接着遍历副本，发现至少一个不可用副本。集合仍非空，就把可用副本保留进 `remainingCopies`，以理想存储顺序重排，条目由 `Update` 返回。只删账本，旧进程上的文件没被这个步骤删除。

如果本地在新状态下不再拥有该桶，则遍历时直接 `Skip`；延迟启用模式会把原条目收入 `_nonOwnedBuckets`，再并入只读库。用户查询可能因此走另一个分发器或在过渡读中看到旧账本，具体取决于分发路径。若最后一个副本也离开，处理器用旧条目登记的最大文档数累加报告计数，返回 `Skip` 使活跃条目消失，由上层决定如何呈现风险。若节点恢复在线，这条路径不会把记录写回来：理想列表能算出新位置，但副本重建和迁移要在别处完成。状态只改理想和账本，不证明物理数据在节点上已迁完。若处理的是挂起操作，新归属另由跟踪器按消息匹配给取消结果；这个取消只说明该分发器不会再等这条回复，也不表示存储节点上的旧副本已经消失。同上，旧桶表里没有这条记录不妨碍跟踪器有挂起的请求；因此检查资源回收要分别核对已改的条目和仍待确认的消息。若是在延迟启用模式，清理器只收存不再归本地的条目，存储副本的剔除只在本地负责的分支发生；两个分支不能用一个桶表删除数来混说。记录更新后，其后续读路径仍由分发器决定，不能把这一步误认作迁移或写入回执。

<figure class="wiki-viz" data-viz="vespa-f93-state-wait" data-kind="step-machine" data-title="状态改变后，算归属、改账本和搬副本是三段"></figure>

## 关键取舍

**归属是确定性函数而不是记录谁最近成功。** 桶号、分发位数、可用节点与分组决定结果；任何分发器用相同输入都能复算，因而无需共识存每桶的号码。代价是节点不可用或分组变化会令多个理想目标一起改变，账本结果只反映该函数，副本搬迁必须另有时序。

**缓存只保留当前超级桶。** 全量缓存所有桶会把每个节点的状态查询结果常驻内存；单槽缓存更小，在按编号扫描时命中率高。代价是随机访问退化成每次计算，且对象不能并发共用。缓存字段为 `mutable` 并不使函数在共享分发器间安全。

**对可用性采用多重门槛。** 状态字符可被允许只是条件；还需分布配置里有节点映射。同一判据在账本移除与操作取消里各取所需状态集。门槛多可防把配置未知的节点当真实目标，但也意味着维护状态并不必然意味着数据马上不可用，具体看调用者传入字符串。

**先给风险计数，不把账本当磁盘。** 没有可用副本时返回 `Skip` 并累计数量，让调用者看见风险；它无法观测节点供电、磁盘内容，也不证明搬迁完成。数据恢复结果要另行取证。

## 边界与常见误解

**“节点状态变差就直接把桶的所有副本删掉。”** 清理器先看分发器归属，再看每个副本可用性；仍有可用副本就只留这些并重排，不会用理想列表覆盖当前记录。没有可用副本只改变本地账本并上报计数，不能据此说旧机器上的文件已从磁盘消失。

**“桶归属结果等同真实副本位置。”** `getIdealDistributorNode` 算的是分发器职责，`getIdealStorageNodes` 才是存储副本目标；前者缓存为是否本地，后者只是账本重排的理想顺序参考，不保证副本已经复制到位。

**“过期状态会让整个路径任意发错。”** 这里是分发器清理与在途操作视角；相关过渡读和延迟启用另有机制。应检查所用路径实际的状态观察是否启用，而不要仅凭 `ClusterState` 名称假定实时性。缓存更只看超级桶低位，换状态必须换计算器。

**“节点重新可用后只等着恢复读数就行。”** 这里的清理器只从旧账本剔除不可用副本，理想列表既不替节点创建副本，也不替你发搬迁命令。恢复后需要重新让文档副本回到账本，不能把状态恢复当迁移已经完成。

## 源码落点

| 符号 | 作用 |
|---|---|
| `BucketOwnershipCalculator.this_distributor_owns_bucket` | 判断当前分发器是否拥有桶，并缓存超级桶的决定 |
| `storage_node_up_states` | 返回账本清理使用的可用状态字符 |
| `MergingNodeRemover.merge` | 清理本分发器的账本副本并给出处理结果 |
| `StripeBucketDBUpdater.remove_superfluous_buckets` | 用新状态和分布构造清理器并处理风险计数 |
| `Distribution.getIdealDistributorNode` | 用分区与状态算一个理想分发器 |
| `Distribution.getIdealStorageNodes` | 计算存储副本的理想位置顺序 |
| `cancel_ops_for_buckets_no_longer_owned` | 在新状态下列出不再归本地的在途操作 |
| `State.oneOf` | 按编码字符判定状态是否属于集合 |

## 参考

- [Distribution 的确定性种子与扩缩容边界](f84-distribution.md)
- [ClusterState 的节点视图与版本快照](f85-cluster-state.md)
- [桶迁移的副本、源只读与合并](f87-bucket-migration.md)
- [Vespa 仓库](https://github.com/vespa-engine/vespa)：核对存储节点状态、分发与清理代码。
- [Vespa 文档](https://docs.vespa.ai/en/reference/storage.html)：节点状态与存储参考；本页机制依据源码。

## 与主核 / AI 的关系

向量检索的在线扩缩容可以借鉴这里把“由谁计算”“哪些副本可用”“哪些文档可能丢失”分开的账本设计。若主核记录分片归属，至少应把理想归属、当前服务和正在迁移分开。对持续供检索的 AI 应用，不应只拿节点存活与否说明响应可靠性；还需考虑在途操作被取消后的客户端重试、副本失联期间读取走哪里。这里的可确定归属只适用于状态与分布可比的快照；状态改变只会改变同一算法的新输入，不能据此推断真实存储已同步。
