---
project: vespa
feature: global-filter
title: 全局过滤器：图搜索中的可见性约束
page_type: feature
schema_version: 2
refs:
  - path: searchlib/src/vespa/searchlib/queryeval/global_filter.h
    symbols: [GlobalFilter, is_active, size, count, check, ptr_if_active, create]
  - path: searchlib/src/vespa/searchlib/queryeval/global_filter.cpp
    symbols: [Inactive, EmptyFilter, BitVectorFilter, MultiBitVectorFilter, MakePart, countTrueBits, testBit]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index.h
    symbols: [GlobalFilterWrapper, check, clamp_nodeid_limit]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp
    symbols: [search_layer_helper, filter_wrapper, try_mark, clamp_nodeid_limit, search_layer_filter_first_helper]
  - path: searchlib/src/vespa/searchlib/queryeval/nearest_neighbor_blueprint.cpp
    symbols: [set_global_filter, perform_top_k, FallbackFilter, _global_filter_hit_ratio, EXACT_FALLBACK]
---

# 全局过滤器：图搜索中的可见性约束

## 先讲个场景

你给一个向量索引加了权限过滤：不同租户只能看到自己的文档。查询时 `tenant == "acme"` 与 `nearestNeighbor(embedding, q)` 一起下发，希望在图搜索里就把不可见文档挡掉，而不是搜完再丢。Vespa 的做法是把过滤条件先编成一个位向量（白名单：可见文档的位为 1），包成 `GlobalFilter` 对象，一路传到 C++ 图搜索。图搜索每访问一个邻居，都先用 `filter_wrapper.check(docid)` 查位——不可见节点不进结果堆，也不参与 `limit_dist` 的收紧。

这里有三个反直觉处。第一，不可见节点虽然不进结果，但**访问标记照样打上**——`visited.try_mark` 在过滤检查之前，所以它在这一次查询里不会再被访问第二次，即使从另一条路径到达。第二，不可见节点不算距离，却可能让图"断路"：原本三跳可达的可见节点，若中间节点都不可见，搜索就绕不过去，召回会掉但不归零——图往往有其他路径可绕。第三，`GlobalFilter` 有四种实现：没过滤时是 `Inactive`（`check` 调用会 `abort()`，所以代码必须先查 `is_active()`），过滤结果为空是 `EmptyFilter`（`count=0`、`check` 恒 false），单段位图是 `BitVectorFilter`，多线程分段是 `MultiBitVectorFilter`。这一页把这四种形态、位图怎么生成、以及过滤器在图搜索里何时被查、何时只被记账讲清楚。读懂之后你会明白，为什么"加了个过滤条件"有时会让召回静默下降，以及为什么 `ptr_if_active()` 这个小小的辅助方法是全仓最常用的入口。

## 一句话职责

`GlobalFilter` 是 HNSW 图搜索的可见性白名单：由查询蓝图生成并持有，通过 `is_active()`/`count()`/`check(docid)` 三个方法对外服务；图搜索用 `GlobalFilterWrapper` 把 SINGLE/MULTI 两种索引形态的过滤检查统一成一次 `check`，在邻居入候选堆与结果堆之前挡掉不可见 docid，并用 `clamp_nodeid_limit` 缩小扫描范围——不可见节点不进结果、不算距离，但仍打访问标记。

## 机制是什么

### 白名单语义与四个实现

`global_filter.h` 的注释写明：过滤器持有的是一个白名单位向量，可能成为命中的文档位置 1，确定被过滤掉的位置 0。接口四个虚方法：`is_active()`、`size()`、`count()`、`check(docid)`，加一个 `ptr_if_active()` 辅助——`is_active()` 为真返回 `this`，否则 `nullptr`。`global_filter.cpp` 里有四个实现：

| 实现 | is_active | count | check(docid) | 用途 |
|---|---|---|---|---|
| `Inactive` | false | `abort()` | `abort()` | 无过滤条件；调用方必须先查 is_active |
| `EmptyFilter` | true | 0 | 恒 false | 过滤结果为空；文档全不可见 |
| `BitVectorFilter` | true | `vector->countTrueBits()` | `vector->testBit(docid)` | 单个位图，最常见形态 |
| `MultiBitVectorFilter` | true | 预存 `total_count` | 按 `splits` 找段再 `testBit` | 多线程分段生成的位图 |

`Inactive` 的 `count()`/`check()` 直接 `abort()` 不是疏忽，而是刻意的"误用即崩"设计：既然 `ptr_if_active()` 提供了安全入口，绕过它直接 `check` 就是调用方 bug。`EmptyFilter` 同样极端：`count()` 返回 0，`check()` 恒 false，等于告诉所有搜索器"没有任何文档可见"——查询会快速返回空结果，不必扫图。

### 位图怎么从蓝图生成

`GlobalFilter::create(Blueprint&, docid_limit, thread_bundle, trace)` 是主入口。它把 `[1, docid_limit)` 按线程数切成若干段（`per_thread + (parts.size() < rest_docs)` 处理余数），每段造一个 `MakePart` 任务，在 `thread_bundle.run(parts)` 里并行执行。`MakePart` 跑蓝图得到三态结果：`Trinary::False` 表示该段没有任何文档可能命中，`True` 表示全部可能命中，`Undefined` 表示有筛选结果、产出位图。汇总时：任一段是 `False` 直接返回 `EmptyFilter`（全空），任一段是 `True` 直接返回 `Inactive`（过滤多余，不需要了），其余把所有段位图交给 `create(vectors)` 合成 `MultiBitVectorFilter`（单段则退化为 `BitVectorFilter`）。这三态短路是重要的优化：全匹配时不背位图的内存与查位开销，全不匹配时连图都不用搜。

### MultiBitVectorFilter 的分段查位

`create(std::vector<std::unique_ptr<BitVector>> vectors)` 把多段位图拼成一个过滤器：它记录 `splits`（每段的结束 docid）、`total_size`（最后一段的 size）与 `total_count`（各段 `countTrueBits()` 之和）。`check(docid)` 用一个 while 循环 `while (i < splits.size() && docid >= splits[i]) ++i;` 找到所属段，再 `vectors[i]->testBit(docid)`。分段的好处是并行生成位图——大索引上单线程遍历全部 docid 太慢；代价是每次 check 多一次线性扫描 splits（段数等于线程数，通常很小）。`clamp_nodeid_limit` 对 SINGLE 型用 `filter->size()` 把节点上限收紧，对 MULTI 型则不做——因为多向量属性里 docid 与 nodeid 不是一一对应，不能简单按 docid 上限钳住 nodeid。

### GlobalFilterWrapper：统一 SINGLE 与 MULTI

`hnsw_index.h` 里的 `GlobalFilterWrapper<type>` 是模板特化：SINGLE 型存一个 `const GlobalFilter*`，`check(docid)` 是 `!_filter || _filter->check(docid)`——没有过滤器就一律通过；`clamp_nodeid_limit` 把 nodeid 上限收紧到 `min(nodeid_limit, filter->size())`。MULTI 型多存一个 `_docid_limit`（构造时取 `filter->size()`），`check` 是 `!_filter || (docid < _docid_limit && _filter->check(docid))`——先检查 docid 是否越界，再查位；`clamp_nodeid_limit` 是空操作。这个包装器让图搜索代码不必写两套：同一句 `filter_wrapper.check(link.neighbor_docid)` 在两种索引形态下都正确。NULL 过滤器时 `check` 恒真、`clamp` 不动——这就是"无过滤"路径的统一表示，调用方不需要分支。

### 图搜索里何时查过滤器

`search_layer_helper` 的主循环里，过滤器出现在三处。其一，入口点压进候选堆时：`if (!filter_wrapper.check(entry.docid))` 就把入口从 `best_neighbors` 弹出（有 `CHECK(best_neighbors.peek().size() == 1)` 保证此时堆里只有它）；候选堆里仍留着它作导航起点。其二，邻居处理时：`visited.try_mark(neighbor_nodeid)` 在 `filter_wrapper.check` 之前——不可见节点被打上访问标记，`count_visited_node()` 也记账，但 `best_neighbors.emplace` 的条件 `dist_to_input < limit_dist && filter_wrapper.check(docid)` 不满足，所以不进结果堆。其三，`candidates.emplace` 只看距离、不看过滤——不可见节点照样进候选堆参与导航，但永远不会进结果。这个分布是理解"过滤器挡住整片子图"的关键：挡的是结果，不是导航；导航仍按距离在最邻近域里走，只是走到不可见节点时找不到结果而已。

### 它不解决什么

全局过滤器不重新构图：位图只是查询期的可见性视图，图节点与边都保持不变。它不保证召回不下降——不可见节点仍参与邻居扩展的候选判定，却可能切断通往可见区域的路径。它不做权限校验本身：`check` 只查位图，位图的正确性由上游蓝图负责。它也不参与排序——只决定哪些文档能进最近邻候选集，最终分数由 rank profile 算。

### 上下游是谁

上游是查询蓝图：搜索框架根据 YQL 里的过滤条件生成位图并调 `GlobalFilter::create`，`NearestNeighborBlueprint::set_global_filter` 接收它，算命中率、决定是否回退精确搜索或启用 filter-first（见 f33/f37）。下游是图搜索：`perform_top_k` 把 `_global_filter` 传给 `find_top_k_with_filter`，再经 `top_k_candidates` 到 `search_layer` 或 `search_layer_filter_first`，两者都用 `GlobalFilterWrapper`。邻居是 lazy filter 与 FallbackFilter：蓝图里若有 lazy filter，`perform_top_k` 用 `FallbackFilter::create(*_global_filter, *_lazy_filter)` 把两者合成一个过滤器——可见性约束可以叠加。

<figure class="wiki-viz" data-viz="vespa-gfilter-node-checks" data-kind="graph-relate" data-title="图节点到全局过滤器与访问标记的检查关系"></figure>

## 数据结构长什么样

### GlobalFilter 接口

```cpp
class GlobalFilter : public std::enable_shared_from_this<GlobalFilter> {
public:
    virtual bool is_active() const = 0;
    virtual uint32_t size() const = 0;
    virtual uint32_t count() const = 0;
    virtual bool check(uint32_t docid) const = 0;
    const GlobalFilter* ptr_if_active() const { return is_active() ? this : nullptr; }
    static std::shared_ptr<GlobalFilter> create();
    // ... 其他 create 重载
};
```

继承 `enable_shared_from_this` 是为了让过滤器在蓝图与搜索器之间以 `shared_ptr` 安全传递——多个搜索器可以共享同一个过滤器对象而不用复制位图。`is_active()` 区分 Inactive 与真实过滤器；`size()` 给位图覆盖的 docid 上限；`count()` 给可见文档数，蓝图用它算命中率；`check()` 是热路径上的逐文档判定，必须足够快（一次位测试）。四个方法都是纯虚，四个实现各给一份。

### 三态 MakePart 与并行汇总

`MakePart` 继承 `Runnable`，持有蓝图、段起点与终点、trace。每段并行跑完后，`PartResult` 有三态：`matches_any=False`（无位图）、`True`（无位图）、`Undefined`（有位图）。`create(Blueprint&)` 汇总时按段结果短路：遇 `False` 返回 `EmptyFilter`，遇 `True` 返回 `Inactive`，否则收集位图。构造函数里 `uint32_t per_thread = (docid_limit - docid) / num_threads` 与 `rest_docs` 处理均分余数，`CHECK(parts.size() <= num_threads)` 保证不多起线程，`CHECK((docid == docid_limit) || parts.empty())` 保证覆盖完整。这个结构让位图生成随线程数线性加速，而汇总只需要一次线性扫描。

### 位图过滤器的内存与计数缓存

`BitVectorFilter` 只有一个 `std::unique_ptr<BitVector> vector`，`count()` 每次调 `vector->countTrueBits()`——`BitVector` 内部有缓存计数，`create(docids, size)` 在批量 setBit 后特意调 `invalidateCachedCount()`，让首次 `count()` 重算。`MultiBitVectorFilter` 把各段 count 预先加起来存成 `total_count`，`check` 按 splits 找段——这是用一点查找成本换并行生成能力。`EmptyFilter` 的 `count()` 直接返回 0，`check()` 恒 false，`size()` 仍返回 docid_limit——这让 `clamp_nodeid_limit` 即使面对空过滤也不会越界，只是图搜索很快因候选为空而结束。

| 实现 | 持有数据 | `check` 成本 | `count` 来源 |
|---|---|---|---|
| `Inactive` | 无 | 不可调用（abort） | 不可调用 |
| `EmptyFilter` | `docid_limit` | 常量 false | 常量 0 |
| `BitVectorFilter` | 单个 BitVector | 一次 testBit | `countTrueBits()` |
| `MultiBitVectorFilter` | 多段位图 + splits + total_count | 线性找段 + testBit | 预存 total_count |

### SINGLE 与 MULTI 的包装差异

`GlobalFilterWrapper<SINGLE>::check(docid) = !_filter || _filter->check(docid)`，`clamp_nodeid_limit` 把上限收紧到 `min(nodeid_limit, filter->size())`。`GlobalFilterWrapper<MULTI>::check(docid) = !_filter || (docid < _docid_limit && _filter->check(docid))`，`clamp_nodeid_limit` 空操作。差别源于索引形态：SINGLE 是一文档一节点，docid 与 nodeid 大致同区间，可以按过滤器的 docid 上限钳住 nodeid；MULTI 是一文档多向量多节点，nodeid 数量远大于 docid 上限，钳位会错误截断，所以只做 docid 越界检查。这个模板特化是"同一份图算法适配两种节点语义"的样板。

### 三种过滤器的组合

`perform_top_k` 里，全局过滤器与 lazy filter 可以叠加：`if (_lazy_filter && _lazy_filter->is_active())`，若全局过滤器也 active，用 `FallbackFilter::create(*_global_filter, *_lazy_filter)` 合成一个——`FallbackFilter` 本身也是 GlobalFilter 的子类，所以图搜索看到的是统一接口。合成后的过滤器先数 `_lazy_filter_hits = use_filter->count()` 算命中率，再传给 `find_top_k_with_filter`。位图叠加在过滤器层完成，图搜索侧毫无感知——这是接口抽象的一个好处：可见性约束的来源可以多样，消费端只认 `check`。

### 过滤器 ownership 与生命周期

`GlobalFilter` 继承 `enable_shared_from_this`，所有 `create()` 重载返回 `std::shared_ptr<GlobalFilter>`。蓝图把过滤器存成共享指针（`_global_filter`），`perform_top_k` 里可能再包一层 `FallbackFilter`，两者都通过 `shared_from_this()` 或 `shared_from_this()` 派生的共享指针持有同一个底层位图。这样同一份位图可以被多个搜索迭代器、多个并行段同时读，而不必复制——位图在大索引上可能占据兆字节级内存，复制是不可接受的。过滤器本身不含可变状态：`check` 是 const、`count` 是 const、位图生成后不再修改（构造期 `invalidateCachedCount()` 之后只做读）。这种不可变性让无锁共享成为可能——热路径上一次 `testBit` 不需要任何同步，这是它能放在每个邻居判定处的前提。

## 怎么实现的

### 第一步：从查询条件到位图

搜索框架解析 YQL 过滤条件后，生成一棵过滤蓝图。`GlobalFilter::create(Blueprint&, docid_limit, thread_bundle, trace)` 按线程数分段并发出 `MakePart` 任务。每个任务在自己的 docid 区间里跑过滤蓝图：若区间内没有任何文档可能命中，返回 `Trinary::False`；若全部命中，返回 `True`；否则产出位图（`Undefined`）。并行执行完 `thread_bundle.run(parts)`，`insert_traces` 把各段耗时写进 trace，然后汇总三态：任一 False 返回 `EmptyFilter`，任一 True 返回 `Inactive`（"过滤根本不需要"），否则合成位图过滤器。这一步把"查询条件"变成"可见文档集合"的位图，是后续所有检查的数据源。

### 第二步：蓝图接住过滤器

`NearestNeighborBlueprint::set_global_filter` 把传进来的过滤器存成 `_global_filter`，置 `_global_filter_set = true`。若 `_approximate` 且近邻索引存在，按过滤器状态分两路：active（pre-filtering）时 `_global_filter_hits = _global_filter->count()`、`_global_filter_hit_ratio = hits / num_docs`，命中率低于近似阈值就设 `EXACT_FALLBACK`、不设 pending；否则设 `_pending_index_search = true`。不 active（post-filtering）时走目标放大分支。这里 `count()` 的开销只在蓝图期付一次，图搜索热路径上只调 `check()`——把贵的计数与便宜的查位分到不同阶段，是性能设计的关键。

### 第三步：perform_top_k 选择过滤器形态

`perform_top_k` 分三路：lazy filter active 时，若全局过滤器也 active，用 `FallbackFilter::create` 合成；否则用 lazy filter。仅全局过滤器 active 时直接用它。都没有时走无过滤的 `find_top_k`。前两路调 `find_top_k_with_filter`，把过滤器引用传下去；第三路传 `nullptr`。三条路最后都由 `top_k_by_docid` 处理——它接的是 `const GlobalFilter* filter`，`nullptr` 表示无过滤。`GlobalFilterWrapper` 在 helper 里构造，NULL 时 `check` 恒真、`clamp` 不动，所以无过滤路径与有过滤路径共用同一份 helper 代码。

### 第四步：top_k_candidates 的入口点过滤

`top_k_candidates` 取图入口节点、算入口距离、从最高层逐级下降到第 0 层，把入口点压进 `best_neighbors`。然后进入 helper 前，有一段专门处理入口不可见的情况：构造 `GlobalFilterWrapper`，把 `best_neighbors.peek()` 里的入口候选逐个压进 `candidates`、打访问标记；若 `!filter_wrapper.check(entry.docid)`，就 `CHECK(best_neighbors.peek().size() == 1)` 后把入口从结果堆弹出。候选堆仍留着它——它是导航起点，即使自己不可见，也可能通往可见区域。这一步保证结果堆从一开始就不含不可见文档，而导航图保持完整。

### 第五步：邻居处理中的三处过滤器调用

`search_layer_helper` 每弹出一个候选，先 `filter_wrapper.clamp_nodeid_limit(nodeid_limit)` 在入口处收紧上限，然后遍历链接数组。对每个邻居：nodeid 超上限跳过；`visited.try_mark(neighbor_nodeid)` 打标记，**标记在过滤检查之前**；`stats.count_visited_node()` 记账；`acquire_docid` 后 `neighbor_link_metas.emplace_back` 把邻居收进待算距离的批次。随后 `calc_distance` 算距离，`if (dist_to_input < (1.0 + slack) * limit_dist) candidates.emplace(...)` 进候选堆——这里不看过滤；只有 `if (dist_to_input < limit_dist && filter_wrapper.check(link.neighbor_docid))` 才 `best_neighbors.emplace(...)` 进结果堆。三处调用的分布说明：过滤器挡的是结果准入，不是候选准入，也不是访问记账。

### 第六步：filter-first 路径里的过滤器更靠前

`search_layer_filter_first_helper` 把检查又提前了一步：`exploreNeighborhoodByOneHop` 里 `visited.try_mark` 之后直接 `if (filter_wrapper.check(neighbor_docid)) found.push_back(...)`，只有通过的 nodeid 才进入 `neighborhood`；主循环对 `neighborhood` 算距离时源码注释说"不必再 check"。两条路径对"访问标记先于过滤"的纪律一致，差别只在结果收集时机：普通路径算完距离才查过滤，filter-first 在收集时就查、算距离时不再查。无论哪条路径，不可见节点都已被 `visited` 标记，不会再被第二次访问。

### 第七步：不可见节点如何切断路径又留着绕行

考虑一条图链 A→B→C，B 不可见但 A、C 可见。搜索到 A 时展开邻居 B：`try_mark(B)` 打标记、`count_visited_node` 记账、算距离后进 `candidates`，但 `filter_wrapper.check(B)` 为 false，B 不进 `best_neighbors`。候选堆里 B 的距离合格，所以下一轮可能弹出 B 并展开它的邻居 C——此时 C 会被 `try_mark` 并查过滤，通过就进结果。也就是说，不可见节点 B 仍参与导航扩展，搜索能绕到 C；但如果 B 的距离太差进不了候选堆，这条路径就断了，C 只能靠其他邻居到达。这就是"召回会掉但不归零"的结构性原因：图的高连通度提供了多条替代路径，过滤器只切断其中一部分。

### 第八步：clamp_nodeid_limit 的边界收缩

SINGLE 型包装器的 `clamp_nodeid_limit` 把 nodeid 上限收紧到 `min(nodeid_limit, filter->size())`。`search_layer_helper` 在构造包装器后立刻调用它，之后所有邻居判断 `if (neighbor_nodeid >= nodeid_limit) continue;` 都用收紧后的上限——docid 空间之外的节点根本不展开。`EmptyFilter` 的 `size()` 返回 docid_limit，所以即使全空也不会把上限收到零以下导致越界；`BitVectorFilter` 的 `size()` 是位图长度，正好是有效 docid 上限。MULTI 型不做钳位，靠 `check` 里的 `docid < _docid_limit` 判断越界——因为 nodeid 数量可能远大于 docid 上限，钳位会误伤。

### 第九步：从命中率到回退的反馈环

`count()` 算出的可见文档数不仅用于蓝图估算，还决定查询走哪条大路：命中率太低（低于近似阈值）触发 `EXACT_FALLBACK`，图搜索根本不执行，过滤器转而给精确迭代器用；命中率适中但偏低时 `_low_hit_ratio` 为真，走 filter-first 多跳路径；命中率高时走普通图搜索。同一个 `GlobalFilter` 对象在这三条路上都被复用，只是消费方式不同。这个反馈环说明全局过滤器不只是"查位工具"，它还是查询策略选择的数据源——`count()` 的结果塑造了整条搜索路径。

<figure class="wiki-viz" data-viz="vespa-gfilter-bypass-trace" data-kind="trace-path" data-title="不可见节点被跳过但仍经候选堆绕行到可见节点"></figure>

## 一次操作里数据怎么变

设一张小图：入口 E（docid=0）、A（1，可见）、B（2，不可见）、C（3，可见）、D（4，不可见），边是 E-A、A-B、B-C、A-D、D-C。过滤器位图是 `{1,3}`（docid 1 和 3 可见），`targetHits=2`。

1. **生成位图**：过滤蓝图扫描 docid 空间，产出 `BitVectorFilter`，`size()=5`、`count()=2`、`check(1)=true`、`check(2)=false`。

2. **蓝图判定**：`_global_filter_hit_ratio = 2/5 = 0.4`，高于近似阈值 0.05，不回退；`_low_hit_ratio = 0.4 < filterFirstThreshold(0.05)` 为假，走普通图搜索。

3. **入口处理**：入口 E 的 docid=0 不可见，`check(0)` 为 false → 从 `best_neighbors` 弹出；但仍在候选堆里当导航起点，`visited.mark(0)`。

4. **第一轮**：弹出 E，展开邻居 A：`try_mark(1)`、`count_visited_node`、算距离、进候选堆；`check(1)` 为 true → 进 `best_neighbors`（第 1 条命中）。

5. **第二轮**：弹出 A，展开 B 与 D：两者都 `try_mark`、记账、算距离、进候选堆；`check(2)=false`、`check(4)=false` → 都不进结果堆。此时结果堆只有 A 一条。

6. **第三轮**：候选堆里 B、D 距离都合格，依次弹出。展开 B 的邻居 C：`try_mark(3)`、算距离、进候选堆、`check(3)=true` → 进 `best_neighbors`（第 2 条命中）。展开 D 的邻居 C 时 C 已标记，`try_mark` 返回 false，整条跳过——不会重复计数。

7. **收尾**：`best_neighbors` 有 A、C 两条，`limit_dist` 是 C 的距离。`get_neighbors(2, threshold)` 截到 2 条、按距离筛、按 docid 排序返回。B、D 虽不可见，却在导航中把 C 接了出来——如果 A-C 没有直连边，这就是唯一的路径；若 B、D 的距离差到进不了候选堆，C 就丢了，召回从 2 掉到 1。

整个过程里，过滤器只做了四次 `check`（入口、A、B、D、C 共五次，其中入口与 A、B、D、C 各一次），却决定了谁进结果、谁只是导航中介。`visited` 标记与 `count_visited_node` 对所有展开过的节点一视同仁——所以 `AnnStats` 里的 `nodes_visited` 包含不可见节点，这是"为什么访问数高但结果少"的直接解释。

### 换成 EmptyFilter 与 Inactive 会怎样

同样这张图，若过滤条件是"租户不存在"，`create(Blueprint&)` 的汇总段里出现 `Trinary::False`，直接返回 `EmptyFilter`：`is_active()` 为真、`count()` 返回 0、`check()` 恒 false。蓝图算命中率 0/5 = 0，触发 `EXACT_FALLBACK`，图搜索根本不执行；即便执行，入口点 `check(0)` 为 false 会被弹出，候选堆耗尽后返回空集。这条路径连位图都不生成，是最便宜的"全不可见"处理。反过来若条件是"所有文档都可见"，某段返回 `Trinary::True`，`create` 直接返回 `Inactive`：`is_active()` 为 false，`ptr_if_active()` 给 `nullptr`，`GlobalFilterWrapper::check` 恒真、`clamp_nodeid_limit` 不动，图搜索走无过滤路径——A、B、C、D 全部可进结果堆，位图查位的开销完全省掉。同一个查询接口，三种过滤器实现走出的路径与代价完全不同，这正是三态短路设计的价值。

### 多线程生成的分段边界

把上面 5 个 docid 的空间放到 4 线程环境里，`per_thread = (5-1)/4 = 1`、`rest_docs = 0`，`MakePart` 会被切成 docid 区间 [1,2)、[2,3)、[3,4)、[4,5)。若第二段的过滤蓝图结果是 False（该段无命中），汇总时直接返回 `EmptyFilter`，其余并行结果作废。若每段都有命中，则四段位图合成 `MultiBitVectorFilter`：`splits = [2,3,4]`、`total_size = 5`、`total_count` 是四段 `countTrueBits()` 之和。`check(3)` 时 while 循环从 `splits[0]=2` 走一圈（3≥2、3≥3 都成立，i 到 3 越界停），命中第三段位图——注意边界 docid 3 落在第三段，因为 splits 存的是每段的结束值、`docid >= splits[i]` 才跨段。这个边界行为是查位正确性的关键，写过滤位图时 docid 起点从 1 开始而非 0（`create(Blueprint&)` 里 `uint32_t docid = 1`）也与此一致。

## 关键取舍

<figure class="wiki-viz" data-viz="vespa-gfilter-strategy-fork" data-kind="flow-chart" data-title="过滤命中率决定精确回退、filter-first 与普通图搜索的分叉"></figure>

**白名单位图 vs 逐次求值过滤条件。** 把过滤结果预先编成位图，热路径上 `check` 只是一次位测试；代价是查询开始时要并行扫一遍 docid 空间生成位图（`MakePart` 并行化降低了这笔开销）。对高选择性的图搜索，这个 upfront 成本换来的是每个邻居的常数时间判定。

**并行生成 vs 查位找段。** `MultiBitVectorFilter` 支持多线程生成位图，代价是 `check` 要线性扫 `splits` 找段。段数等于线程数（通常个位数），查找成本远小于并行生成省下的时间——这是典型的"读多写多但每次读很便宜"的权衡。

**挡结果不挡导航 vs 挡导航省事。** 不可见节点仍进候选堆、仍被展开，保住了通往远处可见节点的路径（召回更稳），代价是继续为不可见节点付访问标记与距离计算。若在候选准入处就挡掉不可见节点，能省更多算力，但会切断所有经过不可见节点的路径——filter-first 正是这种策略的一种受控版本，用多跳探索补回一部分连通性。

**三态短路 vs 统一处理。** `create(Blueprint&)` 遇到全匹配直接返回 `Inactive`、全不匹配返回 `EmptyFilter`，而不是一律生成满位或空位图。代价是调用方必须正确处理 `is_active()`（`Inactive::check` 会 abort），好处是全匹配时零查位开销、全不匹配时零图搜索开销。

## 边界与常见误解

- **以为 `Inactive::check()` 会返回 false 表示"都不通过"，其实它直接 `abort()`。** 无过滤的正确表示是 `is_active() == false`，调用方必须用 `ptr_if_active()` 或先查 `is_active()` 再决定要不要 `check`。直接对 Inactive 调 check 是程序 bug，不是"过滤掉所有文档"。

- **以为不可见节点不进结果就不算距离、不占访问标记，其实两件事分开。** `visited.try_mark` 与 `count_visited_node` 在过滤检查之前，所有展开过的邻居都被记账；只有 `best_neighbors.emplace` 要求 `filter_wrapper.check(docid)` 为真。所以 `nodes_visited` 包含不可见节点，`distances_computed` 也包含对不可见节点算的距离（普通路径）——这正是 filter-first 要省的部分。

- **以为全局过滤器会重建成"可见子图"，其实图本身完全不变。** 位图只是查询期的可见性视图，边与节点照旧；不可见节点仍能被弹出、展开、通往可见区域。召回下降来自路径被切断的概率上升，不是图被改了。

- **以为 MULTI 型也会用 `filter->size()` 钳住 nodeid 上限，其实它的 `clamp_nodeid_limit` 是空操作。** 多向量属性里 nodeid 数远大于 docid，钳位会误伤；MULTI 的 `check` 额外判 `docid < _docid_limit`。SINGLE 才做钳位——这个差异容易被"两种索引共用一份算法"的印象掩盖。

- **以为 `count()` 是热路径上每次 check 都要算的，其实它只在蓝图期算一次。** `countTrueBits()` 在 `BitVectorFilter::count()` 里调用，但图搜索热路径只用 `check()`（testBit）。把贵的计数前置、便宜的判定留在热路径，是这套接口的性能前提。

- **以为过滤条件只影响"哪些文档返回"，其实它还决定走不走图。** `_global_filter_hit_ratio` 由 `count()` 算出，命中率太低触发 `EXACT_FALLBACK`（图搜索不执行），偏低触发 filter-first（多跳探索），高才走普通路径。同一个过滤器同时是数据源与策略开关。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `searchlib/.../queryeval/global_filter.h` | `GlobalFilter` / `ptr_if_active` | 四方法接口与安全入口 |
| `searchlib/.../queryeval/global_filter.cpp` | `Inactive` / `EmptyFilter` | 无过滤与全空两种极端实现 |
| `searchlib/.../queryeval/global_filter.cpp` | `BitVectorFilter` / `MultiBitVectorFilter` | 单位图与分段位图的 check/count |
| `searchlib/.../queryeval/global_filter.cpp` | `MakePart` | 并行生成位图与三态短路 |
| `searchlib/.../tensor/hnsw_index.h` | `GlobalFilterWrapper` | SINGLE/MULTI 的 check 与 clamp 差异 |
| `searchlib/.../tensor/hnsw_index.cpp` | `filter_wrapper` / `try_mark` | 邻居处理中过滤与访问标记的顺序 |
| `searchlib/.../queryeval/nearest_neighbor_blueprint.cpp` | `set_global_filter` / `FallbackFilter` | 命中率估算、精确回退、过滤器叠加 |

## 参考

- [Vespa 文档：全局过滤器与过滤查询](https://docs.vespa.ai/en/filtering.html)：过滤条件如何编译成位图并参与搜索。
- [Vespa 源码：global_filter.h](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/queryeval/global_filter.h)：`GlobalFilter` 接口与 `ptr_if_active` 的定义。
- [Vespa 源码：hnsw_index.cpp](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp)：图搜索中过滤检查与访问标记的实际顺序。

## 与主核 / AI 的关系

全局过滤器是 AI 检索里"硬约束"（权限、租户、时间范围）进入向量搜索的入口：它把约束预编译成位图，让图搜索在候选生成阶段就遵守可见性，而不是搜完再丢。三个要点决定线上行为：其一，`count()` 算出的命中率同时决定走精确回退、filter-first 还是普通图搜索——调 `approximateThreshold` 或 `filterFirstThreshold` 前先看命中率落在哪一段；其二，不可见节点仍参与导航，所以过滤越严召回下降越明显，这不是 bug 而是图拓扑的必然结果，要靠 filter-first 的多跳探索或放宽阈值补偿；其三，`nodes_visited` 统计包含不可见节点，`distances_computed` 在普通路径也包含它们——读这两个数能直接算出过滤前移省了多少算力。把它与 f33 的精确回退、f37 的先过滤探索连起来看，才能完整回答"带硬约束的向量查询为什么慢了、为什么结果少了"。
