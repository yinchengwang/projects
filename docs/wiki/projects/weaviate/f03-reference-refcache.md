---
project: weaviate
feature: reference-refcache
title: 引用与跨对象链接：refcache 与反向引用
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/refcache/cacher.go
    symbols: [Cacher, Build, findJobsFromResponse, parseSchemaMap, dedupJobList, fetchJobs, parseAndStore, storeResults, Get]
  - path: adapters/repos/db/refcache/resolver.go
    symbols: [Resolver, Do, parseObjects, parseSchema, parseRefs, resolveRef]
  - path: adapters/repos/db/search.go
    symbols: [ResolveReferences, Search, VectorSearch]
  - path: adapters/repos/db/inverted/searcher_ref_filter.go
    symbols: [refFilterExtractor, ClassSearcher, fetchIDs, resultsToPropValuePairs, chainedIDsToPropValuePair, idsToPropValuePairs]
  - path: adapters/repos/db/inverted/objects.go
    symbols: [extendPropertiesWithReference, analyzeRefPropCount, analyzeRefProp]
  - path: usecases/objects/references_add.go
    symbols: [AddObjectReference, AddReferenceInput, validate]
---

# 引用与跨对象链接：refcache 与反向引用

## 先讲个场景

你在 GraphQL 里写一句 `Article { title, hasCategory { ... on Category { name } } }`，然后对该集合发一次查询。你以为数据库会为每篇文章单独发一次请求去取它的分类对象——如果结果有 100 篇、每篇 3 个分类，那就是 100 到 300 次读。实际上整条请求只往存储层发**每层一次** `MultiGet`：第一层把 100 篇文章的引用 beacon 收集成一张去重的任务表，一次批量取回所有分类；如果分类对象自己还有引用且查询里也声明了，第二层再来一次。层数由查询的嵌套深度决定，与对象数无关。

接着你换个方向查：找出所有"被标记为某个热门分类"的文章。这次没有从文章出发的正向边可走——你手里只有目标分类的 ID。引擎先在 `Category` 类上按属性过滤找到命中分类的 ID 列表，再把这些 ID 拼成 beacon 值，回过来在 `Article.hasCategory` 的倒排桶里查"引用值等于这些 beacon 的文章"。这就是所谓的**反向引用**：它不是一条存下来的反向边，而是一次两跳查询。

这里有三个容易被低估的问题。第一，展开缓存是**按请求生命周期**存在的，`Cacher` 里的 `store` 映射请求结束就丢，它不是跨请求的缓存。第二，目标对象被删掉时，`resolveRef` 从缓存里 `Get` 不到就返回 `nil`，上层把这条引用从结果里悄悄丢掉——整条查询照样成功。第三，引用写进去时校验的是"目标对象存在"，但目标后来被删了不会回头清引用，所以悬空引用是常态而不是异常。这一页就把正向展开、批量去重、反向过滤与悬空容错四条链路拆开。

## 一句话职责

一次查询里的引用展开由 `DB.ResolveReferences` 交给 `refcache.Resolver`：`Cacher.Build` 逐层扫描结果里的 `models.MultipleRef`，把未解析的 beacon 去重成 `cacherJob`，按层一次 `MultiGet` 取回并存进 `store`；`Resolver.parseObjects` 再从 `store` 把结果填回 `search.LocalRef`。反向方向由 `inverted.Searcher` 的 `refFilterExtractor` 负责：先对目标类做一次嵌套搜索拿到命中 ID，再用这些 ID 构造 beacon 值的 `propValuePair`，在来源类的引用倒排桶里完成匹配。

## 机制是什么

### 引用在磁盘上是什么

引用属性在对象里的类型是 `models.MultipleRef`，每个 `SingleRef` 携带一个 `Beacon` URI，形如 `weaviate://localhost/Category/<uuid>`。`crossref.Parse` 把它拆成 `Class` 与 `TargetID`。写对象时 `usecases/objects/validation` 的 `cRef` 要求它必须是数组、每个元素必须是 map、`beacon` 必须是字符串，然后 `ValidateExistence` 调 `vectorRepo.Exists` 确认目标真的存在——**引用完整性是在写入前校验的，不是写入后补的**。

落盘时，`inverted/objects.go` 的 `extendPropertiesWithReference` 把引用属性切成两条 `Property`：一条由 `analyzeRefPropCount` 产出"引用数量"，一条由 `analyzeRefProp` 产出每个 beacon 字符串（`Analyzer.Ref` 直接把 `ref.Beacon` 的字节当 `Countable.Data`）。所以引用的倒排桶里存的是 **beacon 字符串**，不是目标 docID；`MetaCount` 桶里存的是引用条数。这一点决定了反向过滤的实现方式：要先拿到目标 beacon，才能在来源侧的桶里查到。

<figure class="wiki-viz" data-viz="weaviate-ref-bidirectional" data-kind="graph-relate" data-title="引用正向边与反向过滤的双通道：一边存 beacon 字符串，一边靠目标类搜索回拼 beacon 值"></figure>

### 正向展开：Cacher 的四步递归

`Cacher.Build` 做四件事，顺序不能换：

1. `c.additional = additional`、`c.groupByIdx = groupByIdx`，然后 `findJobsFromResponse(objects, properties)` 遍历这批结果，从 `Schema` map 里找 `models.MultipleRef` 类型的值。
2. `dedupJobList()` 把同一个 `multi.Identifier{ID, ClassName}` 的重复任务合成一个。
3. `fetchJobs(ctx)` 把未完成任务转成 `[]multi.Identifier`，调 `repo.MultiGet` 一次批量取回。
4. `parseAndStore(ctx, res)` 把结果存进 `store`，并检查取回的对象里是否还有需要展开的引用，有的话再递归一轮。

递归的退出条件是"没有未完成任务"：`parseAndStore` 先 `markAllJobsAsDone()`，再 `Build(ctx, removeEmptyResults(res), nil, ...)` 递归，若递归没造出新任务，`fetchJobs` 就走到 `logSkipFetchJobs` 直接返回。源码注释把这个设计的目的写得很清楚：**每层只有一次 MultiGet，不管这一层有多少个引用**。

### 去重为什么算一次真正的优化

`dedupJobList` 分两段：先把已完成任务（`completeJobs`）全放进 `found` 集合——注释说这处理的是循环引用，已经拿过的对象不再取；再遍历未完成任务，第一次出现的保留、后续同 `(ID, ClassName)` 的丢掉。最后把 `completeJobs()` 与去重后的 `deduped` 拼回 `c.jobs` 并 `reindexJobs()` 重建 `jobIdx`。

`findJobsFromResponse` 里还有一个容易漏的细节：`SelectProperties` 只在根层是全局的。嵌套层要调 `ReplaceInitialPropertiesWithSpecific(obj, properties)`，按当前对象的 `(ID, ClassName)` 找回当初挂在这个 job 上的 `props`，再取 `Indexed()` 索引。否则同一个 `Magazine` 对象在不同路径上被要求展开不同字段时会用错选择集。

### Resolver 把结果填回去

`Resolver.Do` 先 `cacher.Build`，再 `parseObjects` 逐个对象处理。`parseSchema` 只认 `models.MultipleRef` 的值，`idx.Find(propName)` 找不到就跳过（用户没要这个字段）。`parseRefs` 对每个 `selectPropRef` 调 `resolveRefs`，后者逐个 `SingleRef` 调 `resolveRef`。

`resolveRef` 是关键：`crossref.Parse(item.Beacon.String())` 得到目标 ID，构造 `multi.Identifier{ID: TargetID, ClassName: desiredClass}`，然后 `cacher.Get(si)`。**取不到就 `return nil, nil`**，源码注释列了两种正当理由：目标可能已被删；或者查询里对同一 ID 尝试了多个类（`... on Magazine` 与 `... on Journal`），必然有一些类不匹配。上层 `resolveRefs` 看到 `resolved == nil` 就 `continue`。所以"引用目标消失"不是错误路径，而是被设计成静默跳过。

<figure class="wiki-viz" data-viz="weaviate-refcache-levels" data-kind="cache-hierarchy" data-title="refcache 的按层批量取回：每层一次 MultiGet，缓存只活到请求结束"></figure>

### 反向引用：两跳而不是反向边

`inverted.Searcher.extractReferenceFilter` 把跨引用过滤交给 `refFilterExtractor`。它的 `Do` 分三步：`validate()` 检查路径段数为奇数；`fetchIDs(ctx)` 用 `paramsForNestedRequest()` 构造一个对**目标类**的 `dto.GetParams`，调 `classSearcher.Search`，把命中的 `(ClassName, ID)` 收集成 `[]classUUIDPair`；`resultsToPropValuePairs(ids)` 把这些 ID 转成来源类引用属性上的过滤值。

`resultsToPropValuePairs` 按命中数分三路：0 个调 `emptyPropValuePair`（`value = nil` 的 Equal 条件）；1 个调 `backwardCompatibleIDToPropValuePair`；多个调 `chainedIDsToPropValuePair`，用 `filters.OperatorOr` 把所有候选链起来。`idsToPropValuePairs` 为每个 ID 造**两个** propValuePair：一个用 `bb.ClassAndID(shortClass, id)` 的新格式 beacon，一个用 `bb.LegacyIDOnly(id)` 的旧格式 beacon——这是为了兼容老数据里不带类名前缀的 beacon 格式。

`paramsForNestedRequest` 里两个字段值得记：`Pagination.Limit` 用 `r.limit`（来自 `QUERY_NESTED_CROSS_REFERENCE_LIMIT`），`AdditionalProperties.ReferenceQuery = true`、`IsRefOrigin = true` 标记这是子查询，避免它再走根查询的结果数上限检查。`fetchIDs` 之后还有一道告警：命中数超过 `classSearcher.GetQueryMaximumResults()` 时打 Warn，因为拼接的 OR 链会很长。

**所以"反向引用"在源码里没有任何反向边结构**：它是"先搜目标、再拿目标 beacon 回查来源引用倒排桶"的两跳查询。把 `Analyzer.Ref` 存的 beacon 字符串与这里的 `bb.ClassAndID` 拼出的字符串对上，就是全部机制。

### 引用写路径：append-only，不动向量位置

`AddObjectReference` 是一个长的校验链：解析命名空间 → 鉴权 UPDATE → 校验属性名 → `input.validate(validator, class)` → 自动探测 `toClass` → 多目标引用的无类名 beacon 拦截 → `namespacing.QualifyRefTarget` 把 qualify 名用于内存校验、短名用于存储 beacon → 对目标类做鉴权与存在性校验 → 检查来源对象存在 → 多租户校验 → `WaitForUpdate(schemaVersion)` → `vectorRepo.AddReference` → `updateRefVector`。

批量路径 `Shard.AddReferencesBatch` 走 `referencesBatcher`，`storeInObjectStore` 里 `mutableMergeObjectLSM` 改对象、`analyzeInverted` 算倒排差量、`writeInverted` 落盘，最后 `flushWALs`。源码注释明确："adding references can not alter the vector position, so no need to alter the vector index"——加引用不改变对象自身的向量，所以向量索引不动。但 `updateRefVector`（单条路径）会在向量器配置了引用向量时重算向量，这是两条路径的一个差异。

<figure class="wiki-viz" data-viz="weaviate-ref-missing-flow" data-kind="flow-chart" data-title="引用目标不存在时的展开分叉：解析期静默跳过，写入期拒绝，过滤期返回空条件"></figure>

### 它不解决什么

不提供跨请求的引用缓存：`Cacher` 是每次 `ResolveReferences` 新建的，请求结束即丢。不保证引用目标始终存在：写入时校验存在，但目标删除不会级联清理来源的引用，`resolveRef` 的静默跳过正是为此。不把引用展平成对象内容——展开后的 `search.LocalRef` 只在响应里出现，不会写回对象桶。不限制嵌套深度本身：`QUERY_NESTED_CROSS_REFERENCE_LIMIT` 限制的是反向过滤子查询的命中数，不是 `... on` 的嵌套层数。

### 上下游是谁

- **上游**：`DB.Search` 与 `DB.VectorSearch` 在拿到候选后统一调 `ResolveReferences`；`DB.Object` 与 `DB.enrichRefsForSingle` 对单对象走同一条 resolver；groupBy 查询走 `NewResolverWithGroup`。
- **下游**：`Cacher.fetchJobs` → `repo.MultiGet` → `DB.MultiGet` → `Index.multiObjectByID` → `Shard.MultiObjectByID` 按 UUID 批量取对象。
- **邻居**：`inverted.Searcher` 的 `refFilterExtractor` 负责反向过滤；`Analyzer.Ref` / `RefCount` 决定引用在倒排桶里以什么形态存储；`crossref` 包负责 beacon 的解析与构造。

## 数据结构长什么样

### `Cacher` 的六个字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `jobs` | `[]cacherJob` | 全层任务表，每项带 `si`、`props`、`complete` |
| `jobIdx` | `map[multi.Identifier]int` | `(ID, ClassName)` 到 jobs 首次下标的索引 |
| `store` | `map[multi.Identifier]search.Result` | 已解析对象，请求生命周期内复用 |
| `additional` | `additional.Properties` | 元信息，请求内不可变，可安全存 |
| `tenant` | `string` | 多租户上下文，透传给 MultiGet |
| `groupByIdx` | `search.SelectPropertiesIndex` | groupBy 查询专用的选择集 |

`cacherJob` 只有三个字段：`si`（目标标识）、`props`（这一层要展开的字段）、`complete`（是否已完成）。`complete` 是递归退出条件与去重依据——两层含义共用一个布尔。

### `multi.Identifier` 为什么是复合键

`multi.Identifier{ID, ClassName}` 而不是单纯 UUID，是因为同一个 UUID 在不同类里可以有不同对象，而且 GraphQL 的 `... on Magazine` / `... on Journal` 会对**同一个 ID 尝试多个类名**。`resolveRef` 里 `cacher.Get(si)` 用 `desiredClass` 拼 key，取不到就跳过——所以"同 ID 不同类"天然得到不同缓存项，类名不匹配的那些返回空。

### `Resolver` 与 `Cacher` 的职责边界

`Resolver` 只有三个字段：`cacher cacher` 接口、`withGroup bool`、`groupByIdx`。接口只暴露 `Build` 与 `Get` 两个方法。`Resolver` 负责**解释查询意图**（哪些字段要展开、目标类是什么、嵌套字段怎么递归），`Cacher` 负责**取数据与去重**。这个分离让 groupBy 查询能复用同一套展开逻辑，只需换一个 `groupByIdx`。

### `refFilterExtractor` 的七个字段

`logger`、`classSearcher`（`Search` + `GetQueryMaximumResults` 两方法接口）、`filter`、`class`、`property`、`tenant`、`limit`。它的产物是一个 `*propValuePair`：要么 `value=nil` 的 Equal（零命中），要么带 `OperatorOr` 与一串 children 的条件树。

### 引用在倒排桶里的两条记录

`extendPropertiesWithReference` 对没有引用值的属性也写一条——注释说"explicitly set zero-value, so we can index for 'ref not set'"。其结果是：每个引用属性至少有一条 `MetaCount` 记录（值为引用条数，可能 0），有引用时再加一条 beacon 字符串记录。这让"引用数量 = 0"也能被过滤命中，而不是靠"没有 postings"来表达。

注意 `refsFromUntyped` 这条分支：异步复制 repair 场景下对象可能从通用 JSON 解码而来，引用属性变成 `[]any` 而不是 `models.MultipleRef`。源码注释引用 PR #2320：空的 `[]any` 表示"没有引用"，非空的必须解析成引用并建索引，否则按引用过滤会漏掉这个对象。这是"同一份数据经不同路径进来可能形态不同"带来的额外分支。

### `search.LocalRef`：展开后的产物

`Resolver.resolveRef` 返回的不是原始 `search.Result`，而是 `search.LocalRef`：字段是 `Class`（取自 `res.ClassName`）与 `Fields`（递归解析后的 map）。调用方拿到的是 `{Class: "Category", Fields: {name: ...}}` 这样的结构，而不是带 docID 的内部对象。额外的 `vector`、`vectors`、`creationTimeUnix`、`lastUpdateTimeUnix` 由 `additionalProperties` 决定是否挂进 `Fields`——所以"要不要把向量也展开出来"是查询期选项，不影响底层存储。

### 引用属性在 schema 里的声明

`AddReferenceInput.validate` 除了用 `ValidateSingleRef` 解析 beacon，还调 `validateReferenceSchema(class, req.Property)`：目标属性必须存在、类型必须是 `cRef`、目标类必须在 `dataType` 列表里。这层校验把"引用能指向谁"固定成了模式约束——`AddObjectReference` 里 `autodetectToClass` 只在 beacon 没带类名时按唯一目标类推断，多目标类时会被 `CheckMultiTargetRefWithoutClass` 拦下。

## 怎么实现的

### 第一步：`ResolveReferences` 的分派

`DB.ResolveReferences` 先看 `addl.NoProps`，为真直接返回——没有属性就没有引用，连 resolver 都不建。`groupBy != nil` 走 `NewResolverWithGroup`，否则 `NewResolver`。两条路都新建 `NewCacher(db, db.logger, tenant)`：`repo` 参数就是 `*DB`，它实现了 `MultiGet(ctx, []multi.Identifier, additional.Properties, string)`。

`DB.MultiGet` 内部按 `index.Config.ClassName` 把查询分组，逐 index 调 `multiObjectByID`，再按 `OriginalPosition` 把结果放回输入顺序。拿不到的槽位是零值 `search.Result`（`ID == ""`），`Cacher.removeEmptyResults` 会把它剔掉。

### 第二步：`findJobsFromResponse` 怎么找任务

它先 `rootIdx := properties.Indexed()` 建一次索引，然后遍历每个结果对象。若 `properties == nil`（嵌套层），先 `ReplaceInitialPropertiesWithSpecific(obj, properties)` 找回这个 job 当初的选择集。`obj.Schema == nil` 的对象直接跳过——注释说"只有这个对象没东西可查，兄弟对象可能还有引用"。

`parseSchemaMap(schemaMap, idx)` 对每个 key 取 `selectProp := idx.Find(key)`，再调 `skipProperty(key, value, selectProp)`：值不是 `models.MultipleRef` 就跳过；是引用但用户没在 `SelectProperties` 里要也跳过。留下的引用对每个 `selectPropRef.Refs` 里的目标，`extractAndParseBeacon` 解析 beacon，然后 `addJob(multi.Identifier{ID: ref.TargetID, ClassName: selectPropRef.ClassName}, innerProperties)`。

### 第三步：去重与批量取

`dedupJobList` 之后 `fetchJobs` 把所有 `incompleteJobs()` 转成 `[]multi.Identifier` 交给 `repo.MultiGet`。`jobListToMultiGetQuery` 只是把 `cacherJob.si` 抽出来——所以去重后的任务表**直接就是批量查询的参数**，没有第二次转换或二次去重。这是"每层一次 MultiGet"成立的物理基础。

`parseAndStore` 先 `markAllJobsAsDone()` 把当前层所有任务标完成，再 `Build(ctx, removeEmptyResults(res), nil, c.additional, nil)` 递归下一层。传 `nil` 作为 `properties` 是关键：它触发 `ReplaceInitialPropertiesWithSpecific` 按 job 找回各自的选择集，而不是把根层选择集套到所有嵌套对象上。

### 第四步：`resolveRef` 的静默跳过

`Resolver.parseObjects` 逐个对象调 `parseObject`，后者把 `Schema` 断言成 `map[string]interface{}`，交给 `parseSchema`。`parseRefs` 对每个 `SelectPropertyRef` 调一次 `resolveRefs`（注意是按目标类分组，同一个引用属性可以同时展开 `Magazine` 与 `Journal`）。

`resolveRef` 里 `cacher.Get(si)` 失败就 `return nil, nil`。注释明确承认这条路径缺少自动化验证："we need to validate through automated and explorative tests, that we never skip results that should be contained"——也就是说，"静默跳过"是有意为之的容错，但正确性靠测试而非类型系统保证。取到结果后，`parseSchema` 递归处理嵌套字段，再按 `additionalProperties` 决定是否附加 `vector`、`vectors`、`creationTimeUnix`、`lastUpdateTimeUnix`。

### 第五步：反向过滤的两跳

`extractReferenceFilter(ctx, prop, filter, class)` 把调用方的 ctx 原样传进 `refFilterExtractor.Do`。源码注释解释了原因：嵌套查询要继承父级已经持有的 admission grant，否则会以新 acquirer 身份重新进入准入，在节点预算饱和时造成永久等待。

`fetchIDs` 用 `paramsForNestedRequest()` 构造参数：ClassName 取 `r.filter.On.Child.Class.String()`，过滤条件取 `innerFilter()`（把原 clause 的 `On.Child` 提到根），Limit 取 `r.limit`，`ReferenceQuery: true`、`IsRefOrigin: true`。`classSearcher.Search` 返回命中对象，`fetchIDs` 只留 `(ClassName, ID)`。

`chainedIDsToPropValuePair` 把结果转成 `OperatorOr` 的条件树，每个 ID 产生新旧两种 beacon 值。`idsToPropValuePairs` 里 `exampleShortClass := namespacing.StripQualification(ids[0].class)` 用来给 `crossref.NewBulkBuilderWithEstimates` 估算长度——注释强调必须用短类名，否则拼出的 beacon 永远匹配不上存储值（存储时 `QualifyRefTarget` 写的是短名）。

### 第六步：引用写入与批量合并

单条 `AddObjectReference` 的校验链在 `usecases/objects` 层完成，`vectorRepo.AddReference` 才进存储层。批量 `Shard.AddReferencesBatch` 用 `mutableMergeObjectLSM` 拿到 `mutableMergeResult`（含 `previous`、`next`、`status`），`analyzeInverted` 对前后两版各算一次引用属性，`Delta(prevProps, nextProps)` 得到增减，`invertedMerger.AddAdditions/AddDeletions` 记差量，最后 `writeInverted` 一次落盘。

`mirrorColocatedPropsForReindex` 处理一个隐蔽问题：批量引用写会 `bump LastUpdateTimeUnix` 越过 reindex watermark，如果同位置上还有其他属性正在迁移，backfill 扫描会跳过这个对象，导致目标值没被镜像。这段代码在迁移范围内的 scope 属性上做一次 `mirrorAddToIngest` 补写。它是"引用写看似简单但会干扰别的后台任务"的真实例子。

### 第七步：悬空引用的三种落点

同一个"目标不存在"在不同阶段表现完全不同：

- **写入期**：`ValidateExistence` 调 `vectorRepo.Exists`，目标不存在直接 `StatusBadRequest`，引用根本写不进去。
- **展开期**：`Cacher.fetchJobs` 的 MultiGet 拿不到目标，结果里那个槽位是空 `search.Result`，`removeEmptyResults` 剔掉；`Resolver.resolveRef` 的 `Get` 也取不到，返回 `nil` 被跳过。整条查询成功，只是那条引用不出现在响应里。
- **反向过滤期**：目标类搜索零命中，`emptyPropValuePair` 返回 `value=nil` 的 Equal 条件，来源类自然一条都匹配不上——也是空结果，不是错误。

三种形态的一致性在于"不报错"，但实现分散在三处，没有统一的"引用完整性"抽象。

### 从一次查询看缓存的生命周期

把"缓存"这个词放在时间轴上更清楚它的边界：`ResolveReferences` 入口新建 `Cacher`（`store` 为空）→ `Build` 第 0 层把根结果里的 beacon 变成任务 → `fetchJobs` 一次 MultiGet 取回目标并存进 `store` → `Resolver.parseObjects` 用 `cacher.Get` 填回 `LocalRef`（同一请求内若多个对象引用同一目标，`Get` 命中 `store` 不再读桶）→ 函数返回，`Cacher` 被 GC，`store` 随之消失。下一次查询即使引用完全相同的目标，也会重新走一遍 MultiGet。所以这里省的从来不是"跨请求的重复读"，而是"同一请求内 N 个对象对同一层的 N 次读"——后者才是查询放大的真正来源。

### 循环引用如何被终止

如果 A 引用 B、B 又引用 A，并且查询声明了足够深的 `RefProperties`，`Build` 的递归可能无限进行。`dedupJobList` 把已完成任务放进 `found` 集合，正好掐断这条链：B 展开时产生的"A"任务对应的 `(A, Class)` 已经在上一轮的 `completeJobs` 里，于是被去重跳过。注释明确写"don't look up refs that are already completed - this can for example happen with cyclic refs"。递归因此在一个环上收敛，而不是靠查询深度上限。

## 一次操作里数据怎么变

拿两个对象走一遍：文章 `A`（uuid `aaa…`）引用分类 `C`（uuid `ccc…`），然后查询 `A` 并展开 `C`，最后删掉 `C` 再查一次。

| 步 | 动作 | 正向存储 | Cacher.store | 响应 |
|---|---|---|---|---|
| 0 | 建 `C` | `Category/ccc…` 一条对象 | — | — |
| 1 | `AddObjectReference(A, hasCategory, C)` | `A` 的引用属性多一条 beacon `weaviate://localhost/Category/ccc…`；`MetaCount=1` | — | — |
| 2 | 写 `A` 的倒排 | `Category/ccc…` 字符串进 `hasCategory` 桶 | — | — |
| 3 | 查 `A` + 展开 | 不变 | 空 → `findJobs` 得到 `{ccc…, Category}` | — |
| 4 | `dedupJobList` → `fetchJobs` | 不变 | 一次 MultiGet 拿回 `C` | — |
| 5 | `parseObjects` | 不变 | 复用 `C` | `A.hasCategory = [{Class:"Category", Fields:{name:…}}]` |
| 6 | 第二次查 `A`（同请求外） | 不变 | **新 Cacher，空** → 再次 MultiGet | 同上，但重新取了一次 |
| 7 | 删 `C` | `A` 的 beacon 仍在，没人清 | — | — |
| 8 | 再查 `A` + 展开 | 不变 | MultiGet 返回空槽位 → `removeEmptyResults` 剔掉 | `A.hasCategory = []`，查询成功 |

第 6 步说明"缓存"的真实作用域：`Cacher` 每次请求新建，第 5 步存进去的 `C` 在第 6 步完全用不上。第 8 步说明悬空引用的最终形态：引用字符串还在 `A` 的对象载荷里，但展开结果为空，且没有任何 Warning 发给调用方。

### 为什么请求级作用域反而是正确选择

`Cacher.store` 不跨请求复用，并非漏掉的优化。同一个 `ID + ClassName` 在不同查询里可能要求不同的 `RefProperties` 与 `additional` 字段：一次只要 `name`，另一次还要 `vector`。而 `store` 的 key 只有 `(ID, ClassName)`，value 却带着"这一次解析出的字段集"——若跨请求复用，第二次查询会拿到第一次裁剪过的字段，产生串味。让缓存在请求边界死亡，等于把字段集歧义挡在门外。真正要跨请求省读，需要把选择集指纹也放进 key，那已经是另一层缓存的设计，不是 `refcache` 的职责。

### 三种"目标不存在"为何不能合并

写入期必须拒绝，因为那是数据入口，放进去就是脏数据。展开期必须静默跳过，因为查询的语义是"返回存在的引用目标"，目标被删是分布系统的正常状态，不该让 99 条好结果陪着第 100 条一起失败。反向过滤期返回空条件，因为那是布尔匹配的自然零元。三处的不同表现不是不一致，而是各自遵循"入口严、读取宽、匹配空"的原则；把它们统一成一种行为，要么会在写入期放过脏数据，要么会在读取期把一个已删目标升级成整查询错误。

### 一次反向过滤的数变化

改成查"被分类 `C` 引用的文章"，数据形态这样变：

1. `fetchIDs` 对 `Category` 类发子查询，命中 `C`，得到 `[{class:"Category", id:"ccc…"}]`。
2. `resultsToPropValuePairs` 走单命中分支，最终产出两个 Equal 条件的替代：新格式 `weaviate://localhost/Category/ccc…` 与旧格式 `weaviate://localhost/ccc…`。
3. 这两个条件用 `OperatorOr` 链起来，落到 `Article.hasCategory` 的倒排桶上。
4. 桶里第 2 步写入的 beacon 字符串命中其中一个，返回 `A` 的 docID。
5. 若第 7 步已删 `C`，第 1 步子查询零命中，走 `emptyPropValuePair`，`Article` 侧一条都不返回。

### 引用数量过滤为什么独立成一条记录

`extendPropertiesWithReference` 即使引用数组为空也写一条 `MetaCount`。所以"引用数 = 0"能被过滤命中，而不需要遍历 postings 判断"没有条目"。反向过滤里若要查"没有任何分类的文章"，`extractReferenceCount` 会走 `metaCount` 那条路径，与 beacon 字符串匹配完全分开。

## 关键取舍

### 取舍一：每层一次 MultiGet，而不是每个对象一次 Get

递归退出靠 `complete` 标记与 `jobIdx` 去重，换来"请求数与层数成正比、与对象数无关"。代价是 `Cacher` 里那套 `jobs` / `completeJobs` / `incompleteJobs` / `reindexJobs` 的状态管理，以及 `ReplaceInitialPropertiesWithSpecific` 这种"按 job 找回选择集"的绕路。

### 取舍二：解析失败静默跳过，而不是报错

引用目标被删、类名不匹配都会让 `Get`  miss，源码选择返回 `nil` 让调用方看不到那条引用。好处是删除目标不会让整条查询失败；代价是用户无法区分"这条引用本来就没有"与"目标被删了"，源码注释自己承认这条路径缺少充分验证。

### 取舍三：反向引用靠两跳查询，不存反向边

不维护反向边就没有"边两端的同步更新"问题，加引用只改来源对象的 beacon；代价是每次反向查询都要先搜目标类，命中数大时 OR 链会很长，`GetQueryMaximumResults` 那道 Warn 就是这条代价的报警器。

### 取舍四：beacon 字符串同时存新旧格式兼容

`idsToPropValuePairs` 为每个 ID 造两个值，兼容老数据里不带类名的 beacon。好处是升级不需要全量重写引用；代价是每个反向过滤的 OR 链长度翻倍，源码注释明确写着"should be removed as soon as we can be sure that no more class-less beacons exist"。

### 取舍五：引用写不动向量索引

加引用不改变对象自身向量，所以 `referencesBatcher.storeInObjectStore` 明确跳过向量索引更新。代价是 `updateRefVector`（依赖引用内容的向量器）必须单独处理，而且会干扰 reindex watermark——`mirrorColocatedPropsForReindex` 就是为此打的补丁。

## 边界与常见误解

**误解一：以为 refcache 是跨请求缓存。** 它是 `ResolveReferences` 每次新建的请求级对象，`store` 映射随请求结束消失。重复的两次查询会各自发一轮 MultiGet。

**误解二：以为反向引用是一条存下来的反向边。** 没有反向边结构。`refFilterExtractor` 先搜目标类拿 ID，再拼成 beacon 值回查来源类的引用倒排桶，是两跳查询。

**误解三：以为引用的倒排桶里存的是目标 docID。** 存的是 beacon 字符串（`Analyzer.Ref` 直接用 `ref.Beacon` 的字节）与引用条数（`MetaCount`）。docID 属于对象自己的身份，不参与跨对象链接。

**误解四：以为引用目标不存在会让查询报错。** 展开期 `resolveRef` 的 `Get` miss 返回 `nil` 被静默跳过；反向过滤期零命中走 `emptyPropValuePair`。只有**写入期**目标不存在才会被 `ValidateExistence` 拒绝。

**误解五：以为删除目标会级联清掉来源的引用。** 不会。`AddObjectReference` 只校验写入时的存在性，删除目标后来源对象里的 beacon 仍在，靠读取时的静默跳过消化。

**误解六：以为 `QUERY_NESTED_CROSS_REFERENCE_LIMIT` 限制嵌套层数。** 它限制的是反向过滤子查询的命中数（`Pagination.Limit`），不是 `... on` 的嵌套深度；深度由查询里声明的 `RefProperties` 结构决定。

**误解七：以为加引用会更新向量索引。** `referencesBatcher` 明确跳过，因为引用不改变对象自身的向量位置；只有单条路径的 `updateRefVector` 在引用型向量器配置下会重算向量。

**误解八：以为同一个 UUID 在缓存里只有一个条目。** key 是 `multi.Identifier{ID, ClassName}`，同一个 ID 配不同目标类会生成不同条目；这正是 `... on Magazine` / `... on Journal` 能共存的原因。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/refcache/cacher.go` | `Cacher.Build` | 逐层收集引用任务、去重、批量取回、递归展开 |
| `adapters/repos/db/refcache/cacher.go` | `dedupJobList` | 按 `(ID, ClassName)` 去重并处理循环引用 |
| `adapters/repos/db/refcache/cacher.go` | `parseAndStore` | 标记完成、递归下一层、存结果 |
| `adapters/repos/db/refcache/resolver.go` | `Resolver.resolveRef` | 用 `cacher.Get` 取目标，miss 时静默跳过 |
| `adapters/repos/db/search.go` | `ResolveReferences` | 查询路径统一入口，按 NoProps / groupBy 分派 |
| `adapters/repos/db/inverted/searcher_ref_filter.go` | `refFilterExtractor` | 反向过滤：目标类搜索 → beacon 条件树 |
| `adapters/repos/db/inverted/objects.go` | `extendPropertiesWithReference` | 引用写入倒排时产生 MetaCount 与 beacon 两条记录 |
| `usecases/objects/references_add.go` | `AddObjectReference` | 写入期引用完整性校验与 qualify/short 双形态 |

## 参考

- [Weaviate 文档：Cross-references](https://docs.weaviate.io/weaviate/manage-data/relations)：引用的数据模型与 GraphQL 展开语法。
- [Weaviate 源码仓库：refcache 包](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/refcache)：`Cacher` 的按层批量解析与 `Resolver` 的结果回填。
- [Weaviate 源码仓库：inverted 包](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/inverted)：`Analyzer.Ref`、`refFilterExtractor` 的引用倒排与反向过滤实现。

## 与主核 / AI 的关系

主核把外键与引用完整性放进可声明的约束与目录，引用展开常由查询层 JOIN 完成；Weaviate 把引用降成 beacon 字符串 + 请求级展开缓存，完整性只在写入时校验一次。五条工程启示：

1. **请求级缓存的价值在批量，不在复用。** `Cacher` 不跨请求，但每层一次 MultiGet 把 N 个对象的引用合并成一次调用。给 agent 设计取数层时，"去重后批量"比"跨请求缓存"更容易拿到稳定收益。

2. **静默跳过要有明确的边界。** `resolveRef` 的 `Get` miss 被吞掉，源码注释承认需要靠测试防漏。凡是"取不到就当没有"的设计，都要配一组能区分"本来没有"与"本该有却丢了"的探测用例。

3. **反向查询不一定要反向边。** 两跳查询省掉双向同步，代价是命中数大时 OR 链膨胀。在读写比悬殊的场景，这个取舍通常划算。

4. **兼容格式会让条件树翻倍。** 新旧 beacon 各造一个值是渐进升级的成本，源码自己标注了移除时机。给 agent 写兼容层时，要把"何时能删"写成可检查的条件，而不是永远留着。

5. **看似局部的写会干扰后台任务。** 批量加引用不改向量，却因更新时间前移而绕过 reindex watermark，`mirrorColocatedPropsForReindex` 是为此打的补丁。任何"只改一个字段"的优化都要检查它是否动了时间戳这类全局游标。
