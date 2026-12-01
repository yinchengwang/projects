---
project: kotaemon
feature: citation
title: 引用抽取管线
page_type: feature
schema_version: 1
refs:
  - path: libs/kotaemon/kotaemon/indices/qa/citation.py
    symbols: [CiteEvidence, CitationPipeline]
---
## 一句话职责

用 LLM 的 function calling 强制模型从上下文里抽出「带原文引用」的证据，把引用变成结构化输出而非自由文本。

## 机制是什么

**RAG 的一个核心需求是「可溯源」**——**回答要能指出「这句话来自哪段原文」**。**如果让模型自由生成引用，经常会出现幻觉引用**。

**kotaemon 的做法是「用结构化输出强制引用」**：

- **`CiteEvidence`**：**一个 pydantic schema**，**定义「引用」的结构**（**原文片段 + 位置**）；
- **`CitationPipeline.prepare_llm`**：**把这个 schema 转成 function calling 的 tool**，**并设 `tool_choice="required"`**；
- **提示词要求「用原文的精确词汇」引用**。

**「`tool_choice="required"`」是关键**——**模型必须调用这个工具才能回答**，**所以不可能「跳过引用直接答」**。

**这是「用类型系统 + 调用约束保证输出结构」的典型实现**——**把正确性从「提示词请求」提升到「协议强制」**。

## 怎么实现的

**`CitationPipeline.prepare_llm` 把 pydantic schema 转成 tool**：

```python
def prepare_llm(self, context: str, question: str):
    schema = CiteEvidence.schema()
    function = {
        "name": schema["title"],
        "description": schema["description"],
        "parameters": schema,
    }
    llm_kwargs = {
        "tools": [{"type": "function", "function": function}],
        "tool_choice": "required",
        "tools_pydantic": [CiteEvidence],
    }
    messages = [
        SystemMessage(content="You are a world class algorithm to answer questions with correct and exact citations."),
        HumanMessage(content="Answer question using the following context. Use the provided function CiteEvidence() to cite your sources."),
        HumanMessage(content=context),
        HumanMessage(content=f"Question: {question}"),
        HumanMessage(content="Tips: Make sure to cite your sources, and use the exact words from the context."),
    ]
    return messages, llm_kwargs
```

**五个关键点**：

1. **`schema = CiteEvidence.schema()`**：**从 pydantic 类自动生成 JSON Schema**——**「类型定义即协议定义」**；
2. **`function = {"name": schema["title"], "description": ..., "parameters": schema}`**：**转成 OpenAI function calling 格式**；
3. **`tool_choice="required"`**：**强制调用**；
4. **`tools_pydantic=[CiteEvidence]`**：**kotaemon 自己加的字段**，**让解析端能用同一个 schema 还原类型**；
5. **提示词两次强调「exact words from the context」**：**减少幻觉引用**。

**「`tools_pydantic` 是自定义扩展」**——**标准 OpenAI API 没有这个字段**，**kotaemon 用它做「调用时的 schema 与解析时的 schema 一致」的保证**。

**`run` 与 `invoke` 的关系**：**`run(context, question)` 直接调 `invoke(context, question)`**——**`BaseComponent` 的统一入口**。

## 关键取舍

**源码事实：** `libs/kotaemon/kotaemon/indices/qa/citation.py`（98 行）定义 `class CiteEvidence`（pydantic schema）与 `class CitationPipeline(BaseComponent)`（字段 `llm: BaseLLM`，docstring「Citation pipeline to extract cited evidences from source (based on input question)」）。`prepare_llm(context, question)` 用 `schema = CiteEvidence.schema()` 构造 function tool，`llm_kwargs` 含 `"tools"` / `"tool_choice": "required"` / `"tools_pydantic": [CiteEvidence]`，messages 用 SystemMessage + 四个 HumanMessage，提示词含「Use the provided function CiteEvidence() to cite your sources」与「use the exact words from the context」。`run(context, question)` 转发到 `invoke`。

**架构推论：** 「结构化输出强制引用」是**「把正确性从提示词提升到协议」**。**`tool_choice="required"` 让「跳过引用」在协议层不可能**。

**架构推论：** 「pydantic schema 即协议」是**「类型定义单一来源」**。**schema 既是 tool 定义，又是解析模板**。

**架构推论：** 「`tools_pydantic` 自定义字段」是**「在标准协议上附加自有元信息」**。**这要求解析端也认识这个字段**——**是「生态兼容」与「自有能力」的折中**。

**架构推论：** 「提示词多次强调 exact words」是**「协议约束之外还要提示词配合」**。**结构化输出保证「格式对」，**但不能保证「内容对」**——**两层都要做**。

**而有一处主核明显更强：「引用的有效性要能被验证」。** **kotaemon 抽出的引用是「模型说的原文片段」**，**没有「这段引用是否真的出现在 context 里」的校验**；**PG 的外键约束会拒绝不存在的引用**。

对 agent 工程最直接的价值有五条。其一，**「结构化输出强制格式」**：agent 的关键输出用 function calling 而非自由文本。其二，**「类型定义即协议定义」**：agent 的输出 schema 是单一来源。其三，**「协议约束 + 提示词配合」**：agent 既要格式强制也要语义引导。其四，**「生态兼容与自有能力折中」**：agent 的扩展字段要明确。其五，**「引用有效性要能被验证」**：agent 的引用要校验是否真的存在。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/kotaemon/kotaemon/indices/qa/citation.py` | `CiteEvidence` | 引用的 pydantic schema |
| `libs/kotaemon/kotaemon/indices/qa/citation.py` | `CitationPipeline` | 引用抽取管线（98 行） |
| `libs/kotaemon/kotaemon/indices/qa/citation.py` | `prepare_llm` | schema → function tool + `tool_choice=required` |
| `libs/kotaemon/kotaemon/indices/qa/citation.py` | `tools_pydantic` | 自定义字段（解析端同 schema） |
| `libs/kotaemon/kotaemon/indices/qa/citation.py` | `invoke` / `run` | 抽取入口 |

## 参考

- [kotaemon 源码仓库](https://github.com/Cinnamon/kotaemon)
- [kotaemon 源码：libs/kotaemon/kotaemon/indices/qa/citation.py](https://github.com/Cinnamon/kotaemon/blob/main/libs/kotaemon/kotaemon/indices/qa/citation.py)
- [OpenAI Function Calling 文档](https://platform.openai.com/docs/guides/function-calling)
- [PostgreSQL 外键约束文档](https://www.postgresql.org/docs/current/ddl-constraints.html)

## 与主核 / AI 的关系

kotaemon 的引用抽取与主核（多模态数据库内核）在「**如何让「引用」这种关系成为强制的结构而非松散的文本**」这个问题上同构——**而 PG 的外键约束是最经典的答案**。

**「结构化输出强制引用」在主核里有极其精确的对应：PostgreSQL 的外键约束。** **PG 用 `FOREIGN KEY` 保证「引用值必然指向存在的行」**——**「引用关系在约束层强制」**。**kotaemon 用 `tool_choice="required"` 保证「模型必然产出引用字段」**——**同一纪律在 LLM 输出上的体现**，**但 kotaemon 只强制「格式」，不校验「引用是否真的存在」**。

**「pydantic schema 即协议」在主核里有精确对应：PG 的系统表定义。** **`pg_attribute` / `pg_constraint` 是「结构的单一定义源」**，**planning 与执行都查它**。

**「协议约束 + 提示词配合」在主核里有对照**：**PG 的 `CHECK` 约束（协议层）与 `NOT NULL`（结构层）**——**多层保障**。

**「自定义 tools_pydantic 字段」在主核里有精确对应：PG 的扩展属性机制（`ALTER TABLE ... SET (fillfactor=...)`）**——**「在标准结构上附加自有元信息」**。

**「引用有效性要能被验证」在主核里有教科书级对应：PG 外键的 `REFERENCES` 检查。** **插入时会查被引用的表**，**不存在就拒绝**。**这是 kotaemon 明确缺失的一层**——**模型抽出的「原文片段」没有校验它真的在 context 里**。

**对 agent 的启示极其重要**：**agent 的「引用溯源」（比如 RAG 回答引用文档）**必须有「引用是否真的存在」的校验**——**否则「幻觉引用」会摧毁用户信任**。**PG 外键是现成的设计模板**。

对 agent 工程最直接的价值有五条。其一，**「结构化输出强制格式」**：agent 的关键输出用 function calling 而非自由文本。其二，**「类型定义即协议定义」**：agent 的输出 schema 是单一来源。其三，**「协议约束 + 提示词配合」**：agent 既要格式强制也要语义引导。其四，**「引用有效性要能被验证」**：agent 的引用要校验是否真的存在。其五，**「多层保障」**：agent 的正确性要靠结构约束 + 内容校验两层。**
