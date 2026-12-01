---
project: vanna
feature: visualization
title: 可视化与丰富组件
page_type: feature
schema_version: 1
refs:
  - path: src/vanna/tools/visualize_data.py
    symbols: [VisualizeDataTool, VisualizeDataArgs]
  - path: src/vanna/integrations/plotly/chart_generator.py
    symbols: [PlotlyChartGenerator, generate_chart]
---
## 一句话职责

读取 run_sql 落盘的 CSV，按数据形状自动选图并封装成可流式下发的丰富 UI 组件，让查询结果不必靠模型口述就能被看见。

## 机制是什么

v2 的可视化是**两工具流水线**的下游：`RunSqlTool` 把 DataFrame 写成 `query_results_{id}.csv` 并在返回文本里强调「FOR VISUALIZE_DATA USE FILENAME」，随后 `VisualizeDataTool` 按文件名取数。`VisualizeDataArgs` 只有 `filename: str` 与可选 `title: Optional[str]`；工具名「visualize_data」，描述强调「automatically selects an appropriate chart type based on the data」。

`VisualizeDataTool` 的构造接收 `FileSystem` 与 `PlotlyChartGenerator`，默认分别是 `LocalFileSystem()` 与 `PlotlyChartGenerator()`——同样是依赖注入，工具不持有具体存储或绘图客户端。`execute` 的流程是：`csv_content = await self.file_system.read_file(args.filename, context)` → `df = pd.read_csv(io.StringIO(csv_content))` → `chart_dict = self.plotly_generator.generate_chart(df, title)` → 构造 `ChartComponent(chart_type="plotly", data=chart_dict, ...)` → 返回 `ToolResult`。每一步都有 `logger.info` 记录字节数、shape、dtypes、图表类型等调试信息。

真正的「智能」在 `PlotlyChartGenerator.generate_chart`：它用一组启发式规则按 DataFrame 形状选图，docstring 列出「4+ columns: table」「1 numeric column: histogram」「2 columns (1 categorical, 1 numeric): bar chart」「2 numeric columns: scatter plot」「3+ numeric columns: correlation heatmap or multi-line chart」「Time series data: line chart」「Multiple categorical: grouped bar chart」。

## 怎么实现的

选图顺序是硬编码的 if/elif 链，优先级很明确：

1. `df.empty` → `raise ValueError("Cannot visualize empty DataFrame")`；
2. `len(df.columns) >= 4` → 直接 `_create_table`（表格兜底，不做图表尝试）；
3. 分别用 `select_dtypes(include=["number"])` / `include=["object", "category"]` / `include=["datetime64"]` 识别数值、类别、时间列，`is_timeseries = len(datetime_cols) > 0`；
4. 时序 + 数值 → `_create_time_series_chart`；单数值列 → `_create_histogram`；一类别一数值 → `_create_bar_chart`（内部先 `df.groupby(x_col)[y_col].sum().reset_index()` 再画）；两数值列 → `_create_scatter_plot`；三数值以上 → `_create_correlation_heatmap`；两类别以上 → `_create_grouped_bar_chart`；
5. 都不匹配但至少两列 → `_create_generic_chart` 画前两列；单列非数值且非时间 → 抛 ValueError。

所有图最后都经 `pio.to_json(fig)` + `json.loads` 转成可 JSON 序列化的 dict，前端直接渲染。`_apply_standard_layout` 统一套品牌样式：`font={"color": THEME_COLORS["navy"]}`、`autosize=True`、`colorway=COLOR_PALETTE`（teal / orange / magenta / navy 四色），注释说明「Don't set width/height - let frontend handle sizing」。

`VisualizeDataTool` 的错误处理分四类：`FileNotFoundError` → `error_type="file_not_found"`，`pd.errors.ParserError` → `error_type="csv_parse_error"`，`ValueError`（含空 DataFrame、无法选图）→ `error_type="visualization_error"`，其余兜底 → `error_type="general_error"`。每种都返回带 `NotificationComponent(level="error")` 的 `ToolResult`，把失败原因同时给 LLM 与用户。

与之并存的还有组件状态管理层：`core/component_manager.py` 的 `ComponentManager` / `ComponentTree` 用 `flat_index` 维护组件树，`emit` 时若组件 id 已存在且 lifecycle 为 UPDATE，就用 `model_dump()` diff 出最小 `updates`；`UpdateOperation` 定义 CREATE / UPDATE / REPLACE / REMOVE / REORDER / BULK_UPDATE 六种增量操作，`get_updates_since(timestamp)` 支持按时间拉取增量——这是一套「流式 UI 增量协议」的骨架。

## 关键取舍

**源码事实：** `src/vanna/tools/visualize_data.py`（195 行）`VisualizeDataTool.execute` 读文件后 `pd.read_csv(io.StringIO(csv_content))`，调 `self.plotly_generator.generate_chart(df, title)`，产出 `ChartComponent(chart_type="plotly", data=chart_dict, config={"data_shape": {...}, "source_file": args.filename})`；四类异常分别映射 `file_not_found` / `csv_parse_error` / `visualization_error` / `general_error`。`src/vanna/integrations/plotly/chart_generator.py`（313 行）`generate_chart` 的 docstring 列出七条启发式；`df.empty` 抛「Cannot visualize empty DataFrame」，`len(df.columns) >= 4` 直接走 `_create_table`，`_create_bar_chart` 内先 `df.groupby(x_col)[y_col].sum().reset_index()`；`_apply_standard_layout` 用 THEME_COLORS["navy"] 与 `autosize=True`。`src/vanna/core/component_manager.py`（329 行）`UpdateOperation` 有六种操作，`ComponentManager.emit` 对 UPDATE 做 `{k: v for k, v in new_data.items() if old_data.get(k) != v}` 的最小 diff，`get_updates_since` 按 ISO 时间戳过滤。

**架构推论：** 「启发式选图」让零配置可用，但规则是硬编码优先级——4 列以上无论语义都出表格，可能错失更有信息量的图；这是「可用性优先于最优」的取舍。

**架构推论：** 「错误分类映射」让 LLM 能针对性重试（文件不存在就重跑 SQL、解析失败就换数据），比统一 error 字符串更有行动价值。

**架构推论：** 「组件增量协议」是流式 UI 的关键：`emit` 的 diff 让前端只传变化字段，但当前 `Agent` 仍是直接 yield 完整 `UiComponent`，组件管理器并未接入主循环——**能力存在但未接线**。

**而有一处主核明显更强：「输出协议要有状态机与校验」。** 主核（多模态数据库内核 `engine/db/`）的 SPI 与 catalog 对对象状态有明确定义，对应 PG 的 `pg_locks` 可查锁状态；vanna 的组件树虽有六种操作，却没有「当前 UI 状态是什么、哪些更新已应用」的可查询视图，流式组件广播后一致性靠前端兜底。

对 agent 工程最直接的价值有五条。其一，**工具间用文件句柄串联**而非把大对象塞进上下文。其二，**自动选图用明确优先级**且写进 docstring。其三，**错误分类要可行动**。其四，**流式 UI 用增量 diff**。其五，**组件状态要可查询**，参考主核把状态机做成内核可见对象。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/vanna/tools/visualize_data.py` | `VisualizeDataTool` | 读 CSV、生成图表组件 |
| `src/vanna/tools/visualize_data.py` | `VisualizeDataArgs` | 参数（filename + 可选 title） |
| `src/vanna/integrations/plotly/chart_generator.py` | `PlotlyChartGenerator` | 启发式选图器 |
| `src/vanna/integrations/plotly/chart_generator.py` | `generate_chart` | 七条选图规则 + JSON 序列化 |
| `src/vanna/core/component_manager.py` | `ComponentManager` / `ComponentTree` | 组件增量状态管理 |
| `src/vanna/core/component_manager.py` | `UpdateOperation` | 六种更新操作 |

## 参考

- [vanna 源码仓库](https://github.com/vanna-ai/vanna)
- [Plotly Python 文档](https://plotly.com/python/)
- [PostgreSQL 锁监控文档](https://www.postgresql.org/docs/current/view-pg-locks.html)

## 与主核 / AI 的关系

可视化与组件状态管理在主核（多模态数据库内核 `engine/db/`）里对应「结果呈现与状态可见性」，两者都面临「如何把内部状态安全地暴露给外部消费者」。

**其一，图表外置与 TOAST 对照。** `generate_chart` 产出 JSON dict 塞进 `ChartComponent.data`，像 TOAST 把大值外置、主结构只留引用——**大对象不进主通道**。

**其二，错误分类与 `wait_event_type` 对照。** 四类 error_type 让调用方区分「数据没来」与「数据处理失败」，对应主核把等待原因归类为可观测枚举——**错误要有可行动的类别**。

**其三，增量 diff 与 WAL 对照。** `ComponentManager.emit` 对 UPDATE 只传变化字段，类似 WAL 只记增量而非整页；但 WAL 有顺序与回放语义，vanna 的 `update_history` 只是列表。

**其四，组件树与 catalog 对照。** `ComponentTree.flat_index` 用 id 索引节点，对应主核 catalog 用 oid 索引对象——**结构要可定位、可遍历**。

**其五，状态可查询性对照。** PG 的 `pg_locks` 让锁状态可查，vanna 的前端组件状态只存在于客户端，服务端 `ComponentManager` 未接入 Agent 主循环，等于「有协议无状态视图」。

对 agent 工程最直接的价值有五条。其一，**大对象外置**到文件/组件数据。其二，**选图规则显式化**并可测试。其三，**错误分类可行动**。其四，**流式更新用增量**。其五，**组件状态要有服务端可查询视图**，参考主核的 catalog / 锁视图。
