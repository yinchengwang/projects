---
project: diskann
feature: vertex-consolidate-deleted-marker-reclaim
title: 顶点 consolidate 与删除标记回收：只对一个点重组邻接表，借来两跳候选再剪枝
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/index.rs
    symbols: [consolidate_vector, drop_deleted_neighbors, on_neighbors, get_undeleted_neighbors, robust_prune_list, PartitionedNeighbors, pruned_degree]
  - path: diskann/src/graph/misc.rs
    symbols: [ConsolidateKind]
  - path: diskann/src/graph/glue.rs
    symbols: [PruneStrategy, PruneAccessor]
  - path: diskann/src/graph/internal/prune.rs
    symbols: [Scratch, Options]
  - path: diskann/src/graph/test/cases/consolidate.rs
    symbols: [flaky_consolidate_returns_failed_retrieval, consolidate_repairs_after_deletion, consolidate_prune_only_no_deleted_neighbors]
  - path: diskann/src/provider.rs
    symbols: [Delete, status_by_internal_id]
---

# 顶点 consolidate 与删除标记回收：只对一个点重组邻接表，借来两跳候选再剪枝

<figure class="wiki-viz" data-viz="diskann-f57-consolidate-steps" data-kind="step-machine" data-title="合并的推进：状态检查、邻点分区、两跳补候选、去重、剪枝、写回"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f57-consolidate-steps.html" title="合并的推进：状态检查、邻点分区、两跳补候选、去重、剪枝、写回" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 先讲个场景

`inplace_delete` 已经把某个点标成删除，可它留下的洞不会自己消失：存活点的邻接表里还可能挂着指向它的边。搜索时导航到这些边就会被送去读一个读不到的点，图的连通度也随之掉下来。`DiskANNIndex::consolidate_vector` 就是为这类“点级修补”准备的入口：给定一个仍存活的内部编号，读它当前的邻接表，把还活着的邻居与已删邻居分开；再对每个已删邻居的邻接表取一次，把那里的二阶候选并进候选池，最后重新剪枝写回。下面追踪的是一次对单个点的整理，它不遍历整张图，也不请求删除任何东西。与此并列的 `drop_deleted_neighbors` 是一个更轻的版本：只把已删邻居从表上摘掉、必要时剪枝，不补候选。把这两件事分清楚，才能理解“consolidate 能补实空洞”这句话的意思：它是给单个顶点换一条邻接表的重组器，不是全图重新布线，更不负责把被删掉的编号或记忆槽位还回内存池。对一张刚经历过一批删除的图，哪些点还含失效边、这些失效边的邻居能否从二阶接出候选，决定了哪一次调用值得花钱、哪一次只会空转着返回。

## 一句话职责

`consolidate_vector(strategy, context, vector_id)` 做四件事：确认目标存活；把它的邻接表分成存活与已删两堆；把已删邻居的邻接条目并入候选池；按 `pruned_degree` 决定是否剪枝并写回，返回 `ConsolidateKind`。`drop_deleted_neighbors` 只做分区加上按需剪枝，候选池里只有原来的存活邻居。

## 机制是什么

先看输入输出。输入是三个：剪枝策略 `S: PruneStrategy<DP>`、provider 上下文、和 `DP: InternalId` 类型的内部编号；没有外部编号映射这一层。返回类型是 `impl SendFuture<ANNResult<ConsolidateKind>>`——`ANNResult` 包住 `ConsolidateKind`，所以调用层面要同时处理“结果为 Err”和“成功但 Kind 非预期”两种情况。`ConsolidateKind` 在 `misc.rs` 里只有三个变体：`Deleted` 表示目标点本身已被删、根本不该再合并；`FailedVectorRetrieval` 表示目标存活却在取数阶段遇到瞬时失败；`Complete` 表示流程走完，但可能只是“无事可做”。三个变体都是 `Copy` 的，调用方可以按值匹配后直接决定原点是跳过、重试还是计入完成；源码的注释写着 `Deleted` if the vector was already deleted, and `Complete` if the vector was not deleted (and thus is now consolidated)，但后一句在实现上还包含“无需改动”的早退，这一点读代码时要留意。

再看判据。阈值不是 provider 的 `max_degree`，而是索引自己配置的 `pruned_degree`（`self.config.pruned_degree().get()`）。`on_neighbors` 是一个通用小工具：读一张邻接表，对每一项向 provider 要状态，`is_deleted()` 为真的进已删清单，其余进存活集合，状态查询的错误也按已删处理。合并流程靠它得到“已删邻居”与“可继续入池的存活邻居”两份清单。

<figure class="wiki-viz" data-viz="diskann-f57-consolidate-outcomes" data-kind="flow-chart" data-title="三种返回状态：已删点、取数失败、完成各自对应不同路径"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f57-consolidate-outcomes.html" title="三种返回状态：已删点、取数失败、完成各自对应不同路径" loading="lazy" style="width:100%;min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

本函数操作的是几个非常朴素的结构。`pool` 是一个 `HashSet<DP::InternalId>`，既收目标点的存活邻居，也收被删邻居的邻接条目；同名条目靠集合去重。`deleted_neighbors` 是 `Vec<DP::InternalId>`，只存目标点那一层被判为删除的邻接。源码里并没有一个全局的“已删邻点集合”，这些数据只在这次调用期间存活在栈上。最后它们被装进 `AdjacencyList::from_iter_unique(pool.into_iter())`——邻接表类型本身负责把迭代器收成有序去重列表，然后才会交给剪枝。

`PartitionedNeighbors<I>` 是 `get_undeleted_neighbors` 的返回类型，两个字段 `undeleted: Vec<I>` 与 `deleted: Vec<I>`，是 `drop_deleted_neighbors` 用来分组的那对清单。它与 `consolidate_vector` 的 `pool`/`deleted_neighbors` 是同一套划分思路的不同容器：前者用 `Vec`，后者因为要并入两跳候选，要依赖集合去重。`prune::Scratch` 与 `prune::Options` 来自 `diskann/src/graph/internal/prune.rs`：`Scratch` 的 `pool` 字段就是 `robust_prune_list` 里临时组出的候选列表，描摹 `Vec<Neighbor<Id>>`；`Options { force_saturate }` 在合并里固定为 `false`。记忆用到的 provider 并不直接暴露在公共调用面上，`get_undeleted_neighbors` 只持 `NeighborAccessor` 的不可变读取能力，`PruneAccessor` 则另外带一个邻居视图供批量的容量与写入使用。`Scratch` 是 `prune::Scratch`，其中 `pool` 是 `Vec<Neighbor<Id>>`，在 `robust_prune_list` 里清空后按 `list.len()` 预留容量，再用目标点向量与每个候选的相似度填满；同时 `as_context(self.max_occlusion_size())` 把它与遮挡数量上限绑定成一个可传给 `occlude_list` 的上下文。`AdjacencyList::from_iter_unique` 的“唯一”不是摆设：两跳候选与原有一跳候选会重叠，例如点 1 的两跳候选里可能正好含有点 3，这一层去重把重复项先压掉，剪枝才在互不相同的候选中比较距离。另外 `deleted_neighbors` 只是临时向量，并不参与后续的池去重，因为它的元素不会直接作为候选返回。还有一处需要留心：`on_neighbors` 读到的邻居由 `statuses_unordered` 一次性查询，固定长度的状态查询压成一个异步往返，这决定了这一步的 adapter 类型，也解释了为什么访问器按策略动态分派。源码把 `pool` 的插入动作标为 `HashSet::insert`，所以同名条目不会让候选池重复计数；而 `deleted_neighbors` 没有被去重，因为同一个目标点的邻接表本身是 `AdjacencyList`，理论上的重复项要在读表那一步就已按邻接表的不变量处理过。最后，测试辅助函数为了让合并有机会触发剪枝，把 provider 的 `max_degree` 设成 5、索引的 `pruned_degree` 设成 4：这提醒读者，两类容量定义允许不一致，而 `consolidate_vector` 判定“是否需要剪枝”时用的是索引配置的那个数，不是 provider 接受的上限。读者若用自定义策略接入，也需保证该策略的 `PruneAccessor` 能对邻居做 `neighbors()` 的读写，并能 `fill` 出目标点与被删邻居邻接表里提到的候选；这些能力要求写在 `glue.rs` 的 trait 定义里。

## 怎么实现的

### 先确认目标：已删就立刻收手

函数体第一句并不读邻接表，而是 `data_provider.status_by_internal_id(context, vector_id).await`，结果 `.escalate(...)` 后取 `.is_deleted()`。为真就 `tracked_trace!("Called consolidate on deleted vector")` 并返回 `Ok(ConsolidateKind::Deleted)`。这一步很重要：被删点的邻接表可能已经被 `drop_adj_list` 清空，或者逻辑上已不在图中，不应把它当修补候选。`escalate` 这一调用把错误上下文记录下来，说明状态查询本身的硬错误不是 `Kind` 能表达的，只能以 `Err` 抛出。源码给的条件是“`consolidate_vector` 只应该在有效编号上调用”。

### `on_neighbors` 怎么分区：对每个邻接条目问一次状态

`on_neighbors(context, accessor, id, on_present, on_deleted)` 先 `accessor.get_neighbors(id, &mut neighbors)` 拿到一份 `AdjacencyList`，然后按 `statuses_unordered` 遍历，对每个 `(status, id)` 调一个闭包：`Err(_)` 或 `Ok(status)` 里 `is_deleted()` 为真的进 `on_deleted`，否则进 `on_present`。它的注释明确写着状态取数的错误按已删处理——这是一条保守的边界：一个暂时读不到状态的邻居，会被当成需要清理的引用，而不是留在表里。`consolidate_vector` 传给它的第一个闭包是 `pool.insert(i)`，第二个是 `deleted_neighbors.push(i)`。这一步的结果就是 `deleted_neighbors`，也是后面优先补候选的对象。

### 什么都没变就早退

第一个早退点在收集完目标点的邻接表之后：若 `deleted_neighbors.is_empty()` 并且 `pool.len() <= degree`，记录 `Consolidate_vector: Nothing to do for vector_id: {}` 然后返回 `Ok(Complete)`。注意判据是“没有已删邻居”**且**“长度不超阈值”两者同时成立；若表里全是存活邻居但条目数超过 `pruned_degree`（测试 `consolidate_prune_only_no_deleted_neighbors` 就专门构造了这种图，provider 上限 5 而索引限 4），仍然要走下面的剪枝。这一行也告诉读者 `Complete` 有两种成色：一种是确实改过邻接表，另一种是什么也没做。调用方若想据此计入“已修复数”，需要自己比较或额外埋点。

### 用“已删邻居的邻接表”当二阶候选来源

早退之后，对 `deleted_neighbors` 里的每个 `id` 再调用一次 `on_neighbors`，但这次两个闭包不同：`on_present` 仍是 `pool.insert(i)`，`on_deleted` 是空操作。这一处值得反复看：补候选时把从已删邻居邻接表里读到的 id 都放进池子，第二轮查询里 `on_present` 收到的条目都入池，`on_deleted` 什么也不做；而第一轮已删的邻接及其自身的删除状态不影响第二轮的入池。过滤不是在此处发生，而是留到 `robust_prune_list` 取向量时：`view.get(*id)` 返回 `None` 的条目根本不会推进 `scratch.pool`。这省了一次显式状态查询，代价是池里可能混入已删点。另一个细节是第二轮所用的访问器来自 `PruneAccessor::neighbors()`，`get_neighbors` 是 provider 层面的读取，所以能读被删邻居的邻接表。

### 去掉自环，再决定剪不剪

补完两跳候选后 `pool.remove(&vector_id)`，这条防御针对两跳里绕回来的目标自己：邻居的邻接表可能含有源点，留着就会变成自环。然后构造 `AdjacencyList::from_iter_unique(pool.into_iter())`，把集合转成去重的有序邻接表。接下来是分支：`neighbors.len() < degree` 时直接用这份表，不剪枝；`neighbors.len() >= degree` 时才建立 `prune::Scratch` 并调 `robust_prune_list`。所以一个删光一半邻居却只剩一两条候选的点，补完两跳后也只会原样写回这两条——合并不会“造”出向量来，也不会因为剪枝阈值没到就把自然邻居强行凑到 `degree`。这里的 `degree` 取值必须与插入时用的一致（索引配置而非 provider 上限），否则小图测试里 4 比 5 的差别就是一个真实的分支点。

### `robust_prune_list` 做了什么，以及为什么它是唯一可能“取数失败”的地方

`robust_prune_list(accessor, location, list, scratch, options)` 的实现先处理空表，再 `accessor.fill(std::iter::once(location).chain(list.iter().copied()))` 把目标点和全部候选放进同一个工作集视图（`fill` 要经 `PruneAccessor` 策略，是异步的）。`scratch.pool.clear()` 后预留 `list.len()` 的容量；随后 `view.get(location)` 若返回 `None`，直接构造 `prune::ListError::failed_retrieval(location)` 返回；否则对每个非自身条目 `view.get(*id)`，取到就 `Neighbor::new(*id, computer.evaluate_similarity(...))` 推进 `scratch.pool`。向量取不到的条目被静默跳过，不算失败——真正触发失败的是**目标点自己**的 `location` 取不到；提前在 `fill` 那一步也可能以 `ANNResult` 的错误形式返回，那走的是 `Err` 而非 `None`。最后 `occlude_list` 以 `self.max_occlusion_size()` 为容量上限、以 `id == location` 作排除条件对候选执行遮挡剪枝，结果落在 `prune_scratch.neighbors`。

### 失败的产物：错误如何变成 `FailedVectorRetrieval`

`consolidate_vector` 在这里把 `robust_prune_list(...).await` 用 `.allow_transient("vector retrieval is allowed to fail during consolidate")` 转成 `Option<_>`；返回 `None`（也就是 `prune::ListError`）时，直接 `return Ok(ConsolidateKind::FailedVectorRetrieval)`。这个分支只在进入 `robust_prune_list` 且写回之前才出现。它存在的原因是合并是一个可以重来的维护动作：瞬时取数失败不应该把整个删除流程变成

硬错误，而是告诉调用方“这个点还没修成，稍后可以再来一次”。这就是为什么签名是 `ANNResult<ConsolidateKind>` 而不是单一的布尔值：失败体现在 Kind 里，调用方可以按 `FailedVectorRetrieval` 决定是否重试。这就是为什么签名是 `ANNResult<ConsolidateKind>` 而不是单一的布尔值：失败在 Kind 里，代码可以按 `FailedVectorRetrieval` 决定是否重试，而不必解析错误文本。测试 `flaky_consolidate_returns_failed_retrieval` 用 `Strategy::with_transient(true, [0])` 让点 0 在 `fill` 时取不到，构造出正好命中这个分支的图：点 0 有 5 个邻居、`pruned_degree` 为 4，因此必须走剪枝；断言结果就等于这个变体。

### 写回与返回

剪枝成功得到 `prune_scratch.neighbors`，然后 `accessor.neighbors().set_neighbors(vector_id, &adj_list)` 把新表写回目标点。写回经的是可变的邻居访问器，不同 provider 有各自实现。写回成功的路径返回 `Ok(ConsolidateKind::Complete)`。这里没有“写回成功后清掉已删邻居标记”的动作，删除标记是由 provider 与它的删点协议负责的，合并只修改了指向已删点的边。

### `drop_deleted_neighbors` 与它的 `only_orphans`

同文件里的 `drop_deleted_neighbors` 做的是同一批工作的缩减版。它先查目标状态，已删返回 `Deleted`；再用 `get_undeleted_neighbors` 一次性分区成 `PartitionedNeighbors`。当 `only_orphans` 为真，对每个已删邻居 `get_neighbors`，若该已删邻居的邻接表非空，就把它放回 `pool`——也就是说，它仍有出边、还在被其他点引用的删除点暂时不摘。之后若 `deleted_neighbors.is_empty() && pool.len() <= degree` 返回 Complete，否则 `set_neighbors`。它写的邻接表长度在最后一行前不一定超阈值，但 `set_neighbors` 本身可能由访问器处理容量。这个参数的存在理由是源码注释里的一句：`drop_deleted_neighbors` 可能在一次 inplace delete 还没收尾时被调用，此时摘掉边会让后续修补找不到线索。

### 调用侧：谁在合、什么时候合

`consolidate_vector` 是公开方法，但索引内部不做全图定时整理。批删 `multi_inplace_delete` 只计算候选并用 `add_edge_and_prune` 更新局部邻接表、最后 `drop_adj_list` 清空被删点自身邻接表，不会对全图存活点逐个调 `consolidate_vector`。这意味着调用方（服务层或运维脚本）负责：决定哪些点值得合并、按什么顺序、失败后是否重试以及重试次数。源码没有提供 `consolidate_all` 之类的驱动，也没有“合并次数”计数器。

<figure class="wiki-viz" data-viz="diskann-f57-consolidate-gain-curve" data-kind="curve-plot" data-title="教学示意：合并轮次增加时局部平均度数回升但边际收益递减，不是实测召回"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f57-consolidate-gain-curve.html" title="教学示意：合并轮次增加时局部平均度数回升但边际收益递减，不是实测召回" loading="lazy" style="width:100%;min-height:600px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

### 边界条件小结式几条

阈值比较是 `>= degree` 才剪枝还是 `> degree`？源码写的是 `if neighbors.len() < degree { neighbors } else { ... }`，即长度**等于**阈值时就进入剪枝调用。剪枝可能输出比阈值更少。`on_neighbors` 对状态错误的处理是按已删记入，这让“暂时失联”的邻居也会被当作已删邻点；合并依赖 provider 能稳定回答状态查询，对暂时无法回答的后端可能清理过度。最后，`consolidate_vector` 的剪枝选项把 `force_saturate` 固定为 `false`，而插入路径的截断重试可能打开它；两种路径产生邻接表的规则因此并不完全一样，不能把合并结果当成一次重新插入。

## 一次操作里数据怎么变

取一张很小的图：点 0 的邻接表是 `[1, 3]`；点 1 已被标为删除，且它的邻接表 `[2, 4]` 仍然存在；点 2、3、4 存活。设 `pruned_degree` 为 2。调用 `consolidate_vector(strategy, context, 0)`：

1. 状态检查：`status_by_internal_id(0)` 返回有效，`.is_deleted()` 为假，进入主流程。
2. 分区：读完 0 的表 `[1, 3]`，查询两项状态；1 为删，`deleted_neighbors = [1]`；3 存活，`pool = {3}`。
3. 早退判断：`deleted_neighbors` 非空，所以哪怕 `pool.len()=1 ≤ 2` 也不能返回，继续补候选。
4. 两跳：对已删邻居 1 调 `on_neighbors`，读出 `[2, 4]`，两者都 `pool.insert`，于是 `pool = {3, 2, 4}`。这次一阶段闭包把 1 的两个邻居都入池，并不检查它们是否为删。
5. 自环与去重：`pool.remove(&0)` 不命中（0 不在池中），`AdjacencyList::from_iter_unique` 得到长度 3 的去重表，`3 ≥ 2`，走剪枝。
6. 剪枝：`robust_prune_list` 以 location=0 调 `fill(0, [3,2,4])`，若 0 的向量取不到则返回 `FailedVectorRetrieval`；否则按到 0 的距离排候选，经 `occlude_list` 按 `max_occlusion_size` 与 `alpha` 遮挡，输出不超过 2 条。
7. 写回：`set_neighbors(0, &adj_list)`；若剪枝留下 `[2, 3]`，那么点 0 的旧边 `[1, 3]` 变成 `[2, 3]`，点 1 这个指向已被摘除，替换它的是一条新的二阶候选边。返回 `Complete`。需要注意的是这一整段过程都只改点 0 的邻接表，点 3 或点 1 的邻接表没有写；如果它们在别的点合并时被读到，看到的是各自当时的状态。
8. 点 1 自己的状态不变：它仍是删除标记；它的邻接表仍是 `[2, 4]`，只是此刻没有点 0 指向它了。后续如果有人对别的点继续合并，读到 1 的表仍然能借出候选。

如果图里 0 的邻接表里原来就没有已删点，只是长度=3 超过阈值 2，那么 `deleted_neighbors` 为空，`pool` 就只有这 3 个；会进入剪枝直接整理，而不是返回 Complete；这与测试 `consolidate_prune_only_no_deleted_neighbors` 的预期一致。如果 `deleted_neighbors` 为空且 `pool.len() <= 2`，那才是最直接的 Complete 早退，邻接表一字未改。在真实的 provider 实现里，最后一步写回的邻接表字节序列与顺序由该实现的 `set_neighbors` 决定，本节用教学数值表达“边集合变化”这个层面。下次若再对同一个点 0 调用 `consolidate_vector`，它读到的邻接表已是 `[2, 3]`：3 仍是存活邻居；如果 2 也存活，那么 `deleted_neighbors` 为空、`pool.len()=2` 未超过 `pruned_degree`，第三次调用会走到早退分支并返回 `Complete`——这时虽然点 1 还带着删除标记，它已不在 0 的表里，合并对这个点无事可做。这个观察说明反复对同一个点合并，边际收益会随着它表内已删邻居被换掉而迅速消失；但另一份收益来自对别的存活点继续合并，因为每个顶点只有对自己的邻接表负责。观察合并效果的直方图、平均度数和已删邻居计数应分开看，它们回答的是不同的问题。

## 关键取舍

合并是一个“在邻域内重排”的操作，而不是全图搜索。它的两次读邻接表都经由 `PruneAccessor::neighbors()`，候选池只由“目标点的邻接表里活着的点”和“其中被删点的邻接表里的点”构成；没有访问过更远的顶点。因此它只能修补局部可见的引用缺失，不会发现全局最优的新连接，也不会主动去补一个本来就不在邻域中的候选。若把每次合并视为一次局部重构，它的开销在一个邻居规模的有界度量里；剪枝取距离需要读向量，所以最坏情况下的成本主要在这“一次 `fill`”的取数上；而没有候选入池的合并会就地早退，几乎免费。

第二个取舍是剪枝选项。`force_saturate` 被显式置为 `false`，与插入路径可能开启饱和回填不同：合并不会为了让邻接表凑够度而保留那些本应被遮挡掉的候选；源码注释说明强制饱和主要留给插入重试逻辑。`max_occlusion_size()` 传给 `occlude_list` 当作容量上限，这个参数与插入时的设定一致。选择这两个值的结果是：合并后的邻接表遵循与插入相同的遮挡规则，不另立标准。

第三个取舍在于“第二轮读邻接表时不过滤”。两跳候选里可能有已删点，它们留到 `robust_prune_list` 的 `fill`/`view.get` 才被排除。代价是 `fill` 的待取集合里有已知无用的 ID；但只要 `fill` 没把 `location` 放进视图，返回的就是失败，而不是让它们悄悄缺项。只有目标点自身取数失败才走到 `FailedVectorRetrieval`，普通候选的取不到被安静跳过。

第四个取舍是“用即时状态判断而不是版本号”。合并与删除之间没有事务或版本戳来防止交错：在 `consolidate_vector` 读到邻接表之后、写回之前，另一个线程可能又删掉了某个邻居或修改了 0 的表。源码里没有给这中间过程加锁；写回发生在读取的瞬间之后，可能覆盖掉期间的修改。并发环境下使用这个 API 需要调用方自己安排串行化，或容忍最终一致。

## 边界与常见误解

- **“consolidate 会补回被删邻居”——只在二阶候选凑巧在它的邻接表里时才可能。** 它读的是被删邻居自己的邻接表，把那里列着的点加入候选；如果那个已删点早已被 `drop_adj_list` 清空，这一步读出来是空表，不会凭空补出任何边。对邻接表已被清空或本来就没有邻接表的已删点，它相当于只做删除和按需剪枝。
- **“Complete 就代表改完了。”** `Complete` 既包括真正写回邻接表的情形，也包括“没有已删邻居且长度没超阈值”的早退。它说的是“调用正常结束”，不是“发生了修改”。
- **“合并要么成功要么什么都没做。”** 不是：调用可能在 `fill` 失败后返回 `FailedVectorRetrieval`，而此前读取邻接表已经做过；若 `set_neighbors` 在剪枝之后失败，剪枝结果不会被写回——但剪枝这一步是本地计算，不会改变任何共享状态，所以此时图的状态保持为调用前。真正的共享状态写入只在 `set_neighbors` 这一步。
- **“合并会顺带回收已删点的内部编号。”** 不会。它没有调用 `release` 或任何回收接口；被删点的标位、邻接表和内部编号在 `consolidate_vector` 里都原样保留。编号回收属于 provider `Delete` 的 `release` 协议或内存 provider 的 EBR 路径。
- **“可以对已删点调用 consolidate，把它的邻接表清空。”** 对已删点调用只会拿回 `Deleted`，不做任何修改；清空它自己的邻接表是 `drop_adj_list` 或 `release` 的职责。

## 源码落点

`diskann/src/graph/index.rs` 中 `consolidate_vector`（第 1816 行起）、`drop_deleted_neighbors`、`on_neighbors`、`get_undeleted_neighbors`、`robust_prune_list`（第 2393 行起）与 `pruned_degree` 是实现主体；`PartitionedNeighbors` 在同一文件的第 105 行附近。`diskann/src/graph/misc.rs` 的 `ConsolidateKind` 定义三种返回。`diskann/src/graph/glue.rs` 里 `PruneStrategy` 与 `PruneAccessor` 规定了策略可替换的访问器与 `fill` 的异步接口；`diskann/src/graph/internal/prune.rs` 的 `Scratch`、`Options` 是剪枝的暂存与开关。测试见 `diskann/src/graph/test/cases/consolidate.rs`，其中 `flaky_consolidate_returns_failed_retrieval`、`consolidate_repairs_after_deletion`、`consolidate_prune_only_no_deleted_neighbors` 覆盖了主要路径。

## 参考

- [DiskANN 上游仓库](https://github.com/microsoft/DiskANN)：核对 `consolidate_vector` 与 `ConsolidateKind` 的当前源码。
- [Vamana / DiskANN 论文（NeurIPS 2019）](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)：遮挡剪枝（RobustPrune）的原始定义，`robust_prune_list` 是它在候选列表上的特化。
- [delete_inplace 说明论文](https://arxiv.org/abs/2502.13826)：就地删除与邻接表修复的算法背景。

## 与主核 / AI 的关系

主核 `engine/db/` 的图索引或倒排表如果支持逻辑删除，常见的“删完留着洞”问题与本页是一类：删除只做了标记，引用它的邻接或 posting 仍指着失效条目。`consolidate_vector` 的做法给出一个可借鉴的边界：修补单位是单个顶点，修补只发生在它的邻域内，修补与删除由不同的入口负责；调用方要能接受“修补完成但无事可做”“因取数失败稍后重试”这两种非错误返回。对 AI 服务的记忆或知识库，删掉旧版本后若邻接结构仍引用旧点，检索质量会随删除累积而下降；按需对热点顶点做局部合并是一条成本可控的维护路径。需要提醒的是，本类操作只做局部修剪，不能替代全图重建，也不回收编号；在高并发写入下还要额外安排访问顺序。报表上应分别统计尝试次数、真正写回的次数、失败重试与已收敛的点数，避免拿调用次数等价成图谱质量改善。
