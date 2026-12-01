---
project: kotaemon
feature: retrieval-pipeline
title: 证据准备管线
page_type: feature
schema_version: 1
refs:
  - path: libs/kotaemon/kotaemon/indices/qa/format_context.py
    symbols: [PrepareEvidencePipeline]
---
## 一句话职责

把检索到的文档列表裁剪、标注来源、识别形态（文本/表格/图片），拼成一段不超过上下文上限的证据文本。

## 机制是什么

**检索完不能直接把文档喂给 LLM**——**要做三件事**：

1. **裁剪**：**总长度超过 `max_context_length=32000` 就截断**；
2. **标注来源**：**每个证据带上「文件名 + 页码」**（`source += f" (Page {page})"`）；
3. **识别形态**：**文本 / 表格 / 图片三种形态用不同处理**（`EVIDENCE_MODE_TEXT/TABLE/FIGURE`）。

**第二个要点是「用 TokenSplitter 做裁剪」**——**`chunk_size=32000`、`chunk_overlap=0`**，**取第一块**（**docstring 说「The first one will be retained」**）。**「复用切分器做截断」是一个聪明的复用**。

**第三个要点是「表格最多 5 个」**——**`if table_found < 5`**。**「稀缺资源要限量」**，**避免表格占满上下文**。

## 怎么实现的

**`PrepareEvidencePipeline` 的核心字段**：

```python
EVIDENCE_MODE_TEXT = 0
EVIDENCE_MODE_TABLE = 1
EVIDENCE_MODE_CHATBOT = 2
EVIDENCE_MODE_FIGURE = 3

class PrepareEvidencePipeline(BaseComponent):
    max_context_length: int = 32000
    trim_func: TokenSplitter | None = None

    def run(self, docs: list[RetrievedDocument]) -> Document:
        evidence = ""
        images = []
        table_found = 0
        evidence_modes = []
        evidence_trim_func = self.trim_func if self.trim_func else TokenSplitter(
            chunk_size=self.max_context_length, chunk_overlap=0, separator=" ",
            tokenizer=partial(tiktoken.encoding_for_model("gpt-3.5-turbo").encode,
                              allowed_special=set(), disallowed_special="all"),
        )
```

**四个关键点**：

1. **四种 evidence mode**：**TEXT / TABLE / CHATBOT / FIGURE**——**「不同形态用不同处理」**；
2. **`trim_func` 可注入**：**默认用 TokenSplitter，调用方可覆盖**——**「策略可替换」**；
3. **`tokenizer=partial(...)`**：**用 `functools.partial` 固定参数**（**`allowed_special=set()` 禁用特殊 token**）——**「partial 绑定配置」**；
4. **`allowed_special=set(), disallowed_special="all"`**：**「不让特殊 token 混进证据」**——**安全/正确性细节**。

**来源标注**：

```python
page = retrieved_item.metadata.get("page_label", None)
source = filename = retrieved_item.metadata.get("file_name", "-")
if page:
    source += f" (Page {page})"
if retrieved_item.metadata.get("type", "") == "table":
    evidence_modes.append(EVIDENCE_MODE_TABLE)
    if table_found < 5:
        retrieved_content = retrieved_item.metadata.get("table_origin", retrieved_item.text)
```

**「`(Page N)`」的格式**——**把页码编进证据文本**，**让 LLM 能引用「第几页」**。**「溯源信息要在证据阶段就注入」**。

**「表格用 `table_origin`」**——**表格的原始表示（可能是 markdown 或 HTML）优先于 `text`**。

## 关键取舍

**源码事实：** `libs/kotaemon/kotaemon/indices/qa/format_context.py`（114 行）定义四个 `EVIDENCE_MODE_*` 常量（TEXT/TABLE/CHATBOT/FIGURE）与 `class PrepareEvidencePipeline(BaseComponent)`（docstring「Prepare the evidence text from the list of retrieved documents…This step usually happens after DocumentRetrievalPipeline…trim_func: a callback function or a BaseComponent, that splits a large chunk of text into smaller ones. The first one will be retained」，字段 `max_context_length=32000` / `trim_func=None`，`run` 中默认 `TokenSplitter(chunk_size=max_context_length, chunk_overlap=0, tokenizer=partial(tiktoken.encoding_for_model("gpt-3.5-turbo").encode, allowed_special=set(), disallowed_special="all"))`，`source += f" (Page {page})"`，`if table_found < 5` 时用 `table_origin`）。

**架构推论：** 「用切分器做截断」是**「工具复用」**。**截断本质是「取第一块」，**复用已有切分器避免重复实现**。

**架构推论：** 「溯源信息在证据阶段注入」是**「元数据要在正确的环节加入」**。**到生成阶段再加就来不及了**。

**架构推论：** 「表格限量 5 个」是**「稀缺资源配额」**。**与主核的 `work_mem`、TE 的 margin 是同一类「显式限额」**。

**架构推论：** 「`partial` 绑定 tokenizer 配置」是**「用函数式手段固定参数」**。**比写一个 wrapper 类简洁**。

**而有一处主核明显更强：「裁剪决策要能被解释」。** **kotaemon 截掉了什么没有记录**；**PG 的 `EXPLAIN` 与 `pg_stat_statements` 让「用了多少、截了多少」可查**。

对 agent 工程最直接的价值有五条。其一，**「工具复用」**：agent 的截断用已有切分器。其二，**「溯源信息在正确环节注入」**：agent 的证据要带来源。其三，**「稀缺资源要限量」**：agent 的高成本内容要配额。其四，**「用 partial 绑定配置」**：agent 的函数配置用函数式绑定。其五，**「裁剪决策要能被解释」**：agent 的上下文裁剪要能记录截了什么。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/kotaemon/kotaemon/indices/qa/format_context.py` | `PrepareEvidencePipeline` | 证据准备管线（114 行） |
| `libs/kotaemon/kotaemon/indices/qa/format_context.py` | `EVIDENCE_MODE_*` | 四种证据形态 |
| `libs/kotaemon/kotaemon/indices/qa/format_context.py` | `max_context_length=32000` | 上下文上限 |
| `libs/kotaemon/kotaemon/indices/qa/format_context.py` | `trim_func` 可注入 | 截断策略可替换 |
| `libs/kotaemon/kotaemon/indices/qa/format_context.py` | `source += " (Page N)"` | 溯源信息注入 |
| `libs/kotaemon/kotaemon/indices/qa/format_context.py` | `if table_found < 5` | 表格配额 |

## 参考

- [kotaemon 源码仓库](https://github.com/Cinnamon/kotaemon)
- [kotaemon 源码：libs/kotaemon/kotaemon/indices/qa/format_context.py](https://github.com/Cinnamon/kotaemon/blob/main/libs/kotaemon/kotaemon/indices/qa/format_context.py)
- [tiktoken 文档](https://github.com/openai/tiktoken)
- [PostgreSQL `EXPLAIN` 文档](https://www.postgresql.org/docs/current/using-explain.html)

## 与主核 / AI 的关系

kotaemon 的证据准备管线与主核（多模态数据库内核）在「**检索结果怎么在进下一步之前做裁剪、标注与限量**」这个问题上同构。

**「用切分器做截断」在主核里有极其精确的对应：PostgreSQL 的 `LIMIT` 与 `tuple_fraction`。** **PG 的 planner 会根据 `LIMIT` 调整代价估算**，**执行器只取需要的行数**——**「复用已有的行数限制机制做截断」**。

**「溯源信息在证据阶段注入」在主核里有精确对应：PG 的 `ctid` 与 `EXPLAIN (VERBOSE)`。** **PG 的每行元组自带 `ctid`（物理位置）**，**`EXPLAIN VERBOSE` 输出完整的列名与来源**——**「溯源信息要在数据本身里，而非事后补」**。

**「表格限量 5 个」在主核里有精确对应：PG 的 `FROM` 子句中 join 数量限制（`join_collapse_limit`）与 `work_mem`**——**「稀缺资源显式配额」**。

**「partial 绑定配置」在主核里有对照**：**PG 的 prepared statement 绑定参数**——**「固定部分参数，留待后绑定」**。

**「裁剪决策要能被解释」在主核里有教科书级对应：PG 的 `EXPLAIN ANALYZE` 的 `rows Removed by Filter`**——**能看「过滤/截掉了多少」**。

对 agent 工程最直接的价值有五条。其一，**「工具复用」**：agent 的截断用已有切分器。其二，**「溯源信息在正确环节注入」**：agent 的证据要带来源。其三，**「稀缺资源要限量」**：agent 的高成本内容要配额。其四，**「用 partial 绑定配置」**：agent 的函数配置用函数式绑定。其五，**「裁剪决策要能被解释」**：agent 的上下文裁剪要能记录截了什么。**
