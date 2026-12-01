---
project: docling
feature: layout-model
title: 布局与表格模型接口
page_type: feature
schema_version: 1
refs:
  - path: ./docling/models/base_layout_model.py
    symbols: [BaseLayoutModel]
  - path: ./docling/models/base_table_model.py
    symbols: [BaseTableStructureModel]
---
## 一句话职责

为「页面里有哪些区块」与「表格单元格如何组成网格」定义两个薄模型接口：`BaseLayoutModel` 把一页切成带标签的 `Cluster`，`BaseTableStructureModel` 把表格区域还原成 OTSL 序列与单元格；两者都遵循统一的 `__call__(conv_res, page_batch)` 协议，把预测结果挂到 `Page.predictions` 上，让流水线阶段可以像插积木一样替换具体实现。

## 机制是什么

`base_layout_model.py` 里的 `BaseLayoutModel` 继承 `BasePageModel`、`BaseModelWithOptions` 与 `ABC`，docstring 只有一句「Shared interface for layout models」。它有一个类字段 `requires_layout_postprocessing: bool = True`——这个布尔值后来被 `StandardPdfPipeline._init_models()` 读取，用来构造 `LayoutPostprocessingModel` 的 `run_postprocessor` 参数，也就是说**模型自己声明「我需不需要后处理」**，流水线据此决定是否真正跑后处理阶段。

接口只有两个抽象方法：`get_options_type()` 返回 `Type[BaseLayoutOptions]`，`predict_layout(conv_res, pages)` 返回 `Sequence[LayoutPrediction]`。 `__call__` 是模板方法：先把 `page_batch` 物化成 `list`，调用 `predict_layout()`，再 `zip(pages, predictions)` 逐个把结果写到 `page.predictions.layout`。这里没有任何批处理技巧或重试逻辑——**批大小与调度交给流水线阶段，模型只负责「一批进、一批出」**。

文件顶部定义了一组跨模型共享的标签分组，注释写明「Cluster-label groupings shared by layout models and page assembly」：`TEXT_ELEM_LABELS` 包含 `TEXT` / `FOOTNOTE` / `CAPTION` / `SECTION_HEADER` / `PAGE_HEADER` / `PAGE_FOOTER` / `CODE` / `LIST_ITEM` / `FORMULA` 以及两种 checkbox 状态；`PAGE_HEADER_LABELS`、`TABLE_LABELS = [TABLE, DOCUMENT_INDEX]`、`FIGURE_LABEL = PICTURE`、`FORMULA_LABEL`、`CONTAINER_LABELS = [FORM, KEY_VALUE_REGION]`。这些常量是后处理与装配阶段判断「这个簇该怎么处理」的公共词汇。

`base_table_model.py` 的 `BaseTableStructureModel` 结构对称：抽象 `get_options_type()` 返回 `Type[BaseTableStructureOptions]`，抽象 `predict_tables()` 返回 `Sequence[TableStructurePrediction]`；但它的 `__call__` 多了一个开关——`if not getattr(self, "enabled", True): yield from page_batch; return`。也就是说表格模型可以在流水线仍被装配的情况下被「短路」，页对象原封不动往下走。预测结果写到 `page.predictions.tablestructure`。

## 怎么实现的

`base_table_model.py` 的三个辅助函数才是这个模块的真正重量所在，它们处理的是**模型预测失败时的文本保全**。

`degenerate_structure_reason(otsl_seq, max_steps)` 的 docstring 描述了一个具体 bug：结构解码是自回归的、有固定步数预算；某些裁剪图上它从不发出换行 `nl`，而是一直重复一个 cell token 直到预算耗尽；cell matcher 随后把它变成单行网格，**静默丢掉几乎所有布局阶段分配给表格的文本 cell**（issue #3002）。判定规则有三条：空序列返回 `None`；没有 `"nl"` 返回「the predicted structure has no row break」；长度 ≥ `max_steps - 2` 且最后一个 token 不是 `"nl"` 则判定为「hit the {max_steps}-step decode limit」。因为「一个完整表格总是以换行结束」，靠近预算上界却没有换行基本可断定是被截断了。

`page_cells_in_table(table_cluster, page)` 筛出「非空且 50% 以上落在表格框内」的文本 cell：`cell.text.strip()` 且 `intersection_over_self(table_cluster.bbox) > 0.5`。

`keep_table_text_as_child(table_cluster, page)` 更复杂。docstring 说明：阅读顺序阶段只在表格没有网格时输出其嵌套簇，所以结构被丢弃的表格要靠嵌套簇保住文本；布局阶段会把落在表格框内的常规簇嵌进去，但**未被任何常规簇覆盖的 cell 会跟着网格一起丢**，所以要给它们补一个额外的文本子簇。函数先用 `_clusters_in_tree()` 递归展开布局簇与表格已有子簇，收集所有 `cell.index` 到 `held` 集合，再从 `page_cells_in_table()` 中挑出不在 `held` 里的 cell；若有，就构造一个新 `Cluster`，`id` 取所有相关簇 id 最大值 +1，`label=DocItemLabel.TEXT`，`bbox` 与 `confidence` 沿用表格，`cells=cells`，追加到 `table_cluster.children`。docstring 还解释了为什么只补「无人认领」的 cell：布局阶段每个文本 cell 最多给一个常规簇，而表格边缘的簇可能含框内行却不被嵌套（嵌套阈值是 80%）。

两个模型共享的数据契约也值得注意。`LayoutPrediction` 在 `base_models.py` 里只有 `clusters: list[Cluster]` 一个字段；`Cluster` 带 `label`、`id`、`page_no`、`bbox`、`confidence`、`cells`、`code_language` 与 `children` 列表。表格侧 `TableStructurePrediction.table_map: dict[int, Table]` 以 cluster id 为键，`Table` 带 `otsl_seq`、`num_rows`、`num_cols`、`orientation`、`table_cells` 与 `field_cells`。**两个模型通过 cluster id 关联**：布局先给出表格簇，表格模型再对这个簇的裁剪图预测结构，结果按 id 挂回去。这种「id 作为跨阶段外键」的设计让每个模型可以独立演进，也解释了为什么 `keep_table_text_as_child()` 一定要给新簇分配一个不与现有簇冲突的 id。

`TEXT_ELEM_LABELS` 等常量不是给模型输出用的，而是给**后处理与装配**用的：例如把 `FOOTNOTE` / `CAPTION` 与正文区分、把 `PAGE_HEADER` / `PAGE_FOOTER` 排除出阅读顺序、把 `FORM` / `KEY_VALUE_REGION` 当作容器处理。模型只需要产出标签，语义由这些分组常量统一解释——**「标签是数据，分组策略是代码」**的分工。

## 关键取舍

**源码事实：** `base_layout_model.py`（66 行）中 `BaseLayoutModel.requires_layout_postprocessing: bool = True`，`__call__` 的原文是「pages = list(page_batch); predictions = self.predict_layout(conv_res, pages); for page, prediction in zip(pages, predictions): page.predictions.layout = prediction; yield page」；`TABLE_LABELS = [DocItemLabel.TABLE, DocItemLabel.DOCUMENT_INDEX]`。`base_table_model.py`（134 行）里 `BaseTableStructureModel.__call__` 第一步是「if not getattr(self, "enabled", True): yield from page_batch; return」；`degenerate_structure_reason()` docstring 原文引用 issue #3002，判断条件含「len(otsl_seq) >= max_steps - 2 and otsl_seq[-1] != "nl"」；`keep_table_text_as_child()` 注释里写「it nests a cluster only when more than 80% of it lies inside」。

**架构推论：** `requires_layout_postprocessing` 把「后处理是否需要」下沉到模型实现，流水线不必知道具体模型类型——这是**能力声明优于类型判断**的又一个实例。

**架构推论：** 表格模型的 `enabled` 短路让「装了模型但本批不做」成为零成本操作，适合按页开关或灰度实验。

**架构推论：** `degenerate_structure_reason()` 是**对生成式模型不确定性的防御**：自回归解码可能被预算截断，接口层必须有「这次输出不可用」的判据，否则错误会 silently 变成脏数据。

**架构推论：** `keep_table_text_as_child()` 体现了**「结构失败不能丢内容」**的纪律：网格可以降级，文本必须留下。80% 嵌套阈值是布局精度与召回的折中。

**而有一处主核明显更强：** 主核的 `EXPLAIN ANALYZE` 能告诉你一个算子为什么慢、估计与实际差多少；Docling 的模型接口只有预测结果，没有「置信度 + 失败原因 + 回退路径」的统一观测结构，`degenerate_structure_reason()` 这样的防御散落在单个函数里，不能跨模型聚合。

对 agent 工程的启示有五条。其一，**模型接口要薄且统一**：一批进一批出，调度留给执行器。其二，**能力用类字段声明**：`requires_layout_postprocessing` 让编排层免于类型嗅探。其三，**生成式输出要有退化判据**：像 `nl` 缺失那样定义「不可用」信号。其四，**结构失败要保内容**：表格网格丢了，文本 cell 必须回退成子簇。其五，**共享标签常量要集中**：`TABLE_LABELS` 这类分组让装配与后处理说同一种语言。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `docling/models/base_layout_model.py` | `BaseLayoutModel` | 布局模型接口 + `requires_layout_postprocessing` |
| `docling/models/base_layout_model.py` | `TEXT_ELEM_LABELS` / `TABLE_LABELS` | 共享标签分组 |
| `docling/models/base_table_model.py` | `BaseTableStructureModel` | 表格结构接口 + enabled 短路 |
| `docling/models/base_table_model.py` | `degenerate_structure_reason` | OTSL 截断/退化判定 |
| `docling/models/base_table_model.py` | `keep_table_text_as_child` | 结构失败时补文本子簇 |

## 参考

- [Docling 源码仓库](https://github.com/docling-project/docling)
- [布局模型接口源码](https://github.com/docling-project/docling/blob/main/docling/models/base_layout_model.py)
- [表格模型接口源码](https://github.com/docling-project/docling/blob/main/docling/models/base_table_model.py)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

两个模型接口对应主核的 **执行器算子接口**：布局模型像顺序扫描的谓词下推，表格模型像对某个子区域的二次结构化解析。`Page.predictions` 像执行器中间结果槽位，阶段之间只通过它传递。但主核的算子有 `EXPLAIN ANALYZE` 的 rows/loops/actual time，Docling 的模型只写预测对象，置信度与失败原因不在统一通道里。

**而有一处主核明显更强：** MVCC 的快照让算子失败可以整体回滚到一致状态；Docling 的 `keep_table_text_as_child()` 是手工补偿，依赖作者预见每一种失败模式。

对 agent 的启示：其一，**模型要可插拔**：统一 `__call__` 让替换实现不改流水线；其二，**能力声明要显式**：`requires_layout_postprocessing` 优于 `isinstance` 判断；其三，**生成式输出要有失效判据**；其四，**降级要保内容**；其五，**失败原因要能聚合**，别散落在单函数里。
