---
project: vespa
feature: search-chain-execution
title: 搜索器链：SearchChain的继承、排序与Execution推进
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/search/searchchain/SearchChain.java
    symbols: [SearchChain, searchers, components]
  - path: container-search/src/main/java/com/yahoo/search/searchchain/Execution.java
    symbols: [Execution, search, Context, nextIndex, fill, chain]
  - path: container-disc/src/main/java/com/yahoo/processing/execution/Execution.java
    symbols: [Execution, process, next, nextProcessor, previousProcessor, nextIndex]
  - path: container-disc/src/main/java/com/yahoo/component/chain/Chain.java
    symbols: [Chain, components, buildChain]
  - path: container-disc/src/main/java/com/yahoo/component/chain/model/ChainSpecification.java
    symbols: [ChainSpecification, Inheritance, flatten, filterByComponentSpecification, matches, componentsByName, mergeInto]
  - path: container-disc/src/main/java/com/yahoo/component/chain/model/ChainsModelBuilder.java
    symbols: [ChainsModelBuilder, createChainSpecification, createInheritance]
  - path: config-model/src/main/java/com/yahoo/vespa/model/container/component/chain/ChainsConfigGenerator.java
    symbols: [ChainsConfigGenerator, getChain]
  - path: config-model/src/main/java/com/yahoo/vespa/model/builder/xml/dom/chains/InheritanceBuilder.java
    symbols: [InheritanceBuilder, read]
  - path: component/src/main/java/com/yahoo/component/ComponentSpecification.java
    symbols: [ComponentSpecification, getName, intersect, matches]
  - path: container-disc/src/main/java/com/yahoo/component/chain/dependencies/ordering/ChainBuilder.java
    symbols: [ChainBuilder, orderNodes, addComponent]
---

# 搜索器链：SearchChain的继承、排序与Execution推进

## 先讲个场景

你在 schema 里配了一条搜索链：`my-chain` 继承 `default-chain`，排除其中一个叫 `LegacySearcher` 的搜索器，再追加自己写的 `MyRankSearcher`。请求进来时，容器并没有把这条链当成一段写死的代码顺序执行，而是把它解析成一个有序的搜索器列表，再造一个 `Execution` 从头站走到尾站。每一站是一个 `Searcher`，它拿到 `Query` 与当前的 `Execution`；如果它选择"继续往下走"，就调 `execution.search(query)`，由 Execution 把下标前移一格、调用下一站；如果它选择"我已经能给出答案"，就直接返回一个 `Result`，后面所有站都不再执行。这个"调不调下一站"的决定，既改变了语义（短路后后面的处理器不生效），也改变了性能（省掉后面每一站的时间）。这一页拆开三件事：链怎么从 XML 声明经过配置模型变成一个排好序的运行时列表、继承与排除与版本选择在合并时按什么优先级取、Execution 怎么用一个下标把这条链推下去。读懂之后你会明白，Vespa 的搜索链不是"函数调用序列"，而是"责任链加上一个可推进的游标"。

## 一句话职责

`SearchChain` 是一份不可变的有序搜索器清单，可由其他链继承并按名字排除重名组件；`Execution` 持有链与一个 `processorIndex`，每调一次 `search` 就前移一格执行下一站，搜索器不往下调即短路返回。

## 机制是什么

### 两处同名 Chain，职责不同

源码里有两个 `Chain` 类，先分清它们才不会被绕晕。`container-disc` 的 `com.yahoo.component.chain.Chain` 是运行时容器：一个不可变的有序组件列表，用 `List.copyOf` 存住 `componentList`，`components()` 返回它；带 phases 的构造器会走 `buildChain`，把依赖排序交给 `ChainBuilder`。`config-model` 的 `com.yahoo.vespa.model.container.component.chain.Chain` 是配置模型里的链节点：它持有 `ChainSpecification`（不含内部组件的部分）与一个 `ComponentGroup<T>`，`getChainSpecification()` 把内部组件追加进规格后返回。前者是"执行形态"，后者是"声明形态"，两者由 `ChainsConfigGenerator` 通过配置文件搭桥。

### SearchChain 是 Chain 的搜索器特化

运行时的 `com.yahoo.search.searchchain.SearchChain extends Chain<Searcher>` 只是给搜索器链起的一个专门名字：它声明"搜索器之间可以有依赖，依赖定义了顺序"；"搜索器链可以继承别的链并修改继承来的集合"；"链可以有版本，名字加版本构成唯一标识"；"构造后不可修改"。`searchers()` 返回 `components()`——一份按解析后执行顺序排列、包含继承且未被排除搜索器的不可修改列表。

### Execution 是带游标的执行状态

`com.yahoo.search.searchchain.Execution extends com.yahoo.processing.execution.Execution`。搜索侧的 Execution 负责搜索专有状态：`Context`（索引事实、schema 信息、搜索链注册表、token 注册表、渲染器、语言工具、executor，且要求其中对象要么真不可变要么支持 freeze）、`TimeTracker`、`query.getModel().setExecution(this)` 的回填。`process` 被 final 化并转成 `search(Query)`：采样当前下标、把 execution 塞回 query、把 trace level 对齐，然后调 `super.process(query)`。真正的前进动作发生在基类。

### 基类的推进循环

`container-disc` 的 `Execution.process(Request)` 是整条链的心脏：`processor = next()` 取当前下标的组件；若是 null 就返回 `defaultResponse`（搜索侧是空 `Result`）；否则 `nextProcessor()` 把下标加一、`onInvoking` 打 trace、`processor.process(request, this)` 调用这一站；`finally` 里 `previousProcessor()` 把下标减回去、`onReturning` 打返回 trace。`next()` 只在 `chain.components().size() <= processorIndex` 时返回 null，否则返回该下标的组件。关键点在于：所谓"调下一站"其实是搜索器在自己的 `search(query, execution)` 里再调一次 `execution.search(query)`——那会创建一个新的 process 调用，此时游标已经指向下一站。

### 继承与排除在规格层完成

XML 里的 `<chain id='x' inherits='a b' excludes='LegacySearcher'/>` 由 `InheritanceBuilder` 读成 `ChainSpecification.Inheritance`：两个 `Set<ComponentSpecification>`，一个存继承的链名，一个存排除的组件名。`ChainsModelBuilder.createChainSpecification` 把 config 的 inherits/excludes 转成这个规格；`ChainsConfigGenerator.getChain` 再把规格写回配置文件的 `inherits`/`excludes` 字段。到运行时，`ChainSpecification.flatten` 递归把每条继承链的组件合并进来：先把自己的组件按名字放进 map，再对每条继承链先过滤掉与自己重名的、再过滤掉 excludes 名单里的，剩下的按名字 merge。

### 排除优先于继承，本地优先于继承

`flatten` 的两处过滤是关键。`filterByName(inheritedChain.componentReferences, names(componentReferences))` 把"本链已经声明的同名组件"从继承结果里剔掉——所以本地声明覆盖继承。`filterByComponentSpecification(..., inheritance.excludedComponents)` 用 `matches` 判断每个组件是否命中排除名单（去掉命名空间后按名字与版本匹配）——所以排除名单对继承来的组件同样生效。`mergeInto` 遇到同名组件时调 `component.intersect(...)`，把两份规格的版本约束求交。构造 `ChainSpecification` 时还会检查同名组件不能重复声明，否则直接抛异常。

### 依赖排序决定最终顺序

合并出的组件集合本身无序；`Chain` 带 phases 的构造器调 `buildChain`，它建一个 `ChainBuilder`，先 `addPhase` 加入各阶段，再逐个 `addComponent`，最后 `orderNodes` 拓扑排序。`ChainBuilder` 为每个组件建 `ComponentNode`，把 `provides` 注册成名字提供者，把 `before`/`after` 转成节点间的先后边；`before("*")` special-case 成 `beforeAllPhase`。`orderNodes` 反复从 ready 集合取候选，取完若组件数不等于总数就抛 `CycleDependenciesException`——依赖成环会在建链时直接失败，而不是运行时卡死。

<figure class="wiki-viz" data-viz="vespa-chain-execution-machine" data-kind="step-machine" data-title="Execution 沿链推进到下一站的推进过程：游标前移调用、可短路返回"></figure>

## 数据结构长什么样

### ChainSpecification 的四块字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `componentId` | `ComponentId` | 链的唯一名字 |
| `inheritance` | `Inheritance` | 继承链名集合 + 排除组件名集合 |
| `phases` | `Map<String, Phase>` | 阶段名到阶段的不可修改映射 |
| `componentReferences` | `Set<ComponentSpecification>` | 本链直接声明的组件引用 |

`Inheritance` 自身不可变，构造器把两个集合都做 immutableCopy；`flattened()` 返回一个只保留排除名单、清空继承链名的新 Inheritance——这是递归合并到底后的终点。`phases` 用 `copyPhasesImmutable` 复制，遇到同名阶段直接抛异常。

### ComponentSpecification 的匹配语义

`ComponentSpecification` 由名字、版本规格与命名空间三部分组成。`getName()` 取名字，`toId()` 把版本转成 `ComponentId`，`matches(ComponentId)` 同时比较名字、版本（`getVersionSpecification().matches(id.getVersion())`）与命名空间。`intersect(other)` 在名字相同的前提下把两份版本规格求交——这支撑了 `mergeInto` 在同名组件来自多条继承链时收敛成一个更严格的规格。`withoutNamespace()` 去掉命名空间，供排除匹配使用。

### Execution 的游标与上下文

基类 Execution 持有 `chain`（`Chain<? extends Processor>`）、`processorIndex`（下一个要执行的下标）、`trace` 与 `environment`。`nextIndex()` 直接返回 `processorIndex`；`next()` 按这个下标从 `chain.components()` 取组件；`nextProcessor()`/`previousProcessor()` 各加一减一。搜索侧 Execution 额外有 `contextCache: Context[]`（按链大小分配，用于中断与切换时保存/恢复上下文）、`entryIndex`（起始下标）、`timer`、`Context`（含 `owner` 反向指针，表明它是否属于某个 execution）。`Execution(Execution)` 构造器从另一个 execution 的"当前 next 下标"起步，用来在当前点接续执行。这个构造器在搜索器想半路换链时格外重要：它把原执行的游标与上下文一次性拷进新执行，原执行随后可以另作他用，两者互不干扰。

### 上下文切换的配对动作

`nextProcessor()` 在搜索侧被覆写：先 `pushContext()` 再 `super.nextProcessor()`；`previousProcessor()` 则先 `super.previousProcessor()` 再 `popContext()`。push 时若当前下标等于 entryIndex，把 `context.shallowCopy()` 放进 `contextCache[nextIndex()]`；否则用 `context.copyIfChanged(contextCache[nextIndex() - 1])`——只有确实变化才复制。pop 时用 `context.fill(contextCache[nextIndex()])` 把缓存槽位填回当前 context，再把该槽位清空。源码注释特意提醒"绝不能把 this.context 本身放缓存，因为它是 final 引用"。这一对动作保证进入下一站时带的是被修改后的上下文，回到本站时恢复自己的上下文。因为 Context 的对象被要求不可变或可 freeze，copy 只在变化时发生、共享路径几乎零成本。理解这个配对，才能解释为什么一条链里不同站看到的 schemaInfo 或 linguistics 可以不同，而同一站进出前后看到的是同一份。

### Context 里的环境对象

`Execution.Context` 装 `searchChainRegistry`、`indexFacts`、`schemaInfo`、`specialTokenRegistry`、`rendererRegistry`、`linguistics`、`executor` 与 `owner`。注释特别强调：这些对象必须真不可变或支持 freeze 模式；搜索器若要改环境，应当复用传入的 context 或 `shallowCopy()` 后再改，而不是直接构造新 Context。这条约定与 f51 讲的 QueryProfile freeze 是同一种并发安全思路——共享只读、要改就复制。

### 链在各层的形态对照

| 层 | 形态 | 谁产出 |
|---|---|---|
| XML services | `<chain inherits=... excludes=...>` | 应用包声明 |
| config-model | `Chain` + `ChainSpecification` | `InheritanceBuilder`、`ChainsModelBuilder` |
| 配置文件 | `ChainsConfig.Chains`（components/inherits/excludes/phases） | `ChainsConfigGenerator` |
| 运行时模型 | `ChainSpecification.flatten` 结果 | `ChainsModelBuilder.buildFromConfig` |
| 可执行链 | `Chain<Searcher>` 排序后组件列表 | `ChainBuilder.orderNodes` |
| 执行中 | `Execution` + `processorIndex` | `new Execution(chain, context)` |

<figure class="wiki-viz" data-viz="vespa-chain-skip-gantt" data-kind="timeline-gantt" data-title="各站搜索器执行时间与跳过的时间轴：短路后后续站不执行，总时长成倍省"></figure>

## 怎么实现的

### 第一步：XML 声明进继承规格

`InheritanceBuilder(Element spec)` 从 `<chain>` 元素读两个属性：`read(spec, "inherits")` 与 `read(spec, "excludes")`。每个属性按空白切成符号，逐个包成 `ComponentSpecification` 放进 `LinkedHashSet`。`build()` 返回这个 `Inheritance`。空格分隔的符号在这里就被解析成组件规格，后续的匹配与版本处理都基于这个对象，而不是裸字符串。

### 第二步：配置模型把规格写成配置

`ChainsModelBuilder.createChainSpecification` 用 config 里的 id、`createInheritance(config.inherits(), config.excludes())`、`createPhases(config.phases())`、`createComponentSpecifications(config.components())` 造出 `ChainSpecification`，注册进 `ChainsModel`。`ChainsConfigGenerator.getChain` 反向把它写回 `ChainsConfig.Chains.Builder`：`.id(...)`、`.components(getComponents(specification.componentReferences))`、`.inherits(getComponents(specification.inheritance.chainSpecifications))`、`.excludes(getComponents(specification.inheritance.excludedComponents))`、`.phases(getPhases(...))`。config-model 只负责声明的搬运，不做排序。

### 第三步：运行时从配置建模型

`ChainsModelBuilder.buildFromConfig(ChainsConfig)` 先 `createChainsModel` 把每条 config 链注册成 `ChainSpecification`，再把 `chainsConfig.components()` 里的每个组件包成 `ChainedComponentModel`（含 `BundleInstantiationSpecification` 与 `Dependencies` 的 provides/before/after）注册进 model。到这里，链还是"规格"——有继承关系、有排除名单、有依赖边，但还没变成一个可执行的顺序。

### 第四步：flatten 递归合并继承链

`ChainSpecification.flatten(Resolver)` 是继承合并的核心。它用 `Deque<ComponentId> path` 记录递归路径以检测环。先 `componentsByName(componentReferences)` 把本链组件按名字放进 `resultingComponents`，`phases` 复制进 `resultingPhases`。对每条继承链规格，`resolveChain(...).flatten(...)` 递归展开，然后两次过滤：先 `filterByName` 去掉与本链同名的，再 `filterByComponentSpecification` 去掉命中 excludes 的，最后 `mergeInto` 按名字合并。合并完返回一份 `inheritance.flattened()` 的新规格——继承链名清空，只留排除名单。

### 第五步：排除名单优先于继承

`matches(ComponentSpecification component, Set excludes)` 把组件 `toId().withoutNamespace()` 后逐个问 `exclude.matches(id)`；命中就不进结果集。`filterByComponentSpecification` 在构造 `ChainSpecification` 时对 `componentReferences` 也做一次，所以 excludes 对本链组件同样生效。`intersect` 在 `mergeInto` 里对同名组件求版本交集——若两条继承链分别要求版本 [1,3) 与 [2,4)，合并后是 [2,3)。这解释了"同名搜索器取最高版本"与"排除名单优先于继承"两条规则的落点：前者是版本规格求交的常见结果，后者是过滤先于合并。

### 第六步：依赖排序产出可执行链

`Chain(ComponentId, Collection<COMPONENT>, Collection<Phase>)` 调 `buildChain`，后者建 `ChainBuilder` 并 `addPhase` 所有阶段、`addComponent` 所有组件，然后 `orderNodes`。`orderNodes` 用 `getReadyNodes` 反复取没有未完成前驱的节点，取一个就从图里删一个、加进结果链；最后 `chain.size() != numComponents` 就抛 `CycleDependenciesException`。产物是一个 `Chain<>(id, chain)`，用 `List.copyOf` 固化顺序——这就是 `SearchChain.searchers()` 返回的那份列表。

### 第七步：创建 Execution 并推进

`new Execution(searchChain, context)` 走到私有构造器：`super(searchChain, 0, context.createChildTrace(), context.createChildEnvironment())`——起始下标 0、子 trace、嵌套环境；`context.fill(context)` 复制上下文；`contextCache = new Context[searchChain.components().size()]`；`entryIndex = 0`；`timer = new TimeTracker(...)`。`search(Query)` 采样 `nextIndex()`、`query.getModel().setExecution(this)`、对齐 trace level，然后 `super.process(query)`。

### 第八步：process 的一进一出

基类 `process` 调 `next()` 取当前组件，null 就返回 `defaultResponse`（空 `Result`）；否则 `nextProcessor()` 前移游标、`onInvoking` 打 "Invoke <searcher>" trace、`processor.process(request, this)` 执行这一站。无论正常返回还是抛异常，`finally` 都 `previousProcessor()` 回退游标并 `onReturning` 打 "Return <searcher>" trace。回退看似多余——下一站会再前移——但它保证了本站在 `finally` 之后看到的下标仍是自己的位置，且异常路径不会留下错位的游标。

### 第九步：短路就是不再调下一站

搜索器的标准形态是 `public Result search(Query query, Execution execution) { ...; return execution.search(query); }`。当它决定短路时，直接 `return new Result(query)` 或自定义结果，不再调 `execution.search(query)`——于是基类 `process` 在这一站返回，`finally` 回退游标，外层调用者拿到结果，后面的搜索器从未被 `next()` 取出。这就是"短路 = 提前返回"的全部机制，没有单独的中断标志或异常控制流。

### 第十步：从当前点接续执行

`Execution(Execution execution)` 用 `execution.nextIndex()` 作为起点造新 execution，语义是"从另一个执行当前要走的下一站开始"。搜索器若想替换链再继续，可以 `new Execution(otherChain, execution.context()).search(query)`——Javadoc 里的 `fancyChainSelectionRoutine` 例子正是这个模式：按查询选一条链，选到了就在新链上跑，没选到就 `execution.search(query)` 继续原链。`fill`、`ping` 走与 `search` 同构的推进逻辑，只是默认空响应不同（什么都不填/一个 `Pong`）。

### 它不解决什么

它不做动态规划——链的顺序在构造时由依赖排序定好，不在每次请求重排。它不做异步调度的全貌——`AsyncExecution` 是另一个类，用单独线程执行同一条链。它不保证搜索器一定往下调——那由每个搜索器自己决定，正是短路的来源。它也不解析 XML——那是 config-model 与 `InheritanceBuilder` 的事。

### 上下游是谁

- **上游**：应用包的 services.xml 声明链、继承、排除与依赖；config-model 生成 `ChainsConfig`。
- **建链**：`ChainsModelBuilder.buildFromConfig` → `ChainSpecification.flatten` → `ChainBuilder.orderNodes` → `Chain<Searcher>`。
- **执行**：`new Execution(chain, context)`，`search(query)` → `super.process` → `next()`/`nextProcessor()` → 各站 Searcher。
- **分支**：Searcher 决定继续调 `execution.search` 还是短路返回；也可 `new Execution(otherChain, ...)` 换链。
- **旁路**：`fill`、`ping` 复用同一游标机制，`Context` 保证环境对象只读共享。

<figure class="wiki-viz" data-viz="vespa-chain-inheritance-matrix" data-kind="matrix-grid" data-title="链继承、排除与版本选择的优先级矩阵：本地覆盖继承、排除优先、同名版本求交"></figure>

## 一次操作里数据怎么变

看一条链从声明到一次请求执行完，数据形态怎么变。链的五层形态——XML 声明、config-model 规格、配置文件、运行时规格、可执行链——各自持有不同的数据结构，同名的组件在每层都是一个新的对象；只有 `ComponentSpecification` 的名字与版本贯穿始终，是层与层之间对齐的锚点。

1. **声明**：services.xml 里 `<chain id='my' inherits='default' excludes='Legacy'/>`，`default` 链含 `A@1`、`Legacy@1`、`B@2` 三个搜索器，`my` 自己声明 `C@1`。
2. **继承规格**：`InheritanceBuilder` 把 inherits 与 excludes 读成两个规格集合；`createChainSpecification` 造出 my 的规格：`componentReferences={C@1}`、inheritance.chainSpecifications={default}、excludedComponents={Legacy}。
3. **配置搬运**：`ChainsConfigGenerator.getChain` 写回 `ChainsConfig.Chains(id=my, components=[C], inherits=[default], excludes=[Legacy])`。
4. **运行时 flatten**：`flatten` 先放 `C@1` 进 map；递归展开 default 得到 `{A@1, Legacy@1, B@2}`；`filterByName` 去掉与 C 同名的（无）；`filterByComponentSpecification` 按 excludes 去掉 Legacy；剩下 A@1、B@2 与 C@1 合并。
5. **排序**：三个搜索器按依赖边进 `ChainBuilder`，`orderNodes` 拓扑排序成 `[A, B, C]`（假设 B after A、C after B），`List.copyOf` 固化。
6. **造 Execution**：`new Execution(myChain, context)`，`processorIndex=0`，`contextCache` 长度 3，`entryIndex=0`。
7. **第一站**：`search(query)` → `process` → `next()` 取 A，`nextProcessor()` 把下标变 1，调 `A.search(query, execution)`；A 决定继续，调 `execution.search(query)`。
8. **第二站**：新的 process → `next()` 取 B（下标 1），下标变 2，调 B；B 发现缓存命中，直接 `return cachedResult`，不再调下一站。
9. **短路**：B 的 process 返回，`finally` 把下标从 2 减回 1，`onReturning` 打 trace。C 从未执行——它的时间成本为零，语义效果也不生效。
10. **返回**：结果沿调用栈回到调用方。若 B 改了 Query 属性，这些改动会留在 query 上，但 C 没机会看到——这就是短路的语义副作用。

整段旅程里有两个数字要分清：`processorIndex` 是"下一个要执行的站"，`entryIndex` 是"这次执行从哪一站起步"。前者每次 process 进出各变一次，后者在构造时定下、用于 context 切换判断。

### 若 A 想换一条链继续

A 可以在自己的 `search` 里按查询选另一条链：`SearchChain alt = ...; return new Execution(alt, execution.context()).search(query)`。新 execution 从 alt 的下标 0 起步，原 execution 的游标不再被使用。若选不到就用 `execution.search(query)` 继续原链。这正是 Javadoc 里的 `fancyChainSelectionRoutine` 模式——链选择是搜索器的权利，不是容器的固定逻辑。

### 若继承链有环

`flatten` 用 `path` 追踪递归路径，`resolveChain` 在解析不到链时抛 "Missing chain"。若依赖排序成环，`orderNodes` 在构造期就抛 `CycleDependenciesException`——链建不起来，应用部署失败，而不是等到请求进来才卡死。这体现"配置期校验优于运行期失败"的设计。

## 关键取舍

**声明式继承 vs 代码拼装。** 用 XML 的 inherits/excludes 声明链，改链不用改代码、可跨应用复用；代价是要维护 flatten 的合并规则与环检测，调试时得在配置层与运行层之间来回对。

**本地优先 vs 继承覆盖。** 本链声明的同名组件覆盖继承来的，排除名单对两者都生效。这让"基类链给默认值、子类链按需替换"成为可能，代价是同名组件的版本规格要 intersect 求交，规则不直观。

**游标推进 vs 递归直调。** Execution 用一个下标记录进度，每站通过再调 `execution.search` 推进；好处是任意站都能短路、换链、接续，代价是要小心 `finally` 里的回退与 context 缓存的配对。

**构造期排序 vs 请求期排序。** 依赖拓扑排序在 `ChainBuilder.orderNodes` 一次做完、结果不可变；请求期只走游标。这让每次请求的开销最小，代价是链的顺序不能在单次查询里动态改。

**fail-fast vs 容错。** 同名重复声明、同名阶段、依赖成环都在构造期抛异常。部署时失败比运行时静默出错更可预期，代价是配置错误会直接阻断部署。

## 边界与常见误解

- **以为链的顺序写在 XML 里就是执行顺序，其实 `inherits` 的组件要经过 flatten 合并再由 ChainBuilder 拓扑排序**：`before`/`after` 依赖边才是最终顺序的根据。
- **以为 excludes 只作用于继承来的组件，其实构造 `ChainSpecification` 时对本地组件也调了 `filterByComponentSpecification`**：排除名单对所有来源一视同仁。
- **以为同名组件合并是"后者覆盖前者"，其实 `mergeInto` 调 `intersect` 把版本规格求交**：两份版本约束会收敛成更严格的交集。
- **以为 `nextProcessor()` 前移后不回退，其实基类 `process` 的 `finally` 里 `previousProcessor()` 会减回去**：异常路径也一样，游标不会错位。
- **以为短路靠异常或中断标志，其实搜索器只是不再调 `execution.search(query)`**：后面的站从未被 `next()` 取出，自然不执行。
- **以为 `Execution(Context)` 能执行整条链，其实它构造的是"什么都不执行"的 execution**：没有 chain，`next()` 返回 null，直接走 `defaultResponse`。
- **以为两个 `Chain` 类是同一个，其实 config-model 的 Chain 是声明节点、container-disc 的 Chain 是运行时容器**：两者通过 `ChainsConfigGenerator` 与配置文件连接。
- **以为 Context 可以随意 new 出来传给搜索器，其实注释要求其中对象不可变或支持 freeze，且建议复用或 shallowCopy**：与 f51 的 freeze 约定同源。
- **以为依赖成环会在运行时报慢，其实 `orderNodes` 在构造期就抛 `CycleDependenciesException`**：链根本建不起来。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `container-disc/src/main/java/com/yahoo/component/chain/model/ChainSpecification.java` | `flatten` / `filterByComponentSpecification` / `mergeInto` | 继承合并、排除过滤、同名版本求交 |
| `container-disc/src/main/java/com/yahoo/component/chain/dependencies/ordering/ChainBuilder.java` | `orderNodes` / `addComponent` | 依赖拓扑排序与成环检测 |
| `container-disc/src/main/java/com/yahoo/processing/execution/Execution.java` | `process` / `next` / `nextProcessor` | 游标推进与短路的底层循环 |
| `container-search/src/main/java/com/yahoo/search/searchchain/Execution.java` | `search` / `Context` | 搜索专有状态与 query 回填 |
| `container-search/src/main/java/com/yahoo/search/searchchain/SearchChain.java` | `searchers` | 解析后有序搜索器列表 |
| `config-model/src/main/java/com/yahoo/vespa/model/builder/xml/dom/chains/InheritanceBuilder.java` | `read` | XML inherits/excludes 解析 |

## 参考

- [Vespa 文档：Search chains](https://docs.vespa.ai/en/search-chains.html)：链的声明、继承、排除与组件依赖的写法。
- [Vespa 文档：Chained components](https://docs.vespa.ai/en/chained-components.html)：搜索器如何通过 execution.search 推进或短路。
- [Vespa 源码：Execution.java](https://github.com/vespa-engine/vespa/blob/master/container-disc/src/main/java/com/yahoo/processing/execution/Execution.java)：process/next/nextProcessor 的推进循环。

## 与主核 / AI 的关系

搜索器链把"可组合、可短路的处理流水线"做成了一等公民，五条启示如下。

1. **顺序既是语义也是性能。** 短路后后续站既不生效也不耗时。给 agent 设计处理流水线时，把顺序显式化，并让每一步能自主决定是否继续——这样早停同时优化正确性与延迟。
2. **共享状态要么不可变要么可冻结。** `Context` 要求其中对象不可变或支持 freeze，要改就 shallowCopy。给 agent 设计可并发的处理上下文时，默认只读共享、修改走复制，别就地改。
3. **配置合并要有明确优先级。** 本地覆盖继承、排除优先、同名求交——规则写清楚才不会在多层继承里迷失。给 agent 设计可继承的配置系统时，把合并顺序与冲突规则显式定义并配测试。
4. **构造期校验优于运行期失败。** 同名重复、阶段重复、依赖成环都在建链时抛异常。给 agent 生成工作流时，尽量在图构造阶段验证，而不是等执行到一半才崩。
5. **游标与入口分离。** `processorIndex` 记录进度，`entryIndex` 记录起点，换链接续靠 `Execution(Execution)`。给 agent 做可中断/可续跑的任务时，把"当前进度"与"起始位置"分开存，续跑才不会丢状态。
