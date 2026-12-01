---
project: verba
feature: chunker
title: 切分器
page_type: feature
schema_version: 1
refs:
  - path: goldenverba/components/chunking/SemanticChunker.py
    symbols: [SemanticChunker]
  - path: goldenverba/components/chunking/RecursiveChunker.py
    symbols: [RecursiveChunker]
---
## 一句话职责

提供八种切分策略（递归/句子/token/语义/代码/HTML/JSON/Markdown），每种作为可配置组件注册。

## 机制是什么

**Verba 有八个 Chunker 实现**：`RecursiveChunker` / `SentenceChunker` / `TokenChunker` / `SemanticChunker` / `CodeChunker` / `HTMLChunker` / `JSONChunker` / `MarkdownChunker`。

**每个 chunker 都**：**继承 `Chunker`、声明 `requires_library`、用 `InputConfig` 定义配置项、实现 `async chunk()`**。**「统一接口 + 各自配置」**。

**`RecursiveChunker` 的 separators 列表值得注意**——**它包含中文标点**（`"，" / "、" / "。" / "．"`）和**零宽空格 `"\u200b"`**。**「分隔符列表要考虑多语言」**——**这是一个国际化细节**。

**`SemanticChunker` 用 `contextlib.suppress(Exception)` 包裹 sklearn 导入**——**「可选依赖失败时优雅降级」**。**这与 Verba 的 `check_available()` 配合**：**导入失败 → 库不可用 → UI 置灰**。

## 怎么实现的

**`RecursiveChunker` 的配置**：

```python
class RecursiveChunker(Chunker):
    """RecursiveChunker for Verba using LangChain."""
    def __init__(self):
        super().__init__()
        self.name = "Recursive"
        self.requires_library = ["langchain_text_splitters"]
        self.config = {
            "Chunk Size": InputConfig(type="number", value=500, ...),
            "Overlap": InputConfig(type="number", value=100, ...),
            "Seperators": InputConfig(
                type="multi", value="",
                values=["\n\n", "\n", " ", ".", ",", "\u200b", "，", "、", "．", "。", ""],
            ),
        }
```

**三个配置**：**Chunk Size=500 字符、Overlap=100、分隔符列表**。**「分隔符按优先级递归尝试」**（**LangChain 的 recursive splitter 语义**）——**先按双换行切，切不动再按单换行、空格、标点**。

**中文标点在列表中**——**说明这个项目考虑了中文文档**。**「多语言分隔符」是 RAG 国际化的基础**。

**`SemanticChunker`（195 行）的开头**：

```python
import contextlib
from wasabi import msg
with contextlib.suppress(Exception):
    from sklearn.metrics.pairwise import cosine_similarity
```

**「`contextlib.suppress(Exception)` 包裹可选导入」**——**sklearn 没装也不报错**，**组件 simply 不可用**。**这是「可选依赖」的标准 Python 手法**。

## 关键取舍

**源码事实：** `goldenverba/components/chunking/RecursiveChunker.py`（107 行）定义 `class RecursiveChunker(Chunker)`（docstring「RecursiveChunker for Verba using LangChain」，`requires_library=["langchain_text_splitters"]`，config 含 `Chunk Size=500` / `Overlap=100` / `Seperators`（`values` 含 `\n\n` / `\n` / ` ` / `.` / `,` / `\u200b` / `，` / `、` / `．` / `。` / `""`））；`goldenverba/components/chunking/SemanticChunker.py`（195 行）用 `with contextlib.suppress(Exception): from sklearn.metrics.pairwise import cosine_similarity`。

**架构推论：** 「分隔符列表含中文标点」是**「多语言支持要落到数据里」**。**不是加一个 i18n 框架，而是把中文标点放进分隔符列表**。

**架构推论：** 「递归分隔符（先大后小）」是**「按语义边界优先级切分」**。**比一律按固定长度切更保留语义**。

**架构推论：** 「可选依赖用 suppress 导入」是**「依赖失败要优雅降级」**。**与 `check_available()` 形成完整闭环**。

**架构推论：** 「八种切分器各自注册」是**「策略可枚举、可选择」**。**与 Verba 的组件目录模式一致**。

**而有一处主核明显更强：「切分策略的选择要能被解释」。** **PG 的 `EXPLAIN` 说明「为什么选这个索引」**；**Verba 用户手动选 chunker，但「这个选择对检索质量的影响」没有反馈**。

对 agent 工程最直接的价值有五条。其一，**「多语言支持落到数据里」**：agent 的分隔符/停用词要含中文。其二，**「按语义边界优先级切分」**：agent 的文档切分要按边界层级。其三，**「可选依赖优雅降级」**：agent 的可选库导入失败要静默。其四，**「策略可枚举可选择」**：agent 的切分策略要能列出。其五，**「策略选择要能被解释」**：agent 的配置选择要有反馈。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `goldenverba/components/chunking/RecursiveChunker.py` | `RecursiveChunker` | 递归切分器（107 行） |
| `goldenverba/components/chunking/RecursiveChunker.py` | `Seperators` | 含中文标点的分隔符列表 |
| `goldenverba/components/chunking/RecursiveChunker.py` | `Chunk Size` / `Overlap` | 块大小与重叠配置 |
| `goldenverba/components/chunking/SemanticChunker.py` | `SemanticChunker` | 语义切分器（195 行） |
| `goldenverba/components/chunking/SemanticChunker.py` | `suppress(Exception)` | 可选依赖优雅降级 |
| `goldenverba/components/chunking/` | 八种 Chunker | 递归/句子/token/语义/代码/HTML/JSON/Markdown |

## 参考

- [Verba 源码仓库](https://github.com/weaviate/verba)
- [Verba 源码：goldenverba/components/chunking/RecursiveChunker.py](https://github.com/weaviate/verba/blob/main/goldenverba/components/chunking/RecursiveChunker.py)
- [LangChain RecursiveCharacterTextSplitter 文档](https://python.langchain.com/docs/how_to/recursive_text_splitter/)
- [PostgreSQL `EXPLAIN` 文档](https://www.postgresql.org/docs/current/using-explain.html)

## 与主核 / AI 的关系

Verba 的切分器与主核（多模态数据库内核）在「**同一操作多种策略、策略要能按内容形态选择**」这个问题上同构。

**「递归分隔符（先大后小）」在主核里有极其精确的对应：PostgreSQL 的 planner 选择访问路径。** **PG 按代价从低到高尝试可用的索引/扫描方式**，**Verba 按分隔符优先级从大到小尝试**——**「按优先级序列尝试，第一个可用的胜出」**。

**「分隔符含中文标点」在主核里有精确对应：PG 的 `pg_trgm` 与多字节字符处理**——**「底层数据结构要考虑多语言字节」**。

**「可选依赖 suppress 导入」在主核里有精确对应：PG 的条件编译（`USE_*` 宏）**——**「可选能力不在编译时/运行时硬失败」**。

**「八种切分器各自注册」在主核里有精确对应：PG 的 `pg_am` 注册表**——**「多种实现统一注册、按需选择」**。

**「策略选择要能被解释」在主核里有教科书级对应：PG 的 `EXPLAIN`。** **PG 能说明「为什么选这个计划」，Verba 没有「为什么选这个 chunker」的反馈**。

对 agent 工程最直接的价值有五条。其一，**「多语言支持落到数据里」**：agent 的分隔符/停用词要含中文。其二，**「按优先级序列尝试」**：agent 的降级策略要有明确顺序。其三，**「可选依赖优雅降级」**：agent 的可选库导入失败要静默。其四，**「多种实现统一注册」**：agent 的策略要能列出。其五，**「策略选择要有反馈」**：agent 的配置选择要给理由。**
