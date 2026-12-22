---
project: qdrant
feature: recommend-discover-context
title: Recommend、Discover、Context：同一 QueryEnum 下的三种参照与打分
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/vector_storage/query/reco_query.rs
    symbols: [RecoQuery, RecoBestScoreQuery, RecoSumScoresQuery, avg_vector_for_recommendation, avg_vectors, merge_positive_and_negative_avg]
  - path: lib/segment/src/vector_storage/query/discover_query.rs
    symbols: [DiscoverQuery, ContextPair, rank_by, score_by, context_ranking, score_better]
  - path: lib/segment/src/vector_storage/query/context_query.rs
    symbols: [ContextQuery, ContextPair, loss_by, score_by]
  - path: lib/segment/src/vector_storage/query_scorer/custom_query_scorer.rs
    symbols: [CustomQueryScorer, score, score_stored_batch]
  - path: lib/collection/src/operations/universal_query/collection_query.rs
    symbols: [Query, VectorQuery, into_scoring_query]
  - path: lib/shard/src/query/query_enum.rs
    symbols: [QueryEnum, is_distance_scored, score_order, search_cost]
  - path: lib/collection/src/discovery.rs
    symbols: [discover_into_core_search, discover]
  - path: lib/common/common/src/math.rs
    symbols: [fast_sigmoid, scaled_fast_sigmoid]
---

# 推荐不是发现：三种参照怎样变成候选的分数

## 先讲个场景

用户从影单里给了几部喜欢和不喜欢的电影。系统可以从这些评分里算出一类方向，也可以每个候选都跟正例、负例比较。用户还愿意给一个「想靠近这片、同时离那种类型远一点」的二元取舍，或者直接指定一部目标参考。术语相近，但如果只看接口都叫 `query`，就很容易把「有喜欢的样本」当成「有目标」，或把多个负例拼成同一组硬约束。Qdrant 的 `QueryEnum` 将这些情况分开；有的在进入段前被化成一个向量，有的在候选预览时仍保留全部参照。这里解释的是一次查询的计分语义，不是训练一个推荐模型，也不是自动多轮迭代采样。若目标没写清，算法仍会给出一个相对名次，因此阅读时要先问：用户提供的是若干相似物、一个参照点，还是要同时靠近与避开的两边。正负例只是同一种输入外观，其角色取决于 `strategy` 或是否存在 `target`；它们与过滤条件、最终阈值，以及之后是否融合到另一路，都是不同层的选择。

## 一句话职责

`RecoQuery` 收集正负例，提供平均向量、最佳分、求和分三种推荐算法；`DiscoverQuery` 把 `target` 与多对 `ContextPair` 合并成单个排序分数；`ContextQuery` 只保留成对参照，也对每对计算连续损失并相加。三者可共享检索流程和底层相似度，但不能共享全部含义。

## 机制是什么

### 样本是用来构造目标或定义比较，不是两个近义词

推荐的正例可以多，负例可少可空；算法默认 `AverageVector` 是先用样本造一个新查询向量再走最近邻。`BestScore` 和 `SumScores` 则保留参照，用候选与每个参照的相似度合成分数。三步转换里，默认路线产生 `QueryEnum::Nearest`，另两种才产生推荐的专属枚举项。因此看到公开的 `Recommend` 不代表段必然执行一个叫推荐的手机评分函数。

### 发现同时有目标和上下文，得分未必是一次离目标最近

发现查询的 `DiscoverQuery` 是 `target` 加 `pairs`。每对上下文对候选先比「像正例还是像负例」，多对投出净方向；目标相似度则连续地加入分数。其测试明确展示：目标分很高、上下文不利，仍可能比某个固定分数更差。方向与目标被分开表示，不能画成候选直接朝一个目标点做多轮近邻爬坡。

### 上下文没有独立的目标字段

`ContextQuery.pairs` 里每对都有正负两项，但没有 `target`。它和各对的 `ContextPair` 共用类型，评分却不是发现里的偏序指示，而是 `loss_by` 的连续损失求和。没有目标项可用时，就不能把某个正例偷偷当作 target；选同一份正负例，发现和上下文回答的仍是两个问题。

### 同一族可以共用索引，分数不能共用排序方向

`QueryEnum::is_distance_scored` 仅对 `Nearest` 为真。其他项无论原来的向量用什么度量，`score_order` 都按 `Order::LargeBetter` 解释。原因是自定义分数字段经规则变成越大越好；不能令所有点排序面对的都是原始余距离或内积。

## 数据结构长什么样

`RecoQuery<T>` 只有 `positives: Vec<T>` 和 `negatives: Vec<T>`；`RecoBestScoreQuery<T>`、`RecoSumScoresQuery<T>` 都是包装这一个结构，各自实现 `Query<T>::score_by`。`avg_vector_for_recommendation` 另外接收正例迭代器与带 `peekable` 的负例迭代器；没有负例，结果是 `avg_positive`，存在负例，则经 `merge_positive_and_negative_avg` 生成 `avg_pos + avg_pos - avg_neg`。混合向量种类或空正例被拒绝；稠密合并时还检查两个均值向量长度相同。源文件的推荐分数是按候选与参照的相似度重算，不应把每个样本视为额外存储槽。

`DiscoverQuery<T>` 具备一个 `target: T` 和 `pairs: Vec<ContextPair<T>>`，纯上下文则只有 `pairs`。`ContextPair<T>` 只存 `positive` 与 `negative`，共有数据不决定算法：调查发现时它负责投票，换入 `ContextQuery` 时它参与损失，应由父查询决定怎样解释这对数据。发现先计算每对偏侧的 `rank_by`，从 0 起把结果为 1、0 或 -1 的整数票相加，另外用 `scaled_fast_sigmoid` 变换目标相似度；因此整数部分与目标的小数留量能在读数中分开思考。它并非先取所有目标与上下文分数的简单平均，所有候选共用同一组参照，但每对哪个样本胜出、目标占多少原因，不写回参照向量。上下文损失中的截断、快速权衡和不熟悉的距离值，也都限制得见的具体分数。

`ContextQuery<T>` 保存 `pairs: Vec<ContextPair<T>>`，两者在发现与上下文之间复用同一个数据表示，但评分各在一套查询类型上；发现先迭代 `target`，再接各对的正负向量，纯上下文只迭代这些对，均通过 `flat_iter` 暴露给调用方。独立的目标与成对的偏侧值并列时，不能只看 `ContextPair` 的名字。`ContextPair::loss_by` 接受会回算候选对任一向量相似度的闭包，先求 `positive - negative - MARGIN`，与阈值比较并截到不大于 0，再交给 `fast_sigmoid`。`MARGIN` 是 `EPSILON`，残差落在某个零损失平台上的候选不会因微小正差继续获益。两种上下文打分都与集合检索 `filter` 是不同层：前者是决定范围内的顺序，后者决定候选能否进入。

`FastSigmoid` 不是指数型 sigmoid，而是 `x / (1 + |x|)` 的有界快速替代；`scaled_fast_sigmoid` 再做 `0.5 * (fast_sigmoid(x) + 1.0)`。上下文损失在残差已经非正时还能更小，整体通常为负或接近零；目标分量有界为正。这个数值约定解释了为什么 `Context` 与 `Discover` 的原始输出不能按最近邻的距离容忍度原样比较，更不能把段输出的这些值拿去猜测某种欧氏距离。

## 怎么实现的

### 推荐的第一步可能是求均值成一条最近邻
<figure class="wiki-viz" data-viz="qdrant-explore-reference-score-diff" data-kind="state-diff" data-title="同参照的三种推荐策略：最大、全和、均值构造分别读取什么"></figure>

`VectorQuery::into_scoring_query` 对 `RecommendAverageVector` 调用 `avg_vector_for_recommendation`，结果包成 `QueryEnum::Nearest`。只有正例时可看作正例均值；有负例时，稠密与稀疏分支按统一坐标做 `pos + pos - neg`，并不保证产生的向量有单位长度、落进数据凸包或被重新归一化。`merge_positive_and_negative_avg` 的多向量分支则把正侧多向量与负值化后的负侧多向量拼接。如此构造的是用于后续相似度查询的输入，不等价于在归一化数据上对所有参照计算平均余弦。

### `BestScore` 用两个最大值，再选占优的一侧

`RecoBestScoreQuery::score_by` 分别遍历正、负例，以 `total_cmp` 更新最大相似度，初始值为 `NEG_INFINITY`。两边分别保留的是最像该侧参照的那一次相似度，而不是它们对应的参照编号；实际打分需要的是极值。两边的最大值都比完，只有当正侧更大时返回 `scaled_fast_sigmoid(max_positive)`，否则返回 `-scaled_fast_sigmoid(max_negative)`。负侧占优的负号属于打分定义，并非由相似度较低自动决定；同一侧中的其他样本不求和，均只通过拥有最大值的那个样本影响结果。实际应用应检查空集合在这个极值算法中的差别，不把这类边界统称为“零个负例不影响”。还要把内部极值与标度后的返回分数分开，不能把测试中的原始相似度直接当作接口返回数。

### `SumScores` 求和所有参照，再相减

`RecoSumScoresQuery::score_by` 对正例的相似度逐个累入 `positive_score`，负例另累入 `negative_score`，最终返回二者之差。与最大值算法相对，每个样本都有权重，不同样本数目改变启发程度。该函数也没有在返回前施加 sigmoid；大或小的原始距离值变化会直接进入最终差额，阈值应以这个实现所给的分项规定设置。

### 发现组合按「上下文方向 + 目标相似度」叠分
<figure class="wiki-viz" data-viz="qdrant-explore-discover-target-trace" data-kind="trace-path" data-title="发现计分的五步：方向票与目标分怎样汇合"></figure>

`DiscoverQuery::rank_by` 遍历各对而不先求各对平均，一对中哪个参照更接近只投票、不给出票的强度。`DiscoverQuery::score_by` 返回 `rank as ScoreType + sigmoid_similarity`。只要目标使用的打分函数不同，目标的细微优势也可越过整数票的边界；若先让上下文投出更大净方向，仅靠目标很难把这种净方向逆序。分段含义由 `discover_query.rs` 的 `context_ranking` 与 `score_better` 示例支持：净 0 未必代表同样靠目标，目标分也不可替代上下文投票。

### 纯上下文按每对残差累积连续损失

`ContextQuery::score_by` 遍历 `pairs`，对每对调用 `loss_by` 后 Accumulate；奖励的是该候选离正例较近而非只是“不负分”。`loss_by` 用 `min(difference, 0.0)` 截断，因此正例好过负例足够多时不会再加正奖励，超出截断线的改善也不会继续进入这一对损失。多对可互相抵消部分损失，不能解释成全部对都同时严格满足，或解释成 LOS 已经穷尽所有候选空间后再排序。

### `CustomQueryScorer` 把打分闭包接到候选上

下一步先假设参照已经是向量：均值路线只需传一份实际查询向量给图搜索；最佳分和求和则从查询闭包开始，每遇一个候选就保留参照并求多个相似度。`CustomQueryScorer::new` 调用 `transform`，把内存中的 `DenseVector` 参照转成存储元素所用的类型；上下文的成对值和推荐打包的正负例适配同一类接口。`score(&self, against)` 把候选向量传入 `against` 参数，再调用 `query.score_by` 让闭包统一算出该候选一个分数；批量函数 `score_stored_batch` 只为这些候选写入相应槽位。这样共享的是密集存储及批量接口，而不是强迫所有多参照查询退回单向量。上下文和发现用各自的评分结构，不能从共享 `ContextPair` 类型反推二者计算公式相同。这里的变换只换元素表示，参照配对、目标与不同侧的正负角色不会在进入评分器时被合并。

### 策略选择在转换时，统计方向在合成前
<figure class="wiki-viz" data-viz="qdrant-explore-input-reference-matrix" data-kind="matrix-grid" data-title="三类查询的参照物矩阵：样本、成对偏好、独立目标不能互相替代"></figure>

`collection_query.rs` 中，段内仍需参照的推荐、发现和上下文在 `into_scoring_query` 分别装进 `QueryEnum::RecommendBestScore`、`RecommendSumScores`、`Discover` 与 `Context`；推荐的均值路线进入 `Nearest`。传统发现入口 `discover_into_core_search` 然后决定分支：有 target 才构造 `Discover`，没有 target 时构造 `Context`。该入口会排除当前查询集合中的参照点编号，但对不同 lookup collection 的参照不自动按同样方式排除。这是旧入口的分派逻辑，不应不加说明当成分片或名称已有 `context` 的所有请求都会自动过滤。

## 一次操作里数据怎么变

给一个产品候选 A 分别计算：查询选用的向量度量整理成相似度后，正例分值 0.8、负例 0.2；第二对正例 0.3、负例 0.7，目标分 0.9。发现先得两对投票 +1 与 -1，净方向 0；再把目标经 `scaled_fast_sigmoid` 代入，结果在整数 0 与 1 之间。候选 B 在第二对仍偏正例，则两票同向，所以次序主要由净方向决定，目标值微调不会自动压过整张投票。

同样两对送给 `ContextQuery`，A 每对先取正减负，再各自按 `fast_sigmoid` 取损失；这个计算不再加目标分，也不会因为净票抵消就令总损失归零，除非每对本身就恰处阈值。换 A 的配置但令它每对都很靠正例，两段损失都截到零，再多靠近也不会到正的奖励。送给 `RecoBestScoreQuery`，算法在不同一侧选各自最大值，令 `max_pos=0.8`、`max_neg=0.7` 与同为 0.7 的多个负例是同一决策；`RecoSumScoresQuery` 则真把这些负值的和从正值中减去。查回候选 B 后，A、B 是在同一个参照集合下比较分数；若显式改变策略，它就是换了目标函数，而不应期待仅切换接口名便能保持相同名次。

再让推荐改用默认均值路线：查询侧先把各正例平均、有负例再减去其均值，最终只向段登记一个 `Nearest`。这里可追踪的是参照变成实际检索输入，外部看到的结果仍是按最近邻处理的得分。下游若需要把这次推荐与另一条文本检索融合，会接到新产生的最近邻得分，而不是把每个正负例的相似度当成另一个可融合来源。上述换成纯上下文或融合属于不同请求，不应在读取某个 `score_by` 函数时一并假定发生。

再假设这些参照被存成另一种数值类型，自定义评分器会依 `transform` 换表示，但配对的数量与角色仍留在结构里。一个候选没必要重跑多个无关的搜索计划；变化的只是它在同一份参照表上的分数，再把这些分数交给查询结果集合。缓存了候选向量的一批候选可仍按当前查询策略重新打分，这是重新读计算，与轮次间学习用户的偏好无关。

## 关键取舍

**计算量与输入数**：`QueryEnum::search_cost` 对 `Nearest` 用一个查询向量，对其余枚举项累计 `flat_iter` 的相似度成本；发现包括目标，上下文是各对中的正负例，推荐包括两类样本。`search_cost` 另使用向量的 `similarity_cost`，稠密、稀疏和多向量各有成本口径，因此它只是查询的比较工作量估计。少一次参照比对通常意味着先摊进单个向量；是否省下整体代价还取决于构建向量与索引搜索。这里是相对成本，不是时延预算或内存保留承诺。

**召回与语义**：平均向量给出简洁目标，但不能单独区分构成相反取向的正负例；逐参照计算保留偏好边界，增加单次候选的相似度工作。有目标与约束同时存在时，发现保留两段贡献；上下文处理多对时保留平滑的侧向证据。这是三种不同的归纳偏好，没有哪一个能从输入名称自动修出真正的用户目标。

**数值可读性与尺度**：用有界 sigmoid 替代指数能少一个昂贵函数调用；分数仍然依赖底层相似度，不是无单位的概率。`SumScores` 保留原始差额而 `BestScore` 取有界值，名为推荐的字段可能与数据库阈值或其它路分数的标度不同。

## 边界与常见误解

**不是多轮对话算法。** 先看多个 `ContextPair` 不自动成为多轮搜索。`DiscoverQuery::score_by` 只对当前候选计算一次 `rank_by` 与目标分量

**不是发现和上下文同义。** 两者都有正负成对，但发现有 `target`，纯上下文没有；发现的方向票是整数，上下文每对的损失是连续截断的。传统 `discover_into_core_search` 在缺 target 时会改用 `ContextQuery`，这是接口转换，不是 `QueryEnum::Discover` 在段里缺目标仍照常工作。

**不是默认推荐一定对每个参照打分。** `RecommendStrategy::AverageVector` 是默认值，但流程里转成 `Nearest`。`BestScore` 和 `SumScores` 才是保留多个参照的自定义评分。后者的定义是正相似度之和减负相似度之和，不把负相似度先取绝对值再相加；前者两边各取最大后再决定正负号。

**不是把成对约束当作过滤器。** `ContextPair` 不强制候选落入某个阈值所允许的半空间，其特征是投票、连续损失和合入分数。`filter` 才决定什么点可进入候选，`score_threshold` 应用于该查询的分数口径；它们都不能被当作对原始欧氏距离使用。多例、空例、重复查询点、参照排除和阈值还需以具体接口校验与执行顺序为准。

## 源码落点

| 位置 | 关键源码 | 看什么 |
|---|---|---|
| `lib/collection/src/operations/universal_query/collection_query.rs` | `Query`、`VectorQuery`、`into_scoring_query` | 公共查询先转内部变体，推荐默认路线转最近邻 |
| `lib/segment/src/vector_storage/query/reco_query.rs` | `avg_vector_for_recommendation`、`RecoBestScoreQuery::score_by`、`RecoSumScoresQuery::score_by` | 均值构造、最佳分、全和之差 |
| `lib/segment/src/vector_storage/query/discover_query.rs` | `DiscoverQuery::rank_by`、`DiscoverQuery::score_by` | 上下文票与目标连续分 |
| `lib/segment/src/vector_storage/query/context_query.rs` | `ContextPair::loss_by`、`ContextQuery::score_by` | 残差截断、平滑损失 |
| `lib/segment/src/vector_storage/query_scorer/custom_query_scorer.rs` | `CustomQueryScorer::score_stored_batch` | 保留参照的自定义打分实际接到向量候选 |
| `lib/shard/src/query/query_enum.rs` | `QueryEnum::score_order`、`is_distance_scored` | 分数越大越好与原始距离方向分开 |

## 参考

- [Qdrant 探索接口文档](https://qdrant.tech/documentation/concepts/explore/)：外部参考，查阅发现、上下文和推荐的基本用法。
- [Qdrant 查询接口文档](https://qdrant.tech/documentation/concepts/hybrid-queries/)：外部参考，查阅查询组合与推荐不同策略的使用位置。
- [统一查询计划](f87-unified-query-plan-tree.md)：看这些 `QueryEnum` 项如何成为计划中的叶子，而非都作为独立的公开网络调用。
- [量化打分器与重打分](f41-quantized-query-scorer.md)：候选取数路线改变后，仍需回答这些自定义分数如何评估及何时重打。

## 与主核 / AI 的关系

主核若接受多参照检索，应该把样本集合、策略、目标与上下文保留在协议里，并输出实际使用的打分口径。只存一个合成向量会丢掉偏好解释；仅存最终推荐名单又难以区分参考例太少、候选窗口不够、打分尺子设错。实现时可用同输入分别求最大票与求差额，检查两者在负侧占优时的行为，防止一个看似启发式的负号被误认成距离换算。

对 AI 检索，像「问题像这张表，但不要像旧答案」这样的偏好适合使用带目标的发现；若只需几张正负例表达一组对比，应看上下文是否产生期望的边界。把每次检索的参照、方法、过滤与候选交由评估集复核，比把所有负例都塞进推荐就认定模型懂得避让可靠。评估应至少覆盖样本数不一、正负混合、相反证据、超过目标损失的平台值，以及向别处复制参照编号时是否随接口被排除。
