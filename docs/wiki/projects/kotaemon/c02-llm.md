---
project: kotaemon
feature: llm
title: LLM 抽象与管理
page_type: feature
schema_version: 1
refs:
  - path: libs/kotaemon/kotaemon/llms/base.py
    symbols: [BaseLLM]
  - path: libs/ktem/ktem/llms/manager.py
    symbols: [LLMManager]
---
## 一句话职责

用 `BaseLLM` 定义模型的最小调用接口，再用 `LLMManager` 在应用层管理「模型池」并把配置持久化到数据库。

## 机制是什么

**kotaemon 把「LLM 接口」与「LLM 管理」分成两层**：

- **库层 `BaseLLM`**：**极小的调用接口**（`invoke` / `ainvoke` / `stream` / `astream`）；
- **应用层 `LLMManager`**：**管理一个「模型池」**——**从数据库加载配置、维护默认模型、支持运行时切换**。

**第一个要点是「同步/异步/流式三种调用形态」**——**`invoke` / `ainvoke` / `stream` / `astream` 四个方法**。**Web 应用需要流式输出**，**所以流式是一等接口**。

**第二个要点是「`to_langchain_format()`」**——**把 kotaemon 的 LLM 转成 LangChain 格式**。**「与生态互操作」的桥接方法**。

**第三个要点是「配置即数据」**——**`LLMManager.__init__` 把 `flowsettings.KH_LLMS` 里的模型配置写进数据库表 `LLMTable`**，**再从数据库加载**。**「配置文件是种子，数据库是运行时真相」**。

## 怎么实现的

**`BaseLLM` 的接口**：

```python
class BaseLLM(BaseComponent):
    def to_langchain_format(self) -> BaseLanguageModel: ...
    def invoke(self, *args, **kwargs) -> LLMInterface: ...
    async def ainvoke(self, *args, **kwargs) -> LLMInterface: ...
    def stream(self, *args, **kwargs) -> Iterator[LLMInterface]: ...
    async def astream(self, *args, **kwargs) -> AsyncGenerator[LLMInterface, None]: ...
    def run(self, *args, **kwargs):
        return self.invoke(*args, **kwargs)
```

**五种调用形态 + `run` 转发**——**「接口覆盖所有调用方式」**。

**`LLMManager` 的「配置写入数据库」**：

```python
class LLMManager:
    """Represent a pool of models"""
    def __init__(self):
        self._models: dict[str, ChatLLM] = {}
        self._info: dict[str, dict] = {}
        self._default: str = ""
        self._vendors: list[Type] = []

        if hasattr(flowsettings, "KH_LLMS"):
            for name, model in flowsettings.KH_LLMS.items():
                with Session(engine) as session:
                    stmt = select(LLMTable).where(LLMTable.name == name)
                    result = session.execute(stmt)
                    if not result.first():  # 不存在才插入
                        item = LLMTable(name=name, spec=model["spec"],
                                        default=model.get("default", False))
                        session.add(item)
                        session.commit()
        self.load()
        self.load_vendors()
```

**四个字段**：**模型池（`_models`）、信息（`_info`）、默认模型名（`_default`）、供应商类型列表（`_vendors`）**。

**「只在数据库里没有时才插入配置」**——**配置文件是「初始种子」**，**用户在 UI 里改过的配置不会被重启覆盖**。**这是一个重要的产品决策**。

**「`load()` 从数据库重建模型池」**——**运行时真相在数据库**。

## 关键取舍

**源码事实：** `libs/kotaemon/kotaemon/llms/base.py`（25 行）定义 `class BaseLLM(BaseComponent)`（`to_langchain_format` / `invoke` / `ainvoke` / `stream` / `astream` 均抛 `NotImplementedError`，`run` 转发到 `invoke`）；`libs/ktem/ktem/llms/manager.py`（233 行）定义 `class LLMManager`（docstring「Represent a pool of models」，字段 `_models` / `_info` / `_default` / `_vendors`，`__init__` 中把 `flowsettings.KH_LLMS` 写进 `LLMTable`（仅当 `not result.first()`），再 `self.load()` / `self.load_vendors()`）。

**架构推论：** 「四种调用形态」是**「接口要覆盖实际使用方式」**。**流式是 LLM 应用的一等需求**。

**架构推论：** 「配置是种子、数据库是真相」是**「用户修改要能持久且不被覆盖」**。**与主核的 `pg_settings` 有 `source` 记录来源、会话级修改不覆盖配置文件是同一纪律**。

**架构推论：** 「只在不存在时插入」是**「启动幂等」**。**重启不会重复插配置**。

**架构推论：** 「转成 LangChain 格式」是**「与生态互操作要有桥」**。**这是插件体系的现实选择**。

**而有一处主核明显更强：「模型池的状态要能被查询」。** **PG 的 `pg_settings` 能看每个参数的当前值与来源**；**kotaemon 的 `LLMManager` 有 `_info` 但没有对外的统一查询视图**。

对 agent 工程最直接的价值有五条。其一，**「接口覆盖同步/异步/流式」**：agent 的工具要支持多种调用。其二，**「配置是种子、运行时状态是真相」**：agent 的用户修改要能持久。其三，**「启动要幂等」**：agent 的初始化不重复写状态。其四，**「与生态互操作要有桥」**：agent 的格式要能转换。其五，**「模型池状态要能查询」**：agent 的当前配置要可查。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/kotaemon/kotaemon/llms/base.py` | `BaseLLM` | LLM 最小接口（25 行） |
| `libs/kotaemon/kotaemon/llms/base.py` | `invoke` / `ainvoke` / `stream` / `astream` | 四种调用形态 |
| `libs/kotaemon/kotaemon/llms/base.py` | `to_langchain_format` | LangChain 互操作桥 |
| `libs/ktem/ktem/llms/manager.py` | `LLMManager` | 模型池管理（233 行） |
| `libs/ktem/ktem/llms/manager.py` | `_models` / `_info` / `_default` / `_vendors` | 池状态 |
| `libs/ktem/ktem/llms/manager.py` | `__init__` 条件插入 | 配置是种子、数据库是真相 |

## 参考

- [kotaemon 源码仓库](https://github.com/Cinnamon/kotaemon)
- [kotaemon 源码：libs/ktem/ktem/llms/manager.py](https://github.com/Cinnamon/kotaemon/blob/main/libs/ktem/ktem/llms/manager.py)
- [LangChain LLM 接口文档](https://python.langchain.com/docs/concepts/chat_models/)
- [PostgreSQL `pg_settings` 文档](https://www.postgresql.org/docs/current/view-pg-settings.html)

## 与主核 / AI 的关系

kotaemon 的 LLM 管理与主核（多模态数据库内核）在「**配置从哪来、运行时真相在哪、用户修改怎么不被覆盖**」这个问题上同构——**而 PG 的 GUC 系统是最成熟的答案**。

**「配置是种子、数据库是真相」在主核里有极其精确的对应：PostgreSQL 的 `postgresql.conf` 与 `ALTER SYSTEM` / `pg_settings`。** **PG 的 `postgresql.conf` 是初始配置，`ALTER SYSTEM SET` 写入 `postgresql.auto.conf`（**覆盖配置文件**），**会话级 `SET` 只影响当前会话**——**「不同层级、不同持久性」**。

**「只在不存在时插入」在主核里有精确对应：PG 启动时对 `pg_db_role_setting` 的处理**——**已存在的设置不被默认值覆盖**。

**「四种调用形态」在主核里有对照：PG 的协议层支持多种消息格式与 query/exec 模式（simple / extended query protocol）**——**「同一能力多种调用方式」**。

**「转成 LangChain 格式」在主核里有精确对应：PG 的 FDW 与 `postgres_fdw` 的适配层**——**「与外部生态互操作要有桥接层」**。

**「模型池状态要能查询」在主核里有教科书级对应：PG 的 `pg_settings` / `pg_stat_activity`。** **kotaemon 的 `_info` 是私有字典**——**明确差距**。

对 agent 工程最直接的价值有五条。其一，**「接口覆盖同步/异步/流式」**：agent 的工具要支持多种调用。其二，**「配置是种子、运行时状态是真相」**：agent 的用户修改要能持久。其三，**「启动要幂等」**：agent 的初始化不重复写状态。其四，**「与生态互操作要有桥」**：agent 的格式要能转换。其五，**「当前配置要可查」**：agent 的模型池状态要能读取。**
