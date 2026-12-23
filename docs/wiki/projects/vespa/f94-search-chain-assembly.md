---
project: vespa
feature: search-chain-assembly
title: 搜索器与服务装配：组件注册、链注册与请求选择
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/search/handler/SearchHandler.java
    symbols: [SearchHandler, handleBody, resolveChain, defaultSearchChainName, fallbackSearchChain, searchAndFill, search, requestMapFromRequest, toRendererCopy]
  - path: container-search/src/main/java/com/yahoo/search/searchchain/ExecutionFactory.java
    symbols: [ExecutionFactory, createSearchChainRegistry, newExecution, searchChainRegistry, rendererRegistry, deconstruct]
  - path: container-search/src/main/java/com/yahoo/search/searchchain/SearchChainRegistry.java
    symbols: [SearchChainRegistry, freeze, getComponent, getChain, asSearchChain, setupSearcherRegistry]
  - path: container-search/src/main/java/com/yahoo/search/searchchain/SearcherRegistry.java
    symbols: [SearcherRegistry, register]
  - path: container-search/src/main/java/com/yahoo/search/searchchain/SearchChain.java
    symbols: [SearchChain, searchers]
  - path: container-search/src/main/java/com/yahoo/search/searchchain/Execution.java
    symbols: [Execution, Context, search, process, defaultResponse]
  - path: container-search/src/main/java/com/yahoo/search/query/profile/compiled/CompiledQueryProfileRegistry.java
    symbols: [CompiledQueryProfileRegistry, register, findQueryProfile, findPathParentQueryProfile, empty]
  - path: container-search/src/main/java/com/yahoo/search/query/profile/QueryProfileCompiler.java
    symbols: [QueryProfileCompiler, compile]
  - path: container-search/src/main/java/com/yahoo/search/Query.java
    symbols: [Query, Builder, setRequestMap, setQueryProfile, build]
  - path: container-disc/src/main/java/com/yahoo/component/chain/ChainsConfigurer.java
    symbols: [ChainsConfigurer, prepareChainRegistry, initDependencies, getComponentOrThrow, instantiateChains, resolveComponents]
  - path: component/src/main/java/com/yahoo/component/provider/ComponentRegistry.java
    symbols: [ComponentRegistry, register, freeze, getComponent, findBestMatch, isFrozen]
  - path: container-disc/src/main/java/com/yahoo/component/chain/ChainedComponent.java
    symbols: [ChainedComponent, initDependencies, getDependencies]
  - path: container-search/src/main/java/com/yahoo/search/query/Ranking.java
    symbols: [Ranking, getProfile, setProfile]
  - path: config-model/src/main/java/com/yahoo/vespa/model/container/xml/SearchHandler.java
    symbols: [SearchHandler, HANDLER_SPEC]
---

# 搜索器与服务装配：组件注册、链注册与请求选择

## 先讲个场景

一个搜索团队发布了查询改写组件、打分组件、嵌入器和一个查询档案。服务收到查询后，选用某条搜索链；链上的组件依次拿到同一个 `Query`，其中某一段把请求送到存储节点。运维希望临时改一个主排序配置，又把这件事叫作“配置热换”。不过只要查看启动路径就会遇到三道不同的选择：谁是这条查询所用的 ACTIVE 实现，请求用哪个查询档案，链内部根据名字和版本选哪个搜索器。它们共用“注册表”的术语，却并不共享一个开关。

这条装配路径分两段：`ExecutionFactory` 构造时把收到的搜索器、链和查询档案编译成可查询的对象；`SearchHandler` 收到请求时再决定选哪条链，并用这次请求的新执行对象推进链。链的继承和依赖排序由组件链装配负责，不属于清单中“每文档分片”的存储策略。理解这里，就能分清配置交付后换了哪些对象，跟某个正在进行的查询改了哪些值。

<figure class="wiki-viz" data-viz="vespa-f94-component-layers" data-kind="arch-layers" data-title="从容器组件到一次链查询：三层装配"></figure>

## 一句话职责

`ChainsConfigurer` 把配置组件和链规格落实为按名字版本关闭的注册表；`SearchHandler` 在每次有效请求中选链与查询档案，`ExecutionFactory` 提供链执行所需的上下文，`Execution` 才推进责任链。

## 机制是什么

### 注册表既是一个名字，也是一个版本

`ComponentRegistry` 同时保存按完整 `ComponentId` 索引的对象，和先按名字空间、名字，再按版本组织的查找表。同一名字的多个版本可以并存；精确 id 查找和带版本约束的组件名搜索走两套入口。无版本约束时不是随便命中最后一个，而是按版本规则取最高的匹配者。因此一个查询链只写名字时会解析到最高版本，写定版本的链能被独立找到。名字和版本组合出独一无二的身份，别名或相似类名不能替代这个地址。

### 装配、查找和每次请求的执行是三件事

`ExecutionFactory` 持有链注册表，也持有索引事实、schema 信息、特殊词表登记、语言服务、渲染器和执行器。构造期间装配组件及链，结束后冻结。它创建 `Execution` 时把这组引用装进 `Execution.Context`；单次请求再有自己的对象。这里的冻结不是给对象加锁：`ComponentRegistry.freeze` 只将可写标志置真，之后修改方法拒绝。查找期间没有逐次改表操作，所以注释用它来避免额外的同步和强制跨线程刷新。已取出来的组件引用仍可在请求间共用，但如果它内部有可变状态，仍得另外设计并发。

### 执行责任链不改变装配排序

`SearchChain.searchers()` 返回构造时定下的执行顺序。`Execution` 给查询设定自己，交给基类逐站处理；搜索器可自己再推进下一站或直接产出结果。这一节只确认它拿到的链来自哪里。链注册时只挑搜索器并冻结，不负责在一次请求内重新排序搜索器。要让不同用户拿不同链、不同档案时，选择发生在构造新的 `Query` 或 `Execution` 之前；一旦请求进入执行，链的成员集合不变。

### 查询档案编译进自己的注册对象

查询档案存的是另一类值，影响查询模型中的属性等。`CompiledQueryProfileRegistry` 从配置中的档案定义经 `QueryProfileCompiler` 算出编译对象，只注册自己可查的 `CompiledQueryProfile`。`SearchHandler` 依据请求得到 `queryProfile` 名并查它，再把查得对象交给 `Query.Builder`。链里的组件从查询模型读取值、发出其他查询时，也可以照常创建 `Query`。因此排序配置、查询参数、搜索器与嵌入器不是互相替换的注册项；只在一个表里改名不会改掉另一张表的对象类型或地址。

## 数据结构长什么样

### 组件注册表的双索引，不是一条组件列表

`ComponentRegistry` 的 `componentsById` 是完整身份到对象的映射；`componentsByNameByNamespace` 是多层映射：名字空间先定位，再取组件名，再在名字下列多个版本。`register` 同时写两边，所以即使同一个名字的多个版本都保留，按完整 id 也能取返回指定对象。`getComponent(ComponentSpecification)` 从名字和版本约束进入，`findBestMatch` 遍历该名字下的候选，不带版本约束看所有版本，最后保留最高匹配者。按 `ComponentId` 查找则直接取完整键；不知道彼此差别，就可能把“最高版本”的定位当成“唯一实现”。`frozen` 一个布尔字段控制可写状态，`allComponents()` 返回当时对象的不可变列表快照，不能再对这份列表追加。

### 链注册与搜索器注册有父子关系

`SearchChainRegistry` 继承通用链注册表，另持一个 `SearcherRegistry`。构造时用给出的全部组件，遇到 `Searcher` 才填写搜索器表；`SearchChainRegistry` 的 `freeze` 同时冻结两层，构造函数输入只填搜索器时那个新登记表也会先立即冻结。`SearcherRegistry` 源码注明它是保留给早期公共接口的兼容入口，不代表今天部署的主选择让请求先到这里查。`SearchChainRegistry.getChain(String)` 到父表按组件名约束发出查询，返回 `Chain<Searcher>`；`getComponent` 重写则把结果作为 `SearchChain` 返回，若值不是该子类就构造等价的搜索链包装。同名不同版本落在父表的版本映射里。

`ComponentRegistry` 还有按组件 id 保存对应的版本集合，因此同名对象不必被一个字段覆盖掉。名字空间与组件名共同决定外层键，完整身份也必须匹配才能使用精确的 id 入口。若某个配置片段只给出名字或部分版本，那么返回的是从符合约束的版本中算出的最佳项；它在表冻结后不会随另一个线程的临时修改而改变。链表自己存的是所选的 `Chain` 对象，查名称时转入父表，再决定是否包成 `SearchChain`；两层不是同一条可写列表，也不是“搜索器名表就是请求链表”。

### 工厂保存的是关闭后的引用集合

`ExecutionFactory` 的构造器先建链注册表、冻结，再派生 `IndexFacts` 并冻结，随后生成 `SchemaInfo`、`SpecialTokenRegistry`，创建渲染执行器和 `RendererRegistry`，保存执行器。它不把单个 `Query` 放在自己的字段里；`newExecution(String)` 现查链，封入共享的上下文，构造单次执行。`newExecution(Chain)` 接收已经选好的链，所以即使没有用 id 查询，同样会拿注册表等构造上下文。`deconstruct()` 会处理渲染器和相关执行器，不是撤掉一个查询使用的链；两者生命周期要分开。

<figure class="wiki-viz" data-viz="vespa-f94-assembly-graph" data-kind="graph-relate" data-title="搜索链、查询档案与排序输入不对号入座"></figure>

## 怎么实现的

### 先把你收到的现成组件当资源，而不是另造一份

`ExecutionFactory.createSearchChainRegistry` 从 `ChainsConfig` 经 `ChainsModelBuilder.buildFromConfig` 得到模型，并把这个模型与容器里已提供的 `ComponentRegistry<Searcher>` 一起交给 `ChainsConfigurer.prepareChainRegistry`。前者描述配置了什么、谁依赖谁；后者拿到的是可以查找的组件对象。装配不是仅仅把类名装进列表，缺对象会立即导致失败。`getComponentOrThrow` 找不到就抛出 `ConfigurationRuntimeException`，提示没有这个组件，调用者不会得到一个占位的搜索器并带着他继续服务。原配置逐项写了的 ID，可在这里按名称版本取到，不应另行用类名反射查一份近似实现。

### 让组件得到配置和注解合起来的依赖

`prepareChainRegistry` 首先为模型中 `allComponents()` 的每项查出现成搜索器对象，再把该模型项声明的依赖交给它的 `initDependencies`。`ChainedComponent` 将这份依赖与本类注解描述的依赖求并集。依赖不是另一个查询档案属性：它要让链构建器知道谁先谁后或谁提供什么。重复执行这项依赖初始化与否、何时冻结组件对象，属于容器装配的责任；本方法只做了这次显式传递。若一个组件在注册表里可用，但它不是所需名字的模型项的对象，仍不会因此获得另一个组件的配置。

### 从链继承结果实例化每条链并完成排序

完成依赖传入后，`instantiateChains` 遍历 `allChainsFlattened()`。每条展平后链包含继承合并与排除的结果，逐项 `component` 引用从已提供的表取出实例，再以 `new Chain<>(componentId, resolved, phases)` 构造可执行列表。源码中部分核心类带包限定字段，链在运行时对外暴露的方法才是稳定接口。`ChainsConfigurer.resolveComponents` 只负责按名字版本取得一组对象，不按随机桶号排它们的顺序；实际构造走 `buildChain`，把 `phases`、组件加入构建器后 `orderNodes` 定顺序。整条链构造失败会包成带链 id 的配置异常，因此在服务之前就会拒绝有误的链，但错误所属阶段是该条链的实例化而非请求时的某个搜索器抛异常。

### 链注册时同时检查冻结与版本

`SearchChainRegistry.register` 把链交给父表，按链身份写入；`setupSearcherRegistry` 则从所有组件中挑 `Searcher` 组成搜索器表并关表，旧查找接口主要保兼容。工厂最后调用 `searchChainRegistry.freeze()`，父表不能再添加或移除，搜索器表也不能再动。在它以后导入组件或更改搜索结果里的选择，不能在同一个对象上调用普通 `register` 生效，硬做会收到 `IllegalStateException`。一个查询的 `SearchChain` 若使用名字但没写版本，便通过父表取得满足条件的最高版本，不是按注册先后或按类加载先后选。

### 把查询档案从声明算成可查的编译对象

`CompiledQueryProfileRegistry` 构造器先用 `QueryProfileConfigurer.createFromConfig` 还原原档案注册表，保存其中的类型表。对每个声明档案，安排执行器调用 `QueryProfileCompiler.compile(inputProfile, this)`，编译结果用 `register(doneQ.take())` 进入编译档案表。它用队列协调和 `maxConcurrent` 的交错，并不是为了给每个请求发独立编译任务。若中断会恢复相应处理，防止执行器关闭后继续产出一群无法交付的档案。编译后的 `CompiledQueryProfile` 是单独类型，继承组件抽象和 `Cloneable`，不等于运行时导出的简单键值表。若能直接注册还没有编译的原 `QueryProfile`，编译注册表的引用语义便会被绕过；构造器中的 `this` 会把已归档编译对象作为引用解析的口径。

### 请求到来先拿到编译档案，再构造查询

`SearchHandler.handleBody` 从请求属性取得 `queryProfile`；若未给，传 null 到 `findQueryProfile`，那条路径会找名为 `default` 的档案而不是任选一个。若正式查找不到完全匹配的名字，`findPathParentQueryProfile` 会看带斜杠的匹配入口和逐层截去尾段的父路径，但父档案的类型必须允许按路径匹配，否则仍无结果。`Query.Builder` 在构造前接收请求、请求属性、编译档案、嵌入器、区域信息和工厂的 schema 信息。非法输入会让构造抛出 `IllegalArgumentException`，处理器转成非法输入错误。如果指定了一个名字却没找到档案，响应里能给专门的档案错误，不等于未指定时找不到默认档案的另一种情形。

### 参数来源是请求映射与档案的不同输入

`requestMapFromRequest` 对普通请求用 `propertyMap`；带 JSON 的 POST 先由 `Json2SingleLevelMap` 生成扁平映射，再用请求属性覆盖同名项。处理器还拒绝同时含 `yql` 与 `select.where` 或 `select.grouping` 的请求，也拒绝同时含普通 `query` 与这些查询语法项的请求。`Query` 构建时把编译档案交给请求模型，查询解析后读取具体值；档案可以贡献主排序 profile 等缺省，嵌入器实例与链组件则是按组件表解析并交给可用路径构造查询。排序页会解释 profile 和 ranking 参数如何进入分析器与后端，这里只指出两处入口：一是建查询时把编译档案挂上，二是在执行时选出一条链，不是把两者都压成不存在的 `rankProfileRegistry` 检索。

### 在没有有效查询时不必为找链花资源

处理器得到请求后先执行 `query.validate()`。检查先于 `resolveChain`：查询非法就直接构造带错误的 `Result`，没有先选链；只有有效查询才读取 `Query.SEARCH_CHAIN` 或使用默认链名。`resolveChain` 对显式请求的名字 **不** 回到后备：找不到就是找不到。未显式指定时先找名为 `default` 的链，再找 `vespa`。存在 `vespa` 不等于无指定的 `default` 总是不合法，恰好把它选作后备；显式请求某个拼错或没注册的名字也不应借 `vespa` 继续执行。如果找到了链，但等待后剩余时间为零，处理器仍返回超时，不开始 `searchAndFill`。

### 组装执行对象，再调用真正运行搜索器的入口

`searchAndFill` 调 `executionFactory.newExecution(searchChain)`，`Execution` 对这条已选链保存上下文并设游标，搜索器在请求中推进或提前返回。处理器随后显式调 `fill(result)`；代码对首站为 `StatisticsSearcher` 的链做了跳过，注释说明该搜索器自己处理填充，因此不应把这条部署级后处理简化成每条链都无条件调用。请求的 oTel 事件记录链 id 和查询排序名，性能日志可记录耗时，但这些追踪行为没有改变链。处理器从一次执行里拿到的 `Result` 被 `HttpSearchResponse` 用作数据；渲染器在响应前通过 `toRendererCopy` 克隆、初始化，不让所有请求共享一个可变的渲染实例。可观察到哪些字段还区分结果、HTTP 状态和响应渲染。

### 修改已经发出的配置会换注册对象，不会重排当前请求

`ExecutionFactory.newExecution` 可以按链 id 从现有冻结注册表取值，新的 `Execution` 还会构造自己的上下文子追踪等对象，但它不会把新收到的配置回写注册表。配置代理或容器重建一侧若交付了新配置，工厂构造及链注册的路线才会面对新的组件集合与链规格，是否重建及哪些对象可复用由重配置实现决定。处理器每次请求的档案查找使用的是注入的 `CompiledQueryProfileRegistry`，并非向一个共享可变字符串变量读现在搜索器都爱用的 profile。列出这几种边界，才能回答“插件改后下一请求能不能见”：先查有没有新的交付、容器是否重建了对应注册表，再看怎么选择，不能凭改配置名推断。

## 一次操作里数据怎么变

假设应用声明了一条带自定义改写器的链，有两个版本的改写器；这个实例化路径选了最高匹配版本，同时生成两条名字不同的链。请求到来带 JSON 清单与 `queryProfile=prod/zh`。请求属性覆盖 JSON 同名项后，处理器先查编译档案，拿到精确或允许路径匹配的父档案，否则形成专属错误；再用请求属性和档案构建查询对象。查询验证通过才读链名，显式名字找不到不退回；未写名字则按默认链名与后备链名顺序解析。选中的不可变链交给工厂封装成一次执行，执行对象先指向链头，逐站推进或提前停止，直到得到结果；处理器在合适的路径做摘要填充，再拿渲染器副本写回。

另一种变化是部署或容器重配置交付了一份新组件集合。工厂先查所需的现成搜索器和组件，给链组件初始化处理的依赖，再构造并排序所有展平链，注册到表中并冻结；旧对象在同一引用上不因冻结后再次注册而改动。查询档案由编译构造路径产出可查对象，新请求选择新的链或档案是取自新的注册集合。正在进行的请求仍沿它在当时选择的引用执行；配置已改变、新对象已可查和旧请求结束，是三个需要观测的时刻。用一张“热替换同一个列表”的图来概括，会忽略新请求所用的对象来源。

如果所选搜索器在生产某一中间结果后提前返回，后面的搜索器不会被调用；已经产生的结果仍须经过响应路径，处理器不会因此把链改成继续调用剩余条目来补全。这种提前完成减少了执行对象要走的站数，但后一个搜索器是否“也在链里”与本次请求是否调用它是两个不同的判断。查看注册身份和查看本次运行轨迹，正好区分这两种结果。

<figure class="wiki-viz" data-viz="vespa-f94-request-sequence" data-kind="sequence-diagram" data-title="一次搜索从编译档案到执行器的路径"></figure>

## 关键取舍

**组件以身份查询，避免手写实例关联。** 名字与版本在组件表中区分对象，链引用通过查找得到同一对象；修改组件或替换版本由模型选择，无需给每个链赋一组类名。代价是缺少版本约束时按最高匹配，不能引用一组并行实例作为单个命中。所装配的链是成员列表不是浮动的按名服务白名单，成员选了就固定。

**用冻结换取读取路径简单。** 注释明确指出冻结后不再加锁或强制内存同步，所以一次执行可不断从上下文读组件。这种便宜是装配顺序换来的，不意味着强制线程安全；例如处理器渲染的副本、组件的初始化都各有针对性。要热换时，合理的位置在重新交付注册对象的一侧，而不是一边读写冻结映射。

**依赖初始化与执行调用分离。** 链的先后顺序在构造和依赖解析时定，搜索器只负责运行时推进下一站。运行时路由和跳过下一站可以改变这个请求的行为，却不会篡改链；反之，重新排列链规范不代表每一个正在执行的请求就同步换了次序。

**取回默认档案也看类型能力。** 精确名字查询失败后可考虑父路径，这能共享多层目录式配置，但必须有 `getMatchAsPath` 权限。它不能让“拼错的显式链名”像档案一样自动退回父名。两种解析逻辑对无匹配的期望并不一样；把同一种“返回空”的处理复制过去会改变错误面的行为。

## 边界与常见误解

**“理解了 `SearchChain` 就知道实际用哪条链。”** 注册表还会选名字版本，工厂需先获得链表和已提供的搜索器，处理器再依请求决定选默认、显式名或无匹配怎么办。独立的 `SearchChain` 对象不能替代部署的注册信息，也不能证明提供它的服务收到过任何请求。

**“查询档案就是另一个组件名字表，改名后直接换服务实现。”** 编译档案注册表拥有 `CompiledQueryProfile`，是有独立构造路径的值模型，与链的 `SearchChainRegistry` 分开。`default` 档案和默认链同名并不意味着彼此替换或共同命名空间。

**“冻结过所有组件后，改型就别想了，其它实例也无法并存。”** 冻结禁止的是该表后续注册；同一名字已有多个版本仍可以同时存在，按精确版本找到旧对象。如果片段请求没给版本，最高匹配版本会选最近版本，别把两个结论混在一起。

**“一个有效查询就一定找得到链，构造超时也就足够。”** 验证通过但显式链名不存在会得到参数错误；有链但等待后剩余时间为零会走超时分支。归档与来源本身不说明它被实际执行，需要请求记录、搜索器结果和错误信息来区分。

## 源码落点

| 符号 | 文件及作用 |
|---|---|
| `ExecutionFactory.createSearchChainRegistry` | 从配置、现成搜索器对象构建并冻结链注册表 |
| `ChainsConfigurer.prepareChainRegistry` | 查找对象、传依赖、展平链并实例化 |
| `ComponentRegistry.getComponent(ComponentSpecification)` | 按组件名和版本约束解析最高匹配对象 |
| `CompiledQueryProfileRegistry.findQueryProfile` | 查找编译档案，无指定名时返回默认档案，可沿允许的路径父项 |
| `SearchHandler.resolveChain` | 按显式或默认链名解析，仅未显式指定时退回后备链 |
| `SearchHandler.searchAndFill` | 用工厂建立执行并取得结果、处理摘要填空 |
| `ChainsConfigurer.instantiateChains` | 按实例化链规格并登记链的入口 |

## 参考

- [SearchChain 的继承、排序与 Execution 推进](f50-search-chain-execution.md)
- [QueryProfile 的继承、变体与冻结](f51-query-profile-freeze-variants.md)
- [Ranking 的排序配置选择与临时覆盖](f44-ranking-profile-selection.md)
- [Vespa 仓库](https://github.com/vespa-engine/vespa)：核对 `ChainsConfigurer`、`ExecutionFactory`、`SearchHandler`、`CompiledQueryProfileRegistry`。
- [Vespa 文档](https://docs.vespa.ai/en/query-profiles.html)：查询档案的使用口径；本页以源码构造函数及查找方法为准。

## 与主核 / AI 的关系

主核或 AI 服务把 Embedder、改写器、召回器和 reranker 装进一条链时，可将对象装配、按标识查找和单次调用状态分开。对模型名或用例建组件版本表，和给用户分别绑定 profile 是两件事；后者要先行编译且解析失败也没有理由暗中用同名组件顶替。处理器在请求构造后才找到链，适合为不同路由构造不同检索计划。若评估 fine-tuning 或换 embedding 后同一个请求是否变好，追踪里同时保留选中组件标识、请求档案和实际执行途径，才能让配置改动、运行失败与质量变化可区分。
