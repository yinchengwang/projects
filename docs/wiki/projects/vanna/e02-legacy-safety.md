---
project: vanna
feature: legacy-safety
title: SQL 安全与后续问题
page_type: feature
schema_version: 1
refs:
  - path: src/vanna/legacy/base/base.py
    symbols: [extract_sql, is_sql_valid, generate_followup_questions, generate_rewritten_question]
---
## 一句话职责

从 LLM 的自由文本响应里抽出可执行 SQL、用只读校验守护执行边界，并基于查询结果生成可点击的后续问题与多轮改写。

## 机制是什么

legacy 把「LLM 输出是文本」这一点当作必须处理的现实。`extract_sql` 用一组正则按优先级从响应里捞 SQL，顺序是：CREATE TABLE ... AS SELECT → `WITH ...;`（CTE）→ `SELECT ...;` → ```` ```sql ... ``` ```` 代码块 → 任意 ```` ``` ... ``` ```` 代码块。每个模式都用 `re.findall(..., re.DOTALL | re.IGNORECASE)` 且取最后一个匹配（`sqls[-1]`），docstring 说明这是为了「handle various formats including WITH clause / SELECT statement / CREATE TABLE AS SELECT / Markdown code blocks」。若一个都没匹配上，就原样返回整个 `llm_response`——**不做“必须抽出 SQL”的强保证**。

`is_sql_valid` 是 legacy 的安全闸门：用 `sqlparse.parse(sql)` 解析，遍历每个 statement，只要 `statement.get_type() == "SELECT"` 就返回 True，否则 False。docstring 明说「By default it checks if the SQL query is a SELECT statement. You can override this method to enable running other types of SQL queries」。这是一道**默认只读的轻量校验**，但不是完整 SQL 白名单——多语句里只要有一条 SELECT 就放行。

`generate_followup_questions` 把「问题 + SQL + 结果 DataFrame 前 25 行 markdown」写给 LLM，要求生成 n 个后续问题，提示词里有大量约束：每个问题必须「有唯一对应的 SQL」、要「Prefer questions that are answerable outside of the context of this conversation」、要「slight modifications of the SQL query ... allow digging deeper」，因为「Each question will be turned into a button that the user can click」。返回时用 `re.sub(r"^\d+\.\s*", "", llm_response, flags=re.MULTILINE)` 去掉行首编号再按行切分。

`generate_rewritten_question` 处理多轮：把 last_question 与 new_question 交给 LLM，提示词要求「combine a sequence of questions into a singular question if they are related. If the second question does not relate ... return the second question」，且「should theoretically be answerable with a single SQL statement」。

## 怎么实现的

`extract_sql` 的五段正则各有细节：CREATE 模式是 `r"\bCREATE\s+TABLE\b.*?\bAS\b.*?;"`，CTE 是 `r"\bWITH\b .*?;"`，SELECT 是 `r"\bSELECT\b .*?;"`，sql 代码块是 `r"```sql\s*\n(.*?)```"`（取内容并 `.strip()`），通用代码块是 `r"```(.*?)```"`。取 `sqls[-1]` 意味着模型输出多个 SQL 时以最后一个为准——这与「最终答案通常在末尾」的假设一致，但也可能拿到中间探测 SQL。每抽到一段都会 `self.log(title="Extracted SQL", message=...)`。

`is_sql_valid` 依赖 `sqlparse`（legacy/base.py 顶部 import）。它默认只接受 SELECT，因此 `ask` 里的 `run_sql` 若执行的是 UPDATE/DELETE，`is_sql_valid` 会判为 False——但要注意：`ask` 本身并不主动调用 `is_sql_valid`，校验是留给调用方的工具方法。这是「提供安全能力但不强制」的典型形态。

`generate_followup_questions` 的 message_log 用 `self.system_message(...)` 带 `df.head(25).to_markdown()`，再用 `self.user_message(...)` 带完整提示词与 `self._response_language()`（若 config 指定了语言会追加「Respond in the X language.」）。`generate_summary` 也用类似结构，只要求「Briefly summarize the data ... Do not respond with any additional explanation」。这些生成方法都走统一的 `submit_prompt`，因此换 LLM 实现就能复用。

`generate_plotly_code` 则是可视化侧的文本处理：把 df 元数据与 question/sql 拼进提示词，要求「Respond with only Python code」，然后用 `_extract_python_code`（正则 `` ```[\w\s]*python\n([\s\S]*?)```|```([\s\S]*?)``` ``）抽代码，再 `_sanitize_plotly_code` 用 `raw_plotly_code.replace("fig.show()", "")` 去掉展示调用——**防止生成的图在服务端被直接显示而不是交给前端**。

## 关键取舍

**源码事实：** `src/vanna/legacy/base/base.py`（2125 行）`extract_sql` 用五个 `re.findall` 模式分别匹配 CREATE TABLE AS SELECT / `WITH ...;` / `SELECT ...;` / `` ```sql ``` `` / 任意代码块，每个都取 `sqls[-1]`，未匹配则 `return llm_response`；`is_sql_valid` 用 `sqlparse.parse(sql)` 且「if statement.get_type() == "SELECT": return True」，docstring 明说默认只接受 SELECT、可覆盖；`generate_followup_questions` 提示词含「Each question will be turned into a button that the user can click to generate a new SQL query」与「df.head(25).to_markdown()」，返回前 `re.sub(r"^\d+\.\s*", "", ...)`；`generate_plotly_code` 末尾 `_sanitize_plotly_code` 用 `.replace("fig.show()", "")`。

**架构推论：** 「正则抽 SQL」务实但脆弱——模型若在 SELECT 前写解释性文字仍能匹配，但若 SQL 含分号内的字符串常量可能被截断；这是「接受 LLM 非结构化输出」的必然妥协。

**架构推论：** 「默认只读校验 + 不强制调用」把安全做成可选能力：`is_sql_valid` 存在且默认严格，但 `ask` 不调用它，安全性取决于使用者是否记得调用。

**架构推论：** 「后续问题必须对应唯一 SQL」是精心设计的约束——把 follow-up 从自由聊天变成可执行的查询按钮，保证交互闭环。

**而有一处主核明显更强：「安全边界要内核强制而非工具可选」。** 主核（多模态数据库内核 `engine/db/`）的 SPI 与事务层对写操作有明确路径，对应 PG 的 `GRANT SELECT ONLY` 与 `default_transaction_read_only`——**只读是会话级强制属性，不是调用方记得调用的函数**。legacy 的 `is_sql_valid` 是可选方法，绕过它就能执行任意 SQL。

对 agent 工程最直接的价值有五条。其一，**LLM 输出必须结构化提取**且有降级路径。其二，**只读校验要默认开启且强制执行**，不能只提供可选函数。其三，**后续问题要可执行**（一问题对一 SQL）。其四，**生成的代码要清洗副作用调用**（如 fig.show()）。其五，**安全边界下沉到执行层**，参考主核把只读做成会话属性。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/vanna/legacy/base/base.py` | `extract_sql` | 五段正则从文本抽 SQL |
| `src/vanna/legacy/base/base.py` | `is_sql_valid` | 默认只接受 SELECT 的只读校验 |
| `src/vanna/legacy/base/base.py` | `generate_followup_questions` | 生成可执行后续问题 |
| `src/vanna/legacy/base/base.py` | `generate_rewritten_question` | 多轮问题合并改写 |
| `src/vanna/legacy/base/base.py` | `generate_plotly_code` / `_sanitize_plotly_code` | 可视化代码生成与清洗 |

## 参考

- [vanna 源码仓库](https://github.com/vanna-ai/vanna)
- [sqlparse 文档](https://github.com/andialbrecht/sqlparse)
- [PostgreSQL 只读事务文档](https://www.postgresql.org/docs/current/sql-set-transaction.html)

## 与主核 / AI 的关系

SQL 安全与后续问题生成在主核（多模态数据库内核 `engine/db/`）里对应「执行边界与会话状态」，两者都要防止外部输入越过授权边界。

**其一，正则抽取与语法解析对照。** `extract_sql` 用正则捞 SQL，主核 SPI 用解析器构造执行树——**结构化输入应靠解析而非正则**，后者会被字符串常量与注释欺骗。

**其二，只读校验与 `default_transaction_read_only` 对照。** `is_sql_valid` 默认只接受 SELECT，对应 PG 的会话级只读属性；区别是 PG 强制执行，vanna 只提供可选方法——**安全边界要下沉到内核**。

**其三，后续问题与 `COPY` / 参数化查询对照。** 每个 follow-up 要求唯一对应 SQL，像主核对输入做严格契约校验——**输出也要可执行、可验证**。

**其四，代码清洗与 utility 命令白名单对照。** `_sanitize_plotly_code` 去掉 `fig.show()`，对应主核对 utility 命令的限制——**生成代码执行前要剥离副作用**。

**其五，多轮改写与会话状态对照。** `generate_rewritten_question` 把两轮问题合并成单条可答查询，对应主核会话内上下文的连续性——**多轮语义要在协议层折叠**。

对 agent 工程最直接的价值有五条。其一，**提取要有降级路径**。其二，**强制只读**而非可选校验。其三，**输出可执行可验证**。其四，**执行生成代码前清洗副作用**。其五，**安全边界下沉**，参考主核的会话属性与 SPI 分派。
