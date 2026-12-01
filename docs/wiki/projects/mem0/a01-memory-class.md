---
project: mem0
feature: memory-class
title: Memory 主类与生命周期
page_type: feature
schema_version: 1
refs:
  - path: mem0/memory/main.py
    symbols: [Memory, AsyncMemory, MemoryBase, from_config]
  - path: mem0/memory/base.py
    symbols: [MemoryBase]
  - path: mem0/configs/base.py
    symbols: [MemoryConfig, MemoryItem]
---
## 一句话职责

`Memory` 是 Mem0 OSS SDK 的门面：装配 LLM、embedder、向量库、SQLite 历史库四个可插拔依赖，把对话的增删改查收敛到一组统一方法。

## 机制是什么

**主类有两个镜像实现**：`Memory`（同步，`main.py` 487–2194 行）与 `AsyncMemory`（异步，2195–3916 行）。两者方法一一对应——`add` / `get` / `get_all` / `search` / `update` / `delete` / `delete_all` / `history` / `reset` / `chat`——**异步版不是简单套 `asyncio.to_thread`，而是整条管线重写了一遍**（`_add_to_vector_store` 同步版 881 行、异步版 2558 行）。

两者都继承 `MemoryBase`（`mem0/memory/base.py`，64 行），基类只声明五个抽象方法：`get` / `get_all` / `update` / `delete` / `history`——**「门面契约很小，装配逻辑很重」**。

**装配发生在 `Memory.__init__`（488–552 行）**，顺序固定：

```python
self.embedding_model = EmbedderFactory.create(...)
self.vector_store = VectorStoreFactory.create(...)
self.llm = LlmFactory.create(...)
self.db = SQLiteManager(self.config.history_db_path)
self.collection_name = self.config.vector_store.config.collection_name
```

四个工厂都来自 `mem0/utils/factory.py`：按配置字符串动态 `importlib.import_module`，**没有依赖注入容器**。`reranker` 是可选第五件（`config.reranker` 非空才创建）。`entity_store` 不在此处创建——它是 `@property`，**首次访问时惰性初始化**。

**构造期还有三个值得注意的旁路**：其一，遥测开启时另建一个 `mem0migrations` 集合的向量存储实例；其二，对 faiss/qdrant 等特殊处理路径；其三，若当前向量库没有覆写 `keyword_search`，打印 WARNING 说明「Hybrid (BM25) scoring will be disabled」——**能力缺失在启动期就暴露**。`from_config` 是类方法快捷方式，把 dict 交给 pydantic `MemoryConfig` 校验后构造。

生命周期收尾有 `close()` / `__enter__` / `__exit__` / `__aenter__` / `__aexit__`，`chat(query)` 目前直接抛 `NotImplementedError`——**平台侧的 chat 能力不在 OSS 主类里**。

## 怎么实现的

**配置层是 pydantic v2 的 `MemoryConfig`**（`mem0/configs/base.py` 29–57 行）：五个字段 `vector_store` / `llm` / `embedder` / `history_db_path` / `reranker`，另有 `version`（默认 `v1.1`）与 `custom_instructions`。默认值工厂让「零配置构造」可行：`VectorStoreConfig()` 默认 Qdrant 本地文件，`LlmConfig()` / `EmbedderConfig()` 默认 OpenAI。

**`MemoryItem` 是检索结果的标准形状**：`id` / `memory` / `hash` / `metadata` / `score` / `created_at` / `updated_at`——注意 `memory` 才是事实文本字段。所有搜索结果在 `_search_vector_store` 末尾都被包装成这个模型再 `model_dump()`。

**门面方法的职责切分很干净**：`add` 只做参数归一化与校验（字符串转 `[{"role":"user",...}]`、procedural memory 分支、vision 消息解析），把重活转给 `_add_to_vector_store`；`search` 校验 filters/query 后转给 `_search_vector_store`；`get` / `get_all` 直接在向量库上读；`update` / `delete` 各自转给 `_update_memory` / `_delete_memory`。**每个公开方法入口都调用 `capture_event("mem0.<动作>", ...)`**——遥测是横切关注点。

**`MemoryConfig` 之外的隐含约束在模块级常量里**：`ENTITY_PARAMS = {"user_id","agent_id","run_id"}`、`_IDENTITY_KEYS = ENTITY_PARAMS | {"actor_id"}`、`DELETE_ALL_BATCH_SIZE = 1000`。这些常量被 CRUD 各路径共享，**是「租户边界」的统一真相来源**（见身份作用域篇）。

**异步镜像的代价是代码量翻倍**：两个 `main.py` 镜像类合计约 3900 行，仅 `AsyncMemory` 的 `_add_to_vector_store` 就有 347 行。好处是免掉同步阻塞 LLM/向量库 IO 时的线程开销，坏处是**任何机制改动都要改两遍**——这是维护者明确承受的重复。

## 关键取舍

**源码事实：** `mem0/memory/main.py`（3916 行）定义 `class Memory(MemoryBase)`（487 行）与 `class AsyncMemory(MemoryBase)`（2195 行）；`__init__` 488–552 行依次 `EmbedderFactory.create` / `VectorStoreFactory.create` / `LlmFactory.create` / `SQLiteManager(self.config.history_db_path)`，并在 543–550 行检查 `getattr(type(self.vector_store), "keyword_search", None) is VectorStoreBase.keyword_search` 时告警「Hybrid (BM25) scoring will be disabled」。`mem0/memory/base.py`（64 行）的 `MemoryBase` 只声明 `get/get_all/update/delete/history` 五个抽象方法。`mem0/configs/base.py`（81 行）的 `MemoryConfig` 含 `version: str = "v1.1"` 与 `custom_instructions`，`MemoryItem` 以 `memory` 字段承载事实文本。`chat(self, query)`（2191 行）直接 raise `NotImplementedError`。

**架构推论：** 「门面小契约 + 重装配」让 provider 可替换，但装配逻辑集中在 `__init__`，**测试时要么传 mock 工厂、要么接受真实依赖**。

**架构推论：** 「同步/异步镜像」换来了无阻塞 IO，代价是任何 bug 修复必须双写，**这是最容易漏改的结构性风险**。

**架构推论：** 「启动期能力检测」把 BM25 不可用提前到实例化阶段，比等到搜索时静默退化好——**能力探测要早于首次使用**。

**架构推论：** 「遥测横切每个公开方法」让使用统计完整，但要求所有入口都记得埋点——**横切关注点最好由装饰器统一**。

**而有一处主核明显更强：** 主核的唯一公共 API 在 `include/db.h`，所有能力经 `db_exec` 统一入口；mem0 的五个 provider 类别各自有工厂、各自有配置类，**不存在「一个入口枚举所有能力」的机制**——主核的 SPI 注册表（`engine/db/src/spi/registry.c`）在这一点上更可审计。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `mem0/memory/main.py` | `Memory` / `AsyncMemory` | 同步/异步门面（487 / 2195 行） |
| `mem0/memory/base.py` | `MemoryBase` | 五方法抽象契约（64 行） |
| `mem0/configs/base.py` | `MemoryConfig` / `MemoryItem` | pydantic 配置与结果形状 |
| `mem0/utils/factory.py` | `EmbedderFactory` / `VectorStoreFactory` / `LlmFactory` | 动态装配 |

## 参考

- [Mem0 源码仓库](https://github.com/mem0ai/mem0)
- [mem0ai PyPI 包](https://pypi.org/project/mem0ai/)
- [Mem0 官方文档](https://docs.mem0.ai/)
- [PostgreSQL SPI 文档](https://www.postgresql.org/docs/current/spi.html)

## 与主核 / AI 的关系

Memory 门面与主核（多模态数据库内核）在「统一入口如何装配可插拔组件」这一问题上同构，但能力暴露方式差距明显。

**其一，统一公共 API。** `MemoryBase` 的五个方法与主核 `include/db.h` 的 `db_<模态>_<动作>` 一样，都是「少数稳定入口 + 大量内部实现」。区别是主核只有一个头文件作真相来源，mem0 有五套工厂各自注册。

**其二，provider 注册与 SPI 注册表。** `VectorStoreFactory.provider_to_class` 对应主核 `engine/db/src/spi/registry.c` 的虚拟表注册表：都是「名字 → 实现」的映射。但主核的注册表可查询、有分层门禁，mem0 的字典只在进程内可见。

**其三，能力探测。** `Memory.__init__` 对 BM25 的启动期告警对应主核 `pg_settings.source` 的配置来源可查——**「能力是否可用」应该能在运行时被问到**。mem0 只打一条日志，没有持久状态。

**其四，生命周期钩子。** `Memory` 的 `__enter__/__exit__` 对应主核 `db_exec` 的 latch_lock/latch_unlock 成对约束——**资源生命周期必须有显式边界**。

**其五，结果形状标准化。** `MemoryItem` 对应主核 `pg_stat_activity` 之类的系统视图：都是「统一字段集合」。主核视图能跨会话查询，mem0 的结果只在单次调用里存在。

**而有一处主核明显更强：「系统当前处于什么状态、为什么这样、跑了什么」必须能回答。** 主核有 `pg_index.indisvalid`（索引状态）、`pg_settings.source`（配置来源）、`EXPLAIN ANALYZE`（执行路径）；mem0 的 `chat()` 直接 NotImplementedError，且没有等价的能力枚举视图——**门面页面最该补的是「自描述」**。

对 agent 工程的五条启示。其一，**门面契约要小**：agent 对外暴露的方法越少越稳定。其二，**装配要集中**：依赖创建散落各处会让测试与排障都困难。其三，**能力缺失要早报**：不要等首次使用才静默退化。其四，**同步/异步镜像要成对维护**：忘改一边就是隐蔽 bug。其五，**通用结果形状**：agent 的各类工具返回统一 schema 才能被上层编排。
