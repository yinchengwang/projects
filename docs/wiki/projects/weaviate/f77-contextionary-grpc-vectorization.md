---
project: weaviate
feature: contextionary-grpc-vectorization
title: Contextionary 向量化：gRPC 服务、概念解释与词表边界
page_type: feature
schema_version: 2
refs:
  - path: modules/text2vec-contextionary/module.go
    symbols: [Name, ContextionaryModule, Init, initVectorizer, VectorizeObject, VectorizeBatch, VectorizeInput]
  - path: modules/text2vec-contextionary/client/contextionary.go
    symbols: [Client, NewClient, VectorForWord, MultiVectorForWord, VectorForCorpi, vectorFromProto, WaitForStartupAndValidateVersion]
  - path: modules/text2vec-contextionary/vectorizer/vectorizer.go
    symbols: [Vectorizer, Object, object, Corpi, Texts, camelCaseToLower, sourceFromInputElements]
  - path: modules/text2vec-contextionary/vectorizer/schema_config.go
    symbols: [ConfigValidator, Do, validateClassName, validatePropertyName, validateIndexState]
  - path: modules/text2vec-contextionary/config.go
    symbols: [ClassConfigDefaults, PropertyConfigDefaults, ValidateClass]
  - path: usecases/config/config_handler.go
    symbols: [Contextionary]
  - path: usecases/config/environment.go
    symbols: [FromEnv]
  - path: usecases/modules/vectorizer.go
    symbols: [UpdateVector, shouldVectorizeObject, vectorize]
  - path: usecases/objects/add.go
    symbols: [addObjectToConnectorAndSchema]
  - path: usecases/modules/modules.go
    symbols: [VectorFromInput, getModuleNameForTargetVector]
  - path: usecases/modules/modules_generic.go
    symbols: [vectorFromInput, vectorFromSearchParam]
  - path: usecases/modulecomponents/arguments/nearText/searcher.go
    symbols: [vectorFromNearTextParam]
  - path: usecases/modulecomponents/vectorizer/object_texts.go
    symbols: [ObjectVectorizer, Texts]
  - path: adapters/repos/db/shard_write_put.go
    symbols: [putOne, determineInsertStatus]
---

# Contextionary 向量化：gRPC 服务、概念解释与词表边界

## 先讲个场景

一个团队准备用 Contextionary 处理常见的产品标题和简介。数据经类配置选定 `text2vec-contextionary`，库按启用属性整理文本，向独立推理服务要一个浮点向量；返回时还可以带每种概念所占的权重与语料出现次数，供解释性附加字段使用。团队把它当成自己部署的语义组件，希望不用申请外部模型账号。可是源码将请求发到 Contextionary 地址，启动时等待这种服务并按版本要求检查；如果没有运行它，已启用自动向量化的新对象不会凭空得到向量。词表覆盖、概念加权与查询端用法，才是这种本地服务与普通外部嵌入接入的具体差异。

这个组件的地址和模型放在哪里需要分别检查。它可以运行在团队自己的容器网络中，使应用程序不必把请求发往某个供应商，但进程间的边界仍然存在；没有安装相应服务时，配置向量化器的对象需要先解决依赖，而非只因数据库二进制启动就取得向量。之后检索是否还会访问服务，也取决于用户是要找已有对象的近邻，还是要让服务为新的文字生成查询表示。

## 一句话职责

`ContextionaryModule` 将 class 配置、文本抽取和查询能力接到 gRPC 客户端；`Vectorizer` 把上下文文本或查询字符串提交给 `VectorForCorpi`；客户端把服务返回的浮点和解释来源转换回库内类型。这里“本地”指团队可自付独立服务、无需持有某个云模型 API 凭据的运行选择，不是指模型已内嵌到 Weaviate 进程或任何启用该模块的部署都能断网。上下文窗口的逐概念表示及预训练数据规模都不由这个客户端决定。

## 机制是什么

### 两个进程，而不是又一个同步嵌入函数

推进这类向量化时有三层：Weaviate 内的对象和索引，进程内的 Contextionary 适配与通信客户端，以及单独运行的 Contextionary 推理服务。`Init` 从 `Contextionary.URL` 取值、建立 gRPC 连接并调用 `WaitForStartupAndValidateVersion`；连接建立不等于服务已可正确推理，它还会等待服务版本。`VectorForCorpi` 向远端发文本，返回时把浮点列表和来源解释带回来。库随后像其他模块一样把向量写回对象。文本和查询向量穿过同一个设置的能力路径，但对象提取与查询操作可以是多个调用，不应把图例画成数据库内有独立 Contextionary 权重表。

### 配置本地服务仍要选择类与词表边界

`CONTEXTIONARY_URL` 环境变量会把地址填进 `Contextionary.URL`；`Contextionary` 只有这个向量地址字段，和模型类中的其他选择不同。类的 `vectorizeClassName`、属性 `vectorizePropertyName`、属性 `skip` 决定发送的材料，模型服务决定这些材料能怎样映射到概念空间。构建、启动和查询依赖各设边界：环境地址可指向独立容器，库数据是否落盘的决定又属别的组件；只有给类配了 `text2vec-contextionary` 且需要计算时才会使用这套模块。

这里的两个进程并不表示每请求都冷启动一个模型。通信客户端在初始化时建立，复用连接向服务发查询；远端才是理解文本、运行推理和返回向量的负责方。在线模型或规模大小并没有被这个客户端写死，实际精度、覆盖和容量需要在选中的服务与权重上验证。下文引用本仓库的调用和校验，远程实现内部如何解释一条概念组合，只能由实际服务及配置说明。

## 数据结构长什么样

`ContextionaryModule.remote` 的接口组合来自向量器、查询、元数据等能力，真正客户端 `Client` 包装 pb 的 `ContextionaryClient` 和日志器。`NewClient` 按给定地址初始化 gRPC 连接，并配置接收消息大小；它是通信设置，不是文本条数配额。`remoteClient` 还包括等待启动和校验版本的契约；`NewClient` 返回客户端，服务是否达到模块需要的版本由 Init 的等待调用验证，二者不要混作一个“拿到地址就有向量”的步骤。

由 `VectorForCorpi` 返回的 `vectorFromProto` 把 pb `Vector` 的每条 `Entries` 转成 Go `float32`；解释来源在 `source` 中。`Source` 每项有 `Concept`、`Weight`、`Occurrence`，后者在库内 `InterpretationSource` 中成为相应字段。解释信息可以有多个概念，不是每个文本恒定只占一个概念槽。向量长度和实际模型相关，代码没有把固定维度写成一个所有部署的常数，因此不能从 Go 函数返回类型得到诸如“一定是多少维”的承诺。若查询服务将全部输入判为无可用词汇，客户端会包装为 `ErrNoUsableWords`；对象向量器还处理这类错误，把提取出的文本和审查建议一起交回，而非把它当作成功空向量。

`ObjectVectorizer.Texts` 的 `corpi` 是文本片段集合；当前类设置决定哪些属性参与。对 Contextionary 对象调用，`object` 把这个集合交给 `VectorForCorpi`，请求中的 `[]string{corpi}` 表明单次服务调用传的是这一文本串，而非把每个来源字段分别发成独立嵌入再在用户侧拼数组。解释回执另放在 `models.AdditionalProperties` 的 `interpretation`，由 `VectorizeObject` 包装为 `Interpretation{Source: ...}`，对象主向量不携带解释权重。启用提取的类名和属性名与真实值可能一起进入输入；一个值为空但类名提供了可用词，和完全没发送任何可用文本，不是同一条件。

如果把一次生成看成数据流，读入的是对象属性及可选权重，模型调用决定哪个文本还有意义，返回的浮点向量按目标写回，返回的概念解释则进入附加项。这两块可以一起返回，也可以在只取向量的接口被忽略。客户端把 gRPC 返回的类型转成库里的模型类型，不把它们赋予额外的排序含义；权重出现次数和通用检索的距离、相似度尺度不在同一坐标系。保留这个区别，才能读懂图里「向量走索引、解释走附加」的分离。

## 怎么实现的

### 1. 初始化：验证远端协议，而不是仅 README 声明可用

`Init` 获取 `*state.State` 后建立客户端。`Initialize` 中的等待使用 `WaitForStartupAndValidateVersion`：在启动上下文中周期查询版本，单次操作有独立超时；连接失败会稍后重试，服务达到兼容版本才返回。服务不兼容有显式的版本错误分支；无法解释版本的操作在源码中有日志提示，不能把这句开发路径误读为每个不兼容部署都被拒绝。初始化还创建向量器、搜索与附加属性提供者。启动逻辑不是每次文本向量化都重查一遍版本，而是先建立可工作的依赖，过程和查询重试仍需各自的上下文与结果。

### 2. 类校验：开头或末尾的词不够，必须有目的地检查

`ConfigValidator.Do` 先处理类名，再查参与向量化的属性名。`validateClassName` 和 `validatePropertyName` 把驼峰名字拆开后查停用词与词汇是否存在；某个名称可以含有常用词、专有词与停用词，只要还有可用成分就能过，而整个都无可用成分或全部停用词会失败。被停用词覆盖面影响的校验是类、属性的名字层；它并不直接把每个对象正文判为合法或非法。属性名只在 `vectorize` 设置开启时才验证它。

`validateIndexState` 在类名不参与向量化时，要求至少一个未排除的文本或文本数组属性，避免整个类没有用于表达语义的输入。类名参与时它允许配置通过，但不表示每个对象文本都已知在词表中；运行时 `VectorForCorpi` 仍可能返回无可用词。`validateClassName` 也不代表服务接收所有字面词形；发送前还有大小写转换与具体对象内容的计算。名字校验与对象正文内容校验不在同一个调用阶段。

### 3. 从字段到语料：发送之前先筛选和加权

`modules/text2vec-contextionary/vectorizer.Vectorizer.Object` 从 `object.VectorWeights` 准备覆盖映射，把字段整理交给共享的 `ObjectVectorizer`。`ObjectVectorizer.Texts` 依据索引和名称配置抽取合法属性，`insertValue` 组装文本。若该类不向量化类名和属性名，只从正文取不出任何有语义的成分，服务调用就可能收到不足以表达该对象的内容。添加名称和引入停用词之后可能被过滤的规则不同，不能仅从输入的原始字符串长度判断结果。

对象路径经 `VectorForCorpi`，查询文本路径 `Texts` 经 `Corpi`，后者调用 `camelCaseToLower` 转换每个字符串中的驼峰部分，再向同一客户端请求。这个规范化是对模块文本输入的处理，不等于 HNSW 索引的归一化方式，也不证明返回的向量被同步单位化。查询由 Contextionary 的能力处理文本，服务返回向量后，库再把它用作同目标空间的检索输入。

### 4. 解释来源回传：权重和出现次数不用于替代相似度

`Object` 在向量调用完成后读取响应中的概念来源，组装成 `additional` 的 `interpretation` 字段；`sourceFromInputElements` 保留 `Concept`、`Occurrence` 和 `Weight`。这帮助知道某种上下文主要出现了哪些概念及其贡献；它不是 Ann 距离，不应当拿权重直接代替存入索引后的相似度。解释存在不意味着每个服务客户端都写入同样附加字段，需要走返回附加的接口。若只拿到向量的查询阶段，不必假设它在搜索请求里自动构造相同解释。

### 5. 同步远端请求，对象写入的前后顺序有明确定位

写入时由 `UpdateVector` 判断目标需计算或可复用，普通 `VectorizeObject` 路径在 `vectorize` 中调用。Contextionary 模块的 `VectorizeObject` 调当前向量器的 `Object`，向量成功后把它按原目标写回对象，后续再经 DB 和分片持久化。若服务断连、请求取消或无任何可用词，结果没有正常向量时该写路径会向上暴露错误；`shouldVectorizeObject` 如已有合适目标向量，或类选 `none`，并无需调用这一服务。运行失败并非重写存储导致，也不能由索引完整与否推断远端是否正在服务。

### 6. 批量的接口不同，模型调用行为并非每种都合并

Contextionary 的 `VectorizeBatch` 分配结果数组与错误映射，代码注释明确写顺序处理对象，对没跳过的项逐个调 `m.vectorizer.Object`。返回时错误按各对象位置归位，附加结果数组也可用于每项解释。外层 `Provider.batchUpdateVector` 仍可为不同目标调度调用、并对已有向量或未变化来源决定跳过，但单个 Contextionary 模块调用不会因为外层数组名就叫批量，就一定把全部文本在一个 gRPC 里送给服务。对象数组的报错和实际 RPC 个数是层次不同的量，也不能由批量方法固定声明某个吞吐。

### 7. 查询端：文字和移动操作共享模型，但输入语义各异

`Provider.VectorFromInput` 找类与目标的模块，在实现 `InputVectorizer` 时调用 Contextionary 的 `VectorizeInput`；后者用 `Texts` 封装一个查询文本并调用向量器的 `Texts`。近文本搜索注册 `VectorSearches`，`vectorFromSearchParam` 创建带类和目标、租户的配置；`vectorFromNearTextParam` 先算原始查询文本向量，再按需处理 `moveTo`、`moveAwayFrom`。移动值可另外调 `Texts` 或找已存对象的向量，再由 `CombineVectors` 处理组成后返回。一个近文本参数可能触发的调用多于一次，不能把它简单当成仅计算一句普通查询。

### 8. 已经保存的向量让远端成为写入前置条件，而不是读库必需门槛

向量器回传后，`addObjectToConnectorAndSchema` 把向量写回对象并交给存储，分片根据对象与向量状态决定是否更新文档和向量索引。之后已存向量可以参加类似查询的 ANN 近邻搜索。读路径是否需要 Contextionary 取决于该请求是否产生文本向量、近文本或解释性附加，而不是每次按 ID 取对象都调用远程模型。查询端的 `VectorFromInput` 或搜索参数转换若需要该服务而它不可达，就会失败；预先留在库里的对象向量不会让对句子生成新查询向量这一动作自动恢复。因此「不用云端」与「在本机闭合」必须按服务零件逐项核对。

### 9. 已有概念世界会体现在执行层的实际输入和返回

模型解释来源给的是 Concept，不是任意字符串的独立随机维度槽；文本和概念之间的关系由预训练与远程服务定义，库自己在写入时保存的是模型返回表示。高覆盖数据集可能更常收录所用词；不收录、不在服务词汇里、或只含无表达力词时，会被拒绝或丢失语义信息，并非“低覆盖”这个字面上的一个固定分数阈值。源码没有给出与召回率对应的一条通用曲线，本文把它作为部署观察的工具，不虚构自动量化。概念加权或移动也不能把空词表变成可用。

### 10. 工程上把两段运行与两类检查分开看

启动检查是版本与连通性；类定义校验是名字与有效来源；对象写入检查是本次文本和模型调用。三者不是重复做同一件事。内置存放的类配置与向量索引是数据面，独立模型服务是云外或同机外的执行依赖。升级远端模型版本、扩容或更换它的词表表示，都可能改变返回嵌入；客户端能够按协议调用，不代表旧向量空间自动兼容新模型。应用应先确认模型目标对应关系，再用后续流程决定重算、替换或维持同一个服务版本；不要把任意改配置当作无代价热切换。

## 一次操作里数据怎么变

先给一个新建集合选自动 Contextionary，启用标题等文本来源，运行一个服务。第一次导入 `title` 为「港湾夜航」的对象，客户端收到该对象的字段值，并准备一段输入文本；向量值为空，所以要请求推理。`VectorForCorpi` 沿着已建立的 gRPC 通道提交文字，服务先前验证过版本、现在可返回浮点询问结果。库内的 `vectorFromProto` 排列返回的浮点，对象解析将解释来源加入附加信息；主向量写回目标的 `Vector`。随后 `PutObject` 才使对象和向量经分片持久化，将来 ANN 搜索才能拿它们使用。中途模型没给可用词，这条导入就不产生正常完成的对象。

如果远端在同一机器或团队自管，出网边界可能就在内部；跨进程和版本等待仍存在。若远端远程不可达，需文本计算的对象不能因它曾成功建过类就自动从索引读出旧表示替代。再次读取一个已经稳定且不请求计算的对象，可以只取保存的结构，不必重新让服务算这篇文字。查询「靠岸流程」则需再产生一个查询向量，或由调用者用明确向量绕过文本生成；检索拿查询方向比较对象已存方向。若查询加 `moveTo`，同一请求又会新增对另一组值的向量化，所以模型调用数取决于请求，不是永远二选一。

若修改标签而不影响模型实际使用的属性，提供者的重算比较可能沿用旧向量，之后再到达存储；存储按新旧结构判断是否保留文档号等，避免不必要的索引维护。若改变正文的参与部分，可表现为重新请求服务、覆盖新向量、以及必要时更换索引中的旧位置。写失败与只更新元数据是不同序列：前者可能在请求模型阶段就停住，后者可能在数据库里完成但不变向量。最后，换为已有显式向量的 `none` 目标可以让调用方完全决定向量值；它属于不使用这条自动计算入口的操作，不可被说成没装模块就完全没有可写对象。

<figure class="wiki-viz" data-viz="f77-contextionary-corpus-grpc-graph" data-kind="graph-relate" data-title="语料经 gRPC 到概念解释：一条向量的返回路径"></figure>

<figure class="wiki-viz" data-viz="f77-contextionary-deployment-diff" data-kind="state-diff" data-title="Contextionary 独立服务与其它入口：数据位置和依赖对照"></figure>

<figure class="wiki-viz" data-viz="f77-contextionary-coverage-plot" data-kind="curve-plot" data-title="词表覆盖与近文本召回：机制示意，不是源码实测曲线"></figure>

## 关键取舍

采用独立 Contextionary 服务，团队不必把自己的正文一直发往某个云端供应商，也可以自行管理模型与运行环境，查询文本、对象解释和移动操作就能有共同的概念空间。代价是独立组件要随时可用，启动时等待服务版本、请求失败影响向量生产，以及要管理词表、概念表示与资源容量。服务地址不等于断网保证，是否在团队受控的范围、是否使用加密传输，是部署策略，不能由“进程不在同一台机器”或模块名字自行决定。查询和写入的文本在进入模型时包含的具体内容，也应按字段开关和附加请求来审查。

词表模型适合清楚、常见的文字概念，能通过解释性附加项说明可观察的概念权重与出现次数，支持一定的查询向量调整。但生僻内部代码、专有缩写、跨语言的词形、未纳入该服务的表达会降低或阻断表达；用业务词覆盖增进召回涉及模型与覆盖机制，而不是只提高 `limit` 或换一个 ANN 参数。源字段与名称抽取策略、替换服务后的兼容性也是精度的一部分。具体召回对比要在同一语料与同一目标模型下测，不能把语义模型和整个检索系统的误差合成一条由源码承诺的曲线。

## 边界与常见误解

- **Contextionary 是内置在 Weaviate 二进制里的离线模型吗？** 源码中是独立推理服务对 gRPC 的调用。`ContextionaryModule.Init` 从配置取 URL，等待服务版本，再发查询请求；没有加载权重表的本地实现。精确的模型外呼边界可能存在于自己的内网，但“永远不依赖独立服务”不成立。
- **换成本地服务就能忽略可用性？** 不能。启动等待、请求错误、无可用词的服务响应仍要处理。已有对象的向量可在无需生成新查询向量时用于检索，查询端若再要文本向量或解释仍会访问对应能力。不要把这与整个数据库是否可离线混谈。
- **只要配置通过就能给所有生僻文本相似结果吗？** `validateClassName`、`validatePropertyName` 检查的是名字；`validateIndexState` 检查有合格文本来源，但对象正文词表覆盖与实际调用仍在处理时发生。成功类定义不等于任何对象都成功。
- **解释中的权重就是向量长度或 ANN 分数吗？** 不是；这些是模型来源元数据，检索按产生的主向量和目标索引距离规则进行。批量数组、查询的可移动概念及组合向量亦需按对应接口读，不能凭图上的单条线推导它们共用唯一服务调用或共享缓存。

## 源码落点

[Contextionary 模块](https://github.com/weaviate/weaviate/blob/main/modules/text2vec-contextionary/module.go) 定义初始化及对象/批/查询适配，[客户端](https://github.com/weaviate/weaviate/blob/main/modules/text2vec-contextionary/client/contextionary.go) 做 gRPC、解释来源解码和版本等待，[向量器](https://github.com/weaviate/weaviate/blob/main/modules/text2vec-contextionary/vectorizer/vectorizer.go) 做对象组料与查询转调。[类配置校验](https://github.com/weaviate/weaviate/blob/main/modules/text2vec-contextionary/vectorizer/schema_config.go) 与 [类默认设置](https://github.com/weaviate/weaviate/blob/main/modules/text2vec-contextionary/config.go) 处理名字、启用属性和索引策略。请求何时占用这个模型，回到 [通用向量提供者](https://github.com/weaviate/weaviate/blob/main/usecases/modules/vectorizer.go)、[类目标路由](https://github.com/weaviate/weaviate/blob/main/usecases/modules/modules.go#L1035-L1068) 以及 [近文本参数](https://github.com/weaviate/weaviate/blob/main/usecases/modulecomponents/arguments/nearText/searcher.go#L56-L97)。

## 参考

- [Weaviate 模块源码](https://github.com/weaviate/weaviate/tree/main/modules/text2vec-contextionary)；[客户端实现](https://github.com/weaviate/weaviate/blob/main/modules/text2vec-contextionary/client/contextionary.go#L35-L55)。
- [配置环境变量](https://github.com/weaviate/weaviate/blob/main/usecases/config/environment.go#L763-L769)；[配置结构](https://github.com/weaviate/weaviate/blob/main/usecases/config/config_handler.go#L1103-L1105)。
- 此页比较本地服务和其它接入方式的可核验属性；概念覆盖曲线为示意，并不提供实测召回率，也不指定外部模型精度排名。

教程选择先确认模式：团队内可管理的独立服务是这套适配的前提，不是执行一次「离线开关」；先按字段配置确认文字进入了模型，再按目标向量与索引行为解释结果。远程服务的升级、网络中断和真实评估应由部署方负责，本页的曲线仅用来提示为何应看词表覆盖，不代替召回基准。

## 与主核 / AI 的关系

Contextionary 在库中提供一种共享概念表示的 `text2vec` 能力，把预训练模型的向量运算放到团队管理的独立服务后面，再把结果持久化到对象和向量索引。主核可以选择使用它，或在类上改用手给向量、其它目标模型与结构化过滤。解释信息供调试与分类等周边功能使用；检索相似、权重解释和模型外部现实世界覆盖是三个问题。要让系统在断网或模型变化时仍稳定，必须把目标向量空间、查询依赖与持久对象分开治理。
