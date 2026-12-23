---
project: diskann
feature: multithreaded-minibatch-parallel-insert
title: 多线程插入的 minibatch 并行：max_minibatch_par 同时管分片数、任务数与各个并行阶段
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/index.rs
    symbols: [DiskANNIndex, multi_insert, set_elements, set_chunk, search_and_prune_batch, search_and_prune, multi_insert_bootstrap, multi_insert_bootstrap_task, multi_insert_bootstrap_leaf, aggregate_backedges, add_edge_and_prune]
  - path: diskann/src/graph/config/mod.rs
    symbols: [Config, Builder, max_minibatch_par, intra_batch_candidates]
  - path: diskann/src/graph/config/defaults.rs
    symbols: [MAX_MINIBATCH_PARALLELISM, INTRA_BATCH_CANDIDATES]
  - path: diskann/src/utils/async_tools.rs
    symbols: [DynamicBalancer, partition, PartitionIter, arc_chunks, around]
  - path: diskann/src/provider.rs
    symbols: [SetElement, Guard, complete, set_element]
---

# 多线程插入的 minibatch 并行：max_minibatch_par 同时管分片数、任务数与各个并行阶段

<figure class="wiki-viz" data-viz="diskann-f61-parallel-timeline" data-kind="timeline-gantt" data-title="并行度 1 与 4 执行同一批 multi_insert 的教学时间轴：各阶段任务数的差异"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f61-parallel-timeline.html" title="并行度 1 与 4 执行同一批 multi_insert 的教学时间轴：各阶段任务数的差异" loading="lazy" style="width:100%;min-height:700px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 先讲个场景

索引的存储层已经把每个槽位的读写做成了线程安全的：槽位有状态标签，空闲编号有回收队列，纪元回收器等着最慢的读者。可如果上层建图仍然一次只插一条向量，存储层再快也没用——一次 `insert` 里搜索要读几十个邻居的邻接表、剪枝要算一批距离、反向边还要逐个写回，这些工作都发生在一条线程上。`DiskANNIndex::multi_insert` 把这批向量一起接进来，把这一整批的“准备金”切给多条任务同时花；旋钮就是 `Config::max_minibatch_par`，返回 `NonZeroUsize`。

这个旋钮不是简单的“开多少线程”。它同时决定了 `set_elements` 把批次静态切成几份、候选生成启动多少个 `tokio::spawn` 加一份本地任务、反向边提交切成多少区间，以及 bootstrap 时下行的并行度上限。默认值来自 `defaults::MAX_MINIBATCH_PARALLELISM = NonZeroU32::new(1)`，注释写着“谨慎地默认顺序执行”。下面按 `multi_insert` 源码顺序把这些分叉逐一走过，并厘清一个容易搞混的词：源码里的 `max_minibatch_par` 描述的是“这一个多插批里并发任务数的上限”，它并不是一条配置就切开多个独立的 mini-batch 再合并。

## 一句话职责

`multi_insert` 按 `max_minibatch_par` 决定并发任务上限：`set_elements` 用 `PartitionIter` 把批切成 `ntasks` 份并发 `set_element`；候选生成由 `(0..num_tasks - 1)` 个 spawn 加本地一份 `search_and_prune_batch` 从 `DynamicBalancer` 动态领项；反向边用 `async_tools::partition` 静态切成 `num_tasks` 段并行 `add_edge_and_prune`，全部任务汇合后再 `guard.complete()`。

## 机制是什么

`Config::max_minibatch_par` 在 `config/mod.rs` 里是字段 `max_minibatch_par: NonZeroU32`，文档注释写道：这是“迷你批插入并行度的最大值，设为 Some(x) 可启动迷你批插入；当迷你批插入收到的向量数超过这个数，会把它拆成若干轮，每轮最多这么多并行任务”。`Config::try_from_builder` 把 `builder.max_minibatch_par` 的 `Option<usize>` 交给 `non_zero_error` 校验：显式传 0 报配置错误，`None` 才落回默认 `MAX_MINIBATCH_PARALLELISM`。访问器有两个：`max_minibatch_par()` 返回 `NonZeroUsize`（`to_nonzero_usize` 在 64 位目标上无失败），`max_minibatch_par_u32()` 返回 `NonZeroU32`。`Builder` 上的设置函数 `max_minibatch_par(&mut self, par: usize)` 只是把 `Some(par)` 记下，真正的校验发生在构 `Config` 的 `try_from_builder` 时。也就是说，这个旋钮是“非零的正整数”，不存在 0 表示串行的约定——串行就是显式或默认取 1。

`multi_insert` 的签名把它需要的资源写在类型上：它取 `self: &Arc<Self>`、一个 `MultiInsertStrategy`、`context`、`vectors: Arc<B>` 与 `ids: Arc<[DP::ExternalId]>`，返回 `impl SendFuture<ANNResult<()>>`。要求 `Self: 'static` 是因为它要 `self.clone()` 造 `Arc` 副本，送进 `tokio::spawn` 里让子任务拥有 `'static` 生命周期；向量与编号用 `Arc` 也是同一原因——多个子任务共享只读的批视图，不必复制一条向量。策略要求 `MultiInsertStrategy<DP, B>`，它自带 `Seed` 关联类型，通过 `finish` 产出一个 `Arc::new(seed)` 供后续 `seeded_prune_accessor` 共享。

源码在文档里把 `multi_insert` 分成三阶段：**Set Elements**（把外部数据写进 provider、拿内部编号）、**Candidate Generation**（图搜索 + 剪枝，可选 bootstrap 补边）、**Graph Update**（批量写出边，聚合反向边后并行 `add_edge_and_prune`，最后 `guard.complete()`）。并行度在三段里的用法并不完全相同，这正是“同一批插入时间轴”那幅图的来源：候选生成的工作量不可预测（点与点搜索耗时不同），所以用 `DynamicBalancer` 动态取号；反向边按目标点聚合后每个键的工作量相对均匀，所以用静态分区；只有出边写回因访问器修改而顺序执行。

<figure class="wiki-viz" data-viz="diskann-f61-small-batch-degrade" data-kind="flow-chart" data-title="批大小小于并行度时的退化：set_elements 出空分区、DynamicBalancer 工作项不足、bootstrap 夹住 num_tasks"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f61-small-batch-degrade.html" title="批大小小于并行度时的退化：set_elements 出空分区、DynamicBalancer 工作项不足、bootstrap 夹住 num_tasks" loading="lazy" style="width:100%;min-height:700px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

三样数据决定并行怎么切。第一是工作分派器 `DynamicBalancer<T>`（`diskann/src/utils/async_tools.rs`）：字段只有 `items: Arc<[T]>` 与 `current: AtomicUsize`（初值 0）。`new(items)` 接住 `Arc` 切片，`next()` 做 `current.fetch_add(1, Relaxed)` 拿到下标再 `get(i)`，命中返回 `(&T, i)`，越界则退回 `fetch_sub(1)` 后返回 `None`；它的文档承诺“每个元素恰好被产出一次”。`all()` 给出整张切片，`len()` 给出项目数。多线程共享 `Arc<DynamicBalancer<_>>` 时，抢工作项只花一次 `fetch_add`。

第二是两种区间划分。`PartitionIter` 是迭代器，字段 `nitems`、`ntasks: NonZeroUsize`、`current`，每轮用 `partition_impl(nitems, ntasks, task)` 算 [`k = nitems / ntasks`、`m = nitems − k·ntasks`]：前 m 个任务分到 `k + 1` 个、其余分到 `k` 个，起点连续，返回互不重叠且等长差至多 1 的区间。`partition(nitems, ntasks, task)` 是同一算法的单次版本，`ntasks <= task` 时返回 `PartitionError`。源码测试 `test_partitioning` 对 `0..100` 的 `nitems` 与 `ntasks` 穷举覆盖性与不相交性，并允许空区间：`nitems` 为 0 时每个任务拿 `0..0`，`nitems` 小于 `ntasks` 时后面若干任务拿到空区间。`arc_chunks` 是第三种：按固定 `chunk_size` 切出 `Arc<[T]>` 的子切片 `ArcChunk`，条目是 `'static` 的，可以交给 spawn 的任务。

第三是配置常数在 `config/defaults.rs`：`MAX_MINIBATCH_PARALLELISM: NonZeroU32 = NonZeroU32::new(1).unwrap()`，随行注释是“谨慎地默认顺序执行”；同文件还有 `INTRA_BATCH_CANDIDATES: IntraBatchCandidates = IntraBatchCandidates::All`，注释是“谨慎地考虑批内所有候选”。配置层还允许 `experimental_insert_retry: Option<experimental::InsertRetry>`，`search_and_prune` 里 `self.config.experimental_insert_retry()` 给出重试策略，默认未配置时 `num_insert_attempts = 1`，即每点只搜一轮剪一轮，除非实验开关打开才可能翻倍 `search_l` 重试。

`PendingEdge<I>` 与 `BackedgeBuffer<I>` 是任务之间交换的载体：`PendingEdge` 只有 `source` 与 `edges: AdjacencyList<I>` 两个字段，`PendingEdge::new` 把它包起来；`search_and_prune_batch` 的每个任务把自己的结果攒成 `Vec<PendingEdge<DP::InternalId>>` 返回，汇到主流程的 `edges`；`aggregate_backedges(&edges)` 再把所有 `PendingEdge` 按目标点折叠成 `HashMap<DP::InternalId, BackedgeBuffer<DP::InternalId>>`——这个 `HashMap` 的键集合随后被 `partition(backedges.len(), num_tasks, i)` 切成与任务数相同的段，每段交给一个反向边任务。`Arc::new(backedges)` 之后各任务共享只读表，每个任务再从 `partition` 的区间里拿自己那段去遍历。`PendingEdge` 的 `edges` 是剪枝后的出边，`BackedgeBuffer` 里装的则是“反过来指向该 target 的那些 source”，两者的方向在 `aggregate_backedges` 里通过 `map.entry(*target).and_modify(|buf| buf.push(*source))` 固定下来。

`DynamicBalancer`、`PartitionIter`、`partition` 三者在源码里是有明确分工的：动态类用于工作量不可预测的候选生成，静态类用于等量切块。`DynamicBalancer` 的 `items` 在 `multi_insert` 里填的是 `guards.iter().map(|g| g.id()).collect()`，即本批所有新点的内部编号；`search_and_prune` 通过 `work.all()` 仍能看到整张切片，以 `around` 的窗口长度从 `Config::intra_batch_candidates().get(batch.len())` 取批内邻居。`next()` 的文档用“每个元素恰好产出一次”来描述这条契约，而并发由 `current` 的原子加一实现，不新增队列或锁字段。

配置在内存里也很轻：`Config` 本身是 `Clone` 的普通结构体，`max_minibatch_par: NonZeroU32` 只占 4 字节且永不为零，所以下游不需要再判空或判零；`DiskANNIndex` 仅持有一份 `config`、一个 `data_provider` 与一个 `scratch_pool: ObjectPool<SearchScratch<DP::InternalId>>`，没有专门的任务池或队列字段，任务本身就是 tokio 每次 `spawn` 出来的 future。`max_minibatch_par` 的 usize 版本由 `max_minibatch_par()` 访问器现算，在 64 位平台上 `to_nonzero_usize` 用 `try_into().unwrap()`，被标注为不可失败。

<figure class="wiki-viz" data-viz="diskann-f61-parallelism-tradeoff" data-kind="curve-plot" data-title="教学示意：max_minibatch_par 增大时吞吐与延迟方向（非实测）"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f61-parallelism-tradeoff.html" title="教学示意：max_minibatch_par 增大时吞吐与延迟方向（非实测）" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 并行度旋钮怎样从 Builder 走到执行点

`Config::max_minibatch_par` 在读路径上被调用的代码位置正好对应并行的每一处：`multi_insert` 开头的 `let num_tasks = self.config.max_minibatch_par();`；候选生成 spawn 循环 `(0..num_tasks.get() - 1)`；反向边提交 `(0..num_tasks.get())`；bootstrap 里有独立的 `num_tasks = self.config.max_minibatch_par().get().min(num_items).max(1)`。主流程的“候选生成”段与“反向边提交”段都直接看这个值，没有另外的线程池大小或队列深度参数：它设成 1，候选生成 spawn 0 个、本地照跑一份，反向边开 1 个任务（照常 spawn，再 join），效果是顺序；设成 p，候选生成最多 p 个任务，反向边必开 p 个任务。`multi_inplace_delete` 里也有同样的使用方式（`let max_minibatch_par = self.config.max_minibatch_par();`，并用 `async_tools::arc_chunks(ids, max_minibatch_par)` 把编号按此值切成块），同一旋钮同时约束批删的并发，本页不展开删除路径。

### Set Elements：按任务数静态切块、并行写

`multi_insert` 第一句就是 `let guards = boxit(self.set_elements(context, &vectors, &ids, num_tasks)).await?;`。`set_elements` 先 `if batch.len() != ids.len()` 返回 `ANNError::new(BatchIdMismatch)`，这正是 `BatchIdMismatch` 这个只在批插路径出现的错误类型；随后 `let partitions = async_tools::PartitionIter::new(batch.len(), ntasks);`，对每个区间 `r` 造一个 `tokio::spawn(context.wrap_spawn(future))`，future 里调 `self.set_chunk(&context, &batch, &ids, r)`。`set_chunk` 是叶子：对区间内每个下标顺序 `provider().set_element(context, &ids[i], batch.get(i)).await`，把返回的 `Guard` 推进 `output`；任何一次失败都 `.escalate("cannot support failures during `set_element` in multi-insert")` 返回错误。所有子任务 `join` 后，主流程按 `PartitionIter` 的顺序收集 guard，注释说“guards 的顺序与 batch 的顺序一致”，所以后面的 `guards.iter().map(|g| g.id())` 与 `vectors` 一一对应。这里用静态分区而非 `DynamicBalancer`：每个元素都要调一次 provider，成本相近，分区能省掉原子取项；且 `PartitionIter` 保证每项恰好归一个任务。

注意 `set_elements` 的 spawn 数是 `ntasks`，即使 `batch.len() < ntasks` 也会按 `PartitionIter` 给出空区间并发任务——空区间的子任务只是立刻返回，不破坏正确性，只是那一路的调度开销换来的是一个“什么都不做”的 future。源码没有在这里做 `.min(batch.len())` 的夹取。

### Candidate Generation：动态领项 + 本地一份

元素写完后，`work = Arc::new(DynamicBalancer::new(guards.iter().map(|g| g.id()).collect()))`；`seed = strategy.finish(self.provider(), context, &vectors, guards.iter().map(|g| g.id())).await` 产出供各任务共享的 seed。两者 `Arc::new` 后，`let handles: Vec<_> = (0..num_tasks.get() - 1).map(|_| ... tokio::spawn(context.wrap_spawn(future))).collect()` 启动 `num_tasks - 1` 个子任务；每个克隆 `self`、`seed`、`strategy`、`context`、`vectors`、`work` 再 `search_and_prune_batch`。主流程自己不等子任务，也直接执行同一函数处理 `work`（“在本地线程上运行最后一份任务”），拿到 `edges` 初值，再用 `for h in handles { h.await }` 逐个汇合，`Ok(Ok(mut v))` 就 `edges.append(&mut v)`，失败分支保留已产出的 `v` 并 `tracked_error!`。这两件事（本地参与、错误只记录不冒泡）的取舍留在关键取舍一节说，这里只强调并行机制：总任务数 = `(num_tasks − 1)` 个 spawn + 1 个本地 = `num_tasks`；当 `num_tasks == 1` 时 spawn 数为 0，完全退化成在当前线程串行跑完所有工作项。

`search_and_prune_batch` 本身很短：先 `strategy.seeded_prune_accessor(self.provider(), context, seed, self.max_occlusion_size())` 为这个任务建一个从共享种子出发的剪枝访问器，`let mut prune_scratch = prune::Scratch::new()`，然后 `while let Some((_, position)) = work.next()`，对每一项调 `self.search_and_prune(&strategy.insert_strategy(), context, batch, work.all(), position, &mut accessor, &mut prune_scratch)`，把返回的 `PendingEdge` 推进 `output`。它把 `work.all()` 当作整批编号切片传给 `search_and_prune`，是为了让剪枝能从批内取相邻候选；并行度并不改变 `work.all()` 的内容——每个任务都能看到全部批编号，只看它能自取相邻项。

### 单项搜索与剪枝：并行之下跑的是同一套 Vamana

`search_and_prune` 里对单个 `position`：用 `ids[position]` 取内部编号、`batch.get(position)` 取向量；`strategy.insert_search_accessor(&self.data_provider, context, vector)` 拿一个面向插入的搜索访问器；`accessor.num_starting_points().await` 查起点数量；`self.search_scratch(self.l_build(), num_start_ids)` 从对象池获取搜索暂存区。然后 `num_insert_attempts` 由 `experimental_insert_retry` 决定（默认 1），循环里 `VisitedSearchRecord::new(...)` 记下访问过的节点作候选，`self.search_internal(None, &mut accessor, &mut scratch, &mut search_record).await` 跑图搜索；`candidates = self.config.intra_batch_candidates().get(batch.len())` 换算成位置窗口的宽度（`IntraBatchCandidates` 三档 `None` / `Max(NonZeroU32)` / `All`，默认 `All`），`self.robust_prune_with(prune_accessor, internal_id, async_tools::around(ids, position, candidates).copied(), &mut search_record, prune_scratch, options).await` 把批内窗口的编号作为额外候选与搜索到的候选合并后剪枝。`options.force_saturate` 来自 `insert_retry.is_some_and(|v| v.should_saturate(attempt))`；剪枝完成后按 `should_retry` 决定是否 `search_l *= 2`、`scratch.resize(search_l)`、`scratch.clear()` 重搜；结果是 `PendingEdge::new(internal_id, std::mem::take(&mut prune_scratch.neighbors))`。这一段与单条 `insert`（f01）共用 `robust_prune_with` 与同一份 `Config` 的 `alpha`、`pruned_degree`、`l_build` 等，并行只是让多个位置同时走这套逻辑，每个任务各有自己的 `prune_scratch` 与访问器，没有共享可变暂存区。

### 写边：顺序出边

所有任务的 `edges` 汇齐后，主流程对 `(source, edges)` 做一遍顺序的 `set_neighbors_bulk`：`accessor.neighbors().set_neighbors_bulk(edges.into_iter().map(|PendingEdge { source, edges }| (source, edges))).await?`。源码注释坦白：“目前这看起来不是大瓶颈（相比反向边聚合）”，所以不并行，顺带保证每个新点只写一次邻接表、不与反向边任务争用同一批目标点；`aggregate_backedges(&edges)` 在 `edges` 被 `into_iter()` 消耗之前已经完成（此处在第 908 行调用，第 953 行才消耗 `edges`）。

### 反向边：静态分区并行 `add_edge_and_prune`

主流程随后 `for i in 0..num_tasks.get()` spawn 一批任务，每个任务自己 `seeded_prune_accessor(...)` 建访问器、新建 `prune_scratch` 与 `sorted_buf`，用 `let range = async_tools::partition(backedges.len(), num_tasks, i)?` 取不相交区间，`backedges.clone().iter().skip(range.start).take(range.len())` 遍历自己那段里的 `(source, adj_list)`。对每个键先 `sorted_buf.clear(); sorted_buf.extend_from_slice(adj_list); sorted_buf.sort_unstable()`——源码注释：“对反向边排序，使 `add_edge_and_prune` 产生与 HashMap 迭代顺序无关的确定结果”，然后调 `add_edge_and_prune(&mut accessor, &sorted_buf, *source, &mut prune_scratch, None)`。`add_edge_and_prune` 先 `get_neighbors(source, &mut adj_list)` 读出现有邻接表，`extend_from_slice(targets)` 追加新反向边并得到新增条数 `num_new_edges`；若一条没加且没有要删的边则直接返回；若 `adj_list.len() <= self.max_degree_with_slack()` 则视情况 `set_neighbors` 或 `append_vector(source, edges)`；否则 `robust_prune_list(accessor, source, &adj_list, scratch, prune::Options { force_saturate: false })` 重剪后 `set_neighbors`。分区的不相交性保证两个任务不会同时改同一个 target 的邻接表——这正是并行安全的关键：不需要在 `add_edge_and_prune` 内部加锁，也没有“两个任务写同一个邻接表后谁覆盖谁”的问题，因为 `partition` 把每个 target 分给了唯一任务。

### Bootstrap：候选不足时的批内二次剪枝，同样受并行度约束

候选生成后，代码检查 `resolved_candidates = self.config.intra_batch_candidates().get(work.len()).max(1)`，当 `resolved_candidates < work.len()` 且 `backedges.len().div_ceil(8) <= work.len()` 时（反向边源点太少，说明新点很少被旧图选中），调 `self.clone().multi_insert_bootstrap(|| strategy.insert_strategy().prune_strategy(), context.clone(), edges)` 对每条 `PendingEdge` 重新剪枝：`multi_insert_bootstrap_leaf` 把 `current.edges` 与批内其余点的 `source`（去掉自环）拼成候选 `AdjacencyList::from_iter_untrusted`，建 `prune_accessor`，以 `prune::Options { force_saturate: true }` 调 `robust_prune_list`——注释说 bootstrap 期间希望图尽可能稠密以便早期导航。`multi_insert_bootstrap` 自身又做一次并行：`num_items = edges.len()`，`num_tasks = self.config.max_minibatch_par().get().min(num_items).max(1)`，把 `edges` 塞进 `DynamicBalancer`，spawn `num_tasks - 1` 个 `multi_insert_bootstrap_task`，本地再跑一份，所有结果合并。这里第一次出现了对批大小的显式夹取：`min(num_items)` 让批小于并行度时任务数退到 `num_items`，`max(1)` 保证单元素批时至少有一个本地任务、`num_tasks - 1 = 0` 不会下溢；源码注释明确说明 `num_tasks - 1` 不会 underflow。bootstrap 后重新 `aggregate_backedges(&edges)` 得到新的反向边表，再从 Graph Update 阶段继续。

### 反向边任务全部结束后才 complete

反向边任务逐个 `handle.await`，错误同样只 `tracked_error!` 记录、不提前返回；`Ok(Ok(()))` 才什么都不记。所有 handle 汇合后，`for guard in guards { guard.complete().await; }` 收口。`provider.rs` 的 `Guard` trait 文档说明它有三个职责：把内部编号与外部编号的关联交给算法、生命周期覆盖整个插入操作、`complete` 标志成功完成，如果在 `complete` 之前被丢弃则通知 provider 失败以便清理内部状态；`SetElement::set_element` 的文档补充“调用者在操作成功完成后才 `complete`，失败的外部执行可以回滚外部到内部的映射，但不能回收本地槽位”。批量插入里所有 guard 都活到最后才 complete，说明在这段时间内该批的所有槽位都由 guard 占着，provider 不能把它们当作回收候选取用——这保证了并行阶段读到的新批槽位不会在别的任务完成之前被释放。

### 错误与取消在并行里的传播

与单插入“遇错即 `?` 冒泡”不同，批量路径里 `set_elements` 的失败是最严格的：它用 `?` 冒泡，因为数据没写进去后续无从谈起，`set_elements` 的句柄错误会 `escalate(...).into_ann_result()?`。候选生成与反向边阶段则宽容：`search_and_prune_batch` 返回 `BatchResult`，即 `Result<Vec<PendingEdge<_>>, (Vec<PendingEdge<_>>, ANNError)>`，一个任务失败仍交回它已算出的 `PendingEdge`，主流程 `tracked_error!` 后继续；`tokio::spawn` 的 JoinError（任务 panic 或被取消）也只记日志，各自 append 已产出的部分。bootstrap 用 `?`：`multi_insert_bootstrap` 把子任务的错误汇总在 `Ok(next)` 里（叶子失败只记 `tracked_error!` 并丢弃那项的结果）。需要明白的是，这并不宣称“多插是原子的”：`set_elements` 已经写入的数据即使后面某一步失败也不会回滚，代码注释说错误处理“目前正在修订”。

### 并行度设大一定更快吗

源码没有给 `max_minibatch_par` 的推荐值，唯一明写的判断是 `defaults.rs` 的“谨慎地默认顺序执行”。可以从源码结构推出收益与代价在哪里：候选生成每项都要访问 provider 读邻接表、算距离、剪枝，多个任务抢同一批热点邻接表会加大缓存争用；`search_scratch` 从对象池取、各任务独立，不会互相阻塞；`DynamicBalancer` 的 `fetch_add` 同步成本相对单项工作“数百微秒”很小，源码注释据此说工作耗时“可能远超同步开销”。反向边提交里每个任务要克隆 `Arc<Backedges>` 等共享数据并 `tokio::spawn`，即便某个分区的反向边非常少，也照样为一整个任务花调度。因此对吞吐而言，能并行的段（候选生成、反向边）会随 p 变大而摊薄 wall-clock 时间，但单批的完成延迟等于“最慢那片的时间 + 汇聚 + 串行段”，p 越大每片变短、启动与汇聚成本却相对固定，极端小批时只增加调度。图的正确性不因 p 变化：p=1 只是所有任务都在当前线程顺序跑，与 p>1 走同一套 `search_and_prune` 与 `add_edge_and_prune`、共用同一份剪枝参数。

## 一次操作里数据怎么变

设 `max_minibatch_par = 4`，批里 8 个向量（外部编号 `e0..e7`，对应内部编号 `i0..i7`）。按源码顺序：

1. `multi_insert` 取 `num_tasks = 4`。`set_elements` 看到 `batch.len() == ids.len() == 8`；`PartitionIter::new(8, 4)` 给出 `0..2、2..4、4..6、6..8` 四段；4 个任务各自 `set_chunk` 顺序调 `provider.set_element`，每段产 2 个 `Guard`；主流程收集得到按批顺序排列的 8 个 guard，`work` 的 `items` 变成 `[i0..i7]`，`current = 0`。
2. `strategy.finish(provider, context, &vectors, guards.iter().map(|g| g.id())).await` 产生 `seed`；包成 `Arc`；`work = Arc<DynamicBalancer<[i0..i7]>>`。由于 `num_tasks = 4 > 1`，spawn 3 个子任务；主流程也调一次 `search_and_prune_batch`。4 个任务各自 `work.next()` 用 `fetch_add` 领到互不相同的 `0..7` 下标，各自 `search_and_prune` 跑搜索、批内候选、剪枝，产出对应 source 的 `PendingEdge`；谁先做完谁取下一个（可能某个任务多做一项）。
3. 四个任务的 `Vec<PendingEdge>` 汇成 `edges`；`aggregate_backedges(&edges)` 得到按 target 聚合的 `HashMap<target, BackedgeBuffer>`；若 `resolved_candidates < 8` 且 `backedges.len().div_ceil(8) <= 8` 会走 bootstrap：这里 `intra_batch_candidates` 默认 `All`，`resolved_candidates = get(8) = 8`，条件不成立，跳过 bootstrap。
4. `set_neighbors_bulk` 顺序写出 8 条出边到各自 source 的邻接表；`backedges` 被 `Arc::new` 共享。
5. 反向边任务 `for i in 0..4` spawn 4 个，每个用 `partition(backedges.len(), 4, i)` 分到不相交的一段 target，排序后逐个 `add_edge_and_prune` 更新各自邻接表。不同任务写不同 source 的邻接表，不需要锁。
6. 4 个 handle 全部 `await` 完，`guards` 的 8 个 guard 逐个 `complete()`。

若 `max_minibatch_par = 1`：`set_elements` 的 `PartitionIter::new(8, 1)` 给一个区间 `0..8`，一个人写完；候选生成 spawn 0 个任务，本地一份遍历 8 项；反向边 spawn 1 个任务跑 `partition(len, 1, 0)` 的唯一区间；最终结果与 p=4 走同一套逻辑，只是没有并发。

若 `max_minibatch_par = 4` 但批只有 1 个向量：`set_elements` 仍 `PartitionIter::new(1, 4)` 出 `0..1、1..1、1..1、1..1`，四个任务里三个空转；候选生成 spawn 3 个，四个任务抢 `DynamicBalancer` 里唯一一项，只有抢到 `current = 0` 的那一个干活，其余三个立即返回；若触发 bootstrap（例如把批内候选设为 None），bootstrap 的 `num_tasks = min(4, 1).max(1) = 1`，不 spawn 子任务。

再看批外的另一条线：`multi_inplace_delete` 对编号列表也用 `async_tools::arc_chunks(ids, max_minibatch_par)` 按这个并行度成块，再对每块起任务做删除；这里没有 `DynamicBalancer`，静态等长的 `ArcChunk` 就让每个任务处理固定数量的编号。也就是说同一个 `max_minibatch_par` 在插入时约束的是“这一批插入有多少并行任务”，在批删时约束的是“同时处理多少块编号”。对使用者而言，调大它影响的是吞吐与资源占用，不改变单个点的剪枝规则；对源码读者而言，查询这个配置出现过的每一处，比只记一个标语更有用。

## 关键取舍

其一，动态还是静态。候选生成每项的搜索深度随图结构和向量位置变化很大，所以 `DynamicBalancer` 用原子取项让快的任务多做；反向边提交在 `aggregate_backedges` 后每个 target 只有一份邻接表要改，代价相近，所以 `partition` 静态等分，既省原子又是保证“不相交写”的最自然实现；`set_elements` 同理按 `PartitionIter` 静态切块。

其二，默认 1。若吞吐默认开多线程，任何小批或依赖 provider 内部线程安全的调用都会突然带上并发成本甚至潜在外层竞争；默认 1 让行为与单条插入一样可预测，调用方要在真正需要大批量并发时显式 `Builder::max_minibatch_par(n)`。

其三，错误尽量吞掉、保留已得部分。候选生成和反向边阶段的错误通过 `tracked_error!` 记录后继续；这让一次插入不因某个点的暂时失败而全批丢弃，代价是“`multi_insert` 返回 `Ok(())`”并不等价于每个点的每条边都已写入，调用方若需要严格语义要自己查日志或改用单条插入。

其四，本地参与最后一份。`(0..num_tasks - 1)` 个子任务加主流程自己跑一份，省掉一次 spawn、也不让调用线程闲置；代价是主流程必须在本地跑完才去 join，汇聚顺序固定为“本地结果在前、子任务结果依 handle 顺序 append”。

其五，双工号与任务数在批边缘的差别。单条插入每次都要在当前线程完成搜索—剪枝—写回三步；批量在 `set_elements` 一次并行写入同批数据、共享 `seed`、共享 `work`，并在 `Graph Update` 用一次 `set_neighbors_bulk` 批量写边。所以即便把 `max_minibatch_par` 固定为 1，`multi_insert` 也不是把 `insert` 循环 N 次：它仍有批内候选窗口、反向边聚合后同一 source 只写一次、guard 跨全程保护；并行度只决定这些共享步骤由多少任务同时推进。源码不给推荐值，是因为合适的值取决于核心数、provider 的并发能力与数据分布，这些都不在库的抽象之内。

## 边界与常见误解

- **“max_minibatch_par 是把一批拆成多个 mini-batch 分别建索引。”** 按 `multi_insert` 实际实现，一批数据在 Set Elements 里按 `PartitionIter` 切给 `ntasks` 个任务只是并行写数据，候选生成与反向边也都在这同一个批里并行；源码没有把批切成独立子批、各自建图再合并的代码。配置注释里的“拆分”说的是并行任务的上限，理解成“并发度旋钮”更贴近代码。
- **“默认并行度是多线程。”** `MAX_MINIBATCH_PARALLELISM` 是 `NonZeroU32::new(1)`，默认顺序；`Builder::max_minibatch_par(0)` 会被 `non_zero_error` 拒绝，只有非零值合法。
- **“批里向量少于并行度就报错或被忽略。”** `set_elements` 的 `PartitionIter` 允许空区间，空任务立刻返回；`DynamicBalancer` 对越界返回 `None`；bootstrap 用 `.min(num_items).max(1)` 明确把 `num_tasks` 夹到批大小，因此小批只是并行为零或部分并行，不会出错。
- **“并行度增大会让结果或召回改变。”** 每个任务对每一项跑的是同一套搜索与 `robust_prune_with`，反向边提交前对 `HashMap` 顺序做了 `sort_unstable` 以保证确定性；并行度改变的是任务时钟与调度，不改变剪枝参数与候选集合的定义。`resolved_candidates` 与 bootstrap 触发条件只依赖 `intra_batch_candidates` 与批数据，也不看并行度。
- **“所有阶段都按同一方式并发。”** 不是：`set_elements` 按 4 的静态分区开 `num_tasks` 个 spawn；候选生成只 spawn `num_tasks - 1` 个、本地跑一份；出边 `set_neighbors_bulk` 在 `multi_insert` 第一个 spawn 语句结束的 `Graph Update` 段是顺序的；反向边按 `num_tasks` 个任务静态分区；bootstrap 额外夹到 `min(批大小)`。  

## 源码落点

- `diskann/src/graph/index.rs`：`DiskANNIndex::multi_insert`（第 812 行起）、`set_elements`、`set_chunk`、`search_and_prune_batch`（第 540 行起）、`search_and_prune`（第 353 行起）、`multi_insert_bootstrap` / `_task` / `_leaf`（第 594–740 行）、`aggregate_backedges`、`add_edge_and_prune`（第 2260 行起）、`PendingEdge`、`BatchIdMismatch`。
- `diskann/src/graph/config/mod.rs`：`Config` 的 `max_minibatch_par` 字段与访问器（第 203 行、373 行、413 行）、`Builder::max_minibatch_par`（第 698 行）、`IntraBatchCandidates` 枚举与 `get`。
- `diskann/src/graph/config/defaults.rs`：`MAX_MINIBATCH_PARALLELISM`、`INTRA_BATCH_CANDIDATES`。
- `diskann/src/utils/async_tools.rs`：`DynamicBalancer`（第 155 行起）、`PartitionIter` 与 `partition`（第 289–364 行）、`arc_chunks`（第 220 行起）、`around`（第 51 行起）。
- `diskann/src/provider.rs`：`SetElement`、`Guard`、`complete`、`set_element` 的约定（第 262–308 行）。

## 参考

- 上游仓库：[microsoft/DiskANN](https://github.com/microsoft/DiskANN)（`diskann/src/graph/index.rs` 当前实现）。
- 本系列：[`f07-multi-insert-batch.md`](f07-multi-insert-batch.md)（三阶段与批内候选），[`f08-workingset-cache-reuse.md`](f08-workingset-cache-reuse.md)（`seed` 与工作集）。
- 外部：[Tokio 的 `spawn` 与 `JoinHandle`](https://docs.rs/tokio/latest/tokio/task/fn.spawn.html)。

## 与主核 / AI 的关系

主核 `DiskANNIndex` 的 `insert` 与 `multi_insert` 是同一个 Vamana 算法体系下的两条入口，共享 `Config` 的剪枝参数、`robust_prune` 系列与邻接表操作；本页只是把 `multi_insert` 里与并行度有关的环节抽出来细看。对 AI 知识库的批量导入（例如一次性灌入一批新文档的向量），开发者可以把 `max_minibatch_par` 调成与可用核心数相当的数，让候选生成与反向边提交并行，而单条在线插入保持默认；同时要接受 `multi_insert` 对子任务错误的宽容语义，关键数据导入后做一次检索抽检或重建校验。理解它不是“拆小批建图”，也就不会误以为调大它不仅提速还会改变图的构造顺序语义。
