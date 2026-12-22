---
project: qdrant
feature: unified-query-plan-tree
title: 把一次混合检索写成计划：统一 Query API 怎样把嵌套预取拆成可执行批次
page_type: feature
schema_version: 2
refs:
  - path: lib/api/src/rest/schema.rs
    symbols: [Query, QueryRequestInternal]
  - path: lib/shard/src/query/mod.rs
    symbols: [ShardQueryRequest, ShardPrefetch, ShardQueryResponse, ScoringQuery, FusionInternal, SampleInternal]
  - path: lib/shard/src/query/planned_query.rs
    symbols: [PlannedQuery, RootPlan, MergePlan, Source, RescoreStages, RescoreParams, MAX_PREFETCH_DEPTH, add, root_plan_without_prefetches, root_plan_with_prefetches, recurse_prefetches, leaf_source_from_scoring_query]
  - path: lib/shard/src/query/validation.rs
    symbols: [MergePlan, validate, validate_fusion, validate_weights_len, validate_weights_finite, validate_weights_non_negative]
  - path: lib/shard/src/query/scroll.rs
    symbols: [QueryScrollRequestInternal]
  - path: lib/shard/src/query/text.rs
    symbols: [TextSearchRequestInternal]
  - path: lib/shard/src/search.rs
    symbols: [CoreSearchRequest]
  - path: lib/collection/src/operations/types.rs
    symbols: [ScrollResult]
  - path: lib/collection/src/collection/query.rs
    symbols: [query, do_query_batch, do_query_batch_impl, intermediates_to_final_list, merge_intermediate_results_from_shards]
  - path: lib/collection/src/shards/local_shard/query.rs
    symbols: [do_planned_query, resolve_plan, recurse_prefetch, rescore, fusion_rescore]
---

# 统一查询：请求是一棵树，执行是分组收回来再合并

## 先讲个场景

同一批商品先按图片找相似，再按文字找相似；用户既想看两路都排在前面又不完全相同的商品，还想给新店加点权重。如果每个动作各开一次查询，程序就要接下两组编号再发下一轮，还得自己保存原始分数、排序和处理分片。若把两次召回交给一个排序方式，有些融合操作又会失去对每一路的单独视角。这里真正需要的是一个可组合的请求：**哪几路去找候选，每一路看什么，最后用什么规则把候选留下来。** 业务只关心「文字和图片各自能找到什么」，执行器还关心「搜索结果何时分组，集合何时看见所有来源」。若一开始就只给服务器一组已经拼接的编号，就丢掉了来源边界。统一查询把规则留在计划里：它先安排入口、算分、截取与字段获取，再由集合层和分片层各自完成。即使同为一个请求，叶子的执行也可能有先有后，后续重排会受到先期名额约束，并非把无限大的全库集合当作中间变量随意重用场景的要求在于让请求表达一个组合问题，执行器决定分段工作与分数流向。不同检索形态仍可以共享入口、计划校验和中间结果结构，省去调用者拼接多个索引调用。为了这一段最小链路，读者只需区分：谁是源，谁是源后面的处理，谁把结果交出去。下述例子不以两个工作项必然抵达同一个重排器为假设，只借用它的父子接口展示数据从请求登记到最终页的变化接下来，下面沿着请求、计划和运行结果三层把视角对齐。

## 一句话职责

把最近邻、推荐、发现以及字段排序、融合等写法接到同一种请求与返回结构上；在分片端把 `ShardQueryRequest` 的嵌套预取展开为 `PlannedQuery`，让叶子检索成批执行、父节点按计划合并；跨分片的最终融合或 MMR 由集合端补做。**统一入口不等于所有操作等成本，也不等于整个计划是一个步骤。**

## 机制是什么

### 请求表示目标，计划才表示执行

REST 的 `Query` 用带标签的写法区分 `Nearest`、`Recommend`、`Discover`、`Context`、`OrderBy`、`Fusion`、`Rrf`、`Dbsf`、`Formula`、`Sample`、`RelevanceFeedback`、`Text`。`ShardQueryRequest` 的 `query` 字段却是 `Option<ScoringQuery>`，空查询与带 `OrderBy` 或 `Sample` 的根都可以进入计划。不能把接口枚举的每个分支都画成一个向量搜索，也不能把 `Fusion`、`Rrf`、`Dbsf` 三类外表示直接对应成三个内部节点。[预取两段](f63-prefetch-two-stage.md)的候选限制与[融合打分](f62-rrf-score-fusion.md)的算分分别讲得更细，本页追的是同一请求怎样变成若干个工作项，以及工作项何时可以收束。

### 树保留原来的归属，叶子才成为平铺的工作项

`MergePlan` 有 `sources` 与 `rescore_stages`。一个 `Source` 要么是 `SearchesIdx`，要么是 `ScrollsIdx`，要么是 `TextsIdx`，要么是 `Prefetch(Box<MergePlan>)`。前三个指向计划里相应向量的位置，后者保留一层尚未完成的父节点。`PlannedQuery` 自己存 `root_plans`、`searches`、`scrolls`、`texts`；真正无关的搜索可以平放在一个批次里，但它们分别属于哪个未完成的子树，要靠源索引与计划保留。

### 合并发生在能够看见全量样本的层级

有预取时，父节点必须提供一个 `query`；它可以是一道 rerank，也可以只是融合或按序取出。内部计划没有把“找候选”和“合并”当成同一件工作。`Source` 的索引没有携带该路名字，父层依靠**源列表顺序**解释结果。没有结果可取的树也不会先跑叶子再在父层失败：构造时就检查融合权重与预取数量，并在递归中检查子节点。

### 一次返回可以有多组得分

`ShardQueryResponse` 是 `Vec<Vec<ScoredPoint>>`。在计划层，集合级融合要求把各分片对**同一个中间来源**所给的结果合在一起，再把这些中间列表按原来源次序交给融合器。如果分片端就把所有来源算成一个名单，集合端便拿不到两路各自的排名。最终返回给单次查询调用方的才是 `Vec<ScoredPoint>`；`Collection::query` 把单请求交给批量路径再取这一项结果。

## 数据结构长什么样

`ShardQueryRequest` 持有 `prefetches: Vec<ShardPrefetch>`、可为空的 `query`，以及父级的 `filter`、`score_threshold`、`limit`、`offset`、`params`、`with_vector`、`with_payload`。子 `ShardPrefetch` 有自己的预取列表、查询、条数、搜索参数、过滤、阈值；没有父级的回传和翻页字段。不能把子节点的 `limit` 当成必有的最终页长，也不能指望内层偏移由这个结构决定；过滤与阈值相应保留在各层，用来决定何时缩小。`prefetches_depth` 在 `ShardPrefetch::depth` 中取最大子树深度，自增从一层开始，空预取为 0。这个值与 `limit` 无关。

`PlannedQuery` 同时存 `root_plans: Vec<RootPlan>`、`searches: Vec<CoreSearchRequest>`、`scrolls: Vec<QueryScrollRequestInternal>`、`texts: Vec<TextSearchRequestInternal>`。一个 `RootPlan` 留了 `with_vector` 和 `with_payload`，作为最终要把哪些字段带回来的要求；`PlannedQuery` 保存了请求构造出的动作描述，不一定就是全部子查询执行工具的签名。叶子检索时还必须为 `MergePlan` 把结果分组标源。`RescoreParams` 也不是新的一段网络协议，它保存父层打分与截断参数；`Source` 中的索引与 `rescore_stages` 中的动作各管资源寻址和合成，都不承担答案的存储。同样，一份 `MergePlan` 可以有多个索引，不因列表名字是 `sources` 就规定它们必然都已在执行；递归层会先等它们可用。对读者而言，要读的是这组保存的接口关系，而非 PLAN 类型在构造时的那一刻就同时产生全部排名。一个节点需要的输出，要从父节点指明的是寻找、合并还是只透传来回想。

`ScoringQuery` 是执行计划侧的选择器；集合级的 `FusionInternal`、`MmrInternal` 与单次请求字段分别约束合并规则和候选来源。`RescoreStages` 把 `shard_level` 与 `collection_level` 分开，两者各为可为空的 `RescoreParams`；每份参数含 `rescore: ScoringQuery`、`limit`、`score_threshold` 与 `params`。两个阶段可能一个生效、另一个为空，当前构造路径也会为 `Mmr` 同时填写两者。集合级融合靠这层描述推迟，而非给每个分片预告别的分片的名次。`RescoreParams` 也不是新的一段网络协议。`CoreSearchRequest`、`QueryScrollRequestInternal`、`TextSearchRequestInternal` 是叶子工作项的载荷：前者带向量查询及相关搜索字段，滚动叶子带 `scroll_order` 和 `filter` 等字段，文本叶子带 `TextQueryInternal`、`idf_corpus` 等字段。叶子定义出自己需要的数据，父计划负责选哪些叶子、如何组合、何时过滤与回传。若放大看一份叶子参数，`limit` 决定这一层要取几条，`score_threshold` 是这一层的入门门槛，`filter` 是命中条件，`params` 只影响相关执行器。计划没有在构造时索取结果向量，也没有把前一个查询的 `ScoredPoint` 直接拼成新的计划节点；同号用户点的编号、叶子配置里的上限、运行时分数不会放在同一种字段里。初选阶段虽然关掉了回传，但一次搜索为了计算分数可能仍读向量。`with_vector` 管交付，不能据它判断执行器读不读向量。

## 怎么实现的

### 入口先决定是否值得取回大字段

`Collection::query` 遇到 `limit == 0` 直接返回空列表，否则通过 `do_query_batch` 请求批量入口。批量层的 `do_query_batch` 根据调用方要的字段与分片数估计传输量；若每个分片可能交来的记录数比实际使用的候选数大过 `PAYLOAD_TRANSFERS_FACTOR_THRESHOLD`，先构造去掉负载和向量的副本，再做正式的批次查询。首次调用 `do_query_batch_impl` 寻址定排位，随后 `fill_search_result_with_payload` 按这些结果补取数据。最后 `Vec<Vec<ScoredPoint>>` 中每一批按请求原序排列，单查询调用只保留所请求的那一项；批量结果的壳与一次查询的页并不是同一个对象。这里的“两趟”是集合层减少大对象往返的选择，与用户自身的两路预取无关；空查询或轻量请求也没有必然走两次完整搜索。

### 构造阶段先接纳这个分片请求

`PlannedQuery::add` 从 `request.prefetches_depth()` 检查 `MAX_PREFETCH_DEPTH`，当前值为 64，超过即返回验证错误。它同时把 `limit` 改成 `limit.saturating_add(offset)`：页尾的偏移不能由每片只取更短的前缀来补。饱和加法防住无界用户整数相加溢出，但计划仍然保留了 `limit`、`offset` 两项的契约，不能把饱和后的值当作实际返回页长。随后按预取空与不空，构造一个 `RootPlan` 并把它追加到计划；根节点的 `offset` 没有放进这个结构体。

### 根节点没有预取时，只分配一个来源
<figure class="wiki-viz" data-viz="qdrant-plan-boundary-layers" data-kind="arch-layers" data-title="统一查询：请求、计划、候选与合并各在哪一层"></figure>


`root_plan_without_prefetches` 为根建立一个容量为单来源的 `sources` 列表，调用 `leaf_source_from_scoring_query`，最后由 `MergePlan::new` 校验。普通 `Vector` 变体是搜索叶子，既没有预取的融合或公式在这里不合法；没有 `query`、按字段排序以及随机抽样走滚动叶子；`Mmr` 在叶子降成 `QueryEnum::Nearest`，参数里的 `candidates_limit` 限制初选，并在 `RescoreStages::collection_level` 记下真正的 MMR 重排。换言之，“像搜索的”请求也会被建成滚动或文本，不能凭方法名猜执行器。

### 叶子工作项按能力分到三组

`leaf_source_from_scoring_query` 建立 `CoreSearchRequest` 时填当前过滤条件、搜索参数、阈值和零偏移，再把其在 `searches` 中的位置封成 `SearchesIdx`。`OrderBy` 与 `SampleInternal::Random` 用 `ScrollOrder` 分到 `scrolls`，`OrderBy` 叶子不填独立的标准查询项；`Text` 构造专属文本查询，且将搜索参数中的 IDF 语料传给 `TextSearchRequestInternal`。没有 `query` 的预取走默认 `ScrollOrder`。因此“预取默认是找邻近点”或“by-id 排序逐条比对向量距离”都不成立，它只是找到符合过滤条件的后续点。

### 字段回传的职责随叶子改变

根层的 `leaf_fetches` 按查询变体决定。没有区分字段读取：无 `query`、`OrderBy`、`Sample` 的**根**直接在合并页上取负载或向量，交给叶子的回传选项清空；向量检索、融合、公式、`Mmr`、`Text` 则让搜索叶子返回不带大字段的候选，再在 `RootPlan` 中取最终所需字段。`root_plan_without_prefetches` 与 `root_plan_with_prefetches` 使用不同的分配路径，不能把本段规则推广到所有中间预取。一个预取可能要向下一次重排贡献分数；查询需要的原向量、最终响应需要的向量以及每个叶子默认回传什么，是三套许可。

### 有预取的根由 `scoring_query` 决定在哪儿合并

`root_plan_with_prefetches` 先要求 `query` 存在，然后调用 `recurse_prefetches`，将孩子注册到全局平面。根为向量搜索、排序、公式、抽样或文本时，`RescoreStages::shard_level` 记录最终重排、取数上限、阈值和搜索参数；分片能先合成一份最终候选，再交集合端排序去重。融合则用 `collection_level`，分片不消耗这层最终动作，中间列表向上传播，`intermediates_to_final_list` 选择 RRF 或 DBSF 再应用阈值及页切片。这个位置的选择由**打分怎样依赖其他来源**决定，不是接口风格。

### MMR 比纯融合多执行一个粗选阶段

`root_plan_with_prefetches` 为 `Mmr` 同时写两个 `RescoreParams`。分片层是 `ScoringQuery::Vector` 包裹的最近邻，使用 `candidates_limit` 与传入的阈值，选可进入多样性排序的候选；集合层才是 `Mmr`，用最终 `limit` 排多样性。这是让上层的 MMR 有候选来源，同时不在分片局部就决定全部多样性顺序。它不同于单一路的普通向量查询：后者只给 `shard_level`，没有集合级 MMR。即使根层切换了阶段，叶子仍服从自己原查询的过滤、阈值、条数和工作类型。

### 往下递归时先合并过滤，再决定是叶子或子计划
<figure class="wiki-viz" data-viz="qdrant-plan-prefetch-execution" data-kind="step-machine" data-title="一张 MergePlan 的回填与合并：先取齐来源，再由父层收束"></figure>


`recurse_prefetches` 回收 `ShardPrefetch` 各字段，并调用 `Filter::merge_opts(propagate_filter.clone(), filter)`，把祖先过滤交给后代；这不是各自执行一次没有关系的过滤。若预取为空，便直接登记一个叶子，叶子回传参数被关闭；用户要的条数与采样生成本来就属于这一次检索。若还含孙子，先递归登记孙子并拿回 `inner_sources`，再要求这里的 `query`，整成一个 `RescoreStages::shard_level`。**内层即使写融合，也在分片本地完成**，因为不先在本地聚合这些中间列表，就没有可以直接上送集合层的那一路；集合端的融合只留到根层。

### 计划内保存索引，递归执行时才用结果填充

`PlannedQuery` 的 `TryFrom<Vec<ShardQueryRequest>>` 实现连续调用 `add` 构造计划，使多个请求共用平面工作项，根各有自己的 `RootPlan`。运行时 `do_planned_query` 先拿到两个阶段的结果：根所需叶子先按搜索、滚动、文本等类别执行，再由 `resolve_plan` 调 `recurse_prefetch`。后者遇到索引只读取已经持有的对应结果，遇到 `Source::Prefetch` 才进入子层。同一父层的若干来源在递归时依次收齐，各来源的**列表次序不得重排**，否则相同的点被判成不同权重或合并到错误的位置；低层完成后剩下的超时预算继续交给父层及字段填取。

### 集合层靠中间响应修复分片视图
<figure class="wiki-viz" data-viz="qdrant-plan-validation-flow" data-kind="flow-chart" data-title="计划校验：结构或权重不合规时，在执行之前拒绝"></figure>


若子层未填最终分数，`do_query_batch_impl` 在 `merge_intermediate_results_from_shards` 中按 `intermediate_query_infos` 产生对应的合并项。它用 `query_result_order` 决定方向的归并，用 `ScoredPointTies` 处理分数、顺序值与编号，来源各有本地候选列表时才有这个跨片合并动作。根为向量、排序等且已在分片收束的结果，在这一步已是一份被合并的中间列表。随后 `intermediates_to_final_list` 才做集合级融合与 MMR；融合阈值按已排序结果过滤，统一结束处再按根的 `offset` 和 `limit` 切页。低层丢掉的候选不能在高层被补回，这是父子之间缩小候选的基本约束。

## 一次操作里数据怎么变

假设客户端请求一个 `Fusion` 根，带最近邻预取 A、字段/文本类型的预取 B，根要求 `limit=20`。构造时先计算出根深度与实际需要的满页长度候选上界，再登记由预取展开的 A、B 两个独立工作项。父层源索引按 A 在前、B 在后进入 `sources`；这些索引只是引用，构建时仍没有哪一路得分，也不应为它补画不存在的请求头或段写入。一次段检索得到 A 的列表、B 的列表，尚不是已经把两个列表相加的 20 个结果。

分片执行阶段对某一路只返回该路部分候选；集合层以同一个中间项为中心汇集不同分片的结果。若有多片，重复编号在这里按统一排序键处理，然后每路由 `take` 留下该层应向上交的份额。融合器依据源位置读取 A 的合并结果和 B 的合并结果，并为每个候选计算可比较的融合分数；两个预取名额都已被各支分别消耗，不能把未进 A 前若干名的点仅因 B 命中而补到 A 的位次上。阈值挡在最终分数上，收集到足够候选后先去掉根偏移，再截最终页，最后回传根要求的负载与向量。用户只拿一页 `ScoredPoint`，计划里的多个列表不会改成公开响应的多个页。

再设想同样的两路，但根是向量重排而非融合：节点构造把合并记在 `shard_level`，每个源列表仍要交到父层，由父层对并集重新按向量评分，此时它的最终位次可以改变。若是多层请求，底层先给自己的几个源排序，中层只看见底层合成一支，不能重新拿到底层已筛掉的点。计划返回路径同构，真正改变的是合并器所在位置和输入引用数，而不是把每一级都通过网络往返一次。

## 关键取舍

**平面叶子降低分发种类，保留树来配对结果。** 把查询拆成批量搜索、滚动和文本工作项，便于同类工作一起下发；把未合并的预取子树保存在 `MergePlan`，避免集合级融合需要反推来源。代价是调用 `add` 时同时登记叶子与树，计划必须保证索引和结果列表一直有对应关系；这也是它适合做显式验证对象的原因。

**融合位置不同，过滤收益和补助也变。** 分片本地能先减少最终候选；全局融合能看见所有分片的来源整体，但必须先传播中间列表。因此 `RescoreStages` 同时存一个可空的集合阶段和一个可空的分片阶段。不能用前一阶段给候选设更窄的条数，再把此阶漏下的点视作无成本地补回。

**字段回传和内层检索是不同承诺。** 普通搜索叶子先把向量、负载关掉，根最后只替最终页面取大字段；滚动根让叶子一次取得记录，避免按各段再读。这是对 I/O 放大与中间数据传输选择的取舍；若内层查询真正需要向量，则它是查询输入或打分依赖，不是最终显示字段。

**验证只做结构校验，分片测试要把边界说清。** 融合权重个数与合法性、预取存在才允许的查询、最大深度，都是构造时可以拒绝的错误。参考点是否存在、查询本身能否在当前字段与索引上解析、命中数够不够，取决于当前数据与解析后的参数，不能用“计划已生成”代替。`limit == 0` 的集合快捷返回与 `add` 的诊断不是同一层机制，也不应忽略饱和加法后仍需要处理的数据弧。

## 边界与常见误解

**不是“所有检索都变成一次对 HNSW 的调用”。** `PlannedQuery` 有专门的滚动和文本叶，某些根虽然在公共枚举中归类为查询，底层仍是字段排序或随机样本。也不能说所有返回都按相似度：融合和若干重排有各自的分数定义。

**不是“分片做完了，集合什么都不干”。** 集合级阈值、融合和 MMR 可能是根节点的实质工作；传回的中间向量或分数不是装饰信息。相反，非根节点即使写融合，也在本地收束后才向上作为一支。

**不是“预取 limit 是最终页大小”。** 预取名额控制这一层候选窗口，父层可能继续缩小，或为偏移索取更多。原始请求的 `offset` 由集合结果确定；内层 `offset` 的保证不能从当前 `ShardQueryRequest` 的字段推出来。

**不是“把融合权重都写正就永远没问题”。** 校验当前允许 RRF 使用负有限权重来降级某一路，但拒绝非有限值；DBSF 还拒绝负权重。所有方法都要求权重数量等于**这一层**的预取数目。某个祖先子树融合完了，也应检查其孩子数目而非整棵计划中的全部叶子数。

**深页与旧页的接口边界。** [预取两段](f63-prefetch-two-stage.md)侧重粗查到精查的概念；本页是 `PlannedQuery` 的工作项、阶段归属和集合层收尾。上面描述的是清单生成的计划方式和当前源码的 `QueryEnum`，不能把所有请求都画成“取点重查”的两段循环。例如 `Mmr` 先取候选再在集合端选多样性，而普通 `Discover` 是段端的自定义打分查询；不提供预取的 `Formula` 会被计划校验拒绝，不应把公式外层的预取画成它天然支持的操作。是否可把已抽取候选重新写回下一轮，要看实际请求契约，不能用概念图的箭头代替 API。

## 源码落点

| 源码路径 | 关键符号 | 本页落点 |
|---|---|---|
| `lib/api/src/rest/schema.rs` | `Query`、`QueryRequestInternal` | 公共写法有采样、排序和文本，不是只有向量查询 |
| `lib/shard/src/query/mod.rs` | `ShardQueryRequest`、`ShardPrefetch`、`ShardQueryResponse`、`FusionInternal`、`MmrInternal` | 嵌套请求的字段、响应分组、融合和 MMR 参数 |
| `lib/shard/src/query/planned_query.rs` | `add`、`root_plan_with_prefetches`、`recurse_prefetches`、`leaf_source_from_scoring_query`、`MAX_PREFETCH_DEPTH` | 根与子树选择合并级别、平面工作项与筛选复制 |
| `lib/shard/src/query/validation.rs` | `validate_fusion`、`validate_weights_len`、`validate_weights_non_negative` | 构造时的递归检查 |
| `lib/collection/src/collection/query.rs` | `query`、`do_query_batch`、`merge_intermediate_results_from_shards`、`intermediates_to_final_list` | 分片结果转分组、最终融合、偏移裁剪 |
| `lib/collection/src/shards/local_shard/query.rs` | `do_planned_query`、`recurse_prefetch` | 从结果索引还原树并执行子计划 |

## 参考

- [Qdrant 查询接口参考](https://qdrant.tech/documentation/concepts/hybrid-queries/)：外部对照，看预取、融合与查询参数在公开 API 中怎样表达。
- [Qdrant 搜索接口参考](https://qdrant.tech/documentation/concepts/search/)：外部对照，看普通最近邻、过滤与其他搜索入口的命名。
- [预取两段](f63-prefetch-two-stage.md)：父子候选窗口的例子，可对照 `recurse_prefetches` 阅读。
- [RRF 与分布融合](f62-rrf-score-fusion.md)：解释为什么融合的输入是分组排名而不是已经相加的分数。
- [哈希环分片放置](f67-hashring-shard-placement.md)：查询要跨多个独立分片时，合并与去重的输入来自多个分片。

## 与主核 / AI 的关系

主核可借鉴的是**给组合查询一份保留来源的证据计划**，不只把入口收成一个函数。若要审计算法或向用户解释排序，至少需看见源顺序、合并器所在层、每层名额与过滤时机；若主核只记录最终名次，就无法区分粗召回不足和重排错误。Qdrant 这里给的也是结构与路径信息，不是为了给每条公式查询公开逐阶段调试日志。

对 AI 检索，统一请求适合表达文字、图片、稀疏关键词及各自的预取，把一次业务意图写成树。不能因此把抽象提升为“随心嵌套就总能得到更多”：增长率受递归深度、每层名额及过滤剪枝共同限制；需要在不同节点留出候选余量并测试结果变化。若 agent 要在线上调用并解释为什么某个文档落榜，关键不是多说一个融合公式，而是把“哪支确实提过此点、哪一层把它淘汰”作为可观察证据。
