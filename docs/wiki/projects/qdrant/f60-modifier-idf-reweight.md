---
project: qdrant
feature: modifier-idf-reweight
title: Modifier 稀疏变换：IDF 词权再加权
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/data_types/modifier.rs
    symbols: [Modifier, None, Idf]
  - path: lib/segment/src/data_types/query_context.rs
    symbols: [fancy_idf, VectorQueryContext, remap_idf_weights, is_require_idf, QueryIdfStats, IdfScopeStats]
  - path: lib/segment/src/index/sparse_index/sparse_vector_index/read_view/search.rs
    symbols: [search, remap_idf_weights]
  - path: lib/segment/src/index/sparse_index/sparse_vector_index/read_view/idf.rs
    symbols: [fill_idf_statistics, fill_global_idf_statistics, fill_corpus_idf_statistics, CorpusPoints, collect_corpus_points]
  - path: lib/shard/src/query/query_context.rs
    symbols: [init_query_context, init_query_context_with_stopping_flag, check_idf_required]
  - path: lib/collection/src/collection_manager/segments_searcher/query_context.rs
    symbols: [prepare_query_context, Modifier]
  - path: lib/segment/src/types.rs
    symbols: [SparseVectorDataConfig, IdfParams, IdfCorpusParams, SearchParams]
---

# Modifier 稀疏变换：IDF 词权再加权

## 先讲个场景

你在一个文档集合里搜「量子计算」。多篇文档都包含「计算」这个词，只有两篇包含「量子」。如果每篇文档的每个词权重都一视同仁地按出现次数累加，那么「计算」这个满地都是的词会把分数顶得很高，「量子」这个真正有判别力的词反而被淹没。你希望罕见词被抬高、常见词被压低——这正是逆文档频率（IDF）要做的事。

考虑一个具体的场景：集合里有一千篇文档，"量子"只出现在 4 篇里，"计算"出现在 850 篇里。查询「量子计算」时，如果不做变换，两个词的贡献都是裸权 × 文档词权，"计算"的广泛命中让它主导分数；开启 IDF 后，"量子"的查询权被放大约 5.5 倍，"计算"被压到约 0.16 倍，排序立刻转向真正稀有的那两篇文档。这就是 IDF 在检索里最核心的价值——用文档频率反推词的判别力。

qdrant 把这件事做成一个稀疏向量配置开关：`Modifier` 枚举只有 `None` 与 `Idf` 两个值。声明 `modifier: Idf` 后，写入的词权保持原样落盘，查询时再根据"当前集合里每个词出现在多少文档中"给查询向量的每个下标乘一个 IDF 权重。注意这里有一个很多人会搞错的点：**变换只发生在查询侧**，不是写入侧也乘一遍。源码里 `modifier.rs` 的注释写得很清楚——"weight modification ... will be applied to sparse vectors at query time"。所谓"两侧走同一变换"，指的是写入时存的词权定义与查询时统计的词频口径必须一致（同一个词下标空间、同一个语料范围），而不是两侧都执行一次乘法。这一页讲清楚 `Modifier` 控制什么、IDF 权重怎么算、统计从哪来，以及为什么这个设计让语料范围可以随查询变化。

## 一句话职责

用 `Modifier` 枚举声明稀疏向量是否启用 IDF 变换：`None` 原样打分，`Idf` 在查询时按集合内文档频率给查询向量每个下标乘上 `fancy_idf(n, df)`，让常见词降权、罕见词升权，语料范围由 `IdfParams` 决定（全局或过滤后的 corpus）。

## 机制是什么

### Modifier 只有两个枚举值

`lib/segment/src/data_types/modifier.rs` 全文只有十几行，核心是：

```rust
pub enum Modifier {
    #[default]
    None,
    Idf,
}
```

它派生了 `Deserialize`、`Serialize`、`JsonSchema`、`Copy`、`Default`，`#[serde(rename_all = "snake_case")]` 让 API 里写成 `"idf"`。默认 `None`——不开启任何词权变换。它不参与存储形态选择，也不是 `Distance` 的一种，只是一个"要不要在查询时重加权"的布尔语义（用枚举而非 bool 是为了将来能加别的变换类型）。

在配置层，`Modifier` 挂在 `SparseVectorParams { index, modifier }` 里，类型是 `Option<Modifier>`。两个段的稀疏配置若 modifier 不同，`SparseVectorDataConfig::check_compatible` 会返回 "Incompatible configs: expected sparse vector modifier ..."，因为 modifier 改变打分语义，不能在同一集合里混用。

### 变换只发生在查询侧，而且只改查询向量

这是理解这一页的关键。`SparseVectorIndexReadView::search` 在真正搜索前检查 `query_context.is_require_idf()`。若成立，它把查询向量 clone 一份，用 `transform` 闭包把 `VectorInternal::Sparse(sparse)` 的 `sparse.values` 交给 `remap_idf_weights(&sparse.indices, &mut sparse.values)` 改写，然后用改写后的向量调 `search_query`；否则用原向量直接搜。

被写入和落盘的文档向量权重**始终原样**——上一页讲的 `StoredSparseVector` 只做下标排序与差分打包，没有一步乘 IDF。所以一次点积的实际含义是 `Σ (query_weight × idf(term)) × stored_weight`。IDF 因子只挂在查询那一边，数学上等价于给每个词项统一放缩，不改变排序语义的相对性，但省掉了给全库文档向量重写的成本。

### IDF 公式：fancy_idf 的对数衰减

`remap_idf_weights` 对每个 `(index, weight)`：

```rust
let n = indexed_vectors as DimWeight;
let df = self.idf.and_then(|idf| idf.get(index)).copied().unwrap_or(0);
*weight *= fancy_idf(n, df as DimWeight);
```

`fancy_idf(n, df)` 的实现只有一行：

```rust
pub fn fancy_idf(n: DimWeight, df: DimWeight) -> DimWeight {
    ((n - df + 0.5) / (df + 0.5) + 1.).ln()
}
```

这是维基百科给出的"advanced IDF"公式，用 0.5 平滑了 `df` 为 0 或接近 `n` 的边界。含义：文档总数 `n` 固定时，`df` 越小（词越罕见），比值越大，对数越大；`df` 接近 `n`（词几乎出现在每篇文档），比值趋近 0，加 1 后取对数趋近 0。源码注释明确说它"should account for corner cases when df and n are small or zero"。注意它**没有** `.max(0.0)`——BM25 文本打分路径里的调用才取 max。稀疏 IDF 路径直接用原始值；由于公式里有 `+1` 和平滑项，正常语料下结果非负。

某个词在语料里从没出现过（`df = 0`）时，`idf.get(index)` 返回 `None`，代码 `unwrap_or(0)`，于是乘的是 `ln((n+0.5)/0.5 + 1)`，一个很大的值。但这个词也不会命中任何倒排表，所以不会真的贡献分数。

### is_require_idf 的双重门槛

`VectorQueryContext::is_require_idf()` 要求 `self.idf.is_some() && self.indexed_vectors.is_some()` 同时成立。两个字段分别来自"每个词的文档频率表"和"文档总数 N"，缺一个就没法算 IDF，于是整个重加权被跳过，退化为普通点积。这让统计收集失败或尚未填充时有确定的降级行为，而不是算出一半权重。

<figure class="wiki-viz" data-viz="qdrant-modifier-idf-step-weights" data-kind="step-machine" data-title="裸词权经Idf加权变打权重的推进过程"></figure>

## 数据结构长什么样

### Modifier 与两处配置

`Modifier` 同时出现在两个配置结构里：段层的 `SparseVectorDataConfig { index, storage_type, modifier }` 和集合层的 `SparseVectorParams { index, modifier }`（后者定义在 `lib/collection/src/operations/types.rs`，不在 segment crate）。两个段的稀疏配置若 modifier 不同，`SparseVectorDataConfig::check_compatible` 会返回 "Incompatible configs: expected sparse vector modifier ..."，因为 modifier 改变打分语义，不能在同一集合里混用。

集合层的 `update_sparse_vectors_from_other` 在收到更新时，只在 `Some(modifier)` 时覆盖已有值——`None` 表示"这次更新没提 modifier"，不是"要改成 None"。这是 API 层的常见陷阱。段层的 `SparseVectorDataConfig` 则把 `modifier` 存成 `Option<Modifier>`，缺省即不加权。

### IdfParams 的两种形态

搜索参数 `SearchParams` 里有 `idf: Option<IdfParams>`。`IdfParams` 是一个 untagged 枚举，只有两个变体：

```rust
pub enum IdfParams {
    Scope(IdfScope),          // IdfScope::Global —— 全集合统计
    Corpus(IdfCorpusParams),  // { corpus: Filter } —— 过滤语料统计
}
```

`IdfParams::corpus()` 方法把 `Scope(Global)` 映射为 `None`、`Corpus(c)` 映射为 `Some(&c.filter)`——这正是后面播种与 scope 匹配用的语料范围。源码注释强调 corpus 独立于检索过滤条件，通常比检索 filter 更宽：检索 filter 决定"返回哪些点"，corpus 决定"用哪些点算 IDF"。若在没开 modifier 的稀疏向量上带 `idf` 搜索参数，`init_query_context_with_stopping_flag` 直接返回验证错误：`search param idf requires a sparse vector with the idf modifier`。这是刻意的——静默忽略会误导用户以为权重生效了。

### QueryIdfStats 的Scope 结构

`QueryContext` 里维护 `idf_stats: QueryIdfStats`，其形态是：

```rust
pub struct QueryIdfStats {
    pub scopes: Vec<IdfScopeStats>,
}
pub struct IdfScopeStats {
    pub corpus: Option<Filter>,
    pub idf: TinyMap<VectorNameBuf, HashMap<DimId, usize>>,
    pub indexed_vectors: TinyMap<VectorNameBuf, usize>,
}
```

`scopes` 是一个列表而不是单个结构，因为一个批量查询里不同请求可以带不同的 corpus filter。`scope(corpus)` 用 `scope.corpus.as_ref() == corpus` 线性查找匹配的那一项。每个 scope 内部按向量名分表：`idf` 存"某向量名下每个词二维下标 → 文档频率"，`indexed_vectors` 存"某向量名下的文档总数 N"。

### CorpusPoints 的两种语料表示

统计一个 corpus 时，`collect_corpus_points` 先把过滤条件解析成段内点集合，再按大小选表示：

- `CorpusPoints::SortedIds(Vec<PointOffsetType>)`：小语料用有序 id 列表。统计 df 时对查询词的倒排表做 `skip_to` 跳跃，成本随语料大小走，而不是随倒排表长度走。
- `CorpusPoints::Mask(BitVec)`：大语料用稠密位图（此时 id 列表比位图还贵）。统计 df 时遍历倒排表元素，用 `mask.get_bit(element.record_id)` 判断该文档是否在语料里。

这个二分让"租户级 IDF"这类场景不必为小租户扫全表、也不必为大租户存一个巨大 id 列表。两条路径的判定门槛在 `collect_corpus_points` 内部：它先解析过滤条件拿到命中点数，再按点数大小决定用哪种表示，对上层统计逻辑透明。

### VectorQueryContext 的五个字段

查询期真正在用的是 `VectorQueryContext`，它由 `SegmentQueryContext::get_vector_context(vector_name, idf_corpus)` 构造。字段有 `search_optimized_threshold_kb`、`is_stopped`、`idf`、`indexed_vectors`、`deleted_points` 与 `max_sparse_dims`。与 IDF 直接相关的是 `idf`（`Option<&HashMap<DimId, usize>>`，每个词的文档频率）与 `indexed_vectors`（`Option<usize>`，文档总数 N）。这两个都从当前 scope 里按向量名取出；只要有一个是 `None`，`is_require_idf()` 就为假。`max_sparse_dims` 是另一个正交的稀疏近似开关，与 IDF 无关但共用同一个上下文结构。

<figure class="wiki-viz" data-viz="qdrant-modifier-idf-curve" data-kind="curve-plot" data-title="文档频率升高时IDF权值衰减曲线图谱"></figure>

## 怎么实现的

### 第一步：初始化统计作用域

`SegmentsSearcher::prepare_query_context` 调 `init_query_context`，传入一个闭包 `check_idf_required`，闭包读集合配置判断某稀疏向量名的 `modifier == Some(Modifier::Idf)`。`init_query_context_with_stopping_flag` 遍历批量请求，对每个请求取出 `params.idf`，校验"带 idf 参数却没开 modifier"的非法组合，然后从 `idf.corpus()` 得到语料范围，最后用 `query.iterate_sparse` 把查询向量的词下标喂给 `query_context.init_idf(vector_name, idf_corpus, &sparse_vector.indices)`——这一步是"播种"：先把需要统计哪些词登记进去，统计时只算这些词的 df，不扫全词表。

### 第二步：并行收集各段统计

`fill_query_context` 把查询上下文按段 clone，每个段各自填自己的统计再 `merge_statistics` 折叠回来。段的 `fill_query_context` 遍历每个 scope、每个向量名，调 `vector_data.vector_index().fill_idf_statistics(idf, corpus, &is_stopped)`，返回的 `document_count` 累加进 `indexed_vectors`。这样 N 与 df 都是跨段求和的全局值，而不是单段值——这点对多段集合很关键，否则每个小段算出的 IDF 都会失真。

### 第三步：段内统计的分派

`fill_idf_statistics` 在 `SparseVectorIndexReadView` 上实现，按 corpus 分两条：

- 全局：`fill_global_idf_statistics` 把词下标经 `indices_tracker.remap_index` 映射成段内 offset，再用 `inverted_index.posting_list_len_batch` 批量取倒排表长度——热门词的表有多长，df 就是多少。文档总数直接取 `inverted_index.vector_count()`。
- 语料过滤：`fill_corpus_idf_statistics` 先 `collect_corpus_points`，再按 `CorpusPoints` 变体走 mask 遍历或 sorted-ids 跳跃，逐元素累加 `*count += 1`。

两条路径都检查 `check_process_stopped`，让超时取消能生效。

### 第四步：查询时重加权并搜索

拿到填好的上下文后，`SparseVectorIndexReadView::search` 为每个查询向量检查 `is_require_idf()`，clone + `remap_idf_weights` 改写查询权重，再走正常的 `search_query`。`VectorQueryContext` 由 `SegmentQueryContext::get_vector_context(vector_name, idf_corpus)` 构造，它用 `query_context.idf_stats.scope(idf_corpus)` 找到对应 scope，再取该向量名的 `idf` 与 `indexed_vectors` 引用。注意这里传的 `idf_corpus` 必须与播种时一致，否则 `scope()` 查不到，两个字段都是 `None`，`is_require_idf()` 为假，静默退回普通打分。

### 为什么不做写入侧加权

如果在写入时就把 IDF 乘进文档向量，那么语料一变（新文档进来、过滤条件改变）就得重写全库向量，代价极高；而且不同查询带不同 corpus filter 时，同一份存储无法同时满足。把它放在查询侧，只改一个通常只有几十个词的查询向量，就能让语料范围随请求变化——这正是 `IdfParams::Corpus` 能存在的前提。

<figure class="wiki-viz" data-viz="qdrant-modifier-idf-flow" data-kind="flow-chart" data-title="Modifier写入侧与查询侧的分叉流程图"></figure>

## 一次操作里数据怎么变

### 建集合时声明 modifier

创建稀疏向量时给 `SparseVectorParams` 设 `modifier: Some(Modifier::Idf)`。这个字段进集合配置，也进段的 `SparseVectorDataConfig`。段构造不因为 modifier 改变存储形态——稀疏向量照旧走上一页讲的 mmap 存储；modifier 只影响查询期。

### 写入一批文档

文档向量里的词权（例如 TF 值）原样写入，`StoredSparseVector` 按下标排序、差分打包落盘。没有任何一步读 modifier，也没有任何一步乘 IDF。此时磁盘上存的是"裸词权"。两个段若 modifier 不一致，无法通过兼容性检查。

### 发一次带 idf 参数的查询

查询向量带自己的词与裸权重，`SearchParams.idf` 指定全局或某个 corpus filter。这一步有三个关键动作：先校验参数与 modifier 匹配，再从查询词的词下标播种 scope，最后并行收集各段的 df 与 N。每个段用自己的倒排表算出"这些查询词在该段出现于多少文档"，折叠成全局值。若某段的某个词没有对应的倒排表（下标不在段内），`remap_index` 返回 `None`，该词在统计中被跳过——这正是"只统计查询词"带来的省。

### 重加权并打分

`remap_idf_weights` 把查询权乘以 `fancy_idf(N, df)`：罕见的「量子」权重被放大，常见的「计算」被压低。随后 `SearchContext` 按批次扫倒排表累分，返回 TopK。整个过程文档向量没动过——同一份落盘数据，换个 corpus filter 再查一次，会得到不同的 IDF 权重与不同的排序。

### 换一个 corpus 再查

第二次查询带 `idf: Corpus(tenant=a)`。`init_idf` 登记一个 `corpus = Some(filter)` 的新 scope，`fill_corpus_idf_statistics` 只统计租户 a 的点。若租户 a 里「量子」相对更罕见，它的 IDF 更高，排序随之变化。这就是"语料变化后权重要跟着变"的落点——不重写任何文档向量，只换统计口径。

注意 corpus 与检索 filter 是两回事：检索 filter 决定哪些点进入结果，corpus 只决定 IDF 用哪些点做统计。源码注释明确说 corpus "independent of the retrieval filter and is usually broader than it"。所以你完全可以只在租户 a 的文档里算 IDF，却把结果范围放宽到所有租户；反过来也可以窄化。两条 filter 在 `init_query_context_with_stopping_flag` 里分别处理，互不覆盖。代价是每次换 corpus 都要重新收集一遍统计——这正是查询侧加权的成本，换来的是零文档重写与完全的语料灵活性。

## 关键取舍

**查询侧加权 vs 写入侧加权。** 选查询侧：语料范围可随请求变、新文档无需触发全库重写、只改一个短查询向量。代价是每次查询都要先收集一遍 df（虽然只针对查询词、且可并行），不能把加权后的向量缓存起来复用。

**`fancy_idf` vs 朴素 `ln(N/df)`。** 用带 0.5 平滑的 advanced 公式，避免 `df=0` 除零、`df≈N` 时未定义。代价是它比朴素公式稍难心算，且不同库之间公式不统一——qdrant 的稀疏 IDF 与它自己的 BM25 文本打分用的是同一个 `fancy_idf`，所以两条路权重口径一致，这是刻意对齐的。

**SortedIds vs Mask。** 小语料用有序 id 列表 + `skip_to` 跳跃，避免遍历长倒排表；大语料用位图，避免存一个比位图更贵的 id 列表。阈值由 `collect_corpus_points` 决定，两种表示对上层统计逻辑透明。

**modifier 用枚举而非 bool。** 今天只有 `None`/`Idf` 两个值，但留了扩展位；代价是序列化里多一个枚举层，且 `Option<Modifier>` 与默认值的关系（`None` 表示"未指定"）容易和枚举里的 `Modifier::None` 混淆——写配置时务必区分"字段缺失"和"显式关闭"。

## 边界与常见误解

- **误解：写入侧和查询侧都要乘一遍 IDF。** 源码明确只在查询侧乘（`modifier.rs` 注释 "applied ... at query time"，`remap_idf_weights` 只在 `read_view/search.rs` 被调用）。文档向量存的是裸权重。所谓"两侧一致"指的是下标空间与语料口径一致，不是两侧都做乘法。

- **误解：Modifier 有三个枚举值。** `Modifier` 只有 `None` 与 `Idf` 两个。选题里"三型 Modifier"若指枚举值是错的；实际能分出三条路径是因为 `Idf` 又分全局语料与过滤语料，加上 `None`，共三种运行形态。

- **误解：df=0 的词会因为 `unwrap_or(0)` 得到无穷大分数。** 确实会乘一个很大的 `ln((n+0.5)/0.5+1)`，但这个词没有任何倒排条目，不会进入候选集，所以不会真的贡献分数。

- **误解：IDF 值一定非负。** 稀疏路径的 `fancy_idf` 没有 `.max(0.0)`；BM25 文本路径才取 max。正常语料下 `+1` 与平滑保证非负，但不要假设稀疏路径做了钳位。

- **误解：corpus filter 可以随便传， scope 总能找到。** `scope()` 用 filter 精确相等比较，必须与播种时用的 corpus 逐字一致，否则查不到 → `is_require_idf()` 为假 → 静默退回普通打分，不带任何警告。

- **边界：idf 搜索参数与 modifier 不匹配会报错。** 带 `SearchParams.idf` 却没声明 `Modifier::Idf`，`init_query_context_with_stopping_flag` 抛验证错误。这是刻意的严格校验，不是宽松降级。

- **边界：modifier 不匹配的两个段不能共存。** `SparseVectorDataConfig::check_compatible` 会拒绝 modifier 不同的配置，避免同一集合里一半段加权、一半段不加。

## 源码落点

| 职责 | 路径 | 关键符号 |
|---|---|---|
| 枚举定义 | `lib/segment/src/data_types/modifier.rs` | `Modifier`、`None`、`Idf` |
| IDF 公式与重加权 | `lib/segment/src/data_types/query_context.rs` | `fancy_idf`、`remap_idf_weights`、`is_require_idf`、`IdfScopeStats` |
| 查询期调用 | `lib/segment/src/index/sparse_index/sparse_vector_index/read_view/search.rs` | `search`、`remap_idf_weights` |
| 统计收集 | `lib/segment/src/index/sparse_index/sparse_vector_index/read_view/idf.rs` | `fill_idf_statistics`、`CorpusPoints` |
| 上下文播种与校验 | `lib/shard/src/query/query_context.rs` | `init_query_context`、`check_idf_required` |
| 集合层开关 | `lib/collection/src/collection_manager/segments_searcher/query_context.rs` | `prepare_query_context` |

## 参考

- [Qdrant 官方文档：稀疏向量与 IDF Modifier](https://qdrant.tech/documentation/concepts/sparse/)
- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)
- [IDF 公式的进阶形式（Wikipedia）](https://en.wikipedia.org/wiki/Tf%E2%80%93idf)
- [Qdrant 稀疏 IDF 集成测试](https://github.com/qdrant/qdrant/blob/master/lib/collection/tests/integration/sparse_idf_test.rs)

## 与主核 / AI 的关系

这一页对应主核（多模态数据库内核 `engine/db/`）里"打分时统计、存储时裸值"的思路：把依赖全局统计的变换推迟到查询期，避免统计变化触发全量重写。对 AI 工程而言，IDF 是检索引擎里最经典的"用语料统计换排序质量"的手法——RAG 系统里常见的问题是"通用词淹没判别词"，qdrant 的方案给出一个可借鉴的形态：把语料范围做成查询参数（按租户、按时间过滤），让同一个索引服务多种统计口径，而不必为每种口径建一份索引。需要注意的是"两侧口径一致"这条约束：查询词的下标空间必须与写入的文档向量一致，否则 df 统计会张冠李戴——这在多语言、多分词器的 RAG 管线里是高频踩坑点。
