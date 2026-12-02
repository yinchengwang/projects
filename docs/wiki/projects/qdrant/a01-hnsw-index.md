---
project: qdrant
feature: hnsw-index
title: HNSW 图索引与图层搜索
page_type: feature
schema_version: 1
refs:
  - path: lib/segment/src/index/hnsw_index/hnsw.rs
    symbols: [HNSWIndex, HnswIndexOpenArgs, SINGLE_THREADED_HNSW_BUILD_THRESHOLD]
  - path: lib/segment/src/index/hnsw_index/graph_layers.rs
    symbols: [GraphLayersBase, search_on_level, SearchAlgorithm]
  - path: lib/segment/src/index/hnsw_index/graph_layers_builder.rs
    symbols: [GraphLayersBuilder, subgraph_connectivity]
---
## 一句话职责

把 HNSW 分层图装进一个 segment，用「层内 beam 搜索 + 层间贪心下降」把近似最近邻查询压到图上走。

## 机制是什么

HNSW（Hierarchical Navigable Small World）的核心是**多层近邻图**：底层 level 0 是全量点的邻接图，越往上点越稀疏，充当「高速公路」。查询时从最高层的入口点出发，每层用 beam search 找到该层最近点，再下降到下一层，直到 level 0 拿到 top-k。

qdrant 的实现有三个独有面：

- **`HNSWIndex` 是组装者**（`hnsw.rs`，243 行）。它自己不存向量，而是把 `id_tracker`、`vector_storage`、`quantized_vectors`、`payload_index` 四个 `Arc<AtomicRefCell<...>>` 加一个 `HnswGraph` 和 `HnswGraphConfig` 组合起来。`HnswIndexOpenArgs` 就是打开它所需的全部依赖。
- **单图层搜索有两种算法**（`graph_layers.rs`，1075 行）。`SearchAlgorithm` 枚举只有 `Hnsw` 与 `Acorn` 两个值：`search_on_level` 是论文里的常规 beam search（用于 level 0），`search_on_level_acorn` 实现 ACORN-1（同样用于 level 0，靠 2-hop 邻居穿越被过滤掉的点）。
- **建图可并行且可测连通性**（`graph_layers_builder.rs`，1152 行）。`GraphLayersBuilder` 用 `ready_list: BitVec<AtomicUsize>` 标记哪些点已建好，`links_layers` 是 `Vec<LockedLayersContainer>`，每层每点的邻接表用 `RwLock<LinksContainer>` 独立加锁，从而支持 rayon 并行插入。

**关键设计：图中链接与向量分开存**。`HnswGraph::open` 从 `graph.bin` / `links.bin`（常量 `HNSW_LINKS_FILE`）读配置与邻接表，而向量在 `vector_storage` 里——这让「图结构」与「向量介质（内存/mmap/inline）」可以独立替换。

## 怎么实现的

**`HNSWIndex::open`** 先 `load_or_derive_config` 读配置：优先从 `HnswGraphConfig::get_config_path` 加载，读不到就按向量数量重新推导。然后判断 `vector_storage.borrow().hnsw_graph()`：若存储本身内联了图（`DenseGraphInline`）就 `HnswGraph::clone` 复用，否则 `HnswGraph::open(path, ...)`。

**`search_on_level`**（`GraphLayersBase` trait 的默认方法）是整个搜索的热循环：

```rust
let mut search_context = SearchContext::with_entries(ef, level_entries, &mut visited_list);
let limit = self.get_m(level);
while let Some(candidate) = search_context.candidates.pop() {
    check_process_stopped(is_stopped)?;
    if candidate.score < search_context.lower_bound() { break; }
    points_ids.clear();
    self.for_each_link(candidate.idx, level, |link| {
        if !visited_list.check(link) { points_ids.push(link); }
    });
    points_scorer.score_points(&mut points_ids, limit)?
        .for_each(|score_point| {
            search_context.process_candidate(score_point);
            visited_list.check_and_update_visited(score_point.idx);
        });
}
```

四个要点：其一，`get_m(level)` 在 level 0 用 `m0`、上层用 `m`（`HnswM::level_m`），默认 `new2(m)` 让 `m0 = 2*m`。其二，`visited_list` 来自 `VisitedPool`，`check_and_update_visited` 保证每个点只评分一次。其三，`lower_bound()` 一旦候选比当前最差还差就提前 break——这是 ef 剪枝。其四，每轮都 `check_process_stopped`，使长查询可被中止。

**ACORN-1 分支**用 `hop1_visited_list` 与 `hop2_visited_list` 两张表：1-hop 里被过滤掉的点（payload 不匹配）不评分，而是放进 `to_explore`，再从它们的 2-hop 邻居里捞匹配点（`score_points_unfiltered`）。`tail_bridges` 用 `evenly_spaced` 均匀取样，避免「payload block 尾部」的链接被全部忽略。

**建图侧**：`level_factor = 1 / ln(max(m,2))`，`level_from_sample(sample) = floor(-sample.ln() * level_factor)`，使 `P(level >= l) = m^-l`——这正是 HNSW 论文的层级概率。`subgraph_connectivity` 的 docstring 详述了估算方法：选最高层点为入口、BFS 时按概率 `q`（默认 0.5）抛硬币删边、数可达点比例，用来判断分片子图是否仍连通。

## 关键取舍

**源码事实：** `lib/segment/src/index/hnsw_index/hnsw.rs`（243 行）在 `HNSWIndex` 上注明 `HNSW_USE_HEURISTIC: bool = true`；`SINGLE_THREADED_HNSW_BUILD_THRESHOLD` 在 debug 下为 32、release 下为 256，docstring 写明「Build first N points in HNSW graph using only a single thread, to avoid disconnected components in the graph」；`HNSW_BUILD_MAX_PAR_LEN = 64` 的注释解释 rayon 自适应切分在非 2 的幂线程数下会让某个线程独占一半点，故限制单任务长度以保持可窃取。`graph_layers.rs` 中 `SearchAlgorithm` 只有 `Hnsw`/`Acorn` 两值，`search_on_level_acorn` 的注释明确 1-hop/2-hop 两张 visited 表的语义。

**架构推论：** 「先单线程建前 N 点」是**用确定性成本换图连通性**：并行插入初期连通分量多，单线程种子能显著降低断链概率。

**架构推论：** 「链接与向量分存」让**图结构可 mmapped、可压缩、可内联**，而向量介质独立演进——这是 `VectorStorageEnum` 能有几十种变体的前提。

**架构推论：** 「ACORN-1 作为过滤搜索分支」说明**带过滤的 HNSW 不能用朴素 beam search**：否则被过滤点切断图后召回率骤降，2-hop 穿越是对这一缺陷的补偿。

**架构推论：** 「`subgraph_connectivity` 的随机删边估算」把**图质量从「建完再看」变成「建时可测」**，为分布式建图后的合并决策提供依据。

**而有一处主核明显更强：「索引状态要能被查询与验证」。** qdrant 有连通性估算函数，但没有 PostgreSQL 的 `pg_index.indisvalid` / `pg_index.indisready` 那种对外的索引构建状态视图——**「索引现在是否可用、构建到哪一步」在主核里是可查询的一等公民，在 qdrant 里只是内部启发式。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lib/segment/src/index/hnsw_index/hnsw.rs` | `HNSWIndex` | 图索引组装者（243 行） |
| `lib/segment/src/index/hnsw_index/hnsw.rs` | `HnswIndexOpenArgs` | 打开索引所需依赖 |
| `lib/segment/src/index/hnsw_index/hnsw.rs` | `SINGLE_THREADED_HNSW_BUILD_THRESHOLD` | 单线程建图阈值（32/256） |
| `lib/segment/src/index/hnsw_index/graph_layers.rs` | `GraphLayersBase` | 图层搜索 trait |
| `lib/segment/src/index/hnsw_index/graph_layers.rs` | `search_on_level` / `SearchAlgorithm` | 常规/ACORN 图搜索 |
| `lib/segment/src/index/hnsw_index/graph_layers_builder.rs` | `GraphLayersBuilder` / `subgraph_connectivity` | 并行建图与连通性估算 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)
- [ACORN-1 过滤图搜索（arXiv:2402.12346）](https://arxiv.org/abs/2402.12346)
- [Qdrant 文档：索引](https://qdrant.tech/documentation/concepts/indexing/)

## 与主核 / AI 的关系

HNSW 图索引对应主核（多模态数据库内核）里的**向量索引层**，但两者对「索引是什么」的回答不同。

**分层图的 level 0 与上层入口**对应 PG 的 B+ 树叶子层与内部层：都是**多级导航结构**。`search_entry` 用 beam size 1 逐层下降，正是 B+ 树从根到叶的贪心下降；区别是 B+ 树键有序、HNSW 只保近似。

**`HnswM` 的 `m` / `m0` 与 `ef_construct`** 对应 PG 索引的 `fillfactor` / `pages_per_range` 等存储参数——**索引构建参数是可配置的调优旋钮**。qdrant 把它们放进 `HnswGraphConfig` 并持久化到 `graph.bin`，与 PG 的 `pg_class.reloptions` 同构。

**`ready_list` 位图与 `subgraph_connectivity`** 对应 PG 的 `pg_index.indisvalid` / `pg_index.indisready`——**索引构建状态与可用性要能被区分**。qdrant 只在内部估算，未暴露成查询接口，这是成熟度差距。

**`visited_pool` 复用访问标记**对应 PG buffer pool 的 pin/unpin 与 `pg_stat_activity.wait_event_type = 'DataFileRead'` 背后的页生命周期——**高频短命状态要用池化避免反复分配**。

**「链接与向量分存」**对应 PG 的 `pg_index`（键）与堆表行分离——**索引用于找、堆表用于用**。qdrant 的 `DenseGraphInline` 又把两者内联，是「索引组织表」思路的变体。

对 agent 工程最直接的价值有五条。其一，**「分层导航 + 层内 beam」**是 agent 大规模向量检索的默认算法选择。其二，**「过滤搜索要走 2-hop 补偿」**——agent 的带条件检索不能直接用朴素 ANN。其三，**「图质量要可测」**——agent 建索引后要有连通性/召回率的验证步骤。其四，**「高频短命状态池化」**——agent 的 visited set、临时 buffer 要复用。其五，**「索引构建参数要持久化」**——agent 重建索引必须复用同一套参数，否则行为不可复现。
