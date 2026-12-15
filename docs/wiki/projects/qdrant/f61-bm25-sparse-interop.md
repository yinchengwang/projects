---
project: qdrant
feature: bm25-sparse-interop
title: BM25 向量即稀疏向量：sparse 与 bm25 互通
page_type: feature
schema_version: 2
refs:
  - path: lib/bm25/src/lib.rs
    symbols: [Bm25, Bm25Params, SparseEmbedding, token_id, embed_query, embed_document, term_frequency]
  - path: lib/segment/src/index/field_index/full_text_index/bm25_embedder.rs
    symbols: [Bm25Embedder, Bm25EmbedderConfig, UnknownLanguage, embed_query, embed_document, to_sparse_vector]
  - path: lib/inference/src/local_model.rs
    symbols: [LocalModelName, is_local_model, infer_local, parse_bm25_config]
  - path: lib/segment/src/segment/mod.rs
    symbols: [Segment, VectorData, vector_data]
  - path: lib/collection/src/collection/query.rs
    symbols: [FusionInternal, rrf_scoring, score_fusion, ScoreFusion]
  - path: lib/shard/src/query/planned_query.rs
    symbols: [RescoreStages, collection_level, recurse_prefetches]
  - path: lib/segment/src/common/reciprocal_rank_fusion.rs
    symbols: [rrf_scoring, DEFAULT_RRF_K]
---

# BM25 向量即稀疏向量：sparse 与 bm25 互通

## 先讲个场景

你有一个商品集合，既存了语义向量（能理解"轻便的运动鞋"和"适合跑步的跑鞋"语义相近），又想支持关键词检索（精确命中"耐克 Air 270"这个型号）。传统做法是搭两套系统：一套向量数据库跑 ANN，一套搜索引擎跑 BM25，查完再把两边的 TopK 拼起来。维护成本高，数据还要双向同步。

qdrant 的做法把这件事压缩进一个集合：BM25 文本本身可以变成一条 `SparseVector` 直接入库——和手工构造的稀疏向量走完全相同的 `VectorStorageEnum`、倒排索引与 `SearchContext`。你也可以不预存，改用 `qdrant/bm25` 这个本地推理模型在查询时把文本现算成稀疏向量。稠密向量与稀疏向量在同一个段里各存一份、各建各的索引，查询时稠密路和稀疏路各召回一路，最后用 RRF 或 DBSF 融合成一份结果。

理解这一页要抓住三点：文本怎么变成一条稀疏向量（词到下标用什么映射）、"预存"与"现算"两条入路分别依赖什么、以及为什么混合查询必须是两路召回再融合而不是在一个索引里混着排。前四点讲的是"BM25 如何借用稀疏向量这套基础设施"，最后一点讲的是"借用之后为什么结构没变"。

## 一句话职责

把 BM25 文本嵌入产出成与普通稀疏向量同构的 `SparseVector`（下标是词哈希、值是词频权重），让文本既能通过 `qdrant/bm25` 现算成查询向量、也能预存成文档向量，与稠密向量同库共存，混合查询各查一路再用 RRF/DBSF 融合。

## 机制是什么

### BM25 的输出本来就是稀疏向量

`lib/bm25` 是一个纯计算 crate，源码注释第一句就写明"Compute-only crate: no qdrant types, no tokenizer pipeline"。它不做分词、不认识集合、不碰存储，只接收分好词的 tokens，输出一个 `SparseEmbedding`：

```rust
pub struct SparseEmbedding {
    pub indices: Vec<u32>,  // 词的 u32 下标
    pub values: Vec<f32>,   // 对应权重
}
```

这个结构和 `SparseVector` 的 `indices`/`values` 两列完全同构。`bm25_embedder.rs` 里的 `to_sparse_vector` 只是把 `SparseEmbedding` 拆开再原样装进 `SparseVector`：

```rust
fn to_sparse_vector(e: SparseEmbedding) -> SparseVector {
    let SparseEmbedding { indices, values } = e;
    SparseVector { indices, values }
}
```

没有任何字段变换——这就是"BM25 向量即稀疏向量"最字面的含义。它一旦变成 `SparseVector`，后面就完全复用前几页讲的稀疏基础设施：`VectorStorageEnum` 的分派、下标排序与差分打包落盘、倒排表、`SearchContext` 按批次累分。BM25 没有为自己造一套索引，而是把自己翻译成了稀疏向量这套"通用语言"。

### 词到下标：murmur3 哈希再取绝对值

`token_id` 把任意词字符串映射成稳定的 u32：

```rust
pub fn token_id(token: &str) -> u32 {
    (Murmur3::hash(0, token.as_bytes()) as i32).unsigned_abs()
}
```

用 murmur3 32 位哈希而不是维护一张全局词表，好处是无状态、分布式各节点对同一个词算出同一个下标、不需要同步词表。源码注释特意说明它"Wire-compatible with qdrant's existing BM25 sparse vectors"——这保证新嵌入与历史数据相容。`unsigned_abs()` 把 i32 的负哈希折成正数，代价是正负哈希会撞到同一个下标（极少数词会碰撞），但 BM25 是近似检索，这点碰撞可接受。

哈希下标是无序的（词"apple"的哈希可能大于"zebra"），所以 `embed_query` 在去重后显式 `indices.sort_unstable()`。这与稀疏向量"下标必须有序"的上游契约对齐——前面讲过 `insert_vector` 只用 `debug_assert` 断言有序，BM25 这条入路在源头就把序排好，让落盘与倒排构建可以放心假设。

### 查询权重与文档权重不同

`Bm25` 提供两个嵌入方法，语义不同：

- `embed_query`：每个唯一 token 权重恒为 `1.0`，只做哈希、排序、去重。查询词不带词频信息——用户不会重复输入同一个词三次来表达"更重要"。
- `embed_document`：每个 token 带 BM25 词频权重。它先统计词频 `tf`，再用公式 `tf_weight = n*(k1+1) / (k1*(1-b+b*doc_len/avg_doc_len) + n)` 计算，其中 `n` 是词在本文出现次数，`doc_len` 是本文 token 数。这就是经典的 k1 饱和与 b 长度惩罚：词频越高权重越大但饱和，文档越长权重被压得越低（防止长文档靠堆词占便宜）。

注意它用的是 `BTreeMap<u32, f32>` 收集结果——按哈希下标有序，天然满足稀疏向量的有序要求。文档长度归一化的分母里 `avg_doc_len` 来自配置（默认 256），不是当前集合实测——这让嵌入可以脱离集合独立进行（embedding 阶段还没看到语料）。

<figure class="wiki-viz" data-viz="qdrant-bm25-sparse-token-transform" data-kind="graph-relate" data-title="文本到BM25稀疏向量到倒排的转换关系图"></figure>

## 数据结构长什么样

### Bm25Params 三个超参数

`Bm25Params` 只有三个字段：`k1`（词频饱和，默认 1.2）、`b`（长度归一化，默认 0.75）、`avg_doc_len`（预期平均文档长度，默认 256）。`validate` 拒绝非法值：`k1` 必须有限且非负、`b` 必须在 `[0,1]`、`avg_doc_len` 必须有限且严格为正（它是除数）。这组默认值就是 BM25 的经典约定。`Bm25EmbedderConfig` 在它之上加了文本预处理字段：`tokenizer`、`language`、`lowercase`、`ascii_folding`、`stopwords`、`stemmer`、`min_token_len`、`max_token_len`——这些字段的形状与公开的 `qdrant/bm25` 推理模型 options 对象一致。

### Bm25Embedder 的两个字段

```rust
pub struct Bm25Embedder {
    bm25: bm25::Bm25,
    tokenizer: Tokenizer,
}
```

它把纯计算的 `Bm25` 与本 crate 的文本预处理管线 `Tokenizer` 组合起来。源码注释明确说这样"stopwords, stemming and language defaults behave the same as in the full-text index"——BM25 嵌入用的分词、停用词、词干化与全文索引完全一致。这点很关键：如果嵌入与全文索引用不同的分词规则，同一个词会被映到不同 token，检索就对不上。

`embed_query` 用 `tokenize_ranking_query` 分词，`embed_document` 用 `tokenize_doc`。两者在 Word/Whitespace/Multilingual 分词器下相同（测试 `parity_with_legacy_flow` 验证了逐字节一致）；在 Prefix 分词器下，查询走老流程、文档故意用完整 n-gram 集合，两者有意不同（测试 `prefix_tokenizer_query_parity_doc_diverges` 验证了这一点）。

### UnknownLanguage 的两条策略

`UnknownLanguage::Reject` 遇到不支持的语言直接报 `UnsupportedLanguage`；`Legacy` 保留旧行为——关掉默认词干化与停用词、打一条弃用警告。历史上 `language: "none"` 会静默同时关闭两者，这个 hack 已弃用但仍容忍。测试 `reject_unrecognized_language` 与 `legacy_unrecognized_language_disables_stemming_and_stopwords` 分别锁定了两种策略的行为。

### 本地推理模型入口

`lib/inference/src/local_model.rs` 里，`LocalModelName::from_str` 把 `"qdrant/bm25"` 与 `"bm25"` 都识别为本地模型。`is_local_model` 让调用方知道不必转发给远程推理服务。`infer_local` 在收到文本输入后按推理类型分：`InferenceType::Update`（写入）走 `bm25.embed_document`，`InferenceType::Search`（查询）走 `bm25.embed_query`，产出的 `SparseEmbedding` 被包成 `VectorPersisted::Sparse`。这就是"经 Bm25Embedder 从文本现算"的接口落点——写入时算一次存进去，查询时另算一次当查询向量。

### 段内稠密与稀疏各存一份

`Segment` 结构里 `vector_data: HashMap<VectorNameBuf, VectorData>` 按向量名存每一路，每个 `VectorData` 含 `vector_index`、`vector_storage`、`quantized_vectors`。稠密向量名与稀疏向量名是两个 key，各自持有自己的 `VectorStorageEnum` 与索引。稀疏那一路走到前面讲的 `SparseMmap`/`SparseVolatile`/`EmptySparse`，稠密那一路走 HNSW 或 Plain。两路在同一个段里并存，但数据、索引、打分路径各不相干。

### 从文本到落盘的完整字段链

把前面几节串起来，一条 BM25 文档向量从文本到落盘要经过这些字段形态：

| 阶段 | 形态 | 下标 | 值 |
|---|---|---|---|
| 分词后 | `Vec<Cow<str>>` | token 字符串 | — |
| `Bm25::embed_document` | `SparseEmbedding` | u32（`token_id` 哈希） | f32（TF 权重） |
| `to_sparse_vector` | `SparseVector` | `Vec<DimId>` | `Vec<DimWeight>` |
| `StoredSparseVector::from` | `StoredSparseVector` | `Vec<u8>`（`delta_pack`） | `Vec<DimWeight>` |
| 建倒排 | `IndicesTracker` | 段内 `DimOffset` | 权重进 PostingList |

每一阶段的下标与值都成对出现、按下标有序：`SparseEmbedding` 由 `BTreeMap` 保证有序，`SparseVector` 继承这个顺序，`StoredSparseVector` 再 `double_sort` 一次并差分打包。这条链上没有任何"BM25 专属"的存储或索引结构——BM25 的贡献只在第二阶段产出权重，之后的形态与手工稀疏向量逐字相同。理解这条链，就理解了为什么"BM25 向量即稀疏向量"不是比喻而是实现事实。

<figure class="wiki-viz" data-viz="qdrant-bm25-sparse-arch-layers" data-kind="arch-layers" data-title="稠密路与稀疏路在同段并存的架构分层图"></figure>

## 怎么实现的

### 预存路径：文本在写入时变成稀疏向量

用户在点里放文本字段并用 `qdrant/bm25` 模型声明一个稀疏向量。写入请求进 `infer_local`，`parse_bm25_config` 把 options 反序列化成 `Bm25EmbedderConfig`，`Bm25Embedder::new` 构建模型，按 `InferenceType::Update` 调 `embed_document`。文本经过分词、停用词过滤、词干化后变成 tokens，再经 `Bm25::term_frequency` 算出每个词的 TF 权重，`to_sparse_vector` 装成 `SparseVector`，最后包成 `VectorPersisted::Sparse` 写入。这条路径的权重依赖配置里的 `avg_doc_len`，不依赖集合实测语料——因为嵌入发生在写请求里，那时还看不到全集合。

### 现算路径：文本在查询时变成稀疏向量

查询请求带文本与同一个模型，`infer_local` 按 `InferenceType::Search` 调 `embed_query`。分词后每个唯一词权重为 1.0，`to_sparse_vector` 装成查询向量。这条路径不落盘、不建索引——它只是一个短查询向量，可以直接喂给稀疏索引的 `SearchContext` 去扫倒排表。两条路径共享同一个 `Bm25Embedder`，所以写入与查询的分词口径一致；差别只在 `embed_document` 带 TF 权重、`embed_query` 用单位权重。

### 落盘与倒排：完全复用稀疏基础设施

一旦产出 `SparseVector`，后续与手工稀疏向量毫无区别：`insert_vector` 经预处理保证有序，`StoredSparseVector::from` 把下标提升 u64、排序、`delta_pack` 差分打包写进 blobstore；`IndicesTracker` 把全局词哈希下标映射成段内 offset，建倒排表；查询时 `SearchContext` 按批次累分、TopK 阈值筛选。BM25 没有在数据路径上留下任何专属分支——它的全部贡献就是"产出一条同构的稀疏向量"。

### 混合查询：两路召回再融合

稠密路与稀疏路各查各的：稠密向量走 HNSW 或 Plain 索引得到一组候选，稀疏向量走倒排索引得到另一组。这两组结果作为 prefetch 交给融合层。`planned_query.rs` 里 `ScoringQuery::Fusion` 被归到 `RescoreStages::collection_level`——源码注释写明"Fusion will take place at collection level"，即融合发生在集合层而不是分片层，因为只有集合层才拿到所有分片的中间结果。

`collection/query.rs` 里按融合类型分派：`FusionInternal::Rrf` 调 `rrf_scoring(intermediates, k, weights)`，`FusionInternal::Dbsf` 调 `score_fusion(intermediates, ScoreFusion::dbsf_weighted(weights))`。RRF 按名次取倒数秩累加，DBSF 先做分布归一化再加权求和——两者都不要求两路分数同量纲，这正是混合查询必须"各查一路再融合"的原因：稠密余弦分与 BM25 分尺度完全不同，没法直接相加排序。`rrf_scoring` 默认参数 `DEFAULT_RRF_K = 2`。

### 为什么不是在一个索引里混着排

稠密索引（HNSW）依赖向量间的几何距离做图的近邻搜索，稀疏索引依赖词项倒排做精确匹配——两者的数据结构和打分函数都不兼容。硬塞进一个索引要么牺牲几何近邻、要么牺牲词项精确匹配。分成两路、各用最合适的索引、最后按名次或归一化分数融合，是代价最低的方案。这也解释了为什么段里 `vector_data` 是一个按名字索引的 map，而不是单一索引结构。

<figure class="wiki-viz" data-viz="qdrant-bm25-sparse-corpus-diff" data-kind="state-diff" data-title="预存BM25向量与查询时现算的语料依赖差异图"></figure>

## 一次操作里数据怎么变

### 建集合并声明两路向量

声明一个稠密向量 `dense`（如 768 维、Cosine）和一个稀疏向量 `sparse`（可选配 `modifier`，见上一页），稀疏向量用 `qdrant/bm25` 模型做文本嵌入。段构造时 `vector_data` 里出现两个 key：稠密那一路按配置建 HNSW 或 Plain 存储，稀疏那一路按段的可写性走 `SparseMmap` 或 `EmptySparse` 占位。两路互不干扰。

### 写入一条带文本的点

文本字段交给 `qdrant/bm25` 模型，`infer_local` 用 `embed_document` 现算出文档稀疏向量：分词→停用词过滤→词干化→哈希成下标→统计词频→按 k1/b/avg_doc_len 算 TF 权重。产出的 `SparseVector` 排序后落进稀疏存储、登记进词项倒排表。稠密向量（若也由模型产出或用户直接给）单独落进稠密存储、加入 HNSW 图。此时文本不再是检索时的负担——它已被翻译成两路数值向量。

### 查询"轻便运动鞋"

文本查询交给 `embed_query`：分词后每个词权重 1.0，得到查询稀疏向量。稠密路把同一查询（或另一段文本）转成稠密向量做 HNSW 近邻搜索，得到按余弦相似度排的候选；稀疏路拿 BM25 查询向量扫倒排表，得到按 BM25 分排的候选。两路各自返回 TopK（prefetch）。

### 融合成一份结果

集合层拿到两路中间结果，`Fusion::Rrf` 按每个点在各路的名次算倒数秩并累加，或 `Dbsf` 先归一化再加权求和。融合后按融合分重排、应用 score_threshold 与 offset，返回给用户。用户看到的是一份结果，背后是两套索引各司其职——这就是"混合检索"在 qdrant 里的完整数据路径。

### 换用预存向量查询

如果选择不预存、只在查询时现算，那么写入时省掉一次嵌入与落盘，但查询时仍要算 BM25 查询向量——这一步无论如何都要做。真正的差别在文档侧：预存把文档的词频权重固化在入库时的配置下，现算方案若语料或分词配置变了需要重算整批文档向量。两条路产出的都是 `SparseVector`，检索路径完全相同。

## 关键取舍

**预存 vs 现算。** 预存把文档 BM25 向量固化下来（写入时算一次），查询只需算一个短查询向量；代价是配置或分词规则变更要重写文档向量。现算则把文档向量也放到查询时生成——索引本身还是倒排表，但文档侧的权重口径更灵活。两条路共用同一套稀疏基础设施，切换不碰存储与索引接口。

**词哈希 vs 全局词表。** `token_id` 用 murmur3 哈希，无状态、分布式一致、不需要同步词表；代价是正负哈希折 absolut 时可能碰撞，少数词会共享下标。BM25 是近似检索，这点误差可接受；换来的是极简的分布式部署。

**k1 饱和与 b 长度惩罚。** `embed_document` 用词频公式让高频词权重饱和、长文档权重被压低，避免靠堆词刷分。这两个参数是 BM25 的核心旋钮，`Bm25Params::validate` 保证它们合法（`b` 在 `[0,1]`、`avg_doc_len>0`）。

**RRF vs DBSF 融合。** RRF 只看名次、不看分数，对两路尺度完全不同的分数天然免疫，也不需要训练权重；DBSF 先做分布归一化再加权，能利用分数本身的强弱信息，但对分布假设更敏感。两者都在集合层做，因为只有那里拿得到跨分片的完整中间结果。

## 边界与常见误解

- **误解：BM25 在 qdrant 里是一套独立于稀疏向量的索引。** 不是。BM25 先把文本翻译成 `SparseVector`（`to_sparse_vector` 只是字段搬运），之后完全复用稀疏存储、倒排索引与 `SearchContext`。BM25 没有专属索引分支。

- **误解：查询向量带 TF 权重。** `embed_query` 给每个唯一词的权重恒为 1.0，只有 `embed_document` 带 TF 权重。查询词频不表达重要性，所以被刻意忽略。若想强调某个词，应调整 modifier（上一页）或融合权重，而不是重复输入。

- **误解：词下标是递增分配的整数。** 是 murmur3 哈希（再 `unsigned_abs`），无序且可能碰撞。`embed_query`/`embed_document` 因此都显式排序以满足稀疏向量的有序契约。不要假设下标连续或按字典序。

- **误解：`avg_doc_len` 来自集合实测。** 它来自配置（默认 256），嵌入阶段看不到集合语料。这与全文索引里从统计得到的 `avgdl` 不同——BM25 嵌入是为脱离集合独立运行而设计的。

- **误解：BM25 嵌入的分词与全文索引可能不同。** `Bm25Embedder` 刻意复用本 crate 的 `Tokenizer`，注释保证 stopwords/stemming/language 默认行为与全文索引一致。但 Prefix 分词器下查询与文档的 token 集合有意不同（测试锁定了这一行为），写文档时要清楚。

- **误解：融合在分片层做。** `planned_query.rs` 明确把 `ScoringQuery::Fusion` 归为 `collection_level` 重打分，因为只有集合层聚合了所有分片的中间结果。分片各自只返回候选，不做融合。

- **边界：`qdrant/bm25` 与 `bm25` 都被识别为本地模型。** `LocalModelName::from_str` 把两者都映射为 Bm25，不需转发远程推理服务。非文本输入（Image/Object）会被 `infer_local` 拒绝。

## 源码落点

| 职责 | 路径 | 关键符号 |
|---|---|---|
| BM25 纯计算与词哈希 | `lib/bm25/src/lib.rs` | `Bm25`、`Bm25Params`、`SparseEmbedding`、`token_id`、`embed_query`、`embed_document` |
| 文本到稀疏向量桥接 | `lib/segment/src/index/field_index/full_text_index/bm25_embedder.rs` | `Bm25Embedder`、`Bm25EmbedderConfig`、`to_sparse_vector`、`UnknownLanguage` |
| 本地模型推理入口 | `lib/inference/src/local_model.rs` | `LocalModelName`、`is_local_model`、`infer_local` |
| 段内多向量并存 | `lib/segment/src/segment/mod.rs` | `Segment`、`VectorData`、`vector_data` |
| 融合分派 | `lib/collection/src/collection/query.rs` | `FusionInternal`、`rrf_scoring`、`score_fusion` |
| 融合层级 | `lib/shard/src/query/planned_query.rs` | `RescoreStages`、`collection_level` |

## 参考

- [Qdrant 官方文档：混合查询与稀疏向量](https://qdrant.tech/documentation/concepts/hybrid-queries/)
- [Qdrant 官方：qdrant/bm25 推理模型](https://qdrant.tech/documentation/guides/inference/#qdrantbm25)
- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)
- [Reciprocal Rank Fusion 论文](https://plg.uwaterloo.ca/~gvcormac/cormacksigir09-rrf.pdf)

## 与主核 / AI 的关系

这一页对应主核（多模态数据库内核 `engine/db/`）里"多种索引各存各的、查询层统一融合"的思路：稠密路与稀疏路在同一段里像两张独立的索引表，谁也不改谁的数据结构，靠上层融合拼成一份结果。对 AI 工程而言，BM25 与稠密向量同库是最实用的组合——纯向量检索对精确型号、专有名词召回差，纯关键词检索对语义相近表达无能为力，两者互补。qdrant 的做法给出一个可借鉴的形态：把一种检索范式"翻译"成另一种通用载体（文本→稀疏向量），复用同一套存储与索引基础设施，而不是为新范式另起炉灶。要留意的是词哈希碰撞与分词一致性——在 RAG 管线里，如果写入端与查询端用了不同的分词器或语言配置，BM25 这一路会静默失效，且很难从结果层面察觉。
