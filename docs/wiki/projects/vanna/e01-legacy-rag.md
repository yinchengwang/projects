---
project: vanna
feature: legacy-rag
title: VannaBase 的 RAG 流水线
page_type: feature
schema_version: 1
refs:
  - path: src/vanna/legacy/base/base.py
    symbols: [VannaBase, ask, train, generate_sql, get_sql_prompt]
  - path: src/vanna/legacy/local.py
    symbols: [LocalContext_OpenAI, ChromaDB_VectorStore, OpenAI_Chat]
---
## 一句话职责

用向量检索把「相似问题-SQL、相关 DDL、相关文档」取回并拼成提示词，让 LLM 只基于这些上下文生成可执行 SQL——这是 vanna 成名的经典 RAG 流程。

## 机制是什么

legacy 的核心是抽象基类 `VannaBase(ABC)`。模块 docstring 用一张命名表说明方法约定：`vn.get_` 取数据、`vn.add_` 加入检索层、`vn.generate_` 用 AI 生成、`vn.run_` 执行 SQL、`vn.remove_` 从检索层删除、`vn.connect_` 连数据库。并用 Mermaid 图画出三块职责：`VannaBase` 提供 `ask` / `train`；`OpenAI_Chat` 提供 `get_sql_prompt` / `submit_prompt` / `generate_question` / `generate_plotly_code`；`ChromaDB_VectorStore` 提供 `generate_embedding` / `add_question_sql` / `add_ddl` / `add_documentation` / `get_similar_question_sql` / `get_related_ddl` / `get_related_documentation`。`legacy/local.py` 的 `LocalContext_OpenAI(ChromaDB_VectorStore, OpenAI_Chat)` 用多重继承把两者拼起来。

`generate_sql` 是 RAG 检索的标准五步：依次 `get_similar_question_sql(question)`、`get_related_ddl(question)`、`get_related_documentation(question)`，把三类上下文交给 `get_sql_prompt(initial_prompt, question, question_sql_list, ddl_list, doc_list)`，最后 `submit_prompt(prompt)` 得到 LLM 响应并 `extract_sql`。

`train` 是统一写入口：有 documentation 就 `add_documentation`；有 sql（无 question 时先 `generate_question(sql)` 反推问题）就 `add_question_sql`；有 ddl 就 `add_ddl`；还可传 `TrainingPlan`，按其 `_plan` 中每项的 `item_type`（`ITEM_TYPE_DDL` / `ITEM_TYPE_IS` / `ITEM_TYPE_SQL`）分派到三个 add 方法。无参数调用时则尝试从数据库 information_schema 生成训练计划——把元数据变成可训练的知识。

`ask` 是端到端编排：`generate_sql` → 打印 SQL → 若 `run_sql_is_set` 为 False 就提示先连数据库 → `df = self.run_sql(sql)` → 若 `len(df) > 0 and auto_train` 就 `add_question_sql(question, sql)`（**成功执行的问题自动成为训练样本**）→ 若 `visualize` 则 `generate_plotly_code(question, sql, df_metadata=f"Running df.dtypes gives:\n {df.dtypes}")` 再 `get_plotly_figure(plotly_code, df)` → 返回 `(sql, df, fig)` 三元组。可视化失败会 `traceback.print_exc()` 并降级返回 `(sql, df, None)`。

## 怎么实现的

`get_sql_prompt` 的拼装顺序是：`initial_prompt = config.get("initial_prompt")` 或默认「You are a {dialect} expert... ONLY be based on the given context」；然后 `add_ddl_to_prompt`（追加「===Tables」段）、若 `static_documentation` 非空则 `doc_list.append(...)`、`add_documentation_to_prompt`（「===Additional Context」段）；再追加六条 Response Guidelines，其中第 2 条要求上下文不足但缺具体字符串时生成带 `intermediate_sql` 注释的中间查询，第 5 条要求「If the question has been asked and answered before, please repeat the answer exactly as it was given before」；最后把样例按 user_message(question) + assistant_message(sql) 成对追加，末尾放当前 question。

**token 预算控制**是 `str_to_approx_token_count(string) -> len(string) / 4`（一个粗略的 4 字符/token 估算）。`add_ddl_to_prompt` / `add_documentation_to_prompt` / `add_sql_to_prompt` 三个方法都在循环里判断 `当前累计 token + 本条 token < max_tokens` 才追加，默认 `max_tokens=14000`；超预算的条目被静默跳过——**先到先得，不排序不淘汰**。

`generate_sql` 还有一个「中间 SQL」分支：若 LLM 响应含 `intermediate_sql` 且 `allow_llm_to_see_data=False`，直接返回一段拒绝说明；若允许，则 `extract_sql` 抽出中间 SQL、`run_sql` 执行、把 `df.to_markdown()` 作为额外文档追加到第二轮 `get_sql_prompt`，再 `submit_prompt` 得到最终 SQL。这是 legacy 版的「让模型先看数据再定稿」两阶段机制。

`LocalContext_OpenAI` 的 `ChromaDB_VectorStore` 与 `OpenAI_Chat` 都从 config 取 API key 与 collection，模块只有 8 行——**把 RAG 拼装成一个类，用户 `vn = LocalContext_OpenAI(config)` 即可用**。

## 关键取舍

**源码事实：** `src/vanna/legacy/base/base.py`（2125 行）docstring 的命名表定义 `vn.get_` / `vn.add_` / `vn.generate_` / `vn.run_` / `vn.remove_` / `vn.connect_` 六类方法；`generate_sql` 依次调 `get_similar_question_sql` / `get_related_ddl` / `get_related_documentation` / `get_sql_prompt` / `submit_prompt`；`get_sql_prompt` 的 Response Guidelines 第 2 条要求生成带 `intermediate_sql` 前缀的探测查询，第 5 条要求历史问答「repeat the answer exactly」。三个 `add_*_to_prompt` 方法用 `str_to_approx_token_count`（`len(string) / 4`）控制 `max_tokens=14000`，超预算跳过。`ask` 里 `if len(df) > 0 and auto_train: self.add_question_sql(question=question, sql=sql)`。`src/vanna/legacy/local.py`（8 行）`LocalContext_OpenAI(ChromaDB_VectorStore, OpenAI_Chat)` 用多重继承组合。

**架构推论：** 「检索三类上下文」是 Text-to-SQL RAG 的经典配方：样例教格式、DDL 教结构、文档教语义，缺一不可。

**架构推论：** 「自动训练闭环」把成功执行的问题回灌检索层，让系统越用越准；但如果执行成功却语义错误，错误样本也被固化。

**架构推论：** 「token 预算先到先得」简单但粗糙——最相关的文档若排在后面会被截断，没有相关性排序或优先级。

**而有一处主核明显更强：「检索要有可解释的计划」。** 主核（多模态数据库内核 `engine/db/`）的 `index/` 与 `query/` 分层让检索与执行可分别观测，对应 PG 的 `EXPLAIN ANALYZE` 能显示用了哪个索引、扫描多少行；legacy 的 `get_similar_question_sql` 等是抽象方法，检索是否命中、命中多少、为何选中，调用方无从查询——**RAG 的“检索阶段”是黑盒**。

对 agent 工程最直接的价值有五条。其一，**RAG 上下文分三类**（样例/结构/语义）而非一锅炖。其二，**成功样本自动回灌**形成飞轮。其三，**token 预算要显式**且最好按相关性排序。其四，**中间查询是上下文不足时的正确逃生舱**。其五，**检索过程要可解释**，参考主核的执行计划让「为什么召回这些」可查询。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/vanna/legacy/base/base.py` | `VannaBase` | legacy 抽象基类 |
| `src/vanna/legacy/base/base.py` | `generate_sql` | 三类上下文检索 + 提示词 + LLM |
| `src/vanna/legacy/base/base.py` | `get_sql_prompt` | 提示词拼装与 token 预算 |
| `src/vanna/legacy/base/base.py` | `ask` / `train` | 端到端问答与训练写入 |
| `src/vanna/legacy/base/base.py` | `add_question_sql` / `add_ddl` / `add_documentation` | 检索层写入抽象方法 |
| `src/vanna/legacy/local.py` | `LocalContext_OpenAI` | 向量库 + LLM 的组合类 |

## 参考

- [vanna 源码仓库](https://github.com/vanna-ai/vanna)
- [Vanna 文档](https://vanna.ai/docs/)
- [RAG 综述（arXiv:2005.11401）](https://arxiv.org/abs/2005.11401)

## 与主核 / AI 的关系

legacy RAG 流水线与主核（多模态数据库内核 `engine/db/`）在「**如何把外部知识检索进生成过程**」这个问题上同构，但主核让检索过程可解释、可查询。

**其一，三类上下文与 catalog 对照。** 样例-SQL、DDL、文档分别对应主核的 catalog 元数据与索引数据——**知识要分类存储**，混在一起就无法按类型检索。

**其二，向量检索与索引选择对照。** `get_similar_question_sql` 等抽象方法不暴露命中细节，对应 PG 的 `EXPLAIN` 能显示索引选择——**召回路径应可解释**。

**其三，token 预算与 `work_mem` 对照。** `max_tokens=14000` + 4 字符/token 的粗估像主核对 work_mem 的限制；但主核超限时报错，vanna 静默跳过——**资源约束触发时应告知用户**。

**其四，自动训练与 WAL 对照。** `ask` 成功后 `add_question_sql` 回灌，像 WAL 记录成功事务供恢复；但错误样本也会被固化，缺少校验——**写回知识要审查**。

**其五，中间 SQL 与 SPI 的探测查询对照。** `intermediate_sql` 让模型先看 distinct 值再定稿，对应主核 SPI 的 utility 命令探查——**上下文不足时的逃生舱要在协议里**。

对 agent 工程最直接的价值有五条。其一，**RAG 上下文分类型**。其二，**成功回灌形成飞轮但要审查**。其三，**预算约束要显式告警**。其四，**中间查询作为逃生舱**。其五，**检索过程要可解释**，参考主核的执行计划。
