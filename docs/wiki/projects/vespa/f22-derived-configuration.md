---
project: vespa
feature: derived-configuration
title: DerivedConfiguration：派生配置的汇总与分发
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/java/com/yahoo/schema/derived/DerivedConfiguration.java
    symbols: [DerivedConfiguration, getIndexMode, isStreaming, getIndexSchema, getAttributeFields, getConfig, export, exportDocuments, exportConstants, exportOnnxModels, Validation]
  - path: config-model/src/main/java/com/yahoo/schema/Schema.java
    symbols: [Schema, isDocumentsOnly, getName]
  - path: config-model/src/main/java/com/yahoo/schema/derived/SchemaInfo.java
    symbols: [SchemaInfo, IndexMode, INDEX, STREAMING]
  - path: config-model/src/main/java/com/yahoo/vespa/model/search/SearchCluster.java
    symbols: [SearchCluster, deriveFromSchemas, hasStreaming, hasIndexed, getDocumentDBConfigId, getQrSearcherConfig]
  - path: config-model/src/main/java/com/yahoo/vespa/model/search/DocumentDatabase.java
    symbols: [DocumentDatabase, getDerivedConfiguration, getConfig]
  - path: config-model/src/main/java/com/yahoo/schema/derived/validation/Validation.java
    symbols: [Validation, validate, IndexStructureValidator]
  - path: config-model/src/main/java/com/yahoo/schema/derived/validation/IndexStructureValidator.java
    symbols: [IndexStructureValidator, validate, ExpressionVisitor]
---

# DerivedConfiguration：派生配置的汇总与分发

## 先讲个场景

你在 `.sd` 里改了一个字段的 `indexing` 表达式，本地 `vespa deploy` 就报错，或者部署成功但查询行为没变。要理解这两件事为什么都跟同一份对象有关，得先知道部署期发生了什么：容器读进应用包里的每份 `.sd`，解析成 `Schema`，再由一个叫 `DerivedConfiguration` 的门面一次性派生出十来份配置——倒排结构 `indexSchema`、属性 `attributeFields`、索引脚本 `indexingScript`、索引信息 `indexInfo`、schema 信息 `schemaInfo`、摘要 `summaries`、排序 profile `rankProfileList`、导入字段 `importedFields` 等等。这些派生物不是各做各的：它们共享同一份 `Schema`、同一个 `DeployState`、同一个 `IndexMode`，在构造末尾还要过一道 `Validation.validate`。只有全部派生成功，才会被 `export` 写成一组 cfg 文件随应用包分发到容器与 proton 节点。

因此「一处声明写坏导致整个应用起不来」不是比喻：`DerivedConfiguration` 的构造器用一个大 `try` 包住所有派生物的 new 与校验，任一环节抛 `IllegalArgumentException`/`IllegalStateException`，整份派生就被包成 `new IllegalArgumentException("Invalid " + schema, e)` 抛出去，调用方拿不到任何配置。而「改声明要重新发布」也同样直接：cfg 是部署期从这份快照导出的，查询期节点只读 cfg，不回读 `.sd`——你改了源文件但不重新部署，节点看到的还是旧 cfg。这一页就把这份门面对象的汇总结构、导出路径、消费落点与整包成败的边界拆开讲。

<figure class="wiki-viz" data-viz="vespa-derivedcfg-layers" data-kind="arch-layers" data-title="字段声明、派生配置与节点消费的三层分层"></figure>

## 一句话职责

`DerivedConfiguration` 是一份 schema 的全部派生配置快照：构造时按 `SchemaInfo.IndexMode` 一次性实例化倒排、属性、语言、排序等十余个派生物并统一校验，对外通过 `getXxx()` 暴露各份配置、通过 `export` 把它们写成一组 cfg 文件；它由 `SearchCluster.deriveFromSchemas` 创建、经 `DocumentDatabase` 挂进配置模型，最终分发给容器与 proton 消费。

## 机制是什么

### 它是一个门面，不是一种配置

`DerivedConfiguration` 的类注释写得很直白：「A set of all derived configuration of a schema. Use this as a facade to individual configurations when necessary.」它自己不产生任何配置内容，而是持有十余个字段：`summaries`、`juniperrc`、`attributeFields`、`rankProfileList`、`indexingScript`、`indexInfo`、`schemaInfo`、`streamingFields`、`streamingSummary`、`indexSchema`、`importedFields`，外加两个 final 字段 `schema` 与 `indexMode`，以及从 `DeployState` 取出的 `queryProfiles` 与 `maxUncommittedMemory`。每个字段都是某一类配置的派生结果，有各自的 `getConfig`/`export` 实现。门面的价值在于把「一份 schema 要派生多少种配置」这件事收在一个对象里，让调用方只需要跟它打交道。

### 构造是快照，schema 参数本身是活的

构造器注释特别强调：派生物是 snapshot，但传入的 `schema` 是 live 的——如果之后修改那份 schema，这个派生对象就会变得不一致。这是理解「为什么要重新发布」的关键：派生结果在构造那一刻就固定下来，不会再随 `Schema` 变化自动更新。代码里为此提供了两个便捷构造器（一个只接 `Schema` + `RankProfileRegistry`，一个再加 `QueryProfileRegistry`），它们内部都造一个带 `TestProperties` 的 `DeployState.Builder` 并固定用 `SchemaInfo.IndexMode.INDEX`，主要供测试使用；生产路径走的是三参数构造器 `DerivedConfiguration(DeployState, Schema, SchemaInfo.IndexMode)`，mode 由部署状态与 schema 决定。

### 纯文档 schema 整个派生被跳过

构造器里最外层的一个判断是 `if (!schema.isDocumentsOnly())`：只有非「纯文档定义」的 schema 才派生那些对象；否则所有字段保持 null。导出时 `export` 用同一个判断包住，纯文档 schema 什么 cfg 都不写。`Schema.isDocumentsOnly()` 的语义是「这份定义只描述文档类型、不含搜索声明」——它根本不需要倒排或排序配置。这一点解释了为什么不是每个 `.sd` 都会产出完整一套 cfg，也说明门面对象的字段可以为 null，调用方必须先确认 schema 类型。

### 构造末尾的统一校验

所有派生物 new 完之后调用 `Validation.validate(this, schema)`。`Validation` 类很短，只做一件事：`new IndexStructureValidator(config, schema).validate()`。`IndexStructureValidator` 继承 `Validator`（基类持有 `DerivedConfiguration config` 与 `Schema schema`），用 `ExpressionVisitor` 遍历 `IndexingScript` 里的表达式，检查索引结构与字段声明是否自洽。这个校验放在所有派生物都建好之后，是因为它需要同时看索引脚本与 schema 定义——单看任何一个派生对象都判不出「索引脚本引用了不存在的字段」这类问题。校验失败同样落进构造器的大 `try`，整包抛错。

### 导出是多个独立 cfg 文件

`export(toDirectory)` 依次调各派生物的 `export`：`summaries`、`juniperrc`、`attributeFields`、`streamingFields`、`streamingSummary`、`indexSchema`、`rankProfileList`、`indexingScript`、`indexInfo`、`importedFields`、`schemaInfo` 各写一份。此外还有四个静态导出方法：`exportDocuments(DocumentmanagerConfig.Builder, dir)` 写 `documentmanager.cfg`、`exportDocuments(DocumenttypesConfig.Builder, dir)` 写 `documenttypes.cfg`、`exportQueryProfiles(...)` 写 `query-profiles.cfg`，以及实例方法 `exportConstants` 写 `ranking-constants.cfg`、`exportOnnxModels` 写 `onnx-models.cfg`——后两者从 `rankProfileList` 取常量与 ONNX 模型配置。所有导出走私有 `exportCfg(ConfigInstance, fileName)`：用 `IOUtils.createWriter` 打开文件、写 `instance.toString()` 加换行、finally 里关 writer。注意注释「if exporting fails, some files may still be created」——导出不是原子的，中途失败会留下部分文件。

<figure class="wiki-viz" data-viz="vespa-derivedcfg-summary" data-kind="collection-state" data-title="各类派生项并排在一份配置里共享一个构造快照"></figure>

## 数据结构长什么样

### 字段清单与来源

| 字段 | 类型 | 由谁派生 |
|---|---|---|
| `indexSchema` | `IndexSchema` | 文本索引字段的结构定义 |
| `attributeFields` | `AttributeFields` | 属性字段清单与编码 |
| `indexingScript` | `IndexingScript` | 索引语言脚本表达式 |
| `indexInfo` | `IndexInfo` | 索引命令与字段映射 |
| `schemaInfo` | `SchemaInfo` | schema 维度与模式信息 |
| `rankProfileList` | `RankProfileList` | 排序 profile、表达式、常量、ONNX |
| `summaries` / `juniperrc` | `Summaries` / `Juniperrc` | 摘要类与 juniper 配置 |
| `streamingFields` / `streamingSummary` | `VsmFields` / `VsmSummary` | streaming 模式的字段与摘要 |
| `importedFields` | `ImportedFields` | 导入字段声明 |

每个字段都有对应的 `getXxx()`：`getIndexSchema()`、`getAttributeFields()`、`getIndexingScript()`、`getIndexInfo()`、`getSchemaInfo()`、`getRankProfileList()`、`getVsmSummary()`、`getVsmFields()`、`getJuniperrc()`、`getImportedFields()`、`getSummaries()`。`getConfig(AttributesConfig.Builder)` 有个重载，按 `AttributeFields.FieldSet` 过滤（`ALL` 或其他集合），把 `maxUncommittedMemory` 一并传给 `attributeFields.getConfig`。门面在这里的作用很清楚：把「谁该读哪份派生配置」的路由集中在一处。

把字段按用途再分一层会更清楚。搜索结构类有 `indexSchema` 与 `indexInfo`——前者说「哪些字段要建什么索引结构」，后者说「索引语言脚本展开出哪些索引命令」；数据布局类有 `attributeFields` 与 `summaries`——前者是属性列清单，后者是摘要类定义；查询与排序类有 `rankProfileList` 与 `queryProfiles`——后者来自 `DeployState` 而不是 schema 本身，所以 `getQueryProfiles()` 返回的是跨 schema 共享的注册表；流式专用类是 `streamingFields` 与 `streamingSummary`，只在 streaming 模式下真正派上用场；辅助类有 `juniperrc`、`schemaInfo`、`importedFields`。这份分类说明：门面汇总的不只是「同一种东西的多份拷贝」，而是好几种职责不同的配置，它们之所以被放在一起，是因为都从同一份 schema 派生、必须一起成功。

### 从字段到 cfg 文件的映射

`getXxx()` 是给 `DocumentDatabase` 在运行时逐份取用的入口，`export` 则是把同样内容写成文件的批量出口。两条路径消费同一批派生物，但粒度不同：producer 树的 `getConfig(Builder)` 每次只针对一种 config（如 `IndexschemaConfig.Builder`），配置服务器按订阅需要拉取；`export(toDirectory)` 一次性写十一份 cfg，用于生成应用包里的配置快照。源码注释说得很明白：`export` 失败时「some files may still be created」——文件写出是逐份进行的，没有事务边界。因此「整包一致」这个承诺只在构造阶段成立，落到磁盘上时若中途失败，可能留下部分新 cfg 与部分旧 cfg 混合的状态。这个边界对理解「部署失败后为什么要整包重发」很关键：不能只补写失败的那一份。

### IndexMode 与 streaming 分支

`indexMode` 是构造器传入的 final 字段，`isStreaming()` 返回 `indexMode == SchemaInfo.IndexMode.STREAMING`，`getIndexMode()` 原样返回。它影响两个派生物的构造：`indexingScript = new IndexingScript(schema, isStreaming())` 与 `indexInfo = new IndexInfo(schema, isStreaming())`——两者都接收一个布尔标志，决定流式模式下的脚本与索引命令不同。反过来，同一份 schema 若以 `INDEX` 与 `STREAMING` 两种 mode 派生，会得到两份不同的 `DerivedConfiguration`：这是「汇总」的另一个维度——不仅汇总多种配置，还把模式参数固化进快照。

### 配置模型里的挂接点

`SearchCluster.deriveFromSchemas(DeployState)` 是生产路径入口：遍历 `schemas()`，跳过 `DocumentOnlySchema`，对每份 `SchemaInfo spec` 用 `new DerivedConfiguration(deployState, spec.fullSchema(), spec.getIndexMode())` 造出派生快照，再 `documentDbs.put(schemaName, new DocumentDatabase(this, schemaName, derived))` 把它挂到集群下。若 `spec.getIndexMode() == STREAMING`，还会额外造一个 `AttributesProducer` 放进 `documentDBProducerForStreaming`。`DocumentDatabase` 继承 `AnyConfigProducer`，实现了多个 config producer 接口，每个 `getConfig(Builder)` 都委托给 `derivedCfg` 的某个派生物：每个 `getConfig(Builder)` 都委托给 `derivedCfg` 的某个派生物：`IndexInfoConfig` → `getIndexInfo()`、`IlscriptsConfig` → `getIndexingScript()`、`SchemaInfoConfig` → `getSchemaInfo()`、`IndexschemaConfig` → `getIndexSchema()`、`AttributesConfig` → `getConfig(builder)`、`RankProfilesConfig` → `getRankProfileList().getRankProfilesConfig()` 等等。这就是「随应用包分发到各节点」的落点：配置服务器按 producer 树逐级拉 `getConfig`，把派生结果送到请求方。

## 怎么实现的

### 第一步：集群构建后统一派生

`SearchCluster.deriveFromSchemas` 的注释写着「Must be called after cluster is built, to derive schema configs」——它必须在集群拓扑建好后调用。顺序很关键：先有 `DeployState` 与完整的 schema 集合，才能为每份 schema 派生配置。循环里对每份非 `DocumentOnlySchema` 的 schema 造一份 `DerivedConfiguration`，连同 schema 名一起包成 `DocumentDatabase` 挂到集群。此后 `SearchCluster` 自己的几个方法也依赖这份快照：`hasStreaming()`/`hasIndexed()` 遍历 `schemas()` 看 `getIndexMode()`，`getDocumentDBConfigId(docType)` 查 `documentDbs` 并按 `derivedCfg.isStreaming()` 决定返回 streaming producer 的 config id 还是普通 db 的 config id，`getQrSearcherConfig()` 用 `hasStreaming()` 决定 `indexingmode` 是 `STREAMING` 还是 `REALTIME`。

### 第二步：构造期一次性 new 出全部派生物

三参数构造器先 `Validator.ensureNotNull("Schema", schema)`，再从 `deployState` 取 query profiles 注册表与 `maxUnCommittedMemory` feature flag。接着在 `if (!schema.isDocumentsOnly())` 块里按顺序 new：`VsmFields`、`VsmSummary`、`AttributeFields`、`Summaries`（带 deploy logger 与 feature flags）、`Juniperrc`、`RankProfileList`（带 schema 的 rank expression files、`attributeFields`、`deployState`）、`IndexingScript`、`IndexInfo`、`SchemaInfo`（带 `indexMode`、rank profile registry、summaries）、`IndexSchema`、`ImportedFields`。注意依赖顺序不是随意的：`RankProfileList` 依赖 `attributeFields`，`SchemaInfo` 依赖 `summaries`——门面负责把它们按正确顺序装配，调用方不必知道内部依赖。

### 第三步：统一校验把问题挡在部署期

new 完之后 `Validation.validate(this, schema)`。`IndexStructureValidator` 用 `ExpressionVisitor` 走 `IndexingScript` 的表达式树，对照 `schema` 的字段声明检查索引结构。构造器的大 `try` 捕获 `IllegalArgumentException` 与 `IllegalStateException`，统一抛 `new IllegalArgumentException("Invalid " + schema, e)`。这意味着任何一处派生出错——字段声明非法、索引脚本引用未知字段、排序表达式配置错误——调用方得到的都是一个统一的「Invalid <schema>」异常，而不是某个内部类的细节。对用户而言表现就是「部署失败，整个应用起不来」；对排查者而言真因藏在 cause 里。

### 第四步：通过 producer 树分发到节点

`DocumentDatabase` 实现的每个 `getConfig(Builder)` 都是一次委托。配置服务器按 config id 找到 producer，调用其 `getConfig` 拿到 builder 内容，序列化成配置响应推给订阅的节点。容器侧消费 `RankProfilesConfig`、`QueryProfiles`、`DocumentdbInfoConfig` 等，proton 侧消费 `AttributesConfig`、`IndexschemaConfig`、`SummaryConfig` 等。源码注释把两类区分得很清楚：`IndexInfoConfig`/`IlscriptsConfig`/`SchemaInfoConfig` 是「append」型（多个 db 的配置拼接），`AttributesConfig` 也是 append 但注释警告多个 db join 时会丢信息，而 `OnnxModelsConfig`/`RankingExpressionsConfig`/`RankingConstantsConfig`/`RankProfilesConfig` 等是「replace」型（整体替换）。这个区别解释了多 schema 集群里哪些配置能安全合并、哪些会互相覆盖。

### 第五步：导出路径与 cfg 文件

除了走 producer 树的运行时配置，`DerivedConfiguration` 还提供直接写文件的 `export`。它按固定顺序写十一份 cfg，`exportDocuments`/`exportQueryProfiles` 另写三份，`exportConstants`/`exportOnnxModels` 再写两份。这些 cfg 是应用包的组成部分，在部署时生成，节点加载应用包时读取。`exportCfg` 用 `IOUtils.createWriter(fileName, false)` 写文件，失败时可能留下部分已写文件——这是「整包汇总但导出非原子」的边界：汇总与校验是原子的（构造失败就没有对象），文件写出不是。

回看五步：集群构建后派生 → 按依赖顺序 new 全部派生物 → 统一校验 → producer 树分发 → cfg 文件导出。`DerivedConfiguration` 的本质是「把一份 schema 在部署期翻译成一整组彼此关联的配置快照，并作为唯一出口保证它们要么全部成立、要么整包失败」。

## 一次操作里数据怎么变

拿一次「改字段声明再部署」的操作走一遍。用户把 `.sd` 里某字段的 `indexing: index` 改成 `indexing: attribute`，保存后执行部署。容器解析应用包得到新的 `Schema` 对象，`SearchCluster.deriveFromSchemas` 为它造一份新的 `DerivedConfiguration`：`IndexSchema` 里少了该字段的 `IndexField`，`AttributeFields` 里多了对应的属性列，`IndexingScript` 的表达式也变了——所有派生物都基于同一份新 schema，彼此一致。若这一步有任一派生失败（例如该字段类型不支持做 attribute），构造器抛「Invalid schema」，部署中止，旧版本配置仍在节点上运行。

部署成功后，配置服务器通过 `DocumentDatabase.getConfig` 把新快照推给节点：`IndexschemaConfig` 的 builder 已不含那个索引字段，`AttributesConfig` 的 builder 已含新属性列。proton 据此重建索引结构与属性列，容器据此更新查询计划。查询端不会再为那个字段生成倒排检索——不是查询时判断「这个字段现在没索引了」，而是它拿到的 `IndexschemaConfig` 里压根没有这个字段。这与「改声明要重新发布」互为表里：cfg 是声明的唯一运行期载体，不重新部署，节点手里的 cfg 不变，行为就不变。

再看 streaming 模式的对照。同一份 schema 若以 `STREAMING` mode 派生，`isStreaming()` 为真，`IndexingScript` 与 `IndexInfo` 会走流式分支，`SearchCluster.deriveFromSchemas` 还会额外挂一个 `AttributesProducer`，`getDocumentDBConfigId` 返回那个 producer 的 config id，`getQrSearcherConfig` 把 `indexingmode` 设成 `STREAMING`。同一份声明、不同 mode，产出的配置与分发路径都不同——这也是「模式参数固化进快照」的实际效果。

最后补一个失败场景。假设用户在 rank profile 里引用了一个不存在的表达式文件：部署期 `RankProfileList` 构造就会抛错，被构造器大 `try` 捕获并包成「Invalid schema」，整份派生失败；节点不会收到任何新 cfg，旧版本继续服务。用户修正文件重新部署后，`deriveFromSchemas` 重新跑，这次所有派生物与 `Validation.validate` 都通过，配置服务器才把新快照推下去。整个过程里没有「只更新排序配置、其他保持旧的」这种中间态——这正是门面 + 统一校验想要保证的性质：一份 schema 的配置要么全新、要么全旧，节点永远不会看到半新半旧的一组配置。

## 关键取舍

**一份门面 vs 各自派生。** 把所有派生物收在 `DerivedConfiguration` 一处，换来的是统一构造、统一校验、统一导出；代价是这个类必须知道所有派生物的依赖顺序（`RankProfileList` 依赖 `attributeFields`、`SchemaInfo` 依赖 `summaries`），新增一类配置要改构造器、getter 与 export 三处。

**构造期快照 vs 实时跟随 schema。** 派生物在构造那一刻固定，不随 live schema 自动更新，这让运行期配置稳定、可被 producer 树安全分发；代价是修改 schema 后必须重新部署才能生效，且注释明确警告「之后修改 schema 会让对象不一致」——调用方有责任不这么做。

**整包校验 vs 部分成功。** 构造失败就没有对象，任一处声明错误让整份配置都不可用。这让「一份 schema 的派生配置彼此一致」成为硬保证，代价是一个字段的拼写错误也会拖垮整个应用——排查时得从统一的「Invalid schema」异常里翻 cause 才能定位真因。

## 边界与常见误解

- **误解一：`DerivedConfiguration` 自己生成倒排 posting 与排序分数。** 不是。它只是汇总派生物并导出 cfg；posting 由 proton 建，排序计算由 rank profile 在查询期执行。
- **误解二：改了 `.sd` 文件，运行期配置自动更新。** 不会。派生物是构造时的快照，cfg 是部署期导出的；必须重新部署让 `deriveFromSchemas` 重跑。
- **误解三：一处派生失败只会缺那一份配置。** 不对。构造器用一个 `try` 包住全部派生与校验，任一环节抛错整包变成「Invalid schema」，调用方拿不到任何配置。
- **误解四：纯文档 schema 也会导出完整 cfg。** 不会。`isDocumentsOnly()` 为真时构造与导出都跳过，所有派生物字段保持 null。
- **误解五：导出是原子的，失败不留文件。** 不是。`export` 的注释明确「some files may still be created」，中途失败会留下部分 cfg。
- **误解六：同一份 schema 在不同 IndexMode 下派生结果一样。** 不一样。`isStreaming()` 改变 `IndexingScript` 与 `IndexInfo` 的构造，还决定 `SearchCluster` 是否挂 `AttributesProducer`、config id 返回哪条路径。
- **误解七：`exportDocuments`/`exportConstants` 是实例方法，跟快照绑定。** 不对。`exportDocuments` 与 `exportQueryProfiles` 是静态方法，直接吃 config builder；只有 `exportConstants`/`exportOnnxModels` 是实例方法，从 `rankProfileList` 取内容。
- **误解八：多 schema 集群里所有配置都能安全合并。** 不对。`DocumentDatabase` 的注释把 `AttributesConfig` 标为 append 且警告「multiple databases join config => will loose information」，而 ranking 类是 replace 型，会整体替换。

## 源码落点

<figure class="wiki-viz" data-viz="vespa-derivedcfg-export-flow" data-kind="flow-chart" data-title="任一派生项出错则整包不分发的分叉"></figure>

| 路径 | 符号 | 作用 |
|---|---|---|
| `config-model/src/main/java/com/yahoo/schema/derived/DerivedConfiguration.java` | `DerivedConfiguration`、`getIndexMode`、`isStreaming`、`getConfig`、`export`、`Validation` | 汇总全部派生物、统一校验与导出 |
| `config-model/src/main/java/com/yahoo/schema/Schema.java` | `Schema`、`isDocumentsOnly`、`getName` | 判断是否派生与快照命名 |
| `config-model/src/main/java/com/yahoo/schema/derived/SchemaInfo.java` | `SchemaInfo`、`IndexMode`、`INDEX`、`STREAMING` | 决定索引模式与流式分支 |
| `config-model/src/main/java/com/yahoo/vespa/model/search/SearchCluster.java` | `deriveFromSchemas`、`hasStreaming`、`getDocumentDBConfigId` | 创建快照并挂到配置模型 |
| `config-model/src/main/java/com/yahoo/vespa/model/search/DocumentDatabase.java` | `DocumentDatabase`、`getDerivedConfiguration`、`getConfig` | 把各份派生配置通过 producer 树分发 |
| `config-model/src/main/java/com/yahoo/schema/derived/validation/Validation.java` | `Validation`、`validate`、`IndexStructureValidator` | 构造末尾的统一校验入口 |

## 参考

- [Vespa 官方文档：Schema 与配置派生](https://docs.vespa.ai/en/reference/schema-reference.html)
- [Vespa 源码仓库：DerivedConfiguration.java](https://github.com/vespa-engine/vespa/blob/master/config-model/src/main/java/com/yahoo/schema/derived/DerivedConfiguration.java)
- [Vespa 源码仓库：SearchCluster.java](https://github.com/vespa-engine/vespa/blob/master/config-model/src/main/java/com/yahoo/vespa/model/search/SearchCluster.java)

## 与主核 / AI 的关系

**与主核的关系**：`DerivedConfiguration` 相当于主核里「把一条 DDL 翻译成 catalog + 索引 + 统计等一组元数据」的编译阶段。主核值得借鉴的是它的「整包快照 + 统一校验」纪律：一组配置要么全部成立要么整包失败，避免 catalog 与索引定义各说各话；但它「一处错误拖垮全包」的代价也提醒主核设计者——统一异常最好把真因留在 cause 链里，便于定位。

**与 AI 工程的关系**：给 agent 生成部署配置时，最容易忽略的是「配置快照在部署期固化」这件事：改了声明不重发就看不到变化，一处字段写坏会让整个应用起不来，streaming 与 indexed 模式产出的配置还不一样。三条可迁移纪律：其一，把一组相互关联的配置收在一个门面对象里统一构造与校验；其二，把模式参数显式固化进快照，避免运行期隐式分支；其三，让失败在部署期整包暴露而不是运行期逐项退化。给 LLM 生成配置时，同样应该在落库前回答「这组配置共享哪份声明、由谁校验、哪一步会整包失败」，而不是等节点行为异常再反推。
