---
project: docling
feature: backend
title: 后端抽象与分页协议
page_type: feature
schema_version: 1
refs:
  - path: ./docling/backend/abstract_backend.py
    symbols: [AbstractDocumentBackend, PaginatedDocumentBackend, DeclarativeDocumentBackend]
  - path: ./docling/backend/docling_parse_backend.py
    symbols: [DoclingParseDocumentBackend, ThreadedDoclingParseDocumentBackend, ThreadedDoclingParsePageBackend]
---
## 一句话职责

把「某一种输入格式如何被读成页、文本单元与结构」压缩成三种后端契约（抽象后端 / 分页后端 / 声明式后端），让转换器与流水线只面对统一接口，不必理解 PDF、DOCX、HTML、音视频的具体解析细节。它同时承担输入是否有效、如何卸载、是否支持随机页访问这些生命周期判断，是 Docling 全部格式生态的接入面。

## 机制是什么

Docling 把后端分成三种形态，分界写在 `abstract_backend.py` 的 docstring 里。`AbstractDocumentBackend` 是最小协议：抽象 `__init__` 把 `in_doc.file`、`path_or_stream`、`document_hash`、`input_format` 原样搬到后端实例上，`options` 为空时填 `BaseBackendOptions()`；三个抽象方法分别是 `is_valid()`、`supports_pagination()`（类方法）与 `supported_formats()`（类方法）。`unload()` 不是抽象方法，它给出一个默认实现：若 `path_or_stream` 是 `BytesIO` 就 `close()`，随后把引用置 `None`——**这个「可重复卸载」的默认动作是整个流水线清理逻辑的基础**。

第二种形态 `PaginatedDocumentBackend` 的 docstring 说得很直白：「A backend designed for handling multi-page documents (like PDFs or TIFFs) that require page-count awareness and page-by-page processing」。它在基类之上只加一个抽象 `page_count()`。第三种形态 `DeclarativeDocumentBackend` 的 docstring 是「can transform to DoclingDocument straight without a recognition pipeline」：它把默认 options 换成 `DeclarativeBackendOptions()`，增加抽象 `convert()`，并提供 `load_media(location)`——docstring 说明其作用是返回文档播放的视频或音频字节，`location` 是 `MediaRef` 中的路径或链接；默认实现返回 `None`，并声明当文件是外链而选项不允许抓取时抛 `OperationNotAllowed`。

三种形态对应三条处理路径：分页后端进入 `PaginatedPipeline` / `StandardPdfPipeline` 的逐页阶段；声明式后端（DOCX、HTML、Markdown、JSON 等）由 `SimplePipeline` 直接 `convert()` 成文档模型；音视频则用 `NoOpBackend` 配 ASR / Video 流水线。后端层因此不是「PDF 解析器」，而是**格式差异的收敛点**：上层只问 `is_valid()`、`supports_pagination()`、`supported_formats()` 与 `unload()`。

## 怎么实现的

PDF 路径的具体实现是 `docling_parse_backend.py` 里的 `ThreadedDoclingParseDocumentBackend` 与 `ThreadedDoclingParsePageBackend`。文件顶部有一段很实在的注释：`DocumentConverter` 会 eager 导入所有后端，所以模块级导入 `docling_parse` 会破坏 slim 安装，于是用 `_DOCLING_PARSE_AVAILABLE` / `_DOCLING_PARSE_IMPORT_ERROR` 做导入守卫，真正使用时才抛带 `_INSTALL_HINT`（`pip install 'docling-slim[format-pdf-docling]'`）的 `ImportError`，并注明 issue #3613。

文档级后端继承 `PdfDocumentBackend`，类字段 `supports_random_page_access = False`——它只能用 `iter_pages()` 顺序消费。构造函数先从 `options.password.get_secret_value()` 取密码；`parser_threads` 为空时回退到 `AcceleratorOptions().num_threads`；`render_config.scale` 取自 `render_scale`。`_make_docling_parse_decode_config` 组装 `DecodeConfig(enforce_same_font=..., do_char_normalization=...)`，可选设置 `release_native_memory_every_n_pages`。`_make_docling_parse_page_content_config` 用 `ContentLevel.COMPUTE` / `COMPUTE_AND_MATERIALIZE` / `SKIP` 三档控制 char/word/line/shape/bitmap 各级内容；注释指出「threaded parser renders the page image from this same decode, so shapes must be computed there or the render loses all vector content」，而 `include_bitmap_bytes` 只在嵌入图片被真正消费时才打开。parser 配置里 `loglevel="fatal"`，并可能设置 `max_concurrent_results`。

装载时有一个关键细节：若 `path_or_stream` 是 `BytesIO` 先 `seek(0)`，注释说明「threaded parser derives its document key by hashing from the current stream offset」。页范围被 `min(start, sys.maxsize)` 夹住，因为原生绑定只接受 int64。`RuntimeError` / `ValueError` 会被统一包装成 `DocumentLoadError` 并带上 `document_hash`。页级后端 `get_segmented_page()` 把所有 cell 转成左上角原点，并把 docling-parse 无法映射字形时输出的 `\\x00` 替换成 `\\ufffd`——注释说这样「keeps the loss visible and counted by is_broken_text_layer」，也不会在 C 字符串存储里截断文本。`get_embedded_image()` 要求 probe 与资源框双向 IoU ≥ 0.8，且拒绝上面压着文本/矢量或存在第二个重叠位图的情形——注释解释「Reject text and vector content painted over the candidate image」与「A second overlapping bitmap makes the native image ambiguous」。`get_shape_lines()` / `get_connected_shape_bounding_boxes()` / `get_thin_shape_boxes()` 三条查询把矢量几何暴露给上层：后者甚至直接调 `_result._require_page_decoder().get_page_shapes()`，注释说明「docling-parse exposes the individual painted paths only through its page decoder; get_connected_shape_bounding_boxes merges them first」——**形状合并会抹掉单条路径信息，所以要按厚度过滤时必须绕过合并接口**。`get_page_image()` 在 `render_pages=False` 时直接抛 `RuntimeError`。旧类名 `DoclingParseDocumentBackend` 保留为 deprecated alias，构造时发 `DeprecationWarning`。

## 关键取舍

**源码事实：** `abstract_backend.py`（106 行）中 `AbstractDocumentBackend.unload()` 的原文是「if isinstance(self.path_or_stream, BytesIO): self.path_or_stream.close()」并把引用置 `None`；`PaginatedDocumentBackend` docstring 原文「require page-count awareness and page-by-page processing」；`DeclarativeDocumentBackend` docstring 原文「transform to DoclingDocument straight without a recognition pipeline」。`docling_parse_backend.py`（494 行）里 `ThreadedDoclingParseDocumentBackend.supports_random_page_access = False`，`load_page()` 抛 `NotImplementedError("...only supports iter_pages().")`；`get_segmented_page()` 原文注释「docling-parse emits U+0000 for a glyph it cannot map to Unicode」；`_INSTALL_HINT` 指向 `docling-slim[format-pdf-docling]`。

**架构推论：** 三种形态不是继承层级上的花活，而是**把「是否需要逐页阶段」变成可查询的类型契约**——流水线只需 `isinstance(backend, PaginatedDocumentBackend)` 就能决定走哪条路。

**架构推论：** `supports_random_page_access = False` 与 `iter_pages()` 是一对：后端主动声明「我只能顺序流」，避免上层误用随机访问造成重复解码。

**架构推论：** `unload()` 的默认实现与 `BytesIO` 关闭语义，把「资源所有权」写进了抽象层；`get_page_image()` 的 `RuntimeError` 则把「渲染能力」变成显式开关而非静默空图。

**架构推论：** `\\x00 → \\ufffd` 的替换是典型的**「不静默丢信息」**纪律：宁可留一个可见的坏字符，也不让下游以为文本是完整的。

**而有一处主核明显更强：** 后端能回答 `is_valid()`，却不能回答「这次读取命中了哪一级缓存、等在哪把锁上」。主核的 `pg_stat_activity.wait_event_type`、`pg_locks` 与 buffer pool 命中率把 I/O 等待变成可查询的状态；Docling 只有布尔有效性，超时或卡住时只能靠线程 abandoned 警告猜测。

对 agent 工程的启示有五条。其一，**接入层要先分类再抽象**：像三种 backend 一样，把「流式 / 随机 / 直接转换」显式建模。其二，**卸载要幂等**：`unload()` 可重复调用，agent 的临时文件与网络连接也应如此。其三，**能力开关要Fail Fast**：`render_pages=False` 时取图直接报错，胜过返回空对象。其四，**坏数据要留痕**：`\\ufffd` 比静默删除更利于审计。其五，**并行解码要显式声明并发度与取消点**：`parser_threads`、`cancel()`、`iter_pages()` 的组合是可借鉴的模板。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `docling/backend/abstract_backend.py` | `AbstractDocumentBackend` | 最小后端协议：校验、格式声明、卸载 |
| `docling/backend/abstract_backend.py` | `PaginatedDocumentBackend` | 分页后端契约（多页、逐页处理） |
| `docling/backend/abstract_backend.py` | `DeclarativeDocumentBackend` | 声明式后端契约（直接转 DoclingDocument） |
| `docling/backend/docling_parse_backend.py` | `ThreadedDoclingParseDocumentBackend` | 多线程 PDF 解析器、`iter_pages()` 生产页 |
| `docling/backend/docling_parse_backend.py` | `ThreadedDoclingParsePageBackend` | 单页几何、文本单元、位图查询 |
| `docling/backend/docling_parse_backend.py` | `DoclingParseDocumentBackend` | 旧类名的 deprecated 别名 |

## 参考

- [Docling 源码仓库](https://github.com/docling-project/docling)
- [后端抽象源码](https://github.com/docling-project/docling/blob/main/docling/backend/abstract_backend.py)
- [PDF 后端源码](https://github.com/docling-project/docling/blob/main/docling/backend/docling_parse_backend.py)
- [Pillow 文档](https://pillow.readthedocs.io/en/stable/)

## 与主核 / AI 的关系

后端层本质上是「格式接入层」，与主核 `engine/db/` 的 **catalog + 存储层** 对照：三种 backend 像三种存储模态（行存 / 列存 / 向量），统一协议像 catalog 里统一的 `pg_class` / `pg_am` 接口——**新格式接进来不需要改上层**。但 PG 把「哪个表用哪个访问方法、哪一页在 buffer pool 里、哪一页正在 I/O」都做成系统视图；Docling 的后端只暴露 `is_valid()` 布尔值，缺少 `pg_stat_activity.wait_event_type` 级别的等待观测。

**而有一处主核明显更强：** 主核的 buffer pool 有页级 pin/lock 与 LRU 淘汰，可查询、可调优；Docling 的 `_image_cache` 与 `iter_pages()` 顺序流是粗粒度的，既没有页级命中统计，也没有可直接诊断的淘汰策略。

对 agent 的启示：其一，**接入协议要最小且正交**——三种 backend 只差一个方法，胜过庞大的继承树；其二，**能力声明要可查询**（`supports_pagination()` 对应 `pg_class.relkind`）；其三，**资源释放要幂等**（`unload()` 对应 buffer pool 的 pin/unpin）；其四，**顺序流要显式声明**（`supports_random_page_access = False` 对应顺序扫描）；其五，**坏字符要可见**（`\\ufffd` 对应主核的校验和告警）。
