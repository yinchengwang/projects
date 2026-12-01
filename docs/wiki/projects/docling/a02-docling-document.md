---
project: docling
feature: docling-document
title: 结构化文档模型
page_type: feature
schema_version: 1
refs:
  - path: ./docling/datamodel/document.py
    symbols: [DoclingDocument, ConversionResult, ConversionAssets, DocumentFormat, DoclingVersion]
  - path: ./docling/datamodel/base_models.py
    symbols: [ConversionStatus, InputFormat, OutputFormat, Page]
---
## 一句话职责

定义 Docling 的统一输出模型 `DoclingDocument` 与承载一次转换全部副产物的 `ConversionAssets` / `ConversionResult`：前者把任意格式变成可遍历的节点树（文本、表格、图片、层级、页码、来源），后者把状态、错误、耗时、置信度、页对象与原始输入绑定成一个可观察的转换结果。它是「多格式输入 → 单一结构化中间表示」这条主线的终点。

## 机制是什么

`document.py` 开头有一段显眼的注释：「DO NOT REMOVE; explicitly exposed from this location」，紧跟着从 `docling_core.types.doc` 重导出 `DocItem`、`DocItemLabel`、`DoclingDocument`、`PictureItem`、`SectionHeaderItem`、`TableItem`、`TextItem` 等类型。这说明 Docling 本体并不重新实现文档树，而是把 core 的类型**固定在这个模块路径上**作为公共 API 契约——上层代码 `from docling.datamodel.document import DoclingDocument` 拿到的就是 core 的类型。

`ConversionAssets` 是一次转换的「持久状态包」，字段包括 `version: DoclingVersion`、`timestamp`、`status: ConversionStatus`、`errors: list[ErrorItem]`、`pages: list[Page]`、`timings: dict[str, ProfilingItem]`、`confidence: ConfidenceReport` 与 `document: DoclingDocument`。`ConversionResult(ConversionAssets)` 再加 `input: InputDocument` 与 `assembled: AssembledUnit`，以及四个 `PrivateAttr`——`_pdf_outline`、`_progress`、`_page_sizes_by_no`、`_conversion_deadline`，注释明确它们是「transient plumbing」，不参与序列化。这个拆分把「可保存的结果」与「一次运行的上下文」分开：ZIP 里只存 assets，不存输入对象与回调。

`DoclingVersion` 字段是一串已安装组件的版本：`docling_version`、`docling_slim_version`、`docling_core_version`、`docling_ibm_models_version`、`docling_parse_version`，再加 `platform_str`、`py_impl_version`、`py_lang_version`。`DocumentFormat` 只有 `V1` / `V2` 两个值，是保存格式的代际标记。`ConversionStatus` 在 `base_models.py` 里定义六种状态：`PENDING`、`STARTED`、`FAILURE`、`SUCCESS`、`PARTIAL_SUCCESS`、`SKIPPED`；`InputFormat` 枚举了三十余种输入格式；`OutputFormat` 覆盖 `MARKDOWN` / `JSON` / `YAML` / `HTML` / `TEXT` / `DOCTAGS` / `CHUNKS` / `LATEX` 等导出形态。

`Page` 是页级运行单元：`page_no`、`size`、`parsed_page`、`predictions`、`assembled`，加私有 `_backend`、`_shape_lines`、`_shape_bounding_boxes`、`_broken_text_layer`、`_image_cache`。其中 `cells` 只读属性直接返回 `parsed_page.textline_cells`，`get_image()` 按 scale 缓存，有 backend 时调用 `get_page_image()`，无 backend 时只查 `_image_cache`——这个设计让 OCR 阶段在 backend 还活着时能取图，而装配之后只剩缓存。

## 怎么实现的

错误状态判定集中在 `ConversionAssets` 的三个方法：`has_errors(category=None)` 在没有 category 时返回 `bool(self.errors)`，有 category 时用 `any(e.category == category for e in self.errors)`；`has_timeout_errors()`、`has_inference_errors()`、`has_parse_errors()` 分别固定到 `FailureCategory.TIMEOUT` / `INFERENCE_FAILURE` / `BACKEND_FAILURE`。`has_parse_errors()` 的 docstring 特意写明「BACKEND_FAILURE (backend/parse failure)」，把解析失败和推理失败分开统计。

`save()` 的实现是一个 ZIP 容器：先用 `BytesIO()` 建内存 ZIP，内部 `to_jsonable()` 递归处理 pydantic v2 模型（`model_dump(mode="json")`）、枚举（取 `value`）、列表与字典；然后以 `ZIP_DEFLATED` 写入九个文件——`timestamp.json`、`version.json`、`status.json`、`errors.json`、`pages.json`、`timings.json`、`confidence.json`，以及 `document.json`。文档部分不直接 `model_dump`，而是调用 `self.document.export_to_dict()`，注释给出理由：「ensure stable schema」。写盘前统一 `timestamp = datetime.now().isoformat()`，并在父目录不存在时 `mkdir(parents=True, exist_ok=True)`。

`load()` 是严格对称的逆过程：打开 ZIP，`read_json(name)` 遇到 `KeyError` 返回 `None`；每个组件各自 try/except——`version.json` 校验失败只记 `_log.error` 并保留默认 `DoclingVersion()`，`status.json` 非法回退 `PENDING`，`document.json` 用 `DoclingDocument.model_validate(data)` 还原。读出的各组件再通过 `cls(version=..., timestamp=..., status=..., errors=..., pages=..., timings=..., confidence=..., document=...)` 构造新实例。注意 `ConversionResult` 继承这个方法，但 `input` 是必填字段且不在 ZIP 里——所以 `load()` 实际还原的是 assets 视图，调用方若要再得到完整 `ConversionResult` 必须重新提供输入。

`_EMPTY_DOCLING_DOC = DoclingDocument(name="dummy")` 作为 document 字段的默认值，避免「还没转换」时出现 `None`。这个哨兵在 `load()` 里也作为文档缺失时的默认值，保证加载一个不完整 ZIP 不会抛异常。

`InputFormat` 与 `OutputFormat` 两个枚举项以及辅助映射表值得单独看。docstring 把 `InputFormat` 定义为「A document format supported by document backend parsers」，列出从 `DOCX` / `PDF` 到 `IWORK_PAGES` / `AFP` / `CALENDAR` 的三十多种格式；`FormatToExtensions`、`FormatToMimeType` 与反向的 `MimeTypeToFormat` 三张表构成格式嗅探的知识库。注意 `XML_XBRL` 同时映射到 `.xml` / `.xbrl` / `.htm` 三种后缀，`MD` 把 `txt` / `text` 都算进来——**同一格式允许多个后缀与 MIME，但反过来一个 MIME 可能映射到多个格式**（如 `application/xml` 同时属于 JATS / XBRL / DocLang），这正是 `_DocumentConversionInput._guess_from_content()` 要做内容消歧的原因。

`OutputFormat` 则覆盖 `MARKDOWN` / `JSON` / `YAML` / `HTML` / `HTML_SPLIT_PAGE` / `TEXT` / `DOCTAGS` / `VTT` / `DOCLANG` / `DCLX` / `CHUNKS` / `LATEX`。其中 `DOCTAGS` 与 `DOCLANG` 是 Docling 专有的结构化文本格式，`CHUNKS` 直接输出分块结果——**输出格式列表本身就是「这份文档模型能被消费成什么」的清单**，与 `e01-chunking` 的分块选项形成闭环。

## 关键取舍

**源码事实：** `document.py`（1490 行）顶部写明「DO NOT REMOVE; explicitly exposed from this location」，重导出 core 的 `DoclingDocument` 等类型。`ConversionAssets` 的 `document` 默认是 `_EMPTY_DOCLING_DOC = DoclingDocument(name="dummy")`；`save()` 用 `ZIP_DEFLATED` 写九个 JSON，文档走 `export_to_dict()`，注释是「For the document, ensure stable schema via export_to_dict」；`load()` 对 `version.json` 的异常只 `_log.error`，对 `status.json` 回退 `ConversionStatus.PENDING`。`ConversionResult` 的四个私有属性注释为「transient plumbing」。

**架构推论：** 「重导出而非重写」让 Docling 把类型定义权交给 core，同时用一个稳定 import 路径锁住兼容性——这是库项目常见的「门面」策略。

**架构推论：** assets / result 的拆分把「可持久化」与「一次性上下文」分开，避免把回调函数、进度对象与 PDF outline 写进 ZIP。

**架构推论：** 每个组件独立 try/except 是一种**降级加载**：一个损坏的字段不应让整份结果不可读，但代价是调用方必须自己检查默认值是否可信。

**架构推论：** 状态判定用 `FailureCategory` 分类而不是布尔码，让「超时」「推理失败」「解析失败」可以分层聚合——这与流水线里 `ErrorItem` 的 `category` 字段是同一套词汇。

**而有一处主核明显更强：** 主核的 TOAST 能把大属性溢出到独立关系并透明回读，WAL 记录每次修改且可回放；Docling 的 ZIP 快照没有增量、没有事务边界，`load()` 遇到损坏只能回退默认值，缺少 PG 那种 `pageinspect` / `pg_waldump` 级别的可诊断性。

对 agent 工程的启示有五条。其一，**统一中间表示要一等公民化**：像 `DoclingDocument` 一样让所有格式先收敛成节点树。其二，**可保存状态与运行上下文分离**：agent 的检查点不应序列化回调与临时锁。其三，**失败要分类**：`FailureCategory` 比布尔成功标志更利于重试决策。其四，**序列化用稳定 schema**：`export_to_dict()` 的纪律适用于任何长期存储。其五，**降级加载要配校验**：默认值能让系统继续跑，但调用方必须知道数据不完整。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `docling/datamodel/document.py` | `DoclingDocument` | 统一结构化文档树（从 core 重导出） |
| `docling/datamodel/document.py` | `ConversionAssets` | 可持久化的转换结果包 |
| `docling/datamodel/document.py` | `ConversionResult` | assets + 输入 + 临时运行状态 |
| `docling/datamodel/document.py` | `DoclingVersion` | 组件版本指纹 |
| `docling/datamodel/document.py` | `DocumentFormat` | V1/V2 保存格式代际 |
| `docling/datamodel/base_models.py` | `ConversionStatus` | 六种转换状态 |
| `docling/datamodel/base_models.py` | `InputFormat` / `OutputFormat` | 输入/输出格式枚举 |
| `docling/datamodel/base_models.py` | `Page` | 页级运行单元与图片缓存 |

## 参考

- [Docling 源码仓库](https://github.com/docling-project/docling)
- [结构化文档模型源码](https://github.com/docling-project/docling/blob/main/docling/datamodel/document.py)
- [docling-core 文档类型](https://github.com/docling-project/docling-core)
- [Pydantic v2 模型文档](https://docs.pydantic.dev/latest/concepts/models/)

## 与主核 / AI 的关系

`DoclingDocument` 对应主核的 **catalog 中的表定义 + 堆表行**：它把异构输入收敛成固定 schema 的节点树，正如 catalog 把各种数据收敛成关系。`ConversionAssets.save()` 写出的 ZIP 像一次 `COPY` 导出：九个 JSON 各管一类元数据，文档用稳定 schema。但主核有 **WAL + MVCC + TOAST**：修改是增量的、快照一致的、大字段透明溢出的；Docling 的 ZIP 是全量快照，没有版本链，也没有 `VACUUM FULL` 式的重组。

**而有一处主核明显更强：** 主核的 `pg_locks` / `pg_stat_activity` 能查询谁在改、谁在等；Docling 的 `_progress`、`_conversion_deadline` 是私有属性，转换过程中外部无法观察。

对 agent 的启示：其一，**中间表示要稳定且可重导出**，像重导出 core 类型一样固定公共 API；其二，**结果分层**（可持久化 vs 临时）避免脏数据入盘；其三，**分类错误**支撑重试与降级；其四，**稳定 schema 序列化**适用于任何长期记忆；其五，**私有运行状态要提供观测出口**，否则长任务无法被 agent 监督。
