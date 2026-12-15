---
project: weaviate
feature: near-vector-query
title: 近向量查询nearVector：目标向量与过滤组合
page_type: feature
schema_version: 2
refs:
  - path: entities/searchparams/retrieval.go
    symbols: [NearVector, Vectors, TargetVectors, Certainty, Distance, WithDistance]
  - path: usecases/traverser/explorer.go
    symbols: [GetClass, getClassVectorSearch, searchForTargets, vectorFromParamsForTarget, CalculateTotalLimit]
  - path: usecases/traverser/near_params_vector.go
    symbols: [nearParamsVector, validateNearParams, vectorFromParams, targetFromParams]
  - path: adapters/repos/db/search.go
    symbols: [VectorSearch, extractDistanceFromParams, isEmptyVector, SearchResultsWithDists]
  - path: adapters/repos/db/index.go
    symbols: [objectVectorSearch, buildReadRoutingPlan, singleLocalShardObjectVectorSearch, remoteShardSearch, searchResultDedup, ForceFullReplicasSearch]
  - path: adapters/repos/db/shard_read.go
    symbols: [ObjectVectorSearch, buildAllowList, annotateVectorIndexParams]
  - path: adapters/repos/db/vector/hnsw/search.go
    symbols: [SearchByVector, SearchByVectorDistance, flatSearch, knnSearchByVector, effectiveFilterStrategy, flatSearchCutoff]
  - path: adapters/repos/db/sortby_distances.go
    symbols: [newDistancesSorter, sortObjectsByDistance, sortByDistances]
---

# 近向量查询nearVector：目标向量与过滤组合

## 先讲个场景

你已经把一批文章灌进 Weaviate，每篇都带一个 768 维向量。现在你想做一件看起来简单的事：拿一个现成的向量，找出和它最接近的 10 篇文章，但只在你自己写的那个作者名下找。于是你构造了一个 `nearVector` 查询，把目标向量、一个 `where` 过滤条件和 `limit: 10` 一起发出去。

结果里有三件事会让你意外。第一，返回的每条记录都带一个 `distance` 或 `certainty`，而这两个字段你只能二选一——同时给会被一句 `found 'certainty' and 'distance' set in nearVector which are conflicting` 打回。第二，你同样的向量在数据量小的时候查得飞快，等数据长到几十万条之后突然变慢，日志里多出一条 `hnsw_flat_search: false`——引擎从"把所有候选逐一算距离"切到了"在图里游走"，这是两条完全不同的执行路径。第三，如果你的集合分了多个片，你以为引擎会把所有向量的距离算出来全局排序，实际上每个分片只交出自己的局部 Top-10，然后在协调节点做一次归并再截断——全局 Top-10 和"把所有距离摊平排序取前 10"在带过滤时结果一致，但代价完全不同。

这三件事都不是 API 层的花招，而是同一条链路上的必经节点。`nearVector` 是 Weaviate 里最"裸"的近邻入口：它不做文本向量化，调用方直接把目标向量交上来，引擎要做的就是把这个向量连同过滤条件一起，从 traverser 层一路送到每个分片的向量索引，再把局部结果汇成一个全局有序列表。这一页沿这条链路逐段拆开：参数怎么解析与互斥校验、过滤为什么必须先于搜索变成候选位图、分片怎么并发搜再归并、以及距离阈值查询为什么会递归放大取数深度。

<figure class="wiki-viz" data-viz="weaviate-nearvector-shard-sequence" data-kind="sequence-diagram" data-title="nearVector 查询从 traverser 到各分片再归并的往返时序"></figure>

## 一句话职责

`nearVector` 查询把调用方给的目标向量与过滤条件打包成 `searchparams.NearVector`，由 `Explorer.GetClass` 路由到 `getClassVectorSearch`，经 `searchForTargets` 按目标向量解析出查询向量，再交给 `DB.VectorSearch` → `Index.objectVectorSearch`：先为每个分片用 `buildAllowList` 把过滤求成候选位图，再让向量索引在这个位图内做近邻搜索（候选少时走 `flatSearch` 暴力扫，多时走 `knnSearchByVector` 图搜索），最后各分片的局部结果在协调侧用 `newDistancesSorter` 全局排序并截断到 `limit`。

## 机制是什么

### 它解决什么

**第一，把"我要一个向量"翻译成"我要一批对象"。** `nearVector` 的输入只有向量与阈值，没有任何文档 ID。引擎必须回答三个问题：这个向量往哪几个命名向量字段上搜（`TargetVectors`）、搜到多近才算命中（`Distance`/`Certainty`）、最终要多少个（`limit`）。`Explorer.GetClass` 先做分页与排序校验，`getClassVectorSearch` 再用 `GetTargetVectorOrDefault` 把没指定的目标向量补成集合默认向量，然后 `searchForTargets` 为每个目标向量并发解析出一个具体的查询向量——对 `nearVector` 来说这一步几乎是直通的：`vectorFromParams` 直接返回 `Vectors[i]`，不做任何模块调用。

**第二，让过滤与向量搜索在同一个候选集合上相遇。** 带过滤的近邻搜索有个绕不开的问题：向量索引（尤其是 HNSW 图）是按向量排布的，过滤条件是按属性排布的，两者不在同一个数据结构里。Weaviate 的做法不是"搜完再过滤"，而是"先过滤出候选位图，再让图搜索只在这个位图里游走"。`Shard.ObjectVectorSearch` 在有过滤时先调 `buildAllowList`，它把 `LocalFilter` 交给倒排搜索器的 `DocIDs` 求成一个 `helpers.AllowList`（底层是一枚 roaring 位图 `BitmapAllowList`），然后把这个位图作为参数传给 `SearchByVector`。这样图搜索在扩展邻居时就能跳过不在位图里的节点，暴力路径更是直接遍历位图里的候选 ID。

**第三，把分布式近邻压成两阶段。** Weaviate 的一个集合可以被切成多个分片，每个分片有独立的向量索引。`Index.objectVectorSearch` 用 `buildReadRoutingPlan` 拿到本次查询要读哪些分片，对每个分片本地或远程地发一个带 `limit` 的近邻请求——注意每个分片只返回自己的 Top-`limit`，不是全量。协调侧把所有局部结果拼起来，用 `newDistancesSorter` 按距离升序排序（同距离时按 docID 定序），再截断到 `limit`。这就是"全局近邻不用全量排序"的由来：本地索引已经各自筛过一轮，跨片只需归并少量候选。

### 它不解决什么

**不做查询向量化。** `nearVector` 假定调用方已经算好了向量；把文本变成向量是 `nearText` 与向量化模块的事。这一层只做互斥校验，确保不会同时塞进 `nearText`/`nearObject` 参数导致歧义。

**不保证跨查询的分数可比。** `distance` 的含义取决于集合配的距离度量（cosine/dot/l2），`certainty` 只是距离的单调变换（`CertaintyToDist`）。不同集合、不同度量下的数值不能横向比较。

**不做"搜完再过滤"的兜底。** 过滤是先行的硬约束：候选位图里没有的文档，无论向量多近都不会进结果。这也意味着过滤条件越窄，`AllowList` 越小，越可能触发暴力路径——过滤与性能直接耦合。

**不替调用方决定分片策略。** 分片路由由 `buildReadRoutingPlan` 与副本一致性级别决定；`ForceFullReplicasSearch` 打开时会查所有副本并做 `searchResultDedup`，默认只读必要副本。

### 上下游是谁

- **上游**：GraphQL 的 `nearVector` 参数与 gRPC 的 `NearVector` 消息被解析成 `dto.GetParams`（其中的 `NearVector` 字段是 `*searchparams.NearVector`）。gRPC 侧 `parseNearVec` 负责把 `Vector`/`VectorBytes` 转成 `Vectors` 并绑定 `TargetVectors`。
- **编排层**：`Explorer.GetClass` → `getClassVectorSearch` → `searchForTargets`，`nearParamsVector` 做参数校验与向量解析。
- **存储层**：`DB.VectorSearch` → `Index.objectVectorSearch` → 各分片 `Shard.ObjectVectorSearch` → 向量索引 `SearchByVector` / `SearchByVectorDistance`。
- **下游**：`storobj.SearchResultsWithDists` 把 docID 与距离装配成 `search.Result`，`ResolveReferences` 解析引用，再经过 autocut、boost、group、MMR 等可选后处理返回。

<figure class="wiki-viz" data-viz="weaviate-nearvector-filter-flow" data-kind="flow-chart" data-title="过滤先行建候选位图，再分流入图搜索或暴力扫描"></figure>

## 数据结构长什么样

### `searchparams.NearVector`：查询参数的载体

`entities/searchparams/retrieval.go` 里的 `NearVector` 只有五个字段：`Certainty`（`float64`）、`Distance`（`float64`）、`WithDistance`（`bool`，JSON 里不序列化）、`Vectors`（`[]models.Vector`）、`TargetVectors`（`[]string`）。`Vectors` 是切片而不是单个向量，因为 Weaviate 支持多命名向量：每个目标向量字段对应一个查询向量，按 `TargetVectors` 的顺序一一对齐。`WithDistance` 是个内部开关——调用方给的是 `certainty` 还是 `distance`，会被解析层翻成 `WithDistance` 加 `Distance`，让下游统一用 `distance` 比较。

`Certainty` 与 `Distance` 的互斥是硬校验：`validateNearParams` 一旦发现两者都非零，立刻返回冲突错误。这个校验在 `targetFromParams`、`vectorFromParams` 以及 `vectorFromExploreParams` 里被反复调用，保证任何入口都不会带着矛盾阈值往下走。

### `helpers.AllowList`：过滤的候选位图

`adapters/repos/db/helpers/allow_list.go` 定义的 `AllowList` 是一个接口，核心方法包括 `Insert`、`Contains`、`Iterator`、`Len`、`Min`、`Max`、`Truncate` 与 `Close`。默认实现 `BitmapAllowList` 内部持有一枚 `*sroar.Bitmap`——压缩位图。位图的好处是双重的：集合运算（与/或/非）可以直接在位图上做，判断某个 docID 是否在候选里是 O(1)，遍历候选则靠 `Iterator`。源码注释还特意说明 `Bm` 字段被做成公开的，就是为了让关键词检索能直接拿这枚位图和其它位图求交，哪怕这会让接口显得臃肿。

在 `nearVector` 的语境里，`AllowList` 是"过滤条件的物理形态"：过滤先被求成位图，向量索引拿它当白名单。当位图很小时（`allowList.Len() < flatSearchCutoff`），HNSW 甚至会放弃图搜索，直接在位图里的候选上暴力算距离。

### `dto.GetParams`：贯穿全链路的参数包

`GetParams` 把 `NearVector`、`Filters`（`*filters.LocalFilter`）、`Pagination`、`Sort`、`GroupBy`、`AdditionalProperties`、`TargetVectorCombination`、`VectorIndexParams` 等字段装在一起，从 traverser 一路传到 shard。一个值得注意的细节：`VectorIndexParams` 是 per-query 的索引旋钮（ef、searchProbe、filterStrategy 等），`Shard.ObjectVectorSearch` 开头会调 `annotateVectorIndexParams` 把它们写进慢查询日志，即便最终用的是配置值而不是请求值，也留下痕迹。

### 局部结果与全局排序器

每个分片的 `ObjectVectorSearch` 返回两条平行切片：`ids []uint64`（内部 docID）与 `dists []float32`（距离）。`Index.objectVectorSearch` 用 `out` 与 `dists` 两个切片累加所有分片的结果，容量预估是 `len(readPlan.Shards()) * limit`——每个分片最多交 `limit` 条。归并时用 `sortObjectsByDistance`（由 `newDistancesSorter` 构造），它内部包一个 `sortByDistances`，`Less` 先比距离升序、距离相同再按对象 ID 定序，保证结果稳定。这是一个很小的结构，但它承担了"把 N 份局部 Top-k 变成一份全局 Top-k"的关键一步。两条切片始终一一对应：距离数组第 i 项描述的就是 ID 数组第 i 项的那个文档，`ObjectsByDocIDWithDists` 装配对象时也是按下标配对，一旦某处丢失对象，源码会连它对应的距离一起丢掉，绝不让距离错位到下一个对象上。

### 查询向量与距离度量的绑定

目标向量的维度并不写在集合模式里，而是第一次写入时由向量索引从数据里学出来；查询时 `checkVectorKind` 会拿查询向量的类型与索引期望的类型比对，不匹配就在 `ObjectVectorSearch` 里报错。距离的含义则由集合配置的度量决定：余弦距离、点积距离、欧氏距离各有各的数值范围，`Distance` 阈值的语义随之改变，而 `Certainty` 只是把距离经 `CertaintyToDist` 单调变换成"越大越相似"的分数。理解这一点才不会把两个不同集合的 certainty 数值放在一起比较。

<figure class="wiki-viz" data-viz="weaviate-nearvector-topk-state" data-kind="collection-state" data-title="各分片局部 TopK 汇成全局 TopK 的状态变化"></figure>

## 怎么实现的

### 第 1 步：入口分页与排序校验

`Explorer.GetClass` 是统一入口。它先给空的 `Pagination` 补默认值（`QueryDefaults.LimitGraphQL`），再做两道校验：`validateSort` 检查排序字段合法性，`validateCursor` 检查游标 `after` 参数。随后如果 `boost` 生效且没有 MMR，会把原始 offset/limit 存进 `Boost` 并把分页 offset 归零、limit 撑到候选深度——让 boost 有机会在更大的池子里重排。这些前置动作对所有搜索方式一视同仁，`nearVector` 只是在后面分流到向量路径。

### 第 2 步：路由到向量搜索路径

`GetClass` 判断参数里有没有混合搜索、有没有向量输入，最终调 `getClassVectorSearch`。它先调 `targetFromParams` 解析目标向量列表，再用 `GetTargetVectorOrDefault` 把空列表补成集合的默认向量。这里 `targetFromParams` 内部先跑 `validateNearParams`：如果 `moduleParams`、`NearVector`、`NearObject` 三者出现互相冲突的组合（比如同时有 nearText 和 nearVector），直接报错。对纯 `nearVector` 来说，目标向量就是 `NearVector.TargetVectors`。

### 第 3 步：为每个目标向量解析查询向量

`searchForTargets` 为 `targetVectors` 里的每个向量开一个 goroutine（并发上限 `2 * _NUMCPU`），调 `vectorFromParamsForTarget`，它转手给 `nearParamsVector.vectorFromParams`。对 `nearVector`，这一步是纯取值：`if index >= len(nearVector.Vectors)` 越界则报错，否则返回 `nearVector.Vectors[index]`。特别注意这里没有任何向量化——这正是 `nearVector` 与 `nearText` 的分水岭。任何向量化失败（在其它路径上）都会被包成 `Enterrors.NewErrQueryVectorization`，让 REST 层能分类返回 422 而不是 500。

### 第 4 步：计算总取数上限

`CalculateTotalLimit` 把 `offset + limit` 作为总取数上限，并用 `QueryMaximumResults` 封顶；`limit == -1`（按距离搜的信号）时返回 `QueryDefaults.Limit + offset`。这个 `totalLimit` 决定了每个分片最多交多少候选：带 offset 的分页必须取到页尾，否则第二页拿不到数据。

### 第 5 步：DB 层分流与阈值提取

`DB.VectorSearch` 先做一件事：如果查询向量为空（`isEmptyVector`），退化成普通对象搜索 `db.Search`。否则 `extractDistanceFromParams` 把 `certainty` 或 `distance` 统一翻成一个 `targetDist`，调 `indexForRead` 拿到集合索引，再调 `objectVectorSearch`，把 `params.Filters`、`params.Sort`、`params.GroupBy`、`params.VectorIndexParams` 一并传下去。

### 第 6 步：分片路由与并发扇出

`Index.objectVectorSearch` 先用 `buildReadRoutingPlan` 拿读计划。如果只有一个分片且没强制全副本，走 `singleLocalShardObjectVectorSearch` 的快路径，直接在本片搜索并原路返回。多分片时，它按 `ExecuteForEachShard` 给每个分片安排本地或远程搜索：本地分片走 `localShardSearch`（内含 `GetShard` 与本地 `ObjectVectorSearch`），本地没有或正在恢复的分片走 `remoteShardSearch`（可能查一个或全部副本）。所有请求并发塞进一个 `ErrorGroupWrapper`，并发上限 `_NUMCPU*2 + 1`——源码注释解释了这个"多 1"：HA 集群常见 rf=3，单租户三副本不能被串行化。

### 第 7 步：分片内先建过滤位图

`Shard.ObjectVectorSearch` 的第一步（在申请查询准入许可之后）就是建 `AllowList`：只有 `filters != nil` 时才调 `buildAllowList`，它构造一个 `inverted.Searcher`，调 `DocIDs(ctx, filters, ...)` 把过滤求成位图，并记下耗时与命中数（`FilteredVectorFilter`、`filters_ids_matched`）。这个位图随后被传给每个目标向量的近邻搜索。有过滤时，`sort` 与 `allowList` 一起影响后续流程；`allowList.Close()` 在 `eg.Wait()` 之后调用，释放位图持有的资源。

### 第 8 步：图搜索还是暴力扫描

拿到位图后，`Shard.ObjectVectorSearch` 为每个目标向量获取向量索引，按查询向量类型分派：单向量 `[]float32` 走 `SearchByVector`，多向量 `[][]float32` 走 `SearchByMultiVector`；`limit < 0`（按距离搜）则分别走 `SearchByVectorDistance` / `SearchByMultiVectorDistance`。在 HNSW 的 `SearchByVector` 内部，第一件事是归一化查询向量并算 `ef`（`searchTimeEF`），然后检查：`allowList != nil && !forbidFlat && allowList.Len() < flatSearchCutoff` 成立就走 `flatSearch`——遍历位图候选逐一算距离；否则走 `knnSearchByVector`——在图上按 `effectiveFilterStrategy` 选出的策略（sweeping/acorn/pathseer）游走。两条路径都返回 docID 与距离的平行切片。

### 第 9 步：按距离阈值的递归放大

当调用方给的是距离阈值（`limit < 0`），`SearchByVectorDistance` 转给 `searchByVectorDistance`。它不是一次搜完，而是递归：第一次用 `DefaultSearchByDistInitialLimit = 100` 个候选搜，把距离不超过阈值的收进结果；如果最后一条候选的距离仍没超过阈值（`lastFound <= targetDistance`），说明可能还有更远的合格文档，于是 `searchParams.iterate()` 放大 `limit` 再搜一轮，直到某轮最后一个距离越过阈值，或撞到 `QueryMaximumResults` 上限。搜索是"越界即停"的：一旦某条距离超过阈值就 `break`，因为结果按距离升序，后面的只会更远。这是一个"逐步扩圈直到越过边界"的算法，避免了为宽松阈值一次性拉出海量候选。

### 第 10 步：多目标向量合并

一个目标向量列表会产生多组 `(ids, dists)`，`CombineMultiTargetResults` 按 `TargetVectorCombination` 把它们合成一组：可能取各路的最小值、加权和，或按某路为主。这一步在分片内完成，合并后再做 group（`groupResults`）、sort（`sortDocIDsAndDists`）等后处理，最后用 `ObjectsByDocIDWithDists` 从对象桶里把 docID 装配成完整对象。

### 第 11 步：跨片归并、排序与截断

回到 `Index.objectVectorSearch`，所有分片的 `(out, dists)` 累加完成后：如果开了 `ForceFullReplicasSearch`，先 `searchResultDedup` 去重；单分片直接返回；多分片且带 group/sort 走对应的合并逻辑；否则用 `newDistancesSorter().sort(out, dists)` 做全局距离升序排序，再截断到 `limit`。最后若涉及多副本读，用 `replicator.CheckConsistency` 按一致性级别校验。到这里，一次 `nearVector` 查询从目标向量变成了全局有序的对象列表。

## 一次操作里数据怎么变

一次 `targetVector=[title_vec]`、`limit=10`、`where = author == "Alice"` 的查询，数据形态沿链路这样变化：

| 阶段 | 数据结构 | 关键点 |
|---|---|---|
| 入口 | `dto.GetParams{NearVector: {Vectors:[[0.1,...]], TargetVectors:["title_vec"]}, Filters: where, Pagination:{Limit:10}}` | 向量与过滤同包 |
| 校验 | `validateNearParams` 通过 | certainty/distance 未同给 |
| 向量解析 | `searchForTargets` → `Vectors[0]` | 直通，无向量化 |
| 取数上限 | `CalculateTotalLimit` = 10 | offset=0 |
| 分片路由 | `buildReadRoutingPlan` → 3 个分片 | 每片最多交 10 |
| 过滤位图 | `AllowList` = `{doc7, doc12, doc45,...}` | 倒排 `DocIDs` 求值 |
| 局部搜索 | 每片返回局部 Top-10 `(ids,dists)` | 位图小则 `flatSearch` |
| 归并 | `out` 累加约 30 条 | 容量 `3*10` |
| 全局排序 | `newDistancesSorter` 距离升序 | 同距离按 docID |
| 截断 | 取前 10 条 | 从 30 条全局池里选 |

### 过滤位图如何改变搜索代价

假设集合有 50 万个向量，`flatSearchCutoff = 4000`。不带过滤时 `AllowList` 为 nil，走 HNSW 图搜索，靠 `ef` 控制精度与成本。带 `author == "Alice"` 过滤后，`buildAllowList` 求出一个只有 800 个 docID 的位图——小于 cutoff，于是 `SearchByVector` 切到 `flatSearch`，直接在 800 个候选上暴力算距离。这就是为什么"过滤越窄未必越快"的反面：位图小到一定程度反而从图搜索退化成暴力扫，但暴力扫 800 个候选依然比在全图上游走便宜。

### 距离阈值查询的扩圈过程

`limit = -1`、`distance = 0.3` 时，`searchByVectorDistance` 第一轮取 100 个候选，若第 100 名的距离是 0.28（仍 ≤ 0.3），说明阈值外可能还有合格项，于是把取数放大到更大值再搜；直到某轮最后一名距离超过 0.3 才停。结果只包含 `dist <= 0.3` 的文档。这个过程把"找所有足够近的"变成一个可终止的迭代，而不是全表扫描。

### 多命名向量的分叉与合流

当 `TargetVectors = ["title_vec", "body_vec"]` 时，`searchForTargets` 并发产生两组查询向量，`Shard.ObjectVectorSearch` 为每组各搜一轮，`CombineMultiTargetResults` 按 `targetCombination` 合并。每组的局部结果都受同一个过滤位图约束——过滤是跨目标向量共享的白名单，不会因目标向量不同而改变。合并完之后才进入 group 与 sort，因此多向量场景下的排序是在合流结果上做的，而不是各向量分别排序再拼。若某组查询返回空结果，它那组 `(ids,dists)` 保持为空，合流时自然被忽略——不会让另一组的有效结果被空组稀释。这个细节让"某个字段没有向量"的文档不至于在其它向量字段的近邻搜索里凭空消失。

## 关键取舍

**先过滤后搜索，而不是搜完再滤。** 好处是过滤严格缩小搜索空间，图搜索可以跳过位图外的节点；代价是过滤必须能在倒排索引上高效求值，且窄过滤可能触发暴力路径。源码用 `allowList.Len() < flatSearchCutoff` 在这两者之间自动切换。

**每片局部 Top-k 再全局归并。** 好处是跨片只传少量候选、协调侧排序成本低；代价是本地索引必须各自正确返回 Top-k，且全局排序要处理同距离的稳定定序（用 docID 兜底）。

**certainty 与 distance 互斥。** 避免"两个阈值谁说了算"的歧义，代价是调用方必须先选一个语义。

**距离阈值用递归扩圈而非一次全取。** 好处是宽松阈值不会一次性拉爆内存，代价是可能多轮搜索，每轮都要重新游走图（由 `searchParams.iterate()` 控制放大步长）。

**per-query 索引参数可以覆盖配置。** `VectorIndexParams`（ef/filterStrategy 等）让单次查询能调索引行为，`annotateVectorIndexParams` 保证覆盖与最终生效值都可追溯；代价是参数来源有两层，排障时要同时看请求与配置。

## 边界与常见误解

**误解一：以为 nearVector 会做文本向量化。** 它只接受现成向量；`nearText` 才经模块把文本转成向量。两者在 `validateNearParams` 里被显式设为互斥。

**误解二：以为 certainty 和 distance 可以一起给。** `validateNearParams` 发现两者非零就报冲突；`WithDistance` 是内部统一的开关，不是第三个并列参数。

**误解三：以为过滤是搜完之后再套上去的。** 过滤先被 `buildAllowList` 求成 `AllowList` 位图，向量搜索只在这个位图里找。位图外的文档即使向量最近也不会进结果。

**误解四：以为全局 Top-10 是把所有向量距离算出来再排。** 每个分片只交自己的局部 Top-10，协调侧对这少量候选做 `newDistancesSorter` 全局排序再截断。

**误解五：以为过滤越窄一定越快。** 位图小到 `flatSearchCutoff` 以下时，HNSW 会从图搜索切到 `flatSearch` 暴力扫——虽然扫的候选少，但执行路径变了，日志里 `hnsw_flat_search: true` 就是这个信号。

**误解六：以为距离阈值查询只搜一次。** `searchByVectorDistance` 会递归放大取数深度，直到最后一名距离越过阈值或撞到上限。

**误解七：以为空向量也会走向量索引。** `DB.VectorSearch` 里 `isEmptyVector` 命中时直接退化成 `db.Search`，不进任何向量索引。

**误解八：以为多副本读一定要查所有副本。** 默认只读必要副本；只有 `ForceFullReplicasSearch` 打开时才查全部并 `searchResultDedup` 去重。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `entities/searchparams/retrieval.go` | `NearVector` | 查询参数载体：向量、目标向量、阈值 |
| `usecases/traverser/explorer.go` | `GetClass` / `getClassVectorSearch` / `searchForTargets` | 入口路由、目标向量解析、并发取向量 |
| `usecases/traverser/near_params_vector.go` | `validateNearParams` / `vectorFromParams` | 参数互斥校验与查询向量直通 |
| `adapters/repos/db/search.go` | `VectorSearch` / `extractDistanceFromParams` | DB 层分流与阈值提取 |
| `adapters/repos/db/index.go` | `objectVectorSearch` / `buildReadRoutingPlan` | 分片扇出与全局归并 |
| `adapters/repos/db/shard_read.go` | `ObjectVectorSearch` / `buildAllowList` | 分片内过滤位图与近邻搜索 |
| `adapters/repos/db/vector/hnsw/search.go` | `SearchByVector` / `flatSearch` / `knnSearchByVector` | 暴力与图搜索的路径分叉 |
| `adapters/repos/db/sortby_distances.go` | `newDistancesSorter` | 跨片全局距离排序 |

## 参考

- [Weaviate 文档：nearVector 查询](https://docs.weaviate.io/weaviate/search/similarity)：从用户视角看目标向量、距离与 certainty 的写法。
- [HNSW 论文：Efficient and robust approximate nearest neighbor search](https://arxiv.org/abs/1603.09320)：图搜索近邻算法的原始论文。
- [Weaviate 源码：traverser 包](https://github.com/weaviate/weaviate/tree/main/usecases/traverser)：`Explorer.GetClass` 到近邻搜索的编排权威实现。

## 与主核 / AI 的关系

`nearVector` 是 RAG 召回阶段最直接的入口：调用方拿嵌入模型算好查询向量，交给引擎做近邻检索。这一页给 AI 工程三条可迁移经验。其一，**过滤与向量搜索的交汇点是候选位图**——把结构化约束先求成集合，再让近邻搜索只在集合内游走，是"过滤向量检索"的主流骨架（主核的多模态检索同样遵循这个模式）。其二，**分布式近邻天然是两阶段**：局部 Top-k 加全局归并，理解这一点才能解释为什么分页要取到页尾、为什么全局排序成本低。其三，**阈值查询用递归扩圈而非全量扫描**：把"找所有足够近的"转成可终止的迭代，是兼顾召回与成本的实用折中，agent 在做"相似但不限条数"的检索时尤其用得上。
