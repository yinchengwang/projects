---
project: verba
feature: managers
title: 组件管理器
page_type: feature
schema_version: 1
refs:
  - path: goldenverba/components/managers.py
    symbols: [WeaviateManager, ReaderManager, ChunkerManager, EmbeddingManager, RetrieverManager, GeneratorManager]
---
## 一句话职责

用「名字 → 组件实例」字典注册五类组件，并封装它们的调用、日志上报与错误处理。

## 机制是什么

**每个 Manager 的结构高度一致**：**构造时用 `{component.name: component}` 建字典**，**调用时按 `rag_config[...].selected` 选组件并执行**。

**`ReaderManager.load` 的四个动作**：

1. **按名字找 reader**（`self.readers[reader]`）；
2. **从配置取这个 reader 的 config**；
3. **调用 `reader.load(config, fileConfig)`**；
4. **给每个 document 注入 `meta["Reader"] = ...model_dump()`**——**「溯源信息注入」**。

**第二个要点是「计时与日志上报」**——**`start_time = loop.time()`，结束后 `elapsed_time = round(...)`，通过 `logger.send_report(...)` 上报**（**`FileStatus.LOADING` / `CHUNKING`**）。**「每步都有进度事件」**。

**第三个要点是「错误包装」**——**`except Exception as e: raise Exception(f"Reader {reader} failed...")`**。**「异常带上组件名」让定位更容易**。

**第四个要点是「流式生成」**——**`GeneratorManager.generate_stream` 是 `async generator`（`yield result`）**，**按 `rag_config["Generator"].selected` 选组件**。

## 怎么实现的

**`ReaderManager` 的注册与调用**：

```python
class ReaderManager:
    def __init__(self):
        self.readers: dict[str, Reader] = {reader.name: reader for reader in readers}

    async def load(self, reader, fileConfig, logger) -> list[Document]:
        try:
            loop = asyncio.get_running_loop()
            start_time = loop.time()
            if reader in self.readers:
                config = fileConfig.rag_config["Reader"].components[reader].config
                documents = await self.readers[reader].load(config, fileConfig)
                for document in documents:
                    document.meta["Reader"] = (
                        fileConfig.rag_config["Reader"].components[reader].model_dump()
                    )
                elapsed_time = round(loop.time() - start_time, 2)
                await logger.send_report(fileConfig.fileID, FileStatus.LOADING, ..., took=elapsed_time)
                await logger.send_report(fileConfig.fileID, FileStatus.CHUNKING, "", took=0)
                return documents
            else:
                raise Exception(f"{reader} Reader not found")
        except Exception as e:
            raise Exception(f"Reader {reader} failed...")
```

**四个关键点**：**字典注册、配置下发、溯源注入、进度上报**。**「加载一步就把该记的都记了」**。

**`GeneratorManager.generate_stream`**：

```python
generator = rag_config["Generator"].selected
generator_config = rag_config["Generator"].components[...].config
if generator not in self.generators:
    raise Exception(f"Generator {generator} not found")
async for result in self.generators[generator].generate_stream(...):
    yield result
```

**「async generator 转发」**——**manager 不缓冲整个回答**，**一个 token 一个 token 往外吐**。**流式是一等能力**。

**`WeaviateManager`（1289 行里的最大类）**——**三种连接方式**（`connect_to_cluster` / `connect_to_docker` / `connect_to_custom`）**加集合管理**。**「存储适配也是可插拔的」**。

## 关键取舍

**源码事实：** `goldenverba/components/managers.py`（1289 行）定义 `WeaviateManager`（`document_collection_name="VERBA_DOCUMENTS"` / `config_collection_name` / `suggestion_collection_name`，`connect_to_cluster` / `connect_to_docker` / `connect_to_custom` 三种连接方式，均带 `Timeout(init=60, query=300, insert=300)`）、`ReaderManager`（`self.readers = {reader.name: reader for reader in readers}`，`load` 中 `loop.time()` 计时、`document.meta["Reader"] = ...model_dump()` 溯源注入、`logger.send_report(... FileStatus.LOADING/CHUNKING ... took=elapsed_time)`、异常包装 `raise Exception(f"Reader {reader} failed...")`）、`ChunkerManager` / `EmbeddingManager` / `RetrieverManager` / `GeneratorManager`（`generate_stream` 是 async generator，按 `rag_config["Generator"].selected` 选组件，`yield result`）。

**架构推论：** 「名字 → 实例字典注册」是**「组件注册表的最简形态」**。**与 kotaemon 的 `PLUGINS`、PG 的 `pg_am` 同构**。

**架构推论：** 「溯源信息注入 meta」是**「元数据在正确环节加入」**。**与 kotaemon 的 `(Page N)` 同构**。

**架构推论：** 「每步计时并上报」是**「进度可观测」**。**与主核的 `pg_stat_progress_*` 同构**。

**架构推论：** 「异常带组件名」是**「错误要能定位」**。**与主核的错误码体系同构**。

**架构推论：** 「流式用 async generator 转发不缓冲」是**「流式是一等能力」**。**manager 不在中间攒结果**。

**而有一处主核明显更强：「组件的注册与调用要能被枚举与观测」。** **Verba 的 manager 有字典但没有「列出所有已注册组件及调用次数/耗时」的视图**；**PG 的 `pg_stat_user_functions` 统计每个函数的调用次数与总耗时**。

对 agent 工程最直接的价值有五条。其一，**「名字→实例字典注册」**：agent 的工具注册表用最简形态。其二，**「溯源信息在正确环节注入」**：agent 的每步要记录用了什么。其三，**「每步计时并上报」**：agent 的执行要有进度事件。其四，**「异常带组件名」**：agent 的错误要能定位到组件。其五，**「注册与调用要能被枚举观测」**：agent 的工具调用要有统计视图。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `goldenverba/components/managers.py` | `WeaviateManager` | 存储管理（1289 行文件最大类） |
| `goldenverba/components/managers.py` | `connect_to_cluster` / `connect_to_docker` / `connect_to_custom` | 三种连接方式 |
| `goldenverba/components/managers.py` | `ReaderManager` | reader 注册与调用 |
| `goldenverba/components/managers.py` | `ChunkerManager` / `EmbeddingManager` / `RetrieverManager` | 另三类 manager |
| `goldenverba/components/managers.py` | `GeneratorManager.generate_stream` | 流式生成（async generator） |
| `goldenverba/components/managers.py` | `document.meta["Reader"]` | 溯源信息注入 |

## 参考

- [Verba 源码仓库](https://github.com/weaviate/verba)
- [Verba 源码：goldenverba/components/managers.py](https://github.com/weaviate/verba/blob/main/goldenverba/components/managers.py)
- [Weaviate 连接配置文档](https://docs.weaviate.io/weaviate/manage-data/connect)
- [PostgreSQL `pg_stat_user_functions` 文档](https://www.postgresql.org/docs/current/monitoring-stats.html)

## 与主核 / AI 的关系

Verba 的组件管理器与主核（多模态数据库内核）在「**组件怎么注册、调用怎么计时与上报**」这个问题上同构。

**「名字→实例字典注册」在主核里有极其精确的对应：PostgreSQL 的 `pg_am` 与 `fmgr` 函数查找。** **PG 用 OID/名字查访问方法与函数**，**Verba 用组件名查实例**——**「注册表是最简的扩展机制」**。

**「溯源信息注入 meta」在主核里有精确对应：PG 元组的 `ctid` 与 `tableoid` 系统列**——**「每行自带来源标识」**。

**「每步计时并上报」在主核里有极其精确的对应：PG 的 `pg_stat_progress_*` 系列视图（`pg_stat_progress_vacuum` / `create_index` / `copy`）**——**「长步骤要有进度视图」**。

**「异常带组件名」在主核里有精确对应：PG 的错误上下文（`errcontext` 显示「PL/pgSQL function xxx line N」）**——**「错误要能定位到具体位置」**。

**「流式 async generator 不缓冲」在主核里有精确对应：PG 的 `COPY TO STDOUT` 与 `SELECT` 的流式返回**——**「大结果不攒在内存里」**。

**「注册与调用要能被枚举观测」在主核里有教科书级对应：PG 的 `pg_stat_user_functions`（调用次数、总耗时、自身耗时）**——**Verba 没有对应视图**。

对 agent 工程最直接的价值有五条。其一，**「名字→实例字典注册」**：agent 的工具注册表用最简形态。其二，**「溯源信息在正确环节注入」**：agent 的每步要记录用了什么。其三，**「每步计时并上报」**：agent 的执行要有进度事件。其四，**「异常带组件名」**：agent 的错误要能定位到组件。其五，**「注册与调用要能被枚举观测」**：agent 的工具调用要有统计视图。**
