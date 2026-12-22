---
project: weaviate
feature: text2vec-external-vectorization
title: text2vec 外部向量模块：写入、查询与复用边界
page_type: feature
schema_version: 2
refs:
  - path: modules/text2vec-openai/module.go
    symbols: [Name, OpenAIModule, initVectorizer, VectorizeObject, VectorizeBatch, VectorizeInput]
  - path: usecases/modulecomponents/text2vecbase/batch_vectorizer.go
    symbols: [BatchVectorizer, New, Object, ObjectBatch]
  - path: usecases/modulecomponents/batch/tokenization.go
    symbols: [EncoderCache, NewEncoderCache]
  - path: usecases/modulecomponents/clients/openai/openai.go
    symbols: [Client, Vectorize, getEmbeddingsRequest, getApiKeyHeaderAndValue]
  - path: usecases/modules/vectorizer.go
    symbols: [ValidateVectorizer, UpdateVector, BatchUpdateVector, batchUpdateVector, vectorize, getModuleConfigs, getModule, shouldVectorizeObject]
  - path: usecases/modules/compare.go
    symbols: [reVectorize, reVectorizeEmbeddings, renderSourceValue]
  - path: usecases/objects/add.go
    symbols: [addObjectToConnectorAndSchema]
  - path: usecases/objects/batch_add.go
    symbols: [validateAndGetVector]
  - path: usecases/modules/modules.go
    symbols: [VectorFromInput]
  - path: usecases/modules/modules_generic.go
    symbols: [vectorFromSearchParam, vectorFromInput]
  - path: usecases/modulecomponents/arguments/nearText/searcher.go
    symbols: [VectorSearches, vectorFromNearTextParam]
  - path: usecases/objects/get.go
    symbols: [GetObject]
  - path: adapters/repos/db/crud.go
    symbols: [PutObject]
  - path: adapters/repos/db/shard_write_put.go
    symbols: [putOne, putObjectLSM, determineInsertStatus]
---

# text2vec 外部向量模块：写入、查询与复用边界

## 先讲个场景

运维准备让文章库自动把标题和正文变成向量。他们启用了带 `text2vec` 能力的模块，为集合声明模型并提供地址、凭据；应用只提交文本。库在写入时把对象所需的内容变成向量，查询时把本次搜索输入变成另一个向量，近邻检索拿它去比对已存对象，而不是重新给整库算一遍。服务可能同时在数百条批量导入中反复调用模型，输入变大、限流、超时与部分失败就会成为主要的代价；手工传向量的旧应用与之不同，没必要因为存在向量功能就让每次写入都出网。运维还要验证模型地址和版本，不能把进程能启动误认为文本已经能正确计算向量。理解这条链路的关键，是把文本来源、模型调用、入库和以后复用分开，并观察实际请求次数和对象上保存的向量是否对应。

## 一句话职责

`text2vec` 模块端提供把对象文本或查询文本变成嵌入向量的能力，由 `usecases/modules` 的 `Provider` 协调配置、跳过、重算与写回对象。模型适配器可以是 HTTP 客户端，也可以是独立推理服务。对象用例决定何时把文本送出去；DB 和分片使用模型已经产生的向量，不负责调用模型。适配层相同的模块协议，不代表每个供应商都有完全相同的首包优化、缓存或失败行为。

## 机制是什么

### 这里说的“接入”是向量能力，而不是文本存储在库中

写入前，类已经选定实际使用的向量化器及其输出目标。校验通过的对象带有模型所需的属性值，可能同时带有手工提供的向量；模块只对缺少向量的目标尝试生成。写入过程中，对象用例先完成授权、身份与输入验证；文本从启用的字段、类名或属性名按配置加工，模型再把结果带回来。只有把这个结果落为对象的目标向量，分片对象桶与对应索引才能之后检索它。模型输入、对象存储值及派生索引的向量并不是三份可以互换的文件。

查询方向由 `Texts` 或 `VectorizeInput` 一类接口提供。近文本参数可带有要接近或远离的概念，先取文本向量，再在需要时用模型支持的向量运算调整；混合搜索也可能从文本直接计算查询向量。如果用户已经明确给出 `nearVector` 向量，就是不靠这条文本计算而使用输入向量。检索仍要在相同的目标向量空间中对得上已存向量，不能在适配器换了模型却默认旧的库向量意义相同。

## 数据结构长什么样

原文的 `ClassConfig` 在源码里经 `moduletools` 组织；它包含类设置、选定模块与目标向量的配置，并有租户信息可供需要读取对象的模块参考。命名向量场景，每个目标名有自己的模块选择与索引配置，`getModuleConfigs` 返回“目标名 → 模块名字到参数的映射”。旧式单向量用空目标名，和名为字符串的实际目标不是同一种寻址。`sourcePropertiesFromModuleConfig` 读显式 `properties` 的字符串来源列表；若列表里有的项目不是字符串等不符合类型，它忽略整份列表，不是悄悄只取前几个。没有该列表时，模型由属性 `skip` 等规则决定哪些进入向量化。

`models.Object` 是传给模块的对象：`Class` 与 `Properties`、标量或数组字段、`Vector` 与命名 `Vectors`、以及可选 `VectorWeights`。批量路径把同样类型的对象编成数组，但单对象与数组处理不是同一个函数接口。向量字段还可能是普通浮点数组或不分布在一个目标下的多向量形态；区分两者需要在模块能力、类的向量类型和传入数据的结构上一致，单看字段非空不足以推断检索方式。模块回调可能收下对象并返回 `models.AdditionalProperties`，`addVectorToObject` 在锁的保护下更新对应对象的向量与附加项。模块返回只含向量的普通情形不等于工作期间也允许随意并发改对象，提供者正用 `vectorsLock` 协调写入。

`BatchVectorizer` 在通用层持有 `client`、`objectVectorizer`、共享批处理对象 `batchVectorizer` 和 `encoderCache`。OpenAI 模块先将客户端交给该基类，再把对象批的调用委托给通用层。对象用例里另有待持久化的批记录，`OriginalIndex` 是原请求位置，`Object` 是被处理对象，`UUID` 和 `Err` 用于回执；准备过程中失败的对象在批量向量化前被跳过，不强行把它们混进有效向量的数组。这些字段的组织不等于所有模型请求是一次无界大 HTTP 调用。

外部模型侧一个可核对的具体路径是 OpenAI 兼容适配。向量客户端 `Vectorize` 发出 JSON 对象数组，模型请求中可包含 `input`、`model`，按条件还包括维度；客户端把响应 `data` 中的 embedding 转成 `[][]float32`，并检查 HTTP 状态、响应错误和数据数量。旧模型版本有维度参数附带条件，不能在本文中把降维也当成每种配置都支持。凭据的 HTTP 头与相应 API 形态有关：`getApiKeyHeaderAndValue` 区分 `Authorization` 的 Bearer 值与 Azure 的 `api-key`，这两个名字描述的是适配协议而不是所有服务共有的认证机制。

## 怎么实现的

### 1. 先确认对象需要计算并挑出真实实现

`UpdateVector` 从 `getModuleConfigs` 获取目标配置，每个目标用并发组调度 `vectorizeOne`。`shouldVectorize` 先检查类和索引配置，如果选中的向量器是 `none`，不执行生成。用于手工向量或跳过生成的目标必须由它自己的设置决定，不可由一个模块实现存在就一概算作启用。`vectorize` 在调用 `getModule` 后以 `ValidateVectorizer` 确认该模块存在且实现了普通向量化或引用向量化能力；没找到具体实现返回错误。配置不能命名一个已加载但不是向量模块的组件，结果也不能被当作可自动计算。

### 2. 用已有向量与重算判断避免平白调用

`shouldVectorizeObject` 层判断该对象是不是已有非空目标向量，是就不因自动向量化器在场而覆盖它。对于显式输入向量的调用者，这条规则提供绕过计算的入口；但真正写回之前还要经过输入与配置检查，不能据此说可放任何浮点数组或完全不经过校验。二维数组可以代表多向量，普通单向量目标不会因命名相似自动成为多向量索引，前者要求相应模块接口与配置。

配置好的文本模块不必无条件重新计算：`reVectorizeEmbeddings` 根据来源属性或模块的 `VectorizableProperties` 与指定属性列表，比较已存对象的相关内容。它处理标量、文本数组、日期等类型差异，并会在存在时查看 blob hash；转换用于表达类型驱动的比较差异，不是简单比较 JSON 文本。需要重算才调用 `VectorizeObject`，否则取得旧的匹配向量与附加项。显式 `properties` 列表设置时只比较列出的名称，哪怕属性设置里写着 `skip` 也由显式来源列表决定是否参与比较；没设置来源列表时才走该类原本的跳过规则。`RevectorizeCheckDisabled` 可让检查不可用，此时走重新计算的路径而非默默沿用旧结果。

### 3. 单条文本如何从对象映射变成模型输入

`BatchVectorizer.object` 用 `objectVectorizer.Texts` 生成文本；没有可送内容时返回空向量。非空时才能调客户端的 `Vectorize`。基类如果得到多段向量，用向量组合函数处理后再回传；具体模型的文本提取、截断或片段切分要由适配器决定，不能把此处一律解释为所有模型共享统一的拼接算法。外部请求可能要序列化成一个或一组文本，客户端得到响应后要有与输入对应且数量合格的向量，否则不能靠“某些值看着接近”给对象补位。

模型返回的是对象向量的来源，不一定是原样一比一的离线函数。某些服务按查询/文档角色生成向量，某些模型或配置需要先归一化，还有些模块可输出针对对象的额外结果。这里要分清「使用适配器的统一调用入口」与「模型内部对文本的分词、加权和推理」。源码能支持的外部服务、运行模式、模型参数与地址是具体的类配置；不能从一个名字推断任何服务都保证同一向量维度或同一距离。

### 4. HTTP 客户端返回的结果或错误必须是一场清楚的分叉

以 OpenAI 兼容客户端为例，`Vectorize` 序列化请求与客户端选定的模型和输入后提交 HTTP 调用，读取并解析 JSON。连接或传输错误返回封装后的 `send POST request` 路径；响应 JSON 解析、状态判断、服务侧错误会进入相应分支。读取结果后把 `resBody.Data` 分拆成文本、嵌入数组和按项错误；数据为空不能得到结果。对单个对象可持有请求超时和上下文；客户端的配置能力与这次是否发起可复用分组调用是两件事。

模块的错误向上穿过 `vectorize`，对象写入路径直接返回而不能当作已得到空向量继续。这样库不会把「没算出来」伪装成已按该类计算，但并不意味着其他有效对象必然被本次失败连坐回滚：批量预处理的返回允许每项错误归位，全局错误则可能让相应分组中的项失败。原文把“模块未配置时写入直接拒绝”写成通用规则也要收紧：无该模块且类为 `none` 可以按手工或空的向量组织写入；明确启用了对不上可用实现的配置才不能假装计算成功。

### 5. 批量路径部分合并模型计算，部分保留逐项结果

批量函数 `VectorizeBatch` 在 OpenAI 路由交给通用的 `ObjectBatch`。后者先由一个 tokenizer 函数整理文本、token 数、已跳过位置及跳过全部的条件，再通过共享批对象 `SubmitBatchAndWait` 发请求、等待返回；这让准备阶段可与会话上下文、类设置及批调度共存。HTTP 可以收到一个模型输入数组而不是每对象发一次。类来源属性、超长文本、每次提交的 token 设置都影响最终有多少模型请求，不能把对象数直接当作请求数。

分组和接口局限需要同时看。`BatchUpdateVector` 对多个不同目标向量分别调度计算，单向量和双数组路径根据模块接口分别分派，然后合并按对象位置的错误与写回。个别第三方适配器可能仍给每个对象分别调用；例如 Contextionary 的 `VectorizeBatch` 在模块层写着按顺序逐对象处理，不能因为方法叫批量就宣称所有模型同一种并发/请求合并。`BatchUpdateVector` 的 `eg.SetLimit` 约束的是提供者侧任务并发，不等于外部模型或者 HTTP 客户端已收到这个限流。跨批的客户端能力、限额行为和响应头是不同步骤。

### 6. 对象上的组件缓存不等于向量缓存

批文本工厂 `newBatchVectorizer` 建立 `encoderCache`，它的 `Get`/`Set` 使用模型名索引 tokenizer 对象。这个字段有助于再次准备输入时取得分词器；它不是拿每句文本当 key、返回曾经嵌入向量的缓存，也不是外部推理结果的持久缓存。模型响应有对应结果返回后的组装使用，需同时看有效文本、片段及跳过位置按原输入排列。不能由 `EncoderCache` 这个命名推断模型不会再次调用，也不能因为一次群组复用算出多条就断言存在可以跨重启共享的嵌入集合。

源码还包含被选中的模块能力缓存、schema 类缓存与对象向量保存，这些是额外层次。对象向量落盘使已有记录的向量能在未来检索里直接参加近邻计算，但原句本身不是必需的服务端向量缓存键。新的查询或写入文本，仍可能需要请求模型。查询带 `moveTo`、`moveAwayFrom` 时，文本或对象引用的向量还要经相应移动操作合成参数；该过程不能等价成“所有情况下都把 query 语句原样送到模型一次”。

### 7. 写入流程由对象用例控制先后，向量器只接管其中一步

`addObjectToConnectorAndSchema` 中，权限、类读取、身份、schema 与属性检查位于调用 `UpdateVector` 之前。向量成功后对象更新了向量再用 `PutObject` 写入；部分媒体在之后转成 hash 而计算时保留原始数据，是代码特意安排的状态变换。批处理的 `validateAndGetVector` 先做分类验证，再按类调 `BatchUpdateVector`，然后才把成功项交回 DB。这样，计算请求与存储阶段是可见的先后关系，不能从提交成功来否定外部模型曾被访问，也不能把被模型拒绝的输入描述为已经安全保存了向量。

### 8. 查询通过能力名绑定模型，不同入口共用的是向量目标

`Provider.VectorFromInput` 找类及目标向量对应的模块名，再经 `vectorFromInput` 判断是否实现 `InputVectorizer`，调用它的 `VectorizeInput`。索引相关的列表或混合查询消费这条向量。对 `nearText`，`VectorSearches` 注册的是能力方法，`vectorFromSearchParam` 调用它时创建带租户和目标的类配置，执行 `vectorFromNearTextParam`，并先把搜索文本变成向量。由此看到：写对象与查询文本都有向量化入口，但参数、来源配置和回调可以不同。

查询向量进入向量搜索后比的是保存在对象或索引中的方向。GraphQL 的返回附加向量不是每次读取都触发文本向量化；`GetObject` 对 `additional.Vector` 安排返回与用量记录。持久化的向量通过 DB 查询可被后续请求使用，不是必须把原记录再交给语言模型。这两件事在调用量和是否可离线查询上不是同一指标。

### 9. 局部更新和显式权重指向真正可变的来源

旧对象与新请求属性合成后，模块的计算来源只有选中的相关字段能够决策。如果本次变化不影响被向量化材料，可以沿用；若影响就重算，并写回当前目标。若类使用手给向量，替代路径是在允许的配置下给出目标向量，或使用 `none` 让库不自动算。不同库支持通过 `VectorWeights` 调整词概念影响，另一些模型则没有这一路径。不能将一个适配器的权重、维度、查询/文档差别扩大为全部 text2vec 的共同协议，更不能把手动给的向量和可自动算的字段在切换模型后混认为同一空间。

### 10. 存储优化要感受两个不同的代价

文本模型可能被查询与前向计算调用，持久化本身也要记录向量。分片 `determineInsertStatus` 对已存在对象比较内容及向量组合，能够保留文档号或跳过不必要的向量索引更新。它属于「这个新对象在存储索引里是否真需要重新参与」的优化，与模块「这次输入内容有没有变化、是否值得再次请模型计算」是两道决策。提前跳过模型经常节省外部成本；存储优化则在模型已经回传结果后，把更新成本压下来。两者有交叉收益但没有替代关系，不能用其中之一来推导另一层必然发生或必然不发生。

## 一次操作里数据怎么变

设想给一条新文档先提供 `title` 与 `body`，类使用自动文本向量模块，没有手传向量。请求到达模块时对象包含该条属性值，目标向量为空。`UpdateVector` 找到目标配置调模块，本地文本提取得到可从正文和备注选出的内容；对象先作为普通文本集合，通过请求送出，模型返回长度符合该目标的浮点数组。提供者在模块返回后把它写进对象，DB 再将对象与这些向量交给分片，维护对象记录与向量索引。这里看不到直接预写另一条对象正文；文本和向量随对象保存，并在后续索引中建立联系。

再对同一文档改一个不参与生成向量的字段。模块的比较能确认被向量化来源没变，获得可复用的旧向量，未必再发模型请求。同一份目标向量再给分片，底层的文档或向量索引更新可能因对象的其他属性提高版本，而仍不用换文档号。若标题被改且属于源，全文或重算所需内容才送出去；得到的替代向量写回目标，需要更换相应索引关系。由此可以分清“只更新标签也可能刷新文档时间”与“标题修改后必重新计算”的不同条件。

现在拿另一个已经稳定的文档做近文本查询。「港口调度」被当作查询文本变成向量，二次输入最好使用与文档目标相同的模型空间；不是因为以前存过一句港口调度，这条路就完全免费。若查询包括两个概念并指定移动，各部分的处理还见 `vectorFromNearTextParam`，不能把组成图里简化的一条线当成每次只有一个模型输入。检索阶段使用查询向量与已存向量，求得近邻结果，产生的是本次查询的分数或排名，不改已索引对象。

最后加入一批有正常条目和无法构造向量的条目。先验证剔除不合法项，对剩下对象准备可用来源文本并送到模型适配器；成功者得到目标位上的向量，失败者带上错误。批量请求可能先把有效文本凑成更大的请求，也可能由具体模块逐项发，这些都符合各自接口；不能把源码中某个固定上限当作外部服务的 SLA。到持久化时把成功向量带回对象，结果按每项自己的状态解释。上次失败被重试之前，之前的遗失项没有变成库里的对象。

<figure class="wiki-viz" data-viz="f76-text2vec-model-roundtrip" data-kind="sequence-diagram" data-title="启用 text2vec：模型调用处在哪一段"></figure>

<figure class="wiki-viz" data-viz="f76-text2vec-config-fork" data-kind="flow-chart" data-title="配置分叉与向量化结果"></figure>

<figure class="wiki-viz" data-viz="f76-text2vec-object-query-layers" data-kind="cache-hierarchy" data-title="模型输出与查询复用：不是查询文本缓存"></figure>

## 关键取舍

选择在写入时就计算向量，可以让已有对象被检索时不必再逐条调用模型，读时更便于用索引；代价是写入链多一个外部或独立服务依赖，批导入会碰到失败、流量、额度、模型限制和吞吐。把计算移给调用方可以精确掌握模型、向量和缓存策略，代价是每条请求、每一项得自己提供匹配向量与版本，服务端也不负责替调用方发现错误来源字段。当前实现保留两者：自动计算在缺少目标向量时运行，手工路径可以避免它，但两个开关组合不佳时仍会出现问题。

模块一样提供批量方法并非都拥有相同吞吐。批量合并能避免重复连接与协议开销，并让提供者按对象数量分组；模型的 token 体积、调用限额、超时、子批次与错误位置影响可用性。为避免无谓计算而比较属性，省掉一些费用，但模型设置、来源列表和检查绕过配置必须与业务字段同步。源码默认的某个上限、某个客户端超时或 `eg.SetLimit` 不是配得上所有模型服务的通用指标。部署方应选真实瓶颈，而不是看到接口名字声称所有批量都更快、每次查询都更稳。

## 边界与常见误解

### 写入、读取和问题排查分别是哪一种事实

清单称没有配置模型时写入直接拒绝，并把计算看成每次写入必付外部调用。这个源码实际只对需要自动生成的对象要求可用模型实现；`none` 和恰当给定的向量可以走不计算路径。有的标签改动复活了旧向量，不会请外部模型再过一遍；查询也不是把整句送进对象向量索引，而是把查询单独向量化后找库中近邻。反过来，持久存有向量也不表示现在可完全不用相似模型，源属性改变或模型/参数不一致时，旧向量未必仍有效。

“批量端点内置共用嵌入缓存”过度概括。`EncoderCache` 保存的是按模型组织的分词器，具体未跳过文本仍需准备并提交批任务。两个不同适配器的地址和远程模式不能互相替换；HTTP 的 OpenAI 路由与 Contextionary 的独立 gRPC 服务是两个实现，后者甚至批写入方法代码中的串行循环，不能以后者证明有外部合并调用。`text2vec-openai` 外部请求异常不等价于数据库整体故障，也不保证该请求中每个成功条目的提交都能因一个失败项回滚。

### 有没有调用过模型与有没有成功持久化

- **写入成功是否一定走过外部模型？** 不一定。手工给足合适的向量或类不自动计算都会绕开文本模型；重算检查识别到相关材料没变时也可能沿用旧向量。只有在类启用该生成路径，且需要新的目标向量时，才走到模块调用。
- **查询成功是否常驻一个可复用的嵌入服务端缓存？** 证据不足。已有对象向量是可被检索保存的；查询和更新文本仍需按目标消费能力组织。源码可与分词器相关的缓冲要与查询文本缓存分开，不能由方法名想象一个共享泛化缓存。
- **一个模块批量函数是否总比多次单对象快？** 未必。通用路径可做输入批调度，但模块自身的实现、批量并发支持、超时与指定参数都影响调用次数。限流与错误还原必须检查具体提供者，不能从方法名和对象数按固定比例预测。
- **保留旧文档号是否表示根本没有触摸向量索引？** 取决于前后对象的内容、向量以及文档号是否改变；事实应由分片状态比较路径读取。模型前的跳过与索引更新前的跳过有不同条件，不能用其中一个解释所有写入。

## 源码落点

[OpenAI 模块](https://github.com/weaviate/weaviate/blob/main/modules/text2vec-openai/module.go) 把 `VectorizeObject`、`VectorizeBatch`、`VectorizeInput` 接到各自向量器；[本地客户端](https://github.com/weaviate/weaviate/blob/main/usecases/modulecomponents/clients/openai/openai.go) 处理 HTTP 与模型 JSON；[通用文本批向量器](https://github.com/weaviate/weaviate/blob/main/usecases/modulecomponents/text2vecbase/batch_vectorizer.go) 管理共享组批、分词器缓存与结果结构。对象模块分发与重算在 [vectorizer.go](https://github.com/weaviate/weaviate/blob/main/usecases/modules/vectorizer.go) 与 [compare.go](https://github.com/weaviate/weaviate/blob/main/usecases/modules/compare.go)；查询到模型的路由见 [模块入口](https://github.com/weaviate/weaviate/blob/main/usecases/modules/modules.go#L1048-L1090) 和 [nearText 搜索](https://github.com/weaviate/weaviate/blob/main/usecases/modulecomponents/arguments/nearText/searcher.go)。

OpenAI 模块的 `initVectorizer` 用客户端构造通用批向量器并保存；模块的 `VectorizeObject` 调用一条文本向量化路径，`VectorizeBatch` 把跳过列表交给共享批处理，`VectorizeInput` 则明确将查询文本包装为文本数组。`Provider` 不要求模块批量方法对所有目标产生完全相同数量的附加项；结果最终按对象位置和选中目标写回。

## 参考

- [Weaviate 源码仓库](https://github.com/weaviate/weaviate)；本页固定按该源码根现有的对象、模块和分片实现解释。
- [text2vec-openai 模块](https://github.com/weaviate/weaviate/tree/main/modules/text2vec-openai)；[向量器公共层](https://github.com/weaviate/weaviate/tree/main/usecases/modulecomponents/text2vecbase)；[批处理组件](https://github.com/weaviate/weaviate/tree/main/usecases/modulecomponents/batch)。
- 调用与跳过策略回到 `UpdateVector`、`vectorFromSearchParam`、`reVectorizeEmbeddings` 和 `ShouldVectorizeObject` 对应的实现分支；具体 API 服务端口及可用参数以实际部署为准。

## 与主核 / AI 的关系

在主核里，文本模型是一项由用例管理的派生数据生产：输入是对象或查询，输出为可与 ANN 索引配对的向量。应用能在导入时支付嵌入成本、以后检索时复用它们，就是外部服务与持久向量层形成的分工。模型升级、失败重试、敏感文本出进程的范围以及手工向量混用，都要沿这条边界设定。分片能查找对象与维护索引，却不知道远程模型的语义漂移；保证像和不像落在正确空间，仍需要类、模块和部署共同维护。
