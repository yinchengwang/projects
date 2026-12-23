---
project: lancedb
feature: lance-model-pydantic-schema
title: "LanceModel 与 Pydantic schema 映射"
page_type: feature
schema_version: 2
refs:
  - path: python/python/lancedb/pydantic.py
    symbols: [LanceModel, FixedSizeListMixin, Vector, MultiVector, _raise_bare_vector_error, _py_type_to_arrow_type, _pydantic_type_to_arrow_type, _pydantic_to_arrow_type, _embedding_vector_to_arrow_type, is_nullable, _pydantic_to_field, pydantic_to_schema, model_to_dict]
  - path: python/python/lancedb/table.py
    symbols: [_into_pyarrow_reader, _sanitize_data, _cast_to_target_schema, _handle_bad_vectors, _find_vector_columns]
  - path: python/python/lancedb/query.py
    symbols: [_rows_to_models, to_pydantic]
  - path: python/python/tests/test_pydantic.py
    symbols: [test_pydantic_to_arrow, test_bare_vector_raises_clear_error, test_multi_vector, test_nested_struct_list_optional_items, test_homogeneous_tuples_map_to_lists, test_mixed_enum_values_are_rejected, test_tz_aware_time_is_rejected_before_write]
---

# LanceModel 与 Pydantic schema 映射

## 先讲个场景

搜索服务的业务对象已经有 Pydantic 模型：文章编号是整数，标题是字符串，标签可以缺失，正文的嵌入是固定长度浮点向量。开发者想用同一个类建表、构造写入对象，以及把查询结果交回业务验证。如果先把业务类逐字段翻译成 Arrow 类型，再加一层手写字典转换，类、表和写入器之间就会出现三份可漂移的声明。

这里的入口是 `class Article(LanceModel)`。写 `id: int`、`title: str`、`vec: Vector(768)` 后，`Article.to_arrow_schema()` 可以直接成为建表时的类型声明。向量参数不是普通值，`Vector(768)` 在类定义阶段返回一个注解类型，记录长度与元素类型；向量值要在实例化时才传入。另有一种声明是 `vector: list[float] = embed.VectorField()`，在静态类型检查器看来是普通列表，在 Schema 上则由嵌入函数供出固定宽度。

同一模型也不意味着每条写入路径只经过一个步骤。建表时要获得 Schema，写实例时要先变成 Arrow 接纳的记录，查询回来要做反向构造。下面讲的是客户端这一层转换；托管表如何建立一个数据列，不能从函数名字推导。

## 一句话职责

`LanceModel` 是带 Schema 导出能力的 Pydantic 模型基类：它把类字段变成有序的 Arrow 字段，把缺失值、向量约束和嵌入函数信息交给对应层处理。`pydantic_to_schema` 负责类型导出，`to_arrow_schema` 还会查询嵌入函数的表元数据；`model_to_dict` 是写入前的值适配。模型声明不执行向量搜索，也不代替 LanceDB 或 Lance 的存储校验。

## 机制是什么

### 一把键写两套类型

`model_fields` 的**字段名**直接成为 Arrow 字段名；注解经转换成为 Arrow 数据类型；独立计算的可空性成为 `pa.field` 的第三个位置。三件事由 `_pydantic_to_field` 合在一起，因此字段次序与跳过排除字段后看到的声明次序一致。Pydantic 的其他行为不等于 Arrow 字段行为，`split_json_schema` 或默认值不是这里的建表指令，显式排除例外。

### 固定长度来自向量注解

普通 `list[float]` 只规定元素、未规定行内元素个数，映射为可变长列表。`Vector(dim, value_type=..., nullable=...)` 返回的 `FixedSizeList` 同时储存 Arrow 元素类型、固定长度和可空性；`MultiVector` 在外再包一层长度不固定的列表。Pydantic Core Schema 在调用 `Vector` 建造的那个类上校验列表，而 Arrow 的映射使用该类实现的轻量接口。这样，实例校验和建表声明共用一个参数来源，但仍是不同阶段。

### 声明不等于值已经合格

`LanceModel` 允许按 Pydantic 方式校验构造值，`model_to_dict` 则处理普通 `Enum` 值等 Arrow 接纳前的形状：普通 `Enum` 改成其值，嵌套字典和容器递归，纯标量向量不被递归改写。时间等规则另有专门分支。`Mutable` 元数据是否保留、数据怎样变成固定长度、坏向量怎样处理，由后续路径承担，不能把模型构造成功当成数据已经可以入库。

## 数据结构长什么样

字段描述按四级含有各自的信息：最外层是模型的命名字段表；嵌套模型在那里占一个结构类型的字段，结构里有自己的子字段；列表的外层描述子项的 Arrow 类型，若是固定长度向量，该类型再附长度和标量元素；只有最末层才区分 `float32` 与 `float64` 等元素标量。因此一个列表虽然写着“浮点”，也可以和另一个元素更宽的向量存在不同存放格式。向量元素的浮点类型也独立于记录中其他标量字段的类型。只携带名字和默认值的 Pydantic 字段不能直接替代这四级描述，导出时仍需映射明确的数据类型。

`FixedSizeListMixin` 是抽象接口，约定 `dim()` 和 `value_arrow_type()`；`Vector` 返回的类还提供 `nullable()` 与 `__repr__`。这个类型继承 `list`，同时继承该接口。`FixedSizeList` 并不是一段独立在磁盘上的 Python 对象布局，而是为某个 Schema 字段携带型号信息的注解类。它对外可读为 `FixedSizeList(dim=768)`，类型参数所用元素是 `pa.float32()`，不是从 Python 默认数值类型推测出来的。可传浮点或其他 Arrow 元素类型，但列表校验只在该处区分整数与浮点；不能据这两个分支把所有 Arrow 类型都认作已经完整支持。

`MultiVectorList` 继续提供同样维度函数，另给 `is_multi_vector()` 返回真。它的外层是可变长列表，内层是长度为 `dim` 的 Arrow 列表。内层维度固定，不等于每个源对象必须产出同样多的向量。它与 `Vector` 共用固定长度接口，却在外层结构上分叉。

传入 `nullable=False` 的普通向量可以要求非空，默认是 `None` 参数对应的 `True`；嵌入函数生成的 `VectorField` 则把向量输出当作可空，映射路径直接承认这一点。两者不能仅凭字段名 `vector` 判断。嵌套模型经 `pa.struct` 接纳，被排除的成员不进入结构；结构字段的缺失能力与容器自身是否缺失可能各有一层，在 `list[Struct]` 中尤其能看出来。

`pydantic_to_schema` 的结果是标准 `pa.Schema`，`to_arrow_schema` 可在其上附 `embedding_functions` 元数据。字段告诉下游如何存储标量、结构或列表，元数据则告诉 Python 哪条源列与哪条目标列属于同一嵌入配置。普通 `LanceModel` 转换不会凭一个名为 `vec` 的字段自行生成嵌入元数据。`model_to_dict` 接的是 `model.model_dump()` 的值，而不是把类定义本身转成一条记录。

## 怎么实现的

### 先识别嵌入向量，再解释静态注解

`_pydantic_to_arrow_type` 先试 `_embedding_vector_to_arrow_type`。后者要求 `vector_column_for` 函数存在，并且注解是 `list[float]` 或其可选形式；满足时取函数的 `ndims()`，构造 `pa.list_(pa.float32(), ndim)`。这一步在一般列表推断之前，因此静态接口与运行时的显式声明能合流。没有嵌入标记，`list[float]` 不会自动拥有固定维度。

### 原生类型、结构、枚举分别路由

`_pydantic_type_to_arrow_type` 对类对象先识别 Pydantic 模型、固定长度接口、枚举；普通类才交给 `_py_type_to_arrow_type`。前者用 `_safe_issubclass` 防止非类对象导致 `issubclass` 自己抛类型错误，从而有机会给出统一的“不支持类型”错误。这些迁移是类型规则而不是数据库迁移，不意味着某次写入会把旧列换成新类型。

`_py_type_to_arrow_type` 明确列出 `int` 到 `int64`、`float` 到 `float64`、`str` 到 `utf8`、`bool` 到 `bool_`、`bytes` 到 `binary`，日期为 `date32`。`datetime` 用微秒时间戳，取字段附加的 `tz`；`time` 用 `time64("us")`；`timedelta` 用 `duration("us")`。未列出的类走统一 `TypeError`，而不是按某个 Python 类型子类关系猜测它应映射到哪一种 Arrow 数值类型。

`Literal` 不是字符串专用约束。它先拿非 `None` 值的类型集合，同型才继续，空集合有单独的后备。普通枚举残值也必须同型，字符串值用 `dictionary(int32, utf8)`；可空性不能简单把“枚举成员”当它的值类型。部分较新能力有显式测试，包括纯枚举值写回和带时区 `time` 的拒绝；这里不把当前映射推广成所有版本一致。

### 可空性、列表子项及任意联合不混为一种 Optional

`_unwrap_optional_annotation` 检查 Union 或 `types.UnionType` 是否恰有一个非 `None` 成员，但仅在存在 `None` 时才将整个注解识别为可选；`Literal` 的 `None` 也参与这个判断，且保留普通 `Enum` 值的特殊情形，避免读回时比较失败。`_pydantic_list_child_to_arrow_type` 对可选元素构造带子字段的列表，将子字段指定为可空；外层“列表没有这项”和内层“元素可以缺失”不会相互替代。

`_pydantic_type_to_arrow_type` 走 `_pydantic_list_child_to_arrow`，后者可识别标准泛型和较新的联合语法。然而它上层的 `_pydantic_to_arrow_type` 在别名列表分支显式处理 `origin is list`；不要因普通的类型转换已处理若干联合或列表形状，就声称每一种 `Optional[List[...]]` 的入口完全相同。非 Optional 相关的多类型 Union 不能随意变成一种 Arrow 类型；`Tuple[int, str]` 会被拒绝，异构字段集合应嵌套结构。

### pydantic 类型声明不是一次性兼容所有历史行为

普通列表必须有参数；未参数化的 `typing.List`、`typing.Tuple` 即使能找到 `__origin__`，也不存在可用于子成员的 `__args__`。源码专门将此类路径转成 `TypeError`，不再把内部 `AttributeError` 抛给调用者。同型 `Tuple[int, int]` 与 `Tuple[int, ...]` 可成为元素类型相同的 Arrow 列表，不能把它理解为保留 Python 元组类型或独立的有界长度。

拦裸工厂的钩子注册在工厂函数 `Vector` 上，不在生成的各 `FixedSizeList` 类上。调用 `Vector(128)` 已经完成参数化，返回的类继续走自身的校验规则；如果只写 `v: Vector`，Pydantic 看到的却是工厂，于是 `_raise_bare_vector_error` 直接提示给维度。这个设计把“只放在别处声明维度”挡在入口，尤其适合让静态类型检查器使用 `list[float]`、而运行期依旧能查固定宽度的场景。

### 写入时算两个方向，并可能分成两个阶段

`_pydantic_model_to_fields` 遍历 `model_fields` 并跳过 `field.exclude is True` 的成员；`model_to_dict` 不另走这个过滤，它接收的是 Pydantic 的 `model_dump()` 已产生的字典。普通 `Enum` 被拆成值便于 Arrow 转换，字典和列表里的对象继续递归转换，遇到纯标量值列表直接保留。时间字段如果带偏移则主动 `ValueError`，原因是存储为无时区的墙上时间，不能无损保留偏差。这里是拒绝，不是在最后悄悄去掉时区。

列表记录进入 `_into_pyarrow_reader` 时，若首项为 `LanceModel`，它从首项的类取 `to_arrow_schema`，把它转成字典列表交给 `pa.Table.from_pylist`；不能把它当作每个对象都重新建一次 schema 的循环。没有值的列表仍然要求显式 schema，这与“模型对象已经有类型所以空列表可以建表”是两种情形。

这条读者之后还经过 `_sanitize_data`。先用 `_append_vector_columns` 补目标向量列，再做坏向量处理和类型求取；`_cast_to_target_schema` 在需要时重排并转换批。`_find_vector_columns` 对可空性等保留策略有自己的判断，且检查目标 Schema 中浮点列表、嵌入列与租户列名字等，最后不归 Pydantic 模型独自控制。`overwrite_schema` 有替换时也有专门解释，不用一次 Schema 导出推断所有写入路径的转换。

### 按列记下函数，而不是只把类型放进元数据

`LanceModel.to_arrow_schema` 先拿普通字段 Schema，再调用 `parse_embedding_functions`。它先收集带 `vector_column_for` 的字段，再对每个目标找带 `source_column_for` 的源字段；关键是同一函数对象身份的 `is` 比较，而非 Pydantic 模型值相等。两个不同来源的向量列不会因为配置值恰好相等，都被当成第一条源列的编码配置。公开的 `EmbeddingFunctionConfig` 保存源列名、目标列名和函数，由注册表收集成 Table schema 的元数据。未被某个目标引用的嵌入函数声明不能擅自产生一份额外列配置。

`query.to_pydantic(model)` 是查询结果到业务模型的下游步骤：先算 Arrow 结果并取列表，再经 `_rows_to_models`。查到的嵌入列回到相应注解类时仍可带维度显示；这不代表验证过程会再次求嵌入。也不要以为该调用会自动把查询的 `_distance` 或所有元数据都塞入模型；输入行形状与类字段必须对得上，模型能用它验证任务本身要返回的字段。

字段描述大体按四级含有各自的信息：最外层是模型的命名字段表；嵌套模型在那里占一个结构类型的字段，结构里有自己的子字段；列表的外层描述子项的 Arrow 类型，若是固定长度向量，该类型再附长度和标量元素；只有最末层才区分 `float32` 与 `float64` 等元素标量。因此一个列表虽然写着“浮点”，也可以和另一个元素更宽或更窄的向量存在不同存放格式。只携带名字和默认值的 Pydantic 字段不能直接替代这四级描述，导出时仍需映射明确的数据类型。

<figure class="wiki-viz" data-viz="lancedb-model-field-layout" data-kind="struct-layout" data-title="从 Pydantic 字段到 Arrow 字段"></figure>
<figure class="wiki-viz" data-viz="lancedb-model-type-matrix" data-kind="matrix-grid" data-title="注解类型对应表：哪一种结构才保留向量宽度"></figure>

## 一次操作里数据怎么变

设想 `Article` 包含 `id`、`title`、可选的 `labels` 和 `vec: Vector(4, pa.float32(), nullable=False)`。声明阶段，`vec` 的工厂参数 4 已经封在新类型的方法里；实例 `Article(id=7, title="search", labels=None, vec=[0.1, 0.2, 0.3, 0.4])` 本身仍是一组 Python 值，并没有因实例化就写出表文件。传三个元素会被该类型的 Core Schema 拒绝；传四个数通过后，`pydantic_to_schema` 才把类转为 `id:int64`、`title:utf8`、`labels:list` 及固定四列浮点向量等 Arrow 声明。

若走 LanceModel 列表写入，转换取到第一项的类 Schema，把对象 dump 后转成字典，再用该 Schema 构造 Arrow 表。读取器按顺序交出批；写入前会针对 Schema 和 metadata 识别需要补出的源到向量关联。没有关联时普通标量数据不变；有关联且目标列缺失或整列全空，就按源列求值。有传入选定 Schema 时用其固定长度，生成的数据先在该维度构造，再送入后续浮点坏向量处理。这里的替换发生在写入准备批，不是修改 `Article` 已构造的 `model_fields` 或调用原对象重新实例化。

`_handle_bad_vectors` 在确定 Schema 之前按直接读取、转换等策略处理异常向量，默认 `error`，也能按选项填值、丢行或留空；不要以为 `Vector(nullable=False)` 等于允许把短列表静默填零。合法的固定宽度交给下一层。顺序还很重要：先按实际向量长度检查，才做可能改变列表形状的 Arrow 转换；`_cast_to_target_schema` 随后按列名对齐类型并保留目标元数据，追加列与底层的转换不是同一件事。

读回时列表中的固定长度项仍是列数组，`_rows_to_models` 将它交给 `Article` 校验，输出带注解类型的业务实例。未选的列和未定义的 `_distance` 需要由业务处理器处理，不能靠模型构造器擅自编造；带别名读取、实际库字段与 Pydantic 输入形状有差别时，应按类的配置验证，而不是把列表下标顺序替换为字典键顺序。若把实例自己直接整理成字典走另一条输入路径，也可能绕过 `to_arrow_schema` 的嵌入字段检查和转换。

<figure class="wiki-viz" data-viz="lancedb-model-reject-fork" data-kind="flow-chart" data-title="声明与写入中的拒绝点：先区分原因"></figure>

## 关键取舍

- **显式维度便于存储，也限制动态形状。** 普通向量固定元素个数，多向量只让向量个数变化；若数据真能改变维度，应在建表前正常化，而不是期待写入推断重新定义列。
- **逻辑声明与整数类型并不要求一一原生对应。** 多数 Python 内置类型统一成 Arrow 日期/时间或数值类型，整数枚举和 DateTime 有显式路径；清单里的能力说法应与实现粒度分开。模型能建立 Schema，并不包办后端所有能力。
- **只映射可表达的复合形状。** 同型 Tuple 可变成 List，不同型元组并不保留内部分支类型，所以推荐结构模型。嵌套对象的可空性、列表项可空性与向量父值可空性分出不同路径，分别表达比凭一个 Optional 概括安全。
- **兼容写入与存储规范不能相互取代。** 嵌入列可用 `list[float]` 配上元数据，但实际 Arrow 字段仍固定长度；既有表的转换也有逐批承诺，再由写入流程检查。

## 边界与常见误解

- `pydantic_to_schema(M)` 不等于 `M.to_arrow_schema()`：前者导出字段，后者可能附上嵌入元数据。类型字段转换不会自动绑定函数，也不会仅为读取一张旧表重新生成向量。
- `Vector(128)` 返回类，`Vector` 本身是有错误钩子的工厂；写入向量的可空性默认与 `VectorField` 生成列的可空性不同。原始 `list[float]` 的可变长度也不是固定维度向量的同义词。
- 类型与取值校验分属两边。`Literal` 映射可把有限选项压缩到 Arrow 类型，不是把可读数据收窄为 SQL 检查约束；生产环境读写表用的后端仍要施加必要检查。日期时间要遵守源码的时区限制，尤其对 `time` 不能宣称保留时区偏移。
- 排除字段与元数据不是秘密管理。有些内部字段被排除出 Arrow 字段，不等于 `model_dump` 的所有内容都一定落盘；相反，附带上的元数据也应检查实际序列化责任。向量声明成功不代表坏列或坏维度会被安全落盘，写的选项与目标 Schema 自己负责这环节。
- 选向量的过程也不只有模型注解。`_find_vector_columns` 会看嵌入列集合、名字及某些类型形状；只对普通 `Vector(4)` 而言，最后这一带不能略过，也不能把另一路径的启发式规则套回模型导出本身。

## 源码落点

- [Pydantic 适配与类型 Map](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/pydantic.py)：`pydantic_to_schema`、`Vector`、`MultiVector`、`LanceModel`、`model_to_dict`。
- [写入规格与转换](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/table.py)：`_sanitize_data`、`_append_vector_columns`、`_cast_to_target_schema`、`_find_vector_columns`。
- [测试](https://github.com/lancedb/lancedb/blob/main/python/python/tests/test_pydantic.py)：裸向量、嵌套可空性、同异型元组、枚举和时区用例；另有 [嵌入列元数据测试](https://github.com/lancedb/lancedb/blob/main/python/python/tests/test_embedding_field_metadata.py)。

## 参考

- [PyArrow Data Types](https://arrow.apache.org/docs/python/api/datatypes.html)、[Pydantic Models 与字段](https://docs.pydantic.dev/latest/concepts/models/)：用于理解 Arrow 字段与 Pydantic 模型声明。
- [Python 查询构建器](f62-python-query-builders.md)、[查询结果与延迟元数据](f63-query-result-metadata.md)。

## 与主核 / AI 的关系

应用可以把模型当成业务数据约定，将查询出的文档交给模型校验后拼入提示词；这只是读写两端说得通，不意味着校验模型也是嵌入模型或数据库主核。需要给模型字段附带向量与来源信息时，应让 Schema 保留源列与目标列关系，并在回读验证中保留应用要求的字段。大列表求嵌入还受批处理与模型服务的控制，不能把 Pydantic 的声明能力说成在线计算的语义，也不将 Lance 的版本与事务处理画成 Pydantic 转换的一部分。
