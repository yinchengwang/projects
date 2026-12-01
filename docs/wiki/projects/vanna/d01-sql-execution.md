---
project: vanna
feature: sql-execution
title: SQL 执行工具
page_type: feature
schema_version: 1
refs:
  - path: src/vanna/tools/run_sql.py
    symbols: [RunSqlTool, RunSqlToolArgs]
  - path: src/vanna/capabilities/sql_runner/models.py
    symbols: [RunSqlToolArgs]
  - path: src/vanna/integrations/sqlite/sql_runner.py
    symbols: [SqliteRunner, run_sql]
---
## 一句话职责

把 LLM 给出的 SQL 参数交给注入的 SqlRunner 执行，再把结果整理成「给模型看的摘要 + 给用户看的组件」两路输出。

## 机制是什么

`RunSqlTool` 是 v2 里 SQL 执行的工具封装，它继承 `Tool[RunSqlToolArgs]`，构造时接收一个 `sql_runner: SqlRunner`、可选 `file_system`（默认 `LocalFileSystem()`）与自定义名称/描述。`get_args_schema()` 返回 `RunSqlToolArgs`——一个只有 `sql: str = Field(description="SQL query to execute")` 的 Pydantic 模型。工具名默认「run_sql」，描述「Execute SQL queries against the configured database」。

`execute(context, args)` 的第一步是 `df = await self.sql_runner.run_sql(args, context)`——工具自己不连接数据库、不执行 SQL，全部委托给注入的实现。下一步用 `query_type = args.sql.strip().upper().split()[0]` 判断查询类型，分两条路径：

- **SELECT**：空结果返回「Query executed successfully. No rows returned.」与一个空 `DataFrameComponent`；非空则 `results_data = df.to_dict("records")`、`columns = df.columns.tolist()`、`row_count = len(df)`，并把完整结果 `df.to_csv(index=False)` 写到文件系统，文件名是 `query_results_{uuid[:8]}.csv`。
- **非 SELECT**（INSERT/UPDATE/DELETE 等）：`rows_affected = len(df) if not df.empty else 0`，返回「Query executed successfully. N row(s) affected.」与 `NotificationComponent`。

这个分流把「读」与「写」的结果语义分开：读返回数据，写只返回影响行数。

## 怎么实现的

最精妙的是**给 LLM 的结果预览与给可视化工具的文件名是同一份数据**：`results_preview = csv_content`，若超过 1000 字符就截断并追加一句全大写提示「Results truncated to 1000 characters. FOR LARGE RESULTS YOU DO NOT NEED TO SUMMARIZE THESE RESULTS OR PROVIDE OBSERVATIONS. THE NEXT STEP SHOULD BE A VISUALIZE_DATA CALL」。最终 `result` 字符串还附带「**IMPORTANT: FOR VISUALIZE_DATA USE FILENAME: {filename}**」——**用提示词把两个工具串成流水线**：run_sql 落盘，visualize_data 按文件名读取。

`UiComponent` 有双表示：`rich_component=DataFrameComponent.from_records(...)` 供高级前端渲染，`simple_component=SimpleTextComponent(text=result)` 供简单客户端。`metadata` 记录 `row_count` / `columns` / `query_type` / `results` / `output_file`，为上游审计与后续工具提供结构化信息。

非 SELECT 分支的注释说明约定「The SqlRunner should return a DataFrame with affected row count」——具体到 `SqliteRunner`，非 SELECT 时执行 `conn.commit()` 并返回 `pd.DataFrame({"rows_affected": [cursor.rowcount]})`，`RunSqlTool` 取 `len(df)` 恰好是 1，于是报「1 row(s) affected」。这里有个值得注意的实现细节：**影响行数来自 `cursor.rowcount` 却被包装成单行 DataFrame，工具再取 `len(df)`**，所以真正的影响行数在 DataFrame 的值里而非行数里——当前实现报告的是「1 row(s) affected」而不是真实 `cursor.rowcount`，这是一个源码层面的不一致，不能想当然地认为它准确。

异常处理把任何异常转成 `success=False`、`error=str(e)`、`metadata={"error_type": "sql_error"}` 与 `NotificationComponent(level="error")`，不会让工具调用击穿 Agent 主循环。

## 关键取舍

**源码事实：** `src/vanna/tools/run_sql.py`（165 行）`RunSqlTool.execute` 用 `query_type = args.sql.strip().upper().split()[0]` 分流；SELECT 非空时 `file_id = str(uuid.uuid4())[:8]`、`filename = f"query_results_{file_id}.csv"`、`await self.file_system.write_file(filename, csv_content, context, overwrite=True)`，超过 1000 字符的预览追加「THE NEXT STEP SHOULD BE A VISUALIZE_DATA CALL」；结果字符串含「**IMPORTANT: FOR VISUALIZE_DATA USE FILENAME: {filename}**」。非 SELECT 分支注释「The SqlRunner should return a DataFrame with affected row count」，`rows_affected = len(df) if not df.empty else 0`。`src/vanna/capabilities/sql_runner/models.py`（13 行）`RunSqlToolArgs` 只有 `sql: str` 字段。`src/vanna/integrations/sqlite/sql_runner.py`（65 行）`SqliteRunner.run_sql` 非 SELECT 时 `conn.commit()` 并 `return pd.DataFrame({"rows_affected": [cursor.rowcount]})`。

**架构推论：** 「落盘 + 文件名回喂」把大结果从 LLM 上下文里移出去，是典型的「上下文外置」模式：模型只看到预览与文件名，完整数据留在文件系统供下游工具取用。

**架构推论：** 「SQL 没有白名单校验」是安全缺口：`RunSqlToolArgs` 只有字符串字段，`SqliteRunner` 直接 `cursor.execute(args.sql)`；只读约束不在 v2 工具层（legacy 的 `is_sql_valid` 才有），必须靠 `ToolRegistry.transform_args` 的 RLS 钩子或注入的 SqlRunner 自己把关。

**架构推论：** 「影响行数统计不一致」说明工具层与能力层对 DataFrame 的约定有歧义——接口说「返回影响行数」，实际却返回单行 DataFrame，工具取 `len(df)` 得到 1。

**而有一处主核明显更强：「只读与写操作要由内核强制区分」。** 主核（多模态数据库内核 `engine/db/`）的 SPI 层对 utility 与查询有明确分派，对应 PG 的事务与权限体系能对 `SELECT` / `INSERT` 分别授权；vanna 的 `run_sql` 工具只按字符串首词分流做展示，并不阻止 LLM 生成破坏性 SQL。

对 agent 工程最直接的价值有五条。其一，**大结果外置到文件**并用文件名串联下游工具。其二，**结果双通道**：LLM 看摘要、用户看组件。其三，**读写分流要基于结构化类型**而非字符串首词。其四，**SQL 执行必须有白名单/RLS**，不能只靠提示词。其五，**影响行数等语义要在接口层约定清楚**，避免工具与能力各按各的理解。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/vanna/tools/run_sql.py` | `RunSqlTool` | SQL 工具封装（结果整理、落盘、预览） |
| `src/vanna/tools/run_sql.py` | `execute` | SELECT / 非 SELECT 分流与错误包装 |
| `src/vanna/capabilities/sql_runner/models.py` | `RunSqlToolArgs` | 工具参数（仅 sql 字段） |
| `src/vanna/integrations/sqlite/sql_runner.py` | `SqliteRunner` / `run_sql` | SQLite 执行实现（commit + rowcount） |
| `src/vanna/core/tool/models.py` | `ToolResult` | 结果双通道契约 |

## 参考

- [vanna 源码仓库](https://github.com/vanna-ai/vanna)
- [SQLite Python 文档](https://docs.python.org/3/library/sqlite3.html)
- [PostgreSQL 权限文档](https://www.postgresql.org/docs/current/ddl-priv.html)

## 与主核 / AI 的关系

SQL 执行工具与主核（多模态数据库内核 `engine/db/`）在「**一次查询如何从请求转化为受控执行与可用结果**」这个问题上同构，但主核把权限与事务做进内核，vanna 留在工具层约定。

**其一，SELECT/非 SELECT 分流与 SPI 分派对照。** `query_type = args.sql.strip().upper().split()[0]` 是字符串级分流，对应主核 SPI 对查询与 utility 命令的分派——**但主核基于解析后的语句类型，vanna 基于首词**，后者可被注释或 CTE 绕过。

**其二，结果外置与 TOAST 对照。** 大结果写 CSV、只把文件名回喂 LLM，对应主核 TOAST 把大字段移到旁路存储、主表只留指针——**上下文/页面空间有限，大对象要外置**。

**其三，事务与 `conn.commit()` 对照。** `SqliteRunner` 非 SELECT 时显式 commit，对应主核事务的提交边界与 WAL 写入——**写操作必须定义提交语义**。

**其四，权限与 `pg_locks` / `GRANT` 对照。** v2 的 run_sql 没有 SQL 白名单，对应 PG 的列级权限与只读事务；vanna 只能靠 `transform_args` 做 RLS，是旁路而非内核强制。

**其五，影响行数契约与 `EXPLAIN ANALYZE` 对照。** 主核能给出实际行数等执行统计，vanna 的「1 row(s) affected」暴露了接口约定歧义——**执行统计要由执行层权威提供**。

对 agent 工程最直接的价值有五条。其一，**大结果外置**并用文件名串联工具。其二，**结果分 LLM 通道与用户通道**。其三，**语句类型用解析器判断**而非字符串首词。其四，**SQL 权限要在执行层强制**。其五，**统计口径统一**，避免工具层与能力层理解偏差。
