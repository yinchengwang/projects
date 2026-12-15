---
project: weaviate
feature: limit-offset-candidate-pool
title: 搜索参数：limit、offset 与候选池
page_type: feature
schema_version: 2
refs:
  - path: entities/filters/pagination.go
    symbols: [Pagination, Offset, Limit, Autocut, LimitFlagNotSet, LimitFlagSearchByDist, ExtractPaginationFromArgs]
  - path: entities/filters/boost.go
    symbols: [Boost, OriginalOffset, OriginalLimit, Depth]
  - path: usecases/traverser/explorer.go
    symbols: [GetClass, paginateResults, CalculateTotalLimit, mmrFetchDepth, applyBoostIfNeeded]
  - path: usecases/traverser/boost_scorer.go
    symbols: [applyBoostScoring, boostScoreAndSort, distToScore]
  - path: usecases/traverser/explorer_hybrid.go
    symbols: [Hybrid, sparseSearch, denseSearch, enforcedMin, subSearchLimit]
  - path: adapters/repos/db/search.go
    symbols: [getTotalLimit, getOffsetLimit, getSearchResults, getStoreObjectsWithScores, getLimit]
---

# 搜索参数：limit、offset 与候选池

## 先讲个场景

你在做一个翻页列表：每页 10 条，用户点"下一页"时把 `offset` 加 10、`limit` 保持 10。看起来只要从排好序的结果里切 `[10:20]` 就完事了。但你在查询上挂了一个 boost 重排条件（按某种时间衰减把新文档提权），于是事情变了：如果底层只取回 10 条，重排在这 10 条里怎么搅，第 11 到 20 条永远出不来——第二页要么是空的，要么和第一页重叠。Weaviate 的处理方式是"先多取、再重排、最后切窗口"：`GetClass` 发现 boost 生效时，把 `offset` 和 `limit` 存进 `Boost.OriginalOffset` / `Boost.OriginalLimit`，把实际下发的 `Pagination.Limit` 改成一个更深的候选池（`Boost.Depth` 或默认值，至少是 `offset+limit`），并把 `Pagination.Offset` 归零，让重排器从第 0 条开始看到完整候选；等重排、模块扩展都做完，`applyBoostScoring` 才按原始的 offset/limit 切出用户真正要的那一页。

同一套"先取够、再切窗"的思路在混合检索里更明显：`Hybrid` 会算一个 `enforcedMin = max(offset + QueryHybridMaximumResults, totalLimit)`，让关键词腿和向量腿都从 0 开始深取，融合完了再用 `res[offset:offset+pageLimit]` 切出页面。所以这一页讲的不是一个叫"候选池"的单一结构，而是一组分散在 traverser 与存储层的"过量取数 + 末尾切窗"动作：`limit`/`offset` 决定用户可见的窗口，`Depth`/`enforcedMin`/`mmrFetchDepth` 决定内部要先攒多少候选。理解这两层分离，才明白为什么"我只要 1 条"的请求在底层并不便宜——候选池的维护成本是按取数深度付的，不是按返回条数付的。

## 一句话职责

`Pagination{Offset, Limit, Autocut}` 是用户声明的"要第几页、每页几条"；引擎把它解析成两件事——一个钳制在 `QueryMaximumResults` 内的总取数上限（`offset+limit` 或 `getLimit` 兜底），以及在 boost / hybrid / MMR 场景下为重排预留的更深候选池；所有重排与扩展做完后，由 `Explorer.paginateResults`、`DB.getOffsetLimit` 或 `applyBoostScoring` 统一切出 `[offset, offset+limit)` 这段窗口返回。

## 机制是什么

### 它解决什么

**第一，把"用户想要的窗口"和"引擎内部需要攒的候选"解耦。** 如果没有重排，窗口就是取数范围：`getOffsetLimit(arraySize, offset, limit)` 直接把数组切成 `[offset, offset+limit)`。但一旦中间有 boost 重排、模块扩展、MMR 多样性选择或混合融合，最终进入窗口的条目顺序会被改写，此时"取数范围"必须比"返回窗口"更深，否则重排是在一个被提前截断的短列表上做，会得到错误的一页。源码用两套数表达这件事：`Pagination.Offset/Limit` 是用户窗口，`Boost.Depth`/`QueryHybridMaximumResults`/`mmrFetchDepth` 的结果才是内部取数深度。

**第二，用 offset+limit 而不是单独 limit 计算取数上界。** `CalculateTotalLimit` 的核心一行是 `totalLimit := pagination.Offset + pagination.Limit`，然后 `MinInt(totalLimit, QueryMaximumResults)`；`getTotalLimit` 同样用 `offset + db.getLimit(limit)`。这是分页正确性的关键：要返回第 11 到 20 条，引擎至少得算出前 20 条，取 `limit=10` 条是拿不到第二页的。`limit == -1`（`LimitFlagSearchByDist` 的特殊语义）在 `CalculateTotalLimit` 里被单独处理成 `QueryDefaults.Limit + offset`，在 `getTotalLimit` 里则原样透传给按距离搜索的路径。

**第三，把窗口切分集中到少数几个函数。** `Explorer.paginateResults` 负责 traverser 层（MMR、nearVector 等），`DB.getOffsetLimit` 负责存储层（`getSearchResults`、`getStoreObjectsWithScores`、`getDists`），`applyBoostScoring` 负责 boost 重排后按 `OriginalOffset/OriginalLimit` 的二次切窗。它们的行为一致：`offset < 0` 归零、越界返回空、`limit <= 0` 表示无上界、右端 `offset+limit` 超过长度就钳到长度。这种一致性让"分页切窗"成为可复用的纯函数，而不是散落在每条查询路径里的手写切片。

### 它不解决什么

**不提供稳定的跨请求游标。** `offset` 是基于当前排序数组的切片位置，两次请求之间如果有写入，同一 offset 可能指向不同对象。源码里的 `ValidateCursor` 明确规定 `offset > 0`、过滤器或排序任一出现时都不能用游标 API——它把 cursor 和 offset 分页视为互斥的两种机制，不为 offset 分页提供快照隔离。想要稳定的深翻页，得靠游标或排序键，而不是把 offset 越调越大。

**不把候选池无限放大。** 所有深取都会被 `QueryMaximumResults` 钳住：boost 的 `overfetch`、MMR 的 `mmrFetchDepth`、hybrid 的 `enforcedMin` 与 `totalLimit` 最终都受这个配置约束。超过时 hybrid 直接报错（`query maximum results exceeded ... offset ... limit ...`），而不是默默截断——这既防住深翻页的探测攻击，也避免用户以为拿到了完整结果。

**不保证候选池里的条目最终都被返回。** 深取的候选在 boost 重排、MMR 多样性选择、模块重排后会被丢弃大部分，只有窗口内的那段返回。所以候选池是"工作集"，不是"结果集"；把 `Depth` 调大不会直接多返回数据，只会让重排看到更多候选、让第二页更可能正确。

### 上下游是谁

- **入口**：GraphQL 的 `common_filters`/`limit`/`offset` 参数经 `ExtractPaginationFromArgs` 汇成 `filters.Pagination`；REST/gRPC 的 `SearchRequest` 带 `Offset` 字段；`GetClass` 在 `Pagination == nil` 时填 `QueryDefaults.LimitGraphQL` 默认值。
- **取数侧**：`DB.Search` → `SparseObjectSearch` → 分片 `ObjectSearch(limit, ...)`；`DB.VectorSearch` → `getTotalLimit` → 分片 `ObjectVectorSearch(..., limit, ...)`；limit 在这里已经是"含 offset 的总深度"。
- **重排侧**：`Explorer.GetClass` 的 boost overfetch 分支、MMR 分支，`Explorer.Hybrid` 的双腿深取分支。
- **出口侧**：`paginateResults`（traverser）、`getOffsetLimit`/`getSearchResults`（存储层）、`applyBoostScoring`（boost 后）三处切窗，最后 `searchResultsToGetResponseWithType` 做 TTL、certainty、distance 等逐条过滤。

<figure class="wiki-viz" data-viz="weaviate-pagination-window-array" data-kind="array-segments" data-title="结果数组在 offset 与 limit 下切出的分页窗口布局"></figure>

## 数据结构长什么样

### `filters.Pagination`：三个字段的坐标

`entities/filters/pagination.go` 把分页表达成三个 `int`：`Offset`、`Limit`、`Autocut`。它还有两个哨兵常量：`LimitFlagSearchByDist = iota - 2`（即 -2）表示按距离搜索、不限条数，`LimitFlagNotSet = -1` 表示客户端没有给 limit。`ExtractPaginationFromArgs` 从参数 map 里读三个键：没给 offset 就当 0，没给 limit 或 limit 为负就置成 `LimitFlagNotSet`，没给 autocut 就置 0（关闭）；三者全没给时返回 `nil`，让上层用默认分页。注意它对 offset 的处理很"信任"：只要给了就直接 `offset.(int)`，负数不在这一层拦，而是在后续切窗函数里由 `offset < 0 → 0` 兜住。

### `Boost.OriginalOffset` / `OriginalLimit`：重排前的窗口快照

`entities/filters/boost.go` 的 `Boost` 除了条件与权重，还有 `Depth`（候选池大小，0 表示用默认 100）和两个内部字段 `OriginalOffset`、`OriginalLimit`。源码注释写明这两个字段"由 explorer 内部设置"：它们是重排前用户窗口的快照。这是整个机制的关键——一旦 `GetClass` 决定 overfetch，真正的 `Pagination` 就被改写成"深取、offset 归零"的形态，用户的原始窗口只活在这两个字段里，等 `applyBoostScoring` 重排完再恢复。`Depth` 与 `Original*` 三者的组合，就是 boost 场景下"候选池 vs 返回窗口"的完整状态。

### 取数深度的四处计算

| 位置 | 表达式 | 用途 |
|---|---|---|
| `Explorer.CalculateTotalLimit` | `MinInt(offset+limit, QueryMaximumResults)`；`limit==-1` 时 `QueryDefaults.Limit+offset` | traverser 层总量上限 |
| `DB.getTotalLimit` | `offset + getLimit(limit)`，超 `QueryMaximumResults` 报错 | 存储层总量上限，`LimitFlagNotSet` 用 `config.QueryLimit` 兜底 |
| boost overfetch | `max(Boost.Depth 或 QueryBoostDefaultDepth, offset+limit)`，再钳 `QueryMaximumResults` | 给重排留深度，同时保证目标页可达 |
| hybrid `enforcedMin` | `max(offset+QueryHybridMaximumResults, totalLimit)` | 两条腿的最小取数深度 |

这四处的共同点是都把 offset 计入取数深度，差别只在下限与钳制策略：存储层超限报错，traverser 层超限截断，boost/hybrid 则取"深度与窗口的较大者"。

### 切窗函数的统一约定

`paginateResults` 与 `getOffsetLimit` 是两层同构的纯函数。`paginateResults(res, offset, limit)`：offset 负数归零、offset 越界返回空切片、`limit <= 0` 返回 `res[offset:]`、否则 `end = min(offset+limit, len(res))` 返回 `res[offset:end]`。`getOffsetLimit(arraySize, offset, limit)` 返回的是一对 `(offset, end)` 而不是切片：`totalLimit = offset + getLimit(limit)`，若 `arraySize > totalLimit` 返回 `(offset, totalLimit)`，若 `arraySize > offset` 返回 `(offset, arraySize)`，否则 `(0, 0)` 表示空。调用方拿这对下标去做 `found[offset:limit]`——注意存储层函数里第二个返回值名叫 `limit`，实际是右端下标，别和 `Pagination.Limit` 混淆。

### 三处切窗函数的分工

同一个请求里，窗口可能被切不止一次，但每次切的对象不同。`DB.Search` 在 `SparseObjectSearch` 拿到对象与分数后调 `getStoreObjectsWithScores`，它同时切 `res` 与 `scores` 两个切片——源码专门写了这个变体，因为"不是所有搜索都有分数"（注释原文），分数为空时只切对象、不碰分数，避免把长度不一致的两个数组交给下游。`DB.Query` 走的是 `getSearchResults`，输入是已经组装好的 `search.Results`。traverser 层的 `paginateResults` 则在 boost、MMR 与 nearVector 的结果上切，切完再进 `searchResultsToGetResponseWithType` 做逐条过滤。理解"哪一层切哪份数据"，才能解释为什么同一条查询里 `Pagination` 有时深取、有时原样下发。

### `Autocut` 与窗口字段的并存

`Pagination` 的第三个字段 `Autocut` 不是窗口坐标，而是"按分数断层自动决定返回多少条"的开关。它与 `Offset`/`Limit` 放在同一个结构里，是因为三者都来自同一份 GraphQL 参数 map（`ExtractPaginationFromArgs` 一次性读出三个键）。但语义上要分清：`offset/limit` 给出确定的窗口边界，`autocut` 把边界交给分数分布决定。这一页只讨论窗口切分，不展开自动截断；记住"同一个结构装着两套决定返回条数的机制"，就不会把 `Autocut != 0` 误当成"limit 被改大"的另一种写法。

## 怎么实现的

### 第 1 步：解析与补默认

`ExtractPaginationFromArgs` 把 wire 参数变成 `Pagination`；`GetClass` 若发现 `params.Pagination == nil`，就填 `Offset: 0, Limit: QueryDefaults.LimitGraphQL`。这一步之前，分页参数的缺失语义（"没给 limit"和"给了 limit=-1"）已经通过 `LimitFlagNotSet`/`LimitFlagSearchByDist` 区分开。`validateCursor` 紧随其后：offset 大于零或带过滤/排序时拒绝游标，把两种分页范式隔开。

### 第 2 步：boost 生效时把窗口挪进 Boost，再深取

`GetClass` 里最关键的一段：当 `params.Boost != nil && params.Boost.Weight > 0 && !mmrActive` 时，先把 `Pagination.Offset/Limit` 存进 `Boost.OriginalOffset/OriginalLimit`；再算 `overfetch = Boost.Depth`，为 0 则用 `QueryBoostDefaultDepth`，超过 `QueryMaximumResults` 就钳住；再取 `minCandidates = OriginalOffset + OriginalLimit`，若 overfetch 不够就抬到 minCandidates。然后复制一份 `Pagination`，把 `Limit` 设成 overfetch、`Offset` 设成 0，替换掉原参数。源码注释直接点明原因："Need at least offset+limit candidates so the original page is reachable"——深取的下界不是拍脑袋定的，而是由目标页的位置推出来的。

### 第 3 步：重排器在深候选上工作

`applyBoostIfNeeded` 先看 boost 是否有效（有结果、权重大于零）；向量搜索先把 `Dist` 转成 score（`distToScore`，源码注明距离在 0..2、要除 2 映射回 0..1），然后调 `applyBoostScoring`。后者做三件事：`boostScoreAndSort` 重算分并排序、按 `OriginalOffset` 跳过前若干条、按 `OriginalLimit` 截断。也就是说，boost 自己承担了"恢复用户窗口"的责任——因为上游已经把 `Pagination` 改写过了，如果这里不按 `Original*` 切，返回的就会是重排后的前 N 条而不是用户要的那一页。`boostScoreAndSort` 与 `applyBoostScoring` 被拆成两个函数，正是为了让 MMR 这条路径能只重排不切窗（注释写明 "the caller, e.g. MMR, paginates"）。

### 第 4 步：MMR 与 hybrid 各自维护自己的深度

MMR 路径里，`mmrFetchDepth(boost, windowEnd)` 在 boost 生效时取 `Boost.Depth`（钳到 `QueryMaximumResults`、下限抬到 `windowEnd`），否则直接返回 `windowEnd = offset+limit`。`getClassVectorSearch` 把取数池的 `Offset` 归零、`Limit` 设成这个深度，搜完后先 `paginateResults(res, mmrOffset, mmrPool)` 切出相关窗口，再 `DiversifyResults` 做多样性，最后 `paginateResults(res, 0, mmrLimit)` 取页面大小。Hybrid 路径里，`sparseSearch` 把 `Pagination.Limit` 临时改成 `enforcedMin - offset` 去取 BM25 候选、`denseSearch` 把 `Offset` 归零并把 `Limit` 至少抬到 `QueryHybridMaximumResults`；融合完成后按 `offset:offset+pageLimit` 切窗。两条路径都遵循同一原则：内部深取、末尾切窗。

### 第 5 步：存储层按总深度取数、按下标切窗

`DB.VectorSearch` 先 `getTotalLimit`，把 `offset+getLimit(limit)` 作为总深度下发给各分片；`DB.Search` 则在拿到 `SparseObjectSearch` 的结果后，用 `getStoreObjectsWithScores(res, scores, Pagination)` 按下标切窗。`getOffsetLimit` 的越界保护很实用：当结果总数还不到 offset（深翻页翻过了尾）时返回 `(0,0)`，调用方据此返回空结果，而不是用负下标去切片。search by distance 路径里 `getDists` 用同样的 `(offset, end)` 对距离数组切片，保证分数与对象一一对应。

### 第 6 步：出口处的逐条过滤发生在切窗之后

`searchResultsToGetResponseWithType` 在结果切窗之后才做 TTL 保留判断、certainty/distance 阈值过滤与 `_additional` 组装。这意味着阈值过滤会让最终返回条数少于 `limit`——`limit` 是"最多返回几条"的上界，不是"必须返回几条"的保证。理解这一点，才能解释"我设了 limit=10 却只回来 6 条"的现象：要么是结果本身不够，要么是出口阈值挡掉了几条。

<figure class="wiki-viz" data-viz="weaviate-pagination-pool-curve" data-kind="curve-plot" data-title="候选池取数深度增大时窗口可达性与打分开销的曲线"></figure>

## 一次操作里数据怎么变

一次带 boost 的分页查询 `limit=10, offset=10, Boost.Depth=100`：

| 阶段 | 数据结构 | 关键点 |
|---|---|---|
| 解析 | `Pagination{Offset:10, Limit:10}` | 用户窗口是第 11–20 条 |
| 改写 | `Boost.OriginalOffset=10, OriginalLimit=10`；`Pagination{Limit:100, Offset:0}` | overfetch=max(100, 20)=100，offset 归零 |
| 取数 | 分片返回按原始分排序的 100 条候选 | 总深度 100，不是 10 |
| 重排 | `boostScoreAndSort` 重算分并排序 | 顺序被改变，第 11–20 条可能来自原候选任意位置 |
| 切窗 | `results[10:20]` | 按快照窗口取回真正的一页 |
| 出口 | TTL / certainty 过滤后组装响应 | 最终条数 ≤ 10 |

### 为什么 offset 归零是必要的

如果深取时保留 `Offset=10`，底层就会从第 11 条开始取 100 条，丢掉前 10 条；可 boost 重排需要看到所有高分候选才能正确排序——某个原本排在第 5 条的新文档可能重排后跳到第 15 条，若它压根没被取回，第二页就缺了一条。源码把 offset 归零、把窗口挪到 `OriginalOffset`，就是为了让重排器看到从第 0 条起的完整候选池。这不是实现细节，而是分页正确的前提。

### 候选池越大越稳，但越慢

候选池深度由 `Boost.Depth`、`QueryHybridMaximumResults`、`mmrFetchDepth` 决定。深度越大，重排能看到的候选越全，目标页越不容易因为"该进来的没取到"而失真；代价是分片要算更多候选、boost 要对更多条做归一化与打分、MMR 要在更大窗口上做多样性选择。这条权衡是定性的：源码没有为"深度→召回"给出固定曲线，但 `QueryMaximumResults` 这个硬钳制说明设计者清楚深度不能无限涨。曲线图展示的是机制推导的趋势，不是实测基准。

### 小 limit 为什么不便宜

`limit=1, offset=0` 在没有重排时确实只取 1 条；但只要挂上 boost，overfetch 至少是 `QueryBoostDefaultDepth`（Boost.Depth 为 0 时），并钳到 `QueryMaximumResults`；hybrid 则至少取 `QueryHybridMaximumResults` 条，MMR 至少取 `offset+limit`。所以"我只要 1 条"的请求在底层仍要维护一个不小的候选堆——返回条数与取数深度是两回事。state-diff 图对比了 `limit=1` 与"取全部"两种请求下候选池的占用差异：返回窗口可以差两个数量级，候选池深度却可能只是同一个默认值的两种情况。

<figure class="wiki-viz" data-viz="weaviate-pagination-pool-diff" data-kind="state-diff" data-title="limit 取一条与取全部时候选池深度与返回窗口的差异"></figure>

## 关键取舍

**窗口与深度分离。** `limit/offset` 表达用户意图，候选池深度表达重排需要；代价是同一个查询里存在两套"limit"语义（用户 limit 与内部取数 limit），读 `Pagination` 时必须先看它有没有被 overfetch 分支改写过。

**offset 计入上界。** 所有取数上限都用 `offset+limit`，保证目标页可达；代价是深翻页的 offset 越大，取数越深，直到撞上 `QueryMaximumResults` 报错或截断。

**超限策略分层。** 存储层 `getTotalLimit` 超限直接报错（提示可能是负数下溢），traverser 层 `CalculateTotalLimit` 超限截断到 `QueryMaximumResults`，hybrid 融合前又单独校验 `offset+limit` 报错——三种策略并存，换来了不同路径各自的保护，但也意味着错误信息来源不唯一。

**切窗集中在纯函数。** `paginateResults` / `getOffsetLimit` 让越界与负 offset 有统一兜底；代价是 boost 路径必须额外保存 `OriginalOffset/OriginalLimit` 并在重排后自己切一次窗，状态比无重排路径多一层。

## 边界与常见误解

**误解一：以为 `limit` 就是底层取数条数。** 有 boost/hybrid/MMR 时底层会深取，`limit` 只是返回窗口的上界。

**误解二：以为 offset 分页能跨请求稳定。** offset 是相对当前排序数组的切片位置，两次请求之间有写入就可能重复或漏项；源码用 `ValidateCursor` 把 offset 与 cursor 分页隔开，不提供快照。

**误解三：以为 `limit=0` 表示返回 0 条。** `LimitFlagNotSet=-1` 才表示没设置，`limit=0` 在 `paginateResults` 里走 `limit<=0` 分支返回 `res[offset:]`（无上界）；`getLimit` 只对 `LimitFlagNotSet` 用 `config.QueryLimit` 兜底。具体语义取决于走的是哪条路径，别当成通用规则。

**误解四：以为 `offset+limit` 超限会被静默截断。** 存储层 `getTotalLimit` 与 hybrid 会报错并提示 offset/limit 可能下溢；只有 traverser 的 `CalculateTotalLimit` 用 `MinInt` 截断。

**误解五：以为 boost 重排后窗口还在 `Pagination` 里。** overfetch 分支已把窗口挪到 `Boost.OriginalOffset/OriginalLimit`，并把 `Pagination.Offset` 归零；恢复窗口靠 `applyBoostScoring` 读这两个字段。

**误解六：以为 MMR 的 `Selection.MMR.Limit` 和查询 `Pagination.Limit` 是一回事。** 前者是最终页面大小，后者在 MMR 路径里被当作多样性候选池大小；`mmrFetchDepth` 按 `windowEnd = offset+mmrPool` 决定取数深度。

**误解七：以为出口的阈值过滤不会改变条数。** `searchResultsToGetResponseWithType` 在切窗之后按 certainty/distance 与 TTL 逐条过滤，最终返回可能少于 `limit`。

**误解八：以为 `Autocut` 和 offset 可以叠加使用。** `Pagination` 三个字段并存，但自动截断按分数断层决定条数，与固定 offset 窗口的语义不同；两者同时给定时以哪条路径为准取决于具体 searcher，不能想当然。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `entities/filters/pagination.go` | `Pagination` / `ExtractPaginationFromArgs` | 分页参数解析与哨兵常量 |
| `entities/filters/boost.go` | `Boost` / `Depth` / `OriginalOffset` | 重排候选池与窗口快照 |
| `usecases/traverser/explorer.go` | `GetClass` / `paginateResults` / `CalculateTotalLimit` | overfetch 改写、切窗、总量上限 |
| `usecases/traverser/boost_scorer.go` | `applyBoostScoring` / `boostScoreAndSort` | 重排后按快照窗口切页 |
| `usecases/traverser/explorer_hybrid.go` | `Hybrid` / `enforcedMin` / `subSearchLimit` | 混合检索双腿深取与末尾切窗 |
| `adapters/repos/db/search.go` | `getTotalLimit` / `getOffsetLimit` / `getSearchResults` | 存储层取数上限与下标切窗 |

## 参考

- [Weaviate 文档：分页与 limit/offset](https://docs.weaviate.io/weaviate/search/pagination)：从用户视角看 offset/limit 与 autocut 的写法。
- [Weaviate 源码：traverser explorer](https://github.com/weaviate/weaviate/tree/main/usecases/traverser)：overfetch 与 `paginateResults` 的权威实现。
- [Weaviate 文档：混合检索](https://docs.weaviate.io/weaviate/search/hybrid)：`alpha` 与融合结果如何分页。

## 与主核 / AI 的关系

分页在 agent 检索里是"上下文预算"的直接体现：召回几百条候选、只把一页塞进提示词，候选池深度就决定了这一页的质量。这一页给 AI 工程三条可迁移经验。其一，**窗口与工作集分离**——把"给用户看几条"和"内部算多少条"建成两个参数，重排/多样性才有发挥空间，主核的多模态检索也采用这种"深取、后切"的骨架。其二，**取数深度要把 offset 计入**——`offset+limit` 是分页正确性的最小上界，只按 limit 取会让第二页失真；agent 做长上下文翻页时同样得把已跳过的位置计入预算。其三，**深翻页要设定硬上限**——`QueryMaximumResults` 表明无限 offset 既不经济也不安全，生产系统应提供游标或排序键作为稳定翻页方案，而不是让用户把 offset 越调越大。
