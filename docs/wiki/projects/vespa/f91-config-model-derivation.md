---
project: vespa
feature: config-model-derivation
title: 配置模型：应用包、模型树与节点配置的边界
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/java/com/yahoo/config/model/ConfigModelRepo.java
    symbols: [ConfigModelRepo, readConfigModels, asMap, prepareConfigModels, getServiceElements, getImplicitAdmin, doEarlyProvisioning, doBuildModels]
  - path: config-model/src/main/java/com/yahoo/config/model/ConfigModel.java
    symbols: [ConfigModel, initialize, prepare, isServing]
  - path: config-model/src/main/java/com/yahoo/config/model/ConfigModelContext.java
    symbols: [ConfigModelContext, getApplicationPackage, getParentProducer, getDeployState, create]
  - path: config-model/src/main/java/com/yahoo/config/model/builder/xml/ConfigModelBuilder.java
    symbols: [ConfigModelBuilder, handlesElements, doBuild, build, DefaultModelInstanceFactory, collectAllocationRequests]
  - path: config-model/src/main/java/com/yahoo/vespa/model/VespaModel.java
    symbols: [VespaModel, getConfig, populateConfigBuilder, allConfigsProduced]
  - path: config-model/src/main/java/com/yahoo/schema/Schema.java
    symbols: [Schema, getDocument, getSummaries]
  - path: config-model/src/main/java/com/yahoo/schema/derived/DerivedConfiguration.java
    symbols: [DerivedConfiguration, getAttributeFields, getIndexSchema]
---

# 配置模型：应用包、模型树与节点配置的边界

## 先讲个场景

一份应用包里有文档类型与容器组件声明，另有一份节点清单。开发者想确认“搜索核里的某个参数现在是什么”，把声明文件传给配置生成器，就能看到包含大量默认值、组件名和命名空间的结果。但启动在主机上的内容进程拿到的，并不是市政厅里的源文件，而是从这次部署的模型树按自己生产者身份找出的配置实例。进程要靠一个稳定地址来匹配，所以同样的配置类型会出现多份，不同进程也可能只拿到树中的一小段。

理解这道流程，先别把它想成“把文件抄给所有机器”。`ConfigModelRepo` 先按标签找装配器、建模型并收集应用组件；这些模型内部再建配置生产者树，类型和自身成员给出参数。`VespaModel` 用配置构建器和配置 id 从树取到填好值的实例。容器里的搜索器、处理管线或 C++ 搜索核，只在需要时从这个模型结果取自己的那份。生成这个结果的机制和把新版本交到节点上的部署机制，是两层不同的事。

<figure class="wiki-viz" data-viz="vespa-f91-config-model-derivation" data-kind="arch-layers" data-title="应用包到节点配置：不是一次群发"></figure>

## 一句话职责

`ConfigModelRepo` 把应用服务声明解析为有序、可注册的模型图；模型通过配置生产者和配置构建器产出按地址区分的实例，`VespaModel.getConfig` 是读取当前模型配置的入口，不是向每个服务进程广播文件的通知器。

## 机制是什么

### 文件、模型与生产者是三样不同的东西

应用包是输入的声明集合。`ConfigModel` 是围绕其中一种服务或集群组件构建的应用模型，可由 `ConfigModelBuilder` 从对应元素创建，并且可以参与启动前的准备。配置生产者则代表模型树中能产出配置的单元，它有自身 id 和可被下游按类型找出的配置。模型成功构建只说明这些对象已加入这次应用模型，并不等于每个进程已经收到了实例，更不是运行期热更新。

### 组件层的先后关系与配置寻址不是同一问题

集群必须在它的节点和分发设施可被构建之后再被组装，所以 `ConfigModelRepo` 对装配器之间有拓扑顺序，优先创建前置模型。配置实例的提取另有按类型名与配置 id 查值的路线，`VespaModel.getConfig` 按这条路线查找生产者，再装配配置构建器。模型依赖决定先搭什么，配置 id 决定读出哪一份，两者不在同一个依赖图中，不能因为某个分支已经存在就认为任何 id 都能找到值。

### 生成类型与运行时组装相互握手

生成器定义配置类型的命名空间、定义名和字段元信息，并提供相应类。模型层可以用这些类型构造带默认值的实例；真正的内容配置还包含由当前应用或节点推理出的值，例如副本数、查询端口、组件路径，以及用户选择置入的覆写。同一份 schema 声明会被编译成多个视图；读一个实例时不能拿别的配置类型或别的内容域的值来充数。

## 数据结构长什么样

### 模型组件如何保留名字与位置

`ConfigModelRepo` 对模型使用 `LinkedHashMap` 保存装配器和对应 `services.xml` 元素；同一个解析器可接管多个元素，多个解析器也可能都要针对某个元素工作。模型图的节点是装配器包装，不是裸 XML 节点。装配器自身的 `handlesElements()` 返回其处理的 `ConfigModelId`，标签名和可选版本共同构成身份，包里声明的版本不会自动覆盖一个无版本的处理器。XML 同级还有 `legacy`、顶层 `config` 等由代码直接跳过的元素，它们不是模型图的边。

`ConfigModelContext` 带 `ApplicationType`、`DeployState`、父 `TreeConfigProducer`、`producerId` 和用于向仓库登记的 `ConfigModelRepoAdder`。只换父节点时用 `withParent`，只换名字时用 `withId`，它能承载重新挂接后同一部署状态和模型仓库。上下文里的 `getApplicationPackage()` 则是到 `DeployState` 查询包，所以它能读取 schema、部署策略、节点分配等跨模型资料。`VespaModel` 的配置生产者继承树，子模型可以持自己的配置哨兵；是否为连接某父节点的子树，取决于模型的实际添加，不是依据 XML 缩进自动推定。

### 配置值为何能带独立类型

在模型读取一侧，实例由 `ConfigInstance.Builder` 构造。`VespaModel.newBuilder` 从配置类得到 `Builder`，`newConfigInstance` 再反射构造该类型的实例，所以 Builder 的种类约束了字段类型和缺失的元数据。`allConfigsProduced()` 把生产者类反射识别的配置和 `UserConfigRepo` 记录的配置键合并，才有配置定义与地址的完整外部清单。

| 层 | 对象或其成员 | 在本页分别代表什么 |
|---|---|---|
| 模型仓库 | `ConfigModelRepo.models`、`model2Element` | 已建模型及其对应 XML；同一解析器对应多个声明 |
| 上下文 | `ConfigModelContext.getParentProducer()`、`getProducerId()` | 挂在哪棵配置消费者树下、从哪个 id 开始 |
| 图值读取 | `VespaModel.getConfig`、`populateConfigBuilder` | 找到生产者后取值，不回少把实例转成字符串 |
| 定义生成 | `ConfigDefinition` / 生成的 `ConfigInstance.Builder` | 可验证类型和默认；节点当前运行状态另行取证 |

模型树的内存关系有两种视角：装配器依赖构成先建什么，父子生产者关系构成节点从所属配置子树里能取什么。配置构建器按类约束接收某定义下的一组值，模型装配器可以往同一棵树添加多个有不同身份的生产者。库表存它们，不存一份已被所有目标确认安装的表；这是同一个 API 中“得到一个配置”与“看出一个部署”之间的主要距离。

## 怎么实现的

### 按服务元素定模型，不把所有元素当成节点

`ConfigModelRepo.readConfigModels` 通过 `getServiceElements` 找同级服务元素。如果根元素没有 `admin`，它把 `getImplicitAdmin` 的结果也加入待组装集合，避免管理组件只在应用的部署策略成立时才出现。`legacy` 与根 `config` 跳过；其余通过 `ConfigModelId.fromNameAndVersion(tagName, tagVersion)` 获得地址，再到 `ConfigModelRegistry.resolve(xmlId)` 取能处理它的装配器。没有装配器，代码抛 `IllegalArgumentException`；`product-discovery` 在非托管场景还单独提示它是 Vespa Cloud 能力。这比找到一个名字近似的前缀更严格：版本和可用性也会影响是否接受。

对每个已命中的装配器，仓库把相同的元素挂进它对应的列表。同一模型出现多次不必对应多个 Builder 类型，但原始 `serviceContextFactory` 对每项元素仍单独生成上下文和 `producerId`，使两个声明能拥有不同实例。新建 `ModelGraphBuilder` 添加的是装配器节点；`topologicalSort()` 给出建立模型的顺序。`ModelNode` 到 XML 元素的映射按当前注册器决定，不是由完整标签字符串匹配后再输出一个“组装者 ID”。

### 依赖图的顺序是为了先生成可用的前置模型

装配器依赖图排序先于创建模型。`doBuildModels` 按照拓扑序列调用 `node.builder.build(node, servicesElement, context)`。这次路线把 builder 图节点、原始声明、上下文一起交给装配器。基础的 `ConfigModelBuilder.build` 则先通过 `ConfigModelInstanceFactory` 创建模型，再调用 `doBuild` 填充模型；默认工厂查找单参数 `ConfigModelContext` 构造函数。这里实例创建成功并不代表参数合法，模型构造函数的约束或 `doBuild` 的实施错误都可能在填充阶段抛出异常，让本次建模失败。

只有 `model.isServing()` 的模型会进入仓库的 `add(model)`；它用于控制一个装配产品是否作为服务进入模型集合，不应理解成节点当前全部在线。所有有效模型加完后，仓库再遍历并调用旧接口 `initialize(ConfigModelRepo.this)`。源码将这一遍单独执行，是为了让某模型看到其它模型都已注册之后的分支关系，而不是在实例化到一半就宣称全树具备互相引用条件；注释也明确将此 interface 标为 deprecated。这个“建模型 + 依赖延迟处理”的两段结构与“配置文件永远立即刷新”是两个问题。

### 声明能扩展到宿主提前准备

`ConfigModelBuilder.collectAllocationRequests` 默认没有请求，可以由具体 builder 实现；`doEarlyProvisioning` 在部署属性启用时，先按模型顺序从各服务的装配器收集 `ClusterSpec`，经 `HostSystem.normalizeForProvisioning` 后交给 `deployState.getProvisioner().earlyPrepare(..., provisionContext())`。这条路径收集的是模型将要准备主机时所用的规格，不改变随后仍会从真实 `build` 的流程。没有装配器消费的请求在这里不会凭空出现，不能据存在分配规格就认为该配置模型已经产出搜索集群实例。

### 读一份配置时先找到真正的生产者

`VespaModel.getConfig(builder, configId)` 会查询生产者。一个值可能来自当前声明层，也可能由配置消费者父链给出统一属性：`populateConfigBuilder` 先调用 `configProducer.cascadeConfig(builder)`，再 `addUserConfig(builder)`，最后以可追踪日志记录 `found`、`foundOverride`。前者让模型里的生产者填自己推导的值，例如集群级信息向子项层叠，后者叠加应用用户选择置入的覆写。最终实例类型具有来自定义的字段，不是外层 XML 标签串留下的散乱值。只调用带类的 `getConfig(SomeConfig.class, someProducer)` 也是先通过 Builder 模式填充，最后构造实际类。

`getConfigInstance(ConfigKey<?> key, ...)` 和 `ConfigKey` 所指定的 id 也有作用的入口，用于取得模型的视应用对象。这个入口判断与内部注册的所有类型有关，读取结果取决于当前模型和 id，不会把同名但不同子树的配置无差别合并。类的“定义”提供字段名和类型约束，值来自模型装配；错误的 `id` 是地址问题，不是将它悄悄重定向到第一个同名类型以保平安。

### schema 怎样进入这份模型，而不是另有一套数据协议

文档 schema 的声明与模型层对照看更清晰。`Schema` 上 `getDocument(name)` 与 `getDocument()` 给出解析后的声明文档，`getSummaries()` 返回摘要声明的映射；应用模型和搜索集群持有派生出的结构。`DerivedConfiguration` 从声明算得 `getAttributeFields()` 与 `getIndexSchema()` 等降阶内容。再由这些模型值把倒排模式、属性列、摘要配置、排序参数或序列化形状输出到各自消费者配置里。这里派生的是词表、字段布局、检索方案，不是对具体文档算向量；不同目标拿到的配置由同一个应用模型动脉流向各棵生产者树。

这套组织把 `document` 声明、搜索集群模型和容器模型分开，但它们在一个 `VespaModel` 构建过程中彼此可见。核可按配置使用相同的字段类型，容器选择搜索器与查询处理器，文档处理组件承接独立配置。一旦 schema 的字段或张量维度改变，相关的派生数据和配置值的默认结构与校验都必须沿模型重算，单改某个外部接口参数值的 mapa 不能替代模型构建。此页不展开具体字段的编解规则，那些属于 schema 解析和派生配置的专题。

### 应用包装载不是配置模型自动落地的开关

`DeployState` 保存应用包和包含文件、部署属性等资料；`ConfigModelContext` 暴露读取操作，但 `readConfigModels` 的主要输入仍是传入的模型仓库、`services.xml` 根和生产配置楼梯。模型树建好之后，外部部署者需要配置定义、实例值、文件名或地址以及节点宿主分配来生成所需交付；节点上的配置代理再取自己的部分。本页只是读出模型场景下的一个实例，这不等同于向内容节点的磁盘增量写入，也不等于已经发出下一版集群状态。不先做完前置模型和消费者的准备，就谈论运行时参数变化是不成立的。

这里缺少模型时必须给报错的原因也与分层相关：如果某个服务的组件、索引或装载参数没有被模型装配出来，输出的值就会失去可追踪依据；即使生成器仍能吐出默认配置，那个缺失的声明也无法变成正确的运行形态。具体错误何时出现，要区分 builder 解析阶段、依赖排序、实例化与填充、仓库添加、初始化、配置准备或后续装载阶段，不能统称“配置验证失败”。

## 一次操作里数据怎么变

假设 `services.xml` 声明一个内容服务、配套的搜索和文档处理组件。入口先把根 `services` 下的 XML 声明转换成模型列表和装配器依赖图。对于要用的装配器，会在拓扑序中先为它找到可用父模型，然后实例化、调用 `doBuild`，最后把 serving 的模型登记。内容模型添加对应的内容集群、子生产者和持久存储形状，搜索模型为已注册类型创建搜索节点生产者并产生数据库设置；容器模型添加处理与检索组件。这里的对象会增长，但是每个值都是在构造时由前级数据算出，不是一个共享内存对象被多个线程同时原地修改。

随后读取一个具体配置：调用者传入配置类型的 Builder 或类，再传入该生产者的配置 id。配置查询从生产者树的对应地址取默认值，叠入配置消费者父链和用户覆写，构造实例。返回对象属于那次取出的定义和地址，不会自动开始监听文件。如果读的是某个 id 的查询设置，同一个构建结果里另一个 id 的查询设置是另一个实例。若另有用户覆写，选中同一个 id 才能看到它的叠加效果。还存在其他输出和节点准备步骤时，它们继续基于模型值算字节与配置分发，不同于把这次读取当成一次写入操作。

一次后续变更也如此：输入包或部署资料改变，要重新构建模型、处理新依赖、执行校验、生成配置以及相应部署；旧模型对象不会像高频 Java 缓存那样因为外部文件改了路径就自动覆盖每个字段。某个运行组件为自己的配置实例刷新，是由另一侧的管理与加载流程决定。将模型设计层和配置实例读取的传播方向画成回流箭头，会掩盖这两套生命周期的区别。询问“工厂已有新参数，但查询为什么还旧值”时，先问生成与部署有没有交付新实例，再问目标组件有没有使用它。

<figure class="wiki-viz" data-viz="vespa-f91-config-definition-routing" data-kind="graph-relate" data-title="名字、模型与配置值的分层追踪"></figure>

<figure class="wiki-viz" data-viz="vespa-f91-config-failure-fork" data-kind="flow-chart" data-title="模型树先能构建，才谈配置发布"></figure>

## 关键取舍

**构建前先判定版本与依赖，而不是在运行时容错猜型号。** 装配器以标签和版本获配，依赖图在生成具体模型前排序。应用能使用的组件集合和服务启动顺序受到控制，代价是系统不把一个无法理解的标签当成可以用新版本替代；若某服务元件只用旧写法，也必须在支持它的注册器中表达。

**让模型自行产出配置，面向消费者树定向读取。** 模型既持有类型信息，也持有当前应用推导的计算和父子关系，生产者可以根据地址给出整棵子树的不同参数。这样不同节点不共用同一个配置全量，但找不到位置或型号时不会擅自找备份。消费者配置与发布时网络侧寻址不是同一件事，这也是为什么 `ConfigModelContext` 同时需要 producer id 和父生产者。

**两层解析和验证能够产生详尽错误，但覆盖并非单一模块。** XML parser、模型图依赖排序、build 钩子、运行期取值与后续的导出准备分别在各自层次失败；并不是所有坏值在解析时一概被抓。比如一个声明语法正确但数值语义不可用的参数，可能要由具体模型计算或后来系统的验证拒绝。报告准确错误必须回到对应层，不能把 schema 语法与进程内可接受值混为一谈。

## 边界与常见误解

**“这是一套让配置模型实时热推给各节点的协议。”** 这里定义合法声明怎样成为模型树以及怎样按地址生成值。具体生成到磁盘、经配置服务发到目标或在节点上重新应用配置，属于另外的实现路径。构建成功不等于所有运行进程已换参数。

**“同一个根本原因的 XML 错误只可能出现在唯一阶段。”** 有未注册的标签会较早报错；已注册装配器读取合法标签后，它可能依赖另一个必须稍后建的组件。一个必须有序的依赖出错，与 `doBuild` 的可用性校验不是同一步。源码里的条目与早期分配准备也各自适用，把配置读取的错误的类查找当成应用包合法性结论。

**“schema 字段生成的配置和集群参数是在两条无关的道路上分别产生。”** schema 先被 `Schema` 与派生配置编译为字段布局、索引形状和排序等；集群模型用这些产品决定节点布置和配置生产。容器与核虽然各自读自己地址下的内容，它们在同一导出模型中使用同源的产品数据。它不是某个字段值逐条广播给各集群的模型。

**“配置模型仓库是运行期整套应用状态的数据源。”** 它是建模与部署准备的对象图，读出的是实例值；它包含节点角色的场景模型，但不代表此刻已经收到每台节点的实时在线报告。如需要表达节点上线或桶沉淀，应往下发状态、外部信息及维护检查里核实，不应在静态模型树里搜索一个运行锁。

## 源码落点

| 符号 | 文件 | 路径作用 |
|---|---|---|
| `ConfigModelRepo.readConfigModels` | `config-model/src/main/java/com/yahoo/config/model/ConfigModelRepo.java` | 按标签解析模型、整理依赖顺序、构建并登记 |
| `ConfigModelBuilder.build` | `config-model/src/main/java/com/yahoo/config/model/builder/xml/ConfigModelBuilder.java` | 实例工厂、doBuild 和上下文边界 |
| `ConfigModelRepo.doEarlyProvisioning` | `config-model/src/main/java/com/yahoo/config/model/ConfigModelRepo.java` | 模型构建前的可选宿主规格收集 |
| `ConfigModelContext` | `config-model/src/main/java/com/yahoo/config/model/ConfigModelContext.java` | 保存应用模型、父配置生产者、部署状态 |
| `VespaModel.populateConfigBuilder` | `config-model/src/main/java/com/yahoo/vespa/model/VespaModel.java` | 配置生产值层叠与用户覆写的入口 |
| `Schema` | `config-model/src/main/java/com/yahoo/schema/Schema.java` | 文档与摘要等声明结构的模型入口 |
| `DerivedConfiguration` | `config-model/src/main/java/com/yahoo/schema/derived/DerivedConfiguration.java` | 索引和属性字段等派生结果的访问入口 |

## 参考

- [Vespa 仓库](https://github.com/vespa-engine/vespa)：核对 `ConfigModelRepo`、`ConfigModelBuilder`、`ConfigModelContext`、`VespaModel`、`Schema`、`DerivedConfiguration`。
- [Vespa 文档](https://docs.vespa.ai/)：用于查部署与配置模型的服务层概念；本页只把源码路径作为机制依据。

## 与主核 / AI 的关系

主核需要由声明生成 catalog 元数据、派生索引或存储参数时，源码中目录表的顺序和创建期约束比“当前配置文件是什么”更接近这里的模型。parameters 或索引配置生成的字节可给多个组件复用，但读配置 id 拿到的是一份视图，不是所有组件共享的唯一可变状态。AI 应用若依靠 schema 自动产出 embedding、tensor 字段和 rerank 参数，要确认源头只有一个应用模型且把降生数据交接到实际引擎。产物可生成、目标已读、节点真正在服务是三件需要分别验证的事，不能因模式声明自洽就跳过后两项。
