---
project: vespa
feature: query-request
title: Query：查询请求参数与分页排序上下文
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/search/Query.java
    symbols: [Query, init, timeoutOf, hits, offset, timeout, setHits, setOffset, setWindow, setTimeout, clone, copyPropertiesTo, yqlRepresentation, serializeSortingAndLimits]
  - path: container-search/src/main/java/com/yahoo/search/query/Model.java
    symbols: [Model, queryTree, getQueryTree, parse, clearQueryTree, setQueryString, QUERY_STRING]
  - path: container-search/src/main/java/com/yahoo/search/query/QueryTree.java
    symbols: [QueryTree, withRank, getRoot, setRoot]
  - path: container-search/src/main/java/com/yahoo/search/query/Ranking.java
    symbols: [Ranking, PROFILE, SORTING, getProfile, getSorting, argumentType]
  - path: container-search/src/main/java/com/yahoo/search/query/Presentation.java
    symbols: [Presentation, SUMMARY_FIELDS, getSummaryFields, bolding]
  - path: container-search/src/main/java/com/yahoo/search/query/properties/DefaultProperties.java
    symbols: [DefaultProperties, MAX_HITS, MAX_OFFSET, MAX_QUERY_ITEMS, get]
  - path: container-disc/src/main/java/com/yahoo/processing/request/Properties.java
    symbols: [Properties, chain, get]
---

# Query：查询请求参数与分页排序上下文

## 先讲个场景

一个 HTTP 请求带着 `?query=text&hits=20&offset=10&ranking.profile=default&timeout=2s` 进到容器。这几行参数落在一个对象上，然后被责任链上的七八个 Searcher 依次读到：有的读查询树改写它，有的读 `hits`/`offset` 决定取多少条，有的读 rank profile 决定用哪套排序，有的读 `timeout` 决定截止时间。如果每个 Searcher 都从原始 request map 里自己取值、自己转类型、自己补默认，代码会很快失控——同一个 `timeout` 可能在三个地方被解析成三个值。Vespa 的做法是把一次请求打包成一个 `Query`：查询树、排序、分页（hits/offset）、超时、展示配置都收在这一个对象里，各层只从这里取自己那一段。这一页拆开 `Query` 的字段布局、`init` 的拆包顺序、`Model` 里查询树的惰性解析，以及缺省值与显式值是怎么在属性链里分出高下的。读懂之后你会发现，所谓「一次请求」在容器里并不是一个扁平的参数表，而是一棵有层级的对象：标量字段、子对象、属性链各占一层，分工明确又彼此同步——这正是它能被多个 Searcher 反复改写而不乱的原因。

## 一句话职责

`Query` 是一次搜索请求的运行时载体：它持有查询树（`Model`）、排序配置（`Ranking`）、展示配置（`Presentation`）、分页（`hits`/`offset`）与超时，并把 HTTP 请求的参数按固定顺序拆进这些字段与一条属性链，让责任链各层共享同一份请求上下文。

## 机制是什么

### Query 是对象模型，不是参数字典

`Query extends com.yahoo.processing.Request implements Cloneable`。类注释说它包含三样东西：选择条件（可以是结构化布尔树、带注解的自然语言文本或两者组合）、一组「作为 Query 字段处理的通用参数」（hits、ranking、presentation 等）、以及一个可放任意对象的属性 Map。源码里有一条给开发者的提醒：「如果你想在这里加东西，你大概错了；要加状态就用 `properties.set("myNewState", new MyNewState())`」。这条约定把 `Query` 的字段集合锁得很紧：类自身只保留真正的一等公民，其余都走属性 Map。理解这一点，才能解释为什么 `hits`、`offset`、`timeout` 是 `Query` 的私有字段，而 `maxHits`、`rankfeature` 之类都只是属性链里的条目。

### 四段字段各占一块

`Query` 的一等公民可以归成四段。分页段是 `int offset = 0` 与 `int hits = 10`。超时段是 `long timeout = defaultTimeout`（`defaultTimeout = 500` 毫秒），外加一个 `dumpTimeout = 6*60*1000` 用于导出排序特征。查询树段是 `private Model model = new Model(this)`，真正的树藏在 `Model.queryTree` 里、惰性创建。排序段是 `private Ranking ranking = new Ranking(this)`，内含 profile、sorting 等。展示段是 `private Presentation presentation = new Presentation(this)`，管 summaryFields、bolding、format。再加上 `private Select select`（where 子句与分组）与 `public Trace trace`。这些子对象在字段声明处就地 new 出来，因此一个哪怕空构造的 `Query` 也已经具备完整的四段骨架。

### 属性链：三来源、按优先级查找

`init` 里最关键的构造是属性链。有 query profile 时，链的顺序是 `RankProfileInputProperties → QueryProperties → ModelObjectMap → RequestContextProperties → queryProfileProperties → DefaultProperties`；没有 profile 时走简化链 `RankProfileInputProperties → QueryProperties → PropertyMap → DefaultProperties`。链尾是 `DefaultProperties`，提供 `maxOffset=1000`、`maxHits=400`、`maxQueryItems=10000` 三个兜底值。类注释说明属性有三个来源：上游 Searcher 写进来的（黑板）、HTTP request 里的参数、以及 query profile 定义的默认值；查找时按「Searcher > request > profile」的优先级。`chain` 的实现就是让当前 Properties 找不到时转问下一个——所以「默认值在哪一层被补上」这个问题的答案是链尾的 `DefaultProperties`，而「显式值在哪覆盖」的答案是链头先命中先返回。

### 查询树是惰性解析的

`Model` 里 `queryTree` 注释写着「要执行的查询树，从 program 惰性创建」。`getQueryTree()` 调 `getQueryTree(true)`，若树为 null 就用 `ParserFactory.newInstance(type, ...)` 造解析器、`parser.parse(Parsable.fromQueryModel(this))` 得到树；`getQueryTree(false)` 在 null 时只造一个空 `QueryTree`、不解析。`setQueryString` 会 `clearQueryTree()` 把树清空，下次访问再解析。这个设计让「请求进来改树」的 Searcher 可以先拿树改、再放回去，而 `ClusterSearcher` 里那句 `query.getModel().getQueryTree(); // performance: parse query before cloning such that it is only done once` 说明解析时机可以被调用方主动提前，避免 clone 时重复解析。

### QueryTree 是语义根之上的一层薄壳

`QueryTree extends RootItem`，类注释说它「永远位于真正的语义根之上，方便替换根，自身没有搜索语义」。它是一个只有一个孩子（真正的根）的复合节点：设置位置 0 的子节点就是设根，删掉根就成 null 查询，只有在 null 查询时才允许 add。`withRank(Item)` 建一个 `RankItem`、把当前根和给定项都加进去、再设成新根——这是不改叶节点、只改树形来加排序的一个典型手法。这一层壳的价值在于：改写器可以整体换根而不碰语义节点本身。

### 一次操作里四段各取所需

请求进来后，`init` 先把 `timeout` 单独拿出来最早设置——注释明确说「后续属性转换必须在本查询的 deadline 内完成，而 deadline 取决于 timeout，所以 timeout 先设」。`timeoutOf(requestMap, queryProfile, queryProfileProperties)` 在 profile 允许覆盖时优先取 requestMap 里大小写不敏感的 `timeout`，否则退回 profile 属性。之后 `setPropertiesFromRequestMap` 把 request 参数灌进属性链，`setFieldsFrom` 再把映射到 Query 字段的属性按 query profile 类型转成正确类型写回对象。`select` 因为既可能是嵌套 JSON 前缀、又可能是普通表达式而要特殊处理。最后 `select.resolveGrouping()` 在建构造期就把分组表达式解析掉，让非法分组当场失败。

<figure class="wiki-viz" data-viz="vespa-query-four-segments" data-kind="struct-layout" data-title="Query 对象里查询树、分页、排序与超时四段的布局"></figure>

## 数据结构长什么样

### 一等公民字段与默认值

`offset=0`、`hits=10`、`timeout=500ms`、`dumpTimeout=6 分钟`、`noCache=false`、`groupingSessionCache=true`、`startTime` 取自 `httpRequest.creationTime(MILLISECONDS)`。这些是 `Query` 直接持有的基本类型字段，读写走 `getHits()/setHits(int)` 等访问器。`setHits` 在 `hits < 0` 时抛 `IllegalArgumentException`，`setOffset` 对负数同样拒绝，`setWindow(offset, hits)` 是同时设两者的便捷方法。`setTimeout(long)` 要求 `0 <= timeout <= 1000000000`，否则抛异常；`setTimeout(String)` 走 `ParameterParser.asMilliSeconds(timeoutString, timeout)` 把 `2s` 这类字符串解析成毫秒。`getTimeout()` 有个分支：若 `rankfeatures` 为真就返回 `dumpTimeout`，否则返回 `timeout`——导出排序特征时用长超时。

### 子对象：Ranking、Presentation、Model、Select、Trace

`Ranking` 的 `argumentType` 是 strict 的 `QueryProfileType`，字段有 `PROFILE`（别名 ranking）、`SORTING`（别名 sorting/sortspec）、`LIST_FEATURES`、`FRESHNESS`、`QUERYCACHE`、`KEEPRANKCOUNT`、`TOTALKEEPRANKCOUNT` 等；注释同样强调「字段顺序有影响，因为排序特征转换依赖其他字段先设好」。`Presentation` 也是 strict 类型，字段含 `SUMMARY_FIELDS`（摘要字段集合）、`SUMMARY`（summary class）、`BOLDING`、`TIMING`、`FORMAT`；`format` 默认是 `RendererRegistry.defaultRendererId`。`Model` 持有 `queryString`、`filter`、`defaultIndex`、`language`、`type` 等，`QUERY_STRING` 常量别名是 `query`。`Select` 承载 where 子句与分组，`Trace` 承载 trace/explain 级别。

### QueryProfileType 与 argumentType 的字段顺序

`Query` 自己的 `argumentType`（名为 `native`）是 builtin 类型，字段按固定顺序加入：`OFFSET`、`HITS`、`QUERY_PROFILE`、`SEARCH_CHAIN`、`NO_CACHE`、`GROUPING_SESSION_CACHE`、`TIMEOUT`、`SOURCENAME`、`PROVIDERNAME`、`MODEL`、`SELECT`、`DISPATCH`、`RANKING`、`PRESENTATION`、`TRACE`，然后 `freeze()`。这个顺序不是随意的——注释写「字段按此顺序设置，排序特征转换依赖其他字段已设置」。同理 `Ranking.argumentType` 与 `Presentation.argumentType` 都是 strict + builtin + freeze。三个类型合起来构成 query profile 的校验骨架：请求里的参数必须落在这些类型声明里，未知参数会被 strict 类型拒绝。

### 属性别名与 Native 属性

`propertyAliases` 由 `addAliases(Query.getArgumentType(), ...)` 从各 argumentType 的字段描述收集，做成不可变 Map；`Query` 构造时 `super(new QueryPropertyAliases(propertyAliases))`。这意味着 `ranking`、`sorting`、`hits`、`offset` 等别名在 request map 里都能被识别。`nativeProperties` 是 Query 下所有原生属性名的不可修改列表（`List.copyOf(namesUnder(...))`）。属性链里，`QueryProperties`、`RankProfileInputProperties`、`RequestContextProperties`、`DefaultProperties` 各管一段：前者关联 Query 与 profile 注册表，次者把 rank profile 输入转成属性，再次者暴露 request context，末者兜底常量。

### clone 的四段复制

`clone()` 调 `super.clone()` 再 `copyPropertiesTo(clone)`。后者逐段克隆：`model.cloneFor(clone)`、`select.cloneFor(clone)`、`ranking.cloneFor(clone)`、`trace.cloneFor(clone)`、`presentation.clone()`、`getContext(true).cloneFor(clone)`；然后把 clone 的属性父指针改指向 clone 自己并 assert；再逐个 `setTimeout(getTimeout())`、`setHits`、`setOffset`、`setNoCache`、`setGroupingSessionCache`，最后 `requestId = null`（每个克隆有自己的 request id）。这段揭示了一个要点：clone 不是简单字段拷贝——子对象要重新绑定父 Query、标量要通过 setter 走校验，`requestId` 要主动清空。

### QueryProfileType：四段共同的校验骨架

`Query`、`Ranking`、`Presentation` 各自的 `argumentType` 都是 builtin 且 `freeze()` 的 `QueryProfileType`，其中 Ranking 与 Presentation 还设了 `setStrict(true)`。`Query.argumentType` 名为 `native`，字段按固定顺序加入并冻结——这个顺序直接影响 `setFieldsFrom` 的写回次序。strict 意味着请求里出现未声明的参数会被拒绝，而不是静默忽略。三个类型合起来定义了「一个请求能写哪些参数、各自什么类型、别名是什么」：`hits`、`offset` 是 integer，`timeout` 是 string（便于 `2s` 这种带单位写法），`ranking` 是嵌套的 `QueryProfileFieldType(Ranking.getArgumentType())`。理解这一层，才能明白为什么请求参数不会「随便塞进去」——它们在进属性链之前就要经过 profile 类型的形状校验。

### requestMap 与 httpRequest：不可变的输入快照

`Query` 里 `private final HttpRequest httpRequest` 与 `private final Map<String, String> requestMap`，后者在构造时被 `Collections.unmodifiableMap` 包成只读视图。所有后续拆包都从这份快照读，责任链各层拿到的克隆共享同一份 requestMap 引用但不会改它。`startTime` 取自 `httpRequest.creationTime(TimeUnit.MILLISECONDS)`，是计算查询已耗时的基准——`getDurationTime()` 用当前时间减它，`getTimeLeft()` 再用 `getTimeout() - getDurationTime()` 得到剩余预算。把输入固化成不可变快照，是「各层拿到同一份请求」的物理保证之一。

<figure class="wiki-viz" data-viz="vespa-query-unpack-sequence" data-kind="sequence-diagram" data-title="请求进容器后 init 逐层拆包的时序"></figure>

## 怎么实现的

### 第一站：构造函数把请求与 profile 接进来

`Query(String, CompiledQueryProfile)` 先 `HttpRequest.createTestRequest(...)` 造一个测试请求，再转到 `Query(HttpRequest, CompiledQueryProfile)`，后者用 `request.propertyMap()` 取参数 map，转到 `Query(HttpRequest, Map, CompiledQueryProfile)`。这个构造函数里 `super(new QueryPropertyAliases(propertyAliases))` 建立别名解析，`this.httpRequest = request`、`this.requestMap = Collections.unmodifiableMap(requestMap)` 把请求与参数固化成不可变视图，最后 `init(...)`。还有一个 `Builder` 变体走 `private Query(Builder)`，把 embedders、zoneInfo、schemaInfo 一起传进 `init`——这是带语言处理与 schema 信息的完整路径。无论哪条构造路径，`init` 都是收口点。

### 第二站：init 先定 timeout，因为 deadline 影响后续转换

`init` 第一步 `startTime = httpRequest.creationTime(MILLISECONDS)`。接着 `queryProfile == null ? null : new QueryProfileProperties(queryProfile, embedders, zoneInfo)` 生成 profile 属性。然后是最关键的一步：`Object timeout = timeoutOf(requestMap, queryProfile, queryProfileProperties)`，若非 null 就 `setTimeout(timeout.toString())`——用 try/catch 吞掉 `IllegalArgumentException`，注释说「timeout 下面会被再设一次，那时才报非法」。为什么这么绕？因为下一步 `setPropertiesFromRequestMap` 的属性转换要受 deadline 约束，deadline 由 timeout 决定，所以 timeout 必须先落地，但校验错误要延后到正式设值路径统一报。

### 第三站：有 profile 时搭六段属性链

有 query profile 的分支里，`properties().chain(queryProfileProperties)` 先把 profile 属性接上，`properties().setParentQuery(this)` 绑定父查询，`setPropertiesFromRequestMap(requestMap, properties(), true)` 灌入请求参数（`ignoreSelect=true`，因为 select 要单独处理）。接着一次性 `chain` 出完整链：`RankProfileInputProperties(schemaInfo, this, embedders)` → `QueryProperties(this, queryProfile.getRegistry(), embedders)` → `ModelObjectMap()` → `RequestContextProperties(requestMap)` → `queryProfileProperties` → `DefaultProperties()`。然后 `setFieldsFrom(queryProfileProperties, requestMap)` 把映射到 Query 字段的 profile 值按类型写回。这条链的顺序就是查找优先级：前面的先命中，链尾 `DefaultProperties` 兜底。

### 第四站：无 profile 时走简化链

没有 query profile 时，`init` 走 else 分支：`properties().chain(new RankProfileInputProperties(...)).chain(new QueryProperties(...)).chain(new PropertyMap()).chain(new DefaultProperties())`，再 `setPropertiesFromRequestMap(requestMap, properties(), false)`（`ignoreSelect=false`）。这条链少了 `ModelObjectMap`、`RequestContextProperties` 与 profile 属性本身，但保留了 rank profile 输入、Query 属性、一个空 PropertyMap 与兜底默认值。好处是「没有 profile 就绕开那套复杂性与校验」，类注释直说 bypass these complications。

### 第五站：select 的双语义特殊处理

`select` 既可能是嵌套 JSON select 参数的前缀，又可能是一个普通 select 表达式，而 query profile 类型因为包含前者会禁止后者。所以 `init` 单独取 `Object select = requestMap.get(Select.SELECT)`，若为 null 再 `queryProfile.get(Select.SELECT, requestMap)`，非 null 就 `properties().set(Select.SELECT, select.toString())`。这样无论来源是哪，最终都以字符串形式进属性链，交由 `Select` 解析。最后 `properties().setParentQuery(this)` 再确认一次父指针，`select.resolveGrouping()` 在构造期解析分组表达式——注释说「分组可能引用后面才设的属性，所以等所有属性设完再 eager 解析，让非法分组在构造期就失败」。`trace.traceProperties()` 收尾。

### 第六站：setFieldsFrom 把属性写回一等公民字段

`setFieldsFrom(Properties, context)` 调 `setFrom("", properties, Query.getArgumentType(), context)`，按 `argumentType` 的字段顺序递归把属性值转成正确类型写进 Query 对象模型。`setFrom` 处理嵌套名：若第二段是 `properties` 就走特殊分支，否则 `properties.set(fullName.append(entry.getKey()), ...)` 递归下去。这条路径解释了一个看似多余的设计——属性链里已经有了 `hits`、`offset`，为什么还要写回 `Query.hits` 字段？因为责任链里很多 Searcher 直接用 `query.getHits()` 而不是 `query.properties().get(HITS)`，两条访问路径必须指向同一个值；`setFieldsFrom` 就是那条同步带。

### 第七站：Model 惰性解析查询树

`getQueryTree()` 并不立刻解析字符串。`Model.getQueryTree(true)` 发现 `queryTree == null` 才 `parse()`：`ParserFactory.newInstance(type, ParserEnvironment.fromExecutionContext(execution.context()))` 按查询类型（`Query.Type` 里的 ALL/ANY/WEB/YQL/SELECT/WEAKAND 等）选解析器，`parser.parse(Parsable.fromQueryModel(this))` 产出 `QueryTree`。解析失败（`IllegalArgumentException`）被包成 `IllegalInputException("Failed parsing query")`。`getQueryTree(false)` 只造空树。改 `queryString`、`filter`、`defaultIndex`、`type` 都注释「解析时才纳入考虑」且「设置不会触发重解析」——真正清空靠 `clearQueryTree()`、`setQueryString`。`traceParsing()` 按 trace 级别记下「Query parsing deferred」或「Query parsed to: ...」。

### 第八站：QueryTree 作为可替换的语义根壳

`QueryTree extends RootItem`，构造时 `super(root)` 把真正的语义根放进位置 0。`getRoot()`/`setRoot()` 来自 `RootItem`——`RootItem` 构造默认是 `new NullItem()`，所以空树有语义。改写器（如 `NormalizingSearcher`、`StemmingSearcher`、`WeakAndReplacementSearcher`）都是 `tree.setRoot(newRoot)` 整体换根，而不是逐个改叶子。`withRank(Item)` 则是「把当前根和给定项包进一个 RankItem」的便捷手法——这一操作只动树形、不动任何叶节点，正是 f36 要讲的「查询调优动的是树形」。`clone()` 里 `fixClonedConnectivityReferences` 目前是 TODO，说明深拷贝的连通引用修正还没实现——这是 clone 的一个已知边界。

### 第九站：Ranking、Presentation 各取一段

`Ranking` 的 profile 由 `ranking.profile`（别名 ranking）指定，sorting 由 `ranking.sorting` 指定。`Sorting` 里字段顺序带 `AttributeSorter` 子类（RawSorter/LowerCaseSorter/UcaSorter/FeatureSorter），`Query.serializeSorting` 按 sorter 类型把字段顺序拼成 YQL 的 `order by`。`Presentation` 的 `getSummaryFields()` 返回摘要字段集合，供 `yqlRepresentation` 拼 `select ...`，默认 `format` 是 `RendererRegistry.defaultRendererId`。这两段与分页、查询树段各自独立：一个 Searcher 读 ranking 不需要理解查询树，反之亦然——这正是「四段收在一个对象里」带来的解耦。

### 第十站：yqlRepresentation 把四段序列化成一条查询

`yqlRepresentation(boolean includeHitsAndOffset)` 从 `getModel().getSources()` 取源、`getPresentation().getSummaryFields()` 取字段，拼 `select * from sources * where ...`，中间调 `serializeSortingAndLimits` 生成插入片段，再 `VespaSerializer.serialize(this, insert)` 把查询树序列化进 where。`serializeSortingAndLimits` 只在排序非空时加 `order by`；分页上，offset 非 0 就加 `limit (hits+offset) offset offset`，否则 hits 非默认 10 才加 `limit hits`；timeout 非默认 500 才加 `timeout`。这段把「四段各自的值」重新汇成一条 YQL——也是 f36 树求值的输入形态。

### 第十一站：缺省与显式两条路径在属性链分叉

一个参数走哪条路径，取决于请求里有没有写、profile 允不允许覆盖。`timeoutOf` 先看 profile 是否 `isOverridable(TIMEOUT, requestMap)`，允许才在 requestMap 里大小写不敏感地找 `timeout`；找不到就退回 `queryProfileProperties.get(TIMEOUT, requestMap)`。属性查找则沿链一路问下去：Searcher 写进 properties 的值最先命中，request 参数次之，profile 值再次，`DefaultProperties` 最后兜底（maxHits=400、maxOffset=1000、maxQueryItems=10000）。显式设 0 与缺省不同：`setHits(0)` 是合法值（`< 0` 才抛），而 hits 字段初值是 10——「没设」与「显式设成 0」在标量字段上靠初值区分，在属性链上靠「键是否存在」区分。

### 第十二站：clone 在责任链里复制整份上下文

`ClusterSearcher` 在广播前会 `query.getModel().getQueryTree()` 主动触发一次解析，然后 clone 查询分发到各节点。`copyPropertiesTo` 保证克隆出来的 Query 与原件在四段上一致，但 `requestId = null` 让每个克隆独立。这一步是「各层拿到的都是同一份请求」的物理基础：不是共享同一个对象引用（那样并行改写会互相污染），而是每个分支拿一份结构相同、父指针正确的克隆。

<figure class="wiki-viz" data-viz="vespa-query-default-fork" data-kind="flow-chart" data-title="参数缺省与显式设置两条生效路径的分叉"></figure>

## 一次操作里数据怎么变

### 构造期：请求参数拆进四段

设请求 `?query=text&hits=20&offset=10&ranking.profile=default&timeout=2s`。`Query(HttpRequest, requestMap, profile)` 建完后 `init`：`startTime` 记为请求创建时刻；`timeoutOf` 发现 profile 允许覆盖、requestMap 里有 `timeout=2s`，`setTimeout("2s")` 经 `ParameterParser.asMilliSeconds` 变成 2000 写进 `timeout` 字段；有 profile 时搭六段属性链，`setPropertiesFromRequestMap` 把 `hits=20`、`offset=10`、`ranking.profile=default` 灌进属性；`setFieldsFrom` 按 `argumentType` 顺序把 `hits` 写回 `Query.hits=20`、`offset` 写回 `Query.offset=10`、`ranking.profile` 写进 Ranking 的 profile。`select` 无值跳过。`select.resolveGrouping()` 空操作，`trace.traceProperties()` 收尾。此时四段各就位：查询树段还没解析（`model.queryTree == null`）。

### 解析期：第一次 getQueryTree 造树

某个改写 Searcher 调 `query.getModel().getQueryTree()`，`Model` 发现 `queryTree == null`，用 `type`（默认来自请求或 profile）选解析器，`parser.parse(Parsable.fromQueryModel(this))` 把 `queryString="text"` 解析成一棵 `QueryTree`，根是某个 `WordItem`。`traceParsing()` 按 trace 级别记录。此后所有 Searcher 再调 `getQueryTree()` 都拿同一棵树；如果有 Searcher `setQueryString(...)`，会 `clearQueryTree()` 让下次访问重解析。

### 改写期：树形与排序各改各的

规范化 Searcher 可能 `tree.setRoot(newRoot)` 整体换根；排序 Searcher 可能 `query.getRanking().setSorting(...)` 设字段顺序；这两件事互不干扰，因为一个改 `model.queryTree`，一个改 `ranking`。分页 `hits=20`/`offset=10` 一直躺在标量字段里，只有序列化时才被读。timeout=2000 决定截止时间，`getTimeLeft()` 用 `getTimeout() - getDurationTime()` 实时算剩余。

### 分发期：序列化与克隆

`ClusterSearcher` 主动 `getQueryTree()` 确保解析只做一次，然后 clone 查询分发。每个克隆的四段与原件一致、`requestId=null`。到内容节点前，`yqlRepresentation(true)` 拼出 `select * from sources * where ... limit 30 offset 10 timeout 2000`（offset=10 所以 limit=hits+offset=30，timeout 非默认所以带上）。这条字符串连同序列化的查询树一起下发——查询树段决定召回哪些文档，hits/offset 决定返回窗口，ranking 决定排序，timeout 决定各层还能跑多久。

### 收尾期：各层读到的同一份请求

内容节点上的 Searcher 链与容器侧一样围绕 Query 工作：有的读 `getRanking().getProfile()` 选 rank profile，有的读 `getPresentation().getSummaryFields()` 决定返回哪些摘要字段，有的读 `getTimeLeft()` 判断是否还有预算继续深挖。它们拿到的都是同一份请求的不同切面——不是同一对象引用（那样并行改写会互相污染），而是结构一致、父指针正确的克隆。当某个 Searcher 改写查询树时，它改的是自己那份克隆的 `model.queryTree`；这份改动随克隆下发，不会污染其他分支。等结果回来，`hits`/`offset` 再决定最终返回窗口——一次请求的生命周期到此闭合。

## 关键取舍

**一等公民字段 vs 属性 Map**：`Query` 只把 hits/offset/timeout 等真正通用的参数做成字段，其余走 `properties`。好处是类型安全与访问器校验（`setHits` 拒负数），坏处是要靠 `setFieldsFrom` 把属性值同步回字段——两条访问路径必须保持一致，这也是 clone 里要逐个 setter 重写的原因。

**惰性解析 vs 立即解析**：查询树第一次访问才解析，省掉「请求进来但没人读树」的开销，也让改写器能先设 queryString 再一次性解析。代价是解析时机不确定，`ClusterSearcher` 得主动 `getQueryTree()` 提前触发，避免 clone 后每个分支重复解析。

**属性链优先级 vs 单一来源**：六段属性链让 Searcher 黑板和 request 参数能覆盖 profile 默认，灵活但查找路径长。`DefaultProperties` 放在链尾保证任何查询都有 maxHits/maxOffset 兜底，`requireNotPresentIn` 又禁止用户把这些直接放 request map（必须在 profile 里配）——兜底与约束两头都堵住。

**clone 隔离 vs 共享对象**：责任链每个分支拿克隆而不是共享引用，避免并行改写互相污染；代价是要逐段深拷贝并重新绑定父指针，而 `QueryTree.clone` 里的 `fixClonedConnectivityReferences` 还是 TODO，是一个明确的边界。

## 边界与常见误解

- **以为 `hits` 和属性 `hits` 是两份值，实际靠 setFieldsFrom 同步。** request 参数先进属性链，再由 `setFieldsFrom` 按 `argumentType` 写回 `Query.hits` 字段。直接 `query.properties().set(HITS, ...)` 不会自动改字段——要改一等公民得走 `setHits`。

- **以为构造 Query 就解析了查询树，实际是惰性的。** `Model.queryTree` 初值 null，`getQueryTree()` 才 `parse()`；`getQueryTree(false)` 只造空树。想强制解析得显式调用，`ClusterSearcher` 就是这么做的。

- **以为 timeout 在最自然的位置设置，实际必须最早设。** `init` 里 timeout 先于其他属性转换，因为后续转换受 deadline 约束，而 deadline 由 timeout 决定。非法 timeout 先被吞掉异常、延后到正式设值路径统一报。

- **以为 `getTimeout()` 恒返回字段 timeout，实际有 rankfeatures 分支。** `getTimeout()` 在 `rankfeatures` 为真时返回 `dumpTimeout`（6 分钟），否则才返回 500ms 默认或用户值。导出排序特征走的是另一条超时。

- **以为 profile 默认值与 request 参数同等优先级，实际 request 更高。** `timeoutOf` 只在 profile `isOverridable` 时才让 request 覆盖；属性链里 Searcher 黑板 > request > profile > DefaultProperties。`maxHits=400` 这类兜底值还被 `requireNotPresentIn` 禁止直接放 request，必须在 profile 里配。

- **以为 QueryTree 就是语义根，实际它上面还有一层壳。** `QueryTree extends RootItem`，自身没有搜索语义，真正的根在位置 0。`setRoot` 换的是那个孩子；`withRank` 包一个 RankItem 也只是改树形不改叶子。

- **以为 clone 是浅拷贝，实际逐段深拷贝并重绑父指针。** `copyPropertiesTo` 克隆 model/select/ranking/trace/presentation/context，把属性父指针改指向 clone，逐个 setter 重设标量，清空 requestId。但 `QueryTree.clone` 的 `fixClonedConnectivityReferences` 是 TODO，连通引用的修正尚未实现。

## 源码落点

| 落点 | 文件 | 作用 |
|---|---|---|
| 四段字段、init、clone、序列化 | `container-search/src/main/java/com/yahoo/search/Query.java` | `hits`/`offset`/`timeout`、`init`、`copyPropertiesTo` |
| 查询树惰性解析 | `container-search/src/main/java/com/yahoo/search/query/Model.java` | `getQueryTree`、`parse`、`clearQueryTree` |
| 语义根外壳 | `container-search/src/main/java/com/yahoo/search/query/QueryTree.java` | `withRank`、`getRoot`、`setRoot` |
| 排序与展示段 | `container-search/src/main/java/com/yahoo/search/query/Ranking.java` / `Presentation.java` | `PROFILE`、`SORTING`、`SUMMARY_FIELDS` |
| 兜底默认值 | `container-search/src/main/java/com/yahoo/search/query/properties/DefaultProperties.java` | `maxHits=400`、`maxOffset=1000` |
| 属性链 | `container-disc/src/main/java/com/yahoo/processing/request/Properties.java` | `chain`、`get` |

## 参考

- [Vespa 文档：查询语言与请求参数](https://docs.vespa.ai/en/query-language.html)
- [Vespa 文档：query profile](https://docs.vespa.ai/en/query-profiles.html)
- [Vespa 源码：Query.java](https://github.com/vespa-engine/vespa/blob/master/container-search/src/main/java/com/yahoo/search/Query.java)

## 与主核 / AI 的关系

`Query` 是容器层与内容节点之间的契约边界：容器 Searcher 链围绕这一份对象做改写，最后把它序列化成查询树加参数下发；f36 的查询项树正是这里 `Model.queryTree` 里那棵树的节点实现，f38 的 RankProfile 由这里 `Ranking.profile` 选中。在 AI 检索与 RAG 场景里，一次请求往往同时带文本检索词、向量近邻项、租户过滤与分页——这些分别落在查询树、ranking 属性、select/presentation 与 hits/offset 四段里。理解「四段收在一个对象里、各层只取自己那段」，才能解释为什么某个 Searcher 的改写会影响全局、而 timeout 必须在最前面设置——它们是同一份请求的不同切面，不是彼此独立的参数。
