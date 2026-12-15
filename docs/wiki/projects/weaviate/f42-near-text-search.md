---
project: weaviate
feature: near-text-search
title: 近文本查询nearText：概念向量与语义检索
page_type: feature
schema_version: 2
refs:
  - path: entities/searchparams/retrieval.go
    symbols: [NearTextParams, ExploreMove, ObjectMove, Values, TargetVectors]
  - path: adapters/handlers/rest/search/request.go
    symbols: [buildNearTextParams, parseNearText, parseQuery, checkVectorizer]
  - path: adapters/handlers/graphql/local/common_filters/nearText.go
    symbols: [ExtractNearText, extractMovement]
  - path: usecases/modulecomponents/arguments/nearText/param.go
    symbols: [NearTextParams, ExploreMove, Validate, SimilarityMetricProvided]
  - path: usecases/modulecomponents/arguments/nearText/searcher.go
    symbols: [Searcher, vectorForParams, VectorForParams, vectorFromNearTextParam, vectorFromValuesAndObjects]
  - path: usecases/modulecomponents/arguments/nearText/searcher_movements.go
    symbols: [movements, MoveTo, MoveAwayFrom, multiplier]
  - path: usecases/traverser/near_params_vector.go
    symbols: [vectorFromModules, targetFromModules, validateNearParams]
  - path: usecases/modules/modules_generic.go
    symbols: [vectorFromSearchParam, crossClassVectorFromSearchParam, vectorFromInput]
---

# 近文本查询nearText：概念向量与语义检索

## 先讲个场景

你在一个技术文档库里搜「怎么让数据库挡住带病毒的样本」。库里有一篇文章标题是「反恶意软件扫描与隔离区」，通篇没有一个字是「病毒」，也没有「挡住」这个词——它用的是 malware、quarantine、detection。纯关键词搜索会把这篇文档漏掉，而你的用户真正想找的就是它。于是你改用 `nearText`，把这句话当概念交上去，引擎把它变成一个向量，再拿这个向量去和库存向量比相似度，那篇文章就被召回回来了。

这件事在 Weaviate 里分成两个截然不同的阶段。**第一阶段是"文本变向量"**：`nearText` 把 `Values`（概念数组）交给向量化模块，模块调自己的嵌入服务算出查询向量，如果带了 `moveTo` 或 `moveAwayFrom`，还要把方向向量做一次线性推移。**第二阶段是"向量找邻居"**：得到的向量被塞进 `dto.GetParams` 的 `VectorIndexParams` 之外的位置——准确说是 `ModuleParams["nearText"]`，由 `Explorer` 的 `nearParamsVector` 解析出来，再走和 `nearVector` 完全一样的近邻搜索链路。换句话说，`nearText` 不是一套独立的搜索算法，它只是 `nearVector` 前面加了一层"把文字翻译成向量"的包装。这一页讲清这层包装做了什么、没做什么，以及它和关键词检索到底互补在哪里。

<figure class="wiki-viz" data-viz="weaviate-neartext-vectorize-step" data-kind="step-machine" data-title="nearText 从文本到向量再到图搜索的推进过程"></figure>

## 一句话职责

`nearText` 把 `concepts` / `query` 里的文本经向量化模块的 `VectorForParams` 转成查询向量，支持用 `MoveTo` / `MoveAwayFrom` 对向量做方向推移，把结果放进 `dto.GetParams.ModuleParams["nearText"]`，随后由 `Explorer` 的 `nearParamsVector.vectorFromModules` 解析该向量，余下的过滤、分片扇出、近邻搜索与归并和 `nearVector` 共用同一条链路。

## 机制是什么

### 它解决什么

**第一，让用户用自然语言表达查询意图，而不是拼关键词。** `nearText` 的输入是 `Values []string`（GraphQL 里叫 `concepts`，REST 里叫 `query`），向量化模块把这些文本变成一个语义向量。语义相近但用词不同的文档，在嵌入空间里距离近，就会被召回——这正是「同义改写」能被找到的原因。向量化的具体模型由集合配置的 vectorizer 决定，这一层不关心模型细节，只调用模块暴露的 `VectorForParams` 回调。

**第二，支持"方向性"的查询修补。** `MoveTo` 与 `MoveAwayFrom` 让用户把查询向量朝某个概念推近或推远：`moveTo: {concepts: ["fantasy"], force: 0.5}` 会让结果偏向奇幻类。实现是在算出基础向量后，把方向概念也向量化，再按 `force × 0.5` 的系数做线性组合。这个功能让 nearText 能表达"像 A 但更接近 B"这类查询，是纯关键词搜索无法表达的。

**第三，把语义检索与近邻检索统一到同一条执行路径。** 模块产出的向量最终进入 `nearParamsVector.vectorFromParams`，它根据 `moduleParams` 的名字（`nearText`）找到对应模块的搜索器，调 `VectorFromSearchParam` 拿到向量。从这一刻起，过滤位图、分片路由、图搜索、全局归并全部复用前几页讲过的机制——`nearText` 只是换了一种拿到查询向量的方式。

### 它不解决什么

**不保证召回"所有"相关文档。** 语义相近是向量空间里的距离概念，嵌入模型没捕捉到的相关性、模型训练语料之外的专有名词，照样会漏。精确匹配某个 API 名或错误码，关键词搜索仍更可靠。

**不替用户挑选向量模型。** 语义空间由集合的 vectorizer 决定；换一个模型等于换一套语义，查询向量和库存向量必须在同一空间才有意义。这一层只校验集合配了 vectorizer（`checkVectorizer`），不负责选哪个。

**不允许多向量方向推移。** `movements.MoveTo` 与 `MoveAwayFrom` 开头就检查源/目标向量是不是 `[][]float32`（多向量），是就直接返回 `ErrMultiVectorMoveTo` / `ErrMultiVectorMoveAway`——方向推移只对单向量生效。

**不把 autocorrect 带进 hybrid 子搜索。** GraphQL 解析里 `autocorrect: true` 在 hybrid nearText 子搜索里被显式拒绝（`autocorrect is not supported for hybrid nearText`），源码注释把它当作一条硬边界。

### 上下游是谁

- **入口**：GraphQL 的 `common_filters.ExtractNearText` 与 REST 的 `buildNearTextParams` → `parseNearText` 把参数解析成 `NearTextParams`（模块参数结构），塞进 `dto.GetParams.ModuleParams["nearText"]`。
- **向量化**：模块的 `Searcher.VectorSearches()` 把 `"nearText"` 映射到 `vectorForParams.VectorForParams`，后者调向量化器的 `Texts`、处理方向推移。
- **编排**：`Explorer.GetClass` → `getClassVectorSearch` → `searchForTargets` → `nearParamsVector.vectorFromModules` → `Provider.VectorFromSearchParam` → 模块的 `VectorForParams`，拿到向量后走 `DB.VectorSearch`。
- **下游**：与 `nearVector` 完全共用：`Shard.ObjectVectorSearch` 的过滤位图、`SearchByVector` 的图/暴力分叉、`Index.objectVectorSearch` 的全局归并。

<figure class="wiki-viz" data-viz="weaviate-neartext-keyword-state-diff" data-kind="state-diff" data-title="关键词精确匹配与语义召回的结果集差异"></figure>

## 数据结构长什么样

### 两套 `NearTextParams`：wire 层与模块层

`nearText` 有两个同名但不同包的结构体。一套在 `entities/searchparams/retrieval.go`，字段是 `Values`、`Limit`、`MoveTo`、`MoveAwayFrom`、`Certainty`、`Distance`、`WithDistance`、`Network`、`Autocorrect`、`TargetVectors`，主要给 hybrid 子搜索使用。另一套在 `usecases/modulecomponents/arguments/nearText/param.go`，字段几乎一样，是模块搜索器真正消费的类型，额外带 `GetCertainty()` / `GetDistance()` / `HasDistanceThreshold()` 等辅助方法与一个 `Validate()`。写页时容易把两者混为一谈：REST 的 `parseNearText` 构造的是后者，而 `Explorer.Hybrid` 的 `nearTextSubSearch` 会把前者的字段逐项抄成后者再塞进 `ModuleParams["nearText"]`。

### `ExploreMove` 与 `ObjectMove`

方向推移的参数载体是 `ExploreMove`：`Values []string`（要推向的概念）、`Force float32`（力度）、`Objects []ObjectMove`（可以用库里已有对象的向量当方向）。`ObjectMove` 用 `ID` 或 `Beacon` 指向对象，模块搜索器会用 `findVectorFn` 去库里查它的向量。这解释了为什么方向推移能"以某篇文章为中心"——它先读出那篇文章的向量，再做线性组合。

### `Searcher[T]` 与 `vectorForParams[T]`

模块搜索器 `Searcher[T]` 持有一个 `vectorForParams[T]`，后者又持有 `vectorizer`（把文本变成向量的函数）与 `movements`（方向推移器）。`VectorSearches()` 返回一个 map，键是参数名（`"nearText"`），值是 `VectorForParams` 回调。这个 map 是模块能力抽象的核心：编排层不认识任何具体模块，只按名字查回调。当有多个模块都注册了 `nearText` 时，`modules_generic.go` 的 `vectorFromSearchParam` 按目标模块名挑出对应那一个。

### 阈值字段的两种语义

`Certainty` 与 `Distance` 互斥，模块参数的 `Validate()` 会检查：certainty 与 `WithDistance` 不能同给；`moveTo.Force > 0` 时 `Values` 与 `Objects` 至少要有一个；force 越界也报错。REST 的 `parseNearText` 另做一层 HTTP 层校验：certainty 必须在 0 到 1 之间，distance 与 certainty 不能同时给。两层校验的区别在于时机——REST 层在构造参数时拒绝，模块层在真正使用前兜底。`SimilarityMetricProvided()` 把"certainty 非零或带 distance"压成一个布尔，让下游不必分别判断两个字段。值得注意的是 `Values` 是字符串切片而不是单个字符串：Swagger 2.0 无法表达"字符串或数组"的联合类型，所以即便只查一个概念也要写成单元素数组，`parseQuery` 负责把请求体里的 query 数组规范化成 `Values`。这个细节决定了"一个概念"和"多个概念"在结构上完全同形，模块搜索器一次性把所有概念喂给嵌入模型，不会逐个查询再拼接。

### `VectorSearches()` 回调表的键

模块能力抽象把"近文本"这件事收敛到一张 map：键是参数名字符串 `"nearText"`，值是 `VectorForParams` 回调。编排层不认识任何具体向量化模块，它只拿着 `ModuleParams` 的键去这张表里查函数。REST 与 GraphQL 入口都必须用同样的键写入 `ModuleParams`——`buildNearTextParams` 写的是 `map[string]any{"nearText": nearTextParams}`，hybrid 的 `nearTextSubSearch` 写的也是 `subsearchWrap.ModuleParams["nearText"]`。键一旦对不上，向量化就会被静默跳过，查询退化成无向量的普通搜索。这也是为什么源码注释反复强调 REST 解析要"与 gRPC parser 保持同步"：两条入口只要有一条写错键或漏掉字段，同一条查询走不同协议就会得到不同结果。

<figure class="wiki-viz" data-viz="weaviate-neartext-param-matrix" data-kind="matrix-grid" data-title="nearText 参数与向量模型选择的对照矩阵"></figure>

## 怎么实现的

### 第 1 步：入口解析概念数组

GraphQL 走 `common_filters.ExtractNearText`：从 `source["concepts"]` 取出字符串数组填进 `Values`，`autocorrect`、`limit`、`certainty`、`distance`、`moveTo`、`network`、`moveAwayFrom` 都是可选字段，出现时分别填值；给 `distance` 时顺手把 `WithDistance` 置为 `true`。REST 走 `buildNearTextParams`：先 `baseParams` 开一个通用参数包，`resolveSearchTargets` 解析目标向量，再 `parseNearText` 构造模块参数并写到 `out.ModuleParams["nearText"]`。两条入口的最终产物都是 `dto.GetParams`，区别只在解析路径。

### 第 2 步：校验目标向量与 vectorizer

`parseNearText` 在构造参数前先检查：certainty 与 distance 不能同时给、certainty 范围必须是 0 到 1；给了 certainty 时还要过 `CheckCertaintyCompatibility`，确认目标向量支持 certainty 语义。最后 `checkVectorizer(class, targetVectors, "near-text")` 确认集合确实配了向量化模块——没配就会得到 `ErrNoVectorizerModule` 类型的错误，REST 层把它翻译成明确的提示，让用户知道"这个集合不能做 nearText"。

### 第 3 步：模块搜索器把文本变成向量

`Explorer` 侧拿到 `ModuleParams["nearText"]` 后，`nearParamsVector.vectorFromModules` 调 `Provider.VectorFromSearchParam`（定义在 `usecases/modules/modules.go`），它经本文件里的泛型辅助函数 `vectorFromSearchParam` 找到目标模块，按参数名 `"nearText"` 取出 `VectorForParams` 回调，构造一个 `ClassBasedModuleConfig`（带 class、tenant、targetVector），然后调回调。`vectorForParams.VectorForParams` 把参数断言成模块自己的 `NearTextParams`，转给 `vectorFromNearTextParam`。

### 第 4 步：基础向量化与方向推移

`vectorFromNearTextParam` 先取 `cfg.Tenant()`，再调 `vectorizer.Texts(ctx, params.Values, cfg)` 得到基础向量——这一步是真正的嵌入模型调用，失败包成 `vectorize keywords: ...`，最终由 `modules_generic` 包成 `ErrQueryVectorization`。接着处理 `MoveTo`：当 `Force > 0` 且给了 `Values` 或 `Objects` 时，`vectorFromValuesAndObjects` 把文本概念向量化、把对象引用通过 `findVectorFn` 查出向量，合并后调 `movements.MoveTo`；`MoveAwayFrom` 同理调 `MoveAwayFrom`。推移完的向量替代原向量继续往下走。

### 第 5 步：方向推移的线性代数

`movements.MoveTo` 用固定系数 `multiplier = 0.5`：`out[i] = source[i] × (1 - force × 0.5) + target[i] × (force × 0.5)`。它先检查源和目标是不是多向量、长度是否相等、force 是否在 0 到 1 之间，任一不满足就报错。`MoveAwayFrom` 的公式是 `out[i] = source[i] + force × 0.5 × (source[i] - target[i])`——把源沿"远离目标"的方向外推，force 只要求非负。两个公式都用 0.5 作系数，源码注释明确这是为了让两种推移"公平"可比。

### 第 6 步：向量进入统一的近邻链路

拿到查询向量后，`nearParamsVector.vectorFromParams` 把它返回给 `searchForTargets`，后者连同过滤、分页、目标向量组合一起交给 `DB.VectorSearch`。从这里开始，执行路径与 `nearVector` 完全一样：`extractDistanceFromParams` 提取阈值、`Index.objectVectorSearch` 做分片扇出、`Shard.ObjectVectorSearch` 先建过滤位图、`SearchByVector` 在图搜索与暴力扫描间选择、最后全局排序截断。这层复用是 nearText 设计上最省事的地方：它只需要负责"产出向量"，不需要懂索引。

### 第 7 步：certainty 在结果里的回写

查询完成后，结果对象的 `Certainty` 需要被算出来。`nearParamsVector.extractCertaintyFromParams` 在 hybrid 场景下会读 `NearTextParams.Certainty`，或按 `WithDistance` 用 `additional.DistToCertainty(Distance)` 把距离翻回 certainty。普通 nearText 路径则由模块扩展与结果装配阶段处理。这保证了用户无论用 distance 还是 certainty 提交查询，拿回的结果里都能带上可比的相似度描述。

## 一次操作里数据怎么变

一次 `concepts: ["数据库如何过滤过敏样本"]`、`moveTo: {concepts:["安全"], force:0.5}`、`limit: 5` 的查询：

| 阶段 | 数据结构 | 关键点 |
|---|---|---|
| 入口 | `NearTextParams{Values:["数据库如何过滤过敏样本"], MoveTo:{Force:0.5}}` | 文本还是文本 |
| 模块解析 | `ModuleParams["nearText"] = *nearText.NearTextParams` | 参数进编排层 |
| 基础向量化 | `vector = Texts(Values, cfg)` | 768 维向量 |
| 方向推移 | `moveVec = Texts(["安全"])`, `vector = MoveTo(vector, moveVec, 0.5)` | 每维按公式加权 |
| 近邻搜索 | `SearchByVector(ctx, vector, k, allowList, params)` | 走 f41 同一条路 |
| 结果装配 | `search.Result{Dist, Certainty}` | 距离翻回 certainty |

### 语义召回与关键词召回为何互补

关键词搜索靠倒排索引精确匹配词元：搜「病毒」只召回文本里出现「病毒」的文档。语义搜索靠向量距离：搜「挡住带病毒的样本」可能召回「恶意软件隔离区」——两个句子没有共享关键词，但嵌入向量相近。两者互补的根源在于它们编码的信息不同：倒排索引编码"写了什么词"，向量编码"表达什么意思"。这也是 f40 的 hybrid 要把两路结果融合的理由——单靠任一路都有系统性盲区。

### force 系数对结果的影响

`MoveTo` 的系数是 `force × 0.5`，所以 `force = 1` 时源向量与目标向量各占 50%——即便用户给最大力度，也不会把查询完全推成目标概念。`MoveAwayFrom` 的 `force = 1` 则把源向量沿反方向外推 50% 的差值。理解这个系数很重要：force 不是"混合比例"，而是"推移强度"，最大值也只推一半。

### 多向量场景的边界

如果集合的目标向量是多向量（如 ColBERT 式每 token 一个向量），`movements.MoveTo` 检测到 `[][]float32` 会立即返回 `ErrMultiVectorMoveTo`。也就是说 nearText 的多向量检索仍然可用（模块会返回多向量），但方向推移功能在多向量上被明确禁用——这是一个容易踩的边界。多向量检索本身走 `SearchByMultiVector`：先按 muvera 编码器把多向量压成单向量做粗召回，再对候选做 late interaction 精确重排；这条路径与方向推移无关，所以禁用推移并不影响多向量召回能力。

### 查询向量空值的兜底

模块搜索器返回的是泛型向量 `T`（`[]float32` 或 `[][]float32`），但编排层 `DB.VectorSearch` 还有一道独立检查：`isEmptyVector` 为真时直接退化成 `db.Search`，不进任何向量索引。这意味着即便 nearText 成功向量化，如果结果是空向量（比如某些模块对空输入返回零向量），查询也会安静地走普通对象搜索而不是报向量维度错误。理解这道兜底，才能解释"为什么我给了 nearText 却拿到了未按相似度排序的结果"这类现象——先看向量化是否真的产出了非空向量。

## 关键取舍

**包装层而非新算法。** nearText 只负责产出向量，搜索复用 nearVector 的链路。好处是两种查询的过滤、分片、排序行为完全一致；代价是召回能力上限由嵌入模型决定，引擎层无法补救。

**概念数组而非单字符串。** `Values []string` 允许多个概念一起向量化，模块把它们一次性喂给嵌入模型。这比逐个查询再合并向量更有语义一致性，但也意味着调用方要把查询拆成合适的概念粒度。

**方向推移用固定 0.5 系数。** 简单、可预测，且对 moveTo/moveAwayFrom 对称；代价是 force 不是直观的混合比例，用户需要理解"最大只推一半"。

**certainty 与 distance 互斥且分层校验。** REST 层做 HTTP 语义校验、模块层做运行时兜底，两道闸避免矛盾阈值流进向量搜索；代价是同一个约束写两遍，改一处要同步另一处。

## 边界与常见误解

**误解一：以为 nearText 会做关键词匹配。** 它把文本向量化后做近邻搜索，不做任何词元精确匹配；要关键词命中请用 BM25 或 hybrid。

**误解二：以为 nearText 是一套独立搜索算法。** 它只是 nearVector 前面的一层"文本变向量"包装；拿到向量后的过滤位图、分片扇出、图搜索与全局归并完全一致。

**误解三：以为 moveTo 的 force 是混合比例。** 公式里 force 乘了固定的 0.5，即便 force=1 也只是各占一半；它表达的是推移强度而非占比。

**误解四：以为方向推移能用在多向量上。** `movements.MoveTo/AwayFrom` 遇到 `[][]float32` 直接报 `ErrMultiVectorMoveTo/Away`。

**误解五：以为换向量模型只是调参数。** 模型决定语义空间，查询向量与库存向量必须在同一空间；换模型意味着重建整个集合的向量，等于换了一套语义。

**误解六：以为 `entities/searchparams.NearTextParams` 和模块里的 `NearTextParams` 是同一个。** 它们是不同包里的两个结构，字段相近但用途不同——前者给 hybrid 子搜索，后者给模块搜索器消费，hybrid 路径还要逐字段转换。

**误解七：以为 hybrid 的 nearText 子搜索支持 autocorrect。** `ExtractNearText` 里 `autocorrect: true` 被显式拒绝，这条边界容易被忽略。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `entities/searchparams/retrieval.go` | `NearTextParams` | hybrid 子搜索的概念参数载体 |
| `adapters/handlers/rest/search/request.go` | `buildNearTextParams` / `parseNearText` | REST 入口解析与 vectorizer 校验 |
| `adapters/handlers/graphql/local/common_filters/nearText.go` | `ExtractNearText` | GraphQL 入口解析概念与方向参数 |
| `usecases/modulecomponents/arguments/nearText/param.go` | `NearTextParams` / `Validate` | 模块参数结构与运行时校验 |
| `usecases/modulecomponents/arguments/nearText/searcher.go` | `vectorFromNearTextParam` | 文本向量化与方向推移的编排 |
| `usecases/modulecomponents/arguments/nearText/searcher_movements.go` | `MoveTo` / `MoveAwayFrom` | 线性推移公式与多向量拒绝 |
| `usecases/traverser/near_params_vector.go` | `vectorFromModules` | 把模块产出的向量接入近邻链路 |
| `usecases/modules/modules_generic.go` | `vectorFromSearchParam` | 按参数名与模块名定位搜索器回调 |

## 参考

- [Weaviate 文档：nearText 语义搜索](https://docs.weaviate.io/weaviate/search/similarity#near-text)：从用户视角看 concepts、moveTo 与 distance 的写法。
- [Word2Vec 论文：Efficient Estimation of Word Representations in Vector Space](https://arxiv.org/abs/1301.3781)：语义向量"意思相近则距离近"这一前提的经典来源。
- [Weaviate 源码：nearText 参数模块](https://github.com/weaviate/weaviate/tree/main/usecases/modulecomponents/arguments/nearText)：`vectorFromNearTextParam` 与 `movements` 的权威实现。

## 与主核 / AI 的关系

nearText 是 RAG 查询侧最常见的入口：用户用自然语言提问，系统把它变成向量去召回。这一页给 AI 工程三条可迁移经验。其一，**语义检索的本质是"换一种表示再复用近邻"**——把文本翻译成向量的那一层可以替换（不同嵌入模型），后面的过滤与搜索骨架不动，这正是主核"模态 adapters + 统一检索核"的思路。其二，**方向推移是可解释的线性操作**——`source ± force×0.5×(target-source)` 让用户能用概念给查询"纠偏"，比黑盒 rerank 更好调试。其三，**语义与词法是互补而非替代**——理解 nearText 只召回语义相近、漏掉精确词命中，才能设计出 hybrid 这样的双路融合；agent 在检索 API 名、错误码这类精确信息时应主动切到 BM25 路。
