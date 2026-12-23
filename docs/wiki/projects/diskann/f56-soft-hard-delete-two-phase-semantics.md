---
project: diskann
feature: soft-hard-delete-two-phase-semantics
title: 软删除与硬删除两阶段语义：delete 只让结果退场，release 要等入边归零
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/provider.rs
    symbols: [Delete, delete, release]
  - path: diskann/src/graph/index.rs
    symbols: [inplace_delete, inplace_delete_inner, multi_inplace_delete, add_edge_and_prune, drop_adj_list]
  - path: diskann/src/graph/glue.rs
    symbols: [InplaceDeleteStrategy, get_delete_element]
  - path: diskann-providers/src/model/graph/provider/async_/table_delete_provider.rs
    symbols: [TableDeleteProviderAsync, delete]
  - path: diskann-providers/src/model/graph/provider/async_/inmem/provider.rs
    symbols: [release]
  - path: diskann-bftree/src/provider.rs
    symbols: [BfTreeProvider, delete]
  - path: diskann-benchmark/src/index/streaming/full_precision.rs
    symbols: [Release]
---

# 软删除与硬删除两阶段语义：delete 只让结果退场，release 要等入边归零

<figure class="wiki-viz" data-viz="diskann-f56-delete-states" data-kind="state-diff" data-title="同一编号的三态对比：存活、软删后仍可被图展开、release 后才可复用"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f56-delete-states.html" title="同一编号的三态对比：存活、软删后仍可被图展开、release 后才可复用" loading="lazy" style="width:100%;min-height:700px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 先讲个场景

一个检索服务每天下架几百条内容。用户要求下架后不再搜到这条，但运维还想回收它占的编号与内存；更麻烦的是，图里还有别的点指向它，直接抹掉会让别人跳到悬空边上。DiskANN 的 `Delete` trait 对这种需求给出了一个两阶段的名字：小写的“软删除”与“硬删除”在源码里并不是两个 API，而是 `delete` 与 `release` 分工的通俗描述。`delete(context, gid)`（这里写外部编号）在 trait 文档里明确被称作 **soft delete**：此编号不应再由检索结果返回，但还可能被它的私有编号在展开邻接表时访问。`release(context, id)` 接收内部编号，语义是“已无入边，可安全放手”。两者之间隔着其它点何时不再指向它、以及谁来判断这件事。下面先看这层约定本身，再看各种 provider 如何实现它。理解这条线索，就能知道为什么搜索结果、图中的边、内存中的编号三者会在同一瞬间处于不同状态。代码中的 `Delete` 只声明行为约定，没有规定必须使用哪套结构。

## 一句话职责

`Delete::delete` 负责供应器层面的逻辑删除：外部编号失效、状态变为删除；`Delete::release` 负责回收协议：在无入边时交出内部编号，索引此后不再用旧 accessor 访问它，直到 `SetElement` 再次给出同一编号。图侧的 `inplace_delete` 用局部修补减少入边并按需清空被删顶点自己的邻接表；它本身不调用 `release`。

## 机制是什么

先看 `diskann/src/provider.rs` 里 `Delete` 的文档。`delete` 的注释说：注意内部向量编号可能仍可达；就图索引而言，这相当于一次 **soft delete**，被删编号不应再作为搜索结果返回，但在图节点扩展时仍可能通过私有编号被访问。`release` 的注释说：调用者（索引）只在该点已无任何入边时才调用它；索引保证在 `release` 被调用之后，不会再通过从 `self` 派生的 accessor 去取该内部编号，直到 `SetElement` 给出该编号。这两段话把责任的归属写得清楚：判断“有没入边”是索引侧的事（通过它的删除与维护流程），而供应器负责真正把编号让出来。中间层不提供事务；一个索引若只调 `delete` 不调 `release`，就停在一个“不可见但未复用”的稳定状态——这完全合法。

接下来是关键观察：trait 只规定语义，实现由 provider 定义。`TableDeleteProviderAsync` 的 `delete` 是往一个原子位表置位，未碰向量与邻接表；`BfTreeProvider::delete` 直接删除全精度与量化向量条目，并让底层存储决定之后的状态；`diskann-inmem` 的 provider 把槽位交给 EBR 的 `retire`，编号的复用等 `Store::try_drain`。甚至同一 crate 里 `diskann-providers` 的 `DefaultProvider` 与 `diskann-inmem` 的 `Provider` 是两个不同的东西，`release` 的实现在前者里重标删除位并清邻接表，在后者里是空函数。因此“软删但编号保留”的图只是其中一个具体 provider 的行为，不是整个项目的共同事实。

<figure class="wiki-viz" data-viz="diskann-f56-provider-fork" data-kind="flow-chart" data-title="删除请求的分叉：delete 落到 soft 位表、直接移除或 EBR retire，由 provider 决定"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f56-provider-fork.html" title="删除请求的分叉：delete 落到 soft 位表、直接移除或 EBR retire，由 provider 决定" loading="lazy" style="width:100%;min-height:620px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`Delete` 没有自己的数据结构，它是一组方法签名：`delete(&self, context, gid: &ExternalId)`、`release(&self, context, id: InternalId)`、`status_by_internal_id`、`status_by_external_id`、批量版 `statuses_unordered`，以及可选的删除标记迭代之类。签名上两处差异很要紧：`delete` 用**外部**编号，`release` 用**内部**编号。所以在两阶段之间，调用方必须先把外部编号换成内部编号并记住它——一旦删除把外部映射清掉，就再也查不回去了。`multi_inplace_delete` 的注释专门提醒这一点：它在删之前就把这一块所有外部编号转换成内部编号存进 `HashSet`，因为 `inplace_delete_inner` 可能真的把映射删掉。

`TableDeleteProviderAsync` 的结构就三块：`delete_table: Vec<AtomicU32>`、`max_size: usize`，加上派生出来的除法。每个字管 32 个编号，置位用 `fetch_or(mask, AcqRel)`，`is_deleted` 用 `Acquire` 读。它的模块注释说明这是为了在尽量减少竞争的前提下只略多占些空间，并警告 `count()`、`clear()`、`is_empty()` 不保证线性化——所以这些只能用于测试或运维观测，不能拿来做一致性判据。`DefaultProvider` 还持有邻接表存储与向量存储；`delete` 只改位表，`release` 除了清删除位还执行 `set_neighbors_sync(id, &[])` 清空它的邻接表。这就是“软删不碰图，硬删收尾清表”在代码里的样子。

`diskann-inmem/src/provider/mod.rs` 的 `Provider` 是另一种数据形状：`mapping` 把外部编号映射到内部 `u32`，`representation` 存向量与邻接表。`delete` 拿 `mapping.occupied_entry(gid)` 的 guard，成功就调 `Representation::retire`，然后才 `entry.delete()` 释放外部映射；`release` 是空实现。它没有“已删但仍可读”的向量状态——`retire` 后 `status_by_internal_id` 立即返回 `Deleted`，读者能不能碰那槽由 EBR 决定。`ElementStatus` 枚举只有 `Valid` 与 `Deleted` 两种面值，没有第三种“软删”状态；两阶段是世界语义，不是某个枚举值。`NeighborProvider` 这一侧只保存邻接表，与删除位是分开的：所以会出现“状态是 `Deleted`、邻接表却还指着它”的合法快照，也会出现“状态已清回 `Valid`、邻接表是空”的 `release` 后状态。`InplaceDeleteWorkList` 这个名字容易被误当成持久队列，它其实是 `inplace_delete_inner` 的返回值：一个 `replace_candidates` 向量加一个 `in_neighbors` 向量，只在一次调用栈里存在。另有一条要点来自 `add_edge_and_prune` 的 `to_remove: Option<&HashSet<DP::InternalId>>`：待滤除的是一组编号，而不是 provider 的位表查询；它只作用在**被更新的来源**的邻接表上，不做全图扫描。理解这几个结构的每一个都属于“一次调用”的局部，有助于阅读后面每一步的修改对象到底是谁。还要记住，`ElementStatus` 只看得出“这一时刻能不能被当作有效条目回应”，它并不区分“已经达到无入边条件但还没人调用 `release`”与“还有入边残留”；这两者的区别只能从邻接表与维护日志里看，而不在这枚枚举里。

## 怎么实现的

### 内部删除：先挡住可读性，再修入边

`inplace_delete_inner` 的次序是：把外部编号转内部编号；对 `VisitedAndTopK` 先用 `get_delete_element` 取删除点元素（在调 `data_provider.delete` 之前，好让硬删实现也能把这向量当查询）；然后 `self.data_provider.delete(context, id)`，失败就 `escalate`；接着构造 `InplaceDeleteStrategy` 的 `prune_accessor`，按其方法（`OneHop`、`TwoHopAndOneHop` 或 `VisitedAndTopK`）算出 `InplaceDeleteWorkList { replace_candidates, in_neighbors }`；最后算边更新映射 `edges_to_add`。外层 `inplace_delete` 收到映射后建 `delete_set`（只含被删的内部编号），对每个来源调 `add_edge_and_prune`，把 `Some(&delete_set)` 传作可选 `to_remove`：该函数读来源现行邻接表，把已删编号滤掉——`did_remove` 记住是否真滤掉过——再 `extend_from_slice(targets)` 补边，若无新边也没移除，就提前返回；否则按容量决定直接 `set_neighbors`/`append_vector` 或走 `robust_prune_list`（这里 `force_saturate: false`）。之后 `drop_adj_list(&mut accessor.neighbors(), vector_id)` 用 `set_neighbors(vector_id, &[])` 清空被删点自己的邻接表。要注意 `robust_prune_list` 的 `allow_transient`：注释说向量在某些 **hard-delete** provider 里可能已经取不到了——同一个函数要在“删后仍可读”和“删后不可读”的 provider 上都能工作。所以这里不是“删除只标位”的纯流程，而是对硬删实现也要能跑的通用实现。

### 搜索结果为什么不含软删点

软删的语义之一是“不作为结果返回”。`search_internal` 只算出 `scratch.best`；把结果补齐成最终 `output` 的是策略的 `search_post_processor().post_process(...)`。`DefaultPostProcessor` 做的第一件事就是按 `deletion_check` 检查排在最前的候选，被删的跳过、继续填后面的。这一过滤发生在返回之前，而不是靠图的边干净。因此即使修补漏掉了某条入边、导航把候选送进了已删点，检索输出依然会把结果滤掉。测试里可以用 `TableDeleteProviderAsync::delete` 直接造出“已标位但邻接表未修”的图，检查过滤是否生效；这是软删的独立证据。

### `drop_adj_list` 才清空被删点自己的表

`drop_adj_list(&self, accessor, vector_id)` 的实现只有一句：`accessor.set_neighbors(vector_id, &[])`。注释解释依赖“被删点表先空，再删指向它的边”这种先后，是为了兼容一次 `inplace_delete` 尚未收尾时调用 `drop_deleted_neighbors` 的情形。注意它在 `inplace_delete` 的末尾、在 `add_edge_and_prune` 之后调用；次序和 `inplace_delete_inner` 内先删后改不同，正是为了让批处理能先把所有边意图算出来再统一应用。`multi_inplace_delete` 里每个内层任务完成后把来源合并、清空各被删点邻接表，也没有 `release` 调用。

### 批量删除：先并行算意图，再统一落边

`multi_inplace_delete` 按 `max_minibatch_par` 分块，每块把编号先转成内部编号存进 `ids_to_delete`，再为每个编号 spawn 一个 `inplace_delete_inner` 任务，收集每份 `edges_to_add`。收集完把全部来源放进共享工作队列，多个任务抢锁取出一个来源调用 `add_edge_and_prune`；传入的可移除集合包含本批**全部**已删编号，因此同一个来源若同时邻接多个被删点，会在一次修改里一起被剔掉。若某个子任务返回 `Err` 或 join 失败，它只被记为 `tracked_error!`，该失败的 `edges_to_add` 直接不进 collection，其他任务继续跑——所以批量调用返回 `Ok` 不代表每个被删点都修成了。整个批量流程不调 `release`。

### trait 文档给出的 release 合同

`release` 的承诺有两部分：**调用时机**——只在无入边时；**调用后**——索引保证不会再经从该 provider 派生的 accessor 取该内部编号，直到 `SetElement` 返回它。前一分句是保证安全的理由：没人还会用旧 accessor 跨过它去读这块内存；后一分句定义的是“重新可见”的时刻。而 `SetElement` 返回同一个编号时，之前的 accessor 必须已不再使用——否则读到的会是新数据。也正因为它是“保证”，`release` 在 trait 上无返回值区分“被拒绝”：调用方要自己保证时机。`inplace_delete` 没有替你调 `release`，它的任务到“局部修补完成、自己邻接表清空”为止；何时从“已删、无入边”过渡到“已释放”，由上层调度决定。

### 谁调用 release：基准里的清理 runner

源码里明确的 `release` 调用方在基准路径：`diskann-benchmark/src/index/streaming/full_precision.rs` 的 `Release` 是一个 `Build` 实现，`build(range)` 遍历一段内部编号，对 `status_by_external_id(...).is_deleted()` 为真的逐个 `provider.release(ctx, internal_id)`。它与 `DropDeleted` 一起组成 `StreamStats::Maintain` 里的两个维护项。注意它的注释：这只针对 `DefaultProvider` 配 `TableDeleteProviderAsync` 的 `Delete` 实现——“trying to make this generic over the delete provider is not a recipe for a good time”。`DropDeleted::new(index, false, Range)` 的第二个参数把 `only_orphans` 设成 `false`，意思是摘除所有指向已删邻居的边、不只摘孤立的。benchmark 把 `delete`（就地删）、`drop` 与 `release` 分成三个独立阶段，交由调用方顺序执行：这恰好是两阶段语义在真实调用代码里的样子。

### release 对照：三种实现各自做了什么

`DefaultProvider<U, V, TableDeleteProviderAsync, Ctx>` 的 `release` 调 `self.deleted.undelete(id)`，再 `neighbor_provider.set_neighbors_sync(id, &[])` 并映射错误。特别注意顺序与测试：测试里 `test_data_provider_and_delete_interface` 在 `release` 之前把已经软删的编号的邻接表手工设成非空，然后断言 `release` 之后状态回到 `Valid`——也就是说，对这套实现，`release` 是“身份复位”，不是在测“没有入边”——那由调用方负责。相似地，`BfTreeProvider` 的 `delete` 直接移除变体数据，`release` 是空函数；`diskann-inmem` 的 `Provider::delete` 先做 EBR 的 `retire`，成功后才调 `entry.delete()` 释放外部映射，`release` 空实现。两个空实现的差别在别处：BfTree 的字节已经不可回了，inmem 的向量数据还在，但编号被 `RETIRING` 锁住、要等纪元回收，外部映射也已消失。所以“软删”这个词在 `provider.rs` 文档层面成立，在各个实现上形态各异；引用本 trait 的算法靠 `status_by_internal_id` 与 `get_delete_element` 兜住差别。

<figure class="wiki-viz" data-viz="diskann-f56-refs-timeline" data-kind="timeline-gantt" data-title="从软删到硬删的时间轴：入边没清零、自己表没清空，release 就不会来"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f56-refs-timeline.html" title="从软删到硬删的时间轴：入边没清零、自己表没清空，release 就不会来" loading="lazy" style="width:100%;min-height:600px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

### 先卖一个纠偏见：`release` 不是另一个 `delete(id)`

`release` 的签名输入是 `InternalId` 而不是 `ExternalId`，并且它不以“把点删掉”为目标——相反，在 `TableDeleteProviderAsync` 的实现里它调的是 `undelete`，即把删除位清掉，使该内部编号重新可读，然后等待被复用。换句话说，在软删实现里，`release` 完成后那个编号的 `status` 可能是 `Valid`。这容易让读者误以为“删了又恢复”；实际是编号本身是池中可再分配的槽，释放时把它复原成“就绪可读”。至于数据是否还有意义，取决于下一个 `SetElement` 写入者是何时、写什么——`release` 不提供任何“清空向量内容”的字节操作，它清的是删除位和邻接状态。唯一可以在源码上确认的是：调用方已保证无入边，索引从此刻起不再用旧 accessor 访问它。

## 一次操作里数据怎么变

设图中有编号 `p`（内部 7，外部键 “doc-42”），存活时搜索返回它、三个邻接表里有指向 7 的条目、7 自己的邻接表是 `[2, 5, 9]`。在 `DefaultProvider` 加 `TableDeleteProviderAsync` 的路径上：

- 调 `inplace_delete(strategy, ctx, "doc-42", num_to_replace, VisitedAndTopK{k,l})`。`inplace_delete_inner` 用 `get_delete_element` 拿到该点的元素（visitor 搜索要用它当查询）；然后 `delete(ctx, "doc-42")`：位表 `p % 32` 的位由 0 变 1。此时 `is_deleted(p)` 为真，`status_by_internal_id` 给 `Deleted`；但 7 的向量字节与它的邻接表 `[2,5,9]` 都还在——任何拿着访问器的人仍可按编号读到它。这是软删态。
- 接着 `inplace_delete_inner` 按方法算出 `replace_candidates`、`in_neighbors` 与 `edges_to_add`。外层建 `delete_set={7}`，对每个来源调 `add_edge_and_prune`（带 `to_remove: Some(&delete_set)`）：来源表里的 “7” 被滤掉，补边进入或触发剪枝；若来源表本来就在长度内，`did_remove` 为真让它走 `set_neighbors` 重写。之后 `drop_adj_list` 把 7 的邻接表写成空。函数返回 `Ok`；位表里 7 的那一位仍为 1——`inplace_delete` 没有 `release`。
- 此时若一个搜索从某个“修补没覆盖到”的路径走到 7，`post_process` 的 `deletion_check` 会把它过滤掉，输出里不会出现；但导航过程仍可能把 7 当候选去读取距离，这是允许的软删访问。
- 上层维护阶段（如 benchmark 的 `Release` runner）对 7 调 `release(ctx, 7)`。软删实现把 7 的删除位清 0、把它的邻接表设成 `&[]`（已是空也无妨）；状态变成 `Valid`，但此时没有入边，任何搜索都到不了它。`DefaultProvider` 的 `set_element` 写的只有向量，邻接表由后续插入流程负责——若复用编号，新点从这里开始。
- 若换成 `BfTreeProvider` 或 `diskann-inmem` 的 provider，第二步的 `delete` 就直接移除数据/把槽标成 `RETIRING`，第三步之后的 `release` 是空函数；编号是否复用由底层存储或 EBR 负责。同样的调用序列，在它们身上没有“标位仍在”的中间态。

再看“入边清空”如何被证明。图侧能做的只有局部证据：被删点自己的表被置空，那些被预测到的来源表被过滤掉 7。局部方法不一定覆盖所有入边，所以对某些点，`in_neighbors` 会漏；图上可能仍留着某条指向 7 的边。这也是为什么批量路径把移除放在同一轮的更新里，又为什么 `drop_deleted_neighbors` 要提供 `only_orphans` 这个开关——当它看到某个已删点都还没有被清理掉引用时可以先放宽摘边。维护程序若只凭“状态为 Deleted”就调用 `release`，而没有核对入边是否清零，潜在风险就在这里：一旦编号 7 被重新分配给另一个向量，旧的来源表仍会把它当作原来的邻居，图的语义就被污染了。reuse 与 stale edge 是同一个决策的两个面：准入通过，才能把槽让给新数据。

## 关键取舍

两阶段换来的是“检索不中断”和“局部修补有方向可循”：软删只改一个位，成本很低，且已删除点的邻接表仍可供二阶候选来源（见 f57），修补也能把残留的引用逐步清掉。代价是：删除完成后编号并没有马上回来，在 `TableDeleteProviderAsync` 里它一直保持 `Deleted` 直到某个维护调用 `release`；期间如果不复用，已占用的向量存储与位表空间仍在。另一个代价是调用方要自己保证 `release` 的时机——trait 没法在类型层强制“无入边”，而局部删除近似入边，可能有漏网入边仍指向它；若维护程序根据“状态是 Deleted”就无条件 `release`，一个尚未被清掉的指向旧编号的边就会指向被复用的槽，结果是把别人的数据当邻居来读。安全闸门在于：`release` 前要确认没有任何邻接表还含该编号，而不只是“它已不在搜索结果中”。最后，搜索后处理也会对每个最终候选多做一次删除位检查，这是软删除为保证结果不含已删点所付的小成本。

批删路径另有一个取舍：`multi_inplace_delete` 会在子任务失败时记日志并继续其余修复，而不是回滚整批；要判断是否每个点都修好了，调用方得自己比较图状态或依赖可靠日志。它也不在返回前调用 `release`。也就是说，两阶段不是一次调用自动完成的：第一阶段是“逻辑删除 + 局部修补”，第二阶段“入边清空后放号”需要另一份驱动逻辑，源码只给了 trait 合同和基准里的一个实现样板。

## 边界与常见误解

- **“delete 之后编号可以复用”——错。** 对被文档称为软删的实现而言，`delete` 只让检索不返回它；编号直到 `release` 才按约定可被 `SetElement` 返回。对 `BfTreeProvider` 这类直接移除数据的 provider，同一调用可能更接近硬删除；但能否复用仍看它的实现。没有一个统一的“delete 就是硬删”规则。
- **“release 就是把向量删掉”——错。** 在 `TableDeleteProviderAsync` 对应实现里它做的是清删除位并清空邻接表；它本身不清向量字节。它表达的是“这个内部编号已经没人用，可以复用”，而非“把内容擦掉”。
- **“inplace_delete 返回 Ok，就两阶段都完成了”——错。** 它只走到局部修补完成、清空被删点自己的邻接表；`release` 不在它里面。而且批删子任务失败时会被记录后跳过。
- **“未调用 release 的已删点会立刻消失”——错。** 搜索过滤保证它不作为结果出现，但导航仍可能展开到它；图结构也仍可能保留某些指向它的边。这些是软删除允许的访问，由 `release` 的前置条件来终结。
- **“本地删除（inplace_delete）后删点自己的表可以留着”——** 在源码里它末尾会 `drop_adj_list` 清空该表；但 `consolidate_vector` 完全不改状态，它只重排维护点的邻接表。不要把两种入口的副作用混为一谈。

## 源码落点

`diskann/src/provider.rs` 第 151–190 行的 `Delete` trait 文档是两阶段语义的定义处；`diskann/src/graph/index.rs` 的 `inplace_delete`（第 1524 行）、`inplace_delete_inner`、`multi_inplace_delete`、`add_edge_and_prune`、`drop_adj_list` 与 `robust_prune_list` 是图侧流程；`diskann/src/graph/glue.rs` 的 `InplaceDeleteStrategy`、`get_delete_element`、`DefaultPostProcessor` 负责策略接入与结果过滤。具体实现见 `diskann-providers/src/model/graph/provider/async_/table_delete_provider.rs` 的 `TableDeleteProviderAsync` 与 `diskann-providers/src/model/graph/provider/async_/inmem/provider.rs` 的 `Delete` 实现；`diskann-bftree/src/provider.rs` 与 `diskann-inmem/src/provider/mod.rs` 提供另外两种对照。调用样板的 `Release` 与 `DropDeleted` 在 `diskann-benchmark/src/index/streaming/full_precision.rs`。

## 参考

- [DiskANN 上游仓库](https://github.com/microsoft/DiskANN)：核对 `Delete` trait 文档与各 provider 的实现差异。
- [图索引的就地删除论文](https://arxiv.org/abs/2502.13826)：就地删除与邻接表修复的算法背景。
- [Rust `AtomicU32::fetch_or`](https://doc.rust-lang.org/std/atomic/struct.AtomicU32.html)：位表实现软删位的底层原子语义。

## 与主核 / AI 的关系

主核 `engine/db/` 对删除的建模可以从本页借两条经验：把“查询不再返回”与“存储可以复用”拆成两个时刻，分别定义契约与代价；以及把“何时可以复用”交给一个明确的准入条件（这里是“无入边”），而不是隐式地等同于调用删除。AI 服务的记忆删除常伴随外部引链：一个知识条目消失后，其它条目或索引里可能还留着指向它的引用；软删先让它从回答里退场，再在引用清理之后回收存储，是一条自然的路径。同时要注意本页揭示的现实：这个两阶段在 DiskANN 的源码里主要由 trait 文档与上层维护驱动，不同 provider 的硬/软程度并不一致；若在主核借鉴，建议把“可回收”做成可查询、可拒绝的状态迁移，而不是依赖调用方记住某个次序。运维上应分别监控 `delete` 次数、`release` 次数与复用次数——三者之间的差就是“不可见但仍占着”的数量。
