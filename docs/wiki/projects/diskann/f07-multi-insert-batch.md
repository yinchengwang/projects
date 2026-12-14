---
project: diskann
feature: multi-insert-batch
title: 批量插入 multi_insert 与批内候选：三阶段流水线如何让同批向量互相补边
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/index.rs
    symbols: [multi_insert, search_and_prune, search_and_prune_batch, set_elements, aggregate_backedges, multi_insert_bootstrap, set_neighbors_bulk, PendingEdge]
  - path: diskann/src/graph/config/defaults.rs
    symbols: [INTRA_BATCH_CANDIDATES]
  - path: diskann/src/utils/async_tools.rs
    symbols: [around, Around, partition, arc_chunks, DynamicBalancer]
  - path: diskann/src/graph/glue.rs
    symbols: [MultiInsertStrategy, InsertStrategy, PruneStrategy, seeded_prune_accessor]
  - path: diskann/src/graph/internal/backedge.rs
    symbols: [BackedgeBuffer]
  - path: diskann-benchmark/src/inputs/graph_index.rs
    symbols: [MultiInsert, intra_batch_candidates, batch_parallelism]
---

# 批量插入 multi_insert 与批内候选：三阶段流水线如何让同批向量互相补边

## 先讲个场景

单条插入（f01）已经够慢了：每插一个点都要在图上搜一遍、剪一遍、再回填反向边。如果要一次性灌进几万条向量，逐条做意味着几万次完整的搜索—剪枝—写回，Provider 的读写往返把时间吃光。DiskANN3 给出的答案是 `multi_insert`：一批向量一起进来，搜索阶段并行、剪枝阶段并行、写回阶段批量提交，把原本串行的固定成本摊薄。

但批量带来一个新问题。一批向量往往在时间或来源上高度相关——同一批日志、同一段时间的文本、同一个客户的记录，彼此在向量空间里很近。如果插入时只从"已经建好的图"里找候选，同批的其他点还没写进图，就全被漏掉了：这些本该互为近邻的点之间不产生边，图的连通性下降。源码注释把这个动机写得很直白——`IntraBatchCandidates::None` 适用于"非时间相关数据"，言下之意时间相关的数据必须把批内邻居也纳入候选。`multi_insert` 因此在剪枝之前，把同批中位置相邻的几个点额外塞进候选池（`async_tools::around`），让它们在同一次建图里就互相成边。

这一页沿 `multi_insert` 的三阶段（Set Elements → Candidate Generation → Graph Update）走一遍，重点讲清三件事：批内候选窗口怎么由 `IntraBatchCandidates` 配置、怎么通过 `around` 取到；为什么先攒齐整批的边再并行剪枝、写回；以及批内候选为零时的 bootstrap 兜底（反向边源点极少时强制补批内边）。这三者合起来，才是"批量比逐条快，且不会因为同批相关而漏边"的完整答案。

## 一句话职责

`multi_insert` 把一批向量经 Set Elements、Candidate Generation、Graph Update 三阶段并行处理，剪枝前用 `IntraBatchCandidates` 经 `around` 把同批位置相邻项注入候选池，攒齐所有 `PendingEdge` 后 `set_neighbors_bulk` 一次写出边、聚合反向边后并行提交，避免同批相关向量因尚未入图而漏边。

## 机制是什么

### 它解决什么

**第一，摊薄插入的固定成本。** 单插入每点一次 accessor 构造、一次搜索、一次写回；批量把搜索—剪枝分给 `max_minibatch_par` 个 tokio 任务并行做，出边用 `set_neighbors_bulk` 一次提交，反向边按目标点聚合后并行回填。写回次数从"边数"降到"目标点数"（f05），并行度从 1 提到 `max_minibatch_par`。

**第二，补上"还没入图"的近邻。** 一批高度自相似的向量，彼此是天然近邻，但在 Candidate Generation 阶段它们还没写进图，图搜索看不到它们。`IntraBatchCandidates` 让每个点在剪枝时额外拿到批内位置相邻项的 id，作为候选参与遮挡判定——这批边在同一次插入里就建成，不必等下一批才补。

**第三，用分区保证写回无冲突。** 源码注释明确：`multi_insert` 对每个 id 最多做一次更新（set 或 append），冲突在库内解决、不劳驾 Provider。做法是候选生成阶段按 `DynamicBalancer` 动态偷取工作、图更新阶段用 `async_tools::partition` 把反向边按目标点切成不相交的区间，每个任务只写自己那段——不同任务不会同时改同一个邻接表。

### 批内候选不是"全批都看"

`IntraBatchCandidates` 有三档（`diskann/src/graph/config/mod.rs`）：`None`（0 个）、`Max(n)`（最多 n 个，取位置窗口）、`All`（整批，默认）。`get(batch_size)` 把三档翻译成实际条数：`None→0`、`Max(n)→min(n, batch_size)`、`All→batch_size`。源码注释给了具体例子：`Max(4)` 时，批中第 4 项的候选是位置 2、3、5、6——即以该项为中心、左右各取一部分。

默认档是 `All`（`#[default]` 标在 `All` 上，`defaults.rs` 里 `INTRA_BATCH_CANDIDATES = All`）。这意味着默认情况下批内每个点都能看到整批其他点，召回最高；但源码同时警告："high levels of intra-batch candidates coupled with high batch sizes can increase insertion time"——批大时 `All` 会让候选池暴涨、剪枝的平方级成本抬头，所以大批量高自相似数据建议设成适中的 `Max(32)`。

### 三阶段的边界

- **Set Elements**：并行把外部向量写进 Provider，拿到各自的 internal id（`set_elements` → guards）。这批 id 组成后续工作集。
- **Candidate Generation**：`DynamicBalancer` 包住所有 id，任务动态取项；每项做图搜索（`search_and_prune`），剪枝前注入 `around(ids, position, candidates)` 的批内邻居，得到 `PendingEdge { source, edges }`。所有任务的边汇总成装 `PendingEdge` 的 Vec。
- **Graph Update**：`aggregate_backedges` 按目标点折叠反向边；可选 bootstrap；`set_neighbors_bulk` 一次提交所有出边；按 `partition` 切分反向边，并行 `add_edge_and_prune`；最后 `guard.complete()`。

### 上下游是谁

- **上游**：调用方给出 `vectors: Arc<B>` 与 `ids: Arc<[ExternalId]>`，以及一个 `MultiInsertStrategy`（`glue.rs`），它提供插入搜索 accessor 与剪枝 accessor。
- **配置**：`Config::max_minibatch_par` 决定并行任务数，`Config::intra_batch_candidates` 决定批内候选窗口，两者都由 Builder 设置。
- **本层**：`DiskANNIndex::multi_insert` 编排三阶段，`search_and_prune` 是每项的候选生成最小任务。
- **下游**：`set_neighbors_bulk` 写出边，`aggregate_backedges` + `add_edge_and_prune` 回填反向边（f05），`guard.complete()` 收口。

<figure class="wiki-viz" data-viz="diskann-multi-insert-sequence" data-kind="sequence-diagram" data-title="一批插入从批内取候选到并行剪枝的时序"></figure>

## 数据结构长什么样

### IntraBatchCandidates 三档

`IntraBatchCandidates` 是 `Copy + Default` 的小枚举：`None`、`Max(NonZeroU32)`、`All`。`new(u32)` 是个便利构造：0 映射到 `None`，非 0 映射到 `Max`。`get(batch_size)` 做实际换算，已经见过。`is_none()` 判断是否关掉批内候选。三档覆盖"不用 / 限窗 / 全量"三种策略，默认值 `All` 保证召回优先。

### PendingEdge：候选生成的产品

`PendingEdge<I>` 是 Candidate Generation 阶段每项产出的记录：`source`（新点的 internal id）与 `edges`（剪枝后选中的邻居集合）。`search_and_prune` 末尾 `PendingEdge::new(internal_id, std::mem::take(&mut prune_scratch.neighbors))` 把剪枝暂存里的邻居拿走，交给上层汇总。所有任务的 `PendingEdge` 拼成一张 `Vec`，既是 `set_neighbors_bulk` 的输入（source → edges 写出边），也是 `aggregate_backedges` 的输入（edges 里的 target → source 反向边）。一个结构同时喂给两个下游，避免重复传递。

### around：按位置取窗口

`async_tools::around(slice, i, len)` 返回一个 `Around` 迭代器，从切片中取以位置 `i` 为中心、长度约 `len` 的窗口，并跳过 `i` 自身。实现细节：`len` 先被 `min(max-1)` 夹住（不能包含自己，也不能超过总数减一），`half = len.div_ceil(2)` 把奇数长度偏向左侧，`position` 用环绕逻辑从 `i-half` 起算（若不足则绕到尾部），迭代时 `skip` 掉 `i`。这个"环绕"特性意味着批内邻居不仅在中间连续段，还可能绕到批次另一头——对一批从环形缓冲取出的向量，这恰好保留首尾相邻关系。测试 `test_around_empty` 验证了各种边界：空切片、len=0、i 越界都不崩。

### DynamicBalancer：动态偷取工作

候选生成阶段把 guards 的 id 包装成 `DynamicBalancer`，各任务通过原子自增取下一项（源码注释：单项处理耗时数百微秒，远超同步开销，所以动态分配划算）。这比静态切片更均衡——某些点搜索慢、某些快，动态取任务让快的任务多做几个，不会出现某个任务提前空转。

### max_minibatch_par 与分区

`max_minibatch_par` 是 `NonZeroU32`，默认 1（Builder 里 `None`，`try_from_builder` 里取默认）。`multi_insert` 里 `num_tasks = max_minibatch_par`，候选生成启动 `num_tasks - 1` 个 tokio 任务、最后一个在本地线程跑（省一次 spawn）；反向边提交启动 `num_tasks` 个任务，每个用 `async_tools::partition(backedges.len(), num_tasks, i)` 拿不相交区间。两处都用同一个并行度上限，把"最多多少任务"焊死在一个旋钮上。

### 配置边界

基准工具 `MultiInsert` 结构（`diskann-benchmark/src/inputs/graph_index.rs`）有 `batch_parallelism: NonZeroU32` 与 `intra_batch_candidates: IntraBatchCandidates`（它自己的三档枚举 `None/Max/All`，经 `From` 翻译成 core 的同名枚举）。`try_as_config` 里 `builder.max_minibatch_par(...).intra_batch_candidates(...)` 把两者装进 Builder——与 f06 的重试配置一样，core 只认绝对参数，比例/档位的语义翻译留在配置层。

### PendingEdge 与 BackedgeBuffer 的接力

`PendingEdge` 产出的 `edges` 在 `aggregate_backedges` 里被按 target 折叠时，值就是 `BackedgeBuffer<I>`（f05）。每个 target 对应的 buffer 把指向它的 source 攒成一串去重的 id：0–4 条内联、第 5 条才分配。批量路径与单插入共享同一个反向边容器，但只有批量路径需要它——单插入 `insert` 逐条回填、用不上聚合。也就是说，`PendingEdge → aggregate_backedges → BackedgeBuffer` 这条链是批量专属的，它把"每条边一次写"折叠成"每个目标点一次写"，是批量吞吐提升的另一半来源（另一半是搜索—剪枝并行）。

### 写回顺序的隐含依赖

三个下游共用 `edges` 与 `backedges`，但顺序是硬约束：`aggregate_backedges(&edges)` 必须在 `set_neighbors_bulk(edges.into_iter())` 之前，因为后者把 `edges` 消耗掉；bootstrap 若重算，也必须重新 `aggregate_backedges`。读代码时若只看单个函数，容易误以为两者可交换——实际数据所有权决定了它们只能串成这条链。

<figure class="wiki-viz" data-viz="diskann-multi-insert-ibc-matrix" data-kind="matrix-grid" data-title="批内候选窗口与每项可 candidate 位置的对照矩阵"></figure>

## 怎么实现的

### 第一步：Set Elements 并行写入拿 id

`multi_insert` 一进来就 `let num_tasks = self.config.max_minibatch_par()`，然后 `boxit(self.set_elements(context, &vectors, &ids, num_tasks)).await?` 并行写入所有向量，拿到一串 guards（每个是 `DataProvider::Guard`，id 由 `g.id()` 取）。这些 id 是 internal id，后续所有候选、边、反向边都用它们。guards 留到最后 `guard.complete()`，标记插入生命周期结束。

`set_elements` 本身是叶子任务：它把 vectors 按 `arc_chunks` 切成 `num_tasks` 份，每份调 `set_chunk` 逐个 `provider.set_element(context, id, vector)`。注意这里用的是调用方给的 external id 列表与向量列表一一对应，Provider 返回 guard 里带的才是 internal id——两者可能不同（例如 BfTree provider 会自己分配内部编号）。整个后续流程只用 internal id，external id 到此为止不再出现。这一步是三阶段里唯一必须写 Provider 向量数据的地方，图邻接表的写要等到第三阶段。

### 第二步：建工作集与起点

`seed = strategy.finish(provider, context, &vectors, guards.iter().map(|g| g.id())).await` 让策略生成图起点（seed）。`work = Arc::new(DynamicBalancer::new(guards.iter().map(|g| g.id()).collect()))` 把所有 id 放进动态平衡器。两者都包成 `Arc`，供多个任务共享。

`MultiInsertStrategy::finish`（`glue.rs`）是策略钩子：它决定起点怎么选（medoid、随机采样、首向量等，由策略实现负责），并返回一个可被多个 `seeded_prune_accessor` 共享的 seed。源码注释强调这个 seed 的用途——多个反向边任务各自建 accessor 时都要带上它，保证每个任务看到的起点集合一致。`DynamicBalancer` 则是一个原子计数器包装：任务通过它取下一个待处理的 id，不需要预先分片。这一步不写任何数据，只是把工作集和起点准备好，为并行铺路。

### 第三步：并行搜索—剪枝

`handles = (0..num_tasks.get()-1).map(|_| tokio::spawn(context.wrap_spawn(self_clone.search_and_prune_batch(strategy, context, vectors, work, seed))))` 启动 `num_tasks-1` 个任务，本地再直接跑一份 `search_and_prune_batch`。`search_and_prune_batch` 从 `work` 动态取 id，对每个调 `search_and_prune`（见第四步）。所有任务的边汇总成一个装 `PendingEdge` 的 Vec（错误只记 `tracked_error!`，已产出的边仍 `append` 保留）。

为什么是 `num_tasks-1` 个 spawn 加本地一份？源码注释写明"running the last task on the local thread"——少一次任务派发、少一次上下文切换，同时让调用线程也参与计算，而不是空等。结果汇总时，本地任务的结果先拿到（`edges` 初值），其他任务的 handle 逐个 await：`Ok(Ok(mut v))` 就 `edges.append`，`Ok(Err((mut v, err)))` 保留已产出的边但记错误，`Err(err)` 是 tokio join 失败也只记日志。这个错误处理策略贯穿整个 `multi_insert`：单个任务的失败不中断整批，尽量保留已经算出的结果——与单插入遇到错误直接冒泡形成鲜明对比，因为批量场景里丢掉整批边比丢掉一条边的代价大得多。

### 第四步：search_and_prune 里注入批内候选

这是批内候选真正生效的地方。`search_and_prune` 先建 `insert_search_accessor`，`num_starting_points` 拿起点数，`search_scratch(l_build, num_start_ids)` 建暂存区。然后进入搜索—剪枝循环（重试逻辑见 f06）：`search_internal` 做图搜索得到 `VisitedSearchRecord`；`candidates = self.config.intra_batch_candidates().get(batch.len())` 算出批内候选数；`robust_prune_with(prune_accessor, internal_id, async_tools::around(ids, position, candidates).copied(), &mut search_record, prune_scratch, options)` 把批内邻居作为额外候选注入——`robust_prune_with` 会把它们并入候选池，一起参与遮挡判定与贪心选边；重试判定用 `prune_scratch.neighbors.len()`；循环结束产出 `PendingEdge`。注意 `around` 的 `ids` 与 `position` 来自 `search_and_prune` 的参数，确保取的是"当前项在整批中的位置窗口"。

`robust_prune_with` 相对 `robust_prune` 多出的那个参数是一个迭代器（`around(...).copied()`）——它把批内邻居的 internal id 作为额外候选喂进剪枝。源码特意注明：当 `candidates == 0` 时，`async_tools::around` 自然返回空迭代器，`robust_prune_with` 会跳过额外的距离计算——所以关掉批内候选不会引入任何多余开销。批内候选与图搜索的 `visited` 走同一个 `SortedNeighbors` 候选池：两者一视同仁地参与遮挡判定，批内邻居不会因为"还没入图"而被区别对待。这正是"同批相关向量互相补边"的实现核心——它们被当作普通候选参与同一套 Vamana 剪枝规则，而不是事后用另一套逻辑硬塞边。循环里若触发重试（`should_retry` 为真），下一轮会用翻倍的 `search_l` 重搜，批内候选随之重新注入——批内部分不变，变化的是图搜索带来的老候选。

### 第五步：aggregate_backedges 折叠反向边

汇总完 `edges` 后调 `aggregate_backedges(&edges)` 得到 `HashMap<I, BackedgeBuffer<I>>`：键是被回填的目标点，值是所有指向它的 source 集合（f05 详述）。这一步把"每条边一条记录"折叠成"每个目标一条记录"，写回次数从边数降到目标点数。

折叠的具体动作很短：遍历每个 `PendingEdge { source, edges }`，对 `edges` 里的每个 `target`，用 `map.entry(*target)` 取出该目标对应的 buffer，`.and_modify(|buf| buf.push(*source))` 追加 source，`.or_insert_with(|| BackedgeBuffer::new(*source))` 首次插入时新建。方向要记牢：键是 target（被回填者），值是 source（指向它的新点）。绝大多数 target 只收到一两条反向边，`BackedgeBuffer` 的六档内联让这些情形零堆分配。批量路径里同一个老点被批内多个新点选中的概率远高于单插入——这正是聚合收益最大的场景。

### 第六步：bootstrap 兜底

`resolved_candidates = intra_batch_candidates().get(work.len()).max(1)`；若 `resolved_candidates < work.len()` 且 `backedges.len().div_ceil(8) <= work.len()`（源码注释里 8 是经验值，初始建图阶段常触发、之后很少），说明批内边覆盖不足、反向边源点又很少——多半是图还空、批内互连没建起来。此时调 `multi_insert_bootstrap` 对每条 `PendingEdge` 重跑剪枝、把批内邻居补进边集，再 `aggregate_backedges` 重算。若批内候选已覆盖整批（`All` 或 `Max(n)` 且 n ≥ 批大小），`resolved_candidates == work.len()`，条件不成立，跳过 bootstrap——因为每项剪枝时已看过整批，无需补。

`max(1)` 那一夹是为了处理单元素批：`work.len() == 1` 时若不加这一下，`resolved_candidates` 会是 0，bootstrap 条件可能误触发，而对单个点做批内补边毫无意义。`multi_insert_bootstrap` 内部还会再判断并行度：源码注释说"if max_minibatch_par is 1 or edge.len() == 1, then no additional parallelism is used"——小工作集不值得再拆任务。bootstrap 相当于一次"批内二次剪枝"：它拿到已经生成的 `edges`，把批内邻居重新纳入候选再剪一遍，产出补充后的边集。这是空图初始建图能跑起来的关键——第一批向量进来时图里几乎没有老点，若不靠批内互连，整张图从一开始就是断开的。

### 第七步：set_neighbors_bulk 一次写出边

图更新阶段先用一个 accessor 调 `accessor.neighbors().set_neighbors_bulk(edges.into_iter().map(|PendingEdge { source, edges }| (source, edges)))`，把所有出边一次性提交。源码注释坦言这一步"目前还不是大瓶颈（相比反向边聚合）"，所以用顺序提交而非并行，避免 Provider 并发冲突。每个 source 只写一次——这正是"每个 id 最多一次更新"的保证。

`into_iter()` 在这里消耗掉 `edges`——这也是为什么第五步的 `aggregate_backedges` 和第六步的 bootstrap 必须在它之前完成。`set_neighbors_bulk` 是 `DataProvider` 的批量接口（`provider.rs`），默认实现逐个调 `set_neighbors`；provider 可以覆写它以做批量优化。顺序提交还有个附带好处：写回顺序确定，加上反向边提交前的排序，整批构建的结果可复现。

### 第八步：并行提交反向边

`handles = (0..num_tasks).map(|i| tokio::spawn(...))` 启动 `num_tasks` 个任务。每个任务建自己的 `seeded_prune_accessor`，用 `partition(backedges.len(), num_tasks, i)` 拿不相交区间，遍历 `(source, adj_list)`：先把 `adj_list` 拷进 `sorted_buf`、`sort_unstable()`（消除 HashMap 遍历顺序的不确定性），再 `add_edge_and_prune`。因为分区不相交，不同任务不会改同一个 target 的邻接表——冲突在库内解决，Provider 不参与。

这里用的是 `num_tasks` 个任务（不是候选生成阶段的 `num_tasks-1`）——反向边提交没有本地任务优化，全部 spawn。每个任务独立的 `prune_scratch` 与 `sorted_buf` 避免了共享可变状态。`add_edge_and_prune` 的写回逻辑（判重、快路径追加、超限重剪）见 f05，这里不再重复。值得强调的是排序：`aggregate_backedges` 返回的是 `HashMap`，遍历顺序在每次运行间可能不同；若直接按遍历顺序写回，同一批输入两次构建会产生不同的邻接表顺序，破坏可复现性。`sort_unstable` 把顺序钉死在 source id 上——用一点 CPU 换确定性。

### 第九步：guard.complete 收口

所有任务 join（错误只记日志、不冒泡）后，逐个 `guard.complete().await`，标记这批向量完全接入图。至此三阶段闭环：写向量 → 并行搜剪攒边 → 批量写出边 + 并行补反向边。

guard 从第一步 `set_elements` 拿到，到最后一步才 complete——它跨越了整个三阶段。这个生命周期设计让 epoch 回收等机制（d01）知道"这批向量何时真正可用"：complete 之前可能还有反向边在写，complete 之后图才算一致。注意错误处理的一致性：反向边任务失败只记 `tracked_error!`，不冒泡，guard 照常 complete——这意味着"插入成功"的语义是"尽力建边"，而不是"每条边都完美写入"。对批量场景这是务实的选择：宁可图略稀，也不要因为一条边的瞬时错误让整批回滚。

### 第十步：三阶段的并行度分配

把整个 `multi_insert` 的并行度摊开看：Set Elements 用 `num_tasks` 份并行写入；Candidate Generation 用 `num_tasks-1` 个 spawn + 本地 1 份，共 `num_tasks` 路，靠 `DynamicBalancer` 动态取任务；Graph Update 的出边写回是 1 份顺序，反向边提交是 `num_tasks` 份静态分区。三阶段的并行度不是整齐划一的——它随每段的负载特征调整。候选生成不可预测（有的点搜索慢），用动态均衡；反向边每段工作量相近，用静态分区就够；出边写回成本低且要避免 Provider 并发冲突，干脆顺序。这种"按段分配并行策略"的做法，比"全程一个线程池跑到底"更贴合实际瓶颈分布。

### 第十一步：与单插入路径的逐点对照

把 `multi_insert` 与 f05 讲过的单插入 `insert` 并排看，差异集中在三处。其一，候选来源：单插入只从图搜索的 `visited` 取，`insert` 里 `robust_prune` 的池子不含批内项；批量走 `robust_prune_with`，多一路 `around` 注入的同批邻居。其二，写回方式：单插入用 `set_neighbors` 逐点写、反向边逐条 `add_edge_and_prune`；批量用 `set_neighbors_bulk` 一次提交所有出边、反向边按 target 聚合后分区并行写。其三，错误处理：单插入遇到 provider 错误直接 `?` 冒泡终止；批量把任务错误记成 `tracked_error!`，保留已产出的边继续走完，最后 guard 照常 complete。

相同点也值得点明：两条路径用同一份 `Config`（`l_build`、`pruned_degree`、`max_degree`、`max_backedges` 全部共用）、同一套 `robust_prune` 遮挡规则、同一个 `InsertRetry` 重试判定（f06）、同一个 `BackedgeBuffer` 反向边容器（f05）。批量不是另一套算法，而是把单插入的每一步换成"可并行的批量版本"：搜索从单点变成多任务动态取项，剪枝多一路批内候选，写回从逐条变成批量加聚合。理解这一点，就不会把 `multi_insert` 误当成独立于 Vamana 的另一条建图流程——它是同一套 Vamana 语义在高吞吐场景下的展开形式，所有参数与正确性不变量仍然共用。

## 一次操作里数据怎么变

设一批 8 个点 ids = `[1..8]`，`IntraBatchCandidates::Max(4)`，`max_minibatch_par=2`，看第 4 项（id=4）的候选来源与整批的写回轨迹。

### 第 4 项的候选池怎么形成

`candidates = IntraBatchCandidates::Max(4).get(8) = 4`。`around(ids, position=3, len=4)`（position 是 0 基，id=4 在下标 3）先算 `half = 4.div_ceil(2) = 2`，窗口起点 `3-2=1`，取位置 1,2,4,5 并跳过自身（下标 3），即 id = 2,3,5,6——与源码注释的例子一字不差。这 4 个批内 id 与图搜索 `visited` 里的老点一起进 `SortedNeighbors` 候选池，`robust_prune_with` 按遮挡规则决定保留哪些。注意它们是 internal id，尚未写进图，只能靠批内注入被看到。

### 整批的边与反向边

| 阶段 | 数据形态 | 变化 |
|---|---|---|
| Set Elements | guards = [g1..g8] | 8 个向量写入 Provider，拿到 internal id 1..8 |
| Candidate Generation | edges = Vec&lt;PendingEdge&gt; | 每项产出 (source, 剪后邻居)，含批内边 |
| aggregate_backedges | backedges = HashMap&lt;target, BackedgeBuffer&gt; | 按目标点折叠，写回次数降到目标点数 |
| set_neighbors_bulk | Provider 邻接表 | 8 个 source 的出边一次性提交 |
| 反向边分区 | 2 个任务各拿一半 target | 排序后 add_edge_and_prune，无写冲突 |
| guard.complete | guards 标记完成 | 插入生命周期结束 |

### 批内候选窗口的边界

若改成 `IntraBatchCandidates::None`，`candidates=0`，`around` 返回空迭代器（源码 `test_around_empty` 覆盖），剪枝不会额外看批内项。但如果此时 `backedges.len().div_ceil(8) <= work.len()`（8 项时 backedges ≤ 8 就触发），bootstrap 会补做一轮批内剪枝——这是空图初始建图的关键：第一批向量进来时图里几乎没老点，不靠批内互连就建不出可达的图。若改成 `All`，`candidates=8`，每项看整批，`resolved_candidates=8==work.len()`，bootstrap 跳过。

### 并行的时间轴

候选生成：`num_tasks-1=1` 个 spawned 任务 + 本地任务，共 2 路并行，从 `DynamicBalancer` 动态取 8 项。反向边提交：`num_tasks=2` 个任务各拿约一半 target，时间轴重叠。单条项的搜索耗时不变，但整批总时长约为串行的 1/2（理想情况下）——并行只加在"搜索—剪枝"与"反向边提交"两段，出边的 `set_neighbors_bulk` 是顺序的。

### 一次并行任务内的细节

再看候选任务实际怎么跑。`search_and_prune_batch` 从共享的 `DynamicBalancer`（包在 `Arc` 里）取一个 id（原子自增，无锁队列），调 `search_and_prune` 做搜索、注入批内候选、剪枝、产出 `PendingEdge`，然后回头取下一个——直到工作集耗尽。因为取任务由原子操作协调，某条点搜索慢不会阻塞别人：快的任务自然多取几个。这与静态切片不同，后者一旦分到慢点就整段拖尾。反向边任务则相反：用 `partition` 静态切片即可，因为每个 target 的处理成本相近（读一次邻接表、判重、必要时重剪）。

### set_neighbors_bulk 的顺序写

所有出边用一次 `set_neighbors_bulk` 提交，入参是 `(source, edges)` 的迭代。写回顺序对结果没有影响——每个 source 只写自己、各条目互不重叠——但实现选择顺序而非并行，源码注释的原因是"相较反向边聚合还不是瓶颈"。这一段的确定性反而有益：同一批输入写出的邻接表顺序稳定，加上反向边提交前的 `sort_unstable`，整批构建是可复现的。

<figure class="wiki-viz" data-viz="diskann-multi-insert-timeline" data-kind="timeline-gantt" data-title="多个 minibatch 在候选生成与反向边提交两段的时间轴重叠"></figure>

## 关键取舍

### 批内候选 All vs Max(n) vs None

`All` 召回最高但批大时候选池暴涨、剪枝平方成本明显；`Max(n)` 把窗口钉在位置相邻几项，成本可控，源码建议大批量高自相似数据用 `Max(32)`；`None` 最省，但只适合非时间相关数据，且要靠 bootstrap 兜底（反向边源点少时补批内边）。三档把"相关性强弱"与"批大小"两个维度交给调用方权衡。

### 并行搜索与顺序写回

候选生成与反向边提交都并行，唯独 `set_neighbors_bulk` 顺序。源码注释说后者"还不是大瓶颈"——把并行用在高成本段、顺序留在低成本段，避免给 Provider 引入并发写冲突。这是"按瓶颈分配复杂度"的取舍，不是"能并行就全并行"。

### 动态均衡 vs 静态切片

候选生成用 `DynamicBalancer` 原子取任务，注释说明理由是单项耗时数百微秒、远超同步开销；反向边提交用静态 `partition` 切片，因为每段工作量相近（按 target 数均分）。两种分配方式对应两种负载特征：不可预测的用动态，可预测的用静态。

### bootstrap 的启发式 8

`backedges.len().div_ceil(8) <= work.len()` 里的 8 是经验阈值，注释明说"rough heuristic, chosen to trigger frequently during the initial phases of build but rarely again"。它让空图初始批次强制补批内边，又在图成形后基本不触发。这是典型的"用简单启发式覆盖长尾场景"，代价是 8 这个数字没有理论依据，改它要同步更新文档注释。

### 一个 PendingEdge 喂两个下游

`PendingEdge` 同时是出边写出与反向边聚合的输入，避免了中间结构的重复构造。代价是 `edges` 在 `set_neighbors_bulk` 里被 `into_iter()` 消耗后就不能再用——所以 `aggregate_backedges` 必须在它之前调用。顺序依赖藏在执行流程里，读代码时要留意。

## 边界与常见误解

- 以为批内候选是"整批都看"，其实 `Max(n)` 只取位置窗口（`around` 环绕取 n 项），只有默认 `All` 才是整批。
- 以为 `None` 就完全不看批内，其实反向边源点极少时会触发 bootstrap 补批内边（空图初始建图靠它）。
- 以为批内候选取连续左邻居，其实 `around` 奇数长度偏左、且位置不足时环绕到批次尾部，可能包含首端的项。
- 以为并行度越高越好，其实 `max_minibatch_par` 是上限，候选生成用 `num_tasks-1` 个 spawn + 本地一份，反向边用 `num_tasks` 份；高并行只在各段独立、无写冲突时才有收益。
- 以为反向边任务失败会中断插入，其实错误只记 `tracked_error!`，已产出结果照常提交，`guard.complete()` 照常收口。
- 以为出边也并行写，其实 `set_neighbors_bulk` 是顺序提交；并行只在搜索—剪枝与反向边提交两段。
- 以为每个 source 可能写多次邻接表，其实 `multi_insert` 保证每个 id 最多一次 set 或 append，冲突在库内分区解决。
- 以为 `intra_batch_candidates` 的 `Max(n)` 在 core 里是比例，其实它是绝对条数上限，`get(batch_size)` 用 `min(n, batch_size)` 夹住。
- 以为 bootstrap 在 `All` 时也跑，其实 `resolved_candidates == work.len()` 时条件不成立，跳过——每项剪枝时已看过整批。
- 以为排序反向边是为了美观，其实 `aggregate_backedges` 返回 HashMap、遍历顺序不确定，不排序会导致相同输入产生不同邻接表，破坏可复现性。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann/src/graph/index.rs` | `multi_insert` / `set_elements` | 三阶段编排与并行写入 |
| `diskann/src/graph/index.rs` | `search_and_prune` / `search_and_prune_batch` | 批内候选注入与并行候选生成 |
| `diskann/src/graph/index.rs` | `aggregate_backedges` / `PendingEdge` / `set_neighbors_bulk` | 反向边折叠与批量出边写出 |
| `diskann/src/graph/index.rs` | `multi_insert_bootstrap` | 批内边不足时的兜底剪枝 |
| `diskann/src/graph/config/mod.rs` | `IntraBatchCandidates` / `max_minibatch_par` | 批内候选三档与并行度上限 |
| `diskann/src/utils/async_tools.rs` | `around` / `Around` / `partition` / `DynamicBalancer` | 位置窗口、不相交分区与动态均衡 |
| `diskann/src/graph/glue.rs` | `MultiInsertStrategy` / `seeded_prune_accessor` | 策略抽象与反向边任务的 accessor |
| `diskann-benchmark/src/inputs/graph_index.rs` | `MultiInsert` / `batch_parallelism` | 配置层翻译 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：本文所有符号的出处，本地为 Rust workspace v0.63.0，批量插入在 `diskann/src/graph/index.rs`。
- [DiskANN 项目 Wiki：论文与机制总览](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)：Vamana 动态插入与 Fresh-DiskANN 实时更新的背景。
- [Fresh-DiskANN 论文](https://arxiv.org/abs/2105.09613)：批量插入与图一致性维护的原始讨论。

## 与主核 / AI 的关系

这一页最值得迁移的模式是**"攒齐再提交"的批处理骨架**。逐条插入的固定成本（accessor 构造、写回、判重）在批量路径里被摊薄：搜索与剪枝并行、出边一次 bulk 写、反向边按目标折叠后并行补。这套"并行计算 + 顺序提交 + 冲突在库内解决"的结构，在任何需要高吞吐写入的系统里都适用——关键是识别出哪些段可以并行、哪些段必须串行，而不是无脑给所有阶段加锁。

第二点是**让"尚未可见"的数据也参与决策**。批内向量还没写进图，图搜索看不到它们；`IntraBatchCandidates` 通过位置窗口把它们显式注入候选池，避免时间相关数据漏边。这对应 AI 系统里一类常见问题：同一批次的数据彼此相关，却因为尚未落库而在检索/去重时被漏掉。解决办法往往不是"写完再补一遍"，而是在处理这一批时就给它们一个临时的互可见通道。

第三点是**用启发式覆盖长尾，并把阈值写进注释**。`backedges.len().div_ceil(8) <= work.len()` 里的 8 没有理论依据，但它精确瞄准"空图初始批次"这个长尾场景，且注释明说改它要同步更新文档。这种"承认是启发式、但把触发条件和调整成本都写清楚"的做法，比假装某个魔法数字有普适最优值要诚实得多——尤其对 AI agent 而言，理解一个机制的适用边界，比记住它的默认值更重要。
