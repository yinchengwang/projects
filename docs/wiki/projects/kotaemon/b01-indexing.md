---
project: kotaemon
feature: indexing
title: 索引与检索管线
page_type: feature
schema_version: 1
refs:
  - path: libs/kotaemon/kotaemon/indices/base.py
    symbols: [DocTransformer, LlamaIndexDocTransformerMixin, BaseIndexing, BaseRetrieval]
  - path: libs/ktem/ktem/index/base.py
    symbols: [BaseIndex]
---
## 一句话职责

定义「文档变换 → 索引 → 检索」的接口，并让索引管线能转换成检索管线与问答管线。

## 机制是什么

**kotaemon 把 RAG 的流水线拆成三个可替换的接口**：

- **`DocTransformer`**：**文档 → 文档**（**切分、过滤、加 metadata 都是它**）；
- **`BaseIndexing`**：**索引管线**，**能转成检索管线与 QA 管线**；
- **`BaseRetrieval`**：**检索管线**，**`run()` 返回 `list[RetrievedDocument]`**。

**第一个要点是「索引管线能转成检索/QA 管线」**——**`BaseIndexing.to_retrieval_pipeline()` / `to_qa_pipeline()`**。**「同一份配置能派生出不同用途的管线」**，**避免为索引与检索各写一套配置**。

**第二个要点是「`LlamaIndexDocTransformerMixin` 自动包装 LlamaIndex 组件」**——**docstring 明确说「作为第一个父类」**，**这样 Python 会优先用 mixin 的属性与方法**。**「Mixin 顺序有语义」是一个真实的 Python 细节**。

**第三个要点是应用层的 `BaseIndex`**——**它不止是「索引」，还负责「建表、建集合、提供 UI、管理用户设置」**。**「应用层索引 = 基础设施 + UI + 设置」**，**比库层的纯算法索引宽得多**。

## 怎么实现的

**`DocTransformer` 的抽象**：

```python
class DocTransformer(BaseComponent):
    """A document transformer transforms a list of documents into another list..."""
    @abstractmethod
    def run(self, documents: list[Document], **kwargs) -> list[Document]: ...
```

**docstring 列举了三种变换**：**切成多个文档、把大列表缩小、加 metadata**。**「一个接口覆盖所有文档变换」**。

**`LlamaIndexDocTransformerMixin` 的约定**：

```python
class LlamaIndexDocTransformerMixin:
    """Allow automatically wrapping a Llama-index component into kotaemon component

    To use this mixin, please:
        1. Use this class as the 1st parent class, so that Python will prefer to use
        the attributes and methods of this class whenever possible.
        2. Overwrite `_get_li_class` to return the relevant LlamaIndex component.
    """
    def _get_li_class(self) -> Type[NodeParser]:
        raise NotImplementedError("Please return the relevant LlamaIndex class in _get_li_class")
```

**「Mixin 必须在第一个父类位置」**——**因为 Python 的 MRO（方法解析顺序）从左到右**，**放后面会被其他父类的方法覆盖**。**这是「框架约定要写进 docstring」**。

**`BaseIndexing` 的转换方法**：

```python
class BaseIndexing(BaseComponent):
    """Define the base interface for indexing pipeline"""
    def to_retrieval_pipeline(self, **kwargs):
        """Convert the indexing pipeline to a retrieval pipeline"""
        raise NotImplementedError
    def to_qa_pipeline(self, **kwargs):
        """Convert the indexing pipeline to a QA pipeline"""
        raise NotImplementedError
```

**「转换方法默认抛 NotImplementedError」**——**是可选能力**，**不是所有索引都支持转换**。

**`BaseIndex`（应用层）的方法清单**（来自 docstring）：**`on_create` / `on_delete` / `on_start` / `get_selector_component_ui` / `get_index_page_ui` / `get_user_settings` / `get_admin_settings`**。**「索引有完整生命周期 + UI 钩子」**。

## 关键取舍

**源码事实：** `libs/kotaemon/kotaemon/indices/base.py`（123 行）定义 `class DocTransformer(BaseComponent)`（抽象 `run(documents) -> list[Document]`，docstring 列三种变换）、`class LlamaIndexDocTransformerMixin`（docstring 要求「Use this class as the 1st parent class」「Overwrite _get_li_class」，`_get_li_class` 抛 NotImplementedError）、`class BaseIndexing(BaseComponent)`（`to_retrieval_pipeline` / `to_qa_pipeline` 抛 NotImplementedError）、`class BaseRetrieval(BaseComponent)`（抽象 `run(*args) -> list[RetrievedDocument]`）；`libs/ktem/ktem/index/base.py`（132 行）定义 `class BaseIndex(abc.ABC)`（docstring「responsible for storing information in a searchable manner, and retrieving that information…An application can have multiple indices」，方法含 `on_create` / `on_delete` / `on_start` / `get_selector_component_ui` / `get_index_page_ui` / `get_user_settings` / `get_admin_settings`）。

**架构推论：** 「索引管线能转成检索/QA 管线」是**「同一配置派生多用途」**。**减少重复配置**。

**架构推论：** 「Mixin 顺序有语义」是**「Python MRO 的现实约束」**。**协议要写进 docstring**，**否则用户放错位置会得到诡异行为**。

**架构推论：** 「应用层索引含 UI 与设置」是**「框架层与应用层的职责差异」**。**库层纯算法，应用层要管生命周期与交互**。

**架构推论：** 「转换方法可选」是**「能力不强制」**。**用 NotImplementedError 表达「不是所有实现都支持」**。

**而有一处主核明显更强：「索引的生命周期要有明确的状态机」。** **PG 的 `CREATE INDEX` 有 `INVALID` / `READY` / `IN_PROGRESS` 状态**（`pg_index.indisready` / `indisvalid`），**并发建索引失败会留下 INVALID 索引**；**kotaemon 的 `BaseIndex.on_create/on_delete/on_start` 没有状态视图**。

对 agent 工程最直接的价值有五条。其一，**「同一配置派生多用途管线」**：agent 的检索与回答共用配置。其二，**「Mixin 顺序要写进文档」**：agent 的扩展点要说明使用约束。其三，**「框架层纯算法、应用层管生命周期」**：agent 的分层要明确。其四，**「可选能力用 NotImplementedError」**：agent 的扩展点要表达可选性。其五，**「索引生命周期要有状态视图」**：agent 的索引构建要能看状态。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/kotaemon/kotaemon/indices/base.py` | `DocTransformer` | 文档变换接口（run） |
| `libs/kotaemon/kotaemon/indices/base.py` | `LlamaIndexDocTransformerMixin` | 自动包装 LlamaIndex 组件 |
| `libs/kotaemon/kotaemon/indices/base.py` | `BaseIndexing` | 索引管线（可转检索/QA 管线） |
| `libs/kotaemon/kotaemon/indices/base.py` | `BaseRetrieval` | 检索管线接口 |
| `libs/ktem/ktem/index/base.py` | `BaseIndex` | 应用层索引（生命周期 + UI + 设置） |

## 参考

- [kotaemon 源码仓库](https://github.com/Cinnamon/kotaemon)
- [kotaemon 源码：libs/kotaemon/kotaemon/indices/base.py](https://github.com/Cinnamon/kotaemon/blob/main/libs/kotaemon/kotaemon/indices/base.py)
- [LlamaIndex NodeParser 文档](https://docs.llamaindex.ai/en/stable/api_reference/node_parsers/)
- [PostgreSQL `pg_index.indisvalid` 文档](https://www.postgresql.org/docs/current/catalog-pg-index.html)

## 与主核 / AI 的关系

kotaemon 的索引管线与主核（多模态数据库内核）在「**同一份定义怎么派生出多种用途、生命周期怎么建模**」这个问题上同构。

**「索引管线能转成检索/QA 管线」在主核里有极其精确的对应：PostgreSQL 的 `CREATE INDEX` 与 planner 的使用。** **索引的定义（`pg_index`）既能用于扫描，也能用于 `ORDER BY` / 唯一约束**——**「一份索引定义，多种使用方式」**。

**「Mixin 顺序有语义」在主核里有对照**：**PG 的 include 顺序与依赖方向门禁**——**「顺序/方向本身是契约的一部分」**，**放错就出错**。

**「应用层索引含 UI 与设置」在主核里有精确对应：PG 的 `pg_class` + reloptions。** **一个索引不止有算法实现（`pg_am`），还有存储参数（`reloptions`）、统计目标、可见性映射**——**「框架层纯算法、应用层管配置」**。

**「索引生命周期要有状态视图」在主核里有教科书级对应：PG 的 `pg_index.indisready` / `indisvalid`。** **并发建索引失败会留下 INVALID 索引，`REINDEX` 修复**——**「构建状态可查询」是运维的关键**。**kotaemon 的 `on_create/on_delete/on_start` 没有状态视图**——**明确差距**。

对 agent 工程最直接的价值有五条。其一，**「同一配置派生多用途管线」**：agent 的检索与回答共用配置。其二，**「扩展点约束要写进文档」**：agent 的 MRO 顺序等约束要说明。其三，**「框架层纯算法、应用层管生命周期」**：agent 的分层要明确。其四，**「可选能力用 NotImplementedError」**：agent 的扩展点要表达可选性。其五，**「索引生命周期要有状态视图」**：agent 的索引构建要能看状态。**
