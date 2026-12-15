---
project: weaviate
feature: autocut-groupby
title: 自动截断与分组：Autocut 与 GroupBy
page_type: feature
schema_version: 2
refs:
  - path: entities/autocut/autocut.go
    symbols: [Autocut]
  - path: entities/filters/pagination.go
    symbols: [Pagination, ExtractPaginationFromArgs]
  - path: entities/searchparams/retrieval.go
    symbols: [GroupBy]
  - path: usecases/traverser/explorer.go
    symbols: [GetClass, groupSearchResults]
  - path: usecases/traverser/hybrid/searcher.go
    symbols: [HybridCombiner, performAutocut]
  - path: usecases/traverser/hybrid_group_by.go
    symbols: [groupSearchResults, extractGroupByValues]
  - path: adapters/repos/db/group_merger.go
    symbols: [groupMerger, Do, newGroupMerger]
---

# 自动截断与分组：Autocut 与 GroupBy

## 先讲个场景

你在一个文档集合里搜"分布式系统"，引擎按相关性返回 50 条结果。翻开一看：前 3 条分数 0.92、0.88、0.85，第 4 条骤降到 0.31，后面全是 0.2 上下。你真正想要的其实是前 3 条——后面的分数断崖说明它们已经不相关了，只是因为 `limit: 50` 被硬凑出来。手动写 `limit: 3` 又不行：换个查询，断崖可能落在第 6 条；下次数据多了，断崖位置还会变。Weaviate 的 Autocut 就是为这个场景准备的：给 `autocut: 1`，引擎看分数分布的形状，在第 1 个"陡降处"自动把结果截断，返回条数随分布走而不是写死。另一个常见场景是按属性去重：搜"相机"，结果里同一品牌 `brand` 反复出现十几次，你想"每个品牌只给我最好的那一个"——这就是 GroupBy：按 `brand` 分组，每组保留最优候选，每组内的其余命中收进 `_additional.group.hits`，外层只返回每组代表。两者都是结果返回前的后处理：Autocut 决定"留多少条"，GroupBy 决定"按什么维度折叠"，理解这一点，才不会把它们误当成索引层的搜索策略。

## 一句话职责

Autocut 在已排好序的结果分数序列上找局部极值定位断崖，按 `autocut` 允许的跳变次数截掉低分尾部；GroupBy 按对象属性把结果折叠成组、每组保留最优代表与命中列表；两者都在 `Explorer.GetClass` 的搜索返回之后执行，是纯结果后处理，不改变索引搜索本身。

## 机制是什么

### 它解决什么

**第一，用分布形状代替固定条数。** 固定 `limit` 假设"用户知道该要几条"，但相关性分布是随查询和数据变化的。Autocut 的核心函数 `autocut.Autocut(yValues, cutOff)` 接收一串已排序的分数，把分数归一化到"[第一条, 最后一条]"的区间，再减去均匀分布的基线，得到一个"相对于理想线性下降的偏离"序列 `diff`。`diff` 的局部极大值点就是分数陡降的位置——在这些点，真实分数下降比均匀分布更快，说明相关性出现了断层。参数 `cutOff`（即用户传的 `autocut`）表示"允许跳过几个极值点再切"，`autocut: 1` 在第 1 个极值处切，`autocut: 2` 在第 2 个极值处切，以此类推；找不到足够极值就返回全部条数。

**第二，把同一属性的结果折叠成组。** `groupSearchResults` 遍历结果，按 `groupBy.Property` 从对象属性里抽出一个或多个字符串值作为组键，把每条结果放进对应组；同时受两个上限约束：`groupBy.ObjectsPerGroup` 限制每组最多留几条，`groupBy.Groups` 限制最多保留几个组。输出时每组只取第一条（已经按相关性排序，所以就是最优代表），并在它的 `_additional.group` 里挂上组信息：`Value`、`Count`、`Hits`（组内全部命中，每条带 ID/Distance/Vector）、`MinDistance`、`MaxDistance`。代表对象本身仍是一条普通结果，因此上层排序、分页、渲染逻辑不用改。

**第三，跨分片结果也要能分组。** 本地分片做完 GroupBy 后，每个分片返回的代表对象带有 `_additional.group`。多分片查询时 `groupMerger.Do` 把同名组跨分片合并：累加 `Count`、拼接 `Hits`、按距离重排命中、取前 `ObjectsPerGroup` 条，再按每组最小距离排序取前 `Groups` 组。这样"每组最优"在整个集合范围内成立，而不只是每个分片内部成立。

### 它不解决什么

**不改变索引搜索的候选集。** Autocut 在 `Explorer.GetClass` 拿到 `VectorSearch` 的结果之后才执行，GroupBy 也在搜索结果上折叠。它们都不影响 HNSW/Flat/BM25 搜了多少候选，纯粹是"返回前裁剪"。想减少搜索成本要调 limit/ef，不是调 autocut。

**不做语义相关性判断。** Autocut 只看分数序列的形状，不理解查询词与文档内容。如果分数平滑下降没有明显断层，它可能一条都不切（返回全部）。它假设输入分数已经按相关性单调排序——这个假设在 hybrid 融合后成立，代码注释里也写明 autocut 必须在多样性选择之前跑，因为它依赖单调相关序列。

**不保证组键唯一。** 一个对象的分组属性可能是数组（如 `tags: ["a", "b"]`），`extractGroupByValues` 会把每个值都抽出来，同一条结果可能进入多个组。所以 `ObjectsPerGroup` 的计数按组独立计算，一条结果在多个组里各占一份。

### 上下游是谁

- **入口层**：GraphQL 的 `autocut` 参数经 `ExtractPaginationFromArgs` 落入 `Pagination.Autocut`；gRPC 的 `parse_search_request.go` 把 `Autocut` 读进同一字段；GroupBy 经 `searchparams.GroupBy` 传入，携带 `Property`、`Groups`、`ObjectsPerGroup`。
- **执行层**：`Explorer.GetClass` 在 `VectorSearch` 之后先做 Autocut（对 `res.Dist` 序列），再做 GroupBy；hybrid 路径在 `HybridCombiner` 里对融合后的 `Score` 序列做 Autocut，且必须在多样性选择 `SelectionFn` 之前。
- **DB 层**：`adapters/repos/db/index.go` 的 `objectVectorSearch` 也有一处 Autocut（对 `outScores`），在跨分片排序之后、limit 截断之前；跨分片 GroupBy 由 `groupMerger.Do` 归并。
- **结构层**：组的元信息用 `additional.Group` / `GroupedBy` / `GroupHitAdditional` 承载，挂在结果对象的 `_additional` 里随结果一起返回。

<figure class="wiki-viz" data-viz="weaviate-autocut-cliff-curve" data-kind="curve-plot" data-title="分数断崖位置决定 Autocut 切口的曲线图"></figure>

## 数据结构长什么样

### `autocut.Autocut` 的输入输出

输入是 `[]float32` 分数与 `int` 类型的 `cutOff`，输出是一个 `int` 下标——结果序列应保留的前缀长度。函数先处理边界：`len(yValues) <= 1` 直接返回长度。否则算 `step = 1/(n-1)`，把第 i 个分数归一化成 `yValueNorm = (y[i]-y[0])/(y[n-1]-y[0])`，再减去 `xValue = i*step`，得到 `diff[i]`。对内部点，若 `diff[i] > diff[i-1] && diff[i] > diff[i+1]` 就记一个局部极大值（极值点）；对最后一个点，用 `diff[i] > diff[i-1] && diff[i] > diff[i-2]` 判断。每记一个极值就把 `extremaCount` 加一，达到 `cutOff` 立即返回当前下标 `i`（注释强调要的是极值点**之前**那个位置）。一个极值都找不到就返回 `len(yValues)`，即不截。这张曲线图要把"`diff` 的波峰 → 切口"的对应关系画出来，让读者看到"陡降处"在数学上就是偏离线性基线最大的点。

### `Pagination` 与 `GroupBy` 的参数结构

`entities/filters/pagination.go` 的 `Pagination` 有 `Offset`、`Limit`、`Autocut` 三个整数字段；`ExtractPaginationFromArgs` 从 GraphQL 参数 map 里读 `autocut`，没给就置 0 表示禁用；`offset`/`limit`/`autocut` 三者都没给才返回 nil。`entities/searchparams/retrieval.go` 的 `GroupBy` 有四个字段：`Property`（按哪个属性分组）、`Groups`（最多几组）、`ObjectsPerGroup`（每组几条）、`Properties`（组内命中要返回哪些属性）。这两个结构分别承载"截多少"与"怎么折叠"的配置，彼此独立。

### 组信息的承载结构

`groupSearchResults` 给每组代表对象的 `_additional` 挂一个 `*additional.Group`：`ID` 是组序号，`GroupedBy.Value` 是组键值、`GroupedBy.Path` 是分组属性路径，`Count` 是组内命中数，`Hits` 是命中列表（每个命中是属性 map 加一个 `_additional.GroupHitAdditional{ID, Distance, Vector, Vectors}`），`MinDistance`/`MaxDistance` 是组内距离范围。注意代表对象用 `make(models.AdditionalProperties)` 新建了一份 map 再复制原属性，避免多个结果共享同一张 map——源码注释专门说明这是为了防止引用共享。`groupMerger.Do` 跨分片合并时重写这个结构，重排 `Hits` 并更新 `MaxDistance`/`MinDistance`。

### hybrid 融合后的分数序列

`HybridCombiner` 里，融合算法（RRF 或相对分数融合）先把多路结果合成 `[]*search.Result`，再按情况决定是否 Autocut：若有 `SelectionFn`（多样性选择），必须先 Autocut 再 selection，因为后者依赖单调相关序列；若无 selection，则在后处理 `postProc` 之后做 Autocut。`performAutocut` 把每个结果的 `Score` 抽成 `[]float32`，调用 `autocut.Autocut`，再 `res[:cutOff]` 截断。非 hybrid 路径的 `Explorer.GetClass` 则用 `Dist` 作分数序列，DB 层 `objectVectorSearch` 用 `outScores`。三处共用同一个算法函数，只是喂进去的分数语义不同。

### 边界值在源码测试里的体现

`autocut_test.go` 用一组固定用例把算法边界钉死：空序列返回 0；单元素返回 1；`{2, 1.95, 1.9, 0.2, ...}` 在 cutOff=1 时返回 3，正是分数从 1.9 掉到 0.2 的断崖位置；`{5, 1, 1, 1, 1, 0, 0}` 在 cutOff=1 时返回 1、cutOff=2 时返回 5，说明连续相同分数段不会制造额外波峰，切点由"偏离基线的极大"而非"相邻差值"决定；`{1.0, 0.98, ..., 0.79}` 在 cutOff=1/2/3 分别返回 3/6/8，第三个已到全长，说明 cutOff 超过可用极值数时退化成"不截"。这些用例印证了第一张曲线图的画法：切口永远落在 diff 的局部极大之前，且找不到足够极值就交还全序列。

<figure class="wiki-viz" data-viz="weaviate-groupby-collection-state" data-kind="collection-state" data-title="GroupBy 时每组保留最优候选的集合状态图"></figure>

## 怎么实现的

### 第 1 步：解析 Autocut 与 GroupBy 参数

`ExtractPaginationFromArgs` 从 GraphQL 参数里取 `autocut`（没给为 0，禁用），gRPC 路径把 `SearchRequest.Autocut` 读进同一字段。`GroupBy` 参数则作为 `searchparams.GroupBy` 结构传入，四个字段在 GraphQL 层解析后填好。两者都落到 `dto.GetParams`：`Pagination.Autocut` 与 `Group`（注意 `Explorer.GetClass` 用的是 `params.Group`，hybrid 路径用 `HybridSearch` 内的参数），随后一起进入 `Explorer.GetClass`。

### 第 2 步：先 Autocut 截断低分尾部

`Explorer.GetClass` 在 `VectorSearch` 返回后检查 `params.Pagination.Autocut > 0`：把结果的 `Dist` 抽成 `[]float32`，调 `autocut.Autocut(scores, autocut)` 得到 `cutOff`，再 `res = res[:cutOff]`。hybrid 路径在 `HybridCombiner` 里对融合后的 `Score` 做同样的事，但顺序受 `SelectionFn` 约束——有 selection 时必须在它之前切，否则多样性算法会看到已经被打乱的分数序列。DB 层 `objectVectorSearch` 在跨分片排序之后、limit 截断之前对 `outScores` 做一次 Autocut，让返回给上层的对象列表本身已经裁掉尾部。

### 第 3 步：按属性折叠成组

`groupSearchResults` 遍历结果：取 `result.Object().Properties` 的 map，用 `extractGroupByValues` 把 `groupBy.Property` 的值抽成字符串切片（string 单元素、`[]string` 全部、`[]interface{}` 能转字符串的转、其他类型返回空切片并跳过）。对每个值查 `groups[val]`：若该组已有 `ObjectsPerGroup` 条则跳过；若组不存在且 `len(groups) >= Groups` 则 `skipResult = true` 停止处理这条结果；否则把结果追加进组，新组还要记入 `groupsOrdered` 保持首次出现顺序。

### 第 4 步：构造每组代表与组信息

输出阶段按 `groupsOrdered` 顺序，每组取 `groupMembers[0]` 作代表（结果已排序，所以是最优）。代表对象新建 `_additional` map 复制原属性，再挂上 `*additional.Group`：`GroupedBy{Value, Path}`、`Count`、`Hits`（组内每条成员的属性副本加 `_additional.GroupHitAdditional`）、`MinDistance`/`MaxDistance` 先都设为代表的 Dist。最后把代表放进 `out`。`queryProfile` 从旧结果第一条继承到新结果第一条，避免分组重建列表时丢失性能剖析信息。

### 第 5 步：跨分片归并同组

多分片查询时，每个分片各自跑 GroupBy，返回结果带 `_additional.group`。`index.go` 检测到 `len(readPlan.Shards()) > 1 && groupBy != nil` 就调 `newGroupMerger(...).Do()`。`groupMerger.Do` 按 `GroupedBy.Value` 把各分片的组聚合：累加 `Count`、拼接 `Hits`、按 hit 距离排序取前 `ObjectsPerGroup` 条，再按每组最小距离排序取前 `Groups` 组，重写 `_additional.group` 的 `ID`/`Count`/`Hits`/`MaxDistance`/`MinDistance`。这样返回给用户的"每组最优"是全局最优，而非某个分片内部的局部最优。

<figure class="wiki-viz" data-viz="weaviate-autocut-limit-diff" data-kind="state-diff" data-title="固定 limit 与 Autocut 返回条数的差异对照图"></figure>

## 一次操作里数据怎么变

以 hybrid 查询 `autocut: 1` + `groupBy: {property: "brand", groups: 2, objectsPerGroup: 3}` 为例：

| 阶段 | 数据结构 / 调用 | 关键点 |
|---|---|---|
| 参数解析 | `Pagination{Autocut:1}` + `GroupBy{brand,2,3}` | 两个后处理独立配置 |
| 融合 | `HybridCombiner` → `performFusion` | 出单调相关序列 |
| 截断 | `performAutocut` → `autocut.Autocut(scores, 1)` | 第 1 个极值处切 |
| 分组 | `groupSearchResults` | 按 brand 折叠，每组最多 3 条 |
| 归并 | `groupMerger.Do`（多分片） | 同 brand 跨片合并、全局最优 |
| 返回 | 每组代表 + `_additional.group.hits` | 外层每组一条 |

### `autocut: 1` 与 `limit: 3` 的本质差异

`limit: 3` 永远返回 3 条，哪怕第 4 条与第 3 条分数几乎一样；`autocut: 1` 返回到第 1 个断崖为止，可能是 2 条也可能是 8 条，取决于分布形状。换个查询、数据一变，切口自动跟着走。反过来，如果分数平滑下降没有断层，`Autocut` 找不到局部极大值会返回全部条数——这时它的行为更接近"不截"，而不是"截到 limit"。第三张图要画的就是这两种策略在同一分数序列上的差异：固定切口 vs 顺分布切口。

### 为什么 Autocut 必须在 selection 之前

`HybridCombiner` 的注释写得很明白：autoCut 依赖单调相关序列，而多样性选择 `SelectionFn`（如 MMR）会刻意打乱相关性顺序以换取多样性。如果先 selection 再 autocut，`diff` 序列的局部极值就不再对应真实分数断层，切出来的位置毫无意义。所以有 selection 时代码强制先 autocut 再 selection；无 selection 时在后处理之后切。这条顺序约束是"Autocut 是后处理但仍有前置依赖"的典型例子。

### GroupBy 的每组最优是怎么保证的

结果在进入 `groupSearchResults` 前已经按相关性排序，所以每组第一条就是该组分数最高的。`groupMerger.Do` 跨分片合并时重新按 hit 的 `Distance` 升序排序，取前 `ObjectsPerGroup` 条，再按每组最小距离排组序。有个命名反直觉的细节值得留意：源码把 `MaxDistance` 赋成 `hits[0]`、`MinDistance` 赋成 `hits[len(hits)-1]`，而 hits 是升序排的，所以字段值与名称看起来对调了——读这段代码时以赋值为准，不要凭字段名猜语义。"最优"判据始终是距离/分数，而不是对象写入时间或 ID 顺序。

## 关键取舍

**自动切口换可预测条数。** Autocut 顺着分数分布切，适配不同查询的相关性断层；代价是返回条数不固定，调用方不能假设"一定拿满 N 条"。

**归一化基线换实现简单。** 用"归一化分数减均匀基线"的局部极值定位断崖，几十行代码就够；代价是只能发现相对陡降，平滑下降或单调尾部不会被切。

**折叠换信息密度。** GroupBy 每组只出一条代表，把组内其余命中收进 `hits`，让"每类一条"的浏览体验更紧凑；代价是代表之外的结果不在顶层，调用方要知道去 `_additional.group.hits` 取。

**跨片归并换全局一致。** `groupMerger.Do` 让分组在集合范围内成立；代价是分片各自先做一遍分组再合并，多一次距离排序与 hit 拼接。

## 边界与常见误解

**误解一：以为 Autocut 是索引层的提前终止。** 不是。它在 `VectorSearch` 之后、`limit` 之前裁结果，不影响搜索候选量。

**误解二：以为 `autocut: 1` 等于 `limit: 1`。** 完全不是。前者在第一个分数断层处切，返回条数由分布决定；后者固定一条。

**误解三：以为分数平滑下降时也会切。** 不会。`Autocut` 找不到局部极大值就返回 `len(yValues)`，等于不截。

**误解四：以为 GroupBy 每组只返回一个对象、丢掉其余。** 其余命中收在 `_additional.group.hits` 里，带 ID、距离、向量；顶层代表只是组的入口。

**误解五：以为一个对象只能进一个组。** 分组属性是数组时，`extractGroupByValues` 抽出多个值，同一对象可进入多个组，各组独立计数。

**误解六：以为多分片分组只是把各片结果拼起来。** `groupMerger.Do` 会把同名组跨片合并、按距离重排 hit、截断到 `ObjectsPerGroup`，保证全局最优，不是简单拼接。

**误解七：以为 hybrid 里 autocut 随便放在哪都行。** 有 `SelectionFn` 时必须先 autocut 后 selection，因为 autocut 依赖单调相关序列；顺序反了切口就没意义。

**误解八：以为 `autocut` 与 `limit` 互斥。** 不是，两者可同时生效：先 autocut 裁掉断层尾部，再由 limit 兜底上限，顺序在 `objectVectorSearch` 里是 autocut 在前。

**误解九：以为 `autocut: 0` 表示切在第 0 个极值。** 0 表示禁用。`ExtractPaginationFromArgs` 没给该参数就是 0，`GetClass` 里 `> 0` 才执行。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `entities/autocut/autocut.go` | `Autocut` | 从归一化分数序列的局部极值定位切口 |
| `entities/filters/pagination.go` | `Pagination` / `ExtractPaginationFromArgs` | autocut 参数的解析与承载 |
| `usecases/traverser/explorer.go` | `GetClass` / `groupSearchResults` | 非 hybrid 路径的 Autocut 与分组入口 |
| `usecases/traverser/hybrid/searcher.go` | `HybridCombiner` / `performAutocut` | hybrid 融合后按 Score 截断 |
| `usecases/traverser/hybrid_group_by.go` | `groupSearchResults` / `extractGroupByValues` | 按属性折叠成组与组值抽取 |
| `adapters/repos/db/group_merger.go` | `groupMerger` / `Do` | 跨分片同组归并 |

## 参考

- [Weaviate 文档：autocut](https://docs.weaviate.io/weaviate/search/autocut)：用户视角的自动截断说明。
- [Weaviate 文档：groupBy](https://docs.weaviate.io/weaviate/search/grouping)：分组查询的参数与返回结构。
- [Weaviate 源码：entities/autocut](https://github.com/weaviate/weaviate/tree/main/entities/autocut)：Autocut 算法的权威实现。

## 与主核 / AI 的关系

Autocut 与 GroupBy 是"结果后处理"这一整类能力的代表：它们不改索引、不重排序，只在返回前按分布或维度裁剪。对 AI 工程有三条可迁移经验。其一，**让返回条数随分布走**——LLM 检索增强时固定 top-k 常把无关尾部塞进上下文，autocut 用分数断层自动定边界，能减少噪声 token；但要注意它不保证条数，上层要做长度兜底。其二，**"每组最优"需要全局归并**——分片各做一遍分组再合并，才能保证代表是全局最优；主核做任何分布式 top-k/分组时都得补这一层归并，否则"每组一条"只是片内视角。其三，**后处理也有顺序依赖**——autocut 必须在多样性选择之前跑，因为后者会打乱相关性单调性；agent 在组合多个后处理算子时，要显式声明"谁依赖单调序列"，否则看似合理的算子顺序会静默产出无意义结果。
