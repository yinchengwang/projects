---
project: marqo
feature: index-info-fields
title: IndexInfo 与向量/文本字段切分
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/neural_search/models/index_info.py
    symbols: [IndexInfo, get_neural_settings, get_vector_properties, get_text_properties]
  - path: src/marqo/neural_search/enums.py
    symbols: [NeuralField, NeuralSettingsField]
  - path: src/marqo/neural_search/backend.py
    symbols: [get_index_info, add_customer_field_properties]
  - path: src/marqo/neural_search/index_meta_cache.py
    symbols: [get_index_info, get_cache, refresh_index]
  - path: src/marqo/neural_search/validation.py
    symbols: [validate_vector_name, validate_field_name]
  - path: src/marqo/neural_search/utils.py
    symbols: [generate_vector_name]
---

# IndexInfo 与向量/文本字段切分

## 先讲个场景

你写了一个搜索接口，想让调用方指定"只在 title 字段上搜"。marqo 的 `search` 接受一个 `searchable_attributes` 参数，但它要的是 `__vector_` 开头的向量字段名，而调用方更愿意写 `title`。中间那层转换谁来做？答案不在查询代码里，而在一个只有三十几行的 `NamedTuple` 上：`IndexInfo`。它把一个索引的模型名、字段映射与神经设置打成三个字段，再挂上两个切分方法——`get_vector_properties` 告诉你哪些是向量字段，`get_text_properties` 告诉你哪些是客户文本字段。调用方不必自己记 `__vector_` 前缀规则，也不必自己排除 `__chunks`、`__field_name` 这些保护名。

但真用起来有两个反直觉的地方。第一，`get_vector_properties` 并不在顶层 `properties` 上找向量字段，而是往下钻两层到 `properties["__chunks"]["properties"]`——因为向量列是挂在块容器下面的，不在顶层。第二，`get_text_properties` 返回的是**顶层**客户字段，它把保护字段排掉，却不排除 `__chunks` 下面的任何东西——这靠的正是"保护字段名"清单。还有一处细节：`search` 处理 `searchable_attributes` 分严格与宽松两路——严格模式要求用户直接写带前缀的向量名并校验它存在，宽松模式才用 `generate_vector_name` 给字段名加前缀再取交集。这一页把 `IndexInfo` 的字段形状、两个切分方法的过滤逻辑，以及它们与写入、查询两端的对齐关系讲清楚。

## 一句话职责

`IndexInfo` 是一个三字段 `NamedTuple`（`model_name`、`properties`、`neural_settings`），除了 `get_neural_settings` 的拷贝读取，还提供了 `get_vector_properties`（钻进 `__chunks.properties` 挑 `__vector_` 前缀的向量列）与 `get_text_properties`（在顶层排除向量前缀与保护字段名后剩下的客户字段），让检索路径不必自己认前缀或记保留名。

## 机制是什么

### 一个不可变的记录对象加三个读取方法

`IndexInfo` 用 `NamedTuple` 定义，三个字段都是公开的：`model_name` 是编码模型的字符串，`properties` 是索引字段映射的字典，`neural_settings` 是补全后的设置字典。`NamedTuple` 不可变——不能用 `info.model_name = ...` 改字段，但 `properties` 与 `neural_settings` 这两个字典字段本身可变，改它们的内容是允许的。缓存更新时并不是改某个字段，而是构造一条全新的 `IndexInfo` 覆盖旧记录，比如 `add_customer_field_properties` 与 `refresh_index` 都是这么做的。

三个方法都是读方法：`get_neural_settings` 返回一份 `neural_settings` 的浅拷贝；`get_vector_properties` 返回向量字段的子字典；`get_text_properties` 返回客户文本字段的子字典。没有写方法——所有写都通过"重建整条记录再覆盖缓存"完成。

### 向量字段藏在 __chunks 下面两层

`get_vector_properties` 的实现是一行字典推导：

```python
return {
    vector_name: vector_props
    for vector_name, vector_props in self.properties[NeuralField.chunks]["properties"].items()
    if vector_name.startswith(NeuralField.vector_prefix)
}
```

它先取 `properties["__chunks"]`，再取里面的 `"properties"`，然后在这个子字典上筛 `startswith("__vector_")`。为什么是两层？因为建索引时 `mappings.properties` 只有一个 `__chunks` nested 字段，客户字段与它们的向量列都在 `add_customer_field_properties` 里被加进 `__chunks.properties`——客户字段本身既加到顶层（text 类型），也对应地在 `__chunks` 下加一个 `__vector_<字段>` 的 `knn_vector` 列。所以"向量字段名"只在块容器这一层出现，顶层看不到。

方法旁边的注释写着 "Perhaps a better approach is to check if the field's props is actually a vector type, plus checks over fieldnames"——作者知道只靠前缀判断不严谨（万一个客户字段恰好以 `__vector_` 开头就会误判），但校验层 `validate_field_name` 禁止客户字段用这个前缀，所以约定成立。

### 文本字段用排除法而不是正数法

`get_text_properties` 的推导条件是：

```python
if not text_field.startswith(NeuralField.vector_prefix)
    and not text_field in NeuralField.__dict__.values()
```

两个否定条件：名字不能以 `__vector_` 开头，且名字不能出现在 `NeuralField` 枚举的所有属性值里。后者一次性排掉了 `__field_name`、`__field_content`、`__doc_chunk_relation`、`__chunk_ids`、`__chunks`、`__vector_`、`_highlights`、`_score` 这些保护名——因为 `NeuralField.__dict__.values()` 包含类里定义的全部字符串属性。`__chunks` 也在其中，所以顶层唯一的 nested 字段不会出现在文本字段集里。

这个"排除法"带来两个后果。其一，任何新增的保护字段只要加进 `NeuralField` 枚举，就自动被两个切分方法排除，不用改方法本身。其二，未来如果 OpenSearch 在 mapping 顶层塞了别的内部字段（不在枚举里），它会漏进 `get_text_properties`——方法是白名单式的否定，不是对 `text` 类型的正向断言。

<figure class="wiki-viz" data-viz="marqo-index-info-struct" data-kind="struct-layout" data-title="IndexInfo 三个 NamedTuple 字段与 properties 的嵌套形状"></figure>

### 两个方法吃的是同一份 properties

`get_vector_properties` 与 `get_text_properties` 的差别不在数据源，而在"从哪一层取、按什么规则筛"。前者钻进 `__chunks.properties` 按前缀**收**向量列；后者留在顶层按前缀与保护名**排**客户字段。同一份 `properties` 字典因此被两套逻辑用不同方式解释。理解这一点，就能明白为什么"向量字段"与"文本字段"不是两个互斥的集合：向量名在块层、文本名在顶层，它们本来就不在同一层，不会互相冲突。

### 从 mapping 到 IndexInfo 的反解

`backend.get_index_info` 是 `IndexInfo` 的出厂口：GET `{index}/_mapping`，校验 `_meta` 层、`model`、`neural_settings` 三个键，取 `res[index]["mappings"]["properties"]` 作为 `properties`，构造 `IndexInfo` 并写进缓存。`create_vector_index` 是另一个出厂口：它用请求体的 `properties` 副本直接构造 `IndexInfo`。两个口的产物形状一致，都是"三字段 + 两个切分方法"的 NamedTuple。

<figure class="wiki-viz" data-viz="marqo-index-info-matrix" data-kind="matrix-grid" data-title="properties 条目与两个切分方法的归类矩阵"></figure>

## 数据结构长什么样

### IndexInfo 的三字段

| 字段 | 类型 | 来源 | 谁读它 |
|---|---|---|---|
| `model_name` | `str` | `_meta.model` 或请求体里取出的 `model_name` | 向量化时选模型 |
| `properties` | `dict` | `_mapping` 响应的 `mappings.properties` 或其副本 | 两个切分方法、动态加字段 |
| `neural_settings` | `dict` | `_meta.neural_settings` 或补全后的字典 | `get_neural_settings` |

字段少而平，意味着 `IndexInfo` 不保存"哪些字段是向量"的独立清单——这份信息只能从 `properties` 现场推导。好处是缓存条目与集群 mapping 的形状一一对应；代价是每次取向量字段都要遍历并筛一遍字典。

### properties 的嵌套形状

一份写入过客户字段的索引，`properties` 大致长这样：

```python
{
    "title": {"type": "text"},
    "content": {"type": "text"},
    "__chunks": {
        "type": "nested",
        "properties": {
            "__field_name": {"type": "keyword"},
            "__field_content": {"type": "text"},
            "__vector_title": {"type": "knn_vector", "dimension": 384, ...},
            "__vector_content": {"type": "knn_vector", "dimension": 384, ...},
        },
    },
}
```

顶层有客户字段与 `__chunks` 两类；`__chunks.properties` 里有块骨架字段与向量列两类。`get_text_properties` 扫顶层，留下 `title`、`content`；`get_vector_properties` 扫 `__chunks.properties`，留下 `__vector_title`、`__vector_content`。两个集合没有交集，因为根本不在同一层。

### 过滤规则的精确定义

| 名字样例 | 所在层 | `get_text_properties` | `get_vector_properties` |
|---|---|---|---|
| `title` | 顶层 | 收下 | 看不到（不在块层） |
| `content` | 顶层 | 收下 | 看不到 |
| `__chunks` | 顶层 | 排除（保护名） | 作为下钻入口 |
| `__vector_title` | `__chunks.properties` | 看不到（不在顶层） | 收下（前缀匹配） |
| `__field_name` | `__chunks.properties` | 看不到 | 排除（无前缀） |
| `__vector_` | 枚举值本身 | 排除（保护名） | 无此字段 |

"看不到"与"排除"是两回事：前者是因为方法根本没有遍历那一层，后者是遍历到了但条件为假。这个区分在排障时有用——`__vector_title` 不出现在文本字段里，不是因为它被保护名规则挡了，而是因为文本方法只看顶层。

### 三个读取方法的返回语义

| 方法 | 返回 | 是否拷贝 |
|---|---|---|
| `get_neural_settings` | `self.neural_settings.copy()` | 浅拷贝顶层 |
| `get_vector_properties` | 新字典（推导式构造） | 是新对象，但 value 是原属性字典的引用 |
| `get_text_properties` | 新字典（推导式构造） | 同上 |

三个方法都不返回原对象的直接引用：`get_neural_settings` 显式 `.copy()`，两个切分方法用推导式现场构造新字典。但都是浅层——嵌套的属性字典对象仍与 `IndexInfo.properties` 共享。调用方改返回字典里的某个 `properties` 内容，仍会改到缓存记录里的对象。

### 三个字段的协同关系

`model_name` 决定"用哪个编码器"，`neural_settings` 决定"文本怎么切块、是否归一化"，`properties` 决定"有哪些字段可搜"。三者分别被下游的不同路径读取：写入路径取 `model_name` 调 `vectorise`，检索路径取 `properties` 的切分结果拼查询体，而 `neural_settings` 通过 `get_neural_settings` 供配置检查使用。它们被打包进同一条记录，是因为这三项信息都来自同一份索引 mapping——拆开存就要处理三份缓存之间的一致性。

### 为什么 properties 用字典而不是字段列表

`properties` 保留的是 OpenSearch mapping 的原始形状（键为字段名、值为属性字典），而不是简化成字段名列表。这让 `get_vector_properties` 能把属性字典连同名字一起返回——检索路径拿到向量名的同时还能读到 `dimension`、`method` 等 `knn_vector` 配置。代价是切分方法必须在返回时再构造一遍字典，不能只返回名字集合。

## 怎么实现的

### 第一步：NamedTuple 定义字段

`class IndexInfo(NamedTuple)` 列出三个字段与类型注解。没有 `__init__`，没有默认值，构造时必须给齐三个参数。`get_neural_settings` 等三个方法作为类方法体的一部分定义在这个 NamedTuple 上——NamedTuple 可以带方法，只是不能给字段赋新值。

### 第二步：get_neural_settings 只做浅拷贝

`return self.neural_settings.copy()`。没有更深的处理。这个方法的存在意义是给调用方一份"可以改而不影响缓存"的顶层字典——比如查询路径想临时改一个设置键再传给下游，改拷贝不会污染缓存里的真值。

### 第三步：get_vector_properties 下钻两层

用 `self.properties[NeuralField.chunks]["properties"]` 定位块容器的子映射，再推导式筛 `startswith(NeuralField.vector_prefix)`。如果索引还没写过任何客户字段，这个子映射只有 `__field_name` 与 `__field_content`，两个都不以 `__vector_` 开头，返回空字典——这与"空索引没有向量字段"的事实一致。如果 `properties` 里根本没有 `__chunks` 键，会抛 `KeyError`；正常索引都经建索引路径写入了这个骨架，所以这个假设成立。

### 第四步：get_text_properties 双重排除

推导式遍历 `self.properties` 的顶层条目，条件是两个 `not`：不以向量前缀开头，且不在 `NeuralField.__dict__.values()` 里。注意第一个条件对顶层来说几乎永远为真——客户字段被 `validate_field_name` 禁止以 `__vector_` 开头，`__vector_` 前缀的字段也只存在于块层。所以真正起作用的是第二个条件：排掉所有保护名。`__chunks` 因此被排除，`title`、`content` 被留下。

### 第五步：两个方法都不验证属性类型

源码注释两处都写着 "Perhaps a better approach is to check if the field's props is actually a vector type"。两个方法都只按名字过滤，不看 `{"type":"knn_vector"}` 或 `{"type":"text"}`。这是"命名约定代替类型检查"的典型：前缀与保护名清单构成协议，校验层保证客户不破坏协议，切分层就可以只看名字。

### 第六步：缓存里换记录不换字段

`index_meta_cache.get_index_info` 在缓存未命中时调 `backend.get_index_info`，拿到新 `IndexInfo` 后写进 `index_info_cache[index_name]`；`refresh_index` 同样用新记录覆盖；`add_customer_field_properties` 把旧记录拆开、合并 properties、再构造一条新 `IndexInfo` 覆盖。没有一处是"修改现有 IndexInfo 的字段"——NamedTuple 的不可变性把更新统一成"重建覆盖"。

<figure class="wiki-viz" data-viz="marqo-index-info-trace" data-kind="trace-path" data-title="一个 __vector_title 字段穿过两个过滤器的轨迹"></figure>

## 一次操作里数据怎么变

从集群 mapping 到调用方拿到的两个字段集，数据形态经历四次变换：

| 步 | 动作 | `properties` 形状 | 切分结果 |
|---|---|---|---|
| 0 | 集群里只有建索引骨架 | 顶层只有 `__chunks` | 向量集空、文本集空 |
| 1 | 写入 title 字段 | 顶层加 `title`，块层加 `__vector_title` | 尚未重算 |
| 2 | `add_customer_field_properties` 重建 `IndexInfo` 并写缓存 | 两层都有新键 | 缓存里是新记录 |
| 3 | 检索时调 `get_text_properties` | 扫顶层 | 得到 `{"title": ...}` |
| 4 | 检索时调 `get_vector_properties` | 扫块层 | 得到 `{"__vector_title": ...}` |

第 0 步的"文本集空"值得单独记：建完索引还没写文档时，顶层除了 `__chunks` 没有任何字段，`get_text_properties` 返回空字典。这不是缓存坏了，而是"还没有客户字段"的真实状态。词法检索此时搜不到任何东西，不是因为字段被误排除，而是因为根本没有字段。

### 一条向量名的去重之旅

写入 `title` 字段时，`utils.generate_vector_name("title")` 拼出 `__vector_title`，接着 `validation.validate_vector_name` 校验它以 `__vector_` 开头、去掉前缀后非空、且不是保护名。校验通过后才作为 `knn_vector` 字段写进 `__chunks.properties`。等到检索时，`get_vector_properties` 又用同一个前缀 `startswith` 把它收进向量集。同一个 `NeuralField.vector_prefix` 常量在生成、校验、切分三处被引用——它既是命名约定，也是三处逻辑对齐的唯一真相源。

### 缓存未刷新时的时间差

如果另一个进程刚写了 `title` 字段，本进程的缓存还停留在第 0 步，`get_text_properties` 与 `get_vector_properties` 都看不到新字段。`search` 每次会起后台线程调 `refresh_index` 更新缓存，但后台线程与主查询并发——首次检索可能用到旧缓存。这就是 `neural_search.py` 模块 docstring 里承认的"缓存与 searchable_attributes 交互"差异的根源：字段集来自缓存，缓存更新是异步的。

### 从字段集到查询体的衔接

`get_vector_properties` 返回的字典键是 `__vector_title` 这类带前缀的向量名，而 `search` 处理 `searchable_attributes` 分两路：严格模式（`raise_on_searchable_attribs` 为真）把用户给的集合原样交给 `validate_searchable_vector_props` 校验——所以这时用户必须自己写带前缀的向量名；宽松模式才用 `generate_vector_name` 给每个属性加前缀，再与 `get_vector_properties().keys()` 取交集，找不到就静默丢弃。两条路最终都落到同一份向量集，但对"用户该写 `title` 还是 `__vector_title`"的要求相反。

### 重建覆盖的三个入口

`IndexInfo` 记录只在三处被整体替换：`backend.get_index_info` 反解 mapping 后写入（缓存未命中）、`refresh_index` 从集群回读后覆盖（后台刷新）、`add_customer_field_properties` 合并新字段后覆盖（写入阶段）。三处都构造新的 `IndexInfo`，没有一处改现有记录的字段。因此"当前缓存里是哪条记录"完全由最后一次覆盖决定，不存在"半更新"状态——这也是不可变记录带来的直接好处。

## 关键取舍

### 取舍一：用 NamedTuple 而不是可变类

不可变让"更新缓存"只能是"重建覆盖"，避免了多处代码各自改字段导致的不一致。代价是每次加字段都要复制 `properties`、合并、`neural_settings.copy()` 再构造新对象——一次写入里这条路径会跑一遍，分配成本换来结构上的单一写入口。

### 取舍二：按名字过滤而不是按属性类型过滤

两个切分方法只看字段名前缀与保护名清单，不看 `type` 字段。好处是过滤逻辑极短、不依赖 OpenSearch 返回的属性细节；代价是正确性完全依赖"客户字段不能叫 `__vector_*`"这条约定，而这个约定由另一个文件的 `validate_field_name` 守着——一旦校验被绕过，切分就会误判。

### 取舍三：向量字段与文本字段分处两层

向量列挂在 `__chunks.properties`，客户文本字段留在顶层。这让"一个字段切多块、每块一个向量"的存储模型自然成立，也让两个切分方法各扫一层、互不干扰。代价是取向量名必须下钻两层，`get_vector_properties` 里那个 `["__chunks"]["properties"]` 的路径成了隐性契约——改块容器字段名要同时改这里。

### 取舍四：返回浅拷贝而不是深拷贝

三个读取方法都只做浅层隔离：新字典、旧 value。这让读取很便宜，但调用方拿到向量属性字典后若修改其内容，会改到缓存里的真值。选择的是性能与简单，而不是完全的值语义隔离。

## 边界与常见误解

**误解一：以为 `get_vector_properties` 在顶层 properties 上找向量字段。** 不是。它下钻到 `properties["__chunks"]["properties"]`，因为向量列是挂在块容器下面的。顶层的 `__vector_title` 不存在。

**误解二：以为 `__chunks` 不出现在文本字段里是因为它以双下划线开头。** 直接原因是它在 `NeuralField.__dict__.values()` 里，被保护名条件排除。"双下划线开头"本身不是判据——判据是"等于某个枚举属性值"。

**误解三：以为两个方法返回互斥的集合。** 它们扫的不是同一层：文本扫顶层，向量扫块层。互斥是存储分层的自然结果，不是方法里有什么互斥判定。

**误解四：以为切分会校验字段类型。** 不会。源码注释明说 "perhaps a better approach is to check if the field's props is actually a vector type"，当前实现只按名字前缀与保护名过滤，`type` 字段完全没读。

**误解五：以为 `get_neural_settings` 返回的是缓存里的原字典。** 它返回浅拷贝。改返回值的顶层键不会污染缓存，但改嵌套子字典（如 `text_preprocessing`）的内容仍会改到缓存对象。

**误解六：以为空索引也会返回一些默认字段。** `get_text_properties` 与 `get_vector_properties` 都只反映 `properties` 里实际存在的条目。建索引骨架里只有 `__chunks`，所以两个方法都返回空字典——这是正确行为，不是缓存未初始化。

**误解七：以为 `IndexInfo` 字段不可变就等于整条记录只读。** NamedTuple 只保证字段绑定不可改，`properties` 与 `neural_settings` 两个字典本身仍可变。真正的"只读纪律"靠调用约定，不靠类型系统。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/marqo/neural_search/models/index_info.py` | `IndexInfo` | 三字段 NamedTuple 与三个读取方法 |
| `src/marqo/neural_search/models/index_info.py` | `get_vector_properties` | 下钻块层、按 `__vector_` 前缀收向量列 |
| `src/marqo/neural_search/models/index_info.py` | `get_text_properties` | 扫顶层、排除向量前缀与保护名 |
| `src/marqo/neural_search/enums.py` | `NeuralField` | `__chunks`、`__vector_` 与全部保护字段名的唯一定义 |
| `src/marqo/neural_search/backend.py` | `get_index_info` | 从 `_mapping` 反解并构造 `IndexInfo` |
| `src/marqo/neural_search/backend.py` | `add_customer_field_properties` | 合并新字段后重建 `IndexInfo` 覆盖缓存 |
| `src/marqo/neural_search/validation.py` | `validate_vector_name` | 保证向量名以前缀开头且去掉前缀后不是保护名 |
| `src/marqo/neural_search/utils.py` | `generate_vector_name` | 用同一前缀常量把客户字段名拼成向量名 |

## 参考

- [marqo 官方仓库](https://github.com/marqo-ai/marqo)：`IndexInfo` 与两个切分方法的源码出处，本页所有符号的来源。
- [Python 官方文档：NamedTuple](https://docs.python.org/3/library/typing.html#typing.NamedTuple)：不可变元组子类的字段与方法定义方式，对应 `IndexInfo` 的更新策略。
- [OpenSearch 映射文档：nested 字段类型](https://opensearch.org/docs/latest/field-types/supported-field-types/nested/)：`__chunks` 为什么必须是 nested，以及块与父文档为何共处一个索引。

## 与主核 / AI 的关系

主核的字段视图同样要区分"客户可见字段"与"内部派生字段"，但把这份区分做成目录级元数据而不是靠前缀约定。对照这一页，三条启示值得记下：

1. **内部命名空间要单一定义并多处复用。** `__vector_` 前缀同时用于生成、校验、切分三处，共享 `NeuralField` 枚举是它能对齐的原因。给 agent 设计内部字段时，保护前缀与保留名清单应当只有一个定义源。

2. **按名字过滤等于把正确性外包给另一层。** 两个切分方法不看类型，靠 `validate_field_name` 守住约定。一旦有第二条写入路径绕过校验，切分就会误判。凡是"靠命名约定"的地方，都要确认所有写入口都经过同一道校验。

3. **缓存中的派生视图要明确一致性语义。** 字段集来自缓存，而缓存靠后台线程刷新，首次检索可能看到旧字段集。给 agent 提供"当前有哪些字段"这类查询时，要么同步刷新，要么在接口上声明它是近似视图——不能让调用方误以为它是强一致的。
