---
project: qdrant
feature: group-by-two-phase-fill
title: GroupBy 分组检索：GroupByDriver 分两阶段发现组与补齐组
page_type: feature
schema_version: 2
refs:
  - path: lib/shard/src/grouping/driver.rs
    symbols: [MAX_GET_GROUPS_REQUESTS, MAX_GROUP_FILLING_REQUESTS, RequestBudget, GroupByDriver, Collecting, Filling, next_request, add_points, exclude_aggregated_points]
  - path: lib/shard/src/grouping/aggregator.rs
    symbols: [GroupsAggregator, add_point, add_points, best_group_keys, keys_of_unfilled_best_groups, keys_of_filled_groups, len_of_filled_best_groups, distill, all_ids]
  - path: lib/shard/src/grouping/mod.rs
    symbols: [Group, shape_candidates_query, increase_limit_for_group, except_on, match_on, values_to_any_variants, merge_filter]
  - path: lib/collection/src/grouping/group_by.rs
    symbols: [GroupRequest, into_query_group_request, group_by, QueryGroupRequest]
  - path: lib/collection/src/grouping/types.rs
    symbols: [QueryGroupRequest, PointGroup]
  - path: lib/edge/src/read_view/ops/grouping.rs
    symbols: [query_groups, GroupByDriver]
  - path: lib/segment/src/data_types/groups.rs
    symbols: [GroupId, as_u64]
  - path: lib/collection/src/operations/types.rs
    symbols: [PointGroup, GroupsResult]
---

# GroupBy：从一个大榜单，变成每组各自成榜

## 先讲个场景

一个知识库有两百份手册，用户先问“哪些厂商提供最匹配的备份说明”。普通向量搜索给出的是前十条点，可能全是一个厂商的几个版本；你也无法据此推断另一个厂商只有一条。市场侧有时要的不是这份全局榜单，而是分别看看不同厂商的几件代表产品，再比较代表之间谁最好。这要求保留原检索的相似性，同时让多个字段值都进入结果。单纯把第一批候选拆桶可能没有给某些厂商留到足够名额；针对每个厂商逐一预先过滤，又得先有一份可靠的名单。若只把普通搜索的前十名按浏览器里的按钮分 Tab，原本排在第十一以后且属于另一个来源的记录根本没有被取出，换一下界面也不能把它们补回来。GroupBy 的做法是先发现组、再补发现出的候选组：优先把可能靠前、已入表但没满的组补齐，达到预算或其他终点就交付。

## 一句话职责

GroupBy 将带分数的命中点按 payload 的 `group_by` 值装桶，向外返回若干组及组内命中。`GroupByDriver` 保存编排状态并生成下一份 `ShardQueryRequest`，`GroupsAggregator` 接收返回点、维护每桶成员与最高分。第一阶段发现足够多的有足够成员的热门组，或转入第二阶段，只为较优的未满组补点。它不把全部桶都当成同一条普通搜索结果的排序，也不是 Facet 那样在已枚举值上不做有效召回打分地计点。

## 机制是什么

### 一是榜单大小，一是桶里名额

公共分组接口里 `limit` 是组数，`group_size` 是每组返回的点数。组内保留原查询或参照所给的排序，组的最高命中决定哪组更靠前。一个 `A` 组的最高分九十，另一条 `A` 得分一百，前者不一定在 `A` 内留一位；会不会同时留下取决于 `group_size` 是否大于一。每个组的名次有自己的代表，比较两组的代表更不能替换成“哪组累积更多向量分数”。方向由底层 `query_result_order` 决定，普通距离与显式参照的排序约定不能只凭分数更大就猜。第二阶段的筛选还要用当前排序理解哪个组够好。

### 驱动只决定下一次要什么

`GroupByDriver` 是 sans-IO 的状态机：它构造请求，不自己调用向量子句、不持有网络连接。调用方循环 `next_request`，把算出的点交给 `add_points`。每次 `next_request` 已经先扣一份当前阶段预算，调用方即使拿到错误也要使此运行结束；相同请求重复派发则消耗后续预算，不会自动替调用方撤销一次消耗。空响应才能推进穷尽判断，传输失败不是立刻代表“这个组没有别的点”。异步服务与同步 edge 都复用这个驱动，但它们填回用户要求的负载和向量的宿主步骤各自实现。

### 顶层“预取”与两阶段不是同一件事

过滤和 `prefetch` 是用户提供的检索条件，属于基础查询的一部分，可能先融合再重评分。驱动迭代发起的多次后端查询是元层面的工作，分别发现新组与填旧组。当基准计划有嵌套预取时，`increase_limit_for_group` 会递归将 `shard_prefetch.limit` 乘以 `group_size`，让已知桶还没抽齐时，上游重评分不至于只剩少量候选。这里的倍乘不等于总请求次数，也不保证所有桶全满；它只是相应子句的候选额度。用户请求的 `offset` 被驱动整形为 `offset = 0`，不能把普通分页偏移直接当成组的补全进度。

### 有界探索，不是看见全部桶

缺成员不代表数据集没有这条命中，也不代表现在就能把未满的组“判定为空”。真实终点可能是：热门组已满、返回批空、该阶段预算耗尽，或组数、组大小本来就是零。组结果中的其它键甚至可能保持未满且值不多，例如某键只出现了三条，补到再没有匹配也无新增，稍后阶段就可以停下。另一些桶已经被更高分的桶挤到关注名单之外，驱动不会为了把每个桶填满而无限寻找它们。用户若需要精确全桶或总点数应选 Facet 或另做查询，不从这个窗口大小反推数据库总量。近似预算在数据变化或不同查询实现之间并不代表严格一致的召回误差。

## 数据结构长什么样

`GroupByDriver` 内有 `base_query: ShardQueryRequest`、`group_by: JsonPath`、`groups: usize`、`group_size: usize`、`candidates_limit: usize`，以及 `aggregator` 与 `state`。构造时 `candidates_limit` 是 `groups.saturating_mul(group_size)`，用于给每次取回点的请求设额度，不是最终结果上界。这里仅对乘积做饱和处理，不因此把大请求变成合理的总候选数或承诺内存占用不增长。`state` 为内部 `Collecting { requests_left, fill_budget }`、`Filling { requests_left }` 或 `Done`。预算默认来自 `RequestBudget` 的两个字段 `collect` 与 `fill`，分别初始化为五；`fill_budget` 只是转入第二阶段时仍需记住的备用数，不能一边发现一边把两阶段的剩余名额当同一个计数器。两池分开计数，若收集提前用空响应切到补齐，它不把第一阶段未花掉的部分自动转赠；若五单都提交了，转入补齐的保障也不一定是额外五次成功响应，而是按默认配置最多还有该备用预算供后续尝试。若 `groups == 0 || group_size == 0`，构造就直接在 `Done`，没有发一单再发现根本不需返回的结果。

`GroupsAggregator` 的主体是 `groups: AHashMap<GroupId, Hits>`。`Hits` 是 `AHashMap<PointIdType, ScoredPoint>`，因此桶内同一点按外部身份消重，而同一点的副本按 `version` 决定是否替换。另存 `full_groups: AHashSet<GroupId>`、`group_best_scores: AHashMap<GroupId, ScoredPoint>` 与 `all_ids: AHashSet<ExtendedPointId>`。`max_groups` 和 `max_group_size` 是保留预算；`grouped_by` 负责取键，`order` 负责比较。满载集合是对当前桶的汇总，最高分表是每组一个代表，`all_ids` 则不仅记录争取进桶成功的点，也记录被排除或暂未进任何桶的返回点，才能生成避免重复读取的条件。

`GroupId` 只有三种正式变体：`String(String)`、`NumberU64(u64)`、`NumberI64(i64)`。不是数组、对象、小数、空值或布尔值都可当组键；字段是数组时，每个可转换的数组成员是一个分组，重复同一键只算一次。这里没有为每条点建立独立小组，也没有用整份对象去作组名称；整份负载仍保存在点上，分组表只选出一个名称，命名相同且类型兼容的点才在聚合器共享命中列表。组大小的限额是成员数量，不是该成员向量或负载的字节数。最终 `Group { hits, key }` 是分组内排过序的命中与共享键。集合层输出也从 `Group` 转成 `PointGroup { hits, id, lookup }`；`GroupsResult.groups` 放这些组，不是平铺所有命中。服务端输出 `PointGroup` 的 `lookup` 还存在组外查点后的扩展字段，`None` 可以被跳过序列化，不能把查到的那条记录计入后端预算内的桶成员。输出通常包含组自己的分值、用户选择的字段和组内摘要；说明文档及适配器要清楚组标识与记录集不属于一回事。

## 怎么实现的

### 先确定排序，再决定哪个桶算前排

集合 `group_by` 调用 `query_result_order`，从查询子句与集合配置解析得分大小方向，传入 `GroupByDriver::new`。旧的推荐请求先经 `recommend_into_core_search`，universal query 通过 `try_into_shard_request`；组接口共享一个驱动不等同于三类请求初始字段、先后处理的每一步都相同。`GroupsAggregator::add_point` 更新最高分时，`LargeBetter` 会在新点比已有更好时替换且与分数相反时被挡住；`SmallBetter` 的比较方向反过来；`None` 的比较返回 `Ordering::Equal`，不使随机的第一点一定成为某个确定高分代表。驱动收到无方向的信息时也不能假装有相似度标准；具体需要明确分数排序的调用应由上层选择。

`best_group_keys` 先按排序方向把 `group_best_scores` 的键排好，再取前 `max_groups` 项。排序不依赖分片返回顺序。随后 `len_of_filled_best_groups` 与这组键求交计数，到达 `groups` 作为收集阶段目标，就能用当前自上而下的热桶组结尾。这一步保留的是动态视图：某桶当时只有一条但在前排，另外还没看的行进桶后可能把它的低分代表挤出，所以收尾条件不能一次记个常量就不再检查。`GroupsAggregator` 在补齐阶段也会重新算未满的前排键，而不是永远认第一次进入第二阶段的那一份点名册。

### 发现阶段两次过滤控制下一步搜什么

`next_request` 在 `Collecting` 先花掉一个名额，从 `base_query` 克隆请求；若 `full_groups` 非空，将它们的键做成 `except_on` 的可选值类别匹配条件，以 `must` 合入原过滤，避免新请求优先召回这些已装满组。之后 `exclude_aggregated_points` 把已处理的 `all_ids` 作为 `HasId` 的反向条件合入。前者针对已满的组，后者针对具体已经取到过的点，不能将“不查这个点”写成“不查这个桶”；未满组还可能有别的未取点。`merge_filter` 保留原条件再合并，不是顶替用户筛选。若没有可编码的键跳过对应布尔条件，随后都会重置 `limit/offset`、排除空分组键、只请求用于分组的路径，按候选预算执行底层查询。

### 组键许可列表先按类型归类再筛选

`except_on` 与 `match_on` 都调用 `values_to_any_variants`：先把可作整数的值收集成去重的 `Integers`，再把字符串收集成去重的 `Strings`，按各自成立的类别做成 `Match::new_except` 或 `Match::new_any`。这些 `AnyVariants` 适配黑名单或白名单条件，而不是把 JSON 数组直接当组键。若库中键只有文字型合格值，就只加字符串条件；字符形式的数字仍是字符串，不是同一数值组。`ValuesToAnyVariants` 把多值字段拉成集合，因此只用一个条件不足以覆盖不同底层类型，组装成多条筛选条件才有对应意义。`HasId` 的排除则保护重复点，即使某点有多个组，也会把该点统一排除；别的点仍可作为地点补到每桶。

### 桶的大小按点去重，最高分不是最后一个计分者

进入 `add_point`，取 `point.payload` 并按字段路径找值。缺失路径返回 `KeyNotFound`；若得到 `Value::Array`，把各元素展开。一眼够用的对象或嵌套数组不是合法组键，合法标量也会由 `GroupId::try_from` 检验。`itertools::process_results` 先把整串值的转换错误向外报，成功才通过 `iter().unique()` 得到去重组键，所以重复键不会在这一次插入过程中把同一个点算两次。这个本地枚举在所有成功键完成转换后才进行，不是先给前一个键入桶、后一个键报错后留下部分状态。每键创建 `Hits` 用 `max_group_size` 但有安全预分配上限，避免纯由请求数量撑大初始内存。

`Entry::Occupied` 时先查 `o.get().version < point.version`，更大版本把旧副本换掉；相同版本和较低版本不刷新成员。注意 `Hits` 的大小并不因同一 ID 的替换就多一，更新的点因此不会因为重复命中消耗额外位置。空入口插入后才将其 ID 加入 `all_ids`。满桶由 `group.len() == self.max_group_size` 加入 `full_groups`，满只由当前桶大小衡量，不能说这个全局组名次不可变。最高分比较始终发生，不因桶满就取消更新，因此覆盖更高分代表可能影响所有前排组的判定。`size=1` 时每次进入一个新键都会满；进入同一键的更高分副本可留在桶内，而新的同键分组名次不会多出一条结果。

### “改装过了”比“丢弃了”包含更多点

`add_points` 将每个待插入点交给 `add_point`；组字段不可编码、键缺失时忽略加入桶，但把 ID 用同一个 `all_ids.insert` 记下来。源码的注释针对实际失误：若丢掉坏点却不算已读，后续请求还不断捞到它们，预算可能全消费在这些无效点上。因此被忽略不是“驱动假装没收到”，它进入排除集合，不再重复“白发给下一单”。所有成功落桶的点也同样在 `all_ids` 里，包括一个点有多个组时，只首次入集合即可，多个键共享同一个内部点读出的分值。若用户过滤和 `group_by` 无投影让键完全不存在，驱动不会靠制造空组或对坏键赋默认值来填满输出。

### 收集阶段什么时候不再伸手找新组

`add_points` 聚合之后先看 `len_of_filled_best_groups() >= self.groups`。成立就直接 `Done`；尚未成立但返回点为空，则从当前收集剩余切到 `Filling`，把之前的 `fill_budget` 放进 `requests_left`。这不是将收集剩下的数字累加到补齐预算，旧值不会被重新加回。若点非空、热的前排桶还没装满、收集名额还有，下一单继续发现。名额扣到零时 `next_request` 进入 `Filling`；即使上次恰好装满，也会因为 `Done` 不再生成。听起来像补漏的补充阶段只在仍需它时发生；如果一组只有一个点而要求三个点，空返回时可如实产出单条，不必等凑数。

### 补齐阶段只盯最佳组的缺额

`Filling` 自己消费下标为 `fill` 的预算池。每单从 `base_query` 克隆，这时这次请求用 `keys_of_unfilled_best_groups` 的 `match_on` 加白名单，只瞄准当前最佳组中没满的那些键。同时 `HasId` 排除所有读取过的点，不能重复塞同一个高分点来凑组大小。收到点后仍会走同样的聚合和最高分比较，因为一单返回的可能包含补到了而变得满的组，也可能由总分改变挤进当前前列。回点为空则 `Done`，已经有足够多满组也 `Done`；成功返回但还没达到就开始下一份补单，直至白名单没了或预算用完。`next_request` 扣到零后也进 `Done`，没有额外网调来尝试未知结果。这里不是每个组固定发单，而是每个名额对应一次“请求还有没有可读的前排缺额”。

### 有效投入受预算约束，但一次底层查询并不等于读一条点

`Collecting` 和 `Filling` 都通过 `shape_candidates_query` 设置候选额度 `groups * group_size`，并按组大小递归放大 prefetch 子句。收集阶段至少把眼下够用的一批点交给打分分支，补齐阶段同样为尚未满的桶请求足以覆盖所需规模的候选。这里没有在驱动里由上阶段把每组平均分配固定 quota，实际分配依响应的组键和上层的评分；极限情形一次低分桶可能混在候选额满的列表中，也可能因过滤几乎只剩它，所以实际读多少、发多少次过滤扫描因索引与查询而变化。预算计的是驱动发起的后端调用数，不是全集群物理 I/O 总数，旧接口的 Search、Recommend 转换，以及最终的负载和向量 hydrate 不在这个循环的计数内。用户传极大的组数、组大小仍须由上游校验和实际执行限制，驱动倍率不是内存上界；聚合器只限制预分配的 `LARGEST_REASONABLE_ALLOCATION_SIZE`。

### 输出时不拿内部原始 payload 冒充承诺

集合与 edge 在构造驱动前保存用户请求的负载与向量选项，把候选查询的 `with_vector` 改为 `WithVector::Bool(false)`。驱动整形仅用投影保留分组键，候选阶段不宜返回每个点本来不需要的大向量。循环结束后 `driver.distill()` 消耗聚合器，仅对排名前 `groups` 的组取出组内最好的至多 `group_size` 点，`LargeBetter` 与 `SmallBetter` 走相应的 top 选取，随机则取已有项。这时仍有另一件必须区别的工作：在服务端，再收集这些被选中命中的外部 ID，调用 `fill_search_result_with_payload`，按用户原始选项填充再 `hydrate_from`；在 edge，`fill_with_payload_or_vectors` 同样只补选中的点，然后建立同 ID 映射尝试还原。外部 payload 二者的区别在于：初始整型过滤和打分阶段可以在临时 payload 中留下供分组判断的数据，但携带的向量被关闭。它们不是最终交付给用户的一组记录；尤其当用户请求含大向量时，先给每个候选都取回再裁掉会浪费许多序列化和网络成本。在自己的应用里预览结果时，需把原来的打分和要显示的字段区分开，不能以为聚合器交出的一组组内容已经是规范化后的最终 API 返回。最终 `PointGroup` 内带点分数与负载，组顺序仍由原召回和参照的标准确定。

### 一个组键如何装入点，从一个例子看两阶段

<figure class="wiki-viz" data-viz="qdrant-group-by-driver-steps" data-kind="step-machine" data-title="GroupByDriver：一次一单地收集与补齐"></figure>

把组数设为二、组大小设为二。第一单发现 `A=90`、`B=80`，各有一个成员，只有一个“最佳组”（这里以 A 为例）满，不到二个，也不是空响应，于是还在收集。第二单跳过已经读到的这两个点，排除已满的 A，拿到 `B=75` 和 `C=85`。B 因而满，C 在最佳二级入选；如果 A 仍是第一组，两级 A、B 均满就结束。这里同一条 B 的 `85` 足够顶掉 `80`，组名次可能从第一刻的 A、B 切换成 B、A。不是说第二个请求前就必须预先确定最终要补哪个组。若第二单只带 `B=75`，还应先整盒装入再看 B 是否满、C 是否进入热组，不会忽略点只因它没有命中预先名单。

### 结束后的桶集合与可用状态

<figure class="wiki-viz" data-viz="qdrant-group-by-buckets" data-kind="collection-state" data-title="聚合器里：每组的点集合、最高分与已读身份"></figure>

上面的例子在第二批成功数据进入后，第一条 B 的旧分被换为 75，C 的 85 首次入库；组代表仍有 A=90、B=85，各桶目前共两个成员。到达两个满组时 `distill` 只输出 A、B，C 的收入是它在收集过程中进表留下的记录，不意味着收集穷尽。假如只有 B 没有填满，则 Done 后能留下最佳几个已有组，成员不足组大小仍可返回；没有某个桶或它的点太少不是空分布的证明。另一个过程可能由第二单没有任何点触发进入补齐，此后可用剩余名额再询问 A 或 B，排除已见点并核查是否还有成员。这时不能把前一轮遇到的空响应当成所有组的永久状态，因为新请求可以只用白名单改变检索空间。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="qdrant-group-by-stop-branches" data-kind="flow-chart" data-title="GroupBy 何时继续读，何时交回已填的桶"></figure>

开始时聚合器的桶、各自最高分、`full_groups` 和 `all_ids` 都空，驱动有收集和补齐两池独立预算。第一单返回 `A=90` 与 `B=80`，两桶各一份，最高分对应自身，`all_ids` 包含这两个外部身份，还没有满桶。第二单得到 `B=75`、`C=85`，B 的现有同点版本若更大就改替，否则保留旧值；新点不会额外扩容。各桶仍按点数判定满额：`Size=2` 下 B 到此满了，C 只有一个，不能只因有更高分就替班完整组。`full_groups` 加到 B，最佳两组的集合和它相交为两个满组，所以驱动结束并将 A、B 的最优成员交出。C 留在原内存表中并不立即发送；`distill` 从后序的 GroupsAggregator 中选出结果组，并没有写回任何用户存储中的分组字段。已读集也不能靠客户删除部分返回而重置，下次新调用是新的驱动，不能要求跨请求延续上一单的 `all_ids`。

另一种更短的数据分布可以让两次跑出的桶不同：第一次响应夹有 `数组["A","A"]` 的点和没有分组字段的点。前者只记 A 一次，后者被忽略但进入已读集；它们不会因各自带两个键或一个坏键就让总数多算或下次反复返回。过滤结果完全空时，在行动作先加已读，收尾按空分支做标记；若只留下不足分额的点，仍要交给调用者决定是否接受不全的结果，而不是由近似预算补出座位。组和点的身份不变，变的是本次观察中如何分配给每个组的可见候选和可交付成员。这一点要和响应里的小分数区分：一个组的代表变高不反写各命中，也不改原始存储；响应中的组次序及各组点次序被聚合器整理好后，又被交付表单包装出来。遇到响应为空时，已读集合可能才只是遇到坏键；遇到已有结果的更新时，能确定的是聚合器当时保留的版本，不能据此声称跨请求快照保存了旧版本。

## 关键取舍

“先凑齐热桶再做”的取舍是将稀缺查询预算花在用户看得见的前排，避免把已满高分组和坏键反复读回。代价是名字虽在候选里但没有装满、后来被挤出前 `limit` 名的组无法获得同样预算，也不能借少数桶推测其余全部数据的分布。`all_ids` 防重复是响应层面的排重，真正的组结构不存进数据库；每次用户请求可能重新做发现，因此不会有一个持久统计可被随时复用。相比 Facet，GroupBy 报得是有检索排序的成员和非零分数，不是穷举频数；相比普通搜索只多取一些点，GroupBy 会改变候选请求额度与桶成员的排序方式，不以全局前 N 的再拆桶作保证。

源码把两阶段目标、满桶集合和已读集合分开，是值得主核保留的设计：驱动对停止条件负责、聚合器对每桶身份与最高分负责、执行器负责计算与最终负载。每次填入都更新最高分，但只有桶满才加入已满集合；只有已读才避免重复点，但读过的点不代表一定入桶。对于成本，所有 `groups * group_size` 同时压住单次候选并不能推出每次计算上界，因为打分、过滤、prefetch 与物化负载有独立成本。实际是否满足组数还依赖足够多的可分组命中，不能把循环预算当作答案满额保证。

## 边界与常见误解

- **预算等于请求次数，不是最终成员数**：默认两个五单是上限，不是所有查询都必须跑满十次。组数或组大小为几零时直接完成，满组足够、转入后空回等都改变实际次数。不能从收到 N 个点就断定已经达标，坏键点、重复点和非目标组都会占读取结果。
- **“未满”与“不完整”的差别**：某个键暂时只有一条且下一轮空响应，它可作为最终未满组返回。若它被挤掉但已装满也只会占用满组集合，不会自动进入输出。因此结果存在短组不是错误，也不证明全库只有这些点。组按最佳点选出，不按其他每个成员都必须占尽预算。
- **点数与分组成员身份是两套规则**：一个点多值可进多桶，每桶用 ID 去重，这一对规则同时生效；同一 ID 较新版本可换成员但不加桶大小。`all_ids` 组织的是排除条件，不参与以各桶最高分取组。`group_best_scores` 中更高分可能是后面新读到并替换，不能只在第一次见值时就锁住组名次。
- **源码一处注释说“候选请求始终有分组字段”，不能当作返回点的保证**：事实是请求以 `IsEmpty` 排除空字段，而实际响应仍须靠 `add_point` 检查 `KeyNotFound`、`BadKeyType`，并在 `add_points` 吞掉这两类错误记已读。整值数组必须展成标量，若最后有一个无法编码的值就拒绝这个点的整组键列表，而不是有些类型先入桶。这些防御更能说明分层职责。
- **边端复用驱动不等于边端提供分片**：源码的复用单位是本地读取循环也就是 sans-IO driver 与聚合器；服务端仍有分片协调及另行 hydrate 的步骤。两处同源保证组键和筛选语义一致，不代表多节点网络的容错、分布式顺序和负载回读行为都相同。`PointGroup.id` 是组键，`hits` 才是组内的点记录，和普通点列表里的 `PointIdType` 用途不同。边端序列化版式也不与集合层的内部类型完全相同，反而要求由适配层把两者解释清楚。
- **本页是分组，不要用来计全量父点**：点进两组只证明它有两个标量键，不能把返回成员数当 document 总数。想要按落地的可见点在值之间统计、且没有检索分数，应看专门的 Facet 路径；没有启用/索引的分组字段时，业务部署还需要检查 store payload、原有过滤或投影是否把值带回来。

## 源码落点

分阶段算法在 `lib/shard/src/grouping/driver.rs` 的 `GroupByDriver`、`RequestBudget`、`next_request` 与 `add_points`，桶与集合在 `lib/shard/src/grouping/aggregator.rs`。请求白/黑名单、`IsEmpty` 与递归 prefetch 倍乘在同层 `mod.rs`；它从分片空间中抽出行，不加入额外库调用。服务端 `lib/collection/src/grouping/group_by.rs` 与 `lib/edge/src/read_view/ops/grouping.rs` 分别完成重置候选结果选项、循环驱动以及最终 hydrate。输入的 `GroupId` 在 `lib/segment/src/data_types/groups.rs`，输出转换 `PointGroup` 在 `lib/collection/src/grouping/types.rs`；报告中的 `Group` 字段与返回 API 上的 `id` 不是同一个名字。追踪问题时先在 `add_points` 看状态，然后在 `next_request` 看下一步条件，区分是否已经真正切换到 `Filling`。

## 参考

- [Qdrant Search Groups API](https://qdrant.tech/documentation/concepts/search/#search-groups) 与 [Query Groups API](https://qdrant.tech/documentation/concepts/hybrid-queries/#query-groups)：对照请求端如何设置组数和组内数量。实际预算、内部过滤组合以源码为准。
- `lib/collection/src/collection/query.rs` 的 `query` 实际执行 `ShardQueryRequest`；`lib/collection/src/grouping/group_by.rs` 的 `into_query_group_request` 负责在转换为通用查询之前解析参照和嵌套子句。
- 页内三图：驱动阶段等于后端实际查询周期；集合图显示桶内成员和点排重表；分支图显示两组预算、满组、空响应和未满组的不同停止条件。它们都是机制示意，不是程序性能图表。

## 与主核 / AI 的关系

RAG 中“每个来源最多三条证据”首先需要知道检索分数仍按原有相似度，分组不是随便挑资料，也不是让每个来源都公平获得三条。主核可拆解成 sans-IO 探索状态、以组键维护的点字典以及最终加载视图，最容易测试的是自动预算和已满热组的停止分支。AI 检索代理能把组作为上下文配额：每个来源三份，并告诉下游这是有界候选窗。若代理想要全部相关组、准确列表或一个绝对覆盖证明，就不能仅用近似 GroupBy 的窗口和两次 fetch 来回答。
