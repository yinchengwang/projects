---
project: weaviate
feature: graphql-get-field-selection
title: GraphQL Get：类构建器、字段投影与查询计划
page_type: feature
schema_version: 2
refs:
  - path: adapters/handlers/graphql/local/get/get.go
    symbols: [Build]
  - path: adapters/handlers/graphql/local/get/class_builder.go
    symbols: [classBuilder, newClassBuilder, objects, kinds, classField, classObject, getClassObjectName, additionalFields, additionalVectorsField]
  - path: adapters/handlers/graphql/local/get/class_builder_fields.go
    symbols: [primitiveField, buildGetClassField, whereArgument, makeResolveGetClass, resolveGet, setLimitBasedOnVectorSearchParams, extractProperties, extractInlineFragment]
  - path: adapters/handlers/graphql/local/get/class_builder_references.go
    symbols: [referenceField, makeResolveRefField, makeResolveClassUnionType]
  - path: adapters/handlers/graphql/local/get/class_builder_nested.go
    symbols: [nestedField, parseNestedProperties]
  - path: adapters/handlers/graphql/local/get/resolver.go
    symbols: [Resolver]
  - path: entities/dto/dto.go
    symbols: [GetParams]
  - path: entities/search/select_property.go
    symbols: [SelectProperty, SelectClass, SelectProperties]
  - path: usecases/traverser/traverser_get.go
    symbols: [GetClass, probeForRefDepthLimit]
  - path: usecases/traverser/explorer.go
    symbols: [Explorer, GetClass, getClassKeywordBased, getClassVectorSearch, searchForTargets, getClassList, searchResultsToGetResponseWithType]
  - path: adapters/repos/db/search.go
    symbols: [SparseObjectSearch, Search, VectorSearch, ResolveReferences]
  - path: adapters/repos/db/index.go
    symbols: [objectSearch, objectSearchByShard, objectVectorSearch]
  - path: adapters/repos/db/shard_read.go
    symbols: [ObjectSearch, ObjectVectorSearch, objectByIndexIDWithProps]
  - path: adapters/repos/db/refcache/cacher.go
    symbols: [Cacher, Build, findJobsFromResponse, dedupJobList, fetchJobs]
  - path: adapters/repos/db/refcache/resolver.go
    symbols: [Resolver, Do, parseSchema, parseRefs]
---

# GraphQL Get：类构建器、字段投影与查询计划

## 先讲个场景

应用要从文章集合里取一篇命中内容的标题与前三条来源，同时打印相似度供排序，但不需要正文和 1536 维向量。写成一次 GraphQL Get 后，服务器既要认识每个类能选什么字段，也要把“要哪些输出字段”与“依据什么条件挑对象”分开。普通检索、关键词排序、向量近邻各有各的候选集，最后同一张子选择集里的字段共同约束结果怎样填装。选字段与选对象的职责分开，是理解后面几条执行路径的顺序前提。

我们把这张查询图拆成三段看：装载时 `classBuilder` 生成 GraphQL 类型树；每次解析时 `resolveGet` 把参数和字段子集合成 `dto.GetParams`；检索层再决定候选、召回和跨引用补全。本文说的“查询计划”是一个便于分析的统称，源码没有一份叫该名字的通用执行计划树，更没有一个编译器把每种 GraphQL 形状编译成统一计划。入口 AST、查询参数、实体投影和分片调用各有自己的表示，结构化不等于存在一个通用的关系查询优化器。

<figure class="wiki-viz" data-viz="weaviate-get-build-layers" data-kind="arch-layers" data-title="从 GraphQL 类型构建到查询计划再下发的分层"></figure>

## 一句话职责

`get.Build` 把类的属性和别名编入 `Get` 的对象类型；`resolveGet` 校验权限并抽取 `GetParams`、`SelectProperty` 与附加字段开关；`Explorer.GetClass` 按检索类型调用 searcher；数据库按选中的属性名跨分片找候选、补全引用，最后把对象字段与 `_additional` 填回 GraphQL 结果。字段选择影响展示和引用补全，却不等同于把全部未被选中的属性从物理存储中省掉。分页、排序与执行规则需要哪些字段，仍由对应阶段的输入与索引要求决定。

## 机制是什么

### 先构类型，再处理一次请求

`newClassBuilder` 持有 schema、日志、模块与授权器，建 `knownClasses` 和 `Beacon` 类型。`objects` 调 `kinds` 把每个类做成 `GetObjectsObj` 的一项；`classField` 先 `classObject` 注册已知对象，再 `buildGetClassField` 装配参数与 resolver。这个函数是 GraphQL 类型构造，不是把一次请求交给分片的执行过程。它构造的参数包含 `limit`、`offset`、`sort`、`where`、`nearVector`、`nearObject`、`bm25`、`hybrid` 等，按类或提供者决定是否出现 `tenant`、`consistencyLevel` 或模块参数。

每个类对象的属性定义放在 `FieldsThunk`。它读取该类属性，`FindPropertyDataType` 拆出 `IsPrimitive()`、`IsNested()` 与引用：基础类型用 `primitiveField`，嵌套用 `nestedField`，引用用 `referenceField`。实体不同的输出类型不能复制同一个类对象。别名在 `kinds` 中把 `classFields[aliasedClassName]` 挂到 `alias` 名下，指向同一个定义；没有另建存储或 `ClassName`。GraphQL 内建标量同名时，`getClassObjectName` 用一个下划线避免对象类型重名，不影响数据类本身的身份。

### 对当前请求，提取的是计划而非可见结果

进入 `resolveGet` 后，授权器先以 `READ` 检查类（有 `tenant` 则带该值的 `ShardsData`），再提取分页与游标。它读取该类字段的 AST 子选集，调 `extractProperties` 把所有已选属性与附加项变成内部结构；会随后校验页面和游标、字段名类型和属性的权限。参数不是操作数据，筛选分支通过 `ExtractFilters` 解析后还要 `AuthorizeFilters`，不是直接信任客户端传入的树。引用展开用到片段，源码递归抽取 `inlineFragment` 与片段展开中的字段；它们的 `RefProperties` 仍属于内部选择树。

这里有三个检查不能混为一谈：GraphQL 在服务器 schema 与请求 AST 层确认某种输出形状是否可表达；`resolveGet` 做权限与参数解析；索引和分片再把输入转为具体候选与返回对象。它们不在同一层，也不共享同一份表示。

## 数据结构长什么样

`dto.GetParams` 是方法间传递查询意图的扁平参数袋：`ClassName`、`Pagination`、`Filters`、`Sort` 与 `Cursor` 描述集合及选取候选的条件，`Properties` 携带递归选择树，`AdditionalProperties` 另存附加项要求；`NearVector`、`NearObject`、`KeywordRanking`、`HybridSearch`、`ModuleParams` 记录不同检索方式，`GroupBy` 和 `Group` 不是同一策略；`TargetVectorCombination` 与 `VectorIndexParams` 约束多目标向量如何搜索，`Tenant`、`ReplicationProperties` 把隔离与副本规则带下去。`Pagination` 的 `Limit` 允许为 `LimitFlagSearchByDist` 哨兵，以负数表示按距离阈值而非常规取页，不可将每个负分页直接认作校验错误。 `GroupBy` 在 `dto.GetParams` 中是分组结果设置，`_additional.group` 的 `group` 属于结果附加信息；两个名字相同不表示同一个对象。

`search.SelectProperty` 才是供递归导航的输出树。`Name` 标识属性，`IsPrimitive` 区分是否能直接当普通值/几何/电话对象处理，`IsObject` 是预留标志，`IncludeTypeName` 记录是否需要 `__typename`；`Refs []SelectClass` 保存跨类展开，每一项有 `ClassName`、目标侧 `RefProperties` 和 `AdditionalProperties`；`Props` 是嵌套对象属性树。`SelectProperties` 是这一节点类型的切片，有 `HasRefs`、`HasProps` 与 `FindProperty` 等工具；`HasRefs` 只看当前层，并不直接断言任意深后代有无引用，需按选择树继续判断。`FindSelectClass` 找到的是切片元素的只读别名，所以不宜把临时取指针当作独立拷贝。`SelectPropertiesIndex` 缓存名字到元素的只读映射，便于复用同一轮引用查找，不改变原片段的字段顺序。`GetPropertyNames` 只抽当前层 `Name` 而非法重组整个树，是给索引调用的字段名单来源。

`search.SelectClass` 在展开子树时还允许引用对象有自己的附加字段；`additional.Properties.Vector` 是默认向量输出开关，`Vectors []string` 只列命名目标向量。`explainScore`、`score`、`distance`、`certainty` 各有独立布尔字段，GraphQL 上它们同在 `_additional`，在内部却不属于 `Properties`。此外，`dto.GetParams.TargetVectorCombination` 也记录多目标向量的组合方式；`TargetVectorCombination` 与 `searchparams.GroupBy` 类型不同，分别影响向量搜索的组合与分组结果的方式。`search.SelectProperty.IsObject` 也不等同于 `IsPrimitive == false` 之后所有引用/嵌套的统一分派标记，真正代码通过选择树与 schema 类型识别结构。类型上 `vector` 是浮点数组，`vectors` 是按目标名组织对象；有向量配置时才生成那个命名映射。另一些内部标志如 `ReferenceQuery` 和 `NoProps` 参与执行，通常不是让用户勾选的同层字段。GET 的普通字段与附加项同处一个响应对象中，但内部分别存成选择树和 `AdditionalProperties` 布尔集合。源码对列表与集合的取值方式也不完全一样，遍历时应依照各自结构，而不是把顶层对象随意扁平化为一张键值表。

## 怎么实现的

### 1. 类型树把类的结构变成可选择菜单

`classObject` 用 `FieldsThunk` 延迟求字段；在 Thunk 中遍历类定义的 `Properties`，根据引用目标存在与否做分支。非引用数据类缺失会被代码识别：对 `schema.ErrRefToNonexistentClass` 记警告并跳过该引用属性，留给其他错误是显式 `panic`，因为 `FieldsThunk` 不能像普通构造一样返回 error。这里并不是包容一切 schema 错误，而是保留一种常见悬空引用下的可启动性。否则一个损坏引用会使整个类的类型无法构造。

`primitiveField` 把类型映射到 GraphQL 标量或列表：文本、日期与 UUID 多为字符串，整数用 `Int`，数值用 `Float`；日期没有独立 GraphQL 日期类型，按字符串表达。地理坐标和电话号码不是简单标量，生成专用对象与 field resolver。发往存储的对象还可带类型信息，但 API 的外观类型由 schema 决定，不取决于数据偶然为空还是为数组。

`referenceField` 用 `propertyType.Classes()` 查 `knownClasses`，构成一个 `graphql.Union` 并追加 `Beacon`。如果只存在无效的远端引用，`dataTypeClasses` 可能为空，注释指出 GraphQL union 不接受空成员列表，因此函数此时返回 nil，不强行装配。它不是支持通过 `Beacon` 代选远端目标的实现保证：`extractInlineFragment` 对 `Beacon` 明确 `return result, errors.New(...)`。引用补全和最终 union 类型解析由 `makeResolveRefField`、`makeResolveClassUnionType` 读取解析出的本地对象，按真实类注入 `__refClassType`、`__refClassName`，不能仅凭属性声明猜结果类。

### 2. 一次请求的字段遍历：每个子选集既可能展示又可能下发

`extractProperties` 遍历 `selections.Selections`，为每个 `*ast.Field` 新建 `SelectProperty{Name:name}` 并调用 `isPrimitive`。后者没有子选集就判 true，有子选集则查看它是否是坐标或号码字段；其余有子选集的字段按引用解释。随后对引用子选集逐项扫描：`*ast.Field` 的 `__typename` 写 `IncludeTypeName`；`_additional` 里的声明名称进入内部附加标志；其他字段继续等下层的递归提取。

以 `references` 为例，在 `references { ... on Journal { name _additional { id } } }` 形状中，选中的父节点保留，其子项 `*ast.InlineFragment` 被解析为 `SelectClass`：`ClassName` 固定为 `Journal`，`RefProperties` 是递归得到的 `name`，目标相接的 `AdditionalProperties` 含 `ID`。命名片段走 `extractFragmentSpread`，同样得到类名与子树，附加到同一 `SelectProperty.Refs`。源码甚至读取片段位置对应的原始字符串，用正则获取 `on` 后的类名作为 `hackyWorkaroundToExtractClassName` 的变通；这是适配所用 GraphQL 库的已知信息缺口，不是从外部请求字符串硬切 SQL。

非引用对象类型的嵌套属性在 `parseNestedProperties` 中另走递归。它为对象字段生成带父类与路径前缀的类型名，必要时按 schema 标记生成列表；这里不解析任意 GraphQL 类型定义，所以读请求提取器仍用父节点的字段名和对象形态表示。提取器对明显畸形 AST 有 `unrecognized` 错误，但源码不对每个未经校验的闭包作完整静态类型检查；正常请求通过 GraphQL schema 校验后才到这一层，不能拿这一层函数替代 GraphQL 合法性的保证。

### 3. 附加字段单独收齐，查询的参数也能改它们

`_additional` 的循环为 `classification`、`certainty`、`distance`、`id`、`vector`、`vectors`、`creationTimeUnix`、`score`、`explainScore`、`queryProfile`、`lastUpdateTimeUnix`、`isConsistent`、`group` 设置相应标志。`vectors { titleVec }` 读取外层子选的 `*ast.Field`，只把列出的目标名放入 `additionalProps.Vectors`；`group` 则调 `extractGroupHitProperties` 找回分组命中里的字段选择，单独保存在 `groupByProperties`，权限检查时与 `properties` 一起检查，而不是落入普通字段数组。这里只检查被请求的附加项。建 schema 时 `additionalFields` 可按类的向量配置或复制情况生成字段，对外提供不代表一定会填给客户端。

一些“字段选择”会在入口反过来改变检索参数：`setLimitBasedOnVectorSearchParams` 看 `nearVector` 或 `nearObject` 的 `Certainty`、`WithDistance`，也遍历实现 `NearParam` 的模块参数，再判断 `SimilarityMetricProvided()`。若启用了阈值且未给 limit 或 limit 为负，设置 `LimitFlagSearchByDist`，即 `-1`，让向量路径按距离条件走另一种召回。未主动选 `_additional.distance` 不入 `AdditionalProperties`，但若传了 distance 输入，该距离也会影响执行。输入距离和输出字段是两个方向：前者是查询边界，后者是是否展示。

### 4. `resolveGet` 是查询计划工厂

`resolveGet` 从上下文取 principal 和根 `Resolver`，授权后分别解析分页、游标与排序。`where` 转成 `filters.LocalFilter`，`nearVector`、`nearObject` 有各自提取函数，模块可能贡献 `ModuleParams` 和目标向量组合。`bm25` 和 `hybrid` 在此检查与显式 `sort` 不兼容，返回错误而不是默默合并两种排序规则；向量检索的参数保留到后面的校验时机。`consistencyLevel` 变成 `ReplicationProperties`，`tenant` 从原参数拷入 `dto.GetParams.Tenant`，这些点用 `setLimitBasedOnVectorSearchParams` 固化默认限值后，把调用包装成闭包。

外层 `makeResolveGetClass` 是 GraphQL 的回调名称：真正执行时调用 `resolver.GetClass(p.Context, principal, params)`。`GraphQL` 的 `Build` 根字段 `Resolve` 只是把 `p.Source` 透传；定制工作发生在类字段闭包，而非根字段凭空执行一次全库扫描。`makeResolveGetClass` 与 `makeResolveRefField` 是 GraphQL 的回调工厂：前者组装类字段 resolver，后者适配已解析引用对象；`Resolve` 根字段只是透传。类构建器的 `newResolver` 也不是数据库查询分发器，它依赖的 `Resolver` 接口有一个方法是 `GetClass(ctx, principal, dto.GetParams)`。这也说明修改输出树与决定取哪些候选，在接口处已经分道。

### 5. Traverser 在不等待 data fetch 的位置检查门限

`Traverser.GetClass` 先 `TryInc` 进入这把查询限流，再注册 `defer Dec`，之后统计 `QueriesGetInc` 与耗时，超限仍返回带限流语义的错误。然后 `probeForRefDepthLimit` 用 `determineDepth` 深走 `RefProperties`，超过 `QueryCrossReferenceDepthLimit` 就在这一层报错；它检查的是计划里的引用嵌套，不是递归扫描磁盘的每个候选引用。`validateFilters` 会对过滤子树涉及类的元数据再授权，`authorizeNearObjectBeacon` 另处理 nearObject 的种子，`validateGetDistanceParams` 在 certainty 或相关输出需要时检查距离度量与类配置。参数和权限整理结束才调 `Explorer.GetClass`。

`dto.GetParams` 在 explorer 里继续加工：缺分页时放上 `LimitGraphQL` 配置的默认值；验证排序与游标；对有效 boost 拷贝原分页，改成从零开始的候选池，`overfetch` 取 `Boost.Depth` 或用 `QueryBoostDefaultDepth`，至少覆盖原 offset 与 limit，且受 `QueryMaximumResults` 影响。这样“最后给用户哪页”和“先取多少候选以允许重排”是两个量。MMR 还包括自己的窗口和过量输入，此机制同后续的 boosting/rerank 阶段一起决定最终输出来源。

### 6. 选择哪种候选集：关键词、向量或列表

`Explorer.GetClass` 首先处理 `params.KeywordRanking != nil`，进 `getClassKeywordBased`；这里拒绝同时给 `NearVector`、`NearObject` 或模块近邻参数，要求查询文本非空，然后 `searcher.Search`（数据库里可以是 `SparseObjectSearch` 接 `Index.objectSearch`）。如果选的是带模块附加项，代码在兼容性考虑下强制 `AdditionalProperties.Vector = true`，保留模块需要的向量。之后会 applyBoost、模块附加扩展和 GroupBy 处理。这段不是 always 对任意筛选使用向量。

无关键词排序，但给了 `NearVector`、`NearObject` 或模块近邻，则进 `getClassVectorSearch`。它先由 `targetFromParams` 识别/转换目标向量（可能涉及模块向量化），经 `GetTargetVectorOrDefault` 验证或补默认目标；`searchForTargets` 为各目标求搜索向量后调用 `searcher.VectorSearch`。该分支不能由纯直接向量输入一概而论：模块可能先做 embedding，nearObject 还涉及种子对象或模块能力。真实向量为空时会降级回 `db.Search`，不能用它反推所有错误或过载都会自动回退。

剩下的普通列表或混合搜索入 `getClassList`，混合分支 `e.Hybrid` 与其他普通分支 `e.searcher.Search` 分开，分组或 boost 也放在各自应处的位置。混合搜索和纯列表不是只凭“有向量/过滤”二分，因为对于 filters 而言 `where` 在三个路径里可以都与召回配合，不能等同“有 where 就一定走过滤快路”。具体可见性还受 Group、自动截断、TTL 过滤、一致性检查等约束。

<figure class="wiki-viz" data-viz="weaviate-get-dispatch-flow" data-kind="flow-chart" data-title="同一 Get 入口，按参数形状进入不同检索路径"></figure>

### 7. 属性名下到数据库，候选结果与投影不是同一件事

并非只有 AST 树被传去分片。`SparseObjectSearch` 和 `VectorSearch` 调用索引时用 `params.Properties.GetPropertyNames()` 留下字段名清单，`Index.objectSearchByShard` 又把这份属性名单经本地分片或远端调用下发。`Index.objectVectorSearch` 同样转发 `properties`；当只有一个本地读片且不用强制所有副本时，有 `singleLocalShardObjectVectorSearch` 直接快路。正常的分片路由和副本处理仍先来自 `buildReadRoutingPlan`，不是每个 GraphQL 字段名下到一片就再一变分片。

检索入口并不只看请求字段：例如 `Index.objectSearch` 对 BM25 没有指定搜索属性时，从类的 `properties` 找出 `PropertyHasSearchableIndex` 的字段补 `KeywordRanking.Properties`。这是“哪些词项参与排序”的索引侧需求，与响应中要展示哪些字段并非都源自 `_additional` 或同一个外部列表。外部写 `bm25` 时可另有搜索属性限制，源码补默认后才有可搜文本的来源；若一个可搜索字段都找不到，报“没有可索引属性”的错误。

反过来，`SelectProperties` 主要让引用解析器和输出装填知道哪些结果需要继续查、哪些信息可略。`refcache` 的目标仍是已取到的父对象分页，路径外的引用不自动成为要查的项目。`AdditionalProperties.ID`、`vector` 等还控制返回哪些内容。系统的其他后续处理仍会读对象。`NoProps` 让 `ResolveReferences` 直接跳过，但跳过补全不等于撤回候选搜索对过滤和排序必须读取的某个索引；所以把更多字段去掉不保证所有阶段去掉相应扫描。

| 想改变的量 | 选择的工具 | 不要误归到哪个字段 |
|---|---|---|
| 取哪些对象和顺序 | `where`、近邻参数、`bm25`/`hybrid`、`sort`、`groupBy`、分页 | 普通业务字段名只选展示/补全，不挑对象 |
| 是否取向量及哪条命名向量 | `_additional { vector }` 或 `vectors { target }` | 查询种子 `nearVector` 不会自动把结果向量带回来 |
| 引用是否展开及目标侧要哪个类 | 该引用字段后接片段选择 | union 中存在的每个成员不是都该查出来 |
| 要多少候选以支持重排或深页 | boost/MMR 相关参数与 `offset`/`limit` | 只取需要的输出字段不替代索引的分页与深取逻辑 |

### 8. 真正的多次读取发生在展开引用，而不是把所有属性一次性塞到一个计划

数据库 `Search` 先用 `SparseObjectSearch` 取主对象并有结果得分，后做 `ResolveReferences`。`VectorSearch` 拿到主索引结果和距离后也过 `ResolveReferences`；普通分页在 `getStoreObjects`、`getStoreObjectsWithScores` 中裁窗。`refcache.NewResolver` 调 `Cacher.Build`，先在对象 schema 中找到仍是 `models.MultipleRef` 的引用，再逐项 `extractAndParseBeacon` 解析出 target UUID 和目标类，用 `multi.Identifier{ID, ClassName}` 表示读取作业。`addJob` 会给首次进入的键记录作业下标；`dedupJobList` 已经把 complete 的作业放进去重集合，源码注释说明这也能应付循环引用。

`fetchJobs` 把尚未完成的作业去重后变成一次 `MultiGet` 调用，`parseAndStore` 先将本轮全部标记完成，再递归找返回对象的下一层。没有新任务就停，各层不重复查询已有作业；`ReplaceInitialPropertiesWithSpecific` 为嵌套对象找对应的 `props`，不是外面第一层的全部属性都原样塞到所有目标类。`Resolver.Do` 随后 `parseSchema`、`parseRefs`，以 `SelectClass` 的目标类名、目标属性与目标附加设置改写引用值。只按选择出的目标类与字段补全，其他类型的 unresolved 引用不会伪装成目标类型的已解对象。`makeResolveRefField` 遍历项目，仅将 `search.LocalRef` 解为结果字段，否则返回不兼容类型错误。只有 `search.LocalRef` 的 GraphQL 侧才附带类型提示，和原数据对象混同一地图。`_additional` 的引用侧向量也会被 `extractAdditionalPropertiesFromRefs` 补，而不是给每个引用都默认带上昂贵向量。

### 9. 装回输出字段，并保留附加开关之间的差异

`searchResultsToGetResponseWithType` 逐条处理；上下文已取消则报错，之后执行 `keepObjectsWithTTL`，不保留已过 TTL 的结果。它由 `AdditionalProperties` 开关把 id、向量、分数、解释和实际 `distance` 等填进附加映射；有请求且有内容时写入 `Schema["_additional"]`。若只有某些附加项未填，不能认为“有 `_additional` 键就等同必含每个声明字段”。`extractAdditionalPropertiesFromRefs` 沿内部选择树填引用附加信息，`searchResultsToGetResponse` 正常返回 `result.Schema`；`GroupBy` 时改包成带 `_additional` 的包装对象。如果最后还需 GraphQL 输出处理，则回到对应字段的 resolver，把对象 schema 和附加映射交给协议层。`makeResolveGetClass` 负责判错、包装用户错误并返回结果；先保留 `queryadmission.ErrOverloaded` 的识别，再映射限流语义。

`_additional.vector` 是默认向量，`_additional.vectors(targetVec)` 是命名向量；按源码字段构造，只把有要求的目标集装进 `vectors`。只返回 `distance` 并不会发起近邻搜索；反向也是：距离阈值可以在候选中作为约束，不一定请求将 `distance` 输出。当前源码在附加映射可空时先跳过空值，再进行可见字段计算。`queryProfile` 等的收集时点可以更早发生。由此可知：没有选择 `_additional.score`，也不代表后端没有算过 BM25 打分。命名向量查询后未必默认带回向量，只有 `_additional.vector` 或对应 `vectors` 目标被选中才装入结果字段。

<figure class="wiki-viz" data-viz="weaviate-get-plan-ownership" data-kind="graph-relate" data-title="计划对象与结果对象：同一字段树是多段读取的参照，不是每个分片的私有拷贝"></figure>

## 一次操作里数据怎么变

下面一条文章查询：`Get { Article(limit:3, nearVector:{vector:[...], distance:0.42}) { title _additional { distance vectors(titleVec) } sources { ... on Journal { name _additional { id } } } } }`。假设其向量输入在校验后形成一份用于本分片的 searchVectors，`sources` 的字段树是引用子计划。查询在后端不是一个 JSON 文档直接原样发走，而是按参数解析、校验、搜索和补全推进。

| 阶段 | 内部数据发生的变化 | 候选与字段的含义 |
|---|---|---|
| 查询构建 | `resolveGet` 把向量、距离与分页写进 `GetParams`；`Properties` 出现 `title`、`sources` 及其 `Journal` 子节点；附加集合记录 `Distance`、`Vectors=[titleVec]` | 请求 Euclid 距离约束但未指定默认 limit，入口按说明设置 `LimitFlagSearchByDist`，路由进入按距离的向量召回 |
| 分片搜索 | `VectorSearch` 将搜索向量、目标名、阈值、分页池、`properties` 的名字交给 `Index.objectVectorSearch` | 存储层用候选索引挑相似对象；不是 `title` 下有倒排才召回。`distance` 的输出开关不改变搜索查询是否传阈值 |
| 候选汇合 | 每个分片回 UUID/score/distance，索引在有多片时按分组或排序或距离归并，随后 `getStoreObjects` 返回目标页 | 不同结果项在 `search.Result` 中保留 `ID`、`Dist`、`Schema`、向量槽等，引用字段此时仍可能是已编码 beacon |
| 引用补全 | 假如前三项中有 5 个唯一的 `sources` uuid，`dedupJobList` 合成对 `Journal` 的一次 `MultiGet`，返回后若含下一级引用且有选择才继续 | 不是每条主结果各做一次查询。只有选中的目标类解析出 `search.LocalRef` 才走对应的 GraphQL union 分支；未选的属性/目标不会被 GraphQL output 自行带入 |
| 结果填装 | Explorer 按 `AdditionalProperties` 装 `_additional`，包括所选的命名向量；refcache 目标字段变为目标 schema，reference resolver 注入类型名供 union 分派 | `search.Result.Schema` 变作字母输出时还会有附加映射；若引用对应对象缺失，下游解析目标属性可得到空，而非保证有占位对象 |

若改为无近邻但有 `bm25`，Ast 仍含同样的 `title` 与引用树，但计划中的向量槽为空、`KeywordRanking` 有值，Explorer 先走关键词分支。未指定 BM25 搜索属性时 Index 根据倒排可搜索性补默认列表，分片再按筛选或 BM25 执行；输出字段排序与前一个分支不共享。若只有普通分页，计划的路由落到列表路径，没有 seed vector，默认不输出默认向量。三个入口都往返回对象填装相应附加项，但数据库取数与引用补全的窗口受该类型路径改变。

## 关键取舍

| 取舍 | 实际收益 | 代价或未保证的事 |
|---|---|---|
| GraphQL schema 按类单独构建，引用用 union | 类型强，可自动校验字段和在不同目标类下限定子字段 | 生成大量类型；缺引用目标必须显式处理；代码包含针对 GraphQL 库 AST 的片段取类名变通 |
| 静态类型构造与运行时解析分开 | 服务启动构建和注册类型，模块能在每次查询时改入口参数 | `resolveGet` 落实边界，实际索引侧会再加独立默认、权限与校验 |
| 原树留在 Explorer、名字清单与附加标志下逐层交 | 文档结构对应引用递归，检索后端仍为多索引复用 | 数据结构不属于可直接调度的模式化计划；字段选择保留不意味着总 IO 必然下降 |
| 引用展开以引用源页为起点集中补全 | 用多层批量与请求内去重把往返做少，可复用已有本地对象 | 引用展开仍在主查询之后，深遍历有深度护栏；不选引用字段则跳过补全 |
| 大量选项覆盖向量附加、权重和分组 | 同一 Get 返回检索及相关信息 | `nearVector`、`bm25` 排序的可组合性有限，并非传入所有参数就能混合执行 |

<figure class="wiki-viz" data-viz="weaviate-get-project-steps" data-kind="step-machine" data-title="字段选择：每一片 AST 变成展示、补全或执行约束"></figure>

## 边界与常见误解

- **字段选得少会把没选的对象都裁掉？** 不能把所有“只取某字段”理解成任意索引剪枝。属性名清单下到分片用于读取/补全；选候选仍依赖 where、near 和关键词参数与索引。图把它叫投影阶段是有意保留“输出标记”，不是承诺物理上只读某个字段。
- **`ReferenceQuery` 与 `isPrimitive` 决定一切数据解码？** `isPrimitive` 是 AST 形状的识别，并不表示引用解析时所有查询都自动加载目标全集。普通读的 `NoProps` 能让 `ResolveReferences` 直接跳过；过滤、结果打分和几何索引取数等阶段仍可各自读取所需对象载荷。不能据此认为所有未选属性总在堆上已被解析。`IsRefOrigin` 与 `ReferenceQuery` 存在的语境也表明内部引用读取和用户展示不同，别把二者当成同一个开关。
- **GraphQL 的 Get 只有向量查询？** 除了向量，active 关键词与列表分支是分开的，`hybrid` 还需 `getClassList` 的 Hybrid 路径。`where` 可以出现在多条路径，含阈值/有向量不是唯一分支条件。模块近邻可提供语义向量目标，直接 `near*` 与模块参数要做兼容性与类型校验。
- **字段树能无界展开？** 生成语法允许引用递归形状，但实际执行由 `probeForRefDepthLimit` 挡深，`Cacher` 还有每层批量读取。客户端可无限制地在 GraphQL 文档中构造环或极大别集，不代表会一刻内无限循环。
- **一个字段错在哪一层都报同一类错？** 生成 schema、提取无效片段、深度遍历、内存过滤时类型转换等各有不同位置。生成 schema 后解析请求还有 GraphQL 自身校验，包括选择字段、标量叶子的子选择和输入参数形态；这些应由对应的 GraphQL 校验路径报告，不能把 `extractProperties` 当成完整类型检查器。权限与参数解析同样有各自入口；索引和分片再把输入转为候选与对象，执行层的错误不应一般化为一套“查询形状”错误。

## 源码落点

| 源码路径与符号 | 角色 |
|---|---|
| `local/get/get.go#Build`、`class_builder.go#kinds`、`classField` | Get 类型树、类字段、别名共享引用 |
| `class_builder_fields.go#primitiveField`、`buildGetClassField`、`resolveGet` | 叶子类型、参数、授权与 `GetParams` 装填 |
| `class_builder_references.go#referenceField`、`makeResolveClassUnionType` | 跨类选择与结果类型恢复 |
| `class_builder_fields.go#extractProperties`、`class_builder_nested.go#parseNestedProperties` | 复用同一选择提取器处理片段、附加与嵌套 |
| `entities/search/select_property.go`、`entities/dto/dto.go` | 内部树与查询参数结构 |
| `traverser_get.go#GetClass`、`explorer.go#GetClass`、`getClassVectorSearch` | 深浅护栏、路径选择、向量与结果后处理 |
| `adapters/repos/db/search.go#SparseObjectSearch`、`VectorSearch`、`ResolveReferences` | 属性名单、索引取数、引用补全接口 |
| `adapters/repos/db/index.go#objectSearchByShard`、`objectVectorSearch` | 按路由拉候选、跨分片归并 |
| `adapters/repos/db/refcache/cacher.go#Build`、`dedupJobList` | 每层汇总任务、去重、循环引用与下一层展开 |

## 参考

- [Weaviate 仓库的 local/get 实现](https://github.com/weaviate/weaviate/tree/main/adapters/handlers/graphql/local/get)
- [GraphQL 官方规范：选择集与片段](https://spec.graphql.org/)
- [Weaviate GraphQL Get API 文档](https://docs.weaviate.io/weaviate/api/graphql/get)
- 本文以当前源码实际实现为准；示例中的向量是查询本身，不是实测或基准数据。

## 与主核 / AI 的关系

数据库执行计划通常是索引与 join 的算子树，而 Weaviate 这条入口的前半段是一套共享 schema 的类型生成器和投影选择树。对 AI 检索应用，分清**召回条件、候选池、结果投影**有价值：agent 的上下文窗口很小，最终常只需要标题、证据片段、score 和少量引用，没必要把完整向量与正文 html 都送回模型。字段少能减少序列化、传输、引用额外读取；但“少拿输出”不能免除过滤、候选召回或实体的索引工作，成本观察要按那些门限计量。

与主核的交叉点，是给 GraphQL 与 REST 共用 `dto.GetParams`、结果结构与存储能力，而不是让每个协议各自实现出另一个查询引擎。可借鉴的是片段选择与递归引用解析的边界清晰，也需保留布局解码与输出投影分开的警示。上面将分片并行、总候选合并称为内部执行路径；若试图真正做成通用 explain plan 或成本模型，还需要额外的查询语义和资源估计，当前字段抽取与 schema builder 不提供那层保证。
