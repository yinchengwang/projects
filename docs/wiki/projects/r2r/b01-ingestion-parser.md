---
project: r2r
feature: ingestion-parser
title: 多格式解析器注册表
page_type: feature
schema_version: 1
refs:
  - path: py/core/providers/ingestion/r2r/base.py
    symbols: [R2RIngestionProvider, DEFAULT_PARSERS, EXTRA_PARSERS, parse]
  - path: py/core/base/parsers/base_parser.py
    symbols: [AsyncParser]
---
## 一句话职责

用两张 `DocumentType → Parser 类` 的映射表选择解析器，把任意格式的文件转成统一的 `DocumentChunk` 异步生成器。

## 机制是什么

**R2R 支持三十多种文件格式**，核心不是「每个解析器多强」，而是**「解析器如何被发现与选择」**。

**`DEFAULT_PARSERS` 是「每种文档类型一个默认解析器」**：BMP/CSV/DOC/DOCX/EML/EPUB/HTML/JSON/MD/PDF/PPT/TXT/XLSX/图片/音频/PY/CSS/JS/TS… 共 36 项。

**`EXTRA_PARSERS` 是「可选增强解析器」**：PDF 有 `ocr` / `unstructured` / `zerox` 三种，CSV/XLSX 有 `advanced`。**增强解析器通过 key 命名：`f"{parser_name}_{str(doc_type)}"`，例如 `zerox_pdf`**。

**`AsyncParser` 是极小的抽象基类**（13 行文件），只声明 `ingest` 与 `ingest_file` 两个 async 方法——**统一接口屏蔽格式差异**。

**关键机制是「覆盖式解析」**：`parse()` 检查 `parser_overrides`，PDF 的 `zerox` / `ocr` 分支会**绕过默认解析器**，直接用增强解析器收集带 `page_number` 的内容。

## 怎么实现的

`_initialize_parsers()` 在构造时一次性实例化所有默认解析器：

```python
for doc_type, parser in self.DEFAULT_PARSERS.items():
    if doc_type not in self.config.excluded_parsers:
        self.parsers[doc_type] = parser(config=..., database_provider=..., llm_provider=...)
```

**`excluded_parsers` 是配置层的排除名单**——**不想要的格式在启动时不实例化**。

`EXTRA_PARSERS` 的实例化键是 `f"{parser_name}_{str(doc_type)}"`，源码里有一句 FIXME：**「This doesn't allow for flexibility for a parser that might not need an llm_provider, etc.」**——**作者明确承认「所有解析器吃同一组依赖」的局限**。

`parse()` 的覆盖分支有一处值得注意：

```python
if (
    contents
    and document.document_type == DocumentType.PDF
    and parser_overrides.get(DocumentType.PDF.value) == "zerox"
    or parser_overrides.get(DocumentType.PDF.value) == "ocr"
):
```

**Python 的 `and` 优先于 `or`**：`ocr` 分支只要 override 是 `ocr` 就成立，而 `zerox` 分支还要求 `contents` 非空且类型是 PDF——**这是条件表达式的不对称，属于真实存在的边界坑**。

覆盖分支里 `vlm_ocr_one_page_per_chunk` 默认为 `True`，**一页一个 chunk**，直接构造 `DocumentChunk`，`metadata` 带上 `chunk_order` 与 `page_number`；为 `False` 时再走 `_build_text_splitter` 逐页切分。

非覆盖的标准路径是：`parser.ingest()` 产出文本或 `{"content", "metadata"}` dict → `self.chunk()` 切分 → 对每个 piece 生成 `DocumentChunk`，**`metadata` 合并 document 元数据 + `chunk_order` + 可选 `page_number` + `parser_generated`**。

**若 `contents` 为空，只 `logging.warning("No valid text content was extracted during parsing")` 后 return**——**空文档不是错误，是警告**。

## 关键取舍

**源码事实：** `py/core/providers/ingestion/r2r/base.py`（441 行）`DEFAULT_PARSERS` 36 项、`EXTRA_PARSERS` 覆盖 PDF/CSV/XLSX；`_initialize_parsers` 用 `excluded_parsers` 排除、增强解析器键为 `f"{parser_name}_{str(doc_type)}"`，并留有 FIXME「doesn't allow for flexibility for a parser that might not need an llm_provider」。`parse` 中 override 条件表达式混用 `and`/`or`，`vlm_ocr_one_page_per_chunk` 默认 True 时一页一 chunk；空内容仅 warning。`py/core/base/parsers/base_parser.py`（13 行）`AsyncParser` 只声明 async `ingest` / `ingest_file`。

**架构推论：** 「两张映射表」把「默认行为」与「可选增强」分开——**配置只需选名字，不需要知道类路径**。

**架构推论：** 「所有解析器吃同一组依赖」是**过度统一**——源码 FIXME 已承认，简单 parser 被迫接受不需要的 LLM/OCR provider。

**架构推论：** 「一页一 chunk 与逐页切分并存」让 OCR/VLM 能保留页边界——**检索粒度可控**。

**架构推论：** 「空内容仅警告」让坏文件不阻断整批摄取——**可用性优先于严格性**，但错误被静默吞掉。

**而有一处主核明显更强：「解析失败要可诊断」。** R2R 只对「类型无解析器」抛 `R2RDocumentProcessingError`，**解析出的内容为空时仅 warning**，没有 PG 的 `EXPLAIN ANALYZE` 那种「哪一步产出多少行、耗时多少」的可观测性——**`logger.debug` 里的耗时统计不等于可查询的执行计划**。

对 agent 工程最直接的价值有五条。其一，**「解析器注册表」**：agent 的文件工具用映射表发现实现。其二，**「默认与增强分离」**：基础能力与可选能力分层。其三，**「依赖注入要最小化」**：别让简单工具吃全套依赖。其四，**「保留来源边界」**：页号等元数据要随 chunk 保留。其五，**「失败要可诊断」**：agent 的解析失败要留结构化痕迹。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `py/core/providers/ingestion/r2r/base.py` | `R2RIngestionProvider` | 解析器注册与解析入口 |
| `py/core/providers/ingestion/r2r/base.py` | `DEFAULT_PARSERS` | 36 种文档类型的默认解析器 |
| `py/core/providers/ingestion/r2r/base.py` | `EXTRA_PARSERS` | OCR/unstructured/zerox 等增强解析器 |
| `py/core/providers/ingestion/r2r/base.py` | `parse` | 覆盖式解析与 chunk 生成 |
| `py/core/base/parsers/base_parser.py` | `AsyncParser` | 解析器的 async 抽象接口 |

## 参考

- [R2R 源码仓库](https://github.com/SciPhi-AI/R2R)
- [R2R 源码：py/core/providers/ingestion/r2r/base.py](https://github.com/SciPhi-AI/R2R/blob/main/py/core/providers/ingestion/r2r/base.py)
- [Unstructured 文档解析库](https://github.com/Unstructured-IO/unstructured)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

R2R 的解析器注册表与主核在「**如何按类型选择处理路径**」这个问题上同构。

**「DocumentType → Parser 映射」在主核里有精确对应：PG 的类型解析/转换系统 `pg_cast` 与 `getTypeInputFunction`**——**按类型分派到对应处理函数**。

**「excluded_parsers 排除名单」对应 PG 的扩展禁用列表**——**不加载不需要的能力**。

**「一页一 chunk 保留页边界」对应 PG 的 TOAST 与大字段分块存储**——**保留原始边界便于溯源**。

**「空内容仅警告」对应 PG 的 `COPY ... ON_ERROR` 行为**——**容错但留下诊断信息**；PG 的 `VERBOSE` 能定位到具体行。

**「解析失败要可诊断」在主核里有教科书级对应：`EXPLAIN ANALYZE`**——**每一步的耗时与产出量可查询**。R2R 只有 `logger.debug` 的耗时字符串，**不是可查询的结构**。

对 agent 工程最直接的价值有五条。其一，**「解析器注册表」**：用映射表发现实现。其二，**「默认与增强分离」**：基础与可选能力分层。其三，**「依赖注入要最小化」**：别让简单工具吃全套依赖。其四，**「保留来源边界」**：页号随 chunk 保留。其五，**「失败要可诊断」**：解析失败留结构化痕迹。
