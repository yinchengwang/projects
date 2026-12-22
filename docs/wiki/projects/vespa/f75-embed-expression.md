---
project: vespa
feature: embed-expression
title: EmbedExpression：从文本值到张量值的嵌入算子
page_type: feature
schema_version: 2
refs:
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/EmbedExpression.java
    symbols: [EmbedExpression, BatchKey, EmbedInput, requestedEmbedderId, setStatementOutput, validateInputAndOutput, validTarget, embedSingleValue, embedArrayValue, embedArrayValueToRank2Tensor, embedArrayValueToRank2MappedTensor, embedArrayValueToRank3Tensor, embedWithDynamicBatching, executeBatch, combineBatchContexts, createEmbedderContext, filterBlankTexts]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/Components.java
    symbols: [Components, Selected, failingComponent, validComponents]
  - path: linguistics/src/main/java/com/yahoo/language/process/Embedder.java
    symbols: [Embedder, Batching, batchingConfig, FailingEmbedder, InvocationContext, Context]
  - path: docprocs/src/main/java/com/yahoo/docprocs/indexing/ScriptManager.java
    symbols: [ScriptManager, createScriptsMap, OutputFieldNameExtractor, setStatementOutput]
  - path: docprocs/src/main/java/com/yahoo/docprocs/indexing/IndexingProcessor.java
    symbols: [IndexingProcessor, toMap, processDocument]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/Expression.java
    symbols: [Expression, execute, isMutating, getInputType, getOutputType]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExecutionContext.java
    symbols: [ExecutionContext, resolveLanguage, detectLanguage, getDeadline]
  - path: docprocs/src/main/java/com/yahoo/docprocs/indexing/DocumentScript.java
    symbols: [DocumentScript, resolve, execute]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/StatementExpression.java
    symbols: [StatementExpression, resolveForwards, resolveBackwards]
---

# EmbedExpression：从文本值到张量值的嵌入算子

## 先讲个场景

接入一个没有现成向量的文档流：输入里有商品标题和分段的详情说明，想先由嵌入组件算出向量，再写进一个张量字段。作者在索引语句里写出 `input title | embed my_embedder | attribute embedding` 的形态。直觉上，这只是把一段文字交给一个外部模型。对部署而言，真正需要分清的是谁执行，执行什么，以及结果何时成为可以抽取的字段值。同一段脚本可以在另一环境做类型检查，却没有那个模型；也只允许输入短标题的字段，不允许整份字符串数组。

这页沿 `EmbedExpression` 的来源追踪。它属于 Vespa 的索引语言，不是查询表达式或排序算子的通用基类。算子负责调用约定、形状检查、上下文与批处理；真正的语料建模算法与推理服务由 `Embedder` 组件承担。向量写入后的普通张量属性，也不等于已经自动挂接了某个最近邻图索引。

## 一句话职责

`EmbedExpression` 把当前字符串值或字符串数组值送入已选中的 `Embedder`，把返回的一个或多个 `Tensor` 组装为目标形状的 `TensorFieldValue`，放入当前执行上下文。显式指定候选名可让组件选择在装配期确定；执行时，字面量当前值仍须是真字符串或字符串数组，类型声明正确不能替代运行时值检查。

## 机制是什么

### 嵌入不是把字符串字段改成张量字段

输入用 `input` 从文档字段取到一个 `FieldValue`，产生算子消费的当前值。`embed` 通过 `context.setCurrentValue(new TensorFieldValue(output))` 换掉当前值，不在这里调用字段写入器。要保存产出，还需后续的字段操作，例如把当前值写进目标属性字段。脚本中的输出目标也不同于组件上下文的 `destination`：前者为模型调用提供来源标识，后者由 `attribute` 等输出节点落到结果文档。如果只做转换而不安排消费，不能认为输入字段被原地改型，或向量已经落盘。

### 两种调用方式都不能跳过形状检查

`validateInputAndOutput` 分别核对输入与输出，再核对二者的匹配关系。允许的输入是字符串和嵌套类型可赋给字符串的数组；允许的模型输出包括一维 indexed 或 mapped 张量、带一个 indexed 维的 mixed 二乘三维，以及二维 mapped 张量。数组模型输出到 `ArrayDataType` 目标时，这个类把规则映射到张量；保存为张量值的实际产物仍由下层构造，不由 `validTarget` 这个方法的名字臆测为“所有二维张量都行”。字符串要配一维，或只有一个 mapped 维的二维；数组要配至少有一个 mapped 维且秩大于一的结果。需要输入元素维的映射时，算子把输入下标保留为标签，避免只把几段向量简单串成无序数组。

### 三种上下文，而非一张全局缓存

`ExecutionContext` 的 `currentValue` 管单条语句的值流；其中 `variables`、`fieldValues`、`cache` 分别是变量、文档读写适配与对象缓存。`EmbedExpression` 的 `createEmbedderContext` 从执行上下文取得语言、缓存和组件名，向模型抛出请求上下文。语言候选取已指定或已探测到的值；没有语言学组件时 `resolveLanguage` 返回英语。这是算子向组件提供的信息，不表示任意模型必然按同一规则检测语言。显式分配的 `languageCode()` 也只约束键，不必由某种调用器重新推断。

## 数据结构长什么样

| 类或成员 | 源码中的形状 | 读者应怎样理解 |
|---|---|---|
| `linguistics` | `private final Linguistics` | 用于语言解析的注入依赖；构造器保存引用，执行时才需要它 |
| `embedder`、`requestedEmbedderId` | `private final String requestedEmbedderId`，以及 `Components.Selected<Embedder>` | 前者保留脚本名字，后者保存选用组件、构造时确定的调用参数。注释说明在 `config-model` 中选中组件可能与请求名字不同 |
| `batcher` | `DynamicBatcher<BatchKey, EmbedInput, Tensor>` 或 null | 带接收器的构造器在启用批处理时创建；无接收器的构造器设为 null，不应假设它仍能攒批 |
| `batchSize`、`batchQueueTime`、`batchCount` | `Gauge`、`Gauge`、`Counter` | 由传入的 `MetricReceiver` 声明，记录批级大小、队列等待与批数，不是模型内部延迟表 |
| `destination` | `private String destination` | 保存 `documentType.getName() + "." + field.getName()` 形式的来源标识，构造阶段可以暂时未设 |
| `BatchKey` | `record BatchKey(String destination, Language language, TensorType targetType)` | 对攒批请求分组时，同时考虑目标标识、语言、张量类型 |
| `EmbedInput` | `record EmbedInput(String text, Embedder.Context context, long enqueuedAtNanos)` | 将实际调用文字、模型上下文和入队时间放在一起，不存整个原文档 |
| `Batching` | `record Batching(int maxSize, Duration maxDelay)` | 模型侧声明的批配置；`isEnabled()` 需要 `maxSize > 1`，`of` 还会排除零或负延迟 |

这里的字段与调用参数有不同寿命。`Components.Selected` 内有 `id`、`component` 与不可变的 `arguments` 列表，参数首先用来选择处理方式，并不逐次从脚本语法重新解析。例如数组嵌入二维 mapped 或三维张量，会从参数取输入元素对应的外层标签；二维/三维的检查分别要求参数数目为一，并核对该名称在 mapped 维里存在。`EmbedExpression` 的 `toString` 是 `"embed" + embedder.argumentsString()`；它通过所选组件的相等性判断，而不是只保留一个可变的内嵌结果数组。结果每执行一次即生成一个局部 `Tensor`，然后包装成 `TensorFieldValue`，不是这个表达式对象的成员，也不应被当作跨文档固定缓存。

**选择对象里的失败替身。** `Components.Selected` 允许不需要显式选名，`EmbedExpression` 传入的 `noIdIsAllowed` 为真。候选多于一个却无选名，或选名不在候选表里，它通过 `failingComponent` 留下会失败的实例。这与立刻根据语法抛出所有错误不同。`Embedder.FailingEmbedder` 在真正调用时抛 `IllegalStateException`，默认消息是未配置；在测试替身场景，名字可以出现却仍没有可用模型。`EmbedInput` 与 `BatchKey` 中的 `Embedder.Context`、`TensorType` 是引用记录，不能据记录声明就把它们当成深拷贝的隔离案卷。反过来，执行上下文即将传给模型的那个缓存是对象引用；一部分组件可以复用其中已有结果，另一部分未必使用该缓存。

<figure class="wiki-viz" data-viz="vespa-embed-binding" data-kind="graph-relate" data-title="嵌入语句与可替换的组件绑定：字段、算子、调用上下文与真正输出各有归属"></figure>

## 怎么实现的

### 装配期传入组件表，算子不探测模型服务

解析并构造语句的路径在 `ScriptManager`。它从解析上下文取得 `embedders` 映射，该表来自 `IndexingProcessor` 注入的 `ComponentRegistry<Embedder>`；构造路径将组件标识转成字符串键，并带有 `DefaultEmbedderProvider` 的选择逻辑。解析器把选中的组件映射传给 `EmbedExpression` 的构造，后者由 `Components.Selected` 按名字解析；它不再自己扫描配置文件或连接服务。第二阶段若带 `MetricReceiver`，构造器从选中组件读取 `batchingConfig()`，常用默认是没有启用批处理。拿不到接收器时，还要保留一条关闭攒批但仍可执行的嵌入路径。

构造脚本之后，`ScriptManager.createScriptsMap` 对每条语句抽输出字段，调用 `statement.setStatementOutput(documentType, documentType.getField(outputFieldName))`。`EmbedExpression.setStatementOutput` 因此记下模型调用的来源名。注意一个事实：这个钩子的实现只设置 `destination`，不在那里绑定 `outputType`。张量目标形状是类型解析和语句上下文给出的；配置的字段名属于语义定位，真正来源在脚本扫描中填写，不能假定独立创建一个算子、仅传一个 embedder id 就已完成这一阶段。

### 先两向推导，再恢复启用的模型调用

算子声明嵌入的输出不能只从输入决定：同一个字符串在不同目标类型下可被表达成不同形状；输入也不总能由单个任意输出类型决定。所以 `setInputType` 把外部给出的输入交给父类及 `validateInputAndOutput`，返回查到的输出；`setOutputType` 借助父类检查字符串能否赋给 `TensorDataType.any()` 并回查输入，再校验两者。`StatementExpression` 的外部类型解析会正向走一遍，反向走一遍，最终在 `doResolve` 调用每个节点的 `resolve`。这是对预先声明的类型做一致化，**不是把测试句子的向量预先算好供以后所有文档复用**。`DocumentScript` 的构造器调用 `expression.resolve(documentType)`；索引文档本身仍需应用脚本执行。

执行时 `Expression.execute` 的通用门槛先看 `requiresInput()` 与当前值是否存在；嵌入的 `doExecute` 又对 null 当前值直接返回。一维非空字符串由 `embedSingleValue` 交给 `embed`，空白字符串在调用前返回空的 `Optional`；数组包装由 `embedArrayValue` 处理，先清掉空白元素但留下原下标。数组为空或全空白时，构造器结果成为空张量值再放入上下文；这与标量空白或直接缺值是不同路径。不能因为最终都不调用模型，就笼统认为每条空输入都被写成同一种结果。

### 一次模型调用：从字符串走到尺寸相符的结果

字面量字符串跨过 `DataType.STRING` 分支后，`embed(input, targetType, context)` 看 `batcher`。没有批处理时仍先解析语言，构造 `Embedder.Context`，再直接调用组件单串接口。批处理则不立即调用，把输入及其入队时间交给攒批器。两项都会转发请求者的截止时间（若存在）并翻译特定的过载、超时和无效输入异常；不要把它们扩展成对所有运行时异常的分类承诺。`isMutating` 从表达式基类继承为真，数组嵌入会改当前值；仅调用而没有下游消费者，仍不会自动给目标文档字段写值。

`embedBatch` 有一条不同于攒批器的路径：一个文档的字符串数组先取出非空子项，一次调用 `embed(List<String>, Context, TensorType)`（经 `invokeEmbedder`）。`Embedder` 的组级方法有默认逐个调用串级方法的实现，具体组件可以覆写以获得联合处理。因而参数里的数组在一次文档调用中只有一张元素对应列表，并不意味着内部只向外部服务发出一个请求。数组方法也没有因为存在 `batcher` 就被全部改走它；批与多值文本是嵌套的两个层次。调用结果再按目标类型写入单值张量、mapped 二维张量或高秩张量；计算复杂度或供应商层面是否真正批处理，不由此处的接口签名决定。

### 输入数组的下标是标签，不是随便能丢弃的位次

对两种二维 mapped 结果，代码先保留原数组下标及文字。每个非空子文本得到一个张量，再沿已有 mapped 维复制标签，把外层输入维标为原下标。三维张量则先构造内部类型：内 mapped 维加结构体目标中的 indexed 维；模型返回张量后，对每个 cell 同时写外层输入维、内层 mapped 维、indexed 维。这样可以留出中间空位，而不压缩原下标。

需要区分“一个输入内部有多个值”与“数组里的多段文本”这两种 mapped 形状。对于带一个 indexed 子空间的二维 mixed 目标，`asIndexed1d` 校验返回对象是秩一 `IndexedTensor`，且维度确实为 indexed；随后按 dense subspace 的直接索引写格子。若返回类型变了，错误在这里出现，不能经过隐式转换后声称任意格式都可拼成目标张量。形状验证与运行时单段结果检查并存，恰好各有覆盖范围。

### 语言、截止时间和目标类型一起决定批能否合并

有攒批器时，`embedWithDynamicBatching` 先 `resolveLanguage`，把所选的 `destination`、语言和 `targetType` 组成键。语言通过 `ExecutionContext` 逻辑取值时，先看显式赋值，再看已探测值，最后在需要探测时询问语言学组件并缓存探测结果；这些操作在文档/脚本执行上下文上完成，不是每次由动态批处理器猜一次。随后构造带语言和组件名的请求上下文并入队，模型真正收到的是组级调用所需字段。

成功出批时 `executeBatch` 将同组文字与类型交给组级接口，合并请求上下文时以第一个输入为模板，再在所有有效截止时间中取最早的一个。这使其他较晚请求的期限不会把同组里更早到期的项拖到刚刚截止。批内共性既由分组键约束，又保留了多份文档来源和文字；不能把最先送入的那个文件里的其它上下文成员自动当作所有成员相同。批计数与每个输入队列时间可在出批后采样；入队时间不是程序编码性能的基准，也不直接等于硬件排队耗时。

<figure class="wiki-viz" data-viz="vespa-embed-batch-flow" data-kind="flow-chart" data-title="是否启用批处理、处理的是什么输入，决定算子走哪条实际调用路径"></figure>

## 一次操作里数据怎么变

以启用动态批处理、从标题字符串计算一个一维映射结果为例。这里只追踪一个请求，组级的合批和返回列表校验依赖真实攒批器与组件实现，不在图中假设已经越过了哪些错误分支。

1. **脚本读到文字。** 上游 `input title` 在当前值中放入 `StringFieldValue`。在正常情况下记录是 `"冬季外套"` 形式的一段文字，不是张量；如果当前值为 null，通用执行门槛先返回，不创建新值。非空但全空白的串在嵌入方法内变成空结果，也不发出模型调用。
2. **检查支持什么。** 目标字段的类型和模型要返回类型在解析中分别检查。支持集合不包含任意高秩的稠密张量或嵌套标量数组。声明不一致时拦截，不应通过仅改变数组里的空白值来修补不兼容的 schema。
3. **选定具体调用路线。** 构造了 `DynamicBatcher` 时，取语言和 `destination`，保存入队时间，再按键排队；没有批收集器时，本次直接进入单串嵌入分支。一个字符串字段内直接进入单串分支，不因路径中有数组分支就先把它变成数组。
4. **模型处理得到张量。** 整批交给 `Embedder` 后得到对应结果对象；某一成员的结果也会在当前上下文里包装成自己的 `TensorFieldValue`。语言的来源、目标字段名与目标形状不是 tensor cell 的值本身，它们是让模型选择合适表示的上下文信息，不能据代码推断所有模型都依赖它们。
5. **换值之后再输出。** 设置当前值后，后续的 `attribute embedding` 等输出节点决定是否将张量存入结果文档。送错过的数据不会被掉头写入原字符串字段，原输入也不会因为默认转换而消失。之后是否免费、异步或替换字段内容，由后续路径定义；`TensorFieldValue` 与底层存储是两道边界。

若把例子换成字符串数组，还会经历逐项留原下标、非空文字单独调用、再由嵌套结构写回的过程；若换成禁批的构造器，仍可以从同一业务语句直接调用模型，只是少了攒批。几类成本不应相加成一个“批次数”。

<figure class="wiki-viz" data-viz="vespa-embed-state-diff" data-kind="state-diff" data-title="成功调用改变当前张量值；失败不承诺为零张量或半截数组"></figure>

## 关键取舍

### 模型服务可替换，目标形状仍要严格协商

脚本绑定名字，装配选实例，模型调用拿到指定类型的你方接口。模型侧可以决定如何实现该类型，却不能借用这种可替换性来绕过操作员的形状约束。这个分开的边界允许同一份文本在不同字段配不同模型或向量类型；也让 schema 检查不依赖一次昂贵或不可用的远程推理。代价是模型本身必须兑现 `TensorType` 合约：数组的内部实现要匹配所请求的子空间，单个结果原先已经算成其它形状，并不会由外包装免费改变。

### 批量减少调用次数，但有等待和期限成本

攒批允许不同文档或同一节点上相同路径的请求共同调用，但有上限和延迟阈值；入队后并非立刻出批。合并上下文从第一个输入复制，再把最早期限作为组约束，说明延迟不可只按“永远等够数据”考虑。超时优先级也不能为省一次模型调用而丢弃。不同来源、语言和目标类型的请求即使都能转换成同维张量，也不属于同一个已实现的分组。合成规则限制得太松可能掺杂不能用同一上下文推理的样本。

### 数组保留空槽，也拒收不符的结果

空数组项不调用模型，可保留原始位置；实现没有把空白段落偷偷向其他下标挪位。复制标签时丢失槽位是不独立的问题。相应地，空白槽也可能让 dense 输出仍有零值；源码仅构造张量，不替任意下游关系、rank 或相似度语义规定全零向量的含义。如果误判 `asIndexed1d` 的约束，运行时错误会比“模型返回了列表”更早地暴露错误形状。这种严格在学习教程里不讨喜，却让它不会把异构对象拼成看起来合法的输出。

## 边界与常见误解

- **“embed 是通用神经网络算子。”** 这里的算子只做输入检查、上下文、序列化模型结果和装入当前值；具体模型与网络实现是另一组件的工作。它也不是在查询端把任意查询文字送入所有节点的自动嵌入器。配置时能解析出的模型名，不代表其他运行环境有真实组件；选择失败的设计允许保留下次使用即报错的替身。
- **“有 `batchSize` 命名就代表总开批、每个数组只调用一次。”** 批处理取决于构造器读取的 `batchingConfig()`，还需实际提供接收器。单份文本的批收集与一份数组的多文本调用是不同层次。简单组件默认逐条实现组接口；未覆写就不等于模型本来会关联多个输入。
- **“向量出来了就是进了索引。”** 这一步换的是执行上下文里的当前值；落点声明和实际写入由后面的步骤完成。一段脚本在配置工具中检查，也不必拥有真正的模型、运行线程、设备或调用额度。保存 `destination` 和构造上下文都不发放向量，不创建外部连接。
- **“同一模型和分桶键，返回值就必然与所有调用者的设置无关。”** 上下文是不可忽略的调用参数，语言、截止时间、缓存和组件标识均可由下层使用；同一实现也可能根据更细的配置或语气做处理。本页只验证算子传递什么，不替所有推理实现断言逐位确定性与跨机器一致性。
- **“模型失败一定有事务回滚，或算子会返回一个降级向量。”** 这里没有自行构造零张量兜底的正常分支；特定异常有翻译，`IndexingProcessor.process` 对无效输入、过载、超时报告失败进度。调用之外的其他失败要按各自异常类型追查；脚本方法返回之前不意味着底层已经对外提交持久化变更。

## 源码落点

| 源码 | 关键证据 | 作用 |
|---|---|---|
| [EmbedExpression.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/EmbedExpression.java#L44-L82>) | 组件、批收集器、指标、批键与输入记录 | 识别算子的强引用与执行期记录 |
| [EmbedExpression.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/EmbedExpression.java#L88-L178>) | 双向类型核验、输出标记、当前值替换 | 区分声明检查与真实形状检查 |
| [EmbedExpression.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/EmbedExpression.java#L180-L275>) | 多值模型结果的子空间、标签写入 | 数组下标、空白槽与模型结果映射 |
| [EmbedExpression.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/EmbedExpression.java#L278-L346>) | 调用分流、批分组、最早截止时间、上下文来源 | 批内外调用语义与语言、缓存边界 |
| [Components.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/Components.java#L114-L160>) | `Selected` 构造函数、失败替身、参数与 ID 保留 | 名字、实例、配置参数不是一项东西 |
| [Embedder.java](</D:/opensource-repos/vector/vespa/linguistics/src/main/java/com/yahoo/language/process/Embedder.java#L67-L96>) | 多字符串接口、`Batching` 默认与启用条件 | 组件契约与批处理配置 |
| [Embedder.java](</D:/opensource-repos/vector/vespa/linguistics/src/main/java/com/yahoo/language/process/Embedder.java#L157-L177>) | `FailingEmbedder` 调用时才抛异常 | 解析期替身行为 |
| [Expression.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/Expression.java#L243-L257>) | 绑定执行上下文并跑输入门槛 | 嵌入不额外发出的包装动作 |
| [ExecutionContext.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExecutionContext.java#L56-L131>) | 当前值、缓存、语言优先序和探测缓存 | 取自哪里的上下文值 |
| [Components.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/Components.java#L120-L153>) | 无 ID 或多 ID、缺名字的处理 | 比较“文本没写模型名”与“引擎没有模型” |
| [Components.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/Components.java#L174-L190>) | `Selected.equals` 检查 ID 与参数 | 表达式相等不取决于一次推理的返回值 |
| [DocumentScript.java](</D:/opensource-repos/vector/vespa/docprocs/src/main/java/com/yahoo/docprocs/indexing/DocumentScript.java#L50-L68>) | 构造恢复表达式类型、执行前清理语言学标注 | 模式解析与业务执行分离 |
| [StatementExpression.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/StatementExpression.java#L84-L117>) | 两向推导与递归解析 | 输出形状为什么不能仅靠嵌入箭头 |
| [ScriptParserContext.java](</D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/ScriptParserContext.java#L18-L36>) | 解析上下文持有组件表 | 表达式的来源依赖不是全局静态查找 |
| [ScriptManager.java](</D:/opensource-repos/vector/vespa/docprocs/src/main/java/com/yahoo/docprocs/indexing/ScriptManager.java#L84-L151>) | 传递模型映射、扫描输出、组装脚本 | 目标字段和上下文的接线 |
| [IndexingProcessor.java](</D:/opensource-repos/vector/vespa/docprocs/src/main/java/com/yahoo/docprocs/indexing/IndexingProcessor.java#L152-L175>) | 文档执行与结果 `DocumentPut` | 嵌入执行在文档处理链路内的位置 |

## 参考

- [Vespa：嵌入](https://docs.vespa.ai/en/embedding.html)：组件注册、配置与文档嵌入的用户视角；本页以对应源码版本为准。
- [Vespa：索引语言参考](https://docs.vespa.ai/en/reference/indexing-language-reference.html)：语句书写与嵌入操作的概念背景。文中类和方法名用于定位本仓实现，不代表所有格式或异常都从示例中获得。
- [Vespa：多阶段排序](https://docs.vespa.ai/en/phased-ranking.html)：向量作为文档值如何再进入检索与打分链的背景。本页不把它们算作 `doExecute` 的动作。

## 与主核 / AI 的关系

这条链将一种常见模型模态转成普通张量值，供后续索引语言和文档系统使用。它没有定义 HNSW 的邻接表，也没有替最近邻查询解释 `targetHits`；输出张量若被存成属性或被选择为索引，后续路径才消费其存储和近邻语义。生成式模型承担编码取值，而不是在 `EmbedExpression` 中决定去重、生成回答、调用搜索或给用户结果排序。若模型本身不能返回指定类型，算子宁可拒绝该形状，而不是暗中输出另一维度跟你猜。排查 AI 接入时，要把模型服务的问题和“调用结果未能成为所需文档值”的问题分开。
