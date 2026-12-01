---
project: docling
feature: ocr-model
title: OCR 模型与单元格合并
page_type: feature
schema_version: 1
refs:
  - path: ./docling/models/base_ocr_model.py
    symbols: [BaseOcrModel, _MergeCellsPriority]
  - path: ./docling/models/base_model.py
    symbols: [BaseModelWithOptions, BasePageModel, BaseVlmModel, BaseVlmPageModel, GenericEnrichmentModel]
---
## 一句话职责

定义所有 OCR 引擎的公共基类：根据 `OcrMode` 决定「整页 OCR 还是只 OCR 布局区域」，把 OCR 文本单元与 PDF 原有文本单元按优先级合并、去重、重索引，并把 OCR 置信度写回ConversionResult；同时为 VLM 与富化模型提供最小协议，形成一个完整的「模型接口家族」。

## 机制是什么

`base_ocr_model.py` 的 `BaseOcrModel` 继承 `BasePageModel` 与 `BaseModelWithOptions`，docstring 是「Base class for all OCR models. It offers common OCR functionalities」。构造函数接收 `enabled`、`artifacts_path`、`options: OcrOptions`、`accelerator_options`，其中 `options.lang` 会经 `OcrLanguageResolver.canonicalize_ocr_languages()` 转成 `list[OcrLanguage]`，由 `canonicalize_lang` 开关控制。

`_MergeCellsPriority` 是只有两个值的字符串枚举：`PDF_FIRST = "pdf_cells_first"` 的注释是「Take the OCR cells ONLY if they do not overlap with any PDF cell」；`OCR_FIRST = "ocr_cells_first"` 反过来。合并策略由此决定。

类里有一组**从测试夹具实测得出的几何常量**：`DEFAULT_DILATION_SIZE = 20`；`RULE_LIKE_ASPECT_RATIO = 12.0`，注释记录了「0.8pt rule reports 145:1 stroked and 287:1 filled」，而矢量字母只有 1.3:1 到 6:1，规则与字母混合时是 2.6:1；`THIN_SHAPE_LINE_HEIGHTS = 2.0`（不超过两行文字高的形状算色带）；`TEXT_BACKED_MIN_COVERAGE = 0.1`（更厚的形状需要 10% 面积被文字覆盖才算被解释）。这些常量服务于一个判断：**页面上的形状到底是「表格线/下划线」还是「被描成路径的字形」**——前者不需要 OCR，后者需要。

`OcrMode` 有四种路径：整页 OCR（`FULL_PAGE`，或 `replace_broken_text_layer` 且页面文本层被判坏）；`DEFAULT` / `PDF_AWARE_LAYOUT_REGIONS` 用「布局区域减去 PDF 已有内容」；`LAYOUT_REGIONS` 直接用所有布局簇的框。`_ocr_full_page(options, page)` 的 docstring 明确说：true 时整页 OCR 且 PDF cell 被丢弃。

`base_model.py` 则给出家族里的其他协议：`BaseModelWithOptions` 是 `Protocol`，只有 `get_options_type()` 与带 `options` 的 `__init__`；`BasePageModel` 是只有 `__call__(conv_res, page_batch)` 的 ABC；`BaseVlmModel` 抽象 `process_images(image_batch, prompt)`，docstring 明确支持单个 prompt 或与图片数等长的 prompt 列表；`BaseVlmPageModel` 同时继承两者，提供 `_build_prompt_safe(page)`——先尝试用 `_internal_page=page` 调用用户覆盖的 `build_prompt`，捕获 `TypeError` 再退回基础调用，以兼容旧覆盖；`formulate_prompt()` 处理 `RAW` / `NONE` / `CHAT` 三种 `TransformersPromptStyle`，并对 `microsoft/Phi-4-multimodal-instruct` 硬编码 `<|user|><|image_1|>...<|assistant|>` 模板。`GenericEnrichmentModel` 是元素级富化协议：`is_processable()` / `prepare_element()` / `__call__()`，默认 `elements_batch_size` 来自 `settings.perf.elements_batch_size`；`BaseItemAndImageEnrichmentModel.prepare_element()` 会按 `expansion_factor` 放大 bbox 并从页图裁切，若无页图则尝试 `PictureItem.get_image()`。

## 怎么实现的

`post_process_cells(ocr_cells, page, conv_res, priority=None)` 是合并入口。它先取 `page.cells`（只读），再算 `full_page = _ocr_full_page(...)`。整页模式下 `final_cells = ocr_cells`；若是因为「文本层坏」而触发的整页替换，`keep_invisible = full_page and options.mode != OcrMode.FULL_PAGE` 为真，于是先用 `segregate_by_visibility()` 分离出不可见 PDF cell，再合并回来——docstring 说明这是为了保留不可见文字。区域模式下若 `priority is None`，`LAYOUT_REGIONS` 自动选 `OCR_FIRST`，其余选 `PDF_FIRST`。合并完成后**原地重索引** `for i, cell in enumerate(final_cells): cell.index = i`；若 `page.parsed_page is None`（例如跳过了 cell 提取），构造 `_empty_segmented_page(page)` 让 OCR 输出有地方放；然后写 `textline_cells`、`has_lines`，并在整页模式下过滤 `word_cells` / `char_cells` 为「来自 OCR 或不可见且保留」的 cell。最后把 OCR cell 的置信度均值写进 `conv_res.confidence.pages[page_no].ocr_score`。

`_merge_ocr_and_pdf_cells()` 在 `segregate_pdf_cells=True` 时把 PDF cell 分为可见/不可见，只让 OCR 与可见 cell 竞争，最后把不可见 cell 合并回来。`_merge_cells_by_priority()` 用 `BoundingBoxSpatialIndex` 做重叠过滤：优先 cell 全保留，次要 cell 只有在与任何优先 cell 都不重叠时才加入；为了效率，它总是索引数量较少的那一组（两个分支对应 `len(prioritized_cells) <= len(secondary_cells)` 与否）。

`_deduplicate_rects()` 是区域去重：把矩形画到二值图（`Image.new("1", ...)`），按 `dilation_size` 做膨胀（优先 cv2，否则 scipy 的 `binary_dilation`），`label()` + `find_objects()` 找连通区域，再 `_drop_contained_rects()` 去掉被完全包含的框——注释解释这是为了避免「三面包围的块」被 OCR 两次。scipy 缺失时抛带 `_INSTALL_HINT` 的 `ImportError`。

`_find_pdf_aware_layout_ocr_rects()` 的 docstring 是最长的一段：对每个布局簇依次检查是否含位图、是否无可见程序化文本、是否有「既非描线段又未被文字解释」的形状；判断只在簇内裁剪后的形状部分进行，避免页级连线误判。

## 关键取舍

**源码事实：** `base_ocr_model.py`（836 行）里 `_MergeCellsPriority` 的原文注释是「Take the OCR cells ONLY if they do not overlap with any PDF cell」；`RULE_LIKE_ASPECT_RATIO = 12.0` 的注释给出实测「a 0.8pt rule reports 145:1 stroked and 287:1 filled」；`post_process_cells()` 的 docstring 原文「In OcrMode.FULL_PAGE, PDF-extracted word/char cells are unreliable」；`_deduplicate_rects()` 注释「OCR-ing both boxes would read the enclosed content twice」。`base_model.py`（224 行）中 `BaseVlmPageModel._build_prompt_safe()` 用 `except TypeError` 兼容旧的用户覆盖。

**架构推论：** 优先级合并把「谁的信源更可信」变成策略参数，而不是硬编码；`OCR_FIRST` / `PDF_FIRST` 对应两种文档类型（扫描图 vs 程序化 PDF）。

**架构推论：** 几何常量来自测试夹具实测，说明 OCR 决策依赖经验阈值——这类阈值必须集中、注释来源，否则后续维护者无从判断。

**架构推论：** 不可见文字的保留体现了**「结构化层不能因为替换就丢语义」**：视觉上不可见，但检索与复制仍然需要。

**架构推论：** VLM 的 prompt 兼容层用 `TypeError` 兜底，是**开放扩展与向后兼容的折中**：用户自定义 `build_prompt` 不必改签名。

**而有一处主核明显更强：** 主核的 MVCC 用快照与版本链保证「读到的每一行都属于同一时刻」，并行 Hash Join 的分区也按事务隔离；Docling 的合并是逐 cell 的空间竞争，没有快照概念，`post_process_cells()` 直接原地改写 `page.parsed_page`，一旦并发读就会看到半更新状态。

对 agent 工程的启示有五条。其一，**多信源融合要显式定义优先级**：像 `_MergeCellsPriority` 一样说清楚「谁覆盖谁」。其二，**空间去重要防止重复消费**：`_drop_contained_rects()` 对应 agent 去重后的工具调用。其三，**阈值要标注来源**：实测常量比魔法数字更可维护。其四，**降级要保语义**：不可见 cell 的保留是范本。其五，**扩展点要兼容旧签名**：`_build_prompt_safe()` 的 `TypeError` 兜底值得借鉴。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `docling/models/base_ocr_model.py` | `BaseOcrModel` | OCR 模式决策、区域去重、单元格合并 |
| `docling/models/base_ocr_model.py` | `_MergeCellsPriority` | PDF/OCR 冲突优先级 |
| `docling/models/base_ocr_model.py` | `post_process_cells` | 合并后重索引与置信度写回 |
| `docling/models/base_model.py` | `BasePageModel` / `BaseModelWithOptions` | 页级模型与选项协议 |
| `docling/models/base_model.py` | `BaseVlmModel` / `BaseVlmPageModel` | VLM 图像与 prompt 协议 |
| `docling/models/base_model.py` | `GenericEnrichmentModel` | 元素级富化协议 |

## 参考

- [Docling 源码仓库](https://github.com/docling-project/docling)
- [OCR 模型基类源码](https://github.com/docling-project/docling/blob/main/docling/models/base_ocr_model.py)
- [模型协议源码](https://github.com/docling-project/docling/blob/main/docling/models/base_model.py)
- [PostgreSQL MVCC 文档](https://www.postgresql.org/docs/current/mvcc.html)

## 与主核 / AI 的关系

OCR 合并对应主核的 **并发写入冲突解决**：PDF cell 与 OCR cell 就像两个事务对同一空间区域写不同版本，`_MergeCellsPriority` 是冲突解决策略。但主核靠 MVCC 快照 + 锁管理器给出一致性边界，Docling 用空间索引逐条过滤，没有事务语义。

**而有一处主核明显更强：** `pg_locks` 能看到谁持锁、谁等待，`COPY` 批量导入有明确原子边界；Docling 的 `post_process_cells()` 原地改写页对象，不可回滚。

对 agent 的启示：其一，**信源冲突要有优先级策略**；其二，**批量去重要避免重复消耗同一内容**；其三，**经验阈值要记录来源**；其四，**替换式更新要保留不可见语义**；其五，**扩展点要兼容旧调用**。
