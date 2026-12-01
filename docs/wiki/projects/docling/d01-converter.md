---
project: docling
feature: converter
title: 文档转换器与格式选项
page_type: feature
schema_version: 1
refs:
  - path: ./docling/document_converter.py
    symbols: [DocumentConverter, FormatOption, WordFormatOption, ExcelFormatOption, CsvFormatOption, BoxNoteFormatOption]
---
## 一句话职责

作为 Docling 的公共入口，把「输入格式 → 哪个 backend + 哪个 pipeline + 哪些选项」的映射集中到 `format_to_options` 一张表里，并提供 `convert()` / `convert_all()` / `convert_string()` 三个统一方法；同时负责按 options hash 缓存流水线实例、限制批次并发、把格式不被允许或转换失败的输入变成结构化错误。它本身不解析文档，只做分派、缓存与结果校验。

## 机制是什么

`FormatOption(BaseFormatOption)` 是格式选项的基类，字段 `pipeline_cls: Type[BasePipeline]` 与 `backend_options: Optional[BackendOptions]`。`set_optional_field_default()` 是一个 `model_validator(mode="after")`：当 `pipeline_options is None` 时用 `self.pipeline_cls.get_default_options()` 填上——**「格式选项必然带流水线选项」是由校验器保证的不变量**。`backend_options_for_input()` 默认直接返回 `self.backend_options`，但 Markdown / AsciiDoc / HTML / Latex / XBRL 会覆盖它：当 source 是字符串 URL 或本地路径时，用 `TypeAdapter(AnyHttpUrl).validate_python()` 判断，把 `source_uri` 注入 backend options，使后端能解析相对路径（Latex 的 `\input` / `\includegraphics`、XBRL 的 schema/linkbase）。XBRL 还有一个安全细节：带凭据的 URL 会被忽略并只记 warning。

文件里为三十多种格式各定义了一个 `FormatOption` 子类：`BoxNoteFormatOption`、`CsvFormatOption`（带 `CsvBackendOptions`）、`ExcelFormatOption`、`WordFormatOption`（带 `MsWordBackendOptions`）、`PowerpointFormatOption`、OpenDocument 三种、Markdown / AsciiDoc / HTML、专利/XML 系列、`ImageFormatOption`（`StandardPdfPipeline` + `ImageDocumentBackend`）、`PdfFormatOption`（`StandardPdfPipeline` + `ThreadedDoclingParseDocumentBackend`）、`NativePdfFormatOption`（`NativePdfPipeline`，无模型）、`AudioFormatOption` / `VideoFormatOption`（`NoOpBackend` + ASR/Video 流水线）等。`_get_default_option()` 是一张 `InputFormat → FormatOption` 的大字典，查不到就抛 `RuntimeError("No default options configured for {format}")`。

`PdfFormatOption.configure_embedded_picture_images()` 是一个跨字段联动：当 pipeline options 要求 `use_embedded_picture_images` 且 backend 是 threaded docling-parse 时，自动把 backend options 的 `include_bitmap_images` 设为 `True`。`NativePdfFormatOption.configure_backend_options()` 则把 `parser_threads`、`generate_picture_images`、`generate_page_images`、`images_scale` 从 pipeline options 映射到 backend options。这些 validator 的价值在于**「用户只表达意图，转换器负责让 backend 与 pipeline 达成一致」**。

## 怎么实现的

`DocumentConverter.__init__` 的 docstring 很长，明确 `allowed_formats`、`format_to_options`、`initialized_pipelines` 三个属性。它先归一化 format options：若用户给 `IMAGE` 配了非 `ImageDocumentBackend`，发 `DeprecationWarning` 并自动换成 `ImageFormatOption`（保留 pipeline/backend options）。然后为每个 allowed format 构造 `format_to_options`：用户没给就用 `_get_default_option()`。`initialized_pipelines` 以 `(Type[BasePipeline], str)` 为键缓存实例。

`convert()` 是 `convert_all(source=[source])` 的薄封装，只取第一个结果；若还有第二个结果就抛 `ConversionError("The source contains multiple documents. Use convert_all()...")`——**单文档入口拒绝多文档 ZIP，避免静默丢数据**。`convert_all()` 先构造 `DocumentLimits`（页数、文件大小、ZIP 成员数/大小/展开总量），再交给 `_DocumentConversionInput` 生成 `InputDocument` 流。`_convert()` 用 `chunkify(..., settings.perf.doc_batch_size)` 分批；当 `doc_batch_concurrency > 1` 且 `doc_batch_size > 1` 时用 `ThreadPoolExecutor` 并发 `_process_indexed_document`，否则串行并打日志。注意 docstring 提醒并发时 progress callback 必须线程安全。

`_get_pipeline()` 是缓存的关键：`options_hash = create_pipeline_options_hash(pipeline_options)`，`cache_key = (pipeline_class, options_hash)`，在 `_PIPELINE_CACHE_LOCK` 下惰性创建。注释解释了为什么用组合键——同名 pipeline 不同 options 不能复用。`_process_document()` 检查 `in_doc.format in allowed_formats`，不允许就产出 `status=SKIPPED` + `FailureCategory.POLICY` 的 `ErrorItem`。`_execute_pipeline()` 在 `in_doc.valid` 时执行 pipeline，否则产出 `FAILURE` 并用 `build_invalid_input_errors(in_doc)` 保留拒绝原因；`finally` 里对未启动 pipeline 的输入调 `_unload_input_document()`。`convert_all()` 最后还有一道总闸：若 `raises_on_error` 且状态不在 `{SUCCESS, PARTIAL_SUCCESS}`，抛 `ConversionError` 并用 `from get_input_rejection_cause(conv_res.input)` 保留原始异常（注释提到 issue #1920，加密 PDF 的 `PdfiumError` 可经 `__cause__` 被上层分类）。

## 关键取舍

**源码事实：** `document_converter.py`（1165 行）里 `FormatOption.set_optional_field_default()` 的原文「if self.pipeline_options is None: self.pipeline_options = self.pipeline_cls.get_default_options()」；`convert()` 对多文档抛「The source contains multiple documents. Use convert_all() to convert every document in the source.」；`_get_pipeline()` 用 `create_pipeline_options_hash()` 与 `_PIPELINE_CACHE_LOCK`，注释「Retrieve or initialize a pipeline, reusing instances based on class and options」；`convert_all()` 的错误用 `raise ConversionError(...) from get_input_rejection_cause(conv_res.input)`，注释引用 issue #1920；`__init__` 对 IMAGE 格式错配 backend 会 `warnings.warn` 并自动改为 `ImageFormatOption`。

**架构推论：** 格式选项用 pydantic validator 做「意图 → 具体配置」的展开，避免用户同时改 pipeline 和 backend 两处却忘了一处——这是**声明式配置 + 自动归一化**。

**架构推论：** 流水线按 `(class, options_hash)` 缓存，兼顾初始化成本与配置隔离；`DocumentConverter` 因而是「重对象」，适合长生命周期复用。

**架构推论：** `convert()` 拒绝多文档是**接口边界的诚实**：单结果 API 不能悄悄丢掉 ZIP 里的其他成员。

**架构推论：** 错误用 `raise ... from original_error` 保留因果链，让上层可按 `__cause__` 分类——这是库代码值得坚持的错误工程。

**而有一处主核明显更强：** 主核的 catalog 能查询「某个类型/操作符的实现是哪个函数、参数是什么」，`pg_settings.source` 还能追溯配置来源；Docling 的 `format_to_options` 是内存字典，外部看不到最终生效的完整配置，也没有 `EXPLAIN` 式的「这次转换选了哪个 backend/pipeline」可观测输出。

对 agent 工程的启示有五条。其一，**入口要集中分派表**：像 `format_to_options` 一样把「类型 → 实现」放一处。其二，**用户意图与内部配置分离**：用 validator 自动展开。其三，**重资源按配置 hash 缓存**。其四，**单结果 API 拒绝多结果输入**。其五，**异常要保留 cause**：agent 的错误分类依赖因果链。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `docling/document_converter.py` | `DocumentConverter` | 公共入口、格式分派、流水线缓存 |
| `docling/document_converter.py` | `FormatOption` | 格式 → backend + pipeline + options |
| `docling/document_converter.py` | `WordFormatOption` / `ExcelFormatOption` / `CsvFormatOption` / `BoxNoteFormatOption` | 声明式格式的具体选项 |

## 参考

- [Docling 源码仓库](https://github.com/docling-project/docling)
- [转换器入口源码](https://github.com/docling-project/docling/blob/main/docling/document_converter.py)
- [Pydantic 校验器文档](https://docs.pydantic.dev/latest/concepts/validators/)
- [PostgreSQL catalog 文档](https://www.postgresql.org/docs/current/catalogs.html)

## 与主核 / AI 的关系

`DocumentConverter` 对应主核的 **parser + catalog 分派层**：格式枚举像 `pg_type`，format option 像 `pg_am` 的访问方法定义，pipeline 缓存像 plan cache。主核的 `pg_settings.source` 能追溯配置来源，Docling 的 final options 只在内存里。

**而有一处主核明显更强：** `EXPLAIN` 能展示优化器选了哪条路径；Docling 没有「这次转换为什么选这个 backend」的输出。

对 agent 的启示：其一，**分派集中成表**；其二，**validator 展开意图**；其三，**重资源按 hash 缓存**；其四，**单结果 API 拒绝多结果**；其五，**异常保留 cause**。
