---
project: flashrag
feature: retriever
page_type: feature
schema_version: 1
title: 检索器家族
refs:
  - path: ./flashrag/retriever/retriever.py
    symbols: [BaseRetriever, BaseTextRetriever, BM25Retriever, DenseRetriever, MultiModalRetriever]
---
## 一句话职责

`retriever.py`（1109 行）把 BM25、稠密向量、多模态向量、稀疏检索、Web 搜索与多检索器路由统一到 `_search` / `_batch_search` 两个方法名下，并用 `cache_manager`、`rerank_manager` 两个装饰器把"缓存命中"与"重排"横切在调用链上；上层流水线只看到 `retriever.batch_search(questions, return_score=True)`，完全不必知道背后是 Lucene、faiss、bm25s、Seismic 还是 HTTP API。这一层的边界非常明确：它负责"从语料里找出文档并附上分数"，不负责精炼（那是 refiner）、不负责生成（那是 generator）。文件顶部的两行环境设置已经透露了它的工程气质：`os.environ["TOKENIZERS_PARALLELISM"] = "false"` 与 `if get_device() == "cpu": faiss.omp_set_num_threads(1)`——前者规避分词器并行警告，后者在纯 CPU 机器上把 faiss 的 OpenMP 线程数压到 1，避免小批量检索时线程争抢反而变慢。这些细节不是算法，却决定了研究实验能否稳定复现。

文件里实际有六个实现类，超出manifest 列出的五个：`BM25Retriever`（pyserini / bm25s 双后端）、`DenseRetriever`（faiss + 稠密编码器）、`MultiModalRetriever`（文本/图像双索引）、`SparseRetriever`（SPLADE + Seismic）、`SerperRetriever`（Google Serper Web API）与 `MultiRetrieverRouter`（多检索器并发路由）。它们共同遵守的契约只有两点：构造接受 `config`，`_search` / `_batch_search` 返回"文档字典列表"或"(文档列表, 分数列表)"二元组。文档字典至少含 `contents`，可选 `id` / `title` / `text` / `url`。这一极简契约让上层可以把任何后端当成同一个东西调用，也让 `MultiRetrieverRouter.add_source()` 能在结果上追加 `source` / `corpus_path` / `is_multimodal` 而不破坏下游。职责之外的事情这一层一概不做：它不判断该不该检索（那是 judger 与流水线的事）、不压缩文档（那是 refiner）、不拼提示（那是 PromptTemplate）、不算指标（那是 evaluator）。缓存与重排虽然由本文件的装饰器实现，但逻辑上属于横切关注点——它们被 `BaseTextRetriever` 统一套在 `search` / `batch_search` 上，因此 `SparseRetriever` 与 `SerperRetriever`（继承 `BaseRetriever` 而非 `BaseTextRetriever`）并不自动享有这两个能力。这个继承差异是真实的：稀疏检索和 Web 检索走的是各自的 `search` / `batch_search`，不经过缓存与重排装饰器，调用方若假设"所有检索器都有缓存"会踩坑。

## 机制是什么

检索器家族的核心机制是**"薄基类 + 厚装饰器 + 多态实现"**。

`BaseRetriever` 只做三件事：`update_config()` 分派到 `update_base_setting()` 与 `update_additional_setting()`；`_save_cache()` 把缓存序列化到磁盘；`search()` / `batch_search()` 直接转发到下划线版本。基类从不实现检索算法，`_search` 与 `_batch_search` 都是 `pass`，docstring 只约定返回结构：「list: contains information related to the document, including: contents: used for building index; title: (if provided); text: (if provided)」。`update_base_setting()` 读取 `retrieval_method`、`retrieval_topk`、`index_path`、`corpus_path`，以及三个缓存开关 `save_retrieval_cache` / `use_retrieval_cache` / `retrieval_cache_path`；若 `use_reranker` 为真就调用 `get_reranker(self._config)` 创建重排器，否则设为 `None`。保存缓存时 `cache_save_path = os.path.join(save_dir, "retrieval_cache.json")`；使用缓存时先 `assert self.cache_path is not None`，再 `json.load(f)`。`silent_retrieval` 用 `self._config["silent_retrieval"] if "silent_retrieval" in self._config else False` 兜底，控制进度条是否显示。

`BaseTextRetriever` 是机制的关键转折：它给 `search` 和 `batch_search` 同时套上 `@cache_manager` 与 `@rerank_manager`，另外提供 `_batch_search_with_rerank`、`_search_with_rerank` 只套 `@rerank_manager`。这个"带 rerank 的无缓存版本"正是 `cache_manager` 在缓存未命中时调用的入口——装饰器用它来避免"缓存未命中 → 调 search → 又进缓存装饰器"的递归。

`cache_manager` 的 docstring 原文是「Decorator used for retrieving document cache. With the decorator, The retriever can store each retrieved document as a file and reuse it.」。它的 wrapper 接受 `(self, query=None, num=None, return_score=False)`，`num` 为空时用 `self.topk`。走缓存时把单字符串查询包成列表；命中的条目若 `len(cache_res) < num` 会 `warnings.warn("The number of cached retrieval results is less than topk ({num})")` 然后截断；分数从每个 `item["score"]` 取出，与文档分开存进 `(cache_res, doc_scores)`。未命中的查询攒进 `no_cache_query`，一次性调 `self._batch_search_with_rerank(no_cache_query, num, True)`，再按索引回填；`if "batch" not in func.__name__` 时把单个结果解包。保存路径则把合并后的 `item["score"] = score` 写回 `self.cache[new_query]`。`rerank_manager` 更短：先让被装饰函数以 `return_score=True` 返回，若 `use_reranker` 则调 `self.reranker.rerank(query, results)`，同样按函数名是否含 `"batch"` 决定是否解包。

四个主要实现构成"同一接口、不同后端"：`BM25Retriever` 的 docstring 是「BM25 retriever based on pre-built pyserini index」（虽然它现在也支持 bm25s），`DenseRetriever` 是「Dense retriever based on pre-built faiss index」，`MultiModalRetriever` 是「Multi-modal retriever based on pre-built faiss index」，`SparseRetriever` 是「Sparse embedding retriever supporting only SPLADE with Seismic backend for now」。

## 怎么实现的

`BM25Retriever.load_model_corpus()` 按 `backend` 分两支。pyserini 分支注释写着「Warning: the method based on pyserini will be deprecated」，用 `LuceneSearcher(self.index_path)`，然后 `_check_contain_doc()` 执行 `self.searcher.doc(0).raw() is not None` 判断索引里是否带原文；不带原文时再从 `corpus_path` 加载语料，`max_process_num = 8`。bm25s 分支用 `bm25s.BM25.load(self.index_path, mmap=True, load_corpus=False)` 以内存映射加载索引，并用 `judge_zh(self.corpus[0]["contents"])` 判断中文：中文用 `bm25s.tokenization.Tokenizer(stopwords="zh")` 并从索引目录 `load_stopwords` / `load_vocab`，英文用 `Stemmer.Stemmer("english")` 加 `stopwords="en"`；最后把语料挂回 `searcher.corpus` 并设 `searcher.backend = "numba"`。`_search` 里 pyserini 分支会对中文查询 `set_language("zh")`，命中数不足 `num` 时 `warnings.warn("Not enough documents retrieved!")`；`contain_doc` 为真时从 `searcher.doc(hit.docid).raw()` 解析 JSON，把第一行当 `title`、其余当 `text`，否则 `load_docs(self.corpus, ...)` 从外部语料取。

`DenseRetriever` 的构造是 `load_corpus` → `load_index` → `load_model` 三步。`load_index()` 在索引路径为空或不存在时 `raise Warning(f"Index file {self.index_path} does not exist!")`；读取后若 `use_faiss_gpu` 为真，构造 `faiss.GpuMultipleClonerOptions()`，设 `co.useFloat16 = True`、`co.shard = True`，用 `faiss.index_cpu_to_all_gpus` 分片到所有卡。`load_model()` 按 `use_sentence_transformer` 选 `STEncoder` 或 `Encoder`，后者会先调用 `_check_pooling_method()`：它尝试读 `os.path.join(model_path, "1_Pooling/config.json")`，遍历以 `pooling_mode` 开头且值为 `True` 的键，把 `mean_tokens` 映射成 `mean`、`cls_token` 映射成 `cls`，其他值 `warnings.warn(... "is not implemented." ...)` 后退化成 `mean`；若检测到的池化与配置不一致，再警告「Pooling method in model config file is ..., but the input is .... Please check carefully.」。`_search` / `_batch_search` 的核心只有几行：`query_emb = self.encoder.encode(...)` → `scores, idxs = self.index.search(query_emb, k=num)` → `valid = idxs[0] >= 0` 过滤 faiss 的 -1 哨兵 → `load_docs(self.corpus, idxs[0][valid])`，批量版对每一行都做同样的过滤。

`MultiModalRetriever` 用 `config["multimodal_index_path_dict"]` 维护 `{"text": path, "image": path}` 两个索引，`index_dict` 初始为 `{"text": None, "image": None}`，只在路径非 `None` 时 `faiss.read_index`。`_judge_input_modal()` 判断输入模态：非字符串直接判 `"image"`，字符串若 `startswith("http")` 或 `.jpg`/`.png` 结尾也判图片，否则文本。`_search(query, target_modal="text", num=None, return_score=False)` 先用 `ClipEncoder` 编码查询再搜**目标模态**的索引——因此支持以图搜文、以文搜图；图片查询若本地路径存在则 `Image.open(query)`，否则 `requests.get(query, stream=True).raw` 下载。批量版对每个 batch 调 `index_dict[target_modal].search(batch_emb, k=num)`，逐行 `row[row >= 0]` 过滤无效 id。

`MultiRetrieverRouter` 是文件后半段（575–942 行）的"路由器"，负责多检索器融合。`load_all_retriever()` 用 `all_corpus_dict` 按 `corpus_path` 复用语料对象，注释写明「use the same corpus for efficient memory usage」；每个子检索器按 bm25 / clip / 其他分派。`add_source()` 给每个结果打上 `source`、`corpus_path`、`is_multimodal` 三个字段，这是后续 RRF 去重与路由的依据。`_search_or_batch_search()` 用 `ThreadPoolExecutor(max_workers=4)` 并发调用所有子检索器，`as_completed` 收集结果，单个检索器异常只 `print(f"Error processing retriever ...")` 而不中断整体；随后 `reorder()` 把"按检索器分组"的批量结果重排成"按 query 分组"——docstring 给了具体例子：`[[bm25-q1-d1, bm25-q1-d2],[bm25-q2-d1,...],[e5-q1-d1,...],[e5-q2-d1,...]]` 变成 `[[bm25-q1-d1, bm25-q1-d2, e5-q1-d1, e5-q1-d2], [bm25-q2-d1, ...]]`，实现是 `sum([result_list[q_idx + r_idx * query_num] for r_idx in range(retriever_num)], [])`。

`post_process_result()` 实现三种融合：`concat` 用 `exist_id = set()` 保序去重，源码注释详细解释了为什么不边遍历边 `remove`——「in-place ``remove`` shifts later elements left while the enumerate counter keeps advancing, which skips adjacent duplicates and leaves residual duplicate doc ids. Removing scores by value (``score_list.remove(idx)``) could also drop the wrong score.」；`rrf` 在检测到多语料时警告「Using multiple corpus may lead to conflicts in DOC IDs」，然后 `rrf_merge(..., k=60)` 按 `score_dict[doc_id] += 1 / (k + rank)` 累加倒数排名分数；`rerank` 会把多模态结果的 `contents` 换成 `text` 再交给统一重排器。`search()` / `batch_search()` 还会根据 `judge_image(query)` 过滤可用检索器，并在全图片或图文混合时把 `rerank` 降级为 `concat` 并警告。

## 关键取舍

**源码事实：** `flashrag/retriever/retriever.py`（1109 行）顶部设 `os.environ["TOKENIZERS_PARALLELISM"] = "false"`，`if get_device() == "cpu": faiss.omp_set_num_threads(1)`；`cache_manager`（23–96 行）docstring「Decorator used for retrieving document cache. With the decorator, The retriever can store each retrieved document as a file and reuse it.」，缓存命中不足时警告「The number of cached retrieval results is less than topk」，未命中走 `_batch_search_with_rerank`；`rerank_manager`（99–117 行）在 `use_reranker` 时调 `reranker.rerank`；`BaseRetriever`（120–200 行）的 `update_base_setting` 读 `retrieval_topk`/`index_path`/`corpus_path`/三个缓存开关，`_save_cache` 用 `custom_serializer` 处理 `np.float32`；`BaseTextRetriever`（203–225 行）用 `@cache_manager @rerank_manager` 组合；`BM25Retriever` docstring「BM25 retriever based on pre-built pyserini index」，`load_model_corpus` 注释「Warning: the method based on pyserini will be deprecated」；`DenseRetriever.load_index()`（370–378 行）`raise Warning(...)`、`GpuMultipleClonerOptions` 设 `useFloat16=True`、`shard=True`；`_check_pooling_method()`（413–435 行）读 `1_Pooling/config.json`，`mean_tokens→mean`、`cls_token→cls`；`MultiModalRetriever._judge_input_modal`（499–506 行）按 `http`/`.jpg`/`.png` 判图；`MultiRetrieverRouter`（575 行起）`max_workers=4` 并发、`reorder()` docstring 给出批结果重排例子、`concat` 保序去重注释解释为何不用 in-place remove、`rrf_merge` 用 `score += 1/(k+rank)` 且 `k=60`，全图片或混合时把 `rerank` 降级为 `concat` 并警告。文件末尾还有 `SparseRetriever`（SPLADE + Seismic，`scores = torch.log1p(torch.relu(logits)) * attention_mask`）与 `SerperRetriever`（Google Serper API，`time.sleep(0.1)` 防限流）。

**架构推论：** "装饰器横切缓存与重排"让四种检索后端共享同一套缓存/重排协议，是文件最漂亮的设计；但 `"batch" in func.__name__` 这种按函数名判断解包形态的做法很脆弱，重命名方法就会静默改变行为。

**架构推论：** "缓存未命中走批量补齐"把单查询与批查询的语义统一到批接口，避免递归；代价是单查询未命中时也会走 batch 逻辑，补齐结果按 `new_query_list[idx] == no_cache_query[no_cache_idx]` 断言对齐，顺序假设很强。

**架构推论：** "多检索器融合"用线程池并发 + 结果打源标记 + 三种 merge 策略，是 RRF 这类论文算法的工程化落地；但 `ThreadPoolExecutor` 里 `except Exception: print(...)` 吞掉单检索器错误，整体返回残缺结果而不报错。

**架构推论：** "faiss -1 哨兵过滤"在单条和批量里分别写了一遍 `idxs >= 0` / `row[row >= 0]`，说明索引空槽是真实存在的情况；漏掉过滤就会 `load_docs` 取到越界文档。

**而有一处主核明显更强：**「索引状态与选择路径可查询」。 PostgreSQL 有 `pg_index.indisvalid` / `indisready` / `indislive` 标记索引构建状态，`pg_stat_user_indexes.idx_scan` 记录索引被用了多少次，`EXPLAIN ANALYZE` 能展示实际走了哪个索引；FlashRAG 的 faiss 索引只有一个文件路径，`load_index()` 失败时 `raise Warning` 却不记录索引类型、向量维度、文档数，多检索器融合也没有"每个子检索器贡献了多少最终结果"的统计——主核在可观测性上明显更强。

对 agent 工程最直接的五条启示。其一，**用装饰器横切缓存与重排**，别让每个后端重复实现。其二，**缓存未命中走统一批量补齐**，单条与批量要能互相降级。其三，**多源结果要打来源标记**，融合与去重才有依据。其四，**过滤索引空槽哨兵**，faiss 的 -1 与 PG 的无效 TID 一样必须显式处理。其五，**索引与贡献度要可统计**，agent 检索时才能回答"为什么召回这篇文档"。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `./flashrag/retriever/retriever.py` | `BaseRetriever` | 检索器基类（配置更新、缓存序列化、接口转发） |
| `./flashrag/retriever/retriever.py` | `BaseTextRetriever` | 用 `@cache_manager` + `@rerank_manager` 装饰 search/batch_search |
| `./flashrag/retriever/retriever.py` | `cache_manager` / `rerank_manager` | 横切缓存命中补齐与重排 |
| `./flashrag/retriever/retriever.py` | `BM25Retriever` | pyserini/bm25s 两后端，中文分词与英文词干化 |
| `./flashrag/retriever/retriever.py` | `DenseRetriever` | faiss 索引 + `Encoder`/`STEncoder`，池化一致性检查 |
| `./flashrag/retriever/retriever.py` | `MultiModalRetriever` | 文本/图像双索引，`_judge_input_modal` 路由 |
| `./flashrag/retriever/retriever.py` | `MultiRetrieverRouter` | 多检索器并发、concat/rrf/rerank 融合 |

## 参考

- [FlashRAG 源码仓库](https://github.com/RUC-NLPIR/FlashRAG)
- [FlashRAG 检索器源码](https://github.com/RUC-NLPIR/FlashRAG/blob/main/flashrag/retriever/retriever.py)
- [Faiss 索引文档](https://github.com/facebookresearch/faiss/wiki)
- [Reciprocal Rank Fusion 论文](https://plg.uwaterloo.ca/~gvcormac/cormacksigir09-rrf.pdf)

## 与主核 / AI 的关系

检索器家族回答的是"如何把查询变成一组带分数的文档"。主核（`engine/db/`）的向量索引、全文检索与缓冲池在同样的问题上有更完整的状态管理与可观测性——对照能看出"算法可用"与"系统可运维"的差距。

**其一，`cache_manager` 对应 PG 的 buffer pool 与查询缓存。** 它以查询字符串为键把结果缓存成 JSON，与 buffer pool 以页号为键缓存磁盘页同构。PG 有 `pg_buffercache` 视图可查命中率、脏页与 pin 数；FlashRAG 的缓存只是一个字典，`len(cache_res) < topk` 时仅 `warnings.warn`，没有任何命中率统计或淘汰策略。

**其二，`rerank_manager` 对应 PG 的 planner 重排序。** 首轮检索相当于粗粒度扫描，重排相当于对候选集做精代价计算。PG 用 `EXPLAIN ANALYZE` 展示估算与实测行数差异；FlashRAG 的重排只返回排序后的文档与分数，无法回答"重排改变多少名次"。

**其三，`MultiRetrieverRouter` 的 RRF 融合对应 PG 的 BitmapAnd / BitmapOr。** 多个索引各自返回候选、再按规则合并，与 PG 把多个 bitmap 索引扫描结果按 `1/(k+rank)` 类似的集合逻辑合并同构。PG 会把每个索引的贡献显示在执行计划里；FlashRAG 的 `add_source` 虽然打了来源标记，却没有汇总统计。

**其四，faiss -1 哨兵过滤对应 PG 的无效 TID 与 MVCC 可见性。** `idxs >= 0` 与 `row[row >= 0]` 过滤空槽，与 PG 扫描时跳过不可见元组同构——都是"索引返回了候选，但还要过滤才能用"。PG 用 MVCC 快照统一判定可见性，FlashRAG 在每个实现里各写一遍过滤。

**其五，索引路径与池化检查对应 PG 的 catalog 与 `pg_index`。** `_check_pooling_method()` 读 `1_Pooling/config.json` 校验池化一致性，与 PG 用 `pg_index.indisvalid` 判断索引是否可用同构；但 PG 的状态是结构化、可查询、可刷新的，FlashRAG 的检查只在构造时 `warnings.warn` 一次。

对 agent 工程最直接的价值有五条。其一，**缓存与重排用装饰器横切**，后端实现保持纯粹。其二，**多源结果打来源标记**，融合与去重才有依据。其三，**索引空槽必须过滤**，别把 -1 当文档 id。其四，**缓存命中率与重排影响要可观测**，agent 检索才能自我诊断。其五，**多检索器并发要隔离单源失败**，一个后端挂掉不应拖垮整体。
