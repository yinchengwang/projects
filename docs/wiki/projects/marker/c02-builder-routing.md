---
project: marker
feature: builder-routing
title: 布局构建与 OCR 路由
page_type: feature
schema_version: 1
refs:
  - path: marker/builders/document.py
    symbols: [DocumentBuilder, page_needs_highres, render_highres, highres_block_types]
  - path: marker/builders/layout.py
    symbols: [LayoutBuilder, surya_layout, expand_layout_blocks, add_blocks_to_pages]
  - path: marker/builders/line.py
    symbols: [LineBuilder, score_text_garble, has_non_latin_script, flag_bad_blocks]
  - path: marker/builders/ocr.py
    symbols: [OcrBuilder, replace_page_structure, clean_html, ocr_flagged_blocks]
  - path: marker/builders/structure.py
    symbols: [StructureBuilder, group_caption_blocks, split_list_groups]
---
## 一句话职责

在造文档树的过程中决定每一页走「可信文本层」还是「整页 OCR」，只为真正需要高清图的页渲染 192dpi 图像，并在 OCR 后重建页面结构与归纳 caption/list 分组。

## 机制是什么

五个 builder 分工明确，`DocumentBuilder.__call__` 是它们的调度场所：

```python
document = self.build_document(provider)
if not self.disable_ocr and ocr_builder.can_convert_pdf_with_indra(provider, layout_builder):
    ocr_builder.convert_pdf_with_indra(document, provider)
    return document
layout_builder(document, provider)
line_builder(document, provider)
self.render_highres(document, provider)
if not self.disable_ocr:
    ocr_builder(document, provider)
return document
```

**`build_document` 造空树并挂「延迟加载器」。** 它用 `get_block_class(BlockTypes.Page)` 造每页，`lowres_image_dpi=96` 渲染低清图，给每页挂 `_highres_loader = lambda page_id: prov.get_images([page_id], 192)[0]`——注释解释这是「非持久的：get_images 每次开/渲染/关」，所以干净的文本页可以跳过前置高清渲染，后面 LLM 处理器要用时由 `PageGroup.get_image(highres=True)` 惰性触发。

**`page_needs_highres` 决定哪些页要高清图。** 条件有两个：页的 `text_extraction_method == "surya"` 或 mode 属 `("vllm","surya","accurate")` → 直接 True；否则检查页内块的 block_type 是否命中 `highres_block_types = (Table, Form, TableOfContents, Equation, ChemicalBlock)`。`render_highres` 只对这些页批量 `provider.get_images(..., 192)` 一次。注释说图片/图形块故意排除，因为只有 opt-in 的 LLM 处理器会用到它们，走每页惰性加载即可。

## 怎么实现的

**`LayoutBuilder`（298 行）有三种布局路径。** `__call__` 里：`force_layout_block` 非空 → `forced_layout`（把整页塞成一个指定类型块）；`force_ocr and ocr_full_page and not disable_ocr` → 造空 LayoutResult（「don't pay for a layout pass that gets thrown away」）；否则 `surya_layout`。后者又分：mock/特定 mode 用传入的 layout model；`vllm/surya/accurate` 临时 `from surya.layout import LayoutPredictor` 跑 VLM；其余走 `self.indra_model.detect_layout(active_pages, provider, extract_images=want_images)`，其中无文本的扫描页（`provider.page_lines` 为空且 `ocr_full_page`）被跳过留空。`add_blocks_to_pages` 把 `LayoutBox` 经 `surya_label_to_block_type` 译成 BlockTypes，用 `get_block_class` 造块，`polygon.rescale(layout_page_size, provider_page_size).fit_to_bounds(...)` 缩放，填 `top_k={block_type: confidence}` 与 `layout_token_count`。

**`expand_layout_blocks` 是向量化的边界扩张。** 对 Picture/Figure/ComplexRegion/Diagram 这些块，用 numpy 算两两 bbox 的 `minimum_gap`（对角用 `np.hypot`，否则边距离），`np.fill_diagonal(gaps, np.inf)`，然后按最近间隙 `min(max_expand_frac, min_gap/width)` 扩张并 `fit_to_bounds`，最多扩 5%（`max_expand_frac=0.05`）。单块页直接按 5% 扩。

**`LineBuilder`（677 行）做页级与块级双层路由。** `get_all_lines` 先用 `ocr_error_detection` 给每页打分；非 mock 时对每个非空页文本调 `score_text_garble`（>=0.5 判 bad），balanced 模式还用 `has_non_latin_script` 把 CJK 页（cjk>=8 或非拉丁比例>=0.10）直接判 bad。此外用 `indra_ocr.document` 的 `read_text_layer` / `page_turn` / `vertical_layout` 复核文本层可信度。`provider_lines_good` 需同时满足：有行、未判 OCR 错误、`check_layout_coverage`（布局块被文本行覆盖比例 >=0.25）、`check_line_overlaps`（重叠行数比例 <=0.5）。不满足就把页标 `surya`，交给 OcrBuilder。`flag_bad_blocks` 进一步在「好页」里标出坏块：空块要有足够面积（`min_ocr_block_area_fraction=0.01`）且裁剪区域有墨迹、未被兄弟块覆盖（`empty_block_contained_threshold=0.75`）；坏块文本 `len >= min_garbled_text_chars=50` 才做 garbled 复查。balanced 模式有任何坏块就把整页提升为 surya（`promote_fraction=0.0`），fast 模式只在坏块比例 >0.5 时提升。

**`OcrBuilder`（750 行）执行修复。** `ocr_full_page=True`，注释称整页一次解码「~7x on llama.cpp，因为多次小请求有重 KV-cache 争用」。`replace_page_structure` 用识别结果重建整页结构（每块 `rescale` 后 `page.add_block`、`structure=[]`、`html=clean_html(...)`），把旧块全打 `removed=True`。`clean_html` 用 `_detect_repeat_loop` 丢弃退化为重复循环的 OCR 输出，剥掉 `data-bbox`/`data-label` 调试属性，并用 BeautifulSoup 重新序列化来闭合被 token 预算截断的标签。`ocr_flagged_blocks` 处理 fast 模式里好页上的坏块，`apply_block_html(..., clear_lines=True)` 会删掉旧 pdftext 行。

**`StructureBuilder`（141 行）做结构归纳。** `group_caption_blocks` 用 `gap_threshold=0.05`（乘页高得像素阈值）把 Table/Figure/Picture 与相邻 Caption/Footnote 合成 `XxxGroup`；`split_list_groups` 用 `LIST_ITEM_START_PATTERN`（匹配 `•`/`1.`/`a)`/罗马数字等）把 pdftext 页上整块 ListGroup 切成多个 ListItem，没有 bullet 就降级成 Text。

## 关键取舍

**源码事实：** `marker/builders/document.py`（127 行）`lowres_image_dpi=96` / `highres_image_dpi=192`，`highres_block_types=(Table, Form, TableOfContents, Equation, ChemicalBlock)`，`page_needs_highres` 对 surya 页或 vllm/surya/accurate mode 直接返回 True；`_highres_loader` 注释称「Non-persistent: get_images opens/renders/closes per call」。`marker/builders/layout.py`（298 行）`max_expand_frac=0.05`，`expand_layout_blocks` 用 `np.hypot` 算对角间隙、`np.fill_diagonal(gaps, np.inf)`。`marker/builders/line.py`（677 行）`score_text_garble >= 0.5` 判 bad，`has_non_latin_script` 对 cjk>=8 直接判真，`layout_coverage_threshold=0.25`、`overlap_line_fraction_threshold=0.5`、`min_garbled_text_chars=50`、`empty_block_contained_threshold=0.75`，balanced 模式 `promote_fraction=0.0`（任何坏块提升整页）。`marker/builders/ocr.py`（750 行）`ocr_full_page=True`，注释称整页 OCR 在 llama.cpp 上约快 7 倍；`clean_html` 用 `_detect_repeat_loop` 并剥 `STRIP_ATTRIBUTES=("data-bbox","data-label")`。

**架构推论：** 页级路由的本质是「用便宜的确定性判定门控昂贵 VLM 调用」——`score_text_garble` + `has_non_latin_script` + 覆盖/重叠检查都不调模型。

**架构推论：** 高清图惰性渲染 + 按需批量渲染，是「重资源只在必要时付代价」的典型实现，代价是 loader 闭包与状态（`_highres_loader` 是 PrivateAttr）增加了复杂度。

**架构推论：** balanced 与 fast 的差异是「质量优先 vs 成本优先」的旋钮：前者宁可整页重 OCR，后者做单块手术。

**而有一处主核明显更强：「路由决策要可观测、可重放」。** marker 的 `score_text_garble` / `flag_bad_blocks` 判定只写进内存字段，跑完不留痕；主核有 `db_blob_page_reads` / `db_vec_page_reads` / `db_graph_reads` 这类诊断计数器，能事后证明「少读了」。

对 agent 工程最直接的价值有五条。其一，**便宜判定门控昂贵调用**。其二，**重资源按需批量渲染**。其三，**失败要能降级重试**（Indra 兜底 Surya）。其四，**输出要能去噪与闭合**（repeat loop / 截断标签）。其五，**路由决策要可观测**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `marker/builders/document.py` | `DocumentBuilder` | 造树并调度其余 builder（127 行） |
| `marker/builders/document.py` | `page_needs_highres` / `render_highres` | 高清图按需渲染 |
| `marker/builders/layout.py` | `LayoutBuilder` / `surya_layout` | 三分支布局检测（298 行） |
| `marker/builders/layout.py` | `expand_layout_blocks` | 向量化边界扩张 |
| `marker/builders/line.py` | `LineBuilder` / `score_text_garble` | 文本层判定（677 行） |
| `marker/builders/line.py` | `flag_bad_blocks` / `has_non_latin_script` | 坏块标记与非拉丁路由 |
| `marker/builders/ocr.py` | `OcrBuilder` / `replace_page_structure` | 整页 OCR 重建（750 行） |
| `marker/builders/ocr.py` | `clean_html` / `ocr_flagged_blocks` | OCR 去噪与单块修补 |
| `marker/builders/structure.py` | `StructureBuilder` | caption 合并与 list 切分（141 行） |

## 参考

- [marker 源码仓库](https://github.com/datalab-to/marker)
- [marker 源码：marker/builders/line.py](https://github.com/datalab-to/marker/blob/main/marker/builders/line.py)
- [marker 源码：marker/builders/ocr.py](https://github.com/datalab-to/marker/blob/main/marker/builders/ocr.py)
- [Surya OCR / 布局模型](https://github.com/datalab-to/surya)

## 与主核 / AI 的关系

构建路由的「页级判定 + 按需重资源」与主核（多模态数据库内核）在**「用代价模型决定走哪条执行路径」**上同构。

**「`score_text_garble` 门控 OCR」对应主核的 `EXPLAIN ANALYZE`。** PG 用代价估算决定 Seq Scan 还是 Index Scan；marker 用确定性启发式决定 pdftext 还是 surya——都是「先判路径，再付代价」，但 marker 没有代价视图，不能事后解释。

**「`page_needs_highres` 惰性渲染」对应主核的 TOAST 外置存储。** TOAST 把大字段外置、主表留指针，只有查内容列才去读；marker 把 192dpi 图挂 `_highres_loader`，只有表格/公式页或被 LLM 处理器访问时才渲染，都是「大对象按需取」。

**「`replace_page_structure` 重建整页」对应主核 `VACUUM FULL` 式重建。** `db_vec_reindex` / `db_geo_reindex` 都是「扫现存活数据重建索引，旧页不回收」——marker 把旧块打 `removed=True` 再用新块替 structure，是同一套「标记旧版本 + 建新版本」。

**「`clean_html` 的 repeat loop 检测」对应主核的 `DB_E_CORRUPT` 校验。** `db.h` 的错误码里有 `DB_E_CORRUPT`（数据损坏），恢复时检测并重放；OCR 输出退化成重复循环就是「模型版损坏」，必须丢弃。

对 agent 工程的启示：其一，**便宜判定门控昂贵调用**；其二，**重资源按需批量渲染**；其三，**失败要能降级重试**；其四，**输出要能去噪与闭合**；其五，**路由决策要可观测**。
