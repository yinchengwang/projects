---
project: usearch
feature: search-if-filter
title: search_if：过滤只发生在候选的准入这一步
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_index.hpp
    symbols: [search_if, walk_if_, scan_if_, predicate_fold, search_around, ask_contenders_, ask_quad, contends_, network_sort, search_below_]
  - path: include/usearch/utilities/types.hpp
    symbols: [an_immediate_predicate, an_aggregating_predicate, ask_quad, settle_predicate, node_predicate, dummy_predicate_t, admission_t, with_static_extent]
  - path: include/usearch/dense/ram_indexes.hpp
    symbols: [search_if, search_rows_, scan_rows_, for_each_row_]
  - path: include/usearch/dense/nvme_indexes.hpp
    symbols: [search_if]
  - path: test/dense.cuh
    symbols: [dense_expect_predicated_search]
  - path: test/harness.hpp
    symbols: [gathering_predicate, quad_predicate]
---

## 先讲个场景

一家公司把多个租户的文档放在同一个向量索引里，查询时只允许看本租户的那些。为每个租户各建一张图，索引数会随租户数线性增长，冷租户的数据照样占内存；每次查询前把别人的节点从图里删掉更不现实，写入与查询会互相打架。剩下的方案是“先多取一些再过滤”：索引照常返回最近的若干节点，由应用层扔掉不匹配的；万一前几十个都不匹配，召回就掉得很厉害。

`search_if` 选择了第四条路：图照常走，途中每个候选都参与评分，也有机会把自己的邻居带进来；但最终只有通过谓词的节点进入结果集合，而且搜索何时停止由这个集合的填充情况决定。图的结构和邻接表始终没有变，返回的却是近似意义上的“最近且满足条件的节点”。过滤越严格，搜索需要走的地方越多，谓词被问的次数也越多，这让谓词该怎么写、何时被问成了性能与正确性的共同关注点。

<figure class="wiki-viz" data-viz="usearch-f45-search-if-flow" data-kind="flow-chart" data-title="评分边界上的准入判定：不进结果也可继续展开"></figure>

<figure class="wiki-viz" data-viz="usearch-f45-search-if-graph" data-kind="graph-relate" data-title="同一张图上过滤查询与全量查询的路径和结果"></figure>

## 一句话职责

`search_if` 是 `search` 的带谓词版本，两者共用同一条图游走骨架：评分、去重、展开邻居的流程与是否过滤无关，区别只在结果堆由谁驱动——普通查询由 `search_around` 直接合并入 `results`，过滤查询则由 `predicate_fold` 先询问谓词再决定是否写入 `admitted`。谓词只影响节点能否成为结果，不影响节点是否被评分、是否被展开。

## 机制是什么

### 候选从评分到结果：四步

游走每弹出一个节点，就取它的邻居并评分。这一批分数交给 `search_around` 里的 `fold.absorb(scored, dots)`；普通 `search` 传入的 `fold` 是 `dummy_fold_t`，`search_if` 传入的是 `predicate_fold<predicate_type_, results_array_t>`。`absorb` 先调用 `contends_` 判断某个候选是否还值得争，再把有资格的候选打包成节点 ID 数组交给 `ask_quad`。谓词为每个位置写出一个 `admission_t`，只有 `admit_k` 的候选会被 `gather_match` 收进一个小数组，排序后整体合并进 `admitted`，由 `breadth`（即 `expansion_factor`）决定最多保留多少个最邻近的匹配。整个过程不拷贝谓词对象，只持有引用。

### 为什么被拒的节点也要展开

图搜索靠邻居做路由：两个匹配节点之间的最短路径往往要穿过若干不匹配的节点。如果不再展开被拒绝的节点，这条路径就被切断，结果堆装不满、搜索会提前悬空。因此 `search_around` 在调用 `fold.absorb` 之后并不因为“没有进 `admitted`”而跳过后续的合并与入队：候选依旧按距离排序、合入结果容器并插入前沿。`bound` 参数指向过滤后的 `admitted`，它只影响 `bound_full` 与半径终止的判定，不影响“这个节点是不是还被展开”。谓词想提前收工时返回 `sated_k`，返回 `continue_k` 就按原路继续。

### 结果半径：由匹配节点决定

扩展前，`search_around` 先看 `bound.full()` 再比较 `candidate.distance > bound.top().distance`；成立则退出，否则继续。对 `search_if`，`bound` 是 `admitted`，也就是**通过谓词**的节点按距离排序的堆。因此阈值是过滤后半径，一旦匹配堆已满但最远匹配还很远，搜索就要走得更远。匹配越稀疏，`admitted` 填充得越慢，游走持续得越久；对“全部拒绝”的谓词，`bound_full` 永远为假，游走会走到图穷尽才停，最后返回空结果并带成功状态。这一点在测试 `dense_expect_predicated_search` 里有对应用例。

### 与全量查询的关系

当谓词恒接受（`dummy_predicate_t` 或总返回 `admit_k` 的谓词）时，测试用 `all_pass` 验证：过滤查询与 `search` 返回的节点 ID 和距离逐位一致。但两者走的不是同一路径：`search` 直接合并入 `results`，不经过 `predicate_fold` 的 `contends_` 与 `ask_quad`。所以恒接受的谓词不保证内部计数（访问过的节点数、计算过的距离数）相同，只保证对外结果一致。对一个真正做筛选的谓词，`search` 的前 k 个结果与 `search_if` 的 k 个结果不构成子集关系：过滤堆把半径推得更远后，`search_if` 可能报告全量查询从未到过的节点，所以两者不是“对 `search` 结果过滤一下”的子集关系。

### 精确扫描的 `search_if`

`config.traversal == traversal_t::scan_k` 时 `search_if` 改走 `scan_if_` → `scan_queries_`，对 `first_invisible_id` 以下的全部节点评分。这里没有图要展开，谓词与“分数能否进入当前 top-k”的阈值共同决定哪些行进入 `context.results`。所以扫描分支不存在“被拒节点是否还能当路标”的问题：它压根不需要路标，只有更近的行才有资格走 `keep`。

<figure class="wiki-viz" data-viz="usearch-f45-search-if-state" data-kind="collection-state" data-title="一个评分四路进入谓词前后的集合变化"></figure>

## 数据结构长什么样

谓词本身有两类形状。立即型是 `admission_t operator()(node_id_t)` 这样逐节点，或 `admission_t(ids, admissions)` 这样逐位批量；`node_predicate` 把两者都包起来，先用 `key_of` 将节点 ID 映射为键再交给用户谓词。聚合型则提供 `push(ids, payloads)` 与 `drain(callback)`，多线程场景下还可以提供 `thread_predicate_t` 与 `of_thread(thread)` 的每线程族。`ask_quad`、`settle_predicate`、`reserve_predicate`、`open_predicate`、`thread_predicate` 把两种形状统一在同一套接口后面，靠概念 `an_immediate_predicate`、`an_aggregating_predicate`、`a_per_thread_predicate_family` 在编译期分派。

`predicate_fold` 的字段少到只有三个：对谓词的引用、对 `admitted`（底层是 `results_array_t`，即一个按距离排序的定长容量堆）的引用、一个 `breadth` 计数。它不作为状态跨调用留存：每次 `walk_if_` 现建现毁。真正跨查询保存的是堆本身——那块内存来自 `traversal_context_t` 的 `refining_candidates` 字段，`walk_if_` 开头清空它，把它作为 `bound` 传进 `search_below_`，游走结束时再与 `context.results` 对调。因此上下文的内存布局没有多出专门为过滤准备的容器，只是让原本给重选流程预留的 `refining_candidates` 在搜索期间临时当结果堆用。

在 `search_around` 里，`admitted` 这个 `bound` 会同时出现在两处判断中：`bound_full` 看 `bound.size() == expansion_factor`，半径比较看 `bound.top().distance`。`contends_` 的条件为 `admitted.size() < breadth || !closer_scored_node_t{}(admitted.top(), candidate)`——堆没满时全部有资格，满了之后只放行不差于最差者的候选。`network_sort` 负责把本批通过者按 `closer_scored_node_t` 升序排列，`insert` 再把它们合并进容量有限的堆。

再看谓词收到的数据：节点 ID 是 `node_id_t`，在带键的索引上由 `node_predicate` 用一个 `key_of` 把 ID 换成 `key_t`（通常是一列 `uuid128_t` 键），用户谓词看到的是键列而不是内部编号；在分片索引里，每个分片的 `shard_keys` 各自完成这一步翻译，因此在同一个 `search_if` 中，不同分片上的同一个键可能对应不同的内部 ID。每个候选的载荷 `scored_node_t` 由 `(node_id, distance)` 组成，距离类型是 `distance_t`；`contends_` 的比较用的正是 `closer_scored_node_t` 在这个浮点距离上的判定。谓词回答的 `admission_t` 只有 `admit_k` 与 `reject_k` 两值，每个位置恰好对应一个候选。批量谓词要写的 `admissions` 缓冲区由 `ask_quad` 在栈上分配，长度等于本批候选数，固定上界为 `quad_lanes_k`，所以在常见路径上没有额外分配，也无法被谓词重入修改。

对于聚合型谓词，数据形状再多一层：`push(items, payloads)` 收到的两个 `span` 分别带着候选键（或节点 ID）和载荷 `walk_payload_t`，它把两者一起攒进自己的缓冲区；`drain(on_admitted)` 时则逐条把 `on_admitted(payload)` 交回给引擎。引擎侧的 `expensive_predicate` 正是这一形状：它用三个 `growing_buffer` 保存键、载荷与 `usearch_admission_t` 判定标记；`push` 时每追加一个候选就顺带追加一个 `usearch_reject_k`，于是没被回调改写的位置保持拒绝。因此，“未被判定”和“被拒绝”在这一层合并成同一种结果，谓词函数不需要为空位做特殊处理。`predicate_fold` 处理聚合型谓词时，`gather_match` 不再在 `ask_quad` 里被调用，而是作为 `drain` 的回调被逐条调用一次，这就是同一份准入结果换回的时间点不同。

## 怎么实现的

### 入口分派：walk 还是 scan

`ram_index::search_if` 的入口很短：`config.traversal == traversal_t::scan_k` 进 `scan_if_`，否则进 `walk_if_`。两支共享维度检查、零快照早退与队列预留。`walk_if_` 清空 `context.refining_candidates`，构造 `predicate_fold`，再按 `config.synchronization` 是 `immutable_k` 还是 `concurrent_k` 分到对应的 `search_below_`；函数返回前交换 `results` 与 `refining_candidates`。`scan_if_` 不建 fold，它调用 `scan_queries_` 并为每行传入一个 `keep` lambda，只有当谓词通过且打分优于当前阈值时才允许进入 `results`。两者最终都把匹配写入 `context.results`。

### 谓词的两种调用时机

谓词不是由折叠直接调用，而是经 `ask_quad` 这个辅助函数。立即型谓词在 `ask_quad` 里完成一轮：在栈上开一个静态长度的 `std::array<admission_t, extent_> admissions`，调用 `predicate(items, span(admissions))`，再遍历结果，对每个 `admit_k` 调 `on_admitted(payloads[lane])`。聚合型谓词则被 `ask_quad` 转给 `push(items, payloads)`：把这一小段先存起来，正常路径不在这里调用用户的 `drain`。等到整轮结束，`settle_predicate` 才把攒下的全部交给 `drain` 统一回答。这意味着聚合型谓词一次 `search_if` 被调用的次数不是按候选算，而是按游走轮数算。

### 通过 `with_static_extent` 做静态长度分派

四路是常态，但一批也可能只有 1、2、3 条。`with_static_extent<quad_lanes_k>(count, [&]<std::size_t extent_>...)` 用折叠表达式按 `count == extent_+1` 调用模板主体，把运行时的 `count` 变成编译期常量。谓词收到的 `span` 带静态长度，谓词的批量实现可以完全模板化且不碰堆。`quad_predicate` 这类测试辅助正是按这个形状写的：它 `requires` 一个逐项判定函数，再在 `operator()` 里把结果填进 `admissions`。

### `gather_match` 与同分候选的处理

通过谓词的候选不会逐条 `insert`，而是先放进局部的 `quad<scored_node_t> matches`，再整批调用 `network_sort`，随后整批插入 `admitted`。代码注释说明了理由：让平局在同一条合并路径上处理，使过滤查询在同分节点上的排序与全量查询一致。谓词全部通过时，逐条目插入与整批插入得到的集合相同；整批处理保留的是四条里通过者的相对次序与同分处理方式。

### 可见性与并发

`walk_if_` 底层的 `search_below_` 接收 `first_invisible_id`，也就是快照时不可见的 ID 下界；它用 `snapshot_admission_t` 把尚未发布的节点挡在外面。所以谓词不会看到看不见的节点，也不会对一个正在写入的节点做判定。并发模式下，谓词必须自己保证线程安全：一次 `search_if` 可能有多个执行线程同时调用它，测试里传入的 `even_batched` 之类的都是无状态 lambda。若聚合型谓词需要保存状态，`src/lib.hpp` 的 `expensive_predicates` 为每个线程建一个独立实例，`open_predicate` 开族、`of_thread` 取用，从而避免共享写入。

### `scan_if_` 的阈值与过滤

精确扫描路径里，`scan_if_` 声明的 `keep` 会检查：若行被拦到 keep 且优于该查询当前最差阈值，就执行 `results.insert` 并让新阈值随之下降。初始阈值是距离类型的最大值，随结果堆填满而收紧。谓词经 `scan_queries_` → `scan_rows_` 到达打分器，只有既过谓词又过阈值的行才有资格走 `keep`。聚合型谓词在这里同样通过 `ask_quad` / `settle_predicate` 这对接口参与，只是调用节奏由扫描器按行或按块决定。

### 与 `multiply` 的差别

`multiply` 也有过滤：`multiply_fold::absorb` 对每一路候选都问一次谓词，被拒的节点不写入输出。但它的输出是 `(id, dot)` 的稀疏对，不是“最近的 k 个”，没有需要填满的 `admitted` 堆，也没有半径可以收紧。`predicate_fold` 与 `multiply_fold` 共享 `a_fold` 这个概念（都提供 `absorb(scored, dots)`），过滤语义却不同：前者改变游走的终止边界，后者不改变路由。读代码时不要把两者混在一起。

## 一次操作里数据怎么变

设图为 12 个节点，其中 4 个偶数 ID，其余为奇数；查询是一次 `search_if(q, {}, even_only, ctx)`，`expansion_factor = 8`。入口先把 `ctx.refining_candidates` 清空，用 `predicate`、该数组和 `breadth = 8` 构造 fold。`search_around` 从随机起点开始评分；第一批评分结果进入 `fold.absorb`。此时 `admitted` 为空，`contends_` 的条件因 `size() < breadth` 恒真，所以这批里每个候选都会被问谓词；偶数 ID 被写进 `admitted`，奇数 ID 被丢掉。接着，`search_around` 把这一批 `scored` 整体并入 `results`、标记为已访问并加入 `frontier`——注意这一步跟 `fold.absorb` 是两个独立的动作：前者由 `search_around` 统一执行，后者只负责 `admitted`。

随着更多邻居被弹出、评分、送入谓词，`admitted` 逐步装满到 `min(8, 偶数节点总数)`。每个弹出来评分的节点都同时在 `visited` 中留下痕迹，不论它是否通过谓词。等到 `admitted` 填满 8 个匹配，`bound_full` 为真，`search_around` 开始用它来判断：候选距离大于 `admitted.top().distance` 时退出，前沿里更差的条目被剪掉。这时的“半径”已经是最近匹配之间的距离，而不是最近节点的距离。游走结束时 `walk_if_` 交换 `results` 与 `refining_candidates`，调用方从 `ctx.results` 读出升序的匹配节点。

如果谓词对所有节点都拒绝，`admitted` 始终为空、`bound_full` 恒假；游走没有半径可依归终，只能走到图穷尽才结束，`results` 为空而状态为成功。这是设计上的合法行为，测试里用 `none_pass` 覆盖了它；也解释了为什么稀疏过滤的耗时可能远高于全量查询。

把这一过程放到一次“结果堆将满未满”的时刻看，区别更清楚。设 `expansion_factor = 8`，走了一段时间后 `admitted` 里有 7 个匹配节点，最远者距离 0.52。这时一个不在该堆里的普通节点（距离 0.30）弹出，由于 `bound_full` 为假，搜索不会因为 0.30 是否比堆顶好而决定要不要继续；它照样被弹出、评分、拿邻居。它进入 `fold.absorb` 后，`contends_` 的 `size() < breadth` 条件为真，所以它要过谓词；若不匹配就被丢弃，但它仍被并入 `results`（`search_around` 的候选集合）、标为已访问并加入 `frontier`，它的邻居随后参与评分。等到某次批处理让 `admitted` 凑满 8 个，最远匹配距离降为 0.31，这时下一次扩展前才会触发“`candidate.distance > bound.top().distance` 就退出”的检查。也就是说，半径收紧的时机由“第 `expansion_factor` 个匹配节点落位”这一事件决定，而不是由评分过的节点数决定。对全量查询而言，同样的 `expansion_factor` 对应的是最早 8 个被评分节点；两者走到的范围自然不同。测试 `dense_expect_predicated_search` 用 `{2, 16, 64}` 三个模数检验：每个返回的节点 ID 都满足谓词、距离单调、升序，被自身谓词排除的查询节点不会以自身身份出现；它不要求过滤结果与全量结果包含。

## 关键取舍

**过滤不破坏图**是最重要的一条取舍：把空间划分或索引改造留给上层，同一张图既服务无过滤的 `search`，也服务任意谓词的 `search_if`。代价是遍历成本随过滤强度上升：匹配越稀疏，走的路越长，谓词被问的次数越多。若大量查询只匹配极少数节点，调用方应考虑用额外的属性索引或分区先缩小范围，而不是依赖图搜索走完整张图。

第二条取舍是**何时问、问多少**：`contends_` 在谓词之前预筛“连最差结果都不如”的候选，使喂给谓词的输入远少于被评分的节点数。代价是判定依赖 `admitted.top()`，会随结果堆的内容变化，不保证每个评分节点都收到谓词调用。若调用方要求“谓词必须对每个节点恰好调用一次”，不能拿这个行为当契约。

第三条是关于**确定性**：谓词若依赖外部可变状态（当前时间、随机库），`search_if` 的召回不保证可复现，库也没有冻结这一点。测试里的 `even_only`、`all_pass`、`none_pass` 都是纯函数，便于与全量结果对照。

## 边界与常见误解

- “过滤不改变导航”不等于“过滤后的搜索更便宜”。导航走同一套边，但搜索半径由匹配堆决定；匹配越稀疏走得越远，`visited` 大小与计算的距离次数通常大于全量查询。
- “每一轮都会调用谓词”不成立。`contends_` 会在结果堆装满后丢弃比堆顶差的候选，这些候选不会被送给谓词；只有聚合型谓词才会在 `settle` 时收到额外的一轮结算。
- `search_if` 不是“对 `search` 的结果再做后过滤”。全量查询的前 k 个与过滤查询的 k 个匹配不构成包含关系；直接对前 k 个结果应用谓词可能一个匹配都没有，而 `search_if` 会到整张图里找。
- 谓词不必是纯函数，但必须是线程安全的。并发游走中同一个谓词对象会被多个线程同时调用；如果它内部有计数器或外部缓存，需要加锁或者使用每线程副本。
- 默认只支持主机路径。`accepts_traversal` 在发出回调时检查驻留类型：非 RAM 驻留带回调直接返回 `unsupported_k`；`vram_index.hpp`、`vram_apple_index.hpp` 的 `search_if` 在设备侧直接返回 `device_k`。不要把谓词搬到 GPU 上执行当作现成能力。
- `scan` 路径的谓词用法与 walk 不同：`scan_if_` 没有可展开的邻居，谓词只决定一个已经够近的行是否保留，不承担“让路”的职责。

## 源码落点

1. `include/usearch/dense/ram_index.hpp`：`predicate_fold`（`absorb`、`settle`、`contends_`、`ask_contenders_`）、`search_if`、`walk_if_`、`scan_if_`；`search_around` 里 `bound` 的半径判断与 `fold.absorb` 的调用点；对照用的 `multiply_fold`。
2. `include/usearch/utilities/types.hpp`：`an_immediate_predicate`、`an_aggregating_predicate`、`ask_quad` 的两种重载、`settle_predicate`、`reserve_predicate`、`node_predicate`、`quad_lanes_k`、`admission_t`、`dummy_predicate_t`、`with_static_extent`。
3. `include/usearch/dense/ram_indexes.hpp`、`include/usearch/dense/nvme_indexes.hpp`：批量 `search_if` 的入口 `search_rows_` 与 `scan_rows_`，按谓词族分派；`src/dense_specializations.cuh` 把 `cheap_predicate_t`/`expensive_predicate_t` 落到具体的查询路径；`src/lib.hpp` 的 `expensive_predicates` 提供每线程实例。

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`include/usearch/dense/ram_index.hpp` 的 `predicate_fold` 与 `search_if` 注释；`include/usearch/utilities/types.hpp` 的谓词接口定义。
- `test/dense.cuh` 的 `dense_expect_predicated_search`：恒真、逐节点、批量三类谓词在节点 ID 与距离上的一致性检查，以及“不可能谓词”用例。
- [USearch README](https://github.com/unum-cloud/usearch/blob/main/README.md)：使用谓词过滤的调用示例。

## 与主核 / AI 的关系

带条件的向量检索在检索增强生成与推荐系统中很常见：多租户隔离、可见性、时间或标签过滤。`search_if` 给出一种不用改图就能让“最近匹配”服从条件的做法。它解决的是召回是否找得到匹配节点，而不是对高选择性查询的性能保证：过滤越严，图游走越难收紧半径，往往比不过滤慢得多。实践中要判断这类查询的代价，应观察 `search_result_t` 的 `visited_members`、`computed_distances`、`restarts` 跟随过滤选择性变化的趋势。对测试与基准来说，用 `search_if(all_pass)` 对照 `search` 可以检验一致性，用 `all_reject` 验证边界；但不要拿二者当性能对照基线，因为 `search_if` 走 `predicate_fold`，即使谓词恒真也多出谓词装配与 `contends_` 的分支。需要把属性过滤与大规模向量检索结合时，合理的顺序通常是先用分区或属性索引把候选范围缩小，再让 `search_if` 做精排兜底。
