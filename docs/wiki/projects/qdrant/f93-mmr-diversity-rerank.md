---
project: qdrant
feature: mmr-diversity-rerank
title: MMR 多样性重排：在已召回的候选中平衡查询相关性与差异
page_type: feature
schema_version: 2
refs:
  - path: lib/collection/src/operations/universal_query/collection_query.rs
    symbols: [NearestWithMmr, DEFAULT_MMR_LAMBDA]
  - path: lib/api/src/rest/schema.rs
    symbols: [Mmr, diversity, candidates_limit]
  - path: lib/collection/src/collection/mmr.rs
    symbols: [mmr_from_points_with_vector]
  - path: lib/shard/src/query/planned_query.rs
    symbols: [root_plan_with_prefetches, root_plan_without_prefetches, leaf_source_from_scoring_query]
  - path: lib/shard/src/query/mmr/mod.rs
    symbols: [mmr_from_points_with_vector, relevance_similarities, maximal_marginal_relevance]
  - path: lib/shard/src/query/mmr/lazy_matrix.rs
    symbols: [LazyMatrix, get_similarity, compute_similarity]
  - path: lib/collection/src/shards/local_shard/query.rs
    symbols: [mmr_rescore, fill_with_payload_or_vectors, recurse_prefetch]
  - path: lib/collection/src/collection/query.rs
    symbols: [intermediates_to_final_list, merge_intermediate_results_from_shards, intermediate_query_infos]
---

# MMR 多样性重排：不只问哪个最近，还问这次该换个角度

## 先讲个场景

一条技术文档要解释「如何启用内存映射」。用户提出的是抽象问题，检索库返回的第一条是总览，第二、第三条是几乎同一张总览的改写，另外两条才是具体操作和风险说明。想理解这个主题的人如果只读前几条，会以为答案只是把同一句话再说三遍；最需要的差异被埋在第三页以后。给向量加参数、提高召回宽度都不能从语义上解决这个偏好，因为那些相近结果本身就是相似度这一路评分的胜者。最大边际相关重排改变的是拿到一批候选之后的选择方式，像给挑选阅读材料的人加上一句：如果最近一份已经选过，下一份不只是要贴近提问，还要尽量别重复已有材料。在 Qdrant 里它叫 MMR，由查询里的 `NearestWithMmr`、`Mmr` 参数、查询计划和切片外的选择器共同实现。这里的多样性主要发生在候选向量之间，不是展开全文后做的句子去重，也不是把两个库的结果交叉排列。

## 一句话职责

MMR 先用指定向量与查询做一次近邻召回，取一个有宽度的候选池，再按原分及候选之间的相似度顺序选出有限条结果。实现里的 `mmr_from_points_with_vector` 是同步选择函数：合并输入中的点、补足所需向量、算相关性和候选间比较、返回选中的原记录。它不是第二个向量索引，不改变存储中的原始向量或 payload，也不会保证最终每条结果的 `score` 是最大化 MMR 目标得到的那个数值。请求侧叫多样性，规划与选点侧常用 `lambda`；两套名字及默认值由计划层显式换算。

## 机制是什么

### 先做好两层检索，再作一次选择

按当前代码，顶层 MMR 的默认召回使用 `ScoringQuery::Mmr` 携带的查询向量与 `using` 对应的命名向量。没有前置查询时，叶子把 MMR 展开为普通 `QueryEnum::Nearest` 检索，宽度是 `candidates_limit`。有前置查询时，`root_plan_with_prefetches` 先让上层来源召回，再在 `shard_level` 用真实查询分对候选做禁止新增来源的重评分，条数同样取 `candidates_limit`。最后的 MMR 放在集合层的 `collection_level`，因为“上一步选了什么”是跨候选的关系，不是一个点能单独决定的分数。读者可以把它理解成：先知道谁在附近，再共同决定第一页。

### 首次取相关冠军，后续才计算边际价值

`maximal_marginal_relevance` 保存 `selected_indices` 与 `remaining_indices`。第一选直接比较查询相似度，找到最高的一项，不先把它惩罚成较低分。直到已选集非空，才会对还剩下的候选计算 `lambda * relevance_score - (1.0 - lambda) * max_similarity_to_selected`。某一候选对每个已选点都有相似度，惩罚取其中最大者。这样是尽量避开与任何已选条目最相似的那一份，并非拿全部已选相似度相加再减掉；已选条目多但各自相似度低时，不因数量就必然被重罚。每次只固定当前最好的待选者，再为下一轮重新比较剩余候选。

### 原始分数还是返回分数

选择表达式与输出的分数不是同一概念。选点循环算出的是临时的 `mmr_score`，但最后用 `candidates[idx].clone()`，不把临时值写回记录。源码明确优先保留已经后处理的原始查询分数，既能表达原先的相似程度，也方便在分片或后续阶段比较同一查询。最终列表的顺序是选点历史，不是按这些原始分再次降序。因此可以看到分高的结果落在分低结果之后；那是在交换推荐阅读顺序，并没有说内容不再相关。

### 多样性偏好的是相对差异，不是正交证书

这是对一组已见候选的重选，某个近重复是否被保留取决于已选点、评分和候选池。若相关性第一项只有自己孤立，后续不必每项都与它截然不同；如果有两个都可接受且几乎同向的胜者，另一个才可能遭惩罚。反过来，已选集合、查询和召回设置共同决定这轮是否拿出不同方向的材料。λ 控权重，不承诺最终几项互相正交，也不计算每点相对全体库的新奇程度。多向量在这个实现中仍经临时存储的配置与打分器处理，不是把每条多向量直接展平。

## 数据结构长什么样

请求侧的 `NearestWithMmr<T>` 装 `nearest` 与 `mmr`；收藏这个包装的 `Mmr` 仅含 `diversity: Option<f32>` 与 `candidates_limit: Option<usize>`。REST 文档说明多样性在零到一，未给时默认半个，候选宽度限幅至 `16_384` 且缺省随请求 `limit`。转为内部 `ScoringQuery::Mmr(MmrInternal)` 时，`vector` 已变成解析后的向量输入，`using` 是命名向量的名字，`lambda` 以 `OrderedFloat<f32>` 保存，而多样性 `x` 被反转为 `1.0 - x`，缺失则用 `DEFAULT_MMR_LAMBDA`；内部 `candidates_limit` 是必须带上的数值，转换时补为这次的查询宽度。注意 REST 说明中面向用户的 diversity 越大越重视差异，而选点源码的 λ 越大越重相关性，两个幂等对象不是同义字段的复制。

集合层取出某个命名向量的距离及可选多向量配置，交给搜索运行时的阻塞任务。主选点函数拿到携带向量的 `ScoredPoint` 序列，先按点标识 `unique_by` 再拆成 `vectors` 与 `candidates` 两份并行数组，下标始终指向同一条记录；没有命名向量的候选直接丢弃。临时向量存储只有候选向量与距离配置，里面的整数偏移是本轮清洗后的候选坐标，不是全库点编号。`query_similarities` 是每条候选对查询的一列分数。`LazyMatrix` 则保存每个候选作为一个查询出来构造的 `RawScorer`，以及全 `None` 开始的 `Vec<Vec<Option<ScoreType>>>` 槽位表；有请求才写对应槽，取用时 `get_similarity` 先查这个表，由 `compute_similarity` 调一个 scorer 给另一个候选打分。表里存的是实际查询产生的结果，未使用的槽并不预先算，也不能代表全局底数。列表行宽提前分配，算法并未承诺只算三角半矩阵。

交互余下的工作集是：已选索引记录，待选的有序集合，相关分列，缓存中已算过的两两相似度。得分临时量不穿越到下一轮存储；返回记录已经失去临时相似度矩阵的生命周期；它们不会被作为额外字段发给客户端。这个布局也解释了为什么选择不是重新跑一次带多样性约束的图搜索。数组分配在实际选择前完成，两个表有不同职责：相关分只对应候选对查询，缓存器还持有点对点比较的工具；它们都依附这次执行，而不是挂在段对象上供其他查询共享。若把名字对视成持久化的相似边，会误以为缓存能参与下一次库内导航，但函数退出后它就不存在。

## 怎么实现的

### 候选之外的 I/O，不等同于候选选择

`LocalShard::query` 先通过计划取得需要执行的搜索与检索工作，再运行根计划；`root_plan_without_prefetches` 给 MMR 标出集合级重评分，叶子搜索请求只要求候选及选择用的负载选项，整根结果的向量读取另在外面补。带前置查询时，`recurse_prefetch` 先展开来源，按 `RescoreStages` 决定是否在本片重评分。它接收的是已产生的候选集，不替底层临时构造额外的一页近邻。真正执行 MMR 阶段是 `LocalShard::rescore` 中对应 `ScoringQuery::Mmr` 的 `mmr_rescore`，它从来源取得点序列后要拿到本轮向量。

`mmr_rescore` 调 `fill_with_payload_or_vectors`，第一个选项关闭负载读取，第二个只请求 `mmr.using`。实现会调用 `SegmentsSearcher::retrieve`，用可见性策略 `VisibleOnly` 获得记录，把命中朋友的向量与负载重新挂回结果，同时在读取之前有搜索、此间被删或延后不可见的点会被过滤；这不是把所有原先报过的命中永久当作有效。之后扣去此前开销，将剩余时间交给选择器。选完把每条 `vector` 置空，因为根查询已经知道用户要求返回哪些向量，不把为了重排临时带出的那一路错误暴露成响应的一部分。若请求本来就要同一路，后续按正常输出规则再读取。

### 传入选点器之前先洗清候选身份

`mmr_from_points_with_vector` 的核心在 `lib/shard/src/query/mmr/mod.rs`。它预期候选已带向量，注释与代码共同说明若缺 `using` 指定的向量就过滤该条。读取 `p.vector` 后取对应命名向量并复制出来，引用同名向量还没来得及选择就丢弃了；`ScoredPoint` 本体留在另一数组。通过 `unique_by` 只看外部点标识消重，这避免同一外键在合并来源里以多个版本进入贪心选择，却也说明去重发生在那一步，不能假设所有输出字段都逐字属于最后选中的副本。

如果过滤完毕后为空，就直接返回空列表。仅有一个候选时也不创建临时存储和求矩阵，保留这条记录原来的分，因为候选之间没有选择可比。有多条时 `create_volatile_storage` 用第一条向量的种类决定临时存储，它处理 `Dense`、`MultiDense` 或 `Sparse`；多向量存储需要提前提供 `multi_vector_config`，缺失直接报错。之后将每个候选依其新下标插入，不把原来的 segment offset 用作这个临时表的行。临时存储借给相关分计算与缓存器，生命周期结束就回收，不发生段级索引写入或索引持久化。

### 相关分是这一批相对于同一个查询的分数

`relevance_similarities` 用 `QueryVector::Nearest(query_vector)` 建立在临时存储上的 `new_raw_scorer`，取零到总候选数的内部偏移列表，再调 `score_points` 写满 `similarities`。它借重原来的稀疏、稠密及多向量打分路径，不另造一个点积函数。因而多向量配置、度量及后处理仍参与相关分，读图不要假想成一个不含归一化的裸点积。此函数并不直接回传原先那次搜索的通用 `ScoredPoint.score`：MMR 的相关分列要单独面对用 `mmr.vector` 对每个实际候选重新打分的事实。未进临时存储的点自然不得对这些位置借分。缓存里的比较同样经过 `new_raw_scorer`，不要因为外层公式看起来只有乘减，就把它简化成没有度量处理的泛用余弦矩阵；多向量配置仍影响相应的查询与文档向量对如何比较。

### 两两相似度在需要时才计算

`similarity_matrix` 将候选向量移入 `LazyMatrix::new`，初始化所有方格的 `None`，并为每一条向量预先创建查询方向为 `Nearest(vector)` 的一个原始打分器。打分器排在和临时存储相同的位置上，所以 `compute_similarity(i, j)` 可以使用 `scorers[i].score_point(j)`。首次读某对时先从格子判断，`None` 经过真实计算后再写 `Some(similarity)`，以后直接读；这里的索引是候选坐标，不需要找外部 ID。`.get_similarity()` 需要可变引用正对应缓存需要写入，遍历当前待选列表时要把它逐次交给这层。

注释将矩阵称作对称缓存，但代码的查询是 `matrix[i][j]`，填完规范顺序的一个方向并没有代填 `matrix[j][i]`；两个方向若都被查看仍可能分别求值。它优化的是反复查同一对而不是建立一个算完所有对的稠密表，来源注释也把这点称作效率上的取舍。不要把这套缓存讲成全量建图、预训练或通用内存压缩。分配表行数取决于全部被保留的候选，而真正的计算按选点进程逐步发出。

### 第一选不惩罚，后面按最大已选相似度重选

选点循环在 `selected_indices.len() < limit` 且待选非空时继续，选用 `IndexSet<usize, ahash::RandomState>` 以成员测试和移出。第一选的 `max_by_key` 以 `OrderedFloat(query_similarities[*candidate_idx])` 比较；此后对每个剩余索引先取它的 `relevance_score`，再在已选索引上调用缓存的 `get_similarity`，取最大数。没有互比结果可用时源码 `.unwrap_or(0.0)` 只作为空迭代兜底，第一选后的循环原则上已有至少一个可比较的已选点。分数用 `OrderedFloat` 比较，最后从待选 `swap_remove` 所选，再压入已选；这只改变运行容器中的顺序，并不影响每份候选数据原本对向量的下标对应。

此过程输出最多 `limit` 个候选，少于它而候选用完则停止。没有额外的最短距离要求、绝对多样性阈值，或要求候选对数增长到某值才触发一轮。若首轮已有某点独占最高相关分，之后用新 MMR 值找最合意者；首轮以外 λ 才进入实际加权。λ=0 时正在比较的余项里，已选相似度最大的那一项尽量小者会取胜；只有当候选之间的比较值确实与近邻排序相同时，才能把这句话换成“选与已选点最不相近者”。如果度量或输入让相似数值有正有负，惩罚的大小与顺序需要按实际分域理解，公式本身未替你取负或归一化。

### 提前选出的原分仍回到合并路径

`maximal_marginal_relevance` 退出后直接按 `selected_indices` 的次序映射回 `candidates[idx].clone()`。源码在注释里解释这个选择：如果它在集合级就被计算，原查询分能直接交给用户；如果先在某分片算出，则需要把它和别片得到的原始分合并比较，MMR 分对另一组已选候选没有共同比较基础。这段判断不等于今天每一步接口都按该优化运行；追踪当前默认 `RootPlan`，顶层请求配置了集合级的 MMR，局部片做的是重评分阶段的向量准备。最终返回保留原分，也应该与这一设计区分。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="qdrant-mmr-greedy-selection" data-kind="step-machine" data-title="MMR：选完一个点，再比较下一轮"></figure>

设想四条已带向量的候选 A、B、C、D。查询分依次为 0.90、0.88、0.85、0.72；A 与 B 很近，C 相关略低但方向不同，D 相关性最低。取 λ=0.6，页面给的示意在两两比较中让 A 与 B、C、D 的数值分别是 0.20、0.82、0.90，又令 C 对 D 的比较提供较高的已选惩罚。这组小数是理解过程的数字示例，不是对向量坐标或数据库性能的实际测量。可以逐步看到，临时存储保留的是同一组点及其向量；第一次按查询分选 A，第二轮对 B、C、D 形成 MMR 匹配分，惩罚 B 自己的近邻重复，C 的「没看过」收入选结果；第三轮 A 与 C 都已成为已选者，不能遗忘旧选集，而把新点只与 C 比较。未入选的 D 还留在候选列表，如果有更宽的目标则继续比较。

当所有条目选满，片内重评选出的记录随后把 `vector` 置空，根层按请求既定的输出选项再补；一个点的版本、负载等其他字段仍按输出语义处理。若执行的是集合级汇总路径，`intermediates_to_final_list` 则按输出的 `WithVector` 选择决定清掉全部、全部留下，或只去掉不是用户要求且等于 `mmr.using` 的临时向量。中间选择的条数也不等于根页的条数：集合级会先把 `limit` 与 `offset` 加到 `mmr_limit`，分层取出完整轮廓后才跳过前面、截成最终一页。选择内部的 MMR 临时分不会写到 `ScoredPoint.score`；所以一次执行完后，不能通过分数的升降反推刚才的 MMR 项是多少。排序可见，内部临时分摊与缓存释放在结果里不可见。算法不会替前三名保留原分排序，也不会把低于它们的第几名因为原始分反序就改回定义。图中 A、C、D 之间的比较只用来选，取回的是原记录。若请求只要求得分点而不要求向量，可能没有额外向量随回包出现；这不代表构造矩阵时没有向量。数据变化主要是重选活记录并重新装订请求的输出，不是把点搬去别的段，也不会改写数据库索引。

## 关键取舍

<figure class="wiki-viz" data-viz="qdrant-mmr-lambda-curves" data-kind="curve-plot" data-title="λ 响应曲线：示意图中的权衡线段"></figure>

第一是候选宽度与选择成本分开。候选越多，临时存储、候选查询分和治疗过的比较槽就可能增加，函数构建每项对比时创建查询方向的打分器也需要准备成本。因此源码在 REST 用 `16_384` 给人工上限，把重排范围塞进有限成本，而不是自信说它只是返回几十个点的线性函数。若候选窗口只比 `limit` 多一点，可能没机会把需要的方向纳入；盲目调得很大则把后者真正变成昂贵计算。这个上限和最终数量不是一回事：最终给一个小页，候选数仍可能大得多。

第二是先抓原相关度与给差异留名额之间的偏置。第一项总由原相关分决定，不能从一开始让一个最不像其他一切的点夺冠；它的初衷在每个受限页面仍保留最直接的回答。后续只比较它紧邻已选者的最大相似度，是实现简洁、强调一对重复的代价；并不是全局聚类最优分配。要求覆盖多个类别，最好确认前置查询本身已取到多个类别的点，否则后处理不能从看不见的区域中补出材料。

第三是保留原始分与可理解性。MMR 临时分依赖选点到此时的历史；把它换成返回分会让不同分片、不同并行批次或不同已选点集的数字不可比。源码宁可输出更朴素的查询原分，同时把 test 的题目与回包分开。若调用方进一步下行到一个重评分公式，读取原始分时要明确它不已经换算成 MMR 分；再叠加新权重须考虑这一点。

## 边界与常见误解

<figure class="wiki-viz" data-viz="qdrant-mmr-topk-diversity-diff" data-kind="state-diff" data-title="Top-K 与 MMR：原分数榜不必是最终名单"></figure>

- **多样性说的是有限候选的相对关系。** MMR 不是无偏的全库发现，也不是把近邻搜索改为另一颗索引；前置检索看不到的方向无法进结果。能容忍更多候选，不等于更全面地测遍所有类别。它只减少已选者的重复对，不能把它讲成保证每项两两不相关的聚类选样。
- **API 的 `diversity` 不能直接对照函数 `lambda` 的方向。** REST 说值大更重差异，转换源码却用 `1.0 - x` 形成内部 λ。调整 `diversity` 越大并不等于增大 λ；写槽位取舍或图轴时两者要标明。内部构造的缺省路径用常量半个，而 REST 缺省也是半个，在两端碰巧同为半个，转换方向仍需按公式走。
- **MMR 分数只用来选，不改返回原分。** 输出按入选历史定序，`score` 仍保留查询原分。不能把第几名的原分升序或降序解释成新的 MMR 函数值，也不能靠原分上升否证明多样性有效。候选里缺少指定向量会被跳过，只有一个候选时无需惩罚且直接返回；候选数为零时返回空集，不是宕机。
- **示意图不能当实际度量或性能证词。** 正文的余弦示意、0.6 加权和排序是手算机制示例。欧氏这类分数下降的度量仍按实际原始分处理；不要替它隐式改号，先确定这个度量下代码如何做后处理和比较。没有可靠测量前也不应由曲线推出最终库的选择频率或节省的时延。
- **MMR 与融合、Rerank 模型是不同责任。** 融合把多样性不相关来源的排序合成，公式能对字段重新打分，MMR 则依据向量关系重排已召回集。它不依赖大模型，又保持方向多样性；这也不意味着结果可作为训练或完整阅读的保证。
- **源码落点不是本页强行宣称的替补仓库。** 多样性入口也在 `lib/collection/src/collection/mmr.rs`，但真正的循环在 `lib/shard/src/query/mmr/mod.rs`；数组临时存储和分数缓存都在该 shard 模块。不要只据 Collection 的导出函数就误以为循环按批写入持久化存储，或将它说成连接层的异步工作线程算法。

## 源码落点

先读 `lib/collection/src/operations/universal_query/collection_query.rs` 中 `NearestWithMmr` 到内部 `MmrInternal` 的换算，以及 `lib/api/src/rest/schema.rs` 的 `Mmr` 请求范围；`lib/collection/src/collection/mmr.rs` 负责向搜索运行时移交。`lib/shard/src/query/planned_query.rs` 解释无前置与有前置如何直达或重评分候选，`lib/collection/src/shards/local_shard/query.rs` 的 `recurse_prefetch`、`mmr_rescore` 展示向量读取和结果归途。循环、相关分与矩阵都在 `lib/shard/src/query/mmr/mod.rs` 与同目录的 `lazy_matrix.rs`；分片归并与带去重的最终选择在 `lib/collection/src/collection/query.rs` 的 `intermediates_to_final_list`、`merge_intermediate_results_from_shards`。若排查片间一致性，入口是 `intermediate_query_infos` 与 `candidates_limit`，不要在最终分页后才发现上限不足。

## 参考

- [Qdrant 查询文档](https://qdrant.tech/documentation/concepts/hybrid-queries/)：用于对照多样性偏好与调用方式的公开说明；源码版本与具体默认或计划分支以上面的代码为准。
- [最大边际相关性原始论文 DOI](https://doi.org/10.1145/290941.291025)：Carbonell 和 Goldstein 的 MMR 方法背景。这里的实现以 Qdrant 当前调用分支、临时存储、相似度缓存及返回字段为准，不把论文的最优性语言搬到这个有限贪心实现上。
- 本页三个交互图均离线自包含。步骤的公式及返回值注释追踪到本页列出符号，数值是明确标注的构造示例。可视化检查只比较图的可见呈现，不执行索引用例，不是基准评测。

## 与主核 / AI 的关系

对检索增强生成，重复上下文会占掉模型有限注意力，却不带来另一个来源的约束；MMR 能先在给模型的引用切片里奖励差异，代价是牺牲一部分排首位的直接相关度。适合查询问题需要几个不同证据来源、并且召回有足够方向候选的场景；如果每一条证据必须直接对应同一句话，答案并不需要一趟把重复替换为远一点的资料。服务端 MMR 在向量空间上选择，可由模型再作语义去重与资料可信度判断，两层不能混为一谈。主核则可以借鉴它把临时索引、最大边际选点及不可变原记录分开：重排只是读取时的视图，原对象的版本与内容不由多样性偏好改变。评测时报告页面中实际不同来源或主题覆盖，而不只看最后一次原始得分高低。
