---
project: weaviate
feature: reranker-candidate-rescore
title: 重排式 Reranker：候选文本、逐项分数与结果顺序
page_type: feature
schema_version: 2
refs:
  - path: usecases/modulecomponents/additional/rank/rank.go
    symbols: [ReRankerClient, ReRankerProvider, New, AdditionalPropertyFn]
  - path: usecases/modulecomponents/additional/rank/rank_params.go
    symbols: [Params, GetQuery, GetProperty, GetPropertiesToExtract, Validate, rerankDataTypes]
  - path: usecases/modulecomponents/additional/rank/rank_result.go
    symbols: [getScore]
  - path: usecases/modulecomponents/ent/rank_result.go
    symbols: [RankResult, DocumentScore]
  - path: usecases/modules/modules.go
    symbols: [additionalExtend, orderAdditionalParameters, classAdditionalProperties]
  - path: usecases/traverser/explorer.go
    symbols: [searchForTargets, getClassList, getClassKeywordBased, mmrFetchDepth, paginateResults]
  - path: modules/reranker-cohere/clients/ranker.go
    symbols: [Rank, chunkDocuments, performRank, toDocumentScores, toRankResult, getApiKey]
  - path: modules/reranker-cohere/module.go
    symbols: [Name, ReRankerCohereModule, Type, AdditionalProperties]
---

# 重排式 Reranker：候选文本、逐项分数与结果顺序

## 先讲个场景

一位运维工程师要找“重置多因素认证后，旧设备仍受信任”的处理记录。关键词和向量粗搜给出了几十条候选，有的只命中“认证”，有的正文完整写到这个故障。工程师希望让重排模型同时看用户的问题和每条候选正文，为它们打分，把真正相关的排到最前。这里需要先选一个候选池，再给重排器设置字段和查询；它不是只挑几条结果加一个分数，而是会改变已有结果切片的顺序。

两个最大容易混淆的约束是：粗搜到哪些对象与最后排成什么顺序，是不同阶段；上游究竟给重排器多少候选，又与接口里声明的返回条数，以及重排器的分块请求，是不同数字。下面以 GraphQL 的附加字段路径为主，接着展示排序时机、供应方响应和候选规模在实际实现中怎样联系起来。

## 一句话职责

`ReRankerProvider` 从已取回的 `search.Result` 切片中抽取指定属性的文本，把查询、字段名和文档串交给 `ReRankerClient.Rank`；`Rank` 为每个文档返回分数，Provider 加上 `rerank` 分数并降序稳定排序。它不负责首次召回、对象持久化，也不是每增加一个候选就自然增加回答正确率的神奇过滤器。

## 机制是什么

### 重排建立在查询已经形成的候选集合上

`ReRankerProvider.AdditionalPropertyFn` 核实 `Params` 后调用 `getScore`。这个函数拿到的是 `in []search.Result`，不会拿到 `nearText` 原文本并重新执行 ANN。用户的问题经重排参数传成 `query`；每条候选正文经 `property` 选择。粗搜可能利用标题与摘要，重排可以选一个更完整的正文字段，但候选如果根本没有进入 `in`，重排器不会知道它存在。

因此“先粗搜保上限，再精评”是调用链里的分工，不是通用重排算法自行保证总能找到理想对象。它提升的是对已有候选的再判断能力，不能替代候选覆盖；若错误字段、过窄过滤或过小上限把关键记录挡在外面，跨段重排仍看不到它。相同道理，返回分靠前只说明在该次模型打分里的位置，不证明来源内容已核实。

### 设置与对象属性是两个不同输入

重排参数一般有两个指针：`Query *string` 与 `Property *string`。`GetQuery` 和 `GetProperty` 在指针为空时转成空字符串；`GetPropertiesToExtract` 从 `property` 派生准备获取的属性列表，只返回这一个一级字段。`Validate` 使用配置的类结构，拒绝纯空白的 `query`，要求 `property` 精确匹配一级字段，允许单数据类型 text、旧式 string 或 blob，拒绝数值、对象、引用和文本数组等形状。它不验证实际对象一定有非空文本，结构允许与实际写入是两件事。

`getScore` 对空输入提前返回 `nil, nil`；对非空输入但 `params == nil` 返回 `no params provided`，而缺少 `rankProperty` 返回 `no properties provided`。读取对象属性时只取 `value.(string)`，抽不到串就保留空字符串，仍按原候选数量构造 `documents`。重排模型如何处理空值，不能从结构校验推断出来。`rank.go` 给底层接口的注释也区分了文本和 blob：blob 的表示是 base64 串，把正文当摘要的内容目标要按实际客户端支持来确定。

### 排序是附加属性的副作用，不是内层索引的改写

`ReRankerProvider` 用 `ReRankerClient` 接口和 `AdditionalProperties` 注册 `rerank` 这个附加功能。通用调度从当前类适用的模块中按能力聚合出一个回调；如果同一类配置了两个可从该能力取函数的重排器，源码先按模块名排序，再让映射中较后的供应商覆盖同名函数。因此决定调用哪个模块，不一定与声明里的顺序或网络到达先后相同。显式配置了两个卖家和设置，更不等于可以自动做两次比较排序取平均；这边的接口只有一个选中的函数。

通用调度对 `rerank` 的执行位置在普通附加字段及 `generate` 之前。模型生成或附加摘要看到的是重排后的结果；先有排序再围绕上下文生成，不能解读为生成后自动修正排序。以前常见的示例把 `rerank` 放在 `_additional` 里使用，源码中它是一个附加能力名，不必把样例字段的位置写成不可变的数据库属性。

## 数据结构长什么样

| 层 | 类型或字段 | 含义与边界 |
| --- | --- | --- |
| 重排请求参数 | `Params{Property, Query}` | 要读的一级正文属性与问题文本。`GetProperty` 是读取时的便捷方法，而不是另一个持久字段。 |
| 客户端输入 | `Rank(ctx, query, property, documents, cfg)` | `documents` 是一组字符串，位置与检索命中对应；类配置提供模型或端点等设置。 |
| 客户端返回 | `ent.RankResult` | `Query string` 以及 `DocumentScores []DocumentScore`。 |
| 单条评分 | `ent.DocumentScore` | `Document string` 是这条被评的文本，`Score float64` 是这次客户端的评分，不是原查询距离。 |
| 查询附加层 | `AdditionalProperties["rerank"]` | `[]*rerankmodels.RankResult`，示例组装只塞入一个含指针字段 `Score` 的元素；不是整份客户端原始返回。 |
| 检索命中 | `search.Result` | 保留对象、向量和原有字段；重排结果重排的是切片，不凭评分改写成另一条对象。 |

`RankResult` 中的分数是客户端统一的尺度，供应商用哪些模型、原始分数遵守怎样的区间，由适配器映射。该路径进行的是对现有候选的一次打分，没有根据分数阈值自动剔掉低分的候选；需要截断时，是在下游选择返回哪些结果，或另一次请求中缩小视野。否则你以为小分已被滤掉，实际它仍被留在返回的切片和生成上下文里。

字段名由请求的 `property` 确定，`Params.GetProperty` 仅从该对象取名字。配置与请求都可能传入字符串，`GetQuery` 返回原值，而 `Validate` 拒绝纯空白，两者负责不同层次。`RankResult.DocumentScores` 响应里的 `Document string` 和 `Query` 用于还原对齐与追踪；它不是另一个用户属性，也不自动作为 GraphQL 新字段全部暴露。`AdditionalProperties["rerank"]` 的元素与每一批只有一次客户端调用并不矛盾：分数写的是每条命中的对象，而排序针对整组。重排请求带进去的是同一个查询文本，不随每条文档分别变换。

### 分数同样不是一个已经标定的概率

粗搜的 `Distance` 可以通过阈值约束选择，重排返回 `Score` 则直接用于降序，函数没有再调用单独阈值。`float64` 携带的只是一个可比较数值，不代表所有模型的区间、版本或分差含义都相同。若本请求仍投影原 `_additional` 的 `Distance` 与得分，二者分别来源于不同阶段；显示时保留来源，避免把旧分数当重新归一化后的新分。结果数组中的顺序只是时间点上的选择，不常驻进倒排或 HNSW 文件。

## 怎么实现的

### 候选从哪里进入这一段

对 GraphQL Get 向量查询，`Explorer` 组织搜索参数、召回和后续处理。非混合路径的 `searchForTargets` 在返回前，于普通 boost 应用后执行 `GetExploreAdditionalExtend`；MMR 分支在抽取多样化页面后再执行同一个扩展入口，因此重排器改的是被选出的页面。混合检索也进入后续集合处理，不能把这段规则简单写成“所有查询在每个向量召回器旁边直接调 Reranker”。关键词路径在搜索返回后走扩展，然后再组分组。图走的是通用处理流程，不把不同入口的中间结果当同一份。

一个注意点：粗搜候选的条数需要与附加的 `rerank` 分开设定。经典 Get 用聚类限制召回规模；附加的 `rerank` 本身没有独立候选条数。向量检索或许具备内部重打分的候选处理，那是底层索引自身的实现题，不等于外层重排器已经读到同一批向量评分。想扩大重排视野，需要设计包含候选的查询页或池，查清所走搜索入口何时截断后再调整，而不是猜这个参数自动重扫全库。

### MMR、Boost 与翻页发生在什么时刻

`getClassVectorSearch` 中 MMR 部分会用 `mmrFetchDepth` 决定先拉多深，再执行多样化，并用 `paginateResults` 抽出当前页，才调用扩展。这里的公开辅助函数允许 `limit <= 0` 返回剩余部分；不能把一般分页理解成“每查询必在近邻前截固定一个数”。普通 boost 路径也会使用自身深度计算过取，处理后才有候选交给重排器。这样同一组粗搜结果先经过它们各自的规则，再重新评分；若重排器在早期执行，多样化约束不能当作它天然遵守的不变量。

扩展在之上再按重排分降序排序，它本身并不重复做 MMR 或 boost。反过来，如果以某个旧分数作为下游绝对值门槛，必须记得 `rerank` 取的是新排序，原距离、相关性或 Boost 的含义还在原字段里。依赖这两样的业务规则，要么在重排前做，要么显式读取原字段，不能只检查新的数组位置。

这个稳定排序保持同分者相对位置，并不意味着原分数逻辑会有记录可复现的全局排名。原始向量近邻可能并列或用其他并列策略，经过过滤、选取、Boost 和 MMR 后，供重排的切片才是这里的输入。如果要在请求间比较“原本最像”的对象，保留该次邻域查询的原始候选及距离，而不是从经过了其他处理的数组重新推测。生了模型分数，再与同次检索不同阶段的其他分数混算，尤其要在入口核对定义；两者不是同一个返回字段的两个采样。

局部响应是否完备也由适配器决定。Cohere 的 `toDocumentScores` 用服务返回的 `result.Index` 填局部位置，最终把各块按序拼接；它没有在此段自动重试，也没有把 raw relevance 分数化为文档的顺序枚举。通用 Provider 按分数排，供应商则可按自己的相关性定义重新排列实际输出；既然实际响应可缺项，也需要用供应商约束和单测检查它是否恰好覆盖全部位置，而不是从返回类型有固定长度推断服务永远不丢评。

### 文本、请求和索引如何一一对应

`getScore` 先分配长度与 `in` 相同的 `documents`，再逐条找与 `rankProperty` 完全相等的属性名。名字比较是精确的一级字段名；即使通用网络接口后来覆盖参数校验范围，`rank_result.go` 的抽取本身没有自动拼合多个字段或去重，重复出现的同一文本也不会因此共享一个模型分数。值能转成字符串时写入原位，否则是空串。这一过程使用检索层取回的对象，非空属性已在命中中；重排不绕过字段投影。

Cohere 适配器 `New` 初始设 `maxDocuments: 1000`。`Rank` 用 `chunkDocuments` 按该大小切批，使用容量为 `_NUMCPU` 的并行 goroutine 组逐块 `performRank`。结果数组按块索引保留位置，因此请求完成先后与结果还原顺序不是一回事。每块 `performRank` 带上原查询和模型，把该块文档构造为 `RankInput{Documents, Query, Model, ReturnDocuments:false}`，然后解析 [RankResponse 的候选评分](<../../../D:/opensource-repos/vector/weaviate/modules/reranker-cohere/clients/ranker.go>)。通用层没有直接要求每家重排 API 都支持一万条；实际长度还受服务模型、请求额度和部署限制。

### 供应商索引是分块内的索引

响应解出的 `Result` 有 `Index`、`RelevanceScore`，还有 `Document` 文本。Cohere `toDocumentScores` 以这块的字符串为底，将每个结果放到 `documentScores[result.Index]`；它把分数配回该块输入的位置，随后 `toRankResult` 拼接各块分数切片，保留调用方原全文顺序。*分块返回的 Index 是局部输入位置，不能当成整个数据库的键*。若每家适配器在重复文本、缺项、乱序项等异常上更严格，也应检查其专门解析，而不是从这里的普通 200 响应推断。非 200 响应、解析失败或分块错误会作为错误返回，重排 Provider 给错误加 `client rank` 前缀，不再继续用这个失败响应排序。

### 结果写入与稳定排序

收到结果后，`getScore` 依次为每条命中建立 `AdditionalProperties` 并写入 `rerank` 单元素数组，元素内含 `Score: &result.DocumentScores[i].Score`。这要求客户端分数与输入对齐。随后 `sort.SliceStable` 用这些分数严格降序比较。同分的相对顺序取决于排序前的序列以及稳定排序行为；重排器没有额外按句向量距离、ID 或随机系数继续打散。`Score` 是 `float64`，比较没有先量化到小数位，所以展示时的四舍五入不能代替内部相等。

函数原地重排 `in`，返回同一组对象；附加属性只承载本次 `rerank` 的结果。它是查询末端的重新排序而不是新增带分数的独立数据表，不会把新分数永久存进对象或更新 HNSW 邻居。调用前若有既有 `rerank`，会被本函数的新值覆盖；分数的查询来源和字段名才是这次请求明确记录的 context。

### API 校验与模块执行的多入口

`Params.Validate` 抓住纯空白查询、无对应一级属性或字段类型不受支持这样的问题。源码注释明确 gRPC 搜索会在搜索前验证，使失败不依赖有未命中；`getScore` 的“找不到就打空文本”保护则是 GraphQL 路径上的执行行为。不能只看到结构验证失败就误以为所有入口都会先验证，也不能看到空值可传就误以为外部重排器会把库内字段替它补回来。实际请求应在自己的入口核对设置格式、查询和属性，不把无效重排结果作为沉默成功。

`AdditionalProperties` 把 `ReRankerProvider` 提供给通用模块层。它按类配置和模块名选定能力，`additionalExtend` 对选出的函数执行并检错；附加字段处理完后才轮到其它字段或生成。与向量器相比，重排本身既不产生入库向量，也不决定是否在写入阶段存储某种新嵌入。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="weaviate-reranker-candidate-machine" data-kind="step-machine" data-title="从粗搜页面到按重排分数返回"></figure>

设想粗搜之后，当前页按旧顺序是 `[A,B,C,D]`。一段操作开始前，`A` 可能有旧的粗搜距离，页面被转入一份包含原对象与附加属性的内存结果切片；不是把集合里的索引列表先永久改掉。

1. **确定可评的候选。** Explorer 已有来自某个搜索的 `in`；固定的粗搜限制、过滤、多样化等可能已减少这个切片。重排参数中的 `property` 指定文本，查询文本留在 `query` 中；`getScore` 为此页采样文本，而不是只评第一条或某一页外的更多候选。
2. **取得逐条相关度。** 客户端保留原文档位置，返回 `DocumentScores`。例如本页示例中粗搜顺序的 `B` 得 8，`D` 得 9，这只是形象演示的无单位算例，并非模型输出。扩充候选或更换文本等操作最好用一致的查询重测；在算法评估中，如果标签集和候选池随调参一起改变，新得分也不表示单纯的重排效果。实际本地代码不内置在线学习或自动微调，适配器只完成本次请求。
3. **附分并重排。** 若 `D` 与 `B` 获得最高重排分，且 `D` 略高，新序列是 `[D,B,……]`，每条得到相应分数。同分条目的相对位置由稳定排序保护，不会由 Go 的并发块执行时间决定。新增 `rerank` 信息并不删掉先前的候选。
4. **后续附加或响应取用。** 后续生成若同次请求也启用，`generate` 以这个新切片和顺序组装上下文。只想看粗搜的分数时，要回到另一个不带重排的查询，不能用新附加字段精确重算被舍弃候选的原距离。若本次重排调用返回实际 error，会从扩展冒出，不会在 `getScore` 内变成成功与空回答。

这里的所有变化发生于一次已选检索结果的组装：`getScore` 没有将任何人物的记录覆盖成得分文本，只向对应结果写上 `rerank`，然后换掉了内存切片的排列。如果重排条件没配置好，它可能提前失败，原来的库内对象和向量仍旧存在于查询前所在位置；要恢复原来的候选顺序，可重新做类似的粗搜。另一次查询不保证因为不同时间的数据更新返回同一组对象，因此恢复排序也应关注数据版本与请求条件，而不只是假定用的是同一份快照。

## 关键取舍

- **候选数与成本是不同侧面的约束。** Reranker 一次评的文档越多，结果集通常更有挑选空间；但在均有真实服务调用时，输入条数越多，模型读取上下文通常越多。批大小本身不超过分块上限只限制一个块，不保证总成本线性于用户最终接收条数；客户端多块还扩大并发。
- **小候选大候选都有取舍。** 为了让重排覆盖更多候选，可以把已选过滤与原始检索候选设置按入口区分开；这不是把 `limit` 设无限或关闭截断。更优势的分数集依赖候选质量，更多候选也可能给低分噪声换得更大位置，不能从“top(n) 单调无降”推断服务质量必然改善。
- **多建一次模型服务不总是更慢。** 第一次向量召回可以只拿候选，重排再评查询与文本；若本来需要高质量定位，粗搜的向量索引和重排器的推理资源分别配置。重排成本必须留给有明确需要的查询，而不是把所有纯计数也拖入外部服务。
- **外部排序后仍要守业务不变量。** 分页位置、去重、多租户隔离和内容可读性由候选查询和后续处理决定；重排不会补回一个从未召回的绝佳文档。供应商异常应明确向调用者反馈失败。

## 边界与常见误解

**“分越大越值得生成”不是同一条源码保证。** 分数来自不同的适配器，数值区间未必都可略过归一化直接互相比较。`getScore` 在同一候选评分结果中降序排序；它不把所有模型的绝对分数映射成统一概率。也只有选的候选在 `documents` 中，才能被再判定。

**“模块没启用”和“模型没召回”不是同一错误。** 未启用描述类/请求未选到重排能力，`in` 仍由前面的处理生成，没有匿名客户端补上重排；若粗搜得零条，`getScore` 提前返回，外部重排器不会收到空数组。上了重排模块之后，并没有把普通检索停掉；启用能力和使用能力是两层条件。

**通用验证接受一级文本与 blob，不代表读到了理想上下文。** 评估适合用一句可读告警作为正例，将无关记录的字段标为负例，检查指标是否仅因取更多候选而变；不能从本页推出任何固定质量增量。重排器处理的是请求生成的分数，无法替代独立质量评测。通用取文本方法亦没有把图像语义输入标准化，客户端是否具有图像重排能力需逐支验证。

**并非所有“二次打分”都在这一层。** 向量查询内部自己的压缩重评分、放大重评分的 overfetch，和这里的 `reranker-*` 外部模型重排位于不同路径，参数与分数结构不一致。前者是向量索引的一部分，后者接受字符串候选并走可替换的能力模块。不能把设置相邻的两个 `limit` 误当作同一种池大小，也不能在给定通用接口下声称自带在线学习。

**“命中顺序改变”不等于“改掉所有排序”。** `rerank` 能改返回的序列，但业务端可能还会按时间或其它排序字段整理数据。如果查询入口已经走另一种聚合、分组或选择流程，应按实际入口确认重排属于哪一步；源码的几条扩展调用点并非声称每个 REST、GraphQL、gRPC 查询的组合都自动产生同样的调用次数和排序机会。

## 源码落点

- [重排适配接口和参数函数](<../../../D:/opensource-repos/vector/weaviate/usecases/modulecomponents/additional/rank/rank.go>)：`ReRankerClient`、`ReRankerProvider`、请求解析和回调入口。
- [参数与合法性](<../../../D:/opensource-repos/vector/weaviate/usecases/modulecomponents/additional/rank/rank_params.go>)：`Params`、`Validate`、提取一级属性；[结果和排序](<../../../D:/opensource-repos/vector/weaviate/usecases/modulecomponents/additional/rank/rank_result.go>)：`getScore`。
- [重排候选之间的调度](<../../../D:/opensource-repos/vector/weaviate/usecases/modules/modules.go>)：`additionalExtend`、`orderAdditionalParameters`、`classAdditionalProperties`。
- [搜索过程中的重排时机](<../../../D:/opensource-repos/vector/weaviate/usecases/traverser/explorer.go>)：`searchForTargets`、普通列表入口和 MMR 后的页切片。
- [Cohere 重排适配器](<../../../D:/opensource-repos/vector/weaviate/modules/reranker-cohere/clients/ranker.go>)：`Rank`、分块、请求、分数还原。

## 参考

<figure class="wiki-viz" data-viz="weaviate-reranker-tradeoff-plot" data-kind="curve-plot" data-title="只增加候选时：质量不可外推，成本有明确趋势"></figure>

- [模块提供者与附加能力定义](<../../../D:/opensource-repos/vector/weaviate/entities/modulecapabilities/module.go>)及[通用附加属性扩展点](<../../../D:/opensource-repos/vector/weaviate/entities/modulecapabilities/additional.go>)可核对注册关系的类型基础。
- [Cohere 模块构造](https://github.com/weaviate/weaviate/blob/main/modules/reranker-cohere/module.go)解释它为何是本页的重排模块而非向量器；[评分单测](https://github.com/weaviate/weaviate/blob/main/modules/reranker-cohere/clients/ranker_test.go)可按具体响应对照分块还原。
- [重排参数测试](https://github.com/weaviate/weaviate/blob/main/usecases/modulecomponents/additional/rank/rank_params_test.go)、[Provider 测试](https://github.com/weaviate/weaviate/blob/main/usecases/modulecomponents/additional/rank/rank_test.go>)和 [MMR 后排序测试](https://github.com/weaviate/weaviate/blob/main/usecases/traverser/explorer_selection_coverage_test.go)提供可复核的输入边界。

上方曲线只有候选模型和归一化相对单位，不是某家模型的基准结果；实际端到端结果需按相同标注规则和固定查询重测。

## 与主核 / AI 的关系

主核先通过倒排、向量或混合路径产生命中，重排层让跨编码语言模型重新理解问题与候选。它与生成式回答共处查询的附加属性阶段，前者改顺序，后者写文本；与嵌入向量器共处模型扩展生态，前者不把分数灌回向量索引。可选的重排信号能被同次生成看见，却不控制人工质量控制或证明答案引用；接入外部模型时，候选文本会离开数据库边界，生产中需按数据范围设置权限、超时和失败策略。同一页展示的只是重排路径，不将更宽的模型语义能力当作数据库自身的文本事实。

<figure class="wiki-viz" data-viz="weaviate-reranker-off-branch" data-kind="flow-chart" data-title="未请求重排与请求后的命中路径"></figure>
