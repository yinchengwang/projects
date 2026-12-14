---
project: vespa
feature: derived-processor-pipeline
title: 派生处理器流水线：校验与变换的执行顺序
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/java/com/yahoo/schema/processing/Processing.java
    symbols: [Processing, processors, process, processRankProfiles, ProcessorFactory, runProcessor, rankProfileProcessors]
  - path: config-model/src/main/java/com/yahoo/schema/processing/Processor.java
    symbols: [Processor, process, fail, warn, addField, newProcessException]
  - path: config-model/src/main/java/com/yahoo/schema/Application.java
    symbols: [Application, Processing, process, schemas, documentModel]
  - path: config-model/src/main/java/com/yahoo/schema/processing/IntegerIndex2Attribute.java
    symbols: [IntegerIndex2Attribute, MyVisitor, MyConverter, AttributeExpression, IndexExpression]
  - path: config-model/src/main/java/com/yahoo/schema/processing/IndexingValidation.java
    symbols: [IndexingValidation, SchemaFieldTypes, MyConverter, shouldConvert, VerificationException]
  - path: config-model/src/main/java/com/yahoo/schema/processing/RankProfileValidator.java
    symbols: [RankProfileValidator, validate, getMatchPhase, getRerankCount, getKeepRankCount]
  - path: config-model/src/main/java/com/yahoo/schema/processing/AttributeProperties.java
    symbols: [AttributeProperties, attributeCreated, doesAttributing, getAttributes]
  - path: config-model/src/main/java/com/yahoo/schema/processing/IndexingInputs.java
    symbols: [IndexingInputs, DefaultToCurrentField, EnsureInputExpression, VerifyInputExpression, hasFullIndexingDocprocRights]
  - path: config-model/src/main/java/com/yahoo/schema/derived/validation/Validator.java
    symbols: [Validator, validate, DerivedConfiguration]
---

# 派生处理器流水线：校验与变换的执行顺序

## 先讲个场景

你在 `.sd` 里给一个数值字段写了 `indexing: index`，又在 rank profile 里同时写了 `match-phase` 的 `max-hits` 与继承来的 `total-max-hits`。部署时 Vespa 没有在按下「部署」的那一刻把这两个声明分别检查，而是先把 schema 交给一条处理器流水线：`Application` 按依赖顺序取出每个 schema，交给 `Processing`，后者从一个固定列表里依次创建几十个 `Processor`，逐个调用 `process`。排在中间的 `IntegerIndex2Attribute` 把数值字段的 `index` 悄悄改写成 `attribute`；排在最末的 `IndexingValidation` 才去看改写后的 indexing 脚本是否自洽；`RankProfileValidator` 则检查 rank profile 里的冲突设置。

执行顺序在这里不是实现细节，而是语义的一部分。若把 `IndexingValidation` 挪到 `IntegerIndex2Attribute` 前面，它会校验改写前的脚本，改写后引入的问题就没人再看；若把 `AttributeProperties` 挪到属性创建之前，它会报「属性没被 indexing 语句创建」——明明稍后就会创建。这条流水线的规则可以概括成一句话：**变换在前、校验在后，而每个处理器看到的是前一个处理器改过的同一个 Schema 对象**。理解这一点，才能解释为什么报错位置会随处理器顺序变化，也才能解释为什么有些声明根本没人检查。

<figure class="wiki-viz" data-viz="vespa-dpp-sequence" data-kind="sequence-diagram" data-title="派生处理器逐个接手的管线时序"></figure>

## 一句话职责

`Processing` 是 schema 编译期的处理器编排器：它用一个硬编码的 `ProcessorFactory` 列表固定执行顺序，逐个创建 `Processor` 并让它们就地改写同一个 `Schema`（或抛异常终止整条管线），最后才把「变换完成的配置」交给校验型处理器与派生阶段；`Application` 按 schema 依赖顺序驱动它。

## 机制是什么

### 编排器不是注册表，是一张有序清单

`Processing.processors()` 返回一个 `List<ProcessorFactory>`，从 `SearchMustHaveDocument::new` 开始，到 `IndexingValidation`、`IndexingValues`、`RankProfileValidator` 结束。源码注释直接写明「This defines the right order of processor execution」。这不是可按名字查找的插件注册表，也不是依赖关系图——顺序是人工排出来的，并且列表中间夹着注释，例如「Must run after all processors changing the matching and linguistics settings of struct fields」标在 `StructFieldIndexing` 前面，「These should be last」标在末尾三个处理器前面。换句话说，顺序既是契约也是维护负担：新增处理器必须插入到正确的位置，否则前面的变换对后面的校验不可见。

### 两种执行入口

`Processing` 有两个入口。`process(schema, deployLogger, rankProfileRegistry, queryProfiles, validate, documentsOnly, processorsToSkip)` 对完整的搜索 schema 跑 `processors()` 列表；`processRankProfiles(...)` 只跑 `rankProfileProcessors()`，即 `RankProfileTypeSettingsProcessor`、`ReservedFunctionNames`、`RankingExpressionTypeResolver` 三项，且构造处理器时把 schema 传成 `null`。后者服务于「那些在 search field 为空时仍能做点有用事」的处理器，让 rank profile 可以脱离完整 schema 单独处理。两个入口都通过 `runProcessor(processor, validate, documentsOnly)` 调用 `processor.process(validate, documentsOnly, properties)`。

### 处理器基类是可改配置的活跃对象

`Processor` 抽象基类持有四个字段：`schema`、`deployLogger`、`rankProfileRegistry`、`queryProfiles`。它的 `process(boolean validate, boolean documentsOnly)` 是抽象方法，带 properties 的重载默认转发到两参数版本。`addField` 帮处理器追加实现字段（自动设 rankType=EMPTY、stemming=NONE、推断 normalizing、解析 indexing 脚本、建 Index、加入内置 field set），`fail` / `newProcessException` 抛带 schema 名与字段名的 `IllegalArgumentException`，`warn` / `info` 经 `deployLogger` 输出应用包日志。这些工具让处理器既能就地改写，也能把问题精确到字段报出来。

### 校验与变换共用同一个基类

值得强调的是：Vespa 并没有把「校验器」做成独立的类型体系。`IndexingValidation`、`AttributeProperties`、`RankProfileValidator` 都继承 `Processor`，`process(boolean, boolean)` 里只做检查、不改状态；`IntegerIndex2Attribute`、`IndexingInputs`、`BuiltInFieldSets` 则主要改状态。派生阶段另有 `com.yahoo.schema.derived.validation.Validator` 抽象类，它持有 `DerivedConfiguration config` 与 `Schema schema`，暴露抽象的 `validate()`——那是配置派生之后的另一道校验，与这里的编译期处理器流水线不是一回事，不能混用。

<figure class="wiki-viz" data-viz="vespa-dpp-flow" data-kind="flow-chart" data-title="校验型处理器与变换型处理器两条路径的分叉"></figure>

### 谁调用流水线

`Application` 的构造器先做三件与处理器无关的事：解析文档引用、枚举 imported fields、必要时跑 `DocumentGraphValidator`。随后它用 `SearchOrderer().order(...)` 给 schemas 排一个「 somewhat ordered」的依赖顺序，再对每个 schema 执行 `new Processing(properties).process(schema, logger, rankProfileRegistry, queryProfiles, validate, documentsOnly, processorsToSkip)`。循环结束后才 `new DocumentModelBuilder().build(schemasSomewhatOrdered)`。这说明处理器流水线位于「schema 解析完、document model 建好之前」：处理器可以改 schema，后面的派生阶段看到的是改后的版本。

### 顺序错了会怎样

`processors()` 列表的位置不是随意的。`IntegerIndex2Attribute` 排在第 6 位，早于 `IndexingOutputs`、`StructFieldIndexing`、`IndexingValidation`；`AttributeProperties` 排在 35 位左右，晚于大量会创建属性的处理器；`IndexingValidation`、`IndexingValues`、`RankProfileValidator` 被注释标成「These should be last」。如果把校验型处理器提前，它看到的将是尚未被前面处理器改写/补全的配置——报错会指向一个中间形态，而不是最终形态。这正是「改处理器顺序为什么会改变报错位置」的根因：处理器共享可变状态，没有快照隔离。

### 跳过机制服务于测试

`process(...)` 的最后两个参数是 `validate`、`documentsOnly` 与 `processorsToSkip`。实现里先 `factories.stream().map(factory -> factory.create(...))` 创建全部处理器，再用 `.filter(processor -> !processorsToSkip.contains(processor.getClass()))` 跳过指定类，最后 `.forEach(...)` 逐个运行。`documentsOnly` 让处理器跳过与文档定义无关的部分（如 rank profile），`validate` 决定遇到问题是抛异常还是尽量继续。这两个开关让同一条流水线既能用于部署校验，也能用于宽松的测试与部分构建。

<figure class="wiki-viz" data-viz="vespa-dpp-matrix" data-kind="matrix-grid" data-title="处理器与检查对象的覆盖矩阵"></figure>

## 数据结构长什么样

### 有序工厂列表

`processors()` 返回的是 `Collection<ProcessorFactory>`，但实际构造是 `List.<ProcessorFactory>of(...)`，因此顺序稳定。`ProcessorFactory` 是一个函数式接口：`Processor create(Schema schema, DeployLogger deployLogger, RankProfileRegistry rankProfileRegistry, QueryProfiles queryProfiles)`。工厂接收四个共享对象，创建出的处理器因此天然持有同一份 schema 引用。`rankProfileProcessors()` 返回 `List.of(...)`，三项分别是 rank profile 类型设置、保留函数名、表达式类型解析——与完整列表中的同名处理器重合，但以 schema=null 的方式调用。

### 三种处理器形态

从实现看，`Processor` 子类大致分三类。第一类是**纯变换**：`IntegerIndex2Attribute` 把 indexing 脚本里的 `IndexExpression` 换成 `AttributeExpression`，`IndexingInputs` 给缺省输入补上当前字段名。第二类是**纯校验**：`IndexingValidation` 解析脚本类型、检测对同一字段的冲突赋值；`RankProfileValidator` 检查 rank profile 的参数冲突；`AttributeProperties` 检查属性是否真被某条 indexing 语句创建。第三类是**带副作用的校验**：`IndexingValidation` 的 `shouldConvert` 在扫表达式时既检查冲突又往 `outputs` / `prevNames` 集合里记录状态。这个分类不是源码里的正式类型，而是理解「校验只查不改、变换只改不查」时需要留意的事实——第三类说明两者并非总能截然分开。

### `validate` 与 `documentsOnly` 两个开关

`Processor.process(boolean validate, boolean documentsOnly)` 的注释写得很清楚：`validate=true` 时抛异常，`false` 时尽量完成处理；`documentsOnly=true` 时跳过与文档定义无关的方面（例如 rank profiles）的校验。但各处理器对这些开关的响应并不一致：`RankProfileValidator.process` 开头就 `if (!validate) return; if (documentsOnly) return;`；`MatchConsistency` 只判 `if (!validate) return;`；`IndexingValidation` 与 `IndexingInputs` 则在具体的 visitor 分支里用 `validate` 控制是否 fail/warn。理解一个处理器时，必须回看它自己怎么消费这两个参数，不能只信基类注释。

### 报错的三种出口

`Processor` 提供三个报错/提示出口。`fail(schema, field, msg)` 直接抛 `IllegalArgumentException`，消息格式是 `For schema 'x', field 'y': msg`；`warn(...)` 经 `deployLogger.logApplicationPackage(Level.WARNING, ...)` 写日志；`info(...)` 用 `Level.INFO`。`IndexingValidation` 捕获 `VerificationException` 后调 `fail`，`AttributeProperties` 在 `validate && !created` 时抛异常，`MatchConsistency` 只 `warn`。一个声明最终是「部署失败」还是「一条警告」，取决于处理器选了哪个出口——这是读报错时必须回查处理器的另一个理由。

### 共享状态的四个宿主

处理器之间传递的不只是 Schema。`deployLogger` 汇总整个应用包的日志，一条处理器写下的 warning 会出现在同一次部署的输出里；`rankProfileRegistry` 是所有 schema 共享的 rank profile 表，前面的处理器往里写的 profile，后面的 schema 处理时能通过 `rankProfilesOf(schema)` 看到；`queryProfiles` 装着 query profile 配置；`ModelContext.Properties properties` 通过带 properties 的 `process` 重载传进来，让处理器读取部署上下文。这四个宿主加上可变的 Schema，构成「处理器看到的世界」——理解一个处理器的行为，既要读它改了什么，也要读它从这些宿主里读了什么。例如 `RankProfileValidator.validate(profile)` 完全依赖 registry 里已有的 profile 集合，而 `AttributeProperties` 检查的属性表则是 `field.getAttributes()` 这个挂在 Schema 上的结构。

## 怎么实现的

### 第一步：Application 排序并逐个驱动 schema

`Application` 构造期先用 `DocumentReferenceResolver` 解析引用、`ImportedFieldsEnumerator` 枚举导入字段、`DocumentGraphValidator` 校验文档图（仅 validate 时），然后把 schemas 交给 `SearchOrderer` 排序。循环体只有一句核心调用：`new Processing(properties).process(schema, logger, rankProfileRegistry, queryProfiles, validate, documentsOnly, processorsToSkip)`。注意每次循环都新建一个 `Processing` 对象，但 `rankProfileRegistry` 与 `queryProfiles` 是跨 schema 共享的——处理器可以往 registry 里写 rank profile，后续 schema 的处理能看到。循环结束后 `DocumentModelBuilder` 才 build，说明 document model 是流水线的产物消费者，不是输入。

### 第二步：Processing 展开工厂清单

`processors()` 里的每一项都是形如 `SearchMustHaveDocument::new` 的方法引用，共数十项。为了看清顺序，可以按功能把它们切成几段：开头是 `SearchMustHaveDocument`、`UrlFieldValidator`、`BuiltInFieldSets`、`ReservedDocumentNames`、`IndexFieldNames` 这类结构检查；随后 `IntegerIndex2Attribute` 做数值索引改写；`MakeAliases`、`UriHack`、`LiteralBoost`、`TagType`、`ValidateFieldTypesDocumentsOnly`、`CreateFastMapSearch`、`IndexingInputs`、`OptimizeIlscript` 做一批与 indexing 脚本相关的改写；再往后是 summary 相关的一大组；末尾是 `IndexingValidation`、`IndexingValues`、`RankProfileValidator`。列表中的注释标出两处硬约束：`StructFieldIndexing` 必须排在所有改 struct 字段 matching/linguistics 设置的处理器之后；末尾三个必须最后。

### 第三步：逐个创建并调用，异常即终止

`process(...)` 的实现是一个 stream：`factories.stream().map(factory -> factory.create(schema, deployLogger, rankProfileRegistry, queryProfiles)).filter(processor -> !processorsToSkip.contains(processor.getClass())).forEach(processor -> runProcessor(processor, validate, documentsOnly))`。`runProcessor` 只是 `processor.process(validate, documentsOnly, properties)` 的一行转发。这里没有 try/catch：任何一个处理器抛异常，stream 的 forEach 立即中断，后续处理器不会运行，部署失败。换句话说，整条管线是「全有或全无」的——不存在「某个校验器报错但后面的变换继续」的语义。这正是「任一报错整条管线停住」的实现方式。

### 第四步：看一个纯变换处理器 IntegerIndex2Attribute

`IntegerIndex2Attribute` 的 `process` 遍历 `schema.allConcreteFields()`，筛选条件是 `field.doesIndexing()` 且 `field.getDataType().getPrimitiveType() instanceof NumericDataType`；若字段已有非 VESPA 类型的 index 则 `continue`。对符合的字段，它先用 `MyVisitor` 收集脚本里已有的 `AttributeExpression` 字段名，再用 `MyConverter` 转换脚本：`shouldConvert` 只认 `IndexExpression`，`doConvert` 取 index 名——若这个名字已经在 attributeNames 集合里就返回 `null`（删掉这个表达式），否则返回 `new AttributeExpression(indexName)`。最后 `field.setIndexingScript(...)` 写回，并 `warn` 说明数值索引不被支持、index-only 设置可能失败。这是「变换型处理器」的样本：它改了脚本、写了警告，但从不抛异常。

### 第五步：看一个带状态检查的处理器 IndexingValidation

`IndexingValidation` 先造 `TypeContext(new SchemaFieldTypes(schema))`，再遍历所有 concrete field 的 indexing 脚本：`script.resolve(context)` 做类型解析，然后 `MyConverter` 逐个 convert 每条 statement。`MyConverter.shouldConvert` 在遇到 `OutputExpression` 时取 `getFieldName()`：若 `outputs` 已含该名字且 `prevNames` 不含，就抛 `VerificationException(expression, "Attempting to assign conflicting values to field 'x'")`；随后把名字加进两个集合。若表达式 `isMutating()`，则 `prevNames.clear()`。`branch()` 让分支脚本复制两个集合。`SchemaFieldTypes.getFieldType` 按字段名从 schema 取 SDField，找不到就抛「Input field 'x' not found」。整段在 try/catch 里，捕获 `VerificationException` 后调 `fail` 抛给用户。

### 第六步：看一个纯校验处理器 RankProfileValidator 与开关

`RankProfileValidator.process` 开头 `if (!validate) return; if (documentsOnly) return;`，然后遍历 `rankProfileRegistry.rankProfilesOf(schema)`。`validate(profile)` 检查三组互斥设置：match-phase 的 `max-hits` 与 `total-max-hits`、`second-phase rerank-count` 与 `total-rerank-count`、`first-phase keep-rank-count` 与 `total-keep-rank-count`，任一同时存在就抛 `IllegalArgumentException`。它完全不改 schema，是「校验只查不改」的样本。它与 `AttributeProperties` 的差别在于：`AttributeProperties` 不判 documentsOnly，且会把「属性没被创建」当作致命错误——同样是校验，退出条件与报错级别由处理器自己决定。

### 第七步：看 IndexingInputs 的「先补后验」组合

`IndexingInputs` 是变换与校验合在一个处理器里的样本。它先 `DefaultToCurrentField` 把 `getFieldName() == null` 的 `InputExpression` 补成当前字段名；再 `EnsureInputExpression` 对 statement 表达式查 `field.isDocumentField() || (field.getAttribute() != null && field.getAttribute().isMutable())`，若 `exp.requiresInput()` 则在前面塞一个 `InputExpression`；最后若 `validate`，用 `VerifyInputExpression` 遍历所有 `InputExpression`，要求引用的字段存在且 `hasFullIndexingDocprocRights()`，否则 `fail`。三步顺序固定：先补缺省、再补必要输入、最后验证。若把验证挪到补齐之前，那些被自动补上的输入就会因为「字段不存在」被误报。

### 第八步：看 AttributeProperties 为什么必须排在创建属性的处理器之后

`AttributeProperties` 对每个 concrete field 的 `field.getAttributes().values()` 逐个检查：先 `attributeCreated(field, attribute.getName())`，即看本字段 `doesAttributing()` 且自己的 attributes 里有没有这个名字；没有则再扫其他字段，看有没有别的字段通过 indexing 语句创建了该属性。若 `validate && !created`，抛 `IllegalArgumentException("Attribute 'x' in field 'y' is not created by the indexing statement")`。这个检查天然依赖前面的处理器已经把属性建好——只有 `indexing: attribute` 或显式的 attribute 表达式才会让 `doesAttributing()` 为真。把它提前，所有属性都会被误报为「未被创建」。这是「校验必须排在变换之后才能看到最终形态」最直观的例子。

### 第九步：rank profile 的单独流水线

`processRankProfiles` 用 `rankProfileProcessors()` 返回的三项处理器，构造时把 schema 参数传成 `null`，然后同样逐个 `runProcessor`。为什么需要单独入口？注释写明这些处理器「tolerate and do something useful when the search field is null」——它们只关心 rank profile 自身。完整流水线里这三项也在列表末尾附近（如 `RankProfileTypeSettingsProcessor`、`ReservedFunctionNames`、`RankingExpressionTypeResolver`），所以完整处理时它们仍能看到完整 schema；单独入口只是让同一批处理器可以脱离 schema 被复用。两个入口共用 `runProcessor`，但工厂列表不同，不能互换。

### 第十步：派生阶段的 Validator 是另一套

`com.yahoo.schema.derived.validation.Validator` 与 `Processor` 同名「校验」但处于不同阶段。它持有 `DerivedConfiguration config` 与 `Schema schema`，构造时接收两者，暴露抽象的 `validate()`。派生配置是处理器流水线跑完之后由 `Derived` 生成的快照，因此这里的校验看到的是派生结果，而不是可变的 schema。把两者混为一谈会导致两个错误：以为 `Processing` 里的校验器能访问派生配置（不能），或以为 `Validator` 能改写 schema（它不提供改写接口）。`IndexStructureValidator` 是这个抽象类在仓内的一个实现。

### 第十一步：顺序维护的实际代价

因为顺序写死在一个 `List.of` 里，新增处理器时没有任何依赖声明能自动排出正确位置。源码用两处注释手工标注约束，其余靠作者判断。例如 `AttributeProperties` 必须在创建属性的处理器之后、`StructFieldIndexing` 必须在改 matching/linguistics 的处理器之后、末尾三个必须最后。若某次修改把 `IndexingValidation` 挪到 `OptimizeIlscript` 之前，它会校验未优化的脚本，优化阶段新引入的冲突就没人再看——部署会通过，错误留到运行期。这条流水线的脆弱性正是「顺序是语义」的另一面：它可预测，但不可自动推导。

### 第十一步：末尾校验 trio 的各自职责

`IndexingValidation`、`IndexingValues`、`RankProfileValidator` 被注释标成「These should be last」，但三者查的不是同一件事。`IndexingValidation` 用 `TypeContext(SchemaFieldTypes)` 解析每个 indexing 脚本的类型，并通过 `MyConverter.shouldConvert` 在扫表达式时检测「对同一输出字段赋冲突值」——它管的是脚本内部的自洽。`IndexingValues` 在 `validate` 时遍历 document 的 field set，用 `RequireThatDocumentFieldsAreImmutable` 检查「indexing 表达式有没有试图修改 document 块里字段的值」：一旦发现某个 `OutputExpression` 前面有 `mutatedBy` 记录且输入还没重置，就抛 `newProcessException`，提示改用 document block 之外的字段。它管的是「文档字段不可变」这条纪律。`RankProfileValidator` 只看 rank profile 的互斥参数。三者放在末尾，是因为它们都依赖前面处理器改完的最终形态——提前任何一个都会误报。

### 第十二步：其他变换型处理器怎么与校验交错

列表中间夹着大量变换：`OptimizeIlscript` 对每个脚本跑 `ExpressionOptimizer`，把没有效果的表达式删掉，若 `toString()` 变了就 `info` 一条「Rewrote ilscript」日志；`FieldSetSettings` 对用户 field set 做一串 `checkFieldNames` / `checkMatching` / `checkNormalization` / `checkLinguisticsTokens` / `checkStemming` / `checkTypes`，最后 `assignLinguistics`，既有校验也有赋值。这些处理器与 `IndexingValidation` 的顺序很关键：`OptimizeIlscript` 排在 14 位、`IndexingValidation` 排在末尾，所以校验看到的是「优化后」的脚本；若把校验挪到优化前，一条被优化掉的冲突表达式仍会报错，用户修了一个根本不生效的问题。这个细节再次说明「变换在前、校验在后」不是口号，而是每一对处理器都要落实的约束。

### 第十三步：一次调用叠加了哪些共享状态

把 `runProcessor` 展开看，每个 `Processor.process(validate, documentsOnly, properties)` 都拿到四样共享东西：`schema`（可变的字段表、index 表、attribute 表、field set 表）、`deployLogger`（汇总整个应用包的日志）、`rankProfileRegistry`（跨 schema 共享的 rank profile 表）、`queryProfiles`，外加通过 properties 传入的部署上下文。处理器可以往 schema 里 `addField`（`Processor.addField` 会自动设 rankType=EMPTY、stemming=NONE、解析 indexing、加入 INTERNAL field set），可以往 registry 写 profile，可以往 logger 写 warning/info。这些副作用在下一次 `factory.create(...)` 时对新处理器可见——这就是「前一个处理完把配置递给下一个」的物理含义：不是消息传递，而是共享对象的累积修改。

### 第十四步：summary 与 match-phase 两条校验支线

列表里还有一组容易被忽略的校验处理器，它们展示了「校验对象不是字段本身，而是跨字段的一致性」。`SummaryConsistency` 遍历 `schema.getSummaries()` 里除 default 以外的每个 `DocumentSummary`，对每个 `SummaryField` 调 `assertConsistency`：若 default summary 里有同名字段，就先 `assertConsistentTypes` 再 `makeConsistentWithDefaultOrThrow`；若没有 default，就退而找 `schema.getExplicitSummaryField` 的第一个显式定义来比。它管的是「同名 summary 字段在不同 summary class 里类型与变换必须一致」，这种跨类一致性单个字段处理器看不到。`MatchPhaseSettingsValidator` 则走另一条：对每个 rank profile 的 `MatchPhaseSettings`，用内嵌 `AttributeValidator` 依次检查 `validateThatAttributeExists`（属性存在）、`validateThatAttributeIsSingleNumeric`（单值数值，不能是 STRING/PREDICATE 或多值）、`validateThatAttributeIsFastSearch`（必须 fast-search），失败经 `failValidation` 抛带 search 名与 profile 名的 `IllegalArgumentException`。它排在列表第 87 位、早于末尾 trio——因为它依赖前面 `AttributeProperties` 等处理器已把属性建好，又要赶在 `IndexingValidation` 之前完成。这两条支线共同说明：所谓「校验」远不只是检查语法，还包括跨对象一致性与属性能力约束；它们被塞进同一张有序清单，靠位置表达彼此的前置条件。

### 第十五步：一张清单里的校验密度

把 `processors()` 从头到尾数一遍，校验型处理器不下十几个：`UrlFieldValidator`、`ReservedDocumentNames`、`IndexFieldNames`、`ValidateFieldTypesDocumentsOnly`、`ValidateFieldWithIndexSettingsCreatesIndex`、`SummaryConsistency`、`SummaryFieldsMustHaveValidSource`、`TokensTransformValidator`、`MatchConsistency`、`ValidateNoFieldRankFilterOverlap`、`MatchPhaseSettingsValidator`、`DiversitySettingsValidator`、`FastAccessValidator`、`SingleValueOnlyAttributeValidator`、`PagedAttributeValidator`、`LabelPostingsValidator`，再加上末尾 trio。它们全部共用 `Processor` 基类、全部拿到同一个可变 Schema、全部在 `validate` 开关下决定是抛异常还是尽量继续。`FastAccessValidator` 是个紧凑样本：`schema.allFields().flatMap(field -> field.getAttributes().values().stream())` 把所有属性拉平，筛出 `isIncompatibleAttribute`（开了 fast-access 但类型是 PREDICATE / TENSOR / REFERENCE），拼成逗号串后一次抛出——它不逐字段报错，而是把所有不兼容属性名攒在一条异常里。这与 `IndexingValidation` 遇第一个冲突就 fail 形成对比：同样叫「校验」，报错粒度可以是一次一条，也可以是攒批一次。读部署错误时，先看是哪类处理器报的，才能判断「这是全部问题还是第一个问题」。这也解释了为什么同一个 schema 里两个配置错误有时只报一条、有时一次报全——取决于把关处理器选了「遇首个即抛」还是「攒批后抛」的策略，而不是什么统一的错误收集框架。

回看十五步，`Processing` 的机制可以概括为：用一个有序工厂列表固定处理顺序，让几十个共享同一 Schema 的处理器逐个变换或校验；变换先行使校验看到最终形态，任一异常终止整条管线；`validate` / `documentsOnly` / `processorsToSkip` 三个开关控制执行强度与范围，而 `Application` 按 schema 依赖顺序驱动它，并在流水线结束后才构建 document model。

## 一次操作里数据怎么变

拿一个具体 schema 走一遍。它有一个字段 `price type int { indexing: index }`，一个字段 `title type string { indexing: index | summary }`，以及一个 rank profile，其中 `match-phase` 同时写了 `max-hits: 100` 与从父 profile 继承的 `total-max-hits: 1000`。

第一步，`Application` 按 `SearchOrderer` 的顺序取出这个 schema，创建 `Processing`。流水线从头开始：`SearchMustHaveDocument` 确认 schema 有 document；`BuiltInFieldSets` 往 field set 里加内置项；`ReservedDocumentNames`、`IndexFieldNames` 检查命名。这些处理器改的是 schema 的结构表，还没碰 indexing 脚本。

第二步，轮到第 6 位的 `IntegerIndex2Attribute`。它看到 `price` 是 `NumericDataType` 且 `doesIndexing()` 为真，index 类型不是 VESPA 的自定义类型，于是 `MyVisitor` 扫脚本发现没有现成的 attribute 表达式，`MyConverter` 把 `IndexExpression("price")` 换成 `AttributeExpression("price")`，`setIndexingScript` 写回，并向 deploy logger 写一条警告。此时 `price` 的 indexing 脚本已经从 `index` 变成 `attribute`——后续所有处理器看到的是改写后的版本。

第三步，`IndexingInputs` 接手。对 `price` 的脚本，若其中有语句缺输入，它补一个 `InputExpression("price")`；对 `title` 同理。`VerifyInputExpression` 检查这些输入字段都在 schema 里且有完整 docproc 权限，通过。随后一批 summary 相关处理器为 `title` 补 summary 字段、检查一致性。

第四步，`AttributeProperties` 检查 `price` 的 attribute 是否真被 indexing 语句创建。`price.doesAttributing()` 现在为真（因为刚才被改写成了 attribute），`getAttributes()` 里有名字，`attributeCreated` 返回 true，不报错。若没有第二步的改写，这里就会抛「Attribute 'price' in field 'price' is not created by the indexing statement」——这就是顺序错一位就会出现的假阳性。

第五步，末尾三个处理器依次运行。`IndexingValidation` 对 `price` 与 `title` 的脚本做 `resolve` 与表达式扫描：两条脚本各只向一个输出字段赋值，`outputs` 与 `prevNames` 没有冲突，通过。若某条脚本写了 `input title | index price | index price`，第二个 `index price` 会在 `shouldConvert` 里触发 `VerificationException("Attempting to assign conflicting values to field 'price'")`，被 catch 后转成 `fail`，部署立即失败。

第六步，`RankProfileValidator` 检查 rank profile。它看到 `match-phase` 的 `max-hits` 与继承来的 `total-max-hits` 同时存在，抛 `IllegalArgumentException("Cannot set or inherit both match-phase max-hits and total-max-hits")`。stream 的 `forEach` 中断，`IndexingValues`（排在它前面）已经跑完，但流水线整体失败，`Application` 不会走到 `DocumentModelBuilder.build`。用户看到的是一条带 schema 名与 profile 名的部署错误，而不是运行期的诡异排序结果。

第七步，若把 `validate` 设为 false（某些测试或部分构建场景），`RankProfileValidator` 会在方法开头直接返回，上面这个冲突就不会被报出；`AttributeProperties` 的 `if (validate && !created)` 也不再抛；`IndexingValidation` 中 `fail` 仍会被调用——它不判 validate，只在捕获到 VerificationException 时 fail。这说明「关掉 validate」并不是「关掉所有校验」，而是每个处理器按自己的方式决定。

## 关键取舍

**人工有序清单 vs 依赖图。** `Processing` 用一张 `List<ProcessorFactory>` 固定顺序，好处是执行路径完全可预测、没有拓扑排序的不确定性；代价是新增处理器必须手工找位置，源码只能用注释标注两处硬约束。若改成依赖声明加拓扑排序，顺序可自动推导，但「我想让这个校验看到最终形态」这类意图就必须翻译成显式依赖边，复杂度反而上升。

**共享可变 Schema vs 每步快照。** 所有处理器改同一个 `Schema` 对象，让变换立即对后续处理器可见，也让 `addField` 这类副作用能累积；代价是处理器之间存在隐式时序依赖，移动顺序会改变行为。快照隔离会让每步输入确定，但 summary 字段、内置 field set、属性表这些交叉引用就得显式合并。

**异常终止 vs 收集所有错误。** stream 的 `forEach` 遇异常即停，用户只看到第一个错误。好处是实现简单、不会在错误配置上继续做无意义的改写；代价是一次部署只能修一个问题。部分处理器用 `warn` 而不是 `fail` 来缓解，但「哪些是致命、哪些是警告」由各处理器自行决定，没有统一策略。

**validate 开关的粒度。** `validate` / `documentsOnly` 传进每个处理器后，各处理器自行决定怎么消费：`RankProfileValidator` 直接 return，`IndexingValidation` 仍会 fail，`AttributeProperties` 只在 `validate && !created` 时抛。好处是灵活，代价是「validate=false 到底关掉了什么」无法从基类一句话回答，必须逐个处理器看。

## 边界与常见误解

- **误解一：处理器是按名字注册的插件，顺序无关。** 不是。`processors()` 返回有序 `List<ProcessorFactory>`，源码注释明确说「This defines the right order of processor execution」，顺序是语义的一部分。
- **误解二：校验器不改 Schema。** 不绝对。`IndexingValidation` 的 `MyConverter.shouldConvert` 在检查冲突的同时维护 `outputs` 与 `prevNames` 集合；`IndexingInputs` 把变换与校验合在一个处理器里。分类只是理解辅助，不是源码里的正式类型。
- **误解三：把校验器挪到变换器前面只是更早报错。** 不对。校验器会看到未改写的中间形态，产生假阳性或漏报。例如 `AttributeProperties` 若排在 `IntegerIndex2Attribute` 之前，会把本来会被改写成 attribute 的字段报成「未被创建」。
- **误解四：`validate=false` 会关掉所有校验。** 不会。`RankProfileValidator` 直接返回，但 `IndexingValidation` 捕获 `VerificationException` 后仍调 `fail`——每个处理器自己决定。
- **误解五：`documentsOnly=true` 与 `validate=false` 等价。** 不等价。前者只跳过与文档定义无关的方面（如 rank profile），后者控制遇到问题是抛异常还是尽量继续；两者可独立设置。
- **误解六：`Processing` 里的校验器能访问派生配置。** 不能。`com.yahoo.schema.derived.validation.Validator` 是另一套抽象类，持有 `DerivedConfiguration config`，运行在派生之后；`Processor` 只持有 schema 与几个 registry。
- **误解七：任一处理器报错后其余处理器继续跑。** 不会。`process` 用 stream 的 `forEach` 调 `runProcessor`，异常直接中断，没有 try/catch 收集错误。
- **误解八：rank profile 的单独流水线跑的是同一批处理器。** 不是。`processRankProfiles` 用 `rankProfileProcessors()` 的三项，且以 schema=null 创建；完整流水线的工厂列表更长，两者不可互换。
- **误解九：`processorsToSkip` 能在运行中动态改变顺序。** 不能。它只按 `processor.getClass()` 过滤掉指定类，其余处理器顺序不变，主要用于测试。
- **误解十：`Application` 在流水线运行时已经建好 document model。** 不是。`DocumentModelBuilder().build(...)` 在所有 schema 处理完之后才调用，document model 是流水线的下游消费者。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `config-model/src/main/java/com/yahoo/schema/processing/Processing.java` | `Processing`、`processors`、`process`、`processRankProfiles`、`ProcessorFactory` | 有序工厂清单与逐个执行 |
| `config-model/src/main/java/com/yahoo/schema/processing/Processor.java` | `Processor`、`process`、`fail`、`warn`、`addField` | 处理器基类与报错/改写工具 |
| `config-model/src/main/java/com/yahoo/schema/Application.java` | `Application`、`Processing`、`process`、`schemas`、`documentModel` | 按 schema 顺序驱动流水线 |
| `config-model/src/main/java/com/yahoo/schema/processing/IntegerIndex2Attribute.java` | `IntegerIndex2Attribute`、`MyVisitor`、`MyConverter`、`AttributeExpression`、`IndexExpression` | 纯变换：数值索引改写为属性 |
| `config-model/src/main/java/com/yahoo/schema/processing/IndexingValidation.java` | `IndexingValidation`、`SchemaFieldTypes`、`MyConverter`、`VerificationException` | 带状态检查：解析与冲突赋值检测 |
| `config-model/src/main/java/com/yahoo/schema/processing/RankProfileValidator.java` | `RankProfileValidator`、`validate`、`getMatchPhase`、`getRerankCount` | 纯校验：rank profile 互斥参数 |
| `config-model/src/main/java/com/yahoo/schema/processing/AttributeProperties.java` | `AttributeProperties`、`attributeCreated`、`doesAttributing` | 属性是否被 indexing 语句创建 |
| `config-model/src/main/java/com/yahoo/schema/processing/IndexingInputs.java` | `IndexingInputs`、`DefaultToCurrentField`、`EnsureInputExpression`、`VerifyInputExpression` | 先补输入后校验 |
| `config-model/src/main/java/com/yahoo/schema/derived/validation/Validator.java` | `Validator`、`validate`、`DerivedConfiguration` | 派生阶段另一套校验抽象类 |

## 参考

- [Vespa 官方文档：schema 参考](https://docs.vespa.ai/en/reference/schema-reference.html)
- [Vespa 源码仓库：Processing.java](https://github.com/vespa-engine/vespa/blob/master/config-model/src/main/java/com/yahoo/schema/processing/Processing.java)
- [Vespa 官方文档：部署与验证](https://docs.vespa.ai/en/reference/validation.html)

## 与主核 / AI 的关系

**与主核的关系**：`Processing` 对应主核里 DDL 语义分析与重写规则的编排。主核的分析器有明确的阶段顺序（解析、语义分析、重写、计划），阶段间通过 AST 传递，但阶段边界是显式的；Vespa 把几十个处理器压进一张有序清单，让它们改同一个可变 `Schema` 对象，顺序靠人工维护、靠注释标注约束。主核值得坚持的是把阶段边界与依赖显式化、可观测——至少能回答「哪个规则把 index 改成了 attribute」「哪个校验看到了什么形态」；Vespa 这里只能通过读源码顺序推断，部署日志里只有警告文本。

**与 AI 工程的关系**：给 agent 生成检索 schema 时，配置错误往往不是「语法错」，而是「变换之后的形态与另一条声明冲突」。`Processing` 给出三条可迁移的纪律：其一，把变换排在校验之前，让校验看到最终形态；其二，把错误前移到部署期并精确到字段，而不是等运行期静默失败；其三，显式管理执行顺序——若用 LLM 生成处理器链，必须同时生成顺序约束的理由，否则一次重排就可能让校验失效。对主核而言，把「哪个规则改了什么、哪个校验看了哪个版本」做成可查询视图，是比多写几个校验器更有价值的投入。
