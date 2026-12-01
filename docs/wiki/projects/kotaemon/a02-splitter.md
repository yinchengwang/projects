---
project: kotaemon
feature: splitter
title: 文本切分器
page_type: feature
schema_version: 1
refs:
  - path: libs/kotaemon/kotaemon/indices/splitters/__init__.py
    symbols: [BaseSplitter, TokenSplitter, SentenceWindowSplitter]
---
## 一句话职责

把文档切成检索单元——按 token 定长切，或按句子窗口切（检索句子、返回上下文窗口）。

## 机制是什么

**切分（chunking）是 RAG 质量的关键环节**——**切太大则检索精度低，切太小则上下文不足**。

**kotaemon 提供两种切分策略**：

- **`TokenSplitter`**：**按 token 数定长切**（`chunk_size=1024`，`chunk_overlap=20`）——**简单直接**；
- **`SentenceWindowSplitter`**：**句子窗口切分**（`window_size=3`）——**这是经典 RAG 优化**。

**句子窗口的核心洞察**：**用小句子做检索（精度高），但把「前后各 N 句」作为上下文喂给 LLM（上下文全）**。**它被检索的单元是句子，但返回的证据是窗口**。

**这是「检索粒度」与「生成上下文粒度」分离的经典手法**。

**第二个要点是「复用 LlamaIndex 实现」**——**`LlamaIndexDocTransformerMixin` 提供 `_get_li_class()`，各切分器返回对应的 LlamaIndex 类**（`TokenTextSplitter` / `SentenceWindowNodeParser`）。**kotaemon 只做薄封装**。

## 怎么实现的

**`TokenSplitter`**：

```python
class TokenSplitter(LlamaIndexDocTransformerMixin, BaseSplitter):
    def __init__(self, chunk_size: int = 1024, chunk_overlap: int = 20,
                 separator: str = " ", **params):
        super().__init__(chunk_size=chunk_size, chunk_overlap=chunk_overlap,
                         separator=separator, **params)

    def _get_li_class(self):
        from llama_index.core.text_splitter import TokenTextSplitter
        return TokenTextSplitter
```

**三个默认参数**：**`chunk_size=1024`**（**块大小**）、**`chunk_overlap=20`**（**重叠**）、**`separator=" "``**（**分隔符**）。**`chunk_overlap` 让相邻块有重叠，避免「一个语义单元正好被切开」**。

**`SentenceWindowSplitter`**：

```python
class SentenceWindowSplitter(LlamaIndexDocTransformerMixin, BaseSplitter):
    def __init__(self, window_size: int = 3,
                 window_metadata_key: str = "window",
                 original_text_metadata_key: str = "original_text", **params):
        super().__init__(window_size=window_size,
                         window_metadata_key=window_metadata_key,
                         original_text_metadata_key=original_text_metadata_key, **params)

    def _get_li_class(self):
        from llama_index.core.node_parser import SentenceWindowNodeParser
        return SentenceWindowNodeParser
```

**两个 metadata key 揭示了句子窗口的实现**：

- **`window_metadata_key="window"`**：**把「上下文窗口」存进节点的 metadata**；
- **`original_text_metadata_key="original_text"`**：**保留原始句子**。

**「检索时用 original_text 匹配，生成时取 window」**——**两个字段支撑「检索粒度与生成粒度分离」**。

**「`_get_li_class()` 延迟导入」**——**`from llama_index... import` 放在方法里**，**避免在模块顶层 import 一大堆可选依赖**。**这与 kotaemon 整体的「轻量核心 + 可选后端」一致**。

## 关键取舍

**源码事实：** `libs/kotaemon/kotaemon/indices/splitters/__init__.py`（49 行）定义 `class BaseSplitter`、`class TokenSplitter(LlamaIndexDocTransformerMixin, BaseSplitter)`（`chunk_size=1024` / `chunk_overlap=20` / `separator=" "`，`_get_li_class()` 返回 `TokenTextSplitter`）、`class SentenceWindowSplitter`（`window_size=3` / `window_metadata_key="window"` / `original_text_metadata_key="original_text"`，`_get_li_class()` 返回 `SentenceWindowNodeParser`）。

**架构推论：** 「检索粒度与生成粒度分离」是**「用两个字段支撑两个目标」**。**检索要精度、生成要上下文**——**这是 RAG 最重要的优化之一**。

**架构推论：** 「`chunk_overlap` 避免语义被切开」是**「边界处留重叠」**。**与主核的「页对齐留余量」、TE 的「margin 安全余量」是同一纪律**。

**架构推论：** 「复用 LlamaIndex 实现、自己只做薄封装」是**「不重复造轮子」**。**代价是「依赖上游的行为」**。

**架构推论：** 「延迟导入可选依赖」是**「核心要保持轻量」**。**这与主核的「分层依赖门禁」是同一追求**。

**而有一处主核明显更强：「切分结果要能被检查」。** **kotaemon 的切分结果通过 metadata 传递，但没有「看切分后长什么样」的工具**；**PG 的 `pg_statistic` 与 `EXPLAIN` 让「数据怎么被组织、怎么用」可查**。

对 agent 工程最直接的价值有五条。其一，**「检索粒度与生成粒度分离」**：agent 的检索用小单元、生成用大上下文。其二，**「边界处留重叠」**：agent 的分块要避免语义被切开。其三，**「复用成熟实现做薄封装」**：agent 不必重造切分轮子。其四，**「延迟导入可选依赖」**：agent 的核心要保持轻量。其五，**「处理结果要能被检查」**：agent 的分块结果要能查看。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/kotaemon/kotaemon/indices/splitters/__init__.py` | `BaseSplitter` | 切分器基类 |
| `libs/kotaemon/kotaemon/indices/splitters/__init__.py` | `TokenSplitter` | 定长 token 切分（含 overlap） |
| `libs/kotaemon/kotaemon/indices/splitters/__init__.py` | `SentenceWindowSplitter` | 句子窗口切分 |
| `libs/kotaemon/kotaemon/indices/splitters/__init__.py` | `window_metadata_key` | 上下文窗口存进 metadata |
| `libs/kotaemon/kotaemon/indices/splitters/__init__.py` | `original_text_metadata_key` | 保留原始句子供检索 |
| `libs/kotaemon/kotaemon/indices/splitters/__init__.py` | `_get_li_class` | 延迟导入 LlamaIndex 实现 |

## 参考

- [kotaemon 源码仓库](https://github.com/Cinnamon/kotaemon)
- [kotaemon 源码：libs/kotaemon/kotaemon/indices/splitters/__init__.py](https://github.com/Cinnamon/kotaemon/blob/main/libs/kotaemon/kotaemon/indices/splitters/__init__.py)
- [Sentence Window Retrieval 文档](https://docs.llamaindex.ai/en/stable/examples/node_postprocessor/SentenceWindowNodeParser/)
- [PostgreSQL `pg_statistic` 文档](https://www.postgresql.org/docs/current/catalog-pg-statistic.html)

## 与主核 / AI 的关系

kotaemon 的切分器与主核（多模态数据库内核）在「**同一份数据要有「检索视图」和「使用视图」两种粒度**」这个问题上同构。

**「检索粒度与生成粒度分离」在主核里有极其精确的对应：PostgreSQL 的索引与堆表。** **PG 的 B-tree 索引里存的是「键 + TID」（**小、适合定位**），**而查询返回的完整行在堆表里**（**大、适合使用**）——**「索引用于找、堆表用于用」**。

**SentenceWindowSplitter 的 `original_text`（检索用小句子）对应索引键，`window`（生成用大上下文）对应堆表行**——**这是同一结构在 RAG 里的再现**。

**「`chunk_overlap` 避免语义被切开」在主核里有精确对应：PG 的 TOAST chunk 与边界处理。** **TOAST 把大值切成 2KB chunk，**但「行内部分」与「外置部分」的边界要正确**——**「切分边界要留余量」**。

**「复用 LlamaIndex 实现做薄封装」在主核里有精确对应：PG 的 `pg_trgm` / `pgvector` 复用外部算法。** **PG 不自己实现 trigram 算法，而是把实现接进索引框架**——**「核心做框架、算法可复用」**。

**「切分结果要能被检查」在主核里有教科书级对应：PG 的 `pageinspect` 扩展。** **`pageinspect` 能直接看 B-tree 页里存了什么键**——**「底层处理结果要能查看」是排障的前提**。

对 agent 工程最直接的价值有五条。其一，**「检索粒度与生成粒度分离」**：agent 的检索用小单元、生成用大上下文。其二，**「边界处留重叠」**：agent 的分块要避免语义被切开。其三，**「复用成熟实现做薄封装」**：agent 不必重造切分轮子。其四，**「核心保持轻量、依赖延迟加载」**：agent 的可选后端要延迟导入。其五，**「处理结果要能被检查」**：agent 的分块结果要能查看。**
