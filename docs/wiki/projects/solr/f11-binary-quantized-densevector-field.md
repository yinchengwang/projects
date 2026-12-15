---
project: solr
feature: binary-quantized-densevector-field
title: BinaryQuantizedDenseVectorField 的二值量化
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/schema/BinaryQuantizedDenseVectorField.java
    symbols: [BinaryQuantizedDenseVectorField, init, isQuantized, buildKnnVectorsFormat, FLAT_ALGORITHM, getKnnAlgorithm, ScalarEncoding, SINGLE_BIT_QUERY_NIBBLE, Lucene104HnswScalarQuantizedVectorsFormat]
  - path: solr/core/src/java/org/apache/solr/schema/DenseVectorField.java
    symbols: [DenseVectorField, isQuantized, resolveRerankOversample, getKnnVectorQuery, SolrRescoreTopNQuery, FullPrecisionFloatVectorSimilarityValuesSource, FLAT_ALGORITHM, buildKnnVectorsFormat, getHnswM, getHnswEfConstruction, checkKnnQueryParsersSupported]
  - path: solr/core/src/test/org/apache/solr/schema/BinaryQuantizedDenseVectorFieldTest.java
    symbols: [BinaryQuantizedDenseVectorFieldTest, fieldDefinition_correctConfiguration_shouldLoadSchemaField, fieldDefinition_flatAlgorithm_shouldThrowException, assertConfigs]
  - path: solr/core/src/test-files/solr/collection1/conf/schema-densevector-bq.xml
    symbols: [knn_vector_binary_quantized, v_bq, BinaryQuantizedDenseVectorField, vectorDimension]
---

# BinaryQuantizedDenseVectorField 的二值量化

## 先讲个场景

你手上有几千万条商品标题的 768 维句向量，要给用户做语义检索。全精度 FLOAT32 存一份是每维 4 字节，一条向量 3 KB，一千万条就是 30 GB 纯向量，加上 HNSW 图的邻接边，内存预算直接爆掉。你想把向量压到每维 1 个比特，让同一份索引塞进十分之一的内存，同时接受召回率掉几个点——这是近似检索里最常见的空间换召回交易。Solr 给这个需求的答案是 `BinaryQuantizedDenseVectorField`：它不长成一个独立的巨大类，而是继承 `DenseVectorField`，只在三个地方动手脚——拒绝 flat 算法、把 `isQuantized()` 翻成 true、把向量格式换成带单比特编码的量化 HNSW 格式。理解这一页的关键，是先接受一个反直觉的事实：**类名说"二值量化"，源码调用的是 Lucene 的标量量化格式；所谓"二值"落在存储编码上，查询侧仍走 nibble（半字节）精度**。这一页沿着初始化、格式构造、查询重排三段，把这个薄子类真正改变了什么、没改变什么讲清楚，并明确它的量化内核并不在 Solr 仓里。

<figure class="wiki-viz" data-viz="solr-binaryquant-before-after" data-kind="state-diff" data-title="同一向量在量化前后字节数与取值形态的对比"></figure>

## 一句话职责

`BinaryQuantizedDenseVectorField` 继承全精度向量字段，只覆盖三个方法：在 `init` 里拒绝 `flat` 算法、把 `isQuantized()` 返回 true 以打开重排开关、用 `Lucene104HnswScalarQuantizedVectorsFormat` 配合 `SINGLE_BIT_QUERY_NIBBLE` 构造量化向量格式，其余维度校验与编码解析全部复用父类。

## 机制是什么

### 它是一个只有 48 行的薄子类

`BinaryQuantizedDenseVectorField` 位于 `solr/core/src/java/org/apache/solr/schema/BinaryQuantizedDenseVectorField.java`，整个文件 48 行，没有任何自有字段，没有构造函数，只重写了 `init`、`isQuantized`、`buildKnnVectorsFormat` 三个方法。这个体量本身就是最重要的机制说明：**Solr 层不实现量化算法，只做"选择哪个 Lucene 格式"和"声明自己是量化字段"这两件决策**。把它与父类 `DenseVectorField` 的 722 行对照，能立刻看清职责边界——维度必填、编码解析、parser 分派、查询构造这些重活都留在父类，子类只改三处开关。

### init 先完整复用父类，再加一条硬拒

子类的 `init` 第一句是 `super.init(schema, args)`。这意味着父类的全部初始化都先跑完：`vectorDimension` 必填缺失抛 `SERVER_ERROR`、`similarityFunction` 与 `vectorEncoding` 解析、`hnswM` 与 `hnswEfConstruction` 新旧参数名兼容、六个 CUVS 参数读取、清掉 `MULTIVALUED` 与 `UNINVERTIBLE` 位。跑完之后子类才做自己的检查：`if (FLAT_ALGORITHM.equals(getKnnAlgorithm()))` 成立就抛 `BAD_REQUEST`，消息是 "knnAlgorithm 'flat' is not supported for BinaryQuantizedDenseVectorField"。顺序很讲究——先让父类把参数消费干净，再判断算法是否合法。

### isQuantized 从 false 翻到 true

父类 `DenseVectorField.isQuantized()` 直接 `return false`，注释语义是"这个类存的是全精度向量"。子类覆盖成 `return true`。这一个布尔值不是装饰，它直接改变查询行为：父类的 `resolveRerankOversample(Integer)` 里有一段 `if (!isQuantized())`，对非量化字段会把任何 `rerankOversample` 打警告并压回 1，理由是"重排序只改善量化向量字段的召回"。子类翻成 true 后，这段压制不再触发，用户传入的重排倍数才真正生效。**这是整个子类最有价值的副作用：它把 `getKnnVectorQuery` 里的全精度重排分支从死代码变成了可用路径**。

### 量化格式是单比特存储加 nibble 查询

`buildKnnVectorsFormat` 在父类里按 `flat` 与否二选一（`Solr101FlatVectorFormat` 或 `Lucene99HnswVectorsFormat`）；子类完全覆盖，无条件返回 `new Lucene104HnswScalarQuantizedVectorsFormat(ScalarEncoding.SINGLE_BIT_QUERY_NIBBLE, getHnswM(), getHnswEfConstruction())`。这里有两个名字要拆开看：`Lucene104HnswScalarQuantizedVectorsFormat` 说明底层是 Lucene 10.4 的**标量量化** HNSW 格式，不是位图索引；`SINGLE_BIT_QUERY_NIBBLE` 是 `ScalarEncoding` 枚举的一个值，语义是"存储用单比特、查询时用 nibble（4 比特）精度"。所以"压缩成位图"的说法只对存储侧成立，查询侧先用一个更粗的量化精度快速筛选，再由重排环节用全精度向量校正——这是两段式设计，不是一次到位。

### 硬拒 flat 与父类的 flat 语义对齐

父类 `checkKnnQueryParsersSupported` 对 `flat` 字段直接抛 `BAD_REQUEST`，提示改用 `vectorSimilarity()` 函数查询；子类在初始化期就把 `flat` 拒掉，等于把这条运行时拒绝提前到 schema 加载期。两处拒绝的语义一致：**量化格式必须依托 HNSW 图，flat 的线性扫描没有图可利用，量化后的向量也就失去了硬件加速的批量比较路径**。测试 `fieldDefinition_flatAlgorithm_shouldThrowException` 用 `assertConfigs` 加载 `bad-schema-densevector-flat-binaryQuantized.xml`，断言异常消息正是那句 flat 不支持的提示。

<figure class="wiki-viz" data-viz="solr-binaryquant-format-flow" data-kind="flow-chart" data-title="从 schema 声明到量化格式构造与查询重排的分叉"></figure>

## 数据结构长什么样

### 字段类型对象里没有任何新状态

子类的实例状态为零：没有 `dimension`、没有 `similarityFunction`、没有 `vectorEncoding` 字段，这些都由父类持有。唯一的"状态差异"是一个方法返回值——`isQuantized()` 从 false 变 true。测试 `fieldDefinition_correctConfiguration_shouldLoadSchemaField` 验证了这一点：加载 `schema-densevector-bq.xml` 后取 `v_bq` 的 `getType()`，强转成 `BinaryQuantizedDenseVectorField`，断言 `getDimension()` 等于 4、`vector.indexed()` 与 `vector.stored()` 都为 true。也就是说，从 schema 读出来的字段元数据与一个普通的 `DenseVectorField` 形状完全一致，没有"量化字段专属"的配置项。

### schema 声明只有类型名与维度

测试配置 `schema-densevector-bq.xml` 里，量化字段类型写成 `<fieldType name="knn_vector_binary_quantized" class="solr.BinaryQuantizedDenseVectorField" vectorDimension="4"/>`，字段 `v_bq` 声明 `indexed="true" stored="true"`。注意这里没有 `vectorEncoding`、`similarityFunction`、`knnAlgorithm` 等参数——它们全部走父类默认值：FLOAT32 编码、EUCLIDEAN 相似度、HNSW 算法。这个最小配置说明子类的使用门槛极低：**只要把 class 换掉、维度写对，其余参数照旧**。

### 量化前后同一维度的字节形态

一个维度为 4 的向量，在全精度 FLOAT32 下是 4 个 32 位浮点，共 16 字节；在 `SINGLE_BIT_QUERY_NIBBLE` 的存储侧，每个分量被压到 1 比特，共 4 比特（一个字节装不下 8 个维度时按字节边界补齐）。这个 32 倍的压缩比来自编码语义的推算，**Solr 仓不做这个计算，也不保存压缩后的字节**——它只把 `SINGLE_BIT_QUERY_NIBBLE` 这个枚举值交给 Lucene，由 Lucene 的 `Lucene104HnswScalarQuantizedVectorsFormat` 决定怎么落盘。查询侧 nibble 精度是 4 比特，介于 1 比特存储与 32 比特全精度之间，构成"粗筛"中间层。

### 量化格式的三个构造参数来源

`Lucene104HnswScalarQuantizedVectorsFormat` 的构造参数是 `(ScalarEncoding, int hnswM, int hnswEfConstruction)`。第一个是硬编码的 `SINGLE_BIT_QUERY_NIBBLE`，用户不能配；后两个来自 `getHnswM()` 与 `getHnswEfConstruction()`，这两个 getter 读的是父类在 `init` 里解析好的值（`hnswM` 默认来自 Lucene 的 `DEFAULT_MAX_CONN`，`hnswEfConstruction` 默认来自 `DEFAULT_BEAM_WIDTH`）。用户以为自己在"调量化参数"，实际上调的是 HNSW 图参数；量化的位宽在 Solr 层是固定的。**这就是选题里"量化位数旋钮"在源码里不存在的根本原因**，所以第二张图改画成 Solr 真正可调的 `rerankOversample` 权衡曲线。

### 查询链上多出来的一层重排

父类 `getKnnVectorQuery` 在末尾有一段 `if (rerankOversample > 1)`：用 `SolrRescoreTopNQuery` 包住基础查询，内层传 `FullPrecisionFloatVectorSimilarityValuesSource(vectorBuilder.getFloatVector(), fieldName, similarityFunction)`，对粗筛出的候选按全精度向量重算相似度、只保留 `topK`。`DenseVectorField` 的 `isQuantized()` 是 false，这段永远走不到；子类翻成 true 后它才被激活。查询链因此从"向量检索直接返回"变成"量化粗筛 → 全精度重排 → 返回 topK"，这就是两类字段在实际延迟与召回上的根本差别。

### 测试为何说"没有外部可见状态差异"

`BinaryQuantizedDenseVectorFieldTest` 的尾部注释写得很直白：与父类相比没有主要接口差异，可以依赖父类的验证用例；行为上也没有外部可见的状态差异，内部实现在 Lucene 层测试。这句话划清了责任边界——**Solr 层的测试只保证类能被加载、维度读对、flat 被拒；量化到底省多少内存、召回掉多少，是 Lucene 的测试职责**。任何在 Solr 仓里找召回率实测数字的努力都是徒劳的，这一页的权衡曲线因此必须标为示意。

<figure class="wiki-viz" data-viz="solr-binaryquant-rerank-curve" data-kind="curve-plot" data-title="重排倍数与召回、查询延迟、索引内存的权衡示意"></figure>

## 怎么实现的

### 第一步：确认继承关系与零自有状态

`BinaryQuantizedDenseVectorField extends DenseVectorField`，声明里没有 `private` 字段，构造器也没有显式定义（用默认无参构造）。父类 `DenseVectorField` 构造器会调 `super()` 走到 `FloatPointField`，再往上到 `FieldType`。子类对象因此在内存布局上与父类对象完全同构，没有多出来的字节。这个设计决定了后面所有改写只能是"行为覆盖"而非"状态扩展"——理解这一点，就不会去找子类里根本不存在的位宽字段或缩放系数配置。

### 第二步：init 第一行交给父类

子类 `init(IndexSchema schema, Map<String, String> args)` 的方法体第一行就是 `super.init(schema, args)`。父类会读完并 `args.remove` 掉 `vectorDimension`、`similarityFunction`、`knnAlgorithm`、`vectorEncoding`、`hnswM`、`hnswEfConstruction` 以及六个 CUVS 参数，最后调 `super.init(schema, args)` 让 `FieldType` 处理剩下的通用属性。等控制权回到子类，`args` 里已经只剩通用字段属性。子类不做任何参数解析，这保证了量化字段与全精度字段在维度必填、编码枚举大小写归一化、旧参数名兼容这些细节上完全一致，不会出现"两个类两套规则"的漂移。

### 第三步：flat 算法被提前到加载期拒绝

子类 `init` 的第二段是一个 `if`：`FLAT_ALGORITHM.equals(getKnnAlgorithm())` 为真就抛 `SolrException(BAD_REQUEST, "knnAlgorithm 'flat' is not supported for BinaryQuantizedDenseVectorField")`。`FLAT_ALGORITHM` 常量定义在父类，值是字符串 `"flat"`；`getKnnAlgorithm()` 是父类的 getter，返回 `init` 里解析出的算法字符串。这里的判定用常量equals变量而非变量equals常量，避免 null 指针——不过父类 `knnAlgorithm` 用 `getOrDefault` 必有值。拒绝发生在 schema 加载期，比父类 `checkKnnQueryParsersSupported` 在查询期抛错更早，用户能在启动阶段就发现配置错误。

### 第四步：isQuantized 覆盖成 true

子类的 `isQuantized()` 方法体只有 `return true;`。父类同名方法返回 false，且父类注释说明"非量化字段的重排序只会被忽略"。这一个方法覆盖是整页最关键的改写点，因为父类至少有四处读它：一是 `resolveRerankOversample` 的 `if (!isQuantized())` 分支，二是测试对字段类型的行为断言，三是任何外部调用方对字段能力的判断，四是与量化相关的未来扩展点。把返回值翻过来，等于向整个调用链声明"这个字段的向量是近似表示，值得用全精度重排补偿"。

### 第五步：重新构造向量格式

子类的 `buildKnnVectorsFormat()` 与父类同名方法完全无关，不调用 `super`，直接 `return new Lucene104HnswScalarQuantizedVectorsFormat(ScalarEncoding.SINGLE_BIT_QUERY_NIBBLE, getHnswM(), getHnswEfConstruction())`。父类版本只判断 flat 与否，返回 `Solr101FlatVectorFormat` 或 `Lucene99HnswVectorsFormat`；子类版本完全绕开这两个分支。这个格式对象随后被 Solr 的 codec 工厂取走，决定向量数据怎么落盘、HNSW 图怎么建。注意 `Lucene104HnswScalarQuantizedVectorsFormat` 的版本号比父类默认的 `Lucene99HnswVectorsFormat` 更新，说明量化路径依赖 Lucene 10.4 之后才有的标量量化格式——这是"换格式"而非"换参数"的升级。

### 第六步：拆开 SINGLE_BIT_QUERY_NIBBLE 的两半

`ScalarEncoding.SINGLE_BIT_QUERY_NIBBLE` 来自 `org.apache.lucene.codecs.lucene104.Lucene104ScalarQuantizedVectorsFormat.ScalarEncoding`，是子类 import 的枚举。名字本身携带两段信息：`SINGLE_BIT_QUERY_NIBBLE` 的前半段描述磁盘/内存中的存储精度，每维一个比特；后半段描述查询时的比较精度，每维四个比特。查询向量进入时先被量化到 nibble 精度与存储比特做粗比较，筛出候选后再交给重排环节用原始 float 精算。把这两半混为一谈会得出错误结论——既不能说"查询也只用 1 比特"，也不能说"存储是 4 比特"。Solr 层看不到这两步的内部实现，只看到一个枚举常量。

### 第七步：HNSW 参数从父类原样透传

`getHnswM()` 与 `getHnswEfConstruction()` 是父类的 public getter，返回 `init` 里算好的 int。它们被原样塞进量化格式的构造器，用户通过 `hnswM` / `hnswEfConstruction` 配置调的就是这两个值。旧名字 `hnswMaxConnections`、`hnswBeamWidth` 在父类 `init` 里仍会打 `log.warn` 并回落，量化字段继承了这个兼容行为。换句话说，量化字段的"图质量"旋钮与全精度字段完全一样，改变的只有向量的编码方式——这也解释了为什么选题里"量化位数"找不到对应配置：位数是编码固有的，不是可调旋钮。

### 第八步：维度与编码校验完全继承

`checkSchemaField` 没有被子类覆盖，所以量化字段同样走父类的三重检查：先 `super.checkSchemaField(field)`，再对 `field.hasDocValues()` 抛 `SERVER_ERROR`（向量字段不能有 DocValues），再对超过 `KnnVectorsFormat.DEFAULT_MAX_DIMENSIONS` 的维度打警告。`DenseVectorField` 清掉 `MULTIVALUED` 与 `UNINVERTIBLE` 位的行为也被继承，量化字段同样只存一个定长向量、不参与反反转。测试里 `v_bq` 的 `vectorDimension="4"` 远低于上限，顺利通过；若写 2000 维，得到的只是警告而非拒绝——这个"超维度可写但风险自担"的契约与全精度字段一致。

### 第九步：写入路径的 stored 分支也继承

子类的 `createFields` 没有覆盖，所以 FLOAT32 编码下若 `field.stored()` 为真，父类会把向量拆成 `dimension` 个 `StoredField` 逐个写入（维度 4 就是 4 个 stored 值）；BYTE 编码下则只加一个装整个 `byte[]` 的 `StoredField`。测试 schema 里 `v_bq` 声明 `stored="true"`，`getDimension()` 断言为 4，意味着取回原文时会拿到 4 个 stored 分量。**量化只作用于索引侧的向量表示，stored 原文仍是解析后的原始分量**——这是"索引近似、原文无损"的典型布局，用户展示字段值时看到的不是量化后的 1 比特近似值。

### 第十步：查询入口先过 flat 检查

`DenseVectorField.getKnnVectorQuery` 第一行调 `checkKnnQueryParsersSupported()`。对量化字段而言，这个检查永远通过——因为子类在 `init` 里已经保证 `knnAlgorithm` 不等于 `flat`，父类版本里那句 `if (FLAT_ALGORITHM.equals(knnAlgorithm)) throw BAD_REQUEST` 不会被触发。这里形成一道双保险：加载期子类拒一次，查询期父类再守一次。若有人绕过 schema 直接构造对象塞进 flat 算法，查询期的检查仍会拦住。这种"入口早拒 + 使用点复核"的模式在 Solr 里反复出现，值得在评审配置类代码时主动寻找。

### 第十一步：重排开关被 isQuantized 打开

父类 `resolveRerankOversample(Integer rerankOversample)` 的逻辑是：null 返回 1；小于 1 抛 `BAD_REQUEST`；`!isQuantized()` 时打警告并返回 1；否则返回用户值。全精度字段走到第三分支被压回 1，量化字段走到第四分支保留用户值。`getKnnVectorQuery` 的某个重载把 `candidateTopK = topK * rerankOversample` 算出来作为基础查询的候选数——比如 `topK=10`、`rerankOversample=4` 就先取 40 个候选。这一步发生在查询向量解析之后、构造 `SolrKnnFloatVectorQuery` 之前，是量化字段与普通字段在查询计划上的第一个可见差异。

### 第十二步：全精度重排的构造细节

当 `rerankOversample > 1`，父类用 `new SolrRescoreTopNQuery(baseQuery, new FullPrecisionFloatVectorSimilarityValuesSource(vectorBuilder.getFloatVector(), fieldName, similarityFunction), topK)` 包住基础查询。代码注释专门解释为什么显式传相似度函数：若用 `RescoreTopNQuery#createFullPrecisionRescorerQuery`，相似度会延迟到搜索阶段才解析，`Query#toString()` 在此之前不可用，而 `debugQuery` 依赖它。这个细节说明重排序不是简单"再排一次"，它需要拿到查询向量的全精度数组与字段的相似度枚举，对粗筛候选逐个精算并截回 `topK`。量化字段因为 `isQuantized()` 为 true 才付得起这笔代价——粗筛省下的内存与计算，在这里被部分花回去换召回。

### 第十三步：BYTE 编码分支的一个不对称

`getKnnVectorQuery` 在 `candidateTopK = topK * rerankOversample` 之后按编码分派：FLOAT32 分支把 `candidateTopK` 传给 `SolrKnnFloatVectorQuery`，BYTE 分支却把原始的 `topK` 传给 `SolrKnnByteVectorQuery`。而重排用的 `FullPrecisionFloatVectorSimilarityValuesSource` 接收的是 `vectorBuilder.getFloatVector()`。这意味着若给 BYTE 编码的量化字段设 `rerankOversample > 1`，基础查询并没有扩大候选池，重排只是在 `topK` 个候选里重算——放大倍数对它不起预期作用。测试 schema 里量化字段走默认 FLOAT32 编码，没暴露这个不对称。写配置时应避免给 BYTE 量化字段设重排倍数，除非确认这个行为符合预期。

### 第十四步：flat 与量化的互斥闭环

把第三步和第五步合起来看，量化字段与 flat 算法是双向互斥的：子类 `init` 拒绝 flat，而 `buildKnnVectorsFormat` 无条件返回 HNSW 量化格式，不给 flat 留任何构造路径。父类里 flat 走 `Solr101FlatVectorFormat`、并由 `checkKnnQueryParsersSupported` 拒掉 KNN 查询；子类则把 flat 从源头消除。这个闭环保证量化字段永远有图可用——`SINGLE_BIT_QUERY_NIBBLE` 的粗筛依赖 HNSW 的批量邻居遍历，脱离图结构就没有量化加速的意义。

### 第十五步：测试如何用最小断言覆盖薄子类

`BinaryQuantizedDenseVectorFieldTest` 只有两个测试方法。`fieldDefinition_correctConfiguration_shouldLoadSchemaField` 加载正常 schema，断言字段存在、类型可强转、维度为 4、indexed 与 stored 为真；`fieldDefinition_flatAlgorithm_shouldThrowException` 用 `assertConfigs` 加载坏 schema，断言异常消息包含那句 flat 不支持。测试尾部的注释明确："没有主要接口差异，依赖父类测试做验证；没有外部可见状态差异，内部实现在 Lucene 层测试"。这个测试策略与 48 行的类体量匹配——**薄子类的测试重点不是算法正确性，而是"接线没接错"**：类型名能加载、维度能读对、非法组合能被拒。两个测试加起来不到三十行断言，却恰好覆盖了一个薄子类最容易出错的三种接线方式。

### 第十七步：与父类 flat 字段的查询能力对照

把子类与父类的 flat 路径并排看，能确认量化字段的查询入口是完整的。父类 `buildKnnVectorsFormat` 在 `FLAT_ALGORITHM` 时返回 `Solr101FlatVectorFormat`，同时 `checkKnnQueryParsersSupported` 抛 `BAD_REQUEST` 把用户导向 `vectorSimilarity()` 函数查询——flat 字段可写可存，但不能走 `{!knn}` 解析器。子类从 `init` 里就排除 flat，`checkKnnQueryParsersSupported` 因此永不抛错，`{!knn}` 路径全程可用。两条路径的能力差异不是"量化比 flat 多一个功能"，而是"量化必须配 HNSW 图才能做粗筛，flat 天生没有图可用"。理解这一点，就不会试图给量化字段配 flat 来省建图开销——那正是子类在第一道关卡就拒绝的组合。

### 第十八步：量化内核的仓库边界

整条链路里 Solr 仓负责的部分到 `buildKnnVectorsFormat` 返回格式对象为止。向量怎么压成单比特、nibble 查询怎么做粗筛、HNSW 图怎么在建库期构造、重排时全精度值从哪取——这些都在 Lucene 仓的 `Lucene104HnswScalarQuantizedVectorsFormat` 及其配套 codec 里。测试注释把这一点写死为"internal implementation is tested at Lucene level"。因此本页不写"召回率 95%"这类具体数字：Solr 仓既不产生也不保存它们，真实数值取决于数据集、维度、编码与 Lucene 实现，只能通过基准测试获得。第二张图的曲线是机制示意而非实测数据，读者应把它当作"往哪个方向调"的指南，而不是"能调到多少"的承诺。

## 一次操作里数据怎么变

跟踪一个 `vectorDimension=4` 的量化字段，从 schema 声明走到一次带重排的查询，看六个量：类型声明、初始化结果、写入产物、查询候选、重排动作、返回集合。

| 步 | 阶段 | 关键对象 | 发生的事 | 结果 |
|---|---|---|---|---|
| 0 | 声明 | `knn_vector_binary_quantized` | class 指向子类、维度 4、无额外参数 | 字段类型待加载 |
| 1 | 初始化 | `init` / `super.init` | 父类读完全部参数，子类检查算法非 flat | 量化字段定型 |
| 2 | 写入 | `createFields` | 父类把 4 分量写成 KNN 字段与 4 个 stored 值 | 索引近似、原文完整 |
| 3 | 查询入口 | `getKnnVectorQuery` | `isQuantized()` 为 true，重排倍数保留 | 开关打开 |
| 4 | 粗筛 | `SolrKnnFloatVectorQuery` | `candidateTopK = topK × rerankOversample` | 候选池放大 |
| 5 | 重排 | `SolrRescoreTopNQuery` | 用全精度查询向量精算候选相似度 | 截回 topK |

### 第 0 步：schema 里只换类型名

`schema-densevector-bq.xml` 给出的最小声明把 `class` 改成 `solr.BinaryQuantizedDenseVectorField`，保留 `vectorDimension="4"`，字段 `v_bq` 声明 `indexed="true" stored="true"`。没有 `vectorEncoding`、没有 `similarityFunction`、没有 `knnAlgorithm`——全部走父类默认。这一步说明迁移成本：从 `DenseVectorField` 换到量化字段，使用者只需要改 class 名，其余 schema 不动。

### 第 1 步：初始化先父类后子类

`super.init` 读维度 4、默认 FLOAT32 编码、默认 EUCLIDEAN 相似度、默认 HNSW 算法，清掉多值与反反转位。回到子类，`FLAT_ALGORITHM.equals(getKnnAlgorithm())` 为 false，不抛异常。字段类型对象定型，但没有立刻构造向量格式——格式是在 codec 层调 `buildKnnVectorsFormat()` 时才造的。初始化期只做"拒绝非法组合"这一件事。

### 第 2 步：写入走父类两条分支

`createFields` 继承父类：先 `getVectorBuilder(value, INDEX)` 拿到 `FloatDenseVectorParser`，若 `indexed()` 为真就 `createField` 包成 `KnnFloatVectorField`；若 `stored()` 为真就逐个分量加 `getStoredField`。维度 4 得到 4 个 stored 值。量化发生在 Lucene 写盘阶段——Solr 交出去的是全精度 `float[]`，压缩由量化格式完成。所以"索引里存的是 1 比特"与"stored 原文是 4 个浮点"并不矛盾，它们是同一字段的两份独立表示。

### 第 3 步：查询开关由布尔值决定

`{!knn}` 解析路径最终调到 `getKnnVectorQuery`，其中 `resolveRerankOversample` 读 `isQuantized()`。子类返回 true，若查询带 `rerankOversample=4`，返回值就是 4 而非被压回 1。换成全精度字段，同样的参数会得到警告和 1——**同一个查询参数在两类字段上行为不同，根源就是这一个方法覆盖**。

### 第 4 步：候选池按倍数放大

`candidateTopK = topK * rerankOversample`：`topK=10`、倍数 4 得 40。`SolrKnnFloatVectorQuery` 在量化图上粗筛出 40 个候选，比较用的是 nibble 精度与单比特存储表示，速度快、内存省。这一步是"用近似换速度"的兑现点，也是重排能补回召回的前提——候选池不够大，重排再精确也救不回被粗筛漏掉的真正近邻。

### 第 5 步：全精度重排截回 topK

`SolrRescoreTopNQuery` 拿 `FullPrecisionFloatVectorSimilarityValuesSource` 对 40 个候选按原始查询向量与相似度函数重算，保留前 10 个。返回给用户的是重排后的结果，不是粗筛顺序。整条链路的净效果是：**索引侧省内存、粗筛侧省计算、重排侧花少量代价换回召回**——三段各自承担一部分交易，任何一段被拿掉都不成立。

## 关键取舍

### 取舍一：薄子类继承 vs. 独立实现

子类只有三个方法覆盖，全部语义复用父类。好处是维度校验、编码解析、查询构造这些细节不会分叉；代价是子类被父类的实现细节绑定——比如 `getKnnVectorQuery` 里 BYTE 分支没用 `candidateTopK`，子类无法单独修正。这是"用继承换一致性"的典型交易。

### 取舍二：单比特存储 vs. nibble 查询

`SINGLE_BIT_QUERY_NIBBLE` 把存储压到 1 比特、查询放宽到 4 比特。好处是索引体积大幅下降且粗筛比较能利用字节级位运算批量操作；代价是查询精度不是全精度，必须靠重排补偿。若把查询也压到 1 比特，粗筛太快但召回损失更大；若查询用全精度，就失去了量化查询的速度优势。

### 取舍三：加载期拒 flat vs. 查询期拒 flat

子类在 `init` 里拒、父类在 `checkKnnQueryParsersSupported` 里再拒。好处是配置错误尽早暴露且有双保险；代价是同一条规则出现在两处，未来若允许 flat + 量化组合需要同时改两个地方。

### 取舍四：重排开关默认关闭 vs. 量化字段打开

父类把 `rerankOversample` 对非量化字段压回 1，子类翻成 true 才放开。好处是普通字段不为用不上的重排付代价；代价是这个布尔值是隐式契约——用户必须知道"量化字段才支持重排"，否则会以为参数没生效是 bug。测试没覆盖重排路径，因为它在 Lucene 层。

### 取舍五：固定量化位数 vs. 可调旋钮

Solr 层把量化编码写死为 `SINGLE_BIT_QUERY_NIBBLE`，不提供位数配置。好处是行为可预测、测试面小；代价是用户无法针对数据集调量化精度。真正可调的是 HNSW 图参数与查询重排倍数——**把"可调项"与"固有属性"分清，是理解这一页的前提**。

### 取舍六：stored 原文全精度 vs. 索引量化

索引侧交给 Lucene 量化，stored 侧保留解析后的原始分量。好处是展示、再索引、迁移都不丢信息；代价是 stored 字段另占一份空间，且 FLOAT32 编码下 4 维向量会产生 4 个 stored 值。这是"检索近似、数据无损"的常规取舍。

## 边界与常见误解

**误解一：以为量化算法在 Solr 仓实现。** 子类只有 48 行，量化内核在 Lucene 的 `Lucene104HnswScalarQuantizedVectorsFormat`，测试注释也写明内部实现在 Lucene 层测试。

**误解二：以为"二值量化"意味着查询也用 1 比特。** 编码常量是 `SINGLE_BIT_QUERY_NIBBLE`：存储 1 比特，查询 4 比特，重排时才回到全精度。

**误解三：以为有"量化位数"这个可调参数。** Solr 层没有位宽配置，用户能调的是 `hnswM`、`hnswEfConstruction` 与查询侧的 `rerankOversample`。

**误解四：以为量化字段能用 flat 算法。** 子类 `init` 在 schema 加载期就抛 `BAD_REQUEST`，测试 `fieldDefinition_flatAlgorithm_shouldThrowException` 专门覆盖这一拒绝。

**误解五：以为 `isQuantized()` 只是一个描述性标记。** 它直接决定 `resolveRerankOversample` 是否压制倍数，进而决定全精度重排分支能否执行。

**误解六：以为非量化字段也能靠 `rerankOversample` 提召回。** 父类对该值打警告并压回 1，只有量化子类翻成 true 才生效。

**误解七：以为量化会改变 stored 原文。** `createFields` 继承父类，FLOAT32 下逐分量写 stored 值，存的仍是解析出的全精度分量；量化只作用于索引表示。

**误解八：以为 BYTE 编码的量化字段重排也会放大候选池。** `getKnnVectorQuery` 的 BYTE 分支传的是原始 `topK` 而非 `candidateTopK`，倍数对它不起预期作用。

**误解九：以为这一页能给出确切的内存下降与召回数字。** Solr 仓不保存也不测试这些数值，第二张曲线是机制示意而非实测数据。

**误解十：以为量化字段可以有 DocValues。** `checkSchemaField` 继承自父类，对 `field.hasDocValues()` 直接抛 `SERVER_ERROR`，与全精度向量字段一致。

**误解十一：以为子类会重新定义维度或相似度。** 子类没有任何自有字段，`getDimension()`、`getSimilarityFunction()` 等 getter 全部继承父类，读到的是父类 `init` 存下的值。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/schema/BinaryQuantizedDenseVectorField.java` | `init` / `isQuantized` / `buildKnnVectorsFormat` | 子类全部三个改写点 |
| `solr/core/src/java/org/apache/solr/schema/BinaryQuantizedDenseVectorField.java` | `SINGLE_BIT_QUERY_NIBBLE` | 量化编码常量，决定存储与查询精度 |
| `solr/core/src/java/org/apache/solr/schema/DenseVectorField.java` | `resolveRerankOversample` / `getKnnVectorQuery` | 重排开关与全精度重排构造 |
| `solr/core/src/test/org/apache/solr/schema/BinaryQuantizedDenseVectorFieldTest.java` | `fieldDefinition_flatAlgorithm_shouldThrowException` | flat 被加载期拒绝的测试证据 |
| `solr/core/src/test-files/solr/collection1/conf/schema-densevector-bq.xml` | `knn_vector_binary_quantized` | 最小字段类型声明的实际样子 |

## 参考

- [Apache Solr 官方仓库](https://github.com/apache/solr)：`BinaryQuantizedDenseVectorField` 与父类 `DenseVectorField` 的源码出处。
- [Solr 向量字段文档](https://solr.apache.org/guide/solr/latest/query-guide/dense-vector-search.html)：向量字段类型与 KNN 查询的官方说明。
- [Lucene 标量量化格式文档](https://lucene.apache.org/core/9_1_0/core/org/apache/lucene/codecs/lucene90/Lucene90ScalarQuantizedVectorsFormat.html)：标量量化编码与格式构造的底层定义（Lucene 仓实现，非 Solr 仓）。
- [Solr 二值量化字段源码文件](https://github.com/apache/solr/blob/main/solr/core/src/java/org/apache/solr/schema/BinaryQuantizedDenseVectorField.java)：子类三个方法的直接出处。

## 与主核 / AI 的关系

主核用定长页存行、WAL 保 durable，Solr 用量化格式存近似向量、重排补召回。四条工程启示：

1. **薄子类的价值在"改哪些开关"而非"加多少代码"。** 48 行的类只动三个方法，把算法细节全留给父类和 Lucene——评审时应先问"它改了哪几个决策点"，而不是"它有多少行"。

2. **分清固有属性与可调参数。** 量化位宽是编码固有的，HNSW 度数与重排倍数才可调。把这两类混在一起会让用户去找不存在的旋钮，也会让文档写出错误的权衡轴。

3. **两段式设计要写清每段的代价。** 量化粗筛省内存、全精度重排花回一部分换召回。任何只讲"省内存"或只讲"提召回"的说明都丢了一半事实。

4. **布尔开关可能是隐式契约。** `isQuantized()` 从 false 翻到 true 就激活了一整条重排链。agent 系统里的能力标记（是否支持流式、是否可重试）也应显式列出它打开了哪些下游分支，而不是散落在各处 `if` 里。
