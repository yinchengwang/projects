---
project: mem0
feature: vector-adapters
title: 向量库与模型适配器
page_type: feature
schema_version: 1
refs:
  - path: mem0/vector_stores/base.py
    symbols: [VectorStoreBase, keyword_search, search_batch]
  - path: mem0/utils/factory.py
    symbols: [LlmFactory, EmbedderFactory, VectorStoreFactory, RerankerFactory, load_class]
  - path: mem0/llms/base.py
    symbols: [LLMBase]
---
## 一句话职责

用五个抽象基类 + 五张 provider 映射表，把 LLM、embedder、向量库、reranker、图存储（已移除）统一成「按配置字符串动态实例化」的可插拔体系。

## 机制是什么

**四类 provider 的共同模式**：`mem0/<category>/base.py` 定义 ABC、`configs.py` 定义 pydantic 配置、`utils/factory.py` 注册 provider 字符串到类路径、`__init__.py` 导出。本仓统计：`llms/` 24 家、`embeddings/` 15 家、`vector_stores/` 30 家、`reranker/` 5 家。

`VectorStoreBase`（`vector_stores/base.py`，105 行）是最完整的抽象：11 个 `@abstractmethod`（`create_col` / `insert` / `search` / `delete` / `update` / `get` / `list_cols` / `delete_col` / `col_info` / `list` / `reset`）+ 2 个有默认实现的方法（`keyword_search` 返回 `None`、`search_batch` 顺序调用 `search`）。

**score 语义被写进基类 docstring**（16–25 行）：

> All implementations must return similarity scores where higher values indicate greater similarity (range [0, 1] preferred). Implementations using distance metrics must convert to similarity before returning: Cosine distance: score = max(0.0, 1.0 - distance); L2 distance: score = 1.0 / (1.0 + distance); Inner product: score = value (already higher = better).

**这是一份「适配器契约」**：不同后端距离度量不同，但向主类必须统一成「越大越相似」——否则上面的融合排序完全失效。

`update` 的 docstring 也定义了精确语义：

> Return False if no record with vector_id exists, True if it was updated. None means the store cannot tell, and callers treat it as updated.

主类 `_update_memory` 正是用 `if updated is False` 判断「记忆不存在」。

## 怎么实现的

**`load_class`（`utils/factory.py` 29–32 行）是唯一的动态加载点**：

```python
module_path, class_name = class_type.rsplit(".", 1)
module = importlib.import_module(module_path)
return getattr(module, class_name)
```

五个工厂类（`LlmFactory` / `EmbedderFactory` / `VectorStoreFactory` / `RerankerFactory`）各自持有 `provider_to_class` 字典。`VectorStoreFactory.create` 把 pydantic config `model_dump()` 成 dict 再 `instance(**config)`；`LlmFactory.create` 更复杂——支持旧 `BaseLlmConfig` 转 provider-specific config，并用 `inspect.signature(config_class).parameters` 判断目标配置类是否接受 `reasoning_effort` / `is_reasoning_model`，避免传多余 kwargs 导致构造失败。

**`register_provider` 让 LLM 工厂可扩展**（128–139 行），其他工厂没有对应方法——**扩展能力不对等**。

**`EmbedderFactory.create` 有特殊分支**：`upstash_vector` 且 `vector_config.enable_embeddings` 时返回 `MockEmbeddings()`——该后端自带嵌入能力，SDK 不再重复计算。

**LLM 抽象 `LLMBase`（`llms/base.py`，183 行）除配置校验外还有 `_is_reasoning_model` 启发式**：显式 `is_reasoning_model` 优先，否则按模型名匹配 `o1`/`o3`/`gpt-5` 等，用来决定是否发送某些采样参数。**这里是「模型能力探测」的集中点**。

## 关键取舍

**源码事实：** `mem0/vector_stores/base.py`（105 行）定义 11 个 `@abstractmethod`，`keyword_search` 默认返回 `None`（72–87 行），`search_batch` 默认顺序调用（`89–104 行`）；16–25 行 docstring 要求所有后端把距离转成相似度，`update` docstring（35–39 行）规定 False/True/None 三态。`mem0/utils/factory.py`（280 行）29–32 行 `load_class` 用 `importlib.import_module` 动态加载；180–218 行 `VectorStoreFactory.provider_to_class` 列出 26 个 provider；128–139 行只有 `LlmFactory` 有 `register_provider`。`mem0/llms/base.py`（183 行）38–60 行 `_is_reasoning_model` 用显式配置优先、模型名启发式兜底。

**架构推论：** 「统一 score 语义写进基类 docstring」让 30 家后端的排序可比，**这是适配器模式最关键的一步**。

**架构推论：** 「可选能力用默认实现而非抽象方法」让后端渐进支持 BM25/batch，**避免强制所有 provider 实现全部接口**。

**架构推论：** 「动态 import + 字符串映射」扩展简单，但没有能力枚举与健康探测——**注册表只是字符串表，不是自描述系统表**。

**架构推论：** 「reasoning 参数按签名转发」在兼容性与新特性间取平衡，**用反射代替硬编码白名单**。

**而有一处主核明显更强：** 主核 `spi/storage_am.h` / `index_am.h` / `registry.c` 把存储与索引适配器注册成可查询的虚拟表，并强制模态间不互相 include；mem0 的 provider 映射只是 Python 字典，**没有依赖方向门禁、没有运行时能力查询**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `mem0/vector_stores/base.py` | `VectorStoreBase` | 11 抽象 + 2 默认方法（105 行） |
| `mem0/utils/factory.py` | `load_class` / `VectorStoreFactory` | 动态 import 与注册 |
| `mem0/llms/base.py` | `LLMBase` | 配置校验与推理模型探测 |

## 参考

- [Mem0 源码：mem0/vector_stores/base.py](https://github.com/mem0ai/mem0/blob/main/mem0/vector_stores/base.py)
- [PostgreSQL 索引访问方法文档](https://www.postgresql.org/docs/current/indexam.html)
- [Python ABC 文档](https://docs.python.org/3/library/abc.html)

## 与主核 / AI 的关系

provider 抽象与主核的存储/索引访问方法接口在「适配器契约怎么定义」这一问题上高度同构。

**其一，统一 score 语义。** `VectorStoreBase.search` docstring 要求所有后端返回越大越相似的分数，对应主核 `index_am.h` 的统一比较器——**适配器一致性是融合排序的前提**。

**其二，可选能力默认实现。** `keyword_search` 返回 None、`search_batch` 顺序兜底，对应主核 SPI 里可选回调——**渐进支持比强制实现更现实**。

**其三，动态注册。** `provider_to_class` 字典对应主核 `registry.c` 的虚拟表注册——**名字到实现的映射是插件系统的核心**。

**其四，能力探测。** `LLMBase._is_reasoning_model` 对应主核 catalog 的 AM 属性查询——**适配器的能力要能被问到**。

**其五，依赖方向门禁差距。** 主核 `tools/check_deps.sh` 强制 L0–L4 单向依赖；mem0 的 provider 互相 import 无门禁——**架构约束靠纪律而非工具**。

**而有一处主核明显更强：** 主核 `pg_am` / `pg_index` 是系统表，运行时可查询每个索引的状态与能力；mem0 的 provider 表只是 Python 字典，**没有对外查询接口**——agent 无法在运行期知道「当前向量库支持哪些能力」。

对 agent 工程的五条启示。其一，**适配器契约写进基类 docstring**。其二，**可选能力给默认实现**。其三，**统一返回语义**（分数、状态码）。其四，**动态注册要可枚举**。其五，**依赖方向要有机场门禁**：避免插件之间互相耦合。
