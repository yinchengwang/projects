---
project: weaviate
feature: certainty-distance-cutoff
title: 相似度阈值 certainty 与 distance 的取舍
page_type: feature
schema_version: 2
refs:
  - path: entities/additional/distance.go
    symbols: [DistToCertainty, CertaintyToDist, CertaintyToDistPtr]
  - path: entities/schema/configvalidation/config_validation.go
    symbols: [CheckCertaintyCompatibility, certaintyUnsupportedError]
  - path: adapters/handlers/rest/search/request.go
    symbols: [parseCertaintyDistance, buildNearVectorParams]
  - path: usecases/traverser/near_params_vector.go
    symbols: [validateNearParams, extractCertaintyFromParams, extractCertaintyFromModuleParams]
  - path: usecases/traverser/explorer.go
    symbols: [GetClass, ExtractCertaintyFromParams, ExtractDistanceFromParams]
  - path: usecases/traverser/traverser_validate_distance_metrics.go
    symbols: [validateExploreDistanceParams, certaintyUnsupportedError]
---

# 相似度阈值 certainty 与 distance 的取舍

## 先讲个场景

你在 Weaviate 里做近向量检索，想只保留"足够像"的结果。文档给了你两个旋钮：`certainty: 0.8` 和 `distance: 0.4`。直觉上这是两种独立的相似度度量——一个是"置信度越高越好"，一个是"距离越小越好"。你甚至可能试图两个都填，以为能双重收紧。结果请求直接被拒：源码里明确写着两者互斥，只能选其一。更让人困惑的是，当你改用 `distance: 0.4` 再查时，返回结果的 `_additional` 里却多出一个 `certainty` 字段，数值恰好和 `1 - 0.4/2` 对得上。如果你手上的集合是多命名向量，或者用了欧氏距离，再填 certainty 还会收到 422。这一页要讲清的就是这件事：**certainty 与 distance 不是两种相似度，而是同一段距离的两种读法**——引擎内部只按距离比较，certainty 只是把 `[0,2]` 的余弦距离线性翻折成 `[0,1]` 的"置信度"视角。搞懂这条换算，你才知道为什么阈值只能填一个、为什么 certainty 只在 cosine 距离下可用、为什么多目标向量也被拒之门外，以及为什么过滤判断最终都落到同一个 `res.Dist` 上。先把这几个现象串成一条线，后面看源码的分叉才不会迷路。

## 一句话职责

certainty 与 distance 都是向量检索结果的截断阈值：入口层校验二者互斥并把 certainty 归一到 `[0,1]`，`extractCertaintyFromParams` 把 distance 经 `DistToCertainty` 换成 certainty 视角，最终在 `Explorer.GetClass` 里用 `res.Dist` 做同一轮丢弃判断；两者是同一距离的双向换算（`DistToCertainty` / `CertaintyToDist`），certainty 只支持 cosine 距离且不支持多目标向量。

## 机制是什么

### 它解决什么

**第一，给用户一个"越大越好"的直观旋钮。** 余弦距离天然是"越小越近"，但对业务用户来说"置信度 0.8 以上"比"距离小于 0.4"更容易解释。源码用一个纯函数把两者绑定：`DistToCertainty(dist) = 1 - dist/2`，反向是 `CertaintyToDist(certainty) = (1 - certainty) * 2`。以 cosine 距离取值域 `[0,2]` 为基准，距离 0（完全同向）对应 certainty 1，距离 2（完全相反）对应 certainty 0，中间线性对应。用户填 certainty，引擎可以立刻换回 distance；填 distance，返回时也能顺手算出 certainty 展示给用户。

**第二，让两种写法收敛到一次判断。** 无论用户填哪个，`Explorer.GetClass` 的结果循环里只有一套丢弃逻辑：先把 `res.Dist / 2` 归一化，再判断 `1 - normalizedResultDist < certainty` 就 `continue`。也就是说 certainty 一旦被解析出来（无论是直接给的、还是从 distance 换算来的），比较永远发生在这条归一化表达式上；而当用户没有给 certainty 时，才走 `ExtractDistanceFromParams` 拿原始 distance 做 `res.Dist > distance` 的比较。两条分支共享同一个 `res.Dist`，这才是"本质是一回事"的源码证据。

**第三，把不适用的组合挡在入口。** certainty 的定义依赖 cosine 的距离域 `[0,2]`；换成欧氏距离或点积，这段线性翻折就没有意义。所以 REST 层的 `parseCertaintyDistance` 在 certainty 配合非 cosine 索引时返回 422，`CheckCertaintyCompatibility` 还在多目标向量时直接报错；Explore 路径的 `validateExploreDistanceParams` 同样要求 distType 必须是 `common.DistanceCosine`。这些校验保证用户不会拿到一个算错的置信度。

### 它不解决什么

**不提供第二种相似度函数。** 这里没有独立的"置信度模型"，也没有概率校准。`certainty` 就是线性变换后的距离，不是统计意义上的置信区间。`DistToCertainty` 的实现只有一行减法与除法，没有任何可学习参数。

**不把阈值下推到向量索引内部。** 截断发生在 `Explorer.GetClass` 拿到候选结果之后的结果过滤循环里，不是在 HNSW 搜索阶段就停止游走。换句话说，引擎仍然按 limit 把候选搜出来，再逐个按阈值筛掉不符合的——阈值收紧并不会减少索引层的搜索量。

**不允许多目标向量共用 certainty。** `CheckCertaintyCompatibility` 明确检查 `len(targetVectors) > 1` 则返回 "multiple target vectors are not supported with certainty"。多命名向量的集合想按阈值截断，只能改用 distance 写法。

### 上下游是谁

- **入口层**：REST 的 `buildNearVectorParams` 及 nearObject/nearText 的解析调用 `parseCertaintyDistance`，做互斥、范围与 cosine 兼容校验；gRPC 的 `parse_search_request.go` 有对应逻辑，两条路径行为要保持一致。
- **参数层**：`nearParamsVector.validateNearParams` 在模块参数校验里再次拦下 nearVector/nearObject 同时带 certainty 与 distance 的情况；`extractCertaintyFromParams` 负责从各类近邻参数（含 hybrid 与模块参数）中解析出统一的 certainty 值。
- **执行层**：`Explorer.GetClass` 拿 `ExtractCertaintyFromParams` / `ExtractDistanceFromParams` 的结果做截断，并在用户要求 `AdditionalProperties.Certainty` 时用 `DistToCertainty` 回填 `_additional.certainty`。
- **校验层**：`configvalidation.CheckCertaintyCompatibility` 是跨入口共用的"能不能算 certainty"判定器，被 REST 入口、Explore 校验与结果回填三处复用。

<figure class="wiki-viz" data-viz="weaviate-certainty-distance-curve" data-kind="curve-plot" data-title="certainty 与 distance 的换算曲线：同一段距离的两种读法"></figure>

## 数据结构长什么样

### 换算函数只有两行

`entities/additional/distance.go` 是这个机制的数学核心。`CertaintyToDist(certainty)` 返回 `(1 - certainty) * 2`；`DistToCertainty(dist)` 返回 `1 - (dist / 2)`；还有指针版本 `CertaintyToDistPtr`，当入参指针非空时算出距离并返回其地址，供需要 `*float64` 的请求结构使用。三个函数互为逆运算（在 cosine 距离域内），没有任何状态。这张换算曲线就是第一张图要画的：横轴 certainty 从 1 递减到 0，纵轴 distance 从 0 递增到 2，一条单调下降的直线——用户看到"置信度越高、距离越小"其实是同一条线的两端。把 certainty 看成一把把 `[0,2]` 折进 `[0,1]` 的尺子最贴切：它不增加信息，只换了个刻度方向，因此"两个阈值谁更严"可以靠这条线一眼判断，certainty 0.9 永远比 0.7 更严，等价于距离 0.2 比 0.6 更小。

### 请求结构里的两个字段

`searchparams.NearVector` / `NearObject` 各自持有 `Certainty`、`Distance` 与 `WithDistance` 三个字段。`WithDistance` 是个布尔标记，用来区分"用户显式填了 distance=0"和"根本没填"——因为 distance 的零值无法直接表达"已设置"。`extractCertaintyFromParams` 只看 `WithDistance` 而不是 `Distance != 0`：nearVector 分支里先查 `Certainty != 0`，否则 `WithDistance` 为真才调 `DistToCertainty`。hybrid 分支对 `HybridSearch.Distance`、`NearVectorParams`、`NearTextParams` 做同样的两段式解析。模块参数路径则通过 `modulecapabilities.NearParam` 接口的 `SimilarityMetricProvided` / `GetCertainty` / `GetDistance` 走同一套换算。也就是说，无论阈值从 GraphQL、REST、gRPC 还是向量化模块的 near 参数进来，最终都被归一成同一个 certainty 值，再交给执行层做一次比较。

### 兼容校验的返回形态

`CheckCertaintyCompatibility` 返回 `error`：class 为 nil 报 "no class provided"，多目标向量报 "multiple target vectors are not supported"，距离名不是 cosine 则调 `certaintyUnsupportedError` 产出 "can't compute and return certainty when vector index is configured with %s distance"。REST 的 `parseCertaintyDistance` 把它包装成 HTTP 422；Explore 路径的 `validateExploreDistanceParams` 在非 cosine 时直接返回同一类错误。这个共享校验器是"certainty 只属于 cosine"这条规则在代码里的单一落点：入口校验、Explore 校验和结果回填三处都调它，避免了三套判定各自漂移。换句话说，想让某个新入口支持 certainty，先要满足这个校验器，否则拿到的置信度在数学上就是错的。

### 结果回流时的字段

`Explorer.GetClass` 在结果循环里，当用户请求 `additional.Certainty` 时，先做一次 `CheckCertaintyCompatibility`（这次是为了防止用户只要求"返回 certainty"却没在查询里设置阈值），通过后写 `additionalProperties["certainty"] = additional.DistToCertainty(float64(res.Dist))`。`entities/storobj/storage_object.go` 里也有一处同样的回填，把结果对象的 `Certainty` 字段填成 `DistToCertainty(dist)`。两处复用同一个换算函数，保证"返回的置信度"与"截断用的置信度"是同一把尺子。正因为回填用的是同一个 `res.Dist`，用户填 distance 时才会看到那个"恰好对得上"的 certainty 字段——这不是两套分数碰巧一致，而是同一数值的两种写法。

<figure class="wiki-viz" data-viz="weaviate-certainty-cutoff-flow" data-kind="flow-chart" data-title="结果按 certainty 或 distance 截断的命中与丢弃分叉"></figure>

## 怎么实现的

### 第 1 步：入口校验互斥与范围

`parseCertaintyDistance(class, targetVectors, searchKind, certainty, distance)` 是 REST 侧的闸门。若两个指针都非空，返回 400 "cannot provide both distance and certainty"；只有 certainty 时，先检查落在 `[0,1]`，再调 `CheckCertaintyCompatibility`，不通过包装成 422；只有 distance 时直接返回 `(0, distance, true, nil)`，第三个返回值 `withDistance` 就是后面区分"是否显式给了 distance"的标记。nearVector、nearObject、nearText 三条解析路径共用这个函数，保证行为一致。

### 第 2 步：参数层再拦一次

`nearParamsVector.validateNearParams` 在模块参数校验阶段对 nearVector 与 nearObject 各做一次 `Certainty != 0 && Distance != 0` 检查，命中就报 "found 'certainty' and 'distance' set in nearVector which are conflicting, choose one instead"。这是 gRPC 与 GraphQL 路径的公共校验，和 REST 入口形成双保险——即使某条新入口忘了做互斥校验，到了 traverser 层也会被拦。

### 第 3 步：把两种写法归一成 certainty

`extractCertaintyFromParams(nearVector, nearObject, moduleParams, hybrid)` 按优先级解析：nearVector 有 certainty 就用它，否则 `WithDistance` 为真就 `DistToCertainty`；nearObject 同理；hybrid 则依次看顶层 distance、NearVectorParams、NearTextParams；最后若只有一个模块参数，交给 `extractCertaintyFromModuleParams` 走接口方法。没有任何设置时返回 0，表示"不按 certainty 截断"。Explore 路径还有对应的 `extractCertaintyFromExploreParams`，逻辑同构。

### 第 4 步：执行期截断

`Explorer.GetClass` 的结果循环里，`certainty := ExtractCertaintyFromParams(params)`；对每个结果算 `normalizedResultDist := res.Dist / 2`，当 `1 - normalizedResultDist < float32(certainty) && 1 - normalizedResultDist >= 0` 时 `continue` 丢弃。源码注释点明 `>= 0` 这个附加判断是为了让非 cosine 距离不误入这段逻辑。当 certainty 为 0（用户没给）时，才走 distance 分支：`ExtractDistanceFromParams` 取出 distance 与 `withDistance`，若 `res.Dist > distance` 且差值超过 `floatcomp.InDelta` 的 `1e-6` 容差就丢弃。两条分支都在同一个循环里，共享 `res.Dist`。

### 第 5 步：回填展示字段

若 `params.AdditionalProperties.Certainty` 为真，先 `CheckCertaintyCompatibility` 校验，再写 `additionalProperties["certainty"] = additional.DistToCertainty(float64(res.Dist))`。这一步发生在截断判断之后——被丢弃的结果不会回填。于是用户即使填的是 `distance`，也能在留存结果的 `_additional` 里读到换算后的 certainty，这正是开头那个"数值恰好对得上"现象的出处。

<figure class="wiki-viz" data-viz="weaviate-certainty-threshold-matrix" data-kind="matrix-grid" data-title="certainty 与 distance 两种阈值的适用条件对照矩阵"></figure>

## 一次操作里数据怎么变

一次 `nearVector` 查询带 `distance: 0.4`，希望只保留较近结果并看到 certainty：

| 阶段 | 数据结构 / 调用 | 关键点 |
|---|---|---|
| 请求解析 | `buildNearVectorParams` → `parseCertaintyDistance` | distance 分支返回 `withDistance=true` |
| 参数设置 | `NearVector{Distance:0.4, WithDistance:true, Certainty:0}` | certainty 暂为 0 |
| 互斥校验 | `validateNearParams` | certainty=0 不触发冲突 |
| 阈值归一 | `extractCertaintyFromParams` → `DistToCertainty(0.4)` | 得到 certainty=0.8 |
| 索引搜索 | HNSW / Flat 按 limit 出候选 | 阈值不下推到索引 |
| 结果过滤 | `1 - res.Dist/2 < 0.8` 则丢弃 | 等价于 `res.Dist > 0.4` |
| 字段回填 | `DistToCertainty(res.Dist)` | `_additional.certainty` 展示 |

### certainty 填的是阈值，不是要返回的字段

新手常把查询参数 `certainty: 0.8` 和返回字段 `_additional { certainty }` 混为一谈：前者是截断门槛，后者是让结果附带置信度数值。两者独立——你可以只填门槛不看字段，也可以只看字段不设门槛（此时 `CheckCertaintyCompatibility` 仍会校验 cosine 兼容性）。`parseCertaintyDistance` 管前者，`AdditionalProperties.Certainty` 管后者，入口校验路径不同，但底层换算都指向 `DistToCertainty`。

### 为什么两个填了会报错而不是取更严的那个

`certainty: 0.8` 等价于 `distance: 0.4`。如果用户同时填 `certainty: 0.8, distance: 0.4`，两者其实一致；填 `certainty: 0.8, distance: 0.6` 则是矛盾指令——前者要求距离 ≤0.4，后者要求 ≤0.6，到底听谁的？源码选择在最入口就拒绝这种歧义，而不是暗中取更严值。`validateNearParams` 的错误文案 "choose one instead" 就是明确的用法指引。

### 为什么 certainty 只在 cosine 下成立

`DistToCertainty` 把距离除以 2 再翻折，依赖余弦距离固定落在 `[0,2]`。欧氏距离无上界，点积距离取值范围又不同，套用这个公式会得到毫无意义的数。`CheckCertaintyCompatibility` 用 `DistanceName() != common.DistanceCosine` 判定，非 cosine 时 `certaintyUnsupportedError` 返回 422。第三张矩阵的"非 cosine 列"标红的就是这个禁区。

### 阈值是后处理，不省索引搜索

阈值判断在 `Explorer.GetClass` 的结果循环里，而 HNSW 或 Flat 的候选搜索早已完成。把 certainty 从 0.5 提到 0.95 不会让索引少走几步，只会让更多候选在结果循环里被 `continue` 掉。想要"搜得更准"要调 ef 或换索引，阈值只负责"筛得更严"。所以在做性能排查时，结果变少但延迟几乎没变是正常的：限制发生在结果回流之后，而不是候选生成之前，这是理解这类后处理阈值的关键。

## 关键取舍

**直观性换通用性。** certainty 给用户"越大越像"的直观读法，代价是只支持 cosine 距离、不支持多目标向量；distance 更通用，任何距离度量都能用，但语义要反过来读。

**互斥校验换语义明确。** 拒绝同时填两个参数，避免"取哪个"的歧义；代价是用户必须先理解两者的换算关系才知道该填哪个。

**结果后过滤换实现简单。** 阈值放在结果循环里，一处实现覆盖 nearVector/nearObject/nearText/hybrid 所有近邻路径；代价是收紧阈值不省索引搜索量。

**线性换算换非概率语义。** 一行公式就能双向换算、跨入口复用；代价是 certainty 不是校准过的概率，不能当"90% 把握"来解释。

## 边界与常见误解

**误解一：以为 certainty 是独立相似度算法。** 不是。它就是 `1 - dist/2`，只是距离的线性翻折，没有任何模型或校准。

**误解二：以为可以同时填 certainty 和 distance 来双重收紧。** 会直接报错。`parseCertaintyDistance` 与 `validateNearParams` 两处都拦这个组合。

**误解三：以为非 cosine 索引也能用 certainty。** 不行。`CheckCertaintyCompatibility` 要求 cosine，`validateExploreDistanceParams` 也只放行 `common.DistanceCosine`，否则 422。

**误解四：以为 distance 查询拿不到 certainty。** 拿得到。`extractCertaintyFromParams` 会把 distance 换算成 certainty 用于截断，`AdditionalProperties.Certainty` 打开时结果里也会回填换算值。

**误解五：以为阈值会在 HNSW 搜索阶段提前停止。** 不会。截断是 `GetClass` 结果循环里的后处理，索引层照常按 limit 搜完。

**误解六：以为 certainty=0 表示"完全不像"。** 在本实现里 certainty=0 被当作"未设置"，走 distance 分支或不过滤；真正的"完全不像"是距离接近 2、certainty 接近 0 的结果被 `continue` 掉。

**误解七：以为 distance 的零值等于没填。** 不是。`WithDistance` 布尔标记专门区分"显式填了 0"与"未填"，否则 `Distance != 0` 会把合法的距离 0 当成没设置。

**误解八：以为多命名向量可以各配一个 certainty。** 不支持。`CheckCertaintyCompatibility` 见 `len(targetVectors) > 1` 直接拒绝；多向量场景只能用 distance。

**误解九：以为"返回 certainty"与"设置 certainty 阈值"是同一件事。** 不是。前者是 `_additional.certainty` 字段请求，后者是截断门槛；前者只要求索引是 cosine，后者还要做互斥与范围校验，两者通过 `CheckCertaintyCompatibility` 共享兼容性判定，但不是同一个参数。

**误解十：以为 certainty 值越小结果越严格。** 反过来。`CertaintyToDist` 是递减函数，certainty 越接近 1 对应距离越接近 0，筛选越严；certainty 越接近 0 筛选越宽。把它当"距离"那样"越小越近"读会适得其反。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `entities/additional/distance.go` | `DistToCertainty` / `CertaintyToDist` | 距离与置信度的双向线性换算 |
| `entities/schema/configvalidation/config_validation.go` | `CheckCertaintyCompatibility` | cosine 与单目标向量的兼容校验 |
| `adapters/handlers/rest/search/request.go` | `parseCertaintyDistance` | REST 入口互斥、范围与 422 校验 |
| `usecases/traverser/near_params_vector.go` | `validateNearParams` / `extractCertaintyFromParams` | 参数层互斥校验与统一阈值解析 |
| `usecases/traverser/explorer.go` | `GetClass` / `ExtractDistanceFromParams` | 结果循环里的截断与字段回填 |
| `usecases/traverser/traverser_validate_distance_metrics.go` | `validateExploreDistanceParams` | Explore 路径的 cosine 限制 |

## 参考

- [Weaviate 文档：距离与置信度](https://docs.weaviate.io/weaviate/search/similarity)：用户视角的 certainty 与 distance 说明。
- [Weaviate 源码：additional/distance.go](https://github.com/weaviate/weaviate/blob/main/entities/additional/distance.go)：换算函数的权威实现。
- [Weaviate 文档：nearVector 查询](https://docs.weaviate.io/weaviate/search/vector)：近向量检索的参数写法与阈值用法。

## 与主核 / AI 的关系

certainty 与 distance 的双写是 agent 检索里最常见的参数陷阱之一：LLM 生成查询参数时，很可能同时吐出 `certainty: 0.8` 和 `distance: 0.4`，以为"双保险"，结果被入口拒绝。这条机制给 AI 工程三条可迁移经验。其一，**同一语义的两种参数必须显式互斥**——让模型知道"二选一"，比让它猜哪个优先级更高更可靠；主核设计查询 API 时也该把这类别名参数做成 mutually exclusive。其二，**展示字段与截断字段要同尺**——返回给 LLM 的 `certainty` 与用于筛选的距离来自同一个 `res.Dist`、同一把 `DistToCertainty`，agent 才能据它做二次判断而不产生口径漂移。其三，**阈值是后处理不是索引下推**——想降低延迟要调索引参数，想提高纯度才调阈值；把这两件事分开，agent 在解释"为什么结果少了但查询没变快"时才不会答错。
