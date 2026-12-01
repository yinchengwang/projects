---
project: docling
feature: extraction
title: 抽取与输入校验
page_type: feature
schema_version: 1
refs:
  - path: ./docling/datamodel/document.py
    symbols: [InputRejection, InputDocument, _DocumentConversionInput, _filename_from_source, _classify_source_error]
---
## 一句话职责

在解析开始前决定「这个输入能不能进流水线」：把路径、URL、流、ZIP 压缩包统一变成 `InputDocument`，嗅探格式、检查文件大小/页数/ZIP 展开预算，并把所有拒绝原因编码成带 `FailureCategory` 的 `InputRejection`（还要保留原始异常以便上层用 `__cause__` 分类）。它是文档进入系统前的策略闸门。

## 机制是什么

`InputRejection` 是一个 `NamedTuple`，docstring 说明「Why an input document was flagged invalid, captured where it is known」。三个字段：`message`、`category: FailureCategory`、`original_error: Optional[BaseException]`。注释特别指出它是「Transient plumbing (a private attr), not part of the serialized model」——原因要能分类，但不能污染持久化结构；`original_error` 让 converter 能 `raise ConversionError(...) from cause`，例如加密 PDF 的 `PdfiumError`（issue #1920）。

`InputDocument` 的字段包括 `file`、`document_hash`、`valid`、`backend_options`、`limits`、`format`、`filesize`、`page_count`，私有 `_backend` 与 `_rejection`。构造函数接收 path 或 stream，先做 dummy 初始化（`file=""`、`document_hash=""`、`format=PDF`），再按类型分派：Path 时 `stat().st_size` 得文件大小，`BytesIO` 时 `getbuffer().nbytes`（并且断言 `filename is not None`）。超限调 `_reject_filesize()`，否则算 hash 并 `_init_doc()` 打开 backend。对分页后端还会 `page_count()` 并检查 `max_num_pages` 与 `page_range[0]`——页数太多或比起始页还少都会被拒。

拒绝原因的分类有一套明确映射：`FileNotFoundError` / `OSError` → `SOURCE_UNAVAILABLE`；本地 `RuntimeError`（如类型守卫）→ `UNKNOWN`；backend 的 `DocumentLoadError` → `BACKEND_FAILURE`；其他 backend 异常会**重新抛出**而不是被误标——注释写「Anything else (missing dependency, bug) propagates so an internal defect is not mislabeled」。这条区分把「用户输入坏」与「系统有 bug」分得很清楚。

`_DocumentConversionInput(BaseModel)` 持有一个 `path_or_stream_iterator`、batch `headers` 与 `limits`。它的 `docs(format_options)` 是生成器：URL / `HttpSource` 先经 `resolve_source_to_stream()` 下载，每个 source 的 headers 覆盖 batch headers；下载失败时按 `FileSizeLimitExceededError` / `OSError` / `ValueError` 分别产出 invalid `InputDocument`，**不让一个坏 URL 中断整批**。

## 怎么实现的

格式嗅探在 `_guess_format()` 里，是一个多级决策树。Path 输入先识别 DocLang / DCLX 扩展名，再取小写后缀查 MIME；HTML 文件读前 `_CONTENT_SNIFF_BYTES = 8192` 字节以区分 iXBRL，`filetype.guess_mime()` 失败时回退扩展名 MIME。`application/octet-stream` / `application/xml` / `application/xhtml+xml` 会触发内容嗅探；ZIP 则按 `_ZIP_SUFFIX_MIMETYPES` 按扩展名判别（docx/xlsx/pptx/pages/numbers/key），否则 `_detect_office_mime_from_zip()` 查成员列表（`word/document.xml`、`xl/workbook.xml`、`ppt/presentation.xml`）或读 `mimetype` 成员（上限 `_ODF_MIMETYPE_MAX_BYTES = 256`，多读一字节检测声明大小不符）。流输入走相同逻辑但先 `read(8192)` 再 `seek(0)`。`_resolve_ole2_mime()` 用扩展名在 `.doc/.ppt/.xls` 之间消歧，注释说 `filetype` 看 OLE2 头后的扇区不可靠，连 Outlook `.msg` 也是 OLE2 容器。最后还有 AFP、HTML/XHTML、LaTeX、calendar、CSV 的兜底检测，并把 `text/html` 且 `is_ixbrl(content)` 改成 XHTML MIME。`MimeTypeToFormat` 可能返回多个 format，此时走 `_guess_from_content()` 消歧。

ZIP 展开在 `docs()` 里是一段防御性很强的代码：先过滤掉目录、绝对路径、含 `..` 的成员以及 macOS 元数据（`__MACOSX/`、`._`、` .DS_Store`，见 `_is_macos_archive_metadata()` docstring）；`len(members) > max_zip_member_count` 时整包拒绝；每个成员按 `_zip_limit()` 取有效上限（`max_file_size` 比 ZIP 专用上限更小时以其为准）；`read_member(archive, info, limit)` 限制**实际解压字节数**而不只是声明大小；`expanded_size` 累加总展开量；失败成员产出 invalid InputDocument 但继续处理其他成员。

`_classify_source_error(exc)` 用 duck typing 读 `exc.response.status_code`（避免 import requests）：`{401, 403, 404, 413, 415, 422}` 归 `POLICY`，其余或传输失败归 `SOURCE_UNAVAILABLE`。`_filename_from_source(source)` 对 URL 用 `resolve_remote_filename()`（与成功下载同名逻辑，丢弃 query），非 URL 取 path basename。`create_invalid()` 是另一条构造路径：用 `model_construct()` 绕过会打开 backend 的 `__init__`，用于「连流都没有」的拒绝场景（如 HTTP 下载超限）。

## 关键取舍

**源码事实：** `document.py` 中 `InputRejection` docstring 原文「Transient plumbing (a private attr), not part of the serialized model」；`_init_doc()` 注释「Anything else (missing dependency, bug) propagates so an internal defect is not mislabeled」；`_CONTENT_SNIFF_BYTES = 8192` 的 docstring 说「a limit that differed between them would make one document's format depend on how it was handed over」；`_classify_source_error()` 的注释「response.status_code is read by duck-typing to avoid a requests import」；`create_invalid()` 用 `model_construct()`，因为「the validated constructor cannot be used to set bare field values」。

**架构推论：** 拒绝原因分三类（POLICY / SOURCE_UNAVAILABLE / BACKEND_FAILURE）且保留原始异常，让上层能做「重试 vs 放弃 vs 报 bug」的决策——**错误分类本身就是 API 的一部分**。

**架构推论：** 统一 8192 字节嗅探窗口让「同一份内容走路径还是走流」得到同一格式判定，避免入口形态影响语义。

**架构推论：** ZIP 成员按实际解压字节限制，是对「声明大小不可信」的防御——这与源码仓 AGENTS.md 的安全纪律一致。

**架构推论：** 单个坏成员不影响整批，体现批处理系统的**隔离性**；代价是每个成员都要单独产出错误结果，调用方需处理部分成功。

**而有一处主核明显更强：** 主核在 `COPY` / 批量导入中有明确的事务边界与 `ON_ERROR` 策略，失败行可隔离且整体可回滚；Docling 的 invalid `InputDocument` 只是结果对象，没有事务语义，`_DocumentConversionInput.docs()` 的生成器一旦被部分消费，状态就散落在多个结果里。

对 agent 工程的启示有五条。其一，**入口拒绝要分类**：策略拒绝、源头不可用、解析失败要分开。其二，**错误要保留原始异常**：`__cause__` 是上层分类的依据。其三，**探测窗口要统一**：别让输入形态改变判定。其四，**压缩包要限制实际解压量**：声明大小不可信。其五，**批处理要隔离坏输入**：一个坏 URL 不该中断整批。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `docling/datamodel/document.py` | `InputRejection` | 带分类与原始异常的拒绝原因 |
| `docling/datamodel/document.py` | `InputDocument` | 输入规格、大小/页数校验、backend 生命周期 |
| `docling/datamodel/document.py` | `_DocumentConversionInput` | 来源解析、格式嗅探、ZIP 展开预算 |
| `docling/datamodel/document.py` | `_filename_from_source` | 失败来源的统一命名 |
| `docling/datamodel/document.py` | `_classify_source_error` | HTTP 状态 → POLICY / SOURCE_UNAVAILABLE |

## 参考

- [Docling 源码仓库](https://github.com/docling-project/docling)
- [输入校验源码](https://github.com/docling-project/docling/blob/main/docling/datamodel/document.py)
- [PostgreSQL COPY 文档](https://www.postgresql.org/docs/current/sql-copy.html)
- [OWASP 压缩包安全指引](https://owasp.org/www-community/vulnerabilities/Uncontrolled_resource_consumption)

## 与主核 / AI 的关系

输入校验对应主核的 **解析器与 COPY 入口**：主核对 SQL 做语法/权限检查，对 `COPY` 做字段数、类型与约束校验；Docling 对文件做格式嗅探、大小/页数与 ZIP 预算校验。主核的 `pg_settings.source` 能追溯参数来源，`pg_stat_activity.wait_event_type` 能看到等待；Docling 的拒绝只有结果对象。

**而有一处主核明显更强：** 主核的约束违例在事务内可回滚，Docling 的部分批处理无法回滚已产出的结果。

对 agent 的启示：其一，**拒绝原因分类**；其二，**保留 cause**；其三，**统一探测窗口**；其四，**限制实际解压量**；其五，**隔离坏输入**。
