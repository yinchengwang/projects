---
project: marker
feature: pdf-provider
title: PDF 文本层与坏 OCR 检测
page_type: feature
schema_version: 1
refs:
  - path: marker/providers/pdf.py
    symbols: [PdfProvider, pdftext_extraction, detect_bad_ocr, check_page, check_line_spans]
---
## 一句话职责

用 pdftext / pypdfium2 从 PDF 抽出文本层（span/line/char 及字体样式），并用一组确定性启发式判断这层文本是否可信，为后面的 OCR 路由提供证据。

## 机制是什么

`providers/pdf.py` 是 474 行的大文件，核心是 `PdfProvider(BaseProvider)`。它在 `__init__` 里做三件关键事：

- 用 `get_doc()`（一个 `@contextmanager`，内部 `pdfium.PdfDocument(filepath)`，可 `init_forms()` 展平表单，`finally: doc.close()`）拿到页数 `self.page_count`；
- 校验 `page_range` 边界（`assert max(...) < len(doc) and min(...) >= 0`）；
- 若 `force_ocr` 为真，只手工填 `page_bboxes`（因为不能从 pdftext 拿）；否则跑 `self.pdftext_extraction(doc)`。

**`pdftext_extraction` 是文本层的生产者。** 它调 `pdftext.extraction.dictionary_output`，传 `page_range`、`keep_chars=self.keep_chars or self.cache_pdftext_pages`、`workers=self.pdftext_workers`（默认 4）、`flatten_pdf`、`quote_loosebox=False`、`disable_links`。返回的 `page_char_blocks` 是每个 page 的 dict，里面是 blocks → lines → spans 的层级。对每个 span：

- `font_flags_to_format(span["font"]["flags"])` 用一个位映射表（`1:FixedPitch`、`2:Serif`、`7:Italic`、`19:ForceBold`……）把 PDF 字体 flags 转成 `italic`/`bold`/`plain` 集合；`font_names_to_format` 再从字体名里找 "bold"/"ital"；
- `normalize_spaces` 把 `em space`/`non-breaking space`/`zero-width space`/`ideographic space` 统一成普通空格；非 ASCII 文本走 `ftfy.fix_text`；
- 构造 `SpanClass(polygon, text, font, font_weight, font_size, minimum_position=span["char_start_idx"], maximum_position=span["char_end_idx"], formats, url, has_superscript, has_subscript, text_extraction_method="pdftext")`；
- 若 `keep_chars`，把每个 char 也构造成 `CharClass`。

返回值是 `ProviderPageLines = Dict[page_id, List[ProviderOutput]]`，并填 `page_bboxes`、`raw_pdftext_pages`（若 `cache_pdftext_pages=True`）、`page_refs`。

## 怎么实现的

**`detect_bad_ocr(text)` 是「这页文本层是不是垃圾」的守门员。** 判定顺序：

1. 空文本 → True（OCR 失败）；
2. 先把目录点线/表单下划线等「合法排版」折叠掉：`re.sub(r"(?:[.·•…_\-]\s*){3,}", " ", text)`，注释明确说这些「是合法排版，不是乱码，但低字母密度会误触发启发式，把干净的目录页白送进全页 OCR」；
3. 空格比 `spaces/(alpha_chars+spaces) > 0.7` → True；
4. 换行比 `newlines/(newlines+non_newlines) > 0.6` → True；
5. `alphanum_ratio(text) < 0.3` → True（乱码）；
6. 替换字符数 `> max(6.0, len(text)*0.03)` → True。

`check_line_spans(page_lines)` 把每页所有 span 拼成文本调 `detect_bad_ocr`，空 span 或判定坏则返回 False，该页 `page_lines` 就不填——下游 `LineBuilder.get_all_lines` 看到空行就会把页标成 `surya`。

**`check_page(page_id, doc)` 是更底层的 PDF 对象判定。** 它用 `page.get_objects(filter=[FPDF_PAGEOBJ_TEXT, FPDF_PAGEOBJ_IMAGE])` 取文本与图片对象；没有任何文本对象 → False（扫描件）；若 `strip_existing_ocr`，检查文本渲染模式是否 invisible/unknown，再用 `FPDFFont_GetIsEmbedded` 查非嵌入字体、用 "glyphless" 查空字体——「全是未嵌入字体」或「全是空字体」→ False；最后若有图片覆盖页面面积 ≥ `image_threshold=0.65` → False（怕整页扫描图冒充文本层）。

**字体 flags 的位映射有兜底逻辑。** `font_flags_to_format` 先按 bit 位置展开 flag 名（`if flags & (1 << (bit_position - 1))`），再特判三种「Symbolic+Italic」「UseExternAttr」「Plain」组合直接返回 plain，其余按 Italic/ForceBold/其他类别归到 italic/bold/plain。这是把 PDF 规范的位标志翻译成渲染需要的语义格式。

## 关键取舍

**源码事实：** `marker/providers/pdf.py`（474 行）`PdfProvider.__init__` 在 `force_ocr` 时只手工填 `page_bboxes`，否则跑 `pdftext_extraction`；后者调 `dictionary_output(..., keep_chars=self.keep_chars or self.cache_pdftext_pages, workers=self.pdftext_workers(默认4), flatten_pdf, quote_loosebox=False)`。`detect_bad_ocr` 的阈值：`ocr_space_threshold=0.7`、`ocr_newline_threshold=0.6`、`ocr_alphanum_threshold=0.3`，替换字符容忍 `max(6.0, len(text)*0.03)`；源码先 `re.sub(r"(?:[.·•…_\-]\s*){3,}", " ", text)` 折叠目录点线，注释称它们是「合法排版，不是 garbled OCR」。`check_page` 用 `FPDFFont_GetIsEmbedded` 查非嵌入字体、`image_threshold=0.65` 查大图覆盖。`font_flags_to_format` 用位映射 `1:FixedPitch / 2:Serif / 7:Italic / 19:ForceBold`，并特判 Symbolic+Italic 等组合。

**架构推论：** 「文本层可信度」完全由确定性启发式判定，不调模型——这是性能与可控性的取舍，代价是阈值需要针对真实文档调优（源码里那堆折叠点线的注释就是调优痕迹）。

**架构推论：** `raw_pdftext_pages` 的缓存（`cache_pdftext_pages=True`）为表格重建保留 char 级数据，用内存换「不重复解析 PDF」。

**架构推论：** provider 只负责「抽行 + 判好坏」，不负责 OCR——职责边界清晰，`surya` 页由 `OcrBuilder` 接管。

**而有一处主核明显更强：「判定阈值与结果要能对外查询」。** marker 的阈值都是类属性、判定结果只写进 `page.text_extraction_method`（内存字段）；主核有 `pg_settings.source` 式的配置来源意识与 `db_ft_page_reads` / `db_graph_reads` 等诊断计数器，能事后回答「为什么这样跑、跑了多少」。

对 agent 工程最直接的价值有五条。其一，**先折叠合法噪声再判异常**。其二，**用确定性启发式门控昂贵模型**。其三，**缓存中间层数据避免重复解析**。其四，**抽取与修复分属不同组件**。其五，**判定阈值与结果要能对外查询**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `marker/providers/pdf.py` | `PdfProvider` | PDF 后端，474 行 |
| `marker/providers/pdf.py` | `pdftext_extraction` | 文本层 → span/line/char |
| `marker/providers/pdf.py` | `detect_bad_ocr` | 空格/换行/字母比/替换字符启发式 |
| `marker/providers/pdf.py` | `check_page` | PDF 对象、字体、大图判定 |
| `marker/providers/pdf.py` | `check_line_spans` | 页级文本可信度 |
| `marker/providers/pdf.py` | `font_flags_to_format` | 字体 flags → italic/bold/plain |

## 参考

- [marker 源码仓库](https://github.com/datalab-to/marker)
- [marker 源码：marker/providers/pdf.py](https://github.com/datalab-to/marker/blob/main/marker/providers/pdf.py)
- [pdftext 库（PDF 文本抽取）](https://github.com/datalab-to/pdftext)
- [pypdfium2 文档](https://pypdfium2.readthedocs.io/)

## 与主核 / AI 的关系

PDF provider 的「抽文本层 + 判好坏」与主核（多模态数据库内核）在**「入口质量判定决定后续路径」**上同构。

**「`detect_bad_ocr` 的阈值判定」对应主核 MVCC 的可见性判定。** `engine/db/src/txn/mvcc.h` 用 xmin/xmax 与快照决定一行对当前事务是否可见——这是「用确定性规则判定数据是否可用」；marker 用空格比/字母比判定文本层是否可用，两者都是「先判可用性，再决定走哪条路径」。

**「`raw_pdftext_pages` 缓存 char 数据」对应主核的 TOAST 式外置存储。** PG 的 TOAST 把大字段外置、主表只留指针；marker 把 char 级数据缓存在 provider 里供表格重建，主表（页结构）不重复持有，都是「大对象按需取、缓存复用」。

**「`check_page` 查字体嵌入/大图覆盖」对应主核 `pg_locks` 式的资源状态检查。** 通过检查底层资源状态决定要不要走特殊路径，和 PG 用锁/状态决定并发行为同构。

**「`font_flags_to_format` 的位映射」对应主核的 `pg_settings.source`。** 都是把底层原始状态（位标志 / 配置来源）翻译成上层可消费的语义（格式 / 配置生效值）。

对 agent 工程的启示：其一，**先折叠合法噪声再判异常**；其二，**用确定性启发式门控昂贵模型**；其三，**缓存中间层数据避免重复解析**；其四，**抽取与修复分属不同组件**；其五，**判定阈值与结果要能对外查询**。
