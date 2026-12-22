---
project: weaviate
feature: generative-context-answer
title: 生成式模块：上下文组装、逐对象生成与错误投影
page_type: feature
schema_version: 2
refs:
  - path: modules/generative-openai/module.go
    symbols: [Name, GenerativeOpenAIModule, Init, initAdditional, AdditionalGenerativeProperties]
  - path: entities/modulecapabilities/generative.go
    symbols: [GenerativeClient, GenerativeProperty, GenerateProperties, GenerateResponse, AdditionalGenerativeProperties]
  - path: usecases/modules/modules.go
    symbols: [additionalExtend, orderAdditionalParameters, GetObjectAdditionalExtend, ListObjectsAdditionalExtend]
  - path: usecases/modulecomponents/generative/generative.go
    symbols: [MakeTaskPrompt, MakeSinglePrompt, Texts]
  - path: usecases/modulecomponents/additional/generate/generate.go
    symbols: [GenerateProvider, NewGeneric, AdditionalPropertyFn, maximumNumberOfGoroutines]
  - path: usecases/modulecomponents/additional/generate/generate_result.go
    symbols: [generateResult, generatePerSearchResult, generateForAllSearchResults, getProperties, setIndividualResult, setCombinedResult, getClient]
  - path: modules/generative-openai/clients/openai.go
    symbols: [GenerateSingleResult, GenerateAllResults]
  - path: modules/generative-deepseek/clients/deepseek.go
    symbols: [GenerateSingleResult, GenerateAllResults, doGenerate]
---

# 生成式模块：上下文组装、逐对象生成与错误投影

## 先讲个场景

客服团队先把一篇文章的标题和正文存进 Weaviate，下一次查询时希望得到“请根据这些内容写一段答复”。检索部分可以只取两条命中，生成请求里却希望选择对象的一些属性来做摘要；两条命中的财务数字来自另一组属性。此时，团队要区分两个入口：给每条命中分别生成，以及把这批命中共同交给一次 `task`。前者可以给不同的记录写不同的建议，后者可以产出一段综合文字；它们可以共用同次查询的返回数组，但并不意味着模型已经替数据库完成了检索，也未承诺在生成式回答里解释某条记录的来源。

还需要区分一次有效生成和一次失败的附加属性查询。如果上游供应商没有回应，检索对象及其向量并不因此变成未入库数据；但是这次附加查询也不一定像用户期望的那样“只有原文、没有任何错误字段”。源码把错误留在生成附加结果的表示里，并把它转成 API 边界上的失败。本章沿着“查询选择、结果组装、模块调用、错误投影”依次展开，说明生成能力实际被挂在哪里。

## 一句话职责

`GenerativeClient` 提供 `GenerateSingleResult` 与 `GenerateAllResults` 两个能力；通用 `GenerateProvider` 从检索结果选择属性和供应方，把模块返回的 `GenerateResponse` 写进附加结果。Provider 不替代检索，也不替模型执行排序；`additionalExtend` 把重排、问答、其他附加字段和生成组织在一次扩展流程内。

## 机制是什么

### 两个生成入口，不等于两种检索

`Params` 可同时携带 `Prompt` 与 `Task`。`generateResult` 先处理 `task`，再处理 `prompt`；前者调用 `generateForAllSearchResults`，把同一批命中作为一个组合调用，后者用 `generatePerSearchResult` 遍历结果，最多以十条 goroutine 的并发度发出逐条调用。两处都把结果放回传入的切片，而不是新建一个只含模型的回答对象。`task` 写回索引零的对象，`prompt` 写回对应索引；如果一个附加结果最终同时含有这两种字段，`setIndividualResult` 会保留已经写入的 `groupedResult`。

这意味着在源码层面存在一条路径，使两次模型调用叠在同批对象上。若两段文字各自要使用不同的属性集合，要检查 API 解析是否真的支持这种组合以及各客户端的实际行为，不能从 `Params` 的两个指针推断任意调用方式都成立。本文以 GraphQL 的生成附加字段为解释主线；REST 的 `ListObjectsAdditionalExtend` 也进入同一个扩展入口，但属性抽取和参数携带需要经过各自层，不能把 GraphQL 的 AST 解析原封不动搬去解释它。

### 检索命中仍负责上下文，模型不回溯数据库

`generateResult` 收到 `in []search.Result`，空切片直接返回，后续不会为了拿到上下文而再次查询。它用 `cfg.PropertiesDataTypes()` 读一次字段类型，再在逐结果和组合任务中构建 `GenerateProperties`。`getProperties` 从 `result.Object().Properties` 过滤 `Params.Properties`，跳过 nil，把文本与基本数值放进 `Text`，把 `DataTypeBlob` 与 `DataTypeBlobHash` 放进 `Blob`；数组、对象、引用等没有走裸值格式化，而是调用 `marshalInput` 借助 JSON 转成文本。对象本来还可能包含向量、ID 和其他不属于此处输入值的部分，生成输入只按这里选出的属性构造，不是对象的完整转储。

`GenerateProperties` 只有文本和二进制两个映射；`GenerativeClient` 只要求检索结果形成的上下文、提示词、请求参数、调试开关与类配置。它并不要求一个检索器或查询计划。结果的数量与具体命中，已经在进入 Provider 前确定。模型可以把片段写得更流畅，却不能恢复没有被取出的记录，也不能保证一条综合答案能精准归因于某条命中。要验证生成质量，除了模型，还要检查查询的 limit、过滤条件、取回对象属性，以及返回前执行的附加排序。

### 同一批上下文有两种方式交给模型

当 `AdditionalPropertyFn` 看到 `Options` 同时选中多个供应方，就直接报告 `multiple providers selected`，要求只选择一个。只选一个时，`getProviderSettings` 用 `Options` 的键选择 provider 并提取请求级 settings；若没有选定，就用 `defaultProviderName` 和 `nil` settings。`getClient` 只从已登记的 `AdditionalGenerativeParameters` 取客户端，找不到对应名称失败；没有提供方名称但只登记一支客户端时，允许使用该支。因此“配置里启用了模型模块”与“这条请求能调用它”之间还有登记和选择这两步。

`MakeTaskPrompt` 先把整批文本属性按切片顺序做 JSON 编码，再把任务文本中形如 `{属性名}` 的占位符替换为该批文本里出现的值，最后用冒号拼上 JSON 数组。它不校验未知属性：找不到值就回退为属性名本身，因而一个拼错的任务模板仍可能形成普通提示。`MakeSinglePrompt` 的纪律相反，遍历每个占位符并从单条记录的映射取值，值是空串，包括缺少该键时，就报 `Following property has empty value`；这里也应当检查具体属性数据，不要假定 GraphQL 解析阶段已消除了所有空值。两条路径用到的都是文本上下文，图像属性的通用处理不等同于所有客户端都支持同等图像输入。

### 通用调度与供应商报文之间还有一道适配层

`GenerateProvider` 持有客户端映射、默认提供方与并发上限。单条分支对每条记录调用 `GenerateSingleResult`，每条传入自己的 `GenerateProperties`、同一个 prompt、相同请求设置、调试开关及类配置；组合分支把所有 `*GenerateProperties` 排成一个切片，调用 `GenerateAllResults`，一次任务只有一个 `GenerateResponse`。供应商适配负责把提示和选项编成它的报文体，再把第一个候选的文本、用量或其他参数映射回通用响应。因此“把模型换成另一家”没有改调用点的函数签名，不代表外部的模型名、key、端点、请求选项和用量含义均可原样复用。

`setIndividualResult` 与 `setCombinedResult` 都会将 `GenerateResponse` 的文本写入 `singleResult` / `groupedResult`，并保存 `error` 和 `debug`。若上游响应带 `Params`，这些参数会合并进附加结果。逐条写入还会读取先前 `generate` 中的错误以保留它，避免后一步将先一步的错误覆盖掉。这里没有另建回答索引或把合成文字写回被检索对象的持久属性；回答是在查询结果的附加层中生成的解释。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="weaviate-generative-context-sequence" data-kind="sequence-diagram" data-title="从检索命中到生成附加字段"></figure>

| 层 | 类型或字段 | 实际保存什么 |
| --- | --- | --- |
| 查询参数 | `Params` | `Prompt *string`、`Task *string`、`Properties []string`、`PropertiesToExtract []string`、`Debug bool`、`Options map[string]interface{}`。供逐条和整批调用的意图分开存放，属性选择与请求选项也分开。 |
| 上下文 | `GenerateProperties` | `Text map[string]string` 与 `Blob map[string]*string`。前者将普通值转字符串、将结构转为 JSON 文本；后者只接收图象类二进制字段。 |
| 模块能力 | `GenerativeProperty` | `Client GenerativeClient`、`RequestParamsFunction`、`ResponseParamsFunction`、`ExtractRequestParamsFunction`。客户端是调用所需的核心字段，另外三项让供应商自己的请求与响应字段进入协议解析，不规定所有模块有一套相同选项。 |
| 返回 | `GenerateResponse` | `Result *string`、`Params map[string]any`、`Debug *GenerateDebugInformation`。调试结构里有 `Prompt string`；响应参数是供应商附加信息，不是检索结果中的结构化对象。 |
| 附加层 | `AdditionalProperties["generate"]` | 单条分支写入 `singleResult`，整批分支写入 `groupedResult`；两者都带 `error`、`debug`，并可并入响应 `Params`。只有存在 `search.Result` 时才组装，不是数据库共享状态。 |
| 适配示例 | `GenerativeOpenAIModule` | 持有 `generative` 客户端和 `additionalPropertiesProvider`；`Init` 创建客户端，`AdditionalGenerativeProperties` 暴露由客户端、请求字段和响应字段组成的映射。 |

更具体地说，增强层的键对应返回协议的语义，而附加属性函数是动态组装的：非空检索切片先提供类，再提供可执行的字段函数。即使同样叫 `error`，它保存的是当前生成尝试的失败，不是对象属性；原先的 `title`、`body` 和数据向量仍在已有结果里。对整批任务，`in[0]` 只承担附加位置，不是被模型选作唯一上下文的第一名；对逐条任务，每个 `in[i]` 有自己的一组输出，没有另一份全局的生成汇总自动出现。凡是沿结果层再加工的功能，必须遵守这些写入位置，否则处理多命中时会丢失或重复阅读模板字符串。

若把请求中的概述理解成单条建议，生成字段的键就显示 `singleResult`；若希望所有命中给出一个共同结论，所关心的位置就是 `groupedResult`。二者都可能是指针，不能因为写进附加字典就保证输出了一个非空字符串。是否为空取决于当前客户端的返回，以及请求有没有给出模型真正能使用的设置。面向读取者的结果组装器还需检查值是否真的存在，不能把类型允许多少种字段、实际是否取到了这些字段混为一谈；外部请求返回泛型响应时，适配器负责把供应商原生返回的值放入这些字段，数据库的通用层再把它附着在结果条目上。这种接入方式不宣传跨请求的分层处理缓存，模板文本也不会自动成为某个洗牌字段共享给全部命中。

## 怎么实现的

### 入口如何建立

GraphQL 的附加生成字段由模块向解析层提供，字段解析函数最终产生 `Params`，再进入通用 `GenerateProvider`。REST 的对象读取发生在附加字段规划之后，其列表扩展在对象用例中调用 `ListObjectsAdditionalExtend`；该扩展交给 `Provider.additionalExtend`，最终遍历支持当前能力的附加属性回调。解析得到的是 provider 名和 settings，不是一条已经调用过模型的最终文本。因此只在存储中写入一条句子，并不意味着每次读取都会自动发起生成。

`additionalExtend` 在用户要求了附加模块怎么做时，先确认结果非空、获取所属类、检查能力；它按模块名排序枚举生成模块，收集它们公布的 `AdditionalGenerativeProperties`，同时计算当前类的默认提供方。随后构造名为 `generate` 的通用附加属性，把此名称加入要执行的属性映射。这一段把“来自哪个供应商”准备成一个组件映射；没有生成参数的普通集合查询可以一直跳过此组件。这里处理的是一批结果，即便 `GetObjectAdditionalExtend` 只包了一个结果，它也是先复用同一条批量路径，再拆出首个结果。

### 先排序，再在最终上下文上写答案

`orderAdditionalParameters` 给 `rerank` 排零、`answer` 排一、普通附加属性排二、`generate` 排三，同位置再按名字稳定排序。函数逐一调用相应能力并把返回值重新赋给 `toBeExtended`，于是前序字段改动和排序可以影响生成时看到的切片。重排改变的是对象顺序，成组生成时连带改变 JSON 数组顺序；它不是只改变界面显示的顺序。生成里没有隐藏的二次排序投票。生成的回答也不自动充当另一个检索条件，后续要从它回查对象需另做一次查询。

默认提供方在扩展初始化阶段收集：遍历的生成模块按名称排序，对某个类适用的模块会覆盖 `additionalGenerativeDefaultProvider`。所以类声明不止一个生成模块时，不能指望 Go 模块登记时的物理顺序决定最终选择；源码通过排序与覆盖给了确定规则。请求可显式用设置选 provider，而同时列多个被 `AdditionalPropertyFn` 拒绝。这种解析规则与数组中的对象数量是两件不同的事。

### 一次逐条生成如何推进

`generatePerSearchResult` 预先共享带容量的信号通道，按输入切片启动 goroutine，写回对应下标时不再重排 `in`。因此建模或汇总处若访问同一批切片，要等到整个 `wg.Wait()` 返回才读生成的附加结果；不能因为索引零先完成就算所有条目都完成。函数先把 `GenerateSingleResult` 的结果转为附加字典，再写回 `search.Result`。每条上下文是在各自 goroutine 中通过 `getProperties` 构造，避免把某一对象的文本映射错用于另一对象；同一请求中多 goroutine 共享类配置与客户端，具体连接池能否并行应看客户端实现，而不是从这段任务调度推断网络一定能提供十倍吞吐。

若默认模型没有模型名称或提供方无法找到，失败可发生在真正生成之前；未发网络请求与模型返回错误，都可能在最终外层调用里表现为失败。回答的追加字段不会改变 `search.Result` 原来的对象属性、类名或向量，不能把生成结果当作已经替对象执行嵌入更新。

### 一次整批生成如何推进

`generateForAllSearchResults` 先准备同一 notices 形状的上下文切片，交给 `GenerateAllResults`，然后只对 `in[0]` 调用 `setCombinedResult`。源码返回的是一份针对整批的响应包，不会自动将每个命中扩成各自回答。下游若输出整个切片，便能在第一条的附加层看到 `groupedResult`；若只返回第二至最后几条但不携带第一条，综合回答也没有另一个共享字段让它自动跟随。它仍然返回原检索切片与要投影给接口的错误，而不是只返回一个生成结果对象。

生成一条综合文字可以降低外部调用次数，但降低的只是“按条随机生成”的相对次数，不保证成本一定低于逐条：输入仍是全部选中的上下文，价格最终取决于所选模型的输入、输出与响应信息。对于批量章节或长文本，JSON 编码后的 shell/token 规模可能显著高于普通检索所需向量化阶段；“检索命中数小”不是保证生成成本小。

### 客户端差异在哪里落点

`GenerativeOpenAIModule.Init` 从环境取 `OPENAI_APIKEY`、`OPENAI_ORGANIZATION`、`AZURE_APIKEY`，把 HTTP 超时交给客户端，以 `AdditionalGenerativeProperties` 发布能力；初始化构造的是适配器和参数表，不能只看构造函数就假定每个请求都重连或每次都会产生费用。`openai.GenerateSingleResult` 与 `GenerateAllResults` 属于同支适配器；后者构造的是合并文本后向供应商发出生成请求，不是直接返回嵌入向量。

`deepseek` 客户端的单条与整批入口都经 `doGenerate` 发请求，说明不同适配器在族内可以复用自己的报文生成函数，但通用层只依赖 `GenerativeClient` 的两个方法，不依赖某一 SDK。不能据此说所有供应商都支持同一组采样、长度、系统提示、JSON 模式或视觉选项。GraphQL 输入或输出扩展只是模块可发布的扩展点；`GenerativeProperty` 给函数留了位置，不代表他们必须实现每一项。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="weaviate-generative-error-projection" data-kind="flow-chart" data-title="生成错误如何沿附加结果传播"></figure>

假设一次逐条 `prompt` 查询选出对象甲、乙，查询只要求 `title` 和 `body` 两个生成输入属性，同时用模块声明了一个外部 provider。图中有四个不同的位置，不能把它们看成四份持久副本。

1. **检查对象和计划。** 检索已有 `in=[甲,乙]`；`additionalExtend` 看到名为 `generate` 的需求，先解析提供方设置，并依据 `orderAdditionalParameters` 将它放到该批已知附加属性的末尾。若前一个附加属性决定顺序，此处的参考顺序已经变化。
2. **构造每次调用。** 对甲调用 `getProperties`，得到类似 `{title:"...", body:"..."}` 的 `Text`；乙独立得到自身映射。若查到某属性是数组，例如标签，其值以 JSON 文本进入对应键，不把数组元素另拆为对象。值为 nil 的属性不进入文本输入。
3. **提交并回来。** 甲、乙各启动一个受限并发任务，分别把提示、设置和类配置传给同一个 `GenerativeClient` 接口。返回的文本、用量参数和调试信息尚是普通响应；此时 `setIndividualResult` 才把文本放在对应结果的 `singleResult`，并附上 `error` 与 `debug`。
4. **查询边界决定可见形态。** 成功时模型文本是附加字段值，检索对象仍保留原属性。如果客户端返回错误，结果内已有带错误信息的 `generate` 条目，但 `additionalExtend` 收到非 nil 错误会返回包上 `extend generate` 的错误；不要将失败写成“服务总是成功返回未生成的对象”。对象仍在检索存储中，是人类可以把检索与生成事务分开处理，不等价于 API 静默降级。

另有一种容易忽略的变化：如果同一请求先给出 `task`，整批已生成并写入零号结果，再进入逐条 `prompt`，而某一条逐条调用失败，保留逻辑仍能把先前的 `groupedResult` 放进后来的生成映射。这里展示的是错误和已生成字段怎样共存，而不是事后证明所有结果都成功。若只想用一个任务，应避免同时指定另一个生成入口；若确实在同次请求用了两种方式，则不要以局部成功的文本替代检查整体返回错误。凡会改变结果顺序的附加属性，要在后面的步骤把它们呈现给模型前处理完；若只想比较原检索列表与重排后的列表，应当另取一次不带生成的查询。

## 关键取舍

- **把上下文与模型文本分属不同层。** 查询副作用只在内存附加结果中，无需给每次答复写回一个向量、会话语义版本或新索引。代价是保存的回答不会成为下次查询的现成数据；一个查询可能多次请求供应商，稳定性由那次请求、模型和设置决定。
- **单条并发与整批单次是分开的。** 并发上限与响应错误写入点都能在源码看到；整批适合被问一个跨命中问题，却把混合字段排到一份 JSON 中。使用者需决定希望每条都有答复，还是希望一个引用整批的总结。
- **通用接口保留供应方字段。** 请求设置 map、响应参数和供应方专属扩展函数并存，可承载每家不同的能力；通用代码要求至少能给出一个客户端，无法替你保证任意模型与所有语法都兼容。
- **错误作为附加状态保留并非承诺自动重试。** 写入错误字典、传递错误值、选择部分成功结果，是不同阶段的行为。生成失败不撤回已经存在的记录，也不会把被选中的对象变成另一个答案。

## 边界与常见误解

**清单写法纠偏与原检索仍可用。** 选题清单说“生成失败可退回只给原文”。按[通用生成结果层](<../../../D:/opensource-repos/vector/weaviate/usecases/modulecomponents/additional/generate/generate_result.go>)核对：它确实把 `singleResult` / `groupedResult` 与 `error` 一起记录，单条写入也会保留早先的打错状态；但 `generatePerSearchResult` / `generateForAllSearchResults` 返回 `in, nil` 后，`generateResult` 又返回该错误，[扩展调度](<../../../D:/opensource-repos/vector/weaviate/usecases/modules/modules.go>)也会向上返回。本文不把这一路径运行为“静默退回原文”；生成不可用时的可用回退策略是调用方自己决定是否另发出不含生成字段的检索请求，不是这里已实现的自动重试。

它也不是在数据库内部生成嵌入、重排、实体抽取三者合一的模块，不必然需要网络模型。示例模块走外部服务，但同一接口也可以由库自持模型适配。以上描述通用接入路径，不宣称每个模块对单条和整批、文本与图像、代理和本地模型都完全同效。`debug` 是返回额外诊断信息的开关，不等于默认为调用者提供可靠来源证明。

**原文没有因模型失败而被抹去。** 生成文本和检索对象不在同一存储路径；观测到生成失败之后，应用仍能按原过滤条件与向量查询重新读取记录。这是恢复手段，不是同一次返回中已经悄悄切换的行为。应用也不应因为拿到一个 `singleResult` 就自动升级答案的可靠性：文本能否反映原始事实，与结果映射成功是两个断言。

**source 参数和类选项有不同类型的校验。** 模块初始化或类配置可拒绝无效组合，提示占位符在生成前才处理；不能把空值时出现的文本校验，看成配置层阻止了所有会生成空上下文的调用。类能兼容模块也意味着它拥有某种生成行为，不意味着每支模型在其内部是否支持特定参数的结论可以互相替代。

## 源码落点

- [能力接口与响应](<../../../D:/opensource-repos/vector/weaviate/entities/modulecapabilities/generative.go>)：两个客户端方法、上下文和可发布的供应方参数。
- [通用调度](<../../../D:/opensource-repos/vector/weaviate/usecases/modules/modules.go>)：按能力注册、把生成排到附加步骤后段。
- [通用生成](<../../../D:/opensource-repos/vector/weaviate/usecases/modulecomponents/additional/generate/generate.go>)：选项校验和并发配置；[结果组装](<../../../D:/opensource-repos/vector/weaviate/usecases/modulecomponents/additional/generate/generate_result.go>)负责上下文和写回。
- [提示封装](<../../../D:/opensource-repos/vector/weaviate/usecases/modulecomponents/generative/generative.go>)：逐条占位符校验与整批 JSON 拼接。
- [OpenAI 模块](<../../../D:/opensource-repos/vector/weaviate/modules/generative-openai/module.go>)与[客户端入口](<../../../D:/opensource-repos/vector/weaviate/modules/generative-openai/clients/openai.go>)：[DeepSeek 客户端](<../../../D:/opensource-repos/vector/weaviate/modules/generative-deepseek/clients/deepseek.go>)。

## 参考

<figure class="wiki-viz" data-viz="weaviate-generative-client-matrix" data-kind="matrix-grid" data-title="四个生成适配器的方法与落点"></figure>

- [生成能力模块目录](<../../../D:/opensource-repos/vector/weaviate/modules>)：可以看到生成、重排、向量化是不同适配族。
- [OpenAI 专用参数](https://github.com/weaviate/weaviate/blob/main/modules/generative-openai/parameters/graphql.go)：展示该模块自己的生成属性与请求参数入口。
- [结果回传测试](https://github.com/weaviate/weaviate/blob/main/usecases/modulecomponents/additional/generate/generate_test.go)和 [模块选择测试](https://github.com/weaviate/weaviate/blob/main/usecases/modules/additional_module_choice_test.go)可对照成功、失败和提供方选择语义。
- [附加属性扩展顺序测试](https://github.com/weaviate/weaviate/blob/main/usecases/modules/additional_extend_order_test.go)和 [生成占位符测试](https://github.com/weaviate/weaviate/blob/main/usecases/modulecomponents/generative/generative_test.go)可对照排序与文本替换。本页以通用源码说明，未在此运行供应商端到端测试。

## 与主核 / AI 的关系

召回、过滤和取对象字段由检索主核做，生成式模块在结果返回前补一段模型文字。它与 `text2vec-*` 的向量化不同，也与 reranker 改变命中顺序不同；在本页源码里，`additionalExtend` 的稳定顺序将三者放在一起，但并没有把生成因果等同于向量相似。对带 `singleResult` 的逐条答复，来源对象由结果索引决定；对整批的 `groupedResult`，这段文本依赖一组已选上下文，可以用于阅读理解或摘要，仍应由应用规定证据核验和提示注入规则。把生成模块指向自己部署的服务或接入在线提供方，是部署决策，不应从本页的通用接口推断默认做出其中哪一种选择。
