---
project: weaviate
feature: reference-depth-planning
title: 引用展开查询：深度限制与逐层路径规划
page_type: feature
schema_version: 2
refs:
  - path: usecases/traverser/traverser_get.go
    symbols: [GetClass, probeForRefDepthLimit, determineDepth]
  - path: usecases/config/environment.go
    symbols: [QueryCrossReferenceDepthLimit, DefaultQueryCrossReferenceDepthLimit]
  - path: adapters/handlers/rest/search/request.go
    symbols: [refDepth, checkRefDepth]
  - path: adapters/repos/db/search.go
    symbols: [ResolveReferences]
  - path: adapters/repos/db/refcache/cacher.go
    symbols: [Cacher, Build, findJobsFromResponse, dedupJobList, fetchJobs, parseAndStore, storeResults, addJob]
  - path: adapters/repos/db/refcache/resolver.go
    symbols: [Resolver, Do, parseObjects, parseSchema, parseRefs, resolveRef]
  - path: entities/search/select_property.go
    symbols: [SelectProperties, SelectProperty, RefProperties, SelectPropertiesIndex]
---

# 引用展开查询：深度限制与逐层路径规划

## 先讲个场景

你在搭一个论文知识库：Article 对象通过 author 引用 Author，Author 又通过 affiliation 引用 Institution，Institution 再通过 parent 引用上级机构。你想一次查询把整条链展开出来，于是写下嵌套的 _additional / returnProperties，让每层都带上子层的引用属性。你对引擎的期待是「一次请求把整条链拉回来」，但真实发生的事要复杂得多。

第一道关卡在请求入口：`QUERY_CROSS_REFERENCE_DEPTH_LIMIT` 默认限制为 5，超过就直接在 traverser 层报错，连索引都不碰。第二道关卡在展开过程：引擎不是在查询时对每个对象逐个发请求，而是**按层批量**——先把第一层所有对象需要的引用收集成一个去重任务表，用一次 `MultiGet` 把它们全捞回来，再在这批结果里找第二层的引用，重复这个过程。第三道关卡在回填：`Resolver` 拿着缓存里的对象，沿 `SelectProperties` 描述的形状逐层把 beacon 替换成真实对象，任何一层找不到目标就静默跳过——这是设计而不是 bug，因为多态引用无法在解析期确定该查哪个类。

这三个关卡合起来解释了一个常见困惑：为什么嵌套引用「越深越慢、而且请求数按层增长而不是按对象数增长」；为什么改一个 `depth` 参数就能挡住一类指数爆炸；为什么同一对象在多个路径上出现时只加载一次。这一页就把这条链路从 `probeForRefDepthLimit` 一路拆到 `Resolver.resolveRef`，把深度判定、逐层批量、缓存复用与静默跳过的边界讲清楚。

## 一句话职责

`Traverser.GetClass` 在查询前用 `probeForRefDepthLimit` 递归计算 `SelectProperties` 的引用嵌套深度，超过 `QUERY_CROSS_REFERENCE_DEPTH_LIMIT` 就拒绝；`DB.ResolveReferences` 为本次请求建一个 `refcache.Cacher`，`Cacher.Build` 用 `findJobsFromResponse` 收集当前层的引用任务、`dedupJobList` 去重后 `fetchJobs` 一次 `MultiGet` 批量加载，再在 `parseAndStore` 里递归进入下一层；`Resolver.Do` 最后沿同一棵 `SelectProperties` 把缓存里的对象回填成嵌套结构。

## 机制是什么

### 深度限制挡的是「请求形状爆炸」

嵌套引用的危险不在单条链有多长，而在**分叉**：一个对象的 `author` 引用可能指向三个作者，每个作者又有五个合作者，每个合作者再引用十篇论文——展开层数一多，需要读取的对象数按层乘积增长。深度限制是一个与分叉无关的守恒量：无论每层多少对象，`determineDepth` 只看引用链的**最大层数**，一旦超过配置上限就整条请求拒绝。

`Traverser.GetClass` 在限流、指标、鉴权之后、真正调 `explorer.GetClass` 之前调 `probeForRefDepthLimit`。它先 `ratelimiter.Dec()` 之前的位置保证被拒请求也计入限流——源码里 `defer t.ratelimiter.Dec()` 在更早处注册。深度检查用的是配置 `t.config.Config.QueryCrossReferenceDepthLimit`，默认值 `DefaultQueryCrossReferenceDepthLimit = 5`。

### 深度计算是递归取最大分支

`probeForRefDepthLimit` 内部定义闭包 `determineDepth(props, currDepth)`：若 `props` 为空或 `currDepth > depthLimit` 返回 0；否则 `currDepth++`，遍历每个 `SelectProperty` 的每个 `Refs`，对每个 `refTarget.RefProperties` 递归，取所有分支的最大值 `maxDepth`，最后返回 `maxDepth + 1`。顶层以 `determineDepth(props, 0)` 起步，结果超过 `depthLimit` 就返回带配置名的错误。

这个算法有两个细节值得记：其一，它在 `currDepth > depthLimit` 时就返回 0，是一种**提前剪枝**——已经超深的分支不需要把整棵子树走完；其二，取的是 `max` 而不是求和，意味着一个「宽而浅」的请求（第一层 100 个引用、每层都不深）不会被这条规则拦下，深度限制只控制「纵深」。宽度的代价由下一层的批量加载与去重来控制。

REST 层还有一道自己的护栏：`Handler.checkRefDepth` 用 `refDepth` 做同样的递归，若深度超过 `h.crossRefDepthLimit` 就返回 400 错误 `nesting exceeds QUERY_CROSS_REFERENCE_DEPTH_LIMIT`。注释解释它存在的理由：traverser 自己的探针是无类型的，错误会以 500 暴露，所以在 HTTP 解析层先用有类型的 APIError 挡掉。源码注释明说 `refDepth` 与 traverser 的 `probeForRefDepthLimit` 是镜像逻辑，两处错误文案都带同一个配置名。

<figure class="wiki-viz" data-viz="weaviate-ref-depth-flow" data-kind="flow-chart" data-title="达到深度上限停展开的分叉判定：entrance 与递归两层护栏"></figure>

### 逐层批量：每层一次 MultiGet

`DB.ResolveReferences` 是展开入口。它先记日志与计时；`addl.NoProps` 为真时直接返回——没有属性就没有引用，连 cacher 都不建。有 `groupBy` 时建 `NewResolverWithGroup` 并把 group 的属性索引传进去，否则建普通 `NewResolver`。两条路都用 `NewCacher(db, db.logger, tenant)` 为本次请求建一个全新缓存。

`Resolver.Do` 先 `cacher.Build` 再 `parseObjects`。Build 的核心是 `findJobsFromResponse`：它遍历当前结果，对每个对象把 schema map 与属性索引交给 `parseSchemaMap`，解析出引用并 `addJob`。`addJob` 用 `jobIdx[multi.Identifier]` 记录每个标识符在 `jobs` 里的**首次位置**，重复引用不会新建任务。接着 `dedupJobList` 把未完成且重复的标识符去掉，同时把已经 `complete` 的任务也放进 `found` 集合——注释点明这是为了处理循环引用：已经查过的目标不再重复查。

`fetchJobs` 把任务表转成 `[]multi.Identifier`，一次 `c.repo.MultiGet(ctx, query, c.additional, c.tenant)` 把整层对象捞回来。`parseAndStore` 先 `markAllJobsAsDone` 让当前层全部标记完成（这是递归的退出条件），然后对结果递归调 `Build`，若递归又发现新引用就进入下一层，否则退出；最后 `storeResults` 把本层对象按 `{ID, ClassName}` 存进缓存 `store`。

这套设计把「N 个对象 × M 个引用」的读取压缩成「每层 1 次 MultiGet」。请求数只随深度增长，不随对象数增长——这是为什么深度是比宽度更值得限制的量。

<figure class="wiki-viz" data-viz="weaviate-ref-depth-layers" data-kind="layer-graph" data-title="嵌套展开逐层加载：第一层展开近邻，第二层再展开其引用"></figure>

### 缓存是请求级的，不是全局的

`Cacher` 的 `store map[multi.Identifier]search.Result` 与 `jobs`、`jobIdx` 都是实例字段，随 `NewCacher` 为每次 `ResolveReferences` 新建。请求结束，缓存随之丢弃——它不做跨请求复用，也不会因为上一个请求查过某对象就跳过本次加载。这解释了为什么路径规划里的「去重」只发生在单次请求内部：去重防的是同一请求里同一对象通过多条引用路径被重复加载，不是全局的对象缓存。

`Resolver.resolveRef` 从 beacon 解析出 `{TargetID, ClassName}` 后调 `r.cacher.Get(si)`。命中就用缓存结果，把它的 schema 交给 `parseSchema` 递归展开子层引用，并按 `additionalProperties` 补上 `vector`、`vectors`、`creationTimeUnix`、`lastUpdateTimeUnix`。未命中就返回 `nil, nil`——静默跳过。

### 静默跳过不是缺陷，是多态的必然

`resolveRef` 未命中时的长注释解释了原因：多态引用无法在解析期确定 ID 指向哪个类。比如查询写的是 `Article { published { ... on Magazine { name } ... on Journal { name } } }`，引擎不知道某个 ID 是 `Magazine` 还是 `Journal`，只好两个类都试，于是必然产生一些空结果。如果解析期报错，这些正常的空试就会变成假错误。注释同时承认这个设计的风险：必须靠自动化与探索性测试保证「不该跳过的没有被跳过」，因为用户永远不会看到一个静默丢失结果的报错。

<figure class="wiki-viz" data-viz="weaviate-ref-depth-cache" data-kind="collection-state" data-title="展开过程中的请求级缓存状态：同一对象只加载一次，后续从缓存取"></figure>

### 边界：深度限制与逐层加载的分工

两道机制解决的是两类不同的问题。深度限制是**请求形状**的护栏，作用在查询真正执行之前，挡的是纵深过大导致的递归与分叉爆炸；逐层批量是**执行效率**的机制，作用在查询执行中，把宽度压缩成每层一次批量读。前者失败就整条拒绝，后者只影响快慢。理解这个分工，就不会误以为「调大 depth limit 能让展开更快」——它只会让更深的请求被允许，每层该发的 MultiGet 一次都不会少。

## 数据结构长什么样

### SelectProperties：展开形状的声明树

`SelectProperties` 是 `[]SelectProperty`，每个 `SelectProperty` 带一个 `Name`、`Refs []*SelectProperty` 与附加属性开关。它的 `Indexed()` 方法返回一个 `SelectPropertiesIndex`，提供按名字查找的 `Find(name)`。`Resolver.parseSchema` 遍历 schema map，对每个值判断是否为 `models.MultipleRef`，再用 `idx.Find(propName)` 找到对应的 `SelectProperty`——只有用户声明了的属性才会被展开，其余原样保留。

`parseRefs` 对每个 `selectPropRef`（即 `... on SomeClass` 的一个分支）取 `RefProperties.Indexed()` 与 `AdditionalProperties`，然后调 `resolveRefs` 按类展开。同一个引用属性可以有多个类分支，结果会 append 到一起——这就是多态引用「两个类都试」的实现位置。

### multi.Identifier：缓存与任务的联合主键

`Cacher` 的 `jobIdx` 与 `store` 都以 `multi.Identifier{ID, ClassName}` 为键。光有 ID 不够，因为同一个 UUID 在不同类里可能指向不同对象；光有类名也不够。这个二元组贯穿任务收集、去重、批量查询、缓存存储与解析回填五个环节，是引用展开路径规划的「地址」。

`addJob` 在 `jobIdx` 里只记录首次位置，但每次仍会 append 一条 `cacherJob{si, props, false}`。`dedupJobList` 之后才把重复项真正去掉并 `reindexJobs`。这种「先追加后去重」的写法让 `findJobsFromResponse` 无需在遍历时维护全局集合，代价是列表里短期存在重复项。

### cacherJob 的三个字段

```go
type cacherJob struct {
    si       multi.Identifier
    props    search.SelectProperties
    complete bool
}
```

`props` 保存的是当前任务对应的子层属性形状。`ReplaceInitialPropertiesWithSpecific` 在嵌套层用 job 的历史路径从原始 `SelectProperties` 里找出对应的子路径——注释解释：根层所有对象共享同一份属性，可以直接 indexed；嵌套层必须先识别当前遍历路径在属性图里的位置，所以把原始 SelectProps 连同 job 一起缓存。`complete` 是递归退出条件：`markAllJobsAsDone` 把当前层全置真，`incompleteJobs` 只返回未完成的任务，若为空则 `fetchJobs` 直接跳过。三个字段各自承担一块职责：`si` 回答「去哪取」，是缓存与任务共用的联合主键；`props` 回答「取回来后按什么形状继续展开」，决定下一层要解析哪些子属性；`complete` 回答「这一层是否处理完」，驱动递归收敛。`cacherJob` 因此不仅是任务描述，也是递归状态机的最小单元。

### SelectPropertiesIndex 与嵌套路径

`properties.Indexed()` 与 `refTarget.RefProperties.Indexed()` 分别建立根层与每层的名字索引。`findJobsFromResponse` 在根层用 `rootIdx := properties.Indexed()` 一次建好；嵌套层若传入的 `properties == nil`（递归调用时确实如此），就用 `ReplaceInitialPropertiesWithSpecific(obj, properties)` 从 job 历史还原该对象的属性子路径，再 `Indexed()`。这个机制让递归的每一层都能用「按名字查找」的同一套代码，而不需要把整棵属性树一路传下去。

## 怎么实现的

### 第一步：入口的深度探测

`Traverser.GetClass` 在 `ratelimiter.Dec()` 与指标 defer 注册之后，先调 `probeForRefDepthLimit(params.Properties)`。若返回错误就直接返回，不进入 `validateFilters`、鉴权或 `explorer.GetClass`。注意 `validateFilters` 的注释：过滤器里也可能含引用，需要鉴权，所以它排在深度探测之后——先拒绝畸形形状，再做可能昂贵的过滤校验。

`probeForRefDepthLimit` 定义递归闭包，`determineDepth(props, currDepth)` 在 `len(props)==0 || currDepth > depthLimit` 时返回 0，否则 `currDepth++`，对每个 prop 的每个 refTarget 递归 `determineDepth(refTarget.RefProperties, currDepth)` 取最大值，返回 `maxDepth+1`。顶层从 0 开始，超过 `depthLimit` 就错误。REST 层 `checkRefDepth` 用 `refDepth` 做镜像检查，在 HTTP 解析层先以 400 拒绝——因为 traverser 的探针无类型，错误会以 500 暴露。

### 第二步：建Resolver与请求级Cacher

`DB.ResolveReferences` 先看 `addl.NoProps`：为真说明调用方只要对象不要属性，引用也无从谈起，直接返回原结果。否则按 `groupBy` 是否为 nil 选 `NewResolverWithGroup` 或 `NewResolver`，两者都包一个 `NewCacher(db, db.logger, tenant)`。group 版本额外保存 `groupBy.Properties.Indexed()`，让 group hit 里的引用也按同一形状解析。

`Resolver.Do` 只有两步：`cacher.Build(ctx, objects, properties, additional, r.groupByIdx)` 构建缓存，然后 `parseObjects(objects, properties, additional)` 回填。`parseObjects` 对结果切片逐项调 `parseObject`，后者把 schema map 交给 `parseSchema`，若有 group 附加属性再单独解析 group hits。

### 第三步：findJobsFromResponse 收集当前层引用

`Build` 先 `c.additional = additional`、`c.groupByIdx = groupByIdx`，再 `findJobsFromResponse(objects, properties)`。后者对每个对象：若 `obj.Schema == nil` 就跳过；否则断言 `schemaMap` 是 `map[string]interface{}`，调 `parseSchemaMap(schemaMap, idx)` 找引用；若有 group 索引再 `parseAdditionalGroup` 处理 group hits。

`idx` 的选择是关键：根层用传入的 `properties.Indexed()`，嵌套层（递归时 `properties == nil`）用 `ReplaceInitialPropertiesWithSpecific` 从 job 历史还原。这样每层都能用统一的 `idx.Find(propName)` 判断「用户要不要展开这个引用」，未声明的直接跳过。

### 第四步：去重与一次批量加载

`Build` 随后 `dedupJobList()` 再 `fetchJobs(ctx)`。`dedupJobList` 把 `completeJobs()` 与 `incompleteJobs()` 分开，用 `found` 集合先收已完成任务的标识符（防循环引用），再对未完成任务去重，`c.jobs = append(c.completeJobs(), deduped[:n]...)` 并 `reindexJobs()`。这解释了为什么「同一对象只加载一次」：第二次遇到同一 `{ID, ClassName}` 时它已在 `found` 里，会被跳过。

`fetchJobs` 取 `incompleteJobs()`，`jobListToMultiGetQuery` 转成标识符列表，一次 `MultiGet` 把整层对象捞回。然后 `parseAndStore` 接手。

### 第五步：parseAndStore 的递归推进

`parseAndStore` 三步：先 `markAllJobsAsDone()` 把当前层任务全置完成——注释明确说这是递归的退出条件，下一层 `Build` 若不再产生新 job，`fetchJobs` 就会因 `incompleteJobs` 为空而跳过；再 `c.Build(ctx, removeEmptyResults(res), nil, c.additional, nil)` 递归进入下一层；最后 `storeResults(res)` 把本层结果按 `{ID, ClassName}` 存入 `store`。

`removeEmptyResults` 滤掉 `obj.ID == ""` 的结果——批量查询可能返回空槽位，这些不该进入下一层任务收集。递归的终止不需要显式的深度计数：它靠「没有新引用就停」自然收敛，而循环引用靠 `dedupJobList` 里已完成任务不重复查来截断。深度限制在更外层（traverser）已经把请求形状限住，两层机制在这里形成闭环。

### 第六步：Resolver 回填与静默跳过

`parseSchema` 遍历 schema map，对每个 `models.MultipleRef` 值用 `idx.Find(propName)` 找属性声明，调 `parseRefs` 得到 `[]interface{}` 写回 schema。`parseRefs` 对每个类分支建 `innerIdx := selectPropRef.RefProperties.Indexed()`，调 `resolveRefs` 按类展开并 append 所有分支结果。

`resolveRef` 解析 beacon 得 `{TargetID, ClassName}`，`cacher.Get(si)` 未命中就返回 `nil, nil`——多态引用下这是预期的空试，源码长注释说明必须靠测试保证不误跳。命中则把结果 schema 交给 `parseSchema(schema, innerIdx)` 递归展开子层，并按 `additionalProperties` 补向量、时间戳等字段，组装成 `search.LocalRef{Class, Fields}` 返回。

### 第七步：group 查询的同一路径

`NewResolverWithGroup` 保存 `groupByIdx`；`parseObject` 在解析完主 schema 后，若 `withGroup` 为真，再对 `object.AdditionalProperties["group"]` 里的每个 `Group.Hit` 调 `parseSchema(hit, r.groupByIdx)`。Cacher 侧的 `parseAdditionalGroup` 在 `findJobsFromResponse` 阶段也对 group hits 做同样的引用收集。两条线共享同一套 `SelectPropertiesIndex` 索引机制，保证 group 结果里的引用与主体结果一样按层批量加载、一样去重。

## 一次操作里数据怎么变

一次 Article → Author → Institution 两层展开、根结果有两篇文章的场景：

1. **入口**：`GetClass` 算 `determineDepth(props, 0)` 得 2，小于默认上限 5，放行。`DB.ResolveReferences` 建空 `Cacher{store:{}, jobs:[], jobIdx:{}}`，`Resolver.Do` 开始。
2. **第一层收集**：`findJobsFromResponse` 对两篇文章各解析出 `author` 引用，比如文章 A 指向作者 X、文章 B 指向作者 X 与 Y。三个 `addJob` 调用让 `jobs` 有四项，`jobIdx` 里 X 的首次位置是 0。
3. **去重与批量**：`dedupJobList` 把两个 X 任务合成一个，`jobs` 剩三项（X、Y、Z 或 X、Y）。`fetchJobs` 一次 `MultiGet([X, Y], ...)` 把两位作者捞回。
4. **递归第二层**：`markAllJobsAsDone` 把三个任务置完成；`Build(authors, nil, ...)` 对作者结果用 `ReplaceInitialPropertiesWithSpecific` 还原 `affiliation` 子属性，收集到 Institution 任务，去重后第二次 `MultiGet` 捞回机构。再次递归发现机构没有要展开的引用，`incompleteJobs` 为空，`fetchJobs` 跳过，递归收敛。
5. **回填**：`storeResults` 此时缓存里按 `{ID, ClassName}` 存着作者与机构。`Resolver.parseObjects` 把文章的 `author` beacon 换成作者对象，作者对象里的 `affiliation` beacon 再换成机构对象——两步都从缓存取，没有额外 IO。
6. **返回**：客户端拿到嵌套展开的完整对象树，整个过程只有两次 `MultiGet`（每层一次），而不是「对象数 × 引用数」次。

### 请求数与深度的关系

上表最有价值的观察是第 6 步：请求数等于**有引用的层数**，不是对象数。把根结果从 2 篇变成 200 篇，只要它们引用的作者仍是 X、Y 两个，第一层 `MultiGet` 的查询列表经去重后还是两项——这正是 `dedupJobList` 的价值。反过来，多一层引用就多一次 `MultiGet`，无论那层只有一个对象还是一千个。深度限制之所以能防爆炸，正是因为它卡住了这个线性增长的系数。

### 缓存的生命周期

`store` 在 `ResolveReferences` 结束时随 Cacher 一起丢弃。下一次查询即便引用同一批作者，也会重新 `MultiGet`。这不是浪费：缓存的正确性依赖「本次请求内对象状态一致」，跨请求复用需要处理对象更新与删除，代价远高于一次批量读。请求级缓存让「去重」与「一致性」同时成立——同一次查询里同一对象只加载一次，不同查询之间互不影响。

## 关键取舍

### 取舍一：深度限制而不是 fan-out 上限

限制纵深比限制每层宽度简单得多：`determineDepth` 只看 `SelectProperties` 的结构，不需要知道数据分布。宽度爆炸由 `dedupJobList` 与批量加载消化——同一对象多条路径只查一次，N 个对象收敛成一次 `MultiGet`。用「结构护栏 + 执行期去重」代替「运行时计数熔断」，代价是宽而深的合法查询可能被深度规则误拒，而宽而浅的请求即便读上千对象也不会被拦。

### 取舍二：按层批量而不是逐对象递归

逐对象展开实现简单但请求数随对象数增长，深引用下延迟不可控。按层批量把请求数压到深度级别，代价是需要一套 job 收集、去重、递归终止的复杂机制，以及只在请求级有效的缓存。这套机制的正确性依赖 `markAllJobsAsDone` 与 `incompleteJobs` 的配对——用「标记完成」代替显式的层数计数，让递归靠「没有新任务」自然停止。

### 取舍三：静默跳过而不是报错

多态引用在解析期无法确定目标类，报错会让正常的空试变成假错误。静默跳过让多态查询可用，代价是「引用目标真的丢了」与「多态空试」在结果里无法区分，只能靠测试保证不过度跳过。这是把一类错误从「运行时可见」换成「数据层静默」的取舍，注释里明确承认需要靠测试兜底。

### 取舍四：请求级缓存而不是全局缓存

全局缓存能省掉跨请求的 `MultiGet`，但对象随时可能更新或删除，缓存失效与一致性成本很高。请求级缓存只在一次查询内复用，天然与查询快照一致，代价是每次查询都要重新加载。对引用展开这种「一次查询内同一对象被多条路径引用」的场景，请求级去重已经能拿到大部分收益。

## 边界与常见误解

**误解一：以为嵌套引用展开是一次请求一次 RPC 完成的。** 实际按层推进：每层一次 `MultiGet`，请求数随引用深度增长，与对象数无关。

**误解二：以为 `QUERY_CROSS_REFERENCE_DEPTH_LIMIT` 限制的是每层引用数量。** 它限制的是引用链的最大纵深。`determineDepth` 取各分支的最大值，宽而浅的请求不会被它拦下。

**误解三：以为同一对象在多路径出现时会被加载多次。** `dedupJobList` 用 `multi.Identifier` 去重，同一 `{ID, ClassName}` 在单次请求内只发一次查询；已完成任务也不重复查，这同时截断循环引用。

**误解四：以为 `cacher.store` 是全局缓存。** 它由每次 `ResolveReferences` 的 `NewCacher` 新建，请求结束即丢弃，不做跨请求复用。

**误解五：以为引用目标找不到时会报错。** `Resolver.resolveRef` 缓存未命中返回 `nil, nil`，静默跳过。这是多态引用「两个类都试」的必然结果，源码注释明确说明靠测试保证不误跳。

**误解六：以为深度检查只发生在 traverser 层。** REST 的 `checkRefDepth` 有镜像的 `refDepth` 检查，在 HTTP 解析层先挡，两道关卡分别守解析与业务执行。

**误解七：以为 `NoProps` 只是不返回属性，引用还是会展开。** `ResolveReferences` 在 `addl.NoProps` 为真时直接返回原结果，连 cacher 都不建——没有属性就没有引用可解析。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `usecases/traverser/traverser_get.go` | `GetClass` / `probeForRefDepthLimit` | 查询前递归算引用深度，超限即拒 |
| `usecases/config/environment.go` | `QueryCrossReferenceDepthLimit` | 深度上限配置，默认 5 |
| `adapters/handlers/rest/search/request.go` | `refDepth` | REST 层镜像深度检查 |
| `adapters/repos/db/search.go` | `ResolveReferences` | 展开入口，建请求级 Cacher |
| `adapters/repos/db/refcache/cacher.go` | `Build` / `findJobsFromResponse` | 逐层收集引用任务 |
| `adapters/repos/db/refcache/cacher.go` | `dedupJobList` / `fetchJobs` | 去重后一次 MultiGet 批量加载 |
| `adapters/repos/db/refcache/cacher.go` | `parseAndStore` / `storeResults` | 递归推进与缓存存储 |
| `adapters/repos/db/refcache/resolver.go` | `Do` / `parseSchema` / `resolveRef` | 沿 SelectProperties 回填，未命中静默跳过 |
| `entities/search/select_property.go` | `SelectProperties` / `RefProperties` | 展开形状声明树与按名索引 |

## 参考

- [Weaviate 官方仓库：refcache 实现](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/refcache)：`Cacher` 与 `Resolver` 的逐层批量加载源码。
- [Weaviate 文档：跨引用与多态查询](https://docs.weaviate.io/weaviate/manage-references/cross-references)：引用展开与 `... on` 类分支的查询语法。
- [Weaviate 配置文档：QUERY_CROSS_REFERENCE_DEPTH_LIMIT](https://docs.weaviate.io/weaviate/configuration/env-vars)：引用深度限制环境变量的默认值与行为。

## 与主核 / AI 的关系

主核 `engine/db/` 的引用解析同样要处理深度与去重，但用显式计划节点表达，而 Weaviate 用 `SelectProperties` 树加请求级 cacher。对照这一页，五条工程启示：

1. **纵深护栏与宽度优化要分开。** 深度限制挡的是请求形状爆炸，批量去重管的是执行效率。把两者混成一个参数会让调优失去方向——限深不会让查询变快，只让它被允许或拒绝。
2. **按层批量把请求数与基数解耦。** 「每层一次批量读」让请求数随深度而非对象数增长，这是深引用场景延迟可控的关键。给 agent 设计遍历时，应优先把 N 次单点查询合并成一次批量。
3. **去重键要包含类型维度。** `{ID, ClassName}` 而非单纯 ID 作为缓存键，避免多态场景下同名 ID 跨类混淆。地址空间的粒度要与解析语义对齐。
4. **递归终止可以由状态而非计数驱动。** `markAllJobsAsDone` + `incompleteJobs` 让递归靠「无新任务」自然停止，循环引用靠已完成任务截断。这比显式层数计数更贴合「没有更多要查的」这一真实终止条件。
5. **静默跳过要把风险显式化。** 多态引用的空试必须静默，但这让真实丢失不可见。源码靠测试兜底——任何采用同样策略的系统都应配套覆盖性测试，否则「跳过」会变成静默的数据丢失。
