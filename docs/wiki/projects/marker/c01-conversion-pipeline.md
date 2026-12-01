---
project: marker
feature: conversion-pipeline
title: 转换管线与依赖注入
page_type: feature
schema_version: 1
refs:
  - path: marker/converters/pdf.py
    symbols: [PdfConverter, build_document, default_processors, override_map]
  - path: marker/converters/__init__.py
    symbols: [BaseConverter, resolve_dependencies, initialize_processors]
---
## 一句话职责

把 provider、五个 builder、一串 processor 和一个 renderer 装配成一次完整转换，并按构造签名自动注入模型、配置与 LLM 服务。

## 机制是什么

`BaseConverter`（`converters/__init__.py`，63 行）只定义两个能力：

- `resolve_dependencies(cls)`：**按 `__init__` 签名做依赖注入**。它 `inspect.signature(cls.__init__)` 遍历参数：`self` 跳过；`config` 填 `self.config`；参数名在 `self.artifact_dict` 里的填对应模型/服务；有默认值的用默认值；否则 `raise ValueError(f"Cannot resolve dependency for parameter: {param_name}")`。这意味着任何组件只要把依赖写成构造参数名（如 `recognition_model`、`llm_service`），converter 就能自动喂给它。
- `initialize_processors(processor_cls_lst)`：先用 `resolve_dependencies` 实例化所有 processor，然后做一个**重排**——把所有 `BaseLLMSimpleBlockProcessor` 抽出来，找最后一个的位置 `insert_position = max(0, llm_positions[-1] - len(simple_llm_processors) + 1)`，用一个 `LLMSimpleBlockMetaProcessor` 替换这一段。这样多个「简单 LLM 块处理器」被合并成一个可并行的 meta 处理器。

`PdfConverter`（`converters/pdf.py`，227 行）是主实现。它的 `__init__` 做如下事：

1. **模式解析**：未指定 mode 时，`disable_ocr` → `"no_ocr"`；否则 `balanced if settings.TORCH_DEVICE_MODEL == "cuda" else fast`。`no_ocr` 反设 `disable_ocr=True`；`vllm/surya/accurate` 设 `force_ocr=True`。
2. **override 注册**：遍历 `override_map.items()` 调 `register_block_class`，让用户替换默认块类。
3. **processor/renderer 解析**：`processor_list` 非空则 `strings_to_classes(processor_list)`（字符串路径 → 类），否则用 `default_processors`；renderer 类似，默认 `MarkdownRenderer`。
4. **LLM 服务注入**：`llm_service` 字符串 → `resolve_dependencies` 实例化；或 `use_llm` 为真时用 `default_llm_service = GoogleGeminiService`。无论哪种，都塞进 `self.artifact_dict["llm_service"]`——注释说「so it can be picked up by processors, etc.」。
5. 最后 `initialize_processors(processor_list)` 存 `self.processor_list`。

## 怎么实现的

**`build_document` 是管线的主干（16 行）：**

```python
provider_cls = provider_from_filepath(filepath)
layout_builder = self.resolve_dependencies(self.layout_builder_class)
line_builder = self.resolve_dependencies(LineBuilder)
ocr_builder = self.resolve_dependencies(OcrBuilder)
with provider_cls(filepath, self.config) as provider:
    document = DocumentBuilder(self.config)(
        provider, layout_builder, line_builder, ocr_builder
    )
structure_builder_cls = self.resolve_dependencies(StructureBuilder)
structure_builder_cls(document)
for processor in self.processor_list:
    processor(document)
return document
```

顺序是严格的：**provider 决定格式 → DocumentBuilder 造树/布局/行/OCR → StructureBuilder 归纳结构 → 27 个 processor 依次原地改树**。`self.page_count` 在 `__call__` 里设为 `len(document.pages)`。

**`default_processors` 的 27 项顺序有意义。** 开头是 `BlockRelabelProcessor`（重标块类型）与 `LineMergeProcessor`（合并行），接着是各种清理（blockquote/code/equation/footnote/ignoretext/line_numbers/list/page_header/marginalia/sectionheader），然后是 `TableProcessor` + `LLMTableProcessor` + `LLMTableMergeProcessor` + `LLMFormProcessor`，再 `TextProcessor`，再一堆 LLM 精修（complex/image_description/equation/handwriting/mathblock/sectionheader/page_correction），最后 `DocumentTOCProcessor` / `ReferenceProcessor` / `BlankPageProcessor` / `DebugProcessor` / `DocumentTOCProcessor`（注意 TOC 出现两次）。这个顺序保证「先结构后内容、先确定性后 LLM」。

**`__call__` 用 `filepath_to_str` 兼容 BytesIO。** 若输入是 `io.BytesIO`，写进 `tempfile.NamedTemporaryFile(delete=False, suffix=".pdf")`，`finally` 里 `os.unlink`。这让 Web 服务能直接传内存中的 PDF (bytes)。

## 关键取舍

**源码事实：** `marker/converters/__init__.py`（63 行）`resolve_dependencies` 按 `inspect.signature(cls.__init__)` 逐参解析：`self` 跳过、`config` 填 `self.config`、名字命中 `artifact_dict` 填注入、有默认值用默认值、否则 `raise ValueError(f"Cannot resolve dependency for parameter: {param_name}")`。`initialize_processors` 用 `max(0, llm_positions[-1] - len(simple_llm_processors) + 1)` 算插入位置，用一个 `LLMSimpleBlockMetaProcessor` 替换所有 `BaseLLMSimpleBlockProcessor`。`marker/converters/pdf.py`（227 行）`__init__` 在 mode 未指定时按 `settings.TORCH_DEVICE_MODEL == "cuda"` 选 `balanced`/`fast`，`no_ocr` 反设 `disable_ocr=True`，`vllm/surya/accurate` 设 `force_ocr=True`；`default_processors` 共 27 项（含 `DocumentTOCProcessor` 两次），`default_llm_service = GoogleGeminiService`，`artifact_dict["llm_service"]` 供 processors 拾取。`build_document` 严格按 provider → DocumentBuilder → StructureBuilder → 逐个 processor 的顺序。

**架构推论：** 「按构造签名注入」让组件可替换且无需工厂类——只要参数名对齐 `artifact_dict` 的 key。

**架构推论：** 简单 LLM 处理器合并成 meta 处理器，是为了共享一个线程池（`LLMSimpleBlockMetaProcessor` 用 `max_concurrency` 统一调度），但让 processor 顺序与声明顺序不完全一致。

**架构推论：** processor 列表的「先确定性后 LLM」顺序是质量与成本的双重排序——便宜的清理先做，贵的 LLM 后做。

**而有一处主核明显更强：「执行路径要能对外解释」。** marker 的 `resolve_dependencies` 只保证「能跑起来」，不记录「为什么注入了这个模型、为什么这个 processor 排在那个前面」；主核有 `EXPLAIN ANALYZE` 与 `pg_settings.source` 式的执行路径/配置来源意识。

对 agent 工程最直接的价值有五条。其一，**按签名注入依赖**。其二，**配置决定运行形态**（mode 自动选择）。其三，**重资源延迟注入**。其四，**批处理合并共享并发池**。其五，**执行路径要能对外解释**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `marker/converters/pdf.py` | `PdfConverter` | 主转换器，227 行 |
| `marker/converters/pdf.py` | `build_document` | provider → builder → processor 主干 |
| `marker/converters/pdf.py` | `default_processors` | 27 个默认处理器顺序 |
| `marker/converters/pdf.py` | `override_map` | 块类替换入口 |
| `marker/converters/__init__.py` | `BaseConverter` | 转换器基类 |
| `marker/converters/__init__.py` | `resolve_dependencies` | 构造签名依赖注入 |
| `marker/converters/__init__.py` | `initialize_processors` | 合并简单 LLM 处理器 |

## 参考

- [marker 源码仓库](https://github.com/datalab-to/marker)
- [marker 源码：marker/converters/pdf.py](https://github.com/datalab-to/marker/blob/main/marker/converters/pdf.py)
- [marker 源码：marker/converters/__init__.py](https://github.com/datalab-to/marker/blob/main/marker/converters/__init__.py)
- [依赖注入模式（Martin Fowler）](https://martinfowler.com/articles/injection.html)

## 与主核 / AI 的关系

转换管线的「签名注入 + 顺序编排」与主核（多模态数据库内核）在**「把装配逻辑从业务逻辑里抽离」**上同构。

**「`resolve_dependencies` 按签名注入」对应主核的 SPI 访问方法注册。** `engine/db/src/spi/registry.c` 把索引/访问方法的实现注册进统一接口，执行器只面向接口编程；marker 的 converter 只面向构造参数名编程，`artifact_dict` 就是「服务注册表」。

**「`default_processors` 的顺序」对应主核的执行计划节点顺序。** `EXPLAIN ANALYZE` 能展示节点顺序与实际耗时；marker 的 processor 顺序是硬编码的，但没有对应的执行计划视图——这是差距。

**「mode 自动选择（GPU→balanced / CPU→fast）」对应主核 `pg_settings.source` 的配置来源。** 配置来源可查，才能解释「为什么这样跑」；marker 的 mode 自动选择只体现在 `config["mode"]` 字段里，没有「来源」概念。

**「`filepath_to_str` 的 BytesIO 临时文件」对应主核 `COPY` 的入口适配。** `COPY` 把外部数据灌进表，入口层负责把不同来源归一；`filepath_to_str` 把路径/BytesIO 归一成磁盘路径。

对 agent 工程的启示：其一，**按签名注入依赖**；其二，**配置决定运行形态**；其三，**重资源延迟注入**；其四，**批处理合并共享并发池**；其五，**执行路径要能对外解释**。
