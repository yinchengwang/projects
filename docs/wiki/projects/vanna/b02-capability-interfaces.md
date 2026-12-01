---
project: vanna
feature: capability-interfaces
title: 能力接口分层
page_type: feature
schema_version: 1
refs:
  - path: src/vanna/capabilities/sql_runner/base.py
    symbols: [SqlRunner, run_sql]
  - path: src/vanna/capabilities/agent_memory/base.py
    symbols: [AgentMemory, save_tool_usage, search_similar_usage]
  - path: src/vanna/core/tool/base.py
    symbols: [Tool, get_schema]
---
## 一句话职责

把「执行 SQL」「存取记忆」「调用工具」分别抽象成最小接口，让具体后端（SQLite、Chroma、Plotly 等）可以替换而不动 Agent 主流程。

## 机制是什么

v2 的分层是「核心接口（`core/`）→ 能力接口（`capabilities/`）→ 具体实现（`integrations/`）→ 工具封装（`tools/`）」四层。其中能力层只定义「做什么」，不含任何具体实现：

- `SqlRunner` 是资产执行接口，只有 `run_sql(args: RunSqlToolArgs, context: ToolContext) -> pd.DataFrame` 一个抽象方法，docstring 说明返回 DataFrame、失败时抛异常；
- `AgentMemory` 是记忆能力接口，定义了 9 个抽象方法：`save_tool_usage` / `save_text_memory` / `search_similar_usage` / `search_text_memories` / `get_recent_memories` / `get_recent_text_memories` / `delete_by_id` / `delete_text_memory` / `clear_memories`；
- `Tool` 是核心层接口（不是能力层），要求 `name` / `description` / `get_args_schema` / `execute`，并自带 `get_schema()` 把 Pydantic 参数模型转成 LLM 工具协议。

这个分层的关键在于**工具不直接持有后端客户端**：`RunSqlTool.__init__` 接收一个注入的 `SqlRunner`，`VisualizeDataTool` 接收 `FileSystem` 与 `PlotlyChartGenerator`；所有依赖都从构造参数进来。源码注释称这是「dependency injection」，工具自己只负责把后端返回的结果整理成 `ToolResult`。

`AgentMemory` 的每个方法都带 `context: ToolContext`，让后端实现能按用户做隔离（例如 Chroma 实现里用 metadata 过滤）。`search_similar_usage` 还带 `limit` / `similarity_threshold` / `tool_name_filter` 三个关键词参数，把「检索多少、多相似、限定哪个工具」暴露成统一契约。

## 怎么实现的

以 `SqlRunner` → `SqliteRunner` 为例：基类只有抽象方法；`SqliteRunner.__init__(database_path)` 保存路径，`run_sql` 里每次 `sqlite3.connect(self.database_path)`、`conn.row_factory = sqlite3.Row`（注释「Enable column access by name」），然后 `cursor.execute(args.sql)`。它自己判断查询类型——`query_type = args.sql.strip().upper().split()[0]`；SELECT 走 `cursor.fetchall()` 转 `dict(row)` 再建 DataFrame，非 SELECT 则 `conn.commit()` 并返回 `{"rows_affected": [cursor.rowcount]}` 的单行 DataFrame。最后 `finally` 里 `cursor.close()` / `conn.close()`。注意这里没有 SQL 白名单校验——校验责任落到了 `RunSqlTool` 与上层权限。

以 `AgentMemory` → `ChromaAgentMemory` 为例：`_get_client()` 懒创建 `chromadb.PersistentClient`（`anonymized_telemetry=False, allow_reset=True`）；`_get_collection()` 先 `get_collection`，找不到再 `create_collection`，注释解释「Don't pass embedding_function here to avoid re-instantiating/downloading it」——**复用已有集合时不重新加载嵌入模型**。`save_tool_usage` 把复杂对象 JSON 序列化（`args_json` / `metadata_json`，因为「ChromaDB only accepts primitive types in metadata」），用 question 作为 document 文本做嵌入；`search_similar_usage` 用 `where={"success": True}`（可加 `$and` 的 tool_name 过滤）查询，把距离转相似度 `max(0, 1 - distance)` 并过滤低于阈值的记录。同步的 Chroma 调用通过 `run_in_executor(self._executor, _save)` 丢进线程池，避免在事件循环里阻塞。

`Tool.get_schema()` 则统一用 Pydantic 的 `model_json_schema()`，让工具协议生成与具体工具解耦。

## 关键取舍

**源码事实：** `src/vanna/capabilities/sql_runner/base.py`（37 行）`class SqlRunner(ABC)` 只有 `run_sql` 一个 `@abstractmethod`；`src/vanna/capabilities/agent_memory/base.py`（103 行）`AgentMemory(ABC)` 含 9 个 `@abstractmethod`，`search_similar_usage` 的签名为 `(question, context, *, limit=10, similarity_threshold=0.7, tool_name_filter=None)`。`src/vanna/core/tool/base.py`（70 行）`Tool` 的 `get_schema()` 用 `args_model.model_json_schema()`（若存在）生成 `ToolSchema`，`access_groups` 默认 `[]`。`src/vanna/integrations/chromadb/agent_memory.py`（488 行）docstring 明确列出「Limitation: This class does not validate that an existing Chroma collection was created with the same embedding function...」；`_get_collection` 注释「Don't pass embedding_function here to avoid re-instantiating/downloading it」。

**架构推论：** 「能力接口极薄」让替换后端的成本很低，但也意味着接口不承诺事务、一致性、隔离级别等非功能属性——这些由具体后端自行决定。

**架构推论：** 「context 万能参数」让所有能力方法天然带用户身份，便于多租户；代价是接口与 Agent 的 `ToolContext` 强耦合，离开 agent 场景不能直接复用。

**架构推论：** 「同步后端用线程池包装」是对异步架构的务实妥协：Chroma 是同步客户端，用 `run_in_executor` 避免阻塞事件循环，但引入了两个线程池与锁的复杂度。

**而有一处主核明显更强：「接口要声明一致性与失败语义」。** 主核（多模态数据库内核 `engine/db/`）的存储层接口配套 WAL 与 MVCC 可见性规则，对应 PG 的事务隔离级别与 `pg_stat_activity.wait_event_type`——**失败、等待、可见性是接口契约的一部分**。vanna 的 `SqlRunner` 只说「失败抛异常」，没有隔离级别、超时、重试语义的声明。

对 agent 工程最直接的价值有五条。其一，**能力接口保持最小**：只定义“做什么”。其二，**依赖全部注入**：后端可替换、工具可单测。其三，**上下文统一携带身份**：为多租户打底。其四，**已知局限写进 docstring**：嵌入函数不一致的坑要显式告知。其五，**接口要声明失败与一致性语义**，参考主核把等待与可见性纳入契约。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/vanna/capabilities/sql_runner/base.py` | `SqlRunner` / `run_sql` | SQL 执行最小接口 |
| `src/vanna/capabilities/agent_memory/base.py` | `AgentMemory` | 9 个记忆抽象方法 |
| `src/vanna/capabilities/agent_memory/base.py` | `save_tool_usage` / `search_similar_usage` | 工具使用模式存取 |
| `src/vanna/core/tool/base.py` | `Tool` / `get_schema` | 工具接口与 LLM schema 生成 |
| `src/vanna/integrations/sqlite/sql_runner.py` | `SqliteRunner` | SQLite 实现（SELECT/非 SELECT 分流） |
| `src/vanna/integrations/chromadb/agent_memory.py` | `ChromaAgentMemory` | 向量记忆实现（线程池包装） |

## 参考

- [vanna 源码仓库](https://github.com/vanna-ai/vanna)
- [ChromaDB 文档](https://docs.trychroma.com/)
- [PostgreSQL MVCC 文档](https://www.postgresql.org/docs/current/mvcc.html)

## 与主核 / AI 的关系

能力接口分层与主核（多模态数据库内核 `engine/db/`）在「**如何把可替换后端藏在统一接口后面**」这个问题上同构，但主核把接口的非功能语义也做成了契约。

**其一，SqlRunner 与存储引擎抽象对照。** vanna 的 `SqlRunner` 只规定 `run_sql -> DataFrame`；主核的 `storage/` 层则配套 `wal/` 的顺序写入与页管理——**接口背后的持久性保证不同**，前者交给后端自决，后者由内核强制。

**其二，AgentMemory 与 catalog 对照。** `AgentMemory` 的 9 个方法管理「工具使用模式 + 文本记忆」，像 catalog 管理对象元数据；但 PG 的 `pg_class` / `pg_attribute` 是系统表，可 SQL 查询，vanna 的记忆只能通过接口方法访问。

**其三，context 透传与 `pg_stat_activity` 对照。** 每个能力方法都带 `ToolContext`（含 user / request_id），对应主核把会话与请求状态做成可观测对象——**上下文要能贯穿到最底层**。

**其四，线程池包装与并行执行对照。** `ChromaAgentMemory` 用 `run_in_executor` 把同步调用移出事件循环，对应主核的并行 Hash Join / 后台 worker——**阻塞操作要有明确的调度边界**。

**其五，失败语义与 WAL/MVCC 对照。** `SqlRunner` 只说「失败抛异常」，主核的 WAL 与 MVCC 可见性规则定义了失败后的状态——**接口要回答「失败后系统处于什么状态」**。

对 agent 工程最直接的价值有五条。其一，**能力接口尽量薄**但别丢掉失败语义。其二，**依赖注入让后端可替换**。其三，**context 统一携带身份**支撑多租户。其四，**同步后端要显式调度**避免阻塞。其五，**局限写入文档**，不要让用户踩隐坑。
