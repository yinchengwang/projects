---
project: milvus
feature: json-dynamic-column
title: JSON 字段与动态结构列：路径展开与类型投影
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/common/JsonUtils.cpp
    symbols: [parse_json_pointer, path_exists]
  - path: internal/core/src/index/scalar/json/JsonValueProjection.cpp
    symbols: [ProcessJsonFieldData, JsonDataAdder, JsonNullAdder, JsonNonExistAdder, JsonErrorRecorder]
  - path: internal/core/src/common/JsonCastType.cpp
    symbols: [JsonCastType, FromString, ToMilvusDataType]
  - path: internal/core/src/common/JsonCastFunction.cpp
    symbols: [JsonCastFunction, CastJsonValue, FromString]
  - path: internal/core/src/indexbuilder/JsonBuildMaterializer.cpp
    symbols: [RowPresence, ProjectionParams, Locate, ExtractScalar]
  - path: internal/core/src/segcore/json_stats/utils.h
    symbols: [JSONType]
---

# JSON 字段与动态结构列：路径展开与类型投影

## 先讲个场景

你给一批商品建了集合，其中一个字段叫 `metadata`，类型是 `JSON`。每行塞进去的却不是一个扁平对象，而是一棵嵌套树：`{"product_info":{"category":"相机","price":3999},"tags":["新品","热卖"]}`。现在产品要在界面上按"品类"筛选、按"价格"排序。这些键藏在嵌套结构里，普通标量索引看不见它们。

Milvus 给的解法是给 JSON 字段建"路径索引"：你可以对 `/product_info/category` 这个路径建一个 `VARCHAR` 索引，对 `/product_info/price` 建一个 `DOUBLE` 索引。引擎在建索引时把每一行的 JSON 文档沿路径取出来，投影成一列标量数据——**原本藏在一列 JSON 里的嵌套键，被展开成若干虚拟的标量列**，之后过滤和排序就在这几列上跑，跟真的标量列没有区别。

这里有三个必须当场回答的问题。第一，**路径怎么走**？`/product_info/category` 这样的 JSON Pointer 要先切成 `["product_info","category"]` 这样的 token 序列，逐层取值；数组下标、转义字符都要处理。第二，**取出来的值按什么类型比较**？JSON 里的数字到列里是 `DOUBLE` 还是 `VARCHAR`，直接决定 `/price > 100` 的判断结果；类型不一致就会返回空。第三，**缺字段的行怎么办**？有的行没有 `category` 键，有的行整个 `product_info` 都不存在，它们在展开后的列里是 null 还是别的标记，决定了过滤时是否被排除。

这一页沿"字段声明 → 路径解析 → 类型投影 → 缺值处理 → 索引与查询"把这条链走完，重点放在"JSON 值如何变成可比较的列数据"这个转换点上。

## 一句话职责

JSON 字段把整棵嵌套文档存成一列，路径投影机制再把指定路径上的值取出来、按声明的类型 cast 成标量列：`parse_json_pointer` 把路径切成 token，`path_exists` 逐层验证存在性，`JsonCastType` 决定目标列类型，`ProcessJsonFieldData` 逐行展开并区分 null、不存在与有值三种状态，最终喂给标量索引或统计结构，让 `json_path` 过滤能在展开后的列上执行。

## 机制是什么

### 它解决什么

**第一，把嵌套结构变成可索引的平铺列。** JSON 列的物理存储是一段字节（simdjson 文档），标量索引无法直接对"某个深层键"建索引。路径投影在索引构建阶段把每行文档沿路径取值，投影出一列 `bool`/`double`/`string` 或数组元素，索引建在这列投影值上。查询时对查询路径做同样的投影，两边在同一类型上比较。

**第二，用 cast 类型划定比较语义。** `JsonCastType` 把字符串形式的 cast 类型（`"DOUBLE"`、`"VARCHAR"`、`"ARRAY_BOOL"` 等）解析成内部的 `DataType` 加 `element_type`，再用 `ToMilvusDataType` 映射回 Milvus 的 `DataType`。这决定了同一个 JSON 数值在列里是浮点还是字符串——`/price` 按 `DOUBLE` cast 才能做数值范围比较，按 `VARCHAR` cast 就只能做字符串比较。

**第三，把缺值分成三种状态。** `RowPresence` 定义了三态：`FieldNull`（字段本身为 null）、`NoValue`（字段有效但路径不存在）、`Present`（路径存在且有值）。这三态在展开后的列里走不同的 adder：`JsonNullAdder` 记 null、`JsonNonExistAdder` 记不存在、`JsonDataAdder` 写入实际值。查询时 null 与不存在都不参与比较，但区分它们对统计与调试有意义。

### 它不解决什么

- **不修改原始 JSON。** 投影是索引构建与查询时的读路径，原始 JSON 列原样存储。
- **不自动为所有路径建索引。** 只有用户显式建了路径索引的路径才有展开列；未建索引的路径走 JSON 统计回退路径。
- **不做类型推断。** cast 类型由用户在建索引时声明，`JsonCastType::FromString` 遇到未知字符串直接抛 `Unsupported`，不会猜。
- **不保证跨行路径齐整。** 不同行的 JSON 可以有完全不同的键集合，缺路径是常态，不是错误。

### 上下游是谁

- **上游**：客户端写入 JSON 列；建索引时给出 `json_path` 与 cast 类型；查询表达式给出 JSON 路径谓词。
- **下游**：`JsonBuildMaterializer` 把投影值喂给标量索引 builder；查询侧用 `JSONType` 与 `HasAllShreddingFields` 决定走展开列还是 JSON 统计。
- **邻居**：动态字段——`$meta` 字段本质也是 JSON 列，动态字段的按名读取复用了同一套 JSON 路径取值逻辑。

<figure class="wiki-viz" data-viz="milvus-json-path-tree" data-kind="tree-ops" data-title="JSON 路径逐层取数并展开成标量列的树形映射"></figure>

## 数据结构长什么样

### JSON Pointer 的 token 序列

`parse_json_pointer` 把一个 JSON Pointer 字符串切成 token 向量。规则写在 `internal/core/src/common/JsonUtils.cpp`：空串返回空向量（根路径，指向整个文档）；必须以 `/` 开头，否则抛 `InvalidParameter`；随后按 `/` 分段，每段把 `~1` 还原成 `/`、`~0` 还原成 `~`。所以 `/a/b` 切成 `["a","b"]`，`/a~1b` 切成 `["a/b"]`。转义的还原顺序是先 `~1` 后 `~0`，避免把刚还原出来的 `/` 再误处理。

`path_exists` 拿这串 token 在 simdjson 文档上逐层走：当前节点是 OBJECT 就 `at_key(token)`，是 ARRAY 就把 token 当十进制下标（`-` 不许用于存在性检查），越界或类型不对就返回 false。走到最后一个 token 还在，才报存在。

### cast 类型与投射函数

`JsonCastType` 内部有两个字段：`data_type_` 与 `element_type_`。`json_cast_type_map_` 把字符串映射到这两者的组合：

| cast 字符串 | data_type | element_type |
|---|---|---|
| `BOOL` / `DOUBLE` / `VARCHAR` | 同名标量 | 同名标量 |
| `ARRAY_BOOL` / `ARRAY_DOUBLE` / `ARRAY_VARCHAR` | ARRAY | 对应标量 |
| `JSON` | JSON | JSON |

`ToMilvusDataType` 用 `element_type()`（数组取元素类型，非数组取自身）映射回 Milvus 的 `DataType`，`JSON` 不在这个映射里——走到 default 分支会抛 `DataTypeInvalid`。`JsonCastFunction` 则只预定义了一个 `STRING_TO_DOUBLE`：把 JSON 字符串转 double，`cast<double,bool>` 返回空（布尔不能转 double）。

### JSON 值的内部类型枚举

`JSONType`（`internal/core/src/segcore/json_stats/utils.h`）列出 JSON 文档里可能出现的值类型：`UNKNOWN`、`NONE`、`BOOL`、`INT8/16/32/64`、`FLOAT`、`DOUBLE`、`STRING`、`STRING_ESCAPE`、`ARRAY`、`OBJECT`。它比 `JsonCastType` 的目标类型细得多——源值可以是各种整数宽度，cast 目标只收敛到 BOOL/DOUBLE/VARCHAR 三类标量。这个粗细差异正是投影要做的事：**把多样的源类型归一到少数几种可比较的列类型**。

### 每行的三种存在状态

`RowPresence`（`JsonBuildMaterializer.cpp`）定义 `FieldNull`、`NoValue`、`Present`。`Locate` 函数先判行有效性：无效行返回 `FieldNull`；有效但 `path_exists` 或 `document.exist` 失败返回 `NoValue`；否则返回 `Present`。`ExtractScalar` 在 `Present` 分支上按 cast 类型取值：数值 cast 走 `JsonCastFunction::CastJsonValue`，其余直接 `document.at<T>`，取不到就返回空。

这三种状态之所以要分开，是因为它们对应的写入语义完全不同。`FieldNull` 意味着这一行的整个 JSON 字段是 null，连文档都谈不上；`NoValue` 意味着文档确实存在、也解析成功，只是我们要找的那个路径在这行里没有；`Present` 才是真正有值可取的情况。把前两者混成一个"空"会让统计层丢失信息——比如统计"这个路径出现在多少行里"时，`NoValue` 与 `FieldNull` 都算缺失，但排查数据质量问题时，一个提示"键没写"、一个提示"整列是空"，定位方向完全不同。投影列里三者都表现为不可比较的空值，但内部 adder 各自记账，保留了区分能力。

### 为什么投影列是"虚拟列"而不是真列

用户写入时只有一列 `metadata`，建索引时才声明要展开 `/product_info/price`。展开出来的 `DOUBLE` 列并不写回原始记录，也不出现在 `insert` 的字段列表里；它是索引构建阶段的产物，只存在于索引文件与查询路径中。这带来两个直接后果。第一，加一条路径索引不需要改 schema，也不需要重写已有数据——只需为新路径再建一次索引，从原始 JSON 里重新投影一遍。第二，同一个 JSON 列可以同时挂多条路径索引，`/price` 投成 `DOUBLE`、`/category` 投成 `VARCHAR`，它们共享同一份原始文档，却各自独立成列。这也是"动态结构列"这个名字的来由：列结构不是建集时定死的，而是由用户建了哪些路径索引决定的。

<figure class="wiki-viz" data-viz="milvus-json-type-matrix" data-kind="matrix-grid" data-title="JSON 源值类型与 cast 目标列类型的对应格"></figure>

## 怎么实现的

### 第一步：建索引时给出路径与 cast 类型

用户对 JSON 字段的某个路径建索引，提供 `json_path`（如 `/product_info/price`）和 cast 类型（如 `"DOUBLE"`）。建索引请求把这些参数传到 C++ 侧，由 `JsonBuildMaterializer` 组装成 `ProjectionParams`：里面有路径 token、原始路径、cast 类型与 cast 函数。`parse_json_pointer` 在这里第一次被调用，把路径切成 token。

### 第二步：逐行定位路径

`Locate` 对每一批 JSON 数据逐行判断。它先检查行的 validity bitmap，无效行直接标记 `FieldNull`；有效行取文档根，用 `path_exists(root, path_tokens)` 加 `document.exist(json_path)` 双重确认路径存在——两个判断都要过，因为一个走 DOM token，一个走原始路径缓存。任一失败标记 `NoValue`。

### 第三步：按 cast 类型投影取值

`ProcessJsonFieldData` 是投影的主循环。它遍历 `field_datas` 里每个 batch 的每一行：先算 token、判 `is_array`（cast 类型是 ARRAY）；对非 null 且路径存在的行，数组 cast 走 `doc.at_pointer(...).get_array()` 逐个取元素，标量 cast 走 `JsonCastFunction::CastJsonValue<T>` 或直接 `json_column->at<T>`。取到的值放进 `values`，最后交给 `data_adder(values.data(), values.size(), offset++)` 写入投影列。

### 第四步：三种状态各走各的 adder

同一段主循环里，null 行走 `non_exist_adder(offset)` + `null_adder(offset)` + `data_adder(nullptr,0,offset++)`；路径不存在行走 `error_recorder(...)` + `non_exist_adder(offset)` + `data_adder(nullptr,0,offset++)`；只有成功取值的行才写入真实数据。三态的区分让投影列既能表达"有值"，也能表达"null"和"路径不存在"。

### 第五步：cast 函数处理类型转换

`CastJsonValue<T>` 先看 JSON 源值的类型：string 取 `string_view` 交给 `cast<T,string>`；number 区分浮点与整数（`get_number_type`），分别交给 `cast<T,double>` 或 `cast<T,int64_t>`；boolean 交给 `cast<T,bool>`。以 `STRING_TO_DOUBLE` 为例，字符串走 `std::stod`（失败返回空），整数 `static_cast<double>`，double 原样，布尔返回空。转换失败的那一行没有值产出，等价于缺值。

### 第六步：查询侧路径选择

查询带 JSON 路径谓词时，表达式层先尝试走索引。`RequiredReader::JsonPath` 对应 `IJsonIndexReader`；选中路径索引就直接比投影列。若没有路径索引，走 `ExecPath::JsonStats` 回退：用 `HasAllShreddingFields(pointer, types)` 判断 JSON 统计里是否已经把该路径 shred 成了带类型的列，能命中就用统计列过滤，否则退回扫描原始 JSON。

### 第七步：类型不一致为什么返回空

`/price > 100` 若把 `price` cast 成 `VARCHAR`，投影列里的值是字符串 `"3999"`，与数值 `100` 的比较语义不匹配，结果为空。反过来 cast 成 `DOUBLE`，`"3999"` 经 `stod` 变成 3999.0，比较正常。**类型不一致时返回空不是 bug，而是 cast 让两边落在不同类型域的自然结果**——`JsonCastType::FromString` 遇到未知类型直接抛错，也从源头上杜绝了模糊类型。

## 一次操作里数据怎么变

三行 JSON 数据，对 `/product_info/price` 建 `DOUBLE` 路径索引：

| 行 | JSON 文档 | 路径判定 | 投影列值 |
|---|---|---|---|
| 0 | `{"product_info":{"price":3999}}` | `Present` | `3999.0` |
| 1 | `{"product_info":{"price":"299"}}` | `Present` | `299.0`（字符串经 stod） |
| 2 | `{"product_info":{"category":"相机"}}` | `NoValue` | 空（price 路径不存在） |

1. **建索引**：`parse_json_pointer("/product_info/price")` 得到 `["product_info","price"]`；`JsonCastType::FromString("DOUBLE")` 得到目标类型 `DOUBLE`；cast 函数取 `STRING_TO_DOUBLE`（支持字符串转 double）。
2. **第 0 行**：`path_exists` 逐层走过 `product_info` 对象、取到 `price` 键，返回 `Present`；源值是 number 整数 3999，`CastJsonValue<double>` 走 `cast<double,int64_t>` 得到 3999.0，写入投影列偏移 0。
3. **第 1 行**：源值是字符串 `"299"`，走 `cast<double,string>` 的 `std::stod` 得到 299.0，写入偏移 1。**同一路径下源的 JSON 类型不同，但 cast 把它们归一到同一列类型**。
4. **第 2 行**：`path_exists` 在 `product_info` 对象里找不到 `price` 键，返回 `NoValue`；`error_recorder` 记录这个缺失，`non_exist_adder` 标记不存在，投影列偏移 2 写入空值。
5. **查询**：`metadata["product_info"]["price"] > 100` 走路径索引，在投影列上比较：第 0、1 行命中，第 2 行空值不参与比较。

这里最值得注意的是第 2 步和第 3 步的对比：源值一个是 JSON 整数、一个是 JSON 字符串，经过同一套 cast 后落在同一列、同一类型域。**投影的本质是归一化**——把 JSON 的多态值按声明类型压成单一标量列。第 4 行的缺值走独立 adder，不污染有效值列。

换一个角度看这三行的"齐整度"：`price` 路径在前两行都出现，第三行没有；`category` 路径只在第一行出现。真实数据的 JSON 键分布往往比这更稀疏——同一个集合里，不同行可能带着完全不同的键集合。投影列把这种不齐整显式化：每个路径列只关心自己那条路径，缺失就是空值，不会去猜别的键能不能代替。查询 `/price > 100` 时，空值行直接被过滤掉，这与 SQL 里 NULL 不参与比较的语义一致。另一层影响是索引大小：一条路径列的条目数等于"有该路径的行数"，因此给稀疏路径建索引的代价远低于给普遍存在的路径建索引——这是 JSON 路径索引相比"把整个 JSON 拍平成一堆列"更省空间的原因。

从写入时序看，投影发生在建索引与查询两个时点，原值始终以 JSON 文档形态留在段文件里。所以一次写入同时服务于三种访问：按整个 JSON 取回（读原始列）、按路径过滤（走投影索引）、按路径统计（走 shred 后的 JSON 统计）。三者看到的是同一份数据，只是解释方式不同。

<figure class="wiki-viz" data-viz="milvus-json-path-state" data-kind="collection-state" data-title="同批 JSON 行展开后各路径的当前值集合"></figure>

## 关键取舍

**投影到标量列 vs 直接扫 JSON。** 投影让路径过滤能复用成熟的标量索引（倒排、bitmap、sorted），代价是每条被索引的路径都要额外存一列投影值，并且 cast 类型在建索引时就要定死。

**cast 类型显式声明 vs 自动推断。** 显式声明让比较语义确定、可复现，代价是用户对类型判断负责——把数值路径 cast 成字符串就会得到空结果。`FromString` 对未知类型抛错，用"拒绝模糊"换"语义确定"。

**多源类型归一到少数目标类型。** `JSONType` 有十几种源类型，`JsonCastType` 只收敛到 BOOL/DOUBLE/VARCHAR/ARRAY/JSON，归一让列比较统一，代价是 INT8 到 INT64 的细节差异被抹平。

**三态分开记账 vs 统一当 null。** FieldNull/NoValue/Present 分开让统计与调试能区分"字段空"和"路径不存在"，代价是三套 adder 与更复杂的查询判定。

## 边界与常见误解

**误解一：以为建了 JSON 字段就能按任意路径过滤。** 只有显式建了路径索引、或 JSON 统计已 shred 该路径时才能高效过滤；否则回退到扫描原始 JSON。

**误解二：以为 JSON 数字会自动当数值比较。** 不会。比较类型由 cast 类型决定，cast 成 `VARCHAR` 的 `/price` 做数值范围比较会返回空。

**误解三：以为缺路径的行会报错。** 不会。路径不存在是常态，`Locate` 返回 `NoValue`，投影列写空值，查询时该行不参与比较。

**误解四：以为 `JSONType` 与 `JsonCastType` 是一回事。** 不是。前者描述 JSON 文档里源值的细粒度类型（含各宽度整数），后者描述投影目标的粗粒度列类型。

**误解五：以为字符串转数值总能成功。** `STRING_TO_DOUBLE` 的 `std::stod` 失败返回空；布尔到 double 直接返回空。转换失败的行等价于缺值，不报错。

**误解六：以为动态字段 `$meta` 与 JSON 字段是两套机制。** `$meta` 本身就是 JSON 列，动态字段按名读取复用了同一套 JSON 路径取值逻辑。

**误解七：以为给 JSON 字段建一条路径索引会把整棵文档都展开。** 只展开索引声明的那条路径；其他键仍以原始 JSON 形态存储，需要过滤时才另建索引或走 JSON 统计回退。

**误解八：以为展开出来的标量列会写回原始记录。** 不会。投影列是索引构建阶段的产物，只存在于索引与查询路径里，原始 JSON 文档不被改写。这也让"加一条路径索引"不必改 schema、不重写历史数据。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/core/src/common/JsonUtils.cpp` | `parse_json_pointer` / `path_exists` | 路径切 token 与逐层存在性验证 |
| `internal/core/src/index/scalar/json/JsonValueProjection.cpp` | `ProcessJsonFieldData` | 逐行展开投影并分派三种 adder |
| `internal/core/src/common/JsonCastType.cpp` | `JsonCastType` / `ToMilvusDataType` | cast 字符串到目标列类型的映射 |
| `internal/core/src/common/JsonCastFunction.cpp` | `CastJsonValue` | JSON 源值按类型转换到目标标量 |
| `internal/core/src/indexbuilder/JsonBuildMaterializer.cpp` | `RowPresence` / `Locate` | 行的三种存在状态与路径定位 |
| `internal/core/src/segcore/json_stats/utils.h` | `JSONType` | JSON 源值的细粒度类型枚举 |

## 参考

- [Milvus 官方仓库](https://github.com/milvus-io/milvus)：JSON 路径投影、cast 类型与索引构建的全部符号出处。
- [Milvus JSON 字段文档](https://milvus.io/docs/json.md)：JSON 列的写入与按路径过滤说明。
- [JSON Pointer RFC 6901](https://datatracker.ietf.org/doc/html/rfc6901)：`parse_json_pointer` 实现的路径语法标准。

## 与主核 / AI 的关系

主核 `engine/db/` 的 JSON 支持以路径表达式取值后按 SQL 类型比较，Milvus 把这条路径前置到索引构建阶段，把投影值落成真正的标量列。两种设计都绕不开同一件事：**嵌套结构要变成可比较的列，就必须先定类型**。

四条工程启示：其一，**把归一化放在写入或建索引时做一次**，比每次查询都解析 JSON 更划算；其二，**类型要显式声明且拒绝模糊**，否则比较语义不确定；其三，**缺值与空值要分开表达**，才能支持精确的统计与调试；其四，**复用成熟的标量索引**——把 JSON 路径投影成标量列后，倒排、bitmap、排序都直接可用，不必为 JSON 重造一套索引。
