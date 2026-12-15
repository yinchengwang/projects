---
project: vespa
feature: text-attribute-dual
title: 文本索引与属性索引分工：同字段双通道
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/java/com/yahoo/schema/document/SDField.java
    symbols: [SDField, doesAttributing, doesIndexing, hasIndex, getAttributes, getIndices, setIndexingScript, addAttribute, findExpression]
  - path: config-model/src/main/java/com/yahoo/schema/derived/IndexSchema.java
    symbols: [IndexSchema, deriveIndexFields, IndexField, createIndexFieldConfig, getConfig, getFields]
  - path: config-model/src/main/java/com/yahoo/schema/derived/AttributeFields.java
    symbols: [AttributeFields, deriveAttributes, deriveAttribute, attributes, getConfig, getAttribute]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/AttributeExpression.java
    symbols: [AttributeExpression, OutputExpression]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/IndexExpression.java
    symbols: [IndexExpression, OutputExpression]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/OutputExpression.java
    symbols: [OutputExpression, doExecute, getFieldName, setFieldValue]
---

# 文本索引与属性索引分工：同字段双通道

## 先讲个场景

你给一篇文档声明了一个 `title` 字段，希望它既能被全文搜索命中，又能按标题精确过滤、还能在排序表达式里取出来算分。于是你在 `.sd` 里写下 `indexing: index | attribute`：同一个字段的值被写了两遍。第一次进倒排索引，切词后按词元建 posting 链表，让 `title contains "wireless"` 这类全文查询能命中；第二次进属性列，按文档号寻址一格原始字符串，让 `title == "Wireless Earbuds"` 这类等值过滤和 `attribute("title")` 这类特征读取能走快路径。

这里最容易被低估的是「写了两遍」这件事的真实代价与收益。代价是同一份字符串在内存里存了两份、建了两套结构：倒排侧有字典、posting 与位置信息，属性侧有按文档号排布的列与字典；改一次索引脚本就得重新部署重建两套。收益是两类查询各走各的最优结构——全文匹配不该去扫一列字符串逐个比对，等值过滤也不该把查询词切成词元去倒排里翻链。若你只写 `index`，按名字过滤就只能靠遍历倒排或回读摘要，慢；若你只写 `attribute`，全文搜索就无从谈起。本章要讲清楚的是：这「两条通道」在源码里到底由谁判定、各自派生出哪份配置、以及为什么一个字段双开会真的付两份存储——它们不是同一份数据的两种视图，而是两个独立派生物。

## 一句话职责

`SDField` 用 `doesIndexing()` 与 `doesAttributing()` 两个布尔从索引脚本里分别识别 `IndexExpression` 与 `AttributeExpression`，把同一个字段同时登记进 `IndexSchema` 的倒排清单与 `AttributeFields` 的属性清单；前者派生 `indexschema.cfg` 供 proton 建倒排，后者派生 `attributes.cfg` 供 proton 建属性列，两通道互不共享存储。

## 机制是什么

### 双通道由脚本里的两种输出表达式判定

一个字段到底走哪条通道，不是看字段类型，而是看 `indexing` 表达式里出现了哪种输出。`SDField` 的 `doesIndexing()` 内部调 `containsExpression(IndexExpression.class)`，`doesAttributing()` 调 `containsExpression(AttributeExpression.class)`，两者都落到 `findExpression` —— 它用 `ExpressionSearcher` 在该字段的 `indexingScript` 里递归查找指定类型的表达式。所以 `indexing: index | attribute` 会让两个判定同时为真，而 `indexing: index` 只让前者为真。

`IndexExpression` 与 `AttributeExpression` 本身都极薄：各自只继承 `OutputExpression`，构造器传一个固定的 image 字符串（`index` 或 `attribute`）加字段名，重写 `equals`。真正干活的是基类 `OutputExpression`：它的 `doExecute` 调 `context.setFieldValue(fieldName, context.getCurrentValue(), this)`，把流水线当前值写到目标字段。也就是说，两条通道在数据流层面是同一个「把当前值写到某处」的动作，区别只在目标字段由谁派生、运行期落到哪种物理结构。

### 索引脚本挂字段时也顺手造了属性声明

`setIndexingScript` 除了把脚本存进 `indexingScript`，还用一个 `ExpressionVisitor` 遍历脚本：遇到 `AttributeExpression` 就取它的 `getFieldName()`（为 null 时回落到字段名），若 `attributes` 映射里还没有同名条目，就 `addAttribute(new Attribute(...))`。这一步很关键——属性清单不是单独从字段类型猜出来的，而是**从索引脚本里的 attribute 输出反向登记**的。同一处还用 `wasConfiguredToDoAttributing()` / `wasConfiguredToDoIndexing()` 记下「曾经配置过」的痕迹，避免后续追加脚本时把初判覆盖掉。

### 两个派生物各扫一遍同一份 schema

`IndexSchema` 与 `AttributeFields` 都继承 `Derived`，各自对 schema 走一遍 `derive`：前者在 `deriveIndexFields` 开头就用 `!field.doesIndexing() && !field.isIndexStructureField()` 把没开索引的字段挡掉，只对通过的字段造 `IndexField`；后者在 `deriveAttributes` 里遍历 `field.getAttributes()`，把脚本挂字段时登记的属性逐条 `deriveAttribute` 进自己的 `attributes` 映射。两遍扫描的输入是同一份 schema，但钩子动作完全不同，一份产出倒排清单，一份产出属性清单。

<figure class="wiki-viz" data-viz="vespa-txtattr-dual-layer" data-kind="layer-graph" data-title="同一字段的文本通道与属性通道：倒排与列存各存一份"></figure>

### 它不解决什么

这套分工不管查询优化器的选择——它只保证两套结构都存在，具体某条查询走哪条由查询项类型决定。它也不保证两份数据一致：倒排里的词元是切分后的产物，属性里是原始值，两者本就不同形，谈不上字节级一致。它更不替你决定字段该不该双开——双开与否是部署期写进脚本的决定，派生阶段只忠实执行。

## 数据结构长什么样

### 倒排侧：IndexSchema 的 IndexField 清单

`IndexSchema` 的主产物是 `private final List<IndexField> fields`。每个 `IndexField` 构造时拿三个入参——字段名、`Index.convertType(field.getDataType())` 得出的类型、原始 `DataType`——另带 `prefix` 与 `interleavedFeatures` 两个开关。这里没有任何词项、文档号或位置：`IndexField` 只是「这个字段要建怎样一座倒排」的说明书。`getFields()` 把清单暴露出来，`getConfig` 则把它映射成 `IndexschemaConfig.Builder`：每条 `Indexfield.Builder` 填 `name`、`datatype`（由 `createIndexFieldConfig` 用 `f.getType()` 转枚举）、`prefix`、`phrases(false)`、`positions(true)`、`interleavedfeatures`，集合类型非 SINGLE 才写 `collectiontype`。注意 `positions(true)` 是写死的常量，所以任何文本索引字段都带位置信息，短语查询不靠某字段的特殊配置。

### 属性侧：AttributeFields 的 attributes 映射

`AttributeFields` 持有 `Map<String, Attribute> attributes = new LinkedHashMap<>()`，键是属性名、值是 `com.yahoo.schema.document.Attribute`。同一字段的同名属性先到先得：`deriveAttribute` 里若 `getAttribute(name)` 已非空就不再新增，只对已有对象再 `applyRanking` 一次。导出时 `getConfig(builder, FieldSet.ALL, 77777)` 遍历 `attributes.values()`，逐条造 `AttributesConfig.Attribute.Builder`，填 `datatype`（`getExportAttributeTypeName()`，如 int→INT32、string→STRING、tensor→TENSOR）、`collectiontype`（`getCollectionType()`，如 SINGLE/ARRAY/WEIGHTEDSET），以及字典匹配模式、排序函数与强度、距离度量、hnsw 图参数、量化参数等可选配置。这些开关一部分来自 weighted set 或 ranking 声明，一部分来自张量字段的 hnsw 与 quantization 块——它们共同决定 C++ 核在属性列上建出什么访问结构。注意 `isPrefetch()` 还按集合形态给默认值：单值属性缺省进首遍 summary 预取，多值与张量不预取。这份 cfg 驱动内容节点按文档号建列，与倒排那条 cfg 没有任何字段级的共享。

### 两个清单的字段集合可以不同

同一个 schema 被扫两遍，两份清单的成员并不必然相等。`title` 双开时它同时出现在 `IndexSchema.getFields()` 与 `AttributeFields.attributes()`；只写 `indexing: index` 的 `body` 只进倒排清单；只写 `indexing: attribute` 的 `sku` 只进属性清单。字段类型也影响形态：数组字段在倒排侧得到 `collectiontype=ARRAY`，在属性侧得到 `CollectionType.ARRAY`，但这两处是各自独立根据原始 `DataType` 推出来的，不是互相拷贝。

把两侧的类型映射并排看更能体会「各存一份」：`Index.convertType` 把 `StringFieldValue` 归为 `TEXT`、`NumericDataType` 归为 `INT64`、`Raw`/`PredicateFieldValue` 归为 `BOOLEANTREE`，导出时 text 又统一写成 `STRING`；属性侧的 `convertDataType` 则把 string 映射成导出名 `STRING`、int 映射成 `INT32`、tensor 映射成 `TENSOR`，并另带 `distanceMetric`、`hnswIndexParams` 等可选配置。同一个 `string` 字段在两份 cfg 里都叫 `title`、都被标成字符串，但倒排那条还写着 `positions(true)` 与 `interleavedfeatures`，属性那条则写着字典匹配模式、排序函数与集合类型。两份说明书描述的是两种完全不同的物理结构，仅字段名相同而已。这也是调试cfg 时最容易看错的地方：看到两份同名条目就以为是同一份数据的两个视图，实际它们各自驱动 proton 建一套独立结构，改一处不会自动同步到另一处，只能靠重新部署让两条派生链一起重跑。

<figure class="wiki-viz" data-viz="vespa-txtattr-channel-matrix" data-kind="matrix-grid" data-title="查询类型与通道选择的对应矩阵：全文走倒排、等值过滤走属性"></figure>

## 怎么实现的

### 第一步：解析索引脚本，挂到字段

`.sd` 里 `indexing: index | attribute` 被解析成一条含两个输出表达式的 `ScriptExpression`，经 `setIndexingFromSchema` 落到 `SDField`。这一步同时触发 `setIndexingScript` 里的访客逻辑：`IndexExpression` 被记下、`AttributeExpression` 被记下并 `addAttribute` 出一个同名 `Attribute`。至此字段对象内部已有三处痕迹：`indexingScript`（脚本本体）、`attributes`（属性声明）、两个 `wasConfiguredToDoAttributing` / `wasConfiguredToDoIndexing` 布尔。

### 第二步：派生期判定通道开关

`IndexSchema.deriveIndexFields(ImmutableSDField, Schema)` 用 `doesIndexing()` 判定是否进倒排；`AttributeFields.deriveAttributes` 直接遍历 `field.getAttributes()`，而这套映射早已由第一步登记好。要注意 `IndexSchema` 还有一个旁路：`isIndexStructureField()` 为真的字段即使 `doesIndexing()` 为假也会进倒排（它用于只改索引结构、不写索引代码的场合），这是双通道判定里唯一的例外入口。

### 第三步：分别造派生物

倒排侧对通过的字段调 `deriveIndexFields(field.asField())`：先 `flattenField` 展平复合字段，再对每个叶子调 `deriveIndexFields(Field, Index)` 造 `IndexField` 并塞进 `fields`。属性侧对每条 `Attribute` 调 `deriveAttribute`：检验类型是否支持、按 ranking 设置调整位向量标志，最后 `attributes.put(name, attribute)`。两条链都汇集到各自的 `getConfig`。

### 第四步：导出成两份独立 cfg

`DerivedConfiguration` 在构造时把 `IndexSchema` 与 `AttributeFields` 一并实例化，导出时分别调各自的 `export`：前者写 `indexschema.cfg`，后者写 `attributes.cfg`。两份文件随应用包分发到 proton，由内容节点各自建结构。这里没有「一份数据两种访问路径」的共享层——两份 cfg 就是两份互不相干的建结构指令，这正是双开要付两份存储的制度性原因。

### 第五步：运行期各走各的结构

查询期，`contains` / `matches` 一类全文查询项经倒排侧读字典与 posting；等值过滤与排序特征读取经属性侧按文档号寻址列。两侧都由同一份 schema 派生，但 protobuf 配置里字段名相同不代表物理数据相同：倒排里存的是切分后的词元与位置，属性里存的是原始值。所以改一段 `title` 文本，两处都要重写，成本是双份的。

<figure class="wiki-viz" data-viz="vespa-txtattr-single-vs-dual" data-kind="state-diff" data-title="只开一条通道与双开时可用查询的差异对比"></figure>

## 一次操作里数据怎么变

拿一个 `string` 字段 `title`，声明 `indexing: index | attribute`，喂入一段文本，看三处结构如何变化：

1. **解析后**：`SDField.indexingScript` 含 `index` 与 `attribute` 两个输出；`attributes` 里多出一条名为 `title` 的 `Attribute`（类型由 `convertDataType` 从 `string` 推出 `Type.STRING`，collectiontype 为 SINGLE）；`doesIndexing()` 与 `doesAttributing()` 均为真。`fields`（显式 index 块）此时仍为空——`IndexField` 要等派生阶段才造。
2. **派生后**：`IndexSchema.fields` 多出一条 `title` 的 `IndexField`（type=STRING、collectiontype=SINGLE、positions=true）；`AttributeFields.attributes` 里已有 `title` 的属性声明。`indexschema.cfg` 与 `attributes.cfg` 各写一条同名条目。
3. **喂入一条文档**：文本值经索引脚本切词，词元和位置写进倒排字典与 posting；同一份原始字符串写进属性列，按文档号寻址一格。两份存储各自增长，互不引用。
4. **查询时**：`title contains "wireless"` 走倒排，命中 posting 里的文档号；`title == "Wireless Earbuds"` 走属性列，按值比对；排序表达式 `attribute("title")` 也从属性列取值。三条操作来源同一字段声明，却落在两套结构上。
5. **改成只开一条**：若脚本改成 `indexing: index`，重新部署后 `AttributeExpression` 不再出现，`attributes` 里不再有 `title`，属性列被撤掉；等值过滤与特征读取随即失效，但全文搜索不受影响。这就是「双开不是免费的、关闭也不是无损的」。

整个过程的中心事实是：**五步里没有任何一步让两份结构共享存储**。派生阶段两条链各写各的 cfg，喂入阶段索引脚本先把当前值写进倒排目标、再把同一个当前值写进属性目标，查询阶段两类操作各读各的结构。字段名相同只是因为两条链都从同一个 `SDField` 的名字出发，不代表数据在物理层有共享——`OutputExpression.doExecute` 的 `setFieldValue` 对两个目标各执行一次，这就是「写两遍」在代码里的最小单位。

把这条链再放慢一点看，会注意到「切词」只发生在倒排那边：文本进倒排前会经过分词与小写化，产生一串词元与各自的位置；进属性列的是未经切分的原始字符串，保留大小写与完整内容。所以 `title contains "wireless"` 能在倒排里命中大写标题，靠的是分词与大小写折叠把两边归一；而 `title == "Wireless Earbuds"` 要在属性列里精确比对，靠的是原值未被动过。同一份输入在两个目标里形态不同，这是两套结构无法合并根因——它们服务的查询语义本就不一样。

## 关键取舍

**双开换查询通用性，代价是双份存储与双次写入。** 一个字段双开后既能全文匹配又能精确过滤与特征读取，省去了在摘要里回读或额外建列的麻烦；但每篇文档的值要写两遍、每份 cfg 要建两套结构，内存与重建时间都翻倍。

**用输出表达式判定通道，而不是用字段类型。** 类型决定形态（string→STRING、tensor→TENSOR），脚本决定通道（`index` / `attribute` 输出）。这样同一个类型可以自由选择走哪条或两条，代价是「通道是否开启」这件事要读脚本才能知道，不能从字段声明的名字直接看出。

**先到先得的同名属性。** `deriveAttribute` 对已存在的同名属性不再新增，只再 `applyRanking`。这让多次声明合并时保持稳定，但也意味着 `attributes` 的插入顺序成为导出顺序的依据——调试cfg 顺序问题时要回看登记先后。

**派生分成两遍扫描。** `IndexSchema` 与 `AttributeFields` 各自走一遍 schema、共用 `Derived` 父类却不同钩子，换来两个清单彼此解耦、互不干扰；代价是「一个字段的完整行为」散落在两个派生物里，要拼起来才看全。

## 边界与常见误解

- **以为双开只是同一份数据的两个视图，其实两套结构各存一份**：倒排里是切分后的词元与位置，属性里是按文档号寻址的原始值，物理上不共享，所以双开要付两份存储。
- **以为通道由字段类型决定，其实由索引脚本里的输出表达式决定**：`doesIndexing()` / `doesAttributing()` 分别查 `IndexExpression` / `AttributeExpression` 是否出现在 `indexingScript` 里；类型只决定导出形态。
- **以为属性清单是从字段类型表里扫出来的，其实是从脚本反向登记的**：`setIndexingScript` 的访客遇到 `AttributeExpression` 才 `addAttribute`；写错输出名会导致字段没进属性清单。
- **以为没写 `indexing: index` 的字段一定不进倒排，其实有旁路**：`isIndexStructureField()` 为真的字段即使 `doesIndexing()` 为假，也会被 `deriveIndexFields` 收进去。
- **以为同名属性会合并内容，其实先到先得**：`deriveAttribute` 见同名条目只再 `applyRanking` 一次，不会把两条声明的值拼起来。
- **以为全文查询和等值过滤走同一套结构，其实分别走倒排与属性列**：同一字段双开后，两类查询落到两套物理结构，性能特征完全不同。

需要单独澄清一个容易被字面误导的点：`IndexField` 与 `Attribute` 里虽然都带着字段名与某种“类型”，但前者写进 `indexschema.cfg` 的 `datatype` 是倒排字典的编码类型（`STRING` / `INT64`），后者写进 `attributes.cfg` 的 `datatype` 是属性列的存储类型（`STRING` / `INT32` / `TENSOR` 等）。两者枚举名相似、语义分属两套系统，不能因为名字一样就认为导出后指向同一份内存。同理，`positions(true)` 只对倒排那条 cfg 成立，属性列没有位置概念；字典匹配模式、排序函数这些也只属于属性那条。把两类 cfg 混着读，是排障时误判“字段配错”的常见来源。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `config-model/src/main/java/com/yahoo/schema/document/SDField.java` | `SDField` | 字段对象的通道判定与属性登记中心 |
| `config-model/src/main/java/com/yahoo/schema/document/SDField.java` | `doesAttributing` / `doesIndexing` | 从脚本查 `AttributeExpression` / `IndexExpression` |
| `config-model/src/main/java/com/yahoo/schema/document/SDField.java` | `hasIndex` / `getAttributes` / `getIndices` | 通道开关与两份声明的读取入口 |
| `config-model/src/main/java/com/yahoo/schema/derived/IndexSchema.java` | `deriveIndexFields` / `IndexField` / `createIndexFieldConfig` | 倒排清单的派生与导出 |
| `config-model/src/main/java/com/yahoo/schema/derived/AttributeFields.java` | `deriveAttributes` / `deriveAttribute` / `attributes` | 属性清单的派生与导出 |
| `indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/OutputExpression.java` | `doExecute` / `setFieldValue` | 两条通道共用的「写当前值到字段」基类动作 |

## 参考

- [Vespa 源码仓库：SDField.java](https://github.com/vespa-engine/vespa/blob/master/config-model/src/main/java/com/yahoo/schema/document/SDField.java)：通道判定与属性登记的原始出处。
- [Vespa 文档：字段索引与属性](https://docs.vespa.ai/en/schemas.html)：`index` 与 `attribute` 输出在 `.sd` 中的声明方式。
- [Vespa 文档：近邻搜索与属性](https://docs.vespa.ai/en/attributes.html)：属性列的读取与排序特征取值。

## 与主核 / AI 的关系

主核里一个列同时承担过滤与排序时，通常只建一份结构、用不同算子访问；Vespa 的双通道是把「全文匹配」与「精确过滤/特征读取」拆成两套物理结构，用存储换两类查询各自的最优路径。对 AI 应用而言，这一页给出一个直接可迁移的判断：当一个字段既要做语义/全文召回、又要做精确过滤或喂给排序模型时，要意识到它在 Vespa 里是两份数据、两次写入、两份重建成本。给 agent 生成检索 schema 时，不应把 `indexing: index | attribute` 当成「顺便多开一个功能」的免费开关，而应在部署前就问清楚：这个字段的等值过滤与特征读取是否真的需要，值不值得为它付双份存储。
