---
project: qdrant
feature: bm25-full-text-scoring
title: BM25 全文打分：k1 饱和与 b 长度惩罚
page_type: feature
schema_version: 2
refs:
  - path: lib/bm25/src/lib.rs
    symbols: [Bm25Params, Bm25, Bm25Error, SparseEmbedding, embed_query, embed_document, term_frequency, token_id, DEFAULT_K1, DEFAULT_B, DEFAULT_AVG_DOC_LEN]
  - path: lib/segment/src/index/field_index/full_text_index/inverted_index/bm25/mod.rs
    symbols: [Bm25Params, Bm25Query, Bm25Term, Bm25Accept, doc_norm, term_score_with_norm, upper_bound, normalizes_length, TermCursors]
  - path: lib/segment/src/index/field_index/full_text_index/inverted_index/bm25/top_k.rs
    symbols: [score_top_k, score_dense, ON_DISK_BLOCK, HEAP_MIN_ESSENTIAL, DENSE_MIN_POSTINGS_PER_DOC]
  - path: lib/segment/src/index/field_index/full_text_index/full_text_index_read.rs
    symbols: [fill_text_statistics, score_bm25, FullTextIndexRead]
  - path: lib/segment/src/data_types/query_context.rs
    symbols: [TextFieldStats, TextQueryContext, fancy_idf, QueryContext]
  - path: lib/segment/src/index/field_index/full_text_index/bm25_embedder.rs
    symbols: [Bm25Embedder, Bm25EmbedderConfig, UnknownLanguage]
---

# BM25 全文打分：k1 饱和与 b 长度惩罚

## 先讲个场景

一个文档集合里每条点存着标题与正文，全文索引已经把文本切成词项、建好了倒排桶。用户敲进 `"quick brown fox"`，希望按相关度从高到低拿到文档，而不是简单返回"含这些词"的集合。这时候光靠倒排桶的交集不够——桶只告诉你"在不在"，不告诉你"有多相关"。一篇反复出现 `quick` 的短文，通常比一篇只提一次 `quick` 的长文更相关；但也不能让一篇把 `quick` 堆一百次的文档无限排上去。BM25 就是给这个"有多相关"定分的函数：它按每个查询词项在文档里的词频、文档长度与语料平均长度算一个分，再把各词项的分加起来。

调分的人会碰到三个旋钮：`k1`、`b`、`avg_doc_len`。`k1` 管词频饱和——词频从 1 涨到 2 加分明显，从 50 涨到 51 几乎不加分；`b` 管长度惩罚——文档越长，同样的词频被压得越狠；`avg_doc_len` 是语料里文档的平均长度，作为"多长算长"的基准。理解这一页，要抓住三件事：单项分数公式长什么样、三个参数各自改变公式的哪一项、以及 qdrant 为什么把语料统计（IDF 与平均长度）放在跨段的查询上下文里算，而不是让每段各算各的。

<figure class="wiki-viz" data-viz="qdrant-bm25-term-accumulate-steps" data-kind="step-machine" data-title="BM25 逐词项累分到总分的计算推进"></figure>

## 一句话职责

用 `Bm25Params` 的 `k1`、`b`（稀疏嵌入侧还有 `avg_doc_len`）对词频做饱和、对文档长度做归一化：单项贡献是 `idf · tf · (k1+1) / (tf + norm)`，其中 `norm = k1·(1-b+b·len/avg)` 只依赖文档本身。段内打分把各命中词项的贡献求和得到文档相对查询的 BM25 分，`score_top_k` 再用 MaxScore 上界跳过不可能进 Top-k 的词项。这套公式让"重复出现"有价值但有上限，让"长文档"不因体量白占便宜，同时把 IDF 与平均长度留给跨段统计决定，保证同一文档无论落在哪个段分数都一致。

## 机制是什么

### 它解决什么

**第一，给词频设上限。** 朴素的词频打分让 tf 线性增长，堆词就能刷分。BM25 的单项贡献是 `idf · tf · (k1+1) / (tf + norm)`：分子分母都含 tf，tf 趋于无穷时分逼近 `idf · (k1+1)`，也就是 `upper_bound`。`k1` 出现在 `norm = k1·(1-b+b·len/avg)` 里，决定分母随 tf 增长多快——`k1` 越大饱和越慢，词频影响越持久；源码注释给常规值 1.2。

**第二，按文档长度惩罚。** 长文档天然含更多词，若不归一化就占便宜。`doc_norm` 里的 `1-b+b·len/avg` 随 len 线性上升：`b=0` 时长度项恒为 1，完全不惩罚；`b=1` 时长度项等于 `len/avg`，完全按相对长度惩罚；常规 `b=0.75` 是折中。len 等于平均值时长度项为 1，文档不吃亏也不占便宜。

**第三，把 IDF 与 avgdl 当作外部输入。** 同一词项在不同段落的 `TokenId` 是各段词表分配的局部编号，但 IDF 必须在整个分片上按字符串统计才有意义。qdrant 先把查询词的文档频率 `df`、文档数 `N` 与总词数汇总进 `TextFieldStats`，再由 `TextQueryContext::idf` 与 `avg_doc_len` 提供语料级统计量；段内打分只负责套公式。这样同一文档无论落在哪个段，分数都一样。

### 它不解决什么

- **不决定词项集合。** 分词、停用词、词干由 `Tokenizer` 负责（见 f52）；BM25 拿到的是已经 tokenize 好的词，符号 `token_id` 只把字符串映射成 u32。
- **不学权重。** IDF 是语料统计的直接函数 `fancy_idf(N, df)`，不是训练出来的模型参数。
- **不做模糊匹配。** 拼错的词是独立词项，只有含同样拼写的文档才命中。
- **不把参数存进索引。** 段内 `Bm25Params` 的注释明确写"request-time parameters: they are not part of the index"，改 `k1`/`b` 不触发重建。
- **不替代向量检索。** 它是文本通道的打分函数；稠密路仍走 HNSW，两路结果要靠融合层合并。

### 上下游是谁

- **配置层**：`lib/bm25/src/lib.rs` 的 `Bm25Params`（k1/b/avg_doc_len 三个 f64）与 `Bm25EmbedderConfig`（k/b/avg_len）；`lib/segment/.../bm25/mod.rs` 的段内 `Bm25Params`（k1/b 两个 f32）。
- **统计层**：`data_types/query_context.rs` 的 `TextFieldStats`、`TextQueryContext`、`fancy_idf`；`full_text_index_read.rs` 的 `fill_text_statistics` 负责逐段收统计。
- **打分层**：`Bm25Query` 的 `doc_norm`/`term_score_with_norm`/`upper_bound`，`top_k.rs` 的 `score_top_k` 与 `score_dense` 做 Top-k 选择与 MaxScore 剪枝。
- **嵌入层**：`bm25_embedder.rs` 的 `Bm25Embedder` 把文本直接变成稀疏向量，供"BM25 即稀疏向量"那条入路使用。

<figure class="wiki-viz" data-viz="qdrant-bm25-tf-saturation-curve" data-kind="curve-plot" data-title="词频增加时 BM25 单项得分饱和曲线"></figure>

## 数据结构长什么样

### 两套 Bm25Params：嵌入侧三参数，段内两参数

`lib/bm25/src/lib.rs` 的 `Bm25Params` 有三个 f64：`k1`、`b`、`avg_doc_len`，常量 `DEFAULT_K1=1.2`、`DEFAULT_B=0.75`、`DEFAULT_AVG_DOC_LEN=256.0`。`validate` 要求 `k1` 有限且非负、`b` 在 `[0,1]`、`avg_doc_len` 有限且严格为正（它是除数），否则返回 `Bm25Error` 的三个变体之一。这是"BM25 向量化"那条路的参数：文本经 `Bm25Embedder` 直接编成 `SparseVector`，三个参数都在本地算分时用。

段内 `inverted_index/bm25/mod.rs` 的 `Bm25Params` 只有 `k1`、`b` 两个 f32，默认同样是 1.2/0.75，注释写明 avgdl 由 `Bm25Query.avg_doc_len: Option<f32>` 携带——因为语料平均长度是分片级统计，不是请求参数。它的 `validate` 限制更强：`k1` 必须有限非负、`b` 必须在 `[0,1]`，原因是 MaxScore 剪枝依赖"单项分数不超过 `idf·(k1+1)`"这个上界；参数越界会让分母小于 tf，分数突破上界，剪枝就会错删该进 Top-k 的文档。

### SparseEmbedding 与 token_id

`SparseEmbedding` 只有两列：`indices: Vec<u32>` 与 `values: Vec<f32>`。`token_id(token)` 用 murmur3 32 位哈希后取 `unsigned_abs`（即 `|i32|` 再转 u32），注释强调这是 wire 格式，改动会破坏已入库的 BM25 稀疏向量的兼容。`embed_query` 对每个不同词取权重 1.0，下标排序去重；`embed_document` 走 `term_frequency` 把权重换成 TF 分。注意 BM25 公式为文档侧预加权重，查询侧保持单位权重，打分时由倒排索引做点积式累分。

### Bm25Term、Bm25Query 与 Bm25Accept

`Bm25Term` 是"一个查询词项在一段内的解析结果"：`token_id` 是段局部编号，`idf` 是语料级逆文档频率。`Bm25Query` 把 `terms: Vec<Bm25Term>`、`params: Bm25Params` 与 `avg_doc_len: Option<f32>` 打包：`new` 时按 token_id 排序去重（重复查询词只算一次，这套实现没有查询词频因子），再按 idf 升序排——因为剪枝上界是 `idf·(k1+1)`，按 idf 排就是按上界排。`Bm25Accept` 装三样东西：可见性掩码 `visible`（删除、deferred、影子点）、外层过滤 `filter`、以及嵌套数组场景下"元素归属哪个中心点"的 `element_point`；它实现 `ConditionChecker`，让打分前先挡掉不该计分的点。

### TextQueryContext 与统计量

`TextFieldStats` 按字段存 `df: HashMap<String, usize>`、`documents`（即 IDF 公式里的 N）、`total_tokens: Option<u64>`（avgdl 的分子）。`TextQueryContext::idf(term)` 用 `fancy_idf(N, df) = ln((N-df+0.5)/(df+0.5)+1)` 并对 0 取 max——倒排桶会保留已删点导致 df 可能超过 N，钳零避免负 IDF。`avg_doc_len()` 用总词数除以文档数；只要有一个段没记录长度，`total_tokens` 就变 None，整段查询退化成 `b=0`。`QueryContext::merge_statistics` 把各段并行填好的克隆按字段相加，得到分片级统计。

### TermCursors：打分的游标抽象

`TermCursors` trait 是 `top_k.rs` 与具体索引后端之间的缝：每个查询词项一个游标，只会前进，提供 `current`、`advance`、`tf`、`seek`、`posting_len`、`term_at_a_time`。不可变段与磁盘段从 `term_frequencies.dat` 按 posting 顺序读 tf；可变段把文档存成有序 token id，第一次访问某文档时把各查询词的词频数一遍缓存起来。这条抽象让同一份打分驱动跑在三种存储形态上。

<figure class="wiki-viz" data-viz="qdrant-bm25-params-matrix" data-kind="matrix-grid" data-title="k1、b 与 avg_doc_len 三参数作用对照矩阵"></figure>

## 怎么实现的

### 第一步：把查询词解析成语料级统计请求

分片收到文本查询后，`SegmentsSearcher::score_bm25` 先调 `init_text_query_context` 建 `QueryContext`，把查询词（已由 tokenizer 处理过）作为 `terms` 播进 `init_text_stats`。这一步只登记"要统计哪些词"，还没有数值。注释反复强调 seeded terms 必须已经 tokenize 过：解析只是词表查找，未分词的字符串在所有段都查不到，df 保持 0，会得到最大的 IDF。

### 第二步：逐段收集文档频率、文档数与总词数

`fill_text_statistics` 在每个段上跑：先用 `for_each_token_id` 把词字符串解析成该段的 `TokenId`，再对每个词取 `posting_len` 累加进 df。若查询指定了 IDF 语料过滤 `corpus`，它不是简单数整段——而是先用 `doc_len_batch` 找出语料里真正带 token 的点，按词项选择"批量 check_match"还是"建 BitVec 位图再过滤 posting"两条路径，避免为冷索引逐点发随机读。收尾用 `add_segment(documents, total_tokens)` 把本段的文档数与总词数交上去。

### 第三步：并行汇总统计

`QueryContext` 为每个段克隆一份未填充上下文并行填，填完由 `merge_statistics` 把 df、documents、total_tokens 逐字段加回原上下文。任一段不记录长度就把 `total_tokens` 置 None，进而让 `avg_doc_len()` 返回 None。这一步是"同一文档在哪段分数都一样"的物理保证：IDF 与 avgdl 来自全分片，而不是段内局部。

### 第四步：构造段内 Bm25Query

每段拿自己的 `TokenId` 与语料 IDF 拼 `Bm25Term`，调 `Bm25Query::new(terms, params, avg_doc_len)`。构造函数做三件事：`params.validate()` 守住剪枝上界的定义域；检查每个 idf 有限非负；按 token_id 排序去重后再按 idf 升序排。`normalizes_length()` 决定长度归一化是否启用——只有 `b>0` 且有有效 avgdl 时才启用，否则文档长度项恒为 1。

### 第五步：算每个文档的长度归一项

`doc_norm(doc_len)` 返回 `k1·(1-b+b·len/avg)`，一个文档只算一次。若未启用长度归一化就返回 `k1` 常量。把这一项提到文档级是关键优化：否则每个 posting 都要重算一遍除法。它同时是公式里唯一依赖 len 的部分——`b` 与 `avg_doc_len` 只通过这一项起作用，`k1` 则同时出现在这里和分子 `(k1+1)`。

### 第六步：算单项贡献并累加

`term_score_with_norm(idf, tf, norm) = idf · tf · (k1+1) / (tf + norm)`。对一篇候选文档，驱动把命中的各词项 tf 依次取出来，用同一个 norm 逐项算分再求和。词频饱和在这里发生：tf 从 1 到 2 时 `2(k1+1)/(2+norm)` 相对 `1(k1+1)/(1+norm)` 涨幅明显，tf 很大时分母里的 tf 主导，增量趋近于 0。这就是"堆词刷不上去"的数学原因。

### 第七步：MaxScore 剪枝跳过不可能进 Top-k 的词项

`score_top_k` 先算 `prefix[i] = Σ upper_bound(term_0..i)`，维护一个大小 limit 的最小堆与当前阈值 threshold（堆顶分数）。当某文档当前分加上剩余弱词项的上界仍不超过 threshold 时，后面的词项不用再取 posting——它们已经变成 non-essential，只在"有可能翻盘"时用 `seek` 单独查一次。上界 `idf·(k1+1)` 不需要额外存数据，这正是第四步校验参数定义域的原因。`first_essential` 只增不减，保证游标单向前进。

### 第八步：候选按块 gather、过滤、取长度

磁盘段的 posting 可能落在远端，`score_top_k` 以 `ON_DISK_BLOCK=128` 为一块先收集候选，再一次性 `doc_lens` 块取长度、`accept.check_batched` 批量过过滤。块内某词项中途变成 non-essential 也仍产出候选直到块结束——这最多多算一块候选，但不会丢结果，因为阈值只升不降、剪枝只会变严。过滤失败的候选在块内按文档序压实，保证非 essential 词项的 seek 仍单调。

### 第九步：长查询走稠密路径

当词的 posting 总数相对文档数足够大（`postings / doc_count ≥ DENSE_MIN_POSTINGS_PER_DOC=0.5`，且后端 `term_at_a_time()` 为真），`score_dense` 改走"按词扫一遍"：每个窗口（`DENSE_WINDOW=1<<14`）开一个分数数组，逐 posting 累分，不用游标堆也不用剪枝，复杂度 `O(postings + doc_count)`。长短两条路产出相同排序：文档按升序进堆，相等分数按 idx 打破平局（`into_ranking` 用 `total_cmp` 加 idx 排序，不依赖堆内部顺序）。

### 第十步：Top-k 汇总与去重

`score_top_k` 返回段内 limit 个 `ScoredPointOffset`，`SegmentsSearcher::score_bm25` 把各段的 limit 结果放进 `BatchResultAggregator`，先 `update_point_versions` 按版本号去掉同 id 的旧副本，再取全局 Top-k。这里没有采样：每段都被要求返回完整的 limit，避免高版本点被低版本段的截断挤掉。

### 第十一步：稀疏嵌入路的三参数打分

另一条入路不需要全文索引：`Bm25Embedder::new` 用 `Bm25EmbedderConfig` 的 `k`/`b`/`avg_len`（默认 1.2/0.75/256）构造 `bm25::Bm25`，`embed_query` 给每个不同词权重 1.0，`embed_document` 用 `term_frequency` 把每个词的 TF 分写进 `SparseEmbedding`，再直接当稀疏向量入库。这条路的 `avg_doc_len` 是配置里的固定常量而非语料实时统计——语料变化后要重算嵌入才准，这也是它与段内实时打分的核心差别。

### 参数取舍的量化直觉

把三项放在一起看更清楚：固定 `b=0.75`、`avg=256`，一篇 256 词的文档长度项为 1，一篇 1024 词的长文长度项为 `0.25+0.75·4=3.25`，同样 tf=5 时分母从 `5+1.2` 变成 `5+3.9`，长文单项分大约掉三成。再把 `k1` 从 1.2 调到 2.0，饱和上限从 `2.2·idf` 抬到 `3·idf`，高频词获得更大区分度，但也更容易被堆词利用。调参的实质是在"想让重复出现多值钱"与"想压住长文档优势"之间选点。

## 一次操作里数据怎么变

### 一次跨分片的 BM25 查询会把数据搬成什么样

把整条链路看成一条流水线更清楚。请求进来时只有一个文本字符串与一组 BM25 参数；`init_text_query_context` 把它变成登记了查询词的 `TextFieldStats` 空壳；每个段在其上累加本段的 df、文档数与总词数，merge 之后它变成带语料统计量（N、df、avgdl）的 `QueryContext`；接着它按段分叉：每段拿自己的词表把字符串词解析成 `TokenId`，与语料 IDF 拼成 `Bm25Query`，打分得到一段内的 limit 个 `ScoredPointOffset`；最后所有段的结果被按版本号去重、取全局 Top-k，再回 payload 填原文。注意中间没有采样：每段都返回完整的 limit，否则一个高版本点可能因为所在段的截断而丢失。

### 一篇文档被反复命中的词

`"quick quick quick brown"` 在 256 词文档里：`quick` 的 tf=3，单项分 `idf·3·2.2/(3+1.2)=1.571·idf`；tf=1 时是 `idf·1·2.2/(1+1.2)=1·idf`。词频翻三倍，分数只涨 57%，而不是三倍——饱和发生了。若文档长到 1024 词，`norm=1.2·3.25=3.9`，tf=3 的分降到 `idf·6.6/6.9=0.957·idf`，长度惩罚把堆词收益又吃掉一部分。

### 换一个 b 值

同一批文档把 `b` 设为 0：`normalizes_length()` 返回 false，`doc_norm` 恒为 `k1`，文档长度完全不参与打分，长文档不再吃亏，短文档也不再被偏爱，排序完全由词频和 idf 决定。把 `b` 设为 1：长度项变成 `len/avg`，一篇长度只有平均值一半的文档 norm 降到 `1.2·0.5`，同样的词频下分数近乎翻倍，短文被明显抬高。把 `b` 设在默认的 0.75 则是折中：长度既要管，又不能管得太狠。注意 `b` 是请求参数，改它不需要重建索引——这是段内 BM25 与分词器配置的本质区别，后者改了词项空间就必须重建倒排。

### 查询词全是停用词

查询文本经 tokenizer 后词项集为空（见 f52），`parse_text_query` 返回 None，不会构造 `Bm25Query`。若强行传空 terms，`score_top_k` 在 `term_count==0` 时直接返回空向量。BM25 不会对空查询退化成全库打分。

### 语料里某个段没记录文档长度

`merge_statistics` 把 `total_tokens` 置 None → `avg_doc_len()` 返回 None → `Bm25Query` 的 avg 为 None → `normalizes_length()` 为 false → 所有文档按平均长度处理，等效于 `b=0`。这是降级而非报错：宁可丢掉长度维度，也不让一个缺统计的段拖垮整次查询。

## 关键取舍

**饱和强度 vs 堆词抗性。** `k1` 大让高频词更有区分度，但也给"重复堆词"留了空间；`k1` 小则词频几乎不起作用，退化为"出现就算一次"。默认 1.2 是信息检索领域的经验折中。

**长度惩罚 vs 短文档偏置。** `b` 大压住长文档天然优势，但会系统性偏爱短文；`b=0` 公平对待长度，却让长文档靠体量刷分。段内实现用 `b>0 && avg>0` 双条件决定是否启用归一化，把"没有可靠 avgdl"的场景直接退化掉。

**剪枝速度 vs 参数自由度。** MaxScore 依赖"单项分数有上界"，所以段内 `validate` 把 `k1`、`b` 限制在窄定义域内；换来的是长查询可以跳过大量无关 posting。稀疏嵌入侧的 `Bm25Params` 因为不做剪枝，只要求参数"不产生 NaN"，限制更松。

**按文档打分 vs 按词打分。** 短查询 posting 稀疏，按文档走游标 + 剪枝省计算；长查询 posting 覆盖大半段，剪枝失效，稠密路径按词扫反而更快。两条路的门槛是 `postings/doc_count ≥ 0.5`，这是源码在 BEIR 数据集上实测出的拐点。

**实时统计 vs 固定 avg_len。** 段内打分每次查询都收语料统计，能反映当前数据分布；稀疏嵌入路把 avg_len 固化在配置里，算嵌入便宜但语料漂移后会失准。

## 边界与常见误解

- **以为 `k1`、`b` 改动要重建索引。** 不用。段内 `Bm25Params` 的注释明确是 request-time 参数；索引里存的是词项、posting 与长度，不含打分参数。要重建的是 tokenizer 配置（词项空间变了才重建）。
- **以为稀疏嵌入侧的 `avg_doc_len` 也是段内参数。** 不是。段内 `Bm25Params` 只有 k1/b 两字段，avgdl 由 `Bm25Query` 从跨段统计带进来；只有 `bm25` crate 的嵌入侧三参数版本才有 avg_doc_len 字段。
- **以为词频越高分越高、没有上限。** 有上限。单项分逼近 `idf·(k1+1)`，这是 MaxScore 剪枝的理论基础；参数越界让这个上界失效，所以 `validate` 会拒绝。
- **以为 IDF 在每段各算各的。** 不是。`TokenId` 是段局部的，但 IDF 用字符串词在 `TextFieldStats` 上跨段汇总，保证同文档不同段同分。
- **以为重复查询词会多次加分。** 不会。`Bm25Query::new` 按 token_id 排序去重，这套实现没有查询词频因子；稀疏嵌入侧 `embed_query` 也 sort_unstable + dedup。
- **以为 `b=1` 就是完全归一化。** 长度项变成 `len/avg`，但 norm 里还乘了 k1，分数仍受饱和影响；`b=0` 才是彻底关掉长度维度。
- **以为 df 一定小于 N。** 不一定。不可变与磁盘段保留已删点的 posting，df 可能超过 N，`TextQueryContext::idf` 用 `.max(0.0)` 把负 IDF 钳零。
- **以为 BM25 分与余弦分能直接相加。** 不能。量纲不同，混合检索要先做分布归一化或用倒数秩融合——这是融合层的工作，不是 BM25 自身的。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/bm25/src/lib.rs` | `Bm25Params` / `Bm25` / `term_frequency` / `token_id` | 嵌入侧三参数、TF 公式与词项哈希 |
| `lib/segment/src/index/field_index/full_text_index/inverted_index/bm25/mod.rs` | `Bm25Query` / `doc_norm` / `term_score_with_norm` / `upper_bound` | 段内打分公式、长度归一与剪枝上界 |
| `lib/segment/src/index/field_index/full_text_index/inverted_index/bm25/top_k.rs` | `score_top_k` / `score_dense` | MaxScore 剪枝与稠密打分两条路径 |
| `lib/segment/src/index/field_index/full_text_index/full_text_index_read.rs` | `fill_text_statistics` / `score_bm25` | 逐段收统计与组装段内查询 |
| `lib/segment/src/data_types/query_context.rs` | `TextFieldStats` / `TextQueryContext` / `fancy_idf` | 跨段统计量、IDF 与 avgdl |
| `lib/segment/src/index/field_index/full_text_index/bm25_embedder.rs` | `Bm25Embedder` / `Bm25EmbedderConfig` | 文本直接编成 BM25 稀疏向量 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`lib/bm25/src/lib.rs` 与 `inverted_index/bm25/` 的直接出处。
- [Okapi BM25 定义](https://en.wikipedia.org/wiki/Okapi_BM25)：k1、b 与 IDF 公式的经典背景。
- [MaxScore 算法](https://en.wikipedia.org/wiki/MaxScore)：段内剪枝所依赖的上界求和思想。

## 与主核 / AI 的关系

主核（`engine/db/`）要给 agent 的文档检索加 BM25 排序，这一页给出四条可迁移经验。

1. **把打分参数与索引结构解耦。** `k1`/`b` 是请求参数，改它们不重建索引；tokenizer 与词表才是索引的一部分。这样调参可以按需迭代，不必重写数据。
2. **语料统计必须全局统一。** IDF 与 avgdl 用字符串词跨段汇总，保证同文档不同段同分；按段局部统计会让排序随数据分布漂移。
3. **参数校验要守住算法假设。** MaxScore 剪枝依赖"单项分数有上界"，`validate` 把 k1/b 限制在定义域内；放宽参数看似灵活，实则悄悄破坏剪枝正确性。
4. **为长查询准备另一条路径。** posting 覆盖率高时剪枝失效，稠密累分反而更快；两条路径产出相同排序，切换门槛用实测拐点定。
