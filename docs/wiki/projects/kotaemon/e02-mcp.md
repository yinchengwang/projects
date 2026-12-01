---
project: kotaemon
feature: mcp
title: MCP 工具管理
page_type: feature
schema_version: 1
refs:
  - path: libs/ktem/ktem/mcp/manager.py
    symbols: [MCPManager]
  - path: libs/ktem/ktem/mcp/db.py
    symbols: [BaseMCPTable, MCPTable]
---
## 一句话职责

把 MCP 服务器的配置存进数据库，提供增删改查，让工具能力可以被运行时发现与调用。

## 机制是什么

**MCP（Model Context Protocol）让 agent 能调用外部工具**。**但工具服务器的配置（地址、命令、参数）要存在哪、怎么管理？**

**kotaemon 的答案是「配置即数据库记录」**：

- **`MCPTable`**：**数据库表**，**一条记录 = 一个 MCP 服务器配置**；
- **`MCPManager`**：**对这张表做 CRUD**，**并在内存里维护一份 `_info` 缓存**；
- **`MCP_TOOL_PREFIX = "[MCP] "`**：**工具名前缀**，**用来区分「MCP 工具」与其他工具**。

**第二个要点是「管理逻辑与实际调用分离」**——**文件顶部 docstring 明确说**：

> All tool building/discovery logic lives in `kotaemon.agents.tools.mcp`.

**`MCPManager` 只管配置（CRUD），**真正的「建工具、发现工具」在 `kotaemon.agents.tools.mcp`**。**「配置管理与执行逻辑分离」**。

**第三个要点是「每次变更都 `load()` 重建缓存」**——**add / update / delete 之后都重新从数据库读**。**「缓存与真相的一致性用「变更后重载」保证」**。

## 怎么实现的

**`MCPManager` 的完整结构**：

```python
"""Manager for MCP server configurations.
Provides CRUD operations on the MCPTable.
All tool building/discovery logic lives in kotaemon.agents.tools.mcp.
"""
MCP_TOOL_PREFIX = "[MCP] "

class MCPManager:
    """Manages MCP server configurations stored in the database."""

    def __init__(self):
        self._configs: dict[str, dict] = {}
        self.load()

    def load(self):
        """Reload configurations from the database."""
        self._info = {}
        with Session(engine) as session:
            stmt = select(MCPTable)
            items = session.execute(stmt)
            for (item,) in items:
                self._info[item.name] = {"name": item.name, "config": item.config}

    def info(self) -> dict:
        """Return all MCP server configurations."""
        return self._info

    def get(self, name: str) -> dict | None:
        return self._info.get(name)

    def add(self, name: str, config: dict):
        name = name.strip()
        if not name:
            raise ValueError("Name must not be empty")
        with Session(engine) as session:
            item = MCPTable(name=name, config=config)
            session.add(item)
            session.commit()
        self.load()
```

**五个关键点**：

1. **`name = name.strip()` + 空值校验**：**「名字不能为空」**——**配置的基本卫生**；
2. **`config: dict`**：**配置是灵活的 JSON 字典**，**不预定义字段**——**「不同 MCP 服务器配置不同」**；
3. **`self.load()` 在每次变更后调用**：**缓存重建**；
4. **`info()` / `get()` 提供查询**：**「配置可枚举、可单查」**；
5. **`MCP_TOOL_PREFIX`**：**工具命名空间的隔离**。

**`MCPTable` 继承 `BaseMCPTable`**——**SQLAlchemy 的模型类**。**「配置持久化到数据库」让「用户在 UI 里加的工具」重启后还在**。

**「配置管理与执行分离」的价值**：**`MCPManager` 只有 88 行**，**工具发现逻辑在别处**——**「一个小类只做一件事」**。

## 关键取舍

**源码事实：** `libs/ktem/ktem/mcp/manager.py`（88 行）文件 docstring「Manager for MCP server configurations. Provides CRUD operations on the MCPTable. All tool building/discovery logic lives in kotaemon.agents.tools.mcp.」，`MCP_TOOL_PREFIX = "[MCP] "`，`class MCPManager`（`__init__` 调 `load()`，`load()` 从 `MCPTable` 重建 `_info`，`info()` / `get(name)` / `add(name, config)`（strip + 空值 ValueError + commit + `self.load()`）/ `update` / `delete`）；`libs/ktem/ktem/mcp/db.py`（31 行）定义 `Base` / `BaseMCPTable` / `MCPTable`。

**架构推论：** 「配置存数据库」是**「用户修改要持久」**。**与 kotaemon 的 LLMManager 是同一模式**，**也与 PG 的 `pg_db_role_setting` 同构**。

**架构推论：** 「变更后全量重载缓存」是**「简单的一致性策略」**。**MCP 配置变更很少，全量重载的成本可忽略**——**「用简单策略换正确性」**。

**架构推论：** 「配置管理与执行分离」是**「一个类只做一件事」**。**88 行的小类**——**健康的代码分布**。

**架构推论：** 「工具名前缀隔离命名空间」是**「不同来源的工具要可区分」**。**与主核的「前缀约定（`db_<模态>_<动作>`）」是同一纪律**。

**而有一处主核明显更强：「外部工具的可用性要能被探测」。** **kotaemon 存了 MCP 配置，但「这个服务器现在连不连得上、有哪些工具」没有统一状态视图**；**TE 的能力探测返回 `(bool, str)`**——**「能力要可查询」**。

对 agent 工程最直接的价值有五条。其一，**「配置存数据库以持久化」**：agent 的工具配置要持久。其二，**「变更后重载缓存」**：agent 的配置缓存要有一致性策略。其三，**「配置管理与执行分离」**：agent 的小类只做一件事。其四，**「命名空间隔离」**：agent 的不同来源工具要可区分。其五，**「外部工具可用性要能被探测」**：agent 的工具健康状态要可查询。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/ktem/ktem/mcp/manager.py` | `MCPManager` | MCP 配置 CRUD（88 行） |
| `libs/ktem/ktem/mcp/manager.py` | `load()` | 从数据库重建缓存 |
| `libs/ktem/ktem/mcp/manager.py` | `info()` / `get()` / `add()` / `update()` | 查询与增删改 |
| `libs/ktem/ktem/mcp/manager.py` | `MCP_TOOL_PREFIX` | 工具名前缀（命名空间隔离） |
| `libs/ktem/ktem/mcp/db.py` | `BaseMCPTable` / `MCPTable` | 配置持久化模型 |
| `libs/ktem/ktem/mcp/manager.py` | 管理/执行分离 | 工具发现逻辑在 agents.tools.mcp |

## 参考

- [kotaemon 源码仓库](https://github.com/Cinnamon/kotaemon)
- [kotaemon 源码：libs/ktem/ktem/mcp/manager.py](https://github.com/Cinnamon/kotaemon/blob/main/libs/ktem/ktem/mcp/manager.py)
- [MCP 协议规范](https://modelcontextprotocol.io/introduction)
- [PostgreSQL `pg_db_role_setting` 文档](https://www.postgresql.org/docs/current/catalog-pg-db-role-setting.html)

## 与主核 / AI 的关系

kotaemon 的 MCP 管理与主核（多模态数据库内核）在「**外部能力的配置怎么持久化、怎么与执行解耦**」这个问题上同构。

**「配置存数据库」在主核里有极其精确的对应：PostgreSQL 的 `pg_db_role_setting` 与 `pg_extension`。** **用户装的扩展、设的参数都存在系统表里**，**重启后还在**——**「配置即数据」**。

**「变更后全量重载缓存」在主核里有精确对应：PG 的 catalog cache invalidation。** **PG 在 DDL 变更后会 invalidate 相关缓存**，**下次访问重新加载**——**「变更后重载」是同一策略**（**PG 更精细，kotaemon 更简单**）。

**「配置管理与执行分离」在主核里有精确对应：PG 的 `CREATE SERVER`（ ForeignServer 定义）与 `postgres_fdw` 的实际执行**——**「配置归 catalog，执行归 FDW」**。

**「命名空间隔离」在主核里有教科书级对应：PG 的命名约定与 `search_path`。** **不同 schema 的同名对象要能区分**——**「前缀/schema 是命名空间」**。

**「外部工具可用性要能被探测」在主核里有精确对应：PG 的 `pg_stat_activity` 与 FDW 的连接状态检查**——**「外部依赖的健康状态要可查」**。

对 agent 工程最直接的价值有五条。其一，**「配置存数据库以持久化」**：agent 的工具配置要持久。其二，**「变更后重载缓存」**：agent 的配置缓存要有一致性策略。其三，**「配置管理与执行分离」**：agent 的注册与调用要解耦。其四，**「命名空间隔离」**：agent 的不同来源工具要可区分。其五，**「外部工具可用性要能被探测」**：agent 的工具健康状态要可查询。**
