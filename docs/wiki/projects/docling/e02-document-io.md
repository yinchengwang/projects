---
project: docling
feature: document-io
title: 文档保存与加载
page_type: feature
schema_version: 1
refs:
  - path: ./docling/datamodel/document.py
    symbols: [save, load, has_errors, has_inference_errors, has_parse_errors, create_invalid]
---
## 一句话职责

把一次转换的完整资产（`ConversionAssets`：版本、时间戳、状态、错误、页、耗时、置信度、文档树）以稳定 schema 写进一个 ZIP 容器，并能从 ZIP 降级读回；同时提供按类别的错误判定与「无需打开 backend 就能构造无效输入」的工厂，让结果既可被持久化审计，又能在输入阶段被诚实标记。

## 机制是什么

`save()` 与 `load()` 定义在 `ConversionAssets` 上。save 写出的 ZIP 有九个 JSON 文件，每个组件一个：`timestamp.json`、`version.json`、`status.json`、`errors.json`、`pages.json`、`timings.json`、`confidence.json`，以及 `document.json`。压缩方式是 `zipfile.ZIP_DEFLATED`。内部 `to_jsonable()` 递归处理四种对象：pydantic v2 模型（优先 `model_dump(mode="json")`，捕获 `TypeError` 退回 `model_dump()`）、`Enum`（取 `.value`）、`list` 与 `dict`；其他原样透传。`json.dumps` 统一 `ensure_ascii=False`，所以中文文本不会被转成 `\\uXXXX`。

文档字段走的是特殊路径：`doc_dict = self.document.export_to_dict()`，而不是 `model_dump()`。注释原文是「For the document, ensure stable schema via export_to_dict」——`DoclingDocument` 的结构会被 core 长期维护，`export_to_dict()` 是 core 提供的稳定导出契约；直接 `model_dump()` 会绑定 pydantic 内部字段布局，一旦 core 改字段就可能写出不兼容的文件。

`load()` 是严格对称的逆过程，但对每个组件做了独立容错：`read_json(name)` 遇到 `KeyError`（文件中缺这个成员）返回 `None`；`version.json` 校验失败只写 `_log.error(f"Could not read version: {exc}")` 并保留默认 `DoclingVersion()`；`timestamp.json` 只接受 `str`；`status.json` 非法回退 `ConversionStatus.PENDING`；`errors.json` / `pages.json` 必须是 list 才解析；`timings.json` / `confidence.json` 必须是 dict；`document.json` 用 `DoclingDocument.model_validate(data)` 还原。最后用 `cls(version=..., timestamp=..., status=..., errors=..., pages=..., timings=..., confidence=..., document=...)` 构造新实例。注意 `ConversionAssets` 的 `document` 默认值是 `_EMPTY_DOCLING_DOC`，所以即使 document.json 缺失或非法（被 `read_json` 返回 `None` 分支跳过），加载也不会崩——只是得到一个名为 `"dummy"` 的空文档。

错误判定三兄弟：`has_errors(category=None)` 在 `category is None` 时 `bool(self.errors)`，否则 `any(e.category == category for e in self.errors)`；`has_timeout_errors()` 映射到 `FailureCategory.TIMEOUT`；`has_inference_errors()` 映射到 `INFERENCE_FAILURE`；`has_parse_errors()` 的 docstring 特意写「BACKEND_FAILURE (backend/parse failure)」。这几个方法是消费方判断「这次结果能不能用、是哪一类问题」的入口——例如流水线在 `_enrich_document()` 开头用 `error.category == TIMEOUT` 跳过富化。

`create_invalid()` 是 `InputDocument` 的类方法，用 `model_construct()` 而非正常 `__init__`。docstring 解释得很具体：正常构造函数会打开 backend，而 HTTP 下载超限时连流都没有，所以只能用 `model_construct()` 设置裸字段；「Only fields that differ from their declared defaults are passed」。它还把 `rejection` 写到 `_rejection`，让 converter 后续用 `build_invalid_input_errors()` / `get_input_rejection_cause()` 产出分类错误。

## 怎么实现的

把 save / load 与 `create_invalid()` 放在一起看，能看出 Docling 对「结果可信度」的一贯态度。

首先，`save()` 在写盘前把 `timestamp` 更新成 `datetime.now().isoformat()`——**每次保存都是一个新的快照时间点**，而不是沿用转换时刻。父目录不存在时 `mkdir(parents=True, exist_ok=True)`，写盘用 `filename.open("wb")` 一次性写入内存 buffer。这意味着保存是「全量重建 + 原子覆盖式写入」，没有增量追加。

其次，`load()` 的每个组件都是「能读就读、读不了就用默认值」的降级策略。这带来两个后果：好处是部分损坏的 ZIP 仍可打开，坏字段不会掩盖好字段；坏处是调用方如果不主动检查 `has_errors()` 或版本信息，可能把降级后的默认值当成真实数据。`DoclingVersion` 在这里扮演指纹角色：读出的版本能告诉调用方「这份文件是哪个组件组合写出来的」，从而判断是否可信。

第三，`document.json` 的 `export_to_dict()` 与其余七个 JSON 的 `model_dump()` 形成对照：**文档树是长期资产，必须稳定；元数据是运行时资产，可以跟随 pydantic 模型演进**。这种分层在长期存储系统里很常见——核心数据用显式版本号冻结 schema，周边数据用语言框架自动序列化。

第四，错误判定方法把 `FailureCategory` 变成可查询维度。`has_parse_errors()` 只认 `BACKEND_FAILURE`，`has_inference_errors()` 只认 `INFERENCE_FAILURE`，与 `StandardPdfPipeline` 的 `STAGE_FAILURE_CATEGORY` 映射（ocr/layout/table → INFERENCE_FAILURE）以及 `InputDocument._init_doc()` 的 backend 失败标记（BACKEND_FAILURE）是同一套分类。换句话说，**错误类别从输入阶段一路贯穿到结果判定**，没有在中途丢失。

第五，`save()` 的 ZIP 布局把「文档」与「关于文档的数据」并列成同级成员：`pages.json` 存页级运行单元，`timings.json` 存 `ProfilingItem` 字典，`confidence.json` 存 `ConfidenceReport`，而 `document.json` 存树本身。这种「一个成员一个 JSON」的设计让局部读取成为可能——调用方若只想知道状态，可以只读 `status.json` 而不反序列化整棵文档树。`indent` 参数默认 2，写出的 JSON 是可读的；`ensure_ascii=False` 保留中文原文。父目录用 `mkdir(parents=True, exist_ok=True)` 创建，写盘是一次性 `f.write(buf.getvalue())`，**没有临时文件与原子替换**，所以写盘中断可能留下半个 ZIP——`load()` 的分组件容错正好为这种情况兜底。

第六，`load()` 里 `read_json()` 用 `zf.open(name, "r")` 逐个打开成员，`except KeyError: return None` 只处理「成员不存在」；成员存在但 JSON 损坏（`json.loads` 抛异常）并没有被吞掉，会向上传播。这个区分很微妙：**缺文件可以降级，坏内容不能**——因为坏内容意味着文件被破坏，静默跳过会掩盖数据损坏。相比之下 `version.json` / `status.json` 的 `model_validate` 异常被捕获并回退默认值，因为这两个字段有明确的「未知」语义（默认版本 / PENDING）。

## 关键取舍

**源码事实：** `save()` 的注释原文「For the document, ensure stable schema via export_to_dict」，其余组件用 `to_jsonable()` + `model_dump(mode="json")`；`load()` 对 `version.json` 失败只 `_log.error`，对 `status.json` 回退 `ConversionStatus.PENDING`；`document` 默认值是 `_EMPTY_DOCLING_DOC = DoclingDocument(name="dummy")`；`has_parse_errors()` 的 docstring 原文「Whether any error has category BACKEND_FAILURE (backend/parse failure)」；`create_invalid()` 用 `model_construct()`，docstring 原文「the validated constructor cannot be used to set bare field values」。

**架构推论：** 文档树走稳定导出、元数据走自动序列化，是**「长期 schema 与运行时 schema 分离」**的务实做法。

**架构推论：** 降级加载让部分损坏可恢复，但把「是否完整」的责任交给调用方——**宽容的 reader 需要严格的 reader-side 校验**。

**架构推论：** 错误类别贯穿输入、阶段、结果三层，让 `has_*_errors()` 成为统一的可观测面，而不是散落的 `if error_message contains ...`。

**架构推论：** `create_invalid()` 绕过构造函数是为了在不同输入阶段保持同一结果类型——**统一类型比统一构造路径更重要**。

**而有一处主核明显更强：** 主核的 WAL 提供增量、可回放的修改历史，`pg_waldump` 能逐条检查；MVCC 提供一致性快照，`VACUUM FULL` 可重组存储。Docling 的 ZIP 是全量快照、无版本链、无事务边界，也没有 `pageinspect` 级的逐页诊断。

对 agent 工程的启示有五条。其一，**长期存储要冻结核心 schema**：`export_to_dict()` 是范本。其二，**降级加载要配显式校验**：别把默认值当真值。其三，**错误分类要贯穿全链路**：agent 的重试策略依赖类别。其四，**统一结果类型优先于统一构造路径**：`create_invalid()` 值得借鉴。其五，**持久化要带版本指纹**：`DoclingVersion` 让旧文件可被识别。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `docling/datamodel/document.py` | `save` | 全量序列化九个 JSON 到 ZIP |
| `docling/datamodel/document.py` | `load` | 分组件降级反序列化 |
| `docling/datamodel/document.py` | `has_errors` | 按 FailureCategory 判错 |
| `docling/datamodel/document.py` | `has_inference_errors` | INFERENCE_FAILURE 判定 |
| `docling/datamodel/document.py` | `has_parse_errors` | BACKEND_FAILURE 判定 |
| `docling/datamodel/document.py` | `create_invalid` | 无 backend 构造无效输入 |

## 参考

- [Docling 源码仓库](https://github.com/docling-project/docling)
- [文档保存与加载源码](https://github.com/docling-project/docling/blob/main/docling/datamodel/document.py)
- [PostgreSQL WAL 内部文档](https://www.postgresql.org/docs/current/wal-internals.html)
- [PostgreSQL VACUUM 文档](https://www.postgresql.org/docs/current/sql-vacuum.html)

## 与主核 / AI 的关系

`save()` / `load()` 对应主核的 **COPY 导出 + 逻辑备份**：全量快照、稳定 schema、版本指纹。主核的 WAL 是增量可回放的，MVCC 是一致快照；Docling 的 ZIP 只是单点快照，无事务边界。

**而有一处主核明显更强：** `pg_waldump` / `pageinspect` 能逐条检查 WAL 与页结构，Docling 对损坏 ZIP 只能回退默认值。

对 agent 的启示：其一，**核心 schema 冻结**；其二，**降级加载配校验**；其三，**错误分类贯穿全链路**；其四，**统一结果类型**；其五，**持久化带版本指纹**。
