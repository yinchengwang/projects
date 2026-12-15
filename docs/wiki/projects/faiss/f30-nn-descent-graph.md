---
project: faiss
feature: nn-descent-graph
title: NNDescent 近邻图构建：随机初始化、邻居的邻居迭代更新与收敛
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/NNDescent.h
    symbols: [NNDescent, Nhood, Neighbor, init_graph, nndescent, join, update, eval_recall, S, R, iter, search_L, L, final_graph]
  - path: faiss/impl/NNDescent.cpp
    symbols: [init_graph, nndescent, join, update, build, search, insert_into_pool, gen_random, NUM_EVAL_POINTS, eval_recall, generate_eval_set]
  - path: faiss/IndexNNDescent.cpp
    symbols: [IndexNNDescent, add, search, train, DeterministicNNDescent, storage_distance_computer]
  - path: faiss/impl/DeterministicNNDescent.h
    symbols: [DeterministicNNDescent, NNDescentParams, ntrees, max_rounds, delta, round, build]
  - path: faiss/impl/VisitedTable.h
    symbols: [VisitedTable, create]
---

# NNDescent 近邻图构建：随机初始化、邻居的邻居迭代更新与收敛

## 先讲个场景

你要给一批向量建一张 K 近邻图，为后面的图搜索做准备。最笨的办法是两两算距离，对每一条向量做一次全库排序——一百万个点就是一百万次全库扫描，值得吗？另一条路是像 HNSW 那样一条一条插入并即时连边，但它要求你先决定插入顺序，建图质量被打乱顺序的运气左右，而且不支持「这批点一次性成图」。

NNDescent 走的是第三条路：先给每个点随便连几个邻居，图很差也没关系；然后反复做同一件事——把「邻居的邻居」请过来跟自己比一比，比现有邻居更近的就换进来。每一轮都只用局部信息，却能让整张图逐渐逼近真实近邻图。你不用手工指定每条边，也不用全库两两比较。

读源码时最先要跨过的一道坎是：faiss 里这套算法有两份实现，一份是共享状态的 `NNDescent`（`impl/NNDescent.cpp`），另一份是结果不依赖线程数的 `DeterministicNNDescent`（`impl/DeterministicNNDescent.cpp`）。`IndexNNDescent::add` 按 `nndescent.deterministic` 开关二选一。这一页讲主线那份——随机初始图、局部 join、`update` 四步、收敛曲线——并在末尾交代确定性路径的差别。

## 一句话职责

`NNDescent::build` 从一个随机 K 近邻图出发，`nndescent` 循环 `iter` 次「`join` 算邻居间距离 + `update` 采样并更新邻接集合」，每轮把更近的候选换进来而保持每点的邻居数不变，最后把每个点的候选池排序取前 K 个写进扁平的 `final_graph`；它只存链接结构，向量本体交给包裹的 `Index` storage。

## 机制是什么

### 「邻居的邻居」为什么够用

近邻关系有一条被广泛利用的经验性质：若 v 是 u 的近邻，那么 v 的近邻里往往也藏着 u 的近邻。NNDescent 把这条性质变成算法——不比较所有点对，只比较「当前邻居之间」的点对。初始图是随机的，所以第一轮比较的大多是无关点；但一旦有真实近邻被换进来，它又会带来自己的邻居，于是真实近邻逐轮扩散。

`Nhood::join` 把这件事写得很具体：遍历 `nn_new` 中的每个 i，与 `nn_new` 中编号更大的 j 配对（`i < j` 避免重复），再与 `nn_old` 中每个 j 配对。注意至少一端必须是新邻居——老邻居之间的配对在上一轮已经算过了，跳过它们是主要的省算来源。

### 两条并行的数据结构

每个点对应一个 `Nhood`，里面同时维护两套东西：

| 字段 | 类型 | 角色 |
|---|---|---|
| `pool` | `std::vector<Neighbor>`，最大堆 | 候选池，容量 `L`，存目前见过的较近点及距离 |
| `M` | `int` | 本轮要操作的（新）邻居数 |
| `nn_new` / `nn_old` | `std::vector<int>` | 本轮参与局部 join 的正向新/旧邻居 |
| `rnn_new` / `rnn_old` | `std::vector<int>` | 反向链接，别人把自己列为新/旧邻居的点 |
| `lock` | `std::mutex` | 保护反向链接的并发写入 |

`Neighbor` 只有三个字段：`id`、`distance`、`flag`。`flag` 是个「本轮新加入」标记，`update` 用它区分新邻居与旧邻居，并把已经处理过的条目标回 `false`。

### 参数各有分工

`NNDescent` 构造时只接收 `d` 与 `K`，并把候选池 `L` 设为 `K + 50`。其余字段有默认值：`S = 10`（每点本轮采样多少新邻居）、`R = 100`（反向链接保留上限，0 表示不用反向链接）、`iter = 10`（迭代轮数）、`random_seed = 2021`、`search_L = 0`（搜索期候选池额外宽度）。

这几个数的关系值得记牢：`L` 必须 ≥ `K`，`build` 开头就有 `FAISS_THROW_IF_NOT_MSG(L >= K, ...)`；`S` 控制每轮更新多少成员，`R` 控制反向链接保留多少，`iter` 控制循环多少次。它们全都是公开字段，调用方可以改——这也是「图质量换建图时间」的调参面。

### 与逐条插入的本质差别

HNSW 式增量建图每次插入一个点、当场搜候选、当场连边，图随插入顺序生长；NNDescent 是批处理：所有点同时在场，每轮从旧图推新图，一轮结束才整体推进。好处是每轮的内部结果不依赖单条插入的偶然性，坏处是它不支持增量——`IndexNNDescent::add` 在 `ntotal != 0` 时会打印警告「does not support dynamic insertions, multiple insertions would lead to re-building the index」，第二次 `add` 就是把整张图推倒重来。

### 与确定性版本的分工

`DeterministicNNDescent` 用随机簇树初始化，每轮读固定的图副本，按 `(distance, id)` 取候选的新行，因此结果不依赖线程数；`IndexNNDescent::add` 里当 `nndescent.deterministic` 为真时走它，把 `K`、`iter`、`random_seed` 传过去，并把结果 `std::move` 进 `nndescent.final_graph`。默认 `deterministic = false`，也就是走本页主线。两条路径共用同样的「局部 join + 候选替换」思想，但初始化与并发语义不同。

<figure class="wiki-viz" data-viz="faiss-nnd-iterate-machine" data-kind="step-machine" data-title="NNDescent 一轮推进：join 采样邻居对、update 分四步换成员"></figure>

## 数据结构长什么样

### `build` 只产出链接结构

`NNDescent` 类注释写得很清楚：「stores only the neighbor link structure」，完整索引对象在 `IndexNNDescent` 里。类内的结果字段是 `final_graph`，一个扁平的 `std::vector<int>`，长度 `ntotal * K`；第 i 个点的第 j 个邻居就是 `final_graph[i * K + j]`。距离不存——查询时重新用 `DistanceComputer` 算，因为 storage 可能是量化索引，距离本就是近似值。

| 字段 | 默认值 | 作用 |
|---|---|---|
| `S` | 10 | 每点本轮采样的新邻居数上限 |
| `R` | 100 | 每点保留的反向链接数上限 |
| `iter` | 10 | `nndescent` 的迭代轮数 |
| `L` | `K + 50` | 候选池容量，构造时决定 |
| `search_L` | 0 | 搜索期候选池的额外宽度，`L_2 = max(search_L, topk)` |
| `random_seed` | 2021 | 初始化与评估集采样的种子 |
| `deterministic` | false | 是否改用 `DeterministicNNDescent` |
| `graph` | 空 | `std::vector<Nhood>`，建图期间的工作结构 |
| `final_graph` | 空 | `ntotal * K` 的扁平邻接数组，建完才有 |
| `has_built` | false | 搜索入口的守卫 |

### `pool` 是一个有界最大堆

`init_graph` 给每个点塞入 S 个随机邻居（跳过编号等于自己的），调用 `std::make_heap` 建立最大堆，再 `reserve(L)`。`Nhood::insert` 是候选的入口：先加 `lock`，若新距离大于 `pool.front().distance` 就直接丢弃；再线性扫一遍按 id 去重；池未满就 `push_back` + `push_heap`，满了就 `pop_heap` 换掉堆顶最差的那个。所以 `pool` 始终保留目前见过的 L 个最近候选，堆顶是最差的门槛。

堆顶这层门槛决定了迭代的方向：只有距离比当前最差候选更近的新点才有资格入池，因此随着轮次推进，池成员只能朝「更近」单向改善，不会退化。最大堆而不是最小堆的选择也在这里——被淘汰的永远是最远的那一个，保留下来的 L 个总是当前最优的一批。至于 `flag` 字段，它在 `insert` 里被设成 `true`（标记本轮新加入），在 `update` 的 Step 3 里被置回 `false`；下一轮 join 只看 flag 为真的成员，于是已经算过的老邻居对不会重复算距。

需要强调 `pool` 里存的是 `Neighbor` 三元组而不是裸 id。`Neighbor` 携带 `id`、`distance` 与 `flag` 三个字段，`distance` 让 `insert`、`update` 与最终 `build` 的排序都能直接比较，不必回查 storage；`flag` 则承载「是否新加入」这一轮次语义。距离只在建图期随候选走，写到 `final_graph` 时被丢掉——最终图只留 id，查询时现算距离。

### 反向链接为什么要限长

`update` 在把邻居写进自己的 `nn_new`/`nn_old` 的同时，也把当前点塞进对方的 `rnn_new`/`rnn_old`——但只在 `nn.distance > other.pool.back().distance` 时做，也就是「这条边没好到能进对方的候选池」时才作为反向链接补过去。反向列表容量是 R，满了就随机替换一个位置 `rng() % R`。这个限制让每轮的候选对数量有上界，也避免了热点点被大量反向边撑爆内存。

### 候选池与结果池的不同容量

理解这张图要分清两个池：`pool` 是建图期每点的候选池，容量 L = K + 50；`retset` 是查询期的候选数组，长度 `L_2 = max(search_L, topk)`。前者在建完后被释放（`std::vector<Nhood>().swap(graph)`），后者是每次查询的临时缓冲。两者都靠「保留最好一批、淘汰最差」工作，但一个服务于建图迭代，一个服务于图上的束搜索。

<figure class="wiki-viz" data-viz="faiss-nnd-neighbor-state" data-kind="collection-state" data-title="update 前后每个点的邻居集合状态：成员被替换、集合大小不变"></figure>

## 怎么实现的

### 第一步：`build` 的两道前置检查

`build(DistanceComputer& qdis, const int n, bool verbose)` 先检查 `L >= K`，再检查 `n > NUM_EVAL_POINTS`（常量 100）——少于 101 个点会直接抛异常，因为评估集采样需要足够点。通过后设 `ntotal = n`，依次调 `init_graph(qdis)` 与 `nndescent(qdis, verbose)`。

### 第二步：随机初始图

`init_graph` 为每个点构造一个 `Nhood(L, S, rng, ntotal)`：构造函数把 `M` 设成 S，并把 `nn_new` 预填 `s * 2` 个随机编号；随后再用 `gen_random` 抽 S 个编号，跳过自己，逐个算 `symmetric_dis` 塞进 `pool`，`make_heap` 后 `reserve(L)`。此时图几乎是随机的，但已经有初始邻居可供下一轮 join。

### 第三步：准备评估集

`nndescent` 先用 `gen_random` 抽 `min(100, ntotal)` 个评估点，`generate_eval_set` 对每个评估点遍历全库算距离、`partial_sort` 取前 K 个 id 存进 `acc_eval_set`。这是**唯一一次**近似意义上的全库精排——它只用于 verbose 时打印 recall，不参与建图。所以「每轮 recall 上升」的打印有据可依，但建图本身从不读这份真值。

### 第四步：循环 `iter` 次 join + update

```cpp
for (int it = 0; it < iter; it++) {
    join(qdis);
    update();
    if (verbose) {
        float recall = eval_recall(eval_points, acc_eval_set);
        printf("Iter: %d, recall@%d: %lf\\n", it, K, recall);
    }
}
```

`eval_recall` 把图上每点的 `pool` 与真值集合求交、计数再平均。注意它读的是 `pool` 而不是 `final_graph`——两者在 `build` 收尾前内容一致，但语义不同。

### 第五步：`join` 只对含新成员的邻居对算距

`join` 按 `InterruptCallback::get_period_hint` 分块，块内用 OpenMP 并行遍历每个点 n，调 `graph[n].join(callback)`。回调里 `symmetric_dis(i, j)` 算出距离后，同时 `graph[i].insert(j, dist)` 与 `graph[j].insert(i, dist)`——一条边写进两端。`Nhood::join` 的配对规则保证至少一端是新的，因此老邻居之间已被算过的组合不会重复算。

### 第六步：`update` 的四步流水线

`update` 是每轮最复杂的部分。`Step 1` 清空所有 `nn_new`/`nn_old`；`Step 2` 对 `pool` 排序、截到 L，扫描前 `min(M + S, pool.size())` 个位置，数出 flag 为真的新邻居个数（上限 S），把扫到的长度写回 `M`；`Step 3` 对每个新邻居，写进自己的 `nn_new` 或 `nn_old`，同时按距离规则写进对方的 `rnn_new`/`rnn_old`，并把 flag 置回 false；`Step 4` 把反向列表并回正向列表、`nn_old` 截到 `2 * R`、清空反向列表，最后对每个 pool 重新 `make_heap` 供下一轮 `insert` 使用。注释特别提醒：重建堆必须单独成段，不能在 Step 3 里做，因为那时会有无锁的 `other.pool.back()` 读取。

### 第七步：收尾写 `final_graph`

`build` 收尾把每个点的 `pool` 排序，取前 K 个 id 顺序写进 `final_graph[i * K + j]`，再 `std::vector<Nhood>().swap(graph)` 释放整个工作图，置 `has_built = true`。因为只写 id 不写距离，索引体积是 `ntotal * K * 4` 字节——与向量维度无关。

### 第八步：查询时如何走这张图

`NNDescent::search` 随机抽 `L_2 = max(search_L, topk)` 个起点装进 `retset`，排序后从位置 k 开始：若 `retset[k].flag` 为真就清 flag、取出节点 n，遍历它的 K 个邻居；`vt.get(id)` 命中就跳过，`vt.set(id)` 后算距离，只有距离小于当前最差门槛才 `insert_into_pool` 插进候选。`nk` 记录被更新的最早位置，若 `nk <= k` 就把 k 拉回去，否则 k 前进一位。结束时取前 topk 个 id 与距离，并 `vt.advance()` 归还访问表。

### 第九步：两条构建路径的选择

`IndexNNDescent::add` 先让 storage 收下向量、同步 `ntotal`，再按 `deterministic` 分叉：真则构造 `DeterministicNNDescent`，传 `K`、`iter`、`random_seed` 后 `build(*storage)`，把 `dnd.ids` move 进 `nndescent.final_graph`；假则构造 `DistanceComputer` 调 `nndescent.build`。注意确定性分支里 `S`、`R`、`L` 不适用——`NNDescent.h` 的注释明确写了这一点，而 `DeterministicNNDescent` 自己的参数是 `ntrees = 8`、`max_rounds = 20`、`delta = 0.05`。

## 一次操作里数据怎么变

看一个缩微例子：5 个点、K = 2、L = 3、S = 1。初始 pool 是随机的，真近邻以粗体标出。

| 轮次 | 点 0 的 pool（按距离升序） | 发生了什么 |
|---|---|---|
| 初始 | {9(0.9), 7(0.8), 3(0.7)} | 随机邻居，与真值无关 |
| join | 从 9/7/3 的邻居里发现 1(0.1) 与 4(0.2) | 至少一端是新邻居的邻居对才算距 |
| update | {1(0.1), 4(0.2), 3(0.7)} | 两个更近点换掉最差的两个，池大小仍是 3 |
| 下一轮 join | 从 1 的邻居里发现 2(0.15) | 真实近邻带来自己的近邻 |
| update | {1(0.1), 2(0.15), 4(0.2)} | 图继续逼近真值，池大小仍是 3 |
| 收尾 | `final_graph[0..1] = {1, 2}` | 排序后取前 K=2 个写进扁平数组 |

关键观察：`update` 只换成员、不扩集合——`pool` 的容量始终是 L，写进 `final_graph` 的邻居数始终是 K。所谓「图收敛」是成员逐渐 replacements 成真近邻，而不是边越来越密。

| 变化项 | 初始图 | 收敛后 | 不变项 |
|---|---|---|---|
| 每点邻居来源 | 随机编号 | 距离最近的 K 个 | 每点恰好 K 条出边 |
| `pool` 内容 | 随机点及距离 | 近邻点及距离 | 容量 L = K + 50 |
| `nn_new`/`rnn_new` | 构造时塞随机编号 | 每轮重算 | 每轮结束被清空 |
| `final_graph` | 尚未分配 | `ntotal * K` 个 id | 建完不再增长 |

把 `update` 的四步落到这张缩微图上，能看清「成员怎么换」。Step 1 把每个点的 `nn_new`/`nn_old` 清空，为新一轮留白；Step 2 对 `pool` 排序、截到 L，扫描前 `min(M + S, pool.size())` 个位置，数出 flag 为真的新邻居——本例 S=1，所以每点每轮只放一个真正的新邻居进 join。Step 3 把新邻居写进 `nn_new`、旧邻居写进 `nn_old`，并按 `nn.distance > other.pool.back().distance` 决定是否往对方反向列表里补一条，随后把 flag 置回 false；Step 4 把 `rnn_*` 并回 `nn_*`、`nn_old` 截到 `2 * R`、清空反向列表，最后对每个 `pool` 重新 `make_heap`，让下一轮 `insert` 的堆顶门槛继续有效。

正因为 flag 在 Step 3 被置回 false，下一轮 join 不会再把这条边当新邻居算一遍——这就是「每轮只算含新成员的点对」得以成立的计数器。缩微例子里第二轮能发现 2(0.15)，靠的就是第一轮换进来的 1(0.1) 在下一轮仍是 flag=true 的新邻居，它的邻居集合被纳入了配对。

<figure class="wiki-viz" data-viz="faiss-nnd-recall-curve" data-kind="curve-plot" data-title="iter 轮数增加时 recall@K 上升并趋平的示意曲线"></figure>

### 读 recall 打印的两个提醒

第一，`Iter: %d, recall@%d: %lf` 的轮号从 0 开始，第一轮 join+update 之后打印 0。第二，这条 recall 只对抽样评估点生效，且真值来自建图前的一次精确 `partial_sort`；它反映的是图质量，不是查询时间。让 `verbose = true` 才能看到它，默认情况下算法一声不吭地建完。

### `add` 第二次调用会发生什么

`IndexNNDescent::add` 在 `ntotal != 0` 时只打印一条 stderr 警告，随后 storage 继续收向量、`ntotal` 累加，然后整张图从头重建。所以第二次 `add` 的代价是「全图重算」，而不是「增量加几条边」。这也是它和 HNSW 最重要的使用差别。

## 关键取舍

### 取舍一：局部信息换全库比较

只比较邻居间的点对，每轮计算量受 `n × (L + R)²` 量级约束，而不是 `n²`。代价是需要多轮才能把真近邻扩散开，且初始随机图很差时前几轮几乎白做。评估集那一次全库 `partial_sort` 只用于打印 recall，不参与建图——这是「测量归测量、算法归算法」的干净切分。

### 取舍二：固定邻居数换邻居质量

`pool` 永远截到 L、`final_graph` 永远只写 K 个 id。迭代只换成员不加边，好处是索引体积从第一天就可预测，坏处是图一旦连错边，只能靠后续轮次替换，不能靠「多连一条保险边」补救。

### 取舍三：并发随机性换实现复杂度

主线 `NNDescent` 用 OpenMP 并行 + `rnn_*` 上锁，建图快但结果随线程数波动；`DeterministicNNDescent` 用固定副本与 `(distance, id)` 排序让结果可复现，代价是参数不同、`ntrees`/`delta` 另有一套。faiss 把两者都留在库里，用 `deterministic` 开关交给调用方。

### 取舍四：先聚类再迭代的初始化变体

确定性版本用 8 棵随机簇树把点分到至多 512 点的叶子，先连叶内 K 近邻再迭代；主线版本纯随机初始化。`NNDescent.h` 的注释对确定性版本写得很清楚，但对主线版本只说「Initialize the KNN graph randomly」——两者不要混写。

## 边界与常见误解

**误解一：以为 NNDescent 一条条插入并即时连边。** 它是批处理：所有点同时在场，一轮一轮从旧图推新图。第二次 `add` 会打印 warning 并重建整张图。

**误解二：以为 `NNDescent` 存了向量。** 它只存 `final_graph` 邻接数组；向量在包裹它的 `IndexNNDescent::storage` 里，查询时靠 `DistanceComputer` 现算距离。

**误解三：以为迭代轮数越多图一定越好。** 前几轮提升大、后面趋平；`iter` 默认 10 只是起点。确定性版本干脆用 `delta = 0.05` 的「变化节点比例」做早停，而不是固定轮数。

**误解四：以为 `eval_recall` 参与了建图。** 它只读抽样点的真值集合与 `pool`，在 verbose 时打印；图构建过程不引用它。

**误解五：以为 `search_L` 默认是 10 或 K。** 源码默认 `search_L = 0`，所以 `L_2 = max(0, topk) = topk`，默认查询候选池只有 k 个起点。

**误解六：以为 `R = 100` 是最终每点的出度。** `R` 是反向链接的保留上限；最终出度是 `K`，由构造参数决定。反向列表还会被截到 `2 * R` 再并回正向列表。

**误解七：以为 `build` 能建任意规模的图。** 它要求 `n > NUM_EVAL_POINTS`（100）且 `L >= K`；少于 101 点会直接抛异常。

**误解八：以为确定性版本只是主线加锁。** 它换了一套初始化（随机簇树）、一套终止条件（变化比例 delta）、一套参数（ntrees / max_rounds），并通过 `IndexNNDescent::add` 的 `deterministic` 分支使用，不能当成同一个函数的并发版。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/impl/NNDescent.h` | `NNDescent` | 参数与工作结构声明；只存链接结构 |
| `faiss/impl/NNDescent.h` | `Nhood` | 每点候选池、正向/反向邻居列表与锁 |
| `faiss/impl/NNDescent.cpp` | `init_graph` | 随机邻居初始化与最大堆构建 |
| `faiss/impl/NNDescent.cpp` | `nndescent` | `iter` 轮 join + update 与 recall 打印 |
| `faiss/impl/NNDescent.cpp` | `join` | 邻居的邻居配对算距并写两端 |
| `faiss/impl/NNDescent.cpp` | `update` | 四步流水线：清空、采样、反向链接、合并 |
| `faiss/impl/NNDescent.cpp` | `build` | 校验、初始化、迭代、写 `final_graph` |
| `faiss/impl/NNDescent.cpp` | `search` | 随机起点束搜索与 `vt` 去重 |
| `faiss/IndexNNDescent.cpp` | `IndexNNDescent::add` | 全量重建与确定性分支 |
| `faiss/impl/DeterministicNNDescent.h` | `DeterministicNNDescent` | 不依赖线程数的另一条建图路径 |

## 参考

- [NNDescent 论文（Dong 等，WWW 2011）](https://doi.org/10.1145/1963405.1963487)：「邻居的邻居」局部 join 收敛到 KNN 图的原始论证。
- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`impl/NNDescent.cpp`、`IndexNNDescent.cpp` 与 DeterministicNNDescent 的实现出处。
- [efanna_graph 项目](https://github.com/ZJULearning/efanna_graph)：faiss 源码注释注明的 NNDescent 实现参考来源之一。
- [ParlayANN / pyNNDescent 批处理结构](https://github.com/ParlayANN/parlayann)：确定性版本采用的批量轮次结构出处。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）的向量索引层以 HNSW 式增量建图为主，NNDescent 提供了一条「批量成图」的对照路线：前者适合边写边查，后者适合一次把静态数据集建成图。

对 AI 工程，这一页有四条启示。其一，**局部更新可以逼近全局最优**：只用邻居的邻居就能收敛，前提是每轮把更近的成员换进来并保持集合大小不变；这类「迭代改进 + 固定预算」的模式适用于很多聚类与图构建场景。其二，**工作结构与产物要分开**：`graph`（带锁、带 flag、带反向链接）建完就被释放，只留下紧凑的 `final_graph`；把临时状态和持久产物分开，才能控制索引体积。其三，**测量用的真值不要泄漏进算法**：`eval_recall` 只打印，不教图抄答案。其四，**同一思想的两种实现要显式开关**：主线快而随线程波动，确定性版慢而可复现；把选择权交给调用方，并用注释说清各自参数互不通用。
