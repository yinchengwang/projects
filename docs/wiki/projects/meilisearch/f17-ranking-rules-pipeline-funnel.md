---
project: meilisearch
feature: ranking-rules-pipeline-funnel
title: 排名规则管线与漏斗：一串规则如何把候选集层层切桶、凑够一页就停
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/search/new/ranking_rules.rs
    symbols: [RankingRule, RankingRuleOutput, RankingRuleId, start_iteration, next_bucket, end_iteration, non_blocking_next_bucket]
  - path: crates/milli/src/search/new/bucket_sort.rs
    symbols: [bucket_sort, BucketSortOutput, maybe_add_to_results]
  - path: crates/milli/src/search/new/graph_based_ranking_rule.rs
    symbols: [GraphBasedRankingRule, GraphBasedRankingRuleState, visit_path_condition]
  - path: crates/milli/src/search/new/ranking_rule_graph/mod.rs
    symbols: [RankingRuleGraph, RankingRuleGraphTrait, Edge, ComputedCondition, resolve_condition, build_edges]
  - path: crates/milli/src/criterion.rs
    symbols: [Criterion, default_criteria, AttributeState]
  - path: crates/milli/src/search/new/mod.rs
    symbols: [get_ranking_rules_for_query_graph_search, execute_search]
---

# 排名规则管线与漏斗：一串规则如何把候选集层层切桶、凑够一页就停

## 先讲个场景

一个用户搜「pretty house」，索引里有上万篇文档命中了其中某个词。直觉上我们以为引擎会给每篇文档算一个分数、按分数从高到低排好、再切出第一页的十条返回。Meilisearch 的实际做法完全不是这样。它把默认配置里的七条排名规则——words、typo、proximity、attributeRank、sort、wordPosition、exactness——当成一条串联的管线。第一条 words 规则先把候选切成若干桶：命中两个词的文档成一组、只命中一个词的成另一组，命中两个词的整桶排在前面。接着 typo 规则只在「命中两个词」这个桶里继续切：零拼写的排在前、有一个拼写的次之；proximity 再在「零拼写且命中两个词」这个更小的桶里按两词距离切分。每一条规则都只处理上一条规则留下来的那部分文档，像一只逐级收窄的漏斗。更关键的是，引擎不会把上万篇文档全部走完：它只要凑够当前页需要的十条，就立即停止下钻并把结果返回。理解这套机制的关键，就是看清「规则切桶而非打分」「桶内带一份收窄后的查询」「凑够即停」这三件事如何彼此配合。

## 一句话职责

把配置好的多条排名规则按顺序串成一条管线，每条规则把上游候选切成互不相交的桶并附一份收窄后的查询，深度优先下钻直到凑够一页文档就提前返回。

## 机制是什么

### 规则是漏斗，不是打分器

`RankingRule` 这个 trait 的核心契约写在注释里：`next_bucket` 返回的候选必须是传入 universe 的子集，而传入的 universe 要么来自上一次 `next_bucket` 的子集，要么来自 `start_iteration` 给的初始集合。这条不变量意味着每条规则产出的桶一定比父桶更小或相等——管线天然是一条单调收窄的漏斗。规则之间不是各自独立打分再把分数相加，而是逐层条件化：父规则切出一个桶，同时把「这个桶里该按什么查」的查询交给子规则。比如 proximity 切出「pretty 与 house 相距 1」这一桶后，子规则只在这个前提下继续判断词位置或精确性。

### 桶带三样东西

规则的一次 `next_bucket` 产出 `RankingRuleOutput`，它有三个字段：`query` 是给子规则用的收窄后查询，`candidates` 是这一桶允许的文档位图，`score` 是这一桶对应的打分明细。把查询和候选一起往下传，是整套设计的枢纽：如果只传文档集不传查询，子规则就不知道父桶是按哪个条件切出来的，也就无法在同一条件下继续细分。分数明细则沿着下钻路径累积，最终挂到每条返回文档上，供 `_rankingScoreDetails` 事后解释「这条为什么排在这里」。

### 默认规则的固定顺序

`criterion.rs` 的 `default_criteria` 给出默认顺序：Words、Typo、Proximity、AttributeRank、Sort、WordPosition、Exactness。值得注意的是 Sort 并不在最后，而是夹在 AttributeRank 与 WordPosition 之间——排序规则是「相关性分层之后、词位置之前」的一个插槽。`AttributeState` 还决定属性规则走合一的 `Attribute` 还是拆开的 `AttributeRank` 与 `WordPosition` 两条。这个顺序不是实现细节，而是产品决策：调整顺序会直接改变「先按相关性分层还是先按业务字段排序」的结果。

### 凑够一页就停

`bucket_sort` 是管线的驱动器。它维护一个显式栈，深度优先地沿规则下钻：拿到一个桶就压栈、进入子规则；子规则吐完了就回溯到父规则拿下一个桶。它并不遍历全部候选，`max_len_to_evaluate` 默认只等于 `length`（一页条数），只有当调用方明确要求穷尽命中数并给了分数阈值时，才放宽到 `max_total_hits`。这就是为什么分页查询很快，而精确总数很贵。

漏斗的另一层含义是「每一层只处理上游留下的文档」。一条规则吐出的多个桶之间互不相交，先处理的桶一旦收满结果，后面成本更高的桶即使存在也不会再被展开。于是规则顺序不只是结果质量的排序，更直接决定计算量的分布：便宜且选择性强的规则放在前面，就能在漏斗顶部把候选迅速压小，让后面昂贵的规则只在少量文档上工作。反过来说，把一个昂贵却几乎不淘汰文档的规则放在第一位，几乎不会带来任何剪枝收益。理解这一点，就能明白为什么默认顺序把 words 放在最前、把 exactness 放在末尾。

这也意味着「规则列表」在 meilisearch 里不是一个静态的打分公式，而是一条可重排的处理链。调整一次顺序，改变的不仅是最终相关性判断，还有每一步实际要扫多少文档。对运维来说，这是一把双刃剑：重排能贴合业务语义，但也可能把一条贵规则提前到漏斗顶部，拖慢所有查询。源码把默认值集中写在 `default_criteria`，就是为了让这种调整变成一次可审计的配置变更，而不是散落在实现里的隐式约定。

<figure class="wiki-viz" data-viz="meilisearch-ranking-rules-pipeline-layers" data-kind="arch-layers" data-title="配置规则清单到各规则实现再到桶排序的分层"></figure>

## 数据结构长什么样

### RankingRule trait 的四个方法

`RankingRule` 定义四个方法。`id` 返回规则的运行时标识；`start_iteration` 准备一次迭代，拿到上下文、日志器、初始 universe 与查询；`next_bucket` 每次吐出一个桶；`end_iteration` 收尾，把控制权交还父规则。第四个方法 `non_blocking_next_bucket` 是超时路径用的试探接口，默认实现保守地返回 `Poll::Pending`，意思是「我不保证能不阻塞地拿到下一个桶」——只有确实能快速产桶的规则才应该覆盖它返回 `Poll::Ready`。四个方法都带 `Deadline`，长操作要检查时间预算后提前退出。

### RankingRuleOutput 三元组

`RankingRuleOutput<Q>` 的 `query` 字段类型是泛型的，可以是 `PlaceholderQuery`（占位搜索）或 `QueryGraph`（带关键词的查询图），两者都实现了 `RankingRuleQueryTrait`。`candidates` 是 `RoaringBitmap`，`score` 是 `ScoreDetails`。这个结构刻意保持很小：规则只负责「切出哪一组、用什么查询、这一档多少分」，不去碰最终响应组装。

### RankingRuleId 的十二个变体

`RankingRuleId` 比配置的 `Criterion` 更宽：Words、Typo、Proximity、AttributeRank、WordPosition、Exactness、Sort、GeoSort、VectorSort，以及带字段名的 `Asc(String)` 与 `Desc(String)`。后几个是查询期动态造出来的——用户请求里的 sort 参数会即时生成对应的排序规则对象。`Display` 实现把它们映射回 `words`、`typo`、`geo_sort`、`asc:字段` 这类字符串，用于日志与分数明细。

### 图规则的内部状态

多数规则基于查询图实现。`GraphBasedRankingRule<G>` 持有一个可选的 `GraphBasedRankingRuleState<G>`：当前图 `graph`、边条件到位图的缓存 `conditions_cache`、死端缓存 `dead_ends_cache`、每个节点到终点的最低成本 `all_costs`、当前要处理的成本档 `cur_cost`、以及最高成本加一的 `next_max_cost`。当规则不在迭代状态时，`state` 为 `None`——这是用类型表达「现在没有在切桶」的简洁做法。

### RankingRuleGraph 与 Edge

`RankingRuleGraph<G>` 建在 `QueryGraph` 之上：节点保持不变，边被替换成规则专属的边。每条 `Edge<E>` 带源节点、目标节点、成本 `cost`、可选条件 `condition`、以及遍历时要跳过的节点集合 `nodes_to_skip`。`RankingRuleGraphTrait` 要求实现三个方法：`build_edges` 描述两节点之间有哪些边及成本，`resolve_condition` 把一个边条件解析成满足它的文档位图，`rank_to_score` 把路径的排名折算成分数。typo、proximity、words、exactness 各自提供一个实现这一 trait 的标记类型。

### bucket_sort 的状态向量

`bucket_sort` 用两个平行向量维护下钻路径：`ranking_rule_universes` 每条规则各持一个「尚未分配」的文档位图，`ranking_rule_scores` 存路径上累积的分数明细。`cur_ranking_rule_index` 指向当前下钻到第几条规则。`back!` 宏负责回溯：清空当前规则的 universe、调 `end_iteration`、索引减一、必要时弹出一个分数。这些状态一起构成一棵隐式搜索栈，而不需要显式构造整棵搜索树。

<figure class="wiki-viz" data-viz="meilisearch-ranking-rules-pipeline-funnel-machine" data-kind="step-machine" data-title="bucket_sort 沿规则深度优先下钻、回溯与凑够一页退出的推进步骤"></figure>

## 怎么实现的

### 入口分流：两条搜索路径

`execute_search` 先判断有没有查询图。有关键词时走 `get_ranking_rules_for_query_graph_search`，按 `TermsMatchingStrategy` 收窄候选 universe 并构造一整套规则；没有 query 的占位搜索走 `get_ranking_rules_for_placeholder_search`，只保留 sort、geo 这类与相关性无关的规则。分流发生在构造规则清单之前，因为两条路径需要的规则集合和查询类型都不同——占位搜索根本不需要 words 或 typo 规则。

### 规则清单如何由配置变成对象

`get_ranking_rules_for_query_graph_search` 读索引的 `criteria` 设置，逐个 `Criterion` 翻译成具体的规则对象：Words 变成 `Words::new(strategy)`，Typo 变成 `Typo::new(None)`，Attribute 变成 `Fid` 再可能追加 `Position`，Exactness 一次追加 `ExactAttribute` 与 `Exactness` 两个对象。函数用一组布尔标志记录「某类规则是否已加入」，避免重复配置导致同一规则被压两次。这条翻译链把用户在设置里写的字符串顺序，原样变成运行时的规则对象顺序。

### Words 必须在前的隐式约束

源码里有一段刻意的防御：当遇到 Typo、Attribute、AttributeRank、WordPosition、Proximity、Exactness 这些规则而 words 还没加入时，函数会先插入一个 Words 规则。注释解释了原因——如果不这样做，把较新的 attributeRank 或 wordPosition 放在 words 前面，会跳过 words 规则做的「按命中词数丢弃文档」这一步，从而静默地返回更少的命中数。这是一条不写在配置说明里、却由构造器强制保证的语义约束：无论用户怎么排序，Words 都不会缺席于第一条相关性规则之前。

### RankingRule 四方法的不变量

`start_iteration` 与 `next_bucket` 都接收 `universe` 与 `deadline`。契约要求实现者在长操作里检查 deadline；`next_bucket` 产出的候选必须是所给 universe 的子集，且下一次传入的 universe 必须是本次候选的子集或初始 universe。`debug_assert!` 在 `bucket_sort` 里校验这一父子关系。`end_iteration` 没有返回值，它的职责是把规则的内部状态清掉——图规则在这一步把 `state` 置为 `None`，等待下次 `start_iteration` 重建。

### bucket_sort 的显式栈骨架

`bucket_sort` 一开始记录日志：初始查询、规则清单、初始 universe。它处理两个快速返回：若 universe 长度小于分页起点 `from`，直接返回空结果；若规则清单为空，就按 offset 与 limit 从 universe 顺序取文档，有 distinct 时先去重。进入主循环后，`ranking_rule_universes[0]` 被设为初始 universe，`cur_ranking_rule_index` 从零开始。整个搜索靠 `while valid_docids.len() < max_len_to_evaluate` 驱动，凑够就退出。

### back! 宏：回溯与 universe 清空

当某条规则再也吐不出桶（`next_bucket` 返回 `None`），或当前 universe 已空，就调用 `back!` 宏。它先通知日志器本轮迭代结束，清空当前规则的 universe，调用规则的 `end_iteration`，再把索引减一回到父规则；如果索引已经为零则说明整条管线走完，直接跳出循环；最后如果分数栈比当前索引深就弹出一个分数。这段宏把「一条规则耗尽就交还上层」的逻辑收在一处，避免主循环里到处重复回溯代码。

### max_len_to_evaluate：凑够一页就停

`max_len_to_evaluate` 的取值决定了查询成本。默认是 `length`，也就是当前页要返回的条数；只有 `exhaustive_number_hits` 为真且设置了 `ranking_score_threshold` 时，才扩到 `max_total_hits`，表示调用方确实想要精确总数并愿意为此多算。这个设计让绝大多数普通搜索只评估一页的候选，把分页从「排完所有再切页」变成「只算需要的那一页」。代价是 `estimatedTotalHits` 只能是估算值，要精确总数就得显式打开穷尽开关。

### 深度优先下钻：桶如何变成子规则的输入

主循环拿到 `next_bucket` 后，先把它的分数压入 `ranking_rule_scores`，再把它从当前规则的未分配 universe 里减掉。接下来判断能否直接收集结果：如果已经是最后一条规则、或者跳过了打分且桶里只剩一条、或者桶的文档数还不足以跨过 offset、或者分数低于阈值，就调用 `maybe_add_to_results` 收下这个桶并继续；否则把索引加一，用桶的 `candidates` 初始化下一层 universe，用桶的 `query` 调用子规则的 `start_iteration`。这就是「父桶变成子规则输入」的具体动作——文档集和查询一起下传。

### maybe_add_to_results：offset、distinct 与去重

`maybe_add_to_results` 是唯一把文档写进结果的地方。若配置了 distinct 字段，它先调 `apply_distinct_rule` 在同组里只保留一条，把被排除的文档从所有 universe 和 `all_candidates` 里减掉。随后它把当前桶并入 `all_candidates`（用于命中数估算）。再根据 `cur_offset` 与 `from` 的关系决定：还没到起始页就整桶跳过或部分跳过；已经过了起始页就取 `length - valid_docids.len()` 条补进结果，并把当前累积的分数明细复制给每条文档。取满即停，由外层循环条件保证。

### 阈值截断：部分分与 degraded 标记

当设置了 `ranking_score_threshold`，每次拿到桶后都会用 `ScoreDetails::global_score` 把路径上累积的分数明细合成一个当前分，若低于阈值就提前结束。这里用的是部分分——只包含已下钻规则的贡献，语义上是对最终分的上界估计，所以判定是保守的。截断时会把低于阈值的桶连同各层未分配 universe 一起从 `all_candidates` 里减掉，保证命中数估算不受影响。返回时 `degraded` 标记决定是否降级：超时路径里返回 `degraded: true`，正常阈值截断路径里返回 `degraded: false`，把不确定性显式交给调用方。

### 超时路径：non_blocking_next_bucket 的保守默认

`deadline.exceeded()` 为真时，主循环不再调用可能阻塞的 `next_bucket`，而是改调 `non_blocking_next_bucket`。默认实现返回 `Poll::Pending`，表示「现在拿下一个桶会阻塞」；此时循环把当前 universe 整桶取出，压一个 `Skipped` 分数，走阈值判定后收集或提前返回，并回退到父规则。只有能快速产桶的规则才会覆盖这个方法返回 `Poll::Ready`。这条路径保证时间预算一到，引擎能带着已收集的部分结果体面退出，而不是硬算到超时。

### 图规则内部：最便宜路径与死端缓存

基于图的规则在 `start_iteration` 里先建 `RankingRuleGraph`，再用 `find_all_costs_to_end` 预计算每个节点到终点的最低成本集合。`next_bucket` 每次取当前成本档，用 `PathVisitor` 深度优先枚举该成本的所有路径；每条路径上各边条件通过 `resolve_condition` 换成文档位图并逐段求交，同一成本的多个路径结果求并成一个桶。`visit_path_condition` 在处理空结果时会更新 `dead_ends_cache`：若某条件在当前 universe 下为空就把它标记为死端并删掉相关边，若某条件与已有前缀前缀不相交也记下来。这样后续成本档能跳过已被证明无结果的路径，越往后算越快。桶产出后还用 `QueryGraph::build_from_paths` 只保留本次用到的子图，交给下一层规则。

<figure class="wiki-viz" data-viz="meilisearch-ranking-rules-pipeline-candidates" data-kind="collection-state" data-title="深度优先下钻过程中各层候选位图与结果集合的中间状态"></figure>

## 一次操作里数据怎么变

看一次具体的搜索。索引 `articles` 的默认规则是 words→typo→proximity→attributeRank→sort→wordPosition→exactness，用户搜「pretty house」，请求 `from=0`、`length=10`。

**words 切桶。** universe 初始是命中任一词的 5000 篇。`Words::new` 建图后按成本档吐桶：第一桶是同时命中两个词的 800 篇，分数标记为「命中两词」；第二桶是只命中一个词的 4200 篇。第一桶的 `candidates` 被从 words 的未分配 universe 里减掉，剩余 4200 篇留作回溯用。由于 `cur_offset=0` 且还没取满 10 条，引擎把索引加一，用 800 篇和对应的收窄查询进入 typo 规则。

**typo 切桶。** typo 在 800 篇里继续分：拼写完全匹配的 700 篇、有一个拼写错误的 100 篇。第一桶 700 篇下传给 proximity。注意这里 4200 篇的「只命中一词」桶此刻完全没被触碰——漏斗已经把它们排除在第一页之外。

**proximity 到 exactness。** proximity 按两词距离把 700 篇切成「距离为 1」「距离为 2」等桶，距离最小的先下钻。之后 attributeRank、sort、wordPosition、exactness 逐层细分，每一层只处理上一层留下来的一小撮文档。当某一层吐出一个只有十几篇的桶且已经越过 offset，`maybe_add_to_results` 就取满 10 条补进 `valid_docids`。此时 `valid_docids.len()` 达到 `max_len_to_evaluate=10`，主循环条件不再成立，搜索当场结束——后面还有大量未分配 universe 和更深的规则档位都没有再计算。

**换成精确总数。** 若请求改成 `exhaustive_number_hits=true` 并给了阈值，`max_len_to_evaluate` 扩到 `max_total_hits`，引擎会继续把各层剩余桶走完，直到收满上限或分数低于阈值。若某一桶的累积分低于阈值，它和所有未分配 universe 被从 `all_candidates` 减掉，返回时 `degraded: false`，但 `estimatedTotalHits` 变成精确计数。这条路径明显更贵，正是「凑够即停」被设为默认的原因。

**占位搜索的另一条路径。** 若用户没输入任何词，只带了 sort 参数，引擎不会走上面那串相关性规则，而是由 `get_ranking_rules_for_placeholder_search` 只构造 sort、geo 类规则。此时没有 words 切桶，整个 universe 直接进入排序规则，按字段值或地理距离分为少数几个档位，同样凑够一页就停。这条路径解释了「只筛选并按价格排序、不填搜索词」为什么依然很快：漏斗顶部省掉了按词切桶的步骤。

**阈值截断的具体一幕。** 假设上例在 proximity 层某桶的累积分已经低于用户设的阈值。引擎不会把这个桶继续交给 attributeRank 及后续规则，而是把这个桶连同 words、typo、proximity 各层还没分配的 universe 一起从 `all_candidates` 中减掉，当场返回已经收集到的文档。由于判定用的是部分分（尚未包含后面规则会增加的贡献），它只会保守地提前结束，不会错误丢掉本该高于阈值的文档。返回的 `degraded: false` 表示这次截断是确定性的，不是超时抽样。

对比三条路径可以看出漏斗的真正收益：普通分页在 words 层就取满退出，只扫了 800 篇那一桶；精确总数会把各层未分配 universe 走完；阈值截断则在中途某档果断手。三者共享同一套规则管线，只是退出条件不同。

## 关键取舍

### 切桶而非打分

每条规则只回答「这一桶比下一桶更相关」，分数是事后沿路径折算出来的。收益是规则能借力查询语义——桶带着收窄后的查询下传，层次感来自条件化而非数值相加；代价是实现者必须自洽维护「子桶是父桶子集」这条不变量，写错就是静默少结果，源码里那条被临时注释掉的 `assert!` 正是这段历史的痕迹。

### 默认只算一页

把 `max_len_to_evaluate` 默认设为 `length`，让分页只算需要的那一页，代价是命中数只能估算。要精确总数就得付接近全量的成本。这个取舍偏向交互体验：用户翻第一页时几乎总是只要十条，没必要为用不到的精确总数买单。

### 降级显式标记

超时或阈值截断时用 `degraded: true` 告诉调用方「结果是抽样的、分数未必是终值」，而不是静默少给结果。这比假装完整更诚实，代价是调用方必须自己判断要不要重试或放宽阈值——把确定性责任从引擎转移给使用者。

### 规则顺序即产品决策

Sort 被放在相关性规则中间，而不是最后。这意味着默认是「先按相关性分层，再层内按业务字段排序」。把顺序写进 `default_criteria` 而不是散落在代码分支里，让调整顺序成为一次显式配置变更；代价是设置项的语义变得微妙，改一个顺序就可能改变整个结果分布。

## 边界与常见误解

**误解一：以为排名规则是给每篇文档算一个分数再排序。** 不是。规则是切桶器，把候选切成互不相交的桶，分数沿下钻路径累积，最终每条文档的分数来自它所在路径上各规则贡献的组合。

**误解二：以为所有候选都会被排完。** 不是。`bucket_sort` 默认只评估 `length` 条就退出，大量未分配 universe 根本不会被触碰。只有打开穷尽命中数并设阈值时才接近全量。

**误解三：以为 Sort 排在规则链最后。** 恰好相反。默认顺序里 Sort 夹在 AttributeRank 与 WordPosition 之间，语义是「相关性分层之后、词位置之前」。

**误解四：以为 `degraded: true` 只在超时时出现。** 不全面。超时路径返回 `degraded: true`，而正常的阈值截断路径返回 `degraded: false`——降级标记区分的是「结果被抽样」而非「是否触发了阈值」。

**误解五：以为用户可以任意调整规则顺序而不受影响。** 构造器会强制在任何较新的相关性规则之前补一个 Words 规则，防止跳过按命中词数丢弃文档的步骤。所以配置顺序与最终执行顺序并不总是一一对应。

**误解六：以为图规则每次都从零开始算。** 不是。`conditions_cache` 缓存边条件对应的位图，`dead_ends_cache` 记住被证明为空的条件与前缀，后续成本档会复用这些结论跳过无效路径。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/milli/src/search/new/ranking_rules.rs` | `RankingRule` / `RankingRuleOutput` / `RankingRuleId` | 规则四方法契约、桶三元组与运行时标识 |
| `crates/milli/src/search/new/bucket_sort.rs` | `bucket_sort` / `BucketSortOutput` / `maybe_add_to_results` | 深度优先驱动器、凑够即停与结果收集 |
| `crates/milli/src/search/new/graph_based_ranking_rule.rs` | `GraphBasedRankingRule` / `GraphBasedRankingRuleState` / `visit_path_condition` | 图规则状态、最便宜路径与死端缓存 |
| `crates/milli/src/search/new/ranking_rule_graph/mod.rs` | `RankingRuleGraph` / `Edge` / `RankingRuleGraphTrait` | 规则图节点边结构、条件解析与排名折算 |
| `crates/milli/src/criterion.rs` | `Criterion` / `default_criteria` / `AttributeState` | 配置规则枚举、默认顺序与属性规则口径 |
| `crates/milli/src/search/new/mod.rs` | `get_ranking_rules_for_query_graph_search` / `execute_search` | 入口分流与规则清单构造 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli/src/search/new` 下的排名规则、桶排序与规则图实现。
- [Meilisearch 官方文档：排序规则](https://www.meilisearch.com/docs/learn/relevancy/ranking_rules)：默认规则顺序与每条规则的语义说明。
- [RoaringBitmap 官方文档](https://github.com/RoaringBitmap/roaring-rs)：候选位图求交、求并与差集运算的实现。

## 与主核 / AI 的关系

主核 `engine/db/` 的相关性排序收敛成一次 BM25 扫描，排序是纯粹的比较器；meilisearch 用一串规则切桶，把排序变成条件化的下钻。两点对 agent 工程尤其值得借用。

1. **把「筛选」与「排序」做成条件化下钻而非独立打分。** 父层把收窄后的候选连同上下文一起交给子层，比各自算分再相加更能表达层次；agent 做多阶段检索时也应把上一阶段的约束显式传到下一阶段。
2. **默认只算需要的那一页，把精确性做成显式开关。** `max_len_to_evaluate` 默认等于页大小，精确总数要单独打开。agent 工具调用给分页结果时，同样应默认快速返回并把精确计数设为可选，避免为用不到的数据付费。
3. **降级与不确定性要显式标记。** `degraded` 比静默少结果诚实得多。agent 在超时或截断时应在返回里带上「结果不完整」的信号，让上层决定重试还是放宽条件，而不是假装结果完整。
