---
project: marqo
feature: add-customer-field-properties
title: add_customer_field_properties：动态加字段与 knn_vector 方法块
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/neural_search/backend.py
    symbols: [add_customer_field_properties, get_index_info, get_cache]
  - path: src/marqo/neural_search/validation.py
    symbols: [validate_field_name, validate_vector_name, validate_searchable_vector_props]
  - path: src/marqo/neural_search/utils.py
    symbols: [generate_vector_name]
  - path: src/marqo/neural_search/enums.py
    symbols: [NeuralField]
  - path: src/marqo/s2_inference/s2_inference.py
    symbols: [get_model_properties]
  - path: src/marqo/neural_search/models/index_info.py
    symbols: [IndexInfo, get_vector_properties]
  - path: src/marqo/neural_search/neural_search.py
    symbols: [add_documents]
---

# add_customer_field_properties：动态加字段与 knn_vector 方法块

## 先讲个场景

你第一次往 `products` 索引写一条文档，里面有个新字段 `title`。marqo 不会让你先去改 mapping——它在 `add_documents` 里发现 `title` 不在现有字段集里，就把它收进 `new_fields`，切块、向量化、攒好 bulk 请求之后，先调一次 `backend.add_customer_field_properties`。这个函数干两件事：给 `title` 在顶层加一条 `{"type": "text"}` 的普通字段，同时在 `__chunks.properties` 下加一条 `__vector_title` 的 `knn_vector` 字段——后者才是向量检索真正打的目标。加完才发 bulk 把文档与块写进去。

这里藏着一个换模型就会踩的坑：`knn_vector` 字段的 `dimension` 来自模型属性（比如 MiniLM 的 384），但 `method` 块里的 `name=hnsw`、`space_type=innerproduct`、`engine=nmslib`、`ef_construction=128`、`m=24` 全是源码写死的常量。也就是说，一个索引的向量维度在建索引那一刻就固化进了 mapping，换一个不同维度的模型再写进去，映射就对不上了。这一页把这条"新字段 → 校验 → 生成向量名 → 拼方法块 → 合并缓存 → PUT 映射"的路径逐段拆开，也解释为什么客户字段名不能以 `__vector_` 或 `__chunks` 开头、也不能叫 protected 名。

## 一句话职责

`add_customer_field_properties` 把一批新客户字段名转成两处映射改动：顶层加 `text` 字段、`__chunks.properties` 下加 `__vector_<字段>` 的 `knn_vector` 字段（维度来自模型属性、method 块写死），合并进缓存里的 `IndexInfo.properties` 后重建记录覆盖缓存，最后发 `PUT {index}/_mapping` 把新映射交给集群。

## 机制是什么

### 它在写入链路里的位置

`add_documents` 开头先用 `backend.get_index_info` 拿 `index_info`，再用 `existing_fields = set(index_info.properties.keys())` 记录已有字段。遍历文档时，每个字段名先过 `validate_field_name`，凡是"合法且不在 `existing_fields`"的就进 `new_fields`。文档切块向量化、攒完 `bulk_parent_dicts` 之后，才调 `add_customer_field_properties(config, index_name, customer_field_names=new_fields, model_properties=...)`，然后才发 `_bulk`。

这个顺序很关键：**先改映射，再写文档**。接收文档的节点要能按新映射解析块里的 `__vector_title` 字段，映射必须先在。`model_properties` 参数是 `s2_inference.get_model_properties(model_name=index_info.model_name)` 的结果——也就是说方法块的维度来自索引自己记录的模型名，而不是调用方另传。

### 两处映射改动，一份 body

函数构造的 `body` 只有顶层一个 `properties`，里面同时放两类东西：`__chunks` 的 nested 字段（含所有 `__vector_*` 列）与每个客户字段的 `text` 条目。这两类在 body 里是平级的键，但实际上落在集群映射的不同层——`__chunks` 本来就是顶层 nested 字段，它的 `properties` 是块层；客户字段 `title` 直接是顶层字段。一次 `PUT {index}/_mapping` 就把两处都改了。

### __chunks 的向量列由字典推导式批量生成

```python
enums.NeuralField.chunks: {
    "type": "nested",
    "properties": {
        validation.validate_vector_name(
            utils.generate_vector_name(field_name)): {
            "type": "knn_vector",
            "dimension": model_properties["dimensions"],
            "method": { ... }
        } for field_name in customer_field_names
    }
}
```

这批向量列是推导式生成的：每个 `field_name` 先 `generate_vector_name` 加 `__vector_` 前缀，再 `validate_vector_name` 校验，通过后作为键。所有列共享同一个 `method` 块与同一个 `dimension`——因为它们的模型是同一个。如果 `customer_field_names` 为空，推导式产出空字典，body 里 `__chunks.properties` 是空的，`PUT` 仍然会发（这是"每个文档批次都调一次"的副产物）。

### 方法块：一个变量，五个常量

`dimension` 是方法块里唯一的变量，来自 `model_properties["dimensions"]`。其余五个值写死：`name="hnsw"`、`space_type="innerproduct"`、`engine="nmslib"`、`ef_construction=128`、`m=24`。注意 marqo 仓内没有 HNSW 建图或 nmslib 的实现——这些只是写进 OpenSearch 映射的字段值，真正的索引构建在 OpenSearch 的 k-NN 插件里。所以"换模型必须换索引"成立，是因为维度固化在集群映射里，而 marqo 没有在线重建向量列的能力。

<figure class="wiki-viz" data-viz="marqo-add-field-knn-layout" data-kind="struct-layout" data-title="knn_vector 字段里 dimension 与 method 的四层嵌套"></figure>

## 数据结构长什么样

### 请求体 body 的形状

函数拼出来的 body 只有一层顶层键 `properties`，但这个键下面同时装了两类语义不同的东西：`__chunks` 的 nested 声明（带着所有新向量列）与每个客户字段的 `text` 条目。它们虽然平级，却落在集群映射的不同深度——`__chunks` 本身是顶层 nested 字段，它的 `properties` 才是块层；客户字段 `title`、`content` 直接就是顶层普通字段。一次 `PUT {index}/_mapping` 把这两处一起改掉，所以理解这个 body 的关键是分清"同一层并列的两类键"与"嵌在块容器里的子字段"。

一次写入 `title`、`content` 两个新字段，body 大致是：

```python
{
    "properties": {
        "__chunks": {
            "type": "nested",
            "properties": {
                "__vector_title":   {"type": "knn_vector", "dimension": 384, "method": {...}},
                "__vector_content": {"type": "knn_vector", "dimension": 384, "method": {...}}
            }
        },
        "title":   {"type": "text"},
        "content": {"type": "text"}
    }
}
```

`__chunks` 的 nested 声明里既写 `type` 也写 `properties`——这不是新建索引（建索引时已有 `__chunks` 骨架），而是一次映射更新，往已有的 nested 字段里追加子字段。OpenSearch 允许对 nested 字段追加属性，所以这里只提交"新增部分"，不必重复提交已有的 `__field_name`、`__field_content`。

### dimension 与 method 字段对照

| 字段 | 值 | 来源 | 是否随模型变化 |
|---|---|---|---|
| `dimension` | `model_properties["dimensions"]` | 模型注册表 | **是** |
| `method.name` | `"hnsw"` | 源码常量 | 否 |
| `method.space_type` | `"innerproduct"` | 源码常量 | 否 |
| `method.engine` | `"nmslib"` | 源码常量 | 否 |
| `method.parameters.ef_construction` | `128` | 源码常量 | 否 |
| `method.parameters.m` | `24` | 源码常量 | 否 |

`dimension` 取自 `get_model_properties`，不同模型给出不同值（注册表里有 16、32、128、384、512、640、768、1024 等）。`space_type="innerproduct"` 用内积做相似度，与向量是否归一化配合——`neural_settings.index_defaults.normalize_embeddings` 默认为真时，内积等价于余弦相似度。

### 两份字典为什么要分开维护

body 与新缓存记录各自维护一份字段副本，不是冗余。body 是"要发给集群的增量"，只包含本次新增；`new_index_properties` 是"缓存里的完整状态"，包含旧字段加新字段。两者对客户字段的写法一致（都是 `{"type": "text"}`），但作用域不同。如果只写 body 不写缓存，后续检索的 `get_text_properties` 就看不到新字段；如果只写缓存不发 PUT，集群无法解析 bulk 里的新向量列。两条更新必须成对。

body 里的 `__chunks` 是一次"映射更新"而非"重新建字段"：`create_vector_index` 建索引时已经写过 `__chunks` 的 nested 骨架与 `__field_name`、`__field_content` 两个骨架字段，这里只提交新增的 `__vector_*` 子字段。OpenSearch 允许向已有 nested 字段追加属性，所以 body 不必重复声明骨架内容——这也是为什么 body 的 `__chunks.properties` 看起来"少了很多字段"，却仍然正确。

### 客户字段名的四道校验

`validate_field_name` 对字段名做五项判定：`isinstance(str)`、非空、不以 `__vector_` 开头、不以 `__chunks` 开头、不含 `ILLEGAL_CUSTOMER_FIELD_NAME_CHARS`（`.`、`/`、`\n`）、且不等于任何 `NeuralField` 枚举属性值。向量名 `validate_vector_name` 再做四项：字符串非空、以 `__vector_` 开头、去前缀后非空、去前缀后不是保护名也不是 `_id`。两道校验一前一后夹住 `generate_vector_name`。

<figure class="wiki-viz" data-viz="marqo-add-field-name-steps" data-kind="step-machine" data-title="客户字段名到向量名的四步推进"></figure>

## 怎么实现的

### 第一步：先取缓存里的旧记录

`existing_info = get_cache()[index_name]` 直接从缓存拿 `IndexInfo`，没有做 `in` 检查——调用方（`add_documents`）已经通过 `backend.get_index_info` 确保缓存里有这条记录。`new_index_properties = existing_info.properties.copy()` 做一次浅拷贝，后续所有合并都改这个副本，不改旧记录。这是"重建覆盖"而不是"原地修改"的第一步。

### 第二步：推导式生成 knn_vector 列进 body

body 里的 `__chunks.properties` 用字典推导式对每个 `field_name` 生成一条 `knn_vector`。键是 `validate_vector_name(generate_vector_name(field_name))`——生成在前、校验在后，返回值作为键。字段类型 `"knn_vector"`、`dimension` 与整个 `method` 块对每个新字段都一样。这一步只改 body，还没碰缓存。

### 第三步：顶层加客户字段，body 与缓存各写一份

```python
for field_name in customer_field_names:
    body["properties"][validate_field_name(field_name)] = {"type": "text"}
    new_index_properties[validate_field_name(field_name)] = {"type": "text"}
```

注意 `validate_field_name(field_name)` 被调用了两次——同一名字算两遍，结果相同。客户字段既写进 body（准备 PUT 给集群），也写进 `new_index_properties`（准备更新缓存）。这两处必须一致，否则缓存里的字段集与集群映射会分叉。

### 第四步：合并块层属性，而不是覆盖

```python
merged_chunk_properties = {
    **existing_info.properties[NeuralField.chunks]["properties"],
    **body["properties"][NeuralField.chunks]["properties"]
}
new_index_properties[NeuralField.chunks]["properties"] = merged_chunk_properties
```

两个字典解包合并：旧的 `__chunks.properties` 在前、新的在后。同名键后者覆盖前者，不同名键都保留。这保证第二次写入 `content` 字段时，第一次写入的 `__vector_title` 不会丢。测试 `test_chunk_properties_arent_deleted` 的 TODO 文档正好指向这个担忧——作者知道"别把旧属性弄丢"是这里的关键不变量。

### 第五步：重建 IndexInfo 覆盖缓存

```python
get_cache()[index_name] = IndexInfo(
    model_name=existing_info.model_name,
    properties=new_index_properties,
    neural_settings=existing_info.neural_settings.copy()
)
```

`model_name` 原样保留，`neural_settings` 浅拷贝，`properties` 用合并后的新字典。整条记录替换旧记录——`IndexInfo` 是 `NamedTuple`，本来也不能改字段。这一步发生在 PUT 之前，所以缓存先于集群更新：紧随其后的 bulk 写入与后续检索立刻能看到新字段，即使 PUT 请求的返回还没处理完。

### 第六步：才发 PUT _mapping

`mapping_res = HttpRequests(config).put(path=F"{index_name}/_mapping", body=json.dumps(body))`。body 用 `json.dumps` 序列化成字符串，`HttpRequests.put` 见 body 非空会补 `Content-Type: application/json`，`send_request` 收到 str 类型的 body 直接放进 `data` 参数，不再二次序列化。返回值原样返回给 `add_documents`（后者并不怎么用这个返回值）。

### 第七步：为什么两次校验缺一不可

`validate_field_name` 挡的是"客户字段名本身"：以 `__vector_` 开头会让客户字段冒充向量列，以 `__chunks` 开头会让它冒充块容器，等于任何 `NeuralField` 保护名都会破坏 `get_text_properties` 的排除逻辑。`validate_vector_name` 挡的是"生成出来的向量名"：它必须以 `__vector_` 开头（否则 `get_vector_properties` 的前缀筛选漏掉它）、去掉前缀后不能是保护名或 `_id`（否则和内部字段撞名）。两道校验分别保护两个名字空间，生成函数只是把前缀加上去。

### 第八步：写缓存与 PUT 的顺序取舍

缓存更新（第五步）在 PUT（第六步）之前，这带来一个短暂窗口：缓存里已有新字段、集群映射还没更新。若此时另一个线程发向量检索，会用 `__vector_title` 去查一个还没在集群建好的列，可能拿到空结果。反过来若先 PUT 后更新缓存，窗口里检索用的是旧缓存——查不到新字段，但不会打错列。marqo 选了前一种，与它整体"缓存先更新、后台收敛"的风格一致。

### 第九步：这是唯一一个"改映射"的写入口

`create_vector_index` 建索引时写初始映射，`add_customer_field_properties` 是后续唯一动态加字段的入口。两者共用同一套 `__chunks` nested 骨架与 `__vector_` 命名约定。`add_documents` 通过比较 `new_fields` 与 `existing_fields` 决定要不要调它——已存在的字段不会重复加，避免映射里出现重复条目。

<figure class="wiki-viz" data-viz="marqo-add-field-merge-diff" data-kind="state-diff" data-title="PUT _mapping 前后缓存 properties 的两处合并差异"></figure>

## 一次操作里数据怎么变

看一次写入 `title` 的完整序列，只看四个量：缓存 `properties` 的顶层键、`__chunks.properties`、`body`、集群映射。

| 步 | 动作 | 缓存顶层 | 缓存块层 | 集群映射 |
|---|---|---|---|---|
| 0 | 建索引后 | 只有 `__chunks` | `__field_name`、`__field_content` | 同左 |
| 1 | `add_documents` 发现新字段 `title` | 不变 | 不变 | 不变 |
| 2 | 推导式生成 `__vector_title` 进 body | 不变 | 不变 | 不变 |
| 3 | 顶层加 `title`、块层合并到 `new_index_properties` | 不变（还在副本上） | 不变 | 不变 |
| 4 | 重建 `IndexInfo` 写缓存 | 多出 `title` | 多出 `__vector_title` | **仍是旧的** |
| 5 | `PUT {index}/_mapping` | 不变 | 不变 | 两处都更新 |
| 6 | `_bulk` 写父文档与块 | 不变 | 不变 | 数据可查 |

第 4、5 步之间的窗口值得记：缓存已经领先集群。紧接着的 `_bulk` 写要依赖第 5 步的映射生效才能正确解析 `__vector_title`——所以顺序不能反。

### 第二次写入的保留效果

如果第二次写入 `content` 字段，第 3 步的字典解包会把旧的 `__vector_title` 与新的 `__vector_content` 一起保留。缓存块层从两个向量列变成三个（含骨架字段），不会回退。这正是"合并而不是覆盖"要保的不变量。

### 一个批次多字段的处理

`customer_field_names` 是一个 `set`——`add_documents` 用 `new_fields = set()` 收集。推导式遍历集合，顺序不确定，但因为每个字段各写各的键，顺序不影响结果。body 里的 `__vector_*` 列数量等于这批新字段数，所有列共享同一个 method 块。

### 空批次也会发 PUT

`add_documents` 每个文档批次都会调一次 `add_customer_field_properties`，即使 `new_fields` 为空。此时推导式产出空的 `__vector_*` 集合，body 里 `__chunks.properties` 是空字典，顶层也不加客户字段，但函数仍会走完"复制 properties → 合并空字典 → 重建 IndexInfo → PUT"的流程。这次 PUT 实际上没有改动映射，却带来一次写成缓存与一次 HTTP 往返——这是"每批次无条件调用"的代价。

### 与建索引路径的衔接

`create_vector_index` 建索引时写的 `mappings.properties` 只有 `__chunks` 骨架，并把 `properties.copy()` 写进缓存。第一条文档写入时，`backend.get_index_info` 又从集群反解一次覆盖缓存——两条路径产出的 `properties` 形状一致，都是"顶层只有 `__chunks`，块层有两个骨架字段"。`add_customer_field_properties` 就在这份骨架上做增量追加。把三条路径连起来看，缓存记录从"骨架"到"带客户字段"的演化完全由"建索引 → 反解 → 加字段"三次覆盖串行完成，没有中间态合并。

## 关键取舍

### 取舍一：动态加映射而不是预声明全部字段

marqo 不要求用户建索引时列出所有字段，首次写入时自动追加。好处是用户无需预先设计 schema。代价是每次写入都要比较字段集、可能发一次 PUT 映射、还要更新缓存——写入路径比"固定 schema"的方案更重。

### 取舍二：方法块写死而不是暴露参数

`hnsw`、`innerproduct`、`nmslib`、`128`、`24` 全是常量。好处是调用方不需要理解 HNSW 参数，一份索引的相似度语义统一。代价是没有任何调优空间——想要别的度量或参数只能改源码，且已建索引无法原地改向量列的 method。

### 取舍三：先更新缓存后 PUT

缓存先于集群更新，让同一进程的后续读取立刻看到新字段。代价是短暂的"缓存领先集群"窗口，并发检索可能打到一个还没建好的向量列。marqo 选择偏向本进程读路径的新鲜度，而不是严格的两阶段一致。

### 取舍四：合并旧属性而不是重建块层

字典解包合并保留了此前所有向量列。好处是增量写入不破坏已有字段。代价是 `existing_info.properties[NeuralField.chunks]["properties"]` 这个下钻路径成了隐性契约——若索引缺少 `__chunks` 骨架，这里会抛 `KeyError`。

## 边界与常见误解

**误解一：以为 `dimension` 是写死的。** 它来自 `model_properties["dimensions"]`，是方法块里唯一的变量；写死的是 name、space_type、engine、ef_construction、m 五项。

**误解二：以为 marqo 自己建 HNSW 图。** 没有。`hnsw`、`nmslib`、`ef_construction=128`、`m=24` 只是写进 OpenSearch 映射的字段值，建图在 OpenSearch 的 k-NN 插件里。

**误解三：以为客户字段名叫 `__vector_x` 会被自动改成合法名。** 不会。`validate_field_name` 直接抛 `MarqoError`，绝不放行。

**误解四：以为 `validate_field_name` 与 `validate_vector_name` 重复。** 前者校验客户字段名，后者校验生成后的向量名，分别保护两个名字空间，缺一不可。

**误解五：以为第二次写入会覆盖第一次的向量列。** 不会。字典解包先把旧 `__chunks.properties` 展开，新列后展开，同名覆盖、不同名保留。

**误解六：以为缓存更新发生在 PUT 之后。** 恰恰相反——先重建 `IndexInfo` 写缓存，再发 `PUT {index}/_mapping`，存在缓存领先集群的短窗口。

**误解七：以为 `neural_settings` 会被深拷贝。** 只做 `.copy()` 浅拷贝，嵌套子字典仍与旧记录共享——这与 `IndexInfo` 其它读取方法的浅拷贝纪律一致。

**误解八：以为每批写入都会加新字段。** `new_fields` 来自"字段名不在 `existing_fields`"的比较；已写过的字段不会重复进 body。若一批文档全是已有字段，`add_customer_field_properties` 仍会被调用并发一次无实际改动的 PUT——这是无条件调用的副产物，不是新字段机制在起作用。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/marqo/neural_search/backend.py` | `add_customer_field_properties` | 拼 body、合并缓存、发 PUT 映射 |
| `src/marqo/neural_search/validation.py` | `validate_field_name` | 校验客户字段名，挡保留前缀与保留名 |
| `src/marqo/neural_search/validation.py` | `validate_vector_name` | 校验生成后的向量名 |
| `src/marqo/neural_search/utils.py` | `generate_vector_name` | 用 `__vector_` 前缀拼向量名 |
| `src/marqo/neural_search/enums.py` | `NeuralField` | `__chunks`、`__vector_` 与保护名的唯一定义 |
| `src/marqo/s2_inference/s2_inference.py` | `get_model_properties` | 提供 `dimensions`，决定 knn_vector 维度 |
| `src/marqo/neural_search/models/index_info.py` | `IndexInfo` | 重建覆盖缓存的三字段记录 |
| `src/marqo/neural_search/neural_search.py` | `add_documents` | 调用本函数并决定 new_fields |

## 参考

- [marqo 官方仓库](https://github.com/marqo-ai/marqo)：`backend.py`、`validation.py` 的源码出处，本页所有符号的来源。
- [OpenSearch k-NN 插件文档](https://opensearch.org/docs/latest/search-plugins/knn/index/)：`knn_vector` 字段、method 块与 hnsw/nmslib 引擎的语义。
- [OpenSearch 映射更新文档](https://opensearch.org/docs/latest/field-types/mappings/)：`PUT {index}/_mapping` 如何向已有 nested 字段追加子字段。

## 与主核 / AI 的关系

主核把字段定义收进事务内的目录变更，不会在写入时悄悄改映射。对照这一页，四条工程启示值得记下：

1. **动态加字段要声明一致性窗口。** 本函数先更新缓存后 PUT，留出"缓存领先集群"的窗口。给 agent 设计"自动扩 schema"的路径时，要么把两步放进同一事务，要么明确声明读到新字段但查不到列的短暂状态。

2. **相似度语义应当是显式配置，不是写死常量。** 五个 method 参数散在源码里，调参要改代码、已建索引改不动。给 agent 用的向量索引应把度量与建图参数放进可查询、可演进的配置。

3. **保留命名空间要单一定义、两道校验。** 客户字段名与向量名各校验一次，共享 `NeuralField` 前缀常量，才没让用户输入破坏内部字段约定。凡是"用户可命名 + 内部保留名"共存的接口，都要有这种双侧校验。

4. **增量更新必须保留旧状态。** 字典解包合并保证第二次写入不丢第一次的向量列。凡是"追加式"的映射/配置更新，都要把"不覆盖既有项"做成显式的合并语义，而不是靠调用方记得带上旧值。
