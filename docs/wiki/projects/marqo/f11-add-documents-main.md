---
project: marqo
feature: add-documents-main
title: add_documents 主链路：404 兜底建索引与 bulk 写入
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/neural_search/neural_search.py
    symbols: [add_documents, create_vector_index, translate_add_doc_response, _clean_doc]
  - path: src/marqo/neural_search/backend.py
    symbols: [get_index_info, add_customer_field_properties]
  - path: src/marqo/errors.py
    symbols: [MarqoApiError, MarqoError]
  - path: src/marqo/neural_search/utils.py
    symbols: [dicts_to_jsonl, generate_vector_name]
  - path: src/marqo/neural_search/validation.py
    symbols: [validate_doc, validate_field_name]
  - path: src/marqo/processing/text.py
    symbols: [split_text]
  - path: src/marqo/processing/image.py
    symbols: [chunk_image]
  - path: src/marqo/s2_inference/clip_utils.py
    symbols: [_is_image]
  - path: src/marqo/s2_inference/s2_inference.py
    symbols: [vectorise]
---

# add_documents 主链路：404 兜底建索引与 bulk 写入

## 先讲个场景

你第一次往一个还没建过的索引 `products` 里丢一批文档：`ix.add_documents([{"_id": "p1", "title": "一双跑鞋", "image": "shoe.jpg"}, ...])`。你没有先调 `create_index`，甚至不确定集群里有没有这个索引。marqo 替你做了决定：它先去拉这个索引的 mapping，收到一个 404 且错误体里写着 `index_not_found_exception`，于是**先建索引再写**；紧接着它发现 `title` 是普通字符串、`image` 后缀像图片，分别走文本切块与图像切块，逐块交给模型变成向量，把向量塞进 `__chunks` 这个 nested 数组，最后把所有父文档与它们的块攒成一条 `_bulk` 请求一次发出去。

这条链路里藏着几个会让调用方困惑的边界。写错集群地址时，404 的错误消息里没有 `index_not_found_exception`，marqo 不会"顺手帮你建一个新索引"，而是把异常原样抛回——所以兜底建索引只针对"索引确实不存在"，不针对"地址根本不对"。另一个坑是块数与向量数不相等时，函数直接抛 `RuntimeError`，而不是跳过不匹配的块；这解释了为什么一个预处理函数的长度 bug 会让整批写入失败。还有一件事值得注意：作者在函数 docstring 里自承这段写入不是原子的——父文档可能写成功而块写失败，留下一个词法可搜、向量搜不到的"半截文档"。这一页把从入口到 bulk 响应的整条路径逐段拆开，也把这些边界摆到明面上。

## 一句话职责

`add_documents` 把一批客户文档转成"父文档 + 每字段多个带向量的块"：先取索引信息（404 且消息含 `index_not_found_exception` 时兜底建索引），逐字段判定文本或图像并切块、向量化、校验长度一致后塞进 `__chunks`，为新增字段追加 knn 映射，再用一条 `_bulk` JSONL 请求把指令行与文档行交替写入，可选刷新，最后把 OpenSearch 响应翻译成 marqo 自己的格式。

## 机制是什么

### 整条链路是六个阶段

`add_documents` 不是一个薄薄的转发，它把六件事串在一个函数里：一是用 `backend.get_index_info` 拿 `IndexInfo`，失败时按错误类型决定是否建索引；二是遍历文档、校验字段名与 `_id`、收集新字段；三是对每个字段按内容类型分派到文本切块或图像切块；四是调 `s2_inference.vectorise` 把块变成向量并校验数量一致；五是把向量块挂到文档的 `__chunks` 上，同时把新字段的 knn 映射写进集群；六是把指令与文档交替拼成 JSONL 发 `_bulk`，按需刷新并翻译响应。这六个阶段里任何一步抛错，整批写入就中止——所以理解这条链路，重点是知道每一步在哪失败、失败后留下什么状态。

### 兜底建索引是精确匹配，不是宽泛容错

开头那段 `try/except` 只捕获 `MarqoApiError`，并且要求同时满足两个条件：`s.status_code == 404`，以及字符串 `index_not_found_exception` 出现在 `str(s)` 里。两个条件都成立才调 `create_vector_index` 再重新 `get_index_info`；否则 `raise s` 原样抛出。这里没有"任意 404 都建索引"，也没有"任意 API 错误都忽略"。`MarqoApiError` 的 `status_code` 来自底层 `Response.status_code`，`str(s)` 里会带上解析后的响应体，所以这条判定实际上依赖后端返回的错误类型字符串——这也是为什么它只对 OpenSearch 风格的索引缺失报错生效。

### 索引信息是所有预处理参数的唯一来源

拿到的 `index_info` 同时提供三样东西：`properties`（已有字段集，用来判断哪些字段是新加的）、`model_name`（向量化用哪个模型）与 `neural_settings`（切块长度、重叠、分词方法、图像 patch 方法、是否归一化、是否把 URL 当图像）。这些参数都来自建索引时写进 mapping `_meta` 的自描述信息，经 `backend.get_index_info` 反解成 `IndexInfo` 后读出来。调用方改不了单次写入的切块参数——要改就得改索引的 `neural_settings`。

### 字段内容的三路分派

函数只处理两类值：`str` 与 `PIL.Image.Image`，其他类型的字段被跳过、不生成块。在两类之内再分：`str` 且 `_is_image` 判定为假，走 `text_processor.split_text`；否则（字符串看起来像图片，或本来就是 PIL 图像）走 `image_processor.chunk_image`。`_is_image` 的判定很朴素：看后缀名是否在 `.jpg/.png/.bmp/.jpeg` 集合里，或者看是不是合法 URL，再或者是数组/PIL 对象。也就是说一个存着图片路径的字符串字段会被当图像处理，而一个普通描述文字字段走文本切块——这个分派是自动的，用户不写类型声明。

### 先改映射再写文档

切块完成后，函数先调 `backend.add_customer_field_properties` 给新字段追加映射，然后才发 `_bulk`。顺序不能反：接收文档的节点要能按新映射解析块里的 `__vector_title` 字段。映射的维度来自 `s2_inference.get_model_properties(model_name=index_info.model_name)`，method 块写死为 `hnsw/nmslib/innerproduct`。这一步的具体结构在 f10 已展开，这里只需记住它发生在 bulk 之前。

<figure class="wiki-viz" data-viz="marqo-add-docs-404-fallback" data-kind="flow-chart" data-title="索引不存在 404 时的兜底建索引分叉"></figure>

## 数据结构长什么样

### bulk_parent_dicts 是指令与文档的交替列表

最终发给 `_bulk` 的不是一批文档对象，而是一个扁平列表 `bulk_parent_dicts`。每篇文档往里追加两个元素：第一条 `indexing_instructions` 是 `{"index": {"_index": index_name, "_id": doc_id}}`，只有索引名与文档 ID 两个键；第二条 `copied` 是去掉 `_id`、加上 `__chunks` 的文档正文。N 篇文档就是 2N 个元素，交替排列——这就是 bulk 协议要求的"一行指令、一行正文"。`utils.dicts_to_jsonl` 用 `json.dumps` 逐行序列化，中间以换行拼接，末尾再补一个换行。列表长度是奇数就说明中间某处漏了一半，数据会被集群按错位解析。

### __chunks 数组里每个元素有三类键

每个块是一个字典：`utils.generate_vector_name(field)` 生成的 `__vector_<字段>` 键存这一块的向量列表、`NeuralField.field_content` 存重建后的块文本、`NeuralField.field_name` 存来源字段名。同一个字段切出几块，就有几个这样的字典；不同字段的块混在同一个 `__chunks` 数组里，靠 `field_name` 区分来源。注意块里没有 `chunk_id`——源码里虽然生成了 `chunk_id = str(uuid.uuid4())`，但并没有写进块字典，这行是死代码。真正标识文档的是指令行里的 `_id`，块本身没有独立 ID。

### 父文档保留客户字段，块文档独占向量字段

写进去的父文档 `copied` 保留全部客户原字段（`title`、`image` 等字符串原样留着），额外多一个 `__chunks` 数组。块不作为独立顶层文档存储，而是嵌在父文档的 nested 字段里——这就是"父文档 + 块共处一个索引"的真实含义：它们不是两类文档，而是一类文档里嵌了一个块数组。检索时 nested 查询打块、父文档返回，靠的正是这个结构。

### 一条 bulk 指令的字段布局

```python
indexing_instructions = {"index": {"_index": index_name, "_id": doc_id}}
copied = doc.copy()
del copied["_id"]
copied["__chunks"] = chunks
bulk_parent_dicts.append(indexing_instructions)
bulk_parent_dicts.append(copied)
```

这段代码说明三件事：`_id` 只在指令行出现，不在正文里；`copied` 是文档的浅拷贝，改 `__chunks` 不影响调用方传进来的原字典；指令与正文严格成对追加，中间不允许插入别的东西。

### 三个辅助集合在循环里各自累积

除了 `bulk_parent_dicts`，函数还维护三个小容器：`existing_fields` 是进入循环前从 `index_info.properties.keys()` 建的一次性集合，之后不再变化；`new_fields` 是空集合，遇到不在 `existing_fields` 里的字段名就加进去；`doc_ids_to_update` 是空列表，只有显式带 `_id` 的文档才把那个 ID 追加进去。这三个容器的形态不同不是随意的：字段要去重用集合，因为同一字段在多篇文档里重复出现时映射只需改一次；文档 ID 要留成列表，是因为它记录的是"这批里哪些 ID 是客户指定的"这一有序事实。注意 `doc_ids_to_update` 在当前的 `add_documents` 里只写不读——循环之后没有任何代码再用到它，是保留的钩子。

### 响应翻译会剥掉 OpenSearch 的元数据

`translate_add_doc_response` 接收 bulk 的返回字典，删掉顶层的 `took` 并改名成 `processingTimeMs`，把每个 `items[i].index` 里的 `_index`、`_primary_term`、`_seq_no`、`_shards`、`_version` 五个键删掉，只留精简后的条目，再补上 `index_name`。调用方看到的响应因此不是 OpenSearch 的原样返回，而是一份被裁剪过的 marqo 视图。

<figure class="wiki-viz" data-viz="marqo-add-docs-bulk-layout" data-kind="struct-layout" data-title="bulk 请求体相邻两行的指令与文档布局"></figure>

## 怎么实现的

### 兜底建索引的两条件判定

入口第一步是 `index_info = backend.get_index_info(config=config, index_name=index_name)`，包在 `try` 里。`backend.get_index_info` 会发一个 GET 到 `{index}/_mapping`，并按三层结构校验：索引名键、`mappings`、`_meta` 都必须存在，且 `_meta` 里要有 `model` 与 `neural_settings` 两个键，否则抛 `MarqoNonNeuralIndexError`。当索引根本不存在时，底层 `HttpRequests` 会把后端的 404 响应包成 `MarqoApiError`，其 `status_code` 取自 `Response.status_code`，`message` 是解析后的 JSON 体。捕获后依次检查：状态码是不是正好等于 404，`str(s)` 里是否包含 `index_not_found_exception` 这个子串。两个都为真才认定为"索引确实不存在"。

### 建完再取，不复用半成品

一旦判定成立，代码调 `create_vector_index(config=config, index_name=index_name)` 建索引。这个函数用默认 `neural_settings` 拼出带 `knn` 开关、`__chunks` nested 映射和 `_meta` 自描述的 `vector_index_settings`，PUT 到集群，并立刻把一条 `IndexInfo` 写进进程内缓存。兜底分支并不使用这次 PUT 回去的 settings 对象，而是紧接着再调一次 `backend.get_index_info` 重新从集群拉 mapping——这保证了后续代码看到的 `index_info` 和"索引本来就在那儿"的情形完全一致，不会因为走了兜底分支就拿到一个结构不同的对象。

### 非兜底错误原样抛出

`except` 分支的 `else: raise s` 是这段兜底逻辑的安全阀。如果错误是 403、500、超时，或者 404 但错误体里没有 `index_not_found_exception`（例如路径拼错打到了一个不存在的 endpoint），异常会原样冒泡给调用方。marqo 不会因为"反正写不进去"就静默建一个新索引——这一点在写错集群地址、代理返回假 404 时尤其重要：你能立刻看到真实错误，而不是莫名其妙多出一个空索引。

### existing_fields 与 new_fields 的差集

拿到 `index_info` 后，`existing_fields = set(index_info.properties.keys())` 记下 mapping 顶层已有的字段（通常包含 `__chunks`）。遍历每篇文档的字段时，`if field not in existing_fields: new_fields.add(field)` 把新字段名收进一个集合。这个集合是后面 `add_customer_field_properties` 的输入——只有新字段才需要追加 knn 子字段与文本映射。用集合而不是列表意味着同名字段在多篇文档里出现时只会处理一次。

### 文档校验与 _id 的两条路

每篇文档先 `validation.validate_doc(doc)`，它只检查文档不是空字典；再对 `copied` 的每个键做 `validate_field_name`，挡掉空名、以 `__vector_` 或 `__chunks` 开头、含非法字符、以及正好是保护字段名的字段。接着看 `"_id" in doc`：有 `_id` 时必须是字符串类型，否则抛 `MarqoError`；校验通过后把 `_id` 从 `copied` 里 `del` 掉，加入 `doc_ids_to_update`。没有 `_id` 时用 `str(uuid.uuid4())` 生成一个。无论哪条路，最后都把 `doc_id` 写进指令行的 `indexing_instructions["index"]["_id"]`——所以 `__chunks` 之外的"文档身份"只存在于指令行。

### 非字符串非图像的字段直接跳过

字段内容进入 `for field in copied` 循环后，第一道门是 `isinstance(field_content, (str, Image.Image))`。数字、布尔、列表、字典等类型都不满足，于是这个字段不产生任何块——它仍然原样留在父文档里，词法检索能搜到，但向量检索搜不到。这是"只向量化字符串与图像"的直接后果，也是为什么客户字段的语义类型实际上由值的 Python 类型隐式决定。

### 文本路径：三个参数全从 neural_settings 取

当字段是字符串且 `_is_image(field_content)` 为假时，代码从 `index_info.neural_settings[NsField.index_defaults][NsField.text_preprocessing]` 里依次取 `split_method`、`split_length`、`split_overlap`，再调 `text_processor.split_text(field_content, ...)`。这三个参数分别决定分词方式、每块多少个词/句/段、相邻块重叠多少。默认值来自 `get_default_neural_index_settings()`：句子切分、长度 2、重叠 0。切出来的 `content_chunks` 直接作为 `text_chunks`，也就是写进块的 `__field_content`——块文本是重建后的字符串，不是原始字符片段。

### 图像路径：方法、设备与归一化开关

字符串看起来像图片或值本来就是 PIL 图像时，代码从 `neural_settings` 的 `image_preprocessing.patch_method` 取切图方法，调 `image_processor.chunk_image(field_content, device=config.indexing_device, method=image_method)`，返回 `content_chunks`（图像 patch 列表）与 `text_chunks`（每个 patch 对应的原始坐标框）。注意这里 `device` 用的是 `Config.indexing_device`，和检索用的 `search_device` 是两个独立配置。`patch_method` 的默认值是 `None`，此时 `chunk_image` 走 no-op 分支，把原图当唯一块——所以不做任何配置就不会多切。

### vectorise 把两种内容统一成向量列表

无论文本还是图像路径，`content_chunks` 都交给 `s2_inference.vectorise`，参数包括 `model_name=index_info.model_name`、`content=content_chunks`、`device=config.indexing_device`、`normalize_embeddings`（从 `neural_settings` 取）和 `infer=infer_if_image`（即 `treat_urls_and_pointers_as_images`）。`vectorise` 内部按 `(model_name, device)` 缓存已加载模型，对文本与图像走不同编码器，最终统一输出二维浮点列表——每一行对应一个块。归一化开关决定向量是否按 L2 缩放，必须与建索引时 method 块的 `innerproduct` 口径一致。

### 长度一致性检查是硬失败

向量化之后立刻比较：`if len(vector_chunks) != len(text_chunks)` 就抛 `RuntimeError`，消息里带上两个长度和一句"检查预处理函数"。这不是 warning，而是中止整批写入。它的存在是因为后面的 `zip(text_chunks, vector_chunks)` 会静默按较短的那个截断——如果不检查，一个预处理 bug 会导致某些块丢失向量却无人知晓。对图像路径来说，`text_chunks` 是坐标框列表，数量应等于 patch 数；对文本路径来说，它等于切块数。任何一边不一致都说明切块与向量化之间的契约被打破。

### 块字典的组装与 field_name 溯源

通过长度检查后，`zip` 逐一配对，`generate_vector_name(field)` 给键加 `__vector_` 前缀，`NeuralField.field_content` 存块文本（文本路径是重建字符串，图像路径是坐标框），`NeuralField.field_name` 存来源字段名。每个块唯一不同的只有向量与内容，块 ID 那行 `chunk_id = str(uuid.uuid4())` 并没有写进字典。同一个字段的多个块靠内容区分，不同字段的块靠 `field_name` 区分——检索时高亮正是取块的 `field_name` 与 `__field_content` 拼出来的。

### 映射先落地，文档后写入

所有文档循环结束后才调 `add_customer_field_properties`，把 `new_fields` 转成两处映射改动：顶层加文本字段，`__chunks.properties` 下加 `__vector_<字段>` 的 `knn_vector`。这个 PUT 必须成功，否则后面的 bulk 会因为映射里没有向量列而失败。映射改完才发 `index_parent_response = HttpRequests(config).post(path="_bulk", body=utils.dicts_to_jsonl(bulk_parent_dicts))`。注意这两步是两个独立请求，中间没有事务包裹——这正是作者 FIXME 里"原子性问题"的由来。

### auto_refresh 与响应翻译

如果 `auto_refresh` 为真，bulk 之后再 POST 一次 `{index}/_refresh`，让刚写入的文档立刻可搜；否则要等集群默认的刷新周期。最后 `translate_add_doc_response` 把 OpenSearch 的 bulk 返回裁剪成 marqo 的视图：去掉 `took` 改叫 `processingTimeMs`，删掉每条 item 里的五个元数据键，补上 `index_name`。调用方拿到的 `items` 里每个条目只有 OpenSearch 真正关心的结果与状态字段。

### 作者自承的三个 FIXME

函数 docstring 明写了三条未解决的问题：父文档写入成功而块写入失败时，会留下不可向量检索的父文档；设计上只支持单分片索引；块写入失败时缺少恰当的错误处理。这三条不是文档作者的推测，而是源码里的原话。理解这条链路时要把它们当成既定事实：add_documents 提供的是"尽力写入"，不是"要么全成要么全不成"的事务语义。

<figure class="wiki-viz" data-viz="marqo-add-docs-field-steps" data-kind="step-machine" data-title="逐字段判定类型到切块向量化的推进"></figure>

## 一次操作里数据怎么变

以一批两篇文档为例。写入前，集群里只有建索引时写好的 `__chunks` nested 映射和 `_meta` 自描述，进程内缓存有一条 `IndexInfo`；调用方手里是客户字段构成的字典列表，第一篇带显式 `_id`，第二篇不带。

第一篇文档进入循环，指令行先成形：`{"index": {"_index": "products", "_id": "p1"}}`。正文是文档的浅拷贝，`_id` 被删掉。假设它有 `title` 与 `image` 两个字段，且都不在 `existing_fields` 里，`new_fields` 收进这两个名字，`doc_ids_to_update` 收进 `"p1"`。`title` 是字符串且不像图片，按句子切成两块（`split_length=2`）；`image` 后缀是 `.jpg`，走图像切块得到整图框加若干网格框。两块文本与若干块图像分别向量化，长度校验通过后，每块变成一个含 `__vector_title`、`__field_content`、`__field_name` 的字典，全部塞进 `copied["__chunks"]`。第二篇文档重复同样的过程，因为不带 `_id`，指令行里的 ID 是新生成的 UUID 字符串，`doc_ids_to_update` 不变。两篇文档各往 `bulk_parent_dicts` 追加两个元素，列表长度到 4。

循环结束后，`add_customer_field_properties` 给 `title` 与 `image` 各加一条顶层文本映射和一条 `__chunks` 下的 `knn_vector` 映射，并覆盖进程内缓存。随后 `dicts_to_jsonl` 把四行（两篇 × 指令加正文）拼成换行分隔的字符串，POST 到 `_bulk`。若开刷新，再 POST 一次 `_refresh`。最后 bulk 响应被翻译成带 `processingTimeMs` 与 `index_name` 的字典。整个过程中，客户字段的值从未被改写，变的只是"多了一个 `__chunks` 数组"和"映射多了几列"。

如果这中间任何一步抛错，整批写入就停在那个阶段：长度不一致时连 `_bulk` 都不会发出；映射 PUT 失败则文档完全没写；bulk 部分成功时则可能出现父文档在、块不可搜的状态。不同阶段失败留下的集群状态并不相同，这正是作者三条 FIXME 关注的问题。反馈给调用方的成功响应里，`items` 数量与提交行数一一对应，但响应本身不区分"父文档成功、块失败"这种半成功状态——要发现它只能再查一次文档与向量检索结果。

## 关键取舍

**第一，用嵌套块换检索粒度。** 把一块向量塞进父文档的 `__chunks` 而不是另建独立文档，好处是检索命中块时父文档的所有原字段都现成可用，不需要二次回表；代价是映射要写成 nested、查询要写 nested knn、结果要按 `_id` 归并，整条读取链路都比普通向量检索复杂。

**第二，兜底建索引是便利也是隐式副作用。** 用户少写一次 create_index，但代价是"索引不存在"这个状态被悄悄改变，而且判定依赖后端错误字符串。这种便利在写错地址时不会误伤（因为错误串不匹配），在正常的首次写入时却省了一步——取舍点在于错误码与错误消息的精确匹配。

**第三，长度一致性用中止换数据安全。** 宁可整批失败也不静默截断，是对"少写块"这类 bug 的强硬态度；代价是一个预处理函数的小失误会让整批写入全部回滚，而已有的父文档可能已经写进去一部分——因为这里没有事务。

**第四，映射与文档分两次请求。** 分开写让"加字段"这个动作可独立观察与复用，但放弃了原子性。作者把这个代价写进了 FIXME，没有试图掩盖。

## 边界与常见误解

- **误解：只要索引不存在，marqo 就会自动建一个。** 实际只有 `status_code == 404` 且 `str(s)` 含 `index_not_found_exception` 才建；别的 404 照抛，写错集群地址不会静默新建索引。
- **误解：数字、布尔字段也会被向量化。** 实际只有 `str` 与 `PIL.Image.Image` 两类值产生块，其他类型字段原样留在父文档里，词法可搜但向量搜不到。
- **误解：字符串字段一定走文本切块。** 实际会先过 `_is_image`：后缀是图片或合法 URL 的字符串被当图像处理，普通文字才走 `split_text`。
- **误解：块数与向量数差一两个无所谓，`zip` 会自然截断。** 实际会直接抛 `RuntimeError` 中止整批写入，这是刻意设计的安全阀。
- **误解：写入是原子的，要么全成功要么全失败。** 实际父文档与块通过两次独立请求写入，作者自承没有事务，可能留下不可向量检索的父文档。
- **误解：`_id` 是文档的一个普通字段。** 实际它只出现在 bulk 指令行，正文里的 `_id` 被显式删掉，块字典里也没有独立块 ID。
- **误解：`doc_ids_to_update` 会驱动后续更新。** 实际它在这版 `add_documents` 里只写不读，是个保留钩子；不要以为显式 `_id` 会走另一条写入分支。
- **误解：兜底建索引后会用刚拼好的 settings 继续写。** 实际代码再次调用 `get_index_info` 从集群重拉 mapping，兜底路径与普通路径拿到的是同一种 `IndexInfo`。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/marqo/neural_search/neural_search.py` | `add_documents` | 主链路：兜底、切块、向量化、bulk、翻译 |
| `src/marqo/neural_search/neural_search.py` | `create_vector_index` | 兜底分支调用的建索引函数 |
| `src/marqo/neural_search/neural_search.py` | `translate_add_doc_response` | 响应裁剪 |
| `src/marqo/neural_search/backend.py` | `get_index_info` | 取索引信息与三层结构校验 |
| `src/marqo/neural_search/backend.py` | `add_customer_field_properties` | 新字段映射追加 |
| `src/marqo/neural_search/utils.py` | `dicts_to_jsonl` | 批量请求 JSONL 序列化 |
| `src/marqo/processing/text.py` | `split_text` | 文本切块 |
| `src/marqo/processing/image.py` | `chunk_image` | 图像切块 |
| `src/marqo/s2_inference/s2_inference.py` | `vectorise` | 块到向量的统一入口 |
| `src/marqo/errors.py` | `MarqoApiError` | 兜底判定依赖的异常类型 |

## 参考

- [marqo 源码仓库](https://github.com/marqo-ai/marqo)
- [OpenSearch bulk API 文档](https://opensearch.org/docs/latest/api-reference/document-apis/bulk/)
- [OpenSearch nested 字段映射文档](https://opensearch.org/docs/latest/field-types/supported-field-types/nested/)
- [NLTK 分词器文档](https://www.nltk.org/api/nltk.tokenize.html)

## 与主核 / AI 的关系

对主核（多模态数据库内核）而言，`add_documents` 最值得对照的是**批量装载的非原子性**：主核的 COPY 与事务写入保证"要么全成要么全不成"，而这里把新字段映射与文档分成两次请求，父文档可能先于块落地。主核可以从中反向确认自己在批量路径上坚持事务的价值。

对 AI 工程而言，这条链路给出三条可迁移的经验。**其一，兜底行为必须精确匹配失败条件**——用状态码加错误类型字符串双重判定，避免把配置错误误判成资源不存在。**其二，预处理与推理之间的数量契约要显式校验**——`len` 不等就中止，比静默截断安全得多。**其三，字段类型不要隐式推断得太随意**：这里用 Python 值的类型与后缀名决定文本还是图像路径，灵活但难预测，agent 在构造写入请求时需要自己先归一化输入，避免一个 `.jpg` 后缀把本该是文字的字段送进图像编码器。
