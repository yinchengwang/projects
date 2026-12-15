---
project: qdrant
feature: oversampling-rescore
title: 重打分 oversampling 与 rescore：先多捞再精确截取 TopK
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/index/vector_index_search_common.rs
    symbols: [is_quantized_search, get_oversampled_top, postprocess_search_result]
  - path: lib/segment/src/types.rs
    symbols: [QuantizationSearchParams, SearchParams, default_quantization_ignore_value, default_quantization_oversampling_value]
  - path: lib/segment/src/index/plain_vector_index/read_view/search.rs
    symbols: [search, oversampled_top, postprocess_search_result]
  - path: lib/segment/src/index/hnsw_index/hnsw/read_view/search.rs
    symbols: [search_with_graph, search_with_vectors, construct_plain_batch_searcher, postprocess_plain_batch]
  - path: lib/segment/src/index/hnsw_index/point_scorer.rs
    symbols: [FilteredScorer, new, new_internal, BatchFilteredSearcher, score_points]
  - path: lib/segment/src/vector_storage/quantized/quantized_vectors/accessors.rs
    symbols: [default_rescoring, QuantizedVectorStorage]
---

# 重打分 oversampling 与 rescore：先多捞再精确截取 TopK

## 先讲个场景

你给一个千万级集合开了标量量化，向量从 3072 字节压到 768 字节。查询时若只按量化码排序返回 Top-100，前 100 名里混着一批"码上看着近、其实原向量并不近"的点——量化误差把真正的近邻挤出去了。qdrant 的解法是两步：先用量化码捞出比 100 多若干倍的候选（比如 `oversampling = 2.4` 时捞 240 个），再用原始向量对这 240 个候选精确重打分，排序后截回 100 个。这就是 `oversampling` 与 `rescore` 两个参数的配合：前者决定"多捞多少"，后者决定"要不要精排"。

这里有个容易被忽略的事实：**过采样倍数决定召回上限，但不保证召回**。如果真正的近邻连粗筛的前 240 名都进不去，重打分再准也无能为力——它只在已经捞回的候选里重排。倍数越大，真近邻落入候选池的概率越高，召回越接近精确搜索，代价是重打分要算的候选数线性上涨。源码 `QuantizationSearchParams` 的注释直接给了这个例子：oversampling 2.4、limit 100，先用量化索引预选 240 个，重打分后返回 top-100。

第二个容易踩的坑是"候选不够怎么办"。`postprocess_search_result` 最后一步是 `search_result.truncate(top)`——`truncate` 只截不补。如果粗筛只返回了 60 个候选，而你要 100 个，最终就返回 60 个，不会凭空补齐。这在小库或强过滤场景下很常见：量化在那里退化成"少返回几个"，而不是"补齐到 K"。这一页从参数定义出发，一路拆到过采样计算、粗筛候选池、重打分分派、排序截断，以及各条搜索路径上的差异。

<figure class="wiki-viz" data-viz="qdrant-overscore-rescore-steps" data-kind="step-machine" data-title="量化粗筛多候选后精确重排截取：候选数是 K 的倍数，重排只算候选精确距"></figure>

## 一句话职责

`oversampling` 把量化粗筛的候选数放大成 `oversampling × top`，`rescore` 决定是否在放大后的候选上用原始向量精确重打分；`get_oversampled_top` 负责算放大数，`postprocess_search_result` 负责按 `rescore` 重排并 `truncate(top)` 截回最终 TopK。

## 机制是什么

### 它解决什么

**第一，用两级检索补回量化误差。** 量化码打分快但有误差，`oversampling` 让粗筛多捞候选、把真近邻尽可能纳入，`rescore` 再用原始向量精算把顺序纠回。两级结合，在大部分场景能用远低于精确全扫的成本接近精确召回。

**第二，把"是否重打分"交给一个可覆盖的默认值。** `rescore` 是 `Option<bool>`：没设时用量化存储自己报的 `default_rescoring()`。Binary 与 TurboQuant 低位宽码太粗，默认重打分；Scalar/PQ 码较准，默认不重打分。用户可显式设 `true`/`false` 覆盖，在精度与延迟间自选。

**第三，把量化搜索的进/出判定集中一处。** 只有量化副本存在、`ignore` 为假、`exact` 为假时才走量化路径。判定失败时连过采样都不发生——`get_oversampled_top` 自己再调一次 `is_quantized_search`，非量化搜索返回原 `top`。

### 它不解决什么

- **不提高召回上限之外的东西。** 真近邻没进候选池，重打分救不回来。
- **不补齐候选。** `truncate(top)` 只截不补，候选少于 K 就少返回。
- **不加速重打分。** 原始向量若在磁盘上，逐候选回取反而更慢；源码注释明确提醒这一点。
- **不改变量化码本身的精度。** 它只是"多捞 + 精排"，码仍是那套码。
- **不强制 `oversampling ≥ 1`。** 校验层标了 `#[validate(range(min = 1.0))]`，但函数内部对 `≤1.0` 直接返回原 `top`，属于防御性兜底。

### 上下游是谁

- **参数来源**：`SearchParams` 内嵌 `QuantizationSearchParams`，三个字段 `ignore`/`rescore`/`oversampling` 分别由 `default_quantization_ignore_value`（false）与 `default_quantization_oversampling_value`（None）做 serde 默认值。
- **调用方**：Plain 精确扫描的 `PlainVectorIndexReadView::search` 与 HNSW 的 `search_with_graph`/`search_plain_batched` 都在粗筛前调 `get_oversampled_top`，粗筛后调 `postprocess_search_result`。
- **打分器**：`FilteredScorer::new` 在 `quantized_vectors` 为 `Some` 时用量化打分器、为 `None` 时用原始打分器——重打分阶段刻意传 `None`。

<figure class="wiki-viz" data-viz="qdrant-overscore-recall-curve" data-kind="curve-plot" data-title="过采样倍数增加时召回上升与重打分成本线性增长：拐点后收益递减"></figure>

## 数据结构长什么样

### QuantizationSearchParams：三个旋钮

`QuantizationSearchParams` 只有三个字段。`ignore: bool` 默认 false——设 true 则完全绕开量化，走原始向量。`rescore: Option<bool>` 默认 None——None 表示由量化存储决定，Some(true/false) 显式覆盖。`oversampling: Option<f64>` 默认 None（等于 1.0），带 `#[validate(range(min = 1.0))]` 校验。注释给了 2.4 × 100 = 240 的例子，并说明"用量化索引预选、用原始向量重打分"。三个字段都参与 `Hash` 实现，`oversampling` 用 `OrderedFloat` 包装以便哈希浮点值。

### SearchParams 的层级

`SearchParams` 是查询参数的顶层结构，含 `hnsw_ef`、`exact`、`indexed_only` 等字段，量化参数是其中一部分。`exact = true` 会让 `is_quantized_search` 否决量化，即使有量化副本也走精确路径——这是"我要精确结果"的总开关，与 `ignore` 的区别是：`ignore` 只跳过量化打分但可能仍走索引图，`exact` 通常意味着更彻底的精确扫描。

### default_rescoring：按量化误差档分默认

`QuantizedVectors::default_rescoring` 对存储枚举做匹配：Binary 三种后端与 TQ 的 Ram/Mmap/Chunked 三后端按其位宽调 `tq_bits_default_rescoring`——1/1.5/2 位返回 true（码太粗），4/8/16 位返回 false；Scalar 与 PQ 各后端一律 false。多向量变体同理。这个默认值让"明显需要精排的量化"开箱即用，而"码已够准的量化"默认省掉重打分开销。

### 候选容器：TopK 与 Vec<ScoredPointOffset>

粗筛阶段 `BatchFilteredSearcher` 为每个查询维护一个 `TopK` 结构，只保留得分最高的 `oversampled_top` 个候选；`peek_top_iter`（带过滤）与 `peek_top_visible`（无过滤按可见掩码扫）从扫描结果里挑出这批候选。重打分阶段 `postprocess_search_result` 接收的是 `Vec<ScoredPointOffset>`——每个元素含内部行号 `idx` 与分数 `score`。重打分会丢弃粗分、只保留 `idx`，按行号取原始向量重算。

### TopK 如何维护放大后的候选

`TopK::new(top)` 的 `top` 在此处就是 `oversampled_top`。扫描器逐点算分后把 `(idx, score)` 推进这个结构，它内部只保留分最高的 `top` 个：新候选分数不够就直接丢弃，够就替换当前最差的一个。这意味着粗筛阶段内存占用被 `oversampled_top` 限住，不会随库规模线性增长——放大 2 倍只多留一倍的候选槽，而不是多扫一倍以上的全库。对带过滤的查询，`peek_top_iter` 的入参是 `payload_index.query_points` 返回的合格点集；对无过滤查询，`peek_top_visible` 直接按 `id_tracker` 的可见掩码逐行扫，两者最终都汇入同一个 `TopK`。

### ScoredPointOffset 的双阶段语义

同一个 `ScoredPointOffset` 在两级检索里含义不同。粗筛阶段它的 `score` 是量化码域的近似分，排序依据粗糙但计算快；重打分阶段 `postprocess_search_result` 保留它的 `idx`、重算 `score`，于是同一个结构承载了"粗排身份"与"精排分数"两种状态。代码通过 `search_result.iter().map(|x| x.idx).collect_vec()` 把候选行号抽出来交给 `FilteredScorer::score_points`，再用返回的精确分重新组装 `ScoredPointOffset`。这种"只借行号、丢弃旧分"的做法，正是两阶段能解耦的关键数据结构约定。

### scores_buffer 的复用

精排 `FilteredScorer` 持有一个 `scores_buffer: Vec<ScoreType>`，`score_points_unfiltered` 在长度不足时 `resize` 到候选数，然后复用同一块缓冲调用 `raw_scorer.score_points`。这避免了每次重打分都重新分配浮点数组——在 oversampling 把候选放大到上千时，缓冲复用省下的分配开销不容忽略。缓冲区长度只增不减，下一次候选更少时直接用前段切片 `&mut self.scores_buffer[..point_ids.len()]`。

## 怎么实现的

### 第一步：判定量化搜索是否启用

`is_quantized_search(quantized_storage, params)` 先算 `ignore_quantization`：从 `params.quantization.ignore` 取值，缺省用 `default_quantization_ignore_value()`（false）。再算 `exact = params.is_some_and(|p| p.exact)`。返回条件是三者和取：`quantized_storage.is_some() && !ignore_quantization && !exact`。这个函数是后续所有步骤的闸门——它返回 false 时，`get_oversampled_top` 不放大，`postprocess_search_result` 不重打分（除非另有 `rescore` 条件，但 `rescore` 的计算也含 `quantization_enabled`）。

### 第二步：计算过采样后的候选数

`get_oversampled_top(quantized_storage, params, top)` 先问 `is_quantized_search`。`oversampling_value` 从 `params.quantization.oversampling` 取，缺省是 `None`。匹配分支只有 `Some(oversampling)` 且量化启用且 `oversampling > 1.0` 时，才返回 `(oversampling * top as f64) as usize`——浮点乘后强转 usize（截断取整）。其余情况一律返回原 `top`。注意这个乘法不做上限保护：倍数 100、top 10000 会得到 1000000 个候选，粗筛开销随之膨胀；参数校验只管下限 1.0。

### 第三步：Plain 路径的粗筛

`PlainVectorIndexReadView::search` 先处理 `top == 0` 与 `indexed_only` 的短路，再从 `query_context.deleted_points()` 或 `id_tracker.deleted_point_bitslice()` 取删除位图。然后 `quantization_enabled = is_quantized_search(...)`，`quantized_vectors = quantization_enabled.then_some(...).flatten()`——把"启用"转成给打分器的 `Option`。`oversampled_top = get_oversampled_top(..., top)`。接着构造 `BatchFilteredSearcher`，把 `oversampled_top` 作为它的 `top` 参数。

### 第四步：按过滤有无选择扫描方式

带过滤时，`payload_index.query_points(filter, &is_stopped)` 取出符合条件的点集，`batch_searcher.peek_top_iter` 在其中挑候选；无过滤时，`id_tracker.point_mappings().visible_scan_masks()` 给出 `(cutoff, mapping_deleted, shadowed)` 三个掩码，`peek_top_visible` 按掩码扫描所有可见点。两条路都只把得分最高的 `oversampled_top` 个留下。这一步决定了候选池的来源——过滤越稀，可用点越少，`oversampled_top` 越大就越容易撞到"候选不够"的下限。

### 第五步：Plain 路径的重打分与截断

`search` 最后对每个查询结果调 `postprocess_search_result`，把粗筛 `Vec<ScoredPointOffset>`、删除位图、`vector_storage`、`quantized_vectors`、原始查询向量、`params` 与原 `top` 一起传入。粗分在这一步被重算或保留，结果被截回 `top`。这样 Plain 路径完成"粗筛放大多候选 → 精排/截断 → 返回 K 个"的完整闭环。

### 第六步：HNSW 图搜索的 ef 与 top 双放大

`HNSWIndexReadView::search_with_graph` 里，`oversampled_top = get_oversampled_top(...)` 被用到两处：一是 `ef = max(ef, oversampled_top)`——HNSW 的波束宽度至少覆盖放大后的候选数，否则图搜索根本找不到那么多候选；二是 `graph.search` 的 `top` 参数直接传 `oversampled_top`。也就是说，在图索引上过采样不仅影响最终重打分，还把图搜索本身的搜索宽度一起抬高。这是图路径与 Plain 路径的重要差异：Plain 只是多扫多留，HNSW 还要扩大 ef 才能把候选"搜出来"。

### 第七步：graph-with-vectors 的双打分器路径

HNSW 有一条 optimization：`search_with_vectors` 闭包先尝试"图里内联向量"路径。它要求图确实有 inline vectors 且量化启用，然后构造两个打分器：`FilteredScorer::new` 传 `Some(quantized_vectors)` 作为 `link_scorer_filtered`（量化码当"链接向量"用于图游走），`vector_storage.build_raw_scorer` 作为 `base_scorer`（原始向量当"基础向量"用于最终精排）。图搜索用 `SearchScorers::WithVectors` 把两者一起传进去。注意这里 `ef = max(ef, oversampled_top)` 但 `top` 传的是原始 `top`（不是 oversampled_top）——内联向量路径在图内就用原始向量精排了，不需要额外放大候选数。若这条路径不可用（如 ACORN 算法未实现、无内联向量），闭包返回 `None`，回退到普通图搜索。

### 第八步：普通图搜索的打分器构造

普通路径 `construct_search_scorer` 把 `quantized_vectors` 传给 `FilteredScorer::new`。当它是 `Some` 且有量化副本时，`FilteredScorer::new` 的 `raw_scorer` 分支走 `quantized_vectors.raw_scorer(query)`——量化打分器；为 `None` 时走 `vectors.build_raw_scorer(query)`——原始打分器。图搜索用量化打分器游走、收集 `oversampled_top` 个候选，随后 `postprocess_search_result` 用原始打分器重排。图内近似、图外精确，两层分工清晰。

### 第九步：重打分的核心——传 None 排除量化器

`postprocess_search_result` 的第一步是再算一次 `quantization_enabled`。`default_rescoring` 从量化存储取默认值；`rescore = quantization_enabled && params.quantization.rescore.unwrap_or(default_rescoring)`。只有 `rescore` 为真才进入精排分支：构造一个 `FilteredScorer::new(vector.to_owned(), vector_storage, None::<&Q>, None, point_deleted)`——第三个参数明确传 `None`，即**不含量化器**。这行代码是"重打分回取原始向量"的直接证据：精排打分器只看 `vector_storage`（原始向量），量化副本在这一步被刻意排除。

### 第十步：精排里的过滤与打分

精排`FilteredScorer` 虽然排除了量化器，但仍带 `point_deleted` 删除位图。`score_points` 先做批量过滤检查：`filters.check_batched(point_ids, Select::Matches, Rest::Discard)` 返回匹配数 `n`，若传了 `limit` 取较小值，`point_ids.truncate(n)` 就地裁掉不合格候选——注释明确说这个入参会被改写。然后 `score_points_unfiltered` 用原始 `RawScorer` 对这些行号算精确分，`scores_buffer` 按需扩容，最后 `zip(point_ids, scores)` 产出 `(idx, score)` 迭代器。重打分阶段的过滤主要是删除检查（payload 过滤已在粗筛做过），但保留这一层保证被删除的候选不会因并发删除而漏出。

### 第十一步：排序、反转与截断

精排收集完 `Vec<ScoredPointOffset>` 后，`postprocess_search_result` 依次调 `search_result.sort_unstable()`（按 `score` 升序）与 `search_result.reverse()`（变成降序，最近邻在前），最后 `search_result.truncate(top)`。这三步完成"从 oversampled_top 个候选里取分数最高的 top 个"。若 `rescore` 为假，跳过精排整段，直接 `truncate(top)`——把粗筛的前 top 个（按粗分顺序）返回。注意粗筛结果本身也是有序的（TopK 维护），所以不重打分时截断即返回粗排 TopK。

### 第十二步：不启用量化时的行为

当 `is_quantized_search` 为 false（无量化副本、`ignore=true` 或 `exact=true`），`get_oversampled_top` 返回原 `top`，粗筛不放大；`postprocess_search_result` 里 `rescore = false`（因为 `quantization_enabled` 为 false），跳过精排分支，只做 `truncate(top)`。此时搜索路径与没开量化时完全一样——量化参数被整体忽略。这是"参数存在但不起作用"的正确语义：用户设了 `exact=true` 就不该有任何量化开销。

### 第十三步：候选不足的退化

`truncate(top)` 的语义是"若长度大于 top 则截到 top，否则原样保留"。所以当粗筛返回的候选数少于 `top`（小库、强过滤、`oversampling` 虽放大但总点数本就不足），最终返回的列表就短于请求数。源码没有补点逻辑：不会为了凑够 K 去扫全库或降低距离阈值。这是量化在极小数据集上的退化行为——用户会看到"请求 100 只返回 12"，而不是报错或补齐。理解这一点对调试"为什么量化后返回数变少"很关键。

### 第十四步：成本模型与参数选择

重打分的成本近似线性于候选数 `oversampling × top`：每个候选要回取原始向量算一次浮点距。若原始向量在磁盘（Cold 存储），每候选还叠加一次读盘——`QuantizedQueryScorer` 用 `hw.vector_io_read` 记账，精排的 `RawScorer` 同样要读原始向量。所以 oversampling 的选择是召回与延迟的权衡：倍数从 1 增到 2 通常能补回大部分量化误差，继续增大到 4、8 收益递减而成本持续涨。默认 `None`（=1.0，不放大）意味着"用量化就别重打分，除非量化类型默认要求"，把成本决策交给用户或量化类型。

### 第十五步：rescore 默认值与量化类型的耦合

`default_rescoring` 让参数与量化类型耦合。Binary 一位量化误差极大，默认 `true`——不精排几乎不可用。TQ 的 1/1.5/2 位同理（码太粗），4/8 位默认 `false`。Scalar/PQ 默认 `false`，因为码相对精确，额外精排的边际收益小。这个耦合意味着同样的查询参数在不同量化类型上行为不同：`rescore=None` 在 Binary 段上会精排、在 Scalar 段上不会。理解这一点才能解释"为什么同样的 limit 在不同集合上延迟差很多"。

### 第十六步：rescore 与 hnsw_ef 的独立性

`hnsw_ef` 控制图搜索波束宽度，`oversampling` 控制候选放大。两者在 `search_with_graph` 里通过 `ef = max(ef, oversampled_top)` 相互作用：oversampling 抬高 ef 下限，但用户显式给的更大 ef 仍然生效。反过来，设了很大的 `hnsw_ef` 但 `oversampling=1` 且 `rescore=false`，图内会搜很多候选、但最终只按粗分截 top——搜得多不代表精排多。两个旋钮管的是不同阶段，不被此替代。

### 第十七步：重打分不限候选数，删除检查留到最后

`postprocess_search_result` 调精排打分器时，传给 `score_points` 的 `limit` 是 `0`。`FilteredScorer::score_points` 的约定是 `limit == 0` 表示不截断——它先用 `filters.check_batched(point_ids, Select::Matches, Rest::Discard)` 批量过滤，返回匹配数 `n`，只有 `limit != 0` 才取 `n.min(limit)` 并 `truncate`。传 0 意味着"粗筛捞回多少就精排多少"，重打分阶段不再二次裁剪候选数——裁剪统一留给最后的 `truncate(top)`。这个细节保证 oversampling 放大的候选全部参与精排，不会因为中间层的 limit 而打折。删除检查仍在这一步执行：即便粗筛时点还活着，若并发删除在粗筛与精排之间发生，`not_deleted_checker` 也会把它挡掉。

### 第十八步：graph-with-vectors 依赖 scorer_bytes 可用性

`search_with_vectors` 内联路径能否启用，除了"图含内联向量 + 量化启用"，还要过两道 `scorer_bytes()` 检查：`link_scorer_filtered.scorer_bytes()` 与 `base_scorer.scorer_bytes()` 都返回 `Some` 才行。任一为 `None`（打分器不支持按字节打分）就返回 `Ok(None)`，整条内联路径作废，回退到普通图搜索。这个设计说明两条路径不是简单的高低配，而是能力探测：内联路径要求"量化码与原始向量都能编码成字节序列供图内核直接比对"，只有满足条件时才省掉图外重打分。对不支持字节化的量化类型，系统自动回到"图内近似 + 图外精排"的普适路径。

### 第十九步：取消检查贯穿粗筛与重打分

oversampling 放大候选意味着更多计算，长查询更需要能被中途取消。Plain 路径把 `query_context.is_stopped()` 得到的 `is_stopped` 传给 `peek_top_iter`/`peek_top_visible`，扫描过程中定期检查；HNSW 路径把 `is_stopped` 放进 `GraphSearchArgs` 传给图游走。重打分阶段 `postprocess_search_result` 本身没有 `is_stopped` 参数——它假定粗筛已把候选缩到可控规模，精排这批候选是必要的收尾。这种分层让取消检查出现在最耗时的大规模扫描阶段，而不侵入精排的热循环。对 oversampling 很大的查询，取消能否及时响应主要看粗筛阶段的检查频率。

### 第二十步：排序用 sort_unstable 而非稳定排序

`postprocess_search_result` 用 `sort_unstable()` 而不是 `sort()`。分数相同的候选（量化粗分很容易并列，尤其二值量化）在排序后顺序不保证稳定。这对最终 TopK 意味着：同分候选谁进 TopK 是由实现决定的，用户不应依赖同分点的返回顺序。选不稳定排序是为了省掉稳定排序的额外开销——在 oversampling 放大后的上千候选上，这个开销不小。qdrant 用这个选择表明：分数相同时的顺序不构成 API 契约，召回的正确性以分数为准，不以并列项的排列为准。

### 第二十一步：两级检索的取舍没有普适最优解

把 oversampling 与 rescore 放在一起看，它们共同定义了"用多少额外计算换多少召回"。倍数从 1 增到 2 通常能补回大部分量化误差，继续增大到 4、8 则收益递减而成本持续上涨；rescore 从关到开能纠正排序，但 Cold 存储上每候选多一次读盘。最优值取决于向量维度、量化类型、原始向量驻留档、过滤选择性与延迟预算，没有一条公式能覆盖所有组合。这正是 qdrant 把两个旋钮都留在每次查询参数里的原因：延迟敏感的在线检索可设 `oversampling=1`、`rescore=false` 追求极速，召回敏感的离线评测可设大倍数并强制精排。理解"参数由场景决定"而不是"存在最佳默认值"，是用好量化重打分的最后一道认知关。

## 一次操作里数据怎么变

一个已开量化的段，查询 `top=10`、`oversampling=2.0`、`rescore=true`：

| 步 | 动作 | 数据状态 | 结果 |
|---|---|---|---|
| 0 | 参数解析 | `ignore=false`、`rescore=Some(true)`、`oversampling=Some(2.0)` | 旋钮就位 |
| 1 | 判定 | `is_quantized_search`：有副本、非 ignore、非 exact | 走量化 |
| 2 | 放大 | `get_oversampled_top` → `2.0 × 10 = 20` | 候选目标 20 |
| 3 | 粗筛 | 量化码累加近似分，TopK 留前 20 | 20 个粗排候选 |
| 4 | 精排开关 | `rescore = true && Some(true)` | 启用重打分 |
| 5 | 精排 | `FilteredScorer` 传 `None`，按行号取原向量精算 20 个 | 精确分 |
| 6 | 排序 | `sort_unstable` + `reverse` | 降序 20 个 |
| 7 | 截断 | `truncate(10)` | 返回 Top-10 |

第 2 步的 20 是"目标候选数"，不是保证数——若粗筛只找到 12 个，第 7 步 `truncate(10)` 返回 10 个（够）；若只找到 6 个，返回 6 个（不够也不补）。第 5 步只重算这 20 个候选的精确距，不重扫全库，这正是两级检索省成本的地方。

### 换成 HNSW 路径会怎么变

同样的 `top=10`、`oversampling=2.0`，在图索引上第 2 步算出 20 后，`ef` 被抬到至少 20（用户给更大 ef 则取更大值），`graph.search` 的 `top` 也传 20，图游走收集 20 个候选。若走 graph-with-vectors 内联路径，`graph.search` 的 `top` 反而传原值 10——图内已用原始向量当 base scorer 精排，不需要额外放大。第 5～7 步在普通图路径里与 Plain 一致（图外精排 + 截断），在内联路径里则被图搜索内部的双打分器吸收，`postprocess_search_result` 仍会跑一遍，但粗分已是精确分，重排只是确认顺序。

### 关闭重打分会怎么变

若 `rescore=false`（Scalar 段的默认），第 5 步整段跳过：粗筛的 20 个候选按粗分 `truncate(10)` 返回前 10 个。延迟明显下降（不回取原始向量、不精算），但那 10 个的顺序是码域近似序——量化误差可能把真正的第 1 名排到第 3。这就是 `rescore` 旋钮的全部作用：用一次额外的精排换取排序正确性。对 Binary 段，默认 `rescore=true`，用户若强行设 false 就要接受一位码的粗糙排序。

### 为什么先放大再精排而不是反过来

顺序不能换：只有先在码域用廉价近似分把候选池圈定，精排才有明确的、远小于全库的计算范围。反过来先精排全库就退回精确搜索，失去了量化的意义；只粗排不精排则留下误差。两级检索的精髓正在于"用便宜的方法做宽筛选、用昂贵的方法做窄确认"——oversampling 控制宽筛选留多少，rescore 控制窄确认做不做。候选池越小越省，但太小会漏掉真近邻；候选池越大越稳，但精排成本越高。这一对矛盾没有普适最优解，所以 qdrant 把两个旋钮都暴露给用户，让延迟敏感的检索与召回敏感的检索各取所需。

<figure class="wiki-viz" data-viz="qdrant-overscore-shortage-fork" data-kind="flow-chart" data-title="候选不足时的截断与补齐分叉：候选够 K 才截取，不够按现有返回"></figure>

## 关键取舍

**召回 vs 延迟。** 倍数越大，真近邻越可能进候选池、召回越高，但精排候选数与倍数成正比，Cold 存储上还要逐候选读盘。默认 1.0 把权衡留给用户。

**默认重打分按类型。** Binary/低位 TQ 默认精排（码太粗），Scalar/PQ 默认不精排（码够准）。同一参数在不同量化类型上延迟不同，这是有意的误差感知设计。

**图内近似 vs 内联精排。** 普通 HNSW 用量化码游走、图外精排；graph-with-vectors 路径用量化码当链接向量、原始向量当基础向量，图内就完成精排，因此 `top` 不再放大。两条路径的 oversampling 语义不同。

**放大候选 vs 放大 ef。** Plain 只放大候选池；HNSW 还要 `ef = max(ef, oversampled_top)` 才能"搜到"那么多候选。忽略 ef 联动会让 oversampling 在图索引上失效。

**截断不补齐。** `truncate(top)` 只截不补，小库/强过滤下返回数可能少于 K。这是简洁性优先的取舍，避免为凑数引入全库回退。

## 边界与常见误解

- **以为 oversampling 保证召回。** 不保证。它只提高真近邻进入候选池的概率；没进候选池的近邻重打分也救不回。
- **以为倍数越大越好。** 错。精排成本线性上涨，Cold 存储上还要读盘，超过拐点收益递减。
- **以为重打分用量化打分器。** 错。`postprocess_search_result` 传 `None::<&Q>`，精排只看原始向量。
- **以为候选不够会补齐到 K。** 不会。`truncate(top)` 只截不补，小库上可能返回更少。
- **以为 `rescore=None` 就是不重打分。** 不绝对。Binary/低位 TQ 默认 `default_rescoring()=true`，`None` 时仍会精排。
- **以为 `ignore=true` 还会放大候选。** 不会。`is_quantized_search` 否决后 `get_oversampled_top` 返回原 `top`。
- **以为 oversampling 小于 1 会缩候选。** 不会。函数内 `> 1.0` 才放大，否则返回原 `top`；校验层也要求 ≥1.0。
- **以为设了大 hnsw_ef 就等于精排更多。** 不是。ef 管图搜索宽度，rescore 管精排；两者独立。
- **以为图路径与 Plain 路径的 top 放大一样。** 不一样。普通图搜索 top 传 `oversampled_top`，graph-with-vectors 路径 top 传原 `top`。
- **以为 `exact=true` 只是不用重打分。** 它否决整个量化路径：不放大、不重打分、用原始向量搜索。
- **以为 `truncate` 会补点。** 不会，它按定义只做截断；候选不足是合法退化，调用方若需要固定条数得自己在上层处理。
- **以为 oversampling 是全局开关。** 它是每次查询的参数，可对同一集合的不同请求设不同倍数；默认值是 `None`（不放大），不是写死的倍数。
- **以为 `ignore` 与 `exact` 等价。** `ignore` 只让量化打分器不参与，但仍可能走 HNSW 图；`exact` 通常意味着放弃索引近似、走精确扫描。两者在 `is_quantized_search` 里都是否决位，但影响范围不同。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/index/vector_index_search_common.rs` | `is_quantized_search` / `get_oversampled_top` / `postprocess_search_result` | 量化判定、候选放大、精排与截断三步核心 |
| `lib/segment/src/types.rs` | `QuantizationSearchParams` | ignore/rescore/oversampling 三参数与默认值 |
| `lib/segment/src/index/plain_vector_index/read_view/search.rs` | `search` | Plain 路径的粗筛与后处理串联 |
| `lib/segment/src/index/hnsw_index/hnsw/read_view/search.rs` | `search_with_graph` | HNSW 的 ef/top 放大与 graph-with-vectors 双打分器 |
| `lib/segment/src/index/hnsw_index/point_scorer.rs` | `FilteredScorer::new` / `BatchFilteredSearcher` | 量化/原始打分器分派与批量过滤打分 |
| `lib/segment/src/vector_storage/quantized/quantized_vectors/accessors.rs` | `default_rescoring` | 按量化类型给出默认重打分开关 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`vector_index_search_common.rs`、`types.rs`、`point_scorer.rs` 的直接出处。
- [Qdrant 量化文档](https://qdrant.tech/documentation/guides/quantization/)：oversampling、rescore、ignore 的用户侧配置说明与示例。

## 与主核 / AI 的关系

主核（`engine/db/`）若要实现"近似粗筛 + 精确重打分"的两级检索，这一页提供五条可迁移的经验。

1. **两级检索把召回上限交给候选数。** 真近邻没进候选池就救不回，所以 oversampling 决定的候选数是召回的天花板。给 agent 设计近似检索时，先算清楚"候选数如何决定上限"，再调精排。
2. **精排要显式排除近似打分器。** `None::<&Q>` 是意图的编码表达。给 agent 写精排阶段时，用类型或参数保证"精排只看原始数据"，别让它偷偷复用粗排器。
3. **默认开关按误差特性分类。** Binary/低位 TQ 默认精排、Scalar/PQ 默认不精排，是误差感知的设计。给 agent 设默认参数时，按数据类型的误差特性给不同默认值，而不是一刀切。
4. **放大候选要连带放大搜索宽度。** HNSW 的 `ef = max(ef, oversampled_top)` 说明：只放大候选目标却不放大搜索宽度，图索引上就搜不到那么多候选。给 agent 写两级检索时，检查每一级是否都需要联动调整。
5. **截断不补齐是明确的取舍。** `truncate` 只截不补、小库返回更少，是可接受的退化。给 agent 定边界行为时，明确"候选不足时怎么办"，别默认它会自动补齐。
