---
project: vespa
feature: ranking-profile-selection
title: Ranking：排序配置选择与临时排序
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/search/query/Ranking.java
    symbols: [Ranking, PROFILE, RANKFEATURES, getProfile, setProfile, getArgumentType, prepare, hasRankProfile]
  - path: container-search/src/main/java/com/yahoo/search/query/ranking/RankFeatures.java
    symbols: [RankFeatures, put, prepare, getTensor, isFeatureName]
  - path: container-search/src/main/java/com/yahoo/search/query/ranking/SecondPhase.java
    symbols: [SecondPhase, RERANK_COUNT, TOTAL_RERANK_COUNT, prepare]
  - path: container-search/src/main/java/com/yahoo/search/query/ranking/MatchPhase.java
    symbols: [MatchPhase, maxHits, totalMaxHits, getAttribute, prepare]
  - path: container-search/src/main/java/com/yahoo/search/query/properties/RankProfileInputProperties.java
    symbols: [RankProfileInputProperties, rankProfileInput]
  - path: container-search/src/main/java/com/yahoo/search/schema/SchemaInfo.java
    symbols: [rankProfileInput, profilesNamed, InputType]
  - path: container-search/src/main/java/com/yahoo/prelude/fastsearch/VespaBackend.java
    symbols: [search, getDocumentDatabase, rankProfiles, containsKey]
  - path: container-search/src/main/java/com/yahoo/prelude/cluster/ClusterSearcher.java
    symbols: [mergeWith, rerankCount, keepRankCount, matchPhase]
  - path: container-search/src/main/java/com/yahoo/search/dispatch/rpc/ProtobufSerialization.java
    symbols: [mergeToSearchRequestFromRanking, setRankProfile, mergeRankProperties]
  - path: searchcore/src/vespa/searchcore/proton/matching/matcher.cpp
    symbols: [_rankSetup, configure, compile, HeapSize, ArraySize, select_sort_features]
  - path: searchcore/src/vespa/searchcore/proton/matching/match_tools.cpp
    symbols: [MatchTools, create_first_phase_program, create_second_phase_program, has_second_phase_rank]
  - path: config-model/src/main/java/com/yahoo/schema/derived/RankProfileList.java
    symbols: [RankProfileList, deriveRankProfiles, RawRankProfile, processRankProfiles]
---

# Ranking：排序配置选择与临时排序

## 先讲个场景

你写好一份 `.sd`，给 `music` 文档类型定义了三个排序配置：`default` 用 BM25 打分，`popularity` 按播放量排，`semantic` 用向量内积加一点文本分。上线后你想做 A/B：同一批查询，一半用户走 `popularity`、一半走 `semantic`，而且临时把精排的候选数从 100 调到 200 看看效果。

如果你把这三个配置都写进应用包、每次调参都重新部署一遍，A/B 实验就没法做了。Vespa 的做法是**把"选哪份配置"和"这次请求临时改什么"拆成两条独立的线**：请求里的 `ranking.profile` 只负责选一个名字，这个名字必须是 schema 里已经注册好的配置；而 `ranking.rerankCount`、`ranking.features`、`ranking.matchPhase.maxHits` 这些是查询期参数，直接盖在选中的配置上，不必重新发应用包。内容节点拿到请求后，按选中的配置创建排名程序，先给所有候选算一次首相位分，再只对堆里前若干名算次相位分，最后排序截断。

这里有三个容易踩的点。第一，`ranking.profile` 写了一个不存在的名字，不是回落到 `default`，而是直接报"invalid query parameter"——校验发生在容器侧，请求根本不会下发。第二，查询期改的那些参数有优先级：请求里显式给了就用请求的，没给才回落到 schema 配置里的默认值，这个回落逻辑集中在 `ClusterSearcher`。第三，排序永远只对候选做，不对全库做——`HeapSize`、`ArraySize` 决定保留多少候选，次相位只在这批候选上重算。这一页就把"选配置 → 算特征 → 排候选"这条链从容器讲到 proton。

## 一句话职责

`Ranking` 把请求里的排序意图收拢成两类：一类是 `profile` 名字（缺省 `default`），经 `VespaBackend.search` 用 `schema().rankProfiles().containsKey()` 校验后由 `ProtobufSerialization.setRankProfile` 下发；另一类是 `RankFeatures` / `RankProperties` / `SecondPhase` / `MatchPhase` 等子对象携带的查询期覆盖值，经 `prepare()` 写进属性表下发；内容节点用选中的配置从 `_rankSetup` 创建首/次相位排名程序，只对候选算分与截断。

## 机制是什么

### 两条线：选配置与改参数

`Ranking.getProfile()` 在任何时候都返回一个非空字符串——字段 `profile` 为 null 时返回字面量 `"default"`，`setProfile` 用 `Objects.requireNonNull` 拒绝 null。`hasRankProfile()` 则看字段是否真的被显式设过，它只用于 FS4 序列化时判断要不要带 profile 字段。这两个方法的分工说明了一件事：**"默认配置"不是一份全局共享的对象，而是"没显式指定时用 default 这个名字"的约定**。

选型这条线下发的是名字： `ProtobufSerialization.mergeToSearchRequestFromRanking` 第一句就是 `builder.setRankProfile(ranking.getProfile())`。内容节点侧按这个名字找到 `RankSetup`（由 config-model 编译出的 `rankprofiles.cfg` 装配），再 `configure()` + `compile()`。

改参数这条线下发的是键值：`Ranking.prepare()` 依次调用 `rankFeatures.prepare`、`matchPhase.prepare`、`secondPhase.prepare`、`matching.prepare`、`softTimeout.prepare`，把各子对象里的显式设置翻译成 `vespa.*` 形式的内部属性写进 `RankProperties`，再由 `mergeRankProperties` 下发。这两条线互不依赖——你可以只选配置不改参数，也可以只改参数不改配置（用 `default`）。

<figure class="wiki-viz" data-viz="vespa-ranking-two-paths" data-kind="graph-relate" data-title="Ranking 到命名配置与查询期参数两条下发路径：一条走 schema 校验，一条走 prepare 属性表"></figure>

### 命名配置走 schema 校验，查询期参数走属性表

`VespaBackend.search` 在优化查询树之前就做了一道检查：`if (!getDocumentDatabase(query).schema().rankProfiles().containsKey(query.getRanking().getProfile()))` 直接返回 `ErrorMessage.createInvalidQueryParameter(...)`。这意味着 profile 名不是任意字符串，而是必须在 schema 的 rank profile 表里存在。`getDocumentDatabase` 优先看 `model.restrict` 里唯一的文档类型，取不到就用默认文档库——多 schema 应用里，profile 名是在**特定文档类型的 schema** 里校验的。

查询期参数完全不走这道校验。`ranking.features.query(myvector)` 里放一个张量、`ranking.rerankCount` 放一个整数，它们没有被名字查找，而是经 `prepare()` 写进属性表。`RankProfileInputProperties` 倒是会查 schema——它用 `schemaInfo.rankProfileInput(name.last(), query.getRanking().getProfile())` 找 rank feature 在选中配置里的声明类型，用于把请求里的字符串值转成张量。但这是**类型转换**，不是"配置存在性校验"：查不到声明时它报的是输入类型错误，而不是 profile 不存在。

### 查询期覆盖的优先级：请求值优先，schema 值兜底

`ClusterSearcher` 集中处理了三组覆盖的回落逻辑。`rerankCount` / `totalRerankCount`：若请求里两者都空且 schema 在，就从 `schema.rankProfiles().get(profile).secondPhase()` 取 `rerankCount()` 与 `totalRerankCount()`。`keepRankCount` / `totalKeepRankCount`：同样在两者都空时回落到 profile 的 `keepRankCount()`。`maxHits` / `totalMaxHits`：在两者都空时回落到 `profile.matchPhase()` 的对应值。

这个"两者都空才回落"的条件很关键：只要请求里显式给了其中任何一个（哪怕是 0），就不看 schema 默认值。所以想"关掉"某项覆盖，得显式设值，而不是留空——留空等于"用配置里的默认"。这是一种常见的配置语义陷阱：空值代表"继承"，不代表"关闭"。

### 排序只对候选做，不对全库做

内容节点的 `matcher.cpp` 在 `match` 阶段根据 rank setup 决定要保留多少候选：`HeapSize::lookup(rankProperties, _rankSetup->getHeapSize())` 与 `ArraySize::lookup(...)` 分别从请求属性和 schema 配置里取值。`MatchTools` 用 `_rankSetup.create_first_phase_program()` 给所有候选算首相位分，若有次相位（`!getSecondPhaseRank().empty()`）再用 `create_second_phase_program()` 只对堆里的前 `rerankCount` 名重算。这套设计让昂贵的特征只作用在少量候选上——这是 Vespa 能在大规模语料上做复杂排序的根本原因。

### 它不解决什么

它不提供"把一段排序表达式直接写进请求、绕过 schema"的能力——`ranking.profile` 必须是已注册的名字，源码里没有把表达式当 profile 名解析的路径。它不在容器侧算分——容器只组装请求与属性，真正的打分在内容节点。它不保证查询期参数一定生效——`matchPhase.prepare` 在 `attribute == null || (maxHits == null && totalMaxHits == null)` 时直接返回，什么都不写，所以只给 `maxHits` 而没给降级属性时，这条参数不会进属性表。

### 上下游是谁

- **上游**：`Query` 的属性链在 `Query.init` 里挂 `RankProfileInputProperties`，把 `ranking.*` 参数映射到 `Ranking` 的各字段；`Ranking.getFrom(Query)` 按 CompoundName 从属性链取回整个对象。
- **下游**：`ProtobufSerialization` 把 profile 名与各属性写进 search request；内容节点 `Matcher` 用 `RankSetup` 创建排名程序。
- **来源**：schema 里的 rank profile 由 config-model 的 `RankProfileList.deriveRankProfiles` 编译成 `RawRankProfile`，再导出为 `rankprofiles.cfg` 分发到内容节点——这是"改配置要重发应用包"的原因。

## 数据结构长什么样

### Ranking 的字段与参数类型表

`Ranking` 持有 `location`、`profile`、`sorting`、`listFeatures`、`queryCache`、`keepRankCount`、`totalKeepRankCount`、`rankScoreDropLimit` 八个基本字段，外加 `RankProperties`、`RankFeatures`、`MatchPhase`、`SecondPhase`、`GlobalPhase`、`Matching`、`SoftTimeout`、`Significance` 八个对象字段和一张 `elementGap` 映射。所有对象字段在构造函数或字段初始化里建好，`getXxx()` 从不返回 null——调用方可以直接 `getFeatures().put(...)`。

`argumentType` 是一张 `QueryProfileType`，把请求参数名映射到类型。字段按固定顺序加入，源码注释写明"顺序很重要，因为 rank feature 转换依赖其他字段已经设置"—比如 `profile` 排在 `features` 前面，这样 `RankProfileInputProperties` 在转换特征值时已经知道选中了哪个配置。`argumentType.setStrict(true)` 让未声明的参数被拒，而不是静默忽略。

<figure class="wiki-viz" data-viz="vespa-ranking-three-stage" data-kind="sequence-diagram" data-title="选配置、算特征、排候选三阶段时序：容器选 profile、prepare 写属性、内容节点对候选算分截断"></figure>

### RankFeatures：数值、张量与字符串三种值

`RankFeatures.put` 有三个重载：放 `double`、放 `Tensor`、放 `String`。放张量时有个关键动作——若张量只有一个格子（`value.asDouble()` 能成功）就降成数值存，否则原样存张量。这解释了为什么同一个 `ranking.features.query(q)` 既能接收标量也能接收向量。`getTensor` 是反向的：数值会被 `Tensor.from(Double)` 包成单格张量返回。

`prepare` 是查询期参数的搬运工：遍历特征表，键以 `query(` 开头且以 `)` 结尾的（如 `query(q)`），把括号内的名字抽出来放进 `RankProperties`；键以 `$` 开头的（如 `$myParam`），去掉 `$` 后也搬过去。搬走后特征表里就不再有这些键。源码注释说得很直白："对用户隐藏 query feature 的值其实是作为 rank property 下发、由后端 query feature executor 捡起来这件事"。

### SecondPhase 与 MatchPhase：可覆盖的覆盖值

`SecondPhase` 声明了三个字符串常量 `rerankCount`、`totalRerankCount`、`rankScoreDropLimit`，各自有 getter/setter 与 `prepare`。`MatchPhase` 则有 `attribute`、`ascending`、`maxHits`、`totalMaxHits`、`maxFilterCoverage`、`diversity` 六个字段。`prepare` 只在降级属性与命中上限都给出时才写属性：`attribute` 写 `vespa.matchphase.degradation.attribute`，`ascending` 为真时额外写 `vespa.matchphase.degradation.ascendingorder=true`（后端默认降序），`maxFilterCoverage` 写覆盖上限，再调 `diversity.prepare`。

### RankProperties：内部属性的汇聚点

`RankProperties` 是一张 `CompoundName → Object` 的映射，提供 `put`、`get`、`remove`、`asMap`、`encode`。它同时接收查询期参数（`Ranking.prepare` 写进去的）和配置期参数（`RankSetup.configure` 从 `rankprofiles.cfg` 读的），内容节点在 `lookup` 时按"请求属性优先、配置默认兜底"的规则取值。这张表是"选配置"与"改参数"两条线最终汇合的地方。

### schema 侧的 RankProfileList

`RankProfileList.deriveRankProfiles` 先为 `default` 造一个 `RawRankProfile`，再按依赖就绪顺序（`areDependenciesReady`）分批 `processRankProfiles`，用线程池并发构造。`RawRankProfile` 的构造里 `rankProfile.compile(queryProfiles, importedModels)` 把声明期表达式编译成可执行形式，并且刻意不长期持有 `RankProfile` 对象（注释说它"very large and memory hungry"）。这份编译结果导出成配置，查询期容器与内容节点都从配置里读，不重新编译表达式——这是"改表达式要重发应用包、改参数不用"的物理原因。

| 结构 | 位于 | 装什么 | 谁读它 |
|---|---|---|---|
| `Ranking` | 容器查询对象 | profile 名 + 八个覆盖对象 | `ProtobufSerialization` |
| `RankFeatures` | `Ranking` 内 | 名字到数值/张量/字符串的映射 | `prepare` → `RankProperties` |
| `RankProperties` | `Ranking` 内 | `vespa.*` 内部属性 | 内容节点 `lookup` |
| `RankSetup` | 内容节点 | 配置期排序程序与默认值 | `Matcher::match` |
| `RankProfileList` | config-model | `RawRankProfile` 表 | 导出为 `rankprofiles.cfg` |

## 怎么实现的

### 第一步：请求参数灌进 Ranking

`Query.init` 把请求 URI 里的 `ranking.profile`、`ranking.features.*`、`ranking.rerankCount` 等参数交给属性链。`QueryProperties` 用 `GetterSetter` 把 `ranking.profile` 直接绑到 `query.getRanking().setProfile(...)`，把 `ranking.rerankCount`（已废弃）绑到 `setRerankCount`。`Ranking.getFrom(Query)` 按 `argumentTypeName`（即 `"ranking"`）从属性链取回整个对象，所以后续 searcher 拿到的都是同一份 `Ranking` 实例。

### 第二步：profile 名的存在性校验

`VespaBackend.search` 一进来先看查询树根是否为 null 或 `NullItem`，是就返回空结果。接着调 `getDocumentDatabase(query).schema().rankProfiles().containsKey(query.getRanking().getProfile())`。`getDocumentDatabase` 优先用 `model.restrict` 里唯一的文档类型名去 `documentDbs` 里找，找不到就返回默认库。校验失败时返回 `createInvalidQueryParameter`，消息里带着 schema 与 requested profile 名。这道校验在查询树优化之前，所以一个拼错的名字不会浪费任何优化算力。

### 第三步：查询树优化与文档库解析

校验通过后依次调 `QueryRewrite.optimizeByRestrict`、`optimizeAndNot`、`collapseSingleComposites`。优化后再检查一次根节点（优化可能把它变成 null）。然后 `resolveDocumentDatabase(query)` 把文档库名写进 `model.documentDb`（`setDocumentDb(documentDb.schema().name())`），让后续下发知道查哪个 schema。这一步之后 profile 名与 schema 就绑定了——内容节点收到的请求里带的是名字，但实际使用的是该文档库配置里的排序程序。

### 第四步：prepare 把子对象翻译成内部属性

`Ranking.prepare()` 是查询期参数的收口点。它依次调 `rankFeatures.prepare(rankProperties)`（搬 `query(x)` 与 `$x`）、`matchPhase.prepare(rankProperties)`（写降级属性）、`secondPhase.prepare(rankProperties)`、`matching.prepare(rankProperties)`、`softTimeout.prepare(rankProperties)`。`prepareNow(freshness)` 若请求给了 freshness 且 `vespa.now` 未设，就写入参考时间戳。若 `rankScoreDropLimit` 非空，写 `vespa.hitcollector.rankscoredroplimit`。最后遍历 `elementGap` 写 `vespa.matching.element_gap.<field>`。

这一步的关键性质是**幂等与单向**：它只从子对象往 `RankProperties` 写，不反向修改子对象（除了 `RankFeatures.prepare` 会 `features.remove` 搬走 query feature）。所以同一份 `Ranking` 被 clone 后各 clone 独立 prepare，不会互相污染。

### 第五步：覆盖值的回落由 ClusterSearcher 决定

`ClusterSearcher` 的 merge 逻辑按"请求给了就用请求"的规则工作。`rerankCount` 与 `totalRerankCount` 两者都空时，从 schema 的 profile 取 `secondPhase().rerankCount()` / `totalRerankCount()`；`keepRankCount` / `totalKeepRankCount` 都空时取 `profile.keepRankCount()`；`maxHits` / `totalMaxHits` 都空时取 `profile.matchPhase().maxHits()` / `totalMaxHits()`。

这里有一处值得记的细节：**回落是按配置对象的 getter 取值，不是按 rank setup 的运行时默认**。也就是说，schema 里写的 `second-phase rerank-count: 100` 会在容器侧被读出来填进请求，再下发到内容节点——内容节点收到的请求里已经有明确的值，不需要二次推断。这让内容节点的逻辑更简单：它只需 `lookup(rankProperties, setupDefault)`，请求里有的直接用。

### 第六步：类型化的 query feature 输入

`RankProfileInputProperties.rankProfileInput(name.last(), query.getRanking().getProfile())` 通过 `SchemaInfo` 查 rank feature 的声明类型。`SchemaInfo.rankProfileInput` 在 `profilesNamed(rankProfile)` 里找所有同名 profile，逐一看 `profile.inputs().get(rankFeature)`；配置里有冲突声明时抛 `IllegalArgumentException`（"Conflicting input type declarations"），一个都没有则返回 null。找到的类型决定请求里的字符串值怎么转成张量——比如一个声明成 `tensor<float>(d[768])` 的 `query(q)`，请求里给的 JSON 数组按这个维度解析。

这条路径不校验 profile 是否存在于当前 schema，而是"在会话涉及的所有 schema 里找同名 profile"——多 schema 会话里同名但类型冲突的配置会在这里报出来。它与 `VespaBackend.search` 的 `containsKey` 是两道不同的检查：前者管类型转换，后者管配置存在性。

### 第七步：下发到内容节点

`ProtobufSerialization.mergeToSearchRequestFromRanking` 把 profile 名与各属性写进请求：`builder.setRankProfile(ranking.getProfile())`，`ranking.getQueryCache()`  control 特征缓存，`ranking.getSorting() != null` 时 `mergeToSearchRequestFromSorting`，`ranking.getLocation()` 写地理位置，特征表经 `MapConverter` 写进 `featureMap`，`mergeRankProperties` 把属性表写进 `rankProperties` 与张量属性字段（`addTensorRankProperties`）。`StreamingVisitor` 则走另一条路：`params.setLibraryParameter("rankprofile", query.getRanking().getProfile())`。

下发之后，容器侧的工作就结束了。内容节点拿 profile 名找到自己的 `RankSetup`——这份 setup 是应用包部署时由 config-model 编译好、随配置分发下来的，查询期不再编译表达式。

### 第八步：内容节点装配排名程序

`matcher.cpp` 里 `_rankSetup = std::make_shared<search::fef::RankSetup>(_blueprintFactory, _indexEnv)`，随后 `_rankSetup->configure()` 读配置值、`_rankSetup->compile()` 编译（失败则抛 "failed to compile rank setup"）。`MatchTools::RankProgram` 用 `_rankSetup.create_first_phase_program()` 建首相位程序，若有次相位用 `create_second_phase_program()`，另外还有 `create_match_program()`、`create_summary_program()`、`create_dump_program()` 五套程序。每套程序是一条特征依赖链，由 `setup()` 装配。

`has_second_phase_rank()` 看的是 `_rankSetup.getSecondPhaseRank().empty()`——配置里没写次相位表达式就没有次相位程序。这解释了为什么"选一份只有首位相位的配置"能让查询更快：省掉一次对前若干名的重算。

### 五套程序的分工与 setup 顺序

`MatchTools` 提供 `setup_first_phase`、`setup_first_phase_and_sort`、`setup_second_phase`、`setup_match_features`、`setup_summary` / `setup_dump` 等入口，各自调 `_rankSetup` 的建程序方法（如 `create_match_program()`）再 `setup()` 装配。`setup_first_phase_and_sort` 最复杂：先建 sort program 并记下 `_sort_seeds`（排序特征的种子索引），再由 `HandleRecorder` 记录这次 setup 注册了哪些 handle——这决定解包阶段要不要 unpack 额外字段。若 `match_with_ranking` 为真，才额外建首相位程序。这套"先记 handle、再建程序、最后 tag match data"的顺序，保证了只有真正被排序/打分引用的字段才被解包，没被引用的不浪费 IO。

`TermwiseLimit::lookup(_queryEnv.getProperties(), _rankSetup.get_termwise_limit())` 在首相位 setup 时就把 termwise 限制写进 match data。这个限制控制"一个词项最多贡献多少候选"，是防止热点词淹没排序的闸门——它在程序装配阶段就固定下来，排序阶段只读不改。

### 第九步：候选集与截断

`Matcher::match` 在 match 阶段算出 `heapSize = HeapSize::lookup(rankProperties, _rankSetup->getHeapSize())` 与 `arraySize = ArraySize::lookup(...)`。`select_sort_features` 按请求的排序规格选出排序特征。首相位对通过匹配的候选全量算分，保留 heapSize 个到堆里；次相位只对堆里的候选重算（数量由 `rerankCount` 控制）；最终排序后只返回 `hits` 条。

这条链把"排序只对候选做"落到了具体的数据结构上：堆的大小是旋钮，次相位的作用域被堆边界卡住。想让昂贵特征生效得更广，就得调大 `rerankCount` 或 `heapSize`——代价是线性增长的特征计算量。

### 第十步：全局相位在容器侧收尾

多内容节点各自返回本地 Top-k 后，容器侧还有一次 `GlobalPhaseRanker`。它用 `evaluator.getGlobalPhaseSetup(query.getRanking().getProfile())` 按同一 profile 名找全局相位配置，合并各节点的候选再重排。`GlobalPhase` 子对象携带 `rerankCount` 与 `rankScoreDropLimit`，与 `SecondPhase` 名字相似但作用域不同：次相位在内容节点内、全局相位在容器侧跨节点。

<figure class="wiki-viz" data-viz="vespa-ranking-override-matrix" data-kind="matrix-grid" data-title="排序写法与生效配置的对应矩阵：profile 改动要重发应用，查询期参数不必"></figure>

## 一次操作里数据怎么变

看一次 A/B 请求：`ranking.profile=popularity`、`ranking.rerankCount=200`、`ranking.features.query(boost)=1.5`，查询 `hits=10`。

1. **解析**：`Query.init` 把三个参数挂进属性链。`Ranking.getProfile()` 返回 `"popularity"`，`secondPhase.rerankCount` 被设为 200，`RankFeatures` 里多一条 `query(boost) → 1.5`。
2. **校验**：`VespaBackend.search` 调 `schema.rankProfiles().containsKey("popularity")`，命中，继续。`resolveDocumentDatabase` 把文档库名写进 model。
3. **回落**：`ClusterSearcher` 看请求里已有 `rerankCount=200`，不从 schema 取默认；`keepRankCount`、`maxHits` 都没给，分别回落到 profile 的配置值。
4. **prepare**：`RankFeatures.prepare` 发现 `query(boost)` 符合 `query(...)` 模式，把它搬到 `RankProperties` 里变成键 `boost → 1.5`。`SecondPhase.prepare` 把 200 写进属性表。
5. **下发**：`ProtobufSerialization` 写 `rankProfile="popularity"`、`rankProperties` 里带着 boost 与 rerankCount。内容节点收到请求，用 `"popularity"` 找到自己的 `RankSetup`。
6. **算分**：`Matcher::match` 取 `heapSize` 与 `arraySize`，`create_first_phase_program()` 对所有命中候选算首相位分，保留堆大小个；`create_second_phase_program()` 对堆里前 200 名重算。boost 特征由 query feature executor 从属性 `boost` 里取出 1.5 参与计算。
7. **截断返回**：排序后取前 10 条回容器。`GlobalPhaseRanker` 若配置里有全局相位再合并重排一次，最终交给调用方。

整条链里最值得记住的是**名字与参数是两条独立的通道**：profile 名字决定用哪套编译好的程序，参数决定这套程序这次怎么跑。改名字不用重发应用（只要名字已注册），改表达式必须重发（要重新编译 `rankprofiles.cfg`），改参数两者都不用。

### 参数表的严格类型约束

第一步的"挂进属性链"不是无结构的键值塞入。`Ranking.argumentType` 是一张 `setStrict(true)` 的 `QueryProfileType`，字段按固定顺序注册：`profile`、`location`、`sorting`、`listFeatures`、`freshness`、`queryCache`、`rerankCount`、`keepRankCount`、……一直到 `features`、`properties`、`elementGap`。严格模式让未声明的参数被拒而不是静默丢弃——所以一个拼错的参数名（如把 `ranking.profile` 写成 `ranking.profl`）不会悄悄变成默认值，而是在属性链这一层就报错。顺序也有讲究：源码注释写明 rank feature 转换依赖其他字段已经设置，`profile` 排在 `features` 前面，这样后面做 `query(...)` 类型解析时已经知道选中了哪份配置。

`Ranking.getFrom(Query)` 按 `argumentTypeName`（即 `"ranking"`）从属性链一次性取回整个 `Ranking` 对象，所以后续所有 searcher 看到的是同一份实例。这也意味着 prepare 搬运 query feature 时 `features.remove(...)` 的副作用对全链可见——搬走之后任何 searcher 再从 `getFeatures()` 查 `query(boost)` 都拿不到值，只能从 `RankProperties` 取。

### 排序结果怎么回传：sortData

内容节点算完分后，每条命中把排序数据序列化进 `FastHit.sortData`，并记下当时用的 `Sorting`（`setSortData(byte[], Sorting)`）。容器侧的 `SortDataHitSorter` 取 `hitGroup.getQuery().getRanking().getSorting()`，若 `fhit.hasSortData(sorting)` 为真就直接用 `FastHit.compareSortData` 比较两份 sortData 排整页，不必回内容节点重算特征。这就是"排序在内容节点做、容器只按携带的排序键归并"的物理根据——也解释了为什么改排序配置不重发应用就能生效：请求里换了 profile，内容节点用新程序算出的 sortData 自然带着新口径。

反过来，若某条命中没有 sortData（比如来自不支持的子查询），`SortDataHitSorter` 会退回到 fallback 比较器。这种"有排序键用排序键、没有才退回兜底"的设计，让多路结果合并时不会因为个别结果缺数据而整体失败。

## 关键取舍

**严格校验 vs 静默回落。** profile 名不存在就报 invalid query parameter，而不是回落到 default。这让拼错名字立刻暴露，代价是灰度发布时必须先让新配置随应用包分发到所有节点，否则请求会失败。

**请求优先 vs 配置兜底。** `ClusterSearcher` 的"两者都空才回落"让请求能覆盖配置，但把"留空=继承、显式设值=覆盖"的语义压到了调用方身上。想关掉某项必须显式设 0，不能靠留空。

**编译期表达式 vs 查询期参数。** 表达式在 config-model 编译成程序，参数在 `prepare()` 里写进属性表。前者可优化、可校验、要重发；后者灵活、即时生效、但只在已有程序的框架内起作用。

**只对候选排序 vs 全库排序。** 堆大小与 rerank 数把昂贵特征限制在候选上，换来可扩展的延迟。代价是"好文档在首相位就被挤出堆"时，再贵的次相位也救不回来——这是召回与精排的分界。

## 边界与常见误解

- **以为 profile 名拼错会回落到 default，其实 `VespaBackend.search` 用 `containsKey` 校验后直接返回 invalid query parameter**：请求不会下发。
- **以为 `getProfile()` 会返回 null 表示"没设置"，其实它在字段为 null 时返回 `"default"`**：是否显式设置过要看 `hasRankProfile()`，那个方法只服务 FS4 序列化。
- **以为"带斜杠的临时排序表达式"能绕过 schema 校验，其实源码里没有把表达式当 profile 名解析的路径**：`ranking.profile` 只做名字查找；可临时改的是 `rerankCount`、`features`、`matchPhase` 这些查询期参数，它们走 `prepare()` 的属性表，不经过名字校验。
- **以为 `matchPhase.maxHits` 单独给就生效，其实 `MatchPhase.prepare` 在 `attribute == null || (maxHits == null && totalMaxHits == null)` 时直接返回**：没有降级属性或没给命中上限，这条参数不进属性表。
- **以为请求里 `rerankCount=0` 是"用默认值"，其实是显式覆盖成 0**：回落条件是"两者都空"，0 不是空，`ClusterSearcher` 不会去 schema 取默认。
- **以为次相位和全局相位是同一件事，其实次相位在内容节点内对本地堆重算，全局相位在容器侧跨节点重排**：两者名字相似但作用域与配置对象不同。
- **以为 `RankFeatures.put(Tensor)` 总是存张量，其实单格张量会被 `asDouble()` 降成数值存**：`getTensor` 反向把数值包成单格张量，所以同一特征名两种写法都能接。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `container-search/src/main/java/com/yahoo/search/query/Ranking.java` | `Ranking` | profile 名与八个覆盖对象的容器、prepare 收口 |
| `container-search/src/main/java/com/yahoo/search/query/ranking/RankFeatures.java` | `RankFeatures` | 数值/张量/字符串特征表与 query(...) 搬运 |
| `container-search/src/main/java/com/yahoo/search/query/ranking/SecondPhase.java` | `SecondPhase` | rerankCount 等次相位覆盖值 |
| `container-search/src/main/java/com/yahoo/search/query/ranking/MatchPhase.java` | `MatchPhase` | 降级属性与命中上限的 prepare 条件 |
| `container-search/src/main/java/com/yahoo/prelude/fastsearch/VespaBackend.java` | `containsKey` | profile 名的 schema 存在性校验 |
| `container-search/src/main/java/com/yahoo/prelude/cluster/ClusterSearcher.java` | `rerankCount` | 请求值优先、schema 值兜底的回落逻辑 |
| `container-search/src/main/java/com/yahoo/search/dispatch/rpc/ProtobufSerialization.java` | `setRankProfile` | profile 名与属性表的下发 |
| `searchcore/src/vespa/searchcore/proton/matching/matcher.cpp` | `_rankSetup` | 内容节点 configure/compile 与排名程序装配 |
| `config-model/src/main/java/com/yahoo/schema/derived/RankProfileList.java` | `deriveRankProfiles` | 声明期表达式编译成 RawRankProfile |

## 参考

- [Vespa 文档：Ranking](https://docs.vespa.ai/en/ranking.html)：rank profile 的声明、查询期覆盖参数与相位概念。
- [Vespa 文档：Rank features](https://docs.vespa.ai/en/reference/rank-features.html)：原生特征与 query feature 的取值规则。
- [Vespa 源码：Ranking.java](https://github.com/vespa-engine/vespa/blob/master/container-search/src/main/java/com/yahoo/search/query/Ranking.java)：请求排序参数的完整字段与 prepare 逻辑。

## 与主核 / AI 的关系

Ranking 的分层对 AI 检索系统有直接借鉴意义，五条工程启示如下。

1. **选型与调参要分开两条通道。** profile 名决定用哪套程序，查询期参数决定程序这次怎么跑。给 agent 设计检索接口时，把"选模型/策略"与"这次的覆盖值"分开，能让 A/B 实验不必重新部署。
2. **存在性校验要前置。** `VespaBackend.search` 在优化查询树之前就校验 profile 名，拼错立刻失败。让错误在流水线最前端暴露，能省掉后面所有无用计算。
3. **留空与显式设值要区分。** "两者都空才回落"的语义容易被误读成"设 0 等于默认"。给 agent 写配置合并逻辑时，最好用 Optional 或显式哨兵，把"未指定"和"指定为零"分开。
4. **昂贵计算要限制作用域。** 首相位全候选、次相位只对堆、全局相位跨节点——三层逐级收窄。这种"粗排全量、精排少量"的结构是复杂打分能落地的前提。
5. **编译期与查询期的边界要清楚。** 表达式编译进应用包、参数在请求里传，前者可优化可校验、后者灵活即时。分清哪些改动需要重新部署，是运维与实验设计的基本功。
