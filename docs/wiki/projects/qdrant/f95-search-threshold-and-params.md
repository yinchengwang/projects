---
project: qdrant
feature: search-threshold-and-params
title: Search 参数面：用量纲一致的阈值，分开控制候选与召回方式
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/types.rs
    symbols: [Order, SearchParams, AcornSearchParams, QuantizationSearchParams, check_threshold, validate_search_params]
  - path: lib/api/src/rest/schema.rs
    symbols: [SearchRequestInternal]
  - path: lib/collection/src/shards/local_shard/search.rs
    symbols: [do_search_impl]
  - path: lib/segment/src/index/hnsw_index/hnsw/read_view/dispatch.rs
    symbols: [filtered_graph_algorithm, search]
  - path: lib/segment/src/index/vector_index_search_common.rs
    symbols: [is_quantized_search, get_oversampled_top, postprocess_search_result]
  - path: lib/segment/src/index/hnsw_index/config.rs
    symbols: [HnswGraphConfig]
  - path: lib/collection/src/operations/verification/mod.rs
    symbols: [StrictModeVerification, check_search_params]
  - path: lib/api/src/grpc/conversions.rs
    symbols: [SearchParams, SearchRequestInternal]
---

# Search 参数面：阈值裁的是输赢线，细参改的是怎么找

## 先讲个场景

一个知识库已经能找回来十条相似片段，但内容团队认为只有前三条值得拿给读者，于是把 `score_threshold` 调高，希望短一些的结果列表；同时运维发现偶尔相似的文字没被找回来，怀疑提高图的搜索宽度就能救。两种诉求都可能合理，却不是同一个旋钮。门槛检验能看见的候选，宽度决定从图或向量存储里尽量看见多少候选；如果某条本来根本没有进入那一步，门槛给它设得再合理也无从补回。相反，门槛调得很低会遇到不合适的材料。Qdrant 的 `SearchParams` 把几个这类选择写成独立的可选细参。先弄清预测的分数是哪一种、匹配哪些数据、哪个选项真正生效，再决定改门槛还是改召回方式。

面对这种困惑，先不要一次把所有旋钮一起扭转。先固定门槛确认同一个查询能不能产生那个候选项，再改变宽度的计算投入；若本来该返回的点已经高过门槛却始终缺，单靠继续降门槛并不能变出它。在另外一些任务里，数据保守地由门槛截短也正符合要求，这时精确性应落到预计的候选和片段实际走法上观察。下文从分数比较、请求字段和局部搜索的具体分叉出发解释其中每一项的机器责任。

## 一句话职责

Qdrant 在一次请求里用 `score_threshold` 表示对一个已得分候选的通过门槛，并把 `params` 留给当前向量搜索的策略设置。旧式请求和统一查询的内部模型都延续相近的入口；集合级搜索还要按查询类型确定比较方向。`hnsw_ef`、`exact`、`indexed_only`、量化和 ACORN 相关开关各自控制一层路径，而不是共同表示一种“更精确”的总程度。部分选项只适用于检索原向量的某些算法，部分只影响一次搜索，后端仍保留集合原有的向量、距离、索引及量化配置。理解这一点，就能把失败分为分数不够、候选不足、索引条件不匹配或参数彼此冲突。

## 机制是什么

### 阈值不过滤成年月日，它比的是排序后的分数

传入的阈值是浮点得分与同域门槛相比。若结果越近越大，通过的是 `score > threshold`；若越小越近，通过的是 `score < threshold`。接口与类型注释说明，返回值可以高于或低于阈值，无须超过某个固定正范围。例如欧氏距离较小时更接近，余弦分通常越高越接近。实际源码不止考虑这些度量，还为不同查询定义如何解释分数。某些复合查询重写分数后是越大越好，并不一定沿用原距离的排序方向。阈值应带着“这里哪一种分数、哪个方向”一起读；仅调大数值并不必然让返回变少，调低也未必立即让返回增多。

### 决定算多少钱，再决定放谁进来

门槛不是图搜索半径，也不是所有高相似点一定找到的声明。源码在局部片的搜索阶段先拿到按当前请求限制选出的结果，对 `QueryEnum::Nearest` 做分度量的后处理，再按行有序打分检查阈值。`take_while` 的迭代器只接受开头符合的那一段，碰到第一个不合格者就停。因此门槛与候选选择是两层步骤：真正的算法如 HNSW 依据近邻候选、宽度和启发式扩展规则，首先把有限候选交出来；阈值再看这组的头端是否满足外部要求。门槛可以压低返回数量，无法迫使已经放弃的分支返回，也无法在随后截取一个不存在的候选。如果本来就无需把低于门槛的点返回，设置它主要是控制交付面，而不是宣称候选宽度会自动降到更小。

### 宽度、精确与是否只扫索引段各有明确例子

按当前 read view，`hnsw_ef`（字段名为 `hnsw_ef`）进入图搜索的候选宽度路径；如果未设则取图配置的 `config.ef`。初始化 `HnswGraphConfig::new` 时是以 `ef_construct` 放入 `ef`，所以在线搜索的缺省值与建图邻居宽度有联系，但请求值覆盖的是在线读取变量。具体图搜索还有内联量化等分支，可能使用 `max(ef, oversampled_top)`；不能把任何一次调大都推断其余路径也一定多返回点。`exact` 为真则选择非近似的直扫，精确候选的本地路线不会走图近似。它说明对当前向量计算的全量遍历，不是全程不产生浮点取整的现实保证。

`indexed_only` 为避免晚到的可写点让查询落入昂贵扫描的开关。当读取的是普通未建图段，且该片超过可直扫预算时，该开启项能直接丢掉该片结果，不保证全库点都参与。它是对搜索代价的承诺，不是要求缺失索引已经建好。另一个 `max_sparse_dims` 用于稀疏查询的维度截断，与设置参数的限制数为正值、以及不准和 `exact` 同用的有效约束，均需按具体模型考虑。它们与单次查询可选的精确与否不同，不能一起笼统地统称为有索引。

### 开关之间还有嵌套前提

量化有 `ignore`、`oversampling` 与 `rescore`，但 `SearchParams` 里不一定每个字段都指向真正启用量化的片。`is_quantized_search` 要看到存储存在量化副本，且请求没有 `ignore=true`，也没有要求 `exact`，才认为量化检索开启。打开选项拿的是这一搜索会话的效果，不凭一个布尔值就修改持久化 QuantizedVectors 或让每次查询都走码。`get_oversampled_top` 在量化开启且 `oversampling` 数值大于一时，才按倍率与当前 `top` 计算更大候选需求；未启用量化时不会因为传了倍率就进入另一个路径。后面的 `rescore` 有默认值之分；存在量化且请求允许时才考虑重建原始向量分数，关掉它不意味着原先图得的分变成精确原始分。

### 过滤策略本身是可调的，但不等于条件放宽

`SearchParams.acorn` 里 `enable`、`max_selectivity` 按参数检查决定是否使用 ACORN。当前 `filtered_graph_algorithm` 首先检查有请求、enable 为真，再估计过滤选择率 `query_cardinality.exp / available_vector_count`。若不超过 `max_selectivity`，才选 `SearchAlgorithm::Acorn`，否则用 `SearchAlgorithm::Hnsw`；缺省上限由 `ACORN_MAX_SELECTIVITY_DEFAULT` 提供。这是为过滤后还需保留足够候选做的图算法选择，不把 payload_filter 任意删成更松条件。也可能因为该片的选择率不低，或传参没有相关字段而继续普通图搜索。请求里的 `acorn` 与后处理阈值分数无关，不能因结果数少就换个算法名称保证召回完整。

## 数据结构长什么样

顶层 `SearchRequestInternal` 属于 REST 模型：含向量、可选过滤、`params`、返回数量 `limit`、`offset`、返回哪些 payload 和向量，以及 `score_threshold: Option<ScoreType>`。`limit` 有最小一的范围验证，模型文档对后处理的阈值不是绑定成“一律越高越好”。一些请求可以用 `top` 作为别名，到达校验和内部对象时仍映射到规范字段。阈值既不属于向量，也不属于返回负载选择，而是每次取的独立一个可选数字。对于统一 Query 的公式或字段排序，源码还区分哪些查询才有可比的原始分，有数值不代表可把门槛直接用于任意重排序。`SearchParams` 有自己的 `Option` 字段和默认实现：`hnsw_ef: Option<usize>`、`exact: bool`、`indexed_only: bool`，`quantization: Option<QuantizationSearchParams>`、`acorn: Option<AcornSearchParams>`，以及 `idf` 和 `max_sparse_dims`；有些字段缺省时处理器读取配置或默认值，有些用布尔假。

`HnswGraphConfig` 是搜索视图打开图时读到的图配置，不是某条请求：里面可找到 `ef`、`ef_construct`、`m`、`full_scan_threshold`、`payload_m` 等，`ef` 的初始化值来自 `ef_construct`。依源码还保存持久化设置与 `hnsw_config.json` 等图文件结构；本页拿它只解释请求缺省时的读法。请求 `SearchParams` 不持久化成每个向量的属性，每次调用单独携带。若在一个片用显式的请求值、另一片用配置回退，过程仍由该次 `SearchParams` 和片自己的 `HnswGraphConfig` 共同决定，不能只用一个全局数字描述。

`ScoreType` 是 `f32` 的别名；分数比较与阈值都走这个数域。搜索树里的 `Order` 区分 `LargeBetter` 和 `SmallBetter`。`AcornSearchParams` 相当于一个 `enable: bool` 加可选 `max_selectivity: Option<OrderedFloat<f64>>`，范围本身有零到一的标注；它没有替请求存每一点是否命中的位图。`QuantizationSearchParams` 保存 `ignore`、`oversampling: Option<f64>` 和 `rescore: Option<bool>`，这些是搜索选项而非新的量化分布；具体哪些值生效，仍由本次候选路径的规则决定。`exact`、`indexed_only` 是布尔开关，`idf` 把文本或稀疏统计的语料范围交给计分系统使用，`max_sparse_dims` 则可取一个最小为一的维度数。它们虽放在同一映射里，分别影响排序语料、稀疏近似输入、图走法或读取策略，不共享一种数值含义。用户读回的这个结构也和抛给查询的计划参数不同，后者要再带上展开的向量输入、请求集合和片选择；不能把字段同名视为同一层数据。

存在一个空查询宽度的边界：HNSW 分派在 `top == 0` 直接返回对应向量条数的空结果。因此没有给 `hnsw_ef` 增加多少也绕不过这一层，且阈值、过滤再怎样设置，单次执行都不可能给这个 top 造出非空列表。

## 怎么实现的

### 从 REST 字段到请求解释：同一字段有几个消费者

普通 REST 检索将 `ScoreType` 的阈值放于 `ScoreRequestInternal`，命名 `params` 独立保存。核心转换保留它，最终的局部搜索消费，而不是用阈值去改回包后才做过滤。旧 gRPC `SearchPoints` 的 `TryFrom` 路径同样会转字段和可选 `SearchParams`，两者的无值语义以核心类型为准。gRPC 模型把 `hnsw_ef` 与 `max_sparse_dims` 这些无符号整型字段映射到内部 `Option<usize>`，`exact`、`indexed_only` 提供默认假，因此原生零无值时和 REST 未给不可凭同一字面猜测。

统一 Query 树有顶层与子句分别的阈值，查询方式可能不只有 Nearest，这些不同位置上的数字不一定能互换。`Collection` 对顶层是否配置的模式有约束，源码对 OrderBy 等不以公式分重排的请求拒绝了直接阈值。公式或融合后计算的则是另一分域。遇到多层请求，要先问这个 `params` 或 `score_threshold` 属于当前哪一层预取，它们之后怎样被转换与覆盖；笼统把顶层设置认为自动穿透每一层会误读语义。

### 先选图还是直扫，选项在分派器里就有后果

HNSW 的 `dispatch` 先处理 `top == 0` 直接空；之后根据图链接是否被禁、是否有过滤、位置统计和 `params` 选择策略。无过滤时 `plain_search = exact || is_hnsw_disabled || available_vector_count() < full_scan_threshold`，它选择普通直扫、或图；若走直扫，exact 的条件还会复制请求参数，改量化子项为忽略和 `rescore=false`。有过滤时，估计点数相对阈值偏小先选直扫；估计偏大走带过滤的图；不确定时做抽样估选，然后用更确定的方向。预测值 `max` 与 `min` 分别用于不同决策，不总是拿一个期望值直接当作确定事实。

当 `exact` 已设定或图被禁用，带过滤的分派也走直扫。源码 `filter_checks` 对这些路径返回 `FilterChecks::Full`，与图路线按预测估算过滤检查有多大不同。图按 `ef` 与最大允许邻居量推导工作规模，必要时调整过滤订阅的逻辑。这些路径和几个阈值宽度一起改变。

还有一条现实边界：`HNSWIndexReadView::search_with_graph` 选择内联向量图与普通图都有相关分支。内联向量路径会让 `GraphWithVectorsScorers` 使用量化码作引导，并可以以原始向量做基础 scorer；是否选用与有内联向量和本次量化搜索有关。若内联路径不可用，regular 路径经过 `postprocess_search_result`。普通图的 `ef` 与量化候选宽度共同参与搜索，但不是说所有直扫都能当一张 HNSW 图。读选项时需要跟到真正活跃的索引层，而不只看用户类型里有几个同名字段。

### `indexed_only` 在直扫接口里，何时是整个调试开关

`PlainVectorIndexReadView::search` 中，遇到 `indexed_only=true`，会先做 `is_small_enough_for_unindexed_search` 判断。它的参数含 `search_optimized_threshold_kb` 和本次过滤，判断依据包括可用向量数与每向量存储字节，得到按 KB 算的预算；有过滤时还将该预算乘以估计最大命中数。大小可接受才继续，否则直接返回与查询数量相匹配的空结果向量，不再扫或执行后续打分。所以它保护的是扫描成本门槛，既不用作固定排除不合法记录，更不会强制全局中层已经完成建图。

该开关还可能决定整个直扫 INDEX 的类型。没有图的部分索引不能因为 `indexed_only=true` 就成了可接受近似读取它的豁免。它只是允许小段和已就绪索引中的点继续参与。请求的过滤若使预估命中数足够小，这个判断可以通过，但没调优过滤本身也并不改变结果语义；目标和限制仍由代码条件表达。

### 量化和精确模式是者局性，不是二选一的全局档位

`is_quantized_search` 同时检查：有量化存储、请求未设量化忽略、精确没有开启。返回真后才在**该片**的路径里用量化打分；没有量化副本的片段一般走原始存储。其中 `exact=true` 时，量化并不参与粗排；dispatch 开启精确分支时还把子选项改得与原始直扫一致，避免沿用请求留下的假想量化。`get_oversampled_top` 读当前倍率，仅在量化启用并大于一才根据该次 `top` 算更大的候选量；它不创建新的索引段。

`postprocess_search_result` 对启用和允许精修情况会创建过滤排除量化的 `FilteredScorer`，用原始向量重新给候选评分并排序，然后按 `top` 截。这里的 top 是当前候选选取规模，参数改变后可先选较多；与最终 REST 回包条数（还要经过上层合并、偏移、阈值）不是同一个变量。回包的命中可以在开启精修后重新用原始向量算过，这本来就可以；如果量化检索未启用或选择不精修，就不能把近似结果称为精确原分。修改一次检索的量化开关与重写集合长远保存的量化配置是两件不同事。

### 用 ACORN 的估计条件决定选择率成本

`filtered_graph_algorithm` 没给 `acorn` 或 `enable=false` 就返回 `SearchAlgorithm::Hnsw`。启用时，若可用数为零把估计比率算作一，否则取估计 `exp / available_vector_count`。当它不超过请求或默认的 `max_selectivity` 才选择 ACORN 分支。它没有按阀值筛选 `score_threshold` 的分数，也没有通过删除问题重构一个不存在的路径。虽然两个数字都涉及“够不够”，一个应用于有效过滤的选择量，一个应用于已经存在的分数。若过滤器有明显伸缩性，参数不同可以对算法门槛落在不同侧。

当前的精确分支在普通带过滤图之前被处理，会按上面的顺序走直扫。图可用内联向量路径时，其函数注释明确 ACORN 还没实现，`search_with_vectors` 只接受 Hnsw，否则返回无结果让 regular 路径接管；因此选 ACORN 之前还要看成功采用哪条搜索内核。不把流程图横跨为一根说任何带过滤搜索都能在 ACORN 下同时享受全部优化。

### 返回谱方向决定 `take_while` 的依据

`LocalShard::do_search_impl` 先通过查询上下文准备好、限制分别可测量；取得每个请求的向量距离后，结果 `vector_res` 落回加 `zip` 分派。对 `Nearest(_)`，把 `scored_point.score` 用 `distance.postprocess_score` 改过再检查；原始存储常用度量类型描述自己的后处理。复合的 Recommend、Discover、Context 等分支并非一律套同一个距离后处理，源码让它们保持自己的计分。这次阈值用 `req.query.score_order(distance)` 得到的排序规则，由 `Order::check_threshold` 对大于与小于是非严格判别。阈值相等时源码的 `>` 或 `<` 均不通过。

为何是 `take_while`？结果在进入这里之前，其排列本来就依照此查询的正确方向。若首个不合格，后面理论上不可能再达到门槛；因此无需把全段都筛后再排序。又因为排序必须正确，`take_while` 读到不合格者就停止，不会尝试再挽救不合格前缀后面的候选项。若对未来新增的查询保留错误的原分，截断就可能漏掉真正的合格点。这个属于局部 Nearest 分支的实现，其他查询各有自己的阈值规则与作用时间。

### 请求参数也需要合规检查，不只是拼进查询

`SearchParams` 对 `hnsw_ef` 与 `max_sparse_dims` 的循环范围用验证器；`validate_search_params` 是结构级规则，拒绝同时给 exact 和 max_sparse_dims 并标注具体原因。`AcornSearchParams.max_selectivity` 要落零到一范围。输入中的旧包装、REST 模型和 gRPC 模型具有各自的提取路径，原生字段可能为缺省零或没有数值，转换到内部是否需要补上默认，是看一眼转换结果才有把握的事。勿因重复出现了相同的字段名，便假想两种接口都用同一个 JSON 校验器返回同一张表。

`StrictModeVerification for SearchParams` 可把集合的配置用于 `search_max_hnsw_ef`、`search_max_oversampling` 和精确搜索限制等判定；检查通过请求参数的辅助方法接入搜索。这项检查看的是可空字段的实际值是否在配置上限内，不会替缺省项加出不允许的限额。它说明参数最终执行前还有一层策略：合法数值仍可能被 Collection 拒绝，无论是 REST 还是 gRPC 入口都受相应策略约束。这个检查发生在授权之后，不会把修改严格策略当作一次后台采样。遇到查询异常先用明确是模型校验、权限还是策略允许，再谈调宽宽度。某个查询字段虽然合法，也可以用超过高、过采样倍率过大等理由在请求入口被拒。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="qdrant-search-params-matrix" data-kind="matrix-grid" data-title="SearchParams 逐项：候选、索引策略与量化分开管"></figure>

假设请求查一个 cosine 向量，限 6 条、给 `score_threshold=0.74`。数据仍留在原段中，填写一个门槛不会改写存储里的向量或附带的文本。真正进入 HNSW 图搜索时，程序按 `hnsw_ef` 或图配置推进候选；如果同时请求量化，还可能扩大中间候选量并精排。这些变化发生在本次读取的预算与候选状态上。它到达局部片时先得到按度量排序的结果，写出这个查询的分数后，0.90 和 0.80 是大于门槛的合格前缀；把 0.70 卡在外面，意味着这个请求无需再返回更后面的分数，旁侧已算过的点不会为它回填。

如果把查询换成欧氏且要保持它的排序方向，数值门槛不能直接从 cosine 抄来。若只需缩小返回，也先确认是否已有足够候选；某次调宽帮助了召回，阈值却可能让本就余量不多的结果更短。排障先固定阈值观察候选，再固定候选宽度看门槛，这样比较容易分清差异来源；这样调整的只是本次请求，不改变点的记录版本。又因这是只读查询，过程中不会替新抵达但尚未进图的数据建图、不会因为精确为一个请求就重新培训量化码本，也不会改变该点已有的版本号或负载。它改变的是后端该次召回的实际候选数量、使用原始还是量化打分、是否走到某些段，以及最后有哪些分数及格的记录进入返回状态。仍可在这次探索中见到阈值严格与宽松的差别，只要不要把返回集合的变小当作数据库原本没有相似数据；临时调整的开关也随请求结束而失效，不会长期保存为新的集合规则，重做实验还要重新给出。


## 关键取舍

<figure class="wiki-viz" data-viz="qdrant-search-threshold-count" data-kind="curve-plot" data-title="实验阈值收紧：越往上，留下的分数就越少"></figure>

示例表面看参数多，拆开是精度、成本与交付范围：图搜索用有限邻域和候选宽度换便宜，`exact` 用完整候选和更宽的扫描换确定性；`indexed_only` 用暂不扫描晚到数据换避免强查询落进昂贵遍历，不能兼得实时完整；ACORN 要预测过滤获选率，预测本身要查询统计，但若过滤太密便不必用稀疏过滤的专用策略。调高 `hnsw_ef` 也提高主路工作量与访问数，代码在过滤代价估计上也把宽度纳入计数，并不保证很小常数的改善。真实性价比应测目标数据集和时间预算，不靠把这些选项全部打开。

`score_threshold` 只看结果的尾部，是投递策略的清晰切口：高层可以得到已有候选的任何合法前缀，不拖累热路径里的评分逻辑。如果只考虑返回质量，阈值可能丢弃本来有效候选；若单看计算，它通常不是省掉搜索或索引展宽的总开关。低阈值也不是一定返回更多，因为先受候选池和 limit 限。源码将它是可空的独立字段而不是粗略塞进 query，用户可区分保留多宽候选与答应交出多少，这两种调整能相互调试。

有效值还归本地状态与授权策略管：量化只在真正存在、启用并且未走 exact 的片，某些片绝大部分未建图时指向的宽度或算法使用不到。严格策略可能比字段范围拒绝更高精度请求。了解代价边界比把不可用选项静默断言成效果更可靠：让实际片走现存路径，不要通过比较一次误差就猜测下一个选项。在共享集合调整这些参数也不会重新建索引、量化和模型。

## 边界与常见误解

<figure class="wiki-viz" data-viz="qdrant-search-threshold-direction" data-kind="flow-chart" data-title="score_threshold：排序方向决定保留哪一边"></figure>

- **阈值不保证召回不是准确率承诺。** 能让返回都过线，不代表所有过线点都已被找到；如果近邻路径本来没看见某点，阈值管不到它。标成 “最低相似度” 的普通数值不能脱离距离和计分解释。相同数在余弦与欧氏分域下不是同一含义，尤其别套用大于等于：在这个局部 Nearest 的 `check_threshold` 中，等值也被排除。
- **阈值与过滤条件分层。** Payload 的 `Filter` 决定可选点范围，在检索更早阶段就影响搜索；score 门槛检的是召回结果是否配交付。若是重评得分，最大阈值对应那个输出域，而不是仍未改变的原距离。加一个公式后不等于仍可以直接比源 cosine 的偏置；召回未出现的点更不会因此补回来。
- **`search.hnsw_ef` 不是最终返回数。** 它可作为图的候选宽度，不仅可能被 `top` 或过采样需求抬高，还需要过滤命中数、量化和段策略配合。缺省不靠页面猜数字，读片内图配置的 `ef`，它的初始化与 `ef_construct` 关系只是初始化路径，不能把它与建图设定混为一个运行变量。
- **已索引选项多了删数据风险，不是 `exact` 的替代。** `exact` 是读取已可用的所有可见向量做直接比较；`indexed_only` 可直接跳过超出预算尚未建图段的点。一个是精度策略，一个是排期成本保护。把 `indexed_only` 改成要求查询都有索引，再去想召回，也解决不了未拍进索引图的问题。
- **不能把量化、ACORN 和稀疏维度选项一起打开。** 量化忽略和精确、精确和维度截断就是可审查的互斥点；ACORN 当前内联向量子路有未实现分支；稀疏关注 top 权重选择，不把其属性当稠密图参数。REST 与 gRPC 转换中的默认数也应分别认识，同一个字段不保证所有内层都直接透传原值。
- **图是切片上的估算而非跨全库验证。** `score_threshold`、acorn 和 params 对某一次片的限制并不意味着集合重索引。某个片没量化、小段用直扫、或者过滤改变分派，都会改变实际采用的选项。参数在多个预取层的含义也要分开，不能套在还没成为本次输出的树上。

## 源码落点

先看 `lib/segment/src/types.rs` 的 `SearchParams`、`Order::check_threshold` 与 `validate_search_params`；决定路径在 `lib/segment/src/index/hnsw_index/hnsw/read_view/dispatch.rs`，宽度读取在 `search_with_graph`，实际过滤与量化辅助位于 `lib/segment/src/index/vector_index_search_common.rs`。`indexed_only` 的语义可从 `lib/segment/src/index/plain_vector_index/read_view/search.rs` 的 `is_small_enough_for_unindexed_search` 核对。最终局部后处理与阈值消费在 `lib/collection/src/shards/local_shard/search.rs` 的 `do_search_impl`；`lib/collection/src/operations/verification/mod.rs` 的 `StrictModeVerification` 解释同一细参也要受集合策略限制。请求模型与跨协议默认看 `lib/api/src/rest/schema.rs` 与 `lib/api/src/grpc/conversions.rs`。

## 参考

- [Qdrant 搜索 API 文档](https://qdrant.tech/documentation/concepts/search/)：用于对照阈值、过滤与参数调优的公开使用方式；本页用具体源码而非文档默认概括全部分支。
- [Qdrant 量化指南](https://qdrant.tech/documentation/guides/quantization/)：了解量化搜索与候选精修的背景。客户端名称不代替本版本 `get_oversampled_top`、`postprocess_search_result` 的生效条件。
- 本页为离线自包含图。方向分支按 `Order` 实现，门槛计数柱使用明确给出的小样本。它们不是性能基准或召回率曲线，没有用它们推导实际延迟、召回或精度指标。

## 与主核 / AI 的关系

给检索主核或代理设计搜索工具，最好把 `score_threshold` 描述为“仅交付超过当前计分规则的候选”，不是“只考虑达到最少匹配度的所有文档”。代理若因为零结果就盲目放宽阈值，应该先回看是否候选不足；若继续重新搜索，必须保留顶层与预取层的分数来源，避免把 Formula、OrderBy 及其它重排结果当成原始 cosine 的同标尺。可调 `exact` 与宽度的位置，也适合给运算符式的成本预算：快路径可选较省的计算，质量敏感任务再用受控宽度、精确检索或原向量精修。增量索引、量化压缩仍在真正存储进程内执行，有主核实现时也应区别一次探针的读取策略和持久配置。告诉使用者具体选项和生效范围，比约定一个含糊的“搜索质量”开关更能减少空结果和假精确。
