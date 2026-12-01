---
project: txtai
feature: rag-pipeline
title: RAG 检索增强生成
page_type: feature
schema_version: 1
refs:
  - path: src/python/txtai/pipeline/llm/rag.py
    symbols: [RAG, query, reference, apply, prompts]
---
## 一句话职责

`RAG` 管线把「检索到的上下文 + 问题」拼成提示词交给 LLM 生成答案，并负责从原始队列格式归一、上下文筛选（must/prohibited token、`minscore`、`mintokens`）、系统提示构造到三种输出格式（`default`/`flatten`/`reference`）与引用溯源的整条链路。

## 机制是什么

**类 docstring 把 RAG 的两端讲清楚**：`Extracts knowledge from content by joining a prompt, context data store and generative model together.` 数据存储可以是 embeddings 数据库或带文本的 similarity 管线，生成模型可以是提示词驱动的 LLM、抽取式问答模型或自定义管线。`__init__` 的注释进一步说明 `output` 的三种取值：`'default' returns (name, answer)`、`'flatten' returns answers`、`'reference' returns (name, answer, reference)`。

**构造函数里有五组调控旋钮**。上下文数量 `self.context = context if context else 3`；分数门槛 `self.minscore = minscore if minscore is not None else 0.0`；token 数门槛 `self.mintokens = mintokens if mintokens is not None else 0.0`；模板 `self.template = template if template else "{question} {context}"`，注释明确 `it must have a parameter for {question} and {context}`；分隔符 `self.separator = separator`（默认空格）。还有一个容易忽略的推理开关：`self.tokenizer = tokenizer if tokenizer else Tokenizer() if hasattr(self.similarity, "scoring") and self.similarity.isweighted() else None`——**只有底层带词权重评分时才启用 tokenizer**，否则保留原文，避免对纯稠密检索做无意义切词。

**`load()` 自动判定生成后端**：先 `task = GenerationFactory.method(path, task)`，若返回 `"transformers"` 则 `task = Models.task(path, **kwargs)` 进一步用模型元数据判定；`question-answering` 任务返回 `Questions(path, quantize, gpu, model, **kwargs)`，否则返回 `LLM(path=..., quantize=..., gpu=..., model=..., task=..., **kwargs)`。`GenerationFactory.method()` 的判定顺序是 LiteLLM → LiteRT → LlamaCpp → OpenAI → OpenCode → 兜底 transformers。若传入的 `path` 本身不是字符串（已经是管线实例），`load()` 直接 `return path`——这让用户可以把任意自定义 callable 塞进来。

**`query()` 支持两类查询谓词**：token 以 `+` 开头表示必须出现（`must = [token[1:] for token in query.split() if token.startswith("+") and len(token) > 1]`），以 `-` 开头表示禁止出现（`mnot`）。注释把准入条件写得很直白 `# Add result if: - all required tokens are present... - all prohibited tokens are not present... - score is above minimum score required - number of tokens is above minimum number of tokens required`。代码里是 `(not must or all(token.lower() in text.lower() for token in must)) and (not mnot or all(token.lower() not in text.lower() for token in mnot))`，再 `if score >= self.minscore and len(tokens[x]) >= self.mintokens: matches.append(segment[x] + (score,))`。

**`score()` 有三条检索路径**：若传入 `texts`（外部文本列表），对每个文本 `self.tokenize(text)`，有 token 才 `segments.append((x, text))`、`tokenlist.append(tokens)`；若 `self.similarity` 是 `Similarity` 实例则 `scores = self.similarity(queries, [t for _, t in segments])`；若带 texts 但底层是 embeddings 则 `scores = self.similarity.batchsimilarity([self.tokenize(x) for x in queries], tokenlist)`；若没有 texts 则走 `scores, segments, tokenlist = self.batchsearch(queries)`。`batchsearch()` 里 `batchsearch = self.similarity if callable(self.similarity) else self.similarity.batchsearch`，注释 `# Assume embeddings content is enabled and results are dictionaries`，把每个结果拆成 `(result["id"], result["score"])`、`(result["id"], result["text"])` 与 token 列表。

## 怎么实现的

**`__call__(queue, texts=None, **kwargs)` 先把多种输入形态归一成 `(name, query, question, snippet)` 四元组**：非 list 输入包成 list；若首项是 dict 则 `queue = [tuple(row.get(x) for x in ["name", "query", "question", "snippet"]) for row in queue]`；若首项是 str 则 `queue = [(None, row, row, None) for row in queue]`。原始输入保存在 `inputs = queue`，最后 `apply()` 会用它决定输出形态（tuple/dict/str）。

**上下文排序有一个「有无 texts」的分支**：`topn = sorted(results[x], key=lambda y: y[2], reverse=True)[: self.context]` 先按分数取 topN；然后 `context = self.separator.join(text for _, text, _ in (sorted(topn, key=lambda y: y[0]) if texts else topn))`——若文本是外部传入的，按原始索引 `y[0]` 排序以保留用户给定顺序；若是 embeddings 检索结果，则保留分数排序。这是「证据顺序语义」的关键区别。

**`answers(questions, contexts, **kwargs)` 分流两种模型**：若 `isinstance(self.model, Questions)` 则 `self.model(questions, contexts)`（抽取式直接问答）；否则 `self.model(self.prompts(questions, contexts), **kwargs)`。`prompts()` 对每个上下文 `prompt = self.template.format(question=questions[x], context=context)`；若设了 `system`，则改为消息列表 `[{"role": "system", "content": self.system.format(...)}, {"role": "user", "content": prompt}]`——系统提示与用户提示都支持 `{question}`/`{context}` 插值。

**`apply()` 是输出形态的总控**，docstring 逐条列出规则：`each answer row matches input format (tuple or dict)`、`if output format is 'flatten' then this method flattens to a list of answers`、`if output format is 'reference' then a list of (name, answer, reference) is returned`。流程是先 `answers = self.snippets(names, answers, topns, snippets)`；`flatten` 时 `answers = [answer for _, answer in answers]`；`reference` 时 `answers = self.reference(queries, answers, topns)`；再根据 `first = inputs[0] if inputs and isinstance(inputs, list) else inputs` 判定：若 `isinstance(first, (dict, str))`，dict 输入且含 `name` 时字段为 `["name", "answer", "reference"]`，否则 `[None, "answer", "reference"]`，用 `{fields[x]: column for x, column in enumerate(row) if fields[x]}` 生成 dict 并跳过 `None` 字段。最后 `return answers[0] if answers and isinstance(inputs, (tuple, dict, str)) else answers`——单输入自动拆包。

**`snippets()` 是「答案定位回原文」**：当 `answer and snippets[x]` 时，遍历 `topns[x]` 的 `(_, text, _)`，`if answer in text: answer = text; break`——把生成的短答案替换成包含它的完整上下文片段。

**`reference()` 是引用溯源的核心**，docstring 原文 `Reference each answer with the best matching context element id.`。它先 `terms = self.terms(queries)`，`terms()` 在底层有 `batchterms` 时用它把查询压成关键词（`return self.similarity.batchterms(queries) if hasattr(self.similarity, "batchterms") else queries`）；然后对每个答案 `query = f"{terms[x]} {answers[x][1]}"`（关键词 + 答案文本），`scores, _, _ = self.score([query], [text for _, text, _ in topn])`，取 `index = scores[0][0][0]`，`reference = topn[index][0]`。也就是说**引用不是简单地取最高分上下文，而是用「查询关键词 + 生成答案」重新在候选上下文里打分，选最匹配的那条 id**——这一步把「答案说了什么」与「证据在哪」对齐。

## 关键取舍

**源码事实：** `src/python/txtai/pipeline/llm/rag.py`（478 行）中 `RAG` 的 docstring 原文为 `Extracts knowledge from content by joining a prompt, context data store and generative model together.`；构造函数默认值 `self.context = context if context else 3`、`self.minscore = minscore if minscore is not None else 0.0`、`self.mintokens = mintokens if mintokens is not None else 0.0`、`self.template = template if template else "{question} {context}"`；`query()` 的准入条件为 `if score >= self.minscore and len(tokens[x]) >= self.mintokens`；`prompts()` 中系统提示构造成 `[{"role": "system", ...}, {"role": "user", ...}]`；`reference()` 的 docstring 为 `Reference each answer with the best matching context element id.`，核心语句是 `query = f"{terms[x]} {answers[x][1]}"` 与 `index = scores[0][0][0]`、`reference = topn[index][0]`。

**架构推论：** 「输入形态归一到四元组再按原形态输出」让同一套 RAG 逻辑同时服务字符串列表、dict 队列与四元组队列；代价是 `apply()` 里的形态判定逻辑较长，且 `fields[x]` 为 `None` 时用 dict comprehension 过滤，属于隐式的列丢弃。

**架构推论：** 「必须/禁止 token 用 `+`/`-` 前缀」把布尔查询能力塞进普通查询字符串，零额外参数；但它是纯字符串包含检查（`token.lower() in text.lower()`），不是词边界匹配，`"+cat"` 会命中 `"concatenate"`。

**架构推论：** 「证据排序随 texts 来源切换」体现了对「用户给定顺序」与「相关性顺序」的区分——外部 texts 保序、检索结果分数降序；这比一律按分数排序更尊重调用方意图。

**架构推论：** 「引用用答案文本重新打分」比取 top1 上下文更准确，因为它对准了「答案实际依据哪条证据」；但它假设答案文本与证据有词汇重叠，对高度抽象或幻觉答案会退化为随便指一条。

**而有一处主核明显更强：** 主核 `engine/db/` 的全文模态把「相关性排序不进 SQL 谓词」做成架构判决，`db_ft_search` 返回 `(doc_id, score)` 并明确 tombstone 文档不进结果，且有 `db_ft_page_reads` 可观测；RAG 的 `reference()` 只是 Python 侧一次 `self.score()` 重排，没有事务可见性保证（引用到的文档可能已被删除），也没有「这条引用依据哪个索引、多少候选、多少 token」的执行视图。agent 需要可信引用时，主核的 MVCC + tombstone 语义明显更硬。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/python/txtai/pipeline/llm/rag.py` | `RAG` | RAG 管线（478 行） |
| `src/python/txtai/pipeline/llm/rag.py` | `query` | must/mnot 过滤与分数/token 门槛 |
| `src/python/txtai/pipeline/llm/rag.py` | `prompts` / `apply` | 提示构造与三种输出格式 |
| `src/python/txtai/pipeline/llm/rag.py` | `reference` | 用答案文本重打分定位引用 |

## 参考

- [txtai 源码仓库](https://github.com/neuml/txtai)
- [原始 RAG 论文（arXiv:2005.11401）](https://arxiv.org/abs/2005.11401)
- [txtai RAG 文档](https://docs.txtai.io/latest/pipelines#rag)

## 与主核 / AI 的关系

txtai 的 RAG 是「检索与生成之间的胶水层」，主核 `engine/db/` 则提供被胶水调用的检索底座。主核把向量检索（`db_vec_knn`/`db_vec_knn_filtered`）、全文 BM25（`db_ft_search`）、图遍历（`db_graph_walk`）、SQL 过滤（`lexer.c`/`parser.c`）做成明确的模态边界，并用 WAL、MVCC、buffer pool 页帧保证一致性；RAG 通过 `Search` 对象拿到候选后，在 Python 侧完成 `+/-` 过滤、token 门槛、提示构造与引用重排。

**逐项对照：** `query()` 的 `+`/`-` token 过滤对应主核 SQL 的 `WHERE` 谓词，但主核有类型系统与索引下推（`ft_am.c`），txtai 是事后字符串过滤；`reference()` 的重打分对应主核 `db_ft_search` 的 `(doc_id, score)` 返回，但主核的分数来自落盘索引且对 tombstone 敏感；`snippets()` 的原文替换对应主核 TOAST/大字段溢出读取的场景；`prompts()` 无对等物——LLM 提示属于应用层而非数据库内核。`EXPLAIN ANALYZE` 在主核能回答「这次检索用了哪个索引、读了多少页」，RAG 侧没有任何等价输出。

对 agent 工程最直接的五条启示。其一，**输入输出形态归一要对称**——进来是什么形状，出去就还什么形状，减少调用方适配；其二，**查询谓词要选好语义层级**（字符串前缀 vs 结构化 WHERE），并明确其边界（子串匹配不是词匹配）；其三，**证据顺序要区分「用户给定」与「相关性排序」**；其四，**引用不能偷懒取 top1**，要用生成答案重新对齐证据；其五，**引用必须可追溯且受可见性约束**——agent 系统应像主核那样保证引用到的文档未被删除、引用路径可解释，否则「带引用的幻觉」比无引用更危险。
