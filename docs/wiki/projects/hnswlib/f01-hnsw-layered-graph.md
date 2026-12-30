---
project: hnswlib
feature: hnsw-layered-graph
title: "hnswlib 的分层图：level0 是一整块连续内存，高层链接按需分配；层数由 -log(U)*revSize_ 给出，mutuallyConnectNewElement 把新点与邻居互连"
page_type: feature
schema_version: 2
refs:
  - path: hnswlib/hnswalg.h
    symbols: [HierarchicalNSW, tableint, linklistsizeint, labeltype, cur_element_count, maxlevel_, enterpoint_node_, element_levels_, M_, maxM_, maxM0_, mult_, revSize_, ef_construction_, ef_, data_size_, size_data_per_element_, size_links_level0_, size_links_per_element_, offsetData_, label_offset_, offsetLevel0_, data_level0_memory_, linkLists_, link_list_locks_, visited_list_pool_, label_lookup_, getRandomLevel, get_linklist0, get_linklist, get_linklist_at_level, getListCount, setListCount, getDataByInternalId, getNeighborsByHeuristic2, mutuallyConnectNewElement, searchBaseLayer, addPoint, addPointWithLevel, getExternalLabel, getInternalIdByLabel, resizeIndex, getCurrentElementCount, element_levels_, max_elements_]
---

# hnswlib 的分层图

<figure class="wiki-viz" data-viz="hnswlib-f01-hnsw-layered-graph" data-kind="flow-chart" data-title="hnswlib 的分层图：getRandomLevel 与 level0 整块内存、mutuallyConnectNewElement 的双向挂边"></figure>


## 先讲个场景

HNSW（Hierarchical Navigable Small World）是一张「分层的邻近图」：第 0 层放所有点，越往上越稀，最上层只有很少的点。查询从最上层的一个入口点出发，在每层贪心地走到离查询最近的点，再降到下一层，一层层逼近目标。

`hnswlib` 的 `HierarchicalNSW<dist_t>` 是这套结构的一个 C++ 实现，整个实现都在一个头文件 `hnswlib/hnswalg.h`（1616 行）里。这一页只看两件事：**内存怎么摆**，以及**新点怎么挂进图里**。

从查询的角度看这张图：一个向量进来，先在最高层找到离它最近的那个点，然后拿这个点当下一层的入口，再找一次……直到第 0 层，最后在第 0 层拿出最近的 `ef` 个点。因为高层点少，每一层能跳进很远；因为第 0 层点多，最终的精度由它保证。

这一页不讲查询 `searchKnn` 的全部细节，只看建图这一侧：存储布局与插入时的挂边。不接触算法隆重的读者，只需记住「第 0 层一整块、高层按点分割」与「挂边是互相的、边满了就重选」两件事。

## 一句话职责

- `HierarchicalNSW` 用一块 `data_level0_memory_` 放所有点在 level 0 的链接、向量与 label，用 `linkLists_` 指向每个点的高层链接块。
- 新点的层数由 `getRandomLevel(revSize_)` 从指数分布里抽出来；层数大于当前 `maxlevel_` 时，这个点会成为新的 `enterpoint_node_`。
- 每层里新点用 `mutuallyConnectNewElement` 把 `getNeighborsByHeuristic2` 选出的邻居双向连上：自己的边直接写，邻居的边满时用启发式重选。

- 它是一张「按层列」的近邻图结构：第 0 层放全部点，上层只放层数够高的点。
- 查询从 `enterpoint_node_` 开始、从 `maxlevel_` 一层层往下走；插入反过来，按抽到的层数往上挂。
- 本页主要讲存储布局与「新点怎么挂进去」，不展开查询路径。

## 机制是什么

### 三种整数

`tableint` 是 32 位无符号整数，表示内部 id（这个点在此结构的 `cur_element_count` 里的编号）；`linklistsizeint` 同样 32 位，用来存「链接列表首字」——高 16 位是删标记 flags、低 16 位是邻居个数（`setListCount` 写的就是低 16 位）；`labeltype` 是外部 label（去重用的那个）。

### 一个点的内存长什么样

`size_data_per_element_ = size_links_level0_ + data_size_ + sizeof(labeltype)`，其中 `size_links_level0_ = maxM0_ * sizeof(tableint) + sizeof(linklistsizeint)`。所以一个点的字节区间依次是：**level 0 链接区 → 向量数据（`data_size_` 字节）→ label**。`offsetData_ = size_links_level0_`，`label_offset_ = size_links_level0_ + data_size_`。

取内部数据靠 `getDataByInternalId(id) = data_level0_memory_ + id * size_data_per_element_ + offsetData_`；取 level 0 链接靠 `get_linklist0(id)`，其位置是 `data_level0_memory_ + id*size_data_per_element_ + offsetLevel0_`（`offsetLevel0_` 是 0）。

### 高层链接在哪

每个点的高层链接单独分配（`linkLists_[id]` 指向一块内存），块大小 `size_links_per_element_ = maxM_ * sizeof(tableint) + sizeof(linklistsizeint)`；第 `level` 层的链接位置是 `linkLists_[id] + (level-1) * size_links_per_element_`。`get_linklist_at_level(id, level)` 对 level 0 走 `get_linklist0`，否则走 `get_linklist`——这一个函数把两种存储位置的差异收在一处。

### 查询时走的两种 searchBaseLayer

`searchBaseLayer`（参数带层号）用于插入时的探索，比较里会跳过 `isMarkedDeleted` 的点；`searchBaseLayerST`（简写 ST = search-time）用于查询，带两个模板参数 `bare_bone_search` 与 `collect_metrics`，并能接 `isIdAllowed` 过滤器与 `stop_condition` 提前停止条件。两个函数都用两个优先队列：`top_candidates` 存最近的一批，`candidate_set` 存待展开的候选。

### 访问过没有怎么记

每次搜索从 `visited_list_pool_->getFreeVisitedList()` 借一份 `VisitedList`：它有一个 `mass` 数组与一个 `curV` 标记值。判断一个点是否访过只需 `visited_array[id] == visited_array_tag`；结束时 `releaseVisitedList(vl)` 还回池。这种「一个标记值代替清零整张表」的做法，在图搜索这类每次都要重置访问集的场景里很常见。

### 为什么能「从高层往下走」

因为高层点少、边长。既然每个点的层数是指数分布抽的，层数越高的点就越稀少，于是高层的图是当前数据的一个粗粗的「缩小版」，在少数个点之间走几步就能抵达大致的位置；到了第 0 层，点多了之后再在邻区里精细找。这和「先粗筛再精排」是一个思路。

### 图的属性都有一个上限

每个点在每层的边数上限由 `maxM_`（高层）与 `maxM0_`（第 0 层）决定。因为存储位置是算出来的（`首地址 + 层号*每层字节数`），这个上限必须在分配时就定下，不能后面再长。这是为什么 `size_links_level0_`、`size_links_per_element_` 在构造时就算好了。

### 删除是标记，不是移除

`markDelete(label)`、`unmarkDelete(label)`、`isMarkedDeleted(internalId)` 这三个函数说明删除不会把点从图里抽掉，只在它第 0 层链接区首字的高位上打一个标记；查询与插入时都会看这个标记（`searchBaseLayer` 里 `if (!isMarkedDeleted(candidate_id))`）。要真删，走 `replace_deleted` 那套「替换已删点」的路径。

### 这两个函数的共同形式

两个搜索函数的骨架都是：取一份 visited 数组、把起点的距离丢进两个优先队列、然后循环弹出候选 → 读它的链接区 → 逐个算距离 → 比当前下界近就收纳 → 直到优先队列空或触发提前终止。区别只在三处：是否看删除标记、是否调过滤器、提前终止的条件。把两份写得很像是为了让插入（不看删除标记、宽度 ef_construction_）与查询（宽度 ef、可过滤）各自最快。

最后还有一个小细节：offsetLevel0_ 在构造时被设成 0，也就是说第 0 层链接区就从每个点的起始地址算起；这一个字段看上去多余，是为了让 get_linklist0 与在第一个参数里传入自己内存基址的那个巴生写得一致。

## 数据结构长什么样

### 构造时的几个量

| 量 | 值 | 说明 |
|---|---|---|
| `M_` | 参数 `M`，上限 10000 | 超了会警告并截到 10000 |
| `maxM_` | `M_` | 高层每点最多多少条边 |
| `maxM0_` | `M_ * 2` | 第 0 层可放两倍 |
| `mult_` | `1 / log(1.0 * M_)` | 层数分布参数 |
| `revSize_` | `1.0 / mult_` | `getRandomLevel` 用 |
| `ef_construction_` | `max(ef_construction, M_)` | 至少等于 M |
| `ef_` | 10 | 默认查询 ef |

### 每个点的辅助数组

`element_levels_` 是 `max_elements` 个元素的向量，记每个点有几层（所以第 `k` 层有边意味着 `element_levels_[k] >= k`）；`link_list_locks_` 是每个点一把互斥锁，保护它的链接区；`cur_element_count` 是当前点数（`std::atomic`），`num_deleted_` 是已删点数。

### 一个点的「层」

`getRandomLevel(double reverse_size)` 是 `r = -log(U(0,1)) * reverse_size; return (int) r;`——分布的期望是 `revSize_` 左右，值越大越少见。`M_` 越大，`log(M_)` 越大，`mult_` 越小，`revSize_ = log(M_)` 越大，于是**层数期望越大、图越高**。

### 一个点的层级怎么存

`element_levels_` 是 `std::vector<int>`（大小 `max_elements`）。一个点在哪几层有边，就看它的值：值为 `L` 则第 `0..L` 层都有它的链接区，但其中可能空着。`mutuallyConnectNewElement` 里两次出现 `if (level > element_levels_[selectedNeighbors[idx]]) return Status("Trying to make a link on a non-existent level");`——就是用这个数组校验「这条边要挂到的层存不存在」。

### 第 0 层链接区的布局

第 0 层链接区首字是 `linklistsizeint`（后面跟 `maxM0_` 个 `tableint`）。`get_linklist0(id)` 算出首地址；读个数用 `getListCount(ll)`（低 16 位），写个数用 `setListCount(ll, n)`。高层区一模一样，只是每层少半（`maxM_` vs `maxM0_`）。

### 入口点与最高层

`enterpoint_node_` 是查询的起点，`maxlevel_` 是当前最高层。构造时两者分别是 `-1` 与 `-1`（用 `tableint`）；第一个点被放进去后就被设成它与它的层数。

### 多线程下的锁

`link_list_locks_` 每点一把。`mutuallyConnectNewElement` 里注释写着「只在更新时加锁，因为新增时点自己的锁已经持有」；对每个邻居则单独上锁。`label_lookup_` 有自己的 `label_lookup_lock`。

### label 到内部 id 的映射

`label_lookup_` 是 `std::unordered_map<labeltype, tableint>`，把外部 label 映到内部 id；反向有 `getExternalLabel(internalId)`（从 `data_level0_memory_` 里该点 label 区域读）。查一个点必须两边能互相查到：外部 label 用来去重与对外，内部 id 用来寻址与列表下标。

### 向量的存处

`data_size_ = s->get_data_size()` 由度量对象给出（比如 L2 下 float 向量的字节数）；它与链接区、label 共用同一个每点段。所以同一个点的「向量 + label」是连续的，这对查询路径上频繁读向量、取 label 十分友好 —— 一次算基址、后面几次偏移就都是它。

### 重新分配时的动作

`resizeIndex(new_max_elements)` 不能把上限调小到当前点数以下（`new_max_elements < cur_element_count` 报错）；它会把 `data_level0_memory_` 与 `linkLists_` 都 `realloc` 到新大小、把 `element_levels_` 重新 `resize`、将 `link_list_locks_` 换成新尺寸的 `std::mutex` 向量、并重建 `visited_list_pool_`。构造时 `max_elements_` 就是这个上限。

### 一个 point 的 level0 区段（文字图）

```
[ linklistsizeint | tableint x maxM0_ ... ][ data: data_size_ 字节 ][ labeltype ]
  ↑ offsetLevel0_ = 0                   ↑ offsetData_              ↑ label_offset_
```

所有点首尾相接装在一块里，每点定长，就可以用 `id * size_data_per_element_` 直接算地址。

最后还有一个小细节：`offsetLevel0_` 在构造时被设成 0，也就是说第 0 层链接区就从每个点的起始地址算起；这一个字段看上去多余，是为了让 `get_linklist0` 与在第一个参数里传入自己内存基址的那个实现写得一致。

## 怎么实现的

### 往图里加一个点

`addPoint(data_point, label, level)` 只是 `addPointWithLevel` 的包装（后者返回 `StatusOr`，失败时前者 `throw`）。往结构里走的路径大致是：拿新内部 id、把 level 0 链接区清空、把向量与 label 写进数据区、在 `label_lookup_` 里登记、然后从当前 `enterpoint_node_` 沿 `maxlevel_` 往下搜索，在每一层用 `searchBaseLayer` 找候选、再 `mutuallyConnectNewElement` 挂边。

### 搜索一层：searchBaseLayer

用两个优先队列：`top_candidates` 存「离查询最近的一批」（`ef_construction_` 宽），`candidateSet` 存待展开的候选（存负距离以便当小顶堆用）。起点是 `ep_id`，先算它到查询的距离当 `lowerBound`；之后每次弹出一个候选，把它在这层的邻居逐个算距离，若比当前下界近或 `top_candidates` 还没满 `ef_construction_`，就把它推进候选集合。

提前终止条件：`-curr_el_pair.first > lowerBound && top_candidates.size() == ef_construction_`，也就是「最近的那个候选都比第 `ef_construction_` 近的那条远」。访问过的点用 `visited_list_pool_` 里的 visited 数组打标——池化是为了多线程搜索时各自借一份，不用每次清零整张表。

### 选邻居：getNeighborsByHeuristic2

它不是简单取最近的 `M` 个，而是**启发式**：把候选按距离升序排，逐个检查它是否「与已选中的任何一个点都比离查询还近」——若不是，说明这个候选被已选的点遮住了，跳过；否则收进 `return_list`，直到凑够 `M` 个。最后把 `return_list` 放回 `top_candidates`。这样选出的邻居彼此分散，图上能走出更多条路。

### 挂边：mutuallyConnectNewElement

先 `getNeighborsByHeuristic2(top_candidates, M_)` 把候选裁到不超过 `M_` 个，抄成 `selectedNeighbors`（还留了一个 `next_closest_entry_point` 当下一层的入口）。然后做两件事：

1. **新点这边的边**：`*ll_cur` 这一层若已非空、又没标 `isUpdate`，直接返回错误（"The newly inserted element should have blank link list"）；否则 `setListCount` 写个数，把 `selectedNeighbors` 逐个写进 `data[idx]`；途中逐条校验「那个邻居真的有这一层」与「没有自连环」。
2. **邻居那边的回边**：对每个邻居加锁，取它在这一层的链接区。若它还没有连回新点：列表没满（`sz_link_list_other < Mcurmax`，其中 `Mcurmax = level ? maxM_ : maxM0_`）就追加；满了就把「新点」与「现有邻居」一起当候选，再 `getNeighborsByHeuristic2(candidates, Mcurmax)` 重选一轮写回去。

## 一次操作里数据怎么变

### 新点进入时的字段

- `cur_element_count` 从 N 变 N+1，新的内部 id 就是 N；
- `element_levels_[N] = level`（由 `getRandomLevel` 定）；
- 如果 `level > maxlevel_`：`maxlevel_ = level`、`enterpoint_node_ = cur_c`（入口点换成这个新点）；
- `label_lookup_` 里加一条 `label -> internal id`；
- `data_level0_memory_` 的对应字节段写进向量与 label。

### 邻居的列表长度

对每条新边：若邻居链接区未满，`setListCount(ll_other, sz_link_list_other + 1)` 且新点写进末尾；满了则整段被启发式选出的新集合覆盖，最后 `setListCount(ll_other, indx)`。所以**一次插入会让若干邻居的边数变化，而不是只改新点自己的**。

### 更新而不是新增时

`isUpdate=true` 时跳过「新点链接区必须为空」的检查，并且先查「邻居是否已经连了我」（`is_cur_c_present`），连了就不动。这就是 `updatePoint` 改向量后修复连接的基础。

### 新点进来的四步

1. 拿到新的内部 id —— 就是当前的 `cur_element_count`，然后把计数指往上推（它是 `std::atomic<size_t>`）；
2. 把 `element_levels_[id]` 设成抽到的层数，必要时给 `linkLists_[id]` 分配高层链接块；
3. 把向量与 label 写进 `data_level0_memory_` 里该点的区段；
4. 从当前入口点沿着各层搜索、找出候选邻居，用 `mutuallyConnectNewElement` 挂边；若新层数更高，更新 `enterpoint_node_` 与 `maxlevel_`。

### 挂边时两边都改

新点自己那侧：`setListCount(ll_cur, selectedNeighbors.size())`，再把每个邻居写进 `data[idx]`。邻居那侧：若未满 —— `data[sz_link_list_other] = cur_c; setListCount(ll_other, sz_link_list_other + 1)`；若已满 —— 把新点与现有邻居一起丢给 `getNeighborsByHeuristic2(candidates, Mcurmax)` 重选，再按 `indx` 个数 `setListCount(ll_other, indx)`。

### 路线与参数的连接点

`M_` 影响两处：`maxM0_ = 2*M_` 定了第 0 层可放多少边；`revSize_ = log(M_)` 定了层数的平均高度。`ef_construction_` 则影响 `searchBaseLayer` 的提前终止条件与 `top_candidates` 的宽度。

### 一个更新请求非完全是重做

`updatePoint(dataPoint, internalId, updateNeighborProbability)` 的做法是：先 `memcpy` 把向量覆盖掉；然后对该点在各层的一跳与（概率选择的）二跳邻居重新算距离、用 `getNeighborsByHeuristic2` 重选连接。这个过程只在浅层做一小圈，然后调 `repairConnectionsForUpdate` 把图童回正，而不是把这个点删了重加。

### 还有一个「就不动」的短路

`updatePoint` 开头有一句：若这个点既是入口点、图又只有它一个点（`entryPointCopy == internalId && cur_element_count == 1`），直接返回。告诉读者：更新里那些循环都假设有邻居可走；孤点图里这条早退就是为了避开「没有边」这种情况。

### 内部 id 是怎么出现的

新点的内部 id 就是当前的 `cur_element_count`，拿完就把它加一。因为这个计数是 `std::atomic<size_t>`，多线程同时 `addPoint` 时取到的两个 id 不会重复——至于后面在图里挂边要不要加更大的锁，那是 `link_list_locks_` 与 `label_lookup_lock` 的事。也正因为 id 按顺序分配，可以用 `cur_element_count` 直接当「已占用前缀」来遍历。

## 关键取舍

- **level 0 整块内存 vs 高层逐点分配**：level 0 是所有点都在的「大头」，「一次 malloc 一大块 + 下标算偏移」常数最低；高层点稀疏、有的点 ganze 没有高层链接，逐点需要时才分配更省内存。代价是访问不同层要走两条不同的函数。
- **启发式选邻居 vs 只看最近**：启发式选出的点彼此分散，能让查询少走「被一个密集簇吸住」的弯路；代价是插入时要在已选点上两两算距离，`O(M^2)`。
- **visited 数组池化**：查询与插入都用「访问过没有」的数组；池化避免为每次搜索分配/清零，代价是得多线程下每线程一份，内存与线程数成正比。
- **`M` 上限 10000**：构造时把过大的 `M` 截到 10000 并告警，避免一个参数把邻接内存撑爆。

- **层数用指数分布而不是固定每层几个点**：层数从 `-log(U)*revSize_` 抽，结果大多数点只在第 0 层、少数点上升到高层。好处是层与层之间平滑多样，代价是每次插入的层数随机，图的形状不可预测。
- **挂边时边包含「删那条边」**：邻居满了也不报错而是重选，使图总保持在一个稳定的稀疏度；代价是一次插入可能让若干邻居的边集合都变。
- **删标记而不是真删**：`isMarkedDeleted` 取链接区首字的高位，这一位放在 `linklistsizeint` 的高 16位，便于与个数共存一个字；代价是删除后点仍占内存直到替换或重建。

## 边界与常见误解

- **以为 `size_links_per_element_` 就是 level 0 的链接大小**：不是；level 0 用 `maxM0_`（2M）算，高层才用 `maxM_`（M）算。
- **以为高层链接在 `data_level0_memory_` 里**：不在；只在 `linkLists_[id]` 指向的单独块里。
- **以为 `addPoint` 失败会返回错误码**：它 `throw`；想拿错误码要调 `addPointWithLevel`（返回 `StatusOr<tableint>`）。
- **以为 `getRandomLevel` 的层数上限是 `maxlevel_`**：它没有截断，值来自指数分布；真正的「最高层」是这批点里层数的最大值，随插入而长。
- **以为 `getNeighborsByHeuristic2` 会保证选出 `M` 个**：开头 `if (top_candidates.size() < M) return;` 候选不足直接原样返回，最后入选的可能少于 `M`。

- **以为 `get_linklist0` 与 `get_linklist_at_level` 返回的都是「列表开头指针」**：是的，但一个在第 0 层内存里、一个在 `linkLists_` 里。两者不能互串。
- **以为新点只改自己的书位**：挂边是互相的，邻居的链接区也会被改，而且每个邻居需单独上锁。
- **以为 `getListCount` 读的是整个 `linklistsizeint`**：只读低 16 位；高 16 位是删除标记位。
- **以为 `M` 可以无限大**：构造时超过 10000 会被截到 10000。

- **以为 `searchBaseLayer` 返回的是单个最近点**：它返回的是一个优先队列，宽度是 `ef_construction_`，仍然要经过启发式筛选。
- **以为构造时 `max_elements` 选小了就没救**：可以调 `resizeIndex` 重新分配，但只能往大。
- **以为 `element_levels_` 是该点在各层的度数**：它只记层数（最高在第几层），每层的边数定义在链接区首字里。
- **以为「一个点的链接区都同长」**：第 0 层是 `maxM0_` 个槽，高层是 `maxM_` 个槽，不同层的每点区段长度不一样。
- **以为高层链接区一定已经分配**：只有 `element_levels_[id] > 0` 的点才需要单独分配，否则 `linkLists_[id]` 可能为空。

## 源码落点

- `hnswlib/hnswalg.h`：`HierarchicalNSW`（约 24 行起）、构造函数（约 100 行起）、`getRandomLevel`（227 行）、`searchBaseLayer`（246 行）、`get_linklist0` / `get_linklist` / `get_linklist_at_level`（518–535 行）、`getNeighborsByHeuristic2`（475 行）、`mutuallyConnectNewElement`（538 行）、`resizeIndex`（664 行）、`addPoint`（1100 行）、`updatePoint`（1108 行）。
- `hnswlib/visited_list_pool.h`：`VisitedListPool` 与 `VisitedList`。

## 参考

- [hnswlib 源码仓库](https://github.com/nmslib/hnswlib)：`hnswlib/hnswalg.h`、`hnswlib/visited_list_pool.h`，本页符号的出处。
- [hnswlib README](https://github.com/nmslib/hnswlib/blob/master/README.md)：参数（M、ef_construction、ef）的语义。

## 与主核 / AI 的关系

主核若要做向量索引，HNSW 这几条是直接可用的：level 0 一整块连续内存（把最常见的访问路径压到一次基址加偏移）、高层稀疏链接按需分配、邻居选择用启发式而不是纯最近。另一条更重要——**把 `M` 的语义分两处**（level 0 用 2M、高层用 M），这样实现里「第 0 层要更密」这件事不用再额外记。

本页的存储布局设计对主核的提示是「把最热路径的数据放连续」：第 0 层的连接与向量对每个点都会访问，就给它一整块连续内存；上层只有少数点用到，就拉到单独的块。AI 方向的提示是：对「相似度检索」这类每次都要经过相邻列表与向量的计算，把数据布局与计算循环紧紧贴在一起（这里是向量紧跟在该点链接区后面）可以省掉不少指针追踪与缓存失效。
