---
project: docling
page_type: overview
display_name: Docling
repo: https://github.com/docling-project/docling
license: MIT
language: Python
stars: 71167
stars_as_of: 2026-11-29
refs:
  - path: ./docling/backend/abstract_backend.py
    symbols: [AbstractDocumentBackend, PaginatedDocumentBackend, DeclarativeDocumentBackend]
  - path: ./docling/datamodel/document.py
    symbols: [DoclingDocument, ConversionResult, ConversionAssets]
  - path: ./docling/pipeline/base_pipeline.py
    symbols: [BasePipeline, ConvertPipeline, PaginatedPipeline]
  - path: ./docling/pipeline/standard_pdf_pipeline.py
    symbols: [StandardPdfPipeline, ThreadedQueue, ThreadedPipelineStage]
---
## 一句话职责

Docling 是一个「多格式文档 → 统一结构化文档模型」的 Python 转换框架：把 PDF、Office、HTML、Markdown、图片、音视频等二十余种输入收敛成一棵 `DoclingDocument` 节点树，供下游 RAG、检索与 AI 应用直接使用。它的价值不在「又能读一个格式」，而在**把文档结构提升为一等对象，并让格式解析、模型推理、流水线调度三层各自可插拔**。

## 机制是什么

**Docling 有三条主线，正好对应本项目的五个机制组。** 第一条是**后端抽象（A 组）**：`AbstractDocumentBackend` / `PaginatedDocumentBackend` / `DeclarativeDocumentBackend` 把格式差异收敛成三种形态——需要逐页处理的分页后端、直接 `convert()` 成文档的声明式后端、以及最小抽象协议。PDF 路径落到 `ThreadedDoclingParseDocumentBackend`，靠 `iter_pages()` 顺序流式地产页。

第二条是**结构化文档模型（A 组）**：`DoclingDocument` 从 `docling_core` 重导出并固定在本模块路径，`ConversionAssets` / `ConversionResult` 把状态、错误、页、耗时、置信度与文档树打成一个可保存的结果包。它让「文档结构」脱离具体的解析代码独立存在。

第三条是**模型层（B 组）**：布局（`BaseLayoutModel`）、表格结构（`BaseTableStructureModel`）、OCR（`BaseOcrModel`）各自独立，共享 `BasePageModel` / `BaseModelWithOptions` / `BaseVlmModel` / `GenericEnrichmentModel` 这几套极薄的协议，模型通过 `Page.predictions` 传递结果，靠 inference engine 跑在 CPU/GPU 上。

第四条是**流水线（C 组）**：`BasePipeline.execute()` 固定「构建 → 装配 → 富化 → 定状态 → 卸载」五步；`StandardPdfPipeline` 用 `ThreadedQueue` + `ThreadedPipelineStage` 把预处理、布局、OCR、布局后处理、表格、装配串成一条线程安全的并行流水线，用 run-id 与队列 close() 实现无哨兵的流终止。

第五条是**入口与出口（D/E 组）**：`DocumentConverter` 用 `format_to_options` 一张表做格式分派并按 options hash 缓存流水线；`_DocumentConversionInput` 在解析前完成格式嗅探与输入校验；`save()` / `load()` 把结果写成 ZIP；分块选项则把「层级 / 混合」切分策略收敛成 pydantic 模型。

**对主核的价值**：主核 `engine/db/` 的 modalities 层也要处理「图/文/表」混合的文档，Docling 给出了同类问题的另一条实现路径——**它把「文档结构」提升为一等对象，而不是让各模态自己解析**。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：**A 后端与文档模型（2 篇）**、**B 模型层（2 篇）**、**C 流水线（2 篇）**、**D 转换入口（2 篇）**、**E 分块与导出（2 篇）**。

**A 组讲「输入如何变成结构」。** `a01-backend` 讲三种后端形态、`unload()` 的幂等默认实现、docling-parse 的导入守卫与 `\\x00 → \\ufffd` 可见化；`a02-docling-document` 讲 `ConversionAssets` 的九个 JSON 字段、`PrivateAttr` 的临时状态、状态判定与 `DoclingVersion` 版本指纹。

**B 组讲「模型如何插进流水线」。** `b01-layout-model` 讲 `requires_layout_postprocessing` 的能力声明、`enabled` 短路、OTSL 截断判定 `degenerate_structure_reason()` 与 `keep_table_text_as_child()` 的文本保全；`b02-ocr-model` 讲 `_MergeCellsPriority` 的冲突策略、从测试夹具实测的几何阈值、区域去重与置信度写回。

**C 组讲「如何并行且可控」。** `c01-base-pipeline` 讲五步生命周期模板、`PARTIAL_SUCCESS` 不变量、惰性生成器的「Must exhaust!」纪律；`c02-standard-pdf-pipeline` 讲有界队列反压、run-id 隔离、阶段连线顺序、线程池复用与超时取消。

**D 组讲「入口如何分派与把关」。** `d01-converter` 讲 `FormatOption` validator 自动归一化、`(class, options_hash)` 缓存、单结果 API 拒绝多文档 ZIP；`d02-extraction` 讲 `InputRejection` 的三类原因、8192 字节统一嗅探窗口、ZIP 实际解压预算与 duck typing 的错误分类。

**E 组讲「结果如何导出与复用」。** `e01-chunking` 讲 hierarchical / hybrid 两种策略、`Field(description=...)` 即接口文档、`max_tokens=None` 的自动推导；`e02-document-io` 讲稳定 schema 的 `export_to_dict()`、分组件降级加载与贯穿全链路的 `FailureCategory`。

**盘点范围**：`docling/` 下 364 个 py 文件、约 13.1 万行（*`docling/backend` 51497/94、`docling/models` 26138/118、`docling/datamodel` 16424/35、`docling/utils` 10806/43、`docling/pipeline` 6777/18*）。*`tests/`、`docs/`、`packages/` 不建页。*

## 关键取舍

**源码事实：** `docling/backend/abstract_backend.py`（106 行）用三种形态收敛格式差异：`PaginatedDocumentBackend` 的 docstring 原文「require page-count awareness and page-by-page processing」，`DeclarativeDocumentBackend` 的 docstring 原文「transform to DoclingDocument straight without a recognition pipeline」；`docling/pipeline/base_pipeline.py`（498 行）在 `execute()` 里写「never report SUCCESS while conv_res.errors is non-empty」；`docling/pipeline/standard_pdf_pipeline.py`（1347 行）的模块 docstring 列出 five design goals，其中「per-run isolation」与「explicit back-pressure & shutdown」是并发纪律；`docling/datamodel/document.py`（1490 行）对文档字段用 `export_to_dict()`，注释是「For the document, ensure stable schema」。

**架构推论：** Docling 最重要的取舍是「结构化中间表示优先」。所有格式先转成 `DoclingDocument`，模型、流水线、分块都只面对这一棵树，避免「每个格式 × 每个下游功能」的组合爆炸。

**架构推论：** 第二个取舍是「三层解耦、各自可插拔」。backend 只管读，models 只管预测，pipeline 只管调度——`isinstance(backend, PaginatedDocumentBackend)`、`requires_layout_postprocessing`、`enabled` 这些声明代替了类型嗅探。

**架构推论：** 第三个取舍是「诚实的部分成功」。有错就不能报 `SUCCESS`；超时、页解析失败、推理失败都变成带 `FailureCategory` 的 `ErrorItem`，并降级为 `PARTIAL_SUCCESS`。

**架构推论：** 第四个取舍是「安全默认与可见降级」。导入守卫让 slim 安装可用、`\\ufffd` 让坏字形可见、ZIP 按实际解压字节限流、`max_tokens=None` 从 tokenizer 自动推导——每一处都选择了「不静默、不越界」。

**而有一处主核明显更强：** 生命周期、配置来源与执行路径要能查询。主核有 `pg_settings.source`（配置来自哪里）、`pg_stat_activity.wait_event_type`（每个 backend 等在哪）、`EXPLAIN ANALYZE`（走了哪条路径、实际多少行）、`pg_locks` 与 MVCC 快照；Docling 的 `_progress`、`_conversion_deadline` 是私有属性，`format_to_options` 是内存字典，外部无法查询「这次转换选了谁、跑到哪一步、为什么超时」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `docling/backend/abstract_backend.py` | `AbstractDocumentBackend` / `PaginatedDocumentBackend` / `DeclarativeDocumentBackend` | 三种后端契约 |
| `docling/backend/docling_parse_backend.py` | `ThreadedDoclingParseDocumentBackend` | 多线程 PDF 解析 |
| `docling/datamodel/document.py` | `DoclingDocument` / `ConversionAssets` / `ConversionResult` | 统一文档模型与结果包 |
| `docling/models/base_layout_model.py` | `BaseLayoutModel` | 布局模型接口 |
| `docling/models/base_ocr_model.py` | `BaseOcrModel` | OCR 模型接口 |
| `docling/pipeline/base_pipeline.py` | `BasePipeline` / `PaginatedPipeline` | 生命周期模板 |
| `docling/pipeline/standard_pdf_pipeline.py` | `StandardPdfPipeline` | 多线程阶段流水线 |
| `docling/document_converter.py` | `DocumentConverter` | 公共入口与格式分派 |
| `docling/datamodel/service/chunking.py` | `BaseChunkerOptions` | 分块策略选项 |

## 参考

- [Docling 源码仓库](https://github.com/docling-project/docling)
- [Docling 官方文档](https://docling-project.github.io/docling/)
- [docling-core 结构化文档类型](https://github.com/docling-project/docling-core)
- [PostgreSQL 系统视图文档](https://www.postgresql.org/docs/current/views.html)

## 与主核 / AI 的关系

Docling 的五个机制域与主核 `engine/db/` 的**分层纪律**形成清晰对照：backend 的三种形态像 catalog 里不同的访问方法（`pg_am`），模型层像可替换的算子实现，流水线像带反压的执行器，转换器像 parser + plan cache，分块与保存像 `COPY` 导出与逻辑备份。**两边都在解决「异构输入如何收敛成统一可查询的结构」**，但主核把「状态、配置来源、执行路径」做成了系统视图，Docling 把它们留在私有属性与内存字典里。

**而有一处主核明显更强：可观测性与事务边界。** 主核有 buffer pool 的 pin/lock、`pg_locks`、`pg_stat_activity.wait_event_type`、`pg_settings.source`、`EXPLAIN ANALYZE`，以及 WAL + MVCC 提供的原子回滚；Docling 的 `PARTIAL_SUCCESS` 会交付半成品，超时后甚至 abandon 仍持有锁的线程，调用方无法查询「为什么是这个结果」。

对 agent 工程的五条总启示：其一，**统一中间表示是一等公民**，先收敛成结构再谈下游功能；其二，**能力声明优于类型嗅探**，让编排层免于 `isinstance`；其三，**失败要分类并保留因果链**，agent 的重试决策依赖 `FailureCategory` 与 `__cause__`；其四，**并发要有反压与单调 run-id**，别让异步任务堆积或标识复用；其五，**关键状态要可查询**，agent 的长任务必须能回答「跑到哪、为什么这样」——这正是主核强于 Docling 的地方。
