---
project: solr
feature: densevectorfield-dimension-encoding
title: DenseVectorField 的维度与编码
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/schema/DenseVectorField.java
    symbols: [DenseVectorField, init, KNN_VECTOR_DIMENSION, dimension, vectorEncoding, knnAlgorithm, hnswM, hnswEfConstruction, DEFAULT_VECTOR_ENCODING, DEFAULT_SIMILARITY, checkSchemaField, createFields, createField, getDenseVectorFieldType, getVectorBuilder, buildKnnVectorsFormat, getKnnVectorQuery, checkKnnQueryParsersSupported, enableDocValuesByDefault, isQuantized]
  - path: solr/core/src/java/org/apache/solr/util/vector/DenseVectorParser.java
    symbols: [DenseVectorParser, BuilderPhase, parseVector, parseIndexVector, parseQueryVector, checkVectorDimension, builderPhase]
  - path: solr/core/src/java/org/apache/solr/util/vector/FloatDenseVectorParser.java
    symbols: [FloatDenseVectorParser, getFloatVector, addNumberElement, addStringElement]
  - path: solr/core/src/java/org/apache/solr/util/vector/ByteDenseVectorParser.java
    symbols: [ByteDenseVectorParser, getByteVector, addNumberElement, addStringElement]
---

# DenseVectorField 的维度与编码

## 先讲个场景

你要给一批商品图片建语义检索：每张图片先由一个模型算成 768 维浮点向量，再写进 Solr，查询时把用户的问题也转成 768 维向量，找出最相近的若干张。这里有三个必须先定死的约定。第一，维度必须固定——768 维的字段不能收 512 维的向量，否则两个向量根本没有可比性。第二，取值怎么编码——每个分量是 32 位浮点还是一个字节整数，决定了每个文档占多少字节、精度损失多少。第三，相似度与索引算法——默认用欧氏距离与 HNSW 图，但这都是字段类型初始化时定下的，写入时不能临时改。

`DenseVectorField` 就是把这三个约定固化在字段类型上的机制。它在 `init` 里读 `vectorDimension`、`vectorEncoding`、`similarityFunction`、`knnAlgorithm` 这些参数，写入时按编码把输入解析成 `float[]` 或 `byte[]`，交给 Lucene 的 `KnnFloatVectorField` / `KnnByteVectorField`。最关键的一点：**维度不符在解析阶段就抛 `BAD_REQUEST`，坏向量进不了索引**。这一页沿着初始化、解析、编码、校验四段，把这条路径讲透，并明确哪些查询被这个字段类型拒绝。

<figure class="wiki-viz" data-viz="solr-densevector-dimension-blocks" data-kind="struct-layout" data-title="向量字段在索引中按文档号排列的定长块"></figure>

## 一句话职责

`DenseVectorField` 声明固定维度与编码，写入时由 `DenseVectorParser.checkVectorDimension` 校验长度、由具体 parser 转成 `float[]` 或 `byte[]`，再由 `createField` 包成 Lucene 的 KNN 向量字段，任何维度不符或格式错误都在写索引之前被拒。

## 机制是什么

### 维度是必填参数，缺失直接报错

`DenseVectorField.init` 用 `ofNullable(args.get(KNN_VECTOR_DIMENSION)).map(Integer::parseInt).orElseThrow(...)` 读维度。缺了 `vectorDimension` 就抛 `SERVER_ERROR`，消息是 "the vector dimension is a mandatory parameter"。这不是默认值兜底，而是强制声明——因为维度一旦写进索引就决定了所有后续向量的形状，无法事后推断。读完后 `args.remove(KNN_VECTOR_DIMENSION)`，把这个参数从留给父类的配置里消费掉。

### 编码有两种：FLOAT32 与 BYTE

`vectorEncoding` 从 `VECTOR_ENCODING` 参数读取，用 `VectorEncoding.valueOf(value.toUpperCase(Locale.ROOT))` 解析，缺省用 `DEFAULT_VECTOR_ENCODING = VectorEncoding.FLOAT32`。`VectorEncoding` 只有两个取值：FLOAT32 表示每分量一个 32 位浮点，BYTE 表示每分量一个字节。编码直接决定 parser 类型与最终 Lucene 字段类型——FLOAT32 走 `FloatDenseVectorParser` 与 `KnnFloatVectorField`，BYTE 走 `ByteDenseVectorParser` 与 `KnnByteVectorField`。

### 相似度默认欧氏，算法默认 HNSW

`similarityFunction` 缺省为 `DEFAULT_SIMILARITY = VectorSimilarityFunction.EUCLIDEAN`，即 L2 距离；`knnAlgorithm` 缺省为 `DEFAULT_KNN_ALGORITHM = HNSW_ALGORITHM`（字符串 "hnsw"）。另有 `FLAT_ALGORITHM`（"flat"）与 `CAGRA_HNSW_ALGORITHM`（"cagra_hnsw"）两个常量。类注释写明默认相似度是 EUCLIDEAN_HNSW、默认算法是 HNSW。`buildKnnVectorsFormat` 据此决定用哪种向量格式：flat 走 `Solr101FlatVectorFormat`，其余走 `Lucene99HnswVectorsFormat(hnswM, hnswEfConstruction)`。

### HNSW 调参参数有新旧两套名字

`hnswM` 优先读 `HNSW_M`，没有则回落旧的 `hnswMaxConnections`，再没有用 `DEFAULT_MAX_CONN`；`hnswEfConstruction` 优先读 `HNSW_EF_CONSTRUCTION`，回落 `hnswBeamWidth`，再没有用 `DEFAULT_BEAM_WIDTH`。`init` 开头对旧参数名打 `log.warn`，提示改用新名字。此外还有一整组 `CUVS_*` 参数（写线程数、图度数、层数等），各有 `DEFAULT_CUVS_*` 常量兜底——这些服务于 GPU 加速的 cagra_hnsw 路径。

### 多值与反反转被显式关掉

`init` 末尾执行 `this.properties &= ~MULTIVALUED` 与 `this.properties &= ~UNINVERTIBLE`。前者说明一个向量字段只存一个定长向量，不是多值字段；后者说明它不支持从倒排反推取值。`enableDocValuesByDefault()` 返回 false，`checkSchemaField` 更严格：字段只要有 docValues 就抛 `SERVER_ERROR`，消息是 "DenseVectorField fields can not have docValues"。向量字段的列式表示由 KNN 格式负责，不走普通 DocValues 通道。

### 维度写进字段元数据

`createField` 用的不是普通 `FieldType`，而是 `getDenseVectorFieldType()` 造的一个匿名子类，覆盖了 `vectorDimension()`、`vectorEncoding()`、`vectorSimilarityFunction()` 三个方法，把字段类型里保存的三个约定交给 Lucene。方法注释说明这样做是为了支持超过 Lucene 硬编码上限的维度——这是一个"绕过默认上限"的显式手段。`checkSchemaField` 里对超过 `KnnVectorsFormat.DEFAULT_MAX_DIMENSIONS` 的情况只打警告不抛错，注释提醒这是未测试区域，生产使用要额外基准测试。

### 解析阶段就把住维度关

`DenseVectorParser.checkVectorDimension(int inputVectorDimension)` 只做一件事：不等于字段声明的 `dimension` 就抛 `BAD_REQUEST`，消息写明实际大小与期望大小。`parseIndexVector` 对 `float[]`、`double[]`、`List` 三种输入都先调它，`parseQueryVector` 对切分后的字符串数组也调它。因此无论写入还是查询，维度错误都在构造 `float[]` / `byte[]` 之前被拦下——这是"坏向量不污染索引"的第一道闸门。

<figure class="wiki-viz" data-viz="solr-densevector-encode-branches" data-kind="flow-chart" data-title="向量写入时的维度校验与编码分支"></figure>

## 数据结构长什么样

### 字段类型保存的约定

`DenseVectorField` 的实例字段有 `dimension`（int）、`similarityFunction`（`VectorSimilarityFunction`）、`knnAlgorithm`（String）、`vectorEncoding`（`VectorEncoding`）、`hnswM` / `hnswEfConstruction`（int），再加六个 `cuvs*` 参数。这些值全在 `init` 里一次性确定，之后通过 `getDimension()`、`getSimilarityFunction()`、`getVectorEncoding()` 等 getter 暴露。字段类型对象是 schema 级共享的——所有引用该类型的字段都遵守同一套维度与编码，改类型定义等于改所有字段的契约。

### 两种编码的定长块

FLOAT32 编码下一个文档占 `dimension × 4` 字节，BYTE 编码下占 `dimension × 1` 字节。`DenseVectorField` 本身不直接算这个字节数——它把 `float[]` 或 `byte[]` 交给 `KnnFloatVectorField` / `KnnByteVectorField`，由 Lucene 的 KNN 格式写成按文档号排列的向量数据。维度信息以 `vectorDimension()` 的形式写进匿名 `FieldType` 元数据，读取时 Lucene 按这个维度定位每个文档的定长块。图中"每文档一段定长字节、维度进元数据"正是这个事实的图示——本仓只到字段类型这一层，向量的物理压缩与 HNSW 建图在 Lucene 仓，不在 Solr 仓内。

### parser 的公共骨架

`DenseVectorParser` 持有 `BuilderPhase builderPhase`、`int dimension`、`Object inputValue` 三个字段。`BuilderPhase` 枚举只有 INDEX 与 QUERY 两个值，`parseVector()` 按 phase 分派到 `parseIndexVector()` 或 `parseQueryVector()`。抽象的 `addNumberElement(Number)` 与 `addStringElement(String)` 由子类实现——FLOAT32 子类写 `float[]`，BYTE 子类写 `byte[]`。这种"骨架固定、数组类型由子类定"的结构，让维度校验与格式判断只写一遍。

### 索引输入的三种形态

`parseIndexVector` 接受三类输入：`float[]`、`double[]`、`List<?>`。前两类直接按长度校验后逐元素 `addNumberElement`；`List` 则先看首元素类型——`CharSequence` 就走 `addStringElement`（如 JSON  Loader 传来的字符串数组），`Number` 就走 `addNumberElement`（如 Javabin  Loader 传来的浮点列表）。`DenseVectorField.getVectorBuilder` 的注释专门列了这条来源链：XMLLoader/CSVLoader 产出 `List<String>`，JsonLoader 产出 `List<Double>`，JavabinLoader 产出 `List<Float>`。不同 Loader 的形态差异在这一层被统一。

### 查询输入的字符串形态

`parseQueryVector` 只接受字符串：必须以 `[` 开头、`]` 结尾，否则抛 `BAD_REQUEST`；然后 `substring(1, length-1).split(",")` 切分，先校验长度再逐元素 `addStringElement(elements[i].trim())`。单个元素解析失败（`NumberFormatException`）也转成 `BAD_REQUEST`，消息带上出错的具体元素。注意查询路径不接受数组对象，只接受方括号包裹的文本——这是它与索引路径在输入形态上的关键差别。

### stored 字段的另一种排布

`createFields` 里若 `field.stored()` 为真，还会额外加 stored 字段。FLOAT32 编码逐个分量加 `getStoredField(field, vectorElement)`，也就是把 768 个浮点拆成 768 个 stored 值；BYTE 编码则只加一个 `new StoredField(field.getName(), vectorBuilder.getByteVector())`，把整个字节数组作为一个 stored 值。这是索引向量之外的另一份存储，用于取回原文而非检索——与倒排/向量索引表示相互独立。

### 非量化字段的定位

`isQuantized()` 返回 false，说明 `DenseVectorField` 存的是全精度向量；量化场景由 `BinaryQuantizedDenseVectorField` 等子类负责。`resolveRerankOversample` 里，非量化字段传任何 `rerankOversample` 都只打警告并返回 1，理由是"重排序只改善量化向量字段的召回"。`getKnnVectorQuery` 里的 `candidateTopK = topK * rerankOversample` 因此对普通 DenseVectorField 恒等于 topK——这是理解"什么时候需要重排序"的关键事实。

## 怎么实现的

### 第一步：init 读取必填维度

`DenseVectorField.init` 第一件实质工作是读 `vectorDimension`。它用 `ofNullable(args.get(KNN_VECTOR_DIMENSION)).map(Integer::parseInt).orElseThrow(...)`，缺失抛 `SERVER_ERROR`，解析失败则由 `Integer.parseInt` 的异常冒泡。读成功后立刻 `args.remove(KNN_VECTOR_DIMENSION)`，确保这个字段类型专用参数不会被父类当成普通 init 参数再解析一遍。维度的必填性意味着 schema 里每个 dense vector 字段都必须显式声明它，没有"自动探测维度"这回事。

### 第二步：解析相似度与算法字符串

接着读 `KNN_SIMILARITY_FUNCTION`，用 `VectorSimilarityFunction.valueOf(value.toUpperCase(Locale.ROOT))` 把配置字符串转成枚举，缺省用 `DEFAULT_SIMILARITY`（EUCLIDEAN）。`knnAlgorithm` 则直接 `args.getOrDefault(KNN_ALGORITHM, DEFAULT_KNN_ALGORITHM)`，不做枚举转换，是一个自由字符串——但它后续只在 `buildKnnVectorsFormat` 里与 `FLAT_ALGORITHM` 比较，其余值一律走 HNSW 分支。读完后两个参数都从 args 里移除。大写归一化让配置里写 `euclidean` 或 `EUCLIDEAN` 都能解析。

### 第三步：解析编码并确定 parser 家族

`vectorEncoding` 用 `VectorEncoding.valueOf(value.toUpperCase(Locale.ROOT))` 解析，缺省 FLOAT32。这个字段后续有四处用途：`getVectorBuilder` 据此选 parser，`createField` 据此选 Lucene 字段类，`createFields` 的 stored 分支据此决定加一个还是多个 StoredField，`checkSchemaField` 的维度告警按 encoding 分两个 case（但逻辑相同，都是打警告）。编码一旦定下，写入和查询两侧必须用同一种——查询侧 `getKnnVectorQuery` 也按 `vectorEncoding` 分派。

### 第四步：新旧 HNSW 参数名兼容

`hnswM` 的读取顺序是：`HNSW_M` → `HNSW_MAX_CONNECTIONS`（旧名）→ `DEFAULT_MAX_CONN`。`hnswEfConstruction` 同理：`HNSW_EF_CONSTRUCTION` → `HNSW_BEAM_WIDTH`（旧名）→ `DEFAULT_BEAM_WIDTH`。`init` 开头检测到旧名字就 `log.warn`，提示改用新名。两个参数最后都被 `args.remove`。这段逻辑是向后兼容的典型做法：保留旧配置的可用性，同时通过日志引导迁移，而不是直接拒绝旧名字。

### 第五步：读取 CUVS 参数组

六个 CUVS 参数各自用 `ofNullable(...).map(Integer::parseInt).orElse(DEFAULT_CUVS_*)` 读取并移除。默认值分别是 `DEFAULT_CUVS_WRITER_THREADS = 32`、`DEFAULT_CUVS_INT_GRAPH_DEGREE = 128`、`DEFAULT_CUVS_GRAPH_DEGREE = 64`、`DEFAULT_CUVS_HNSW_LAYERS = 1`、`DEFAULT_CUVS_HNSW_MAX_CONNECTIONS = 16`、`DEFAULT_CUVS_HNSW_EF_CONSTRUCTION = 100`。这些参数与 HNSW 参数并存，服务于 GPU 图构建的调优；普通 FLOAT32/HNSW 路径不会用到，但字段类型对象仍把它们保存下来。

### 第六步：关掉多值与反反转

`init` 末尾 `properties &= ~MULTIVALUED` 与 `properties &= ~UNINVERTIBLE` 把两个属性位清掉。前者保证一个文档只有一个定长向量——多值向量由 `LateInteractionVectorField` 负责，不是这个类型；后者让它不参与从倒排反推取值的机制。`enableDocValuesByDefault()` 覆盖为 false，所以父类 `FieldType.setArgs` 不会给它置 DOC_VALUES 位；`checkSchemaField` 再补一刀，只要字段声明 docValues 就抛 `SERVER_ERROR`。三层防线确保向量字段不会被误当成普通可排序列。

### 第七步：字段构造期校验

`checkSchemaField` 先调 `super.checkSchemaField(field)` 走父类校验，再检查 docValues，最后对两种 encoding 都做维度上限告警：维度超过 `KnnVectorsFormat.DEFAULT_MAX_DIMENSIONS` 就 `log.warn`，说这是未测试区域、生产要额外基准测试。注意这里只是警告不是拒绝——源码注释明确 `getDenseVectorFieldType` 的匿名 FieldType 就是为了支持超过硬编码上限的维度。因此"超维度"是允许但需自担风险的路径，与"维度不符"的硬拒绝性质完全不同。

### 第八步：createFields 决定索引与存储两份产物

`createFields` 先用 `getVectorBuilder(value, BuilderPhase.INDEX)` 拿到 parser。若 `field.indexed()` 为真，加一个 `createField(field, vectorBuilder)` 得到的 KNN 字段；若 `field.stored()` 为真，按 encoding 加 stored 字段。整个过程用 try/catch 包住 `RuntimeException`，捕获后抛 `SERVER_ERROR`，消息带上字段与原始值——所以解析异常在这里被统一包装，调用方看到的是"为某字段从某值创建字段出错"，而不是裸的 `NumberFormatException`。

### 第九步：parser 的懒解析

`getVectorBuilder` 只负责 new 出 `FloatDenseVectorParser` 或 `ByteDenseVectorParser`，此时还没解析。`FloatDenseVectorParser.getFloatVector()` 里 `if (vector == null) { vector = new float[dimension]; parseVector(); }`，`ByteDenseVectorParser.getByteVector()` 同理用 `new byte[dimension]`。数组长度直接取自字段声明的 dimension——这意味着 parser 的输出数组永远是定长的，输入多一个或少一个元素都会在 `checkVectorDimension` 处被拦，不会造成数组越界或留空。

### 第十步：索引路径的三类输入

`parseIndexVector` 依次判断：`inputValue instanceof float[] fa` 时 `checkVectorDimension(fa.length)` 后逐元素加；`double[] da` 同理但强转 float；否则要求 `List<?>`，不是 List 就抛 `BAD_REQUEST`。对 List，先 `checkVectorDimension(inputVector.size())`，再看首元素：`CharSequence` 走 `addStringElement`（逐个 `Float.parseFloat` 或 `Byte.parseByte`），`Number` 走 `addNumberElement`（`floatValue()` 或 `byteValue()`）。每个元素解析失败都转成带具体元素值的 `BAD_REQUEST`。

### 第十一步：查询路径的字符串解析

`parseQueryVector` 把 `inputValue.toString()` 作为唯一输入，先验证首尾的 `[` `]`，再 `substring(1, length-1).split(",")`，对结果 `checkVectorDimension(elements.length)`，最后逐元素 `trim()` 后 `addStringElement`。查询向量因此只能以字符串形式提交，不能用数组对象。维度校验在切分之后、逐元素解析之前，所以 "[1,2,3" 这类元素格式错误与元素个数错误会分别给出不同的 `BAD_REQUEST` 消息，排查时能区分。

### 第十二步：维度不符的拒绝路径

`checkVectorDimension` 的实现只有一行判断：`inputVectorDimension != dimension` 就抛 `BAD_REQUEST`，消息是 "incorrect vector dimension. The vector value has size X while it is expected a vector with size Y"。这个异常在 `createFields` 的 catch 里被包成 `SERVER_ERROR`，在查询侧则直接从 `getKnnVectorQuery` → `getVectorBuilder` → `getFloatVector` 链上抛出。无论哪条路，异常都在构造 Lucene 字段之前发生，所以维度错误的文档不会写进索引——这是"坏向量不污染索引"最直接的证据。

### 第十三步：createField 构造 Lucene 字段

`createField` 先 `getDenseVectorFieldType()` 拿到匿名 FieldType，再按 vectorEncoding 分派：BYTE 用 `new KnnByteVectorField(name, vectorBuilder.getByteVector(), type)`，FLOAT32 用 `new KnnFloatVectorField(name, vectorBuilder.getFloatVector(), type)`，其余取值抛 `SERVER_ERROR`。匿名 FieldType 覆盖了 `vectorDimension()`、`vectorEncoding()`、`vectorSimilarityFunction()`，把 Solr 字段类型的三个约定原样交给 Lucene。Solr 在这一层只做字段包装，向量如何编码成字节、HNSW 图怎么建，都在 Lucene 仓。

### 第十四步：向量格式由算法决定

`buildKnnVectorsFormat` 只判断一件事：`FLAT_ALGORITHM.equals(knnAlgorithm)` 为真就 `new Solr101FlatVectorFormat()`，否则 `new Lucene99HnswVectorsFormat(hnswM, hnswEfConstruction)`。因此 `cagra_hnsw` 这个常量虽然定义了，但在该方法里仍落到 HNSW 分支——不要以为配置了它就一定是 GPU 路径。配套地，`checkKnnQueryParsersSupported` 对 flat 字段直接抛 `BAD_REQUEST`，提示改用 `vectorSimilarity()` 函数查询——flat 字段可写可存，但不支持 `{!knn}` 查询解析器。

### 第十五步：查询构造与重排序

`getKnnVectorQuery` 先调 `checkKnnQueryParsersSupported`，再用 `getVectorBuilder(vectorToSearch, QUERY)` 解析查询向量。`candidateTopK = topK * rerankOversample`，FLOAT32 造 `SolrKnnFloatVectorQuery`，BYTE 造 `SolrKnnByteVectorQuery`；有 `filteredSearchThreshold` 时附 `KnnSearchStrategy.Hnsw`，有 seedQuery 时包 `SeededKnnVectorQuery`，开启 earlyTermination 时包 `PatienceKnnVectorQuery`。`rerankOversample > 1` 时用 `SolrRescoreTopNQuery` 加全精度重排——但普通 DenseVectorField 的 `isQuantized()` 为 false，`resolveRerankOversample` 会把它压回 1，所以这条重排分支实际只在量化子类里生效。

### 第十六步：被明确拒绝的查询

`getFieldQuery` 抛 `BAD_REQUEST`，提示用 `{!knn}` 解析器；`getRangeQuery` 只在两端都为 null（即 `[* TO *]`）时返回 `FieldExistsQuery`，有界范围一律拒绝；`getSortField` 直接抛 `BAD_REQUEST` 说不能对向量字段排序；`getExistenceQuery` 返回 `FieldExistsQuery`。`getValueSource` 按 encoding 返回 `FloatKnnVectorFieldSource` 或 `ByteKnnVectorFieldSource`。这一组拒绝划清了向量字段的能力边界：它只做 KNN 与存在性检查，不做传统字段查询。

<figure class="wiki-viz" data-viz="solr-densevector-encoding-matrix" data-kind="matrix-grid" data-title="两种编码与关键查询能力的可行与拒绝矩阵"></figure>

## 一次操作里数据怎么变

跟踪一个 `vectorDimension=4`、`vectorEncoding=FLOAT32` 的字段，写入 `[0.1, 0.2, 0.3, 0.4]`，再分别写入长度 3 与 5 的坏向量，看五个量：字段约定、parser 状态、校验结果、索引产物、错误形态。

| 步 | 阶段 | 关键对象 | 发生的事 | 结果 |
|---|---|---|---|---|
| 0 | 初始化 | `DenseVectorField.init` | 读 dimension=4、FLOAT32、EUCLIDEAN、hnsw | 字段类型定型 |
| 1 | 构造 parser | `getVectorBuilder` | new `FloatDenseVectorParser(4, input, INDEX)` | 尚未解析 |
| 2 | 校验 | `checkVectorDimension` | 长度 4 等于 dimension | 通过 |
| 3 | 编码 | `getFloatVector` | `new float[4]` 后逐元素填值 | 定长数组就绪 |
| 4 | 写字段 | `createField` | 包成 `KnnFloatVectorField` | 进入索引 |
| 5 | 坏向量 | `checkVectorDimension` | 长度 3 或 5 不等于 4 | 抛异常拒绝 |

### 第 0 步：字段类型先定型

`init` 把四个约定锁进字段类型对象：dimension=4、vectorEncoding=FLOAT32、similarityFunction=EUCLIDEAN、knnAlgorithm=hnsw，附带 hnswM 与 hnswEfConstruction 的默认值。同时清掉 MULTIVALUED 与 UNINVERTIBLE 位。此时还没见到任何实际向量——字段类型只是声明了"合法向量必须长什么样"。

### 第 1 步：parser 是懒的

`createFields` 调 `getVectorBuilder(value, INDEX)` 得到 `FloatDenseVectorParser`。构造函数只保存 `dimension`、`inputValue`、`builderPhase`，把 `curPosition` 置 0，不解析。`vector` 数组仍是 null，直到 `getFloatVector()` 被调用才 `new float[4]` 并 `parseVector()`。懒解析让"先构造后决定用不用"成为可能。

### 第 2 步：维度校验发生在填充之前

`parseIndexVector` 看到输入是 `List<Double>`，先 `checkVectorDimension(4)`。4 等于字段 dimension，通过。若输入是 3 或 5 个元素，这里立刻抛 `BAD_REQUEST`，数组还没被填充、Lucene 字段还没被构造——这是坏向量无法进入索引的关键时序。

### 第 3 步：按编码填给定长数组

校验通过后，`getFloatVector()` 已分配 `new float[4]`，`parseIndexVector` 逐元素调 `addNumberElement`，`FloatDenseVectorParser` 执行 `vector[curPosition++] = element.floatValue()`。四个分量被写成连续的 float，数组长度恒为 4。BYTE 编码走 `ByteDenseVectorParser`，分配 `new byte[4]`，`element.byteValue()` 写入——分量被压到一个字节，精度换空间。

### 第 4 步：包装成 Lucene 字段

`createField` 用匿名 FieldType（覆盖三个向量相关方法）把 `float[]` 包成 `KnnFloatVectorField`。若字段还声明了 stored，`createFields` 会额外加四个 `getStoredField`，把原始分量另存一份。索引向量与 stored 原文各走各的路：前者供 KNN 检索，后者供取回展示。

### 第 5 步：坏向量被拒的两个时点

长度 3 的输入在 `checkVectorDimension(3)` 处抛错，消息写明"has size 3 while expected 4"；`createFields` 的 catch 把它包成 `SERVER_ERROR`。查询侧长度错误则在 `getKnnVectorQuery` 的 `getVectorBuilder(..., QUERY)` 链上抛出，不经 `createFields` 包装。两处都在构造 Lucene 字段之前，因此错误向量既不会写进索引，也不会变成一次看似正常却维度错乱的查询。

## 关键取舍

### 取舍一：维度必填 vs. 自动推断

`vectorDimension` 缺失即抛 `SERVER_ERROR`，不接受"从第一条数据推断"。代价是 schema 必须先写对维度；收益是索引形状从一开始就确定，不会因数据波动产生不可比的向量。这是把约束前置到配置的典型选择。

### 取舍二：FLOAT32 精度 vs. BYTE 空间

FLOAT32 每分量 4 字节、精度完整；BYTE 每分量 1 字节、空间降至四分之一，但分量被 `byteValue()` / `Byte.parseByte` 截断到 -128..127。选哪种由 `vectorEncoding` 在字段类型层决定，写入后不可改——这与维度一样属于"索引形状"级别的决策。

### 取舍三：硬拒维度错误 vs. 补齐截断

`checkVectorDimension` 选择抛异常而非补零或截断。好处是坏数据显式暴露、索引不会被污染；代价是上游 Loader 必须保证输入长度一致。对比 `parseIndexVector` 对输入形态的宽容（float[]、double[]、List 都接受），维度上是零容忍——形态灵活、形状严格。

### 取舍四：HNSW 默认 vs. flat 可选

默认算法 HNSW 提供近似最近邻的速度，`flat` 走 `Solr101FlatVectorFormat` 但不支持 `{!knn}` 查询。好处是让"只需存储与函数计算、不需要图索引"的场景省掉建图开销；代价是 flat 字段的查询能力被 `checkKnnQueryParsersSupported` 显式限制。

### 取舍五：超维度告警而非拒绝

`checkSchemaField` 对超过 `DEFAULT_MAX_DIMENSIONS` 的维度只打警告，配合匿名 FieldType 绕过 Lucene 硬编码上限。好处是给实验性高维场景留出口；代价是把风险转嫁给使用者——注释直说这是未测试区域，需要自行基准测试。

### 取舍六：拒绝传统查询 vs. 单一入口

`getFieldQuery`、有界 `getRangeQuery`、`getSortField` 全部抛 `BAD_REQUEST`，把用户统一导向 `{!knn}`。代价是学习一个新的查询语法；收益是向量字段的语义不会被传统"字段等于某值"的查询误解——向量的相似度本质与标量的等值/范围不同。

## 边界与常见误解

**误解一：以为维度能省略或自动推断。** `vectorDimension` 是必填参数，缺失抛 `SERVER_ERROR`。

**误解二：以为所有 Loader 的输入形态都一样。** XML/CSV 传 `List<String>`，JsonLoader 传 `List<Double>`，JavabinLoader 传 `List<Float>`，`parseIndexVector` 按首元素类型分派。

**误解三：以为查询向量能传数组对象。** `parseQueryVector` 只接受 `[...]` 形式的字符串，用逗号切分后逐元素解析。

**误解四：以为维度不符会被截断或补零。** `checkVectorDimension` 直接抛 `BAD_REQUEST`，消息含实际与期望大小。

**误解五：以为向量字段能开 docValues。** `checkSchemaField` 对 docValues 抛 `SERVER_ERROR`，`enableDocValuesByDefault()` 也返回 false。

**误解六：以为 `cagra_hnsw` 会走独立构建路径。** `buildKnnVectorsFormat` 只判断 flat，其余一律 `Lucene99HnswVectorsFormat`。

**误解七：以为普通 DenseVectorField 能用重排序。** `isQuantized()` 为 false，`resolveRerankOversample` 把任何 oversample 压回 1 并打警告。

**误解八：以为向量字段能做普通查询或排序。** `getFieldQuery`、有界 `getRangeQuery`、`getSortField` 都抛 `BAD_REQUEST`，只有 `{!knn}` 与存在性查询可用。

**误解九：以为多值向量用这个类型。** `init` 清掉 MULTIVALUED 位，多向量文档由 `LateInteractionVectorField` 负责。

**误解十：以为解析错误是裸异常。** `createFields` 用 try/catch 把 `RuntimeException` 包成带字段与原始值的 `SERVER_ERROR`。

**误解十一：以为每个文档只占一个固定字节数但这个类型自己算。** 字节数由编码与维度决定（`dimension × 4` 或 `dimension × 1`），实际写盘由 Lucene 的 KNN 格式负责，Solr 只交出定长数组与元数据。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/schema/DenseVectorField.java` | `init` / `checkSchemaField` | 维度、编码、算法参数读取与校验 |
| `solr/core/src/java/org/apache/solr/schema/DenseVectorField.java` | `createFields` / `createField` | 索引字段与 stored 字段的生成分派 |
| `solr/core/src/java/org/apache/solr/schema/DenseVectorField.java` | `getDenseVectorFieldType` | 把维度、编码、相似度写进匿名 FieldType |
| `solr/core/src/java/org/apache/solr/util/vector/DenseVectorParser.java` | `checkVectorDimension` | 维度不符时的 BAD_REQUEST 拒绝 |
| `solr/core/src/java/org/apache/solr/util/vector/FloatDenseVectorParser.java` | `getFloatVector` | FLOAT32 定长数组填充 |

## 参考

- [Apache Solr 官方仓库](https://github.com/apache/solr)：`DenseVectorField`、`DenseVectorParser` 的源码出处。
- [Solr 向量字段文档](https://solr.apache.org/guide/solr/latest/query-guide/dense-vector-search.html)：维度、编码与 `{!knn}` 查询的官方说明。
- [Lucene KnnVector 文档](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/document/KnnFloatVectorField.html)：向量字段类型与相似度函数的定义。

## 与主核 / AI 的关系

主核用定长页存行，DenseVectorField 用定长向量块存文档语义。五条工程启示：

1. **形状约束要在配置期锁定。** 维度与编码决定索引物理布局，所以 `init` 强制声明、写入时严格校验——事后改形状的代价远高于事前约定。
2. **坏数据在入口拒绝。** `checkVectorDimension` 在构造数组之前抛错，确保错误向量不会污染索引——评审写入路径时，先找"坏数据在哪一层被挡住"。
3. **灵活形态 + 严格形状。** 输入可以是 float[]、double[]、List，但长度必须精确匹配——把"怎么传"放宽、把"传什么形状"收紧，是兼顾易用与正确的实用设计。
4. **兼容旧参数名但不沉默。** hnswM / hnswEfConstruction 保留旧名回落并打警告，既不让存量配置失效，也给出迁移路径。
5. **能力边界要显式表达。** 传统字段查询与排序一律 `BAD_REQUEST`，把用户导向 `{!knn}`——明确"不支持什么"和"支持什么"同样重要，能避免语义误用。
