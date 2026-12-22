---
project: weaviate
feature: additional-properties-control
page_type: feature
schema_version: 2
refs:
  - path: entities/additional/classification.go
    symbols: [Properties]
  - path: entities/additional/distance.go
    symbols: [DistToCertainty, CertaintyToDist]
  - path: adapters/handlers/graphql/local/get/class_builder.go
    symbols: [additionalFields, additionalDistanceField, additionalVectorField, additionalVectorsField, additionalScoreField]
  - path: adapters/handlers/graphql/local/get/class_builder_fields.go
    symbols: [additionalCheck, extractProperties, resolveGet]
  - path: usecases/traverser/explorer.go
    symbols: [GetClass, getClassVectorSearch, searchResultsToGetResponseWithType, extractAdditionalPropertiesFromRefs, ExtractDistanceFromParams]
  - path: usecases/modules/modules.go
    symbols: [GetAdditionalFields, ExtractAdditionalField]
  - path: entities/modulecapabilities/additional.go
    symbols: [AdditionalProperty, AdditionalProperties, AdditionalPropertyFn]
  - path: adapters/repos/db/search.go
    symbols: [Search, VectorSearch]
---

# Additional：按需投影距离、评分与向量

## 先讲个场景

一个检修团队向 Weaviate 检索三元组：故障现象、处置方式和对应工单。前端第一页只需要标题，调参实验还需要浮点距离、原始向量以及哪一维发生偏移。如果每页都固定带回 1536 个浮点数，不过滤这些向量的人为几列索引编号付出额外的序列化与传输成本；如果完全不提供距离，又很难检查近邻榜单是否与自己选择的度量相符。于是业务把 `_additional` 中的项写成明确的选择，而不是假设查询自带全部诊断信息。

这一页从一次 GraphQL 读取追踪距离和各附加项怎样进入请求、怎样经过检索与结果处理，最后为什么有时打开了开关却仍不能拿向量作排序依据。这里只依赖内置字段的主要路径；`generate`、重排、量化投影等接法在模块扩展层另有条件。所谓“额外”，是相对于对象显式定义的文字、数字和引用而言的输出栏目，并不是另一种索引，也不是往原对象永久写入的数据。

## 一句话职责

`additional.Properties` 描述本次读取需要哪些附加字段以及模块附加参数；`classBuilder` 把它们公布为 GraphQL 字段，`extractProperties` 从当前请求得到布尔开关或命名向量列表；索引与检索器提供距离、评分等可用信息，`Explorer` 的响应整理函数再按开关填进 `_additional`。选择行为与恢复行为在这里交汇，一个决定请求哪些视图，另一个检查这个视图在当前结果上有什么、能否返回。

## 机制是什么

### 类型字段与请求开关不是同一张表

`additionalFields` 给每类拼出单独的 `_additional` 类型。其中 `additionalDistanceField`、`additionalVectorField`、`additionalScoreField` 分别公布浮点、浮点列表和字符串等类型；`additionalVectorsField` 面对命名槽会生成按槽名选取的字段。字段存在不表示这个请求必须选中，更不表示每个检索器都能产生有意义的值。服务端先根据 schema 的类型树判断请求能否被表达，再由 `extractProperties` 把选中的 `_additional.distance` 等映射成业务需求。

`additionalCheck.isAdditional` 把内置项与模块名分开检查。内置白名单可见 `distance`、`certainty`、`vector`、`vectors`、`id`、`score`、`explainScore`、`creationTimeUnix`、`lastUpdateTimeUnix`、`classification`、`isConsistent`、`group` 和 `queryProfile` 等。模块登记的是另一路名字，因此不能把一个未见过的模块字段想当然当作通用评分。解析输出也不是直接填原始结果，而是 `dto.GetParams.AdditionalProperties` 这一组需求；`resolveGet` 把这个值和属性投影、过滤、分页一起交给解析器。

### 距离、评分和确定性是不同的读取

向量检索和关键词评分产生的是不同信息。对向量分支，距离可用于解释当前度量的远近，数字大小方向取决于度量；同一段代码还对值做归一化和确定性兼容检查，便于按距离或确定性筛出结果。分数则记录相应评分器的结果，不能把 BM25 的得分、向量转换分数与重排分数混为以为只有一种定义。开关控制输出，并不把训练模型、计算距离、候选召回这三件事交给 HTTP 适配层完成。

确定性也不是把距离乘以一个任意常数。`DistToCertainty` 明确计算 `1 - dist/2`，`CertaintyToDist` 是对应的逆运算形态；`Explorer` 在使用时还检查目标槽与度量是否兼容。这表示某些余弦距离设置下的换算约定，不能推广到所有几何度量。把那套公式当成通用百分数可能误读不同算法的距离。页面把公式单独拿出来，是为了让读者看出读取字段时也存在语义边界。

### 投影既要被表示，也要能被回填

原始向量与命名向量列表分开。`additionalVectorsField` 对存在的命名槽产生嵌套字段；相应抽取器遍历用户选择的叶字段，形成 `Vectors` 的命名清单。结果处理时，只有当这个清单非空，才按名字读 `res.Vectors[targetVector]` 后写回 `vectors` 映射。仅仅请求了 `vector` 不会给每一个有名称的向量槽都做同样的填充，即便内部为了实现某些步骤已经准备好这些数据结构。

另外一些字段是结果携带的元数据。对象记录 ID、时间与一致性等各有开关；写法体现本次响应投影，而非在每个属性正文里重复。`additionalFields` 装配时，`additional.ID` 对应的可见项为 `id`，向量槽、创建时间和更新时间也按各自名字取。字段名选择不应与内部 `Properties` 结构混在一起理解。本例只展示内置主线，不把所有模块产生的额外列说成已知固定集合。

### 关闭字段不等于删除底表数据

附加投影几乎总是比请求对象的可读属性更重：一个向量可以占据多个浮点分量，而一个距离只是一项数值。因此默认性输出控制能减少正文载荷。但查询侧仍可能在读取对象、重排模块兼容或分组阶段要求临时用到向量。`Explorer` 针对模块附加参数及分组确实有置 `AdditionalProperties.Vector` 为真的工作分支；这是为了内部操作需要，非证明所有路径都这么处理。判断带宽优化要以实际响应和已选路径为准，不应从开关推测存储大小或模型是否被调用。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="p41-extra-switch-matrix" data-kind="matrix-grid" data-title="选择附加字段时，每种开关与返回栏目的关系"></figure>

`additional.Properties` 是读取规划：包含 `Distance`、`Certainty`、`Vector`、`Vectors`、`Score`、`ExplainScore`、`ID`、`CreationTimeUnix`、`LastUpdateTimeUnix`、`IsConsistent`、`Group`、`QueryProfile`、`ModuleParams` 等。布尔表示是否向处理路径提出需求，`Vectors` 是字符串列表，`ModuleParams` 是名称到抽取结果的映射；这些字段在前端投影不会自动互相赋值。内部持久化可用 `IncludeAllTargetVectors` 控制全槽，它是另一用途，不是用户勾选 `vectors` 就全部返回的合约。

| 分支或结构 | 保留的信息 | 与常见混淆的区别 |
| --- | --- | --- |
| 模块附加描述 | `AdditionalProperty` 有 GraphQL 和 REST 名字、字段构建器、参数抽取函数及搜索回调 | 这些是安装时能力描述，不代替本次请求的开关；选上某个名字也不保证在每条查询都有结果 |
| 原始词典字段 | `AdditionalProperties` 在结果中为 `map[string]interface{}` | 可承载距离、ID、向量等值；它不是用户属性集合，也不是索引本身的格式 |
| 命名槽 | `res.Vectors` 按目标名保存向量，`additionalProps.Vectors` 按选中槽名收集 | 可以多个，也可选择单个；`vector` 是旧通用入口，二者不能当作同义词 |
| 分数与解释 | `score`、`explainScore` 各有开关与输出位置 | 有分数不代表该对象来自 BM25，也不代表当前算法必定给出解释或非零值 |
| 训练或模型附加值 | `ModuleParams`、模块扩展和其在返回中的字段 | 这是插件路径。内置可选 `classification` 也是独立能力，不应与当前一般检索评分混为一项 |

类型树和响应投影的来源并不相同，前者来自类的 schema 与模块安装状态，后者来自真正的搜索结果。`additional.Properties` 可在不同层出现：GraphQL 提取后交给 Traverser，索引读入自己的附加信息，模块处理函数拿到参数，处理器最后把对象中可呈现的部分复制回返回映射。这个往返过程中键名承担连接作用，但一个键在不同层可能装不同类型，例如 `vectors` 是领域中的模型，而返回图把它变成 `map[string]models.Vector`；不要只凭同名就写成直接透传。

返回结果各字段的可用性还取决于具体记录。某对象的命名向量槽可以没有值，或者该查询并不产生对应的评分或解释，这时选中字段也不保证给出有意义的数值。整理函数不会为所有缺失分项重新计算：它把已有的诊断信息和请求要求的投影合在一起，再把非空的可输出映射交给上层。读取客户端应把“没有选这项”和“选了但这条记录无该项”分开观察，更不能把空值当作原始浮点零向量。

理解这里的几个名字也会少走弯路。`additional.Properties` 携带的是读取需求；`models.AdditionalProperties` 是结果或模型中可承载不同值的字符串键映射，两者不是同一类型。索引返回对象、模块扩展结果与 GraphQL 最终响应也可能分别为结构体和映射。字段是否留在对象内部是传输与计算的局部安排，能否在响应为某个名字取到值才由本页的投影决定。把内部结构“转换一下”不能更改原始数值代表距离、评分还是时间。

## 怎么实现的

### 建类型：先暴露，不预填结果

当 `classObject` 的 `FieldsThunk` 构建类字段，它会先安放普通属性、引用和嵌套属性，再调用 `additionalFields`。向量相关字段对新式类按目标槽来构建，避免混入不存在的槽；`isConsistent` 是否列入还与复制配置有关。随后 `GetAdditionalFields` 可加入模块贡献的项。这里的构建可能触发异步或动态读取方式，但它只确定 GraphQL 能接受这些名字和类型。

当同一个类的查询出现 `_additional { vector distance }` 时，`extractProperties` 识别父名 `_additional`，再使用 `additionalCheck.isAdditional`。普通 `distance` 是 `float`，原始 `vector` 是浮点列表，`id` 等不同的输出形状被翻译成结构字段。此函数返回的额外项是本次请求的投影信息，并不会把嵌套字段内容直接装入结果。`resolveGet` 在参数下面构成 `GetParams.AdditionalProperties`；它与父类权限、选择属性、返回形状等一起产生请求上下文。

### 解析参数：抽取的是接入点不是算法结果

模块分支会调用 `ExtractAdditionalField`，把结果放入 `ModuleParams`。如果模块提供 `PropertyExtractor`，还可能把依赖的字段补进 `properties`；这意味着一个模块附加项可要求主对象读取某个文字属性，但它不自动证明投影其他属性都是免费的。当没有模块提供者或特定名字不相应时，不会凭名字神奇地创建用于计算的回调。可使用名字、参数所代表的含义与实际结果仍由对应模块定义。

需要留意，`extractProperties` 对带选择集的属性先区分普通对象及引用。对 `_additional` 内的 `group`、`classification`、模块附加项以及其它映射，具体解释是有限的；此流程不是通用 JSON 转储器。页面上的符号名忠实保留 Go 原拼写，原文诸如 `ExtractAdditionalFn` 与很多其他类型的方法并不完全相同，读代码应沿实际构造函数定位行为。

### 检索层：先找候选，再产出可用字段

`GetClass` 按规定条件分到关键词、向量/list 等处理段，各自获得候选和距离或分数。向量分支在 `getClassVectorSearch` 中可能改一些页码相关设置，并围绕对搜索所需向量的准备进行操作；MMR 有时临时请求内部向量，之后还可剥离不需要的字段。因此“用户说不要向量”时内部的向量仍可能在使用，用户返回项并不是整个执行期的临时变量白名单。

在这里，distance 和 score 并非靠一次遍历统一计算。`searchResultsToGetResponseWithType` 在存在 `searchVector` 的路径读取 `res.Dist`，检查 `Certainty` 时对类及目标槽做度量兼容验证，并按 `DistToCertainty` 换算。`Score` 的恢复是读取现有结果字段。如果引擎需用距离进行额外的打分处理，路径会经过自己的转换和重排阶段；页面不能把任意命名分数都描述为“距离线性倒置”。

### 分数字符串如何到达 GraphQL 字段

`score` 的 GraphQL 类型是字符串，而附加字典中的值会来自 Go 结果字段。读取结果是类型映射，不等于所有数值都会被自动转成文本；表示形态需要与公开字段定义相符。以代码为例，BM25 的 `explainScore` 最终被组织成解释字符串；若需要核对具体分数输出格式，应从对应搜索器和水线转换的代码追踪，而不是在本文编造一个保证固定小数位的规则。`res.Score` 为空或搜索器不产生分数时，提取了 `score` 也不保证每个返回对象有有意义的非零分数；以实际结果和特定查询语义为准。

这里的差别有助于诊断：看到字段 schema 是字符串、结果里有数字，不能因此断定适配层已有固定的格式化行为；看到距离不存在，也可能只是该路不提供距离。在 `GetClass` 的分流里，一个普通 list 查询即便后来要什么字段，也不会凭空获得向量搜索的距离。编写 GraphQL 客户端应依据明确提供的查询模态与对应字段的语义，不要将后端内部 `AdditionalProperties` 都理解为特定外部 JSON 的保证。

### 投影处理：先安排包装，再写回访问字段

`searchResultsToGetResponseWithType` 为每条保留的结果初始化映射，并复制 `res.AdditionalProperties` 中已非空的项。之后按请求开关，它可将距离、ID、分数、原始向量、选定命名向量、时间与一致性等写进去，再放回对象的 `_additional`。已经存在的字段不会因为复制第一步就自动全暴露，仍需被开关选中并落在可处理的路径上；同样，某些已选的字段可能未填值或该结果没有相应的值，因此不能要求键总出现。

分组结果还有独立处理：向量相关结果按组展开，很早就可能与上层普通属性展示不同。父结果响应是否包装 `_additional`，要按分组分支确认。随后 `extractAdditionalPropertiesFromRefs` 对选中的引用及其嵌套 RefProperties 另做附加字段协调。这个尾段与普通属性转换有联系，但不能拿来假定任意深层都有同一个原始向量上下文。

### 临时加开与最终返回分开

请求所用向量与回答用的向量是两种目的。模块扩展、分组或内部计算可能强制打开中间变量，在更外层或特定 MMR 分支又可能清除多余结果。因此调试时应分清“用户请求了哪些字段”“为了计算临时打开什么”“最终响应有什么”。这样，看到检索器计算用了向量并未违反你不回传向量的需求，反过来留存一个内部输出也不代表这个查询的返回投影已完整验收。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="p41-extra-vector-payload" data-kind="state-diff" data-title="向量开关前后的返回字段与相对载荷"></figure>

假设团队先发普通检索给标题列表，随后为同一查询加选 `_additional { distance vector }`。这个变化只改变请求所需视图，不表示在写入时给对象添加新字段。

这里用同一份类定义和同一个对象说明投影差异。普通列表只返回可见标题；向量检索新增了可据其度量比较的候选排序，接着工程师再按需要选择距离或向量。下面关注这两个开关怎样改变回复，而不是声称普通查询与向量查询本来就有相同排序器。

1. **选择附加字段。** 只有标题时 `GetParams` 没有附加向量投影。加入 `distance` 和 `vector` 后，`resolveGet` 将需求传给检索入口；其他项目如排序过滤仍来自原来的请求。
2. **令结果可解释。** 等待向量搜索分支执行，候选经过所配置的过滤与后处理。距离在相应路径的 `res.Dist` 上已有值，原始向量的返回资格依据请求再填。关闭开关时，这里并未要求删除源对象的向量。
3. **把栏目装回。** 在开启距离和向量的请求中，映射可能会同时出现 `distance` 和 `vector`；向量是浮点分量序列。另一次请求只选距离，就不额外返回该向量字段；命名槽选择可以更窄地取一部分向量，并遵循它的 `vectors` 命名结构。最终序列化的载荷体积更大，调参成本也随透明度和暴露范围增加，应在业务需要与读取代价之间明确取舍。
4. **检查真正到达的载荷。** 把指定对象复制回 `_additional`，最后返回给 GraphQL 解析器。实际负载不仅取决于浮点个数，还取决于文本序列化与传输方式。分页筛选无须带向量，调参需用向量时再开，两种结果都可描述自己的分数与距离；这只说明请求取舍，不宣称某种线上传输一定节省多少百分比。

## 关键取舍

- **按需投影以减少重字段，不代替合适的索引。** 不选向量不会把计算距离变成文字比较，也不责任让变慢的查询一转身变快；它主要约束结果能携带多少信息。
- **保留多种度量与评分口径，避免假统一。** 距离、确定性和分数各是不同路径的语义，兼容性检查和命名边界使它们不至于在接口处被悄悄替换。代价是客户端要看检索方式，而非把所有数当作同一个分数。
- **把模块附加值接到同一投影入口，保留参数自由。** 通用结构负责解析和分发，具体模块决定参数及功能。好处是扩展方便，限制是未知模块名能否执行不能从通用表推出。
- **返回开关不承诺绝对恒定体量。** 一条结果还有字段名、对象元数据与无法序列化的内容等；某些查询组还要展开部分列。比较成本应该在自己的实际条目与配置上做，不把这个示意的条形当基准。

## 边界与常见误解

**清单的“排完回填距离”需要缩小语境。** `searchResultsToGetResponseWithType` 确实把已有 `res.Dist` 填进所选字段，但近邻排序本就需要距离；它不是“先把所有对象按某个分数排完，最后才临时向查询向量算距离”。post-scoring 可涉及 boost、rerank 或分组，不能把所有分支写成都先排完再产生距离。按 [Explorer.GetClass](<../../../D:/opensource-repos/vector/weaviate/usecases/traverser/explorer.go>) 的整体路径理解更准确。

**`_additional` 关闭不代表没有向量计算。** 额外字段是返回投影；临时计算需要、槽选择以及检索器后续用途都不由客户端勾选完全决定。打开后如果返回中仍有空值或不支持的解释，也不能反推构造错误的模型。

**同一对象可有许多向量，字段名并非数量恒定。** `vector` 和 `vectors` 是两个输入输出入口；`Vectors` 的非空选择影响结果整理，而 `IncludeAllTargetVectors` 有内部持久化语义。不能误以为所有槽只选一个就是不可能，也不能默认一次只包含单个槽。

**分数不属于每个返回条目，更不只是 BM25。** 开关是请求某一类信息，值由实际搜索路线确定。没有解释分数或某类分数不应立刻解释为索引损坏；应先核对查询模态及该路是否处理这一项。本页不把 `ReplicationProperties` 等调度选项混成 GraphQL 中的 `_additional.isConsistent`。

## 源码落点

- [附加结构](<../../../D:/opensource-repos/vector/weaviate/entities/additional/classification.go>)中的 `Properties` 与 [距离换算](<../../../D:/opensource-repos/vector/weaviate/entities/additional/distance.go>)中的 `DistToCertainty`、`CertaintyToDist`。
- [类型字段](<../../../D:/opensource-repos/vector/weaviate/adapters/handlers/graphql/local/get/class_builder.go>)的 `additionalFields`、`additionalVectorsField`；[抽取与授权入口](<../../../D:/opensource-repos/vector/weaviate/adapters/handlers/graphql/local/get/class_builder_fields.go>)的 `extractProperties`、`resolveGet`。
- [检索和回复](<../../../D:/opensource-repos/vector/weaviate/usecases/traverser/explorer.go>)的 `GetClass`、`getClassVectorSearch`、`searchResultsToGetResponseWithType`、`extractAdditionalPropertiesFromRefs`；[索引入口](<../../../D:/opensource-repos/vector/weaviate/adapters/repos/db/search.go>)的 `Search` 与 `VectorSearch`。
- [模块接口](<../../../D:/opensource-repos/vector/weaviate/entities/modulecapabilities/additional.go>)的 `AdditionalProperty`、`AdditionalProperties` 与 [模块分派](<../../../D:/opensource-repos/vector/weaviate/usecases/modules/modules.go>)的 `GetAdditionalFields`、`ExtractAdditionalField`。

## 参考

<figure class="wiki-viz" data-viz="p41-extra-after-scoring-branch" data-kind="flow-chart" data-title="从带开关的查询到附加字段写入返回"></figure>

- [字段选择与递归抽取的单元测试](https://github.com/weaviate/weaviate/blob/main/adapters/handlers/graphql/local/get/get_test.go)：`TestExtractAdditionalFields` 针对抽取形状，不替代带真实索引的端到端性能测试。
- [GraphQL Get 的字段投影](f73-graphql-get-field-selection.md)与[模块注册表](f80-module-registry-capabilities.md)：前者解释类型及选择，后者解释适配器能力怎么接入。
- [原仓库源码](https://github.com/weaviate/weaviate/tree/main/entities/additional)是版本对照入口，部署时以实际构建源码与启用的模块为准。

## 与主核 / AI 的关系

主核在索引里保存对象及向量，检索产生候选与距离；本节说明哪些证据可回到客户端。这类解释信息有助于排查召回与调参，但不是模型生成的证明。生成模块或向量模型需要额外的调用，它们输出字段通常有各自的请求参数、供应方和错误边界。原始向量可供应用重新用自己熟悉的算法核对，但不能据此宣称本库用某模型得到了语义标签，更不能把没有返回某个字段解释为某种数据已经被永久遗忘。
