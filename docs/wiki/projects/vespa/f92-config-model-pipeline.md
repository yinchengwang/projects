---
project: vespa
feature: config-model-pipeline
title: 配置交付流水线：从应用声明到模型结果与部署准备
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/java/com/yahoo/vespa/model/VespaModelFactory.java
    symbols: [VespaModelFactory, createModel, createAndValidateModel, validateXml, buildModel, validateModel, createDeployState]
  - path: config-model-api/src/main/java/com/yahoo/config/model/api/ModelCreateResult.java
    symbols: [ModelCreateResult, getModel, getConfigChangeActions]
  - path: config-model/src/main/java/com/yahoo/vespa/model/application/validation/Validation.java
    symbols: [Validation, validate, validateModel, validateChanges, validateFirstTimeDeployment, createContext]
  - path: configserver/src/main/java/com/yahoo/vespa/config/server/modelfactory/PreparedModelsBuilder.java
    symbols: [PreparedModelsBuilder, buildModelVersion, createAndValidateModel, validateModelHosts, PreparedModelResult]
  - path: configserver/src/main/java/com/yahoo/vespa/config/server/session/SessionPreparer.java
    symbols: [SessionPreparer, prepare, Preparation, buildModels, makeResult, writeStateZK]
  - path: config-model/src/main/java/com/yahoo/vespa/model/container/search/QueryProfiles.java
    symbols: [QueryProfiles, getRegistry, validate, validateTensorField, getConfig, createConfig]
  - path: config-model/src/main/java/com/yahoo/vespa/model/container/component/chain/ChainsConfigGenerator.java
    symbols: [ChainsConfigGenerator, getChain, getComponents]
  - path: config-model/src/main/java/com/yahoo/vespa/model/builder/xml/dom/chains/search/DomSearchChainsBuilder.java
    symbols: [DomSearchChainsBuilder, newChainsInstance, readChains]
---

# 配置交付流水线：从应用声明到模型结果与部署准备

## 先讲个场景

服务团队在应用包里加了查询档案里的维度、调整了搜索链，另写了一条新的分配规则。提交后，配置服务能回一个准备结果；查询链和查询档案又分别表现为一个对象、一份编译产物和一个运行时注册表。如果只看到“新配置已被接受”，很容易把它当成“所有容器已经加载新链”或“部署命令校验过所有实例”。实际还有几道可分开的关：文件结构能不能被模型读取，构建出来的模型是否通过应用和变更验证，准备动作带来的副作用是什么，以及部署什么时候让这一版开始生效。

这里选讲配置交付中承担切换与校验的部分，不重讲模型树如何建各族群生产者，也不重复读取器寻找已有配置实例的过程。模型树和构建器的角色已经在前文介绍，本页从 `SessionPreparer.prepare` 入手，追踪应用经过模型工厂返回的 `ModelCreateResult`，再看 `QueryProfiles` 与 `ChainsConfigGenerator` 怎样把声明的不同部分变成运行侧配置。模型构建成功、准备成功、活版本切换是三个有不同证据的状态。

<figure class="wiki-viz" data-viz="vespa-f92-delivery-layers" data-kind="arch-layers" data-title="准备的四个关卡：模型、变更、结果与活版本"></figure>

## 一句话职责

部署准备路径先让配置模型及其验证器产出模型与变更动作；应用模型把链和查询档案分别写进容器配置；真正使版本运行还由后续激活路径完成。

## 机制是什么

### 工厂有两条模型入口，完成度不同

`VespaModelFactory.createModel` 调 `buildModel` 前使用一个禁止报错仍照过程继续设置的 `ValidationParameters`；它不等于所有校验都执行。准备路径使用 `createAndValidateModel`：先 `validateXml`，再创建部署状态、构建模型，最后执行 `Validation.validate`，把模型和动作放入 `ModelCreateResult`。`ConfigModelRepo` 的建模型步骤是这里的子步骤之一，不能独揽这里的全部验证与交付责任。

### 模型与动作一起出来，准备侧还要核对主机

`ModelCreateResult` 保存模型与要求列表。列表的注释说，成功启用新模型前还需做这些动作，类型覆盖重启、重处理、回填等，不表示动作已经执行。`PreparedModelsBuilder` 取得结果后还会 `validateModelHosts`；它的 `PreparedModelResult` 同时保留文件注册表和动作。只有模型对象没有动作而忽略变更需求，就用“第一次能算出来”代替“部署能衔接”。准备响应集结了模型结果，但真正切到某一个活版本的时间不由这项方法决定。

### 只有改了分析对象，才进入配置的文本形状

模型中的 `QueryProfiles` 和 `Chain` 是应用分析结果。前者实现配置生产契约，输出的 `QueryProfilesConfig` 携带被定义的档案、类型、引用和属性；后者交给 `ChainsConfigGenerator`，输出 `ChainsConfig` 中的组件、链、继承、排除和阶段。容器启动构造 `CompiledQueryProfileRegistry`、`ExecutionFactory` 时，配置类再进入各自的运行时构造路径。这三阶段的名称相似，但不应该因模型变量叫 `SearchChain` 就跳过配置的序列化与重建。模型对象持有生产配置的能力，文件或记录承载交出的结果，运行构件按这些结果重新装配，每一层都有自己的对象类型。

## 数据结构长什么样

### 工厂到结果的对象序列

`VespaModelFactory.createDeployState` 以模型上下文提供的应用包、录志器、配置定义仓、文件注册表、执行器、属性、Vespa 版本、主机供应者、区域和时钟等组成“这次构建的输入”，并保存前一个模型等引用。输入不只有一个目录字符串：同一包在不同版本、区域或已有状态上可以产出不同模型。`validateXml` 若能得到应用目录先通过 XML 和包含目录校验；否则调用应用包的 `validateXML`，忽略开关为真时才重抛或不抛。接着 `buildModel` 取得 `VespaModel`，`validateModel` 通过 `Validation` 得到变更动作。返回的只有模型对象与动作列表，两者由成功路径填好；它不是把错误吞掉后继续用的配置包装。

### 准备结果是模型列表加分配，不是一张生效状态表

`SessionPreparer.prepare` 准备输入环境后调用 `buildModels`，返回 `AllocatedHosts`。模型列表由 `PreparedModelsBuilder` 逐项构建；每项有模型版本、模型、文件注册表和动作。`makeResult` 把它与分配信息包入 `PrepareResult`。非 dry-run 时还触发应用包分发并写状态到 ZooKeeper，写入的内容围绕模型、分配、文件、端点和其他元数据；“写入准备状态”和“激活活版本”仍然不是两个等价动词。中间若 `checkTimeout` 发现超时可能向调用者报错，因此返回的准备结果不能解读成后台所有步骤从此都能无限等待。

### 档案的声明形状与编译后的对象

`QueryProfiles` 字段是一个 `QueryProfileRegistry`，构造时可以检查类型中的张量形状，也能发现整套声明没有任何引用档案的类型。`QueryProfilesConfig` 里对应的是配置生产器输出的一份描述，里面包含属性、继承、类型和变体。到了运行容器，配置描述再被还原成注册表，`QueryProfileCompiler` 把所需的值与引用编译为 `CompiledQueryProfile`。模型记录一份声明，配置承载可交出的数据，编译对象才在请求时按名字查到并读取值。同名不等于这些对象属于同一种生命周期。

### 声明或类型出错，不等于文档内容出错

`validate` 检查类型中的张量字段：数组索引张量若没有给定维长度，会在 `validateTensorField` 抛 `IllegalArgumentException`；又检查是否只定义了类型却没有档案引用，若如此通过部署日志发警告，主动提示张量字段可能按字符串读取。这是定义时的规约说明，不是遇到文档内容就发的警报。配置生成 `getConfig` 只输出所有档案与不属于内置的类型；档案对象的 id、type、继承、变体和属性被编码进配置结构，运行时编译注册表再次把这些结构还原和编译，两层并不共享同一个可变原对象。

<figure class="wiki-viz" data-viz="vespa-f92-artifact-graph" data-kind="graph-relate" data-title="同一个应用包末尾的几个交付物"></figure>

## 怎么实现的

### 先确认这次准备谁负责，再读模型上下文

`SessionPreparer.prepare` 从准备参数取应用身份，构造当次 `Preparation`。它取模型工厂注册入口、验证器、tenant 路径、会话目录、应用包、时钟、证书与端点等依赖，先 `preprocess` 处理应用输入，再构建模型。准备进程不直接把输入目录变成一份最终 HTTP 内容；它借由 `PreparedModelsBuilder.buildModels` 集齐各工厂返回的模型及文件注册结果，同时把模型分配到的主机装入 `AllocatedHostsFromAllModels`。当构建结束或取得结果时，源码检查等待时间是否耗尽；在经过配置模型之前就失败的是这次准备，而不是查询请求的某一条搜索链。

### XML 验证与模型验证发生在不同步骤

`VespaModelFactory.createAndValidateModel` 先 `validateXml`，中间留的是配置模型的历史对象尚不能证明的事：哪些元素在哪里出现、包含目录是不是合法。不是所有包都由本地目录提供，所以处理方式有本地验证器和包装应用的两个入口。构建成功之后才进 `validateModel`，添配的应用验证器、路由检查、模型本身约束及部署状态对比依次收集动作或报错。`Validation.validate` 以 `createContext` 装配一次带模型的验证上下文，检查 `validateModel` 所覆盖的 schema 目录、bundle、张量、排序和网络访问等项目；若有 `additionalValidators` 逐项跑，而首次和既有应用的分支并不相同。这个方法适合称为“application validation”，不能只当成语法解析。模型在本阶段返回并不等于前一步已经展示了每一个潜在副作用。

### 首次部署与版本变更收集不同的东西

`Validation.validate` 在首次部署时调用 `validateFirstTimeDeployment`；否则前一个模型存在且是 `VespaModel` 时调用 `validateChanges`。首次路径着重基本完整性，例如冗余和最小节点数；变更路径对照两个模型，报告使新配置生效还需要的动作。`validateModel` 等步骤与变更处理共用一个验证执行对象，校验抛错在 `throwIfFailed` 时体现。`createAndValidateModel` 最后把非空动作随模型返回，不应把动作列表已经产出当作应用已经重启、重处理或回填文档；这些动作需由激活和运行路径承担。验证忽略选项处理的不是“所有错误一律忽略”，例如不同方法仅对各自异常按参数决定是否重抛。

### 工厂返回之后，准备还要检查主机

`PreparedModelsBuilder.buildModelVersion` 调工厂取得结果，再包装为 `PreparedModelResult`；它的 `createAndValidateModel` 方法还接上 `validateModelHosts`，检查模型分配的主机是否能被供应或确认。准备者因此能区分两类失败：模型或应用不满足约束，以及它虽可生成却无法在给出的主机部署。源码构建和验证后检查 `TimeoutBudget`，这说明计算成功还需要受预算约束，不能保证外部重处理也在此结束。准备侧对每个模型保留动作和文件注册表，而不是留下一个“prepare 成功”的布尔值；调用者可从 `PrepareResult` 读出多层结果。

### 准备之后的分发和暂态记录仍是独立动作

`prepare` 调用 `makeResult` 之后，只有非试运行才触发应用包分发与若干持久化调用。`writeStateZK` 传入新文件引用、模型分配、容器端点及由动作算出的激活触发器；它写的一组信息不同于某个已开始执行的控制操作。试运行会经历模型与准备结果的构造，跳过的却是这些分发和写入块；据此不能说 dry-run 一样改动了线上对象。即使非试运行，这里也只是准备行为的一部分，不能因为有触发器和版本记录便认定读取节点已全部确认收到新配置。

### 查询档案由模型导出，并保留规约的可检查性

`QueryProfiles.getConfig` 遍历档案注册表后，以 `createConfig` 输出 id、类型、继承、变体和属性；类型注册表则仅挑非内置类型。有引用时，输出引用到的档案或类型 id，不包含那些引用的内联副本；继承与否需要固定下来，不然仅看叶子档案所带的属性无法重建整体查询含义。`QueryProfiles` 对张量类型会核对数组维长度，如果声明了类型却没有应用档案引用，则在部署日志提醒约定浪费；这个校验没有暗示它将替你填默认档案。生产器输出的是模型已经整理好的配置数据，后续运行时还经 `QueryProfileConfigurer`、`QueryProfileCompiler` 等创建编译对象。

### 搜索链从声明模型变成容器需要的链配置

`DomSearchChainsBuilder` 是 XML 搜索链模型的读取入口，它面向搜索器和 federation，而不是任意处理器。其内部生成的搜索链节点通过 `ChainsConfigGenerator.getChain` 导出：同一份 `ChainSpecification` 被拆成组件引用、继承的链规格、排除项和阶段；组件名引用经 `getComponents` 输出给配置。运行时的 `ChainsConfigurer` 则把这些链配置、新建模型及容器已持有的搜索器实例组合起来，能发现引用不存在，再构造成不可执行链。`ChainsConfigGenerator` 本身不启动执行器，也不为组件发请求。边界在于模型端点与运行时读取配置的对象不是同一套类，部署者必须防范模型接受配置而运行时发现构建约束不满足的情况。

### 让“某动作未完成”阻止切换，而不在里面偷偷执行

应用验证器能够把重启、重处理或回填列为模型返回的一部分；这个责任划分使准备路径可以继续计算和上报，不必同步运行所有数据工作。然而动作是启用新模型的必要条件，不是每次查询要执行的钩子。例如重处理应走索引与文档处理的后台任务，重启属于节点运行管理；准备路径没有替它们调用。对使用者来说，看到准备结果含动作可据其诊断后续计划，看到含空列表也不自动证明节点已经读取了某个配置。新对象交付和节点生命周期需由后续路径落实，这与静态模型能计算理想状态相互独立。

### 编译和装配时会有另一些检查，不等同应用模型校验

运行侧查档案名未找到、父路径无路径权限，和 `QueryProfiles` 构造期关于类型与张量维度的校验不是一个对象。容器按配置实例化 `CompiledQueryProfileRegistry`，再由 `ExecutionFactory` 组装链；这些步骤与准备期模型验证有先后，但属于不同测试输入。应用模型提供结构和生成配置的能力，不证明每个已经运行的容器此刻用的是那版编译档案。因此排障可用四条证据：准备模型结果及其动作、新版本文件或配置的实际交付、容器构造的编译/链表、请求所用对象。它们应能沿同一应用版本对上，而不应只看其中一项。

## 一次操作里数据怎么变

提交一次版本准备，先把读取的应用包、部署上下文和已有状态经 `Preparation.preprocess`。进入 `buildModels` 时，逐个模型工厂取得模型版本，加载并校验 XML，创建该次部署状态与模型；执行应用验证并决定动作列表，取得能部署的模型。模型从工厂出来变成 `ModelCreateResult`，准备侧补主机检查与超时检查，再保留到 `PreparedModelResult`。各模型的计算结果与分配表被装进准备结果，应用文件也留在准备时的一组引用里。此处还没有发生真实重启、文档重处理或配置查表动作。

如果这次不是试运行，路径触发包分发、准备状态写入等副作用；重点是把这次准备结果登记为下一步可能的部署对象，而非把所有节点换成新模型。已活的旧版本仍在处理请求，直到后续生效路线安排切换。新请求在运行侧是否找得到新的查询档案、链或处理组件，要看活版本和容器是否已实际构造新注册表。若计划结果列出动作，应把对应工作视为启用新版本还需要完成的步骤，“准备成功”与“全部动作已完成”是不同观察。

对于一份单独的查询档案修改，它在模型里发生类型或继承变化，模型输出重新生成它的配置数据；容器端再次编译后才得到可被请求查到的新 `CompiledQueryProfile`。同理，链的成员或继承修改会改变链配置，经运行侧实例化才形成新的有序链。容器与搜索核从应用包得到的若干对象互不复用同一进程内存，对此次变更是否生效就需要按各自确认点观察，不能拿准备响应代替所有节点的进程日志。

若验收的对象是某个模型版本，准备结果还保留版本号、分配、文件注册表和动作；后续的激活与观测应对上这一版的标识。若有多个模型或旧版本仍然在旁，看到单份运行指标不等于全部版本都完成模型重算。应当结合当前有效版本和这次准备的响应，说明哪部分已算好、哪部分仍待确认。

<figure class="wiki-viz" data-viz="vespa-f92-prepare-flow" data-kind="flow-chart" data-title="何时错误终止准备，何时把动作交出去"></figure>

## 关键取舍

**先算出整份模型，再把副作用作为动作交付。** 模型可以描述重启、重处理和回填的必要性，而不等这些工作完成后才算准备。这使计划结果可携带影响面，能先检查约束再决定启用。代价是调用者必须正确消费返回的动作；没有动作被执行的证据，就不宜说新版本已经完整交付。

**分别在模型、运行配置和容器对象处检查。** 模型验证器理解应用声明的语义，运行侧会检查能否用具体组件对象构造链以及配置值如何编译。检查重叠，不能互相完全代替。因为两种检查对应不同的输入环境，实践里准备通过后仍有容器启动或查找错误并不代表准备没干活；应报明具体在哪层失败。

**准备记录有事务式的完成边界，但不等于全部后台工作完成。** `makeResult` 和超时判断决定这一次准备是否已形成可用返回；结果内部的资产、动作、分配各有生命周期。提前完成可以降低重复运算和状态耦合，区分了谁承诺返回什么，访问外部资源及完成重处理却是独立过程。

**查询档案在模型层就保留其可检索形态的规则。** 只给类型却没有档案引用会让声明失效，张量形状的无界索引维也可能在输入处以错误文本读取。模型选择先提醒或报错而不是编造默认对象；这种早发现牺牲了一些看似宽松的输入，却让后续运行时少一类只在不同请求路径中暴露的偏差。

## 边界与常见误解

**“准备调用返回就代表新配置已经在线。”** 返回中的模型和动作是准备产物；活版本的切换以及运行侧加载是后续动作。试运行还可能不触发应用包分发和准备状态写入，因此它们连准备落盘都不一定相同。

**“一次模型验证只会发现声明语法错误。”** 它既检查内容型约束，也结合此前模型报告启用时需要执行的动作；文件验证在工厂入口先做，主机检查在准备侧随后做。阶段不同，失败消息该归因于什么也应该不同。

**“重处理和重启需要在模型构建方法里完成，才能算真正校验过。”** 验证器把要求列出，交给启用路径落实，负责计算和负责动工分离。列表为空与此后有无节点更新乃至请求是否选到对应对象，都不是同一件事。

**“配置模型就是一份查询档案，在另一处只是拿字符串读取。”** 模型既生成档案的声明配置，也生成搜索链、收集分配，并输出若干供不同组件构件的配置。档案只是其中一种配置；把 `QueryProfilesConfig` 与 `CompiledQueryProfile`、`ChainsConfig` 与运行时链混为一谈，会忽略真正需要检查的对象仍在哪里。

## 源码落点

| 符号 | 作用 |
|---|---|
| `SessionPreparer.prepare` | 预处理包，构建模型、形成准备结果，并区分非试运行的持久化初始化 |
| `VespaModelFactory.createAndValidateModel` | 调 XML 校验、构建模型并执行发布验证 |
| `Validation.validate` | 检查模型，按首次或已有应用分支收集启用所需动作 |
| `ModelCreateResult` | 把算出的模型和仍需执行的动作交给调用者 |
| `PreparedModelsBuilder.createAndValidateModel` | 工厂验证结果之后追加模型主机检查与预算检查 |
| `QueryProfiles.getConfig` | 把已校验的查询档案及类型输出为配置 |
| `ChainsConfigGenerator.getChain` | 携带组件引用、继承、排除和阶段生成链配置 |

## 参考

- [配置模型：应用包转模型树与配置实例](f91-config-model-derivation.md)
- [搜索器与服务装配：组件注册、链注册与请求选择](f94-search-chain-assembly.md)
- [QueryProfile 的继承、变体与冻结：运行时读取侧](f51-query-profile-freeze-variants.md)
- [Vespa 仓库](https://github.com/vespa-engine/vespa)：核对 `SessionPreparer`、`PreparedModelsBuilder`、`Validation`、`QueryProfiles` 与链配置生成器。
- [Vespa 部署与配置文档](https://docs.vespa.ai/en/configuration-server.html)：用于理解 application package 的准备与部署概念；本页以调用路径为准。

## 与主核 / AI 的关系

向量库或 AI 服务接入在线模型配置时，可以借鉴这里把模型计算、验证结果、必要变更和真正启动分开。模式里增加一个嵌入字段不只需要生成运行时配置，还要评定索引与属性需不需重建、模型是否要重新装载，以及这些动作有没有完成。若服务宣称新版本已生效，应同时知道选中的配置来自哪次准备、哪次激活，以及节点是否在跑对应的运行对象。准备结果只是计划凭据，不是替换外部参数的开关；这条区分对输出结果可复现尤其重要。
