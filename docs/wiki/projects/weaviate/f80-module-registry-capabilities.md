---
project: weaviate
feature: module-registry-capabilities
title: 模块注册表：名称索引、能力判定与配置校验
page_type: feature
schema_version: 2
refs:
  - path: usecases/modules/modules.go
    symbols: [Provider, NewProvider, Register, GetByName, GetAll, GetAllExclude, Init, validate, validateModules, shouldIncludeClassArgument, Close, HasModule]
  - path: entities/modulecapabilities/config.go
    symbols: [ClassConfigurator, MigrateProperties, MutableSettings]
  - path: entities/modulecapabilities/module.go
    symbols: [Module, ModuleType, Text2TextGenerative, Text2TextReranker, ModuleDependency, ModuleExtension]
  - path: entities/modulecapabilities/generative.go
    symbols: [GenerativeProperty, AdditionalGenerativeProperties]
  - path: usecases/modules/module_config_init_and_validate.go
    symbols: [SetClassDefaults, ValidateClass, validateClassesModuleConfig, validateClassesModuleConfigNoneVectorizers, validateClassModuleConfig, ValidateModuleConfig]
  - path: usecases/modules/module_config.go
    symbols: [ClassBasedModuleConfig, Class, ClassByModuleName, getModuleConfig, Property, PropertiesDataTypes]
  - path: adapters/handlers/rest/configure_api.go
    symbols: [MakeAppState, registerModules]
  - path: modules/generative-ollama/config/class_settings.go
    symbols: [classSettings, DefaultApiEndpoint, DefaultModel, Validate, ApiEndpoint, Model]
  - path: modules/generative-cohere/config/class_settings.go
    symbols: [classSettings, DefaultBaseURL, DefaultCohereModel, Validate]
  - path: modules/generative-deepseek/module.go
    symbols: [Name, Init, Type, AdditionalGenerativeProperties]
  - path: modules/text2vec-weaviate/module.go
    symbols: [Name, Type]
---

# 模块注册表：名称索引、能力判定与配置校验

## 先讲个场景

团队要在同一个 Weaviate 进程里配置文本嵌入、生成式回答和重排器。三者的名称都可能出现在类文档里，但它们并不提供相同的处理方法：嵌入器产出向量，生成器消费文本、返回回答，重排器为既有条目算分并改变顺序。启动者希望按模块开关决定装入谁，类配置再选择具体模型和参数。对新类来说，若写了未启用的模块名、缺少可读的供应方配置，或在同一个向量槽中声明多个实现，都应在配置进入索引前说清楚。另一方面，服务成功启动并不证明每份类文档、每一条网络请求都通过了所有检查，不同阶段验的是什么需要逐一分辨。

下面把 `Provider` 当作进程里的登记表和行为适配入口：先看名字怎样登记、类别怎样判定；再看它如何把类文档变成模块可读取的配置、怎样决定哪些类可以拿到某个能力；最后看失败在哪一层停下，以及哪些失败只会让某支能力缺席而非整个进程不可启动。

## 一句话职责

`Provider` 保存按 `Name()` 建立的模块映射，可登记别名、调用启动钩子、列出并选择能力函数，并在类 schema 路径把具体类配置交给 `ClassConfigurator`。它不生产嵌入、不执行重排、不负责调用生成模型；这些由已登记的模块完成。这里的“注册表”不是模型仓库或插件许可证系统，而是本仓库内对象发现和能力编排的运行时结构。

## 机制是什么

### 模块先装入索引，再谈能力

`registerModules` 创建新的 `Provider`。它把向量化、生成、重排的可选名称列表与 `EnableModules` 等启动开关相交后，才调用相应模块的 `Register`。`EnableApiBasedModules` 的名单接入方式在源码中也可见，但最终仍以实际注册的模块为准；应依据目标部署的开关核实，不是所有编译进仓库的模块都自动可调用。没有注册的模块不会从 `GetByName` 拿到实例，某类的 schema 也不会因为 Go 包里有该实现而拥有其处理函数。

`Provider.Register` 写入 `registered[mod.Name()]`；如果模块实现 `ModuleHasAltNames`，还把每个 `AltNames()` 写入 `altNames` 映射并在 `GetByName` 解析回正规模块实例。`HasModule` 将文字 `none` 视为可用，表示该名称合法地表示不配置向量化，而不是另有一个空模块被初始化。`GetAll` 只是登记表的值集合，并没有对实例排序；代码在需要确定结果的地方另行排序，避免把 Go map 的遍历顺序当保证。

### 标记类型决定请求从哪里找到能力

模块至少实现基础 `Module`，而附加能力按接口断言发现。例如：生成模块除提供 `Init`、类型等基础行为，还实现 `AdditionalGenerativeProperties` 发布专门的供应方客户端与请求字段；文本重排模块以 `Text2TextReranker` 类型结合 `AdditionalProperties` 发布附加回调；文本向量模块用相应类型并把向量能力接入写入。类型标签帮助过滤，但某个类型的实例不保证每个可选功能都支持：比如重排器不能被当成“所有模型都能生成”，一个生成客户端也不能凭声明就是文本嵌入器。`Provider.IsGenerative` 和 `Provider.IsReranker` 查询注册对象后判定其 `Type()`，未知名称返回否，并不是网络探测。

类能否从这种能力获益还取决于适用范围。对非向量类模块，`shouldIncludeClassArgument` 看类 `ModuleConfig` 是否有该模块或别名；若完全没有，文本问答、生成等类别在“当前类型仅启用一个模块”的源码回退规则中仍可能成为适用方。因此“类上没写模型键”与“服务没启用该模块”不同：前者可能由默认提供方补上，后者需要先有已登记的模块。新式向量配置在 `VectorConfig` 的命名槽中指定向量化器，读取既有能力时不应只看旧式 `class.ModuleConfig`。

### 启动钩并不是一条任意依赖图

`Provider.Init` 对全部模块调用 `Init(ctx, params)`，随后对有 `ModuleExtension` 接口的模块做 `InitExtension`；再对有 `ModuleDependency` 接口的模块传除自身之外的对等实例做 `InitDependency`。最后 `validate` 检查多个模块暴露的搜索参数及附加属性是否撞上 Weaviate 内部名称。某一阶段返回错误会中止并包上模块名称或阶段文字；函数本身没有按模块依赖拓扑排序，也不保证另一支模块初始化先完成。一个模块若要在通用初始化中可靠使用别的模块，应看其专属钩和依赖上下文实际提供的保证，不能想象注册表自动构造拓扑排序。

`validate` 扫描 `GraphQLArguments` 中可抽取的参数名，以及 `AdditionalProperties` 的 GraphQL、REST 名称，对冲突记录模块名。附加扩展或检索参数共用名字时若撞内部保留项会报错；而多个外部模块给同一个外部名称提供处理函数，并不都由这一步直接拒绝。后续调用还要经过适用类过滤和选择顺序。参数名与名字冲突并不等价于“每个查询都能并存全部模块”。`Provider.Close` 遍历支持 `ModuleWithClose` 的实例，遇错立即返回；初始化成功仍不代表依赖网络此刻已经可用。

### “空配置”在不同模块中各有含义

`ClassBasedModuleConfig` 将具体类、模块名、租户、目标向量槽与全局配置合成只读视图，传给接受 `ClassConfigurator` 的模块。新式命名向量有目标槽时，`ClassByModuleName` 经 `getModuleConfig` 取该 `VectorConfig` 槽中的 `Vectorizer`；否则取 `class.ModuleConfig`。它再按实际模块键取子映射，如果查不到或解析出来不是映射，给一个空映射。这个不报错的行为主要让模块的读取工具用默认值，**不能把得到空映射当作配置通过**。非空类名但配置断链、类型不对时，后续校验或调用才可能失败。

生成模块 `generative-ollama` 的 `classSettings` 通过 `ClassConfig` 读取参数。套件中的 `ApiEndpoint` 读 `apiEndpoint` 默认 `http://localhost:11434`，`Model` 读 `model` 默认 `llama3`；其配置类 `Validate` 拒掉空端点、空模型，并在 `ClassConfig` 本身为空时报 `empty config`。`generative-cohere` 同样能读取模型参数，但默认 `BaseURL` 指向 Cohere、默认模型是它自己的，不能因为通用结构相似，就把本地默认覆盖到对方。缺参默认值是按适配器实现的，通用集合不会替你填所有供应商的密钥、模型和端点。某些远程模块确实能在初始化时先持有客户端，再通过请求头等路径取认证；因此缺凭据也不必然意味着初始化失败，必须看选择的模块。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="weaviate-module-registry-graph" data-kind="graph-relate" data-title="注册表持有模块，类配置按名称与能力取用"></figure>

| 结构 | 字段或节点 | 作用与限制 |
| --- | --- | --- |
| 进程内登记 | `Provider.registered map[string]modulecapabilities.Module` | 键是模块名，值是模块接口，若重名则以后写入者覆盖；注册的是行为对象，不是每个对象的实例副本。 |
| 别名入口 | `Provider.altNames map[string]string` | 别名到正规模块名；别名命中的查询仍指向原注册实例。是否支持别名由模块声明。 |
| 类配置视图 | `ClassBasedModuleConfig` | 关联 `class *models.Class`、`moduleName`、`tenant`、`targetVector`、`cfg *config.Config`；不替供应商执行业务推理。 |
| 接口声明 | `GenerativeProperty` | 客户端 `GenerativeClient` 与可选请求/响应/参数抽取函数；由生成模块发布能力映射名。 |
| 能力目录 | 按接口聚成的附加属性或参数表 | `Provider` 根据模块相关实现与类归属寻找函数，不把编译后的包名或类文档中任意字符串当成可执行能力。 |
| 结构校验入口 | `ClassConfigurator` | 可接受类与 `ClassConfig` 的模块实现 `ValidateClass`；返回失效参数的种类和字段由各模块自己决定。 |

适配器客户端或本地模型对象可能由基础模块在 `Init` 建立；而某个类对应的设置、租户和目标向量槽通过配置包装传入执行路径。这种分工让同一个模块实例能服务多个类，不表示不同类共用生成的回答或重排分数。局部写入对象和类级设置是两层；把字段直接塞进一个注册表，不能自动产生正确的运行时上下文。

`registerModules` 随后还会给 `ModuleExtension` 与 `ModuleDependency` 分配执行机会；这些接口分别有独立方法名，只对上对应钩子。这种编排不是自动的拓扑依赖图：`Init` 对全部模块处理完后再开展下一轮，某一模块的错误会中止，所以跨模块使用要遵循源码所给顺序，而不是假想按注册先后逐支完成。

`ClassConfigurator` 投入使用的上下文也有限定。它声明 `ClassConfigDefaults`、`PropertyConfigDefaults` 与 `ValidateClass` 三个方法，使用前提是模块为某集合提供对应配置；默认与类型检查都须避免越过配置边界。`MutableSettings` 是另一个可选接口，允许模块决定已有集合的设置能否改变；在集群应用时比较的是本模块设置，不等于长得一样的值跨所有模块都安全。模块存在不代表它一定接受将名称或模型从一种已经运行的已有配置随意改掉，后续检查还需按变更规则进行。

日志与失败文案是调试线索，不是另一份 schema。`ValidateModuleConfig` 因模块检查报错而包上 `module '%s'`；初始化错误包上 `init module` 或某个生命周期阶段。看到 `init` 不能总断言是类设置出错，看到 `module` 也不等于必然有外部请求返回非 200。类自带的状态与模型应答在另一阶段发生，要把命名、配置、计算三件事分开记录，才能定位出错的一方。

## 怎么实现的

### 启动的名字集合不是整个目录

`MakeAppState` 在服务初始化期间调用 `registerModules`，后者建立 `Provider`。`EnableModules` 由逗号列表转成名称集合，重复条目只给同一键赋值；默认模块/API 类模块还有自己的启用开关，最终各个 `if _, ok := enabledModules[...]` 决定调用具体构造函数。仓库里的配置字段和构造组件并不保证部署一定加载它们，可用模块以实际运行进程的启用名单为准。

若某个类引用了没注册的名字，在类配置校验里按名字查不到对象，就可能返回 `doesn't exist` 这类错误；对提供者查询返回 `nil` 使某类能力缺席或参数被拒，具体结果取决于是否走了校验。这和“加载到进程但缺 API 密钥”不是同一种问题。密钥可以来自主机环境，也可以由服务在请求上下文带入；例如 OpenAI 生成适配器读取服务凭据并构建客户端，这只支持接入的结构，不证明每条请求都绕过验证。

### 配置读取与失败被模块定向

`ClassConfigurator` 接口在通用校验里被断言，有接口才调用专属逻辑。缺了接口的模块可能不需要类文件参数，例如某种内置流程并不需要每个类声明模型，而不是因为其实现没有注册。对实现了接口的对象，`ValidateModuleConfig` 构建 `ClassBasedModuleConfig`，调用模块的 `ValidateClass`，在返回错误时加 `module` 名包装。

Ollama 这个被外部服务供给的例子，空字符串能绕过缺项默认值的回退而触发 `apiEndpoint cannot be empty` 或 `model cannot be empty`；`cfg == nil` 则直接 `empty config`。本地端点有默认地址、模型有默认名称，但这两个值只描述连接目标与默认选择，并不让模型从数据库旁凭空出现。有的模块则会忽略某项参数缺省或设默认，有的通过认证步骤延迟到推理时；不能把 `ValidateClass` 的存在等同于“所有供应商启动时都做完整凭据和连通性检查”。`ValidateClass` 与 `Validate` 两个名字不在同一层：前者接整个类，后者属于该适配器的参数视图；应说明实际调用哪个签名。

### 失败停在最先给出确定答案的层

Ollama 的 `Validate` 在 `cfg == nil` 时明确返回 `empty config`；有配置但字符串被置空时，端点或模型检查失败。本地端点有默认地址、模型有默认名称，但这两个值只描述连接目标与默认选择，并不让模型从数据库旁凭空出现。配置类 `classSettings.Validate` 只做它的参数与结构检查，未声明对所有主机或路径做在线连通测试；`generative-cohere` 也先检查配置是否为空及 `ValidateBaseURL`，不意味着启动检查那一刻已经用模型完成一次推理。`ValidateClass` 与这个设置层的 `Validate` 也不在同一个接口，前者接收整个类，后者是模块配置视角的检查。

这些检查对后续错误诊断有直接作用。若获得空映射后模块退回默认模型，使用是否成功取决于适配器是否有可用默认设置和真实调用设置；某默认端点不可达，通常要在实际联系服务时才得到连接错误。若用户显式设置成无人服务或过短超时，注册表不会替换其配置成另一个厂商。对于通过外部请求头携带 API key 的客户端，启动可用不等于调用者均已认证；缺少凭据还可能被留在请求处理路径中发现，不能认为已因“注册了模块”就替请求授权。

### 向量入口与挂接类模块是两条检查线

旧式类没有 `VectorConfig` 时，`ValidateClass` 跳过 `vectorizer == none` 的直接向量配置检查；后者的默认回退校验为 `validateClassesModuleConfig`，核对类级 `ModuleConfig` 中的每个模块名字，再找出同时配置的向量器。若模块未注册，校验会在 `validateClassModuleConfig` 调用 `GetByName` 后的接口检查处失败；它不会凭空为未知模块创建功能函数。如果实际模块类型属于多向量器并在旧结构混用，会要求使用命名向量槽配置。多个向量的一个集合并不自动报错，错误在于多个向量器在同一旧式配置里而非相应的独立槽位。

新式类遍历 `VectorConfig`：验证槽名长度与 GraphQL 合法字符，向量器对象必须只有一个厂商键，若键不是 `none`，先用 `GetByName` 取模块，再按目标向量名调用校验或初始化默认值。随后 `validateClassesModuleConfigNoneVectorizers` 处理类上的其他非向量模块，如生成和重排。同名类找不到时，不同入口给出的错误句子可能不同，但共同点是此进程没有对应的注册对象。还要区分“构建时的旧配置”与“本次校验看到的槽”，不要拿一个分支的空默认值套到另一个分支。

### 类型可识别，不等于能力无条件可用

`shouldIncludeClassArgument` 为向量化器检查 `VectorConfig` 槽中是否含该模块名或别名，老式向量类也检查名称对应；对于其他模块检查 `ModuleConfig`。这两条路径的差别决定了为什么同一个生成器在新式多向量集合仍可配置，向量槽却不应因为类配置里有它的名称就自动当成生成类型使用。

`validate` 除了发现对内部名称的占用，还在同名属性由多个模块提供或某个 `Text2ManyVec` 类型存在时设置进程 `hasMultipleVectorizers` 标记。源码在启动末就此告警并禁用部分跨类探索或 REST 列表的通用模块参数；它是兼容性降级信号，表示多处适配并存时需要更具体的目标，不是“不允许配置多向量类”。而普通调用会用目标槽、真实类和请求自己选能力，不取一个注册表全局常量作为模型答案。

### 参数、默认值和有效配置不是三份独立事实

`SetClassDefaults` 在将类交给校验前，对具备配置能力的模块写入 `ClassConfigDefaults()`；`setPerClassConfigDefaults` 仅补未出现的键。`SetSinglePropertyDefaults` 是属性添加时对应入口。运行时渲染取同一个 `ClassBasedModuleConfig` 的命名模块子映射，`PropertiesDataTypes` 则直接扫类属性并生成字段类型视图。调用方向的“填默认”与“读值、检查类型”分别有职责；默认可能隐藏在模块解析中，随后是默认写入类文档，不能假定每个缺失参数都写回。

`ClassByModuleName` 没找到就以空映射让读取方采用自己的默认值。但 `ClassBasedModuleConfig` 也包含租户与目标槽，一个同名字段在不同配置对象里不自动等同；检查当前槽的 `Property` 路径或模块专属设置时，源处输入错位会得到默认或拒绝，而不一定出现 Go 类型错误。修改默认值或配置格式的能力仍由具体模块仲裁，因此积木式的“分类矩阵”不能支持没有实现过的填写约束。

### 退场、重名和路径一致性

`Close` 只要求支持关闭的模块释放资源，一次初始化≠永久常驻。向同一个正规名多次 `Register` 的写者是主写者覆盖地图，可观察到旧值被替换；源码没有提供在这里累计所有实例的回滚表。多支能力提供同名附加函数才在后面的 Provider 排序选择规则中得出谁被调用，不能因为 `GetAll` 切片想当然选择第一个。该层的 `Provider` 由注入回调供查询、对象和 schema 路径用；它不负责整个集群重启或迁移，也不规定模型厂商是否可复制到另一租户。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="weaviate-module-registry-validation-flow" data-kind="flow-chart" data-title="模块启动与类配置校验是两个检查点"></figure>

设想创建“维护手册”类，请求选一个文本向量器，同时声明一个生成模块。第一轮类校验采用的是空 `ClassBasedModuleConfig`：其中的类关联缺失，实际模块读取不到供应商设置；模板对 nil 配置报错的路径就会被拦下。这是**缺少可用适配器上下文**，不是模型返回了错误文本。

1. **准备已在进程中的能力。** 启动者选定启用名单，`registerModules` 构造 `Provider` 并注册选中的对象，基础 `Init` 构建适配器所需客户端。`Provider` 中按正规名存一项，按需另存别名。随后初始化扩展及依赖，并查命名冲突。这里可能已有启动错误；一个模块启动成功并不证明下一请求任意字符串都合法。
2. **构造类视图再验。** 为这个新类填充模块缺省值之后，`ValidateClass` 分别看命中向量槽或普通模块配置。传入 `ClassConfigurator` 的是带这个类 ID/名称和槽位置的对象包装；生成模块可在自己逻辑里读取该类自己的模型设置。若某模块没有配置接口，注册表不会凭空生成它的缺省参数。
3. **登记后参与能力发现。** 后续调用先看对象有无模块及它适用于这个类，再向类供给当前视图，从而供向量查询取向量器、非向量附带步骤取重排/生成。包装的字段仅改变本次配置视图，不自动把新模型参数保存为对象属性；查询的命中切片依旧由检索层给出。
4. **不被同名冲掉，也不误收失败。** 返回字典若两个模块同样声明外部附加名，最终用已定义的排序选择其一；普通提供方验证仅对内部名字的直接碰撞报错。类配置校验或初始化失败需被调用层看到，不能吞掉错误后继续使用空配置；若成功，进程可以开始正常编排，但仍不承诺远端模型每次请求可用。

## 关键取舍

- **集中登记换来发现能力，不承诺依赖顺序。** 统一按名查、统一生命周期入口，便于模块与查询侧解耦；但 `Init` 先处理全部模块，再走扩展和依赖钩、能力名冲突检查。能力是否有用还受模块类型和类设置约束。
- **通用包装不吞掉适配器自己的规则。** 读参数采用空映射、默认值可避免查询大量类型判断；是否能执行仍交给各实现验证。代价是缺值或类型错误可能延后到实际调用，不能把注册对象存在理解成所有配置已验证。
- **同时装多种能力提高选择空间。** 多向量槽、多个模型生成与重排可能共存，而公共参数发现和跨类探索只会有时减少支持；选择必须明确。用名字稳定化能解决无序 map 的波动，不会自动采取两家模型的平均值。

## 边界与常见误解

**纠偏清单的“启动可拦截”。** 清单写“启用模块缺配置在启动期就拦下”。这里要按层区分：`registerModules` 与 `Provider.Init` 实际构建对象，基础 `Init` 失败会中止；类级 `ValidateClass` 使用 `ClassConfigurator` 并读取 `ClassBasedModuleConfig`，能拒特定模型/参数组合，通常是 schema 编辑时的校验。因此不能宣称每个因默认值缺失或不支持而被拒的类设置，都在进程启动那一刻检查；也并非所有接口都真的在启动期请求远端。以 [Provider.Init](<../../../D:/opensource-repos/vector/weaviate/usecases/modules/modules.go>)与 [ValidateClass](<../../../D:/opensource-repos/vector/weaviate/usecases/modules/module_config_init_and_validate.go>)分别核对。

**启用了服务里的模块，不代表没有这个类时没注册住。** 启动后 `registered` 按模块名集中，查询类能力又会按配置和类型找它。启用的模型可以服务零个类；给了模型名而没启用对应模块也会失败。字节级“模块不存在”和“参数需要认证”通常来自不同检查层，诊断不要只盯着模型名。

**`HasModule("none")` 并不表示存在一个处理函数。** `none` 有特意允许的特殊语义。通过它不代表能从 `GetAll` 看见用于计算的实例；不要把它当作实际能力提供者。它还会按入口跳过部分配置，而不保证类在所有路径上都不做嵌入或重排。

**名字覆盖是选择问题，不是自动锁死冲突。** 同名注册表条目会使用最新写值；两个不同模块提供同名外部附加能力，在后续分发排序中选一个。真正启动检查针对与内部的名称碰撞，不能单靠报错文案推断所有外部重名都会拒绝。应该避免依靠未写明的选型结果承载业务。

**配置视图和全局设置不混在一起。** `ClassBasedModuleConfig` 打包的是元数据，不会把模型密钥等敏感设置渲染成每条结果的属性，也不代替服务器 `Config` 进行读取。调试输出或连接参数超出了本页注意力范围；授权和请求带入仍需在处理链中落实。

## 源码落点

- [登记表与能力调度](<../../../D:/opensource-repos/vector/weaviate/usecases/modules/modules.go>)：`NewProvider`、`Register`、`GetByName`、`Init`、`validate`、`shouldIncludeClassArgument`；[通用配置复用](<../../../D:/opensource-repos/vector/weaviate/usecases/modules/module_config.go>)：`ClassBasedModuleConfig` 的各视图。
- [启动加载与选项](<../../../D:/opensource-repos/vector/weaviate/adapters/handlers/rest/configure_api.go>)：`registerModules`；[配置校验](<../../../D:/opensource-repos/vector/weaviate/usecases/modules/module_config_init_and_validate.go>)：`ValidateClass`、`ValidateModuleConfig`、`validateClassesModuleConfig`。
- [模块公共接口](<../../../D:/opensource-repos/vector/weaviate/entities/modulecapabilities/module.go>)和 [生成能力注册结构](<../../../D:/opensource-repos/vector/weaviate/entities/modulecapabilities/generative.go>)：类型和扩展点；[类配置能力](<../../../D:/opensource-repos/vector/weaviate/entities/modulecapabilities/config.go>)：默认值、字段迁移、可变设置和校验接口。
- [生成模块设置示例](<../../../D:/opensource-repos/vector/weaviate/modules/generative-ollama/config/class_settings.go>)与 [Cohere 设置示例](<../../../D:/opensource-repos/vector/weaviate/modules/generative-cohere/config/class_settings.go>)：分别检查参数默认和验证落点。

## 参考

<figure class="wiki-viz" data-viz="weaviate-module-registry-capability-grid" data-kind="matrix-grid" data-title="模块类型标签、可声明能力与类配置入口"></figure>

- [全部内置模块目录](https://github.com/weaviate/weaviate/tree/main/modules)：其中的类别是源码部署入口，不是所有模块构成同一算法的清单。
- [模块自身初始化与生成属性](https://github.com/weaviate/weaviate/blob/main/modules/generative-deepseek/module.go)；[重排模块适配](https://github.com/weaviate/weaviate/blob/main/usecases/modulecomponents/additional/rank/rank.go)：说明以后者能力签名接入谁可选函数。
- [通用类配置校验用例](https://github.com/weaviate/weaviate/blob/main/usecases/modules/module_config_init_and_validate_test.go)、[扩展依赖接口定义](https://github.com/weaviate/weaviate/blob/main/entities/modulecapabilities/module.go)可与正文对照；本页不将单元测试当作真实部署端到端验证。

## 与主核 / AI 的关系

主核保存向量和对象，并可将查询、存储与分组流程与多个模型供给模块结合。注册表最主要的贡献是把“这个方法由哪一个厂商实现”和“业务代码想调用哪类能力”隔开，让模型更换主要体现在启用名单、类设置与实现模块，而非每个调用位置。类型、接口与配置视图都不等于模型本身；使用注册的模型服务仍要管理权限、请求范围、失败重试和模型版本。为一次操作选择生成器或重排器，并不改动存储层的索引格式，也不使某个模块的语义判断变成对数据库事实的自动证成。


