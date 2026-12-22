---
project: diskann
feature: paged-search-resume
title: 分页搜索断点续搜：可增长队列、页缓冲与优先队列淘汰
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/search/paged.rs
    symbols: [PagedSearch, next_page, filter_search_candidates, computed_result, next_result_index, search_param_l, accessor]
  - path: diskann/src/graph/index.rs
    symbols: [paged_search, paged_search_with_init_ids, search_internal, search, SearchStats]
  - path: diskann/src/graph/search/scratch.rs
    symbols: [SearchScratch, PriorityQueueConfiguration, Resizable, Fixed, best, visited, resize]
  - path: diskann/src/neighbor/queue.rs
    symbols: [NeighborPriorityQueue, insert, drain_best, auto_resizable_with_search_param_l, has_notvisited_node, closest_notvisited]
  - path: diskann/src/graph/glue.rs
    symbols: [SearchAccessor, expand_beam, starting_points, NotInMut]
  - path: diskann/src/graph/search/record.rs
    symbols: [NoopSearchRecord]
---

# 分页搜索断点续搜：可增长队列、页缓冲与优先队列淘汰

## 先讲个场景

调用方希望在同一个查询下先拿几条结果，展示给用户；用户滑到底或确认需要更多，再拿下一段。如果每次调用都从根节点重做一轮固定窗口的最近邻搜索，在图上继续多看几条就得重新计费、重新选择分支，还得做额外的两张结果相减。这里的 `PagedSearch` 让多次调用一起持有图搜索暂存区、页槽和读游标，每次把请求的连续一段交给调用方。结果是继续把未消耗的候选取出，耗尽时推进图搜索，而非每次发动一个新的起始查询。

不过“下一页”并不保证它在全图其他尚未看到的点之前。在本次已经生成的某页中距离按非递减排列，跨页却不保证同样的顺序；有些近邻可能等到后续再发现。同一句柄上的重复点也须结合题目与实际路径区分，见下文。页面里的 A、B、C 和数字只作教学演示，实际 ID 类型取决于 provider 的内部编号类型。

<figure class="wiki-viz" data-viz="diskann-paged-handoff" data-kind="step-machine" data-title="一个句柄、一次页推进：先补旧缓冲，经可增长队列生成一段，再由输出游标扣掉返回数"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-paged-handoff.html" title="一个句柄、一次页推进：先补旧缓冲，经可增长队列生成一段，再由输出游标扣掉返回数" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`DiskANNIndex::paged_search` 或 `paged_search_with_init_ids` 创建返回 `PagedSearch` 的句柄；`PagedSearch::next_page(k)` 以同一个暂存区执行或补足图中的未展开工作，产生并保留一段 `computed_result`，随后推进 `next_result_index` 交付。达到图的未展开候选尽头且已消耗的输出也不能补满时，返回空向量。空页是当前句柄耗尽信号，不是数据库全局空集的承诺。

## 机制是什么

普通 `NeighborPriorityQueue` 的定量窗口适合给出有限 Top-K；持续的翻页则需要可补位的候选。构造的暂存区将可扩容的 `best` 和这一句柄绑在一起，访问集合也保留下来。`next_page` 有两条路线：输出缓冲里还有旧项，就先拿；还不够，就在当前状态上继续图搜索，而不是重设候选和访问集。它最后把优先队列的前段滤除起始点后搬进页缓冲并消耗这些队列项。这里的“继续”有两层：生成尚未看过的候选，以及逐项读出已经生成的页段；直接取旧页时不产生新候选。

句柄和普通 `Knn` 的搜索不是一次调用的两种拼写。普通路径先用搜索窗口取候选、后处理写输出，然后离开；句柄则把页的待交付项和图的继续遍历分成两次交付。它不会在普通调用结束后继续给剩余候选另开一页；跨页支持来自对象中保留的现场，而不是重复单次 K 搜索的返回值。

源码中的 `beam_width` 影响广度、`k` 是本次交付上限，两者与可继续搜索的队列容量不是同一个变量。每条可见页遵循源注释的页内距离约定，但没有对跨页全局排序的接口保证。可确认的是正常逐页消费的规约：图仍保留未消耗前沿和已记录访问的状态，继而生成或交付新的页。若用户重新调用 `paged_search`，得到的是新句柄，不能承诺它与另一个已取几页的会话保持相同状态。

## 数据结构长什么样

`PagedSearch<'a, DP, A>` 的字段共同构成一个中断后的现场。`index` 指向索引，`accessor` 是绑定查询的图访问器，这样续搜无需再次接收查询或替换当前上下文；`scratch` 在多次调用间复用，里面的 `best` 是有序可增长队列，`visited` 记录已经处理过的遍历位置。`index`、`scratch` 和访问器都是有借用寿命的字段，它们依赖索引和策略仍在，并不把一次运行做成全局可序列化的游标。

| 字段或配置 | 实例/每次调用的含义 | 不能用来确认什么 |
|---|---|---|
| `scratch.best` | 可增长的前沿优先队列；调用后保留未消耗部分 | 当前页固定只能容纳 `l_value` 条 |
| `computed_result`、`next_result_index` | 已算好的页段、尚未交付前缀终点 | 绝对页码，或已消费全部图状态 |
| `search_param_l`、每次 `k` | 创建句柄时的 `l_value`、单次请求的页大小 | 整个索引只找 `l_value` 个近邻的硬上限 |
| `PriorityQueueConfiguration::Resizable` | 让 `best` 满时扩展而非直接淘汰最远候选 | 无限图、无限内存或不会出现中途失败 |
| `scratch.visited`、`id_scratch` | 记录访问过的 ID、提供邻接表复制的临时用途 | 已经向调用方交付的记录列表 |

### 句柄生命周期不等于索引生命周期

### 从可变向量到可复用的候选窗口

`SearchScratch<I, Q = NeighborPriorityQueue<I>>` 的 `I` 是 ID 类型，`Q` 是优先队列实现。`PriorityQueueConfiguration::Fixed` 用于普通有界窗口，`Resizable` 供分页句柄尝试补位；二者虽然携带同样名为容量的初始数，插入满后的政策却不同。`SearchScratch::new` 将 `Resizable(nbest)` 转换成 `NeighborPriorityQueue::auto_resizable_with_search_param_l(nbest)`，并给出 `visited` 与 `beam_nodes`。这两个集合中的项不自动成为输出，它们只供图访问和本批次束控制使用。

`SearchScratch` 中的 `best`、`visited`、`beam_nodes`、`hops`、`cmps` 属于可在一次操作内变化的记录。它们不是 `PagedSearch` 的六个直接字段：`best`、`visited` 等通过持有的 `scratch` 间接访问；`computed_result` 与 `next_result_index` 则独立追踪页的生成和读取。`id_scratch` 是邻接表复制暂存，虽作为字段存在，却不是持久页存储；有两轮状态时也不能用其空置判定所有游标都已前进。

句柄创建时设 `computed_result: vec![Neighbor::default(); l_value]`，且 `next_result_index` 初值也是 `l_value`。因此刚打开的首个 `next_page` 读不到任何旧结果，旧页长度与游标相等，求可用量会落到零。随后首次补页时，代码对 `computed_result` 执行 `clear()` 并将新候选 `append` 进去，游标归零。这两个动作是首发页从空有效前缀开始的根据；预填数组长度不能当作默认的真实邻居。这里所谓“旧”只是下一次调用看到的上轮结果，不是可以直接缓存到磁盘的事务状态；句柄借用的索引和访问器不随对象销毁而转移所有权。页缓冲的替换与队列元素的删除是两类显式动作，适用条件见后文。

<figure class="wiki-viz" data-viz="diskann-paged-slots" data-kind="collection-state" data-title="页缓冲、游标与优先队列的不同消耗：页里有返回前缀和未交付后备，队内起始点已消耗"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-paged-slots.html" title="页缓冲、游标与优先队列的不同消耗：页里有返回前缀和未交付后备，队内起始点已消耗" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 一、先租下可增长候选，再提前算出初始前沿

`paged_search` 转调 `paged_search_with_init_ids`，后者创建 `strategy.search_accessor` 后通过 `accessor.starting_points()` 取得默认起始 ID；若传入自定义 `init_ids`，就用它取代默认数组。源码用 `init_ids: Option<&'a [DP::InternalId]>` 表达替换关系，而不是把自定义 ID 追加在自动起点后面。

`num_start_points` 来自默认起点的数量，而 `l_value` 来自调用参数。初始化 `SearchScratch::new(PriorityQueueConfiguration::Resizable(l_value + num_start_points), None)`。配置的初始容量包含准备先被消耗的默认起点，起点是否被替换并不改变这个数值；这使补齐窗口后仍能保留可用于分页的余量。此时 `visited.extend(init_ids.iter().copied())`，立即用 `init_ids` 调用 `expand_beam`，并传入 `NotInMut::new(&mut scratch.visited)`，将这些起点的邻域先算出来放入 `best`。这一步尚未向调用方返回搜索结果；它在句柄创建期间就支付了首批探索。即使没有调用 `next_page`，也可能已经有访问和求距工作。

`expand_beam` 的接口约定是：对 `ids` 的邻接项，先经过传入谓词（这里是过滤已遍历访问 ID 的 `NotInMut`），再算距离并送入本地邻域数组，然后写进 `scratch.best`。初始化没有手工把起始 ID 的距离塞进优先队列。自定义起始点自己的 ID 在访问集里，但能否通过其他点邻接来到这个 ID 取决于邻域输出；匹配和重复由访问器及其谓词而非由变量名推测。初始化数组用 `max_degree_with_slack()` 作为容量提示。最后构造句柄，页槽为默认值，读游标置到槽尾。

### 二、句柄不只持有队列，而是持久化的图检索上下文

`A` 满足 `SearchAccessor<Id = DP::InternalId>`，所以 `scratch.best` 存的是图内部 ID。查询固定在与后端相关、由 strategy 生成的访问器里，图邻接和距离逻辑不必每页重建。续搜时复用同一个队列与 `visited` 集合，已经算过的分支不会因为再次调用就把访问历史全部清掉。对外返回的 `Vec<Neighbor<DP::InternalId>>` 也是内部 ID，没有 Wrap 成外部数据库 ID 的约定；用户要收业务 ID，应在取得分页后按后端或上层约定转换。

`PagedSearch` 也提供 `accessor(&mut self) -> &mut A`，注释明确用意是让每页能进行指标观测；它返回当前访问器的可变借用，不是新建一个查询。每次 `next_page` 内部新建的 `NoopSearchRecord` 不做逐跳记录，命中查询可以读取返回的 `Neighbor` 和统计。若持句柄跨 Io 等待，所有相关借用保持有效；若索引或底层数据并发变化，分页只是一份运行时的观察过程，不提供隔离事务或全局排序快照，不能把它当成离线结果的持久化代理。

### 三、`k` 决定输出单位，`l_value` 决定句柄的入口刻度

`next_page(k)` 先用运行时检查要求 `k` 大于零，且 `k <= self.search_param_l`，否则返回错误。`search_param_l` 是创建时的 `l_value`，不是每页上一次请求的 `k`，也不是当前窗口增长后的容量。代码没有在 `next_page` 内改写它。当 `k` 超过它时是错误而非在底层悄悄截到 `l_value`；若上一次传 `k=2`、下一次传 `k=5`，在同一个 `l_value=5` 的句柄中不因上次页小而被拒绝。`k` 和 `l_value` 都为零的构造或用零 `l_value` 创建队列会进入对应类型及队列的边界；不应把命名的请求限制当作句柄处处会替你校验非法配置。

`result` 用 `Vec::with_capacity(k)` 预留，因此输出长度可以随请求或补位情况变少。初始化队列时加了起点数；`search_l` 给优先队列提供的内部窗口可能大于 `l_value`，`next_page` 不应硬拿 `best.size() == search_param_l` 来检查是否没东西可取。队列的 `iter()` 更重要的限制在于结果上限读取的是 `search_param_l`，实际迭代长度截到配置与该值中的较小量；不要把初始化损耗算错为会多送用户几条结果。

### 四、第一段从已计算的页缓冲取，网络返回和生成分离

每次计算 `available = computed_result.len().saturating_sub(next_result_index)`，取 `min(k, available)` 作为 `from_cache`。这一可用值只指页缓冲中在当前游标之后的项，绝不是浏览器、数据库缓存或磁盘扇区缓存的命中数。若 `from_cache > 0`，将 `computed_result[old_cursor..old_cursor+from_cache]` 拷给新向量并推进游标；已经足够 `k` 条时直接返回，不推进图。`saturating_sub` 防止两个数的关系偶然不成立时下溢，不以负的片段范围索引数组。

若旧缓冲仍不足，先用上面的短页填 `result`。还没凑到的量是 `remaining_need = k - result.len()`；随后才调用内部图搜索。这就是长页可以接着上一次 `k=2` 的剩余候选直接拼上，而不会丢弃已经合法选出的旧项。读取和确切写回由两个局部变量完成，中间不会在页缓冲卖出旧候选后擅自回滚游标。

### 五、队列不够了只生成一拨，不会自动给一页做无限循环

`next_page` 调用 `self.index.search_internal(None, &mut self.accessor, &mut self.scratch, &mut NoopSearchRecord::new())`。`None` 在本处让 `search_internal` 以束宽一使用。如果 `scratch.visited` 非空，内部搜索不再做返回方法式的起点初始化，而是沿用已记载的访问历史从 `best` 的未访问候选推进。正常句柄创建即使 `init_ids` 为空，已有空 `visited`，内部会走一次起点的常规处理；初始化已执行过 `expand_beam` 的路径，不再重复装起点。续搜的推进只接着已有分支，未访问状态与保留候选一起形成断点。

图内核循环以 `scratch.best.has_notvisited_node()` 为主条件，取 `beam_width` 个最近的未访问节点，让访问器扩展、将新邻居插入队列，最后返回累计比较数和跳数。`NeighborPriorityQueue` 的 `insert` 在可增长模式会先 `reserve`，容量增加约一半，再按距离的插入位置把候选放进有序槽。这里不执行固定队列那种满后把最远项逐出而保持容量恒定的策略。每个可增长单位仍消耗内存；图存在许多可发现的候选时，栈外层或者调用方单独施加的容量、时间与内存预算才有界，库不自然在某个 `k` 到达时冻结整个遍历。

### 六、`drain_best` 把页缓冲和前沿的账分别记清

内部搜索返回后，代码调用 `accessor.starting_points()`，随后 `filter_search_candidates(&start_points, k, &mut scratch.best)`。它遍历 `best.iter()`，对每个候选把变量 `total` 加一；如果 `!start_points.contains(n.id())` 才收入本地 `candidates`，到 `candidates.len() >= k` 就停。返回的 `total_considered` 是这一前缀里看过的项数，包含被过滤的起点。其内部起点来自默认集合；当使用自定义 `init_ids` 时，排除集合仍是这里返回的默认起点，不能把函数名中的“起点”理解成自动包含了先前自行指定的每个初始化 ID。

随后调用 `self.scratch.best.drain_best(total_considered)`。队列中的 `id_visiteds` 与 `distances` 删除前 `0..total_considered`、减掉对应总量并重置 `cursor=0`，剩余的未考虑候选继续留在队列。这一处按“考虑过的前缀”消耗，不是整个 `best.clear()`；否则页缓冲里未交付的后备可能被丢弃。普通近邻搜索可继续从队列取未访问项，所以页搜索用这个删除前缀来避免下一次又把已算好的同一批当成新的输出。采集前设的停止条件对应页大小，返回前缀可能刚好填满 `computed_result`、游标位于页尾，下一次调用因此可以优惠地直接取旧结果。

### 七、出队是计数缩前缀，出页是另一个游标

`drain_best` 的实现可以理解为从有序队列前端扣负，而非从调用端收集页面。它是 `NeighborPriorityQueue` 必须满足的操作，不意味着每个底层 `Vec` 删除某段的代价都相同；应先看该优先队列约定再讨论复杂度。每页的 `computed_result` 通过 `clear()` 清零后，再把本地 `candidates` 通过 `append` 搬进来。移动后本地 `Vec` 通常已经为空。

源码读取可用项时用 `computed_result.len()`，而不是分配容量；已保留存储和当前有效前缀是不同变量。如果交付时发现旧页剩余项不足 `k`，这个调用不保证凑满设定数，而是把实际剩余的需要量（`leftover=min(remaining_need, computed_result_count)`）拷贝并推进游标以后正常返回。该调用已发动一次 `search_internal`，返回较短页会反映当前队列前缀的可用量，输出仍然为空，但并不保证下一次不需要再搜。`result` 的长度有两种合法来源：旧页段，或少于 `k` 的剩余页段；不能从页短反推出句柄终止。不能从检索图内某条边不存在或一次返回较少，就断言语义上该点不再可能存在。

### 八、从正常过期分支推出空页的语义

若一个调用需要补足页，而 `search_internal` 发现 `best` 没有可继续展开的未访问候选，则它返回而不新增；刚换进来的本地 `candidates` 可能为空，或者 `leftover` 为零，那么结果向量没有可追加长度。下一次调用也不能从已经归零的图队列里拿到更多，仍只走无足量结果的路径。测试明确要求第二次、第三次取空后仍然得到空向量且不恐慌，实际调用方可直接以 `vec.is_empty()` 为本次句柄的停止依据，不应拿普通 `SearchStats::result_count` 或“是否恰有 `k` 条”代替。搜索图内的暂时空页与一次非法输入错误要区分：`k` 为零、超过 `search_param_l`，或读取/求距失败都会先给 `Err`，它们不是“已查完”。

### 九、页内排序、跨页顺序与去重边界

`filter_search_candidates` 的扫描并未重新按距离选出一段，它沿用 `best.iter()` 的前缀顺序；之后才在这个前缀里剔除默认起点。`NeighborPriorityQueue::insert` 让队列按距离有序，新候选在后续续搜可插到现有位置；`drain_best` 会重置访问游标，但只移除已经交给页逻辑的前缀。由此页缓冲自身并不自动给每个写入邻居另行排序，普通的图路径还依赖访问器回调顺序的约定。包内测试用合成网格检查页内距离非递减，不能把测试中特定路径的保证扩为任意访问器或并发索引改写下的全局顺序。

`next_page` 一侧的候选导出只检查一个固定的默认起点集合，而不是历史已交付集。正常的 `visited` 和 `NotInMut` 保护会排除已经访问过的候选，使输出有机会不再重复；记录的是遍历范围，不只是上次返回列表。因此仅仅对前几页做去重、却把访问状态和队列都丢掉，不等于保留了这套语义。产品仍可在上面再加一层去重，代价是额外常驻返回过的业务 ID；它与库内访问集的作用及所有权不同。

### 十、如何从源码确认一次续搜

可以从最容易误读的三处入手。第一，`search_internal` 开头与 `search_scratch` 的分配不是同一路径：前者看到非空 `visited` 就不装一遍默认起点，后者返回的暂存区通常从空访问集建立。这解释为什么 `paged_search_with_init_ids` 可以提前调用 `expand_beam`，而后续页又不必每次都重取起点。第二，`next_page` 的缓存判断在内部图搜索调用之前；因此页内尚够本次发送量时，不推进图也可以合法返回。第三，补页时先把旧待送出项放进局部 `result`，图内核返回后才替换页缓冲；即使本轮续搜得到空页，已拿出的旧项也不会自动返还。目标新开句柄会使用新的默认入口或另行指定的初值，不承诺接续上一句柄的内部 ID 前缀。；不要向旧句柄追加另一个查询的候选。

`PagedSearch::accessor` 可以让应用读额外后端指标，但这不额外生成游标版本。搜索器的 `SearchStats` 通常由 `DiskANNIndex::search` 这类接口产生；`search_internal` 返回值与 `next_page` 的返回类型不同，前者包含那份统计，后者只交出页和可能的错误。

<figure class="wiki-viz" data-viz="diskann-paged-empty" data-kind="flow-chart" data-title="耗尽判定：哪一部分是空页，何时还能重试，为什么不能把非满页一律当成没有下一页"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-paged-empty.html" title="耗尽判定：哪一部分是空页，何时还能重试，为什么不能把非满页一律当成没有下一页" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一次操作里数据怎么变

设 `l_value=5`，句柄打开时内部 `best` 已计划初始前沿，页槽是五个默认值且游标在五，表示无可返回项。第 A 次调用 `k=2`，先从零长度有效页中带出空结果，再运行可扩容前沿，假设这一轮中 `best.iter()` 先返回 D、P、E、Q、F、G、H，其中 P、Q 是访问器给出的默认起点 IDs。`filter_search_candidates` 计入 D、P、E、Q、F 这五项才凑到 D、E、F；于是 `total_considered=5`，`drain_best(5)` 删去这五个前缀，余下 G、H。句柄的缓冲内容为 `[D,E,F]`，游标从 0 推进到 2，返回 `[D,E]`。这一页内可见距离非递减，示范时按这一性质给值。

第 B 次调用 `k=2`：游标的旧值 2，可用量 1，复制 `F` 并推进到 3；还缺一条，调用续搜。若这一轮只出现被排除的默认起点或没有新算出的候选，`candidates` 为空，`computed_result.clear()` 后有效页长归零、游标归零，输出仍是 `[F]`，这意味着只收到一项，不是原先申请两项发生了错误；也不能把没有被补齐的额度当作尚未终止的指示。若新出现 R、S，则新缓冲为 `[R,S]`，取首项 R 并把游标推进到 1；本次返回 `[F,R]`。这不是把旧缓冲区 F 留着等着第三页，而是旧后备补进这次新输出后消失，R 留给下次。

第 C 次 `k=2` 直接读出 R，游标到 2；若再续搜只发现空段，则返回 `[R]`；第 D 次因为没有旧页且无未展开节点而返回空向量。若队列的空状态仅对应本句柄的进程内运行时状态，重启程序不能靠这个空结果强制找回此前遍历过的图区域；需要的是重新创建句柄并从入口开始。若图示最后一道新邻域候选本来也是已出现 ID，被访问记录排除的邻点不会再次进入这条输出；成功取的页还历过程序中按前缀清空、可行路径条件限制和输出截取，并不等于所有可能的重复情形都在此一网打尽。正式代码中删去某些起始 ID 会影响页缓冲的构成，但不会把每次保留的队列前缀当作永久交付。

## 关键取舍

一次可增长队列换来了跨页的可继续探索，也换来了额外常驻内存：把近邻窗口固定小住时淘汰较远候选会妨碍之后继续往回取，而保留所有尚未消耗的前沿、访问 ID 和页内剩余，让已做的距离工作能复用。队列没有全局查询完成的天然冻结点；如果只要前几条而不是长页序列，普通搜索更直观，任务不需要但强用分页就可增加等待和存储。

页大小和 `l_value` 的入口约束是不同的资源。用大本页接收小条会留下后备，用较小的 `k` 逐条取可分摊交付，并不意味着计算量平均分摊。空返回、较短页和无效参数应准确告诉上层：能否先交付部分、能否继续、出错能否重试。该系统是只读的分页检索，不是稳定快照。发生可以恢复的临时错误后能否以同一句柄继续，要看错误发生时队列、游标和页槽更新到哪一步，本文不夸口错误后状态可重放。

## 边界与常见误解

- **不重叠有一个重要范围。** `next_page` 文档与集成测试要求成功页之间非重叠，测试基线另外说明页内非递减；但仓库注释也声明结果在跨页时并不保证距离全局单调，普通范围甚至另有未调去重的路径。不能因为称它为“下一页”，就把任意第 2 页当作把全图第一页之后最近的一批。历史断言用于测试路径明确给出的网格索引，不是无条件跨所有访问器、调用次序或改写中的索引成立。
- **分页句柄并非可持久化的搜索快照。** 查询、访问器、优先队列、访问集与游标均随进程里的句柄存在；这里没有保存到磁盘的 REST 游标。调用方可在自己层缓存最近页与业务 ID，但进行中的探索不自动等价于从数据库快照重启或原样回放。
- **较短页不等于终止，零页也不等于索引为空。** 只有本次请求在句柄已不能给出候选时分不出旧缓存和新图结果为空；错误独立的。一次返回不是设定 `k` 条不能直接拿来判耗尽，用户需检查空向量。也不应把自定义 `init_ids` 当成整个排除集，内部过滤使用的是 `accessor.starting_points()`。
- **这里没有“已返回 ID 永久删除”的显式黑名单。** 见规约与当前路径的可见性：出页是移动页缓冲前缀并 `drain_best` 已被考虑前缀，旧后备和队列余项保持独立的合法来源。已返回项若又在之后被图遍历输出，与是否能把所有已交付 ID 从队列中依次扣除不是同一套机制。应区分前端如何去重和库对某次测试路径的保证，不能把“已返回”误写成每页自动 `visited` 全局禁返。
- **样本中的一个续搜阶段不保证同一次调用只搜一轮。** 内部图的束调整、优先队列扩容量和重新排序均可发生；`next_page` 对外要求小页尺寸，只说明返回量的这份片断，不代表调用时间固定。`NoopSearchRecord` 同样关闭的是逐跳记录，不是图搜索本身。

## 源码落点

- [PagedSearch 字段与 next_page](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/paged.rs#L20-L133)：页缓冲、游标、图续搜和错误约束。
- [起点过滤与考虑前缀计数](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/paged.rs#L135-L162)：`filter_search_candidates` 返回值的两种用途。
- [paged_search_with_init_ids 构造完整句柄](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/index.rs#L2068-L2152)：初始前沿、访问集、`Resizable` 和页槽。
- [search_internal 的再次调用条件](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/index.rs#L1930-L1996)、[queue 的扩容与 drain_best](https://github.com/microsoft/DiskANN/blob/main/diskann/src/neighbor/queue.rs#L122-L181)、[暂存区初始化](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search/scratch.rs#L14-L118)。

## 参考

- [分页搜索回归测试](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/test/cases/paged_search.rs#L77-L220)：页大小、页内距离、重复与重复取空；[极小页用例](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/test/cases/paged_search.rs#L222-L264) 展示 `k=1` 逐条取至空。
- [PagedSearch API](https://docs.rs/diskann/latest/diskann/graph/search/struct.PagedSearch.html)：可参考方法文档，实际语义以本仓源码为准。

## 与主核 / AI 的关系

LLM 需要按引用列出很长的检索证据时，一次生成再持续交付，比每页重启查询稳定地保留已经投入的图探索。应用层最好保存每条业务 ID 去重并明确总预算，因为句柄的内部 ID、页内顺序与跨页顺序已经分开声明，不能把它们错误地当成分页 SQL 的固定全序。若代理只消耗很短一页就停止，考虑普通搜索是否足够；若逐步消费很深的候选，应该把运行中分页状态的内存与其它预算一起管理。对于给用户看的“下一页”，标清回答次序和目标保证，比给一个看起来整齐的页码更重要。
