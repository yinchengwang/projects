---
project: marker
feature: table-equation
title: 表格重建与公式处理
page_type: feature
schema_version: 1
refs:
  - path: marker/processors/table.py
    symbols: [TableProcessor, reconstruct_digital_table, run_ocr_fallback, clean_table_html, table_stats]
  - path: marker/processors/equation.py
    symbols: [EquationProcessor, block_types]
---
## 一句话职责

把版面检测识别出的 Table/Form/Equation 块填上真正的 HTML：数字表格先用 PDF 文本层启发式重建网格，失败再退化到 OCR；公式块走识别模型并做 LaTeX 清洗。

## 机制是什么

`TableProcessor`（`processors/table.py`，314 行）的 docstring 用四条说明自己的边界：

> Fills in table HTML. Scanned/garbled pages are full-page OCR'd by the OcrBuilder... Digital (pdftext) tables are reconstructed from the PDF text layer with CPU-only heuristics (see table_recon)... A digital table the heuristics can't resolve (sparse, vector-drawn, low score) falls back to OCRing the table crop... **There is no dedicated table-structure model.**

这段「没有专门的表格结构模型」是理解全篇的钥匙——marker 不用 DeTable 这类模型，而是「文本层网格启发式 + OCR 兜底」。

它的 `block_types=(Table, TableOfContents, Form)`，`mode` 默认 `balanced`，`ocr_backend=auto`，`min_recon_score=None`（注释说 balanced 下自动取 0.75、fast 下 0.5），`ocr_table_token_floor=8192`，`table_stats = Counter()` 用来「monitoring table quality」。

`EquationProcessor`（`processors/equation.py`，301 行）的 docstring 说它处理「pages that kept their embedded pdftext text」——OCR 页在 OcrBuilder 里已经有公式 HTML 了。它的 `block_types=(Equation, ChemicalBlock)`，`equation_token_budget=8192`；`ocr_inline_math=None` 表示 auto（只在 balanced 且非 Indra 模型时开启）。

## 怎么实现的

**`TableProcessor.__call__` 的三路分流。** 先 `collect_tables` 按页收集所有表格块，然后对每个块：

1. **已有 HTML**（扫描页被 OcrBuilder 整页 OCR 过，或 Indra TSR 已重建）→ `table_stats["tables_ocr"] += 1` 直接跳过，除非 `use_vlm_for_digital_tables` 且该块来自 pdftext 且显式设了 `min_recon_score`；
2. **数字表格重建** → `reconstruct_digital_table(page, block)`，返回 HTML 就 `_retire_child_lines`（把子 Line/Span 打 removed、清空 structure）、置 `block.html` 与 `text_extraction_method="pdftext"`、`tables_pdftext += 1`；
3. **重建失败** → 进 `ocr_fallback` 列表，交给 `run_ocr_fallback`。

**`reconstruct_digital_table` 的判分逻辑。** 它从 `page.pdftext_page`（provider 缓存的原始页 dict）用 `table_lines_from_pdftext` 取表格区域内的行，然后：

- 若 Indra 可用且 mode≠balanced 且 `_garble_ok(lines)`，先试 `indra.reconstruct_digital_table`（Indra 的 OrderNet table heads）；
- 否则用 `reconstruct_table_html(lines)` 拿 `(html, score)`，score 要 ≥ `min_score`（None 时按 mode 取 0.75/0.5）才接受；
- 最后再试一次 Indra 兜底。

`run_ocr_fallback` 把表格裁剪成图，为每个表造一个 `LayoutBox`（`count=max(layout_token_count, 8192)`），调 rec_model 的 block mode；Form 用 `clean_form_html`、其余用 `clean_table_html`。后者要求 HTML 含 `<table>`、不能 `_detect_repeat_loop`，并用 BeautifulSoup 重新序列化来闭合被 token 预算截断的标签。

**收尾时 `TableProcessor` 做两件清理。** `cleanup_contained_blocks` 用 `matrix_intersection_area` 找出 95% 落在表格内的 Text/TextInlineMath 块并从页 structure 移除；对仍无 html 也无 TableCell 子块的 Table，降级成 `BlockTypes.Text`；最后把 `page.pdftext_page = None` 释放 char 级缓存（注释说它占内存）。

**`EquationProcessor` 的 inline-math 升级机制。** `_collect_inline_math_blocks` 对每个 pdftext 页找 Text/Caption/Footnote/ListItem 等块，`_block_has_inline_math` 看：span 的字体名是否含 `_MATH_FONT_HINTS`（cmmi/cmsy/stix/mathjax…），或 `s.math` 为真，或数学 Unicode 字符（希腊/上下标/箭头/运算符等区间）占比 > `inline_math_min_unicode_frac=0.02`。**若一页超过 `inline_math_doc_ratio=0.3` 的块被标记，就整页都 OCR**（docstring：「math-heavy pages scatter inline math into ordinary prose」）。识别结果写回时，`fix_latex` 用 BeautifulSoup unwrap 模型多套的 `<p>`、强制 `<math display="block">`、删行首 `\n` 与 `<br>`、用 `ftfy.fix_text(TextFixerConfig(unescape_html=True))` 修复文本。

## 关键取舍

**源码事实：** `marker/processors/table.py`（314 行）`TableProcessor` 的 docstring 原文含「**There is no dedicated table-structure model.**」，`block_types=(Table, TableOfContents, Form)`，`min_recon_score=None`（注释：balanced 0.75 / fast 0.5），`ocr_table_token_floor=8192`，`table_stats=Counter()`「useful for monitoring table quality」。`reconstruct_digital_table` 从 `page.pdftext_page` 用 `table_lines_from_pdftext` 取行，`reconstruct_table_html(lines)` 返回 `(html, score)` 按阈值接受；`clean_table_html` 要求 `<table>` 且用 `_detect_repeat_loop` 与 BeautifulSoup 重序列化。`cleanup_contained_blocks` 用 95% 交占比移除表格内文本块，最后 `page.pdftext_page = None` 释放缓存。`marker/processors/equation.py`（301 行）`inline_math_min_unicode_frac=0.02`、`inline_math_doc_ratio=0.3`，`_collect_inline_math_blocks` 的 docstring 说「if a large fraction of a page's text blocks are flagged, OCR all of them」；`fix_latex` unwrap `<p>`、强制 display=block、用 `ftfy.fix_text` 修复。

**架构推论：** 「无专用表格模型」是成本与可控性的选择——文本层网格重建是确定性的、可解释的，OCR 兜底只在低置信度时付代价。

**架构推论：** `table_stats = Counter()` 是全仓少见的显式质量计数（`tables_ocr` / `tables_pdftext` / `tables_ocr_failed` / `tables_total`），说明表格是最容易出错、最需要观测的环节。

**架构推论：** inline math 的「整页升级」是「局部信号不可靠时扩大范围」的典型策略，代价是多花 OCR。

**而有一处主核明显更强：「质量计数要能成为公开可观测量」。** marker 的 `table_stats` 只是进程内 Counter，日志打印一次就完；主核把 `db_blob_page_reads` / `db_vec_page_reads` / `db_ft_page_reads` / `db_graph_reads` 做成公开 API，能事后验证「少读了」。

对 agent 工程最直接的价值有五条。其一，**无专用模型时优先用确定性启发式**。其二，**低置信度才付昂贵代价**。其三，**质量计数要显式**。其四，**局部信号不可靠就扩大范围**。其五，**质量计数要能成为公开可观测量**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `marker/processors/table.py` | `TableProcessor` | 表格 HTML 填充（314 行） |
| `marker/processors/table.py` | `reconstruct_digital_table` | pdftext 网格重建 + 打分 |
| `marker/processors/table.py` | `run_ocr_fallback` | 表格裁剪 OCR 兜底 |
| `marker/processors/table.py` | `clean_table_html` / `table_stats` | 去噪与质量计数 |
| `marker/processors/equation.py` | `EquationProcessor` | 公式与行内数学 OCR（301 行） |
| `marker/processors/equation.py` | `fix_latex` / `_collect_inline_math_blocks` | LaTeX 清洗与整页升级 |

## 参考

- [marker 源码仓库](https://github.com/datalab-to/marker)
- [marker 源码：marker/processors/table.py](https://github.com/datalab-to/marker/blob/main/marker/processors/table.py)
- [marker 源码：marker/processors/equation.py](https://github.com/datalab-to/marker/blob/main/marker/processors/equation.py)
- [主核 engine/db 公共 API](https://github.com/yinchengwang/projects/blob/main/engine/db/include/db.h)

## 与主核 / AI 的关系

表格/公式处理的「启发式重建 + 置信度门控兜底」与主核（多模态数据库内核）在**「用置信度决定是否走昂贵路径」**上同构。

**「`min_recon_score` 阈值」对应主核的 `EXPLAIN ANALYZE` 代价估算。** 低于阈值就走 OCR，高于就接受——和 PG 用代价选 Index Scan / Seq Scan 同构，但 marker 的阈值是硬编码的，没有代价视图。

**「`table_stats` 质量计数」对应主核 `db_ft_page_reads` / `db_vec_page_reads`。** 都是「用可观测量证明路径选择是否合理」——marker 记的是「多少表走了 OCR vs pdftext」，主核记的是「读了多少页」。

**「`page.pdftext_page = None` 释放缓存」对应主核的 TOAST 与 VACUUM。** 大对象用完就放，避免长期占用；PG 的 TOAST 与 `VACUUM FULL` 是同一类「空间管理」纪律。

**「`fix_latex` 的 unwrap `<p>`」对应主核 `DB_E_CORRUPT` 校验。** 模型输出多套了一层 `<p>` 是「格式损坏」，必须清洗才能用；主核用 `DB_E_CORRUPT` 标记数据页损坏并触发恢复。

对 agent 工程的启示：其一，**无专用模型时优先用确定性启发式**；其二，**低置信度才付昂贵代价**；其三，**质量计数要显式**；其四，**局部信号不可靠就扩大范围**；其五，**质量计数要能成为公开可观测量**。
