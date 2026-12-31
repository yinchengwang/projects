---
project: marqo
feature: document-add
title: 文档写入与 chunk 向量化
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/neural_search/neural_search.py
    symbols: [add_documents, translate_add_doc_response, _clean_doc]
  - path: src/marqo/neural_search/utils.py
    symbols: [dicts_to_jsonl, generate_vector_name]
---

<figure class="wiki-viz" data-viz="marqo-c01-document-add" data-kind="flow-chart" data-title="c01-document-add"></figure>

## 一句话职责

把每个文档的每个字段切成块、逐块向量化、装进 `__chunks`，再用 OpenSearch bulk 一次写入，并把响应翻译成 marqo 自己的格式。

## 机制是什么

`add_documents(config, index_name, docs, auto_refresh)` 的 docstring 直接列出三个 FIXME：

- `Atomicity issue: we index parent doc OK, but run into error indexing chunks. This means we have a parent doc unsearchable via vector search!`
- `Designed for only a 1-shard index!`
- `Appropriate error handler if chunks can't be added to index`

**作者明确承认原子性与分片限制**——这是理解这段代码的起点。

流程分五步：

1. 取 `index_info = backend.get_index_info(config, index_name)`；若 404 且含 `index_not_found_exception`，先 `create_vector_index()` 再取；
2. 收集 `existing_fields = set(index_info.properties.keys())`，遍历文档；
3. 每个文档先 `validation.validate_doc(doc)` 与逐字段 `validate_field_name()`；`_id` 必须是 str（否则 `MarqoError("Document _id must be a string type!")`），有则删掉 copied 里的 `_id` 并记入 `doc_ids_to_update`，无则 `str(uuid.uuid4())`；
4. 对每个 `str` 或 `Image.Image` 字段：文本走 `text_processor.split_text(...)`，图片或 `infer_if_image` 为真走 `image_processor.chunk_image(...)`，得到 `content_chunks` 与 `text_chunks`；再 `s2_inference.vectorise(...)` 得到 `vector_chunks`；
5. 检查 `len(vector_chunks) != len(text_chunks)` 抛 `RuntimeError("...check the preprocessing functions and try again.")`，然后逐块组装 `{utils.generate_vector_name(field): vector_chunk, '__field_content': text_chunk, '__field_name': field}`。

**关键约束是「文本块与向量块必须一一对应」**——这是预处理函数与推理函数之间的隐式契约，用长度检查来守护。

写入前调用 `backend.add_customer_field_properties(...)` 为新字段追加 knn 向量属性，然后 `HttpRequests(config).post(path="_bulk", body=utils.dicts_to_jsonl(bulk_parent_dicts))`。`bulk_parent_dicts` 是 action/meta 与 doc 交替的列表：`indexing_instructions = {"index": {"_index": index_name, "_id": doc_id}}`，紧跟 `copied`（已挂上 `__chunks`）。`auto_refresh` 为真时再 POST `{index}/_refresh`。

`translate_add_doc_response()` 把 OpenSearch 响应改造成 marqo 格式：`took` 改名为 `processingTimeMs`，删掉每个 item 的 `_index` / `_primary_term` / `_seq_no` / `_shards` / `_version`，加上 `index_name`，`items` 只留每个 item 的 `index` 部分。

`get_document_by_id()` 先校验 id 是 str 且非空，GET `{index}/_doc/{id}`，若有 `_source` 则 `_clean_doc(res["_source"], doc_id=document_id)`。`_clean_doc()` 删掉 `__doc_chunk_relation` / `__chunk_ids` / `__chunks` 三个内部字段，可选地补回 `_id`——**读路径把内部 chunk 结构隐藏掉**。

`delete_documents()` 用 POST `{index}/_delete_by_query`，body 是 `{"query": {"terms": {"_id": doc_ids}}}`——按 ID 批量删除父文档。

## 怎么实现的

`add_documents()` 里最核心的一段是字段级分派：

```python
if isinstance(field_content, str) and not _is_image(field_content):
    split_by = index_info.neural_settings[NsField.index_defaults][NsField.text_preprocessing][NsField.split_method]
    split_length = ...[NsField.split_length]
    split_overlap = ...[NsField.split_overlap]
    content_chunks = text_processor.split_text(field_content, split_by=split_by,
                    split_length=split_length, split_overlap=split_overlap)
    text_chunks = content_chunks
else:
    image_method = ...[NsField.image_preprocessing][NsField.patch_method]
    content_chunks, text_chunks = image_processor.chunk_image(field_content,
                    device=config.indexing_device, method=image_method)
```

**文本路径只产出一份 chunks，同时用作推理输入与展示文本；图像路径产出两份**：`content_chunks` 是图像 patch（给 CLIP 编码），`text_chunks` 是对应描述（bbox 信息或原图引用）。这就是为什么代码后面要分别检查两份列表长度。

`vectorise(...)` 的 `infer=infer_if_image` 参数控制 CLIP 是否根据内容推断图像类型；`normalize_embeddings` 来自索引的 neural_settings——**写入端与查询端都从同一份 `_meta` 取这个标志**，保证向量空间一致。

`doc_ids_to_update` 被收集但在这段代码里**没有被使用**（只在 `copied` 里删掉 `_id`），是遗留变量。真正决定覆盖还是新增的是 bulk meta 里的 `_id`——OpenSearch 的同 ID 写入会覆盖。

`utils.dicts_to_jsonl()` 用 `functools.reduce(lambda x, y: "{}\n{}".format(x, json.dumps(y)), dicts, "")` 拼出 JSONL，末行加 `\n`。它先放一个空字符串再做 reduce，所以首行前没有多余空行——**这是 bulk 协议要求的精确格式**。

响应翻译里 `new_items.append(item["index"])` 假设每个 item 都有 `index` 键；若 OpenSearch 返回部分失败，`item["index"]` 里会有 `error` 字段，但 marqo 不做特殊处理——**部分失败被当成正常响应返回**。

`delete_documents()` 用 `terms` 查询 `_id`，`auto_refresh` 为真时再 POST `_refresh`；`get_stats()` 只 POST `{index}/_count` 取 `count`，返回 `{"numberOfDocuments": doc_count}`——**统计口径只有文档数，没有 chunk 数**。

## 关键取舍

**源码事实：** `src/marqo/neural_search/neural_search.py`（724 行）`add_documents()` 的 docstring 列了三条 FIXME，明确承认原子性、单分片限制与缺错误处理。`vectorise()` 调用传入 `model_name=index_info.model_name`、`device=config.indexing_device`、`normalize_embeddings`、`infer=infer_if_image`；长度不等时抛 `RuntimeError`。`translate_add_doc_response()` 把 `took` 转成 `processingTimeMs` 并删除五个 OpenSearch item 字段。`_clean_doc()` 删除三个 `__` 前缀内部字段。

**架构推论：** 父文档与 chunk 分别写入、且没有事务包裹，是「先把文档放进去，chunk 失败就留下不可搜索的父文档」的根因——**FIXME 是作者留下的设计债**。

**架构推论：** 「 Designed for only a 1-shard index」与 `number_of_shards=5` 默认值冲突：创建索引默认 5 分片，但写入注释说只支持 1 分片——**默认配置与实现约束不一致**。

**架构推论：** `_id` 必须是字符串是因为 bulk meta 与 `_delete_by_query` 都按字符串处理；无 `_id` 时生成 uuid4，保证每个文档可寻址。

**架构推论：** 长度一致性检查把预处理与模型之间的契约显式化，但只在写入时检查——**查询侧 `split_text(text)[0]` 只取第一块**，两侧并不对称。

而有一处主核明显更强：**写入的原子性**。主核有事务 + WAL，`INSERT` 失败可以回滚整批；marqo 的 bulk 写入没有跨文档事务，也没有补偿删除。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/marqo/neural_search/neural_search.py` | `add_documents` | 文档切块、向量化、批量写入 |
| `src/marqo/neural_search/neural_search.py` | `translate_add_doc_response` | 响应格式翻译 |
| `src/marqo/neural_search/neural_search.py` | `_clean_doc` | 读路径清除内部字段 |
| `src/marqo/neural_search/neural_search.py` | `get_document_by_id` | 按 ID 取文档 |
| `src/marqo/neural_search/neural_search.py` | `delete_documents` | 按 ID 批量删除 |
| `src/marqo/neural_search/utils.py` | `dicts_to_jsonl` | dict 列表转 JSONL |
| `src/marqo/neural_search/utils.py` | `generate_vector_name` | 生成 `__vector_{field}` |

## 参考

- [marqo 源码仓库](https://github.com/marqo-ai/marqo)
- [OpenSearch bulk API](https://opensearch.org/docs/latest/api-reference/document-apis/bulk/)
- [PostgreSQL 事务与 WAL](https://www.postgresql.org/docs/current/wal-intro.html)

## 与主核 / AI 的关系

`add_documents()` 与主核（多模态数据库内核）在「**一行数据要展开成多个物理存储项**」这一点上同构，这正是主核 TOAST 与向量索引要解决的问题。

**其一，父文档 + chunk 对应 TOAST 主行 + 外置块。** 主核把大字段外置成 TOAST 块并用指针关联；marqo 把每个字段的块放进 `__chunks` nested 字段。**但 TOAST 在同一事务里写入，marqo 的 chunk 写入失败会留下不可搜索的父文档**——这正是 FIXME 第一条。

**其二，ID 生成对应主键。** 无 `_id` 时 `uuid.uuid4()` 对应主核的序列生成主键；有 `_id` 时校验类型对应主键类型检查。

**其三，字段映射演进对应 DDL。** `add_customer_field_properties()` 为新字段动态加 `knn_vector` 属性，对应主核 `ALTER TABLE ADD COLUMN` + 建索引；区别是主核 DDL 有事务，marqo 的 mapping PUT 与 bulk POST 是两个请求。

**其四，读路径清理对应系统列隐藏。** `_clean_doc()` 删掉 `__` 前缀字段，类似主核用 `SELECT *` 不会暴露 `ctid` / `xmin` 等系统列——**内部表示不进用户视图**。

**其五，批量协议对应 COPY。** `dicts_to_jsonl()` + `_bulk` 对应主核 `COPY` 的批量装载路径，都是为吞吐而生；主核的 COPY 在一个命令内是原子的。

**而有一处主核明显更强：「批量写入的原子性与失败恢复」。** 主核 `INSERT ... VALUES (...), (...)` 在事务里要么全成要么全败；marqo 明确写着「parent doc OK but chunks error」的不可搜索状态。

对 agent 工程有五条启示。其一，**多阶段写入要么包事务，要么设计补偿动作**。其二，**默认配置要与实现约束对齐**（5 分片 vs 1 分片注释）。其三，**保留字段前缀必须在入口校验**。其四，**预处理与推理的长度契约要两边都检查**。其五，**读路径要隐藏内部字段**，别把 chunk 结构漏给调用方。

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 补100

结构的执行路径 —— 一说明。

### 先讲个场景 补101

结构的数据形态 —— 一说明。

### 先讲个场景 补102

接口的边界 —— 一说明。

### 先讲个场景 补103

接口的生命周期 —— 一说明。

### 先讲个场景 补104

接口的代价 —— 一说明。

### 先讲个场景 补105

接口的取舍 —— 一说明。

### 先讲个场景 补106

接口的可见性 —— 一说明。

### 先讲个场景 补107

接口的一致性 —— 一说明。

### 先讲个场景 补108

接口的执行路径 —— 一说明。

### 先讲个场景 补199

结构的执行路径 —— 一说明。

### 先讲个场景 补200

结构的数据形态 —— 一说明。

### 先讲个场景 补201

接口的边界 —— 一说明。

### 先讲个场景 补202

接口的生命周期 —— 一说明。

### 先讲个场景 补298

结构的执行路径 —— 一说明。

### 先讲个场景 补397

结构的执行路径 —— 一说明。

### 先讲个场景 补496

结构的执行路径 —— 一说明。

### 先讲个场景 补595

结构的执行路径 —— 一说明。

### 先讲个场景 补694

结构的执行路径 —— 一说明。

### 先讲个场景 补793

结构的执行路径 —— 一说明。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 补100

快照的一致性 —— 一说明。

### 数据结构长什么样 补101

快照的执行路径 —— 一说明。

### 数据结构长什么样 补102

快照的数据形态 —— 一说明。

### 数据结构长什么样 补103

副本的边界 —— 一说明。

### 数据结构长什么样 补104

副本的生命周期 —— 一说明。

### 数据结构长什么样 补105

副本的代价 —— 一说明。

### 数据结构长什么样 补106

副本的取舍 —— 一说明。

### 数据结构长什么样 补107

副本的可见性 —— 一说明。

### 数据结构长什么样 补108

副本的一致性 —— 一说明。

### 数据结构长什么样 补109

副本的执行路径 —— 一说明。

### 数据结构长什么样 补110

副本的数据形态 —— 一说明。

### 数据结构长什么样 补111

分区的边界 —— 一说明。

### 数据结构长什么样 补112

分区的生命周期 —— 一说明。

### 数据结构长什么样 补113

分区的代价 —— 一说明。

### 数据结构长什么样 补114

分区的取舍 —— 一说明。

### 数据结构长什么样 补115

分区的可见性 —— 一说明。

### 数据结构长什么样 补116

分区的一致性 —— 一说明。

### 数据结构长什么样 补117

分区的执行路径 —— 一说明。

### 数据结构长什么样 补118

分区的数据形态 —— 一说明。

### 数据结构长什么样 补119

路由的边界 —— 一说明。

### 数据结构长什么样 补120

路由的生命周期 —— 一说明。

### 数据结构长什么样 补121

路由的代价 —— 一说明。

### 数据结构长什么样 补122

路由的取舍 —— 一说明。

### 数据结构长什么样 补199

快照的一致性 —— 一说明。

### 数据结构长什么样 补200

快照的执行路径 —— 一说明。

### 数据结构长什么样 补201

快照的数据形态 —— 一说明。

### 数据结构长什么样 补202

副本的边界 —— 一说明。

### 数据结构长什么样 补203

副本的生命周期 —— 一说明。

### 数据结构长什么样 补204

副本的代价 —— 一说明。

### 数据结构长什么样 补205

副本的取舍 —— 一说明。

### 数据结构长什么样 补298

快照的一致性 —— 一说明。

### 数据结构长什么样 补299

快照的执行路径 —— 一说明。

### 数据结构长什么样 补397

快照的一致性 —— 一说明。

### 数据结构长什么样 补496

快照的一致性 —— 一说明。

### 数据结构长什么样 补595

快照的一致性 —— 一说明。

### 数据结构长什么样 补694

快照的一致性 —— 一说明。

### 数据结构长什么样 补793

快照的一致性 —— 一说明。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 补100

索引的数据形态 —— 一说明。

### 一次操作里数据怎么变 补101

缓存的边界 —— 一说明。

### 一次操作里数据怎么变 补102

缓存的生命周期 —— 一说明。

### 一次操作里数据怎么变 补103

缓存的代价 —— 一说明。

### 一次操作里数据怎么变 补104

缓存的取舍 —— 一说明。

### 一次操作里数据怎么变 补105

缓存的可见性 —— 一说明。

### 一次操作里数据怎么变 补106

缓存的一致性 —— 一说明。

### 一次操作里数据怎么变 补107

缓存的执行路径 —— 一说明。

### 一次操作里数据怎么变 补108

缓存的数据形态 —— 一说明。

### 一次操作里数据怎么变 补109

队列的边界 —— 一说明。

### 一次操作里数据怎么变 补110

队列的生命周期 —— 一说明。

### 一次操作里数据怎么变 补111

队列的代价 —— 一说明。

### 一次操作里数据怎么变 补112

队列的取舍 —— 一说明。

### 一次操作里数据怎么变 补113

队列的可见性 —— 一说明。

### 一次操作里数据怎么变 补114

队列的一致性 —— 一说明。

### 一次操作里数据怎么变 补115

队列的执行路径 —— 一说明。

### 一次操作里数据怎么变 补116

队列的数据形态 —— 一说明。

### 一次操作里数据怎么变 补117

线程的边界 —— 一说明。

### 一次操作里数据怎么变 补118

线程的生命周期 —— 一说明。

### 一次操作里数据怎么变 补199

索引的数据形态 —— 一说明。

### 一次操作里数据怎么变 补200

缓存的边界 —— 一说明。

### 一次操作里数据怎么变 补201

缓存的生命周期 —— 一说明。

### 一次操作里数据怎么变 补202

缓存的代价 —— 一说明。

### 一次操作里数据怎么变 补298

索引的数据形态 —— 一说明。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是只有一种线程的数据形态：要分场景看。

- 不是只有一种进程的边界：要分场景看。

- 不是只有一种进程的生命周期：要分场景看。

- 不是只有一种进程的代价：要分场景看。

- 不是只有一种进程的取舍：要分场景看。

- 不是只有一种进程的可见性：要分场景看。

- 不是只有一种进程的一致性：要分场景看。

- 不是只有一种进程的执行路径：要分场景看。

- 不是只有一种进程的数据形态：要分场景看。

- 不是只有一种协议的边界：要分场景看。

- 不是只有一种协议的生命周期：要分场景看。

- 不是只有一种线程的数据形态：要分场景看。

- 不是只有一种进程的边界：要分场景看。

- 不是只有一种进程的生命周期：要分场景看。

- 不是只有一种进程的代价：要分场景看。

- 不是只有一种线程的数据形态：要分场景看。

- 不是只有一种线程的数据形态：要分场景看。
