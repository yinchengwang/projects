---
project: qdrant
feature: hnsw-index
title: HNSW 图索引与图层搜索
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/index/hnsw_index/hnsw.rs
    symbols: [HNSWIndex, HnswIndexOpenArgs, SINGLE_THREADED_HNSW_BUILD_THRESHOLD]
  - path: lib/segment/src/index/hnsw_index/graph_layers.rs
    symbols: [GraphLayersBase, search_on_level, SearchAlgorithm]
  - path: lib/segment/src/index/hnsw_index/graph_layers_builder.rs
    symbols: [GraphLayersBuilder, subgraph_connectivity]
---

<figure class="wiki-viz" data-viz="qdrant-a01-hnsw-index" data-kind="flow-chart" data-title="Qdrant HNSW 图索引与图层搜索：组装者、beam 搜索与并行建图"></figure>

## 一句话职责

把 HNSW 分层图装进一个 segment，用「层内 beam 搜索 + 层间贪心下降」把近似最近邻查询压到图上走。

## 机制是什么

HNSW（Hierarchical Navigable Small World）的核心是**多层近邻图**：底层 level 0 是全量点的邻接图，越往上点越稀疏，充当「高速公路」。查询时从最高层的入口点出发，每层用 beam search 找到该层最近点，再下降到下一层，直到 level 0 拿到 top-k。

qdrant 的实现有三个独有面：

- **`HNSWIndex` 是组装者**（`hnsw.rs`，243 行）。它自己不存向量，而是把 `id_tracker`、`vector_storage`、`quantized_vectors`、`payload_index` 四个 `Arc<AtomicRefCell<...>>` 加一个 `HnswGraph` 和 `HnswGraphConfig` 组合起来。`HnswIndexOpenArgs` 就是打开它所需的全部依赖。
- **单图层搜索有两种算法**（`graph_layers.rs`，1075 行）。`SearchAlgorithm` 枚举只有 `Hnsw` 与 `Acorn` 两个值：`search_on_level` 是论文里的常规 beam search（用于 level 0），`search_on_level_acorn` 实现 ACORN-1（同样用于 level 0，靠 2-hop 邻居穿越被过滤掉的点）。
- **建图可并行且可测连通性**（`graph_layers_builder.rs`，1152 行）。`GraphLayersBuilder` 用 `ready_list: BitVec<AtomicUsize>` 标记哪些点已建好，`links_layers` 是 `Vec<LockedLayersContainer>`，每层每点的邻接表用 `RwLock<LinksContainer>` 独立加锁，从而支持 rayon 并行插入。

**关键设计：图中链接与向量分开存**。`HnswGraph::open` 从 `graph.bin` / `links.bin`（常量 `HNSW_LINKS_FILE`）读配置与邻接表，而向量在 `vector_storage` 里——这让「图结构」与「向量介质（内存/mmap/inline）」可以独立替换。

### 为什么图与向量分开存

图结构（邻接表）与向量介质（内存/mmap/inline）可以独立替换 —— 向量换存储，图不用重写。

### 为什么 level 0 才全量

底层是全量点的邻接图，越往上点越稀疏 —— 稀疏层充当高速公路。

### 为什么用 beam 而不是精确答案

HNSW 本来就是近似最近邻 —— beam 宽度 ef 决定召回与成本。

### 为什么用 ef 剪枝

候选比当前第 ef 名还差就没必要再扩展 —— 省了大部分遍历。

### 为什么入口在最高层

最高层点最少 —— 贪心一路下降的跳跃距离最大。

### 为什么分层能加速

高层稀疏、跳得远 —— 快速定位到大概区域再下降。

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
}
```

四个要点：其一，`get_m(level)` 在 level 0 用 `m0`、上层用 `m`（`HnswM::level_m`），默认 `new2(m)` 让 `m0 = 2*m`。其二，`visited_list` 来自 `VisitedPool`，`check_and_update_visited` 保证每个点只评分一次。其三，`lower_bound()` 一旦候选比当前最差还差就提前 break——这是 ef 剪枝。其四，每轮都 `check_process_stopped`，使长查询可被中止。

**ACORN-1 分支**用 `hop1_visited_list` 与 `hop2_visited_list` 两张表：1-hop 里被过滤掉的点（payload 不匹配）不评分，而是放进 `to_explore`，再从它们的 2-hop 邻居里捞匹配点（`score_points_unfiltered`）。`tail_bridges` 用 `evenly_spaced` 均匀取样，避免「payload block 尾部」的链接被全部忽略。

**建图侧**：`level_factor = 1 / ln(max(m,2))`，`level_from_sample(sample) = floor(-sample.ln() * level_factor)`，使 `P(level >= l) = m^-l`——这正是 HNSW 论文的层级概率。`subgraph_connectivity` 的 docstring 详述了估算方法：选最高层点为入口、BFS 时按概率 `q`（默认 0.5）抛硬币删边、数可达点比例，用来判断分片子图是否仍连通。

### 为什么用 VisitedPool

visited_list 被反复复用 —— 池化避免每次查询新建。

### 为什么用 AtomicRefCell

同一时刻只允许一个写者 —— 但查询要共享读，用 AtomicRefCell 切换。

### 为什么 links 单独一个文件

links.bin 与 graph.bin 分开 —— 图结构可以不重读配置。

### 为什么用 floor

层级取整到 0、1、2……—— 使高层点更稀少。

### 为什么用 AtomicUsize 位

ready_list 是位图 —— 并行插入时需要原子写。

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

## 先讲个场景

### 场景一：从最高层一路下来

从最高层的入口点出发，每层用 beam search 找到该层最近点，再下降到下一层 —— 直到 level 0 拿到 top-k。

### 场景二：建图可以并行

每层每点的邻接表用 RwLock 独立加锁 —— 于是 rayon 并行插入是安全的。

### 场景三：payload 过滤掉大半点时

ACORN-1 分支把被过滤的点放进 to_explore，再从 2-hop 邻居里捞匹配点。

### 场景四：长查询可以被中止

每轮都 check_process_stopped —— 一个查询可以被外部 abort。

### 场景五：内联图直接复用

如果 vector_storage.hnsw_graph() 返回 DenseGraphInline，就 HnswGraph::clone 复用，不必从磁盘读。

### 场景六：配置先读后推导

load_or_derive_config 先读 HnswGraphConfig::get_config_path，读不到就按向量数量重新推导。

### 场景七：查询时先打分还是先扩展

每轮先弹候选、再收邻居、再批量打分 —— 三步交替，直到堆里没有值得继续的点。

### 场景八：一个查询要经过的层

顶层到 level 0 —— 每层都 search_on_level，靠 get_m(level) 决定邻接数上限。

### 场景九：图的两种来源

图可能内联在向量存储里，也可能在磁盘的 graph.bin —— 打开时二选一。

## 数据结构长什么样

### HNSWIndex 的四个 Arc

id_tracker、vector_storage、quantized_vectors、payload_index —— 四个 Arc<AtomicRefCell<...>> 加 HnswGraph 与 HnswGraphConfig。

### SearchAlgorithm 两个值

Hnsw 与 Acorn —— 单图层搜索的两种算法。

### GraphLayersBuilder 的并行结构

ready_list: BitVec<AtomicUsize> 标记已建好的点；links_layers: Vec<LockedLayersContainer>，每层每点 RwLock<LinksContainer>。

### 链表文件

graph.bin 与 links.bin（常量 HNSW_LINKS_FILE）—— 配置与邻接表分开两份文件。

### VisitedPool

visited_list 来自池 —— check_and_update_visited 保证每点只评分一次。

### SearchContext

SearchContext::with_entries(ef, level_entries, &mut visited_list) —— candidates 是候选堆，lower_bound() 是当前最差。

### HnswGraph 与 HnswGraphConfig

一个是邻接表的图层结构，一个是建图参数（m、ef、启发式开否）—— 分开两个类型。

### HnswIndexOpenArgs

打开 HNSWIndex 所需的全部依赖 —— 一个参数包。

### 四种可选向量介质

内存、mmap 与 inline —— 向量介质可换，图不用动。

### 为什么用 BitVec<AtomicUsize>

ready_list 是原子位图 —— 并行插入时各线程都能无锁读。

### LockedLayersContainer

每层的邻接表容器 —— 每点一个 RwLock<LinksContainer>。

### 两张 hop 表

hop1_visited_list 与 hop2_visited_list —— ACORN 的两跳访问标记。

### 每层的邻接表

links_layers 的第几层是 LockedLayersContainer —— 下标就是 level。

### 两个 Const 常量

HNSW_LINKS_FILE 指向 links.bin —— 文件名常量。

### HnswM 的 m 与 m0

level 0 用 m0、上层用 m —— 默认 new2(m) 让 m0 = 2*m。

### LinkContainer 的内容

邻接表里是点的 idx —— 每个候选按 idx 去查向量打分。

### ready_list 的用途

标记哪些点已建好 —— 未建的邻居跳过。

### 为什么用链接文件而不内嵌

邻接表可以单独读写 —— 与图元数据分文件。

### SearchContext 的堆

candidates 是候选堆；lower_bound() 取第 ef 名 —— 堆顶即当前最差。

### ScorePoint 的形状

打分结果带 idx 与 score —— process_candidate 用它。

### 为什么每层单独容器

每层每点的邻接表独立加锁 —— 并行插入不互相阻塞。

### 谁持着图

HnswIndex 持有 HnswGraph —— 图与索引对象同生命周期。

### 结构的两种记忆法

图这边是层与点邻接；运行时这边是堆、访问位与评分点 —— 两组结构。

### 为什么层数是动态的

层数由点的分布决定 —— 不是固定常量。

### 为什么邻接表用锁定容器

并行插入时每个点独立可写 —— 锁粒度到点。

### 为什么用 Arc 包依赖

多个线程共享同一份向量存储与索引 —— Arc。

### 为什么用 AtomicRefCell

查询时读、建图时写的互斥 —— 用 RefCell 的原子版。

### 图的两半

graph.bin 存配置、links.bin 存邻接 —— 一半可换、一半只读。

### 为什么要 LockedLayersContainer

每点邻接表带锁 —— 并行插入时独立写。

### SearchContext 里的 candidates

一个最大堆 —— 堆顶是当前最该扩展的候选。

### ResultEntry 的含义

一个候选的 idx 与 score —— 遍历里最小的单位。

### 图的两类打开方式

clone 内联图，或 open 文件 —— 二选一。

### 为什么需要熟悉的几组名字

id_tracker、vector_storage、quantized_vectors、payload_index —— 四大依赖。

## 一次操作里数据怎么变

### 一次候选的弹出

search_context.candidates.pop() 取出最优候选 —— 若比 lower_bound() 还差就 break。

### 一次邻居收集

points_ids.clear() 后 for_each_link 只推未访问的 link —— 上限是 get_m(level)。

### 一次批量打分

points_scorer.score_points(&mut points_ids, limit) 调 for_each —— process_candidate 再 check_and_update_visited。

### 一次 ACORN 过滤的转弯

1-hop 被过滤的点不评分而进 to_explore —— 2-hop 邻居用 score_points_unfiltered 捞。

### 一次建图的层级采样

level_factor = 1 / ln(max(m,2))，level_from_sample = floor(-sample.ln() * level_factor) —— 得 P(level >= l) = m^-l。

### 一次 入口点的选择

入口从最高层的点开始 —— 一路下降到 level 0。

### 一次 level_entries 的构造

SearchContext::with_entries(ef, level_entries, &mut visited_list) —— 初始候选。

### 一次 每层的 we 宽度

ef 是 beam 宽度 —— lower_bound 就是第 ef 名的分数。

### 一次 每点只评分一次

visited_list.check_and_update_visited —— 置位与检查一次完成。

### 一次 建图的 level 分布

level_factor 决定层级概率 —— 高层的点稀少。

### 一次 焊接回来

insert 时先用 search_on_level 找邻居 —— 再加边。

### 一次 扩展时用 for_each_link

candidate.idx 的邻居被遍历 —— 每个未访问的进 points_ids。

### 一次 评分后不再重复

check_and_update_visited 在评分后置位 —— 下一轮跳过。

### 一次 剪枝的时机

candidate.score < lower_bound() 时 break —— 堆顶都比最差点位差。

### 一次 中止检查

check_process_stopped(is_stopped) 每轮调用 —— 支持取消。

### 一次 把候选放进堆

process_candidate 更新堆并维护 visited —— 保持 ef 大小。

### 一次 邻接表的读锁

for_each_link 读邻接表 —— 建图时写锁。

### 一次 扫描的代价

只对未访问邻居调 score_points —— 不重复打分。

### 一次 多线程建图的等待

ready_list 标记已建好的点 —— 未就绪则等待。

### 一次 采样的层级

level_from_sample 用 floor —— 向下取整到层。

### 一次 弹出即扩展

pop 后立刻收集邻居 —— 候选的处理只有这一条路。

### 一次 结果进了 ef 堆

process_candidate 做保持 ef 大小的事 —— 超出就淘汰最差。

### 一次 访问表在两次查询间复用

VisitedPool 归还后重置 —— 下次再借。

### 一次 进程停止检查

check_process_stopped(is_stopped) —— 每轮调用检查取消信号。

### 一次 建图时的并行插入

rayon 多线程同时插入 —— 每点邻接表各自加锁。

### 一次 初始候选取最高层

入口点来自最高层 —— 从那开始下降。

### 一次 每层结束时的取整

每层结束把当前最近点作为下一层的入口 —— 层间贪心下降。

### 一次 图建立后再查询

建图与查询分开 —— 建好的图只读。



- 不是 m0 就是 m：level 0 用 m0，上层用 m —— 两者不同。

## 边界与常见误解

- 不是所有向量存储都存图：只有内联了图（DenseGraphInline）才 clone 复用，否则从磁盘 open。
- 不是每次都单线程建图：SINGLE_THREADED_HNSW_BUILD_THRESHOLD 在 debug 下 32、release 下 256。
- ACORN 不是另一种索引：只是 level 0 的分支，靠 2-hop 穿越被过滤的点。
- m0 不是 m：level 0 用 m0、上层用 m，默认 new2(m) 让 m0 = 2*m。
- 不是所有查询都走 ACORN：只有当 payload 过滤掉大量点时 ACORN-1 分支才划算。
- 不是 m 越大越好：m0 = 2*m 是默认，但图更大、内存更多。
- ACORN 用 2-hop 不是 1-hop：1-hop 被过滤的点放 to_explore，再从它们的邻居捞。
- 不是把所有点都打分：visited 保证每点只评分一次。
- 不是把 payload 过滤放在最后：ACORN 的 2-hop 就是为过滤后仍能到达而设计的。
- 不是 rank 越靠前的点一定在结果里：ef 堆容纳的候选最后才截取 top-k。
- 不是每个点都在高层：只有少数点被采到高层，概率由 m 决定。
- 不是 ef 越大越准：更大的 ef 只会让搜索更宽，收益递减。
- 不是每层都取 top-k：只有 level 0 取最终 top-k，其它层只为下降找入口。
- 不是图建成后不变：追加写入会继续插入新点并更新邻接表。
- 不是只有一种图：图中链接可以内联在向量存储里，也可以放在 graph.bin / links.bin。
