---
project: private-gpt
feature: vector-store-factory
title: 向量存储工厂与多租户过滤
page_type: feature
schema_version: 1
refs:
  - path: private_gpt/components/vector_store/factory.py
    symbols: [VectorStoreFactory, register_vector_store, _PROVIDERS, warm_up]
  - path: private_gpt/components/vector_store/vector_store_component.py
    symbols: [VectorStoreComponent, DEFAULT_COLLECTION, logical_multitenancy, get_filters, get_retriever]
---
## 一句话职责

把配置里的数据库名解析成可注册的向量存储工厂，并把 artifact、collection 与逻辑多租户约束组合成检索过滤条件。

## 机制是什么

**private-gpt 把「向量存储后端」做成一个可注册工厂表。** `factory.py` 只有 29 行：定义 `VectorStoreProvider = type["VectorStoreFactory"] | Callable[[Settings, int | None], VectorStoreFactory]`，一个模块级 `_PROVIDERS: dict[str, VectorStoreProvider] = {}`，`register_vector_store(database, provider)` 往里写；`VectorStoreFactory(ABC)` 的 `__init__` 保存 `settings` 与 `embed_dim`，`warm_up()` 默认空实现（**让工厂可以预热连接/模型而不强制所有后端实现**），`vector_store(collection)` 是唯一抽象方法，返回 `BasePydanticVectorStore`。

**`VectorStoreComponent` 是装配点。** 它在构造时 `from private_gpt.components.vector_store.qdrant_factory import QdrantVectorStoreFactory`，合并 `all_providers = {"qdrant": QdrantVectorStoreFactory, **_PROVIDERS}`——**内置 qdrant 与注册扩展合并，扩展同名可覆盖内置**。若 `settings.vectorstore.database` 不在表里，抛 `ValueError` 并列出 `Available: ...`。

**嵌入维度来自模型而不是配置优先。** 代码先取 `embed_dim = settings.vectorstore.embed_dim`，然后 `if len(embed_models) > 1` 打 warning「Multiple embedding models are configured, but VectorStoreComponent only supports one. Using the first one found: ...」；若 `embed_models` 非空，就用 `next(iter(embed_models.values())).embed_dim or embed_dim` 覆盖——**「模型声明的维度优先于静态配置」**。

**多租户过滤是 `get_filters` 的核心。** 它先把调用方传入的 `filter_dicts` 用 `MetadataFilters.from_dicts(filter_dicts, FilterCondition.OR)` 合成一个 OR 组；再对每个 artifact 追加 `MetadataFilter(key=MetadataKeys.ARTIFACT_ID.value, value=artifact)`；若 `logical_multitenancy` 为真（即 `settings.vectorstore.multitenancy == "logical"`）且给了 collection，则再造一个 `MetadataFilter(key=MetadataKeys.COLLECTION.value, value=collection)`，把「租户条件 + 原过滤组」用 `FilterCondition.AND` 包起来。**「多租户隔离是过滤条件层的事，不是物理分库层的事」**。`DEFAULT_COLLECTION = "zgptvector"` 是默认集合名。

## 怎么实现的

**`get_retriever(index, artifacts=None, collection=None, filter_dicts=None, similarity_top_k=2)` 把过滤条件接到 LlamaIndex 的 `VectorIndexRetriever` 上**：先用 `get_filters` 得到 `MetadataFilters`，然后创建 retriever 并传入 `similarity_top_k`。**整个检索入口只暴露一个方法，过滤细节被封装在组件内部**。

**`register_vector_store` 的覆盖语义值得注意**：`_PROVIDERS[database] = provider` 是直接赋值，没有「已存在则拒绝」的检查，因此**后注册的扩展能替换同名内置项**——与 LLMRegistry 的「重名即报错」形成鲜明对比。

**`warm_up()` 分两层**：组件的 `warm_up()` 直接转发 `self._factory.warm_up()`，让启动时可以提前建立 Qdrant 连接或加载模型，避免第一个请求承担冷启动成本。

**`logical_multitenancy` 与 `default_collection` 都是 property**：前者读 `settings.vectorstore.multitenancy == "logical"`，后者读 `settings.vectorstore.default_collection or DEFAULT_COLLECTION`。**「配置缺省值集中在组件里表达」**，调用方不必知道 `zgptvector` 这个字面量。

**构造期的错误信息是可诊断的**：`f"Vector store '{settings.vectorstore.database}' is not supported. Available: {available}"` 把可用项按字母序拼出来，避免用户面对「unsupported backend」却不知道有哪些选项。

## 关键取舍

**源码事实：** `private_gpt/components/vector_store/factory.py`（29 行）定义 `VectorStoreFactory` 抽象方法 `vector_store(self, collection: str) -> BasePydanticVectorStore`，`warm_up()` 默认 `return None`，模块级 `_PROVIDERS` 与 `register_vector_store(database, provider)`。`private_gpt/components/vector_store/vector_store_component.py`（144 行）中 `DEFAULT_COLLECTION = "zgptvector"`，构造时 `all_providers = {"qdrant": QdrantVectorStoreFactory, **_PROVIDERS}`；对多嵌入模型打 warning「VectorStoreComponent only supports one」；`get_filters` 用 `MetadataFilters.from_dicts(filter_dicts, FilterCondition.OR)`，逻辑多租户时用 `FilterCondition.AND` 包住 tenancy filter。

**架构推论：** 「注册覆盖而非重名拒绝」让扩展能替换内置实现，但**也让配置错误可能静默替换掉 qdrant**——这是灵活性的代价。

**架构推论：** 「模型维度优先于配置」减少了配置漂移，但**强行只取第一个 embed 模型**，多模型检索场景会静默降级。

**架构推论：** 「逻辑多租户靠 metadata 过滤」部署简单，但**隔离强度依赖每次检索都正确调用 `get_filters`**——一次忘记传 collection 就可能跨租户泄露。

**架构推论：** 「独立 warm_up 阶段」把冷启动从请求路径移走，是**服务端组件的成熟做法**。

**而有一处主核明显更强：「租户隔离要在存储层强制而不是靠调用方自觉」。** private-gpt 的 collection 只是一个 metadata key，**任何绕过 `VectorStoreComponent.get_filters` 的直接查询都能跨租户**；PG 的 Row-Level Security（`CREATE POLICY` + `SET ROW_SECURITY`）在存储层强制隔离，`pg_settings.source` 还能追溯配置来源。

对 agent 工程最直接的价值有五条。其一，**「后端要工厂化可注册」**：换向量库不改业务代码。其二，**「维度声明以模型为准」**：避免配置漂移。其三，**「多租户要靠过滤强制且集中」**：不要让调用方各自拼条件。其四，**「冷启动要预热」**：`warm_up` 独立阶段。其五，**「隔离要在最底层强制」**：RLS 式思维优于约定式过滤。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `private_gpt/components/vector_store/factory.py` | `VectorStoreFactory` | 向量存储抽象工厂 |
| `private_gpt/components/vector_store/factory.py` | `register_vector_store` | 扩展注册（可覆盖） |
| `private_gpt/components/vector_store/factory.py` | `_PROVIDERS` | 注册表 |
| `private_gpt/components/vector_store/factory.py` | `warm_up` | 预热钩子 |
| `private_gpt/components/vector_store/vector_store_component.py` | `VectorStoreComponent` | 装配与检索入口 |
| `private_gpt/components/vector_store/vector_store_component.py` | `DEFAULT_COLLECTION` | 默认集合名 |
| `private_gpt/components/vector_store/vector_store_component.py` | `get_filters` | artifact/collection 过滤合成 |
| `private_gpt/components/vector_store/vector_store_component.py` | `logical_multitenancy` | 逻辑多租户开关 |

## 参考

- [private-gpt 源码仓库](https://github.com/zylon-ai/private-gpt)
- [private-gpt 向量存储源码](https://github.com/zylon-ai/private-gpt/blob/main/private_gpt/components/vector_store/vector_store_component.py)
- [Qdrant 官方文档](https://qdrant.tech/documentation/)

## 与主核 / AI 的关系

private-gpt 的向量存储工厂与多租户过滤，在主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）里对应「**访问方法注册 + 行级安全**」。

**「工厂注册表」在主核里有极其精确的对应：PG 的 `pg_am` 与 `TableAmRoutine` / `IndexAmRoutine`。** PG 用系统表 `pg_am` 注册访问方法，`CREATE INDEX ... USING hnsw` 按名字查表；private-gpt 用 `_PROVIDERS` 字典，`settings.vectorstore.database` 按名字查表——**同一「按名解析实现」的架构**，但 PG 的注册受系统表约束保护，private-gpt 的字典可被覆盖。

**「逻辑多租户靠 collection 过滤」在主核里有精确对应：PG 的 Row-Level Security。** `CREATE POLICY` 把租户条件强制加到所有查询上；private-gpt 的 `get_filters` 只是**调用方主动调用的一个 helper**，绕过它就没有隔离——**这是隔离强度的实质差距**。

**「维度以模型声明为准」在主核里有对应：`pg_type.typlen` 与 `typmod`。** 类型长度由类型系统决定而不是用户填写，`VARCHAR(10)` 的 typmod 是结构的一部分。

**「warm_up 预热」在主核里有对应：共享缓冲区预热与 `pg_prewarm` 扩展。** **把冷启动成本从请求路径移走**是共同纪律。

**而有一处主核明显更强：「租户隔离要在存储层强制而不是靠调用方自觉」。** private-gpt 的 collection 只是 metadata key，**一次忘记传 collection 就可能跨租户**；PG 的 RLS 在表扫描层强制，`pg_locks`、`pg_settings.source` 还能追溯状态与配置来源。

对 agent 工程最直接的价值有五条。其一，**「后端要工厂化可注册」**：换库不改业务。其二，**「维度声明以模型为准」**：避免配置漂移。其三，**「多租户要靠过滤强制且集中」**：不要各自拼条件。其四，**「冷启动要预热」**：独立 warm_up 阶段。其五，**「隔离要在最底层强制」**：RLS 式思维优于约定式过滤。**
