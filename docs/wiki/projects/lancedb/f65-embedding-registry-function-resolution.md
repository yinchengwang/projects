---
project: lancedb
feature: embedding-registry-function-resolution
title: "Embedding 注册表与函数解析"
page_type: feature
schema_version: 2
refs:
  - path: python/python/lancedb/embeddings/registry.py
    symbols: [EmbeddingFunctionRegistry, _restore, parse_functions, register, get, get_instance, reset, get_table_metadata, function_to_metadata, _embedding_column_pairs, _trust]
  - path: python/python/lancedb/embeddings/base.py
    symbols: [EmbeddingFunction, EmbeddingFunctionConfig, TextEmbeddingFunction, UntrustedEmbeddingFunction, create, __resolveVariables, safe_model_dump, compute_query_embeddings_with_retry, compute_source_embeddings_with_retry, SourceField, VectorField]
  - path: python/python/lancedb/embeddings/utils.py
    symbols: [retry_with_exponential_backoff, _is_non_retryable_error]
  - path: python/python/lancedb/table.py
    symbols: [_append_vector_columns, _sanitize_data, _find_vector_columns, _merge_metadata, _embedding_column_pairs]
  - path: python/python/lancedb/db.py
    symbols: [create_table]
  - path: python/python/lancedb/query.py
    symbols: [_resolve_query, _query_to_vector, _SYNC_VECTOR_QUERY_TYPES, LanceQueryBuilder]
  - path: python/python/tests/test_embeddings.py
    symbols: [test_embedding_function, test_embedding_function_registered_without_alias, test_embedding_function_variables, test_embedding_columns_schema_evolution, test_multiple_embeddings_for_pandas, test_with_existing_vectors, test_embedding_with_empty_output_vectors, test_transient_embedding_error_is_retried_in_table_add, test_permanent_embedding_error_is_not_retried]
  - path: python/python/tests/test_embedding_registry.py
    symbols: [test_duplicate_registration_preserves_original, test_alias_collision_does_not_change_persisted_table]
---

# Embedding 注册表与函数解析

## 先讲个场景

文档表的源列放文本，目标列放浮点向量。写好一条记录时，理想路径是只填 `{"text": "如何恢复数据库"}`，让 `vector` 列出现对应的向量。搜索时用户还是输入中文问题，客户端需要先得到同一模型空间中的查询向量，再交给数据库做近邻搜索。开发者还要能更换背后的模型：业务源字段和向量列不变，配置决定调用哪一个实现。

生物识别式的指纹在这里不是把问题原文与文档原文比字面相同。两边的向量提供者、模型参数及向量表示必须一致；同名函数或同维度数值不保证同空间。为了让表在保存并重新打开后仍知道该调哪个源列、往哪里写，LanceDB 在 Python 侧保存函数名和配置。`EmbeddingFunctionRegistry` 把名字解析到本进程注册的类，先从表元数据恢复源列、向量列和函数，再在写入或查询时调用它。存储后端收到的是最后生成的向量，不需要理解这个厂商的模型代号。

## 一句话职责

嵌入注册表管理函数别名到实现类的对应，以及该函数名称和实例配置写入表 schema 元数据的格式。解析把表内配置变成可运算的函数，写入按 `source_column` 求值并补 `vector_column`，查询把问题文本变成目标列对应的向量。固定注册表能列出同一进程实现，但不把它们打包、下载到其他机器，也不建立服务端自动计算索引的承诺。

## 机制是什么

### 两个名字空间，不应合并成模型服务目录

函数解析层级是“别名 → 类”，运行时再 `create` 出对象；实例配置由 Pydantic 的字段提供，负责模型名、维度、设备等参数。表内并列保存函数名、模型字典和两列名。名称和参数虽在一条记录中，修改别名实现并不自动改写已有表，也不会查数据库服务验证当前部署有该模型。

### 写入和查询都要解析，但取值位置不同

写入输入是源列的数组；查询若显式指定向量列，则按该列的配置取函数，且可对文本调用 `compute_query_embeddings_with_retry`。若查询输入是向量，客户端不再求值；若要求自动解读字符串，注册表解析和检查是否存在 FTS 索引还可能把查询送进混合路径。不同流程的入口、降级与错误并不相同。

### 绑定由两列名与函数共同固定

`EmbeddingFunction` 的 `_ndims` 与 `_original_args` 是私有属性，分别用来缓存维度、保存原始创建参数。`EmbeddingFunctionConfig` 只有源列、目标列和函数三个字段。注册表把实例配置写成四字段 JSON；模型参数字典不是整个 Pydantic 对象的自动 dump，而是经 `safe_model_dump` 交给调用者和表的接口。有目录键、有模型类型、有可恢复参数，三层组合成一个可解析的绑定；缺一个，都不应将其他名字顶作其替代。

## 数据结构长什么样

归档数据与运行时对象相区分：已经算出的向量位于 Arrow 列，用来参与存储检索；`_functions`、`_variables` 以及实例的参数则在进程内，供脚本填入源列或问题文本。源列是 `pa.Array` 的字符数据，目标列是定长浮点列表的数组。同一个文档在表里有一条源项和对应向量项，但仅在 Python 侧能通过列名与元数据找到它们的计算关系；不是多存了一个自包含的模型文件。

注册表单例在模块级有一个 `__REGISTRY__`；`get_registry` 返回这一对象，类实例 `_functions` 映射键是显式别名，无别名时用类名。`register` 入口返回装饰器；同名、不同类注册冲突抛 `KeyError`，原来映射不变。同一个类即便通过显式别名再次注册也保持幂等，类属性标记仍写 `__embedding_function_registry_alias__`，序列化优先读取它；自带类名若没碰撞可同时享有不同别名。实例列表返回键列表的副本；`reset` 清空 `_functions`，并不充当运行中模型的卸载或可信策略清除。

表内 JSON 元数据每条带四个名字：`name`、`model`、`source_column`、`vector_column`。`get_table_metadata` 把记录列表转为 JSON 字符串，再编码为字节，键为 `embedding_functions`。`parse_functions` 读取字符串或字节两种键并返回以向量列名为键的映射，不是源列名映射。信件的信封有这套四字段；模型字典来自 `safe_model_dump` 保留的创建参数，其中字面密钥在创建时会被拒绝，变量引用可保留到表里。没有 `create` 过程得到的对象缺少 `_original_args` 时，该出错的准备会被挡住。

`TextEmbeddingFunction` 的 `compute_source_embeddings` 经 `sanitize_input` 把单字符串变成列表，把 Arrow 数组取成列表；它再把输入交给 `generate_embeddings`。查询入口复用源计算，所以同文本调用同一方法；图像或其他多模态函数可自己提供不同实现。抽象约定的输出允许某些项为 `None`，但可空并不等于写入无条件允许错误向量，后续还会查维度、策略和 Schema。

嵌入列的可空性、列表的固定长度与函数参数都不是同一种表元数据。一个已存在的空向量列仍可对应同一绑定；如果生成结果包含 `None` 或错误长度，后面还要按写入策略决定是否接受该批。表中的真实模型名、设备或指令参数会影响数字分布，因此恢复时值得保留；解析后的密钥和各函数私有缓存只属于运行中的实例。

<figure class="wiki-viz" data-viz="lancedb-embedding-alias-graph" data-kind="graph-relate" data-title="从表中的别名和参数到本地类与实例"></figure>

## 怎么实现的

### 一、注册表只记账，不帮实现求值

`register` 在类定义时检查它是否继承 `EmbeddingFunction`，不满足就拒绝。存入的是类对象而不是已经加载模型的实例，因此 `get` 的直接结果可以直接作类检查或交给 `create`。文档示例的自定义类只用于说明接口，不会在本页运行；推断外部的 API 质量不能当成源码的保证。注册成功也不意味着安装了每类模型包的依赖，模块导入、模型构造或推理时仍可能失败。

`register` 在重复注册时会先拒绝再赋别名。源码测试专门覆盖了空别名、无别名、相同名称不同类及同类别名已存在等情形。分开看两个名字空间：别名 "separate" 可以指向另一个与已注册裸类同名的类，显式字符串别名才是查找键。排除错误后，写表的是 `__embedding_function_registry_alias__`，因此不能只改造另一 Python 对象的类名冒用同名模型。

### 二、创建是显式阶段，先解析敏感变量再授权

`EmbeddingFunction.create` 先经由类变量解析调用参数，再实例化子类。参数解析先深拷贝传入 dict，敏感键若是硬编码字符串会被拒绝，并附上改用变量的提示。`$var:name` 通过全局注册表取值，没有定义就靠错误消息提示；带默认值的 `$var:name:default` 用冒号分隔一次，默认值本身可含冒号。缺省只适合非敏感运行开关，不应塞进密码。实例创建成功后，`_original_args` 保存的是原调用参数（含变量引用而不是已解析秘密），以便重建描述。

函数对象由调用者创建，因此是当前进程认可的使用决定，而非只从表里随意获得的配置。创建后，`_trust` 把显式选择远程代码的模型版本或实例端点加入当前进程的信任集合；因此同一进程新建表后通常可继续用它，但信任不随配置 JSON 复制到新进程。这与 `_restore` 中的检查是同一条原则的两个面：先由调用者发起，再允许被恢复，而不是让表内布尔字段自行取得权力。

### 三、函数表序列化只发名字和参数，不具名函数也能解析

`function_to_metadata` 对普通函数优先类上的注册别名，无注册名则回落类名；对被安全拦截后仍可往返的占位函数，则从其 `function_name` 取原名，不把占位类名覆盖成真实名。记录中的 `model` 就是 `safe_model_dump` 的原始参数，源/目标列名原样放入。这个规则能保存配置文件的信息，也让共享配置保留可重建性，但原有函数类必须能按名查到。它也不包含序列化后的模型参数之外的私有运行时状态，更不能带上已经清空的注册表。

`parse_functions` 在同进程恢复时逐个调用 `_restore(name, args)`。先向类注册表取类，再解析变量，形成一个没有实际调用构造器的模型来读取信任标记和端点。正常时再 `cls(**resolved)` 建真实对象，并写回会话参数。所以通过表元数据并非绕过 Python 构建构造器或运行 `__init__` 的另一种途径。未注册名字先失败，别希望模糊字符串匹配来替代安装或注册。

### 四、读元数据需要本机同名实现，但信任结论是恢复前就定的

源测试 `test_embedding_function` 用显式写入的元数据测试恢复后才计算查询；构建测试用没有别名的函数，验证其类名引用能重新打开表继续写。可见表只提供选择的钥匙，钥匙能开哪扇门由当前进程的已注册类给出。同一个名字在本进程若被注册为另一种代码，不能把表内容视为证明同一种嵌入实现，也不能以“它以前写进去的”覆盖现在的注册表。

若注册别名有冲突，不能自动忽略错误继续算向量；源码测试验证冲突之后旧表仍可按旧名检索。新建表时原始向量列若已经有非空值，写入阶段会检查它无须计算；已有数据是否“属于同一空间”不是只由 JSON 里的名字自动证明的。

### 五、读取源/目标关系并补目标列是另一个步骤

`sanitize_create_table` 用传入的 `embedding_functions` 覆盖模型中潜在的元数据，否则沿用模型附带的表元数据。进入 `_sanitize_data` 后，`_append_vector_columns` 先合并 reader、schema 与调用参数处获取的 metadata，解析这些函数；没有配置直接返回同一 reader。创建空目标列时优先用传入 schema 的字段类型；没有时按函数 `ndims()` 构造浮点固定列表，父层允许缺失。这里仅创建准备批的结构，并非表外另写入一个独立列。

`gen` 对每批逐列处理。目标列缺失或全部为 null 时取 `batch[conf.source_column]` 求值。如果目标列已经有至少一个非空向量，便保留整批，不把逐行空值都自动补算；表设计者因此可以传入现成向量。测试用全零的合法向量证明没有用向量值真伪判断，是看是否为 null；在列值异常时由后续容错策略处理。缺目标列则 append，现有全空列则 set 替换；两个动作共同保证这一批对输出 Schema 的形状一致。配置若同时有目标列和源列依赖，不能用向量对应的字段名称猜测计算输入。

### 六、算出来的列表先遵守宽度，不合格项受写入策略管理

产出按目标 Arrow 固定长度建立数组，因此不能直接拿一个假定宽度的普通数组来遮掩函数输出错误。输入指定 Schema 和 output Schema 都可能影响宽度检查。`_append_vector_columns` 会摘取不为 `None` 且宽度相符的项，对浮点类型制造全空坏项交给后面的处理，二进制等被浮点策略忽略的宽度对象则留空，避免把失败值存成可搜索向量。最终 `_handle_bad_vectors` 按 `error`、`drop`、`fill`、`null` 等策略处理；测试验证空列表、None、错宽在创建和追加两种操作都受相同策略约束，而不是只有 NaN 才受管理。

`on_bad_vectors="null"` 需要相应列表类型可空，测试先 `alter_columns` 将向量字段设为可空；test_with_existing_vectors 则证明已有目标值能免去重算。两者分别涉及 Schema 是否允许缺失、何时触发求值，不能用同一个配置开关处理。函数的 `ndims` 还可能为了判断宽度而加载模型，不要把它当作纯常量带宽的字段；已存在合适向量列可减少某些依赖。

### 七、请求解析先决定能不能算，再进入向量构建器

同步 `LanceQueryBuilder._resolve_query` 处理 `query_type`。`vector` 分支用 `_query_to_vector`：输入本来就是同步识别的向量则直接走，若是其他可嵌入的输入就取对应列的 `conf`，调用查询函数取第零项，没有配置则报 `No embedding function for`。函数返回零向量供构建，其他返回项不会作为另一条独立查询。`auto` 对 JSON 可识别的列表、元组、NumPy、Arrow 列表直接按向量；其他字符串在指定目标列有配置时计算，否则回落为 FTS。不能把这种自动选择理解为必然文本向量搜索。

异步 `AsyncTable.search` 还要按 schema 推断目标列，随后取 `funcs.get(vector_column_name)`，没有匹配时给列名错误，并附当前有哪些列的提示。生成查询用独立 `embedding_executor` 跑阻塞函数，避免占满一般线程池；函数失败仍由外层传播。`auto` 对字符串可并发查索引；若源列已有 FTS 索引，生成向量后又选 `hybrid`，构建的是两腿查询；否则只选向量腿。非文本的图片本身是向量入口，不是都当 JSON 数组。显式 `hybrid` 用文本问题生成向量并保留文本腿；把显式向量用于这条路径会被拒绝。

`nearest_to` 的检索表示会验形状并交给后端，客户端只付一次函数计算的成本。例如内置的未识别名称、错误维度在构造向量时先产生可读异常；生成后也不能说数据库会拿原文自动重算模型。多查询向量、重排器或不同检索模式是别的处理，不会因为转换成功就自动优化，也不保证可回退获得所有线上精度。自动查询推断错目标列时，显式 `vector_column_name` 比猜名字更适合。

<figure class="wiki-viz" data-viz="lancedb-embedding-steps" data-kind="step-machine" data-title="先看表元数据，再把写入批推向量到目标列"></figure>

### 八、写入和查询都可以被临时故障截断或延长

`compute_source_embeddings_with_retry` 与查询侧的封装都通过 `retry_with_exponential_backoff`，包装整个计算方法，再等待后尝试。默认实例有 `max_retries` 设置，设置为 `0` 是不给额外重试；带的退避基数十秒预算和随机抖动由工具层控制。HTTP 状态为 408、409、429 或至少 500 被视为可重试，401、400、404 等是永久失败；未知自定义异常可能按可重试处理，不能因返回文本直白就认为随时可重复请求。

覆盖计算函数的是逐调用重试，不是把整个客户端写入或搜索引擎事务回滚。若配置宽度错误、空输出或缺少依赖这类确定错误在后续校验才暴露，重试机制也不能代替校验；测试对异常服务调用计数并确认永久失败不睡着重试。有些提供者需保持批量输入与返回索引对齐，相应内部模块单独处理；这不意味着用户自定义 `generate_embeddings` 返回任意长度，就能被自动补成正确批。

### 九、源列更新不自动偷偷编码

同步 `update` 的说明明确不计算嵌入；更新嵌入源列需同一次调用给出所有关联向量列，否则 `ValueError`。异步路径会先 `_embedding_column_pairs` 读源/向量列对，不为了检查而恢复模型，然后只看本次实际更新列路径。更新源列而不改目标列便拒绝，同时提供两条列则可走更新；若想重新计算，用专门合并写入路径。重算时之所以不依赖恢复被拦截的函数对象，是因为只检查元数据中的列对而非加载其底层模型，这也能让“读取模型做计算”和“保护关系完整性”两件工作分开。

### 十、同名原子和可读导航不等于函数挂载到每种后端

`_embedding_column_pairs` 还支持新的 `lancedb::column_definitions` 中 `kind["Embedding"]`，读取源列和 `dest_column`，如果目标列名缺省，用 `source + "_embedding"` 作为外部表达式导航。注意这里推导后选列、保留依赖；它与本页按 `conf` 命名目标列的显式关联不是完全相同一张表，不能把默认列名规则用于所有嵌入函数。同样，这份较新命名只是读配对，不替调用者构造嵌入对象、确认后端能力或迁移已有列。

Schema evolution 测试验证重命名或删除由嵌入函数使用的源/目标列会被拒绝，未绑定列仍可变化，表版本和关系均保留；这与函数注册表冲突和坏向量拒绝分别控制不同对象。写入 / 查询批量、线程执行器、注册表恢复、更新保护放在一起看，一个简单 `search("文字")` 背后其实是几个明确的契约：可信函数、列身份、数据空间和数量 / 类型对齐，任何一层都不能拿另一层成功过来替代。

## 一次操作里数据怎么变

假设表声明有一行源列 `text`，目标列 `vec`，元数据名为 "demo"。注册表在本进程已经登记了对应类，表重建实例后，`configs["vec"]` 是函数、源列和目标列的组合。空表接收一批文字时，`_append_vector_columns` 增加 `vec` 列并把文字转换成一列定长数字；批不再只有输入那几列。策略通过后交给存储写入，查询时读取的结果有这组数值，而模型和参数原文并没有写到该记录中。

接着加入一批已经有非零 `vec` 的记录，目标列存在且不全空，不再以文字生成新值；如果目标列整批为空，则会再计算。追加、创建都遵循关联与坏向量策略。对于补全的某一行，若函数返回错误宽度或 `None`，合法数据的列数组可能还要接通后续处理：默认丢弃写入计划，较宽策略可保留其他项但此向量空或指定填值。这是在一个准备批完成写入前的行为，不能把已返回错误前局部算出的向量看作文档已经提交。

查询 `search("同一段问题")` 时，选定的列必须存在解析后的配置；文本先去 `compute_query_embeddings_with_retry` 拿第一条有效输出，再放进 `nearest_to`。这时创建的查询包含数值而不是原字符串，可搜索空间由当时恢复的函数对象提供。若列表、NumPy 等已经是向量，则直接作为数值进入，不会因为另有一份注册表就重新解释它；若没有选中列的函数，显式向量模式直接报错，自动模式从字符串走 FTS 带的是另一条路线。最后给用户的命中仍可能是源文档 id，向量用于在客户端派生表的检索步骤，不是把命中结果发送回模型再编码。如果同一条查询包含重排、投影省略向量或返回打分列，它们是查询终端的业务字段，不应误认为原始嵌入绑定也跟着改写。

<figure class="wiki-viz" data-viz="lancedb-embedding-no-function-fork" data-kind="flow-chart" data-title="函数名、参数和列配置在哪一步拒绝"></figure>

## 关键取舍

- **按别名共享实现，按参数表达具体模型。** 注册许多同类实现只是不同类或配置，换模型可换创建参数。显式名到类、类上的原配置到实例、实例的列关系一起决定正确性，不能只看其中一个。
- **持久化绑定比持久化模型小。** 存名称和小型配置是轻量办法，而存储不携带模型权重。代价是回读时依赖同名实现；同名冲突、缺少组件或不可信恢复要明确失败，不能静默用别的模型发送请求。
- **自动计算写入与查询方便，但不等于任意更新有事务化重算。** 只读和追加可让源 → 向量映射少写一份代码，已有源列修改若不同步处理目标值，会破坏向量对应关系。拒绝或使用专门合并路径，比替用户做隐性网络调用可控。
- **指数退避节省对服务的持续压力，但不保证所有失败可恢复。** 临时故障可以重试，确定错误只原样报告；这并不保证任意多模态函数、批大小或并发读取都安全。

## 边界与常见误解

- **元数据里写有函数名不等于无需重新注册。** `parse_functions` 还原类对象所必需的类只来自本进程注册表；它不是从函数名安装第三方包的机制。重开表仍可能因没有函数类而查不到。
- **写入和查询出自同一空间要靠同一配置。** 同名叫 `vec`、同为向量宽度的源结果数值不一定能比。源码默认调用双方各自由所选函数供值，客户端可以输入已算好的向量而不触发重新算；绕开工具保护也不意味着把另一模型的结果变成了合法。
- **不是定义来源列就保证每次更新重新计算。** 新批中已有非空的目标向量保留；源列更新仍要同时提供目标列或用合并路径。注册表保存对象不代表数据库数据列有触发器。
- **“维度不符”与“服务超时”归不同策略。** 生成函数返回 `None`、空列表或错误宽度的问题由库的检查/坏向量策略处理；程序错误和缺少依赖可能根本不应重试。429、网络错误与未知异常的重试条件也不完全按一个 HTTP 大类判断。
- **教科书式函数注册表并不实时列出所有模型提供者。** `list_functions` 只列当前 `_functions` 键，`reset` 仅清函数映射，不带端点和信任集合处理；不要把成功的 `assert "openai" in ...` 文档片段当成该进程已经导入全部提供方。新别名也可注册到别的类，原有表和旧别名不受字典覆盖式替换。

## 源码落点

- [注册表与元数据](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/embeddings/registry.py)：`EmbeddingFunctionRegistry`、`register`、`_restore`、`parse_functions`、`function_to_metadata` 与 `_embedding_column_pairs`。
- [函数抽象与变量解析](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/embeddings/base.py)：`create`、`__resolveVariables`、`safe_model_dump`、`EmbeddingFunctionConfig`。
- [批向量补全、更新与查询](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/table.py)、[查询转换](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/query.py)、[创建表入口](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/db.py)。
- [嵌入测试](https://github.com/lancedb/lancedb/blob/main/python/python/tests/test_embeddings.py)、[注册表冲突测试](https://github.com/lancedb/lancedb/blob/main/python/python/tests/test_embedding_registry.py)。

## 参考

- [Pydantic 模型的 Schema 映射](f64-lance-model-pydantic-schema.md)、[Python 与异步连接](f61-async-connection-sync-wrapper.md)、[混合检索两路合并](f54-execute-hybrid-two-leg-merge.md)。
- [Pydantic 模型验证](https://docs.pydantic.dev/latest/concepts/models/)：模型参数与实际计算实例的背景；[Apache Arrow 表与元数据](https://arrow.apache.org/docs/python/data.html)：用于理解 schema metadata 与值列的区别。

## 与主核 / AI 的关系

AI 应用用同一嵌入函数把资料和问题变成向量，注册表让表中的列绑定能在重开时找回。向量只提供相似检索的输入，不自动验证资料真伪或相同模型部署；如果应用更换模型，应把新配置和列版本作为自己的数据策略，而不是用同名列冒充旧空间。生成向量可能耗时、会访问远端或需要可信配置，涉及调用时要承认模型服务层和过滤 / 索引语义的边界。注册表本身不构成向量索引，也不产生跨进程共享的缓存命中。
