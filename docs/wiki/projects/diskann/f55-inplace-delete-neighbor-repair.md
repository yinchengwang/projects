---
project: diskann
feature: inplace-delete-neighbor-repair
title: 就地删除与邻居修复：只改局部入边，用近似候选补边，再交由剪枝与整理收尾
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/misc.rs
    symbols: [InplaceDeleteMethod, ConsolidateKind]
  - path: diskann/src/graph/index.rs
    symbols: [inplace_delete, inplace_delete_inner, multi_inplace_delete, InplaceDeleteWorkList, get_candidates_using_visited_and_topk, get_candidates_using_twohop_and_onehop, get_candidates_using_onehop, return_refs_to_deleted_vertex, add_edge_and_prune, drop_adj_list, drop_deleted_neighbors, consolidate_vector]
  - path: diskann/src/graph/glue.rs
    symbols: [InplaceDeleteStrategy, get_delete_element]
  - path: diskann/src/provider.rs
    symbols: [Delete, delete, release]
  - path: diskann-providers/src/model/graph/provider/async_/table_delete_provider.rs
    symbols: [TableDeleteProviderAsync, is_deleted, delete]
  - path: diskann/src/graph/test/cases/consolidate.rs
    symbols: [consolidate_repairs_after_deletion]
---
# 就地删除与邻居修复：只改局部入边，用近似候选补边，再交由剪枝与整理收尾

<figure class="wiki-viz" data-viz="diskann-f55-delete-steps" data-kind="step-machine" data-title="就地删除推进：先标删除并捕获所需数据，再预测入边、补边剪枝、摘除邻接表"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f55-delete-steps.html" title="就地删除推进：先标删除并捕获所需数据，再预测入边、补边剪枝、摘除邻接表" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 先讲个场景

有一张能够持续更新的 Rust 图索引，某篇文章下架后还要继续按向量检索。如果每次删除都全图扫一遍，找出每个指向被删顶点的邻接表，成本会随整图规模增长。`DiskANNIndex::inplace_delete` 走另一条路：先让 provider 把点标为删除，拿局部邻域预测哪些点可能指向它，再计算少量补边，最后更新邻接表。这里的“就地”不是原地改数组内存，而是不必重建整张图。先标删除的影响是让导航绕开已删结果；邻接表失修还要靠补边和后续整理。

这样做把删除拆成有先后的小任务。一个点没被搜索返回，不代表马上可以从图里抹掉其编号；要等到指向它的边被处理干净，才便于按协议释放内部槽位。下面用一张人为编号的小图演示邻接表的去向，再回到源码看真实函数如何处理候选项、写邻接表及应对失败。

本文的主线是一次删除和多源补边：哪些列表改变、哪些只是局部预测。另一个容易漏掉的层次是同一批删除的并行任务，它们会共享一批已删编号以及边更新建议。场景并不假定有集中式锁把全图冻住；编辑的顺序、确认和恢复由调用者结合自身服务边界安排。上述区别决定了下文可以谈“局部结果”，却不能把一次函数成功当成整张图永久无错。

## 一句话职责

`inplace_delete` 以一次近似局部工作集接住删除需求，更新一批邻接表；`inplace_delete_inner` 先形成“替换候选 + 疑似入边点”的清单，外层代码真正改图。`consolidate_vector` 和 `drop_deleted_neighbors` 是独立维护入口，不是每次 `inplace_delete` 返回前自动跑完一整轮全图修复。

## 机制是什么

`InplaceDeleteMethod` 选择怎样近似入边与替换候选：`OneHop`、`TwoHopAndOneHop`，或带 `k_value`、`l_value` 的 `VisitedAndTopK`。前者从被删点邻域做出边邻接表检查；两跳版用一跳点当替换候选，沿它们自己的邻接表扩展两跳集合并检查入边；`VisitedAndTopK` 在删除前取得删除点作为查询，用搜索的访问集合近似入边，再用后处理后的未删邻点作为替换。`inplace_delete_inner` 返回按源点组织的 `edges_to_add` 映射，并保留两个列表组成的 `InplaceDeleteWorkList` 当中间记录。外层通过 `add_edge_and_prune` 把它们写入，最后 `drop_adj_list` 把被删顶点的邻接表置空。

<figure class="wiki-viz" data-viz="diskann-f55-inout-graph" data-kind="graph-relate" data-title="示例邻接表：多条边指向 P，但删除时主要为旧一跳点找接替边"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f55-inout-graph.html" title="示例邻接表：多条边指向 P，但删除时主要为旧一跳点找接替边" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

顶点记录的是有向邻接表，`return_refs_to_deleted_vertex` 会查看一批候选各自的表，哪个包含被删内部编号就把它记入 `in_neighbors`。所以操作需要从删除点向外能走到可能的入边来源；它不是在查一张预先维护的全局入边索引。`replace_candidates` 是用于计算的候选编号序列，`in_neighbors` 是需要修补的来源序列。后半段生成 `HashMap<InternalId, Vec<InternalId>>`，键是收到新边的那条来源，值是可能的替换目标。外部请求里的 `num_to_replace` 限制每个来源保留多少条候选，不表示全局只新增这么多条边。

标记删除的 `TableDeleteProviderAsync` 是另一份结构：一排 `AtomicU32` 把三十二个内部编号的状态压在一个字里，按编号的商选字、余数选位。读取时屏蔽其他位判断，删除以原子或运算置位；编号把该字划分成独立标记，而不是把全部状态写入一个共享整数。该实现用自己的原子表支持状态查询和后处理删项，不直接把向量或邻接表一并删掉。此结构也不保证计数等摘要的线性化；不要将这些原子标志当成支持事务的全图删除承诺。它是通用语义的一个例子，`Delete` trait 不禁止其他 provider 有硬删除；`InplaceDeleteMethod::VisitedAndTopK` 特意先捕获删除向量，就是为了适应删除导致向量不可读的实现。

`add_edge_and_prune` 的 `to_remove` 参数按包含关系过滤现行邻接条目，是参考编号集合，与编码、计数器不同；`num_to_replace` 是每个来源在计算时最多保留多少条候选的独立参数，和 `k_value`、`l_value` 分别作用在不同方法中。图形上的入边与出边按箭头方向区分，代码中的预览入边从未包含所有编造的可能来源，一直是局部近似。剖析删除时须区分待删节点的编号与持有指向它的边的源节点编号。

策略由 `InplaceDeleteStrategy` 的关联类型接入：调用者给的搜索策略必须与待删元素类型匹配，并声明 `DeleteSearchAccessor` 以便泛型包装时能投影持久访问器类型，另给出 `SearchPostProcessor` 与 `PruneStrategy`。它们指向前端实际选中的处理链，不是 `inplace_delete_inner` 在函数内部临时构造的候选缓存。源码注释说明访问器在 trait 层显式暴露是为包装器服务的；读者不应把它误读为额外复制了一条脱离原搜索策略的读取路径。

## 怎么实现的

### 在动图之前先取向量，转换编号也要赶在前面

`inplace_delete` 先把外部编号转换成内部编号，再把工作交给 `inplace_delete_inner`。这一顺序在批量入口同样存在：每个分块先缓存要删的内部 `HashSet`，因为内部处理会调用 provider 的删除，删除映射或槽的数据后不一定还能重新转换同一个外部编号。`VisitedAndTopK` 还需通过 `get_delete_element` 获得可借用的元素守卫。它在 `data_provider.delete` 之前取值，之后将其重复借用给删除查询，因此即便是硬删除的提供器，也能用被删点的原向量做一次搜索。

### 把候选分成两份清单，而不是拿删除点替换自己

两份清单里，`replace_candidates` 提供替换选项，`in_neighbors` 指出预测的旧来源。这样的删除点编号集合用于滤掉指向失效节点的入边，不应拿预测来源列表去替代。比如 W 是预测入边点、Z 是候选，不能把 W 当候选自连；后续两层循环都明确跳过自己。序列的重复由实现处理，`fill` 在这里以一批候选准备向量和算分接口。工作列表是私有中间类型，并非保存周期内全局索引的永久反向映射。理解这份两列表结构，就能解释为什么补边不单是复制原入边，还涉及另一个候选列表与现存的出边。

### 先标删除，再做入边近似

内层写完删除标记后，才调用对应 `get_candidates_using_*` 函数；实际数据层是有序的动作。硬删除 provider 可能使某些后续属性不可访问，因此策略必须按它支持的删除语义提供搜索和剪枝接口。`OneHop` 先枚举被删点仍可读的一跳出边中 `on_present` 的项作替换，再检查这些点是否包含被删编号。`TwoHopAndOneHop` 把一跳点放入集合，再读它们的邻接表填两跳点，通过 `status_by_internal_id` 检查存活后只从存活集合找入边；这些状态的瞬时错误在这处以已删除保守处理。替换候选不走两跳列表，仍是原先的一跳未删项。

### 三种近似分别用哪些列表

`VisitedAndTopK` 搜索时，`search_internal` 的关键产物是 `scratch.visited`，而不仅是最后几个最近邻居。它把访问集合改为向量，让 `return_refs_to_deleted_vertex` 查表确认谁真的保持指向被删点的边。后处理得到的 `output` 先继续用它找出潜在入边，之后再截断到 `k_value` 作为替换候选；截断前检查在后处理之后，因此候选的准入策略会影响这两串集合。两跳版不依赖查询画访问集合，而是依赖两跳局部邻接表，适合复用已有邻点的情形；一跳版更紧凑，但视野更小。源码把两跳版与一跳版称实验备选，不能在所有图上推导出精确入边覆盖。

此处的后处理不是更改图中的得分或复制数据，而是定义哪些邻点可以成为下一步的候选。若删除查询的访问集合已包含不少潜在入边，该策略可能得到比固定跳数更广的来源；反过来，搜索预算耗尽时不可能把没访问到的点放进访问名单。运行 `get_candidates_using_visited_and_topk` 调用 `search_internal`，可见它也是有前沿和展开预算的一轮搜索，不是遍历整个反向边列表。

### 补边是两向考虑，不是只给旧邻居换一条边

代码先 `fill` 替候选、预测入边以及 `get_undeleted_neighbors` 返回的被删点未删出边，把向量放进一个局部视图。第一段循环遍历疑似入边点，为各自与每个替换候选算向量和，排序后按 `num_to_replace` 选最近的非自己候选，写入 `edges_to_add[该来源]`。这是替旧来源补线。第二段循环不用同样的键落法：给定被删点旧一跳点，它为每个可能补过来的替换候选算与该旧点的距离，再排在这组候选中取最近几条；边从替换候选汇总进 `edges_to_add`，目标旧点被记作其邻接表的一条新指向。代码实际汇总合进同一个以源头为键的映射，之后不是只改旧一行。

### 补边先写成建议，写表才做容量与遮挡处理

内层 `edges_to_add` 只表示建议，不立即推入各邻接表。外层先建只含被删点内部编号的 `delete_set`，对映射里每个源运行 `add_edge_and_prune`。它读取现行邻接表，先将 `delete_set` 里的已删边滤掉，再将建议边用 `extend_from_slice` 扩展，这个函数会避免重复追加已有边。若没有真正的新边和删除发生，就跳过写入。在容量放得下时，只需把新边 `append_vector` 或重写被精简后的列表；当已有表过长，再走 `robust_prune_list` 裁剪，并不是所有被删行的目标数都直接取 `num_to_replace`。因为被删邻接表可能仍留着旧出边，内层读的是其过滤副本，外层随后才把被删点的邻接表清空。

容量超过 `max_degree_with_slack()` 时才调用 `robust_prune_list`，配合 `prune::Options` 关闭 `force_saturate`；这不等同于普通插入时允许启用饱和回填的所有路径。写表端能把已有边和合法建议放下的情形，按源码分支新增或完整重写列表。清空对象自身的表由 `drop_adj_list` 专责，它把空切片交给邻居访问器，与剪枝过程不是同一个操作。

### 写表前要读现行邻接表，但不授权额外替换

这层没有在公开入口展示整次删除的统一全局保存点，不能把剪枝有一次失败粗略解释成“图仍等于删除前”或“只剩被删节点”。适合的服务设计是记录进行中的更改并重试局部维护，或者延迟对外发布这项删除，直到业务要求的状态已得到确认。才能判定状态的是每次读取实际返回的表、元素状态及已成功完成的操作。

三种近似都需要一个初始候选来源。若删除点没有任何可用的存活邻居，清单可以是空，不会凭空创建新顶点；若删除点是某个连通块通往其余图的唯一一扇门，补原邻域内的链接也可能不跨门。保留这个负边界，就不会用“删完仍必然连通”来概括函数。更稳妥的做法是同时检查返回状态、目标图查询效果，并在确有孤立节点或边仍被引用时再走专门维护流程。

### 批删有交错，不能用单删三步推测原子性

`multi_inplace_delete` 先按异步任务并行计算若干被删点的候选、入边及边更新建议，收集成功的映射与可能受影响的源集合，再把这些源去重，用一组共享工作队列并行处理补边和剪枝。传入 `add_edge_and_prune` 的是同时包含本批所有已删点的集合，因此较早一个删除留下的边可能被后续编辑一并剔掉。该分块补边结束后才顺序 `drop_adj_list` 清空本批被删顶点的表。源码对任务错误和接出错误会记录日志；不要仅凭返回一个 `Ok` 就认为每一份并行任务都成功。所需故障域和重试由上层安排。

### 搜索入口不自动替你执行全图整理

`drop_deleted_neighbors` 处理一个存活点的邻接表：把已删邻居与未删邻居分开，`only_orphans` 为真时只把仍有邻接表的已删邻居留在移除名单，避免删除正在等待处理的边。若没有已删邻居且未删表长度没超度上限，就直接返回。其余情况把保留下来的表 `set_neighbors`；这里不是给每个已删邻居造一条替换边。`consolidate_vector` 则用策略读取邻点，按存活与否分开，把已删邻居的邻点并入候选池，去掉自环和重复，再按阈值决定是否走 `robust_prune_list` 后写回。它能借助图中别处的候选重新修复，但它是单点的整理工作，不会在单次 `inplace_delete` 返回时全图遍历。

<figure class="wiki-viz" data-viz="diskann-f55-method-flow" data-kind="flow-chart" data-title="选择就地删除方法：入边怎样近似，候选取自哪里"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f55-method-flow.html" title="选择就地删除方法：入边怎样近似，候选取自哪里" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

### 删除结束不等于内部槽位已经释放

`Delete` 接口区分 marker 删除和 `release`。释放协议要求调用方不再有入边，且索引承诺从 release 起不会用先前拿到的 accessor 访问该槽；等到 `SetElement` 给内部编号也会遵守不相交的返用。表实现中 `undelete` 和清空邻接表的代码位于 `release` 路径，不是普通 table `delete` 的标志位重置。这样做能把搜索结果里的编号、可选图的入边和可复用内存分阶段处理，避免标识已删却还有邻边指回来时被误当成普通数据来读。上层遍历释放候选、何时允许复用，属于该协议的调用义务。

## 一次操作里数据怎么变

这里的数字主要用于对齐动作，不是量表。邻接表初始是图状态，删除标位是供给器状态，`edges_to_add` 是尚未提交给各表的建议，这三份记录可以不同；把它们混成一个布尔删除状态，就分不清是查询看到删项，还是图中仍留着引用。

设一张很小的有向图有 P、X、Y、Z、W。P 的表是 `[W, Z]`，X、Y 的表都含 P，并还有另一个存活点 C；W 也指向 P，而 Z 存活且不指回 P。用一跳方法时，过滤后的 `[W, Z]` 是替换候选与待留存的出边。`return_refs_to_deleted_vertex` 只查 `[W, Z]`，伪造的 `[X, Y]` 即使确实指向 P，也不因此出现在预测入边中。这不是代码漏检，而是这个局部方法的取舍。两跳会尝试途经一跳点找到更多来源；查询式方法则用访问记录近似来源，还需实际检查边才有资格补。

先说明：下面的连边是供人追踪的教学例，不是默认的 RobustPrune 输出。假设按示例距离把 W 的补边排为 Z、C，则 W 的旧 `P` 可换成 Z 和 C；同理由两向补边设想给 X、Y 各补自己较合适的一条。真实代码会汇总多源的建议，结合各源原有其余邻边，在 `add_edge_and_prune` 检查容量或剪枝；候选达不到、不合适或超过数量时完全可能少增或没有替换。不要直接把任意旧一跳点都当成每个来源的必然新邻居。

最后 `drop_adj_list` 把 P 的表改为 `[]`，原邻接表字节不应当再作为正常导航入口；表中 W、X、Y 不应继续保留指向 P 那条边，因为本次补边带上了 `delete_set`。旧一跳发现不到的入边也可能尚有残留；它们可以依赖硬删除或搜索的后处理避开已删结果，再由图维护路径逐步清理。清空 P 自己的表，既不等同于证明其余每张表均正确，也不是全图重新验证最短路的证明。

从“表”这个视图出发，最先变的是供给器对编号的状态；X、Y 的邻接表要等写入端真正处理到相应源才可能增项。W 若已有一张含有被删边的完整表，会成为滤边和合入建议的候选；如果没有合法候选且容量本来没有超限，去边后可能只更新那次移除。P 的清除排在建议更新后面，是源码的实现次序，并非声称搜索读取旧边前就让它成为空表。函数返回不需要等每个可能受影响的邻接表都被全量整理，这是局部方案和全图重扫的差别。

## 关键取舍

局部近似会给多数正常邻边一个接替机会，但计算建议时跳过自己、已有边的去重和最后的剪枝，都可能改变最终邻接表。清空自己只保证被删点不再被当作可展开的节点，不保证缺失的入边已经找到。若删除点本来有被多个来源引用，这些来源中没进入候选视野的部分在本页不能用本次写表结果作保证。

局部入边近似减少了搜索全图找边的成本，但引入“可能遗漏来源”的可能性，漏了的边是后续治理问题，不应当用清空被删点自身邻接表来掩盖。`VisitedAndTopK` 给了策略控制入边视野与替换集大小的机会，需要读被删向量与搜索，也可能有硬删除 provider 的前置保护；源码在删前捕获的需求就是代价之一。两跳与一跳变体利用现成邻接表，读取与局部图结构直接相关；不在所有数据分布上保证更低开销或更佳连通度。这些名称定义的是候选近似方式，不表示选择越复杂就适合任意规模。

连通性也不可通过补几条边来保证。删掉某个割点可能使另一侧失去所有从起点可达的路径，局部候选未必跨过这个隔离；若被删点本来就是孤点，没有入边没有回填对象也就没有可修链接。实际需求若是保住图的查询质量或连通性，应在真实图上观察被漏掉的边、导航召回和修复后长度，而不能从指针修改的局部成功推导全局保证。清理工具也需要维护窗口和重试策略，因为失败任务、迟到的后台整理与未退出的边访问会发生交错。

## 边界与常见误解

- **分得很清：标删、改边、释放不是同一个调用。** `inplace_delete` 会标删、计算并用 `add_edge_and_prune` 更新局部表，末尾清空被删邻接表；它并不顺带遍历全部存活点完成 consolidate。`Delete::release` 是另一个契约，在无入边并满足承诺时才释放内部编号。
- **只影响少量边，并非所有都保证被找到。** 三种方法各有局部近似视野；源码所称的 in-neighbors 是预测清单，`return_refs_to_deleted_vertex` 只是核验这些候选是否确实指过来，并非全局反向索引。`num_to_replace` 是单个来源的候选限数，最终还经过去重、补边及容量剪枝。
- **顺序在源码里，不能把释放当成已删除查询结果。** `VisitedAndTopK` 先取 `get_delete_element` 再删，可能有查询起点还在其队列里，因此后处理过滤应负责清理输出。不要省略该前置捕获，也不要指望 `TableDeleteProviderAsync` 清掉各类邻接状态。
- **批删不保证每任务无错。** `multi_inplace_delete` 打印并行失败但收集可继续的映射，最后按收集结果写回。上层的确认与重试应查看日志或自己的更高一层策略，不应把外层返回成功等同每个点的修改全部有效。

## 源码落点

`diskann/src/graph/misc.rs` 枚举策略与 `ConsolidateKind`；`diskann/src/graph/index.rs` 包含候选查找、补边映射、批量入口、局部整理以及最终剪枝 invocation；`diskann/src/graph/glue.rs` 把删除元素、搜索、后处理、剪枝接成 `InplaceDeleteStrategy`；`diskann/src/provider.rs` 的 `Delete` 定义供应器边界。`diskann/src/graph/test/cases/consolidate.rs` 的 `consolidate_repairs_after_deletion` 以明文邻接表验证删后整理，可对照“边被移走或补回”的局部结果。

## 参考

- [DiskANN 上游仓库](https://github.com/microsoft/DiskANN)：核对当前 Rust 代码和位图删除标记。
- [图索引的就地删除论文](https://arxiv.org/abs/2502.13826)：`inplace_delete` 注释给出的背景链接；算法效果不等同于本页教学连边。
- [Rust `Future`](https://doc.rust-lang.org/std/future/trait.Future.html)：理解代理任务与重新借用的需求。

## 与主核 / AI 的关系

主核 `engine/db/` 若能对知识库条目失效，最直接借鉴的是“搜索结果退场”与“物理回收”分开考虑，不能因为一次删词条导致全库卡住。AI 服务的记忆写回会频繁删除旧版本，本页这种局部删除对恢复读取性能有帮助，但回收和一致性仍需接入事务、锁或缓存版本。运维应按点记录找到的入边、补边及剪枝前长度，分别报告动作成功、候选齐全与全局命中下降；使用上一次或下一次检索的召回都只能定量，不代替对图本身完整的检查。
